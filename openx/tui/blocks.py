"""可折叠块：thinking / 工具调用的 widget 形态。

行内实现里"折叠"是一个人肉状态机（``_reasoning_expanded`` /
``_tools_expanded`` + Ctrl+R / Ctrl+T + 未固化窗口），因为 scrollback 里的
行不可重写。全屏实现里这件事由 :class:`textual.widgets.Collapsible` 承担：

- **默认折叠** = ``collapsed=True``（``ToolBlock`` 对**带变更预览的文本操作**
  例外：默认展开，见其类 docstring）；
- **点击展开** = 标题栏的 ``CollapsibleTitle`` 自带 ``_on_click`` → post
  ``Toggle``（Textual 8.2.8 实测，见 ``tests/tui/test_spike.py``）；
- **键盘** = 标题栏聚焦后 Enter（``CollapsibleTitle.BINDINGS`` 自带），
  Tab / Shift+Tab 在块间移动焦点（Textual 默认走焦点链）。

这正是"全屏更容易"的那部分：用户最初的需求（thinking 默认折叠、点开可看）
在这里只是构造参数，不再需要任何视口预算或光标算术。

数据与视图的分工沿用行内纪律：正文 **绝不进 Markdown 重排**的规则对
thinking 仍然成立（围栏/反引号会被 markdown 重排乱）——thinking 用纯
``Text`` + dim，答案才走 ``Markdown``（且先经 ``render_math`` 做 LaTeX →
Unicode 近似，与行内逐字一致）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Optional

from rich.markdown import Markdown
from rich.text import Text
from textual.widgets import Collapsible, Static

from ..ui._diff import (
    DIFF_DEFAULT_LINES,
    TEXT_OP_TOOLS,
    colorized_output_lines,
    text_op_lines,
)
from ..ui._helpers import fmt_duration, group_summary
from ..ui._math_text import render_math
from ..ui._style import (
    ACCENT,
    ACCENT_BOLD,
    DIM,
    ERROR_STYLE,
    GUTTER,
    MARK_INFO,
    MARK_PENDING,
    SUCCESS_STYLE,
    USER_BANNER_BG,
    USER_BANNER_TEXT,
    spin_glyph,
)
from .frozen import FrozenEntry

#: thinking 正文的样式：纯 dim 文本（行内实现同款）
THINKING_STYLE = DIM
#: 折叠时标题栏右侧的操作提示（Textual 用 ▸/▼ 表示折叠态，此处补语义）
BODY_CLASS = "block-body"


def _as_text(value: Any) -> Text:
    """标题值 → ``Text``（冻结用）。

    活块的标题两种形态都有：``ToolBlock`` 一直给 ``Text``（模型参数里的
    ``[/]`` 不许被当 markup 解析），``ThinkingBlock`` 给的是普通字符串。
    冻结行必须落在同一个类型上——所以这里只做"字面转换"，绝不
    ``from_markup``：``summary`` 一类是模型给的内容，解析它迟早会炸。
    """
    return value if isinstance(value, Text) else Text(str(value))


def markdown_answer(text: str, theme: str = "monokai") -> Markdown:
    """答案文本 → Rich Markdown（先做数学记号转换，与行内一致）。

    ``theme`` 由调用方从 ``config.syntax_theme`` 取（``app.syntax_theme``）：
    代码块配色必须与行内转录、``openx serve`` 三处同源，硬编码一个主题会让
    同一次会话在两个界面里看到两种高亮。默认值仅保住"直接构造"的调用点。
    """
    return Markdown(render_math(text), code_theme=theme)


class ThinkingBlock(Collapsible):
    """推理块：默认折叠，标题栏点击展开。

    ``feed()`` 追加 token、``freeze()`` 冻结耗时并改标题——对应行内实现里
    ``_reasoning_buffer`` 增长 → 首个非推理 chunk 到来即冻结成
    ``● Thought for Ns``。区别是这里**冻结后仍可折叠**（widget 树可重渲），
    行内实现冻结即固化进 scrollback、此后 Ctrl+R 永久失效。
    """

    def __init__(self, *, collapsed: bool = True, **kwargs) -> None:
        super().__init__(
            Static(Text("", style=THINKING_STYLE), classes=BODY_CLASS),
            title=Text(f"{MARK_PENDING} Thinking…"),
            collapsed=collapsed,
            classes="thinking-block",
            **kwargs,
        )
        self._buffer = ""
        self._frozen = False

    # ── 数据 ────────────────────────────────────────────────────
    @property
    def text(self) -> str:
        return self._buffer

    @property
    def frozen(self) -> bool:
        return self._frozen

    @property
    def body(self) -> Static:
        return self.query_one(f".{BODY_CLASS}", Static)

    def _body_or_none(self) -> Optional[Static]:
        """正文 widget；尚未挂载（mount 是异步的）时返 None。

        流式喂 token 与 mount 之间本来就没有顺序保证（流式管线的
        ``feed()`` 来自网络事件、mount 来自消息队列），所以写入必须容忍
        "体还没长出来"——``on_mount`` 会把缓冲补写一次。
        """
        found = list(self.query(f".{BODY_CLASS}"))
        return found[0] if found else None

    def on_mount(self) -> None:
        self._sync_body()

    def _body_rows(self) -> list[Text]:
        """正文行（活块与冻结块**同一份**）。

        纯文本 + dim：**绝不**过 Markdown（围栏/反引号会被重排乱）。
        """
        return [Text(self._buffer.rstrip("\n"), style=THINKING_STYLE)]

    def _sync_body(self) -> None:
        body = self._body_or_none()
        if body is not None:
            body.update(Text("\n").join(self._body_rows()))

    def feed(self, token: str) -> None:
        """追加推理 token（幂等安全：空串直接忽略）。"""
        if not token:
            return
        self._buffer += token
        self._sync_body()

    def freeze(self, elapsed: float) -> None:
        """推理阶段结束：标题改为 ``● Thought for Ns``（静态，不带滴答计时）。"""
        self._frozen = True
        self.title = Text(f"{MARK_INFO} Thought for {fmt_duration(elapsed)}")

    def freeze_entry(self) -> FrozenEntry:
        """→ 冻结条目（转录封顶时用，见 ``openx/tui/frozen.py``）。"""
        return FrozenEntry(
            kind="thinking",
            title=_as_text(self.title),
            body=self._body_rows() if self._buffer else [],
            collapsed=self.collapsed,
        )


class ToolBlock(Collapsible):
    """工具调用块：标题 = 状态点 + 名字(+摘要)，体 = 结果正文。

    状态语义沿用行内实现的三态：running（dim）/ done（绿）/ error（红）。

    **默认态按内容分两种**（别处不再各判一次，构造期一次决议）：

    - **普通工具**：默认折叠。长输出（测试日志、grep 结果）在行内实现里靠
      "折叠 3 行 + ctrl+t"省屏，这里由 Collapsible 直接承载。
    - **文本操作**（带变更预览 ``diff`` 的 ``edit_file`` / ``write_file``）：
      **默认展开**。变更本身就是用户要看的东西——先折叠成一行标题、再让人
      按一次键才看得见改了哪几行，是把"看 diff"当成额外操作。行内转录对位
      地默认展开 :data:`~openx.ui._diff.DIFF_DEFAULT_LINES` 行（同一个数）。
    - 显式传 ``collapsed=`` 时以调用方为准；``ToolGroupBlock`` 自己钉死折叠。
    - **出错不自动收起**：已展开的块突然折起来会把失败原因藏掉（失败时正文
      整段红，那个 diff 反而不展示——预览是执行前探测的，见 ``_body_rows``）。

    结果正文分三层着色（语义判定来自 ``ui/_diff.py``，与行内同一份）：

    1. 文本操作且有变更预览（``diff`` 三元组）→ ``⎿ +A −D`` 统计行 + 按扩展名
       做语言高亮的 diff（绿增/红删/头行 dim），**不再回显原始输出**——否则
       diff 在屏上出现两遍；
    2. 其余工具的原始输出 → 逐行原样；``edit_file`` / ``write_file`` 的输出
       里那段 unified diff 按 diff 语义着色（``+`` 绿、``-`` 红、``@@`` dim）；
    3. 出错 → 整段红，且**绝不展示预览的 diff**：预览是执行前探测的，操作失败
       意味着那个变更并未发生（同行内 ``_text_op_body`` 的纪律）。
    """

    #: 正文最多展开多少行（超出折成一行 dim 提示）。行内折叠是 3 行 + ctrl+t；
    #: 这里整块可折叠，正文可以给得更宽，但仍要挡住"工具吐了 5000 行"。
    #: 与 diff 默认额度同值同源（``DIFF_DEFAULT_LINES``）：同一个变更在行内与
    #: 全屏默认能看多少行只能有一个答案。
    MAX_BODY_LINES = DIFF_DEFAULT_LINES

    def __init__(self, name: str, summary: str = "", *,
                 diff: Optional[tuple[str, str, str]] = None,
                 collapsed: Optional[bool] = None, **kwargs) -> None:
        # 注意：不能叫 ``self.name``——``Widget.name`` 是 Textual 的
        # reactive，在 super().__init__() 之前赋值会炸、之后赋值会覆盖
        # 控件自身的名字语义。工具名单独放 ``tool_name``。
        self.tool_name = name
        self.summary = summary
        #: 变更预览 ``(path, old, new)``；None = 非文本操作 / 探测失败
        self.diff = diff
        self._output = ""
        # 默认态在构造期一次决议（见类 docstring）：有变更预览 = 文本操作
        # = 默认展开；显式 collapsed= 优先。
        if collapsed is None:
            collapsed = diff is None
        super().__init__(
            Static(Text("  running…", style=DIM), classes=BODY_CLASS),
            title=self._make_title("running"),
            collapsed=collapsed,
            classes="tool-block",
            **kwargs,
        )
        self._status = "running"

    @property
    def status(self) -> str:
        return self._status

    @property
    def is_text_op(self) -> bool:
        """有变更预览的文本操作——**完成且未出错**时正文按 diff 渲染。

        注意 running 记录也可能 ``is_text_op`` 为真（预览在 ToolStart 就探到
        了），但正文不渲染它——见 :meth:`_body_rows` 的 running 分支。
        """
        return self.diff is not None and self._status != "error"

    @property
    def body(self) -> Static:
        return self.query_one(f".{BODY_CLASS}", Static)

    def _body_or_none(self) -> Optional[Static]:
        found = list(self.query(f".{BODY_CLASS}"))
        return found[0] if found else None

    def on_mount(self) -> None:
        self._sync_body()

    def _body_rows(self) -> list[Text]:
        """正文行（``Text`` 列表）——分三层，见类 docstring。

        running 分支在**最前**：变更预览是 ToolStart（执行**前**）探测的，
        此刻变更还没发生。行内 ``_tool_renderables`` 对 running 记录同样早
        返回（只出 ``⎿ Running…`` 行、不出 diff）——默认展开后这条纪律更不
        能松：把"尚未发生的变更"摆在屏上，与失败后"绝不展示未发生的 diff"
        是同一条纪律的两面。结果到达（``set_result``）才换成真 diff。
        """
        if self._status == "running":
            return [Text("  running…", style=DIM)]
        if self._status == "error":
            text = self._output or "(no output)"
            return [Text(text, style=ERROR_STYLE)]
        if self.is_text_op:
            return text_op_lines(self.diff, max_lines=self.MAX_BODY_LINES)
        if not self._output:
            return [Text("(no output)")]
        return colorized_output_lines(
            self._output,
            is_edit=self.tool_name in TEXT_OP_TOOLS,
            limit=self.MAX_BODY_LINES,
        )

    def _sync_body(self) -> None:
        body = self._body_or_none()
        if body is None:
            return
        rows = self._body_rows()
        # **必须仍是单个 ``Text``**：``body.visual.plain`` 是既有测试的断言面，
        # 而 ``Group`` 没有 ``.plain``。多行 + spans 一样能着色。
        body.update(Text("\n").join(rows))

    def _make_title(self, status: str) -> Text:
        # 不能叫 ``_title``：``Collapsible`` 自己持有 ``self._title``
        # （标题栏 widget 引用），同名方法会被它覆盖成控件对象。
        #
        # **必须返回 ``Text`` 而非 str**：Textual 把 str 标题当自己的
        # markup 解析，``summary`` 是模型给的参数（``grep -o '[/]'`` 现实
        # 中就会来），裸插会让 ``[/]`` 直接 MarkupError 炸掉整块——同行内
        # ``_tool_renderables`` 对 summary 一律 escape 的纪律。``Text``
        # 顺带把"名字加粗、摘要 dim"的层次带进标题栏。
        dot = {"running": MARK_PENDING, "done": MARK_INFO, "error": "✕"}
        text = Text()
        text.append(f"{dot.get(status, MARK_PENDING)} ", style={
            "running": DIM, "done": SUCCESS_STYLE, "error": ERROR_STYLE,
        }.get(status, DIM))
        text.append(self.tool_name, style="bold")
        if self.summary:
            text.append(f" ({self.summary})", style=DIM)
        return text

    def set_result(self, output: str, *, is_error: bool = False) -> None:
        """落结果：改状态点 + 正文。

        **不碰 ``collapsed``**：默认展开的文本操作块在失败时也不自动收起——
        折起来会把失败原因藏掉，"展开/折叠"是用户的决定而不是失败的结果。
        """
        self._status = "error" if is_error else "done"
        self._output = (output or "").rstrip("\n")
        self.title = self._make_title(self._status)
        self._sync_body()

    def freeze_entry(self) -> FrozenEntry:
        """→ 冻结条目（转录封顶时用，见 ``openx/tui/frozen.py``）。

        标题与正文都直接复用活块那一份（``_make_title`` / ``_body_rows``）：
        三态配色、彩色 diff、截断额度全在同一个函数里，冻结后看到的东西与
        冻结前逐列一致。
        """
        return FrozenEntry(
            kind="tool",
            title=_as_text(self.title),
            body=self._body_rows(),
            collapsed=self.collapsed,
        )


@dataclass
class GroupRecord:
    """聚合块里一条成员调用的展示数据（名字 + 参数摘要 + 结果）。

    折入时从 ``ToolFinished`` 事件与已挂块读取——不碰 ``ToolBlock`` 的
    私有面。``output`` 只做展开态的预览（截断在渲染层），不是审计记录。
    """

    name: str
    summary: str = ""
    output: str = ""


class ToolGroupBlock(Collapsible):
    """连续可聚合调用的折叠摘要块（行内 ``_group_renderables`` 的全屏对位）。

    行内把一段连续的只读探查 / shell 调用折成一行 dim 摘要（"Read 2
    files, ran 3 commands"），且固化进 scrollback 后不可再展开；全屏的
    widget 树可以随时重渲，所以这里是一个 **Collapsible**：

    - 标题（默认折叠）= 状态点 + 共享 ``group_summary`` 的那句摘要——
      措辞与行内同源（``ui/_helpers.GROUP_PHRASES``），两个界面念出来
      只能是同一句话；
    - 正文（点开 / Ctrl+T）= 逐条明细：``● 名字 (参数摘要)`` 头行 +
      ``⎿`` 结果预览（每条 ``PREVIEW_LINES`` 行，超出行数折成
      ``… +N lines``——同 ``colorized_output_lines`` 的截断语义）。

    成员经 :meth:`absorb` 分批折入（先 2 条起折，后续每完成一条折一条，
    计数随涨）——运行中的调用绝不入组，它的块还在线上转着。
    """

    #: 展开态每条成员的结果预览行数（行内 ``_RESULT_MAX_LINES`` 同款）
    PREVIEW_LINES = 3

    def __init__(self, records: list[GroupRecord], **kwargs) -> None:
        self._records: list[GroupRecord] = list(records)
        super().__init__(
            Static(Text("", style=DIM), classes=BODY_CLASS),
            title=self._make_title(),
            collapsed=True,
            classes="tool-block",
            **kwargs,
        )

    @property
    def records(self) -> list[GroupRecord]:
        return list(self._records)

    @property
    def body(self) -> Static:
        return self.query_one(f".{BODY_CLASS}", Static)

    def _body_or_none(self) -> Optional[Static]:
        found = list(self.query(f".{BODY_CLASS}"))
        return found[0] if found else None

    def on_mount(self) -> None:
        self._sync_body()

    def absorb(self, records: list[GroupRecord]) -> None:
        """追加一批成员记录并重渲（组已在线、后续调用完成时折入）。"""
        if not records:
            return
        self._records.extend(records)
        self.title = self._make_title()
        self._sync_body()

    def _make_title(self) -> Text:
        # ``Text`` 而非 str：标题含模型给的参数摘要，str 会被 Textual 当
        # markup 解析（``[/]`` 即炸）——同 ``ToolBlock._make_title`` 纪律。
        return Text.assemble(
            (f"{MARK_INFO} ", SUCCESS_STYLE),
            (group_summary(r.name for r in self._records), DIM),
        )

    def _sync_body(self) -> None:
        body = self._body_or_none()
        if body is None:
            return
        rows = self._body_rows()
        body.update(Text("\n").join(rows) if rows else Text(""))

    def _body_rows(self) -> list[Text]:
        """展开态明细行：每条成员 = 头行 + ⎿ 结果预览（截断）。"""
        rows: list[Text] = []
        for i, rec in enumerate(self._records):
            if i:
                rows.append(Text(""))  # 成员间空行，与逐条块同距
            head = Text()
            head.append(f"{MARK_INFO} ", style=SUCCESS_STYLE)
            head.append(rec.name, style="bold")
            if rec.summary:
                head.append(f" ({rec.summary})", style=DIM)
            rows.append(head)
            output = (rec.output or "").rstrip("\n")
            if not output:
                rows.append(Text(f"  {GUTTER}  (No output)", style=DIM))
                continue
            for j, ln in enumerate(colorized_output_lines(
                    output, limit=self.PREVIEW_LINES)):
                prefix = f"  {GUTTER}  " if j == 0 else "     "
                rows.append(Text.assemble((prefix, DIM), ln))
        return rows

    def freeze_entry(self) -> FrozenEntry:
        """→ 冻结条目（转录封顶时用，见 ``openx/tui/frozen.py``）。"""
        return FrozenEntry(
            kind="group",
            title=_as_text(self.title),
            body=self._body_rows(),
            collapsed=self.collapsed,
        )


class UserMessage(Static):
    """用户回合的横幅块：深石板底 + 暖白字 + bold cyan ``❯``。

    **这是行内 ``print_sent_message`` 的控件对位**，不是"再画一个差不多的
    块"：配色常量（``USER_BANNER_BG`` / ``USER_BANNER_TEXT``）、左标记字形、
    以及"正文一律字面追加"的纪律全部来自同一处 ``ui/_style.py`` /
    ``ui/_components/prompt.py``——两个界面里同一句话必须长成同一个样子。

    为什么在 TUI 侧重画而不是让 Rich ``Table`` 原样进 ``Static``：那条路
    的宽度取自 ``Console._terminal_width``（真终端列数），全屏界面下它与 app
    的实际宽度无关，色块会按旧宽铺开再被裁掉。这里由 Textual 给宽度，
    永远对。

    背景走控件 CSS（``background``）而不是 Rich 的行级 style：Textual 的
    ``Static`` 会让 Rich 的 ``on <color>`` 只覆盖文字所在单元格，而横幅要
    的是通栏色块。
    """

    # 背景走控件 CSS（``background``）而不是 Rich 的行级 style：Textual 的
    # ``Static`` 会让 Rich 的 ``on <color>`` 只覆盖文字所在单元格，而横幅要
    # 的是通栏色块。色值仍从 ``ui/_style.py`` 插值进来——**不复制字面量**，
    # 行内与全屏的横幅颜色只能有一个来源。
    DEFAULT_CSS = f"""
    UserMessage {{
        width: 100%;
        height: auto;
        background: {USER_BANNER_BG};
        padding: 0 1;
        margin: 1 0 1 0;
    }}
    """

    def __init__(self, text: str, **kwargs: Any) -> None:
        # 字面 append：用户输入可含 ``[x]`` 一类方括号，from_markup 会误当
        # 样式标签（轻则渲染错乱，重则 MarkupError）——与行内横幅同一条纪律。
        body = Text()
        body.append("❯ ", style=ACCENT_BOLD)
        body.append(text, style=USER_BANNER_TEXT)
        self._body = body
        super().__init__(body, classes="user-message", **kwargs)

    def freeze_entry(self) -> FrozenEntry:
        """→ 冻结条目（转录封顶时用，见 ``openx/tui/frozen.py``）。

        **横幅也要冻**：每回合一个横幅，不冻的话"冻结旧控件"只是把正文藏起
        来、横幅照样一回合长一个，控件数还是无界（实测 120 回合时 120 个
        横幅留在活窗口里）。冻结版由 ``_Banner`` 重画通栏色块——行内与全屏
        都用 ``USER_BANNER_BG`` 这一个来源；``margin_top=1`` 是活横幅 CSS 的
        ``margin: 1 0 1 0`` 上边那一行，带上它冻结前后才不多不少。
        """
        return FrozenEntry(kind="banner", renderable=self._body, margin_top=1)


class StatusLine(Static):
    """一行状态（转帧 + 标签 + 耗时），对应行内实现的 spinner 行。

    三个承重点：

    1. **转帧取绝对时钟**（``ui/_style.spin_glyph``）：状态行、Plan 面板的
       进行中项、Agents 面板的运行中子代理在同一屏上，各自算相位就会看到
       三根不同步的转针。
    2. **空闲即隐藏**（``display = False``）：空白的一行不该占掉视口——
       行内那边 spinner 门与 deck 门同为 ``not _done``，同一个意思。
    3. **可折叠**（``set_collapsed``）：Plan 面板在场时状态并进 Plan 头行的
       括号里（同一件事说两遍 + 白占一行，用户界面需求），本控件让位——
       但 ``_label`` / ``_t0`` **继续维护**：那一行括号里的文字与计时就是
       从这里读的（``busy_state``），折叠不是"没有状态"，只是"换个地方讲"。
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(Text(""), **kwargs)
        self._label: Optional[str] = None
        self._t0: float = 0.0
        #: 让位于 Plan 头行（True → 永不显示，也不白跑转帧）
        self._collapsed = False
        self.display = False   # 出厂即隐藏：空闲时连 1 行都不占

    def set_busy(self, label: Optional[str], *, started_at: float = 0.0) -> None:
        self._label = label
        self._t0 = started_at
        if not label:
            self.update(Text(""))
            self.display = False
            return
        self.display = not self._collapsed
        self._render_frame()

    def set_collapsed(self, collapsed: bool) -> bool:
        """让位/复位（Plan 头行是否已承载同一段状态）。返回**是否变化**。

        折叠期间 ``_label`` / ``_t0`` 照常更新：耗时要接着走，展开（计划
        消失、回合结束）时不能从一个错的起点重新计时。
        """
        if collapsed == self._collapsed:
            return False
        self._collapsed = collapsed
        if collapsed:
            self.display = False
        elif self._label:
            self.display = True
            self._render_frame()
        return True

    @property
    def busy_state(self) -> Optional[tuple[str, float]]:
        """``(标签, 已耗时)``；空闲 → ``None``。

        供 Plan 头行的括号段复用（``ui/_deck.status_paren``）——同一份状态、
        同一个起点，两处（独立成行 / 并进头行）说的是同一句话。
        """
        if not self._label:
            return None
        elapsed = max(0.0, time.monotonic() - self._t0) if self._t0 else 0.0
        return self._label, elapsed

    def _render_frame(self) -> None:
        """与行内 ``StreamingService._spinner_text`` 逐字同款的行文本。"""
        if not self._label or self._collapsed:
            return
        label, elapsed = self.busy_state
        text = Text()
        text.append(f"  {spin_glyph()} ", style=ACCENT)
        text.append(label)
        # "esc to interrupt" 常驻：思考与输出阶段都可打断，能力必须可见
        # （行内 v0.4.1 的定稿理由，两个界面同一句话）。
        text.append(f"  ({fmt_duration(elapsed)})  ·  esc to interrupt",
                    style=DIM)
        # 1 行 ≡ 1 终端行（同 deck 行几何）：贴边那一行进位时折行会把下面
        # 的框顶下去。
        text.no_wrap = True
        text.overflow = "ellipsis"
        self.update(text)


__all__ = [
    "THINKING_STYLE",
    "GroupRecord",
    "StatusLine",
    "ThinkingBlock",
    "ToolBlock",
    "ToolGroupBlock",
    "UserMessage",
    "markdown_answer",
]
