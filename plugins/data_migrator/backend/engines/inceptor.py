"""星环 Inceptor / ArgoDB / Hive 协议适配器：真分页流式 FetchResults + NULL 位图解码 + 批量 VALUES 写入 (engines/inceptor.py)."""

from __future__ import annotations

import struct
from typing import Any, Dict, Iterator, List, Sequence

from ..type_mapper import qualify_table, quote_ident
from .base import BaseProtocolAdapter, CancelToken, JobAbortedError


def _sql_literal(v: Any) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        return str(v)
    s = (
        str(v)
        .replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\x00", "")
    )
    return "'" + s + "'"


def _extract_rows_with_null_mask(rowset: Dict[int, Any]) -> List[List[Any]]:
    """从 HiveServer2 TRowSet 精确解码行数据（同时解析列存 TColumn.nulls 位图，避免 NULL 退化为 0/空串）."""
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
                        is_null = byte_idx < len(nulls) and bool(nulls[byte_idx] & (1 << (r_idx & 7)))
                        if is_null:
                            vals.append(None)
                        elif isinstance(item, bytes):
                            vals.append(item.decode("utf-8", errors="replace"))
                        else:
                            vals.append(item)
                    break
            col_arrays.append(vals)
        if not col_arrays:
            return []
        num_rows = max((len(arr) for arr in col_arrays), default=0)
        return [[arr[r_idx] if r_idx < len(arr) else None for arr in col_arrays] for r_idx in range(num_rows)]

    raw_rows = rowset.get(2)
    if isinstance(raw_rows, list) and raw_rows:
        out: List[List[Any]] = []
        for r_struct in raw_rows:
            col_vals = r_struct.get(1, []) if isinstance(r_struct, dict) else []
            row_items: List[Any] = []
            for cv in col_vals:
                val = None
                if isinstance(cv, dict):
                    for fid in (7, 4, 5, 3, 6, 1, 2):
                        if fid in cv and isinstance(cv[fid], dict):
                            v = cv[fid].get(1)
                            if isinstance(v, bytes):
                                v = v.decode("utf-8", errors="replace")
                            val = v
                            break
                row_items.append(val)
            out.append(row_items)
        return out
    return []


class InceptorAdapter(BaseProtocolAdapter):
    dialect_name = "INCEPTOR"
    max_writer_concurrency = 4

    def build_select_sql(
        self,
        schema_name: str,
        table_name: str,
        select_exprs: Sequence[str],
        predicate_sql: str = "",
        partition_name: str = "",
        table_sample_sql: str = "",
    ) -> str:
        _ = partition_name
        fq = qualify_table(schema_name, table_name, "INCEPTOR")
        cols_sql = ", ".join(select_exprs)
        sample_clean = str(table_sample_sql or "").strip()
        sample_clause = f" {sample_clean}" if sample_clean else ""
        where = f" WHERE {predicate_sql}" if str(predicate_sql or "").strip() else ""
        return f"SELECT {cols_sql} FROM {fq}{sample_clause}{where}"

    def iter_read_batches(
        self,
        raw_conn: Any,
        select_sql: str,
        batch_size: int,
        cancel_token: CancelToken,
    ) -> Iterator[List[List[Any]]]:
        fetch_sz = max(2000, min(50000, int(batch_size or 10000)))
        # 优先使用真实分页 FetchResults 循环（彻底解决单次 RPC 截断与 OOM，并精确解码 nulls 位图）
        if all(
            hasattr(raw_conn, attr)
            for attr in ("_execute_statement_raw", "_send_framed_rpc", "_parse_thrift_message", "_check_status", "_close_operation")
        ):
            op_handle_bytes, has_result_set = raw_conn._execute_statement_raw(select_sql)
            if not has_result_set:
                raw_conn._close_operation(op_handle_bytes)
                return
            try:
                while True:
                    if cancel_token.abort_requested:
                        raise JobAbortedError("任务已强行中止")
                    fetch_req = (
                        struct.pack(">Bh", raw_conn.T_STRUCT, 1)
                        + struct.pack(">Bh", raw_conn.T_STRUCT, 1)
                        + op_handle_bytes
                        + struct.pack(">Bh", raw_conn.T_I32, 2)
                        + struct.pack(">i", 0)
                        + struct.pack(">Bh", raw_conn.T_I64, 3)
                        + struct.pack(">q", fetch_sz)
                        + b"\x00"
                    )
                    fetch_resp = raw_conn._send_framed_rpc("FetchResults", fetch_req)
                    fetch_parsed = raw_conn._parse_thrift_message(fetch_resp)
                    fetch_res = fetch_parsed.get(0, {})
                    raw_conn._check_status(fetch_res.get(1, {}))
                    rowset = fetch_res.get(3, {})
                    rows = _extract_rows_with_null_mask(rowset)
                    if not rows:
                        break
                    yield rows
            finally:
                raw_conn._close_operation(op_handle_bytes)
            return

        if hasattr(raw_conn, "execute_query_with_meta"):
            _cols, raw_rows, _trunc = raw_conn.execute_query_with_meta(select_sql, max_rows=5_000_000)
            for i in range(0, len(raw_rows), fetch_sz):
                if cancel_token.abort_requested:
                    raise JobAbortedError("任务已强行中止")
                yield [list(r) for r in raw_rows[i : i + fetch_sz]]
            return
        yield from super().iter_read_batches(raw_conn, select_sql, fetch_sz, cancel_token)

    def write_batch(
        self,
        raw_conn: Any,
        schema_name: str,
        table_name: str,
        target_cols: Sequence[str],
        rows: Sequence[Sequence[Any]],
        *,
        profile: Any = None,
    ) -> int:
        if not rows:
            return 0
        fq = qualify_table(schema_name, table_name, "INCEPTOR")
        cols_sql = ", ".join(quote_ident(c, "INCEPTOR") for c in target_cols)
        sub_chunk = 300
        for i in range(0, len(rows), sub_chunk):
            part = rows[i : i + sub_chunk]
            vals = ", ".join("(" + ", ".join(_sql_literal(v) for v in r) + ")" for r in part)
            sql = f"INSERT INTO {fq} ({cols_sql}) VALUES {vals}"
            if hasattr(raw_conn, "execute_statement"):
                raw_conn.execute_statement(sql)
            elif hasattr(raw_conn, "execute_query"):
                raw_conn.execute_query(sql, max_rows=1)
            else:
                cur = raw_conn.cursor()
                try:
                    cur.execute(sql)
                finally:
                    cur.close()
        return len(rows)
