import Lean

open Lean

/-!
# ldd-audit

Kernel-level soundness audit for LDD formal modules.

Design rules (hardened in v0.5.0):
* Soundness checks (axioms, `implemented_by`, `extern`, `unsafe`, `opaque`/`partial`,
  `@[csimp]`) run on EVERY non-stdlib constant in the audited modules and their user
  closure, including `private` declarations, definitions, and compiler-generated helpers.
  Names never exempt a declaration from these checks; the only exemptions are the exact
  Lean-generated enum helpers `T.ctorIdx` (implemented_by `T.ctorIdx._impl`) and the unsafe
  `T.ctorIdx._impl` itself.
* "Stdlib" means a module whose root is `Init`/`Std`/`Lean` AND whose `.olean` is resolved
  from the Lean sysroot, so a project cannot spoof stdlib by naming a module `Std.Foo`.
* All non-stdlib constants are replayed through the Lean kernel (lean4checker-style), so
  declarations added with `debug.skipKernelTC` or via metaprogramming without kernel
  checking are rejected.
* Name-based filtering of compiler-generated theorems is only used for reporting
  (theorem list / lockfile / `trivial_theorem` / `no_theorems`), never for soundness.
-/

private def stdlibRoots : List String :=
  ["Init", "Std", "Lean"]

private def allowedAxioms : List Name :=
  [``propext, ``Classical.choice, ``Quot.sound]

private def hasStdlibRoot (modName : Name) : Bool :=
  match modName.getRoot with
  | .str .anonymous root => stdlibRoots.contains root
  | _ => false

/-- Modules that are genuinely part of the Lean distribution: stdlib root name AND `.olean`
resolved from inside the sysroot. -/
private def computeStdlibModules (env : Environment) : IO NameSet := do
  let sysroot ← findSysroot
  let libDir := sysroot / "lib" / "lean"
  let libDirStr ← (do
      let p ← IO.FS.realPath libDir
      pure p.toString) <|> pure libDir.toString
  let mut out : NameSet := {}
  for modName in env.header.moduleNames do
    if hasStdlibRoot modName then
      let isSys ← (do
          let p ← findOLean modName
          let rp ← IO.FS.realPath p
          pure (rp.toString.startsWith libDirStr)) <|> pure false
      if isSys then
        out := out.insert modName
  return out

/-- User-facing name: strips the `_private.<Module>.0.` prefix. -/
private def userFacingName (n : Name) : Name :=
  (privateToUserName? n).getD n

private def displayName (n : Name) : String :=
  if isPrivateName n then s!"{userFacingName n} (private)" else n.toString

private def isInductiveName (env : Environment) (n : Name) : Bool :=
  match env.find? n with
  | some (.inductInfo _) => true
  | _ => false

private def isCtorName (env : Environment) (n : Name) : Bool :=
  match env.find? n with
  | some (.ctorInfo _) => true
  | _ => false

private def isDefnName (env : Environment) (n : Name) : Bool :=
  match env.find? n with
  | some (.defnInfo _) => true
  | some (.opaqueInfo _) => true
  | _ => false

/-- Exact Lean-generated enum helper `T.ctorIdx` whose `implemented_by` target is `T.ctorIdx._impl`. -/
private def isGeneratedCtorIdx (env : Environment) (n : Name) (target : Name) : Bool :=
  match n with
  | .str p "ctorIdx" => isInductiveName env p && target == n ++ `_impl
  | _ => false

/-- Exact Lean-generated unsafe enum helper `T.ctorIdx._impl`. -/
private def isGeneratedCtorIdxImpl (env : Environment) (n : Name) : Bool :=
  match n with
  | .str (.str p "ctorIdx") "_impl" => isInductiveName env p
  | _ => false

private def generatedDefTheoremSuffixes : List String :=
  ["eq_def", "eq_unfold", "induct", "mutual_induct", "induct_unfolding",
   "fun_cases", "fun_cases_unfolding", "partial_correctness", "fixpoint_induct"]

/-- Compiler-generated theorems (reporting filter only; NEVER used to skip soundness checks). -/
private def isGeneratedTheorem (env : Environment) (n : Name) : Bool :=
  (userFacingName n).isInternalDetail ||
  match n with
  | .str p s =>
    (isCtorName env p && (s == "inj" || s == "injEq" || s == "sizeOf_spec")) ||
    (isInductiveName env p && s == "ofNat_ctorIdx") ||
    (isDefnName env p && generatedDefTheoremSuffixes.contains s) ||
    Meta.isMatcherCore env p
  | _ => false

/-- `@[ext] structure` auto-generated `S.ext` / `S.ext_iff` (excluded from `no_theorems`). -/
private def isExtGeneratedTheorem (env : Environment) (n : Name) : Bool :=
  match n with
  | .str p s => (s == "ext" || s == "ext_iff") && isStructure env p
  | _ => false

/-- Theorem names registered with `@[csimp]` in non-stdlib modules. -/
private def collectCSimpTheorems (env : Environment) (isStd : Name → Bool) : NameSet := Id.run do
  let mut out : NameSet := {}
  for modName in env.header.moduleNames do
    if isStd modName then
      continue
    if let some idx := env.getModuleIdx? modName then
      for e in Compiler.CSimp.ext.ext.getModuleEntries env idx do
        match e with
        | .global entry => out := out.insert entry.thmName
        | .scoped _ entry => out := out.insert entry.thmName
  return out

structure Violation where
  kind : String
  decl : String
  detail : String
  deriving ToJson

structure AuditWarning where
  kind : String
  decl : String
  detail : String
  deriving ToJson

structure TheoremInfo where
  name : String
  type : String
  exprCanonical : String
  axioms : Array String
  deriving ToJson

structure AuditReport where
  ok : Bool
  modules : Array String
  theoremCount : Nat
  theorems : Array TheoremInfo
  violations : Array Violation
  warnings : Array AuditWarning
  deriving ToJson

private def getModuleForDecl (env : Environment) (n : Name) : Option Name :=
  match env.getModuleIdxFor? n with
  | some idx => env.header.moduleNames[idx.toNat]?
  | none => none

private def isUserNonStdlibDecl (env : Environment) (isStd : Name → Bool) (n : Name) : Bool :=
  match getModuleForDecl env n with
  | some modName => !isStd modName
  | none => true

/-- Direct constant dependencies, mirroring `Lean.CollectAxioms.collect`. -/
private def constDeps (ci : ConstantInfo) : Array Name :=
  let fromType := ci.type.getUsedConstants
  match ci with
  | .defnInfo v => fromType ++ v.value.getUsedConstants
  | .thmInfo v => fromType ++ v.value.getUsedConstants
  | .opaqueInfo v => fromType ++ v.value.getUsedConstants
  | .inductInfo v => fromType ++ v.ctors.toArray
  | .quotInfo _ => #[]
  | _ => fromType

private partial def collectUserClosure (env : Environment) (isStd : Name → Bool) (roots : List Name) : NameSet :=
  let rec go (queue : List Name) (visited : NameSet) : NameSet :=
    match queue with
    | [] => visited
    | n :: rest =>
      if visited.contains n then
        go rest visited
      else if !isUserNonStdlibDecl env isStd n then
        go rest visited
      else
        let visited' := visited.insert n
        let next := match env.find? n with
          | some cinfo =>
            (constDeps cinfo).toList.filter (fun d => !visited'.contains d && isUserNonStdlibDecl env isStd d)
          | none => []
        go (next ++ rest) visited'
  go roots ∅

/-- Memoized transitive axiom collection over the whole environment (stdlib included). -/
private partial def axiomsOf (env : Environment) (c : Name) : StateM (NameMap NameSet) NameSet := do
  if let some s := (← get).find? c then
    return s
  -- sentinel against cycles (e.g. inductive ↔ constructor, unsafe self-recursion)
  modify (·.insert c {})
  let some ci := env.find? c
    | return {}
  let mut acc : NameSet := {}
  if let .axiomInfo _ := ci then
    acc := acc.insert c
  for d in constDeps ci do
    let sub ← axiomsOf env d
    for ax in sub.toList do
      acc := acc.insert ax
  modify (·.insert c acc)
  return acc

private def nameSetToSortedStrings (s : NameSet) : Array String :=
  (s.toList.map (·.toString)).toArray.qsort (· < ·)

/-! ## Trivial-theorem detection -/

private def safeDefEqReducible (a b : Expr) : MetaM Bool := do
  if a == b then
    return true
  try
    Meta.withReducible (Meta.withNewMCtxDepth (Meta.isDefEq a b))
  catch _ =>
    return false

private def unfoldHeadOnce (e : Expr) : MetaM Expr := do
  try
    match ← Meta.unfoldDefinition? e with
    | some e' => return e'.headBeta
    | none => return e
  catch _ =>
    return e

/-- `l` and `r` are the same up to reducible defeq, or up to unfolding the head definition of
one side once (catches `idI x = x`) without evaluating closed computations. -/
private def sidesTrivial (l r : Expr) : MetaM Bool := do
  if ← safeDefEqReducible l r then
    return true
  let l' ← unfoldHeadOnce l
  let r' ← unfoldHeadOnce r
  return l' == r || l == r' || (l' == r' && (l' != l || r' != r))

private partial def trivialConclusion? (body : Expr) : MetaM (Option String) := do
  let body := body.consumeMData
  let bodyW ← (try Meta.whnf body catch _ => pure body)
  if bodyW.isConstOf ``True then
    return some "Theorem concludes trivial `True` (possibly behind a definition)"
  let bodyR ← (try Meta.whnfR body catch _ => pure body)
  for b in [body, bodyR] do
    if let some (_, lhs, rhs) := b.eq? then
      if ← sidesTrivial lhs rhs then
        return some "Theorem concludes tautological reflexive identity `x = x` (up to unfolding)"
    if let some (lhs, rhs) := b.iff? then
      if ← sidesTrivial lhs rhs then
        return some "Theorem concludes tautological `p ↔ p`"
    if b.isAppOfArity ``HEq 4 then
      if ← safeDefEqReducible (b.getArg! 1) (b.getArg! 3) then
        return some "Theorem concludes tautological `HEq x x`"
    if b.isAppOfArity ``LE.le 4 || b.isAppOfArity ``GE.ge 4 then
      if ← safeDefEqReducible (b.getArg! 2) (b.getArg! 3) then
        return some "Theorem concludes reflexive `x ≤ x`"
    if let some (p, q) := b.and? then
      if (← trivialConclusion? p).isSome && (← trivialConclusion? q).isSome then
        return some "Theorem concludes a conjunction of trivial facts"
  return none

private def trivialReason? (type : Expr) : MetaM (Option String) := do
  try
    Meta.forallTelescopeReducing type fun fvars body => do
      if let some r ← trivialConclusion? body then
        return some r
      for fv in fvars do
        let t ← Meta.inferType fv
        if ← Meta.isProp t then
          if ← safeDefEqReducible t body then
            return some "Theorem conclusion merely restates one of its hypotheses"
      return none
  catch _ =>
    return none

/-! ## Audit -/

private partial def exprCanonical : Expr → String
  | .bvar i => s!"#({i})"
  | .fvar id => s!"f({id.name})"
  | .mvar id => s!"m({id.name})"
  | .sort u => s!"s({u})"
  | .const n us => s!"c({n},{",".intercalate (us.map toString)})"
  | .app f a => s!"a({exprCanonical f},{exprCanonical a})"
  | .lam _ t b _ => s!"l({exprCanonical t},{exprCanonical b})"
  | .forallE _ t b _ => s!"p({exprCanonical t},{exprCanonical b})"
  | .letE _ t v b _ => s!"e({exprCanonical t},{exprCanonical v},{exprCanonical b})"
  | .lit (.natVal n) => s!"n({n})"
  | .lit (.strVal s) => s!"q({s.length}:{s})"
  | .mdata _ b => exprCanonical b
  | .proj tn idx s => s!"j({tn},{idx},{exprCanonical s})"

private def auditModules (env : Environment) (stdMods : NameSet) (modNames : Array Name)
    (boundFns : Array Name := #[]) : CoreM AuditReport := do
  let isStd : Name → Bool := fun m => stdMods.contains m
  let mut rootDecls : Array Name := #[]
  let mut rootSet : NameSet := {}
  for modName in modNames do
    match env.getModuleIdx? modName with
    | none =>
      throwError s!"Module '{modName}' not found in imported Lean environment."
    | some idx =>
      let modData := env.header.moduleData[idx.toNat]!
      for cName in modData.constNames do
        if !rootSet.contains cName then
          rootSet := rootSet.insert cName
          rootDecls := rootDecls.push cName

  -- Every constant of the audited modules is checked, plus their non-stdlib closure.
  let closure := collectUserClosure env isStd rootDecls.toList
  let mut userConsts : Array Name := rootDecls
  for n in closure.toList do
    if !rootSet.contains n then
      userConsts := userConsts.push n
  let userSet : NameSet := userConsts.foldl (fun s n => s.insert n) {}

  let csimpThms := collectCSimpTheorems env isStd

  -- Memoized axiom sets for every user constant.
  let mut axCache : NameMap NameSet := {}
  let mut axOf : NameMap NameSet := {}
  for n in userConsts do
    let (s, cache') := (axiomsOf env n).run axCache
    axCache := cache'
    axOf := axOf.insert n s

  -- Visible (user-authored) theorems of the audited modules.
  let mut userTheorems : Array (Name × ConstantInfo) := #[]
  let mut visibleThmSet : NameSet := {}
  for cName in rootDecls do
    if let some cinfo@(.thmInfo _) := env.find? cName then
      if !isGeneratedTheorem env cName then
        userTheorems := userTheorems.push (cName, cinfo)
        visibleThmSet := visibleThmSet.insert cName

  let mut violations : Array Violation := #[]
  let mut warnings : Array AuditWarning := #[]
  let mut natSubWarned : NameSet := {}

  for cName in userConsts do
    let some cinfo := env.find? cName
      | continue
    let dname := displayName cName

    -- Nat saturating subtraction (scans private defs and `_unary`/`_mutual` WF bodies too).
    if let .defnInfo dinfo := cinfo then
      let reportName? : Option Name :=
        if Meta.isMatcherCore env cName || isAuxRecursor env cName || isNoConfusion env cName then
          none
        else match cName with
          | .str p "_unary" => some p
          | .str p "_mutual" => some p
          | .str _ "_unsafe_rec" => none
          | .str _ "_sunfold" => none
          | _ => some cName
      if let some reportName := reportName? then
        let used := dinfo.value.getUsedConstants
        if used.any (fun u => u == ``Nat.sub || u == ``instSubNat || u == ``Nat.pred) then
          if !natSubWarned.contains reportName then
            natSubWarned := natSubWarned.insert reportName
            warnings := warnings.push {
              kind := "nat_saturating_sub"
              decl := displayName reportName
              detail := "Uses Nat subtraction (saturates at 0: 3 - 5 = 0); prefer Int or make clamping explicit"
            }

    if let some target := Lean.Compiler.getImplementedBy? env cName then
      if !isGeneratedCtorIdx env cName target then
        violations := violations.push {
          kind := "implemented_by_override"
          decl := dname
          detail := s!"Uses @[implemented_by {target}] which swaps compiled code without kernel verification"
        }
    if Lean.isExtern env cName then
      violations := violations.push {
        kind := "extern_override"
        decl := dname
        detail := "Uses @[extern] FFI override outside stdlib"
      }
    if cinfo.isUnsafe && !isGeneratedCtorIdxImpl env cName then
      violations := violations.push {
        kind := "unsafe_decl"
        decl := dname
        detail := "Uses unsafe declaration"
      }
    if let .opaqueInfo _ := cinfo then
      violations := violations.push {
        kind := "opaque_or_partial_decl"
        decl := dname
        detail := "Uses opaque or partial definition"
      }
    if csimpThms.contains cName then
      violations := violations.push {
        kind := "csimp_override"
        decl := dname
        detail := "Uses @[csimp] to replace compiled code of a function; compiled behaviour may diverge from the verified definition"
      }

    if let .axiomInfo _ := cinfo then
      if !allowedAxioms.contains cName then
        violations := violations.push {
          kind := "forbidden_axiom"
          decl := dname
          detail := s!"Declares custom or non-standard axiom '{userFacingName cName}'"
        }
    else
      let axs := (axOf.find? cName).getD {}
      let isVisibleThm := visibleThmSet.contains cName
      for ax in axs.toList do
        if allowedAxioms.contains ax then
          continue
        -- Report at visible theorems, and at the "origin" declarations that introduce the
        -- forbidden axiom (no user dependency already carries it) to keep output readable.
        let inheritedFromUser := (constDeps cinfo).any fun d =>
          userSet.contains d && ((axOf.find? d).getD {}).contains ax
        if isVisibleThm || !inheritedFromUser then
          let what := if isVisibleThm || cinfo matches .thmInfo _ then "Theorem" else "Declaration"
          violations := violations.push {
            kind := "forbidden_axiom"
            decl := dname
            detail := s!"{what} depends on non-standard axiom '{ax}'"
          }

  let countable := userTheorems.filter (fun (n, _) => !isExtGeneratedTheorem env n)
  if countable.isEmpty then
    violations := violations.push {
      kind := "no_theorems"
      decl := ", ".intercalate (modNames.toList.map (·.toString))
      detail := "No theorems found in audited Lean modules; add at least one safety invariant theorem."
    }

  let mut thmInfos : Array TheoremInfo := #[]
  let mut allTheoremCoveredConsts : NameSet := {}
  let mut provenModules : NameSet := {}
  for (thmName, cinfo) in userTheorems do
    let axs := (axOf.find? thmName).getD {}
    let trivialReason? ← Meta.MetaM.run' (trivialReason? cinfo.type)
    if let some reason := trivialReason? then
      violations := violations.push {
        kind := "trivial_theorem"
        decl := displayName thmName
        detail := reason
      }
    else if !isExtGeneratedTheorem env thmName then
      let typeClosure := collectUserClosure env isStd cinfo.type.getUsedConstants.toList
      if !typeClosure.isEmpty then
        for c in typeClosure.toList do
          allTheoremCoveredConsts := allTheoremCoveredConsts.insert c
          if let some m := getModuleForDecl env c then
            if !isStd m then
              provenModules := provenModules.insert m
        if let some tm := getModuleForDecl env thmName then
          if !isStd tm then
            provenModules := provenModules.insert tm
    let typeFmt ← Meta.MetaM.run' (Meta.ppExpr cinfo.type)
    thmInfos := thmInfos.push {
      name := displayName thmName
      type := typeFmt.pretty (width := 1000000)
      exprCanonical := exprCanonical cinfo.type
      axioms := nameSetToSortedStrings axs
    }

  for bfn in boundFns do
    match env.find? bfn with
    | none =>
      violations := violations.push {
        kind := "binding_not_found"
        decl := bfn.toString
        detail := s!"Bound Lean function '{bfn}' was not found in the audited environment."
      }
    | some binfo =>
      let fnClosure := collectUserClosure env isStd [bfn]
      let hasProvenModule := fnClosure.toList.any fun c =>
        match getModuleForDecl env c with
        | some m => provenModules.contains m
        | none => false
      if !hasProvenModule then
        violations := violations.push {
          kind := "unproven_binding"
          decl := bfn.toString
          detail := "Bound function (and its user callees) have no non-trivial theorem referencing definitions in their module(s); add a safety invariant theorem."
        }
      else
        let directlyCovered :=
          allTheoremCoveredConsts.contains bfn ||
          match binfo with
          | .defnInfo d => d.value.getUsedConstants.any (allTheoremCoveredConsts.contains ·)
          | _ => false
        if !directlyCovered then
          warnings := warnings.push {
            kind := "unreferenced_binding"
            decl := bfn.toString
            detail := "Bound function is not directly referenced by any theorem's type (only covered at the module level); consider adding a theorem about it."
          }

  -- Metaprogramming in formal modules can tamper with compiled code (IR) in ways no
  -- declaration-level check can see; surface it.
  for modName in env.header.moduleNames, modData in env.header.moduleData do
    if isStd modName then
      continue
    for imp in modData.imports do
      match imp.module.getRoot with
      | .str .anonymous root =>
        if root == "Lean" || root == "Lake" then
          warnings := warnings.push {
            kind := "meta_import"
            decl := modName.toString
            detail := s!"Formal module imports metaprogramming module '{imp.module}'; elaboration-time code can alter compiled behaviour"
          }
      | _ => pure ()

  let sortedThms := thmInfos.qsort (fun a b => a.name < b.name)
  return {
    ok := violations.isEmpty
    modules := modNames.map (·.toString)
    theoremCount := sortedThms.size
    theorems := sortedThms
    violations := violations
    warnings := warnings
  }

/-- Re-check every non-stdlib constant with the Lean kernel (lean4checker-style replay). -/
private def kernelReplay (env : Environment) (stdMods : NameSet) : IO (Option String) := do
  let mut baseImports : Array Import := #[]
  let mut seenImports : NameSet := {}
  let mut newConsts : Std.HashMap Name ConstantInfo := {}
  for modName in env.header.moduleNames, modData in env.header.moduleData do
    if stdMods.contains modName then
      continue
    for imp in modData.imports do
      if stdMods.contains imp.module && !seenImports.contains imp.module then
        seenImports := seenImports.insert imp.module
        baseImports := baseImports.push { module := imp.module }
    for n in modData.constNames, ci in modData.constants do
      newConsts := newConsts.insert n ci
  if newConsts.isEmpty then
    return none
  try
    let baseEnv ← importModules baseImports {}
    discard <| baseEnv.toKernelEnv.replay newConsts
    return none
  catch e =>
    return some e.toString

def main (args : List String) : IO UInt32 := do
  let rawArgs := match args with
    | "--" :: rest => rest
    | rest => rest
  let mut modStrs : Array String := #[]
  let mut fnStrs : Array String := #[]
  let arr := rawArgs.toArray
  let mut i := 0
  while i < arr.size do
    let a := arr[i]!
    if a == "--bindings" && i + 1 < arr.size then
      let parts := (arr[i + 1]!.splitOn ",").map (fun x => x.trimAscii.toString) |>.filter (fun x => !x.isEmpty)
      for p in parts do
        fnStrs := fnStrs.push p
      i := i + 2
    else
      modStrs := modStrs.push a
      i := i + 1
  if modStrs.isEmpty then
    IO.eprintln "Usage: lake env lean --run ldd-audit.lean -- [--bindings Fn1,Fn2] <Module1> [Module2 ...]"
    return 2
  let modNames := modStrs.map String.toName
  let boundFns := fnStrs.map String.toName
  initSearchPath (← findSysroot)
  let imports := modNames.map (fun m => { module := m : Import })
  let env ← importModules imports {}
  let stdMods ← computeStdlibModules env
  let ctx : Core.Context := {
    fileName := "<ldd-audit>"
    fileMap := default
  }
  let state : Core.State := { env := env }
  let (report, _) ← (auditModules env stdMods modNames boundFns).toIO ctx state
  let report ← match ← kernelReplay env stdMods with
    | none => pure report
    | some err =>
      let firstLine := (err.splitOn "\n").headD err
      pure { report with
        ok := false
        violations := report.violations.push {
          kind := "kernel_replay_failed"
          decl := ", ".intercalate (modNames.toList.map (·.toString))
          detail := s!"Lean kernel rejected a declaration on replay (possible debug.skipKernelTC / unchecked metaprogrammed declaration): {firstLine}"
        } }
  IO.println (toJson report).compress
  return if report.ok then 0 else 1
