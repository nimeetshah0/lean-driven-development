# Lean-Driven Development (LDD) Plugin

[![CI](https://github.com/nimeetshah0/lean-driven-development/actions/workflows/ci.yml/badge.svg)](https://github.com/nimeetshah0/lean-driven-development/actions/workflows/ci.yml)

Spec-first Lean 4 verification, kernel auditing, and cross-language conformance for TypeScript and Elixir business logic.

## What Is in v0.1

- **Agent Skill (`skills/lean-driven-development/SKILL.md`):** Step 0 Lean-vs-PBT triage, ticket interview, pure-core boundary isolation, Lean spec authoring, **example-based oracle sign-off**, zero-Lean vector tests, and mandatory adoption mutation checks.
- **Kernel Auditor (`scripts/ldd-audit.lean`):** Checks compiled `.olean` environments for `sorryAx`, `native_decide` (`Lean.ofReduceBool`/`Lean.trustCompiler`), custom axioms, `@[implemented_by]`, `@[extern]`, `unsafe`, `partial`/`opaque`, and theorem signature lockfile drift.
- **`ldd` CLI (`bin/ldd`):** Zero-dependency Python 3.9+ CLI with `init`, `adopt`, `audit`, `verify`, and `doctor`.
- **Language Templates (`scripts/templates/`):**
  - Strict line-streaming NDJSON Lean 4 oracle (`StrictJson.lean` rejecting unknown keys)
  - TypeScript runner (`node formal/ts_verify.mjs`)
  - Standalone Elixir runner (`mix run --no-start formal/elixir_verify.exs`, bypassing app/Ecto boot)

> **Scope note (v0.1):** Lifecycle hooks and local telemetry are intentionally omitted in v0.1 while validating the core spec-first workflow on initial TypeScript and Elixir tickets.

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
# Greenfield TypeScript or Elixir project
/path/to/plugin/bin/ldd init --lang typescript   # or --lang elixir
cd formal && lake build && cd ..
/path/to/plugin/bin/ldd audit --update-lock
/path/to/plugin/bin/ldd verify          # zero-Lean vectors check
/path/to/plugin/bin/ldd verify --live   # kernel audit + streaming differential fuzzing

# Brownfield existing Lean 4 project
/path/to/plugin/bin/ldd adopt
/path/to/plugin/bin/ldd doctor
```

## License

MIT © [Nimeet Shah](https://github.com/nimeetshah0)
