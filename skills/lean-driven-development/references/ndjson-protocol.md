# NDJSON Oracle Protocol (v1)

## CLI Contract

Every LDD Lean oracle binary supports three flags:
- `--describe`: prints JSON metadata (`{"protocolVersion": 1, "ops": [...]}`)
- `--emit-vectors`: prints curated boundary/signed-off NDJSON test cases (`{"id": 1, "scenario": "...", "op": "...", "input": {...}, "expected": {...}}`)
- `--eval`: reads NDJSON requests **line by line** (`stdin.getLine`) and immediately writes + flushes one NDJSON response line (`stdout.putStrLn` + `stdout.flush`)

**Never** use `stdin.readToEnd` in `--eval`: Erlang/Elixir `Port.open` cannot half-close stdin natively, so `readToEnd` deadlocks persistent Elixir workers.

## Request & Response Envelope

Request:
```json
{"id": 1, "op": "evaluateDiscount", "input": {"subtotalCents": 10000, "tier": "vip", "couponPercent": 45, "hardCapPercent": 50}}
```

Success response:
```json
{"id": 1, "ok": true, "result": {"appliedPercent": 50, "finalCents": 5000, "capped": true}}
```

Error response:
```json
{"id": 1, "ok": false, "error": "Unknown JSON field 'extraKey'"}
```

## Strict Decoding Rules

Lean 4's `deriving FromJson` fails on missing required fields, **but silently ignores unknown keys** and treats missing `Option` fields as `none`. Always wrap decoding with `StrictJson.decodeStrictObject`:
1. Reject any key not in `required ++ optional`.
2. Reject any missing key in `required`.
3. Echo request `id` on every response and assert `resp.id == req.id` in the host runner.
4. Keep integers within JS IEEE-754 safe range (`±(2^53 - 1)`) or encode large integers as strings.
