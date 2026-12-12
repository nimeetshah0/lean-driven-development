import Lean

open Lean

private def stdlibRoots : List String :=
  ["Init", "Std", "Lean", "Lake", "Batteries"]

private def allowedAxioms : List Name :=
  [``propext, ``Classical.choice, ``Quot.sound]

private def isStdlibModule (modName : Name) : Bool :=
  match modName.getRoot with
  | .str .anonymous root => stdlibRoots.contains root
  | _ => false

private def isCompilerGeneratedName (n : Name) : Bool :=
  if Lean.isPrivateName n || n.isInternalDetail then
    true
  else
    let s := n.toString
    s.contains "._proof_" ||
    s.contains "._sparseCasesOn_" ||
    s.contains "._impl" ||
    s.contains ".match_" ||
    s.contains ".eq_" ||
    s.contains ".inj" ||
    s.contains ".noConfusion" ||
    s.contains ".sizeOf_spec" ||
    s.contains ".recOn" ||
    s.contains ".casesOn" ||
    s.contains ".below" ||
    s.contains ".brecOn" ||
    s.contains ".induct" ||
    s.contains ".ctorIdx" ||
    s.contains ".ofNat_ctorIdx"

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

private def isUserNonStdlibDecl (env : Environment) (n : Name) : Bool :=
  match getModuleForDecl env n with
  | some modName => !isStdlibModule modName
  | none => true

private partial def collectUserClosure (env : Environment) (roots : List Name) : NameSet :=
  let rec go (queue : List Name) (visited : NameSet) : NameSet :=
    match queue with
    | [] => visited
    | n :: rest =>
      if visited.contains n then
        go rest visited
      else if !isUserNonStdlibDecl env n then
        go rest visited
      else
        let visited' := visited.insert n
        let next := match env.find? n with
          | some cinfo =>
            cinfo.getUsedConstantsAsSet.toList.filter (fun d => !visited'.contains d && isUserNonStdlibDecl env d)
          | none => []
        go (next ++ rest) visited'
  go roots ∅

private def auditModules (env : Environment) (modNames : Array Name) : CoreM AuditReport := do
  let mut rootDecls : List Name := []
  let mut userTheorems : Array (Name × ConstantInfo) := #[]

  for modName in modNames do
    match env.getModuleIdx? modName with
    | none =>
      throwError s!"Module '{modName}' not found in imported Lean environment."
    | some idx =>
      let modData := env.header.moduleData[idx.toNat]!
      for cName in modData.constNames do
        rootDecls := cName :: rootDecls
        if !isCompilerGeneratedName cName then
          if let some cinfo@(.thmInfo _) := env.find? cName then
            userTheorems := userTheorems.push (cName, cinfo)

  let closure := collectUserClosure env rootDecls
  let mut violations : Array Violation := #[]
  let mut warnings : Array AuditWarning := #[]

  for cName in closure.toList do
    if isCompilerGeneratedName cName then
      continue
    if let some cinfo := env.find? cName then
      if let .defnInfo dinfo := cinfo then
        let used := dinfo.value.getUsedConstants
        if used.any (fun u => u == ``Nat.sub || u == ``instSubNat) then
          warnings := warnings.push {
            kind := "nat_saturating_sub"
            decl := cName.toString
            detail := "Uses Nat subtraction (saturates at 0: 3 - 5 = 0); prefer Int or make clamping explicit"
          }
      if let some target := Lean.Compiler.getImplementedBy? env cName then
        violations := violations.push {
          kind := "implemented_by_override"
          decl := cName.toString
          detail := s!"Uses @[implemented_by {target}] which swaps compiled code without kernel verification"
        }
      if Lean.isExtern env cName then
        violations := violations.push {
          kind := "extern_override"
          decl := cName.toString
          detail := "Uses @[extern] FFI override outside stdlib"
        }
      if cinfo.isUnsafe then
        violations := violations.push {
          kind := "unsafe_decl"
          decl := cName.toString
          detail := "Uses unsafe declaration"
        }
      if let .opaqueInfo _ := cinfo then
        violations := violations.push {
          kind := "opaque_or_partial_decl"
          decl := cName.toString
          detail := "Uses opaque or partial definition"
        }
      if let .axiomInfo _ := cinfo then
        if !allowedAxioms.contains cName then
          violations := violations.push {
            kind := "forbidden_axiom"
            decl := cName.toString
            detail := s!"Declares custom or non-standard axiom '{cName}'"
          }

  if userTheorems.isEmpty then
    violations := violations.push {
      kind := "no_theorems"
      decl := ", ".intercalate (modNames.toList.map (·.toString))
      detail := "No theorems found in audited Lean modules; add at least one safety invariant theorem."
    }

  let mut thmInfos : Array TheoremInfo := #[]
  for (thmName, cinfo) in userTheorems do
    let axNames ← Lean.collectAxioms thmName
    let mut badAxioms : Array Name := #[]
    for ax in axNames do
      if !allowedAxioms.contains ax then
        badAxioms := badAxioms.push ax
        violations := violations.push {
          kind := "forbidden_axiom"
          decl := thmName.toString
          detail := s!"Theorem depends on non-standard axiom '{ax}'"
        }
    let trivialReason? ← Meta.MetaM.run' (Meta.forallTelescopeReducing cinfo.type fun _ body => do
      if body.isConstOf ``True then
        return some "Theorem concludes trivial `True`"
      else if let some (_, lhs, rhs) := body.eq? then
        if lhs == rhs then
          return some "Theorem concludes tautological reflexive identity `x = x`"
        else
          return none
      else
        return none)
    if let some reason := trivialReason? then
      violations := violations.push {
        kind := "trivial_theorem"
        decl := thmName.toString
        detail := reason
      }
    let typeFmt ← Meta.MetaM.run' (Meta.ppExpr cinfo.type)
    thmInfos := thmInfos.push {
      name := thmName.toString
      type := typeFmt.pretty (width := 1000000)
      axioms := axNames.map (·.toString)
    }

  let sortedThms := thmInfos.qsort (fun a b => a.name < b.name)
  return {
    ok := violations.isEmpty
    modules := modNames.map (·.toString)
    theoremCount := sortedThms.size
    theorems := sortedThms
    violations := violations
    warnings := warnings
  }

def main (args : List String) : IO UInt32 := do
  let rawArgs := match args with
    | "--" :: rest => rest
    | rest => rest
  if rawArgs.isEmpty then
    IO.eprintln "Usage: lake env lean --run ldd-audit.lean -- <Module1> [Module2 ...]"
    return 2
  let modNames := rawArgs.toArray.map String.toName
  initSearchPath (← findSysroot)
  let imports := modNames.map (fun m => { module := m : Import })
  let env ← importModules imports {}
  let ctx : Core.Context := {
    fileName := "<ldd-audit>"
    fileMap := default
  }
  let state : Core.State := { env := env }
  let (report, _) ← (auditModules env modNames).toIO ctx state
  IO.println (toJson report).compress
  return if report.ok then 0 else 1
