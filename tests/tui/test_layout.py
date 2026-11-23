"""全屏界面的**排版**：行内那套版面在全屏里的落点。

行内界面（``--inline``）的排版是既有的定稿：用户横幅色块 → 正文 → 计划 deck
→ 转帧行 → 4 行输入框（顶线 / ``❯`` 输入 / 底线 / `auto · N in · N out`）→
Agents deck，所有左沿对齐列 0，缩进只由共用行格式自带、段间恒隔 1 空行。

全屏这边要做的是"同一套版面、换执行手段"：

| 行内的手段 | 全屏的手段 | 本文件钉的 |
|---|---|---|
| ``print_sent_message`` 的 Rich Table | ``UserMessage`` 控件 | 挂的是横幅控件、宽度跟 app 走、方括号按字面显示 |
| 框的第 4 行（``_status_text``） | ``PromptStatus`` + ``ui/_helpers.status_text`` | 同源、跟 ``console.mode`` 变 |
| 打印空行做间距 | CSS margin | 空白 sink 条目被丢弃、条目的节距来自样式 |
| 各处自算 spinner 帧 | ``ui/_style.spin_glyph`` | 状态行取的是共享时钟 |
| 硬编码 ``monokai`` | ``config.syntax_theme`` | app 属性 + Markdown 主题 |

textual 缺失时整文件 skip（默认路径不该因可选依赖而红）。
"""

from __future__ import annotations

import pytest

pytest.importorskip("textual", reason="TUI 依赖 textual")

from rich.markdown import Markdown  # noqa: E402

from openx.config import OpenXConfig  # noqa: E402
from openx.tui import blocks as blocks_mod  # noqa: E402
from openx.tui.app import OpenXTui, RichEntry, _is_blank  # noqa: E402
from openx.tui.blocks import StatusLine, UserMessage, markdown_answer  # noqa: E402
from openx.tui.prompt import PromptStatus  # noqa: E402
from openx.ui._helpers import status_text  # noqa: E402
from openx.ui.console import Console  # noqa: E402


def _console(mode: str = "auto", tokens_in: int = 0,
             tokens_out: int = 0) -> Console:
    console = Console(config=OpenXConfig(workspace="/tmp"))
    console.mode = mode
    console._input_tokens_view = tokens_in
    console._output_tokens_view = tokens_out
    return console


# ── 1. 用户横幅：宽度归布局、配色与字形同源 ────────────────────────


class TestUserBanner:
    async def test_console_banner_becomes_a_widget_not_a_table(self):
        """``print_sent_message`` 在 TUI 下挂 ``UserMessage``：

        行内那条路把 Rich ``Table`` 的宽度写死成 ``Console._terminal_width``
        （真终端列数），全屏界面里它与 app 宽度无关——色块会按旧宽铺开再被
        裁。所以这里断言的是"走了另一条路"：控件、宽度跟 app 走、正文原样。
        """
        console = _console()
        app = OpenXTui()
        async with app.run_test(size=(80, 24)) as pilot:
            console.attach_tui(app)
            console.print_sent_message("hi there")
            await pilot.pause()
            await pilot.pause()

            banners = list(app.query(UserMessage))
            assert len(banners) == 1, "横幅必须是控件，不是 sink 里的一张表"
            # 色块通栏（含 padding）：宽度归布局算，不归 Console 的旧终端宽
            assert banners[0].outer_size.width == app.size.width
            assert "❯" in banners[0].visual.plain
            assert "hi there" in banners[0].visual.plain

    async def test_banner_renders_brackets_literally(self):
        """用户输入可含 ``[x]``——字面展示，不得抛 MarkupError / 误解析样式。"""
        app = OpenXTui()
        async with app.run_test(size=(80, 24)) as pilot:
            app.print_sent_message("[x] done [bold]")
            await pilot.pause()
            banner = app.query_one(UserMessage)
            assert "[x] done [bold]" in banner.visual.plain

    async def test_banner_styling_comes_from_the_shared_constants(self):
        """色值只有 ``ui/_style.py`` 一处来源（横幅的 CSS 是插值出来的）。"""
        from openx.ui._style import USER_BANNER_BG

        assert USER_BANNER_BG in UserMessage.DEFAULT_CSS


# ── 2. 输入框第 4 行：与行内同一个函数、跟模式与计数走 ──────────────


class TestPromptStatus:
    async def test_status_row_matches_the_inline_helper(self):
        """行文本 == ``ui/_helpers.status_text``（行内框第 4 行的同一个函数）。"""
        app = OpenXTui()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            status = app.query_one("#prompt-status", PromptStatus)
            assert status.visual.plain == status_text("auto", 0, 0).plain

    async def test_status_row_follows_console_mode_and_tokens(self):
        console = _console(mode="plan", tokens_in=1200, tokens_out=3456)
        app = OpenXTui()
        async with app.run_test(size=(80, 24)) as pilot:
            console.attach_tui(app)
            app.refresh_prompt_status()
            await pilot.pause()
            status = app.query_one("#prompt-status", PromptStatus)
            assert status.mode == "plan"
            assert status.status_values() == (1200, 3456)
            text = status.visual.plain
            assert "plan" in text and "1.2k in" in text and "3.5k out" in text

            console.mode = "auto"          # /plan 之后就地切模式
            app.refresh_prompt_status()
            await pilot.pause()
            assert "auto" in app.query_one("#prompt-status", PromptStatus).visual.plain

    async def test_unchanged_status_does_not_rewrite_the_widget(self):
        """5Hz tick 下大部分帧内容相同——按签名去重，别每 200ms 触发一次重排。"""
        app = OpenXTui()
        async with app.run_test(size=(80, 24)) as pilot:
            status = app.query_one("#prompt-status", PromptStatus)
            await pilot.pause()
            assert status.set_status("auto", 0, 0) is False
            assert status.set_status("auto", 0, 1) is True


# ── 3. 节距归 CSS：空白 sink 条目不再变成空控件 ─────────────────────


class TestSpacingIsLayoutNotPrints:
    async def test_blank_sink_items_are_dropped(self):
        console = _console()
        app = OpenXTui()
        async with app.run_test(size=(80, 24)) as pilot:
            console.attach_tui(app)
            console._console.print()                  # 行内用它插空行
            console.print_info("real")
            await pilot.pause()
            await pilot.pause()
            entries = list(app.query(RichEntry))
            assert len(entries) == 1, "空行不该挂成控件——节距是 margin 的事"
            assert "real" in str(entries[0].source)

    def test_is_blank_only_targets_standalone_empty_lines(self):
        from rich.console import Group
        from rich.text import Text

        assert _is_blank("") is True
        assert _is_blank("   \n") is True
        assert _is_blank(Text("")) is True
        assert _is_blank(Text("  ")) is True
        assert _is_blank("x") is False
        assert _is_blank(Text("x")) is False
        # 复合 renderable 一律保留：它们内部的空行是内容的一部分
        assert _is_blank(Group(Text(""))) is False
        assert _is_blank(Markdown("")) is False

    async def test_entries_get_their_gap_from_css(self):
        """条目之间恒隔 1 空行 —— 与行内每个 chunk 头部拼一个空 Text 同效。"""
        app = OpenXTui()
        async with app.run_test(size=(80, 24)) as pilot:
            app.write("first")
            app.write("second")
            await pilot.pause()
            for entry in list(app.query(RichEntry)):
                assert entry.styles.margin.bottom == 1


# ── 4. 转帧：共享时钟 + 空闲不占行 ─────────────────────────────────


class TestStatusLine:
    async def test_glyph_comes_from_the_shared_clock(self, monkeypatch):
        """状态行、Plan 面板的进行中项、Agents 的运行中行必须同相。"""
        monkeypatch.setattr(blocks_mod, "spin_glyph", lambda: "✻")
        app = OpenXTui()
        async with app.run_test(size=(80, 24)) as pilot:
            app.set_busy("Thinking…")
            await pilot.pause()
            text = app.query_one("#spinner", StatusLine).visual.plain
            assert "✻ Thinking…" in text
            assert "esc to interrupt" in text   # 能力必须可见（行内同款）

    async def test_idle_status_line_takes_no_row(self):
        app = OpenXTui()
        async with app.run_test(size=(80, 24)) as pilot:
            line = app.query_one("#spinner", StatusLine)
            await pilot.pause()
            assert line.display is False, "空闲时状态行连 1 行都不占"

            app.set_busy("Answering…")
            await pilot.pause()
            assert line.display is True

            app.set_busy(None)
            await pilot.pause()
            assert line.display is False
            assert line.visual.plain.strip() == ""

    async def test_collapsed_status_line_keeps_the_clock(self):
        """让位给 Plan 头行：这一行不占视口，但标签与计时照旧维护。

        头行括号里的文字（``ui/_deck.status_paren``）是从 :attr:`busy_state`
        读的——折叠不是"没有状态"，只是"换个地方讲"；耗时要接着走，展开时
        不能从一个错的起点重新计时。
        """
        app = OpenXTui()
        async with app.run_test(size=(80, 24)) as pilot:
            line = app.query_one("#spinner", StatusLine)
            app.set_busy("Thinking…")
            await pilot.pause()
            first = line.busy_state
            assert first is not None and first[0] == "Thinking…"

            assert line.set_collapsed(True) is True
            await pilot.pause()
            assert line.display is False
            assert line.busy_state is not None      # 状态仍在，只是不画
            assert line.set_collapsed(True) is False, "幂等：无变化就不刷新"

            label, elapsed = line.busy_state
            assert label == "Thinking…" and elapsed >= first[1]

            assert line.set_collapsed(False) is True
            await pilot.pause()
            assert line.display is True
            assert "Thinking…" in line.visual.plain

    async def test_collapsed_line_stays_hidden_while_idle(self):
        """折叠与空闲是两件事：折叠态收到 ``None`` 后复位仍不显示。"""
        app = OpenXTui()
        async with app.run_test(size=(80, 24)) as pilot:
            line = app.query_one("#spinner", StatusLine)
            line.set_collapsed(True)
            app.set_busy(None)
            await pilot.pause()
            assert line.set_collapsed(False) is True
            await pilot.pause()
            assert line.display is False, "没有回合在跑，复位也不该冒出一行"


# ── 5. 代码高亮主题：与行内/Web 同源 ───────────────────────────────


class TestSyntaxTheme:
    def test_markdown_answer_takes_a_theme(self):
        md = markdown_answer("```python\nx = 1\n```", theme="github-dark")
        assert isinstance(md, Markdown)
        assert md.code_theme == "github-dark"
        # 默认值保住"直接构造"的调用点
        assert markdown_answer("x").code_theme == "monokai"

    async def test_app_reads_the_configured_theme(self):
        config = OpenXConfig(workspace="/tmp")
        config.syntax_theme = "dracula"
        console = Console(config=config)
        app = OpenXTui()
        async with app.run_test(size=(80, 24)) as pilot:
            console.attach_tui(app)
            await pilot.pause()
            assert app.syntax_theme == "dracula"

    async def test_theme_falls_back_without_a_console(self):
        app = OpenXTui()
        async with app.run_test(size=(80, 24)):
            assert app.syntax_theme == "monokai"
