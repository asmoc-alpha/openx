"""权限包（approval packages）：相似族聚合、一次批准放行整包、run 作用域。

两层覆盖：

1. **纯判据**（``openx/permissions.py``）：``family_key`` / ``family_label`` /
   ``package_option_label`` / ``PermissionAnswer`` / ``RunGrants``——"相似"的
   定义与选项措辞只此一处。
2. **执行器行为**（``openx/services/tool_executor.py``）：一批同族调用只弹
   一次窗、正文列出全部成员、批准后同批其余与本次 run 后续轮次免问、拒绝
   整包不逐条打扰、高危永远逐条、manual 模式有包无 remember、``begin_run``
   清空。

运行：``python -m pytest tests/services/test_permission_packages.py -q``
"""

from __future__ import annotations

import json

import pytest

from openx.permissions import (
    Permission,
    PermissionAnswer,
    PermissionLevel,
    PermissionRules,
    RunGrants,
    family_key,
    family_label,
    package_option_label,
)
from openx.services.tool_executor import ToolExecutor
from openx.tools.base import Tool, ToolResult


# ── 1. 相似族的判据 ────────────────────────────────────────────────


class TestFamilyKey:
    def test_shell_family_is_the_first_word(self):
        """``git status`` / ``git diff`` / ``git log`` 是同一类动作。"""
        assert family_key("shell", {"command": "git status"}) == "shell:git"
        assert family_key("shell", {"command": "git diff HEAD"}) == "shell:git"
        assert family_key("shell", {"command": "git log -1"}) == "shell:git"

    def test_shell_family_skips_env_prefix_and_path(self):
        assert family_key("shell", {"command": "FOO=1 BAR=2 npm test"}) == "shell:npm"
        assert family_key("shell", {"command": "/usr/bin/git diff"}) == "shell:git"
        # 引号不平衡时退回朴素切分（绝不抛异常）
        assert family_key("shell", {"command": 'git "unbalanced'}) == "shell:git"

    def test_file_family_is_the_directory(self):
        """同目录的连续编辑是同一件事；跨目录重新问。"""
        assert family_key("edit_file", {"file_path": "a/b/x.py"}) == "edit_file:a/b"
        assert family_key("edit_file", {"file_path": "a/b/y.py"}) == "edit_file:a/b"
        assert family_key("write_file", {"file_path": "notes.md"}) == "write_file:."
        assert family_key("write_file", {"path": "a/z.py"}) == "write_file:a"

    def test_other_tools_are_their_own_family(self):
        """其余工具（含 MCP / 插件）没有更细的相似度信号。"""
        assert family_key("task", {"description": "x"}) == "task"
        assert family_key("mcp__github__create_issue", {}) == "mcp__github__create_issue"
        # 缺参数 / None 也不炸
        assert family_key("shell", None) == "shell:"
        assert family_key("", {}) == ""

    def test_outcome_first_word_only(self):
        """否定式反例：不同首词就是不同族（不会过度合包）。"""
        assert family_key("shell", {"command": "git push"}) != family_key(
            "shell", {"command": "rm -rf build"}
        )


class TestLabels:
    def test_family_label_reads_like_a_tool(self):
        assert family_label("shell:git") == "git"
        assert family_label("edit_file:a/b") == "edit_file in a/b"
        assert family_label("task") == "task"
        assert family_label("") == "tool"

    def test_option_label_is_the_single_source(self):
        assert package_option_label("git", 3) == (
            'Yes, allow all 3 similar "git" calls this run'
        )
        assert package_option_label("git", 1) == 'Yes, allow all "git" calls this run'


class TestPermissionAnswer:
    def test_from_value_normalises_every_shape(self):
        assert PermissionAnswer.from_value((True, True)) == PermissionAnswer(True, True)
        assert PermissionAnswer.from_value((True, False, True)).package is True
        assert PermissionAnswer.from_value({"approved": True, "package": True}).package
        assert PermissionAnswer.from_value(None) == (False, False, False)

    def test_as_tuple_keeps_the_old_two_tuple_contract(self):
        """既有调用方（assembly/serve/TUI 测试）按二元组断言：不带包时不变。"""
        assert PermissionAnswer(True, True).as_tuple() == (True, True)
        assert PermissionAnswer(False).as_tuple() == (False, False)
        assert PermissionAnswer(True, False, True).as_tuple() == (True, False, True)


class TestRunGrants:
    def test_grant_then_clear(self):
        grants = RunGrants()
        assert not grants.has("shell:git") and len(grants) == 0
        grant = grants.grant(
            "shell:git", size=3, members=["git status", "git diff"], mode="auto"
        )
        assert grants.has("shell:git") and len(grants) == 1
        assert grant.label == "git" and grant.size == 3 and grant.mode == "auto"
        assert [e.family for e in grants.entries()] == ["shell:git"]
        assert "shell:git" in grants.format_grants()
        grants.clear()
        assert not grants.has("shell:git") and grants.format_grants() == ""

    def test_empty_family_is_never_a_grant(self):
        """空族键不是"批准了一切"——``has("")`` 恒 False。"""
        grants = RunGrants()
        assert not grants.has("") and "" not in grants


# ── 2. 执行器：整批成包 / 一次批准 / run 作用域 ──────────────────


class _PkgTool(Tool):
    """ASK 级探针工具：名字即族键（非 shell / 非文件工具）。"""

    def __init__(self, name: str = "pkg_probe", risk: bool = False):
        self.name = name
        self._risk = risk

    @property
    def permission(self):
        return Permission(level=PermissionLevel.ASK, reason="selftest")

    def is_high_risk(self, args):
        return self._risk

    async def execute(self, **kw):  # noqa: D401 - 探针
        return ToolResult(output=f"ran:{kw.get('key', '')}")


class _RecordingConsole:
    """记录每次弹窗的包视图 / 正文 / can_remember，按剧本回答案。"""

    def __init__(self, *answers):
        self.answers = list(answers) or [(True, False)]
        self.calls: list[dict] = []

    async def ask_permission(
        self, tool_name, reason, details="", args_summary="",
        can_remember=True, diff=None, package=None,
    ):
        self.calls.append({
            "tool": tool_name,
            "details": details,
            "can_remember": can_remember,
            "package": package,
        })
        return self.answers[min(len(self.calls) - 1, len(self.answers) - 1)]


def _executor(console, *, mode="auto", auto_approve=False):
    ex = ToolExecutor(console, auto_approve=auto_approve, mode=mode)
    ex._rules = PermissionRules()  # 忽略用户 settings.json，保证确定性
    return ex


def _batch(tool: str, args_list: list[dict], *, prefix: str = "c"):
    return [
        {
            "id": f"{prefix}{i}",
            "type": "function",
            "function": {"name": tool, "arguments": json.dumps(args)},
        }
        for i, args in enumerate(args_list)
    ]


def _tools(tool: Tool) -> dict:
    return {tool.name: tool}


@pytest.mark.asyncio
class TestBatchPackaging:
    async def test_same_family_asks_once_and_grants_the_run(self):
        console = _RecordingConsole((True, False, True))
        ex = _executor(console)
        tool = _PkgTool()
        prepared = await ex.prepare_batch(
            _batch("pkg_probe", [{"key": "a"}, {"key": "b"}, {"key": "c"}]), _tools(tool)
        )
        assert [pc.pre_result for pc in prepared] == [None, None, None]
        assert all(pc.approved for pc in prepared)
        assert len(console.calls) == 1, "同族一批只许弹一次窗"
        view = console.calls[0]["package"]
        assert view["family"] == "pkg_probe" and view["size"] == 3
        assert view["option"] == 'Yes, allow all 3 similar "pkg_probe" calls this run'
        # 正文列出全部成员 + 一行包摘要
        details = console.calls[0]["details"]
        assert details.count("+ ") >= 2
        assert "3 similar calls" in details
        assert ex.packages.has("pkg_probe")

    async def test_later_rounds_of_the_same_run_stay_quiet(self):
        console = _RecordingConsole((True, False, True))
        ex = _executor(console)
        tool = _PkgTool()
        await ex.prepare_batch(_batch("pkg_probe", [{"key": "a"}]), _tools(tool))
        await ex.prepare_batch(_batch("pkg_probe", [{"key": "b"}]), _tools(tool))
        assert len(console.calls) == 1, "本 run 内同族免问"

    async def test_begin_run_forgets_every_grant(self):
        console = _RecordingConsole((True, False, True))
        ex = _executor(console)
        tool = _PkgTool()
        await ex.prepare_batch(_batch("pkg_probe", [{"key": "a"}]), _tools(tool))
        assert ex.packages.has("pkg_probe")
        ex.begin_run()
        assert not ex.packages.has("pkg_probe")
        await ex.prepare_batch(_batch("pkg_probe", [{"key": "b"}]), _tools(tool))
        assert len(console.calls) == 2, "新 run 必须重新征求同意"

    async def test_deny_package_denies_siblings_without_asking(self):
        console = _RecordingConsole((False, False))
        ex = _executor(console)
        tool = _PkgTool()
        prepared = await ex.prepare_batch(
            _batch("pkg_probe", [{"key": "a"}, {"key": "b"}, {"key": "c"}]), _tools(tool)
        )
        assert not any(pc.approved for pc in prepared)
        assert "declined together with" in prepared[1].pre_result.error
        assert len(console.calls) == 1, "拒绝整包后同族成员不得再弹"

    async def test_different_families_are_separate_packages(self):
        console = _RecordingConsole((True, False, True), (True, False, True))
        ex = _executor(console)
        shellish = _PkgTool(name="shell")
        prepared = await ex.prepare_batch(
            _batch("shell", [{"command": "git status"}, {"command": "ls -la"}]),
            _tools(shellish),
        )
        assert all(pc.approved for pc in prepared)
        assert [c["package"]["family"] for c in console.calls] == [
            "shell:git", "shell:ls",
        ]

    async def test_high_risk_member_is_never_skipped_by_the_package(self):
        """③ 站先于 ⑥ 站：同一族里高危那条照样单独弹窗。"""
        console = _RecordingConsole((True, False, True), (True, False))
        ex = _executor(console)
        tool = _PkgTool(name="shell")
        # 高危由工具自声明（is_high_risk），这里用一个"整族高危"的探针
        tool_risk = _PkgTool(name="shell", risk=True)
        await ex.prepare_batch(
            _batch("shell", [{"command": "git status"}]), _tools(tool)
        )
        assert ex.packages.has("shell:git")
        await ex.prepare_batch(
            _batch("shell", [{"command": "git status"}]), _tools(tool_risk)
        )
        assert len(console.calls) == 2, "高危永不放宽"

    async def test_high_risk_call_is_never_offered_a_package(self):
        """高危弹窗里**没有**"同意相似命令"：一次点击不能给危险开族规。

        否则 `rm -rf build` 的弹窗上按一下，就把 `shell:rm` 放宽到整个 run，
        后续 `rm notes.txt` 静默放行——那正是文档里"高危永不打包"的反面。
        """
        console = _RecordingConsole((True, False, True))
        ex = _executor(console)
        risky = _PkgTool(name="rm", risk=True)
        await ex.prepare_batch(_batch("rm", [{"key": "a"}]), _tools(risky))
        assert console.calls[0]["package"] is None, "高危不提供包选项"
        assert not ex.packages.has("rm"), "危险调用不得立族规"

    async def test_high_risk_member_is_not_listed_in_the_package(self):
        """同族高危成员不出现在别人的包清单里（它还会单独问一次）。"""
        console = _RecordingConsole((True, False, True), (True, False))
        ex = _executor(console)
        # 同族「shell:git」两条，第二条高危（用同一个工具对象按参数判定）
        tool = _PkgTool(name="shell")
        tool.is_high_risk = lambda args: args.get("command") == "git push --force"
        prepared = await ex.prepare_batch(
            _batch("shell", [
                {"command": "git status"},
                {"command": "git push --force"},
            ]), _tools(tool),
        )
        first = console.calls[0]["package"]
        assert first["size"] == 1, "高危成员不计入包规模"
        assert [m["line"] for m in first["members"]] == ["git status"]
        assert len(console.calls) == 2, "高危那条仍然单独弹窗"
        assert console.calls[1]["package"] is None
        # 第二条按剧本"允许这一次"，但没有立族规
        assert prepared[1].approved and not ex.packages.has("shell:git push --force")

    async def test_package_bit_from_a_risky_client_is_downgraded(self):
        """纵深防御：高危调用即便回了 package 位，也只当"这一次"。"""
        console = _RecordingConsole((True, False, True))
        ex = _executor(console)
        risky = _PkgTool(name="rm", risk=True)
        prepared = await ex.prepare_batch(
            _batch("rm", [{"key": "a"}]), _tools(risky)
        )
        assert prepared[0].approved, "这一次仍被允许"
        assert not ex.packages.has("rm"), "但绝不立族规"

    async def test_manual_mode_offers_package_but_not_remember(self):
        """manual 不落盘规则；当场批准的包不受此限（不是缓存规则）。"""
        console = _RecordingConsole((True, False, True))
        ex = _executor(console, mode="manual")
        tool = _PkgTool()
        prepared = await ex.prepare_batch(
            _batch("pkg_probe", [{"key": "a"}, {"key": "b"}]), _tools(tool)
        )
        assert all(pc.approved for pc in prepared)
        call = console.calls[0]
        assert call["can_remember"] is False
        assert call["package"]["option"]  # 选项仍在
        assert ex.packages.has("pkg_probe")
        assert ex.rules.check("pkg_probe", "") is None  # 什么都没落盘

    async def test_single_prepare_still_offers_a_one_call_package(self):
        """直接 prepare（无批次）→ 包规模 1，措辞不说 similar。"""
        console = _RecordingConsole((True, False, True))
        ex = _executor(console)
        pc = await ex.prepare("pkg_probe", _PkgTool(), '{"key": "solo"}', "s1")
        assert pc.approved
        view = console.calls[0]["package"]
        assert view["size"] == 1
        assert view["option"] == 'Yes, allow all "pkg_probe" calls this run'
        assert ex.packages.has("pkg_probe")

    async def test_file_family_groups_by_directory(self):
        """同目录两条 → 一包；跨目录 → 两包（相似度按目录算）。"""
        console = _RecordingConsole((True, False, True), (True, False, True))
        ex = _executor(console)
        tool = _PkgTool(name="write_file")
        await ex.prepare_batch(
            _batch("write_file", [
                {"file_path": "a/x.py", "content": "1"},
                {"file_path": "a/y.py", "content": "2"},
                {"file_path": "b/z.py", "content": "3"},
            ]),
            _tools(tool),
        )
        assert [c["package"]["family"] for c in console.calls] == [
            "write_file:a", "write_file:b",
        ]
        assert console.calls[0]["package"]["size"] == 2

    async def test_malformed_arguments_do_not_enter_the_package(self):
        """参数解析失败的成员不入索引（弹窗不能列一条跑不起来的调用）。"""
        console = _RecordingConsole((True, False, True))
        ex = _executor(console)
        batch = _batch("pkg_probe", [{"key": "a"}])
        batch.append({
            "id": "bad", "type": "function",
            "function": {"name": "pkg_probe", "arguments": "{not json"},
        })
        prepared = await ex.prepare_batch(batch, _tools(_PkgTool()))
        assert console.calls[0]["package"]["size"] == 1
        assert "Invalid arguments" in prepared[1].pre_result.error
