# 模式与权限

[English](modes-permissions.md) | 中文

## 权限模式

OpenX 以 **manual** 模式启动，通过 `/mode [manual|auto|plan|goal]` 切换（不带参数则打印当前模式）。
`goal` 不是用 `/mode` 进的，而是 `/goal <目标>`——见下文「Goal 模式」。

| | manual（默认） | auto | plan | goal |
|---|---|---|---|---|
| 只读工具（read_file、grep、glob、list_directory、git_*、web_*） | 直接放行 | 直接放行 | 直接放行 | 直接放行 |
| 写入工具（write_file、edit_file、shell、workflow、MCP） | **每次调用都确认**——已存规则、shell 白名单和 `-y` 一律忽略 | 正常流程：除非有已存规则 / 白名单 / `-y` 放行，否则询问 | 对模型隐藏，**且**在执行器层硬门控 | 正常流程（同 auto） |
| 危险 shell 命令（`config.dangerous_commands`：rm -rf、sudo、mkfs…） | 总是确认 | **总是确认**——规则、白名单或 `-y` 都不能跳过；批准后执行 | 拦截（plan 门） | **总是确认**（goal 模式不豁免） |

**choose_mode 流程。** 当你交给 agent 一个需要改文件或跑命令的任务时，它在 manual 模式下的第一个动作是 `choose_mode` 询问，选项为 **Auto** / **Plan** / **留在 manual**。这个选择只问一次并一直生效，直到你自己切换模式；切回 `/mode manual` 会重新启用它。纯问答类请求在 manual 模式下直接回答，不触发任何询问。

**复杂任务自动进入计划模式。** 需要跨多个文件协同改动的任务——新功能、重构、迁移，或方案本身该先由你拍板——agent 会跳过模式询问，第一个动作调用 `enter_plan_mode`（manual 与 auto 模式下可用），打一行提示后只读探索，再经 `exit_plan_mode` 提交计划待你审批。确认点在**计划本身**，而不是模式名。小而明确、已说清的单文件改动不走这条路，agent 直接做。

**Plan 模式。** 一切有修改行为的工具既从模型的工具 schema 中移除，*又*在执行器层门控，因此 agent 只能做只读探索。探索完成后它调用 `exit_plan_mode` 提交计划；你交互式地批准或拒绝。批准后切到 auto 模式并开启自动批准，agent 执行计划；拒绝则留在 plan 模式。

**Goal 模式。** `/goal <目标>` 用于"必须被**证明**做完了"的任务，而不是"试过了"。它走
auto 的权限流（危险命令照样确认），但流程上是一条三段式收敛协议：

1. **目标澄清。** agent 先用 `ask_user` 问清"最终要看到什么效果"，然后把契约落成
   三件事——最终效果、验收标准、验证命令——并弹窗请你确认或修改。确认之前不改
   任何文件。
2. **计划制订 / 执行。** 目标被拆成有序、可逐条核对的步骤（`goal_plan`），写进用户
   正在看的 Plan 面板。执行内部允许有限次循环，上限由内核的工具往返闸约束。
3. **效果比对。** `goal_verify` 把每条登记过的验证命令**重新跑一遍**（经常规权限
   流程），按退出码判定——模型自己说"做完了"不算。全绿即达成并退出模式；任何一条
   失败则带着失败清单回到第 2 步。

**三次比对均未达标 = goal 失败**（模式退出），绝不会悄悄滑成没有边界的长期作业。
`/goal` 查看目标、当前阶段、尝试次数 `n/3` 与每条验证命令的最近结果；`/goal off`
中止；`/clear` 也会中止。任何方式离开 goal 模式（`/mode auto`、`/goal off`、比对
失败）都会把目标标为中止/达成，并还原进入前的模式。目标不跨会话持久化；单次 /
headless 运行不可用 goal 模式——没人能和它确认契约。

**注意。** 单次 / headless 运行（`openx "..."`）强制使用 auto 模式，权限对话框不会阻塞非 TTY 的 stdin；那里 `enter_plan_mode` 一并关闭——没人能审批计划，工具干脆不给模型。Subagent 在 spawn 时快照父级的模式（manual 父级的子 agent 写文件仍要确认）。模式不跨会话持久化——每次启动都是全新的 manual 同意。

## 权限分级

OpenX 是三级权限系统：

- **Allow**——始终执行（读文件、列目录、grep、git status）
- **Ask**——弹窗确认（写文件、shell 命令、MCP 工具）
- **Deny**——始终拦截（`rm -rf`、`sudo`、fork bomb 等）

批准询问时可以选择"不再询问"——规则会被存储，用 `/permissions` 管理（`/permissions rm <pattern>`、`/permissions clear`）。用 `--auto-approve` 或 `/auto-approve` 完全跳过询问。

## 审批弹窗展示什么

弹窗第一眼给出的是"到底要发生什么"，绝不是裸 JSON 参数：

- **写入 / 编辑类工具**渲染语法高亮的 diff（路径、`+N −M`、具体改动行）。
- **其余工具**渲染参数预览：一行亮字给出本体——`shell` 是 `$ <command>`，
  文件类是路径，`grep` 是 pattern，MCP 是远端工具名——其后是最多两行 dim 的
  `· key: value` 消歧小字（`· cwd: openx/`、`· timeout: 120s`、`· server: github`）。
  更长的内容折叠成 `· … +N more`。
- 未知工具（第三方插件工具、自定义 schema 的 MCP 服务）回退成每个参数一行
  `key: value`——依然可读，依然不见 JSON。

三处界面（行内弹窗、输入框下方的流式嵌板、全屏 TUI 模态）渲染的是**同一份**
正文，所以在哪个界面批准，看到的东西都一样。

## 参见

- [命令](commands.zh.md)——`/mode`、`/goal`、`/auto-approve`、`/permissions`
- [Hooks](../../subsystems/hooks.zh.md)——PreToolUse hook 也可以拦截调用
