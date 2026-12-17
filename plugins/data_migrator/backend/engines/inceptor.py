"""星环 Inceptor / ArgoDB / Hive 协议适配器：真分页流式 FetchResults + NULL 位图解码 + Stargate/Holodesk/ORC 分区与非事务全容错批量写入 (engines/inceptor.py)."""

from __future__ import annotations

import datetime
import decimal
import math
import re
import struct
import threading
import time
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from ..type_mapper import qualify_table, quote_ident
from .base import BaseProtocolAdapter, CancelToken, JobAbortedError, _tag_exc, resolve_target_key_cols

MAX_INCEPTOR_UNION_ROWS = 100
MAX_INCEPTOR_SQL_BYTES = 384 * 1024
MAX_INCEPTOR_EXPR_BUDGET = 3000
MAX_OPEN_PART_BUFFERS = 64
_LOCK_RETRY_BACKOFFS = (0.3, 0.8, 1.5)

_INT_LITERAL_RE = re.compile(r"^-?\d+$")
_WHOLE_DEC_RE = re.compile(r"^(-?\d+)\.0+$")
_NUM_LITERAL_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_FLOAT_LITERAL_RE = re.compile(r"^-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?$")
_SCI_NUM_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?[eE][+-]?\d+$")
_DATE_PREFIX_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[ T]\d{1,2}:\d{2}.*)?$")
_COMPACT_YMD_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
_TS_MAIN_RE = re.compile(
    r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[ T](\d{1,2}:\d{2}(?::\d{2})?)(?:\.(\d+))?)?(?:\s*(?:[zZ]|[+-]\d{2}(?::?\d{2})?))?$"
)
_PG_HEX_BYTEA_RE = re.compile(r"^\\x([0-9a-fA-F]*)$")
_DECIMAL_PARAM_RE = re.compile(r"\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\)")
_CRUD_DYN_CODE_RE = re.compile(r"\b113(?:3[5-9]|[4-8]\d|9[0-7])\b")
_EXACT_EQ_RE = re.compile(
    r"^\s*(?:`([^`]+)`|\"([^\"]+)\"|([A-Za-z_][A-Za-z0-9_$]*))\s*=\s*"
    r"(?:"
    r"(?:DATE|TIMESTAMP)\s*'((?:''|\\'|[^'])*)'"
    r"|CAST\s*\(\s*'((?:''|\\'|[^'])*)'\s+AS\s+(?:DATE|TIMESTAMP|STRING|VARCHAR(?:\s*\(\s*\d+\s*\))?|CHAR(?:\s*\(\s*\d+\s*\))?)\s*\)"
    r"|'((?:''|\\'|[^'])*)'"
    r"|(-?\d+)"
    r")\s*$",
    re.IGNORECASE,
)


class InceptorTableWriteState:
    """单表多并发写入共享状态：串行化分区创建、缓存已确认分区、跨线程透传 Stargate 预建/动态分区模式."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.ensured_partitions: set[str] = set()
        self.stargate_precreate: bool = False
        self.prefer_dynamic_partition: bool = False


def _get_or_init_table_state(raw_conn: Any, table_state: Optional[InceptorTableWriteState]) -> InceptorTableWriteState:
    if table_state is not None:
        return table_state
    existing = getattr(raw_conn, "_dm_inceptor_table_state", None)
    if isinstance(existing, InceptorTableWriteState):
        return existing
    st = InceptorTableWriteState()
    try:
        setattr(raw_conn, "_dm_inceptor_table_state", st)
    except Exception:
        pass
    return st


def _calc_adaptive_max_rows(col_count: int) -> int:
    """按目标列宽自适应收窄单条 UNION ALL 行数，防止 100+ 宽表触发 ANTLR 栈溢出或 Janino 64KB 字节码超限."""
    eff_cols = max(1, int(col_count or 1))
    return min(MAX_INCEPTOR_UNION_ROWS, max(10, MAX_INCEPTOR_EXPR_BUDGET // eff_cols))


def _sql_literal_str(val: str) -> str:
    s = (
        val.replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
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


def _expand_decimal_str(val: Any) -> Optional[str]:
    """将 Decimal / 科学计数法字符串精确展开为纯十进制字面量（零浮点舍入），NaN/Inf/空串返回 None."""
    if val is None:
        return None
    if isinstance(val, bool):
        return "1" if val else "0"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, decimal.Decimal):
        if not val.is_finite():
            return None
        return format(val, "f")
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            return None
        try:
            return format(decimal.Decimal(str(val)), "f")
        except Exception:
            return str(val)
    s = str(val).strip()
    if not s:
        return None
    low = s.lower()
    if low in ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
        return None
    if _SCI_NUM_RE.match(s):
        try:
            d = decimal.Decimal(s)
            if not d.is_finite():
                return None
            return format(d, "f")
        except Exception:
            return s
    return s


def _normalize_inceptor_date_str(val: Any) -> str:
    """将日期/日期时间/斜杠/8位紧凑日期统一规整为 Hive/Inceptor 严格认可的 YYYY-MM-DD."""
    if isinstance(val, datetime.datetime):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, datetime.date):
        return val.strftime("%Y-%m-%d")
    s = str(val or "").strip()
    if not s:
        return ""
    m = _DATE_PREFIX_RE.match(s)
    if m:
        yr, mo, dy = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= dy <= 31:
            return f"{yr:04d}-{mo:02d}-{dy:02d}"
    m2 = _COMPACT_YMD_RE.match(s)
    if m2:
        yr, mo, dy = int(m2.group(1)), int(m2.group(2)), int(m2.group(3))
        if 1 <= mo <= 12 and 1 <= dy <= 31:
            return f"{yr:04d}-{mo:02d}-{dy:02d}"
    return s


def _normalize_inceptor_timestamp_str(val: Any) -> str:
    """将带时区 TIMESTAMPTZ / ISO-T / 斜杠日期 / 纯日期规整为 Inceptor TIMESTAMP 严格格式 YYYY-MM-DD HH:MM:SS[.fffffffff]."""
    if isinstance(val, datetime.datetime):
        if val.microsecond:
            return val.strftime("%Y-%m-%d %H:%M:%S.%f")
        return val.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(val, datetime.date):
        return val.strftime("%Y-%m-%d 00:00:00")
    s = str(val or "").strip()
    if not s:
        return ""
    m = _TS_MAIN_RE.match(s)
    if m:
        yr, mo, dy = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= dy <= 31:
            date_part = f"{yr:04d}-{mo:02d}-{dy:02d}"
            time_raw = m.group(4)
            frac_raw = m.group(5)
            if not time_raw:
                return f"{date_part} 00:00:00"
            t_parts = time_raw.split(":")
            hh = int(t_parts[0])
            mm = int(t_parts[1]) if len(t_parts) > 1 else 0
            ss = int(t_parts[2]) if len(t_parts) > 2 else 0
            base_ts = f"{date_part} {hh:02d}:{mm:02d}:{ss:02d}"
            if frac_raw:
                return f"{base_ts}.{frac_raw[:9]}"
            return base_ts
    m2 = _COMPACT_YMD_RE.match(s)
    if m2:
        yr, mo, dy = int(m2.group(1)), int(m2.group(2)), int(m2.group(3))
        if 1 <= mo <= 12 and 1 <= dy <= 31:
            return f"{yr:04d}-{mo:02d}-{dy:02d} 00:00:00"
    return s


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
    """开启完整 Hive + 星环 Stargate 动态分区与动态分区上限配置（每连接仅执行一次）."""
    if getattr(raw_conn, "_dm_dyn_part_enabled", False):
        return
    for stmt in (
        "SET hive.exec.dynamic.partition=true",
        "SET hive.exec.dynamic.partition.mode=nonstrict",
        "SET stargate.dynamic.partition.enabled=true",
        "SET hive.exec.max.dynamic.partitions=100000",
        "SET hive.exec.max.dynamic.partitions.pernode=10000",
    ):
        try:
            _exec_inceptor_sql(raw_conn, stmt)
        except Exception:
            pass
    try:
        setattr(raw_conn, "_dm_dyn_part_enabled", True)
    except Exception:
        pass


def _enable_crud_dynamic_partition(raw_conn: Any) -> None:
    """按需开启星环 CRUD 单值分区动态写入开关，并锁定当前会话仅发纯动态分区语句防止与静态分区冲突."""
    if getattr(raw_conn, "_dm_crud_dyn_enabled", False):
        return
    try:
        _exec_inceptor_sql(raw_conn, "SET hive.crud.dynamic.partition=true")
    except Exception:
        pass
    try:
        setattr(raw_conn, "_dm_crud_dyn_enabled", True)
        setattr(raw_conn, "_dm_force_dyn_part", True)
    except Exception:
        pass


def _disable_var_substitute_if_needed(raw_conn: Any, sql: str) -> None:
    """仅当写入数据中真实出现 `${` 占位符时按需关闭 Hive 变量替换，避免破坏正常业务文本或触发解析报错."""
    if "${" not in sql or getattr(raw_conn, "_dm_no_var_sub", False):
        return
    try:
        _exec_inceptor_sql(raw_conn, "SET hive.variable.substitute=false")
    except Exception:
        pass
    try:
        setattr(raw_conn, "_dm_no_var_sub", True)
    except Exception:
        pass


def _is_system_dual_missing_error(err: BaseException) -> bool:
    low = str(err or "").lower()
    return "dual" in low and (
        "table not found" in low
        or "does not exist" in low
        or "invalid table" in low
        or "semanticexception" in low
        or "10001" in low
    )


def _is_nonexist_static_partition_error(err: BaseException) -> bool:
    """识别星环 Stargate/Holodesk Code=20014（含官方拼写 partiton）及静态分区不存在异常."""
    low = str(err or "").lower()
    return (
        "20014" in low
        or "stargate_nonexist_static_partition" in low
        or "nonexist_static_partition" in low
        or "non-existence partit" in low
        or "non-existent partit" in low
        or "doesn't support insert into a non-existence" in low
        or "partition does not exist" in low
        or "partition not found" in low
        or "partition is not found" in low
        or "no such partition" in low
    )


def _is_already_exists_error(err: BaseException) -> bool:
    low = str(err or "").lower()
    return (
        "already exists" in low
        or "alreadyexistsexception" in low
        or "duplicate partition" in low
        or "已存在" in low
    )


def _is_if_not_exists_syntax_error(err: BaseException) -> bool:
    low = str(err or "").lower()
    return (
        "parseexception" in low
        or "cannot recognize input" in low
        or "mismatched input" in low
        or "no viable alternative" in low
        or "syntax error" in low
    )


def _is_crud_dynamic_partition_error(err: BaseException) -> bool:
    low = str(err or "").lower()
    if "hive.crud.dynamic.partition" in low or "crud.dynamic.partition" in low or "crud dynamic partition" in low:
        return True
    if _CRUD_DYN_CODE_RE.search(low) and ("partition" in low or "crud" in low):
        return True
    return False


def _is_transaction_type_error(err: BaseException) -> bool:
    low = str(err or "").lower()
    return "transaction.type" in low or "20132" in low


def _is_bucketing_enforce_error(err: BaseException) -> bool:
    low = str(err or "").lower()
    return "hive.enforce.bucketing" in low or "hive.enforce.sorting" in low or (
        "bucket" in low and ("enforce" in low or "clustered" in low)
    )


def _is_transient_lock_error(err: BaseException) -> bool:
    low = str(err or "").lower()
    return (
        "lockexception" in low
        or "unable to acquire lock" in low
        or "failed to acquire lock" in low
        or "lock timeout" in low
        or "lock wait" in low
        or "bulk_transaction" in low
        or "transaction conflict" in low
        or "concurrent modification" in low
        or "deadlock" in low
        or "try again" in low
        or "resource temporarily unavailable" in low
    )


def _is_batch_too_large_error(err: BaseException) -> bool:
    low = str(err or "").lower()
    return (
        "stackoverflowerror" in low
        or "method code too large" in low
        or "constant pool" in low
        or "janino" in low
        or "internalcompilerexception" in low
        or "codegenerator" in low
        or "statement too large" in low
        or "query too large" in low
        or "sql too large" in low
        or "packet too large" in low
        or "gc overhead" in low
        or "outofmemory" in low
    )


def _exec_with_lock_retry(
    raw_conn: Any,
    sql: str,
    *,
    cancel_token: Optional[CancelToken] = None,
) -> None:
    """对瞬态锁冲突（Shiva/Holodesk bulk_transaction / ZooKeeper LockManager）执行有界指数退避重试."""
    attempt = 0
    while True:
        try:
            _exec_inceptor_sql(raw_conn, sql)
            return
        except BaseException as exc:
            if attempt < len(_LOCK_RETRY_BACKOFFS) and _is_transient_lock_error(exc):
                if cancel_token is not None and cancel_token.abort_requested:
                    raise JobAbortedError("任务已强行中止") from exc
                wait_s = _LOCK_RETRY_BACKOFFS[attempt]
                attempt += 1
                deadline = time.monotonic() + wait_s
                while time.monotonic() < deadline:
                    if cancel_token is not None and cancel_token.abort_requested:
                        raise JobAbortedError("任务已强行中止") from exc
                    time.sleep(min(0.05, max(0.01, deadline - time.monotonic())))
                continue
            raise


def _ensure_static_partition(
    raw_conn: Any,
    fq: str,
    part_pairs: str,
    state: InceptorTableWriteState,
    *,
    force: bool = False,
    cancel_token: Optional[CancelToken] = None,
) -> Tuple[bool, str]:
    """跨并发写线程串行幂等创建目标静态分区，兼容老版本不支持 IF NOT EXISTS 及并发 AlreadyExists."""
    cache_key = f"{fq.lower()}|{part_pairs}"
    with state.lock:
        if not force and cache_key in state.ensured_partitions:
            return True, ""
        add_sql = f"ALTER TABLE {fq} ADD IF NOT EXISTS PARTITION ({part_pairs})"
        try:
            _exec_with_lock_retry(raw_conn, add_sql, cancel_token=cancel_token)
            state.ensured_partitions.add(cache_key)
            return True, ""
        except JobAbortedError:
            raise
        except Exception as exc:
            if _is_already_exists_error(exc):
                state.ensured_partitions.add(cache_key)
                return True, ""
            if _is_if_not_exists_syntax_error(exc):
                plain_add_sql = f"ALTER TABLE {fq} ADD PARTITION ({part_pairs})"
                try:
                    _exec_with_lock_retry(raw_conn, plain_add_sql, cancel_token=cancel_token)
                    state.ensured_partitions.add(cache_key)
                    return True, ""
                except JobAbortedError:
                    raise
                except Exception as exc2:
                    if _is_already_exists_error(exc2):
                        state.ensured_partitions.add(cache_key)
                        return True, ""
                    return False, str(exc2)
            return False, str(exc)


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
        s = _expand_decimal_str(val)
        if not s:
            return f"CAST(NULL AS {cast_type})"
        mw = _WHOLE_DEC_RE.match(s)
        if mw:
            s = mw.group(1)
        if _NUM_LITERAL_RE.match(s):
            return f"CAST({s} AS {cast_type})"
        return f"CAST({_sql_literal_str(s)} AS {cast_type})"
    if kind in ("float", "double"):
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            return f"CAST(NULL AS {cast_type})"
        s = str(val).strip()
        if not s or s.lower() in ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
            return f"CAST(NULL AS {cast_type})"
        if _FLOAT_LITERAL_RE.match(s):
            return f"CAST({s} AS {cast_type})"
        return f"CAST({_sql_literal_str(s)} AS {cast_type})"
    if kind == "decimal":
        s = _expand_decimal_str(val)
        if not s:
            return f"CAST(NULL AS {cast_type})"
        # 用纯十进制字符串做 CAST 保留 38 位精确金融小数（已消除 0E-8 等科学计数法，严禁 IEEE 754 浮点舍入）
        return f"CAST({_sql_literal_str(s)} AS {cast_type})"
    if kind == "date":
        s = _normalize_inceptor_date_str(val)
        if not s:
            return "CAST(NULL AS DATE)"
        return f"CAST({_sql_literal_str(s)} AS DATE)"
    if kind == "timestamp":
        s = _normalize_inceptor_timestamp_str(val)
        if not s:
            return "CAST(NULL AS TIMESTAMP)"
        return f"CAST({_sql_literal_str(s)} AS TIMESTAMP)"
    if kind == "binary":
        if isinstance(val, (bytes, bytearray, memoryview)):
            raw_b = bytes(val)
            if not raw_b:
                return "CAST('' AS BINARY)"
            return f"UNHEX('{raw_b.hex()}')"
        s = str(val)
        mh = _PG_HEX_BYTEA_RE.match(s)
        if mh:
            hx = mh.group(1)
            return f"UNHEX('{hx}')" if hx else "CAST('' AS BINARY)"
        return f"CAST({_sql_literal_str(s)} AS BINARY)"
    return _sql_literal_str(str(val))


def format_inceptor_partition_literal(val: Any, kind: str) -> Optional[str]:
    """格式化静态 PARTITION (k = v) 常量字面量；空值/空串返回 None 以路由至动态分区."""
    if val is None:
        return None
    if kind == "date":
        norm_d = _normalize_inceptor_date_str(val)
        return _sql_literal_str(norm_d) if norm_d else None
    if kind == "timestamp":
        norm_ts = _normalize_inceptor_timestamp_str(val)
        return _sql_literal_str(norm_ts) if norm_ts else None
    if kind == "boolean":
        if isinstance(val, bool):
            return "true" if val else "false"
        low = str(val).strip().lower()
        if not low:
            return None
        if low in ("true", "t", "1", "yes", "y"):
            return "true"
        if low in ("false", "f", "0", "no", "n"):
            return "false"
        return _sql_literal_str(str(val).strip())
    if kind in ("tinyint", "smallint", "int", "bigint"):
        s = _expand_decimal_str(val)
        if not s:
            return None
        mw = _WHOLE_DEC_RE.match(s)
        if mw:
            s = mw.group(1)
        if _INT_LITERAL_RE.match(s):
            return s
        return _sql_literal_str(s)
    s = str(val).strip()
    if not s:
        return None
    return _sql_literal_str(s)


def _split_top_level_and(raw: str) -> List[str]:
    """按单引号外的顶层 AND 拆分谓词，避免误拆字符串常量内部的 AND."""
    parts: List[str] = []
    cur: List[str] = []
    in_sq = False
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "'":
            if in_sq and i + 1 < n and raw[i + 1] == "'":
                cur.append("''")
                i += 2
                continue
            if in_sq and cur and cur[-1] == "\\":
                cur.append(ch)
                i += 1
                continue
            in_sq = not in_sq
            cur.append(ch)
            i += 1
            continue
        if not in_sq and i + 3 <= n and raw[i : i + 3].upper() == "AND":
            prev_ws = i == 0 or raw[i - 1].isspace()
            next_ws = i + 3 == n or raw[i + 3].isspace()
            if prev_ws and next_ws:
                seg = "".join(cur).strip()
                if seg:
                    parts.append(seg)
                cur = []
                i += 3
                continue
        cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def parse_exact_partition_equality_where(
    where_sql: str,
    partition_keys: Sequence[str],
) -> Optional[List[Tuple[str, str]]]:
    """仅当 WHERE 条件严格为全部分区键的顶层 AND 等值匹配（支持字面量、DATE '...'、CAST('...' AS DATE)）时返回 [(pk, literal_sql), ...]."""
    raw = str(where_sql or "").strip()
    pks = [str(k or "").strip() for k in (partition_keys or ()) if str(k or "").strip()]
    if not raw or not pks:
        return None
    parts = _split_top_level_and(raw)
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
        str_val = m.group(4) if m.group(4) is not None else (
            m.group(5) if m.group(5) is not None else m.group(6)
        )
        if str_val is not None:
            val_txt = str_val.replace("''", "'").replace("\\'", "'")
            found[col_low] = _sql_literal_str(val_txt)
        else:
            found[col_low] = str(m.group(7))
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
                    if not _is_already_exists_error(exc):
                        _tag_exc(exc, stage="prepare", sql=current_sql)
                        raise

            if not is_resume:
                if mode == "truncate":
                    trunc_sql = self._truncate_sql(fq)
                    current_sql = trunc_sql
                    try:
                        _exec_with_lock_retry(raw_conn, trunc_sql)
                        executed_sqls.append(trunc_sql)
                    except Exception as trunc_exc:
                        low_t = str(trunc_exc).lower()
                        # 外部表禁止 TRUNCATE，无需盲试 DELETE；若事务表不支持 TRUNCATE 则尝试等价 DELETE FROM
                        if "non-managed" not in low_t and "external" not in low_t:
                            del_all_sql = f"DELETE FROM {fq}"
                            try:
                                _exec_with_lock_retry(raw_conn, del_all_sql)
                                executed_sqls.append(del_all_sql)
                            except Exception as d_exc:
                                if _is_transaction_type_error(d_exc):
                                    try:
                                        _exec_inceptor_sql(raw_conn, "SET transaction.type=inceptor")
                                        _exec_with_lock_retry(raw_conn, del_all_sql)
                                        executed_sqls.append(del_all_sql)
                                    except Exception:
                                        _tag_exc(trunc_exc, stage="prepare", sql=trunc_sql)
                                        raise trunc_exc
                                else:
                                    _tag_exc(trunc_exc, stage="prepare", sql=trunc_sql)
                                    raise trunc_exc
                        else:
                            _tag_exc(trunc_exc, stage="prepare", sql=trunc_sql)
                            raise
                elif mode == "delete_insert":
                    clean_where = str(delete_where_sql or "").strip()
                    del_sql = f"DELETE FROM {fq} WHERE {clean_where}" if clean_where else f"DELETE FROM {fq}"
                    current_sql = del_sql
                    try:
                        _exec_with_lock_retry(raw_conn, del_sql)
                        executed_sqls.append(del_sql)
                    except Exception as del_exc:
                        if _is_transaction_type_error(del_exc):
                            try:
                                _exec_inceptor_sql(raw_conn, "SET transaction.type=inceptor")
                                setattr(raw_conn, "_dm_txn_type_set", True)
                                _exec_with_lock_retry(raw_conn, del_sql)
                                executed_sqls.append(del_sql)
                                del_exc = None  # type: ignore[assignment]
                            except Exception as retry_exc:
                                del_exc = retry_exc
                        if del_exc is not None:
                            # 1) 无 WHERE 的整表 DELETE 在非事务表失败时，等价回退 TRUNCATE TABLE
                            if not clean_where:
                                trunc_sql = self._truncate_sql(fq)
                                current_sql = trunc_sql
                                try:
                                    _exec_with_lock_retry(raw_conn, trunc_sql)
                                    executed_sqls.append(trunc_sql)
                                    del_exc = None  # type: ignore[assignment]
                                except Exception:
                                    _tag_exc(del_exc, stage="prepare", sql=del_sql)
                                    raise del_exc
                        if del_exc is not None:
                            # 2) 非事务单值分区表不支持行级 DELETE 时，仅在 WHERE 严格精确匹配全部分区键时等价回退 DROP PARTITION
                            exact_part = parse_exact_partition_equality_where(clean_where, target_partition_keys)
                            if exact_part:
                                part_spec = ", ".join(f"{quote_ident(pk, 'INCEPTOR')} = {lit}" for pk, lit in exact_part)
                                drop_part_sql = f"ALTER TABLE {fq} DROP IF EXISTS PARTITION ({part_spec})"
                                current_sql = drop_part_sql
                                try:
                                    _exec_with_lock_retry(raw_conn, drop_part_sql)
                                    executed_sqls.append(drop_part_sql)
                                except Exception as dp_exc:
                                    low_dp = str(dp_exc).lower()
                                    if _is_nonexist_static_partition_error(dp_exc) or (
                                        "table" not in low_dp
                                        and ("not found" in low_dp or "does not exist" in low_dp or "non-exist" in low_dp)
                                    ):
                                        executed_sqls.append(drop_part_sql)
                                    elif _is_if_not_exists_syntax_error(dp_exc):
                                        plain_drop_sql = f"ALTER TABLE {fq} DROP PARTITION ({part_spec})"
                                        current_sql = plain_drop_sql
                                        try:
                                            _exec_with_lock_retry(raw_conn, plain_drop_sql)
                                            executed_sqls.append(plain_drop_sql)
                                        except Exception as dp2_exc:
                                            low_dp2 = str(dp2_exc).lower()
                                            if _is_nonexist_static_partition_error(dp2_exc) or (
                                                "table" not in low_dp2
                                                and ("not found" in low_dp2 or "does not exist" in low_dp2 or "non-exist" in low_dp2)
                                            ):
                                                executed_sqls.append(plain_drop_sql)
                                            else:
                                                _tag_exc(dp2_exc, stage="prepare", sql=plain_drop_sql)
                                                raise
                                    else:
                                        _tag_exc(dp_exc, stage="prepare", sql=drop_part_sql)
                                        raise
                            else:
                                _tag_exc(del_exc, stage="prepare", sql=del_sql)
                                raise del_exc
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
            try:
                _exec_with_lock_retry(raw_conn, sql)
            except Exception as exc:
                if _is_transaction_type_error(exc) and not getattr(raw_conn, "_dm_txn_type_set", False):
                    _exec_inceptor_sql(raw_conn, "SET transaction.type=inceptor")
                    try:
                        setattr(raw_conn, "_dm_txn_type_set", True)
                    except Exception:
                        pass
                    _exec_with_lock_retry(raw_conn, sql)
                else:
                    raise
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
        """Tier 0：同实例星环 Inceptor 服务端直传（支持单值分区表 Stargate/CRUD 动态分区写入 + 瞬态锁重试 + 无 cursor 适配）."""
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
            try:
                _exec_with_lock_retry(raw_conn, sql)
            except Exception as exc:
                retried = False
                if part_slots and _is_crud_dynamic_partition_error(exc) and not getattr(raw_conn, "_dm_crud_dyn_enabled", False):
                    _enable_crud_dynamic_partition(raw_conn)
                    _exec_with_lock_retry(raw_conn, sql)
                    retried = True
                elif _is_transaction_type_error(exc) and not getattr(raw_conn, "_dm_txn_type_set", False):
                    _exec_inceptor_sql(raw_conn, "SET transaction.type=inceptor")
                    try:
                        setattr(raw_conn, "_dm_txn_type_set", True)
                    except Exception:
                        pass
                    _exec_with_lock_retry(raw_conn, sql)
                    retried = True
                elif _is_bucketing_enforce_error(exc) and not getattr(raw_conn, "_dm_bucket_enforced", False):
                    for s_stmt in ("SET hive.enforce.bucketing=true", "SET hive.enforce.sorting=true"):
                        try:
                            _exec_inceptor_sql(raw_conn, s_stmt)
                        except Exception:
                            pass
                    try:
                        setattr(raw_conn, "_dm_bucket_enforced", True)
                    except Exception:
                        pass
                    _exec_with_lock_retry(raw_conn, sql)
                    retried = True
                if not retried:
                    raise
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
        table_state: Optional[InceptorTableWriteState] = None,
        cancel_token: Optional[CancelToken] = None,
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
        use_dual_ref = [(prof_db_type != "HIVE") and (not bool(getattr(raw_conn, "_dm_no_system_dual", False)))]
        state = _get_or_init_table_state(raw_conn, table_state)
        eff_max_rows = _calc_adaptive_max_rows(len(non_part_slots) + len(part_slots))
        dyn_part_cols_sql = ", ".join(quote_ident(pk, "INCEPTOR") for pk, _, _, _ in part_slots) if part_slots else ""

        def _exec_select_batch(part_clause: str, select_rows: Sequence[str], *, is_dynamic: bool) -> None:
            if not select_rows:
                return
            sql = _build_select_insert_sql(fq, part_clause, select_rows, use_dual=use_dual_ref[0])
            _disable_var_substitute_if_needed(raw_conn, sql)
            try:
                _exec_with_lock_retry(raw_conn, sql, cancel_token=cancel_token)
                return
            except JobAbortedError:
                raise
            except BaseException as exc:
                # 1) 纯 Apache Hive 无 system.dual -> 自动永久降级无 FROM SELECT
                if use_dual_ref[0] and _is_system_dual_missing_error(exc):
                    use_dual_ref[0] = False
                    try:
                        setattr(raw_conn, "_dm_no_system_dual", True)
                    except Exception:
                        pass
                    _exec_select_batch(part_clause, select_rows, is_dynamic=is_dynamic)
                    return
                # 2) 会话需显式声明 transaction.type=inceptor (Error 20132)
                if _is_transaction_type_error(exc) and not getattr(raw_conn, "_dm_txn_type_set", False):
                    try:
                        _exec_inceptor_sql(raw_conn, "SET transaction.type=inceptor")
                    except Exception:
                        pass
                    try:
                        setattr(raw_conn, "_dm_txn_type_set", True)
                    except Exception:
                        pass
                    _exec_select_batch(part_clause, select_rows, is_dynamic=is_dynamic)
                    return
                # 3) 分桶/排序表强制参数
                if _is_bucketing_enforce_error(exc) and not getattr(raw_conn, "_dm_bucket_enforced", False):
                    for s_stmt in ("SET hive.enforce.bucketing=true", "SET hive.enforce.sorting=true"):
                        try:
                            _exec_inceptor_sql(raw_conn, s_stmt)
                        except Exception:
                            pass
                    try:
                        setattr(raw_conn, "_dm_bucket_enforced", True)
                    except Exception:
                        pass
                    _exec_select_batch(part_clause, select_rows, is_dynamic=is_dynamic)
                    return
                # 4) CRUD 单值分区动态写入开关 (Code 11335..11397 / hive.crud.dynamic.partition)
                if is_dynamic and _is_crud_dynamic_partition_error(exc) and not getattr(raw_conn, "_dm_crud_dyn_enabled", False):
                    _enable_crud_dynamic_partition(raw_conn)
                    _exec_select_batch(part_clause, select_rows, is_dynamic=True)
                    return
                # 5) 宽表/大批量触发 ANTLR 栈溢出或 Janino 64KB 字节码超限 -> 二分拆批自动自愈
                if len(select_rows) > 1 and _is_batch_too_large_error(exc):
                    mid = len(select_rows) // 2
                    _exec_select_batch(part_clause, select_rows[:mid], is_dynamic=is_dynamic)
                    _exec_select_batch(part_clause, select_rows[mid:], is_dynamic=is_dynamic)
                    return
                _tag_exc(exc, stage="write", sql=sql[:3500])
                raise

        def _flush_dynamic_rows(dyn_rows: Sequence[str]) -> None:
            _enable_dynamic_partition(raw_conn)
            _exec_select_batch(f" PARTITION ({dyn_part_cols_sql})", dyn_rows, is_dynamic=True)

        # key = None 表示非分区表或动态分区行；key = tuple(part_lit_sql...) 表示静态分区组
        # value = (select_rows, byte_count, part_typed_suffix)
        buffers: Dict[Optional[Tuple[str, ...]], Tuple[List[str], int, str]] = {}

        def _flush_group(group_key: Optional[Tuple[str, ...]], select_rows: List[str], part_typed_suffix: str) -> None:
            if not select_rows:
                return
            if not part_slots:
                _exec_select_batch("", select_rows, is_dynamic=False)
                return

            if group_key is None:
                _flush_dynamic_rows(select_rows)
                return

            # 若本连接已开启 hive.crud.dynamic.partition 或本表已切为动态分区模式，严禁混发静态分区语句
            if getattr(raw_conn, "_dm_force_dyn_part", False) or state.prefer_dynamic_partition:
                dyn_rows = [f"{r}{part_typed_suffix}" for r in select_rows]
                _flush_dynamic_rows(dyn_rows)
                return

            part_pairs = ", ".join(
                f"{quote_ident(pk, 'INCEPTOR')} = {lit}"
                for (pk, _, _, _), lit in zip(part_slots, group_key)
            )
            part_clause = f" PARTITION ({part_pairs})"
            cache_key = f"{fq.lower()}|{part_pairs}"

            # 若本表此前已识别为 Stargate/Holodesk 严格预建模式，对新分区主动幂等预建一次，避免重复触发 20014
            add_part_err = ""
            tried_add_before_insert = False
            add_ok_before_insert = False
            if state.stargate_precreate:
                tried_add_before_insert = True
                add_ok_before_insert, add_part_err = _ensure_static_partition(
                    raw_conn, fq, part_pairs, state, force=False, cancel_token=cancel_token
                )

            with state.lock:
                was_ensured_before = cache_key in state.ensured_partitions

            try:
                _exec_select_batch(part_clause, select_rows, is_dynamic=False)
                return
            except JobAbortedError:
                raise
            except BaseException as exc:
                if not _is_nonexist_static_partition_error(exc):
                    raise

                # 命中星环 Stargate Code=20014 (STARGATE_NONEXIST_STATIC_PARTITION)：
                # 阶段 1：串行幂等执行 ALTER TABLE ... ADD IF NOT EXISTS PARTITION (...) 后重放静态 INSERT
                state.stargate_precreate = True
                if tried_add_before_insert and not add_ok_before_insert:
                    ensured_ok = False
                else:
                    ensured_ok, add_err2 = _ensure_static_partition(
                        raw_conn,
                        fq,
                        part_pairs,
                        state,
                        force=was_ensured_before,
                        cancel_token=cancel_token,
                    )
                    if add_err2:
                        add_part_err = add_err2
                if ensured_ok:
                    try:
                        _exec_select_batch(part_clause, select_rows, is_dynamic=False)
                        return
                    except JobAbortedError:
                        raise
                    except BaseException as retry_exc:
                        if not _is_nonexist_static_partition_error(retry_exc):
                            raise

                # 阶段 2：若账号无 ALTER 权限或存储引擎拒绝 ADD PARTITION，无缝切换 Stargate 动态分区写入
                dyn_rows = [f"{r}{part_typed_suffix}" for r in select_rows]
                try:
                    _flush_dynamic_rows(dyn_rows)
                    state.prefer_dynamic_partition = True
                    return
                except JobAbortedError:
                    raise
                except BaseException as dyn_exc:
                    if add_part_err and add_part_err not in str(dyn_exc):
                        combined = RuntimeError(
                            f"{dyn_exc} | 前置自动创建分区失败: {add_part_err}"
                        )
                        _tag_exc(
                            combined,
                            stage="write",
                            sql=str(getattr(dyn_exc, "_dm_failed_sql", "") or ""),
                        )
                        raise combined from dyn_exc
                    raise

        force_dyn_conn = bool(getattr(raw_conn, "_dm_force_dyn_part", False) or state.prefer_dynamic_partition)
        for row in rows:
            part_key_tuple: Optional[Tuple[str, ...]] = None
            part_typed_suffix = ""
            is_dynamic_row = force_dyn_conn and bool(part_slots)
            if part_slots and not is_dynamic_row:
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

            if part_slots:
                if is_dynamic_row:
                    for _pk, src_idx, kind, cast_type in part_slots:
                        raw_pv = row[src_idx] if src_idx < len(row) else None
                        exprs.append(f"{format_inceptor_typed_expr(raw_pv, kind, cast_type)} AS `c{col_out_idx}`")
                        col_out_idx += 1
                elif part_key_tuple not in buffers:
                    # 仅对每个静态分组首行构造一次强类型分区后缀，供无 ALTER 权限时 0 失真切换动态分区
                    p_exprs: List[str] = []
                    p_idx = col_out_idx
                    for _pk, src_idx, kind, cast_type in part_slots:
                        raw_pv = row[src_idx] if src_idx < len(row) else None
                        if kind == "string" and raw_pv is not None:
                            raw_pv = str(raw_pv).strip()
                        p_exprs.append(f"{format_inceptor_typed_expr(raw_pv, kind, cast_type)} AS `c{p_idx}`")
                        p_idx += 1
                    part_typed_suffix = ", " + ", ".join(p_exprs)

            row_sql = ", ".join(exprs)
            if part_key_tuple not in buffers and len(buffers) >= MAX_OPEN_PART_BUFFERS:
                largest_k = max(buffers.keys(), key=lambda k: buffers[k][1])
                old_rows, _, old_suffix = buffers.pop(largest_k)
                _flush_group(largest_k, old_rows, old_suffix)

            if part_key_tuple in buffers:
                buf_rows, buf_bytes, saved_suffix = buffers[part_key_tuple]
            else:
                buf_rows, buf_bytes, saved_suffix = [], 0, part_typed_suffix
            buf_rows.append(row_sql)
            buf_bytes += len(row_sql) + 32
            if len(buf_rows) >= eff_max_rows or buf_bytes >= MAX_INCEPTOR_SQL_BYTES:
                buffers.pop(part_key_tuple, None)
                _flush_group(part_key_tuple, buf_rows, saved_suffix)
                if getattr(raw_conn, "_dm_force_dyn_part", False) or state.prefer_dynamic_partition:
                    force_dyn_conn = True
            else:
                buffers[part_key_tuple] = (buf_rows, buf_bytes, saved_suffix)

        for gk, (buf_rows, _, saved_suffix) in list(buffers.items()):
            _flush_group(gk, buf_rows, saved_suffix)

        return len(rows)
