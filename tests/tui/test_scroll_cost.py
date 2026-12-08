"""滚动成本：**不随会话长度增长**（行为型断言，刻意不设计时阈值）。

被钉住的是一条因果链，不是某个数字：

1. 滚动一步 → Textual 先把可见控件排一遍（``reflow_visible``），紧接着
   任何一次 ``region`` / ``size`` 访问都会让 ``Compositor.full_map`` 失效、
   把**整棵控件树**再排一遍（``_arrange_root``）。所以"滚一步"的成本
   ∝ **树里有多少控件**。
2. 一个 ``Collapsible`` 值 4 个控件（Collapsible + 标题 + Contents + 正文），
   所以"转录有多少直接子控件"与"树里有多少控件"差 2.5-3 倍。
3. 于是封顶的**记账单位**必须是控件数：按子控件记账会让上限虚高，长会话
   实测放到 470-530 个控件、滚一步 4.5-13ms（肉眼一步一顿）。冻结块本身
   也是控件，只冻不并则块数随会话线性增长（240 回合 42 块），封顶等于在
   追一个会长大的底座。

这里断言的都是**计数**（控件数、块数、arrange 次数、map 规模），不是毫秒：
CI 上的计时会抖，而计数是确定的。
"""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("textual", reason="--tui 依赖 textual")

from textual._compositor import Compositor                            # noqa: E402

from openx.tui.app import OpenXTui, _subtree_widget_count             # noqa: E402
from openx.tui.blocks import ThinkingBlock, ToolBlock, markdown_answer  # noqa: E402
from openx.tui.frozen import FrozenChunk                             # noqa: E402

#: 固定终端尺寸：所有断言都在同一块"屏幕"上比较，换尺寸就没得比
SCREEN = (120, 40)


async def _session(app, pilot, turns: int) -> None:
    """造 ``turns`` 个完整回合（横幅 + 答案 + 推理 + 3 个工具块 ≈ 20 个控件）。"""
    for i in range(turns):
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


async def _built(turns: int):
    """``run_test`` 上下文 + 已建好的长会话（调用方负责 ``await pilot.pause()``）。"""
    app = OpenXTui()
    return app


def _tree_widgets(app) -> int:
    """转录子树里的控件数（滚动成本的真实自变量）。"""
    return _subtree_widget_count(app._transcript)


async def _scroll_once(app, pilot) -> None:
    """滚一步（``immediate``：``scroll_up`` 默认推迟到下一次刷新才落地）。"""
    app._transcript.scroll_up(animate=False, immediate=True)
    await pilot.pause()


# ── 1. 封顶的记账单位 ─────────────────────────────────────────────


class TestCapIsCountedInWidgets:
    async def test_cap_matches_the_unit_it_is_declared_in(self):
        """``FREEZE_SOFT_LIMIT`` 是控件数 → 稳定后子树控件数不许越过它。

        回归：判据曾按 ``len(#transcript.children)`` 比，而 60 回合时
        children=174、控件数=533——"220"这条线放行了 2.5 倍的控件，于是
        上限形同虚设，滚一步 4.5-13ms（随会话变长而变重）。
        """
        app = OpenXTui()
        async with app.run_test(size=SCREEN) as pilot:
            await pilot.pause()
            await _session(app, pilot, 60)
            widgets = _tree_widgets(app)
            children = len(app._transcript.children)
            assert widgets <= app.FREEZE_SOFT_LIMIT + 40, (
                f"控件数 {widgets} 越过软上限 {app.FREEZE_SOFT_LIMIT}")
            # 记账单位若退回"子控件数"，这个比值就会在 3 上下晃——钉住它，
            # 免得有人把判据改回 len(children) 还觉得"数没超"。
            assert children < widgets, "一个子控件值好几个控件：两者不可互换"

    async def test_short_session_is_not_frozen(self):
        """内容还没到上限就不冻：冻结是封顶手段，不是默认行为。"""
        app = OpenXTui()
        async with app.run_test(size=SCREEN) as pilot:
            await pilot.pause()
            await _session(app, pilot, 2)
            assert _tree_widgets(app) < app.FREEZE_SOFT_LIMIT
            assert not list(app.query(FrozenChunk))


# ── 2. 块数不随历史增长 ───────────────────────────────────────────


class TestChunkCountBounded:
    async def test_chunk_count_stops_at_the_cap(self):
        """只冻不并的话块数线性增长（240 回合 42 块），封顶就追不上底座。"""
        app = OpenXTui()
        async with app.run_test(size=SCREEN) as pilot:
            await pilot.pause()
            await _session(app, pilot, 240)
            chunks = list(app.query(FrozenChunk))
            assert chunks, "长会话必须产生冻结块"
            assert len(chunks) <= app.FREEZE_MAX_CHUNKS, (
                f"冻结块数 {len(chunks)} 必须封顶在 {app.FREEZE_MAX_CHUNKS}")

    async def test_merging_keeps_every_turn_readable(self):
        """并块只是换承载方式：最旧那一回合的文本仍在，且顺序没乱。"""
        app = OpenXTui()
        async with app.run_test(size=SCREEN) as pilot:
            await pilot.pause()
            await _session(app, pilot, 240)
            text = "\n".join(chunk.plain_text() for chunk in app.query(FrozenChunk))
            assert "round 0" in text, "最旧一回合的横幅不得在并块中丢失"
            assert "round 200" in text, "并起来的历史要连着"
            assert text.index("round 0") < text.index("round 200"), "条目顺序不得乱"

    async def test_merged_chunk_stays_clickable(self):
        """并块后行表按新条目重算：点到的仍是命中的那一条。"""
        app = OpenXTui()
        async with app.run_test(size=SCREEN) as pilot:
            await pilot.pause()
            await _session(app, pilot, 240)
            chunk = list(app.query(FrozenChunk))[0]
            # 行表必须与**渲染出来的行数**一一对应：少一行就点偏一行。
            # （不能拿 ``plain_text()`` 比——它只拼条目内容，不算条目之间的
            # 空行与横幅的 margin，那是两个不同的量。）
            assert len(chunk.rowmap) == chunk.size.height, (
                f"行表 {len(chunk.rowmap)} 行 ≠ 控件渲染 {chunk.size.height} 行")
            assert set(chunk.rowmap) <= {-1} | set(range(len(chunk.entries))), (
                "行表只能指向已有条目（或空行）")
            collapsible = [
                i for i, e in enumerate(chunk.entries) if e.collapsible
            ]
            assert collapsible, "并起来的历史里要有可折叠条目"
            index = collapsible[0]
            before = chunk.entries[index].collapsed
            row = chunk.rowmap.index(index)
            # 并起来的那一块比视口高得多：先把它滚进视口，点才有落点
            app._transcript.scroll_to(
                y=max(0, chunk.virtual_region.y + row - 2), animate=False,
            )
            await pilot.pause()
            await pilot.click(chunk, offset=(2, row))
            await pilot.pause()
            assert chunk.entries[index].collapsed is not before, "点行必须切到它"


# ── 3. 滚动路径本身不随长度变重 ───────────────────────────────────


class TestScrollPathIsFlat:
    @staticmethod
    def _count_arranges(monkeypatch) -> list[int]:
        """记录每次 ``_arrange_root`` 的规模（map 里有几个控件 = 走了多少）。"""
        sizes: list[int] = []
        original = Compositor._arrange_root

        def counting(self, root: Any, size: Any, visible_only: bool = True):
            map_, widgets = original(self, root, size, visible_only)
            sizes.append(len(map_))
            return map_, widgets

        monkeypatch.setattr(Compositor, "_arrange_root", counting)
        return sizes

    async def test_one_scroll_step_costs_a_constant_amount_of_work(
            self, monkeypatch):
        """20 回合与 240 回合：滚一步参与排版的**控件数**必须一样。

        钉住的是成本的自变量——``_arrange_root`` 每走一个控件约 3.2 µs，
        所以"排了多少个控件"就是这一格的价钱。两档都用**全图重排**去量
        （``visible_only=False``，可复现：可见区那张 map 的大小取决于当时
        视口里恰好是谁，不是成本的自变量）。滚一步的**次数**另做一个宽松
        上界：某一拍是否还要重排全图取决于框架内部的失效标志有没有被消费，
        断言恒等只会红得随机。
        """
        spans = {}
        for turns in (20, 240):
            app = OpenXTui()
            async with app.run_test(size=SCREEN) as pilot:
                await pilot.pause()
                await _session(app, pilot, turns)
                await _scroll_once(app, pilot)      # 预热：让尺寸稳定下来
                sizes = self._count_arranges(monkeypatch)
                await _scroll_once(app, pilot)
                calls = len(sizes)
                monkeypatch.undo()
                # 全图重排的规模＝这棵树的控件数：确定性地量它
                map_, _ = app.screen._compositor._arrange_root(
                    app.screen, app.size, visible_only=False)
                spans[turns] = (calls, len(map_))

        short_calls, short_span = spans[20]
        long_calls, long_span = spans[240]
        assert 1 <= long_calls <= 3, (
            f"滚一步的重排次数应是常数级，实测 {long_calls}")
        assert long_span <= short_span * 1.3 + 10, (
            f"参与排版的控件数不该随历史增长：{short_span} → {long_span}")

    async def test_full_map_does_not_grow_with_history(self):
        """``Compositor.full_map`` 的规模就是每次滚动的重排基数。"""
        spans = {}
        for turns in (20, 240):
            app = OpenXTui()
            async with app.run_test(size=SCREEN) as pilot:
                await pilot.pause()
                await _session(app, pilot, turns)
                await _scroll_once(app, pilot)
                spans[turns] = len(app.screen._compositor.full_map)
        assert spans[240] <= spans[20] * 1.3 + 10, (
            f"重排基数随历史增长：{spans[20]} → {spans[240]}")

    async def test_scrolling_still_works_after_freezing(self):
        """封顶不能把滚动本身弄坏：长会话仍能往上滚、且顶部对齐逻辑不变。"""
        app = OpenXTui()
        async with app.run_test(size=SCREEN) as pilot:
            await pilot.pause()
            await _session(app, pilot, 120)
            transcript = app._transcript
            assert transcript.max_scroll_y > 0, "长会话必须能滚"
            await _scroll_once(app, pilot)
            assert transcript.scroll_y < transcript.max_scroll_y, "滚轮要真的动起来"
            assert transcript.following is False, "用户接管后不再贴底"
            transcript.scroll_end(animate=False)
            await pilot.pause()
            assert transcript.following is True, "滚回底部要恢复跟随"
