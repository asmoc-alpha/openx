# 架构

[English](architecture.md) | 中文

OpenX 是一个单一的 Python 包（`openx/`），配套根目录下的 `tests/` 测试套件。本页是模块树、运行时循环与分层职责的有序地图——修改 `openx/` 之前请先阅读。

## 模块树

```
openx/
├── openx/
│   ├── main.py            # CLI 入口：参数、setup wizard、信任检查、会话、分发
│   ├── agent.py           # 核心 agent loop（流式 + 非流式、plan mode、subagents）
│   ├── config.py          # 配置：modelGroups（模型/凭据）+ 项目非模型旋钮
│   ├── permissions.py     # 权限分级 + 已存储的 allow/deny 规则
│   ├── memory.py          # 持久记忆（~/.openx/memory/）
│   ├── instructions.py    # 指令文件加载（OPENX.md / AGENT.md / AGENTS.md）
│   ├── image.py           # 图片与剪贴板辅助（多模态）
│   ├── model_groups.py    # modelGroups schema + 逐角色解析（唯一的模型/provider 配置入口）
│   ├── coding_memory.py   # 编程记忆（项目约定/决策，项目级隔离）
│   ├── skills.py          # 技能：SKILL.md 指令包（渐进披露）
│   ├── prompt_packs.py    # 提示包：内置提示片段按需加载（目录 + 正文）
│   ├── changelog.py       # CHANGELOG.md 解析（What's-new 面板、/release-notes）
│   ├── app/
│   │   ├── cli/           # commands.py（斜杠命令注册表）/ interactive.py（REPL +
│   │   │                  #   流式显示）/ single_shot.py（单次）/ setup_wizard.py（向导）
│   │   └── serve/         # Web 端（aiohttp 可选依赖）+ 静态前端资源
│   ├── kernel/            # 微内核（五件套信任基座）
│   │   ├── assembly/      #   ② 插件装配器：loader/registry/manifest/protocols/composition…
│   │   ├── inventory.py   #   ② 插件清单：loader 树的只读投影（/plugins）
│   │   ├── reasoning/     #   ① 推理核心：provider/retry
│   │   ├── audit/         #   ③ 安全审计：guard 裁决管线 + hooks 用户钩子链
│   │   ├── sandbox/       #   ⑤ 沙箱执行器：host/protect
│   │   ├── ledger.py      #   ④ 轨迹跟踪：事件账本
│   │   ├── protocol.py    #   ④ 协议面：事件信封 schema（账本的外化）
│   │   └── recovery/      #   ④ 轨迹之上的可续跑性：checkpoint 模型/存储/恢复裁决
│   ├── builtin/           # base bundle 内置插件包（tools/providers，"一切能力皆插件"）
│   │   ├── tools.py       #   内置工具工厂
│   │   └── providers.py   #   内置 provider 实现（openai-compat / anthropic）
│   ├── orchestration/     # 硬连线编排机制（P2+ 逐步插件化）
│   │   ├── history.py     # 对话历史 + 基于轮次的压缩（compaction）
│   │   ├── sessions.py    # 会话持久化（JSONL，--continue / --resume）
│   │   ├── tasks.py       # 后台任务注册表
│   │   ├── subagent.py    # Subagent 定义（内置 + .openx/agents/*.md）
│   │   ├── fleet.py       # Fleet 监控（多 agent 视图）
│   │   └── workflow.py    # Workflow 引擎（确定性多 agent 编排）
│   ├── llm/
│   │   ├── base.py        # provider 实现共享编排面（chat/stream 骨架 + 错误翻译）
│   │   ├── openai_compat.py # openai-compat 实现 + LLMClient 兼容门面
│   │   └── anthropic.py   # anthropic-compat 实现（可选 `anthropic` extra）
│   ├── mcp/
│   │   ├── transport.py   # stdio NDJSON 传输（spawn + 行分帧）
│   │   ├── client.py      # 零依赖 JSON-RPC 客户端
│   │   ├── tools.py       # MCPTool 包装（mcp__<server>__<tool>）
│   │   └── manager.py     # server 生命周期 + 配置加载
│   ├── tools/
│   │   ├── base.py        # Tool 基类 + 结果类型
│   │   ├── file_tools.py  # read_file、write_file、edit_file、glob、list_directory
│   │   ├── fs_search.py   # 代码搜索后端（ripgrep + 纯 Python 兜底）
│   │   ├── shell_tools.py # shell（支持 run_in_background）
│   │   ├── search_tools.py# grep
│   │   ├── git_tools.py   # git_status、git_diff、git_log、git_branch
│   │   ├── todo_tools.py  # todo_write
│   │   ├── web_tools.py   # web_fetch、web_search
│   │   ├── ask_user_tool.py # ask_user
│   │   ├── plan_tools.py  # enter_plan_mode、exit_plan_mode
│   │   ├── mode_tools.py  # choose_mode（manual → auto/plan 选择）
│   │   ├── goal_tools.py  # goal_clarify、goal_plan、goal_verify（goal 模式阶段闸门）
│   │   ├── task_tools.py  # task_output、task_stop
│   │   ├── subagent_tool.py # task（委托给 subagent）
│   │   ├── workflow_tool.py # workflow（运行编排脚本）
│   │   ├── plugin_tools.py # list/load/unload/plugin_help（模型驱动装配）
│   │   ├── write_plugin_tools.py # write/test/promote_plugin（模型自产插件）
│   │   ├── structured_output.py # structured_output（JSON Schema 结果契约）
│   │   ├── memory_tool.py # memory（agent 自主记忆/召回）
│   │   └── console_dialog.py # async 优先的对话框通道（ask_user / 计划审批）
│   ├── services/
│   │   ├── assembly.py    # 消费方装配策略：工具实例化、provider 解析、上下文/UI 征集
│   │   ├── tool_executor.py # 权限 + hook 门控，串行准备 → 并行执行
│   │   ├── streaming.py   # 流式显示服务
│   │   ├── checkpoint.py  # 容灾提交策略（何时快照、快照什么）
│   │   ├── interrupt.py   # 中断控制器（信号 / Esc / 客户端打断）
│   │   ├── eval_export.py # 轨迹 → eval JSONL 导出（含成本字段；/export-eval）
│   │   └── exploration.py # 项目概览探测
│   ├── ui/                # Rich TUI：console、内嵌输入框、对话框、输入捕获、两端共用的 deck 行
│   ├── tui/               # 全屏 TUI（默认界面，Textual）：app、可折叠块、状态层 deck、输入编辑器、输出 sink、模态弹窗
│   └── utils/             # 路径、文本、错误辅助
├── tests/                 # 子目录与 openx/ 布局对应（orchestration/ kernel/ serve/ llm/ services/ tools/ ui/ tui/ mcp/）
├── docs/
├── pyproject.toml
└── README.md
```

## 一轮对话如何运转

1. **用户发送消息**——自然语言请求。
2. **Agent 探索**——读文件、搜代码、列目录。
3. **Agent 规划**——用 LLM 推理决定下一步。
4. **Agent 执行**——调用工具；相互独立的调用在串行准备（解析、校验、权限询问）之后，经 `asyncio.gather` 并行执行。
5. **循环**——把结果喂回 LLM，直到任务完成。
6. **回复**——带执行摘要的最终文本回复。

权限检查与 hook 触发发生在 `services/tool_executor.py` 的串行准备阶段；只有执行环节才展开并行。

## 分层

| 层 | 模块 | 职责 |
|---|---|---|
| 产品表面 | `app/cli/`、`app/serve/`、`ui/`、`tui/` | REPL、单次与 headless 入口、Web 端；全屏界面（`tui/`，默认）与行内渲染（`ui/`，`--inline` 逃生门） |
| 内核 | `kernel/`（五件套：装配/推理/审计/轨迹/沙箱，含协议与 hooks）、`agent.py`、`services/tool_executor.py`、`services/streaming.py` | turn 循环、工具分发（串行准备 → 并行执行）、流式显示、裁决与账本 |
| 模型层 | `llm/` | provider 实现（openai-compat / anthropic-compat）、流式；重试/退避在内核（`kernel/reasoning/`） |
| 能力层 | `tools/`、`mcp/` | 面向模型的工具（fs、shell、搜索、git、web、todo、plan、task、workflow）与外部 MCP 工具 |
| 上下文与记忆 | `instructions.py`、`memory.py`、`skills.py`、`prompt_packs.py`、`orchestration/history.py` | 指令文件（OPENX.md / AGENT.md / AGENTS.md）、持久记忆、渐进披露的技能与提示包、历史 + 压缩 |
| 编排层 | `orchestration/subagent.py`、`orchestration/workflow.py`、`orchestration/tasks.py`、`orchestration/fleet.py` | subagents、确定性 workflows、后台任务（硬连线，P2+ 插件化） |
| 状态层 | `orchestration/sessions.py`、`config.py`、`kernel/recovery/` | 会话持久化/恢复、分层配置、回合级 checkpoint 与中断恢复 |
| 协作层 | `permissions.py` | 权限分级、已存储规则、危险命令门控 |

## 代码搜索

`grep` 与 `glob` 共用一个后端 `tools/fs_search.py`，内含两个引擎：

- **ripgrep**（`rg`）——在 `PATH` 上（或 `OPENX_RIPGREP` 指向）时启用：并行、
  尊重 `.gitignore`/`.ignore`、跳过二进制。自动探测，绝非硬依赖。
- **纯 Python** 兜底——git 仓库内用 `git ls-files` 取权威 ignore 语义，配以
  扩展的构建/缓存剪枝集与线程池，搜索绝不阻塞事件循环。

引擎由 `search_backend`（`auto` | `ripgrep` | `python`，经配置或
`OPENX_SEARCH_BACKEND`）选择；`respect_gitignore`（默认开）开关 git 感知过滤。
两引擎输出同构（`path:line: text`），命中上限 500。

## 参见

- [开发指南](development.zh.md)——贡献者环境与日常工作流
- [用户指南](user/index.zh.md)——命令、模式与权限、配置、会话
- [子系统参考](subsystems/README.zh.md)——subagents、workflows、hooks、MCP、后台任务、容灾
