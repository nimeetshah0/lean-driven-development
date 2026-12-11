# Elixir Guide

## Binding Format

In `ldd.json`:
```json
{
  "schemaVersion": 1,
  "formalDir": "formal",
  "lang": "elixir",
  "bindings": [
    {
      "lean": "MyApp.DiscountPolicy.evaluateDiscount",
      "host": "MyApp.DiscountPolicy.evaluate_discount/1"
    }
  ]
}
```

## Automatic Elixir Conventions

`ldd` invokes your Mix project via:
```bash
mix run --no-start <plugin>/scripts/host_elixir.exs -- <bindings-json>
```
Using `mix run --no-start` completely avoids running `test/test_helper.exs`, so `Application.ensure_all_started` and Ecto SQL sandboxes never boot.

By default, `ldd`'s Elixir runner automatically handles:
- `camelCase` Lean struct fields ↔ `snake_case` atom keys in Elixir maps (override per binding with `"keyStyle": "snake_string"` or `"camel_string"`).
- Lean enum constructor names (`"vip"`) ↔ Elixir atoms (`:vip`) (override with `"enumStyle": "string"`).
- Optional Elixir structs as inputs via `"argStructs": ["MyApp.DiscountInput"]` on the binding.
- OTP 27+ built-in `:json` with automatic fallback to `Jason` (no `mix.exs` edits needed).
