# Lean-Driven Development (LDD) Plugin

[![CI](https://github.com/nimeetshah0/lean-driven-development/actions/workflows/ci.yml/badge.svg)](https://github.com/nimeetshah0/lean-driven-development/actions/workflows/ci.yml)

Spec-first Lean 4 verification, kernel auditing, and type-driven differential auto-fuzzing for TypeScript, Elixir, and any host language (`hostCommand`).

## Engineer Workflow

```mermaid
flowchart TD
    A["New ticket or rule change"] --> B{"Pure, discrete, high-consequence decision or state core?"}
    B -- "No (UI, I/O, CRUD, floats, concurrency/TLA+)" --> C["Use unit/property tests (or TLA+/Quint for async races)"]
    B -- "Yes" --> D{"ldd.json exists in repo?"}
    D -- "No" --> E["Run ldd init (once per repo)"]
    E --> F["Clarify boundaries, precedence & safety invariants"]
    D -- "Yes" --> F
    F --> G["Write formal/<Namespace>/<Flow>.lean (types, decision fn, safety theorems)"]
    G --> H["Run ldd sample --fn ... --json (lake build + kernel audit + concrete scenarios)"]
    H --> I{"HUMAN GATE: Reviewer approves Plain-English Scenario Walkthrough?"}
    I -- "Needs rule change" --> G
    I -- "Approved" --> J["Implement pure host code (TS / Elixir / hostCommand) + 1-line binding in ldd.json"]
    J --> K["Run ldd verify (kernel audit + 2,000+ output-guided fuzz cases)"]
    K --> L{"Parity & coverage pass?"}
    L -- "Mismatch" --> M["Fix host code (do not alter approved spec without re-running Step 2)"]
    M --> K
    L -- "Thin coverage (<1%)" --> N["Add seedInputs in ldd.json"]
    N --> K
    L -- "Pass" --> O{"New binding or first adoption?"}
    O -- "Yes" --> P["Run ldd verify --mutate (verify mutants killed; inspect survivors)"]
    P --> Q["Open PR (CI runs ldd verify gate)"]
    O -- "No" --> Q
```

## How It Works

You write **only** three things: a pure Lean spec (`formal/<Namespace>/<Flow>.lean`), a pure host function, and a 1-line binding in `ldd.json` (`{"bindings": [{"lean": "...", "host": "..."}]}`):

1. **Triage & Clarify (`SKILL.md`):** Decide if Lean is justified, then clarify boundaries, precedence, and invariants.
2. **Pure Lean Spec & Non-Engineer Walkthrough (`ldd sample`):** Runs `lake build` + kernel audit (`ldd-audit.lean` checks axioms, `@[implemented_by]`, `@[extern]`, `unsafe`, `partial`/`opaque`), then evaluates boundary and custom `--input` scenarios through compiled Lean. The agent turns the results into a plain-English walkthrough and **waits for explicit human approval** before any host code is written.
3. **Output-Guided Auto-Fuzzing (`ldd verify`):** Audits Lean (including per-binding theorem coverage and auto-created/appended `formal/theorems.lock.json` with elaborated AST hashing), reflects parameter/return types plus integer and string literal constants (`ldd-reflect.lean`), generates a temporary Lean runner, and runs output-guided evolutionary fuzzing with per-case shared value pools across 2,000+ inputs, against both Lean and your host function. Hosts: TypeScript via `node`, Elixir via `mix run --no-start`, or any language via `hostCommand`. Emits uncovered/thin-coverage warnings, flags unbound exports in bound files and external call sites for seam review, suggests promoting caught counterexamples into `"seedInputs"`, supports `--markdown` for a copy-pasteable PR verification summary, and enforces full verification when `CI=true`.
4. **Automated Mutation Check (`ldd verify --mutate`):** Mutates the bound host functions (and their same-file callees) and checks that the fuzz corpus kills each mutant (`--strict-mutate` fails on any survivor). File handling depends on the host:
   - **TypeScript:** each mutant is a short-lived `.ldd_mutant_*` copy written next to the original (so relative imports resolve) and deleted right after. The original file is never modified.
   - **Elixir:** mutants are compiled from a temp file in the system temp directory. The original file is never modified.
   - **`hostCommand`:** the binding's `"source"` file is edited in place for each mutant. It is restored after every mutant and on `SIGINT`/`SIGTERM`, but commit or stash first and stop file watchers on that file.

Agent guardrails (skill + `rules/AGENTS.md`):
- `--skip-audit`, `--case N` replays, and lowered `--cases` never count as final evidence.
- Theorems are never weakened or deleted, and `--update-lock <TheoremOrModule>` is never run, without explicit user approval (`--update-lock` preserves all unchanged entries verbatim and rejects changes outside its target scope).

## Requirements

- **Python ≥ 3.9** (runs `bin/ldd` or `skills/lean-driven-development/scripts/ldd` → `ldd.py`)
- **Lean 4 + `lake`** (via `elan`, `asdf`, `mise`, or Homebrew). `ldd init` pins your local Lean version in `formal/lean-toolchain`. Tested with `leanprover/lean4:v4.36.0`.
- **TypeScript hosts:** Node ≥ 22.18 (native type-stripping). Host files must use erasable TypeScript syntax (no `enum`/`namespace`) and explicit `.ts` relative imports; path aliases are not resolved. For brownfield TS repos with path aliases or extensionless imports, run via `"hostCommand": "npx tsx <skill-dir>/scripts/host_ts.mjs \"$LDD_BINDINGS_FILE\""` (or `bun`).
- **Elixir hosts:** Elixir + Mix (OTP 27 `:json`, or the `Jason` dependency on older OTP).
- **Other hosts:** any command set as top-level `"hostCommand"` in `ldd.json`.

## Harness Support Status

| Harness | Manifest | Verification Status |
| --- | --- | --- |
| Antigravity | `plugin.json`, `rules/AGENTS.md` | Tested locally |
| Claude Code | `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json` | Manifest & skills included (`bin/ldd` is added to `PATH`) |
| OpenAI Codex | `.codex-plugin/plugin.json`, `.agents/plugins/marketplace.json` | Manifest & skills included |
| Cursor, Windsurf, Gemini CLI, etc. | `skills/lean-driven-development/` | Self-contained bundle via `npx skills add` |

Where `ldd` is not on `PATH`, call it as `<skill-dir>/scripts/ldd` (or `<plugin-root>/bin/ldd`). Always run it from the directory containing `ldd.json`.

## Install

### Any Agent (`npx skills` — Cursor, Windsurf, Gemini CLI, Claude Code, Codex)
```bash
npx skills add nimeetshah0/lean-driven-development
```
Installs the self-contained `skills/lean-driven-development/` bundle (including `SKILL.md` and `scripts/ldd`).

### Claude Code
```bash
claude plugin marketplace add nimeetshah0/lean-driven-development
claude plugin install lean-driven-development@lean-driven-development
```

### OpenAI Codex
```bash
git clone https://github.com/nimeetshah0/lean-driven-development
codex plugin marketplace add ./lean-driven-development
```
Then install `lean-driven-development` from the Codex plugin directory (`/plugins`).

### Antigravity
Install into `~/.gemini/config/plugins/lean-driven-development/` (or run `agy plugin install https://github.com/nimeetshah0/lean-driven-development`).

### Optional Companion: Lean LSP (Faster Proof Iteration)
Not required, but adding [`lean-lsp-mcp`](https://github.com/oOo0oOo/lean-lsp-mcp) (requires [`uv`](https://docs.astral.sh/uv/)) gives agents live sub-second goal-state feedback instead of full `lake build` retries while writing proofs:

- **Claude Code:**
  ```bash
  claude mcp add lean-lsp -- uvx lean-lsp-mcp
  ```
- **OpenAI Codex** (updates `~/.codex/config.toml`; check with `/mcp`):
  ```bash
  codex mcp add lean-lsp -- uvx lean-lsp-mcp
  ```
- **Antigravity:** add to `~/.gemini/config/mcp_config.json` (inspect under **Additional Options (...) > MCP Servers**):
  ```json
  {
    "mcpServers": {
      "lean-lsp": {
        "command": "uvx",
        "args": ["lean-lsp-mcp"]
      }
    }
  }
  ```

## Quickstart

```bash
/path/to/plugin/bin/ldd init                     # or: ldd init --example typescript|elixir
/path/to/plugin/bin/ldd sample --fn MyApp.Mod.fn
/path/to/plugin/bin/ldd verify --mutate --markdown

# Out-of-repo mode (keeps repo clean when ldd.json / formal/ cannot be committed):
/path/to/plugin/bin/ldd init --config /tmp/ldd-ticket/ldd.json
LDD_CONFIG=/tmp/ldd-ticket/ldd.json /path/to/plugin/bin/ldd verify --mutate
```

## License

MIT © [Nimeet Shah](https://github.com/nimeetshah0)
