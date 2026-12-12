"""OpenX 核心 agent 循环。

agent 的工作循环
================
1. 用户发消息；
2. LLM 思考，可能调用工具；
3. 执行工具，把结果回喂给 LLM；
4. 循环直到 LLM 给出最终文本回复。

与早期版本的关键差异（本次补全）
================================
- **跨轮对话记忆**：历史消息持久化在 ``self.history.messages`` 上，每轮不再从零开始，
  REPL 多轮对话不再失忆。
- **权限真正生效**：``ASK`` 级工具在非 auto-approve 模式下会弹出用户确认。
- **token 用量统计**：累加输入/输出 token，供 ``/cost`` 展示。
- **任务追踪**：``self.todos`` 与 ``todo_write`` 工具共享，系统提示注入进度。
- **历史压缩**：``compact_history()`` 把旧历史摘要成一条消息，腾出上下文。

系统提示由 OPENX.md 指令文件动态构建，详见 :mod:`openx.instructions`。

子代理（child）模式（Phase 8）
==============================
``OpenXAgent(config, parent=parent_agent, ...)`` 派生子代理，由 ``task``
工具（:mod:`openx.tools.subagent_tool`）驱动。子模式的语义：

- **共享**父的 console、PermissionRules（"don't ask again" 双向传播）、
  HookRunner 与 TaskRegistry（后台任务退出清理由顶层统一负责）；
- 工具集先按 :data:`~openx.orchestration.subagent.CHILD_EXCLUDED_TOOLS` 结构性
  裁剪（task/ask_user/enter_plan_mode/exit_plan_mode/choose_mode——禁套娃、不打断用户、
  不触审批流与模式询问），再按规格的 ``tools`` 白名单取交集；
- 子代理**无** ``task`` / ``workflow`` 工具 → 天然无法派生孙代理
  （只许一层委派，工作流亦禁嵌套）；
- 子代理不落盘会话（``session_store`` 恒 None）；
- 系统提示追加规格的角色指令 + SUBAGENT_INSTRUCTIONS 行为契约
  （最终文本即返回值）。

MCP 支持（Phase 9）
===================
``settings.json`` 的 ``mcpServers`` 配置的远程工具经 :mod:`openx.mcp`
接入：``__init__`` 只解析配置；CLI 入口调用 ``await agent.startup()``
建连并把 ``mcp__*`` 工具登记进 ``self.tools``，``await agent.shutdown()``
幂等收尾。MCP 故障一律降级为警告、绝不打断主流程。子代理直接复用父
已连接的 MCP 工具实例（不自己建连）。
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

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from . import model_groups as _model_groups
from .config import OpenXConfig
from .kernel.audit.hooks import (
    HookRunner,
    build_precompact_payload,
    build_sessionend_payload,
    build_sessionstart_payload,
    build_stop_payload,
)
from .instructions import (
    BASE_SYSTEM_PROMPT,
    load_instructions,
    reload_instructions,
    InstructionRegistry,
    ProjectInfo,
    PLAN_MODE_INSTRUCTIONS,
    MANUAL_MODE_INSTRUCTIONS,
    AUTO_MODE_INSTRUCTIONS,
    SUBAGENT_INSTRUCTIONS,
    STRUCTURED_OUTPUT_INSTRUCTIONS,
    detect_project_type,
    _CONFIG_FILES,
    goal_mode_instructions,
)
from .goal import (
    MAX_TURNS as GOAL_MAX_TURNS,
    NUDGE_LIMIT as GOAL_NUDGE_LIMIT,
    STATE_ABORTED as GOAL_ABORTED,
    STATE_FAILED as GOAL_FAILED,
    GoalSession,
)
from .llm import LLMClient, StreamDone
from .mcp import MCPManager
from .permissions import PermissionLevel
from .orchestration.fleet import FleetMonitor
from .orchestration.history import ConversationHistory, SUMMARY_MARKER
from .kernel.recovery import (
    INTERRUPTED_TOOL_RESULT,
    REASON_GATE_TRIPPED,
    REASON_TOOL_ROUND,
    ResumePlan,
)
from .orchestration.sessions import SessionMeta, SessionStore
from .orchestration.subagent import CHILD_EXCLUDED_TOOLS, load_subagent_specs
from .kernel.sandbox.host import ToolHost
from .kernel.assembly.context import PromptHost
from .kernel.audit.admission import Contribution
from .kernel.audit.guard import Verdict
from .services import assembly
from .services.checkpoint import CheckpointManager
from .services.interrupt import InterruptController
from .tools.ask_user_tool import AskUserTool
from .tools.mode_tools import ChooseModeTool
from .tools.plan_tools import EnterPlanModeTool, ExitPlanModeTool
from .tools.goal_tools import (
    GOAL_TOOL_NAMES,
    GoalClarifyTool,
    GoalPlanTool,
    GoalVerifyTool,
)
from .tools.plugin_tools import (
    ListPluginsTool,
    LoadPluginTool,
    PluginHelpTool,
    UnloadPluginTool,
)
from .tools.write_plugin_tools import (
    PromotePluginTool,
    TestPluginTool,
    WritePluginTool,
)
from .tools.plugin_manager_tool import PluginInspectTool, PluginManagerTool
from .tools.subagent_tool import TaskTool
from .tools.workflow_tool import WorkflowTool
from .tools.skill_tool import SkillTool
from .tools.prompt_tool import LoadPromptTool
from .orchestration.tasks import TaskRegistry
from .memory import MemoryStore
from .coding_memory import CodingMemoryStore
from .services.exploration import explore_project as _explore_project
from .services.tool_executor import ToolExecutor
from .skills import (
    Skill,
    list_supporting_files,
    load_skill_body,
    load_skills,
)
# 按需加载的提示包（渐进披露的第二条通道，区别于用户可装的 skills）：
# 目录常驻、正文懒加载。装载纯内存，不可能失败。
from .prompt_packs import (
    PromptPack,
    PromptPackRegistry,
    active_names as _active_pack_names,
    load_prompt_packs,
)
from .tools.base import Tool
from .tools.structured_output import StructuredOutputTool
# 注：具体工具类（file/shell/git/…）已迁至 openx/builtin/tools.py——
# 内置工具集是 base bundle 内置插件，agent 经内核消费注册表（"一切能力皆插件"）。
from .ui.console import Console


@dataclass
class AgentState:
    """单轮对话的临时状态。

    ``messages`` 是本轮发给 LLM 的完整消息序列（含 system + 历史 + 本轮新增）。
    ``tool_rounds`` 记录本轮已发生的工具往返次数，防止无限循环。
    """

    messages: list[dict[str, Any]] = field(default_factory=list)
    tool_rounds: int = 0


# 结构化输出捕获哨兵：区别于"捕获到 None"（schema 允许 null 时合法）。
_UNSET: Any = object()


@dataclass
class _TurnProgress:
    """``stream_run`` 与其循环体 ``_turn_stream`` 共享的回合进度。

    存在的理由是**取消边界**：循环体在子生成器里、取消处理在包装层，
    两者只能靠一个共享的可变对象对话。两个字段各有明确职责：

    - ``parts``：**当前在途轮**已生成、但还没折叠进 ``new_turn`` 的文本。
      取消落在生成中途时，它就是"部分回答"的唯一来源（``new_turn`` 里
      一个字都没有--assistant 消息要等 ``StreamDone`` 才成型）；
    - ``committed``：本轮是否已并入历史。已并入就绝不再并一次，否则
      历史里会出现两遍同一轮。
    """

    parts: list[str] = field(default_factory=list)
    committed: bool = False

    def feed(self, event: Any) -> None:
        """收一个流事件：只留文本 token（reasoning 是展示层的东西，不落历史）。"""
        if isinstance(event, str):
            self.parts.append(event)

    @property
    def text(self) -> str:
        return "".join(self.parts)

    def reset_round(self) -> None:
        """轮收口（``StreamDone`` 到手）：正文已进 response，别再重复计入。"""
        self.parts.clear()


# 触顶收尾指引：工具往返达到 max_tool_rounds 时，agent 不再继续循环，而是
# 追加一次**不带工具**的最终请求，让模型总结"已做/未做/下一步"而不是硬断。
# 只注入当次请求、绝不落盘——回放/历史只见模型给出的总结正文。
_WRAP_UP_PROMPT = (
    "You have reached the tool-call limit for this turn and can no longer "
    "call tools. Do NOT call any tools now. Write a concise wrap-up: what "
    "has been completed, what is still unfinished, and the single most "
    "useful next step for the user to continue."
)

# 被打断的回合并入历史时的收尾标注（assistant 角色）：模型读到它才知道
# 自己上一句是被截断的，而不是"话就说完了"。没有正文时用另一句，避免
# 落一条空 content 的 assistant 消息（部分 provider 会直接拒）。
_INTERRUPTED_MARK = (
    "\n\n[Response interrupted by the user; the text above is partial.]"
)
_INTERRUPTED_NO_TEXT = (
    "[Response interrupted by the user before any output was produced.]"
)

# ── 计划面板新鲜度（todo staleness）────────────────────────────────
#
# 计划面板（deck 的 Plan 块）渲染的就是 ``agent.todos``，而这份清单只在模型
# 主动调 ``todo_write`` 时才变。一次长回合里模型能连着跑十几轮工具再想起更新
# 它——过期期间面板以**现在进行时**显示旧账（``✢ 编写 X`` 用的是 activeForm，
# 语义就是"正在做什么"），于是它一直在说早已干完的活。用户报告"Plan 与实际
# 进展完全不匹配"，根因就在这里：面板没画错，数据过期了，而且没有任何人提醒。
#
# 两道闸一起上：
#   1. 计数 + 提醒（本模块）：越过阈值就把一段提醒拼进系统提示，让模型自己
#      去更新——闭环靠的是"模型看到 → 写一次 → 计数归零 → 提醒消失"；
#   2. 面板标注（``ui/_deck.plan_queue_lines``）：过期期间 Plan 头行带
#      ``▲ stale``，用户永远能分清"这是旧账"与"这是卡住了"。
#
# 阈值按**工具往返**计（一次带工具调用的模型请求 = 决策点一次），不按工具调用
# 数计：并行批次里一次往返可能有五六个调用，而"你有 6 次机会更新计划都没更新"
# 才是要盯的事实。
TODO_STALE_ROUNDS = 6

# 过期提醒正文。**刻意不含计数字面量**：文本恒定，``message[0]`` 在过期期间
# 逐轮不变，不会打断 provider 侧的前缀缓存（``_sync_system_message`` 的等值
# 判断也只在"新鲜 ↔ 过期"翻转时写一次）。两条出路都写明白——更新，或传空
# 清单收摊——让退出比硬扛便宜，否则模型会对着提醒一轮轮地装作没看见。
_TODO_STALE_NOTE = (
    "\n\n## Plan freshness\n\n"
    "The task list above has not been updated for several tool rounds, so it "
    "probably no longer matches what you have actually done. The Plan panel the "
    "user is looking at renders exactly this list, including the `in_progress` "
    "line that claims you are still working on something you may have finished. "
    "Call `todo_write` now with the real state (the full list, exactly one "
    "`in_progress`) — or with an empty list if this plan is done or abandoned."
)


@dataclass
class ToolStartEvent:
    """stream_run 结构化事件：一次工具调用开始。

    REPL 把它渲染成 ``● <name>`` 暗色指示行；headless stream-json 模式
    直接序列化成 ``tool_use`` 事件——展示格式不再混进模型数据流。

    ``call_id`` / ``round`` 是**配对与分组**的事实（serve 任务流消费）：
    并行批次里同名工具会有多个，缺了 id 端只能按"同名后进先出"猜；
    ``round`` 是本回合第几次模型请求产生这批调用。默认空/0——既有
    消费方（REPL / fleet / stream-json）零改动。
    """

    name: str
    arguments: str = ""
    call_id: str = ""
    round: int = 0


@dataclass
class ToolResultEvent:
    """stream_run 结构化事件：一次工具结果返回。

    ``output`` 为完整结果文本（截断与着色由消费方按场景决定：REPL
    回显前 500 字符，stream-json 另设上限）。

    ``call_id`` / ``round`` 与同批 ``ToolStartEvent`` 对齐（见上）。
    """

    name: str
    output: str
    is_error: bool = False
    call_id: str = ""
    round: int = 0


class OpenXAgent:
    """OpenX 核心 agent —— 管理带工具调用的对话循环。"""

    def __init__(
        self,
        config: OpenXConfig,
        session_store: SessionStore | None = None,
        session_id: str | None = None,
        console: Console | None = None,
        parent: "OpenXAgent | None" = None,
        tool_allowlist: list[str] | None = None,
        subagent_extra: str = "",
        structured_schema: dict | None = None,
        binding_role: str = "main",
        binding_model_override: str | None = None,
    ):
        self.config = config
        # console：子代理共享父的 console（同一终端）；顶层自建
        self.console = console if console is not None else Console(config)
        self.workspace = Path(config.workspace).resolve()

        # ── LLM 接入（模型组 modelGroups 角色绑定）─────────────────
        # 本 agent 自己的 ``self.llm``/run 循环绑定的角色：顶层 = main，
        # 子代理 = exec（task/任务委派），经 config.role_settings 解析出
        # （组内共享 key/base、per-role 可覆盖；角色缺席回落 main 绑定）。
        # 须在 ensure_loaded 之后取实现（内核注册表就绪）。
        from .kernel import get_kernel

        self._bind_role = _model_groups.canonical_role(binding_role) or binding_role
        self._binding_model_override = binding_model_override
        self._group_name, settings = config.role_settings(binding_role)
        if binding_model_override:
            settings["model"] = binding_model_override
        self._provider_name = self._group_name
        self._provider_settings = settings
        # 角色客户端惰性缓存（exec/mini/modal 只在用到时按组内配置创建）
        self._role_clients: dict[str, Any] = {}
        self._role_settings_cache: dict[str, dict] = {}

        kernel = get_kernel()
        kernel.ensure_loaded(str(self.workspace))
        impl = assembly.resolve_provider_impl(kernel, self._provider_settings)
        if impl is None:
            # kind 未注册（如 anthropic SDK 未装）：警告并回落 openai-compat。
            # LLMClient(impl=None) 自动退到直连实现；product 不带病运行。
            warn = getattr(self.console, "print_warning", None)
            if callable(warn):
                try:
                    warn(
                        f"Provider implementation "
                        f"'{self._provider_settings.get('kind')}' unavailable "
                        "(missing SDK?); falling back to openai-compat."
                    )
                except Exception:
                    pass
        self.llm = LLMClient(
            config,
            impl=impl,
            policy_overrides=self._provider_settings,
        )
        # LLM 重试可见性：每次重试打印一行警告（_notify_retry 内部经弹窗
        # 钩子暂停流式 Live，避免重绘区夹杂输出；钩子缺省 → 零行为变化）
        self.llm.on_retry = self._notify_retry
        # 把生效绑定投影回 config（仅 echo：组名 + main 模型，供 header/
        # session meta / init event / serve 展示）。凭据不投影——只在
        # self._provider_settings / LLM 客户端里。
        config.active_group = self._group_name
        config.model = self._provider_settings.get("model") or config.model

        # ── 子代理（child）模式状态（Phase 8，必须在 _build_tools 之前就位）──
        # parent 非 None → 本 agent 是 task 工具派生的子代理：工具集裁剪、
        # 共享父的 rules/hooks/tasks、系统提示追加子代理契约（见模块 docstring）
        self._parent = parent
        # 规格声明的工具白名单（None = 除结构性排除外全部保留）
        self._tool_allowlist = tool_allowlist
        # 规格 .md 正文 → 追加进系统提示的角色指令
        self._subagent_extra = subagent_extra
        # 结构化输出契约（仅子代理路径注入）：非 None 时 _build_tools 追加
        # structured_output 工具、系统提示追加强制契约；StructuredOutputTool
        # 校验通过后把结果写入 _structured_result 并终止运行循环。
        self._structured_schema = structured_schema
        self._structured_result: Any = _UNSET

        # ── 会话标识与 hooks（Phase 5）──────────────────────────
        # session_id：钩子 payload 里标识本次会话；Phase 6 会话持久化复用它
        # 作为会话文件名（恢复会话时由 CLI 传入原 id，保持三者一致）
        self.session_id = session_id or uuid.uuid4().hex[:12]
        # 会话持久化存储（Phase 6）：None → 不落盘（测试/嵌入式用法）。
        # 子代理恒为 None——委派任务的中间过程不进会话文件。
        self.session_store = session_store
        # 记账接线（K2b）：内核 emit -> 会话账本。须在 _build_tools 之前
        # 挂接--组合决议与插件装载事件在首次 ensure_loaded 时产生；seq
        # 从既有信封条目续起（恢复会话不重号）。子代理不落盘，自然不挂。
        if session_store is not None:
            from .kernel import get_kernel

            get_kernel().attach_ledger(
                session_store.append_event,
                session=self.session_id,
                start_seq=session_store.ledger_start_seq(),
                # 哈希链也续接：只续 seq 不续链，等于在恢复后的第一条事件上
                # 断链--恰好是我们最需要链来证明"历史没被改过"的时刻。
                start_digest=session_store.ledger_tail_digest(),
            )
        # 容灾（回合级 checkpoint）：无会话存储时整体 no-op（子代理正是如此
        # --委派任务的中间过程不该进会话文件，也就无所谓续跑）。
        self._checkpoint = CheckpointManager(self, session_store)
        # 中断控制器：由端层安装信号（signal 只在主线程可用）、端层登记
        # 取消目标。agent 只在取消分支里向它问一句"是谁打断的"。
        self.interrupt: InterruptController | None = None
        # CLI 挂上的待用恢复方案（--recover 路径）。放这里而不是穿参数，
        # 是为了不动 interactive / single_shot / serve 三处的调用签名；
        # 取用即清空（见 _consume_resume）。
        self.pending_resume: Any = None
        # provider_selected（M5，origin=kernel）：agent 绑定 provider 留痕--
        # "这次回答用了哪个模型"的答案来源。须在 attach_ledger 之后 emit
        # 才落账本；emit 本身安全（未挂接 sink 时仅内存计数，绝不炸）。
        self._emit_provider_selected(origin="kernel")
        if parent is not None:
            # 子代理复用父的 HookRunner（同一 settings 合并结果）；绝不覆盖
            # 共享对象上的 session_id——钩子 payload 仍归属父会话。
            self.hooks = parent.hooks
        else:
            # hooks：全局 + 项目 settings.json 合并加载；注入 ToolExecutor 供
            # PreToolUse/PostToolUse 使用，UserPromptSubmit/Stop 由 REPL/agent 触发
            self.hooks = HookRunner.load(str(self.workspace))
            self.hooks.session_id = self.session_id

        # ── 权限模式（manual/auto/plan/goal，唯一状态源）────────────
        # 必须在 executor/schema/prompt 计算之前就位。启动默认 manual
        # （只读放行、写入逐项授权）；子代理**快照**派生时刻的父模式
        # （共享 console + rules，manual 父的子代理写入照样逐项弹窗）。
        # plan_mode 属性与 set_plan_mode 包装器保留旧 API 兼容。
        self._mode: str = parent._mode if parent is not None else "manual"
        # 进入 plan 前的 auto_approve 与模式，退出时原样还原（重复进入
        # plan 不覆盖最初的保存值）
        self._pre_plan_auto_approve: bool | None = None
        self._pre_plan_mode: str | None = None
        # choose_mode 本会话是否已弹过（防重复打扰；主动 /mode manual
        # 回切时复位，允许再次询问）
        self.mode_choice_offered: bool = False
        # 能否进入 plan 模式（复杂任务的自动入口，见 EnterPlanModeTool）。
        # 计划模式的出口是**审批弹窗**，非交互运行（single-shot / headless）
        # 拿不到人：要么卡住、要么按数字菜单默认值静默批准。故 single-shot
        # 入口显式置 False——工具从 schema 消失、提示里不再提计划，工具体
        # 还有第二道检查。
        # 注意：这是**启动期**开关，改动本身不触发重建；入口在起第一个回合
        # 之前设置（先于 set_mode / 任何 schema 计算），故无需重建。
        self.plan_entry_enabled: bool = True

        # ── Goal 模式（三段式收敛，见 goal.py）──────────────────────
        # ``_goal`` 是唯一状态源，mode == "goal" 当且仅当它 is_open —— 目标
        # 活着就必须有模式在推进它，反之亦然（见 set_mode 的离开分支）。
        self._goal: GoalSession | None = None
        # 进入 goal 前的模式：退出时原样还原（镜像 _pre_plan_mode 的写法）
        self._pre_goal_mode: str | None = None
        # 一次性"合成回合"：/goal 起跑与阶段推进由它给出下一轮指令，入口
        # 取用即清空（同 pending_resume 纪律）。**只由 agent 写**，入口只读。
        self.pending_turn: str | None = None

        self.tool_executor = ToolExecutor(
            self.console, auto_approve=config.auto_approve,
            hook_runner=self.hooks,
            # 子代理共享父的 PermissionRules 对象：父批准的 "don't ask again"
            # 规则对子代理立即生效，子代理批准的同理回流（同一对象，双向传播）
            rules=parent.tool_executor.rules if parent is not None else None,
            mode=self._mode,
        )

        # ── 会话级状态（跨轮持久）──────────────────────────────
        # 对话历史：不含 system 消息，只存 user/assistant/tool 序列
        self.history = ConversationHistory(max_tokens=config.max_history_tokens)
        # 缓存系统提示，避免每轮重新拼装；指令/工作区变更时重建
        self._system_prompt: str = ""
        # 累计 token 用量（供 /cost 与退出用量面板展示）
        self.total_input_tokens: int = 0
        self.total_output_tokens: int = 0
        # 累计缓存命中 token（provider 报告的可选字段，未报告恒 0）
        self.total_cached_tokens: int = 0
        # 累计插件 schema token（装配预算口径估算：每轮 LLM 调用把当时
        # ACTIVE 插件的 schemaTokens 之和记一笔；内置恒 0 = 基线不归插件）
        self.total_plugin_tokens: int = 0
        # 已记账的回合数（P-E turn_usage 的 turn_index；仅顶层会话 agent 递增）
        self._usage_turns: int = 0
        # 任务清单：与 TodoWriteTool 共享同一 list 对象
        self.todos: list[dict[str, Any]] = []
        # 距上次写清单已过去的工具往返数（计划面板新鲜度，见 MODULE 常量
        # ``TODO_STALE_ROUNDS``）。只在 ``todo_write`` 真被调用时归零——
        # 跨轮累加是刻意的：上一轮遗留的未完成计划同样会过期。
        self._todo_rounds_since_write: int = 0
        # 最近一次 run() 的工具往返数（headless JSON 输出的 num_turns）
        self.last_tool_rounds: int = 0
        # 子代理舰队监视器（v0.4.0 状态层）：task 工具 / 工作流在此登记
        # 子代理视图，StreamingService 5Hz 取快照渲染输入框下方的 deck。
        # 子代理也各自构造（永不渲染）——接线方 getattr 兜底，无行为变化。
        self.fleet = FleetMonitor()

        # ── MCP 支持（Phase 9）──────────────────────────────────
        # 只解析配置、不建连接（连接发生在 startup()）。子代理同样加载
        # 配置，但子代理从不调用 startup()/shutdown()——它们的 MCP 工具
        # 直接复用父已连接的共享实例（见 _build_tools）。
        self.mcp = MCPManager.load(str(self.workspace))
        # startup()/shutdown() 幂等守卫（防重连、防重复关闭）
        self._started = False

        # 持久化记忆（~/.openx/memory/）——必须先于工具注册表：
        # MemoryTool 以引用方式持有 coding_memory（_build_tools 内构造）
        self.memory = MemoryStore()

        # Coding Agent 结构化记忆（项目级 + 全局）
        self.coding_memory = CodingMemoryStore(workspace=str(self.workspace))
        # E6 召回回账：上一次组提示并入的记忆 id（去重用——同一提示版本不重复记账）
        self._last_recall_ids: list[str] = []

        # 构建工具注册表（todos 与 console 以引用方式注入相应工具）
        self.tools: dict[str, Tool] = self._build_tools()
        self.tool_schemas = self._compute_tool_schemas()

        # 插件 UI 面板征集器（ui/v1，P-D）：交互层把它传给 StreamingService，
        # deck 每帧征集插件面板（崩溃跳过/熔断在收集器内，渲染帧不被插件
        # 拖死）。子代理不消费（面板只进顶层渲染），接线方 getattr 兜底。
        from .kernel import get_kernel

        self.ui_panels = assembly.UiPanelCollector(get_kernel())

        # 已安装的 skills（目录布局 personal/project + 旧扁平 + Claude 互操作）
        self.skills: dict[str, Skill] = load_skills(self.workspace)
        # 已激活 skill → 挂上的会话内存态 allow 模式（渐进披露的作用域，
        # 绝不落盘；deactivate/reload 时摘下）
        self._active_skills: dict[str, list[str]] = {}

        # 提示包（prompt packs，渐进披露的第二条通道）：目录恒在系统提示，
        # 正文只在激活后展开。**子代理恒为空 registry** —— 能力继承 = 父集
        # 的子集（与工具实例化、context 片段同款口径）：委派下去的活儿不该
        # 顺带继承"写插件"这类顶层契约，白付 token 还会误导它去改插件。
        self.prompt_packs: PromptPackRegistry = (
            load_prompt_packs() if parent is None else PromptPackRegistry()
        )
        # 本次会话已激活的 pack 名（会话内存态，绝不落盘——重启即回到
        # "只背目录"的初始状态，这正是按需加载的意义）
        self._active_prompt_packs: set[str] = set()

        # 加载 OPENX.md 指令文件，并构建初始系统提示
        self._instructions: InstructionRegistry = load_instructions(self.workspace)
        self._system_prompt = self._build_system_prompt()

        # 单一 Console 同步：状态行/弹窗与 agent 共用一个 console 实例
        # （main.py 传入；子代理共享父 console → 模式相同，赋值幂等）
        self.console.mode = self._mode

    # ── 结构化输出 ─────────────────────────────────────────────

    def has_structured_result(self) -> bool:
        """是否已捕获经校验的结构化结果（schema 契约是否履行）。"""
        return self._structured_result is not _UNSET

    @property
    def structured_result(self) -> Any:
        """已捕获的结构化结果对象（任意 JSON 值，含合法的 null）。

        未捕获时访问抛 ``RuntimeError``——调用方须先查
        :meth:`has_structured_result`（_UNSET 哨兵不外泄）。
        """
        if self._structured_result is _UNSET:
            raise RuntimeError(
                "structured_result accessed before capture; "
                "check has_structured_result() first"
            )
        return self._structured_result

    # ── 系统提示与指令 ───────────────────────────────────────────

    def _build_system_prompt(self) -> str:
        """构建系统提示：基础提示 + 记忆内容 + 注册项片段 + 当前 todo 进度。

        K7 收口后，OPENX.md 指令 / skills 目录 / 记忆系统说明**不再由本方法
        直连 import**--它们是 context/v1 注册项（``builtin-context``），经
        ``collect_context_fragments`` 按 priority 升序并入。这里只留 loop 的
        常驻身份（base 提示）与**记忆内容**（``memory`` / ``coding_memory``
        后端属 ``memory_backends``，未收口）。
        """
        prompt = BASE_SYSTEM_PROMPT.rstrip()

        # 注入持久化记忆
        memory_context = self.memory.build_context_prompt()
        if memory_context:
            prompt += memory_context

        # 注入 Coding Agent 结构化记忆（带 token 预算控制）
        recalled: list = []
        coding_mem_prompt = self.coding_memory.build_context_prompt(collect=recalled)
        if coding_mem_prompt:
            prompt += coding_mem_prompt
        self._emit_memory_recall(recalled)

        # 上下文协议（context/v1，K7 收口）：按 priority 升序征集片段--
        # 内置片段在前（OPENX.md 指令 10 / 记忆说明 40 / skills 目录 50 /
        # 提示包目录 60），用户插件片段走默认 100，恒在内置之后。子代理不
        # 继承用户插件贡献（能力继承 = 父集的子集，与工具实例化同款口径）；
        # 单插件崩溃由征集侧隔离，不炸提示组装。host 是只读投影
        # （PromptHost）--片段生产者拿不到 agent 本体，且按**形参容量**接收。
        try:
            from .kernel import get_kernel

            fragments = assembly.collect_context_fragments(
                get_kernel(),
                assembly.CONTEXT_BUDGET,
                include_plugins=self._parent is None,
                payload=PromptHost(
                    workspace=self.workspace,
                    instructions=self._instructions,
                    skills=self.skills,
                    budget=assembly.CONTEXT_BUDGET,
                    # 提示包：目录恒在，正文只对已激活的展开。子代理是空
                    # registry → 片段零贡献（见 __init__）。
                    prompt_packs=self.prompt_packs,
                    active_prompt_packs=self._active_prompt_packs,
                ),
            )
        except Exception:
            fragments = []
        for fragment in fragments:
            prompt += "\n\n" + fragment

        # 若存在任务清单，注入进度摘要，让模型感知当前状态
        if self.todos:
            lines = ["", "## Current Task List", ""]
            for t in self.todos:
                mark = {"pending": "[ ]", "in_progress": "[~]", "completed": "[x]"}.get(
                    t.get("status", "pending"), "[ ]"
                )
                lines.append(f"{mark} {t.get('content', '')}")
            lines.append(
                "\nKeep this list updated via the todo_write tool. "
                "Have exactly one task in_progress at a time."
            )
            prompt += "\n".join(lines)

        # 模式指令（仅顶层 agent 注入——子代理无 choose_mode/exit_plan_mode，
        # 模式仅影响其闸门行为，不改变提示）
        if self._parent is None:
            if self._mode == "plan":
                prompt += PLAN_MODE_INSTRUCTIONS
            elif self._mode == "manual":
                prompt += MANUAL_MODE_INSTRUCTIONS
            elif self._mode == "auto" and self.plan_entry_enabled:
                # 计划入口不可用（headless）时连提都不提：工具本来就看不见
                prompt += AUTO_MODE_INSTRUCTIONS
            elif self._mode == "goal":
                # goal 段的内容随**阶段/契约/失败记录**变化（不是每轮都变），
                # 由状态机自己生成（见 goal.py::phase_section）
                prompt += goal_mode_instructions(self._goal)
            # P-F 模型自产插件：编写契约**不再常驻**——它是 ``plugin-authoring``
            # 提示包（``prompt_packs.py``），目录在提示里、正文按需加载。
            # 契约体积不小，而"这轮并不需要写插件"才是绝大多数回合。

        # 子代理模式（Phase 8）：规格 .md 正文的角色指令 + 子代理行为契约
        # （最终文本即返回值、不得提问、结果自包含）
        if self._subagent_extra:
            prompt += "\n\n## Sub-agent role instructions\n\n"
            prompt += self._subagent_extra.strip()
        if self._parent is not None:
            prompt += SUBAGENT_INSTRUCTIONS

        # 结构化输出契约（带 schema 的子代理）：覆盖"最终文本即返回值"
        # 的默认语义——结果只认 structured_output 一次调用。坏 schema
        # 序列化失败时降级跳过（_build_tools 侧仍注入工具，双保险）。
        if self._structured_schema is not None:
            try:
                schema_json = json.dumps(
                    self._structured_schema, ensure_ascii=False, indent=2
                )
            except (TypeError, ValueError):
                schema_json = str(self._structured_schema)
            prompt += STRUCTURED_OUTPUT_INSTRUCTIONS.format(schema=schema_json)

        return prompt

    # ── Skills（渐进披露：目录注入 + 按需加载）────────────────────

    def reload_skills(self) -> None:
        """重新装载 skills 并重建系统提示（安装/卸载后调用）。

        同时摘下已卸载 skill 残留的会话内存态 allow 模式。
        """
        self.skills = load_skills(self.workspace)
        self._system_prompt = self._build_system_prompt()
        for stale in [n for n in self._active_skills if n not in self.skills]:
            self.deactivate_skill(stale)

    def _apply_skill_tools(self, skill: Skill) -> list[str]:
        """把 skill 的 ``allowed-tools`` 挂为**会话内存态** allow 模式。

        直接 append ``rules.allow``，**绝不调用 ``save()``**——技能预批准只在
        本次会话生效、卸载即摘，不写入 ``settings.json``（否则「装一个技能」
        等于永久放宽权限）。返回本次新增的模式，供 :meth:`deactivate_skill` 撤销。

        注意：allow 规则**不豁免**高风险工具恒弹窗的不变量（Guard 侧
        ``is_high_risk`` 在任何模式下仍强制确认），deny 规则亦优先于 allow。
        """
        added: list[str] = []
        rules = getattr(self.tool_executor, "rules", None)
        if rules is None or not skill.allowed_tools:
            return added
        for tool_name in skill.allowed_tools:
            pattern = f"{tool_name}(*)"
            if pattern not in rules.allow:
                rules.allow.append(pattern)
                added.append(pattern)
        return added

    def deactivate_skill(self, name: str) -> None:
        """摘下该 skill 挂上的 allow 模式（幂等；未激活则无操作）。"""
        patterns = self._active_skills.pop(name, [])
        rules = getattr(self.tool_executor, "rules", None)
        if rules is None:
            return
        for pattern in patterns:
            if pattern in rules.allow:
                rules.allow.remove(pattern)

    async def _run_skill_injection(self, command: str) -> str:
        """执行 ``!`cmd` `` 注入命令——**经执行闸**（Guard/hooks/账本/审计）。

        绝不在提示组装期裸跑子进程：与普通工具调用同一裁决路径，故 ASK
        权限、PreToolUse 钩子、白名单预批准、账本记录全部适用。
        """
        tool = self.tools.get("shell")
        if tool is None:
            return ""
        import json as _json

        result, _approved = await self.tool_executor.execute(
            "shell",
            tool,
            _json.dumps({"command": command}),
            f"skill-inject:{command[:24]}",
        )
        return result.output if result.success else (result.error or "")

    async def activate_skill(self, name: str, arguments: str = "") -> str:
        """按需加载 skill 正文（渐进披露）：``/<name>`` 与 ``skill`` 工具共用。

        - 命中后把该 skill 的 ``allowed-tools`` 挂为会话内存态 allow（不落盘）；
        - 正文里的 ``!`cmd` `` 注入命令经执行闸跑，以其输出替换占位符；
        - 未命中抛 ``KeyError``（调用方转成用户可读提示）。
        """
        skill, body, commands = load_skill_body(self.skills, name, arguments)
        for command in commands:
            try:
                output = await self._run_skill_injection(command)
            except Exception as e:  # 注入失败绝不拖垮 skill 加载
                output = f"(injection failed: {e})"
            body = body.replace(f"!`{command}`", output)
        if skill.allowed_tools:
            self._active_skills[skill.name] = self._apply_skill_tools(skill)
        return body

    def skill_summary(self, name: str) -> str:
        """``/<name>`` 与 ``/skill show`` 的元信息头（目录/级别/附带文件）。"""
        skill = self.skills.get(name)
        if skill is None:
            raise KeyError(name)
        parts = [f"{skill.name} [{skill.level}]"]
        if skill.description:
            parts.append(skill.description)
        if skill.allowed_tools:
            parts.append(f"pre-approved: {', '.join(skill.allowed_tools)}")
        supporting = list_supporting_files(skill)
        if supporting:
            parts.append(f"files: {', '.join(supporting)}")
        if skill.legacy:
            parts.append("legacy flat layout")
        return "\n".join(parts)

    # ── Prompt packs（渐进披露的第二条通道）──────────────────────
    #
    # 与 skills 同一条哲学（目录常驻、正文按需），区别在归属：skills 是用户/
    # 项目的指令包（可安装、可含附带文件），prompt packs 是产品内置的专业化
    # 片段（``prompt_packs.py`` 是唯一真源），随版本走、不需要安装。
    #
    # 三条激活通道全部落在 :meth:`activate_prompt_pack` 这一个实现上：
    # ``load_prompt`` 工具（模型主动）/ ``/prompt`` 命令（用户显式）/
    # 关键词自动（:meth:`auto_activate_prompt_packs`）；``write_plugin`` 还有
    # 一条兜底激活（见 ``tools/write_plugin_tools.py``）。

    @property
    def active_prompt_packs(self) -> list[str]:
        """已激活的 pack 名（注册序，未知名已滤掉）。"""
        return _active_pack_names(self._active_prompt_packs, self.prompt_packs)

    def activate_prompt_pack(
        self, name: str, *, reason: str = "manual"
    ) -> PromptPack:
        """激活一个提示包：正文下一轮进系统提示。

        - 未知名抛 ``KeyError``（调用方转成用户可读提示）；
        - **幂等**：已激活则直接返回，不重复记账、不重复重建提示——模型一个
          回合里连调两次 ``load_prompt`` 不该在账本里留两条；
        - 副作用三件套（集合 + 账本事件 + 提示重建）都在这里，故三条激活
          通道共享同一语义。

        ``reason`` 记它从哪条通道来（``keyword`` / ``tool`` / ``command`` /
        ``write_plugin``），见 ``kernel.protocol.prompt_pack``。
        """
        pack = self.prompt_packs.get(name)
        if pack is None:
            raise KeyError(str(name or "").strip())
        if pack.name in self._active_prompt_packs:
            return pack
        self._active_prompt_packs.add(pack.name)
        self._emit_prompt_pack(pack.name, reason, pack.chars)
        # 目录里的 [loaded] 标记 + 正文本身：下一轮请求前由
        # _sync_system_message 同步进消息序列。
        self._system_prompt = self._build_system_prompt()
        return pack

    def deactivate_prompt_pack(self, name: str) -> bool:
        """摘下一个提示包（幂等）：正文退出系统提示，目录仍在。

        返回是否真的摘下——``/prompt off <name>`` 据此区分"摘了"与"本来
        就没开"。
        """
        target = str(name or "").strip()
        if target not in self._active_prompt_packs:
            return False
        self._active_prompt_packs.discard(target)
        self._emit_prompt_pack(target, "deactivate", 0)
        self._system_prompt = self._build_system_prompt()
        return True

    def auto_activate_prompt_packs(
        self, text: str | list[dict[str, Any]] | None
    ) -> list[str]:
        """关键词自动激活（用户消息进来时调用）：返回本次**新**激活的 pack 名。

        triggers 是子串匹配（中文没有空格可切，见 ``prompt_packs.match``），
        「宁窄勿宽」由 pack 表本身把关；误命中代价只是白付一份正文 token，
        漏命中有 ``load_prompt`` 与 ``/prompt`` 两条人工通道兜着。
        """
        payload = self._user_text(text)
        if not payload:
            return []
        activated: list[str] = []
        for name in self.prompt_packs.match(payload):
            try:
                self.activate_prompt_pack(name, reason="keyword")
            except KeyError:  # pragma: no cover - match 只回已注册名
                continue
            activated.append(name)
        return activated

    @staticmethod
    def _user_text(user_message: Any) -> str:
        """从用户消息里取纯文本（多模回合是 content parts 列表）。"""
        if isinstance(user_message, str):
            return user_message
        if not isinstance(user_message, list):
            return ""
        return "\n".join(
            str(part.get("text") or "")
            for part in user_message
            if isinstance(part, dict) and part.get("type") == "text"
        )

    def _emit_prompt_pack(self, name: str, reason: str, chars: int) -> None:
        """记账：``prompt_pack`` 事件（"模型怎么会突然知道这份契约"）。

        与 ``_emit_memory_recall`` 同一条纪律：仅持有 ``session_store`` 的
        顶层 agent 落账（子代理共享内核但不落盘）；emit 异常绝不打断激活。
        """
        if self.session_store is None:
            return
        try:
            from .kernel import get_kernel
            from .kernel.protocol import prompt_pack

            get_kernel().emit(
                "prompt_pack",
                prompt_pack(name, reason, chars=chars),
                origin="kernel",
            )
        except Exception:
            pass

    def reload_instructions(self) -> InstructionRegistry:
        """从磁盘重新加载 OPENX.md。

        在运行期创建/编辑 OPENX.md（如 /init）后调用，使下一轮查询生效。
        同时重建缓存的系统提示。
        """
        self._instructions = reload_instructions(self.workspace)
        self._system_prompt = self._build_system_prompt()
        return self._instructions

    @property
    def instructions(self) -> InstructionRegistry:
        """当前已加载的指令注册表。"""
        return self._instructions

    # ── 多模态用户消息构造 ───────────────────────────────────────

    @staticmethod
    def build_user_content(
        text: str,
        images: list[str] | None = None,
    ) -> str | list[dict[str, Any]]:
        """构造用户消息内容，可选附带图片。

        无图片时返回纯字符串；有图片时返回 OpenAI 多模态 content parts 列表。

        Args:
            text: 用户文本。
            images: 可选的 base64 data URL 列表（如 ``data:image/png;base64,...``）。

        Returns:
            字符串（纯文本）或 content dict 列表（多模态）。
        """
        if not images:
            return text

        content: list[dict[str, Any]] = [
            {"type": "text", "text": text},
        ]
        for url in images:
            content.append({
                "type": "image_url",
                "image_url": {"url": url, "detail": "auto"},
            })
        return content

    # ── 工具注册表 ───────────────────────────────────────────────

    def _build_tools(self) -> dict[str, Tool]:
        """组装工具注册表：结构性工具 + 注册表能力工具 + MCP/子代理裁剪。

        注意：``TodoWriteTool`` 经 ToolHost 接收 ``self.todos`` 的引用，
        ``AskUserTool`` 接收 ``self.console`` 的引用，``ExitPlanModeTool``
        接收 agent 与 console 的引用——这样工具内部操作直接作用于
        agent 状态。
        """
        # 后台任务注册表（Phase 7）：shell 后台模式与 task_output/task_stop
        # 工具共享同一实例；目录惰性创建，构造本身不触碰磁盘。
        # 子代理复用父的注册表（Phase 8）：子代理派生的后台任务归顶层统一
        # 退出清理，避免孤儿进程。
        self.tasks = self._parent.tasks if self._parent is not None else TaskRegistry()

        from .kernel import get_kernel

        kernel = get_kernel()
        kernel.ensure_loaded(str(self.workspace))

        # 结构性工具（内核驻留编排核心，非插件；仅顶层 agent 持有）——
        # 恒先占位：插件同名工具在实例化时被拒并记警告（assembly 的
        # reserved），"内置优先"是结构性保证。子代理规格表副作用保持
        # 原语义：仅顶层填充（load_subagent_specs 坏文件跳过不报错）。
        registry: dict[str, Tool] = {}
        reserved: dict[str, str] = {}
        self._subagent_specs: dict = {}
        if self._parent is None:
            self._subagent_specs = load_subagent_specs(str(self.workspace))
            for tool in (
                AskUserTool(self.console),
                EnterPlanModeTool(self, self.console),
                ExitPlanModeTool(self, self.console),
                ChooseModeTool(self, self.console),
                # Goal 模式的三道阶段闸门（澄清 / 计划 / 比对）：只在 goal
                # 模式下可见，子代理天然拿不到（本块仅顶层执行）
                GoalClarifyTool(self, self.console),
                GoalPlanTool(self, self.console),
                GoalVerifyTool(self, self.console),
                TaskTool(self, self._subagent_specs),
                WorkflowTool(self),
                # 模型驱动装配元工具（P-A）：插件管理暴露给模型。list/help
                # 只读；load/unload 为 ASK，成功后经 _rebuild_tools 重建工具集。
                ListPluginsTool(kernel),
                PluginHelpTool(kernel),
                LoadPluginTool(kernel, self),
                UnloadPluginTool(kernel, self),
                # 模型自产插件（P-F）：write（ASK，admit 管线）/ test /
                # promote（ASK，决策记账）。
                WritePluginTool(kernel, self),
                TestPluginTool(kernel),
                PromotePluginTool(kernel),
                # S5b 插件管理面（对标 DSH plugin_manager / cordis_inspect）：
                # manager（ASK：install/set_enabled/list）+ inspect（ALLOW 只读）。
                PluginManagerTool(kernel, self),
                PluginInspectTool(kernel),
                # 渐进披露的模型侧入口（skill / prompt pack）：按需加载正文。
                SkillTool(self),
                LoadPromptTool(self),
            ):
                registry[tool.name] = tool
                reserved[tool.name] = "builtin-structural"

        # 能力工具 = base bundle 内置插件 + 用户插件（"一切能力皆插件"）：
        # 工厂按 ToolHost 实例化（K3a）——插件拿不到 agent 本体；注册序
        # 即优先级、内置恒首。用户插件工具仅顶层 agent 载入，子代理不
        # 继承（能力继承 = 父集的子集，内核详设 §2.5）。
        host = ToolHost(
            workspace=str(self.workspace),
            todos=self.todos,
            tasks=self.tasks,
            coding_memory=self.coding_memory,
            allow_write_outside_workspace=self.config.allow_write_outside_workspace,
            allowed_commands=self.config.allowed_commands,
            dangerous_commands=self.config.dangerous_commands,
            web_search_provider=self.config.web_search_provider,
            search_backend=self.config.search_backend,
            respect_gitignore=self.config.respect_gitignore,
            web_extract=self._web_extract_settings(),
        )
        registry.update(
            assembly.instantiate_tools(
                kernel,
                host,
                include_plugins=self._parent is None,
                reserved=reserved,
            )
        )

        # 已连接的 MCP 工具**不再直并**：remote 工具经晋升门注册进内核
        # （`mcp:<server>` 注册项，K6 pilot，见 startup/_register_mcp_contributions），
        # 由上面 `instantiate_tools` 一视同仁产出——provenance/校验/记账同门。
        # 子代理（include_plugins=False）不走内核，仍靠下面的父拷贝继承。

        # 子代理工具裁剪（Phase 8）：先结构性排除（task/ask_user/
        # exit_plan_mode），再按规格白名单取交集（None → 保留全部剩余）。
        if self._parent is not None:
            for excluded in CHILD_EXCLUDED_TOOLS:
                registry.pop(excluded, None)
            # MCP 工具继承父（Phase 9）：共享实例即可——transport 的
            # future 按 id 分发，父子并发调用互不干扰。放在白名单交集
            # **之前**，显式白名单可自然纳入/排除 mcp__* 工具。
            for name, tool in self._parent.tools.items():
                if name.startswith("mcp__"):
                    registry[name] = tool
            if self._tool_allowlist is not None:
                allowed = set(self._tool_allowlist)
                registry = {n: t for n, t in registry.items() if n in allowed}

        # 结构化输出出口（带 schema 的子代理专属）：放在白名单交集
        # **之后**——规格的工具白名单绝不能把它裁掉，否则结构化契约
        # 无法履行。无 schema 的 agent（含一切顶层 agent）永远没有它。
        if self._structured_schema is not None:
            registry[StructuredOutputTool.name] = StructuredOutputTool(
                self, self._structured_schema
            )
        return registry

    # ── Plan 模式与 schema 中心计算 ─────────────────────────────

    def _compute_tool_schemas(self) -> list:
        """Build OpenAI tool schemas with mode-based visibility.

        中心计算点：agent.__init__ 与 /workspace 重建都走这里。
        - plan mode：模型"看不见" ASK/DENY 级工具（write_file/edit_file/
          shell），只余只读工具与 exit_plan_mode 审批出口——第一道防线；
        - choose_mode 仅 manual 模式可见（非 manual 下模型看不见它，
          ToolExecutor 还有第二道防线）；
        - enter_plan_mode 仅 manual/auto 且 `plan_entry_enabled` 时可见
          （plan 下无意义；headless 无法审批计划，见该属性注释）；
        - goal 的三个阶段闸门（goal_clarify/goal_plan/goal_verify）仅
          goal 模式可见——别的模式下它们没有可推进的状态机；
        - manual/auto：其余工具全部可见（manual 只改变弹窗行为）。
        """
        return [
            t.to_openai_schema() for t in self.tools.values()
            if not (
                (
                    self._mode == "plan"
                    and t.permission.level
                    in (PermissionLevel.ASK, PermissionLevel.DENY)
                )
                or (t.name == "choose_mode" and self._mode != "manual")
                or (
                    t.name == "enter_plan_mode"
                    and (
                        self._mode not in ("manual", "auto")
                        or not self.plan_entry_enabled
                    )
                )
                or (t.name in GOAL_TOOL_NAMES and self._mode != "goal")
            )
        ]

    def _web_extract_settings(self) -> dict | None:
        """web_fetch 小模型蒸馏的设置快照（opt-in）：未开启 / 解析失败 → None。

        只在工具实例化期解析一次（ToolHost 是构造期快照）：mini 角色缺席时
        resolve_role_settings 已回落 main 绑定，模型组未配置（无凭据）则
        宁可关掉也不让每次 web_fetch 撞墙。
        """
        if not self.config.web_fetch_extract:
            return None
        try:
            _, settings = self.config.role_settings("mini")
        except Exception:
            return None
        return settings if settings.get("model") else None

    def _rebuild_tools(self) -> None:
        """重建工具注册表与 schema（load/unload 插件后调用；/workspace 同款）。

        P-A 模型驱动装配：元工具 load/unload 成功后触发，让新装配的工具
        下一轮进入模型视野。重建后 meta-tools 自身仍是结构占位，恒在。
        P-D：context/v1 插件的片段挂在系统提示上，故系统提示一并重建--
        装配/卸载上下文类插件后，片段下一轮即生效/消失。
        """
        self.tools = self._build_tools()
        self.tool_schemas = self._compute_tool_schemas()
        self._system_prompt = self._build_system_prompt()

    # ── 权限模式（manual/auto/plan/goal）─────────────────────────

    _VALID_MODES = ("manual", "auto", "plan", "goal")

    @property
    def mode(self) -> str:
        """当前权限模式（唯一状态源）：manual / auto / plan / goal。"""
        return self._mode

    @property
    def plan_mode(self) -> bool:
        """兼容属性：True 当且仅当 mode == "plan"（只读）。"""
        return self._mode == "plan"

    def set_mode(self, mode: str) -> None:
        """切换权限模式；统一同步 executor/console/schemas/系统提示。

        manual: ASK 工具永远逐项弹窗（规则/白名单/auto_approve 被绕过）。
        auto:   常规权限流 + 危险 shell 命令永远弹窗。
        plan:   ASK/DENY 工具 schema 隐藏 + executor 硬拦截；经
                exit_plan_mode 审批退出。
        goal:   与 auto 同一套闸门语义（常规权限流 + 危险命令恒弹窗），
                区别在**流程**：三段式收敛由 goal.py 的状态机推进，三道阶段
                闸门工具在此模式下才可见。进入前必须已有 goal session
                （``/goal <objective>``），否则无从推进。

        auto_approve 的保存/还原**严格限定在 plan 进出**：进入 plan 时
        保存一次并强制关闭（审批必须走 exit_plan_mode），离开 plan 时
        原样还原。manual / goal 不动 auto_approve——闸门层按各自语义处理
        （goal 想要无人值守请显式 ``/auto-approve``）。

        Enter/exit plan mode semantics are preserved from the old
        set_plan_mode; manual leaves auto_approve untouched (the gate
        ignores it instead).
        """
        if mode not in self._VALID_MODES:
            raise ValueError(
                f"Unknown mode {mode!r}; choose from {self._VALID_MODES}"
            )
        if mode == "goal" and self._goal is None:
            raise ValueError(
                "goal mode needs an objective — start it with /goal <objective>"
            )
        # 进入 plan：保存 auto_approve（只在尚无保存值时记录——重复进入
        # 绝不覆盖最初的保存值）与来源模式，并强制关闭 auto_approve
        if mode == "plan" and self._mode != "plan":
            if self._pre_plan_auto_approve is None:
                self._pre_plan_auto_approve = self.tool_executor.auto_approve
                self._pre_plan_mode = self._mode
        if mode == "plan":
            self.tool_executor.auto_approve = False
        elif self._mode == "plan" and self._pre_plan_auto_approve is not None:
            # 离开 plan：原样还原
            self.tool_executor.auto_approve = self._pre_plan_auto_approve
            self._pre_plan_auto_approve = None
            self._pre_plan_mode = None
        # 进入 goal：记住来源模式（退出时原样还原）
        if mode == "goal" and self._mode != "goal" and self._pre_goal_mode is None:
            self._pre_goal_mode = self._mode
        # 离开 goal：目标不再有模式推进它 → 收口为 aborted（不变量见
        # __init__ 注释），合成回合槽一并清掉——否则下一轮会凭空冒出一段
        # 属于已死目标的指令。
        if mode != "goal" and self._mode == "goal":
            self._pre_goal_mode = None
            self.pending_turn = None
            if self._goal is not None and self._goal.is_open:
                self._goal.finish(GOAL_ABORTED, "goal mode exited")
        # 主动回切 manual（/mode manual）：复位 choose_mode 防重复闩，
        # 允许下一个变更任务再次询问 plan/auto
        if mode == "manual" and self._mode != "manual":
            self.mode_choice_offered = False
        self._mode = mode
        self.tool_executor.mode = mode
        self.console.mode = mode
        self.tool_schemas = self._compute_tool_schemas()
        self._system_prompt = self._build_system_prompt()

    def set_plan_mode(self, on: bool) -> None:
        """兼容包装：进入 plan，或退出 plan 还原进入前的模式。

        ``on=False`` 且当前并非 plan 时为空操作（绝不意外切换 manual→auto）。
        """
        if on:
            self.set_mode("plan")
        elif self._mode == "plan":
            self.set_mode(self._pre_plan_mode or "auto")

    # ── Goal 模式（三段式收敛，状态机见 goal.py）──────────────────
    #
    # agent 这一侧只做三件事：持有 session、在模式进出时保持不变量
    # （mode == "goal" ⇔ session 还开着）、以及在**回合边界**推一拍。
    # 阶段的推进本身住在三个闸门工具里——这里刻意不碰回合循环的内部
    # （checkpoint / 取消 / 历史并入的语义一概不动）。

    @property
    def goal(self) -> GoalSession | None:
        """当前 goal session（没有则 None；收口后仍保留供 /goal 回看）。"""
        return self._goal

    @property
    def goal_active(self) -> bool:
        """goal 是否正在推进（``/goal`` 状态面板与展示层用）。"""
        return self._goal is not None and self._goal.is_open

    def start_goal(self, objective: str) -> GoalSession:
        """``/goal <objective>``：开一条新目标，从 ①目标澄清 起跑。

        ``pending_turn`` 立刻装上澄清指令——入口（REPL / serve）在下一拍取走
        它并直接开跑，用户不必再打一遍"开始吧"。
        """
        text = " ".join(str(objective or "").split())
        if not text:
            raise ValueError("goal objective is empty")
        if self._parent is not None:
            raise ValueError("sub-agents cannot run goal mode")
        if self._goal is not None and self._goal.is_open:
            # 已有目标：旧目标先收口（"被新目标替代"也是中止的一种）
            self._goal.finish(GOAL_ABORTED, "replaced by a new goal")
        self._goal = GoalSession(objective=text)
        if self._mode != "goal":
            self.set_mode("goal")
        self.pending_turn = self._goal.clarify_prompt()
        return self._goal

    def end_goal(self, state: str = GOAL_ABORTED, summary: str = "") -> None:
        """收口目标并退出 goal 模式（模式回到进入前的那个）。

        幂等：已收口的 session 不会被二次改写；不在 goal 模式时只收口不改模式
        ——``/clear``、``/goal off`` 与三个闸门工具都走这一个出口。
        """
        goal = self._goal
        if goal is not None and goal.is_open:
            goal.finish(state, summary)
        if self._mode == "goal":
            self.set_mode(self._pre_goal_mode or "auto")

    def refresh_goal_prompt(self) -> None:
        """阶段变了 → 重建系统提示（下一轮请求即生效，见 _sync_system_message）。"""
        self._system_prompt = self._build_system_prompt()

    def take_pending_turn(self) -> str | None:
        """取走一次性合成回合（取用即清空，同 ``_consume_resume`` 纪律）。"""
        pending = self.pending_turn
        self.pending_turn = None
        return pending

    def goal_after_turn(self) -> None:
        """一个回合**正常完成**后的那一拍（唯一的驱动器）。

        判据只用 ``gates``：闸门工具成功一次就 +1。于是"这个回合推进了没有"
        是个可观测的事实，而不是靠模型自述：

        - 推进过 → 下一拍给出**当前阶段**的指令（如比对失败后回到计划）；
        - 没推进 → 提醒一次（``NUDGE_LIMIT`` 次封顶，超了判失败）；
        - 目标已收口（达成/失败/中止）→ 什么都不做。

        只从 ``run()`` / ``stream_run()`` 的正常收尾调用——取消与中断路径
        不经过这里，checkpoint 语义因此完全不受影响。
        """
        goal = self._goal
        if goal is None or not goal.is_open or self._mode != "goal":
            return
        goal.turns += 1
        # loop 次数：本回合实际跑过的工具往返（``last_tool_rounds`` 是服务端
        # 实测值，回合收口处才有）。账户口径是"已结束回合的累计"，当前回合的
        # 实时轮次由展示层补——两段相加才是面板上那个数，绝不在这里预支。
        goal.loop_rounds += int(getattr(self, "last_tool_rounds", 0) or 0)
        if goal.turns > GOAL_MAX_TURNS:
            self.end_goal(GOAL_FAILED, f"exceeded {GOAL_MAX_TURNS} goal turns")
            return
        advanced = goal.gates > goal.gates_checked
        goal.gates_checked = goal.gates
        if advanced:
            self.pending_turn = goal.prompt_for_current_phase()
            return
        if goal.nudge():
            self.pending_turn = goal.nudge_prompt()
            return
        self.end_goal(
            GOAL_FAILED,
            f"phase {goal.label} made no progress in {GOAL_NUDGE_LIMIT} turns",
        )

    # ── 生命周期（MCP，Phase 9）─────────────────────────────────

    async def startup(self) -> None:
        """连接配置的 MCP servers 并登记其远程工具。

        幂等：``_started`` 守卫防止重连。connect_all 内部逐 server 吞
        异常（警告后继续），MCP 故障绝不阻塞 agent 启动。登记完成后
        重算 tool_schemas，让模型立即可见新工具。

        仅顶层 agent 调用（CLI 入口负责）；子代理从不调用 startup()。
        """
        if self._started:
            return
        self._started = True
        # S5b MCP bundle：目录插件可捆绑 mcp.json。先保证插件集装载
        # （ACTIVE 是捆绑的准入面——信任门/沙箱语义由装载层把关），再把
        # 捆绑的 server 并入配置，connect_all 一并连接（失败降级警告）。
        try:
            from .kernel import get_kernel
            from .mcp.manager import load_plugin_bundles

            kernel = get_kernel()
            kernel.ensure_loaded(str(self.workspace))
            active = {i.id for i in kernel.inventory() if i.phase == "active"}
            bundles = load_plugin_bundles(str(self.workspace), active)
            if bundles and self.mcp.merge_servers(bundles):
                self.console.print_info(
                    f"MCP bundle: merged {len(bundles)} server(s) from plugins"
                )
        except Exception:
            _log.warning("plugin mcp bundle merge failed", exc_info=True)
        await self.mcp.connect_all(self.console)
        # K6 pilot：已连接的 MCP 工具经晋升门注册进内核（session 作用域），
        # 再由注册表统一实例化——不再直并 self.tools。
        await self._register_mcp_contributions()
        self._rebuild_tools()
        # 用户阶段钩子（SessionStart / source=startup）：CLI 与 serve 都经
        # 此入口，一次接线两端生效。通知型——失败/阻断绝不炸启动。
        await self._fire_hook("SessionStart", build_sessionstart_payload(
            "startup",
            workspace=self.hooks.workspace,
            session_id=self.hooks.session_id,
        ))
        # P-D 生命周期协议（lifecycle/v1）：会话启动钩子按注册序回调。
        # 钩子异常由内核捕获记账（插件异常 = observation），不炸启动。
        try:
            from .kernel import get_kernel

            get_kernel().trigger_lifecycle("session_start")
        except Exception:
            pass

    async def _register_mcp_contributions(self) -> None:
        """把已连接的 MCP 工具经晋升门作为**会话内贡献**插入内核（K6 pilot）。

        设计要点：

        - **一 server 一条贡献**：``insert_contribution`` 按 ``plugin_id`` 幂等
          重插（清旧注册），故每条贡献必须独占一个 id。一个 server 注册**一个
          工厂**（``factory(host) -> list[Tool]`` 本就返回列表）产出它的全部
          工具——同 server 的工具才不会互相清掉，重连时净替换；
        - **``observe=True``（只读档）**：MCP server 由用户写在 ``settings.json``
          （安装即授权，非模型自产），注册是纯加法（回滚 = 移除），且每次远程
          调用仍由 ``Guard`` 的 ASK 独立把守——故无需审批弹窗；
        - **provenance = ``mcp:<server>``**：inventory / ``/plugins`` 一眼可辨来源。
        """
        from .kernel import get_kernel

        kernel = get_kernel()
        by_server: dict[str, list] = {}
        for tool in self.mcp.tools.values():
            by_server.setdefault(tool.server_name, []).append(tool)
        for server, tools in by_server.items():
            pid = f"mcp:{server}"
            summary = f"MCP server '{server}' ({len(tools)} tool{'' if len(tools) == 1 else 's'})"
            verdict = await kernel.admit(
                Contribution(
                    kind="tools", name=pid, plugin=pid,
                    summary=summary, observe=True,
                )
            )
            if verdict is not Verdict.ALLOW:
                continue
            bound = tuple(tools)
            # value 是工厂：每次实例化返回同一批 MCPTool 实例（父子共享同一
            # 对象，子代理继承的同一性由此成立）。
            kernel.insert_contribution(
                plugin_id=pid,
                registry_kind="tools",
                name=pid,
                value=lambda host, _ts=bound: list(_ts),
                source="mcp",
                scope="session",
                summary=summary,
            )

    def _unregister_mcp_contributions(self) -> None:
        """撤销已注册的 MCP 会话贡献（回滚 = 卸载；K6）。卸载即从内核摘净。"""
        from .kernel import get_kernel

        kernel = get_kernel()
        for server in self.mcp.connected_servers():
            kernel.remove_contribution(f"mcp:{server}")

    async def shutdown(self) -> None:
        """关闭所有 MCP 连接。幂等、绝不抛出。

        收尾先触发 SessionEnd 用户钩子（通知型），再关 MCP——钩子拿到的
        会话事实（session_id / workspace）在关停前后一致。未 startup 过
        （测试/嵌入式）不触发：没有会话开始就无所谓结束。
        """
        if not self._started:
            return
        self._started = False
        await self._fire_hook("SessionEnd", build_sessionend_payload(
            "shutdown",
            workspace=self.hooks.workspace,
            session_id=self.hooks.session_id,
        ))
        # K6：先撤销会话内 MCP 贡献（回滚 = 卸载），再关连接——卸载契约先于
        # 进程回收，内核注册表不残留指向已关客户端的条目。
        try:
            self._unregister_mcp_contributions()
        except Exception:
            pass
        try:
            await self.mcp.shutdown()
        except Exception:
            pass

    # ── 阶段钩子（Stop / SessionStart / SessionEnd / PreCompact）───

    async def _fire_hook(self, event: str, payload: dict) -> None:
        """触发一个**通知型**阶段钩子：仅打印警告（blocked 标志忽略）。

        会话不能被自己的审计脚本锁死：生命周期阶段（回合收尾 / 会话启停 /
        压缩前夜）没有"拦截"语义，exit 2 的 reason 也只降级为警告。真阻断
        只属于 UserPromptSubmit（拦提问，REPL/serve 侧）与 PreToolUse
        （拦工具，guard 管线）。

        任何异常全部吞掉——钩子系统绝不能打断生命周期本身。
        """
        try:
            if not self.hooks.has_hooks(event):
                return
            outcome = await self.hooks.run(event, payload)
            warn = getattr(self.console, "print_warning", None)
            if callable(warn):
                messages = list(outcome.warnings)
                if outcome.blocked and outcome.reason:
                    messages.append(f"{event} hook blocked (ignored): {outcome.reason}")
                for w in messages:
                    try:
                        warn(w)
                    except Exception:
                        pass
        except Exception:
            pass

    async def _fire_stop_hook(self, stop_reason: str) -> None:
        """触发 Stop 钩子（通知型）：在 ``run()`` / ``stream_run()`` 的最终
        回复点与达到最大轮次点调用。"""
        await self._fire_hook("Stop", build_stop_payload(
            stop_reason,
            workspace=self.hooks.workspace,
            session_id=self.hooks.session_id,
        ))

    # ── 历史管理（委托给 ConversationHistory）───────────────────

    def clear_history(self) -> None:
        """清空对话历史（``/clear`` / serve 新建会话 / 切工作区调用）。

        历史之外，会话级派生状态一并重置：

        - ``todos`` **原地清空**（``self.todos.clear()``，绝不重绑定）——
          ``TodoWriteTool`` / ``ToolHost`` 以引用共享同一 list 对象，重绑定
          会让工具写入的新清单对 agent 不可见；deck 计划面板与 ``/todos``
          读的也是这个列表。
        - 重建缓存系统提示——否则 ``## Current Task List`` 注入块残留，
          ``/clear`` 后模型仍看得到已清空的旧计划。
        - 计划新鲜度计数归零——新会话的第一轮不该带着上一份清单的"过期"
          印记（``todos`` 已空，``todos_stale`` 本就是假，这里只是别留脏值
          给下一次计划造成假过期）。
        - **goal 目标收口**：目标属于这个会话，历史清了就没有"用户确认过的
          契约"可依，留着它只会让下一轮在无契约的状态下比对。``/clear`` 因此
          等价于一次 ``/goal off``（模式还原 + 目标标为 aborted）。
        """
        if self._goal is not None and self._goal.is_open:
            self.end_goal(GOAL_ABORTED, "conversation cleared")
        self.history.clear()
        self.todos.clear()
        self._todo_rounds_since_write = 0
        self._system_prompt = self._build_system_prompt()

    def history_token_estimate(self) -> int:
        """当前历史的近似 token 数。"""
        return self.history.estimate_tokens()

    async def compact_history(self, keep_last: int = 4) -> str:
        """压缩历史：把旧历史摘要成一条 user 消息，保留最近若干轮原文。

        压缩前触发 PreCompact 钩子（trigger=manual，通知型）。走 mini 角色
        （最简模型做廉价摘要）；mini 未配置回落 main。
        """
        await self._fire_hook("PreCompact", build_precompact_payload(
            "manual",
            workspace=self.hooks.workspace,
            session_id=self.hooks.session_id,
        ))
        return await self.history.compact(
            self.client_for("mini"), keep_last=keep_last
        )

    async def _maybe_auto_compact(self) -> bool:
        """历史逼近上限时自动压缩；失败绝不打断本轮对话。

        触发条件：估算 token 数超过 ``max_history_tokens`` 的 80%。
        动作：``compact(keep_last=4)``（Phase 1 语义——保留最近 4 轮原文，
        轮以 user 消息为界，tool_call/tool_result 对永不被拆散）。

        压缩只是优化、不在回合关键路径上：任何异常都被吞掉、历史保持
        原样（``compact`` 自身亦在失败时不改动缓冲）。

        Returns:
            是否真的完成了压缩（摘要哨兵已落库），供调用方决定是否发 UI 提示。
        """
        threshold = int(self.config.max_history_tokens * 0.8)
        if self.history.estimate_tokens() <= threshold:
            return False
        # 压缩前夜（PreCompact / trigger=auto，通知型）——审计脚本可在
        # 此快照上下文。触发本身不参与 go/no-go（阻断也不阻止压缩）。
        await self._fire_hook("PreCompact", build_precompact_payload(
            "auto",
            workspace=self.hooks.workspace,
            session_id=self.hooks.session_id,
        ))
        try:
            await self.history.compact(self.client_for("mini"), keep_last=4)
        except Exception:
            # 压缩失败必须留给下一轮重试，而不是毁掉当前回合
            return False
        # 区分"真的压缩了"与"历史太短的 no-op"：只有摘要哨兵落库才通知 UI
        return bool(self.history.messages) and str(
            self.history.messages[0].get("content") or ""
        ).startswith(SUMMARY_MARKER)

    def _notify_retry(
        self, attempt: int, max_retries: int, error: BaseException, delay: float
    ) -> None:
        """LLM 重试一行通知（``LLMClient.on_retry`` 回调）。

        流式 Live 活动期间经控制台弹窗钩子暂停重绘再打印（与权限弹窗同
        一路径，避免输出落进重绘区被擦掉）；钩子缺省（非流式/单次模式）
        时直接打印。所有异常一律吞掉——通知失败绝不能影响重试本身。
        """
        status = getattr(error, "status_code", None)
        label = f"HTTP {status}" if status else type(error).__name__
        wait = f" in {delay:.0f}s" if delay >= 0.5 else ""
        try:
            start = getattr(self.console, "on_dialog_start", None)
            end = getattr(self.console, "on_dialog_end", None)
            if start is not None:
                start()
            try:
                self.console.print_warning(
                    f"LLM API error ({label}); retry {attempt}/{max_retries}{wait}"
                )
            finally:
                if end is not None:
                    end()
        except Exception:
            pass

    # ── 模型组绑定与切换（modelGroups 角色路由）──────────────────

    def _emit_provider_selected(self, origin: str) -> None:
        """记账：provider_selected 事件（agent 绑定 / /model 切换）。

        payload：组名、kind、model、role、origin（kernel=绑定 / user=切换）。
        切换留痕是将来"为什么这次回答换了模型"的答案来源；emit 只依赖
        内核出口，任何异常绝不影响绑定/切换本身。
        """
        try:
            from .kernel import get_kernel

            get_kernel().emit(
                "provider_selected",
                {
                    "type": "provider_selected",
                    "provider": self._provider_name,
                    "group": self._group_name,
                    "role": self._bind_role,
                    "kind": self._provider_settings.get("kind", "openai-compat"),
                    "model": self._provider_settings.get("model", ""),
                    "origin": origin,
                },
                origin=origin,
            )
        except Exception:
            pass

    def _emit_turn_usage(self, usage_start: dict[str, int], t_start: float) -> None:
        """记账：**turn_usage** 事件（P-E 轨迹升级）——本回合的成本字段。

        取 ``session_token_usage()`` 相对 ``usage_start`` 的**增量**（回合内
        实际消耗），配整轮墙钟时长。两条硬纪律：

        - **仅持有 ``session_store`` 的顶层 agent 落账**：``get_kernel()`` 是
          进程级单例，子代理共享它、却不落盘；若不过这道闸，子代理的 emit
          会串写进**父会话**账本（与 ``attach_ledger`` / ``CheckpointManager``
          同一条守卫）。
        - **全零增量不记**：空回合（无 token 流动）不产生账本噪音。

        emit 只依赖内核出口，任何异常绝不影响回合收尾——记账不是主流程的单点。
        """
        if self.session_store is None:
            return
        try:
            from .kernel import get_kernel
            from .kernel.protocol import turn_usage

            now = self.session_token_usage()
            delta = {k: int(now.get(k, 0)) - int(usage_start.get(k, 0)) for k in now}
            if not any(delta.values()):
                return
            self._usage_turns += 1
            get_kernel().emit(
                "turn_usage",
                turn_usage(
                    self.session_id,
                    input_tokens=delta.get("input", 0),
                    output_tokens=delta.get("output", 0),
                    cached_tokens=delta.get("cached", 0),
                    plugin_tokens=delta.get("plugin", 0),
                    duration_ms=int((time.time() - t_start) * 1000),
                    turn_index=self._usage_turns,
                ),
                origin="kernel",
            )
        except Exception:
            pass

    def _emit_memory_recall(self, recalled: list) -> None:
        """记账：**memory_recall** 事件（E6 召回回账）——本次组提示并入了哪些记忆。

        与 ``_emit_turn_usage`` 同一条纪律：**仅持有 ``session_store`` 的顶层
        agent 落账**（子代理共享内核但不落盘，若不过这道闸会串写父会话账本）；
        **同一提示版本不重复记**（召回 id 序列与上次相同则跳过，避免每次重建
        系统提示都刷一条）。emit 只依赖内核出口，任何异常绝不影响提示构建。
        """
        if self.session_store is None or not recalled:
            return
        ids = [m.id for m in recalled]
        if ids == self._last_recall_ids:
            return
        try:
            from .kernel import get_kernel
            from .kernel.protocol import memory_recall

            self._last_recall_ids = list(ids)
            get_kernel().emit(
                "memory_recall",
                memory_recall(
                    ids,
                    [m.category for m in recalled],
                    chars=sum(len(m.content) for m in recalled),
                ),
                origin="kernel",
            )
        except Exception:
            pass

    def role_settings(self, role: str) -> dict:
        """取某角色在**当前组**下的设置 dict（缓存在内存）。

        ``role`` 为绑定角色（"main"/"exec"…）时直接返回当前绑定设置；其余
        角色经 config 重解析（读到的是当前组的文件状态）。内部一律用长键。
        """
        role_key = _model_groups.canonical_role(role) or role
        if role_key == self._bind_role:
            return self._provider_settings
        cached = self._role_settings_cache.get(role_key)
        if cached is None:
            cached = self.config.role_settings(role_key)[1]
            self._role_settings_cache[role_key] = cached
        return cached

    def client_for(self, role: str) -> Any:
        """取某角色的 LLMClient（惰性建；缺席/与 main 绑定全等 → self.llm）。

        mini/exec/modal 未配置或与 main 绑定完全相同（kind/key/base/model）
        时复用主客户端——组里只有 main 就绝不额外建对象。角色 kind 未注册
        （如 anthropic SDK 缺失）按现有语义告警并回落主客户端。
        """
        role_key = _model_groups.canonical_role(role) or role
        if role_key == _model_groups.MAIN_ROLE or role_key == self._bind_role:
            return self.llm
        cached = self._role_clients.get(role_key)
        if cached is not None:
            return cached
        settings = self.role_settings(role_key)
        if self._same_binding(settings):
            return self.llm
        from .kernel import get_kernel

        kernel = get_kernel()
        kernel.ensure_loaded(str(self.workspace))
        impl = assembly.resolve_provider_impl(kernel, settings)
        if impl is None:
            try:
                warn = getattr(self.console, "print_warning", None)
                if callable(warn):
                    warn(
                        f"Role '{role_key}' implementation "
                        f"'{settings.get('kind')}' unavailable; using main model."
                    )
            except Exception:
                pass
            return self.llm
        client = LLMClient(self.config, impl=impl, policy_overrides=settings)
        client.on_retry = self._notify_retry
        self._role_clients[role_key] = client
        return client

    def _same_binding(self, settings: dict) -> bool:
        """settings 是否与当前绑定等价（kind/key/base/model 全同）。"""
        cur = self._provider_settings
        return (
            settings.get("kind") == cur.get("kind")
            and (settings.get("api_key") or "") == (cur.get("api_key") or "")
            and (settings.get("api_base") or "") == (cur.get("api_base") or "")
            and settings.get("model") == cur.get("model")
        )

    def _drop_role_clients(self) -> None:
        """清空惰性角色客户端与缓存（组/角色切换后调用）。"""
        self._role_clients.clear()
        self._role_settings_cache.clear()

    def _rebuild_llm(self) -> bool:
        """按当前组 + 绑定角色重建 self.llm（主/子代理自身的客户端）。

        同步 config 投影并 drop 角色缓存。kind 解析失败返回 False。
        """
        from .kernel import get_kernel

        settings = dict(
            self.config.role_settings(self._bind_role, group_name=self._group_name)[1]
        )
        if self._binding_model_override:
            settings["model"] = self._binding_model_override
        kernel = get_kernel()
        kernel.ensure_loaded(str(self.workspace))
        impl = assembly.resolve_provider_impl(kernel, settings)
        if impl is None:
            return False
        self._provider_name = self._group_name
        self._provider_settings = settings
        self.llm = LLMClient(self.config, impl=impl, policy_overrides=settings)
        self.llm.on_retry = self._notify_retry
        # 仅 echo：回写 main 模型与组名（凭据不投影，见 __init__ 注）
        self.config.active_group = self._group_name
        self.config.model = settings.get("model") or self.config.model
        self._drop_role_clients()
        return True

    def switch_group(self, name: str) -> bool:
        """把本 agent 绑定切到模型组 ``name``（/model <组>）。

        校验组存在 + main 的 kind 可解析；重建 self.llm、投影 config、清空
        角色缓存并记 ``provider_selected``（origin=user）。持久化
        ``activeGroup`` 由命令层负责（set_active_group），切组即换掉整个
        组的角色绑定（main/exec/mini/modal 下一轮都读新组）。
        """
        from .config import OpenXConfig

        groups, active, _ = OpenXConfig.load_model_groups()
        if name not in groups:
            return False
        self._group_name = name
        if not self._rebuild_llm():
            return False
        self.config.active_group = name
        self._emit_provider_selected(origin="user")
        return True

    def set_role_model(self, role: str, model: str) -> bool:
        """持久化 (当前组, 角色) 的模型为 ``model``；影响当前绑定时重建客户端。

        角色可为别名或长键。写入 settings.json 的 modelGroups（该角色若有
        旧值转成对象覆盖 model）；然后若改的是本 agent 绑定角色则重建
        self.llm，否则仅清掉该角色的惰性缓存。
        """
        from .config import OpenXConfig

        role_key = _model_groups.canonical_role(role)
        if role_key is None:
            return False
        raw = OpenXConfig.load_model_groups_raw()
        group_name = self._group_name or self.config.active_group_name()
        if group_name not in raw:
            return False  # 内存合成组（无 settings 组）不可持久化
        group_raw = dict(raw.get(group_name) or {})
        # 保留既有简写/对象形态：原字符串简写仍写字符串，原对象/缺席写对象
        if isinstance(group_raw.get(role_key), str):
            group_raw[role_key] = model
        else:
            group_raw[role_key] = {"model": model}
        raw[group_name] = group_raw
        OpenXConfig.save_model_groups(raw)
        # 更新内存投影（main 角色的 config.model）
        if role_key == _model_groups.MAIN_ROLE:
            self.config.model = model
        self._drop_role_clients()
        if role_key == _model_groups.MAIN_ROLE or role_key == self._bind_role:
            return self._rebuild_llm()
        return True

    def set_role_cred(self, role: str, field: str, value: str) -> bool:
        """持久化 (当前组, 角色) 的连接覆盖（apiKey/apiBase）；空值=清除覆盖。

        ``field`` ∈ {"api_key","api_base"} → 落盘键 "apiKey"/"apiBase"。角色
        尚无显式对象（走 main 回落）时，先落一条带 main 当前 model 的对象，
        再挂覆盖——覆盖值以解析层 role > group 优先级生效。改 main/绑定角色
        会重建客户端；非绑定角色只清该角色缓存，下次 client_for 按新覆盖重建。
        """
        from .config import OpenXConfig

        if field not in ("api_key", "api_base"):
            return False
        role_key = _model_groups.canonical_role(role)
        if role_key is None:
            return False
        raw = OpenXConfig.load_model_groups_raw()
        group_name = self._group_name or self.config.active_group_name()
        if group_name not in raw:
            return False
        group_raw = dict(raw.get(group_name) or {})
        existing = group_raw.get(role_key)
        if isinstance(existing, dict):
            entry = dict(existing)
        elif isinstance(existing, str):
            entry = {"model": existing}
        else:
            entry = {}
        if "model" not in entry:
            main_raw = group_raw.get(_model_groups.MAIN_ROLE)
            if isinstance(main_raw, dict):
                entry["model"] = str(main_raw.get("model") or "")
            elif isinstance(main_raw, str):
                entry["model"] = main_raw
        disk_key = "apiKey" if field == "api_key" else "apiBase"
        if value:
            entry[disk_key] = value
        else:
            entry.pop(disk_key, None)
        group_raw[role_key] = entry
        raw[group_name] = group_raw
        OpenXConfig.save_model_groups(raw)
        self._drop_role_clients()
        if role_key == _model_groups.MAIN_ROLE or role_key == self._bind_role:
            return self._rebuild_llm()
        return True

    def sync_provider_config(self) -> None:
        """把 agent.config 的连接字段同步进已建实现（/model、/config 后调用）。

        内核 providers 工厂构造实现时**复制**了 settings（builtin/providers.py
        的 ``_create_*``），实现与 agent.config 解耦；运行期改配置后必须
        回写实现侧，否则下次请求仍用旧值。缺实现/异常一律静默。
        """
        impl = getattr(self, "llm", None)
        provider = getattr(impl, "_impl", None)
        icfg = getattr(provider, "config", None)
        if icfg is None:
            return
        for key in ("api_key", "api_base", "model", "temperature", "max_tokens"):
            try:
                setattr(icfg, key, getattr(self.config, key))
            except Exception:
                pass

    def _accumulate_tokens(self, response: dict[str, Any]) -> None:
        """累计本轮 token 用量（镜像 stream_run 从 StreamDone 取的统计）。

        优先采用服务端 ``usage``（prompt_tokens / completion_tokens，由
        ``LLMClient._parse_response`` / ``_stream_response`` 透出）；缺失时
        退回字符估算，保证 ``--no-stream`` 路径的 /cost 不再恒为 0。

        注意：本方法会**就地 pop 掉** ``usage`` 字段——它绝不能随 assistant
        消息进入历史，否则下一次请求会被 API 以非法字段拒绝。
        """
        usage = response.pop("usage", None) or {}
        self.total_input_tokens += usage.get("prompt_tokens") or 0
        self.total_cached_tokens += usage.get("cached_tokens") or 0
        # 插件 schema 随本次请求重发（工具 schema 就在 prompt 里）：把当时
        # ACTIVE 插件的 schemaTokens 之和记入插件累计——装配预算口径
        self.total_plugin_tokens += _active_plugin_schema_tokens()
        output = usage.get("completion_tokens") or 0
        if not output:
            # 无 usage（后端未返回或测试假 LLM）——按字符估算，镜像流式路径的近似计数
            content = response.get("content")
            text = content if isinstance(content, str) else ""
            args_len = sum(
                len(json.dumps(tc.get("function", {}).get("arguments", "")))
                for tc in response.get("tool_calls") or []
            )
            output = max(1, (len(text) + args_len) // 4)
        self.total_output_tokens += output

    def session_token_usage(self) -> dict[str, int]:
        """本次会话 token 用量四项汇总（/cost 与退出用量面板共用）。

        - input / output：服务端 usage 累计（缺失时输出按字符估算）；
        - cached：provider 报告的缓存命中累计（未报告恒 0）；
        - plugin：装配预算口径的插件 schema 累计——每轮 LLM 调用把当时
          ACTIVE 插件的 ``cost.schemaTokens`` 之和记一笔（内置恒 0 =
          基线不归插件），即"本次对话因插件而额外占用的上下文 token"
          估算。四项皆为累计值，随会话持久化。
        """
        return {
            "input": self.total_input_tokens,
            "output": self.total_output_tokens,
            "cached": self.total_cached_tokens,
            "plugin": self.total_plugin_tokens,
        }

    # ── 会话恢复（Phase 6）───────────────────────────────────────

    def load_session(self, meta: SessionMeta, messages: list[dict[str, Any]]) -> None:
        """从会话文件恢复上下文：历史消息 + token 用量 + todos + session_id。

        由 CLI 在 ``--continue`` / ``--resume`` 路径上、构造 agent 之后调用。
        ``todos`` 原地替换（TodoWriteTool 共享同一 list 对象）；hooks 的
        session_id 一并同步，保证钩子 payload 与恢复的会话一致。

        计划新鲜度计数归零：恢复出来的清单是"这个会话上次留下的状态"，还没
        在本进程里跑过任何一轮工具——拿旧计数去标它过期是凭空的指控。
        """
        self.history.clear()
        self.history.messages.extend(messages)
        self.total_input_tokens = meta.total_input_tokens
        self.total_output_tokens = meta.total_output_tokens
        self.total_cached_tokens = meta.total_cached_tokens
        self.total_plugin_tokens = meta.total_plugin_tokens
        self.todos[:] = meta.todos
        self._todo_rounds_since_write = 0
        self.session_id = meta.session_id
        self.hooks.session_id = meta.session_id
        # 低提示行（Rich [dim]）；console 异常绝不影响恢复本身
        try:
            self.console._console.print(
                f"[dim]Resumed session {meta.session_id} — "
                f"{len(messages)} messages[/dim]"
            )
        except Exception:
            pass

    def _persist_turn(self, new_turn: list[dict[str, Any]]) -> None:
        """把本轮新消息与元数据增量写入会话文件（Phase 6）。

        只写**本轮新增**消息（压缩产生的摘要不重复落盘——恢复后历史若
        超限，下一轮的自动压缩会自然触发）。持久化是优化、不在回合
        关键路径上：任何异常全部吞掉，绝不打断对话。
        """
        store = self.session_store
        if store is None:
            return
        try:
            store.append_messages(new_turn)
            fields: dict[str, Any] = {
                "total_input_tokens": self.total_input_tokens,
                "total_output_tokens": self.total_output_tokens,
                "total_cached_tokens": self.total_cached_tokens,
                "total_plugin_tokens": self.total_plugin_tokens,
                "todos": self.todos,
            }
            # 首条用户消息回填（meta 里尚为空时），取纯文本前 80 字符
            if (
                not store.meta.first_user_message
                and new_turn
                and new_turn[0].get("role") == "user"
            ):
                fields["first_user_message"] = _plain_text_preview(
                    new_turn[0].get("content")
                )
            store.update_meta(**fields)
        except Exception:
            pass

    # ── 容灾：回合级 checkpoint 与中断恢复 ───────────────────────
    #
    # 机制在 ``kernel/recovery/``（快照形状/原子落盘/恢复裁决），提交策略在
    # ``services/checkpoint.py``；这里只是"什么时候调"的三个接线点。全部包
    # try/except：持久化是优化，坏了只是少一次恢复机会，绝不能打断对话
    # （与 ``_persist_turn`` 同一条纪律）。

    def _begin_checkpoint(
        self,
        state: AgentState,
        new_turn: list[dict[str, Any]],
        *,
        engine: str,
        modal: bool,
        resumed: bool = False,
    ) -> None:
        """回合开始：持有活引用 + 记起点 + 记一条 ``turn_started``。

        ``turn_started`` 是"某个回合曾经开着"的无状态证据：即使没有任何
        checkpoint 落盘（比如崩在第一个模型请求期间），账本尾部也能看出
        上一回合没跑完。
        """
        try:
            self._checkpoint.begin_turn(
                state, new_turn,
                history_len=len(self.history.messages),
                engine=engine, modal=modal, resumed=resumed,
            )
            from .kernel import get_kernel
            from .kernel.protocol import turn_started

            get_kernel().emit(
                "turn_started",
                turn_started(self.session_id, len(self.history.messages), resumed),
                origin="user",
            )
        except Exception:
            pass

    def _mark_inflight_checkpoint(self) -> None:
        """① 工具执行**之前**：标记"这些调用在跑、结果未知"。

        必须在 ``asyncio.gather`` 之前--续跑时据此给这些调用补合成结果
        而不是重跑它们（它们的副作用可能已经发生了一半）。
        """
        try:
            self._checkpoint.mark_inflight()
        except Exception:
            pass

    def _commit_checkpoint(
        self, *, reason: str = REASON_TOOL_ROUND, gate: str = ""
    ) -> None:
        """② 工具轮**收口之后**：提交一个已完成轮次。

        调用点必须在结果消息全部 append 完之后--那时 ``new_turn`` 里每个
        ``tool_call`` 才有配对结果，消息日志才构成幂等单元，续跑才不会重放。
        """
        try:
            self._checkpoint.commit(reason=reason, gate=gate)
        except Exception:
            pass

    def _finish_checkpoint(self) -> None:
        """回合收口：记一条终局事实 + 删旁挂文件，让"无陈旧 checkpoint"成为默认。"""
        try:
            self._checkpoint.finish_turn()
        except Exception:
            pass

    def _persist_interrupted_turn(
        self,
        new_turn: list[dict[str, Any]],
        partial_text: str,
        tool_rounds: int,
    ) -> None:
        """被打断的回合：截断到合法点后并入历史 + 会话文件（best-effort）。

        **为什么在 agent 层**：REPL 的 Esc、Ctrl-C、serve 的客户端打断取消的
        都是同一个回合任务，取消必然从 ``stream_run`` 的生成器帧里抛出来
        （见 ``_turn_stream``）；落在这里三条路径同时正确，不必各自实现一遍。

        **为什么不动 checkpoint**：端层的 ``flush_checkpoint`` 紧随其后调用，
        要照常写旁挂文件、记一条 ``interrupt`` 事件。那份快照在下次启动时会
        因"历史比快照更长"被判为 ``ALREADY_COMPLETE`` 而静默丢弃（见
        ``kernel/recovery/resume.py``）——正是"这轮已经落进历史"的准确表述。

        持久化是优化、不在关键路径上：任何异常一律吞掉（与 ``_persist_turn``
        同一条纪律），取消路径绝不能因为落盘失败而变味。
        """
        try:
            harvested = self._harvest_interrupted_turn(new_turn, partial_text)
            if not harvested:
                return
            self.history.add(harvested)
            self._persist_turn(harvested)
            # 供紧随其后的 interrupt 事件读（``_rounds()``）：报的是**本回合**
            # 已收口的工具轮，而不是上一回合的残留值。
            self.last_tool_rounds = int(tool_rounds or 0)
        except Exception:
            pass

    @staticmethod
    def _harvest_interrupted_turn(
        new_turn: list[dict[str, Any]], partial_text: str
    ) -> list[dict[str, Any]]:
        """把被打断的回合截断成**合法且可复用**的消息序列。

        保留顺序：本轮用户消息 → 已收口的工具轮（在途调用补合成结果）→
        一条标注了 interrupted 的 assistant 收尾。丢掉的是"没有内容的半截
        轮"，不是"这轮发生过"这件事——Esc 之后接着问"继续"，模型得有指代。

        两条硬约束（违背会被 provider 直接拒，比丢一轮更糟）：
        ``assistant.tool_calls`` 恒有配对结果；不落空 content 的 assistant。
        """
        if not new_turn:
            return []
        harvested: list[dict[str, Any]] = [dict(new_turn[0])]
        tail = [dict(m) for m in new_turn[1:]]
        # 在途调用补合成结果：与 ``--recover`` 同一套语义（结果未知、绝不重跑），
        # 复用同一个常量--两条路径对模型说的是同一句话。
        answered = {
            m.get("tool_call_id") for m in tail if m.get("role") == "tool"
        }
        for message in list(tail):
            if message.get("role") != "assistant":
                continue
            for call in message.get("tool_calls") or []:
                call_id = call.get("id") if isinstance(call, dict) else None
                if not call_id or call_id in answered:
                    continue
                tail.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": INTERRUPTED_TOOL_RESULT,
                })
                answered.add(call_id)
        harvested.extend(tail)
        text = (partial_text or "").strip()
        harvested.append({
            "role": "assistant",
            "content": f"{text}{_INTERRUPTED_MARK}" if text else _INTERRUPTED_NO_TEXT,
        })
        return harvested

    def _on_gate_tripped(self, state: AgentState) -> None:
        """资源闸触顶：先记账、再落一份可续跑的 checkpoint，然后才走收尾。

        价值落点：触顶后的收尾本身**还要再调一次模型**，那次请求同样可能
        崩溃。有了这份 checkpoint，崩在收尾期间也能 ``--recover`` 回来，
        而不是丢掉整个回合。

        K4：判定与记账归内核资源闸（``kernel/audit/resource_gate.py``）；
        本方法只留**触顶之后怎么办**——落 checkpoint 是消费方策略（机制住
        内核、策略住消费方，与 Guard / recovery 同款分工）。
        """
        try:
            from .kernel import get_kernel

            rounds = int(getattr(state, "tool_rounds", 0) or 0)
            get_kernel().resource_gate().trip(rounds)
            self._checkpoint.commit(reason=REASON_GATE_TRIPPED, gate="max_tool_rounds")
        except Exception:
            pass

    def _sync_resource_gate(self) -> int:
        """把本轮轮次底线推入内核资源闸并返回该底线（K4）。

        loop 换不换、怎么换，闸不动——loop 每轮来看闸。故循环条件读闸的
        ``limit`` 而不是直接读 ``config``：底线的来源（settings/env）仍住
        消费方，闸只管判定与记账。
        """
        from .kernel import get_kernel

        limit = int(self.config.max_tool_rounds)
        get_kernel().set_resource_limits(max_tool_rounds=limit)
        return limit

    def flush_checkpoint(self, kind: str = "signal") -> int:
        """中断兜底落盘（**端层 API**，在取消/退出分支里调用）。

        端层（REPL / serve / 单发）捕获取消或 Ctrl-C 之后、清理终端之前调
        本方法，把当前**在途**进展写成可续跑的 checkpoint。因为提交器持有
        本回合 ``state`` / ``new_turn`` 的活引用，端层不必知道它们在哪。
        """
        try:
            return self._checkpoint.flush_current(kind)
        except Exception:
            return 0

    def note_interrupt(self, kind: str) -> None:
        """登记中断来源（端层的 Esc / 客户端打断已自行取消了任务）。"""
        try:
            if self.interrupt is not None:
                self.interrupt.note(kind)
        except Exception:
            pass

    def enable_interrupts(self) -> InterruptController:
        """创建并安装中断控制器（端层调用；``signal`` 只在主线程可用）。"""
        ctl = InterruptController(console=getattr(self, "console", None))
        ctl.install_signals()
        self.interrupt = ctl
        return ctl

    def set_interrupt_target(self, task: Any) -> None:
        """把当前回合任务登记为取消目标（端层在 await 之前调用）。"""
        try:
            if self.interrupt is not None:
                self.interrupt.set_turn_task(task)
        except Exception:
            pass

    def clear_interrupt(self) -> None:
        """回合收尾：清掉本回合的中断状态（下一次中断重新计数）。"""
        try:
            if self.interrupt is not None:
                self.interrupt.clear()
        except Exception:
            pass

    def recover_session(self) -> ResumePlan:
        """裁决并（可用时）套用磁盘上的 checkpoint。

        由 CLI 在 ``load_session`` 之后、``--recover`` 路径上调用；返回的
        plan 供调用方决定是否把 ``new_turn`` 作为本轮起点（见 ``stream_run``
        的 ``resume`` 参数）。
        """
        try:
            return self._checkpoint.recover()
        except Exception:
            return ResumePlan()

    # ── 非流式运行 ───────────────────────────────────────────────

    async def run(
        self,
        user_message: str | list[dict[str, Any]],
        *,
        resume: Any = None,
    ) -> str:
        """运行一轮对话（非流式）。

        薄壳：取回合起点的用量快照与墙钟，交由 ``_run_inner`` 跑循环，**无论
        正常返回还是异常收尾**都补记一条 ``turn_usage`` 成本字段（P-E）。

        基于 ``self.history.messages``：把历史 + 本轮用户消息一并发给 LLM，循环执行
        工具直到得到最终文本，最后把本轮消息并入历史。``resume`` 非空时从
        checkpoint 快照接续（同 ``stream_run``；已完成的工具调用不重放）。
        """
        usage_start = self.session_token_usage()
        t_start = time.time()
        # 权限包作用域：一条用户消息 → 最终回复 = 一次执行。用户按下的
        # "同意相似命令"只活在这里面，新的一份用户消息重新征询（见
        # services/tool_executor.begin_run；落盘规则是另一条通道）。
        self.tool_executor.begin_run()
        try:
            result = await self._run_inner(user_message, resume=resume)
        finally:
            self._emit_turn_usage(usage_start, t_start)
        # Goal 模式的回合边界那一拍（只在**正常**收尾后推进；异常/取消
        # 走 finally 之外，checkpoint 与中断语义一概不动）
        self.goal_after_turn()
        return result

    async def _run_inner(
        self,
        user_message: str | list[dict[str, Any]],
        *,
        resume: Any = None,
    ) -> str:
        """``run`` 的实际循环体（薄壳之外，便于统一记 turn_usage）。"""
        state, new_turn, turn_llm, modal = self._seed_turn(user_message, resume)
        self._begin_checkpoint(
            state, new_turn, engine="run", modal=modal,
            resumed=resume is not None,
        )
        # K4：轮次底线来自内核资源闸（loop 每轮必过执行闸）
        round_limit = self._sync_resource_gate()

        while state.tool_rounds < round_limit:
            self._sync_system_message(state)
            response = await turn_llm.chat(
                messages=state.messages,
                tools=self.tool_schemas,
                stream=self.config.stream,
            )
            # 累计 token 用量（并就地剥离 usage 字段，避免其进入历史消息）
            self._accumulate_tokens(response)

            # 模型请求调用工具：串行准备（解析/校验/权限询问安全串行），
            # 再 asyncio.gather 并行执行——gather 保持参数顺序，tool 结果
            # 消息按原 tool_call 顺序追加，OpenAI 消息序列依然合法。
            # 准备走 ``prepare_batch``：整批先按相似族索引，同族多条只在
            # 这里问一次（权限包），其余成员凭本 run 的批准集放行。
            if response.get("tool_calls"):
                state.messages.append(response)
                new_turn.append(response)

                prepared = await self.tool_executor.prepare_batch(
                    response["tool_calls"], self.tools
                )

                # ① 在途标记（同 stream_run：先于执行，崩在这里不重跑）
                self._mark_inflight_checkpoint()
                results = await asyncio.gather(*(
                    self.tool_executor.execute_prepared(pc) for pc in prepared
                ))

                for pc, tool_result in zip(prepared, results):  # ORIGINAL order
                    msg = {
                        "role": "tool",
                        "tool_call_id": pc.tc_id,
                        "content": tool_result.to_message(),
                    }
                    state.messages.append(msg)
                    new_turn.append(msg)

                state.tool_rounds += 1
                # 计划新鲜度：本批里没写 todo_write 就记一笔"又过了一轮"
                self._note_tool_round(prepared)
                # 结构化输出已捕获 → 立即结束本轮：structured_output 已
                # 校验并落库结果，继续循环只会产出被丢弃的废话
                if self._structured_result is not _UNSET:
                    payload = json.dumps(
                        self._structured_result, ensure_ascii=False
                    )
                    new_turn.append({"role": "assistant", "content": payload})
                    self.history.add(new_turn)
                    self._persist_turn(new_turn)
                    self._finish_checkpoint()
                    self.last_tool_rounds = state.tool_rounds
                    return payload
                # ② 本轮收口（同 stream_run）
                self._commit_checkpoint()
                continue

            # 无工具调用 —— 最终回复
            content = response.get("content") or ""
            final_msg = {"role": "assistant", "content": content}
            new_turn.append(final_msg)
            self.history.add(new_turn)
            # 会话持久化（Phase 6）：只写本轮新增消息 + 元数据增量；失败静默
            self._persist_turn(new_turn)
            self._finish_checkpoint()
            # 逼近上限就自动压缩（失败静默，绝不打断回合）
            await self._maybe_auto_compact()
            # Stop 钩子（v1 仅警告；失败静默）
            await self._fire_stop_hook("end_turn")
            self.last_tool_rounds = state.tool_rounds
            return content

        # 资源闸触顶：先记账 + 落 checkpoint，再走收尾请求
        self._on_gate_tripped(state)
        # 触顶：追加一次无工具请求让模型收尾总结（失败才回落原提示）。
        # 指引只出现在当次请求（_wrap_up_turn 内部），不落盘。
        wrap = await self._wrap_up_turn(turn_llm, state.messages)
        if wrap:
            new_turn.append({"role": "assistant", "content": wrap})
            self.history.add(new_turn)
            self._persist_turn(new_turn)
            self._finish_checkpoint()
            await self._maybe_auto_compact()
            await self._fire_stop_hook("end_turn")
            self.last_tool_rounds = state.tool_rounds
            return wrap
        await self._fire_stop_hook("max_rounds")
        self.last_tool_rounds = state.tool_rounds
        # 收尾请求失败：回合没产出最终回复，但已完成的轮次值得留下
        self._commit_checkpoint(reason=REASON_GATE_TRIPPED, gate="max_tool_rounds")
        return "Reached maximum tool call rounds without a final response."

    async def _wrap_up_turn(
        self, turn_llm: LLMClient, state_messages: list[dict[str, Any]]
    ) -> str | None:
        """触顶后的一次无工具最终请求：成功返回模型总结正文；失败返回 None。

        ``run()`` 用 ``chat`` 同步聚合；``stream_run`` 有自己的流式实现，
        不共用本方法。请求里注入的收尾指引只此一次、不进历史。
        """
        try:
            msg = await turn_llm.chat(
                messages=[*state_messages,
                          {"role": "user", "content": _WRAP_UP_PROMPT}],
                tools=[],
                stream=self.config.stream,
            )
        except Exception:
            return None
        self._accumulate_tokens(msg)
        content = (msg.get("content") or "").strip()
        return content or None

    # ── 流式运行（REPL 主路径）───────────────────────────────────

    @staticmethod
    def _fold_for_provider(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """给 provider 的消息序列只读副本：附件 part 折成文本指引。

        历史与 ``new_turn`` 仍持丰富 parts 供 serve 展示/记录--只有发往
        provider 的那份被折叠。
        """
        return [
            dict(m, content=_fold_openx_files(m.get("content")))
            if isinstance(m.get("content"), list) else m
            for m in messages
        ]

    def _consume_resume(self, resume: Any) -> Any:
        """取出本轮要用的恢复方案：显式参数优先，否则用 CLI 挂上的 pending。

        **取用即清空**：一个 checkpoint 只能被恢复一次。留在槽里会让下一轮
        又把同一批消息当起点注入，历史里就会出现重复的一轮。
        """
        if resume is not None:
            return resume
        plan = getattr(self, "pending_resume", None)
        self.pending_resume = None
        return plan

    def _seed_turn(
        self,
        user_message: str | list[dict[str, Any]],
        resume: Any,
    ) -> tuple[AgentState, list[dict[str, Any]], LLMClient, bool]:
        """准备一次回合的 ``(state, new_turn, turn_llm, modal)``。

        正常路径：system + 历史 + 本轮用户消息，客户端按是否带图选。

        恢复路径（``resume`` 非空）：消息序列取快照里**已完成的前缀**
        （含为在途调用补的合成结果），轮数从快照续起，provider 选择
        **沿用快照记录的那一个**--整轮固定同一客户端是硬约束（tool-call
        序列对 provider 格式敏感），多模回合更不能在恢复时换回 main。
        """
        resume = self._consume_resume(resume)
        state = AgentState()
        # 关键词自动激活（提示包的三条通道之一）：用户这句话本身提到"写插件"
        # 之类，就在本轮请求前把正文放进系统提示——模型不必先想起去调
        # ``load_prompt``。恢复回合不重复判定（激活集合是会话态的，中断前
        # 已生效的仍在，判定只会白跑一遍重建）。
        if resume is None:
            self.auto_activate_prompt_packs(user_message)
        if resume is not None and resume.new_turn:
            state.tool_rounds = int(resume.tool_rounds or 0)
            state.messages = self._fold_for_provider([
                {"role": "system", "content": self._system_prompt},
                *self.history.messages,
                *resume.new_turn,
            ])
            modal = bool(resume.modal)
            return (
                state,
                [dict(m) for m in resume.new_turn],
                self.client_for("modal") if modal else self.llm,
                modal,
            )

        user_msg = {"role": "user", "content": user_message}
        state.messages = self._fold_for_provider([
            {"role": "system", "content": self._system_prompt},
            *self.history.messages,
            user_msg,
        ])
        # 多模回合（带图）走 modal 角色；整轮固定同一客户端——绝不中途换
        # provider（tool-call 序列对 provider 格式敏感）。
        modal = _has_image(user_message)
        return (
            state,
            [user_msg],
            self.client_for("modal") if modal else self.llm,
            modal,
        )

    # ── 计划面板新鲜度（todo staleness，见 TODO_STALE_ROUNDS）───────
    #
    # 面板与真实进展脱节的根因不是渲染，而是"没人提醒模型该更新"。这里只记
    # 三个事实：**多久没写**（计数）、**要不要管**（todos_stale）、以及
    # **怎么让计数归零**（真调了 todo_write）。

    def _note_tool_round(self, prepared: list[Any]) -> None:
        """一个工具往返收口：本批里有 ``todo_write`` 就归零，否则 +1。

        在**批次**粒度判断而不是在工具内部挂回调：并行批次里"这一轮到底更没更
        新过计划"是个批级事实，且 ``prepared`` 已经带着工具名（``tool_name``）。
        同批既有 ``todo_write`` 又有别的工具 → 记为已更新（模型反正看到了回执）。
        """
        wrote = any(
            getattr(pc, "tool_name", "") == "todo_write" for pc in prepared
        )
        self._todo_rounds_since_write = 0 if wrote else self._todo_rounds_since_write + 1

    @property
    def tool_rounds_since_todo_write(self) -> int:
        """距上次写任务清单已过去的工具往返数（原始计数，0 = 刚写过）。

        ``/todos`` 用它说人话（"12 轮没动了"）；要不要提醒/标注由
        :attr:`todos_stale` 决定——阈值只在一处。
        """
        return self._todo_rounds_since_write

    @property
    def todos_stale(self) -> bool:
        """计划面板是否已经不可信（需要提醒模型更新、需要标注给用户）。

        三个条件全满足才算过期，每个都是必要的：

        - **顶层代理**：子代理也带 ``todo_write``，但它的清单没有任何界面在
          渲染——给它发提醒只是白付 token（与"模式指令仅顶层注入"同一口径）；
        - **有清单**：没有计划就无所谓过期；
        - **未全完成**：全部完成时面板折叠成一行 `✓ Plan N/N`，那是"已收尾"
          的记录而不是"进度"，没有要维护的东西（也就不会每小时提醒模型去
          更新一条已完成的清单）。
        """
        if self._parent is not None or not self.todos:
            return False
        if self._todo_rounds_since_write < TODO_STALE_ROUNDS:
            return False
        return any(t.get("status") != "completed" for t in self.todos)

    def _sync_system_message(self, state: AgentState) -> None:
        """把**最新**的系统提示同步进本轮消息序列（每轮请求前调用）。

        系统提示只在 ``_seed_turn`` 写一次，而模式、插件装配、指令文件、提示包
        都能在回合中途改变（``set_mode`` / ``_rebuild_tools`` /
        ``reload_instructions`` / ``activate_prompt_pack`` 都只重建
        ``self._system_prompt`` 这个字段）。工具 schema 每轮重读，
        提示若不跟着走就会出现"写工具已经消失、模型却还拿着旧提示"的错配：
        回合中切进 plan 模式的模型看不到 ``PLAN_MODE_INSTRUCTIONS``，于是既
        没有写工具、也不知道该去探索并提交计划。

        "下一轮生效"正是这些重建点早已声明的语义（见 ``_rebuild_tools``），
        这里只是把它落到消息序列上。

        计划过期提醒（:data:`_TODO_STALE_NOTE`）也拼在这一层：它是**易变的
        旁注**，不属于 ``_system_prompt`` 的身份（那份字段只在装配变化时重建，
        不该为了一个逐轮变化的计数而重算 context 片段）。提醒正文恒定，故
        过期期间下发的 ``message[0]`` 逐轮字节一致，不打断前缀缓存。
        """
        messages = state.messages
        if not messages or messages[0].get("role") != "system":
            return
        content = self._system_prompt
        if self.todos_stale:
            content += _TODO_STALE_NOTE
        if messages[0].get("content") != content:
            messages[0] = {"role": "system", "content": content}

    async def stream_run(
        self,
        user_message: str | list[dict[str, Any]],
        *,
        resume: Any = None,
    ) -> AsyncIterator[str]:
        """流式运行一轮对话，逐 token yield 文本。

        - 文本 token 随到随 yield（打字机效果）；
        - 工具调用以紧凑指示行内显示；
        - 本轮消息最终并入 ``self.history.messages``，实现跨轮记忆；
        - 生成器耗尽即表示本轮完成，无需哨兵值；
        - ``resume`` 非空时从 checkpoint 快照接续（见 ``_seed_turn``），
          **已完成的工具调用不重放**。

        容灾接线（见 ``services/checkpoint.py``）：每个工具轮结束提交一次
        checkpoint；工具执行前留一个在途标记；回合收口删除旁挂文件；
        取消/中断时兜底落盘。

        **本层是取消的边界**（循环体见 ``_turn_stream``）：Esc 打断、Ctrl-C、
        serve 的客户端打断取消的都是这个生成器所在的回合任务，取消从
        ``yield``/``await`` 处抛回本帧。此时把该回合截断到最后一个合法点后
        并入历史与会话文件--否则连用户自己那句话都不在上下文里，下一轮
        接不上（"刚才问你的呢"）。
        """
        state, new_turn, turn_llm, modal = self._seed_turn(user_message, resume)
        # 权限包作用域（同 ``run``）：本回合内同族调用只问一次，回合结束
        # 即忘记——绝不因为"上一句你批过"就自己加宽下一次执行。
        self.tool_executor.begin_run()
        self._begin_checkpoint(
            state, new_turn, engine="stream_run", modal=modal,
            resumed=resume is not None,
        )
        progress = _TurnProgress()
        # P-E 成本字段：回合起点的用量快照 + 墙钟，收尾时（含取消）落一条
        # turn_usage 增量事件。
        usage_start = self.session_token_usage()
        t_start = time.time()
        try:
            async for chunk in self._turn_stream(
                state, new_turn, turn_llm, progress
            ):
                yield chunk
            # 回合正常收口 → Goal 模式的回合边界那一拍（取消/中断不经过
            # 这里：异常从上面的 await 抛出，控制流直接进 except/finally）
            self.goal_after_turn()
        except (asyncio.CancelledError, GeneratorExit):
            # 已收口的回合不重复并入（``committed`` 由循环体置位）。
            # 只并入历史、不动 checkpoint：端层的 flush_checkpoint 紧随
            # 其后，仍要照常写旁挂文件并记一条 interrupt 事件。
            if not progress.committed:
                self._persist_interrupted_turn(
                    new_turn, progress.text, state.tool_rounds
                )
            raise
        finally:
            self._emit_turn_usage(usage_start, t_start)

    async def _turn_stream(
        self,
        state: AgentState,
        new_turn: list[dict[str, Any]],
        turn_llm: LLMClient,
        progress: _TurnProgress,
    ) -> AsyncIterator[str]:
        """``stream_run`` 的实际循环体（单独一层是为了给取消留出边界）。

        ``state`` / ``new_turn`` 与 checkpoint 持有的是**同一批对象**：
        这里就地追加，旁挂快照、历史、会话文件三处看到的是同一份进展。
        """
        # K4：轮次底线来自内核资源闸（loop 每轮必过执行闸）
        round_limit = self._sync_resource_gate()

        while state.tool_rounds < round_limit:
            done: StreamDone | None = None
            self._sync_system_message(state)

            async for event in turn_llm.stream_chat(
                messages=state.messages,
                tools=self.tool_schemas,
            ):
                if isinstance(event, StreamDone):
                    done = event
                else:
                    progress.feed(event)
                    yield event  # 文本 token → 打字机

            if done is None:  # 理论上不会发生，兜底
                return
            # 轮收口：正文已在 response 里（下面要么进 assistant 消息、要么
            # 由收尾分支落库），留着的增量副本会让取消时重复计入一次。
            progress.reset_round()

            # 累计 token 用量
            self.total_output_tokens += done.token_count
            self.total_input_tokens += done.input_tokens
            self.total_cached_tokens += done.cached_tokens
            # 插件 schema 随本次流请求重发（工具 schema 就在 prompt 里）：
            # 把当时 ACTIVE 插件的 schemaTokens 之和记入插件累计
            self.total_plugin_tokens += _active_plugin_schema_tokens()

            response = done.response

            # ── 工具往返：串行准备（权限弹窗安全串行）→ 并行执行 ────
            if response.get("tool_calls"):
                state.messages.append(response)
                new_turn.append(response)

                # 展示事件先整批发完，再进入准备阶段：prepare_batch 内部
                # 仍然严格串行弹窗（raw-mode stdin 不可并发），同族多条
                # 只问一次（权限包）。
                for tc in response["tool_calls"]:
                    fn = tc["function"]
                    # 结构化事件：展示格式由消费方决定（REPL 渲染暗色
                    # 指示行，headless stream-json 序列化为 tool_use 事件）
                    yield ToolStartEvent(
                        name=fn["name"],
                        arguments=fn.get("arguments", ""),
                        call_id=str(tc.get("id", "") or ""),
                        # 本批调用由第几次模型请求产生（+1：tool_rounds 是
                        # 已**收口**的轮数，本批尚未收口）
                        round=state.tool_rounds + 1,
                    )
                prepared = await self.tool_executor.prepare_batch(
                    response["tool_calls"], self.tools
                )

                # ① 在途标记：先于执行。此刻 new_turn 已含本轮带 tool_calls 的
                # assistant 消息、尚无任何结果--崩在这里时，续跑会给这些调用
                # 补一条 [status: interrupted]，绝不重跑（副作用可能已发生）。
                self._mark_inflight_checkpoint()
                results = await asyncio.gather(*(
                    self.tool_executor.execute_prepared(pc) for pc in prepared
                ))

                for pc, tool_result in zip(prepared, results):  # ORIGINAL order
                    result_text = tool_result.to_message()
                    yield ToolResultEvent(
                        name=pc.tool_name,
                        # 完整消息（output + Error 行 + 截断注记）：失败
                        # 命令的 stdout/stderr 正文不再丢失（Claude Code
                        # 对齐：输出 + 退出码同屏）。事件仅用于展示——
                        # 模型历史走下方 state.messages 的 result_text。
                        output=result_text,
                        is_error=bool(tool_result.error),
                        call_id=str(getattr(pc, "tc_id", "") or ""),
                        round=state.tool_rounds + 1,   # 同批 same round
                    )

                    msg = {
                        "role": "tool",
                        "tool_call_id": pc.tc_id,
                        "content": result_text,
                    }
                    state.messages.append(msg)
                    new_turn.append(msg)

                state.tool_rounds += 1
                # 计划新鲜度：本批里没写 todo_write 就记一笔"又过了一轮"
                self._note_tool_round(prepared)
                # 结构化输出已捕获 → 立即收尾（同 run() 语义）：结果不
                # 经文本流——调用方从 structured_result 属性读取对象
                if self._structured_result is not _UNSET:
                    payload = json.dumps(
                        self._structured_result, ensure_ascii=False
                    )
                    new_turn.append({"role": "assistant", "content": payload})
                    self.history.add(new_turn)
                    progress.committed = True
                    self._persist_turn(new_turn)
                    self._finish_checkpoint()
                    self.last_tool_rounds = state.tool_rounds
                    return
                # ② 本**轮**收口：结果消息已全部入列，消息序列成为幂等单元。
                # 放在结构化输出分支之后：那条路径立即结束回合，不必再提交。
                self._commit_checkpoint()
                continue

            # ── 最终文本回复 —— 本轮结束 ──────────────────────
            final_msg = {"role": "assistant", "content": response.get("content") or ""}
            new_turn.append(final_msg)
            self.history.add(new_turn)
            progress.committed = True
            # 会话持久化（Phase 6）：只写本轮新增消息 + 元数据增量；失败静默
            self._persist_turn(new_turn)
            # 回合已完整落进历史，旁挂文件就此作废（先持久化、后删，
            # 崩在中间时账本末条 reason=turn_end 会让裁决判 ABSENT）
            self._finish_checkpoint()
            # 逼近上限就自动压缩；通知行只用白名单内的 [dim] 标签
            # （StreamingService._RICH_TAG 只剥离这些标签）
            if await self._maybe_auto_compact():
                yield "\n\n[dim]● Compacting conversation…[/dim]\n"
            # Stop 钩子：生成器里必须 await 在收尾 yield 之后、return 之前
            # （v1 仅警告；失败静默，绝不打断回合）
            await self._fire_stop_hook("end_turn")
            self.last_tool_rounds = state.tool_rounds
            return

        # 资源闸触顶：先记账 + 落 checkpoint，再走收尾请求--收尾本身还要
        # 调一次模型，崩在那里的概率与之前任何一次请求相同。
        self._on_gate_tripped(state)
        # 触顶收尾（同 run()）：一次不带工具的最终流请求，让模型总结进度
        done: StreamDone | None = None
        try:
            async for event in turn_llm.stream_chat(
                messages=[*state.messages,
                          {"role": "user", "content": _WRAP_UP_PROMPT}],
                tools=[],
            ):
                if isinstance(event, StreamDone):
                    done = event
                else:
                    progress.feed(event)
                    yield event
        except Exception:
            done = None
        if done is not None:
            self.total_output_tokens += done.token_count
            self.total_input_tokens += done.input_tokens
            self.total_cached_tokens += done.cached_tokens
            self.total_plugin_tokens += _active_plugin_schema_tokens()
            wrap = (done.response.get("content") or "").strip()
            if wrap:
                new_turn.append({"role": "assistant", "content": wrap})
                self.history.add(new_turn)
                progress.committed = True
                self._persist_turn(new_turn)
                self._finish_checkpoint()
                if await self._maybe_auto_compact():
                    yield "\n\n[dim]● Compacting conversation…[/dim]\n"
                await self._fire_stop_hook("end_turn")
                self.last_tool_rounds = state.tool_rounds
                return
        yield "\n\n[dim]Max tool rounds reached[/dim]"
        await self._fire_stop_hook("max_rounds")
        self.last_tool_rounds = state.tool_rounds
        # 收尾请求失败（连总结都没拿到）：回合没产出最终回复，但已完成的
        # 轮次值得留下 -> 保留旁挂文件，用户可 --recover 接上。
        self._commit_checkpoint(reason=REASON_GATE_TRIPPED, gate="max_tool_rounds")

    # ── 项目探索（委托给 services/exploration）───────────────────

    async def explore_project(self) -> ProjectInfo:
        """扫描工作区，返回结构化的项目信息供 UI 展示。"""
        return await _explore_project(
            self.workspace,
            self.tools["git_status"],
            self.tools["git_log"],
        )


def _active_plugin_schema_tokens() -> int:
    """当前 ACTIVE 插件的 schemaTokens 之和（单次 LLM 调用的插件开销估算）。

    装配预算口径：插件工具的 schema 每次请求都随 prompt 重发，schemaTokens
    是插件声明的上下文占用。内置插件恒 0（base bundle 的 schema 是基线，
    不归插件）；内核未就绪或任何异常一律按 0 兜底——统计绝不能被插件装载
    拖垮（展示前仍可调用方兜底）。
    """
    try:
        from .kernel import get_kernel
        from .kernel.inventory import PHASE_ACTIVE

        total = 0
        for p in get_kernel().list_plugins():
            if p.get("phase") == PHASE_ACTIVE:
                total += int((p.get("cost") or {}).get("schemaTokens", 0) or 0)
        return total
    except Exception:
        return 0


def _has_image(user_message: Any) -> bool:
    """用户消息（str 或多模 content parts 列表）是否含图（modal 角色判定）。"""
    parts = user_message if isinstance(user_message, list) else []
    return any(
        isinstance(p, dict) and p.get("type") == "image_url" for p in parts
    )


# Web 上传附件在 content 里的自定义 part 类型：仅供 serve 展示/记录用，
# provider（openai 透传、anthropic 只收 text/image_url）不认识 → 发送前
# 必须折成文本指引。写盘侧同样折叠（sessions._sanitize_message），relPath
# 绝不上磁盘。
_OPENX_FILE_PART = "openx_file"


def _fold_openx_files(content: Any) -> Any:
    """把 content（str 或 parts 列表）里的 ``openx_file`` part 折成文本指引。

    返回**新列表**（绝不动调用方历史里的原 content）；无 ``openx_file``
    时原样返回。图片（image_url）与用户文本保留原位。
    """
    if not isinstance(content, list):
        return content
    files = [
        p for p in content
        if isinstance(p, dict) and p.get("type") == _OPENX_FILE_PART
    ]
    if not files:
        return content
    guide = "".join(
        "\n\n[已附加文件，请用 read_file 打开读取："
        + str(p.get("name") or "file")
        + "] 相对路径：" + str(p.get("relPath") or "")
        for p in files
    )
    out: list[Any] = []
    for p in content:
        if isinstance(p, dict) and p.get("type") == _OPENX_FILE_PART:
            continue
        out.append(p)
    for i, p in enumerate(out):   # 指引并入既有 text part（有图无字也成句）
        if isinstance(p, dict) and p.get("type") == "text":
            out[i] = {**p, "text": str(p.get("text") or "") + guide}
            return out
    return [{"type": "text", "text": guide.strip()}, *out]


def _plain_text_preview(content: Any, limit: int = 80) -> str:
    """从用户消息内容（字符串或多模态 part 列表）提取纯文本前 *limit* 字符。

    供会话 meta 的 ``first_user_message`` 字段使用——列表页预览只需要文本。
    """
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = " ".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    else:
        text = str(content or "")
    return text.strip()[:limit]


if __name__ == "__main__":
    import tempfile

    # build_user_content：纯静态方法，无依赖
    assert OpenXAgent.build_user_content("hello") == "hello"
    _parts = OpenXAgent.build_user_content("look", images=["data:image/png;base64,AAAA"])
    assert _parts[0] == {"type": "text", "text": "look"}
    assert _parts[1]["type"] == "image_url" and _parts[1]["image_url"]["detail"] == "auto"
    print(f"build_user_content: text→str ✓, with image→{len(_parts)} content parts ✓")

    # 尝试用临时 workspace 构造 agent 并列出工具（纯本地、不联网；失败则退化）
    try:
        import openx.memory as _mem
        with tempfile.TemporaryDirectory() as _td:
            _old, _mem._MEMORY_DIR = _mem._MEMORY_DIR, Path(_td) / "memory"
            try:  # 把 MemoryStore() 的默认目录临时改到 tmp，避免写真实 ~/.openx
                _agent = OpenXAgent(OpenXConfig.load(workspace=_td))
                print(f"OpenXAgent tools({len(_agent.tools)}): {', '.join(sorted(_agent.tools))}")
            finally:
                _mem._MEMORY_DIR = _old
    except Exception as _e:
        print(f"skip agent construction (self-test still passes): {type(_e).__name__}: {_e}")

    print("openx/agent.py OK ✓")
