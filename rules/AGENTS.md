# Lean-Driven Development (LDD)

- Check whether the repository contains an `ldd.json` manifest or a `formal/` Lean 4 directory before modifying pure business-logic modules.
- When starting a new business-logic ticket or modifying modules mapped in `ldd.json`, load and follow the `lean-driven-development` skill.
- Never introduce `sorry`, `admit`, `native_decide`, custom `axiom`s, `@[implemented_by]`, `@[extern]`, `unsafe`, or `partial` definitions in verified Lean specifications.
- Run `ldd verify` (and `ldd verify --live` + `ldd audit` when Lean files change) before concluding work on verified modules.
