"""阶段 2：流式 widget 管线（``TuiStream`` + ``StreamView``）+ Esc 打断。

覆盖的三件事：

1. **事件 → 控件**：答案 token / 推理 token / 工具起止事件分别落到
   ``RichEntry``(Markdown) / ``ThinkingBlock`` / ``ToolBlock``，收尾写
   ``✻ … for Ns``——全部经 app 的排空节拍，而不是直写控件（单一消费者）。
2. **Esc 打断**：单回合闩、只取消登记的消费子任务、``esc_interrupted``
   供交互层决定吞取消还是上抛；收尾解绑后误按不再波及下一回合。
3. **接线**：``_stream_response`` 在 ``console._tui`` 就位时选 ``TuiStream``
   （而不是行内 ``StreamingService``），且**不起** InputCapture（cbreak
   会与 Textual 抢 stdin）。

喂给管线的是**真实事件对象**（``ToolStartEvent`` / ``ToolResultEvent`` /
``StreamReasoning``），不是本模块自定义的私有结构——否则测的就不是生产路径。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from rich.markdown import Markdown

pytest.importorskip("textual", reason="--tui 依赖 textual")

from openx.agent import ToolResultEvent, ToolStartEvent                 # noqa: E402
from openx.config import OpenXConfig                                    # noqa: E402
from openx.kernel.reasoning.provider import StreamReasoning             # noqa: E402
from openx.tui.app import OpenXTui, RichEntry                           # noqa: E402
from openx.tui.blocks import (                                          # noqa: E402
    GroupRecord,
    ThinkingBlock,
    ToolBlock,
    ToolGroupBlock,
)                                                                       # noqa: E402
from openx.tui.stream import TuiStream, arg_summary                     # noqa: E402
from openx.tui.view import BUSY_PLACEHOLDER, IDLE_PLACEHOLDER           # noqa: E402
from openx.ui.console import Console                                    # noqa: E402


# ── 夹具 ──────────────────────────────────────────────────────────


def _console() -> Console:
    return Console(config=OpenXConfig(workspace="/tmp"))


async def _settle(pilot, ticks: int = 2) -> None:
    """排空 app 定时器（30Hz）——事件入队后需要至少两拍才落到控件。"""
    for _ in range(ticks):
        await pilot.pause()


def _entries(app):
    return list(app.query(RichEntry))


def _answers(app):
    """纯答案 entry（排掉收尾行 ``✻ …`` 与排队提示行 ``↳ …``）。"""
    return [
        e for e in _entries(app)
        if "✻" not in _plain(e) and not _plain(e).strip().startswith("↳")
    ]


def _plain(entry) -> str:
    """entry 的纯文本：Markdown 取源 markup，其余取 ``str``（Text → plain）。"""
    source = entry.source
    return source.markup if isinstance(source, Markdown) else str(source)


async def _run_turn(app, pilot, chunks, *, end=True):
    """把 chunks 依次喂给一个 ``TuiStream`` 并排空。"""
    stream = TuiStream(_console(), app=app)
    stream.start()
    for chunk in chunks:
        stream.feed(chunk)
    await _settle(pilot)
    if end:
        stream.done()
        await _settle(pilot)
    return stream


# ── 1. 事件 → 控件 ────────────────────────────────────────────────


class TestAnswerStreaming:
    async def test_tokens_accumulate_into_one_markdown_entry(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            await _run_turn(app, pilot, ["**bold** ", "and ", "`code`"])
            entries = _answers(app)
            assert len(entries) == 1, "同一文本段必须是**一条** entry"
            assert "bold" in _plain(entries[0]) and "code" in _plain(entries[0])

    async def test_tool_block_splits_the_text_segment(self):
        """工具块之后的新 token 必须**新开**一条 entry——否则工具块会被
        埋在旧 Markdown 中间（行内 _segments 交替语义的等价实现）。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            await _run_turn(app, pilot, [
                "before", ToolStartEvent(name="grep", arguments='{"pattern":"x"}'),
                ToolResultEvent(name="grep", output="hit"), "after",
            ])
            entries = _answers(app)
            assert len(entries) == 2
            assert "before" in _plain(entries[0])
            assert "after" in _plain(entries[1])

    async def test_busy_label_switches_then_clears(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            stream = TuiStream(_console(), app=app)
            stream.start()
            await _settle(pilot)
            line = app.query_one("#spinner")
            assert "Thinking" in line.visual.plain

            stream.feed("hello")
            await _settle(pilot)
            assert "Answering" in line.visual.plain

            stream.done()
            await _settle(pilot)
            assert line.visual.plain.strip() == ""

    async def test_placeholder_hints_queueing_during_stream(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            prompt = app.query_one("#prompt")
            assert prompt.placeholder == IDLE_PLACEHOLDER
            stream = TuiStream(_console(), app=app)
            stream.start()
            await _settle(pilot)
            assert prompt.placeholder == BUSY_PLACEHOLDER
            stream.done()
            await _settle(pilot)
            assert prompt.placeholder == IDLE_PLACEHOLDER


class TestReasoning:
    async def test_reasoning_block_is_collapsed_and_feeds(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            await _run_turn(app, pilot, [
                StreamReasoning("let me "), StreamReasoning("think"), "done",
            ])
            blocks = list(app.query(ThinkingBlock))
            assert len(blocks) == 1
            assert blocks[0].text == "let me think"
            # 首个正文 token 到达 → 推理阶段冻结（标题带静态耗时）
            assert blocks[0].frozen is True
            assert "Thought for" in blocks[0].title

    async def test_no_reasoning_block_without_reasoning(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            await _run_turn(app, pilot, ["just an answer"])
            assert not list(app.query(ThinkingBlock)), "无推理内容不该多出控件"


class TestToolBlocks:
    async def test_start_then_result_sets_state_and_body(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            stream = TuiStream(_console(), app=app)
            stream.start()
            stream.feed(ToolStartEvent(
                name="read_file", arguments='{"file_path": "a.py"}', call_id="c1"))
            await _settle(pilot)
            block = list(app.query(ToolBlock))[0]
            assert block.status == "running"
            assert "a.py" in block.title          # 参数摘要进了标题

            stream.feed(ToolResultEvent(
                name="read_file", output="line 1\nline 2", call_id="c1"))
            await _settle(pilot)
            assert block.status == "done"
            assert block.body.visual.plain.startswith("line 1")

    async def test_error_result_marks_block(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            await _run_turn(app, pilot, [
                ToolStartEvent(name="bash", arguments='{"command":"exit 1"}',
                               call_id="c1"),
                ToolResultEvent(name="bash", output="boom", is_error=True,
                                call_id="c1"),
            ])
            block = list(app.query(ToolBlock))[0]
            assert block.status == "error"
            assert "boom" in block.body.visual.plain

    async def test_parallel_same_name_paired_by_call_id(self):
        """并行同名工具：两个 ``bash`` 各自的结果必须落到自己块里。

        行内实现按"同名首个 running"配对（并行同名是它的已知弱点）；
        事件带 ``call_id`` 时这里能精确配对——这条测试钉住那个差别。
        （用不可聚合的工具名：可聚合的并行调用会被折进 ToolGroupBlock，
        块本身不再留守——那是 TestToolGrouping 的辖区。）
        """
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            stream = TuiStream(_console(), app=app)
            stream.start()
            stream.feed(ToolStartEvent(name="bash", arguments='{"command":"ls a"}',
                                       call_id="A"))
            stream.feed(ToolStartEvent(name="bash", arguments='{"command":"ls b"}',
                                       call_id="B"))
            await _settle(pilot)
            # 结果**乱序**回传：B 先到
            stream.feed(ToolResultEvent(name="bash", output="content-b",
                                        call_id="B"))
            stream.feed(ToolResultEvent(name="bash", output="content-a",
                                        call_id="A"))
            await _settle(pilot)

            blocks = list(app.query(ToolBlock))
            assert len(blocks) == 2
            by_title = {b.title.plain: b for b in blocks}
            a_block = next(b for t, b in by_title.items() if "(ls a)" in t)
            b_block = next(b for t, b in by_title.items() if "(ls b)" in t)
            assert a_block.body.visual.plain == "content-a"
            assert b_block.body.visual.plain == "content-b"

    async def test_result_without_call_id_falls_back_to_fifo(self):
        """旧 provider 不带 call_id → 退回同名首个 running（行内语义）。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            await _run_turn(app, pilot, [
                ToolStartEvent(name="grep", arguments='{"pattern":"a"}'),
                ToolResultEvent(name="grep", output="first"),
            ])
            blocks = list(app.query(ToolBlock))
            assert len(blocks) == 1 and blocks[0].status == "done"
            assert blocks[0].body.visual.plain == "first"

    async def test_unmatched_result_is_not_dropped(self):
        """没有起始事件的结果也要落成一条已完成块——结果绝不丢。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            await _run_turn(app, pilot, [
                ToolResultEvent(name="orphan", output="orphan output"),
            ])
            blocks = list(app.query(ToolBlock))
            assert len(blocks) == 1 and blocks[0].status == "done"

    async def test_task_result_echoes_with_description(self):
        """``task`` 起始不落块（舰队面板的活），结果回显带描述。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            stream = TuiStream(_console(), app=app)
            stream.start()
            stream.feed(ToolStartEvent(
                name="task", arguments='{"description": "audit auth"}', call_id="t1"))
            await _settle(pilot)
            assert not list(app.query(ToolBlock)), "task 起始不该落块"

            stream.feed(ToolResultEvent(name="task", output="report", call_id="t1"))
            await _settle(pilot)
            blocks = list(app.query(ToolBlock))
            assert len(blocks) == 1 and blocks[0].status == "done"
            assert "audit auth" in blocks[0].title


class TestToolGrouping:
    """工具聚合（对标 Claude Code 折叠摘要）的全屏对位回归。

    行内实现（``tests/services/test_tool_grouping.py``）用 pyte 屏幕快照
    钉住同一组语义；全屏这边断言的是 widget 树的形态：何时折成
    ``ToolGroupBlock``、何时保持逐条、何时隔断。
    """

    async def test_consecutive_groupable_calls_fold_into_one_summary(self):
        """连续已完成的可聚合调用 → 一个摘要块，逐条块不再留守。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            await _run_turn(app, pilot, [
                ToolStartEvent(name="shell", arguments='{"command":"ls"}',
                               call_id="c1"),
                ToolResultEvent(name="shell", output="a.py\nb.py", call_id="c1"),
                ToolStartEvent(name="read_file", arguments='{"file_path":"a.py"}',
                               call_id="c2"),
                ToolResultEvent(name="read_file", output="x = 1", call_id="c2"),
            ])
            groups = list(app.query(ToolGroupBlock))
            assert len(groups) == 1, "连续两条可聚合调用必须折成一个摘要块"
            assert not list(app.query(ToolBlock)), "成员块折起后不再留守"
            assert "Ran 1 command" in groups[0].title.plain
            assert "read 1 file" in groups[0].title.plain  # 连读句：仅首短语大写

    async def test_single_groupable_call_stays_individual(self):
        """单条不聚合（GROUP_MIN）：头行 + 结果预览本来就是一行的事。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            await _run_turn(app, pilot, [
                ToolStartEvent(name="read_file", arguments='{"file_path":"a.py"}',
                               call_id="c1"),
                ToolResultEvent(name="read_file", output="x = 1", call_id="c1"),
            ])
            assert not list(app.query(ToolGroupBlock))
            blocks = list(app.query(ToolBlock))
            assert len(blocks) == 1 and blocks[0].status == "done"

    async def test_run_grows_after_first_fold(self):
        """组已存在时，后续可聚合调用完成即折入——计数随涨，不另起组。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            stream = TuiStream(_console(), app=app)
            stream.start()
            for i in range(3):
                stream.feed(ToolStartEvent(
                    name="shell", arguments=f'{{"command":"cmd{i}"}}',
                    call_id=f"c{i}"))
                stream.feed(ToolResultEvent(
                    name="shell", output=f"out{i}", call_id=f"c{i}"))
                await _settle(pilot)
            groups = list(app.query(ToolGroupBlock))
            assert len(groups) == 1, "同一 run 只有一个摘要块"
            assert "Ran 3 commands" in groups[0].title.plain

    async def test_error_breaks_run_and_stays_visible(self):
        """错误逐条可见（红色块 = 审计语义）且隔断 run。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            await _run_turn(app, pilot, [
                ToolStartEvent(name="shell", arguments='{"command":"ls"}',
                               call_id="c1"),
                ToolResultEvent(name="shell", output="a.py", call_id="c1"),
                ToolStartEvent(name="shell", arguments='{"command":"boom"}',
                               call_id="c2"),
                ToolResultEvent(name="shell", output="boom", is_error=True,
                                call_id="c2"),
                ToolStartEvent(name="shell", arguments='{"command":"ls"}',
                               call_id="c3"),
                ToolResultEvent(name="shell", output="b.py", call_id="c3"),
            ])
            assert not list(app.query(ToolGroupBlock)), \
                "错误隔断了 run，两侧各只剩单条，不满足聚合下限"
            blocks = list(app.query(ToolBlock))
            assert len(blocks) == 3
            assert [b.status for b in blocks] == ["done", "error", "done"]

    async def test_text_breaks_run(self):
        """正文段隔断 run（同行内 text 段语义）：叙述把两侧探查隔成两批。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            await _run_turn(app, pilot, [
                ToolStartEvent(name="shell", arguments='{"command":"ls"}',
                               call_id="c1"),
                ToolResultEvent(name="shell", output="a.py", call_id="c1"),
                "看一眼结果再说。\n",
                ToolStartEvent(name="shell", arguments='{"command":"pwd"}',
                               call_id="c2"),
                ToolResultEvent(name="shell", output="/tmp", call_id="c2"),
            ])
            assert not list(app.query(ToolGroupBlock)), \
                "正文隔断后两侧各单条，不聚合"

    async def test_non_groupable_tool_breaks_run(self):
        """写操作插入隔断 run：改了什么必须逐条可见。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            await _run_turn(app, pilot, [
                ToolStartEvent(name="shell", arguments='{"command":"ls"}',
                               call_id="c1"),
                ToolResultEvent(name="shell", output="a.py", call_id="c1"),
                ToolStartEvent(name="edit_file",
                               arguments='{"file_path":"a.py", '
                                         '"old_text":"x", "new_text":"y"}',
                               call_id="c2"),
                ToolResultEvent(name="edit_file",
                                output="Replaced 1 occurrence(s) in a.py",
                                call_id="c2"),
                ToolStartEvent(name="shell", arguments='{"command":"pwd"}',
                               call_id="c3"),
                ToolResultEvent(name="shell", output="/tmp", call_id="c3"),
            ])
            assert not list(app.query(ToolGroupBlock))
            assert len(list(app.query(ToolBlock))) == 3

    async def test_parallel_members_wait_until_all_finish(self):
        """并行可聚合调用：还有一个在跑就不折——"进行中"绝不藏进"已完成"。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            stream = TuiStream(_console(), app=app)
            stream.start()
            stream.feed(ToolStartEvent(name="shell", arguments='{"command":"a"}',
                                       call_id="A"))
            stream.feed(ToolStartEvent(name="shell", arguments='{"command":"b"}',
                                       call_id="B"))
            stream.feed(ToolResultEvent(name="shell", output="out-a", call_id="A"))
            await _settle(pilot)
            # B 还在跑：不折，两条逐条块都在
            assert not list(app.query(ToolGroupBlock))
            assert len(list(app.query(ToolBlock))) == 2

            stream.feed(ToolResultEvent(name="shell", output="out-b", call_id="B"))
            await _settle(pilot)
            groups = list(app.query(ToolGroupBlock))
            assert len(groups) == 1 and "Ran 2 commands" in groups[0].title.plain
            assert not list(app.query(ToolBlock))

    async def test_expanded_group_lists_members_with_previews(self):
        """展开态：逐条明细（名字 + 参数摘要 + ⎿ 结果预览，超行截断）。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            await _run_turn(app, pilot, [
                ToolStartEvent(name="shell", arguments='{"command":"ls -la"}',
                               call_id="c1"),
                ToolResultEvent(name="shell",
                                output="\n".join(f"line{i}" for i in range(10)),
                                call_id="c1"),
                ToolStartEvent(name="grep", arguments='{"pattern":"def _"}',
                               call_id="c2"),
                ToolResultEvent(name="grep", output="a.py:1:def _f", call_id="c2"),
            ])
            group = app.query_one(ToolGroupBlock)
            group.collapsed = False
            await _settle(pilot)
            body = group.body.visual.plain
            assert "shell" in body and "(ls -la)" in body
            assert "grep" in body and "(def _)" in body
            assert "a.py:1" in body
            assert "… +7 lines" in body, "预览截断要给出剩余行数"

    async def test_group_title_survives_markup_hostile_summary(self):
        """标题含模型参数（可能有 ``[/]``）：Text 化标题不炸（MarkupError）。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            await _run_turn(app, pilot, [
                ToolStartEvent(name="shell",
                               arguments='{"command":"grep -o \'[/]\' x"}',
                               call_id="c1"),
                ToolResultEvent(name="shell", output="[/]", call_id="c1"),
                ToolStartEvent(name="shell", arguments='{"command":"pwd"}',
                               call_id="c2"),
                ToolResultEvent(name="shell", output="/tmp", call_id="c2"),
            ])
            group = app.query_one(ToolGroupBlock)
            assert "Ran 2 commands" in group.title.plain

    async def test_reasoning_does_not_break_run(self):
        """推理不隔断 run（同行内：reasoning 走独立缓冲、不进 _segments）。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            await _run_turn(app, pilot, [
                ToolStartEvent(name="shell", arguments='{"command":"ls"}',
                               call_id="c1"),
                ToolResultEvent(name="shell", output="a.py", call_id="c1"),
                StreamReasoning("再查一个。"),
                ToolStartEvent(name="shell", arguments='{"command":"pwd"}',
                               call_id="c2"),
                ToolResultEvent(name="shell", output="/tmp", call_id="c2"),
            ])
            groups = list(app.query(ToolGroupBlock))
            assert len(groups) == 1 and "Ran 2 commands" in groups[0].title.plain


class TestToolBlockDiff:
    """工具块正文的着色：文本操作的 diff 必须有颜色区分（绿增/红删/头行 dim）。

    行内实现早就这么做（``_text_op_body`` + ``_result_line_markup``）；全屏此前
    把整段输出当纯白 ``Text`` 塞进正文——同一个 diff 在两个界面上一个有色一个
    没色。判定来源统一在 ``ui/_diff.py``（``diff_line_style`` / ``text_op_lines``）。
    """

    _OUT = (
        "Replaced 1 occurrence(s) in /tmp/a.py\n"
        "--- a//tmp/a.py\n"
        "+++ b//tmp/a.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def f():\n"
        "-    return 1\n"
        "+    return 2"
    )

    @staticmethod
    def _line_styles(block) -> list[tuple[str, str]]:
        """``[(行文本, 该行首 span 的样式), …]`` —— 逐行断言用。"""
        visual = block.body.visual
        rows: list[tuple[str, str]] = []
        offset = 0
        for line in visual.plain.split("\n"):
            style = ""
            for span in visual.spans:
                if span.start <= offset < span.end:
                    style = str(span.style)
                    break
            rows.append((line, style))
            offset += len(line) + 1
        return rows

    async def test_edit_output_is_diff_colored(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            stream = TuiStream(_console(), app=app)   # 无 tool_lookup → 无预览
            stream.start()
            stream.feed(ToolStartEvent(name="edit_file", arguments="{}",
                                       call_id="c1"))
            stream.feed(ToolResultEvent(name="edit_file", output=self._OUT,
                                       call_id="c1"))
            await _settle(pilot)
            block = list(app.query(ToolBlock))[0]
            rows = self._line_styles(block)
            by_prefix = {ln.strip()[:3]: style for ln, style in rows}
            assert "red" in by_prefix["-  "], rows          # 删除行
            assert "green" in by_prefix["+  "], rows        # 新增行
            assert "dim" in by_prefix["@@ "], rows          # 块头
            assert "dim" in by_prefix["---"], rows          # 文件头（不是删除行）
            assert "Replaced 1 occurrence" in block.body.visual.plain

    async def test_preview_renders_stat_line_and_colored_diff(self):
        """有预览：``⎿ +A −D`` + 语言高亮 diff，且不再回显原始输出。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            tools = {"edit_file": _StubEdit()}
            stream = TuiStream(_console(), app=app,
                               tool_lookup=lambda name: tools.get(name))
            stream.start()
            stream.feed(ToolStartEvent(
                name="edit_file", arguments='{"file_path": "/tmp/a.py", '
                '"old_text": "1", "new_text": "2"}', call_id="c1"))
            stream.feed(ToolResultEvent(name="edit_file", output=self._OUT,
                                       call_id="c1"))
            await _settle(pilot)
            block = list(app.query(ToolBlock))[0]
            assert block.is_text_op is True
            text = block.body.visual.plain
            assert "⎿" in text and "+1" in text and "−1" in text
            assert "return 2" in text
            assert "Replaced 1 occurrence" not in text, "diff 不能出现两遍"
            assert "/tmp/a.py" in block.title, "预览时标题摘要用路径"

    async def test_error_hides_unapplied_diff_and_stays_red(self):
        """失败的操作绝不展示预览的 diff——那个变更并未发生（同行内）。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            tools = {"edit_file": _StubEdit()}
            stream = TuiStream(_console(), app=app,
                               tool_lookup=lambda name: tools.get(name))
            stream.start()
            stream.feed(ToolStartEvent(
                name="edit_file", arguments='{"file_path": "/tmp/a.py", '
                '"old_text": "1", "new_text": "2"}', call_id="c1"))
            stream.feed(ToolResultEvent(name="edit_file", output="permission denied",
                                       is_error=True, call_id="c1"))
            await _settle(pilot)
            block = list(app.query(ToolBlock))[0]
            assert block.is_text_op is False
            text = block.body.visual.plain
            assert "permission denied" in text
            assert "return 2" not in text
            assert all(
                "red" in str(span.style) or "error" in str(span.style).lower()
                for span in block.body.visual.spans
            ), [str(s.style) for s in block.body.visual.spans]

    async def test_plain_tool_output_is_not_colored(self):
        """``ls -la`` 的输出以 ``-`` 开头，不该被当删除行染红。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            stream = TuiStream(_console(), app=app)
            stream.start()
            stream.feed(ToolStartEvent(name="bash", arguments='{"command":"ls -la"}',
                                       call_id="c1"))
            stream.feed(ToolResultEvent(
                name="bash", output="-rw-r--r--  1 a  b  6 Jul 1 x.py", call_id="c1"))
            await _settle(pilot)
            block = list(app.query(ToolBlock))[0]
            assert "-rw-r--r--" in block.body.visual.plain
            assert all("red" not in str(span.style).lower()
                       for span in block.body.visual.spans)

    async def test_preview_probe_is_fail_open(self):
        """坏 JSON / 探测抛错 → 回退无预览路径，照常着色输出、不抛。"""
        class Boom:
            def preview_diff(self, args):
                raise RuntimeError("坏工具")

        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            for lookup, arguments in (
                (lambda name: Boom(), '{"file_path": "/tmp/a.py"}'),
                (lambda name: _StubEdit(), "not json"),
                (lambda name: None, '{"file_path": "/tmp/a.py"}'),
            ):
                stream = TuiStream(_console(), app=app, tool_lookup=lookup)
                stream.start()
                stream.feed(ToolStartEvent(name="edit_file",
                                           arguments=arguments, call_id="c1"))
                stream.feed(ToolResultEvent(name="edit_file", output=self._OUT,
                                           call_id="c1"))
                await _settle(pilot)
            blocks = list(app.query(ToolBlock))
            assert len(blocks) == 3
            assert all(b.diff is None for b in blocks), [b.diff for b in blocks]
            # 无预览时输出里的 diff 仍然有色（退化路径也是有色）
            last = self._line_styles(blocks[-1])
            assert any("green" in style for _ln, style in last), last

    async def test_write_file_output_is_colored(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            stream = TuiStream(_console(), app=app)
            stream.start()
            stream.feed(ToolStartEvent(name="write_file", arguments="{}",
                                       call_id="c1"))
            stream.feed(ToolResultEvent(
                name="write_file", call_id="c1",
                output="--- a//tmp/n.py\n+++ b//tmp/n.py\n@@ -0,0 +1 @@\n+x = 1"))
            await _settle(pilot)
            block = list(app.query(ToolBlock))[0]
            rows = self._line_styles(block)
            assert any("green" in style for ln, style in rows
                       if ln.startswith("+")), rows
            assert any("dim" in style for ln, style in rows
                       if ln.startswith("---")), rows


class TestToolBlockDefaultState:
    """默认折叠态：文本操作**默认展开**，其余仍折叠；执行前不摆"未发生的 diff"。

    为什么钉这一层：折叠是"看 diff 之前要先按一次键"的税，而变更本身就是用户
    要看的东西。行内转录对位地默认展开 ``DIFF_DEFAULT_LINES``（40）行——同一个
    变更在两个界面默认能看多少，只能有一个答案（见 ``ui/_diff.py``）。
    """

    async def test_text_op_block_opens_expanded(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            tools = {"edit_file": _StubEdit()}
            stream = TuiStream(_console(), app=app,
                               tool_lookup=lambda name: tools.get(name))
            stream.start()
            stream.feed(ToolStartEvent(
                name="edit_file", arguments='{"file_path": "/tmp/a.py", '
                '"old_text": "1", "new_text": "2"}', call_id="c1"))
            stream.feed(ToolResultEvent(name="edit_file", output="Replaced 1",
                                       call_id="c1"))
            await _settle(pilot)
            block = list(app.query(ToolBlock))[0]
            assert block.collapsed is False, "文本操作块必须默认展开"
            assert "⎿" in block.body.visual.plain
            assert "return 2" in block.body.visual.plain

    async def test_running_text_op_body_is_not_the_diff(self):
        """执行**前**探测到的 diff 不得摆上屏——那个变更还没发生。

        与行内 ``_tool_renderables`` 的 running 早返回同一条纪律（那里只出
        ``⎿ Running…`` 行），也与"失败后绝不展示未发生的 diff"是同一件事的
        两面：默认展开后这条更松不得。
        """
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            tools = {"edit_file": _StubEdit()}
            stream = TuiStream(_console(), app=app,
                               tool_lookup=lambda name: tools.get(name))
            stream.start()
            stream.feed(ToolStartEvent(
                name="edit_file", arguments='{"file_path": "/tmp/a.py", '
                '"old_text": "1", "new_text": "2"}', call_id="c1"))
            await _settle(pilot)
            block = list(app.query(ToolBlock))[0]
            assert block.diff is not None     # 预览确已捕获
            body = block.body.visual.plain
            assert "⎿" not in body and "return 2" not in body
            assert "running" in body.lower()

    async def test_error_keeps_block_expanded_and_red(self):
        """失败也不自动收起：折起来等于把失败原因藏掉。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            tools = {"edit_file": _StubEdit()}
            stream = TuiStream(_console(), app=app,
                               tool_lookup=lambda name: tools.get(name))
            stream.start()
            stream.feed(ToolStartEvent(
                name="edit_file", arguments='{"file_path": "/tmp/a.py", '
                '"old_text": "1", "new_text": "2"}', call_id="c1"))
            stream.feed(ToolResultEvent(name="edit_file", output="permission denied",
                                       is_error=True, call_id="c1"))
            await _settle(pilot)
            block = list(app.query(ToolBlock))[0]
            assert block.collapsed is False
            assert "permission denied" in block.body.visual.plain
            assert "return 2" not in block.body.visual.plain

    async def test_plain_tool_and_group_stay_collapsed(self):
        """普通工具 / 聚合组不受影响：没有变更预览就没有"默认展开"的理由。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            plain = ToolBlock("read_file", "a.py")
            group = ToolGroupBlock([GroupRecord(name="shell", summary="ls")])
            app.write_widget(plain)
            app.write_widget(group)
            await _settle(pilot)
            assert plain.collapsed is True
            assert group.collapsed is True

    async def test_explicit_collapsed_argument_wins(self):
        """显式 ``collapsed=`` 优先于"文本操作默认展开"。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            block = ToolBlock("edit_file", "a.py",
                              diff=("/tmp/a.py", "a\n", "b\n"), collapsed=True)
            app.write_widget(block)
            await _settle(pilot)
            assert block.collapsed is True

    def test_max_body_lines_matches_inline_default(self):
        """全屏正文上限与行内 diff 默认额度同一个数（共享常量）。"""
        from openx.ui._diff import DIFF_DEFAULT_LINES

        assert ToolBlock.MAX_BODY_LINES == DIFF_DEFAULT_LINES


class _StubEdit:
    """``edit_file`` 的最小预览桩（与真工具返回同形状）。"""

    def preview_diff(self, args):
        return ("/tmp/a.py", "def f():\n    return 1\n",
                "def f():\n    return 2\n")


class TestTurnEnd:
    async def test_done_writes_cook_line_and_returns_elapsed(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            stream = TuiStream(_console(), app=app)
            stream.start()
            stream.feed("hi")
            await _settle(pilot)
            elapsed = stream.done()
            await _settle(pilot)

            assert elapsed >= 0.0
            texts = [_plain(e) for e in _entries(app)]
            assert any("for" in t and "✻" in t for t in texts), texts

    async def test_empty_turn_has_no_cook_line(self):
        """空回合（什么都没产出就结束）不留收尾行——"Cooked for 0s" 是噪音。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            stream = TuiStream(_console(), app=app)
            stream.start()
            await _settle(pilot)
            stream.done()
            await _settle(pilot)
            assert not _entries(app)

    async def test_cancel_writes_interrupted_line(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            stream = TuiStream(_console(), app=app)
            stream.start()
            stream.feed("partial")
            await _settle(pilot)
            stream.cancel()
            await _settle(pilot)
            texts = " ".join(_plain(e) for e in _entries(app))
            assert "Interrupted" in texts
            # 部分回答保真：已有内容不因打断消失
            assert "partial" in texts

    async def test_next_turn_starts_clean(self):
        """两回合之间视图状态必须归零（折叠态、块引用、收尾判断）。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            await _run_turn(app, pilot, ["first turn"])
            await _run_turn(app, pilot, ["second turn"])
            entries = _answers(app)
            assert len(entries) == 2
            assert "first turn" in _plain(entries[0])
            assert "second turn" in _plain(entries[1])


# ── 2. Esc 打断 ───────────────────────────────────────────────────


class TestEscInterrupt:
    async def test_esc_cancels_registered_task_once(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            stream = TuiStream(_console(), app=app)
            stream.start()
            task = asyncio.create_task(asyncio.sleep(30))
            stream.set_cancel_target(task)
            await _settle(pilot)

            await pilot.press("escape")     # 经 app 的 key binding 真走一遍
            await _settle(pilot)
            assert stream.esc_interrupted is True
            with pytest.raises(asyncio.CancelledError):
                await task

            # 闩：连按不再触发（第二次不会抛、也不会重复通知）
            await pilot.press("escape")
            await _settle(pilot)

    async def test_esc_without_target_is_safe(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            stream = TuiStream(_console(), app=app)
            stream.start()
            await _settle(pilot)
            await pilot.press("escape")     # 未登记消费任务
            await _settle(pilot)
            assert stream.esc_interrupted is True

    async def test_esc_after_done_does_not_touch_next_turn(self):
        """收尾解绑 Esc：回合结束后的误按绝不波及下一回合（行内同款纪律）。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            first = TuiStream(_console(), app=app)
            first.start()
            first.done()
            await _settle(pilot)
            assert app._interrupt_cb is None

            second = TuiStream(_console(), app=app)
            second.start()
            task = asyncio.create_task(asyncio.sleep(30))
            second.set_cancel_target(task)
            await _settle(pilot)
            await pilot.press("escape")
            await _settle(pilot)
            with pytest.raises(asyncio.CancelledError):
                await task
            assert first.esc_interrupted is False, "上一回合的闩不该被复用"

    async def test_esc_idle_is_noop(self):
        """没有回合在跑时按 Esc：什么都不发生（不写提示行、不抛）。"""
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.press("escape")
            await _settle(pilot)
            assert not _entries(app)

    async def test_interrupt_notice_fires_and_swallows_errors(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            stream = TuiStream(_console(), app=app)
            stream.start()

            def _boom():
                raise RuntimeError("notice failed")

            stream.set_interrupt_notice(_boom)
            await _settle(pilot)
            await pilot.press("escape")     # 通知炸了也不能影响打断
            await _settle(pilot)
            assert stream.esc_interrupted is True


# ── 3. 排队输入 ───────────────────────────────────────────────────


class TestQueuedInput:
    async def test_enter_during_stream_queues_for_next_turn(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            console = _console()
            console.attach_tui(app)
            stream = TuiStream(console, app=app)
            stream.start()
            await _settle(pilot)

            await pilot.press("n", "e", "x", "t", "enter")
            await _settle(pilot)
            assert console._input_queue == ["next"]
            # 排队行在转录里回显（否则用户看不到自己排了什么）
            assert any("queued" in _plain(e).lower() for e in _entries(app))

    async def test_enter_when_idle_goes_to_ask(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            console = _console()
            console.attach_tui(app)
            task = asyncio.create_task(app.ask())
            await pilot.pause()
            await pilot.press("h", "i", "enter")
            assert await asyncio.wait_for(task, 2) == "hi"
            assert console._input_queue == []


# ── 4. 接线：_stream_response 选中 TuiStream ──────────────────────


class _FakeAgent:
    """流式假 agent：吐 token 后挂起（等被打断）。"""

    def __init__(self, chunks):
        self.config = SimpleNamespace(stream=True)
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.tool_executor = SimpleNamespace(on_prompt_start=None,
                                             on_prompt_end=None)
        self.todos: list = []
        self.fleet = None
        self.tools: dict = {}
        self.interrupted = False
        self._chunks = chunks

    async def stream_run(self, content):
        for chunk in self._chunks:
            yield chunk
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            self.interrupted = True
            raise


class TestWiring:
    def test_make_display_picks_tui_stream_when_attached(self):
        from openx.app.cli.interactive import _make_display

        console = _console()
        app = OpenXTui()
        console.attach_tui(app)
        try:
            display = _make_display(_FakeAgent([]), console)
            assert isinstance(display, TuiStream)
        finally:
            console.detach_tui()

    def test_make_display_falls_back_to_inline(self):
        from openx.app.cli.interactive import _make_display
        from openx.services.streaming import StreamingService

        assert isinstance(_make_display(_FakeAgent([]), _console()),
                          StreamingService)

    async def test_stream_response_feeds_widgets_without_capture(self):
        """端到端：``_stream_response`` 走 TUI 管线——转录有内容，且
        **没有**起行内 cbreak 捕获（那会与 Textual 抢 stdin）。"""
        from openx.app.cli.interactive import _stream_response

        agent = _FakeAgent(["hello ", "world"])
        console = _console()
        app = OpenXTui()
        console.attach_tui(app)
        try:
            async with app.run_test(size=(100, 30)) as pilot:
                task = asyncio.create_task(
                    _stream_response(agent, console, "hi"))
                await pilot.pause(0.4)
                assert console._input_capture is None
                app.action_interrupt()          # Esc 等价（不依赖按键路径）
                await asyncio.wait_for(task, 5)
                await _settle(pilot)
                # 必须在 app 上下文内取值：退出 run_test 后控件树已卸载
                texts = " ".join(_plain(e) for e in _entries(app))
        finally:
            console.detach_tui()

        assert agent.interrupted, "消费子任务应被取消"
        assert "hello" in texts and "world" in texts
        assert "Interrupted" in texts


# ── 5. 小工具函数 ─────────────────────────────────────────────────


class TestArgSummary:
    def test_prefers_known_keys(self):
        assert arg_summary('{"file_path": "a/b.py"}') == "a/b.py"
        assert arg_summary('{"pattern": "_commit"}') == "_commit"
        assert arg_summary('{"description": "audit auth"}') == "audit auth"

    def test_malformed_json_falls_back_to_raw(self):
        assert arg_summary("not json") == "not json"

    def test_empty_and_long(self):
        assert arg_summary("") == ""
        assert len(arg_summary("x" * 200)) <= 48

    def test_non_dict_json(self):
        assert arg_summary("[1, 2]") == "[1, 2]"


# ── 滚动条：视觉隐藏，能力保留 ──────────────────────────────────


class TestScrollbarHidden:
    """正文侧边不显示滚动条（用户明确不要那一列可拖动的滑块）。

    隐藏的只是**视觉**：``overflow-y`` 仍是 auto，滚轮与 ``_scroll_to_end``
    照常工作——这条测试同时钉住两者，避免"藏了滚动条顺手把滚动也关了"。
    """

    async def test_no_vertical_scrollbar_on_scrollers(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            for sel in ("#transcript", "#detail"):
                assert app.query_one(sel).styles.scrollbar_size_vertical == 0, sel

    async def test_content_does_not_lose_a_column_to_a_gutter(self):
        """真正常见的后果：滚动条的槽位会从正文里切走一列。

        ``show_vertical_scrollbar`` 不能用来断言"不显示"——它表示"容器可竖向
        滚动"，滚动条尺寸为 0 时内容超高它依然是 True。可观察的事实是
        ``scrollable_content_region`` 比 ``content_region`` 窄了几列。
        """
        from textual.widgets import Label

        app = OpenXTui()
        async with app.run_test(size=(80, 24)) as pilot:
            transcript = app._transcript
            for i in range(60):
                await transcript.mount(Label(f"line {i}"))
            await pilot.pause()
            assert transcript.max_scroll_y > 0, "本用例要有溢出内容"
            assert (
                transcript.scrollable_content_region.width
                == transcript.content_region.width
            ), "滚动条槽位不得从正文里切走宽度"
            assert transcript.scrollable_content_region.width == 80, (
                "左沿对齐列 0（缩进由共用行格式自带，chrome 不再自己加 padding）")

    async def test_scrolling_still_works_without_scrollbar(self):
        from textual.widgets import Label

        app = OpenXTui()
        async with app.run_test(size=(100, 20)) as pilot:
            transcript = app._transcript
            for i in range(60):
                await transcript.mount(Label(f"line {i}"))
            await pilot.pause()
            assert transcript.max_scroll_y > 0, "内容超高时仍可滚（藏的是视觉）"

            # ① 贴底时跟随：每次落地后都贴回去（模拟 _drain 的排空节拍——
            #    一次灌 10 行会被"离底 >2"判据当成用户回看，那是设计如此）
            transcript.scroll_end(animate=False)
            await pilot.pause()
            for i in range(10):
                await transcript.mount(Label(f"more {i}"))
                await pilot.pause()
                app._scroll_to_end()
            await pilot.pause()
            assert transcript.scroll_y == transcript.max_scroll_y

            # ② 用户上翻：跟随不得抢回位置（语义与隐藏滚动条前一致）
            transcript.scroll_to(y=0, animate=False)
            await pilot.pause()
            app._scroll_to_end()
            await pilot.pause()
            assert transcript.scroll_y == 0


class TestTopAlignedUntilOverflow:
    """内容不满一屏时必须**顶端对齐**，满一屏之后才贴底跟随。

    这是贴底跟随最容易踩的一脚：Textual 的锚定位置是"内容底 − 视口高"，
    内容不满一屏时它是**负数**，而合成器用 ``set_reactive`` 写进去（不过
    ``validate_scroll_y`` 的钳位），于是留在 ``scroll_y = -6`` 这种值上——
    效果是整段内容被压到视口**底部**：启动时的 logo / startup 面板挤在输入
    框上方，上面空一大片。用户第一眼就看到"界面反了"。
    """

    async def test_empty_transcript_is_not_shifted(self):
        app = OpenXTui()
        async with app.run_test(size=(100, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            transcript = app._transcript
            assert transcript.max_scroll_y == 0
            assert transcript.scroll_y == 0, "空转录不得有负偏移（那会把内容压到底部）"

    async def test_startup_panel_renders_at_the_top(self):
        """真路径：``Console.show_startup`` → logo 面板必须在第 0 行。"""
        from openx.config import OpenXConfig
        from openx.instructions import ProjectInfo
        from openx.ui.console import Console as UiConsole

        console = UiConsole(config=OpenXConfig(workspace="/tmp"))
        app = OpenXTui()
        async with app.run_test(size=(100, 24)) as pilot:
            console.attach_tui(app)
            console.show_startup(ProjectInfo(), instructions_loaded=False)
            await _settle(pilot, 3)
            transcript = app._transcript
            assert transcript.max_scroll_y == 0, "本用例的内容不满一屏"
            assert transcript.scroll_y == 0, "不满一屏时偏移必须为 0（顶端对齐）"
            rows = [
                strip.text.rstrip()
                for strip in app.screen._compositor.render_strips()
            ]
            first = next(i for i, row in enumerate(rows) if row.strip())
            assert first == 0, f"启动面板必须从第 0 行开始（实际第 {first} 行）"
            assert "openx" in rows[first] + rows[first + 1], "第 0 行应已是面板顶边"

    async def test_short_content_keeps_its_first_line_at_the_top(self):
        from textual.widgets import Label

        app = OpenXTui()
        async with app.run_test(size=(100, 30)) as pilot:
            transcript = app._transcript
            for i in range(5):
                await transcript.mount(Label(f"line {i}"))
            await pilot.pause()
            assert transcript.max_scroll_y == 0
            assert transcript.children[0].region.y == transcript.content_region.y, (
                "第一行必须贴着转录区顶部")

    async def test_overflow_starts_following_the_tail(self):
        from textual.widgets import Label

        app = OpenXTui()
        async with app.run_test(size=(100, 20)) as pilot:
            transcript = app._transcript
            for i in range(5):
                await transcript.mount(Label(f"line {i}"))
            await pilot.pause()
            assert transcript.scroll_y == 0
            for i in range(40):
                await transcript.mount(Label(f"more {i}"))
            await pilot.pause()
            assert transcript.max_scroll_y > 0, "本用例要真的溢出"
            assert transcript.following, "内容刚长出第一屏，应当开始跟随"
            assert transcript.scroll_y == transcript.max_scroll_y, (
                "溢出后必须贴底——否则用户看到的是开头，而输出在下面长")

    async def test_clearing_back_to_short_returns_to_the_top(self):
        """``/clear`` 之后内容不满一屏 → 必须回到顶端（不能停在底部）。"""
        from textual.widgets import Label

        app = OpenXTui()
        async with app.run_test(size=(100, 20)) as pilot:
            transcript = app._transcript
            for i in range(60):
                await transcript.mount(Label(f"line {i}"))
            await pilot.pause()
            assert transcript.max_scroll_y > 0
            transcript.scroll_to(y=0, animate=False)      # 用户先上翻（停止跟随）
            await pilot.pause()
            assert not transcript.following
            app.clear_transcript()
            await pilot.pause()
            for i in range(3):
                await transcript.mount(Label(f"fresh {i}"))
            await pilot.pause()
            assert transcript.max_scroll_y == 0
            assert transcript.scroll_y == 0, "清空后新内容必须从顶部开始"
            assert transcript.following, "内容缩回一屏内，跟随状态要复位"

    async def test_following_resumes_after_clear_then_overflow(self):
        """清空 → 新内容再次溢出时仍要贴底（跟随状态不能卡在 False）。"""
        from textual.widgets import Label

        app = OpenXTui()
        async with app.run_test(size=(100, 20)) as pilot:
            transcript = app._transcript
            for i in range(60):
                await transcript.mount(Label(f"line {i}"))
            await pilot.pause()
            transcript.scroll_to(y=0, animate=False)
            await pilot.pause()
            app.clear_transcript()
            await pilot.pause()
            for i in range(60):
                await transcript.mount(Label(f"fresh {i}"))
            await pilot.pause()
            assert transcript.max_scroll_y > 0
            assert transcript.following, "用户没有主动偏离这次的新内容"
            assert transcript.scroll_y == transcript.max_scroll_y
