"""Goal 模式的三个阶段闸门工具 —— 澄清 / 计划 / 比对。

goal 模式是一条**有阶段**的收敛协议（见 ``openx/goal.py``），每个阶段只能由
一个具名工具推进。三个工具因此形状高度一致，差别只在"推进到哪个阶段"：

``goal_clarify``（①澄清的出口）
    模型先用 ``ask_user`` 把"最终要看到什么效果"问清楚，再把成果落成契约：
    ``clarified``（最终效果）+ ``criteria``（验收标准）+ ``verify``（验证命令）。
    工具把契约渲染给用户，**弹窗确认**——只有用户点头的契约才会被记录，
    并进入 ②计划。没有这一步，"达成"就只是模型的自我评价。
``goal_plan``（②计划的入口）
    把目标拆成可执行步骤：``session.plan(...)`` + **原地写入** ``agent.todos``
    （与 ``TodoWriteTool`` 共享同一 list 的不变量一致，见 agent.clear_history
    的注释），于是 Plan 面板显示的就是这份计划，不需要第二套进度通道。
``goal_verify``（③比对的唯一出口）
    逐条**真跑**登记过的验证命令——经 ``ToolExecutor.execute("shell", ...)``，
    与 ``_run_skill_injection`` 同一条既有先例：权限弹窗、PreToolUse 钩子、
    危险命令强制确认、账本记录全部照常。退出码 0 = 通过，其余算失败。
    全绿 → 达成并退出 goal 模式；否则带着失败清单回到 ②计划（``attempt``
    加一），三次都不过 → goal 失败。

设计要点
========
- 权限均为 ``ALLOW``：工具本身没有副作用（比对跑的命令各自经执行闸裁决）；
- 只在 goal 模式可见（``_compute_tool_schemas``）+ guard 站① 硬拒绝
  （非 goal 模式下按名字拦下）+ 工具内第三道纵深防御（``_session()``）；
- 阶段错配一律返回**非错误**输出并指回正确的闸门：模型读得懂，不必重试；
- 参数形状错误返回 ``error``（在弹窗/执行之前就拒，绝不请用户确认坏契约）。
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

import json
from typing import Any

from rich.markdown import Markdown

from ..goal import (
    MAX_ATTEMPTS,
    PHASE_CLARIFY,
    PHASE_PLAN,
    STATE_ABORTED,
    STATE_ACHIEVED,
    STATE_FAILED,
    VerifyRun,
    excerpt,
)
from ..permissions import Permission
from .base import Tool, ToolResult
from .console_dialog import ask_user_question

#: 三个闸门工具的名字——schema 过滤（agent）与硬拒绝（guard）共用这一处真源。
GOAL_TOOL_NAMES = ("goal_clarify", "goal_plan", "goal_verify")


class _GoalTool(Tool):
    """三个闸门工具的公共外壳：持有 agent/console，权限恒 ALLOW。"""

    def __init__(self, agent: Any, console: Any):
        self._agent = agent
        self._console = console

    @property
    def permission(self) -> Permission:
        # 三个工具都只是推进状态（唯一的"副作用"是 goal_verify 跑验证命令，
        # 而那些命令各自经执行闸裁决，权限在这一层再声明一次毫无意义）
        return Permission.allow()

    def _session(self):
        """取当前 goal session；没有/已收口 → ``None``（纵深防御第三道）。"""
        goal = getattr(self._agent, "goal", None)
        if goal is None or not goal.is_open:
            return None
        return goal

    @staticmethod
    def _not_in_goal() -> ToolResult:
        return ToolResult(
            output="No open goal session — goal mode is not running, so this "
                   "tool has nothing to advance. Continue in the current mode."
        )

    def _refresh(self) -> None:
        """阶段变了 → 系统提示跟着变（下一轮请求即生效）。"""
        refresh = getattr(self._agent, "refresh_goal_prompt", None)
        if callable(refresh):
            refresh()


class GoalClarifyTool(_GoalTool):
    """①澄清的出口：记录用户确认过的目标契约，进入计划阶段。"""

    name = "goal_clarify"
    description = (
        "Record the user-confirmed goal contract and leave the clarify phase. "
        "Call this in goal mode AFTER you have interviewed the user with "
        "ask_user: `clarified` = one paragraph describing the finished effect in "
        "the user's own terms, `criteria` = checkable statements of what must be "
        "true, `verify` = exact non-interactive shell commands that exit 0 when "
        "the goal is met (`goal_verify` re-runs them itself). The user confirms "
        "or amends the contract in a dialog — only a confirmed contract starts "
        "the plan phase. Do NOT write or edit files before this call."
    )
    parameters = {
        "type": "object",
        "properties": {
            "clarified": {
                "type": "string",
                "description": (
                    "One paragraph: the finished effect in the user's terms — "
                    "what they will be able to see or do when this goal is met."
                ),
            },
            "criteria": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Acceptance criteria: each a checkable statement of what "
                    "must be true (1-6 items, no vague adjectives)."
                ),
            },
            "verify": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Verification commands: exact non-interactive shell "
                    "commands that exit 0 when the goal is met (e.g. "
                    "'python -m pytest tests -q'). They are re-run on every "
                    "comparison, so keep them cheap and deterministic (1-6)."
                ),
            },
        },
        "required": ["clarified", "criteria", "verify"],
    }

    async def execute(
        self,
        clarified: Any = "",
        criteria: Any = None,
        verify: Any = None,
        **_extra: Any,
    ) -> ToolResult:
        session = self._session()
        if session is None:
            return self._not_in_goal()
        if session.phase != PHASE_CLARIFY:
            return ToolResult(
                output=f"The goal contract is already confirmed (phase: "
                       f"{session.label}). Do not call goal_clarify again — "
                       f"advance the current phase instead."
            )
        # 先校验再弹窗：绝不请用户确认一份坏契约（缺验收标准/缺验证命令）
        try:
            text, checks, commands = session.validate_clarify(
                clarified, criteria, verify
            )
        except ValueError as exc:
            return ToolResult(error=str(exc))

        self._console.raw.print(
            Markdown(session.contract_markdown(text, checks, commands))
        )
        answer = await ask_user_question(
            self._console,
            "这份目标契约对吗？确认后按验收标准推进；最多 3 轮比对，"
            "均未达标则 goal 失败。\n"
            "Is this goal contract right? Confirming starts the plan phase "
            "(max 3 comparison rounds).",
            [
                {"label": "Confirm", "description":
                    "契约无误，按此验收标准与验证命令推进。 / Proceed with "
                    "this contract."},
                {"label": "Needs changes", "description":
                    "还有要补充或修改的地方（我会继续提问后再提交）。 / "
                    "I want to amend it — keep asking."},
                {"label": "Abandon goal", "description":
                    "放弃这个目标，退出 goal 模式。 / Drop the goal."},
            ],
            multi_select=False,
        )
        first = answer[0] if isinstance(answer, (list, tuple)) and answer else answer
        choice = str(first or "").strip()

        if choice.startswith("Confirm"):
            session.clarify(text, checks, commands)
            session.mark_gate()
            self._refresh()
            return ToolResult(
                output=(
                    f"Contract confirmed. Phase: {session.label} "
                    f"(attempt {session.attempt}/{MAX_ATTEMPTS}). Call "
                    "`goal_plan` now with 2-12 ordered, individually checkable "
                    "steps — do not start editing files before the plan exists."
                )
            )
        if choice.startswith("Needs changes"):
            return ToolResult(
                output="User wants to amend the contract. Ask the remaining "
                       "questions with `ask_user`, incorporate the answers, then "
                       "call goal_clarify again with the revised contract."
            )
        if choice.startswith("Abandon"):
            self._agent.end_goal(STATE_ABORTED, "user abandoned the goal at "
                                                "clarification")
            return ToolResult(
                output="User abandoned the goal. Goal mode has been exited; no "
                       "further work on this objective is required."
            )
        # "Other" 自由文本 → 当作补充说明：留在澄清阶段，绝不悄悄改契约
        return ToolResult(
            output=f"The user did not confirm and said: {choice!r}. Treat that "
                   f"as extra input: ask again if needed, then call "
                   f"goal_clarify with the revised contract."
        )


class GoalPlanTool(_GoalTool):
    """②计划的入口：登记步骤、写进 Plan 面板，进入执行阶段。"""

    name = "goal_plan"
    description = (
        "Register the plan for the current goal attempt and enter the execute "
        "phase. Call it once per attempt with 2-12 ordered, individually "
        "checkable steps breaking the objective down. The steps are written "
        "into the task list the user is watching (the Plan panel), so keep "
        "`todo_write` in sync as you complete them."
    )
    parameters = {
        "type": "object",
        "properties": {
            "steps": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Ordered steps (2-12), each independently checkable and "
                    "phrased in the imperative."
                ),
            },
        },
        "required": ["steps"],
    }

    async def execute(self, steps: Any = None, **_extra: Any) -> ToolResult:
        session = self._session()
        if session is None:
            return self._not_in_goal()
        if session.phase != PHASE_PLAN:
            return ToolResult(
                output=f"goal_plan only applies in the plan phase (current: "
                       f"{session.label}). "
                       + (
                           "Confirm the contract with goal_clarify first."
                           if session.phase == PHASE_CLARIFY
                           else "Continue executing, then call goal_verify."
                       )
            )
        try:
            items = session.validate_plan(steps)
        except ValueError as exc:
            return ToolResult(error=str(exc))

        session.plan(items)
        # 原地写 todos（绝不重绑定）：TodoWriteTool / deck 面板共享同一 list
        self._agent.todos[:] = [
            {"content": step, "activeForm": step, "status": "pending"}
            for step in items
        ]
        session.mark_gate()
        self._refresh()
        self._console.raw.print(
            Markdown(
                f"### 计划 / Plan — 尝试 {session.attempt}/{MAX_ATTEMPTS}\n\n"
                + "\n".join(f"{index}. {step}" for index, step in enumerate(items, 1))
            )
        )
        return ToolResult(
            output=(
                f"Plan registered with {len(items)} steps (attempt "
                f"{session.attempt}/{MAX_ATTEMPTS}). Execute them now, keeping "
                "`todo_write` up to date. When every step is done, call "
                "`goal_verify` — that is the only way this attempt can end; "
                "a plain-text success claim changes nothing."
            )
        )


class GoalVerifyTool(_GoalTool):
    """③比对的出口：真跑验证命令，按退出码判定成败。"""

    name = "goal_verify"
    description = (
        "Compare the finished work against the user-confirmed goal and end the "
        "attempt. It RE-RUNS every registered verification command through the "
        "normal permission flow and reads the exit codes — this tool, not your "
        "own assessment, decides whether the goal is met. All green → goal "
        "achieved and goal mode exits. Otherwise you get the failing list back "
        "and the goal returns to the plan phase (max 3 attempts, then the goal "
        "fails). Call it only when you believe the steps are complete."
    )
    parameters = {
        "type": "object",
        "properties": {
            "notes": {
                "type": "string",
                "description": (
                    "Optional one-line summary of what this attempt changed; "
                    "shown in the comparison table and the final report."
                ),
            },
        },
        "required": [],
    }

    async def execute(self, notes: str = "", **_extra: Any) -> ToolResult:
        session = self._session()
        if session is None:
            return self._not_in_goal()
        if session.phase == PHASE_CLARIFY:
            return ToolResult(
                output="Nothing to verify yet — confirm the goal contract with "
                       "`goal_clarify` first (it registers the verification "
                       "commands)."
            )
        if session.phase == PHASE_PLAN:
            return ToolResult(
                output="Nothing executed yet for this attempt — call `goal_plan` "
                       "with the step breakdown, do the work, then verify."
            )
        if not session.verify:
            return ToolResult(
                output="No verification commands are registered, so nothing can "
                       "be compared. Re-record the contract with goal_clarify."
            )

        shell = self._agent.tools.get("shell")
        if shell is None:  # pragma: no cover - 结构性工具恒在
            return ToolResult(
                error="the shell tool is unavailable, so verification cannot run"
            )

        session.enter_verify()
        self._refresh()
        runs: list[VerifyRun] = []
        for index, command in enumerate(session.verify):
            ok, body = await self._run_command(shell, command, index)
            runs.append(
                VerifyRun(command=command, ok=ok, excerpt=excerpt(body))
            )

        self._console.raw.print(Markdown(session.comparison_markdown(runs)))
        outcome = session.finish_attempt(runs, notes=str(notes or "").strip())

        if outcome == STATE_ACHIEVED:
            self._agent.end_goal(STATE_ACHIEVED, str(notes or "").strip())
            return ToolResult(
                output="All verification commands passed — the goal is ACHIEVED "
                       "and goal mode has been exited. Report the result to the "
                       "user and stop."
            )
        if outcome == STATE_FAILED:
            self._agent.end_goal(STATE_FAILED, str(notes or "").strip())
            return ToolResult(
                output=f"Verification still failing after {MAX_ATTEMPTS} "
                       f"attempts — the goal has FAILED and goal mode has been "
                       f"exited. Summarise what is still broken for the user; do "
                       f"not keep working on this objective."
            )

        failed = [run for run in runs if not run.ok]
        listing = "\n".join(
            f"- {run.command} → {run.excerpt or 'exit code != 0'}"
            for run in failed
        )
        return ToolResult(
            output=(
                f"Verification FAILED ({len(failed)}/{len(runs)} commands). "
                f"Attempt {session.attempt - 1}/{MAX_ATTEMPTS} is closed; "
                f"back to the {session.label} phase "
                f"(attempt {session.attempt}/{MAX_ATTEMPTS}).\n"
                f"Failing checks:\n{listing}\n"
                "Call `goal_plan` with a plan that specifically fixes these — "
                "never weaken the acceptance criteria or the verification "
                "commands to make them pass."
            )
        )

    async def _run_command(
        self, shell: Any, command: str, index: int
    ) -> tuple[bool, str]:
        """跑一条验证命令（经执行闸）；返回 ``(ok, 输出正文)``。

        拒绝、超时、工具异常一律算**未通过**：验证没跑成 ≠ 验证通过。
        """
        try:
            result, _approved = await self._agent.tool_executor.execute(
                "shell",
                shell,
                json.dumps({"command": command}),
                f"goal-verify:{index}",
            )
        except Exception as exc:  # noqa: BLE001 - 验证失败绝不炸回合
            return False, f"verification could not run: {type(exc).__name__}: {exc}"
        body = result.output if result.success else (result.error or result.output)
        return bool(result.success), body


if __name__ == "__main__":
    # 独立调试：绝不真跑命令、绝不真弹窗 —— 用 duck-typed agent/console 验证
    # 三个阶段闸门的放行与拒绝路径
    import asyncio

    from ..goal import GoalSession

    class _Raw:
        def __init__(self):
            self.lines: list[str] = []

        def print(self, *args, **kwargs):
            self.lines.append(args[0] if args else "")

    class _Console:
        def __init__(self, answer="Confirm"):
            self.raw = _Raw()
            self._answer = answer

        def ask_user_question(self, question, options, multi_select=False):
            return [self._answer]

    class _Shell:
        name = "shell"

        def __init__(self, ok: bool):
            self._ok = ok
            self.calls: list[str] = []

        async def execute(self, command: str, **_kw):
            self.calls.append(command)
            return ToolResult(
                output="412 passed" if self._ok else "2 failed",
                error="" if self._ok else "Exit code: 1",
            )

    class _Executor:
        def __init__(self, shell):
            self._shell = shell

        async def execute(self, name, tool, raw_args, tc_id=""):
            args = json.loads(raw_args)
            return await tool.execute(**args), True

    class _Agent:
        def __init__(self, ok=True, answer="Confirm"):
            self.goal = GoalSession(objective="让 tests 全绿")
            self.todos: list[dict] = []
            self.console = _Console(answer)
            self.tools = {"shell": _Shell(ok)}
            self.tool_executor = _Executor(self.tools["shell"])
            self.refreshed = 0
            self.ended: list[str] = []

        @property
        def goal_active(self):
            return self.goal is not None and self.goal.is_open

        def refresh_goal_prompt(self):
            self.refreshed += 1

        def end_goal(self, state, summary=""):
            self.goal.finish(state, summary)
            self.ended.append(state)

    async def _self_check():
        # ①澄清：确认 → 记录契约、阶段变 plan、gate 记账、提示已刷新
        agent = _Agent()
        clarify = GoalClarifyTool(agent, agent.console)
        assert clarify.permission.level.value == "allow"
        r = await clarify.execute(
            clarified="tests 全绿，无新增 skip",
            criteria=["pytest 全绿"],
            verify=["python -m pytest tests -q"],
        )
        assert r.success and agent.goal.phase == PHASE_PLAN, r.output
        assert agent.goal.attempt == 1 and agent.goal.gates == 1
        assert agent.refreshed == 1
        assert agent.console.raw.lines  # 契约确实渲染给用户看过

        # 坏契约（缺验证命令）在弹窗之前就被拒 → 用户没被打扰
        agent2 = _Agent()
        bad = await GoalClarifyTool(agent2, agent2.console).execute(
            clarified="x", criteria=["c"], verify=[]
        )
        assert not bad.success and "verification command" in bad.error, bad.error

        # 用户要改 → 仍在澄清阶段，不记录
        agent3 = _Agent(answer="Needs changes")
        r3 = await GoalClarifyTool(agent3, agent3.console).execute(
            clarified="x", criteria=["c"], verify=["true"]
        )
        assert agent3.goal.phase == PHASE_CLARIFY and "ask_user" in r3.output

        # 用户放弃 → aborted，工具明确告知模型收工
        agent4 = _Agent(answer="Abandon goal")
        r4 = await GoalClarifyTool(agent4, agent4.console).execute(
            clarified="x", criteria=["c"], verify=["true"]
        )
        assert agent4.goal.state == STATE_ABORTED and "abandoned" in r4.output

        # ②计划：写入 todos（同一 list 对象），阶段变 execute
        plan = GoalPlanTool(agent, agent.console)
        todos_id = id(agent.todos)
        rp = await plan.execute(steps=["修 test_a", "修 test_b"])
        assert rp.success and agent.goal.phase == "execute" and len(agent.todos) == 2
        assert id(agent.todos) == todos_id, "todos 必须原地写，绝不重绑定"

        # 阶段错配：执行阶段再调 goal_plan → 非错误、指回 verify
        mismatch = await plan.execute(steps=["多余"])
        assert mismatch.success and "goal_verify" in mismatch.output

        # ③比对：失败 → 回到计划、attempt 2、失败清单回给模型
        agent5 = _Agent(ok=False)
        agent5.goal.clarify("x", ["c"], ["python -m pytest tests -q"])
        await GoalPlanTool(agent5, agent5.console).execute(steps=["改为通过"])
        verify5 = GoalVerifyTool(agent5, agent5.console)
        rv = await verify5.execute(notes="第一次尝试")
        assert rv.success and agent5.goal.phase == PHASE_PLAN, rv.output
        assert agent5.goal.attempt == 2 and "Failing checks" in rv.output

        # ③比对：全绿 → achieved + 退出 goal（end_goal 被调用一次）
        agent6 = _Agent(ok=True)
        agent6.goal.clarify("x", ["c"], ["python -m pytest tests -q"])
        await GoalPlanTool(agent6, agent6.console).execute(steps=["实现"])
        rv6 = await GoalVerifyTool(agent6, agent6.console).execute()
        assert rv6.success and agent6.goal.state == STATE_ACHIEVED
        assert agent6.ended == [STATE_ACHIEVED]

        # 三次都不过 → failed
        agent7 = _Agent(ok=False)
        agent7.goal.clarify("x", ["c"], ["false"])
        for _round in range(MAX_ATTEMPTS):
            if agent7.goal.phase == PHASE_PLAN:
                await GoalPlanTool(agent7, agent7.console).execute(steps=["再来"])
            await GoalVerifyTool(agent7, agent7.console).execute()
        assert agent7.goal.state == STATE_FAILED and agent7.ended[-1] == STATE_FAILED

        # 没有 goal session → 三个工具都安静地什么都不做
        class _Bare:
            goal = None

        for tool in (GoalClarifyTool(_Bare(), _Console()),
                     GoalPlanTool(_Bare(), _Console()),
                     GoalVerifyTool(_Bare(), _Console())):
            out = await tool.execute() if tool.name == "goal_verify" else (
                await tool.execute(**({"clarified": "x", "criteria": ["c"],
                                        "verify": ["true"]}
                                       if tool.name == "goal_clarify"
                                       else {"steps": ["s"]}))
            )
            assert out.success and "No open goal" in out.output, out.output

    asyncio.run(_self_check())
    print("openx/tools/goal_tools.py OK ✓")
