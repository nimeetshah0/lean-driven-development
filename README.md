# Lean-Driven Development (LDD) Plugin

[![CI](https://github.com/nimeetshah0/lean-driven-development/actions/workflows/ci.yml/badge.svg)](https://github.com/nimeetshah0/lean-driven-development/actions/workflows/ci.yml)

Spec-first Lean 4 verification, kernel auditing, and type-driven differential auto-fuzzing for TypeScript and Elixir business logic.

## How It Works

Write **only** your pure Lean spec (`formal/*.lean`), your pure TypeScript or Elixir function, and a 1-line binding in `ldd.json` — no hand-written JSON oracles, no NDJSON boilerplate, and no hand-written test vectors:

1. **Triage & Interview (`SKILL.md`):** Decide if Lean is justified, then clarify edge cases and invariants.
2. **Pure Lean Spec & Kernel Audit (`ldd audit`):** Prove rules in Lean 4; `ldd-audit.lean` checks axioms, `@[implemented_by]`, `@[extern]`, `unsafe`, `partial`/`opaque`, and theorem lockfiles.
3. **Plain-English Scenario Walkthrough (`ldd sample`):** Evaluates boundary and custom scenarios through compiled Lean so the agent can present a non-engineer-readable walkthrough for sign-off.
4. **Type-Driven Auto-Fuzzing (`ldd verify`):** Reflects Lean parameter/return types plus integer and string literal constants (`ldd-reflect.lean`), generates a hidden temporary Lean runner in `formal/.lake/`, and streams 2,000+ fuzzed inputs to both Lean and your host function (built-in TypeScript `node` and Elixir `mix run --no-start`, or any language via `hostCommand`).

> **Scope note (v0.1):** Lifecycle hooks and local telemetry are omitted in v0.1 while validating the core spec-first workflow on initial TypeScript and Elixir tickets.

## Harness Support Status

| Harness | Manifest | Verification Status |
| --- | --- | --- |
| Antigravity | `plugin.json` | Tested locally |
| Claude Code | `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json` | Manifest & skills included; pending live CLI test |
| OpenAI Codex | `.codex-plugin/plugin.json`, `.agents/plugins/marketplace.json` | Manifest & skills included; pending live CLI test |

## Install

### Claude Code
```bash
claude plugin marketplace add nimeetshah0/lean-driven-development
claude plugin install lean-driven-development@lean-driven-development
```

### Antigravity
Copy or install into `~/.gemini/config/plugins/lean-driven-development/` (or run `agy plugin install https://github.com/nimeetshah0/lean-driven-development`).

## Quickstart

```bash
/path/to/plugin/bin/ldd init --lang typescript   # or --lang elixir
/path/to/plugin/bin/ldd audit --update-lock
/path/to/plugin/bin/ldd sample
/path/to/plugin/bin/ldd verify
```

For existing Lean repositories (like `gbad`):
```bash
/path/to/plugin/bin/ldd adopt
/path/to/plugin/bin/ldd doctor
```

## License

MIT © [Nimeet Shah](https://github.com/nimeetshah0)
