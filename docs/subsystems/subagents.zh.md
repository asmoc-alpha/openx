# Subagents

[English](subagents.md) | 中文

`task` 工具把一块自包含的工作委托给拥有独立上下文窗口的子 agent。

## Agent 类型

内置类型：

- `general-purpose`——除 `task` 与 `ask_user` 外的全部工具
- `explore`——只读工具（`read_file`、`grep`、`glob`、`list_directory`……）

自定义 subagent 放在 `<workspace>/.openx/agents/*.md`——极简的 `key: value` frontmatter 加上正文，正文会成为额外的 system prompt：

```markdown
---
name: reviewer
description: Reviews code for quality issues.
tools: read_file, grep, glob
model: gpt-4o-mini
---

You are a strict code reviewer. Focus on correctness, readability, and tests.
Report findings as a numbered list with file:line references.
```

`tools` 是可选的逗号分隔白名单（省略表示全部工具）；`model` 是可选覆盖（省略则继承父级）。子 agent 共享父级的 console、权限规则、hooks 和后台任务注册表——且不能再生自己的 subagent（不允许嵌套）。

## 结构化输出

给 `task` 工具传一个 `schema`（JSON Schema 对象），子 agent 就必须恰好调用一次 `structured_output` 工具来交付结果，且 `data` 符合该 schema——纯文本的最终答案会被丢弃。校验失败会作为 tool error 报回给子 agent，让它在同一次运行内纠正并重试。成功时 `task` 工具返回校验过的对象（JSON 字符串，而非自由文本）；一个从未调用 `structured_output` 就结束的子 agent 会被报告为失败。在 workflow 中，`agent(prompt, schema=...)` 直接把校验过的 **Python 对象**交给脚本——无需解析。

## 实时状态面板

agent 流式输出期间，状态面板实时更新（5 Hz），分布在输入框两侧——**Plan** 与
**Queue** 面板渲染在**上方**，**Agents** 行渲染在**下方**：

- **Plan 面板**——agent 的 todos 清单：`✓` 已完成（绿色）、进行中显示 spinner 加任务的 `activeForm`、`○` 待办；长列表折叠为六行加 `+N more`。**全部**完成后整块折叠成一行汇总（`✓ Plan 3/3`），把版面还给正文。
- **本轮状态住在那行计划里**——`Plan <你的请求> 1/3 (✻ Answering… 3.4s · esc to interrupt)`。原本夹在 deck 下方那条独立的 `Answering…` 行没有了：请求是这份计划**为了做成什么**，括号说的是哪一回合在跑、跑到哪儿了——两件关于同一个主语的事。分成两行等于留下两处可能不同步的地方，还白占一行视口。屏上没有计划时（只有队列、或根本没有 deck）状态行回到自己那一行；`plan_queue` 的第二个返回值说明实际是哪种，谁都不用猜。
- **Agents 行**——每个运行中的子 agent（`task` 工具或 workflow）一行，外加排在最前的主代理条目：spinner、任务名、工具计数、耗时；结束时 `✓`/`✗`。超过四个 agent 后折叠。**运行中**的 agent 在其行下多一条缩进活动行（`⎿ read_file(path=src/auth.py)`），显示它此刻在做什么；已结束的不显示。**没有编号**：两格标记（`❯ ` / `  `）是光标不是序号，所以这块面板从不诱导人去数——主条目还直接标着主代理在做什么（进行中 todos 的 `activeForm`），因为"谁在做什么"比"这是第几号"是更该回答的问题。

spinner 用 Claude Code 的星形家族（`· ✢ ✳ ✶ ✻ ✽`，每帧 120ms）。回合结束时正文末尾落一行收尾：`✻ Cooked for 12.3s`，过去式动词随机取。

流式输出期间按 **Ctrl-O** 可把主响应区循环切入某个子 agent 的详情视图（其捕获的工具活动与文本）再切回来。turn 结束面板消失；短终端预算会在面板挤占回复之前先裁剪它。

全屏界面（默认）用 `Ctrl+O` / `Alt+0…9`，或者**直接点 Agents 那一行**到达同一个详情视图；那边行仍由同一份 `ui/_deck.py` 构造，只是详情顶掉整块转录而不是行内 `Live` 的正文槽——见[全屏 TUI](tui.zh.md#子代理详情视图)。

## 参见

- [Workflows](workflows.zh.md)——确定性地编排多个子 agent
- [模式与权限](../user/guide/modes-permissions.zh.md)——子 agent 快照父级的模式
