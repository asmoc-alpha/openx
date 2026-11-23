"""转录视图管线：流事件 → widget（**只在 app 定时器里被调用**）。

分工与行内实现一一对应，但落点从"重绘一块 Live 区域"变成"mount/更新控件"：

| 行内 ``StreamingService`` | 全屏 ``StreamView`` |
|---|---|
| ``_reasoning_buffer`` + 指示行 + Ctrl+R | :class:`ThinkingBlock`（``collapsed`` 是控件属性） |
| ``_segments`` 的 text 段 + Markdown 重渲 | :class:`RichEntry`，按门控 ``update()`` |
| ``_segments`` 的 tool 段 + 三态渲染 | :class:`ToolBlock`，``set_result()`` 改状态点 |
| ``_grouped_segments`` 连续可聚合调用折摘要 | :class:`ToolGroupBlock`（事件驱动的 run 跟踪，见 ``_maybe_fold``） |
| ``done()`` 追加 ``✻ Cooked for Ns`` | ``TurnEnd`` → 写一行 ``done_line`` |
| Ctrl+R / Ctrl+T 在 Live drain 循环里消费 | app 的 key binding（见 ``app.py``） |

两条硬纪律：

1. **单一消费者**：本类只在 :meth:`openx.tui.app.OpenXTui._drain` 里被调用，
   也就是只在 app 主循环线程改 widget。``TuiStream.feed`` 只入队。
2. **答案分段**：工具块一插进来，当前答案段就结束了——后续 token 必须
   **新开**一条 ``RichEntry``，否则新文本会接在旧 Markdown 里、把工具块
   "埋"在中间（行内 ``_segments`` 的交替语义，等价实现）。
"""

from __future__ import annotations

import time
from typing import Any, Optional

from rich.text import Text

from ..ui._helpers import GROUP_MIN, GROUP_PHRASES, done_line
from ..ui._style import DIM
from .blocks import (
    GroupRecord,
    ThinkingBlock,
    ToolBlock,
    ToolGroupBlock,
    markdown_answer,
)
from .stream import (
    Answer,
    Note,
    Reasoning,
    Status,
    StreamStart,
    ToolFinished,
    ToolStarted,
    TurnAborted,
    TurnEnd,
)

#: 空闲态输入框提示（``app.py`` 的 compose 与本模块共用，避免两处文案漂移）
IDLE_PLACEHOLDER = "Ask OpenX…  (Ctrl+Q 退出 / Esc 打断)"
#: 流式期输入框提示：回车的内容会排队，等本回合结束再发
BUSY_PLACEHOLDER = "Queue a message…  (Esc 打断本回合)"

#: 答案 Markdown 的重渲最小间隔（秒）。
#: token 逐字到达而 Markdown 每次都要整段重解析——30Hz 排空节拍下无限流
#: 重渲纯属浪费，10Hz 已远超可感知的字速。
_ANSWER_RERENDER_S = 0.1

#: 打断收尾的固定动词（随机动词属于"好好干完了"的语义，用在这里是错的）
_ABORT_VERB = "Interrupted"


class StreamView:
    """把一回合的流事件落成 transcript 里的控件。"""

    def __init__(self, app: Any) -> None:
        self._app = app
        self._reset()

    def _reset(self) -> None:
        self._t_start = 0.0
        self._thinking: Optional[ThinkingBlock] = None
        self._answer: Optional[Any] = None          # 当前答案段（RichEntry）
        self._answer_text = ""
        self._last_render = 0.0
        self._blocks: list[ToolBlock] = []
        self._by_call_id: dict[str, ToolBlock] = {}
        # ── 工具聚合 run（行内 _grouped_segments 的全屏对位）─────────
        # 连续**已完成且无错**的可聚合调用（GROUP_PHRASES：只读探查 +
        # shell）折成一个 ToolGroupBlock 摘要行——一次探查刷十几屏是转录
        # 里最大的噪声源。三个字段合起来描述"当前未打断的尾部 run"：
        self._run_members: list[ToolBlock] = []   # 已挂、尚未折起的成员块
        self._run_records: list[GroupRecord] = []  # 已完成成员的展示数据
        self._run_group: Optional[ToolGroupBlock] = None  # 本 run 的摘要块
        # 本回合是否产出过任何东西（推理/答案/工具）——决定收尾行写不写：
        # 空回合（模型什么都没说就被打断）打一行 "Cooked for 0s" 是噪音。
        self._produced = False

    def _break_run(self) -> None:
        """打断当前聚合 run（正文/写操作/错误/孤立结果插入时）。

        已折起的组定格为摘要块，未折起的成员保持逐条块——打断只是**停止
        归并**，绝不改动已在线上的 widget。同 ``_grouped_segments`` 的
        连续性判定：任何不可聚合的段都把两侧隔成两个 run。
        """
        self._run_members = []
        self._run_records = []
        self._run_group = None

    # ── 入口 ────────────────────────────────────────────────────

    def apply(self, event: Any) -> None:
        """单个事件 → widget 变更。未知事件静默忽略（向前兼容）。"""
        if isinstance(event, StreamStart):
            self._reset()
            self._t_start = time.monotonic()
            self._app.set_busy("Thinking…")
            self._set_placeholder(BUSY_PLACEHOLDER)
        elif isinstance(event, Reasoning):
            self._on_reasoning(event.text)
        elif isinstance(event, Answer):
            self._on_answer(event.text)
        elif isinstance(event, ToolStarted):
            self._on_tool_started(event)
        elif isinstance(event, ToolFinished):
            self._on_tool_finished(event)
        elif isinstance(event, Status):
            self._app.set_busy(event.label)
        elif isinstance(event, TurnEnd):
            self._finish(event.elapsed, verb=None)
        elif isinstance(event, TurnAborted):
            self._finish(event.elapsed, verb=_ABORT_VERB)
        elif isinstance(event, Note):
            self._break_run()   # 提示行插在转录尾部，物理上隔断聚合 run
            self._app.write(Text(f"  {event.text}", style=DIM))

    # ── 推理 ────────────────────────────────────────────────────

    def _on_reasoning(self, text: str) -> None:
        if not text:
            return
        if self._thinking is None:
            # 惰性 mount：没有推理内容的后端一条控件都不多出
            self._thinking = ThinkingBlock()
            self._app.write_widget(self._thinking)
        self._produced = True
        self._thinking.feed(text)

    def _freeze_thinking(self) -> None:
        """首个非推理内容到达 → 冻结推理阶段（标题改静态 ``Thought for Ns``）。"""
        block = self._thinking
        if block is None or block.frozen:
            return
        block.freeze(max(0.0, time.monotonic() - self._t_start))

    # ── 答案 ────────────────────────────────────────────────────

    def _on_answer(self, text: str) -> None:
        if not text:
            return
        self._freeze_thinking()
        # 正文段隔断聚合 run（同行内 text 段的语义）：叙述把两侧的探查
        # 隔成两批，各自计数。注意**推理不隔断**——行内 reasoning 走独立
        # 缓冲、不进 _segments，全屏的 ThinkingBlock 也不插在工具块之间。
        self._break_run()
        if self._answer is None:
            # 新的一段（回合开头，或上一个工具块之后）：行内 _segments 的
            # text/tool 交替语义在此等价实现。
            self._answer = self._app.write(
                markdown_answer("", theme=self._theme))
            self._answer_text = ""
            self._last_render = 0.0
        self._answer_text += text
        self._produced = True
        now = time.monotonic()
        if now - self._last_render >= _ANSWER_RERENDER_S:
            self._last_render = now
            self._render_answer()
        self._app.set_busy("Answering…")

    def _render_answer(self) -> None:
        if self._answer is None:
            return
        self._answer.update(markdown_answer(self._answer_text,
                                            theme=self._theme))

    @property
    def _theme(self) -> str:
        """代码高亮主题：与行内转录同一份（``config.syntax_theme``）。

        答案里的代码块配色不该因为"换了个界面"就换一套——主题由 app 统一
        给出，取不到时退回 ``markdown_answer`` 的默认值。
        """
        return str(getattr(self._app, "syntax_theme", None) or "monokai")

    def _close_answer(self) -> None:
        """当前文本段结束（工具块插入 / 回合收尾）：补最后一次重渲。"""
        if self._answer is None:
            return
        self._render_answer()
        self._answer = None
        self._answer_text = ""

    # ── 工具块 ──────────────────────────────────────────────────

    def _on_tool_started(self, event: ToolStarted) -> None:
        self._freeze_thinking()
        self._close_answer()
        groupable = event.name in GROUP_PHRASES
        if not groupable:
            # 写操作 / task / todo……：改了什么必须逐条可见，且它的插入
            # 打断当前聚合 run（同 ``_grouped_segments`` 的连续性判定）。
            self._break_run()
        # ``diff`` 是执行前探测到的变更预览（文本操作才有）：工具块据此
        # 渲染彩色 diff，与行内 ``record.diff`` 同一来源。**默认折叠态由
        # ToolBlock 自己依 diff 决议**（有预览 = 默认展开），这里不重复判。
        block = ToolBlock(event.name, event.summary, diff=event.diff)
        self._app.write_widget(block)
        self._blocks.append(block)
        self._produced = True
        if groupable:
            self._run_members.append(block)
        if event.call_id:
            self._by_call_id[event.call_id] = block

    def _on_tool_finished(self, event: ToolFinished) -> None:
        block = self._match(event)
        if block is None:
            # 无匹配（旧后端 / 事件缺失）：兜底建一条已完成块——结果绝不丢。
            # 兜底块没有起始事件、不在运行跟踪里，它的插入打断当前 run。
            self._break_run()
            block = ToolBlock(event.name)
            self._app.write_widget(block)
            self._blocks.append(block)
        block.set_result(event.output, is_error=event.is_error)
        # 正文可能刚长出来（文本操作块默认**展开** → 最多四十行 diff 一次
        # 落地）。挂载那一刻的贴底已经过时，不跟一下，diff 就长在视口下方。
        self._follow_tail()
        self._maybe_fold(event, block)

    def _follow_tail(self) -> None:
        """贴底跟随（存在才调：测试替身 app 可能没有这个方法）。

        语义完全沿用 app 的 ``follow_tail``：用户已上翻回看历史时不抢滚动
        位置——跟随只在"本来就贴底"时生效。
        """
        follow = getattr(self._app, "follow_tail", None)
        if follow is None:
            return
        try:
            follow()
        except Exception:
            pass  # 滚动是锦上添花，绝不因它打断一回合

    def _maybe_fold(self, event: ToolFinished, block: ToolBlock) -> None:
        """一次完成事件后的折入判定（行内"每次渲染重算分组"的事件驱动对位）。

        与 ``_grouped_segments`` 同一组入组条件：已完成、无错、名字可聚合、
        且处在一个未打断的尾部 run 里。区别只在实现方向——行内是无状态
        投影（每帧重算），这里是有状态跟踪（事件推进），两者对同一事件
        序列收敛到同一个分组。
        """
        if event.name not in GROUP_PHRASES:
            return                      # 非聚合工具：块照旧（run 已在起始时断开）
        if block not in self._run_members:
            return                      # 兜底块 / 孤立结果：保持逐条
        if event.is_error:
            # 错误必须逐条可见（红色块 = 审计语义）且隔断 run——同行内
            # errors 必打断组的纪律。
            self._break_run()
            return
        self._run_records.append(GroupRecord(
            name=event.name, summary=block.summary,
            output=event.output or "",
        ))
        # 还有成员在跑（并行调用）就不折：running 块的状态点会变、结果
        # 未到，折掉等于把"进行中"藏进"已完成"的摘要里。
        if any(m.status == "running" for m in self._run_members):
            return
        # 单条不聚合（GROUP_MIN）：头行本来就一行，折成摘要反而丢参数。
        # 组已存在时不受此限——后续成员完成即折入，计数随涨。
        if self._run_group is None and len(self._run_members) < GROUP_MIN:
            return
        self._fold_run()

    def _fold_run(self) -> None:
        """把当前 run 的成员块折成一个（或并入既有的）摘要块。

        组挂在**首成员的位置**（``before=members[0]``，不是尾插）：摘要
        代表的是这一串调用的起点，其后任何内容（并行结果、提示行）都该
        留在组之下。挂载与移除同处一个消息处理，一次 layout 生效。
        """
        members, records = self._run_members, self._run_records
        if not records or not members:
            return
        group = self._run_group
        if group is None:
            group = ToolGroupBlock(records)
            self._app.write_widget(group, before=members[0])
        else:
            group.absorb(records)
        for block in members:
            block.remove()   # 消息化移除（AwaitRemove 丢弃即可，排空节拍里同步调用）
            if block in self._blocks:
                self._blocks.remove(block)
        self._run_members = []
        self._run_records = []
        self._run_group = group

    def _match(self, event: ToolFinished) -> Optional[ToolBlock]:
        """结果 → 起始块：``call_id`` 优先，退回同名首个 running（行内语义）。"""
        if event.call_id:
            block = self._by_call_id.pop(event.call_id, None)
            if block is not None:
                return block
        for block in self._blocks:
            if block.tool_name == event.name and block.status == "running":
                return block
        return None

    # ── 收尾 ────────────────────────────────────────────────────

    def _finish(self, elapsed: float, *, verb: Optional[str]) -> None:
        self._freeze_thinking()
        self._close_answer()
        # 空回合（什么都没有就结束/被打断）不收尾：一行 "Cooked for 0s"
        # 只会读成"干了点什么"，而它什么都没干。
        if self._produced:
            self._app.write(done_line(elapsed, verb=verb))
        self._app.set_busy(None)
        self._set_placeholder(IDLE_PLACEHOLDER)

    def _set_placeholder(self, text: str) -> None:
        try:
            self._app.set_placeholder(text)
        except Exception:
            pass  # 输入框未就绪（测试/首帧）→ 提示文案是锦上添花


__all__ = [
    "BUSY_PLACEHOLDER",
    "IDLE_PLACEHOLDER",
    "StreamView",
]
