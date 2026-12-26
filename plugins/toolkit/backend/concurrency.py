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

T = TypeVar("T")
R = TypeVar("R")

__all__ = [
    "DEFAULT_CONCURRENCY",
    "MIN_CONCURRENCY",
    "MAX_CONCURRENCY",
    "normalize_concurrency",
    "resolve_effective_concurrency",
    "ensure_jvm_thread_attached",
    "should_stop",
    "run_parallel_with_sessions",
]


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
    norm_db = str(db_type or "").strip().upper()
    if writable and norm_db == "SQLITE" and not allow_sqlite_concurrent:
        note = "SQLite 单文件写入仅支持单线程，已自动降级为 1 线程" if req > 1 else ""
        return (1, note)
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
) -> List[Optional[R]]:
    """以每工作线程独立会话的方式并发处理 items，严格保持原顺序并返回等长结果列表.

    - 当 `max_workers <= 1` 或 `len(items) <= 1` 时，在当前线程中复用单个会话顺序执行；
    - 当 `max_workers > 1` 且 `len(items) > 1` 时，拉起 `min(max_workers, len(items))`
      个工作线程，每个线程各自挂载 JVM、打开 1 个独立会话并循环从队列消费 `(idx, item)`；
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

    workers_req = int(max_workers or 1)
    if workers_req <= 1 or total <= 1:
        ensure_jvm_thread_attached()
        with session_factory() as session:
            for idx, item in enumerate(items):
                if _handle_cancelled() or should_stop(cancel_check, stop_event):
                    break
                try:
                    results[idx] = worker_fn(idx, item, session)
                except Exception as exc:
                    if on_worker_error is not None:
                        results[idx] = on_worker_error(idx, item, exc)
                    else:
                        raise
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
        try:
            if _stopped():
                return
            ensure_jvm_thread_attached()
            try:
                with session_factory() as session:
                    while not _stopped():
                        try:
                            idx, item = work_queue.get_nowait()
                        except queue.Empty:
                            break
                        try:
                            res = worker_fn(idx, item, session)
                        except Exception as exc:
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
                            with results_lock:
                                results[idx] = res
            except Exception as exc:
                _record_error(exc)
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
