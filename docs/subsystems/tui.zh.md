# 全屏 TUI（Textual）

[English](tui.md) | 中文

默认界面是**全屏 TUI**（`openx/tui/`，基于 Textual）：屏幕是 widget 树，
折叠一个 thinking 块只是控件属性而非状态机，布局、焦点、滚动都交给框架。

`openx --inline` 则跑**行内 REPL**——TUI 之前的旧界面：输出累积进终端
scrollback，输入框就地重绘。这个模型代价小、但天花板低：一行进了
scrollback 就再也改不了，于是"折叠这段 thinking"、"窗口大小变了重排"、
"显示实时 subagent 面板"统统变成对一块程序并不拥有的区域做光标算术。它
作为逃生门保留（`--inline`），不再是平级界面。

> **状态：默认界面。** 流式、可折叠的 thinking/工具块、`Esc` 打断、多行
> 输入行（历史 + slash 命令菜单）、钉住的状态层（计划 / 队列 / Agents /
> 插件面板）、可键盘导航的 Agents 面板与子代理详情视图，以及权限审批 /
> 计划批准 / `ask_user` 模态弹窗都在 app 里跑。仍存的缺口见[限制](#限制)。

```bash
openx                          # 全屏界面（默认）
openx --inline                 # 行内 REPL（TUI 之前的旧界面）
openx --tui                    # 无操作兼容别名（等价默认）
python -m openx.tui            # 离线演示：不起模型、不联网
```

## 布局

```
┌ 转录 ─────────────────────────────── VerticalScroll ──┐
│  ❯ 讲讲流式渲染这一层是怎么做的    ← UserMessage 横幅   │
│  ▸ ● Thought for 3.4s            ← 默认折叠            │
│  ▾ ● read_file (services/…)      ← 点击展开            │
│      1 2200 行 / 水印                                  │
│  ▸ ● grep (pattern=…)                                  │
│  答案（Rich Markdown，数学公式预转换）                   │
├───────────────────────────────────────────────────────┤
│   Plan 接 deck 面板 1/3  (✻ Answering…)   ← #plan-deck│  计划 + 队列
│     ✓ 读完流式渲染层                                  │  + 本轮状态（括号里）
│     ✻ 接 deck 面板                                    │
│   Queue (1)                                           │
│     ▸ 顺便把文档也更新了                              │
├───────────────────────────────────────────────────────┤
│───────────────────────────────────────────────────────│  ← #prompt-row 顶线
│  ❯ Ask OpenX…  （输入 / 弹出斜杠命令菜单）            │     #prompt-glyph + PromptEditor
│───────────────────────────────────────────────────────│  ← #prompt-row 底线
│    auto  ·  1.2k in  ·  3.0k out                      │  ← #prompt-status
├───────────────────────────────────────────────────────┤
│   Agents (2) · ^O or click to switch    ← #agents-deck│  Agents + 插件面板
│  ❯ main · 接 deck 面板中                              │
│    ✢ explore streaming · 3 tools · 4s                 │
│        ⎿  read_file(services/streaming.py)            │
│    ✓ review docs · 5 tools · 9s                       │
│  (^_^) demo-pet · 第 12 帧                            │
└───────────────────────────────────────────────────────┘

**本轮状态就住在那行计划里。** Plan 面板在场时，状态写进头行的括号——
`Plan <本轮请求> 1/3 (✻ Answering… 3.4s · esc to interrupt)`，原本夹在 deck
与输入框之间的 `#spinner` 行整体让位（`display: none`，连它的 CSS `margin`
一起消失）。两句话说的是同一件事——这一回合在干什么、跑到哪儿了——分成两行
就等于留下两处可能不同步的地方，还白占一行视口。那一行也**没有丢**：没有计划
可承载时（只有队列、或根本没有 deck）`StatusLine` 照旧回来；行内那边合并态把
`_SPINNER_ROWS` 从静态 reserve 里减掉，省下的行还给正文。示意图里的括号为了宽度
缩成了 `(✻ Answering…)`；屏上恒为 `(✻ <标签> <耗时> · esc to interrupt)`，且
**只有**请求标题会被截短（见 `ui/_deck.py`）。

没有 Footer：`Ctrl+Q` / `Ctrl+R` / `Ctrl+T` 照常生效，但不在屏幕上常驻展示
（键位提示只出现在输入行占位符与弹窗的提示行里）。

`Ctrl+O` 把上面那块转录整个换成某个子代理的详情视图（`#detail`——屏幕的另
一个 `1fr` 子控件，两者因此不会抢高度）：

```
┌ 详情 ─────────────────────────────── VerticalScroll ──┐
│  explore streaming · ✻ running · 3 tools · 4s         │  ← #detail-head
│  ● read_file (services/streaming.py)                   │  ← #detail-body
│    ⎿ 1 2200 行 / 水印                                  │
│    正在核对 deck 预算与视口裁剪…                        │
└───────────────────────────────────────────────────────┘
```

状态行、输入行与两块 deck 都留在原位——看着**这个**子代理时，插一句跟进仍
然只差一次回车。

### 版面就是行内那一套

全屏界面不发明自己的字体排印——它只是**摆放**行内界面打印的东西。三样东西
是"构造上共用"的，两个界面因此不可能长歪：

| 共用来源 | 它拥有什么 | 消费方 |
|---|---|---|
| `ui/_deck.py` | 每一行 Plan / Queue / Agents / 插件面板 | 行内的 `Live` 帧、`tui/deck.py::DeckView` |
| `ui/_helpers.status_text` | 输入框的状态行（`auto · 1.2k in · 3.0k out`） | 行内 `PromptMixin._status_text`、`tui/prompt.py::PromptStatus` |
| `ui/_style.py` | 字形、颜色、`spin_glyph()`（同一个绝对时钟） | 所有界面，包括 `openx serve` |

**不**共用的是手段——两个界面的工具不同：

- **节距**：行内打印空行（scrollback 里"打印"是唯一的排版手段）；这里用
  block 类的 CSS `margin`，所以无论之前打印了什么，间隔恰是一行；空
  `print()` 也不会变成控件（`tui/app.py::_is_blank` 丢弃独立空行、保留复合
  renderable）。
- **横幅**：行内构造一张宽度取自 `Console._terminal_width` 的 Rich `Table`；
  这里是宽度归布局的 `UserMessage` 控件（那个宽度是真终端的列数，与 app 宽度
  无关——色块会按错宽铺开再被裁）。颜色仍来自 `_style.py`，只是承载物不同。
- **块皮肤**：`Collapsible` 自带 `hkey` 上边框、`$surface` 底色与 padding；
  行内的块是裸文本，所以三者在 `app.py` 里全部剥掉——否则每块都画一道
  `▔▔▔` 横线加一条深灰底带。
- **chrome 的 padding**：所有 chrome 一律 `padding: 0`，缩进来自共用的行格式
  （deck 头行 1 空格、条目 2 空格、`⎿` 结果槽），转录 / deck / 状态行 / 输入框
  因此都从列 0 起。

## 三条缝

全屏界面不重写 agent；它只是改道了三处行内实现本就抽出来的接缝。

| 缝 | 行内（`--inline`） | 默认（TUI） |
|---|---|---|
| 输出 | `Console._console` 是写 stdout 的 Rich `Console` | `Console._console` 是 `TuiSink`：`print()` 投递 renderable，由 app 挂成 widget |
| 输入 | `print_user_prompt` 画输入框、跑 prompt_toolkit 编辑器 | `print_user_prompt` 转交 `app.ask()`——等 `PromptEditor` 控件的下一次提交 |
| 会话 | `asyncio.run(run_interactive(...))` | `run_tui` 让 app 与**同一个** REPL 协程在**一个事件循环**里并发跑 |
| 弹窗 | tty 上的 raw 模式菜单（`ui/_components/dialogs.py`） | 浮在转录上的 `ModalScreen`（`openx/tui/modals.py`） |

**输出。** `TuiSink`（`openx/tui/sink.py`）让整个渲染层零改动：约 90 处
`console.print_*` 调用点照旧交出 Rich renderable，每一条变成一个 `Static`。
`print()` 只入队——有界队列（4000 条，溢出丢最旧并计数，绝不阻塞调用方）——
由 app 线程按 30Hz 定时器排空。因此**改 widget 的永远只有单一消费者**，与
行内实现给 `Live` 区域定的纪律相同，只是把线程换成了 app 线程。量测面
（`render_lines` / `capture` / `width` / `height`）由一个 file 指向 `StringIO`
的内部 Rich console 承担：漏网的直接写调用落进缓冲区，不会打到屏幕上。

**输入。** `Console.attach_tui(app)` 记下 `_tui`，`print_user_prompt` 于是改为
`await app.ask()`，不再画框。`ask()` 解析为下一次提交的文本（可能是多行）；
界面关闭时返回 `None`——与行内路径 EOF 语义完全一致，所以 `interactive.py`
不需要任何特判，`/quit` 仍照常干净退出。背后的控件是
[`PromptEditor`](#输入行)，不是 Textual 的 `Input`。

**会话。** `run_tui` 把 app 与 `run_interactive` 作为两个 task 放进同一个 loop，
任一结束就收掉另一个：Ctrl+Q 用 `None` 唤醒正在等的 `ask()`（REPL 正常退出），
`/quit` 或 EOF 则关闭 app。

`Console.detach_tui()` 还原原 Rich console 与行内输入路径。这就是迁移期的
逃生门——行内实现一直保持接线可用，直到阶段 6 删除它。

## 块

`openx/tui/blocks.py` 对应行内实现最费光标算术的两件事：

| 块 | 默认 | 切换方式 | 内容 |
|---|---|---|---|
| `ThinkingBlock` | 折叠 | 点标题栏，或聚焦标题栏后按 Enter | 纯 dim `Text`，**绝不**走 Markdown（围栏与反引号会被重排乱） |
| `ToolBlock` | **带变更预览时展开**（`edit_file` / `write_file`），其余折叠 | 同上 | 结果正文，文本操作**按 diff 着色**：`+` 绿、`-` 红、`@@`/`---`/`+++` dim。有变更预览时（执行前探测）正文换成 `⎿ +A −D` + 语法高亮 diff，不再回显原始输出——判定来自 `ui/_diff.py`，与行内转录、`openx serve` 的 `diff` 载荷同一份，所以不会出现"一个界面染了色、另一个留白"。标题带状态点（`○` 运行中、`●` 完成、`✕` 出错）与 `名字 (摘要)` |
| `ToolGroupBlock` | 折叠 | 同上（Ctrl+T 全量切换也包含它） | 连续**已完成且无错**的可聚合调用（只读探查 + shell，白名单 `ui/_helpers.GROUP_PHRASES`）折成的一行摘要，如 `● Ran 4 commands` / `● Read 2 files, searched 1 pattern`。展开是逐条明细：`● 名字 (参数摘要)` 头行 + `⎿` 结果预览（每条 3 行，超出 `… +N lines`）。措辞与行内聚合同源（`group_summary`），两个界面念同一句话 |

**内容变更默认展开。** diff 就是用户来看的东西——折在一行标题后面，等于"看
变更"要先交一次按键的税。默认态只在 `ToolBlock.__init__` 里决议一次
（`diff is None` → 折叠），调用方不再各自判断；显式传 `collapsed=` 时以调用方
为准。正文上限 `MAX_BODY_LINES` = `ui/_diff.DIFF_DEFAULT_LINES`（40）——与行内
转录是**同一个数**：一个变更默认能看多少行，不能因为换了个界面就变。Ctrl+T
仍然表示"全展开"（行内走 `streaming.py::_EXPAND_HARD_CAP` = 200 行；widget 树
自己折自己）。两条纪律随行：**运行中**正文只出 `running…`、绝不摆预览 diff
（那个变更还没发生——与"失败后绝不展示未发生的 diff"是同一条纪律的两面）；
失败的文本操作**保持展开**（折起来会把失败原因藏掉）。因为结果落地时正文会
一次长到 41 行，`StreamView` 在 `set_result` 之后调 `app.follow_tail()`——只在
用户本来就贴底时跟随。

`feed()` 追加 token，`freeze(elapsed)` 把标题改成 `● Thought for Ns`。与行内
实现不同，冻结后的块**仍然可折叠**——widget 还在，重渲即可。

`UserMessage` 是第四块：用户回合的通栏石板块（`#2B2F36` 底、暖白字、bold cyan
`❯`）。它存在的原因很具体：`Console.print_sent_message` 的行内路径构造一张
宽度取自 `Console._terminal_width` 的 Rich `Table`——那是真终端的列数，在全屏
app 下与界面宽度毫无关系。所以横幅的宽度归布局，颜色仍来自 `ui/_style.py`
（它的 `DEFAULT_CSS` 插值 `USER_BANNER_BG`，颜色因此只有一处来源）。正文一律
字面 `append`，绝不走 `from_markup`：用户输入可能含 `[x]`，markup 会把它当样式
标签。

代码块按 `config.syntax_theme` 高亮（`app.syntax_theme`，传给
`markdown_answer` 与权限弹窗的 diff 预览）——与行内转录、`openx serve` 同一个
主题，代码块不会因为换了个界面就换一套配色。

## 流式

行内实现把一个回合渲染进一块 Rich `Live` 区域，代价是视口预算、逐行固化水印
与光标算术。全屏管线吃**同一份事件流**，但不付这些账：`TuiStream`
（`openx/tui/stream.py`）与 `StreamingService` 同面（`start` / `feed` /
`done` / `cancel` / `pause` / `set_cancel_target` / `esc_interrupted`），
所以 `interactive.py` 只在一处选后端，下面的接线一行不用改。

`feed()` 只做分类与入队；`StreamView`（`openx/tui/view.py`）把事件落成
widget，而且**只由 app 的 30Hz 排空驱动**——与输出 sink 同一条单一消费者纪律。

| `agent.stream_run` 的 chunk | 落成的 widget |
|---|---|
| `str` | 追加进当前答案 entry（Rich `Markdown`，数学公式预转换），最多 10 次/秒重渲 |
| `StreamReasoning(text)` | 首个 token 时 mount 一个 `ThinkingBlock`；首个非推理 chunk 把它冻结成 `● Thought for Ns` |
| `ToolStartEvent(name, arguments, call_id)` | 一个 `ToolBlock`，标题 = 状态点 + 名字 + 参数摘要 |
| `ToolResultEvent(name, output, is_error, call_id)` | 对应块翻成完成/出错并显示输出；可聚合调用随后折入 `ToolGroupBlock` |

工具块会**结束当前答案段**：工具调用之后的文本另起一条 entry，等价于行内的
text/tool 交替——否则新文本会被拼进旧 Markdown、把工具块埋在中间。

**工具聚合**（`StreamView._maybe_fold`，行内 `_grouped_segments` 的事件驱动
对位）：连续已完成且无错的可聚合调用折成一个 `ToolGroupBlock` 摘要块——一次
探查刷十几屏命令块是转录里最大的噪声源。入组条件与行内一致：正文段、写操作、
错误、孤立结果都隔断 run（推理**不**隔断——行内 reasoning 走独立缓冲，不进
`_segments`）；单条不聚合（`GROUP_MIN`）；并行调用还有一个在跑就不折。组挂
在 run 首成员的位置（不是尾插），成员块折起后移除；后续调用完成即折入既有
组，计数随涨。与行内"固化后 Ctrl+T 失效"不同，widget 树随时可重渲——组
**永远**可以点开回看明细。

工具结果在 provider 给了 `call_id` 时按 id 精确配对，否则退回"同名首个 running"
（行内规则）。并行调用同一个工具时因此各自落到对的那一块，这一点行内实现做不到。

**文本操作在两个界面上都默认展开**（全屏见上文 `ToolBlock` 默认态；行内见
`StreamingService._text_op_body`）：行内转录不用按任何键就能看到
`ui/_diff.DIFF_DEFAULT_LINES`（40）行 diff，Ctrl+T 再推到 `_EXPAND_HARD_CAP`
（200）——所以在 diff 这条路上热键的含义是"再看更多"，不是"折叠/展开"往返。
40 同时也是全屏正文上限，而不是"全展开"的理由：行内 scrollback 是 append-only，
展开着落盘的行折不回来，默认铺 200 行等于一次大重构就永久刷屏。
`… +N more lines (ctrl+t to expand)` 尾行沿用既有生命周期纪律——热键字样只在块
还处于易变期时出现，固化进 scrollback 的行改不动。

打断：`Esc` 是 app 的 key binding（带 priority，输入框里打字时也有效）。它调用
`TuiStream.interrupt`，与行内 `_interrupt` 逐点同义——单回合闩、**只**取消登记
的流消费子任务、真正的取消经 `loop.call_soon_threadsafe`、`esc_interrupted`
供 `interactive.py` 决定吞掉取消（回提示符）还是上抛。收尾时回调解绑，回合
结束后误按绝不会波及下一回合。

流式期回车**排队**而不是立刻发送：行进 `console._input_queue`——行内 REPL 本
就在每轮之间弹的那个通道——转录同时回显 `↳ queued: …`，让用户看见排了什么。

## 长会话：活窗口与冻结块

以前聊得越久越卡。根因不在我们的绘制代码，在 Textual：每次滚动都会置
`Compositor._full_map_invalidated`，紧接着的 `_set_dirty → self.size →
find_widget` 会把**整棵控件树**重排一遍（`_arrange_root`，逐 widget 递归、
纯 Python，约 10 µs/个）。一个回合约 18 个 widget——单是一个 `Collapsible`
就占四个（容器、标题、`Contents`、正文 `Static`）——所以每步滚动的成本随转录
线性增长。用 `run_test(120×40)` 给 `_arrange_root` 计时（每步滚动恰好两次
调用）实测：

| 回合 | 树里的 widget | 每步滚动排版 |
|---|---|---|
| 5   | 113  | 0.8 ms |
| 20  | 383  | 2.5 ms |
| 60  | 1103 | 6.4 ms |
| 120 | 2183 | 22.0 ms |

修法是给**控件数**封顶，不是给内容封顶：活窗口之外的**已结束回合冻结成静态
Rich 行**（`openx/tui/frozen.py`）。一个 `FrozenChunk` 承载至多
`FREEZE_CHUNK` = 32 个原控件（≈2 回合），所以活控件一旦越过
`FREEZE_SOFT_LIMIT` = 220 就回落到 `FREEZE_TARGET` = 150；新回合在结束前始终
是活的（水位线 `_freeze_upto` 只在没有回合在跑时前移）。同一基准改后：120 回合
→ 473 个 widget / 每步 1.5–2.5 ms，400 回合 → 383 个 widget / 每步 1.9 ms
——**封顶而不是继续涨**。

冻结块**不允许**长得跟冻结前不一样。`FrozenEntry` 带走活块原本的那份材料：
`RichEntry` 保留源 renderable（Markdown 不重新解析），块保留标题 `Text`、正文行
（`_body_rows()`，与画活块正文的是同一个函数，所以三态配色与 diff 配色逐格
相同）以及折叠态。缩进一律走 `rich.padding.Padding`，**绝不用** `Text.pad_left`：
活块的缩进来自容器 padding，折行的续行同样带缩进，而 `pad_left` 只缩进首行——
这差一列的错位正是端到端整屏 diff 抓到的第一处不一致。用户横幅由 `_Banner`
重画成真正的通栏色块（Rich `Text` 的背景只覆盖文字占的单元格），左边留 1 列
内距、窄屏照旧折行，折出来的每一行也铺满。`tests/tui/test_frozen.py` 用
**整屏逐行 diff**（冻结前 vs 冻结后，零差异）把这一点钉住。

什么情况下会冻结：只动水位线左边的内容、只在视图跟随尾部时、绝不碰还在长的
块。取舍（用户拍板）：冻结块靠**鼠标点**展开/收起（chunk 用渲染时量出的
`rowmap` 把行号映射到条目，宽度变化即重建），不再进 `Tab` 焦点链；`Ctrl+R` /
`Ctrl+T` 仍然覆盖到它们（`expand_all` / `toggle_thinking`），且 `Ctrl+T` 的
"任一折叠 → 全展开"判据把冻结条目算进来——否则在活块里找不到可展开的，按下去
就像坏了。`/clear` 连冻结块一起清。

跟随尾部是框架的活，不是我们的：`FollowTail`（`openx/tui/deck.py`，转录与子代理
详情共用）调 `Widget.anchor()`，新内容在**布局那一拍**落到底部（那时几何量最
新）；任何 `scroll_to`（滚轮、按键、程序化）都会解除锚定，用户滚回底部时
`_check_anchor` 自己恢复。旧实现在调用时量 `max_scroll_y - scroll_y`，而
`mount` 是延后的——于是量出"满屏距离"，判定"用户在回看历史"，**然后再也不跟
了**（实测 `scroll_y` 卡在 33，而 `max_scroll_y` 涨到 475）。
`app._pin_tail()` 仍会立刻滚一次（一批内容不必等一个布局周期），刷新后再确认
一次。

**锚定必须以"内容是否溢出一屏"为条件。** 锚定的位置是"内容底 − 视口高"，内容
**不满一屏**时它是**负数**；而合成器是用 `set_reactive` 写进去的（绕过
`validate_scroll_y` 的钳位），于是 `scroll_y = -6` 这种值会留下来。Textual 把它
读成"内容已经往上滚了六行"，实际效果是把整段内容**往下压**到输入行上方：24 行
终端上启动 logo/面板落在第 6–18 行，上面空六行，用户第一眼就觉得"界面反了"。
`FollowTail._sync_anchor` 在每次虚拟尺寸更新后校正：不满一屏就解除锚定（位置
归零、跟随状态复位——不复位的话 `/clear` 之后它卡在 False，下一条内容就永远不
跟）；溢出后再按"用户有没有接管"重新锚定。
`tests/tui/test_streaming.py::TestTopAlignedUntilOverflow` 两侧都钉着，其中一条
走真实的 `Console.show_startup` 路径，断言面板从第 0 行开始。

## 输入行

输入行是 `PromptEditor`（`openx/tui/prompt.py`），`TextArea` 的子类，不是
Textual 的 `Input`。理由只有一条，但很硬：`Input` 的文档模型里没有 `\n`，多行
粘贴会被压成一行、光标永远进不了第二行。`TextArea` 有真正的文档模型——软折行、
选区、撤销、括号粘贴全部现成——代价是每条键位语义都得在这里自己定。

| 按键 | 含义 |
|---|---|
| `Enter` | 提交（流式期：排队）；slash 菜单开着时先应用候选再提交 |
| `Ctrl+J` | 插入字面换行 |
| `Alt+Enter` / `Shift+Enter` | 同上（`ESC CR` 是可区分的字节对；`Shift+Enter` 需要能报出它的终端，如 kitty 键盘协议） |
| `↑` / `↓` | 菜单开着：移动候选光标；否则**只在首/末行**翻历史，其余位置是光标移动 |
| `Tab` | 菜单开着：应用候选 + 尾随空格；否则走框架的焦点链 |
| `Esc` | 菜单开着：只收菜单；否则冒泡上去打断回合 |

行内编辑器是 `multiline=False` + `("escape", "enter")` 绑成插入 `\n`，所以
"回车提交、`Alt+Enter` 换行"在两侧是同一个契约；TUI 多的只是 `Ctrl+J`
（不需要终端支持修饰键）。

**框就是行内那四行。** 顶线 / `❯ 输入` / 底线 / `auto · 1.2k in · 3.0k out`
——与行内界面同一副框，只是拆成三个控件，因为 `TextArea` 没有提示符位：

- `#prompt-row`（一个 `Horizontal`）用自身的上/下 `border` 画两条线（**左右无
  边框**——它不是盒子），`#prompt-glyph`（两列 gutter：`❯` 加一个空格）并排在
  编辑器左侧；
- `#prompt-status` 是第四行，由 `ui/_helpers.status_text` 渲染——与行内
  `PromptMixin._status_text` 是**同一个函数**，喂进去的也是同一对计数
  （`Console._input_tokens_view` / `_output_tokens_view`）与当前 `Console.mode`。
  `print_user_prompt` 在把控制权交给 `app.ask()` 之前回填这对计数，否则全屏
  这边永远显示 `0 in 0 out`。

`_sync_height` 设 `styles.height = 行数 + <自身框线行数>`，行数取
`wrapped_document.height`——**软折行之后**的行数，长单行与多行粘贴一视同仁。
框线行数按控件自己的样式现问，不写死：主输入行把两条线画在父容器上（此处 0
行），弹窗的 `#modal-input` 画在自己身上（此处 2 行）——写死常量会让其中之一
塌掉。上限 `MAX_ROWS = 8`，超出后内部滚动；没有这个上限，一次粘贴就能把转录
顶出屏幕。高度在这里自己算，不赌框架的 auto-height 语义——对一个还带边框的
控件，那是不值得下的注。

**历史就是行内 REPL 那个文件。** `tui/history.py` 按 prompt_toolkit
`FileHistory` 的格式读写 `~/.openx/history`——每条前面一行 `# <时间戳>` 头，
随后每条逻辑行带 `+` 前缀——于是在 `--inline` 里敲过的命令回到全屏界面按 `↑`
照样能翻到，反之亦然。写只追加（两个界面同时开着也不会互相截断），空行与相邻
重复按行内 `OpenXHistory.store_string` 的规则过滤，任何 IO 失败静默降级：历史
是锦上添花，绝不是输入行坏掉的理由。游标保留草稿——打了一半按 `↑` 翻历史，
再按 `↓` 越过最新一条就把你打的字还回来。

**斜杠菜单保持两条键路的分工。** `↑`/`↓`/`Tab`/`Esc` 的绑定用 `check_action`
门控（菜单关时整体失效），而不是在 `_on_key` 里 `stop()`：Textual 的键路是两条
——① MRO 分发的 `_on_key`（`TextArea` 在这里插字符、移动光标），② 冒泡到 app
后的绑定求值。`prevent_default()` 只断 ①，`stop()` 把 ② 也断掉，按键于是永远
到不了绑定 action。所以覆盖默认行为时用 `prevent_default()`，**完整处理完**一个
键时才 `stop()`。这道门也正是 `Esc` 能有两种含义的原因：有菜单就收菜单，没有就
打断回合。

`Ctrl+R` / `Ctrl+T` 是界面级动作，而 `TextArea` 自带一整套编辑绑定（`ctrl+z`、
`ctrl+k`…），所以这两个是 **priority** 绑定——将来 `TextArea` 若给 `ctrl+r`
也绑一件事，也偷不走"折叠全部 thinking"。

`TextScreen`（自由文本弹窗）挂的就是**同一个控件**：同一套键位、同一副长相、
同样会随内容长高。`/skill add` 的多行 instructions 因此在一个弹窗里写完，而不是
一行一个弹窗。它不接历史——一次性弹窗里翻转录的命令只会让人莫名其妙——并保留
保守契约：空输入视为未作答，`Esc` 返回 `None`。

**弹窗里的输入不是用户回合。** 挂同一个控件有一处尖角：弹窗发出的
`PromptEditor.Submitted` 与主输入行 post 的那条**一模一样**，而 Textual 会把它
从控件经屏幕**冒泡到 App**——App 的 `on_prompt_editor_submitted` 顺手就塞进了
`_input_q`。不设防的话，`/config` 里敲的每个答案（模型 id、API base）、
`ask_user` 的 "Other" 文本，都会在弹窗关闭后变成**下一条提问**：配置是对的，
但模型又被问了一遍。两道闸都要：`TextScreen` 先 `event.stop()`（答案属于那块
屏，不允许冒泡），App 侧处理器再拿 `event.editor`（即消息的 `control`）与主
`#prompt` 控件比对——将来任何复用该控件的弹窗都自动免疫。回归钉在
`tests/tui/test_dialogs.py::TestModalSubmitIsNotAUserTurn`。

**输入法（中文/日文/韩文）是终端协议的事，不是控件的事。** 控件侧本来就通：
`TextArea` 插入的是 `event.character`，`XTermParser` 对 `你好` 与对 `ab` 的
处理完全一样——键入、退格、按**字符**移动光标、按**格**（宽字符两列）软折行、
括号粘贴、kitty `CSI-u` 带文本参数的上屏，逐条钉在 `tests/tui/test_input.py`。
真正坏的是**我们向终端要了什么**：Textual 推 `\x1b[>25u`，即
`DISAMBIGUATE | REPORT_ALL_KEYS | REPORT_ASSOCIATED_TEXT`，其中 flag 8 把每个
可打印键都改走 `CSI-u`。只实现了 flag 8、没实现 flag 16（关联文本）的终端于是
没有承载上屏文本的位置，提交上来只剩原始键码——屏上什么也不出现。`tui/driver.py`
在写屏路径上把它裁到 flag 1（消歧义）：带修饰键的键仍然可区分（`Shift+Enter`
要的只有这一条），裸文本回到 UTF-8，也就是输入法用的那条通道。开关是
`OPENX_TUI_KEYS`：`disambiguate`（默认）/ `all`（上游原样）/ `off`（不推任何
flag，`Shift+Enter` 随之退到 `Ctrl+J` / `Alt+Enter`）。候选窗位置是另一套机制且
已经就位：`TextArea` 会写 `app.cursor_position`，Textual 据此移动真实的终端光标。
Windows 的 win32 驱动不发这套序列，它自己的输入法缺陷在上游（`EventMonitor.run`
里的 `VK=0` 过滤器），所以 `driver_class()` 在那边返回 `None`，交回框架自选。

## 状态层（deck）

行内把四块状态面板塞进 `Live` 区域一帧一构——**计划**（agent 的 todos）、
**队列**（流式期敲下的跟进消息）、**Agents**（子代理舰队）与**插件 `ui.panel`
槽位**——全屏这边把它们做成常驻 widget：`#plan-deck` 在状态行之上（计划在场时
状态行让位，于是它直接落在输入框上方那一格）、`#agents-deck` 在输入行之下。
**数据一点没搬家**：`TuiStream.start()` 把
`_make_display` 给行内的同三个 provider 交给 `app.attach_decks`，由 app 的 5Hz
定时器渲染（与行内 `Live` 同节拍）。

**行格式只有一份。** `openx/ui/_deck.py` 负责拼行——计划的三种状态（进行中用
`activeForm`）、全部完成时折叠成单行汇总、队列的 FIFO 全列、Agents 的主条目
（标签是主代理**当前在做的任务**）+ 每个**运行中**子代理下面的活动行
（`⎿ 工具(摘要)`）、插件面板跳过 `svg:` 行并把坏 markup 隔离在单个面板内。两个
界面的差别只剩**预算**（能花几行）与**摆放**（框上还是框下）：
`StreamingService._deck_renderable` 那几个方法现在是同一批函数的薄包装，于是
"两个界面看到的 deck 一样"是代码的性质，而不是一条要靠人守的维护承诺。转帧字形
也同理下沉到了 `ui/_style.py`。

**Agents 是选择器，不是列表。** 主条目显示主代理此刻在做什么——计划里
`in_progress` 那一项的 `activeForm`（`ui/_deck.current_task_label`，与 Plan 面板
进行中那一行**同一个判定**，于是两块面板不可能各说一件事）；没有进行中项时退回
`main answer`。其余每行是一个子代理的任务名。**没有编号**：行前缀只有 `❯ ` 或
`  `（都恒 2 格），标记因此不会被读成序号，也没人会被引去数数。`marked` 是**位置**
（`0` = 主条目、`i` = 第 i 个子代理）而不是 `view["id"]`——id 是 `FleetMonitor` 的
登记序号、`reset()` 不清零，而 app 的焦点、行内 `_focus`、`_sync_detail` 的
`snap[focus - 1]` 全是位置语义。这些行还能**点**：`fleet_panel` 连行带
`{行号: 目标}` 一起产出（"第几行属于谁"这份算术只有一处），`DeckView` 把点击变成
`RowClicked(deck, target)`，app 据此改写 `_fleet_focus`——与 `Ctrl+O` 的结果完全
相同，只是省了一次按键。插件面板的行不在表里，点它们什么也不发生。

**预算。** 行内是纯减法，因为 Rich `Live` 区域是绝对行数；全屏取
`height // 4` 与 `(height - 固定件 - 间隙 - 3) // 2` 的较小者——比例保证两个
deck 合计不吃掉半屏，减法保证转录至少三行（12 行终端上只按比例算，转录只剩一
行）。`DeckSource` 还会把每段行**硬裁**到预算内：共享的插件渲染允许折叠行比预算
多一行（那是行内被测试钉住的既有行为），"严格不超"这条由持有视口的那一侧补上。

**可见性与行内故意不同。** 行内回合结束全部消失——那是 `Live` 区域的副作用，
不是需求。这里：

| 面板 | 何时显示 |
|---|---|
| Plan / Queue | 只要有内容就显示——待办列表本就跨轮存活 |
| Agents | 只在回合进行中（`fleet.reset()` 每轮清空） |
| 插件面板 | 只要渲染得出来就显示——`ui.panel` 的宠物/监控件按定义该常驻 |

**几何是显式的。** `DeckView` 把 `styles.height` 写成 `len(rows)`，不赌框架的
auto-height（deck 行恒 `no_wrap`，一行就是一个终端行）；空时用 `display: none`
藏起来——margin 也随之消失，正是行内"`_DECK_GAP` 仅在 deck 在场时占位"的等价
物；运行期**绝不增删子控件**（`SlashMenu` 踩过的坑：容器短暂以空 visual
参与渲染会让 `render_strips` 崩）。deck 高度变化后 app 会补一次贴底滚动，
免得"长高了就不再跟随"。

### 计划新鲜度（`▲ stale` 标记）

Plan 面板逐字渲染 `agent.todos`——而这份清单只在模型决定调 `todo_write` 时才变。
一个长回合里它能连着跑十几轮工具才想起更新，或者干脆不想。于是面板继续以
**现在进行时**渲染旧清单：`in_progress` 那行显示的是 `activeForm`，它的语义
就是"我正在做什么"，所以它一直在说早就干完的活。**过期计划比没有计划更坏**：
没有计划什么也没说，过期计划在说谎。

两道闸，因为有两个读者：

| 读者 | 闸 | 位置 |
|---|---|---|
| 模型 | 过期后把一段旁注拼进 `message[0]` | `agent.py`（`_TODO_STALE_NOTE`、`TODO_STALE_ROUNDS`） |
| 用户 | Plan 头行标 `▲ stale` | `ui/_deck.py`（`plan_queue_lines(stale=…)`） |

**计数口径。** `agent._todo_rounds_since_write` 数的是**工具往返**（一次产出
工具调用的模型请求 = 一个决策点），不是单个工具调用——并行批次里 6 个调用只是
一次"更新计划的机会"，而"你有 6 次机会都没更新"才是值得钉住的事实。批次里有
`todo_write` 就归零，否则加一。它**刻意跨轮累加**：上一轮留下的未完成计划，
和这一轮写下的一样会过期。

**`todos_stale`** 只在以下全部成立时为真，每一条都必要：

- agent 是顶层——子代理也带 `todo_write`，但没有任何界面渲染它的清单，
  给它发提醒纯粹是白付 token（与"模式指令仅顶层注入"同一口径）；
- 确实有清单；
- 至少一项不是 `completed`——全部完成时面板折叠成 `✓ Plan N/N`，那是已收尾的
  记录，不是进度声明；
- 计数达到 `TODO_STALE_ROUNDS`（6）。

**旁注是字节稳定的。** 它不含轮数字面量：带数字就会让字符串逐轮变化，
`message[0]` 跟着变，整个会话的 provider 前缀缓存就断了。稳定还有一个好处：
`_sync_system_message` 只在"新鲜 ↔ 过期"翻转时才重写消息。旁注只拼进**下发的**
`message[0]`，绝不烘进 `self._system_prompt`——那份字段是装配变化才重建的可缓存
身份，不该为一个逐轮计数重算。

**标记不占行。** 它拼在已有的 `Plan` 头行里，所以"1 deck 行 ≡ 1 终端行"的几何、
视口预算、行内的擦除算术全都不受影响（`stale` 默认 `False`，既有调用点输出
逐字节不变）。折叠态刻意不标：全部完成的 deck 是汇总，没有要维护的东西。

**两个循环、两个界面。** `_note_tool_round` 在 `_run_inner` **和** `_turn_stream`
里都调用——TUI 与 REPL 走的都是流式，只接 `run()` 等于把用户真正看得见的路径
漏掉。`todos_stale` 作为**独立一路 provider** 传给面板（`StreamingService` /
`TuiStream` → `DeckSource`），而不是塞进 todo 字典里当合成字段：那个字典的每个
键都会被回显进系统提示，塞在里面的标记会漏进模型上下文。

`/todos` 用文字说同一件事：`print_todos(..., stale=…, stale_rounds=…)` 会补一行
`▲ 12 tool rounds since the last update — this plan may be behind what the agent
actually did`。**判定归 `agent.todos_stale`**，不归 console——`openx/ui` 不
import `Agent`，阈值只存在于一处。

### 子代理详情视图

`Ctrl+O` 循环切换观看目标（`Alt+0…9` 直选，**点 Agents 的对应行**也一样）：目标
`0` 是主回答、`1..N` 是第 N 个子代理。选中时隐藏 `#transcript`、在原位显示
`#detail`——正是行内"正文槽切到那个子代理"，而输入行与两块 deck 原地不动，于是
看着它的时候仍能插一句跟进。详情头行用**任务名**指认子代理（`explore streaming ·
running · 3 tools · 4s`），前面同样不带编号。

**为什么不用 `↓` 和 `Enter`？** 行内 deck 是"`↓` 选中 + `Enter` 确认"，那能成立
只因为行内输入行在流式期不接收编辑。全屏的输入行始终可编辑，而 `↑`/`↓` 的第一
含义已经是"翻历史 / 移光标"（`tests/tui/test_input.py` 两条都钉着），所以按键是
`Ctrl+O`（循环）与 `Alt+0…9`（直选）——再加上鼠标：指着哪一行就是哪一行，没有
歧义。Agents 头行写的是 `· ^O or click to switch`——共享渲染函数把提示文案做成
参数（`fleet_panel(hints=…)` 接受 `True` / `False` / 字符串）：头行绝不能承诺做
不到的动作，而"做不到"并不是行内文案之外唯一的选择。

**头行与正文是两个 `Static`。** 头行带转帧与耗时，每 5Hz 一拍都要重写；正文是
子代理的捕获流，只有来了新行才变（按 `plain` 签名去重，与 `DeckView` 同款）。
合成一个控件就等于逼后者跟着前者的节奏重排——200 行 × 5Hz 纯属浪费。正文行是
本文件里**唯一允许折行**的地方：那是子代理的原始输出，截断比折行更糟；它们住在
滚动容器里，不参与 deck 的"一行 ≡ 一个终端行"几何。

行从 `ui/_deck.py` 来（`detail_header` / `detail_body`），与行内 `_detail_view`
共用。也正因为如此，子代理输出里一个裸 `[` 不再能炸掉整帧：`format_stream_event`
返回模型文本时不做转义，行内界面此前会因此抛 `MarkupError`；现在 `detail_body`
把那一行降级成纯文本。

**生命周期。** 每个回合开始时目标归 `0`（`attach_decks`），新回合绝不会一上来就
停在已经不存在的视图上。舰队在背后变短（`reset()`、跑完）时，下一拍钳回主回答。
模态弹窗在场时**不切**：详情视图会顶掉弹窗正压着的转录。`Esc` 不关详情（`Esc`
已经是"打断"与"取消弹窗"）——要回去就 `Alt+0` 或继续循环。

## 弹窗

行内提示框是旧界面里 widget 树**无法共用**的那部分：`ui/_components/dialogs.py`
把 tty 切进 raw 模式、直接写转义序列、靠数行数定位光标。stdin 与屏幕都归
Textual 之后，这套等于必然花屏。于是 agent 真正会阻塞等待的三个问题变成了
`ModalScreen`（`openx/tui/modals.py`）。

| 问题 | 屏 | 取消（`Esc`） |
|---|---|---|
| 权限审批（`Console.ask_permission`） | `ChoiceScreen` | `(False, False)`——不运行 |
| 计划批准（`confirm_plan`） | `ChoiceScreen`（Markdown 正文） | `False`——不执行 |
| `ask_user` 提问（`ask_user_question`） | `ChoiceScreen`（可多选）/ `TextScreen`（"Other"） | `""` / `[]`——未作答 |

三种弹窗只由两个控件覆盖：一个选择屏、一个文本屏。差异全是数据（标题、正文
renderable、选项表）——加第四种弹窗不该需要写第三个屏。

**视觉是行内的开放式弹窗**：模态屏不铺半透明遮罩（背景透明，转录在弹窗后面
照常可见），内容是停靠在屏幕底部的通栏左对齐一列——亮字标题 → 正文 → 裸
`●` 选项列（选中行亮粗、其余 dim）→ 尾部 `(↑/↓ to choose, …)` 提示行，
没有卡片、边框与盒子。

**问题能滚，选项不动。** 标题与正文一起住在 `#modal-body`（不可聚焦的
`VerticalScroll`）里，选项表与提示行在它**外面**。`ask_user` 的问题是**标题**
（没有 body），所以过去一个 30 行的问题会被渲染成 32 行的静态标题，把选项顶到
24 行终端的第 37 行——屏幕外，而且什么都滚不动：指针底下没有可滚动的东西，
`PgUp`/`PgDn` 也没绑。高度按这次弹窗现算（`ChoiceScreen._fit`）：屏幕的 80%
减去选项行数减去提示行，于是矮终端上先收缩的是问题区，`●` 列表始终可见。
`PgUp`/`PgDn` 是 priority 绑定（焦点在选项表上，而它没有可翻的东西），滚轮
按指针位置派发、不需要焦点。**只在真的能滚时**，提示行尾部才多出
`· PgUp/PgDn to scroll`（`_sync_hint`，布局后与 resize 时各刷一次）——没东西
可滚还提示按键，只会让人怀疑自己按错了。

**工具侧接线零改动。** `Console.ask_permission` 先看 `_tui`，命中就转交
`app.ask_permission`；`ask_user` / `confirm_plan` 走**异步优先**入口
（`ask_user_question_async` / `confirm_plan_async`）——`tools/console_dialog.py`
本来就优先探这两个名字，浏览器（`--serve`）面用的是同一对。工具代码一行没改；
没挂 app 时这两个方法逐字委托回同步的行内实现。

**取消一律 fail-closed**，且取的是屏自身的值而非调用方的猜测：`Esc`、app 关闭、
屏丢失，三者都解析成最保守的答案（拒绝 / 不执行 / 未作答）。被关掉的弹窗绝不
可能变成一次隐式授权。权限选项次序也与行内一致——*允许一次 / 不再询问 / 同意
相似命令（本次执行）/ 拒绝*——多按一次 `↓` 落到的是更宽一点的授权，而不是把
拒绝按成永久放行；拒绝永远是最后一行。

**权限包。** 同一批里几条调用属于同一族时（`shell` 同一首词、文件工具同一目录
——判据只存在于 `permissions.family_key` 一处），执行器只问**一次**，正文列出
全部成员。此时多出第四项，文案由执行器给出（`package_option_label`），没有哪个
界面自己发明措辞：行内弹窗、流式嵌板、模态屏、浏览器弹窗念的是同一句话。选中
它返回三元组 `(approved, remember, package)`；不提供权限包的界面仍逐字沿用旧的
二元组契约。`permission_body` 在 diff 与 details **同时存在**时两段都渲染——
一批编辑不能因为这**一条**恰好带 diff 就把同批其他文件藏起来。

**弹窗绝不留悬空的 `await`。** 每个模态屏 resolve 一个调用方 await 的 `Future`；
`App._close()` 在退出前把所有挂起的 future 按默认值 resolve，收摊之后再来问一句
也立刻返回默认值。没有这一条，卡在 `ask_permission` 里的工具会比界面活得久
（那是死锁，不是退出）。

弹窗期间状态改说 `Waiting for you…` 而不是 `Answering…`：回合正停在工具结果上，
继续显示"在回答"会被读成"已经答完了"。改的是标签而不是排版——计划在场时它出现在
头行的括号里（唯一设置它的是 `StatusLine.set_busy`，读它的是 `busy_state`）。

### slash 命令菜单也走同一对屏

`/config`、`/model <组>:<角色>`、`/mcp add|remove`、`/skill add|remove`、
`/release` 原先走行内选择器，在 app 下会抛 `TuiInputNeeded`。现在它们统一走
`Console` 上的两个**异步优先**入口——`select_async`（选择）与
`ask_text_async`（自由输入）：挂了 TUI 就转交 `app.select` / `app.ask_text`，
没挂就逐字委托行内实现。`app.select` 只是又一个 `ChoiceScreen`——第四种问题
依旧不需要第三个屏。取消统一返回 `None` / `""`，与各菜单既有的
"Cancel/Done" 语义对齐。`/clear` 则移除转录的全部 widget
（`app.clear_transcript`）——`raw.clear()` 在 sink 下只会落进量测用的
`StringIO`，屏清不掉。

`Esc` 刻意**不再**是 app 级 priority 绑定：输入行没有 `Esc` 绑定，按键照样冒泡
上来打断回合；而模态屏自己的绑定天然优先于 app 级绑定——这正是两种含义共存所需
的分层。

## 按键

| 按键 | 动作 |
|---|---|
| `Enter` | 提交输入行（流式期：排进下一回合） |
| `Ctrl+J` / `Alt+Enter` | 在输入行内换行（输入框最高长到 8 行） |
| `↑` / `↓` | slash 菜单开着：移动候选光标；关着：在首/末行翻历史 |
| `Ctrl+Q` | 退出（用 EOF 唤醒正在等的输入） |
| `Ctrl+R` | 切换所有 thinking 块 |
| `Ctrl+T` | 全部展开；若已有折叠则全部折叠 |
| `Ctrl+O` | 循环切换观看目标：主回答 → 子代理 1 → … → 回主回答 |
| `Alt+0` … `Alt+9` | 直选目标（`0` = 主回答；越界钳到最后一个） |
| `Tab` / `Shift+Tab` | slash 菜单开着：应用候选；关着：在块标题与输入行之间移动焦点 |
| `Esc` | 打断当前回合（空闲时无动作）；收起 slash 菜单；关掉当前弹窗 |

弹窗内：`↑`/`↓` 移动、`space` 勾选（仅多选）、`PgUp`/`PgDn` 翻长问题/长计划
正文、`Enter` 确认、`Esc` 按最保守的答案取消。弹窗里的自由输入行是**同一个**
`PromptEditor`，所以 `Ctrl+J` 换行、框随内容长高——多行答案与 `/skill add`
的 instructions 都在一个弹窗里写完。

点击块标题栏即可切换折叠；滚轮滚动转录，回看历史时视图不再追底。**没有
滚动条**——两个滚动容器都是 `scrollbar-size-vertical: 0`。终端滚动条是一列
可拖动的滑块，键位里没有任何东西去拖它，滚轮又按指针位置派发事件（不需要
焦点、也不需要可见滑块）。它还白占一列：Textual 会给可见滚动条留出槽位，
隐藏后这列归正文（80 列终端从 77 列变 78 列可用）。任何点击都不会把焦点
从输入行带走——转录容器与弹窗正文不可聚焦，
主屏点击后焦点回到输入行，点完照常打字（`Tab` 仍走焦点链；聚焦块标题后
`Enter` 照旧切换）。

## 限制

- **输入行是编辑器，但不是行内那个 ptk 编辑器。** 多行编辑、括号多行粘贴、
  软折行与 `↑`/`↓` 历史（与行内 REPL 共用 `~/.openx/history`）都已就位；
  仍缺行内编辑器的 `Ctrl+R` 反搜与终端鼠标选区。`/skill add` 的多行
  instructions 现在一个弹窗就能写完。
- **输入法支持止步于协议边界。** OpenX 能做的是向终端要一个"给上屏文本留位置"
  的键报模式（见[输入行](#输入行)）；对**任何** raw 模式应用都不投递输入法编码
  的终端（IDE 内嵌终端是典型），从这里改不动——`OPENX_TUI_KEYS=off` 是最后
  一个旋钮，`openx --inline` 是可用的那条路。
- **TUI 需要真终端。** 管道/CI 下 CLI 打印警告并回退到行内 REPL；
  `python -m openx.tui` 则直接以 2 退出。`textual` 本身缺失时，默认路径
  同样警告后回退；显式传 `--tui` 才以 2 退出并给安装指引。
- **`--serve`、一次性 prompt 是另外两条界面，不是冲突项。** 两者各有自己的
  输出通道（Web 服务；给脚本/CI 读的 stdout），`main` 在选界面**之前**就把它们
  分流了，根本进不了 TUI。所以上面的终端检查只覆盖交互式路径——CI 里带 prompt
  的单次查询、无 TTY 容器里的 `openx serve` 都照常执行。显式 `--tui` 混在这两条
  里只提醒一句被忽略；`--inline` 仍强制行内 REPL。
- **Agents 面板是"循环切换"，不是"两步选择"。** `Ctrl+O` / `Alt+0…9` / 点行都
  能到达子代理详情视图（见[子代理详情视图](#子代理详情视图)）；仍缺的是行内那套
  两步式 `↓` 选中 + `Enter` 确认，以及用 `Esc` 关掉详情（现在是 `Alt+0` 回去）。
  头行只写真正做得到的动作。
- 长答案流式期按 10Hz 重渲 Markdown；慢终端上的超长答案因此比行内的逐行固化
  路径更重。
- **冻结块的折叠只有鼠标一条路。** 滚动成本靠"把已结束回合冻成静态块"封顶
  （见[长会话](#长会话活窗口与冻结块)）；一个 chunk 是一个 `Static`，所以里面
  的块点得开，但不在 `Tab` 焦点链上。`Ctrl+R` / `Ctrl+T` 仍然覆盖得到。要让它们
  可聚焦，就得把 widget 留着——而那正是被省掉的成本。

## 测试

`tests/tui/test_spike.py` 钉住承重行为：点标题栏与 Enter 切换、`Ctrl+T`、
thinking 保持纯文本、工具结果三态、`Static` 里的 Rich/Markdown/数学保真度、
sink 投递、attach/detach，以及 `ask()` 契约（返回提交的文本，退出时为 `None`）。

`tests/tui/test_frozen.py` 钉住活窗口的封顶：60 回合后控件数不再增长、一个回合
折成恰好一个 `FrozenChunk`、回合进行中绝不冻结、旧内容（横幅/答案/工具输出）
仍可读到、折叠条目的正文留在条目里、点击切的是被点中的那一条（含 resize 重建
`rowmap` 之后）、`Ctrl+R`/`Ctrl+T` 覆盖到冻结条目、`/clear` 连块一起清，以及
**整屏逐行完全一致**（冻结前 vs 冻结后）。

`tests/tui/test_streaming.py::TestTopAlignedUntilOverflow` 钉住冻结所依赖的滚动
契约：空转录与短内容都停在偏移 0（走真实 `Console.show_startup` 时启动面板从
第 0 行开始）、内容长过一屏才开始贴底、用户上翻后不抢位置、`/clear` 回到顶端
**且**为下一轮恢复跟随。

`tests/tui/test_streaming.py` 用**真实事件对象**（`StreamReasoning` /
`ToolStartEvent` / `ToolResultEvent`）驱动管线：答案分段、并行同名按 `call_id`
配对、孤立结果不丢、`task` 起始抑制与结果回显、完成/打断收尾行、`Esc` 闩与
解绑、排队输入路由，以及一次 `_stream_response` 端到端——断言 widget 有内容
**且**没有起行内 `InputCapture`（cbreak 会与 Textual 抢 stdin）。
`TestToolBlockDiff` 钉住 diff 着色：`edit_file` 结果里 `-` 红 / `+` 绿 / 头行
dim；探测到预览时正文换成 `⎿ +A −D` + 高亮 diff 且**不重复回显**原始输出；
失败的操作绝不展示未发生的 diff；其余工具输出不被误着色；`tool_lookup` 抛错
或缺失时退回无预览路径。`TestToolGrouping` 钉住工具聚合的 widget 形态：连续
可聚合调用折成一个摘要块、单条不聚合、组随后续完成涨计数、错误/正文/写操作
隔断 run、推理不隔断、并行成员跑完才折、展开态明细与预览截断、markup 敌意
参数不炸标题。

`tests/tui/test_dialogs.py` 覆盖迁移后的弹窗：控件形态（两个屏，不给第四种弹窗
写第三个屏）、fail-closed 取消语义、权限选项次序、审批正文里的 diff 预览、
多选勾选、"Other" 分支进 `TextScreen`、三条缝（`Console.ask_permission`、
`tools.console_dialog` 的异步优先入口）、detach 后回退行内，以及两条收摊契约——
挂起的弹窗按默认值 resolve、关掉 app **真的会退出来**（有界等待，回归时是失败
而不是挂死）。桥接测试覆盖 `select_async` / `ask_text_async`：挂上 app 走模态
屏、detach 后逐字委托行内选择器、行内路径的 Ctrl-C/EOF 归一成取消值。未迁移
入口的守卫（挂上 app 后裸调 `_interactive_select` / `paste_aware_input` 抛
`TuiInputNeeded`）保留——它是任何绕过异步入口的新调用点的绊线。

`tests/tui/test_input.py` 端到端覆盖输入行。`PromptHistory`（不需要 Textual）
对着行内 ptk 格式钉死：`# <时间戳>` 头 + `+` 前缀行、多行往返、垃圾行与坏字节
容错、只追加写入、空行/相邻重复过滤、`max_entries` 只裁内存不裁文件，以及
`↑`/`↓` 游标与草稿语义。控件侧：`Enter` 提交整段多行文本并清空（框缩回一行）、
`Ctrl+J` / `Alt+Enter` / `Shift+Enter` 都能换行、多行粘贴原样进入、高度跟随
`wrapped_document` 并封顶于 `MAX_ROWS`、`↑`/`↓` 只在首/末行翻历史（文本中间是
光标移动）、不接历史的弹窗输入框无视方向键、菜单关时 `Tab` 仍走焦点链且 `Esc`
仍冒泡成打断，提交落进历史文件——包括重复与空行不落盘。
`tests/tui/conftest.py` 把 `HISTORY_PATH` 指到 `tmp_path`（整个目录自动生效），
因此没有用例会写进用户真实的 `~/.openx/history`。

`tests/tui/test_deck.py` 覆盖状态层的两半。纯函数那半（`ui/_deck.py`，不需要
app）钉住行语义：计划三态与 `activeForm`、全完成折叠成一行、`+N more` 折叠、
队列 FIFO 与计数、计划/队列共享预算（且较大的块先让位）、舰队行（活动行计入
预算）、`hints` 按界面给提示文案（关掉或替换 `↓ select · ↵ view`）、插件面板
跳 `svg:` 且坏 markup 只影响那一个面板、以及每个 provider 抛异常时的 fail-open。
详情视图的行构造同样钉死：头行的身份/状态/耗时与按界面的提示、正文窗口
（`budget`）、尾部未成行的 `pending` 片段、`(no output yet)`、坏 markup 回落
纯文本。控件那半钉住 `DeckView`（空则隐藏且不占行、高度等于行数、不折行、点击
不夺输入行焦点）、compose 顺序（`transcript` → `detail` → `plan-deck` → 状态行
（计划承载状态时它折叠让位，但控件仍在）→ `prompt-frame` → `agents-deck`，以及框内自身的
`prompt-row` / `prompt-glyph` / `prompt` / `prompt-status` 从属关系）、回合
生命周期（`TuiStream.start()` 后四块都在、
`TurnEnd` 让 Agents 退场而计划与插件面板留存、`todos[:] = …` 下一拍可见、舰队
每轮归零）以及 12 行小终端上两个 deck 都在预算内、转录仍留三行。
`TestFleetNavigation` 用真实按键与真实点击驱动详情视图：`Ctrl+O` 循环并隐藏
转录、`Alt+N` 直选与钳位、点 Agents 某行打开对应子代理（点主条目回到主回答）且
不夺输入行焦点、点头行与插件面板行什么也不发生、Agents 行的 `❯` 标记跟随目标、
新回合归零、舰队清空后钳回主回答、正文未变时不重写、点详情不夺输入行焦点。
`TestFleetLines` / `TestCurrentTaskLabel` 钉住行语义：面板里没有任何编号、主条目
显示进行中那一项的 `activeForm`（没有则退回 `main answer`）、以及两个界面的点击
共用的 `{行号: 目标}` 表。deck 的第三件差事——承载回合本身——两头都钉死：
`DeckSource` 会把状态并进头行、只有队列时拒绝合并（没有头行可吸）、并用返回值
**回报**而不是让调用方假设；标题按 `clip_cells`（不是 `len`）先于计数 /
`▲ stale` / 状态段截断；`TestDeckLifecycle` 跑真实一拍证明计划在场时 `#spinner`
让位、标签与计时仍在、计划清空后回到原位。行内的对位测试
（`tests/orchestration/test_fleet_view.py`）从另一侧钉同一条规矩：状态在屏上只
出现一次、deck 与输入框之间那一格在合并后仍然存在、合并态的组高与旧的两行排版
**全等**——省下的那一行给了正文，不是扔进虚空。

`tests/tui/test_layout.py` 钉住"版面共用"这份契约：console 的
`print_sent_message` 产出 `UserMessage` 控件（通栏 app 宽、方括号字面显示、颜色
从 `_style.py` 插值）而不是 sink 里的一张 `Table`；`#prompt-status` 渲染的正是
`ui/_helpers.status_text(...)`，并跟随 `Console.mode` 与那两个 token 计数；
`set_status` 在内容未变时回报"未变"，5Hz 节拍因此不会重排一行同样的字；空白
sink 条目被丢弃而复合 renderable 保留；每个条目的节距来自 CSS 而不是打印的空行；
状态行的字形取自 `spin_glyph`，空闲时一行都不占；让位给 Plan 头行时同样不占行，
但标签与耗时照旧维护（头行括号里的文字就是从 `busy_state` 读的，折叠不能停表）；
`markdown_answer` 带上配置的高亮主题、取不到时回落 `monokai`。

Textual 的 `App.run_test()` + `Pilot` 直接断言**widget 状态**——这正是行内
实现做不到的（那边流式渲染靠 `pyte` 屏幕快照验证）。六个文件都用
`pytest.importorskip("textual")` 守卫，默认路径不会因缺少可选依赖而红。

依赖：`textual>=8,<9`（它要求 `rich>=14.2`，与本仓 `rich>=14,<16` 相容）。
所依赖的 API 面——`Collapsible` 的 reactive `title`/`collapsed`、
`CollapsibleTitle` 的点击与 Enter 处理、`run_async`、`run_test`、
`Static.update`/`visual`、`OptionList` 的 `replace_option_prompt_at_index`、
`TextArea`（`load_text`、`document`、`wrapped_document`、`Changed`、
`placeholder`、`styles.height`）及其 `prevent_default` 与 `stop` 的两条键路、
`ModalScreen`/`push_screen(screen, callback)`、`VerticalScroll`——逐条列在
`pyproject.toml` 的依赖注释里；那边的改名应先在 `tests/tui/` 变红。

> 一个值得记住的命名雷：`MessagePump._closed` 是 Textual 自己的"消息队列已关闭"
> 开关，它为真时 `post_message` 会**静默丢弃**消息。所以 app 自己的收摊标记叫
> `_tui_closed`；早先复用了 `_closed`，`_close()` 一置位就把随后的 `ExitApp` 吃
> 掉了，app 于是永久停在 `_process_messages` 里（表现为测试挂死而非失败）。

## 参见

- [架构](../architecture.zh.md)——`openx/tui/` 在模块树里的位置
- [模式与权限](../user/guide/modes-permissions.zh.md)——今天就要用 `--tui` 时该开的 auto 模式
- [Subagents](subagents.zh.md)——将来由全屏界面渲染成真面板的 fleet 面板
- [插件](plugins.zh.md)——`ui.panel` 槽位，目前仍是行内
