"""星环 Inceptor HiveServer2 异步执行、三层解耦超时、TCP Keepalive、帧/seq_id 防护与流式分页回归测试."""

from __future__ import annotations

import errno
import os
import socket
import struct
import tempfile
import threading
import time
import unittest
from typing import Any, Callable, Dict, List, Optional, Tuple
from unittest import mock

from core.platform.connection_hub import ConnectionHub
from core.platform.context import PlatformContext
from core.platform.inceptor_client import InceptorThriftClient
from core.platform.models import ColumnMeta, ConnectionProfile
from core.platform.readonly_guard import ReadOnlyViolationError


# =============================================================================
# 轻量二进制 Thrift 编码/解码工具（供真实 Loopback TCP 模拟 HiveServer2 使用）
# =============================================================================

T_STOP = 0
T_BOOL = 2
T_BYTE = 3
T_DOUBLE = 4
T_I16 = 6
T_I32 = 8
T_I64 = 10
T_STRING = 11
T_STRUCT = 12
T_LIST = 15


def _pack_field_bool(fid: int, val: bool) -> bytes:
    return struct.pack(">BhB", T_BOOL, fid, 1 if val else 0)


def _pack_field_i32(fid: int, val: int) -> bytes:
    return struct.pack(">Bhi", T_I32, fid, int(val))


def _pack_field_i64(fid: int, val: int) -> bytes:
    return struct.pack(">Bhq", T_I64, fid, int(val))


def _pack_field_str(fid: int, val: str | bytes) -> bytes:
    raw = val.encode("utf-8") if isinstance(val, str) else bytes(val)
    return struct.pack(">BhI", T_STRING, fid, len(raw)) + raw


def _pack_field_struct(fid: int, inner: bytes) -> bytes:
    return struct.pack(">Bh", T_STRUCT, fid) + inner + b"\x00"


def _pack_field_list(fid: int, elem_type: int, encoded_elems: List[bytes]) -> bytes:
    return (
        struct.pack(">BhBI", T_LIST, fid, elem_type, len(encoded_elems))
        + b"".join(encoded_elems)
    )


def _pack_tstatus_ok() -> bytes:
    return _pack_field_i32(1, 0)


def _pack_thrift_reply(method: str, seq_id: int, resp_struct_inner: bytes) -> bytes:
    name_b = method.encode("utf-8")
    # msg_type = 2 (REPLY)
    hdr = struct.pack(">II", 0x80010002, len(name_b)) + name_b + struct.pack(">i", seq_id)
    # reply envelope: field 0 = resp struct, then T_STOP
    return hdr + _pack_field_struct(0, resp_struct_inner) + b"\x00"


def _pack_open_session_resp(proto_ver: int = 5) -> bytes:
    handle_id = _pack_field_str(1, b"SESS_GUID_123456") + _pack_field_str(2, b"SESS_SECRET_9876")
    sess_handle = _pack_field_struct(1, handle_id)
    return (
        _pack_field_struct(1, _pack_tstatus_ok())
        + _pack_field_i32(2, proto_ver)
        + _pack_field_struct(3, sess_handle)
    )


def _pack_execute_stmt_resp(
    has_result_set: bool = False,
    op_guid: bytes = b"OP_GUID_00000001",
    op_secret: bytes = b"OP_SEC_000000001",
    op_type: int = 0,
) -> bytes:
    op_id = _pack_field_str(1, op_guid) + _pack_field_str(2, op_secret)
    op_handle = (
        _pack_field_struct(1, op_id)
        + _pack_field_i32(2, op_type)
        + _pack_field_bool(3, has_result_set)
    )
    return _pack_field_struct(1, _pack_tstatus_ok()) + _pack_field_struct(2, op_handle)


def _pack_op_status_resp(
    op_state: int,
    *,
    sql_state: str = "",
    error_code: int = 0,
    error_message: str = "",
    task_status: str = "",
    operation_started: Optional[int] = None,
    has_result_set_f9: Optional[bool] = None,
    has_result_set_f7_bool: Optional[bool] = None,
) -> bytes:
    parts = [_pack_field_struct(1, _pack_tstatus_ok()), _pack_field_i32(2, op_state)]
    if sql_state:
        parts.append(_pack_field_str(3, sql_state))
    if error_code:
        parts.append(_pack_field_i32(4, error_code))
    if error_message:
        parts.append(_pack_field_str(5, error_message))
    if task_status:
        parts.append(_pack_field_str(6, task_status))
    if has_result_set_f7_bool is not None:
        parts.append(_pack_field_bool(7, has_result_set_f7_bool))
    elif operation_started is not None:
        parts.append(_pack_field_i64(7, operation_started))
    if has_result_set_f9 is not None:
        parts.append(_pack_field_bool(9, has_result_set_f9))
    return b"".join(parts)


def _pack_metadata_resp(col_specs: List[Tuple[str, int]]) -> bytes:
    col_descs: List[bytes] = []
    for pos, (col_name, hive_tid) in enumerate(col_specs, start=1):
        prim = _pack_field_i32(1, hive_tid)
        type_entry = _pack_field_struct(1, prim) + b"\x00"
        type_desc = _pack_field_list(1, T_STRUCT, [type_entry])
        cd = (
            _pack_field_str(1, col_name)
            + _pack_field_struct(2, type_desc)
            + _pack_field_i32(3, pos)
            + b"\x00"
        )
        col_descs.append(cd)
    schema = _pack_field_list(1, T_STRUCT, col_descs)
    return _pack_field_struct(1, _pack_tstatus_ok()) + _pack_field_struct(2, schema)


def _pack_fetch_results_resp(str_rows: List[List[str]]) -> bytes:
    if not str_rows:
        rowset = _pack_field_i64(1, 0) + _pack_field_list(3, T_STRUCT, [])
        return (
            _pack_field_struct(1, _pack_tstatus_ok())
            + _pack_field_bool(2, False)
            + _pack_field_struct(3, rowset)
        )
    num_cols = len(str_rows[0])
    col_structs: List[bytes] = []
    for c_idx in range(num_cols):
        encoded_vals: List[bytes] = []
        for row in str_rows:
            raw = str(row[c_idx]).encode("utf-8")
            encoded_vals.append(struct.pack(">I", len(raw)) + raw)
        str_col = (
            _pack_field_list(1, T_STRING, encoded_vals)
            + _pack_field_str(2, b"\x00" * ((len(str_rows) + 7) // 8))
        )
        # TColumn field 7 = stringVal
        col_structs.append(_pack_field_struct(7, str_col) + b"\x00")
    rowset = _pack_field_i64(1, 0) + _pack_field_list(3, T_STRUCT, col_structs)
    return (
        _pack_field_struct(1, _pack_tstatus_ok())
        + _pack_field_bool(2, True)
        + _pack_field_struct(3, rowset)
    )


def _parse_thrift_call(data: bytes) -> Tuple[str, int, Dict[int, Any]]:
    offset = 4
    name_len = struct.unpack_from(">I", data, offset)[0]
    offset += 4
    method = data[offset : offset + name_len].decode("utf-8")
    offset += name_len
    seq_id = struct.unpack_from(">i", data, offset)[0]
    offset += 4
    body, _ = InceptorThriftClient._read_struct(data, offset)
    return method, seq_id, body


def _recv_exact_sock(conn: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise EOFError("client closed")
        buf.extend(chunk)
    return bytes(buf)


class _LoopbackHS2Server:
    """可编程真实 Loopback TCP Thrift HiveServer2 测试桩（支持 FRAMED / UNFRAMED / SASL / 原始字节注入）."""

    def __init__(
        self,
        handler: Callable[[str, int, Dict[int, Any], socket.socket], Optional[bytes]],
        *,
        mode: str = "FRAMED",
        chunk_send: int = 0,
    ) -> None:
        self.handler = handler
        self.mode = mode  # FRAMED | UNFRAMED | SASL
        self.chunk_send = int(chunk_send)
        self.calls: List[Tuple[str, int, Dict[int, Any]]] = []
        self._stop = threading.Event()
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self.port = self._srv.getsockname()[1]
        self._srv.listen(8)
        self._srv.settimeout(0.1)
        self._threads: List[threading.Thread] = []
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=self._serve_conn, args=(conn,), daemon=True)
            self._threads.append(t)
            t.start()

    def _read_one_call(self, conn: socket.socket) -> bytes:
        if self.mode in ("FRAMED", "SASL"):
            fl_raw = _recv_exact_sock(conn, 4)
            fl = struct.unpack(">I", fl_raw)[0]
            return _recv_exact_sock(conn, fl)
        buf = bytearray()
        while True:
            chunk = conn.recv(65536)
            if not chunk:
                raise EOFError("eof")
            buf.extend(chunk)
            try:
                InceptorThriftClient._probe_complete_thrift_message(bytes(buf))
                return bytes(buf)
            except (struct.error, IndexError):
                continue

    def _send_reply(self, conn: socket.socket, payload: bytes) -> None:
        wire = (
            struct.pack(">I", len(payload)) + payload
            if self.mode in ("FRAMED", "SASL")
            else payload
        )
        if self.chunk_send > 0:
            for i in range(0, len(wire), self.chunk_send):
                conn.sendall(wire[i : i + self.chunk_send])
                time.sleep(0.002)
        else:
            conn.sendall(wire)

    def _serve_conn(self, conn: socket.socket) -> None:
        conn.settimeout(5.0)
        try:
            if self.mode == "SASL":
                # SASL_START ("PLAIN") + SASL_OK (creds) -> SASL_COMPLETE
                for _ in range(2):
                    hdr = _recv_exact_sock(conn, 5)
                    _st, ln = struct.unpack(">BI", hdr)
                    if ln > 0:
                        _recv_exact_sock(conn, ln)
                conn.sendall(struct.pack(">BI", 5, 0))

            while not self._stop.is_set():
                try:
                    raw = self._read_one_call(conn)
                except (EOFError, OSError):
                    break
                method, seq_id, body = _parse_thrift_call(raw)
                self.calls.append((method, seq_id, body))
                reply = self.handler(method, seq_id, body, conn)
                if reply is None:
                    # 处理器已自行发送或故意保持挂起
                    continue
                self._send_reply(conn, reply)
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def close(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except Exception:
            pass
        self._accept_thread.join(timeout=1.0)


# =============================================================================
# 测试用例集
# =============================================================================


class TestInceptorAsyncAndCoreHardening(unittest.TestCase):
    def test_01_three_tier_timeouts_and_driver_manager_forwarding(self) -> None:
        """验证三层解耦超时默认值、显式覆盖、set_statement_timeout 与 DriverManager 参数透传."""
        c1 = InceptorThriftClient("127.0.0.1", 10000, "ods", "hive", "", "NOSASL", timeout=12.0)
        self.assertEqual(c1.statement_timeout, 12.0)
        self.assertEqual(c1.connect_timeout, 12.0)
        self.assertEqual(c1.rpc_timeout, 12.0)
        self.assertEqual(c1.timeout, 12.0)
        self.assertFalse(c1.readonly)

        c2 = InceptorThriftClient("127.0.0.1", 10000, "ods", "hive", "", "NOSASL", timeout=600.0)
        self.assertEqual(c2.statement_timeout, 600.0)
        self.assertEqual(c2.connect_timeout, 15.0)
        self.assertEqual(c2.rpc_timeout, 45.0)

        c3 = InceptorThriftClient(
            "127.0.0.1",
            10000,
            "ods",
            "hive",
            "",
            "NOSASL",
            timeout=10.0,
            connect_timeout=7.0,
            rpc_timeout=20.0,
            statement_timeout=1800.0,
            readonly=True,
        )
        self.assertEqual(c3.connect_timeout, 7.0)
        self.assertEqual(c3.rpc_timeout, 20.0)
        self.assertEqual(c3.statement_timeout, 1800.0)
        self.assertEqual(c3.timeout, 1800.0)
        self.assertTrue(c3.readonly)

        # 动态调整语句超时（显式指定 rpc_timeout 时保持原值；未显式指定时自适应更新）
        c3.set_statement_timeout(300.0)
        self.assertEqual(c3.statement_timeout, 300.0)
        self.assertEqual(c3.rpc_timeout, 20.0)
        c1.set_statement_timeout(90.0)
        self.assertEqual(c1.statement_timeout, 90.0)
        self.assertEqual(c1.rpc_timeout, 45.0)

        # 验证 DriverManager 透传三层超时与 readonly 标记
        with tempfile.TemporaryDirectory() as tmp:
            ctx = PlatformContext(private_root=tmp, legacy_data_dir="")
            try:
                prof = ctx.connection_hub.save_profile(
                    {
                        "name": "inc_tier_test",
                        "db_type": "INCEPTOR",
                        "host": "127.0.0.1",
                        "port": 10000,
                        "dbname": "ods",
                        "user": "hive",
                        "auth_mode": "NOSASL",
                    }
                )
                captured: Dict[str, Any] = {}

                class _CaptureInceptor(InceptorThriftClient):
                    def __init__(self, *args: Any, **kwargs: Any) -> None:
                        super().__init__(*args, **kwargs)
                        captured["connect_timeout"] = self.connect_timeout
                        captured["rpc_timeout"] = self.rpc_timeout
                        captured["statement_timeout"] = self.statement_timeout
                        captured["readonly"] = self.readonly

                    def connect(self) -> None:
                        return None

                with mock.patch("core.platform.driver_manager.InceptorThriftClient", _CaptureInceptor):
                    cli = ctx.driver_manager.open_connection(
                        prof,
                        timeout_sec=12,
                        readonly=True,
                        connect_timeout_sec=8,
                        rpc_timeout_sec=25,
                        statement_timeout_sec=900,
                    )
                    cli.close()
                self.assertEqual(
                    captured,
                    {
                        "connect_timeout": 8.0,
                        "rpc_timeout": 25.0,
                        "statement_timeout": 900.0,
                        "readonly": True,
                    },
                )
            finally:
                ctx.close()

    def test_02_async_wire_protocol_poll_has_result_set_flip_and_paginated_fetch(self) -> None:
        """真实 Loopback TCP 验证：runAsync=1 -> 多轮 GetOperationStatus -> field 9 hasResultSet 翻转 -> 分页 FetchResults -> CloseOperation."""
        poll_seq = [
            _pack_op_status_resp(0, task_status="INIT"),
            _pack_op_status_resp(7, task_status="QUEUED"),
            _pack_op_status_resp(1, task_status="STAGE-1"),
            # 标准 TCLIService: field 7 = i64 operationStarted, field 9 = bool hasResultSet=True
            _pack_op_status_resp(2, operation_started=1700000000000, has_result_set_f9=True),
        ]
        state = {"poll_idx": 0, "fetch_offset": 0, "run_async_val": None, "fetch_limits": []}
        total_rows = 12500

        def _handler(method: str, seq_id: int, body: Dict[int, Any], _conn: socket.socket) -> bytes:
            req = body.get(1, {})
            if method == "OpenSession":
                return _pack_thrift_reply(method, seq_id, _pack_open_session_resp(5))
            if method == "ExecuteStatement":
                state["run_async_val"] = req.get(4)
                sql_txt = req.get(2, b"").decode("utf-8")
                if sql_txt.upper().startswith("USE "):
                    return _pack_thrift_reply(method, seq_id, _pack_execute_stmt_resp(has_result_set=False))
                # 模拟 HiveServer2 异步提交时初始返回 hasResultSet=False，终态再翻转 True
                return _pack_thrift_reply(method, seq_id, _pack_execute_stmt_resp(has_result_set=False))
            if method == "GetOperationStatus":
                idx = state["poll_idx"]
                state["poll_idx"] += 1
                if idx < len(poll_seq):
                    return _pack_thrift_reply(method, seq_id, poll_seq[idx])
                return _pack_thrift_reply(method, seq_id, _pack_op_status_resp(2, operation_started=1700000000000))
            if method == "GetResultSetMetadata":
                return _pack_thrift_reply(method, seq_id, _pack_metadata_resp([("id", 7), ("val", 7)]))
            if method == "FetchResults":
                want = int(req.get(3, 5000))
                state["fetch_limits"].append(want)
                start = state["fetch_offset"]
                end = min(total_rows, start + want)
                state["fetch_offset"] = end
                batch = [[str(i), f"v_{i}"] for i in range(start, end)]
                return _pack_thrift_reply(method, seq_id, _pack_fetch_results_resp(batch))
            if method in ("CloseOperation", "CloseSession", "CancelOperation"):
                return _pack_thrift_reply(method, seq_id, _pack_field_struct(1, _pack_tstatus_ok()))
            raise AssertionError(f"Unexpected RPC method: {method}")

        srv = _LoopbackHS2Server(_handler, mode="SASL")
        try:
            progress_events: List[Dict[str, Any]] = []

            def _cb(ev: Dict[str, Any]) -> None:
                progress_events.append(ev)
                if ev["state"] == "PENDING":
                    raise RuntimeError("callback error must be swallowed")

            with InceptorThriftClient(
                "127.0.0.1", srv.port, "default", "hive", "pwd", "LDAP", timeout=15.0
            ) as cli:
                cols, rows, truncated = cli.execute_query_with_meta(
                    "SELECT id, val FROM big_tbl",
                    max_rows=12000,
                    progress_cb=_cb,
                )
            self.assertIs(state["run_async_val"], True)
            self.assertEqual([e["state"] for e in progress_events], ["INITIALIZED", "PENDING", "RUNNING", "FINISHED"])
            self.assertEqual([c.column_name for c in cols], ["id", "val"])
            self.assertEqual(len(rows), 12000)
            self.assertTrue(truncated)
            self.assertEqual(rows[0], ["0", "v_0"])
            self.assertEqual(rows[-1], ["11999", "v_11999"])
            # 确认 FetchResults 进行了真分页 (5000 + 5000 + 2001)
            self.assertEqual(state["fetch_limits"], [5000, 5000, 2001])
            methods = [m for m, _, _ in srv.calls]
            self.assertIn("CloseOperation", methods)
            self.assertIn("CloseSession", methods)
        finally:
            srv.close()

        # 验证标准 field 7 (i64 operationStarted) 绝不会把无结果集 DDL 误判为 hasResultSet=True；
        # 同时验证定制 IDL 将 T_BOOL 放在 field 7 时仍能正确识别！
        case_idx = {"n": 0}

        def _f7_handler(method: str, seq_id: int, _body: Dict[int, Any], _conn: socket.socket) -> bytes:
            if method == "OpenSession":
                return _pack_thrift_reply(method, seq_id, _pack_open_session_resp(5))
            if method == "ExecuteStatement":
                return _pack_thrift_reply(method, seq_id, _pack_execute_stmt_resp(has_result_set=False))
            if method == "GetOperationStatus":
                case_idx["n"] += 1
                if case_idx["n"] == 1:
                    # 仅 field 7 = i64 operationStarted -> 必须保持 hasResultSet=False，不触发 FetchResults
                    return _pack_thrift_reply(method, seq_id, _pack_op_status_resp(2, operation_started=1710000000000))
                # 定制 IDL field 7 = T_BOOL True -> 触发 FetchResults
                return _pack_thrift_reply(method, seq_id, _pack_op_status_resp(2, has_result_set_f7_bool=True))
            if method == "FetchResults":
                return _pack_thrift_reply(method, seq_id, _pack_fetch_results_resp([["ok"]]))
            return _pack_thrift_reply(method, seq_id, _pack_field_struct(1, _pack_tstatus_ok()))

        srv2 = _LoopbackHS2Server(_f7_handler, mode="FRAMED")
        try:
            with InceptorThriftClient("127.0.0.1", srv2.port, "default", "hive", "", "NOSASL", timeout=10.0) as cli:
                res_ddl = cli.execute_query("ALTER TABLE t ADD PARTITION (dt='2026-01-01')")
                self.assertEqual(res_ddl, [])
                self.assertNotIn("FetchResults", [m for m, _, _ in srv2.calls])

                res_sel = cli.execute_query("SELECT 'ok'", max_rows=1)
                self.assertEqual(res_sel, [["ok"]])
        finally:
            srv2.close()

    def test_03_operation_error_timedout_and_canceled_states(self) -> None:
        """验证 GetOperationStatus 终态 ERROR(5)、TIMEDOUT(8)、CANCELED(3)、CLOSED(4) 精确抛错并 CloseOperation."""
        responses = [
            _pack_op_status_resp(
                5,
                sql_state="42000",
                error_code=10221,
                error_message="AcidOutputFormat required",
                task_status="FAILED_TASK_9",
            ),
            _pack_op_status_resp(8, error_message="query exceeded server limit"),
            _pack_op_status_resp(3),
            _pack_op_status_resp(4),
        ]
        idx = {"i": 0}

        def _handler(method: str, seq_id: int, _body: Dict[int, Any], _conn: socket.socket) -> bytes:
            if method == "OpenSession":
                return _pack_thrift_reply(method, seq_id, _pack_open_session_resp(5))
            if method == "ExecuteStatement":
                return _pack_thrift_reply(method, seq_id, _pack_execute_stmt_resp(has_result_set=False))
            if method == "GetOperationStatus":
                r = responses[idx["i"]]
                idx["i"] += 1
                return _pack_thrift_reply(method, seq_id, r)
            return _pack_thrift_reply(method, seq_id, _pack_field_struct(1, _pack_tstatus_ok()))

        srv = _LoopbackHS2Server(_handler, mode="FRAMED")
        try:
            with InceptorThriftClient("127.0.0.1", srv.port, "default", "hive", "", "NOSASL", timeout=10.0) as cli:
                with self.assertRaises(RuntimeError) as cm_err:
                    cli.execute_statement("SELECT err")
                self.assertIn("SQLSTATE=42000", str(cm_err.exception))
                self.assertIn("Code=10221", str(cm_err.exception))
                self.assertIn("AcidOutputFormat required", str(cm_err.exception))
                self.assertIn("FAILED_TASK_9", str(cm_err.exception))

                with self.assertRaises(TimeoutError) as cm_to:
                    cli.execute_statement("SELECT timeout")
                self.assertIn("TIMEDOUT", str(cm_to.exception))

                with self.assertRaises(InterruptedError):
                    cli.execute_statement("SELECT canceled")

                with self.assertRaises(InterruptedError):
                    cli.execute_statement("SELECT closed")

            close_count = sum(1 for m, _, _ in srv.calls if m == "CloseOperation")
            self.assertEqual(close_count, 4)
        finally:
            srv.close()

    def test_04_statement_timeout_triggers_cancel_operation_and_timeout_error(self) -> None:
        """验证客户端 statement_timeout 到期时自动发送 CancelOperation + CloseOperation 并抛出 TimeoutError，连接保持完好."""
        def _handler(method: str, seq_id: int, _body: Dict[int, Any], _conn: socket.socket) -> bytes:
            if method == "OpenSession":
                return _pack_thrift_reply(method, seq_id, _pack_open_session_resp(5))
            if method == "ExecuteStatement":
                return _pack_thrift_reply(method, seq_id, _pack_execute_stmt_resp(has_result_set=False))
            if method == "GetOperationStatus":
                return _pack_thrift_reply(method, seq_id, _pack_op_status_resp(1, task_status="RUNNING"))
            return _pack_thrift_reply(method, seq_id, _pack_field_struct(1, _pack_tstatus_ok()))

        srv = _LoopbackHS2Server(_handler, mode="FRAMED")
        try:
            with InceptorThriftClient("127.0.0.1", srv.port, "default", "hive", "", "NOSASL", timeout=10.0) as cli:
                t0 = time.monotonic()
                with self.assertRaises(TimeoutError) as cm:
                    cli.execute_statement("SELECT slow_query()", timeout_sec=1.0)
                elapsed = time.monotonic() - t0
                self.assertGreaterEqual(elapsed, 0.9)
                self.assertLess(elapsed, 3.5)
                self.assertIn("CancelOperation", str(cm.exception))
                self.assertFalse(cli.is_broken)
            methods = [m for m, _, _ in srv.calls]
            self.assertIn("CancelOperation", methods)
            self.assertIn("CloseOperation", methods)
        finally:
            srv.close()

    def test_05_cross_thread_cancel_sends_clean_cancel_operation_no_wire_corruption(self) -> None:
        """验证跨线程调用 client.cancel() 由持有线程安全下发 CancelOperation + CloseOperation，零帧错位且 reset_cancel 后可复用."""
        mode = {"running": True}

        def _handler(method: str, seq_id: int, _body: Dict[int, Any], _conn: socket.socket) -> bytes:
            if method == "OpenSession":
                return _pack_thrift_reply(method, seq_id, _pack_open_session_resp(5))
            if method == "ExecuteStatement":
                return _pack_thrift_reply(method, seq_id, _pack_execute_stmt_resp(has_result_set=True))
            if method == "GetOperationStatus":
                if mode["running"]:
                    return _pack_thrift_reply(method, seq_id, _pack_op_status_resp(1))
                return _pack_thrift_reply(method, seq_id, _pack_op_status_resp(2, has_result_set_f9=True))
            if method == "FetchResults":
                return _pack_thrift_reply(method, seq_id, _pack_fetch_results_resp([["after_reset"]]))
            return _pack_thrift_reply(method, seq_id, _pack_field_struct(1, _pack_tstatus_ok()))

        srv = _LoopbackHS2Server(_handler, mode="FRAMED")
        try:
            with InceptorThriftClient("127.0.0.1", srv.port, "default", "hive", "", "NOSASL", timeout=15.0) as cli:
                cancel_thread = threading.Timer(0.18, cli.cancel)
                cancel_thread.start()
                t0 = time.monotonic()
                try:
                    with self.assertRaises(InterruptedError):
                        cli.execute_query("SELECT long_running()")
                finally:
                    cancel_thread.cancel()
                self.assertLess(time.monotonic() - t0, 1.5)
                self.assertFalse(cli.is_broken)

                # reset_cancel 后同一会话可正常继续执行（验证 seq_id 未错位、流未损坏）
                mode["running"] = False
                cli.reset_cancel()
                rows = cli.execute_query("SELECT 'after_reset'", max_rows=1)
                self.assertEqual(rows, [["after_reset"]])

            methods = [m for m, _, _ in srv.calls]
            self.assertIn("CancelOperation", methods)
            self.assertIn("CloseOperation", methods)
        finally:
            srv.close()

    def test_06_hung_socket_slice_cancel_interrupts_within_one_second(self) -> None:
        """验证对端 TCP 挂死不回包时，跨线程 cancel() 在 <=1s 内通过切片读取中断、标记 is_broken 并关闭套接字."""
        entered_exec = threading.Event()

        def _handler(method: str, seq_id: int, _body: Dict[int, Any], _conn: socket.socket) -> Optional[bytes]:
            if method == "OpenSession":
                return _pack_thrift_reply(method, seq_id, _pack_open_session_resp(5))
            if method == "ExecuteStatement":
                entered_exec.set()
                # 故意不回包，模拟服务端/防火墙黑洞挂死
                time.sleep(4.0)
                return None
            return _pack_thrift_reply(method, seq_id, _pack_field_struct(1, _pack_tstatus_ok()))

        srv = _LoopbackHS2Server(_handler, mode="FRAMED")
        try:
            cli = InceptorThriftClient(
                "127.0.0.1", srv.port, "default", "hive", "", "NOSASL", timeout=20.0
            )
            cli.connect()
            try:
                def _cancel_once_hung() -> None:
                    if entered_exec.wait(timeout=2.0):
                        time.sleep(0.08)
                        cli.cancel()

                t = threading.Thread(target=_cancel_once_hung, daemon=True)
                t.start()
                t0 = time.monotonic()
                with self.assertRaises(InterruptedError):
                    cli.execute_statement("SELECT hung_wire()")
                elapsed = time.monotonic() - t0
                t.join(timeout=1.0)
                self.assertLess(elapsed, 1.2)
                self.assertTrue(cli.is_broken)
                self.assertIsNone(cli._sock)
            finally:
                cli.close()
        finally:
            srv.close()

    def test_07_seq_id_mismatch_and_oversized_frame_poison_connection(self) -> None:
        """验证响应 seq_id 错位与超 256MB 巨帧均立即拒绝、标记 is_broken 并销毁连接."""
        def _bad_seq_handler(method: str, seq_id: int, _body: Dict[int, Any], _conn: socket.socket) -> bytes:
            if method == "OpenSession":
                return _pack_thrift_reply(method, seq_id, _pack_open_session_resp(5))
            # 故意返回错误 seq_id
            return _pack_thrift_reply(method, seq_id + 99, _pack_execute_stmt_resp(False))

        srv1 = _LoopbackHS2Server(_bad_seq_handler, mode="FRAMED")
        try:
            cli1 = InceptorThriftClient("127.0.0.1", srv1.port, "default", "hive", "", "NOSASL", timeout=10.0)
            cli1.connect()
            with self.assertRaises(ConnectionError) as cm:
                cli1.execute_statement("SELECT 1")
            self.assertIn("seq_id", str(cm.exception))
            self.assertTrue(cli1.is_broken)
            self.assertIsNone(cli1._sock)
            cli1.close()
        finally:
            srv1.close()

        def _huge_frame_handler(method: str, seq_id: int, _body: Dict[int, Any], conn: socket.socket) -> Optional[bytes]:
            if method == "OpenSession":
                return _pack_thrift_reply(method, seq_id, _pack_open_session_resp(5))
            # 直接写入 300MB 畸形帧头
            conn.sendall(struct.pack(">I", 300 * 1024 * 1024))
            return None

        srv2 = _LoopbackHS2Server(_huge_frame_handler, mode="FRAMED")
        try:
            cli2 = InceptorThriftClient("127.0.0.1", srv2.port, "default", "hive", "", "NOSASL", timeout=10.0)
            cli2.connect()
            with self.assertRaises(ConnectionError) as cm2:
                cli2.execute_statement("SELECT 1")
            self.assertIn("帧长度异常", str(cm2.exception))
            self.assertTrue(cli2.is_broken)
            cli2.close()
        finally:
            srv2.close()

    def test_08_unframed_truncated_payload_rejection_and_chunked_reassembly(self) -> None:
        """验证 UNFRAMED 截断字符串/缺失 T_STOP 严格抛 IndexError，且分片 TCP 载荷可无损重组."""
        full_reply = _pack_thrift_reply("OpenSession", 1, _pack_open_session_resp(5))
        # 完整报文通过探测
        InceptorThriftClient._probe_complete_thrift_message(full_reply)

        # 逐字节截断（含字符串载荷中途截断与缺少末尾 T_STOP）均必须抛 IndexError / struct.error
        for cut in range(1, len(full_reply)):
            with self.assertRaises((IndexError, struct.error), msg=f"cut={cut} should be rejected"):
                InceptorThriftClient._probe_complete_thrift_message(full_reply[:cut])

        # 非法协议头立即抛 ValueError
        with self.assertRaises(ValueError):
            InceptorThriftClient._probe_complete_thrift_message(b"\x00\x00\x00\x00" + b"\x00" * 16)

        # 真实 UNFRAMED 服务端按 7 字节碎片发包，客户端必须完整重组并成功读取
        def _unframed_handler(method: str, seq_id: int, _body: Dict[int, Any], _conn: socket.socket) -> bytes:
            if method == "OpenSession":
                return _pack_thrift_reply(method, seq_id, _pack_open_session_resp(5))
            if method == "ExecuteStatement":
                return _pack_thrift_reply(method, seq_id, _pack_execute_stmt_resp(has_result_set=True))
            if method == "GetOperationStatus":
                return _pack_thrift_reply(method, seq_id, _pack_op_status_resp(2, has_result_set_f9=True))
            if method == "FetchResults":
                return _pack_thrift_reply(method, seq_id, _pack_fetch_results_resp([["chunked_ok"]]))
            return _pack_thrift_reply(method, seq_id, _pack_field_struct(1, _pack_tstatus_ok()))

        srv = _LoopbackHS2Server(_unframed_handler, mode="UNFRAMED", chunk_send=7)
        try:
            with InceptorThriftClient("127.0.0.1", srv.port, "default", "hive", "", "NOSASL", timeout=10.0) as cli:
                self.assertEqual(cli._transport_framing, "UNFRAMED")
                rows = cli.execute_query("SELECT 'chunked_ok'", max_rows=1)
                self.assertEqual(rows, [["chunked_ok"]])
        finally:
            srv.close()

    def test_09_connect_loop_short_circuit_and_tcp_keepalive(self) -> None:
        """验证网络不可达/拒连/建连超时立即短路（仅尝试 1 次，非 15 次），并正确配置跨平台 TCP Keepalive."""
        net_errors = [
            ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"),
            TimeoutError("timed out"),
            socket.gaierror(-2, "Name or service not known"),
            OSError(errno.EHOSTUNREACH, "No route to host"),
        ]
        for err in net_errors:
            cli = InceptorThriftClient("127.0.0.1", 10000, "ods", "hive", "", "LDAP", timeout=10.0)
            with mock.patch("socket.create_connection", side_effect=err) as m_conn:
                with self.assertRaises(RuntimeError):
                    cli.connect()
                self.assertEqual(
                    m_conn.call_count,
                    1,
                    f"{type(err).__name__} 必须立即短路，实际调用次数={m_conn.call_count}",
                )

        # 验证 _configure_socket_keepalive 配置 TCP_NODELAY + SO_KEEPALIVE + 平台参数
        calls: List[Tuple[int, int, int]] = []

        class _FakeSock:
            def setsockopt(self, level: int, opt: int, val: int) -> None:
                calls.append((level, opt, val))

        InceptorThriftClient._configure_socket_keepalive(_FakeSock())
        self.assertIn((socket.IPPROTO_TCP, socket.TCP_NODELAY, 1), calls)
        self.assertIn((socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1), calls)
        idle_opt = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)
        if idle_opt is not None:
            self.assertIn((socket.IPPROTO_TCP, idle_opt, 15), calls)
        if hasattr(socket, "TCP_KEEPINTVL"):
            self.assertIn((socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 5), calls)
        if hasattr(socket, "TCP_KEEPCNT"):
            self.assertIn((socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 6), calls)

    def test_10_readonly_client_allows_safe_queries_and_blocks_dml_ddl(self) -> None:
        """验证 readonly=True 放行 SELECT/WITH/SHOW/DESCRIBE/DESC/EXPLAIN/USE，并在发包前硬阻断写操作与多语句."""
        executed_sqls: List[str] = []

        def _handler(method: str, seq_id: int, body: Dict[int, Any], _conn: socket.socket) -> bytes:
            req = body.get(1, {})
            if method == "OpenSession":
                return _pack_thrift_reply(method, seq_id, _pack_open_session_resp(5))
            if method == "ExecuteStatement":
                executed_sqls.append(req.get(2, b"").decode("utf-8"))
                return _pack_thrift_reply(method, seq_id, _pack_execute_stmt_resp(has_result_set=False))
            if method == "GetOperationStatus":
                return _pack_thrift_reply(method, seq_id, _pack_op_status_resp(2))
            return _pack_thrift_reply(method, seq_id, _pack_field_struct(1, _pack_tstatus_ok()))

        srv = _LoopbackHS2Server(_handler, mode="FRAMED")
        try:
            with InceptorThriftClient(
                "127.0.0.1", srv.port, "ods", "hive", "", "NOSASL", timeout=10.0, readonly=True
            ) as cli:
                # connect() 中的 USE ods 必须成功执行
                self.assertIn("USE ods", executed_sqls)

                allowed = [
                    "SELECT 1",
                    "WITH c AS (SELECT 1 AS x) SELECT x FROM c",
                    "SHOW DATABASES",
                    "SHOW TABLES IN ods",
                    "SHOW LOCKS EXTENDED",
                    "SHOW TRANSACTIONS",
                    "SHOW TBLPROPERTIES ods.t_order",
                    "DESCRIBE FORMATTED ods.t_order",
                    "DESC ods.t_order",
                    "EXPLAIN SELECT 1",
                    "USE dwd",
                ]
                for sql in allowed:
                    cli.execute_statement(sql)

                before_blocked = len(executed_sqls)
                blocked = [
                    "DELETE FROM ods.t_order WHERE id = 1",
                    "INSERT INTO ods.t_order VALUES (1)",
                    "UPDATE ods.t_order SET a = 1",
                    "DROP TABLE ods.t_order",
                    "CREATE TABLE ods.t_evil (id INT)",
                    "ALTER TABLE ods.t_order ADD COLUMNS (x STRING)",
                    "TRUNCATE TABLE ods.t_order",
                    "SET hive.exec.dynamic.partition=true",
                    "SELECT 1; DROP TABLE ods.t_order",
                    "USE ods; DELETE FROM ods.t_order",
                    "SHOW LOCKS; DROP TABLE ods.t_order",
                ]
                for bad_sql in blocked:
                    with self.assertRaises(ReadOnlyViolationError, msg=f"Should block: {bad_sql}"):
                        cli.execute_statement(bad_sql)
                # 阻断必须发生在发包之前
                self.assertEqual(len(executed_sqls), before_blocked)
        finally:
            srv.close()

    def test_11_query_engine_timeout_propagation_and_streaming_iter_readonly_batches(self) -> None:
        """验证 QueryEngine 对 Inceptor 透传 300s 完整语句超时，且 iter_readonly_batches 真分页流式产出并支持 cancel_event."""
        page_state = {"offset": 0, "cancel_seen": False, "close_seen": False}
        total_rows = 450

        def _handler(method: str, seq_id: int, body: Dict[int, Any], _conn: socket.socket) -> bytes:
            req = body.get(1, {})
            if method == "OpenSession":
                return _pack_thrift_reply(method, seq_id, _pack_open_session_resp(5))
            if method == "ExecuteStatement":
                page_state["offset"] = 0
                return _pack_thrift_reply(method, seq_id, _pack_execute_stmt_resp(has_result_set=True))
            if method == "GetOperationStatus":
                return _pack_thrift_reply(method, seq_id, _pack_op_status_resp(2, has_result_set_f9=True))
            if method == "GetResultSetMetadata":
                return _pack_thrift_reply(method, seq_id, _pack_metadata_resp([("k", 7)]))
            if method == "FetchResults":
                want = int(req.get(3, 100))
                start = page_state["offset"]
                end = min(total_rows, start + want)
                page_state["offset"] = end
                batch = [[f"r_{i}"] for i in range(start, end)]
                return _pack_thrift_reply(method, seq_id, _pack_fetch_results_resp(batch))
            if method == "CancelOperation":
                page_state["cancel_seen"] = True
                return _pack_thrift_reply(method, seq_id, _pack_field_struct(1, _pack_tstatus_ok()))
            if method == "CloseOperation":
                page_state["close_seen"] = True
                return _pack_thrift_reply(method, seq_id, _pack_field_struct(1, _pack_tstatus_ok()))
            return _pack_thrift_reply(method, seq_id, _pack_field_struct(1, _pack_tstatus_ok()))

        srv = _LoopbackHS2Server(_handler, mode="FRAMED")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                ctx = PlatformContext(private_root=tmp, legacy_data_dir="")
                try:
                    prof = ctx.connection_hub.save_profile(
                        {
                            "name": "loopback_inceptor",
                            "db_type": "INCEPTOR",
                            "host": "127.0.0.1",
                            "port": srv.port,
                            "dbname": "default",
                            "user": "hive",
                            "auth_mode": "NOSASL",
                        }
                    )

                    # 1) 验证 QueryEngine.execute_sql(timeout_sec=300) 完整透传 statement_timeout_sec=300 而非被裁剪成 15s
                    seen_stmt_timeouts: List[float] = []
                    orig_open = ctx.driver_manager.open_connection

                    def _spy_open(*args: Any, **kwargs: Any) -> Any:
                        conn = orig_open(*args, **kwargs)
                        if isinstance(conn, InceptorThriftClient):
                            seen_stmt_timeouts.append(conn.statement_timeout)
                        return conn

                    with mock.patch.object(ctx.driver_manager, "open_connection", side_effect=_spy_open):
                        qres = ctx.query_engine.execute_sql(
                            prof.connection_id,
                            "SELECT k FROM demo_t",
                            limit=500,
                            timeout_sec=300,
                        )
                    self.assertEqual(qres.row_count, 450)
                    self.assertFalse(qres.truncated)
                    self.assertEqual(seen_stmt_timeouts, [300.0])

                    # 2) 验证 iter_readonly_batches 真分页流式拉取（每批 100 行，共 5 批）
                    batches = list(
                        ctx.query_engine.iter_readonly_batches(
                            prof.connection_id,
                            "SELECT k FROM demo_t",
                            batch_size=100,
                            timeout_sec=180,
                        )
                    )
                    self.assertEqual([len(b) for _, b in batches], [100, 100, 100, 100, 50])

                    # 3) 验证 iter_readonly_batches 页间 cancel_event 立即停止并触发 CancelOperation + CloseOperation
                    page_state["cancel_seen"] = False
                    page_state["close_seen"] = False
                    cancel_ev = threading.Event()
                    got_pages = 0
                    for _cols, batch in ctx.query_engine.iter_readonly_batches(
                        prof.connection_id,
                        "SELECT k FROM demo_t",
                        batch_size=100,
                        timeout_sec=180,
                        cancel_event=cancel_ev,
                    ):
                        got_pages += 1
                        if got_pages == 2:
                            cancel_ev.set()
                    self.assertEqual(got_pages, 2)
                    self.assertTrue(page_state["cancel_seen"])
                    self.assertTrue(page_state["close_seen"])
                finally:
                    ctx.close()
        finally:
            srv.close()

    def test_12_connection_hub_is_conn_alive_and_warm_pool_compat(self) -> None:
        """验证 ConnectionHub._is_conn_alive 识别 is_broken/已取消/对端 EOF/脏字节套接字，并保持温连接与 3-arg mock 兼容."""
        # 1) broken / cancelled 均判定为不可复用
        c = InceptorThriftClient("127.0.0.1", 10000)
        c._sock = object()  # type: ignore[assignment]
        self.assertTrue(ConnectionHub._is_conn_alive(c))

        c._broken = True
        self.assertFalse(ConnectionHub._is_conn_alive(c))
        c._broken = False
        c.cancel()
        self.assertFalse(ConnectionHub._is_conn_alive(c))
        c.reset_cancel()
        self.assertTrue(ConnectionHub._is_conn_alive(c))

        # 2) 真实 socketpair 探测：健康空闲 -> True；对端写入脏字节 -> False；对端关闭 EOF -> False
        s_client, s_peer = socket.socketpair()
        try:
            c._sock = s_client
            self.assertTrue(ConnectionHub._is_conn_alive(c))

            s_peer.sendall(b"X")
            time.sleep(0.02)
            self.assertFalse(ConnectionHub._is_conn_alive(c))
            # 读掉脏字节后恢复空闲 -> True
            self.assertEqual(s_client.recv(1), b"X")
            self.assertTrue(ConnectionHub._is_conn_alive(c))

            # 对端关闭发送 FIN -> EOF 探测必须返回 False
            s_peer.close()
            time.sleep(0.02)
            self.assertFalse(ConnectionHub._is_conn_alive(c))
        finally:
            try:
                s_client.close()
            except Exception:
                pass
            try:
                s_peer.close()
            except Exception:
                pass

        # 3) 温连接复用更新 statement_timeout，且未传新超时参数时不破坏 3-arg open_connection mock
        with tempfile.TemporaryDirectory() as tmp:
            ctx = PlatformContext(private_root=tmp, legacy_data_dir="")
            try:
                prof = ctx.connection_hub.save_profile(
                    {
                        "name": "warm_inc",
                        "db_type": "INCEPTOR",
                        "host": "127.0.0.1",
                        "port": 10000,
                        "dbname": "ods",
                    }
                )
                created: List[InceptorThriftClient] = []

                def _strict_3arg_open(profile: ConnectionProfile, timeout_sec: int = 15, readonly: bool = False):
                    cli = InceptorThriftClient("127.0.0.1", 10000, timeout=float(timeout_sec), readonly=readonly)
                    cli._sock = object()  # type: ignore[assignment]
                    created.append(cli)
                    return cli

                with mock.patch.object(ctx.driver_manager, "open_connection", side_effect=_strict_3arg_open):
                    with ctx.connection_hub.probe_session(prof.connection_id, timeout_sec=6) as c1:
                        self.assertEqual(c1.statement_timeout, 6.0)
                    with ctx.connection_hub.probe_session(prof.connection_id, timeout_sec=20) as c2:
                        self.assertIs(c1, c2)
                        self.assertEqual(c2.statement_timeout, 20.0)
                        c2._broken = True
                    # 标记 broken 后退出 probe_session 不应归还温池，下一次必须新建连接
                    with ctx.connection_hub.probe_session(prof.connection_id, timeout_sec=15) as c3:
                        self.assertIsNot(c3, c1)
                self.assertEqual(len(created), 2)
                ctx.connection_hub.close_warm_connections()
            finally:
                ctx.close()

    def test_13_connect_use_db_reraises_transport_timeout_cancel_and_swallows_sql_error(self) -> None:
        """回归验证 connect() 中 USE {safe_db}：仅降级健康 SQL 报错，断连/超时/取消必须立即抛出并标记 is_broken."""
        # 1) 健康 SQL 报错（库不存在）：降级保留健康连接，后续查询正常执行
        def _sql_err_handler(method: str, seq_id: int, body: Dict[int, Any], _conn: socket.socket) -> bytes:
            req = body.get(1, {})
            if method == "OpenSession":
                return _pack_thrift_reply(method, seq_id, _pack_open_session_resp(5))
            if method == "ExecuteStatement":
                sql_txt = req.get(2, b"").decode("utf-8")
                if sql_txt.upper().startswith("USE "):
                    return _pack_thrift_reply(method, seq_id, _pack_execute_stmt_resp(has_result_set=False, op_guid=b"OP_USE"))
                return _pack_thrift_reply(method, seq_id, _pack_execute_stmt_resp(has_result_set=True, op_guid=b"OP_SEL"))
            if method == "GetOperationStatus":
                op_id = req.get(1, {}).get(1, {}).get(1, b"")
                if op_id == b"OP_USE":
                    return _pack_thrift_reply(
                        method,
                        seq_id,
                        _pack_op_status_resp(5, sql_state="42000", error_code=10072, error_message="Database does not exist: missing_db"),
                    )
                return _pack_thrift_reply(method, seq_id, _pack_op_status_resp(2, has_result_set_f9=True))
            if method == "FetchResults":
                return _pack_thrift_reply(method, seq_id, _pack_fetch_results_resp([["ok_after_use_warn"]]))
            return _pack_thrift_reply(method, seq_id, _pack_field_struct(1, _pack_tstatus_ok()))

        srv_sql = _LoopbackHS2Server(_sql_err_handler, mode="FRAMED")
        try:
            with InceptorThriftClient("127.0.0.1", srv_sql.port, "missing_db", "hive", "", "NOSASL", timeout=10.0) as cli:
                self.assertFalse(cli.is_broken)
                self.assertIsNotNone(cli._sock)
                self.assertEqual(cli.execute_query("SELECT 'ok'", max_rows=1), [["ok_after_use_warn"]])
        finally:
            srv_sql.close()

        # 2) USE 阶段连接断开 -> 必须抛出 ConnectionError，标记 is_broken 且绝不返回死连接
        def _drop_on_use_handler(method: str, seq_id: int, _body: Dict[int, Any], conn: socket.socket) -> Optional[bytes]:
            if method == "OpenSession":
                return _pack_thrift_reply(method, seq_id, _pack_open_session_resp(5))
            if method == "ExecuteStatement":
                conn.close()
                return None
            return None

        srv_drop = _LoopbackHS2Server(_drop_on_use_handler, mode="FRAMED")
        try:
            cli_drop = InceptorThriftClient(
                "127.0.0.1", srv_drop.port, "ods", "hive", "", "NOSASL", timeout=5.0, connect_timeout=2.0
            )
            with self.assertRaises((ConnectionError, OSError)):
                cli_drop.connect()
            self.assertTrue(cli_drop.is_broken)
            self.assertIsNone(cli_drop._sock)
            # 确认 OpenSession 成功后不再重跑剩余 framing 协商
            self.assertEqual(sum(1 for m, _, _ in srv_drop.calls if m == "OpenSession"), 1)
        finally:
            srv_drop.close()

        # 3) USE 阶段超时 -> 必须抛出 TimeoutError，标记 is_broken 并关闭套接字
        def _hang_use_handler(method: str, seq_id: int, _body: Dict[int, Any], _conn: socket.socket) -> bytes:
            if method == "OpenSession":
                return _pack_thrift_reply(method, seq_id, _pack_open_session_resp(5))
            if method == "ExecuteStatement":
                return _pack_thrift_reply(method, seq_id, _pack_execute_stmt_resp(has_result_set=False))
            if method == "GetOperationStatus":
                return _pack_thrift_reply(method, seq_id, _pack_op_status_resp(1, task_status="RUNNING"))
            return _pack_thrift_reply(method, seq_id, _pack_field_struct(1, _pack_tstatus_ok()))

        srv_to = _LoopbackHS2Server(_hang_use_handler, mode="FRAMED")
        try:
            cli_to = InceptorThriftClient(
                "127.0.0.1", srv_to.port, "ods", "hive", "", "NOSASL", timeout=10.0, connect_timeout=1.0
            )
            with self.assertRaises(TimeoutError):
                cli_to.connect()
            self.assertTrue(cli_to.is_broken)
            self.assertIsNone(cli_to._sock)
            self.assertIn("CancelOperation", [m for m, _, _ in srv_to.calls])
        finally:
            srv_to.close()

        # 4) USE 阶段跨线程取消 -> 必须抛出 InterruptedError，标记 is_broken 并关闭套接字
        srv_can = _LoopbackHS2Server(_hang_use_handler, mode="FRAMED")
        try:
            cli_can = InceptorThriftClient(
                "127.0.0.1", srv_can.port, "ods", "hive", "", "NOSASL", timeout=10.0, connect_timeout=5.0
            )
            timer = threading.Timer(0.2, cli_can.cancel)
            timer.start()
            try:
                with self.assertRaises(InterruptedError):
                    cli_can.connect()
            finally:
                timer.cancel()
            self.assertTrue(cli_can.is_broken)
            self.assertIsNone(cli_can._sock)
        finally:
            srv_can.close()


if __name__ == "__main__":
    unittest.main()
