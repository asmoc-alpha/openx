"""Textual app —— 全屏界面主体（转录 / 状态行 / 输入框 / 按键）。

组成（对应行内实现的界面分段，但由框架托管；**没有 Footer**——键位提示
只在弹窗的提示行里出现，`Ctrl+Q`/`Ctrl+R`/`Ctrl+T` 照常生效，不在屏幕上
常驻占一行）：

    ┌ transcript (VerticalScroll) ─ 会话流，块可折叠、可鼠标点开
    │ detail (DetailView)          子代理详情（Ctrl+O），顶掉转录的位置
    │ plan-deck (DeckView)         计划 + 排队队列（输入框之上，空则隐藏）
    │ status line                  转帧 + Thinking…/Answering… + 耗时
    │ prompt-frame                 输入框（**行内同款 4 行**，见下）
    │   prompt-row                 ├ 顶线 / ❯ 输入 / 底线（border 上下各一条）
    │   prompt-status              └ `  auto  ·  1.2k in  ·  3.0k out`
    │ SlashMenu                    输入行下方的 `/` 候选浮层
    └ agents-deck (DeckView)       Agents + 插件面板（输入框之下，空则隐藏）

计划面板在场时状态行**让位**：标签 + 耗时 + ``esc to interrupt`` 写进 Plan
头行的括号里（``ui/_deck.status_paren``，行内同款）。一行说一件事，省下
的那行还给转录。

排版纪律：**取自行内，逐列一致**。所有 chrome 一律 ``padding: 0``，缩进只
来自两个界面共用的行格式（``ui/_deck.py`` 的 deck 行、``ui/_style.py`` 的
字形家族、``ui/_helpers.py`` 的 ``done_line`` / ``status_text``）；条目之间的
空行由 CSS margin 承担，而不是靠打印空行（行内那样做是因为 scrollback 里
只有"打印"这一种排版手段）。

三条缝在这里落地：

1. **输出缝**：``Console._console`` 被换成 :class:`openx.tui.sink.TuiSink`，
   它只往 :class:`~openx.tui.sink.SinkQueue` 投递；本 app 用 ``set_interval``
   定时排空并 mount widget。**同一时间只有一个消费者改 widget**（沿用
   ``ui/resize.py`` 的写屏纪律，只是消费者从 Live 线程换成 app 线程）。
2. **输入缝**：:meth:`ask` 是 ``print_user_prompt`` 的 TUI 实现——聚焦输入
   行（:class:`~openx.tui.prompt.PromptEditor`）后 ``await`` 一个队列；返回
   ``None`` 表示 EOF/退出，与行内语义一致（``interactive.py`` 见到 ``None``
   就干净退出，不改一行）。
3. **会话缝**：:func:`run_tui` 让现有 REPL 协程与 app 在**同一个 asyncio
   loop** 里并发跑，任一先结束就收掉另一个——不需要 ``call_from_thread``。

流式回合走第二条投递通道：:class:`openx.tui.stream.TuiStream` 与行内
``StreamingService`` 同面，但把 chunk 归一成事件投进 ``stream_queue``；
:class:`openx.tui.view.StreamView` 在同一个排空节拍里把事件落成
thinking / 答案 / 工具块。**两路都只由 :meth:`_drain` 消费**——这是本文件
唯一的 widget 写入口（除首帧 compose）。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import Any, ClassVar, Callable, Optional

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Static

from ..ui._deck import status_paren
from ..ui._style import ACCENT, spin_glyph
from ..permissions import PermissionAnswer
from ..ui._components.permission_prompt import DENY as PERMISSION_DENY
from ..ui._components.permission_prompt import permission_options
from .blocks import StatusLine, ThinkingBlock, UserMessage
from .deck import DeckSource, DeckView, DetailView, FollowTail
from .driver import driver_class
from .frozen import FrozenChunk, FrozenEntry, entries_from
from .history import PromptHistory
from .modals import (
    _OTHER,
    ChoiceScreen,
    TextScreen,
    ask_user_options,
    permission_body,
    plan_body,
)
from .prompt import PromptEditor, PromptStatus
from .sink import SinkQueue, TuiSink
from .slash import SlashMenu
from .stream import Note, StreamStart, TuiStream, TurnAborted, TurnEnd
from .view import IDLE_PLACEHOLDER, StreamView


def _is_blank(renderable: Any) -> bool:
    """``print()`` 出来的东西是否只是一行空隙（→ 全屏界面里直接丢掉）。

    行内实现用"打印一个空行"来排版（``interactive.py`` 在横幅前打空行、
    ``print_assistant`` 前后各打一行……），因为 scrollback 里排版只有"打印"
    这一种手段。全屏界面有 CSS margin，节距是布局的事：那些空行照原样挂成
    ``Static`` 就只是一堆白占高度的控制块，还会把"条目之间恒隔 1 空行"的
    节奏搞成 1~3 行不等。

    只丢**独立打印的空行**（``str`` / ``Text`` 且 plain 为空）。``Group`` /
    ``Table`` / ``Markdown`` 等复合 renderable 一律保留——它们内部的空行是
    内容的一部分（表格行距、Markdown 段落）。
    """
    if renderable is None:
        return True
    if isinstance(renderable, str):
        return not renderable.strip()
    if isinstance(renderable, Text):
        return not renderable.plain.strip()
    return False


def _subtree_widget_count(widget: Any) -> int:
    """``widget`` 子树里的控件数（**不含它自己**）。

    封顶的记账必须用这个数而不是 ``len(children)``：滚动一步的成本 ∝ 控件
    总数（Textual 会整树重排两次，见 ``tui/frozen.py``），而一个
    ``Collapsible`` 是 4 个控件、``ToolGroupBlock`` 更多——按子控件记账
    等于把上限虚高 2.5 倍。迭代写法（不用递归）：转录动辄几百个节点，而
    这个函数在每个排空拍（30Hz）都会被调用一次。
    """
    total = 0
    stack = list(widget.children)
    while stack:
        node = stack.pop()
        total += 1
        try:
            stack.extend(node.children)
        except Exception:
            continue   # 未挂载/已摘除的节点：不算它下面的
    return total


class RichEntry(Static):
    """转录里的一条 Rich 内容，**保留源对象**。

    两用：① 测试/诊断可读（Textual 的 ``Static.visual`` 对 Markdown 之类
    已不保留原 renderable）；② 宽度变化时按新宽重渲染——行内实现靠 Rich
    自己重排，全屏实现必须自己兜这一层。

    ``update()`` 必须一起换掉 ``source``：``Static.update`` 只替换内部
    renderable，不保留传入对象——不同步就会出现"控件显示新内容、``source``
    还是旧对象"的静默不一致（流式答案的每个 token 都走这条路）。
    """

    def __init__(self, source: Any, **kwargs: Any) -> None:
        self.source = source
        super().__init__(source, classes="entry", **kwargs)

    def update(self, source: Any = None, **kwargs: Any) -> None:
        if source is not None:
            self.source = source
        super().update(source, **kwargs)

    def freeze_entry(self) -> FrozenEntry:
        """→ 冻结条目：**源对象原样带走**（Markdown 不重排、不重新解析）。"""
        return FrozenEntry(kind="entry", renderable=self.source)


class Transcript(FollowTail):
    """转录滚动容器 —— **不可聚焦**（继承 :class:`FollowTail` 的 ``can_focus = False``）。

    Textual 的可滚动容器默认可聚焦（为了键盘滚动）。但聊天界面里点一下
    转录（想选段文字，或纯属肌肉记忆）就会把焦点从输入行抢到 ``#transcript``
    上——此后**所有**按键（字符、Enter、``/quit``）都到不了输入行，界面对
    用户表现为"无法输入"；而且回看历史是滚轮的事（事件按指针位置派发，
    不需要焦点），键盘滚动在这里没有意义。整体关掉可聚焦性，输入行永不
    因点击失焦。

    贴底跟随的状态位（:attr:`FollowTail.following`）也住在这里：谁在跟、
    谁被用户手动接管，是**容器**自己的事。
    """


class OpenXTui(App[None]):
    """OpenX 的全屏终端界面：转录 + 状态行 + 输入框 + 键位。"""

    CSS = """
    Screen {
        layout: vertical;
    }
    /* 左沿一律列 0：缩进只由两个界面共用的行格式自带（deck 头行 1 空格、
       条目 2 空格、结果槽线 ``⎿`` 缩进）。任何一处 chrome 自己加 padding
       都会让"转录 / deck / 转帧 / 输入行"四条左沿彼此错开一列——那正是
       行内界面上最容易被一眼看出的不齐。
       #585858 = 256 色 240 号，即行内框线的 _style.CHROME（grey35）。 */
    #transcript {
        height: 1fr;
        padding: 0;
        scrollbar-size-vertical: 0;
    }
    /* 子代理详情（Ctrl+O）顶掉转录的位置。两个都是 1fr，但同一时刻只有一个
       在 display 里，所以不存在"抢高度"——空则整块不占（含 padding）。 */
    #detail {
        height: 1fr;
        padding: 0;
        scrollbar-size-vertical: 0;
        display: none;
    }
    /* 详情头行：单行不折（Agent N: 标签 · 状态 · 工具数 · 耗时 · 键位提示），
       超宽由 Text 的 ellipsis 收尾——与 deck 行同一几何纪律。正文不设高度：
       它可折行，高度归框架（滚动容器里）。 */
    #detail-head {
        height: 1;
    }
    /* 转帧行：文本自带 2 空格缩进（与行内 ``  ✻ Answering…`` 逐列一致），
       空闲时 StatusLine 自己 ``display = False``——空白行不占视口。计划
       面板在场时也折叠（状态并进 Plan 头行的括号）：``display: none`` 连
       高度一起带走，那一行就真的还给了转录。 */
    #spinner {
        height: 1;
        padding: 0;
    }
    /* 状态层（deck）两个槽位：计划/队列在输入行**之上**、Agents 与插件面板
       在其**之下**（与行内同序）。各自与相邻区域隔 1 空行——行内靠
       _DECK_GAP 显式占位，这里用 margin：deck 不在场时
       ``display: none`` 会把 margin 一并带走，正是"仅 deck 在场才占位"。
       高度由 DeckView.set_rows 显式写成 len(rows)（行恒 no_wrap，
       一行 ≡ 一行），CSS 不写 height。计划面板在场时它和输入框之间那一格
       由本 margin 提供（状态行已折叠），与行内"deck 之后恒隔 _DECK_GAP 行"
       逐行对齐。 */
    #plan-deck {
        padding: 0;
        margin-bottom: 1;
    }
    #agents-deck {
        padding: 0;
        margin-top: 1;
    }
    /* ── 输入框：行内那套 4 行框 ─────────────────────────────────────
        顶线 / ``❯`` 输入 / 底线 / 状态行。两条线是 #prompt-row 的上下
       border（**左右无边框**——不是 Textual 默认的长方形盒），``❯`` 是
       一列宽的 gutter（TextArea 没有 prompt 位，所以只能并排拼），状态行
       是 #prompt-status。高度全部由内容算：编辑器自己写 styles.height
       （1–8 行，见 tui/prompt.py::_sync_height），容器 auto。 */
    #prompt-frame {
        height: auto;
        padding: 0;
    }
    #prompt-row {
        height: auto;
        border: none;
        border-top: solid #585858;
        border-bottom: solid #585858;
        padding: 0;
    }
    #prompt-glyph {
        width: 2;
        height: 1;
        padding: 0;
    }
    #prompt, #prompt:focus {
        width: 1fr;
        height: 1;
        border: none;
        background: transparent;
        padding: 0;
    }
    #prompt .text-area--placeholder {
        color: $text-muted;
    }
    #prompt-status {
        height: 1;
        padding: 0;
    }
    /* ── 转录里的条目 ───────────────────────────────────────────────
       段间恒隔 1 空行（行内 _body_chunks 在每个 chunk 头部拼一个空
       Text，同一个意思）。正文与工具块共用 dim 灰：层次靠字重与缩进，
       不靠色相数量（_style.py 的纪律）。

       **必须剥掉 Collapsible 的默认皮肤**：它自带 `border-top: hkey`
       （画出来就是块上方那道 `▔▔▔` 横线）、`background: $surface`
       （每一块都铺一条深灰底带）和 `padding: 0 1`（下沿再白留一行）。
       行内的块是**没有底、没有线**的纯文本，同一屏上十来块叠起来时，
       那三道装饰就是"花"的主要来源。 */
    Collapsible {
        border: none;
        background: transparent;
        padding: 0;
    }
    Collapsible > CollapsibleTitle {
        background: transparent;
    }
    Collapsible Contents {
        padding: 0 1;
    }
    .entry {
        margin: 0 0 1 0;
    }
    .thinking-block, .tool-block {
        margin: 0 0 1 0;
    }
    .thinking-block .block-body, .tool-block .block-body {
        color: grey;
    }
    /* 弹窗：行内的开放式格式（与 ``_raw_select`` 菜单同构）——无遮罩
       （screen 背景透明，转录在弹窗后面照常可见）、通栏左对齐、无卡片
       无边框：标题一行亮字 → 正文 → 裸 ``●`` 选项列 → dim 提示行，像行内
       输出一样铺在屏幕底部。模态语义保留：挡住下方的输入行、Esc 取消。 */
    ChoiceScreen, TextScreen {
        align: left bottom;
        background: transparent;
    }
    ChoiceScreen #modal-card, TextScreen #modal-card {
        width: 100%;
        height: auto;
        max-height: 80%;
        padding: 0 1;
    }
    ChoiceScreen #modal-title, TextScreen #modal-title {
        text-style: bold;
        padding: 0 0 1 0;
    }
    /* 弹窗的滚动区（标题 + 正文）：**选项表与提示行在它外面**，所以问题 /
       计划 / diff 再长也只是这块自己滚，选项永远看得见。高度上限默认 16 行，
       运行期由 ``ChoiceScreen._fit`` 按屏幕高度与选项数重算（矮终端上先让
       标题让位）。滚动条不画：行内菜单没有滚动条，全屏这边也不该突然长出
       一条来。 */
    #modal-body {
        height: auto;
        max-height: 16;
        padding: 0 0 1 0;
        scrollbar-size-vertical: 0;
    }
    /* 选项表：裸列。行内菜单选中行 = ``● label``（cyan 圆点 + 亮白字），
       其余 = ``  label`` dim。OptionList 默认的反白高亮块与边框全数剥掉。 */
    ChoiceScreen #modal-options {
        height: auto;
        max-height: 14;
        border: none;
        background: transparent;
        padding: 0;
        scrollbar-size-vertical: 0;
    }
    ChoiceScreen #modal-options > .option-list--option-highlighted {
        background: transparent;
        color: $foreground;
        text-style: bold;
    }
    ChoiceScreen #modal-options:focus > .option-list--option-highlighted {
        background: transparent;
        color: $foreground;
        text-style: bold;
    }
    ChoiceScreen #modal-hint, TextScreen #modal-hint {
        padding: 1 0 0 0;
    }
    /* 弹窗里的自由输入行：与主输入行同一视觉身份——两条横线包着。
       同一个 ``PromptEditor``，所以 ``Enter`` 确认、``Ctrl+J`` 换行，
       高度同样按内容长高（多行 instructions 因此能在一个弹窗里写完）。 */
    TextScreen #modal-input, TextScreen #modal-input:focus {
        margin: 1 0 0 0;
        background: transparent;
        padding: 0 1;
        height: 3;
        border: none;
        border-top: solid #585858;
        border-bottom: solid #585858;
    }
    """

    BINDINGS: ClassVar[list[Binding]] = [
        # 全部 show=False：界面没有 Footer，键位不在屏幕上常驻展示——
        # `Ctrl+Q`/`Ctrl+R`/`Ctrl+T` 照常生效，提示只在弹窗的提示行出现。
        Binding("ctrl+q", "quit_tui", "退出", show=False, priority=True),
        # `Ctrl+R`/`Ctrl+T` 提权：输入行是 TextArea，自带一整套编辑键位
        # （`ctrl+z`/`ctrl+y`/`ctrl+k`/…）。这两个是**全局界面**动作，必须
        # 先于控件绑定求值——否则哪天 TextArea 给 `ctrl+r` 也绑一件事，
        # 折叠就被静默吃掉（行内实现里 `ctrl+r` 恰好是历史反搜，语义更该
        # 由 app 说了算）。模态屏不用这两个键，不会重犯 Esc 的覆辙。
        Binding("ctrl+r", "toggle_thinking", "thinking", show=False,
                priority=True),
        Binding("ctrl+t", "toggle_all", "全部折叠/展开", show=False,
                priority=True),
        # 舰队导航：`Ctrl+O` 循环切换主回答 ⇄ 各子代理详情（行内同一个键、
        # 同一语义），`Alt+0..9` 直选（0 = 主视图），**点 Agents 行**也切换
        # （见 `on_deck_view_row_clicked`）。同理提权——输入行是
        # TextArea，全局动作必须先于控件绑定求值。
        # **不用 ↑/↓**：全屏的输入行始终可编辑，方向键的第一含义是翻历史/
        # 移光标（tests/tui/test_input.py 钉着）；行内那套"↓ 选中 + ↵ 确认"
        # 能成立只是因为流式期输入行不接收编辑。
        Binding("ctrl+o", "fleet_cycle", "子代理视图", show=False,
                priority=True),
        Binding("alt+0", "fleet_select(0)", "主回答", show=False,
                priority=True),
        Binding("alt+1", "fleet_select(1)", "子代理 1", show=False,
                priority=True),
        Binding("alt+2", "fleet_select(2)", "子代理 2", show=False,
                priority=True),
        Binding("alt+3", "fleet_select(3)", "子代理 3", show=False,
                priority=True),
        Binding("alt+4", "fleet_select(4)", "子代理 4", show=False,
                priority=True),
        Binding("alt+5", "fleet_select(5)", "子代理 5", show=False,
                priority=True),
        Binding("alt+6", "fleet_select(6)", "子代理 6", show=False,
                priority=True),
        Binding("alt+7", "fleet_select(7)", "子代理 7", show=False,
                priority=True),
        Binding("alt+8", "fleet_select(8)", "子代理 8", show=False,
                priority=True),
        Binding("alt+9", "fleet_select(9)", "子代理 9", show=False,
                priority=True),
        # **不加 priority**：输入行没有 escape 绑定，按键自然冒泡到 app，
        # 输入行聚焦时照样能打断。而加上 priority 会让 app 抢在**模态屏**
        # 之前吃掉 Esc——弹窗就再也取消不了了（priority 绑定先于屏幕绑定
        # 求值）。屏幕级绑定天然优先于 app 级绑定，正是这里要的分层。
        Binding("escape", "interrupt", "打断", show=False),
    ]

    #: 排空间隔（秒）：sink/stream 投递 → widget 挂载的合并窗口（≈30Hz）
    DRAIN_INTERVAL = 1 / 30
    #: 状态行刷新间隔（转帧，与行内 Live 的 5Hz 同量级）
    SPINNER_INTERVAL = 0.12
    #: deck 刷新间隔（秒）：与行内 ``Live`` 的 5Hz 同节拍——deck 里的转帧、
    #: 子代理耗时、插件面板（``refresh_hz`` 默认 5）都按这个节奏走。
    DECK_INTERVAL = 0.2
    #: 转录「活控件」软上限——**单位是控件数，不是转录的直接子控件数**。
    #: 这条判据曾经按 ``len(#transcript.children)`` 去比，而一个
    #: ``Collapsible`` 本身就是 4 个控件（Collapsible + 标题 + Contents + 正文），
    #: 于是"220"实际放行了 470-530 个控件。滚动成本的真实自变量是控件数
    #: （见 ``tui/frozen.py`` 的表），按子控件计就是让上限虚高 2.5 倍。
    #: 数值来自实测（``tools/bench_scroll.py``，120×40，逐步计时
    #: ``Compositor._arrange_root``）：斜率约 **3.2 µs/控件**，即 150 控件
    #: ≈0.5 ms/步、470 控件 ≈1.5 ms/步、750 控件 ≈2.4 ms/步。
    FREEZE_SOFT_LIMIT = 150
    #: 冻结后回落到的目标（同样是控件数）：留出余量，否则每写一行都要再冻一次
    FREEZE_TARGET = 100
    #: 每个冻结块装多少个原控件（≈2 回合）。块太大则点一次展开要重渲更多行，
    #: 太小则块数本身又把控件数带回去。
    FREEZE_CHUNK = 32
    #: 一个冻结块最多并进多少条目（≈12 回合）。重建行表是 O(entries)，一块
    #: 塞下整段历史会让 ``Ctrl+R`` / 改窗口宽度一次算到历史尽头去。
    FREEZE_ENTRIES_PER_CHUNK = 96
    #: 一个冻结块最多占多少**终端行**（≈20 屏）。并块的真实预算是它：一块
    #: 历史的绘制成本 ∝ 行数，条目数只是个粗估（note 一行、diff 四十行）。
    #: 只按块数封顶（不设行预算）会并出 1900 条 / 5000 行的巨块——实测那块
    #: 单次绘制 110 ms，滚动立刻一步一顿，比不并更糟。
    FREEZE_LINES_PER_CHUNK = 800
    #: 冻结块总数上限：超了就把最旧的两块合成一块。块本身也是控件，只冻不并
    #: 的话块数随会话线性增长（240 回合 42 块），封顶就永远追不上底座。
    #: 行预算先到就停（块数封顶让位于行预算）：多留几块是 3.2 µs/块，
    #: 挤成一块巨块是几十毫秒/次重绘。
    FREEZE_MAX_CHUNKS = 6

    def __init__(self, *, demo: bool = False, **kwargs: Any) -> None:
        # 键协议裁剪（输入法可输入中文的前提）：Textual 默认要 flag 25 =
        # 消歧义 + **全部键改走 CSI-u** + 关联文本，只实现了前者的终端没有
        # 承载 IME 上屏文本的位置，表现为"敲不进去字"。这里换成只要消歧义
        # （Shift+Enter 仍可用，裸文本回到 UTF-8）。见 ``.driver``。
        # 传 None 时**不能**把参数塞进去：``driver_class=None`` 就是框架
        # "自选驱动"的语义，但 Windows/导入失败时本平台该拿到 None 之外
        # 什么都不做，故先判空再 setdefault。
        platform_driver = driver_class()
        if platform_driver is not None:
            kwargs.setdefault("driver_class", platform_driver)
        super().__init__(**kwargs)
        self.sink_queue = SinkQueue()
        #: 流式回合的事件通道（``TuiStream`` 投递，``StreamView`` 消费）
        self.stream_queue = SinkQueue()
        self._demo = demo
        self._mounted_ready = asyncio.Event()
        self._input_q: asyncio.Queue = asyncio.Queue()
        #: "本界面已收摊" —— **绝不能叫 ``_closed``**。``MessagePump._closed``
        #: 是 Textual 自己的开关，``post_message`` 在它为真时**静默丢弃**
        #: 消息（``message_pump.py``: ``if self._closing or self._closed:
        #: return False``）。早期版本直接复用了这个名字，于是 ``_close()``
        #: 一置位，紧接着的 ``exit()`` 投递的 ``ExitApp`` 就被丢掉——退出
        #: 消息永远到不了 app，``_process_messages`` 挂在 ``_get_message()``
        #: 上不退（run_test 收尾 ``await app_task`` 遂永久挂死）。
        self._tui_closed = False
        self._busy = False
        self._busy_label: Optional[str] = None
        self._sink: Optional[TuiSink] = None
        #: 冻结水位线：**已结束**回合的边界（``#transcript`` 的子控件数）。
        #: 只有它左边的控件允许被冻结——右边的属于正在长的回合，动它就是把
        #: 流式渲染的活块抽走（见 :meth:`_maybe_freeze`）。
        self._freeze_upto = 0
        #: 已经交给冻结块、但 ``remove()`` 还没生效的控件。``remove()`` 是
        #: **消息化**的（下一个消息处理才真正摘掉），所以紧接着的一拍仍会在
        #: ``children`` 里看到它们——不认这一笔就会把同一段内容冻第二遍，
        #: 屏幕上凭空多出一份历史。
        self._freezing: set[Any] = set()
        #: 视图管线：**只**在 :meth:`_drain` 里被调用（单一消费者）
        self._view = StreamView(self)
        #: ``Console`` 引用（排队输入要写回 ``console._input_queue``）
        self._openx_console: Optional[Any] = None
        #: 流式回合进行中（决定 Enter 是"排队"还是"提交给 ask()"）
        self._stream_active = False
        #: Esc 打断回调（``TuiStream.start()`` 接线，收尾解绑）
        self._interrupt_cb: Optional[Callable[[], None]] = None
        #: 输入历史（与行内共用 ``~/.openx/history``，见 ``tui/history.py``）
        self._history = PromptHistory()
        #: 状态层数据源（``TuiStream.start()`` 接线；行格式见 ``ui/_deck.py``）
        self._decks = DeckSource()
        #: 当前在看的视图：0 = 主回答，1..N = 第 N 个子代理的详情（``Ctrl+O``）
        self._fleet_focus = 0
        #: 挂起的弹窗：future → 取消默认值。app 被外部关掉时按默认值
        #: resolve——一个 await 着的工具绝不能永远挂着（那是死锁，不是退出）。
        self._pending_dialogs: dict[Any, Any] = {}

    # ── 生命周期 ────────────────────────────────────────────────

    def compose(self) -> ComposeResult:
        yield Transcript(id="transcript")
        # 子代理详情（Ctrl+O）：与转录**互斥**——同一处位置，谁在看谁显示
        yield DetailView(id="detail")
        # 输入框之上的状态层：计划 + 队列
        yield DeckView(id="plan-deck")
        yield StatusLine(id="spinner")
        # 输入框 = 行内同款 4 行框：顶线 / ❯ 输入 / 底线 / 状态行
        with Vertical(id="prompt-frame"):
            with Horizontal(id="prompt-row"):
                yield Static(Text("❯", style=ACCENT), id="prompt-glyph")
                yield PromptEditor(
                    placeholder=IDLE_PLACEHOLDER,
                    id="prompt",
                    prompt_history=self._history,
                )
            yield PromptStatus(id="prompt-status")
        yield SlashMenu()
        # 输入框之下的状态层：Agents + 插件面板
        yield DeckView(id="agents-deck")

    def on_mount(self) -> None:
        self._mounted_ready.set()
        self.set_interval(self.DRAIN_INTERVAL, self._drain)
        self.set_interval(self.SPINNER_INTERVAL, self._tick_spinner)
        self.set_interval(self.DECK_INTERVAL, self._tick_decks)
        self.query_one("#prompt", PromptEditor).focus()
        # 首帧就把第 4 行画出来（否则要等 200ms 的 deck 拍子，屏幕上先是
        # 一行空白）——内容与行内框同源，即便还没接 console 也有 ``auto``。
        self.refresh_prompt_status()
        if self._demo:
            self.run_worker(self._demo_script(), name="demo", exit_on_error=False)

    def on_resize(self) -> None:
        self._sync_sink_size()

    def on_mouse_down(self, event: events.MouseDown) -> None:
        """主屏上的点击永不把焦点从输入行带走（聊天界面惯例）。

        Textual 会把焦点交给被点的可聚焦控件（``CollapsibleTitle`` 等；
        转录容器已在 :class:`Transcript` 里关掉可聚焦性），输入行从此
        收不到任何按键——用户表现为“点了一下就打不了字”。滚轮滚动、
        块标题点击都按指针位置分发、不需要焦点，所以功能照旧；这里在
        冒泡到 app 的 MouseDown 上把焦点还给 ``#prompt``。模态屏有
        自己的焦点语义（选项表 / ``#modal-input``），不介入。
        """
        if len(self.screen_stack) > 1:
            return
        with contextlib.suppress(Exception):
            prompt = self.query_one("#prompt", PromptEditor)
            if self.focused is not prompt:
                prompt.focus()

    # ── 输出缝 ──────────────────────────────────────────────────

    def write(self, renderable: Any) -> None:
        """挂载一个 Rich renderable，返回包装它的控件（可后续 ``update``）。

        调用方是 :class:`~openx.tui.view.StreamView`（只在 :meth:`_drain`
        里被驱动）或演示脚本；两者都在 app 主循环线程，不构成并发写。
        """
        entry = RichEntry(renderable)
        if not self._tui_closed:
            self._transcript.mount(entry)
            self._pin_tail()
        return entry

    def write_widget(self, widget: Any, before: Any = None) -> None:
        """挂载一个 widget（块类：ThinkingBlock / ToolBlock …）。

        ``before``：把 widget 插到某个已挂子节点**之前**而非末尾——工具
        聚合块（``ToolGroupBlock``）要落在被折起那串块的首块位置上，尾插
        会把摘要挪到其后所有内容之下。挂载与被折块的移除发生在同一个
        消息处理里，一次 layout 生效，中间不闪。
        """
        if self._tui_closed:
            return
        if before is not None:
            self._transcript.mount(widget, before=before)
        else:
            self._transcript.mount(widget)
        self._pin_tail()

    def print_sent_message(self, text: str) -> None:
        """用户回合横幅（``Console.print_sent_message`` 的 TUI 后端）。

        行内那条路用 Rich ``Table`` 铺色块，宽度取自 ``Console._terminal_width``
        （真终端列数）；全屏下它不跟随 app 宽度，色块会铺错再被裁。这里换成
        一个 ``UserMessage`` 控件，宽度由布局给，配色与字形仍来自
        ``ui/_style.py`` 的同一批常量。
        """
        if self._tui_closed:
            return
        self._transcript.mount(UserMessage(text))
        self._pin_tail()

    @property
    def _transcript(self) -> VerticalScroll:
        return self.query_one("#transcript", VerticalScroll)

    def _drain(self) -> None:
        """排空两路投递 → widget。**本 app 唯一的常规 widget 写入口。**

        先流式事件（块/答案/状态），后普通输出——同一拍里两者的时间顺序
        就是各自入队顺序，跨通道的相对顺序不保证，但流式回合期间另一路
        基本只有零散打印，肉眼不可辨。

        同一拍里普通输出**一次挂完再滚一次**：``mount()`` 每次都要过一遍
        消息队列与布局，逐条挂 + 逐条贴底是白烧的（一次回合里 answer /
        done_line / note 常常同拍到达）。

        ``_closed`` 早退：定时器可能在 app 卸载之后仍被投递一次（控件树
        已拆），此时任何 ``query``/``mount`` 都会抛。
        """
        if self._tui_closed:
            return
        events = self.stream_queue.drain()
        for event in events:
            if isinstance(event, StreamStart):
                self._stream_active = True
            elif isinstance(event, (TurnEnd, TurnAborted)):
                self._stream_active = False
            self._view.apply(event)
        items = [item for item in self.sink_queue.drain() if not _is_blank(item)]
        if items:
            self._transcript.mount(*[RichEntry(renderable) for renderable in items])
            self._pin_tail()
        # 水位线只在**没有回合在跑**时前移：回合结束那一拍之后，它左边的一切
        # 都已经是"不再变化的内容"，可以安全地冻成静态块。控件树已拆（收摊后
        # 的迟到一拍）时直接跳过——封顶是优化，不该从退出路径上炸出来。
        with contextlib.suppress(Exception):
            children = list(self._transcript.children)
            if not self._stream_active:
                self._freeze_upto = len(children)
            self._maybe_freeze(children)

    # ── 转录封顶（旧回合冻结）───────────────────────────────────

    def _maybe_freeze(self, children: Optional[list[Any]] = None) -> None:
        """活控件超过软上限 → 把最旧的已完成回合冻成静态块（见 ``tui/frozen.py``）。

        为什么必须封顶：Textual 每次滚动都会把**整棵控件树**重排一遍，成本
        ∝ 转录里的 widget 总数，而转录每回合要长出约 18 个。不封顶就是
        "聊得越久越卡"，且没有任何节流手段能救（那是框架的重排，不是我们
        的重绘）。

        三条纪律：

        1. **只冻水位线左边的**（已结束的回合）。正在长的回合里有块会被
           ``StreamView`` 继续 ``feed``/``absorb``，抽走它等于把流式渲染废掉；
        2. **只在贴底时冻**。用户正在上翻回看历史时釜底抽薪会让视口跳一下，
           这一拍先跳过——等他回到底部自然会冻（期间的增量只是几十个控件，
           不构成卡顿）；
        3. **没有 ``freeze_entry`` 的控件不动它的段落**。用户横幅是有
           ``freeze_entry`` 的（不冻它，一回合一个横幅，控件数照样无界——实测
           120 回合留下 120 个活横幅），这条是给以后可能插进来的"不好冻"的
           控件留的边界：它天然是段落分界，跨过它另起一块。
        """
        if self._tui_closed:
            return
        if children is None:
            children = list(self._transcript.children)
        total = len(children)
        # **成本的自变量是控件数，不是子控件数**：一个 Collapsible 值 4 个控件，
        # 按 len(children) 比阈值就是让上限虚高 2.5 倍（旧判据实测放到 470-530
        # 个控件，滚一步 4.5-9ms）。这里数整棵转录子树的控件。
        remaining = _subtree_widget_count(self._transcript)
        if remaining < self.FREEZE_SOFT_LIMIT:
            return
        try:
            # 用户正在上翻回看时不动手：釜底抽薪会让视口跳一下。判据用
            # ``following``（锚定着、没被任何滚动动作接管），**不用**
            # ``is_vertical_scroll_end``——内容不满一屏时锚定会把 ``scroll_y``
            # 设成负数，那个判据在"根本不需要滚"的情况下反而是 False。
            if not getattr(self._transcript, "following", True):
                return
        except Exception:
            return   # 布局未就绪（首帧）：下一拍再说

        limit = min(self._freeze_upto, total)
        pending = self._freezing & set(children)   # 上一拍已冻、还没摘掉的
        self._freezing = pending
        runs: list[list[Any]] = []
        run: list[Any] = []

        def flush() -> None:
            nonlocal remaining, run
            if run:
                runs.append(run)
                # N 个控件 → 1 个冻结块。并进既有的块时这一笔是白赚的，
                # 这里宁可少算（多冻一点点），也不让上限被高估。
                remaining += 1
                run = []

        for child in children[:limit]:
            if remaining <= self.FREEZE_TARGET:
                break
            if child in pending:
                continue        # 已冻过（``remove()`` 尚未生效），别再冻一遍
            if not hasattr(child, "freeze_entry"):
                flush()          # 横幅：不冻，但它是天然的段落边界
                continue
            run.append(child)
            remaining -= 1 + _subtree_widget_count(child)   # 摘掉它省下的控件数
            if len(run) >= self.FREEZE_CHUNK:
                flush()
        flush()
        if not runs:
            return
        self._freeze_runs(runs)

    def _freeze_runs(self, runs: list[list[Any]]) -> None:
        """把若干段控件换成 :class:`FrozenChunk`（挂与摘在同一个消息处理里）。

        顺序与 ``ToolGroupBlock`` 折入同一条纪律：先 ``mount(chunk,
        before=run[0])`` 再逐个 ``remove()``——一次布局生效，中间不闪。

        **能并就并**：紧挨着前一块冻结块时把条目并进它，而不是新挂一块。
        块本身也是控件，只冻不并的话块数随会话线性增长（实测 240 回合 42
        块），而滚动成本 ∝ 控件总数——那等于给封顶装了一个会长大的底座。
        并到 ``FREEZE_ENTRIES_PER_CHUNK`` 为止，然后另起一块（重建行表是
        O(entries)，一块塞下整段历史会让 ``Ctrl+R``/改宽度一次算到历史尽头）。
        """
        if self._tui_closed:
            return
        for run in runs:
            entries = entries_from(run)
            if not entries:
                continue
            target = self._chunk_before(run[0])
            try:
                if (
                    target is not None
                    and target.entry_count + len(entries)
                    <= self.FREEZE_ENTRIES_PER_CHUNK
                ):
                    target.absorb(entries)
                else:
                    self._transcript.mount(FrozenChunk(entries), before=run[0])
            except Exception:
                continue   # 控件已被别处摘掉（`/clear` 撞上冻结拍）：跳过
            for widget in run:
                # 记账先于 remove()：摘除是消息化的，下一拍仍会看到它们
                self._freezing.add(widget)
                try:
                    widget.remove()
                except Exception:
                    pass
        self._merge_chunks()
        # 挂进来的块要等下一帧才量得出高度：跟一次、下一帧再确认一次
        self._pin_tail()

    def _chunk_before(self, widget: Any) -> Optional[FrozenChunk]:
        """``widget`` 前面（跳过已记账待摘的）最近的一个兄弟，若它是冻结块则返回。"""
        try:
            siblings = list(widget.parent.children)
            index = siblings.index(widget)
        except Exception:
            return None
        for sibling in reversed(siblings[:index]):
            if sibling in self._freezing:
                continue   # 本轮刚交出去、remove() 还没生效的
            return sibling if isinstance(sibling, FrozenChunk) else None
        return None

    def _merge_chunks(self) -> None:
        """冻结块超出预算 → 把最旧的相邻两块并成一块。

        历史只会往后长，块数却必须原地不动：并掉最旧的两块，条目不丢、顺序
        不变、行表按新条目重算（点击照旧命中正确的那一条）。

        两条预算各管一头，缺一条就有一头失控：

        - 顶部 ``FREEZE_MAX_CHUNKS``：**块数**必须封顶，否则块本身也是控件，
          封顶在追一个会长大的底座；
        - 每块 ``FREEZE_LINES_PER_CHUNK``：**行数**必须封顶，否则"块数封顶"
          会靠把历史全塞进一块来实现——那一块每次重绘要把几千行重新渲染
          一遍（实测 110 ms），滚一步就顿一下。行预算先到就停止合并，多留
          几块（每块 3.2 µs）远比留一块巨块（每次几十毫秒）便宜。
        """
        if self._tui_closed:
            return
        chunks = [c for c in self._transcript.children if isinstance(c, FrozenChunk)]
        while len(chunks) > self.FREEZE_MAX_CHUNKS:
            for index in range(len(chunks) - 1):
                keep, drop = chunks[index], chunks[index + 1]
                if (
                    keep.line_count + drop.line_count
                    > self.FREEZE_LINES_PER_CHUNK
                ):
                    continue   # 这一对合起来太厚：看下一对（老的比新的厚）
                try:
                    keep.absorb(drop.drain_entries())
                    drop.remove()
                except Exception:
                    return   # 布局正在拆：下一拍再说，绝不从冻结路径上抛
                chunks = chunks[:index + 1] + chunks[index + 2:]
                break
            else:
                return   # 每一对都超行预算：块数就此打住，别再往里塞

    def _active_scroller(self) -> VerticalScroll:
        """当前"看得见"的滚动面：详情开着就是它，否则是转录。

        贴底跟随只该作用于用户正看着的那一屏——详情开着时把转录滚到底既
        不可见，又会在退回来时把用户"回看历史"的位置悄悄冲掉。
        """
        if self._fleet_focus > 0:
            try:
                detail = self.query_one("#detail", DetailView)
                if detail.showing:
                    return detail
            except Exception:
                pass
        return self._transcript

    def follow_tail(self) -> None:
        """贴底跟随（``StreamView`` 在工具块正文增长后用）。

        薄壳：行为与 :meth:`_pin_tail` **完全相同**——用户已上翻回看历史时
        不抢滚动位置，只在本来就贴底时跟随。单独开一个公开名字，是为了不让
        ``tui/view.py`` 去碰 app 的私有方法（那条路以后要重命名时不该连累
        两处）。
        """
        self._pin_tail()

    def _pin_tail(self) -> None:
        """挂完内容后贴底：**这一拍跟一次，下一帧再确认一次**。

        两段都必要：``mount`` 是消息化的（真正挂上是下一个消息处理），
        ``scroll_end`` 内部又是 ``call_after_refresh`` 才取 ``max_scroll_y``。
        只叫一次的话，这一批内容的最后一块量不到——表现为"输出结束了，
        最后一行还在屏幕外"，且因为之后没人再来滚，它会一直待在外面。
        """
        self._scroll_to_end()
        with contextlib.suppress(Exception):
            self.call_after_refresh(self._scroll_to_end)

    def _scroll_to_end(self) -> None:
        """贴底跟随；用户回看历史时不抢滚动位置。

        真正的"跟随"由容器自己的锚定机制负责（``FollowTail``：布局那一拍贴底，
        用户一滚就解除），这里只是给**刚挂上的这批内容**补一次立即贴底——不然
        最后一块要等下一个布局周期才进视野。判据是
        :attr:`FollowTail.following`，不是"量一下离底多远"（后者在 mount 与
        layout 之间必然读出满屏距离，旧的实现据此就再也不跟了）。

        ``immediate=True`` 是必须的：默认的 ``scroll_end(animate=False)`` 只是
        **登记**一个"下一次刷新后滚到底"的回调。那一拍之后用户滚动一格，登记
        的回调照样执行、把视口拽回底部，``watch_scroll_y`` 再把 ``following``
        复位成 True——表现是"滚轮第一格白滚"。实测（120×40、120 回合）四次里
        有两次被拽回去。立即滚 + 判据在调用时读，就没有跨拍的旧账。
        """
        try:
            scroller = self._active_scroller()
            if not getattr(scroller, "following", True):
                return   # 用户已上翻：不打断
            scroller.scroll_end(animate=False, immediate=True)
        except Exception:
            pass  # 布局未就绪（首帧）→ 下一拍再贴底

    def _sync_sink_size(self) -> None:
        sink = getattr(self, "_sink", None)
        if sink is None:
            return
        with contextlib.suppress(Exception):
            sink.update_size(self.size.width, self.size.height)

    def install_sink(self, sink: TuiSink) -> None:
        """由 ``Console.attach_tui`` 回填（resize 时同步量测宽度用）。"""
        self._sink = sink
        self._sync_sink_size()

    def attach_console(self, console: Any) -> None:
        """由 ``Console.attach_tui`` 回填：排队输入要写回 ``_input_queue``。

        复用行内主循环已有的排队通道（``run_interactive`` 在每次询问前
        先弹 ``console._input_queue``），排队消息因此无需新机制。
        """
        self._openx_console = console

    def set_interrupt(self, callback: Optional[Callable[[], None]]) -> None:
        """接线/解绑 Esc 打断回调（``TuiStream.start()`` / 收尾时调用）。"""
        self._interrupt_cb = callback

    def set_placeholder(self, text: str) -> None:
        """输入框占位文案（流式期提示"回车 = 排队"；空内容时才显示）。"""
        with contextlib.suppress(Exception):
            self.query_one("#prompt", PromptEditor).placeholder = text

    # ── 输入框状态行（mode · N in · N out）──────────────────────────

    @property
    def syntax_theme(self) -> str:
        """代码高亮主题（取 ``config.syntax_theme``，与行内/Web 同源）。

        ``_openx_console`` 在测试与离线演示里可能是 None（或是个只带
        ``_input_queue`` 的桩），此时退回 ``markdown_answer`` 的默认值——
        配色是装饰，不该让渲染路径依赖配置对象的存在。
        """
        config = getattr(self._openx_console, "config", None)
        return str(getattr(config, "syntax_theme", None) or "monokai")

    def refresh_prompt_status(self) -> None:
        """按 ``Console`` 的当前状态重写输入框第 4 行。

        数据源就是行内框第 4 行的同一对计数（``_input_tokens_view`` /
        ``_output_tokens_view``，由 ``print_user_prompt`` 回填）+ 当前模式；
        全屏这边没有自己的账本，所以两个界面永远显示同一组数字。
        """
        if self._tui_closed:
            return
        console = self._openx_console
        mode = str(getattr(console, "mode", "") or "auto")
        tokens_in = int(getattr(console, "_input_tokens_view", 0) or 0)
        tokens_out = int(getattr(console, "_output_tokens_view", 0) or 0)
        with contextlib.suppress(Exception):
            self.query_one("#prompt-status", PromptStatus).set_status(
                mode, tokens_in, tokens_out)

    # ── 状态行 ──────────────────────────────────────────────────

    def set_busy(self, label: Optional[str]) -> None:
        """``label`` 非空 → 显示转帧 + 耗时；None → 清空。"""
        self._busy = label is not None
        self._busy_label = label
        if label is None:
            self.query_one("#spinner", StatusLine).set_busy(None)
        else:
            self.query_one("#spinner", StatusLine).set_busy(label,
                                                            started_at=time.monotonic())

    # ── 状态层（deck：计划 / 队列 / Agents / 插件面板）──────────────

    def attach_decks(
        self,
        *,
        todos: Optional[Callable[[], Any]] = None,
        stale: Optional[Callable[[], bool]] = None,
        fleet: Optional[Any] = None,
        panels: Optional[Any] = None,
        request: str = "",
    ) -> None:
        """接线四路 deck 数据源（``TuiStream.start()`` 每回合调一次）。

        回合结束**不解线**：计划面板与插件面板要留在屏上（``agent.todos``
        本来就跨轮存活，``ui.panel`` 的桌面宠物/监控件按定义该常驻）。
        Agents 的显隐不看这里，看 :attr:`_stream_active`。
        ``stale`` 是计划新鲜度（``agent.todos_stale``）：清单过期时 Plan
        头行标 ``▲ stale``——面板照旧渲染，但不再冒充实时进度。
        ``request`` 是本轮用户请求原文：Plan 头行的**计划标题**（"这个计划
        是为做成什么"）。每回合重设，回合结束后的计划面板顶着它留到下一轮。

        每个回合把视图焦点**归零**（回主回答）：与行内 ``StreamingService.
        start()`` 的"每轮干净起点"同语义——新回合的第一帧绝不能还停在上一轮
        的某个子代理详情上（那个视图甚至已经不在新快照里了）。
        """
        self._decks.configure(todos=todos, stale=stale, fleet=fleet,
                              panels=panels, request=request)
        self._fleet_focus = 0
        self._tick_decks()   # 立刻画一帧：别让 deck 晚 200ms 才出现

    def detach_decks(self) -> None:
        """解线（app 收摊时；此后 ``_tick_decks`` 也就早退了）。"""
        self._decks.configure()

    def _queued_items(self) -> list[str]:
        """排队待发的跟进消息（``console._input_queue`` 的只读快照）。"""
        console = self._openx_console
        queue = getattr(console, "_input_queue", None) if console else None
        return [str(item) for item in list(queue or [])]

    def _status_paren(self) -> str:
        """Plan 头行括号里那段状态（``(✻ Answering… 42s · esc to interrupt)``）。

        直接从状态行控件取 :attr:`StatusLine.busy_state`——同一份标签、同一个
        计时起点，于是"独立成行"与"并进头行"两种排版说的是同一句话（行内
        那边也是同一个函数 ``ui/_deck.status_paren``）。空闲 → 空串。
        """
        state = self.query_one("#spinner", StatusLine).busy_state
        if state is None:
            return ""
        return status_paren(state[0], state[1], glyph=spin_glyph())

    def _tick_decks(self) -> None:
        """5Hz：四路数据 → 两段行（上半进输入框之上，下半进其下）。

        单一消费者纪律照旧——只有本定时器（app 主循环线程）写这几个控件。
        高度有变化时补一次贴底滚动：deck 变高会压缩转录，用户正停在底部
        时必须继续跟着底走（``_scroll_to_end`` 自己会放过"正在回看历史"
        的情形）。焦点在子代理详情时同一拍里把它一并刷新（同一份舰队快照）。

        **状态行的两种排版在一处切换**：计划面板在场时状态并进 Plan 头行，
        ``#spinner`` 折叠（省 1 行视口，也免得同一件事说两遍）；没有计划
        （或只有队列面板）时它照旧独立成行。
        """
        if self._tui_closed:
            return
        try:
            top, bottom, targets, status_merged = self._decks.rows(
                height=self.size.height,
                turn_active=self._stream_active,
                queue=self._queued_items(),
                marked=self._fleet_focus,
                status=self._status_paren(),
                width=self.size.width,
            )
            changed = self.query_one("#plan-deck", DeckView).set_rows(top)
            # ``targets``：下半行 → 要切到的视图。与行同一份算术，DeckView
            # 只负责把"点了第几行"翻成那个值（见 ``on_deck_view_row_clicked``）。
            changed = self.query_one(
                "#agents-deck", DeckView).set_rows(bottom, targets) or changed
            changed = self._sync_detail() or changed
            changed = self.query_one(
                "#spinner", StatusLine).set_collapsed(status_merged) or changed
            # 输入框第 4 行（mode · N in · N out）跟同一拍走：模式可被
            # ``/plan`` 之类就地改掉，token 数每回合都在长，5Hz 足够。
            self.refresh_prompt_status()
        except Exception:
            return   # 控件树拆除后的迟到一拍：状态层不值得把退出路径炸掉
        if changed:
            self._scroll_to_end()

    # ── 子代理详情视图（Ctrl+O / 点 Agents 行）─────────────────────

    def on_deck_view_row_clicked(self, message: DeckView.RowClicked) -> None:
        """点 Agents 的某一行 = 切到那一项（与 ``Ctrl+O`` / ``Alt+N`` 等价）。

        目标由 ``DeckSource`` 与行一起产出（``0`` = 主回答、``i`` = 第 i 个子
        代理），这里只管落位：改焦点，然后**立刻**跑一拍 deck——等 5Hz 那拍
        就是"点了以后过一会儿才动"，而这一拍的成本和定时器那一拍完全一样。

        焦点语义已经由 ``_sync_detail`` 兜底（越界归零），所以舰队被
        ``reset()`` 清空时也不会停在一个不存在的代理上。输入行焦点不受影响：
        ``DeckView`` 不可聚焦、这里也不 ``focus()``。
        """
        if message.deck != "agents-deck":
            return
        self._fleet_focus = int(message.target)
        self._tick_decks()

    def _sync_detail(self) -> bool:
        """焦点 → 详情视图的显隐与内容。返回**是否发生了可见变化**。

        焦点 ≤ 0 且详情本就没开 → 直接返回（不白取一份舰队快照：详情关着
        的时候这条路径每 200ms 都会走到）。焦点越界（子代理减少、舰队被
        ``reset()`` 清空）→ 归零回主视图：绝不显示一个已经不存在的代理。
        """
        detail = self.query_one("#detail", DetailView)
        if self._fleet_focus <= 0 and not detail.showing:
            return False
        snap = self._decks.fleet_snapshot()
        focus = self._fleet_focus
        if focus > len(snap):
            focus = 0
            self._fleet_focus = 0
        if focus <= 0:
            changed = detail.hide()
            if not self._transcript.display:
                self._transcript.display = True
                changed = True
            return changed
        changed = detail.show(snap[focus - 1])
        if self._transcript.display:
            self._transcript.display = False
            changed = True
        return changed

    # ── 弹窗（ModalScreen）──────────────────────────────────────

    async def _modal(self, screen: Any, default: Any) -> Any:
        """压一个模态屏并 await 它的结果（``default`` 兼作取消/关闭兜底）。

        不用 ``push_screen_wait``：它要求 worker 上下文，而这里的调用方是
        任意协程（工具执行栈深处）。自建 Future 的好处是能兜底——app 若在
        等待期间被关掉（Ctrl+Q / ``/quit``），``_close`` 会按 ``default``
        把它 resolve 掉，绝不让工具栈永远挂着。

        弹窗期间状态行改说 ``Waiting for you…``：流式回合此时静止（在等
        工具返回），继续显示 ``Answering…`` 会读成"已经答完了"。

        已收摊（``_close()`` 之后）直接返回 ``default``：这时压屏只会压进
        一棵已拆除的控件树，而 await 一个有主的 future 等于把工具栈钉死。
        """
        if self._tui_closed:
            return default
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._pending_dialogs[fut] = default
        prev_label = self._busy_label
        if self._busy_label is not None:
            self.set_busy("Waiting for you…")

        def _done(result: Any) -> None:
            if not fut.done():
                fut.set_result(default if result is None else result)

        try:
            self.push_screen(screen, _done)
            return await fut
        finally:
            self._pending_dialogs.pop(fut, None)
            if prev_label is not None and not self._tui_closed:
                with contextlib.suppress(Exception):
                    self.set_busy(prev_label)

    async def ask_permission(
        self,
        tool_name: str,
        reason: str,
        details: str = "",
        args_summary: str = "",
        can_remember: bool = True,
        diff: Optional[tuple[str, str, str]] = None,
        package: Optional[dict] = None,
    ) -> tuple:
        """权限审批 → ``(approved, remember)``。取消/关闭 = ``(False, False)``。

        "不再询问"只在**有参数摘要可落规则**且调用方允许持久化时出现——
        与行内实现的判据逐字一致（manual 模式传 ``can_remember=False``）。
        ``package`` 非空 → 多出"同意相似命令"（一次放行本批同族，返回三元组
        ``(True, False, True)``）；选项序与行内共用
        ``ui/_components/permission_prompt``。
        """
        options = permission_options(
            package=package,
            args_summary=args_summary,
            can_remember=can_remember,
        )
        body = permission_body(reason, details, diff, theme=self.syntax_theme)
        result = await self._modal(
            ChoiceScreen(
                f"Allow {tool_name}?",
                options,
                body=body,
                cancel_value=PERMISSION_DENY,
            ),
            PERMISSION_DENY,
        )
        return PermissionAnswer.from_value(result).as_tuple()

    async def ask_question(
        self, question: str, options: list[dict], multi_select: bool = False
    ) -> Any:
        """``ask_user`` 提问 → ``str``（单选）或 ``list[str]``（多选）。

        取消语义：单选 ``""``、多选 ``[]``——"未作答"在工具侧是合法输入
        （``ask_user`` 会把空答案如实回给模型，而不是编一个默认选项）。
        """
        pairs = ask_user_options(options, multi_select)
        choice = await self._modal(
            ChoiceScreen(
                question,
                pairs,
                cancel_value=[] if multi_select else "",
                multi=multi_select,
            ),
            [] if multi_select else "",
        )
        if multi_select:
            chosen = list(choice) if isinstance(choice, list) else []
            if _OTHER in chosen:
                chosen.remove(_OTHER)
                typed = await self.ask_text("Your answer")
                if typed:
                    chosen.append(typed)
            return chosen
        if choice == _OTHER:
            typed = await self.ask_text("Your answer")
            return typed or ""
        return choice

    async def ask_text(self, title: str, *, placeholder: str = "") -> str:
        """自由文本弹窗（返回 ``""`` 表示取消/空输入）。"""
        value = await self._modal(TextScreen(title, placeholder=placeholder), None)
        return (value or "").strip()

    async def select(
        self,
        title: str,
        options: list[tuple[str, Any]],
        *,
        default_index: int = 0,
    ) -> Any:
        """通用选择模态（slash 命令菜单的 TUI 后端）。

        ``options`` 是 ``(label, value)`` 序列，``value`` 原样返回。取消
        （Esc / app 关闭）→ ``None``——与行内各菜单 "Cancel/Done → None"
        的既有语义天然对齐，调用方无需分叉判断。
        """
        return await self._modal(
            ChoiceScreen(
                title,
                options,
                default_index=default_index,
                cancel_value=None,
            ),
            None,
        )

    def clear_transcript(self) -> None:
        """清空转录（``/clear`` 的 TUI 后端）。

        行内实现是 ``console.raw.clear()``（清整屏）；全屏界面里等价操作
        是移除 transcript 的全部子控件——``raw`` 在 TUI 下是 ``TuiSink``，
        它的 ``clear()`` 只会落进测量用的 StringIO，屏清不掉。
        """
        if self._tui_closed:
            return
        with contextlib.suppress(Exception):
            self._transcript.remove_children()
        # 冻结记账跟着一起清：``_freezing`` 里留着已摘控件的引用，不清就会
        # 一直攥着旧 widget（以及它们的内容）不放。
        self._freezing.clear()
        self._freeze_upto = 0

    async def ask_plan(self, plan: str = "") -> bool:
        """计划审批 → 是否执行。取消/关闭 = ``False``（不执行，fail-closed）。"""
        return bool(await self._modal(
            ChoiceScreen(
                "Plan approval  计划审批",
                [
                    ("Approve and execute (批准并执行)", True),
                    ("Reject (拒绝)", False),
                ],
                body=plan_body(plan),
                cancel_value=False,
            ),
            False,
        ))

    def _tick_spinner(self) -> None:
        # shutdown 竞态：定时器可能在控件树拆除后再被投递一次（回合没跑完
        # 就退出时最典型）。转帧是纯装饰，绝不能让它把退出路径炸掉。
        if not self._busy or self._tui_closed:
            return
        with contextlib.suppress(Exception):
            self.query_one("#spinner", StatusLine)._render_frame()

    # ── 输入缝 ──────────────────────────────────────────────────

    def on_prompt_editor_submitted(self, event: PromptEditor.Submitted) -> None:
        """Enter：流式期排队等本回合结束，空闲期交给 ``ask()``。

        与行内同语义（流式期回车 = "该回合结束后立即发送"）：行内由
        ``InputCapture`` 把行塞进 ``console._input_queue``，此处直接复用
        那个通道——主循环的下一拍就会取走它。

        菜单开着时先应用候选（行内 ``_enter_with_menu``：Enter = 提交所选
        命令而不是原文）——那一步在 :meth:`PromptEditor.action_submit` 里
        完成，到这里 ``event.value`` 已是定型文本。

        提交即清空输入行（内容不属于"历史输入框"，它作为用户回合重绘在
        转录里）并把这一条记进历史——空行不记，相邻重复也不记。

        **只认主输入行**：模态屏（``TextScreen``）里用的是同一个
        ``PromptEditor`` 控件，弹窗里按 Enter 发出的也是同一条
        ``Submitted``，Textual 的消息冒泡照样把它送到这里（弹窗 ⇒ 屏幕 ⇒
        App）。那不是用户回合——若不按来源过滤，``/config`` 敲的模型 id、
        ``ask_user`` 的 "Other" 答案都会被塞进 ``_input_q``，弹窗一关就
        凭空当作提问再推理一次（用户报的 "配置成功但又问了一遍"）。
        """
        text = event.value
        editor = self.query_one("#prompt", PromptEditor)
        if event.editor is not None and event.editor is not editor:
            return  # 弹窗内输入框的提交：属于那个弹窗，不进用户回合
        editor.load_text("")
        # 提交后菜单即收（候选已应用或命令已定型）
        menu = self.query_one("#slash-menu", SlashMenu)
        menu.hide()
        if not text.strip():
            return
        self._history.add(text)
        if self._stream_active and self._openx_console is not None:
            self._openx_console._input_queue.append(text)
            self.stream_queue.push(Note(f"↳ queued: {text}"))
            return
        self._input_q.put_nowait(text)

    async def ask(self) -> Optional[str]:
        """``print_user_prompt`` 的 TUI 实现：聚焦输入行并等一条输入。

        返回 ``None`` 表示界面已关闭（用户 Ctrl+Q / app 退出）——
        与行内路径的 EOF 语义一致，``interactive.py`` 据此干净退出。
        """
        await self._mounted_ready.wait()
        self.query_one("#prompt", PromptEditor).focus()
        value = await self._input_q.get()
        return value

    # ── 交互 ────────────────────────────────────────────────────

    def action_quit_tui(self) -> None:
        # 唤醒在等的 ask()（None = EOF），再退出 app。
        self._input_q.put_nowait(None)  # type: ignore[arg-type]
        self._close()

    def action_interrupt(self) -> None:
        """Esc：交给接线好的打断回调（``TuiStream.interrupt``）。

        空闲期按 Esc 什么都不该发生——回调在回合收尾时已解绑，这里不写
        任何提示行（占位提示是阶段 0 的产物，早已退休）。
        """
        callback = self._interrupt_cb
        if callback is None:
            return
        with contextlib.suppress(Exception):
            callback()

    def action_toggle_thinking(self) -> None:
        blocks = list(self.query(ThinkingBlock))
        for block in blocks:
            block.collapsed = not block.collapsed
        # 冻结块里的旧推理块也跟着走：``Ctrl+R`` 说的是"推理折叠"，不是
        # "还在线上的推理折叠"——换过窗口的推理不该突然按不动。
        for chunk in self.query(FrozenChunk):
            chunk.toggle_thinking()

    def action_toggle_all(self) -> None:
        from textual.widgets import Collapsible

        blocks = list(self.query(Collapsible))
        chunks = list(self.query(FrozenChunk))
        # 「任一折叠 → 全展开」的判据必须把冻结条目算进来：只看活块的话，
        # 旧历史里还有折着的块时按一下会"以为已经全展开"又折一遍。
        folded = [b.collapsed for b in blocks] + [c.any_collapsed for c in chunks]
        if not folded:
            return
        expand = any(folded)
        for block in blocks:
            block.collapsed = not expand
        for chunk in chunks:
            chunk.expand_all(expand)

    # ── 舰队导航（Ctrl+O / Alt+0..9）───────────────────────────────

    def action_fleet_cycle(self) -> None:
        """``Ctrl+O``：主回答 → 子代理 1 → … → 子代理 N → 主回答。

        与行内 ``Ctrl-O`` 逐字同语义（那里的注释是"主视图 ⇄ 各子代理直接
        循环切换"）。没有子代理时是 no-op——按键**总有响应**但绝不假装有东西
        可看。
        """
        snap = self._decks.fleet_snapshot()
        if not snap:
            return
        self._fleet_focus = (self._fleet_focus + 1) % (len(snap) + 1)
        self._after_fleet_nav()

    def action_fleet_select(self, index: Any) -> None:
        """``Alt+0..9``：直选某个视图（``0`` = 主回答）。

        越界钳到最后一个（同行内"按键必须总有响应，静默失败最困惑"）；没有
        子代理时连主视图也不切——``0`` 的语义本来就是"回主回答"，此时已经在
        主回答上。
        """
        snap = self._decks.fleet_snapshot()
        if not snap:
            return
        n = int(index)
        self._fleet_focus = 0 if n <= 0 else min(n, len(snap))
        self._after_fleet_nav()

    def _after_fleet_nav(self) -> None:
        """切完视图立刻重画（不等下一拍 200ms），并让焦点留在输入行。"""
        if self._tui_closed:
            return
        if len(self.screen_stack) > 1:
            # 弹窗在场时不动主视图：详情会把转录顶掉，而弹窗正文正是压
            # 转录之上的——两个可见变化叠在一起只会让人不知道发生了什么。
            return
        self._tick_decks()

    def _close(self) -> None:
        """收摊：先按取消默认值了结挂起的弹窗，再让 app 退出。

        顺序是承重的——**先 resolve，再 exit**：挂起弹窗的 ``await`` 属于
        工具栈，若先退出，工具栈会在 app 已经死掉之后再被唤醒（写已拆除
        的控件树）。
        """
        if self._tui_closed:
            return
        self._tui_closed = True
        self.detach_decks()   # 双保险：迟到的定时器拍子已被 _tui_closed 挡住
        for fut, default in list(self._pending_dialogs.items()):
            if not fut.done():
                with contextlib.suppress(Exception):
                    fut.set_result(default)
        self._pending_dialogs.clear()
        # 逐层摘掉模态屏只是为了让退出过程干净（转录不留半块浮层）；
        # 即便摘不掉也不影响退出：``App._shutdown()`` 的 ``_close_all()``
        # 会收掉所有屏幕栈。所以这里一律兜住异常。
        while len(self.screen_stack) > 1:
            try:
                self.pop_screen()
            except Exception:
                break
        with contextlib.suppress(Exception):
            self.exit()

    # ── 离线演示脚本 ────────────────────────────────────────────

    async def _demo_script(self) -> None:
        """离线演示：用**真实事件**喂一遍 thinking / 工具块 / 答案 + 四块 deck。

        ``TuiStream`` 与生产路径共用同一条管线——演示即管线的自检，不另
        造一条仿造路径（否则演示跑通证明不了任何事）。状态层同理：喂进去的
        是 ``agent.todos`` 形状的列表、``FleetMonitor.snapshot()`` 形状的快照
        与 ``UiPanelCollector.panels()`` 形状的收集器，于是计划 / 队列 /
        Agents / 插件面板四块在演示里都能看到。
        """
        from ..agent import ToolResultEvent, ToolStartEvent
        from ..kernel.reasoning.provider import StreamReasoning

        todos: list[dict] = [
            {"content": "抽出 deck 行格式", "status": "completed",
             "activeForm": ""},
            {"content": "接全屏 deck 面板", "status": "in_progress",
             "activeForm": "接全屏 deck 面板"},
            {"content": "补测试与文档", "status": "pending", "activeForm": ""},
        ]
        console = self._console_stub()
        # 队列面板读的是 console._input_queue（与真 REPL 同一条通道）
        console._input_queue.append("顺手把 Agents 行也接上")
        self.attach_console(console)
        # 本轮请求同时是用户横幅的内容与 Plan 头行的计划标题（生产路径由
        # ``_make_display`` 把 ``user_input`` 传进来，同一个值）。
        request = "解释一下这个仓库的流式渲染是怎么做的"
        stream = TuiStream(
            console, app=self,
            todos_provider=lambda: todos,
            fleet=_DemoFleet(),
            panels=_DemoPanels(),
            tool_lookup=_demo_tool_lookup,
            request=request,
        )
        # 用户回合：走与生产路径同一个入口（``Console.print_sent_message``
        # 的 TUI 后端），演示因此能自检横幅的宽度与配色。
        self.print_sent_message(request)

        stream.start()
        for chunk in (
            "用户要的是「thinking 默认折叠、点开可看」。\n",
            "行内实现里这件事很贵：scrollback 不可重写，\n",
            "所以只能靠未固化窗口 + Ctrl+R + 就地重印。\n",
            "换到 widget 树之后，折叠只是 Collapsible 的一个参数。",
        ):
            stream.feed(StreamReasoning(chunk))
            await asyncio.sleep(0.18)
        stream.feed(ToolStartEvent(
            name="read_file", arguments='{"file_path": "services/streaming.py"}',
            call_id="demo-1"))
        await asyncio.sleep(0.3)
        stream.feed(ToolResultEvent(
            name="read_file", call_id="demo-1",
            output="1 2200 行 / 逐行固化水印 / _ResizeAwareLive"))
        stream.feed(ToolStartEvent(
            name="grep", arguments='{"pattern": "_commit_watermark"}',
            call_id="demo-2"))
        await asyncio.sleep(0.3)
        stream.feed(ToolResultEvent(
            name="grep", call_id="demo-2",
            output="openx/services/streaming.py:1370\n"
                   "openx/services/streaming.py:1576"))
        # 文本操作：标题用路径、正文是彩色 diff（绿增/红删/语言高亮）——
        # 演示"edit 的变更看得见区别"，也顺带自检 tool_lookup → preview_diff
        # → ui/_diff 这条链。
        stream.feed(ToolStartEvent(
            name="edit_file",
            arguments='{"file_path": "openx/services/streaming.py", '
                      '"old_text": "return Group(*parts)", '
                      '"new_text": "# deck 在 spinner 之上\\nreturn Group(*parts)"}',
            call_id="demo-3"))
        await asyncio.sleep(0.35)
        stream.feed(ToolResultEvent(
            name="edit_file", call_id="demo-3",
            output="Replaced 1 occurrence(s) in openx/services/streaming.py\n"
                   "--- a/openx/services/streaming.py\n"
                   "+++ b/openx/services/streaming.py\n"
                   "@@ -1157,3 +1157,4 @@ def _build_renderable(self):\n"
                   "     def _build_renderable(self):\n"
                   "-        return Group(*parts)\n"
                   "+        # deck 在 spinner 之上\n"
                   "+        return Group(*parts)\n"))
        # 计划面板推进一格（演示"下一拍就反映变化"）
        todos[1]["status"] = "completed"
        todos[2]["status"] = "in_progress"
        todos[2]["activeForm"] = "补测试与文档"
        for chunk in (
            "## 结论\n\n",
            "全屏实现把「折叠」从**状态机**降级成**控件属性**：\n\n",
            "```python\nCollapsible(body, title='Thought for 3s', collapsed=True)\n```\n\n",
            "剩下的成本都在迁移，而不在这个功能本身。",
        ):
            stream.feed(chunk)
            await asyncio.sleep(0.2)
        stream.done()
        # 收尾：计划全部完成 → 面板折叠成单行汇总
        for item in todos:
            item["status"] = "completed"
        # 演示"点开看"的等价状态：默认折叠的 thinking 块在此展开
        thinking = list(self.query(ThinkingBlock))
        if thinking:
            thinking[0].collapsed = False
        # 演示舰队导航：切进子代理 1 的详情看一眼再回主回答（Ctrl+O 的真实
        # 路径——演示即管线的自检，不另造一条仿造路径）
        self.action_fleet_cycle()
        await asyncio.sleep(2.0)
        self.action_fleet_select(0)

    def _console_stub(self) -> Any:
        """演示用的最小 console 存根。

        ``TuiStream`` 只用到 ``_input_queue``；``mode`` / 两个 token 视图是
        输入框第 4 行的数据面（``refresh_prompt_status`` 读它们）——给上假值
        是为了让演示里那一行与真实会话长得一样（``auto · 1.2k in · 3.4k out``），
        而不是四行框配一行空白。
        """
        from types import SimpleNamespace

        return SimpleNamespace(
            _input_queue=[],
            mode="auto",
            _input_tokens_view=1234,
            _output_tokens_view=3456,
        )


class _DemoFleet:
    """演示用舰队：形状与 ``FleetMonitor.snapshot()`` 逐键一致（含 ``lines``）。"""

    _SEEDS = (
        {"id": 1, "label": "explore streaming", "status": "running",
         "tools_count": 3, "elapsed": 4.2,
         "last_tool": "read_file(services/streaming.py)",
         "lines": [
             "[dim]● read_file[/dim][dim](file_path=services/streaming.py)[/dim]",
             "[dim]  ⎿  [/]1 2200 行 / 逐行固化水印 / _ResizeAwareLive",
             "[dim]● grep[/dim][dim](pattern=_commit_watermark)[/dim]",
         ],
         "pending": "正在核对 deck 预算与视口裁剪…"},
        {"id": 2, "label": "review docs", "status": "done",
         "tools_count": 5, "elapsed": 9.1, "last_tool": "",
         "lines": ["[dim]● read_file[/dim][dim](docs/subsystems/tui.md)[/dim]",
                   "文档与实现一致，Decks 一节需补按键说明。"],
         "pending": ""},
    )

    def __init__(self) -> None:
        self.reset()

    def snapshot(self) -> list[dict]:
        return [dict(view) for view in self._views]

    def reset(self) -> None:
        """演示里的"新一轮"= 回到初始两条（生产侧是清空）。"""
        self._views = [dict(view) for view in self._SEEDS]


class _DemoEdit:
    """演示用的 ``edit_file`` 预览桩：只实现 ``preview_diff``。

    形状与 ``tools/file_tools.py::EditFileTool.preview_diff`` 一致
    （``(path, old, new)``）——演示因此能画出真实的三色 diff，而不是造一条
    仿造渲染路径。
    """

    def preview_diff(self, args: dict) -> Any:
        path = str(args.get("file_path") or "services/streaming.py")
        old = "    def _build_renderable(self):\n        return Group(*parts)\n"
        new = ("    def _build_renderable(self):\n"
               "        # deck 在 spinner 之上，隔 1 空行\n"
               "        return Group(*parts)\n")
        return (path, old, new)


def _demo_tool_lookup(name: str) -> Any:
    """演示用的工具查找：只有 ``edit_file`` 有变更预览。"""
    return _DemoEdit() if name == "edit_file" else None


class _DemoPanels:
    """演示用插件面板收集器：形状与 ``UiPanelCollector.panels()`` 一致。"""

    def __init__(self) -> None:
        self._frame = 0

    def panels(self) -> list[tuple[str, str, list[str]]]:
        self._frame += 1
        return [("pet", "demo-pet",
                 [f"[dim](^_^)[/dim] [bold]demo-pet[/bold]"
                  f" · 第 {self._frame} 帧"])]


async def run_tui(agent: Any, console: Any) -> None:
    """``--tui`` 入口：app 与既有 REPL 协程在同一 loop 内并发。

    任一先结束就收掉另一个：REPL 里 ``/quit`` 或 EOF → 关 app；用户在 TUI
    里 Ctrl+Q → ``ask()`` 拿到 ``None`` → REPL 走既有的 EOF 退出路径。

    REPL task 必须带着 ``active_app`` 上下文出生：Textual 的 ``push_screen``
    → 屏 ``compose`` 依赖这个 ContextVar（``Widget.app`` 在控件尚未挂上父
    节点时靠它兜底）。``run_tui`` 自身在 ``app._context()`` 之外运行，裸
    ``create_task`` 出生的 REPL 及其后代 task（工具执行栈里的弹窗调用都
    在其中）没有它——弹窗一开就在 compose 的 ``Vertical.__enter__`` 处
    ``NoActiveAppError``。测试没抓到是因为 ``run_test`` 的测试体本身跑在
    上下文里。
    """
    from ..app.cli.interactive import run_interactive

    app = OpenXTui()
    console.attach_tui(app)
    app_task = asyncio.create_task(app.run_async(), name="openx-tui")
    try:
        spawn_ctx = app._context()
    except AttributeError:  # pragma: no cover - 防御 textual 版本变动
        spawn_ctx = contextlib.nullcontext()
    with spawn_ctx:
        repl_task = asyncio.create_task(run_interactive(agent, console),
                                        name="openx-repl")
    try:
        await asyncio.wait({app_task, repl_task},
                           return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in (repl_task, app_task):
            if not task.done():
                with contextlib.suppress(Exception):
                    app.exit()
                task.cancel()
        await asyncio.gather(repl_task, app_task, return_exceptions=True)
        console.detach_tui()


__all__ = ["OpenXTui", "run_tui"]
