"""执行闸 Guard：半格折叠、七站固定序、hooks 映射、决策记账。

运行：``python -m pytest tests/kernel/test_guard.py -q``
"""

from __future__ import annotations

import pytest

from openx.kernel.audit.hooks import HookRunner
from openx.kernel.audit.guard import GateCall, Guard, Verdict
from openx.permissions import Permission, PermissionLevel, PermissionRules


class FakeTool:
    """形状最小集：Guard 只碰 permission / auto_allowed / is_high_risk。"""

    def __init__(self, level=PermissionLevel.ALLOW, reason="", auto=False, risk=False):
        self._perm = Permission(level=level, reason=reason)
        self._auto = auto
        self._risk = risk

    @property
    def permission(self):
        return self._perm

    def auto_allowed(self, args):
        return self._auto

    def is_high_risk(self, args):
        return self._risk


def make_guard(
    *,
    rules=None,
    mode="auto",
    auto_approve=False,
    hooks=None,
    prompt_answer=(True, False),
    ratchet=None,
    granted=None,
    grant=None,
):
    """Guard + 事件收集器 + 弹窗记录器。prompter 缺省直接批准。

    ``granted`` / ``grant`` 是权限包（run 批准集）的两个注入点，缺省 None
    ——不接线时内核行为与没有权限包时逐字一致。
    """
    events: list[dict] = []
    prompts: list[dict] = []
    rules_obj = rules if rules is not None else PermissionRules()

    async def prompter(call, perm):
        entry = {"tool": call.tool_name, "summary": call.args_summary}
        # 权限包视图：**不出现这个键** = 弹窗里没有"同意相似命令"选项
        if call.package is not None:
            entry["package"] = call.package
        prompts.append(entry)
        return prompt_answer

    guard = Guard(
        emit=lambda type_, payload, **kw: events.append(payload),
        rules=lambda: rules_obj,
        hooks=hooks,
        prompter=prompter,
        mode=lambda: mode,
        auto_approve=lambda: auto_approve,
        ratchet=ratchet,
        granted=granted,
        grant=grant,
    )
    return guard, events, prompts, rules_obj


def call(tool, name="fake", args=None, summary="", family="", package=None):
    return GateCall(name, tool, args or {}, summary, family, package)


# ── 半格 ────────────────────────────────────────────────────────


class TestLattice:
    def test_ordering(self):
        assert Verdict.DENY < Verdict.ASK < Verdict.ALLOW_ONCE
        assert Verdict.ALLOW_ONCE < Verdict.ALLOW_SESSION < Verdict.ALLOW

    def test_min_is_tighten(self):
        assert min(Verdict.ALLOW, Verdict.ASK) is Verdict.ASK
        assert min(Verdict.DENY, Verdict.ASK) is Verdict.DENY


# ── ① 硬拒绝 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestHardDeny:
    async def test_plan_mode_blocks_ask_tool(self):
        g, events, _, _ = make_guard(mode="plan")
        adj = await g.gate(call(FakeTool(PermissionLevel.ASK)))
        assert not adj.approved and adj.verdict is Verdict.DENY
        assert "exit_plan_mode" in adj.reason

    async def test_plan_mode_exempts_exit_plan_mode(self):
        g, _, _, _ = make_guard(mode="plan")
        adj = await g.gate(call(FakeTool(PermissionLevel.ALLOW), name="exit_plan_mode"))
        assert adj.approved

    async def test_choose_mode_only_in_manual(self):
        g, _, _, _ = make_guard(mode="auto")
        adj = await g.gate(call(FakeTool(), name="choose_mode"))
        assert not adj.approved and "manual mode" in adj.reason
        g2, _, _, _ = make_guard(mode="manual")
        adj2 = await g2.gate(call(FakeTool(), name="choose_mode"))
        assert adj2.approved

    async def test_enter_plan_mode_only_outside_plan(self):
        """进入计划模式的工具在 plan 下是重复动作，硬拒绝（该走 exit_plan_mode）。"""
        for mode in ("manual", "auto"):
            g, _, _, _ = make_guard(mode=mode)
            adj = await g.gate(call(FakeTool(), name="enter_plan_mode"))
            assert adj.approved, mode
        g_plan, _, _, _ = make_guard(mode="plan")
        adj_plan = await g_plan.gate(call(FakeTool(), name="enter_plan_mode"))
        assert not adj_plan.approved and "exit_plan_mode" in adj_plan.reason

    async def test_stored_deny_blocks(self):
        rules = PermissionRules(deny=["fake(*)"])
        g, _, _, _ = make_guard(rules=rules)
        adj = await g.gate(call(FakeTool(), args={"file_path": "x.py"}, summary="x.py"))
        assert not adj.approved and "stored deny rule" in adj.reason

    async def test_goal_gates_only_inside_goal_mode(self):
        """goal 的三道阶段闸门（澄清/计划/比对）在别的模式下没有状态机可推。"""
        # 与 tools 层共用同一份名字口径（那里是真源）
        from openx.tools.goal_tools import GOAL_TOOL_NAMES

        for name in GOAL_TOOL_NAMES:
            for mode in ("manual", "auto", "plan"):
                g, _, _, _ = make_guard(mode=mode)
                adj = await g.gate(call(FakeTool(), name=name))
                assert not adj.approved, f"{name} 不该在 {mode} 下放行"
                assert "only exists in goal mode" in adj.reason
            g_goal, _, _, _ = make_guard(mode="goal")
            adj_goal = await g_goal.gate(call(FakeTool(), name=name))
            assert adj_goal.approved, name

    async def test_goal_mode_denies_mode_negotiation_tools(self):
        """goal 模式里 choose_mode / enter_plan_mode 都无意义（模式已定）。"""
        g, _, _, _ = make_guard(mode="goal")
        for name in ("choose_mode", "enter_plan_mode"):
            adj = await g.gate(call(FakeTool(), name=name))
            assert not adj.approved, name

    async def test_goal_mode_uses_auto_permission_flow(self):
        """goal 与 auto 同闸门：常规流放行，高危命令照样弹窗。"""
        g, _, prompts, _ = make_guard(mode="goal", auto_approve=True)
        adj = await g.gate(call(FakeTool(PermissionLevel.ASK, auto=True)))
        assert adj.approved and not prompts
        g2, _, prompts2, _ = make_guard(mode="goal", auto_approve=True)
        adj2 = await g2.gate(call(FakeTool(PermissionLevel.ASK, risk=True)))
        assert adj2.approved and len(prompts2) == 1  # 高危恒弹窗


# ── ②③⑤⑥ 折叠序 ────────────────────────────────────────────────


@pytest.mark.asyncio
class TestFolding:
    async def test_allow_tool_passes_silently(self):
        g, _, prompts, _ = make_guard()
        adj = await g.gate(call(FakeTool()))
        assert adj.approved and adj.verdict is Verdict.ALLOW and not prompts

    async def test_auto_allowed_whitelist_skips_prompt(self):
        g, _, prompts, _ = make_guard()
        tool = FakeTool(PermissionLevel.ASK, auto=True)
        adj = await g.gate(call(tool))
        assert adj.approved and adj.verdict is Verdict.ALLOW and not prompts

    async def test_stored_allow_widens_to_session(self):
        rules = PermissionRules(allow=["fake(x.py)"])
        g, _, prompts, _ = make_guard(rules=rules)
        tool = FakeTool(PermissionLevel.ASK)
        adj = await g.gate(call(tool, args={"file_path": "x.py"}, summary="x.py"))
        assert adj.approved and adj.verdict is Verdict.ALLOW_SESSION and not prompts

    async def test_high_risk_not_skippable_by_stored_allow(self):
        """③抬严后⑥不得放宽：已存规则永不跳过危险弹窗。"""
        rules = PermissionRules(allow=["fake(x.py)"])
        g, _, prompts, _ = make_guard(rules=rules, auto_approve=True)
        tool = FakeTool(PermissionLevel.ASK, risk=True)
        adj = await g.gate(call(tool, args={"file_path": "x.py"}, summary="x.py"))
        assert adj.approved and len(prompts) == 1  # 弹了

    async def test_manual_forces_prompt_despite_rules_and_auto_approve(self):
        """⑤抬严：manual 下 ASK 工具逐项弹窗，存储规则/auto_approve 不跳过。"""
        rules = PermissionRules(allow=["fake(x.py)"])
        g, _, prompts, _ = make_guard(rules=rules, mode="manual", auto_approve=True)
        tool = FakeTool(PermissionLevel.ASK)
        adj = await g.gate(call(tool, args={"file_path": "x.py"}, summary="x.py"))
        assert adj.approved and len(prompts) == 1

    async def test_tool_deny_overridable_by_stored_allow(self):
        """现状语义：用户显式落盘的 allow 规则可越过工具级 DENY。"""
        rules = PermissionRules(allow=["fake"])
        g, _, _, _ = make_guard(rules=rules)
        tool = FakeTool(PermissionLevel.DENY, reason="danger")
        adj = await g.gate(call(tool))
        assert adj.approved and adj.verdict is Verdict.ALLOW_SESSION
        # 无规则时工具级 DENY 终局
        g2, _, _, _ = make_guard()
        adj2 = await g2.gate(call(tool))
        assert not adj2.approved and "danger" in adj2.reason


# ── ⑦ 用户裁决 ───────────────────────────────────────────────────


@pytest.mark.asyncio
class TestUserVerdict:
    async def test_auto_approve_answers_allow(self):
        g, _, prompts, _ = make_guard(auto_approve=True)
        adj = await g.gate(call(FakeTool(PermissionLevel.ASK)))
        assert adj.approved and not prompts

    async def test_user_reject_is_deny(self):
        g, _, _, _ = make_guard(prompt_answer=(False, False))
        adj = await g.gate(call(FakeTool(PermissionLevel.ASK)))
        assert not adj.approved and adj.reason == "Permission denied by user"

    async def test_remember_persists_rule(self, tmp_path, monkeypatch):
        import openx.permissions as perm_mod

        settings = tmp_path / "settings.json"
        rules = PermissionRules()
        monkeypatch.setattr(rules, "save", lambda path=None: None)  # 不落盘
        g, _, _, _ = make_guard(rules=rules, prompt_answer=(True, True))
        adj = await g.gate(
            call(FakeTool(PermissionLevel.ASK), args={"file_path": "x.py"}, summary="x.py")
        )
        assert adj.approved and adj.verdict is Verdict.ALLOW_SESSION
        assert rules.check("fake", "x.py") is PermissionLevel.ALLOW

    async def test_manual_never_persists_rule(self):
        rules = PermissionRules()
        g, _, _, _ = make_guard(rules=rules, mode="manual", prompt_answer=(True, True))
        adj = await g.gate(
            call(FakeTool(PermissionLevel.ASK), args={"file_path": "x.py"}, summary="x.py")
        )
        assert adj.approved and adj.verdict is Verdict.ALLOW_ONCE
        assert rules.check("fake", "x.py") is None


# ── 权限包：⑥ 站 run 批准集 / ⑦ 站包批准 ─────────────────────────


@pytest.mark.asyncio
class TestRunPackage:
    """本 run 的包批准集：⑥ 站唯一第二个放宽通道，但只对非高危生效。"""

    async def test_run_grant_relaxes_without_prompt(self):
        g, _, prompts, _ = make_guard(granted=lambda fam: fam == "fake")
        adj = await g.gate(call(FakeTool(PermissionLevel.ASK), family="fake"))
        assert adj.approved and adj.verdict is Verdict.ALLOW_SESSION
        assert adj.relaxed_by == "run_package"
        assert not prompts

    async def test_other_family_still_prompts(self):
        g, _, prompts, _ = make_guard(granted=lambda fam: fam == "shell:git")
        adj = await g.gate(call(FakeTool(PermissionLevel.ASK), family="fake"))
        assert adj.approved and len(prompts) == 1
        assert adj.relaxed_by == ""

    async def test_high_risk_never_relaxed_by_run_package(self):
        """③排在⑥之前：包批准（哪怕是刚按下的）也不放宽高危。"""
        g, _, prompts, _ = make_guard(granted=lambda fam: True)
        adj = await g.gate(call(FakeTool(PermissionLevel.ASK, risk=True), family="fake"))
        assert adj.approved and len(prompts) == 1
        assert adj.verdict is not Verdict.ALLOW_SESSION

    async def test_manual_grant_relaxes_but_stored_rule_does_not(self):
        """manual 的逐项强制挡得住缓存规则，挡不住当场按下的包批准。"""
        rules = PermissionRules(allow=["fake(x.py)"])
        g, _, prompts, _ = make_guard(rules=rules, mode="manual", granted=lambda f: True)
        adj = await g.gate(
            call(FakeTool(PermissionLevel.ASK), args={"file_path": "x.py"},
                 summary="x.py", family="fake")
        )
        assert adj.approved and not prompts and adj.relaxed_by == "run_package"
        g2, _, prompts2, _ = make_guard(rules=rules, mode="manual")
        await g2.gate(
            call(FakeTool(PermissionLevel.ASK), args={"file_path": "x.py"}, summary="x.py")
        )
        assert len(prompts2) == 1  # 无包批准时存储规则照旧被 ⑤ 挡住

    async def test_package_answer_records_grant(self):
        """⑦ 站收到三元组 → 落进批准集（回调一次），本批其余成员随后免问。"""
        granted: set[str] = set()
        recorded: list[dict] = []

        def grant(call_obj, _answer):
            recorded.append({"family": call_obj.family,
                             "size": call_obj.package.get("size")})
            granted.add(call_obj.family)

        pkg = {"family": "fake", "label": "fake", "size": 3, "members": []}
        g, events, prompts, _ = make_guard(
            granted=lambda fam: fam in granted,
            grant=grant,
            prompt_answer=(True, False, True),
        )
        adj = await g.gate(call(FakeTool(PermissionLevel.ASK), family="fake",
                                package=pkg))
        assert adj.approved and adj.verdict is Verdict.ALLOW_SESSION
        assert adj.relaxed_by == "run_package"
        assert recorded == [{"family": "fake", "size": 3}]
        assert len(prompts) == 1
        # 同族后续调用凭批准集直接放行，不再弹窗
        adj2 = await g.gate(call(FakeTool(PermissionLevel.ASK), family="fake",
                                 package=pkg))
        assert adj2.approved and not prompts[1:]
        # 账本带取证三件套
        last = events[-1]
        assert last["family"] == "fake" and last["relaxed_by"] == "run_package"
        assert last["package"] == {"family": "fake", "label": "fake", "size": 3}

    async def test_high_risk_prompt_withholds_the_package_option(self):
        """高危弹窗里不出现"同意相似命令"：选项挡在弹窗之前，不靠后置拦截。"""
        g, events, prompts, _ = make_guard(prompt_answer=(True, False, True))
        pkg = {"family": "shell:rm", "label": "rm", "size": 2, "members": []}
        adj = await g.gate(
            call(FakeTool(PermissionLevel.ASK, risk=True), name="rm",
                 family="shell:rm", package=pkg)
        )
        # 弹窗看到的 call 没有包视图；工具名/参数照旧
        assert prompts and "package" not in prompts[0]
        assert prompts[0]["tool"] == "rm"
        # ③ 站 detail 记下"选项已收回"（取证：为什么这次没有包按钮）
        high_risk_station = [s for s in events[-1]["stations"] if s["station"] == "high_risk"]
        assert high_risk_station[0]["detail"].endswith("package option withheld")
        # 即便客户端仍回了 package 位，也只当"这一次"，不立族规
        assert adj.approved and adj.verdict is not Verdict.ALLOW_SESSION
        assert adj.relaxed_by == ""

    async def test_two_tuple_answer_still_backward_compatible(self):
        """既有 prompter 回二元组 → 不触发包批准，行为与权限包之前一致。"""
        recorded: list = []
        g, _, _, _ = make_guard(
            prompt_answer=(True, True),
            grant=lambda c, a: recorded.append(c),
            granted=lambda fam: False,
        )
        adj = await g.gate(
            call(FakeTool(PermissionLevel.ASK), args={"file_path": "x.py"},
                 summary="x.py", family="fake")
        )
        assert adj.approved and adj.verdict is Verdict.ALLOW_SESSION
        assert adj.relaxed_by == "stored" and not recorded


# ── ④ hooks 映射（§2.2 映射表）────────────────────────────────────


@pytest.mark.asyncio
class TestHookMapping:
    def _runner(self, command):
        return HookRunner({"PreToolUse": [
            {"hooks": [{"type": "command", "command": command}]},
        ]})

    async def test_exit2_is_deny(self):
        g, _, _, _ = make_guard(hooks=self._runner("echo veto >&2; exit 2"))
        adj = await g.gate(call(FakeTool()))
        assert not adj.approved and "veto" in adj.reason

    async def test_stdout_block_json_is_deny(self):
        cmd = "cat > /dev/null; echo '{\"decision\": \"block\", \"reason\": \"policy\"}'"
        g, _, _, _ = make_guard(hooks=self._runner(cmd))
        adj = await g.gate(call(FakeTool()))
        assert not adj.approved and "policy" in adj.reason

    async def test_exit0_abstains(self):
        g, _, _, _ = make_guard(hooks=self._runner("exit 0"))
        adj = await g.gate(call(FakeTool()))
        assert adj.approved

    async def test_failure_abstains_with_warning(self):
        """故障非零 -> 无意见 + warning（行为≡现状：不阻断）。"""
        g, events, _, _ = make_guard(hooks=self._runner("exit 3"))
        adj = await g.gate(call(FakeTool()))
        assert adj.approved and adj.hook_warnings
        # warning 进决策 payload
        assert events[-1]["hook_warnings"] == adj.hook_warnings

    async def test_hook_can_veto_stored_allow(self):
        """④排在⑥前：策略驳回已被缓存批准的调用。"""
        rules = PermissionRules(allow=["fake"])
        g, _, _, _ = make_guard(rules=rules, hooks=self._runner("exit 2"))
        adj = await g.gate(call(FakeTool(PermissionLevel.ASK)))
        assert not adj.approved

    async def test_widen_attempt_is_discarded_and_recorded(self):
        """§2.1：钩子的降宽贡献被丢弃，裁决不变（只紧不松），但收紧留痕。"""
        cmd = "cat > /dev/null; echo '{\"permissionDecision\": \"allow\"}'"
        seen: list[dict] = []
        g, events, prompts, _ = make_guard(
            hooks=self._runner(cmd), ratchet=seen.append,
        )
        adj = await g.gate(call(FakeTool(PermissionLevel.ASK)))

        # 裁决 ≡ 现状：allow 企图既没放行也没跳过弹窗——ASK 仍走用户裁决
        assert prompts == [{"tool": "fake", "summary": ""}]
        assert adj.verdict is Verdict.ALLOW_ONCE
        assert events[-1]["verdict"] == "ALLOW_ONCE"
        assert "discarded" in adj.hook_warnings[-1]
        assert seen == [{
            "type": "ratchet_tightened", "where": "hooks", "tool": "fake",
            "mode": "auto", "discarded": adj.hook_warnings[-1],
        }]

    async def test_repeated_widen_attempt_recorded_once(self):
        """同一份降宽贡献只记一次：否则每个工具调用都刷一条决策事件。"""
        cmd = "cat > /dev/null; echo '{\"permissionDecision\": \"allow\"}'"
        seen: list[dict] = []
        g, _, _, _ = make_guard(hooks=self._runner(cmd), ratchet=seen.append)
        for _ in range(3):
            await g.gate(call(FakeTool()))
        assert len(seen) == 1

    async def test_nested_hook_specific_output_widen_discarded(self):
        """Claude Code 的 hookSpecificOutput 内层 permissionDecision 同样丢弃。"""
        cmd = (
            "cat > /dev/null; echo '{\"hookSpecificOutput\": "
            "{\"hookEventName\": \"PreToolUse\", \"permissionDecision\": \"approve\"}}'"
        )
        seen: list[dict] = []
        g, _, prompts, _ = make_guard(hooks=self._runner(cmd), ratchet=seen.append)
        adj = await g.gate(call(FakeTool(PermissionLevel.ASK)))
        assert prompts and adj.verdict is Verdict.ALLOW_ONCE and len(seen) == 1

    async def test_ratchet_failure_never_breaks_gate(self):
        """棘轮记账是证据系统，不该成为单点（与 emit 同纪律）。"""
        cmd = "cat > /dev/null; echo '{\"permissionDecision\": \"allow\"}'"

        def boom(payload):
            raise RuntimeError("ledger down")

        g, _, _, _ = make_guard(hooks=self._runner(cmd), ratchet=boom)
        adj = await g.gate(call(FakeTool()))
        assert adj.approved  # 裁决照常

    async def test_deny_declaration_is_not_a_widen_attempt(self):
        """``permissionDecision: deny`` 不是降宽：不记 ratchet（行为 ≡ 现状）。"""
        cmd = "cat > /dev/null; echo '{\"permissionDecision\": \"deny\"}'"
        seen: list[dict] = []
        g, _, _, _ = make_guard(hooks=self._runner(cmd), ratchet=seen.append)
        adj = await g.gate(call(FakeTool()))
        assert adj.approved and seen == []


# ── 决策记账 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestDecisionLedger:
    async def test_every_gate_emits_decision_with_trace(self):
        g, events, _, _ = make_guard()
        await g.gate(call(FakeTool(), args={"a": 1}, summary="s"))
        assert len(events) == 1
        ev = events[0]
        assert ev["type"] == "permission_decision"
        assert ev["tool"] == "fake" and ev["args_summary"] == "s"
        assert ev["approved"] is True and ev["verdict"] == "ALLOW"
        stations = [s["station"] for s in ev["stations"]]
        assert stations == [
            "hard_deny", "self_declared", "high_risk",
            "policy_hooks", "force_prompt", "stored", "user",
        ]

    async def test_deny_also_emits(self):
        """记账先于动作：拒绝同样留痕（宁可记了没执行）。"""
        g, events, _, _ = make_guard(mode="plan")
        await g.gate(call(FakeTool(PermissionLevel.ASK)))
        assert events[-1]["approved"] is False
        assert events[-1]["verdict"] == "DENY"
