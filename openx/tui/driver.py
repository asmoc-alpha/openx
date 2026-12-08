"""终端驱动的键协议裁剪 —— 让中文/日文/韩文输入法（IME）能往输入行送字。

问题在哪一层
------------

输入行本身与 CJK 无关：``PromptEditor`` 是 ``TextArea``，插入走
``event.character``；``XTermParser`` 对 ``你好`` 与对 ``ab`` 一样产出带
``character`` 的 ``Key`` 事件。实测（``run_test`` 与真 pty）逐条成立：
键入、退格、光标跨 CJK 移动、按**格**（2 列）软折行、括号粘贴、kitty
``CSI-u`` 带文本参数，全部正常。

坏的是**我们向终端要了什么**。Textual 8.x 的 ``LinuxDriver`` 启动时推：

    \\x1b[>25u            # DISAMBIGUATE(1) | REPORT_ALL_KEYS(8) | REPORT_ASSOCIATED_TEXT(16)

见 ``textual/drivers/linux_driver.py`` 的 ``start_application_mode``。其中
**flag 8 把每个可打印键都改走 ``CSI-u`` 而不是裸 UTF-8**。只实现了 flag 8、
没实现 flag 16（关联文本）的终端——按 kitty 键盘协议渐进增强的常见形态，
iTerm2 等属于此类——此时 IME 上屏的那串字**没有可承载的位置**：终端只能
按原始键码上报，应用侧于是"什么都没收到"。用户看到的现象是 ASCII 打得进、
中文一个不落，正是"敲不进去字"。

修法：只保留 flag 1（消歧义）。flag 1 只让**带修饰键的键**变成 ``CSI-u``，
裸文本照旧走 UTF-8——这正是输入法需要的通道；而 OpenX 唯一需要的扩展键
（``Shift+Enter``，见 ``tui/prompt.py``）恰恰由 flag 1 提供。实测裁剪后
``\\x1b[13;2u`` 仍插入换行、裸 UTF-8 与 ``CSI-u`` 文本参数仍逐字进入编辑器。
OpenX 的其它键位（``Ctrl+Q/R/T/O`` 是控制字节，``Alt+0…9`` 是 ESC 前缀）
本来就不经过 flag 8/16，语义不变。

上游没有"部分 flag"的开关，只有一刀切的 ``TEXTUAL_DISABLE_KITTY_KEY``（连
flag 1 一起关，``Shift+Enter`` 随之失效）。所以这里在驱动层就地裁剪。

与另外两个 IME 问题无关的部分
------------------------------

- **候选窗位置**：由 ``TextArea`` 自己写 ``app.cursor_position`` 承担（上游
  #1469 / #3408），本模块不碰。
- **Windows**：win32 驱动不发这套序列，它的 IME 缺陷是 ``EventMonitor.run``
  里 ``VK=0 + 修饰键`` 的过滤器（上游 #6667），改它要整段复制上游方法，
  故不动；:func:`driver_class` 在 Windows 上返回 ``None`` 交回框架自选。

开关
----

``OPENX_TUI_KEYS``：

- ``disambiguate``（默认）——只要 flag 1，裸文本走 UTF-8，IME 可用；
- ``all``——上游原样（flag 25），终端完全实现协议时功能最多；
- ``off``——不推任何 flag，最保守的逃生门（``Shift+Enter`` 失效，退到
  ``Ctrl+J`` / ``Alt+Enter``，同样是 ``prompt.py`` 文档里的可靠键）。
"""

from __future__ import annotations

import os
import re
import sys

#: kitty 键盘协议的 flag 位（``https://sw.kovidgoyal.net/kitty/keyboard-protocol/``）
KITTY_DISAMBIGUATE = 0b0000_0001
KITTY_REPORT_ALL_KEYS = 0b0000_1000
KITTY_REPORT_ASSOCIATED_TEXT = 0b0001_0000

#: 默认保留的位：只要消歧义。理由见模块 docstring。
KEEP_ALWAYS = KITTY_DISAMBIGUATE

#: 输入法的"敌人"：把裸文本改道 CSI-u（8）、以及随之而来的关联文本（16）。
IME_HOSTILE = KITTY_REPORT_ALL_KEYS | KITTY_REPORT_ASSOCIATED_TEXT

#: 三种模式（``OPENX_TUI_KEYS`` 的取值）
MODES = ("disambiguate", "all", "off")
DEFAULT_MODE = "disambiguate"

#: 只匹配 kitty 协议的 **push** 序列：``\x1b[>1u`` / ``\x1b[>25;3u``。
#: pop（``\x1b[<u``）、``\x1b[=1u``（set，行内实现用）与 modifyOtherKeys
#: （``\x1b[>4;2m``，结尾是 ``m``）都不在此列——它们的 ``>`` 后面不是纯数字+``u``。
_PUSH = re.compile(r"\x1b\[>([0-9]+)((?:;[0-9]+)*)u")


def mode() -> str:
    """当前模式：``OPENX_TUI_KEYS`` 的值，认不出的一律回落到默认。"""
    value = (os.environ.get("OPENX_TUI_KEYS") or "").strip().lower()
    return value if value in MODES else DEFAULT_MODE


def sanitize(chunk: str, mode_name: str | None = None) -> str:
    """把一块**输出**里的 kitty push 序列按模式改写。

    纯函数、不碰终端 —— 这是本模块全部可测性的所在。只动 push 序列，
    其余字节（SGR、光标、鼠标、括号粘贴、``\\x1b[<u``）原样透传：
    写屏路径上的每次调用都必须是**无损**的，否则界面会花。
    """
    mode_name = mode_name or mode()
    if mode_name == "all" or "\x1b[>" not in chunk:
        return chunk

    def _rewrite(match: re.Match[str]) -> str:
        if mode_name == "off":
            return ""  # 不推：终端保持默认键报方式
        flags = (int(match.group(1)) & ~IME_HOSTILE) | KEEP_ALWAYS
        return f"\x1b[>{flags}{match.group(2)}u"

    return _PUSH.sub(_rewrite, chunk)


#: 按平台缓存生成结果：``driver_class()`` 每次都返回**同一个类对象**。
#: 不缓存的话每次调用都新造一个类，``app.driver_class is driver_class()``
#: 这类同一性判断（测试、以及将来可能的 isinstance 检查）会无声失效。
_CACHE: dict[str, type | None] = {}


def driver_class() -> type | None:
    """本平台用的驱动类：posix 返回裁剪版，其余（含导入失败）返回 ``None``。

    ``None`` 的语义是"交回 Textual 自选"（``App.driver_class = ... or
    get_driver_class()``）。Windows 走 win32 驱动，不发这套序列，不该被
    换掉；``textual.drivers.linux_driver`` 在 Windows 上本身也 import 不了
    （顶层 import ``termios``），所以先看平台再导入。
    """
    key = sys.platform
    if key not in _CACHE:
        _CACHE[key] = _build_driver_class()
    return _CACHE[key]


def _build_driver_class() -> type | None:
    if sys.platform == "win32":  # pragma: no cover - 平台分支，CI 跑不到
        return None
    try:
        from textual.drivers.linux_driver import LinuxDriver
    except ImportError:  # pragma: no cover - textual 版本变动
        return None
    return _make_driver(LinuxDriver)


def _make_driver(base: type) -> type:
    """以 *base* 为基生成裁剪驱动。

    生成而不是写死一个 ``class OpenXLinuxDriver(LinuxDriver)``：模块顶层就
    不该 import ``termios``——``openx.tui.__init__`` 承诺"textual 只在需要时
    导入"，非 TUI 路径的 import 成本与失败面必须是零（见该模块 docstring）。
    """

    class OpenXTerminalDriver(base):  # type: ignore[misc, valid-type]
        """把 kitty push 裁到输入法能用的那几位（见模块 docstring）。"""

        def write(self, data: str) -> None:
            # 快路径：绝大多数写屏数据里没有 ">"，正则根本不必编译/匹配。
            if "\x1b[>" in data:
                data = sanitize(data)
            super().write(data)

    OpenXTerminalDriver.__name__ = "OpenXTerminalDriver"
    OpenXTerminalDriver.__qualname__ = "OpenXTerminalDriver"
    return OpenXTerminalDriver


__all__ = [
    "DEFAULT_MODE",
    "IME_HOSTILE",
    "KEEP_ALWAYS",
    "KITTY_DISAMBIGUATE",
    "KITTY_REPORT_ALL_KEYS",
    "KITTY_REPORT_ASSOCIATED_TEXT",
    "MODES",
    "driver_class",
    "mode",
    "sanitize",
]
