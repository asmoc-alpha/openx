# Changelog

All notable changes to OpenX. One `## <version> — <title>` section per release,
newest first; parsed at runtime by `openx/changelog.py` into the startup panel
and `/release-notes`.

## 0.1.44 — Similar calls are approved together, and the approval dies with the message

- **One dialog for a family of similar calls.** A single turn routinely asks for
  `git status` / `git diff` / `git log`, or edits to five files in one directory.
  Asking about each separately trains you to press Enter without reading. Calls
  that share a **family** are now bundled: `shell` (`bash`, `run_shell`) by the
  first word of the command (skipping `FOO=1` prefixes), `write_file` /
  `edit_file` by the target directory, everything else — MCP and plugin tools
  included — by tool name. The judgement lives in exactly one place,
  `permissions.family_key`; so does the button wording
  (`package_option_label`), so all four surfaces say the same sentence.
- **The bundle lists its members, and the button sits above "No".** The prompt
  becomes *allow once / don't ask again / **Yes, allow all 3 similar "git" calls
  this run** / reject*. The body keeps the current call's full preview and adds
  one `+ git diff` style line per sibling (capped, overflow as `· … +N more`;
  the streaming panel allows three primary rows instead of one). One extra `↓`
  therefore lands on a wider grant rather than turning a rejection into an
  approval, and the reject row stays last. Rejecting the bundle rejects its
  siblings with it — they were in front of you in the same list.
- **What a package can never do is the point of the design.** It does not skip
  dangerous commands — the bundle option is **withheld** on a dangerous call
  (⑦ hands the dialog a package-less call; the `high_risk` trace station says
  `package option withheld`) and a dangerous *sibling* is never listed among the
  members a bundle covers, because it prompts on its own. Without that, one click
  on an `rm -rf` prompt would grant `shell:rm` for the whole run and silently
  wave through the next `rm`. Defense in depth: a `package` bit arriving for a
  high-risk call is downgraded to `ALLOW_ONCE`. It also does not survive a
  PreToolUse hook veto (④ runs first); it does not override the plan-mode gate or
  a stored `deny`; and it does not outlive the message. The grant set
  (`permissions.RunGrants`) is in-memory and scoped to one run — one user message
  to its final answer, `ToolExecutor.begin_run()` on entry. Staying allowed across
  sessions is what "don't ask again" and the stored rules are for. The two
  channels are deliberately separate: a remembered decision versus a decision
  made *now*, about a list you just read. `/permissions` prints both and labels
  the run-scoped ones.
- **Manual mode still refuses to cache, yet does offer the package.** Its
  per-call force (`⑤`) correctly keeps blocking *stored* rules — that is what
  "one item at a time" means — but not the batch you just approved in the same
  dialog. The guard's ⑥ station therefore relaxes through two channels with
  different skip conditions: `stored` (skipped by ③ high-risk or ⑤ manual force)
  and `run_package` (skipped by ③ only). `Adjudication.relaxed_by` records which
  one fired, and the `permission_decision` ledger event carries `family`,
  `package` (size/label, never the body) and `relaxed_by`. A separate
  `permission_package_granted` decision records the click itself, so "who
  approved which batch" and the per-call verdicts can be audited independently.
- **Four surfaces, one option source.** The menu order and the three
  non-overlapping answer bits (`allow once` / `remember` (persisted) / `package`
  (this run)) were duplicated in the inline dialog, the streaming panel, the
  full-screen TUI modal and the browser dialog. They now come from
  `ui/_components/permission_prompt.py`. `PermissionAnswer` normalises whatever a
  prompter returns and `as_tuple()` falls back to the old two-tuple whenever no
  package was chosen, so existing prompters and tests keep working verbatim.
  `openx serve` gained a fourth button (`permission_request` carries an optional
  `package` view; the key is absent when there is no bundle, so old clients see
  byte-identical dialogs) and `permission_response` accepts `package: true`.
  Headless NDJSON runs never offer packages: a single `allowed` bit cannot
  express one, and an option that cannot be pressed is a lie. Subagents keep
  their own grant set — a package approved for the parent was never shown to you
  for a child's command.
- **Fixed along the way**: `python openx/services/tool_executor.py` died with
  `NameError: PermissionLevel` at line 442 on `HEAD` (the self-test used it
  without importing it), and `python openx/ui/_components/permission_prompt.py`
  could not import its own package. Both self-tests pass again.

## 0.1.43 — The transcript stops getting heavier, and a long question can be read

- **Scrolling no longer costs more the longer you talk.** The cause was not our
  drawing code, it was Textual's: every scroll invalidates the compositor's full
  map, and the next `_set_dirty → self.size → find_widget` re-arranges the **whole
  widget tree** (`_arrange_root`, recursive Python, ~10 µs per widget). A turn
  costs about eighteen widgets — a `Collapsible` alone is four — so the per-scroll
  cost grew linearly with the transcript. Measured under `run_test(120×40)` with a
  timer around `_arrange_root` (exactly two calls per scroll step): 5 turns →
  113 widgets / 0.8 ms, 20 → 383 / 2.5 ms, 60 → 1103 / 6.4 ms, 120 → 2183 /
  22.0 ms. The cap is now on **widgets**, not on content: finished turns outside
  the live window are frozen into static Rich lines (`openx/tui/frozen.py`). One
  `FrozenChunk` carries up to `FREEZE_CHUNK` = 32 former widgets (≈ two turns), so
  `FREEZE_SOFT_LIMIT` = 220 live widgets fall back to `FREEZE_TARGET` = 150 once
  crossed. Same benchmark after: 120 turns → 473 widgets / 1.5–2.5 ms, and 400
  turns → 383 / 1.9 ms: **it plateaus instead of growing**. Nothing is ever frozen
  while a turn is running — `StreamView` owns the blocks that are still growing,
  and the watermark `_freeze_upto` only moves between turns.
- **A frozen turn looks exactly like a live one.** `FrozenEntry` keeps the material
  the block already had — a `RichEntry` keeps its source renderable (Markdown is
  not re-parsed), blocks keep their title `Text`, their `body` rows (the same
  `_body_rows()` that draws the live body, so state and diff colors match cell for
  cell) and their collapsed flag, and a collapsed body stays inside the entry so
  opening it later still shows the output. Indentation goes through
  `rich.padding.Padding` and **never** `Text.pad_left`: the live indent is
  container padding, so wrapped continuation lines are indented too, while
  `pad_left` indents only the first line — that off-by-one column was the first
  difference an end-to-end screen diff found. The user banner is redrawn by
  `_Banner` as a genuinely full-width slab (Rich paints a background only under
  the cells it occupies), one space in from the left, wrapped — and every wrapped
  row filled — at narrow widths. `tests/tui/test_frozen.py` pins all of it by
  diffing the **whole screen** before and after a freeze and requiring zero
  differing lines. The user banners had to be frozen too: one per turn, so leaving
  them live kept the widget count unbounded (120 turns → 120 banners) even after
  everything else was frozen.
- **Following the tail is the framework's job, and it was broken.** The old
  `_scroll_to_end` measured `max_scroll_y - scroll_y` at call time, but `mount` is
  message-deferred and `scroll_end` resolves after refresh — so in the beat
  between "content mounted" and "layout caught up" it read a full-screen distance,
  concluded "the user is reading history", and stopped following **for good**.
  Measured: `scroll_y` stuck at 33 while `max_scroll_y` climbed to 475 — output
  kept arriving and the view stayed where it was early in the turn. `FollowTail`
  (transcript and subagent detail view both) now calls `Widget.anchor()` on mount,
  so new content lands at the bottom during layout, when the geometry is current;
  any `scroll_to` releases the anchor and `_check_anchor` restores it when the user
  scrolls back down. `_pin_tail()` still scrolls once immediately and once after
  refresh, so a batch does not wait a layout cycle. The freeze path also gates on
  `following` rather than `is_vertical_scroll_end` — with the anchor on, content
  shorter than the viewport sits at a negative `scroll_y`, and that predicate is
  False precisely when nothing needs to scroll.
- **A long question can now be read, and the options never leave the screen.**
  `ask_user`'s question is the *title* (there is no body), and the title lived
  outside any scroll container: a 30-line question rendered as a 32-row static
  title, pushed the option list to row 37 of a 24-row terminal, and nothing could
  scroll it — the wheel had no scrollable under the pointer and `PgUp`/`PgDn` were
  unbound. Title and body now share `#modal-body` (`VerticalScroll`, still
  non-focusable so a click cannot steal focus from the option list), with the
  options and the hint line outside it. `ChoiceScreen._fit` computes the region's
  `max-height` per dialog — 80 % of the screen minus the option rows minus the
  hint — so a short terminal shrinks the *question* first and the `●` list stays
  visible. `PgUp`/`PgDn` are priority bindings (focus is on the option list, which
  has nothing to page) and the wheel keeps working by pointer position. The hint
  line grows a `· PgUp/PgDn to scroll` tail only when the region actually scrolls:
  advertising keys with nothing to scroll just makes people doubt themselves.
- **The view follows the bottom only once there is a bottom to follow.** The
  anchor's position is "content bottom − viewport height", which is *negative*
  while the content is shorter than the viewport, and the compositor writes it with
  `set_reactive` (which bypasses `validate_scroll_y`'s clamp) — so `scroll_y = -6`
  stuck, and Textual read that as "scrolled six rows off the top", pushing the
  whole transcript **down** against the input line. The symptom was the startup
  logo and info panel sitting at rows 6–18 of a 24-row terminal with six blank rows
  above them. `FollowTail._sync_anchor` now runs after every virtual-size update:
  short of a screen it detaches the anchor, zeroes the position (top-aligned, which
  is where the logo belongs) and resets the follow flag — without that reset
  `/clear` would leave it False and the next content would never follow again —
  and once the content overflows it re-anchors unless the user has taken the scroll
  position over. `TestTopAlignedUntilOverflow` pins both halves, including the real
  `Console.show_startup` path rendering its panel from row 0.
- **The trade, stated plainly.** A frozen chunk is one `Static`, so its blocks
  expand and collapse by **click**, not by `Tab` + `Enter` — they are out of the
  focus chain, because keeping them focusable means keeping the widgets, which is
  the cost being avoided. `Ctrl+R` and `Ctrl+T` still reach them (`toggle_thinking`,
  `expand_all`), and `Ctrl+T`'s "any collapsed → expand all" test now counts frozen
  entries — otherwise it would find nothing collapsed among the live blocks and
  look broken. `/clear` drops the chunks and their bookkeeping with everything
  else.
- **`openx serve` and `openx "fix it"` stopped being errors.** When the TUI was
  still opt-in (`--tui`) it made sense to refuse a combination that mixed a
  full-screen app with another surface owning stdout. Promoted to the *default*
  interface, the same test inverted: `not args.inline` no longer means "the user
  asked for the TUI", it means "the user did not type `--inline`" — so both
  `openx serve` and every single-shot prompt exited 2 with "the TUI cannot be
  combined with --serve or a prompt", including the CI-friendly
  `openx "task" --output-format json` and the commands the `--help` epilog itself
  recommends. The interface decision now lives in `_resolve_interface(args, tty=)`
  (so the priority table is unit-testable without a terminal): serve and a prompt
  are *other surfaces*, dispatched before the interface is ever chosen, and the
  non-TTY fallback applies only to the path that really starts the TUI — a prompt
  in CI or `openx serve` in a TTY-less container just runs. An explicit `--tui`
  alongside them is ignored with one warning instead of killing the command, and
  `--inline` still wins as before. `tests/test_main_interface_guard.py` pins the
  whole table.

## 0.1.42 — The plan says what it is for, and the picker stops counting

- **The Plan header now carries the turn's request and the turn's state, so the
  state line goes away.** It used to read `Plan 1/3` with a separate
  `✻ Answering… 3s · esc to interrupt` row underneath the deck. It now reads
  `Plan explain the streaming layer 1/3 (✻ Answering… 3s · esc to interrupt)`:
  a plan is *for* something, and that something is its title; the row it replaces
  was the same sentence about the same turn, written twice — two places that can
  disagree, plus a row of viewport. One function builds the parenthesised segment
  for both surfaces (`ui/_deck.status_paren`, fed by `StatusLine.busy_state`
  full-screen and `_spinner_text`'s label inline), and `plan_queue` reports
  whether the status was actually absorbed — so a caller never *assumes* the row
  is gone. It only is when a Plan block was really drawn: a queue-only deck has
  no header to merge into, and a plan squeezed out by the budget must not swallow
  the state (it would simply vanish).
- **The saved row goes back to the transcript, on both surfaces.** Inline, the
  merged frame subtracts `_SPINNER_ROWS` from the static `_VIEWPORT_RESERVE`
  before computing the body window; full-screen, `StatusLine.set_collapsed`
  folds the widget (`display: none`, so its CSS margin goes too) while keeping
  the label and start time alive — the header's parenthesis is read from
  `busy_state`, and folding is "said somewhere else", not "not happening".
  Without that arithmetic the group would be one row *shorter* than before and
  the anchor would move every time a todo list appeared — the jitter this budget
  exists to prevent. `test_merged_status_hands_the_row_back_to_the_body` pins the
  two layouts to the same height.
- **The title yields before the numbers do.** A long request is clipped by
  *cells* (`ui/_deck.clip_cells` — CJK and emoji are two columns, and a
  character-count clamp would leave a line still too wide, which Rich then
  trims from the tail: the tail is the count, the `▲ stale` marker and the state
  segment). Below eight spare cells the title is dropped entirely rather than
  leaving a stump — `解构…` reads like a plan item, not like a heading.
- **Agents is a picker, not a numbered list.** The rows were `❯1 explore
  streaming · 3 tools · 4s` — an index next to a spinner that invites you to
  count, and whose numbers came from `FleetMonitor` registration counters that
  `reset()` never rewinds. They are now `✢ explore streaming · 3 tools · 4s` with
  a constant two-cell marker (`❯ ` / `  `), and the leading entry is the main
  agent labelled with *what it is doing* — the `activeForm` of the plan's
  in-progress item (`current_task_label`, the same verdict the Plan row makes, so
  the two panels cannot tell two stories), falling back to `main answer`. The
  detail header drops its `Agent N:` prefix for the same reason.
- **You can click an Agents row.** `fleet_panel` returns the rows *and* a
  `{row: target}` map (the row arithmetic exists once, so nothing re-counts the
  activity lines), `DeckView` turns a click into `RowClicked`, and the app
  assigns `_fleet_focus` — exactly what `Ctrl+O` does, one keystroke cheaper.
  The header says `· ^O or click to switch`, because a header must never
  advertise an action that does nothing; plugin-panel rows carry no target and
  clicks on them are inert.

## 0.1.41 — Content changes open by default

- **Text-operation blocks (`edit_file` / `write_file`) now show their diff without
  a keystroke.** The full-screen `ToolBlock` used to mount collapsed like every
  other tool, so the change — the one thing you actually came to read — hid behind
  a title line until you clicked it. It now mounts expanded when it carries a
  change preview (`ToolBlock.__init__`: `diff is None` → collapsed), and an
  explicit `collapsed=` still wins. Think-before-you-read was exactly backwards:
  the diff *is* the answer to "what did it do".
- **The inline transcript follows suit: the diff fold budget goes 12 → 40 rows.**
  Both surfaces take the number from one place (`ui/_diff.DIFF_DEFAULT_LINES`),
  because how much of a change is visible by default must not depend on which
  interface you happen to be in. 40 rather than "everything" is deliberate: the
  inline scrollback is append-only, so lines committed expanded can never be folded
  back, and 200 rows by default would permanently flood the transcript for one
  large refactor. Ctrl+T still goes to the 200-row hard cap there — on the diff
  path the hotkey now means "show even more", not "fold/unfold".
- **Running a change no longer pre-announces it.** While a text operation is still
  executing, the full-screen body shows `running…` instead of the preview diff —
  same rule the inline path already had (and the same rule as "a failed operation
  never shows the unapplied diff"). A failed operation also keeps its expanded
  state: folding it back would hide why it failed.
- **The transcript follows the diff into view.** A block body grows up to 41 rows
  when the result lands, so `StreamView` calls `app.follow_tail()` after
  `set_result` — following only when the view was already at the bottom, so a
  scrollback review is never yanked away.

## 0.1.40 — The approval prompt stops speaking JSON

- **Permission prompts now lead with what is about to happen instead of dumping
  `json.dumps(args, indent=2)`.** The body used to be the tool's raw arguments,
  so approving a shell call meant parsing `{"command": …, "timeout": 60}` in your
  head first. It now reads `$ npm test` on a bright line, with at most two dim
  `· cwd: openx/`-style lines for disambiguation (formats follow Claude Code's
  `Bash command` / path / `Grep pattern` shape). Write and edit tools still show
  the syntax-highlighted diff; that path is unchanged.
- **`ui/_tool_preview.py` is the single format source** (`format_tool_preview` →
  `primary` lines + `meta` lines, plus `preview_text` for rich surfaces). The
  `· ` prefix is the split marker: the executor builds the plain-text body once
  and all three surfaces — inline dialog, the streaming panel below the input
  box, and the full-screen TUI modal — render that same body, so the prompt
  looks the same wherever you approve it.
- **Unknown tools fall back to `key: value` lines, never JSON.** Third-party
  plugin tools and MCP servers with custom schemas get one line per argument
  (dedicated builders cover `shell`, `write_file`, `edit_file`, `read_file`,
  `grep`, `glob`, `list_directory`, `web_*`, `task`, `workflow`, `todo_write`,
  `ask_user`, `memory`, MCP (`mcp__server__tool`), and the plugin tools).
  Output is bounded: ≤ 8 preview lines, values clipped at 100 chars, longer
  commands per-line clipped with `…`, and anything hidden collapses into
  `· … +N more` — a long `write_plugin` body can no longer eat the viewport.
- **The streaming panel keeps its budget.** The embedded prompt lives below the
  input frame and shares the viewport with the fleet/plugin panels, so it shows
  one bright line plus at most two meta lines (each still exactly one terminal
  row, `no_wrap` + ellipsis). Previously it squeezed the JSON into a single
  100-character line, which was both unreadable and still tall enough to cost a
  row.

## 0.1.39 — The full-screen transcript folds command sprees

- **Consecutive completed tool calls now fold into a one-line summary in the default
  TUI** (`● Ran 4 commands`, `● Read 2 files, searched 1 pattern`), the way the inline
  transcript has folded them since its own grouping landed. Until now the full-screen
  interface mounted one `ToolBlock` per call, so an agentic run that shells out a dozen
  times painted a dozen near-identical collapsibles — the transcript's loudest noise source.
  Membership follows the inline rules exactly: only completed, successful, groupable calls
  (read-only probing plus `shell`; the allowlist is `ui/_helpers.GROUP_PHRASES`); a text
  segment, a write, an error or an orphan result breaks the run; a single call stays
  individual; parallel members fold only once all finish. The summary block mounts at the
  run's first member and later completions fold into it, so the count grows in place.
- **The fold is a `Collapsible`, not a frozen line.** The inline fold lives in scrollback,
  where printed lines cannot be rewritten, so Ctrl+T stops working once the group commits.
  The widget tree re-renders freely: a group stays clickable (Enter on the title bar, or
  Ctrl+T's global toggle) forever, and the expanded body lists every member —
  `● name (argument summary)` head line plus a `⎿` result preview, three lines each with
  `… +N lines` overflow.
- **The grouping table and the summary phrasing moved to `ui/_helpers.py`**
  (`GROUP_PHRASES` / `GROUP_MIN` / `group_summary`), next to the other cross-surface
  helpers. `services/streaming.py` keeps private aliases and now calls the shared function:
  which calls may fold and what the folded line says have one answer for both surfaces.
- **Fixed a latent crash in TUI block titles:** Textual parses `str` titles as its own
  markup, and tool summaries are model-authored arguments — a command like
  `grep -o '[/]' x` raised `MarkupError` and took the whole block (and the turn's render)
  down. `ToolBlock._make_title` and the new group title build a rich `Text` instead, which
  also brings the bold-name / dim-summary hierarchy into the title bar. Inline rendering
  had escaped its summaries all along; the two surfaces now share that discipline.

## 0.1.38 — The full-screen surface draws the inline box

- **The full-screen TUI now lays out what the inline surface prints, instead of
  approximating it.** The input line was two rules with a `TextArea` between them; the
  user's turn was a Rich `Table` whose width came from `Console._terminal_width` (the
  real terminal's column count, which under the app has nothing to do with the app's
  width — the slab was laid out too wide and clipped); blocks carried `Collapsible`'s
  default skin (`hkey` top border, `$surface` background, padding), so a screen of
  twelve blocks was twelve `▔▔▔` rules and twelve dark bands; and chrome each added
  `padding: 0 1`, putting the transcript, the decks, the status line and the input box
  one column apart. All four are gone, and the result is the inline layout column for
  column.
- **The input box is the inline four-row box**: top rule / `❯ input` / bottom rule /
  `auto · 1.2k in · 3.0k out`. It is assembled from three widgets because `TextArea` has
  no prompt column — `#prompt-row` carries the rules as its top and bottom border,
  `#prompt-glyph` is the `❯` gutter, `#prompt-status` is the fourth row. The status text
  comes from the new `ui/_helpers.status_text`, **the same function** the inline
  `PromptMixin._status_text` calls, fed from the same two counters
  (`Console._input_tokens_view` / `_output_tokens_view`, now backfilled by
  `print_user_prompt` before it hands over to `app.ask()`) and the current
  `Console.mode`. A row that reads the same numbers on both surfaces cannot drift.
- **`_sync_height` asks the widget for its own border rows** instead of assuming two:
  the main input line draws its rules on the parent container (0 rows), while the
  dialog's `#modal-input` draws them on itself (2 rows). A hard-coded constant collapses
  one of the two — which is exactly what the first cut did to the `/skill add` dialog.
- **`UserMessage` is the banner block**, not a sink `Table`: `ui/_style.py`'s
  `USER_BANNER_BG` / `USER_BANNER_TEXT` interpolated into its `DEFAULT_CSS`, `❯` from the
  same accent constant, body appended literally (user input may contain `[x]`, which
  markup would swallow as a style tag).
- **Spacing is a layout concern now.** The inline surface prints blank lines because in
  scrollback printing is the only tool; here the gap is CSS `margin` on the block
  classes, and `_is_blank` drops standalone empty `print()`s on the way in (composite
  renderables are kept — their blank lines are content). Entry rhythm is exactly one row
  instead of "whatever was printed".
- **The status line shares the clock**: `spin_glyph()` from `ui/_style.py`, the same
  absolute-time frame function the deck's running items use, so the spinner, the plan's
  in-progress row and a running subagent turn in phase. And it hides itself when idle
  (`display = False`) — a blank row is a row of viewport.
- **Code highlighting follows `config.syntax_theme`** (`app.syntax_theme` →
  `markdown_answer` and the permission dialog's diff preview) instead of hard-coded
  `monokai`, so a code block does not change colour because the surface changed.
- **Fixed in passing:** the Agents header printed `Agents (2)· ^O switch` — no space
  before the separator. The row format is shared, so the inline surface had the same
  bug; both are fixed at the source (`ui/_deck.py`).

## 0.1.37 — The plan stops lying when nobody updates it

- **A stale plan is worse than no plan.** The Plan panel renders `agent.todos`
  verbatim, and that list only changes when the model decides to call `todo_write`.
  In one long turn it can run a dozen tool rounds first, or never — and the panel kept
  rendering the old list **in the present tense**, because the `in_progress` row shows
  `activeForm`, whose entire meaning is "what I am doing right now". Reported as "the
  plan does not match what the model is actually doing"; the panel was not misdrawn, the
  data was stale and nothing ever told the model so.
- **The model now gets told.** `_todo_rounds_since_write` counts *tool rounds* (one
  model request that produced tool calls = one decision point), reset by any batch
  containing `todo_write`. Past `TODO_STALE_ROUNDS` (6) a note is appended to the
  outgoing `message[0]` naming the tool and both ways out — rewrite the list, or pass an
  empty one if the plan is done or abandoned, so exiting is cheaper than ignoring it.
  It carries **no round number**: a number would change the string every round, which
  changes `message[0]` every round, which breaks the provider's prefix cache for the
  whole conversation. The note is never baked into `self._system_prompt` — that field is
  the cacheable identity rebuilt by assembly changes.
- **The user gets told too**, because a reminder is a request, not a guarantee: the Plan
  header carries `▲ stale` while the list is suspect, so "old news" and "stuck" are
  distinguishable at a glance. It is appended to the existing header line, so the
  `1 row ≡ 1 terminal row` geometry, the viewport budget and the inline erase arithmetic
  are untouched; `stale` defaults to `False`, so every pre-existing call site renders
  byte-identical output. `/todos` says it in words (`▲ 12 tool rounds since the last
  update — this plan may be behind what the agent actually did`).
- **Not stale** when the agent is a subagent (nothing renders its list — pure token
  waste, same rule as "mode instructions are injected top-level only"), when there is no
  list, or when every item is `completed` (an all-done deck collapses to `✓ Plan N/N`,
  a record of finished work rather than a progress claim). The counter deliberately
  carries across turns: a plan left unfinished last turn goes stale exactly like one
  written this turn.
- **Both loops, both surfaces.** `_note_tool_round` is called from `_run_inner` *and*
  `_turn_stream` — the TUI and the REPL both stream, so wiring only `run()` would have
  left the surfaces users actually see unpatched. `todos_stale` reaches the panels as its
  own provider (`StreamingService` / `TuiStream` → `DeckSource`) rather than a synthetic
  key inside the todo dicts, because every key of those dicts is echoed into the system
  prompt and the marker would leak into the model's context.
- **No scrollbar in the full-screen TUI.** The draggable column on the right of the
  transcript and the subagent detail view is gone (`scrollbar-size-vertical: 0`): nothing
  in the key map drags it and the wheel dispatches by pointer position, so it was pure
  chrome — and it cost a column, since Textual reserves a gutter for a visible bar
  (77 → 78 usable columns in an 80-column terminal). Scrolling and the
  follow-unless-you-scrolled-up behaviour are unchanged.

## 0.1.36 — The plugin contract stops riding along on every request

- **The system prompt now carries a catalog of `prompt packs`, not their text.**
  `plugin-authoring` — the plugin/component authoring contract — used to be appended to
  every top-level system prompt: 2,749 characters, paid on every request of every session,
  including the overwhelming majority that never write a plugin. It is now one line in a
  catalog (723 characters), and the body enters the prompt only once it is active. Net
  saving when idle: **2,026 characters per request**; the cost of the trade is 821 extra
  characters while a pack *is* active — one pack body plus the catalog line that says so.
- **One implementation, four ways in.** Activation means exactly three things — add the
  name to the session set, emit a `prompt_pack` ledger event, rebuild the cached prompt —
  and they happen in one place (`agent.activate_prompt_pack`). The channels: the model
  calls the new **`load_prompt` tool** (the intended path — the catalog line tells it what
  it does not have); the user types **`/prompt <name>`**; the user's message *matches a
  trigger* (substring, so 「帮我写个插件」 hits `插件`); or **`write_plugin`** is called and
  activates it as a fallback, because the admission gate validates precisely that contract.
  Activation is idempotent, so a model that calls `load_prompt` twice does not leave two
  events in the ledger. `_sync_system_message` already re-reads the prompt each round, so a
  `load_prompt` inside a turn affects **the next round of that same turn** — not the next
  user message.
- **`prompt_pack` is a ledger event with a `reason`.** "How did the model suddenly know
  this contract" gets an answer that survives the session: `tool` / `command` / `keyword` /
  `write_plugin` / `deactivate`, plus the body's character count for budget accounting.
  Session-scoped (like `memory_recall`), not a cross-session decision.
- **Triggers are lowercase by contract.** `PromptPackRegistry.match` lowercases the input
  and leaves triggers alone, so an uppercase trigger can never fire — a test pins it for
  every built-in pack. Substring matching over tokenization, because Chinese has no spaces
  to split on. Kept deliberately narrow: a false positive costs a whole body of tokens, a
  false negative costs one `load_prompt` call.
- **Subagents get nothing.** Capability inheritance is a subset of the parent's: a child
  gets an empty registry, no catalog line, and no `load_prompt` tool — the delegated job
  should not inherit, or pay for, the top-level authoring contract.
- **Removing a resident fragment is a two-part edit.** The `PLUGIN_SPEC` import and its
  single use had to go together; either one alone is a `NameError` at agent construction.
  `write_plugin`'s description also had to change — it told the model to "follow the plugin
  format in your instructions", a place that no longer exists, so it now names the pack.
- **`/prompt`** (`/prompts`): list packs with `○`/`●` and their sizes, `/prompt <name>` to
  load, `/prompt off [name]` to unload (bare `off` = all). Loading prints the character
  count and says plainly that the text lands in the *next* request.
- Documented as a subsystem: [prompt-packs.md](docs/subsystems/prompt-packs.md)
  ([中文](docs/subsystems/prompt-packs.zh.md)), and the context fragment is a fourth
  `builtin-context` registration (priority 60, after instructions / memory hints / skills).
- **`GET` / `POST /api/prompts`** for the Web surface: the catalog with `active` flags
  (no bodies — the UI should not pay for tokens the model may never need) and a toggle that
  calls the same `activate_prompt_pack` as the command, so the ledger event is identical.
  Settings → 提示包 renders it: one card per pack with a load/unload button, its character
  count and trigger tags, and a footer that says the state is session-scoped — because
  "loaded" that silently resets on restart would otherwise look like a bug.

## 0.1.35 — The Agents panel becomes navigable, and one diff gets one color

- **`Ctrl+O` / `Alt+0…9` in the full-screen surface open a subagent's detail
  view.** `#detail` is the screen's second `1fr` child (the transcript is the
  other), so picking a target swaps the transcript block out and leaves the
  status line, the input line and both decks in place — the inline surface's
  "body slot switches to that subagent", without losing the ability to queue a
  follow-up while reading. The rows come from `ui/_deck.py`
  (`detail_header` / `detail_body`), the same builders the inline
  `_detail_view` uses. Deliberately **not** `↓` select + `Enter`: the input line
  is always editable here and `↑`/`↓` already mean history/caret
  (`tests/tui/test_input.py` pins both), so the Agents header says `· ^O switch`
  instead — `fleet_lines(hints=…)` now takes `True` / `False` / a string, because
  a header must advertise the keys that actually work, and "nothing" is not the
  only alternative to the inline wording
- **Header and body are two `Static`s.** The header carries the spinner and the
  elapsed time (rewritten at 5 Hz); the body is the subagent's captured stream,
  rewritten only when new lines land. One widget would force the second to
  follow the first's cadence — 200 lines × 5 Hz of pure layout churn. The body
  is the one place in the deck module that **may wrap** (it is raw subagent
  output in a scroll container, where truncation hurts more than wrapping), and
  `detail_body` degrades a line with bad markup to plain text — `format_stream_event`
  returns model text unescaped, so a stray `[` used to be able to kill the frame
- **The edit diff is now colored on every surface, from one decision.**
  `ui/_diff.py` gained `diff_line_style` / `diff_line_kind` (header lines win over
  `-`, so `--- a/x` is dim and not "deleted") plus `TEXT_OP_TOOLS` — the set of
  tools whose output carries a unified diff. The inline transcript, the
  full-screen `ToolBlock` and the `openx serve` web client all defer to it:
  green means "added" in all three, and adding a new file-writing tool is one
  name in one place
- **`ToolBlock` bodies are layered now**: with a change preview
  (`edit_file` / `write_file`, probed *before* execution) the body is
  `⎿ +A −D` plus a syntax-highlighted diff and the raw output is **not** echoed
  a second time; otherwise the output is classified per line; on error the body
  stays red and the previewed diff is withheld — a failed edit means the change
  did not happen. `TuiStream` had been accepting `tool_lookup` and never using
  it, which is why the full-screen surface showed a `+`/`-` diff in one flat
  colour
- **`openx serve` ships the classification, not the syntax.** `tool_use` and
  `tool_result` carry an optional `diff` payload (`{"path","added","removed",
  "rows"}` where each row is `{"kind": "add"|"del"|"hunk"|"ctx"|"more", "text"}`)
  and the browser only maps `kind` to a CSS class — the frontend never parses
  diff syntax, so it cannot drift from the terminals. The payload is omitted
  entirely when there is nothing to say (no preview probe, non-text tools,
  errors), and the fallback path sends `rows` **without** `path`/`added`/
  `removed` — the same "unknown means the key is absent" discipline as
  `duration_ms`. Row text goes through `textContent` and unknown kinds fall back
  to plain text, so a hostile filename cannot become either markup or a class
- **The inline surface keeps its behaviour byte for byte**: `_result_line_markup`
  and `_text_op_body` are now thin wrappers over the shared helpers, which
  `tests/ui/test_text_op_render.py` and `tests/orchestration/test_fleet_view.py`
  verify without a single changed assertion
- `tests/tui/test_streaming.py::TestToolBlockDiff` pins the TUI side (colored
  `+`/`-`/headers, a preview replacing the raw echo, errors withholding the
  diff, `ls -la` output staying uncolored, a failing `tool_lookup` degrading
  cleanly); `tests/serve/test_serve_session.py` pins the protocol side (preview
  → `tool_use.diff`, fallback rows → `tool_result.diff`, no diff on error, none
  for non-text tools, a raising probe degrading silently);
  `tests/serve/test_frontend.py` pins the web contract (kind whitelist,
  `textContent`, CSS classes, and a guard that the browser never re-implements
  the line test); `python -m openx.tui`'s demo now runs one real `edit_file`
  through the preview → diff path, so the demo keeps self-checking it
- Docs (both languages): a Decks subsection on the detail view, the Blocks table
  and key table updated, the "Agents panel is read-only" limit replaced by what
  is actually still missing (click-to-open, `↓`+`↵`, `Esc` to dismiss);
  `docs/openx-serve.md` documents the `diff` field and the coloring

## 0.1.34 — The status decks become panels

- **Plan, Queue, Agents and plugin `ui.panel` slots are pinned widgets now**
  (`#plan-deck` above the status line, `#agents-deck` below the input line —
  the same order the inline surface uses). `TuiStream` no longer swallows the
  providers it was handed: `start()` hands `todos_provider` / `fleet` / `panels`
  to `app.attach_decks`, and a 5 Hz timer renders them (the inline `Live`
  cadence). `--tui` previously showed none of the four, and plugin panels were
  never even collected
- **One shared line format.** `openx/ui/_deck.py` builds the rows for both
  surfaces — plan states with `activeForm`, the fold-to-one-line summary when
  everything is done, queue FIFO, the fleet's main entry plus an activity line
  under each running subagent, plugin panels with `svg:` lines skipped and bad
  markup isolated per panel. `StreamingService._deck_renderable` / 
  `_fleet_deck_renderable` / `_plugin_deck_renderable` are now thin wrappers, so
  "both interfaces look the same" is a property of the code. The spinner glyph
  moved to `ui/_style.py` alongside the marks for the same reason
- **Budget and geometry are explicit.** `deck_budget(height)` takes the smaller
  of `height // 4` and `(height - chrome - gaps - 3) // 2`, so two decks stay
  inside half the screen *and* the transcript keeps at least three rows (a
  12-row terminal would otherwise lose it entirely). `DeckView` writes
  `styles.height = len(rows)` instead of trusting auto-height, hides via
  `display: none` when empty (which drops its margin — the equivalent of the
  inline "gap only while the deck is there" rule), and re-pins the transcript
  scroll when its height changes
- **Visibility is deliberately not turn-scoped**: Plan/Queue and plugin panels
  stay as long as they have content (a `ui.panel` pet or monitor is meant to be
  resident; `agent.todos` outlives the turn), while Agents shows only during a
  turn — and the fleet is now `reset()` per turn like the inline service does
  (it used to accumulate forever in TUI mode)
- **The Agents header no longer lies**: the inline deck has `↓` selection and
  `Ctrl+O` for a detail view, which in a full-screen surface means swapping out
  the transcript — a different feature. `fleet_lines(..., hints=False)` drops
  `· ↓ select · ↵ view` so the header never advertises keys that do nothing
- A shared-budget bug surfaced once the TUI started using the same code: with
  both blocks overflowing, `plan/queue` could exceed its budget by a row (the
  trim loop could not shrink below two headers plus two `+N more` lines). The
  cascade now also retires whole blocks (queue first, it is only follow-ups) —
  inline geometry is otherwise unchanged
- `tests/tui/test_deck.py` (46 cases) covers the row semantics without an app,
  `DeckView`'s invariants (hidden empty, height == rows, no wrapping, never
  steals input focus), the compose order, the per-turn lifecycle and a 12-row
  terminal where nothing starves the transcript; `python -m openx.tui`'s demo
  now feeds real-shaped todos/fleet/panel providers, so the demo keeps
  self-checking the pipeline. Docs (both languages) gain a Decks section and the
  modified limits

## 0.1.33 — The input line becomes a real editor

- **The input line is now a `TextArea` (`PromptEditor`), not `Input`.** `Enter`
  submits, `Ctrl+J` / `Alt+Enter` / `Shift+Enter` insert a newline, and the frame
  grows with the content (1–8 rows, soft wrap included): a multi-line paste
  arrives intact and the caret reaches every line — which `Input`'s document
  model made impossible, since it has no `\n`
- **History is the inline REPL's history.** `tui/history.py` reads and appends
  `~/.openx/history` in prompt_toolkit's `FileHistory` format (a `# <timestamp>`
  header plus `+`-prefixed lines), so a command typed in `--inline` is on `↑` in
  the full-screen interface and vice versa. Append-only (two surfaces open at
  once cannot truncate each other), empty lines and adjacent duplicates skipped
  exactly like the inline `OpenXHistory.store_string`, and any IO failure
  degrades to "no history" instead of breaking the input line. `↑`/`↓` recall
  only at the first/last line — inside the text they move the caret — and a
  half-typed draft comes back when you walk past the newest entry
- **Dialogs type the same way**: `TextScreen` mounts the very same
  `PromptEditor`, so `ask_user`'s "Other" and `/skill add`'s multi-line
  instructions are written in one dialog instead of one dialog per line
- `Ctrl+R` / `Ctrl+T` became priority bindings: `TextArea` ships its own editing
  keys, and a future `ctrl+r` there must not silently shadow "fold all thinking"
- The slash menu keeps its two-path discipline — `Tab` / `Esc` bindings are gated
  by `check_action` (dead while the menu is closed) instead of calling `stop()`,
  which would also cut the bubbling path that delivers the key to the binding
  action. That gate is what lets `Esc` mean both "close the menu" and "interrupt
  the turn"
- `tests/tui/test_input.py` (39 cases) pins the ptk-compatible history format,
  multi-line submit / paste / newline keys, the growing and capped frame,
  history recall at the boundaries, `Tab` still walking the focus chain and `Esc`
  still reaching the interrupt; `tests/tui/conftest.py` points `HISTORY_PATH` at
  `tmp_path` for the whole directory, so tests never write into a real
  `~/.openx/history`
- `docs/subsystems/tui` (both languages) gains an "input line" section with the
  key table and the revised limits; the `textual` API list in `pyproject.toml`
  adds `TextArea`

## 0.1.32 — Clicks can no longer kill the input

- **Fixed: one click on the transcript bricked the input line.** Textual hands
  focus to whatever focusable widget you click — the `VerticalScroll` transcript
  container and `CollapsibleTitle` block titles included. After such a click no
  key reached the input at all (characters, `Enter`, `/quit`); with the
  full-screen TUI now the default interface this read as "can't type anymore"
- The transcript container and dialog bodies (`#modal-body`) are now
  non-focusable, and a click anywhere on the main screen returns focus to the
  prompt — typing works right after clicking a thinking block open or
  scrolling. Wheel scrolling and title-click toggling still work (they dispatch
  by pointer position and never needed focus); modals keep their own focus
  semantics (`OptionList` / `#modal-input`)

## 0.1.31 — Full-screen TUI becomes the default

### The flip

- **`openx` now starts the full-screen TUI.** The inline REPL — output in the
  terminal scrollback, thinking folded via Ctrl+R — becomes the explicit
  `--inline` escape hatch, and `--tui` degrades to a no-op compat alias (same
  interface as the default, so existing scripts and muscle memory keep working;
  if both flags are passed `--inline` wins with a warning)
- **Thinking stays collapsed by default, click to expand** — the headline
  behaviour the flip is about. In the widget tree folding is a `Collapsible`
  property; the inline implementation needed an unfixed-window state machine
  and Ctrl+R because scrollback lines can never be rewritten
- **Missing `textual` no longer bricks the CLI**: the default path prints a
  warning and falls back to the inline REPL; only an explicit `--tui` fails
  with exit 2 and an install hint. Same for a non-TTY stdin/stdout (pipe, CI):
  warn once, run inline
- The TUI remains mutually exclusive with `--serve` and a one-shot prompt —
  those surfaces own stdout in ways a full-screen app cannot share (`--inline`
  accepts them as before)

### Dialogs adopt the inline open format

- **Modal screens are the inline `_raw_select` menu, fully open**: the
  `ChoiceScreen` / `TextScreen` paint no dim overlay (transparent screen — the
  transcript stays visible behind the dialog) and their content is a
  full-width, flush-left column docked to the bottom — bold title line, body,
  the bare `●` option list (selected row `●` + bright bold text, colour
  carried by the prompt `Text` itself, the OptionList's reverse-video
  highlight stripped via CSS), other rows dim, trailing
  `(↑/↓ to choose, Enter to confirm, Esc to cancel)` hint line in English,
  matching the inline renderer verbatim. Multi-select rows keep `✓`/`·` marks
  ahead of the cursor dot; `TextScreen`'s input shares the main input's frame
- **The input line wears the inline frame**: `#prompt` drops Textual's
  rectangular border for the inline prompt's look — two thin horizontal rules
  (`border-top`/`border-bottom: tall`, colour `#585858` = 256-colour 240, the
  same grey as the inline `_style.CHROME` rule) wrapping the input, no side
  borders. Textual's CSS does not accept Rich colour names (`grey35` fails to
  parse), hence the hex
- **No footer.** The key-hint bar (`^Q quit   ^R thinking   ^T expand all`) is
  gone — the bottom ends at the input line. The keys still work (bindings
  flipped to `show=False` now that nothing displays them); the hints live in
  the input placeholder and the dialogs' own hint lines
- **Fix: dialogs crashed with `NoActiveAppError` in the real `run_tui` setup.**
  The REPL coroutine is spawned as a sibling task of the app; `active_app` is a
  ContextVar that sibling tasks don't inherit, so a dialog's `compose()` (which
  needs it before the widgets are attached) blew up outside tests — `run_test`
  bodies run inside `app._context()`, which is why the suite never caught it.
  `run_tui` now spawns the REPL task inside `app._context()`

### Slash-command completion menu

- **Typing `/` in the input line pops a candidate menu** — the fullscreen peer
  of the inline prompt_toolkit completion. Same data source
  (`cli.commands.menu_entries`), same matching rules verbatim (line starts with
  `/`, command name has no whitespace yet, prefix matches canonical names and
  aliases, case-insensitive), same keys: ↑/↓ move the cursor (`●`), Tab applies
  + trailing space, Enter applies the canonical name (`/he` → submits `/help`)
  and submits, Esc dismisses the menu only (bubbling to interrupt when closed)
- `SlashMenu` (`openx/tui/slash.py`) renders a fixed pool of rows updated in
  place — no runtime mount/unmount (that path crashed Textual's compositor);
  `PromptInput` (`app.py`) routes the keys. Two Textual subtleties documented
  in code: `prevent_default()` (breaks the MRO key handling) vs `stop()` (would
  also kill bubbling, so the binding actions never fire — Esc regression), and
  `check_action` gating the bindings off entirely when the menu is closed so
  Esc still reaches the app's interrupt binding

### Slash-command menus become modal screens

- **`/config`, `/model <group>:<role>`, `/mcp add|remove`, `/skill add|remove`,
  `/release` and `/clear` now work in the TUI** instead of raising
  "not available in --tui yet". Two async-first entries on `Console` —
  `select_async` (choice) and `ask_text_async` (free text) — hand over to
  `app.select` / `app.ask_text` when a TUI is attached and delegate to the
  inline implementations verbatim otherwise, mirroring the existing
  `ask_user_question_async` / `confirm_plan_async` pair
- `app.select` is just another `ChoiceScreen` — a fourth question still does
  not need a third screen. Cancellation unifies to `None` / `""`, matching the
  menus' existing "Cancel/Done" semantics; inline Ctrl-C/EOF is normalized the
  same way so a stray Esc cancels the command, not the session
- `/clear` removes the transcript widgets (`app.clear_transcript`) instead of
  `raw.clear()`, which under the sink only lands in the measuring `StringIO`

## 0.1.30 — `--tui` dialogs: the blocking questions become modal screens

### Two screens instead of raw-mode cursor arithmetic

- **Permission ASK, plan approval and `ask_user` are `ModalScreen`s**
  (`openx/tui/modals.py`): one `ChoiceScreen` plus one `TextScreen` cover all
  three — the difference is data (title, body renderable, option table), so a
  fourth dialog will not need a third screen. The inline implementations put the
  tty into raw mode and position the cursor by counting lines, which is
  incompatible with the app owning stdin *and* the screen
- **Cancellation is fail-closed**: `Esc`, app shutdown or a lost screen all
  resolve to the conservative answer — deny, do not execute, unanswered. A
  dismissed dialog can never become an implicit authorization, and the permission
  option order stays *allow once / don't ask again / reject* so an extra `↓` lands
  on the narrower grant
- **Tool code needed no edits**: `Console.ask_permission` checks `_tui` and hands
  over to the app; `ask_user`/`confirm_plan` ride the **async-first** entries
  (`ask_user_question_async` / `confirm_plan_async`) that `tools/console_dialog.py`
  already prefers — the same pair the `--serve` browser surface uses. Detach, and
  they delegate to the inline implementations verbatim
- **No dangling `await`**: every modal resolves a `Future`; `App._close()`
  resolves all pending ones with their defaults before exiting, and a dialog
  requested after shutdown returns its default immediately. A tool blocked in
  `ask_permission` used to be able to outlive the interface — that is a deadlock,
  not an exit. The status line says `Waiting for you…` while a dialog is up
  instead of `Answering…`
- **Unmigrated entries fail loudly instead of garbling the screen**: slash-command
  menus (`/config`, `/model`, `/mcp add`, `/skill create`, `/resume`, …) still use
  the inline selectors, so under `--tui` they raise `TuiInputNeeded` — caught by
  `handle_slash_command` / `_stream_response` and shown as one warning (command
  dropped, session continues, screen untouched)
- **`Esc` is an app binding without `priority` now**: a priority binding would be
  evaluated before the *modal screen's* binding and make dialogs uncancellable.
  The input line has no `Esc` binding, so the key still bubbles up and interrupts
  a turn; screen bindings win over app bindings — exactly the layering both
  meanings need
- **A naming landmine fixed**: the app's teardown flag was called `_closed`, which
  is `MessagePump._closed` — Textual's own "queue is closed" switch that makes
  `post_message` **silently drop** messages. `_close()` therefore swallowed the
  `ExitApp` posted right after it and the app sat in `_process_messages` forever
  (the test suite hung instead of failing); it is `_tui_closed` now
- Docs: `docs/subsystems/tui.md` (+ zh) gains a Dialogs section, the revised key
  table, the honest remaining limits (slash menus and single-line input) and the
  `_closed` footnote; `tests/tui/test_dialogs.py` adds 34 tests including the
  bounded "closing really ends the app" regression probe

## 0.1.29 — `--tui` streams: the event stream gets a second renderer

### Same chunks, same seam, none of the cursor arithmetic

- **`TuiStream` has the same surface as `StreamingService`** (`start` / `feed` /
  `done` / `cancel` / `pause` / `set_cancel_target` / `esc_interrupted`) and
  renders into widgets instead of a Rich `Live` region. `interactive.py` picks a
  backend in one function (`_make_display`); every line of wiring below it —
  permission/dialog hooks, the `_StreamInterrupted` path, checkpoint flushing on
  interrupt — is unchanged
- **`--tui` turns are streaming now**: string tokens build one Markdown entry
  (re-rendered at most 10×/s), `StreamReasoning` mounts a `ThinkingBlock` that
  freezes to `● Thought for Ns` on the first non-reasoning chunk,
  `ToolStartEvent`/`ToolResultEvent` drive `ToolBlock` from running to done/error.
  A tool block **closes the answer segment** — later text opens a new entry, the
  inline text/tool alternation
- **Tool results pair by `call_id`** when the provider supplies one (falling back
  to "first running block with that name"): parallel calls to the same tool land
  in the right block, which the inline name-matching rule cannot do. Orphan
  results are never dropped; `task` starts stay suppressed and only the result
  is echoed (with its description)
- **`Esc` really interrupts**: a priority binding (works while typing) calls
  `TuiStream.interrupt` — per-turn latch, cancels only the registered
  stream-consumer subtask via `loop.call_soon_threadsafe`, `esc_interrupted`
  decides swallow-vs-raise, handler unbound on `done()`/`cancel()` so a stray
  press cannot touch the next turn
- **Enter during a turn queues instead of sending**: it goes into
  `console._input_queue` — the channel the inline REPL already drains between
  turns — and the transcript echoes `↳ queued: …`
- Two silent-failure bugs fixed on the way: `RichEntry.update` now swaps
  `source` alongside the renderable (`Static.update` does not, so the streaming
  answer's current source was stale), and the app's drain/spinner timers are
  shutdown-safe (a timer firing after the widget tree is gone used to raise
  `NoMatches` out of the exit path)
- `python -m openx.tui` drives the demo through `TuiStream` with real event
  objects — the demo is a self-check of the production pipeline, not a parallel
  mock of it
- Docs: `docs/subsystems/tui.md` (+ zh) gains a Streaming section, real `Esc`
  semantics and the honest limits (dialogs and single-line input are still on
  the inline implementation); `tests/tui/test_streaming.py` adds 30 tests
  incl. one end-to-end `_stream_response` run that asserts no inline
  `InputCapture` is started

## 0.1.28 — `--tui`: the full-screen surface, stage 0

### A Textual widget tree replaces cursor arithmetic for the two things inline rendering cannot do

- **`openx --tui`** runs a full-screen interface (`openx/tui/`) while the inline
  REPL stays the default. The screen is a widget tree, so folding a block is a
  property of a control rather than a redraw state machine
- **Three seams, no agent rewrite**: output (`Console._console` → `TuiSink`,
  which enqueues Rich renderables for the app to mount — bounded queue, single
  consumer, stray writes land in a `StringIO` measure console), input
  (`print_user_prompt` → `app.ask()`, returning the same `None` the inline path
  returns on EOF), and session (app + the same `run_interactive` coroutine
  concurrently in one event loop, either side ending stops both)
- **Collapsible blocks**: `ThinkingBlock` / `ToolBlock` default to collapsed;
  click the title bar, or focus it and press Enter. `ctrl+r` toggles thinking
  blocks, `ctrl+t` expands/collapses all. A **frozen** thinking block stays
  foldable — in the inline path freezing commits it to scrollback permanently
- **Escape hatch**: `Console.detach_tui()` restores the original Rich console and
  the inline input path, so the inline implementation keeps working untouched
  until stage 6 deletes it
- **`python -m openx.tui`** offline demo (no model, no network) drives the same
  widget operations the streaming pipeline will use
- **Stage 0 limits, stated in the docs**: turns are non-streaming (`Live` and
  Textual cannot share a terminal), inline dialogs are not migrated (run with
  `-y` / auto mode), the input line is single-line, `Esc` does not interrupt yet
- **`validate_tool` gained a real station**: a duck-typed tool without
  `to_openai_schema` used to pass every check and then crash startup in
  `agent._compute_tool_schemas`; it is now rejected with a warning
- Dependency `textual>=8,<9` (requires `rich>=14.2`, compatible with `rich>=14,<16`);
  `tests/tui/` asserts widget state through `App.run_test()` + `Pilot` and skips
  when textual is absent. Docs: `docs/subsystems/tui.md` (+ zh), architecture tree

## 0.1.27 — ui.panel learns SVG: image pets in the web task panel

### `svg:<file>` lines render as plugin assets on the web; the terminal gets the fallback

- **The line convention**: a ui.panel `render()` may return lines like
  `svg:pet.svg` — a reference to a file in the plugin's own root. The web
  task panel renders it as `<img src="/api/plugin-asset/<plugin>/<file>">`;
  **CSS/SMIL animations inside the SVG play for free** (tail wag, blink —
  zero frame-rate cost). The terminal deck skips `svg:` lines (it cannot
  draw SVG), so a panel that wants both surfaces ships an ASCII fallback
  line alongside
- **`/api/plugin-asset/<plugin>/<path>`**: serves the file from that
  plugin's root — ACTIVE plugins only (behind the trust gate and admission),
  `resolve()` prefix guard against traversal/symlink escape, extension
  whitelist (svg/png/jpg/jpeg/webp/gif), 256 KiB cap (Cordis' icon limit).
  The web builds `<img>` src from the panel's owning plugin + the declared
  filename only — the line content never enters HTML
- **Panels now carry their owner**: `UiPanelCollector.panels()` yields
  `(name, plugin, lines)` — serve projects `plugin` into the broadcast so
  the client can resolve assets; terminal deck ignores it
- **The desktop pet is a directory plugin now**: `desktop_pet/plugin.py` +
  three mood SVGs (idle `pet.svg` with tail-wag/blink CSS animation, happy
  `pet-happy.svg` in green with hopping hearts, hungry `pet-hungry.svg` in
  grey) — the web panel switches the whole SVG by mood while the terminal
  keeps the ASCII fallback and `pet_feed`
- Tests: asset endpoint (serve/traversal/whitelist/unknown/inactive),
  3-tuple collector projection, deck `svg:` skip

## 0.1.26 — `plugin_manager` / `plugin_inspect`: the model gets the console

### Cordis `plugin_manager` / `cordis_inspect` parity, plus MCP bundles

- **`plugin_manager` (ASK)** — the model-facing packaging tool: `install`
  (absolute dir with `plugin.py`, or a single `.py` → admission sandbox →
  user plugins dir → session load, refuses over existing, cleans up on load
  failure), `set_enabled` (writes the settings disabled table + recomposes —
  builtins refuse), `list` (installed with phases + discoverable-but-unloaded).
  Every mutating action asks, matching DSH's "each `plugin_manager` action
  needs approval"
- **`plugin_inspect` (read-only)** — the model reads the contract before
  writing code: `list` registered entries per kind with their owning plugin;
  `query` one entry (owner, summary, trust, permissions, config schema,
  warnings); `config` a plugin's schema plus current user values. This is
  the OpenX answer to `cordis_inspect_list`/`query` — registration is
  introspectable instead of guessed
- **MCP bundles**: a directory plugin may ship `mcp.json` (same shape as
  settings `mcpServers`, stdio). At startup the agent ensures the plugin set
  is loaded, collects bundles from ACTIVE plugins only (trust gate and
  sandbox semantics already gate that set), and merges them — settings-declared
  same-name servers win. Failures degrade to warnings, as MCP always does
- Docs updated in both languages (meta-tools + the `mcp.json` convention);
  4 new tests incl. a real end-to-end dir-plugin install through the sandbox

## 0.1.25 — Plugins get a config system (Cordis `Config` parity)

### A plugin can declare what it accepts; the user configures it; it's validated at load

- **`manifest.config` (JSON Schema subset)**: a plugin declares its
  configurable surface in `__openx_meta__.config` — `type`/`properties`/
  `required`/`enum`/`items`/`minimum`/`maximum`/`default`. Zero new
  dependencies: the validator (`kernel/assembly/plugin_config.py`) implements
  this subset itself and says so — anything outside it is "not validated",
  never silently trusted
- **Storage and injection**: user values live in settings.json under
  `plugins.config.<plugin_id>` (`OpenXConfig.load/save_plugin_config`).
  At load the values are validated against the schema — a violation **refuses
  load** with the offending keys named (Cordis validates at activation; so do
  we) — then `default`s are merged and the result is injected as
  **`ctx.config`**. Plugins without a schema get the raw dict; builtins get
  `{}`
- **`/plugin config <name>`** shows the schema plus current values;
  `/plugin config <name> <json>` validates and saves (bad JSON or schema
  violations name the problem and change nothing); `reset` clears. The
  config section is part of the composition key, so a save rebuilds the
  bundle on the next turn — the command also force-reloads to make it live
  immediately
- Docs updated (manifest reference + `ctx.config` in both languages);
  6 tests (gate, validate/merge, injection-with-defaults, fail-load,
  no-schema passthrough, command view/set/reset)

## 0.1.24 — The task panel stops guessing

### Pairing by id, measured time, and human gates as observable events

- **Pairing by id, not by name**: `tool_use` / `tool_result` now carry the
  model's `call_id` and the `round` (which model request produced the batch)
  end to end — `ToolStartEvent` / `ToolResultEvent` → protocol → panel. Parallel
  calls of the same tool used to be matched "same name, last in first out", so
  two `read_file`s in one batch swapped results and durations. The chat
  transcript pairs on the id too
- **Durations are server-measured** (`tool_result.duration_ms`: tool_use →
  tool_result on the server, per turn): a client that attaches late would
  otherwise time every replayed step at 0ms. Unknown start → the key is absent
  and no duration is shown — never `0ms`, which reads as "instant"
- **No fabricated progress**: the hardcoded bar widths (35% / 60% / 85%) are
  gone. Total steps are unknown until the turn ends, so the bar is
  indeterminate while running and settles at 100% only when the turn does. The
  subline reports facts — step number, round number, elapsed, "no new events
  for Ns" — never an ETA
- **Human gates become events**: an `interaction` (open → close + outcome)
  follows every `permission_request` / `ask_user` / `plan_request`, so "waiting
  for you" stops looking identical to "a tool is running". Outcomes separate
  `approved` / `denied` / `timeout` / `answered` / `skipped` / `rejected` /
  `cancelled` (Esc took the turn down) / `disconnected` (last client left,
  fail-closed) — system behaviour never masquerades as the user's decision. The
  request event still comes first: old clients only know that one
- **`interrupted` says who** (`kind`), in the panel too
- **The transcript survives a refresh**: `GET /api/flow` projects the same
  `_trace_rounds` source as `/api/trace`, with outputs merged into steps by
  `call_id`; the panel loads the last turn from it on boot, on replay and when
  the tab opens — no more blank rail after F5
- **Honest history**: session messages don't persist `is_error` or per-step
  timing, so archived turns show no duration and leave the status unknown
  rather than claiming success; calls with no result are marked "not returned"
- Also: `shell` summaries carry the whole command (the first three words of
  `git commit -m "…"` are `git commit -m`, which tells you nothing); step rows
  expand to the raw output (failures open by default with the first error line
  inline); `result.usage` adds cumulative `cached_tokens` / `plugin_tokens`
- 18 tests: pairing/rounding, duration-unknown honesty, interaction ordering
  and outcomes incl. disconnect attribution, flow merge/pending/404, and the
  panel's three honesty rules

## 0.1.23 — `--auto-approve` / `/auto-approve` actually stop the prompts

### The flag toggled the switch but not the mode the switch depends on

- **The bug**: `agent._mode` defaults to **manual**, and in manual mode the
  Guard's force-prompt station overrides `auto_approve` by design (manual's
  contract is per-call confirmation). `--auto-approve`/`-y` and the
  `/auto-approve` toggle only set `executor.auto_approve` — never the mode —
  so every ASK-level call (which, since the S1c permission ceiling, includes
  every plugin tool whose manifest declares no `permissions`) kept prompting.
  Serve made this the default experience: it starts in manual mode
- **The fix**: `--auto-approve`/`-y` now lands all three entry paths
  (interactive, single-shot, serve) in **auto mode** (`agent.set_mode`), and
  `/auto-approve` ON flips manual → auto too (with an explanatory line);
  OFF leaves the mode alone — in auto, ASK-level calls return to the normal
  asking flow. Dangerous-command / high-risk tools still always ask (their
  contract is unchanged and documented)
- **Trust screen aligned with its own docstring**: the code promised single-shot
  `-y` skips the trust prompt but never did. Now `-y` in an untrusted
  workspace asks nothing **and grants nothing** — project plugins are
  skipped fail-closed (user dir unaffected); run interactively once or use
  `/trust` to trust
- 3 regression tests through the real Guard stack (manual+toggle → auto,
  toggle off resumes prompting, toggle in auto mode is quiet)

## 0.1.22 — Protocol pinning becomes part of the plugin contract

### `find()` gets its consumer; the Skills line is drawn in writing

- **`manifest.protocol` is enforced**: a plugin can pin the contract it
  targets (`"protocol": "tool/v1"` alongside `type`). The declaration is now
  a refuse-load check in `validate_manifest` — an unknown protocol, or a
  protocol whose routed type differs from `manifest.type`, is rejected with
  both type names in the message. This wires `protocols.find()`, which
  existed since P-D with zero callers and a docstring promising exactly this
  consumer. No `protocol` key → the type-table default route, zero impact on
  existing plugins. `strategy.planning` / `orchestration` stay reserved with
  no protocol row (documented: they cannot be pinned yet)
- **`api` and `protocol` are visible**: `/plugins` and `plugin_help`
  projections now include the kernel's supported plugin API version
  (`manifest_api_version()`) and the plugin's pin — the model and the user
  can see the contract, not just the outcome
- **The Skills↔plugins boundary, in writing**: skills are instruction packs
  (prompt-level, one builtin context fragment, no registration surface);
  plugins are code (the four protocols). They don't merge — a skill teaches
  the model *when* to call a plugin's tool. Cross-linked from both docs;
  the speculative `plugin:` frontmatter bridge is explicitly not built
  (no consumer)
- 6 new tests (pin/match, unknown, mismatch, non-string, no-pin regression,
  direct validator)

## 0.1.21 — Plugin author experience: scaffold, reload, sandboxed self-test, a real guide

### The write-test-load loop stops requiring restarts and guesswork

- **`/plugin new <name>`**: writes a loadable minimal tool plugin into the
  project plugins dir — manifest with the S1c permission semantics as
  comments, an example tool, `apply(ctx)`, and a meaningful `self_test`
  (the admission prerequisite). The generated file is the documentation:
  pass admission as-is, edit the TODOs. Refuses to overwrite. (`auto-`
  prefix stays reserved for model-produced plugins.)
- **`/plugin reload <name>`**: explicit dev reload. Session/persistent
  plugins unload and reload fresh; **boot-scoped plugins refresh in place**
  (lifecycle `on_unload` → provenance purge → module drop → re-apply, scope
  preserved) — previously a boot plugin could only refresh by restarting.
  `OPENX_PLUGIN_AUTORELOAD=1` folds plugin-file signatures into the
  composition key so saving a file rebuilds the bundle on the next turn
  (off by default: it stats every plugin file per key check)
- **`/plugin test <name>`**: re-runs `self_test` in the admission sandbox
  (same subprocess as S1b) and shows PASS/FAIL plus the test's own output —
  the model-facing `test_plugin` tool uses the same path. Reloading in
  general hit a subtle trap that's now fixed centrally: the bytecode cache
  validates on **second-granularity mtime + size**, so an equal-length edit
  within the same second made a "reloaded" plugin run its old bytecode —
  `load_module` now drops the cache pyc before every import
- **A real plugin guide**: `docs/subsystems/plugins.md` (+ 中文) — discovery
  order, full manifest reference (including the new `api`/`dependencies`/
  permission-ceiling semantics), the whole `apply(ctx)` surface, security
  model with honest limits, lifecycle, testing/debugging, and the Skills
  boundary. The cookbook's "add a custom tool" no longer teaches editing
  core files first; the plugin path is the default and core edits are framed
  as contributions. (User-guide coverage lives in the same page to avoid
  drift; en + zh.)

## 0.1.20 — Plugins get packaging: directories, dependencies, versions, git install

### A plugin stops being a single .py file; the dead manifest fields grow teeth

- **Directory plugins (S2a)**: `<plugins>/<name>/plugin.py` is now discovered
  alongside single files (same trust gate, same loading pipeline; same-id
  single file wins). The plugin root is exposed as **`ctx.plugin_dir`** —
  data assets live next to `plugin.py` and resolve relatively. Single-file
  plugins see `plugin_dir = None`; nothing about them changed
- **`dependencies` finally mean something (S2b)**: the field was shape-checked
  and never read. Now each declaration must be an ACTIVE plugin at load time —
  a missing or failed dependency fails the plugin **loudly** (error names the
  missing one; the skip shows in `composition_resolved`). Cycles fail both
  sides naturally. Honest limitation: load order is discovery order (user
  dir → project dir, alphabetical), so put depended-on plugins in the user
  dir or pin them via overlay enable — no import-free topological sort at
  boot
- **`api` version + unknown-key warning (S2c)**: `__openx_meta__` may declare
  `api: 1`; a mismatch with the kernel's supported version is a **refuse-load**
  with the supported version in the message (previously a kernel upgrade
  silently broke plugins into PHASE_FAILED mystery). Unknown **top-level**
  manifest keys now warn instead of being silently ignored (a typo'd key used
  to no-op invisibly). Plugins without `api` load unchanged
- **`/plugin install <git-url>` (S2d)**: ASK confirm (serve/headless has no
  approver → fail-closed) → `git clone --depth 1` to a temp dir → locate the
  entry (`plugin.py` at repo root, one level down, or a top-level .py) →
  **admission sandbox gate** (S1b; `file://` works for air-gapped installs,
  the sandbox still runs) → copy into the user plugins dir (`.git` stripped,
  existing target refuses) → session load + tool rebuild. No marketplace, no
  dependency resolution — that's later
- New tests: directory plugins (+ trust-gate interplay), dependency
  satisfied/missing/cycle/session-reject, api gate + unknown-key warning,
  and a full `file://` git-install flow with real admission children

## 0.1.19 — Plugin trust gate, admission sandbox, and a permission ceiling

### The five holes from the plugin audit close; two designed-but-unbuilt items land

- **Boot trust gate (S1a, per openx-kernel-design.md §1.4)**: a hostile repo's
  `.openx/plugins/*.py` no longer executes just because you opened a session
  in it. `discover()` consults the existing `OpenXConfig.is_trusted()` —
  an untrusted project plugin directory yields **zero** specs (user dir and
  entry-points stay trusted by design), the skip is recorded as a
  `plugin_skipped` event, and the trust decision is part of the composition
  key so trusting the workspace reloads plugins automatically. Interactive
  CLI already asks via the trust screen; serve/headless fail closed, and
  `/trust` is the explicit opt-in there. `write_plugin`'s own output bypasses
  the discovery gate (`load_plugin(name, path=...)`) — that code was just
  approved via ASK and admitted through the sandbox; explicit
  `/plugin load` of an untrusted project file gets a hint instead
- **Admission sandbox (S1b, D9 loading-phase L2)**: the first execution of
  plugin code (import + `self_test`) moved out of the main process. New
  `kernel/sandbox/admission.py` runs `python -m openx.kernel.sandbox.admission`
  with the file's sha256 verified on both sides (TOCTOU closed), under
  macOS `sandbox-exec` (deny network, deny file-write outside /tmp; degrades
  to a plain subprocess with rlimits, honestly documented) plus
  `resource.setrlimit`. `subprocess.run` timeout kills the child — the old
  daemon-thread leak (a timed-out thread with full privileges) is gone.
  Every file plugin passes this gate before `load_module` at boot and at
  session load; builtins and pip entry-points are exempt (explicit install).
  `OPENX_PLUGIN_ADMISSION=0` is the documented debug escape hatch
- **Manifest permissions become a capability ceiling (S1c)**: the field was
  decorative — nothing consumed it. Now a plugin tool whose manifest declares
  **no** `permissions` gets its self-declared permission level capped to ASK
  and `auto_allowed` disabled (the wrapper notes the reason; `/plugins`
  shows a warning). Declaring permissions keeps the tool's own levels; Guard's
  high-risk force-ASK still applies on top. **Migration**: existing plugins
  that self-declared ALLOW without declaring permissions will start asking —
  add a `permissions: [...]` list to keep the old behavior
- **contribute/render timeouts (S1d)**: context `contribute()` (5s) and UI
  `render()` (1s) now run bounded in a shared thread pool — a hanging plugin
  can no longer stall system-prompt assembly or the 5Hz deck frame. Repeated
  timeouts trip the same circuit-breaker semantics as crashes (3 → the
  contribution is skipped for the session / the panel is unregistered)
- **Transactional apply + real module unload (S1e)**: a plugin whose
  `apply(ctx)` throws mid-registration no longer leaves half its tools
  registered under PHASE_FAILED — entries are purged by provenance, the
  contribution lists cleared, and the module object removed from
  `sys.modules` (unload used to be nominal: classes and state persisted
  forever)
- New tests: trust gate, admission subprocess (real child processes:
  pass/raise/hang/hash-mismatch/network-deny), timeouts + permission cap,
  transactional failure; two stale test contracts updated to the new
  guarantees. `OPENX_PLUGIN_ADMISSION=0` and pre-trusted workspace defaults
  are wired into the kernel test fixture so the regular suite stays fast

## 0.1.18 — The settings overlay gets a fixed frame

### One box size for every tab; content differences live in the scroll region

- **The settings modal no longer resizes itself per tab**: `.modal.wide` had
  only a `max-height`, so the frame was content-sized — the 通用 tab rendered
  a short box, the 模型 tab a tall one, and the frame jumped on every tab
  switch. It now pins both dimensions (880 × min(660px, 86vh)): head, tab
  strip and body stay put; only `.modal-body` scrolls (`min-height: 0` so
  the flex child actually scrolls inside the fixed column)
- **Tab strip redrawn as a segmented control**: the accent-underline tabs
  become raised pills (hover fill + bordered active) — the strip reads as a
  constant part of the frame skeleton rather than content chrome
- **One horizontal rhythm for all modal parts**: head / tool / reason /
  details / actions all align to the body's 20px padding (was a mix of
  16/18px), so confirm dialogs and the settings shell share the same inset
- CSS only; DOM, JS and tests untouched

## 0.1.17 — The web UI speaks slash: "/" opens the command menu, commands actually run

### Typing `/` in `openx serve` now does what it does in the terminal

- **The "/" menu**: typing `/` as the first character of the web input opens a
  filterable command menu — name, description, aliases — backed by a new
  `GET /api/commands` endpoint that serves the **same source** as the
  terminal's completion menu (`commands.menu_entries`: built-ins, dynamic
  `/<skill-name>` commands, plugin commands). Prefix matches rank first,
  then substring matches on name/description; ↑/↓ move, Enter/Tab select
  (inserts `/name ` into the input), Esc closes, click selects, and the
  menu only appears while the caret is inside the command word
- **Slash commands actually execute on serve**: leading-`/` messages route
  through the same registry the REPL uses (`handle_slash_command`) instead
  of being fed to the model as literal text. Command output is captured by
  a buffered console (a real `Console` with its Rich backend swapped for a
  StringIO — every mixin panel, `/help`'s table included, renders to plain
  text) and broadcast as one `user_message → text_delta → result` turn, so
  the web transcript shape is identical to a model answer. `/clear` clears
  the same shared history/todos; state commands act on the live agent
- **Interactive input degrades loudly, never hangs**: commands that read the
  terminal (`paste_aware_input`, `_interactive_select`) get clean
  "需要交互式输入，请在终端 REPL 使用" responses in web — the session swaps
  the input helper during dispatch and catches the guard; the server's stdin
  is never read and the event loop is never blocked. A dispatch crash still
  broadcasts a `result` (belt and suspenders around the worker), so a broken
  command can't wedge the session into a stuck-busy state
- 7 new tests (endpoint, dispatch/broadcast shape, unknown-command hint,
  both interactive guards, frontend wiring)

## 0.1.16 — Web search grows up: relevance extraction, real search APIs, query fan-out

### The scraping-grade ceiling lifts; the head-truncation waste goes away

- **`web_fetch` returns what you asked for, not the top of the page**: fetched
  pages are no longer head-truncated (modern pages spend their first 400 lines
  on navigation, headers and cookie banners while the answer sits mid-page).
  A zero-cost heuristic (`_extract_relevant`) scores text blocks by query-term
  hits (latin words + CJK runs, stopwords stripped, CJK function chars trimmed
  off the edges), selects the scoring blocks with one line of neighbor context
  and returns them in original order under a `[relevant passages extracted]`
  note. No prompt or zero hits → the old head truncation. The 15-minute cache
  now stores the **cleaned raw page** — extraction runs per call, so re-fetching
  the same URL with a different prompt doesn't get the previous answer's residue
- **Optional small-model distillation** (opt-in, `OPENX_WEB_EXTRACT=on` or
  `settings.json` `web_fetch_extract`): with it on, the heuristic pre-selects
  24K chars and hands them to the model group's **mini role** (falls back to
  the main binding) for a target-aware distillation — the claude-code WebFetch
  behavior this tool's own docstring used to decline for cost reasons. The
  call goes straight through `OpenAICompatProvider` with the role settings
  snapshotted at tool instantiation (a read-only `ToolHost` field — no agent
  loopback); any failure, timeout (60s) or `NO_RELEVANT_CONTENT` silently
  falls back to the heuristic. `web_fetch` never becomes unavailable because
  of it
- **Real search APIs land**: Tavily and Brave backends (keys via
  `OPENX_TAVILY_API_KEY` / `OPENX_BRAVE_API_KEY`) — API-grade ranking,
  content-quality snippets, no anti-bot fights. The `auto` chain admits
  key-holding backends first, then the scraper chain (DDG → Bing) as the
  keyless fallback; `OPENX_WEB_SEARCH=tavily|brave|ddg|bing` still pins one.
  Missing keys degrade, never crash. All searches now run in
  `asyncio.to_thread` — a search can no longer freeze the TUI or serialize
  the executor's parallel `gather` behind a blocking HTTP call
- **Query fan-out**: `web_search` accepts `queries` — up to 3 additional
  variants the model phrases itself. All variants run in parallel (per-query
  backend chains intact), merge round-robin by rank (query diversity without
  privileging the first phrasing), dedupe by normalized URL (host lowercased,
  fragments and trailing slashes dropped), then domain-diversify and cap.
  All backends failing vs. genuinely-no-results stays a strict distinction
- **grep learns `output_mode`**: `content` (default, unchanged), plus
  `files_with_matches` (unique paths) and `count` (matches per file) — both
  derived from the shared match list, so ripgrep and pure-Python backends
  stay output-identical. (`context_lines` already existed.)
- 15 new tests; zero new Python dependencies

## 0.1.15 — Math rendering: real typesetting on the web, dignified text in the terminal

### `$$…$$` stops being literal punctuation soup in both output surfaces

- **The web gets real math (KaTeX, vendored)**: `renderMarkdown` now extracts
  closed math spans — `$$…$$` and `\[…\]` as display blocks, `\(…\)` and
  `$…$` inline — and typesets them through **KaTeX 0.16.11**, vendored into
  `web/vendor/katex/` (js + css + the 20 woff2 fonts, ~630KB) so the local
  server stays self-contained and offline-capable; index.html pulls it with
  `defer`. The extraction runs *after* fenced blocks are pulled aside and
  *before* escaping, with inline code spans pulled out too — a `$…$` inside
  backticks is code, not a formula. Same streaming discipline as fences:
  only **closed** spans render, an unclosed `$$` stays literal until its
  closing pair arrives, then the block appears. Inline `$…$` carries a
  currency guard (closing `$` preceded by whitespace → not math), so
  `cost $100 and $200` is untouched. KaTeX output is safe by construction
  (`trust` stays `false` — the model text can never produce chosen HTML);
  if the script fails to load, the span falls back to escaped text
  (`math-fallback`), never a blank hole
- **The terminal gets a Unicode transcriber** (`ui/_math_text.py`, new): there
  is no TeX engine in the Rich ecosystem and a matplotlib-render-to-image
  dependency would be absurd, so terminal math is transcribed into the
  closest Unicode: Greek letters, operators and relations, `∑ ∫ √` with
  script limits (`∫₀^∞ e⁻ˣ dx`), `1⁄2` fractions (`(n+1)/2` when a side is
  compound), super/subscripts (`E=mc²`, `a₁`) with a **lossless fallback** —
  a character without a variant (`x^q`) keeps its original notation instead
  of half a glyph, accents (`v⃗`), blackboard (`ℝ`), operator names
  (`sin² x`), unknown commands keep their name minus the backslash. Same
  closed-span / fence / inline-code / currency rules as the web, one shared
  discipline. Wired into all three render sites: the streaming frame
  (`_markdown_safe`, so it survives fail-open), the streaming table-height
  measurement, and the non-streaming `print_assistant`
- **`/static` serves subpaths**: the route was flat-only (`{name}` rejected
  any `/`), which would 404 every vendored font. Now `{tail:.+}` with the
  same `resolve()` + prefix guard — traversal and symlink escape stay 404
- **`test_no_build_artifacts_in_static` still holds**: it inspects top-level
  files only; a third-party minified bundle under `vendor/` is a vendored
  dependency, not a build artifact of this repo — the distinction is the
  point
- Zero new Python dependencies; the wheel grows by the ~630KB vendor dir,
  all of it tracked so hatchling ships it exactly once

## 0.1.14 — The retirement eval gate actually runs

### E4 step ① closes: scaffold retirement is now evidence-backed end to end

- **`/scaffolds eval <name>` runs the eval_set** (`services/eval_runner`, new):
  until now the gate could only *judge* success rates handed to it
  (`retirement_gate.compare_success`) — nothing executed the tasks. The runner
  loads the scaffold's declared `eval_set` (JSONL, one task per line, resolved
  relative to the workspace) and runs every task **twice — scaffold present vs
  probed-away** — through headless child agents (`build_child_agent`,
  `role="main"`, so the eval runs on the exact model the scaffold serves). A
  per-task timeout marks the task failed; an agent crash is a failure too.
  Invoking the command is the authorization for the real model spend (same
  discipline as `/distill save`); the task count is printed up front
- **Deterministic judges first** (`openx-eval-run/v1`): a task is
  `{"task": …, "expect": {"contains" / "not_contains" / "regex"}}` —
  case-insensitive substring checks plus a literal `re.search`; `contains`
  must fully hit, `not_contains` fails on the first hit, any failed check
  names the failure in the report. A malformed line rejects the whole set
  (a regression gate that silently drops tasks is a gate with a hole).
  Model-graded judging is left for a later slice — offline first
- **`kernel.scaffold_probe`**: the without-side runs under an *in-memory*
  retirement — the probe entry goes into the same folded retired map
  `retire_scaffold` uses, so the composition skips the plugin through the
  identical `PHASE_RETIRED` path (not imported, no contributions), then the
  `finally` restores the previous set and reloads. It **never emits a decision
  event**: a probe is a measurement, not a verdict — the global ledger stays
  untouched, and the two `composition_resolved` entries the reloads write are
  the honest trace of what happened. The plugin's scaffold declaration rides
  along in the probe entry so `/plugins` keeps showing it via the usual
  ledger-backfill path
- **`--retire` closes the loop**: the eval prints a report (both sides'
  success rates, delta, verdict, per-task failures) and stops there by
  default; with `--retire`, a `retire` verdict retires the scaffold in the
  same step and the `scaffold_retired` event carries this eval's payload as
  its `evidence` — the first time retirement decisions land with real
  measured proof instead of the bare declaration. A `keep` verdict retires
  nothing. `--tolerance <n>` widens the allowed drop (default 0.0), `--json`
  prints the raw evidence payload. Guards: unknown plugin, non-scaffold,
  missing `eval_set`, or an already-retired scaffold (no contrast to run —
  restore first) all refuse before any model call
- **Design doc §3.2 / §8 updated**: the E4 slice's "runner 待" is now landed;
  the only open piece left in the ablation line is model-graded judging

## 0.1.13 — Prompt fragments unified behind the context protocol

### The loop stops importing prompt sources; everything enters by priority

- **Prompt sources unified (K7)**: the system prompt's hard-wired sources —
  OPENX.md instructions, the skills catalog and the memory-usage instructions —
  are now **`context/v1` registrations** from the new built-in plugin
  `builtin-context`, instead of direct imports inside `agent.py`. The loop no
  longer imports concrete prompt sources (`MEMORY_INSTRUCTIONS` and
  `build_skills_prompt` are gone from `agent.py`; the constant moved into the
  plugin). Memory *content* (`memory` / `coding_memory`) stays in the agent — it
  belongs to `memory_backends`, which is not yet registry-backed
- **Priority ordering**: `collect_context_fragments` now collects in **ascending
  `priority`** (ties keep registration order, so built-ins stay first). The
  built-in fragments use 10 (instructions) / 40 (memory hints) / 50 (skills); a
  user context plugin keeps the default 100 and therefore always lands *after*
  them. The character budget is consumed in the same order, so an exhausted
  budget starves the lowest-priority fragments first
- **Payload by arity**: a contribution may declare **one parameter** to receive
  a read-only `PromptHost` (`workspace` / `instructions` / `skills` / `budget`).
  Zero-argument contributions are untouched — the payload is passed **only when
  the callable accepts it**, the same rule lifecycle hooks already used. The
  arity check now lives in one place (`assembly.context.call_with_payload`) and
  is shared by both
- `format_instructions()` extracts the OPENX.md block so `build_system_prompt`
  and the plugin emit it byte-for-byte identically. The assembled prompt is
  content-identical to before; note the instruction block now follows the memory
  blocks (priority-driven) while the remaining fragments keep their relative order
- **`/clear` now really starts over**: `agent.clear_history()` clears the plan
  (`todos`, in place — the list is shared with `TodoWriteTool`/deck) and rebuilds
  the cached system prompt, so the stale `## Current Task List` block no longer
  survives into the fresh context. Serve's new-session/workspace-switch paths get
  the same behavior for free (they already call `clear_history`)
- **Code in an answer no longer lands in scrollback as fragments**: the commit
  watermark kept only the *last rendered line* volatile, assuming it is the line
  still growing. A fenced code block is rendered by Rich's `CodeBlock` →
  `Syntax(padding=1)`, which appends a blank padding line — so the growing code
  line was second-to-last, judged stable, and its half-typed state was frozen
  into scrollback on every frame (5 Hz tick + forced feed refresh). Transcripts
  showed `acc_0`, `acc_`, `ac`… instead of the code. The watermark now skips
  trailing rendered blank lines before choosing the volatile line, so each code
  line commits once, complete. Plain-text answers were unaffected (their last
  line really is the growing one), which is why it only ever bit code
- **The input line is now prompt_toolkit**: the waiting-for-input REPL prompt
  moved from the hand-rolled cbreak editor (~600 lines of termios reading,
  hand-drawn slash menu and manual CJK width/cursor arithmetic in
  `ui/_components/prompt.py`) to a `PromptSession` (new
  `ui/_components/editor.py`). Users get **persistent input history**
  (`~/.openx/history`, ↑/↓ recall), **Ctrl+R incremental reverse search**
  (one Enter submits the hit), full emacs line editing (Home/End, Ctrl+A/E/K/W,
  forward delete) and slash-command completion — the streaming layer
  (`InputCapture`, `Live`) is untouched. Key remap: the idle-state thinking
  expand/collapse moves from Ctrl+R (now history search) to **Alt+R**;
  Ctrl+D on an empty line still re-prompts (never exits), Ctrl+C still exits.
  Alt+Enter and kitty-protocol Shift+Enter still insert literal newlines (ptk's
  ANSI table is extended with `\x1b[13;2u` at import). The frame's bottom rule
  and status line now render inside ptk as the `bottom_toolbar` — a static
  print there would be clobbered by the CompletionsMenu overlay without
  restore (ptk only erases its own region; verified empirically). Non-TTY
  (piped) input keeps the readline fallback byte-for-byte, dialogs/wizard
  readers are untouched
- **`curl … | bash` installs again**: `pyproject.toml` carried a redundant
  `force-include` for `openx/app/serve/web`. `packages = ["openx"]` already
  selects the whole package tree (skipping only VCS-ignored files), so the
  tracked frontend assets were added to the wheel **twice**. Older hatchling
  only warned about the duplicate path and still produced a wheel — which is
  why the entry survived — but current hatchling fails the build outright
  (`A second file is being added to the wheel archive at the same path`), so
  `pip install git+…` died in metadata generation and took the whole installer
  with it (pipx, `uv` and venv paths alike). The entry is gone; the wheel still
  ships all 15 frontend assets, exactly once
- **Version numbers agree again**: `openx.__version__` (0.1.11), the
  distribution version in `pyproject.toml` (0.1.12) and this changelog's newest
  section (0.1.13) had drifted apart, so `openx --version` — and the install
  script's own verification line — reported a version no distribution ever had.
  All three now read 0.1.13
- **The installer no longer defaults to a stale tag**: `OPENX_REF` defaulted to
  `v0.1.2` — the newest tag that exists, ten versions behind — and that tag's
  own `pyproject.toml` carries the `force-include` bug above, so the documented
  install command could never have worked. The default is now `main`
  (install.sh and both READMEs); pin a release tag with `OPENX_REF=vX.Y.Z` once
  one is cut

## 0.1.12 — Kernel gates: resource gate & promotion gate

### Runtime limits owned by the kernel, and dynamic insertion through one gate

- **Resource gate (K4)**: turn/stop/budget limits moved out of the loop invariant
  into `kernel/audit/resource_gate.py`. The kernel holds the gate
  (`resource_gate()` / `set_resource_limits`); each loop pushes the round limit at
  the top of a turn, reads `.limit`, and records `resource_gate_tripped` via
  `.trip()`. New limits (tokens/time/cost) plug in with `register_check` — **swap
  the loop, not the gate**
- **Promotion gate (K6)**: `kernel/audit/admission.py` (`PromotionGate`) is the
  single admission path for dynamic insertion. Read-only (`observe`) contributions
  hot-plug after validation; change (`act`) contributions need an approver; **no
  approver = fail-closed**. `insert_contribution` reuses the existing `register_*`
  surface (same gate as boot plugins, provenance intact) and `remove_contribution`
  rolls back (fires `on_unload`)
- **MCP as the pilot**: each connected server's tools are registered at startup as
  a **session-scoped** contribution (`plugin_id = mcp:<server>`, one factory for
  all of its tools) and removed on shutdown; a composition reload replays them, so
  they never silently vanish mid-session. Every remote call still asks (ASK)
- **Safety ratchet wired**: a hook that tries to *loosen* a decision
  (`permissionDecision: allow`/`approve`, top-level or nested) is discarded and
  recorded once as `ratchet_tightened` in the global ledger (tighten-only)
- The interactive CLI attaches an approver at startup; `serve` wires it through the
  web permission bridge (`fail-closed` until a client attaches)

## 0.1.11 — Skills as SKILL.md packs

### Instruction packs that load only when they are used

- Skills are now **directories** — `<name>/SKILL.md` (personal `~/.openx/skills/`, project
  `<workspace>/.openx/skills/`) — following the open **Agent Skills** standard, with optional
  supporting files (scripts, templates, references). Skills written in the `SKILL.md` format
  load as-is from the Claude skill directories (read-only interop)
- **Progressive disclosure**: the system prompt receives only a *catalog* (name, description
  and pre-approved tools); a skill's **body is loaded on demand** — the user types
  `/<skill-name>`, or the model calls the new **`skill` tool**. Long reference material costs
  no context until it is actually needed
- Frontmatter gains `allowed-tools`, `license` and `argument-hint`. Activating a skill adds
  **session-scoped** allow rules for its `allowed-tools` — held in memory only and **never
  written to `settings.json`**, so installing a skill can never permanently widen
  permissions; `deny` rules still win and high-risk tools still always confirm
- A body may request **dynamic context injection** with `` !`cmd` ``; the command runs through
  the normal tool gate (Guard / permission / hooks / ledger) when the skill activates — never
  bare at prompt-assembly time — and its output replaces the placeholder
- `/skill` gains **`show`** (print a body *without* running injections); `/skill add` prompts
  for pre-approved tools; `/skill install` now accepts a skill directory, a `SKILL.md`, or a
  legacy flat `.md` (migrated to the directory layout, supporting files copied)
- Loading precedence is six-way (Claude interop < legacy flat < native directory, personal <
  project); a same-name conflict resolves to the higher source. Legacy flat `<name>.md` skills
  are still read (tagged `legacy`) and migrated when reinstalled
- The Web UI (Settings → Skills) shows level, pre-approved tools and supporting files, and
  accepts pre-approved tools on create

## 0.1.10 — Composition & promotion persistence

### Resolve the load bundle from a model profile × overlays, and make promotion real

- Added **composition inputs** (`kernel/assembly/composition.py`): the loader no
  longer loads "everything it can find" but the **computed bundle** — the result
  of `model_profile × user overlay × project overlay`. Same-key conflicts resolve
  **user over project**; `settings.json`'s `plugins.disabled` becomes the legacy
  form of a user-level `disable` (both read, writes only to the overlay)
- Overlays are **JSON** (`~/.openx/openx.json`, `<ws>/.openx/openx.json`) to keep
  OpenX dependency-free; a **model profile** is a named sheet under
  `~/.openx/profiles/<name>.json` (`{"retire": [...], "require": [...]}`),
  selected by `plugins.profile`. An empty overlay reproduces today's behaviour
  exactly
- **`auto-*` plugins are excluded from the boot bundle by default** — model-produced
  plugins only survive a restart once enabled. This is what makes *"session first,
  then persistent"* real
- **Promotion persistence (E7)**: `promote_plugin` now **writes the plugin back
  into the composition** (user overlay `enable`) and marks it `scope=persistent`,
  so it is in the boot bundle next time; `unload_plugin` rolls a persistent plugin
  back by removing it from the overlay
- **Profile-driven retirement** (auto-remount): `profile.retire` skips scaffolds
  the model no longer needs (a derived state — changing the profile recomputes the
  bundle), `require` restores them; neither overrides a retirement the user
  *decided* via the ledger
- Every recomposition appends a `composition_resolved` event now carrying the
  profile name, overlay operations and skip reasons; `/composition [json]` shows
  the bundle and why each plugin was skipped

## 0.1.9 — Experience distillation

### Turn sessions into durable memory, and account for recall

- Added `/distill`: mines recent sessions for **candidate experiences** —
  `workflow` (a shell command that succeeded repeatedly), `debug_pattern` (a tool
  that first errored then succeeded) and `project_fact` (a repeatedly edited
  file). Commands run only once are ignored; candidates are deduplicated and
  ordered by kind then frequency
- `/distill save` writes the candidates into coding memory with
  `source="distill"` (distinguishable from model- and user-written memories, so
  they can be reviewed or batch-removed); `/distill json` prints the structured
  report (`openx-distill-report/v1`)
- **Recall accounting**: when the agent assembles a system prompt, every coding
  memory it includes is now recorded as a `memory_recall` event in the session
  ledger; `/distill recall` aggregates them into a recall-frequency ranking — the
  data source for the "memory quality" question
- Offline and read-only over the session ledger; writing happens only on the
  explicit `/distill save`. Writes go to `~/.openx/coding-memory/`, never into a
  project `.openx`

## 0.1.8 — Assembly report

### Align the loaded composition with actual usage

- Added `/assembly`: an offline report that pairs the current composition
  (`/plugins`) against recent usage (the tool calls in the session ledger). It
  ranks active plugins by how often their tools were invoked, lists
  **assembled-but-never-used** plugins (active, non-builtin, zero calls — stop
  loading them, or batch-roll-back `auto-*`), and shows the top tools
- `/assembly suggestions` prints tuning suggestions as text — e.g. *roll back
  auto plugin 'x'* — for a human to act on; `/assembly json` prints the
  structured report (`openx-assembly-report/v1`)
- Plugins that contribute no tools (`context.memory` / `lifecycle` / `ui.panel`)
  are marked non-measurable rather than falsely reported as unused
- Same discipline as `/gaps`: offline, read-only, **evidence not action** — it
  never writes rules, plugins or config. Writing suggestions back into the
  composition (overlay) is a later slice

## 0.1.7 — Gap report

### Turn the session ledger into a human-readable gap report

- Added `/gaps`: an offline analyzer over recent sessions that clusters four
  kinds of recurring, actionable failure signal — `tool_failure` (a tool that
  keeps erroring), `permission_friction` (the same tool asked-and-approved
  repeatedly), `denied_calls` (the same tool blocked repeatedly) and `detour`
  (the same call repeated in one session). Incidental signals are filtered by
  per-kind thresholds and entries are ordered by severity
- `/gaps context` prints the report as a compact **context fragment** you can
  paste into `OPENX.md` (or contribute from a `context.memory` plugin) to feed
  the gaps back into the next session's system prompt; `/gaps json` prints the
  structured report (`openx-gap-report/v1`)
- The report is **evidence, not action**: it only reads the current workspace's
  session ledger (offline, read-only) and never writes rules, plugins or config.
  Tool-failure detection is a heuristic (a leading `Error:` line in the
  tool-result text)

## 0.1.6 — Scaffold retirement

### Scaffolds can now retire, and the decision is recorded

- Added scaffold **retirement**: `/scaffolds retire <name>` records a
  `scaffold_retired` decision on the global ledger (with the declaration and the
  eval evidence) and the next composition **skips** the scaffold — it is not
  imported, so it no longer contributes, but its code and registration remain.
  Removal is not deletion: `/scaffolds restore <name>` records
  `scaffold_restored` and puts it back
- `/scaffolds` lists every declared scaffold (compensates / exit_when / eval_set)
  with its retirement status. Only plugins that declare a `scaffold` block (E1)
  can be retired, and retirement is **user-confirmed** — it is never taken
  silently by the model
- The retired set is **derived from the global ledger** (single source of truth),
  so a retirement survives a restart — a new process folds the same set from the
  ledger. `/plugins` shows retired scaffolds as `retired`; their declaration stays
  visible (backfilled from the ledger decision)
- Added the retirement-gate **policy** (`services/retirement_gate.py`): a
  with-vs-without success comparison yields a `retire` / `keep` verdict and the
  evidence payload the decision carries. This release wires the decision, the
  retired-set bookkeeping and the gate policy; **running** the tasks in an
  `eval_set` (and the profile-linked auto-restore) is a separate slice

## 0.1.5 — Scaffold retirement declarations

### Every scaffold declares why it exists and when it should retire

- Added an optional `scaffold` block to the plugin manifest (`__openx_meta__`):
  `compensates` (which model shortcoming the module offsets) and `exit_when`
  (when it should leave), plus optional `eval_set` (the retirement eval task set)
  and `fallback` (how it comes back when the model regresses). `compensates` and
  `exit_when` are **mandatory** — per v4.1 standard three, a module that cannot
  answer both has no business existing as a scaffold: either it belongs in the
  kernel or it is an ordinary capability plugin
- The kernel validates the block's **shape** only: a missing required field
  rejects the plugin; an unknown `fallback` value or extra key is a warning
  (the same discipline as `type` / `mount` / `permissions`)
- Surfaced read-only through `/plugins`, `list_plugins` (a `⚑scaffold` marker on
  the directory row) and `plugin_help` (the full declaration). This is the input
  the retirement eval gate consumes — declaring a scaffold is not evidence by
  itself

## 0.1.4 — Trajectory cost fields & eval export

### Every turn records its cost

- Added a per-turn `turn_usage` ledger event carrying the turn's **token delta**
  (input / output / cached / plugin) and its wall-clock duration. It is written by the
  top-level session agent at turn end — including when the turn is interrupted or
  raises — so a turn that went wrong still leaves its cost in the trajectory
- Subagents don't emit it: they share the process-level kernel, so without that guard
  their usage would be attributed to the parent session's ledger
- This is the quantitative baseline the self-evolution tuning line needs (context
  budgeting, compaction payoff). Token cost only — **money cost is deferred** until a
  pricing source exists

### Export trajectories as an eval set

- Added `/export-eval [path]` — exports every session of the current workspace to a
  JSONL eval set (one session per line): each turn's user input, assistant output,
  tools called and cost fields, plus per-session totals. This is the input a
  retirement eval gate needs, drawn from the ledger that already exists
- Default output is `~/.openx/eval-export.jsonl`; sessions with no recorded turns are
  skipped

## 0.1.3 — Global decision ledger

### Cross-session decisions have one home

- Added a **global decision ledger** at `~/.openx/ledger.jsonl`. Promotions, rollbacks,
  scaffold retirement and ratchet tightening are *cross-session* facts — filing them
  under whichever session happened to be running misattributes them. They now land in
  one authoritative place, and the session ledger keeps a `decision_ref` pointing at
  the global entry instead of copying its content
- Added `/ledger` — the read surface for that ledger: the most recent decisions with
  their attribution (what, which session, when), plus an integrity check
- The global ledger reuses the session ledger's `seq` + hash chain, and the chain
  **continues across processes**: a restart resumes both `seq` and `digest` from the
  existing file, so a tampered middle entry is reported rather than silently
  re-anchored from empty
- Decisions wired today: `plugin_promoted` (promotion is now recorded globally) and
  `plugin_rolled_back` (unloading a previously promoted plugin). The `scaffold_*` and
  `ratchet_tightened` emitters arrive with the retirement-eval slice

## 0.1.2 — Recovery checkpoints, interrupt memory & auto plan mode

### Recovery: turn-level checkpoints

- Added turn-level checkpoints — after **every tool round** OpenX persists the
  in-flight turn, so a crash, power loss, Ctrl-C or `kill` no longer throws away
  the work already done. Previously a session was only saved at turn boundaries
- Added `--recover` (with `--continue` / `--resume`) to resume an interrupted turn,
  and `--recover-mode {auto,strict,drop}` to choose what happens when the
  checkpoint is unusable
- Completed tool calls are **never replayed**. A checkpoint is committed only once
  every tool result for the round is in the message log, so the log itself is the
  idempotency unit — no skip-list, no retry heuristics
- Calls that were still in flight when the process died are reported to the model
  as `[status: interrupted]` instead of being re-run, since their side effects are
  genuinely unknown
- Added the `on_checkpoint` / `on_resume` plugin lifecycle hooks — declared since
  the lifecycle protocol landed, now actually triggered
- Added the `checkpoint`, `checkpoint_discarded`, `turn_started` and `resume`
  ledger events, and implemented the `interrupt` / `resource_gate_tripped` events
  that were already reserved in the kernel design
- Interrupts are additive to the existing exit paths: Ctrl-C still raises
  `KeyboardInterrupt` and `SIGTERM` still terminates normally — OpenX only flushes
  the in-flight turn before the process unwinds. Esc and the web client interrupt
  reuse the existing cancellation path
- Fixed the ledger hash chain restarting whenever a session was resumed — `seq`
  continued but `digest` started over from empty, which broke the chain exactly
  when it was needed to prove the history was unmodified

### Interrupts keep their context

- Esc, Ctrl-C and the web client interrupt no longer erase the turn they cut short.
  The interrupted turn — **including the message you typed** — is truncated at the
  last legal point and folded into the conversation and the session file, so the next
  message still has something to refer to. Previously the whole turn was dropped, and
  a follow-up like "继续" had nothing to continue from
- Tool calls that were still in flight are recorded as `[status: interrupted]` — the
  same wording the `--recover` path uses — so the model knows the outcome is unknown
  and does not replay them
- A still-running tool now shows a spinner and a ticking elapsed time
  (`⎿ ✢ Running… · 12s`) instead of a frozen `Running…`, so a long command reads as
  "still working" rather than "stuck". The scrollback form stays static — a frozen
  frame there would read as a broken glyph

### Plan mode

- Added the `enter_plan_mode` tool: for a **complex** task — coordinated changes across
  several files, a new feature, a refactor, a migration, or an approach that needs your
  sign-off — the model now switches straight into plan mode as its first action instead
  of asking which mode you want. It announces the switch in one line, explores
  read-only, and submits the plan through `exit_plan_mode`, so the approval point is the
  plan itself. Small, obvious single-file changes never take this path
- Available in manual and auto mode; disabled in single-shot / headless runs, where
  nobody can approve a plan — the tool is not even offered to the model there
- Fixed the system prompt going stale mid-turn: mode switches, plugin load/unload and
  instruction reloads now reach the message sequence on the next round. Until now a
  turn that switched into plan mode lost the write tools but kept the old prompt, so
  the model never learned it was supposed to explore and submit a plan

### Web UI

- Added file uploads and image attachments to the web chat
- Added graph rendering and artifact/path panels
- Added the three-pane layout, with collapsible sidebars
- Added hook activity to the web surface
- Unified elapsed-time formatting with the CLI (`12ms` → `1.5s` → `1m 2s` → `1h 2m`) —
  the web previously had no sub-second or hour tier

### CLI

- Fixed thinking output not being shown for resumed sessions
- Added the current tool (`name(summary)`) to the fleet view so the deck shows
  what each agent is doing right now
- Tool calls are now grouped: a run of consecutive read-only exploration calls collapses
  into one summary line (`Read 2 files, ran 1 command`) instead of scrolling the whole
  transcript away, while writes, `task`, `todo` and `workflow` calls stay individually
  visible — anything that changes something must be readable line by line. A single call
  is never collapsed, and `Ctrl+T` expands a group until it is committed to scrollback
- Fixed the plan/queue deck crowding the line below it — the spinner now sits one blank
  line further down, and that gap is charged to the viewport budget

### Docs

- Repositioned the README and pyproject summary around the microkernel story: a minimal
  trusted core with the agent loop, providers, context and tools as replaceable plugins

### Search

- `web_search` now routes CJK queries to the Chinese-language region (affects
  ranking only) and detects rate-limit / anomaly challenge pages as backend
  failures, so they fall through the degradation chain instead of being reported
  as "no results"

### Install

- Added `install.sh` — install with
  `curl -fsSL https://raw.githubusercontent.com/asmoc-alpha/openx/main/install.sh | bash`;
  prefers pipx, then uv, then a venv at `~/.openx/venv`, and honours `OPENX_REF`
  (git ref) and `OPENX_EXTRAS` (e.g. `web`)

## 0.1.1 — Model groups & Anthropic-compatible protocol

### Configuration: model groups

- Added model groups as the single model/provider config — `modelGroups` (+ `activeGroup`) in `~/.openx/settings.json`, replacing the legacy single model, flat `api_key`/`api_base`, providers and profiles forms
- Added per-group, per-role models — `main`/`exec`/`mini`/`modal` bindings (`openx-main-model` & friends), each able to override kind / endpoint / credentials; roles that are absent fall back to the group's main
- Added `/model <group>` and `/model <group>:<role>` to switch groups or set a role's model; `/config` views and edits the active group
- Added `env:VAR` indirection for `apiKey`/`apiBase` inside groups — the only external credential channel
- Added the first-run setup wizard, which writes a `default` model group

### Providers & routing

- Added `anthropic-compat` — the anthropic kind now points at any Anthropic-format endpoint via `apiBase` (e.g. DeepSeek) and defaults to Anthropic's official API when blank; the legacy `anthropic` kind remains as an alias
- Added project-scoped group selection — a project's `.openx/settings.json` `activeGroup` picks which group that workspace starts on
- Added multi-modal routing — image-bearing turns use the group's `modal` model when declared, falling back to `main` otherwise

### CLI & Web

- Removed the `--model`/`-m`, `--api-key`, `--api-base`, `--max-rounds` and `--temperature` launch flags — models and tuning live in model groups or project settings; `--image`/`-i` is retained for one-shot image analysis
- Added the web UI — `openx serve` exposes a browser interface to the same agent

## 0.1.0 — First public release

OpenX is an agentic coding CLI in Python — chat with your codebase using any
OpenAI-compatible LLM. This release consolidates the full pre-release history.

### Core loop

- Added the agentic loop — autonomous tool calling, up to 30 rounds per query
- Added parallel tool execution — independent calls run concurrently; permission checks stay serial
- Added retry with exponential backoff for transient API failures (429 / 5xx / connection errors / mid-stream disconnects); Retry-After headers honored, tunable via max_retries / retry_base_delay
- Added auto-compaction at 80% of the history token budget, or manually via /compact

### Tools

- Added file tools — read_file, write_file, edit_file (find-and-replace semantics), glob, list_directory
- Added shell execution, grep code search with regex, and git status/diff/log/branch
- Added web tools — web_fetch, web_search
- Added image analysis — files, clipboard screenshots (/image, /clipboard, --image)
- Added persistent memory — /remember, /memory, /forget
- Added colored unified diffs in write/edit approval dialogs

### Modes & permissions

- Added three permission modes — manual (startup default: reads run free, every write confirms), auto, and plan (read-only exploration, then approve the plan); /mode [manual|auto|plan]
- Added the choose_mode flow — manual mode offers Auto / Plan / Stay in manual on the first task that needs changes
- Dangerous shell commands always prompt — never skipped by rules, whitelist, or -y
- Added a three-tier permission system (allow / ask / deny) with stored rules via /permissions
- Added workspace scoping — no writes outside project boundaries by default

### Subagents & orchestration

- Added subagents — task tool, builtin types (general-purpose, explore) plus custom .openx/agents/*.md; children cannot nest
- Added structured output — task and workflow agent() accept a JSON Schema and return the validated object via structured_output
- Added the live status deck — todos checklist plus one status row per parallel subagent (5 Hz); Ctrl-O cycles into sub-agent detail views
- Added workflows — deterministic multi-agent orchestration in Python scripts (.openx/workflows/), with agent / parallel / pipeline / phase / log hooks
- Added background tasks — shell run_in_background with task_output / task_stop; cleanup on exit

### Extensions

- Added hooks — Claude-Code-compatible shell hooks on PreToolUse / PostToolUse / UserPromptSubmit / Stop
- Added MCP — stdio servers via mcpServers in settings.json, zero extra dependencies (newline-delimited JSON-RPC)
- Added sessions — append-only JSONL under ~/.openx/sessions; resume with --continue / --resume

### Terminal & UI

- Added interrupt & queued input — Esc interrupts while the agent thinks or answers; Enter queues a message during streaming, Esc sends it
- Added slash command completion — type / to browse and filter, ↑↓ to navigate, Tab to complete
- Added terminal-resize handling — streaming re-anchors on window resize; CJK-aware cursor reposition
- Added the visual design — restrained chrome-grey palette with one accent colour, pixel-art mascot, cleaner panels and dialogs
- Added /release-notes (/release) — browse release notes by version; /config edits model, API key, and base URL

### Headless & CI

- Added headless JSON output — --output-format json (one result object) or stream-json (NDJSON events) with CI exit codes
- Added multi-provider support — any OpenAI-compatible API (OpenAI, Anthropic via proxy, DeepSeek, …)
