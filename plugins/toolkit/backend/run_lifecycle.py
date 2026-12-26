"""进程内权威任务存活注册表、自愈式 RUNNING 收敛器与生命周期守卫 (run_lifecycle.py).

纯 Python 标准库 + 同插件相对导入（仅依赖 .audit 与 .db_session，零工具模块循环依赖）：
- `ActiveRunHandle` / `ACTIVE_RUN_REGISTRY`：追踪每个执行中批次的宿主线程、并行工作线程、活跃数据库会话与取消态；
- `register_progress_terminator`：允许各工具内存进度池解耦注册终态收敛钩子；
- `reconcile_stale_running_runs`：自愈扫描数据库遗留 `RUNNING` 与失活/超期取消占锁，确保绝不遗留僵尸蓝条与死锁；
- `acquire_table_locks_safely`：在加表锁前自动清理失活运行态，并在冲突时优雅等待/中断/强收取消中的旧占锁者；
- `terminate_or_reclaim_run`：统一处理前端手动中止与页面退出中止，中断在途 SQL、必要时强收并安全更新不可变账本；
- `RunLifecycleGuard`：上下文管理器兜底（覆盖 `Exception` 与 `BaseException`），保证任何退出路径都能封存审计与释放表锁。
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from .audit import AuditService
from .db_session import TABLE_LOCK_REGISTRY

ProgressTerminator = Callable[[str, str, str], None]

__all__ = [
    "ActiveRunHandle",
    "ActiveRunRegistry",
    "ACTIVE_RUN_REGISTRY",
    "register_progress_terminator",
    "reconcile_stale_running_runs",
    "acquire_table_locks_safely",
    "terminate_or_reclaim_run",
    "RunLifecycleGuard",
]

_PROGRESS_TERMINATORS_LOCK = threading.Lock()
_PROGRESS_TERMINATORS: List[ProgressTerminator] = []


def register_progress_terminator(fn: ProgressTerminator) -> None:
    """注册工具内存进度池的终态收敛回调，签名: fn(task_or_run_key, terminal_status, message)."""
    if not callable(fn):
        return
    with _PROGRESS_TERMINATORS_LOCK:
        if fn not in _PROGRESS_TERMINATORS:
            _PROGRESS_TERMINATORS.append(fn)


def _notify_progress_terminators(keys: Iterable[str], terminal_status: str, message: str = "") -> None:
    clean_keys: List[str] = []
    seen: Set[str] = set()
    for raw in keys:
        k = str(raw or "").strip()
        if k and k not in seen:
            seen.add(k)
            clean_keys.append(k)
    if not clean_keys:
        return
    with _PROGRESS_TERMINATORS_LOCK:
        callbacks = list(_PROGRESS_TERMINATORS)
    for fn in callbacks:
        for key in clean_keys:
            try:
                fn(key, terminal_status, message)
            except Exception:
                pass


def _safe_bool_call(fn: Optional[Callable[[], Any]]) -> bool:
    if fn is None:
        return False
    try:
        return bool(fn())
    except Exception:
        return False


def _tp_is_cancelled(task_progress: Any, task_id: str) -> bool:
    tid = str(task_id or "").strip()
    if task_progress is None or not tid:
        return False
    fn = getattr(task_progress, "is_cancelled", None)
    if not callable(fn):
        return False
    try:
        return bool(fn(tid))
    except Exception:
        return False


def _tp_cancel(task_progress: Any, task_id: str) -> bool:
    tid = str(task_id or "").strip()
    if task_progress is None or not tid:
        return False
    fn = getattr(task_progress, "cancel", None)
    if not callable(fn):
        return False
    try:
        return bool(fn(tid))
    except Exception:
        return False


def _tp_mark_terminal_if_running(task_progress: Any, task_id: str, terminal_status: str, message: str = "") -> None:
    """若平台全局 task_progress 中该任务仍停留在 running，同步推进至 cancelled 或 failed."""
    tid = str(task_id or "").strip()
    if task_progress is None or not tid:
        return
    try:
        get_fn = getattr(task_progress, "get", None)
        snap = get_fn(tid) if callable(get_fn) else None
        if isinstance(snap, dict) and str(snap.get("status") or "").lower() != "running":
            return
        if str(terminal_status or "").upper() == "CANCELLED":
            _tp_cancel(task_progress, tid)
        else:
            fail_fn = getattr(task_progress, "fail", None)
            if callable(fail_fn):
                fail_fn(tid, str(message or "任务异常中断"))
    except Exception:
        pass


class ActiveRunHandle:
    """单个运行中任务的进程内权威存活句柄（线程安全）."""

    def __init__(
        self,
        *,
        run_id: str,
        task_id: str = "",
        tool_id: str = "",
        connection_id: str = "",
        tables: Iterable[str] = (),
        owner_thread: Optional[threading.Thread] = None,
    ) -> None:
        now_mono = time.monotonic()
        self._lock = threading.RLock()
        self.run_id: str = str(run_id or "").strip()
        self.task_id: str = str(task_id or "").strip()
        self.tool_id: str = str(tool_id or "").strip()
        self.connection_id: str = str(connection_id or "").strip()
        self.tables: Tuple[str, ...] = tuple(str(t).strip() for t in (tables or ()) if str(t or "").strip())
        self.owner_thread: Optional[threading.Thread] = (
            owner_thread if owner_thread is not None else threading.current_thread()
        )
        self.worker_threads: Set[threading.Thread] = set()
        self.started_mono: float = now_mono
        self.last_heartbeat_mono: float = now_mono
        self.cancel_event: threading.Event = threading.Event()
        self.cancelled_at_mono: Optional[float] = None
        self.reclaimed: bool = False
        self.finalized: bool = False
        self.sessions: List[Any] = []
        self.cancel_reason: str = ""

    def touch(self) -> None:
        with self._lock:
            self.last_heartbeat_mono = time.monotonic()

    def add_session(self, sess: Any) -> None:
        if sess is None:
            return
        with self._lock:
            if not any(existing is sess for existing in self.sessions):
                self.sessions.append(sess)

    def remove_session(self, sess: Any) -> None:
        if sess is None:
            return
        with self._lock:
            self.sessions = [existing for existing in self.sessions if existing is not sess]

    def add_worker_thread(self, t: threading.Thread) -> None:
        if t is None:
            return
        with self._lock:
            self.worker_threads.add(t)

    def remove_worker_thread(self, t: threading.Thread) -> None:
        if t is None:
            return
        with self._lock:
            self.worker_threads.discard(t)

    def is_alive(self, task_progress: Any = None) -> bool:
        _ = task_progress
        with self._lock:
            if self.finalized or self.reclaimed:
                return False
            if self.owner_thread is not None and self.owner_thread.is_alive():
                return True
            dead_workers: List[threading.Thread] = []
            any_worker_alive = False
            for wt in self.worker_threads:
                if wt is not None and wt.is_alive():
                    any_worker_alive = True
                else:
                    dead_workers.append(wt)
            for wt in dead_workers:
                self.worker_threads.discard(wt)
            return any_worker_alive

    def is_cancelling(self, task_progress: Any = None) -> bool:
        with self._lock:
            if self.finalized or self.reclaimed:
                return False
            if self.cancel_event.is_set():
                return True
            tid = self.task_id
        return bool(task_progress is not None and tid and _tp_is_cancelled(task_progress, tid))

    def is_cancel_requested(self) -> bool:
        return bool(self.cancel_event.is_set() or self.reclaimed)

    def interrupt_sessions(self) -> int:
        """向全部已登记数据库会话发送中断信号（不修改 cancel_event），返回成功发送数."""
        with self._lock:
            sessions_copy = list(self.sessions)
        sent = 0
        for sess in sessions_copy:
            fn = getattr(sess, "interrupt", None)
            if callable(fn):
                try:
                    if fn():
                        sent += 1
                except Exception:
                    pass
        return sent

    def request_cancel(self, reason: str = "", interrupt_sessions: bool = True) -> None:
        with self._lock:
            if self.cancelled_at_mono is None:
                self.cancelled_at_mono = time.monotonic()
            clean_reason = str(reason or "").strip()
            if clean_reason and not self.cancel_reason:
                self.cancel_reason = clean_reason
            self.cancel_event.set()
            sessions_copy = list(self.sessions) if interrupt_sessions else []

        # 锁外中断在途数据库会话，严防与会话内部锁产生顺序倒置
        for sess in sessions_copy:
            fn = getattr(sess, "interrupt", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass

    def mark_finalized(self) -> None:
        with self._lock:
            self.finalized = True
            self.last_heartbeat_mono = time.monotonic()

    def mark_reclaimed(self) -> None:
        with self._lock:
            self.reclaimed = True
            self.cancel_event.set()
            if self.cancelled_at_mono is None:
                self.cancelled_at_mono = time.monotonic()

    def to_dict(self, task_progress: Any = None) -> Dict[str, Any]:
        now_mono = time.monotonic()
        alive = self.is_alive(task_progress=task_progress)
        cancelling = self.is_cancelling(task_progress=task_progress)
        with self._lock:
            active_workers = sum(1 for wt in self.worker_threads if wt is not None and wt.is_alive())
            return {
                "run_id": self.run_id,
                "task_id": self.task_id,
                "tool_id": self.tool_id,
                "connection_id": self.connection_id,
                "tables": list(self.tables),
                "is_alive": alive,
                "is_cancelling": cancelling,
                "reclaimed": self.reclaimed,
                "finalized": self.finalized,
                "cancel_reason": self.cancel_reason,
                "elapsed_ms": max(0, int(round((now_mono - self.started_mono) * 1000.0))),
                "idle_ms": max(0, int(round((now_mono - self.last_heartbeat_mono) * 1000.0))),
                "active_sessions": len(self.sessions),
                "active_workers": active_workers,
            }


class ActiveRunRegistry:
    """进程内全部执行中工具批次的权威注册表."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._by_run: Dict[str, ActiveRunHandle] = {}
        self._by_task: Dict[str, str] = {}

    def register(
        self,
        run_id: str,
        *,
        task_id: str = "",
        tool_id: str = "",
        connection_id: str = "",
        tables: Iterable[str] = (),
        owner_thread: Optional[threading.Thread] = None,
    ) -> ActiveRunHandle:
        rid = str(run_id or "").strip()
        tid = str(task_id or "").strip()
        handle = ActiveRunHandle(
            run_id=rid,
            task_id=tid,
            tool_id=tool_id,
            connection_id=connection_id,
            tables=tables,
            owner_thread=owner_thread,
        )
        with self._lock:
            self._by_run[rid] = handle
            if tid:
                self._by_task[tid] = rid
        return handle

    def unregister(self, run_id: str) -> None:
        rid = str(run_id or "").strip()
        if not rid:
            return
        with self._lock:
            handle = self._by_run.pop(rid, None)
            if handle is not None and handle.task_id:
                if self._by_task.get(handle.task_id) == rid:
                    self._by_task.pop(handle.task_id, None)

    def get(self, run_id: str) -> Optional[ActiveRunHandle]:
        rid = str(run_id or "").strip()
        if not rid:
            return None
        with self._lock:
            return self._by_run.get(rid)

    def get_by_task(self, task_id: str) -> Optional[ActiveRunHandle]:
        tid = str(task_id or "").strip()
        if not tid:
            return None
        with self._lock:
            rid = self._by_task.get(tid)
            if rid and rid in self._by_run:
                return self._by_run[rid]
            for handle in self._by_run.values():
                if handle.task_id == tid:
                    return handle
            return None

    def resolve(self, run_id_or_task_id: str) -> Optional[ActiveRunHandle]:
        key = str(run_id_or_task_id or "").strip()
        if not key:
            return None
        handle = self.get(key)
        if handle is not None:
            return handle
        return self.get_by_task(key)

    def is_run_alive(self, run_id: str, *, task_progress: Any = None) -> bool:
        handle = self.get(run_id)
        return bool(handle is not None and handle.is_alive(task_progress=task_progress))

    def is_run_cancelling(self, run_id: str, *, task_progress: Any = None) -> bool:
        handle = self.get(run_id)
        return bool(handle is not None and handle.is_cancelling(task_progress=task_progress))

    def live_run_ids(self, *, task_progress: Any = None) -> Set[str]:
        with self._lock:
            handles = list(self._by_run.values())
        return {h.run_id for h in handles if h.is_alive(task_progress=task_progress)}

    def request_cancel(
        self,
        run_id_or_task_id: str,
        *,
        reason: str = "",
        task_progress: Any = None,
        interrupt_sessions: bool = True,
    ) -> Optional[ActiveRunHandle]:
        key = str(run_id_or_task_id or "").strip()
        handle = self.resolve(key)
        if handle is None:
            if task_progress is not None and key:
                _tp_cancel(task_progress, key)
            return None
        if task_progress is not None and handle.task_id:
            _tp_cancel(task_progress, handle.task_id)
        handle.request_cancel(reason=reason, interrupt_sessions=interrupt_sessions)
        return handle

    def wait_until_stopped(
        self,
        run_id: str,
        *,
        timeout_sec: float = 3.0,
        poll_interval: float = 0.05,
        task_progress: Any = None,
    ) -> bool:
        rid = str(run_id or "").strip()
        if not rid:
            return True
        deadline = time.monotonic() + max(0.0, float(timeout_sec))
        step = max(0.01, float(poll_interval or 0.05))
        while True:
            if not self.is_run_alive(rid, task_progress=task_progress):
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return not self.is_run_alive(rid, task_progress=task_progress)
            time.sleep(min(step, remaining))

    def snapshot(self, *, task_progress: Any = None) -> List[Dict[str, Any]]:
        with self._lock:
            handles = list(self._by_run.values())
        return [
            h.to_dict(task_progress=task_progress)
            for h in handles
            if h.is_alive(task_progress=task_progress)
        ]


ACTIVE_RUN_REGISTRY = ActiveRunRegistry()


def reconcile_stale_running_runs(
    store: Any,
    *,
    task_progress: Any = None,
    cancel_grace_sec: float = 5.0,
    skip_run_ids: Optional[Iterable[str]] = None,
) -> List[str]:
    """自愈式扫描并收敛所有失活或取消超时滞留的 RUNNING 审计记录与表锁."""
    audit = AuditService(store)
    running_rows = audit.list_running_runs()
    reconciled: List[str] = []
    reconciled_set: Set[str] = set()
    skip_set: Set[str] = {str(x).strip() for x in (skip_run_ids or ()) if str(x or "").strip()}
    grace = max(0.0, float(cancel_grace_sec))

    for row in running_rows:
        run_id = str(row.get("run_id") or "").strip()
        task_id = str(row.get("task_id") or "").strip()
        if not run_id or run_id in skip_set:
            continue

        handle = ACTIVE_RUN_REGISTRY.get(run_id)
        if handle is None and task_id:
            handle = ACTIVE_RUN_REGISTRY.get_by_task(task_id)

        if handle is not None and handle.is_alive(task_progress=task_progress):
            if not handle.is_cancelling(task_progress=task_progress):
                # 真正存活且未取消的任务，绝不干预
                continue
            # 存活但处于取消中：继续推送中断并检查宽限窗口
            handle.request_cancel(interrupt_sessions=True)
            now_mono = time.monotonic()
            cancelled_at = handle.cancelled_at_mono if handle.cancelled_at_mono is not None else now_mono
            if (now_mono - cancelled_at) >= grace and (now_mono - handle.last_heartbeat_mono) >= grace:
                handle.mark_reclaimed()
            else:
                continue

        # 失活或取消超期已强收：收敛 DB 审计主单、释放表锁、刷新进度存储、注销句柄
        was_cancelled = bool(
            (handle is not None and (handle.cancel_event.is_set() or handle.reclaimed))
            or (task_progress is not None and task_id and _tp_is_cancelled(task_progress, task_id))
        )
        term_status = "CANCELLED" if was_cancelled else "INTERRUPTED"
        if handle is not None and handle.reclaimed:
            err_msg = handle.cancel_reason or "任务在取消后超时未响应，系统已强制回收并释放表锁"
        elif was_cancelled:
            err_msg = (handle.cancel_reason if handle is not None else "") or "任务已取消，状态已自动收敛为 CANCELLED"
        else:
            err_msg = (
                str(row.get("error_message") or "").strip()
                or "任务执行进程已结束或异常中断，系统已自动收敛为 INTERRUPTED 并释放残留表锁"
            )

        if audit.reconcile_running_run(run_id, status=term_status, error_message=err_msg):
            reconciled.append(run_id)
            reconciled_set.add(run_id)
        TABLE_LOCK_REGISTRY.release_owner(run_id)
        _notify_progress_terminators((task_id, run_id), term_status, err_msg)
        if task_progress is not None and task_id:
            _tp_mark_terminal_if_running(task_progress, task_id, term_status, err_msg)
        ACTIVE_RUN_REGISTRY.unregister(run_id)
        if handle is not None and handle.run_id and handle.run_id != run_id:
            ACTIVE_RUN_REGISTRY.unregister(handle.run_id)

    # 额外清扫 TABLE_LOCK_REGISTRY 中可能残留的失活占锁者（含无 RUNNING 主单的纯锁泄漏）
    evicted_owners = TABLE_LOCK_REGISTRY.prune_dead_owners(
        lambda oid: (oid in skip_set) or ACTIVE_RUN_REGISTRY.is_run_alive(oid, task_progress=task_progress)
    )
    for oid in evicted_owners:
        h_ev = ACTIVE_RUN_REGISTRY.get(oid)
        tid_ev = h_ev.task_id if h_ev is not None else ""
        was_c = bool(
            (h_ev is not None and (h_ev.cancel_event.is_set() or h_ev.reclaimed))
            or (task_progress is not None and tid_ev and _tp_is_cancelled(task_progress, tid_ev))
        )
        st_ev = "CANCELLED" if was_c else "INTERRUPTED"
        msg_ev = (h_ev.cancel_reason if h_ev is not None and h_ev.cancel_reason else "") or (
            "占用表锁的任务已失活，系统已自动释放表锁并收敛状态"
        )
        if oid not in reconciled_set:
            if audit.reconcile_running_run(oid, status=st_ev, error_message=msg_ev):
                reconciled.append(oid)
                reconciled_set.add(oid)
        _notify_progress_terminators((tid_ev, oid), st_ev, msg_ev)
        if task_progress is not None and tid_ev:
            _tp_mark_terminal_if_running(task_progress, tid_ev, st_ev, msg_ev)
        ACTIVE_RUN_REGISTRY.unregister(oid)

    return reconciled


def acquire_table_locks_safely(
    store: Any,
    connection_id: str,
    fq_tables: Iterable[str],
    owner_run_id: str,
    *,
    task_progress: Any = None,
    cancel_wait_sec: float = 3.5,
) -> List[Tuple[str, str]]:
    """自愈式获取表级写互斥锁：先清理失活残留运行态，再对取消中旧占锁者优雅等待与强制回收."""
    reconcile_stale_running_runs(store, task_progress=task_progress, skip_run_ids=(owner_run_id,))
    audit = AuditService(store)

    def _reclaim_owner(oid: str) -> None:
        handle = ACTIVE_RUN_REGISTRY.get(oid)
        tid = handle.task_id if handle is not None else ""
        was_cancelled = bool(
            (handle is not None and (handle.cancel_event.is_set() or handle.reclaimed))
            or (task_progress is not None and tid and _tp_is_cancelled(task_progress, tid))
        )
        if handle is not None:
            handle.mark_reclaimed()
        term_status = "CANCELLED" if was_cancelled else "INTERRUPTED"
        err_msg = (
            (handle.cancel_reason if handle is not None and handle.cancel_reason else "")
            or (
                "旧任务取消超时未释放表锁，已被后续任务强制回收"
                if was_cancelled
                else "旧任务已异常中断，表锁已被自动回收"
            )
        )
        try:
            audit.reconcile_running_run(oid, status=term_status, error_message=err_msg)
        except Exception:
            pass
        TABLE_LOCK_REGISTRY.release_owner(oid)
        _notify_progress_terminators((tid, oid), term_status, err_msg)
        if task_progress is not None and tid:
            _tp_mark_terminal_if_running(task_progress, tid, term_status, err_msg)
        ACTIVE_RUN_REGISTRY.unregister(oid)

    return TABLE_LOCK_REGISTRY.acquire_many(
        connection_id,
        fq_tables,
        owner_run_id,
        is_alive_fn=lambda oid: ACTIVE_RUN_REGISTRY.is_run_alive(oid, task_progress=task_progress),
        is_cancelling_fn=lambda oid: ACTIVE_RUN_REGISTRY.is_run_cancelling(oid, task_progress=task_progress),
        on_interrupt_owner=lambda oid: ACTIVE_RUN_REGISTRY.request_cancel(
            oid,
            reason="后续任务请求同表锁，正在中断取消中的旧任务",
            task_progress=task_progress,
            interrupt_sessions=True,
        ),
        on_reclaim_owner=_reclaim_owner,
        cancel_wait_sec=cancel_wait_sec,
    )


def terminate_or_reclaim_run(
    store: Any,
    run_id_or_task_id: str,
    *,
    task_progress: Any = None,
    wait_timeout_sec: float = 3.5,
    force_reclaim: bool = True,
    reason: str = "用户手动中止任务",
) -> Dict[str, Any]:
    """中止活跃任务或立即回收失活 RUNNING 审计记录与表锁（绝不篡改已完结历史账单）."""
    key = str(run_id_or_task_id or "").strip()
    audit = AuditService(store)
    clean_reason = str(reason or "用户手动中止任务").strip()

    handle = ACTIVE_RUN_REGISTRY.resolve(key)
    if handle is not None:
        run_id = handle.run_id
        task_id = handle.task_id
        was_live = handle.is_alive(task_progress=task_progress)
        pre_cancelled = bool(
            handle.cancel_event.is_set()
            or (task_progress is not None and task_id and _tp_is_cancelled(task_progress, task_id))
        )
        term_status = "CANCELLED" if (was_live or pre_cancelled) else "INTERRUPTED"

        if task_progress is not None and task_id:
            _tp_cancel(task_progress, task_id)
        handle.request_cancel(reason=clean_reason, interrupt_sessions=True)

        stopped = ACTIVE_RUN_REGISTRY.wait_until_stopped(
            run_id,
            timeout_sec=wait_timeout_sec,
            poll_interval=0.05,
            task_progress=task_progress,
        )

        released_locks = 0
        reconciled = False
        if stopped:
            released_locks = TABLE_LOCK_REGISTRY.release_owner(run_id)
            reconciled = audit.reconcile_running_run(run_id, status=term_status, error_message=clean_reason)
            if reconciled:
                _notify_progress_terminators((task_id, run_id), term_status, clean_reason)
            if task_progress is not None and task_id:
                _tp_mark_terminal_if_running(task_progress, task_id, term_status, clean_reason)
            ACTIVE_RUN_REGISTRY.unregister(run_id)
        elif force_reclaim:
            handle.mark_reclaimed()
            released_locks = TABLE_LOCK_REGISTRY.release_owner(run_id)
            reconciled = audit.reconcile_running_run(run_id, status=term_status, error_message=clean_reason)
            _notify_progress_terminators((task_id, run_id), term_status, clean_reason)
            if task_progress is not None and task_id:
                _tp_mark_terminal_if_running(task_progress, task_id, term_status, clean_reason)
            ACTIVE_RUN_REGISTRY.unregister(run_id)

        final_row = audit.find_run(run_id)
        final_status = (
            str(final_row.get("status") or "").upper()
            if final_row is not None
            else (term_status if (stopped or force_reclaim) else "RUNNING")
        )
        return {
            "ok": True,
            "run_id": run_id,
            "task_id": task_id,
            "was_live": was_live,
            "reconciled": reconciled,
            "released_locks": released_locks,
            "status": final_status,
        }

    # 无活跃句柄：回退审计库按 run_id / task_id 精确查询
    row = audit.find_run(key)
    if row is not None:
        run_id = str(row.get("run_id") or "").strip()
        task_id = str(row.get("task_id") or "").strip()
        cur_status = str(row.get("status") or "").strip().upper()
        if cur_status != "RUNNING":
            # 已完结不可变账本：绝不修改状态或摘要，仅清理可能残留的锁
            released_locks = TABLE_LOCK_REGISTRY.release_owner(run_id)
            return {
                "ok": True,
                "run_id": run_id,
                "task_id": task_id,
                "was_live": False,
                "reconciled": False,
                "released_locks": released_locks,
                "status": cur_status,
            }

        was_cancelled = bool(
            task_progress is not None
            and (
                (task_id and _tp_is_cancelled(task_progress, task_id))
                or (key and _tp_is_cancelled(task_progress, key))
            )
        )
        term_status = "CANCELLED" if was_cancelled else "INTERRUPTED"
        err_msg = (
            clean_reason
            if was_cancelled
            else (
                str(row.get("error_message") or "").strip()
                or f"{clean_reason}（原执行进程已退出，状态已自动收敛为 INTERRUPTED）"
            )
        )
        reconciled = audit.reconcile_running_run(run_id, status=term_status, error_message=err_msg)
        released_locks = TABLE_LOCK_REGISTRY.release_owner(run_id)
        _notify_progress_terminators((task_id, run_id), term_status, err_msg)
        if task_progress is not None and task_id:
            _tp_mark_terminal_if_running(task_progress, task_id, term_status, err_msg)
        final_row = audit.find_run(run_id)
        final_status = str(final_row.get("status") or term_status).upper() if final_row is not None else term_status
        return {
            "ok": True,
            "run_id": run_id,
            "task_id": task_id,
            "was_live": False,
            "reconciled": reconciled,
            "released_locks": released_locks,
            "status": final_status,
        }

    # 既无活跃句柄也无 DB 主单（例如任务尚在加锁/初始化前被前端中止）：尽力透传取消信号并清锁
    if task_progress is not None and key:
        _tp_cancel(task_progress, key)
    released_locks = TABLE_LOCK_REGISTRY.release_owner(key)
    _notify_progress_terminators((key,), "CANCELLED", clean_reason)
    return {
        "ok": True,
        "run_id": key if key.startswith("RUN-") else "",
        "task_id": "" if key.startswith("RUN-") else key,
        "was_live": False,
        "reconciled": False,
        "released_locks": released_locks,
        "status": "CANCELLED" if released_locks else "UNKNOWN",
    }


class RunLifecycleGuard:
    """工具执行全生命周期守卫：注册活跃句柄、守护外部取消中断、异常/BaseException 兜底收敛与释放表锁."""

    def __init__(
        self,
        *,
        store: Any,
        run_id: str,
        task_id: str = "",
        tool_id: str = "",
        connection_id: str = "",
        tables: Iterable[str] = (),
        task_progress: Any = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        acquired_locks: Optional[Iterable[Tuple[str, str]]] = None,
    ) -> None:
        self.store = store
        self.run_id = str(run_id or "").strip()
        self.task_id = str(task_id or "").strip()
        self.tool_id = str(tool_id or "").strip()
        self.connection_id = str(connection_id or "").strip()
        self.tables = tuple(str(t).strip() for t in (tables or ()) if str(t or "").strip())
        self._task_progress = task_progress
        self._cancel_check = cancel_check
        self._acquired_locks = list(acquired_locks or ())
        self._finalized = False
        self._exit_event = threading.Event()
        self._watcher_thread: Optional[threading.Thread] = None
        self.handle: ActiveRunHandle = ActiveRunHandle(
            run_id=self.run_id,
            task_id=self.task_id,
            tool_id=self.tool_id,
            connection_id=self.connection_id,
            tables=self.tables,
        )

    def _watch_external_cancel(self) -> None:
        # 先等待一个心跳周期，既避免干扰快速单测的有状态 cancel_check，也能在 0.2s 内中断慢/阻塞 SQL
        while not self._exit_event.wait(0.2):
            if self._finalized or self.handle.reclaimed or self.handle.cancel_event.is_set():
                break
            cancelled = False
            if self._task_progress is not None and self.task_id:
                cancelled = _tp_is_cancelled(self._task_progress, self.task_id)
            if not cancelled and self._cancel_check is not None:
                cancelled = _safe_bool_call(self._cancel_check)
            if cancelled:
                self.handle.request_cancel(reason="检测到外部取消信号", interrupt_sessions=True)
                break

    def __enter__(self) -> "RunLifecycleGuard":
        self.handle = ACTIVE_RUN_REGISTRY.register(
            self.run_id,
            task_id=self.task_id,
            tool_id=self.tool_id,
            connection_id=self.connection_id,
            tables=self.tables,
        )
        if self._cancel_check is not None or (self._task_progress is not None and self.task_id):
            t = threading.Thread(
                target=self._watch_external_cancel,
                name=f"toolkit-cancel-watch-{self.run_id[-6:]}",
                daemon=True,
            )
            self._watcher_thread = t
            t.start()
        return self

    def touch(self) -> None:
        self.handle.touch()

    def is_cancelled(self) -> bool:
        if self.handle.cancel_event.is_set() or self.handle.reclaimed:
            return True
        if self._task_progress is not None and self.task_id and _tp_is_cancelled(self._task_progress, self.task_id):
            self.handle.request_cancel(reason="检测到任务取消信号", interrupt_sessions=True)
            return True
        if self._cancel_check is not None and _safe_bool_call(self._cancel_check):
            self.handle.request_cancel(reason="检测到任务取消信号", interrupt_sessions=True)
            return True
        return False

    def mark_finalized(self) -> None:
        self._finalized = True
        self.handle.mark_finalized()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        self._exit_event.set()
        if self._watcher_thread is not None and self._watcher_thread.is_alive():
            try:
                self._watcher_thread.join(timeout=0.5)
            except Exception:
                pass

        try:
            if not self._finalized and not self.handle.reclaimed:
                self.handle.interrupt_sessions()
                is_canceled = bool(
                    self.handle.cancel_event.is_set()
                    or (
                        self._task_progress is not None
                        and self.task_id
                        and _tp_is_cancelled(self._task_progress, self.task_id)
                    )
                    or (self._cancel_check is not None and _safe_bool_call(self._cancel_check))
                )
                if is_canceled:
                    term_status = "CANCELLED"
                    err_msg = (
                        self.handle.cancel_reason
                        or (str(exc_val).strip() if exc_val is not None and str(exc_val).strip() else "")
                        or "任务已被取消"
                    )
                elif exc_type is not None and not issubclass(exc_type, Exception):
                    term_status = "INTERRUPTED"
                    detail = f"{exc_type.__name__}: {exc_val}" if str(exc_val or "").strip() else exc_type.__name__
                    err_msg = f"执行被系统中断 ({detail})"
                elif exc_type is not None:
                    term_status = "FAILED"
                    detail = str(exc_val).strip() if exc_val is not None else ""
                    err_msg = f"执行异常中止: {detail}" if detail else f"执行异常中止 ({exc_type.__name__})"
                else:
                    term_status = "INTERRUPTED"
                    err_msg = "执行流程未完成封存即提前退出，系统已自动标记为 INTERRUPTED"

                try:
                    AuditService(self.store).reconcile_running_run(
                        self.run_id,
                        status=term_status,
                        error_message=err_msg,
                    )
                except Exception:
                    pass
                _notify_progress_terminators((self.task_id, self.run_id), term_status, err_msg)
                if self._task_progress is not None and self.task_id:
                    _tp_mark_terminal_if_running(self._task_progress, self.task_id, term_status, err_msg)
        finally:
            try:
                self.handle.mark_finalized()
            finally:
                try:
                    if self._acquired_locks:
                        TABLE_LOCK_REGISTRY.release_many(self._acquired_locks, self.run_id)
                    TABLE_LOCK_REGISTRY.release_owner(self.run_id)
                finally:
                    ACTIVE_RUN_REGISTRY.unregister(self.run_id)

        return False
