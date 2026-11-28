"""Internal helpers shared across UI components."""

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

import random
from pathlib import Path
from typing import Optional

from rich.console import Console as RichConsole
from rich.text import Text

from ._style import ACCENT, DIM, MARK_WORKING


def shorten_path(path: Path, max_len: int = 40) -> str:
    """Shorten a path for display, keeping the tail visible."""
    s = str(path)
    if len(s) <= max_len:
        return s
    home = str(Path.home())
    if s.startswith(home):
        s = "~" + s[len(home):]
    if len(s) <= max_len:
        return s
    keep_end = max_len - 5
    return "..." + s[-keep_end:]


def trunc(text: str, max_len: int) -> str:
    """Truncate *text*, adding ellipsis if needed."""
    if len(text) <= max_len:
        return text
    return text[: max_len - 3] + "..."


def box_rounded():
    """Return the ROUNDED box style (lazy import for clarity)."""
    from rich.box import ROUNDED
    return ROUNDED


def mask_key(key: str, visible: int = 7) -> str:
    """Mask an API key, showing only prefix + last 4 chars."""
    if len(key) <= visible + 4:
        return key[:3] + "..." if len(key) > 3 else key
    return key[:visible] + "..." + key[-4:]


def get_version() -> str:
    """Get the OpenX version string (lazy import to avoid circular deps)."""
    try:
        from openx import __version__
        return __version__
    except ImportError:
        return "0.1.1"


def cell_to_ansi(text: Text) -> str:
    """Render a Rich *Text* to an ANSI string (no trailing newline)."""
    import io as _io

    temp = RichConsole(
        file=_io.StringIO(),
        width=999,
        color_system="standard",
        force_terminal=True,
        highlight=False,
    )
    with temp.capture() as cap:
        temp.print(text, end="")
    return cap.get()


def cell_vis_width(text: Text) -> int:
    """Visual (cell) width of a Rich *Text* — emoji-aware."""
    return text.cell_len


# ── 回合结束行（对标 Claude Code ``✻ Cooked for 42s``）─────────────

# 动词表与 Claude Code 完全一致，随机取一，营造"刚忙完"的收尾观感。
# 放在 _helpers 而非 services/streaming.py：流式路径（streaming）与
# --no-stream 路径（ui/_components/display.py）都要用，而 streaming 反向
# 依赖 ui —— 两侧都能引此处且不成环（_style 无任何包内依赖）。
DONE_VERBS = ("Baked", "Brewed", "Churned", "Cogitated",
              "Cooked", "Crunched", "Sautéed", "Worked")


def fmt_duration(seconds: float) -> str:
    """耗时 → Claude Code 风格短串：``42s`` / ``1m 2s`` / ``1h 2m``。

    秒级不补零（``1m 2s`` 而非 ``1m 02s``），与 Claude Code 逐字一致。
    """
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m {total % 60}s"
    return f"{total // 3600}h {(total % 3600) // 60}m"


def fmt_tokens(n: int) -> str:
    """token 数 → 状态行短串：``999`` / ``1.2k``。

    输入框状态行（prompt._status_text，rich 路径）与 editor.status_toolbar
    （prompt_toolkit bottom_toolbar 路径）共用——两侧必须逐字一致，否则
    流式帧换到等待态提示框时状态行数字跳变。
    """
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def status_text(mode: str, input_tokens: int = 0,
                output_tokens: int = 0) -> Text:
    """输入框状态行 ``  auto  ·  1.2k in  ·  3.0k out``（单行 ``Text``）。

    **行内与全屏共用这一份**：行内是 ``PromptMixin._status_text`` 的返回值
    （塞进 4 行框的第 4 行），全屏是 ``tui/prompt.py::PromptStatus`` 的整行
    内容。两侧逐字一致是硬要求——同一个用户在两个界面间来回切换时，状态行
    的数字与配色不该跳变（``fmt_tokens`` 的注释已经为换算定过同样的规矩，
    这里把它扩到整行）。

    层次沿用 ``_style.py`` 的单强调色纪律：**模式名是唯一的着色点**
    （``ACCENT``），``·``/``in``/``out`` 一律 dim 退居背景；未知模式给黄色
    ——那是"配置出错了"的语义，不是装饰。
    """
    i_tok = fmt_tokens(input_tokens)
    o_tok = fmt_tokens(output_tokens)
    mode_style = ACCENT if mode in ("auto", "plan", "manual", "goal") else "yellow"
    text = Text.from_markup(
        f"  [{mode_style}]{mode}[/{mode_style}]"
        f"  [{DIM}]·[/{DIM}]"
        f"  [{DIM}]{i_tok} in[/{DIM}]"
        f"  [{DIM}]·[/{DIM}]"
        f"  [{DIM}]{o_tok} out[/{DIM}]"
    )
    # 单行不变量：行内靠它钉死"框恒四行"（折行会让擦除行数算错），全屏靠它
    # 钉死"状态行 ≡ 1 终端行"（同 _deck.py 的 deck 行几何）。
    text.no_wrap = True
    text.overflow = "ellipsis"
    return text


# ── 工具调用聚合摘要（对标 Claude Code 折叠摘要）───────────────────

#: 可聚合工具 → ``(族, 单数模板, 复数模板)``。族把同类调用归并计数（四个
#: ``git_*`` 名字同属 "git"）；模板里的 ``{n}`` 是该族计数。
#:
#: **行内与全屏共用这一份**：行内 ``_grouped_segments``（services/streaming）
#: 与全屏的运行跟踪（``tui/view.py``）都查它——哪些调用算"只读探查、可以
#: 折起来"、折起来之后那行摘要怎么念，两个界面只能有一个答案（同行内
#: ``_deck.py`` 对 deck 行格式的纪律）。
GROUP_PHRASES: dict = {
    "read_file":      ("read",   "Read {n} file",             "Read {n} files"),
    "grep":           ("search", "Searched {n} pattern",      "Searched {n} patterns"),
    "glob":           ("search", "Searched {n} pattern",      "Searched {n} patterns"),
    "list_directory": ("list",   "Listed {n} directory",      "Listed {n} directories"),
    "git_status":     ("git",    "Ran {n} git command",       "Ran {n} git commands"),
    "git_diff":       ("git",    "Ran {n} git command",       "Ran {n} git commands"),
    "git_log":        ("git",    "Ran {n} git command",       "Ran {n} git commands"),
    "git_branch":     ("git",    "Ran {n} git command",       "Ran {n} git commands"),
    "shell":          ("shell",  "Ran {n} command",           "Ran {n} commands"),
    "web_fetch":      ("web",    "Fetched {n} page",          "Fetched {n} pages"),
    "web_search":     ("web",    "Searched the web {n} time", "Searched the web {n} times"),
}

#: 聚合下限：不足此数的连续调用保持逐条展示（单条聚合是净损失——头行
#: 本来就一行，折成摘要反而丢了参数）。行内 ``_GROUP_MIN`` 与全屏
#: ``StreamView`` 的折入判定共用这一个数。
GROUP_MIN = 2


def group_summary(names) -> str:
    """工具名序列 → 一句人读摘要（按族**首次出现序**，计数归并，单复数正确）。

    顺序按实际发生序而非固定表序：先读后搜与先搜后读读法不同，摘要要如实
    反映。未知工具名跳过（不认识的调用不进组，本不该出现）。空输入返回
    空串（调用方据此不渲染摘要行）。
    """
    order: list = []
    counts: dict = {}
    tmpl: dict = {}
    for name in names:
        entry = GROUP_PHRASES.get(name)
        if entry is None:
            continue
        bucket, sing, plur = entry
        if bucket not in counts:
            counts[bucket] = 0
            order.append(bucket)
            tmpl[bucket] = (sing, plur)
        counts[bucket] += 1
    phrases = [
        (tmpl[b][0] if counts[b] == 1 else tmpl[b][1]).format(n=counts[b])
        for b in order
    ]
    if not phrases:
        return ""
    # 只有首个短语首字母大写：逗号连读是**一个句子**（"Read 2 files,
    # ran 1 command"），每段都大写会读成三个标题。
    return ", ".join(
        [phrases[0]] + [p[0].lower() + p[1:] for p in phrases[1:]]
    )


def done_line(elapsed: float, verb: Optional[str] = None,
              suffix: str = "") -> Text:
    """回合结束行 ``✻ Cooked for 42s``（单行 Text）。

    ``✻`` 用唯一强调色、文案用 dim——遵守 _style.py 的单强调色纪律
    （只点亮"这事刚结束"这一个焦点，不引入第二种色相）。

    ``verb`` 显式传入则用之（测试确定性）；默认从 :data:`DONE_VERBS`
    随机取——随机性与 Claude Code 一致。

    ``suffix``：附加的 dim 用量摘要（``1.2k tokens · 2 tool calls``）。
    流式路径不传——输入框状态行已常驻展示 in/out 用量，再列一遍是冗余；
    --no-stream 路径没有状态行，故由它带上（见 display.print_streaming_done）。
    """
    word = verb if verb is not None else random.choice(DONE_VERBS)
    t = Text()
    t.append(f"{MARK_WORKING} ", style=ACCENT)
    t.append(f"{word} for {fmt_duration(elapsed)}", style=DIM)
    if suffix:
        t.append(f"  ·  {suffix}", style=DIM)
    # 硬不变量：1 行 ≡ 1 终端行（同 _deck_line / _replay_indicator）。
    # 完成行是重印几何的行数标尺的一部分，窄终端上折行会算错位置。
    t.no_wrap = True
    t.overflow = "ellipsis"
    return t


if __name__ == "__main__":
    p = Path("/Users/someone/very/deep/project/src/module/file.py")
    print("shorten_path:", shorten_path(p, 30))
    print("trunc:", trunc("abcdefghijklmnop", 10))
    print("mask_key:", mask_key("sk-1234567890abcdef"), "| version:", get_version())
    ansi = cell_to_ansi(Text("hello", style="bold"))
    print(f"cell_to_ansi: {len(ansi)} chars | cell_vis_width('hello ✓'):", cell_vis_width(Text("hello ✓")))
    print("box_rounded:", box_rounded().__class__.__name__)
    assert fmt_duration(42) == "42s"
    assert fmt_duration(62) == "1m 2s"
    assert fmt_duration(3720) == "1h 2m"
    assert done_line(42, verb="Cooked").plain == "✻ Cooked for 42s"
    assert len(DONE_VERBS) == 8
    print("done_line:", repr(done_line(62, verb="Baked").plain))
    _st = status_text("auto", 1234, 56)
    assert _st.plain.strip() == "auto  ·  1.2k in  ·  56 out", _st.plain
    assert _st.no_wrap is True
    assert status_text("bogus").spans[0].style == "yellow"
    print("status_text:", repr(_st.plain))
    # 聚合摘要：计数归并 + 单复数 + 首现序；未知名跳过；单句只有一个大写
    assert group_summary(["read_file", "shell"]) == "Read 1 file, ran 1 command"
    assert group_summary(["read_file", "read_file", "shell", "shell", "shell"]) \
        == "Read 2 files, ran 3 commands"
    assert group_summary(["shell", "read_file"]) == "Ran 1 command, read 1 file"
    assert group_summary(["git_status", "git_log"]) == "Ran 2 git commands"
    assert group_summary(["bogus_tool"]) == ""
    assert group_summary([]) == ""
    assert GROUP_MIN == 2
    print("group_summary:", group_summary(["read_file", "read_file", "shell"]))
    print("openx/ui/_helpers.py OK ✓")
