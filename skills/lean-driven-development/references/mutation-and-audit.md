# Kernel Audit & Mandatory Mutation Check

## What `ldd audit` Checks

`scripts/ldd-audit.lean` inspects the compiled Lean 4 environment (`Lean.importModules`) for all target `auditModules` and transitively traverses non-stdlib dependencies:
1. **Standard axioms only:** Every theorem's axiom closure (`Lean.collectAxioms`) must be a subset of `{propext, Classical.choice, Quot.sound}`. Catches `sorry`, `admit` (`sorryAx`), `native_decide` (`Lean.ofReduceBool`, `Lean.trustCompiler`), and custom `axiom` declarations.
2. **Compiler override closure:** Checks `Lean.Compiler.getImplementedBy?` and `Lean.isExtern` on all non-stdlib declarations (filtering Lean 4 compiler-generated enum `.ctorIdx` helpers). Prevents swapping compiled oracle runtime code while leaving kernel proofs untouched.
3. **`unsafe` / `opaque` / `partial`:** Flags `ConstantInfo.isUnsafe` and `.opaqueInfo` in non-stdlib code.
4. **Theorem signature lockfile:** Compares canonical `Meta.ppExpr` types and theorem names against `formal/theorems.lock.json` so deleted, renamed, or weakened theorem statements fail CI unless explicitly updated (`ldd audit --update-lock`).

## Deprecation Warnings Note

Avoid forcing `warningAsError = true` in `lakefile.toml` unless you budget for fixing newly deprecated stdlib lemmas on every Lean toolchain upgrade.

## Mandatory Adoption Mutation Protocol

When first adopting LDD on a module:
1. Flip at least one boundary comparison (`<` → `<=`) in the host pure function and run `ldd verify` + `ldd verify --live`. Confirm failure.
2. Invert a priority or boolean guard and confirm failure.
3. Change a fallback/default branch and confirm failure.
4. Revert all deliberate mutations and re-run `ldd verify --live`.
