---
name: lean-driven-development
description: >-
  Spec-first Lean-Driven Development (LDD) workflow for pure business-logic
  modules in TypeScript and Elixir. Triages Lean suitability, interviews the
  engineer, writes and kernel-audits Lean 4 specifications before host code,
  runs `ldd sample` for concrete boundary sign-off, and verifies host code via
  `ldd verify` type-driven differential auto-fuzzing and mutation checks.
---

# Lean-Driven Development (LDD)

Specify pure business-logic rules in Lean 4 first, verify them with Lean's kernel, eyeball auto-sampled Lean outputs with the engineer, and then implement TypeScript or Elixir code verified automatically by type-driven differential fuzzing (`ldd verify`).

No hand-written JSON oracles, no NDJSON boilerplate, and no hand-written test vectors are needed.

## Workflow Overview

```text
Step 0: Triage (Lean vs. PBT)
   │
   ▼
Step 1: Ticket Interview & Pure-Core Boundary
   │
   ▼
Step 2: Write Pure Lean Spec & Theorems (ldd audit)
   │
   ▼
Step 3: Auto-Sampled Sanity Check (ldd sample — HUMAN GATE)
   │
   ▼
Step 4: Implement TS/Elixir + Bind in ldd.json
   │
   ▼
Step 5: Run ldd verify (Auto-Fuzz) + Mandatory Adoption Mutation Check
   │
   ▼
Step 6: Lock Theorems (ldd audit --update-lock)
```

---

## Step 0: Go / No-Go Triage Gate

Lean 4 carries real maintenance overhead (~3x code ratio in an Elixir pilot, ~4–6x including harness code in a TypeScript production app). **Do not** force every ticket into Lean.

Proceed with LDD **only** when the ticket introduces or modifies a **small, pure, discrete, high-consequence decision or state-machine core**:
- Billing, pricing, discounts, quotas, entitlements, or rate-limit rules
- Permissions, role/policy matrices, or routing/eligibility rules
- Counters, monotonic state transitions, or reconciliation rules
- Supported types for auto-fuzzing: `Int`, `Nat`, `Bool`, `String`, `Option`, `List`, `Array`, plain `structure`s, and nullary `inductive` enums (Lean 4 core / `Std` only, no `Mathlib`)

If the task is mainly UI components, DOM/network I/O, CRUD plumbing, string/HTML formatting, or floating-point math, skip Lean and use standard host-language unit or property-based tests (`fast-check` in TypeScript, `StreamData` in Elixir).

If the repo does not have `ldd.json` yet:
- **Greenfield:** `ldd init --lang <typescript|elixir>`
- **Existing Lean repo:** `ldd adopt`

---

## Step 1: Ticket Interview & Pure-Core Boundary

Ask one focused batch of clarifying questions about anything missing from the ticket:
1. Exact inputs, discrete states, and allowed output decisions.
2. Boundary values (`0`, negative, `limit - 1`, `limit`, `limit + 1`, `null`/`none`, empty lists).
3. Priority/precedence rules when multiple conditions apply at once.
4. Safety invariants that must **never** be violated across all inputs.

Isolate a **Functional Core / Imperative Shell**:
- Pure decision/transition functions live in their own pure file (no DB, HTTP, DOM, or GenServer calls).
- Imperative callers handle I/O and pass plain values into the pure core.

---

## Step 2: Write Pure Lean Spec & Theorems

**Write and verify Lean BEFORE writing host implementation code.**

1. Author the pure types, decision function(s), and universal safety theorems in `formal/<Namespace>/*.lean` (no `import Lean`, no JSON codecs).
2. Run `ldd audit`:
   - Compiles Lean via `lake build`.
   - Audits the compiled Lean kernel (`ldd-audit.lean`) to reject `sorryAx`, `native_decide` (`Lean.ofReduceBool`/`Lean.trustCompiler`), custom axioms, `@[implemented_by]`, `@[extern]`, `unsafe`, and `partial`/`opaque`.

---

## Step 3: Plain-English Scenario Walkthrough (`ldd sample` — HUMAN GATE)

Before writing any TypeScript or Elixir code, run Lean on concrete scenarios so a **non-engineer** (product manager, ops lead, or stakeholder) can validate the rules without reading code:

1. **Ground every outcome in real Lean execution** (never hand-simulate outcomes in prose):
   ```bash
   ldd sample --json
   # Optionally test specific tricky ticket scenarios directly:
   ldd sample --json --input '{"subtotalCents":10000,"tier":"vip","couponPercent":30,"hardCapPercent":0}'
   ```
2. **Translate the Lean results into a Plain-English Scenario Walkthrough** (do **not** dump raw JSON, cramped code tables, or internal identifiers):
   - **Section 1 — Decisions Worth Double-Checking (2–4 scenario cards first):** Highlight edge cases where reasonable people could disagree (blocked records, silent removals/clamps, rule overrides):
     ```markdown
     **1. [Plain-English title of the situation]**
     - **Situation:** [Concrete business scenario in everyday units — e.g., "$100 cart", "VIP customer", "0% store cap"]
     - **What happens:** [Exact outcome computed by Lean, written in plain business language]
     - **Confirm:** [Direct yes/no question about this decision]
     ```
   - **Section 2 — Standard Cases (3–5 short bullets):** One standalone sentence per normal or boundary case (setup → outcome).
3. **Strict Readability Rules:**
   - **Zero code jargon:** No function names (`evaluateDiscount`), internal enum/error tags, Lean theorem names, raw JSON, or shorthand IDs.
   - **No back-references:** Never write `"same as #2"` — restate each scenario so it stands alone.
   - **Everyday units & domain words:** Write `"$100"` instead of `10000` cents, `"VIP customer"` instead of `tier: "vip"`.
   - Keep raw technical inputs/theorem names out of the main walkthrough (only share them if the reviewer asks).
4. If the reviewer says any scenario behaves wrongly, fix the Lean spec first and re-run `ldd sample` before writing host code.

---

## Step 4: Implement Host Code & Bind in `ldd.json`

Implement the pure TypeScript (`references/typescript-guide.md`) or Elixir (`references/elixir-guide.md`) function and add its 1-line binding to `ldd.json`:
```json
{
  "lean": "MyApp.DiscountPolicy.evaluateDiscount",
  "host": "src/discount_policy.ts#evaluateDiscount"
}
```
*(For Elixir: `"host": "MyApp.DiscountPolicy.evaluate_discount/1"`.)*

---

## Step 5: Auto-Fuzz Verification & Mandatory Mutation Check

1. Run:
   ```bash
   ldd verify
   ```
   `ldd verify` runs `ldd audit`, reflects the Lean types plus integer and string literal constants, compiles a hidden temporary Lean runner in `formal/.lake/`, and streams 2,000+ auto-generated boundary + random inputs to both Lean and your host function (TypeScript/Elixir built in, or any language via `hostCommand` in `ldd.json`) in parallel.
2. **Mandatory Mutation Check (on first adoption or new module creation):**
   - Deliberately inject 2–3 realistic bugs into the host pure function (flip `<` to `<=`, invert a boolean guard, remove a fallback).
   - Run `ldd verify` and confirm every mutant fails with a counterexample.
   - Revert all deliberate mutations and re-run `ldd verify` to confirm 100% pass.

---

## Step 6: Lock Theorems & CI Gates

1. Update the theorem lockfile so future PR diffs surface removed or weakened theorem signatures in code review and CI:
   ```bash
   ldd audit --update-lock
   ```
2. Run `ldd doctor` and confirm CI runs `ldd verify` on PRs touching `formal/**` or bound host modules.

## Reference Guides

- [TypeScript Guide](references/typescript-guide.md)
- [Elixir Guide](references/elixir-guide.md)
- [Kernel Audit & Mutation Check](references/audit-and-mutation.md)
