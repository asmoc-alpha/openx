"""旧回合的静态承载：把「已经结束的内容」从 widget 树里换成 Rich 行。

**为什么存在**（性能事实，不是审美）

Textual 每次滚动都走 ``Compositor.reflow_visible``（只排可见控件），但它同时把
``_full_map_invalidated`` 置真；紧接着一次 ``_set_dirty → self.size →
find_widget`` 就会把**整棵控件树**重新排一遍版（``_arrange_root``，逐 widget
递归，几十微秒一个）。于是"滚动一步"的成本 ∝ 转录里的 widget **总数**，而
转录每回合要长出约 18 个（``Collapsible`` 一块就是 4 个：Collapsible + 标题
+ Contents 容器 + 正文 Static）。用 ``run_test(120×40)`` 直接给
``Compositor._arrange_root`` 计时，每步滚动恰好触发 2 次 arrange：

| 回合 | 转录 widget 数 | 每步滚动排版 |
|---|---|---|
| 5    | 113            | 0.8 ms       |
| 20   | 383            | 2.5 ms       |
| 60   | 1103           | 6.4 ms       |
| 120  | 2183           | 22.0 ms      |

不封顶就只会一直变慢。这里做的是**封顶而不丢内容**：已结束的回合一旦落到
"活窗口"之外，就连同折叠态一起冻成 :class:`FrozenChunk`（默认一段 32 个控件
≈ 2 回合，承载成 **1 个** widget）。历史照旧可见、照旧能滚到，只是旧块从
"真控件"变成"同一份 Rich 行"。

**取舍（用户拍板）**：冻结块里的展开/收起靠**鼠标点**（点哪一行就切那一条，
行号来自渲染时量出的行表 :attr:`FrozenChunk.rowmap`），不再支持 Tab 聚焦 +
Enter——那是真控件才有的东西。``Ctrl+R`` / ``Ctrl+T`` 仍然覆盖到这里
（:meth:`FrozenChunk.expand_all`）。

**视觉必须与活块逐列一致**，否则滚过窗口边界时会看到内容"跳一格"：
标题前缀 ``▶``/``▼`` + 1 空格（Textual ``Collapsible`` 的同款字形与次序），
标题左边 1 列、正文左边 1 列（``CollapsibleTitle`` 与 ``Contents`` 都是
``padding: 0 1``），条目之间 1 空行（活块的 ``margin: 0 0 1 0``）。
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional, Sequence

from rich.console import Console, Group
from rich.padding import Padding
from rich.text import Text
from textual import events
from textual.widgets import Static

from ..ui._style import USER_BANNER_BG

#: 折叠/展开字形：与 Textual ``Collapsible`` 的默认值同源（``▶`` / ``▼``）
COLLAPSED_GLYPH = "▶"
EXPANDED_GLYPH = "▼"
#: 标题左缩进（``CollapsibleTitle { padding: 0 1 }``）
_TITLE_PAD = 1
#: 正文左缩进（``Collapsible Contents { padding: 0 1 }``）
_BODY_PAD = 1


def _indent(renderable: Any, left: int) -> Any:
    """左侧缩进（活块的缩进来自容器 padding，折行续行同样带缩进）。"""
    if left <= 0:
        return renderable
    return Padding(renderable, (0, 0, 0, left), expand=False)


def _measure_console(width: int) -> Console:
    """量行数用的 Console：只关心宽度与折行，绝不写终端。"""
    return Console(
        file=io.StringIO(),
        width=max(1, int(width)),
        highlight=False,
        legacy_windows=False,
    )


class _Banner:
    """冻结版的用户横幅：**通栏**色块（每行都铺满到最后一列）。

    活横幅靠 CSS ``background`` + ``width: 100%`` 得到通栏色块；Rich 的
    ``Text(style="on <bg>")`` 只覆盖文字占的单元格，直接抄进冻结块会变成
    "一条到字尾就断掉的色带"。这里按渲染宽度补齐：先留 1 列左内距（与活块的
    ``padding: 0 1`` 对齐），再折行（长消息在窄屏上照旧折），每行都用空格填
    到最后一列，填入部分带同一个背景色。
    """

    def __init__(self, body: Text) -> None:
        self._body = body

    def __rich_console__(self, console: Console, options: Any) -> Any:
        width = max(1, int(options.max_width))
        style = f"on {USER_BANNER_BG}"
        # 折行宽度扣掉左右各 1 列内距；至少留 1 列，免得窄屏算出 0
        inner = console.render_lines(
            self._body, options.update(width=max(1, width - 2)), pad=False
        )
        for segments in inner:
            line = Text(style=style)
            line.append(" ")
            for segment in segments:
                line.append(segment.text, segment.style)
            fill = width - line.cell_len - 1
            if fill > 0:
                line.append(" " * fill)
            line.append(" ")
            yield line


def _line_count(renderable: Any, console: Console) -> int:
    """一个 renderable 在给定宽度下占几个终端行（至少 1）。"""
    try:
        return max(1, len(console.render_lines(renderable, pad=False)))
    except Exception:
        return 1   # 量不出来时按 1 行算：点击精度差一点，好过整块画不出来


@dataclass
class FrozenEntry:
    """一条冻结内容：要么是一整块原样保留的 Rich 对象，要么是个可折叠块。

    两种形态正好对应转录里的两类子控件：

    - ``title is None``：``RichEntry``（答案 Markdown / ``print`` 出来的一行）
      ——``renderable`` 原样保留，冻结**不影响重折行**（Markdown 不重排）；
    - ``title`` 非空：thinking / 工具块 / 聚合块——标题 + 正文行，折叠态跟着
      一起带走，外观与活块逐列一致。
    """

    #: ``"entry"`` / ``"thinking"`` / ``"tool"`` / ``"group"``（诊断与测试用）
    kind: str = "entry"
    #: ``kind == "entry"``：原样保留的 Rich renderable
    renderable: Any = None
    #: 块标题（已是 ``Text``：含加粗名字 + dim 摘要）
    title: Optional[Text] = None
    #: 块正文行（与活块 ``_body_rows()`` 同一份 Text）
    body: Sequence[Text] = field(default_factory=tuple)
    #: 折叠态（``title is None`` 的条目忽略它）
    collapsed: bool = False
    #: 条目前的空行数（活块的 ``margin-top``；用户横幅是 1，其余是 0）。
    #: 不带上它的话冻结会凭空少一行——内容整体上移一格。
    margin_top: int = 0

    @property
    def collapsible(self) -> bool:
        return self.title is not None

    def toggle(self) -> bool:
        """切换折叠态。返回**是否发生了变化**（非块永远不变）。"""
        if self.title is None:
            return False
        self.collapsed = not self.collapsed
        return True

    def lines(self) -> list[Any]:
        """本条内容渲染成的一组 Rich 对象（每项自己负责折行）。

        缩进一律交给 :class:`rich.padding.Padding`，**不**用 ``Text.pad_left``：
        后者只缩进文本的第一行，而活块的缩进是容器 padding——折行的续行同样
        带缩进。用 pad_left 的话，一条折行正文的全屏冻结版会"第 2 行起顶到
        左沿"，与冻结前差一列（实测 diff 出来的第一处不一致就是它）。
        """
        if self.kind == "banner":
            # 通栏横幅：没有任何缩进（色块从第 0 列开始），自带背景色
            return [_Banner(self.renderable)] if self.renderable is not None else []
        if self.title is None:
            return [self.renderable] if self.renderable is not None else []
        glyph = COLLAPSED_GLYPH if self.collapsed else EXPANDED_GLYPH
        out: list[Any] = [
            _indent(Text.assemble(glyph, " ", self.title), _TITLE_PAD),
        ]
        if self.collapsed or not self.body:
            return out
        out.append(_indent(Text("\n").join(self.body), _BODY_PAD))
        return out


class FrozenChunk(Static):
    """一段冻结内容（多个 :class:`FrozenEntry`）——**一个** widget，不再是几十个。

    三个承重细节：

    1. **行表与渲染同源**：``_rebuild()`` 一边拼 renderable，一边把"每个终端行
       属于第几条 entry"记进 :attr:`rowmap`。点击靠它（``event.y`` 是控件内
       行号），没有它就只能瞎猜。
    2. **宽度变了必须重建**：行表是按当前宽度量出来的，``on_resize`` 里宽度一
       变就重算——否则折行数变了，点击会切错条目。
    3. **不可聚焦**（同转录容器与 deck）：点旧块是为了展开它，不是为了把焦点
       从输入行带走。
    """

    can_focus = False

    def __init__(self, entries: Iterable[FrozenEntry], **kwargs: Any) -> None:
        super().__init__(Text(""), **kwargs)
        self._entries: list[FrozenEntry] = list(entries)
        self._rowmap: list[int] = []
        self._measured_width = 0

    # ── 读（测试与诊断）─────────────────────────────────────────

    @property
    def entries(self) -> list[FrozenEntry]:
        return list(self._entries)

    @property
    def rowmap(self) -> list[int]:
        """每个终端行 → entry 下标（``-1`` = 条目之间的空行）。"""
        return list(self._rowmap)

    @property
    def any_collapsed(self) -> bool:
        return any(e.collapsed for e in self._entries if e.collapsible)

    def plain_text(self) -> str:
        """冻结内容的纯文本（测试断言"历史没丢"用）。

        ``Console.render_lines`` 给的是 **Segment 列表**（不是 ``Text``），所以
        这里按段拼字符串——直接取 ``line.text`` 会 AttributeError，被兜底成
        ``str(renderable)``，看起来"文本丢了"，其实只是量错了。
        """
        console = _measure_console(self._width())
        rows: list[str] = []
        for entry in self._entries:
            for renderable in entry.lines():
                if isinstance(renderable, Text):
                    rows.append(renderable.plain)
                    continue
                try:
                    rendered = console.render_lines(renderable, pad=False)
                except Exception:
                    rows.append(str(renderable))
                    continue
                rows.extend(
                    "".join(segment.text for segment in line) for line in rendered
                )
        return "\n".join(rows)

    # ── 生命周期 ────────────────────────────────────────────────

    def on_mount(self) -> None:
        self._rebuild()

    def on_resize(self) -> None:
        # 只有宽度变了才作废行表（高度变化是本控件自己长出来的，与行表无关）
        if self.size.width != self._measured_width:
            self._rebuild()

    # ── 折叠 ────────────────────────────────────────────────────

    def expand_all(self, expand: bool) -> bool:
        """全部展开/收起（``Ctrl+T`` / ``Ctrl+R`` 的冻结侧）。返回是否变化。"""
        changed = False
        for entry in self._entries:
            if not entry.collapsible or entry.collapsed == (not expand):
                continue
            entry.collapsed = not expand
            changed = True
        if changed:
            self._rebuild()
        return changed

    def toggle_thinking(self, expand: Optional[bool] = None) -> bool:
        """只切推理块（``Ctrl+R`` 的冻结侧）。

        ``expand=None`` → 各条**各自取反**（与活块的 ``Ctrl+R`` 逐字同义：
        ``block.collapsed = not block.collapsed``）；``expand`` 给定时以其
        为准（``True`` = 全部展开）。
        """
        changed = False
        for entry in self._entries:
            if entry.kind != "thinking":
                continue
            target = (not entry.collapsed) if expand is None else (not expand)
            if entry.collapsed == target:
                continue
            entry.collapsed = target
            changed = True
        if changed:
            self._rebuild()
        return changed

    def on_click(self, event: events.Click) -> None:
        """点某一条 → 切换它的折叠态（行号 → entry，靠 :attr:`rowmap`）。"""
        index = int(event.y)
        if not 0 <= index < len(self._rowmap):
            return
        target = self._rowmap[index]
        if target < 0:
            return
        if self._entries[target].toggle():
            self._rebuild()

    # ── 渲染 ────────────────────────────────────────────────────

    def _width(self) -> int:
        width = self.size.width
        if width > 0:
            return width
        try:
            return max(1, self.app.size.width)
        except Exception:
            return 80

    def _rebuild(self) -> None:
        width = self._width()
        self._measured_width = self.size.width
        console = _measure_console(width)
        renderables: list[Any] = []
        rowmap: list[int] = []
        for index, entry in enumerate(self._entries):
            # 条目**前**的间距（活块的 ``margin-top``：只有用户横幅有）
            for _ in range(max(0, entry.margin_top)):
                renderables.append(Text(""))
                rowmap.append(-1)
            for renderable in entry.lines():
                renderables.append(renderable)
                rowmap.extend([index] * _line_count(renderable, console))
            # 条目之间恒隔 1 空行：活块靠 CSS ``margin: 0 0 1 0``，静态行只能
            # 自己补——不补的话滚过窗口边界会"少一行"，整段内容往上跳。
            renderables.append(Text(""))
            rowmap.append(-1)
        self._rowmap = rowmap
        self.update(Group(*renderables) if renderables else Text(""))


def entries_from(children: Sequence[Any]) -> list[FrozenEntry]:
    """子控件序列 → 冻结条目（认不出 ``freeze_entry`` 的直接跳过）。

    冻结只由 app 在"已结束回合"的边界上发起，本函数不做任何回合判定——它只
    负责把 widget 的当前样子抄成 Rich 行。
    """
    entries: list[FrozenEntry] = []
    for child in children:
        maker = getattr(child, "freeze_entry", None)
        if maker is None:
            continue
        try:
            entry = maker()
        except Exception:
            continue   # 冻结是优化：任何一块抄不下来都不该把转录搞坏
        if entry is not None:
            entries.append(entry)
    return entries


__all__ = [
    "COLLAPSED_GLYPH",
    "EXPANDED_GLYPH",
    "FrozenChunk",
    "FrozenEntry",
    "entries_from",
]
