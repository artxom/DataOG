"""纯 Python 星环 Transwarp Inceptor / HiveServer2 Thrift 协议客户端."""

from __future__ import annotations

import contextlib
import errno
import logging
import socket
import struct
import threading
import time
from typing import Any, Callable, Dict, Generator, List, Optional, Tuple

from core.platform.dialects.identifiers import validate_identifier
from core.platform.models import ColumnMeta
from core.platform.readonly_guard import (
    ReadOnlyViolationError,
    _BANNED_UNQUOTED_WORDS,
    _DANGEROUS_FUNCTIONS,
    _DANGEROUS_PACKAGES,
    _lex_sql,
    validate_readonly_sql,
)

logger = logging.getLogger("dataog")

# 仅在 readonly=True 且为星环/Hive 原生只读诊断命令时额外放行的 SHOW 子类
_INCEPTOR_READONLY_SHOW_TARGETS = frozenset(
    {
        "LOCKS",
        "TRANSACTIONS",
        "SESSIONS",
        "QUERIES",
        "TBLPROPERTIES",
        "COMPACTIONS",
    }
)


class InceptorThriftClient:
    """高兼容纯 Python HiveServer2 Thrift 客户端（全面适配星环 Inceptor 各版本默认 10000 端口）.

    核心特性：
    1. 严格遵循 TCLIService.thrift 规范提取 TOpenSessionResp.sessionHandle (field 3)；
    2. 支持协议版本自动协商 (V5 -> V6 -> V4 -> V3 -> V1) 与传输层自动协商回退
       (SASL PLAIN / NOSASL UNFRAMED / NOSASL FRAMED)，遇到网络级不可达错误立即短路；
    3. 三层解耦超时 (`connect_timeout` / `rpc_timeout` / `statement_timeout`) 与跨平台 TCP Keepalive；
    4. HiveServer2 异步执行 (`runAsync=True`) + 自适应退避 `GetOperationStatus` 轮询 +
       `CancelOperation` 服务端作业取消与线程安全 `cancel()`；
    5. Thrift 帧长度上限保护、`_seq_id` 严格校验、UNFRAMED 完整性校验、损坏连接自动隔离，
       以及真分页 `FetchResults` (`execute_query` / `execute_query_with_meta` / `iter_query_batches`)。
    """

    T_STOP = 0
    T_BOOL = 2
    T_BYTE = 3
    T_DOUBLE = 4
    T_I16 = 6
    T_I32 = 8
    T_I64 = 10
    T_STRING = 11
    T_STRUCT = 12
    T_MAP = 13
    T_SET = 14
    T_LIST = 15

    SASL_START = 1
    SASL_OK = 2
    SASL_BAD = 3
    SASL_ERROR = 4
    SASL_COMPLETE = 5

    # TCLIService.thrift TOperationState
    OP_STATE_INITIALIZED = 0
    OP_STATE_RUNNING = 1
    OP_STATE_FINISHED = 2
    OP_STATE_CANCELED = 3
    OP_STATE_CLOSED = 4
    OP_STATE_ERROR = 5
    OP_STATE_UNKNOWN = 6
    OP_STATE_PENDING = 7
    OP_STATE_TIMEDOUT = 8

    OP_STATE_NAMES = {
        0: "INITIALIZED",
        1: "RUNNING",
        2: "FINISHED",
        3: "CANCELED",
        4: "CLOSED",
        5: "ERROR",
        6: "UNKNOWN",
        7: "PENDING",
        8: "TIMEDOUT",
    }

    MAX_FRAME_BYTES = 256 * 1024 * 1024  # 256 MB
    _RECV_SLICE_SEC = 0.5
    _POLL_BACKOFFS: Tuple[float, ...] = (0.05, 0.1, 0.25, 0.5, 1.0, 2.0)

    HIVE_TYPE_MAP = {
        0: "BOOLEAN",
        1: "TINYINT",
        2: "SMALLINT",
        3: "INT",
        4: "BIGINT",
        5: "FLOAT",
        6: "DOUBLE",
        7: "STRING",
        8: "TIMESTAMP",
        9: "BINARY",
        10: "ARRAY",
        11: "MAP",
        12: "STRUCT",
        13: "UNIONTYPE",
        15: "DECIMAL",
        16: "NULL",
        17: "DATE",
        18: "VARCHAR",
        19: "CHAR",
        20: "INTERVAL_YEAR_MONTH",
        21: "INTERVAL_DAY_TIME",
    }

    def __init__(
        self,
        host: str,
        port: int = 10000,
        dbname: str = "default",
        user: str = "hive",
        password: str = "",
        auth_mode: str = "LDAP",
        timeout: float = 12.0,
        *,
        connect_timeout: Optional[float] = None,
        rpc_timeout: Optional[float] = None,
        statement_timeout: Optional[float] = None,
        readonly: bool = False,
    ) -> None:
        self.host = host.strip()
        self.port = int(port or 10000)
        self.dbname = (dbname or "default").strip() or "default"
        self.user = (user or "anonymous").strip() or "anonymous"
        self.raw_password = password or ""
        self.auth_mode = (auth_mode or "LDAP").strip().upper()
        if self.raw_password:
            self.password = self.raw_password
        elif self.auth_mode == "LDAP":
            self.password = ""
        else:
            self.password = "anonymous"

        base_timeout = max(1.0, float(timeout if timeout is not None else 12.0))
        self.statement_timeout = max(
            1.0,
            float(statement_timeout if statement_timeout is not None else base_timeout),
        )
        self.connect_timeout = max(
            1.0,
            float(
                connect_timeout
                if connect_timeout is not None
                else min(15.0, self.statement_timeout)
            ),
        )
        self._explicit_rpc_timeout = rpc_timeout is not None
        self.rpc_timeout = max(
            1.0,
            float(
                rpc_timeout
                if rpc_timeout is not None
                else min(45.0, self.statement_timeout)
            ),
        )
        # 向后兼容旧属性名
        self.timeout = self.statement_timeout
        self.readonly = bool(readonly)

        self._sock: Optional[socket.socket] = None
        self._seq_id = 0
        self._session_handle: Optional[Tuple[bytes, bytes]] = None
        self._protocol_version = 4
        self._transport_framing = "SASL"

        self._rpc_lock = threading.RLock()
        self._cancel_requested = threading.Event()
        self._active_cancel_event: Optional[threading.Event] = None
        self._cur_rpc_timeout: Optional[float] = None
        self._cur_honor_cancel: bool = True
        self._broken = False

    def __enter__(self) -> "InceptorThriftClient":
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    @property
    def is_broken(self) -> bool:
        """连接是否已因网络超时、帧错位或中断读流而损坏（不可继续复用）."""
        return bool(getattr(self, "_broken", False))

    def set_statement_timeout(self, timeout_sec: float) -> None:
        """动态更新单条语句总超时上限（供温连接复用或单查询覆写使用）."""
        eff = max(1.0, float(timeout_sec))
        self.statement_timeout = eff
        self.timeout = eff
        if not getattr(self, "_explicit_rpc_timeout", False):
            self.rpc_timeout = max(1.0, min(45.0, eff))

    def cancel(self) -> None:
        """线程安全地请求取消当前运行中的语句（绝不跨线程并发写入底层 socket）."""
        self._cancel_requested.set()

    def reset_cancel(self) -> None:
        """重置取消信号，允许在连接未损坏时继续复用会话."""
        self._cancel_requested.clear()

    def _is_cancelled(self, cancel_event: Optional[threading.Event] = None) -> bool:
        if self._cancel_requested.is_set():
            return True
        if cancel_event is not None and cancel_event.is_set():
            return True
        active_ev = getattr(self, "_active_cancel_event", None)
        if active_ev is not None and active_ev.is_set():
            return True
        return False

    def _wait_interruptible(
        self, seconds: float, cancel_event: Optional[threading.Event] = None
    ) -> bool:
        """可中断休眠：收到 self.cancel() 或外部 cancel_event 时立即返回 True."""
        end = time.monotonic() + max(0.0, float(seconds))
        while True:
            if self._is_cancelled(cancel_event):
                return True
            rem = end - time.monotonic()
            if rem <= 0:
                return False
            if self._cancel_requested.wait(timeout=min(0.05, rem)):
                return True

    @contextlib.contextmanager
    def _cancel_scope(
        self, cancel_event: Optional[threading.Event]
    ) -> Generator[None, None, None]:
        prev = getattr(self, "_active_cancel_event", None)
        if cancel_event is not None:
            self._active_cancel_event = cancel_event
        try:
            yield
        finally:
            self._active_cancel_event = prev

    def _mark_broken(self) -> None:
        self._broken = True
        self._close_socket_only()

    @staticmethod
    def _configure_socket_keepalive(sock: Any) -> None:
        """开启 TCP_NODELAY 与跨平台 SO_KEEPALIVE（15s 空闲探测、5s 间隔、6 次重试）."""
        if sock is None or not hasattr(sock, "setsockopt"):
            return
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except OSError:
            return
        # Windows: SIO_KEEPALIVE_VALS (onoff=1, keepalivetime=15000ms, keepaliveinterval=5000ms)
        if hasattr(socket, "SIO_KEEPALIVE_VALS") and hasattr(sock, "ioctl"):
            try:
                sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 15000, 5000))
                return
            except OSError:
                pass
        # Linux: TCP_KEEPIDLE / TCP_KEEPINTVL / TCP_KEEPCNT
        # macOS: TCP_KEEPALIVE / TCP_KEEPINTVL / TCP_KEEPCNT
        idle_opt = getattr(socket, "TCP_KEEPIDLE", None)
        if idle_opt is None:
            idle_opt = getattr(socket, "TCP_KEEPALIVE", None)
        if idle_opt is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, idle_opt, 15)
            except OSError:
                pass
        intvl_opt = getattr(socket, "TCP_KEEPINTVL", None)
        if intvl_opt is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, intvl_opt, 5)
            except OSError:
                pass
        cnt_opt = getattr(socket, "TCP_KEEPCNT", None)
        if cnt_opt is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, cnt_opt, 6)
            except OSError:
                pass

    @staticmethod
    def _is_network_connect_error(exc: BaseException) -> bool:
        """判定是否为网络层不可达/连接拒绝/建连超时，命中时立即短路 3x5 协商循环."""
        if isinstance(
            exc, (TimeoutError, socket.timeout, ConnectionRefusedError, socket.gaierror)
        ):
            return True
        if isinstance(exc, OSError):
            err_no = getattr(exc, "errno", None)
            if err_no in {
                getattr(errno, "ENETUNREACH", -1),
                getattr(errno, "EHOSTUNREACH", -1),
                getattr(errno, "ECONNREFUSED", -1),
                getattr(errno, "ETIMEDOUT", -1),
                getattr(errno, "EHOSTDOWN", -1),
                getattr(errno, "ENETDOWN", -1),
            }:
                return True
        return False

    @classmethod
    def _validate_readonly_statement(cls, sql: str) -> None:
        """readonly=True 时执行双模态只读校验：放行标准只读查询、单库 USE 及只读诊断 SHOW，阻断一切 DML/DDL."""
        try:
            validate_readonly_sql(sql, db_type="INCEPTOR")
            return
        except ReadOnlyViolationError as first_exc:
            cleaned = (sql or "").strip()
            if not cleaned or "\x00" in cleaned:
                raise first_exc
            # 双模态词法扫描检查 Inceptor 特有合法只读语句：USE <ident> 或 SHOW LOCKS/TRANSACTIONS/SESSIONS/QUERIES/TBLPROPERTIES/COMPACTIONS
            try:
                toks_ansi = _lex_sql(
                    cleaned, backslash_escape=False, allow_pg_hash_op=False
                )
                toks_bs = _lex_sql(
                    cleaned, backslash_escape=True, allow_pg_hash_op=False
                )
            except ReadOnlyViolationError:
                raise first_exc

            for toks in (toks_ansi, toks_bs):
                working = list(toks)
                if working and working[-1].kind == "SEMI":
                    working.pop()
                if not working or any(t.kind == "SEMI" for t in working):
                    raise first_exc
                first = working[0]
                if first.kind != "WORD":
                    raise first_exc
                if first.upper == "USE":
                    if len(working) != 2 or working[1].kind not in ("WORD", "QIDENT"):
                        raise first_exc
                    continue
                if first.upper == "SHOW":
                    if (
                        len(working) < 2
                        or working[1].kind != "WORD"
                        or working[1].upper not in _INCEPTOR_READONLY_SHOW_TARGETS
                    ):
                        raise first_exc
                    total = len(working)
                    for idx, tok in enumerate(working):
                        nxt = working[idx + 1] if idx + 1 < total else None
                        if (
                            tok.kind in ("WORD", "QIDENT")
                            and nxt is not None
                            and nxt.kind == "LP"
                            and tok.upper in _DANGEROUS_FUNCTIONS
                        ):
                            raise first_exc
                        if (
                            tok.kind in ("WORD", "QIDENT")
                            and nxt is not None
                            and nxt.kind == "DOT"
                            and tok.upper in _DANGEROUS_PACKAGES
                        ):
                            raise first_exc
                        if tok.kind == "WORD" and (
                            tok.upper in _BANNED_UNQUOTED_WORDS
                            or tok.upper in ("CREATE", "REPLACE", "TRUNCATE", "SET")
                        ):
                            raise first_exc
                    continue
                raise first_exc

    def _recv_exact(
        self,
        n: int,
        *,
        deadline: Optional[float] = None,
        honor_cancel: bool = True,
        cancel_event: Optional[threading.Event] = None,
    ) -> bytes:
        sock = self._sock
        if sock is None:
            raise ConnectionError("星环 Inceptor HiveServer2 连接已断开")
        if n <= 0:
            return b""

        eff_deadline = (
            deadline
            if deadline is not None
            else (time.monotonic() + float(getattr(self, "rpc_timeout", 45.0)))
        )
        has_settimeout = hasattr(sock, "settimeout")
        prev_timeout = sock.gettimeout() if hasattr(sock, "gettimeout") else None
        use_recv_into = hasattr(sock, "recv_into")
        buf = bytearray(n) if use_recv_into else bytearray()
        view = memoryview(buf) if use_recv_into else None
        pos = 0

        try:
            while pos < n:
                if honor_cancel and self._is_cancelled(cancel_event):
                    self._mark_broken()
                    raise InterruptedError("星环 Inceptor 网络读取已被用户取消")
                rem = eff_deadline - time.monotonic()
                if rem <= 0:
                    self._mark_broken()
                    raise TimeoutError("星环 Inceptor RPC 读取超时")
                if has_settimeout:
                    slice_to = (
                        min(self._RECV_SLICE_SEC, rem) if honor_cancel else rem
                    )
                    try:
                        sock.settimeout(max(0.01, slice_to))
                    except OSError:
                        pass
                try:
                    if use_recv_into and view is not None:
                        got = sock.recv_into(view[pos:], n - pos)
                        if not got:
                            raise ConnectionError("星环 Inceptor HiveServer2 连接已断开")
                        pos += got
                    else:
                        chunk = sock.recv(n - pos)
                        if not chunk:
                            raise ConnectionError("星环 Inceptor HiveServer2 连接已断开")
                        buf.extend(chunk)
                        pos += len(chunk)
                except (TimeoutError, socket.timeout):
                    if honor_cancel and self._is_cancelled(cancel_event):
                        self._mark_broken()
                        raise InterruptedError("星环 Inceptor 网络读取已被用户取消")
                    if time.monotonic() >= eff_deadline:
                        self._mark_broken()
                        raise TimeoutError("星环 Inceptor RPC 读取超时") from None
                    continue
        finally:
            if has_settimeout and self._sock is sock and prev_timeout is not None:
                try:
                    sock.settimeout(prev_timeout)
                except OSError:
                    pass

        return bytes(buf)

    def _send_sasl_msg(self, status: int, payload: bytes) -> None:
        assert self._sock is not None
        header = struct.pack(">BI", status, len(payload))
        self._sock.sendall(header + payload)

    def _recv_sasl_msg(self, *, deadline: Optional[float] = None) -> Tuple[int, bytes]:
        header = self._recv_exact(5, deadline=deadline, honor_cancel=True)
        status, length = struct.unpack(">BI", header)
        if length > self.MAX_FRAME_BYTES:
            self._mark_broken()
            raise ConnectionError(f"星环 Inceptor SASL 帧长度异常 ({length} bytes)")
        payload = (
            self._recv_exact(length, deadline=deadline, honor_cancel=True)
            if length > 0
            else b""
        )
        return status, payload

    def _perform_sasl_plain_handshake(
        self, pwd_to_use: str, *, deadline: Optional[float] = None
    ) -> None:
        self._send_sasl_msg(self.SASL_START, b"PLAIN")
        auth_bytes = (
            b"\x00"
            + self.user.encode("utf-8")
            + b"\x00"
            + pwd_to_use.encode("utf-8")
        )
        self._send_sasl_msg(self.SASL_OK, auth_bytes)
        while True:
            status, payload = self._recv_sasl_msg(deadline=deadline)
            if status == self.SASL_COMPLETE:
                break
            if status in (self.SASL_BAD, self.SASL_ERROR):
                err_txt = payload.decode("utf-8", errors="replace")
                raise PermissionError(f"星环 Inceptor 账号或密码认证失败 (SASL): {err_txt}")
            self._send_sasl_msg(self.SASL_OK, b"")

    def connect(self) -> None:
        if self.auth_mode == "NOSASL":
            framing_candidates = ["UNFRAMED", "FRAMED", "SASL"]
        else:
            framing_candidates = ["SASL", "UNFRAMED", "FRAMED"]

        proto_candidates = [4, 5, 3, 2, 0]
        last_err: Optional[Exception] = None
        self._cancel_requested.clear()
        connected = False

        for framing in framing_candidates:
            for proto_ver in proto_candidates:
                self._close_socket_only()
                self._broken = False
                try:
                    self._sock = socket.create_connection(
                        (self.host, self.port), timeout=self.connect_timeout
                    )
                except Exception as conn_exc:
                    last_err = conn_exc
                    self._close_socket_only()
                    if self._is_network_connect_error(conn_exc):
                        raise RuntimeError(
                            f"无法建立星环 Inceptor ({self.host}:{self.port}) 会话: {conn_exc}"
                        ) from conn_exc
                    break

                try:
                    self._configure_socket_keepalive(self._sock)
                    self._transport_framing = framing
                    self._protocol_version = proto_ver
                    self._seq_id = 0

                    hs_deadline = time.monotonic() + self.connect_timeout
                    if framing == "SASL":
                        pwd_try = self.password if self.password != "" else "anonymous"
                        try:
                            self._perform_sasl_plain_handshake(
                                pwd_try, deadline=hs_deadline
                            )
                        except PermissionError:
                            self._close_socket_only()
                            raise
                        except Exception as sasl_exc:
                            last_err = sasl_exc
                            self._close_socket_only()
                            # SASL 握手不依赖协议版本，失败时直接切换下一种 framing
                            break

                    self._open_session(proto_ver, rpc_timeout=self.connect_timeout)
                    connected = True
                    break
                except PermissionError:
                    self._close_socket_only()
                    raise
                except Exception as exc:
                    last_err = exc
                    self._close_socket_only()
                    if self._is_network_connect_error(exc):
                        # 同一 framing 在超时/网络错误下不再重跑剩余协议版本
                        break
            if connected:
                break

        if not connected:
            raise RuntimeError(
                f"无法建立星环 Inceptor ({self.host}:{self.port}) 会话: {last_err}"
            )

        if self._sock is not None and hasattr(self._sock, "settimeout"):
            try:
                self._sock.settimeout(self.rpc_timeout)
            except OSError:
                pass

        if self.dbname and self.dbname.lower() != "default":
            try:
                safe_db = validate_identifier(self.dbname, "Inceptor数据库名")
                self.execute_statement(
                    f"USE {safe_db}", timeout_sec=self.connect_timeout
                )
            except Exception as use_exc:
                if self._broken or isinstance(
                    use_exc,
                    (TimeoutError, ConnectionError, OSError, EOFError, InterruptedError),
                ):
                    self._mark_broken()
                    raise
                logger.warning(
                    "星环 Inceptor 连接已建立，但切换默认库 USE %s 未生效 (%s)，将使用服务端默认库。",
                    self.dbname,
                    use_exc,
                )
        if self._sock is not None and hasattr(self._sock, "settimeout"):
            try:
                self._sock.settimeout(self.rpc_timeout)
            except OSError:
                pass

    def _call_rpc(
        self,
        method_name: str,
        body_bytes: bytes,
        *,
        rpc_timeout: Optional[float] = None,
        honor_cancel: bool = True,
        cancel_event: Optional[threading.Event] = None,
    ) -> bytes:
        """在锁保护下设置单次 RPC 超时与取消策略，并以标准 2 参数签名调用 `_send_framed_rpc`."""
        with self._rpc_lock:
            prev_to = self._cur_rpc_timeout
            prev_hc = self._cur_honor_cancel
            prev_ce = self._active_cancel_event
            self._cur_rpc_timeout = rpc_timeout
            self._cur_honor_cancel = honor_cancel
            if cancel_event is not None:
                self._active_cancel_event = cancel_event
            try:
                return self._send_framed_rpc(method_name, body_bytes)
            finally:
                self._cur_rpc_timeout = prev_to
                self._cur_honor_cancel = prev_hc
                self._active_cancel_event = prev_ce

    @classmethod
    def _extract_thrift_seq_id(cls, data: bytes) -> int:
        """从 Thrift Binary strict 响应头中提取 seq_id，并校验头完整性."""
        if len(data) < 12:
            raise ConnectionError("星环 Inceptor 返回不完整的 Thrift 响应头")
        ver_type = struct.unpack_from(">I", data, 0)[0]
        if (ver_type & 0xFFFF0000) != 0x80010000:
            raise ConnectionError(f"星环 Inceptor Thrift 协议头异常: 0x{ver_type:08x}")
        name_len = struct.unpack_from(">I", data, 4)[0]
        if name_len > 256 or 8 + name_len + 4 > len(data):
            raise ConnectionError(f"星环 Inceptor Thrift 响应方法名长度异常: {name_len}")
        return struct.unpack_from(">i", data, 8 + name_len)[0]

    def _send_framed_rpc(self, method_name: str, body_bytes: bytes) -> bytes:
        with self._rpc_lock:
            if self._broken or self._sock is None:
                raise ConnectionError(
                    f"星环 Inceptor 连接已断开或损坏，无法发送 {method_name}"
                )
            eff_timeout = float(
                self._cur_rpc_timeout
                if self._cur_rpc_timeout is not None
                else self.rpc_timeout
            )
            eff_timeout = max(0.5, eff_timeout)
            honor_cancel = bool(self._cur_honor_cancel)
            cancel_event = self._active_cancel_event
            deadline = time.monotonic() + eff_timeout

            if honor_cancel and self._is_cancelled(cancel_event):
                raise InterruptedError(f"星环 Inceptor 在发送 {method_name} 前已被取消")

            self._seq_id = (self._seq_id % 0x7FFFFFFF) + 1
            expected_seq_id = self._seq_id
            name_b = method_name.encode("utf-8")
            msg = (
                struct.pack(">II", 0x80010001, len(name_b))
                + name_b
                + struct.pack(">i", expected_seq_id)
                + body_bytes
                + b"\x00"
            )
            sock = self._sock
            try:
                if hasattr(sock, "settimeout"):
                    try:
                        sock.settimeout(eff_timeout)
                    except OSError:
                        pass

                if self._transport_framing in ("SASL", "FRAMED"):
                    sock.sendall(struct.pack(">I", len(msg)) + msg)
                    len_raw = self._recv_exact(
                        4,
                        deadline=deadline,
                        honor_cancel=honor_cancel,
                        cancel_event=cancel_event,
                    )
                    frame_len = struct.unpack(">I", len_raw)[0]
                    if frame_len == 0 or frame_len > self.MAX_FRAME_BYTES:
                        self._mark_broken()
                        raise ConnectionError(
                            f"星环 Inceptor {method_name} 响应帧长度异常 ({frame_len} bytes)"
                        )
                    resp = self._recv_exact(
                        frame_len,
                        deadline=deadline,
                        honor_cancel=honor_cancel,
                        cancel_event=cancel_event,
                    )
                else:
                    sock.sendall(msg)
                    buf = bytearray()
                    has_settimeout = hasattr(sock, "settimeout")
                    prev_timeout = (
                        sock.gettimeout() if hasattr(sock, "gettimeout") else None
                    )
                    try:
                        while True:
                            if honor_cancel and self._is_cancelled(cancel_event):
                                self._mark_broken()
                                raise InterruptedError(
                                    f"星环 Inceptor 执行 {method_name} 期间已被取消"
                                )
                            rem = deadline - time.monotonic()
                            if rem <= 0:
                                self._mark_broken()
                                raise TimeoutError(
                                    f"星环 Inceptor {method_name} 响应超时 ({eff_timeout:.1f}s)"
                                )
                            if has_settimeout:
                                slice_to = (
                                    min(self._RECV_SLICE_SEC, rem)
                                    if honor_cancel
                                    else rem
                                )
                                try:
                                    sock.settimeout(max(0.01, slice_to))
                                except OSError:
                                    pass
                            try:
                                chunk = sock.recv(65536)
                            except (TimeoutError, socket.timeout):
                                if honor_cancel and self._is_cancelled(cancel_event):
                                    self._mark_broken()
                                    raise InterruptedError(
                                        f"星环 Inceptor 执行 {method_name} 期间已被取消"
                                    )
                                if time.monotonic() >= deadline:
                                    self._mark_broken()
                                    raise TimeoutError(
                                        f"星环 Inceptor {method_name} 响应超时 ({eff_timeout:.1f}s)"
                                    ) from None
                                continue
                            if not chunk:
                                if not buf:
                                    raise ConnectionError(
                                        f"星环 Inceptor 在执行 {method_name} 时断开连接"
                                    )
                                # 对端关闭但消息尚未完整解析
                                self._probe_complete_thrift_message(bytes(buf))
                                break
                            buf.extend(chunk)
                            if len(buf) > self.MAX_FRAME_BYTES:
                                self._mark_broken()
                                raise ConnectionError(
                                    f"星环 Inceptor {method_name} UNFRAMED 响应超过 256MB 上限"
                                )
                            try:
                                self._probe_complete_thrift_message(bytes(buf))
                                break
                            except (struct.error, IndexError):
                                continue
                    finally:
                        if (
                            has_settimeout
                            and self._sock is sock
                            and prev_timeout is not None
                        ):
                            try:
                                sock.settimeout(prev_timeout)
                            except OSError:
                                pass
                    resp = bytes(buf)

                resp_seq_id = self._extract_thrift_seq_id(resp)
                if resp_seq_id != expected_seq_id:
                    self._mark_broken()
                    raise ConnectionError(
                        f"星环 Inceptor {method_name} Thrift 响应 seq_id 错位 "
                        f"(expected={expected_seq_id}, got={resp_seq_id})，已销毁连接"
                    )
                return resp
            except (TimeoutError, ConnectionError, OSError, EOFError, struct.error, IndexError, ValueError):
                self._mark_broken()
                raise

    @classmethod
    def _probe_complete_thrift_message(cls, data: bytes) -> None:
        if len(data) < 12:
            raise IndexError("incomplete header")
        ver_type = struct.unpack_from(">I", data, 0)[0]
        if (ver_type & 0xFFFF0000) != 0x80010000:
            raise ValueError(f"invalid thrift message header: 0x{ver_type:08x}")
        name_len = struct.unpack_from(">I", data, 4)[0]
        if name_len > 256:
            raise ValueError(f"invalid thrift method name length: {name_len}")
        offset = 8 + name_len + 4
        if offset >= len(data):
            raise IndexError("incomplete body")
        cls._read_struct(data, offset)

    @staticmethod
    def _pack_string(val: str) -> bytes:
        b = val.encode("utf-8")
        return struct.pack(">I", len(b)) + b

    @staticmethod
    def _pack_binary(val: bytes) -> bytes:
        return struct.pack(">I", len(val)) + val

    def _pack_handle_id(self, guid: bytes, secret: bytes) -> bytes:
        return (
            struct.pack(">Bh", self.T_STRING, 1)
            + self._pack_binary(guid)
            + struct.pack(">Bh", self.T_STRING, 2)
            + self._pack_binary(secret)
            + b"\x00"
        )

    def _open_session(
        self,
        proto_ver: Optional[int] = None,
        *,
        rpc_timeout: Optional[float] = None,
    ) -> None:
        eff_proto = self._protocol_version if proto_ver is None else int(proto_ver)
        req_body = (
            struct.pack(">Bh", self.T_STRUCT, 1)
            + struct.pack(">Bh", self.T_I32, 1)
            + struct.pack(">i", eff_proto)
            + struct.pack(">Bh", self.T_STRING, 2)
            + self._pack_string(self.user)
            + struct.pack(">Bh", self.T_STRING, 3)
            + self._pack_string(self.password)
            + b"\x00"
        )
        resp = self._call_rpc("OpenSession", req_body, rpc_timeout=rpc_timeout)
        parsed = self._parse_thrift_message(resp)
        res_struct = parsed.get(0, {})
        self._check_status(res_struct.get(1, {}))
        if 2 in res_struct and isinstance(res_struct[2], int):
            self._protocol_version = res_struct[2]

        sess_struct = res_struct.get(3)
        if not isinstance(sess_struct, dict) or 1 not in sess_struct:
            sess_struct = (
                res_struct.get(4, {}) if isinstance(res_struct.get(4), dict) else {}
            )
        handle_id = sess_struct.get(1, {}) if isinstance(sess_struct, dict) else {}
        guid = handle_id.get(1, b"") if isinstance(handle_id, dict) else b""
        secret = handle_id.get(2, b"") if isinstance(handle_id, dict) else b""
        if isinstance(guid, str):
            guid = guid.encode("latin-1")
        if isinstance(secret, str):
            secret = secret.encode("latin-1")
        if not guid:
            raise RuntimeError("OpenSession 未返回有效的 SessionHandle GUID")
        self._session_handle = (guid, secret)

    @staticmethod
    def _decode_thrift_text(val: Any) -> str:
        if isinstance(val, bytes):
            return val.decode("utf-8", errors="replace").strip()
        if isinstance(val, str):
            return val.strip()
        return ""

    @classmethod
    def _extract_info_causes(cls, raw_infos: Any, primary_msg: str = "") -> str:
        """从 HiveServer2 TStatus.infoMessages (field 2) 提取精简根因，过滤冗长 Java 栈帧."""
        if not isinstance(raw_infos, list) or not raw_infos:
            return ""
        primary_low = primary_msg.lower()
        causes: List[str] = []
        fallback_first = ""
        fallback_any = ""
        for item in raw_infos:
            txt = cls._decode_thrift_text(item)
            if not txt:
                continue
            if not fallback_any and txt.lower() not in primary_low:
                fallback_any = txt
            if txt.startswith("*"):
                cleaned = txt.lstrip("*").strip()
                parts = cleaned.rsplit(":", 2)
                if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
                    cleaned = parts[0].strip()
                if cleaned and cleaned.lower() not in primary_low:
                    if cleaned not in causes:
                        causes.append(cleaned)
                        if len(causes) >= 2:
                            break
            elif not fallback_first:
                if ".java:" not in txt and txt.lower() not in primary_low:
                    fallback_first = txt
        if not causes and fallback_first:
            causes.append(fallback_first)
        if not causes and not primary_msg.strip() and fallback_any:
            causes.append(fallback_any)
        joined = " ; ".join(causes)
        return joined[:450]

    @classmethod
    def _check_status(cls, status_struct: Dict[int, Any]) -> None:
        if not isinstance(status_struct, dict):
            return
        code = status_struct.get(1, 0)
        if code in (3, 4):
            sql_state = cls._decode_thrift_text(status_struct.get(3))
            err_code = status_struct.get(4)
            err_msg = cls._decode_thrift_text(status_struct.get(5))
            info_summary = cls._extract_info_causes(
                status_struct.get(2), primary_msg=err_msg
            )

            is_sqlstate_code = (
                len(sql_state) == 5
                and sql_state.isascii()
                and sql_state.isalnum()
            )
            tags: List[str] = []
            if is_sqlstate_code:
                tags.append(f"SQLSTATE={sql_state}")
            if (
                isinstance(err_code, int)
                and not isinstance(err_code, bool)
                and err_code != 0
            ):
                tags.append(f"Code={err_code}")

            detail = err_msg
            if not detail and info_summary:
                detail = info_summary
            elif not detail and sql_state and not is_sqlstate_code:
                detail = sql_state
            elif detail and info_summary and info_summary.lower() not in detail.lower():
                detail = f"{detail} | 根因: {info_summary}"

            tag_str = f" [{', '.join(tags)}]" if tags else ""
            if detail:
                raise RuntimeError(f"星环 Inceptor 执行异常{tag_str}: {detail[:1500]}")
            if tag_str:
                raise RuntimeError(f"星环 Inceptor 执行异常{tag_str}")
            raise RuntimeError(f"星环 Inceptor 执行异常 (statusCode={code})")

    def _encode_op_handle(
        self, op_guid: bytes, op_secret: bytes, op_type: int, has_result_set: bool
    ) -> bytes:
        return (
            struct.pack(">Bh", self.T_STRUCT, 1)
            + self._pack_handle_id(op_guid, op_secret)
            + struct.pack(">Bh", self.T_I32, 2)
            + struct.pack(">i", op_type)
            + struct.pack(">Bh", self.T_BOOL, 3)
            + struct.pack(">B", 1 if has_result_set else 0)
            + b"\x00"
        )

    def _cancel_operation(self, op_handle_bytes: bytes) -> bool:
        """向 HiveServer2 发送 CancelOperation，限时 <=10s 且不受本地取消标志阻断."""
        if self._broken:
            return False
        try:
            req = (
                struct.pack(">Bh", self.T_STRUCT, 1)
                + struct.pack(">Bh", self.T_STRUCT, 1)
                + op_handle_bytes
                + b"\x00"
            )
            cancel_to = min(10.0, max(1.0, self.rpc_timeout))
            resp = self._call_rpc(
                "CancelOperation",
                req,
                rpc_timeout=cancel_to,
                honor_cancel=False,
            )
            if resp:
                try:
                    parsed = self._parse_thrift_message(resp)
                    res_struct = parsed.get(0, {})
                    if isinstance(res_struct, dict):
                        st = res_struct.get(1, {})
                        if isinstance(st, dict) and st.get(1, 0) in (0, 1):
                            return True
                except Exception:
                    return True
            return True
        except Exception:
            return False

    def _close_operation(self, op_handle_bytes: bytes) -> None:
        if self._broken:
            return
        try:
            req = (
                struct.pack(">Bh", self.T_STRUCT, 1)
                + struct.pack(">Bh", self.T_STRUCT, 1)
                + op_handle_bytes
                + b"\x00"
            )
            self._call_rpc(
                "CloseOperation",
                req,
                rpc_timeout=min(5.0, max(1.0, self.rpc_timeout)),
                honor_cancel=False,
            )
        except Exception:
            pass

    def _poll_operation_status(
        self,
        op_handle_bytes: bytes,
        initial_has_result_set: bool,
        *,
        deadline: float,
        eff_timeout: float,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> bool:
        """自适应退避轮询 GetOperationStatus 直至终态，支持服务端超时/取消与进度回调."""
        req = (
            struct.pack(">Bh", self.T_STRUCT, 1)
            + struct.pack(">Bh", self.T_STRUCT, 1)
            + op_handle_bytes
            + b"\x00"
        )
        started_at = time.monotonic()
        polls = 0

        while True:
            if self._is_cancelled(cancel_event):
                self._cancel_operation(op_handle_bytes)
                self._close_operation(op_handle_bytes)
                raise InterruptedError("星环 Inceptor 查询已被用户取消")

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._cancel_operation(op_handle_bytes)
                self._close_operation(op_handle_bytes)
                raise TimeoutError(
                    f"星环 Inceptor 语句执行超过 {eff_timeout:.1f} 秒超时上限，已下发 CancelOperation 中止服务端作业"
                )

            polls += 1
            rpc_to = min(self.rpc_timeout, max(1.0, remaining))
            try:
                status_resp = self._call_rpc(
                    "GetOperationStatus",
                    req,
                    rpc_timeout=rpc_to,
                    honor_cancel=True,
                    cancel_event=cancel_event,
                )
            except InterruptedError:
                if not self._broken:
                    self._cancel_operation(op_handle_bytes)
                    self._close_operation(op_handle_bytes)
                raise

            status_parsed = self._parse_thrift_message(status_resp)
            status_res = status_parsed.get(0, {})
            self._check_status(status_res.get(1, {}))

            raw_state = status_res.get(2)
            op_state = (
                int(raw_state)
                if raw_state is not None
                else self.OP_STATE_FINISHED
            )
            state_name = self.OP_STATE_NAMES.get(op_state, f"STATE_{op_state}")
            task_status = self._decode_thrift_text(status_res.get(6))
            elapsed_sec = round(time.monotonic() - started_at, 3)

            if op_state == self.OP_STATE_FINISHED:
                # TCLIService.thrift: field 9 = bool hasResultSet (field 7 = i64 operationStarted).
                # 仅当 field 9 为 bool 时优先采用；若服务端使用定制 IDL 将 bool 放在 field 7 亦兼容，
                # 绝不将标准 i64 operationStarted 时间戳误判为 bool。
                if 9 in status_res and isinstance(status_res[9], bool):
                    final_has_rs = status_res[9]
                elif 7 in status_res and isinstance(status_res[7], bool):
                    final_has_rs = status_res[7]
                else:
                    final_has_rs = initial_has_result_set
                if progress_cb is not None:
                    try:
                        progress_cb(
                            {
                                "state": "FINISHED",
                                "elapsed_sec": elapsed_sec,
                                "polls": polls,
                                "task_status": task_status,
                            }
                        )
                    except Exception:
                        pass
                return final_has_rs

            if op_state in (
                self.OP_STATE_INITIALIZED,
                self.OP_STATE_RUNNING,
                self.OP_STATE_PENDING,
            ):
                if progress_cb is not None:
                    try:
                        progress_cb(
                            {
                                "state": state_name,
                                "elapsed_sec": elapsed_sec,
                                "polls": polls,
                                "task_status": task_status,
                            }
                        )
                    except Exception:
                        pass

                rem_after = deadline - time.monotonic()
                if rem_after <= 0:
                    self._cancel_operation(op_handle_bytes)
                    self._close_operation(op_handle_bytes)
                    raise TimeoutError(
                        f"星环 Inceptor 语句执行超过 {eff_timeout:.1f} 秒超时上限，已下发 CancelOperation 中止服务端作业"
                    )

                delay = self._POLL_BACKOFFS[
                    min(polls - 1, len(self._POLL_BACKOFFS) - 1)
                ]
                sleep_for = min(delay, rem_after)
                if self._wait_interruptible(sleep_for, cancel_event):
                    self._cancel_operation(op_handle_bytes)
                    self._close_operation(op_handle_bytes)
                    raise InterruptedError("星环 Inceptor 查询已被用户取消")
                continue

            if op_state in (self.OP_STATE_CANCELED, self.OP_STATE_CLOSED):
                self._close_operation(op_handle_bytes)
                raise InterruptedError(f"星环 Inceptor 作业已中止 ({state_name})")

            if op_state == self.OP_STATE_ERROR:
                sql_state = self._decode_thrift_text(status_res.get(3))
                err_code = status_res.get(4)
                err_msg = self._decode_thrift_text(status_res.get(5))
                self._close_operation(op_handle_bytes)
                is_sqlstate_code = (
                    len(sql_state) == 5
                    and sql_state.isascii()
                    and sql_state.isalnum()
                )
                tags: List[str] = []
                if is_sqlstate_code:
                    tags.append(f"SQLSTATE={sql_state}")
                if (
                    isinstance(err_code, int)
                    and not isinstance(err_code, bool)
                    and err_code != 0
                ):
                    tags.append(f"Code={err_code}")
                detail_parts: List[str] = []
                if err_msg:
                    detail_parts.append(err_msg)
                elif sql_state and not is_sqlstate_code:
                    detail_parts.append(sql_state)
                if task_status and (
                    not detail_parts
                    or task_status.lower() not in detail_parts[0].lower()
                ):
                    detail_parts.append(f"taskStatus: {task_status}")
                tag_str = f" [{', '.join(tags)}]" if tags else ""
                detail = " | ".join(detail_parts)[:1500]
                if detail:
                    raise RuntimeError(f"星环 Inceptor 异步执行失败{tag_str}: {detail}")
                if tag_str:
                    raise RuntimeError(f"星环 Inceptor 异步执行失败{tag_str}")
                raise RuntimeError("星环 Inceptor 异步执行失败 (ERROR_STATE)")

            if op_state == self.OP_STATE_TIMEDOUT:
                err_msg = self._decode_thrift_text(status_res.get(5))
                self._close_operation(op_handle_bytes)
                raise TimeoutError(
                    f"星环 Inceptor 服务端作业超时 (TIMEDOUT){': ' + err_msg[:800] if err_msg else ''}"
                )

            self._close_operation(op_handle_bytes)
            raise RuntimeError(f"星环 Inceptor 作业进入异常状态 ({state_name})")

    def _execute_statement_raw(
        self,
        sql: str,
        *,
        timeout_sec: Optional[float] = None,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Tuple[bytes, bool]:
        if self._broken:
            raise ConnectionError("星环 Inceptor 连接已损坏，请重新建立会话")
        if not self._session_handle:
            raise RuntimeError("星环 Inceptor 会话尚未初始化")
        if self.readonly:
            self._validate_readonly_statement(sql)
        if self._is_cancelled(cancel_event):
            raise InterruptedError("星环 Inceptor 查询已被用户取消")

        eff_timeout = max(
            1.0,
            float(timeout_sec if timeout_sec is not None else self.statement_timeout),
        )
        deadline = time.monotonic() + eff_timeout

        guid, secret = self._session_handle
        sess_bytes = (
            struct.pack(">Bh", self.T_STRUCT, 1)
            + self._pack_handle_id(guid, secret)
            + b"\x00"
        )
        # field 4: runAsync = True (1)
        req_body = (
            struct.pack(">Bh", self.T_STRUCT, 1)
            + struct.pack(">Bh", self.T_STRUCT, 1)
            + sess_bytes
            + struct.pack(">Bh", self.T_STRING, 2)
            + self._pack_string(sql)
            + struct.pack(">BhB", self.T_BOOL, 4, 1)
            + b"\x00"
        )
        resp = self._call_rpc(
            "ExecuteStatement",
            req_body,
            rpc_timeout=min(self.rpc_timeout, eff_timeout),
            honor_cancel=True,
            cancel_event=cancel_event,
        )
        parsed = self._parse_thrift_message(resp)
        res_struct = parsed.get(0, {})
        self._check_status(res_struct.get(1, {}))
        op_handle = res_struct.get(2, {})
        initial_has_result_set = bool(op_handle.get(3, False))
        op_id = op_handle.get(1, {})
        op_guid = op_id.get(1, b"")
        op_secret = op_id.get(2, b"")
        if isinstance(op_guid, str):
            op_guid = op_guid.encode("latin-1")
        if isinstance(op_secret, str):
            op_secret = op_secret.encode("latin-1")
        op_type = int(op_handle.get(2, 0))
        op_handle_bytes = self._encode_op_handle(
            op_guid, op_secret, op_type, initial_has_result_set
        )

        final_has_result_set = self._poll_operation_status(
            op_handle_bytes,
            initial_has_result_set,
            deadline=deadline,
            eff_timeout=eff_timeout,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
        )
        if final_has_result_set != initial_has_result_set:
            op_handle_bytes = self._encode_op_handle(
                op_guid, op_secret, op_type, final_has_result_set
            )
        return op_handle_bytes, final_has_result_set

    def _invoke_execute_raw(
        self,
        sql: str,
        *,
        timeout_sec: Optional[float] = None,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Tuple[bytes, bool]:
        """当未显式传入可选参数时以单参调用 `_execute_statement_raw(sql)`，保证历史单参 mock 100% 兼容."""
        if timeout_sec is None and cancel_event is None and progress_cb is None:
            return self._execute_statement_raw(sql)
        return self._execute_statement_raw(
            sql,
            timeout_sec=timeout_sec,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
        )

    def _fetch_metadata_for_op(
        self,
        op_handle_bytes: bytes,
        *,
        cancel_event: Optional[threading.Event] = None,
    ) -> List[ColumnMeta]:
        meta_req = (
            struct.pack(">Bh", self.T_STRUCT, 1)
            + struct.pack(">Bh", self.T_STRUCT, 1)
            + op_handle_bytes
            + b"\x00"
        )
        meta_resp = self._call_rpc(
            "GetResultSetMetadata",
            meta_req,
            honor_cancel=True,
            cancel_event=cancel_event,
        )
        meta_parsed = self._parse_thrift_message(meta_resp)
        meta_res = meta_parsed.get(0, {})
        self._check_status(meta_res.get(1, {}))
        schema_struct = meta_res.get(2, {})
        col_descs = (
            schema_struct.get(1, []) if isinstance(schema_struct, dict) else []
        )
        cols: List[ColumnMeta] = []

        for cd in col_descs:
            if not isinstance(cd, dict):
                continue
            raw_name = cd.get(1, b"")
            if isinstance(raw_name, bytes):
                raw_name = raw_name.decode("utf-8", errors="replace")
            col_name = str(raw_name).strip()
            if "." in col_name:
                col_name = col_name.split(".")[-1].strip()

            raw_comm = cd.get(4, b"")
            if isinstance(raw_comm, bytes):
                raw_comm = raw_comm.decode("utf-8", errors="replace")
            col_comm = str(raw_comm or "").strip()

            col_type = "STRING"
            type_desc = cd.get(2, {})
            type_entries = (
                type_desc.get(1, []) if isinstance(type_desc, dict) else []
            )
            if type_entries and isinstance(type_entries[0], dict):
                prim = type_entries[0].get(1, {})
                if isinstance(prim, dict):
                    tid = int(prim.get(1, 7))
                    base_t = self.HIVE_TYPE_MAP.get(tid, "STRING")
                    quals_struct = prim.get(2, {})
                    q_map_raw = (
                        quals_struct.get(1, {})
                        if isinstance(quals_struct, dict)
                        else {}
                    )
                    q_map: Dict[str, int] = {}
                    if isinstance(q_map_raw, dict):
                        for qk, qv in q_map_raw.items():
                            k_str = (
                                qk.decode("utf-8", errors="replace")
                                if isinstance(qk, bytes)
                                else str(qk)
                            )
                            if (
                                isinstance(qv, dict)
                                and 1 in qv
                                and isinstance(qv[1], int)
                            ):
                                q_map[k_str] = qv[1]
                    if (
                        base_t in ("VARCHAR", "CHAR")
                        and "characterMaximumLength" in q_map
                    ):
                        col_type = f"{base_t}({q_map['characterMaximumLength']})"
                    elif base_t == "DECIMAL" and "precision" in q_map:
                        sc = q_map.get("scale", 0)
                        col_type = f"DECIMAL({q_map['precision']},{sc})"
                    else:
                        col_type = base_t

            if col_name:
                cols.append(
                    ColumnMeta(
                        ordinal_position=len(cols) + 1,
                        column_name=col_name,
                        data_type=col_type,
                        is_not_null=False,
                        column_default=None,
                        column_comment=col_comm,
                    )
                )
        return cols

    def _fetch_results_page(
        self,
        op_handle_bytes: bytes,
        batch_limit: int,
        *,
        rpc_timeout: Optional[float] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> List[List[Any]]:
        fetch_req = (
            struct.pack(">Bh", self.T_STRUCT, 1)
            + struct.pack(">Bh", self.T_STRUCT, 1)
            + op_handle_bytes
            + struct.pack(">Bh", self.T_I32, 2)
            + struct.pack(">i", 0)
            + struct.pack(">Bh", self.T_I64, 3)
            + struct.pack(">q", max(1, int(batch_limit)))
            + b"\x00"
        )
        fetch_resp = self._call_rpc(
            "FetchResults",
            fetch_req,
            rpc_timeout=rpc_timeout,
            honor_cancel=True,
            cancel_event=cancel_event,
        )
        fetch_parsed = self._parse_thrift_message(fetch_resp)
        fetch_res = fetch_parsed.get(0, {})
        self._check_status(fetch_res.get(1, {}))
        rowset = fetch_res.get(3, {})
        return self._extract_rows_from_rowset(rowset)

    def execute_statement(
        self,
        sql: str,
        *,
        timeout_sec: Optional[float] = None,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        """执行无结果集 DML / DDL / SET 语句并立即释放 OperationHandle（省去多余 FetchResults 往返）."""
        op_handle_bytes, _ = self._invoke_execute_raw(
            sql,
            timeout_sec=timeout_sec,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
        )
        self._close_operation(op_handle_bytes)

    def execute_query(
        self,
        sql: str,
        max_rows: Optional[int] = 5000,
        *,
        timeout_sec: Optional[float] = None,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> List[List[Any]]:
        """执行 SQL 并通过真分页 FetchResults 循环读取结果行；max_rows <= 0 或 None 表示不截断全量拉取."""
        eff_timeout = max(
            1.0,
            float(timeout_sec if timeout_sec is not None else self.statement_timeout),
        )
        deadline = time.monotonic() + eff_timeout
        op_handle_bytes, has_result_set = self._invoke_execute_raw(
            sql,
            timeout_sec=timeout_sec,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
        )
        if not has_result_set:
            self._close_operation(op_handle_bytes)
            return []

        cap = int(max_rows) if (max_rows is not None and int(max_rows) > 0) else 0
        rows_out: List[List[Any]] = []
        try:
            with self._cancel_scope(cancel_event):
                while True:
                    if self._is_cancelled(cancel_event):
                        self._cancel_operation(op_handle_bytes)
                        raise InterruptedError("星环 Inceptor 查询拉取已被用户取消")
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        self._cancel_operation(op_handle_bytes)
                        raise TimeoutError(
                            f"星环 Inceptor 查询结果拉取超过 {eff_timeout:.1f} 秒超时上限"
                        )
                    batch_limit = 5000
                    if cap > 0:
                        remaining_rows = cap - len(rows_out)
                        if remaining_rows <= 0:
                            break
                        batch_limit = min(batch_limit, remaining_rows)
                    batch = self._fetch_results_page(
                        op_handle_bytes,
                        batch_limit,
                        rpc_timeout=min(self.rpc_timeout, max(1.0, rem)),
                        cancel_event=cancel_event,
                    )
                    if not batch:
                        break
                    rows_out.extend(batch)
                    if cap > 0 and len(rows_out) >= cap:
                        return rows_out[:cap]
            return rows_out
        finally:
            self._close_operation(op_handle_bytes)

    def execute_query_with_meta(
        self,
        sql: str,
        max_rows: int = 500,
        *,
        timeout_sec: Optional[float] = None,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Tuple[List[ColumnMeta], List[List[Any]], bool]:
        """执行 SQL 查询并通过真分页 FetchResults 返回列头类型描述、结果行与截断标记."""
        eff_timeout = max(
            1.0,
            float(timeout_sec if timeout_sec is not None else self.statement_timeout),
        )
        deadline = time.monotonic() + eff_timeout
        op_handle_bytes, has_result_set = self._invoke_execute_raw(
            sql,
            timeout_sec=timeout_sec,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
        )
        if not has_result_set:
            self._close_operation(op_handle_bytes)
            return [], [], False

        try:
            with self._cancel_scope(cancel_event):
                cols: List[ColumnMeta] = []
                try:
                    cols = self._fetch_metadata_for_op(
                        op_handle_bytes, cancel_event=cancel_event
                    )
                except InterruptedError:
                    self._cancel_operation(op_handle_bytes)
                    raise
                except Exception:
                    cols = []

                cap = int(max_rows) if (max_rows is not None and int(max_rows) > 0) else 0
                target_fetch = (cap + 1) if cap > 0 else 0
                rows: List[List[Any]] = []
                while True:
                    if self._is_cancelled(cancel_event):
                        self._cancel_operation(op_handle_bytes)
                        raise InterruptedError("星环 Inceptor 查询拉取已被用户取消")
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        self._cancel_operation(op_handle_bytes)
                        raise TimeoutError(
                            f"星环 Inceptor 查询结果拉取超过 {eff_timeout:.1f} 秒超时上限"
                        )
                    batch_limit = 5000
                    if target_fetch > 0:
                        remaining_rows = target_fetch - len(rows)
                        if remaining_rows <= 0:
                            break
                        batch_limit = min(batch_limit, remaining_rows)
                    batch = self._fetch_results_page(
                        op_handle_bytes,
                        batch_limit,
                        rpc_timeout=min(self.rpc_timeout, max(1.0, rem)),
                        cancel_event=cancel_event,
                    )
                    if not batch:
                        break
                    rows.extend(batch)
                    if target_fetch > 0 and len(rows) >= target_fetch:
                        break

                truncated = cap > 0 and len(rows) > cap
                if truncated:
                    rows = rows[:cap]
                if not cols and rows:
                    cols = [
                        ColumnMeta(
                            ordinal_position=i + 1,
                            column_name=f"col_{i + 1}",
                            data_type="STRING",
                        )
                        for i in range(len(rows[0]))
                    ]
                return cols, rows, truncated
        finally:
            self._close_operation(op_handle_bytes)

    def iter_query_batches(
        self,
        sql: str,
        *,
        batch_size: int = 2000,
        max_rows: int = 0,
        timeout_sec: Optional[float] = None,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Generator[Tuple[List[ColumnMeta], List[List[Any]]], None, None]:
        """流式分页拉取结果集：每页返回 `(columns, rows_batch)`，支持页间取消检测与 `finally` 释放句柄."""
        eff_timeout = max(
            1.0,
            float(timeout_sec if timeout_sec is not None else self.statement_timeout),
        )
        deadline = time.monotonic() + eff_timeout
        safe_batch = max(1, min(25000, int(batch_size or 2000)))
        row_cap = max(0, int(max_rows or 0))

        op_handle_bytes, has_result_set = self._invoke_execute_raw(
            sql,
            timeout_sec=timeout_sec,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
        )
        if not has_result_set:
            self._close_operation(op_handle_bytes)
            yield [], []
            return

        try:
            with self._cancel_scope(cancel_event):
                cols: List[ColumnMeta] = []
                try:
                    cols = self._fetch_metadata_for_op(
                        op_handle_bytes, cancel_event=cancel_event
                    )
                except InterruptedError:
                    self._cancel_operation(op_handle_bytes)
                    raise
                except Exception:
                    cols = []

                yielded_any = False
                total_seen = 0
                while True:
                    if self._is_cancelled(cancel_event):
                        self._cancel_operation(op_handle_bytes)
                        raise InterruptedError("星环 Inceptor 流式拉取已被用户取消")
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        self._cancel_operation(op_handle_bytes)
                        raise TimeoutError(
                            f"星环 Inceptor 流式拉取超过 {eff_timeout:.1f} 秒超时上限"
                        )
                    want = safe_batch
                    if row_cap > 0:
                        remain = row_cap - total_seen
                        if remain <= 0:
                            break
                        want = min(want, remain)
                    batch = self._fetch_results_page(
                        op_handle_bytes,
                        want,
                        rpc_timeout=min(self.rpc_timeout, max(1.0, rem)),
                        cancel_event=cancel_event,
                    )
                    if not batch:
                        break
                    if row_cap > 0 and total_seen + len(batch) > row_cap:
                        batch = batch[: max(0, row_cap - total_seen)]
                    if not batch:
                        break
                    if not cols:
                        cols = [
                            ColumnMeta(
                                ordinal_position=i + 1,
                                column_name=f"col_{i + 1}",
                                data_type="STRING",
                            )
                            for i in range(len(batch[0]))
                        ]
                    yielded_any = True
                    total_seen += len(batch)
                    yield cols, batch
                    if row_cap > 0 and total_seen >= row_cap:
                        break
                if not yielded_any:
                    yield cols, []
        finally:
            self._close_operation(op_handle_bytes)

    def probe_query_schema(
        self,
        sql: str,
        *,
        timeout_sec: Optional[float] = None,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> List[ColumnMeta]:
        """利用 HiveServer2 GetResultSetMetadata 对视图或 SELECT 语句执行零行结果集元数据探测."""
        op_handle_bytes, _ = self._invoke_execute_raw(
            sql,
            timeout_sec=timeout_sec,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
        )
        try:
            return self._fetch_metadata_for_op(
                op_handle_bytes, cancel_event=cancel_event
            )
        finally:
            self._close_operation(op_handle_bytes)

    @classmethod
    def _extract_rows_from_rowset(cls, rowset: Dict[int, Any]) -> List[List[Any]]:
        cols = rowset.get(3)
        if isinstance(cols, list) and cols:
            col_arrays: List[List[Any]] = []
            for c_struct in cols:
                if not isinstance(c_struct, dict):
                    continue
                vals: List[Any] = []
                for field_id in (7, 4, 5, 3, 6, 1, 2, 8):
                    if field_id in c_struct and isinstance(c_struct[field_id], dict):
                        typed_col = c_struct[field_id]
                        raw_list = typed_col.get(1, []) or []
                        nulls = typed_col.get(2, b"")
                        if isinstance(nulls, str):
                            nulls = nulls.encode("latin-1")
                        if not isinstance(nulls, (bytes, bytearray)):
                            nulls = b""
                        vals = []
                        for r_idx, item in enumerate(raw_list):
                            byte_idx = r_idx >> 3
                            is_null = byte_idx < len(nulls) and bool(
                                nulls[byte_idx] & (1 << (r_idx & 7))
                            )
                            if is_null:
                                vals.append(None)
                            elif field_id == 8 and isinstance(
                                item, (bytes, bytearray, memoryview)
                            ):
                                vals.append(bytes(item))
                            elif isinstance(item, bytes):
                                vals.append(item.decode("utf-8", errors="replace"))
                            else:
                                vals.append(item)
                        break
                col_arrays.append(vals)
            if not col_arrays:
                return []
            num_rows = max((len(arr) for arr in col_arrays), default=0)
            return [
                [arr[r_idx] if r_idx < len(arr) else None for arr in col_arrays]
                for r_idx in range(num_rows)
            ]

        raw_rows = rowset.get(2)
        if isinstance(raw_rows, list) and raw_rows:
            out: List[List[Any]] = []
            for r_struct in raw_rows:
                col_vals = r_struct.get(1, []) if isinstance(r_struct, dict) else []
                row_items: List[Any] = []
                for cv in col_vals:
                    val = None
                    if isinstance(cv, dict):
                        for fid in (7, 4, 5, 3, 6, 1, 2, 8):
                            if fid in cv and isinstance(cv[fid], dict):
                                v = cv[fid].get(1)
                                if fid == 8 and isinstance(
                                    v, (bytes, bytearray, memoryview)
                                ):
                                    val = bytes(v)
                                elif isinstance(v, bytes):
                                    val = v.decode("utf-8", errors="replace")
                                else:
                                    val = v
                                break
                    row_items.append(val)
                out.append(row_items)
            return out
        return []

    @classmethod
    def _parse_thrift_message(cls, data: bytes) -> Dict[int, Any]:
        if len(data) < 12:
            raise IndexError("incomplete thrift message header")
        offset = 0
        ver_type = struct.unpack_from(">I", data, offset)[0]
        offset += 4
        name_len = struct.unpack_from(">I", data, offset)[0]
        if name_len > 256 or offset + 4 + name_len + 4 > len(data):
            raise IndexError("incomplete thrift method name or seq_id")
        offset += 4 + name_len
        _seq_id = struct.unpack_from(">i", data, offset)[0]
        offset += 4
        msg_type = ver_type & 0xFF
        struct_val, _ = cls._read_struct(data, offset)
        if msg_type == 3:
            err_msg = struct_val.get(1, b"Thrift Application Exception")
            if isinstance(err_msg, bytes):
                err_msg = err_msg.decode("utf-8", errors="replace")
            raise RuntimeError(f"Thrift RPC 异常: {err_msg}")
        return struct_val

    @classmethod
    def _read_struct(cls, data: bytes, offset: int) -> Tuple[Dict[int, Any], int]:
        fields: Dict[int, Any] = {}
        data_len = len(data)
        found_stop = False
        while offset < data_len:
            ftype = data[offset]
            offset += 1
            if ftype == cls.T_STOP:
                found_stop = True
                break
            if offset + 2 > data_len:
                raise IndexError("incomplete thrift field header")
            fid = struct.unpack_from(">h", data, offset)[0]
            offset += 2
            val, offset = cls._read_value(data, offset, ftype)
            fields[fid] = val
        if not found_stop:
            raise IndexError("incomplete thrift struct: missing T_STOP")
        return fields, offset

    @classmethod
    def _read_value(cls, data: bytes, offset: int, ftype: int) -> Tuple[Any, int]:
        data_len = len(data)
        if ftype == cls.T_BOOL:
            if offset + 1 > data_len:
                raise IndexError("incomplete thrift bool")
            return bool(data[offset]), offset + 1
        if ftype == cls.T_BYTE:
            if offset + 1 > data_len:
                raise IndexError("incomplete thrift byte")
            return struct.unpack_from(">b", data, offset)[0], offset + 1
        if ftype == cls.T_I16:
            if offset + 2 > data_len:
                raise IndexError("incomplete thrift i16")
            return struct.unpack_from(">h", data, offset)[0], offset + 2
        if ftype == cls.T_I32:
            if offset + 4 > data_len:
                raise IndexError("incomplete thrift i32")
            return struct.unpack_from(">i", data, offset)[0], offset + 4
        if ftype == cls.T_I64:
            if offset + 8 > data_len:
                raise IndexError("incomplete thrift i64")
            return struct.unpack_from(">q", data, offset)[0], offset + 8
        if ftype == cls.T_DOUBLE:
            if offset + 8 > data_len:
                raise IndexError("incomplete thrift double")
            return struct.unpack_from(">d", data, offset)[0], offset + 8
        if ftype == cls.T_STRING:
            if offset + 4 > data_len:
                raise IndexError("incomplete thrift string length")
            length = struct.unpack_from(">I", data, offset)[0]
            offset += 4
            if length < 0 or offset + length > data_len:
                raise IndexError("incomplete thrift string payload")
            return data[offset : offset + length], offset + length
        if ftype == cls.T_STRUCT:
            return cls._read_struct(data, offset)
        if ftype == cls.T_LIST or ftype == cls.T_SET:
            if offset + 5 > data_len:
                raise IndexError("incomplete thrift list header")
            elem_type = data[offset]
            count = struct.unpack_from(">I", data, offset + 1)[0]
            offset += 5
            items = []
            for _ in range(count):
                v, offset = cls._read_value(data, offset, elem_type)
                items.append(v)
            return items, offset
        if ftype == cls.T_MAP:
            if offset + 6 > data_len:
                raise IndexError("incomplete thrift map header")
            ktype = data[offset]
            vtype = data[offset + 1]
            count = struct.unpack_from(">I", data, offset + 2)[0]
            offset += 6
            mp = {}
            for _ in range(count):
                k, offset = cls._read_value(data, offset, ktype)
                v, offset = cls._read_value(data, offset, vtype)
                mp[k] = v
            return mp, offset
        raise ValueError(f"未知的 Thrift 字段类型: {ftype}")

    def _close_socket_only(self) -> None:
        self._session_handle = None
        sock = getattr(self, "_sock", None)
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    def close(self) -> None:
        """线程安全关闭会话：连接健康时尝试发送短超时 CloseSession，连接已损坏时直接释放套接字."""
        self._cancel_requested.set()
        acquired = False
        try:
            acquired = self._rpc_lock.acquire(timeout=1.5)
        except Exception:
            acquired = False
        try:
            if (
                acquired
                and not self._broken
                and self._sock is not None
                and self._session_handle is not None
            ):
                try:
                    guid, secret = self._session_handle
                    sess_bytes = (
                        struct.pack(">Bh", self.T_STRUCT, 1)
                        + self._pack_handle_id(guid, secret)
                        + b"\x00"
                    )
                    req = (
                        struct.pack(">Bh", self.T_STRUCT, 1)
                        + struct.pack(">Bh", self.T_STRUCT, 1)
                        + sess_bytes
                        + b"\x00"
                    )
                    self._call_rpc(
                        "CloseSession",
                        req,
                        rpc_timeout=min(3.0, max(1.0, self.rpc_timeout)),
                        honor_cancel=False,
                    )
                except Exception:
                    pass
            self._close_socket_only()
        finally:
            if acquired:
                try:
                    self._rpc_lock.release()
                except Exception:
                    pass
