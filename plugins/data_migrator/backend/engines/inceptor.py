"""星环 Inceptor / ArgoDB / Hive 协议适配器：真分页流式 FetchResults + NULL 位图解码 + Stargate/Holodesk/ORC 分区与非事务全容错批量写入 (engines/inceptor.py)."""

from __future__ import annotations

import base64
import datetime
import decimal
import math
import re
import struct
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from ..type_mapper import qualify_table, quote_ident
from .base import BaseProtocolAdapter, CancelToken, JobAbortedError, _tag_exc, resolve_target_key_cols

MAX_INCEPTOR_UNION_ROWS = 250
MAX_INCEPTOR_SQL_BYTES = 512 * 1024
MAX_INCEPTOR_EXPR_BUDGET = 6000
VECTOR_EXPLODE_MIN_ROWS = 32
MAX_INCEPTOR_VECTOR_ROWS = 30000
MAX_INCEPTOR_VECTOR_SQL_BYTES = 8 * 1024 * 1024
MAX_INCEPTOR_VECTOR_BLOCK_BYTES = 32 * 1024
MAX_SINGLE_VECTOR_ROW_BYTES = 64 * 1024
MAX_OPEN_PART_BUFFERS = 96
_LOCK_RETRY_BACKOFFS = (0.25, 0.6, 1.2, 2.2, 3.5)

_INT_LITERAL_RE = re.compile(r"^-?\d+$")
_WHOLE_DEC_RE = re.compile(r"^(-?\d+)\.0+$")
_NUM_LITERAL_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_FLOAT_LITERAL_RE = re.compile(r"^-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?$")
_SCI_NUM_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)[eE][+-]?\d+$")
_DATE_PREFIX_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[ T]\d{1,2}:\d{2}.*)?$")
_COMPACT_YMD_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
_TS_MAIN_RE = re.compile(
    r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[ T](\d{1,2}:\d{2}(?::\d{2})?)(?:\.(\d+))?)?(?:\s*(?:[zZ]|[+-]\d{2}(?::?\d{2})?))?$"
)
_PG_HEX_BYTEA_RE = re.compile(r"^\\x([0-9a-fA-F]*)$")
_DECIMAL_PARAM_RE = re.compile(r"\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\)")
_CRUD_DYN_CODE_RE = re.compile(r"\b113(?:3[5-9]|[4-8]\d|9[0-7])\b")
_IDENT_ONLY_RE = re.compile(r"^(?:`([^`]+)`|\"([^\"]+)\"|([A-Za-z_][A-Za-z0-9_$]*))$")
_CAST_TYPE_RE = re.compile(r"^(DATE|TIMESTAMP|STRING|(?:VARCHAR|CHAR)(?:\s*\(\s*\d+\s*\))?)$", re.IGNORECASE)


class InceptorTableWriteState:
    """单表多并发写入共享状态：串行化分区创建、缓存已确认分区、跨线程透传 Stargate 预建/动态分区模式与安全批宽."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.ensured_partitions: set[str] = set()
        self.stargate_precreate: bool = False
        self.prefer_dynamic_partition: bool = False
        self.alter_partition_denied: bool = False
        self.alter_denied_reason: str = ""
        self.adaptive_max_rows: Optional[int] = None
        self.adaptive_vector_max_rows: int = MAX_INCEPTOR_VECTOR_ROWS
        self.adaptive_vector_max_bytes: int = MAX_INCEPTOR_VECTOR_SQL_BYTES
        self.vector_explode_disabled: bool = False
        self._part_locks_guard = threading.Lock()
        self._part_locks: Dict[str, threading.Lock] = {}

    def get_partition_lock(self, part_key: str) -> threading.Lock:
        with self._part_locks_guard:
            lk = self._part_locks.get(part_key)
            if lk is None:
                lk = threading.Lock()
                if len(self._part_locks) > 4096:
                    self._part_locks.clear()
                self._part_locks[part_key] = lk
            return lk

    def effective_vector_limits(self) -> Tuple[int, int]:
        with self.lock:
            return (
                max(256, min(MAX_INCEPTOR_VECTOR_ROWS, int(self.adaptive_vector_max_rows))),
                max(512 * 1024, min(MAX_INCEPTOR_VECTOR_SQL_BYTES, int(self.adaptive_vector_max_bytes))),
            )

    def shrink_vector_limits(self, tried_rows: int) -> None:
        with self.lock:
            next_rows = max(256, min(self.adaptive_vector_max_rows, max(256, int(tried_rows) // 2)))
            self.adaptive_vector_max_rows = next_rows
            self.adaptive_vector_max_bytes = max(512 * 1024, self.adaptive_vector_max_bytes // 2)

    def effective_max_rows(self, base_cap: int) -> int:
        cap = max(1, int(base_cap or 1))
        saved = self.adaptive_max_rows
        if saved is not None and saved > 0:
            return min(cap, saved)
        return cap

    def shrink_max_rows(self, new_cap: int) -> None:
        clamped = max(1, int(new_cap or 1))
        with self.lock:
            if self.adaptive_max_rows is None or clamped < self.adaptive_max_rows:
                self.adaptive_max_rows = clamped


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
    return min(MAX_INCEPTOR_UNION_ROWS, max(1, MAX_INCEPTOR_EXPR_BUDGET // eff_cols))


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


def _normalize_plain_num_str(s: str) -> str:
    """规范化正号前导 (+42 -> 42)、裸前导小数点 (.5 -> 0.5 / -.5 -> -0.5) 与裸尾随小数点 (123. -> 123)."""
    t = s.strip()
    if t.startswith("+") and len(t) > 1:
        t = t[1:]
    if t.startswith(".") and len(t) > 1 and t[1].isdigit():
        t = "0" + t
    elif t.startswith("-.") and len(t) > 2 and t[2].isdigit():
        t = "-0." + t[2:]
    if t.endswith(".") and len(t) > 1 and t[:-1].lstrip("-").isdigit():
        t = t[:-1]
    return t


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
            return _normalize_plain_num_str(s)
    return _normalize_plain_num_str(s)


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


def _record_failed_set(raw_conn: Any, stmt: str, exc: BaseException) -> None:
    try:
        notes = getattr(raw_conn, "_dm_failed_sets", None)
        if not isinstance(notes, list):
            notes = []
            setattr(raw_conn, "_dm_failed_sets", notes)
        if len(notes) < 6:
            msg = str(exc or "").strip().splitlines()[0][:180]
            entry = f"{stmt} -> {msg}" if msg else stmt
            if entry not in notes:
                notes.append(entry)
    except Exception:
        pass


def _get_failed_set_summary(raw_conn: Any) -> str:
    notes = getattr(raw_conn, "_dm_failed_sets", None)
    if isinstance(notes, list) and notes:
        return "; ".join(notes[:3])
    return ""


def _enable_dynamic_partition(raw_conn: Any) -> None:
    """开启完整 Hive + 星环 Stargate 动态分区与动态分区上限配置（每连接仅执行一次，保留失败 SET 诊断以备排障）."""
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
        except Exception as exc:
            _record_failed_set(raw_conn, stmt, exc)
    try:
        setattr(raw_conn, "_dm_dyn_part_enabled", True)
    except Exception:
        pass


def _enable_crud_dynamic_partition(raw_conn: Any) -> None:
    """按需开启星环 CRUD 单值分区动态写入开关，并锁定当前会话仅发纯动态分区语句防止与静态分区冲突."""
    if getattr(raw_conn, "_dm_crud_dyn_enabled", False):
        return
    stmt = "SET hive.crud.dynamic.partition=true"
    try:
        _exec_inceptor_sql(raw_conn, stmt)
    except Exception as exc:
        _record_failed_set(raw_conn, stmt, exc)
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


def _is_dynamic_partition_config_error(err: BaseException) -> bool:
    """识别未开启 Stargate/Hive 动态分区或处于 strict 模式导致的错误（含 Range/List Holodesk 表）."""
    low = str(err or "").lower()
    if (
        "stargate.dynamic.partition" in low
        or "hive.exec.dynamic.partition" in low
        or "dynamic partition strict mode" in low
        or "dynamic_partition_strict_mode" in low
        or "dynamic_partition_not_enabled" in low
        or "10095" in low
        or "10096" in low
        or "20015" in low
    ):
        return True
    if "dynamic partition" in low and (
        "disabled" in low
        or "not enabled" in low
        or "strict" in low
        or "false" in low
        or "set " in low
    ):
        return True
    return False


def _is_alter_partition_denied_error(err: BaseException) -> bool:
    """识别无 ALTER 权限或表引擎明确不支持 ADD PARTITION 的永久性拒绝，避免多并发写线程重复撞库."""
    low = str(err or "").lower()
    return (
        "permission denied" in low
        or "access denied" in low
        or "insufficient privileges" in low
        or "hiveaccesscontrolexception" in low
        or ("does not have" in low and "privilege" in low)
        or "not support" in low
        or "unsupported" in low
        or "cannot alter" in low
        or "11424" in low
        or "invalid_op_on_rangepartition" in low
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


def _is_broken_transport_exc(err: BaseException) -> bool:
    low = str(err).lower()
    return (
        "读取断开" in low
        or "broken pipe" in low
        or "connection reset" in low
        or "unexpected eof" in low
        or "connection aborted" in low
    )


def _emit_inceptor_diag(raw_conn: Any, payload: Dict[str, Any]) -> None:
    cb = getattr(raw_conn, "_dm_diag_cb", None)
    if cb is not None:
        try:
            cb(payload)
        except Exception:
            pass


def _exec_with_lock_retry(
    raw_conn: Any,
    sql: str,
    *,
    cancel_token: Optional[CancelToken] = None,
) -> None:
    """对瞬态锁冲突（Shiva/Holodesk bulk_transaction / ZooKeeper LockManager）执行带线程抖动的指数退避重试."""
    attempt = 0
    while True:
        try:
            _exec_inceptor_sql(raw_conn, sql)
            return
        except BaseException as exc:
            if attempt < len(_LOCK_RETRY_BACKOFFS) and _is_transient_lock_error(exc):
                if cancel_token is not None and cancel_token.abort_requested:
                    raise JobAbortedError("任务已强行中止") from exc
                jitter_s = ((threading.get_ident() * 73 + attempt * 41) % 220) / 1000.0
                wait_s = _LOCK_RETRY_BACKOFFS[attempt] + jitter_s
                attempt += 1
                _emit_inceptor_diag(
                    raw_conn,
                    {
                        "level": "WARN",
                        "stage": "write",
                        "op": "inceptor_lock_retry",
                        "duration_ms": int(wait_s * 1000),
                        "sql": sql,
                        "message": f"星环锁冲突退避重试第 {attempt} 次 ({int(wait_s * 1000)} ms): {exc}",
                        "meta": {"attempt": attempt, "backoff_ms": int(wait_s * 1000)},
                    },
                )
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
        if state.alter_partition_denied:
            return False, state.alter_denied_reason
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
                    if _is_alter_partition_denied_error(exc2):
                        state.alter_partition_denied = True
                        state.alter_denied_reason = str(exc2)
                    return False, str(exc2)
            if _is_alter_partition_denied_error(exc):
                state.alter_partition_denied = True
                state.alter_denied_reason = str(exc)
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
        s = _normalize_plain_num_str(s)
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
    if kind == "decimal":
        s = _expand_decimal_str(val)
        if not s:
            return None
        return _sql_literal_str(s)
    if kind in ("float", "double"):
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            return None
        s = str(val).strip()
        if not s or s.lower() in ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
            return None
        s = _normalize_plain_num_str(s)
        return _sql_literal_str(s)
    raw_s = str(val)
    if not raw_s.strip():
        return None
    return _sql_literal_str(raw_s)


def _strip_outer_parens(expr: str) -> str:
    """安全剥离包裹整个表达式的最外层配对圆括号（跳过单引号内部，绝不误拆 (a=1) AND (b=2)）."""
    s = expr.strip()
    while len(s) >= 2 and s[0] == "(" and s[-1] == ")":
        depth = 0
        in_sq = False
        i = 0
        n = len(s)
        wraps_all = True
        while i < n:
            ch = s[i]
            if in_sq:
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == "'":
                    if i + 1 < n and s[i + 1] == "'":
                        i += 2
                        continue
                    in_sq = False
                i += 1
                continue
            if ch == "'":
                in_sq = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i < n - 1:
                    wraps_all = False
                    break
            i += 1
        if wraps_all and depth == 0 and not in_sq:
            s = s[1:-1].strip()
        else:
            break
    return s


def _scan_sql_single_quoted(s: str) -> Optional[Tuple[str, int]]:
    """严格从左到右解析单个 SQL 单引号字面量，精确处理 \\\\ / \\' / ''，返回 (原始值, 结束下标)."""
    if not s or s[0] != "'":
        return None
    out: List[str] = []
    i = 1
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n:
            nxt = s[i + 1]
            if nxt == "'":
                out.append("'")
            elif nxt == "\\":
                out.append("\\")
            elif nxt == "n":
                out.append("\n")
            elif nxt == "r":
                out.append("\r")
            elif nxt == "t":
                out.append("\t")
            else:
                out.append("\\")
                out.append(nxt)
            i += 2
            continue
        if ch == "'":
            if i + 1 < n and s[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            return "".join(out), i + 1
        out.append(ch)
        i += 1
    return None


def _extract_exact_rhs_literal(rhs: str) -> Optional[str]:
    """严格提取精确分区等值条件右侧常量字面量（支持 '...'、DATE/TIMESTAMP '...'、TO_DATE('...')、CAST('...' AS T)、整数）."""
    r = _strip_outer_parens(rhs)
    if not r:
        return None
    # 1) 纯单引号字符串常量
    if r[0] == "'":
        scanned = _scan_sql_single_quoted(r)
        if scanned is None or scanned[1] != len(r):
            return None
        return _sql_literal_str(scanned[0])
    up = r.upper()
    # 2) DATE '...' / TIMESTAMP '...'
    for kw in ("DATE", "TIMESTAMP"):
        if up.startswith(kw):
            tail = r[len(kw) :]
            trimmed_tail = tail.lstrip()
            if (len(tail) > len(trimmed_tail) or trimmed_tail.startswith("'")) and trimmed_tail.startswith("'"):
                scanned = _scan_sql_single_quoted(trimmed_tail)
                if scanned is None or scanned[1] != len(trimmed_tail):
                    return None
                norm = (
                    _normalize_inceptor_date_str(scanned[0])
                    if kw == "DATE"
                    else _normalize_inceptor_timestamp_str(scanned[0])
                )
                return _sql_literal_str(norm) if norm else None
    # 3) TO_DATE('...')
    if up.startswith("TO_DATE") and r.endswith(")"):
        after_fn = r[7:-1].lstrip()
        if after_fn.startswith("("):
            inner = after_fn[1:].strip()
            scanned = _scan_sql_single_quoted(inner)
            if scanned is not None and scanned[1] == len(inner):
                norm = _normalize_inceptor_date_str(scanned[0])
                return _sql_literal_str(norm) if norm else None
        return None
    # 4) CAST('...' AS DATE|TIMESTAMP|STRING|VARCHAR[(n)]|CHAR[(n)])
    if up.startswith("CAST") and r.endswith(")"):
        after_cast = r[4:-1].lstrip()
        if after_cast.startswith("("):
            inner = after_cast[1:].strip()
            scanned = _scan_sql_single_quoted(inner)
            if scanned is not None:
                val_txt, end_idx = scanned
                after_q = inner[end_idx:].strip()
                if len(after_q) >= 3 and after_q[:2].upper() == "AS" and after_q[2].isspace():
                    tname = after_q[2:].strip()
                    if _CAST_TYPE_RE.match(tname):
                        t_up = tname.upper()
                        if t_up == "DATE":
                            norm = _normalize_inceptor_date_str(val_txt)
                            return _sql_literal_str(norm) if norm else None
                        if t_up == "TIMESTAMP":
                            norm = _normalize_inceptor_timestamp_str(val_txt)
                            return _sql_literal_str(norm) if norm else None
                        return _sql_literal_str(val_txt)
        return None
    # 5) 纯整数常量（允许前导 +/-）
    clean_int = _normalize_plain_num_str(r)
    if _INT_LITERAL_RE.match(clean_int):
        return clean_int
    return None


def _split_top_level_and(raw: str) -> Optional[List[str]]:
    """按单引号与圆括号外的顶层 AND 拆分谓词（精确处理 \\\\ 与 '' 转义，遇顶层 OR 立即返回 None）."""
    parts: List[str] = []
    cur: List[str] = []
    in_sq = False
    paren_depth = 0
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if in_sq:
            if ch == "\\" and i + 1 < n:
                cur.append(ch)
                cur.append(raw[i + 1])
                i += 2
                continue
            if ch == "'":
                if i + 1 < n and raw[i + 1] == "'":
                    cur.append("''")
                    i += 2
                    continue
                in_sq = False
            cur.append(ch)
            i += 1
            continue
        if ch == "'":
            in_sq = True
            cur.append(ch)
            i += 1
            continue
        if ch == "(":
            paren_depth += 1
            cur.append(ch)
            i += 1
            continue
        if ch == ")":
            if paren_depth == 0:
                return None
            paren_depth -= 1
            cur.append(ch)
            i += 1
            continue
        if paren_depth == 0:
            prev_sep = i == 0 or raw[i - 1].isspace() or raw[i - 1] == ")"
            if i + 2 <= n and raw[i : i + 2].upper() == "OR":
                next_sep = i + 2 == n or raw[i + 2].isspace() or raw[i + 2] == "("
                if prev_sep and next_sep:
                    return None
            if i + 3 <= n and raw[i : i + 3].upper() == "AND":
                next_sep = i + 3 == n or raw[i + 3].isspace() or raw[i + 3] == "("
                if prev_sep and next_sep:
                    seg = "".join(cur).strip()
                    if not seg:
                        return None
                    parts.append(seg)
                    cur = []
                    i += 3
                    continue
        cur.append(ch)
        i += 1
    if in_sq or paren_depth != 0:
        return None
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def parse_exact_partition_equality_where(
    where_sql: str,
    partition_keys: Sequence[str],
) -> Optional[List[Tuple[str, str]]]:
    """仅当 WHERE 条件严格为全部分区键的顶层 AND 等值匹配（支持外层括号、字面量、DATE/TIMESTAMP、TO_DATE、CAST）时返回 [(pk, literal_sql), ...]."""
    raw = _strip_outer_parens(str(where_sql or "").strip())
    pks = [str(k or "").strip().strip("`").strip('"') for k in (partition_keys or ()) if str(k or "").strip()]
    if not raw or not pks:
        return None
    parts = _split_top_level_and(raw)
    if not parts or len(parts) != len(pks):
        return None
    pk_lookup = {k.lower(): k for k in pks}
    found: Dict[str, str] = {}
    for raw_seg in parts:
        seg = _strip_outer_parens(raw_seg)
        eq_pos = -1
        in_sq = False
        p_depth = 0
        j = 0
        slen = len(seg)
        while j < slen:
            ch = seg[j]
            if in_sq:
                if ch == "\\" and j + 1 < slen:
                    j += 2
                    continue
                if ch == "'":
                    if j + 1 < slen and seg[j + 1] == "'":
                        j += 2
                        continue
                    in_sq = False
                j += 1
                continue
            if ch == "'":
                in_sq = True
            elif ch == "(":
                p_depth += 1
            elif ch == ")":
                p_depth = max(0, p_depth - 1)
            elif ch == "=" and p_depth == 0:
                prev_ch = seg[j - 1] if j > 0 else ""
                next_ch = seg[j + 1] if j + 1 < slen else ""
                if prev_ch in ("!", "<", ">", "=") or next_ch == "=":
                    return None
                eq_pos = j
                break
            j += 1
        if eq_pos <= 0:
            return None
        lhs = seg[:eq_pos].strip()
        rhs = seg[eq_pos + 1 :].strip()
        m_id = _IDENT_ONLY_RE.match(lhs)
        if not m_id:
            return None
        col = (m_id.group(1) or m_id.group(2) or m_id.group(3) or "").strip()
        col_low = col.lower()
        if col_low not in pk_lookup or col_low in found:
            return None
        lit = _extract_exact_rhs_literal(rhs)
        if lit is None:
            return None
        found[col_low] = lit
    if len(found) != len(pks):
        return None
    return [(pk, found[pk.lower()]) for pk in pks]


def _exec_dml_with_session_healing(
    raw_conn: Any,
    sql: str,
    *,
    allow_bucketing: bool = False,
    cancel_token: Optional[CancelToken] = None,
) -> None:
    """带星环会话参数自愈循环执行 DML（支持 transaction.type / 动态分区 / hive.crud.dynamic.partition / 分桶参数组合需求）."""
    _disable_var_substitute_if_needed(raw_conn, sql)
    tried_txn = bool(getattr(raw_conn, "_dm_txn_type_set", False))
    tried_dyn = bool(getattr(raw_conn, "_dm_dyn_part_enabled", False))
    tried_crud = bool(getattr(raw_conn, "_dm_crud_dyn_enabled", False))
    tried_bkt = bool(getattr(raw_conn, "_dm_bucket_enforced", False))
    for _ in range(5):
        try:
            _exec_with_lock_retry(raw_conn, sql, cancel_token=cancel_token)
            return
        except JobAbortedError:
            raise
        except Exception as exc:
            if _is_transaction_type_error(exc) and not tried_txn:
                tried_txn = True
                try:
                    _exec_inceptor_sql(raw_conn, "SET transaction.type=inceptor")
                except Exception as s_exc:
                    _record_failed_set(raw_conn, "SET transaction.type=inceptor", s_exc)
                try:
                    setattr(raw_conn, "_dm_txn_type_set", True)
                except Exception:
                    pass
                continue
            if _is_dynamic_partition_config_error(exc) and not tried_dyn:
                tried_dyn = True
                _enable_dynamic_partition(raw_conn)
                continue
            if _is_crud_dynamic_partition_error(exc) and not tried_crud:
                tried_crud = True
                if not tried_dyn:
                    tried_dyn = True
                    _enable_dynamic_partition(raw_conn)
                _enable_crud_dynamic_partition(raw_conn)
                continue
            if allow_bucketing and _is_bucketing_enforce_error(exc) and not tried_bkt:
                tried_bkt = True
                for s_stmt in ("SET hive.enforce.bucketing=true", "SET hive.enforce.sorting=true"):
                    try:
                        _exec_inceptor_sql(raw_conn, s_stmt)
                    except Exception as s_exc:
                        _record_failed_set(raw_conn, s_stmt, s_exc)
                try:
                    setattr(raw_conn, "_dm_bucket_enforced", True)
                except Exception:
                    pass
                continue
            raise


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


_UNSAFE_VECTOR_BYTE_SET = frozenset(b"`~'\\$\x7f")


def _is_safe_vector_plain_token(s: str) -> bool:
    if s.startswith("@"):
        return False
    raw = s.encode("utf-8", errors="replace")
    return all(b >= 0x20 and b not in _UNSAFE_VECTOR_BYTE_SET for b in raw)


def _encode_inceptor_vector_cell(val: Any, kind: str) -> Tuple[str, bool, bool]:
    """编码单个向量化单元格，返回 (token, is_null, is_b64).
    采用 OpenJDK String.split 单字符零正则快路径分隔符：` (列) 与 ~ (行)；
    单字符 '@' 表示 NULL，'@<base64>' 表示含保留字符的字符串，使常规 JSON/逗号/分号/中文 100% 免 Base64 直通。
    """
    if val is None:
        return "@", True, False
    if kind == "string":
        s = str(val)
        if not s:
            return "", False, False
        if _is_safe_vector_plain_token(s):
            return s, False, False
        return "@" + base64.b64encode(s.encode("utf-8", errors="replace")).decode("ascii"), False, True
    if kind == "boolean":
        if isinstance(val, bool):
            return ("true" if val else "false"), False, False
        low = str(val).strip().lower()
        if not low:
            return "@", True, False
        if low in ("true", "t", "1", "yes", "y"):
            return "true", False, False
        if low in ("false", "f", "0", "no", "n"):
            return "false", False, False
        raw_t = str(val).strip()
        return (raw_t, False, False) if _is_safe_vector_plain_token(raw_t) else ("@", True, False)
    if kind in ("tinyint", "smallint", "int", "bigint"):
        if isinstance(val, bool):
            return ("1" if val else "0"), False, False
        if isinstance(val, int):
            return str(val), False, False
        s = _expand_decimal_str(val)
        if not s:
            return "@", True, False
        mw = _WHOLE_DEC_RE.match(s)
        if mw:
            s = mw.group(1)
        return (s, False, False) if (_NUM_LITERAL_RE.match(s) or _is_safe_vector_plain_token(s)) else ("@", True, False)
    if kind in ("float", "double"):
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            return "@", True, False
        s = str(val).strip()
        if not s or s.lower() in ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
            return "@", True, False
        s = _normalize_plain_num_str(s)
        return (s, False, False) if (_FLOAT_LITERAL_RE.match(s) or _is_safe_vector_plain_token(s)) else ("@", True, False)
    if kind == "decimal":
        s = _expand_decimal_str(val)
        if not s:
            return "@", True, False
        return (s, False, False) if _is_safe_vector_plain_token(s) else ("@", True, False)
    if kind == "date":
        s = _normalize_inceptor_date_str(val)
        if not s:
            return "@", True, False
        return (s, False, False) if _is_safe_vector_plain_token(s) else ("@", True, False)
    if kind == "timestamp":
        s = _normalize_inceptor_timestamp_str(val)
        if not s:
            return "@", True, False
        return (s, False, False) if _is_safe_vector_plain_token(s) else ("@", True, False)
    if kind == "binary":
        if isinstance(val, (bytes, bytearray, memoryview)):
            raw_b = bytes(val)
            return (base64.b64encode(raw_b).decode("ascii"), False, True) if raw_b else ("", False, False)
        s = str(val)
        mh = _PG_HEX_BYTEA_RE.match(s)
        if mh:
            hx = mh.group(1)
            if not hx:
                return "", False, False
            if (len(hx) & 1) == 0:
                return base64.b64encode(bytes.fromhex(hx)).decode("ascii"), False, True
        return (base64.b64encode(s.encode("utf-8", errors="replace")).decode("ascii"), False, True) if s else ("", False, False)
    s = str(val)
    if not s:
        return "", False, False
    if _is_safe_vector_plain_token(s):
        return s, False, False
    return "@" + base64.b64encode(s.encode("utf-8", errors="replace")).decode("ascii"), False, True


def _encode_inceptor_vector_token(val: Any, kind: str) -> str:
    return _encode_inceptor_vector_cell(val, kind)[0]


def _build_vector_col_proj(
    col_idx: int,
    kind: str,
    cast_type: str,
    *,
    has_null: bool = True,
    has_b64: bool = True,
) -> str:
    """按本批每列真实出现的 NULL / Base64 特征生成极简稀疏投影，大幅降低宽表 Catalyst/Janino 编译开销."""
    if kind == "string":
        if not has_null and not has_b64:
            return f"`_c`[{col_idx}] AS `c{col_idx}`"
        if not has_b64:
            return f"CASE WHEN `_c`[{col_idx}] = '@' THEN CAST(NULL AS STRING) ELSE `_c`[{col_idx}] END AS `c{col_idx}`"
        if not has_null:
            return (
                f"CASE WHEN substr(`_c`[{col_idx}], 1, 1) = '@' "
                f"THEN CAST(unbase64(substr(`_c`[{col_idx}], 2)) AS STRING) "
                f"ELSE `_c`[{col_idx}] END AS `c{col_idx}`"
            )
        return (
            f"CASE WHEN `_c`[{col_idx}] = '@' THEN CAST(NULL AS STRING) "
            f"WHEN substr(`_c`[{col_idx}], 1, 1) = '@' THEN CAST(unbase64(substr(`_c`[{col_idx}], 2)) AS STRING) "
            f"ELSE `_c`[{col_idx}] END AS `c{col_idx}`"
        )
    if kind == "binary":
        if not has_null and not has_b64:
            return f"CAST('' AS BINARY) AS `c{col_idx}`"
        if not has_null:
            return (
                f"CASE WHEN `_c`[{col_idx}] = '' THEN CAST('' AS BINARY) "
                f"ELSE unbase64(`_c`[{col_idx}]) END AS `c{col_idx}`"
            )
        return (
            f"CASE WHEN `_c`[{col_idx}] = '@' THEN CAST(NULL AS BINARY) "
            f"WHEN `_c`[{col_idx}] = '' THEN CAST('' AS BINARY) "
            f"ELSE unbase64(`_c`[{col_idx}]) END AS `c{col_idx}`"
        )
    if not has_null:
        return f"CAST(`_c`[{col_idx}] AS {cast_type}) AS `c{col_idx}`"
    return f"CAST(CASE WHEN `_c`[{col_idx}] = '@' THEN NULL ELSE `_c`[{col_idx}] END AS {cast_type}) AS `c{col_idx}`"


def _build_vector_explode_sql(
    fq_table: str,
    part_clause: str,
    raw_rows: Sequence[Sequence[Any]],
    non_part_slots: Sequence[Tuple[Optional[int], str, str]],
    part_slots: Sequence[Tuple[str, int, str, str]],
    *,
    include_part_cols: bool,
    use_dual: bool,
) -> Optional[str]:
    if not raw_rows:
        return None
    col_specs: List[Tuple[Optional[int], str, str]] = list(non_part_slots)
    if include_part_cols:
        for _pk, src_idx, kind, cast_type in part_slots:
            col_specs.append((src_idx, kind, cast_type))

    num_cols = len(col_specs)
    col_has_null = [False] * num_cols
    col_has_b64 = [False] * num_cols
    blocks: List[str] = []
    cur_lines: List[str] = []
    cur_bytes = 0
    for row in raw_rows:
        row_len = len(row)
        toks: List[str] = []
        for c_i, (src_idx, kind, _cast_t) in enumerate(col_specs):
            tok, is_n, is_b = _encode_inceptor_vector_cell(
                row[src_idx] if (src_idx is not None and src_idx < row_len) else None,
                kind,
            )
            if is_n:
                col_has_null[c_i] = True
            if is_b:
                col_has_b64[c_i] = True
            toks.append(tok)
        toks.append("1")
        line = "`".join(toks)
        line_b = len(line.encode("utf-8", errors="replace"))
        if line_b > MAX_SINGLE_VECTOR_ROW_BYTES:
            return None
        if cur_lines and (cur_bytes + 1 + line_b > MAX_INCEPTOR_VECTOR_BLOCK_BYTES):
            blocks.append("~".join(cur_lines))
            cur_lines = []
            cur_bytes = 0
        cur_lines.append(line)
        cur_bytes += line_b + (1 if len(cur_lines) > 1 else 0)
    if cur_lines:
        blocks.append("~".join(cur_lines))
    if not blocks:
        return None

    projs = [
        _build_vector_col_proj(
            idx,
            kind,
            cast_t,
            has_null=col_has_null[idx],
            has_b64=col_has_b64[idx],
        )
        for idx, (_si, kind, cast_t) in enumerate(col_specs)
    ]
    from_src = "system.dual" if use_dual else "(SELECT 1 AS `_one`) `_dog_d`"
    arr_args = ", ".join(f"'{blk}'" for blk in blocks)
    return (
        f"INSERT INTO TABLE {fq_table}{part_clause} "
        f"SELECT {', '.join(projs)} "
        f"FROM (SELECT split(`_line`, '`') AS `_c` FROM {from_src} "
        f"LATERAL VIEW explode(array({arr_args})) `_b` AS `_blk` "
        f"LATERAL VIEW explode(split(`_blk`, '~')) `_l` AS `_line`) `_dog_v`"
    )


def _format_row_for_union_select(
    row: Sequence[Any],
    non_part_slots: Sequence[Tuple[Optional[int], str, str]],
    part_slots: Sequence[Tuple[str, int, str, str]],
    *,
    include_part_cols: bool,
) -> str:
    exprs: List[str] = []
    col_out_idx = 0
    row_len = len(row)
    for src_idx, kind, cast_type in non_part_slots:
        raw_v = row[src_idx] if (src_idx is not None and src_idx < row_len) else None
        exprs.append(f"{format_inceptor_typed_expr(raw_v, kind, cast_type)} AS `c{col_out_idx}`")
        col_out_idx += 1
    if include_part_cols:
        for _pk, src_idx, kind, cast_type in part_slots:
            raw_pv = row[src_idx] if src_idx < row_len else None
            exprs.append(f"{format_inceptor_typed_expr(raw_pv, kind, cast_type)} AS `c{col_out_idx}`")
            col_out_idx += 1
    return ", ".join(exprs)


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
                        elif field_id == 8 and isinstance(item, (bytes, bytearray, memoryview)):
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
    max_writer_concurrency = 12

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
        steady_sz = max(2000, min(25000, int(batch_size or 10000)))
        first_sz = min(steady_sz, 2500)
        # 优先使用真实分页 FetchResults 循环（首包 2500 行快速点火 + 稳态 25000 行防 Thrift 巨帧溢出与 OOM，并精确解码 nulls 位图）
        if all(
            hasattr(raw_conn, attr)
            for attr in ("_execute_statement_raw", "_send_framed_rpc", "_parse_thrift_message", "_check_status", "_close_operation")
        ):
            op_handle_bytes, has_result_set = raw_conn._execute_statement_raw(select_sql)
            if not has_result_set:
                raw_conn._close_operation(op_handle_bytes)
                return
            page_idx = 0
            try:
                while True:
                    if cancel_token.abort_requested:
                        raise JobAbortedError("任务已强行中止")
                    cur_sz = first_sz if page_idx == 0 else steady_sz
                    page_idx += 1
                    fetch_req = (
                        struct.pack(">Bh", raw_conn.T_STRUCT, 1)
                        + struct.pack(">Bh", raw_conn.T_STRUCT, 1)
                        + op_handle_bytes
                        + struct.pack(">Bh", raw_conn.T_I32, 2)
                        + struct.pack(">i", 0)
                        + struct.pack(">Bh", raw_conn.T_I64, 3)
                        + struct.pack(">q", cur_sz)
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
            for i in range(0, len(raw_rows), steady_sz):
                if cancel_token.abort_requested:
                    raise JobAbortedError("任务已强行中止")
                yield [list(r) for r in raw_rows[i : i + steady_sz]]
            return
        yield from super().iter_read_batches(raw_conn, select_sql, steady_sz, cancel_token)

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
        truncate_method: str = "truncate",
        allow_empty_delete: bool = False,
    ) -> List[str]:
        executed_sqls: List[str] = []
        fq = qualify_table(schema_name, table_name, "INCEPTOR")
        mode = str(write_mode or "append").lower()
        trunc_m = str(truncate_method or "truncate").strip().lower()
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
                    if trunc_m == "delete":
                        del_all_sql = f"DELETE FROM {fq}"
                        current_sql = del_all_sql
                        _exec_dml_with_session_healing(raw_conn, del_all_sql)
                        executed_sqls.append(del_all_sql)
                    else:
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
                                    _exec_dml_with_session_healing(raw_conn, del_all_sql)
                                    executed_sqls.append(del_all_sql)
                                except Exception:
                                    _tag_exc(trunc_exc, stage="prepare", sql=trunc_sql)
                                    raise trunc_exc
                            else:
                                _tag_exc(trunc_exc, stage="prepare", sql=trunc_sql)
                                raise
                elif mode == "delete_insert":
                    clean_where = str(delete_where_sql or "").strip()
                    if not clean_where and not allow_empty_delete:
                        raise ValueError("「按条件先删后写」必须设置目标删除条件；如需清空整表请改用「清表重灌」")
                    del_sql = f"DELETE FROM {fq} WHERE {clean_where}" if clean_where else f"DELETE FROM {fq}"
                    current_sql = del_sql
                    del_exc: Optional[Exception] = None
                    try:
                        _exec_dml_with_session_healing(raw_conn, del_sql)
                        executed_sqls.append(del_sql)
                    except Exception as exc_d:
                        del_exc = exc_d
                    if del_exc is not None:
                        # 1) 无 WHERE 的整表 DELETE 在非事务表失败时，等价回退 TRUNCATE TABLE
                        if not clean_where:
                            trunc_sql = self._truncate_sql(fq)
                            current_sql = trunc_sql
                            try:
                                _exec_with_lock_retry(raw_conn, trunc_sql)
                                executed_sqls.append(trunc_sql)
                                del_exc = None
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
        target_partition_keys: Sequence[str] = (),
        conflict_mode: str = "update",
        has_physical_unique_key: Optional[bool] = None,
    ) -> str:
        _ = has_physical_unique_key
        fq_stg = qualify_table(schema_name, staging_table, "INCEPTOR")
        fq_tgt = qualify_table(schema_name, target_table, "INCEPTOR")
        keys = resolve_target_key_cols(key_cols, target_cols)
        if not keys:
            raise ValueError("主键合并模式 (STAGE_UPSERT) 必须至少指定 1 个主键列")
        cmode = "skip" if str(conflict_mode or "update").strip().lower() == "skip" else "update"
        key_lowers = {k.lower() for k in keys}
        part_lowers = {
            str(pk or "").strip().strip("`").strip('"').lower()
            for pk in (target_partition_keys or ())
            if str(pk or "").strip()
        }
        # Inceptor / Hive ACID 严禁在 MERGE UPDATE SET 中修改分区键列
        non_keys = [
            c for c in target_cols
            if c.lower() not in key_lowers and c.lower() not in part_lowers
        ]
        on_clause = " AND ".join(f"t.{quote_ident(k, 'INCEPTOR')} = s.{quote_ident(k, 'INCEPTOR')}" for k in keys)
        cols_csv = ", ".join(quote_ident(c, "INCEPTOR") for c in target_cols)
        src_vals = ", ".join(f"s.{quote_ident(c, 'INCEPTOR')}" for c in target_cols)
        if cmode == "update" and non_keys:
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
            _exec_dml_with_session_healing(raw_conn, sql)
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
        """Tier 0：同实例星环 Inceptor 服务端直传（支持单值/范围分区表 Stargate/CRUD 动态分区写入 + 组合参数自愈 + 瞬态锁重试）."""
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
            _exec_dml_with_session_healing(raw_conn, sql, allow_bucketing=True)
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
        on_batch_progress: Optional[Callable[[int], None]] = None,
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
        base_max_rows = _calc_adaptive_max_rows(len(non_part_slots) + len(part_slots))
        dyn_part_cols_sql = ", ".join(quote_ident(pk, "INCEPTOR") for pk, _, _, _ in part_slots) if part_slots else ""

        def _exec_select_batch(part_clause: str, select_rows: Sequence[str], *, is_dynamic: bool) -> None:
            if not select_rows:
                return
            cap = state.effective_max_rows(len(select_rows))
            if len(select_rows) > cap:
                for off in range(0, len(select_rows), cap):
                    _exec_select_batch(part_clause, select_rows[off : off + cap], is_dynamic=is_dynamic)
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
                    except Exception as s_exc:
                        _record_failed_set(raw_conn, "SET transaction.type=inceptor", s_exc)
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
                        except Exception as s_exc:
                            _record_failed_set(raw_conn, s_stmt, s_exc)
                    try:
                        setattr(raw_conn, "_dm_bucket_enforced", True)
                    except Exception:
                        pass
                    _exec_select_batch(part_clause, select_rows, is_dynamic=is_dynamic)
                    return
                # 4) 范围/列表分区表或动态分区写入要求开启 Stargate / Hive 动态分区参数 (10095/10096/20015)
                if _is_dynamic_partition_config_error(exc) and not getattr(raw_conn, "_dm_dyn_part_enabled", False):
                    _enable_dynamic_partition(raw_conn)
                    _exec_select_batch(part_clause, select_rows, is_dynamic=is_dynamic)
                    return
                # 5) CRUD 动态分区开关 (Code 11335..11397 / hive.crud.dynamic.partition)：覆盖单值动态分区与范围/列表 CRUD 分区表
                if (is_dynamic or not part_slots) and _is_crud_dynamic_partition_error(exc) and not getattr(raw_conn, "_dm_crud_dyn_enabled", False):
                    _enable_dynamic_partition(raw_conn)
                    _enable_crud_dynamic_partition(raw_conn)
                    _exec_select_batch(part_clause, select_rows, is_dynamic=is_dynamic)
                    return
                # 6) 宽表/大批量触发 ANTLR 栈溢出或 Janino 64KB 字节码超限 -> 二分拆批并记忆安全批宽，杜绝后续每批重复编译失败
                if len(select_rows) > 1 and _is_batch_too_large_error(exc):
                    mid = len(select_rows) // 2
                    state.shrink_max_rows(mid)
                    _exec_select_batch(part_clause, select_rows[:mid], is_dynamic=is_dynamic)
                    _exec_select_batch(part_clause, select_rows[mid:], is_dynamic=is_dynamic)
                    return
                _tag_exc(exc, stage="write", sql=sql[:3500])
                raise

        def _exec_rows_batch(part_clause: str, raw_rows: Sequence[Sequence[Any]], *, is_dynamic: bool) -> None:
            if not raw_rows:
                return
            if len(raw_rows) >= VECTOR_EXPLODE_MIN_ROWS and not state.vector_explode_disabled:
                eff_v_rows, eff_v_bytes = state.effective_vector_limits()
                if len(raw_rows) > eff_v_rows:
                    for v_off in range(0, len(raw_rows), eff_v_rows):
                        _exec_rows_batch(part_clause, raw_rows[v_off : v_off + eff_v_rows], is_dynamic=is_dynamic)
                    return
                vec_sql = _build_vector_explode_sql(
                    fq,
                    part_clause,
                    raw_rows,
                    non_part_slots,
                    part_slots,
                    include_part_cols=is_dynamic,
                    use_dual=use_dual_ref[0],
                )
                if vec_sql is not None:
                    if len(vec_sql.encode("utf-8", errors="replace")) > eff_v_bytes and len(raw_rows) >= VECTOR_EXPLODE_MIN_ROWS * 2:
                        mid = len(raw_rows) // 2
                        _exec_rows_batch(part_clause, raw_rows[:mid], is_dynamic=is_dynamic)
                        _exec_rows_batch(part_clause, raw_rows[mid:], is_dynamic=is_dynamic)
                        return
                    _disable_var_substitute_if_needed(raw_conn, vec_sql)
                    vec_t0 = time.perf_counter()
                    try:
                        _exec_with_lock_retry(raw_conn, vec_sql, cancel_token=cancel_token)
                        vec_ms = int((time.perf_counter() - vec_t0) * 1000)
                        _emit_inceptor_diag(
                            raw_conn,
                            {
                                "level": "DEBUG",
                                "stage": "write",
                                "op": "inceptor_explode_batch",
                                "duration_ms": vec_ms,
                                "rows": len(raw_rows),
                                "bytes": len(vec_sql.encode("utf-8", errors="replace")),
                                "sql": vec_sql,
                                "message": f"Python 星环 explode 写入 {len(raw_rows)} 行 ({vec_ms} ms)",
                                "meta": {"mode": "vector_explode", "dynamic_partition": is_dynamic},
                                "sample_fast": True,
                            },
                        )
                        return
                    except JobAbortedError:
                        raise
                    except BaseException as exc:
                        if use_dual_ref[0] and _is_system_dual_missing_error(exc):
                            use_dual_ref[0] = False
                            try:
                                setattr(raw_conn, "_dm_no_system_dual", True)
                            except Exception:
                                pass
                            _exec_rows_batch(part_clause, raw_rows, is_dynamic=is_dynamic)
                            return
                        if _is_transaction_type_error(exc) and not getattr(raw_conn, "_dm_txn_type_set", False):
                            try:
                                _exec_inceptor_sql(raw_conn, "SET transaction.type=inceptor")
                            except Exception as s_exc:
                                _record_failed_set(raw_conn, "SET transaction.type=inceptor", s_exc)
                            try:
                                setattr(raw_conn, "_dm_txn_type_set", True)
                            except Exception:
                                pass
                            _exec_rows_batch(part_clause, raw_rows, is_dynamic=is_dynamic)
                            return
                        if _is_bucketing_enforce_error(exc) and not getattr(raw_conn, "_dm_bucket_enforced", False):
                            for s_stmt in ("SET hive.enforce.bucketing=true", "SET hive.enforce.sorting=true"):
                                try:
                                    _exec_inceptor_sql(raw_conn, s_stmt)
                                except Exception as s_exc:
                                    _record_failed_set(raw_conn, s_stmt, s_exc)
                            try:
                                setattr(raw_conn, "_dm_bucket_enforced", True)
                            except Exception:
                                pass
                            _exec_rows_batch(part_clause, raw_rows, is_dynamic=is_dynamic)
                            return
                        if _is_dynamic_partition_config_error(exc) and not getattr(raw_conn, "_dm_dyn_part_enabled", False):
                            _enable_dynamic_partition(raw_conn)
                            _exec_rows_batch(part_clause, raw_rows, is_dynamic=is_dynamic)
                            return
                        if (is_dynamic or not part_slots) and _is_crud_dynamic_partition_error(exc) and not getattr(raw_conn, "_dm_crud_dyn_enabled", False):
                            _enable_dynamic_partition(raw_conn)
                            _enable_crud_dynamic_partition(raw_conn)
                            _exec_rows_batch(part_clause, raw_rows, is_dynamic=is_dynamic)
                            return
                        # 静态分区 20014 / 11340 上抛由外层 _flush_group 执行 ADD PARTITION 或动态切换，严禁误关 Gear 1 向量化！
                        if (not is_dynamic) and part_slots and (_is_nonexist_static_partition_error(exc) or _is_crud_dynamic_partition_error(exc)):
                            _tag_exc(exc, stage="write", sql=vec_sql[:3500])
                            raise
                        if _is_broken_transport_exc(exc):
                            _tag_exc(exc, stage="write", sql=vec_sql[:3500])
                            raise
                        if len(raw_rows) >= VECTOR_EXPLODE_MIN_ROWS * 2 and _is_batch_too_large_error(exc):
                            state.shrink_vector_limits(len(raw_rows))
                            mid = len(raw_rows) // 2
                            _emit_inceptor_diag(
                                raw_conn,
                                {
                                    "level": "WARN",
                                    "stage": "write",
                                    "op": "inceptor_batch_bisect",
                                    "duration_ms": int((time.perf_counter() - vec_t0) * 1000),
                                    "rows": len(raw_rows),
                                    "sql": vec_sql,
                                    "message": f"Python 星环 explode 载荷超限折半 {len(raw_rows)} -> {mid} 行: {exc}",
                                    "meta": {"from_rows": len(raw_rows), "to_rows": mid},
                                },
                            )
                            _exec_rows_batch(part_clause, raw_rows[:mid], is_dynamic=is_dynamic)
                            _exec_rows_batch(part_clause, raw_rows[mid:], is_dynamic=is_dynamic)
                            return
                        _emit_inceptor_diag(
                            raw_conn,
                            {
                                "level": "WARN",
                                "stage": "fallback",
                                "op": "inceptor_explode_downgrade",
                                "duration_ms": int((time.perf_counter() - vec_t0) * 1000),
                                "rows": len(raw_rows),
                                "sql": vec_sql,
                                "message": f"Python 星环 explode 降级为 UNION ALL: {exc}",
                            },
                        )
                        state.vector_explode_disabled = True

            union_cap = max(1, state.effective_max_rows(base_max_rows))
            for off in range(0, len(raw_rows), union_cap):
                slice_rows = raw_rows[off : off + union_cap]
                sel_rows = [
                    _format_row_for_union_select(r, non_part_slots, part_slots, include_part_cols=is_dynamic)
                    for r in slice_rows
                ]
                _exec_select_batch(part_clause, sel_rows, is_dynamic=is_dynamic)

        def _flush_dynamic_raw_rows(dyn_raw_rows: Sequence[Sequence[Any]]) -> None:
            _enable_dynamic_partition(raw_conn)
            _exec_rows_batch(f" PARTITION ({dyn_part_cols_sql})", dyn_raw_rows, is_dynamic=True)

        # key = None 表示非分区表或动态分区行；key = tuple(part_lit_sql...) 表示静态分区组
        # value = (raw_rows_list, approx_byte_count)
        buffers: Dict[Optional[Tuple[str, ...]], Tuple[List[Sequence[Any]], int]] = {}

        def _flush_group(group_key: Optional[Tuple[str, ...]], group_rows: List[Sequence[Any]]) -> None:
            if not group_rows:
                return
            if not part_slots:
                _exec_rows_batch("", group_rows, is_dynamic=False)
                if on_batch_progress is not None:
                    on_batch_progress(len(group_rows))
                return

            if group_key is None:
                _flush_dynamic_raw_rows(group_rows)
                if on_batch_progress is not None:
                    on_batch_progress(len(group_rows))
                return

            # 若本连接已开启 hive.crud.dynamic.partition 或本表已切为动态分区模式，严禁混发静态分区语句
            if getattr(raw_conn, "_dm_force_dyn_part", False) or state.prefer_dynamic_partition:
                _flush_dynamic_raw_rows(group_rows)
                if on_batch_progress is not None:
                    on_batch_progress(len(group_rows))
                return

            part_pairs = ", ".join(
                f"{quote_ident(pk, 'INCEPTOR')} = {lit}"
                for (pk, _, _, _), lit in zip(part_slots, group_key)
            )
            part_clause = f" PARTITION ({part_pairs})"
            cache_key = f"{fq.lower()}|{part_pairs}"

            # 同分区并发写互斥（消除同分区 ZooKeeper/Shiva 锁冲突自旋，不同分区 100% 无锁并行）
            part_lock_t0 = time.perf_counter()
            with state.get_partition_lock(cache_key):
                lock_wait_ms = int((time.perf_counter() - part_lock_t0) * 1000)
                if lock_wait_ms >= 10:
                    _emit_inceptor_diag(
                        raw_conn,
                        {
                            "level": "DEBUG",
                            "stage": "write",
                            "op": "inceptor_part_lock_wait",
                            "duration_ms": lock_wait_ms,
                            "rows": len(group_rows),
                            "message": f"同分区互斥锁等待 {lock_wait_ms} ms ({part_pairs}, 批 {len(group_rows)} 行)",
                            "meta": {"partition": part_pairs},
                            "sample_fast": True,
                        },
                    )
                if getattr(raw_conn, "_dm_force_dyn_part", False) or state.prefer_dynamic_partition:
                    _flush_dynamic_raw_rows(group_rows)
                    if on_batch_progress is not None:
                        on_batch_progress(len(group_rows))
                    return

                add_part_err = ""
                tried_add_before_insert = False
                add_ok_before_insert = False
                if state.stargate_precreate and not state.alter_partition_denied:
                    tried_add_before_insert = True
                    add_ok_before_insert, add_part_err = _ensure_static_partition(
                        raw_conn, fq, part_pairs, state, force=False, cancel_token=cancel_token
                    )

                with state.lock:
                    was_ensured_before = cache_key in state.ensured_partitions

                try:
                    _exec_rows_batch(part_clause, group_rows, is_dynamic=False)
                    if on_batch_progress is not None:
                        on_batch_progress(len(group_rows))
                    return
                except JobAbortedError:
                    raise
                except BaseException as exc:
                    if _is_crud_dynamic_partition_error(exc):
                        _flush_dynamic_raw_rows(group_rows)
                        state.prefer_dynamic_partition = True
                        if on_batch_progress is not None:
                            on_batch_progress(len(group_rows))
                        return

                    if not _is_nonexist_static_partition_error(exc):
                        raise

                    state.stargate_precreate = True
                    _emit_inceptor_diag(
                        raw_conn,
                        {
                            "level": "WARN",
                            "stage": "fallback",
                            "op": "inceptor_stargate_20014",
                            "duration_ms": 0,
                            "rows": len(group_rows),
                            "message": f"星环静态分区不存在 (20014)，自动补分区或切换动态分区 ({part_pairs}): {exc}",
                            "meta": {"partition": part_pairs},
                        },
                    )
                    if state.alter_partition_denied:
                        ensured_ok = False
                        if not add_part_err:
                            add_part_err = state.alter_denied_reason
                    elif tried_add_before_insert and not add_ok_before_insert:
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
                            _exec_rows_batch(part_clause, group_rows, is_dynamic=False)
                            if on_batch_progress is not None:
                                on_batch_progress(len(group_rows))
                            return
                        except JobAbortedError:
                            raise
                        except BaseException as retry_exc:
                            if not _is_nonexist_static_partition_error(retry_exc) and not _is_crud_dynamic_partition_error(retry_exc):
                                raise

                    try:
                        _flush_dynamic_raw_rows(group_rows)
                        state.prefer_dynamic_partition = True
                        if on_batch_progress is not None:
                            on_batch_progress(len(group_rows))
                        return
                    except JobAbortedError:
                        raise
                    except BaseException as dyn_exc:
                        extra_parts: List[str] = []
                        dyn_str = str(dyn_exc)
                        if add_part_err and add_part_err not in dyn_str:
                            extra_parts.append(f"前置自动创建分区失败: {add_part_err}")
                        set_summary = _get_failed_set_summary(raw_conn)
                        if set_summary and set_summary not in dyn_str:
                            extra_parts.append(f"会话参数设置被拒: {set_summary}")
                        if extra_parts:
                            combined = RuntimeError(f"{dyn_exc} | {' | '.join(extra_parts)}")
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

            est_row_bytes = (
                sum(
                    (2 if c is None else (len(c) * 2 if isinstance(c, (bytes, bytearray, memoryview)) else len(str(c)))) + 2
                    for c in row
                )
                + 12
            )
            if part_key_tuple not in buffers and len(buffers) >= MAX_OPEN_PART_BUFFERS:
                largest_k = max(buffers.keys(), key=lambda k: buffers[k][1])
                old_rows, _ = buffers.pop(largest_k)
                _flush_group(largest_k, old_rows)
                if getattr(raw_conn, "_dm_force_dyn_part", False) or state.prefer_dynamic_partition:
                    force_dyn_conn = True

            if part_key_tuple in buffers:
                buf_rows, buf_bytes = buffers[part_key_tuple]
            else:
                buf_rows, buf_bytes = [], 0
            buf_rows.append(row)
            buf_bytes += est_row_bytes
            if not state.vector_explode_disabled:
                cur_max_rows, cur_max_bytes = state.effective_vector_limits()
            else:
                cur_max_rows = state.effective_max_rows(base_max_rows)
                cur_max_bytes = MAX_INCEPTOR_SQL_BYTES
            if len(buf_rows) >= cur_max_rows or buf_bytes >= cur_max_bytes:
                buffers.pop(part_key_tuple, None)
                _flush_group(part_key_tuple, buf_rows)
                if getattr(raw_conn, "_dm_force_dyn_part", False) or state.prefer_dynamic_partition:
                    force_dyn_conn = True
            else:
                buffers[part_key_tuple] = (buf_rows, buf_bytes)

        for gk, (buf_rows, _) in list(buffers.items()):
            _flush_group(gk, buf_rows)

        return len(rows)
