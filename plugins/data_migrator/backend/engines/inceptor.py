"""星环 Inceptor / ArgoDB / Hive 协议适配器：真分页流式 FetchResults + NULL 位图解码 + 分区/非事务通用批量写入 (engines/inceptor.py)."""

from __future__ import annotations

import re
import struct
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from ..type_mapper import qualify_table, quote_ident
from .base import BaseProtocolAdapter, CancelToken, JobAbortedError, _tag_exc, resolve_target_key_cols

MAX_INCEPTOR_UNION_ROWS = 100
MAX_INCEPTOR_SQL_BYTES = 384 * 1024
MAX_OPEN_PART_BUFFERS = 64

_INT_LITERAL_RE = re.compile(r"^-?\d+$")
_NUM_LITERAL_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_FLOAT_LITERAL_RE = re.compile(r"^-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?$")
_DATE_WITH_TIME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T]\d{2}:\d{2}:\d{2}")
_ISO_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2}.*)$")
_DECIMAL_PARAM_RE = re.compile(r"\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\)")
_EXACT_EQ_RE = re.compile(
    r"^\s*(?:`([^`]+)`|\"([^\"]+)\"|([A-Za-z_][A-Za-z0-9_$]*))\s*=\s*(?:'((?:''|\\'|[^'])*)'|(-?\d+))\s*$"
)


def _sql_literal_str(val: str) -> str:
    s = (
        val.replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\x00", "")
    )
    return "'" + s + "'"


def _sql_literal(v: Any) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        return str(v)
    return _sql_literal_str(str(v))


def _exec_inceptor_sql(raw_conn: Any, sql: str) -> None:
    """兼容 InceptorThriftClient（无 cursor()）与标准 DB-API 游标执行无结果集语句."""
    if hasattr(raw_conn, "execute_statement"):
        raw_conn.execute_statement(sql)
        return
    if hasattr(raw_conn, "execute_query"):
        raw_conn.execute_query(sql, max_rows=1)
        return
    cur = raw_conn.cursor()
    try:
        cur.execute(sql)
        if hasattr(raw_conn, "commit"):
            raw_conn.commit()
    finally:
        cur.close()


def _query_inceptor_scalar_int(raw_conn: Any, sql: str) -> int:
    if hasattr(raw_conn, "execute_query"):
        rows = raw_conn.execute_query(sql, max_rows=1)
        if rows and rows[0] and rows[0][0] is not None:
            try:
                return int(rows[0][0])
            except Exception:
                return 0
        return 0
    cur = raw_conn.cursor()
    try:
        cur.execute(sql)
        row = cur.fetchone()
        return int(row[0] or 0) if row and row[0] is not None else 0
    finally:
        cur.close()


def _enable_dynamic_partition(raw_conn: Any) -> None:
    if getattr(raw_conn, "_dm_dyn_part_enabled", False):
        return
    for stmt in (
        "SET hive.exec.dynamic.partition=true",
        "SET hive.exec.dynamic.partition.mode=nonstrict",
    ):
        try:
            _exec_inceptor_sql(raw_conn, stmt)
        except Exception:
            pass
    try:
        setattr(raw_conn, "_dm_dyn_part_enabled", True)
    except Exception:
        pass


def normalize_inceptor_col_type(raw_type: str) -> Tuple[str, str]:
    """将目标列类型规范化为 (kind, cast_sql_type)，保障 UNION ALL 各分支 Schema 100% 严格一致."""
    t = str(raw_type or "").strip().lower()
    if not t:
        return "string", "STRING"
    base = t.split("(", 1)[0].strip()
    base = re.sub(r"\s+", " ", base)
    if base in ("tinyint", "int1"):
        return "tinyint", "TINYINT"
    if base in ("smallint", "int2", "short"):
        return "smallint", "SMALLINT"
    if base in ("int", "integer", "int4", "mediumint"):
        return "int", "INT"
    if base in ("bigint", "int8"):
        return "bigint", "BIGINT"
    if base in ("float", "binary_float"):
        return "float", "FLOAT"
    if base in ("double", "double precision", "real", "binary_double"):
        return "double", "DOUBLE"
    if base in ("decimal", "numeric", "number", "dec", "money"):
        m = _DECIMAL_PARAM_RE.search(t)
        if m:
            p = max(1, min(38, int(m.group(1))))
            s = max(0, min(p, int(m.group(2)))) if m.group(2) is not None else 0
            return "decimal", f"DECIMAL({p},{s})"
        return "decimal", "DECIMAL(38,10)"
    if base in ("bool", "boolean"):
        return "boolean", "BOOLEAN"
    if base == "date":
        return "date", "DATE"
    if "timestamp" in base or base == "datetime":
        return "timestamp", "TIMESTAMP"
    if base in ("binary", "blob", "bytea", "varbinary"):
        return "binary", "BINARY"
    return "string", "STRING"


def format_inceptor_typed_expr(val: Any, kind: str, cast_type: str) -> str:
    """将单格数据格式化为强类型 Inceptor SQL 表达式（含 CAST(NULL AS T) 防 UNION ALL void 错配）."""
    if val is None:
        return f"CAST(NULL AS {cast_type})"
    if kind == "string":
        return _sql_literal_str(str(val))
    if kind == "boolean":
        if isinstance(val, bool):
            return "TRUE" if val else "FALSE"
        low = str(val).strip().lower()
        if not low:
            return "CAST(NULL AS BOOLEAN)"
        if low in ("true", "t", "1", "yes", "y"):
            return "TRUE"
        if low in ("false", "f", "0", "no", "n"):
            return "FALSE"
        return f"CAST({_sql_literal_str(str(val).strip())} AS BOOLEAN)"
    if kind in ("tinyint", "smallint", "int", "bigint"):
        if isinstance(val, bool):
            return f"CAST({1 if val else 0} AS {cast_type})"
        if isinstance(val, int):
            return f"CAST({val} AS {cast_type})"
        s = str(val).strip()
        if not s:
            return f"CAST(NULL AS {cast_type})"
        if _NUM_LITERAL_RE.match(s):
            return f"CAST({s} AS {cast_type})"
        return f"CAST({_sql_literal_str(s)} AS {cast_type})"
    if kind in ("float", "double"):
        s = str(val).strip()
        if not s:
            return f"CAST(NULL AS {cast_type})"
        if _FLOAT_LITERAL_RE.match(s):
            return f"CAST({s} AS {cast_type})"
        return f"CAST({_sql_literal_str(s)} AS {cast_type})"
    if kind == "decimal":
        s = str(val).strip()
        if not s:
            return f"CAST(NULL AS {cast_type})"
        # 用字符串字面量做 CAST 保留 38 位十进制精确金融小数，严禁经过 IEEE 754 浮点舍入
        return f"CAST({_sql_literal_str(s)} AS {cast_type})"
    if kind == "date":
        s = str(val).strip()
        if not s:
            return "CAST(NULL AS DATE)"
        m = _DATE_WITH_TIME_RE.match(s)
        if m:
            s = m.group(1)
        return f"CAST({_sql_literal_str(s)} AS DATE)"
    if kind == "timestamp":
        s = str(val).strip()
        if not s:
            return "CAST(NULL AS TIMESTAMP)"
        m = _ISO_TS_RE.match(s)
        if m:
            s = m.group(1) + " " + m.group(2)
        return f"CAST({_sql_literal_str(s)} AS TIMESTAMP)"
    if kind == "binary":
        return f"CAST({_sql_literal_str(str(val))} AS BINARY)"
    return _sql_literal_str(str(val))


def format_inceptor_partition_literal(val: Any, kind: str) -> Optional[str]:
    """格式化静态 PARTITION (k = v) 常量字面量；空值/空串返回 None 以路由至动态分区."""
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    if kind in ("tinyint", "smallint", "int", "bigint") and _INT_LITERAL_RE.match(s):
        return s
    if kind == "date":
        m = _DATE_WITH_TIME_RE.match(s)
        if m:
            s = m.group(1)
    return _sql_literal_str(s)


def parse_exact_partition_equality_where(
    where_sql: str,
    partition_keys: Sequence[str],
) -> Optional[List[Tuple[str, str]]]:
    """仅当 WHERE 条件严格为全部分区键的顶层 AND 等值匹配（零额外条件）时返回 [(pk, literal_sql), ...]."""
    raw = str(where_sql or "").strip()
    pks = [str(k or "").strip() for k in (partition_keys or ()) if str(k or "").strip()]
    if not raw or not pks:
        return None
    # 拒绝括号/OR/函数/复杂子句
    if "(" in raw or ")" in raw or re.search(r"\bOR\b", raw, flags=re.IGNORECASE):
        return None
    parts = re.split(r"\bAND\b", raw, flags=re.IGNORECASE)
    if len(parts) != len(pks):
        return None
    pk_lookup = {k.lower(): k for k in pks}
    found: Dict[str, str] = {}
    for seg in parts:
        m = _EXACT_EQ_RE.match(seg)
        if not m:
            return None
        col = (m.group(1) or m.group(2) or m.group(3) or "").strip()
        col_low = col.lower()
        if col_low not in pk_lookup or col_low in found:
            return None
        if m.group(4) is not None:
            val_txt = m.group(4).replace("''", "'").replace("\\'", "'")
            found[col_low] = _sql_literal_str(val_txt)
        else:
            found[col_low] = str(m.group(5))
    if len(found) != len(pks):
        return None
    return [(pk, found[pk.lower()]) for pk in pks]


def _build_inceptor_write_plan(
    target_cols: Sequence[str],
    target_partition_keys: Sequence[str] = (),
    target_table_columns: Sequence[Dict[str, Any]] = (),
) -> Tuple[List[Tuple[Optional[int], str, str]], List[Tuple[str, int, str, str]]]:
    """构建非分区列槽位与分区键槽位：自动按目标表真实列序对齐，未映射普通列自动补 CAST(NULL AS T)."""
    part_keys: List[str] = []
    seen_pk: set[str] = set()
    for pk in target_partition_keys or ():
        clean_pk = str(pk or "").strip().strip("`").strip('"')
        if clean_pk and clean_pk.lower() not in seen_pk:
            seen_pk.add(clean_pk.lower())
            part_keys.append(clean_pk)

    incoming_idx: Dict[str, int] = {}
    for idx, col in enumerate(target_cols):
        cl = str(col or "").strip().strip("`").strip('"').lower()
        if cl and cl not in incoming_idx:
            incoming_idx[cl] = idx

    tbl_type_map: Dict[str, str] = {}
    ordered_tbl_cols: List[Tuple[str, str]] = []
    for tc in target_table_columns or ():
        if isinstance(tc, dict):
            cn = str(tc.get("column_name") or tc.get("target_column") or "").strip().strip("`").strip('"')
            dt = str(tc.get("data_type") or tc.get("target_type") or "").strip()
        else:
            cn = str(tc or "").strip().strip("`").strip('"')
            dt = ""
        if cn:
            cl = cn.lower()
            if cl not in tbl_type_map:
                tbl_type_map[cl] = dt
                ordered_tbl_cols.append((cn, dt))

    part_slots: List[Tuple[str, int, str, str]] = []
    for pk in part_keys:
        pkl = pk.lower()
        if pkl not in incoming_idx:
            raise ValueError(
                f"目标星环 Inceptor 分区表缺少分区键 [{pk}] 的字段映射，请在「映射与切片」中为该分区键绑定源列或补充派生常量"
            )
        kind, cast_type = normalize_inceptor_col_type(tbl_type_map.get(pkl, ""))
        part_slots.append((pk, incoming_idx[pkl], kind, cast_type))

    non_part_slots: List[Tuple[Optional[int], str, str]] = []
    if ordered_tbl_cols:
        matched_any = False
        for cn, dt in ordered_tbl_cols:
            cl = cn.lower()
            if cl in seen_pk:
                continue
            src_idx = incoming_idx.get(cl)
            if src_idx is not None:
                matched_any = True
            kind, cast_type = normalize_inceptor_col_type(dt)
            non_part_slots.append((src_idx, kind, cast_type))
        if not matched_any:
            non_part_slots = []

    if not non_part_slots:
        for idx, col in enumerate(target_cols):
            cl = str(col or "").strip().strip("`").strip('"').lower()
            if cl in seen_pk:
                continue
            kind, cast_type = normalize_inceptor_col_type(tbl_type_map.get(cl, ""))
            non_part_slots.append((idx, kind, cast_type))

    return non_part_slots, part_slots


def _build_select_insert_sql(
    fq_table: str,
    part_clause: str,
    select_rows: Sequence[str],
    *,
    use_dual: bool,
) -> str:
    from_suffix = " FROM system.dual" if use_dual else ""
    if len(select_rows) == 1:
        return f"INSERT INTO TABLE {fq_table}{part_clause} SELECT {select_rows[0]}{from_suffix}"
    union_body = "\nUNION ALL\n".join(f"SELECT {r}{from_suffix}" for r in select_rows)
    return f"INSERT INTO TABLE {fq_table}{part_clause} SELECT * FROM (\n{union_body}\n) `_dog_u`"


def _is_system_dual_missing_error(err: BaseException) -> bool:
    low = str(err or "").lower()
    return "dual" in low and (
        "table not found" in low
        or "does not exist" in low
        or "invalid table" in low
        or "semanticexception" in low
        or "10001" in low
    )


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

    def prepare_target_table(
        self,
        raw_conn: Any,
        *,
        schema_name: str,
        table_name: str,
        create_ddl: str,
        write_mode: str,
        delete_where_sql: str = "",
        auto_create: bool = True,
        is_resume: bool = False,
        target_partition_keys: Sequence[str] = (),
    ) -> List[str]:
        executed_sqls: List[str] = []
        fq = qualify_table(schema_name, table_name, "INCEPTOR")
        mode = str(write_mode or "append").lower()
        current_sql = ""
        try:
            if not is_resume and mode == "recreate":
                drop_sql = f"DROP TABLE IF EXISTS {fq}"
                current_sql = drop_sql
                _exec_inceptor_sql(raw_conn, drop_sql)
                executed_sqls.append(drop_sql)
                if str(create_ddl or "").strip():
                    current_sql = create_ddl
                    _exec_inceptor_sql(raw_conn, create_ddl)
                    executed_sqls.append(create_ddl)
            elif auto_create and str(create_ddl or "").strip():
                try:
                    current_sql = create_ddl
                    _exec_inceptor_sql(raw_conn, create_ddl)
                    executed_sqls.append(create_ddl)
                except Exception as exc:
                    low = str(exc).lower()
                    if "already exists" not in low and "已存在" not in low:
                        _tag_exc(exc, stage="prepare", sql=current_sql)
                        raise

            if not is_resume:
                if mode == "truncate":
                    trunc_sql = self._truncate_sql(fq)
                    current_sql = trunc_sql
                    _exec_inceptor_sql(raw_conn, trunc_sql)
                    executed_sqls.append(trunc_sql)
                elif mode == "delete_insert":
                    clean_where = str(delete_where_sql or "").strip()
                    del_sql = f"DELETE FROM {fq} WHERE {clean_where}" if clean_where else f"DELETE FROM {fq}"
                    current_sql = del_sql
                    try:
                        _exec_inceptor_sql(raw_conn, del_sql)
                        executed_sqls.append(del_sql)
                    except Exception as del_exc:
                        # 非事务单值分区表不支持行级 DELETE 时，仅在 WHERE 严格精确匹配全部分区键时等价回退为 DROP PARTITION
                        exact_part = parse_exact_partition_equality_where(clean_where, target_partition_keys)
                        if exact_part:
                            part_spec = ", ".join(f"{quote_ident(pk, 'INCEPTOR')} = {lit}" for pk, lit in exact_part)
                            drop_part_sql = f"ALTER TABLE {fq} DROP IF EXISTS PARTITION ({part_spec})"
                            current_sql = drop_part_sql
                            _exec_inceptor_sql(raw_conn, drop_part_sql)
                            executed_sqls.append(drop_part_sql)
                        else:
                            _tag_exc(del_exc, stage="prepare", sql=del_sql)
                            raise
        except BaseException as exc:
            _tag_exc(exc, stage="prepare", sql=current_sql)
            raise
        return executed_sqls

    def drop_table_if_exists(self, raw_conn: Any, schema_name: str, table_name: str) -> None:
        fq = qualify_table(schema_name, table_name, "INCEPTOR")
        try:
            _exec_inceptor_sql(raw_conn, f"DROP TABLE IF EXISTS {fq}")
        except Exception:
            pass

    def merge_staging_to_target(
        self,
        raw_conn: Any,
        *,
        schema_name: str,
        staging_table: str,
        target_table: str,
        target_cols: Sequence[str],
        key_cols: Sequence[str],
    ) -> str:
        fq_stg = qualify_table(schema_name, staging_table, "INCEPTOR")
        fq_tgt = qualify_table(schema_name, target_table, "INCEPTOR")
        keys = resolve_target_key_cols(key_cols, target_cols)
        if not keys:
            raise ValueError("主键合并模式 (STAGE_UPSERT) 必须至少指定 1 个主键列")
        key_lowers = {k.lower() for k in keys}
        non_keys = [c for c in target_cols if c.lower() not in key_lowers]
        on_clause = " AND ".join(f"t.{quote_ident(k, 'INCEPTOR')} = s.{quote_ident(k, 'INCEPTOR')}" for k in keys)
        cols_csv = ", ".join(quote_ident(c, "INCEPTOR") for c in target_cols)
        src_vals = ", ".join(f"s.{quote_ident(c, 'INCEPTOR')}" for c in target_cols)
        if non_keys:
            set_clause = ", ".join(f"t.{quote_ident(c, 'INCEPTOR')} = s.{quote_ident(c, 'INCEPTOR')}" for c in non_keys)
            sql = (
                f"MERGE INTO {fq_tgt} t USING {fq_stg} s ON ({on_clause}) "
                f"WHEN MATCHED THEN UPDATE SET {set_clause} "
                f"WHEN NOT MATCHED THEN INSERT ({cols_csv}) VALUES ({src_vals})"
            )
        else:
            sql = (
                f"MERGE INTO {fq_tgt} t USING {fq_stg} s ON ({on_clause}) "
                f"WHEN NOT MATCHED THEN INSERT ({cols_csv}) VALUES ({src_vals})"
            )
        try:
            _exec_inceptor_sql(raw_conn, sql)
        except BaseException as exc:
            _tag_exc(exc, stage="merge", sql=sql)
            raise
        return sql

    def execute_in_db_pushdown(
        self,
        raw_conn: Any,
        *,
        src_schema: str,
        src_table: str,
        tgt_schema: str,
        tgt_table: str,
        select_exprs: Sequence[str],
        target_cols: Sequence[str],
        predicate_sql: str = "",
        target_partition_keys: Sequence[str] = (),
        target_table_columns: Sequence[Dict[str, Any]] = (),
    ) -> Tuple[int, str]:
        """Tier 0：同实例星环 Inceptor 服务端直传（支持单值分区表动态分区写入 + 无 cursor 适配）."""
        fq_src = qualify_table(src_schema, src_table, "INCEPTOR")
        fq_tgt = qualify_table(tgt_schema, tgt_table, "INCEPTOR")
        where = f" WHERE {predicate_sql}" if str(predicate_sql or "").strip() else ""

        non_part_slots, part_slots = _build_inceptor_write_plan(
            target_cols,
            target_partition_keys=target_partition_keys,
            target_table_columns=target_table_columns,
        )
        proj_exprs: List[str] = []
        for src_idx, _kind, cast_type in non_part_slots:
            if src_idx is not None and src_idx < len(select_exprs):
                proj_exprs.append(str(select_exprs[src_idx]))
            else:
                proj_exprs.append(f"CAST(NULL AS {cast_type})")

        if part_slots:
            _enable_dynamic_partition(raw_conn)
            for _pk, src_idx, _kind, _cast_type in part_slots:
                proj_exprs.append(str(select_exprs[src_idx]))
            part_cols_sql = ", ".join(quote_ident(pk, "INCEPTOR") for pk, _, _, _ in part_slots)
            sel_csv = ", ".join(proj_exprs)
            sql = f"INSERT INTO TABLE {fq_tgt} PARTITION ({part_cols_sql}) SELECT {sel_csv} FROM {fq_src}{where}"
        else:
            sel_csv = ", ".join(proj_exprs)
            sql = f"INSERT INTO TABLE {fq_tgt} SELECT {sel_csv} FROM {fq_src}{where}"

        try:
            _exec_inceptor_sql(raw_conn, sql)
            rc = _query_inceptor_scalar_int(raw_conn, f"SELECT COUNT(*) FROM {fq_src}{where}")
            return rc, sql
        except BaseException as exc:
            _tag_exc(exc, stage="write", sql=sql)
            raise

    def write_batch(
        self,
        raw_conn: Any,
        schema_name: str,
        table_name: str,
        target_cols: Sequence[str],
        rows: Sequence[Sequence[Any]],
        *,
        profile: Any = None,
        target_partition_keys: Sequence[str] = (),
        target_table_columns: Sequence[Dict[str, Any]] = (),
    ) -> int:
        if not rows or not target_cols:
            return 0
        fq = qualify_table(schema_name, table_name, "INCEPTOR")
        non_part_slots, part_slots = _build_inceptor_write_plan(
            target_cols,
            target_partition_keys=target_partition_keys,
            target_table_columns=target_table_columns,
        )
        if not non_part_slots:
            raise ValueError("目标星环 Inceptor 表缺少有效的非分区业务列映射")

        prof_db_type = str(getattr(profile, "db_type", "") or "INCEPTOR").strip().upper()
        use_dual = (prof_db_type != "HIVE") and (not bool(getattr(raw_conn, "_dm_no_system_dual", False)))

        # key = None 表示含空分区键（走动态分区）或非分区表；key = tuple(part_lit_sql...) 表示静态分区组
        buffers: Dict[Optional[Tuple[str, ...]], Tuple[List[str], int]] = {}

        def _flush_group(group_key: Optional[Tuple[str, ...]], select_rows: List[str]) -> None:
            nonlocal use_dual
            if not select_rows:
                return
            if part_slots and group_key is not None:
                part_pairs = ", ".join(
                    f"{quote_ident(pk, 'INCEPTOR')} = {lit}"
                    for (pk, _, _, _), lit in zip(part_slots, group_key)
                )
                part_clause = f" PARTITION ({part_pairs})"
            elif part_slots and group_key is None:
                _enable_dynamic_partition(raw_conn)
                part_cols_sql = ", ".join(quote_ident(pk, "INCEPTOR") for pk, _, _, _ in part_slots)
                part_clause = f" PARTITION ({part_cols_sql})"
            else:
                part_clause = ""

            sql = _build_select_insert_sql(fq, part_clause, select_rows, use_dual=use_dual)
            try:
                _exec_inceptor_sql(raw_conn, sql)
            except BaseException as exc:
                if use_dual and _is_system_dual_missing_error(exc):
                    use_dual = False
                    try:
                        setattr(raw_conn, "_dm_no_system_dual", True)
                    except Exception:
                        pass
                    fallback_sql = _build_select_insert_sql(fq, part_clause, select_rows, use_dual=False)
                    try:
                        _exec_inceptor_sql(raw_conn, fallback_sql)
                        return
                    except BaseException as fb_exc:
                        _tag_exc(fb_exc, stage="write", sql=fallback_sql[:3500])
                        raise
                _tag_exc(exc, stage="write", sql=sql[:3500])
                raise

        for row in rows:
            part_key_tuple: Optional[Tuple[str, ...]] = None
            is_dynamic_row = False
            if part_slots:
                lits: List[str] = []
                for _pk, src_idx, kind, _cast_type in part_slots:
                    raw_pv = row[src_idx] if src_idx < len(row) else None
                    lit = format_inceptor_partition_literal(raw_pv, kind)
                    if lit is None:
                        is_dynamic_row = True
                        break
                    lits.append(lit)
                if not is_dynamic_row:
                    part_key_tuple = tuple(lits)

            exprs: List[str] = []
            col_out_idx = 0
            for src_idx, kind, cast_type in non_part_slots:
                raw_v = row[src_idx] if (src_idx is not None and src_idx < len(row)) else None
                exprs.append(f"{format_inceptor_typed_expr(raw_v, kind, cast_type)} AS `c{col_out_idx}`")
                col_out_idx += 1
            if part_slots and is_dynamic_row:
                for _pk, src_idx, kind, cast_type in part_slots:
                    raw_pv = row[src_idx] if src_idx < len(row) else None
                    exprs.append(f"{format_inceptor_typed_expr(raw_pv, kind, cast_type)} AS `c{col_out_idx}`")
                    col_out_idx += 1

            row_sql = ", ".join(exprs)
            if part_key_tuple not in buffers and len(buffers) >= MAX_OPEN_PART_BUFFERS:
                largest_k = max(buffers.keys(), key=lambda k: buffers[k][1])
                old_rows, _ = buffers.pop(largest_k)
                _flush_group(largest_k, old_rows)

            buf_rows, buf_bytes = buffers.get(part_key_tuple, ([], 0))
            buf_rows.append(row_sql)
            buf_bytes += len(row_sql) + 32
            if len(buf_rows) >= MAX_INCEPTOR_UNION_ROWS or buf_bytes >= MAX_INCEPTOR_SQL_BYTES:
                buffers.pop(part_key_tuple, None)
                _flush_group(part_key_tuple, buf_rows)
            else:
                buffers[part_key_tuple] = (buf_rows, buf_bytes)

        for gk, (buf_rows, _) in list(buffers.items()):
            _flush_group(gk, buf_rows)

        return len(rows)
