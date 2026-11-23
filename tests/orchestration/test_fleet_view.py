"""状态层（deck）与子代理舰队视图回归测试 —— v0.4.0。

覆盖：
- fleet 单元：format_stream_event 字节级格式、FleetMonitor 登记/幂等
  完结/重置/快照隔离、SubagentView 组行/200 行封顶/并发烟测；
- deck 渲染（pyte 屏幕级）：渲染在 FRAME（输入框）**之下**、计划行
  含 activeForm、舰队行、溢出折叠 "+N more"、done() 后消失且 FRAME
  复为末元素、矮终端预算裁剪、cancel 擦除行数；
- Ctrl-O 焦点：热键循环 主视图 ⇄ 子代理详情，详情头行 + 捕获行，
  start() 重置焦点；
- 视口预算：latched 组高 ≡ H−2（与 deck 高度无关）；deck 行高恒 1。

风格：pytest-asyncio auto、手写 fake、禁 unittest.mock；pyte 基建
沿用 test_terminal_interaction.py 的 Harness 手法（LNM + 手动刷新）。

运行：``python -m pytest tests/test_fleet_view.py -q``
"""

from __future__ import annotations

import asyncio
import io
import threading
from types import SimpleNamespace

import pyte
import pyte.modes
import pytest
from rich.console import Console as RichConsole
from rich.text import Text

from openx.agent import ToolResultEvent, ToolStartEvent
from openx.orchestration.fleet import (
    MAX_VIEW_LINES,
    FleetMonitor,
    SubagentView,
    format_stream_event,
)
from openx.services.streaming import StreamingService, _SPIN


# ── fleet 单元 ───────────────────────────────────────────────────

class TestFormatStreamEvent:
    def test_text_passthrough(self):
        assert format_stream_event("tok ") == "tok "

    def test_tool_start(self):
        assert format_stream_event(ToolStartEvent(name="grep")) == \
            "\n\n[dim]● grep[/dim]\n"

    def test_tool_start_shows_shell_command(self):
        """头行括号内展示命令（Claude Code ● Bash(cmd) 风格）。"""
        out = format_stream_event(ToolStartEvent(
            name="shell", arguments='{"command": "ls -la"}'))
        assert out == "\n\n[dim]● shell[/dim][dim](ls -la)[/dim]\n"

    def test_tool_start_summary_other_tools(self):
        """非 shell 工具：括号内紧凑 key=value 摘要（长值截断）。"""
        out = format_stream_event(ToolStartEvent(
            name="read_file", arguments='{"file_path": "src/x.py"}'))
        assert out == "\n\n[dim]● read_file[/dim][dim](file_path=src/x.py)[/dim]\n"

    def test_tool_start_bad_arguments_fallback(self):
        """坏 JSON → 头部回落纯工具名，绝不抛错。"""
        assert format_stream_event(ToolStartEvent(
            name="shell", arguments="{broken")) == "\n\n[dim]● shell[/dim]\n"

    def test_tool_result_gutter_block(self):
        """结果 → ⎿ 槽线块：首行 ⎿ + 续行 5 空格对齐。"""
        out = format_stream_event(
            ToolResultEvent(name="shell", output="line1\nline2"))
        assert out == "\n\n[dim]  ⎿  [/]line1\n[dim]     [/]line2\n\n"

    def test_tool_error_marker_first_line(self):
        """错误输出：首行冠红色 ✕。"""
        out = format_stream_event(ToolResultEvent(
            name="shell", output="boom\nsecond", is_error=True))
        assert out == "\n\n[dim]  ⎿  [/][red]✕[/] boom\n[dim]     [/]second\n\n"

    def test_tool_result_truncated_with_note(self):
        """超 10 行（详情视图上限）→ 头部截断 + 剩余行数提示。"""
        output = "\n".join(f"l{i}" for i in range(30))
        out = format_stream_event(
            ToolResultEvent(name="x", output=output))
        lines = out.strip("\n").splitlines()
        assert lines[0] == "[dim]  ⎿  [/]l0"
        assert lines[-1] == "[dim]     [/][dim]... (20 more lines)[/]"
        assert len(lines) == 11  # 10 行 + 提示行

    def test_tool_result_escapes_markup_in_output(self):
        """输出含方括号 → markup 转义，绝不触发 MarkupError。"""
        out = format_stream_event(ToolResultEvent(
            name="x", output="found [x] and [bold]stuff[/bold]"))
        from rich.text import Text
        for ln in out.strip("\n").splitlines():
            Text.from_markup(ln)  # 不抛错
        assert "[x]" in out

    def test_empty_output_none(self):
        assert format_stream_event(
            ToolResultEvent(name="x", output="", is_error=False)
        ) is None


class TestFleetMonitor:
    def test_register_complete_reset(self):
        mon = FleetMonitor()
        v = mon.register("find auth", "explore")
        assert v.label == "find auth" and v.status == "running"
        assert mon.running_count() == 1
        mon.complete(v)
        assert v.status == "done" and mon.running_count() == 0
        mon.complete(v, is_error=True)  # 幂等：不改写
        assert v.status == "done"
        mon.reset()
        assert mon.snapshot() == []

    def test_error_status(self):
        mon = FleetMonitor()
        v = mon.register("x")
        mon.complete(v, is_error=True)
        assert v.status == "error"

    def test_snapshot_isolation(self):
        mon = FleetMonitor()
        v = mon.register("x")
        v.feed("line1\n")
        snap = mon.snapshot()
        v.feed("line2\n")  # 快照后继续喂 → 不影响已取快照
        assert snap[0]["lines"] == ["line1"]
        assert mon.snapshot()[0]["lines"] == ["line1", "line2"]

    def test_concurrent_feed_and_snapshot_smoke(self):
        mon = FleetMonitor()
        views = [mon.register(f"v{i}") for i in range(4)]
        errors: list = []

        def feeder():
            try:
                for v in views:
                    for i in range(250):
                        v.feed(f"line{i}\n")
                        v.feed(ToolStartEvent(name="t"))
            except Exception as e:  # pragma: no cover
                errors.append(e)

        def snapper():
            try:
                for _ in range(100):
                    mon.snapshot()
            except Exception as e:  # pragma: no cover
                errors.append(e)

        ts = [threading.Thread(target=feeder), threading.Thread(target=snapper)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        assert errors == []
        snap = mon.snapshot()
        assert all(len(s["lines"]) == MAX_VIEW_LINES for s in snap)
        assert all(s["tools_count"] == 250 for s in snap)


class TestSubagentView:
    def test_line_assembly_and_pending(self):
        v = SubagentView(1, "x", "general-purpose")
        v.feed("par")
        v.feed("tial\nfull\n")
        snap = v.snapshot(0.0)
        assert snap["lines"] == ["partial", "full"]
        assert snap["pending"] == ""
        v.feed("tail-no-newline")
        assert v.snapshot(0.0)["pending"] == "tail-no-newline"

    def test_cap_at_max_lines(self):
        v = SubagentView(1, "x", "general-purpose")
        for i in range(MAX_VIEW_LINES + 50):
            v.feed(f"l{i}\n")
        snap = v.snapshot(0.0)
        assert len(snap["lines"]) == MAX_VIEW_LINES
        assert snap["lines"][0] == "l50"

    def test_last_tool_tracks_latest_start_event(self):
        """当前活动（舰队面板的"正在做什么"）：随 ToolStartEvent 就地上值。"""
        v = SubagentView(1, "x", "general-purpose")
        assert v.snapshot(0.0)["last_tool"] == ""      # 初始无活动
        v.feed(ToolStartEvent(name="read_file",
                              arguments='{"path":"a.py"}'))
        assert v.snapshot(0.0)["last_tool"] == "read_file(path=a.py)"
        v.feed(ToolStartEvent(name="grep", arguments='{"pattern":"tok"}'))
        assert v.snapshot(0.0)["last_tool"] == "grep(pattern=tok)"  # 取最新

    def test_last_tool_unchanged_by_result_event(self):
        """结果事件不改变"当前活动"——仍是最近一次发起的工具。"""
        v = SubagentView(1, "x", "general-purpose")
        v.feed(ToolStartEvent(name="grep", arguments='{"pattern":"tok"}'))
        v.feed(ToolResultEvent(name="grep", output="hit", is_error=False))
        assert v.snapshot(0.0)["last_tool"] == "grep(pattern=tok)"

    def test_last_tool_without_parsable_arguments(self):
        """参数不可解析 → 回落纯工具名（绝不抛错，同 _tool_call_summary 纪律）。"""
        v = SubagentView(1, "x", "general-purpose")
        v.feed(ToolStartEvent(name="shell", arguments="not-json"))
        assert v.snapshot(0.0)["last_tool"] == "shell"


# ── pyte 基建（沿用 test_terminal_interaction 手法）──────────────

@pytest.fixture
def deterministic_live(monkeypatch):
    import openx.services.streaming as streaming_mod
    from openx.services.streaming import _ResizeAwareLive

    class _Live(_ResizeAwareLive):
        def __init__(self, *args, **kwargs):
            kwargs.update(
                auto_refresh=False,
                redirect_stdout=False,
                redirect_stderr=False,
            )
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(streaming_mod, "_ResizeAwareLive", _Live)


class Harness:
    """带 providers 的 StreamingService + pyte 屏幕。"""

    def __init__(self, rows: int = 24, cols: int = 80,
                 todos=None, fleet=None, stale=None, request: str = ""):
        self.screen = pyte.Screen(cols, rows)
        self.screen.set_mode(pyte.modes.LNM)
        self.pyte = pyte.Stream(self.screen)
        self.buf = io.StringIO()
        rc = RichConsole(
            file=self.buf, width=cols, height=rows, force_terminal=True
        )
        console = SimpleNamespace(
            _console=rc,
            _input_queue=[],
            _frame_on_screen=False,
            _input_capture=None,
            _frame_renderable=lambda i, o: Text("FRAME"),
        )
        self.svc = StreamingService(
            console, input_tokens=0,
            todos_provider=(lambda: todos) if todos is not None else None,
            # stale 可以是值或可调用（None = 不接线，旧调用方语义）
            todos_stale=(stale if callable(stale) else (lambda: bool(stale)))
            if stale is not None else None,
            fleet=fleet,
            # 本轮请求 = Plan 头行的计划标题（生产路径由 _make_display 传）
            request=request,
        )

    def refresh(self):
        self.svc._live.refresh()
        self.flush()

    def flush(self):
        self.pyte.feed(self.buf.getvalue())
        self.buf.seek(0)
        self.buf.truncate()

    def rows(self) -> list[str]:
        return [
            "".join(c.data for c in self.screen.buffer[y].values())
            for y in range(self.screen.lines)
        ]

    def nonempty(self) -> list[tuple[int, str]]:
        return [(y, r.rstrip()) for y, r in enumerate(self.rows()) if r.strip()]

    def frame_row(self) -> int:
        for y, r in self.nonempty():
            if "FRAME" in r:
                return y
        raise AssertionError("FRAME not on screen")


TODOS = [
    {"content": "done task", "activeForm": "doing", "status": "completed"},
    {"content": "work task", "activeForm": "正在实现 X", "status": "in_progress"},
    {"content": "todo task", "activeForm": "later", "status": "pending"},
]


# ── deck 渲染 ────────────────────────────────────────────────────

class TestDeckRendering:
    def test_deck_renders_above_frame(self, deterministic_live):
        """上状态层（Plan/Queue）渲染在输入框之上。"""
        h = Harness(todos=TODOS)
        h.svc.start()
        h.svc.feed("answer text")
        h.refresh()
        frame_y = h.frame_row()
        rows = h.nonempty()
        # 无舰队时 FRAME 是屏上末元素（done 后复用链前提）
        assert all(y <= frame_y for y, _ in rows)
        y_plan = next(y for y, r in rows if "Plan" in r)
        y_task = next(y for y, r in rows if "done task" in r)
        assert y_plan < frame_y, "deck must render above the frame"
        assert y_task < frame_y
        deck_text = "\n".join(r for _, r in rows)
        assert "Plan 1/3" in deck_text            # done/total
        assert "正在实现 X" in deck_text           # in_progress 显示 activeForm
        assert "todo task" in deck_text

    def test_status_merges_into_plan_header(self, deterministic_live):
        """状态并进 Plan 头行——不再单开 Answering 行（用户界面需求）。

        计划面板在场时，"这一回合在干什么"只有一处：头行末尾的括号
        ``(✳ Answering… 3s · esc to interrupt)``。同一件事说两遍只会让用户
        去比对两行会不会不同步，还白占一行视口。
        """
        h = Harness(todos=TODOS)
        h.svc.start()
        h.svc.feed("answer text")
        h.refresh()
        rows = h.rows()
        plan_y = next(y for y, r in enumerate(rows) if "Plan" in r)
        assert "1/3" in rows[plan_y], rows[plan_y]
        assert "esc to interrupt" in rows[plan_y], rows[plan_y]
        assert ("Answering…" in rows[plan_y]
                or "Thinking…" in rows[plan_y]), rows[plan_y]
        # 状态只出现一次（并进头行后不再有独立的转帧行）
        assert sum("esc to interrupt" in r for r in rows) == 1, rows
        # deck 与框之间恰隔 1 空行：状态行让位后这一格仍是段落间距
        frame_y = h.frame_row()
        last_deck_y = max(y for y in range(plan_y, frame_y) if rows[y].strip())
        assert frame_y - last_deck_y == 2, rows
        assert rows[last_deck_y + 1].strip() == ""

    def test_status_keeps_its_own_row_without_a_plan(self, deterministic_live):
        """没有计划块（只有队列）→ 头行不存在，状态行必须照旧独立成行。"""
        h = Harness()                      # 无 todos provider
        h.svc._console._input_queue.append("later")
        h.svc.start()
        h.svc.feed("answer text")
        h.refresh()
        rows = h.rows()
        queue_y = next(y for y, r in enumerate(rows) if "Queue" in r)
        spin_y = next(y for y, r in enumerate(rows) if "esc to interrupt" in r)
        assert queue_y < spin_y < h.frame_row(), rows
        assert spin_y == queue_y + 3, rows     # 头行 + 条目 + 1 空行
        assert rows[spin_y - 1].strip() == ""

    def test_plan_header_carries_the_request_as_title(self, deterministic_live):
        """头行标题 = 本轮请求（计划是为一件事做的，标题就是那件事）。"""
        h = Harness(todos=TODOS, request="解释一下流式渲染")
        h.svc.start()
        h.svc.feed("answer text")
        h.refresh()
        rows = h.rows()
        plan_y = next(y for y, r in enumerate(rows) if "Plan" in r)
        assert "Plan 解释一下流式渲染 1/3" in rows[plan_y], rows[plan_y]
        # 计数与状态段永远完整：标题只能被截短，不能把它们挤掉
        assert "esc to interrupt" in rows[plan_y]

    def test_goal_is_truncated_before_the_status(self, deterministic_live):
        """窄终端：先截标题（``…`` 收尾），计数与状态段完整保留。"""
        h = Harness(cols=58, todos=TODOS, request="解" * 40)
        h.svc.start()
        h.svc.feed("answer text")
        h.refresh()
        rows = h.rows()
        plan_y = next(y for y, r in enumerate(rows) if "Plan" in r)
        head = rows[plan_y]
        assert head.rstrip().endswith("esc to interrupt)"), head
        assert "1/3" in head
        assert "…" in head, head
        assert len(head.rstrip()) <= 58

    def test_fleet_list_renders_below_frame(self, deterministic_live):
        """子代理列表渲染在输入框之下，主条目显示主代理当前任务（用户需求）。"""
        mon = FleetMonitor()
        h = Harness(todos=TODOS, fleet=mon)
        h.svc.start()
        h.svc.feed("answer text")
        mon.register("find auth code", "explore")
        h.refresh()
        frame_y = h.frame_row()
        rows = h.nonempty()
        y_plan = next(y for y, r in rows if "Plan" in r)
        y_agents = next(y for y, r in rows if "Agents" in r)
        assert y_plan < frame_y < y_agents, "plan 在框上、舰队列表在框下"
        # 主条目：焦点 0（主视图）时 ❯ 标记在主条目上，标签是当前任务名
        # （TODOS 里 in_progress 那项的 activeForm），且**没有编号**。
        assert any(r.strip().startswith("❯ main · 正在实现 X")
                   for _, r in rows), rows
        assert not any("❯0" in r or " 0 main" in r for _, r in rows)

    def test_fleet_rows_and_overflow(self, deterministic_live):
        mon = FleetMonitor()
        h = Harness(todos=[], fleet=mon)
        h.svc.start()  # start() 会 reset fleet → 登记必须在 start 之后
        for i in range(6):
            v = mon.register(f"agent-{i}")
            v.feed(ToolStartEvent(name="grep"))
        mon.complete(mon._views[0])  # 首个标记完成（测试可触内部）
        h.refresh()
        text = "\n".join(r for _, r in h.nonempty())
        assert "Agents (6)" in text
        assert "agent-0" in text and "agent-3" in text  # 前 4 个可见
        assert "+2 more" in text                        # 6-4 折叠
        assert "1 tools" in text

    def test_deck_absent_without_providers(self, deterministic_live):
        h = Harness()  # 无 providers → 旧行为逐帧一致
        h.svc.start()
        h.svc.feed("hi")
        h.refresh()
        assert h.svc._last_deck_h == 0
        frame_y = h.frame_row()
        assert all(y <= frame_y for y, _ in h.nonempty())

    def test_deck_vanishes_after_done(self, deterministic_live):
        h = Harness(todos=TODOS)
        h.svc.start()
        h.svc.feed("hi")
        h.refresh()
        assert any("Plan" in r for _, r in h.nonempty())
        h.svc.done()
        h.flush()
        # done 后 deck 消失，FRAME 复为末元素（_frame_on_screen 复用前提）
        ne = h.nonempty()
        assert not any("Plan" in r for _, r in ne)
        assert ne[-1][0] == h.frame_row()

    def test_todos_mutation_reflects_next_refresh(self, deterministic_live):
        todos = [
            {"content": "a", "activeForm": "a", "status": "pending"},
        ]
        h = Harness(todos=todos)
        h.svc.start()
        h.refresh()
        assert any("Plan 0/1" in r for _, r in h.nonempty())
        todos[:] = [  # TodoWriteTool 的 store[:]= 整体替换
            {"content": "a", "activeForm": "a", "status": "completed"},
            {"content": "b", "activeForm": "b", "status": "pending"},
        ]
        h.refresh()
        assert any("Plan 1/2" in r for _, r in h.nonempty())

    def test_plan_overflow_capped(self, deterministic_live):
        todos = [
            {"content": f"t{i}", "activeForm": f"t{i}", "status": "pending"}
            for i in range(10)
        ]
        h = Harness(todos=todos)
        h.svc.start()
        h.refresh()
        text = "\n".join(r for _, r in h.nonempty())
        assert "+4 more" in text  # 10 - 6 折叠
        assert "t5" in text and "t6" not in text

    def test_cancel_clears_deck_region(self, deterministic_live, monkeypatch):
        h = Harness(todos=TODOS)
        h.svc.start()
        h.svc.feed("hi")
        h.refresh()
        # cancel 先置 _done → stop 内最终刷新跳过 deck 并自清零
        # _last_deck_h → 擦除行数回到 4（与旧版一致）
        out = io.StringIO()
        import sys as _sys
        monkeypatch.setattr(_sys, "stdout", out)
        h.svc.cancel()
        assert "\033[4A\033[J" in out.getvalue()
        assert h.svc._last_deck_h == 0

    def test_deck_rows_single_line_each(self, deterministic_live):
        """硬不变量：1 deck 行 ≡ 1 终端行（no_wrap + ellipsis）。"""
        mon = FleetMonitor()
        todos = [{"content": "y" * 200, "activeForm": "z" * 200,
                  "status": "in_progress"}]
        h = Harness(todos=todos, fleet=mon)
        h.svc.start()
        mon.register("x" * 200)  # 超长标签不得换行撑高（start 后登记）
        h.refresh()
        rc = h.svc._rich
        deck, deck_h, _merged = h.svc._deck_renderable(mon.snapshot())
        lines = rc.render_lines(deck, pad=False)
        assert len(lines) == deck_h
        # 下状态层（舰队列表）同守单行不变量
        fleet_deck, fleet_h = h.svc._fleet_deck_renderable(mon.snapshot())
        fleet_lines = rc.render_lines(fleet_deck, pad=False)
        assert len(fleet_lines) == fleet_h


class TestPlanCollapse:
    """全部完成 → 计划面板折叠成单行汇总（对标 Claude Code）。

    折叠态没有逐条项、也不产生 "+N more" 折叠行——_deck_renderable 返回的
    行数必须仍是真实行数（它喂视口预算与 _last_deck_h 的擦除算术）。
    """

    @staticmethod
    def _todos(*statuses: str) -> list[dict]:
        return [
            {"content": f"task{i}", "activeForm": f"doing{i}", "status": s}
            for i, s in enumerate(statuses)
        ]

    def test_all_done_collapses_to_summary_row(self, deterministic_live):
        h = Harness(todos=self._todos(*["completed"] * 4))
        h.svc.start()
        h.refresh()
        text = "\n".join(r for _, r in h.nonempty())
        assert "Plan 4/4" in text
        assert "task0" not in text, "折叠态不该再逐条列出已完成项"
        assert "more" not in text, "折叠态不该有 +N more"

    def test_collapsed_deck_height_is_one(self, deterministic_live):
        h = Harness(todos=self._todos(*["completed"] * 4))
        h.svc.start()
        deck, deck_h, _merged = h.svc._deck_renderable([])
        assert deck_h == 1
        # 单行不变量：返回行数 ≡ 实际渲染行数
        assert len(h.svc._rich.render_lines(deck, pad=False)) == deck_h

    def test_partial_completion_stays_expanded(self, deterministic_live):
        """未全完成 → 维持逐条（含进行中的 activeForm）。"""
        h = Harness(todos=self._todos("completed", "in_progress", "pending"))
        h.svc.start()
        deck, deck_h, _merged = h.svc._deck_renderable([])
        assert deck_h == 4            # 头部 + 三行项
        text = "\n".join(
            "".join(s.text for s in ln if not s.is_control)
            for ln in h.svc._rich.render_lines(deck, pad=False)
        )
        assert "Plan 1/3" in text
        assert "doing1" in text and "task2" in text   # 进行中用 activeForm

    def test_all_done_with_overflow_would_not_fold(self, deterministic_live):
        """超过 DECK_PLAN_ROWS（ui/_deck）的全完成列表仍然只占 1 行（折叠优先）。"""
        h = Harness(todos=self._todos(*["completed"] * 10))
        h.svc.start()
        _deck, deck_h, _merged = h.svc._deck_renderable([])
        assert deck_h == 1


class TestPlanStaleness:
    """计划面板新鲜度：清单过期时头行标 ``▲ stale``（行内这一侧）。

    用户报告"Plan 与实际进展完全不匹配"：清单若干轮没更新过，而面板仍以现在
    进行时渲染旧账。标记是给用户的那半道闸——模型侧提醒在
    ``tests/test_todo_staleness.py``。**行数不变**（标记拼在同一条头行里），
    否则视口预算与 ``_last_deck_h`` 的擦除算术全都得跟着改。
    """

    _PLAN = [
        {"content": "task0", "activeForm": "doing0", "status": "completed"},
        {"content": "task1", "activeForm": "doing1", "status": "in_progress"},
        {"content": "task2", "activeForm": "", "status": "pending"},
    ]

    @staticmethod
    def _text(h) -> str:
        deck, _deck_h, _merged = h.svc._deck_renderable([])
        return "\n".join(
            "".join(s.text for s in ln if not s.is_control)
            for ln in h.svc._rich.render_lines(deck, pad=False)
        )

    def test_stale_marks_the_header(self, deterministic_live):
        h = Harness(todos=self._PLAN, stale=True)
        h.svc.start()
        assert "Plan 1/3" in self._text(h)
        assert "▲ stale" in self._text(h)

    def test_fresh_has_no_marker(self, deterministic_live):
        h = Harness(todos=self._PLAN, stale=False)
        h.svc.start()
        assert "▲ stale" not in self._text(h)

    def test_unwired_service_has_no_marker(self, deterministic_live):
        """None（旧调用方 / 测试替身）→ 与旧版逐字节一致。"""
        h = Harness(todos=self._PLAN)
        h.svc.start()
        assert "▲ stale" not in self._text(h)

    def test_marker_does_not_change_the_row_count(self, deterministic_live):
        """行数必须与未标记时相同——它是视口预算与擦除算术的输入。"""
        fresh = Harness(todos=self._PLAN, stale=False)
        fresh.svc.start()
        _d, fresh_h, _m = fresh.svc._deck_renderable([])

        stale = Harness(todos=self._PLAN, stale=True)
        stale.svc.start()
        _d, stale_h, _m = stale.svc._deck_renderable([])

        assert fresh_h == stale_h == 4        # 头部 + 三行项
        # 单行不变量照旧：返回行数 ≡ 实际渲染行数
        deck, _h, _m = stale.svc._deck_renderable([])
        assert len(stale.svc._rich.render_lines(deck, pad=False)) == stale_h

    def test_broken_provider_degrades_to_fresh(self, deterministic_live):
        """取不到就当新鲜：状态层绝不因为一个标注拖垮主渲染。"""
        def boom():
            raise RuntimeError("坏 stale")

        h = Harness(todos=self._PLAN, stale=boom)
        h.svc.start()
        text = self._text(h)
        assert "Plan 1/3" in text and "▲ stale" not in text

    def test_provider_is_re_read_every_frame(self, deterministic_live):
        """标记跟着数据走，不是一次性快照。"""
        state = {"stale": False}
        h = Harness(todos=self._PLAN, stale=lambda: state["stale"])
        h.svc.start()
        assert "▲ stale" not in self._text(h)

        state["stale"] = True
        assert "▲ stale" in self._text(h)

        state["stale"] = False
        assert "▲ stale" not in self._text(h)


class TestFleetActivityLine:
    """运行中的子代理多一行缩进活动行（对标 Claude Code Agent View）。

    只有运行中才有：已结束的代理没有"当前活动"，硬留一行是噪音。活动行
    必须计入 deck_h，否则浮层撑爆视口（整组高度 ≤ 视口是不变量）。
    """

    @staticmethod
    def _started(mon: FleetMonitor, label: str, tool: str = "read_file",
                 args: str = '{"path":"a.py"}'):
        v = mon.register(label)
        v.feed(ToolStartEvent(name=tool, arguments=args))
        return v

    def test_running_agent_shows_activity(self, deterministic_live):
        mon = FleetMonitor()
        h = Harness(fleet=mon)
        h.svc.start()
        self._started(mon, "explore auth")
        h.refresh()
        text = "\n".join(r for _, r in h.nonempty())
        assert "read_file(path=a.py)" in text
        assert "⎿" in text                       # 槽线与主转录同款

    def test_finished_agent_has_no_activity_line(self, deterministic_live):
        mon = FleetMonitor()
        h = Harness(fleet=mon)
        h.svc.start()
        v = self._started(mon, "explore auth")
        mon.complete(v)                          # 正常结束
        h.refresh()
        assert "read_file(path=a.py)" not in "\n".join(
            r for _, r in h.nonempty())

    def test_errored_agent_has_no_activity_line(self, deterministic_live):
        mon = FleetMonitor()
        h = Harness(fleet=mon)
        h.svc.start()
        v = self._started(mon, "explore auth")
        mon.complete(v, is_error=True)
        h.refresh()
        assert "read_file(path=a.py)" not in "\n".join(
            r for _, r in h.nonempty())

    def test_activity_rows_counted_in_deck_height(self, deterministic_live):
        """deck_h 含活动行，且与实渲行数一致（单行不变量）。"""
        mon = FleetMonitor()
        h = Harness(fleet=mon)
        h.svc.start()
        self._started(mon, "a")                  # 唯一带活动的运行中代理
        mon.register("b")                        # 无活动
        deck, deck_h = h.svc._fleet_deck_renderable(mon.snapshot())
        assert deck_h == 5                       # 头部 1 + 主条目 1 + 2 代理 + 1 活动
        assert len(h.svc._rich.render_lines(deck, pad=False)) == deck_h

    def test_activity_line_single_row_invariant(self, deterministic_live):
        """超长工具摘要不得折行撑高——deck 硬不变量 1 行 ≡ 1 终端行。"""
        mon = FleetMonitor()
        h = Harness(fleet=mon)
        h.svc.start()
        self._started(mon, "a", args='{"path":"' + "z" * 400 + '"}')
        deck, deck_h = h.svc._fleet_deck_renderable(mon.snapshot())
        assert deck_h == 4                       # 头部 + 主条目 + 代理 + 活动
        assert len(h.svc._rich.render_lines(deck, pad=False)) == deck_h

    def test_activity_rows_shrink_within_viewport_budget(
        self, deterministic_live
    ):
        """多代理各带活动行 → 矮终端下仍不大于预算（裁代理行而非撑爆）。"""
        mon = FleetMonitor()
        h = Harness(fleet=mon)
        h.svc.start()
        for i in range(8):
            self._started(mon, f"agent{i}")
        h.svc._rich = SimpleNamespace(height=18)
        _deck, deck_h = h.svc._fleet_deck_renderable(mon.snapshot())
        budget = 18 - 8 - 5                      # height − _VIEWPORT_RESERVE − 5
        assert deck_h <= budget

    def test_no_activity_when_none_running(self, deterministic_live):
        """全已结束 → 活动行整块消失（含标题行之外的每一行）。"""
        mon = FleetMonitor()
        h = Harness(fleet=mon)
        h.svc.start()
        a = self._started(mon, "a")
        b = self._started(mon, "b")
        mon.complete(a)
        mon.complete(b)
        h.refresh()
        text = "\n".join(r for _, r in h.nonempty())
        assert "⎿" not in text
        assert "a.py" not in text


# ── Ctrl-O 焦点切换 ──────────────────────────────────────────────

class TestCtrlOFocus:
    def _harness_with_agent(self):
        mon = FleetMonitor()
        h = Harness(todos=TODOS, fleet=mon)
        h.svc.start()  # start() 会 reset fleet → 登记必须在 start 之后
        v = mon.register("find auth code", "explore")
        v.feed(ToolStartEvent(name="grep"))
        v.feed("found 3 files\n")
        return h, mon

    def test_cycle_to_detail_and_back(self, deterministic_live):
        h, mon = self._harness_with_agent()
        h.svc.feed("main answer")
        h.refresh()
        # 主视图：有 answer、无详情头
        text = "\n".join(r for _, r in h.nonempty())
        assert "main answer" in text and "alt+0 back" not in text

        h.svc._capture._hotkeys.append("\x0f")  # Ctrl-O → 子代理 1
        h.refresh()
        text = "\n".join(r for _, r in h.nonempty())
        assert "find auth code" in text and "alt+0 back" in text
        assert "grep" in text and "found 3 files" in text  # 捕获流
        assert "alt+0 back" in text
        assert h.svc._focus == 1

        h.svc._capture._hotkeys.append("\x0f")  # 再按 → 回主视图
        h.refresh()
        assert h.svc._focus == 0
        text = "\n".join(r for _, r in h.nonempty())
        assert "main answer" in text and "alt+0 back" not in text

    def test_focus_reset_on_next_start(self, deterministic_live):
        h, mon = self._harness_with_agent()
        h.refresh()
        h.svc._capture._hotkeys.append("\x0f")
        h.refresh()
        assert h.svc._focus == 1
        h.svc.done()
        h.svc.start()  # 新一轮：焦点清零、fleet 清空
        assert h.svc._focus == 0
        assert mon.snapshot() == []

    def test_hotkey_without_agents_noop(self, deterministic_live):
        h = Harness(todos=TODOS)  # 无 fleet
        h.svc.start()
        h.refresh()
        h.svc._capture._hotkeys.append("\x0f")
        h.refresh()
        assert h.svc._focus == 0


# ── Queue 面板（排队待发，按序全列，plan 之下框之上）─────────────


class TestQueuePanel:
    def test_queue_below_plan_and_above_frame(self, deterministic_live):
        """位置钉死：Plan → Queue → 输入框（自上而下）。"""
        h = Harness(todos=TODOS)
        h.svc._console._input_queue.extend(["follow-up one", "follow-up two"])
        h.svc.start()  # start 只 reset fleet，不清 console 队列
        h.svc.feed("answering")
        h.refresh()

        rows = h.nonempty()
        y_plan = next(y for y, r in rows if "Plan" in r)
        y_queue = next(y for y, r in rows if "Queue (2)" in r)
        frame_y = h.frame_row()
        assert y_plan < y_queue < frame_y

    def test_queue_lists_all_in_fifo_order(self, deterministic_live):
        """按序全列：先排在上、跨轮留存与新排合并 FIFO。"""
        h = Harness()
        h.svc._console._input_queue.append("old leftover")  # 上一轮残留
        h.svc.start()
        h.svc._on_line_queued("new this turn")  # 本轮流式中新排
        h.refresh()

        rows = h.nonempty()
        text = "\n".join(r for _, r in rows)
        assert "Queue (2)" in text
        assert "▸ old leftover" in text
        assert "▸ new this turn" in text
        y_old = next(y for y, r in rows if "old leftover" in r)
        y_new = next(y for y, r in rows if "new this turn" in r)
        assert y_old < y_new, "FIFO：先排者在上"

    def test_queue_overflow_folds(self, deterministic_live):
        """超 DECK_QUEUE_ROWS（ui/_deck）折叠 +N more（单行不变量不破）。"""
        h = Harness()
        for i in range(6):
            h.svc._console._input_queue.append(f"msg {i}")
        h.svc.start()
        h.refresh()
        text = "\n".join(r for _, r in h.nonempty())
        assert "Queue (6)" in text
        assert "msg 0" in text and "msg 3" in text  # 前 4 条可见
        assert "+2 more" in text
        assert "msg 5" not in text

    def test_queue_vanishes_after_done(self, deterministic_live):
        """done 后状态层整体退场（frame 复为末元素）。"""
        h = Harness()
        h.svc._on_line_queued("pending msg")
        h.svc.start()
        h.refresh()
        assert "Queue (1)" in "\n".join(r for _, r in h.nonempty())
        h.svc.done()
        h.flush()
        assert "Queue" not in "\n".join(r for _, r in h.nonempty())
        assert h.nonempty()[-1][0] == h.frame_row()


# ── Alt+N 舰队直选（对标 Claude Code 窗格导航）───────────────────


class TestAltNumberSelect:
    def _harness_two_agents(self):
        mon = FleetMonitor()
        h = Harness(todos=[], fleet=mon)
        h.svc.start()
        v1 = mon.register("find auth code", "explore")
        v1.feed(ToolStartEvent(name="grep"))
        v2 = mon.register("review diff", "review")
        v2.feed(ToolStartEvent(name="read_file"))
        return h, mon

    def test_alt_number_jumps_directly(self, deterministic_live):
        h, mon = self._harness_two_agents()
        h.svc.feed("main answer")
        h.refresh()

        h.svc._capture._hotkeys.append("\x1b2")  # Alt+2 → 直达第 2 个子代理
        h.refresh()
        assert h.svc._focus == 2
        text = "\n".join(r for _, r in h.nonempty())
        assert "review diff" in text and "alt+0 back" in text
        assert "read_file" in text               # 该代理的捕获流

    def test_alt_zero_returns_to_main(self, deterministic_live):
        h, mon = self._harness_two_agents()
        h.svc.feed("main answer")
        h.refresh()
        h.svc._capture._hotkeys.append("\x1b1")
        h.refresh()
        assert h.svc._focus == 1

        h.svc._capture._hotkeys.append("\x1b0")  # Alt+0 → 回主视图
        h.refresh()
        assert h.svc._focus == 0
        text = "\n".join(r for _, r in h.nonempty())
        assert "main answer" in text and "alt+0 back" not in text

    def test_alt_number_clamps_to_last_agent(self, deterministic_live):
        h, mon = self._harness_two_agents()
        h.refresh()
        h.svc._capture._hotkeys.append("\x1b9")  # 只有 2 个代理 → 钳到 2
        h.refresh()
        assert h.svc._focus == 2
        assert "review diff" in "\n".join(r for _, r in h.nonempty())

    def test_alt_number_noop_without_agents(self, deterministic_live):
        h = Harness(todos=TODOS)
        h.svc.start()
        h.refresh()
        h.svc._capture._hotkeys.append("\x1b3")
        h.refresh()
        assert h.svc._focus == 0

    def test_deck_rows_marked_without_numbers(self, deterministic_live):
        """deck 舰队行**没有编号**，正在查看的代理前缀 ``❯ ``（恒 2 格宽）。"""
        h, mon = self._harness_two_agents()
        h.refresh()
        rows = [r for _, r in h.nonempty()]
        # 未聚焦：两行都以 2 格空白起，行里只有任务名与计数，没有条目编号
        fleet_rows = [r for r in rows if "find auth code" in r or "review diff" in r]
        assert len(fleet_rows) == 2, rows
        assert all(r.startswith("  ") for r in fleet_rows), fleet_rows
        assert all(not r[2:3].isdigit() for r in fleet_rows), fleet_rows
        assert any("↓ select" in r for r in rows)  # 提示行

        h.svc._capture._hotkeys.append("\x1b2")
        h.refresh()
        rows = [r for _, r in h.nonempty()]
        assert any(r.startswith("❯ ") and "review diff" in r for r in rows), rows
        assert not any(r.startswith("❯ ") and "find auth code" in r
                       for r in rows), "未聚焦行无 ❯"

    def test_read_unicode_char_parses_alt_digit(self):
        """管道级（无 TTY）：ESC+数字 → '\\x1b2' 两字节热键记号。"""
        import os
        from openx.ui.input_capture import read_unicode_char

        r, w = os.pipe()
        try:
            os.write(w, b"\x1b2")
            assert read_unicode_char(r) == "\x1b2"
            os.write(w, b"\x1b0")
            assert read_unicode_char(r) == "\x1b0"
            # 单独 Esc 仍是打断热键（20ms 无后续）
            os.write(w, b"\x1b")
            assert read_unicode_char(r) == "\x1b"
            # 方向键不受影响
            os.write(w, b"\x1b[A")
            assert read_unicode_char(r) == "\x1b[A"
            # 普通字符不受影响
            os.write(w, b"a")
            assert read_unicode_char(r) == "a"
        finally:
            os.close(r)
            os.close(w)


# ── ↓ 选中 + Enter 进入子代理 ────────────────────────────────────


class TestDeckSelection:
    def _harness_two(self, complete_first: bool = True):
        mon = FleetMonitor()
        h = Harness(todos=[], fleet=mon)
        h.svc.start()
        v1 = mon.register("find auth code", "explore")
        v1.feed(ToolStartEvent(name="grep"))
        v2 = mon.register("review diff", "review")
        v2.feed(ToolStartEvent(name="read_file"))
        if complete_first:
            mon.complete(v1)  # v1 done、v2 running
        return h, mon

    def test_down_selects_running_agent(self, deterministic_live):
        h, mon = self._harness_two()
        h.svc.feed("main answer")
        h.refresh()

        h.svc._capture._hotkeys.append("\x1b[B")  # ↓ → 选中运行中的 v2
        h.refresh()
        assert h.svc._fleet_selected == 2
        assert h.svc._focus == 0  # 仅选中，尚未进入
        rows = [r for _, r in h.nonempty()]
        assert any(r.startswith("❯ ") and "review diff" in r for r in rows), \
            "选中代理应有 ❯ 标记"
        assert not any(r.startswith("❯ ") and "find auth code" in r
                       for r in rows)

    def test_down_cycles_selection(self, deterministic_live):
        h, mon = self._harness_two()  # v1 done、v2 running
        h.refresh()
        h.svc._capture._hotkeys.append("\x1b[B")
        h.refresh()
        assert h.svc._fleet_selected == 2  # 首个运行中
        h.svc._capture._hotkeys.append("\x1b[B")  # 再按 → 循环到主条目 0
        h.refresh()
        assert h.svc._fleet_selected == 0
        h.svc._capture._hotkeys.append("\x1b[B")  # 再按 → 代理 1
        h.refresh()
        assert h.svc._fleet_selected == 1

    def test_enter_opens_selected_detail(self, deterministic_live):
        h, mon = self._harness_two()
        h.svc.feed("main answer")
        h.refresh()
        h.svc._capture._hotkeys.append("\x1b[B")  # 选中 v2
        h.refresh()
        h.svc._capture._hotkeys.append("\r")      # Enter → 进入详情
        h.refresh()
        assert h.svc._focus == 2
        assert h.svc._fleet_selected == 2  # 选择保留：❯ 标明当前条目
        text = "\n".join(r for _, r in h.nonempty())
        assert "review diff" in text and "alt+0 back" in text
        assert "read_file" in text  # 该代理执行流可见

    def test_enter_on_main_entry_returns_to_main_view(self, deterministic_live):
        """选中主条目（0）按 Enter → 回到主回答视图（用户需求 3）。"""
        h, mon = self._harness_two()
        h.svc.feed("main answer")
        h.refresh()
        h.svc._capture._hotkeys.append("\x1b[B")  # → v2（running）
        h.svc._capture._hotkeys.append("\x1b[B")  # → 主条目 0
        h.svc._capture._hotkeys.append("\r")      # Enter → 回主视图
        h.refresh()
        assert h.svc._focus == 0
        text = "\n".join(r for _, r in h.nonempty())
        assert "main answer" in text and "alt+0 back" not in text

    def test_up_cycles_selection_backward_through_main(
        self, deterministic_live
    ):
        """↑ 反向循环选择，含主条目（0 再按 ↑ → 末位代理）。"""
        h, mon = self._harness_two(complete_first=False)  # 均在运行
        h.refresh()
        h.svc._capture._hotkeys.append("\x1b[B")  # 选中首个运行中 = 1
        h.refresh()
        assert h.svc._fleet_selected == 1
        h.svc._capture._hotkeys.append("\x1b[A")  # ↑ → 主条目 0
        h.refresh()
        assert h.svc._fleet_selected == 0
        h.svc._capture._hotkeys.append("\x1b[A")  # ↑ → 末位代理 2
        h.refresh()
        assert h.svc._fleet_selected == 2

    def test_arrows_switch_agents_in_detail_view(self, deterministic_live):
        """详情内 ↑/↓ 循环切换（含回主视图）；主视图的 ↓ 是选择语义。"""
        h, mon = self._harness_two()
        h.svc.feed("main answer")
        h.refresh()
        h.svc._capture._hotkeys.append("\x1b[B")
        h.svc._capture._hotkeys.append("\r")  # 进入 v2
        h.refresh()
        assert h.svc._focus == 2

        h.svc._capture._hotkeys.append("\x1b[A")  # ↑ → v1
        h.refresh()
        assert h.svc._focus == 1
        text = "\n".join(r for _, r in h.nonempty())
        assert "find auth code" in text and "alt+0 back" in text

        h.svc._capture._hotkeys.append("\x1b[A")  # ↑ → 主视图
        h.refresh()
        assert h.svc._focus == 0
        assert "main answer" in "\n".join(r for _, r in h.nonempty())

        # 已在主视图：↓ 是选择语义（选择循环 2 → 0 主条目），非焦点循环
        h.svc._capture._hotkeys.append("\x1b[B")
        h.refresh()
        assert h.svc._focus == 0
        assert h.svc._fleet_selected == 0  # 选择循环到主条目
        h.svc._capture._hotkeys.append("\r")  # Enter 确认主条目 → 主视图
        h.refresh()
        assert h.svc._focus == 0
        assert "main answer" in "\n".join(r for _, r in h.nonempty())

    def test_down_selects_running_agent_from_main_view(self, deterministic_live):
        """funnel 语义：主视图 ↓ 直接选中首个运行中子代理——无"先滚回底"
        阶段（内部分页已删，正文固化进 scrollback）。"""
        h, mon = self._harness_two()
        for i in range(1, 61):
            h.svc.feed(f"response line {i}\n\n")
        h.refresh()
        assert not hasattr(h.svc, "_scroll_offset"), "分页器状态应已删除"

        h.svc._capture._hotkeys.append("\x1b[B")  # ↓ → 选中首个 running（v2）
        h.refresh()
        assert h.svc._fleet_selected == 2

        h.svc._capture._hotkeys.append("\x1b[B")  # ↓ 循环 → 主条目 0
        h.refresh()
        assert h.svc._fleet_selected == 0

        h.svc._capture._hotkeys.append("\x1b[B")  # ↓ 循环 0→1（v1）
        h.refresh()
        assert h.svc._fleet_selected == 1

        h.svc._capture._hotkeys.append("\x1b[B")  # ↓ 循环 1→2（v2）
        h.refresh()
        assert h.svc._fleet_selected == 2

    def test_bare_enter_without_selection_noop(self, deterministic_live):
        h, mon = self._harness_two()
        h.svc.feed("main answer")
        h.refresh()
        h.svc._capture._hotkeys.append("\r")
        h.refresh()
        assert h.svc._focus == 0
        assert h.svc._fleet_selected == -1  # 未选择 → Enter 无效
        assert "alt+0 back" not in "\n".join(r for _, r in h.nonempty())

    def test_selection_cleared_when_out_of_range(self, deterministic_live):
        h, mon = self._harness_two()
        h.refresh()
        h.svc._fleet_selected = 5  # 越界（只有 2 个代理）
        h.refresh()
        assert h.svc._fleet_selected == -1


# ── 端到端：pty 真实键路进入子代理详情 ───────────────────────────


class TestEnterDetailEndToEnd:
    """全真链路：pty 按键 → InputCapture 线程 → 5Hz Live 线程 → 详情上屏。

    注入式热键测试（_hotkeys.append）覆盖不了真实读键/解析/分发链——
    本测试不替换 _ResizeAwareLive（保留 auto_refresh 真线程），只把
    stdin/stdout 接到 pty 双工端。
    """

    def test_arrow_down_then_enter_shows_detail(self, monkeypatch, tmp_path):
        import os
        import pty
        import select
        import sys
        import threading
        import time as _time

        import pyte
        import pyte.modes
        from rich.console import Console as RichConsole

        from openx.config import OpenXConfig
        from openx.ui.console import Console as OpenXConsole

        master, slave = pty.openpty()
        fout = os.fdopen(os.dup(slave), "w", buffering=1)

        class _StdinStub:
            def fileno(self):
                return slave

            def isatty(self):
                return True

        monkeypatch.setattr(sys, "stdin", _StdinStub())
        monkeypatch.setattr(sys, "stdout", fout)
        monkeypatch.setattr(
            "openx.ui._components.prompt.get_terminal_size",
            lambda: os.terminal_size((80, 24)),
        )

        out: list[bytes] = []
        stop = threading.Event()

        def drainer():
            while not stop.is_set():
                r, _, _ = select.select([master], [], [], 0.05)
                if not r:
                    continue
                try:
                    data = os.read(master, 65536)
                except OSError:
                    return
                if data:
                    out.append(data)

        dth = threading.Thread(target=drainer, daemon=True)
        dth.start()

        console = OpenXConsole(config=OpenXConfig(workspace=str(tmp_path)))
        console._console = RichConsole(
            file=fout, width=80, height=24, force_terminal=True
        )
        console._terminal_width = 80

        mon = FleetMonitor()
        svc = StreamingService(console, input_tokens=0, fleet=mon)
        svc.start()  # start() 会 reset fleet → 登记必须在 start 之后
        mon_view = mon.register("find auth code", "explore")
        mon_view.feed(ToolStartEvent(name="grep"))
        mon_view.feed("found 3 matching files\n")
        try:
            _time.sleep(0.4)  # 首帧 + 5Hz 线程稳定

            os.write(master, b"\x1b[B")  # ↓ → 选中运行中的子代理
            _time.sleep(0.5)
            screen1 = b"".join(out)
            deck = pyte.Screen(80, 24)
            deck.set_mode(pyte.modes.LNM)
            pyte.Stream(deck).feed(screen1.decode("utf-8", "replace"))
            deck_lines = [
                "".join(c.data for c in deck.buffer[y].values())
                for y in range(24)
            ]
            assert any(ln.strip().startswith("❯ ") and "find auth code" in ln
                       for ln in deck_lines), (
                "↓ 后该子代理行应带 ❯ 标记（无编号），实际屏幕：\n"
                + "\n".join(deck_lines)
            )

            os.write(master, b"\r")  # Enter → 进入详情
            _time.sleep(0.6)
            raw = b"".join(out)
        finally:
            try:
                svc.cancel()
            except Exception:
                pass
            stop.set()
            dth.join(2)
            fout.close()
            os.close(master)
            os.close(slave)

        screen = pyte.Screen(80, 24)
        screen.set_mode(pyte.modes.LNM)
        pyte.Stream(screen).feed(raw.decode("utf-8", "replace"))
        text = "\n".join(
            "".join(c.data for c in screen.buffer[y].values())
            for y in range(24)
        )
        assert "find auth code" in text and "alt+0 back" in text, (
            f"Enter 后应进入子代理详情视图，实际屏幕：\n{text}"
        )
        assert "grep" in text and "found 3 matching files" in text

    def test_ctrl_o_and_alt_number_enter_detail(self, monkeypatch, tmp_path):
        """另外两条入口键路：Ctrl+O 循环、Alt+N 直选。"""
        import os
        import pty
        import select
        import sys
        import threading
        import time as _time

        import pyte
        import pyte.modes
        from rich.console import Console as RichConsole

        from openx.config import OpenXConfig
        from openx.ui.console import Console as OpenXConsole

        master, slave = pty.openpty()
        fout = os.fdopen(os.dup(slave), "w", buffering=1)

        class _StdinStub:
            def fileno(self):
                return slave

            def isatty(self):
                return True

        monkeypatch.setattr(sys, "stdin", _StdinStub())
        monkeypatch.setattr(sys, "stdout", fout)
        monkeypatch.setattr(
            "openx.ui._components.prompt.get_terminal_size",
            lambda: os.terminal_size((80, 24)),
        )

        out: list[bytes] = []
        stop = threading.Event()

        def drainer():
            while not stop.is_set():
                r, _, _ = select.select([master], [], [], 0.05)
                if not r:
                    continue
                try:
                    data = os.read(master, 65536)
                except OSError:
                    return
                if data:
                    out.append(data)

        dth = threading.Thread(target=drainer, daemon=True)
        dth.start()

        console = OpenXConsole(config=OpenXConfig(workspace=str(tmp_path)))
        console._console = RichConsole(
            file=fout, width=80, height=24, force_terminal=True
        )
        console._terminal_width = 80

        mon = FleetMonitor()
        svc = StreamingService(console, input_tokens=0, fleet=mon)
        svc.start()
        v1 = mon.register("agent one", "explore")
        v1.feed("child one output\n")
        v2 = mon.register("agent two", "review")
        v2.feed("child two output\n")
        try:
            _time.sleep(0.4)

            # Ctrl+O → 焦点循环到第 1 个子代理
            os.write(master, b"\x0f")
            _time.sleep(0.5)
            raw = b"".join(out)
            screen = pyte.Screen(80, 24)
            screen.set_mode(pyte.modes.LNM)
            pyte.Stream(screen).feed(raw.decode("utf-8", "replace"))
            text1 = "\n".join(
                "".join(c.data for c in screen.buffer[y].values())
                for y in range(24)
            )
            assert "agent one" in text1 and "alt+0 back" in text1, (
                f"Ctrl+O 应进入第 1 个子代理详情：\n{text1}"
            )
            assert "child one output" in text1

            # Alt+2 → 直选第 2 个子代理
            os.write(master, b"\x1b2")
            _time.sleep(0.5)
            raw2 = b"".join(out)
            screen2 = pyte.Screen(80, 24)
            screen2.set_mode(pyte.modes.LNM)
            pyte.Stream(screen2).feed(raw2.decode("utf-8", "replace"))
            text2 = "\n".join(
                "".join(c.data for c in screen2.buffer[y].values())
                for y in range(24)
            )
            assert "agent two" in text2 and "alt+0 back" in text2, (
                f"Alt+2 应直选第 2 个子代理详情：\n{text2}"
            )
            assert "child two output" in text2
        finally:
            try:
                svc.cancel()
            except Exception:
                pass
            stop.set()
            dth.join(2)
            fout.close()
            os.close(master)
            os.close(slave)

# ── 权限选择桥接面板（框下，不占满屏）────────────────────────────


class TestPermissionBridge:
    async def test_panel_renders_below_frame_and_keys_resolve(
        self, deterministic_live
    ):
        """面板渲染在输入框下方（上方内容保留）；↑/↓ 选择、Enter 确认。"""
        h = Harness()
        h.svc.start()
        h.svc.feed("working on it")
        task = asyncio.ensure_future(h.svc.ask_permission_bridge(
            "write_file", "edit config.yaml",
            args_summary="config.yaml",
            diff=("config.yaml", "old\ncontent", "new\nmore\nlines"),
        ))
        await asyncio.sleep(0)
        h.refresh()

        rows = h.nonempty()
        frame_y = h.frame_row()
        # 上方正文保留 + 面板在框之下
        assert any("working on it" in r for y, r in rows if y < frame_y)
        y_allow = next(y for y, r in rows if "Allow" in r)
        y_hint = next(y for y, r in rows if "↵ confirm" in r)
        assert frame_y < y_allow < y_hint
        text = "\n".join(r for _, r in rows)
        assert "write_file" in text and "edit config.yaml" in text
        assert "~ config.yaml · 3 lines" in text  # diff 摘要行
        assert "Yes, allow once" in text
        assert "don't ask again" in text  # can_remember + args_summary
        assert "No, don't run" in text
        assert "❯ Yes, allow once" in text  # 默认选中首项

        # ↓ → "don't ask again"，Enter 确认
        h.svc._capture._hotkeys.append("\x1b[B")
        h.refresh()  # drain 发生在重绘时（真实场景为 5Hz 节拍）
        assert "❯ Yes, and don't ask again" in "\n".join(
            r for _, r in h.nonempty())
        h.svc._capture._hotkeys.append("\r")
        h.refresh()
        assert await task == (True, True)
        # 面板随确认退场
        h.refresh()
        assert "Allow" not in "\n".join(r for _, r in h.nonempty())

    async def test_enter_confirms_default_yes_once(self, deterministic_live):
        h = Harness()
        h.svc.start()
        task = asyncio.ensure_future(h.svc.ask_permission_bridge(
            "shell", "run pytest"))
        await asyncio.sleep(0)
        h.refresh()
        h.svc._capture._hotkeys.append("\r")  # 直接 Enter = 首项
        h.refresh()
        assert await task == (True, False)

    async def test_down_twice_denies(self, deterministic_live):
        h = Harness()
        h.svc.start()
        task = asyncio.ensure_future(h.svc.ask_permission_bridge(
            "shell", "run pytest"))  # 无 args_summary → 仅 2 个选项
        await asyncio.sleep(0)
        h.refresh()
        text = "\n".join(r for _, r in h.nonempty())
        assert "don't ask again" not in text  # 无记忆选项
        h.svc._capture._hotkeys.append("\x1b[B")
        h.svc._capture._hotkeys.append("\x1b[B")  # 循环回首项
        h.svc._capture._hotkeys.append("\x1b[B")  # → No（2 选项：1→No→Yes）
        h.refresh()
        assert "❯ No, don't run" in "\n".join(r for _, r in h.nonempty())
        h.svc._capture._hotkeys.append("\r")
        h.refresh()
        assert await task == (False, False)

    async def test_manual_mode_hides_remember_option(self, deterministic_live):
        h = Harness()
        h.svc.start()
        task = asyncio.ensure_future(h.svc.ask_permission_bridge(
            "write_file", "edit x", args_summary="x.py", can_remember=False))
        await asyncio.sleep(0)
        h.refresh()
        text = "\n".join(r for _, r in h.nonempty())
        assert "don't ask again" not in text
        h.svc._capture._hotkeys.append("\r")
        h.refresh()
        assert await task == (True, False)

    async def test_cancel_clears_panel(self, deterministic_live):
        """Esc 中断路径：消费任务取消 → await 取消 → 面板清除。"""
        h = Harness()
        h.svc.start()
        task = asyncio.ensure_future(h.svc.ask_permission_bridge(
            "shell", "run"))
        await asyncio.sleep(0)
        h.refresh()
        assert h.svc._permission is not None
        task.cancel()
        await asyncio.sleep(0)
        assert h.svc._permission is None

    async def test_details_render_as_readable_preview(self, deterministic_live):
        """无 diff 的弹窗正文是参数预览（主体亮字 + 元信息小字），不是裸 JSON。

        面板在框下，行数直接影响视口预算：主体恒 1 行、元信息最多 2 行，
        面板不得无限长高（多出来的折叠成 "+N more"）。
        """
        from openx.ui._tool_preview import format_tool_preview

        details = format_tool_preview(
            "shell",
            {"command": "npm test", "cwd": "openx/", "timeout": 60,
             "run_in_background": True},
        ).text()
        h = Harness()
        h.svc.start()
        task = asyncio.ensure_future(h.svc.ask_permission_bridge(
            "shell", "Executing shell commands", details=details,
            args_summary="npm test"))
        await asyncio.sleep(0)
        h.refresh()

        rows = h.nonempty()
        frame_y = h.frame_row()
        text = "\n".join(r for _, r in rows)
        assert "$ npm test" in text                     # 命令原样成行
        assert "cwd: openx/" in text and "timeout: 60s" in text
        assert "+1 more" in text                        # 第 3 条元信息折叠
        assert '"command"' not in text                  # 绝无 JSON 痕迹
        # 预览三行都在框之下（不挤占上方正文）
        y_preview = next(y for y, r in rows if "npm test" in r)
        assert frame_y < y_preview

        h.svc._capture._hotkeys.append("\r")
        h.refresh()
        assert await task == (True, False)

    async def test_executor_skips_pause_hooks_when_bridged(self, tmp_path):
        """桥接激活时 executor 不触发 pause 钩子（捕获线程供面板热键）。"""
        from openx.permissions import PermissionRules
        from openx.services.tool_executor import ToolExecutor
        from openx.tools.shell_tools import ShellTool

        events: list[str] = []

        class BridgeSvc:
            def is_live_active(self):
                return True

            async def ask_permission_bridge(self, *a, **kw):
                events.append("bridge")
                return (True, False)

        class BridgeConsole:
            _streaming_service = BridgeSvc()

            async def ask_permission(self, *a, **kw):
                # 镜像真实 Console.ask_permission 的委托链
                return await self._streaming_service.ask_permission_bridge(
                    *a, **kw)

        console = BridgeConsole()
        ex = ToolExecutor(console, auto_approve=False)
        ex._rules = PermissionRules()
        ex.on_prompt_start = lambda: events.append("start")
        ex.on_prompt_end = lambda: events.append("end")
        shell = ShellTool(str(tmp_path))
        result, ok = await ex.execute("shell", shell, '{"command": "echo hi"}')
        assert ok and result.success
        assert events == ["bridge"]  # 无 start/end（未暂停）


# ── 结构化渲染（工具段独立渲染，Claude Code 风格）────────────────


class TestStructuredRender:
    def test_header_parens_and_gutter_block(self, deterministic_live):
        """头行 ● name(args) + ⎿ 槽线结果块（Claude Code 风格）。"""
        h = Harness()
        h.svc.start()
        h.svc.feed(ToolStartEvent(name="shell", arguments='{"command": "ls -la"}'))
        h.svc.feed(ToolResultEvent(name="shell", output="a.py\nb.py"))
        h.refresh()
        text = "\n".join(r for _, r in h.nonempty())
        assert "● shell(ls -la)" in text
        assert "⎿" in text and "a.py" in text and "b.py" in text

    def test_dot_state_colors(self, deterministic_live):
        """状态点颜色：running dim、done 绿、error 红（markup span 断言）。"""
        h = Harness()
        h.svc.start()
        from openx.services.streaming import _ToolRecord
        running = h.svc._tool_renderables(
            _ToolRecord(name="shell", status="running"))
        done = h.svc._tool_renderables(
            _ToolRecord(name="shell", status="done", output="ok"))
        error = h.svc._tool_renderables(
            _ToolRecord(name="shell", status="error", output="bad",
                        is_error=True))
        assert str(running[0]._spans[0].style) == "dim"
        assert "green" in str(done[0]._spans[0].style)
        assert "red" in str(error[0]._spans[0].style)
        # running 态挂 Running… 行
        assert "Running…" in running[1].plain

    def test_parallel_results_match_records_in_order(self, deterministic_live):
        """并行调用：结果按 gather 原序匹配同名 running 记录。"""
        h = Harness()
        h.svc.start()
        h.svc.feed(ToolStartEvent(name="shell", arguments='{"command": "a"}'))
        h.svc.feed(ToolStartEvent(name="shell", arguments='{"command": "b"}'))
        h.svc.feed(ToolResultEvent(name="shell", output="out-a"))
        h.svc.feed(ToolResultEvent(name="shell", output="out-b"))
        records = [p for k, p in h.svc._segments if k == "tool"]
        assert len(records) == 2
        assert all(r.status == "done" for r in records)
        assert records[0].output == "out-a"
        assert records[1].output == "out-b"

    def test_truncation_3_lines_with_expand_hint(self, deterministic_live):
        """折叠态 3 行 + … +N lines (ctrl+t to expand)。"""
        h = Harness()
        h.svc.start()
        h.svc.feed(ToolStartEvent(name="shell", arguments='{"command": "x"}'))
        h.svc.feed(ToolResultEvent(
            name="shell", output="\n".join(f"l{i}" for i in range(8))))
        h.refresh()
        text = "\n".join(r for _, r in h.nonempty())
        assert "l0" in text and "l2" in text
        assert "l3" not in text  # 第 4 行起被折叠
        assert "… +5 lines (ctrl+t to expand)" in text

    def test_ctrl_t_toggles_expansion(self, deterministic_live):
        """Ctrl+T 全局展开/折叠。"""
        h = Harness()
        h.svc.start()
        h.svc.feed(ToolStartEvent(name="shell", arguments='{"command": "x"}'))
        h.svc.feed(ToolResultEvent(
            name="shell", output="\n".join(f"l{i}" for i in range(8))))
        h.refresh()
        h.svc._capture._hotkeys.append("\x14")  # Ctrl+T 展开
        h.refresh()
        text = "\n".join(r for _, r in h.nonempty())
        assert "l7" in text  # 展开后可见全部
        assert "(8 lines · ctrl+t to collapse)" in text
        h.svc._capture._hotkeys.append("\x14")  # 再按折叠
        h.refresh()
        text = "\n".join(r for _, r in h.nonempty())
        assert "l3" not in text
        assert "ctrl+t to expand" in text

    def test_error_output_red_and_10_lines(self, deterministic_live):
        """错误：红 ● + 10 行上限。"""
        h = Harness()
        h.svc.start()
        h.svc.feed(ToolStartEvent(name="shell", arguments='{"command": "x"}'))
        h.svc.feed(ToolResultEvent(
            name="shell", output="\n".join(f"e{i}" for i in range(15)),
            is_error=True))
        h.refresh()
        text = "\n".join(r for _, r in h.nonempty())
        assert "e9" in text and "e10" not in text  # 10 行截断
        assert "… +5 lines (ctrl+t to expand)" in text

    def test_empty_output_shows_no_output(self, deterministic_live):
        h = Harness()
        h.svc.start()
        h.svc.feed(ToolStartEvent(name="shell", arguments='{"command": "mkdir d"}'))
        h.svc.feed(ToolResultEvent(name="shell", output=""))
        h.refresh()
        assert "(No output)" in "\n".join(r for _, r in h.nonempty())

    def test_edit_diff_line_colors(self, deterministic_live):
        """edit_file 结果：- 行红、+ 行绿、@@ 头 dim（行级着色）。

        折叠态只显 3 行，断言两层：静态着色方法 + 展开态渲染。
        """
        from openx.services.streaming import StreamingService
        assert StreamingService._result_line_markup("-old line", True) == \
            "[red]-old line[/]"
        assert StreamingService._result_line_markup("+new line", True) == \
            "[green]+new line[/]"
        assert StreamingService._result_line_markup("@@ -1 +1 @@", True) == \
            "[dim]@@ -1 +1 @@[/]"
        # diff 头行（---/+++）dim，须先于 -/+ 判断
        assert StreamingService._result_line_markup("--- a/x.py", True) == \
            "[dim]--- a/x.py[/]"
        assert StreamingService._result_line_markup("+++ b/x.py", True) == \
            "[dim]+++ b/x.py[/]"
        # 非 edit 工具不着色（转义原样）
        assert StreamingService._result_line_markup("-x", False) == "-x"

        h = Harness()
        h.svc.start()
        diff = "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-old line\n+new line"
        h.svc.feed(ToolStartEvent(name="edit_file",
                                  arguments='{"file_path": "x.py"}'))
        h.svc.feed(ToolResultEvent(name="edit_file", output=diff))
        h.svc._tools_expanded = True  # 展开态看全部 diff 行
        rows = h.svc._tool_renderables(h.svc._segments[0][1])
        styles = {r.plain.strip(): [str(s.style) for s in r._spans]
                  for r in rows}
        assert any("red" in s for s in styles.get("-old line", []))
        assert any("green" in s for s in styles.get("+new line", []))

    def test_task_result_echo_record(self, deterministic_live):
        """task 起始不落段但结果回显（deck 消失后的永久记录）。"""
        h = Harness()
        h.svc.start()
        h.svc.feed(ToolStartEvent(
            name="task",
            arguments='{"description": "find auth code"}'))
        h.svc.feed(ToolResultEvent(
            name="task", output="Subagent done\n\nreport body"))
        h.refresh()
        records = [p for k, p in h.svc._segments if k == "tool"]
        assert len(records) == 1
        assert records[0].name == "task"
        assert records[0].arguments == "find auth code"  # 暂存描述入头行
        text = "\n".join(r for _, r in h.nonempty())
        assert "● task(find auth code)" in text
        assert "report body" in text


# ── 视口预算 ─────────────────────────────────────────────────────


class TestViewportBudget:
    def test_merged_status_hands_the_row_back_to_the_body(self, deterministic_live):
        """合并态：状态行让位后那一行**还给正文**，组高与旧排版全等。

        状态行那一行算在静态 ``_VIEWPORT_RESERVE`` 里；合并后不再画它，所以
        正文预算必须 +1（``reserve - _SPINNER_ROWS``）——否则整组会比不合并
        时矮一行，一份 todos 的出现/消失就挪动整组高度（锚点漂移 = 贴底抖动
        的老伤），那一行也白扔了。
        """
        def group_height(merged: bool) -> tuple[int, bool]:
            h = Harness(todos=TODOS)
            if not merged:
                h.svc._status_paren = lambda: ""      # 旧排版：状态独立成行
            h.svc.start()
            # 不固化正文：整段留在易变尾，组高才由预算（而非已落盘行数）决定
            h.svc._maybe_commit = lambda: None
            h.svc.feed("word " * 3000)
            _deck, _deck_h, status_merged = h.svc._deck_renderable([])
            group = h.svc._build_renderable()
            return len(h.svc._rich.render_lines(group, pad=False)), status_merged

        merged_h, merged_flag = group_height(True)
        plain_h, plain_flag = group_height(False)
        assert merged_flag is True and plain_flag is False
        assert merged_h == plain_h, (merged_h, plain_h)

    def test_latched_group_height_constant(self, deterministic_live):
        """latched 时整组高度与 deck 高度无关（光标锚点帧间稳定）。

        deck 增高 d 行 → 响应窗口 max_lines 缩 d 行，两者精确抵消。
        （stub frame 仅 1 行，故绝对高度不是 H−2；断言各 deck 高度下
        组高**全等**即锚点不变量本身。）
        """
        rc = RichConsole(
            file=io.StringIO(), width=80, height=24, force_terminal=True
        )
        console = SimpleNamespace(
            _console=rc, _input_queue=[], _frame_on_screen=False,
            _input_capture=None, _frame_renderable=lambda i, o: Text("FRAME"),
        )
        heights = []
        deck_hs = []
        for deck_size in (0, 5, 10):
            todos = [
                {"content": f"t{i}", "activeForm": f"t{i}",
                 "status": "pending"}
                for i in range(deck_size)
            ]
            svc = StreamingService(
                console, input_tokens=0,
                todos_provider=lambda t=todos: t,
            )
            svc.feed("\n\n".join(f"para {i}" for i in range(100)))
            group = svc._build_renderable()
            heights.append(len(rc.render_lines(group, pad=False)))
            deck_hs.append(svc._last_deck_h)
        assert len(set(heights)) == 1, heights
        # _last_deck_h 只记框**下**行数（舰队）；plan 在框上 → 恒 0
        assert deck_hs == [0, 0, 0]

    def test_short_terminal_trims_deck(self, deterministic_live):
        """矮终端：deck 按预算裁剪，FRAME 仍在屏、组不超视口。"""
        h = Harness(
            rows=12,
            todos=[
                {"content": f"t{i}", "activeForm": f"t{i}",
                 "status": "pending"}
                for i in range(10)
            ],
        )
        h.svc.start()
        h.svc.feed("hi")
        h.refresh()
        ne = h.nonempty()
        assert h.frame_row() is not None
        # deck 行数 ≤ 预算 = 12 - 7 - 5 = … 至少不超屏
        frame_y = h.frame_row()
        deck_count = sum(1 for y, _ in ne if y > frame_y)
        assert deck_count <= max(0, 12 - 7 - 5) or deck_count <= 5
        assert max(y for y, _ in ne) < 12


# ── 默认展开的文本操作块（diff 40 行）仍在视口预算内 ──────────────


class TestExpandedDiffViewport:
    """文本操作的 diff 默认展开到 ``DIFF_DEFAULT_LINES`` 行 → 视口预算照旧成立。

    这是"默认展开"唯一可能伤到行内的地方：易变区多出最多 41 行；不按预算裁
    就会把整组顶到视口底边，复活 Rich Live 的相对光标抖动（SDD §8）。断言用
    整组渲染行数（与 ``_VIEWPORT_RESERVE`` 同一口径），而不是 pyte 屏幕末行
    ——frame 之下的舰队面板会被误算成贴底。
    """

    @staticmethod
    def _harness(rows: int) -> "Harness":
        """建 Harness 并塞一条**已完成**的文本操作记录（diff 长 60+60 行）。

        记录必须 ``start()`` **之后**追加：``start()`` 会重置 ``_segments``
        （新回合清场），先塞就被清掉了。
        """
        from openx.services.streaming import _ToolRecord

        h = Harness(rows=rows)
        h.svc.start()
        old = "\n".join(f"o{i}" for i in range(60)) + "\n"
        new = "\n".join(f"n{i}" for i in range(60)) + "\n"
        h.svc._segments.append(["tool", _ToolRecord(
            name="write_file",
            arguments='{"file_path": "big.py"}',
            status="done",
            output="Wrote 60 lines",
            diff=("big.py", old, new),
            op="update",
        )])
        return h

    @pytest.mark.parametrize("rows", [12, 16, 24, 40])
    def test_group_fits_viewport(self, deterministic_live, rows):
        h = self._harness(rows)
        h.refresh()
        group_rows = len(h.svc._rich.render_lines(
            h.svc._build_renderable(), pad=False))
        # 整组恒低于视口底边（余量 ≥1 行）——这正是防贴底抖动的预算
        assert group_rows <= rows - 1, (rows, group_rows)
        # frame 仍在屏上，且屏上没有任何行掉到视口外
        assert h.frame_row() < rows
        assert max(y for y, _ in h.nonempty()) < rows

    def test_tall_terminal_shows_whole_diff(self, deterministic_live):
        """视口够高（40 行）：diff 默认额度内的行全部可读，不必按键。"""
        from openx.ui._diff import DIFF_DEFAULT_LINES

        h = self._harness(64)
        h.refresh()
        text = "\n".join(r for _, r in h.nonempty())
        assert "update" in text and "write_file" in text
        assert "- o38" in text, text        # 默认额度内的最后一条删除行
        assert "- o39" not in text          # 第 40 条起被折
        assert "… +" in text and "ctrl+t to expand" in text
        assert f"- o{DIFF_DEFAULT_LINES - 1}" not in text
