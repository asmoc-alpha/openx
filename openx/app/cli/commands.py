"""Slash-command registry for the interactive REPL.

Each command handler is an async function that receives
``(agent, console, args)`` and returns ``True`` to continue the
REPL or ``False`` to exit.

Usage::

    from .commands import handle_slash_command

    result = await handle_slash_command("help", agent, console, [])
    if result is False:
        break  # exit REPL
    if result is True:
        continue  # command handled, show next prompt
    # None → not a command, process as agent query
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
import re
from pathlib import Path
from typing import TYPE_CHECKING, Awaitable, Callable, Optional

from ...ui._components.dialogs import TuiInputNeeded

if TYPE_CHECKING:
    from ...agent import OpenXAgent
    from ...ui.console import Console

# ── registry ────────────────────────────────────────────────────

_commands: dict[str, Callable[..., Awaitable[bool]]] = {}
_aliases: dict[str, str] = {}  # alias → canonical name
_descriptions: dict[str, str] = {}

# 动态 skill 命令（`/<skill-name>`）：skill 装载/安装/移除时同步填充。
# 单列一张表而非直接写 _commands——内置命令恒优先，用户/模型产出的 skill
# 名绝不能覆盖内置（如名为 help 的 skill 不得劫持 /help）。
_skill_commands: dict[str, Callable[..., Awaitable[bool]]] = {}
_skill_descriptions: dict[str, str] = {}


def register_skill_command(name: str, description: str, handler) -> None:
    """注册一个 ``/<name>`` 动态 skill 命令（已存在则覆盖）。"""
    _skill_commands[name] = handler
    _skill_descriptions[name] = description


def unregister_skill_command(name: str) -> None:
    """注销一个动态 skill 命令（幂等）。"""
    _skill_commands.pop(name, None)
    _skill_descriptions.pop(name, None)


def clear_skill_commands() -> None:
    """清空所有动态 skill 命令（skills 全量重载前调用）。"""
    _skill_commands.clear()
    _skill_descriptions.clear()


def register(
    name: str,
    description: str = "",
    aliases: list[str] | None = None,
):
    """Decorator: register a slash-command handler.

    The decorated function should be ``async def handler(agent, console,
    args) -> bool`` where *args* is ``list[str]`` (command arguments,
    may be empty).  Return ``True`` to continue the REPL, ``False`` to
    exit.
    """

    def decorator(func):
        _commands[name] = func
        _descriptions[name] = description
        if aliases:
            for a in aliases:
                _aliases[a] = name
        return func

    return decorator


def _plugin_commands():
    """插件命令注册表（只读视图；K3a 取用通道收敛后由消费方直查）。"""
    from ...kernel import get_kernel

    return get_kernel().registry("commands")


def find_handler(name: str) -> Optional[Callable[..., Awaitable[bool]]]:
    """Return the handler for *name*, or ``None``.

    内置优先；未命中才查插件命令注册表（主名 -> 别名）。
    """
    if name in _commands:
        return _commands[name]
    canonical = _aliases.get(name)
    if canonical:
        return _commands.get(canonical)
    if name in _skill_commands:
        return _skill_commands[name]
    registry = _plugin_commands()
    if registry is None:
        return None
    entry = registry.get(name)
    if entry is not None:
        return entry.value.handler
    for e in registry.entries():
        if name in e.value.aliases:
            return e.value.handler
    return None


def all_descriptions() -> dict[str, str]:
    """Return ``{name: description}`` for every registered command."""
    desc = dict(_descriptions)
    for name, text in _skill_descriptions.items():
        if name not in _commands and name not in _aliases:
            desc[name] = text  # 内置优先；skill 次于内置、先于插件
    registry = _plugin_commands()
    if registry is not None:
        # 插件命令并入帮助；内置名优先（setdefault 不覆盖）。
        for e in registry.entries():
            desc.setdefault(e.name, e.value.description)
    return desc


def menu_entries() -> list[tuple[str, str, list[str]]]:
    """斜杠命令补全菜单数据：``[(name, description, aliases)]``（按名排序）。

    输入框键入 ``/`` 时的候选列表数据源（v0.4.2）。别名按规范名归组，
    补全匹配同时命中主名与别名（菜单仅展示主名 + 别名提示）。
    插件命令追加其后（微内核 P1）；与内置重名时内置优先并记警告。
    """
    by_canonical: dict[str, list[str]] = {}
    for alias, canonical in _aliases.items():
        by_canonical.setdefault(canonical, []).append(alias)
    entries = [
        (name, _descriptions.get(name, ""), sorted(by_canonical.get(name, [])))
        for name in sorted(_commands)
    ]
    # 动态 skill 命令（`/<skill-name>`）并入补全菜单；内置/别名同名跳过。
    for name in sorted(_skill_commands):
        if name in _commands or name in _aliases:
            continue
        entries.append((name, _skill_descriptions.get(name, ""), []))
    registry = _plugin_commands()
    if registry is not None:
        for e in registry.entries():
            if e.name in _commands or e.name in _aliases:
                # 内置优先跳过；记警告（inventory 投影据此展示）
                registry.note_conflict(e.name, e.name)
                continue
            entries.append((e.name, e.value.description, sorted(e.value.aliases)))
    return entries


async def handle_slash_command(
    cmd_name: str,
    agent: "OpenXAgent",
    console: "Console",
    args: list[str],
) -> Optional[bool]:
    """Dispatch *cmd_name* to its handler.

    Returns:
        ``True``  — command handled, continue REPL
        ``False`` — command requested exit
        ``None``  — unknown command
    """
    handler = find_handler(cmd_name)
    if handler is None:
        return None
    try:
        return await handler(agent, console, args)
    except TuiInputNeeded as e:
        # 全屏 TUI 下撞到尚未迁移的同步交互菜单（选择器 / 自由输入框）：
        # 命令作废、会话继续。**不能让异常穿出去**——它在 REPL 主循环里
        # 会杀掉整个会话（连同 Textual 界面）。
        console.print_warning(str(e))
        return True


# ── command handlers ────────────────────────────────────────────


@register("quit", description="Exit OpenX", aliases=["exit", "q"])
async def _cmd_quit(agent, console, args):
    console.print_goodbye(agent.session_token_usage())
    return False


@register("help", description="Show all available commands")
async def _cmd_help(agent, console, args):
    console.print_help()
    return True


@register("plugins", description="List loaded plugins and their contributions")
async def _cmd_plugins(agent, console, args):
    """微内核 inventory 面板：阶段/贡献/警告，只读投影。"""
    from ...kernel import get_kernel

    kernel = get_kernel()
    kernel.ensure_loaded(str(agent.workspace))
    console.print_plugins(kernel.inventory())
    return True


@register(
    "ledger",
    description="Show the global decision ledger (cross-session) + integrity check",
)
async def _cmd_ledger(agent, console, args):
    """全局账本面板（K5，§3.2）：决策事件族 + 哈希链校验。

    决策（晋升 / 回滚 / 退场 / 棘轮收紧）是跨会话事实，落
    ``~/.openx/ledger.jsonl``——本命令是它的读面，兼作 §3.4 的校验工具。
    """
    from ...kernel.global_ledger import GlobalLedgerStore

    store = GlobalLedgerStore()
    events = store.recent(limit=20)
    if not events:
        console.print_info(
            "No decisions recorded yet.\n"
            "[dim]Promoting a plugin (/plugins) records the first one.[/dim]"
        )
        return True

    console.raw.print("\n[bold]Global Ledger[/bold]  "
                      "[dim](~/.openx/ledger.jsonl · cross-session decisions)[/dim]\n")
    for ev in events:
        kind = ev.get("type", "?")
        target = ev.get("plugin") or ""
        seq = ev.get("seq", "")
        session = ev.get("session") or ""
        style = {
            "plugin_promoted": "green",
            "plugin_rolled_back": "yellow",
            "scaffold_retired": "cyan",
            "scaffold_restored": "cyan",
            "ratchet_tightened": "red",
        }.get(kind, "white")
        parts = [f"[{style}]{kind}[/{style}]"]
        if target:
            parts.append(f"[bold]{target}[/bold]")
        tail = f"[dim]#{seq}"
        if session:
            tail += f" · {session[:8]}"
        parts.append(tail + "[/dim]")
        console.raw.print("  • " + "  ".join(parts))

    broken = store.verify()
    console.raw.print()
    if broken:
        console.print_warning(
            f"⚠ hash chain broken at seq {', '.join(str(s) for s in broken)} "
            "— ledger may have been edited"
        )
    else:
        console.print_success(f"✓ chain intact ({len(store.read_all())} decisions)")
    return True


@register(
    "trust",
    description="Trust this workspace's project plugins and reload them (S1a)",
)
async def _cmd_trust(agent, console, args):
    """信任当前工作区（S1a boot 信任门的 serve/headless 侧出口）。

    交互 CLI 的信任屏在启动时已经问过（main.py），这里主要服务 serve：
    项目目录未信任时其插件不装载（fail-closed），用户敲 /trust 显式授权
    ——信任态进组合键，下一轮 ensure_loaded 自动装载项目插件。
    """
    from ...config import OpenXConfig
    from ...kernel import get_kernel

    ws = str(Path(str(agent.workspace)).resolve())
    if OpenXConfig.is_trusted(ws):
        console.print_info("This workspace is already trusted.")
        return True
    OpenXConfig.add_trusted_dir(ws)
    kernel = get_kernel()
    kernel.ensure_loaded(str(agent.workspace))
    if agent is not None:
        agent._rebuild_tools()
    console.print_success(f"✓ Workspace trusted: {ws}")
    return True


@register(
    "plugin",
    description="Plugin tools: install <git-url> | new <name> | reload <name> | test <name>",
)
async def _cmd_plugin(agent, console, args):
    """插件工具族（S2d/S3）——install / new / reload / test。

    - ``/plugin install <git-url>``：克隆第三方插件（S2d，见下）；
    - ``/plugin new <name>``：生成可装载的最小插件骨架（S3a）——落
      项目插件目录，改掉 TODO 即是您的第一个插件；
    - ``/plugin reload <name>``：显式重载（S3b 开发循环）——session 插件
      卸了重装，boot 插件原地刷新（scope 保持）；
    - ``/plugin test <name>``：在 admission 沙箱里重跑 self_test（S3c），
      输出 PASS/FAIL + 插件自己的 print。另见
      ``OPENX_PLUGIN_AUTORELOAD=1``（文件改动自动重组，默认关）；
    - ``/plugin config <name> [json]``：查看/设置插件配置（S5a）——manifest
      ``config`` schema 校验，写 ``plugins.config.<id>``，下一轮重组生效；
      传 ``reset`` 清空。
    """
    sub = args[0].lower() if args else ""
    if sub == "install":
        return await _plugin_install(agent, console, args[1:])
    if sub == "new":
        return await _plugin_new(agent, console, args[1:])
    if sub == "reload":
        return await _plugin_reload(agent, console, args[1:])
    if sub == "test":
        return await _plugin_test(agent, console, args[1:])
    if sub == "config":
        return _plugin_config(agent, console, args[1:])
    console.print_warning("usage: /plugin install <git-url> | new <name> "
                          "| reload <name> | test <name> "
                          "| config <name> [json|reset]")
    return True


def _plugin_config(agent, console, args) -> bool:
    """/plugin config：查看（schema + 当前值）/ 设置（校验 + 落盘）。"""
    import json as _json

    from ...config import OpenXConfig
    from ...kernel import get_kernel
    from ...kernel.assembly.manifest import config_schema_of
    from ...kernel.assembly.plugin_config import validate_config

    if not args:
        console.print_warning("usage: /plugin config <name> [json|reset]")
        return True
    name = args[0]
    kernel = get_kernel()
    kernel.ensure_loaded(str(agent.workspace))
    schema = ((kernel.plugin_help(name) or {}).get("manifest") or {}).get("config")
    if schema is None:
        # 未装载/未知名时也允许按发现路径找 manifest（配置可先于装载）
        schema = None
    if len(args) == 1:
        current = OpenXConfig.load_plugin_config(name)
        console.raw.print(f"[bold]{name}[/bold] config")
        if schema:
            from rich.markup import escape

            console.raw.print(escape(_json.dumps(schema, ensure_ascii=False, indent=2)))
        else:
            console.raw.print("  [dim](no schema declared)[/dim]")
        console.raw.print("  current: "
                          + _json.dumps(current, ensure_ascii=False))
        return True

    raw = args[1]
    if raw.lower() == "reset":
        OpenXConfig.save_plugin_config(name, {})
        kernel._force_reload()
        console.print_success(f"✓ config reset for {name}")
        return True
    try:
        config = _json.loads(raw)
    except _json.JSONDecodeError as exc:
        console.print_warning(f"invalid JSON: {exc}")
        return True
    if not isinstance(config, dict):
        console.print_warning("config must be a JSON object")
        return True
    if schema:
        problems = validate_config(config, schema, plugin=name)
        if problems:
            for p in problems:
                console.print_warning(p)
            return True
    OpenXConfig.save_plugin_config(name, config)
    kernel._force_reload()  # 配置段在组合键里：显式触发，立即生效
    console.print_success(f"✓ config saved for {name} (reload applied)")
    return True


async def _plugin_new(agent, console, args) -> bool:
    """/plugin new：脚手架 → 项目插件目录（重名拒）→ 指引下一步。"""
    from ...kernel.assembly.loader import (
        project_plugins_dir,
        user_plugins_dir,
    )
    from ...tools.plugin_scaffold import normalize_plugin_name, scaffold_source

    if not args:
        console.print_warning("usage: /plugin new <name> [type]")
        return True
    name = normalize_plugin_name(args[0])
    ptype = args[1] if len(args) > 1 else "capability.tool"
    for base in (project_plugins_dir(str(agent.workspace)), user_plugins_dir()):
        for candidate in (base / f"{name}.py", base / name / "plugin.py"):
            if candidate.exists():
                console.print_warning(f"plugin already exists: {candidate}")
                return True
    dest = project_plugins_dir(str(agent.workspace)) / f"{name}.py"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(scaffold_source(name, ptype), encoding="utf-8")
    console.print_success(
        f"✓ scaffolded {dest}\n"
        "  next: edit the TODOs, then /plugin test "
        f"{name} and /plugin reload {name} (or restart to boot-load it)\n"
        "  docs: docs/subsystems/plugins.md"
    )
    return True


def _locate_plugin_source(workspace: str, name: str):
    """按名定位插件入口文件（目录插件的 plugin.py 或单文件 .py）。"""
    from ...kernel.assembly.loader import project_plugins_dir, user_plugins_dir

    for base in (project_plugins_dir(workspace), user_plugins_dir()):
        for candidate in (base / name / "plugin.py", base / f"{name}.py"):
            if candidate.is_file():
                return candidate
    return None


async def _plugin_reload(agent, console, args) -> bool:
    """/plugin reload：kernel.reload_plugin + 工具重建。"""
    from ...kernel import get_kernel

    if not args:
        console.print_warning("usage: /plugin reload <name>")
        return True
    name = args[0]
    kernel = get_kernel()
    kernel.ensure_loaded(str(agent.workspace))
    ok, msg = kernel.reload_plugin(name)
    if ok:
        if agent is not None:
            agent._rebuild_tools()
        console.print_success(f"✓ {msg}")
    else:
        console.print_warning(msg)
    return True


async def _plugin_test(agent, console, args) -> bool:
    """/plugin test：admission 沙箱里重跑 self_test（主进程零执行）。"""
    from ...kernel.sandbox.admission import run_admission

    if not args:
        console.print_warning("usage: /plugin test <name>")
        return True
    path = _locate_plugin_source(str(agent.workspace), args[0])
    if path is None:
        console.print_warning(f"plugin source not found: {args[0]}")
        return True
    console.print_info(f"running self_test in admission sandbox: {path}")
    verdict = await asyncio.to_thread(run_admission, path)
    if verdict.ok:
        console.print_success(f"PASS: {args[0]}")
    else:
        console.print_warning(f"FAIL: {args[0]} — {verdict.error}")
    if verdict.output:
        from rich.markup import escape

        console.raw.print(escape(verdict.output))
    return True


async def _plugin_install(agent, console, args) -> bool:
    """install 执行体：clone → 定位 → 沙箱过闸 → 拷入 → 会话装载。"""
    import shutil
    import tempfile

    from ...kernel import get_kernel
    from ...kernel.assembly.loader import user_plugins_dir
    from ...kernel.sandbox.admission import run_admission

    if not args:
        console.print_warning("usage: /plugin install <git-url>")
        return True
    url = args[0]
    # file:// = 本地路径克隆（气隙/自托管场景合法；沙箱门照过）
    if not (url.startswith("https://") or url.startswith("git@")
            or url.startswith("file://")):
        console.print_warning(f"only https://, git@ or file:// URLs are supported: {url}")
        return True
    repo_name = url.rstrip("/").split("/")[-1].removesuffix(".git")
    if not repo_name or not re.fullmatch(r"[A-Za-z0-9._-]+", repo_name):
        console.print_warning(f"cannot derive a plugin name from: {url}")
        return True
    target = user_plugins_dir() / repo_name

    # ASK：装第三方代码是高影响动作；无人可问 = 拒绝（fail-closed）
    ask = getattr(console, "ask_permission", None)
    if ask is None:
        console.print_warning("no approver available; install refused (fail-closed)")
        return True
    approved, _ = await ask(
        f"plugin install: {repo_name}",
        f"Clone and admit third-party plugin code from {url}",
        can_remember=False,
    )
    if not approved:
        console.print_info("Install cancelled.")
        return True
    if target.exists():
        console.print_warning(f"plugin already exists: {target}")
        return True

    tmp = Path(tempfile.mkdtemp(prefix="openx-plugin-install-"))
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", "clone", "--depth", "1", url, str(tmp / repo_name),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)
        if proc.returncode != 0:
            console.print_warning(
                f"git clone failed: {stderr.decode('utf-8', 'replace').strip()[:300]}"
            )
            return True

        src_root = tmp / repo_name
        entry = src_root / "plugin.py"
        if entry.is_file():
            plugin_root = src_root          # 目录插件（数据资产同目录）
        else:
            py_files = [p for p in sorted(src_root.glob("*.py"))
                        if not p.name.startswith("_")]
            sub_dirs = [d / "plugin.py" for d in sorted(src_root.iterdir())
                        if d.is_dir() and (d / "plugin.py").is_file()]
            if sub_dirs:
                plugin_root, entry = sub_dirs[0].parent, sub_dirs[0]
            elif py_files:
                plugin_root, entry = None, py_files[0]  # 单文件仓库
            else:
                console.print_warning(
                    "no plugin entry found (expect plugin.py or a top-level .py)"
                )
                return True

        # admission 沙箱门（S1b）：过不了就不落盘——clone 的代码一步都
        # 不在主进程执行过。
        verdict = await asyncio.to_thread(run_admission, entry)
        if not verdict.ok:
            console.print_warning(f"admission failed: {verdict.error}")
            return True

        # 拷入：目录插件整根（剥 .git）；单文件仓库落成 <name>.py。
        # 目的地恒为 target（此前 target/<name> 嵌套会把入口埋两层深）。
        if plugin_root is not None:
            shutil.copytree(
                plugin_root, target,
                ignore=shutil.ignore_patterns(".git"),
            )
            load_path = target / "plugin.py"
        else:
            target = user_plugins_dir() / f"{repo_name}.py"
            shutil.copy2(entry, target)
            load_path = target
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    plugin_id = repo_name
    kernel = get_kernel()
    ok, msg = kernel.load_plugin(plugin_id, path=load_path)
    if not ok:
        console.print_warning(f"cloned but failed to load: {msg}")
        return True
    if agent is not None:
        agent._rebuild_tools()
    decl = (kernel.plugin_help(plugin_id) or {}).get("manifest") or {}
    console.print_success(
        f"✓ installed {plugin_id} → {load_path}\n"
        f"  summary: {decl.get('summary', '')}  permissions: "
        f"{decl.get('permissions') or '(none — tools capped to ASK)'}"
    )
    return True


@register(
    "scaffolds",
    description="List scaffolds; run the eval gate, retire or restore one (E1/E4)",
)
async def _cmd_scaffolds(agent, console, args):
    """脚手架面板（E1 声明 / E4 退场）：列声明、评测门、退场、回挂。

    - 无参：列全部脚手架（含已退场的）及其 compensates / exit_when / eval_set；
    - ``/scaffolds eval <name> [--retire] [--tolerance <n>] [--json]``：
      **评测门执行器**（E4 第①步）——把 ``scaffold.eval_set`` 的每个任务在
      带/摘两侧各跑一遍（无头子代理，真实模型调用），``compare_success``
      出裁决。``--retire``：裁决为准许时顺手退场（``scaffold_retired`` 带
      本次证据上全局账本）——**命令调用即授权**（真实模型开销），人终审
      仍在这一步；裁决为保持时不摘。``--tolerance``：允许的最大掉点
      （缺省 0.0 = 严格不掉点）；``--json``：证据 payload 原样输出；
    - ``/scaffolds retire <name>``：用户确认退场——``scaffold_retired`` 上全局
      账本 + 组合跳过（但代码与注册仍在，可回挂）；仅对带 scaffold 声明的
      插件合法；
    - ``/scaffolds restore <name>``：回挂——``scaffold_restored`` + 重新装载。

    摘除须用户确认（自演进详设 §5.1）：退场是组合层动作，模型不直接持有该
    工具；评测门的执行与"带证据退场"都由用户显式敲命令发起。
    """
    from rich.markup import escape

    from ...kernel import get_kernel

    kernel = get_kernel()
    kernel.ensure_loaded(str(agent.workspace))

    sub = args[0].lower() if args else ""
    if sub == "eval":
        return await _scaffolds_eval(agent, console, kernel, args[1:])
    if sub in ("retire", "restore"):
        if len(args) < 2:
            console.print_warning(f"usage: /scaffolds {sub} <name>")
            return True
        name = args[1]
        if sub == "retire":
            ok, message = kernel.retire_scaffold(name)
        else:
            ok, message = kernel.restore_scaffold(name)
        if ok:
            if agent is not None:
                agent._rebuild_tools()  # 组合变更 -> 工具下一轮生效
            console.print_success(f"✓ {message}")
        else:
            console.print_warning(message)
        return True

    rows = [r for r in kernel.list_plugins() if r.get("scaffold")]
    if not rows:
        console.print_info(
            "No scaffolds declared.\n"
            "[dim]A scaffold declares a `scaffold` block in __openx_meta__ "
            "(compensates / exit_when).[/dim]"
        )
        return True
    console.raw.print("\n[bold]Scaffolds[/bold]  "
                      "[dim](E1 declarations · E4 retirement)[/dim]\n")
    for r in rows:
        decl = (kernel.plugin_help(r["id"]) or {}).get("scaffold") or {}
        retired = bool(r.get("retired"))
        status = "retired" if retired else r.get("phase", "?")
        color = "cyan" if retired else "white"
        console.raw.print(
            f"  • [{color}]{escape(str(r['id']))}[/{color}] "
            f"[dim]({escape(str(status))})[/dim]"
        )
        for label, key in (("compensates", "compensates"),
                           ("exit when", "exit_when"),
                           ("eval set", "eval_set"),
                           ("fallback", "fallback")):
            if decl.get(key):
                console.raw.print(
                    f"      [dim]{label}: {escape(str(decl[key]))}[/dim]"
                )
    return True


async def _scaffolds_eval(agent, console, kernel, args) -> bool:
    """/scaffolds eval 的执行体：评测门（带 vs 摘两侧实测）→ 报告 / 顺手退场。"""
    from rich.markup import escape

    from ...services.eval_runner import (
        EvalSetError,
        evaluate_scaffold,
        load_eval_set,
        render_text,
        resolve_eval_set_path,
    )
    from ...services.retirement_gate import DEFAULT_TOLERANCE

    if not args:
        console.print_warning(
            "usage: /scaffolds eval <name> [--retire] [--tolerance <n>] [--json]"
        )
        return True
    name = args[0]
    do_retire = as_json = False
    tolerance = DEFAULT_TOLERANCE
    for flag in args[1:]:
        if flag == "--retire":
            do_retire = True
        elif flag == "--json":
            as_json = True
        elif flag.startswith("--tolerance="):
            try:
                tolerance = float(flag.split("=", 1)[1])
            except ValueError:
                console.print_warning(f"bad tolerance: {flag}")
                return True
        else:
            console.print_warning(f"unknown flag: {flag}")
            return True

    decl = (kernel.plugin_help(name) or {}).get("scaffold") or {}
    raw = decl.get("eval_set") or ""
    if not raw:
        console.print_warning(
            f"{name} declares no eval_set; add one to the scaffold block first"
        )
        return True
    try:
        tasks = load_eval_set(resolve_eval_set_path(str(agent.workspace), raw))
        # 任务数先亮出来：评测是真实模型调用（任务数 × 2 次代理回合），
        # 命令调用即授权——但开销要看得见。
        console.print_info(
            f"eval gate: {name} — {len(tasks)} task(s) x 2 sides "
            f"(real model runs; tolerance {tolerance})"
        )
        report = await evaluate_scaffold(
            agent, kernel, name, tasks, tolerance=tolerance, eval_set=raw
        )
    except (EvalSetError, ValueError) as exc:  # 任务集形状 / 前置守卫
        console.print_warning(f"eval gate failed: {exc}")
        return True

    if as_json:
        console.raw.print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        console.raw.print(escape(render_text(report)))

    if do_retire:
        if report["gate"]["verdict"] == "retire":
            ok, message = kernel.retire_scaffold(name, evidence=report)
            if ok:
                if agent is not None:
                    agent._rebuild_tools()  # 组合变更 -> 工具下一轮生效
                console.print_success(f"✓ {message}")
            else:
                console.print_warning(message)
        else:
            console.print_warning(
                "gate says keep (drop exceeds tolerance) — not retiring"
            )
    return True


@register(
    "gaps",
    description="Offline gap report: cluster failure modes from recent sessions (E3)",
)
async def _cmd_gaps(agent, console, args):
    """缺口报告（E3 缺口感知）：读最近会话账本 → 失败模式聚类 → 人读报告。

    - 无参：打印人读报告（工具错误 / 权限摩擦 / 反复被拒 / 绕路）；
    - ``/gaps context``：打印**上下文片段**（可并入系统提示回喂下次会话）；
    - ``/gaps json``：打印结构化报告（``openx-gap-report/v1``）。

    离线、只读、无审批——报告是**证据不是审批**（人据 §4.3 决定是否沉淀规则 /
    生成插件 / 调整装配）。只读本工作区会话；绝不建项目 ``.openx``。
    """
    from rich.markup import escape

    from ...services.gap_report import (
        MAX_SESSIONS,
        analyze_workspace,
        as_context_fragment,
        render_text,
    )

    report = analyze_workspace(str(agent.workspace), limit=MAX_SESSIONS)
    mode = args[0].lower() if args else ""
    if mode == "json":
        console.raw.print(json.dumps(report, ensure_ascii=False, indent=2))
    elif mode == "context":
        fragment = as_context_fragment(report)
        if fragment:
            console.raw.print(escape(fragment))
        else:
            console.print_info("No gaps detected in recent sessions.")
    else:
        console.raw.print(escape(render_text(report)))
    return True


@register(
    "assembly",
    description="Offline assembly report: what's loaded vs actually used (E5)",
)
async def _cmd_assembly(agent, console, args):
    """装配报告（E5 装配策略学习）：当前组合 × 近期用量 → 配对命中率。

    - 无参：人读报告（使用频率序 / 装了却未用的插件 / 最常用工具）；
    - ``/assembly suggestions``：改 overlay 的**建议**（人终审，§4.3）；
    - ``/assembly json``：结构化报告（``openx-assembly-report/v1``）。

    离线、只读：读当前组合（``kernel.list_plugins``）+ 最近会话账本的工具调用。
    **只出证据不产动作**——建议永远只是候选，绝不自动改组合。
    """
    from rich.markup import escape

    from ...kernel import get_kernel
    from ...services.assembly_report import (
        MAX_SESSIONS,
        build_workspace_report,
        render_text,
        suggestions,
    )

    kernel = get_kernel()
    kernel.ensure_loaded(str(agent.workspace))
    report = build_workspace_report(
        str(agent.workspace), kernel.list_plugins(), limit=MAX_SESSIONS
    )
    mode = args[0].lower() if args else ""
    if mode == "json":
        console.raw.print(json.dumps(report, ensure_ascii=False, indent=2))
    elif mode == "suggestions":
        for line in suggestions(report):
            console.raw.print(f"• {escape(line)}")
    else:
        console.raw.print(escape(render_text(report)))
    return True


@register(
    "composition",
    description="Show the resolved composition (profile × overlay → bundle) (P6)",
)
async def _cmd_composition(agent, console, args):
    """组合面板（P6）：模型档案 × overlay → 应载清单 / 跳过明细。

    - 无参：人读面板（应载清单 + 跳过项及原因 + 档案/overlay 操作）；
    - ``/composition json``：结构化摘要（``composition_summary``）。

    只读投影：读内核最近一次组合决议（``kernel.composition_summary``）。
    改组合走 overlay 文件（``~/.openx/openx.json`` / ``<ws>/.openx/openx.json``）
    或 ``/scaffolds`` / ``promote_plugin``，本命令不改任何东西。
    """
    from rich.markup import escape

    from ...kernel import get_kernel

    kernel = get_kernel()
    kernel.ensure_loaded(str(agent.workspace))
    summary = kernel.composition_summary()
    if args and args[0].lower() == "json":
        console.raw.print(json.dumps(summary, ensure_ascii=False, indent=2))
        return True

    if not summary.get("loaded"):
        console.print_info("Composition not resolved yet.")
        return True

    profile = summary.get("profile") or "(none)"
    console.raw.print(
        "\n[bold]Composition[/bold]  "
        f"[dim](model profile: {escape(str(profile))})[/dim]\n"
    )
    console.raw.print("[bold]Load[/bold] ("
                      f"{len(summary.get('load', []))} plugin(s) in bundle)")
    for pid in summary.get("load", []):
        console.raw.print(f"  [green]✓[/green] {escape(str(pid))}")

    skipped = {}
    skipped.update(summary.get("retired") or {})
    skipped.update(summary.get("disabled") or {})
    if skipped:
        console.raw.print("\n[bold]Skip[/bold]")
        for pid in sorted(skipped):
            console.raw.print(
                f"  [yellow]·[/yellow] {escape(str(pid))} "
                f"[dim]({escape(str(skipped[pid]))})[/dim]"
            )

    overlay = summary.get("overlay") or {}
    for source in ("user", "project"):
        ops = overlay.get(source) or {}
        if ops:
            rendered = ", ".join(f"{k}={len(v)}" for k, v in sorted(ops.items()))
            console.raw.print(f"\n[dim]overlay[{source}]: {escape(rendered)}[/dim]")
    return True


@register(
    "distill",
    description="Distill candidate experiences from recent sessions into memory (E6)",
)
async def _cmd_distill(agent, console, args):
    """经验提炼（E6 经验沉淀闭环）：会话账本 → 候选经验 → 记忆写入 / 召回回账。

    - 无参：候选经验（workflow / debug_pattern / project_fact）人读列表；
    - ``/distill json``：结构化报告（``openx-distill-report/v1``）；
    - ``/distill save``：把候选落进 coding memory（``source="distill"``，可按来源
      批量回滚）——**命令调用即授权**（人审）；
    - ``/distill recall``：召回回账（哪条记忆被组提示召回了多少次）。

    离线、只读会话账本；只有 ``save`` 写记忆（且写入 home，不碰项目）。
    """
    from rich.markup import escape

    from ...services.distill import (
        MAX_SESSIONS,
        distill_workspace,
        recall_report_workspace,
        render_recall,
        render_text,
        save_candidates,
    )

    mode = args[0].lower() if args else ""
    if mode == "recall":
        report = recall_report_workspace(str(agent.workspace), limit=MAX_SESSIONS)
        console.raw.print(escape(render_recall(report)))
        return True

    report = distill_workspace(str(agent.workspace), limit=MAX_SESSIONS)
    if mode == "json":
        console.raw.print(json.dumps(report, ensure_ascii=False, indent=2))
    elif mode == "save":
        candidates = report.get("candidates") or []
        if not candidates:
            console.print_info("No candidate experiences to save.")
            return True
        saved = save_candidates(agent.coding_memory, candidates, scope="project")
        console.print_success(
            f"Saved {len(saved)} memory entr{'y' if len(saved) == 1 else 'ies'} "
            "from recent sessions (source=distill)."
        )
    else:
        console.raw.print(escape(render_text(report)))
    return True


@register(
    "export-eval",
    description="Export session trajectories (with cost fields) to an eval JSONL",
)
async def _cmd_export_eval(agent, console, args):
    """轨迹导出（P-E）：会话账本 -> eval 评测 JSONL（退场评测门的输入）。

    导出**当前工作区**全部会话为一行一会话的 JSONL：每回合含用户输入、助手
    输出、调用的工具名与成本字段（token / 时长）。可选参数指定输出路径；
    缺省落 ``~/.openx/eval-export.jsonl``（运行时数据进 home，绝不建项目
    ``.openx``）。只读，无审批。
    """
    from ...services.eval_export import export_workspace

    out = Path(args[0]).expanduser() if args else None
    try:
        path, count = export_workspace(str(agent.workspace), out_path=out)
    except OSError as exc:
        console.print_warning(f"export failed: {exc}")
        return True
    if count:
        console.print_success(f"✓ exported {count} session(s) → {path}")
    else:
        console.print_info("No sessions with recorded turns to export.")
    return True


@register("clear", description="Clear screen and conversation history")
async def _cmd_clear(agent, console, args):
    agent.clear_history()
    # 清上下文重开 = 会话阶段事件 SessionStart(source=clear)——与 serve
    # 新建对话同源（通知型，失败静默）
    from ...kernel.audit.hooks import build_sessionstart_payload

    await agent._fire_hook("SessionStart", build_sessionstart_payload(
        "clear",
        workspace=agent.hooks.workspace,
        session_id=agent.hooks.session_id,
    ))
    app = getattr(console, "_tui", None)
    if app is not None:
        # 全屏 TUI：清屏 = 移除转录的全部 widget（raw.clear 在 TUI 下只落
        # 进 sink 的测量 StringIO，屏清不掉）；标题/状态行照常打印。
        app.clear_transcript()
        console.print_header(instructions_loaded=agent.instructions.has_any)
        console.print_status_line()
        return True
    console.raw.clear()
    console.print_header(instructions_loaded=agent.instructions.has_any)
    console.print_status_line()
    return True


@register("model", description="List model groups / switch active group / set a role model")
async def _cmd_model(agent, console, args):
    from ...config import OpenXConfig
    from ...model_groups import ROLE_KEYS, role_short

    # ── 组:角色 → 换该角色模型（交互输入新模型 id）────────────
    if args and ":" in args[0]:
        return await _cmd_set_role_model(agent, console, args[0])

    # ── 单参：是组 → 切组；否则设 active 组 main 模型（旧肌肉记忆）
    if args:
        name = args[0]
        groups_raw = OpenXConfig.load_model_groups_raw()
        if name in groups_raw:
            return _switch_group(agent, console, name)
        if not agent.set_role_model("main", name):
            console.print_error(
                f"'{name}' is not a configured group, and no model group is "
                "persisted to edit. Switch first with /model <group>."
            )
            return True
        console.print_success(f"Main model set to: {name}")
        return True

    # ── 无参：列出全部组与角色绑定 ────────────────────────────
    groups_raw = OpenXConfig.load_model_groups_raw()
    groups, active, _ = OpenXConfig.load_model_groups()
    if not groups_raw:
        console.print_info(
            "No model groups configured.\n\n"
            'Add groups under "modelGroups" in ~/.openx/settings.json, '
            "or use /config."
        )
        return True
    console.raw.print(
        "\n[bold]Model Groups[/bold]  [dim](~/.openx/settings.json)[/dim]\n"
    )
    for name, raw in groups_raw.items():
        g = groups.get(name)
        kind = (g.kind if g else None) or raw.get("kind") or "openai-compat"
        mark = "  [green]← active[/green]" if name == active else ""
        console.raw.print(
            f"  [bold cyan]{name}[/bold cyan] [dim]({kind})[/dim]{mark}"
        )
        if g is None:
            continue
        for role_key in ROLE_KEYS:
            rb = g.roles.get(role_key)
            if rb is None:
                continue
            deco = ""
            if rb.api_base and rb.api_base != g.api_base:
                deco += f"  [dim][base {rb.api_base}][/dim]"
            if rb.api_key and rb.api_key != g.api_key:
                deco += "  [dim][own key][/dim]"
            console.raw.print(
                f"      [dim]{role_short(role_key)}[/dim] → {rb.model}{deco}"
            )
    console.raw.print(
        "\n[dim]Switch: /model <group>   ·   change a role model: "
        "/model <group>:<role>   (roles: main | exec | mini | modal)[/dim]"
    )
    return True


def _save_group_role_model(group_name: str, role_key: str, model: str) -> bool:
    """文件级写入某组某角色的 model（不改当前绑定；非 active 组编辑用）。"""
    from ...config import OpenXConfig

    raw = OpenXConfig.load_model_groups_raw()
    if group_name not in raw:
        return False
    group_raw = dict(raw.get(group_name) or {})
    # 保留既有简写/对象形态：原字符串简写仍写字符串，原对象/缺席写对象
    if isinstance(group_raw.get(role_key), str):
        group_raw[role_key] = model
    else:
        group_raw[role_key] = {"model": model}
    raw[group_name] = group_raw
    OpenXConfig.save_model_groups(raw)
    return True


def _switch_group(agent, console, name) -> Optional[bool]:
    """切到模型组 ``name``：切换绑定 + 持久化 activeGroup + 会话留痕。"""
    from ...config import OpenXConfig

    if not agent.switch_group(name):
        console.print_error(
            f"Cannot switch to group '{name}': unknown group, or its "
            "implementation is unavailable (missing SDK?)."
        )
        return True
    OpenXConfig.set_active_group(name)
    try:
        store = getattr(agent, "session_store", None)
        if store is not None:
            store.update_meta(group=name, model=agent.config.model)
    except Exception:
        pass
    console.print_success(
        f"Active model group set to: {name}  ({agent.config.model})"
    )
    return True


async def _cmd_set_role_model(agent, console, target: str) -> Optional[bool]:
    """``/model <组>:<角色>``：交互输入新模型 id 并持久化。"""
    from ...config import OpenXConfig
    from ...model_groups import canonical_role
    from ...ui._style import PROMPT_STYLE

    group_name, _, role_part = target.partition(":")
    role_key = canonical_role(role_part)
    if role_key is None:
        console.print_error(
            f"Unknown role '{role_part}'. Use main | exec | mini | modal."
        )
        return True
    groups_raw = OpenXConfig.load_model_groups_raw()
    if group_name not in groups_raw:
        console.print_error(f"Unknown group '{group_name}'.")
        return True
    cur = ""
    role_raw = (groups_raw.get(group_name) or {}).get(role_key)
    if isinstance(role_raw, str):
        cur = role_raw
    elif isinstance(role_raw, dict):
        cur = str(role_raw.get("model") or "")

    console.raw.print()
    default = f"[dim][{cur}][/dim] " if cur else ""
    value = (await console.ask_text_async(
        f"  [{PROMPT_STYLE}]New {role_key} model[/{PROMPT_STYLE}] {default}: "
    )).strip()
    if not value:
        console.print_info("Aborted.")
        return True

    if group_name == getattr(agent, "_group_name", ""):
        agent.set_role_model(role_key, value)
    elif not _save_group_role_model(group_name, role_key, value):
        console.print_error("Failed to persist the model change.")
        return True
    console.print_success(f"{group_name}:{role_part} model set to: {value}")
    return True


@register("workspace", description="Change workspace directory")
async def _cmd_workspace(agent, console, args):
    if not args:
        console.print_warning("Usage: /workspace <path>")
        return True
    new_ws = Path(args[0]).resolve()
    if not new_ws.exists():
        console.print_error(f"Directory not found: {args[0]}")
        return True
    agent.config.workspace = str(new_ws)
    agent.workspace = new_ws
    agent.tools = agent._build_tools()
    agent.tool_schemas = agent._compute_tool_schemas()
    agent.reload_instructions()
    console.print_success(f"Workspace set to: {new_ws}")
    try:
        new_info = await agent.explore_project()
        console._console.print()
        console.print_header(instructions_loaded=agent.instructions.has_any)
        console._console.print()
        console.print_project_overview(new_info)
        console._console.print()
        console.print_status_line()
    except Exception:
        pass
    return True


@register("auto-approve", description="Toggle auto-approve mode")
async def _cmd_auto_approve(agent, console, args):
    """切换 auto-approve。

    ON 时若当前处于 **manual 模式**，同步退到 auto：manual 的契约是逐项
    弹窗（Guard station ⑤ ``forced`` 压过 auto_approve）——只切开关不动
    模式，开关形同虚设（serve 默认 manual，正是"开了还在问"的来源）。
    OFF 不动模式：auto 模式下 ASK 级本就走正常询问流程。
    """
    agent.config.auto_approve = not agent.config.auto_approve
    agent.tool_executor.auto_approve = agent.config.auto_approve
    if agent.config.auto_approve and agent._mode == "manual":
        agent.set_mode("auto")
        console.print_info("Mode: manual → auto (manual forces per-call "
                           "prompts; auto-approve cannot apply there)")
    status = "ON" if agent.config.auto_approve else "OFF"
    console.print_info(f"Auto-approve: {status}")
    return True


_MODE_MESSAGES = {
    "manual": (
        "Mode: manual — read-only tools run free; every write/shell call "
        "asks for confirmation (stored rules, whitelist and -y are ignored). "
        "手动模式：只读工具免确认，写入/Shell 逐次询问。"
    ),
    "auto": (
        "Mode: auto — writes ask unless allowed by rules/whitelist/-y; "
        "dangerous commands (config.dangerous_commands) ALWAYS ask. "
        "自动模式：按规则/白名单/-y 免询问；高危命令始终弹窗。"
    ),
    "plan": (
        "Mode: plan — write tools are gated; the agent explores read-only, "
        "then presents its plan for approval via exit_plan_mode. "
        "计划模式：写入工具被禁用，探索完成后 agent 会提交计划供你审批。"
    ),
    "goal": (
        "Mode: goal — same permission flow as auto (dangerous commands still "
        "ask), but the work follows a three-phase protocol: clarify the "
        "contract → plan/execute → compare by re-running the verification "
        "commands. Three failed comparisons end the goal. "
        "目标模式：权限流同 auto；流程为「澄清契约 → 计划执行 → 跑验证命令比对」，"
        "三次不达标即失败。"
    ),
}


@register("mode", description="Show or switch permission mode (manual/auto/plan/goal)")
async def _cmd_mode(agent, console, args):
    if not args:
        console.print_info(
            f"Current mode: {agent.mode}. Usage: /mode [manual|auto|plan|goal] — "
            f"manual: confirm every write (startup default); "
            f"auto: normal permission flow, dangerous commands always ask; "
            f"plan: read-only + plan approval; "
            f"goal: pursue an objective to verifiable completion (start it with "
            f"/goal <objective>). 当前模式：{agent.mode}。"
        )
        return True
    target = args[0].strip().lower()
    if target not in _MODE_MESSAGES:
        console.print_warning(
            f"Unknown mode {args[0]!r} — choose from: manual, auto, plan, goal"
        )
        return True
    # goal 需要一个目标才能进入：/mode goal 单独用等于给用户一句空话
    if target == "goal":
        console.print_warning(
            "Goal mode needs an objective. Start it with: "
            "/goal <what must be true when done>   "
            "（goal 模式需要目标，请用 /goal <目标> 启动。）"
        )
        return True
    # set_mode 统一同步 executor 闸门 + schema 过滤 + 系统提示 + console 状态
    agent.set_mode(target)
    console.print_info(_MODE_MESSAGES[target])
    return True


_GOAL_OFF_WORDS = ("off", "stop", "cancel", "abort", "exit", "clear")


@register(
    "goal",
    description="Pursue an objective to verifiable completion (clarify → plan → compare)",
)
async def _cmd_goal(agent, console, args):
    """``/goal <objective>`` 开一条目标；``/goal`` 看状态；``/goal off`` 收口。

    三段式收敛协议见 ``openx/goal.py``：①目标澄清（用户确认契约）→
    ②计划制订/执行 → ③效果比对（真跑验证命令），未达标回到②，三次不过即
    失败。命令本身只负责开关与状态展示——推进由 agent 在三道闸门工具之间
    完成，用户既不必盯着，也无法用一句话绕过验收标准。
    """
    session = getattr(agent, "goal", None)
    first = args[0].strip().lower() if args else ""

    if first in _GOAL_OFF_WORDS:
        if session is None or not session.is_open:
            console.print_info(
                "No goal is running. Start one with /goal <objective>."
            )
            return True
        agent.end_goal("aborted", "stopped by the user")
        console.print_info(
            "Goal stopped — mode restored. 目标已中止，模式已还原。"
        )
        return True

    if not args:
        if session is None:
            console.print_info(
                "No goal yet. Usage: /goal <what must be true when done> — "
                "the agent then clarifies the contract with you, plans the "
                "steps, executes them, and finally RE-RUNS the verification "
                "commands to compare the result with the contract "
                "(3 failed comparisons = goal failed). "
                "用法：/goal <目标>；随后 agent 会先与你确认目标契约，再拆解执行，"
                "最后真跑验证命令比对效果；三次不达标即失败。"
            )
            return True
        console.print_info(f"Goal: {session.state}")
        for line in session.status_lines():
            console.print_info(f"  {line}")
        if session.is_open:
            console.print_info(
                "  /goal off stops it; the agent keeps advancing the phases on "
                "its own.  流程由 agent 自动推进；/goal off 可随时中止。"
            )
        return True

    objective = " ".join(args).strip()
    try:
        goal = agent.start_goal(objective)
    except ValueError as exc:
        console.print_warning(str(exc))
        return True
    console.print_info(
        f"Goal mode ON — objective: {goal.objective}\n"
        f"  ① 目标澄清：agent 会先问清最终效果，并用 goal_clarify 请你确认契约\n"
        f"  ② 计划制订：拆成可执行步骤写入 Plan 面板，然后逐步执行\n"
        f"  ③ 效果比对：goal_verify 真跑验证命令，未达标回到②（最多 3 次）\n"
        f"  退出：/goal off   ·   状态：/goal   ·   "
        f"无人值守请先 /auto-approve（危险命令仍会确认）"
    )
    return True


@register("explore", description="Show project overview")
async def _cmd_explore(agent, console, args):
    info = await agent.explore_project()
    console._console.print()
    console.print_project_overview(info)
    console._console.print()
    return True


@register("image", description="Load and analyze an image file")
async def _cmd_image(agent, console, args):
    if not args:
        console.print_warning("Usage: /image <path-to-image> [optional prompt]")
        return True
    from ...image import is_image_file, image_to_base64_url, display_image, get_image_metadata
    from ...services.streaming import StreamingService

    image_path = Path(args[0]).expanduser().resolve()
    if not image_path.is_file() or not is_image_file(image_path):
        console.print_error(f"Not a valid image: {args[0]}")
        return True

    meta = get_image_metadata(image_path)
    console.print_image_loaded(Path(image_path), meta)
    display_image(image_path)

    prompt = " ".join(args[1:]) if len(args) > 1 else ""
    if not prompt.strip():
        console.print_info("Type your question (or Enter for auto-describe):")
        try:
            raw = await console.print_user_prompt()
        except (KeyboardInterrupt, EOFError):
            return True
        # None = EOF（非 TTY stdin 已耗尽）：回 REPL 主循环统一退出，
        # 绝不把 None 当空串触发自动描述。None → return, let the REPL exit.
        if raw is None:
            return True
        prompt = raw.strip()
        if not prompt:
            prompt = "Describe this image."

    data_url = image_to_base64_url(image_path)
    user_content = agent.build_user_content(prompt, images=[data_url])
    display = StreamingService(
        console, agent.total_input_tokens,
        todos_provider=lambda: agent.todos,
        todos_stale=lambda: agent.todos_stale,
        fleet=agent.fleet,
        panels=getattr(agent, "ui_panels", None),
        tool_lookup=lambda name: agent.tools.get(name),
        # Plan 头行的计划标题：这轮请求就是那份计划在做的事
        request=prompt,
    )
    display.start()
    async for chunk in agent.stream_run(user_content):
        display.feed(chunk)
    display.done()
    return True


@register("clipboard", description="Paste and analyze a clipboard screenshot")
async def _cmd_clipboard(agent, console, args):
    from ...image import (
        check_clipboard_for_image,
        save_clipboard_image,
        display_image,
        image_to_base64_url,
    )
    from ...services.streaming import StreamingService

    png_data = check_clipboard_for_image()
    if png_data is None:
        console.print_warning("No image on clipboard. Copy an image first.")
        return True
    saved = save_clipboard_image()
    if not saved:
        console.print_error("Failed to save clipboard image.")
        return True
    console.print_success(f"Clipboard image saved: {saved.name}")
    display_image(saved)
    console.print_info("Type your question about this image (or press Enter to skip):")
    try:
        raw = await console.print_user_prompt()
    except (KeyboardInterrupt, EOFError):
        raw = ""
    question = (raw or "").strip()  # None (EOF) → 空串 → 自动描述 / empty → auto-describe
    if not question:
        question = "Describe this image."
    data_url = image_to_base64_url(saved)
    user_content = agent.build_user_content(question, images=[data_url])
    display = StreamingService(
        console, agent.total_input_tokens,
        todos_provider=lambda: agent.todos,
        todos_stale=lambda: agent.todos_stale,
        fleet=agent.fleet,
        panels=getattr(agent, "ui_panels", None),
        tool_lookup=lambda name: agent.tools.get(name),
        # Plan 头行的计划标题：这轮请求就是那份计划在做的事
        request=question,
    )
    display.start()
    async for chunk in agent.stream_run(user_content):
        display.feed(chunk)
    display.done()
    return True


@register("init", description="Create an OPENX.md instruction file")
async def _cmd_init(agent, console, args):
    from ...instructions import scaffold_openx_md

    try:
        path, existed = scaffold_openx_md(agent.workspace)
        if existed:
            console.print_warning(
                f"OPENX.md already exists at {path}. Use --force to overwrite."
            )
        else:
            console.print_success(f"Created {path}")
            agent.reload_instructions()
            console.print_info(
                "Instructions loaded. Use /instructions to view them."
            )
    except FileExistsError:
        console.print_warning(
            f"OPENX.md already exists in {agent.workspace}.\n"
            "Run /init --force to overwrite, or edit it directly."
        )
    except Exception as e:
        console.print_error(f"Failed to create OPENX.md: {e}")
    return True


@register(
    "instructions",
    description="Show loaded instruction files (OPENX.md / AGENT.md / AGENTS.md)",
)
async def _cmd_instructions(agent, console, args):
    registry = agent.instructions
    all_inst = registry.all_instructions
    if not all_inst:
        console.print_info(
            "No instruction files loaded.\n\n"
            "Create one with /init, or manually place an instruction file in:\n"
            f"  • {agent.workspace}/OPENX.md   (project-level)\n"
            f"  • {agent.workspace}/AGENT.md   (project-level, cross-tool standard)\n"
            f"  • {agent.workspace}/AGENTS.md  (project-level, cross-tool standard)\n"
            f"  • ~/.openx/OPENX.md            (global, applies everywhere)"
        )
    else:
        console.raw.print("\n[bold]Loaded Instructions[/bold]\n")
        for iset in all_inst:
            level_style = {
                "global": "blue",
                "project": "cyan",
                "subdir": "magenta",
            }.get(iset.level.value, "white")
            console.raw.print(
                f"[bold {level_style}]{iset.level.value.upper()}[/bold {level_style}] "
                f"[dim]{iset.path}[/dim] "
                f"([{level_style}]{len(iset.content)} chars[/{level_style}])"
            )
        console.raw.print()
    return True


@register("config", description="Show current configuration and edit model group / API settings")
async def _cmd_config(agent, console, args):
    from ...config import OpenXConfig
    from ...ui._helpers import mask_key
    from ...ui._style import PROMPT_STYLE
    c = agent.config
    # 凭据/端点不再在 config 上——展示与提示默认值都读解析后的 provider settings
    psettings = getattr(agent, "_provider_settings", {})

    def _active_group_name() -> str:
        return getattr(agent, "_group_name", "") or c.active_group or "(none)"

    def _show() -> None:
        from ...model_groups import ROLE_KEYS, role_short

        gname = _active_group_name()
        kind = agent._provider_settings.get("kind", "openai-compat") if hasattr(
            agent, "_provider_settings"
        ) else "openai-compat"
        console.raw.print(
            f"\n[bold]Configuration[/bold]\n\n"
            f"  Group:        [cyan]{gname}[/cyan] [dim]({kind})[/dim]\n"
            f"  Main model:   [cyan]{c.model}[/cyan]\n"
            f"  API Base:     [dim]{psettings.get('api_base', '')}[/dim]\n"
            f"  API Key:      [dim]{mask_key(psettings.get('api_key', '')) if psettings.get('api_key') else '(not set)'}[/dim]\n"
            f"  Workspace:    [dim]{c.workspace}[/dim]\n"
            f"  Auto-approve: [{'green' if c.auto_approve else 'red'}]{c.auto_approve}[/]\n"
            f"  Temperature:  {c.temperature}\n"
            f"  Max rounds:   {c.max_tool_rounds}\n"
            f"  Tools loaded: {len(agent.tools)}\n"
        )
        # 展示组内各角色绑定（exec/mini/modal；main 已在上面主模型行）
        roles_raw = _current_group_raw()
        if roles_raw:
            for rk in ROLE_KEYS:
                if rk == "openx-main-model":
                    continue
                short = role_short(rk)
                e = roles_raw.get(rk)
                if isinstance(e, str):
                    model, over = e, ""
                elif isinstance(e, dict):
                    model = str(e.get("model") or "")
                    tags = [t for t, k in (("key", "apiKey"), ("base", "apiBase"))
                            if e.get(k)]
                    over = f" [dim](own {'/'.join(tags)})[/dim]" if tags else ""
                else:
                    model, over = "(= main)", ""
                console.raw.print(f"  [dim]{short}:[/dim] {model}{over}")
            console.raw.print()

    def _current_group_raw() -> dict:
        """当前绑定组的原始 dict（未持久化/内存合成时返回 {}）。"""
        groups = OpenXConfig.load_model_groups_raw()
        return groups.get(_active_group_name(), {}) if _active_group_name() in groups else {}

    def _edit_active_group(api_base: bool, value: str) -> bool:
        """改当前组共享 apiBase/apiKey；成功后重建客户端（凭据变了）。"""
        group_raw = _current_group_raw()
        if not group_raw:
            console.print_error("No persisted model group to edit.")
            return False
        key = "apiBase" if api_base else "apiKey"
        group_raw[key] = value
        raw = OpenXConfig.load_model_groups_raw()
        raw[_active_group_name()] = group_raw
        OpenXConfig.save_model_groups(raw)
        # 无需同步 config 扁平字段（已删除）——_rebuild_llm 会重解析并刷新
        # agent._provider_settings / config echo
        agent._drop_role_clients()
        agent._rebuild_llm()
        return True

    async def _add_model_group() -> None:
        console.raw.print("\n[bold]Add Model Group[/bold]\n")
        name = (await console.ask_text_async(
            f"  [{PROMPT_STYLE}]Group name[/{PROMPT_STYLE}] "
            f"[dim](letters/digits/./_/-)[/dim]: "
        )).strip()
        if not name:
            console.print_warning("Group name cannot be empty — skipped.")
            return
        groups = OpenXConfig.load_model_groups_raw()
        if name in groups:
            console.print_warning(f"Group '{name}' already exists.")
            return
        model = (await console.ask_text_async(
            f"  [{PROMPT_STYLE}]Main model[/{PROMPT_STYLE}] "
            f"[dim](required)[/dim]: "
        )).strip()
        if not model:
            console.print_warning("Main model cannot be empty — skipped.")
            return
        api_base = (await console.ask_text_async(
            f"  [{PROMPT_STYLE}]API base URL[/{PROMPT_STYLE}] "
            f"[dim](Enter to skip)[/dim]: "
        )).strip()
        api_key = (await console.ask_text_async(
            f"  [{PROMPT_STYLE}]API key[/{PROMPT_STYLE}] "
            f"[dim](Enter to skip; env-var fallback applies)[/dim]: "
        )).strip()
        group: dict = {"kind": "openai-compat", "openx-main-model": model}
        if api_base:
            group["apiBase"] = api_base
        if api_key:
            group["apiKey"] = api_key
        raw = OpenXConfig.load_model_groups_raw()
        raw[name] = group
        OpenXConfig.save_model_groups(raw)
        console.print_success(
            f"Model group '{name}' saved. Activate with /model {name}"
        )

    _ROLE_CHOICES = ["exec", "mini", "modal"]

    async def _pick_role() -> str | None:
        """在 exec/mini/modal 里选角色；取消返回 None。"""
        options = [(r, r) for r in _ROLE_CHOICES]
        options.append(("Cancel", None))
        console.raw.print()
        picked = await console.select_async(
            options, default_index=0, prompt="Role:",
        )
        return picked

    def _role_key(role: str) -> str:
        from ...model_groups import canonical_role

        return canonical_role(role) or role

    async def _prompt_new_role_model(role: str) -> None:
        console.raw.print()
        value = (await console.ask_text_async(
            f"  [{PROMPT_STYLE}]{role} model[/{PROMPT_STYLE}] "
            f"[dim](type - to clear back to main)[/dim]: "
        )).strip()
        if value == "-":
            _clear_role(role)  # 显式清除：回到 main 回落
            return
        if not value:
            console.print_info("Aborted.")
            return
        if agent.set_role_model(role, value):
            console.print_success(f"{role} model set to: {value}")

    def _clear_role(role: str) -> None:
        """移除当前组某角色的显式绑定（回落 main）。"""
        role_key = _role_key(role)
        groups_raw = OpenXConfig.load_model_groups_raw()
        gname = _active_group_name()
        if gname not in groups_raw:
            return
        entry = dict(groups_raw[gname])
        entry.pop(role_key, None)
        groups_raw[gname] = entry
        OpenXConfig.save_model_groups(groups_raw)
        agent._drop_role_clients()
        if role_key == agent._bind_role:
            agent._rebuild_llm()
        console.print_success(f"{role} cleared (falls back to main)")

    async def _edit_role_cred() -> None:
        role = await _pick_role()
        if not role:
            return
        options = [
            ("API key (this role)", "key"),
            ("API base URL (this role)", "base"),
            ("Cancel", None),
        ]
        console.raw.print()
        field = await console.select_async(
            options, default_index=0, prompt=f"{role} override:",
        )
        if field not in ("key", "base"):
            return
        label = "API key" if field == "key" else "API base URL"
        console.raw.print()
        value = (await console.ask_text_async(
            f"  [{PROMPT_STYLE}]{role} {label}[/{PROMPT_STYLE}] "
            f"[dim](Enter empty to clear override)[/dim]: "
        )).strip()
        if agent.set_role_cred(role, "api_key" if field == "key" else "api_base", value):
            console.print_success(
                f"{role} {label} override {'set' if value else 'cleared'}"
            )

    async def _delete_model_group() -> None:
        groups = OpenXConfig.load_model_groups_raw()
        active = _active_group_name()
        candidates = [n for n in groups if n != active]
        if not candidates:
            console.print_info(
                "Cannot delete the only/active group — switch first."
            )
            return
        options = [(n, n) for n in candidates]
        options.append(("Cancel", None))
        console.raw.print()
        picked = await console.select_async(
            options, default_index=0, prompt="Delete group:",
        )
        if not picked:
            return
        raw = OpenXConfig.load_model_groups_raw()
        raw.pop(picked, None)
        OpenXConfig.save_model_groups(raw)
        agent._drop_role_clients()
        console.print_success(f"Deleted model group: {picked}")

    _show()
    while True:
        console.raw.print()
        choice = await console.select_async(
            [
                ("Change main model", "model"),
                ("Change exec model", "role:exec"),
                ("Change mini model", "role:mini"),
                ("Change modal model", "role:modal"),
                ("Role key/base override", "role_cred"),
                ("Shared API base URL", "base"),
                ("Shared API key", "key"),
                ("Add model group", "add_group"),
                ("Switch active group", "switch_group"),
                ("Delete model group", "del_group"),
                ("Done", None),
            ],
            default_index=0,
            prompt="Configure:",
        )
        if choice is None:
            break
        if choice == "model":
            console.raw.print()
            value = (await console.ask_text_async(
                f"  [{PROMPT_STYLE}]Main model[/{PROMPT_STYLE}] [dim][{c.model}][/dim]: "
            )).strip()
            if value and agent.set_role_model("main", value):
                console.print_success(f"Main model set to {value}")
        elif isinstance(choice, str) and choice.startswith("role:"):
            await _prompt_new_role_model(choice[5:])
        elif choice == "role_cred":
            await _edit_role_cred()
        elif choice == "base":
            console.raw.print()
            value = (await console.ask_text_async(
                f"  [{PROMPT_STYLE}]Shared API base URL[/{PROMPT_STYLE}] "
                f"[dim][{psettings.get('api_base', '')}][/dim]: "
            )).strip()
            if value and _edit_active_group(api_base=True, value=value):
                console.print_success(f"Shared API base set to {value}")
        elif choice == "key":
            console.raw.print()
            _cur_key = psettings.get("api_key", "")
            disp = mask_key(_cur_key) if _cur_key else "(not set)"
            value = (await console.ask_text_async(
                f"  [{PROMPT_STYLE}]Shared API key[/{PROMPT_STYLE}] "
                f"[dim][{disp}][/dim]: "
            )).strip()
            if value and _edit_active_group(api_base=False, value=value):
                console.print_success("Shared API key updated")
        elif choice == "add_group":
            await _add_model_group()
        elif choice == "switch_group":
            groups_raw = OpenXConfig.load_model_groups_raw()
            if not groups_raw:
                console.print_info("No model groups to switch to.")
                continue
            options = [
                (f"{n}" + ("  ← active" if n == _active_group_name() else ""), n)
                for n in groups_raw
            ]
            options.append(("Cancel", None))
            console.raw.print()
            picked = await console.select_async(
                options, default_index=0, prompt="Switch active group:",
            )
            if picked:
                _switch_group(agent, console, picked)
        elif choice == "del_group":
            await _delete_model_group()
        else:
            break
    _show()
    return True


@register("git", description="Show git status")
async def _cmd_git(agent, console, args):
    result = await agent.tools["git_status"].execute()
    console.raw.print(result.output or result.error)
    return True


@register("diff", description="Show git diff")
async def _cmd_diff(agent, console, args):
    result = await agent.tools["git_diff"].execute()
    console.raw.print(result.output or result.error)
    return True


@register("tips", description="Show usage tips")
async def _cmd_tips(agent, console, args):
    console.print_tips()
    return True


@register("release-notes", description="Browse release notes — pick a version to view",
          aliases=["release"])
async def _cmd_release_notes(agent, console, args):
    from ...ui._components.layout import LayoutMixin

    # /release <version> → 直达指定版本
    if args:
        wanted = args[0].lstrip("vV")
        for version, title, bullets in LayoutMixin.RELEASES:
            if version == wanted:
                console.print_release_version(version, title, bullets)
                return True
        console.print_warning(
            f"No release notes for v{wanted} — try /release to browse versions"
        )
        return True

    # 无参数 → 版本列表选择（↑↓ + Enter；非 TTY 退化数字菜单）
    options = [
        (f"v{version} — {title}", (version, title, bullets))
        for version, title, bullets in LayoutMixin.RELEASES
    ]
    options.append(("All versions", None))
    console.raw.print()
    choice = await console.select_async(
        options, default_index=0, prompt="View:",
    )
    if choice is None:
        console.print_release_notes()
    else:
        console.print_release_version(*choice)
    return True


@register("todos", description="Show the agent's task list")
async def _cmd_todos(agent, console, args):
    # 带上"多久没更新了"：清单过期时 print_todos 会补一行警示——否则用户看到的
    # 是一份可能早已不代表实际进展的进度，而面板上「working」还写得理直气壮。
    console.print_todos(
        agent.todos,
        stale=agent.todos_stale,
        stale_rounds=agent.tool_rounds_since_todo_write,
    )
    return True


@register("cost", description="Show cumulative token usage")
async def _cmd_cost(agent, console, args):
    console.print_session_usage(agent.session_token_usage())
    return True


@register("memory", description="Show all stored memories")
async def _cmd_memory(agent, console, args):
    entries = agent.memory.list_all()
    if not entries:
        console.print_info(
            "No memories stored yet.\n\n"
            "Use /remember <fact> to store something the agent should remember "
            "across sessions. Examples:\n"
            '  /remember "Prefer pytest over unittest for new tests"\n'
            '  /remember "The API server runs on port 8080 in dev"'
        )
        return True
    console.raw.print("\n[bold]Persistent Memories[/bold]  [dim](~/.openx/memory/)[/dim]\n")
    for e in entries:
        tag = f" [dim]{e.metadata.get('type', '')}[/dim]" if e.metadata.get("type") else ""
        console.raw.print(f"  [bold cyan]{e.name}[/bold cyan]{tag}")
        console.raw.print(f"  [dim]{e.description}[/dim]")
        console.raw.print()
    console.raw.print(f"[dim]{len(entries)} memories stored.[/dim]")
    return True


@register("remember", description="Save a fact to persistent memory")
async def _cmd_remember(agent, console, args):
    if not args:
        console.print_warning("Usage: /remember <fact to remember>")
        return True
    text = " ".join(args)
    # Derive a short slug from the first few words
    words = text.split()
    slug = "-".join(w.lower().rstrip(".,;:!?") for w in words[:4] if len(w) > 2)
    if not slug:
        slug = "memory"
    entry = agent.memory.save(
        name=slug,
        description=text[:120],
        content=text,
        metadata={"type": "user"},
    )
    agent.reload_instructions()
    console.print_success(f"Stored: {entry.name}")
    console.raw.print(f"  [dim]{entry.description}[/dim]")
    return True


@register(
    "permissions",
    description="Show and manage stored permission rules",
    aliases=["perms"],
)
async def _cmd_permissions(agent, console, args):
    if args and args[0] == "clear":
        agent.tool_executor.rules.allow.clear()
        agent.tool_executor.rules.deny.clear()
        agent.tool_executor.rules.save()
        console.print_success("All stored permission rules cleared.")
        return True
    if args and args[0] == "rm" and len(args) > 1:
        removed = agent.tool_executor.rules.remove(args[1])
        if removed:
            console.print_success(f"Removed rule: {args[1]}")
        else:
            console.print_error(f"Rule not found: {args[1]}")
        return True
    console.raw.print(agent.tool_executor.rules.format_rules())
    # 本次执行（一条消息 → 最终回复）里按下的"同意相似命令"。与上面的落盘
    # 规则是两条独立通道：这些只活在当前 run 里，下一条消息即忘记。
    grants = getattr(agent.tool_executor, "packages", None)
    summary = grants.format_grants() if grants is not None else ""
    if summary:
        console.raw.print()
        console.raw.print(summary)
        console.raw.print(
            "[dim]Run-scoped: these grants expire with the current message "
            "(they are never written to settings.json).[/dim]"
        )
    console.raw.print(
        "\n[dim]Manage: /permissions rm <pattern>  |  /permissions clear[/dim]"
    )
    return True


@register("hooks", description="Show configured hooks")
async def _cmd_hooks(agent, console, args):
    lines = agent.hooks.describe()
    if not lines:
        console.print_info(
            "No hooks configured.\n\n"
            "Add hooks under the \"hooks\" key in ~/.openx/settings.json or\n"
            "<workspace>/.openx/settings.json. A session is divided into\n"
            "phases; hooks can be inserted at any of them (events:\n"
            "SessionStart, UserPromptSubmit, PreToolUse, PostToolUse,\n"
            "SubagentStop, PreCompact, Stop, SessionEnd)."
        )
        return True
    console.raw.print("\n[bold]Configured Hooks[/bold]\n")
    for line in lines:
        console.raw.print(f"  {line}")
    return True


@register("mcp", description="Manage MCP servers (status / add / remove)")
async def _cmd_mcp(agent, console, args):
    from ...config import OpenXConfig
    from ...ui._style import PROMPT_STYLE

    subcmd = args[0].lower() if args else ""

    # ── /mcp add — 交互式安装一个新的 MCP server ──────────────
    if subcmd == "add":
        console.raw.print("\n[bold]Install MCP Server[/bold]\n")
        name = (await console.ask_text_async(
            f"  [{PROMPT_STYLE}]Server name[/{PROMPT_STYLE}] "
            f"[dim](e.g. filesystem, github, brave-search)[/dim]: "
        )).strip()
        if not name:
            console.print_warning("Server name cannot be empty — skipped.")
            return True
        command = (await console.ask_text_async(
            f"  [{PROMPT_STYLE}]Command[/{PROMPT_STYLE}] "
            f"[dim](e.g. npx, node, python, docker)[/dim]: "
        )).strip()
        if not command:
            console.print_warning("Command cannot be empty — skipped.")
            return True
        args_str = (await console.ask_text_async(
            f"  [{PROMPT_STYLE}]Arguments[/{PROMPT_STYLE}] "
            f"[dim](space-separated, e.g. -y @modelcontextprotocol/server-filesystem /tmp)[/dim]: "
        )).strip()
        env_str = (await console.ask_text_async(
            f"  [{PROMPT_STYLE}]Environment vars[/{PROMPT_STYLE}] "
            f"[dim](KEY=VALUE space-separated, Enter to skip)[/dim]: "
        )).strip()

        server_cfg: dict = {"command": command}
        if args_str:
            server_cfg["args"] = args_str.split()
        if env_str:
            env_dict = {}
            for pair in env_str.split():
                if "=" in pair:
                    k, _, v = pair.partition("=")
                    env_dict[k] = v
            if env_dict:
                server_cfg["env"] = env_dict

        OpenXConfig.save_mcp_server(name, server_cfg)
        console.print_success(
            f"MCP server '{name}' saved to ~/.openx/settings.json.\n"
            f"  Restart OpenX or run /mcp to reconnect."
        )
        return True

    # ── /mcp remove <name> — 卸载一个 MCP server ─────────────
    if subcmd in ("remove", "rm", "uninstall"):
        if len(args) < 2:
            # 交互式选择要删除的 server
            servers = OpenXConfig.load_mcp_servers()
            if not servers:
                console.print_info("No MCP servers configured.")
                return True
            options: list[tuple[str, object]] = [
                (f"{n}  ({s.get('command', '?')})", n)
                for n, s in servers.items()
            ]
            options.append(("Cancel", None))
            console.raw.print()
            choice = await console.select_async(
                options, default_index=0, prompt="Remove server:",
            )
            if choice and OpenXConfig.delete_mcp_server(choice):
                console.print_success(f"Removed MCP server: {choice}")
            return True
        target = args[1]
        if OpenXConfig.delete_mcp_server(target):
            console.print_success(f"Removed MCP server: {target}")
        else:
            console.print_error(f"MCP server not found: {target}")
        return True

    # ── /mcp (无子命令) — 显示状态 + 配置列表 ─────────────────
    servers = OpenXConfig.load_mcp_servers()
    lines = agent.mcp.status()
    if not servers and not lines:
        console.print_info(
            "No MCP servers configured.\n\n"
            "Install one with:\n"
            "  /mcp add\n\n"
            "Or manually add under \"mcpServers\" in ~/.openx/settings.json:\n"
            "  {\"mcpServers\": {\"name\": {\"command\": \"npx\", "
            "\"args\": [\"-y\", \"some-mcp-server\"]}}}"
        )
        return True
    console.raw.print("\n[bold]MCP Servers[/bold]  [dim](~/.openx/settings.json)[/dim]\n")
    if lines:
        for line in lines:
            console.raw.print(f"  {line}")
    # 显示已配置但未连接的（如项目级配置）
    connected_names = {l.split(":")[0] for l in lines}
    for name, cfg in servers.items():
        if name not in connected_names:
            cmd = cfg.get("command", "?")
            console.raw.print(f"  [dim]{name}: configured ({cmd}) — not connected[/dim]")
    # K6：已作为**会话内贡献**注册进内核的 server（provenance = mcp:<server>）
    try:
        from ...kernel import get_kernel

        inserts = set(get_kernel().session_inserts())
        registered = [
            s for s in agent.mcp.connected_servers() if f"mcp:{s}" in inserts
        ]
    except Exception:
        registered = []
    if registered:
        console.raw.print(
            f"\n  [dim]registered as session contributions: "
            f"{', '.join(registered)}[/dim]"
        )
    console.raw.print(
        "\n[dim]Manage: /mcp add  |  /mcp remove [name][/dim]"
    )
    return True


def _sync_skill_commands(agent) -> list[str]:
    """把已装载 skills 同步为 ``/<skill-name>`` 动态命令；返回注册的命令名。

    内置命令同名者**不注册**——``/help`` 之类绝不被 skill 覆盖（这类 skill
    仍可用 ``/skill show <name>`` 与 ``skill`` 工具访问）。
    """
    from rich.markup import escape

    clear_skill_commands()
    registered: list[str] = []
    for name, skill in agent.skills.items():
        if name in _commands or name in _aliases:
            continue

        def _make(skill_name: str):
            async def _handler(agent_ref, console_ref, args_ref):
                try:
                    body = await agent_ref.activate_skill(
                        skill_name, " ".join(args_ref)
                    )
                except KeyError:
                    console_ref.print_error(f"Skill not found: {skill_name}")
                    return True
                console_ref.raw.print(f"\n[bold cyan]{skill_name}[/bold cyan]")
                if body.strip():
                    # 正文可能含 ``[`` 等字符——转义后再交给 Rich，避免被
                    # 当成 markup 解析（技能文本不是我们的渲染指令）。
                    console_ref.raw.print(escape(body))
                return True

            return _handler

        register_skill_command(
            name,
            (skill.description or f"Run skill {name}")[:70],
            _make(name),
        )
        registered.append(name)
    return registered


@register(
    "prompt",
    description="Prompt packs (list / <name> / off [name])",
    aliases=["prompts"],
)
async def _cmd_prompt(agent, console, args):
    """按需加载的提示包（prompt packs）——目录看 ``/prompt``，装正文
    ``/prompt <name>``，摘下 ``/prompt off [name]``。

    与 ``load_prompt`` 工具、关键词自动激活共用 ``agent.activate_prompt_pack``
    一个实现：命令这一条只是"用户显式"的那条通道（且能看到目录 / 手动摘）。
    """
    registry = getattr(agent, "prompt_packs", None)
    if not registry or not len(registry):
        console.print_warning("No prompt packs available (子代理不继承提示包).")
        return True

    active = list(getattr(agent, "active_prompt_packs", []))
    subcmd = args[0].strip().lower() if args else ""

    # ── /prompt off [name] — 摘下（无名字 = 全摘）────────────────
    if subcmd in ("off", "unload", "deactivate"):
        targets = args[1:] or active
        if not targets:
            console.print_info("No prompt pack is loaded.")
            return True
        removed = [n for n in targets if agent.deactivate_prompt_pack(n)]
        for name in targets:
            if name not in removed:
                console.print_warning(f"Not loaded: {name}")
        if removed:
            console.print_success(f"Unloaded: {', '.join(removed)}")
        return True

    # ── /prompt [list] — 目录（含已加载标记 + 体积）──────────────
    if not subcmd or subcmd in ("list", "ls"):
        console.raw.print("\n[bold]Prompt packs[/bold] [dim](load on demand)[/dim]\n")
        for pack in registry.packs.values():
            mark = "[green]●[/green]" if pack.name in active else "[dim]○[/dim]"
            console.raw.print(
                f"  {mark} [cyan]{pack.name}[/cyan] "
                f"[dim]({pack.chars} chars)[/dim] — {pack.summary}"
            )
        console.raw.print(
            "\n[dim]Load: /prompt <name>  |  Unload: /prompt off <name>"
            "  |  Model-side: load_prompt tool[/dim]"
        )
        return True

    # ── /prompt <name> — 激活（正文下一轮进系统提示）─────────────
    name = args[0].strip()
    was_active = name in active
    try:
        pack = agent.activate_prompt_pack(name, reason="command")
    except KeyError:
        console.print_error(
            f"Prompt pack not found: {name}. "
            f"Available: {', '.join(sorted(registry)) or '(none)'}"
        )
        return True
    if was_active:
        console.print_info(f"Prompt pack '{pack.name}' is already loaded.")
        return True
    console.print_success(
        f"Loaded prompt pack '{pack.name}' ({pack.chars} chars) — "
        "its full text is in the next request's system prompt."
    )
    return True


@register(
    "skill",
    description="Manage skills (list / add / install / show / remove)",
    aliases=["skills"],
)
async def _cmd_skill(agent, console, args):
    from ...skills import (
        GLOBAL_SKILLS_DIR,
        install_skill,
        install_skill_from_content,
        list_supporting_files,
        uninstall_skill,
    )
    from ...ui._style import PROMPT_STYLE

    subcmd = args[0].lower() if args else ""

    # ── /skill show <name> — 查看正文（不执行注入命令）─────────
    if subcmd in ("show", "cat", "info"):
        target = args[1] if len(args) > 1 else ""
        if not target:
            console.print_warning("Usage: /skill show <name>")
            return True
        skill = agent.skills.get(target)
        if skill is None:
            console.print_error(f"Skill not found: {target}")
            return True
        console.raw.print(f"\n[bold cyan]{target}[/bold cyan]")
        console.raw.print(agent.skill_summary(target))
        supporting = list_supporting_files(skill)
        if supporting:
            console.raw.print(f"[dim]supporting files: {', '.join(supporting)}[/dim]")
        console.raw.print("")
        console.raw.print(skill.body or "[dim](no body)[/dim]")
        return True

    # ── /skill install <path> — 从本地文件/目录安装 ──────────────
    if subcmd == "install":
        if len(args) < 2:
            console.print_warning("Usage: /skill install <path-to-SKILL.md|dir>")
            return True
        source = args[1]
        # 可选 --project 标志：安装到项目级而非全局
        global_install = "--project" not in args
        try:
            skill = install_skill(
                source,
                workspace=str(agent.workspace),
                global_install=global_install,
            )
            # 重新装载 skills、重建系统提示、同步动态命令
            agent.reload_skills()
            _sync_skill_commands(agent)
            scope = "global (~/.openx/skills/)" if global_install else "project (.openx/skills/)"
            console.print_success(
                f"Skill '{skill.name}' installed to {scope}\n"
                f"  [dim]{skill.description}[/dim]"
            )
        except FileNotFoundError as e:
            console.print_error(str(e))
        except ValueError as e:
            console.print_error(f"Invalid skill: {e}")
        return True

    # ── /skill add — 交互式创建新 skill ─────────────────────
    if subcmd == "add":
        console.raw.print("\n[bold]Create New Skill[/bold]\n")
        name = (await console.ask_text_async(
            f"  [{PROMPT_STYLE}]Skill name[/{PROMPT_STYLE}] "
            f"[dim](e.g. docker-expert, api-designer)[/dim]: "
        )).strip()
        if not name:
            console.print_warning("Skill name cannot be empty — skipped.")
            return True
        description = (await console.ask_text_async(
            f"  [{PROMPT_STYLE}]Description[/{PROMPT_STYLE}] "
            f"[dim](what this skill does)[/dim]: "
        )).strip()
        trigger_str = (await console.ask_text_async(
            f"  [{PROMPT_STYLE}]Trigger keywords[/{PROMPT_STYLE}] "
            f"[dim](comma-separated, Enter to skip)[/dim]: "
        )).strip()
        triggers = [t.strip() for t in trigger_str.split(",") if t.strip()] if trigger_str else []
        tools_str = (await console.ask_text_async(
            f"  [{PROMPT_STYLE}]Pre-approved tools[/{PROMPT_STYLE}] "
            f"[dim](comma-separated, Enter to skip)[/dim]: "
        )).strip()
        allowed_tools = (
            [t.strip() for t in tools_str.split(",") if t.strip()] if tools_str else []
        )
        console.raw.print(
            f"  [{PROMPT_STYLE}]Instructions[/{PROMPT_STYLE}] "
            f"[dim](multi-line; end with an empty line)[/dim]:\n"
        )
        content_lines: list[str] = []
        while True:
            # 行内：cbreak 逐行读；TUI：每行一个 TextScreen 模态（朴素但
            # 可用——多行编辑器的 widget 化是 stage 3 的输入行工作）。
            line = await console.ask_text_async("  Instructions line")
            if not line.strip():
                break
            content_lines.append(line)
        content = "\n".join(content_lines).strip()
        if not content:
            console.print_warning("Skill instructions cannot be empty — skipped.")
            return True

        # 选择安装范围
        scope_options = [
            ("Personal (~/.openx/skills/)", "global"),
            ("Project (.openx/skills/)", "project"),
        ]
        console.raw.print()
        scope = await console.select_async(
            scope_options, default_index=0, prompt="Install to:",
        )
        global_install = scope == "global"

        skill = install_skill_from_content(
            name=name,
            description=description,
            content=content,
            trigger=triggers,
            workspace=str(agent.workspace),
            global_install=global_install,
            allowed_tools=allowed_tools,
        )
        agent.reload_skills()
        _sync_skill_commands(agent)
        console.print_success(f"Skill '{skill.name}' created and installed.")
        return True

    # ── /skill remove <name> — 卸载 skill ───────────────────
    if subcmd in ("remove", "rm", "uninstall"):
        if len(args) < 2:
            # 交互式选择
            skills = agent.skills
            if not skills:
                console.print_info("No skills installed.")
                return True
            options: list[tuple[str, object]] = [
                (f"{n}  ({s.description or s.level})", n)
                for n, s in skills.items()
            ]
            options.append(("Cancel", None))
            console.raw.print()
            choice = await console.select_async(
                options, default_index=0, prompt="Remove skill:",
            )
            if choice:
                if uninstall_skill(choice, workspace=str(agent.workspace)):
                    agent.reload_skills()
                    _sync_skill_commands(agent)
                    console.print_success(f"Removed skill: {choice}")
                else:
                    console.print_error(f"Failed to remove skill: {choice}")
            return True
        target = args[1]
        if uninstall_skill(target, workspace=str(agent.workspace)):
            agent.reload_skills()
            _sync_skill_commands(agent)
            console.print_success(f"Removed skill: {target}")
        else:
            console.print_error(f"Skill not found: {target}")
        return True

    # ── /skill (无子命令) — 列出已安装的 skills ───────────────
    skills = agent.skills
    if not skills:
        console.print_info(
            "No skills installed.\n\n"
            "Skills are SKILL.md instruction packs that teach the agent "
            "specialized capabilities. Only their name + description goes into "
            "the system prompt; the body loads when the skill is used "
            "(type /<skill-name>, or the model calls the `skill` tool).\n\n"
            "Manage skills:\n"
            "  /skill add               Create a new skill interactively\n"
            "  /skill install <path>    Install from a SKILL.md, skill dir, or .md\n"
            "  /skill show <name>       Print a skill's body\n"
            "  /skill remove <name>     Uninstall a skill\n\n"
            f"Skill directories:\n"
            f"  Personal: {GLOBAL_SKILLS_DIR}/<name>/SKILL.md\n"
            f"  Project:  {agent.workspace}/.openx/skills/<name>/SKILL.md"
        )
        return True
    console.raw.print(
        "\n[bold]Installed Skills[/bold]  "
        f"[dim](personal: {GLOBAL_SKILLS_DIR} | project: .openx/skills/)[/dim]\n"
    )
    for name, skill in skills.items():
        level_tag = f"[dim][{skill.level}][/dim]"
        legacy_tag = " [yellow](legacy flat)[/yellow]" if skill.legacy else ""
        console.raw.print(
            f"  [bold cyan]{name}[/bold cyan] {level_tag}{legacy_tag}"
        )
        if skill.description:
            console.raw.print(f"    {skill.description}")
        if skill.allowed_tools:
            console.raw.print(
                f"    [dim]pre-approved: {', '.join(skill.allowed_tools)}[/dim]"
            )
        if skill.trigger:
            console.raw.print(f"    [dim]trigger: {', '.join(skill.trigger)}[/dim]")
    console.raw.print(
        f"\n[dim]{len(skills)} skills loaded. Invoke with /<name>; "
        f"manage: /skill add | /skill install <path> | /skill show <name> | "
        f"/skill remove <name>[/dim]"
    )
    return True


@register(
    "workflow",
    description="List or run saved workflows (.openx/workflows/)",
    aliases=["workflows"],
)
async def _cmd_workflow(agent, console, args):
    # 无参 → 列举已保存工作流；带名参数 → 直接经 WorkflowEngine 运行。
    # 所有 handler 都是 async 且由 handle_slash_command await 调度（/compact
    # 同款先例），因此这里直接跑引擎即可——此时 REPL 没有活跃的 Live 区域，
    # 子代理走非流式 child.run()，绝不争抢终端。
    from ...orchestration.workflow import WorkflowEngine, WorkflowError, list_workflows, load_workflow

    if not args:
        rows = list_workflows(str(agent.workspace))
        if not rows:
            console.print_info(
                "No saved workflows.\n\n"
                "Create .openx/workflows/<name>.py with a `meta = {...}` dict and\n"
                "an `async def main(agent, parallel, pipeline, phase, log, args)`\n"
                "entry point, then run it with /workflow <name>."
            )
            return True
        console.raw.print(
            "\n[bold]Saved Workflows[/bold]  [dim](.openx/workflows/)[/dim]\n"
        )
        for row in rows:
            console.raw.print(f"  [bold cyan]/workflow {row['name']}[/bold cyan]")
            if row["description"]:
                console.raw.print(f"    [dim]{row['description']}[/dim]")
        console.raw.print()
        return True

    name = args[0]
    try:
        source, path = load_workflow(str(agent.workspace), name)
    except WorkflowError as e:
        console.print_error(str(e))
        return True
    console.print_info(f"Running workflow '{name}' … (unsandboxed Python)")
    engine = WorkflowEngine(agent)
    try:
        result, stats = await engine.run(source, script_name=str(path))
    except WorkflowError as e:
        console.print_error(f"Workflow failed: {e}")
        return True
    try:
        body = json.dumps(result, ensure_ascii=False, default=str, indent=2)
    except Exception:
        body = repr(result)
    console.raw.print(body)
    console.print_success(
        f"Workflow '{name}' finished — {stats.agents_run} agents, "
        f"{stats.agents_failed} failed, {stats.total_output_tokens} tokens, "
        f"{stats.elapsed_seconds:.1f}s"
    )
    return True


@register("forget", description="Delete a memory by name")
async def _cmd_forget(agent, console, args):
    if not args:
        console.print_warning("Usage: /forget <memory-name>")
        return True
    name = args[0].strip()
    if agent.memory.delete(name):
        agent.reload_instructions()
        console.print_success(f"Deleted memory: {name}")
    else:
        console.print_error(f"No memory found with name: {name}")
    return True


@register("compact", description="Summarize history to free up context")
async def _cmd_compact(agent, console, args):
    console.print_info("Compacting conversation history…")
    try:
        summary = await agent.compact_history()
        console.print_success("History compacted.")
        console._console.print(f"[dim]{summary[:300]}…[/dim]")
    except Exception as e:
        console.print_error(f"Compaction failed: {e}")
    return True


@register(
    "cmemory",
    description="Manage coding memory (list / search / add / clear)",
    aliases=["cmem"],
)
async def _cmd_cmemory(agent, console, args):
    from ...coding_memory import CATEGORIES

    store = agent.coding_memory
    subcmd = args[0].lower() if args else ""

    # ── /cmemory add <content> — 快速记住一条编程知识 ─────────
    if subcmd == "add":
        if len(args) < 2:
            console.print_warning(
                "Usage: /cmemory add <content> [--category <cat>] [--paths <glob,...>]\n\n"
                f"Categories: {', '.join(sorted(CATEGORIES))}"
            )
            return True
        # 解析可选标志
        content_parts: list[str] = []
        category = "project_fact"
        paths: list[str] = []
        keywords: list[str] = []
        i = 1
        while i < len(args):
            if args[i] == "--category" and i + 1 < len(args):
                category = args[i + 1]
                i += 2
            elif args[i] == "--paths" and i + 1 < len(args):
                paths = [p.strip() for p in args[i + 1].split(",") if p.strip()]
                i += 2
            elif args[i] == "--keywords" and i + 1 < len(args):
                keywords = [k.strip() for k in args[i + 1].split(",") if k.strip()]
                i += 2
            else:
                content_parts.append(args[i])
                i += 1
        content = " ".join(content_parts)
        if not content:
            console.print_warning("Content cannot be empty.")
            return True
        mem = store.remember(
            content,
            category=category,
            keywords=keywords,
            related_paths=paths,
            scope="project",
            source="user",
        )
        # 重建系统提示让新记忆立即生效
        agent._system_prompt = agent._build_system_prompt()
        console.print_success(
            f"Remembered [{mem.category}] (id: {mem.id}):\n"
            f"  {mem.content[:100]}"
        )
        return True

    # ── /cmemory search <query> — 搜索记忆 ───────────────────
    if subcmd in ("search", "find", "recall"):
        query = " ".join(args[1:]) if len(args) > 1 else ""
        results = store.recall(query=query, limit=15)
        if not results:
            console.print_info("No matching memories found.")
            return True
        console.raw.print(f"\n[bold]Coding Memory Search[/bold]  [dim]'{query}'[/dim]\n")
        for score, mem in results:
            cat_style = {
                "code_convention": "cyan",
                "architecture_decision": "magenta",
                "debug_pattern": "yellow",
                "project_fact": "green",
            }.get(mem.category, "white")
            path_hint = f"  [dim]({', '.join(mem.related_paths[:2])})[/dim]" if mem.related_paths else ""
            console.raw.print(
                f"  [{cat_style}]{mem.category}[/{cat_style}] "
                f"[dim]#{mem.id}[/dim] {mem.content[:80]}{path_hint}"
            )
        console.raw.print(f"\n[dim]{len(results)} results.[/dim]")
        return True

    # ── /cmemory clear — 清空项目记忆 ────────────────────────
    if subcmd == "clear":
        target = args[1] if len(args) > 1 else ""
        if target == "--global":
            count = store.forget_by_content("")  # 清空全部
            console.print_success(f"Cleared all coding memories ({count} removed).")
        else:
            # 只清项目级
            entries = store.list_all(scope="project")
            for e in entries:
                store.forget(e.id)
            console.print_success(f"Cleared project coding memories ({len(entries)} removed).")
        agent._system_prompt = agent._build_system_prompt()
        return True

    # ── /cmemory forget <id> — 删除指定记忆 ──────────────────
    if subcmd in ("forget", "rm", "delete"):
        if len(args) < 2:
            console.print_warning("Usage: /cmemory forget <memory-id>")
            return True
        if store.forget(args[1]):
            agent._system_prompt = agent._build_system_prompt()
            console.print_success(f"Forgot memory: {args[1]}")
        else:
            console.print_error(f"Memory not found: {args[1]}")
        return True

    # ── /cmemory (无子命令) — 列出所有记忆 + 统计 ─────────────
    stats = store.stats()
    entries = store.list_all()
    if not entries:
        console.print_info(
            "No coding memories stored yet.\n\n"
            "Coding memory stores project-specific knowledge that persists "
            "across sessions:\n"
            "  conventions, architecture decisions, debug patterns, etc.\n\n"
            "Usage:\n"
            "  /cmemory add <fact> [--category <cat>] [--paths <glob>]\n"
            "  /cmemory search <query>\n"
            "  /cmemory forget <id>\n"
            "  /cmemory clear\n\n"
            f"Categories: {', '.join(sorted(CATEGORIES))}"
        )
        return True

    console.raw.print(
        f"\n[bold]Coding Memory[/bold]  "
        f"[dim]({stats['total']} entries | "
        f"project: {stats['by_scope'].get('project', 0)} | "
        f"global: {stats['by_scope'].get('global', 0)})[/dim]\n"
    )
    # 按分类分组展示
    by_cat: dict[str, list] = {}
    for e in entries:
        by_cat.setdefault(e.category, []).append(e)
    for cat in sorted(by_cat):
        console.raw.print(f"  [bold]{cat}[/bold] ({len(by_cat[cat])})")
        for mem in by_cat[cat][:5]:  # 每类最多显示 5 条
            path_hint = f" [dim]({', '.join(mem.related_paths[:2])})[/dim]" if mem.related_paths else ""
            console.raw.print(
                f"    [dim]#{mem.id}[/dim] {mem.content[:70]}{path_hint}"
            )
        if len(by_cat[cat]) > 5:
            console.raw.print(f"    [dim]+{len(by_cat[cat]) - 5} more…[/dim]")
    console.raw.print(
        "\n[dim]Manage: /cmemory add | /cmemory search | "
        "/cmemory forget <id> | /cmemory clear[/dim]"
    )
    return True


if __name__ == "__main__":
    names = sorted(_commands)
    print(f"registered slash commands ({len(names)}):")
    for name in names:
        aliases = [a for a, target in _aliases.items() if target == name]
        alias_str = f" (aliases: {', '.join('/' + a for a in aliases)})" if aliases else ""
        print(f"  /{name}{alias_str} — {_descriptions[name]}")
    print("openx/cli/commands.py OK ✓")
