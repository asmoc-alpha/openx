"""执行闸 Guard -- 内核详设 v2.1 §2：裁决管线 + 半格折叠 + 决策记账。

七站固定序（序即不变量）：

    ① 硬拒绝      plan 模式写操作 / choose_mode 防线 / goal 闸门越界 /
                  存储 deny 规则
    ② 自声明      permission level -> 默认 Verdict（auto_allowed 白名单
                  折入本站的 per-call 默认值）
    ③ 高危强制    is_high_risk -> 抬到至少 ASK（后续各站不得降宽）
    ④ 策略贡献    PreToolUse hooks，按 §2.2 映射表折叠：
                  exit 2 / decision:block -> DENY；exit 0 -> 无意见；
                  故障非零/超时 -> 无意见 + warning 入决策 payload；
                  放宽企图 -> 丢弃 + ratchet_tightened（只紧不松，§2.1）
    ⑤ force_prompt  manual 模式 ASK 级 -> 抬到 ASK
    ⑥ 放宽裁决    已存 allow -> 可放宽至 ALLOW_SESSION；本 run 的**权限包
                  批准集**命中 -> 同样放宽至 ALLOW_SESSION。两者都**不得
                  越过 ③ 的抬严**（高危永不放宽，序保证）；manual 的逐项
                  强制（⑤）挡得住存储规则，但挡不住**当次**包批准——那是
                  用户刚才在同一个弹窗里按下的授权，不是缓存下来的规则
    ⑦ 用户裁决    弹窗/远程批准（prompter 注入，UI 不进内核）；应答可带
                  "记住"（落盘规则）或"批准整包"（本 run 同族免问）；fail-
                  closed：prompter 异常向外传播，调用方落成拒绝

mode 的语义（goal 与 auto 同闸门，区别在**流程**不在权限）：goal 走
``auto`` 一套折叠——常规权限流 + 高危命令恒弹窗；它多出来的只是"三道阶段
闸门工具仅 goal 可用"这条①站硬拒绝，以及产物由 ``goal.py`` 的三段式状态机
推进（澄清 → 计划/执行 → 比对，三次不过即失败）。

半格折叠：除⑥外各站只紧不松（``min()`` 抬严）；⑥是唯一可放宽站。
每次裁决（含放行）产一条 ``permission_decision`` 事件经注入的内核
emit 上账本--记账先于动作：gate() 先于工具执行返回裁决，事件先落账。

依赖注入纪律：Guard 不 import ui/console、不读 settings；每会话状态
（mode/auto_approve/rules）以 callable 晚绑定注入（executor 的这些
字段运行期可变，闭包保证读当下值）。K3 落地形态：Guard 由 executor
持有；kernel.gate() 单例形态待会话上下文对象化（K1c ExecutionScope）。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import IntEnum
from typing import Any, Awaitable, Callable, Optional

from .hooks import build_pretooluse_payload
from ...permissions import PermissionAnswer, PermissionLevel


class Verdict(IntEnum):
    """裁决半格：值越小越严，``min()`` = 抬严折叠（只紧不松）。"""

    DENY = 0
    ASK = 1
    ALLOW_ONCE = 2
    ALLOW_SESSION = 3
    ALLOW = 4


@dataclass
class GateCall:
    """一次待裁决的工具调用（参数已解析、形状已校验）。

    ``family`` / ``package`` 是权限包的**内核中立**载体：内核只把它们记进
    账本、原样交给 prompter，绝不解释内容（族的判据与文案都在
    ``permissions`` / executor 层）。
    """

    tool_name: str
    tool: Any
    args: dict
    args_summary: str = ""
    family: str = ""
    package: Any = None


@dataclass
class Adjudication:
    """裁决结果：approved=False 时 ``error`` 是落成工具结果的原文。

    ``relaxed_by``：放宽到 ALLOW_SESSION 的那条通道——``"stored"``（落盘
    规则）或 ``"run_package"``（本次执行的权限包批准集）。空串 = 未放宽。
    """

    approved: bool
    verdict: Verdict
    reason: str = ""
    hook_warnings: list = field(default_factory=list)
    relaxed_by: str = ""


# prompter 签名：async (call, permission) -> (approved, remember)
Prompter = Callable[[GateCall, Any], Awaitable[tuple]]

#: goal 模式的三道阶段闸门（真源在 ``openx/tools/goal_tools.GOAL_TOOL_NAMES``）。
#: 这里按名字硬编码而非 import：内核不依赖 tools 层（那层会牵进 rich / ui /
#: console，破坏 TCB 的依赖方向）——与本站已经硬编码 choose_mode /
#: enter_plan_mode / exit_plan_mode 的现有做法一致，口径由两处测试对齐。
_GOAL_TOOL_NAMES = ("goal_clarify", "goal_plan", "goal_verify")

# ratchet 签名：payload -> None。安全棘轮收紧的唯一出口由调用方接线
# （executor 接 ``kernel.emit_decision``）——决策落**全局账本**，与晋升/
# 退场/回滚同族（§3.2）。与 prompter 同款 DI：内核只裁决，不碰 UI/存储。
Ratchet = Callable[[dict], None]


class Guard:
    """裁决管线：每一工具调用必经（执行闸的 K3 形态）。"""

    def __init__(
        self,
        *,
        emit: Callable[..., Any],
        rules: Callable[[], Any],
        hooks: Optional[Any] = None,
        prompter: Optional[Prompter] = None,
        mode: Callable[[], str] = lambda: "auto",
        auto_approve: Callable[[], bool] = lambda: False,
        ratchet: Optional[Ratchet] = None,
        granted: Optional[Callable[[str], bool]] = None,
        grant: Optional[Callable[[GateCall, Any], None]] = None,
    ) -> None:
        self._emit = emit
        self._rules = rules
        self._hooks = hooks
        self._prompter = prompter
        self._mode = mode
        self._auto_approve = auto_approve
        self._ratchet = ratchet
        # 权限包（run 作用域）：两者都由 executor 注入、晚绑定。
        # ``granted(family)`` 是 ⑥ 站的放宽判据；``grant(call, answer)`` 把
        # "用户按下了同意相似命令"这一事实落进批准集并记账。缺省 None →
        # 内核行为与没有权限包时逐字一致（单测替身无需接线）。
        self._granted = granted
        self._grant = grant
        # 已记账的棘轮收紧（``(工具, 被丢弃贡献)``）：同一份降宽贡献只记一次
        # ——决策事件是跨会话事实，不该被每次工具调用刷屏。
        self._ratcheted: set[tuple[str, str]] = set()

    async def gate(self, call: GateCall) -> Adjudication:
        """七站裁决；任何路径只返回一次，且每次裁决都记账。"""
        tool = call.tool
        name = call.tool_name
        mode = self._mode()
        trace: list[dict] = []

        # ① 硬拒绝：plan 模式写操作 / choose_mode 防线 / goal 闸门越界 /
        # 存储 deny 规则。exit_plan_mode 是审批出口本身，按名字豁免（同现状）。
        perm = tool.permission
        if (
            mode == "plan"
            and perm.level in (PermissionLevel.ASK, PermissionLevel.DENY)
            and name != "exit_plan_mode"
        ):
            return self._final(
                call, Verdict.DENY, trace, mode, station="hard_deny",
                reason="Plan mode is active — write tools are disabled. "
                       "Present your plan and call exit_plan_mode.",
            )
        if name == "choose_mode" and mode != "manual":
            return self._final(
                call, Verdict.DENY, trace, mode, station="hard_deny",
                reason=f"choose_mode is only available in manual mode "
                       f"(current mode: {mode}). Proceed in the current mode.",
            )
        # enter_plan_mode 只在 manual/auto 有意义：plan 下调用是重复动作
        # （已在计划模式里），该做的是 exit_plan_mode。headless 的能力位由
        # 工具自身兜底——本闸门只认 mode 一个信号，不新增探针。
        if name == "enter_plan_mode" and mode not in ("manual", "auto"):
            return self._final(
                call, Verdict.DENY, trace, mode, station="hard_deny",
                reason=f"enter_plan_mode is only available in manual/auto mode "
                       f"(current mode: {mode}). In plan mode, submit the plan "
                       f"with exit_plan_mode.",
            )
        # goal 的三道阶段闸门（澄清/计划/比对）只在 goal 模式下存在：别的
        # 模式里没有可推进的状态机，调用它们只能是模型记错了模式。名字集合
        # 从 tools 层取（schema 过滤与本站共用一个真源）。
        if name in _GOAL_TOOL_NAMES and mode != "goal":
            return self._final(
                call, Verdict.DENY, trace, mode, station="hard_deny",
                reason=f"{name} only exists in goal mode (current mode: {mode}). "
                       f"Continue in the current mode.",
            )
        stored = self._rules().check(name, call.args_summary)
        if stored == PermissionLevel.DENY:
            return self._final(
                call, Verdict.DENY, trace, mode, station="hard_deny",
                reason=f"Tool '{name}' is blocked by a stored deny rule",
            )
        trace.append({"station": "hard_deny", "verdict": None, "detail": "pass"})

        # ② 自声明：permission level -> 默认 Verdict；auto_allowed 白名单
        # 是 per-call 的自声明修正（ASK -> ALLOW），折入本站。
        # 工具级 DENY 在本站**挂起**而非终局：现状语义里用户显式落盘的
        # 存储 allow 规则（⑥）可越过它（现行 executor 的顺序如此；
        # 行为≡现状，半格纯化留给评审决断）。
        if perm.level == PermissionLevel.DENY:
            v = Verdict.DENY
        elif perm.level == PermissionLevel.ASK:
            v = Verdict.ASK
            if tool.auto_allowed(call.args):
                v = Verdict.ALLOW
        else:
            v = Verdict.ALLOW
        trace.append({"station": "self_declared", "verdict": v.name, "detail": ""})

        # ③ 高危强制：is_high_risk -> 至少 ASK，不可被后续任何站降宽。
        high_risk = tool.is_high_risk(call.args)
        if high_risk:
            v = min(v, Verdict.ASK)
        risk_idx = len(trace)  # ⑦ 站可能要把"包选项已收回"补记在这一格
        trace.append({
            "station": "high_risk",
            "verdict": v.name if high_risk else None,
            "detail": "is_high_risk" if high_risk else "",
        })

        # ④ 策略贡献：PreToolUse hooks 只紧不松（§2.2 映射表：阻断 ->
        # DENY；故障 -> 无意见 + warning）。排在存储 allow 之前--策略可以
        # 驳回已被缓存批准的调用。
        hook_warnings: list = []
        if self._hooks is not None and self._hooks.has_hooks("PreToolUse", name):
            outcome = await self._hooks.run(
                "PreToolUse",
                build_pretooluse_payload(
                    name,
                    call.args,
                    workspace=self._hooks.workspace,
                    session_id=self._hooks.session_id,
                ),
            )
            hook_warnings = list(outcome.warnings)
            if outcome.widen_discarded:
                self._note_widen(call, mode, outcome.widen_discarded)
            if outcome.blocked:
                return self._final(
                    call, Verdict.DENY, trace, mode, station="policy_hooks",
                    reason=f"Blocked by PreToolUse hook: {outcome.reason}",
                    hook_warnings=hook_warnings,
                )
        trace.append({"station": "policy_hooks", "verdict": None, "detail": "pass"})

        # ⑤ force_prompt：manual 模式下 ASK 级 -> 抬到 ASK（绕过白名单/
        # auto_approve，逐项授权）。判定基于工具自声明级别（非 auto_allowed
        # 修正后的值）--与现状 force_prompt 计算逐字对齐。
        manual_forced = mode == "manual" and perm.level == PermissionLevel.ASK
        forced = high_risk or manual_forced
        if manual_forced:
            v = min(v, Verdict.ASK)
        trace.append({
            "station": "force_prompt",
            "verdict": v.name if forced else None,
            "detail": "forced" if forced else "",
        })

        # ⑥ 放宽裁决（唯一的可放宽站）——两条通道，序即不变量：
        #  1) 已存 allow 规则：跳过条件 = ③高危 或 ⑤manual 逐项强制；
        #  2) 本 run 的权限包批准集：跳过条件**只有** ③高危。manual 的
        #     逐项强制挡得住"缓存的规则"，挡不住"用户刚才在同一个弹窗里
        #     按下的包批准"——那是当场授权，成员清单也刚摆在眼前。
        # 两者都可越过②挂起的工具级 DENY（现状语义，见②注释）。
        relaxed_by = ""
        run_granted = bool(call.family) and (
            self._granted is not None and bool(self._granted(call.family))
        )
        if stored == PermissionLevel.ALLOW and not forced:
            v = Verdict.ALLOW_SESSION
            relaxed_by = "stored"
        elif run_granted and not high_risk:
            v = Verdict.ALLOW_SESSION
            relaxed_by = "run_package"
        trace.append({
            "station": "stored",
            "verdict": v.name if relaxed_by else None,
            "detail": (
                "stored allow" if relaxed_by == "stored"
                else f"run package: {call.family}" if relaxed_by else ""
            ),
        })
        if v == Verdict.DENY:
            return self._final(
                call, Verdict.DENY, trace, mode, station="self_declared",
                reason=f"Tool '{name}' is blocked: {perm.reason}",
                hook_warnings=hook_warnings,
            )

        # ⑦ 用户裁决：ALLOW/ALLOW_SESSION 直放；auto_approve 是自动应答器
        # （forced 时失效）；否则 prompter 弹窗。fail-closed：prompter 异常
        # 向外传播，由调用方落成错误结果（绝不执行）。
        if v >= Verdict.ALLOW_ONCE:
            return self._final(call, v, trace, mode, station="user",
                               approved=True, hook_warnings=hook_warnings,
                               relaxed_by=relaxed_by)
        if self._auto_approve() and not forced:
            return self._final(call, Verdict.ALLOW, trace, mode, station="user",
                               approved=True, hook_warnings=hook_warnings)
        assert self._prompter is not None, "ASK 裁决缺 prompter"
        # 高危调用**不给**权限包选项：一句"同意相似命令"会把这个族放宽到整个
        # run（含非高危的同族兄弟），等于用一次点击在"逐条问危险命令"上开一
        # 道侧门。这也正是文档里"高危永不打包"那句话的落点——提示里干脆不
        # 出现这个选项，而不是出现了再在后面拦。
        prompt_call = call
        if high_risk and call.package is not None:
            prompt_call = replace(call, package=None)
            trace[risk_idx]["detail"] = "is_high_risk; package option withheld"
        # 应答形态兼容：既有实现给 ``(approved, remember)``，权限包多给一个
        # 第三位。PermissionAnswer 负责把两者归一。
        answer = PermissionAnswer.from_value(await self._prompter(prompt_call, perm))
        if not answer.approved:
            return self._final(
                call, Verdict.DENY, trace, mode, station="user",
                reason="Permission denied by user", hook_warnings=hook_warnings,
            )
        # manual 模式绝不落盘规则（双保险；prompter 侧 can_remember 已挡）
        if answer.remember and call.args_summary and mode != "manual":
            self._rules().add_allow(f"{name}({call.args_summary})")
            v = Verdict.ALLOW_SESSION
            relaxed_by = "stored"
        elif answer.package and call.family and self._grant is not None:
            # 权限包：把"本 run 内该族已批准"落进批准集（记账在 executor
            # 侧，先于后续调用；同批其余成员会在⑥站被放宽放行）。
            # 高危例外：选项已收回（见⑦站上方），万一客户端仍回了一个
            # package 位，也只当"允许这一次"——绝不为危险调用立一条族规。
            if not high_risk:
                self._grant(call, answer)
                v = Verdict.ALLOW_SESSION
                relaxed_by = "run_package"
            else:
                v = Verdict.ALLOW_ONCE
        else:
            v = Verdict.ALLOW_ONCE
        return self._final(call, v, trace, mode, station="user", approved=True,
                           hook_warnings=hook_warnings, relaxed_by=relaxed_by)

    # ── internals ───────────────────────────────────────────────

    def _note_widen(self, call: GateCall, mode: str, discarded: list) -> None:
        """记一次安全棘轮收紧（§2.1 "只紧不松"）。

        钩子的降宽贡献被丢弃（见 ``hooks.HookOutcome.widen_discarded``）——
        裁决结果不受影响（本就没有放宽的路径），但**这件事要留痕**：收紧是
        跨会话事实，记 ``ratchet_tightened`` 决策（落全局账本）。同一份贡献
        只记一次：否则每个工具调用都会刷一条。
        """
        if self._ratchet is None:
            return
        for item in discarded:
            key = (call.tool_name, str(item))
            if key in self._ratcheted:
                continue
            self._ratcheted.add(key)
            try:
                self._ratchet({
                    "type": "ratchet_tightened",
                    "where": "hooks",
                    "tool": call.tool_name,
                    "mode": mode,
                    "discarded": str(item),
                })
            except Exception:
                # 棘轮记账是证据系统，不该成为单点（与 emit 同纪律）
                pass

    def _final(
        self,
        call: GateCall,
        verdict: Verdict,
        trace: list,
        mode: str,
        *,
        station: str,
        approved: bool = False,
        reason: str = "",
        hook_warnings: Optional[list] = None,
        relaxed_by: str = "",
    ) -> Adjudication:
        """收口：补最后一站 trace，记账，返回裁决。"""
        trace.append({
            "station": station,
            "verdict": verdict.name,
            "detail": reason,
        })
        # 记账先于动作：裁决先落账，工具后执行（宁可记了没执行）。
        self._emit(
            "permission_decision",
            {
                "type": "permission_decision",
                "tool": call.tool_name,
                "args_summary": call.args_summary,
                "verdict": verdict.name,
                "approved": approved,
                "reason": reason,
                "mode": mode,
                "stations": trace,
                "hook_warnings": hook_warnings or [],
                # 权限包取证三件套：族、包规模/标签、放宽通道。旧消费者
                # 只读自己认识的键，多出这三个不改变任何行为。
                "family": call.family,
                "package": _package_meta(call.package),
                "relaxed_by": relaxed_by,
            },
            origin="kernel",
        )
        return Adjudication(
            approved=approved,
            verdict=verdict,
            reason=reason,
            hook_warnings=hook_warnings or [],
            relaxed_by=relaxed_by,
        )


def _package_meta(package: Any) -> Optional[dict]:
    """包视图 → 账本里的最小事实（规模 + 族标签），不含正文。"""
    if not isinstance(package, dict):
        return None
    return {
        "family": package.get("family", ""),
        "label": package.get("label", ""),
        "size": package.get("size", 1),
    }
