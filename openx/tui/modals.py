"""弹窗的 widget 形态：把"阻塞终端的 raw-mode 菜单"换成浮在转录上的屏幕。

行内实现的弹窗（``openx/ui/_components/dialogs.py``）靠 ``termios.setcbreak``
+ 裸 ``sys.stdout.write`` 读键定位光标。全屏界面里这套是**硬冲突**：stdin 归
Textual，屏幕也归 Textual，弹窗一开就是花屏。于是同样的三个问题改成
``ModalScreen``：

| 行内弹窗 | 这里 | 取消语义（fail-closed） |
|---|---|---|
| 权限审批 ``ask_permission`` | :class:`ChoiceScreen` | ``(False, False)`` — 不运行 |
| 计划批准 ``confirm_plan`` | :class:`ChoiceScreen` | ``False`` — 不执行 |
| 提问 ``ask_user_question`` | :class:`ChoiceScreen` (+ :class:`TextScreen`) | ``""`` / ``[]`` — 未作答 |

**视觉 = 行内的开放式弹窗**（``_raw_select`` 菜单原样）：**无遮罩无卡片**——
screen 背景透明，转录在弹窗后面照常可见；内容通栏左对齐（padding 与转录一致），
像行内输出一样直接铺在屏幕底部：标题一行亮字 → 正文 → 裸 ``●`` 选项列
（选中行 ``●`` + 亮字，其余 dim）→ 尾部 ``(↑/↓ to choose, …)`` 提示行。
模态语义保留（挡住下方的输入行、Esc 取消），但没有任何"对话框"的盒子——
行内用户伸手即可用的肌肉记忆原样生效。

设计上只有**两个**控件：一个选择屏、一个文本屏。三种弹窗的差异全部是数据
（标题 / 正文 renderable / 选项表）——加第四种弹窗不该需要写第三个屏。

键位沿用行内肌肉记忆：``↑``/``↓`` 移动、``Enter`` 确认、``Esc`` 取消。
多选额外用 ``space`` 勾选。取消值一律取"最保守的那个"：权限拒绝、计划不执行、
提问算未作答——弹窗被意外关掉绝不该变成一次隐式授权。
"""

from __future__ import annotations

import contextlib
from typing import Any, ClassVar, Optional

from rich.markdown import Markdown
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from ..ui._style import DIM
from ..ui._tool_preview import preview_text
from .prompt import PromptEditor

#: 多选时的勾选标记（与单选的高亮区分：勾是"选中了"，高亮是"光标在这"）
_CHECKED = "✓"
_UNCHECKED = "·"
_OTHER = "__other__"
_OTHER_LABEL = "Other (type your own)"

#: 选项表的行数上限（与 CSS 的 ``max-height: 14`` 同值——`_fit` 要用它算
#: 给标题+正文留多少行，两处必须是同一个数）
_OPTIONS_MAX_ROWS = 14
#: 提示行占的行数（1 行文本 + ``padding: 1 0 0 0`` 的 1 行上距）
_HINT_ROWS = 2
#: 内容可滚时补在提示行尾的按键提示（不可滚时不出现：没东西可滚还提示
#: 按键，只会让人怀疑自己按错了）
_SCROLL_HINT = " · PgUp/PgDn to scroll"


class _BodyScroll(VerticalScroll):
    """弹窗上方的滚动区（标题 + 正文）—— **不可聚焦**（同主转录）。

    正文常是超长 diff 预览，``ask_user`` 的问题更是**标题**（没有 body）：
    三十行的问题以前按"一行亮字标题"渲染，直接把选项顶到屏幕外，而且滚不
    动——标题不在任何滚动容器里。现在标题与正文同住这一个滚动区，选项表与
    提示行留在它外面，于是**选项永远可见**，问题再长也能滚。

    点击它（选段文字）不该把焦点从选项表抢走，否则 ``Enter`` 就不再确认、
    弹窗半死。关掉可聚焦性，点击只是无效操作，``Esc``/``Enter`` 照常落在屏
    与选项表上；滚轮按指针位置派发，不需要焦点，照旧能滚。
    """

    can_focus = False


class ChoiceScreen(ModalScreen[Any]):
    """选项屏：标题 + 可选正文 + 选项表。单选返回值，多选返回列表。

    ``options`` 是 ``(label, value)`` 序列；``value`` 原样返回（可以是
    tuple / bool / str —— 权限需要 ``(approved, remember)`` 这种复合值）。
    """

    #: space 勾选（只在多选屏有意义）。priority：``OptionList`` 不绑 space，
    #: 但 ``Screen`` 的普通绑定在焦点落在子控件时不会触发，故显式提权。
    #: ``PgUp``/``PgDn`` 同理提权：焦点在选项表上，翻页键必须落到标题+正文
    #: 那个滚动区（选项表自己只有 ≤5 行，没有可翻的东西）。
    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "cancel", "取消", show=False, priority=True),
        Binding("space", "toggle", "勾选", show=False, priority=True),
        Binding("pageup", "scroll_body(-1)", "内容上翻", show=False, priority=True),
        Binding("pagedown", "scroll_body(1)", "内容下翻", show=False, priority=True),
    ]

    def __init__(
        self,
        title: str,
        options: list[tuple[str, Any]],
        *,
        body: Optional[Any] = None,
        default_index: int = 0,
        cancel_value: Any = None,
        multi: bool = False,
        hint: str = "",
    ) -> None:
        super().__init__()
        self._title_text = title
        self._options = list(options)
        self._body = body
        self._default_index = max(0, min(default_index, len(self._options) - 1))
        self._cancel_value = cancel_value
        self._multi = multi
        self._hint = hint or (
            "(↑/↓ to choose, space to check, Enter to confirm, Esc to cancel)"
            if multi else "(↑/↓ to choose, Enter to confirm, Esc to cancel)"
        )
        self._checked: set[int] = set()
        self._labels = [label for label, _ in self._options]

    def compose(self) -> ComposeResult:
        # 行内菜单样式：标题一行亮字（非粗体大标题）、选项表裸列、
        # 尾部 "(↑/↓ to choose, …)" 提示行——没有边框卡片，没有底色块。
        with Vertical(id="modal-card"):
            # **标题也住进滚动区**：``ask_user`` 的问题是标题（没有 body），
            # 长问题以前既滚不动、又会把选项表顶出屏幕。滚动区之外的只有
            # 选项表与提示行——它们必须永远看得见。
            with _BodyScroll(id="modal-body"):
                yield Static(Text(self._title_text, style="bold white"),
                             id="modal-title")
                if self._body is not None:
                    yield Static(self._body, id="modal-body-text")
            yield OptionList(
                *[
                    Option(self._prompt_for(i), id=str(i))
                    for i in range(len(self._options))
                ],
                id="modal-options",
            )
            yield Static(Text(self._hint, style=DIM), id="modal-hint")

    def on_mount(self) -> None:
        options = self.query_one("#modal-options", OptionList)
        if self._options:
            options.highlighted = self._default_index
        options.focus()
        self._sync_cursor(options)
        # 尺寸要等首帧布局之后才真：``on_mount`` 里读到的是 0
        self.call_after_refresh(self._fit)

    def on_resize(self, event: events.Resize) -> None:
        """窗口变了重新算一次滚动区高度（矮终端上让标题先让位）。"""
        self._fit()

    # ── 滚动区高度（矮终端上让标题先让位，选项永不被顶出屏幕）──────

    def _fit(self) -> None:
        """按当前屏幕高度给 ``#modal-body`` 定 ``max-height``。

        为什么要在 Python 里算而不是写死 CSS：要保证的是"选项表 + 提示行
        一定在屏幕内"。卡片整体有 ``max-height: 80%``，但 80% 里塞多少给
        标题+正文取决于**这次弹窗有几个选项**——一条 CSS 常量说不出来。
        """
        if not self.is_mounted:
            return
        try:
            body = self.query_one("#modal-body", _BodyScroll)
            screen_height = self.size.height or self.app.size.height or 24
        except Exception:
            return
        available = max(8, int(screen_height * 0.8))
        options_rows = min(len(self._options), _OPTIONS_MAX_ROWS)
        # 3 = 提示行 2 行 + 滚动区自身的 1 行下距（``padding: 0 0 1 0``）
        spare = available - options_rows - _HINT_ROWS - 1
        with contextlib.suppress(Exception):
            body.styles.max_height = max(3, spare)
        self.call_after_refresh(self._sync_hint)

    def _sync_hint(self) -> None:
        """可滚时才在提示行尾补 ``PgUp/PgDn``——没东西可滚就别提按键。"""
        try:
            scrollable = self.query_one("#modal-body", _BodyScroll).max_scroll_y > 0
            hint = self.query_one("#modal-hint", Static)
        except Exception:
            return        # 屏已收：迟到的 refresh 不该炸
        text = self._hint + (_SCROLL_HINT if scrollable else "")
        with contextlib.suppress(Exception):
            hint.update(Text(text, style=DIM))

    def action_scroll_body(self, direction: Any) -> None:
        """``PgUp``/``PgDn``：翻标题+正文那个滚动区（选项表照旧只被 ↑/↓ 用）。"""
        try:
            body = self.query_one("#modal-body", _BodyScroll)
        except Exception:
            return
        if int(direction) < 0:
            body.scroll_page_up(animate=False)
        else:
            body.scroll_page_down(animate=False)
        self.call_after_refresh(self._sync_hint)

    def on_option_list_option_highlighted(
        self, event: OptionList.OptionHighlighted
    ) -> None:
        # 光标随高亮走（行内菜单语义：● 只在当前行）
        self._sync_cursor(event.option_list)

    def _sync_cursor(self, options: OptionList) -> None:
        """把 ``●`` 光标写到高亮行的 prompt 里（就地换，不重建列表）。"""
        highlighted = options.highlighted
        for i in range(len(self._options)):
            options.replace_option_prompt_at_index(i, self._prompt_for(
                i, cursor=(i == highlighted)))

    # ── 标签（多选勾选标记 + 单选 ● 光标，均在 prompt 文本内）──────

    def _label_for(self, index: int) -> str:
        """纯标签文本（测试与旧调用点兼容面）。"""
        return self._labels[index]

    def _prompt_for(self, index: int, *, cursor: bool = False) -> Text:
        """选项 → 行内菜单样式的 prompt。

        行内形态（``_render_options``）：单选选中行 ``● label``（cyan 圆点 +
        亮字加粗）、未选中 ``  label``（dim）；多选在光标标记前再带
        ``✓``/``·`` 勾选标记。CSS 已剥掉 OptionList 的反白高亮块，颜色
        全由 prompt 自带。
        """
        label = self._labels[index]
        if self._multi:
            check = _CHECKED if index in self._checked else _UNCHECKED
            head = f"{check} ● " if cursor else f"{check}   "
        else:
            head = "● " if cursor else "  "
        style = "bold white" if cursor else DIM
        return Text(f"{head}{label}", style=style)

    def _refresh_labels(self) -> None:
        # 就地换 prompt（``replace_option_prompt_at_index``）：重建整个
        # OptionList 会抖掉高亮位置——用户勾完一项，光标必须留在原处。
        options = self.query_one("#modal-options", OptionList)
        self._sync_cursor(options)

    # ── 交互 ────────────────────────────────────────────────────

    def action_toggle(self) -> None:
        """space：勾选/取消当前高亮项（仅多选）。"""
        if not self._multi:
            return
        options = self.query_one("#modal-options", OptionList)
        index = options.highlighted
        if index is None:
            return
        self._checked.symmetric_difference_update({index})
        self._refresh_labels()

    def action_cancel(self) -> None:
        self.dismiss(self._cancel_value)

    def on_option_list_option_selected(
        self, event: OptionList.OptionSelected
    ) -> None:
        index = int(event.option.id or 0)
        if not self._multi:
            self.dismiss(self._options[index][1])
            return
        if index not in self._checked:
            # Enter 落在未勾选项上：先勾上再提交（"只选一个多选项"不该是
            # 一次静默空提交）
            self._checked.add(index)
            self._refresh_labels()
        ordered = [self._options[i][1] for i in sorted(self._checked)]
        self.dismiss(ordered)


class TextScreen(ModalScreen[Optional[str]]):
    """自由文本屏（``ask_user`` 的 "Other" 分支、``/skill add`` 等都走它）。

    输入行复用主界面的 :class:`~openx.tui.prompt.PromptEditor`——**同一个控件**
    意味着同一套键位与同一副长相：``Enter`` 确认、``Ctrl+J``/``Alt+Enter``
    换行、内容超过一行时框自己长高。多行自由文本（典型是 ``/skill add`` 的
    instructions）因此在一个弹窗里写完，而不是一行一个弹窗。

    返回 ``value.strip()``；空串视为未作答 → ``None``。``Esc`` 同样 ``None``。
    """

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "cancel", "取消", show=False, priority=True)
    ]

    def __init__(self, title: str, *, placeholder: str = "") -> None:
        super().__init__()
        self._title_text = title
        self._placeholder = placeholder

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-card"):
            yield Static(Text(self._title_text, style="bold white"),
                         id="modal-title")
            # 不接历史：弹窗里的输入是一次性的，翻历史只会让人莫名其妙
            yield PromptEditor(
                placeholder=self._placeholder,
                id="modal-input",
            )
            yield Static(
                Text("(Enter to confirm, Ctrl+J for a new line, Esc to cancel)",
                     style=DIM),
                id="modal-hint",
            )

    def on_mount(self) -> None:
        self.query_one("#modal-input", PromptEditor).focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_prompt_editor_submitted(
        self, event: PromptEditor.Submitted
    ) -> None:
        """Enter 确认：本屏的答案只属于本屏。

        ``event.stop()`` 不是可选的：同一条 ``PromptEditor.Submitted`` 会
        **冒泡到 App**（弹窗 ⇒ 屏幕 ⇒ App），而 App 上那个同名处理器把它当
        成主输入行的用户回合（塞进 ``_input_q``）。不在这里截断的话，
        ``/config`` 里敲的模型 id、``ask_user`` 的 "Other" 答案都会在弹窗
        关闭后再被当成一次提问发给模型。
        """
        event.stop()
        value = (event.value or "").strip()
        self.dismiss(value or None)


# ── 三种弹窗的构造器（纯数据，便于单测与复用）─────────────────────


def plan_body(plan: str, limit: int = 40) -> Any:
    """计划正文 → Markdown（超长截断，完整计划已在转录里）。"""
    text = (plan or "").strip()
    if not text:
        return Markdown("_(no plan text)_")
    lines = text.splitlines()
    if len(lines) > limit:
        text = "\n".join(lines[:limit]) + f"\n\n_… {len(lines) - limit} more lines_"
    return Markdown(text)


def permission_body(
    reason: str, details: str, diff: Optional[tuple[str, str, str]], theme: str
) -> Any:
    """权限弹窗正文：原因 + diff 预览（或参数预览）。

    复用行内实现的多语言高亮 diff（``ui/_diff.render_diff_lines``）——审批
    时看清"到底要改什么"是这条弹窗存在的理由，压缩成一行摘要会把它废掉。

    无 diff（shell / MCP / 插件工具）时渲染 ``ui/_tool_preview.preview_text``
    ——与行内弹窗**同一份** Text：主体亮（``$ <command>`` / 路径 / pattern）、
    元信息 dim，不再是过去那坨 dim 的裸 JSON。

    diff 与 details **同时给**时两段都上：权限包的兄弟成员清单在 details 里，
    一批改动不能因为"这一条有 diff"就把同批其他文件藏起来（非包场景下
    executor 传的 details 本来就是空串，行为逐字不变）。
    """
    from ..ui._diff import diff_stat, render_diff_lines

    parts: list[Any] = []
    if reason:
        parts.append(Text(reason, style=DIM))
    if diff is not None:
        path, old, new = diff
        added, removed = diff_stat(old, new)
        head = Text()
        head.append(f"\n{path}", style="bold")
        head.append(f"  +{added}", style="green")
        head.append(f" -{removed}", style="red")
        parts.append(head)
        try:
            parts.extend(render_diff_lines(old, new, path, theme=theme, max_lines=10))
        except Exception:
            pass  # 渲染失败不许拖垮审批本身
    if details:
        parts.append(Text(""))
        parts.append(preview_text(details))
    if not parts:
        return Text("")
    from rich.console import Group

    return Group(*parts)


def ask_user_options(
    options: list[dict], multi_select: bool
) -> list[tuple[str, str]]:
    """``ask_user`` 选项 → ``(label, label)``；末尾附 Other 入口。

    选项的返回值就是它的 ``label``（与行内实现一致：``ask_user`` 工具收到
    的是字符串），所以 value 与 label 同形。
    """
    pairs: list[tuple[str, str]] = []
    for opt in options or []:
        label = str(opt.get("label", ""))
        desc = str(opt.get("description", "") or "")
        shown = f"{label} — {desc}" if desc else label
        pairs.append((shown, label))
    pairs.append((_OTHER_LABEL, _OTHER))
    return pairs


__all__ = [
    "_OTHER",
    "ChoiceScreen",
    "TextScreen",
    "ask_user_options",
    "permission_body",
    "plan_body",
]
