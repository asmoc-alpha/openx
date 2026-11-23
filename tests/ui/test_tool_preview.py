"""权限审批正文（``ui/_tool_preview``）回归测试。

覆盖三层：

1. **格式源**：各工具的映射（shell 命令 / 文件路径 / grep 参数 / MCP / 插件
   工具 / 未知工具回退），以及两条纪律——不长成裸 JSON、行数与单值有界；
2. **拆分约定**：``· `` 前缀把正文分成「主体 / 元信息」两段，``split_preview``
   与 ``format_tool_preview`` 往返一致（三个界面都靠这条约定上样式）；
3. **渲染接线**：``preview_text`` 给主体上亮色、元信息 dim；流式嵌板只上屏
   主体一行 + 元信息两行（视口预算的地皮有限）；TUI 模态正文保留命令原文。

风格：pytest-asyncio auto、手写 Fake、禁 unittest.mock。
"""

from __future__ import annotations

from rich.console import Console as RichConsole
from rich.text import Text

from openx.services.streaming import StreamingService
from openx.tui.modals import permission_body
from openx.ui._components.dialogs import DialogsMixin
from openx.ui._tool_preview import (
    MAX_PREVIEW_LINES,
    MAX_VALUE_CHARS,
    META_PREFIX,
    format_tool_preview,
    preview_text,
    split_preview,
)


def _text(tool: str, args: dict) -> str:
    return format_tool_preview(tool, args).text()


# ── 1. 各工具的映射 ─────────────────────────────────────────────


class TestFormatToolPreview:
    def test_shell_shows_the_command_verbatim(self):
        """审批者要看的就是这条命令本身——不压空白、不转义。"""
        details = _text("shell", {"command": "npm run build\nnpm test"})
        assert details.splitlines() == ["$ npm run build", "  npm test"]

    def test_shell_meta_is_disambiguation_only(self):
        details = _text(
            "shell", {"command": "pytest -q", "cwd": "openx/", "timeout": 120}
        )
        assert details.splitlines()[0] == "$ pytest -q"
        assert f"{META_PREFIX}cwd: openx/" in details
        assert f"{META_PREFIX}timeout: 120s" in details

    def test_shell_background_flag(self):
        assert "run in background" in _text(
            "shell", {"command": "npm run dev", "run_in_background": True}
        )

    def test_write_file_is_a_path_plus_size(self):
        details = _text("write_file", {"file_path": "src/a.py", "content": "x\ny\n"})
        assert details.splitlines()[0] == "src/a.py"
        assert "2 lines" in details and "4 chars" in details

    def test_edit_file_shows_old_and_new_first_lines(self):
        rows = _text(
            "edit_file",
            {"file_path": "a.py", "old_text": "world", "new_text": "universe\nmore"},
        ).splitlines()
        assert rows[:3] == ["a.py", "- world", "+ universe"]

    def test_read_file_line_range(self):
        details = _text("read_file", {"file_path": "a.py", "start_line": 10, "end_line": 20})
        assert details.splitlines()[0] == "a.py"
        assert "lines 10–20" in details

    def test_grep_lists_only_non_default_meta(self):
        details = _text(
            "grep",
            {"pattern": "TODO", "path": "openx", "include": "*.py",
             "case_sensitive": False, "output_mode": "files_with_matches"},
        )
        assert details.splitlines()[0] == "TODO"
        assert "path: openx" in details and "include: *.py" in details
        assert "case-insensitive" in details
        assert "mode: files_with_matches" in details
        # 默认值不上屏（噪音）
        assert "regex" not in details
        assert "context:" not in details

    def test_web_fetch_and_search(self):
        assert _text("web_fetch", {"url": "https://x.dev/a"}).splitlines()[0] == \
            "https://x.dev/a"
        search = _text(
            "web_search", {"query": "pytest asyncio", "queries": ["a", "b"]}
        )
        assert search.splitlines()[0] == "pytest asyncio"
        assert "+2 query variants" in search

    def test_mcp_tool_is_remote_name_plus_server(self):
        rows = _text(
            "mcp__github__create_issue", {"title": "bug", "body": "boom"}
        ).splitlines()
        assert rows[0] == "MCP · create_issue"
        assert f"{META_PREFIX}server: github" in rows
        assert f"{META_PREFIX}title: bug" in rows

    def test_plugin_tools_lead_with_the_name(self):
        assert _text("load_plugin", {"name": "auto-greet"}).splitlines()[0] == "auto-greet"
        line = _text("plugin_manager",
                     {"action": "install", "target": "/tmp/p"}).splitlines()[0]
        assert line == "install"

    def test_todo_write_summarises_the_list(self):
        details = _text("todo_write", {"todos": [
            {"content": "fix bug", "status": "in_progress"},
            {"content": "ship it", "status": "pending"},
        ]})
        assert details.splitlines()[0] == "2 items"
        assert "● fix bug" in details and "○ ship it" in details

    def test_unknown_tool_falls_back_to_key_value_lines(self):
        """第三方插件工具：每参数一行——仍然可读，绝不回落到裸 JSON。"""
        assert _text("greet", {"name": "Ada", "shout": True}) == (
            "name: Ada\n· shout: true"
        )

    def test_empty_args_render_nothing(self):
        assert _text("shell", {}) == ""
        assert format_tool_preview("shell", None).lines() == ()

    def test_never_looks_like_json(self):
        payloads = [
            ("shell", {"command": "ls", "timeout": 5}),
            ("write_file", {"file_path": "a.py", "content": "x"}),
            ("read_file", {"file_path": "a.py"}),
            ("grep", {"pattern": "x", "path": "y"}),
            ("mcp__s__t", {"a": 1}),
            ("brand_new_tool", {"a": 1, "b": [1, 2]}),
        ]
        for tool, args in payloads:
            details = _text(tool, args)
            assert not details.startswith("{"), details
            assert '":' not in details, details

    def test_bounded_rows_and_values(self):
        big = format_tool_preview(
            "brand_new_tool", {f"k{i}": "x" * 500 for i in range(30)}
        )
        rows = big.lines()
        assert len(rows) <= MAX_PREVIEW_LINES
        assert rows[-1].startswith(META_PREFIX) and "more" in rows[-1]
        assert max(len(r) for r in rows) <= MAX_VALUE_CHARS + 8

    def test_long_shell_command_is_truncated_per_line(self):
        rows = format_tool_preview(
            "shell", {"command": "x" * 500 + "\necho hi"}
        ).primary
        assert len(rows) == 2
        assert rows[0].endswith("…") and rows[0].startswith("$ ")
        assert rows[1] == "  echo hi"

    def test_formatting_never_raises_on_weird_values(self):
        """参数是模型生成的：嵌套字典 / 自定义不可序列化对象都不许炸。"""
        class Weird:
            def __repr__(self) -> str:
                return "<weird>"

        assert "weird" in _text("brand_new_tool", {"x": Weird()})
        assert "nested" in _text("brand_new_tool", {"x": {"nested": 1}})


# ── 2. 主体 / 元信息的拆分约定 ───────────────────────────────────


class TestSplitPreview:
    def test_roundtrip_with_format_tool_preview(self):
        preview = format_tool_preview("shell", {"command": "make test", "cwd": "x"})
        primary, meta = split_preview(preview.text())
        assert primary == list(preview.primary)
        assert meta == list(preview.meta)

    def test_meta_prefix_is_the_only_marker(self):
        primary, meta = split_preview("$ ls\n· cwd: /repo\nplain line")
        assert primary == ["$ ls", "plain line"]
        assert meta == ["cwd: /repo"]

    def test_empty(self):
        assert split_preview("") == ([], [])


# ── 3. 渲染接线 ─────────────────────────────────────────────────


class TestPreviewText:
    def test_primary_is_bright_meta_is_dim(self):
        rendered = preview_text("$ npm test\n· cwd: openx")
        assert rendered.plain.splitlines() == ["$ npm test", "· cwd: openx"]
        styles = [str(span.style) for span in rendered.spans]
        assert "bold white" in styles and "dim" in styles

    def test_empty_details_render_empty(self):
        assert preview_text("").plain == ""


class TestPermissionSurfaces:
    def _service(self) -> StreamingService:
        """最小 console 替身（同 tests/orchestration/test_fleet_view 的 Harness）。"""
        from types import SimpleNamespace

        rc = RichConsole(width=80, height=24, force_terminal=True)
        console = SimpleNamespace(
            _console=rc,
            _input_queue=[],
            _frame_on_screen=False,
            _input_capture=None,
            _frame_renderable=lambda i, o: Text("FRAME"),
        )
        return StreamingService(console, input_tokens=0)

    def test_streaming_panel_shows_headline_plus_meta(self):
        """流式嵌板：主体一行亮字 + 元信息两行 dim，不再是压扁的 JSON。"""
        svc = self._service()
        svc._permission = {
            "tool_name": "shell",
            "reason": "Executing shell commands",
            "details": _text(
                "shell",
                {"command": "npm test", "cwd": "openx", "timeout": 60,
                 "run_in_background": True},
            ),
            "diff": None,
            "options": [("Yes, allow once", (True, False))],
            "selected": 0,
            "future": None,
        }
        group, height = svc._permission_renderable()
        plain = [line.plain for line in group.renderables]
        assert height == len(plain) == 7  # 问题 + 主体 + 2 元信息 + "+1 more" + 选项 + 提示
        assert "Allow shell" in plain[0]
        assert plain[1].strip() == "$ npm test"
        assert "cwd: openx" in plain[2]
        assert "timeout: 60s" in plain[3]
        assert "+1 more" in plain[4]  # 第 3 条元信息折成一行，绝不无限长高
        assert "Yes, allow once" in plain[5]
        # 面板正文里绝不出现 JSON 参数的痕迹
        assert '"command"' not in "\n".join(plain)

    def test_streaming_panel_without_details_is_unchanged(self):
        svc = self._service()
        svc._permission = {
            "tool_name": "shell", "reason": "run", "details": "",
            "diff": None, "options": [("Yes, allow once", (True, False))],
            "selected": 0, "future": None,
        }
        group, height = svc._permission_renderable()
        plain = [line.plain for line in group.renderables]
        assert height == len(plain) == 3  # 问题行 + 选项 + 按键提示
        assert plain[1].strip() == "❯ Yes, allow once"  # 无预览行插进来

    def test_tui_modal_body_keeps_the_command_readable(self):
        body = permission_body(
            "Executing shell commands", _text("shell", {"command": "npm test"}),
            None, "monokai",
        )
        rendered = RichConsole(width=80).render(body)  # 不抛错
        text = "\n".join(
            seg.text for seg in rendered if hasattr(seg, "text")
        )
        assert "npm test" in text
        assert "$ " in text


class TestInlineDialogSurface:
    """行内（非流式、非 TUI）弹窗：正文框里也必须是可读预览，不是 JSON。"""

    class _Dialog(DialogsMixin):
        def __init__(self, buffer):
            self._console = RichConsole(
                file=buffer, width=80, force_terminal=False
            )

        def _interactive_select(self, options, default_index=0, prompt="", **_):
            return options[default_index][1]

    async def test_details_panel_renders_preview(self):
        import io

        buf = io.StringIO()
        dialog = self._Dialog(buf)
        approved, remember = await dialog.ask_permission(
            "shell", "Executing shell commands",
            _text("shell", {"command": "npm test", "cwd": "openx/"}),
            args_summary="npm test",
        )
        assert (approved, remember) == (True, False)
        out = buf.getvalue()
        assert "Allow shell?" in out
        assert "$ npm test" in out and "cwd: openx/" in out
        assert '"command"' not in out
        assert "shell" in out  # 框标题即工具名（不再是泛泛的 "Details"）
        assert "Details" not in out
