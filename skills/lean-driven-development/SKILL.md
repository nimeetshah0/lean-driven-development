---
name: lean-driven-development
description: >-
  Use when implementing or modifying pure, discrete business-logic or
  state-machine rules (billing, pricing, quotas, permissions, entitlements,
  routing, counters) or when `ldd.json` or `formal/` exists in the repo. Do NOT
  use for UI, I/O, CRUD plumbing, floating-point math, or async concurrency
  races. Drives spec-first Lean 4 verification (`ldd init`, `ldd sample`
  human-gated walkthrough, and `ldd verify --mutate` differential
  auto-fuzzing).
---

# Lean-Driven Development (LDD)

Write pure business-logic specs in Lean 4 first, get a human to sign off concrete scenarios from `ldd sample`, then implement host code verified by `ldd verify` auto-fuzzing.

**Running the CLI:** use `ldd` if it is on `PATH`, otherwise `scripts/ldd` inside this skill's directory (next to this `SKILL.md`). Always run it from the repo root; pass `--config <path>` (or set `LDD_CONFIG`) to keep `ldd.json` and `formal/` outside the repo when repo rules forbid committing them.

## Step 1: Triage & Clarify

Use LDD **as an opt-in spec-first step only** for a small, pure, discrete, high-consequence decision or state-machine core with real rule logic or open product edge cases (billing, pricing, quotas, permissions, entitlements, routing/eligibility, counters, reconciliation). Skip Lean for UI, I/O, CRUD plumbing, formatting, floating-point math, or **async concurrency / distributed race conditions** (use host unit/property tests, or TLA+/Quint model checking for concurrency/interleavings).

- **Mixed tickets (business rules + I/O/UI):** do not skip LDD — carve out only the pure decision core for Lean and keep I/O, DB, and UI in the imperative shell. Inspect existing caller/DB/API shapes first so Lean field names, units (`*Cents`, `*Ms`), and `Option` nullability match the real seam.
- Supported auto-fuzz types: `Int`, `Nat`, `Bool`, `String`, `Option`, `List`, `Array`, `structure`, nullary `inductive` enums (Lean 4 core/`Std` only, no `Mathlib`).
- Model discriminated unions / Elixir tagged tuples as a `structure` with a nullary `inductive` tag + `Option` payload fields (plus a theorem tying payload presence to the tag).
- Run `ldd init` if `ldd.json` is missing.
- Ask one focused batch of clarifying questions on: boundaries (`0`, negative, `limit ± 1`, `none`, empty lists), precedence rules, and safety invariants. In headless/supervised runs, skip a separate Q&A pause — fold open boundary questions into the Step 2 walkthrough cards so there is at most one human round-trip.

## Step 2: Lean Spec & Non-Engineer Walkthrough (`ldd sample`, HUMAN GATE)

Write pure types, decision functions, and universal safety theorems about the bound functions in `formal/<Namespace>/<Flow>.lean` **before** any host code. Forbid `sorry`, `admit`, `native_decide`, custom `axiom`, `@[implemented_by]`, `@[extern]`, `@[csimp]`, `unsafe`, `partial`, and `opaque`, including on `private` declarations.
- **One shared `formal/` Lake project per repo:** never create per-flow subprojects (`formal/<flow>/lakefile.toml`, `lean-toolchain`, `README.md`, or root barrel files). Put each new flow in **one** `.lean` file (only split if >350 lines).
- **Namespace = path:** `<Namespace>` must be the library named in `formal/lakefile.toml` (`globs = ["<Namespace>.+"]`); files outside `formal/<Namespace>/` are not built. Declare `namespace <Namespace>.<Flow>` so a binding `<Namespace>.<Flow>.fn` maps to module `<Namespace>.<Flow>`.
- **Minimal spec boundary:** Model the core decision/state-machine functions and only fields the rules actually inspect. Include pure **input parsers, unit/rate scalers, and normalizers** on the data path before the rule runs (that is where precision/unit bugs hide); keep only pass-through IDs/metadata and I/O in the shell. Omit unused `deriving` clauses (`Repr` is not needed by `ldd`).
- **High-value, compact proofs:** Prove the **hardest** cross-cutting safety invariant first (bounds, monotonicity, order independence, never-violated policies) so spec flaws fail early; skip single-`if` branch-echo lemmas. Once green, do a quick proof-golf pass (`decide`, `simp [fn]; split <;> omega`, `grind`). If a Lean LSP tool (`lean-lsp-mcp` / `lean-lsp-plugin`) is available, use it for live goal-state feedback instead of repeated full builds; if none is loaded and a proof hits multiple compile retries, mention once to the user that installing `lean-lsp-mcp` (see the plugin README for Claude Code, Codex, or Antigravity setup) speeds up proof iteration.

1. Run `ldd sample --fn <Namespace.Flow.fn> --json` (add `--input '<json>'` for tricky scenarios). It runs `lake build` + kernel audit automatically; audit warnings (e.g. `nat_saturating_sub`) appear on stderr, so read them. Never hand-simulate Lean outputs.
2. Translate the results into a **Plain-English Scenario Walkthrough** a non-engineer can read. Use no code jargon, function or theorem names, internal tags, raw JSON, or `"same as #2"` back-references. Use everyday units (`"$100"`, not `10000` cents):
   - **Decisions Worth Double-Checking (2–4 cards):** Situation / What happens / Confirm (direct yes/no question).
   - **Standard Cases (3–5 bullets):** One standalone sentence per case (setup → outcome).
3. **STOP. Wait for explicit user approval of the walkthrough before writing any host code.** If a scenario is rejected, fix the Lean spec, re-run `ldd sample`, and ask again. If no human is available (autonomous or batch run), do not proceed to Step 3; report the walkthrough as pending approval.

## Step 3: Implement Host Code & Auto-Fuzz (`ldd verify`)

Isolate pure logic in an I/O-free file (Functional Core / Imperative Shell), add a 1-line binding in `ldd.json`:
```json
{ "bindings": [{ "lean": "MyApp.Policy.decide", "host": "src/policy.ts#decide" }] }
```
Run `ldd verify` until green. It kernel-audits Lean and runs output-guided evolutionary fuzzing over 2,000+ boundary, shared-ID, and mutated inputs against both Lean and host. If it reports uncovered or thin (`<1%`) coverage on a narrow precondition — or catches a real host bug — add the counterexample to `"seedInputs": [...]` on that binding as a permanent regression seed.

**Wire the imperative shell safely:**
- Keep I/O/framework imports out of the bound core file; pass unit-safe types (e.g. branded `Cents`/`EpochMs` in TS, integer guards in Elixir) across the seam, and handle returned decision enums/actions with an exhaustive `switch` (`never` check) or `case` (no wildcard fallback) so callers cannot silently ignore an outcome.
- Add 1 thin integration test per side effect at the caller seam (do not duplicate core rule tests), and use DB idempotency (`UNIQUE`) or optimistic locking (`WHERE version = ...`) when the shell mutates shared state.

## Step 4: Mutation Check & PR Summary (New Bindings)

On a brand-new binding or first adoption, run `ldd verify --mutate --markdown` (prints a copy-pasteable PR summary). Treat `[SURVIVED]` mutants as missing coverage: add `seedInputs` or explain each survivor to the user. Inspect every call site and unbound export reported by `ldd verify`: verify each caller passes raw units/semantics matching Lean (not pre-normalized values), that a test covers the caller seam, and that no data-path parser was left unbound.

## Evidence Rules (never bypass)

- Only a full `ldd verify` (default `--cases`, no `--skip-audit`, no `--case N`) counts as final evidence; `CI=true` enforces this and rejects `--skip-audit`, `--update-lock`, `--case`, and `--cases < 2000`.
- `ldd verify` auto-creates and appends to `formal/theorems.lock.json` (with elaborated AST hashes). Never weaken, delete, or rename a locked theorem, and never run `ldd verify --update-lock <TheoremOrModule>`, without explicit user approval. Show the old and new theorem statements when asking, and always scope `--update-lock` to the approved theorem(s) only.
- Never edit the Lean spec to make a host mismatch disappear unless the user has approved the rule change (re-run Step 2).
- If a product decision or sign-off changes mid-ticket, never patch the rule in the wiring around a verified core — update the Lean spec first, re-run `ldd sample` for sign-off, then update core and wiring.

## Binding Options

Top-level `ldd.json` keys: `bindings`, `hostCommand`, `formalDir`, `lockFile`, `auditModules`. Per-binding keys: `lean`, `host`, `seedInputs`, `source`, `keyStyle`, `enumStyle`, `argStructs`.

| Host | Binding `"host"` format | Notes |
| --- | --- | --- |
| TypeScript | `"path/to/file.ts#exportName"` | Node ≥ 22.18 native type-stripping (erasable syntax, explicit `.ts` relative imports); `null` for `Option`; ints within `±(2^53 - 1)` |
| Elixir | `"MyApp.Mod.fun/1"` | Runs `mix run --no-start`; auto-maps `camelCase` ↔ `snake_case` atoms & enums; per-binding `"keyStyle"`, `"enumStyle"`, `"argStructs"` |
| Any other | Any identifier, plus **top-level** `"hostCommand": "<cmd>"` | JSON lines on stdin, `LDD_JSON:<json>` on stdout; per-binding `"source": "<file>"` enables `--mutate` |
