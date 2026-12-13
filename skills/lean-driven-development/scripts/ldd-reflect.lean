import Lean

open Lean

inductive ReflectedType where
  | int
  | nat
  | bool
  | string
  | option (inner : ReflectedType)
  | list (isArray : Bool) (inner : ReflectedType)
  | enum (name : String) (ctors : Array String)
  | struct (name : String) (fields : Array (String × ReflectedType))
  deriving Inhabited

partial def ReflectedType.toJson : ReflectedType → Json
  | .int => Json.mkObj [("kind", Json.str "int")]
  | .nat => Json.mkObj [("kind", Json.str "nat")]
  | .bool => Json.mkObj [("kind", Json.str "bool")]
  | .string => Json.mkObj [("kind", Json.str "string")]
  | .option inner => Json.mkObj [("kind", Json.str "option"), ("inner", inner.toJson)]
  | .list isArray inner =>
    Json.mkObj [("kind", Json.str "list"), ("isArray", Json.bool isArray), ("inner", inner.toJson)]
  | .enum name ctors =>
    Json.mkObj [("kind", Json.str "enum"), ("name", Json.str name), ("ctors", Json.arr (ctors.map Json.str))]
  | .struct name fields =>
    let fs := fields.map (fun (f, t) => Json.mkObj [("name", Json.str f), ("type", t.toJson)])
    Json.mkObj [("kind", Json.str "struct"), ("name", Json.str name), ("fields", Json.arr fs)]

instance : ToJson ReflectedType where
  toJson := ReflectedType.toJson

structure ParamInfo where
  name : String
  type : ReflectedType
  deriving ToJson

structure FunctionInfo where
  name : String
  params : Array ParamInfo
  returnType : ReflectedType
  literals : Array Int
  stringLiterals : Array String
  deriving ToJson

structure ReflectReport where
  ok : Bool
  modules : Array String
  functions : Array FunctionInfo
  deriving ToJson

private partial def reflectExprType (e : Expr) : MetaM ReflectedType := do
  let e ← Meta.whnf e
  let (fn, args) := e.getAppFnArgs
  if fn == ``Int && args.isEmpty then
    return .int
  if fn == ``Nat && args.isEmpty then
    return .nat
  if fn == ``Bool && args.isEmpty then
    return .bool
  if fn == ``String && args.isEmpty then
    return .string
  if fn == ``Option && args.size == 1 then
    return .option (← reflectExprType args[0]!)
  if fn == ``List && args.size == 1 then
    return .list false (← reflectExprType args[0]!)
  if fn == ``Array && args.size == 1 then
    return .list true (← reflectExprType args[0]!)

  let env ← getEnv
  if args.isEmpty then
    if Lean.isStructure env fn then
      let mut fields : Array (String × ReflectedType) := #[]
      -- Flatten `extends` parents so the JSON shape is `{a, b}` rather than `{toBase: {a}, b}`.
      for fieldName in Lean.getStructureFieldsFlattened env fn (includeSubobjectFields := false) do
        let owner := (Lean.findField? env fn fieldName).getD fn
        let projName := (Lean.getProjFnForField? env owner fieldName).getD (owner ++ fieldName)
        let some projInfo := env.find? projName
          | throwError s!"Missing projection '{projName}' for structure '{fn}'"
        let fieldTy ← Meta.forallTelescope projInfo.type fun _ body => reflectExprType body
        fields := fields.push (fieldName.toString, fieldTy)
      return .struct fn.toString fields

    if let some (.inductInfo ind) := env.find? fn then
      if ind.numParams == 0 && ind.numIndices == 0 then
        let mut ctors : Array String := #[]
        let mut allNullary := true
        for ctorName in ind.ctors do
          let some (.ctorInfo ctor) := env.find? ctorName
            | throwError s!"Missing constructor '{ctorName}'"
          if ctor.numFields != 0 then
            allNullary := false
          let shortName := match ctorName with
            | .str _ s => s
            | other => other.toString
          ctors := ctors.push shortName
        if allNullary && !ctors.isEmpty then
          return .enum fn.toString ctors

  let fmt ← Meta.ppExpr e
  throwError s!"Unsupported Lean type for auto-reflection: {fmt}"

private partial def collectExprLiterals (e : Expr) (acc : Array Int) : Array Int :=
  match e with
  | .lit (.natVal n) => acc.push (Int.ofNat n)
  | .app (.const ``Int.negSucc _) (.lit (.natVal n)) => acc.push (-(Int.ofNat (n + 1)))
  | .app f a => collectExprLiterals a (collectExprLiterals f acc)
  | .lam _ t b _ => collectExprLiterals b (collectExprLiterals t acc)
  | .forallE _ t b _ => collectExprLiterals b (collectExprLiterals t acc)
  | .letE _ t v b _ => collectExprLiterals b (collectExprLiterals v (collectExprLiterals t acc))
  | .mdata _ b => collectExprLiterals b acc
  | .proj _ _ b => collectExprLiterals b acc
  | _ => acc

private partial def collectExprStringLiterals (e : Expr) (acc : Array String) : Array String :=
  match e with
  | .lit (.strVal s) =>
    if 0 < s.length && s.length <= 64 && !s.contains '\n' && !s.contains '\r' then
      acc.push s
    else
      acc
  | .app f a => collectExprStringLiterals a (collectExprStringLiterals f acc)
  | .lam _ t b _ => collectExprStringLiterals b (collectExprStringLiterals t acc)
  | .forallE _ t b _ => collectExprStringLiterals b (collectExprStringLiterals t acc)
  | .letE _ t v b _ => collectExprStringLiterals b (collectExprStringLiterals v (collectExprStringLiterals t acc))
  | .mdata _ b => collectExprStringLiterals b acc
  | .proj _ _ b => collectExprStringLiterals b acc
  | _ => acc

private def isStdlibRoot (modName : Name) : Bool :=
  match modName.getRoot with
  | .str .anonymous root => ["Init", "Std", "Lean", "Lake", "Batteries"].contains root
  | _ => false

private def collectLiteralsClosure (env : Environment) (rootFn : Name) : Array Int × Array String := Id.run do
  let mut visited : NameSet := ∅
  let mut queue : List (Name × Nat) := [(rootFn, 0)]
  let mut lits : Array Int := #[]
  let mut strLits : Array String := #[]
  while !queue.isEmpty do
    let (n, depth) := queue.head!
    queue := queue.tail!
    if visited.contains n || depth > 6 then
      continue
    visited := visited.insert n
    let isUser := match env.getModuleIdxFor? n with
      | some idx =>
        match env.header.moduleNames[idx.toNat]? with
        | some modName => !isStdlibRoot modName
        | none => true
      | none => true
    if !isUser then
      continue
    if let some cinfo := env.find? n then
      if let some val := cinfo.value? then
        lits := collectExprLiterals val lits
        strLits := collectExprStringLiterals val strLits
      for callee in cinfo.getUsedConstantsAsSet.toList do
        if !visited.contains callee then
          queue := queue ++ [(callee, depth + 1)]
  let mut dedupInt : Array Int := #[]
  for x in lits do
    if !dedupInt.contains x then
      dedupInt := dedupInt.push x
  let mut dedupStr : Array String := #[]
  for s in strLits do
    if dedupStr.size < 50 && !dedupStr.contains s then
      dedupStr := dedupStr.push s
  return (dedupInt.qsort (· < ·), dedupStr.qsort (· < ·))

private def reflectFunction (fnName : Name) : MetaM FunctionInfo := do
  let env ← getEnv
  let some cinfo := env.find? fnName
    | throwError s!"Function '{fnName}' not found in imported Lean environment."
  let (params, retType) ← Meta.forallTelescope cinfo.type fun fvars body => do
    let mut ps : Array ParamInfo := #[]
    for fvar in fvars do
      let ldecl ← fvar.fvarId!.getDecl
      if ldecl.binderInfo.isExplicit then
        let rty ← reflectExprType ldecl.type
        ps := ps.push { name := ldecl.userName.toString, type := rty }
    let rRet ← reflectExprType body
    return (ps, rRet)
  let (lits, strLits) := collectLiteralsClosure env fnName
  return {
    name := fnName.toString
    params := params
    returnType := retType
    literals := lits
    stringLiterals := strLits
  }

private def splitCsv (s : String) : List String :=
  (s.splitOn ",").map (fun x => x.trimAscii.toString) |>.filter (fun x => !x.isEmpty)

def main (args : List String) : IO UInt32 := do
  let rawArgs := match args with
    | "--" :: rest => rest
    | rest => rest
  let mut modStrs : List String := []
  let mut fnStrs : List String := []
  let mut i := 0
  let arr := rawArgs.toArray
  while i < arr.size do
    let a := arr[i]!
    if a == "--modules" && i + 1 < arr.size then
      modStrs := modStrs ++ splitCsv arr[i + 1]!
      i := i + 2
    else if a == "--fns" && i + 1 < arr.size then
      fnStrs := fnStrs ++ splitCsv arr[i + 1]!
      i := i + 2
    else
      i := i + 1

  if modStrs.isEmpty || fnStrs.isEmpty then
    IO.eprintln "Usage: lake env lean --run ldd-reflect.lean -- --modules Mod1,Mod2 --fns Fn1,Fn2"
    return 2

  let modNames := modStrs.toArray.map String.toName
  initSearchPath (← findSysroot)
  let imports := modNames.map (fun m => { module := m : Import })
  let env ← importModules imports {}
  let ctx : Core.Context := { fileName := "<ldd-reflect>", fileMap := default }
  let state : Core.State := { env := env }
  let action : CoreM ReflectReport := Meta.MetaM.run' do
    let mut fns : Array FunctionInfo := #[]
    for fnStr in fnStrs do
      fns := fns.push (← reflectFunction fnStr.toName)
    return {
      ok := true
      modules := modStrs.toArray
      functions := fns
    }
  let (report, _) ← action.toIO ctx state
  IO.println (toJson report).compress
  return 0
