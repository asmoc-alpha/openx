"""serve 权限桥 + 回合装配：web 客户端的"同意相似命令"要能落到 run 批准集。

这里补的是**端到端那一跳**：``ServeConsole.ask_permission(package=...)`` →
``WebPermissionBridge`` 广播带 ``package`` 的 ``permission_request`` →
客户端回 ``permission_response{package: true}`` → 桥把三元组交回 executor
（``PermissionAnswer.as_tuple``）。老客户端的二元组路径必须逐字不变。

运行：``python -m pytest tests/serve/test_permission_bridge.py -q``
"""

from __future__ import annotations

import asyncio

import pytest

from openx.app.serve.bridge import ServeConsole, WebPermissionBridge

_PKG = {
    "family": "shell:git",
    "label": "git",
    "size": 3,
    "members": [{"tc_id": "c1", "tool": "shell", "line": "git status"}],
    "option": 'Yes, allow all 3 similar "git" calls this run',
}


class _FakeSession:
    """只够桥用的最小会话：记录广播、报告有无客户端。"""

    def __init__(self, clients: bool = True):
        self.broadcasts: list[dict] = []
        self._clients = clients

    def has_clients(self) -> bool:
        return self._clients

    def broadcast(self, ev: dict) -> None:
        self.broadcasts.append(ev)


async def _reply(bridge, *, allowed, remember=False, package=False, delay=0.01):
    """等广播后按剧本应答（模拟 Web 端点按钮）。"""
    await asyncio.sleep(delay)
    req = bridge._session.broadcasts[-1]
    bridge.on_response(
        req["request_id"], allowed, remember=remember, package=package
    )


@pytest.mark.asyncio
async def test_package_is_broadcast_and_answer_is_a_three_tuple():
    session = _FakeSession()
    bridge = WebPermissionBridge(session, timeout=1.0)
    task = asyncio.ensure_future(
        bridge.ask_permission("shell", "run", package=_PKG)
    )
    await _reply(bridge, allowed=True, package=True)
    answer = await task
    assert answer == (True, False, True)
    req = session.broadcasts[0]
    assert req["type"] == "permission_request" and req["package"] == _PKG
    # interaction 事件照旧开合（审批是可观测事实）
    kinds = [e["type"] for e in session.broadcasts]
    assert "interaction" in kinds


@pytest.mark.asyncio
async def test_no_package_keeps_the_two_tuple_contract():
    """无包 / 老客户端 → 二元组，与权限包之前逐字一致。"""
    session = _FakeSession()
    bridge = WebPermissionBridge(session, timeout=1.0)
    task = asyncio.ensure_future(bridge.ask_permission("shell", "run"))
    await _reply(bridge, allowed=True, remember=True)
    assert await task == (True, True)
    assert "package" not in session.broadcasts[0]


@pytest.mark.asyncio
async def test_deny_and_timeout_stay_fail_closed():
    session = _FakeSession()
    bridge = WebPermissionBridge(session, timeout=0.05)
    task = asyncio.ensure_future(
        bridge.ask_permission("shell", "run", package=_PKG)
    )
    await _reply(bridge, allowed=False)
    assert await task == (False, False)
    # 超时 = 拒绝（断流律），永不因"来不及答"而放行整包
    assert await bridge.ask_permission("shell", "run", package=_PKG) == (False, False)


@pytest.mark.asyncio
async def test_no_client_denies_without_broadcasting():
    session = _FakeSession(clients=False)
    bridge = WebPermissionBridge(session, timeout=1.0)
    assert await bridge.ask_permission(
        "shell", "run", package=_PKG
    ) == (False, False)
    assert session.broadcasts == []


@pytest.mark.asyncio
async def test_serve_console_forwards_the_package_view():
    """ServeConsole → bridge 的那一跳必须把包视图带过去（否则 Web 端没按钮）。"""
    seen: list[dict] = []

    class _SpyBridge:
        async def ask_permission(self, *a, **kw):
            seen.append(kw)
            return (True, False, True)

    console = ServeConsole.__new__(ServeConsole)
    console.bridge = _SpyBridge()
    answer = await console.ask_permission(
        "shell", "run", details="git status", package=_PKG
    )
    assert answer == (True, False, True)
    assert seen[0]["package"] == _PKG


def test_session_uplink_forwards_package_flag():
    """WS 上行解析后，package 位必须继续传到桥（不是解析完就丢）。"""
    from openx.app.serve.session import ServeSession

    got: list[tuple] = []

    class _Bridge:
        def on_response(self, request_id, allowed, remember=False, package=False):
            got.append((request_id, allowed, remember, package))

        def on_ask_user_response(self, *a, **kw):  # pragma: no cover
            pass

        def on_plan_response(self, *a, **kw):  # pragma: no cover
            pass

    session = ServeSession.__new__(ServeSession)
    session.bridge = _Bridge()
    session._handle_uplink(
        '{"type": "permission_response", "request_id": "r1",'
        ' "allowed": true, "package": true}'
    )
    assert got == [("r1", True, False, True)]
