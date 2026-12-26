"""Data.O.G 4.0 Antigravity Init SDK 零漂移核心导出引擎 (core/platform/plugin_sdk_exporter.py).

设计目标：
1. 源码态优先通过 AST 精确内省 `core/platform/*.py` 与 `static/js/{core,ui}/*.js` 生成 `.pyi` / `.d.ts` / `CONTRACT.md`；
2. 冻结态 (`DataOG.exe` / `_MEIPASS`) 当 `.py` 源码文件不可见时，自动无缝回退为 `importlib` + `inspect.signature`
   实时内省生成完整 `.pyi` 桩，确保客户端内置「开发新工具」一键导出同样零漂移可用；
3. 支持向磁盘目录导出 (`export_plugin_sdk`) 与向内存流导出浏览器直下载包 (`export_plugin_sdk_zip_bytes`)。
"""

from __future__ import annotations

import ast
import datetime
import importlib
import inspect
import io
import json
import os
import re
import shutil
import sys
import tempfile
import zipfile
from typing import Any, Dict, List, Optional, Tuple

from core.platform import plugin_sdk_templates as sdk_templates
from core.platform.plugin_package import (
    PLATFORM_ABI_VERSION,
    RESERVED_PLUGIN_IDS,
    _PROTECTED_BUILTIN_TABLES,
)
import update_bootstrap

_SAFE_PLUGIN_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,47}$")
_SAFE_SQL_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")
_SAFE_GRADIENT_RE = re.compile(
    r"^linear-gradient\(\s*\d{1,3}deg\s*,\s*#[0-9a-fA-F]{6}\s*,\s*#[0-9a-fA-F]{6}\s*\)$"
)

DEFAULT_AUTHOR = "artxom"

ICON_PRESETS: List[Dict[str, str]] = [
    {
        "id": "cube",
        "label": "积木方块",
        "path": "M12 3l8 4.5v9L12 21l-8-4.5v-9L12 3zm0 2.3L6.2 8.5 12 11.7l5.8-3.2L12 5.3zm-6 5.2v5l5 2.8v-5l-5-2.8zm12 0l-5 2.8v5l5-2.8v-5z",
    },
    {
        "id": "sparkles",
        "label": "智能星标",
        "path": "M12 3l1.8 4.6L18.5 9l-4.7 1.4L12 15l-1.8-4.6L5.5 9l4.7-1.4L12 3zm6.5 11l.9 2.1 2.1.9-2.1.9-.9 2.1-.9-2.1-2.1-.9 2.1-.9.9-2.1z",
    },
    {
        "id": "shield",
        "label": "安全护盾",
        "path": "M12 3l7 3v5c0 5-3.5 8.5-7 10-3.5-1.5-7-5-7-10V6l7-3zm-2 9l2 2 4-4",
    },
    {
        "id": "chart",
        "label": "分析看板",
        "path": "M4 19h16M7 16V9m5 7V5m5 11v-4",
    },
    {
        "id": "database",
        "label": "数据仓库",
        "path": "M12 4c4.4 0 8 1.3 8 3s-3.6 3-8 3-8-1.3-8-3 3.6-3 8-3zm-8 5v5c0 1.7 3.6 3 8 3s8-1.3 8-3V9m-16 5v4c0 1.7 3.6 3 8 3s8-1.3 8-3v-4",
    },
    {
        "id": "bolt",
        "label": "极速引擎",
        "path": "M13 2L4 14h7l-1 8 9-12h-7l1-8z",
    },
    {
        "id": "code",
        "label": "代码工程",
        "path": "M8 7l-5 5 5 5M16 7l5 5-5 5M14 4l-4 16",
    },
    {
        "id": "layers",
        "label": "分层治理",
        "path": "M12 2L2 7l10 5 10-5-10-5zM2 17l10 5 10-5M2 12l10 5 10-5",
    },
]

GRADIENT_PRESETS: List[Dict[str, str]] = [
    {"id": "sky_indigo", "label": "晴空靛蓝", "value": "linear-gradient(145deg, #0ea5e9, #6366f1)"},
    {"id": "emerald_teal", "label": "翡翠青绿", "value": "linear-gradient(145deg, #10b981, #0d9488)"},
    {"id": "amber_orange", "label": "琥珀暖橙", "value": "linear-gradient(145deg, #f59e0b, #ea580c)"},
    {"id": "rose_pink", "label": "玫瑰洋红", "value": "linear-gradient(145deg, #f43f5e, #db2777)"},
    {"id": "violet_purple", "label": "星云紫罗", "value": "linear-gradient(145deg, #8b5cf6, #7c3aed)"},
    {"id": "cobalt_blue", "label": "深海钴蓝", "value": "linear-gradient(145deg, #2563eb, #1d4ed8)"},
    {"id": "slate_graphite", "label": "石墨深灰", "value": "linear-gradient(145deg, #475569, #1e293b)"},
    {"id": "cyan_mint", "label": "青翠薄荷", "value": "linear-gradient(145deg, #06b6d4, #22c55e)"},
]

_ICON_BY_ID = {item["id"]: item["path"] for item in ICON_PRESETS}
_GRADIENT_VALUES = {item["value"] for item in GRADIENT_PRESETS}


class PluginWorkspaceExistsError(FileExistsError):
    """目标插件目录 plugins/<plugin_id> 已存在时抛出，路由层映射为 HTTP 409."""


class PluginWorkspaceForbiddenError(PermissionError):
    """冻结打包态或非源码开发态禁止向程序目录写源码时抛出，路由层映射为 HTTP 403."""


def _repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _default_plugins_root() -> str:
    """定位主仓 plugins/ 托管目录（独立函数便于单测隔离，不影响源码 AST 桩生成）."""
    return os.path.join(_repo_root(), "plugins")


def can_create_plugin_workspace_in_repo() -> bool:
    """仅在源码开发态允许向仓库 plugins/<plugin_id>/ 直接创建插件工作区（冻结态严格返回 False）."""
    if getattr(sys, "frozen", False):
        return False
    root = _repo_root()
    return os.path.isfile(os.path.join(root, "core", "platform", "plugin_sdk_exporter.py"))


def _list_existing_repo_plugin_ids() -> List[str]:
    """仅返回主仓 plugins/ 下已存在的安全 plugin_id 目录名（零物理路径泄露）."""
    if not can_create_plugin_workspace_in_repo():
        return []
    p_root = _default_plugins_root()
    if not os.path.isdir(p_root):
        return []
    found: List[str] = []
    try:
        for entry in sorted(os.listdir(p_root)):
            if not _SAFE_PLUGIN_ID_RE.match(entry):
                continue
            full = os.path.join(p_root, entry)
            if os.path.exists(full):
                found.append(entry)
    except OSError:
        return []
    return found


def _resolve_static_dir() -> str:
    """兼容源码态、已验签 DGP2 补丁与 PyInstaller 冻结态定位 static 目录."""
    patched = update_bootstrap.get_active_patch_static_dir()
    if patched and os.path.isdir(patched):
        return patched
    candidates: List[str] = []
    if getattr(sys, "frozen", False):
        if hasattr(sys, "_MEIPASS"):
            candidates.append(os.path.join(getattr(sys, "_MEIPASS"), "static"))
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        candidates.append(os.path.join(exe_dir, "static"))
        candidates.append(os.path.join(exe_dir, "_internal", "static"))
    candidates.append(os.path.join(_repo_root(), "static"))
    candidates.append(os.path.join(os.getcwd(), "static"))
    for cand in candidates:
        if os.path.isdir(cand) and os.path.isfile(os.path.join(cand, "index.html")):
            return cand
    raise RuntimeError("无法定位平台前端静态资源目录 static/")


def _detect_platform_version() -> str:
    kernel_path = os.path.join(_repo_root(), "core", "app_kernel.py")
    if os.path.isfile(kernel_path):
        with open(kernel_path, "r", encoding="utf-8") as fh:
            m = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', fh.read(), re.M)
        if m:
            return m.group(1).strip()
    try:
        mod = importlib.import_module("core.app_kernel")
        ver = str(getattr(mod, "APP_VERSION", "") or "").strip()
        if ver:
            return ver
    except Exception:
        pass
    return "5.6.0"


def get_plugin_sdk_meta(platform_version: str = "") -> Dict[str, Any]:
    """返回前端「开发新工具」向导所需的预设选项、默认作者、保留标识与源码工作区创建能力."""
    ver = str(platform_version or "").strip() or _detect_platform_version()
    can_create = can_create_plugin_workspace_in_repo()
    return {
        "ok": True,
        "platform_version": ver,
        "platform_abi": PLATFORM_ABI_VERSION,
        "default_author": DEFAULT_AUTHOR,
        "can_create_in_repo": can_create,
        "plugins_rel_dir": "plugins",
        "existing_repo_plugin_ids": _list_existing_repo_plugin_ids() if can_create else [],
        "reserved_ids": sorted(RESERVED_PLUGIN_IDS),
        "icon_presets": [dict(i) for i in ICON_PRESETS],
        "gradient_presets": [dict(g) for g in GRADIENT_PRESETS],
    }


def validate_plugin_sdk_config(
    *,
    plugin_id: str,
    name: str,
    summary: str = "",
    version: str = "1.0.0",
    author: str = DEFAULT_AUTHOR,
    icon_preset: str = "cube",
    icon_gradient: str = "",
    order: int = 70,
    reset_on_workspace_switch: bool = True,
    include_workspace_table: bool = True,
    workspace_table_name: str = "",
    include_private_table: bool = False,
    private_table_name: str = "",
    goal_brief: str = "",
) -> Dict[str, Any]:
    """严格校验并标准化插件 Init 包导出配置."""
    pid = str(plugin_id or "").strip()
    if not _SAFE_PLUGIN_ID_RE.match(pid):
        raise ValueError("plugin_id 必须为小写字母开头、仅含小写字母/数字/下划线且长度 2~48 字符")
    if pid in RESERVED_PLUGIN_IDS:
        raise ValueError(f"plugin_id '{pid}' 为平台保留标识，请换一个名称")

    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("工具中文名称不能为空")
    if len(clean_name) > 40:
        raise ValueError("工具名称长度不能超过 40 个字符")

    clean_ver = update_bootstrap.normalize_semver(str(version or "1.0.0").strip())
    clean_author = str(author or DEFAULT_AUTHOR).strip()[:80] or DEFAULT_AUTHOR
    clean_summary = str(summary or "").strip()[:120] or f"基于 Data.O.G {PLATFORM_ABI_VERSION} SDK 构建的独立可拼插应用模块"

    preset_key = str(icon_preset or "cube").strip()
    if preset_key not in _ICON_BY_ID:
        raise ValueError(f"不支持的图标预设: {preset_key!r}")
    icon_path = _ICON_BY_ID[preset_key]

    raw_grad = str(icon_gradient or "").strip()
    if not raw_grad:
        eff_gradient = GRADIENT_PRESETS[0]["value"]
    elif raw_grad in _GRADIENT_VALUES or _SAFE_GRADIENT_RE.match(raw_grad):
        eff_gradient = raw_grad
    else:
        raise ValueError("非法的图标渐变色表达式")

    try:
        eff_order = int(order)
    except (TypeError, ValueError) as exc:
        raise ValueError("Dock 排序权重必须为整数") from exc
    if eff_order < 1 or eff_order > 999:
        raise ValueError("Dock 排序权重必须在 1~999 之间")

    ws_table: Optional[str] = None
    if include_workspace_table:
        cand_ws = str(workspace_table_name or "").strip() or f"plg_{pid}_notes"[:60]
        if not _SAFE_SQL_IDENT_RE.match(cand_ws) or cand_ws.lower().startswith("sqlite_") or cand_ws in _PROTECTED_BUILTIN_TABLES:
            raise ValueError(f"非法或受保护的工作区业务表名: {cand_ws!r}")
        ws_table = cand_ws

    priv_table: Optional[str] = None
    if include_private_table:
        cand_priv = str(private_table_name or "").strip() or f"plg_{pid}_local_prefs"[:60]
        if not _SAFE_SQL_IDENT_RE.match(cand_priv) or cand_priv.lower().startswith("sqlite_") or cand_priv in _PROTECTED_BUILTIN_TABLES:
            raise ValueError(f"非法或受保护的本机私有表名: {cand_priv!r}")
        priv_table = cand_priv

    if ws_table and priv_table and ws_table == priv_table:
        raise ValueError("工作区业务表名与本机私有表名不能相同")

    return {
        "plugin_id": pid,
        "app_id": pid[:32],
        "name": clean_name,
        "summary": clean_summary,
        "version": clean_ver,
        "author": clean_author,
        "icon_preset": preset_key,
        "icon_path": icon_path,
        "icon_gradient": eff_gradient,
        "order": eff_order,
        "reset_on_workspace_switch": bool(reset_on_workspace_switch),
        "include_workspace_table": bool(include_workspace_table),
        "workspace_table_name": ws_table,
        "include_private_table": bool(include_private_table),
        "private_table_name": priv_table,
        "meta_key": f"{pid}_last_note_id" if ws_table else None,
        "goal_brief": str(goal_brief or "").strip()[:2000],
    }


def _format_arg_default(node: Optional[ast.expr]) -> str:
    if node is None:
        return ""
    try:
        return f" = {ast.unparse(node)}"
    except Exception:
        return " = ..."


def _format_ann(node: Optional[ast.expr]) -> str:
    if node is None:
        return "Any"
    try:
        return ast.unparse(node)
    except Exception:
        return "Any"


def _format_fn_sig(fn_node: ast.FunctionDef | ast.AsyncFunctionDef, *, is_method: bool = False) -> str:
    args = fn_node.args
    parts: List[str] = []
    pos_args = list(args.posonlyargs) + list(args.args)
    defaults: List[Optional[ast.expr]] = [None] * (len(pos_args) - len(args.defaults)) + list(args.defaults)
    for idx, (arg, dflt) in enumerate(zip(pos_args, defaults)):
        if is_method and idx == 0 and arg.arg in ("self", "cls"):
            parts.append(arg.arg)
            continue
        ann = f": {_format_ann(arg.annotation)}" if arg.annotation is not None else ""
        parts.append(f"{arg.arg}{ann}{_format_arg_default(dflt)}")
    if args.vararg:
        parts.append(f"*{args.vararg.arg}")
    elif args.kwonlyargs:
        parts.append("*")
    for arg, dflt in zip(args.kwonlyargs, args.kw_defaults):
        ann = f": {_format_ann(arg.annotation)}" if arg.annotation is not None else ""
        parts.append(f"{arg.arg}{ann}{_format_arg_default(dflt)}")
    if args.kwarg:
        parts.append(f"**{args.kwarg.arg}")
    ret = _format_ann(fn_node.returns) if fn_node.returns is not None else "Any"
    prefix = "async def" if isinstance(fn_node, ast.AsyncFunctionDef) else "def"
    return f"{prefix} {fn_node.name}({', '.join(parts)}) -> {ret}: ..."


def _generate_pyi_from_source(src_path: str) -> str:
    with open(src_path, "r", encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), filename=src_path)

    rel = os.path.relpath(src_path, _repo_root()).replace(os.sep, "/")
    lines: List[str] = [
        f'"""Auto-generated stub from `{rel}` — DO NOT EDIT MANUALLY."""',
        "from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple",
        "",
    ]
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            lines.append(f"class {node.name}:")
            doc = ast.get_docstring(node)
            if doc:
                first_line = doc.strip().splitlines()[0][:120].replace('"', "'")
                lines.append(f'    """{first_line}"""')
            methods = [
                n for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and (n.name == "__init__" or not n.name.startswith("_"))
            ]
            if not methods:
                lines.append("    ...")
            else:
                for m in methods:
                    lines.append(f"    {_format_fn_sig(m, is_method=True)}")
            lines.append("")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
            lines.append(_format_fn_sig(node, is_method=False))
    return "\n".join(lines).rstrip() + "\n"


def _format_runtime_sig(name: str, obj: Any, *, is_async: bool = False) -> str:
    try:
        sig = inspect.signature(obj)
        sig_str = str(sig)
    except (ValueError, TypeError):
        sig_str = "(*args: Any, **kwargs: Any) -> Any"
    prefix = "async def" if is_async else "def"
    if "->" not in sig_str:
        sig_str = f"{sig_str} -> Any"
    return f"{prefix} {name}{sig_str}: ..."


def _generate_pyi_from_module(mod_name: str) -> str:
    """PyInstaller 冻结态回退：使用 importlib + inspect 实时内省生成模块 .pyi 桩."""
    mod = importlib.import_module(mod_name)
    lines: List[str] = [
        f'"""Auto-generated runtime stub from `{mod_name}` — DO NOT EDIT MANUALLY."""',
        "from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple",
        "",
    ]
    for cls_name, cls_obj in inspect.getmembers(mod, inspect.isclass):
        if cls_name.startswith("_") or getattr(cls_obj, "__module__", "") != mod_name:
            continue
        lines.append(f"class {cls_name}:")
        doc = inspect.getdoc(cls_obj)
        if doc:
            first_line = doc.strip().splitlines()[0][:120].replace('"', "'")
            lines.append(f'    """{first_line}"""')
        added_methods = 0
        for m_name, m_obj in cls_obj.__dict__.items():
            if m_name != "__init__" and m_name.startswith("_"):
                continue
            target = m_obj
            if isinstance(m_obj, (staticmethod, classmethod)):
                target = m_obj.__func__
            if not inspect.isfunction(target):
                continue
            is_async = inspect.iscoroutinefunction(target)
            lines.append(f"    {_format_runtime_sig(m_name, target, is_async=is_async)}")
            added_methods += 1
        if added_methods == 0:
            lines.append("    ...")
        lines.append("")

    for fn_name, fn_obj in inspect.getmembers(mod, inspect.isfunction):
        if fn_name.startswith("_") or getattr(fn_obj, "__module__", "") != mod_name:
            continue
        lines.append(_format_runtime_sig(fn_name, fn_obj, is_async=inspect.iscoroutinefunction(fn_obj)))

    return "\n".join(lines).rstrip() + "\n"


def _introspect_js_exports(js_path: str) -> List[str]:
    with open(js_path, "r", encoding="utf-8") as fh:
        src = fh.read()
    exports: List[str] = []
    for m in re.finditer(r"export\s+(?:async\s+)?(?:function|class|const|let)\s+([A-Za-z0-9_]+)", src):
        name = m.group(1)
        if name not in exports:
            exports.append(name)
    return exports


def _generate_frontend_dts(static_dir: str) -> str:
    lines: List[str] = [
        "/** Auto-generated Data.O.G 4.0 Frontend Platform Exports (from static/js/core & static/js/ui) */",
        "",
    ]
    for sub in ("core", "ui"):
        dir_path = os.path.join(static_dir, "js", sub)
        if not os.path.isdir(dir_path):
            continue
        for fname in sorted(os.listdir(dir_path)):
            if not fname.endswith(".js"):
                continue
            syms = _introspect_js_exports(os.path.join(dir_path, fname))
            if not syms:
                continue
            lines.append(f'declare module "/js/{sub}/{fname}" {{')
            for sym in syms:
                lines.append(f"  export const {sym}: any;")
            lines.append("}")
            lines.append("")
    return "\n".join(lines)


def _extract_css_tokens(static_dir: str) -> List[str]:
    tokens_path = os.path.join(static_dir, "css", "tokens.css")
    if not os.path.isfile(tokens_path):
        return []
    with open(tokens_path, "r", encoding="utf-8") as fh:
        src = fh.read()
    found: List[str] = []
    for m in re.finditer(r"(--(?:os|status|font|bg|border|text|accent)-[a-z0-9-]+)\s*:", src):
        tok = m.group(1)
        if tok not in found:
            found.append(tok)
    return found[:40]


def _build_contract_md(platform_version: str, js_exports_summary: Dict[str, List[str]], css_tokens: List[str]) -> str:
    token_csv = ", ".join(f"`{t}`" for t in css_tokens[:20])
    js_lines = "\n".join(
        f"- `/js/{rel}`: {', '.join(f'`{s}`' for s in syms)}"
        for rel, syms in sorted(js_exports_summary.items())
    )
    return f"""# Data.O.G 4.0 Plugin Platform Contract (ABI `v4.0` / Base `v{platform_version}`)

> 本契约文件由 `Data.O.G` 平台内建 SDK 导出器从真实源码/运行期自动内省生成，与平台 API 严格保持 100% 一致。

## 1. 插件目录与 `plugin.json` 契约

```text
<plugin_workspace>/
├── plugin.json              # 插件清单 (schema_version=1, api_version="4.0")
├── backend/
│   ├── __init__.py          # 导出 MODULE_SPEC = ModuleSpec(...)
│   ├── router.py            # FastAPI APIRouter (全端点注入 get_platform_context)
│   ├── service.py           # 业务逻辑与 SQLite 表演进
│   └── vendor/              # 可选纯 Python 第三方包 (严禁 .pyd/.so/.dll/.exe)
├── frontend/
│   ├── register.js          # 调用 registerDesktopApp(...)
│   ├── api.js               # 仅从 /js/core/http.js 导入请求原语
│   ├── view.js              # 实现 mount(container, ctx, refreshHeader) / destroy() / getHeaderParts()
│   └── style.css            # 插件独立样式（严禁依赖或修改平台 workbench.css）
├── tests/
│   └── test_plugin.py       # 离线单元测试
└── .dataog_sdk/             # SDK 运行期（dev_host.py / validate_plugin.py / pack_plugin.py / stubs）
```

## 2. 后端底座能力 (`core.platform.*` & `ctx: PlatformContext`)

详细签名请查阅 `.dataog_sdk/stubs/core/platform/*.pyi`：
- **数据库与只读沙箱**：`ctx.connection_hub.readonly_session(conn_id)`、`ctx.query_engine.execute_readonly_sql(conn_id, sql, limit=100)`
- **库表元数据**：`ctx.metadata_hub.get_catalog_tree(conn_id)`、`ctx.metadata_hub.get_table_metadata(conn_id, schema, table)`
- **三层隔离存储**：`ctx.store.register_table_schema(table_name, create_sql, expected_cols, scope="workspace"|"private")`、`ctx.store.module_db(scope=...)`、`ctx.store.get_meta` / `save_meta`
- **标准字典与 AI**：`ctx.standard_catalog`、`ctx.llm_hub.chat_completion(...)`、`ctx.knowledge_hub.search(...)`
- **HTTP 与任务追踪 (`core.platform.http_utils`)**：`json_error`、`extract_task_id`、`file_download_response`、`run_tracked_task`、`run_tracked_upload`
- **全局运行时活动守护 (`core.platform.activity_hub`)**：`ctx.activity_hub.acquire_lease(...)`、`heartbeat(...)`、`release_lease(...)`、`track(...)`、`register_provider(...)`、`io_scope(...)`、`category_scope(...)`（自动保护长任务免受版本自动同步打断）
- **插件注册 (`core.platform.module_registry`)**：`ModuleSpec(module_id, title, subtitle, api_prefix, router, desktop_app_id, workspace_tables, private_tables, workspace_meta_keys, init_hook, order)`

## 3. 前端零构建底座能力 (`/js/core/*` & `/js/ui/*`)

{js_lines}

- **Dock 右侧原生最小化与无损恢复**：底座持久化托管插件窗口 `container` DOM 树、输入内容、滚动位置与顶栏插槽，插件无需强制暴露 `this.root` 即可原生最小化至 Dock 分隔线右侧并无损恢复现场；可选实现 `onMinimize()` / `onRestore()` 生命周期钩子，并通过 `store.setAppSummary(appId, text)` 更新 Dock 缩略窗口摘要提示。
- **左侧分栏与目录树铁律**：包含左侧栏时一律复用 `/js/ui/sidebar_resizer.js` (`SidebarResizer`，支持拖拽调宽与 `Mod+B` 折叠/展开) 挂载 `.mac-split-resizer`；挂载 `/js/ui/database_tree.js` (`DatabaseTree`) 时可传入 `scopeAppId`、`scopeLabel`、`getContextMenuItems(ctx)` 自动获得右键上下文菜单、Excel 多行表名粘贴批量勾选与已忽略 Schema 管理恢复能力。
- **全局快捷键、撤销确认与上下文菜单**：插件视图控制器可按需实现 `onShortcutSave(e)`、`onShortcutEscape(e)`、`onShortcutRun(e)`、`onShortcutFocusSearch(e)`、`onShortcutRefresh(e)` 与 `getShortcutHints()` 鸭子类型钩子自动接入 `Mod+S` 保存、`Esc` 逐层返回/缩略至 Dock 与 `F1` 浮动速查面板；也可直接导入 `/js/core/shortcut_hub.js` (`shortcutHub`)、`/js/core/undo_hub.js` (`undoHub`)、`/js/ui/shortcut_hud.js` (`shortcutHud`)、`/js/ui/context_menu.js` (`contextMenu`) 与 `/js/core/table_paste_parser.js` 复用底座交互能力。

## 4. macOS HIG 语义化 CSS Tokens

可直接复用以下变量以保证深浅色自适应一致：{token_csv}
"""


def _copy_ui_shell(static_src: str, ui_shell_dir: str, platform_version: str) -> None:
    os.makedirs(ui_shell_dir, exist_ok=True)
    index_src = os.path.join(static_src, "index.html")
    with open(index_src, "r", encoding="utf-8") as fh:
        html = fh.read()
    html = re.sub(
        r'(<meta\s+name="dataog-ui-version"\s+content=")[^"]+(")',
        rf"\g<1>{platform_version}\g<2>",
        html,
    )
    with open(os.path.join(ui_shell_dir, "index.html"), "w", encoding="utf-8") as fh:
        fh.write(html)

    ico_src = os.path.join(static_src, "dataog.ico")
    if os.path.isfile(ico_src):
        shutil.copy2(ico_src, os.path.join(ui_shell_dir, "dataog.ico"))

    for rel_dir in ("assets", "css", os.path.join("js", "core"), os.path.join("js", "ui")):
        src_d = os.path.join(static_src, rel_dir)
        if not os.path.isdir(src_d):
            continue
        dst_d = os.path.join(ui_shell_dir, rel_dir)
        if os.path.isdir(dst_d):
            shutil.rmtree(dst_d)
        shutil.copytree(src_d, dst_d)

    shutil.copy2(os.path.join(static_src, "js", "main.js"), os.path.join(ui_shell_dir, "js", "main.js"))

    apps_dir = os.path.join(ui_shell_dir, "js", "apps")
    os.makedirs(apps_dir, exist_ok=True)
    with open(os.path.join(apps_dir, "index.js"), "w", encoding="utf-8") as fh:
        fh.write(sdk_templates.UI_SHELL_SETTINGS_APP_INDEX_JS)


def export_plugin_sdk(
    *,
    out_dir: str,
    zip_path: Optional[str] = None,
    plugin_id: str = "hello_workbench",
    plugin_name: str = "示例扩展应用",
    plugin_summary: str = "",
    version: str = "1.0.0",
    author: str = DEFAULT_AUTHOR,
    icon_preset: str = "cube",
    icon_gradient: str = "",
    order: int = 70,
    reset_on_workspace_switch: bool = True,
    include_workspace_table: bool = True,
    workspace_table_name: str = "",
    include_private_table: bool = False,
    private_table_name: str = "",
    goal_brief: str = "",
    wrap_zip_root: bool = False,
) -> Dict[str, Any]:
    """生成完整的独立 Antigravity 插件开发工作区并可选输出 .zip 包."""
    cfg = validate_plugin_sdk_config(
        plugin_id=plugin_id,
        name=plugin_name,
        summary=plugin_summary,
        version=version,
        author=author,
        icon_preset=icon_preset,
        icon_gradient=icon_gradient,
        order=order,
        reset_on_workspace_switch=reset_on_workspace_switch,
        include_workspace_table=include_workspace_table,
        workspace_table_name=workspace_table_name,
        include_private_table=include_private_table,
        private_table_name=private_table_name,
        goal_brief=goal_brief,
    )

    abs_out = os.path.abspath(out_dir)
    if os.path.exists(abs_out):
        shutil.rmtree(abs_out)
    os.makedirs(abs_out, exist_ok=True)

    platform_version = _detect_platform_version()
    static_dir = _resolve_static_dir()
    sdk_dir = os.path.join(abs_out, ".dataog_sdk")
    stubs_dir = os.path.join(sdk_dir, "stubs", "core", "platform")
    os.makedirs(stubs_dir, exist_ok=True)

    stub_targets = [
        ("core/platform/context.py", "core.platform.context", "context.pyi"),
        ("core/platform/module_registry.py", "core.platform.module_registry", "module_registry.pyi"),
        ("core/platform/http_utils.py", "core.platform.http_utils", "http_utils.pyi"),
        ("core/platform/storage/base.py", "core.platform.storage.base", "storage.pyi"),
        ("core/platform/connection_hub.py", "core.platform.connection_hub", "connection_hub.pyi"),
        ("core/platform/metadata_hub.py", "core.platform.metadata_hub", "metadata_hub.pyi"),
        ("core/platform/query_engine.py", "core.platform.query_engine", "query_engine.pyi"),
        ("core/platform/llm_hub.py", "core.platform.llm_hub", "llm_hub.pyi"),
        ("core/platform/knowledge_hub.py", "core.platform.knowledge_hub", "knowledge_hub.pyi"),
        ("core/platform/standard_catalog.py", "core.platform.standard_catalog", "standard_catalog.pyi"),
        ("core/platform/excel_io.py", "core.platform.excel_io", "excel_io.pyi"),
        ("core/platform/sql_risk_guard.py", "core.platform.sql_risk_guard", "sql_risk_guard.pyi"),
        ("core/platform/activity_hub.py", "core.platform.activity_hub", "activity_hub.pyi"),
    ]
    is_frozen = bool(getattr(sys, "frozen", False))
    root_dir = _repo_root()
    for src_rel, mod_name, stub_name in stub_targets:
        src_full = os.path.join(root_dir, src_rel)
        if not is_frozen and os.path.isfile(src_full):
            stub_content = _generate_pyi_from_source(src_full)
        else:
            stub_content = _generate_pyi_from_module(mod_name)
        with open(os.path.join(stubs_dir, stub_name), "w", encoding="utf-8") as fh:
            fh.write(stub_content)

    js_exports: Dict[str, List[str]] = {}
    for sub in ("core", "ui"):
        d = os.path.join(static_dir, "js", sub)
        if not os.path.isdir(d):
            continue
        for fname in sorted(os.listdir(d)):
            if fname.endswith(".js"):
                js_exports[f"{sub}/{fname}"] = _introspect_js_exports(os.path.join(d, fname))

    with open(os.path.join(sdk_dir, "frontend_api.d.ts"), "w", encoding="utf-8") as fh:
        fh.write(_generate_frontend_dts(static_dir))

    css_tokens = _extract_css_tokens(static_dir)
    with open(os.path.join(sdk_dir, "CONTRACT.md"), "w", encoding="utf-8") as fh:
        fh.write(_build_contract_md(platform_version, js_exports, css_tokens))

    with open(os.path.join(sdk_dir, "sdk_manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(
            {
                "sdk_version": platform_version,
                "platform_abi": PLATFORM_ABI_VERSION,
                "exported_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "stubs": [s[2] for s in stub_targets],
                "frontend_modules": sorted(js_exports.keys()),
            },
            fh,
            ensure_ascii=False,
            indent=2,
        )

    _copy_ui_shell(static_dir, os.path.join(sdk_dir, "ui_shell"), platform_version)
    with open(os.path.join(sdk_dir, "dev_host.py"), "w", encoding="utf-8") as fh:
        fh.write(sdk_templates.DEV_HOST_PY_TEMPLATE.replace("__PLATFORM_VERSION__", platform_version))
    with open(os.path.join(sdk_dir, "validate_plugin.py"), "w", encoding="utf-8") as fh:
        fh.write(sdk_templates.VALIDATE_PLUGIN_PY_TEMPLATE)
    with open(os.path.join(sdk_dir, "pack_plugin.py"), "w", encoding="utf-8") as fh:
        fh.write(sdk_templates.PACK_PLUGIN_PY_TEMPLATE)

    ws_table = cfg["workspace_table_name"]
    priv_table = cfg["private_table_name"]
    meta_key = cfg["meta_key"]
    pid = cfg["plugin_id"]
    app_id = cfg["app_id"]

    plugin_json_obj = {
        "schema_version": 1,
        "api_version": PLATFORM_ABI_VERSION,
        "plugin_id": pid,
        "name": cfg["name"],
        "version": cfg["version"],
        "summary": cfg["summary"],
        "author": cfg["author"],
        "min_platform_version": "4.0.0",
        "max_platform_version": "",
        "desktop_app": {
            "app_id": app_id,
            "title": cfg["name"],
            "default_summary": cfg["summary"],
            "entry_js": "register.js",
            "stylesheets": ["style.css"],
            "order": cfg["order"],
        },
        "backend": {
            "entry": "backend/__init__.py",
            "api_prefix": f"/api/modules/{pid}",
        },
        "storage": {
            "workspace_tables": [ws_table] if ws_table else [],
            "private_tables": [priv_table] if priv_table else [],
            "workspace_meta_keys": [meta_key] if meta_key else [],
        },
    }
    with open(os.path.join(abs_out, "plugin.json"), "w", encoding="utf-8") as fh:
        json.dump(plugin_json_obj, fh, ensure_ascii=False, indent=2)

    goal_section = (
        f"## 0. 本工具初始业务目标与需求描述\n{cfg['goal_brief']}\n\n"
        if cfg["goal_brief"]
        else ""
    )
    vars_map = {
        "__PLATFORM_VERSION__": platform_version,
        "__PLUGIN_ID__": pid,
        "__PLUGIN_VERSION__": cfg["version"],
        "__APP_ID__": app_id,
        "__PLUGIN_NAME__": cfg["name"],
        "__PLUGIN_SUMMARY__": cfg["summary"],
        "__AUTHOR__": cfg["author"],
        "__GOAL_BRIEF_SECTION__": goal_section,
    }

    def _sub(txt: str) -> str:
        out = txt
        for k, v in vars_map.items():
            out = out.replace(k, v)
        return out

    files_to_write = {
        "AGENTS.md": _sub(sdk_templates.STARTER_AGENTS_MD_TEMPLATE),
        "README.md": _sub(sdk_templates.STARTER_README_MD_TEMPLATE),
        ".gitignore": sdk_templates.STARTER_GITIGNORE,
        ".agents/skills/dataog-plugin-dev/SKILL.md": sdk_templates.STARTER_SKILL_MD_TEMPLATE,
        "backend/__init__.py": sdk_templates.build_starter_backend_init(
            plugin_id=pid,
            plugin_name=cfg["name"],
            plugin_summary=cfg["summary"],
            app_id=app_id,
            order=cfg["order"],
            workspace_table=ws_table,
            private_table=priv_table,
            meta_key=meta_key,
        ),
        "backend/schemas.py": sdk_templates.STARTER_BACKEND_SCHEMAS,
        "backend/service.py": sdk_templates.build_starter_backend_service(
            workspace_table=ws_table,
            private_table=priv_table,
            meta_key=meta_key,
        ),
        "backend/router.py": sdk_templates.build_starter_backend_router(
            plugin_id=pid,
            workspace_table=ws_table,
            private_table=priv_table,
        ),
        "frontend/register.js": sdk_templates.build_starter_frontend_register(
            plugin_id=pid,
            plugin_name=cfg["name"],
            plugin_summary=cfg["summary"],
            app_id=app_id,
            icon_path=cfg["icon_path"],
            icon_gradient=cfg["icon_gradient"],
            order=cfg["order"],
            reset_on_workspace_switch=cfg["reset_on_workspace_switch"],
        ),
        "frontend/api.js": sdk_templates.build_starter_frontend_api(
            plugin_id=pid,
            has_workspace_table=bool(ws_table),
        ),
        "frontend/view.js": sdk_templates.build_starter_frontend_view(
            plugin_name=cfg["name"],
            app_id=app_id,
            has_workspace_table=bool(ws_table),
        ),
        "frontend/style.css": _sub(sdk_templates.STARTER_FRONTEND_CSS),
        "tests/test_plugin.py": sdk_templates.build_starter_test_py(
            plugin_id=pid,
            has_workspace_table=bool(ws_table),
            has_private_table=bool(priv_table),
        ),
    }
    for rel_path, content in files_to_write.items():
        full_p = os.path.join(abs_out, rel_path.replace("/", os.sep))
        os.makedirs(os.path.dirname(full_p), exist_ok=True)
        with open(full_p, "w", encoding="utf-8") as fh:
            fh.write(content)

    os.makedirs(os.path.join(abs_out, "backend", "vendor"), exist_ok=True)
    with open(os.path.join(abs_out, "backend", "vendor", ".gitkeep"), "w", encoding="utf-8") as fh:
        fh.write("")

    written_zip = ""
    if zip_path:
        abs_zip = os.path.abspath(zip_path)
        os.makedirs(os.path.dirname(abs_zip), exist_ok=True)
        with zipfile.ZipFile(abs_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            _write_dir_to_zip(zf, abs_out, prefix=f"{pid}/" if wrap_zip_root else "")
        written_zip = abs_zip

    return {
        "ok": True,
        "out_dir": abs_out,
        "zip_path": written_zip,
        "platform_version": platform_version,
        "plugin_id": pid,
        "version": cfg["version"],
    }


def _write_dir_to_zip(zf: zipfile.ZipFile, root_dir: str, *, prefix: str = "") -> None:
    for cur_root, dirs, files in os.walk(root_dir):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for fname in sorted(files):
            full = os.path.join(cur_root, fname)
            arc = prefix + os.path.relpath(full, root_dir).replace(os.sep, "/")
            zf.write(full, arc)


def export_plugin_sdk_zip_bytes(
    *,
    plugin_id: str,
    name: str,
    summary: str = "",
    version: str = "1.0.0",
    author: str = DEFAULT_AUTHOR,
    icon_preset: str = "cube",
    icon_gradient: str = "",
    order: int = 70,
    reset_on_workspace_switch: bool = True,
    include_workspace_table: bool = True,
    workspace_table_name: str = "",
    include_private_table: bool = False,
    private_table_name: str = "",
    goal_brief: str = "",
    wrap_root_dir: bool = True,
) -> Tuple[bytes, str, Dict[str, Any]]:
    """在隔离临时目录生成 Antigravity Init 工作区并打包为内存 `.zip` 字节流（零残留写盘）."""
    cfg = validate_plugin_sdk_config(
        plugin_id=plugin_id,
        name=name,
        summary=summary,
        version=version,
        author=author,
        icon_preset=icon_preset,
        icon_gradient=icon_gradient,
        order=order,
        reset_on_workspace_switch=reset_on_workspace_switch,
        include_workspace_table=include_workspace_table,
        workspace_table_name=workspace_table_name,
        include_private_table=include_private_table,
        private_table_name=private_table_name,
        goal_brief=goal_brief,
    )
    with tempfile.TemporaryDirectory(prefix="dataog_sdk_export_") as tmp:
        stage_dir = os.path.join(tmp, cfg["plugin_id"])
        meta = export_plugin_sdk(
            out_dir=stage_dir,
            plugin_id=cfg["plugin_id"],
            plugin_name=cfg["name"],
            plugin_summary=cfg["summary"],
            version=cfg["version"],
            author=cfg["author"],
            icon_preset=cfg["icon_preset"],
            icon_gradient=cfg["icon_gradient"],
            order=cfg["order"],
            reset_on_workspace_switch=cfg["reset_on_workspace_switch"],
            include_workspace_table=cfg["include_workspace_table"],
            workspace_table_name=cfg["workspace_table_name"] or "",
            include_private_table=cfg["include_private_table"],
            private_table_name=cfg["private_table_name"] or "",
            goal_brief=cfg["goal_brief"],
        )
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            _write_dir_to_zip(zf, stage_dir, prefix=f"{cfg['plugin_id']}/" if wrap_root_dir else "")
        filename = f"DataOG-Plugin-Init-{cfg['plugin_id']}-v{cfg['version']}.zip"
        return buf.getvalue(), filename, meta


def create_plugin_workspace_in_repo(
    *,
    plugin_id: str,
    name: str,
    summary: str = "",
    version: str = "1.0.0",
    author: str = DEFAULT_AUTHOR,
    icon_preset: str = "cube",
    icon_gradient: str = "",
    order: int = 70,
    reset_on_workspace_switch: bool = True,
    include_workspace_table: bool = True,
    workspace_table_name: str = "",
    include_private_table: bool = False,
    private_table_name: str = "",
    goal_brief: str = "",
    plugins_root: Optional[str] = None,
) -> Dict[str, Any]:
    """在源码开发态直接向主仓 `plugins/<plugin_id>/` 创建插件工作区（严禁冻结态写入、防误覆盖、零路径泄露）."""
    if not can_create_plugin_workspace_in_repo():
        raise PluginWorkspaceForbiddenError(
            "当前运行于冻结打包态或非源码环境，禁止向程序目录写入插件源码，请改用「导出为 ZIP 压缩包」。"
        )

    cfg = validate_plugin_sdk_config(
        plugin_id=plugin_id,
        name=name,
        summary=summary,
        version=version,
        author=author,
        icon_preset=icon_preset,
        icon_gradient=icon_gradient,
        order=order,
        reset_on_workspace_switch=reset_on_workspace_switch,
        include_workspace_table=include_workspace_table,
        workspace_table_name=workspace_table_name,
        include_private_table=include_private_table,
        private_table_name=private_table_name,
        goal_brief=goal_brief,
    )
    pid = cfg["plugin_id"]
    ver = cfg["version"]

    base_plugins_dir = os.path.realpath(
        os.path.abspath(plugins_root) if plugins_root else _default_plugins_root()
    )
    os.makedirs(base_plugins_dir, exist_ok=True)
    target_dir = os.path.realpath(os.path.join(base_plugins_dir, pid))
    if os.path.dirname(target_dir) != base_plugins_dir:
        raise ValueError("非法的目标插件路径")

    try:
        os.mkdir(target_dir)
    except FileExistsError as exc:
        raise PluginWorkspaceExistsError(
            f"插件目录 plugins/{pid} 已存在，为避免误覆盖已有源码已中止创建，请更换 plugin_id。"
        ) from exc

    try:
        with tempfile.TemporaryDirectory(prefix="dataog_sdk_stage_") as tmp:
            stage_dir = os.path.join(tmp, pid)
            meta = export_plugin_sdk(
                out_dir=stage_dir,
                plugin_id=pid,
                plugin_name=cfg["name"],
                plugin_summary=cfg["summary"],
                version=ver,
                author=cfg["author"],
                icon_preset=cfg["icon_preset"],
                icon_gradient=cfg["icon_gradient"],
                order=cfg["order"],
                reset_on_workspace_switch=cfg["reset_on_workspace_switch"],
                include_workspace_table=cfg["include_workspace_table"],
                workspace_table_name=cfg["workspace_table_name"] or "",
                include_private_table=cfg["include_private_table"],
                private_table_name=cfg["private_table_name"] or "",
                goal_brief=cfg["goal_brief"],
            )
            shutil.copytree(stage_dir, target_dir, dirs_exist_ok=True)
    except Exception:
        shutil.rmtree(target_dir, ignore_errors=True)
        raise

    rel_path = f"plugins/{pid}"
    release_tag = f"plugin/{pid}/v{ver}"
    return {
        "ok": True,
        "plugin_id": pid,
        "name": cfg["name"],
        "version": ver,
        "platform_version": meta["platform_version"],
        "platform_abi": PLATFORM_ABI_VERSION,
        "workspace_rel_path": rel_path,
        "release_tag": release_tag,
        "commands": {
            "dev_mount": f"python3 app.py --dev-plugin {rel_path}",
            "verify": f"python3 tools/ci_plugin_runner.py verify {pid}",
            "sync_sdk": f"python3 tools/ci_plugin_runner.py sync-sdk {pid}",
            "release_tag": f'git tag -a {release_tag} -m "Release plugin {pid} v{ver}" && git push origin {release_tag}',
        },
        "message": f"已在 {rel_path} 创建插件工作区，可直接用 Antigravity 打开该子目录进行隔离开发。",
    }
