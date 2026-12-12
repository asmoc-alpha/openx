"""ServeSession：agent 宿主 + 客户端注册表 + 串行回合队列 + 广播。

openx serve（P4）核心：一个 ServeSession 宿主一个 agent（长存会话），
多端 attach 同一会话，事件广播（架构详设 §5-§6）。

- **上行**经 aiohttp WS：``message`` → 入队串行回合；``permission_response``
  → 桥裁决；``interrupt`` → 打断当前回合。
- **下行**每客户端一条 downlink 任务独占 ``ws.send_json``（并发广播不撕裂
  帧）；``broadcast()`` 只入队、不发送。
- **回合串行**（REPL 语义）：``_worker`` 消费 ``_queue``，每条消息 await
  一个 ``_run_turn`` 子任务——任一时刻至多一个 ``stream_run``。
- **attach 快照**：新客户端先收 ``init`` + ``serve_history(agent.history)`` +
  （回合中）``_live_user`` + ``_live_events`` 缓冲重放——迟到客户端看到
  当前上下文，前端 reducer 对 text_delta 追加到末条 assistant 气泡，
  实时与迟加入渲染一致。执行计划（``todos``）、子 agent（``fleet``）与
  goal 目标卡（``goal``）是状态型数据，attach 时非空即补发快照。
- **执行计划 / 子 agent**：``todo_write`` / ``goal_plan`` 收尾触发计划全量
  广播；子代理运行态由回合级 ticker 轮询 ``FleetMonitor`` 快照、变化才广播
  （父 agent 等工具时不 yield 事件，事件驱动看不到回合中段的子代理活动）。
- **goal 模式**（三段式收敛，见 ``openx/goal.py``）：目标快照随闸门收尾、
  回合边界与**工具轮变化**广播（变化才发，指纹比较）——面板上的阶段、尝试
  ``n/3``、loop 轮数因此始终是实测值。agent 在回合边界自己推进的下一拍以
  ``synthetic`` 的 ``user_message`` 进队：指令正文照发模型，端只看到一行
  阶段标签（绝不伪装成用户提问）。
- **interrupt**：cancel ``_turn_task``；``_run_turn`` 捕获 CancelledError 后
  广播 ``{"type":"interrupted"}`` 并**正常返回**（不毒死 worker）。回合中
  cancel 安全：取消在 ``stream_run`` 的取消边界上收口——被打断的那一轮
  截断到合法点后并入历史（含用户那条消息，同 REPL Esc 语义），而不是
  整轮消失；``history.add`` 的时机仍只在回合收口处。

事件投影（``_project``）与服务端剥 ``[dim]...[/dim]``：``stream_run`` 会
yield 压缩提示等 rich 标签串，绝不能原样落到浏览器。
"""

from __future__ import annotations

# ── 独立调试支持：允许直接运行本文件（python openx/.../xxx.py）──────
if __name__ == "__main__" and not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _file = _Path(__file__).resolve()
    _root = _file.parent
    while _root != _root.parent and not (_root / "pyproject.toml").exists():
        _root = _root.parent
    _sys.path.insert(0, str(_root))
    __package__ = ".".join(_file.relative_to(_root).parts[:-1])

import asyncio
import io
import json
import logging
import re
import shutil
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from aiohttp import web
from rich.console import Console as RichConsole

from ...kernel import protocol
from ...ui.console import Console
from .bridge import WebPermissionBridge

_log = logging.getLogger("openx.serve")

# stream_run 事件里 rich 标签剥离（镜像 services/streaming.py _RICH_TAG）：
# 压缩提示等以 [dim]...[/dim] 包裹的文本只服务终端展示，浏览器不需要。
_RICH_TAG = re.compile(
    r"\[/(?:dim|red|green|yellow|blue|cyan|magenta|white|bold|italic|underline)\]"
    r"|\[(?:dim|red|green|yellow|blue|cyan|magenta|white|bold|italic|underline)"
    r"(?:\s+[^\]]*)?\]"
)

# stream-json 同款：单条 tool_result 输出字符上限（防单事件撑爆传输）
_STREAM_TOOL_OUTPUT_LIMIT = 2000

# 面板广播节拍（秒）：ui/v1 插件面板（如桌面宠物）不是回合产物——空闲
# 时也要动，走独立于 _worker 的常驻 ticker。征集器自带 refresh_hz 节流，
# 这里变化才广播（动画帧即天然变化源）。
_PANEL_TICK = 0.25

# 子 agent 广播节拍（秒）：task 工具委派的子代理在回合内持续活动，但父
# agent 的 stream_run 在等工具期间不再 yield 事件——只能靠回合级 ticker
# 轮询 FleetMonitor 快照，变化才广播（同面板通道的纪律）。
_FLEET_TICK = 0.25

# msg_id 去重缓存上限（条）：重连重发的重复总是在原消息后数秒内到达，
# 窗口只需覆盖活跃重连期的数量级；溢出按 LRU 淘汰最旧。服务重启清空
# 缓存 → 重发照常入队跑一轮（至少一次语义下依然恰好一轮——原消息从未
# 被投递过）。
_MSG_ID_CACHE = 256

# 单条消息的图片/文件附件数上限（服务端防呆；前端也限）——图与文件太多
# 会撑爆单轮上下文（base64 图按 provider 侧分辨率计费）。
_MAX_IMG_PER_MSG = 6
_MAX_FILE_PER_MSG = 6


@dataclass
class Client:
    """一个已 attach 的 WebSocket 客户端。

    ``queue`` 持有发给该客户端的待发事件；``send_task`` 是唯一发送者——
    任何广播（含 attach 快照）都入队、由它串行 ``send_json``，帧永不撕裂。
    """

    ws: web.WebSocketResponse
    queue: "asyncio.Queue[dict]" = field(default_factory=asyncio.Queue)
    send_task: Optional[asyncio.Task] = None


def _panels_sig(panels: list[dict]) -> tuple:
    """面板快照指纹（变化才广播的比较键）。"""
    return tuple((p["name"], tuple(p["lines"])) for p in panels)


def _goal_sig(payload: dict | None) -> str | None:
    """goal 快照指纹（变化才广播的比较键）。

    用规范化的 JSON 串而不是 tuple：快照是**嵌套**结构（criteria / runs /
    attempts），逐层摊平成 tuple 只为比较太脆——加一个字段就忘一处。序列化
    保证键序稳定（``sort_keys``），同内容恒得同串。
    """
    if payload is None:
        return None
    return json.dumps(payload, sort_keys=True, ensure_ascii=False)


@dataclass
class Upload:
    """一次上传的附件（/api/upload 产物；submit 按注册 id 解析）。

    - ``kind == "image"``：只存 base64 data-url 于**内存**（项目策略：
      base64 图片绝不落盘），不写文件；
    - ``kind == "file"``：写入工作区 ``.openx/uploads/<session>/``，
      ``path``（绝对）供 read_file，``rel_path``（workspace 相对）供
      web 展示与预览；随会话结束整体删除。
    """

    id: str = ""
    name: str = ""
    size: int = 0
    kind: str = "file"             # "image" | "file"
    mime: str = ""
    rel_path: str = ""             # workspace 相对（file）
    path: Optional[str] = None     # 绝对路径（file）
    data_url: str = ""             # base64 data URL（image）


@dataclass
class _Pending:
    """回合队列项：用户消息（可能带多模态 content）。

    ``content`` 为 ``str``（纯文本快路径）或 OpenAI parts 列表（带附件）。
    ``synthetic``：这条不是用户打的，是 agent 在回合边界自己推进的（goal
    模式的阶段指令）——回合照跑，但下行事件要标成合成回合，端渲染成夹注
    而不是用户气泡（见 ``protocol.user_message``）。
    """

    text: str
    content: Any
    synthetic: bool = False


class _WebInputNeeded(Exception):
    """web 端发起了需要交互输入的命令（paste_aware_input / 选择弹窗）。"""


class _SlashConsole(Console):
    """斜杠命令的捕获 console：print 全落内存缓冲，广播时整体取走。

    真实 Console 换底层 Rich console 即可复用全部 mixin（print_help 等
    面板输出照常渲染成纯文本）；``_interactive_select`` 是唯一例外——
    它读服务进程 stdin，web 端以干净报错代答（``_WebInputNeeded``）。
    """

    def __post_init__(self):
        super().__post_init__()
        self._buf = io.StringIO()
        self._console = RichConsole(file=self._buf, width=100, highlight=False)

    def _interactive_select(self, *args, **kwargs):
        raise _WebInputNeeded(getattr(args[0], "title", "") if args else "")

    async def select_async(self, options, default_index=0, prompt="Choose:"):
        """slash 菜单的选择入口在 web 端不可用 → 干净报错（同上）。"""
        raise _WebInputNeeded(prompt)

    async def ask_text_async(self, prompt_markup="", *, placeholder=""):
        """slash 菜单的自由输入在 web 端不可用 → 干净报错（同上）。"""
        raise _WebInputNeeded(prompt_markup)

    def take_output(self) -> str:
        out = self._buf.getvalue()
        self._buf.truncate(0)
        self._buf.seek(0)
        return out


class ServeSession:
    """长存会话宿主：agent + 客户端 + 串行回合 + 权限桥。"""

    def __init__(
        self,
        agent: Any,
        console: Any = None,
        bridge: Optional[WebPermissionBridge] = None,
    ) -> None:
        self.agent = agent            # 鸭子类型：stream_run / history / config / ...
        self.console = console
        self._clients: dict[int, Client] = {}
        self._queue: "asyncio.Queue[_Pending]" = asyncio.Queue()
        self._worker_task: Optional[asyncio.Task] = None
        self._turn_task: Optional[asyncio.Task] = None
        # 上行 message 的 msg_id 去重缓存（OrderedDict 当 LRU 用）：
        # 重连重发同一 msg_id 不再入队（回合不跑两遍），但仍回执
        # message_ack 让客户端清掉待决条目。
        self._seen_msg_ids: "OrderedDict[str, None]" = OrderedDict()
        # /api/upload 上传注册表：id → Upload（submit 按 id 解析成 content）。
        # 图片只存 data-url 于内存；文件写工作区上传目录、会话结束清理。
        self._uploads: dict[str, Upload] = {}
        # 回合中的 live 快照：attach 重放给迟到客户端（history 只在回合末更新）
        self._live_user: Optional[dict] = None
        self._live_events: list[dict] = []
        # 权限桥：ServeConsole.ask_permission 经 console.bridge 委托至此
        self.bridge = bridge if bridge is not None else WebPermissionBridge(self)
        if console is not None:
            console.bridge = self.bridge
        # 插件 UI 面板（ui/v1）常驻广播：有客户端才跑；_panel_sig 是上帧
        # 指纹（变化才广播，attach 快照与 ticker 共用）
        self._panel_task: Optional[asyncio.Task] = None
        self._panel_sig: Optional[tuple] = None
        # 子 agent（fleet）回合级广播：_run_turn 起、回合收尾停；_fleet_sig
        # 是上帧指纹（变化才广播）
        self._fleet_task: Optional[asyncio.Task] = None
        self._fleet_sig: Optional[tuple] = None
        # 工具耗时实测表：call_id → monotonic 起点（缺 id 时按工具名入队，
        # FIFO 配对）。回合开始清空——耗时是**服务端**事实，不能让端按
        # 到达时间差去猜（迟到客户端 attach 时重放会把耗时算成 0ms）。
        self._tool_starts: dict[str, float] = {}
        self._tool_starts_by_name: dict[str, list[float]] = {}
        # goal 状态快照（三段式收敛）：_goal_sig 是上帧指纹（变化才广播），
        # _live_round 是本回合已跑到的工具往返数（回合开始归零）——面板上
        # "loop 次数"的**实时**那一半，另一半（已结束回合的累计）在状态机里。
        self._goal_sig: str | None = None
        self._live_round = 0

    # ── 生命周期 ─────────────────────────────────────────────────

    def start(self) -> None:
        """启动回合 worker（幂等）。"""
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.ensure_future(self._worker())

    def stop(self) -> None:
        """停止：先打断当前回合，再停 worker 与面板 ticker；清上传区。幂等。"""
        if self._turn_task is not None:
            self._turn_task.cancel()
        if self._worker_task is not None:
            self._worker_task.cancel()
        if self._panel_task is not None:
            self._panel_task.cancel()
            self._panel_task = None
        if self._fleet_task is not None:
            self._fleet_task.cancel()
            self._fleet_task = None
        self.discard_uploads()

    def has_clients(self) -> bool:
        """是否有已 attach 的客户端（权限桥据此判定 fail-closed）。"""
        return bool(self._clients)

    def is_busy(self) -> bool:
        """当前是否有未完成/待消费的回合（切工作区前必须为空）。

        只查 ``_turn_task`` 不够：消息可能正等在 ``_queue`` 里（worker 挂在
        ``await self._queue.get()``），切换后该条提示会在**新工作区**执行。
        故「回合进行中 或 队列非空」都算忙。
        """
        task = self._turn_task
        return (task is not None and not task.done()) or not self._queue.empty()

    # ── WS 入口 ──────────────────────────────────────────────────

    async def handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        """aiohttp /ws handler：读上行、分发意图；断开时 detach。"""
        ws = web.WebSocketResponse(heartbeat=30.0)
        await ws.prepare(request)
        client = self.attach(ws)
        try:
            async for msg in ws:
                if msg.type == web.WSMsgType.TEXT:
                    self._handle_uplink(msg.data)
                elif msg.type == web.WSMsgType.ERROR:
                    _log.warning("ws error: %s", ws.exception())
        finally:
            self.detach(client)
        return ws

    def _handle_uplink(self, data: str) -> None:
        """一行上行 JSON → 意图分发。畸形/未知只记日志，不断流。"""
        msg = protocol.parse_uplink(data)
        if isinstance(msg, protocol.PermissionResponse):
            self.bridge.on_response(
                msg.request_id, msg.allowed, msg.remember, msg.package
            )
        elif isinstance(msg, protocol.AskUserResponse):
            self.bridge.on_ask_user_response(msg.request_id, msg.answers)
        elif isinstance(msg, protocol.PlanResponse):
            self.bridge.on_plan_response(msg.request_id, msg.approved)
        elif isinstance(msg, protocol.UserMessage):
            self.submit(msg.text, msg.msg_id, msg.attachments)
        elif isinstance(msg, protocol.Interrupt):
            self.interrupt()
        elif isinstance(msg, protocol.UplinkUnknown):
            _log.warning("unknown uplink: %r", msg.type)
        # None：畸形行，静默跳过（协议文档：调用方记日志，不断流）

    # ── attach / detach ──────────────────────────────────────────

    def attach(self, ws: web.WebSocketResponse) -> Client:
        """注册新客户端并排队其快照（init + history + live 缓冲）。

        快照**全部入队后**才注册进 ``_clients`` 并启动 downlink：期间广播
        不达此客户端，之后的广播都在快照之后（队列 FIFO，序天然正确）。
        """
        client = Client(ws=ws)
        self._enqueue(client, protocol.init_event(
            getattr(self.agent, "session_id", ""),
            getattr(getattr(self.agent, "config", None), "model", ""),
            sorted(getattr(self.agent, "tools", {}) or {}),
        ))
        self._enqueue(client, protocol.serve_history(self._history_messages()))
        if self._live_user is not None:
            self._enqueue(client, dict(self._live_user))
        for ev in list(self._live_events):
            self._enqueue(client, ev)
        # 执行计划 / 子 agent 快照：状态型数据（非增量事件），attach 即补发，
        # 迟到客户端的任务面板与实时一致。空快照不发——端默认即空态。
        todos = self._todos_snapshot()
        if todos:
            self._enqueue(client, protocol.serve_todos(todos))
        fleet = self._fleet_snapshot()
        if fleet:
            self._enqueue(client, protocol.serve_fleet(fleet))
        # goal 快照：开启中的目标才补发（已收口的不发——``/clear`` 后的新
        # 会话不该看到一张属于上个会话"已中止"的旧卡）。
        goal = self._goal_payload()
        if goal is not None:
            self._enqueue(client, protocol.serve_goal(goal))
        # 面板快照（ui/v1）：宠物等常驻面板 attach 即可见（不等下一拍）。
        # 空面板不入快照——端默认无面板，多余空事件只扰动既有事件序。
        panels = self._current_panels()
        self._panel_sig = _panels_sig(panels)
        if panels:
            self._enqueue(client, protocol.serve_panels(panels))
        self._clients[id(ws)] = client
        client.send_task = asyncio.ensure_future(self._downlink(client))
        self._ensure_panel_ticker()
        return client

    def detach(self, client: Client) -> None:
        """注销客户端、停掉其 downlink；无客户端剩余时 deny_all（断流律）。"""
        if id(client.ws) in self._clients:
            del self._clients[id(client.ws)]
        if client.send_task is not None:
            client.send_task.cancel()
        if not self._clients:
            self.bridge.deny_all()
            # 面板广播随客户端清零停止（空转无意义）；指纹复位，重连时
            # attach 快照重发全量面板
            if self._panel_task is not None:
                self._panel_task.cancel()
                self._panel_task = None
            self._panel_sig = None
            # 无客户端时 goal 指纹一并复位：重连的客户端会经 attach 快照
            # 拿到全量（不该因为"上帧发过"而在新连接里缺一拍）。
            self._goal_sig = None

    # ── 插件 UI 面板广播（ui/v1，web 常驻面板）────────────────────

    def _ensure_panel_ticker(self) -> None:
        """有客户端时启动面板 ticker（幂等；attach 处调用）。"""
        if self._panel_task is None or self._panel_task.done():
            self._panel_task = asyncio.ensure_future(self._panel_ticker())

    async def _panel_ticker(self) -> None:
        """常驻面板广播：每拍征集一次，变化才广播。

        面板不是回合产物（宠物空闲时也要动）——独立于 _worker 的通道；
        征集器的故障隔离（崩溃跳过/熔断/限额）保证坏面板不拖死广播，
        征集本身再包一层兜底（collector 异常 → 本拍空面板）。
        """
        while True:
            await asyncio.sleep(_PANEL_TICK)
            if not self._clients:
                break
            panels = self._current_panels()
            sig = _panels_sig(panels)
            if sig == self._panel_sig:
                continue  # 无变化不广播（省带宽）
            self._panel_sig = sig
            self.broadcast(protocol.serve_panels(panels))

    def _current_panels(self) -> list[dict]:
        """征集当前面板快照（行剥 rich 标签——与 text_delta 同款，端哑渲染）。"""
        collector = getattr(self.agent, "ui_panels", None)
        if collector is None:
            return []
        try:
            raw = collector.panels()
        except Exception:
            _log.exception("ui panel collection failed; broadcasting none")
            return []
        return [
            {
                "name": name,
                # S5b+：归属插件——端解析 svg: 行的资产引用要用它定位
                "plugin": plugin,
                "lines": [_RICH_TAG.sub("", ln) for ln in lines],
            }
            for name, plugin, lines in raw
        ]

    # ── 执行计划 / 子 agent 广播（右栏任务面板数据源）──────────────

    def _todos_snapshot(self) -> list[dict]:
        """agent.todos → 下行快照（字段清洗；无 todos 面 → 空表）。

        与 CLI 同源：直接读 agent 持有的共享列表（todo_write 原地替换它）。
        快照是状态而非事件——attach 补发与 todo_write 结果触发共用本函数。
        """
        todos = getattr(self.agent, "todos", None)
        if not isinstance(todos, list):
            return []
        return [
            {
                "content": str(t.get("content", "")),
                "activeForm": str(t.get("activeForm", t.get("content", ""))),
                "status": str(t.get("status", "pending")),
            }
            for t in todos
            if isinstance(t, dict)
        ]

    def _broadcast_todos(self) -> None:
        """``todo_write`` / ``goal_plan`` 收尾后广播当前执行计划（全量替换语义）。

        ``goal_plan`` 必须同列：它把拆解出的步骤**原地写入** ``agent.todos``
        （见 ``tools/goal_tools.py``），但工具名不叫 ``todo_write``——只认
        后者的话，goal 模式的计划永远推不到面板上，用户就只能看着一个空
        计划区陪 agent 跑完整个目标。
        """
        self.broadcast(protocol.serve_todos(self._todos_snapshot()))

    # ── goal 状态广播（目标卡数据源）─────────────────────────────

    def _goal_payload(self, live_round: int | None = None) -> dict | None:
        """agent.goal → 下行快照；没有目标 / 目标已收口 → ``None``。

        收口后不再下行（``None`` 会让端清空卡片）——除非**当场**发生过一次
        广播，那时端已经看到终态卡片，直到下一次会话重置为止。attach 只补
        发开启中的目标：迟到客户端（或 ``/clear`` 后的新连接）不该看到一条
        属于过去的"已中止"目标。
        """
        goal = getattr(self.agent, "goal", None)
        snapshot = getattr(goal, "snapshot", None)
        if not callable(snapshot) or not getattr(goal, "is_open", False):
            return None
        try:
            payload = dict(snapshot())
        except Exception:  # noqa: BLE001 - 面板坏了不该炸回合
            _log.exception("goal snapshot failed; broadcasting none")
            return None
        rounds = self._live_round if live_round is None else int(live_round or 0)
        payload["turn_rounds"] = max(int(rounds or 0), 0)
        return payload

    def _broadcast_goal(self, live_round: int | None = None) -> None:
        """goal 快照变化才广播（指纹比较，同面板通道的纪律）。"""
        payload = self._goal_payload(live_round)
        sig = _goal_sig(payload)
        if sig == self._goal_sig:
            return
        self._goal_sig = sig
        self.broadcast(protocol.serve_goal(payload))

    def _fleet_snapshot(self) -> list[dict]:
        """FleetMonitor 快照 → 下行投影（只带状态与活跃度，不带行缓冲）。"""
        fleet = getattr(self.agent, "fleet", None)
        if fleet is None:
            return []
        try:
            views = fleet.snapshot()
        except Exception:
            _log.exception("fleet snapshot failed; broadcasting none")
            return []
        return [
            {
                "id": v.get("id"),
                "label": str(v.get("label") or ""),
                "subagent_type": str(v.get("subagent_type") or ""),
                "status": str(v.get("status") or "running"),
                "tools_count": int(v.get("tools_count") or 0),
                "elapsed": int(v.get("elapsed") or 0),
            }
            for v in views
        ]

    def _broadcast_fleet(self, force: bool = False) -> None:
        """fleet 快照变化才广播（指纹比对）；force 用于回合收尾定格终态。"""
        snap = self._fleet_snapshot()
        sig = tuple(
            (a["id"], a["status"], a["tools_count"], a["elapsed"]) for a in snap
        )
        if not force and sig == self._fleet_sig:
            return
        self._fleet_sig = sig
        self.broadcast(protocol.serve_fleet(snap))

    async def _fleet_ticker(self) -> None:
        """回合内轮询 fleet 快照（父 agent 等工具时不 yield 事件，只能靠拍）。"""
        while True:
            await asyncio.sleep(_FLEET_TICK)
            self._broadcast_fleet()

    # ── 广播 / 入队 ──────────────────────────────────────────────

    def broadcast(self, obj: dict) -> None:
        """向全部客户端广播（只入队，不发送——发送由各自 downlink 独占）。"""
        for client in list(self._clients.values()):
            self._enqueue(client, obj)

    def _enqueue(self, client: Client, obj: dict) -> None:
        client.queue.put_nowait(obj)

    async def _downlink(self, client: Client) -> None:
        """客户端专属发送任务：唯一持有 ws.send_json 的协程。"""
        try:
            while True:
                obj = await client.queue.get()
                await client.ws.send_json(obj)
        except asyncio.CancelledError:
            pass
        except Exception:
            _log.exception("ws downlink failed; client dropped")

    # ── 回合驱动 ─────────────────────────────────────────────────

    def submit(
        self,
        text: str,
        msg_id: str = "",
        attachments: Optional[list[str]] = None,
        synthetic: bool = False,
    ) -> bool:
        """用户消息入队（任一客户端可发；回合串行消费）。

        ``msg_id`` 至少一次投递闭环：带上即**收到即回执**（``message_ack``,
        不等 worker 出队跑回合——客户端据此探测半开连接）；重复的
        ``msg_id``（重连重发）不再入队（回合不跑两遍）但**仍回执**（无
        副作用的纯重放）。空 ``msg_id`` = 存量客户端，走原路径零改动。

        ``attachments``：随消息引用的上传 id（/api/upload 预传）——按注册
        表解析成多模态 content parts 入队；空/无效 = 纯文本快路径（content
        恒为 ``str``）。纯文本 + 无有效附件才拒绝（行为与扩展前一致）。
        ``synthetic``：agent 自己在回合边界推进的合成回合（goal 阶段指令），
        不来自任何客户端——端据此把它渲染成夹注而非用户气泡。
        返回是否真正入队。
        """
        content = self._compose(text, list(attachments or []))
        # 空文本且（无附件 / 附件解析不出内容）→ 拒绝（同扩展前：不回执）
        if not (text and text.strip()) and not (
            isinstance(content, list) and content
        ):
            return False
        if msg_id:
            if msg_id in self._seen_msg_ids:
                self._seen_msg_ids.move_to_end(msg_id)
                self.broadcast(protocol.message_ack(msg_id))
                _log.info("duplicate msg_id %s dropped (re-sent by client)", msg_id)
                return False
            self._seen_msg_ids[msg_id] = None
            while len(self._seen_msg_ids) > _MSG_ID_CACHE:
                self._seen_msg_ids.popitem(last=False)
            self.broadcast(protocol.message_ack(msg_id))
        self._queue.put_nowait(_Pending(text, content, synthetic=synthetic))
        return True

    # ── 上传附件（/api/upload 产物；submit 按 id 解析成 content）───────

    def register_upload(self, upload: Upload) -> str:
        """登记一次上传并返回注册 id。调用方负责填好内容（data_url/path）。"""
        upload.id = uuid.uuid4().hex[:12]
        self._uploads[upload.id] = upload
        return upload.id

    def get_upload(self, upload_id: str) -> Optional[Upload]:
        """按 id 取上传记录（供 api 删除/校验）。"""
        return self._uploads.get(upload_id)

    def remove_upload(self, upload_id: str) -> bool:
        """撤销一次上传（FE 取消待发）：删盘上文件 + 出注册表。"""
        upload = self._uploads.pop(upload_id, None)
        if upload is None:
            return False
        if upload.kind == "file" and upload.path:
            self._remove_file_dir(Path(upload.path))
        return True

    def discard_uploads(self) -> None:
        """清空上传区（会话新建/删除/切区/停服调用）。幂等、绝不上抛。"""
        if not self._uploads:
            return
        dirs: set[Path] = set()
        for upload in self._uploads.values():
            if upload.kind == "file" and upload.path:
                try:
                    dirs.add(Path(upload.path).parent)
                    Path(upload.path).unlink(missing_ok=True)
                except OSError:
                    _log.warning("upload cleanup failed: %s", upload.path)
        for d in dirs:
            try:
                if d.is_dir():
                    shutil.rmtree(d, ignore_errors=True)
            except OSError:
                _log.warning("upload dir cleanup failed: %s", d)
        self._uploads.clear()

    @staticmethod
    def _remove_file_dir(path: Path) -> None:
        """删单个上传文件；其父目录若空则一并删（不留空的会话上传目录）。"""
        try:
            path.unlink(missing_ok=True)
            parent = path.parent
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
        except OSError:
            _log.warning("upload remove failed: %s", path)

    def _compose(self, text: str, attachments: list[str]):
        """按上传注册表把 (text, 附件 id) 合成 content。

        无有效附件 → 返回原 ``text``（纯文本快路径）；有 → 返回 parts 列表
        （text part + 每图一个 ``image_url`` + 每文件一个 ``openx_file``）。
        每类防呆取前 N 个，超出静默丢弃（前端已限，服务端兜底）。
        """
        resolved = [self._uploads[a] for a in attachments if a in self._uploads]
        if not resolved:
            return text
        images = [u for u in resolved if u.kind == "image"][:_MAX_IMG_PER_MSG]
        files = [u for u in resolved if u.kind == "file"][:_MAX_FILE_PER_MSG]
        parts: list[dict] = []
        if text and text.strip():
            parts.append({"type": "text", "text": text})
        for u in images:
            parts.append({
                "type": "image_url",
                "image_url": {"url": u.data_url, "detail": "auto"},
            })
        for u in files:
            parts.append({
                "type": "openx_file",
                "name": u.name,
                "size": u.size,
                "mime": u.mime,
                "relPath": u.rel_path,
            })
        return parts

    def interrupt(self) -> None:
        """打断当前回合（Web 的 Esc）：cancel _turn_task。

        先经中断控制器登记来源，让取消处理分支能把 checkpoint 的 reason
        记成 ``esc``。客户端重复打断**不会**升级为强制退出——那是 CLI
        信号路径才有的语义，服务端绝不该因为几次点击就把进程干掉。
        """
        ctl = getattr(self.agent, "interrupt", None)
        if ctl is not None:
            try:
                ctl.request("client")
                return          # 控制器会取消登记过的回合任务
            except Exception:
                pass
        task = self._turn_task
        if task is not None and not task.done():
            task.cancel()

    async def _worker(self) -> None:
        """串行回合循环：每条消息 await 一个 _run_turn 子任务。"""
        while True:
            pending = await self._queue.get()
            self._turn_task = asyncio.ensure_future(self._run_turn(pending))
            # 容灾：把本回合任务登记为中断取消目标（interrupt() 经控制器取消）
            set_target = getattr(self.agent, "set_interrupt_target", None)
            if callable(set_target):
                try:
                    set_target(self._turn_task)
                except Exception:
                    pass
            try:
                await self._turn_task
            finally:
                self._turn_task = None
                clear = getattr(self.agent, "clear_interrupt", None)
                if callable(clear):
                    try:
                        clear()
                    except Exception:
                        pass

    async def _run_turn(self, pending: "_Pending") -> None:
        """跑一轮：stream_run 事件投影广播 + 终局 result / interrupted。"""
        from ...agent import ToolResultEvent

        text = pending.text
        started = time.monotonic()
        self._live_events = []
        # 回合级工具计时表归零：call_id 跨回合复用是小概率事件，但脏起点
        # 会让耗时变成"上一轮到这个点"的胡话，宁可清空重记。
        self._tool_starts.clear()
        self._tool_starts_by_name.clear()
        # 本回合已跑到的工具往返数（goal 目标卡上的实时 loop 计数）
        self._live_round = 0
        # 带附件/多模态时广播 content（端据此渲染缩略图与文件 chip）；
        # 纯文本事件不含 content 键（与存量逐字节一致）。
        # 合成回合（goal 的阶段指令）另带 synthetic：``text`` 换成一行给人
        # 看的阶段标签——那段指令正文是写给模型的，不该出现在转录里冒充
        # 用户提问（端据此渲染夹注而不是用户气泡）。
        shown = text
        if pending.synthetic:
            shown = self._goal_announce()
        event = (
            protocol.user_message(shown, synthetic=pending.synthetic)
            if isinstance(pending.content, str)
            else protocol.user_message(
                shown, content=pending.content, synthetic=pending.synthetic,
            )
        )
        self._live_user = event
        self.broadcast(event)
        # ── 斜杠命令（web 端对齐 CLI REPL）────────────────────────
        # 与终端同一注册表分发（内置 + skill + 插件命令）；输出经捕获
        # console 落成 text_delta 广播。命令不产生模型回合——直接收尾。
        # 自带兜底：分发自身崩溃也要广播 result，绝不把 worker 卡在忙态。
        if text.startswith("/"):
            try:
                await self._run_slash_command(text, started)
            except Exception as e:  # noqa: BLE001
                _log.exception("slash dispatch failed for /%s", text[1:].split()[0] if text[1:].split() else "?")
                self.broadcast(self._result_event(
                    started, error=f"slash dispatch failed: {type(e).__name__}: {e}"
                ))
            # `/goal` 起跑后的第一拍（目标澄清指令）由 agent 交回，排进队列
            self._advance_goal()
            return
        # ── UserPromptSubmit 用户钩子（对齐 CLI REPL，Phase 5）─────
        # 提示词送达模型之前的最后一道关卡：策略钩子可整条驳回本次提问
        # （blocked → 广播阻断说明 + result 收尾，不跑回合）。钩子自身
        # 故障一律降级放行——绝不让钩子系统锁死 web 会话。此处阻断走
        # text_delta：user_message 已把前端置为流式态，说明文字随 result
        # 一并提交成回复。
        hooks = getattr(self.agent, "hooks", None)
        if hooks is not None and callable(getattr(hooks, "has_hooks", None)) \
                and hooks.has_hooks("UserPromptSubmit"):
            from ...kernel.audit.hooks import build_userprompt_payload

            try:
                outcome = await hooks.run(
                    "UserPromptSubmit",
                    build_userprompt_payload(
                        text,
                        workspace=hooks.workspace,
                        session_id=hooks.session_id,
                    ),
                )
            except Exception:
                outcome = None
            if outcome is not None:
                for w in outcome.warnings:
                    _log.warning("UserPromptSubmit hook: %s", w)
                if outcome.blocked:
                    self.broadcast(protocol.text_delta(
                        f"⛔ 提问被 UserPromptSubmit 钩子拦截：{outcome.reason}"
                    ))
                    self.broadcast(self._result_event(
                        started, error=f"blocked by hook: {outcome.reason}"
                    ))
                    self._live_user = None
                    return
        # 子 agent 视图按回合隔离（镜像 CLI StreamingService.start 的
        # fleet.reset()）：上轮委派的子代理不该挂在本轮任务流里
        fleet = getattr(self.agent, "fleet", None)
        if fleet is not None:
            try:
                fleet.reset()
            except Exception:
                pass  # 视图重置失败不阻断回合
        # 指纹初始化为「空快照」：本轮无子代理时 ticker 一条都不发
        self._fleet_sig = ()
        self._fleet_task = asyncio.ensure_future(self._fleet_ticker())
        try:
            async for ev in self.agent.stream_run(pending.content):
                # 产物：写类工具入参 → artifact 增量广播（右侧面板实时增长）
                for tool, path in self._artifacts_of(ev):
                    art = protocol.artifact(path, tool)
                    self._live_events.append(art)
                    self.broadcast(art)
                # 执行计划：todo_write / goal_plan 收尾即广播全量快照
                # （任务是状态不是增量；goal_plan 也往 agent.todos 里写）
                if isinstance(ev, ToolResultEvent) and ev.name in (
                    "todo_write", "goal_plan",
                ):
                    self._broadcast_todos()
                # goal 三个阶段闸门（澄清/计划/比对）收尾 → 目标卡跟着翻页
                if isinstance(ev, ToolResultEvent) and str(
                    getattr(ev, "name", "")
                ).startswith("goal_"):
                    self._broadcast_goal()
                projected = self._project(ev)
                if projected is None:
                    continue
                # loop 计数：工具事件自带本回合第几轮（agent 填的 round），
                # 取高水位——并行批次里同轮多个调用不会把计数抬高
                round_no = int(projected.get("round") or 0)
                if round_no > self._live_round:
                    self._live_round = round_no
                    self._broadcast_goal(self._live_round)
                self._live_events.append(projected)
                self.broadcast(projected)
            self.broadcast(self._result_event(started))
        except asyncio.CancelledError:
            # 客户端 interrupt：先把在途进展落成可续跑的 checkpoint（在途轮
            # 的结果未知，续跑绝不重跑），再广播并正常返回，不毒死 worker
            try:
                self.agent.flush_checkpoint("client")
            except Exception:
                _log.debug("checkpoint flush on interrupt failed", exc_info=True)
            self.broadcast(protocol.turn_interrupted("client"))
            _log.info("turn interrupted by client")
        except Exception as e:
            _log.exception("turn failed")
            self.broadcast(self._result_event(started, error=f"{type(e).__name__}: {e}"))
        finally:
            if self._fleet_task is not None:
                self._fleet_task.cancel()
                self._fleet_task = None
            # 定格子 agent 终态（最后一拍可能错过 done/error 翻转）；
            # 本轮从未出现过子代理则不发（空事件只是噪声）
            if fleet is not None and (self._fleet_sig or self._fleet_snapshot()):
                self._broadcast_fleet(force=True)
            self._live_user = None
            self._live_events = []
        # 回合正常收口 → Goal 模式的下一拍（阶段推进 / 未推进提醒）。
        # 打断路径下 agent 不会写入 pending_turn，这里取到的就是 None，
        # 因此打断后绝不会凭空起一轮。
        self._advance_goal()

    def _goal_announce(self) -> str:
        """合成回合的一行阶段标签（给人看，不是发给模型的指令正文）。

        与 CLI 的 ``◎ Goal · 执行 · 尝试 2/3 · 自动推进`` 同一句话——两端看到
        的"目标在推进"必须是同一件事。状态机没在跑时退回一句中性提示（理论上
        不会发生：合成回合只在目标还开着时才会被排进队列）。
        """
        from ...ui._style import MARK_GOAL

        goal = getattr(self.agent, "goal", None)
        progress = getattr(goal, "progress", "") if goal is not None else ""
        return f"{MARK_GOAL} goal · {progress} · 自动推进 / auto" if progress else (
            f"{MARK_GOAL} goal · 自动推进 / auto"
        )

    def _advance_goal(self) -> None:
        """把 agent 交回的合成回合排进队列（goal 三段式的下一拍）。

        与 CLI REPL 同一条纪律：推进指令由 agent 在回合边界写入
        （``goal_after_turn``），端只负责送进去。这里**不另发提示行**——那行
        阶段标签随合成回合的 ``user_message``（带 ``synthetic``）一起下发，
        端渲染成夹注；早先在这里发 ``text_delta`` 的写法是死的：那一刻前一
        回合的 ``result`` 已经广播、端不再是流式态，前端会直接丢弃非会话态的
        text_delta（见 ``web/app.js``），浏览器里永远看不到它。

        末尾的 ``_broadcast_goal()`` 负责把刚翻过的阶段 / 新累计的 loop 轮数
        推到目标卡上（打断路径下 ``pending_turn`` 为 None，照样会广播——
        面板看到的是"停在哪个阶段"，这是事实）。
        """
        self._broadcast_goal()
        take = getattr(self.agent, "take_pending_turn", None)
        if not callable(take):
            return
        pending = take()
        if not pending:
            return
        self.submit(pending, synthetic=True)

    async def _run_slash_command(self, text: str, started: float) -> None:
        """web 端斜杠命令：CLI 注册表分发 → 捕获输出 → 广播成一条回复。

        交互式输入在 web 端不可用：``_SlashConsole`` 把 ``select_async`` /
        ``ask_text_async`` / ``_interactive_select`` 换成干净报错（命令中性
        收尾），绝不读服务进程的 stdin、绝不阻塞事件循环。命令异常不毒死
        worker（与模型回合同一条纪律）。
        """
        from ..cli import commands as commands_mod

        cmd = text[1:].strip().split()
        name = cmd[0].lower()
        args = cmd[1:]
        con = self._slash_console()
        result: Optional[bool] = True  # 异常路径已产出警告行，视为已处理

        try:
            result = await commands_mod.handle_slash_command(name, self.agent, con, args)
        except _WebInputNeeded:
            con.print_warning(
                f"/{name} 需要交互式输入，web 端暂不支持——请在终端 REPL 使用。"
            )
        except Exception as e:  # noqa: BLE001  命令崩溃不毒死 worker
            _log.exception("slash command /%s failed", name)
            con.print_error(f"/{name} 执行失败：{type(e).__name__}: {e}")

        if result is None:
            con.print_warning(f"Unknown command: /{name}. Try /help")
        elif result is False:
            con.print_info("/exit 属于终端动作，web 会话忽略之。")

        output = con.take_output().strip("\n")
        if output:
            ev = protocol.text_delta(output)
            self._live_events.append(ev)
            self.broadcast(ev)
        self.broadcast(self._result_event(started))

    def _slash_console(self):
        """捕获型 console（会话级缓存）：所有 print 落 StringIO，take_output 取走。"""
        con = getattr(self, "_slash_console_cache", None)
        if con is None:
            from ...ui.console import Console

            con = _SlashConsole(config=self.agent.config)
            self._slash_console_cache = con
        return con

    def _result_event(self, started: float, error: str = "") -> dict:
        """终局事件：镜像 single_shot 的 result 形状（同 schema）。

        ``usage`` 是**会话累计**口径（与 CLI 一致）；serve 额外带上缓存与
        插件预算两个累计字段——任务流要能回答"这轮花了多少"，而 only
        input/output 会漏掉缓存命中与装配预算。
        """
        usage = {
            "input_tokens": getattr(self.agent, "total_input_tokens", 0),
            "output_tokens": getattr(self.agent, "total_output_tokens", 0),
            "cached_tokens": getattr(self.agent, "total_cached_tokens", 0),
            "plugin_tokens": getattr(self.agent, "total_plugin_tokens", 0),
        }
        return protocol.result_event(
            None if error else "",
            bool(error),
            int((time.monotonic() - started) * 1000),
            getattr(self.agent, "last_tool_rounds", 0),
            getattr(self.agent, "session_id", ""),
            usage,
            error=error,
        )

    # ── 事件投影 ─────────────────────────────────────────────────

    def _project(self, ev: Any) -> Optional[dict]:
        """stream_run 事件 → 协议下行事件；不可展示者返回 None。

        文本 token 剥 rich 标签（压缩提示等）；tool 事件截断输出上限，
        并补**服务端实测**的配对键与耗时（任务流据此分组/配对/报耗时）。
        文本操作（``edit_file`` / ``write_file``）另带 ``diff`` 载荷：行已由
        ``ui/_diff.py`` 分类好，前端只负责挂 CSS 类——同一个变更在行内、
        全屏、浏览器三处不该出现三种颜色判定。
        """
        from ...agent import ToolResultEvent, ToolStartEvent
        from ...llm import StreamReasoning
        from ...ui._diff import TEXT_OP_TOOLS, diff_payload, output_payload

        if isinstance(ev, ToolStartEvent):
            # 展示字段（摘要 / 目标路径）由入参派生后同行下发——端不再只
            # 看到一个光秃秃的工具名，任务流与上下文面板才有真实内容。
            from .api import tool_display

            summary, target = tool_display(ev.name, ev.arguments)
            call_id = str(getattr(ev, "call_id", "") or "")
            self._note_tool_start(call_id, ev.name)
            preview = self._preview_text_op(ev.name, ev.arguments)
            return protocol.tool_use(
                ev.name, summary, target,
                call_id=call_id,
                round=int(getattr(ev, "round", 0) or 0),
                diff=diff_payload(preview) if preview else None,
            )
        if isinstance(ev, ToolResultEvent):
            output = ev.output or ""
            full = len(output)
            clipped = output[:_STREAM_TOOL_OUTPUT_LIMIT]
            # 退路：预览没探到（文件过大 / 无 tools 表 / 探测失败）但结果里
            # 自带 unified diff 时，仍按 diff 语义分类下发。出错不下发——
            # 失败意味着那个变更并未发生（同行内与全屏的纪律）。
            diff = None
            if not ev.is_error and ev.name in TEXT_OP_TOOLS:
                diff = output_payload(clipped, is_diff=True)
            return protocol.tool_result(
                ev.name,
                ev.is_error,
                clipped,
                call_id=str(getattr(ev, "call_id", "") or ""),
                round=int(getattr(ev, "round", 0) or 0),
                duration_ms=self._note_tool_result(
                    str(getattr(ev, "call_id", "") or ""), ev.name
                ),
                output_chars=full,
                truncated=full > len(clipped),
                diff=diff,
            )
        if isinstance(ev, StreamReasoning):
            return protocol.thinking_delta(ev.text)
        if isinstance(ev, str):
            text = _RICH_TAG.sub("", ev)
            if text:
                return protocol.text_delta(text)
        return None

    def _preview_text_op(self, name: str, arguments: str) -> Optional[tuple]:
        """文本操作的变更预览 ``(path, old, new)``（只读、fail-open）。

        与行内 ``StreamingService`` / 全屏 ``TuiStream`` 的同名探测逐条同纪律：
        经 agent 自己的 tools 表取工具实例、调它的 ``preview_diff(args)``
        （base 默认 None，仅写类工具覆写，且与 ``execute`` 的校验语义严格
        镜像）。ToolStart 发生在执行**之前**，所以此刻取到的是真实"变更前"
        内容。无 tools 表 / 坏 JSON / 探测抛错 → None（前端退回纯输出渲染），
        装饰性的预览绝不该让事件面消失。
        """
        tools = getattr(self.agent, "tools", None)
        if not isinstance(tools, dict):
            return None
        try:
            tool = tools.get(name)
            if tool is None:
                return None
            preview = getattr(tool, "preview_diff", None)
            if preview is None:
                return None
            try:
                args = json.loads(arguments) if arguments else {}
            except (ValueError, TypeError):
                return None
            if not isinstance(args, dict):
                return None
            result = preview(args)
        except Exception:
            return None
        if not result:
            return None
        try:
            path, old, new = result
        except (TypeError, ValueError):
            return None
        return (str(path), str(old), str(new))

    def _note_tool_start(self, call_id: str, name: str) -> None:
        """记一次工具开始的时刻（测耗时用）；键缺 id 时退化为工具名队列。"""
        now = time.monotonic()
        if call_id:
            self._tool_starts[call_id] = now
        else:
            self._tool_starts_by_name.setdefault(name, []).append(now)

    def _note_tool_result(self, call_id: str, name: str) -> Optional[int]:
        """取本次工具耗时（毫秒）。测不到起点 → None（协议侧不出现该键）。

        缺 ``call_id`` 的存量 agent 按工具名 FIFO 配对——同批并行同名
        工具可能错配，故只在没有 id 时才走这条路，宁可近似也不留空。
        """
        start: Optional[float] = None
        if call_id:
            start = self._tool_starts.pop(call_id, None)
        if start is None:
            queue = self._tool_starts_by_name.get(name) or []
            if queue:
                start = queue.pop(0)
        if start is None:
            return None
        return max(0, int((time.monotonic() - start) * 1000))

    def _artifacts_of(self, ev: Any) -> list[tuple[str, str]]:
        """写类工具事件 → ``[(tool, path), ...]``；非写工具返回 ``[]``。

        产物的实时源。与复盘端点（``api.artifacts_get``）共用提取函数，
        保证"进行中看到的"与"回头复盘看到的"是同一口径——两处都从工具
        入参派生，内核本身没有 artifact 概念。
        """
        from ...agent import ToolStartEvent
        from .api import _paths_from_tool_calls

        if not isinstance(ev, ToolStartEvent):
            return []
        name = str(getattr(ev, "name", "") or "")
        args = getattr(ev, "arguments", "")
        return [(name, p) for p in _paths_from_tool_calls(name, args)]

    def _history_messages(self) -> list:
        """attach 快照的历史消息（agent.history.messages，可能为空）。"""
        history = getattr(self.agent, "history", None)
        messages = getattr(history, "messages", None)
        return list(messages) if messages else []


if __name__ == "__main__":
    import asyncio

    from ...agent import ToolResultEvent, ToolStartEvent

    # 自检：投影 + attach 快照 + 串行回合 + interrupt（假 agent + 假 WS）
    class _FakeWS:
        def __init__(self):
            self.sent: list = []

        async def send_json(self, obj):
            self.sent.append(obj)

    class _FakeHistory:
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello!"},
        ]

    class _FakeAgent:
        session_id = "sess"
        history = _FakeHistory()
        tools = {"read_file": 1, "write_file": 1}
        last_tool_rounds = 2
        total_input_tokens = 10
        total_output_tokens = 4
        slow = False

        class _Cfg:
            model = "fake-model"

        config = _Cfg()

        async def stream_run(self, text):
            if self.slow:
                yield "Hel"
                await asyncio.sleep(0.3)  # 回合未完成，供 live-attach 测试
            yield "lo"
            yield ToolStartEvent(name="read_file", arguments='{"path": "x"}')
            yield ToolResultEvent(name="read_file", output="contents", is_error=False)
            yield "\n\n[dim]● Compacting conversation…[/dim]\n"

    async def _check() -> None:
        agent = _FakeAgent()
        session = ServeSession(agent)
        session.start()
        # attach：init + history + 无 live 缓冲
        ws = _FakeWS()
        session.attach(ws)
        await asyncio.sleep(0)  # 让 downlink 任务跑一帧
        kinds = [e["type"] for e in ws.sent]
        assert kinds == ["system", "history"], kinds  # init 是 system 子类
        assert ws.sent[0]["subtype"] == "init" and ws.sent[0]["model"] == "fake-model"
        assert len(ws.sent[1]["messages"]) == 2

        # 回合：user_message → text_delta → tool_use/tool_result → result
        ws.sent.clear()
        session.submit("do it")
        await asyncio.sleep(0.05)
        types = [e["type"] for e in ws.sent]
        assert types[0] == "user_message", types
        assert "text_delta" in types and "tool_use" in types
        # [dim] 标签被剥：合并 text_delta 后不含 '[dim]'
        all_text = "".join(e.get("text", "") for e in ws.sent if e["type"] == "text_delta")
        assert "[dim]" not in all_text and "● Compacting" in all_text
        assert types[-1] == "result" and ws.sent[-1]["subtype"] == "success"
        # 不带 msg_id 的存量消息：无回执、不去重（零行为改动）
        assert "message_ack" not in types

        # msg_id 至少一次闭环：收到即回执；重发同 id 去重（只跑一轮）
        # 但仍回执（客户端清 pending）。
        ws.sent.clear()
        assert session.submit("again", "m1") is True
        await asyncio.sleep(0)
        assert any(e["type"] == "message_ack" and e["msg_id"] == "m1"
                   for e in ws.sent)            # 回执先于回合（worker 未跑）
        assert session.submit("again", "m1") is False
        await asyncio.sleep(0.05)
        acks = [e for e in ws.sent if e["type"] == "message_ack" and e["msg_id"] == "m1"]
        results = [e for e in ws.sent if e["type"] == "result"]
        assert len(acks) == 2 and len(results) == 1, (len(acks), len(results))

        # 回合进行中 attach：慢 agent 先 yield 一个 token 即挂起，此时
        # _live_user/_live_events 未清——迟到客户端应看到 live 快照
        agent.slow = True
        ws.sent.clear()
        session.submit("slow turn")
        await asyncio.sleep(0.05)  # 首个 token 已广播，回合仍挂起
        ws2 = _FakeWS()
        session.attach(ws2)
        await asyncio.sleep(0)
        sent2 = [e["type"] for e in ws2.sent]
        assert "user_message" in sent2 and "text_delta" in sent2, sent2
        await asyncio.sleep(0.35)  # 回合跑完
        agent.slow = False

        # interrupt：回合被打断广播 interrupted，worker 仍活
        ws.sent.clear()
        agent.slow = True
        session.submit("interrupt me")
        await asyncio.sleep(0.05)
        session.interrupt()
        await asyncio.sleep(0.05)
        assert "interrupted" in [e["type"] for e in ws.sent]
        agent.slow = False
        session.submit("after interrupt")
        await asyncio.sleep(0.05)
        assert [e["type"] for e in ws.sent][-1] == "result"  # worker 未毒死
        session.stop()

    asyncio.run(_check())

    # LRU 上限（纯数据测试：不起 worker——submit 只入队+记缓存，无任务产生；
    # 起了 worker 会排 300 个真回合，与收尾的 stop()/cancel 交错出假死）
    idle = ServeSession(_FakeAgent())
    for i in range(300):
        idle.submit(f"bulk {i}", f"b{i}")
    assert len(idle._seen_msg_ids) == _MSG_ID_CACHE
    assert "b0" not in idle._seen_msg_ids       # 最旧被淘汰
    assert idle.submit("dup", "b299") is False   # 最新仍在 → 去重
    assert idle.submit("dup", "b0") is True      # 淘汰过的 → 当新消息

    # 投影剥离测试（纯函数，无需事件循环）
    session = ServeSession(_FakeAgent())
    assert session._project("plain") == {"type": "text_delta", "text": "plain"}
    assert session._project("[dim][/dim]") is None            # 剥净 → 不广播
    assert session._project("[dim]x[/dim]") == {"type": "text_delta", "text": "x"}
    assert session._project("a[red]b[/red]c")["text"] == "abc"
    assert session._project(123) is None                     # 不可投影
    print("openx/app/serve/session.py OK ✓")
