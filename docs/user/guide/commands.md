# Commands

English | [中文](commands.zh.md)

Two surfaces: slash commands inside the REPL, and machine-readable output for
headless / CI runs.

## Interactive commands

All commands registered in the REPL (see `openx/cli/commands.py`):

| Command | Description |
|---------|-------------|
| `/quit` (aliases `/exit`, `/q`) | Exit OpenX |
| `/help` | Show all available commands |
| `/clear` | Clear screen and conversation history |
| `/model [<group>]` / `/model <group>:<role>` | List/switch model groups or set a role's model (`main`/`exec`/`mini`/`modal`) |
| `/workspace <path>` | Change workspace directory |
| `/auto-approve` | Toggle auto-approve mode |
| `/mode [mode]` | Show or switch permission mode (manual / auto / plan / goal) |
| `/goal [objective\|off]` | Pursue an objective to verifiable completion: clarify the contract → plan/execute → compare by re-running the verification commands (3 failed comparisons = goal failed). No argument shows the phase/attempt state; `off` stops it |
| `/explore` | Show project overview |
| `/image <path>` | Load and analyze an image file |
| `/clipboard` | Paste and analyze a clipboard screenshot |
| `/init` | Create an OPENX.md instruction file |
| `/instructions` | Show loaded instruction files (OPENX.md / AGENT.md / AGENTS.md) |
| `/memory` | Show all stored memories |
| `/remember <fact>` | Save a fact to persistent memory |
| `/forget <name>` | Delete a memory by name |
| `/permissions` (alias `/perms`) | Show and manage stored permission rules, plus the **run-scoped** approval packages granted during the current message (labelled — they expire, they are never written to `settings.json`) |
| `/hooks` | Show configured hooks |
| `/ledger` | Show the global decision ledger (cross-session) and verify its hash chain |
| `/scaffolds [retire\|restore] [name]` | List scaffolds; retire or restore one (records a cross-session decision) |
| `/composition [json]` | Show the resolved composition: bundle + skipped items + reasons (see [composition](../subsystems/composition.md)) |
| `/gaps [json\|context]` | Offline gap report: cluster recent sessions' failure modes (see [offline analysis](../subsystems/offline-analysis.md)) |
| `/assembly [json\|suggestions]` | Offline assembly report: what's loaded vs actually used (see [offline analysis](../subsystems/offline-analysis.md)) |
| `/distill [json\|save\|recall]` | Distill candidate experiences from recent sessions into memory (see [experience distillation](../subsystems/experience.md)) |
| `/mcp` | Show MCP server status |
| `/skill [list\|add\|install\|show\|remove]` (alias `/skills`) | Manage `SKILL.md` instruction packs; invoke an installed one with `/<skill-name>` (see [skills](../subsystems/skills.md)) |
| `/prompt [list\|<name>\|off [name]]` (alias `/prompts`) | List or load built-in prompt packs; `off` unloads (`/prompt off` = all) — see [prompt packs](../subsystems/prompt-packs.md) |
| `/workflow [name]` (alias `/workflows`) | List or run saved workflows (`.openx/workflows/`) |
| `/todos` | Show the agent's task list |
| `/cost` | Show cumulative token usage |
| `/export-eval [path]` | Export session trajectories (with cost fields) to an eval JSONL |
| `/compact` | Summarize history to free up context |
| `/git` | Show git status |
| `/diff` | Show git diff |
| `/config` | Show/edit the active model group (model, shared API key/base, per-role models) |
| `/tips` | Show usage tips |
| `/release-notes` (alias `/release`) | Browse release notes — pick a version to view, or `/release <version>` |

Type `/` in the input box to browse commands with completion: filters as you type
(matches names and aliases), **↑↓** to navigate, **Tab** to complete, **Enter** to run
the selected command, **Esc** to dismiss.

Every installed skill is also registered as a `/<skill-name>` command (a builtin name is
never overridden). Running one loads that skill's instructions for the task — see
[skills](../subsystems/skills.md).

## Machine-readable output (`--output-format`)

Single-shot mode can emit JSON instead of the human-facing UI — stdout carries **only**
JSON (all human noise goes to stderr), and the exit code tells CI whether the run
succeeded (`0`) or failed (`1`).

| Format | Output |
|--------|--------|
| `text` (default) | Human-readable: banner, thinking indicator, assistant reply |
| `json` | Exactly one result object: `{"type": "result", "subtype": "success", "is_error": false, "duration_ms": …, "num_turns": …, "result": "final text", "session_id": "…", "usage": {"input_tokens": …, "output_tokens": …}}` (on failure: `"is_error": true` plus an `"error"` field) |
| `stream-json` | NDJSON events: `system/init` (model, session id, tool list), `text_delta` (assistant text increments), `tool_use` / `tool_result` (name, error flag, capped output), then the same `result` object |

```bash
# Machine-readable output for CI / scripting (single-shot only)
openx "fix the failing test in tests/test_api.py" --output-format json
openx "refactor module X" --output-format stream-json

# Chain runs: feed one session's answer into the next
SID=$(openx "analyze the auth module" --output-format json | jq -r .session_id)
```

## See also

- [Modes & permissions](modes-permissions.md) — what `/mode`, `/goal` and `/auto-approve` control
- [Sessions](sessions.md) — `--continue` / `--resume`
