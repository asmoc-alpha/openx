"""阶段 5+：弹窗迁移成 ModalScreen + slash 菜单桥接 + 未迁移入口的干净报错。

四条承重行为：

1. **三个阻塞弹窗不再碰终端**：权限审批 / ``ask_user`` 提问 / 计划批准各压
   一块 ``ModalScreen``，取消一律 fail-closed（拒绝 / 不执行 / 未作答）。
2. **接缝是真的接上了**：真 ``Console`` + ``attach_tui`` 下，
   ``console.ask_permission`` 与工具侧的 ``tools.console_dialog`` 入口都自动
   走模态；``detach_tui`` 后自动退回行内同步实现（迁移期逃生门）。
3. **slash 命令菜单同款桥接**（``select_async`` / ``ask_text_async``）：
   挂 app 走同一对屏，取消归一成 ``None`` / ``""``；行内路径的 Ctrl-C/EOF
   同样归一，绝不穿出杀 REPL；``/clear`` 走 ``app.clear_transcript``。
4. **未迁移入口干净报错**：绕过异步入口裸调同步选择器 / 自由输入框在 TUI 下
   抛 ``TuiInputNeeded``，由 ``handle_slash_command`` / ``_stream_response``
   转成一条警告——会话继续，界面不被 raw-mode 写花。
"""

from __future__ import annotations

import asyncio
import io
import sys
from types import SimpleNamespace

import pytest

pytest.importorskip("textual", reason="--tui 依赖 textual")

from openx.config import OpenXConfig                                    # noqa: E402
from openx.tui.app import OpenXTui                                      # noqa: E402
from openx.tui.modals import (                                           # noqa: E402
    _OTHER,
    ChoiceScreen,
    TextScreen,
    ask_user_options,
    permission_body,
    plan_body,
)
from openx.ui._components.dialogs import TuiInputNeeded                  # noqa: E402
from openx.ui._components.prompt import paste_aware_input                # noqa: E402
from openx.ui.console import Console                                     # noqa: E402


def _console() -> Console:
    return Console(config=OpenXConfig(workspace="/tmp"))


def _modal(app):
    """当前压在最上层的屏幕（没有 → None）。"""
    stack = app.screen_stack
    return stack[-1] if len(stack) > 1 else None


def _render(renderable, width: int = 100) -> str:
    """Rich renderable → 纯文本（``Group`` 的 ``str()`` 只有 repr）。"""
    from rich.console import Console as RichConsole

    buf = io.StringIO()
    RichConsole(file=buf, width=width, force_terminal=False).print(renderable)
    return buf.getvalue()


async def _settle(pilot, ticks: int = 2) -> None:
    for _ in range(ticks):
        await pilot.pause()


async def _answer(app, pilot, coro, *, keys=()):
    """跑一个弹窗调用、按 keys 作答、返回结果。"""
    task = asyncio.create_task(coro)
    await _settle(pilot)
    for key in keys:
        await pilot.press(key)
    result = await asyncio.wait_for(task, 5)
    await _settle(pilot)
    return result


# ── 1. 权限审批 ───────────────────────────────────────────────────


class TestPermissionModal:
    async def test_enter_approves_once(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            result = await _answer(
                app, pilot, app.ask_permission("bash", "run tests"),
                keys=("enter",),
            )
            assert result == (True, False)

    async def test_dont_ask_again_option_persists(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            result = await _answer(
                app, pilot,
                app.ask_permission("bash", "run", args_summary="ls -la"),
                keys=("down", "enter"),
            )
            assert result == (True, True)

    async def test_remember_option_sits_above_reject(self):
        """选项次序与行内实现逐字一致：允许一次 / 不再询问 / 拒绝。

        次序是安全语义的一部分——"不再询问"夹在同意与拒绝之间，误按 ↓ 一次
        落到的是**更窄**的授权，而不是把拒绝按成永久放行。
        """
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            task = asyncio.create_task(
                app.ask_permission("bash", "run", args_summary="ls -la"))
            await _settle(pilot)
            labels = [label for label, _ in _modal(app)._options]
            assert labels == [
                "Yes, allow once",
                "Yes, and don't ask again for this",
                "No, don't run",
            ]
            await pilot.press("escape")
            await asyncio.wait_for(task, 5)

    async def test_esc_is_fail_closed(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            assert await _answer(
                app, pilot, app.ask_permission("bash", "rm"), keys=("escape",)
            ) == (False, False)

    async def test_manual_mode_hides_remember_option(self):
        """``can_remember=False`` 时绝不产生持久化规则——只给两项。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            task = asyncio.create_task(app.ask_permission(
                "bash", "run", args_summary="ls", can_remember=False))
            await _settle(pilot)
            screen = _modal(app)
            assert isinstance(screen, ChoiceScreen)
            assert len(screen._options) == 2
            await pilot.press("escape")
            await asyncio.wait_for(task, 5)

    async def test_no_args_summary_hides_remember_option(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            task = asyncio.create_task(app.ask_permission("bash", "run"))
            await _settle(pilot)
            assert len(_modal(app)._options) == 2
            await pilot.press("escape")
            await asyncio.wait_for(task, 5)

    async def test_body_renders_the_diff(self):
        """审批要看的是"改什么"——diff 预览必须在正文里。"""
        body = permission_body(
            "edit a file", "",
            ("a.py", "x = 1\n", "x = 2\n"), "monokai",
        )
        rendered = _render(body)
        assert "a.py" in rendered and "+1" in rendered and "-1" in rendered

    async def test_body_without_diff_uses_details(self):
        assert "boom" in _render(permission_body("r", "boom", None, "monokai"))

    async def test_body_without_diff_keeps_the_command_readable(self):
        """无 diff（shell / MCP）：正文是参数预览——命令原样成行，不是 JSON。"""
        from openx.ui._tool_preview import format_tool_preview

        details = format_tool_preview(
            "shell", {"command": "npm test", "cwd": "openx/"}
        ).text()
        rendered = _render(permission_body("Executing shell commands",
                                           details, None, "monokai"))
        assert "$ npm test" in rendered
        assert "cwd: openx/" in rendered
        assert '"command"' not in rendered

    async def test_status_line_says_waiting_then_restores(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            app.set_busy("Answering…")
            task = asyncio.create_task(app.ask_permission("bash", "run"))
            await _settle(pilot)
            assert "Waiting" in app.query_one("#spinner").visual.plain
            await pilot.press("escape")
            await asyncio.wait_for(task, 5)
            await _settle(pilot)
            assert "Answering" in app.query_one("#spinner").visual.plain


# ── 2. ask_user ───────────────────────────────────────────────────


class TestAskUserModal:
    _OPTS = [{"label": "Alpha", "description": "first"},
             {"label": "Beta"}]

    async def test_single_select_returns_label(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            result = await _answer(
                app, pilot, app.ask_question("Which?", self._OPTS),
                keys=("down", "enter"),
            )
            assert result == "Beta"

    async def test_single_select_cancelled_is_empty_string(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            assert await _answer(
                app, pilot, app.ask_question("Which?", self._OPTS),
                keys=("escape",),
            ) == ""

    async def test_other_opens_text_screen(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            task = asyncio.create_task(app.ask_question("Which?", self._OPTS))
            await _settle(pilot)
            # 光标移到最后的 "Other" 项
            await pilot.press("down", "down", "enter")
            await _settle(pilot)
            assert isinstance(_modal(app), TextScreen)
            await pilot.press("m", "i", "n", "e", "enter")
            assert await asyncio.wait_for(task, 5) == "mine"

    async def test_multi_select_toggles_with_space(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            task = asyncio.create_task(
                app.ask_question("Which?", self._OPTS, multi_select=True))
            await _settle(pilot)
            await pilot.press("space", "down", "space", "enter")
            assert await asyncio.wait_for(task, 5) == ["Alpha", "Beta"]

    async def test_multi_select_cancelled_is_empty_list(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            assert await _answer(
                app, pilot,
                app.ask_question("Which?", self._OPTS, multi_select=True),
                keys=("escape",),
            ) == []

    async def test_option_labels_carry_description(self):
        pairs = ask_user_options(self._OPTS, False)
        assert pairs[0][0] == "Alpha — first"
        assert pairs[0][1] == "Alpha"       # 返回值是纯 label
        assert pairs[-1][1] == "__other__"


# ── 3. 计划批准 ───────────────────────────────────────────────────


class TestPlanModal:
    async def test_approve(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            assert await _answer(
                app, pilot, app.ask_plan("# Plan\n- step"), keys=("enter",)
            ) is True

    async def test_reject(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            assert await _answer(
                app, pilot, app.ask_plan("# Plan"), keys=("down", "enter")
            ) is False

    async def test_esc_rejects(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            assert await _answer(
                app, pilot, app.ask_plan("# Plan"), keys=("escape",)
            ) is False

    def test_long_plan_is_truncated(self):
        body = plan_body("\n".join(f"line {i}" for i in range(100)))
        # 截断提示在源里，完整计划留在转录（body 只是预览）
        assert "more lines" in body.markup
        assert "line 41" not in body.markup


# ── 4. 接缝：真 Console 自动走模态 ────────────────────────────────


class TestConsoleSeam:
    async def test_ask_permission_uses_modal(self):
        console = _console()
        app = OpenXTui()
        console.attach_tui(app)
        try:
            async with app.run_test(size=(100, 34)) as pilot:
                task = asyncio.create_task(
                    console.ask_permission("bash", "run tests"))
                await _settle(pilot)
                assert isinstance(_modal(app), ChoiceScreen)
                await pilot.press("enter")
                assert await asyncio.wait_for(task, 5) == (True, False)
        finally:
            console.detach_tui()

    async def test_tool_side_ask_user_routes_to_modal(self):
        """``tools.console_dialog`` 的 async 优先入口自动选中模态——工具侧
        代码零改动是这条迁移的核心承诺，故钉死。"""
        from openx.tools.console_dialog import ask_user_question

        console = _console()
        app = OpenXTui()
        console.attach_tui(app)
        try:
            async with app.run_test(size=(100, 34)) as pilot:
                task = asyncio.create_task(
                    ask_user_question(console, "Pick",
                                      [{"label": "A"}, {"label": "B"}]))
                await _settle(pilot)
                assert isinstance(_modal(app), ChoiceScreen)
                await pilot.press("down", "enter")
                assert await asyncio.wait_for(task, 5) == "B"
        finally:
            console.detach_tui()

    async def test_tool_side_confirm_plan_routes_to_modal(self):
        from openx.tools.console_dialog import confirm_plan

        console = _console()
        app = OpenXTui()
        console.attach_tui(app)
        try:
            async with app.run_test(size=(100, 34)) as pilot:
                task = asyncio.create_task(confirm_plan(console, "# plan"))
                await _settle(pilot)
                assert isinstance(_modal(app), ChoiceScreen)
                await pilot.press("enter")
                assert await asyncio.wait_for(task, 5) is True
        finally:
            console.detach_tui()

    async def test_detached_console_falls_back_to_inline(self):
        """detach 之后两个 async 变体原样委托同步方法（行内行为不变）。"""
        console = _console()
        seen = {}
        console.ask_user_question = lambda q, o, m=False: "inline-answer"
        console.confirm_plan = lambda: True
        seen["async"] = await console.ask_user_question_async("q", [])
        seen["plan"] = await console.confirm_plan_async("# plan")
        assert seen == {"async": "inline-answer", "plan": True}

    def test_closing_app_resolves_pending_dialog_with_default(self):
        """app 被关掉时挂起的弹窗必须按取消默认值 resolve——否则工具栈
        永远挂着（死锁，不是退出）。"""

        async def _run():
            app = OpenXTui()
            async with app.run_test(size=(100, 34)) as pilot:
                task = asyncio.create_task(app.ask_permission("bash", "run"))
                await _settle(pilot)
                app._close()
                await _settle(pilot, 4)
                return await asyncio.wait_for(task, 5)

        assert asyncio.run(_run()) == (False, False)

    def test_closed_flag_does_not_shadow_message_pump(self):
        """自己的"已收摊"标记**不能**叫 ``_closed``。

        ``MessagePump._closed`` 为真时 ``post_message`` 静默丢弃消息，于是
        ``_close()`` 后紧跟的 ``exit()`` 投递的 ``ExitApp`` 会被吃掉，app
        的 ``_process_messages`` 挂在 ``_get_message()`` 上永不返回。这条
        断言是这个 bug 的唯一快速探针（其余表现是"测试挂死"，不是失败）。
        """
        app = OpenXTui()
        app._close()
        assert app._tui_closed is True
        assert app._closed is False, "别劫持 MessagePump._closed"

    def test_closing_stops_the_app(self):
        """``_close()`` 之后 app 必须**自己**退出来（有界等待：挂死即失败）。"""

        async def _run():
            app = OpenXTui()
            async with app.run_test(size=(100, 34)) as pilot:
                app._close()
                await _settle(pilot)

        asyncio.run(asyncio.wait_for(_run(), 10))

    async def test_dialog_after_close_returns_default_immediately(self):
        """收摊之后再来问一句 → 立刻拿到取消值，绝不压屏、绝不挂着。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            app._close()
            await _settle(pilot)
            assert await asyncio.wait_for(
                app.ask_permission("bash", "run"), 2) == (False, False)
            assert await asyncio.wait_for(app.ask_plan("# p"), 2) is False
            assert await asyncio.wait_for(app.ask_text("q"), 2) == ""


# ── 5. slash 命令菜单的桥接（select_async / ask_text_async）──────


class TestMenuBridge:
    """挂 app → 模态屏；detach → 逐字委托行内实现；取消归一成 None/""。"""

    async def test_select_async_opens_choice_screen(self):
        app = OpenXTui()
        console = _console()
        console.attach_tui(app)
        try:
            async with app.run_test(size=(100, 34)) as pilot:
                task = asyncio.create_task(console.select_async(
                    [("First", 1), ("Second", 2)], prompt="Pick:"
                ))
                await _settle(pilot)
                screen = _modal(app)
                assert isinstance(screen, ChoiceScreen)
                assert [lbl for lbl, _ in screen._options] == ["First", "Second"]
                await pilot.press("enter")
                assert await asyncio.wait_for(task, 5) == 1
        finally:
            console.detach_tui()

    async def test_select_async_esc_returns_none(self):
        app = OpenXTui()
        console = _console()
        console.attach_tui(app)
        try:
            async with app.run_test(size=(100, 34)) as pilot:
                task = asyncio.create_task(console.select_async(
                    [("A", "a"), ("Cancel", None)], prompt="Pick:"
                ))
                await _settle(pilot)
                await pilot.press("escape")
                assert await asyncio.wait_for(task, 5) is None
        finally:
            console.detach_tui()

    async def test_ask_text_async_opens_text_screen(self):
        app = OpenXTui()
        console = _console()
        console.attach_tui(app)
        try:
            async with app.run_test(size=(100, 34)) as pilot:
                task = asyncio.create_task(console.ask_text_async(
                    "  [cyan]New model[/cyan] [dim](required)[/dim]: "
                ))
                await _settle(pilot)
                assert isinstance(_modal(app), TextScreen)
                for ch in "gpt-5":
                    await pilot.press(ch)
                await pilot.press("enter")
                assert await asyncio.wait_for(task, 5) == "gpt-5"
        finally:
            console.detach_tui()

    def test_select_async_delegates_to_inline_when_detached(self, monkeypatch):
        """无 app：委托 ``_interactive_select`` 原样（参数逐字透传）。"""
        console = _console()
        seen: dict = {}

        def _fake(opts, default_index=0, prompt="Choose:", **kw):
            seen["args"] = (opts, default_index, prompt)
            return opts[1][1]

        console._interactive_select = _fake
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
        result = asyncio.run(console.select_async(
            [("Yes", True), ("No", False)], default_index=1, prompt="Pick:"
        ))
        assert result is False
        assert seen["args"] == ([("Yes", True), ("No", False)], 1, "Pick:")

    def test_select_async_inline_interrupt_becomes_none(self, monkeypatch):
        """行内路径 Ctrl-C/EOF → None（不穿出杀 REPL）。"""
        console = _console()

        def _boom(opts, default_index=0, prompt="Choose:", **kw):
            raise KeyboardInterrupt

        console._interactive_select = _boom
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
        assert asyncio.run(console.select_async([("A", 1)])) is None

    def test_ask_text_async_delegates_to_inline_when_detached(self, monkeypatch):
        console = _console()
        calls: list = []

        def _fake(c, markup=""):
            calls.append(markup)
            return "value"

        import openx.ui._components.dialogs as dialogs_mod

        monkeypatch.setattr(dialogs_mod, "paste_aware_input", _fake)
        result = asyncio.run(console.ask_text_async("  ▸ name: "))
        assert result == "value"
        assert calls == ["  ▸ name: "]

    def test_ask_text_async_inline_eof_becomes_empty(self, monkeypatch):
        console = _console()

        def _boom(c, markup=""):
            raise EOFError

        import openx.ui._components.dialogs as dialogs_mod

        monkeypatch.setattr(dialogs_mod, "paste_aware_input", _boom)
        assert asyncio.run(console.ask_text_async("  ▸ ")) == ""

    async def test_clear_transcript_removes_entries(self):
        app = OpenXTui()
        console = _console()
        console.attach_tui(app)
        try:
            async with app.run_test(size=(100, 34)) as pilot:
                from rich.text import Text

                app.write(Text("line one"))
                app.write(Text("line two"))
                await _settle(pilot)
                entries = list(app.query("#transcript Static"))
                assert len(entries) >= 2
                app.clear_transcript()
                await _settle(pilot)
                assert not list(app.query("#transcript Static"))
        finally:
            console.detach_tui()


# ── 5b. 弹窗里的 Enter 绝不能变成一次用户回合（/config 回归）────────


class _Recorder:
    """``PromptHistory`` 替身：只记 ``add``，不碰 ~/.openx/history。"""

    def __init__(self) -> None:
        self.added: list[str] = []

    def add(self, text: str) -> bool:
        self.added.append(text)
        return True


class TestModalSubmitIsNotAUserTurn:
    """``/config`` 敲的模型 id 被当成下一条提问、弹窗关掉就再推理一次。

    根因：``TextScreen`` 用的是**同一个** ``PromptEditor`` 控件，它 post 的
    ``PromptEditor.Submitted`` 与主输入行毫无二致，Textual 又把它一路冒泡到
    App 的 ``on_prompt_editor_submitted``——那里把它当用户回合塞进
    ``_input_q``（还顺手写进输入历史）。主循环下一拍 ``ask()`` 立刻取到这条
    "提问"，于是配置成功的同时模型又被问了一遍。
    """

    async def test_answer_does_not_land_in_prompt_queue(self):
        console = _console()
        app = OpenXTui()
        console.attach_tui(app)
        try:
            async with app.run_test(size=(100, 34)) as pilot:
                task = asyncio.create_task(
                    console.ask_text_async("Main model: "))
                await _settle(pilot)
                assert isinstance(_modal(app), TextScreen)
                for ch in "gpt-5":
                    await pilot.press(ch)
                await pilot.press("enter")
                assert await asyncio.wait_for(task, 5) == "gpt-5"
                await _settle(pilot)
                assert app._input_q.empty(), "弹窗答案泄漏成用户回合"
                assert console._input_queue == []
        finally:
            console.detach_tui()

    async def test_answer_is_not_written_to_prompt_history(self):
        app = OpenXTui()
        recorder = _Recorder()
        app._history = recorder
        async with app.run_test(size=(100, 34)) as pilot:
            task = asyncio.create_task(app.ask_text("API key"))
            await _settle(pilot)
            for ch in "sk-test":
                await pilot.press(ch)
            await pilot.press("enter")
            assert await asyncio.wait_for(task, 5) == "sk-test"
            await _settle(pilot)
            assert recorder.added == [], "弹窗答案进了 ↑↓ 历史"

    async def test_other_branch_of_ask_user_is_also_clean(self):
        """``ask_user`` 的 "Other" 走同一条 ``ask_text``——同一条泄漏。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            task = asyncio.create_task(app.ask_question(
                "Which?", [{"label": "Alpha"}], multi_select=False))
            await _settle(pilot)
            screen = _modal(app)
            others = [i for i, (_lbl, val) in enumerate(screen._options)
                      if val == _OTHER]
            assert others, "没有 Other 入口"
            for _ in range(others[0]):
                await pilot.press("down")
            await pilot.press("enter")
            await _settle(pilot)
            for ch in "custom answer":
                await pilot.press(ch)
            await pilot.press("enter")
            assert await asyncio.wait_for(task, 5) == "custom answer"
            await _settle(pilot)
            assert app._input_q.empty(), "Other 分支的答案泄漏成用户回合"

    async def test_main_prompt_still_reaches_the_queue(self):
        """过滤只按来源认控件，主输入行的提问照旧进 ``_input_q``。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            for ch in "hi":
                await pilot.press(ch)
            await pilot.press("enter")
            await _settle(pilot)
            assert app._input_q.get_nowait() == "hi"

    async def test_modal_submit_is_stopped_at_the_screen(self):
        """源头也截断：弹窗自己 ``event.stop()``，不指望 App 侧兜底。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            task = asyncio.create_task(app.ask_text("name"))
            await _settle(pilot)
            seen: list[str] = []
            original = app.on_prompt_editor_submitted

            def _spy(event):
                seen.append(event.value)
                return original(event)

            app.on_prompt_editor_submitted = _spy  # type: ignore[method-assign]
            for ch in "abc":
                await pilot.press(ch)
            await pilot.press("enter")
            assert await asyncio.wait_for(task, 5) == "abc"
            await _settle(pilot)
            assert seen == [], "弹窗提交不该冒泡到 App 的输入缝"


# ── 6. 未迁移入口：干净报错（绕过异步入口的绊线）──────────────────


class TestUnmigratedGuards:
    def test_interactive_select_raises_under_tui(self):
        console = _console()
        console._tui = object()          # 只判存在性，不需真 app
        with pytest.raises(TuiInputNeeded) as exc:
            console._interactive_select([("Yes", True)])
        assert "--tui" in str(exc.value)

    def test_paste_aware_input_raises_under_tui(self):
        console = _console()
        console._tui = object()
        with pytest.raises(TuiInputNeeded):
            paste_aware_input(console, "▸ ")

    def test_inline_console_still_selects_normally(self, monkeypatch):
        """无 ``_tui``：守卫不生效，行内选择器照旧（脚本化替身）。

        ``_raw_select`` 只在 tty 上启用（否则退数字菜单），故这里把 stdin
        换成一个只会回答 ``isatty()`` 的假 tty——替身 ``_raw_select`` 不
        读键，永远不会真去碰它。
        """
        console = _console()
        console._raw_select = lambda opts, idx, prompt, **kw: opts[1][1]
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
        assert console._interactive_select([("Yes", True), ("No", False)],
                                           cancel_chars="") is False

    async def test_slash_command_swallows_and_warns(self):
        """斜杠命令里撞到守卫 → 打警告 + 返回 True（会话继续）。"""
        from openx.app.cli.commands import handle_slash_command, register

        warnings: list = []

        @register("tui-guard-probe", description="test only")
        async def _probe(agent, console, args):
            raise TuiInputNeeded("not available in --tui yet")

        console = _console()
        console.print_warning = warnings.append
        result = await handle_slash_command(
            "tui-guard-probe", SimpleNamespace(), console, [])
        assert result is True
        assert warnings and "--tui" in warnings[0]

    async def test_stream_response_warns_instead_of_erroring(self):
        from openx.app.cli.interactive import _stream_response

        class _Boom:
            config = SimpleNamespace(stream=True)
            total_input_tokens = 0
            total_output_tokens = 0
            todos: list = []
            fleet = None
            tools: dict = {}
            tool_executor = SimpleNamespace(
                on_prompt_start=None, on_prompt_end=None)

            async def stream_run(self, content):
                raise TuiInputNeeded("not available in --tui yet")
                yield  # pragma: no cover

        console = _console()
        app = OpenXTui()
        console.attach_tui(app)
        warnings: list = []
        errors: list = []
        console.print_warning = warnings.append
        console.print_error = errors.append
        try:
            async with app.run_test(size=(100, 34)) as pilot:
                await _stream_response(_Boom(), console, "hi")
                await _settle(pilot)
        finally:
            console.detach_tui()
        assert warnings and "--tui" in warnings[0]
        assert not errors, "未迁移入口不该被报成 Error"


# ── 7. 控件级细节 ─────────────────────────────────────────────────


class TestScreenDetails:
    async def test_choice_screen_hint_mentions_escape(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            task = asyncio.create_task(app.ask_plan("p"))
            await _settle(pilot)
            hint = _modal(app).query_one("#modal-hint").visual.plain
            assert "Esc" in hint
            await pilot.press("escape")
            await asyncio.wait_for(task, 5)

    async def test_text_screen_empty_input_is_none(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            task = asyncio.create_task(app.ask_text("Your answer"))
            await _settle(pilot)
            assert isinstance(_modal(app), TextScreen)
            await pilot.press("enter")
            assert await asyncio.wait_for(task, 5) == ""

    async def test_modal_is_removed_after_answering(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            await _answer(app, pilot, app.ask_plan("p"), keys=("enter",))
            await _settle(pilot)
            assert _modal(app) is None
            assert not list(app.query(ChoiceScreen))

    async def test_click_body_keeps_option_list_focus(self):
        """点正文（diff 预览）不得抢走选项表焦点——否则 Enter 不再确认。

        主界面的同类回归在 tests/tui/test_spike.py（TestClickKeepsInputFocus）；
        这里钉弹窗侧：正文滚动容器不可聚焦，点击后 ``Enter`` 照常确认。
        """
        app = OpenXTui()
        async with app.run_test(size=(100, 34)) as pilot:
            task = asyncio.create_task(app.ask_permission("bash", "run tests"))
            await _settle(pilot)
            body = _modal(app).query_one("#modal-body")
            assert body.can_focus is False, "弹窗正文必须不可聚焦"
            await pilot.click(body, offset=(5, 1))
            await pilot.pause()
            options = _modal(app).query_one("#modal-options")
            assert app.focused is options, "点正文不得抢走选项表的焦点"
            await pilot.press("enter")
            assert await asyncio.wait_for(task, 5) == (True, False)


# ── 8. 长内容可滚（选项永不被顶出屏幕）────────────────────────────


_LONG_QUESTION = "这个目录该怎么清理？\n" + "\n".join(
    f"第 {i} 行：需要说明背景与约束条件" for i in range(30)
)


class TestLongContentScrolls:
    """``ask_user`` 的问题是**标题**（没有 body），长问题以前既滚不动、又把
    选项表顶到屏幕外（实测 24 行屏上选项落在 y=37）。现在标题与正文同住
    ``#modal-body``，选项表与提示行在滚动区外面。"""

    async def test_long_question_keeps_options_on_screen(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 24)) as pilot:
            task = asyncio.create_task(app.ask_question(_LONG_QUESTION, [
                {"label": "A"}, {"label": "B"}, {"label": "C"}, {"label": "D"},
            ]))
            await _settle(pilot)
            screen = _modal(app)
            options = screen.query_one("#modal-options")
            hint = screen.query_one("#modal-hint")
            assert options.region.bottom <= app.size.height, (
                f"选项被顶出屏幕（bottom={options.region.bottom}）")
            assert hint.region.bottom <= app.size.height, "提示行被顶出屏幕"
            assert options.size.height > 0 and hint.size.height > 0
            await pilot.press("escape")
            await asyncio.wait_for(task, 5)

    async def test_paging_keys_scroll_the_question(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 24)) as pilot:
            task = asyncio.create_task(app.ask_question(_LONG_QUESTION, [
                {"label": "A"}, {"label": "B"},
            ]))
            await _settle(pilot)
            body = _modal(app).query_one("#modal-body")
            assert body.max_scroll_y > 0, "本用例要真的滚得动"
            await pilot.press("pagedown")
            await pilot.pause()
            down = body.scroll_y
            assert down > 0, "PgDn 必须翻标题+正文"
            await pilot.press("pageup")
            await pilot.pause()
            assert body.scroll_y < down, "PgUp 必须翻回去"
            # 焦点仍在选项表：翻页不该顺手把选择也换了
            assert app.focused is _modal(app).query_one("#modal-options")
            await pilot.press("escape")
            await asyncio.wait_for(task, 5)

    async def test_mouse_wheel_scrolls_the_question(self):
        from textual import events

        app = OpenXTui()
        async with app.run_test(size=(100, 24)) as pilot:
            task = asyncio.create_task(app.ask_question(_LONG_QUESTION, [
                {"label": "A"}, {"label": "B"},
            ]))
            await _settle(pilot)
            body = _modal(app).query_one("#modal-body")
            await pilot._post_mouse_events(
                [events.MouseScrollDown], "#modal-body", offset=(2, 1))
            await pilot.pause()
            assert body.scroll_y > 0, "滚轮必须能滚长问题"
            await pilot.press("escape")
            await asyncio.wait_for(task, 5)

    async def test_hint_mentions_paging_only_when_scrollable(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 24)) as pilot:
            # 短问题：没东西可滚 → 不该提按键
            short = asyncio.create_task(app.ask_question("选哪个？", [
                {"label": "A"}, {"label": "B"},
            ]))
            await _settle(pilot)
            hint = _modal(app).query_one("#modal-hint").visual.plain
            assert "PgUp" not in hint, f"不可滚就别提按键：{hint!r}"
            await pilot.press("escape")
            await asyncio.wait_for(short, 5)

        app = OpenXTui()
        async with app.run_test(size=(100, 24)) as pilot:
            task = asyncio.create_task(app.ask_question(_LONG_QUESTION, [
                {"label": "A"}, {"label": "B"},
            ]))
            await _settle(pilot)
            hint = _modal(app).query_one("#modal-hint").visual.plain
            assert "PgUp/PgDn" in hint, f"可滚时必须告诉用户怎么滚：{hint!r}"
            await pilot.press("escape")
            await asyncio.wait_for(task, 5)

    async def test_short_terminal_shrinks_the_question_not_the_options(self):
        """矮终端（16 行）：让问题区收缩，选项与提示行必须还在屏幕内。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 16)) as pilot:
            task = asyncio.create_task(app.ask_question(_LONG_QUESTION, [
                {"label": "A"}, {"label": "B"}, {"label": "C"}, {"label": "D"},
            ]))
            await _settle(pilot)
            screen = _modal(app)
            body = screen.query_one("#modal-body")
            assert body.size.height >= 3, "问题区至少要看得见几行"
            assert screen.query_one("#modal-options").region.bottom <= 16
            assert screen.query_one("#modal-hint").region.bottom <= 16
            await pilot.press("escape")
            await asyncio.wait_for(task, 5)
