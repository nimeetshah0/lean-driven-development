# Lean-Driven Development (LDD) Plugin

[![CI](https://github.com/nimeetshah0/lean-driven-development/actions/workflows/ci.yml/badge.svg)](https://github.com/nimeetshah0/lean-driven-development/actions/workflows/ci.yml)

Spec-first Lean 4 verification, kernel auditing, and type-driven differential auto-fuzzing for TypeScript, Elixir, and any host language (`hostCommand`).

## How It Works

Write **only** your pure Lean spec (`formal/*.lean`), your pure host function, and a 1-line binding in `ldd.json` (`{"bindings": [{"lean": "...", "host": "..."}]}`):

1. **Triage & Clarify (`SKILL.md`):** Decide if Lean is justified, then clarify boundaries, precedence, and invariants.
2. **Pure Lean Spec & Non-Engineer Walkthrough (`ldd sample`):** Runs `lake build` + kernel audit (`ldd-audit.lean` checks axioms, `@[implemented_by]`, `@[extern]`, `unsafe`, `partial`/`opaque`), then evaluates boundary and custom `--input` scenarios through compiled Lean for plain-English sign-off.
3. **Output-Guided Auto-Fuzzing (`ldd verify`):** Audits Lean, reflects parameter/return types plus integer and string literal constants (`ldd-reflect.lean`), generates a hidden temporary Lean runner in `formal/.lake/`, and runs output-guided evolutionary fuzzing with per-case shared value pools across 2,000+ inputs against both Lean and your host function (built-in TypeScript `node` and Elixir `mix run --no-start`, or any language via `hostCommand`). Emits uncovered/thin-coverage warnings and supports optional `"seedInputs"` per binding in `ldd.json`.
4. **Automated Mutation Check (`ldd verify --mutate`):** Tests host-code mutations in memory/temp copies without modifying your repo files.

## Harness Support Status

| Harness | Manifest | Verification Status |
| --- | --- | --- |
| Antigravity | `plugin.json` | Tested locally |
| Claude Code | `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json` | Manifest & skills included |
| OpenAI Codex | `.codex-plugin/plugin.json`, `.agents/plugins/marketplace.json` | Manifest & skills included |

## Install

### Claude Code
```bash
claude plugin marketplace add nimeetshah0/lean-driven-development
claude plugin install lean-driven-development@lean-driven-development
```

### Antigravity
Install into `~/.gemini/config/plugins/lean-driven-development/` (or run `agy plugin install https://github.com/nimeetshah0/lean-driven-development`).

## Quickstart

```bash
/path/to/plugin/bin/ldd init                     # or: ldd init --example typescript|elixir
/path/to/plugin/bin/ldd sample --fn MyApp.Mod.fn
/path/to/plugin/bin/ldd verify --mutate
```

## License

MIT © [Nimeet Shah](https://github.com/nimeetshah0)
