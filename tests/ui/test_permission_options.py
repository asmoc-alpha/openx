"""权限弹窗的选项序：四处界面（行内 / 流式嵌板 / 全屏 TUI / Web）共用一份真源。

``openx/ui/_components/permission_prompt.py`` 是唯一措辞与次序的产地，本文件
钉住三条不变量：

1. 无包时与权限包之前**逐字一致**（老界面零变化）；
2. 有包时包选项排在"拒绝"之前，拒绝永远是最后一项（多按一次 ↓ 落到更宽
   一点的授权，而不是把拒绝按成放行）；
3. manual 模式隐藏"不再询问"，但**不**隐藏包选项——那是当场授权，不是缓存
   规则。

运行：``python -m pytest tests/ui/test_permission_options.py -q``
"""

from __future__ import annotations

from openx.ui._components.permission_prompt import (
    ALLOW_ONCE,
    ALLOW_PACKAGE,
    ALLOW_REMEMBER,
    DENY,
    permission_options,
)

_PKG = {"option": 'Yes, allow all 3 similar "git" calls this run'}


def _labels(options):
    return [label for label, _value in options]


class TestNoPackage:
    def test_default_menu_is_unchanged(self):
        assert _labels(permission_options()) == [
            "Yes, allow once",
            "No, don't run",
        ]

    def test_remember_needs_a_summary(self):
        assert _labels(permission_options(args_summary="ls")) == [
            "Yes, allow once",
            "Yes, and don't ask again for this",
            "No, don't run",
        ]

    def test_manual_hides_remember(self):
        assert _labels(permission_options(args_summary="ls", can_remember=False)) == [
            "Yes, allow once",
            "No, don't run",
        ]


class TestPackage:
    def test_package_option_sits_above_deny(self):
        opts = permission_options(package=_PKG, args_summary="git status")
        assert _labels(opts) == [
            "Yes, allow once",
            "Yes, and don't ask again for this",
            _PKG["option"],
            "No, don't run",
        ]
        assert opts[2][1] is ALLOW_PACKAGE

    def test_package_option_survives_manual(self):
        """manual 只是不接受缓存规则；当场批准的相似命令仍然可以点。"""
        opts = permission_options(package=_PKG, can_remember=False)
        assert _labels(opts) == ["Yes, allow once", _PKG["option"], "No, don't run"]

    def test_values_carry_distinct_semantics(self):
        opts = permission_options(package=_PKG, args_summary="git status")
        values = [value for _label, value in opts]
        assert values[0] is ALLOW_ONCE
        assert values[1] is ALLOW_REMEMBER and values[1].remember is True
        assert values[2] is ALLOW_PACKAGE and values[2].package is True
        assert values[-1] is DENY and values[-1].approved is False
        # 三个"同意"的语义位互不重叠
        for value in values:
            assert not (value.remember and value.package)

    def test_first_option_is_always_the_narrowest_grant(self):
        for kwargs in ({}, {"args_summary": "ls"},
                       {"package": _PKG}, {"package": _PKG, "args_summary": "ls"}):
            first = permission_options(**kwargs)[0]
            assert first[1] == ALLOW_ONCE
            assert first[1].remember is False and first[1].package is False

    def test_values_still_unpack_as_two_tuple(self):
        """行内/TUI 的既有消费方按二元组解包：不带包时必须还能解。"""
        approved, remember = permission_options()[0][1].as_tuple()
        assert approved is True and remember is False
