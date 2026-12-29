"""统一数据库读写会话管理、事务/SAVEPOINT 封装与表级并发互斥锁 (db_session.py)."""

from __future__ import annotations

import contextlib
import dataclasses
import errno
import inspect
import re
import socket
import sqlite3
import threading
import time
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from .concurrency import ensure_jvm_thread_attached

_SAFE_SAVEPOINT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,48}$")

# ---------------------------------------------------------------------------
# 结构化数据库异常分类原语（供 concurrency / copy_date / ddl_sync / kill_lock 复用）
# ---------------------------------------------------------------------------

ERROR_TRANSPORT_BROKEN = "TRANSPORT_BROKEN"
ERROR_TRANSIENT_CLUSTER = "TRANSIENT_CLUSTER"
ERROR_SQL_COMPAT = "SQL_COMPAT"
ERROR_CANCELLED = "CANCELLED"
ERROR_FATAL = "FATAL"

_TRANSPORT_ERRNOS = frozenset(
    e
    for e in (
        getattr(errno, "EPIPE", None),
        getattr(errno, "ECONNRESET", None),
        getattr(errno, "ECONNABORTED", None),
        getattr(errno, "ETIMEDOUT", None),
        getattr(errno, "ENOTCONN", None),
        getattr(errno, "ESHUTDOWN", None),
        getattr(errno, "EHOSTUNREACH", None),
        getattr(errno, "ENETUNREACH", None),
        getattr(errno, "ECONNREFUSED", None),
        getattr(errno, "EBADF", None),
    )
    if e is not None
)

_TRANSPORT_BROKEN_TOKENS = (
    "连接已断开",
    "连接被重置",
    "连接已关闭",
    "读取超时",
    "timed out",
    "read timeout",
    "socket timeout",
    "broken pipe",
    "connection reset",
    "connection closed",
    "connection aborted",
    "connection refused",
    "socket closed",
    "socket is closed",
    "unexpected eof",
    "eof occurred",
    "end of file",
    "帧序",
    "desync",
    "transport is not open",
    "bad file descriptor",
    "software caused connection abort",
    "forcibly closed by the remote host",
    "远程主机强迫关闭",
    "server closed the connection unexpectedly",
)
_TRANSPORT_EOF_RE = re.compile(r"\beof\b", re.IGNORECASE)

_CANCEL_TOKENS = (
    "interrupted",
    "operation canceled",
    "operation cancelled",
    "query canceled",
    "query cancelled",
    "canceling statement due to user request",
    "任务已取消",
    "已被用户取消",
    "已被取消",
    "用户手动中止",
)

_TRANSIENT_HARD_TOKENS = (
    "lockexception",
    "transactionabortedexception",
    "could not acquire lock",
    "failed to acquire lock",
    "unable to acquire lock",
    "currently locked",
    "lock wait",
    "lock timeout",
    "waiting for lock",
    "deadlock",
    "transaction aborted",
    "txn aborted",
    "executorlostfailure",
    "fetchfailedexception",
    "serviceunavailable",
    "service unavailable",
    "temporarily unavailable",
    "too many connections",
    "resource temporarily unavailable",
    "ttransportexception",
)

_TRANSIENT_CLUSTER_ACTORS = (
    "zookeeper",
    "zk lock",
    "shiva",
    "holodesk",
    "metastore",
    "stargate",
)

_TRANSIENT_CLUSTER_QUALIFIERS = (
    "lock",
    "busy",
    "retry",
    "timeout",
    "unavailable",
    "aborted",
    "conflict",
    "leader",
    "heartbeat",
    "connection",
    "expired",
    "lost",
    "temporarily",
    "overloaded",
)

_SQL_SYNTAX_OR_FATAL_TOKENS = (
    "parseexception",
    "semanticexception",
    "analysisexception",
    "syntax error",
    "table not found",
    "column not found",
    "invalid column",
    "invalid table",
    "no such table",
    "permission denied",
    "access denied",
    "no privilege",
    "not authorized",
    "invalid holodesk tblproperties",
)

_SQL_COMPAT_TOKENS = (
    "20014",
    "20015",
    "20132",
    "10221",
    "10294",
    "10297",
    "acidoutputformat",
    "stargate_nonexist_static_partition",
    "nonexist_static_partition",
    "non-existence partit",
    "non-existent partit",
    "stargate.dynamic.partition",
    "hive.crud.dynamic.partition",
    "crud.dynamic.partition",
    "hive.mapred.mode",
    "transaction.type",
    "insert overwrite is not supported",
    "column list in insert is not supported",
)
_SQL_COMPAT_CRUD_RE = re.compile(r"\b113(?:3[5-9]|[4-8]\d|9[0-7])\b")


def _iter_exc_chain(exc: BaseException, max_depth: int = 5) -> Iterator[BaseException]:
    cur: Optional[BaseException] = exc
    seen: set[int] = set()
    depth = 0
    while cur is not None and id(cur) not in seen and depth < max_depth:
        seen.add(id(cur))
        yield cur
        cur = cur.__cause__ if cur.__cause__ is not None else cur.__context__
        depth += 1


def is_transport_broken_error(exc: BaseException) -> bool:
    """判断异常是否表明底层网络连接已断开/超时/帧序失步（当前会话不可继续复用）."""
    for cur in _iter_exc_chain(exc):
        if isinstance(
            cur,
            (
                TimeoutError,
                socket.timeout,
                ConnectionError,
                BrokenPipeError,
                ConnectionResetError,
                ConnectionAbortedError,
                EOFError,
            ),
        ):
            return True
        if isinstance(cur, OSError):
            err_no = getattr(cur, "errno", None)
            if err_no in _TRANSPORT_ERRNOS:
                return True
        msg = str(cur or "")
        low = msg.lower()
        if any(tok in low for tok in _TRANSPORT_BROKEN_TOKENS):
            return True
        if _TRANSPORT_EOF_RE.search(msg) and not any(s in low for s in ("syntax error", "parseexception")):
            return True
    return False


def is_transient_cluster_error(exc: BaseException, db_type: str = "") -> bool:
    """判断异常是否属于 Inceptor/TDH/ArgoDB 等集群瞬态锁争用/调度抖动（明确排除语法/权限类致命错）."""
    _ = db_type
    for cur in _iter_exc_chain(exc):
        if isinstance(cur, (KeyboardInterrupt, SystemExit, InterruptedError)):
            return False
        low = str(cur or "").lower()
        if not low:
            continue
        # 明确的锁/事务中止/集群调度瞬态异常优先识别（即便外层包装了 Execution Error / HiveException）
        if any(tok in low for tok in _TRANSIENT_HARD_TOKENS):
            # 若明确为纯语法/权限错误且非锁争用则排除
            if any(bad in low for bad in ("syntax error", "parseexception", "permission denied", "access denied")):
                continue
            return True
        # 语法/语义/权限类错误绝不视为瞬态集群抖动
        if any(bad in low for bad in _SQL_SYNTAX_OR_FATAL_TOKENS):
            continue
        if any(tok in low for tok in ("task failed", "stage cancelled", "stage failed", "spark job aborted")):
            return True
        if any(actor in low for actor in _TRANSIENT_CLUSTER_ACTORS) and any(
            qual in low for qual in _TRANSIENT_CLUSTER_QUALIFIERS
        ):
            return True
    return False


def classify_db_error(exc: BaseException, db_type: str = "") -> str:
    """将数据库执行异常分类为 CANCELLED / TRANSPORT_BROKEN / TRANSIENT_CLUSTER / SQL_COMPAT / FATAL."""
    for cur in _iter_exc_chain(exc):
        if isinstance(cur, InterruptedError):
            return ERROR_CANCELLED
        low = str(cur or "").lower()
        if "statement timeout" not in low and any(tok in low for tok in _CANCEL_TOKENS):
            return ERROR_CANCELLED

    if is_transport_broken_error(exc):
        return ERROR_TRANSPORT_BROKEN

    if is_transient_cluster_error(exc, db_type=db_type):
        return ERROR_TRANSIENT_CLUSTER

    for cur in _iter_exc_chain(exc):
        low = str(cur or "").lower()
        if any(tok in low for tok in _SQL_COMPAT_TOKENS):
            return ERROR_SQL_COMPAT
        if _SQL_COMPAT_CRUD_RE.search(low) and ("partition" in low or "crud" in low):
            return ERROR_SQL_COMPAT

    return ERROR_FATAL


def _supports_kwarg(fn: Any, kw_name: str) -> bool:
    target = getattr(fn, "side_effect", None)
    check_fn = target if callable(target) else fn
    try:
        sig = inspect.signature(check_fn)
    except (TypeError, ValueError):
        return False
    for p in sig.parameters.values():
        if p.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if p.name == kw_name and p.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _filter_supported_kwargs(fn: Any, kwargs: Dict[str, Any]) -> Dict[str, Any]:
    if not kwargs:
        return {}
    target = getattr(fn, "side_effect", None)
    check_fn = target if callable(target) else fn
    try:
        sig = inspect.signature(check_fn)
    except (TypeError, ValueError):
        return {}
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return dict(kwargs)
    accepted = {
        p.name
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    return {k: v for k, v in kwargs.items() if k in accepted}


def close_session_safely(session: Any) -> None:
    """静默、安全地关闭并释放会话或底层连接（绝不抛出异常）."""
    if session is None:
        return
    try:
        if isinstance(session, ManagedDbSession):
            if not session.is_broken:
                try:
                    session.cleanup_for_pool()
                except Exception:
                    pass
            raw = session.raw_conn
            close_fn = getattr(raw, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
            return
        close_fn = getattr(session, "close", None)
        if callable(close_fn):
            close_fn()
    except Exception:
        pass


def _configure_sqlite_connection(raw_conn: Any, *, timeout_sec: int = 30) -> None:
    """为 SQLite 会话设置合理的 busy_timeout，避免多线程并发读取或交替读写时出现瞬时锁冲突."""
    if not isinstance(raw_conn, sqlite3.Connection):
        return
    try:
        busy_ms = min(120_000, max(5000, int(max(1, int(timeout_sec or 30)) * 1000)))
        raw_conn.execute(f"PRAGMA busy_timeout = {busy_ms};")
    except Exception:
        pass


def strip_trailing_semicolon(sql: str) -> str:
    """剥离 SQL 末尾多余分号与空白（避免 Inceptor / DM8 / Oracle JDBC 语法报错）."""
    return str(sql or "").strip().rstrip(";").strip()


def adapt_sql_placeholders(sql: str, target_style: str) -> str:
    """将 SQL 中的 `%s` / `?` 占位符安全转换为目标驱动风格 (qmark / pyformat / numeric)，忽略引号字面量/标识符内部."""
    if target_style not in ("qmark", "pyformat", "numeric"):
        return sql
    out: List[str] = []
    i = 0
    n = len(sql)
    in_sq = False
    in_dq = False
    num_idx = 0
    while i < n:
        ch = sql[i]
        if in_sq:
            out.append(ch)
            if ch == "'":
                if i + 1 < n and sql[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                in_sq = False
            i += 1
            continue
        if in_dq:
            out.append(ch)
            if ch == '"':
                if i + 1 < n and sql[i + 1] == '"':
                    out.append('"')
                    i += 2
                    continue
                in_dq = False
            i += 1
            continue
        if ch == "'":
            in_sq = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_dq = True
            out.append(ch)
            i += 1
            continue
        if ch == "%" and i + 1 < n and sql[i + 1] == "%":
            out.append("%%" if target_style == "pyformat" else "%")
            i += 2
            continue
        if ch == "%" and i + 1 < n and sql[i + 1] == "s":
            num_idx += 1
            if target_style == "qmark":
                out.append("?")
            elif target_style == "numeric":
                out.append(f":{num_idx}")
            else:
                out.append("%s")
            i += 2
            continue
        if ch == "?":
            num_idx += 1
            if target_style == "pyformat":
                out.append("%s")
            elif target_style == "numeric":
                out.append(f":{num_idx}")
            else:
                out.append("?")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def normalize_db_value(val: Any) -> Any:
    """将 JDBC Java 对象或特殊驱动类型安全转换为原生 Python 标量."""
    if val is None or isinstance(val, (str, int, float, bool, bytes)):
        return val
    # 兼容 datetime / date / Decimal 等常见 Python 类型
    type_mod = type(val).__module__
    if type_mod in ("datetime", "decimal"):
        return val
    # 兼容 jaydebeapi / JPype 返回的 Java 对象
    try:
        return str(val)
    except Exception:
        return repr(val)


@dataclasses.dataclass
class SqlExecResult:
    """单条 SQL 执行结果封装."""

    rowcount: int = -1
    columns: List[str] = dataclasses.field(default_factory=list)
    rows: List[Tuple[Any, ...]] = dataclasses.field(default_factory=list)
    elapsed_ms: int = 0


class ManagedDbSession:
    """屏蔽 psycopg2 / jaydebeapi(JDBC) / InceptorThriftClient / sqlite3 等驱动差异的统一会话封装."""

    def __init__(
        self,
        raw_conn: Any,
        *,
        db_type: str = "",
        writable: bool = False,
        supports_savepoint: bool = True,
        timeout_sec: Optional[int] = None,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.raw_conn = raw_conn
        self.db_type = str(db_type or "").upper()
        self.writable = bool(writable)
        self._is_sqlite = isinstance(raw_conn, sqlite3.Connection)
        self._jdbc_conn = getattr(raw_conn, "jconn", None) or getattr(raw_conn, "raw_jdbc_conn", None)
        self._is_jdbc = self._jdbc_conn is not None
        self._is_thrift = (
            not callable(getattr(raw_conn, "cursor", None))
            and callable(getattr(raw_conn, "execute_query", None))
        )
        self.supports_savepoint = False if self._is_thrift else bool(supports_savepoint)
        self._param_style = self._detect_param_style()
        self._in_transaction = False
        self._probe_seq = 0
        self._orig_autocommit: Optional[bool] = None
        self._orig_isolation_level: Any = None
        self._interrupted: bool = False
        self._broken: bool = False
        self._broken_reason: str = ""
        self._timeout_sec: Optional[int] = int(timeout_sec) if timeout_sec is not None else None
        self._cancel_event: Optional[threading.Event] = cancel_event
        self._progress_cb: Optional[Callable[[Dict[str, Any]], None]] = progress_cb
        self._active_cur_lock = threading.Lock()
        self._active_cursor: Any = None
        self._capture_initial_state()

    @property
    def is_thrift(self) -> bool:
        return self._is_thrift

    @property
    def interrupted(self) -> bool:
        return self._interrupted

    @property
    def is_broken(self) -> bool:
        return bool(self._broken or getattr(self.raw_conn, "is_broken", False))

    def mark_broken(self, reason: str = "") -> None:
        """标记当前会话底层连接已损坏，防止继续复用或归还连接池."""
        self._broken = True
        if reason and not self._broken_reason:
            self._broken_reason = str(reason)

    def set_callbacks(
        self,
        *,
        timeout_sec: Optional[int] = None,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        """动态更新会话级超时、取消事件与长查询心跳回调."""
        if timeout_sec is not None:
            self._timeout_sec = int(timeout_sec)
        if cancel_event is not None:
            self._cancel_event = cancel_event
        if progress_cb is not None:
            self._progress_cb = progress_cb

    def interrupt(self) -> bool:
        """线程安全地中断当前会话正在执行的阻塞 SQL（绝不抛出异常），返回是否已发送中断信号."""
        self._interrupted = True
        sent = False
        try:
            if self._is_sqlite:
                interrupt_fn = getattr(self.raw_conn, "interrupt", None)
                if callable(interrupt_fn):
                    interrupt_fn()
                    sent = True
            elif callable(getattr(self.raw_conn, "cancel", None)):
                try:
                    self.raw_conn.cancel()
                    sent = True
                except Exception:
                    sent = False
                if not sent and self._is_thrift:
                    sock = getattr(self.raw_conn, "_sock", None)
                    if sock is not None:
                        try:
                            sock.shutdown(socket.SHUT_RDWR)
                            sent = True
                        except Exception:
                            pass
                        try:
                            sock.close()
                            sent = True
                        except Exception:
                            pass
                    if sent:
                        self.mark_broken("thrift_interrupt_socket_shutdown")
            elif self._is_thrift:
                sock = getattr(self.raw_conn, "_sock", None)
                if sock is not None:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                        sent = True
                    except Exception:
                        pass
                    try:
                        sock.close()
                        sent = True
                    except Exception:
                        pass
                if not sent:
                    close_sock = getattr(self.raw_conn, "_close_socket_only", None)
                    if callable(close_sock):
                        try:
                            close_sock()
                            sent = True
                        except Exception:
                            pass
                if not sent:
                    close_fn = getattr(self.raw_conn, "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                            sent = True
                        except Exception:
                            pass
                if sent:
                    self.mark_broken("thrift_interrupt_socket_shutdown")
            elif self._is_jdbc:
                with self._active_cur_lock:
                    cur = self._active_cursor
                if cur is not None:
                    for stmt_attr in ("_prep", "_stmt", "stmt", "statement"):
                        stmt = getattr(cur, stmt_attr, None)
                        if stmt is not None and callable(getattr(stmt, "cancel", None)):
                            try:
                                stmt.cancel()
                                sent = True
                                break
                            except Exception:
                                pass
                    if not sent and callable(getattr(cur, "cancel", None)):
                        try:
                            cur.cancel()
                            sent = True
                        except Exception:
                            pass
                    close_fn = getattr(cur, "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                            sent = True
                        except Exception:
                            pass
            else:
                interrupt_fn = getattr(self.raw_conn, "interrupt", None)
                if callable(interrupt_fn):
                    interrupt_fn()
                    sent = True
                else:
                    with self._active_cur_lock:
                        cur = self._active_cursor
                    if cur is not None and callable(getattr(cur, "cancel", None)):
                        cur.cancel()
                        sent = True
        except Exception:
            pass
        return sent

    @staticmethod
    def _format_sql_literal(val: Any) -> str:
        if val is None:
            return "NULL"
        if isinstance(val, bool):
            return "TRUE" if val else "FALSE"
        if isinstance(val, (int, float)):
            return str(val)
        return "'" + str(val).replace("'", "''") + "'"

    @classmethod
    def _inline_params_for_thrift(cls, sql: str, params: Sequence[Any]) -> str:
        """为无 DB-API 绑定接口的 Thrift 客户端安全展开占位符（仅替换引号外 `%s` / `?`）."""
        p_list = list(params)
        p_idx = 0
        out: List[str] = []
        i = 0
        n = len(sql)
        in_sq = False
        in_dq = False
        in_bt = False
        while i < n:
            ch = sql[i]
            if in_sq:
                out.append(ch)
                if ch == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        out.append("'")
                        i += 2
                        continue
                    in_sq = False
                i += 1
                continue
            if in_dq:
                out.append(ch)
                if ch == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        out.append('"')
                        i += 2
                        continue
                    in_dq = False
                i += 1
                continue
            if in_bt:
                out.append(ch)
                if ch == "`":
                    in_bt = False
                i += 1
                continue
            if ch == "'":
                in_sq = True
                out.append(ch)
                i += 1
                continue
            if ch == '"':
                in_dq = True
                out.append(ch)
                i += 1
                continue
            if ch == "`":
                in_bt = True
                out.append(ch)
                i += 1
                continue
            if ch == "%" and i + 1 < n and sql[i + 1] == "%":
                out.append("%")
                i += 2
                continue
            if ((ch == "%" and i + 1 < n and sql[i + 1] == "s") or ch == "?") and p_idx < len(p_list):
                out.append(cls._format_sql_literal(p_list[p_idx]))
                p_idx += 1
                i += 2 if ch == "%" else 1
                continue
            out.append(ch)
            i += 1
        return "".join(out)

    def _execute_thrift_statement(
        self,
        sql: str,
        *,
        timeout_sec: Optional[int] = None,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        """对无结果集语句优先调用 InceptorThriftClient.execute_statement，兼容旧版/Mock 回退 execute_query."""
        exec_stmt = getattr(self.raw_conn, "execute_statement", None)
        if callable(exec_stmt):
            opt_raw: Dict[str, Any] = {}
            if timeout_sec is not None:
                opt_raw["timeout_sec"] = timeout_sec
            if cancel_event is not None:
                opt_raw["cancel_event"] = cancel_event
            if progress_cb is not None:
                opt_raw["progress_cb"] = progress_cb
            supported = _filter_supported_kwargs(exec_stmt, opt_raw)
            try:
                exec_stmt(sql, **supported)
                return
            except TypeError as exc:
                msg = str(exc)
                if supported and any(k in msg for k in supported):
                    exec_stmt(sql)
                    return
                raise
        self._execute_thrift_query(
            sql,
            max_rows=1,
            timeout_sec=timeout_sec,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
        )

    def _execute_thrift_query(
        self,
        sql: str,
        *,
        max_rows: int,
        timeout_sec: Optional[int] = None,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> List[Any]:
        """兼容 Data.O.G 原生 InceptorThriftClient(sql, max_rows=..., timeout_sec=..., cancel_event=..., progress_cb=...) 与轻量 mock(sql) 接口."""
        exec_q = self.raw_conn.execute_query
        opt_raw: Dict[str, Any] = {"max_rows": max_rows}
        if timeout_sec is not None:
            opt_raw["timeout_sec"] = timeout_sec
        if cancel_event is not None:
            opt_raw["cancel_event"] = cancel_event
        if progress_cb is not None:
            opt_raw["progress_cb"] = progress_cb
        supported = _filter_supported_kwargs(exec_q, opt_raw)
        try:
            res = exec_q(sql, **supported)
        except TypeError as exc:
            msg = str(exc)
            if supported and any(k in msg for k in supported):
                if "max_rows" in supported and "max_rows" not in msg:
                    res = exec_q(sql, max_rows=max_rows)
                else:
                    res = exec_q(sql)
            else:
                raise
        return list(res or [])

    def _detect_param_style(self) -> str:
        if self._is_thrift:
            return "pyformat"
        if self._is_jdbc or self._is_sqlite:
            return "qmark"
        mod_name = type(self.raw_conn).__module__ or ""
        low = mod_name.lower()
        if any(k in low for k in ("psycopg", "pymysql", "mysql", "mariadb", "pyodbc")):
            return "qmark" if "pyodbc" in low else "pyformat"
        if any(k in low for k in ("oracledb", "cx_oracle")):
            return "numeric"
        if "dmpython" in low:
            return "qmark"
        return "pyformat"

    def _capture_initial_state(self) -> None:
        if self._is_thrift:
            return
        try:
            if self._is_jdbc and self._jdbc_conn is not None:
                self._orig_autocommit = bool(self._jdbc_conn.getAutoCommit())
            elif self._is_sqlite:
                self._orig_isolation_level = self.raw_conn.isolation_level
            elif hasattr(self.raw_conn, "autocommit"):
                self._orig_autocommit = bool(self.raw_conn.autocommit)
        except Exception:
            self._orig_autocommit = None

    def _rollback_implicit_tx(self) -> None:
        """清理非显式事务状态下的底层隐式事务或已中止事务（防 PG/DWS INERROR 事务污染）."""
        if self._is_thrift or self._is_sqlite or self._in_transaction:
            return
        try:
            self.raw_conn.rollback()
        except Exception:
            if self._is_jdbc and self._jdbc_conn is not None:
                try:
                    self._jdbc_conn.rollback()
                except Exception:
                    pass

    @property
    def in_transaction(self) -> bool:
        return self._in_transaction

    def set_autocommit(self, enabled: bool, *, strict: bool = False) -> bool:
        flag = bool(enabled)
        if self._is_thrift:
            return True
        if self._is_sqlite:
            # SQLite 在 isolation_level=None 模式下为自动提交，显式 BEGIN 开启事务
            try:
                self.raw_conn.isolation_level = None
                return True
            except Exception:
                if strict:
                    raise
                return False

        # 在切换 psycopg2 / JDBC autocommit 之前，先清理可能存在的隐式只读事务，避免
        # `set_session cannot be used inside a transaction` 错误
        if not self._in_transaction:
            self._rollback_implicit_tx()

        if self._is_jdbc and self._jdbc_conn is not None:
            try:
                if hasattr(self.raw_conn, "set_autocommit"):
                    self.raw_conn.set_autocommit(flag)
                else:
                    self._jdbc_conn.setAutoCommit(flag)
                return True
            except Exception:
                if strict:
                    raise
                return False
        if hasattr(self.raw_conn, "autocommit"):
            try:
                self.raw_conn.autocommit = flag
                return True
            except Exception:
                if strict:
                    raise
                return False
        return True

    def begin(self) -> None:
        if not self.writable:
            raise RuntimeError("只读会话不允许开启写入事务")
        if self._is_thrift:
            return
        if self._in_transaction:
            return
        if self._is_sqlite:
            self.raw_conn.isolation_level = None
            cur = self.raw_conn.cursor()
            try:
                cur.execute("BEGIN")
            finally:
                cur.close()
            self._in_transaction = True
            return
        self._rollback_implicit_tx()
        self.set_autocommit(False, strict=True)
        self._in_transaction = True

    def commit(self) -> None:
        if self._is_thrift:
            self._in_transaction = False
            return
        if not self._in_transaction:
            return
        if self._is_sqlite:
            cur = self.raw_conn.cursor()
            try:
                cur.execute("COMMIT")
            finally:
                cur.close()
            self._in_transaction = False
            return
        try:
            self.raw_conn.commit()
        except Exception:
            if self._is_jdbc and self._jdbc_conn is not None:
                self._jdbc_conn.commit()
            else:
                raise
        finally:
            self._in_transaction = False

    def rollback(self) -> None:
        if self._is_thrift:
            self._in_transaction = False
            return
        if not self._in_transaction:
            # 即便未显式标记，也尝试清理底层可能存在的隐式事务
            self._rollback_implicit_tx()
            return
        try:
            if self._is_sqlite:
                cur = self.raw_conn.cursor()
                try:
                    cur.execute("ROLLBACK")
                finally:
                    cur.close()
            else:
                try:
                    self.raw_conn.rollback()
                except Exception:
                    if self._is_jdbc and self._jdbc_conn is not None:
                        self._jdbc_conn.rollback()
                    else:
                        raise
        finally:
            self._in_transaction = False

    def cleanup_for_pool(self) -> None:
        """归还底座暖连接池前强制回滚未提交事务并恢复原始 autocommit，严防污染连接池."""
        if self._is_thrift:
            self._in_transaction = False
            return
        try:
            if self._in_transaction:
                self.rollback()
            elif self._is_sqlite and getattr(self.raw_conn, "in_transaction", False):
                self.raw_conn.rollback()
            else:
                self._rollback_implicit_tx()
        except Exception:
            pass
        try:
            if self._orig_autocommit is not None:
                self.set_autocommit(self._orig_autocommit)
            elif self._is_sqlite and self._orig_isolation_level is not None:
                self.raw_conn.isolation_level = self._orig_isolation_level
        except Exception:
            pass

    def execute(
        self,
        sql: str,
        params: Optional[Sequence[Any]] = None,
        *,
        fetch: str = "none",
        max_rows: Optional[int] = None,
        timeout_sec: Optional[int] = None,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> SqlExecResult:
        """执行单条 SQL，返回结构化结果；fetch 支持 none / one / all."""
        clean_sql = strip_trailing_semicolon(sql)
        if not clean_sql:
            return SqlExecResult(rowcount=0)
        eff_timeout = timeout_sec if timeout_sec is not None else self._timeout_sec
        eff_cancel = cancel_event if cancel_event is not None else self._cancel_event
        eff_prog = progress_cb if progress_cb is not None else self._progress_cb
        t0 = time.perf_counter()
        try:
            if self._is_thrift:
                exec_sql = self._inline_params_for_thrift(clean_sql, params) if params is not None else clean_sql
                rows: List[Tuple[Any, ...]] = []
                if fetch == "none":
                    self._execute_thrift_statement(
                        exec_sql,
                        timeout_sec=eff_timeout,
                        cancel_event=eff_cancel,
                        progress_cb=eff_prog,
                    )
                else:
                    eff_max = 1 if fetch == "one" else (0 if max_rows is None else max(0, int(max_rows)))
                    raw_rows = self._execute_thrift_query(
                        exec_sql,
                        max_rows=eff_max,
                        timeout_sec=eff_timeout,
                        cancel_event=eff_cancel,
                        progress_cb=eff_prog,
                    )
                    if fetch == "one":
                        if raw_rows:
                            first = raw_rows[0]
                            rows = [
                                tuple(
                                    normalize_db_value(v)
                                    for v in (first if isinstance(first, (list, tuple)) else (first,))
                                )
                            ]
                    elif fetch == "all":
                        rows = [
                            tuple(
                                normalize_db_value(v)
                                for v in (r if isinstance(r, (list, tuple)) else (r,))
                            )
                            for r in raw_rows
                        ]
                elapsed_ms = int(round((time.perf_counter() - t0) * 1000.0))
                return SqlExecResult(rowcount=-1, columns=[], rows=rows, elapsed_ms=elapsed_ms)

            cur = self.raw_conn.cursor()
            try:
                with self._active_cur_lock:
                    self._active_cursor = cur
                try:
                    jdbc_kw: Dict[str, Any] = {}
                    if self._is_jdbc and eff_timeout is not None and _supports_kwarg(cur.execute, "timeout_sec"):
                        jdbc_kw["timeout_sec"] = eff_timeout
                    if params is not None:
                        exec_sql = adapt_sql_placeholders(clean_sql, self._param_style)
                        if jdbc_kw:
                            cur.execute(exec_sql, params, **jdbc_kw)
                        else:
                            cur.execute(exec_sql, params)
                    else:
                        if jdbc_kw:
                            cur.execute(clean_sql, **jdbc_kw)
                        else:
                            cur.execute(clean_sql)
                    cols = [str(d[0]) for d in (cur.description or [])]
                    rows = []
                    if fetch == "one":
                        one = cur.fetchone()
                        if one is not None:
                            rows = [tuple(normalize_db_value(v) for v in one)]
                    elif fetch == "all":
                        if max_rows is not None and int(max_rows) > 0 and callable(getattr(cur, "fetchmany", None)):
                            raw_rows = cur.fetchmany(int(max_rows)) or []
                        else:
                            raw_rows = cur.fetchall() or []
                        rows = [tuple(normalize_db_value(v) for v in r) for r in raw_rows]
                    raw_rc = getattr(cur, "rowcount", -1)
                    rc = int(raw_rc) if raw_rc is not None else -1
                    elapsed_ms = int(round((time.perf_counter() - t0) * 1000.0))
                    return SqlExecResult(rowcount=rc, columns=cols, rows=rows, elapsed_ms=elapsed_ms)
                finally:
                    with self._active_cur_lock:
                        if self._active_cursor is cur:
                            self._active_cursor = None
            finally:
                try:
                    cur.close()
                except Exception:
                    pass
        except BaseException as exc:
            if is_transport_broken_error(exc) or bool(getattr(self.raw_conn, "is_broken", False)):
                self.mark_broken(str(exc))
            raise

    def query_all(self, sql: str, params: Optional[Sequence[Any]] = None) -> List[Tuple[Any, ...]]:
        return self.execute(sql, params=params, fetch="all").rows

    def query_one(self, sql: str, params: Optional[Sequence[Any]] = None) -> Optional[Tuple[Any, ...]]:
        rows = self.execute(sql, params=params, fetch="one").rows
        return rows[0] if rows else None

    def query_scalar(self, sql: str, params: Optional[Sequence[Any]] = None, default: Any = None) -> Any:
        row = self.query_one(sql, params=params)
        if row is None or len(row) == 0:
            return default
        return row[0]

    def _run_probe(self, sql: str, params: Optional[Sequence[Any]], *, fetch: str) -> Optional[SqlExecResult]:
        """事务安全的试探性只读查询：失败时自动回滚 SAVEPOINT 或隐式事务，杜绝 PG/DWS INERROR 污染；绝不吞掉断连/超时/中断异常."""
        if self._in_transaction and self.supports_savepoint:
            self._probe_seq += 1
            sp_name = f"sp_probe_{self._probe_seq}"
            try:
                with self.savepoint(sp_name):
                    return self.execute(sql, params=params, fetch=fetch)
            except BaseException as exc:
                if isinstance(exc, (KeyboardInterrupt, SystemExit, InterruptedError)):
                    raise
                if self.is_broken or is_transport_broken_error(exc):
                    self.mark_broken(str(exc))
                    raise
                return None
        try:
            return self.execute(sql, params=params, fetch=fetch)
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit, InterruptedError)):
                raise
            if self.is_broken or is_transport_broken_error(exc):
                self.mark_broken(str(exc))
                raise
            self._rollback_implicit_tx()
            return None

    def probe_all(self, sql: str, params: Optional[Sequence[Any]] = None) -> Optional[List[Tuple[Any, ...]]]:
        res = self._run_probe(sql, params, fetch="all")
        return res.rows if res is not None else None

    def probe_one(self, sql: str, params: Optional[Sequence[Any]] = None) -> Optional[Tuple[Any, ...]]:
        res = self._run_probe(sql, params, fetch="one")
        if res is None or not res.rows:
            return None
        return res.rows[0]

    def probe_scalar(self, sql: str, params: Optional[Sequence[Any]] = None, default: Any = None) -> Any:
        row = self.probe_one(sql, params=params)
        if row is None or len(row) == 0:
            return default
        return row[0]

    @staticmethod
    def _clean_probed_col_name(raw_name: Any) -> str:
        s = str(raw_name or "").strip()
        if "." in s:
            s = s.rsplit(".", 1)[-1].strip()
        return s.strip("`\"' \t\r\n\u00a0\u200b\ufeff")

    def probe_query_columns(self, sql: str) -> Optional[List[Tuple[str, str]]]:
        """零行元数据探针：从 Thrift GetResultSetMetadata 或 DB-API/JDBC 游标提取 [(column_name, data_type), ...].

        - 查询被服务端拒绝（如列/表不存在）返回 None；
        - 查询被服务端接受时返回列表（即使驱动未暴露列头也返回 []，可据此确认列存在性）；
        - 全程事务安全，不污染 PG/DWS 事务。
        """
        clean_sql = strip_trailing_semicolon(sql)
        if not clean_sql:
            return None

        if self._is_thrift:
            try:
                raw_cols: Any = None
                opt_raw: Dict[str, Any] = {}
                if self._timeout_sec is not None:
                    opt_raw["timeout_sec"] = self._timeout_sec
                if self._cancel_event is not None:
                    opt_raw["cancel_event"] = self._cancel_event
                if self._progress_cb is not None:
                    opt_raw["progress_cb"] = self._progress_cb
                if callable(getattr(self.raw_conn, "probe_query_schema", None)):
                    fn_ps = self.raw_conn.probe_query_schema
                    kw_ps = _filter_supported_kwargs(fn_ps, opt_raw)
                    raw_cols = fn_ps(clean_sql, **kw_ps) if kw_ps else fn_ps(clean_sql)
                elif callable(getattr(self.raw_conn, "execute_query_with_meta", None)):
                    fn_qm = self.raw_conn.execute_query_with_meta
                    kw_qm = _filter_supported_kwargs(fn_qm, {**opt_raw, "max_rows": 1})
                    raw_cols, _, _ = fn_qm(clean_sql, **kw_qm) if kw_qm else fn_qm(clean_sql)
                else:
                    self._execute_thrift_query(
                        clean_sql,
                        max_rows=1,
                        timeout_sec=self._timeout_sec,
                        cancel_event=self._cancel_event,
                        progress_cb=self._progress_cb,
                    )
                    return []
                out: List[Tuple[str, str]] = []
                for item in raw_cols or ():
                    if isinstance(item, dict):
                        cn = self._clean_probed_col_name(item.get("column_name") or item.get("name"))
                        ct = str(item.get("data_type") or item.get("raw_type") or "").strip()
                    elif isinstance(item, (list, tuple)) and len(item) >= 1:
                        cn = self._clean_probed_col_name(item[0])
                        ct = str(item[1] if len(item) > 1 and item[1] is not None else "").strip()
                    else:
                        cn = self._clean_probed_col_name(getattr(item, "column_name", "") or getattr(item, "name", ""))
                        ct = str(getattr(item, "data_type", "") or getattr(item, "raw_type", "") or "").strip()
                    if cn:
                        out.append((cn, ct))
                return out
            except BaseException as exc:
                if isinstance(exc, (KeyboardInterrupt, SystemExit, InterruptedError)):
                    raise
                if is_transport_broken_error(exc) or bool(getattr(self.raw_conn, "is_broken", False)):
                    self.mark_broken(str(exc))
                    raise
                return None

        def _extract_from_cursor() -> List[Tuple[str, str]]:
            cur = self.raw_conn.cursor()
            try:
                with self._active_cur_lock:
                    self._active_cursor = cur
                try:
                    cur.execute(clean_sql)
                finally:
                    with self._active_cur_lock:
                        if self._active_cursor is cur:
                            self._active_cursor = None
                # 优先尝试 JDBC ResultSetMetaData 获取精确类型与长度（如 VARCHAR(8)）
                rs = getattr(cur, "_rs", None)
                if rs is not None and hasattr(rs, "getMetaData"):
                    try:
                        rsmd = rs.getMetaData()
                        cnt = int(rsmd.getColumnCount())
                        j_cols: List[Tuple[str, str]] = []
                        for idx in range(1, cnt + 1):
                            lbl = rsmd.getColumnLabel(idx) or rsmd.getColumnName(idx) or ""
                            cn = self._clean_probed_col_name(lbl)
                            if not cn:
                                continue
                            tname = str(rsmd.getColumnTypeName(idx) or "").strip()
                            t_up = tname.upper()
                            if t_up in ("VARCHAR", "VARCHAR2", "CHAR", "NVARCHAR", "NCHAR") and "(" not in tname:
                                try:
                                    prec = int(rsmd.getPrecision(idx) or rsmd.getColumnDisplaySize(idx) or 0)
                                    if 0 < prec <= 65535:
                                        tname = f"{tname}({prec})"
                                except Exception:
                                    pass
                            j_cols.append((cn, tname))
                        if j_cols:
                            return j_cols
                    except Exception:
                        pass

                out_cols: List[Tuple[str, str]] = []
                for d in cur.description or ():
                    if not d:
                        continue
                    cn = self._clean_probed_col_name(d[0])
                    if not cn:
                        continue
                    ct = str(d[1]).strip() if len(d) > 1 and isinstance(d[1], str) else ""
                    out_cols.append((cn, ct))
                return out_cols
            finally:
                try:
                    cur.close()
                except Exception:
                    pass

        if self._in_transaction and self.supports_savepoint:
            self._probe_seq += 1
            sp_name = f"sp_probe_{self._probe_seq}"
            try:
                with self.savepoint(sp_name):
                    return _extract_from_cursor()
            except BaseException as exc:
                if isinstance(exc, (KeyboardInterrupt, SystemExit, InterruptedError)):
                    raise
                if self.is_broken or is_transport_broken_error(exc):
                    self.mark_broken(str(exc))
                    raise
                return None
        try:
            return _extract_from_cursor()
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit, InterruptedError)):
                raise
            if self.is_broken or is_transport_broken_error(exc):
                self.mark_broken(str(exc))
                raise
            self._rollback_implicit_tx()
            return None

    def reset_idle_transaction(self) -> None:
        """在开启显式写入事务或连续元信息只读探测后，清理底层可能残留的隐式读事务."""
        self._rollback_implicit_tx()

    @contextlib.contextmanager
    def savepoint(self, name: str) -> Iterator[None]:
        """在事务内包裹显式 SAVEPOINT，避免试探性语句失败污染整个 PG/DWS 事务."""
        clean_name = str(name or "").strip()
        if not _SAFE_SAVEPOINT_RE.match(clean_name):
            raise ValueError(f"非法 SAVEPOINT 名称: {name!r}")
        if not (self._in_transaction and self.supports_savepoint):
            yield
            return
        self.execute(f"SAVEPOINT {clean_name}")
        try:
            yield
        except Exception:
            try:
                self.execute(f"ROLLBACK TO SAVEPOINT {clean_name}")
                self.execute(f"RELEASE SAVEPOINT {clean_name}")
            except Exception:
                pass
            raise
        else:
            try:
                self.execute(f"RELEASE SAVEPOINT {clean_name}")
            except Exception:
                pass


class TableLockConflictError(RuntimeError):
    """目标表正在被另一个活跃任务变更时抛出."""

    def __init__(self, message: str, *, locked_tables: Optional[Dict[str, str]] = None) -> None:
        super().__init__(message)
        self.locked_tables: Dict[str, str] = dict(locked_tables or {})
        self.conflict_run_ids: List[str] = sorted(
            {str(rid).strip() for rid in self.locked_tables.values() if str(rid or "").strip()}
        )


class TableLockRegistry:
    """进程内 (connection_id, schema.table) 粒度自愈式并发写互斥锁注册表."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._held: Dict[Tuple[str, str], str] = {}

    @staticmethod
    def _norm_key(connection_id: str, fq_table: str) -> Tuple[str, str]:
        return (str(connection_id or "").strip(), str(fq_table or "").strip().lower())

    @staticmethod
    def _safe_pred(fn: Callable[[str], bool], owner_id: str, *, default: bool) -> bool:
        try:
            return bool(fn(owner_id))
        except Exception:
            return default

    def release_owner(self, owner_run_id: str) -> int:
        """释放指定 owner_run_id 持有的全部表锁，返回释放数量."""
        target = str(owner_run_id or "").strip()
        if not target:
            return 0
        with self._guard:
            to_drop = [k for k, v in self._held.items() if v == target]
            for k in to_drop:
                self._held.pop(k, None)
            return len(to_drop)

    def prune_dead_owners(self, is_alive_fn: Callable[[str], bool]) -> List[str]:
        """扫描并驱逐所有已失活的占锁者，返回被驱逐的唯一 owner_run_id 列表."""
        with self._guard:
            owners = sorted(set(self._held.values()))
        dead_set = {
            oid for oid in owners if not self._safe_pred(is_alive_fn, oid, default=True)
        }
        if not dead_set:
            return []
        evicted_set: set[str] = set()
        with self._guard:
            to_drop = [k for k, v in self._held.items() if v in dead_set]
            for k in to_drop:
                owner = self._held.pop(k, None)
                if owner is not None:
                    evicted_set.add(owner)
        return sorted(evicted_set)

    def _evict_owners(self, owner_ids: Iterable[str]) -> List[str]:
        target_set = {str(o).strip() for o in owner_ids if str(o or "").strip()}
        if not target_set:
            return []
        evicted_set: set[str] = set()
        with self._guard:
            to_drop = [k for k, v in self._held.items() if v in target_set]
            for k in to_drop:
                owner = self._held.pop(k, None)
                if owner is not None:
                    evicted_set.add(owner)
        return sorted(evicted_set)

    def acquire_many(
        self,
        connection_id: str,
        fq_tables: Iterable[str],
        owner_run_id: str,
        *,
        is_alive_fn: Optional[Callable[[str], bool]] = None,
        is_cancelling_fn: Optional[Callable[[str], bool]] = None,
        on_interrupt_owner: Optional[Callable[[str], None]] = None,
        on_reclaim_owner: Optional[Callable[[str], None]] = None,
        cancel_wait_sec: float = 3.5,
    ) -> List[Tuple[str, str]]:
        keys = sorted({self._norm_key(connection_id, t) for t in fq_tables if str(t or "").strip()})
        if not keys:
            return []

        def _try_acquire_or_conflicts() -> Tuple[bool, Dict[str, str]]:
            with self._guard:
                conflicts: Dict[str, str] = {}
                for k in keys:
                    existing = self._held.get(k)
                    if existing is not None and existing != owner_run_id:
                        conflicts[k[1]] = existing
                if not conflicts:
                    for k in keys:
                        self._held[k] = owner_run_id
                    return True, {}
                return False, conflicts

        acquired, conflicts = _try_acquire_or_conflicts()
        if acquired:
            return keys

        # 第 1 步：驱逐所有已失活的冲突占锁者，并在锁外触发回收回调
        if is_alive_fn is not None:
            conflict_owners = sorted(set(conflicts.values()))
            dead_owners = [
                oid for oid in conflict_owners if not self._safe_pred(is_alive_fn, oid, default=True)
            ]
            if dead_owners:
                evicted_dead = self._evict_owners(dead_owners)
                if on_reclaim_owner is not None:
                    for oid in evicted_dead:
                        try:
                            on_reclaim_owner(oid)
                        except Exception:
                            pass
                acquired, conflicts = _try_acquire_or_conflicts()
                if acquired:
                    return keys

        # 第 2 步：对正在取消中的冲突占锁者发送中断并短暂轮询等待，超时则强制回收
        if is_cancelling_fn is not None and conflicts:
            conflict_owners = sorted(set(conflicts.values()))
            cancelling_owners = [
                oid for oid in conflict_owners if self._safe_pred(is_cancelling_fn, oid, default=False)
            ]
            if cancelling_owners:
                cancelling_set = set(cancelling_owners)
                if on_interrupt_owner is not None:
                    for oid in cancelling_owners:
                        try:
                            on_interrupt_owner(oid)
                        except Exception:
                            pass

                deadline = time.monotonic() + max(0.0, float(cancel_wait_sec))
                while True:
                    # 若全部目标键均已空闲，直接原子加锁返回
                    acquired, conflicts = _try_acquire_or_conflicts()
                    if acquired:
                        return keys

                    # 若取消中的占锁者已释放全部冲突键，提前结束等待
                    still_cancelling = {
                        oid for oid in conflicts.values() if oid in cancelling_set
                    }
                    if not still_cancelling:
                        break

                    # 若其中有占锁者在等待期间已失活，提前驱逐并回收
                    if is_alive_fn is not None:
                        newly_dead = [
                            oid
                            for oid in sorted(still_cancelling)
                            if not self._safe_pred(is_alive_fn, oid, default=True)
                        ]
                        if newly_dead:
                            evicted_now = self._evict_owners(newly_dead)
                            if on_reclaim_owner is not None:
                                for oid in evicted_now:
                                    try:
                                        on_reclaim_owner(oid)
                                    except Exception:
                                        pass
                            acquired, conflicts = _try_acquire_or_conflicts()
                            if acquired:
                                return keys
                            still_cancelling = {
                                oid for oid in conflicts.values() if oid in cancelling_set
                            }
                            if not still_cancelling:
                                break

                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(0.05, remaining))

                # 超时仍持有锁的取消中占锁者：强制驱逐其全部锁并调用回收回调
                with self._guard:
                    stuck_cancelling = sorted(
                        {
                            self._held[k]
                            for k in keys
                            if k in self._held and self._held[k] in cancelling_set
                        }
                    )
                if stuck_cancelling:
                    evicted_stuck = self._evict_owners(stuck_cancelling)
                    if on_reclaim_owner is not None:
                        for oid in evicted_stuck:
                            try:
                                on_reclaim_owner(oid)
                            except Exception:
                                pass

        # 第 3 步：最终原子复检——若零冲突则立即加锁，否则抛出结构化冲突异常
        acquired, final_conflicts = _try_acquire_or_conflicts()
        if acquired:
            return keys

        detail = ", ".join(f"{tbl}(占用任务 {rid})" for tbl, rid in final_conflicts.items())
        raise TableLockConflictError(
            f"存在正在执行变更的目标表，为防止锁冲突与脏写已拦截：{detail}",
            locked_tables=final_conflicts,
        )

    def release_many(self, keys: Iterable[Tuple[str, str]], owner_run_id: str) -> None:
        with self._guard:
            for k in keys:
                if self._held.get(k) == owner_run_id:
                    self._held.pop(k, None)

    def snapshot(self) -> Dict[str, str]:
        with self._guard:
            return {f"{cid}::{tbl}": rid for (cid, tbl), rid in self._held.items()}


TABLE_LOCK_REGISTRY = TableLockRegistry()


def get_connection_profile_snapshot(ctx: Any, connection_id: str) -> Dict[str, Any]:
    """提取数据源快照信息用于审计账本固化."""
    prof = ctx.connection_hub.require_profile(connection_id)
    db_type = str(getattr(prof, "db_type", "") or "").upper()
    name = str(getattr(prof, "name", "") or connection_id)
    host = str(getattr(prof, "host", "") or "")
    port = getattr(prof, "port", "")
    dbname = str(getattr(prof, "dbname", "") or "")
    default_schema = str(getattr(prof, "default_schema", "") or "")
    sqlite_path = str(getattr(prof, "sqlite_path", "") or "")
    if db_type == "SQLITE":
        target = f"sqlite://{sqlite_path or dbname} (schema={default_schema or 'main'})"
    else:
        hp = f"{host}:{port}" if host and port else (host or "local")
        target = f"{hp}/{dbname}" + (f" (schema={default_schema})" if default_schema else "")
    return {
        "connection_id": connection_id,
        "connection_name": name,
        "db_type": db_type,
        "default_schema": default_schema,
        "target_snapshot": target,
    }


@contextlib.contextmanager
def open_readonly_session(
    ctx: Any,
    connection_id: str,
    *,
    timeout_sec: int = 30,
    run_handle: Any = None,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Iterator[ManagedDbSession]:
    """打开只读探测会话（优先底座 readonly_session；多线程下自动挂载 JVM 并注册活跃会话供中断）."""
    ensure_jvm_thread_attached()
    prof = ctx.connection_hub.require_profile(connection_id)
    db_type = str(getattr(prof, "db_type", "") or "").upper()
    eff_cancel = cancel_event if cancel_event is not None else (
        getattr(run_handle, "cancel_event", None) if run_handle is not None else None
    )
    hub_ro = ctx.connection_hub.readonly_session
    ro_kwargs: Dict[str, Any] = {"timeout_sec": timeout_sec}
    if _supports_kwarg(hub_ro, "statement_timeout_sec"):
        ro_kwargs["statement_timeout_sec"] = timeout_sec
    with hub_ro(connection_id, **ro_kwargs) as raw_conn:
        _configure_sqlite_connection(raw_conn, timeout_sec=timeout_sec)
        sess = ManagedDbSession(
            raw_conn,
            db_type=db_type,
            writable=False,
            supports_savepoint=False,
            timeout_sec=timeout_sec,
            cancel_event=eff_cancel,
            progress_cb=progress_cb,
        )
        if run_handle is not None and callable(getattr(run_handle, "add_session", None)):
            run_handle.add_session(sess)
        try:
            yield sess
        finally:
            if run_handle is not None and callable(getattr(run_handle, "remove_session", None)):
                run_handle.remove_session(sess)
            if not sess.is_broken:
                sess.reset_idle_transaction()


@contextlib.contextmanager
def open_writable_session(
    ctx: Any,
    connection_id: str,
    *,
    timeout_sec: int = 120,
    supports_savepoint: bool = True,
    run_handle: Any = None,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Iterator[ManagedDbSession]:
    """打开可写变更会话（真实 Data.O.G 走 connection_hub.session；离线 SDK 沙箱 SQLite 自动降级本地直连）."""
    ensure_jvm_thread_attached()
    prof = ctx.connection_hub.require_profile(connection_id)
    db_type = str(getattr(prof, "db_type", "") or "").upper()
    eff_cancel = cancel_event if cancel_event is not None else (
        getattr(run_handle, "cancel_event", None) if run_handle is not None else None
    )

    if hasattr(ctx.connection_hub, "session"):
        hub_sess = ctx.connection_hub.session
        sess_kwargs: Dict[str, Any] = {"timeout_sec": timeout_sec}
        if _supports_kwarg(hub_sess, "statement_timeout_sec"):
            sess_kwargs["statement_timeout_sec"] = timeout_sec
        with hub_sess(connection_id, **sess_kwargs) as raw_conn:
            _configure_sqlite_connection(raw_conn, timeout_sec=timeout_sec)
            sess = ManagedDbSession(
                raw_conn,
                db_type=db_type,
                writable=True,
                supports_savepoint=supports_savepoint,
                timeout_sec=timeout_sec,
                cancel_event=eff_cancel,
                progress_cb=progress_cb,
            )
            if run_handle is not None and callable(getattr(run_handle, "add_session", None)):
                run_handle.add_session(sess)
            try:
                yield sess
            finally:
                if run_handle is not None and callable(getattr(run_handle, "remove_session", None)):
                    run_handle.remove_session(sess)
                if not sess.is_broken:
                    sess.cleanup_for_pool()
        return

    # 离线 SDK 沙箱兼容：仅允许本地 SQLite 文件降级直连读写
    if db_type == "SQLITE":
        sqlite_path = str(getattr(prof, "sqlite_path", "") or "").strip()
        if not sqlite_path:
            raise RuntimeError(f"SQLite 连接 [{connection_id}] 缺少 sqlite_path，无法建立可写会话")
        raw_conn = sqlite3.connect(sqlite_path, timeout=max(10.0, float(timeout_sec)), check_same_thread=False)
        raw_conn.row_factory = sqlite3.Row
        raw_conn.isolation_level = None
        _configure_sqlite_connection(raw_conn, timeout_sec=timeout_sec)
        sess = ManagedDbSession(
            raw_conn,
            db_type=db_type,
            writable=True,
            supports_savepoint=supports_savepoint,
            timeout_sec=timeout_sec,
            cancel_event=eff_cancel,
            progress_cb=progress_cb,
        )
        if run_handle is not None and callable(getattr(run_handle, "add_session", None)):
            run_handle.add_session(sess)
        try:
            yield sess
        finally:
            if run_handle is not None and callable(getattr(run_handle, "remove_session", None)):
                run_handle.remove_session(sess)
            try:
                if not sess.is_broken:
                    sess.cleanup_for_pool()
            finally:
                raw_conn.close()
        return

    raise RuntimeError(
        f"当前宿主 ConnectionHub 未暴露可写 session() 接口，不支持对 {db_type} 数据源执行写变更（请挂载至真实 Data.O.G 运行）"
    )
