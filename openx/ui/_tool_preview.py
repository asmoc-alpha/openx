"""权限审批正文：把工具参数折成「一句话说清要干什么」的几行。

弹窗正文（``details``）此前是 ``json.dumps(args, indent=2)[:500]``——审批者
要先在脑子里解析一层 JSON 才知道这条 `shell` 到底要跑什么。本模块是那份
字符串的**唯一格式源**，三个界面（流式嵌板 ``services/streaming.py``、行内
弹窗 ``ui/_components/dialogs.py``、全屏模态 ``tui/modals.py``）都只是渲染它，
不再各自和 JSON 打交道。

格式（纯文本承载，三界面共用）
==============================
- **主体行**（首行起）：要执行的东西本身——shell 打印 ``$ <command>``，文件
  类打出路径，grep 打出 pattern，MCP 打出远端工具名。原样保留，不压空白：
  审批看的就是这一行，"把命令折成一行"正是旧版最坏的那一步。
- **元信息行**（``· `` 前缀）：消歧用的小字——``· cwd: openx/``、
  ``· timeout: 120s``、``· +3 more``。前缀是**格式约定**而非装饰：
  :func:`split_preview` 靠它把两段拆开，各界面分别上亮色 / dim，
  而 web 端的 ``<pre>`` 只当它是排版。
- 未知工具（第三方插件工具、未来新增能力）走 :func:`_generic_preview`：
  每个顶层参数一行 ``key: value``——仍然可读，且**绝不回落到裸 JSON**。

两条纪律
========
1. **fail-open**：任何异常都落回通用预览 / 空预览。预览绝不允许拖垮审批
   弹窗本身（与 ``preview_diff`` 的兜底同一哲学）。
2. **有界**：总行数 ≤ :data:`MAX_PREVIEW_LINES`、单值 ≤
   :data:`MAX_VALUE_CHARS`。弹窗是终端里的一块地皮，长参数（写入的整段
   代码、子代理的整篇 prompt）不得把它撑爆——完整内容去 diff 或转录里看。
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

import json
from dataclasses import dataclass
from typing import Any, Callable

#: 元信息行的前缀。既是排版（``· ``），也是 :func:`split_preview` 的判据。
META_PREFIX = "· "

#: 预览总行数上限（主体 + 元信息）；超出折叠成一行 ``· … +N more``。
MAX_PREVIEW_LINES = 8

#: 单个值的字符上限（超过按字符截断 + ``…``）。
MAX_VALUE_CHARS = 100

#: shell 命令单行的字符上限（比普通值宽松：命令是要照着读的）。
MAX_COMMAND_CHARS = 200


@dataclass(frozen=True)
class ToolPreview:
    """一次工具调用的可读预览：主体行 + 元信息行（纯数据，无渲染依赖）。"""

    primary: tuple[str, ...] = ()
    meta: tuple[str, ...] = ()

    def lines(self) -> tuple[str, ...]:
        """主体行 + ``· `` 前缀的元信息行；超 :data:`MAX_PREVIEW_LINES` 折叠。"""
        if not self.primary and not self.meta:
            return ()
        rows = list(self.primary) + [f"{META_PREFIX}{m}" for m in self.meta]
        if len(rows) > MAX_PREVIEW_LINES:
            hidden = len(rows) - (MAX_PREVIEW_LINES - 1)
            rows = rows[: MAX_PREVIEW_LINES - 1] + [f"{META_PREFIX}… +{hidden} more"]
        return tuple(rows)

    def text(self) -> str:
        """纯文本形态——就是交给 ``ask_permission(details=...)`` 的那份。"""
        return "\n".join(self.lines())


# ── 小工具 ──────────────────────────────────────────────────────


def _flat(value: Any, limit: int = MAX_VALUE_CHARS) -> str:
    """任意值 → 单行紧凑字符串（多行压平、超长截断）。"""
    if isinstance(value, str):
        out = " ".join(value.split())
    else:
        try:
            out = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            out = str(value)
        out = " ".join(out.split())
    return out if len(out) <= limit else out[: max(limit - 1, 0)] + "…"


def _first_line(value: Any, limit: int = MAX_VALUE_CHARS) -> str:
    """值的第一行（命令 / prompt 这类保留分行语义的字段用）。"""
    text = value if isinstance(value, str) else _flat(value, limit)
    for line in text.splitlines():
        if line.strip():
            return _flat(line, limit)
    return ""


def _clip(line: str, limit: int = MAX_COMMAND_CHARS) -> str:
    """单行命令截断（超长补 ``…``——"少了一截"必须看得出来）。"""
    return line if len(line) <= limit else line[: max(limit - 1, 0)] + "…"


def _command_lines(command: Any) -> tuple[str, ...]:
    """shell 命令 → 主体行：``$ 首行`` + 2 空格缩进的续行（原样保留）。"""
    text = command if isinstance(command, str) else _flat(command)
    raw = [ln.rstrip() for ln in text.splitlines()]
    while raw and not raw[-1]:
        raw.pop()
    if not raw:
        return ()
    rows = ["$ " + _clip(raw[0])]
    rows.extend("  " + _clip(ln) for ln in raw[1:])
    return tuple(rows)


def _path_of(args: dict, *keys: str) -> str:
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return _flat(value, MAX_VALUE_CHARS * 2)
        if value not in (None, ""):
            return _flat(value)
    return ""


# ── 各工具的映射（只覆盖会弹窗 / 常见的名字，其余走通用回退）────────


def _shell(args: dict) -> ToolPreview:
    meta: list[str] = []
    if args.get("cwd"):
        meta.append(f"cwd: {_flat(args['cwd'])}")
    if args.get("timeout"):
        meta.append(f"timeout: {_flat(args['timeout'])}s")
    if args.get("run_in_background"):
        meta.append("run in background")
    return ToolPreview(_command_lines(args.get("command", "")), tuple(meta))


def _write_file(args: dict) -> ToolPreview:
    meta: list[str] = []
    content = args.get("content")
    if isinstance(content, str) and content:
        n_lines = content.count("\n") + (0 if content.endswith("\n") else 1)
        meta.append(f"{n_lines} lines · {len(content)} chars")
    return ToolPreview((_path_of(args, "file_path", "path"),), tuple(meta))


def _edit_file(args: dict) -> ToolPreview:
    primary: list[str] = []
    path = _path_of(args, "file_path", "path")
    if path:
        primary.append(path)
    old = _first_line(args.get("old_text") or args.get("old_string") or "")
    new = _first_line(args.get("new_text") or args.get("new_string") or "")
    if old:
        primary.append(f"- {old}")
    if new:
        primary.append(f"+ {new}")
    meta = ("replace all matches",) if args.get("replace_all") else ()
    return ToolPreview(tuple(primary), meta)


def _read_file(args: dict) -> ToolPreview:
    meta: list[str] = []
    start, end = args.get("start_line"), args.get("end_line")
    if start or end:
        span = f"lines {start or 1}–{end if end else '…'}"
        meta.append(span)
    return ToolPreview((_path_of(args, "file_path", "path"),), tuple(meta))


def _grep(args: dict) -> ToolPreview:
    meta: list[str] = []
    if args.get("path"):
        meta.append(f"path: {_flat(args['path'])}")
    if args.get("include"):
        meta.append(f"include: {_flat(args['include'])}")
    if args.get("is_regex"):
        meta.append("regex")
    if args.get("case_sensitive") is False:
        meta.append("case-insensitive")
    if args.get("context_lines"):
        meta.append(f"context: {_flat(args['context_lines'])}")
    mode = args.get("output_mode")
    if mode and mode != "content":
        meta.append(f"mode: {_flat(mode)}")
    return ToolPreview((_flat(args.get("pattern", ""), MAX_VALUE_CHARS * 2),), tuple(meta))


def _one_path(args: dict, *keys: str) -> ToolPreview:
    """glob / list_directory：主体就是 pattern 或路径。"""
    return ToolPreview((_path_of(args, *keys) or ".",))


def _web_fetch(args: dict) -> ToolPreview:
    meta: list[str] = []
    if args.get("prompt"):
        meta.append(f"extract: {_first_line(args['prompt'])}")
    return ToolPreview((_flat(args.get("url", ""), MAX_VALUE_CHARS * 2),), tuple(meta))


def _web_search(args: dict) -> ToolPreview:
    meta: list[str] = []
    extra = args.get("queries") or []
    if extra:
        meta.append(f"+{len(extra)} query variants")
    if args.get("max_results"):
        meta.append(f"max results: {_flat(args['max_results'])}")
    return ToolPreview((_flat(args.get("query", ""), MAX_VALUE_CHARS * 2),), tuple(meta))


def _task(args: dict) -> ToolPreview:
    meta = [f"type: {_flat(args.get('subagent_type') or 'general-purpose')}"]
    if args.get("prompt"):
        meta.append(f"prompt: {_first_line(args['prompt'])}")
    if args.get("schema"):
        meta.append("returns structured output")
    return ToolPreview((_flat(args.get("description", "")),), tuple(meta))


def _workflow(args: dict) -> ToolPreview:
    meta: list[str] = []
    script = args.get("script")
    if isinstance(script, str) and script.strip():
        meta.append(f"inline script · {script.count(chr(10)) + 1} lines")
    if args.get("args") not in (None, ""):
        meta.append(f"args: {_flat(args['args'])}")
    headline = _flat(args.get("name", "")) or ("<inline script>" if script else "")
    return ToolPreview((headline,) if headline else (), tuple(meta))


_TODO_MARKS = {"completed": "✓", "in_progress": "●", "pending": "○"}


def _todo_write(args: dict) -> ToolPreview:
    todos = args.get("todos") or []
    if not isinstance(todos, list):
        return _generic_preview(args)
    meta = [
        f"{_TODO_MARKS.get(str(t.get('status', '')), '○')} {_flat(t.get('content', ''))}"
        for t in todos
        if isinstance(t, dict)
    ]
    return ToolPreview((f"{len(todos)} items",), tuple(meta))


def _ask_user(args: dict) -> ToolPreview:
    meta: list[str] = []
    options = args.get("options") or []
    if options:
        meta.append(f"{len(options)} options")
    if args.get("multi_select"):
        meta.append("multi-select")
    return ToolPreview((_flat(args.get("question", ""), MAX_VALUE_CHARS * 2),), tuple(meta))


def _memory(args: dict) -> ToolPreview:
    action = _flat(args.get("action", "")) or "memory"
    target = _flat(
        args.get("name") or args.get("query") or args.get("memory_id")
        or args.get("content") or ""
    )
    meta: list[str] = []
    if args.get("category"):
        meta.append(f"category: {_flat(args['category'])}")
    if args.get("keywords"):
        meta.append(f"keywords: {_flat(args['keywords'])}")
    return ToolPreview((f"{action}: {target}" if target else action,), tuple(meta))


def _mcp(tool_name: str, args: dict) -> ToolPreview:
    """``mcp__<server>__<tool>`` → 远端工具名 + server + 参数。"""
    parts = tool_name.split("__")
    server = parts[1] if len(parts) > 2 else ""
    remote = "__".join(parts[2:]) if len(parts) > 2 else tool_name
    meta: list[str] = []
    if server:
        meta.append(f"server: {server}")
    meta.extend(f"{k}: {_flat(v)}" for k, v in args.items())
    return ToolPreview((f"MCP · {remote}",), tuple(meta))


def _by_name(args: dict, *keys: str) -> ToolPreview:
    """插件类工具：主体 = 名字/id，其余参数进元信息。"""
    primary = _path_of(args, *keys)
    if not primary:
        return _generic_preview(args)
    used = {k for k in keys if args.get(k) not in (None, "")}
    meta = [f"{k}: {_flat(v)}" for k, v in args.items() if k not in used]
    return ToolPreview((primary,), tuple(meta))


def _plugin_manager(args: dict) -> ToolPreview:
    action = _flat(args.get("action", "")) or "plugin"
    target = _path_of(args, "target", "plugin_id")
    meta: list[str] = []
    if target:
        meta.append(f"target: {target}")
    if args.get("enabled") is not None:
        meta.append("enabled" if args.get("enabled") else "disabled")
    return ToolPreview((action,), tuple(meta))


def _write_plugin(args: dict) -> ToolPreview:
    meta: list[str] = []
    if args.get("type"):
        meta.append(f"type: {_flat(args['type'])}")
    if args.get("summary"):
        meta.append(f"summary: {_flat(args['summary'])}")
    for key in ("code", "test"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            meta.append(f"{key}: {value.count(chr(10)) + 1} lines")
    if args.get("permissions"):
        meta.append(f"permissions: {_flat(args['permissions'])}")
    return ToolPreview((_path_of(args, "name") or "plugin",), tuple(meta))


def _generic_preview(args: dict) -> ToolPreview:
    """未知工具：每个顶层参数一行 ``key: value``（首行做主体，其余元信息）。"""
    rows = [f"{k}: {_flat(v)}" for k, v in args.items()]
    if not rows:
        return ToolPreview()
    return ToolPreview((rows[0],), tuple(rows[1:]))


_BUILDERS: dict[str, Callable[[dict], ToolPreview]] = {
    "shell": _shell,
    "bash": _shell,
    "run_shell": _shell,
    "write_file": _write_file,
    "edit_file": _edit_file,
    "read_file": _read_file,
    "grep": _grep,
    "glob": lambda a: _one_path(a, "pattern"),
    "list_directory": lambda a: _one_path(a, "path"),
    "web_fetch": _web_fetch,
    "web_search": _web_search,
    "task": _task,
    "workflow": _workflow,
    "todo_write": _todo_write,
    "ask_user": _ask_user,
    "memory": _memory,
    "plugin_manager": _plugin_manager,
    "write_plugin": _write_plugin,
    "load_plugin": lambda a: _by_name(a, "name"),
    "unload_plugin": lambda a: _by_name(a, "name"),
    "promote_plugin": lambda a: _by_name(a, "name"),
    "test_plugin": lambda a: _by_name(a, "name"),
    "load_prompt": lambda a: _by_name(a, "name"),
    "skill": lambda a: _by_name(a, "name", "arguments"),
}


def format_tool_preview(tool_name: str, args: dict | None) -> ToolPreview:
    """工具调用 → 可读预览。未知工具走通用回退，任何异常走空预览。"""
    if not isinstance(args, dict) or not args:
        return ToolPreview()
    name = (tool_name or "").strip()
    try:
        if name.startswith("mcp__"):
            return _mcp(name, args)
        builder = _BUILDERS.get(name)
        if builder is not None:
            return builder(args)
    except Exception:
        pass  # 预览绝不允许拖垮弹窗（与 preview_diff 的兜底同一哲学）
    try:
        return _generic_preview(args)
    except Exception:
        return ToolPreview()


def split_preview(details: str) -> tuple[list[str], list[str]]:
    """``details`` → ``(主体行, 元信息行)``。

    元信息行 = 以 :data:`META_PREFIX` 开头的行（前缀已剥掉）。给渲染端用：
    流式嵌板只取前几行上屏，行内弹窗与全屏模态按段上样式。
    """
    primary: list[str] = []
    meta: list[str] = []
    for line in (details or "").splitlines():
        if line.startswith(META_PREFIX):
            meta.append(line[len(META_PREFIX):])
        elif line.strip():
            primary.append(line)
    return primary, meta


def preview_text(details: str) -> Any:
    """``details`` → rich ``Text``：主体亮、元信息 dim（行内弹窗与全屏模态共用）。

    样式只写在这一处——两个界面看到的审批正文必须同一副长相。
    """
    from rich.text import Text

    primary, meta = split_preview(details)
    text = Text()
    for i, line in enumerate(primary):
        if i:
            text.append("\n")
        text.append(line, style="bold white")
    for line in meta:
        if text.plain:
            text.append("\n")
        text.append(f"{META_PREFIX}{line}", style="dim")
    return text


__all__ = [
    "MAX_PREVIEW_LINES",
    "MAX_VALUE_CHARS",
    "META_PREFIX",
    "ToolPreview",
    "format_tool_preview",
    "preview_text",
    "split_preview",
]


if __name__ == "__main__":
    # shell：命令原样保留（含多行），元信息只列消歧项
    p = format_tool_preview(
        "shell", {"command": "npm run build\nnpm test", "cwd": "openx", "timeout": 120}
    )
    assert p.primary == ("$ npm run build", "  npm test"), p.primary
    assert p.meta == ("cwd: openx", "timeout: 120s")
    assert not p.text().startswith("{")

    # 文件类：主体是路径，元信息是小字
    w = format_tool_preview("write_file", {"file_path": "a.py", "content": "x\ny\n"})
    assert w.primary == ("a.py",) and w.meta == ("2 lines · 4 chars",), w

    e = format_tool_preview(
        "edit_file",
        {"file_path": "a.py", "old_text": "world", "new_text": "universe\nmore"},
    )
    assert e.primary == ("a.py", "- world", "+ universe"), e.primary

    # 未知工具 / 第三方插件工具：每参数一行，绝不回落到裸 JSON
    g = format_tool_preview("greet", {"name": "Ada", "shout": True})
    assert g.primary == ("name: Ada",) and g.meta == ("shout: true",), g
    assert g.text() == "name: Ada\n· shout: true"

    # MCP：远端工具名 + server
    m = format_tool_preview("mcp__github__create_issue", {"title": "bug"})
    assert m.primary == ("MCP · create_issue",)
    assert m.meta == ("server: github", "title: bug"), m.meta

    # 空参数：无预览（调用方据此不画正文）
    assert format_tool_preview("shell", {}).text() == ""

    # 有界：长值截断、总行数不超上限
    long = format_tool_preview("greet", {f"k{i}": "x" * 500 for i in range(30)})
    rows = long.lines()
    assert len(rows) <= MAX_PREVIEW_LINES, rows
    assert rows[-1].startswith(META_PREFIX) and "more" in rows[-1]
    assert max(len(r) for r in rows) <= MAX_VALUE_CHARS + len("k0: ") + len(META_PREFIX)

    # split_preview：主体 / 元信息往返一致（前缀被剥掉）
    primary, meta = split_preview(p.text())
    assert primary == list(p.primary) and meta == list(p.meta), (primary, meta)
    assert split_preview("") == ([], [])

    # preview_text：主体亮、元信息 dim
    from rich.text import Text  # noqa: F401  （依赖可用性自检）

    rendered = preview_text(p.text())
    styles = [str(span.style) for span in rendered.spans]
    assert "bold white" in styles and "dim" in styles, styles
    assert rendered.plain.splitlines() == list(p.lines())

    print("openx/ui/_tool_preview.py OK ✓")
