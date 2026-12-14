"""统一数据库只读/可写会话管理、端点指纹、主备延迟探测与秒级查询取消 (db_session.py)."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
from typing import Any, Dict, Generator, Optional

from .type_mapper import normalize_dialect


def get_endpoint_fingerprint(profile: Any) -> str:
    """生成涵盖真实库端点信息的无密码唯一指纹，彻底防止跨环境同名表串用断点."""
    if profile is None:
        return ""
    if hasattr(profile, "endpoint_fingerprint") and callable(profile.endpoint_fingerprint):
        try:
            fp = str(profile.endpoint_fingerprint() or "").strip()
            if fp:
                return fp
        except Exception:
            pass
    dt = normalize_dialect(getattr(profile, "db_type", ""))
    if dt == "SQLITE":
        sp = str(getattr(profile, "sqlite_path", "") or getattr(profile, "dbname", "")).strip()
        return f"SQLITE|{os.path.normcase(os.path.abspath(sp)) if sp else 'memory'}"
    jdbc_url = str(getattr(profile, "jdbc_url", "") or "").strip()
    track = str(getattr(profile, "driver_track", "NATIVE") or "NATIVE").upper()
    if track == "JDBC" and jdbc_url:
        return f"JDBC|{dt}|{jdbc_url.split('?')[0].lower()}"
    host = str(getattr(profile, "host", "") or "").strip().lower()
    port = int(getattr(profile, "port", 0) or 0)
    dbname = str(getattr(profile, "dbname", "") or "").strip().lower()
    return f"{dt}|{host}|{port}|{dbname}"


def get_profile_summary(profile: Any) -> Dict[str, Any]:
    dt = normalize_dialect(getattr(profile, "db_type", ""))
    host = str(getattr(profile, "host", "") or "")
    port = int(getattr(profile, "port", 0) or 0)
    dbname = str(getattr(profile, "dbname", "") or "")
    sqlite_path = str(getattr(profile, "sqlite_path", "") or "")
    endpoint = sqlite_path if dt == "SQLITE" else (f"{host}:{port}/{dbname}" if host else dbname)
    return {
        "connection_id": str(getattr(profile, "connection_id", "")),
        "name": str(getattr(profile, "name", "")),
        "db_type": dt,
        "driver_track": str(getattr(profile, "driver_track", "NATIVE") or "NATIVE").upper(),
        "default_schema": str(getattr(profile, "default_schema", "") or ("main" if dt == "SQLITE" else "public")),
        "endpoint": endpoint,
        "fingerprint": get_endpoint_fingerprint(profile),
    }


@contextlib.contextmanager
def open_readonly_conn(
    ctx: Any,
    connection_id: str,
    *,
    timeout_sec: int = 30,
) -> Generator[Any, None, None]:
    """打开物理只读数据库连接会话（用于源表拉取、元数据探测与轧差核对）."""
    prof = ctx.connection_hub.require_profile(connection_id)
    if hasattr(ctx.connection_hub, "readonly_session"):
        with ctx.connection_hub.readonly_session(connection_id, timeout_sec=timeout_sec) as conn:
            yield conn
        return
    if normalize_dialect(getattr(prof, "db_type", "")) == "SQLITE":
        sp = str(getattr(prof, "sqlite_path", "") or "").strip()
        conn = sqlite3.connect(f"file:{sp}?mode=ro", uri=True, timeout=max(10.0, float(timeout_sec)), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()
        return
    raise RuntimeError(f"当前宿主不支持对连接 [{connection_id}] 建立只读会话")


@contextlib.contextmanager
def open_writable_conn(
    ctx: Any,
    connection_id: str,
    *,
    timeout_sec: int = 120,
) -> Generator[Any, None, None]:
    """打开可写数据库连接会话（真实 Data.O.G 走 connection_hub.session；离线 SDK 沙箱 SQLite 自动兼容直连）."""
    prof = ctx.connection_hub.require_profile(connection_id)
    dt = normalize_dialect(getattr(prof, "db_type", ""))

    if hasattr(ctx.connection_hub, "session"):
        with ctx.connection_hub.session(connection_id, timeout_sec=timeout_sec) as conn:
            yield conn
        return

    if dt == "SQLITE":
        sp = str(getattr(prof, "sqlite_path", "") or "").strip()
        if not sp:
            raise RuntimeError(f"SQLite 连接 [{connection_id}] 缺少 sqlite_path，无法打开可写连接")
        conn = sqlite3.connect(sp, timeout=max(15.0, float(timeout_sec)), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("PRAGMA busy_timeout = 15000;")
        except Exception:
            pass
        try:
            yield conn
        finally:
            try:
                conn.close()
            except Exception:
                pass
        return

    raise RuntimeError(
        f"当前离线 SDK 沙箱宿主未暴露可写 session()，不支持向 {dt} 写入（挂载至真实 Data.O.G 后可全量写入）"
    )


_LIBPQ_LOCK = threading.Lock()
_LIBPQ_LOADED = False
_LIBPQ_CDLL: Any = None


def _get_libpq_cancel_api() -> Any:
    """懒加载 libpq 的 PQgetCancel/PQcancel/PQfreeCancel（经由 ctypes.CDLL 自动释放 GIL，
    彻底避免 psycopg2 conn.cancel() 在阻塞 TCP CancelRequest 期间持锁 GIL 冻结整个 FastAPI/SSE 进程）。
    """
    global _LIBPQ_LOADED, _LIBPQ_CDLL
    if _LIBPQ_LOADED:
        return _LIBPQ_CDLL
    with _LIBPQ_LOCK:
        if _LIBPQ_LOADED:
            return _LIBPQ_CDLL
        lib = None
        try:
            import ctypes
            import ctypes.util
            import psycopg2._psycopg as _psy

            cand_paths: list[str] = []
            psy_file = getattr(_psy, "__file__", "")
            if psy_file:
                cand_paths.append(psy_file)
                psy_dir = os.path.dirname(os.path.abspath(psy_file))
                for extra in ("libpq.dll", "libpq.5.dylib", "libpq.dylib", "libpq.so.5", "libpq.so"):
                    p = os.path.join(psy_dir, extra)
                    if os.path.isfile(p):
                        cand_paths.append(p)
            found = ctypes.util.find_library("pq")
            if found:
                cand_paths.append(found)

            for path in cand_paths:
                try:
                    c = ctypes.CDLL(path)
                    if all(hasattr(c, fn) for fn in ("PQgetCancel", "PQcancel", "PQfreeCancel")):
                        c.PQgetCancel.argtypes = [ctypes.c_void_p]
                        c.PQgetCancel.restype = ctypes.c_void_p
                        c.PQcancel.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
                        c.PQcancel.restype = ctypes.c_int
                        c.PQfreeCancel.argtypes = [ctypes.c_void_p]
                        c.PQfreeCancel.restype = None
                        lib = c
                        break
                except Exception:
                    continue
        except Exception:
            lib = None
        _LIBPQ_CDLL = lib
        _LIBPQ_LOADED = True
        return _LIBPQ_CDLL


class _LibpqCancelHandle:
    """引用计数保护的独立 libpq PGcancel* 句柄：
    - 在连接活跃期拷贝，与 PGconn 生命周期彻底解耦（绝不触发 UAF）；
    - cancel() 通过 ctypes.CDLL 调用 PQcancel，全程释放 Python GIL；
    - release() 与并发 cancel() 共享引用计数，保证 PQfreeCancel 精确释放一次。
    """

    def __init__(self, lib: Any, cancel_ptr: int) -> None:
        self._lib = lib
        self._ptr: int = int(cancel_ptr)
        self._lock = threading.Lock()
        self._refs: int = 1
        self._released: bool = False

    def cancel(self) -> None:
        import ctypes

        with self._lock:
            if not self._ptr:
                return
            ptr = self._ptr
            self._refs += 1
        try:
            errbuf = ctypes.create_string_buffer(256)
            self._lib.PQcancel(ctypes.c_void_p(ptr), errbuf, 256)
        except Exception:
            pass
        finally:
            self._dec_ref()

    def release(self) -> None:
        with self._lock:
            if self._released:
                return
            self._released = True
        self._dec_ref()

    def _dec_ref(self) -> None:
        import ctypes

        to_free = 0
        with self._lock:
            self._refs -= 1
            if self._refs <= 0 and self._ptr:
                to_free = self._ptr
                self._ptr = 0
        if to_free:
            try:
                self._lib.PQfreeCancel(ctypes.c_void_p(to_free))
            except Exception:
                pass


def snapshot_pg_cancel_handle(raw_conn: Any, db_type: str) -> Optional[_LibpqCancelHandle]:
    """为真实 psycopg2 连接捕获独立 GIL-free PGcancel* 快照；非 psycopg2 或无符号时返回 None 回退默认取消."""
    if normalize_dialect(db_type) not in ("DWS", "PGSQL", "KINGBASE"):
        return None
    pg_ptr = getattr(raw_conn, "pgconn_ptr", None)
    if not isinstance(pg_ptr, int) or pg_ptr <= 0:
        return None
    lib = _get_libpq_cancel_api()
    if lib is None:
        return None
    try:
        import ctypes

        cptr = lib.PQgetCancel(ctypes.c_void_p(pg_ptr))
        if cptr:
            return _LibpqCancelHandle(lib, int(cptr))
    except Exception:
        return None
    return None


def cancel_raw_connection(
    raw_conn: Any,
    db_type: str,
    active_stmt: Any = None,
    *,
    pg_cancel: Optional[_LibpqCancelHandle] = None,
) -> None:
    """线程安全秒级向数据库服务端发送原生取消查询指令并主动回滚未提交事务."""
    dt = normalize_dialect(db_type)
    try:
        if active_stmt is not None and hasattr(active_stmt, "cancel"):
            active_stmt.cancel()
    except Exception:
        pass
    try:
        if pg_cancel is not None:
            pg_cancel.cancel()
            return
        if isinstance(raw_conn, sqlite3.Connection):
            raw_conn.interrupt()
            return
        if dt in ("DWS", "PGSQL", "KINGBASE") and hasattr(raw_conn, "cancel"):
            raw_conn.cancel()
            return
        jdbc_conn = getattr(raw_conn, "raw_jdbc_conn", None)
        if jdbc_conn is not None:
            try:
                jdbc_conn.rollback()
            except Exception:
                pass
            return
        if hasattr(raw_conn, "close"):
            raw_conn.close()
    except Exception:
        pass


def probe_replication_lag_ms(raw_conn: Any, db_type: str) -> Optional[int]:
    """优雅探测目标库主备同步延迟（毫秒）；不支持或无权限时温和降级并清理事务态返回 None."""
    dt = normalize_dialect(db_type)
    try:
        if dt in ("PGSQL", "DWS", "KINGBASE"):
            cur = raw_conn.cursor()
            try:
                cur.execute(
                    "SELECT COALESCE(MAX(EXTRACT(EPOCH FROM replay_lag) * 1000), 0) FROM pg_stat_replication"
                )
                row = cur.fetchone()
                return int(float(row[0] or 0)) if row else 0
            except Exception:
                try:
                    if hasattr(raw_conn, "rollback"):
                        raw_conn.rollback()
                except Exception:
                    pass
                return None
            finally:
                cur.close()
        if dt in ("MYSQL", "OCEANBASE", "TIDB", "GBASE"):
            cur = raw_conn.cursor()
            try:
                cur.execute("SHOW REPLICA STATUS")
                row = cur.fetchone()
                if row and isinstance(row, dict):
                    val = row.get("Seconds_Behind_Source") or row.get("Seconds_Behind_Master")
                    return int(float(val) * 1000) if val is not None else 0
            finally:
                cur.close()
    except Exception:
        return None
    return None
