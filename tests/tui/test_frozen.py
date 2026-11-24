"""转录封顶：旧回合冻结成静态块（``openx/tui/frozen.py``）。

要钉住的不是"实现长什么样"，而是三件事：

1. **成本有界**——Textual 每次滚动会把整棵控件树重排一遍（实测数据见
   ``frozen.py`` 的模块 docstring），转录里的 widget 数不封顶就是"聊得越久
   越卡"。这里断言的是**控件数**（确定性），不是耗时（CI 上会抖）。
2. **内容不丢**——冻结是换成 Rich 行，不是删掉：旧的答案/工具输出/横幅都还
   在，滚得回去。
3. **看得见的东西一字不差**——冻结前后整屏逐行比对（含折行正文、展开态、
   彩色 diff、通栏横幅）。这条最值钱：它抓过"``Text.pad_left`` 只缩进首行、
   折行续行顶到左沿"那类只差一列的错位。
"""

from __future__ import annotations

import pytest

pytest.importorskip("textual", reason="--tui 依赖 textual")

from openx.tui.app import OpenXTui                                   # noqa: E402
from openx.tui.blocks import (                                      # noqa: E402
    GroupRecord,
    ThinkingBlock,
    ToolBlock,
    ToolGroupBlock,
    UserMessage,
    markdown_answer,
)
from openx.tui.frozen import FrozenChunk, FrozenEntry                # noqa: E402


# ── 夹具 ──────────────────────────────────────────────────────────


def _screen(app) -> list[str]:
    """整屏文本（每行 rstrip，便于逐行比对）。"""
    return [strip.text.rstrip() for strip in app.screen._compositor.render_strips()]


def _widgets(app) -> int:
    return len(list(app.query("*")))


async def _turn(app, pilot, text: str = "user") -> None:
    """一个完整回合：横幅 + 答案 + 推理 + 可聚合工具串 + 文本操作块。"""
    app.print_sent_message(text)
    app.write(markdown_answer(f"## 回答 {text}\n\n正文一段。\n\n- 要点 A"))
    thinking = ThinkingBlock()
    app.write_widget(thinking)
    thinking.feed("推理第一行\n推理第二行")
    thinking.freeze(3.2)
    first = ToolBlock("read_file", "a.py")
    app.write_widget(first)
    first.set_result("line1\nline2")
    group = ToolGroupBlock([
        GroupRecord("grep", "p=x", "hit1"),
        GroupRecord("grep", "p=y", "hit2"),
    ])
    app.write_widget(group)
    edit = ToolBlock("edit_file", "b.py", diff=("b.py", "old\nline\n", "new\nline\n"))
    app.write_widget(edit)
    edit.set_result("Replaced 1 occurrence")
    app.write("  plain note line")
    await pilot.pause()


def _force_freeze(app, *, chunk: int = 50) -> None:
    """把"该不该冻"的阈值压到必然触发，并宣告所有内容都已结束。"""
    app._freeze_upto = 10 ** 9
    app.FREEZE_SOFT_LIMIT = 1
    app.FREEZE_TARGET = 0
    app.FREEZE_CHUNK = chunk
    app._maybe_freeze()


# ── 1. 成本有界 ───────────────────────────────────────────────────


class TestBoundedWidgetCount:
    async def test_long_session_stops_growing(self):
        """60 回合后控件数封顶——不封顶就是每回合 +18 个（含横幅）。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            for i in range(60):
                app.print_sent_message(f"round {i}")
                app.write(markdown_answer("# a\n\n" + "文本" * 40))
                thinking = ThinkingBlock()
                app.write_widget(thinking)
                thinking.feed("思考")
                thinking.freeze(1.0)
                for _ in range(3):
                    tool = ToolBlock("read_file", "x")
                    app.write_widget(tool)
                    tool.set_result("out\n" * 3)
                await pilot.pause()
            transcript = app._transcript
            assert list(app.query(FrozenChunk)), "长会话必须产生冻结块"
            assert len(transcript.children) <= app.FREEZE_SOFT_LIMIT + 10, (
                f"活控件必须封顶（{len(transcript.children)}）")
            assert _widgets(app) < 700, f"控件总数必须收敛（{_widgets(app)}）"

    async def test_freezing_does_not_run_mid_turn(self):
        """回合进行中不冻：正在长的块归 ``StreamView`` 所有，抽走它等于废掉流式。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            app._stream_active = True          # 模拟"一回合还没结束"
            app.FREEZE_SOFT_LIMIT = 1
            app.FREEZE_TARGET = 0
            await _turn(app, pilot)
            app._drain()                        # 水位线不前进 → 一个块都不该冻
            await pilot.pause()
            assert not list(app.query(FrozenChunk)), "回合进行中不得冻结"
            assert list(app.query(ThinkingBlock)), "活块必须还在"

    async def test_frozen_chunk_counts_as_one_widget(self):
        """N 个控件 → 1 个冻结块：封顶靠的就是这个换算。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            await _turn(app, pilot)
            before = len(app._transcript.children)
            assert before >= 5, "本用例要有可冻的内容"
            _force_freeze(app, chunk=50)
            await pilot.pause()
            chunks = list(app.query(FrozenChunk))
            assert len(chunks) == 1
            assert len(app._transcript.children) == 1, "整回合应折成一个块"
            assert len(chunks[0].entries) == before


# ── 2. 内容不丢 ───────────────────────────────────────────────────


class TestContentSurvives:
    async def test_old_turn_text_is_still_readable(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            await _turn(app, pilot, "第一回合的关键字")
            # 用户点开过工具块 → 冻结后正文照样看得见（折叠态是**跟着走**的；
            # 折着的块不画正文，与冻结前一致，所以这里逐类展开）
            for block in app.query(ToolBlock):
                block.collapsed = False
            for group in app.query(ToolGroupBlock):
                group.collapsed = False
            await pilot.pause()
            _force_freeze(app)
            await pilot.pause()
            chunk = list(app.query(FrozenChunk))[0]
            text = chunk.plain_text()
            assert "第一回合的关键字" in text, "横幅文本不得丢"
            assert "回答 第一回合的关键字" in text, "答案正文不得丢"
            assert "line1" in text and "hit1" in text, "工具输出不得丢"

    async def test_collapsed_blocks_keep_their_body_when_frozen(self):
        """折叠块冻结后**没展开也要留着正文**：再展开时不能是空的。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            await _turn(app, pilot, "q")
            tool = list(app.query(ToolBlock))[1]      # edit_file（默认展开）
            tool.collapsed = True
            await pilot.pause()
            _force_freeze(app)
            await pilot.pause()
            chunk = list(app.query(FrozenChunk))[0]
            frozen_tools = [e for e in chunk.entries if e.kind == "tool"]
            assert frozen_tools, "工具块应被冻结"
            assert all(e.collapsed for e in frozen_tools)
            assert any("line1" in row.plain for e in frozen_tools for row in e.body), (
                "折叠条目的正文必须留在条目里")
            assert "line1" not in chunk.plain_text(), "折叠着就不该画出来"

    @pytest.mark.parametrize("width", [40, 12])
    async def test_banner_background_reaches_the_last_column(self, width):
        """冻结横幅仍是**通栏**色块（不是到字尾就断的色带）。

        活横幅靠 CSS ``background`` + ``width: 100%``；冻结版只能靠 Rich 自己
        把每一行铺满。``width=12`` 那一档顺带钉住"窄屏上长消息要折行，折出来
        的每一行也都铺满"。
        """
        import io

        from rich.console import Console
        from rich.style import Style

        from openx.ui._style import USER_BANNER_BG

        expected_bg = Style.parse(f"on {USER_BANNER_BG}").bgcolor
        entry = FrozenEntry(
            kind="banner",
            renderable=UserMessage("a long-ish message")._body,
        )
        console = Console(file=io.StringIO(), width=width, legacy_windows=False)
        lines = console.render_lines(entry.lines()[0], pad=False)
        assert len(lines) >= 1
        for segments in lines:
            assert sum(len(segment.text) for segment in segments) == width, (
                "横幅每一行都必须铺满")
            assert all(
                segment.style.bgcolor == expected_bg for segment in segments
            ), "铺满的每一格都要是横幅底色"


# ── 3. 冻结前后一字不差 ───────────────────────────────────────────


class TestVisualFidelity:
    async def test_frozen_turn_renders_identically(self):
        """整屏逐行比对：冻结只是换承载方式，不该改变任何一个格子。"""
        app = OpenXTui()
        async with app.run_test(size=(70, 60)) as pilot:
            await pilot.pause()
            await _turn(app, pilot)
            # 展开所有块：折叠态与展开态都要一致
            for block in app.query(ToolBlock):
                block.collapsed = False
            for block in app.query(ThinkingBlock):
                block.collapsed = False
            app._scroll_to_end()
            await pilot.pause()
            before = _screen(app)
            _force_freeze(app)
            await pilot.pause()
            await pilot.pause()
            after = _screen(app)
            assert before == after, (
                "冻结前后整屏必须一致；差异行：\n"
                + "\n".join(
                    f"-{a!r}\n+{b!r}"
                    for a, b in zip(before, after) if a != b
                ))


# ── 4. 折叠交互 ───────────────────────────────────────────────────


class TestFrozenInteraction:
    async def _frozen(self, app, pilot) -> FrozenChunk:
        await pilot.pause()
        app.print_sent_message("q")
        thinking = ThinkingBlock()
        app.write_widget(thinking)
        # 一条会折行的长推理，且**展开着**（用户点开过）：窄屏上行表必然变长
        # （``test_resize_rebuilds_the_row_map`` 靠这一点判"有没有重算"）
        thinking.feed("推理内容 " + "很长的推理句子 " * 12)
        thinking.freeze(2.0)
        thinking.collapsed = False
        tool = ToolBlock("read_file", "a.py")
        app.write_widget(tool)
        tool.set_result("out")
        app.write("  note")
        await pilot.pause()
        _force_freeze(app)
        await pilot.pause()
        await pilot.pause()
        return list(app.query(FrozenChunk))[0]

    async def test_click_toggles_the_row_it_hit(self):
        """点击行号 → 条目：靠 ``rowmap``（渲染时量出来的行表）。

        这是冻结块唯一的交互入口，行表错位就会"点 A 开 B"。
        """
        app = OpenXTui()
        async with app.run_test(size=(100, 40)) as pilot:
            chunk = await self._frozen(app, pilot)
            kinds = [e.kind for e in chunk.entries]
            assert kinds == ["banner", "thinking", "tool", "entry"]
            assert chunk.rowmap[0] == -1, "横幅上方那一行是它的 margin（活块 CSS 同款）"
            assert chunk.rowmap[1] == 0, "第 1 行起才是横幅本身"
            assert chunk.entries[1].collapsed is False       # 展开着（见 _frozen）
            assert chunk.entries[2].collapsed is True        # 工具块出厂折叠
            thinking_row = next(i for i, owner in enumerate(chunk.rowmap) if owner == 1)
            await pilot.click(chunk, offset=(2, thinking_row))
            await pilot.pause()
            assert chunk.entries[1].collapsed is True, "点推理标题应收起推理"
            assert chunk.entries[2].collapsed is True, "不该连带动别的块"
            tool_row = next(i for i, owner in enumerate(chunk.rowmap) if owner == 2)
            await pilot.click(chunk, offset=(2, tool_row))
            await pilot.pause()
            assert chunk.entries[2].collapsed is False, "点工具标题应展开工具"
            assert chunk.entries[1].collapsed is True, "前面点的状态要留住"

    async def test_ctrl_r_toggles_frozen_thinking(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 40)) as pilot:
            chunk = await self._frozen(app, pilot)
            assert chunk.entries[1].collapsed is False
            await pilot.press("ctrl+r")
            await pilot.pause()
            assert chunk.entries[1].collapsed is True, "Ctrl+R 必须覆盖到冻结条目"
            assert chunk.entries[2].collapsed is True, "Ctrl+R 只动推理"
            await pilot.press("ctrl+r")
            await pilot.pause()
            assert chunk.entries[1].collapsed is False, "再按一次要能展开回来"

    async def test_ctrl_t_expands_and_collapses_everything(self):
        """「任一折叠 → 全展开」的判据必须把**冻结条目**算进来。

        只看活块的话：旧历史里还有折着的块时按一下会"以为已经全展开"又折一
        遍——表现就是"按了没反应"。
        """
        app = OpenXTui()
        async with app.run_test(size=(100, 40)) as pilot:
            chunk = await self._frozen(app, pilot)
            assert any(e.collapsed for e in chunk.entries if e.collapsible)
            await pilot.press("ctrl+t")
            await pilot.pause()
            assert all(not e.collapsed for e in chunk.entries if e.collapsible)
            await pilot.press("ctrl+t")
            await pilot.pause()
            assert all(e.collapsed for e in chunk.entries if e.collapsible)

    async def test_frozen_blocks_are_not_focusable(self):
        """点旧块不得把焦点从输入行带走（同转录容器与 deck 的纪律）。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 40)) as pilot:
            chunk = await self._frozen(app, pilot)
            assert chunk.can_focus is False
            await pilot.click(chunk)
            await pilot.pause()
            assert app.focused is app.query_one("#prompt")

    async def test_resize_rebuilds_the_row_map(self):
        """宽度变了行表必须重算，否则点击会切错条目。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 40)) as pilot:
            chunk = await self._frozen(app, pilot)
            wide = len(chunk.rowmap)
            await pilot.resize_terminal(40, 40)
            await pilot.pause()
            assert len(chunk.rowmap) != wide, "窄屏上折行数变了，行表必须跟着变"
            assert set(chunk.rowmap) <= {-1, 0, 1, 2, 3}, "行表只能指向已有条目"
            # 行表与"点哪一条"仍要一致：横幅的 margin 之后紧跟横幅本身
            assert chunk.rowmap[:2] == [-1, 0]


# ── 5. /clear ─────────────────────────────────────────────────────


class TestClear:
    async def test_clear_removes_frozen_chunks(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            await _turn(app, pilot)
            _force_freeze(app)
            await pilot.pause()
            assert list(app.query(FrozenChunk))
            app.clear_transcript()
            await pilot.pause()
            assert not list(app.query(FrozenChunk)), "/clear 必须连冻结块一起清"
            assert len(app._transcript.children) == 0
            assert app._freezing == set(), "记账不得攥着已摘控件"
