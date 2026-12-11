# TypeScript Guide

## Binding Format

In `ldd.json`:
```json
{
  "schemaVersion": 1,
  "formalDir": "formal",
  "lang": "typescript",
  "bindings": [
    {
      "lean": "MyApp.DiscountPolicy.evaluateDiscount",
      "host": "src/discount_policy.ts#evaluateDiscount"
    }
  ]
}
```

- Export pure functions using plain JSON-compatible objects, primitives, booleans, `null` (for Lean `Option`), arrays, and string literals (for Lean enums).
- Keep integers within JS IEEE-754 safe integer range (`±(2^53 - 1)`).
- Keep the bound module free of `fetch`, DOM, Chrome APIs, or DB imports so Node can dynamically import and fuzz it cleanly.
