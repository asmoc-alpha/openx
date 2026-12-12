# Modes & permissions

English | [中文](modes-permissions.zh.md)

## Permission modes

OpenX starts in **manual** mode and switches via `/mode [manual|auto|plan|goal]`
(no argument prints the current mode). `goal` is entered with `/goal <objective>`
instead — see [Goal mode](#goal-mode).

| | manual (default) | auto | plan | goal |
|---|---|---|---|---|
| Read-only tools (read_file, grep, glob, list_directory, git_*, web_*) | run free | run free | run free | run free |
| Write tools (write_file, edit_file, shell, workflow, MCP) | **confirm every call** — stored rules, the shell whitelist and `-y` are ignored | normal flow: ask unless a stored rule / whitelist / `-y` allows | hidden from the model **and** hard-gated at the executor | normal flow (same as auto) |
| Dangerous shell commands (`config.dangerous_commands`: rm -rf, sudo, mkfs…) | always confirm | **always confirm** — never skipped by rules, whitelist or `-y`; approved → runs | blocked (plan gate) | **always confirm** (never skipped by goal mode) |

**The choose_mode flow.** When you give the agent a task that needs file changes or
commands, its first action in manual mode is a `choose_mode` prompt offering **Auto** /
**Plan** / **Stay in manual**. The choice is asked once and sticks until you switch
modes yourself; switching back to `/mode manual` re-arms it. Pure questions are answered
directly in manual mode without any prompt.

**Complex tasks enter plan mode on their own.** For a task that needs coordinated changes
across several files — a new feature, a refactor, a migration, or an approach you should
sign off on first — the agent skips the mode prompt and calls `enter_plan_mode` as its
first action (available in manual and auto mode). It prints one line saying so, then
explores read-only and submits the plan through `exit_plan_mode` for your approval. The
approval point is the plan itself, not the mode name. Small, obvious single-file changes
never take this path — the agent just does them.

**Plan mode.** Tools that modify anything are removed from the model's tool schemas
*and* gated at the executor, so the agent can only explore read-only. When it is done
exploring it calls `exit_plan_mode` with a proposed plan; you approve or reject it
interactively. Approval switches to auto mode with auto-approval enabled and the agent
executes the plan; rejection keeps it in plan mode.

**Goal mode.** `/goal <objective>` is for work that must **provably** be done, not
just attempted. It runs `auto`'s permission flow (dangerous commands still confirm),
but the work follows a three-phase convergence protocol:

1. **Clarify.** The agent interviews you with `ask_user` about what "done" looks
   like, then records a contract — expected result, acceptance criteria, and
   verification commands — and asks you to confirm or amend it in a dialog. No
   file is modified before that contract is confirmed.
2. **Plan / execute.** The objective is broken into ordered, checkable steps
   (`goal_plan`), which land in the Plan panel. Execution may loop as many tool
   rounds as it needs — bounded by the kernel's tool-round limit.
3. **Compare.** `goal_verify` **re-runs** every registered verification command
   through the normal permission flow and reads the exit codes — the model's own
   "done" does not count. All green → goal achieved, mode exits. Any failure →
   back to phase 2 with the failing list.

**Three failed comparisons end the goal** (`goal` failed, mode exits) — it never
silently drifts into open-ended work. `/goal` shows the objective, current phase,
attempt `n/3` and the last result of each verification command; `/goal off`
stops it; `/clear` stops it too. Leaving goal mode by any route (`/mode auto`,
`/goal off`, a failed comparison) marks the goal aborted/done and restores the
mode you were in. Goals are never persisted across sessions, and goal mode is
not available in single-shot / headless runs — there is nobody to confirm the
contract with.

**Watching a goal converge in the browser.** Under `openx serve` the task panel
opens with a **goal card** that reports the same state `/goal` does in the
terminal: current phase, attempt `n/3`, turns consumed, **loop count** (tool
round trips — the accumulated total and the current turn's live count are shown
separately, never merged into one impressive-looking number), the contract, and
the latest measured result of every verification command (`✓` exit 0 / `✕`
failed / `○` not compared yet). The steps `goal_plan` produces also land in the
plan section, whose header names the attempt they belong to. Once the goal
settles the card goes away — reloading the page will not resurrect a stale card
from a past goal.

**Notes.** Single-shot / headless runs (`openx "..."`) force auto mode so permission
dialogs can't block on non-TTY stdin, and `enter_plan_mode` is disabled there — nobody
can approve a plan, so the tool is not even offered to the model. Subagents snapshot the parent's mode at spawn
time (a manual parent's children still confirm writes). Mode is never persisted across
sessions — every start is a fresh manual consent.

## Permission tiers

OpenX has a three-tier permission system:

- **Allow** — Always runs (reading files, listing directories, grep, git status)
- **Ask** — Prompts for confirmation (writing files, shell commands, MCP tools)
- **Deny** — Always blocked (`rm -rf`, `sudo`, fork bombs, etc.)

When you approve a prompt you can choose "don't ask again" — the rule is stored and
managed with `/permissions` (`/permissions rm <pattern>`, `/permissions clear`). Use
`--auto-approve` or `/auto-approve` to skip prompts entirely.

## Approval packages

One model turn often wants a dozen similar things: `git status`, `git diff`,
`git log` — or edits to five files in the same directory. Asking about each one
separately trains you to press Enter without reading. So calls that share a
**family** are bundled: one dialog lists every member, and one click approves the
bundle.

What counts as a family:

| call | family |
|---|---|
| `shell` / `bash` / `run_shell` | the first word of the command (`FOO=1 git …` → `git`) |
| `write_file` / `edit_file` | the directory of the target file |
| everything else (MCP and plugin tools included) | the tool name |

The prompt then offers a third choice — *Yes, allow all 3 similar "git" calls
this run* — with the members listed in the body. It sits **above** *No, don't
run*, so one extra `↓` lands on a wider grant rather than turning a rejection
into an approval. Rejecting a bundle rejects its siblings too: they are already
in front of you in the same list.

**What a package can never do.** It authorises the calls you were just shown, and
nothing more:

- **Dangerous commands are never bundled.** `rm -rf`, `sudo`, `mkfs`… keep
  prompting one by one in every mode. The bundle option is not merely disabled
  afterwards — it is **withheld** on a dangerous call, and a dangerous sibling is
  never listed among the members a bundle covers (it will prompt on its own).
- **A PreToolUse hook still vetoes.** Policy is decided before the package is
  even consulted.
- **The plan-mode gate and stored `deny` rules still hold.**
- **It does not survive the message.** The grant lives in memory for the rest of
  the current run (one user message → final answer) and is dropped when the next
  message starts. Staying allowed across sessions is what `/permissions` and
  "don't ask again" are for. These are deliberately two channels: a remembered
  decision versus a decision made *now* about a list you just read. `/permissions`
  shows both and labels the run-scoped ones.

Subagents keep their own grant set: a package you approved on the parent's behalf
was never shown to you for a child's command, so it cannot authorise one. Manual
mode still refuses to store rules yet **does** offer the package choice — you
declined caching, not this batch.

Headless runs (`openx "..."`, `--output-format stream-json`) never offer packages:
the NDJSON reply carries a single `allowed` bit, and an option that cannot be
pressed is a lie. Under goal mode each automatic continuation is a new run, so a
long goal re-asks instead of inheriting a blanket approval.

## What the approval prompt shows

The prompt leads with what is actually about to happen, never with raw JSON
arguments:

- **Write / edit tools** render the change as a syntax-highlighted diff
  (`path`, `+N −M`, and the changed lines).
- **Everything else** renders a parameter preview: one bright line for the thing
  itself — `$ <command>` for `shell`, the path for file tools, the pattern for
  `grep`, the remote tool name for MCP — followed by up to a couple of dim
  `· key: value` lines that disambiguate it (`· cwd: openx/`, `· timeout: 120s`,
  `· server: github`). Anything longer collapses into `· … +N more`.
- Unknown tools (third-party plugin tools, MCP servers with custom schemas) fall
  back to one `key: value` line per argument — still readable, still never JSON.

The same body is rendered by all four surfaces (inline dialog, streaming panel
below the input box, full-screen TUI modal, `openx serve`'s browser dialog), so
what you approve looks the same wherever you approve it.

## See also

- [Commands](commands.md) — `/mode`, `/goal`, `/auto-approve`, `/permissions`
- [Hooks](../../subsystems/hooks.md) — PreToolUse hooks can also block calls
