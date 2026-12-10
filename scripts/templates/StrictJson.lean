import Lean

namespace StrictJson

/-- Rejects non-objects, missing required keys, and any unknown keys (which Lean's derived `FromJson` ignores by default). -/
def requireExactKeys (j : Lean.Json) (required : List String) (optional : List String := []) : Except String Unit := do
  let obj ← j.getObj?
  let allowed := required ++ optional
  for (k, _) in obj.toArray do
    if !allowed.contains k then
      throw s!"Unknown JSON field '{k}'"
  for req in required do
    match obj.get? req with
    | none => throw s!"Missing required JSON field '{req}'"
    | some _ => pure ()

/-- Decodes a JSON object strictly using `FromJson` after verifying exact allowed keys. -/
def decodeStrictObject [Lean.FromJson α] (j : Lean.Json) (required : List String) (optional : List String := []) : Except String α := do
  requireExactKeys j required optional
  Lean.fromJson? j

end StrictJson
