#!/usr/bin/env python3
"""滚动成本协议：量「TUI 滚一步要花多少钱」，以及它是否随会话长度增长。

**为什么要有这个协议**（不是可有可无的微基准）

用户报的现象是"会话聊久了之后滚轮/PgUp 一步一顿"。要判定"修好了没有"，
必须有一个能复跑、能对比修复前后的口径。踩过两次坑，协议里都写死了：

1. **不要在 ``pilot.pause()`` 窗口内量总耗时**。``textual.pilot`` 在
   ``_wait_for_screen`` 里对**整棵控件树的每个控件**调一次
   ``call_later(decrement_counter)``，每一条 ``Callback`` 消息的派发又要走
   ``inspect.signature``（≈60µs）。于是"暂停一拍"本身就 ∝ 控件数，量出来的
   曲线里混进了测试脚手架的开销。这里量的是 ``Compositor._arrange_root``
   本身（排版的真实代价），以及 1 秒连续滚动窗口内的调用次数/耗时。
2. **不能只看"顶层子控件数"**。真正被合成器排版的是**整棵子树**：一个
   ``Collapsible`` 块就是 4 个控件（Collapsible + CollapsibleTitle +
   Contents + 正文 Static）。所以要报的是全树控件数。

用法::

    python tools/bench_scroll.py            # 默认几档回合数
    python tools/bench_scroll.py 20 120 400 # 指定回合数
"""

from __future__ import annotations

import asyncio
import collections
import statistics
import sys
import time
import traceback

from textual._compositor import Compositor
from textual.widget import Widget

from openx.tui.app import OpenXTui
from openx.tui.blocks import ThinkingBlock, ToolBlock, markdown_answer
from openx.tui.frozen import FrozenChunk

#: 1 秒滚动窗口内的滚动事件间隔（秒）——滚轮/触控板量级的连续滚动
_STEP_INTERVAL = 0.05
#: 每档统计的窗口长度（秒）
_WINDOW_S = 1.0

_arrange = collections.Counter()
_arrange_ms = collections.Counter()
_paint: list[float] = []


def _install_probe() -> None:
    """给 ``Compositor._arrange_root`` 计时并按调用路径分类。

    两类调用各有含义，不能混在一起：

    - ``visible``：``reflow_visible`` 走的**只排可见控件**快路径（滚动本来
      该走这条，代价与历史长度无关）；
    - ``FULL``：``full_map`` 走的**整棵树**重排（``region``/``size`` 一旦被
      查询就会触发，因为它要先有 map）。滚动一步恰好一次，代价 ∝ 控件总数。
    """
    original = Compositor._arrange_root

    def timed(self, *args, **kwargs):
        chain = [frame.name for frame in traceback.extract_stack()[-7:-1]]
        kind = "FULL" if "full_map" in chain else "visible"
        start = time.process_time()
        try:
            return original(self, *args, **kwargs)
        finally:
            _arrange[kind] += 1
            _arrange_ms[kind] += (time.process_time() - start) * 1000

    Compositor._arrange_root = timed

    # ③ 绘制：合成器取一屏内容时对每个可见控件调 ``Widget.render_lines``，
    #    背后是"把这个控件的内容整个渲染成行"。冻结块是一个 ``Static``，它的
    #    绘制成本 ∝ 块里的行数——这正是"块并得越大越卡"的那一头，arrange
    #    量不到它，必须单独量。
    original_lines = Widget.render_lines

    def timed_lines(self, crop):
        start = time.process_time()
        try:
            return original_lines(self, crop)
        finally:
            _paint.append((time.process_time() - start) * 1000)

    Widget.render_lines = timed_lines


def _widgets(app) -> int:
    """整棵树的控件数（合成器要排的就是这些）。"""
    return len(list(app.query("*")))


def _transcript_widgets(app) -> int:
    """转录子树（含自身）的控件数——滚动成本的自变量。"""
    return len(list(app.transcript_subtree_walk()))


async def _build(app, pilot, turns: int) -> None:
    """造一个"聊了 turns 轮"的转录：横幅 + 答案 + 推理 + 3 个可聚合工具。"""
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


async def measure(turns: int) -> dict:
    app = OpenXTui()
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await _build(app, pilot, turns)
        transcript = app._transcript
        compositor = app.screen._compositor

        # ① 单独计时一次全树重排（确定性，不受窗口边界影响）
        direct = []
        for _ in range(5):
            compositor._full_map_invalidated = True
            start = time.process_time()
            arranged, _ = compositor._arrange_root(
                app.screen, app.size, visible_only=False
            )
            direct.append((time.process_time() - start) * 1000)

        # ② 1 秒连续滚动窗口：滚动一步到底做了几次重排、各花多少
        _arrange.clear()
        _arrange_ms.clear()
        _paint.clear()
        steps = 0
        deadline = time.perf_counter() + _WINDOW_S
        while time.perf_counter() < deadline:
            transcript.scroll_up(animate=False)
            steps += 1
            await asyncio.sleep(_STEP_INTERVAL)

        full = _arrange["FULL"]
        chunks = list(app.query(FrozenChunk))
        return {
            "turns": turns,
            "widgets": _widgets(app),
            "chunks": len(chunks),
            "thickest": max((len(c.rowmap) for c in chunks), default=0),
            "children": len(transcript.children),
            "lines": transcript.virtual_size.height,
            "arranged": len(arranged),
            "full_arrange_ms": round(statistics.median(direct), 2),
            "steps": steps,
            "full_per_step": round(full / max(1, steps), 2),
            "full_ms_per_step": round(_arrange_ms["FULL"] / max(1, full), 2),
            "visible_ms_per_step": round(
                _arrange_ms["visible"] / max(1, steps), 2
            ),
            "paint_total_ms": round(sum(_paint), 1),
            "paint_max_ms": round(max(_paint, default=0.0), 1),
        }


_HEADER = (
    f"{'turns':>6} {'widgets':>8} {'chunks':>7} {'thickest':>9} {'children':>9} "
    f"{'lines':>7} {'arr_ms':>7} {'visible':>8} {'paint_ms':>9} {'paint_max':>10}"
)


async def main(argv: list[str]) -> int:
    _install_probe()
    turns_list = [int(arg) for arg in argv] or [5, 20, 60, 120, 240]
    rows = []
    print(_HEADER)
    for turns in turns_list:
        row = await measure(turns)
        rows.append(row)
        print(
            f"{row['turns']:>6} {row['widgets']:>8} {row['chunks']:>7} "
            f"{row['thickest']:>9} {row['children']:>9} "
            f"{row['lines']:>7} {row['full_ms_per_step']:>7} "
            f"{row['visible_ms_per_step']:>8} {row['paint_total_ms']:>9} "
            f"{row['paint_max_ms']:>10}"
        )
    print(
        "\narr_ms / visible = 每步一整树重排 / 每步可见区重排（毫秒）；"
        "paint_ms = 窗口内绘制总耗时，paint_max = 单次绘制最贵的一笔"
        "（冻结块撑太大时这里会飙到上百毫秒）。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
