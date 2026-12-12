"""权限弹窗的选项序——四处界面（行内弹窗 / 流式嵌板 / 全屏 TUI / Web）
共用的一份真源。

次序即安全语义
==============
*允许一次 / 不再询问 / 同意相似命令 / 拒绝*。默认选中项永远是**允许一次**
（最小授权），"不再询问"与"同意相似命令"依次排在它下面：多按一次 ``↓``
落到的是更宽一点的授权，而不是把拒绝按成放行。

三种"同意"互不重叠（见 ``permissions.PermissionAnswer``）：

- ``remember``：落盘存储规则，跨会话；
- ``package``：批准**本 run** 的同族调用（权限包，内存态）；
- 两者都没有：只放行这一次。

``package`` 缺省（``None``）时只出两项/三项——即权限包之前的既有菜单，
因此所有按老签名调用 ``ask_permission`` 的地方行为逐字不变。
"""

from __future__ import annotations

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

from typing import Optional

from ...permissions import PermissionAnswer

#: 选项值。各处界面把选中的 value 原样交给
#: :meth:`PermissionsAnswer.as_tuple <openx.permissions.PermissionAnswer.as_tuple>`。
ALLOW_ONCE = PermissionAnswer(approved=True, remember=False)
ALLOW_REMEMBER = PermissionAnswer(approved=True, remember=True)
ALLOW_PACKAGE = PermissionAnswer(approved=True, remember=False, package=True)
DENY = PermissionAnswer(approved=False, remember=False)


def permission_options(
    package: Optional[dict] = None,
    args_summary: str = "",
    can_remember: bool = True,
) -> list[tuple[str, PermissionAnswer]]:
    """构建 ``(label, answer)`` 选项列表。

    - ``args_summary`` 为空 → 没有可落规则的匹配串，"不再询问"不出现；
    - ``can_remember=False``（manual 模式）→ 隐藏落盘选项，**但**权限包选项
      照旧出现：manual 的语义是"不接受缓存规则"，而不是"不接受你当场批准
      的这一批相似命令"；
    - ``package`` 的文案（``option``）由 executor 生成，此处照抄。
    """
    options: list[tuple[str, PermissionAnswer]] = [("Yes, allow once", ALLOW_ONCE)]
    if args_summary and can_remember:
        options.append(("Yes, and don't ask again for this", ALLOW_REMEMBER))
    label = package.get("option") if isinstance(package, dict) else ""
    if label:
        options.append((str(label), ALLOW_PACKAGE))
    options.append(("No, don't run", DENY))
    return options


def answer_tuple(value: object) -> tuple:
    """任意 prompter 返回值 → 既有二元组契约（选中包批准时才是三元组）。

    界面层把选中的 value 交回调用方前过这一道：既有消费方（就地解包
    ``approved, remember = …`` 的地方）钉的是二元组，只有"同意相似命令"
    才多出第三位。
    """
    return PermissionAnswer.from_value(value).as_tuple()


__all__ = [
    "ALLOW_ONCE",
    "ALLOW_PACKAGE",
    "ALLOW_REMEMBER",
    "DENY",
    "answer_tuple",
    "permission_options",
]


if __name__ == "__main__":
    # 无包：与权限包之前的菜单逐字一致（含 manual 的隐藏规则）
    assert [lbl for lbl, _ in permission_options()] == [
        "Yes, allow once",
        "No, don't run",
    ]
    assert [lbl for lbl, _ in permission_options(args_summary="ls")] == [
        "Yes, allow once",
        "Yes, and don't ask again for this",
        "No, don't run",
    ]
    assert [lbl for lbl, _ in permission_options(
        args_summary="ls", can_remember=False)] == [
        "Yes, allow once",
        "No, don't run",
    ]

    # 有包：包选项排在拒绝之前、拒绝永远是最后一项
    pkg = {"option": 'Yes, allow all 3 similar "git" calls this run'}
    opts = permission_options(package=pkg, args_summary="git status")
    assert [lbl for lbl, _ in opts] == [
        "Yes, allow once",
        "Yes, and don't ask again for this",
        pkg["option"],
        "No, don't run",
    ]
    assert opts[2][1] is ALLOW_PACKAGE and opts[2][1].package is True
    assert opts[-1][1] == DENY and opts[-1][1].approved is False
    # 选项值仍是可解包的二元组（向后兼容）
    approved, remember = opts[0][1].as_tuple()
    assert approved and not remember

    print("openx/ui/_components/permission_prompt.py OK ✓")
