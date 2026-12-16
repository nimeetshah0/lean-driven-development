# Lean-Driven Development (LDD)

- These rules apply only when the current repository contains an `ldd.json` manifest or a `formal/` Lean 4 Lake project, or when the user explicitly asks for Lean-Driven Development. Otherwise ignore them and do not bootstrap LDD on your own.
- In an LDD repository, load and follow the `lean-driven-development` skill before changing a module mapped in `ldd.json` (or its Lean spec), or when starting a new business-logic ticket the user wants verified.
- Never introduce `sorry`, `admit`, `native_decide`, custom `axiom`s, `@[implemented_by]`, `@[extern]`, `@[csimp]`, `unsafe`, `partial`, or `opaque` definitions in verified Lean specifications, including on `private` declarations.
- Never weaken, delete, or rename an existing safety theorem, and never run `ldd verify --update-lock <TheoremOrModule>`, without explicit user approval.
- Running `ldd sample` is not sign-off: show the user the plain-English scenario walkthrough and wait for their explicit approval before writing or changing host code.
- If a product decision changes mid-ticket, update the Lean spec and re-sample before updating host code — never patch a changed rule in the wiring around a verified core.
- Before concluding work on verified modules, run a full `ldd verify` (and `ldd verify --mutate` on new bindings). Results from `--skip-audit`, `--case N`, or lowered `--cases` are never final evidence.
