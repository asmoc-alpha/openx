"""serve 协议扩展测试（openx/kernel/protocol.py 的 P4 增量）。

覆盖：上行 message/interrupt/permission_response(remember) 解析、畸形行
容错、未知类型容忍；下行 user_message/history/result/permission_request
(can_remember) 与执行计划/子 agent 快照（todos/fleet）形状；存量
permission_response 行为不变（向后兼容）。
"""

from __future__ import annotations

import json

from openx.kernel import protocol


# ── 上行解析 ─────────────────────────────────────────────────────


def test_uplink_user_message():
    m = protocol.parse_uplink('{"type": "message", "text": "hello"}')
    assert isinstance(m, protocol.UserMessage)
    assert m.text == "hello"


def test_uplink_user_message_msg_id_cleaned():
    """msg_id（至少一次投递的去重键）清洗：缺省/非串/超长一律视为未带。"""
    m = protocol.parse_uplink('{"type": "message", "text": "hi", "msg_id": "m1"}')
    assert isinstance(m, protocol.UserMessage) and m.msg_id == "m1"
    assert protocol.parse_uplink('{"type": "message", "text": "hi"}').msg_id == ""
    assert protocol.parse_uplink(
        '{"type": "message", "text": "hi", "msg_id": 5}'
    ).msg_id == ""
    long_msg = json.dumps({"type": "message", "text": "hi", "msg_id": "x" * 200})
    assert protocol.parse_uplink(long_msg).msg_id == ""


def test_uplink_user_message_attachments_cleaned():
    """attachments（上传 id）清洗：仅非空短 str、去重、封顶 12 个。"""
    m = protocol.parse_uplink(
        '{"type": "message", "text": "hi", "attachments": ["u1", "u2"]}'
    )
    assert m.attachments == ["u1", "u2"]
    assert protocol.parse_uplink('{"type": "message", "text": "hi"}').attachments == []
    dirty = protocol.parse_uplink(json.dumps({
        "type": "message", "text": "hi",
        "attachments": ["u1", 5, "", "x" * 90, "u1", "u2"],
    }))
    assert dirty.attachments == ["u1", "u2"], dirty.attachments
    # 非列表 / 超上限
    assert protocol.parse_uplink(
        '{"type": "message", "text": "hi", "attachments": "u1"}'
    ).attachments == []
    many = json.dumps({
        "type": "message", "text": "hi",
        "attachments": [f"u{i}" for i in range(30)],
    })
    assert len(protocol.parse_uplink(many).attachments) == 12


def test_uplink_interrupt():
    assert isinstance(protocol.parse_uplink('{"type": "interrupt"}'), protocol.Interrupt)


def test_uplink_permission_response_with_remember():
    m = protocol.parse_uplink(
        '{"type": "permission_response", "request_id": "r1",'
        ' "allowed": true, "remember": true}'
    )
    assert isinstance(m, protocol.PermissionResponse)
    assert m.allowed and m.remember


def test_uplink_malformed_tolerated():
    assert protocol.parse_uplink("not json") is None
    assert protocol.parse_uplink("") is None
    assert protocol.parse_uplink('{"type": "message"}') is None       # 缺 text
    assert protocol.parse_uplink('{"type": "message", "text": 5}') is None  # text 非字符串
    assert protocol.parse_uplink('[1, 2]') is None                     # 非对象


def test_uplink_unknown_type_tolerated():
    assert isinstance(protocol.parse_uplink('{"type": "nope"}'), protocol.UplinkUnknown)


def test_permission_response_missing_allowed_defaults_to_deny():
    """存量兼容：缺 allowed 字段 → request_id 合法则解析为拒绝（fail-closed）。"""
    m = protocol.parse_uplink('{"type": "permission_response", "request_id": "x"}')
    assert isinstance(m, protocol.PermissionResponse)
    assert m.allowed is False and m.remember is False
    assert m.package is False


# ── 权限包（approval packages）：可选的 package 下行 / 上行位 ────


def test_permission_request_omits_package_by_default():
    """无包时不写这个键——存量 NDJSON 消费者看到的弹窗与以前逐字段一致。"""
    assert "package" not in protocol.permission_request("r1", "shell", "run")
    view = {
        "family": "shell:git",
        "label": "git",
        "size": 3,
        "members": [{"tc_id": "c1", "tool": "shell", "line": "git status"}],
        "option": 'Yes, allow all 3 similar "git" calls this run',
    }
    ev = protocol.permission_request("r2", "shell", "run", package=view)
    assert ev["package"] == view


def test_uplink_permission_response_package_flag():
    """客户端可回"同意相似命令"；缺字段 → False（= 只放行这一次）。"""
    m = protocol.parse_uplink(
        '{"type": "permission_response", "request_id": "r1",'
        ' "allowed": true, "package": true}'
    )
    assert isinstance(m, protocol.PermissionResponse)
    assert m.allowed and m.package and not m.remember
    # remember 与 package 是两条互不重叠的通道
    both = protocol.parse_uplink(
        '{"type": "permission_response", "request_id": "r2",'
        ' "allowed": true, "remember": true, "package": true}'
    )
    assert both.remember and both.package


# ── P4.1 交互化上行：ask_user_response / plan_response ──────────


def test_uplink_ask_user_response():
    m = protocol.parse_uplink(
        '{"type": "ask_user_response", "request_id": "r1", "answers": ["A"]}'
    )
    assert isinstance(m, protocol.AskUserResponse)
    assert m.request_id == "r1" and m.answers == ["A"]


def test_uplink_ask_user_response_single_string_and_empty():
    """单字符串答案归一为列表；空列表合法（服务端落保守默认）。"""
    m = protocol.parse_uplink(
        '{"type": "ask_user_response", "request_id": "r1", "answers": "A"}'
    )
    assert m.answers == ["A"]
    m2 = protocol.parse_uplink(
        '{"type": "ask_user_response", "request_id": "r1", "answers": []}'
    )
    assert m2.answers == []


def test_uplink_ask_user_response_malformed_tolerated():
    """缺 request_id / 非字符串元素 / 非列表 → 拒绝解析（不断流）。"""
    assert protocol.parse_uplink(
        '{"type": "ask_user_response", "answers": ["A"]}'
    ) is None
    assert protocol.parse_uplink(
        '{"type": "ask_user_response", "request_id": "r", "answers": [1]}'
    ) is None
    assert protocol.parse_uplink(
        '{"type": "ask_user_response", "request_id": "r", "answers": [""]}'
    ) is None
    assert protocol.parse_uplink(
        '{"type": "ask_user_response", "request_id": "r", "answers": {}}'
    ) is None


def test_uplink_plan_response():
    m = protocol.parse_uplink(
        '{"type": "plan_response", "request_id": "r2", "approved": true}'
    )
    assert isinstance(m, protocol.PlanResponse)
    assert m.approved is True
    # 缺 approved 字段 → 拒绝（fail-closed）；缺 request_id → 解析失败
    m2 = protocol.parse_uplink('{"type": "plan_response", "request_id": "r2"}')
    assert m2.approved is False
    assert protocol.parse_uplink(
        '{"type": "plan_response", "approved": true}'
    ) is None


# ── serve 下行事件形状 ──────────────────────────────────────────


def test_user_message_event():
    assert protocol.user_message("hi") == {"type": "user_message", "text": "hi"}


def test_user_message_event_with_content():
    """多模态（带附件）时事件带 content parts；纯文本版无该键（存量一致）。"""
    parts = [{"type": "text", "text": "hi"},
             {"type": "openx_file", "name": "a.py", "size": 3,
              "mime": "text/x-python", "relPath": ".openx/uploads/s/a.py"}]
    ev = protocol.user_message("hi", content=parts)
    assert ev == {"type": "user_message", "text": "hi", "content": parts}
    assert "content" not in protocol.user_message("hi")


def test_message_ack_event():
    """上行 message 的即时回执事件（收到即回，不经回合队列）。"""
    assert protocol.message_ack("m1") == {"type": "message_ack", "msg_id": "m1"}


def test_serve_history_shape():
    ev = protocol.serve_history([{"role": "user", "content": "hi"}])
    assert ev["type"] == "history"
    assert ev["messages"][0]["content"] == "hi"


def test_serve_todos_shape():
    """执行计划快照事件：{type, todos:[{content, activeForm, status}]}。"""
    ev = protocol.serve_todos([
        {"content": "写测试", "activeForm": "写测试", "status": "in_progress"},
        {"content": "跑通", "activeForm": "跑通", "status": "pending"},
    ])
    assert ev["type"] == "todos"
    assert ev["todos"][0]["status"] == "in_progress"
    assert protocol.serve_todos([]) == {"type": "todos", "todos": []}


def test_serve_fleet_shape():
    """子 agent 快照事件：{type, agents:[{id,label,subagent_type,status,...}]}。"""
    ev = protocol.serve_fleet([{
        "id": 1, "label": "审阅", "subagent_type": "explore",
        "status": "running", "tools_count": 2, "elapsed": 3,
    }])
    assert ev["type"] == "fleet"
    assert ev["agents"][0]["tools_count"] == 2
    assert protocol.serve_fleet([]) == {"type": "fleet", "agents": []}


def test_serve_panels_shape():
    """ui/v1 面板快照事件：{type, panels:[{name, lines}]}；空列表合法。"""
    ev = protocol.serve_panels(
        [{"name": "pet", "lines": ["(=^-^=)  pet is happy"]}]
    )
    assert ev == {
        "type": "panels",
        "panels": [{"name": "pet", "lines": ["(=^-^=)  pet is happy"]}],
    }
    assert protocol.serve_panels([]) == {"type": "panels", "panels": []}


def test_result_event_success_and_error():
    ok = protocol.result_event("done", False, 5, 2, "s1",
                               {"input_tokens": 1, "output_tokens": 2})
    assert ok["type"] == "result"
    assert ok["subtype"] == "success"
    assert not ok["is_error"]
    assert ok["duration_ms"] == 5 and ok["num_turns"] == 2
    assert ok["session_id"] == "s1"
    assert "error" not in ok

    err = protocol.result_event(None, True, 5, 0, "s1", {}, error="boom")
    assert err["subtype"] == "error"
    assert err["error"] == "boom"


def test_permission_request_can_remember():
    p = protocol.permission_request("r2", "shell", "run", can_remember=False)
    assert p["type"] == "permission_request"
    assert p["can_remember"] is False
    # 缺省 True：存量 NDJSON 消费者零改动
    assert protocol.permission_request("r2", "shell", "run")["can_remember"] is True


# ── 任务流增量：配对键 / 轮次 / 实测耗时 / 人工闸门 ──────────────


def test_tool_use_carries_pairing_and_round():
    """tool_use 带 call_id + round；缺省为空/0（存量消费者零改动）。"""
    ev = protocol.tool_use("read_file", "a.py", "a.py", call_id="c1", round=2)
    assert ev["call_id"] == "c1" and ev["round"] == 2
    assert ev["args_summary"] == "a.py" and ev["target"] == "a.py"
    bare = protocol.tool_use("read_file")
    assert bare["call_id"] == "" and bare["round"] == 0
    # 变更载荷：不传就不出现该键（headless NDJSON 消费者零改动）
    assert "diff" not in bare


def test_tool_use_carries_diff_payload():
    """tool_use 的 diff 原样下发，且可 JSON 序列化（下行就是 JSON）。"""
    payload = {"path": "a.py", "added": 1, "removed": 1,
               "rows": [{"kind": "add", "text": "+x = 1"}]}
    ev = protocol.tool_use("edit_file", "a.py", "a.py", diff=payload)
    assert ev["diff"] == payload
    import json

    assert json.loads(json.dumps(ev))["diff"]["rows"][0]["kind"] == "add"


def test_tool_result_duration_omitted_when_unknown():
    """测不到耗时 → 键不出现：绝不填 0 冒充"瞬间完成"。"""
    ev = protocol.tool_result("read_file", False, "body")
    assert "duration_ms" not in ev
    assert "diff" not in ev            # 同一纪律：没有 diff 就不带这个键
    assert ev["output_chars"] == 0 and ev["truncated"] is False
    timed = protocol.tool_result(
        "read_file", True, "boom", call_id="c1", round=3,
        duration_ms=42, output_chars=9000, truncated=True,
    )
    assert timed["duration_ms"] == 42 and timed["is_error"] is True
    assert timed["output_chars"] == 9000 and timed["truncated"] is True
    assert timed["call_id"] == "c1" and timed["round"] == 3


def test_tool_result_carries_diff_rows_only():
    """退路载荷只有 rows（无 path/added/removed——那条路上确实不知道）。"""
    diff = {"rows": [{"kind": "del", "text": "-old"}]}
    ev = protocol.tool_result("edit_file", False, "x", diff=diff)
    assert ev["diff"] == diff


def test_interaction_open_and_close_shape():
    """人工闸门的可观测性：open 带"等谁批什么"，close 带 outcome。"""
    opened = protocol.interaction(
        "permission", "open", "req-1", tool="shell", detail="rm -rf build"
    )
    assert opened == {
        "type": "interaction", "kind": "permission", "phase": "open",
        "request_id": "req-1", "tool": "shell", "detail": "rm -rf build",
        "outcome": "",
    }
    closed = protocol.interaction("permission", "close", "req-1",
                                  outcome="disconnected")
    assert closed["phase"] == "close" and closed["outcome"] == "disconnected"
    assert closed["tool"] == "" and closed["detail"] == ""


def test_turn_interrupted_carries_kind():
    ev = protocol.turn_interrupted()
    assert ev == {"type": "interrupted", "kind": "client"}
    assert protocol.turn_interrupted("signal")["kind"] == "signal"


# ── P4.1 交互化下行：serve_ask_user / serve_plan_request ─────────


def test_serve_ask_user_shape():
    ev = protocol.serve_ask_user(
        "req-1", "Pick one",
        [{"label": "A", "description": "first"}, {"label": "B"}],
        multi_select=True,
    )
    assert ev["type"] == "ask_user"
    assert ev["request_id"] == "req-1"
    assert ev["question"] == "Pick one"
    assert ev["multi_select"] is True
    # 对象选项带 description；纯字符串选项补空 description
    assert ev["options"] == [
        {"label": "A", "description": "first"},
        {"label": "B", "description": ""},
    ]


def test_serve_ask_user_string_options_normalized():
    ev = protocol.serve_ask_user("r", "q", ["A", "B"])
    assert ev["options"] == [
        {"label": "A", "description": ""},
        {"label": "B", "description": ""},
    ]


def test_serve_plan_request_shape():
    ev = protocol.serve_plan_request("req-2", "# Plan")
    assert ev == {"type": "plan_request", "request_id": "req-2", "plan": "# Plan"}
    assert protocol.serve_plan_request("req-2") == {
        "type": "plan_request", "request_id": "req-2", "plan": "",
    }
