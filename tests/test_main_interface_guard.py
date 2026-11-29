"""界面裁决（``openx/main.py::_resolve_interface``）：谁走 TUI、谁不该被拦。

回归背景：TUI 还是可选界面（``--tui``）时，serve / 单次查询与它互斥是合理的
——用户点名要全屏 app，却又让另一条路径去占 stdout，只能报错。TUI 转正为
**默认**界面后这条判据反了：``not args.inline`` 不再等于"用户点了 TUI"，而是
"用户没加 ``--inline``"，于是 ``openx serve`` 与 ``openx "fix it"`` 双双
exit 2——包括 CI 与脚本里最常见的单次查询用法，以及 README / ``--help`` epilog
自己推荐的那几条命令。

现在：serve 与 prompt 在 ``main`` 里先于界面分派被分流，从进不了 TUI；终端
检查只覆盖"要真起 TUI"的路径。判 tty 的真实调用点在 ``main``，这里穷举优先级
表（tty 由参数注入）。
"""

import pytest

from openx.main import _resolve_interface, _rewrite_serve_argv, parse_args


def _resolve(argv, *, tty=True):
    """``main`` 的前两步（serve 子命令改写 → 解析 → 界面裁决），返回 args。"""
    args = parse_args(_rewrite_serve_argv(argv))
    _resolve_interface(args, tty=tty)
    return args


class TestNoInterfaceConflict:
    """serve / 单次查询不再被判成"与 TUI 互斥"。"""

    def test_serve_is_allowed(self, capsys):
        """``openx serve``：不进 TUI、不报错、也不被改写成行内。"""
        args = _resolve(["serve"])
        assert args.serve is True
        assert args.inline is False
        assert capsys.readouterr().err == ""

    def test_serve_flag_is_allowed(self, capsys):
        """``--serve``（子命令改写后的形态）同样放行。"""
        args = _resolve(["--serve", "--port", "9000"])
        assert args.inline is False
        assert capsys.readouterr().err == ""

    def test_prompt_is_allowed(self, capsys):
        """``openx "fix it"``：单次查询照常走，不需要 ``--inline``。"""
        args = _resolve(["fix all type errors"])
        assert args.prompt == "fix all type errors"
        assert args.inline is False
        assert capsys.readouterr().err == ""

    def test_prompt_is_allowed_without_tty(self, capsys):
        """CI/管道里的单次查询：非 TTY 也不该被拉去做行内、更不该报错。"""
        args = _resolve(["hello"], tty=False)
        assert args.inline is False
        assert capsys.readouterr().err == ""

    def test_serve_needs_no_tty(self, capsys):
        """``openx serve`` 跑在无终端的容器里是常态。"""
        args = _resolve(["serve"], tty=False)
        assert args.inline is False
        assert capsys.readouterr().err == ""

    def test_old_error_message_is_gone(self, capsys):
        """旧报错文案彻底消失（防止那行 exit 2 被顺手加回来）。"""
        _resolve(["serve"])
        _resolve(["a prompt"])
        err = capsys.readouterr().err
        assert "cannot be combined" not in err


class TestTuiPath:
    """真正要起 TUI 的那条路径：保留非 TTY 回落行内。"""

    def test_plain_tty_keeps_tui(self, capsys):
        args = _resolve([])
        assert args.inline is False
        assert capsys.readouterr().err == ""

    def test_non_tty_falls_back_inline(self, capsys):
        args = _resolve([], tty=False)
        assert args.inline is True
        assert "falling back to the inline REPL" in capsys.readouterr().err

    def test_explicit_tui_still_probed_for_tty(self, capsys):
        """``--tui`` 是兼容别名：tty 有就用 TUI，没有仍回落（不 exit 2）。"""
        args = _resolve(["--tui"], tty=True)
        assert args.inline is False
        assert args.tui is True

        args = _resolve(["--tui"], tty=False)
        assert args.inline is True
        assert "falling back" in capsys.readouterr().err


class TestInlineEscapeHatch:
    """``--inline`` 显式选择行内：永不改写成别的界面。"""

    @pytest.mark.parametrize(
        "argv",
        [["--inline"], ["--inline", "a prompt"], ["--inline", "serve"]],
    )
    def test_inline_wins_with_tty_and_without(self, argv):
        for tty in (True, False):
            args = _resolve(argv, tty=tty)
            assert args.inline is True

    def test_inline_with_tui_warns_but_does_not_exit(self, capsys):
        args = _resolve(["--inline", "--tui"])
        assert args.inline is True
        assert "--inline wins" in capsys.readouterr().err


class TestExplicitTuiAlongsideOtherSurfaces:
    """显式 ``--tui`` 混在 serve/prompt 里：提醒一句被忽略，不挡住命令。"""

    def test_tui_with_prompt_warns(self, capsys):
        args = _resolve(["--tui", "fix it"])
        assert args.inline is False
        err = capsys.readouterr().err
        assert "--tui is ignored" in err
        assert "cannot be combined" not in err

    def test_tui_with_serve_warns(self, capsys):
        args = _resolve(["--serve", "--tui"])
        assert args.serve is True
        assert "--tui is ignored" in capsys.readouterr().err
