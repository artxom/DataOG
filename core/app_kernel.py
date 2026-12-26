"""Data.O.G 多功能数据工程与数据治理一体化工作台 - FastAPI 可热更新微内核引擎 (core/app_kernel.py).

职责：
1. 提供 `create_app()`、`run_smoke_test()`、`main()` 及静态资源解析（优先加载已验签增量补丁静态目录）
2. 初始化三层分离微内核底座 PlatformContext（应用无状态 + 混淆本地私有保险箱 + 可共享团队工作区，自动无损迁移历史数据）
3. 挂载平台公共路由 (/api/platform) 与全部独立业务插件模块 (/api/modules/*)
4. 严格绑定本地 127.0.0.1，注入安全响应头并在启动健康就绪后通知 update_bootstrap 清零启动故障计数
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import logging
import mimetypes
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import traceback
import webbrowser
from typing import Any, Dict, List, Optional, Tuple

import anyio
import anyio._backends._asyncio  # noqa: F401
import anyio.to_thread
import h11  # noqa: F401
import multipart  # noqa: F401
import openpyxl  # noqa: F401
import psycopg2  # noqa: F401
import pymysql  # noqa: F401
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

import update_bootstrap
from core.platform.context import PlatformContext
from core.platform.desktop_runtime import (
    BROWSER_MIN_VERSION_NOTICE,
    BROWSER_RECOMMENDATION_NOTICE,
    ServerRuntimeController,
    build_restart_command,
    ensure_first_launch_desktop_shortcut,
    execute_process_restart,
    open_workbench_maximized,
    probe_existing_workbench_instance,
    wait_for_port_available,
    wait_port_ready_and_open_browser,
)
from core.platform.license_hub import AUTH_PUBLIC_EXEMPT_PREFIXES
from core.platform.module_registry import mount_discovered_modules
from core.platform.router import router as platform_router
from core.platform.storage_paths import (
    redact_private_storage_paths,
    resolve_private_storage_layout,
)

APP_VERSION = "5.6.0"
_NO_CACHE_FRONTEND_EXTS = (".html", ".htm", ".js", ".mjs", ".css")
_UI_VERSION_META_RE = re.compile(r'<meta\s+name="dataog-ui-version"\s+content="([^"]+)"')


def _project_root_from_kernel() -> str:
    """定位仓库根目录（core/app_kernel.py 上溯两级目录）."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def get_bundle_dir() -> str:
    """获取静态资源所在目录（兼容 PyInstaller --onefile / --onedir 的 _MEIPASS 目录）."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return getattr(sys, "_MEIPASS")
    return _project_root_from_kernel()


def resolve_static_dir() -> str:
    """按优先级探测包含完整 index.html 与前端入口脚本的静态文件目录（优先激活态已验签增量补丁）."""
    candidates: List[str] = []
    patched_static = update_bootstrap.get_active_patch_static_dir()
    if patched_static:
        candidates.append(patched_static)
    if getattr(sys, "frozen", False):
        if hasattr(sys, "_MEIPASS"):
            candidates.append(os.path.join(getattr(sys, "_MEIPASS"), "static"))
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        candidates.append(os.path.join(exe_dir, "static"))
        candidates.append(os.path.join(exe_dir, "_internal", "static"))
    candidates.append(os.path.join(_project_root_from_kernel(), "static"))
    candidates.append(os.path.join(os.getcwd(), "static"))

    for cand in candidates:
        has_entry_js = os.path.isfile(os.path.join(cand, "js", "main.js")) or os.path.isfile(
            os.path.join(cand, "app.js")
        )
        if os.path.isdir(cand) and os.path.isfile(os.path.join(cand, "index.html")) and has_entry_js:
            return cand

    for cand in candidates:
        if os.path.isdir(cand):
            return cand
    return candidates[0]


def resolve_wiki_dir() -> Optional[str]:
    """按优先级动态探测离线功能演示手册 (wiki/) 静态站点目录（支持将独立离线包解压至程序同级目录即刻无重启融合）."""
    env_override = os.environ.get("DATAOG_WIKI_DIR")
    if env_override is not None:
        cleaned = env_override.strip()
        if not cleaned or cleaned == "__DISABLED__":
            return None
        if os.path.isdir(cleaned) and os.path.isfile(os.path.join(cleaned, "index.html")):
            return cleaned
        return None

    candidates: List[str] = []
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        candidates.append(os.path.join(exe_dir, "wiki"))
        if hasattr(sys, "_MEIPASS"):
            candidates.append(os.path.join(getattr(sys, "_MEIPASS"), "wiki"))
        candidates.append(os.path.join(exe_dir, "_internal", "wiki"))
    candidates.append(os.path.join(_project_root_from_kernel(), "wiki"))
    candidates.append(os.path.join(os.getcwd(), "wiki"))

    for cand in candidates:
        if os.path.isdir(cand) and os.path.isfile(os.path.join(cand, "index.html")):
            return cand
    return None


def _render_wiki_not_installed_html(version: str) -> str:
    """精简仅程序版尚未放置独立 wiki/ 目录时呈现的 Apple HIG 零脚本融合引导页."""
    ver = str(version or APP_VERSION).strip()
    pkg_name = f"DataOG-Wiki-Offline-v{ver}.zip"
    return (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN">\n<head>\n'
        '  <meta charset="UTF-8" />\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1.0" />\n'
        '  <meta name="color-scheme" content="light dark" />\n'
        "  <title>Data.O.G 离线功能演示手册 · 按需融合引导</title>\n"
        '  <link rel="icon" href="/favicon.ico" />\n'
        "  <style>\n"
        "    :root { --bg:#f5f5f7; --card:#ffffff; --fg:#1d1d1f; --muted:#6e6e73; --line:rgba(0,0,0,.08); --accent:#0071e3; --soft:rgba(0,113,227,.08); }\n"
        "    @media (prefers-color-scheme: dark) { :root { --bg:#161618; --card:#222226; --fg:#f5f5f7; --muted:#a1a1a6; --line:rgba(255,255,255,.10); --accent:#0a84ff; --soft:rgba(10,132,255,.15); } }\n"
        "    * { box-sizing:border-box; }\n"
        "    body { margin:0; min-height:100vh; display:grid; place-items:center; padding:24px; background:var(--bg); color:var(--fg); font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Segoe UI',sans-serif; }\n"
        "    .card { width:min(560px,100%); background:var(--card); border:1px solid var(--line); border-radius:20px; padding:32px; box-shadow:0 18px 50px rgba(0,0,0,.08); }\n"
        "    .pill { display:inline-block; padding:4px 10px; border-radius:999px; background:var(--soft); color:var(--accent); font-size:12px; font-weight:600; }\n"
        "    h1 { margin:14px 0 8px; font-size:22px; letter-spacing:-.02em; }\n"
        "    p.sub { margin:0 0 22px; color:var(--muted); font-size:14px; line-height:1.6; }\n"
        "    ol { margin:0 0 24px; padding:0; list-style:none; border:1px solid var(--line); border-radius:14px; overflow:hidden; }\n"
        "    li { display:flex; gap:12px; align-items:flex-start; padding:14px 16px; font-size:14px; line-height:1.55; border-bottom:1px solid var(--line); }\n"
        "    li:last-child { border-bottom:none; }\n"
        "    .num { flex:0 0 22px; height:22px; border-radius:999px; background:var(--accent); color:#fff; font-size:12px; font-weight:700; display:grid; place-items:center; margin-top:1px; }\n"
        "    code { padding:2px 6px; border-radius:6px; background:var(--soft); color:var(--accent); font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12.5px; }\n"
        "    .actions { display:flex; gap:10px; flex-wrap:wrap; }\n"
        "    a.btn { display:inline-flex; align-items:center; justify-content:center; padding:10px 18px; border-radius:10px; font-size:14px; font-weight:600; text-decoration:none; border:1px solid var(--line); color:var(--fg); }\n"
        "    a.btn.primary { background:var(--accent); border-color:transparent; color:#fff; }\n"
        "  </style>\n</head>\n<body>\n"
        '  <main class="card">\n'
        f'    <span class="pill">Data.O.G v{ver} · 精简仅程序版</span>\n'
        "    <h1>尚未检测到本地离线演示手册</h1>\n"
        "    <p class=\"sub\">当前为精简仅程序包（免下载大体积演示视频）。如需在软件内观看 10 支高清配音串讲视频与 16 章 66 段分步微视频，导入离线手册压缩包即可零重启生效：</p>\n"
        "    <ol>\n"
        f'      <li><span class="num">1</span><span>下载同版本独立离线手册包 <code>{pkg_name}</code>。</span></li>\n'
        '      <li><span class="num">2</span><span>在工作台左上角 <code>Data.O.G ▾ → 指定 Wiki 压缩包…</code> 或「系统配置 → 版本与升级」中指定该 <code>.zip</code> 路径，程序将自动安全解压至程序目录（也可手动解压至 <code>DataOG.exe</code> 同级目录）。</span></li>\n'
        '      <li><span class="num">3</span><span>点击下方「重新检测手册」立即进入全功能平行演示系统，也可直接双击 <code>wiki/index.html</code> 离线观看。</span></li>\n'
        "    </ol>\n"
        '    <div class="actions">\n'
        '      <a class="btn primary" href="/wiki/index.html">重新检测手册</a>\n'
        '      <a class="btn" href="/">返回工作台</a>\n'
        "    </div>\n"
        "  </main>\n</body>\n</html>\n"
    )


def get_runtime_data_dir() -> str:
    """获取可写私有运行时存储目录（内部使用，严禁向用户界面或控制台暴露路径）."""
    from core.platform.storage_paths import resolve_private_storage_layout

    layout = resolve_private_storage_layout(create_dirs=True)
    return layout.private_root


def _is_test_runtime() -> bool:
    return "--test" in sys.argv or "--smoke-test" in sys.argv or "unittest" in sys.modules


def pause_on_windows_console(prompt_msg: str = "\n请按回车键 (Enter) 关闭此控制台窗口...") -> None:
    """在 Windows 控制台中暂停，防止双击启动 exe 时发生闪退无法看清报错."""
    if getattr(sys, "frozen", False) or os.name == "nt":
        try:
            input(prompt_msg)
        except Exception:
            time.sleep(10)


class SafeConsoleStreamHandler(logging.StreamHandler):
    """防阻塞控制台日志处理器：及时 flush 并忽略控制台管道异常."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            super().emit(record)
            self.flush()
        except Exception:
            pass


class _QuietImportProgressAccessFilter(logging.Filter):
    """过滤高频任务/导入进度轮询的正常 200 访问日志，防止控制台与日志文件刷屏，保留非 200 异常记录."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            if (
                "/api/platform/import-progress/" in msg
                or "/api/platform/tasks/" in msg
                or "/api/platform/activity" in msg
                or "/api/platform/diagnostics/ping" in msg
                or "/api/platform/vcs/status" in msg
                or "/api/platform/vcs/progress" in msg
            ) and '" 200' in msg:
                return False
        except Exception:
            pass
        return True


def setup_console_logging() -> logging.Logger:
    """配置控制台与文件双通道日志输出."""
    formatter = logging.Formatter(
        fmt="[%(asctime)s] [%(levelname)-7s] %(message)s",
        datefmt="%H:%M:%S",
    )
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    log = logging.getLogger("dataog")
    log.setLevel(logging.INFO)
    if not log.handlers:
        console_handler = SafeConsoleStreamHandler(sys.stdout)
        console_handler.setFormatter(formatter)
        log.addHandler(console_handler)

        if not _is_test_runtime() or bool((os.environ.get("DATAOG_HOME") or "").strip()):
            try:
                from core.platform.storage_paths import resolve_private_storage_layout

                layout = resolve_private_storage_layout(create_dirs=True)
                file_handler = logging.FileHandler(layout.service_log_path, encoding="utf-8")
                file_handler.setFormatter(formatter)
                log.addHandler(file_handler)
            except Exception:
                pass

    for uv_name in ("uvicorn", "uvicorn.error", "uvicorn.access", "dws_migrator"):
        uv_log = logging.getLogger(uv_name)
        uv_log.handlers = log.handlers
        uv_log.setLevel(logging.INFO)
        uv_log.propagate = False
        if uv_name == "uvicorn.access" and not any(
            isinstance(f, _QuietImportProgressAccessFilter) for f in uv_log.filters
        ):
            uv_log.addFilter(_QuietImportProgressAccessFilter())

    return log


logger = setup_console_logging()


def check_static_ui_version_sync(static_dir: str, app_version: str = APP_VERSION) -> Tuple[bool, str]:
    """校验静态目录 index.html 声明的前端版本号是否与当前后端版本一致."""
    index_path = os.path.join(str(static_dir or ""), "index.html")
    if not os.path.isfile(index_path):
        return False, ""
    try:
        with open(index_path, "r", encoding="utf-8", errors="replace") as fh:
            head_html = fh.read(4096)
    except OSError:
        return False, ""
    matched = _UI_VERSION_META_RE.search(head_html)
    if not matched:
        return False, ""
    ui_ver = matched.group(1).strip()
    return (ui_ver == app_version), ui_ver


def _apply_frontend_no_cache_headers(req_path: str, resp: Response) -> Response:
    """对非 API 的 HTML/JS/CSS 前端静态资源强制禁止浏览器陈旧缓存."""
    if not req_path.startswith("/api/") and (
        req_path == "/"
        or req_path.endswith("/")
        or req_path.lower().endswith(_NO_CACHE_FRONTEND_EXTS)
    ):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    return resp


FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0%" stop-color="#0071e3"/><stop offset="100%" stop-color="#00c6ff"/>'
    "</linearGradient></defs>"
    '<rect width="64" height="64" rx="15" fill="url(#g)"/>'
    '<text x="50%" y="55%" dominant-baseline="middle" text-anchor="middle" '
    'fill="#ffffff" font-family="-apple-system,sans-serif" font-weight="800" font-size="22">OG</text>'
    "</svg>"
)

_SECURITY_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'"
)


def find_available_port(host: str = "127.0.0.1", preferred_port: int = 18080) -> int:
    """自动检测可用端口."""
    for candidate in range(preferred_port, preferred_port + 50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, candidate))
                return candidate
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def create_app(
    db_path: Optional[str] = None,
    ctx: Optional[PlatformContext] = None,
    *,
    private_root: Optional[str] = None,
    install_dir: Optional[str] = None,
    extra_modules: Optional[List[Any]] = None,
    dev_plugin_dirs: Optional[List[str]] = None,
) -> FastAPI:
    base_ver = update_bootstrap.get_runtime_base_version(fallback=APP_VERSION)
    if ctx is None:
        if db_path:
            ctx = PlatformContext(db_path=db_path, install_dir=install_dir, base_version=base_ver)
        else:
            ctx = PlatformContext(private_root=private_root, install_dir=install_dir, base_version=base_ver)
    store = ctx.store

    # 清理旧版本遗留的内置沙盒假数据，确保纯净初始化
    if store.get_meta("current_excel_name") == "内置示例_DWS贯标清单.xlsx":
        store.clear_items()

    app = FastAPI(
        title="Data.O.G",
        description="macOS 桌面级多功能数据工程与数据治理一体化工作台",
        version=APP_VERSION,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    app.state.platform_ctx = ctx
    app.state.store = store

    def _apply_security_headers(resp: Response) -> Response:
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        resp.headers.setdefault("Permissions-Policy", "camera=(), geolocation=(), microphone=()")
        resp.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
        resp.headers.setdefault("Content-Security-Policy", _SECURITY_CSP)
        return resp

    @app.middleware("http")
    async def security_headers_and_csrf_middleware(request: Request, call_next):
        req_path = request.url.path
        ready_ev = getattr(request.app.state, "frontend_ready_event", None)
        if ready_ev is not None and not ready_ev.is_set() and req_path in ("/", "/api/platform/auth/status"):
            ready_ev.set()
        diag_hub = ctx.diagnostics_hub
        trace_obj, trace_tok = diag_hub.begin_request(
            request.method,
            req_path,
            list(request.query_params.keys()),
            is_api=req_path.startswith("/api/"),
        )
        request.state.diag_trace = trace_obj
        activity_hub = getattr(ctx, "activity_hub", None)
        http_req_id: Optional[str] = None
        http_req_tok: Any = None
        stream_owns_activity_end = False
        begin_http_fn = getattr(activity_hub, "begin_http_request", None) if activity_hub is not None else None
        if callable(begin_http_fn):
            http_req_id, http_req_tok = begin_http_fn(
                method=request.method,
                path=req_path,
                header_app=request.headers.get("x-dataog-app", ""),
                trace_id=trace_obj.trace_id,
            )
        finished = False
        status_code = 500
        auth_gate1_ms = 0.0
        handler_ms = 0.0
        error_redact_ms = 0.0
        response_bytes: Optional[int] = None
        error_text = ""

        def _finalize_and_attach_headers(resp: Response) -> Response:
            nonlocal finished, status_code, response_bytes
            status_code = int(getattr(resp, "status_code", status_code) or status_code)
            if response_bytes is None:
                body_attr = getattr(resp, "body", None)
                if isinstance(body_attr, (bytes, bytearray)):
                    response_bytes = len(body_attr)
                else:
                    cl_hdr = resp.headers.get("content-length")
                    if cl_hdr and cl_hdr.isdigit():
                        response_bytes = int(cl_hdr)
            if not finished:
                rec = diag_hub.finish_request(
                    trace_obj,
                    trace_tok,
                    status_code=status_code,
                    auth_gate1_ms=auth_gate1_ms,
                    handler_ms=handler_ms,
                    error_redact_ms=error_redact_ms,
                    response_bytes=response_bytes,
                    error_text=error_text,
                )
                finished = True
            else:
                rec = {
                    "trace_id": trace_obj.trace_id,
                    "total_ms": round((time.perf_counter() - trace_obj.start_mono) * 1000.0, 2),
                    "auth_gate1_ms": round(auth_gate1_ms, 2),
                    "handler_ms": round(handler_ms, 2),
                }
            resp.headers["X-DataOG-Trace-Id"] = str(rec["trace_id"])
            resp.headers["X-DataOG-Server-Ms"] = f"{float(rec['total_ms']):.2f}"
            resp.headers["X-DataOG-Auth-Ms"] = f"{float(rec['auth_gate1_ms']):.2f}"
            resp.headers["X-DataOG-Handler-Ms"] = f"{float(rec['handler_ms']):.2f}"
            resp.headers["Server-Timing"] = (
                f"auth;dur={float(rec['auth_gate1_ms']):.2f}, "
                f"handler;dur={float(rec['handler_ms']):.2f}, "
                f"total;dur={float(rec['total_ms']):.2f}"
            )
            return resp

        try:
            if request.method in ("POST", "PUT", "PATCH", "DELETE") and req_path.startswith("/api/"):
                sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
                if sec_fetch_site and sec_fetch_site not in ("same-origin", "same-site", "none"):
                    error_text = "Cross-Site Request Blocked"
                    blocked_resp = JSONResponse(
                        status_code=403,
                        content={"ok": False, "error": "禁止跨站伪造请求 (Cross-Site Request Blocked)"},
                    )
                    return _apply_security_headers(_finalize_and_attach_headers(blocked_resp))

            # Gate 1: 全量 /api/* 请求离线非对称激活码鉴权拦截（仅放行公开认证与外观静态图片读取）
            if req_path.startswith("/api/") and not any(
                req_path.startswith(pref) for pref in AUTH_PUBLIC_EXEMPT_PREFIXES
            ):
                t_auth0 = time.perf_counter()
                fast_auth = ctx.license_hub.try_fast_stamp_request(request)
                if fast_auth is not None:
                    ok_auth, auth_info = fast_auth
                else:
                    ok_auth, auth_info = await run_in_threadpool(
                        ctx.license_hub.check_and_stamp_request, request
                    )
                auth_gate1_ms = (time.perf_counter() - t_auth0) * 1000.0
                if not ok_auth:
                    error_text = str(auth_info.get("status") or "LICENSE_REQUIRED")
                    unauth_resp = JSONResponse(
                        status_code=401,
                        content={
                            "ok": False,
                            "code": "LICENSE_REQUIRED",
                            "license_status": auth_info.get("status", "UNACTIVATED"),
                            "error": auth_info.get("status_message")
                            or "系统尚未激活或授权已过期，请先输入有效激活码",
                        },
                    )
                    return _apply_security_headers(_finalize_and_attach_headers(unauth_resp))

            t_handler0 = time.perf_counter()
            response = await call_next(request)
            handler_ms = (time.perf_counter() - t_handler0) * 1000.0

            # 全平台错误响应兜底脱敏：确保任意平台/模块路由报错均绝不向前端暴露本地私有保险箱物理路径或内部文件名
            if (
                req_path.startswith("/api/")
                and response.status_code >= 400
                and "application/json" in (response.headers.get("content-type") or "").lower()
            ):
                t_red0 = time.perf_counter()
                try:
                    raw_chunks: List[bytes] = []
                    if hasattr(response, "body_iterator") and response.body_iterator is not None:
                        async for chunk in response.body_iterator:
                            raw_chunks.append(chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8"))
                        raw_body = b"".join(raw_chunks)
                    else:
                        raw_body = bytes(getattr(response, "body", b"") or b"")
                    raw_text = raw_body.decode("utf-8", errors="replace")
                    redacted_text = redact_private_storage_paths(raw_text, ctx=ctx)
                    redacted_bytes = redacted_text.encode("utf-8")
                    response_bytes = len(redacted_bytes)
                    error_text = redacted_text[:300]
                    passthrough_headers = {
                        k: v
                        for k, v in response.headers.items()
                        if k.lower() not in ("content-length", "content-type")
                    }
                    response = Response(
                        content=redacted_bytes,
                        status_code=response.status_code,
                        headers=passthrough_headers,
                        media_type="application/json",
                    )
                except Exception:
                    pass
                error_redact_ms = (time.perf_counter() - t_red0) * 1000.0

            # 仅在真正流式响应（SSE / NDJSON / 无 Content-Length 的分块流）时将活动结束钩子延后至流关闭/断连时释放
            # （Starlette BaseHTTPMiddleware 的 call_next 会把常规 JSONResponse 包装为内部 _StreamingResponse，
            #  带 body_iterator 且无 .body，但带有明确 Content-Length，绝不可误判为流式长连接！）
            mark_stream_fn = getattr(activity_hub, "mark_http_streaming", None) if activity_hub is not None else None
            end_http_fn = getattr(activity_hub, "end_http_request", None) if activity_hub is not None else None
            resp_ct = (response.headers.get("content-type") or "").lower()
            resp_status = int(getattr(response, "status_code", 200) or 200)
            has_body_iter = hasattr(response, "body_iterator") and response.body_iterator is not None
            is_true_stream = has_body_iter and (
                "text/event-stream" in resp_ct
                or "application/x-ndjson" in resp_ct
                or (
                    "content-length" not in response.headers
                    and resp_status < 400
                    and resp_status not in (204, 304)
                    and request.method.upper() != "HEAD"
                )
            )
            if (
                http_req_id is not None
                and callable(mark_stream_fn)
                and callable(end_http_fn)
                and is_true_stream
            ):
                orig_iter = response.body_iterator
                mark_stream_fn(http_req_id)
                _captured_req_id = http_req_id
                _captured_end_fn = end_http_fn

                async def _tracked_stream_body():
                    try:
                        async for chunk in orig_iter:
                            yield chunk
                    finally:
                        _captured_end_fn(_captured_req_id, None)

                response.body_iterator = _tracked_stream_body()
                stream_owns_activity_end = True

            return _apply_security_headers(
                _apply_frontend_no_cache_headers(req_path, _finalize_and_attach_headers(response))
            )
        except BaseException as exc:
            error_text = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            end_http_fn = getattr(activity_hub, "end_http_request", None) if activity_hub is not None else None
            if callable(end_http_fn) and (http_req_id is not None or http_req_tok is not None):
                end_http_fn(
                    None if stream_owns_activity_end else http_req_id,
                    http_req_tok,
                )
            if not finished:
                diag_hub.finish_request(
                    trace_obj,
                    trace_tok,
                    status_code=status_code,
                    auth_gate1_ms=auth_gate1_ms,
                    handler_ms=handler_ms,
                    error_redact_ms=error_redact_ms,
                    response_bytes=response_bytes,
                    error_text=error_text,
                )

    # 注册平台公共底座路由并自动发现挂载 modules/* 全部独立插件模块
    app.include_router(platform_router)
    mount_discovered_modules(app, ctx)
    if extra_modules:
        mount_discovered_modules(app, ctx, specs=extra_modules)

    eff_dev_dirs: List[str] = list(dev_plugin_dirs or [])
    if not eff_dev_dirs and not getattr(sys, "frozen", False):
        env_dev = (os.environ.get("DATAOG_DEV_PLUGINS") or "").strip()
        if env_dev:
            eff_dev_dirs = [p for p in env_dev.split(os.pathsep) if p.strip()]
    ctx.plugin_hub.apply_pending_and_load_all(app, ctx, dev_plugin_dirs=eff_dev_dirs)

    # =========================================================================
    # 向后兼容 v1.0.0 历史 API 路由（共享同一底层 PlatformStateStore）
    # =========================================================================

    def _safe_legacy_conn_info() -> Dict[str, Any]:
        if store.is_split_storage:
            active_cid = str(store.get_meta("migrator_connection_id", "") or "")
            prof = ctx.connection_hub.get_profile(active_cid) if active_cid else None
            if prof and prof.db_type in ("DWS", "PGSQL", "KINGBASE") and prof.host:
                has_pwd = bool(prof.password)
                return {
                    "configured": bool(prof.host and prof.dbname and prof.user),
                    "host": prof.host,
                    "port": int(prof.port or (5432 if prof.db_type == "PGSQL" else 8000)),
                    "dbname": prof.dbname,
                    "user": prof.user,
                    "sslmode": prof.sslmode or "prefer",
                    "current_schema": prof.default_schema or "public",
                    "schemas": [],
                    "discovered_table_count": 0,
                    "discovered_tables": [],
                    "has_saved_password": has_pwd,
                    "password_masked": "******" if has_pwd else "",
                }
            return {
                "configured": False,
                "host": "",
                "port": 8000,
                "dbname": "",
                "user": "",
                "sslmode": "prefer",
                "current_schema": "public",
                "schemas": [],
                "discovered_table_count": 0,
                "discovered_tables": [],
                "has_saved_password": False,
                "password_masked": "",
            }
        from core.dws_engine import DWSMigratorEngine

        info = dict(DWSMigratorEngine(store).get_public_conn_info())
        has_pwd = bool(info.pop("password", ""))
        info["has_saved_password"] = has_pwd
        info["password_masked"] = "******" if has_pwd else ""
        return info

    def _build_full_state_dict(extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "connection": _safe_legacy_conn_info(),
            "excel_meta": {
                "filename": store.get_meta("current_excel_name", "未导入"),
                "imported_at": store.get_meta("imported_at", ""),
            },
            "summary": store.get_summary(),
            "items": store.list_items(),
            "logs": store.list_logs(limit=150),
        }
        if extra:
            payload.update(extra)
        return payload

    @app.get("/api/bootstrap", include_in_schema=False)
    async def api_bootstrap(request: Request) -> JSONResponse:
        ok, auth_info = ctx.license_hub.verify_request_capability(request)
        if not ok:
            return JSONResponse(
                status_code=401,
                content={
                    "ok": False,
                    "code": "LICENSE_REQUIRED",
                    "license_status": auth_info.get("status", "UNACTIVATED"),
                    "error": auth_info.get("status_message") or "系统尚未激活或授权已失效",
                },
            )
        data = await anyio.to_thread.run_sync(_build_full_state_dict)
        return JSONResponse(data)

    static_dir = resolve_static_dir()
    if not os.path.isdir(static_dir):
        raise RuntimeError(
            f"未找到前端静态资源目录 static ({static_dir})，请确保使用 python build_exe.py 完整打包！"
        )

    default_brand_ico_path = os.path.join(static_dir, "dataog.ico")
    default_brand_logo_path = os.path.join(static_dir, "assets", "default_logo.jpg")

    def _read_default_brand_ico() -> Optional[bytes]:
        if not os.path.isfile(default_brand_ico_path):
            return None
        try:
            with open(default_brand_ico_path, "rb") as fh:
                return fh.read()
        except OSError:
            return None

    def _read_default_brand_favicon() -> Optional[bytes]:
        if not os.path.isfile(default_brand_logo_path):
            return None
        try:
            with open(default_brand_logo_path, "rb") as fh:
                return fh.read()
        except OSError:
            return None

    @app.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)
    async def route_favicon() -> Response:
        custom_fav = await anyio.to_thread.run_sync(ctx.asset_store.read_brand_favicon)
        if custom_fav is not None:
            raw_bytes, mime = custom_fav
            return Response(
                content=raw_bytes,
                media_type=mime,
                headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-cache"},
            )
        default_ico = await anyio.to_thread.run_sync(_read_default_brand_ico)
        if default_ico:
            return Response(
                content=default_ico,
                media_type="image/x-icon",
                headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-cache"},
            )
        default_logo = await anyio.to_thread.run_sync(_read_default_brand_favicon)
        if default_logo:
            return Response(
                content=default_logo,
                media_type="image/jpeg",
                headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-cache"},
            )
        return Response(content=FAVICON_SVG, media_type="image/svg+xml")

    @app.api_route("/.well-known/{rest_of_path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def route_well_known(rest_of_path: str) -> Response:
        _ = rest_of_path
        return Response(status_code=204)

    _PLUGIN_MIME_MAP = {
        ".js": "text/javascript; charset=utf-8",
        ".mjs": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".svg": "image/svg+xml",
        ".html": "text/html; charset=utf-8",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".woff2": "font/woff2",
        ".woff": "font/woff",
    }

    @app.api_route("/plugins/{plugin_id}/{asset_path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def route_plugin_frontend_asset(request: Request, plugin_id: str, asset_path: str) -> Response:
        base_dir = ctx.plugin_hub.get_active_frontend_dir(plugin_id)
        if not base_dir:
            return JSONResponse(status_code=404, content={"ok": False, "error": "插件前端目录未就绪"})
        clean_rel = str(asset_path or "").strip().lstrip("/")
        if not clean_rel or "\\" in clean_rel or "\x00" in clean_rel:
            return JSONResponse(status_code=404, content={"ok": False, "error": "非法资源路径"})
        parts = clean_rel.split("/")
        if any(not p or p in (".", "..") for p in parts):
            return JSONResponse(status_code=404, content={"ok": False, "error": "禁止目录穿越"})
        candidate = os.path.join(base_dir, *parts)
        real_base = os.path.realpath(base_dir)
        real_target = os.path.realpath(candidate)
        if not real_target.startswith(real_base + os.sep) or not os.path.isfile(real_target):
            return JSONResponse(status_code=404, content={"ok": False, "error": "插件资源不存在"})
        ext = os.path.splitext(real_target)[1].lower()
        media_type = _PLUGIN_MIME_MAP.get(ext) or mimetypes.guess_type(real_target)[0] or "application/octet-stream"
        headers = {"X-Content-Type-Options": "nosniff"}
        if request.method == "HEAD":
            return Response(status_code=200, media_type=media_type, headers=headers)
        with open(real_target, "rb") as fh:
            raw = fh.read()
        return Response(content=raw, status_code=200, media_type=media_type, headers=headers)

    mimetypes.add_type("video/mp4", ".mp4")
    mimetypes.add_type("image/webp", ".webp")
    mimetypes.add_type("application/manifest+json", ".webmanifest")
    _WIKI_MIME_MAP = {
        **_PLUGIN_MIME_MAP,
        ".mp4": "video/mp4",
        ".ico": "image/x-icon",
    }

    @app.api_route("/wiki", methods=["GET", "HEAD"], include_in_schema=False)
    async def route_wiki_root_redirect() -> Response:
        return RedirectResponse(url="/wiki/index.html", status_code=307)

    @app.api_route("/wiki/{wiki_path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def route_wiki_asset(request: Request, wiki_path: str) -> Response:
        clean_rel = str(wiki_path or "").strip().lstrip("/")
        if not clean_rel:
            clean_rel = "index.html"
        wiki_dir = ctx.wiki_hub.resolve_active_wiki_dir()
        if not wiki_dir:
            if clean_rel == "index.html":
                return HTMLResponse(
                    content=_render_wiki_not_installed_html(APP_VERSION),
                    status_code=200,
                    headers={"X-Content-Type-Options": "nosniff"},
                )
            return JSONResponse(
                status_code=404,
                content={"ok": False, "error": "本地未安装离线功能演示手册 (wiki/)"},
            )
        if "\\" in clean_rel or "\x00" in clean_rel:
            return JSONResponse(status_code=404, content={"ok": False, "error": "非法手册资源路径"})
        parts = clean_rel.split("/")
        if any(not p or p in (".", "..") or p.startswith(".") for p in parts):
            return JSONResponse(status_code=404, content={"ok": False, "error": "禁止目录穿越"})
        candidate = os.path.join(wiki_dir, *parts)
        real_base = os.path.realpath(wiki_dir)
        real_target = os.path.realpath(candidate)
        if not real_target.startswith(real_base + os.sep) or not os.path.isfile(real_target):
            return JSONResponse(status_code=404, content={"ok": False, "error": "手册资源不存在"})
        ext = os.path.splitext(real_target)[1].lower()
        media_type = _WIKI_MIME_MAP.get(ext) or mimetypes.guess_type(real_target)[0] or "application/octet-stream"
        return FileResponse(
            real_target,
            media_type=media_type,
            headers={"X-Content-Type-Options": "nosniff"},
        )

    app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")
    return app


async def _asgi_smoke_get(app_inst: Any, path: str) -> Tuple[int, Dict[str, str], bytes]:
    """零网络/零 httpx 依赖的内联 ASGI GET 探活器（供冻结态 --smoke-test 极速验证）."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": b"",
        "headers": [
            (b"host", b"127.0.0.1:18080"),
            (b"sec-fetch-site", b"same-origin"),
        ],
        "client": ("127.0.0.1", 54321),
        "server": ("127.0.0.1", 18080),
    }
    sent = False
    response_complete = asyncio.Event()
    status_code = 500
    resp_headers: List[Tuple[bytes, bytes]] = []
    resp_chunks: List[bytes] = []

    async def receive() -> Dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await response_complete.wait()
        return {"type": "http.disconnect"}

    async def send(msg: Dict[str, Any]) -> None:
        nonlocal status_code, resp_headers
        if msg["type"] == "http.response.start":
            status_code = int(msg["status"])
            resp_headers = list(msg.get("headers") or [])
        elif msg["type"] == "http.response.body":
            resp_chunks.append(msg.get("body") or b"")
            if not msg.get("more_body", False):
                response_complete.set()

    try:
        await app_inst(scope, receive, send)
    finally:
        response_complete.set()

    headers_map = {
        k.decode("latin-1").lower(): v.decode("latin-1") for k, v in resp_headers
    }
    return status_code, headers_map, b"".join(resp_chunks)


def run_smoke_test(
    require_native_shield: Optional[bool] = None,
    require_bundled_svn: Optional[bool] = None,
) -> Dict[str, Any]:
    """2 秒极速启动冒烟自检：验证冻结态核心依赖、原生护盾、内置 SVN、静态资源、插件挂载与 ASGI 路由."""
    t0 = time.perf_counter()

    # 1. 核心运行时依赖可导入性校验
    required_runtime_modules = (
        "fastapi",
        "pydantic_core",
        "uvicorn",
        "h11",
        "anyio",
        "openpyxl",
        "et_xmlfile",
        "multipart",
        "psycopg2",
        "pymysql",
        "sqlite3",
    )
    for mod_name in required_runtime_modules:
        importlib.import_module(mod_name)

    # 2. 静态前端目录与版本号一致校验
    static_dir = resolve_static_dir()
    if not os.path.isdir(static_dir):
        raise RuntimeError(f"静态资源目录不存在: {static_dir}")
    for rel_asset in (
        "index.html",
        "manifest.webmanifest",
        os.path.join("js", "main.js"),
        os.path.join("css", "workbench.css"),
        "dataog.ico",
        os.path.join("assets", "default_wallpaper.jpg"),
        os.path.join("assets", "default_logo.jpg"),
    ):
        asset_path = os.path.join(static_dir, rel_asset)
        if not os.path.isfile(asset_path):
            raise RuntimeError(f"缺失关键静态资源文件: {rel_asset} ({static_dir})")

    ui_ok, ui_ver = check_static_ui_version_sync(static_dir, APP_VERSION)
    if not ui_ok:
        raise RuntimeError(
            f"前端版本声明 ({ui_ver or '未知'}) 与后端 APP_VERSION (v{APP_VERSION}) 不一致"
        )

    # 3. 隔离临时保险箱实例化 FastAPI 微内核并验证插件/知识库/原生护盾
    smoke_tmp = tempfile.mkdtemp(prefix="dataog_smoke_")
    ctx = None
    try:
        vault_root = os.path.join(smoke_tmp, "vault")
        app_inst = create_app(private_root=vault_root)
        if getattr(app_inst, "version", "") != APP_VERSION:
            raise RuntimeError(
                f"FastAPI app.version ({getattr(app_inst, 'version', '')}) != {APP_VERSION}"
            )
        ctx = getattr(getattr(app_inst, "state", None), "platform_ctx", None)
        if ctx is None:
            raise RuntimeError("PlatformContext 未正确挂载至 app.state.platform_ctx")

        expected_modules = {
            "standard_migrator",
            "cross_comparator",
            "ddl_translator",
            "data_explorer",
            "ai_assistant",
        }
        loaded_modules = {m["module_id"] for m in ctx.module_registry.list_manifests()}
        missing_modules = sorted(expected_modules - loaded_modules)
        if missing_modules:
            raise RuntimeError(f"自动发现插件模块缺失: {missing_modules}")

        builtin_kb_docs = len(ctx.knowledge_hub.list_documents())
        if builtin_kb_docs < 1:
            raise RuntimeError("内置方言参考知识库未自动种子化")

        auth_status = ctx.license_hub.get_auth_status()
        has_shield = bool(auth_status.get("native_shield"))
        must_shield = (
            bool(getattr(sys, "frozen", False))
            if require_native_shield is None
            else bool(require_native_shield)
        )
        if must_shield and not has_shield:
            raise RuntimeError("原生防反编译护盾 (_license_shield) 未能加载")

        # 3.5 内置精简 SVN 命令行工具可用性校验（Windows 冻结态发行包强制必过）
        import subprocess
        from core.platform.vcs_sync.backends import (
            _decode_process_output,
            _subprocess_creationflags,
            find_bundled_cli_executable,
        )

        bundled_svn_exe = find_bundled_cli_executable("svn")
        bundled_svn_ok = False
        bundled_svn_ver = ""
        if bundled_svn_exe:
            try:
                svn_proc = subprocess.run(
                    [bundled_svn_exe, "--version", "--quiet"],
                    capture_output=True,
                    timeout=8,
                    creationflags=_subprocess_creationflags(),
                )
                if svn_proc.returncode == 0:
                    out_txt = _decode_process_output(svn_proc.stdout) or _decode_process_output(svn_proc.stderr)
                    lines = out_txt.strip().splitlines()
                    bundled_svn_ver = lines[0].strip() if lines else ""
                    bundled_svn_ok = bool(bundled_svn_ver)
            except Exception:
                bundled_svn_ok = False
        must_bundled_svn = (
            (bool(getattr(sys, "frozen", False)) and os.name == "nt")
            if require_bundled_svn is None
            else bool(require_bundled_svn)
        )
        if must_bundled_svn and not bundled_svn_ok:
            raise RuntimeError("内置 SVN 命令行工具未就绪或无法正常运行")

        # 4. 内存 ASGI 四路探活（静态首页防缓存 + 主模块 + 鉴权开放路由 + Gate 1 拦截）
        async def _run_probes() -> None:
            st_root, hdr_root, body_root = await _asgi_smoke_get(app_inst, "/")
            if st_root != 200:
                raise RuntimeError(f"GET / 返回异常状态码: {st_root}")
            if "no-store" not in hdr_root.get("cache-control", ""):
                raise RuntimeError(f"GET / 缺少防缓存响应头: {hdr_root.get('cache-control')}")
            if "dataog-ui-version" not in body_root.decode("utf-8", "replace"):
                raise RuntimeError("GET / 响应体缺少 dataog-ui-version 元标签")

            st_js, _, body_js = await _asgi_smoke_get(app_inst, "/js/main.js")
            if st_js != 200 or "bootstrapWorkbench" not in body_js.decode("utf-8", "replace"):
                raise RuntimeError(f"GET /js/main.js 探活失败: status={st_js}")

            st_auth, hdr_auth, body_auth = await _asgi_smoke_get(
                app_inst, "/api/platform/auth/status"
            )
            if st_auth != 200:
                raise RuntimeError(f"GET /api/platform/auth/status 返回异常状态码: {st_auth}")
            if "x-dataog-trace-id" not in hdr_auth or "server-timing" not in hdr_auth:
                raise RuntimeError("诊断响应头 X-DataOG-Trace-Id / Server-Timing 缺失")
            auth_json = json.loads(body_auth.decode("utf-8"))
            if (
                auth_json.get("ok") is not True
                or auth_json.get("authorized") is not False
                or not auth_json.get("login_modes")
            ):
                raise RuntimeError(f"/api/platform/auth/status 响应负载异常: {auth_json}")

            st_boot, _, _ = await _asgi_smoke_get(app_inst, "/api/platform/bootstrap")
            if st_boot != 401:
                raise RuntimeError(
                    f"Gate 1 授权拦截失效: 未登录访问 /api/platform/bootstrap 返回 {st_boot}"
                )

        asyncio.run(_run_probes())
    finally:
        if ctx is not None:
            ctx.close()
        for attempt in range(4):
            shutil.rmtree(smoke_tmp, ignore_errors=True)
            if not os.path.exists(smoke_tmp):
                break
            time.sleep(0.1 * (attempt + 1))

    update_bootstrap.mark_boot_healthy()
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    return {
        "ok": True,
        "elapsed_ms": elapsed_ms,
        "version": APP_VERSION,
        "base_version": update_bootstrap.get_runtime_base_version(fallback=APP_VERSION),
        "patch_active": update_bootstrap.is_patch_active(),
        "frozen": bool(getattr(sys, "frozen", False)),
        "native_shield": has_shield,
        "bundled_svn": bundled_svn_ok,
        "bundled_svn_version": bundled_svn_ver,
        "modules": sorted(loaded_modules),
        "builtin_kb_docs": builtin_kb_docs,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="DataOG 多功能数据工程与数据治理一体化工作台")
    parser.add_argument(
        "--port", type=int, default=18080, help="本地 Web 监听端口 (默认 18080)"
    )
    parser.add_argument(
        "--no-browser", action="store_true", help="启动时不自动打开浏览器"
    )
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        help="运行极速启动冒烟自检（验证冻结态依赖、原生护盾、静态资源、插件挂载与 ASGI 路由）并退出",
    )
    parser.add_argument(
        "--smoke-test-out",
        default="",
        help="将 --smoke-test 校验结果同时写入指定 UTF-8 文本文件（兼容 Windows --noconsole 无控制台构建的 CI 断言）",
    )
    parser.add_argument(
        "--show-console",
        action="store_true",
        help="在存在控制台窗口的运行模式下保持控制台常驻不自动隐藏",
    )
    parser.add_argument(
        "--test", action="store_true", help="运行内置自动化单元测试并退出"
    )
    parser.add_argument(
        "--dev-plugin",
        action="append",
        default=[],
        help="开发态热挂载本地未签名插件目录（可重复指定；生产冻结态客户端自动忽略）",
    )
    parser.add_argument(
        "--restart-wait-port",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--no-shortcut",
        action="store_true",
        help="跳过首次启动自动创建桌面快捷方式",
    )
    args = parser.parse_args()

    if args.smoke_test:
        def _write_smoke_out(text: str) -> None:
            out_path = str(args.smoke_test_out or "").strip()
            if not out_path:
                return
            try:
                parent = os.path.dirname(os.path.abspath(out_path))
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(out_path, "w", encoding="utf-8") as fh:
                    fh.write(text + "\n")
            except OSError:
                pass

        try:
            summary = run_smoke_test()
        except Exception as exc:
            fail_line = f"[SMOKE] FAILED: {exc}"
            print(fail_line)
            _write_smoke_out(fail_line + "\n" + traceback.format_exc())
            traceback.print_exc()
            sys.exit(1)
        mods_csv = ",".join(summary["modules"])
        ok_line = (
            f"[SMOKE] OK | version=v{summary['version']} "
            f"| base=v{summary['base_version']} "
            f"| patch_active={summary['patch_active']} "
            f"| modules={mods_csv} "
            f"| native_shield={summary['native_shield']} "
            f"| bundled_svn={summary['bundled_svn']} "
            f"| bundled_svn_ver={summary['bundled_svn_version'] or 'none'} "
            f"| builtin_kb={summary['builtin_kb_docs']} "
            f"| elapsed={summary['elapsed_ms']}ms"
        )
        print(ok_line)
        _write_smoke_out(ok_line)
        sys.exit(0)

    if args.test:
        tests_dir = os.path.join(get_bundle_dir(), "tests")
        if not os.path.isdir(tests_dir):
            print(
                "[INFO] 当前客户发行包未携带开发期单元测试目录 (tests/)；"
                "如需验证打包运行完整性请使用 --smoke-test，"
                '或请在源码仓库中运行 `python3 -m unittest discover -s tests -p "test_*.py" -v`。'
            )
            sys.exit(1)
        import unittest

        suite = unittest.defaultTestLoader.discover(
            start_dir=tests_dir,
            pattern="test_*.py",
        )
        runner = unittest.TextTestRunner(verbosity=2)
        result = runner.run(suite)
        sys.exit(0 if result.wasSuccessful() else 1)

    host = "127.0.0.1"
    if args.restart_wait_port:
        wait_for_port_available(host, args.port, timeout_sec=10.0)
    elif not args.no_browser:
        # 无控制台模式下若本机同端口已有同版本 Data.O.G 在后台运行，直接复用并重新打开独立应用窗口，杜绝重复僵尸进程
        existing = probe_existing_workbench_instance(host, args.port, expected_version=APP_VERSION)
        if existing is not None:
            profile_dir = resolve_private_storage_layout().browser_profile_dir
            ico_path = os.path.join(resolve_static_dir(), "dataog.ico")
            launch_res = open_workbench_maximized(existing["url"], profile_dir=profile_dir, icon_path=ico_path)
            if os.name == "nt" and launch_res.get("mode") == "firefox_app":
                # 留出短暂时间窗口，确保 Windows Firefox 图标/标题注入后台线程完成再退出引导进程
                time.sleep(3.5)
            sys.exit(0)
    port = find_available_port(host, args.port)
    url = f"http://{host}:{port}"

    print("=" * 74)
    print(f"  Data.O.G v{APP_VERSION} — 多功能数据工程与数据治理一体化工作台")
    print("=" * 74)
    if update_bootstrap.is_patch_active():
        base_ver = update_bootstrap.get_runtime_base_version(fallback=APP_VERSION)
        print(f"  [*] 运行增量补丁       : v{APP_VERSION} (底座 v{base_ver}，数字签名校验通过)")
    else:
        patch_state = update_bootstrap.get_active_patch_state()
        if patch_state.get("boot_message"):
            print(f"  [!] 增量状态提示       : {patch_state['boot_message']}")
    if port != args.port:
        print(f"  [!] 提示: 默认端口 {args.port} 已被占用，已自动切换至端口 {port}")
    print(f"  [*] 本地工作台访问地址 : {url}")
    print("  [*] 数据存储架构       : 本地私有保险箱与团队共享工作区已分离就绪")
    print(f"  [*] 浏览器环境提示     : {BROWSER_RECOMMENDATION_NOTICE}")
    print(f"  [*] 建议最低运行版本   : {BROWSER_MIN_VERSION_NOTICE.replace('建议最低运行版本：', '')}")
    print("  [*] 按 Ctrl + C 可安全停止服务并退出。")
    print("=" * 74)
    ui_ok, ui_ver = check_static_ui_version_sync(resolve_static_dir(), APP_VERSION)
    if not ui_ok:
        detected = ui_ver or "旧版/未知"
        print(f"  [!] 警告: 检测到前端静态资源版本 ({detected}) 与程序版本 (v{APP_VERSION}) 不一致！")
        print("  [!] 提示: 请将压缩包中的 DataOG.exe 与 _internal 文件夹一起完整解压覆盖后重试。")

    if getattr(sys, "frozen", False) and args.dev_plugin:
        print("  [!] 安全提示: 生产冻结态客户端仅允许加载已签名 .dogapp 插件，已忽略 --dev-plugin 参数。")
    elif args.dev_plugin:
        print(f"  [*] 开发态热挂插件目录 : {len(args.dev_plugin)} 个")

    app_instance = create_app(dev_plugin_dirs=args.dev_plugin)
    update_bootstrap.mark_boot_healthy()

    if not args.no_shortcut:
        try:
            sc_res = ensure_first_launch_desktop_shortcut(
                app_instance.state.platform_ctx.store,
                app_version=APP_VERSION,
            )
            if sc_res.get("created"):
                print(
                    f"  [*] 首次启动已创建桌面快捷方式 : {sc_res.get('shortcut_name') or 'Data.O.G'}"
                )
        except Exception:
            pass

    config = uvicorn.Config(
        app=app_instance,
        host=host,
        port=port,
        log_level="info",
        log_config=None,
        loop="asyncio",
        http="h11",
        ws="none",
        timeout_graceful_shutdown=3,
    )
    server = uvicorn.Server(config)
    runtime_ctrl = ServerRuntimeController(
        host=host,
        port=port,
        dev_plugins=list(args.dev_plugin or []),
        app_entry_script=os.path.join(_project_root_from_kernel(), "app.py"),
        server=server,
    )
    app_instance.state.server_runtime = runtime_ctrl
    frontend_ready_event = threading.Event()
    app_instance.state.frontend_ready_event = frontend_ready_event

    if not args.no_browser:
        profile_dir = resolve_private_storage_layout().browser_profile_dir
        ico_path = os.path.join(resolve_static_dir(), "dataog.ico")
        browser_thread = threading.Thread(
            target=wait_port_ready_and_open_browser,
            args=(host, port, url),
            kwargs={
                "profile_dir": profile_dir,
                "icon_path": ico_path,
                "frontend_ready_event": frontend_ready_event,
                "auto_hide_console": not bool(args.show_console),
            },
            daemon=True,
        )
        browser_thread.start()

    try:
        server.run()
    finally:
        try:
            app_instance.state.platform_ctx.close()
        except Exception:
            pass

    if runtime_ctrl.restart_requested:
        print("\n[*] 正在重启 Data.O.G 后台服务...")
        restart_cmd = build_restart_command(
            port=port,
            dev_plugins=runtime_ctrl.dev_plugins,
            app_entry_script=runtime_ctrl.app_entry_script,
        )
        execute_process_restart(restart_cmd)
