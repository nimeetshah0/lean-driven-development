---
name: lean-driven-development
description: >-
  Spec-first Lean-Driven Development (LDD) workflow for pure business-logic
  modules in TypeScript and Elixir. Triages Lean suitability, interviews the
  engineer, writes and kernel-audits Lean 4 specifications before host code,
  presents concrete oracle examples for sign-off, and verifies host code via
  checked-in vectors, live streaming NDJSON differential fuzzing, and mutation
  checks.
---

# Lean-Driven Development (LDD)

Use this workflow to specify pure business-logic rules in Lean 4 first, verify them with Lean's kernel, get engineer sign-off on concrete oracle outputs, and then implement host-language code (TypeScript or Elixir) against those verified rules.

## Workflow Overview

```text
Step 0: Triage (Lean vs. PBT)
   │
   ▼
Step 1: Ticket Interview & Pure-Core Boundary
   │
   ▼
Step 2: Lean 4 Spec + Kernel Audit + Concrete Example Sign-Off (HUMAN GATE)
   │
   ▼
Step 3: Host Implementation + Checked-In Vectors (Zero-Lean Default)
   │
   ▼
Step 4: Live Differential Fuzzing + Mandatory Adoption Mutation Check
   │
   ▼
Step 5: Theorem Lockfile & Repo/CI Gates
```

---

## Step 0: Go / No-Go Triage Gate

Lean 4 carries real maintenance overhead (~3x code ratio in an Elixir pilot, ~4–6x including conformance harness glue in a TypeScript production app). **Do not** force every ticket into Lean.

Proceed with LDD **only** when the ticket introduces or modifies a **small, pure, discrete, high-consequence decision or state-machine core**, such as:
- Billing, pricing, discounts, quotas, entitlements, or rate-limit rules
- Permissions, role/policy matrices, routing/eligibility rules
- Counters, monotonic state transitions, or reconciliation rules
- Lean 4 core / `Std` only (no `Mathlib`)

If the task is mainly UI components, DOM/network I/O, CRUD plumbing, string/HTML formatting, or floating-point math, stop LDD and use standard host-language unit or property-based tests (`fast-check` in TypeScript, `StreamData` in Elixir).

If the repository does not have `ldd.json` yet:
- **Greenfield:** run `ldd init --lang <typescript|elixir>`
- **Existing Lean repo:** run `ldd adopt`

---

## Step 1: Ticket Interview & Pure-Core Boundary

Before writing any Lean or host code, ask one focused batch of clarifying questions about anything missing from the ticket:
1. Exact inputs, discrete states, and allowed output decisions.
2. Boundary values (`0`, negative, `limit - 1`, `limit`, `limit + 1`, `null`/`none`, empty collections).
3. Priority/precedence rules when multiple conditions apply at once.
4. Safety invariants that must **never** be violated across all inputs.

Define a **Functional Core / Imperative Shell** split upfront:
- Pure decision/transition functions live in their own pure file (no DB, HTTP, DOM, or GenServer calls).
- Imperative callers handle I/O and pass plain values into the pure core.

---

## Step 2: Lean Spec, Kernel Audit & Example-Based Oracle Sign-Off

**Write and verify Lean BEFORE writing host implementation code.**

1. Author the executable spec and universal safety theorems in `formal/<Namespace>/*.lean`.
   - Use standard `lean-toolchain` (`elan` / `asdf`).
   - Do **not** blindly set `warningAsError = true` in `lakefile.toml` unless you plan for deprecation-warning fixes on every Lean toolchain upgrade.
2. Wire the spec into the line-streaming NDJSON oracle (`formal/Oracle.lean`) using `StrictJson.decodeStrictObject` (`references/ndjson-protocol.md`). Lean's derived `FromJson` ignores unknown keys by default; `StrictJson` must reject unknown keys and missing required keys.
3. Build and run the kernel audit:
   ```bash
   cd formal && lake build
   ldd audit
   ```
   `ldd audit` inspects the compiled Lean environment (`ldd-audit.lean`) and blocks:
   - Forbidden axioms (`sorryAx`, `Lean.ofReduceBool`/`native_decide`, `Lean.trustCompiler`, custom `axiom`)
   - `@[implemented_by]` and `@[extern]` overrides in project code (which swap compiled code without changing kernel proofs)
   - `unsafe` and `opaque`/`partial` definitions in project code
4. **Example-Based Sign-Off (HUMAN GATE):**
   - Do **not** ask a TypeScript or Elixir engineer to approve raw tactic proofs or paraphrased English summaries alone—that does not break spec-mirrors-code circularity.
   - Run the compiled Lean oracle (`formal/.lake/build/bin/oracle --emit-vectors` or `--eval`) on concrete boundary scenarios (`0`, `limit - 1`, `limit`, `limit + 1`, conflicts, nulls) and present a **Concrete Example Sign-Off Table**:

     | Scenario | Input | Lean Oracle Output | Invariant Checked |
     | --- | --- | --- | --- |
     | ... | `{...}` | `{...}` | `<theorem_name>` |

   - Pause for the engineer to confirm or correct the concrete outputs. If any output is wrong, fix the Lean spec first and re-run.
   - Save the signed-off scenarios in `formal/vectors.ndjson`.

---

## Step 3: Host Implementation & Zero-Lean Vectors

1. Implement the pure host module (TypeScript or Elixir) against the approved rules and `formal/vectors.ndjson` (`references/typescript-adapter.md` or `references/elixir-adapter.md`).
2. Run `ldd verify` (vectors-only mode — **requires zero Lean installation**, keeping everyday host tests and teammate environments fast).

---

## Step 4: Live Differential Fuzzing & Mandatory Adoption Mutation Check

1. Run live kernel audit + streaming differential fuzzing:
   ```bash
   ldd verify --live
   ```
2. **Mandatory Mutation Check (on first adoption or new module creation):**
   - Deliberately introduce 2–3 realistic bugs into the pure host module (for example: flip `<` to `<=`, invert a boolean guard, remove a clamp/fallback).
   - Run `ldd verify` / `ldd verify --live` and confirm **every mutant is caught**. If a mutant survives, strengthen `formal/vectors.ndjson` and the fuzzer's boundary/variant coverage until it is killed.
   - Revert all deliberate mutations and re-run `ldd verify --live` to confirm green.

---

## Step 5: Theorem Lockfile & Repo/CI Gates

1. Update the theorem signature lockfile so code review and CI immediately surface removed or weakened theorem signatures:
   ```bash
   ldd audit --update-lock
   ```
2. Confirm `ldd doctor` passes and both `ldd verify` (zero-Lean CI) and `ldd verify --live` (Lean-enabled PR CI) pass.
3. Remind the team: `theorems.lock.json` and `ldd audit` are review/CI signals, not unbypassable security boundaries—reviewers must still inspect any PR diff touching `formal/theorems.lock.json` or `formal/vectors.ndjson`.

## Reference Guides

- [NDJSON Oracle Protocol v1](references/ndjson-protocol.md)
- [TypeScript Adapter Guide](references/typescript-adapter.md)
- [Elixir Adapter Guide](references/elixir-adapter.md)
- [Kernel Audit & Mutation Testing](references/mutation-and-audit.md)
