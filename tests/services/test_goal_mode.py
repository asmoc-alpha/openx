"""Goal 模式（三段式收敛）回归测试 —— 澄清 → 计划/执行 → 比对。

覆盖：
- ``/goal <objective>`` 起跑：mode/phase/pending_turn/schema/系统提示一次到位；
- goal 三道闸门工具的可见性（仅 goal 模式）与 guard 硬拒绝（tests/kernel）；
- ①澄清：确认 / 需要修改 / 放弃 / 坏契约（弹窗之前就拒）；
- ②计划：步骤原地写入 ``agent.todos``（同一 list 对象）+ 阶段转执行；
- ③比对：真跑验证命令，全绿达成、失败回到计划（attempt+1）、**三次不过即失败**；
- 回合边界驱动器：推进过 → 给出下一阶段指令；没推进 → 提醒（封顶判失败）；
- ``/goal`` 状态面板 / ``/goal off`` / ``/clear`` 收口 / 子代理无 goal 能力；
- 阶段变化同步进系统提示（``_sync_system_message`` 下一轮即生效）。

风格：pytest-asyncio auto、手写 FakeLLM/FakeShell，禁 unittest.mock。

运行：``python -m pytest tests/services/test_goal_mode.py -q``
"""

from __future__ import annotations

import json

import pytest

from openx.config import OpenXConfig
from openx.goal import (
    MAX_ATTEMPTS,
    NUDGE_LIMIT,
    PHASE_CLARIFY,
    PHASE_EXECUTE,
    PHASE_PLAN,
    STATE_ABORTED,
    STATE_ACHIEVED,
    STATE_FAILED,
    VerifyRun,
)
from openx.llm import StreamDone
from openx.permissions import Permission, PermissionRules
from openx.tools.base import Tool, ToolResult
from openx.tools.goal_tools import GOAL_TOOL_NAMES

# ── Fakes ────────────────────────────────────────────────────────


class FakeLLM:
    """可脚本化假 LLM：``(content, tool_calls)`` 序列，chat/stream 同一份。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.call_count = 0
        #: 每次请求收到的 messages 快照（断言系统提示/续跑指令用）
        self.seen: list[list[dict]] = []

    def _next(self, messages):
        self.seen.append(list(messages))
        content, tool_calls = self.responses[self.call_count]
        self.call_count += 1
        resp = {"role": "assistant", "content": content}
        if tool_calls:
            resp["tool_calls"] = tool_calls
        return resp

    async def stream_chat(self, messages, tools=None):
        resp = self._next(messages)
        yield StreamDone(response=resp, token_count=5, input_tokens=10)

    async def chat(self, messages, tools=None, stream=True):
        return self._next(messages)


class FakeShell(Tool):
    """假的 shell 工具：ALLOW 级、按脚本返回成功/失败（绝不真跑进程）。"""

    name = "shell"
    description = "fake shell"
    parameters = {
        "type": "object",
        "properties": {"command": {"type": "string"}},
        "required": ["command"],
    }

    def __init__(self, ok: bool = True):
        self.ok = ok
        self.calls: list[str] = []

    @property
    def permission(self):
        return Permission.allow()

    async def execute(self, command: str = "", **_kw):
        self.calls.append(command)
        return ToolResult(
            output="412 passed" if self.ok else "2 failed",
            error="" if self.ok else "Exit code: 1",
        )


def _make_agent(tmp_path, responses=()):
    from openx.agent import OpenXAgent

    config = OpenXConfig()
    config.workspace = str(tmp_path)
    config.model = "test-model"
    agent = OpenXAgent(config)
    agent.llm = FakeLLM(responses)
    agent.tool_executor._rules = PermissionRules()  # 忽略真实 settings.json
    # 弹窗不外抛、不读 stdin：ask_user 的契约确认一律 "Confirm"
    agent.console.ask_user_question = lambda q, o, multi_select=False: ["Confirm"]
    return agent


def _schema_names(agent) -> set[str]:
    return {s["function"]["name"] for s in agent.tool_schemas}


def _tool_call(name: str, args: dict, call_id: str = "c1") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def _clarified(agent) -> None:
    """把 agent 推到 plan 阶段（绕过弹窗，直接用状态机）。"""
    goal = agent.goal
    goal.clarify(
        "tests 全绿且不新增 skip",
        ["pytest 全绿", "无新增 skip"],
        ["python -m pytest tests -q"],
    )


# ── 1. 起跑与可见性 ──────────────────────────────────────────────


class TestStart:
    def test_goal_command_starts_clarify_phase(self, tmp_path):
        agent = _make_agent(tmp_path)
        goal = agent.start_goal("让 tests 全绿")

        assert agent.mode == "goal"
        assert goal.is_open and goal.phase == PHASE_CLARIFY
        assert goal.objective == "让 tests 全绿"
        # 起跑即给出澄清指令——入口下一拍直接开跑，用户不必再催
        assert agent.pending_turn and "goal_clarify" in agent.pending_turn
        # 系统提示已切到 goal 契约（含目标原文）
        assert "Goal mode is active" in agent._system_prompt
        assert "让 tests 全绿" in agent._system_prompt

    def test_goal_tools_only_visible_in_goal_mode(self, tmp_path):
        agent = _make_agent(tmp_path)
        names = _schema_names(agent)
        assert not (names & set(GOAL_TOOL_NAMES)), "manual 下不该看见 goal 闸门"
        assert "choose_mode" in names and "enter_plan_mode" in names

        agent.start_goal("目标")
        names = _schema_names(agent)
        assert set(GOAL_TOOL_NAMES) <= names
        # goal 下不再提供模式询问/计划入口（模式已定）
        assert "choose_mode" not in names
        assert "enter_plan_mode" not in names

    def test_set_mode_goal_without_objective_raises(self, tmp_path):
        agent = _make_agent(tmp_path)
        with pytest.raises(ValueError, match="/goal"):
            agent.set_mode("goal")
        assert agent.mode == "manual"

    def test_mode_command_rejects_bare_goal(self, tmp_path):
        from openx.app.cli.commands import handle_slash_command

        agent = _make_agent(tmp_path)
        warnings: list[str] = []
        agent.console.print_warning = lambda msg, *a, **k: warnings.append(str(msg))
        keep = asyncio_run(handle_slash_command("mode", agent, agent.console, ["goal"]))
        assert keep is True
        assert agent.mode == "manual"
        assert any("/goal <" in w for w in warnings)

    def test_subagent_has_no_goal_tools(self, tmp_path):
        from openx.agent import OpenXAgent

        parent = _make_agent(tmp_path)
        config = OpenXConfig()
        config.workspace = str(tmp_path)
        config.model = "test-model"
        child = OpenXAgent(config, parent=parent)
        # 子代理拿不到三道闸门（结构性工具仅顶层实例化）
        assert not (set(child.tools) & set(GOAL_TOOL_NAMES))
        with pytest.raises(ValueError, match="sub-agent"):
            child.start_goal("不该发生")


# ── 2. ①澄清 ─────────────────────────────────────────────────────


class TestClarify:
    @pytest.mark.asyncio
    async def test_confirm_records_contract_and_moves_to_plan(self, tmp_path):
        agent = _make_agent(tmp_path)
        agent.start_goal("让 tests 全绿")
        tool = agent.tools["goal_clarify"]

        result = await tool.execute(
            clarified="tests 全绿且不新增 skip",
            criteria=["pytest 全绿"],
            verify=["python -m pytest tests -q"],
        )

        assert result.success, result.output
        goal = agent.goal
        assert goal.phase == PHASE_PLAN and goal.attempt == 1
        assert goal.verify == ["python -m pytest tests -q"]
        assert goal.gates == 1  # 闸门记账 → 回合边界据此判断"推进了"
        # 阶段变化的提示同步重建（下一轮请求即生效）
        assert "Goal mode is active" in agent._system_prompt

    @pytest.mark.asyncio
    async def test_bad_contract_rejected_before_dialog(self, tmp_path):
        agent = _make_agent(tmp_path)
        agent.start_goal("目标")
        asked: list[str] = []
        agent.console.ask_user_question = (
            lambda q, o, multi_select=False: asked.append(q) or ["Confirm"]
        )

        result = await agent.tools["goal_clarify"].execute(
            clarified="x", criteria=["c"], verify=[]
        )

        assert not result.success and "verification command" in result.error
        assert asked == [], "坏契约绝不该弹窗打扰用户"
        assert agent.goal.phase == PHASE_CLARIFY

    @pytest.mark.asyncio
    async def test_amend_keeps_clarify_phase(self, tmp_path):
        agent = _make_agent(tmp_path)
        agent.start_goal("目标")
        agent.console.ask_user_question = (
            lambda q, o, multi_select=False: ["Needs changes"]
        )
        result = await agent.tools["goal_clarify"].execute(
            clarified="x", criteria=["c"], verify=["true"]
        )
        assert result.success and agent.goal.phase == PHASE_CLARIFY
        assert "ask_user" in result.output

    @pytest.mark.asyncio
    async def test_abandon_ends_goal(self, tmp_path):
        agent = _make_agent(tmp_path)
        agent.start_goal("目标")
        agent.console.ask_user_question = (
            lambda q, o, multi_select=False: ["Abandon goal"]
        )
        result = await agent.tools["goal_clarify"].execute(
            clarified="x", criteria=["c"], verify=["true"]
        )
        assert result.success and agent.goal.state == STATE_ABORTED
        assert agent.mode == "manual"  # 回到进入 goal 前的模式


# ── 3. ②计划 ─────────────────────────────────────────────────────


class TestPlan:
    @pytest.mark.asyncio
    async def test_plan_writes_todos_in_place_and_enters_execute(self, tmp_path):
        agent = _make_agent(tmp_path)
        agent.start_goal("目标")
        _clarified(agent)
        todos_before = id(agent.todos)

        result = await agent.tools["goal_plan"].execute(
            steps=["修 test_a", "修 test_b"]
        )

        assert result.success, result.output
        assert agent.goal.phase == PHASE_EXECUTE
        assert [t["content"] for t in agent.todos] == ["修 test_a", "修 test_b"]
        assert id(agent.todos) == todos_before, "todos 必须原地写（共享同一 list）"

    @pytest.mark.asyncio
    async def test_plan_rejected_outside_plan_phase(self, tmp_path):
        agent = _make_agent(tmp_path)
        agent.start_goal("目标")
        # 还在澄清阶段：指回 goal_clarify，且不是错误（模型读得懂就够）
        result = await agent.tools["goal_plan"].execute(steps=["x"])
        assert result.success and "goal_clarify" in result.output


# ── 4. ③比对 ─────────────────────────────────────────────────────


class TestVerify:
    @pytest.mark.asyncio
    async def test_green_runs_commands_and_achieves(self, tmp_path):
        agent = _make_agent(tmp_path)
        agent.tools["shell"] = FakeShell(ok=True)
        agent.start_goal("目标")
        _clarified(agent)
        await agent.tools["goal_plan"].execute(steps=["实现"])

        result = await agent.tools["goal_verify"].execute(notes="一次过")

        assert result.success and "ACHIEVED" in result.output
        assert agent.goal.state == STATE_ACHIEVED
        assert agent.mode == "manual", "达成后必须退出 goal 模式"
        # 验证命令是**真跑**的（经执行闸），不是采信模型自述
        assert agent.tools["shell"].calls == ["python -m pytest tests -q"]

    @pytest.mark.asyncio
    async def test_failure_returns_to_plan_with_attempt_bump(self, tmp_path):
        agent = _make_agent(tmp_path)
        agent.tools["shell"] = FakeShell(ok=False)
        agent.start_goal("目标")
        _clarified(agent)
        await agent.tools["goal_plan"].execute(steps=["实现"])

        result = await agent.tools["goal_verify"].execute()

        assert result.success  # 非错误输出：模型该继续干，不是被拒
        assert "Failing checks" in result.output
        assert agent.goal.phase == PHASE_PLAN
        assert agent.goal.attempt == 2
        assert agent.mode == "goal"  # 还在推进，没退出

    @pytest.mark.asyncio
    async def test_three_failures_fail_the_goal(self, tmp_path):
        agent = _make_agent(tmp_path)
        agent.tools["shell"] = FakeShell(ok=False)
        agent.start_goal("目标")
        _clarified(agent)

        for expected_attempt in range(1, MAX_ATTEMPTS + 1):
            assert agent.goal.attempt == expected_attempt
            await agent.tools["goal_plan"].execute(steps=["再来一次"])
            result = await agent.tools["goal_verify"].execute()

        assert agent.goal.state == STATE_FAILED
        assert agent.mode == "manual"
        assert "FAILED" in result.output
        assert len(agent.goal.attempts) == MAX_ATTEMPTS

    @pytest.mark.asyncio
    async def test_verify_requires_execution_phase(self, tmp_path):
        agent = _make_agent(tmp_path)
        agent.start_goal("目标")
        _clarified(agent)
        result = await agent.tools["goal_verify"].execute()
        assert result.success and "goal_plan" in result.output
        assert agent.goal.attempt == 1, "没执行就比对不该消耗尝试次数"


# ── 5. 回合边界驱动器 ────────────────────────────────────────────


class TestTurnDriver:
    @pytest.mark.asyncio
    async def test_advancing_turn_queues_next_phase_prompt(self, tmp_path):
        agent = _make_agent(tmp_path, responses=[
            (None, [_tool_call("goal_clarify", {
                "clarified": "tests 全绿",
                "criteria": ["pytest 全绿"],
                "verify": ["python -m pytest tests -q"],
            })]),
            ("契约已确认，开始拆解。", None),
        ])
        agent.start_goal("让 tests 全绿")
        agent.take_pending_turn()  # 入口取走澄清指令（这里直接驱动一轮）

        chunks = [c async for c in agent.stream_run("（澄清指令）")]

        # 工具事件照常流出去（展示层据此画 ● goal_clarify 行）
        assert any(getattr(c, "name", "") == "goal_clarify" for c in chunks)
        assert agent.goal.phase == PHASE_PLAN
        # 推进过 → 下一拍是计划阶段的指令
        pending = agent.take_pending_turn()
        assert pending and "goal_plan" in pending

    @pytest.mark.asyncio
    async def test_stalled_turn_queues_reminder_then_fails(self, tmp_path):
        # 澄清阶段连续几个回合都不调闸门：先提醒，提醒用尽即判失败
        agent = _make_agent(tmp_path, responses=[
            (f"我先看看仓库 {i}。", None) for i in range(NUDGE_LIMIT + 2)
        ])
        agent.start_goal("让 tests 全绿")
        turn_input = agent.take_pending_turn()
        assert turn_input

        for reminder in range(1, NUDGE_LIMIT + 1):
            _ = [c async for c in agent.stream_run(turn_input)]
            turn_input = agent.take_pending_turn()
            assert turn_input and "phase gate not reached" in turn_input, (
                f"第 {reminder} 次未推进应给提醒"
            )
            assert agent.goal.phase == PHASE_CLARIFY

        # 提醒次数用尽后的下一次仍未推进 → goal 判失败并退出模式
        _ = [c async for c in agent.stream_run(turn_input)]
        assert agent.goal.state == STATE_FAILED
        assert agent.mode == "manual"
        assert agent.pending_turn is None
        assert agent.goal.turns == NUDGE_LIMIT + 1

    def test_goal_after_turn_noop_without_goal(self, tmp_path):
        agent = _make_agent(tmp_path)
        agent.goal_after_turn()
        assert agent.pending_turn is None


# ── 6. 收口路径 ─────────────────────────────────────────────────


class TestTeardown:
    def test_goal_off_command(self, tmp_path):
        from openx.app.cli.commands import handle_slash_command

        agent = _make_agent(tmp_path)
        agent.start_goal("目标")
        keep = asyncio_run(handle_slash_command("goal", agent, agent.console, ["off"]))
        assert keep is True
        assert agent.goal.state == STATE_ABORTED
        assert agent.mode == "manual"
        assert agent.pending_turn is None

    def test_leaving_goal_mode_aborts_open_goal(self, tmp_path):
        agent = _make_agent(tmp_path)
        agent.start_goal("目标")
        agent.set_mode("auto")
        assert agent.goal.state == STATE_ABORTED
        assert not agent.goal.is_open

    def test_clear_history_aborts_goal(self, tmp_path):
        agent = _make_agent(tmp_path)
        agent.start_goal("目标")
        agent.clear_history()
        assert agent.goal.state == STATE_ABORTED
        assert agent.mode == "manual"

    def test_goal_status_panel(self, tmp_path):
        from openx.app.cli.commands import handle_slash_command

        agent = _make_agent(tmp_path)
        infos: list[str] = []
        agent.console.print_info = lambda msg, *a, **k: infos.append(str(msg))
        agent.start_goal("让 tests 全绿")
        _clarified(agent)

        asyncio_run(handle_slash_command("goal", agent, agent.console, []))

        joined = "\n".join(infos)
        assert "让 tests 全绿" in joined
        assert "计划制订" in joined
        assert "python -m pytest tests -q" in joined
        assert "○" in joined  # 还没跑过 → 待验证标记


# ── 7. 阶段变化进系统提示 ───────────────────────────────────────


class TestPromptSync:
    @pytest.mark.asyncio
    async def test_phase_change_reaches_next_request(self, tmp_path):
        agent = _make_agent(tmp_path, responses=[
            (None, [_tool_call("goal_plan", {"steps": ["第一步"]}, "c2")]),
            ("做完了。", None),
        ])
        agent.start_goal("让 tests 全绿")
        _clarified(agent)

        _ = [c async for c in agent.stream_run("（计划指令）")]

        # 第二次请求的系统提示已含执行阶段与验证命令
        system = agent.llm.seen[-1][0]
        assert system["role"] == "system"
        assert "(`execute`)" in system["content"]
        assert "python -m pytest tests -q" in system["content"]


# ── 8. 端到端：一条 goal 从 /goal 走到终态 ──────────────────────


async def _drive(agent, limit: int = 8) -> int:
    """按入口的方式驱动回合：取 pending_turn → 跑一轮，直到没有下一拍。"""
    turns = 0
    while True:
        pending = agent.take_pending_turn()
        if pending is None:
            return turns
        turns += 1
        assert turns <= limit, "goal 驱动器没有收敛（可能死循环）"
        async for _chunk in agent.stream_run(pending):
            pass


class TestEndToEnd:
    @pytest.mark.asyncio
    async def test_protocol_reaches_achieved(self, tmp_path):
        from openx.app.cli.commands import handle_slash_command

        agent = _make_agent(tmp_path, responses=[
            # 澄清轮：问完用户 → 落契约（弹窗由 _make_agent 固定为 Confirm）
            (None, [_tool_call("goal_clarify", {
                "clarified": "tests 全绿且不新增 skip",
                "criteria": ["pytest 全绿"],
                "verify": ["python -m pytest tests -q"],
            }, "c1")]),
            ("契约已确认。", None),
            # 计划轮
            (None, [_tool_call("goal_plan", {"steps": ["跑一遍 pytest"]}, "c2")]),
            # 执行 + 比对（同一回合内继续）
            (None, [_tool_call("goal_verify", {"notes": "一次过"}, "c3")]),
            ("目标已达成。", None),
        ])
        agent.tools["shell"] = FakeShell(ok=True)

        # 用户敲 /goal：起跑即装好澄清指令
        await handle_slash_command("goal", agent, agent.console, ["让", "tests", "全绿"])
        assert agent.mode == "goal" and agent.goal.phase == PHASE_CLARIFY

        turns = await _drive(agent)

        assert agent.goal.state == STATE_ACHIEVED
        assert agent.mode == "manual", "达成后模式必须还原"
        assert agent.tools["shell"].calls == ["python -m pytest tests -q"]
        # 澄清 → 计划 →（执行+比对）由驱动器自动推进，用户只敲了一条命令
        assert turns >= 2

    @pytest.mark.asyncio
    async def test_protocol_fails_after_three_attempts(self, tmp_path):
        agent = _make_agent(tmp_path)
        agent.tools["shell"] = FakeShell(ok=False)
        # 每轮：计划 → 比对（三次都不达标），最后再补一句文本收尾
        scripted: list[tuple] = [
            item
            for n in range(1, MAX_ATTEMPTS + 1)
            for item in (
                (None, [_tool_call(
                    "goal_plan", {"steps": [f"第 {n} 次尝试"]}, f"p{n}")]),
                (None, [_tool_call("goal_verify", {}, f"v{n}")]),
            )
        ]
        scripted.append(("三次都没过，如实汇报。", None))
        agent.llm.responses = scripted

        agent.start_goal("让 tests 全绿")
        _clarified(agent)

        await _drive(agent)

        assert agent.goal.state == STATE_FAILED
        assert agent.goal.attempt == MAX_ATTEMPTS
        assert agent.mode == "manual"
        assert len(agent.tools["shell"].calls) == MAX_ATTEMPTS, "每轮比对跑一次"
        # 报告留痕：三轮全记下来
        assert agent.goal.report_markdown().count("第 ") >= MAX_ATTEMPTS


# ── 9. 面板投影（web 目标卡的数据源）─────────────────────────────


class TestSnapshot:
    def test_snapshot_exposes_phase_loop_and_checks(self, tmp_path):
        """``snapshot()`` 是 web 目标卡的唯一数据源：口径分开、可序列化。"""
        agent = _make_agent(tmp_path)
        agent.start_goal("让 tests 全绿")
        _clarified(agent)
        _ = agent.goal.plan(["跑一遍 pytest"])
        agent.goal.enter_verify()
        agent.goal.finish_attempt(
            [VerifyRun("python -m pytest tests -q", False, "2 failed")]
        )

        snap = agent.goal.snapshot()
        # 下行事件直接带它 → 必须能过 JSON（不含 dataclass / 对象引用）
        assert json.loads(json.dumps(snap)) == snap
        # 阶段回到计划（比对失败 → 下一轮计划），尝试计到 2
        assert snap["phase"] == PHASE_PLAN and snap["phase_label"] == "计划制订"
        assert snap["attempt"] == 2 and snap["max_attempts"] == MAX_ATTEMPTS
        assert snap["state"] == "active" and snap["state_label"] == "进行中"
        # 契约与验证命令照登记原文给（不改写）
        assert snap["verify"] == ["python -m pytest tests -q"]
        assert snap["criteria"] == ["pytest 全绿", "无新增 skip"]
        # 实测结果只认退出码，摘录原样带出
        assert len(snap["runs"]) == 1
        assert snap["runs"][0]["ok"] is False
        assert snap["runs"][0]["excerpt"] == "2 failed"
        # 第 1 轮 failed；第 2 轮已经开了但还没比对（verdict 空 = 未比对，
        # 不是"通过"也不是"失败"——如实留白）
        assert [past["verdict"] for past in snap["attempts"]] == ["failed", ""]
        # 状态机自己不数工具轮（由 agent 在回合边界累加，见下一个用例）
        assert snap["loop_rounds"] == 0

    @pytest.mark.asyncio
    async def test_loop_rounds_accumulate_across_turns(self, tmp_path):
        """loop 计数 = 每个**已结束**回合的工具往返之和，不预支当前回合。"""
        agent = _make_agent(tmp_path, responses=[
            # 第 1 回合：只说话、不调工具 → 0 轮
            ("我先看看仓库结构。", None),
            # 第 2 回合：调一次 goal_clarify → 1 轮
            (None, [_tool_call("goal_clarify", {
                "clarified": "tests 全绿且不新增 skip",
                "criteria": ["pytest 全绿"],
                "verify": ["python -m pytest tests -q"],
            }, "c1")]),
            ("契约已确认。", None),
        ])
        agent.start_goal("让 tests 全绿")

        _ = [c async for c in agent.stream_run(agent.take_pending_turn())]
        assert agent.last_tool_rounds == 0
        assert agent.goal.loop_rounds == 0
        assert agent.goal.turns == 1

        _ = [c async for c in agent.stream_run(agent.take_pending_turn())]
        assert agent.last_tool_rounds == 1
        # 累计的是"已结束回合"的实测值——面板再叠当前回合的实时轮次
        assert agent.goal.loop_rounds == 1
        assert agent.goal.turns == 2


def asyncio_run(coro):
    """跑一个协程（测试内同步入口用；pytest-asyncio auto 只管 async 测试）。"""
    import asyncio

    return asyncio.run(coro)
