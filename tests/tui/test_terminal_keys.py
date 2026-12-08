"""终端键协议裁剪：输入法（中文/日文/韩文）能往输入行送字的前提。

两层：

1. **纯函数**（``openx/tui/driver.py`` 的 ``sanitize`` / ``mode``）——把
   Textual 推向终端的 ``\\x1b[>25u`` 裁成 ``\\x1b[>1u``。这是"中文敲不进去"
   的根因所在：flag 8 把裸文本改道 ``CSI-u``，只实现了一半协议的终端于是
   没有承载 IME 上屏文本的位置。裁剪必须是**无损**的——只动 push 序列，
   pop / SGR / 鼠标 / 括号粘贴一律原样透传，否则界面会花。
2. **键仍在**（``run_test``）——裁到 flag 1 之后，``Shift+Enter`` 这条唯一
   依赖扩展键协议的绑定照样可达；CJK 键入、退格、软折行照旧。

``OPENX_TUI_KEYS=all`` 让上游行为原样回来（逃生门在另一个方向）；``off``
是最后的保守档，代价是 ``Shift+Enter``（``Ctrl+J``/``Alt+Enter`` 仍在）。
"""

from __future__ import annotations

import sys

import pytest

pytest.importorskip("textual", reason="TUI 依赖 textual")

from openx.tui import driver as drv  # noqa: E402

POSIX = sys.platform != "win32"


# ── 1. sanitize：只动 push，别的一律不碰 ────────────────────────────


class TestSanitize:
    def test_upstream_push_is_reduced_to_disambiguation(self):
        """``flag 25`` = 消歧义 + 全部键 CSI-u + 关联文本 → 只要消歧义。"""
        assert drv.sanitize("\x1b[>25u", "disambiguate") == "\x1b[>1u"

    def test_already_minimal_push_is_unchanged(self):
        assert drv.sanitize("\x1b[>1u", "disambiguate") == "\x1b[>1u"

    def test_sub_parameters_survive(self):
        assert drv.sanitize("\x1b[>25;1u", "disambiguate") == "\x1b[>1;1u"

    def test_all_mode_is_upstream_verbatim(self):
        assert drv.sanitize("\x1b[>25u", "all") == "\x1b[>25u"

    def test_off_mode_never_pushes(self):
        """``off`` = 不推任何 flag：终端保持默认键报方式。"""
        assert drv.sanitize("\x1b[>25u", "off") == ""

    @pytest.mark.parametrize(
        "sequence",
        [
            "\x1b[<u",          # pop（与 push 成对，收尾用）
            "\x1b[=1u",         # set 形式（行内 ptk 编辑器写的那条）
            "\x1b[>4;2m",       # modifyOtherKeys（结尾 m，不是 u）
            "\x1b[?2004h",      # 括号粘贴开
            "\x1b[?2004l",      # 括号粘贴关
            "\x1b[<0;10;5M",    # SGR 鼠标按下
            "\x1b[1;31m",       # SGR 颜色
            "\x1b[6n",          # CPR 查询
            "❯ 你好，世界",      # 裸文本（含 CJK）
        ],
    )
    def test_other_sequences_pass_through(self, sequence):
        assert drv.sanitize(sequence, "disambiguate") == sequence

    def test_multiple_pushes_in_one_chunk(self):
        chunk = "a\x1b[>25ub\x1b[>25u"
        assert drv.sanitize(chunk, "disambiguate") == "a\x1b[>1ub\x1b[>1u"

    def test_chunk_without_push_marker_is_returned_as_is(self):
        """真实写屏的绝大多数帧里没有 ``>``：必须走快路径且零改动。"""
        frame = "\x1b[2J\x1b[H❯ hi\x1b[?25l"
        assert drv.sanitize(frame, "disambiguate") is frame

    def test_default_mode_is_disambiguate(self, monkeypatch):
        monkeypatch.delenv("OPENX_TUI_KEYS", raising=False)
        assert drv.mode() == "disambiguate"
        assert drv.sanitize("\x1b[>25u") == "\x1b[>1u"


class TestMode:
    @pytest.mark.parametrize("value", ["all", "off", "disambiguate"])
    def test_valid_values(self, monkeypatch, value):
        monkeypatch.setenv("OPENX_TUI_KEYS", value)
        assert drv.mode() == value

    @pytest.mark.parametrize("value", ["", "  ", "bogus", "1", "disambiguation"])
    def test_unknown_falls_back_to_default(self, monkeypatch, value):
        monkeypatch.setenv("OPENX_TUI_KEYS", value)
        assert drv.mode() == "disambiguate"

    def test_case_and_whitespace_tolerated(self, monkeypatch):
        monkeypatch.setenv("OPENX_TUI_KEYS", "  OFF ")
        assert drv.mode() == "off"


# ── 2. 驱动类：生成、写屏裁剪、平台选择 ──────────────────────────────


class _RecordingBase:
    """``_make_driver`` 的假基类：只记下真正落到终端的那串字节。"""

    def __init__(self) -> None:
        self.written: list[str] = []

    def write(self, data: str) -> None:
        self.written.append(data)


class TestDriverWrite:
    def test_write_filters_pushes_and_forwards_everything_else(self, monkeypatch):
        monkeypatch.setattr(drv, "mode", lambda: "disambiguate")
        cls = drv._make_driver(_RecordingBase)
        instance = cls()
        instance.write("\x1b[>25u")
        instance.write("❯ 你好")
        assert instance.written == ["\x1b[>1u", "❯ 你好"]

    def test_write_without_push_marker_is_untouched(self, monkeypatch):
        monkeypatch.setattr(drv, "mode", lambda: "disambiguate")
        cls = drv._make_driver(_RecordingBase)
        instance = cls()
        frame = "\x1b[2J\x1b[H❯ hi"
        instance.write(frame)
        assert instance.written == [frame]


class TestDriverClass:
    @pytest.mark.skipif(not POSIX, reason="win32 走框架自选驱动")
    def test_posix_returns_linux_subclass(self):
        from textual.drivers.linux_driver import LinuxDriver

        cls = drv.driver_class()
        assert cls is not None
        assert issubclass(cls, LinuxDriver)
        assert cls.__name__ == "OpenXTerminalDriver"

    def test_windows_defers_to_framework(self, monkeypatch):
        """win32 驱动不发这套序列；它的 IME 缺陷是上游另一个过滤器。"""
        monkeypatch.setattr(sys, "platform", "win32")
        assert drv.driver_class() is None

    @pytest.mark.skipif(not POSIX, reason="仅 posix 装配驱动")
    def test_app_uses_it_without_breaking_headless_tests(self):
        """``run_test`` 强制 HeadlessDriver，所以装配它不影响测试。"""
        from openx.tui.app import OpenXTui

        app = OpenXTui()
        assert app.driver_class is drv.driver_class()


# ── 3. 裁到 flag 1 之后，键位仍可达 ────────────────────────────────


class TestKeysSurviveReduction:
    async def test_extension_key_newline_still_reachable(self):
        """``Shift+Enter``：唯一依赖扩展键协议的绑定，flag 1 就该给到。"""
        from openx.tui.app import OpenXTui
        from openx.tui.prompt import PromptEditor

        app = OpenXTui()
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.query_one("#prompt", PromptEditor)
            await pilot.press("a", "b")
            await pilot.press("shift+enter")
            await pilot.press("c", "d")
            await pilot.pause()
            assert editor.value == "ab\ncd"

    async def test_cjk_typing_lands_verbatim(self):
        from openx.tui.app import OpenXTui
        from openx.tui.prompt import PromptEditor

        app = OpenXTui()
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.query_one("#prompt", PromptEditor)
            for char in "你好世界":
                await pilot.press(char)
            await pilot.pause()
            assert editor.value == "你好世界"
            assert editor.cursor_location == (0, 4)

    async def test_chinese_message_submits_intact(self):
        from openx.tui.app import OpenXTui
        from openx.tui.prompt import PromptEditor

        app = OpenXTui()
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.query_one("#prompt", PromptEditor)
            for char in "第一行":
                await pilot.press(char)
            await pilot.press("enter")
            await pilot.pause()
            assert await app.ask() == "第一行"
            await pilot.pause()
            assert editor.value == ""
