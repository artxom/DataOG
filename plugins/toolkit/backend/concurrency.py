"""线程安全多线程执行底座与并发度调度原语 (concurrency.py).

纯 Python 标准库实现，供 Copy Date（日期复制）与 DDL Sync（表结构同步）复用：
- 并发度归一化与方言降级策略（如 SQLite 单文件写入自动降级为 1 线程）；
- JPype JDBC 工作线程自动挂载保护（非 JVM 环境静默跳过）；
- 基于每线程独立数据库会话（1 worker = 1 session）的有界并行执行器，
  严格保证结果有序、优雅取消与异常传播零死锁。
"""

from __future__ import annotations

import queue
import sys
import threading
from typing import Any, Callable, ContextManager, List, Optional, Sequence, Tuple, TypeVar

DEFAULT_CONCURRENCY = 4
MIN_CONCURRENCY = 1
MAX_CONCURRENCY = 16
INCEPTOR_MAX_SAFE_CONCURRENCY = 4

_INCEPTOR_DB_TYPES = frozenset(
    {"INCEPTOR", "TRANSWARP_INCEPTOR", "TDH", "ARGODB", "HOLODESK", "HIVE"}
)

WORKER_LOCAL = threading.local()

T = TypeVar("T")
R = TypeVar("R")

__all__ = [
    "DEFAULT_CONCURRENCY",
    "MIN_CONCURRENCY",
    "MAX_CONCURRENCY",
    "INCEPTOR_MAX_SAFE_CONCURRENCY",
    "WORKER_LOCAL",
    "get_worker_local",
    "normalize_concurrency",
    "resolve_effective_concurrency",
    "ensure_jvm_thread_attached",
    "should_stop",
    "run_parallel_with_sessions",
]


def get_worker_local() -> threading.local:
    """返回并发工作线程共享的 thread-local 容器（内置 reconnect_session 回调）."""
    return WORKER_LOCAL


def normalize_concurrency(raw: Any, default: int = DEFAULT_CONCURRENCY) -> int:
    """将并发度入参安全解析为整数并夹紧至 [MIN_CONCURRENCY, MAX_CONCURRENCY]."""
    try:
        fallback = int(default)
    except (TypeError, ValueError):
        fallback = DEFAULT_CONCURRENCY
    try:
        if raw is None or isinstance(raw, bool):
            val = fallback
        elif isinstance(raw, str):
            text = raw.strip()
            val = int(text) if text else fallback
        else:
            val = int(raw)
    except (TypeError, ValueError):
        val = fallback
    return max(MIN_CONCURRENCY, min(MAX_CONCURRENCY, val))


def resolve_effective_concurrency(
    requested: int,
    *,
    db_type: str,
    item_count: int,
    writable: bool = True,
    allow_sqlite_concurrent: bool = False,
) -> Tuple[int, str]:
    """根据目标库方言、读写属性与待处理对象数计算实际生效线程数及降级说明."""
    req = normalize_concurrency(requested)
    count = int(item_count or 0)
    if count <= 1:
        return (1, "")
    norm_db = str(db_type or "").strip().upper().replace("-", "_").replace(" ", "_")
    if writable and norm_db in ("SQLITE", "SQLITE3") and not allow_sqlite_concurrent:
        note = "SQLite 单文件写入仅支持单线程，已自动降级为 1 线程" if req > 1 else ""
        return (1, note)
    if norm_db in _INCEPTOR_DB_TYPES:
        if req > INCEPTOR_MAX_SAFE_CONCURRENCY:
            eff = min(INCEPTOR_MAX_SAFE_CONCURRENCY, count)
            note = (
                f"星环 Inceptor/ArgoDB 为防止 HS2/MetaStore/Shiva 锁争用，"
                f"并发上限已自动保护为 {INCEPTOR_MAX_SAFE_CONCURRENCY} 线程"
            )
            return (eff, note)
        return (min(req, count), "")
    return (min(req, count), "")


def ensure_jvm_thread_attached() -> None:
    """在多线程 JDBC 环境下确保当前工作线程已挂载至 JPype JVM；非 JVM 环境静默跳过."""
    try:
        jpype = sys.modules.get("jpype")
        if jpype is None:
            return
        is_started = getattr(jpype, "isJVMStarted", None)
        is_attached = getattr(jpype, "isThreadAttachedToJVM", None)
        attach = getattr(jpype, "attachThreadToJVM", None)
        if callable(is_started) and callable(is_attached) and callable(attach):
            if is_started() and not is_attached():
                attach()
    except Exception:
        pass


def should_stop(
    cancel_check: Optional[Callable[[], bool]] = None,
    stop_event: Optional[threading.Event] = None,
) -> bool:
    """检查内部停止事件或外部取消信号是否已触发（纯查询、无副作用）."""
    if stop_event is not None and stop_event.is_set():
        return True
    if cancel_check is not None:
        try:
            if bool(cancel_check()):
                return True
        except Exception:
            return False
    return False


def _is_session_broken(session_obj: Any) -> bool:
    """兼容单会话对象 (ManagedDbSession) 与元组会话 ((sess, dialect)) 的断连状态判定."""
    if session_obj is None:
        return True
    if bool(getattr(session_obj, "is_broken", False)):
        return True
    if isinstance(session_obj, tuple):
        for part in session_obj:
            if part is not None and bool(getattr(part, "is_broken", False)):
                return True
    return False


def _close_broken_session_targets(session_obj: Any) -> None:
    """兜底安全释放断连会话，绝不抛出异常."""
    targets = session_obj if isinstance(session_obj, tuple) else (session_obj,)
    for target in targets:
        if target is None:
            continue
        raw = getattr(target, "raw_conn", None)
        close_fn = getattr(raw, "close", None) if raw is not None else getattr(target, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass


class _WorkerSessionHolder:
    """管理单个工作线程的数据库连接生命周期：支持断连自动销毁重连与显式 reconnect_session()."""

    def __init__(
        self,
        session_factory: Callable[[], ContextManager[Any]],
        *,
        run_handle: Any = None,
        local_objs: Sequence[threading.local] = (),
    ) -> None:
        self._factory = session_factory
        self._run_handle = run_handle
        self._local_objs = tuple(local_objs)
        self._cm: Any = None
        self.session: Any = None

    def _reset_locals(self) -> None:
        for loc in self._local_objs:
            applied = getattr(loc, "applied_session_sets", None)
            if isinstance(applied, set):
                applied.clear()
            loc.last_storage_engine = None
            loc.session = None

    def bind_reconnect_callback(self) -> None:
        for loc in self._local_objs:
            loc.reconnect_session = self.reconnect

    def clear_reconnect_callback(self) -> None:
        for loc in self._local_objs:
            try:
                if getattr(loc, "reconnect_session", None) == self.reconnect:
                    loc.reconnect_session = None
            except Exception:
                pass

    def close(self) -> None:
        cm, sess = self._cm, self.session
        self._cm = None
        self.session = None
        if sess is not None and self._run_handle is not None:
            rem = getattr(self._run_handle, "remove_session", None)
            if callable(rem):
                targets = sess if isinstance(sess, tuple) else (sess,)
                for target in targets:
                    if target is not None:
                        try:
                            rem(target)
                        except Exception:
                            pass
        if cm is not None:
            try:
                cm.__exit__(None, None, None)
            except Exception:
                if sess is not None:
                    _close_broken_session_targets(sess)
        elif sess is not None:
            _close_broken_session_targets(sess)
        self._reset_locals()

    def open(self) -> Any:
        self.close()
        cm = self._factory()
        sess = cm.__enter__()
        self._cm = cm
        self.session = sess
        return sess

    def ensure_healthy(self) -> Any:
        if self.session is None or _is_session_broken(self.session):
            return self.open()
        return self.session

    def close_if_broken(self) -> None:
        if self.session is not None and _is_session_broken(self.session):
            self.close()

    def reconnect(self) -> Any:
        """强制关闭当前会话并立即打开全新会话（供重试幂等步骤、跨引擎切换或补偿回滚调用）."""
        return self.open()


def run_parallel_with_sessions(
    items: Sequence[T],
    *,
    max_workers: int,
    session_factory: Callable[[], ContextManager[Any]],
    worker_fn: Callable[[int, T, Any], R],
    cancel_check: Optional[Callable[[], bool]] = None,
    stop_event: Optional[threading.Event] = None,
    on_worker_error: Optional[Callable[[int, T, Exception], R]] = None,
    run_handle: Any = None,
    worker_local: Optional[threading.local] = None,
) -> List[Optional[R]]:
    """以每工作线程独立会话的方式并发处理 items，严格保持原顺序并返回等长结果列表.

    - 当 `max_workers <= 1` 或 `len(items) <= 1` 时，在当前线程中复用单个会话顺序执行；
    - 当 `max_workers > 1` 且 `len(items) > 1` 时，拉起 `min(max_workers, len(items))`
      个工作线程，每个线程各自挂载 JVM、打开 1 个独立会话并循环从队列消费 `(idx, item)`；
    - 会话损坏自愈：每个工作线程在消费下一任务前及单任务结束后若检测到 `session.is_broken`，
      立即销毁损坏会话、重置线程本地会话状态并重新调用 `session_factory()` 建立全新连接；
      同时在 `WORKER_LOCAL`（及可选传入的 `worker_local`）注入 `reconnect_session()` 回调；
    - 若传入 `run_handle`，每个工作线程启动前注册、退出时注销，便于进程内存活监控与强制中断；
    - 未被 `on_worker_error` 接管的异常会记录首错、触发内部停止事件，待所有线程安全回收后重新抛出。
    """
    total = len(items)
    if total == 0:
        return []

    def _handle_cancelled() -> bool:
        if run_handle is None:
            return False
        try:
            ev = getattr(run_handle, "cancel_event", None)
            if ev is not None and ev.is_set():
                return True
            if bool(getattr(run_handle, "reclaimed", False)):
                return True
        except Exception:
            pass
        return False

    results: List[Optional[R]] = [None] * total
    if _handle_cancelled() or should_stop(cancel_check, stop_event):
        return results

    local_targets: Tuple[threading.local, ...] = (
        (WORKER_LOCAL, worker_local)
        if (worker_local is not None and worker_local is not WORKER_LOCAL)
        else (WORKER_LOCAL,)
    )

    workers_req = int(max_workers or 1)
    if workers_req <= 1 or total <= 1:
        ensure_jvm_thread_attached()
        holder = _WorkerSessionHolder(
            session_factory,
            run_handle=run_handle,
            local_objs=local_targets,
        )
        holder.bind_reconnect_callback()
        try:
            holder.open()
            for idx, item in enumerate(items):
                if _handle_cancelled() or should_stop(cancel_check, stop_event):
                    break
                try:
                    sess = holder.ensure_healthy()
                    results[idx] = worker_fn(idx, item, sess)
                except Exception as exc:
                    holder.close_if_broken()
                    if on_worker_error is not None:
                        results[idx] = on_worker_error(idx, item, exc)
                    else:
                        raise
                else:
                    holder.close_if_broken()
        finally:
            holder.clear_reconnect_callback()
            holder.close()
        return results

    eff = min(workers_req, total)
    work_queue: "queue.Queue[Tuple[int, T]]" = queue.Queue()
    for idx, item in enumerate(items):
        work_queue.put((idx, item))

    internal_stop = threading.Event()
    err_lock = threading.Lock()
    results_lock = threading.Lock()
    first_error: List[Optional[Exception]] = [None]

    def _stopped() -> bool:
        return internal_stop.is_set() or _handle_cancelled() or should_stop(cancel_check, stop_event)

    def _record_error(exc: Exception) -> None:
        with err_lock:
            if first_error[0] is None:
                first_error[0] = exc
        internal_stop.set()

    add_wt = getattr(run_handle, "add_worker_thread", None) if run_handle is not None else None
    rem_wt = getattr(run_handle, "remove_worker_thread", None) if run_handle is not None else None

    def _worker() -> None:
        cur_t = threading.current_thread()
        holder = _WorkerSessionHolder(
            session_factory,
            run_handle=run_handle,
            local_objs=local_targets,
        )
        try:
            if _stopped():
                return
            ensure_jvm_thread_attached()
            holder.bind_reconnect_callback()
            try:
                holder.open()
                while not _stopped():
                    try:
                        idx, item = work_queue.get_nowait()
                    except queue.Empty:
                        break
                    try:
                        sess = holder.ensure_healthy()
                        res = worker_fn(idx, item, sess)
                    except Exception as exc:
                        holder.close_if_broken()
                        if on_worker_error is not None:
                            try:
                                fallback = on_worker_error(idx, item, exc)
                            except Exception as handler_exc:
                                _record_error(handler_exc)
                                break
                            with results_lock:
                                results[idx] = fallback
                        else:
                            _record_error(exc)
                            break
                    else:
                        holder.close_if_broken()
                        with results_lock:
                            results[idx] = res
            except Exception as exc:
                _record_error(exc)
            finally:
                holder.clear_reconnect_callback()
                holder.close()
        finally:
            if callable(rem_wt):
                try:
                    rem_wt(cur_t)
                except Exception:
                    pass

    threads: List[threading.Thread] = [
        threading.Thread(
            target=_worker,
            name=f"toolkit-worker-{i + 1}",
            daemon=True,
        )
        for i in range(eff)
    ]
    started_threads: List[threading.Thread] = []
    try:
        for t in threads:
            if callable(add_wt):
                try:
                    add_wt(t)
                except Exception:
                    pass
            t.start()
            started_threads.append(t)
    except BaseException:
        for t in threads:
            if t not in started_threads and callable(rem_wt):
                try:
                    rem_wt(t)
                except Exception:
                    pass
        internal_stop.set()
        if run_handle is not None and callable(getattr(run_handle, "interrupt_sessions", None)):
            try:
                run_handle.interrupt_sessions()
            except Exception:
                pass
        for t in started_threads:
            t.join(timeout=1.0)
        raise

    try:
        for t in started_threads:
            t.join()
    except BaseException:
        internal_stop.set()
        if run_handle is not None and callable(getattr(run_handle, "interrupt_sessions", None)):
            try:
                run_handle.interrupt_sessions()
            except Exception:
                pass
        for t in started_threads:
            t.join(timeout=1.0)
        raise

    if first_error[0] is not None:
        raise first_error[0]

    return results
