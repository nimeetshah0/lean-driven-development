import Lean
import StrictJson
import __PROJECT_NAMESPACE__.DiscountPolicy

open Lean
open __PROJECT_NAMESPACE__

instance : ToJson CustomerTier where
  toJson
    | .standard => Json.str "standard"
    | .vip => Json.str "vip"

instance : FromJson CustomerTier where
  fromJson?
    | .str "standard" => .ok .standard
    | .str "vip" => .ok .vip
    | other => .error s!"Invalid CustomerTier: expected 'standard' or 'vip', got {other.compress}"

deriving instance ToJson, FromJson for DiscountInput
deriving instance ToJson, FromJson for DiscountDecision

structure OracleRequest where
  id : Option Json := none
  op : String
  input : Json
  deriving FromJson

private def evalOp (op : String) (input : Json) : Except String Json := do
  match op with
  | "evaluateDiscount" =>
    let decoded : DiscountInput ←
      StrictJson.decodeStrictObject input ["subtotalCents", "tier", "couponPercent", "hardCapPercent"]
    return toJson (evaluateDiscount decoded)
  | other =>
    throw s!"Unknown oracle op: {other}"

private def handleLine (line : String) : String :=
  match Json.parse line with
  | .error err =>
    (Json.mkObj [("ok", Json.bool false), ("error", Json.str s!"Invalid JSON: {err}")]).compress
  | .ok j =>
    match StrictJson.decodeStrictObject (α := OracleRequest) j ["op", "input"] ["id"] with
    | .error err =>
      let reqId := (j.getObjVal? "id").toOption.getD Json.null
      (Json.mkObj [("id", reqId), ("ok", Json.bool false), ("error", Json.str err)]).compress
    | .ok req =>
      let reqId := req.id.getD Json.null
      match evalOp req.op req.input with
      | .ok res =>
        (Json.mkObj [("id", reqId), ("ok", Json.bool true), ("result", res)]).compress
      | .error err =>
        (Json.mkObj [("id", reqId), ("ok", Json.bool false), ("error", Json.str err)]).compress

private def curatedBoundaryCases : List (String × DiscountInput) :=
  [ ("zero_subtotal", { subtotalCents := 0, tier := .standard, couponPercent := 20, hardCapPercent := 50 })
  , ("negative_subtotal_clamped", { subtotalCents := -500, tier := .vip, couponPercent := 25, hardCapPercent := 50 })
  , ("zero_hard_cap", { subtotalCents := 10000, tier := .vip, couponPercent := 30, hardCapPercent := 0 })
  , ("vip_hits_cap", { subtotalCents := 10000, tier := .vip, couponPercent := 45, hardCapPercent := 50 })
  , ("standard_under_cap", { subtotalCents := 10000, tier := .standard, couponPercent := 25, hardCapPercent := 50 })
  , ("coupon_over_100_clamped", { subtotalCents := 10000, tier := .standard, couponPercent := 150, hardCapPercent := 80 })
  ]

private def emitVectors : IO Unit := do
  let mut idx : Nat := 0
  for (scenario, inp) in curatedBoundaryCases do
    idx := idx + 1
    let expected := evaluateDiscount inp
    let row := Json.mkObj
      [ ("id", Json.num idx)
      , ("scenario", Json.str scenario)
      , ("op", Json.str "evaluateDiscount")
      , ("input", toJson inp)
      , ("expected", toJson expected)
      ]
    IO.println row.compress

private def describe : IO Unit := do
  let doc := Json.mkObj
    [ ("protocolVersion", Json.num 1)
    , ("ops", Json.arr #[
        Json.mkObj
          [ ("name", Json.str "evaluateDiscount")
          , ("requiredKeys", Json.arr #[Json.str "subtotalCents", Json.str "tier", Json.str "couponPercent", Json.str "hardCapPercent"])
          ]
      ])
    ]
  IO.println doc.compress

partial def streamLoop (stdin stdout : IO.FS.Stream) : IO Unit := do
  let line ← stdin.getLine
  if line.isEmpty then
    return ()
  let trimmed := line.trimAscii.toString
  if !trimmed.isEmpty then
    stdout.putStrLn (handleLine trimmed)
    stdout.flush
  streamLoop stdin stdout

def main (args : List String) : IO UInt32 := do
  if args.contains "--describe" then
    describe
    return 0
  if args.contains "--emit-vectors" then
    emitVectors
    return 0
  if args.contains "--eval" then
    let stdin ← IO.getStdin
    let stdout ← IO.getStdout
    streamLoop stdin stdout
    return 0
  IO.eprintln "Usage: oracle [--describe | --emit-vectors | --eval]"
  return 2
