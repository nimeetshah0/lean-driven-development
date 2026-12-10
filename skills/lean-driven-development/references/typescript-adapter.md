# TypeScript Adapter Guide

## Two-Tier Verification

1. **Default (`ldd verify` -> `node formal/ts_verify.mjs`):**
   - Runs purely on `formal/vectors.ndjson` with **zero Lean installation required**.
   - Suitable for `npm test` / `pnpm test` and teammates without Lean.
2. **Live (`ldd verify --live` -> `ldd audit` + `node formal/ts_verify.mjs --live`):**
   - Compiles Lean, runs `ldd-audit.lean`, verifies `formal/vectors.ndjson` matches `--emit-vectors`, and streams fuzz cases over a persistent `oracle --eval` child process.

## Integration Tips

- Keep the verified TypeScript module pure (zero `chrome.*`, `fetch`, DOM, or DB imports).
- Use `fast-check` if you want property shrinking on top of the deterministic seeded fuzzer.
- Keep `node formal/ts_verify.mjs` compatible with standard Node 20+ (either `.js`/`.mjs` or compiled/tsx output if your repo targets Node <22.6).
