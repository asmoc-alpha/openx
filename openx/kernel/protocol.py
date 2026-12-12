"""会话协议 P1 —— 线格式 schema 的单一真源（标准三载体）。

下行事件与既有 stream-json 输出**逐字段一致**（存量消费者零改动），
``init`` 增 ``protocol_version``；新增 ``permission_request`` 下行。
上行 P1 只收 ``permission_response``；未知类型容忍（前向兼容，回报
``UplinkUnknown``），畸形行返回 ``None`` 由调用方记日志。

serve 扩展（P4，additive、版本不变）：下行新增 ``history`` 会话快照与
``result`` 终局事件；``permission_request`` 增 ``can_remember`` 可选字段
（Web 弹窗显示"记住"选项）；上行新增 ``message`` / ``interrupt`` 意图。
headless 的 ``_NdjsonPermissionBridge`` 按 isinstance 忽略新类型，向后兼容。

事件信封（``Event``）：协议 = 账本的外化--内核 ``emit()`` 记账的信封
条目去掉簿记字段就是下行事件；回放 = 把存储的事件再发一遍，复盘回放
与实时观看共用同一 schema。

设计纪律：核心 schema 是内核不变量——插件/客户端只能加命名空间扩展
字段，不能改核心字段；版本演进规则收敛在 :func:`negotiate` 一处。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Optional, Union

# P1：严格相等。未来minor 演进时在此放宽（如 client <= server 且同 major）。
PROTOCOL_VERSION = 1

# 上行 message 的 attachments（上传 id）上限：图/文件数太多会撑爆单轮
# 上下文，也防脏值撑开解析缓存。单个 id 超 64 视为脏值丢弃。
_MAX_ATTACHMENTS = 12


# ── 事件信封（K2a）：账本条目 = 协议下行事件的超集 ────────────────


@dataclass
class Event:
    """事件信封：内核记账（emit）的唯一条目形态。

    信封 = 协议事件（``payload``，自含 type，下行原样发出）+ 簿记字段
    （seq/ts/session/digest）+ 因果与归因（cause/origin）。协议 = 账本的
    外化：下行就是信封的 payload 投影，两者共用同一 schema，不另造格式。
    """

    seq: int                      # 会话内单调递增（attach_ledger 时续起）
    ts: float
    session: str
    type: str                     # 事件族：text_delta / tool_use / registered / ...
    payload: dict[str, Any]       # 完整协议事件（自含 type）
    cause: Optional[int] = None   # 因果前驱 seq（tool_result.cause = tool_use.seq）
    origin: str = "kernel"        # 归因：user | model | plugin:<id> | kernel
    digest: str = ""              # h(prev_digest || canonical(本条))；只填不校验

    def to_line(self) -> dict[str, Any]:
        """账本行：信封全字段（会话 JSONL 的一行）。"""
        return {
            "seq": self.seq,
            "ts": self.ts,
            "session": self.session,
            "type": self.type,
            "payload": self.payload,
            "cause": self.cause,
            "origin": self.origin,
            "digest": self.digest,
        }


def project(event: Event) -> dict[str, Any]:
    """下行投影：信封 -> 协议事件（payload 原样，存量消费者零改动）。"""
    return dict(event.payload)


def canonical_event(event: Event) -> str:
    """规范序列化（键排序、紧凑分隔、不含 digest）--digest 计算与审计
    比对共用。摘要不覆盖自身：digest 字段不参与本条摘要。"""
    line = event.to_line()
    line.pop("digest", None)
    return json.dumps(
        line, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), default=str,
    )


def digest_of(prev_digest: str, event: Event) -> str:
    """轻量哈希链：h(prev || canonical(event))。

    强度取舍：目标是事后审计*可发现*，不是密码学对抗--单链摘要即可，
    不引签名、不引外部信任锚。校验工具见 ``kernel/ledger.py::verify_chain``
    （K5）：扫描账本复算本链，断裂处可发现中段篡改/删除。
    """
    blob = (prev_digest + canonical_event(event)).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


# ── 决策事件族（K5，§3.2）：跨会话事实，落**全局账本** ────────────
#
# 决策与转录/控制/容灾/组合事件的归属不同：晋升、退场、回滚、棘轮收紧
# 是跨会话事实，塞进任一会话都是错误归属（§3.2）。族成员全文上全局账本
# ``~/.openx/ledger.jsonl``；会话账本只留 ``decision_ref`` 引用（D1，不复制
# 内容）。族常量是单一真源--新增决策事件改这里一处。
DECISION_EVENTS: frozenset[str] = frozenset({
    "plugin_promoted",
    "plugin_rolled_back",
    "scaffold_retired",
    "scaffold_restored",
    "ratchet_tightened",
})



# ── 下行（server → client）──────────────────────────────────────

def init_event(session_id: str, model: str, tools: list[str]) -> dict[str, Any]:
    """开场事件：存量字段 + protocol_version。"""
    return {
        "type": "system",
        "subtype": "init",
        "protocol_version": PROTOCOL_VERSION,
        "session_id": session_id,
        "model": model,
        "tools": tools,
    }


def text_delta(text: str) -> dict[str, Any]:
    return {"type": "text_delta", "text": text}


def thinking_delta(text: str) -> dict[str, Any]:
    return {"type": "thinking_delta", "text": text}


def tool_use(
    name: str,
    args_summary: str = "",
    target: str = "",
    call_id: str = "",
    round: int = 0,
    diff: Optional[dict] = None,
) -> dict[str, Any]:
    """一次工具调用开始（可选携带**派生**的展示字段）。

    - ``args_summary``：一行人类可读摘要（shell 完整命令 / 路径 / 搜索模式）；
    - ``target``：目标型工具的主要路径（读、写、glob、列目录等），供 Web
      右栏「上下文」面板收录；非目标型工具为空串。
    - ``call_id``：模型给的 tool_call id（配对键）。**并行批次里同名工具
      会有多个**，缺了它端只能按"同名后进先出"猜，耗时会张冠李戴。
    - ``round``：本回合第几次模型请求产生的调用（任务流按它分组）。
    - ``diff``：文本操作的变更预览载荷（``path`` / ``added`` / ``removed`` /
      ``rows``，见 ``ui/_diff.diff_payload``）。行已由服务端**分类**好
      （``kind`` = add/del/hunk/ctx/more）——前端不认识 diff 语法，只把它
      映射成 CSS 类。探测不到 → **不出现该键**。

    展示字段由 serve 从工具入参**派生**后下发，**不原样回传入参**——
    ``write_file`` 的 ``content`` 可能含整个文件，会把每条下行事件撑大；
    产物路径另走 ``artifact`` 单发事件。可选、默认空/0——既有 NDJSON
    消费者零改动（headless stream-json 不传即不带信息）。
    """
    ev: dict[str, Any] = {
        "type": "tool_use",
        "name": name,
        "args_summary": args_summary,
        "target": target,
        "call_id": call_id,
        "round": int(round),
    }
    if diff is not None:
        ev["diff"] = diff
    return ev


def artifact(path: str, tool: str) -> dict[str, Any]:
    """serve 下行：一次写工具产出的文件（产物面板的增量源）。

    OpenX 内核没有 artifact 概念，产物是**读侧派生**：serve 从写类工具的
    入参抽 path 后单发此事件。不塞进 ``tool_use``——``write_file`` 的入参
    可能含整个文件内容，会把每条下行事件撑大；产物面板只需要路径。
    """
    return {"type": "artifact", "path": path, "tool": tool}


def tool_result(
    name: str,
    is_error: bool,
    output: str,
    call_id: str = "",
    round: int = 0,
    duration_ms: Optional[int] = None,
    output_chars: int = 0,
    truncated: bool = False,
    diff: Optional[dict] = None,
) -> dict[str, Any]:
    """一次工具调用结束（serve 增量：配对键 + 服务端实测耗时）。

    - ``call_id`` / ``round``：与同批 ``tool_use`` 对齐的配对键与轮次；
    - ``duration_ms``：**服务端**实测（tool_use 到达 → tool_result 到达）。
      未知时**不出现该键**——绝不填 0 冒充"瞬间完成"，端据此区分
      "很快"和"没测到"；
    - ``output_chars``：截断前的原始字符数（``output`` 已按传输上限截断）；
    - ``truncated``：``output`` 是否被截断。
    - ``diff``：``{"rows": [{kind, text}, …]}``——预览探测失败时的退路：把
      ``output`` 里自带的那段 unified diff 分类后下发（无 ``path`` /
      ``added`` / ``removed``，因为这条路上确实不知道）。出错时不下发：
      未发生的变更不许展示。

    后五项可选、默认不带（``duration_ms`` / ``diff`` 为 None 时省略），
    既有 NDJSON 消费者零改动。
    """
    ev: dict[str, Any] = {
        "type": "tool_result",
        "name": name,
        "is_error": is_error,
        "output": output,
        "call_id": call_id,
        "round": int(round),
        "output_chars": int(output_chars),
        "truncated": bool(truncated),
    }
    if duration_ms is not None:
        ev["duration_ms"] = int(duration_ms)
    if diff is not None:
        ev["diff"] = diff
    return ev


def interaction(
    kind: str,
    phase: str,
    request_id: str = "",
    tool: str = "",
    detail: str = "",
    outcome: str = "",
) -> dict[str, Any]:
    """一次**需要人处理**的交互（serve 扩展）：打开 / 关闭 + 结果。

    任务面板最缺的一格信息是"卡在哪、为什么停"。轮次状态机只看
    stream_run 事件时，权限弹窗挂着与"工具正在跑"长得一模一样；本事件
    让人工闸门成为**可观测事实**而非隐含状态：

    - ``phase="open"``：开始等待（弹窗已广播）；
    - ``phase="close"``：等待结束，``outcome`` 如实记结果
      （approved / denied / timeout / answered / skipped / rejected /
      cancelled / disconnected）。``disconnected`` = 最后一个客户端断流
      导致 fail-closed、``cancelled`` = 回合被 Esc 取消——两者都是**系统
      行为**，与"用户主动拒绝"必须区分。

    kind：``permission`` / ``ask_user`` / ``plan``。``tool`` / ``detail``
    只在 open 时有意义（给面板显示"在等谁批什么"）。
    """
    return {
        "type": "interaction",
        "kind": kind,
        "phase": phase,
        "request_id": request_id,
        "tool": tool,
        "detail": detail,
        "outcome": outcome,
    }


def permission_request(
    request_id: str,
    tool: str,
    reason: str,
    details: str = "",
    can_remember: bool = True,
    package: Optional[dict] = None,
) -> dict[str, Any]:
    """权限请求下行：上行以同 request_id 的 permission_response 应答。

    ``can_remember`` 是 serve 扩展字段（Web 弹窗据此显示"记住"选项）：
    手动模式逐项授权时 False。可选、默认 True——既有 NDJSON 消费者零改动。

    ``package``（权限包，serve 扩展字段，可选）：``family`` / ``label`` /
    ``size`` / ``members`` / ``option``。端据此多渲染一个"同意相似命令"
    按钮，按钮文案照抄 ``option``（措辞的唯一真源在 executor）。缺省 None
    时**不写这个键**——存量消费者的弹窗与以前逐字段一致。
    """
    payload = {
        "type": "permission_request",
        "request_id": request_id,
        "tool": tool,
        "reason": reason,
        "details": details,
        "can_remember": can_remember,
    }
    if package is not None:
        payload["package"] = package
    return payload


# ── serve 扩展（P4）：会话快照与终局事件（协议 = 账本外化的服务端应用）─

def user_message(
    text: str, content: Any = None, synthetic: bool = False
) -> dict[str, Any]:
    """serve 下行：一条用户消息（live 广播 / attach 快照共用）。

    ``content``：带图片/文件时的多模态 parts 列表（serve 扩展，可选）——
    前端据此渲染缩略图与文件 chip。不带则事件与纯文本版完全一致
    （无 ``content`` 键），存量消费者零改动。

    ``synthetic``：这条"消息"不是用户打的，是 agent 在回合边界自己推进的
    （goal 模式的阶段指令，见 ``agent.goal_after_turn``）。为真时 ``text``
    是**给人看的一行阶段标签**，不是发给模型的指令正文；端应把它渲染成
    夹注（"◎ goal · 执行 · 尝试 2/3 · 自动推进"）而**不是**用户气泡——
    否则转录里会出现一大段用户从未说过的"提问"。缺省不出现该键，存量
    消费者行为逐字节不变。
    """
    ev = {"type": "user_message", "text": text}
    if content is not None:
        ev["content"] = content
    if synthetic:
        ev["synthetic"] = True
    return ev


def message_ack(msg_id: str) -> dict[str, Any]:
    """serve 下行：上行 ``message`` 的**回执**（收到即回，非回合开始）。

    至少一次投递的闭环：客户端带 ``msg_id`` 发消息、持有到回执为止；
    断连重连后重发，服务端按 ``msg_id`` 去重（回合不跑两遍）并**再次
    回执**让客户端清掉待决条目。回执只在 uplink 解析处发出、不经回合
    队列，对客户端是即时的——据此可实现半开连接探测（发了消息迟迟无
    回执 = 连接已死）。其它客户端收到未知 ``msg_id`` 的回执是 no-op
    （reducer 未知事件容忍），重放无副作用。
    """
    return {"type": "message_ack", "msg_id": msg_id}


def serve_history(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """attach 会话快照下行：新客户端连上时补发既有对话。

    ``messages`` 为渲染段列表 ``[{role, content, ...}]``（agent.history 或
    会话文件回放的行）；端是哑渲染器，只按序渲染，不持会话状态语义。
    """
    return {"type": "history", "messages": messages}


def serve_todos(todos: list[dict[str, Any]]) -> dict[str, Any]:
    """serve 下行：执行计划（todo_write 维护的任务清单）全量快照。

    计划是**状态**而非增量——``todo_write`` 每次全量覆盖，故下行也发全量，
    端收到即整体替换（与 CLI 读 ``agent.todos`` 同源）。快照随
    ``todo_write`` 的 tool_result 触发，并在 attach 时补发（迟到客户端
    拿到当前计划）。
    """
    return {"type": "todos", "todos": todos}


def serve_fleet(agents: list[dict[str, Any]]) -> dict[str, Any]:
    """serve 下行：子 agent（task 工具委派）运行态快照。

    ``agents = [{id, label, subagent_type, status, tools_count, elapsed}]``
    ——源自 ``FleetMonitor.snapshot()`` 的投影（不带行缓冲：展示只需
    状态与活跃度，转录行会把事件面撑大）。回合内由 ticker 变化才广播，
    attach 时补发当前快照。
    """
    return {"type": "fleet", "agents": agents}


def serve_panels(panels: list[dict[str, Any]]) -> dict[str, Any]:
    """serve 下行：插件 UI 面板快照（ui/v1，web 常驻面板）。

    ``panels = [{"name": str, "lines": [str, ...]}]``——行已剥 rich 标签
    （与 text_delta 同款），端是哑渲染器只按行渲染纯文本；空列表 = 面板
    全部消失（端清空面板区）。ticker 变化才广播（动画帧即天然变化源）。
    """
    return {"type": "panels", "panels": panels}


def serve_goal(goal: dict[str, Any] | None) -> dict[str, Any]:
    """serve 下行：goal 模式（三段式收敛）的状态快照。

    ``goal`` 是 ``GoalSession.snapshot()`` 的原样投影（见 ``goal.py``），
    另由 serve 补一个 ``turn_rounds``（**本回合**已跑的工具往返数——只有这样
    面板上的 loop 计数在长回合里也是活的，而不是等回合结束才跳一次）。

    这是**状态**不是增量：同一份快照重复下行毫无副作用，端收到即整体替换。
    服务端按指纹去重（变化才广播），attach 时补发一次让迟到客户端与实时
    一致。``goal=None`` = 目标已不在（收口 / 会话清空）→ 端清空目标卡。

    刻意只带**事实**：阶段、尝试 n/3、回合 n/24、loop 轮数、契约、验收
    标准、验证命令的实测结果。不猜百分比、不猜剩余时间——"还要多久"没人
    知道，而"已经跑了多少轮"是实测值。
    """
    return {"type": "goal", "goal": goal}


def serve_ask_user(
    request_id: str,
    question: str,
    options: list[dict[str, Any]],
    multi_select: bool = False,
) -> dict[str, Any]:
    """serve 下行：交互式提问（ask_user，P4.1 交互化）。

    ``options = [{"label": str, "description": str}]``（label 是回传值）；
    ``multi_select`` 时端允许多选。上行以同 ``request_id`` 的
    ``ask_user_response`` 应答；超时服务端落保守默认（端展示倒计时提示
    由实现自理，协议不携带）。
    """
    return {
        "type": "ask_user",
        "request_id": request_id,
        "question": question,
        "options": [
            {
                "label": o.get("label", ""),
                "description": o.get("description", ""),
            }
            if isinstance(o, dict) else {"label": str(o), "description": ""}
            for o in options
        ],
        "multi_select": bool(multi_select),
    }


def serve_plan_request(request_id: str, plan: str = "") -> dict[str, Any]:
    """serve 下行：计划审批请求（P4.1 交互化）。

    上行以同 ``request_id`` 的 ``plan_response`` 应答；超时按拒绝。
    """
    return {
        "type": "plan_request",
        "request_id": request_id,
        "plan": plan,
    }


def result_event(
    result: str | None,
    is_error: bool,
    duration_ms: int,
    num_turns: int,
    session_id: str,
    usage: dict[str, Any],
    error: str = "",
) -> dict[str, Any]:
    """单轮终局事件：镜像 single_shot 的 result 形状（同 schema）。

    供 serve 广播与回放共用；``error`` 非空时对应 ``subtype="error"``。
    """
    return {
        "type": "result",
        "subtype": "error" if is_error else "success",
        "is_error": is_error,
        "duration_ms": duration_ms,
        "num_turns": num_turns,
        "result": result,
        "session_id": session_id,
        "usage": usage,
        **({"error": error} if error else {}),
    }


def turn_interrupted(kind: str = "client") -> dict[str, Any]:
    """serve 下行：回合被**外部**打断（Web 的 Esc / 停止钮）。

    与账本控制族的 ``interrupt_event`` 分工：那个记"落没落成 checkpoint"
    （审计用），这个是给端的状态翻转。``kind`` 目前恒为 ``client``——
    serve 只会因客户端打断而取消回合并广播本事件；进程信号走 CLI 路径。
    """
    return {"type": "interrupted", "kind": kind}


# ── 容灾（recovery）：回合级 checkpoint 与控制事件（内核第六件）─────
#
# 事件族归属（openx-kernel-design §3.2）：全部落**控制族**（会话账本）。
# 与转录族的分工：转录说"发生了什么"，控制说"为什么停下/为什么能继续"。


def checkpoint_event(
    *,
    phase: str,
    reason: str,
    tool_rounds: int,
    gate: str = "",
    completed_tool_calls: list[str] | None = None,
    snapshot_digest: str = "",
    snapshot_bytes: int = 0,
    repaired_calls: list[str] | None = None,
) -> dict[str, Any]:
    """一次 checkpoint 提交的**事实**（快照体在旁挂文件里，不在这里）。

    账本只存元信息是刻意的：``iter_events`` 会把 payload 原样喂给 Web 回放，
    把几百 KB 的工具输出塞进事件流会让每次回放都被撑爆。``snapshot_digest``
    与旁挂文件里的同名字段互为绑定--两侧数据谁被改过都能被发现。

    ``phase``：``committed``（某轮已收口）/ ``inflight``（工具执行中）。
    ``reason``：谁触发的（tool_round / gate_tripped / esc / signal / turn_end）。
    """
    return {
        "type": "checkpoint",
        "phase": phase,
        "reason": reason,
        "tool_rounds": int(tool_rounds),
        "gate": gate,
        "completed_tool_calls": list(completed_tool_calls or []),
        "snapshot_digest": snapshot_digest,
        "snapshot_bytes": int(snapshot_bytes),
        "repaired_calls": list(repaired_calls or []),
    }


def interrupt_event(
    kind: str,
    checkpoint_seq: int = 0,
    tool_rounds: int = 0,
) -> dict[str, Any]:
    """一次中断（SIGINT / SIGTERM / Esc / 客户端）及其落盘结果。

    ``kind``：``sigint`` / ``sigterm`` / ``esc`` / ``client``。
    ``checkpoint_seq``：中断时落下的 checkpoint 事件 seq；**0 表示没落成**
    （写盘失败或二次信号跳过 flush）--"记了没执行"可接受，"执行了没记"不行，
    故这里如实记 0 而不是省略字段。
    """
    return {
        "type": "interrupt",
        "kind": kind,
        "checkpoint_seq": int(checkpoint_seq),
        "tool_rounds": int(tool_rounds),
    }


def resource_gate_tripped(
    gate: str,
    limit: int,
    rounds: int,
    checkpoint_seq: int = 0,
) -> dict[str, Any]:
    """资源闸触顶（内核 §2.3）：触顶即记账、即停止，且**可续跑**。

    与中断的区别：中断是外部事件，触顶是内生边界。共同点是都要先落
    checkpoint 再停--这样触顶从"回合丢失"变成"可从该点继续"。
    """
    return {
        "type": "resource_gate_tripped",
        "gate": gate,
        "limit": int(limit),
        "rounds": int(rounds),
        "checkpoint_seq": int(checkpoint_seq),
    }


def turn_started(
    session_id: str,
    history_len: int,
    resumed: bool = False,
) -> dict[str, Any]:
    """一个回合开始（``resumed`` 标记它是从 checkpoint 接续的）。

    这是"某个回合曾经开着"的无状态证据：即使没有任何 checkpoint 落盘
    （比如崩在第一个模型请求期间），账本尾部也能看出上一回合没跑完。
    """
    return {
        "type": "turn_started",
        "session_id": session_id,
        "history_len": int(history_len),
        "resumed": bool(resumed),
    }


def turn_usage(
    session_id: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cached_tokens: int = 0,
    plugin_tokens: int = 0,
    duration_ms: int = 0,
    turn_index: int = 0,
) -> dict[str, Any]:
    """一个回合的**成本字段**（P-E 轨迹升级）：token 用量 + 时长。

    这是 ④ 轨迹跟踪的量化底座——"上下文预算分配、压缩收益核算、装配策略
    评估"都以此为数据源（自演进调优线 §4.1）。与会话账本的关系：

    - **会话账本**事件，**不是**跨会话事实——故**不入** ``DECISION_EVENTS`` /
      全局账本（决策与用量的归属不同）。每回合一条，由持有 ``session_store``
      的顶层 agent emit（子代理不落盘、不 emit，避免串写父会话）。
    - ``duration_ms`` 是**整轮**耗时（可能含多次工具往返），不是单次 LLM 调用。
    - ``plugin_tokens`` 是装配预算口径（当轮 ACTIVE 插件 ``schemaTokens`` 之和）；
      ``cached_tokens`` 是 provider 报告的缓存命中（未报告恒 0）。
    - **费用（USD）字段预留**：仓库暂无定价源，待定价配置落地时再补
      ``cost_usd``（只加字段，不改本事件形状）。
    """
    return {
        "type": "turn_usage",
        "session_id": session_id,
        "turn_index": int(turn_index),
        "input_tokens": int(input_tokens),
        "output_tokens": int(output_tokens),
        "cached_tokens": int(cached_tokens),
        "plugin_tokens": int(plugin_tokens),
        "duration_ms": int(duration_ms),
    }


def memory_recall(
    ids: list[str],
    categories: list[str] | None = None,
    chars: int = 0,
) -> dict[str, Any]:
    """一次系统提示构建时**被召回并入提示**的记忆（E6 召回回账）。

    会话账本事件（非跨会话事实，不入 ``DECISION_EVENTS`` / 全局账本）。语义：
    "这次组提示，coding memory 召回了哪几条"。它是召回质量的数据源——被频繁
    召回的记忆是否真被使用，靠后续离线分析（本事件只如实记录召回事实，不做
    判断）。``ids`` 是记忆 id 列表，``categories`` 与之等长（可选，供分类统计），
    ``chars`` 是并入提示的字符数（预算核对）。
    """
    return {
        "type": "memory_recall",
        "ids": [str(i) for i in ids],
        "categories": [str(c) for c in (categories or [])],
        "chars": int(chars),
    }


def prompt_pack(
    pack: str,
    reason: str = "manual",
    chars: int = 0,
) -> dict[str, Any]:
    """一次提示包（prompt pack）激活/摘除（会话账本事件）。

    "模型怎么会突然知道插件编写契约"要有痕可查：``reason`` 记录它来自哪条
    通道——``keyword``（用户请求命中关键词自动激活）/ ``tool``（模型调
    ``load_prompt``）/ ``command``（用户 ``/prompt``）/ ``write_plugin``
    （写插件时的兜底激活）/ ``deactivate``（``/prompt off`` 摘下）。
    ``chars`` 是该 pack 正文的字符数（上下文预算核对用），摘除时为 0。

    会话账本事件，**非**跨会话事实——不入 ``DECISION_EVENTS`` / 全局账本
    （与 ``memory_recall`` 同一条归属纪律）。
    """
    return {
        "type": "prompt_pack",
        "pack": str(pack),
        "reason": str(reason),
        "chars": int(chars),
    }


def resume_event(
    verdict: str,
    checkpoint_seq: int = 0,
    tool_rounds: int = 0,
    repaired: int = 0,
    detail: str = "",
) -> dict[str, Any]:
    """一次恢复裁决的结论（含被拒的那些--弃用也要留痕）。

    ``verdict`` 取值同 ``recovery.ResumeVerdict``；非 ``ok`` 的记录是审计
    的关键：它解释"为什么这一轮没被恢复"。
    """
    return {
        "type": "resume",
        "verdict": verdict,
        "checkpoint_seq": int(checkpoint_seq),
        "tool_rounds": int(tool_rounds),
        "repaired": int(repaired),
        "detail": detail,
    }


def checkpoint_discarded(reason: str, checkpoint_seq: int = 0) -> dict[str, Any]:
    """checkpoint 被丢弃（陈旧 / 撕裂 / 身份不符）：弃用本身也是决策。"""
    return {
        "type": "checkpoint_discarded",
        "reason": reason,
        "checkpoint_seq": int(checkpoint_seq),
    }


def decision_ref(decision: str, global_seq: int, session: str = "") -> dict[str, Any]:
    """会话账本里的**决策引用**（K5，§3.2）：指向全局账本条目，不复制内容。

    决策事件（``DECISION_EVENTS``）全文落全局账本；会话账本只记这条引用，
    使回放单会话时能按 (ledger, seq) 展开全局条目。``decision`` 是被引用的
    决策类型，``seq`` 是它在**全局账本**里的 seq（非会话 seq）。
    """
    return {
        "type": "decision_ref",
        "decision": decision,
        "ledger": "global",
        "seq": int(global_seq),
        "session": session,
    }



# ── 上行（client → server）──────────────────────────────────────

@dataclass
class PermissionResponse:
    """对 permission_request 的裁决：allowed=False 等同弹窗里拒绝。

    ``remember``：serve 扩展字段——"允许并记住"（落盘存储规则）；headless
    的 ``_NdjsonPermissionBridge`` 只读 ``allowed``，增量兼容。

    ``package``：serve 扩展字段——"同意相似命令"（放行本 run 的同族调用，
    内存态、不落盘，见 ``permissions.RunGrants``）。只有 ``permission_request``
    带了这个选项时才有意义；缺省 False = 只放行这一次。
    """

    request_id: str
    allowed: bool
    remember: bool = False
    package: bool = False


@dataclass
class AskUserResponse:
    """对 ask_user（交互提问）的回答：answers 是所选 label（或自由文本）。

    单选传一个元素；多选传多个。bridge 侧按提问时的 request_id 匹配，
    未匹配/已决一律忽略（同 permission_response 纪律）。
    """

    request_id: str
    answers: list[str]


@dataclass
class PlanResponse:
    """对 plan_request（计划审批）的裁决：approved=False 等同拒绝。"""

    request_id: str
    approved: bool


@dataclass
class UserMessage:
    """用户发送的聊天消息（serve 上行意图：message）。

    ``msg_id``：客户端生成的消息标识（serve 扩展字段，可选）——服务端
    按它去重（重连重发不跑两遍）并即时回 ``message_ack``。空串 = 存量
    客户端未带，不参与去重/回执，行为与扩展前完全一致。

    ``attachments``：随消息上传的图片/文件 id 列表（serve 扩展字段，可选；
    由 /api/upload 预先上传、此处引用）——服务端据注册表解析成多模态
    content。空列表 = 纯文本消息，走原路径零改动。
    """

    text: str
    msg_id: str = ""
    attachments: list[str] = field(default_factory=list)


@dataclass
class Interrupt:
    """打断当前回合（serve 上行意图：interrupt；Esc 的 Web 等价物）。"""


@dataclass
class UplinkUnknown:
    """未知上行类型：容忍不炸（前向兼容），调用方可记日志。"""

    type: str


UplinkMessage = Union[
    PermissionResponse,
    AskUserResponse,
    PlanResponse,
    UserMessage,
    Interrupt,
    UplinkUnknown,
]


def parse_uplink(line: str) -> Optional[UplinkMessage]:
    """解析一行上行 NDJSON；畸形 → None（调用方记日志，不断流）。"""
    line = line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None
    kind = obj.get("type")
    if kind == "permission_response":
        request_id = obj.get("request_id")
        if not isinstance(request_id, str):
            return None
        return PermissionResponse(
            request_id,
            bool(obj.get("allowed", False)),
            bool(obj.get("remember", False)),
            bool(obj.get("package", False)),
        )
    if kind == "message":
        text = obj.get("text")
        if not isinstance(text, str):
            return None
        # msg_id 清洗：非串 / 超长（防脏值撑爆去重缓存键）→ 视为未带
        msg_id = obj.get("msg_id", "")
        if not isinstance(msg_id, str) or len(msg_id) > 128:
            msg_id = ""
        # attachments 清洗：仅非空短 str、去重、封顶（防脏值撑大单轮上下文）
        attachments: list[str] = []
        raw_att = obj.get("attachments")
        if isinstance(raw_att, list):
            for att in raw_att:
                if len(attachments) >= _MAX_ATTACHMENTS:
                    break
                if (
                    isinstance(att, str) and att
                    and len(att) <= 64 and att not in attachments
                ):
                    attachments.append(att)
        return UserMessage(text, msg_id, attachments)
    if kind == "ask_user_response":
        request_id = obj.get("request_id")
        answers = obj.get("answers")
        if not isinstance(request_id, str):
            return None
        if isinstance(answers, str):
            answers = [answers]
        if not isinstance(answers, list) or not all(
            isinstance(a, str) and a for a in answers
        ):
            return None
        return AskUserResponse(request_id, answers)
    if kind == "plan_response":
        request_id = obj.get("request_id")
        if not isinstance(request_id, str):
            return None
        return PlanResponse(request_id, bool(obj.get("approved", False)))
    if kind == "interrupt":
        return Interrupt()
    if isinstance(kind, str):
        return UplinkUnknown(kind)
    return None


def negotiate(client_version: int) -> bool:
    """能力协商 P1：严格相等；演进规则改这一处。"""
    return client_version == PROTOCOL_VERSION


if __name__ == "__main__":
    # 上行解析：message / interrupt / permission_response / 未知 / 畸形
    _m = parse_uplink('{"type": "message", "text": "hello"}')
    assert isinstance(_m, UserMessage) and _m.text == "hello"
    # msg_id：合法 / 缺失 / 非串 / 超长（至少一次投递的去重键）
    _m2 = parse_uplink('{"type": "message", "text": "hi", "msg_id": "m1"}')
    assert isinstance(_m2, UserMessage) and _m2.msg_id == "m1"
    assert parse_uplink('{"type": "message", "text": "hi"}').msg_id == ""
    assert parse_uplink('{"type": "message", "text": "hi", "msg_id": 5}').msg_id == ""
    _long = json.dumps({"type": "message", "text": "hi", "msg_id": "x" * 200})
    assert parse_uplink(_long).msg_id == ""
    # attachments：合法列表 / 脏值清洗（非串、超长、重复、超上限）
    _ma = parse_uplink('{"type": "message", "text": "hi", "attachments": ["u1", "u2"]}')
    assert _ma.attachments == ["u1", "u2"]
    _ma2 = parse_uplink(json.dumps({
        "type": "message", "text": "hi",
        "attachments": ["u1", 5, "", "x" * 90, "u1", "u2"],
    }))
    assert _ma2.attachments == ["u1", "u2"], _ma2.attachments
    _many = json.dumps({"type": "message", "text": "hi",
                        "attachments": [f"u{i}" for i in range(30)]})
    assert len(parse_uplink(_many).attachments) == _MAX_ATTACHMENTS
    assert parse_uplink('{"type": "message", "text": "hi", "attachments": "u1"}').attachments == []
    assert isinstance(parse_uplink('{"type": "interrupt"}'), Interrupt)
    _p = parse_uplink('{"type": "permission_response", "request_id": "r1", "allowed": true, "remember": true}')
    assert isinstance(_p, PermissionResponse) and _p.allowed and _p.remember
    assert isinstance(parse_uplink('{"type": "nope"}'), UplinkUnknown)
    assert parse_uplink("not json") is None
    assert parse_uplink('{"type": "message"}') is None  # 缺 text
    # 缺 allowed 字段仍容忍：request_id 合法 → 视为拒绝（fail-closed 默认）
    _pr = parse_uplink('{"type": "permission_response", "request_id": "x"}')
    assert isinstance(_pr, PermissionResponse) and _pr.allowed is False
    assert parse_uplink("") is None

    # serve 下行扩展：用户消息 / 历史快照 / 终局事件 / permission_request 带 can_remember
    _um = user_message("hi")
    assert _um == {"type": "user_message", "text": "hi"}   # 无 content 键（存量一致）
    _umc = user_message("hi", content=[{"type": "text", "text": "hi"}])
    assert _umc == {"type": "user_message", "text": "hi",
                    "content": [{"type": "text", "text": "hi"}]}
    _ack = message_ack("m1")
    assert _ack == {"type": "message_ack", "msg_id": "m1"}
    _h = serve_history([{"role": "user", "content": "hi"}])
    assert _h["type"] == "history" and _h["messages"][0]["content"] == "hi"
    _r = result_event("done", False, 10, 2, "s1", {"input_tokens": 1, "output_tokens": 2})
    assert _r["type"] == "result" and _r["subtype"] == "success" and _r["num_turns"] == 2
    _e = result_event(None, True, 10, 0, "s1", {}, error="boom")
    assert _e["subtype"] == "error" and _e["error"] == "boom"
    _pr = permission_request("r2", "shell", "run", can_remember=False)
    assert _pr["can_remember"] is False and _pr["type"] == "permission_request"
    # 权限包：缺省不写这个键（存量消费者零改动）；给了就原样下发
    assert "package" not in _pr
    _pkg = {"family": "shell:git", "label": "git", "size": 3,
            "option": 'Yes, allow all 3 similar "git" calls this run'}
    _prp = permission_request("r3", "shell", "run", package=_pkg)
    assert _prp["package"] == _pkg
    # 上行：客户端可回"同意相似命令"；缺字段 → 只放行这一次
    _rp = parse_uplink('{"type": "permission_response", "request_id": "r4",'
                       ' "allowed": true, "package": true}')
    assert isinstance(_rp, PermissionResponse) and _rp.package and not _rp.remember
    # 缺 package 字段 → False（老客户端 = 只放行这一次）
    assert parse_uplink(
        '{"type": "permission_response", "request_id": "r5", "allowed": true}'
    ).package is False
    # 工具事件的展示/配对增量（serve 任务流）：缺省不引入噪声键
    _tu0 = tool_use("read_file")
    assert _tu0["call_id"] == "" and _tu0["round"] == 0
    _tu1 = tool_use("read_file", "a.py", "a.py", call_id="c1", round=2)
    assert _tu1["call_id"] == "c1" and _tu1["round"] == 2
    _tr0 = tool_result("read_file", False, "body")
    # duration_ms 未测到 → 键不出现（绝不填 0 冒充"瞬间完成"）
    assert "duration_ms" not in _tr0
    assert _tr0["call_id"] == "" and _tr0["output_chars"] == 0
    _tr1 = tool_result("read_file", False, "bo", call_id="c1", round=2,
                       duration_ms=12, output_chars=9999, truncated=True)
    assert _tr1["duration_ms"] == 12 and _tr1["output_chars"] == 9999
    assert _tr1["truncated"] is True and _tr1["call_id"] == "c1"
    # 人工闸门（permission / ask_user / plan）：open 带"等谁批什么"，close 带结果
    _ia = interaction("permission", "open", "req1", tool="shell", detail="rm -rf x")
    assert _ia["type"] == "interaction" and _ia["phase"] == "open"
    assert _ia["tool"] == "shell" and _ia["outcome"] == ""
    _ic = interaction("permission", "close", "req1", outcome="disconnected")
    assert _ic["phase"] == "close" and _ic["outcome"] == "disconnected"
    _ti = turn_interrupted()
    assert _ti == {"type": "interrupted", "kind": "client"}
    # 执行计划 / 子 agent 快照（serve 右栏任务面板）
    _td = serve_todos([{"content": "x", "activeForm": "x", "status": "pending"}])
    assert _td["type"] == "todos" and _td["todos"][0]["status"] == "pending"
    _fl = serve_fleet([{"id": 1, "label": "find X", "subagent_type": "explore",
                        "status": "running", "tools_count": 2, "elapsed": 3}])
    assert _fl["type"] == "fleet" and _fl["agents"][0]["tools_count"] == 2
    # goal 状态快照：null = 清空目标卡；快照原样携带（端不做语义推断）
    _gs = serve_goal({"phase": "execute", "attempt": 1, "turn_rounds": 3})
    assert _gs["type"] == "goal" and _gs["goal"]["turn_rounds"] == 3
    assert serve_goal(None) == {"type": "goal", "goal": None}
    # 合成回合：synthetic 是**可选**键（普通用户消息逐字节不变）
    assert "synthetic" not in user_message("hi")
    _us = user_message("◎ goal · 执行", synthetic=True)
    assert _us["synthetic"] is True and _us["text"] == "◎ goal · 执行"

    # 容灾控制事件（第七组：checkpoint / interrupt / 资源闸 / 回合起止 / 恢复）
    _ck = checkpoint_event(
        phase="committed", reason="tool_round", tool_rounds=2,
        completed_tool_calls=["t1", "t2"], snapshot_digest="abc", snapshot_bytes=99,
    )
    assert _ck["type"] == "checkpoint" and _ck["phase"] == "committed"
    assert _ck["completed_tool_calls"] == ["t1", "t2"] and _ck["snapshot_bytes"] == 99
    # 默认值：可选序列字段恒为 list（消费者可无条件迭代）
    _ck_min = checkpoint_event(phase="inflight", reason="tool_round", tool_rounds=0)
    assert _ck_min["completed_tool_calls"] == [] and _ck_min["repaired_calls"] == []
    assert _ck_min["gate"] == "" and _ck_min["snapshot_digest"] == ""

    _it = interrupt_event("sigint", checkpoint_seq=7, tool_rounds=3)
    assert _it["type"] == "interrupt" and _it["kind"] == "sigint"
    assert _it["checkpoint_seq"] == 7
    # 没落成 checkpoint 时如实记 0，而不是省略字段
    assert interrupt_event("sigterm")["checkpoint_seq"] == 0

    _gt = resource_gate_tripped("max_tool_rounds", 30, 30, checkpoint_seq=8)
    assert _gt["type"] == "resource_gate_tripped"
    assert _gt["gate"] == "max_tool_rounds" and _gt["limit"] == 30 and _gt["rounds"] == 30

    _ts = turn_started("s1", 4)
    assert _ts["type"] == "turn_started" and _ts["history_len"] == 4
    assert _ts["resumed"] is False and turn_started("s1", 0, True)["resumed"] is True

    # 成本字段（P-E）：token + 时长，字段恒在（消费者可无条件读）
    _tu = turn_usage("s1", input_tokens=1200, output_tokens=300, cached_tokens=0,
                     plugin_tokens=400, duration_ms=3400, turn_index=2)
    assert _tu["type"] == "turn_usage" and _tu["input_tokens"] == 1200
    assert _tu["duration_ms"] == 3400 and _tu["turn_index"] == 2
    assert _tu["plugin_tokens"] == 400
    assert turn_usage("s1")["output_tokens"] == 0  # 缺省全 0
    assert "turn_usage" not in DECISION_EVENTS  # 会话账本事件，非跨会话决策

    _rs = resume_event("ok", 9, 3, repaired=1, detail="resumed at tool round 3")
    assert _rs["type"] == "resume" and _rs["verdict"] == "ok" and _rs["repaired"] == 1
    assert resume_event("torn", detail="x")["checkpoint_seq"] == 0

    # 召回回账（E6）：会话账本事件，携带被召回的记忆 id
    _mr = memory_recall(["m1", "m2"], ["code_convention", "debug_pattern"], chars=120)
    assert _mr["type"] == "memory_recall" and _mr["ids"] == ["m1", "m2"]
    assert _mr["categories"] == ["code_convention", "debug_pattern"]
    assert _mr["chars"] == 120
    assert memory_recall([])["ids"] == [] and memory_recall([])["categories"] == []
    assert "memory_recall" not in DECISION_EVENTS  # 会话账本事件，非跨会话决策

    _cd = checkpoint_discarded("stale")
    assert _cd["type"] == "checkpoint_discarded" and _cd["reason"] == "stale"

    # 决策引用（K5，§3.2）：会话账本引用全局账本条目，不复制内容
    _dr = decision_ref("plugin_promoted", 12, session="s1")
    assert _dr["type"] == "decision_ref" and _dr["ledger"] == "global"
    assert _dr["decision"] == "plugin_promoted" and _dr["seq"] == 12
    assert "plugin_promoted" in DECISION_EVENTS
    assert {"plugin_rolled_back", "scaffold_retired", "scaffold_restored",
            "ratchet_tightened"} <= DECISION_EVENTS

    # 全部新事件可 JSON 序列化（要落账本）
    for _ev in (_ck, _it, _gt, _ts, _tu, _rs, _cd, _dr, _mr):
        json.loads(json.dumps(_ev))

    print("openx/kernel/protocol.py OK ✓")
