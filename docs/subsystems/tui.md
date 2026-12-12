# Full-screen TUI (Textual)

English | [中文](tui.zh.md)

The default interface is the **full-screen TUI** (`openx/tui/`, built on Textual):
the screen is a widget tree, so folding a thinking block is a widget property
rather than a state machine, and the framework owns layout, focus and scrolling.

`openx --inline` runs the **inline REPL** instead — the pre-TUI surface where
output accumulates in the terminal's scrollback and the input frame is redrawn
in place. That model is cheap to get right and impossible to make rich: once a
line is in the scrollback it can never be rewritten, so "collapse this thinking
block", "re-render on resize" and "show a live subagent panel" all become cursor
arithmetic against a region the program does not own. It is kept as an escape
hatch (`--inline`), not as a peer surface.

> **Status: default interface.** Streaming, collapsible thinking/tool blocks,
> `Esc` interrupt, the multi-line input line (history + slash-command menu), the
> pinned decks (plan / queue / agents / plugin panels), the navigable Agents panel
> with a subagent detail view, and the permission / plan-approval / `ask_user`
> modal dialogs all run in the app. Remaining gaps are listed under
> [Limits](#limits).

```bash
openx                          # full-screen interface (default)
openx --inline                 # inline REPL (the pre-TUI surface)
openx --tui                    # no-op compat alias for the default
python -m openx.tui            # offline demo: no model, no network
```

## Layout

```
┌ transcript ─────────────────────────── VerticalScroll ──┐
│  ❯ explain the streaming layer      ← UserMessage banner │
│  ▸ ● Thought for 3.4s            ← collapsed by default │
│  ▾ ● read_file (services/…)      ← expanded on click    │
│      1 2200 lines / watermark                           │
│  ▸ ● grep (pattern=…)                                   │
│  answer (Rich Markdown, math pre-rendered)              │
├─────────────────────────────────────────────────────────┤
│   Plan wire the decks 1/3  (✻ Answering…)   ← #plan-deck│  plan + queue
│     ✓ read the streaming layer                          │  + the turn's state
│     ✻ wire the decks                                    │   in the parens
│   Queue (1)                                             │
│     ▸ also update the docs                              │
├─────────────────────────────────────────────────────────┤
│─────────────────────────────────────────────────────────│  ← #prompt-row top
│  ❯ Ask OpenX…   (/ pops the slash-command menu)         │     #prompt-glyph + PromptEditor
│─────────────────────────────────────────────────────────│  ← #prompt-row bottom
│    auto  ·  1.2k in  ·  3.0k out                        │  ← #prompt-status
├─────────────────────────────────────────────────────────┤
│   Agents (2) · ^O or click to switch      ← #agents-deck│  agents + plugins
│  ❯ main · wiring the decks                              │
│    ✢ explore streaming · 3 tools · 4s                   │
│        ⎿  read_file(services/streaming.py)              │
│    ✓ review docs · 5 tools · 9s                         │
│  (^_^) demo-pet · frame 12                              │
└─────────────────────────────────────────────────────────┘

**The state line lives in the plan header.** While a Plan panel is on screen the
turn's state is written into the header's parenthesis —
`Plan <request> 1/3 (✻ Answering… 3.4s · esc to interrupt)`; the `#spinner` row
that used to sit between the deck and the input box folds away (`display: none`,
which takes its CSS `margin` with it). Both statements are about the same thing —
which turn is running and how far along — so printing them in two rows meant two
places that could disagree, plus a row of viewport. The row is not *lost*: with
no plan to carry it (only a queue, or no deck at all) `StatusLine` comes back, and
the inline side's `_build_renderable` subtracts `_SPINNER_ROWS` from its static
reserve while merged so the freed row goes to the transcript instead. The diagram
abbreviates the parenthesis to `(✻ Answering…)` for width; on screen it is always
the full `(✻ <label> <elapsed> · esc to interrupt)`, and the request title is the
only part that ever gets clipped (see `ui/_deck.py`).

No footer: `Ctrl+Q` / `Ctrl+R` / `Ctrl+T` still work but are never displayed
on screen (the input placeholder and the dialogs' hint lines carry the hints).

`Ctrl+O` swaps the transcript block for a subagent's detail view (`#detail` —
the screen's other `1fr` child, so the two never compete for height):

```
┌ detail ──────────────────────────────── VerticalScroll ─┐
│  explore streaming · ✻ running · 3 tools · 4s           │  ← #detail-head
│  ● read_file (services/streaming.py)                    │  ← #detail-body
│    ⎿ 1 2200 lines / watermark                           │
│    正在核对 deck 预算与视口裁剪…                          │
└─────────────────────────────────────────────────────────┘
```

The status line, the input line and both decks stay where they are, so following
up on *this* subagent is still one keystroke away.

### The layout is the inline one

The full-screen surface does not invent its own typography — it **places** what
the inline surface prints. Three things are shared by construction, so the two
surfaces cannot drift apart:

| shared source | what it owns | consumed by |
|---|---|---|
| `ui/_deck.py` | every Plan / Queue / Agents / plugin row | inline `Live` frame, `tui/deck.py::DeckView` |
| `ui/_helpers.status_text` | the input box's status row (`auto · 1.2k in · 3.0k out`) | inline `PromptMixin._status_text`, `tui/prompt.py::PromptStatus` |
| `ui/_style.py` | markers, colours, `spin_glyph()` (one absolute clock) | every surface, including `openx serve` |

What is *not* shared is the mechanism, because the two surfaces have different
tools:

- **Spacing.** The inline surface prints blank lines — in scrollback, printing
  is the only way to lay out. Here it is CSS `margin` on the block classes, so
  the gap is exactly one row regardless of what was printed before; and a blank
  `print()` never becomes a widget (`tui/app.py::_is_blank` drops standalone
  empty lines, keeps composite renderables).
- **The banner.** Inline builds a Rich `Table` whose width comes from
  `Console._terminal_width`; here it is a `UserMessage` widget whose width comes
  from the layout (the table's width is a real-terminal number, unrelated to the
  app's width — the block would be laid out too wide and clipped). Colours still
  come from `_style.py`; only the carrier differs.
- **The block skin.** `Collapsible` ships with a `hkey` top border, a `$surface`
  background and padding. Inline blocks are bare text, so all three are stripped
  in `app.py` — otherwise every block draws a `▔▔▔` rule and a dark band.
- **Chrome padding.** Every chrome widget is `padding: 0`: indentation comes from
  the shared row formats (deck header 1 space, entries 2 spaces, `⎿` result
  slot), so transcript / decks / status line / input box all start at column 0.

## The three seams

The full-screen interface does not reimplement the agent; it reroutes three
things the inline implementation already abstracted.

| Seam | Inline (`--inline`) | Default (TUI) |
|---|---|---|
| Output | `Console._console` is a Rich `Console` writing to stdout | `Console._console` is `TuiSink`: `print()` enqueues a renderable, the app mounts it as a widget |
| Input | `print_user_prompt` draws a frame and runs the prompt_toolkit editor | `print_user_prompt` delegates to `app.ask()` — the `PromptEditor` widget's next submission |
| Session | `asyncio.run(run_interactive(...))` | `run_tui` runs the app and the same REPL coroutine concurrently in **one event loop** |
| Dialogs | raw-mode menus on the tty (`ui/_components/dialogs.py`) | `ModalScreen`s over the transcript (`openx/tui/modals.py`) |

**Output.** `TuiSink` (`openx/tui/sink.py`) keeps the whole rendering layer
untouched: the ~90 `console.print_*` call sites still hand Rich renderables over,
and each one becomes a `Static`. `print()` only enqueues — a bounded queue
(4000 entries, oldest dropped with a counter, never blocking the caller) — and
the app drains it on a 30 Hz timer from the app thread. So **only one consumer
ever mutates widgets**, which is the same discipline the inline implementation
enforces for its `Live` region, with the thread moved. The measurement surface
(`render_lines` / `capture` / `width` / `height`) is served by an internal Rich
console whose file is a `StringIO`: a stray direct write lands in the buffer, not
on the screen.

**Input.** `Console.attach_tui(app)` sets `_tui`, and `print_user_prompt` returns
`await app.ask()` instead of drawing the frame. `ask()` resolves to the next
submitted text (possibly multi-line), or `None` when the interface is closed —
the same `None` the inline path returns on EOF, so `interactive.py` needs no
special case and `/quit` still exits cleanly. The widget behind it is
[`PromptEditor`](#the-input-line), not Textual's `Input`.

**Session.** `run_tui` starts the app and `run_interactive` as two tasks in the
same loop and stops both when either finishes: Ctrl+Q wakes a pending `ask()`
with `None` (REPL exits normally), and `/quit` or EOF closes the app.

`Console.detach_tui()` restores the original Rich console and the inline input
path. That is the migration escape hatch — the inline implementation stays
wired and working until stage 6 deletes it.

## Blocks

`openx/tui/blocks.py` maps the two things the inline implementation spends the
most cursor arithmetic on:

| Block | Default | Toggle | Content |
|---|---|---|---|
| `ThinkingBlock` | collapsed | click the title bar, or focus it and press Enter | plain dim `Text` — **never** Markdown (fences and backticks get reflowed) |
| `ToolBlock` | **expanded when it carries a change preview** (`edit_file` / `write_file`), collapsed otherwise | same | result text, **diff-colored** for text operations: `+` green, `-` red, `@@`/`---`/`+++` dim. With a change preview (probed before execution) the body becomes `⎿ +A −D` plus a syntax-highlighted diff instead of the raw output — the same decision `ui/_diff.py` makes for the inline transcript and for `openx serve`'s `diff` payload, so no surface can color a line the others leave white. The title carries the state dot (`○` running, `●` done, `✕` error) plus `name (summary)` |
| `ToolGroupBlock` | collapsed | same (Ctrl+T's global toggle includes it) | one summary line folding a run of **completed, successful, groupable** calls (read-only probing + shell; allowlist `ui/_helpers.GROUP_PHRASES`), e.g. `● Ran 4 commands` / `● Read 2 files, searched 1 pattern`. Expanded, it lists the members: an `● name (argument summary)` head line plus a `⎿` result preview (3 lines each, overflow as `… +N lines`). The phrasing comes from the same `group_summary` the inline fold uses — both surfaces say the same sentence |

**Content changes open by default.** A diff is the thing you came to read; folding
it behind a title line means the change costs a keystroke to see. The default is
decided once, in `ToolBlock.__init__` (`diff is None` → collapsed), so callers
never re-derive it, and `collapsed=` still wins when passed explicitly. The body
is capped at `MAX_BODY_LINES` = `ui/_diff.DIFF_DEFAULT_LINES` (40) — the *same*
number the inline transcript uses, because how much of a change is visible by
default must not depend on the surface. Ctrl+T still means "everything"
(`streaming.py::_EXPAND_HARD_CAP` = 200 inline; the widget tree just folds what
it wants). Two disciplines ride along: while a call is **running** the body shows
`running…`, never the preview diff (that change has not happened yet — same rule
as "a failed operation never shows the unapplied diff"), and a failed text
operation **keeps its expanded state** (folding it would hide the reason it
failed). Because the body grows up to 41 rows when the result lands,
`StreamView` calls `app.follow_tail()` after `set_result` — follow only if the
user was already at the bottom.

`feed()` appends tokens, `freeze(elapsed)` rewrites the title to `● Thought for
Ns`. Unlike the inline implementation, a frozen block **stays foldable** — the
widget is still there to re-render.

`UserMessage` is the fourth block: the user's turn as a full-width slab
(`#2B2F36` background, warm-white text, bold-cyan `❯`). It exists because
`Console.print_sent_message`'s inline path builds a Rich `Table` sized from
`Console._terminal_width` — the real terminal's column count, which under the
full-screen app has nothing to do with the app's width. The banner therefore
takes its width from the layout, while its colours still come from
`ui/_style.py` (its `DEFAULT_CSS` interpolates `USER_BANNER_BG`, so there is one
source for the colour). The body is appended literally, never through
`from_markup`: user input may contain `[x]`, which markup would read as a style
tag.

Code blocks are highlighted with `config.syntax_theme` (`app.syntax_theme`,
passed into `markdown_answer` and the permission dialog's diff preview) — the
same theme the inline transcript and `openx serve` use, so a code block does not
change colour because the surface changed.

## Streaming

The inline implementation renders a turn into a Rich `Live` region and pays for
it with a viewport budget, a line-commit watermark and cursor arithmetic. The
full-screen pipeline keeps the **same event stream** and none of that machinery:
`TuiStream` (`openx/tui/stream.py`) has the same surface as `StreamingService`
(`start` / `feed` / `done` / `cancel` / `pause` / `set_cancel_target` /
`esc_interrupted`), so `interactive.py` picks a backend in one place and the
wiring below it is unchanged.

`feed()` only classifies and enqueues; `StreamView` (`openx/tui/view.py`) applies
the events to widgets, and it is driven exclusively by the app's 30 Hz drain —
the same single-consumer rule as the output sink.

| Chunk from `agent.stream_run` | Widget result |
|---|---|
| `str` | appended to the current answer entry as Rich `Markdown` (math pre-rendered), re-rendered at most 10×/s |
| `StreamReasoning(text)` | a `ThinkingBlock`, mounted on the first token; frozen to `● Thought for Ns` by the first non-reasoning chunk |
| `ToolStartEvent(name, arguments, call_id)` | a `ToolBlock`, title = state dot + name + argument summary |
| `ToolResultEvent(name, output, is_error, call_id)` | the matching block flips to done/error and shows the output; groupable calls then fold into a `ToolGroupBlock` |

A tool block **closes the current answer segment**: text after a tool call starts
a new entry, mirroring the inline text/tool alternation — otherwise new text would
be spliced into the old Markdown around the block.

**Tool grouping** (`StreamView._maybe_fold`, the event-driven counterpart of the
inline `_grouped_segments`): a run of completed, successful, groupable calls folds
into one `ToolGroupBlock` summary — a probing spree spraying a dozen command blocks
across the transcript is its largest noise source. The membership rules match the
inline ones: a text segment, a write, an error, or an orphan result breaks the run
(reasoning does **not** — inline reasoning goes to a separate buffer, never into
`_segments`); a single call stays individual (`GROUP_MIN`); while any parallel
member is still running nothing folds. The group mounts at the run's first member
(not appended at the tail) and the member blocks are removed; later completions
fold into the existing group and the count grows. Unlike the inline fold, which
freezes with the scrollback and loses Ctrl+T, the widget tree can always re-render
— a group **stays clickable** to review the details.

Tool results pair by `call_id` when the provider supplies one, falling back to
"first running block with that name" (the inline rule). Parallel calls to the same
tool therefore land in the right block, which the inline implementation cannot do.

**Text operations are expanded on both surfaces** (`ToolBlock` default state above;
inline `StreamingService._text_op_body`): the inline transcript shows
`ui/_diff.DIFF_DEFAULT_LINES` (40) diff rows without any keystroke, and Ctrl+T
takes it to `_EXPAND_HARD_CAP` (200) — so on the diff path the hotkey means "show
even more", not "fold/unfold". The reason 40 is also the full-screen body cap, and
not "everything": the inline scrollback is append-only, so lines committed expanded
can never be folded back, and 200 rows by default would permanently flood the
transcript for one large refactor. The `… +N more lines (ctrl+t to expand)` tail
keeps the existing lifecycle rule — the hint only appears while the block is still
volatile, because a committed line cannot be rewritten.

Interrupting: `Esc` is an app binding (priority, so it works while typing). It
calls `TuiStream.interrupt`, which is the inline `_interrupt` semantics point for
point — a per-turn latch, cancelling **only** the registered stream-consumer
subtask, `loop.call_soon_threadsafe` for the actual cancel, and `esc_interrupted`
so `interactive.py` can decide between swallowing the cancellation (back to the
prompt) and re-raising. The handler is unbound on `done()`/`cancel()`, so a stray
`Esc` after a turn cannot touch the next one.

Enter during a turn **queues** the message instead of sending it: it goes into
`console._input_queue`, the channel the inline REPL already drains between turns,
and the transcript echoes `↳ queued: …` so the user sees what is waiting.

## Long transcripts: the live window and frozen chunks

A long chat used to get slower the longer it ran. The cause is in Textual, not in
our drawing code: every scroll sets `Compositor._full_map_invalidated`, and the
very next `_set_dirty → self.size → find_widget` rebuilds the **whole widget
tree** (`_arrange_root`, ~10 µs per widget, all in Python). A turn costs about 18
widgets — a `Collapsible` alone is four (container, title, `Contents`, body
`Static`) — so the cost per scroll step grew with the transcript. Measured with
`run_test(120×40)` and a timer around `_arrange_root` (exactly two calls per
scroll step):

| turns | widgets in the tree | arrange per scroll step |
|---|---|---|
| 5   | 113  | 0.8 ms |
| 20  | 383  | 2.5 ms |
| 60  | 1103 | 6.4 ms |
| 120 | 2183 | 22.0 ms |

The fix is a cap on the widget count, not on content: **finished turns outside the
live window are frozen into static Rich lines** (`openx/tui/frozen.py`). One
`FrozenChunk` carries up to `FREEZE_CHUNK` = 32 former widgets (≈ 2 turns), so
`FREEZE_SOFT_LIMIT` = 220 live widgets fall back to `FREEZE_TARGET` = 150 once
crossed (`StreamView` keeps every new turn live until it ends — the watermark
`_freeze_upto` only moves while no turn is running). Same benchmark after the
change: 120 turns → 473 widgets / 1.5–2.5 ms per step, and 400 turns → 383
widgets / 1.9 ms — **it plateaus instead of growing**.

What a frozen chunk is *not* allowed to be is a different-looking transcript.
`FrozenEntry` keeps the same material the live block had — `RichEntry` keeps its
source renderable (Markdown is not re-parsed), blocks keep their title `Text`,
their `body` rows (`_body_rows()`, the same function that draws the live body, so
state colors and diff colors are identical) and their collapsed flag. Indentation
goes through `rich.padding.Padding`, **never** `Text.pad_left`: the live block's
indent is container padding, so wrapped continuation lines are indented too, while
`pad_left` only indents the first line — that off-by-one column was the first
difference an end-to-end screen diff caught. The user banner is redrawn by
`_Banner` as a genuinely full-width color slab (Rich `Text` with a background only
paints the cells it occupies), one space in from the left, wrapped at narrow
widths. `tests/tui/test_frozen.py` pins this by diffing the **whole screen**
before and after a freeze and requiring zero differing lines.

Freezing only touches content left of the watermark, only while the view is
following the tail, and it never touches a block that is still growing. The trade
the user chose: frozen blocks expand/collapse by **mouse click** (the chunk maps
row → entry from a `rowmap` measured at render time, rebuilt on resize), not by
`Tab` + `Enter`; `Ctrl+R` / `Ctrl+T` still reach them (`expand_all`,
`toggle_thinking`), and `Ctrl+T`'s "any collapsed → expand all" test counts frozen
entries — otherwise it would find nothing to expand among the live blocks and look
broken. `/clear` drops the chunks along with everything else.

Following the tail is the framework's job, not ours: `FollowTail`
(`openx/tui/deck.py`, shared by the transcript and the subagent detail view) calls
`Widget.anchor()` so new content lands at the bottom *during layout*, when the
geometry is current; any `scroll_to` (wheel, keys, programmatic) releases the
anchor and `_check_anchor` restores it when the user comes back down. The previous
implementation measured `max_scroll_y - scroll_y` at call time, and `mount` is
deferred — so it read a full-screen distance, concluded "the user is reading
history", and stopped following **forever** (measured: `scroll_y` stuck at 33
while `max_scroll_y` climbed to 475). `app._pin_tail()` still scrolls once
immediately (so a batch does not wait a layout cycle) and once after refresh.

**Anchoring must be conditional on the content overflowing.** Anchor position is
`content bottom − viewport height`, which is **negative** when the content is
shorter than the viewport — and the compositor writes it with `set_reactive`,
bypassing `validate_scroll_y`'s clamp, so `scroll_y = -6` sticks. Textual reads
that as "the content has scrolled six rows off the top", so the whole transcript is
pushed **down** against the input line: the startup logo/panel sat at rows 6–18 of
a 24-row terminal with six empty rows above it. `FollowTail._sync_anchor` runs
after every virtual-size update: short of a screen, it detaches the anchor (and
zeroes the position, and resets the follow flag — otherwise `/clear` leaves it
False and the next content never follows); once the content overflows, it
re-anchors if the user has not taken over. `tests/tui/test_streaming.py::
TestTopAlignedUntilOverflow` pins both halves, including the real
`Console.show_startup` path rendering its panel at row 0.

## The input line

The input line is `PromptEditor` (`openx/tui/prompt.py`), a `TextArea` subclass,
not Textual's `Input`. The reason is a single hard fact: `Input`'s document model
has no `\n`, so a multi-line paste is flattened onto one line and the caret can
never reach a second one. `TextArea` has a real document — soft wrap, selection,
undo, bracketed paste — and the price is that every key meaning has to be
declared here.

| Key | Meaning |
|---|---|
| `Enter` | submit (during a turn: queue it); with the slash menu open, apply the candidate first and submit that |
| `Ctrl+J` | insert a literal newline |
| `Alt+Enter` / `Shift+Enter` | same (`ESC CR` is a distinguishable byte pair; `Shift+Enter` needs a terminal that reports it, e.g. the kitty keyboard protocol) |
| `↑` / `↓` | with the menu open: move the candidate cursor; otherwise recall history **at the first/last line only**, elsewhere they move the caret |
| `Tab` | with the menu open: apply the candidate + trailing space; otherwise the framework's focus chain |
| `Esc` | with the menu open: just close it; otherwise bubble up and interrupt the turn |

The inline editor is `multiline=False` with `("escape", "enter")` bound to insert
`\n`, so "Enter submits, `Alt+Enter` breaks the line" is the same contract on
both surfaces; the TUI only adds `Ctrl+J` (no terminal modifier support needed).

**The frame is the inline four-row box.** Top rule / `❯ input` / bottom rule /
`auto · 1.2k in · 3.0k out` — the same four rows the inline surface draws, split
across three widgets because `TextArea` has no prompt column:

- `#prompt-row` (a `Horizontal`) carries the two rules as its top and bottom
  `border` (no side borders — it is not a box), with `#prompt-glyph` (a
  two-column gutter: `❯` plus one space) beside the editor;
- `#prompt-status` is the fourth row, rendered by `ui/_helpers.status_text` —
  **the same function** `PromptMixin._status_text` uses inline, fed from the same
  two counters (`Console._input_tokens_view` / `_output_tokens_view`) and the
  current `Console.mode`. `print_user_prompt` backfills the counters before it
  hands control to `app.ask()`, so the numbers are live rather than always zero.

`_sync_height` sets `styles.height = rows + <own border rows>`, taking `rows`
from `wrapped_document.height` — the height **after** soft wrap, so a long
single line and a multi-line paste are treated alike. The border rows are read
off the widget's own styles rather than hard-coded: the main input line draws
its rules on the parent container (0 here), while the dialog's `#modal-input`
draws them on itself (2 there) — a constant would collapse one of the two. It is
capped at `MAX_ROWS = 8` and the editor scrolls internally beyond that; without
the cap a paste would push the transcript off screen. The height is computed here
rather than left to the framework's auto-height semantics, which is a bet not
worth taking on a widget that also has borders.

**History is the inline REPL's file.** `tui/history.py` reads and appends
`~/.openx/history` in prompt_toolkit's `FileHistory` format — a `# <timestamp>`
header per entry, then each logical line prefixed with `+` — so a command typed
in `--inline` is on `↑` in the full-screen interface and vice versa. Writes are
append-only (two surfaces open at once cannot truncate each other), empty and
adjacent-duplicate entries are skipped exactly like the inline
`OpenXHistory.store_string`, and any IO failure degrades silently: history is a
convenience, never a reason for the input line to break. The cursor keeps a
draft — typing half a message, pressing `↑`, then `↓` past the newest entry
returns what you had typed.

**The slash menu keeps its two-path discipline.** Bindings for `↑`/`↓`/`Tab`/`Esc`
are gated by `check_action` (dead while the menu is closed) instead of calling
`stop()`, because Textual dispatches keys on two paths: the MRO `_on_key` (where
`TextArea` inserts characters and moves the caret) and, after bubbling, the
app's binding check. `prevent_default()` cuts only the first; `stop()` cuts both,
and the key then never reaches the binding action. So the editor calls
`prevent_default()` when overriding default behaviour and `stop()` only when it
has fully handled the key. The same gate is what lets `Esc` mean two things:
close the menu when one is open, interrupt the turn otherwise.

Because `Ctrl+R` / `Ctrl+T` are app-level actions and `TextArea` ships its own
editing bindings (`ctrl+z`, `ctrl+k`, …), those two are **priority** bindings —
a future `ctrl+r` in `TextArea` cannot silently shadow "fold all thinking".

`TextScreen` (the free-text modal) mounts the very same widget: same keys, same
look, and a growing frame. That is what makes `/skill add`'s multi-line
instructions fit in one dialog instead of one dialog per line. It passes no
history — a one-shot modal that recalls the transcript's commands is confusing —
and keeps the conservative contract: empty input means unanswered, `Esc` means
`None`.

**Modal input is not a user turn.** Mounting the same widget has one sharp edge:
the modal's `PromptEditor.Submitted` is byte-for-byte the message the main input
line posts, and Textual bubbles it from the widget through the screen to the
`App` — whose `on_prompt_editor_submitted` pushes it into `_input_q`. Left
unguarded, every `/config` answer (a model id, an API base) — and `ask_user`'s
"Other" text — comes back as the *next question* once the dialog closes: the
value is configured correctly and the model is then asked it once more. Two
guards, both needed: `TextScreen` calls `event.stop()` (the answer belongs to
that screen, it must not bubble), and the App-side handler compares
`event.editor` — the message's `control` — against the main `#prompt` widget, so
**any** future modal that reuses the editor stays harmless. Pinned in
`tests/tui/test_dialogs.py::TestModalSubmitIsNotAUserTurn`.

**Input methods (IME) are a terminal-protocol problem, not a widget problem.**
The widget side was never the issue: `TextArea` inserts whatever
`event.character` carries, and `XTermParser` treats `你好` exactly like `ab` —
typing, backspace, caret movement by **character**, soft wrap by **cell** (a wide
character is two columns), bracketed paste and kitty `CSI-u` commits carrying a
text parameter are each pinned in `tests/tui/test_input.py`. What broke IMEs is
what **we ask the terminal for**: Textual pushes `\x1b[>25u` —
`DISAMBIGUATE | REPORT_ALL_KEYS | REPORT_ASSOCIATED_TEXT` — and flag 8 forces
every printable key through `CSI-u`. A terminal that implements flag 8 without
flag 16 (associated text) has nowhere to put the composed text, so the commit
arrives as raw key codes and nothing appears on screen. `tui/driver.py` rewrites
that push down to flag 1 (disambiguation) on the way out: modified keys stay
distinguishable — which is the only thing `Shift+Enter` needs — while plain text
returns to raw UTF-8, the channel IMEs actually use. The knob is
`OPENX_TUI_KEYS`: `disambiguate` (default), `all` (upstream behaviour), `off`
(push nothing; `Shift+Enter` then falls back to `Ctrl+J` / `Alt+Enter`).
Candidate-window placement is a separate mechanism and already in place:
`TextArea` publishes `app.cursor_position`, which Textual mirrors onto the real
terminal cursor. Windows' win32 driver sends no such sequence, and its own IME
defect lives upstream (a `VK=0` filter in `EventMonitor.run`), so `driver_class()`
returns `None` there and the framework keeps its driver.

## Decks

The four status panels the inline implementation renders inside its `Live` region
— **Plan** (the agent's to-do list), **Queue** (messages typed during a turn),
**Agents** (the subagent fleet) and **plugin `ui.panel` slots** — became widgets:
`#plan-deck` above the status line (with a plan on screen the state line yields, so
it sits directly on the input frame's gap), `#agents-deck` below the input line.
Nothing
about the *data* moved: `TuiStream.start()` hands the same three providers the
inline service gets from `_make_display` to `app.attach_decks`, and the app
renders them on a 5 Hz timer (the same cadence as the inline `Live`).

**One shared line format.** `openx/ui/_deck.py` builds the rows — Plan's three
states with `activeForm` for the running item, the fold-to-one-line summary when
everything is done, Queue's FIFO listing, Agents' leading main entry plus an
activity line (`⎿ tool(summary)`) under each *running* subagent, plugin panels
with `svg:` lines skipped and bad markup isolated per panel. The two surfaces
differ only in **budget** (how many rows they can spend) and **placement** (above
or below the frame); `StreamingService._deck_renderable` and friends are now thin
wrappers around the same functions, so "the panels look the same in both
interfaces" is a property of the code rather than a maintenance promise. The
spinner glyph moved to `ui/_style.py` for the same reason.

**Agents is a picker, not a list.** The leading entry is the main agent and its
label is *what the main agent is doing right now* — the `activeForm` of the plan's
in-progress item (`ui/_deck.current_task_label`, the same verdict the Plan row
makes, so the two panels never tell two different stories); with nothing in
progress it falls back to `main answer`. Every other row is one subagent's task
name. There are **no numbers**: rows are marked `❯ ` or `  ` (both two cells), so
the marker never looks like an index and nothing invites the reader to count.
`marked` is a **position** (`0` = main, `i` = the i-th subagent), not
`view["id"]` — ids are `FleetMonitor` registration counters that `reset()` does
not rewind, while the app's focus, the inline `_focus` and `_sync_detail`'s
`snap[focus - 1]` are all positional. Those rows are also **clickable** on the
full-screen surface: `fleet_panel` returns the rows *and* a `{row: target}` map
(the row arithmetic exists once), `DeckView` turns a click into
`RowClicked(deck, target)`, and the app assigns `_fleet_focus` — exactly the
`Ctrl+O` outcome, without the keystroke. Plugin panel rows carry no target and
clicks on them do nothing.

**Budget.** The inline side subtracts from the viewport because its `Live` region
is an absolute row count. The full-screen side takes the smaller of
`height // 4` and `(height - chrome - gaps - 3) // 2` — the ratio keeps the two
decks inside half the screen, the subtraction guarantees a transcript of at least
three rows (on a 12-row terminal the ratio alone would leave the transcript one
row). `DeckSource` also clamps each deck to its budget exactly: the shared plugin
renderer is allowed to exceed its row budget by one (that is pinned inline
behaviour), so the strictly-bounded invariant is enforced by the caller that
owns the viewport.

**Visibility differs from inline on purpose.** Inline hides everything when the
turn ends — a side effect of the `Live` region, not a requirement. Here:

| Deck | When it shows |
|---|---|
| Plan / Queue | whenever there is something to show — the to-do list outlives the turn |
| Agents | only while a turn is running (`fleet.reset()` empties it per turn) |
| Plugin panels | whenever they render — a `ui.panel` pet or monitor is meant to be resident |

**Geometry is explicit.** `DeckView` writes `styles.height = len(rows)` instead of
trusting auto-height (deck rows are `no_wrap`, so one row is one line), hides
itself via `display: none` when empty — which also drops its margin, exactly
equivalent to the inline rule that the `_DECK_GAP` row only exists while the
deck does — and never adds or removes children at runtime (the `SlashMenu` lesson:
a container that briefly renders an empty visual crashes `render_strips`). When a
deck changes height the app re-pins the transcript to the bottom, so growth does
not silently stop the follow-scroll.

### Plan freshness (the `▲ stale` marker)

The Plan deck renders `agent.todos` verbatim — and that list only changes when the
model decides to call `todo_write`. During one long turn it can run a dozen tool
rounds before thinking of it, or never. The panel then keeps rendering the old
list **in the present tense**: the `in_progress` row shows `activeForm`, whose whole
meaning is "what I am doing right now", so it keeps claiming work that finished long
ago. A stale plan is worse than no plan — no plan says nothing, a stale plan lies.

Two gates, because there are two audiences:

| Audience | Gate | Where |
|---|---|---|
| The model | a salt note appended to `message[0]` once stale | `agent.py` (`_TODO_STALE_NOTE`, `TODO_STALE_ROUNDS`) |
| The user | `▲ stale` on the Plan header | `ui/_deck.py` (`plan_queue_lines(stale=…)`) |

**The counter.** `agent._todo_rounds_since_write` counts *tool rounds* (one model
request that produced tool calls = one decision point), not individual tool calls —
a parallel batch of six calls is one chance to have updated the plan, and "you had
six chances and did not" is the fact worth pinning. A batch containing
`todo_write` resets it to zero; anything else increments. It deliberately **carries
across turns**: a plan left unfinished by the previous turn goes stale exactly like
one written this turn.

**`todos_stale`** is true only when all of these hold, and every one of them is
necessary:

- the agent is top-level — subagents get `todo_write` too, but nothing renders
  their list, so a reminder there is pure token waste (same reasoning as
  "mode instructions are injected top-level only");
- there is a list at all;
- at least one item is not `completed` — an all-done list collapses to `✓ Plan N/N`,
  which is a record of finished work, not a progress claim;
- the counter reached `TODO_STALE_ROUNDS` (6).

**The note is byte-stable.** It carries no round count: a number would change the
string every round, which changes `message[0]` every round, which breaks the
provider's prefix cache for the whole conversation. Stability also means
`_sync_system_message` rewrites the message only when the fresh↔stale edge is
crossed. The note is appended to the *outgoing* `message[0]` and never baked into
`self._system_prompt` — that field is the cacheable identity rebuilt by assembly
changes, and it must not be recomputed for a per-round counter.

**The marker costs no rows.** It is appended to the existing `Plan` header line, so
the `1 row ≡ 1 terminal row` geometry, the viewport budget and the inline erase
arithmetic are all untouched (`stale` defaults to `False`, so every pre-existing
call site renders byte-identical output). Folding is skipped on purpose: an all-done
deck is a summary, and there is nothing left to keep fresh.

**Both loops, both surfaces.** `_note_tool_round` is called from `_run_inner` *and*
`_turn_stream` — the TUI and the REPL both stream, so wiring only `run()` would have
left the surfaces users actually see unpatched. `todos_stale` travels to the panels
as its own provider (`StreamingService` / `TuiStream` → `DeckSource`), not as a
synthetic key inside the todo dicts: every key of that dict is echoed into the
system prompt, so a marker planted there would leak into the model's context.

`/todos` says the same thing in words: `print_todos(..., stale=…, stale_rounds=…)`
appends `▲ 12 tool rounds since the last update — this plan may be behind what the
agent actually did`. The *verdict* is `agent.todos_stale`'s job, not the console's —
`openx/ui` does not import `Agent`, and the threshold lives in exactly one place.

### Agent detail view

`Ctrl+O` cycles the viewing target (`Alt+0…9` jumps, and clicking the matching
**Agents row** does the same): target `0` is the main answer, `1..N` is a
subagent. Picking one hides `#transcript` and shows `#detail` in its place — the
inline surface's "body slot switches to that subagent", with the input line and
both decks left alone so you can still queue a follow-up while reading. The
detail header names the subagent by its task (`explore streaming · running · 3
tools · 4s`), with no number in front either.

**Why not `↓` and `Enter`?** The inline deck uses `↓` to select and `Enter` to
confirm, which works there only because the inline input line stops taking edits
while a turn streams. Here the input line is always editable and `↑`/`↓` already
mean "recall history / move the caret" (`tests/tui/test_input.py` pins both), so
the keys are `Ctrl+O` (cycle) and `Alt+0…9` (jump) — and, since pointing at a row
is unambiguous, the mouse. The Agents header says `· ^O or click to switch`: the
shared renderer takes the hint text as a parameter (`fleet_panel(hints=…)`
accepts `True` / `False` / a string) because a header must never advertise
actions that do nothing, and "nothing" is not the only alternative to the inline
wording.

**Header and body are two `Static`s.** The header carries the spinner and the
elapsed time, so it is rewritten every 5 Hz tick; the body is the subagent's
captured stream, which only changes when new lines land (it is deduped by a
`plain` signature, same as `DeckView`). One widget would force the second to
follow the first's cadence — 200 lines × 5 Hz of pure layout churn. The body
rows are the one place in this file that **may wrap**: they are a subagent's raw
output, where truncation hurts more than wrapping, and they live in a scroll
container rather than in the deck's "one row ≡ one terminal row" geometry.

Rows come from `ui/_deck.py` (`detail_header` / `detail_body`), shared with the
inline `_detail_view`. That is also why a stray `[` in subagent output no longer
kills the frame: `format_stream_event` returns model text unescaped, so the
inline surface used to raise `MarkupError` on it; `detail_body` now degrades
that single line to plain text.

**Lifecycle.** The target resets to `0` on every turn (`attach_decks`), so a new
turn never opens on a view that no longer exists. If the fleet shrinks under the
current target (`reset()`, a finished run), the app clamps back to the main
answer on the next tick. A modal dialog suppresses the switch: the detail view
would replace the transcript the dialog is drawn over. Esc does not close the
detail view (Esc already means "interrupt" and "dismiss dialog") — `Alt+0` or
cycling back does.

## Dialogs

The inline prompts are the part of the old surface that a widget tree cannot
share: `ui/_components/dialogs.py` puts the tty into raw mode, writes escape
sequences and positions the cursor by counting lines. With Textual owning both
stdin and the screen that is a guaranteed mess, so the three questions the agent
actually blocks on became `ModalScreen`s (`openx/tui/modals.py`).

| Question | Screen | Cancel (`Esc`) |
|---|---|---|
| permission ASK (`Console.ask_permission`) | `ChoiceScreen` | `(False, False)` — do not run |
| plan approval (`confirm_plan`) | `ChoiceScreen` (Markdown body) | `False` — do not execute |
| `ask_user` (`ask_user_question`) | `ChoiceScreen` (multi-select) / `TextScreen` ("Other") | `""` / `[]` — unanswered |

Two widgets cover all three: one choice screen and one text screen. What differs
is data (title, body renderable, option table) — a fourth dialog should not need a
third screen.

**Visuals are the inline open format**: the modal screen paints no dim overlay
(transparent background — the transcript stays visible behind the dialog), and the
content is a full-width, flush-left column docked to the bottom — bold title line,
body, the bare `●` option list (selected row bright bold, others dim), and a
trailing `(↑/↓ to choose, …)` hint line. No card, no border, no box.

**The question scrolls; the options never move.** Title *and* body live inside
`#modal-body`, a non-focusable `VerticalScroll`; the option list and the hint line
sit outside it. `ask_user`'s question is the *title* (there is no body), so before
this a 30-line question rendered as a 32-row static title, pushed the options to
row 37 of a 24-row terminal — off-screen, with nothing able to scroll: the mouse
wheel has no scrollable under the pointer and `PgUp`/`PgDn` were unbound. The
height is computed per dialog (`ChoiceScreen._fit`): `min(80% of the screen)` minus
the option rows minus the hint, so a short terminal shrinks the question first and
the `●` list stays visible. `PgUp`/`PgDn` are priority bindings (focus is on the
option list, which has nothing to page), and the wheel works by pointer position
without focus. When — and only when — the region actually scrolls, the hint line
grows a `· PgUp/PgDn to scroll` tail (`_sync_hint`, refreshed after layout and on
resize); advertising keys with nothing to scroll would just make people doubt
themselves.

**Wiring is unchanged on the tool side.** `Console.ask_permission` checks
`_tui` first and hands over to `app.ask_permission`; `ask_user` / `confirm_plan`
route through the async-first entries (`ask_user_question_async` /
`confirm_plan_async`) that `tools/console_dialog.py` already prefers when they
exist — the same pair the browser (`--serve`) surface uses. Tool code needed no
edits, and the same two methods fall back to the synchronous inline implementations
verbatim when there is no app attached.

**Cancellation is fail-closed**, and it is the screen's value, not the caller's
guess: `Esc`, app shutdown or a lost screen all resolve to the conservative
answer (deny / do not execute / unanswered). A dismissed dialog can never become
an implicit authorization. Permission ordering also matches inline — *allow once /
don't ask again / allow all similar this run / reject* — so one extra `↓` lands on
a wider grant rather than turning a rejection into a permanent allow, and the
reject row stays last.

**Approval packages.** When several calls in one batch share a family (same
`shell` command word, same directory for the file tools — the judgement lives only
in `permissions.family_key`), the executor asks **once** and lists every member in
the body. The fourth option then appears with the wording the executor supplies
(`package_option_label`), so no surface invents its own phrasing: the inline
dialog, the streaming panel, the modal and the browser dialog all read the same
sentence. Choosing it returns a three-tuple `(approved, remember, package)`; the
older two-tuple contract is preserved verbatim for every surface that does not
offer packages. `permission_body` renders a diff **and** the details block when
both are present — a batch of edits must not hide the sibling files just because
this member happens to carry a diff.

**A dialog never leaks a dangling `await`.** Each modal resolves a `Future` the
caller awaits; `App._close()` resolves every pending one with its default before
exiting, and a dialog requested *after* shutdown returns its default immediately.
Without that, a tool blocked in `ask_permission` would outlive the interface
(a deadlock, not an exit).

While a dialog is up the state says `Waiting for you…` instead of `Answering…`:
the turn is paused on a tool result, and "answering" would read as "already
answered". The wording is the label, not the layout — with a plan on screen it
shows up in the header's parenthesis (`StatusLine.set_busy` is the one place it
is set, and `busy_state` is where the header reads it).

### Slash-command menus ride the same screens

The `/config`, `/model <group>:<role>`, `/mcp add|remove`, `/skill add|remove`
and `/release` flows used to drive the inline selectors, which under the app
raised `TuiInputNeeded`. They now go through two async-first entries on
`Console` — `select_async` (choice) and `ask_text_async` (free text) — that
hand over to `app.select` / `app.ask_text` when a TUI is attached and delegate
to the inline implementations verbatim otherwise. `app.select` is just another
`ChoiceScreen`: a fourth question still does not need a third screen.
Cancellation returns `None` / `""`, matching the menus' existing
"Cancel/Done" semantics. `/clear` removes the transcript widgets
(`app.clear_transcript`) instead of `raw.clear()`, which under the sink only
lands in the measuring `StringIO`.

`Esc` is deliberately **not** an app-level priority binding: the input line has no
`Esc` binding so the key still bubbles up and interrupts a turn, while a modal
screen's own binding takes precedence over the app's — which is exactly the
layering needed for both meanings to coexist.

## Keys

| Key | Action |
|---|---|
| `Enter` | submit the input line (during a turn: queue it for the next turn) |
| `Ctrl+J` / `Alt+Enter` | new line inside the input line (the input grows up to 8 rows) |
| `↑` / `↓` | slash menu open: move the candidate cursor; closed: recall history at the first/last line |
| `Ctrl+Q` | quit (wakes a pending input with EOF) |
| `Ctrl+R` | toggle every thinking block |
| `Ctrl+T` | expand all blocks, or collapse all if any is collapsed |
| `Ctrl+O` | cycle the viewing target: main answer → subagent 1 → … → back to main (clicking an Agents row does the same) |
| `Alt+0` … `Alt+9` | jump straight to a target (`0` = main answer; out of range clamps to the last) |
| `Tab` / `Shift+Tab` | slash menu open: apply the candidate; closed: move focus between block titles and the input line |
| `Esc` | interrupt the running turn (no-op when idle); close the slash menu; cancel the open dialog |

In a dialog: `↑`/`↓` move, `space` toggles (multi-select only), `PgUp`/`PgDn`
scroll a long question or plan body, `Enter` confirms, `Esc` cancels with the
conservative answer. A dialog's free-text input is the
same `PromptEditor`, so `Ctrl+J` breaks the line and the box grows — multi-line
answers and `/skill add` instructions are typed in one dialog.

Clicking a block's title bar toggles it; the mouse wheel scrolls the transcript,
and the view stops following the bottom while you are reading history. There is
**no scrollbar** — `scrollbar-size-vertical: 0` on both scroll containers. A
terminal scrollbar is a draggable column nothing in the key map drags, and the
wheel passes events by pointer position (no focus, no visible thumb needed). It
also costs a column: Textual reserves a gutter for a visible bar, so hiding it
gives the body that column back (77 → 78 usable columns in an 80-column
terminal). Clicks never move focus off the input line: the transcript
container and dialog bodies are non-focusable, and a click anywhere on the
main screen hands focus back to the prompt — typing keeps working right after
a click (`Tab` still walks the focus chain; a focused title still toggles on
`Enter`).

## Limits

- **The input line is an editor, not the inline ptk one.** Multi-line editing,
  bracketed multi-line paste, soft wrap and `↑`/`↓` history (the same
  `~/.openx/history` file the inline REPL uses) are in. Still missing: the inline
  editor's `Ctrl+R` reverse search, and terminal mouse selection. `/skill add`'s
  multi-line instructions now fit in one modal.
- **IME support stops at the protocol boundary.** OpenX can only ask the terminal
  for a key-reporting mode that leaves room for composed text (see [Input methods
  (IME)](#the-input-line)); a terminal that never delivers composition to *any*
  raw-mode application (IDE-embedded terminals are the usual case) cannot be
  fixed from here — `OPENX_TUI_KEYS=off` is the last knob, and `openx --inline`
  is the working path.
- **The TUI needs a real terminal.** On a pipe or in CI the CLI prints a
  warning and falls back to the inline REPL; `python -m openx.tui` exits 2
  instead. If `textual` itself is missing, the default path likewise falls
  back with a warning, while an explicit `--tui` fails with exit 2 and an
  install hint.
- **`--serve` and a one-shot prompt are other surfaces, not conflicts.** Both
  own their output channel (a web server; stdout for scripts and CI) and `main`
  dispatches them *before* the interface is chosen, so they never enter the TUI.
  The terminal check above therefore only covers the interactive path — a
  prompt in CI, or `openx serve` in a container without a TTY, runs as asked.
  An explicit `--tui` alongside them is ignored with a warning; `--inline` still
  forces the inline REPL.
- **The Agents panel navigates by cycling, not by a two-step select.** `Ctrl+O` /
  `Alt+0…9` / clicking a row reach the subagent detail view (see [Agent detail
  view](#agent-detail-view)); what is still missing is the inline surface's
  two-step `↓` select + `Enter` confirm, and a way to dismiss the detail view
  with `Esc` (`Alt+0` returns instead). The header advertises only the actions
  that work.
- Long answers re-render as Markdown at 10 Hz while streaming; a very long answer
  on a slow terminal is correspondingly heavier than the inline line-commit path.
- **Frozen turns are mouse-only for folding.** Scrolling cost is bounded by
  freezing finished turns into static chunks (see [Long
  transcripts](#long-transcripts-the-live-window-and-frozen-chunks)); a chunk is a
  single `Static`, so its blocks expand on click but are not in the `Tab` focus
  chain. `Ctrl+R` / `Ctrl+T` still reach them. Keeping them keyboard-focusable
  would mean keeping the widgets — which is the cost being avoided.

## Testing

`tests/tui/test_spike.py` pins the load-bearing behaviour: title click and
Enter-toggle, `Ctrl+T`, thinking content staying plain text, tool result states,
Rich/Markdown/math fidelity inside `Static`, sink delivery, attach/detach, and
the `ask()` contract (submitted text, or `None` on quit).

`tests/tui/test_frozen.py` pins the live-window cap: widget count stops growing
after 60 turns, a turn becomes exactly one `FrozenChunk`, no freezing happens
mid-turn, old text (banner / answer / tool output) is still readable, collapsed
bodies survive inside the entry, click-to-toggle hits the row it hit (including
after a resize rebuilds `rowmap`), `Ctrl+R`/`Ctrl+T` reach frozen entries,
`/clear` drops them, and the **whole screen is byte-identical** before and after
freezing.

`tests/tui/test_streaming.py::TestTopAlignedUntilOverflow` pins the scroll
contract that freezing rides on: empty and short transcripts sit at offset 0 (the
startup panel starts at row 0 after a real `Console.show_startup`), content that
outgrows the viewport starts following the tail, a user scroll-away is respected,
and `/clear` returns to the top *and* restores following for the next turn.

`tests/tui/test_deck.py` covers the status layer on both sides of the split. The
pure half (`ui/_deck.py`, no app) pins the row semantics: plan's three states and
`activeForm`, the fold-to-one-line summary, `+N more` overflows, queue FIFO and
its count, the shared plan/queue budget (and that the larger block shrinks
first), fleet rows with the activity line counted toward the budget, `hints`
turning the `↓ select · ↵ view` hint off (or replacing it per surface), plugin
panels skipping `svg:` lines and dropping only the panel with bad markup, and
every provider failing open. The detail-view row builders are pinned the same
way: header identity/state/elapsed plus the per-surface hint, the body window
(`budget`), the trailing `pending` fragment, `(no output yet)`, and the bad-markup
fallback. The widget half pins `DeckView` (hidden when empty without spending a
row, height equal to the row count, no wrapping, click never stealing the input
focus), the compose order (`transcript` → `detail` → `plan-deck` → status line
(a widget that folds away when the plan carries the state) → `prompt-frame` →
`agents-deck`, plus the frame's own split into
`prompt-row` / `prompt-glyph` / `prompt` / `prompt-status`), the per-turn
lifecycle (`TuiStream.start()` fills all
four decks, `TurnEnd` retires Agents while Plan and plugin panels stay,
`todos[:] = …` shows up on the next tick, the fleet is reset per turn) and a
12-row terminal where both decks stay inside their budget and the transcript
keeps its three rows. `TestFleetNavigation` drives the detail view through real
key presses and real clicks: `Ctrl+O` cycles and hides the transcript, `Alt+N`
jumps and clamps, clicking an Agents row opens that subagent (and clicking the
main row returns to the answer) without stealing the input focus, clicking the
header or a plugin row does nothing, the `❯` marker follows the target in the
Agents deck, a new turn resets the target, an emptied fleet clamps back to the
main answer, and the body skips rewriting itself when nothing changed.
`TestFleetLines` / `TestCurrentTaskLabel` pin the row semantics: no numbers
anywhere, the main entry showing the in-progress `activeForm` (falling back to
`main answer`), and the `{row: target}` map that both surfaces' clicks use. The
deck's third job — carrying the turn itself — is pinned end to end: `DeckSource`
merges the status into the header, refuses to merge it when only a queue is left
(there is no header to absorb it) and reports `False` rather than assuming, clips
the request title before the count / `▲ stale` / status (`clip_cells`, not
`len`), and `TestDeckLifecycle` runs a real tick to prove `#spinner` yields while
a plan is on screen, keeps its label and clock, and comes back once the plan is
emptied. The inline counterpart (`tests/orchestration/test_fleet_view.py`) pins
the same rule from the other side: the state appears exactly once on screen, the
deck/input gap survives the merge, and the merged frame is the same height as the
old two-row layout — the freed row goes to the transcript, not to the void.

`tests/tui/test_streaming.py` drives the pipeline with **real event objects**
(`StreamReasoning`, `ToolStartEvent`, `ToolResultEvent`): segment splitting,
parallel same-name pairing by `call_id`, orphan results not being dropped,
`task` start suppression plus result echo, the done/interrupted lines, the
`Esc` latch and its unbinding, queued input routing, and one end-to-end run of
`_stream_response` that asserts widgets are fed **and** that no inline
`InputCapture` is started (cbreak would fight Textual for stdin).
`TestToolBlockDiff` pins the diff coloring: an `edit_file` result renders `-`
red / `+` green / headers dim, a probed preview replaces the raw output with
`⎿ +A −D` plus a highlighted diff (no duplicate echo), a failed operation never
shows the unapplied preview, other tools keep their output uncolored, and a
failing or absent `tool_lookup` degrades to the plain path. `TestToolGrouping`
pins the tool-grouping widget shapes: consecutive groupable calls fold into one
summary block, a single call stays individual, an existing group grows as later
calls complete, errors / text / writes break the run, reasoning does not,
parallel members wait until all finish, the expanded body lists members with
truncated previews, and markup-hostile arguments do not blow up the title.

`tests/tui/test_dialogs.py` covers the migrated dialogs: widget shape (two
screens, no third for a fourth question), fail-closed cancellation, the
permission option order, the diff preview in the permission body, the multi-select
toggle, the "Other" branch into `TextScreen`, the three seams (`Console.ask_permission`,
`tools.console_dialog`'s async-first entries), detach falling back to inline, and
two shutdown contracts — a pending dialog resolves to its default, and closing the
app **actually ends it** (bounded wait, so a regression fails instead of hanging).
The bridge tests cover `select_async` / `ask_text_async`: attached they open the
modal screens, detached they delegate to the inline selector verbatim. The
unmigrated-entry guard (`TuiInputNeeded` from a raw `_interactive_select` /
`paste_aware_input` call under an attached app) remains as the tripwire for any
future call site that bypasses the async entries.

`tests/tui/test_input.py` covers the input line end to end. `PromptHistory`
(no Textual needed) is pinned against the inline ptk format: `# <timestamp>` +
`+`-prefixed lines, multi-line round trip, garbage and broken bytes tolerated,
append-only writes, empty / adjacent-duplicate filtering, `max_entries` trimming
memory but not the file, and the `↑`/`↓` cursor with its draft. On the widget
side: `Enter` submits the whole multi-line text and clears (frame back to one
row), `Ctrl+J` / `Alt+Enter` / `Shift+Enter` insert newlines, a multi-line paste
arrives intact, height follows `wrapped_document` and caps at `MAX_ROWS`,
`↑`/`↓` recall history only at the first/last line (inside the text they move
the caret), a modal editor without history ignores them, `Tab` still walks the
focus chain and `Esc` still bubbles into the interrupt when no menu is open, and
submissions land in the history file — including that repeats and blank lines do
not. `tests/tui/conftest.py` points `HISTORY_PATH` at `tmp_path` for the whole
directory, so no test writes into the user's real `~/.openx/history`.

`tests/tui/test_layout.py` pins the layout-sharing contract: the console's
`print_sent_message` producing a `UserMessage` widget (full app width, brackets
rendered literally, colours interpolated from `_style.py`) instead of a sink
`Table`; `#prompt-status` rendering exactly `ui/_helpers.status_text(...)` and
following `Console.mode` and the two token counters; `set_status` reporting "no
change" so the 5 Hz tick does not re-layout an identical row; blank sink items
being dropped while composite renderables are kept; every entry getting its gap
from CSS rather than from printed empty lines; the status line taking its glyph
from `spin_glyph`, occupying no row when idle, and — when it yields to the Plan
header — still keeping its label and elapsed time (`busy_state` is where the
parenthesis reads them from, so folding must not stop the clock); and
`markdown_answer` carrying the configured syntax theme and falling back to
`monokai`.

Textual's `App.run_test()` + `Pilot` assert **widget state** directly, which is
what the inline implementation cannot do — there, stream rendering is verified
through `pyte` screen snapshots. All six files are
`pytest.importorskip("textual")`-guarded, so the default path never goes red for a
missing optional dependency.

Dependency: `textual>=8,<9` (it requires `rich>=14.2`, compatible with this
repo's `rich>=14,<16`). The API surface relied on — `Collapsible` with reactive
`title`/`collapsed`, `CollapsibleTitle`'s click and Enter handlers, `run_async`,
`run_test`, `Static.update`/`visual`, `OptionList` with
`replace_option_prompt_at_index`, `TextArea` (`load_text`, `document`,
`wrapped_document`, `Changed`, `placeholder`, `styles.height`) with its
`prevent_default`-vs-`stop` key layering, `ModalScreen`/`push_screen(screen,
callback)`, `VerticalScroll` — is listed in the dependency comment in
`pyproject.toml`; a rename there should go red in `tests/tui/` first.

> One naming landmine worth knowing: `MessagePump._closed` is Textual's own
> "message queue is closed" switch, and `post_message` **silently drops** anything
> posted while it is set. The app's own teardown flag is therefore `_tui_closed`;
> reusing `_closed` made `_close()` swallow the `ExitApp` that follows it, and the
> app then sat in `_process_messages` forever (tests hung instead of failing).

## See also

- [Architecture](../architecture.md) — where `openx/tui/` sits in the module tree
- [Modes & permissions](../user/guide/modes-permissions.md) — auto mode, which makes `--tui` usable today
- [Subagents](subagents.md) — the fleet deck that a full-screen surface will render as a real panel
- [Plugins](plugins.md) — `ui.panel` slots, currently inline-only
