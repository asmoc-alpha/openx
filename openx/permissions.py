"""Permission system for OpenX tools.

Three permission tiers:
- ALLOW: always allowed
- ASK: ask user before executing
- DENY: always blocked (dangerous operations)

Permission rules can be persisted to ``~/.openx/settings.json`` under
``permissions.allow`` and ``permissions.deny`` lists.  Rules support
wildcard matching against ``ToolName(args)`` strings.

权限包（approval packages）
==========================
一次执行（run）里需要审批的调用先按**相似族**聚成"包"：同族的 N 条调用只
弹一次窗、正文列出全部成员，用户按一次"同意相似命令"就放行整包，并在
**本次 run 内**对该族后续调用免问（:class:`RunGrants`，内存态、不落盘）。

族的判据（:func:`family_key`，即"相似"的定义）：
- ``shell`` / ``bash`` / ``run_shell`` → argv[0]（跳过 ``FOO=1`` 前缀）：
  ``shell:git``；
- ``write_file`` / ``edit_file`` → 目标文件的所在目录：
  ``edit_file:openx/services``；
- 其余工具（含 MCP / 插件工具）→ 工具名本身。

两个**不可**被权限包放宽的东西：高危命令（``is_high_risk``，任何模式永远
逐条弹窗）与 PreToolUse hooks 的否决——前者是 ③ 站、后者在 ④ 站，都排在
放宽站（⑥）之前。存储规则（``permissions.allow``）与 run 批准集是两条独立
通道：前者落盘跨会话，后者只活在这一次执行里。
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

import fnmatch
import json
import os
import re
import shlex
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import NamedTuple, Optional


class PermissionLevel(Enum):
    """Permission levels for tool execution."""

    ALLOW = "allow"  # always allowed
    ASK = "ask"  # ask user before executing
    DENY = "deny"  # always blocked


@dataclass
class Permission:
    """A permission check for a tool execution."""

    level: PermissionLevel
    reason: str = ""

    @classmethod
    def allow(cls) -> "Permission":
        return cls(level=PermissionLevel.ALLOW)

    @classmethod
    def ask(cls, reason: str = "") -> "Permission":
        return cls(level=PermissionLevel.ASK, reason=reason)

    @classmethod
    def deny(cls, reason: str) -> "Permission":
        return cls(level=PermissionLevel.DENY, reason=reason)


# ── persisted rules ─────────────────────────────────────────────


@dataclass
class PermissionRules:
    """Manage stored allow/deny rules with wildcard matching.

    Rules are persisted in ``~/.openx/settings.json``::

        {
          "permissions": {
            "allow": ["shell(npm test)", "edit_file(*.py)"],
            "deny": ["shell(rm *)", "shell(sudo *)"]
          }
        }

    Patterns use shell-style globbing (``*`` matches anything,
    ``?`` matches a single character).
    """

    allow: list[str] = field(default_factory=list)
    deny: list[str] = field(default_factory=list)

    # ── persistence ──────────────────────────────────────────

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "PermissionRules":
        """Load rules from settings.json.  Returns empty rules if none exist."""
        path = path or Path.home() / ".openx" / "settings.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, FileNotFoundError):
            return cls()
        perms = data.get("permissions", {})
        return cls(
            allow=list(perms.get("allow", [])),
            deny=list(perms.get("deny", [])),
        )

    def save(self, path: Optional[Path] = None) -> None:
        """Persist current rules to settings.json, merging with existing data."""
        path = path or Path.home() / ".openx" / "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        # Read-modify-write to preserve other keys
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, FileNotFoundError):
            data = {}
        data["permissions"] = {
            "allow": self.allow,
            "deny": self.deny,
        }
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")

    # ── matching ─────────────────────────────────────────────

    def check(
        self, tool_name: str, args_summary: str = ""
    ) -> Optional[PermissionLevel]:
        """Check stored rules for a match.

        Returns:
            ``PermissionLevel.ALLOW`` if an allow rule matches,
            ``PermissionLevel.DENY`` if a deny rule matches,
            ``None`` if no rule matches (fall through to interactive prompt).
        """
        target = f"{tool_name}({args_summary})" if args_summary else tool_name

        # Deny rules checked first (they take precedence)
        for pattern in self.deny:
            if fnmatch.fnmatch(target, pattern):
                return PermissionLevel.DENY

        # Allow rules
        for pattern in self.allow:
            if fnmatch.fnmatch(target, pattern):
                return PermissionLevel.ALLOW

        return None  # no stored rule → ask interactively

    def add_allow(self, pattern: str) -> None:
        """Add an allow pattern and persist."""
        if pattern not in self.allow:
            self.allow.append(pattern)
            self.save()

    def add_deny(self, pattern: str) -> None:
        """Add a deny pattern and persist."""
        if pattern not in self.deny:
            self.deny.append(pattern)
            self.save()

    def remove(self, pattern: str) -> bool:
        """Remove a pattern from whichever list it's in.  Returns True if found."""
        for lst in (self.allow, self.deny):
            if pattern in lst:
                lst.remove(pattern)
                self.save()
                return True
        return False

    def format_rules(self) -> str:
        """Return a human-readable summary of current rules."""
        lines = ["[bold]Permission Rules[/bold]\n"]
        if self.allow:
            lines.append("[green]Allow:[/green]")
            for p in self.allow:
                lines.append(f"  ✓ {p}")
        if self.deny:
            lines.append("[red]Deny:[/red]")
            for p in self.deny:
                lines.append(f"  ✗ {p}")
        if not self.allow and not self.deny:
            lines.append("[dim](no stored rules — all ASK tools prompt interactively)[/dim]")
        return "\n".join(lines)


def check_command_danger(command: str, dangerous_patterns: list[str]) -> tuple[bool, str]:
    """Check if a shell command matches any dangerous patterns.

    Returns (is_dangerous, matched_pattern).
    """
    # Normalize: strip leading/trailing whitespace, collapse spaces
    normalized = " ".join(command.split())

    for pattern in dangerous_patterns:
        if pattern in normalized:
            return True, pattern
    return False, ""


# ── 权限包：相似族 / 裁决应答 / run 批准集 ────────────────────────


class PermissionAnswer(NamedTuple):
    """一次审批裁决：``(approved, remember, package)``。

    三个字段的语义互不重叠：

    - ``remember``：落盘存储规则（"不再询问"，跨会话）；
    - ``package``：批准**整个权限包**——本次执行内同族调用一律免问
      （内存态，随 run 结束丢弃）。

    **线格式保持向后兼容**：既有实现与调用方约定的返回值是
    ``(approved, remember)`` 二元组（``assembly.admitter_from_console``、
    serve 桥自检、TUI 测试都在按二元组断言）。所以界面层用
    :meth:`as_tuple` 回落成二元组，**只有**选中包批准时才多出第三个元素。
    :meth:`from_value` 则把任意形态（2/3 元组、dict、None）归一。
    """

    approved: bool
    remember: bool = False
    package: bool = False

    @classmethod
    def from_value(cls, value: object) -> "PermissionAnswer":
        """归一任意 prompter 返回值。缺字段按缺省（拒绝 / 不记住 / 不打包）。"""
        if isinstance(value, cls):
            return value
        if isinstance(value, dict):
            return cls(
                bool(value.get("approved", False)),
                bool(value.get("remember", False)),
                bool(value.get("package", False)),
            )
        if isinstance(value, (tuple, list)):
            items = list(value) + [False, False, False]
            return cls(bool(items[0]), bool(items[1]), bool(items[2]))
        return cls(bool(value))

    def as_tuple(self) -> tuple:
        """回落成既有二元组契约；带包批准时才给三元组。"""
        if self.package:
            return (self.approved, self.remember, self.package)
        return (self.approved, self.remember)


#: 「命令族」工具：族键取 argv[0]（跳过前导 ``FOO=1`` 环境变量赋值）。
_SHELLISH_TOOLS = frozenset({"shell", "bash", "run_shell"})

#: 写入类工具：族键取目标文件的所在目录。
_FILE_TOOLS = frozenset({"write_file", "edit_file"})

_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

#: 权限包正文里最多列出多少个同族成员（其余折叠成一行 ``… +N more``）。
MAX_PACKAGE_MEMBERS = 5


def _first_word(command: str) -> str:
    """命令 → 首词（跳过 ``FOO=1`` 前缀；引号不平衡时退回朴素切分）。"""
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    for token in tokens:
        if _ENV_ASSIGN_RE.match(token):
            continue
        return os.path.basename(token) or token
    return ""


def family_key(tool_name: str, args: Optional[dict]) -> str:
    """一次调用 → 「相似族」键（权限包的成员判据）。

    这就是"相似命令"的定义，只此一处：

    - ``shell`` 族看**首词**：``git status`` / ``git diff`` / ``git log``
      同属 ``shell:git``——它们是同一类动作，一次批准对用户是同一个决定；
    - 写入类的族看**目录**：同一目录下的连续编辑是同一件事，
      跨目录则重新问；
    - 其余工具以工具名为族（每个工具就是一种动作，没有更细的相似度信号）。
    """
    name = (tool_name or "").strip().lower()
    args = args if isinstance(args, dict) else {}
    if name in _SHELLISH_TOOLS:
        return f"{name}:{_first_word(str(args.get('command') or ''))}"
    if name in _FILE_TOOLS:
        path = ""
        for key in ("file_path", "path"):
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                path = value.strip()
                break
        return f"{name}:{os.path.dirname(path) or '.'}"
    return name


def family_label(family: str) -> str:
    """族键 → 给人看的短标签（选项文案 / ``/permissions`` 展示用）。"""
    family = family or ""
    if ":" not in family:
        return family or "tool"
    head, _, tail = family.partition(":")
    if head in _SHELLISH_TOOLS:
        return tail or head
    if head in _FILE_TOOLS:
        return f"{head} in {tail or '.'}"
    return family


def package_option_label(label: str, size: int) -> str:
    """权限包选项的**唯一**措辞源（四处界面共用，测试只钉这一份）。"""
    if size > 1:
        return f'Yes, allow all {size} similar "{label}" calls this run'
    return f'Yes, allow all "{label}" calls this run'


@dataclass
class PackageGrant:
    """一次 run 内被批准的权限包（内存态事实，随 run 结束丢弃）。"""

    family: str
    label: str = ""
    size: int = 1
    members: list[str] = field(default_factory=list)
    mode: str = ""
    granted_at: float = 0.0


class RunGrants:
    """**本次执行**（一条用户消息 → 最终回复）的权限包批准集。

    与 :class:`PermissionRules` 的分工是刻意的两条通道：

    - ``PermissionRules``：用户落盘的持久规则，跨会话生效；
    - ``RunGrants``：用户在某次弹窗里按下的"同意相似命令"，只对**这一次
      执行**有效——新 run 开始即清空（``ToolExecutor.begin_run``），
      既不加宽到下一个请求，也不写进 settings.json。

    子代理各自持有自己的实例：父批批准的包不泄漏给子代理（父从未把子
    代理的命令摆到用户面前），子代理批的也不回传。这与"父子共享
    ``PermissionRules``"的现状并不矛盾——那是**同一份用户决定**的双向
    传播，而包的批准是对**具体成员清单**的授权。
    """

    def __init__(self, grants: Optional[dict] = None) -> None:
        self._grants: dict[str, PackageGrant] = dict(grants or {})

    def __len__(self) -> int:
        return len(self._grants)

    def __contains__(self, family: object) -> bool:
        return bool(family) and family in self._grants

    def has(self, family: str) -> bool:
        """该族在本次执行内是否已被批准（⑥ 站据此放宽到 ALLOW_SESSION）。"""
        return family in self

    def get(self, family: str) -> Optional[PackageGrant]:
        return self._grants.get(family)

    def grant(
        self,
        family: str,
        *,
        label: str = "",
        size: int = 1,
        members: Optional[list[str]] = None,
        mode: str = "",
    ) -> PackageGrant:
        """记一次包批准（重复批准同族时覆盖为最新一次）。"""
        grant = PackageGrant(
            family=family,
            label=label or family_label(family),
            size=max(int(size or 1), 1),
            members=list(members or []),
            mode=mode,
            granted_at=time.time(),
        )
        self._grants[family] = grant
        return grant

    def clear(self) -> None:
        """新 run 开始：忘记所有包批准（寿命止于本次执行）。"""
        self._grants.clear()

    def entries(self) -> list[PackageGrant]:
        """按批准时间排序的快照（渲染只读拷贝，不暴露内部字典）。"""
        return sorted(self._grants.values(), key=lambda g: g.granted_at)

    def format_grants(self) -> str:
        """``/permissions`` 用的可读小结；空集返回空串。"""
        entries = self.entries()
        if not entries:
            return ""
        lines = ["[bold]Run packages[/bold] [dim](this run only)[/dim]"]
        for grant in entries:
            lines.append(
                f"  ⧉ {grant.label} — {grant.size} call(s) approved"
                f" [dim]({grant.family})[/dim]"
            )
        return "\n".join(lines)


if __name__ == "__main__":
    import tempfile

    # Permission 工厂
    assert Permission.allow().level is PermissionLevel.ALLOW
    assert Permission.ask("confirm?").level is PermissionLevel.ASK
    assert Permission.deny("danger").level is PermissionLevel.DENY

    # PermissionRules.check 通配符匹配（load/save 用临时 settings，不碰真实 home）
    with tempfile.TemporaryDirectory() as _td:
        _settings = Path(_td) / "settings.json"
        _rules = PermissionRules(
            allow=["shell(npm test)", "read_file(*)"],
            deny=["shell(rm *)"],
        )
        _rules.save(path=_settings)
        _loaded = PermissionRules.load(path=_settings)
        assert _loaded.check("shell", "npm test") is PermissionLevel.ALLOW
        assert _loaded.check("shell", "rm -rf /") is PermissionLevel.DENY
        assert _loaded.check("read_file", "any/file.py") is PermissionLevel.ALLOW
        assert _loaded.check("shell", "ls -la") is None  # 无规则 → 交互式询问

    # check_command_danger
    _dangerous, _pat = check_command_danger("  sudo  rm -rf  / ", ["mkfs.", "rm -rf"])
    assert _dangerous and _pat == "rm -rf"
    assert check_command_danger("ls -la", ["rm -rf"]) == (False, "")

    # 权限包：相似族判据（首词族）
    assert family_key("shell", {"command": "git status"}) == "shell:git"
    assert family_key("shell", {"command": "/usr/bin/git diff"}) == "shell:git"
    assert family_key("shell", {"command": "FOO=1 BAR=2 npm test"}) == "shell:npm"
    assert family_key("shell", {"command": 'git "unbalanced'}) == "shell:git"  # shlex 失败退回
    assert family_key("bash", {"command": ""}) == "bash:"
    assert family_key("edit_file", {"file_path": "openx/services/x.py"}) == (
        "edit_file:openx/services"
    )
    assert family_key("write_file", {"file_path": "notes.md"}) == "write_file:."
    assert family_key("task", {"description": "x"}) == "task"
    assert family_key("mcp__github__create_issue", {}) == "mcp__github__create_issue"
    assert family_key("shell", None) == "shell:"

    # 族标签 / 选项措辞（单一真源）
    assert family_label("shell:git") == "git"
    assert family_label("edit_file:openx/services") == "edit_file in openx/services"
    assert family_label("task") == "task"
    assert package_option_label("git", 3) == (
        'Yes, allow all 3 similar "git" calls this run'
    )
    assert package_option_label("git", 1) == 'Yes, allow all "git" calls this run'

    # PermissionAnswer：归一任意形态 + 二元组回落（向后兼容）
    assert PermissionAnswer.from_value((True, True)) == PermissionAnswer(True, True, False)
    assert PermissionAnswer.from_value((True, False, True)).package is True
    assert PermissionAnswer.from_value({"approved": True, "package": True}).package is True
    assert PermissionAnswer.from_value(None) == (False, False, False)
    assert PermissionAnswer(True, True).as_tuple() == (True, True)
    assert PermissionAnswer(True, False, True).as_tuple() == (True, False, True)

    # RunGrants：run 作用域内存态
    _grants = RunGrants()
    assert not _grants.has("shell:git") and len(_grants) == 0
    _g = _grants.grant("shell:git", size=3, members=["git status", "git diff"], mode="auto")
    assert _grants.has("shell:git") and _g.label == "git" and _g.size == 3
    assert [e.family for e in _grants.entries()] == ["shell:git"]
    assert "shell:git" in _grants.format_grants()
    _grants.clear()
    assert not _grants.has("shell:git") and _grants.format_grants() == ""

    print("openx/permissions.py OK ✓")
