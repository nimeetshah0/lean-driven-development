---
name: lean-driven-development
description: >-
  Spec-first Lean-Driven Development (LDD) workflow for pure business-logic
  modules in TypeScript, Elixir, or any host language via `hostCommand`. Uses
  `ldd init` for setup, `ldd sample` for kernel-audited concrete boundary
  sign-off, and `ldd verify` (with `--mutate`) for type-driven differential
  auto-fuzzing.
---

# Lean-Driven Development (LDD)

Write pure business-logic specs in Lean 4 first, validate concrete scenarios with a non-engineer via `ldd sample`, then implement host code verified by `ldd verify` auto-fuzzing.

## Step 1: Triage & Clarify

Use LDD **only** for a small, pure, discrete, high-consequence decision or state-machine core (billing, pricing, quotas, permissions, entitlements, routing/eligibility, counters, reconciliation). Skip Lean for UI, I/O, CRUD plumbing, formatting, or floating-point math — use host unit/property tests instead.

- Supported auto-fuzz types: `Int`, `Nat`, `Bool`, `String`, `Option`, `List`, `Array`, `structure`, nullary `inductive` enums (Lean 4 core/`Std` only, no `Mathlib`).
- Run `ldd init` if `ldd.json` is missing.
- Ask one focused batch of clarifying questions on: boundaries (`0`, negative, `limit ± 1`, `none`, empty lists), precedence rules, and safety invariants.

## Step 2: Lean Spec & Non-Engineer Walkthrough (`ldd sample` — HUMAN GATE)

Write pure types, decision functions, and universal safety theorems in `formal/<Namespace>/<Flow>.lean` **before** any host code. Forbid `sorry`, `admit`, `native_decide`, custom `axiom`, `@[implemented_by]`, `@[extern]`, `unsafe`, `partial`, and `opaque`.
- **One shared `formal/` Lake project per repo:** never create per-flow subprojects (`formal/<flow>/lakefile.toml`, `lean-toolchain`, `README.md`, or root barrel files). Put each new flow in **one** `.lean` file (`formal/<Namespace>/<Flow>.lean`; only split if >350 lines).

1. Run `ldd sample --fn <Module.fn> --json` (and optional `--input '<json>'` for tricky scenarios). `ldd sample` runs `lake build` + kernel audit automatically. Never hand-simulate Lean outputs.
2. Translate the results into a **Plain-English Scenario Walkthrough** readable by a non-engineer (zero code jargon, function/theorem names, internal tags, raw JSON, or `"same as #2"` back-references; use everyday units like `"$100"` instead of `10000` cents):
   - **Decisions Worth Double-Checking (2–4 cards):** Situation / What happens / Confirm (direct yes/no question).
   - **Standard Cases (3–5 bullets):** One standalone sentence per case (setup → outcome).
3. Fix the Lean spec and re-run `ldd sample` if any scenario is rejected.

## Step 3: Implement Host Code & Auto-Fuzz (`ldd verify`)

Isolate pure logic in an I/O-free file (Functional Core / Imperative Shell), add a 1-line binding in `ldd.json`:
```json
{ "bindings": [{ "lean": "MyApp.Policy.decide", "host": "src/policy.ts#decide" }] }
```
Run `ldd verify` until green (kernel-audits Lean and runs output-guided evolutionary fuzzing across 2,000+ boundary, shared-ID, and mutated inputs against both Lean and host). If `ldd verify` reports uncovered or thin (`<1%`) coverage on a narrow precondition, add `"seedInputs": [...]` to that binding in `ldd.json`.

## Step 4: Mutation Check (New Bindings)

On a brand-new binding or first adoption, run `ldd verify --mutate` so the CLI automatically tests host-code mutations without editing repo files. If the repo opts into `formal/theorems.lock.json`, run `ldd verify --update-lock` when intentionally changing theorem signatures.

## Binding Options

| Host | Binding `"host"` format | Notes |
| --- | --- | --- |
| TypeScript | `"path/to/file.ts#exportName"` | Plain JSON values, `null` for `Option`, ints within `±(2^53 - 1)` |
| Elixir | `"MyApp.Mod.fun/1"` | Runs `mix run --no-start`; auto-maps `camelCase` ↔ `snake_case` atoms & enums; optional `"keyStyle"`, `"enumStyle"`, `"argStructs"` |
| Any other | Any identifier + `"hostCommand": "<cmd>"` | JSON lines on stdin, `LDD_JSON:<json>` on stdout; optional `"source": "<file>"` for `--mutate` |
