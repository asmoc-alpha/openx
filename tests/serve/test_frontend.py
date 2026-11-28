"""Web 前端结构性回归测试（防权限弹窗/回合条常显 bug）。

背景：``.overlay`` / ``#turn-bar`` 用 ``display:flex`` 展示，CSS 声明优先级
高于 UA 的 ``[hidden]{display:none}``——若 HTML 的 ``hidden`` 被覆盖，权限
弹窗在页面加载即常显、点按钮也关不掉（display 覆盖 hidden）。本测试锁定
三处不变量：HTML 起始 hidden、CSS 有 ``[hidden]{display:none!important}``
兜底、JS 仍用 hidden 控制显隐。

P4.5 重构：弹窗（permission / ask / plan / 插件面板）已抽到 ``modals.js``；
``app.js`` 只负责事件分发。测试既检查入口（app.js 的 case 分支），也检查
实现（modals.js / chat.js 等模块）的关键不变量。
"""

from __future__ import annotations

import re
from pathlib import Path

WEB_DIR = Path(__file__).resolve().parents[2] / "openx" / "app" / "serve" / "web"


def _read(name: str) -> str:
    return (WEB_DIR / name).read_text(encoding="utf-8")


# ── HTML / CSS 结构性不变量 ────────────────────────────────────────


def test_overlay_and_turnbar_start_hidden():
    html = _read("index.html")
    assert 'id="perm-overlay" class="overlay" hidden' in html, \
        "权限弹窗必须起始 hidden（否则 CSS display:flex 会覆盖 hidden）"
    # 回合条必须起始 hidden。元素普遍带 data-page-node-id 尾随属性，故按
    # "div 的 hidden 属性存在"断言而非精确子串（后者对属性顺序/追加过脆）。
    assert re.search(r'<div id="turn-bar"[^>]*\bhidden\b', html), \
        "回合条必须起始 hidden"


def test_css_forces_hidden_to_win():
    """style.css 必须有 `[hidden]{display:none!important}` 兜底。

    精确匹配规则本体（避免命中注释里的 `[hidden]{display:none}` 字样）：
    不带 !important 的规则压不过 .overlay / / #turn-bar 的 display:flex。
    """
    css = _read("style.css")
    assert re.search(r"\[hidden\]\s*\{[^}]*!important[^}]*\}", css), \
        "style.css 缺少 [hidden]{display:none!important} 兜底"


# ── 权限弹窗（实现已搬到 modals.js，入口仍在 app.js） ──────────


def test_modal_handlers_toggle_hidden():
    """权限弹窗在 modals.js 实现：showPermission / respondPermission 控制 hidden。

    测试不锁变量名，只锁语义：modals.js 必须能找到 ``$("perm-overlay").hidden =``
    两次（一次 true 一次 false），以及 ``#perm-overlay [data-perm]`` 选择器。
    """
    js = _read("modals.js")
    assert 'overlayEl.hidden = false' not in js, \
        "旧约定 overlayEl 已不存在"
    # modals.js 内显隐切换（顺序不固定，所以分别断言至少一次 =true / =false）
    assert js.count('$("perm-overlay").hidden = false') >= 1
    assert js.count('$("perm-overlay").hidden = true') >= 1
    # 三个权限按钮的接线（querySelectorAll 字符串 / 选择器作用域都可以）
    assert (
        'querySelectorAll("#perm-overlay [data-perm]")' in js
        or 'querySelectorAll("[data-perm]")' in js  # 相对于 overlay 元素
        or '"#perm-overlay [data-perm]"' in js
    )


def test_appjs_dispatches_to_modals():
    """app.js 把 WS 事件分发给 Modals 对象（不再内联 showPermission）。"""
    js = _read("app.js")
    assert 'Modals.showPermission(ev)' in js
    assert 'Modals.showAsk(ev)' in js
    assert 'Modals.showPlan(ev)' in js


# ── 插件 UI 面板（实现搬到 modals.js） ──────────────────────────────


def test_panels_container_starts_hidden():
    """面板区起始 hidden（同权限弹窗不变量：CSS display 不得覆盖 hidden）。"""
    html = _read("index.html")
    assert re.search(r'<div id="panels"[^>]*\bhidden\b', html)


def test_panels_event_dispatch_and_render():
    """reducer 有 panels 分支（app.js）；渲染走 textContent（modals.js）。"""
    app = _read("app.js")
    modals = _read("modals.js")
    assert 'case "panels":' in app
    assert "renderPanels" in modals
    assert "row.textContent = String(line)" in modals  # XSS 纪律
    # 空面板 → 隐藏面板区
    assert "host.hidden = true" in modals
    assert "host.hidden = false" in modals


def test_css_has_panel_styles():
    css = _read("style.css")
    assert ".panels {" in css
    assert ".panel {" in css
    assert ".panel-line {" in css


# ── goal 目标卡（阶段 / 执行状态 / loop 次数）─────────────────────


def test_goal_section_starts_hidden():
    """目标卡起始 hidden——没有目标时它不该占版面（服务端 goal=null 也清空）。"""
    html = _read("index.html")
    assert re.search(r'<div class="tp-section" id="goal-section" hidden', html)
    assert 'id="goal-stats"' in html
    assert 'id="goal-checks"' in html


def test_appjs_dispatches_goal_event():
    """reducer 有 goal 分支 → TaskPanel.onGoal（状态型快照，null 即清空）。"""
    app = _read("app.js")
    assert 'case "goal":' in app
    assert "TaskPanel.onGoal(" in app


def test_taskpanel_renders_goal_facts_only():
    """目标卡只渲染服务端给的事实：三套口径分开、验证结果只认 ok。"""
    js = _read("task-panel.js")
    assert "renderGoal()" in js and "onGoal(goal)" in js
    # 三个不同口径各自成行，不合并成一个唬人的大数
    assert '"loop"' in js
    for key in ("loop_rounds", "turn_rounds", "goal.max_turns", "goal.attempt"):
        assert key in js, f"目标卡缺少 {key} 口径"
    # 验证命令的结果只认实测 ok；没记录就是"未比对"，绝不猜通过
    assert 'run.ok' in js and '"未比对"' in js
    # 无目标 → 整块隐藏
    assert "section.hidden = true" in js


def test_goal_card_uses_textcontent():
    """XSS 纪律：目标/契约/验证命令都是模型或用户文本，一律 textContent。"""
    js = _read("task-panel.js")
    assert "vv.textContent = v" in js          # 目标卡键值行
    assert "title.textContent" in js           # 目标卡条目
    # 目标卡不得拼接 innerHTML（清空除外，既有约定）
    body = js.split("renderGoal() {", 1)[1].split("renderPlan() {", 1)[0]
    assert "goal-meta" in body, "切片没落在目标卡方法体上"
    assert "innerHTML +=" not in body
    assert ".innerHTML =" not in body.replace('host.innerHTML = ""', "")


def test_synthetic_turn_renders_as_meta():
    """合成回合（goal 自动推进）渲染成夹注，绝不冒充用户气泡。"""
    app = _read("app.js")
    assert "ev.synthetic" in app
    assert "Chat.appendMeta(ev.text" in app
    # 非合成仍走 appendUser（行为不变）
    assert "else Chat.appendUser(ev)" in app


# ── P4.1 交互弹窗：ask_user / plan_request ───────────────────────────────


def test_ask_and_plan_overlays_start_hidden():
    """两个交互弹窗必须起始 hidden（同权限弹窗不变量）。"""
    html = _read("index.html")
    assert 'id="ask-overlay" class="overlay" hidden' in html
    assert 'id="plan-overlay" class="overlay" hidden' in html


def test_modals_renders_ask_and_plan_interactively():
    """弹窗实现搬到 modals.js：showAsk / showPlan / respondAsk / respondPlan。"""
    app = _read("app.js")
    modals = _read("modals.js")
    assert 'case "plan_request":' in app
    assert 'case "ask_user":' in app
    assert "function showAsk(ev)" in modals or "showAsk(ev)" in modals
    assert "function showPlan(ev)" in modals or "showPlan(ev)" in modals
    assert "respondAsk" in modals
    assert "respondPlan" in modals
    # 交互通道：上送 ask_user_response / plan_response
    assert 'type: "ask_user_response"' in modals or 'type: "ask_user_response"' in app
    assert 'type: "plan_response"' in modals or 'type: "plan_response"' in app


def test_modals_ask_options_use_textcontent():
    """选项/问题/自定义答案是模型产物——必须 textContent，绝不 innerHTML。"""
    modals = _read("modals.js")
    assert "lab.textContent = opt.label" in modals
    assert "desc.textContent = opt.description" in modals
    assert '$("ask-question").textContent = ev.question' in modals
    # plan 是唯一走 renderMarkdown 的（先转义后渲染，XSS-safe）
    assert '$("plan-details").innerHTML = renderMarkdown(ev.plan' in modals


def test_modals_handles_skip_and_other():
    """Skip 发空答（服务端落保守默认）；Other 走自由文本输入。"""
    html = _read("index.html")
    modals = _read("modals.js")
    assert 'id="ask-skip-btn"' in html
    assert "respondAsk([])" in modals
    assert "ask-custom-input" in modals
    assert "custom ? [custom] : Array.from(s.selected)" in modals


# ── P4.5 新增：三栏布局的最小不变量 ────────────────────────────────


def test_three_pane_layout_ids_present():
    """三栏关键 id 必须在 index.html 中存在（防布局骨架被破坏）。"""
    html = _read("index.html")
    for pid in ("sidebar", "chat", "task-panel"):
        assert f'id="{pid}"' in html, f"缺失 #{pid}"


def test_three_pane_resizers_present():
    """两个 resizer 拖拽分隔条都必须在 DOM 中（拖拽功能依赖）。"""
    html = _read("index.html")
    assert 'data-resize="sidebar"' in html
    assert 'data-resize="taskpanel"' in html


def test_task_panel_three_tabs():
    """右栏任务面板标签都存在：任务流 / 路径 / 上下文 / 产物。"""
    html = _read("index.html")
    assert 'data-tab="flow"' in html
    assert 'data-tab="trace"' in html
    assert 'data-tab="context"' in html
    assert 'data-tab="artifacts"' in html


def test_trace_tab_dom_and_wiring():
    """路径 tab：面板骨架 + trace.js 引入 + app.js / task-panel.js 接线。"""
    html = _read("index.html")
    assert 'data-panel="trace"' in html
    assert 'id="trace-rounds"' in html
    assert 'id="refresh-trace"' in html
    assert 'src="/static/trace.js"' in html
    # 切标签拉取 + 回合结束（标签可见时）刷新 + 回放切换会话
    tp = _read("task-panel.js")
    assert 'name === "trace"' in tp and "Trace.load" in tp
    appjs = _read("app.js")
    assert "Trace.visible()" in appjs and "Trace.init()" in appjs
    assert "Trace.load(sessionId)" in appjs


def test_tracejs_textcontent_discipline():
    """trace.js：prompt / 工具名 / 输出全走 textContent（XSS 纪律）。"""
    js = _read("trace.js")
    # innerHTML 只允许清空（= ""），绝不写入模型文本
    assert not re.search(r"innerHTML\s*=\s*(?!\"\")\S", js)
    assert js.count("textContent") >= 6


def test_flow_tab_plan_and_agent_sections():
    """任务流 tab 含执行计划 / 子 agent 两块清单的 DOM 骨架。"""
    html = _read("index.html")
    for pid in ("plan-list", "plan-meta", "plan-empty",
                "agent-list", "agent-meta", "agent-empty"):
        assert f'id="{pid}"' in html, f"缺失 #{pid}"


def test_composer_decorative_icons_removed():
    """对话框下方装饰图标（附件/代码块/图片/MCP/语音）无副作用，整体移除。

    只留右侧发送钮（真实功能：发送 / 回答中变 ■ 停止）。
    """
    html = _read("index.html")
    css = _read("style.css")
    assert "tool-btn" not in html and "toolbar-left" not in html
    assert "tool-btn" not in css and "toolbar-left" not in css
    assert 'id="send-btn"' in html  # 发送钮仍在


def test_appjs_dispatches_todos_and_fleet_to_taskpanel():
    """reducer 把 todos / fleet 状态快照交给 TaskPanel，init 触发面板归位。"""
    app = _read("app.js")
    assert 'case "todos":' in app
    assert "TaskPanel.onTodos(ev.todos || [])" in app
    assert 'case "fleet":' in app
    assert "TaskPanel.onFleet(ev.agents || [])" in app
    assert "TaskPanel.onSessionReset()" in app


def test_taskpanel_renders_plan_and_agents_with_textcontent():
    """执行计划 / 子 agent 渲染走 textContent（模型文本，XSS 纪律）。"""
    js = _read("task-panel.js")
    assert "onSessionReset() {" in js
    assert "onTodos(list) {" in js and "onFleet(list) {" in js
    assert "renderPlan()" in js and "renderAgents()" in js
    # 计划行主文案 / 子代理名都是模型产物文本
    assert "title.textContent = t.content" in js
    assert "name.textContent = label" in js


# ── 任务流增量：可观测性 + 诚实性纪律 ─────────────────────────────


def test_taskpanel_has_no_fabricated_progress():
    """进度条不得再出现写死的百分比（总步数未知时那是编的）。"""
    js = _read("task-panel.js")
    # 旧 STATUS 表带 bar:"35%" / bar:"60%" / bar:"85%"——全部移除
    assert "bar:" not in js
    assert "进度" not in js or "不猜百分比" in js  # 只允许注释里出现"进度"
    assert 'fill.style.width = settled ? "100%" : "0%"' in js
    assert "indeterminate" in js


def test_taskpanel_step_pairing_and_round_grouping():
    """步骤按 call_id 配对、按 round 分组（并行同名工具不再错配）。"""
    js = _read("task-panel.js")
    assert "onToolUse(ev) {" in js and "onToolResult(ev) {" in js
    assert "callId" in js and "s.callId === callId" in js
    assert "round:" in js and "round-head" in js
    # 耗时为服务端实测：缺就不写（durationMs == null 分支必须存在）
    assert "durationMs == null" in js
    # 输出可展开、失败默认展开
    assert "step-out" in js and "s.open = true" in js
    assert "firstMeaningfulLine" in js


def test_taskpanel_await_and_interaction_notes():
    """等待人工的状态与裁决留痕（"卡在哪 / 谁批的 / 超时 / 断流"）。"""
    js = _read("task-panel.js")
    assert 'blocked:' in js and "等待你处理" in js
    assert 'status-dot.waiting' in _read("style.css")
    assert "onAwait(kind, ev) {" in js
    assert "onInteraction(ev) {" in js
    assert "ct-await" in js and ".ct-await {" in _read("style.css")
    for outcome in ("approved", "denied", "timeout", "disconnected", "cancelled"):
        assert f"{outcome}:" in js, f"缺 outcome 文案：{outcome}"


def test_taskpanel_history_fallback_from_api_flow():
    """刷新 / 回放后不再是空面板：历史最后一轮从 /api/flow 重建。"""
    js = _read("task-panel.js")
    assert "loadHistory(sessionId)" in js
    assert 'OX.get("/api/flow" + q)' in js
    assert "_stepSource()" in js and '"上一轮"' in js
    # 历史里没有 is_error（null）→ unknown：绝不把"不知道"渲染成"完成了"
    assert '"unknown"' in js and "成败未记录" in js
    app = _read("app.js")
    assert "TaskPanel.loadHistory(sessionId)" in app      # 回放
    assert "TaskPanel.loadHistory(AppState.sessionId)" in app  # 启动回填


def test_appjs_dispatches_interaction_and_await():
    """reducer 把闸门事件交给面板；三个弹窗请求同时标等待（兜底）。"""
    app = _read("app.js")
    assert 'case "interaction":' in app
    assert "TaskPanel.onInteraction(ev)" in app
    assert 'TaskPanel.onAwait("permission", ev)' in app
    assert 'TaskPanel.onAwait("ask_user", ev)' in app
    assert 'TaskPanel.onAwait("plan", ev)' in app
    # 工具事件整包下发（面板要 args_summary / call_id / duration_ms）
    assert "TaskPanel.onToolUse(ev)" in app and "TaskPanel.onToolResult(ev)" in app


def test_flow_endpoint_registered():
    """新增 /api/flow（任务流历史），与 /api/trace 同源派生。"""
    api = (Path(__file__).resolve().parents[2]
           / "openx" / "app" / "serve" / "api.py").read_text(encoding="utf-8")
    assert '"/api/flow"' in api and "flow_get" in api
    assert "def _flow_turns(" in api
    # 单一派生源：flow 复用 trace 的回合分组函数
    assert "_trace_rounds(messages)" in api


def test_transcript_pairs_parallel_tools_by_call_id():
    """对话区的工具卡也按 call_id 配对（并行同名工具各归各位，不乱填）。"""
    chat = _read("chat.js")
    # 末位 diff 是文本操作的变更载荷（服务端分类好）；配对键仍是 callId
    assert "appendToolStart(name, desc, callId, diff)" in chat
    assert "appendToolResult(name, isError, output, callId, diff)" in chat
    # 按 id 索引配对，而不是只认"最近一个"
    assert "toolIndex" in chat and "index[callId]" in chat
    app = _read("app.js")
    assert "ev.call_id" in app


# ── 文本操作的变更着色（三个界面同一份判定） ─────────────────────────


def test_chat_renders_diff_by_kind():
    """diff 载荷 → CSS 类：kind 白名单映射，行文本走 textContent。

    颜色判定在服务端（``ui/_diff.py``）——前端不解析 diff 语法，也不把
    服务端字符串拼进类名或 HTML。
    """
    chat = _read("chat.js")
    assert "DIFF_CLASSES" in chat and "diffClass(" in chat
    assert 'd-" + diffClass(' in chat
    # XSS 纪律：行文本走 textContent（与面板行同一条）
    assert "line.textContent = String(" in chat
    # 统计行只在服务端真的给了统计时出现（不知道就不写 +0 −0）
    assert "diff.added !== undefined" in chat
    # 出错时两份 diff 都不用：失败的变更并未发生
    assert "isError ? null : (t.diff || diff || null)" in chat


def test_appjs_forwards_diff_payload():
    """app.js 把 tool_use / tool_result 的 diff 透传给工具卡。"""
    app = _read("app.js")
    assert app.count("ev.diff || null") >= 2


def test_css_has_diff_styles():
    css = _read("style.css")
    for cls in (".d-add", ".d-del", ".d-hunk", ".d-ctx", ".d-more", ".d-stat"):
        assert cls in css, cls
    assert "--green" in css and "--red" in css


def test_diff_classification_lives_server_side():
    """前端不得自己判 diff 行：`+`/`-` 的语义只在 ui/_diff.py 里。

    这条是"三个界面一个颜色"的守卫——谁在 JS 里重新实现一遍行首判定，
    就等着和终端版本漂移。
    """
    chat = _read("chat.js")
    assert "startsWith(\"+\")" not in chat
    assert 'startsWith("-")' not in chat
    from openx.ui._diff import diff_line_kind, diff_payload

    payload = diff_payload(("a.py", "x = 1\n", "x = 2\n"))
    kinds = {row["kind"] for row in payload["rows"]}
    assert {"add", "del", "hunk"} <= kinds, kinds
    assert diff_line_kind("--- a/x") == "hunk"   # 头行优先于删除行


def test_taskpanel_truncation_reports_original_size():
    """截断要说清少看了多少：output_chars 来自服务端，缺就不编。"""
    js = _read("task-panel.js")
    assert "s.outputChars" in js and "原始 ${s.outputChars} 字符" in js
    # 状态迁移在等待人工期间归闸门管（文本/思考不得顺手改掉 blocked）
    assert "_status(status)" in js and "if (this.awaiting) return;" in js


def test_chat_input_and_send_present():
    """中栏输入区关键控件：textarea、send-btn、turn-bar。"""
    html = _read("index.html")
    assert 'id="input"' in html
    assert 'id="send-btn"' in html
    assert 'id="turn-bar"' in html
    assert 'id="interrupt-btn"' in html


def test_no_build_artifacts_in_static():
    """vanilla JS 部署：禁止打包产物（map / min / 哈希后缀）。"""
    for f in WEB_DIR.iterdir():
        if f.is_file():
            n = f.name
            assert not n.endswith(".map"), f"禁止源码映射：{n}"
            assert not n.endswith(".min.js"), f"禁止压缩产物：{n}"
            assert not re.search(r"\.[a-f0-9]{8}\.(js|css)$", n), f"禁止哈希后缀：{n}"


# ── 侧栏：工作区目录下的会话展示 + 删除 ─────────────────────────


def test_sidebar_lists_sessions_under_each_group():
    """每个目录组都要渲染其下会话，且标题/时间走 textContent（XSS 纪律）。"""
    js = _read("sidebar.js")
    assert "this._renderSessionItem(s)" in js
    assert 'title.textContent = s.title || "新会话"' in js
    assert "time.textContent = s.time ||" in js
    # 首载全部目录默认展开（会话不用翻折叠直接可见）；组头点击可收起
    assert "for (const g of this.workspaces)" in js
    assert "this.expanded.add(g.workspace)" in js
    assert "groupLi.classList.add(\"open\")" in js
    assert "head.onclick = () => this.toggleGroup(path)" in js


def test_sidebar_session_delete_wired_to_api():
    """会话项带删除按钮，删除走 DELETE /api/sessions/{id}。"""
    js = _read("sidebar.js")
    assert "session-del" in js
    assert "this.deleteSession(s)" in js
    assert 'del.title = "删除会话"' in js
    assert "OX.del(`/api/sessions/${encodeURIComponent(sid)}`)" in js
    # 删掉的正是当前打开的会话 → 刷新回实时视图
    assert "location.reload()" in js


def test_css_sessions_visible_only_when_group_open():
    """会话列表默认 display:none，仅 .ws-group.open 时显示（折叠门控在 CSS）。

    防止回归成「目录组渲染了会话却从不加 open → 会话被 CSS 永久藏住」。
    """
    css = _read("style.css")
    assert ".ws-sessions {" in css
    assert ".ws-group.open > .ws-sessions { display: flex; }" in css


# ── 断连恢复：outbox + message_ack 客户端接线 ───────────────────


def test_chat_submit_goes_through_send_message():
    """发送走 AppState.sendMessage（outbox 至少一次投递），不再直发丢消息。"""
    js = _read("chat.js")
    assert "AppState.sendMessage(text, attIds)" in js
    assert "AppState.send({ type: \"message\", text })" not in js


def test_appjs_message_ack_and_outbox_wiring():
    """reducer 有 message_ack 分支；outbox 的入箱/冲刷/出箱/看门狗齐全。"""
    app = _read("app.js")
    assert 'case "message_ack":' in app
    assert 'AppState.ackOutbox(ev.msg_id || "")' in app
    assert "outbox: []," in app
    for fn in ("sendMessage", "flushOutbox", "ackOutbox", "_ackTimeout"):
        assert f"AppState.{fn} =" in app, f"缺 AppState.{fn}"
    # 重连 onopen 冲刷积压；发送帧携带 msg_id（服务端据此去重）
    assert "AppState.flushOutbox()" in app
    assert "msg_id: m.id" in app
    # 半开连接探测：发出即武装看门狗
    assert "ACK_WATCHDOG_MS" in app


# ── 流程图渲染：graph.js + common.js + CSS 接线 ─────────────────


def test_graph_script_loaded_after_common_before_app():
    """graph.js 必须在 common.js 之后（escapeHtml 依赖）、app.js 之前加载。"""
    html = _read("index.html")
    i_common = html.index("/static/common.js")
    i_graph = html.index("/static/graph.js")
    i_app = html.index("/static/app.js")
    assert i_common < i_graph < i_app


def test_graph_js_defines_render_and_escapes():
    """graph.js：导出 renderGraph；标签一律转义；异常回落空串（不抛不半渲染）。"""
    js = _read("graph.js")
    assert "function renderGraph(" in js
    assert "escapeHtml" in js          # 节点/边标签 XSS 纪律
    assert "renderGraph(code)" in js   # 供 common.js 围栏块分流调用
    assert "svg = \"\"" in js          # 解析/布局异常 → 空串回落


def test_common_render_fence_wires_mermaid_to_graph():
    """renderMarkdown 的围栏块：mermaid → renderGraph 渲染，缺席/失败回落代码块。"""
    common = _read("common.js")
    assert "info === \"mermaid\"" in common
    assert "typeof renderGraph === \"function\"" in common
    assert '<div class="graph-block">' in common
    assert "<pre><code>" in common       # 回落路径仍在
    # 只抽已闭合围栏（流式中的未闭合块按纯文本走，闭合瞬间才成块）
    assert "([^\\n]*)\\n([\\s\\S]*?)```" in common


def test_css_has_graph_styles():
    """样式齐全且配色走 CSS 变量（明暗主题自适应）。"""
    css = _read("style.css")
    for sel in (".graph-block", ".gg-node", ".gg-node-text", ".gg-edge",
                ".gg-arrow", ".gg-edge-label"):
        assert sel in css, f"缺 {sel}"
    assert ".graph-block svg" in css

# ── 上传图片/文件：前端接线 ───────────────────────────────────


def test_composer_has_attach_button_and_input():
    """composer 有 📎 钮 + 隐藏的多选文件输入。"""
    html = _read("index.html")
    assert 'id="attach-btn"' in html
    assert 'id="attach-input"' in html
    assert 'type="file"' in html
    assert "multiple" in html


def test_common_js_upload_helper():
    """OX.upload：multipart POST /api/upload，返回描述符。"""
    js = _read("common.js")
    assert "async upload(file)" in js
    assert 'fetch("/api/upload"' in js
    assert 'fd.append("file", file)' in js


def test_chat_pending_attachment_wiring():
    """待发附件生命周期：选择→上传→chips→发送；空态/发送后清空。"""
    js = _read("chat.js")
    assert "pending: []" in js
    for fn in ("handleAttachFiles", "renderPending", "removePending", "clearPending"):
        assert fn + "(" in js, f"缺 {fn}"
    assert "AppState.sendMessage(text, attIds)" in js
    assert "this.clearPending();" in js          # enterEmpty 清待发
    assert "OX.upload(file)" in js


def test_chat_renders_user_content_parts():
    """用户气泡渲染 parts：text / image_url / openx_file，XSS 走 textContent。"""
    js = _read("chat.js")
    assert "appendUser(msg)" in js
    assert '"image_url"' in js
    assert '"openx_file"' in js
    assert "_renderUserParts(row, content)" in js
    assert "Artifacts.preview" in js
    assert "t.textContent = part.text" in js     # 文本不进 innerHTML


def test_appjs_outbox_and_has_vision():
    """发送帧携带附件 id（断连重发服务端去重）；has_vision 供图片提示。"""
    app = _read("app.js")
    assert "function (text, attachments)" in app
    assert "frame.attachments = m.attachments" in app
    assert "hasVision" in app


def test_appjs_renders_user_content_all_paths():
    """live + history + 复盘三条用户消息路径都改走 appendUser(content)。"""
    app = _read("app.js")
    assert "Chat.appendUser(ev);" in app          # live user_message
    assert app.count("Chat.appendUser(m.content)") >= 2   # renderHistory + 复盘


def test_css_has_attachment_styles():
    css = _read("style.css")
    for sel in (".attach-btn", ".attach-chip", ".chip-remove",
                ".msg.user .u-img", ".msg.user .u-file", ".msg.user .u-text"):
        assert sel in css, f"缺 {sel}"


# ── Web 插件 tab：清单 + 沙箱 iframe 卡片 ─────────────────────────


def test_web_plugins_tab_dom_and_wiring():
    """插件 tab：面板骨架 + web-plugins.js 引入 + 接线（切标签幂等拉取）。"""
    html = _read("index.html")
    assert 'data-tab="webplugins"' in html
    assert 'data-panel="webplugins"' in html
    assert 'id="wp-cards"' in html
    assert 'id="refresh-web-plugins"' in html
    assert 'id="wp-meta"' in html
    assert 'src="/static/web-plugins.js"' in html
    # 空态必须起始 hidden（CSS display:flex 不得覆盖；见 test_css_forces_hidden_to_win）
    assert re.search(r'id="wp-empty"[^>]*\bhidden\b', html)
    # 切标签拉清单（task-panel.js）+ boot 时 init（app.js）
    tp = _read("task-panel.js")
    assert 'name === "webplugins"' in tp and "WebPlugins.load" in tp
    appjs = _read("app.js")
    assert "WebPlugins.init()" in appjs


def test_web_plugins_js_endpoints_and_sandbox():
    """web-plugins.js：走 REST 清单/启停端点；iframe 只给 allow-scripts。"""
    js = _read("web-plugins.js")
    assert 'OX.get("/api/web-plugins")' in js
    assert "encodeURIComponent(name)}/toggle" in js
    assert "encodeURIComponent(p.name)}/index.html" in js
    # 沙箱纪律：只 allow-scripts、无 allow-same-origin（opaque origin → 读不到父页）
    assert 'frame.setAttribute("sandbox", "allow-scripts")' in js
    # keyed reconcile：同启停态的卡不重建（iframe 不重跑、插件状态不丢）
    assert "card.dataset.enabled" in js and "card.replaceWith" in js


def test_web_plugins_js_textcontent_discipline():
    """web-plugins.js：标题/描述是本地文件文本，一律 textContent，零 innerHTML。"""
    js = _read("web-plugins.js")
    assert not re.search(r"innerHTML\s*=", js)
    assert "title.textContent = p.title || p.name" in js
    assert "desc.textContent = p.description" in js


def test_css_has_web_plugin_styles():
    css = _read("style.css")
    for sel in (".wp-card", ".wp-head", ".wp-frame", ".wp-frame iframe",
                ".wp-toggle", ".wp-off", ".wp-src"):
        assert sel in css, f"缺 {sel}"


def test_slash_menu_wiring():
    """web 端 "/" 命令菜单：chat.js 装配 + api 端点 + 样式三件齐。"""
    chat = _read("chat.js")
    assert "bindSlashMenu" in chat
    assert "/api/commands" in chat
    assert "applySlash" in chat and "slashMenuKeydown" in chat
    assert "updateSlash" in chat
    css = _read("style.css")
    for sel in ("#slash-menu", ".slash-item", ".slash-name", ".slash-desc"):
        assert sel in css, f"缺 {sel}"
    api_src = (Path(__file__).resolve().parents[2]
               / "openx" / "app" / "serve" / "api.py").read_text(encoding="utf-8")
    assert "/api/commands" in api_src and "menu_entries" in api_src


def test_prompt_packs_panel_wiring():
    """设置弹窗的「提示包」页：tab + 面板 + 端点 + XSS 纪律四件齐。

    pack 名与 summary 是产品内置文本，但纪律与 skills/web-plugins 一致：
    一律 textContent（只有 markdown 正文才走 renderMarkdown）。
    """
    html = _read("index.html")
    assert 'data-tab="prompts"' in html, '缺「提示包」tab'
    assert 'data-panel="prompts"' in html, '缺「提示包」面板'
    assert 'id="prompt-list"' in html

    js = _read("settings.js")
    assert 'OX.get("/api/prompts")' in js
    assert 'OX.post("/api/prompts", { name, active })' in js
    # 正文不下发：前端不该读 p.body（后端也不给）
    assert "p.body" not in js
    # 名字/描述走 textContent
    assert "name.textContent = p.name" in js
    assert "desc.textContent = p.summary" in js
    # 打开设置时与其它面板一起加载
    assert "await Settings.loadPrompts();" in js


def test_no_skill_style_regression_for_prompts():
    """提示包面板复用既有卡片样式，不新增一套（少即是多）。"""
    css = _read("style.css")
    for sel in (".card-list", ".card", ".card-head", ".card-name", ".card-tags",
                ".tag", ".pill", ".hint"):
        assert sel in css, f"缺 {sel}（提示包面板复用它）"
