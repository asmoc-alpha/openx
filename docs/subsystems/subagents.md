# Subagents

English | [中文](subagents.zh.md)

The `task` tool delegates a self-contained piece of work to a child agent with its own
context window.

## Agent types

Builtin types:

- `general-purpose` — all tools except `task` and `ask_user`
- `explore` — read-only tools (`read_file`, `grep`, `glob`, `list_directory`, …)

Custom subagents live in `<workspace>/.openx/agents/*.md` — minimal `key: value`
frontmatter plus a body that becomes extra system prompt:

```markdown
---
name: reviewer
description: Reviews code for quality issues.
tools: read_file, grep, glob
model: gpt-4o-mini
---

You are a strict code reviewer. Focus on correctness, readability, and tests.
Report findings as a numbered list with file:line references.
```

`tools` is an optional comma-separated allowlist (omit for all tools); `model` is an
optional override (omit to inherit the parent's). Children share the parent's console,
permission rules, hooks, and background-task registry — and they cannot spawn their own
subagents (no nesting).

## Structured output

Pass the `task` tool a `schema` (a JSON Schema object) and the sub-agent is contracted
to deliver its result by calling the `structured_output` tool exactly once, with `data`
conforming to the schema — plain-text final answers are discarded. Validation failures
are reported back to the sub-agent as tool errors, so it corrects and retries within the
same run. On success the `task` tool returns the validated object as a JSON string
(instead of free text); a sub-agent that finishes without ever calling
`structured_output` is reported as a failure. In workflows, `agent(prompt, schema=...)`
hands the script the validated **Python object** directly — no parsing needed.

## Live status deck

While the agent streams, a status deck updates in real time (5 Hz), split across the
input frame — the **Plan** and **Queue** panels render **above** it, the **Agents**
rows render **under** it:

- **Plan panel** — the agent's todos as a checklist: `✓` done (green), a spinner plus
  the task's `activeForm` while in progress, `○` pending; long lists collapse to six
  rows plus `+N more`. Once **every** item is complete the panel folds into a single
  summary row (`✓ Plan 3/3`), handing the space back to the response.
- **The turn's state lives in the Plan header** — `Plan <your request> 1/3
  (✻ Answering… 3.4s · esc to interrupt)`. The separate `Answering…` row that used
  to sit below the deck is gone: the request is what the plan is *for*, and the
  parenthesis says which turn is running and how far along — two facts about the
  same row's subject. Writing them as two rows left two places that could
  disagree, plus a row of viewport. With no plan on screen (only a queue, or no
  deck at all) the state line returns to its own row; `plan_queue`'s second return
  value says which happened, so nothing has to guess.
- **Agents rows** — one row per running sub-agent (`task` tool or workflow) plus a
  leading main-agent entry: spinner, task name, tool count, elapsed time; `✓`/`✗`
  when finished. Rows collapse past four agents. A **running** agent gets one extra
  indented activity line under its row (`⎿ read_file(path=src/auth.py)`) showing
  what it is doing right now — finished agents show none. There are **no numbers**:
  the two-cell marker (`❯ ` / `  `) is a cursor, not an index, so the panel never
  begs to be counted — and the main entry is labelled with what the main agent is
  doing (the in-progress todo's `activeForm`), because "which agent is which" is a
  worse question than "who is doing what".

The spinner is the Claude Code star family (`· ✢ ✳ ✶ ✻ ✽`, 120 ms per frame). When a
turn ends, a completion line lands in the transcript: `✻ Cooked for 12.3s`, with the
past-tense verb picked at random.

Press **Ctrl-O** during streaming to cycle the main response area into a sub-agent's
detail view (its captured tool activity and text) and back. The deck disappears when
the turn ends; the short-terminal budget trims it before it can crowd out the response.

The full-screen surface (the default) reaches the same detail view with `Ctrl+O` /
`Alt+0…9`, or by **clicking the Agents row**; there the rows come from the same
`ui/_deck.py` builders and the view replaces the transcript instead of the inline
`Live` body — see [Full-screen TUI](tui.md#agent-detail-view).

## See also

- [Workflows](workflows.md) — orchestrate many sub-agents deterministically
- [Modes & permissions](../user/guide/modes-permissions.md) — children snapshot the parent's mode
