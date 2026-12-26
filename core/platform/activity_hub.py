"""Data.O.G 全局插件无关 6 层运行态活动感知、心跳租约与同步守护中枢 (core/platform/activity_hub.py).

架构总览（6 层纵深感知，即使外置 `.dogapp` 插件完全不配合也能可靠捕获运行中任务）：
- L1. 显式任务与租约层：`ImportProgressHub` 活跃任务 + 显式 Lease (`acquire_lease`/`heartbeat`/`release_lease`/`track`)
      + 外部运行态 Provider (`GoalRunner`, `DataReconcileEngine` 等)；
- L2. 自动 ASGI 在途 HTTP 与 SSE 长连接追踪：拦截所有非轮询 `/api/*` 写请求、长耗时读请求 (≥0.5s) 与流式 SSE；
      基于 `ContextVar` 实现 `exclude_current_request=True` 与 `category_scope("vcs_sync")` 杜绝自我阻断；
- L3. 平台共享 I/O 作用域钩子：`ConnectionHub` 数据库会话、`LLMHub` 大模型调用、`MetadataHub` 探查（自动继承当前 category）；
- L4. OS 级子进程/Sidecar 感知：复用 `SystemResourceSampler` 自动发现 Rust Sidecar、`cargo` 等工作子进程，自动剔除浏览器与 VCS 子进程；
- L5. 脱管插件后台线程巡检：`threading.enumerate()` + `sys._current_frames()`（0.5s 缓存）将未登记的 `dataog_plugins.*` / `modules.*` 后台线程精准归因至来源插件；
- L6. 前端工作流心跳与静默冷却：接收前端 `POST /api/platform/activity/heartbeat` 租约（TTL 自动过期）与打开窗口信息（仅展示不阻断），
      在忙碌转空闲并度过静默观察窗 (`idle_cooldown_sec`) 后自动唤醒 `idle_listeners` 补跑延后的版本自动同步。
"""

from __future__ import annotations

import collections
import contextlib
import contextvars
import datetime
import re
import sys
import threading
import time
import uuid
from typing import Any, Callable, Deque, Dict, Iterator, List, Optional, Sequence, Set, Tuple

from core.platform.import_progress import ImportProgressHub
from core.platform.resource_sampler import (
    SystemResourceSampler,
    register_global_benign_pid,
    unregister_global_benign_pid,
)

_CURRENT_HTTP_REQ_ID: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "dataog_activity_http_req_id", default=None
)
_CURRENT_CATEGORY: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "dataog_activity_category", default=None
)
_CURRENT_SOURCE: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "dataog_activity_source", default=None
)

_SOURCE_LABELS: Dict[str, str] = {
    "explorer": "数据探查",
    "data_explorer": "数据探查",
    "standard_migrator": "数据落标",
    "standard": "数据落标",
    "cross_comparator": "多维比对",
    "comparator": "多维比对",
    "ddl_translator": "方言转换",
    "polyglot": "方言转换",
    "ai_assistant": "AI 助手",
    "data_migrator": "数据迁移",
    "toolkit": "工具箱",
    "cbhb": "定制工具",
    "platform": "平台底座",
    "settings": "平台底座",
    "vcs_sync": "版本同步",
    "frontend": "工作台",
}

_EXCLUDED_HTTP_PREFIXES: Tuple[str, ...] = (
    "/api/platform/activity",
    "/api/platform/tasks",
    "/api/platform/import-progress",
    "/api/platform/vcs",
    "/api/platform/diagnostics/ping",
    "/api/platform/auth/status",
    "/api/platform/logs",
    "/api/platform/bootstrap",
    "/api/platform/wiki/status",
    "/api/platform/updates/status",
    "/api/health",
    "/health",
)

_MUTATING_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

_IGNORED_THREAD_NAMES = frozenset({"MainThread", "DataOG-VcsAutoSync"})
_IGNORED_THREAD_PREFIXES = ("AnyIO", "uvicorn", "ActivityHub")

_MODULE_PATH_RE = re.compile(r"^/api/(?:modules|plugins)/([a-zA-Z0-9_-]+)(?:/|$)")


def _now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def get_current_http_request_id() -> Optional[str]:
    return _CURRENT_HTTP_REQ_ID.get()


def get_current_activity_category() -> Optional[str]:
    return _CURRENT_CATEGORY.get()


def get_current_activity_source() -> Optional[str]:
    return _CURRENT_SOURCE.get()


def is_excluded_http_path(path: str) -> bool:
    p = str(path or "").strip()
    if not p.startswith("/api/"):
        return True
    for pref in _EXCLUDED_HTTP_PREFIXES:
        if p == pref or p.startswith(pref + "/"):
            return True
    return False


def infer_source_from_path(path: str, header_app: str = "") -> str:
    """从请求路径或 X-DataOG-App 请求头推断归属模块/插件标识."""
    p = str(path or "").strip()
    m = _MODULE_PATH_RE.match(p)
    if m:
        return m.group(1).strip()
    hdr = str(header_app or "").strip()
    if hdr:
        return hdr
    if p == "/api/platform/vcs" or p.startswith("/api/platform/vcs/"):
        return "vcs_sync"
    return "platform"


def _infer_source_from_stack(max_depth: int = 24) -> str:
    """尝试从当前 Python 调用栈识别调用方所属插件或模块（用于后台脱管线程归因）."""
    try:
        frame = sys._getframe(2)
    except Exception:
        return ""
    depth = 0
    while frame is not None and depth < max_depth:
        mod_name = str(frame.f_globals.get("__name__", "") or "")
        if mod_name.startswith("dataog_plugins."):
            parts = mod_name.split(".")
            if len(parts) >= 2 and parts[1]:
                return parts[1]
        elif mod_name.startswith("modules."):
            parts = mod_name.split(".")
            if len(parts) >= 2 and parts[1]:
                return parts[1]
        frame = frame.f_back
        depth += 1
    return ""


class ActivityHub:
    """Data.O.G 全局 6 层运行时活动感知、心跳租约与资源观测中枢."""

    def __init__(
        self,
        *,
        task_progress: Optional[ImportProgressHub] = None,
        resource_sampler: Optional[SystemResourceSampler] = None,
        plugin_hub: Any = None,
        idle_cooldown_sec: float = 5.0,
        http_slow_threshold_sec: float = 0.5,
        thread_scan_ttl_sec: float = 0.5,
        max_recent_tasks: int = 30,
    ) -> None:
        self._lock = threading.RLock()
        self.task_progress: Optional[ImportProgressHub] = task_progress
        self.resource_sampler: SystemResourceSampler = (
            resource_sampler if resource_sampler is not None else SystemResourceSampler()
        )
        self._plugin_hub: Any = plugin_hub
        self.idle_cooldown_sec: float = max(0.0, float(idle_cooldown_sec))
        self.http_slow_threshold_sec: float = max(0.05, float(http_slow_threshold_sec))
        self._thread_scan_ttl_sec: float = max(0.05, float(thread_scan_ttl_sec))

        # L1: 显式租约、历史完成队列、外部活动提供器
        self._leases: Dict[str, Dict[str, Any]] = {}
        self._recent_tasks: Deque[Dict[str, Any]] = collections.deque(maxlen=max(10, int(max_recent_tasks)))
        self._providers: Dict[str, Callable[[], List[Dict[str, Any]]]] = {}
        self._provider_cancel_fns: Dict[str, Callable[[str], bool]] = {}

        # L2: 在途 HTTP & SSE 长连接
        self._http_requests: Dict[str, Dict[str, Any]] = {}

        # L3: 平台共享 I/O 作用域（DB / LLM / Metadata）
        self._io_scopes: Dict[str, Dict[str, Any]] = {}

        # L4: 进程 PID 分类注册表
        self._benign_pids: Set[int] = set()
        self._vcs_pids: Set[int] = set()

        # L5: 后台线程扫描缓存
        self._thread_scan_mono: float = 0.0
        self._thread_scan_cache: List[Dict[str, Any]] = []

        # L6: 前端心跳客户端状态
        self._frontend_clients: Dict[str, Dict[str, Any]] = {}

        # 外部聚合提供器（VCS 守护摘要 / DB 连接池统计）
        self._vcs_guard_provider: Optional[Callable[[], Dict[str, Any]]] = None
        self._db_stats_provider: Optional[Callable[[], Dict[str, Any]]] = None

        # 静默冷却与空闲监听调度状态
        self._idle_listeners: List[Callable[[], None]] = []
        self._was_busy: bool = False
        self._last_busy_mono: Optional[float] = None
        self._idle_timer: Optional[threading.Timer] = None
        self._watchdog_timer: Optional[threading.Timer] = None
        self._closed: bool = False

        if self.task_progress is not None and hasattr(self.task_progress, "add_listener"):
            self.task_progress.add_listener(self._on_task_progress_event)

    # =========================================================================
    # 生命周期与提供器绑定
    # =========================================================================

    def close(self) -> None:
        """优雅释放后台定时器并解除监听."""
        with self._lock:
            self._closed = True
            t_idle = self._idle_timer
            t_watch = self._watchdog_timer
            self._idle_timer = None
            self._watchdog_timer = None
        if t_idle is not None:
            try:
                t_idle.cancel()
            except Exception:
                pass
        if t_watch is not None:
            try:
                t_watch.cancel()
            except Exception:
                pass
        if self.task_progress is not None and hasattr(self.task_progress, "remove_listener"):
            try:
                self.task_progress.remove_listener(self._on_task_progress_event)
            except Exception:
                pass

    def set_plugin_hub(self, plugin_hub: Any) -> None:
        with self._lock:
            self._plugin_hub = plugin_hub

    def set_vcs_guard_provider(self, fn: Optional[Callable[[], Dict[str, Any]]]) -> None:
        with self._lock:
            self._vcs_guard_provider = fn

    def set_db_stats_provider(self, fn: Optional[Callable[[], Dict[str, Any]]]) -> None:
        with self._lock:
            self._db_stats_provider = fn

    def add_idle_listener(self, callback: Callable[[], None]) -> None:
        """注册空闲回调：在系统由忙碌转为无阻断活动且静默冷却期满后触发."""
        if not callable(callback):
            return
        with self._lock:
            if callback not in self._idle_listeners:
                self._idle_listeners.append(callback)

    def remove_idle_listener(self, callback: Callable[[], None]) -> None:
        with self._lock:
            if callback in self._idle_listeners:
                self._idle_listeners.remove(callback)

    def resolve_source_label(self, source: str) -> str:
        raw = str(source or "").strip()
        if not raw:
            return "平台底座"
        low = raw.lower()
        if low in _SOURCE_LABELS:
            return _SOURCE_LABELS[low]
        phub = self._plugin_hub
        if phub is not None:
            try:
                for p in phub.get_active_frontend_plugins() or ():
                    if str(p.get("plugin_id") or "").lower() == low or str(p.get("app_id") or "").lower() == low:
                        title = str(p.get("title") or "").strip()
                        if title:
                            return title
            except Exception:
                pass
        return raw

    # =========================================================================
    # ContextVar 分类作用域（供 VCS 等后台系统避免自我阻断）
    # =========================================================================

    @contextlib.contextmanager
    def category_scope(self, category: str, *, source: str = "") -> Iterator[None]:
        """在当前执行上下文中标记活动类别（例如 `vcs_sync`），使下层 DB/HTTP 活动自动继承该类别."""
        tok_cat = _CURRENT_CATEGORY.set(str(category or "").strip() or None)
        tok_src = _CURRENT_SOURCE.set(str(source or "").strip() or None) if source else None
        try:
            yield
        finally:
            try:
                _CURRENT_CATEGORY.reset(tok_cat)
            except Exception:
                pass
            if tok_src is not None:
                try:
                    _CURRENT_SOURCE.reset(tok_src)
                except Exception:
                    pass

    # =========================================================================
    # L1: 显式任务租约与外部 Provider 注册
    # =========================================================================

    def _on_task_progress_event(self, event_name: str, snap: Dict[str, Any]) -> None:
        if event_name == "start":
            cat = str(snap.get("category") or "task")
            if cat != "vcs_sync":
                self._mark_busy()
        elif event_name in ("finish", "fail", "cancel"):
            self._record_recent(
                {
                    "id": str(snap.get("progress_id") or ""),
                    "layer": "task",
                    "source": str(snap.get("source") or "platform"),
                    "source_label": self.resolve_source_label(str(snap.get("source") or "platform")),
                    "title": str(snap.get("title") or snap.get("stage") or "后台任务"),
                    "status": str(snap.get("status") or "completed"),
                    "stage": str(snap.get("stage") or ""),
                    "detail": str(snap.get("detail") or ""),
                    "elapsed_sec": float(snap.get("elapsed_sec") or 0.0),
                    "finished_at": str(snap.get("finished_at") or _now_iso()),
                    "error": str(snap.get("error") or ""),
                }
            )
            self._evaluate_idle_transition()

    def _record_recent(self, entry: Dict[str, Any]) -> None:
        with self._lock:
            self._recent_tasks.appendleft(entry)

    def acquire_lease(
        self,
        *,
        source: str,
        title: str,
        stage: str = "",
        detail: str = "",
        category: str = "lease",
        blocking: bool = True,
        ttl_sec: float = 60.0,
        cancel_fn: Optional[Callable[[], Any]] = None,
        source_label: str = "",
        metadata: Optional[Dict[str, Any]] = None,
        lease_id: str = "",
    ) -> str:
        """显式申请一条带 TTL 心跳保活的活动租约，返回 `lease_id`."""
        lid = str(lease_id or "").strip() or f"lease_{uuid.uuid4().hex[:12]}"
        now = time.monotonic()
        eff_ttl = max(1.0, min(86400.0, float(ttl_sec or 60.0)))
        eff_cat = str(category or _CURRENT_CATEGORY.get() or "lease").strip() or "lease"
        eff_src = str(source or _CURRENT_SOURCE.get() or "platform").strip() or "platform"
        eff_label = str(source_label or "").strip() or self.resolve_source_label(eff_src)
        with self._lock:
            self._leases[lid] = {
                "id": lid,
                "source": eff_src,
                "source_label": eff_label,
                "title": str(title or "运行中任务").strip(),
                "stage": str(stage or "").strip(),
                "detail": str(detail or "").strip(),
                "percent": None,
                "category": eff_cat,
                "blocking": bool(blocking),
                "ttl_sec": eff_ttl,
                "started_mono": now,
                "started_at": _now_iso(),
                "expires_mono": now + eff_ttl,
                "cancel_fn": cancel_fn,
                "thread_ident": threading.get_ident(),
                "http_req_id": _CURRENT_HTTP_REQ_ID.get(),
                "metadata": dict(metadata or {}),
            }
        if blocking and eff_cat != "vcs_sync":
            self._mark_busy()
            self._ensure_watchdog_if_needed(delay_sec=min(eff_ttl + 0.05, 1.0))
        return lid

    def heartbeat(
        self,
        lease_id: str,
        *,
        stage: Optional[str] = None,
        detail: Optional[str] = None,
        percent: Optional[float] = None,
        ttl_sec: Optional[float] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """续期已申请的活动租约并可选更新阶段、进度与详情."""
        lid = str(lease_id or "").strip()
        if not lid:
            return None
        now = time.monotonic()
        with self._lock:
            self._prune_expired_leases_locked(now)
            rec = self._leases.get(lid)
            if rec is None:
                return None
            if ttl_sec is not None:
                rec["ttl_sec"] = max(1.0, min(86400.0, float(ttl_sec)))
            rec["expires_mono"] = now + float(rec["ttl_sec"])
            if stage is not None:
                rec["stage"] = str(stage).strip()
            if detail is not None:
                rec["detail"] = str(detail).strip()
            if percent is not None:
                try:
                    rec["percent"] = round(max(0.0, min(100.0, float(percent))), 1)
                except (TypeError, ValueError):
                    pass
            if metadata:
                rec["metadata"].update(dict(metadata))
            return self._format_lease_locked(rec, now)

    def release_lease(
        self,
        lease_id: str,
        *,
        status: str = "completed",
        detail: str = "",
        error: str = "",
    ) -> bool:
        """主动释放活动租约并归档至最近完成队列."""
        lid = str(lease_id or "").strip()
        if not lid:
            return False
        now = time.monotonic()
        with self._lock:
            rec = self._leases.pop(lid, None)
        if rec is None:
            return False
        elapsed_sec = round(max(0.0, now - float(rec.get("started_mono", now))), 2)
        self._record_recent(
            {
                "id": lid,
                "layer": "lease",
                "source": rec["source"],
                "source_label": rec["source_label"],
                "title": rec["title"],
                "status": str(status or "completed"),
                "stage": str(rec.get("stage") or ("已完成" if status == "completed" else status)),
                "detail": str(detail or rec.get("detail") or ""),
                "elapsed_sec": elapsed_sec,
                "finished_at": _now_iso(),
                "error": str(error or ""),
            }
        )
        self._evaluate_idle_transition()
        return True

    @contextlib.contextmanager
    def track(
        self,
        *,
        source: str,
        title: str,
        stage: str = "",
        detail: str = "",
        category: str = "lease",
        blocking: bool = True,
        ttl_sec: float = 3600.0,
        cancel_fn: Optional[Callable[[], Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Iterator[str]:
        """上下文管理器形式的显式活动追踪，退出时自动释放租约并记入完成记录."""
        lid = self.acquire_lease(
            source=source,
            title=title,
            stage=stage,
            detail=detail,
            category=category,
            blocking=blocking,
            ttl_sec=ttl_sec,
            cancel_fn=cancel_fn,
            metadata=metadata,
        )
        try:
            yield lid
        except BaseException as exc:
            self.release_lease(lid, status="failed", error=str(exc))
            raise
        else:
            self.release_lease(lid, status="completed")

    def register_provider(
        self,
        name: str,
        fn: Callable[[], List[Dict[str, Any]]],
        *,
        cancel_fn: Optional[Callable[[str], bool]] = None,
    ) -> None:
        """注册外部自定义运行态活动提供器（如 GoalRunner / DataReconcileEngine），零耦合接入全局监控."""
        key = str(name or "").strip()
        if not key or not callable(fn):
            return
        with self._lock:
            self._providers[key] = fn
            if callable(cancel_fn):
                self._provider_cancel_fns[key] = cancel_fn
            else:
                self._provider_cancel_fns.pop(key, None)

    def unregister_provider(self, name: str) -> None:
        key = str(name or "").strip()
        with self._lock:
            self._providers.pop(key, None)
            self._provider_cancel_fns.pop(key, None)

    def notify_activity_started(self, category: str = "task") -> None:
        """供外部 Provider 在拉起后台线程时主动通知进入忙碌态."""
        if str(category or "") != "vcs_sync":
            self._mark_busy()

    def notify_activity_ended(self) -> None:
        """供外部 Provider 在后台线程结束时立即触发空闲冷却检测."""
        self._evaluate_idle_transition()

    # =========================================================================
    # L2: 自动 ASGI 在途 HTTP 与 SSE 流式请求追踪
    # =========================================================================

    def begin_http_request(
        self,
        *,
        method: str,
        path: str,
        source: str = "",
        header_app: str = "",
        trace_id: str = "",
    ) -> Tuple[Optional[str], Optional[contextvars.Token]]:
        """在 ASGI 中间件入口调用：追踪非轮询 `/api/*` 在途请求并绑定 ContextVar."""
        clean_path = str(path or "").strip()
        if is_excluded_http_path(clean_path):
            return None, None

        clean_method = str(method or "GET").strip().upper()
        req_id = f"http:{trace_id or uuid.uuid4().hex[:12]}"
        eff_source = str(source or "").strip() or infer_source_from_path(clean_path, header_app)
        now = time.monotonic()
        is_mut = clean_method in _MUTATING_HTTP_METHODS
        with self._lock:
            self._http_requests[req_id] = {
                "id": req_id,
                "method": clean_method,
                "path": clean_path,
                "source": eff_source,
                "source_label": self.resolve_source_label(eff_source),
                "started_mono": now,
                "started_at": _now_iso(),
                "is_streaming": False,
                "is_mutating": is_mut,
                "category": "vcs_sync" if eff_source == "vcs_sync" else "http",
                "thread_ident": threading.get_ident(),
            }
        tok = _CURRENT_HTTP_REQ_ID.set(req_id)
        if is_mut and eff_source != "vcs_sync":
            self._mark_busy()
        return req_id, tok

    def mark_http_streaming(self, req_id: Optional[str]) -> None:
        """将已进入 `StreamingResponse` / SSE 阶段的请求标记为流式活跃，直到流关闭."""
        if not req_id:
            return
        with self._lock:
            rec = self._http_requests.get(req_id)
            if rec is not None:
                rec["is_streaming"] = True
                if rec.get("category") != "vcs_sync":
                    self._mark_busy_locked()

    def end_http_request(
        self,
        req_id: Optional[str],
        ctx_token: Optional[contextvars.Token] = None,
    ) -> None:
        """结束在途 HTTP/SSE 追踪并恢复 ContextVar."""
        if ctx_token is not None:
            try:
                _CURRENT_HTTP_REQ_ID.reset(ctx_token)
            except Exception:
                pass
        if not req_id:
            return
        with self._lock:
            removed = self._http_requests.pop(req_id, None)
        if removed is not None:
            self._evaluate_idle_transition()

    # =========================================================================
    # L3: 平台共享 I/O 作用域（DB / LLM / Metadata）
    # =========================================================================

    @contextlib.contextmanager
    def io_scope(
        self,
        kind: str,
        *,
        source: str = "",
        detail: str = "",
        category: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Iterator[str]:
        """追踪平台级 DB/LLM/Metadata 活跃 I/O 作用域（自动继承 `category_scope` 防 VCS 自我阻断）."""
        io_id = f"io:{kind}:{uuid.uuid4().hex[:10]}"
        eff_cat = str(category if category is not None else (_CURRENT_CATEGORY.get() or kind or "io")).strip()
        eff_src = (
            str(source or "").strip()
            or str(_CURRENT_SOURCE.get() or "").strip()
            or _infer_source_from_stack()
            or "platform"
        )
        req_id = _CURRENT_HTTP_REQ_ID.get()
        if eff_src == "platform" and req_id:
            with self._lock:
                req_rec = self._http_requests.get(req_id)
                if req_rec is not None and req_rec.get("source"):
                    eff_src = str(req_rec["source"])

        kind_titles = {
            "db": "数据库会话执行",
            "query": "SQL 查询执行",
            "llm": "AI 大模型推理",
            "metadata": "库表元数据探查",
        }
        title = kind_titles.get(str(kind or "").lower(), f"{kind} 执行中")
        now = time.monotonic()
        with self._lock:
            self._io_scopes[io_id] = {
                "id": io_id,
                "kind": str(kind or "io").lower(),
                "source": eff_src,
                "source_label": self.resolve_source_label(eff_src),
                "title": title,
                "detail": str(detail or "").strip(),
                "category": eff_cat,
                "started_mono": now,
                "started_at": _now_iso(),
                "thread_ident": threading.get_ident(),
                "http_req_id": req_id,
                "metadata": dict(metadata or {}),
            }
        if eff_cat != "vcs_sync":
            self._mark_busy()
        try:
            yield io_id
        finally:
            with self._lock:
                self._io_scopes.pop(io_id, None)
            self._evaluate_idle_transition()

    # =========================================================================
    # L4: 子进程 PID 注册（良性浏览器 & VCS 同步自身进程）
    # =========================================================================

    def register_benign_pid(self, pid: Optional[int]) -> None:
        if pid is None:
            return
        try:
            ival = int(pid)
        except (TypeError, ValueError):
            return
        if ival <= 0:
            return
        with self._lock:
            self._benign_pids.add(ival)
        register_global_benign_pid(ival)

    def register_vcs_pid(self, pid: Optional[int]) -> None:
        if pid is None:
            return
        try:
            ival = int(pid)
        except (TypeError, ValueError):
            return
        if ival <= 0:
            return
        with self._lock:
            self._vcs_pids.add(ival)

    def unregister_pid(self, pid: Optional[int]) -> None:
        if pid is None:
            return
        try:
            ival = int(pid)
        except (TypeError, ValueError):
            return
        with self._lock:
            self._benign_pids.discard(ival)
            self._vcs_pids.discard(ival)
        unregister_global_benign_pid(ival)

    # =========================================================================
    # L6: 前端心跳与打开应用窗口同步
    # =========================================================================

    def ingest_frontend_heartbeat(
        self,
        *,
        client_id: str,
        active_leases: Optional[Sequence[Dict[str, Any]]] = None,
        open_apps: Optional[Sequence[Dict[str, Any]]] = None,
        ttl_sec: float = 15.0,
    ) -> Dict[str, Any]:
        """接收前端工作流心跳：active_leases 带 TTL 过期可保护同步，open_apps 严格仅作展示不阻断."""
        cid = str(client_id or "").strip() or "default"
        now = time.monotonic()
        eff_ttl = max(3.0, min(120.0, float(ttl_sec or 15.0)))

        now_wall = time.time()
        norm_leases: List[Dict[str, Any]] = []
        has_blocking_fe = False
        for raw in (active_leases or ()):
            if not isinstance(raw, dict):
                continue
            lid = str(raw.get("id") or raw.get("lease_id") or "").strip()
            if not lid:
                continue
            src = str(raw.get("source") or "frontend").strip() or "frontend"
            blk = bool(raw.get("blocking", True))
            if blk:
                has_blocking_fe = True
            raw_started = raw.get("started_at")
            elapsed_val = raw.get("elapsed_sec")
            if elapsed_val is not None:
                eff_elapsed = round(max(0.0, float(elapsed_val)), 2)
            elif isinstance(raw_started, (int, float)) and raw_started > 0:
                started_sec = float(raw_started) / 1000.0 if float(raw_started) > 1e11 else float(raw_started)
                eff_elapsed = round(max(0.0, now_wall - started_sec), 2)
            else:
                eff_elapsed = 0.0
            if isinstance(raw_started, (int, float)) and raw_started > 0:
                started_sec = float(raw_started) / 1000.0 if float(raw_started) > 1e11 else float(raw_started)
                started_iso = datetime.datetime.fromtimestamp(started_sec).isoformat(timespec="seconds")
            else:
                started_iso = str(raw_started or _now_iso())
            norm_leases.append(
                {
                    "id": lid,
                    "source": src,
                    "source_label": str(raw.get("source_label") or "").strip() or self.resolve_source_label(src),
                    "title": str(raw.get("title") or "前端工作流").strip(),
                    "stage": str(raw.get("stage") or "执行中").strip(),
                    "detail": str(raw.get("detail") or "").strip(),
                    "percent": raw.get("percent"),
                    "started_at": started_iso,
                    "elapsed_sec": eff_elapsed,
                    "category": str(raw.get("category") or "frontend").strip() or "frontend",
                    "blocking": blk,
                    "cancellable": bool(raw.get("cancellable", False)),
                    "metadata": dict(raw.get("metadata") or {}),
                }
            )

        norm_apps: List[Dict[str, Any]] = []
        for raw in (open_apps or ()):
            if not isinstance(raw, dict):
                continue
            app_id = str(raw.get("app_id") or raw.get("id") or "").strip()
            if not app_id:
                continue
            focused = bool(raw.get("focused", False))
            minimized = bool(raw.get("minimized", False))
            raw_state = str(raw.get("state") or "").strip()
            if not raw_state:
                raw_state = "active" if focused else ("minimized" if minimized else "open")
            elif raw_state == "active":
                focused = True
            elif raw_state == "minimized":
                minimized = True
            norm_apps.append(
                {
                    "app_id": app_id,
                    "title": str(raw.get("title") or self.resolve_source_label(app_id)),
                    "state": raw_state,
                    "focused": focused,
                    "minimized": minimized,
                    "summary": str(raw.get("summary") or ""),
                    "opened_at": raw.get("opened_at"),
                    "elapsed_sec": max(0.0, float(raw.get("elapsed_sec") or 0.0)),
                }
            )

        with self._lock:
            self._frontend_clients[cid] = {
                "client_id": cid,
                "updated_mono": now,
                "expires_mono": now + eff_ttl,
                "ttl_sec": eff_ttl,
                "leases": norm_leases,
                "open_apps": norm_apps,
            }
            self._prune_expired_frontend_locked(now)

        if has_blocking_fe:
            self._mark_busy()
            self._ensure_watchdog_if_needed(delay_sec=min(eff_ttl + 0.05, 1.0))
        else:
            self._evaluate_idle_transition()

        return self.get_summary()

    # =========================================================================
    # 内部清理、L5 脱管线程扫描与 6 层统一归并
    # =========================================================================

    def _prune_expired_leases_locked(self, now: float) -> None:
        expired_ids = [lid for lid, rec in self._leases.items() if now >= float(rec.get("expires_mono", 0.0))]
        for lid in expired_ids:
            rec = self._leases.pop(lid, None)
            if rec is not None:
                elapsed = round(max(0.0, now - float(rec.get("started_mono", now))), 2)
                self._recent_tasks.appendleft(
                    {
                        "id": lid,
                        "layer": "lease",
                        "source": rec["source"],
                        "source_label": rec["source_label"],
                        "title": rec["title"],
                        "status": "expired",
                        "stage": "心跳超时释放",
                        "detail": str(rec.get("detail") or ""),
                        "elapsed_sec": elapsed,
                        "finished_at": _now_iso(),
                        "error": "",
                    }
                )

    def _prune_expired_frontend_locked(self, now: float) -> None:
        expired = [cid for cid, rec in self._frontend_clients.items() if now >= float(rec.get("expires_mono", 0.0))]
        for cid in expired:
            self._frontend_clients.pop(cid, None)

    @staticmethod
    def _format_lease_locked(rec: Dict[str, Any], now: float) -> Dict[str, Any]:
        return {
            "id": rec["id"],
            "layer": "lease",
            "source": rec["source"],
            "source_label": rec["source_label"],
            "title": rec["title"],
            "stage": rec.get("stage") or "",
            "detail": rec.get("detail") or "",
            "percent": rec.get("percent"),
            "started_at": rec["started_at"],
            "elapsed_sec": round(max(0.0, now - float(rec.get("started_mono", now))), 2),
            "category": rec["category"],
            "blocking": bool(rec.get("blocking", True)),
            "cancellable": callable(rec.get("cancel_fn")),
            "metadata": dict(rec.get("metadata") or {}),
        }

    def _scan_rogue_threads(
        self,
        now: float,
        tracked_thread_idents: Set[int],
        *,
        force: bool = False,
    ) -> List[Dict[str, Any]]:
        """L5: 轻量巡检未登记的 `dataog_plugins.*` / `modules.*` 后台线程（0.5s 缓存，零误报）."""
        with self._lock:
            if not force and (now - self._thread_scan_mono) < self._thread_scan_ttl_sec:
                return [
                    dict(item)
                    for item in self._thread_scan_cache
                    if int((item.get("metadata") or {}).get("thread_ident") or 0) not in tracked_thread_idents
                ]

        cur_ident = threading.get_ident()
        try:
            frames = sys._current_frames()
        except Exception:
            frames = {}

        found: List[Dict[str, Any]] = []
        for thr in threading.enumerate():
            tid = thr.ident
            if tid is None or tid == cur_ident or not thr.is_alive():
                continue
            tname = str(thr.name or "")
            if tname in _IGNORED_THREAD_NAMES or tname.startswith(_IGNORED_THREAD_PREFIXES):
                continue
            frame = frames.get(tid)
            if frame is None:
                continue

            # 向上追溯调用栈，查找是否执行插件/业务模块代码
            matched_source = ""
            matched_kind = ""
            f: Any = frame
            steps = 0
            while f is not None and steps < 64:
                mod_name = str(f.f_globals.get("__name__", "") or "")
                if mod_name.startswith("dataog_plugins."):
                    parts = mod_name.split(".")
                    if len(parts) >= 2 and parts[1]:
                        matched_source = parts[1]
                        matched_kind = "plugin_thread"
                        break
                elif mod_name.startswith("modules."):
                    parts = mod_name.split(".")
                    if len(parts) >= 2 and parts[1]:
                        matched_source = parts[1]
                        matched_kind = "module_thread"
                        break
                f = f.f_back
                steps += 1

            if not matched_source:
                continue

            found.append(
                {
                    "id": f"thread:{tid}",
                    "layer": "thread",
                    "source": matched_source,
                    "source_label": self.resolve_source_label(matched_source),
                    "title": f"后台任务线程 ({tname or matched_source})",
                    "stage": "运行中",
                    "detail": f"检测到 {self.resolve_source_label(matched_source)} 活跃工作线程",
                    "percent": None,
                    "started_at": _now_iso(),
                    "elapsed_sec": 0.0,
                    "category": matched_kind or "plugin_thread",
                    "blocking": True,
                    "cancellable": False,
                    "metadata": {"thread_ident": tid, "thread_name": tname},
                }
            )

        with self._lock:
            self._thread_scan_mono = now
            self._thread_scan_cache = list(found)

        return [
            dict(item)
            for item in found
            if int((item.get("metadata") or {}).get("thread_ident") or 0) not in tracked_thread_idents
        ]

    def _collect_all_activities(
        self,
        *,
        exclude_current_request: bool = False,
        include_resources: bool = False,
        force_sample: bool = False,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Optional[Dict[str, Any]], Dict[str, int]]:
        """聚合全部 6 层运行态活动，返回 `(items, open_apps, resource_snapshot, counters)`."""
        now = time.monotonic()
        cur_req_id = _CURRENT_HTTP_REQ_ID.get() if exclude_current_request else None

        items: List[Dict[str, Any]] = []
        tracked_thread_idents: Set[int] = set()
        linked_http_req_ids: Set[str] = set()
        seen_ids: Set[str] = set()

        active_db_sessions = 0
        active_llm_calls = 0

        # --- L1a: ImportProgressHub 活跃任务 ---
        if self.task_progress is not None and hasattr(self.task_progress, "list_active"):
            try:
                for t in self.task_progress.list_active():
                    tid = str(t.get("progress_id") or "")
                    if not tid or tid in seen_ids:
                        continue
                    seen_ids.add(tid)
                    meta = dict(t.get("metadata") or {})
                    if meta.get("http_req_id"):
                        linked_http_req_ids.add(str(meta["http_req_id"]))
                    if meta.get("thread_ident"):
                        try:
                            tracked_thread_idents.add(int(meta["thread_ident"]))
                        except (TypeError, ValueError):
                            pass
                    src = str(t.get("source") or "platform").strip() or "platform"
                    items.append(
                        {
                            "id": tid,
                            "layer": "task",
                            "source": src,
                            "source_label": self.resolve_source_label(src),
                            "title": str(t.get("title") or t.get("stage") or "后台任务"),
                            "stage": str(t.get("stage") or "执行中"),
                            "detail": str(t.get("detail") or ""),
                            "percent": t.get("percent"),
                            "started_at": str(t.get("started_at") or _now_iso()),
                            "elapsed_sec": float(t.get("elapsed_sec") or 0.0),
                            "category": str(t.get("category") or "task"),
                            "blocking": True,
                            "cancellable": True,
                            "metadata": meta,
                        }
                    )
            except Exception:
                pass

        # --- L1b: 显式 Lease ---
        with self._lock:
            self._prune_expired_leases_locked(now)
            for rec in self._leases.values():
                lid = str(rec["id"])
                if lid in seen_ids:
                    continue
                seen_ids.add(lid)
                if rec.get("thread_ident"):
                    tracked_thread_idents.add(int(rec["thread_ident"]))
                if rec.get("http_req_id"):
                    linked_http_req_ids.add(str(rec["http_req_id"]))
                items.append(self._format_lease_locked(rec, now))
            providers_copy = list(self._providers.items())
            http_copy = [dict(v) for v in self._http_requests.values()]
            io_copy = [dict(v) for v in self._io_scopes.values()]
            self._prune_expired_frontend_locked(now)
            fe_copy = [dict(v) for v in self._frontend_clients.values()]
            benign_copy = set(self._benign_pids)
            vcs_copy = set(self._vcs_pids)
            vcs_guard_fn = self._vcs_guard_provider

        # --- L1c: 外部运行态 Provider (GoalRunner / DataReconcileEngine 等) ---
        for pname, pfn in providers_copy:
            try:
                provided = pfn() or ()
            except Exception:
                provided = ()
            for raw in provided:
                if not isinstance(raw, dict):
                    continue
                pid = str(raw.get("id") or "").strip()
                if not pid or pid in seen_ids:
                    continue
                seen_ids.add(pid)
                meta = dict(raw.get("metadata") or {})
                meta.setdefault("provider", pname)
                if raw.get("thread_ident") or meta.get("thread_ident"):
                    try:
                        tracked_thread_idents.add(int(raw.get("thread_ident") or meta.get("thread_ident")))
                    except (TypeError, ValueError):
                        pass
                src = str(raw.get("source") or pname).strip() or pname
                items.append(
                    {
                        "id": pid,
                        "layer": str(raw.get("layer") or "task"),
                        "source": src,
                        "source_label": str(raw.get("source_label") or "").strip() or self.resolve_source_label(src),
                        "title": str(raw.get("title") or "后台任务"),
                        "stage": str(raw.get("stage") or "运行中"),
                        "detail": str(raw.get("detail") or ""),
                        "percent": raw.get("percent"),
                        "started_at": str(raw.get("started_at") or _now_iso()),
                        "elapsed_sec": round(max(0.0, float(raw.get("elapsed_sec") or 0.0)), 2),
                        "category": str(raw.get("category") or "task"),
                        "blocking": bool(raw.get("blocking", True)),
                        "cancellable": bool(raw.get("cancellable", pname in self._provider_cancel_fns)),
                        "metadata": meta,
                    }
                )

        # --- L2: 在途 HTTP & SSE 请求 ---
        for h in http_copy:
            hid = str(h["id"])
            if cur_req_id and hid == cur_req_id:
                continue
            if h.get("thread_ident"):
                tracked_thread_idents.add(int(h["thread_ident"]))
            elapsed = round(max(0.0, now - float(h.get("started_mono", now))), 2)
            is_stream = bool(h.get("is_streaming"))
            is_mut = bool(h.get("is_mutating"))
            blocking = is_mut or is_stream or (elapsed >= self.http_slow_threshold_sec)
            # 若该非流式请求已关联 L1 显式任务，则避免重复展示冗余 HTTP 行
            if hid in linked_http_req_ids and not is_stream:
                continue
            if not blocking:
                continue
            layer = "stream" if is_stream else "http"
            items.append(
                {
                    "id": hid,
                    "layer": layer,
                    "source": h["source"],
                    "source_label": h["source_label"],
                    "title": f"{'实时流' if is_stream else h['method']} {h['path']}",
                    "stage": "流式连接中" if is_stream else "请求执行中",
                    "detail": f"{h['method']} {h['path']}",
                    "percent": None,
                    "started_at": h["started_at"],
                    "elapsed_sec": elapsed,
                    "category": h["category"],
                    "blocking": True,
                    "cancellable": False,
                    "metadata": {"method": h["method"], "path": h["path"], "is_streaming": is_stream},
                }
            )

        # --- L3: 平台共享 I/O 作用域 (DB / LLM / Metadata) ---
        l1_req_or_threads = set(linked_http_req_ids)
        for io in io_copy:
            kind = str(io.get("kind") or "io")
            if kind in ("db", "query"):
                active_db_sessions += 1
            elif kind == "llm":
                active_llm_calls += 1
            if io.get("thread_ident"):
                tracked_thread_idents.add(int(io["thread_ident"]))

            io_req_id = io.get("http_req_id")
            if cur_req_id and io_req_id == cur_req_id:
                continue
            # 若已存在同请求的 L1 显式任务，则保留计数器汇总而不重复堆砌子 I/O 行
            if io_req_id and str(io_req_id) in l1_req_or_threads:
                continue
            elapsed = round(max(0.0, now - float(io.get("started_mono", now))), 2)
            items.append(
                {
                    "id": io["id"],
                    "layer": "io",
                    "source": io["source"],
                    "source_label": io["source_label"],
                    "title": io["title"],
                    "stage": "执行中",
                    "detail": io.get("detail") or "",
                    "percent": None,
                    "started_at": io["started_at"],
                    "elapsed_sec": elapsed,
                    "category": io["category"],
                    "blocking": True,
                    "cancellable": False,
                    "metadata": {"kind": kind, **dict(io.get("metadata") or {})},
                }
            )

        # --- L4: OS 子进程 / Sidecar ---
        vcs_active = bool(vcs_copy)
        if not vcs_active and callable(vcs_guard_fn):
            try:
                vg = vcs_guard_fn() or {}
                vcs_active = bool(vg.get("busy"))
            except Exception:
                pass
        res_snap = self.resource_sampler.sample(
            force=force_sample,
            benign_pids=benign_copy,
            vcs_pids=vcs_copy,
            vcs_active=vcs_active,
            record_history=include_resources,
        )
        worker_child_count = 0
        for ch in res_snap.get("children") or ():
            if not ch.get("blocking"):
                continue
            worker_child_count += 1
            cpid = int(ch["pid"])
            cname = str(ch.get("name") or f"pid-{cpid}")
            src = "data_migrator" if "migrator" in cname.lower() else "platform"
            rss_mb = round(int(ch.get("rss_bytes") or 0) / (1024.0 * 1024.0), 1)
            items.append(
                {
                    "id": f"proc:{cpid}",
                    "layer": "process",
                    "source": src,
                    "source_label": self.resolve_source_label(src),
                    "title": f"工作子进程 · {cname}",
                    "stage": f"PID {cpid}",
                    "detail": f"CPU {ch.get('cpu_percent', 0.0)}% · 内存 {rss_mb} MB",
                    "percent": None,
                    "started_at": str(res_snap.get("sampled_at") or _now_iso()),
                    "elapsed_sec": 0.0,
                    "category": "worker_process",
                    "blocking": True,
                    "cancellable": False,
                    "metadata": {"pid": cpid, "ppid": ch.get("ppid"), "name": cname, "role": ch.get("role")},
                }
            )

        # --- L5: 脱管插件/模块后台线程 ---
        rogue_threads = self._scan_rogue_threads(now, tracked_thread_idents, force=force_sample)
        items.extend(rogue_threads)

        # --- L6: 前端心跳租约 & 打开窗口（open_apps 严格不阻断） ---
        open_apps_by_id: Dict[str, Dict[str, Any]] = {}
        for cli in fe_copy:
            cid = str(cli["client_id"])
            for fl in cli.get("leases") or ():
                fid = f"fe:{cid}:{fl['id']}"
                if fid in seen_ids or fl["id"] in seen_ids:
                    continue
                seen_ids.add(fid)
                items.append(
                    {
                        "id": fid,
                        "layer": "frontend",
                        "source": fl["source"],
                        "source_label": fl["source_label"],
                        "title": fl["title"],
                        "stage": fl.get("stage") or "执行中",
                        "detail": fl.get("detail") or "",
                        "percent": fl.get("percent"),
                        "started_at": fl.get("started_at") or _now_iso(),
                        "elapsed_sec": fl.get("elapsed_sec") or 0.0,
                        "category": fl.get("category") or "frontend",
                        "blocking": bool(fl.get("blocking", True)),
                        "cancellable": False,
                        "metadata": {"client_id": cid, "local_id": fl["id"], **dict(fl.get("metadata") or {})},
                    }
                )
            for app_item in cli.get("open_apps") or ():
                aid = str(app_item["app_id"])
                prev = open_apps_by_id.get(aid)
                if prev is None or app_item.get("state") == "active":
                    open_apps_by_id[aid] = dict(app_item)

        open_apps = list(open_apps_by_id.values())
        counters = {
            "active_db_sessions": active_db_sessions,
            "active_llm_calls": active_llm_calls,
            "worker_child_count": worker_child_count,
            "open_app_count": len(open_apps),
        }
        return items, open_apps, (res_snap if include_resources else None), counters

    # =========================================================================
    # 静默冷却与空闲监听机制
    # =========================================================================

    def _mark_busy_locked(self) -> None:
        self._was_busy = True
        self._last_busy_mono = None
        if self._idle_timer is not None:
            try:
                self._idle_timer.cancel()
            except Exception:
                pass
            self._idle_timer = None

    def _mark_busy(self) -> None:
        with self._lock:
            self._mark_busy_locked()

    def _ensure_watchdog_if_needed(self, delay_sec: float = 0.5) -> None:
        with self._lock:
            if self._closed or not self._idle_listeners or not self._was_busy:
                return
            if self._watchdog_timer is not None and self._watchdog_timer.is_alive():
                return
            wait = max(0.05, float(delay_sec))
            t = threading.Timer(wait, self._watchdog_tick)
            t.name = "ActivityHub-Watchdog"
            t.daemon = True
            self._watchdog_timer = t
            t.start()

    def _watchdog_tick(self) -> None:
        with self._lock:
            self._watchdog_timer = None
            if self._closed:
                return
        self._evaluate_idle_transition()

    def _evaluate_idle_transition(self) -> None:
        """检查是否已脱离忙碌态；若空闲则启动冷却计时器，冷却结束后触发全部 idle_listeners."""
        with self._lock:
            if self._closed or not self._was_busy:
                return
        items, _, _, _ = self._collect_all_activities(
            exclude_current_request=False,
            include_resources=False,
            force_sample=True,
        )
        still_busy = any(
            bool(it.get("blocking")) and str(it.get("category") or "") != "vcs_sync"
            for it in items
        )
        if still_busy:
            with self._lock:
                self._mark_busy_locked()
            self._ensure_watchdog_if_needed(delay_sec=0.5)
            return

        now = time.monotonic()
        fire_now: List[Callable[[], None]] = []
        with self._lock:
            if self._closed or not self._was_busy:
                return
            if self._last_busy_mono is None:
                self._last_busy_mono = now
            remaining = self.idle_cooldown_sec - (now - self._last_busy_mono)
            if remaining <= 0.0:
                self._was_busy = False
                self._last_busy_mono = None
                if self._idle_timer is not None:
                    try:
                        self._idle_timer.cancel()
                    except Exception:
                        pass
                    self._idle_timer = None
                fire_now = list(self._idle_listeners)
            else:
                if self._idle_timer is None or not self._idle_timer.is_alive():
                    t = threading.Timer(remaining + 0.01, self._on_cooldown_timer)
                    t.name = "ActivityHub-IdleCooldown"
                    t.daemon = True
                    self._idle_timer = t
                    t.start()

        for cb in fire_now:
            try:
                cb()
            except Exception:
                pass

    def _on_cooldown_timer(self) -> None:
        with self._lock:
            self._idle_timer = None
            if self._closed:
                return
        self._evaluate_idle_transition()

    def _compute_cooldown_state(
        self,
        *,
        raw_blocking: bool,
        include_cooldown: bool,
        non_vcs_raw_blocking: bool,
    ) -> Tuple[bool, float]:
        """更新忙碌/冷却状态并返回 `(in_cooldown, cooldown_remaining_sec)`."""
        now = time.monotonic()
        fire_listeners: List[Callable[[], None]] = []
        in_cooldown = False
        remaining = 0.0

        with self._lock:
            if non_vcs_raw_blocking:
                self._mark_busy_locked()
                if self._idle_listeners and not self._closed:
                    if self._watchdog_timer is None or not self._watchdog_timer.is_alive():
                        t = threading.Timer(0.5, self._watchdog_tick)
                        t.name = "ActivityHub-Watchdog"
                        t.daemon = True
                        self._watchdog_timer = t
                        t.start()
            elif self._was_busy:
                if self._last_busy_mono is None:
                    self._last_busy_mono = now
                rem = self.idle_cooldown_sec - (now - self._last_busy_mono)
                if rem <= 0.0:
                    self._was_busy = False
                    self._last_busy_mono = None
                    if self._idle_timer is not None:
                        try:
                            self._idle_timer.cancel()
                        except Exception:
                            pass
                        self._idle_timer = None
                    fire_listeners = list(self._idle_listeners)
                else:
                    if include_cooldown and not raw_blocking:
                        in_cooldown = True
                        remaining = round(rem, 2)
                    if not self._closed and (self._idle_timer is None or not self._idle_timer.is_alive()):
                        t = threading.Timer(rem + 0.01, self._on_cooldown_timer)
                        t.name = "ActivityHub-IdleCooldown"
                        t.daemon = True
                        self._idle_timer = t
                        t.start()

        for cb in fire_listeners:
            try:
                cb()
            except Exception:
                pass

        return in_cooldown, remaining

    # =========================================================================
    # 对外核心查询、阻断判断与取消接口
    # =========================================================================

    @staticmethod
    def _build_reason(blocking_items: Sequence[Dict[str, Any]], in_cooldown: bool, cooldown_rem: float) -> str:
        if blocking_items:
            first = blocking_items[0]
            lbl = first.get("source_label") or first.get("source") or "后台"
            title = first.get("title") or "运行中任务"
            if len(blocking_items) == 1:
                return f"[{lbl}] {title} 正在运行"
            return f"当前有 {len(blocking_items)} 项运行中任务（含 [{lbl}] {title}）"
        if in_cooldown:
            return f"任务刚结束，正在静默稳定窗口内（剩余 {cooldown_rem:.1f}s）"
        return ""

    def get_blocking_summary(
        self,
        *,
        exclude_categories: Optional[Set[str]] = None,
        include_cooldown: bool = True,
        exclude_current_request: bool = True,
        force_sample: bool = True,
    ) -> Dict[str, Any]:
        """返回面向版本自动同步守护与人工确认门禁的阻断摘要（默认实时探查子进程，消除 1.5s 缓存盲区）."""
        excl = {str(c) for c in (exclude_categories or set())}
        items, _, _, _ = self._collect_all_activities(
            exclude_current_request=exclude_current_request,
            include_resources=False,
            force_sample=force_sample,
        )
        blocking_items = [
            it for it in items if bool(it.get("blocking")) and str(it.get("category") or "") not in excl
        ]
        non_vcs_blocking = any(
            bool(it.get("blocking")) and str(it.get("category") or "") != "vcs_sync"
            for it in items
        )
        in_cooldown, cooldown_rem = self._compute_cooldown_state(
            raw_blocking=bool(blocking_items),
            include_cooldown=include_cooldown,
            non_vcs_raw_blocking=non_vcs_blocking,
        )
        busy = bool(blocking_items) or in_cooldown
        compact_items = [
            {
                "id": it["id"],
                "layer": it["layer"],
                "source": it["source"],
                "source_label": it["source_label"],
                "title": it["title"],
                "stage": it.get("stage") or "",
                "elapsed_sec": it.get("elapsed_sec") or 0.0,
                "category": it.get("category") or "",
            }
            for it in blocking_items
        ]
        return {
            "busy": busy,
            "in_cooldown": in_cooldown,
            "cooldown_remaining_sec": cooldown_rem,
            "blocking_count": len(blocking_items),
            "reason": self._build_reason(blocking_items, in_cooldown, cooldown_rem),
            "items": compact_items,
        }

    def has_blocking_activity(
        self,
        *,
        exclude_categories: Optional[Set[str]] = None,
        include_cooldown: bool = True,
        exclude_current_request: bool = True,
        force_sample: bool = True,
    ) -> bool:
        """快速判断当前是否存在应延后版本自动同步的运行中活动."""
        return bool(
            self.get_blocking_summary(
                exclude_categories=exclude_categories,
                include_cooldown=include_cooldown,
                exclude_current_request=exclude_current_request,
                force_sample=force_sample,
            )["busy"]
        )

    def _get_vcs_guard_info(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            fn = self._vcs_guard_provider
        if not callable(fn):
            return None
        try:
            res = fn()
            return dict(res) if isinstance(res, dict) else None
        except Exception:
            return None

    def _get_db_pool_info(self, active_db_sessions: int) -> Dict[str, Any]:
        with self._lock:
            fn = self._db_stats_provider
        base = {
            "active_sessions": int(active_db_sessions),
            "active_pooled_connections": 0,
            "warm_ttl_sec": 60.0,
            "pool_hits": 0,
            "pool_misses": 0,
        }
        if callable(fn):
            try:
                stats = fn()
                if isinstance(stats, dict):
                    base.update(stats)
            except Exception:
                pass
        base["active_sessions"] = int(active_db_sessions)
        return base

    def get_summary(self) -> Dict[str, Any]:
        """返回轻量状态摘要（供菜单栏常驻胶囊与高频轮询消费，不含重型资源历史）."""
        items, open_apps, _, counters = self._collect_all_activities(
            exclude_current_request=True,
            include_resources=False,
        )
        blocking_items = [
            it for it in items if bool(it.get("blocking")) and str(it.get("category") or "") != "vcs_sync"
        ]
        in_cooldown, cooldown_rem = self._compute_cooldown_state(
            raw_blocking=bool(blocking_items),
            include_cooldown=True,
            non_vcs_raw_blocking=bool(blocking_items),
        )
        busy = bool(blocking_items) or in_cooldown
        counts_by_layer: Dict[str, int] = {}
        for it in items:
            lyr = str(it.get("layer") or "task")
            counts_by_layer[lyr] = counts_by_layer.get(lyr, 0) + 1

        return {
            "busy": busy,
            "in_cooldown": in_cooldown,
            "cooldown_remaining_sec": cooldown_rem,
            "active_count": len(items),
            "blocking_count": len(blocking_items),
            "reason": self._build_reason(blocking_items, in_cooldown, cooldown_rem),
            "counts_by_layer": counts_by_layer,
            "active_db_sessions": counters["active_db_sessions"],
            "active_llm_calls": counters["active_llm_calls"],
            "worker_child_count": counters["worker_child_count"],
            "open_app_count": len(open_apps),
            "active_tasks": items,
            "items": items,
            "vcs_guard": self._get_vcs_guard_info(),
            "ts": round(time.time(), 3),
        }

    def get_snapshot(
        self,
        *,
        include_resources: bool = True,
        force_sample: bool = False,
    ) -> Dict[str, Any]:
        """返回完整活动监视器快照（含 6 层任务列表、最近完成、打开应用、DB 连接池、VCS 守护与系统资源）."""
        items, open_apps, res_snap, counters = self._collect_all_activities(
            exclude_current_request=True,
            include_resources=include_resources,
            force_sample=force_sample,
        )
        blocking_items = [
            it for it in items if bool(it.get("blocking")) and str(it.get("category") or "") != "vcs_sync"
        ]
        in_cooldown, cooldown_rem = self._compute_cooldown_state(
            raw_blocking=bool(blocking_items),
            include_cooldown=True,
            non_vcs_raw_blocking=bool(blocking_items),
        )
        busy = bool(blocking_items) or in_cooldown
        counts_by_layer: Dict[str, int] = {}
        for it in items:
            lyr = str(it.get("layer") or "task")
            counts_by_layer[lyr] = counts_by_layer.get(lyr, 0) + 1

        with self._lock:
            recent = [dict(r) for r in self._recent_tasks]

        return {
            "busy": busy,
            "in_cooldown": in_cooldown,
            "cooldown_remaining_sec": cooldown_rem,
            "active_count": len(items),
            "blocking_count": len(blocking_items),
            "reason": self._build_reason(blocking_items, in_cooldown, cooldown_rem),
            "counts_by_layer": counts_by_layer,
            "active_db_sessions": counters["active_db_sessions"],
            "active_llm_calls": counters["active_llm_calls"],
            "worker_child_count": counters["worker_child_count"],
            "open_app_count": len(open_apps),
            "active_tasks": items,
            "items": items,
            "recent_tasks": recent,
            "open_apps": open_apps,
            "vcs_guard": self._get_vcs_guard_info(),
            "db_pool": self._get_db_pool_info(counters["active_db_sessions"]),
            "resources": res_snap,
            "ts": round(time.time(), 3),
        }

    def cancel_activity(self, activity_id: str) -> Dict[str, Any]:
        """统一尝试终止指定活动（覆盖 task_progress 任务、显式租约与外部 Provider 任务）."""
        aid = str(activity_id or "").strip()
        if not aid:
            return {"ok": True, "cancelled": False, "activity_id": aid, "message": "无效的任务标识"}

        # 1. 尝试取消 ImportProgressHub 任务
        if self.task_progress is not None and self.task_progress.is_valid_id(aid):
            if self.task_progress.cancel(aid, reason="已在活动监视器中终止"):
                self._evaluate_idle_transition()
                return {"ok": True, "cancelled": True, "activity_id": aid, "message": "已发送任务终止信号"}

        # 2. 尝试取消显式 Lease
        with self._lock:
            lease_rec = self._leases.get(aid)
            cancel_fn = lease_rec.get("cancel_fn") if lease_rec else None
        if lease_rec is not None:
            if callable(cancel_fn):
                try:
                    cancel_fn()
                except Exception:
                    pass
                self.release_lease(aid, status="cancelled", detail="已在活动监视器中终止")
                return {"ok": True, "cancelled": True, "activity_id": aid, "message": "已终止该运行租约"}
            return {
                "ok": True,
                "cancelled": False,
                "activity_id": aid,
                "message": "该租约未声明可取消回调",
            }

        # 3. 尝试调用外部 Provider 的取消回调（如 GoalRunner / DataReconcileEngine）
        with self._lock:
            provider_cancels = list(self._provider_cancel_fns.items())
        for _pname, cfn in provider_cancels:
            try:
                if cfn(aid):
                    self._evaluate_idle_transition()
                    return {"ok": True, "cancelled": True, "activity_id": aid, "message": "已发送后台任务停止信号"}
            except Exception:
                continue

        return {
            "ok": True,
            "cancelled": False,
            "activity_id": aid,
            "message": "该活动暂不支持直接终止或已结束",
        }
