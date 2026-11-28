"""Goal 模式 —— 三段式收敛状态机（澄清 → 计划/执行 → 比对，最多三次）。

为什么是"收敛流程"而不是"更松的 auto"
======================================
goal 模式的承诺是**一定把目标达成**，而这个承诺只有在"达成"可判定时才成立。
于是它被定义成一条有明确阶段、有失败判定、有硬上限的协议：

1. **目标澄清**（clarify）——先让用户把"最终要看到什么效果"说清楚，落成
   *用户确认过*的契约：最终效果 + 验收标准 + 验证命令。没有这一步，后面的
   "达成"就只是模型的自我评价；
2. **计划制订 / 执行**（plan → execute）——把目标拆成可执行步骤（写入
   ``agent.todos``，面板可见），然后执行；执行内部允许有限次 loop（改 →
   跑 → 修），上限由内核资源闸的 ``max_tool_rounds`` 兜着；
3. **效果比对**（verify）——``goal_verify`` **自己**经执行闸跑登记过的验证
   命令，按退出码判定，而不是采信模型自述。未达标 → 带着失败清单回到 ②，
   ``attempt`` 加一；**三次均未达标即 goal 失败**。

不变量
======
- ``mode == "goal"`` ⇔ 本 session ``is_open``（active）。离开 goal 模式必然
  收口（见 ``OpenXAgent.set_mode``）——否则会出现"目标还活着但没有任何模式在
  推进它"的僵尸状态；
- ``attempt`` 只在**比对未通过**时递增（``finish_attempt``），模型无法用
  "再试一次"的措辞绕过次数上限；
- 阶段闸门（``goal_clarify`` / ``goal_plan`` / ``goal_verify``）每成功一次
  记一笔 ``gates``；``OpenXAgent.goal_after_turn`` 拿它与上次检查点对比，
  判断"这个回合到底推进了没有"——没推进就提醒下一轮，连续 ``NUDGE_LIMIT``
  次没推进直接判失败（防打转）。

本模块是**纯状态机**：不碰 I/O、不打印、不 import agent / console。阶段提示
文本与报告文本也在这里，因为它们与阶段语义同源——散到 UI 层就会出现"提示说
在比对、状态机其实在计划"的错位。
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

import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from .ui._style import MARK_FAIL, MARK_OK, MARK_PENDING, MARK_WARN

# ── 阶段（state machine 的四个相位）───────────────────────────────
PHASE_CLARIFY = "clarify"
PHASE_PLAN = "plan"
PHASE_EXECUTE = "execute"
PHASE_VERIFY = "verify"

#: 阶段的中文标签（用户可见处一律用它——"clarify" 不是给用户读的）
PHASE_LABELS = {
    PHASE_CLARIFY: "目标澄清",
    PHASE_PLAN: "计划制订",
    PHASE_EXECUTE: "执行",
    PHASE_VERIFY: "效果比对",
}

# ── 终态 ──────────────────────────────────────────────────────────
STATE_ACTIVE = "active"
STATE_ACHIEVED = "achieved"
STATE_FAILED = "failed"
STATE_ABORTED = "aborted"

STATE_LABELS = {
    STATE_ACTIVE: "进行中",
    STATE_ACHIEVED: "已达成",
    STATE_FAILED: "未达成",
    STATE_ABORTED: "已中止",
}

#: 计划 → 执行的往复上限：三次比对都不过 = goal 失败。
MAX_ATTEMPTS = 3
#: 单个计划的步骤上限（再多也不是"可执行步骤拆解"，是许愿清单）。
MAX_STEPS = 12
#: 验收标准 / 验证命令的条数上限：每条验证命令都要真跑一次，不设上限会让
#: 一次比对变成一次全量 CI。
MAX_ITEMS = 6
#: 同一阶段连续几个回合没推进就判失败（提醒过一次还不推进 = 卡住了）。
NUDGE_LIMIT = 2
#: 整条 goal 的回合数兜底（澄清 + 3×(计划+执行+比对) + 若干提醒）。
MAX_TURNS = 24


def clean_items(values: Any, limit: int = MAX_ITEMS) -> list[str]:
    """规范化一组自由文本：去空白、丢空项、保序去重、截到 ``limit``。

    模型给的字符串数组常见脏点：首尾空白、空串占位、重复项。三项都清掉，
    其余原样保留——**不改写内容**：验证命令要按登记原文执行。
    """
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple)):
        return []
    out: list[str] = []
    for value in values:
        text = " ".join(str(value or "").split())
        if text and text not in out:
            out.append(text)
    return out[:limit]


def excerpt(text: str, *, lines: int = 3, width: int = 160) -> str:
    """取输出摘录：尾部 ``lines`` 行（失败信息通常在最后），单行截到 ``width``。

    比对表是给人看的一屏内容，整篇 pytest 输出塞进去等于没给。
    """
    rows = [line.rstrip() for line in str(text or "").splitlines() if line.strip()]
    if not rows:
        return ""
    tail = rows[-lines:]
    clipped = [row if len(row) <= width else row[: width - 1] + "…" for row in tail]
    return " / ".join(clipped)


@dataclass
class VerifyRun:
    """一条验证命令的一次实测结果（退出码语义：``ok`` 为真即通过）。"""

    command: str
    ok: bool
    excerpt: str = ""


@dataclass
class Attempt:
    """一轮"计划 → 执行 → 比对"的记录（失败后原样保留，供报告复盘）。"""

    index: int
    steps: list[str] = field(default_factory=list)
    runs: list[VerifyRun] = field(default_factory=list)
    verdict: str = ""  # "" 未比对 / "passed" / "failed"

    def failed_runs(self) -> list[VerifyRun]:
        return [run for run in self.runs if not run.ok]


@dataclass
class GoalSession:
    """一条 goal 的全部状态（唯一状态源，agent 只持有引用）。"""

    objective: str
    clarified: str = ""
    criteria: list[str] = field(default_factory=list)
    verify: list[str] = field(default_factory=list)
    phase: str = PHASE_CLARIFY
    attempt: int = 0
    turns: int = 0
    #: 已结束回合累计的**工具往返**数（agent loop 迭代次数）。
    #: 与 ``turns`` 不同口径：一个回合（goal turn）内可以跑很多轮工具；
    #: 与 ``attempt`` 也不同——attempt 是"计划→执行→比对"的圈数。
    #: 由 ``OpenXAgent.goal_after_turn`` 在回合收口时按实测值累加。
    loop_rounds: int = 0
    gates: int = 0
    gates_checked: int = 0
    nudges: dict[str, int] = field(default_factory=dict)
    attempts: list[Attempt] = field(default_factory=list)
    state: str = STATE_ACTIVE
    summary: str = ""
    created_at: float = field(default_factory=time.time)
    finished_at: float = 0.0

    # ── 基本视图 ─────────────────────────────────────────────────

    @property
    def is_open(self) -> bool:
        """还在推进中（未达成 / 未失败 / 未中止）。"""
        return self.state == STATE_ACTIVE

    @property
    def label(self) -> str:
        """当前阶段的中文标签。"""
        return PHASE_LABELS.get(self.phase, self.phase)

    @property
    def progress(self) -> str:
        """``目标澄清 · 尝试 1/3``——一行说清"现在在哪一步"。"""
        return f"{self.label} · 尝试 {max(self.attempt, 1)}/{MAX_ATTEMPTS}"

    def current_attempt(self) -> Attempt | None:
        return self.attempts[-1] if self.attempts else None

    def last_failures(self) -> list[VerifyRun]:
        for attempt in reversed(self.attempts):
            failed = attempt.failed_runs()
            if failed:
                return failed
        return []

    def latest_runs(self) -> list[VerifyRun]:
        """最近一次**真跑过**的比对结果（跨尝试往回找）。

        ``current_attempt().runs`` 不能直接当"这些命令现在什么结果"用：比对
        一失败，状态机立刻开一轮新的空尝试，当前尝试的 ``runs`` 于是为空。
        而界面要回答的是"上一次跑下来是什么样"——空着就退化成满屏"未比对"，
        恰好发生在用户最需要看到失败证据的时候。故往回找最近一次有实测记录
        的尝试；一次都没跑过时才返回空表（那时"未比对"是实话）。
        """
        for attempt in reversed(self.attempts):
            if attempt.runs:
                return list(attempt.runs)
        return []

    # ── ① 目标澄清 ───────────────────────────────────────────────

    def validate_clarify(
        self, clarified: Any, criteria: Any, verify: Any
    ) -> tuple[str, list[str], list[str]]:
        """校验并规范化契约（**弹窗之前**做，绝不请用户确认一份坏契约）。"""
        text = " ".join(str(clarified or "").split())
        if not text:
            raise ValueError(
                "goal_clarify needs a non-empty `clarified` paragraph describing "
                "the finished effect in the user's own terms"
            )
        checks = clean_items(criteria)
        if not checks:
            raise ValueError(
                "goal_clarify needs at least one acceptance criterion — each a "
                "checkable statement of what must be true when the goal is met"
            )
        commands = clean_items(verify)
        if not commands:
            raise ValueError(
                "goal_clarify needs at least one verification command — a "
                "non-interactive shell command that exits 0 when the goal is met "
                "(e.g. 'python -m pytest tests -q')"
            )
        return text, checks, commands

    def clarify(
        self, clarified: Any, criteria: Any, verify: Any
    ) -> GoalSession:
        """记录用户确认过的契约，进入 ② 计划（同时开启第 1 次尝试）。"""
        if not self.is_open:
            raise ValueError(f"goal is already {self.state}; nothing to clarify")
        if self.phase != PHASE_CLARIFY:
            raise ValueError(
                f"clarification is already recorded (phase: {self.phase})"
            )
        text, checks, commands = self.validate_clarify(clarified, criteria, verify)
        self.clarified = text
        self.criteria = checks
        self.verify = commands
        self.attempt = 1
        self.attempts = [Attempt(index=1)]
        self.phase = PHASE_PLAN
        return self

    # ── ② 计划 / 执行 ────────────────────────────────────────────

    def validate_plan(self, steps: Any) -> list[str]:
        items = clean_items(steps, limit=MAX_STEPS)
        if not items:
            raise ValueError(
                "goal_plan needs at least one step — break the objective into "
                "ordered, individually checkable steps"
            )
        return items

    def plan(self, steps: Any) -> GoalSession:
        """登记本轮计划，进入执行阶段。"""
        if not self.is_open:
            raise ValueError(f"goal is already {self.state}; nothing to plan")
        if self.phase != PHASE_PLAN:
            raise ValueError(
                f"goal_plan only applies in the plan phase (current: {self.phase})"
            )
        items = self.validate_plan(steps)
        attempt = self.current_attempt()
        if attempt is None:  # pragma: no cover - clarify() 恒建 attempt 1
            attempt = Attempt(index=self.attempt)
            self.attempts.append(attempt)
        attempt.steps = items
        self.phase = PHASE_EXECUTE
        return self

    # ── ③ 效果比对 ───────────────────────────────────────────────

    def enter_verify(self) -> None:
        """比对开始（跑命令前先翻阶段：提示与面板立刻说"在比对"）。"""
        if self.is_open and self.phase == PHASE_EXECUTE:
            self.phase = PHASE_VERIFY

    def finish_attempt(
        self, runs: Sequence[VerifyRun], notes: str = ""
    ) -> str:
        """收口一次比对，返回新的 ``phase`` 或终态 ``state``。

        判定**只看验证命令的实测结果**：全部 ``ok`` 才算达成；缺一条实测
        （命令没跑）同样算未达成——"没验"不等于"验过了"。
        """
        if not self.is_open:
            raise ValueError(f"goal is already {self.state}")
        if self.phase not in (PHASE_EXECUTE, PHASE_VERIFY):
            raise ValueError(
                f"goal_verify only applies in the execute/verify phase "
                f"(current: {self.phase})"
            )
        attempt = self.current_attempt() or Attempt(index=self.attempt)
        attempt.runs = list(runs)
        passed = bool(runs) and all(run.ok for run in runs) and all(
            any(run.command == command for run in runs) for command in self.verify
        )
        attempt.verdict = "passed" if passed else "failed"
        if passed:
            self.finish(STATE_ACHIEVED, notes)
            return self.state
        if self.attempt >= MAX_ATTEMPTS:
            self.finish(
                STATE_FAILED,
                notes or f"verification still failing after {MAX_ATTEMPTS} attempts",
            )
            return self.state
        self.attempt += 1
        self.attempts.append(Attempt(index=self.attempt))
        self.phase = PHASE_PLAN
        return self.phase

    # ── 终态与阶段推进记账 ───────────────────────────────────────

    def finish(self, state: str, summary: str = "") -> GoalSession:
        """收口：记终态与时间戳（幂等——重复收口只更新 summary）。"""
        if self.state == STATE_ACTIVE:
            self.finished_at = time.time()
        self.state = state
        if summary:
            self.summary = " ".join(str(summary).split())

    def mark_gate(self) -> None:
        """阶段闸门成功一次（供 agent 判断"这个回合推进了没有"）。"""
        self.gates += 1

    def nudge(self) -> bool:
        """登记一次"没推进"的提醒；返回是否还在允许次数内。"""
        used = self.nudges.get(self.phase, 0)
        if used >= NUDGE_LIMIT:
            return False
        self.nudges[self.phase] = used + 1
        return True

    # ── 提示文本（给模型）───────────────────────────────────────

    def prompt_for_current_phase(self) -> str:
        """当前阶段该干什么——既是 `/goal` 的起跑指令，也是阶段推进后的下一拍。"""
        if self.phase == PHASE_CLARIFY:
            return self.clarify_prompt()
        if self.phase == PHASE_PLAN:
            return self.plan_prompt()
        return self.execute_prompt()

    def clarify_prompt(self) -> str:
        return (
            "【GOAL 1/3 — clarify 目标澄清】\n"
            f"Objective as given by the user: {self.objective}\n\n"
            "Goal mode only finishes when the result has been COMPARED against "
            "what the user actually wants, so pin that down first — do NOT write "
            "or modify any file in this phase.\n"
            "1. Ask the user with `ask_user` (2-4 options each; the dialog always "
            "has an 'Other' free-text choice): what does 'done' look like, what "
            "must stay unchanged, and which command proves it. Ask only what you "
            "cannot infer by reading the repository.\n"
            "2. Then call `goal_clarify` with `clarified` (one paragraph: the "
            "finished effect in the user's terms), `criteria` (each a checkable "
            "statement), and `verify` (exact non-interactive shell commands that "
            "exit 0 when the goal is met — `goal_verify` re-runs them itself).\n"
            "3. The user confirms or amends that contract in a dialog; only then "
            "does the plan phase start."
        )

    def plan_prompt(self) -> str:
        head = (
            f"【GOAL 2/3 — plan 计划制订 · 尝试 {self.attempt}/{MAX_ATTEMPTS}】\n"
            f"Objective: {self.objective}\n"
            f"User-confirmed contract: {self.clarified}\n"
            f"Acceptance criteria: {'; '.join(self.criteria)}\n"
            f"Verification commands: {'; '.join(self.verify)}\n"
        )
        failures = self.last_failures()
        if failures:
            head += (
                "\nThe previous attempt FAILED these checks — plan specifically "
                "around them, do not weaken the criteria:\n"
                + "\n".join(
                    f"- {run.command} → {run.excerpt or 'no output'}"
                    for run in failures
                )
                + "\n"
            )
        return head + (
            "\nCall `goal_plan` with 2-12 ordered, individually checkable steps; "
            "they land in the Plan panel the user is watching. Then work through "
            "them step by step (keep `todo_write` updated), and finish the phase "
            "by calling `goal_verify` — never by declaring success in text."
        )

    def execute_prompt(self) -> str:
        return (
            "【GOAL 2/3 — execute 执行】\n"
            f"Plan for attempt {self.attempt}/{MAX_ATTEMPTS}:\n"
            + "\n".join(
                f"- {step}"
                for step in (self.current_attempt().steps if self.current_attempt() else [])
            )
            + "\n\nExecute the remaining steps now, then call `goal_verify`. "
            "Success is decided by `goal_verify` running the registered "
            "verification commands and reading their exit codes — a plain-text "
            "summary does not end goal mode."
        )

    def nudge_prompt(self) -> str:
        return (
            "【GOAL — phase gate not reached】\n"
            f"The previous turn ended without advancing the {self.label} phase "
            f"({self.nudges.get(self.phase, 0)}/{NUDGE_LIMIT} reminders used). "
            "Continue from here:\n\n" + self.prompt_for_current_phase()
        )

    def phase_section(self) -> str:
        """系统提示里的 goal 段（当前阶段 + 契约 + 上轮失败项）。

        内容只随**阶段 / 契约 / 失败记录**变化——同阶段同尝试期间逐字稳定，
        不打断 provider 侧的前缀缓存。
        """
        lines = [
            "",
            "## Goal mode is active (目标模式已激活)",
            "",
            (
                f"- Phase: **{self.label}** (`{self.phase}`) — attempt "
                f"{max(self.attempt, 1)}/{MAX_ATTEMPTS} (three failed comparisons "
                f"end the goal)."
            ),
            f"- Objective (user's words): {self.objective}",
        ]
        if self.clarified:
            lines.append(f"- User-confirmed contract: {self.clarified}")
        if self.criteria:
            lines.append(
                "- Acceptance criteria: "
                + "; ".join(self.criteria)
            )
        if self.verify:
            lines.append(
                "- Verification commands (re-run by `goal_verify`, exit 0 = pass): "
                + "; ".join(self.verify)
            )
        failures = self.last_failures()
        if failures:
            lines.append(
                "- Last comparison failed: "
                + "; ".join(f"{run.command}" for run in failures)
            )
        lines.append(
            "- Only `goal_verify` can end this mode successfully; it runs the "
            "registered commands and reads their exit codes. Text-only claims of "
            "completion are ignored."
        )
        return "\n".join(lines) + "\n"

    # ── 报告文本（给人看）───────────────────────────────────────

    def contract_markdown(
        self,
        clarified: str | None = None,
        criteria: Sequence[str] | None = None,
        verify: Sequence[str] | None = None,
    ) -> str:
        """契约视图（`goal_clarify` 弹窗前的展示内容）。

        三个参数是**待确认**的候选值（缺省取已记录值）：弹窗必须能展示一份
        "还没落库的契约"，否则展示的与用户即将确认的不是同一份东西。
        """
        clarified = self.clarified if clarified is None else clarified
        criteria = self.criteria if criteria is None else list(criteria)
        verify = self.verify if verify is None else list(verify)
        lines = [
            "### 目标契约 / Goal contract",
            "",
            f"- **目标 / Objective**：{self.objective}",
            f"- **最终效果 / Expected result**：{clarified}",
            "",
            "**验收标准 / Acceptance criteria**",
            "",
        ]
        lines += [f"{index}. {item}" for index, item in enumerate(criteria, 1)]
        lines += ["", "**验证命令 / Verification commands**", ""]
        lines += [f"- `{command}`" for command in verify]
        lines += [
            "",
            (
                f"{MARK_WARN} 验证命令会被 `goal_verify` 各真跑一次（退出码 0 = 通过），"
                f"最多比对 {MAX_ATTEMPTS} 轮。"
            ),
        ]
        return "\n".join(lines)

    def comparison_markdown(self, runs: Sequence[VerifyRun]) -> str:
        """比对表：一条命令一行，标记 + 命令 + 输出摘录。"""
        lines = [
            (
                f"### {PHASE_LABELS[PHASE_VERIFY]} / Effect comparison"
                f" — 尝试 {self.attempt}/{MAX_ATTEMPTS}"
            ),
            "",
        ]
        for run in runs:
            mark = MARK_OK if run.ok else MARK_FAIL
            lines.append(f"- {mark} `{run.command}`")
            if run.excerpt:
                lines.append(f"  · {run.excerpt}")
        lines.append("")
        if self.criteria:
            lines.append("**验收标准 / Acceptance criteria**")
            lines.append("")
            lines += [f"{index}. {item}" for index, item in enumerate(self.criteria, 1)]
        return "\n".join(lines)

    def report_markdown(self) -> str:
        """终局报告：达成 / 未达成 / 中止，附每轮尝试的结论。"""
        head = {
            STATE_ACHIEVED: f"{MARK_OK} 目标已达成 / Goal achieved",
            STATE_FAILED: f"{MARK_FAIL} 目标未达成 / Goal failed",
            STATE_ABORTED: f"{MARK_WARN} 目标已中止 / Goal aborted",
        }.get(self.state, self.state)
        lines = [f"### {head}", "", f"- 目标：{self.objective}"]
        if self.clarified:
            lines.append(f"- 契约：{self.clarified}")
        lines.append(f"- 尝试次数：{self.attempt}/{MAX_ATTEMPTS}")
        if self.summary:
            lines.append(f"- 结论：{self.summary}")
        for attempt in self.attempts:
            verdict = {
                "passed": f"{MARK_OK} 通过",
                "failed": f"{MARK_FAIL} 未通过",
            }.get(attempt.verdict, f"{MARK_PENDING} 未比对")
            lines.append(f"- 第 {attempt.index} 轮：{verdict}")
            for run in attempt.runs:
                mark = MARK_OK if run.ok else MARK_FAIL
                lines.append(f"  · {mark} `{run.command}`")
                if not run.ok and run.excerpt:
                    lines.append(f"    {run.excerpt}")
        return "\n".join(lines)

    def status_lines(self) -> list[str]:
        """`/goal` 状态面板（一行一条，供 console 直接打印）。"""
        lines = [
            f"目标 / Objective: {self.objective}",
            (
                f"阶段 / Phase: {self.progress}   状态 / State: "
                f"{STATE_LABELS.get(self.state, self.state)}"
            ),
        ]
        if self.clarified:
            lines.append(f"契约 / Contract: {self.clarified}")
        for index, item in enumerate(self.criteria, 1):
            lines.append(f"  验收标准 {index}: {item}")
        latest = {run.command: run for run in self.latest_runs()}
        for command in self.verify:
            run = latest.get(command)
            mark = MARK_PENDING if run is None else (MARK_OK if run.ok else MARK_FAIL)
            lines.append(f"  {mark} `{command}`")
        if self.summary:
            lines.append(f"结论 / Summary: {self.summary}")
        return lines

    # ── 状态投影（界面用）───────────────────────────────────────

    def snapshot(self) -> dict[str, Any]:
        """界面可消费的**纯数据**快照（JSON 可序列化，不带 dataclass 实例）。

        与 :meth:`status_lines` 的分工：那个是终端里给人读的文本行，这个是
        web 面板的结构化状态（serve 的 ``goal`` 下行事件）。两者共用同一份
        状态机字段，不各自维护"现在到哪一步"——否则面板与状态机迟早各说
        一句。

        三个**不同口径**的计数在这里并排给出，绝不混算：

        - ``attempt``：第几次"计划 → 执行 → 比对"（上限 ``MAX_ATTEMPTS``）；
        - ``turns``：这条目标已经消耗的回合数（上限 ``MAX_TURNS``）；
        - ``loop_rounds``：已结束回合里累计的工具往返次数（agent loop 迭代）。
          当前回合的实时轮次由 serve 侧补（它才看得见本轮的 ``round``）。
        """
        attempt = self.current_attempt()
        return {
            "objective": self.objective,
            "state": self.state,
            "state_label": STATE_LABELS.get(self.state, self.state),
            "phase": self.phase,
            "phase_label": self.label,
            "attempt": max(self.attempt, 1),
            "max_attempts": MAX_ATTEMPTS,
            "turns": self.turns,
            "max_turns": MAX_TURNS,
            "loop_rounds": self.loop_rounds,
            "gates": self.gates,
            "clarified": self.clarified,
            "criteria": list(self.criteria),
            "verify": list(self.verify),
            "steps": list(attempt.steps) if attempt is not None else [],
            "runs": [
                {"command": run.command, "ok": run.ok, "excerpt": run.excerpt}
                for run in self.latest_runs()
            ],
            "attempts": [
                {
                    "index": past.index,
                    "verdict": past.verdict,
                    "runs": [
                        {"command": run.command, "ok": run.ok} for run in past.runs
                    ],
                }
                for past in self.attempts
            ],
            "summary": self.summary,
        }


if __name__ == "__main__":
    # 独立调试：跑通"澄清 → 计划 → 比对失败两次 → 第三次通过"的完整链路
    session = GoalSession(objective="让 tests 全绿")
    assert session.is_open and session.phase == PHASE_CLARIFY
    assert session.clarify_prompt()

    # 坏契约被拒（且是在弹窗之前就拒）
    for bad in (("", ["c"], ["cmd"]), ("ok", [], ["cmd"]), ("ok", ["c"], [])):
        try:
            session.validate_clarify(*bad)
        except ValueError:
            pass
        else:  # pragma: no cover
            raise AssertionError(f"accepted bad contract: {bad}")

    session.clarify(
        "tests 目录下所有用例通过，且不新增 skip",
        ["pytest 全绿", "无新增 skip"],
        ["python -m pytest tests -q"],
    )
    assert session.phase == PHASE_PLAN and session.attempt == 1
    _ = session.plan_prompt()  # 计划阶段提示可生成

    try:
        session.finish_attempt([VerifyRun("python -m pytest tests -q", True)])
    except ValueError:
        pass  # 计划阶段还没执行完，比对是非法调用
    else:  # pragma: no cover
        raise AssertionError("verify accepted in plan phase")

    session.plan(["修掉 test_a", "修掉 test_b"])
    assert session.phase == PHASE_EXECUTE

    # 第一次比对失败 → 回到计划、attempt 变 2
    session.enter_verify()
    assert session.phase == PHASE_VERIFY
    outcome = session.finish_attempt(
        [VerifyRun("python -m pytest tests -q", False, "2 failed")]
    )
    assert outcome == PHASE_PLAN and session.attempt == 2 and session.is_open
    assert session.last_failures()[0].command.endswith("-q")

    # 第二次也失败 → attempt 3，仍在计划
    _ = session.plan(["再修一次"])
    session.enter_verify()
    assert session.finish_attempt(
        [VerifyRun("python -m pytest tests -q", False, "1 failed")]
    ) == PHASE_PLAN
    assert session.attempt == 3

    # 第三次通过 → 达成
    _ = session.plan(["最后一次"])
    session.enter_verify()
    assert session.finish_attempt(
        [VerifyRun("python -m pytest tests -q", True, "412 passed")]
    ) == STATE_ACHIEVED
    assert not session.is_open

    # 失败路径：三次都不过 → failed（另起一条 goal 验证）
    failing = GoalSession(objective="不可能的目标")
    failing.clarify("x", ["c"], ["false"])
    for _ in range(MAX_ATTEMPTS):
        _ = failing.plan(["做点什么"])
        failing.enter_verify()
        state = failing.finish_attempt([VerifyRun("false", False, "exit 1")])
    assert state == STATE_FAILED and failing.state == STATE_FAILED
    assert "第 3 轮" in failing.report_markdown()

    # 提醒次数上限
    other = GoalSession(objective="提醒测试")
    assert other.nudge() is True and other.nudge() is True
    assert other.nudge() is False

    # 状态投影（web 面板的下行数据源）：字段齐全、口径分开、纯 JSON 值
    import json as _json

    snap = session.snapshot()
    _json.dumps(snap)                     # 必须可序列化（下行事件直接带它）
    assert snap["state"] == STATE_ACHIEVED and snap["state_label"] == "已达成"
    assert snap["attempt"] == MAX_ATTEMPTS and snap["max_attempts"] == MAX_ATTEMPTS
    assert snap["criteria"] == ["pytest 全绿", "无新增 skip"]
    assert snap["verify"] == ["python -m pytest tests -q"]
    assert [past["verdict"] for past in snap["attempts"]] == [
        "failed", "failed", "passed",
    ]
    assert snap["runs"] and snap["runs"][0]["ok"] is True
    assert snap["loop_rounds"] == 0       # 状态机自己不数轮次（agent 累加）

    print(session.report_markdown())
    print("openx/goal.py OK ✓")
