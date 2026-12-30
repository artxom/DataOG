"""Tool #3: 表结构提取与跨库同步引擎 (rdam.ddl_sync 系统化升级, tool_id='ddl_extract_restore').

核心能力：
- 支持三种业务模式：
  1) direct_sync（双库直连同步：源库实时提取 → 双向方言清洗 → 目标库安全备份重建与数据回插）；
  2) extract_only（提取导出：批量提取结构化 DDL，支持落盘至工作区快照仓并导出 .sql / rdam.ddl_sync_meta 兼容 .csv / .json）；
  3) restore_snapshot（快照/文件还原：从工作区快照或离线导入的 .json/.csv/.sql 还原至目标库）。
- 完整继承并加固 rdam.ddl_sync 全部核心特性：
  5s 锁超时防护、单表原子事务、63 字节 UTF-8 安全碰撞免费备份命名（含 owned 序列/索引/PG10+ 声明式子分区树）、
  同名列跳过生成列与类型安全回插（含 OVERRIDING SYSTEM VALUE）、序列 setval 重同步、Pass 2 延迟外键、
  回插失败可选整表原子回滚 (rollback) 或保留备份表 (keep_backup)、表级并发互斥锁与不可变 SHA-256 审计账本。
"""

from __future__ import annotations

import contextlib
import datetime
import inspect
import re
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .. import concurrency as _concurrency_mod
from .. import db_session as _db_session_mod
from ..audit import AuditService
from ..concurrency import (
    DEFAULT_CONCURRENCY,
    normalize_concurrency,
    resolve_effective_concurrency,
    run_parallel_with_sessions,
    should_stop,
)
from ..db_session import (
    get_connection_profile_snapshot,
    open_readonly_session,
    open_writable_session,
)
from ..run_lifecycle import (
    RunLifecycleGuard,
    acquire_table_locks_safely,
    register_progress_terminator,
)
from ..ddl_sanitizer import (
    extract_ddl_column_names,
    is_ddl_sync_backup_table,
    is_excluded_backup_table,
    is_system_schema,
    parse_ddl_sync_backup_table,
    sanitize_ddl_for_target,
)
from ..ddl_snapshots import DdlSnapshotService, normalize_ddl_item
from ..dialects import create_dialect_adapter
from ..dialects.base import compile_table_rule, pattern_matches
from .base import BaseTool, ToolCategory, ToolDescriptor

_VALID_MODES = frozenset({"direct_sync", "extract_only", "restore_snapshot"})
_VALID_EXISTING_POLICIES = frozenset({"backup_rebuild", "skip_existing", "rebuild_no_data"})
_VALID_RESTORE_ERROR_POLICIES = frozenset({"rollback", "keep_backup"})
_INCEPTOR_DB_TYPES = frozenset({"INCEPTOR", "ARGODB"})
_BACKUP_NAME_IN_MSG_RE = re.compile(r"备份为\s*\[([^\]]+)\]")
_TRANSPORT_ERR_FALLBACK_RE = re.compile(
    r"(?:timed\s*out|timeout|broken\s*pipe|connection\s*reset|eof\b|unexpected\s*eof|"
    r"socket\s*(?:closed|error|timeout)|thrift|transport|seq_?id|invalid\s*session|"
    r"session\s*(?:closed|expired|invalid)|connection\s*(?:closed|lost|aborted|refused))",
    re.IGNORECASE,
)


def _is_transport_broken_exc(exc: Optional[BaseException]) -> bool:
    """判断异常（含 __cause__/__context__ 链）是否表明底层数据库连接/Thrift 通道已断开或失步."""
    cur: Optional[BaseException] = exc
    seen: set[int] = set()
    fn = getattr(_db_session_mod, "is_transport_broken_error", None)
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if callable(fn):
            try:
                if bool(fn(cur)):
                    return True
            except Exception:
                pass
        if isinstance(cur, (TimeoutError, BrokenPipeError, ConnectionResetError, ConnectionAbortedError, EOFError, OSError)):
            return True
        if _TRANSPORT_ERR_FALLBACK_RE.search(str(cur) or ""):
            return True
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    return False


def _resolve_ddl_timeout_sec(db_type: str, options: Optional[Dict[str, Any]], *, writable: bool) -> int:
    """按方言与显式选项解析 DDL 同步语句超时（秒）：
    - options.timeout_sec > 0：直接采用用户显式值（10..3600s）；
    - options.timeout_sec == 0（方言自动）：
      * Inceptor / ArgoDB：可写 600s / 只读 180s（严禁再被 lock_timeout*6 夹死在 60s）；
      * DWS / PostgreSQL / SQLite：严格保持原行为（可写 max(60, lock_timeout_sec*6) / 只读 60s）。
    """
    opts = options or {}
    req = int(opts.get("timeout_sec") or 0)
    if req > 0:
        return max(10, min(3600, req))
    norm_db = str(db_type or "").strip().upper()
    if norm_db in _INCEPTOR_DB_TYPES:
        return 600 if writable else 180
    if writable:
        lock_to = max(1, int(opts.get("lock_timeout_sec") or 5))
        return max(60, lock_to * 6)
    return 60


def _open_ddl_session(
    ctx: Any,
    connection_id: str,
    *,
    writable: bool,
    timeout_sec: int,
    supports_savepoint: bool = True,
    run_handle: Any = None,
    cancel_event: Any = None,
    progress_cb: Optional[Callable[..., None]] = None,
) -> Any:
    """安全调用 open_readonly_session / open_writable_session，向后兼容不同参数签名与单测桩."""
    fn = open_writable_session if writable else open_readonly_session
    kwargs: Dict[str, Any] = {"timeout_sec": int(timeout_sec)}
    if writable:
        kwargs["supports_savepoint"] = bool(supports_savepoint)
    try:
        sig_params = inspect.signature(fn).parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
    except Exception:
        sig_params = {}
        has_var_kw = True

    if run_handle is not None and (has_var_kw or "run_handle" in sig_params):
        kwargs["run_handle"] = run_handle
    if cancel_event is not None and (has_var_kw or "cancel_event" in sig_params):
        kwargs["cancel_event"] = cancel_event
    if progress_cb is not None and (has_var_kw or "progress_cb" in sig_params):
        kwargs["progress_cb"] = progress_cb
    return fn(ctx, connection_id, **kwargs)


def _normalize_col_type_for_diff(raw_type: str) -> str:
    """将数据库列类型归一化为可比较基元，避免同义词（如 int4 vs integer / varchar vs character varying）误报."""
    t = re.sub(r"\s+", " ", str(raw_type or "").strip().lower())
    if not t:
        return ""
    t = re.sub(r"\bcharacter\s+varying\b", "varchar", t)
    t = re.sub(r"\bvarchar2\b", "varchar", t)
    t = re.sub(r"\bnvarchar2?\b", "varchar", t)
    t = re.sub(r"\bcharacter\b", "char", t)
    t = re.sub(r"\bdouble\s+precision\b", "double", t)
    t = re.sub(r"\bfloat8\b", "double", t)
    t = re.sub(r"\bfloat4\b", "real", t)
    t = re.sub(r"\bint8\b", "bigint", t)
    t = re.sub(r"\bint4\b", "int", t)
    t = re.sub(r"\binteger\b", "int", t)
    t = re.sub(r"\bint2\b", "smallint", t)
    t = re.sub(r"\bboolean\b", "bool", t)
    t = re.sub(r"\bnumeric\b", "decimal", t)
    t = re.sub(r"\btimestamp\s+without\s+time\s+zone\b", "timestamp", t)
    t = re.sub(r"\s*\(\s*", "(", t)
    t = re.sub(r"\s*,\s*", ",", t)
    t = re.sub(r"\s*\)", ")", t)
    return t


def _split_top_level_ddl_items(body: str) -> List[str]:
    """按顶层逗号拆分 CREATE TABLE 列定义体（跳过引号与嵌套圆括号/尖括号）."""
    parts: List[str] = []
    buf: List[str] = []
    p_depth = 0
    a_depth = 0
    in_sq = False
    in_dq = False
    in_bt = False
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if in_sq:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(body[i + 1])
                i += 2
                continue
            if ch == "'":
                if i + 1 < n and body[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_sq = False
            i += 1
            continue
        if in_dq:
            buf.append(ch)
            if ch == '"':
                if i + 1 < n and body[i + 1] == '"':
                    buf.append('"')
                    i += 2
                    continue
                in_dq = False
            i += 1
            continue
        if in_bt:
            buf.append(ch)
            if ch == "`":
                in_bt = False
            i += 1
            continue
        if ch == "'":
            in_sq = True
        elif ch == '"':
            in_dq = True
        elif ch == "`":
            in_bt = True
        elif ch == "(":
            p_depth += 1
        elif ch == ")" and p_depth > 0:
            p_depth -= 1
        elif ch == "<":
            a_depth += 1
        elif ch == ">" and a_depth > 0:
            a_depth -= 1
        elif ch == "," and p_depth == 0 and a_depth == 0:
            seg = "".join(buf).strip()
            if seg:
                parts.append(seg)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _extract_paren_block(text: str, open_pos: int) -> Tuple[str, int]:
    """提取从 open_pos ('(') 到匹配 ')' 之间的内容，返回 (inner, close_pos)."""
    if open_pos < 0 or open_pos >= len(text) or text[open_pos] != "(":
        return ("", -1)
    depth = 0
    in_sq = False
    in_dq = False
    in_bt = False
    i = open_pos
    n = len(text)
    while i < n:
        ch = text[i]
        if in_sq:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                in_sq = False
            i += 1
            continue
        if in_dq:
            if ch == '"':
                if i + 1 < n and text[i + 1] == '"':
                    i += 2
                    continue
                in_dq = False
            i += 1
            continue
        if in_bt:
            if ch == "`":
                in_bt = False
            i += 1
            continue
        if ch == "'":
            in_sq = True
        elif ch == '"':
            in_dq = True
        elif ch == "`":
            in_bt = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return (text[open_pos + 1 : i], i)
        i += 1
    return ("", -1)


_DDL_COL_STOP_RE = re.compile(
    r"\b(?:NOT\s+NULL|NULL|DEFAULT|COMMENT|PRIMARY\s+KEY|UNIQUE|CHECK|REFERENCES|"
    r"GENERATED|COLLATE|CONSTRAINT|AUTO_INCREMENT|NOT\s+ENFORCED)\b",
    re.IGNORECASE,
)
_DDL_CONSTRAINT_START_RE = re.compile(
    r"^(?:PRIMARY|UNIQUE|CHECK|FOREIGN|CONSTRAINT|PARTIAL|LIKE|EXCLUDE|INDEX|KEY|SHARD)\b",
    re.IGNORECASE,
)


def _extract_ddl_column_types(ddl_sql: str) -> Dict[str, str]:
    """从 CREATE TABLE DDL（含 Hive PARTITIONED BY）提取 {col_name_lower: raw_type}."""
    s = str(ddl_sql or "")
    m = re.search(
        r"CREATE\s+(?:(?:UNLOGGED|TEMP|TEMPORARY|EXTERNAL|TRANSACTIONAL|HOLODESK)\s+)*TABLE\s+"
        r"(?:IF\s+NOT\s+EXISTS\s+)?(?:[^\s(]+)\s*\(",
        s,
        re.IGNORECASE,
    )
    if not m:
        return {}
    body, close_idx = _extract_paren_block(s, m.end() - 1)
    if close_idx < 0:
        return {}

    col_types: Dict[str, str] = {}

    def _parse_block(block: str) -> None:
        for seg in _split_top_level_ddl_items(block):
            item = re.sub(r"^\s*--[^\n]*\n?", "", seg).strip()
            if not item or _DDL_CONSTRAINT_START_RE.match(item):
                continue
            m_col = re.match(r'^(?:"([^"]+)"|`([^`]+)`|([A-Za-z_\u4e00-\u9fff][A-Za-z0-9_$\u4e00-\u9fff]*))\s+(.+)$', item, re.DOTALL)
            if not m_col:
                continue
            cname = (m_col.group(1) or m_col.group(2) or m_col.group(3) or "").strip()
            rest = m_col.group(4).strip()
            m_stop = _DDL_COL_STOP_RE.search(rest)
            raw_t = rest[: m_stop.start()].strip() if m_stop else rest.strip()
            raw_t = re.sub(r"\s+", " ", raw_t).rstrip(",")
            if cname and raw_t:
                col_types[cname.lower()] = raw_t

    _parse_block(body)
    tail = s[close_idx + 1 :]
    m_pb = re.search(
        r"\bPARTITIONED\s+BY\s+(?:(?:SINGLE\s+VALUE|VALUE|RANGE|LIST)\s*)?\(",
        tail,
        re.IGNORECASE,
    )
    if m_pb:
        p_body, _ = _extract_paren_block(tail, m_pb.end() - 1)
        if p_body:
            _parse_block(p_body)
    return col_types


def _detect_ddl_storage_engine_hint(ddl_sql: str, explicit_storage: str = "") -> str:
    """提取用于 Step 2 差异比对的归一化存储引擎标签（空串表示未知）."""
    raw_exp = str(explicit_storage or "").strip().upper()
    if raw_exp:
        if "HOLODESK" in raw_exp or "ARGODB" in raw_exp:
            return "HOLODESK"
        if "HYPERDRIVE" in raw_exp:
            return "HYPERDRIVE"
        if "HYPERBASE" in raw_exp:
            return "HYPERBASE"
        if "ORC" in raw_exp and "ACID" in raw_exp:
            return "ORC_ACID"
        if "ORC" in raw_exp:
            return "ORC"
        if "PARQUET" in raw_exp:
            return "PARQUET"
        if "列存" in raw_exp or "COLUMN" in raw_exp:
            return "COLUMN"
        if "行存" in raw_exp or "ROW" in raw_exp:
            return "ROW"
    low = str(ddl_sql or "").lower()
    if not low.strip():
        return ""
    if "stored as holodesk" in low or "holodeskstoragehandler" in low or "create holodesk table" in low:
        return "HOLODESK"
    if "stored as hyperdrive" in low or "hyperdrivestoragehandler" in low:
        return "HYPERDRIVE"
    if "stored as hyperbase" in low or "hyperbasestoragehandler" in low:
        return "HYPERBASE"
    is_txn = bool(re.search(r"['\"]transactional['\"]\s*=\s*['\"]true['\"]", low)) or "create transactional table" in low
    if "stored as orc" in low or "orcinputformat" in low or "acidoutputformat" in low or is_txn:
        return "ORC_ACID" if is_txn else "ORC"
    if "stored as parquet" in low or "parquetinputformat" in low:
        return "PARQUET"
    if re.search(r"\borientation\s*=\s*column\b", low):
        return "COLUMN"
    if re.search(r"\borientation\s*=\s*row\b", low):
        return "ROW"
    return ""


def _extract_ddl_partition_keys_hint(ddl_sql: str) -> List[str]:
    """从 CREATE TABLE DDL 中提取归一化分区键名列表（未分区返回空列表）."""
    s = str(ddl_sql or "")
    m = re.search(
        r"\bPARTITION(?:ED)?\s+BY\s+(?:(?:SINGLE\s+VALUE|VALUE|RANGE|LIST|HASH)\s*)?\(",
        s,
        re.IGNORECASE,
    )
    if not m:
        return []
    inner, _ = _extract_paren_block(s, m.end() - 1)
    if not inner:
        return []
    keys: List[str] = []
    for seg in _split_top_level_ddl_items(inner):
        tok = seg.strip()
        if not tok:
            continue
        first = tok.split()[0].strip('"`').strip()
        if first and first.lower() not in [k.lower() for k in keys]:
            keys.append(first)
    return keys


def _extract_backup_tables_from_audit_detail(detail: Dict[str, Any]) -> List[Dict[str, Any]]:
    """从审计批次详情（兼容新旧版本）提取严格符合白名单的备份表清单."""
    run = detail.get("run") or {}
    snap = run.get("plan_snapshot") or {}
    items = detail.get("items") or []

    out: List[Dict[str, Any]] = []
    seen: set[Tuple[str, str]] = set()

    for raw in snap.get("backup_tables") or []:
        if not isinstance(raw, dict):
            continue
        sch = str(raw.get("schema_name") or "").strip().strip('"').strip("`")
        tbl = str(raw.get("table_name") or "").strip().strip('"').strip("`")
        if not tbl or not is_ddl_sync_backup_table(tbl) or is_system_schema(sch):
            continue
        key = (sch.lower(), tbl.lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "schema_name": sch,
                "table_name": tbl,
                "fq_name": f"{sch}.{tbl}" if sch else tbl,
                "origin_fq_name": str(raw.get("origin_fq_name") or ""),
                "restored_rows": int(raw.get("restored_rows") or 0),
            }
        )

    if out:
        return out

    # 兼容 v1.1.0 / v1.1.1 历史回执：从 TABLE_SUMMARY 的 error_message 精准解析 "备份为 [xxx]"
    for it in items:
        if str(it.get("phase") or "") != "TABLE_SUMMARY":
            continue
        msg = str(it.get("error_message") or "")
        m = _BACKUP_NAME_IN_MSG_RE.search(msg)
        if not m:
            continue
        bak_tbl = str(m.group(1) or "").strip().strip('"').strip("`")
        sch = str(it.get("schema_name") or "").strip().strip('"').strip("`")
        orig_tbl = str(it.get("table_name") or "").strip().strip('"').strip("`")
        if not bak_tbl or not is_ddl_sync_backup_table(bak_tbl) or is_system_schema(sch):
            continue
        key = (sch.lower(), bak_tbl.lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "schema_name": sch,
                "table_name": bak_tbl,
                "fq_name": f"{sch}.{bak_tbl}" if sch else bak_tbl,
                "origin_fq_name": f"{sch}.{orig_tbl}" if (sch and orig_tbl) else orig_tbl,
                "restored_rows": int(it.get("affected_rows") or 0),
            }
        )
    return out

DEFAULT_DDL_SYNC_OPTIONS: Dict[str, Any] = {
    "existing_table_policy": "backup_rebuild",  # backup_rebuild | skip_existing | rebuild_no_data
    "on_restore_error": "rollback",  # rollback | keep_backup
    "lock_timeout_sec": 5,
    "timeout_sec": 0,  # 0 = 方言自动（DWS/PG 沿用 max(60, lock_timeout*6)，Inceptor 默认 600s）
    "target_schema_override": "",
    "include_indexes": True,
    "include_comments": True,
    "include_foreign_keys": True,
    "include_partitions": True,
    "exclude_backup_tables": True,
    "escape_underscore_in_patterns": True,
    "continue_on_error": True,
    "save_snapshot": True,
    "snapshot_name": "",
    "concurrency": DEFAULT_CONCURRENCY,
}


def _format_duration_sec(ms: int) -> str:
    return f"{round(max(0, ms) / 1000.0, 2):.2f}s"


def _format_concurrency_desc(effective: int, note: str = "") -> str:
    eff = max(1, int(effective or 1))
    base = f"{eff} 线程并行" if eff > 1 else "1 线程"
    clean_note = str(note or "").strip()
    return f"{base}（{clean_note}）" if clean_note else base


def _apply_local_search_path(
    sess: Any,
    tgt_dialect: Any,
    schema_name: str,
    *,
    savepoint_name: str = "sp_search_path",
    executed_sqls: Optional[List[str]] = None,
) -> None:
    """在事务内仅将 search_path 锁定为目标 Schema（严禁硬编码拼接不存在的 public）."""
    clean = str(schema_name or "").strip()
    if not clean:
        return
    q_sp = tgt_dialect.quote_ident(clean)
    set_sql = f"SET LOCAL search_path TO {q_sp}"
    try:
        with sess.savepoint(savepoint_name):
            sess.execute(set_sql)
        if executed_sqls is not None:
            executed_sqls.append(set_sql)
        return
    except Exception:
        pass
    try:
        with sess.savepoint(f"{savepoint_name}_cfg"):
            sess.execute("SELECT pg_catalog.set_config('search_path', %s, true)", (q_sp,))
        if executed_sqls is not None:
            executed_sqls.append(f"SELECT pg_catalog.set_config('search_path', '{q_sp}', true)")
    except Exception:
        pass


def _merge_options(raw_opts: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    merged = dict(DEFAULT_DDL_SYNC_OPTIONS)
    if isinstance(raw_opts, dict):
        for k, v in raw_opts.items():
            if v is not None:
                merged[k] = v

    ep = str(merged.get("existing_table_policy") or "backup_rebuild").strip().lower()
    if ep not in _VALID_EXISTING_POLICIES:
        raise ValueError(f"非法已有表冲突策略 [{ep}]，可选: {', '.join(sorted(_VALID_EXISTING_POLICIES))}")
    merged["existing_table_policy"] = ep

    re_pol = str(merged.get("on_restore_error") or "rollback").strip().lower()
    if re_pol not in _VALID_RESTORE_ERROR_POLICIES:
        raise ValueError(f"非法回插异常处理策略 [{re_pol}]，可选: {', '.join(sorted(_VALID_RESTORE_ERROR_POLICIES))}")
    merged["on_restore_error"] = re_pol

    merged["lock_timeout_sec"] = max(1, min(300, int(merged.get("lock_timeout_sec") or 5)))
    merged["timeout_sec"] = max(0, min(3600, int(merged.get("timeout_sec") or 0)))
    merged["target_schema_override"] = str(merged.get("target_schema_override") or "").strip().strip('"').strip("`")
    merged["include_indexes"] = bool(merged.get("include_indexes", True))
    merged["include_comments"] = bool(merged.get("include_comments", True))
    merged["include_foreign_keys"] = bool(merged.get("include_foreign_keys", True))
    merged["include_partitions"] = bool(merged.get("include_partitions", True))
    merged["exclude_backup_tables"] = bool(merged.get("exclude_backup_tables", True))
    merged["escape_underscore_in_patterns"] = bool(merged.get("escape_underscore_in_patterns", True))
    merged["continue_on_error"] = bool(merged.get("continue_on_error", True))
    merged["save_snapshot"] = bool(merged.get("save_snapshot", True))
    merged["snapshot_name"] = str(merged.get("snapshot_name") or "").strip()
    merged["concurrency"] = normalize_concurrency(merged.get("concurrency"), default=DEFAULT_CONCURRENCY)
    return merged


def _normalize_pattern_for_all(raw_patterns: str, default_schema: str) -> str:
    """兼容 rdam.ddl_sync 中传入 'all' 表示默认 Schema 全表 (%)."""
    tokens = [t.strip() for t in re.split(r"[,，;\n]+", str(raw_patterns or "")) if t.strip()]
    out: List[str] = []
    for tok in tokens:
        if tok.lower() == "all":
            out.append(f"{default_schema}.%" if default_schema else "%")
        else:
            out.append(tok)
    return ", ".join(out)


def _split_raw_rule_tokens(selected_tables: Sequence[str], table_patterns: str) -> List[Tuple[str, bool]]:
    """展开勾选表 (allow_wild=False) 与手写通配规则 (allow_wild=True) 为有序去重列表."""
    raw_items: List[Tuple[str, bool]] = []
    seen: set[Tuple[str, bool]] = set()
    for s in selected_tables or ():
        clean = str(s or "").strip()
        if clean and (clean, False) not in seen:
            seen.add((clean, False))
            raw_items.append((clean, False))
    for tok in re.split(r"[,，;\n]+", str(table_patterns or "")):
        clean = tok.strip()
        if clean and (clean, True) not in seen:
            seen.add((clean, True))
            raw_items.append((clean, True))
    return raw_items


def _collect_explicit_table_keys(
    selected_tables: Sequence[str],
    table_patterns: str,
    *,
    escape_underscore: bool,
) -> set[str]:
    """收集精确点名的表（含勾选表及 table_patterns 中不含通配符的精确表名），避免被 exclude_backup_tables 误滤."""
    explicit_low: set[str] = set()
    for raw_tok, allow_wild in _split_raw_rule_tokens(selected_tables, table_patterns):
        if allow_wild and raw_tok.lower() == "all":
            continue
        s, t, is_wild = compile_table_rule(
            raw_tok,
            default_schema="",
            escape_underscore=(escape_underscore if allow_wild else True),
        )
        if not t or (allow_wild and is_wild):
            continue
        explicit_low.add(t.lower())
        if s:
            explicit_low.add(f"{s}.{t}".lower())
        explicit_low.add(raw_tok.strip().strip('"').strip("`").lower())
    return explicit_low


def _rule_hits_any(
    raw_tok: str,
    allow_wild: bool,
    resolved: Sequence[Tuple[str, str]],
    *,
    default_schema: str,
    escape_underscore: bool,
    allow_any_schema_for_bare: bool = True,
) -> bool:
    """判断单条表规则是否至少命中了一张表."""
    if allow_wild and raw_tok.lower() == "all":
        return len(resolved) > 0
    has_dot = "." in raw_tok
    sp, tp, is_wild = compile_table_rule(
        raw_tok,
        default_schema="" if (not has_dot and allow_any_schema_for_bare) else default_schema,
        escape_underscore=(escape_underscore if allow_wild else True),
    )
    if not tp:
        return True
    eff_esc = True if (not allow_wild or not is_wild) else escape_underscore
    return any(
        ((not sp) or pattern_matches(ms, sp, escape_underscore=eff_esc))
        and pattern_matches(mt, tp, escape_underscore=eff_esc)
        for (ms, mt) in resolved
    )


def _find_unmatched_ddl_rules(
    selected_tables: Sequence[str],
    table_patterns: str,
    resolved: Sequence[Tuple[str, str]],
    *,
    default_schema: str,
    escape_underscore: bool,
) -> List[str]:
    """检测哪些显式勾选表或规则在来源端未命中任何对象，供预检精准提示."""
    unmatched: List[str] = []
    for raw_tok, allow_wild in _split_raw_rule_tokens(selected_tables, table_patterns):
        if not _rule_hits_any(
            raw_tok,
            allow_wild,
            resolved,
            default_schema=default_schema,
            escape_underscore=escape_underscore,
            allow_any_schema_for_bare=True,
        ):
            if raw_tok not in unmatched:
                unmatched.append(raw_tok)
    return unmatched


def _collect_schemaless_fallback_rules(
    selected_tables: Sequence[str],
    table_patterns: str,
    resolved: Sequence[Tuple[str, str]],
    *,
    default_schema: str,
    escape_underscore: bool,
) -> Tuple[List[str], List[str]]:
    """收集在当前默认 Schema 下未命中的无 Schema 规则，回退至全用户 Schema 检索，返回 (exact_rules, wild_rules)."""
    exact_fallbacks: List[str] = []
    wild_fallbacks: List[str] = []
    for raw_tok, allow_wild in _split_raw_rule_tokens(selected_tables, table_patterns):
        if allow_wild and raw_tok.lower() == "all":
            if not resolved and "%.%" not in wild_fallbacks:
                wild_fallbacks.append("%.%" )
            continue
        if "." in raw_tok:
            continue
        if _rule_hits_any(
            raw_tok,
            allow_wild,
            resolved,
            default_schema=default_schema,
            escape_underscore=escape_underscore,
            allow_any_schema_for_bare=False,
        ):
            continue
        _, tp, is_wild = compile_table_rule(
            raw_tok,
            default_schema="",
            escape_underscore=(escape_underscore if allow_wild else True),
        )
        if not tp:
            continue
        fb = f"%.{tp}"
        if allow_wild and is_wild:
            if fb not in wild_fallbacks:
                wild_fallbacks.append(fb)
        else:
            if fb not in exact_fallbacks:
                exact_fallbacks.append(fb)
    return exact_fallbacks, wild_fallbacks


def _filter_items_by_selection(
    items: Sequence[Dict[str, Any]],
    *,
    selected_tables: Sequence[str],
    table_patterns: str,
    default_schema: str,
    escape_underscore: bool,
) -> List[Dict[str, Any]]:
    """按前端勾选或通配规则过滤快照条目；两者皆空时返回全部."""
    sel_clean = [str(x).strip() for x in (selected_tables or ()) if str(x).strip()]
    pat_clean = str(table_patterns or "").strip()
    if not sel_clean and not pat_clean:
        return list(items)

    rules: List[Tuple[str, str, bool]] = []
    for fq in sel_clean:
        s, t, _ = compile_table_rule(fq, default_schema=default_schema, escape_underscore=True)
        if t:
            rules.append((s, t, False))
    for tok in re.split(r"[,，;\n]+", pat_clean):
        t_raw = tok.strip()
        if not t_raw:
            continue
        if t_raw.lower() == "all":
            return list(items)
        s, t, is_wild = compile_table_rule(t_raw, default_schema="", escape_underscore=escape_underscore)
        if t:
            rules.append((s, t, is_wild))

    if not rules:
        return list(items)

    matched: List[Dict[str, Any]] = []
    for it in items:
        sch = str(it.get("schema_name") or "")
        tbl = str(it.get("table_name") or "")
        for sp, tp, is_wild in rules:
            eff_esc = True if not is_wild else escape_underscore
            sch_ok = (not sp) or pattern_matches(sch, sp, escape_underscore=eff_esc)
            tbl_ok = pattern_matches(tbl, tp, escape_underscore=eff_esc)
            if sch_ok and tbl_ok:
                matched.append(it)
                break
    return matched


class _DdlSyncProgressStore:
    """线程安全的 DDL 结构同步实时进度缓存（供前端 SVG 环形进度与逐表队列轮询）."""

    def __init__(self, max_entries: int = 64) -> None:
        self._lock = threading.Lock()
        self._max_entries = max_entries
        self._items: Dict[str, Dict[str, Any]] = {}

    def init_run(
        self,
        key: str,
        *,
        run_id: str,
        mode: str,
        connection_label: str,
        tables: List[str],
        requested_concurrency: int = 1,
        concurrency: int = 1,
        concurrency_note: str = "",
    ) -> None:
        if not key:
            return
        now = time.monotonic()
        phases = (
            ["提取结构", "保存快照"]
            if mode == "extract_only"
            else ["备份原表", "重建结构", "回插数据", "延迟外键"]
        )
        with self._lock:
            if len(self._items) >= self._max_entries:
                oldest = sorted(self._items.items(), key=lambda kv: kv[1].get("_ts", 0.0))
                for k, _ in oldest[: max(1, len(self._items) - self._max_entries + 1)]:
                    self._items.pop(k, None)
            self._items[key] = {
                "_ts": now,
                "_started_mono": now,
                "task_id": key,
                "run_id": run_id,
                "mode": mode,
                "connection_label": connection_label,
                "status": "RUNNING",
                "percent": 5,
                "total_steps": max(1, len(tables)),
                "done_steps": 0,
                "requested_concurrency": max(1, int(requested_concurrency or 1)),
                "concurrency": max(1, int(concurrency or 1)),
                "concurrency_note": str(concurrency_note or ""),
                "active_workers": 0,
                "active_tables": [],
                "active_table": tables[0] if tables else "",
                "active_stage": phases[0],
                "phases": phases,
                "active_phase_idx": 0,
                "fk_total": 0,
                "fk_succeeded": 0,
                "fk_failed": 0,
                "tables": [
                    {
                        "fq_name": fq,
                        "status": "PENDING",
                        "stage": "",
                        "action_kind": "",
                        "backup_name": "",
                        "restored_rows": 0,
                        "duration_ms": 0,
                        "message": "",
                    }
                    for fq in tables
                ],
            }

    def update(
        self,
        key: str,
        *,
        run_id: Optional[str] = None,
        percent: Optional[int] = None,
        done_steps: Optional[int] = None,
        done_steps_delta: int = 0,
        active_table: Optional[str] = None,
        active_stage: Optional[str] = None,
        active_phase_idx: Optional[int] = None,
        status: Optional[str] = None,
        fk_total: Optional[int] = None,
        fk_succeeded: Optional[int] = None,
        fk_failed: Optional[int] = None,
        table_idx: Optional[int] = None,
        table_patch: Optional[Dict[str, Any]] = None,
    ) -> None:
        if not key:
            return
        with self._lock:
            rec = self._items.get(key)
            if not rec:
                return
            rec["_ts"] = time.monotonic()
            if run_id is not None:
                rec["run_id"] = str(run_id)
            if table_idx is not None and table_patch and 0 <= table_idx < len(rec["tables"]):
                rec["tables"][table_idx].update(table_patch)

            running_tables = [t["fq_name"] for t in rec["tables"] if t.get("status") == "RUNNING"]
            rec["active_tables"] = running_tables
            rec["active_workers"] = len(running_tables)

            if done_steps_delta:
                rec["done_steps"] = min(
                    rec["total_steps"],
                    max(0, int(rec["done_steps"]) + int(done_steps_delta)),
                )
            elif done_steps is not None:
                rec["done_steps"] = max(int(rec["done_steps"]), max(0, int(done_steps)))

            if percent is not None:
                rec["percent"] = max(int(rec["percent"]), max(0, min(100, int(percent))))
            elif done_steps_delta:
                auto_max = 88 if rec["mode"] != "extract_only" else 85
                auto_pct = 10 + int((auto_max - 10) * rec["done_steps"] / max(1, rec["total_steps"]))
                rec["percent"] = max(int(rec["percent"]), min(auto_max, auto_pct))

            if active_table is not None:
                rec["active_table"] = str(active_table)
            elif running_tables and rec.get("active_table") not in running_tables:
                rec["active_table"] = running_tables[0]

            if active_stage is not None:
                rec["active_stage"] = str(active_stage)
            if active_phase_idx is not None:
                rec["active_phase_idx"] = int(active_phase_idx)
            if status is not None:
                rec["status"] = str(status)
            if fk_total is not None:
                rec["fk_total"] = int(fk_total)
            if fk_succeeded is not None:
                rec["fk_succeeded"] = int(fk_succeeded)
            if fk_failed is not None:
                rec["fk_failed"] = int(fk_failed)

    def finalize_pending(self, key: str, *, status: str, message: str) -> None:
        if not key:
            return
        with self._lock:
            rec = self._items.get(key)
            if not rec:
                return
            rec["_ts"] = time.monotonic()
            for t in rec["tables"]:
                if t.get("status") == "PENDING":
                    t["status"] = status
                    t["stage"] = ""
                    t["message"] = message
            running_tables = [t["fq_name"] for t in rec["tables"] if t.get("status") == "RUNNING"]
            rec["active_tables"] = running_tables
            rec["active_workers"] = len(running_tables)

    def mark_terminal(self, key: str, status: str, message: str = "") -> None:
        clean_key = str(key or "").strip()
        if not clean_key:
            return
        term_status = str(status or "INTERRUPTED").strip().upper()
        term_msg = str(message or "").strip() or (
            "任务已取消" if term_status == "CANCELLED" else "任务已异常中断"
        )
        stage_label = (
            "已取消"
            if term_status == "CANCELLED"
            else ("已中断" if term_status == "INTERRUPTED" else f"结束 ({term_status})")
        )
        with self._lock:
            targets: List[Dict[str, Any]] = []
            direct = self._items.get(clean_key)
            if direct is not None:
                targets.append(direct)
            else:
                for rec in self._items.values():
                    if rec.get("run_id") == clean_key or rec.get("task_id") == clean_key:
                        targets.append(rec)
            now = time.monotonic()
            for rec in targets:
                if str(rec.get("status") or "").upper() != "RUNNING":
                    continue
                rec["_ts"] = now
                rec["status"] = term_status
                rec["percent"] = 100
                rec["active_stage"] = stage_label
                rec["active_tables"] = []
                rec["active_workers"] = 0
                for t in rec.get("tables") or []:
                    if str(t.get("status") or "").upper() in ("RUNNING", "PENDING"):
                        t["status"] = term_status
                        t["stage"] = stage_label
                        t["message"] = term_msg

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        if not key:
            return None
        with self._lock:
            rec = self._items.get(key)
            if not rec:
                return None
            elapsed_ms = int((time.monotonic() - float(rec.get("_started_mono", time.monotonic()))) * 1000)
            snap = {k: v for k, v in rec.items() if not k.startswith("_")}
            snap["elapsed_ms"] = max(0, elapsed_ms)
            snap["tables"] = [dict(t) for t in rec["tables"]]
            snap["phases"] = list(rec["phases"])
            snap["active_tables"] = list(rec.get("active_tables") or [])
            return snap


DDL_SYNC_PROGRESS_STORE = _DdlSyncProgressStore()
register_progress_terminator(DDL_SYNC_PROGRESS_STORE.mark_terminal)


class DdlSyncTool(BaseTool):
    """表结构提取与跨库同步引擎（rdam.ddl_sync 系统化升级）."""

    @property
    def descriptor(self) -> ToolDescriptor:
        return ToolDescriptor(
            tool_id="ddl_extract_restore",
            name="表结构提取与跨库同步",
            category=ToolCategory.DDL_MIGRATION,
            version="1.4.1",
            summary=(
                "脱胎于 rdam.ddl_sync 存储过程，支持 PG / 华为 DWS / 星环 Inceptor / ArgoDB 跨库直连同步与离线快照搬迁、"
                "目标缺表自动新建、63 字节安全备份重建、同名列类型安全回插、序列自动重同步、Pass 2 延迟外键、一键备份表清理与 SHA-256 审计账本。"
            ),
            status="active",
            supported_dialects=("DWS", "POSTGRESQL", "INCEPTOR", "ARGODB", "SQLITE"),
            requires_write_access=True,
            supports_plan=True,
            supports_cancel=True,
            supports_retry=True,
            supports_ai_assist=True,
            capabilities=(
                "dual_connection",
                "ddl_extract",
                "ddl_sync",
                "ddl_snapshots",
                "backup_cleanup",
                "audit_ledger",
                "workspace_presets",
            ),
        )

    def _validate_inputs(self, params: Dict[str, Any]) -> Tuple[str, str, str, Dict[str, Any]]:
        mode = str(params.get("mode") or "direct_sync").strip().lower()
        if mode not in _VALID_MODES:
            raise ValueError(f"非法同步模式 [{mode}]，可选: direct_sync / extract_only / restore_snapshot")
        options = _merge_options(params.get("options"))
        src_conn_id = str(params.get("source_connection_id") or "").strip()
        tgt_conn_id = str(params.get("target_connection_id") or "").strip()

        if mode == "extract_only":
            if not src_conn_id:
                raise ValueError("请先选择来源数据源连接")
        elif mode == "direct_sync":
            if not src_conn_id:
                raise ValueError("请先选择来源数据源连接")
            if not tgt_conn_id:
                raise ValueError("请先选择目标数据源连接")
        else:  # restore_snapshot
            if not tgt_conn_id:
                raise ValueError("请先选择目标数据源连接")
            if not str(params.get("snapshot_id") or "").strip() and not (params.get("inline_items") or []):
                raise ValueError("请先选择工作区 DDL 快照或导入 DDL 文件")

        return mode, src_conn_id, tgt_conn_id, options

    def _extract_source_items(
        self,
        ctx: Any,
        *,
        source_connection_id: str,
        selected_tables: Sequence[str],
        table_patterns: str,
        options: Dict[str, Any],
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        run_handle: Any = None,
        on_resolved: Optional[Callable[[Dict[str, Any], List[Tuple[str, str]], int, str], None]] = None,
        on_table_start: Optional[Callable[[int, str, str], None]] = None,
        on_table_done: Optional[Callable[[int, str, str, bool, str], None]] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]:
        """从源库只读并发提取所有命中表的 DDL，返回 (src_prof_snap, src_env, extracted_items, extract_errors)."""
        src_snap = get_connection_profile_snapshot(ctx, source_connection_id)
        src_dialect = create_dialect_adapter(src_snap["db_type"], default_schema=src_snap["default_schema"])
        if not src_dialect.capabilities.supports_ddl_extract:
            raise ValueError(f"源数据源方言 [{src_dialect.capabilities.display_name}] 暂不支持结构化 DDL 提取")

        def _is_ext_cancelled() -> bool:
            if run_handle is not None and (run_handle.cancel_event.is_set() or run_handle.reclaimed):
                return True
            return bool(cancel_check and cancel_check())

        src_ro_timeout = _resolve_ddl_timeout_sec(src_snap["db_type"], options, writable=False)
        ext_cancel_ev = getattr(run_handle, "cancel_event", None) if run_handle is not None else None

        def _ext_session_hb(*_args: Any, **_kwargs: Any) -> None:
            if run_handle is not None:
                try:
                    run_handle.touch()
                except Exception:
                    pass

        with _open_ddl_session(
            ctx,
            source_connection_id,
            writable=False,
            timeout_sec=src_ro_timeout,
            run_handle=run_handle,
            cancel_event=ext_cancel_ev,
            progress_cb=_ext_session_hb if run_handle is not None else None,
        ) as sess:
            src_dialect.probe_runtime_mode(sess)
            src_env = src_dialect.probe_ddl_env(sess)
            cur_schema = src_dialect.get_current_schema(sess)
            esc_under = bool(options["escape_underscore_in_patterns"])
            eff_patterns = _normalize_pattern_for_all(table_patterns, cur_schema)
            resolved = src_dialect.resolve_tables(
                sess,
                selected_tables=selected_tables,
                table_patterns=eff_patterns,
                escape_underscore=esc_under,
            )

            # 若不带 Schema 前缀的裸表名 / 'all' 在默认 Schema (常为 public) 未命中，自动回退至全部非系统用户 Schema 检索
            exact_fbs, wild_fbs = _collect_schemaless_fallback_rules(
                selected_tables,
                table_patterns,
                resolved,
                default_schema=cur_schema,
                escape_underscore=esc_under,
            )
            if exact_fbs or wild_fbs:
                merged_seen = set(resolved)
                if exact_fbs:
                    for item_key in src_dialect.resolve_tables(
                        sess,
                        selected_tables=(),
                        table_patterns=", ".join(exact_fbs),
                        escape_underscore=True,
                    ):
                        if item_key not in merged_seen:
                            merged_seen.add(item_key)
                            resolved.append(item_key)
                if wild_fbs:
                    for item_key in src_dialect.resolve_tables(
                        sess,
                        selected_tables=(),
                        table_patterns=", ".join(wild_fbs),
                        escape_underscore=esc_under,
                    ):
                        if item_key not in merged_seen:
                            merged_seen.add(item_key)
                            resolved.append(item_key)
                resolved.sort(key=lambda x: (x[0].lower(), x[1].lower()))

            src_env["resolved_current_schema"] = cur_schema
            src_env["unmatched_rules"] = _find_unmatched_ddl_rules(
                selected_tables,
                table_patterns,
                resolved,
                default_schema=cur_schema,
                escape_underscore=esc_under,
            )

            # 过滤默认备份表/临时交换表（用户精确点选或精确输入的表不误滤）
            explicit_low = _collect_explicit_table_keys(
                selected_tables,
                table_patterns,
                escape_underscore=esc_under,
            )
            filtered_tables: List[Tuple[str, str]] = []
            for sch, tbl in resolved:
                fq = f"{sch}.{tbl}" if sch else tbl
                is_explicit = (fq.lower() in explicit_low) or (tbl.lower() in explicit_low)
                if options["exclude_backup_tables"] and not is_explicit and is_excluded_backup_table(tbl):
                    continue
                filtered_tables.append((sch, tbl))

            src_sql_compat = src_dialect.sql_compatibility
            src_server_ver = src_dialect.server_version

        ext_workers, ext_note = resolve_effective_concurrency(
            options["concurrency"],
            db_type=src_snap["db_type"],
            item_count=len(filtered_tables),
            writable=False,
        )
        if on_resolved:
            on_resolved(src_snap, filtered_tables, ext_workers, ext_note)

        if _is_ext_cancelled():
            raise RuntimeError("提取已取消")
        if not filtered_tables:
            return src_snap, src_env, [], []

        @contextlib.contextmanager
        def _extract_session_factory():
            with _open_ddl_session(
                ctx,
                source_connection_id,
                writable=False,
                timeout_sec=src_ro_timeout,
                run_handle=run_handle,
                cancel_event=ext_cancel_ev,
                progress_cb=_ext_session_hb if run_handle is not None else None,
            ) as w_sess:
                w_dialect = create_dialect_adapter(
                    src_snap["db_type"],
                    default_schema=src_snap["default_schema"],
                )
                w_dialect.sql_compatibility = src_sql_compat
                w_dialect.server_version = src_server_ver
                try:
                    w_dialect.probe_runtime_mode(w_sess)
                except Exception:
                    pass
                if not w_dialect.sql_compatibility and src_sql_compat:
                    w_dialect.sql_compatibility = src_sql_compat
                if not w_dialect.server_version and src_server_ver:
                    w_dialect.server_version = src_server_ver
                yield (w_sess, w_dialect)

        prog_lock = threading.Lock()
        prog_done = 0
        total = len(filtered_tables)

        def _extract_one(
            idx: int,
            pair: Tuple[str, str],
            sess_pair: Tuple[Any, Any],
        ) -> Optional[Tuple[bool, Dict[str, Any]]]:
            nonlocal prog_done
            if _is_ext_cancelled():
                return None
            if run_handle is not None:
                run_handle.touch()
            sch, tbl = pair
            w_sess, w_dialect = sess_pair
            if on_table_start:
                on_table_start(idx, sch, tbl)
            try:
                item = w_dialect.extract_table_ddl(w_sess, sch, tbl, env=src_env)
                msg = f"{item['col_count']} 列 · {item['storage_type']} · {item['dist_type']} · {item['part_type']}"
                if on_table_done:
                    on_table_done(idx, sch, tbl, True, msg)
                outcome: Tuple[bool, Dict[str, Any]] = (True, item)
            except Exception as exc:
                if _is_ext_cancelled():
                    return None
                err_obj = {
                    "schema_name": sch,
                    "table_name": tbl,
                    "fq_name": f"{sch}.{tbl}" if sch else tbl,
                    "error": str(exc),
                }
                if on_table_done:
                    on_table_done(idx, sch, tbl, False, str(exc))
                outcome = (False, err_obj)

            if run_handle is not None:
                run_handle.touch()
            if progress_cb:
                with prog_lock:
                    prog_done += 1
                    cur_done = prog_done
                pct = 10 + int(40 * cur_done / max(1, total))
                progress_cb(pct, "提取结构", f"正在提取 {sch}.{tbl} ({cur_done}/{total})…", cur_done, total)
            return outcome

        raw_results = run_parallel_with_sessions(
            filtered_tables,
            max_workers=ext_workers,
            session_factory=_extract_session_factory,
            worker_fn=_extract_one,
            cancel_check=_is_ext_cancelled,
            run_handle=run_handle,
        )
        if _is_ext_cancelled():
            raise RuntimeError("提取已取消")

        extracted: List[Dict[str, Any]] = []
        errors: List[Dict[str, Any]] = []
        for res in raw_results:
            if res is None:
                continue
            ok_flag, payload = res
            if ok_flag:
                extracted.append(payload)
            else:
                errors.append(payload)
        return src_snap, src_env, extracted, errors

    def _load_snapshot_items(
        self,
        ctx: Any,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        """加载快照或内联导入的 DDL 条目."""
        snap_id = str(params.get("snapshot_id") or "").strip()
        inline = params.get("inline_items") or []
        snap_meta: Dict[str, Any] = {
            "snapshot_id": snap_id,
            "name": str(params.get("snapshot_name") or ""),
            "source_db_type": "",
            "source_env_label": "外部导入",
        }
        raw_items: List[Dict[str, Any]] = []
        if snap_id:
            snap = DdlSnapshotService(ctx.store).get_snapshot(snap_id)
            snap_meta = {
                "snapshot_id": snap["snapshot_id"],
                "name": snap["name"],
                "source_db_type": snap.get("source_db_type") or "",
                "source_env_label": snap.get("source_env_label") or snap.get("source_db_type") or "工作区快照",
            }
            raw_items = list(snap.get("items") or [])
        elif inline:
            for it in inline:
                norm = normalize_ddl_item(it)
                if norm:
                    raw_items.append(norm)

        filtered = _filter_items_by_selection(
            raw_items,
            selected_tables=params.get("selected_tables") or [],
            table_patterns=str(params.get("table_patterns") or ""),
            default_schema="",
            escape_underscore=options["escape_underscore_in_patterns"],
        )
        return snap_meta, filtered

    def plan(
        self,
        ctx: Any,
        params: Dict[str, Any],
        *,
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """只读预检：提取源结构 + 双向方言清洗预览 + 目标库冲突与列差异诊断."""
        mode, src_conn_id, tgt_conn_id, options = self._validate_inputs(params)

        if progress_cb:
            progress_cb(5, "初始化", "正在嗅探环境与表清单…", 0, 1)

        src_snap: Dict[str, Any] = {}
        src_env: Dict[str, Any] = {}
        extract_errors: List[Dict[str, Any]] = []
        snapshot_meta: Dict[str, Any] = {}

        if mode in ("extract_only", "direct_sync"):
            src_snap, src_env, source_items, extract_errors = self._extract_source_items(
                ctx,
                source_connection_id=src_conn_id,
                selected_tables=params.get("selected_tables") or [],
                table_patterns=str(params.get("table_patterns") or ""),
                options=options,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
            )
        else:
            snapshot_meta, source_items = self._load_snapshot_items(ctx, params, options)
            src_env = {"env_name": snapshot_meta.get("source_env_label") or "工作区快照"}

        # 仅提取导出模式：直接返回提取清单
        if mode == "extract_only":
            plan_tables: List[Dict[str, Any]] = []
            for it in source_items:
                fq = f"{it['schema_name']}.{it['table_name']}" if it.get("schema_name") else it["table_name"]
                plan_tables.append(
                    {
                        "fq_name": fq,
                        "schema_name": it["schema_name"],
                        "table_name": it["table_name"],
                        "target_schema": it["schema_name"],
                        "target_fq_name": fq,
                        "action": "EXTRACT",
                        "status": "READY",
                        "col_count": int(it.get("col_count") or 0),
                        "storage_type": it.get("storage_type") or "",
                        "dist_type": it.get("dist_type") or "",
                        "part_type": it.get("part_type") or "",
                        "is_partitioned": bool(it.get("is_partitioned")),
                        "has_fk": bool(it.get("has_fk")),
                        "fk_count": 1 if it.get("has_fk") else 0,
                        "target_exists": False,
                        "target_has_data": False,
                        "raw_ddl": it["ddl_content"],
                        "sanitized_ddl": it["ddl_content"],
                        "transformations": [],
                        "warnings": [],
                        "blockers": [],
                        "item_payload": it,
                    }
                )
            for err in extract_errors:
                plan_tables.append(
                    {
                        "fq_name": err["fq_name"],
                        "schema_name": err["schema_name"],
                        "table_name": err["table_name"],
                        "target_schema": err["schema_name"],
                        "target_fq_name": err["fq_name"],
                        "action": "BLOCKED",
                        "status": "BLOCKED",
                        "col_count": 0,
                        "storage_type": "-",
                        "dist_type": "-",
                        "part_type": "-",
                        "is_partitioned": False,
                        "has_fk": False,
                        "fk_count": 0,
                        "target_exists": False,
                        "target_has_data": False,
                        "raw_ddl": "",
                        "sanitized_ddl": "",
                        "transformations": [],
                        "warnings": [],
                        "blockers": [err["error"]],
                        "item_payload": None,
                    }
                )

            if progress_cb:
                progress_cb(100, "预检完成", f"已提取 {len(source_items)} 张表结构", len(source_items), max(1, len(plan_tables)))

            ext_warnings: List[str] = []
            if extract_errors:
                ext_warnings.append(f"{len(extract_errors)} 个对象未能提取（视图或无权限）")
            src_unmatched = list(src_env.get("unmatched_rules") or [])
            if src_unmatched:
                ext_warnings.append(
                    f"来源库「{src_snap.get('connection_name') or src_conn_id}」中以下规则未匹配到物理表：{', '.join(src_unmatched[:10])}"
                )

            exec_eff, exec_note = resolve_effective_concurrency(
                options["concurrency"],
                db_type=src_snap["db_type"],
                item_count=len(source_items),
                writable=False,
            )

            return {
                "ok": True,
                "mode": mode,
                "source_connection_id": src_conn_id,
                "source_connection_name": src_snap.get("connection_name") or "",
                "source_db_type": src_snap.get("db_type") or "",
                "source_env_name": src_env.get("env_name") or "",
                "target_connection_id": "",
                "target_connection_name": "",
                "target_db_type": "",
                "target_env_name": "",
                "dialect_direction": f"{src_snap.get('db_type') or 'DB'} → 快照导出",
                "options": options,
                "requested_concurrency": int(options["concurrency"]),
                "effective_concurrency": int(exec_eff),
                "concurrency_note": exec_note,
                "summary": {
                    "total": len(plan_tables),
                    "executable": len(source_items),
                    "create_new": 0,
                    "backup_rebuild": 0,
                    "skip_existing": 0,
                    "blocked": len(extract_errors),
                    "fk_count": sum(1 for t in source_items if t.get("has_fk")),
                    "partitioned_count": sum(1 for t in source_items if t.get("is_partitioned")),
                    "transformed_count": 0,
                },
                "tables": plan_tables,
                "unmatched_rules": src_unmatched,
                "reversed_hits": [],
                "warnings": ext_warnings,
            }

        # direct_sync / restore_snapshot：探查目标库并执行双向清洗预览
        tgt_snap = get_connection_profile_snapshot(ctx, tgt_conn_id)
        tgt_dialect = create_dialect_adapter(tgt_snap["db_type"], default_schema=tgt_snap["default_schema"])
        if not tgt_dialect.capabilities.supports_ddl_extract:
            raise ValueError(f"目标数据源方言 [{tgt_dialect.capabilities.display_name}] 暂不支持结构同步还原")

        plan_tables = []
        total_fk = 0
        create_new_cnt = 0
        rebuild_cnt = 0
        skip_cnt = 0
        transformed_cnt = 0
        warnings: List[str] = []
        unmatched_rules: List[str] = (
            list(src_env.get("unmatched_rules") or [])
            if mode == "direct_sync"
            else _find_unmatched_ddl_rules(
                params.get("selected_tables") or [],
                str(params.get("table_patterns") or ""),
                [(str(it.get("schema_name") or ""), str(it.get("table_name") or "")) for it in source_items],
                default_schema="",
                escape_underscore=bool(options["escape_underscore_in_patterns"]),
            )
        )
        reversed_hits: List[str] = []

        if mode == "direct_sync" and src_conn_id == tgt_conn_id and not options["target_schema_override"]:
            if source_items:
                warnings.append("来源与目标为同一数据源且未映射新 Schema，已有表将原地安全备份为 _bak_ 并重建回插。")
            elif unmatched_rules:
                warnings.append(
                    f"来源与目标均为「{src_snap.get('connection_name') or src_conn_id}」，且未在该库找到匹配物理表（请确认是否需将来源数据源切回原库）：{', '.join(unmatched_rules[:8])}"
                )

        tgt_ro_timeout = _resolve_ddl_timeout_sec(tgt_snap["db_type"], options, writable=False)

        with _open_ddl_session(ctx, tgt_conn_id, writable=False, timeout_sec=tgt_ro_timeout) as tgt_sess:
            tgt_dialect.probe_runtime_mode(tgt_sess)
            tgt_env = tgt_dialect.probe_ddl_env(tgt_sess)
            tgt_default_schema = tgt_dialect.get_current_schema(tgt_sess) or tgt_snap["default_schema"] or "public"
            tgt_dialect_id = "DWS" if tgt_env.get("is_dws") else tgt_dialect.capabilities.dialect_id
            tgt_sql_compat = tgt_dialect.sql_compatibility
            tgt_server_ver = tgt_dialect.server_version

            # 若直连同步中存在来源库未命中的表规则，快速核查目标库是否存在这些表，帮助第一时间识别来源/目标选反
            if mode == "direct_sync" and unmatched_rules and src_conn_id != tgt_conn_id:
                try:
                    probe_pats: List[str] = []
                    for tok in unmatched_rules[:20]:
                        if tok.lower() == "all":
                            continue
                        probe_pats.append(tok if "." in tok else f"%.{tok}")
                    if probe_pats:
                        tgt_found = tgt_dialect.resolve_tables(
                            tgt_sess,
                            selected_tables=(),
                            table_patterns=", ".join(probe_pats),
                            escape_underscore=bool(options["escape_underscore_in_patterns"]),
                        )
                        reversed_hits = [f"{s}.{t}" if s else t for s, t in tgt_found[:10]]
                except Exception:
                    reversed_hits = []
                if reversed_hits:
                    warnings.append(
                        f"来源库「{src_snap.get('connection_name') or src_conn_id}」未找到 [{', '.join(unmatched_rules[:6])}]，"
                        f"但目标库「{tgt_snap.get('connection_name') or tgt_conn_id}」存在该表；请确认是否需要点击「⇄」对调来源与目标数据源。"
                    )
                else:
                    warnings.append(
                        f"来源库「{src_snap.get('connection_name') or src_conn_id}」中以下规则未匹配到物理表：{', '.join(unmatched_rules[:10])}"
                    )
            elif mode == "restore_snapshot" and unmatched_rules:
                warnings.append(f"快照中未匹配到过滤规则：{', '.join(unmatched_rules[:10])}")

        if cancel_check and cancel_check():
            raise RuntimeError("预检已取消")

        inspect_workers, _ = resolve_effective_concurrency(
            options["concurrency"],
            db_type=tgt_snap["db_type"],
            item_count=len(source_items),
            writable=False,
        )

        if source_items:
            @contextlib.contextmanager
            def _plan_tgt_session_factory():
                with _open_ddl_session(ctx, tgt_conn_id, writable=False, timeout_sec=tgt_ro_timeout) as w_sess:
                    w_dialect = create_dialect_adapter(
                        tgt_snap["db_type"],
                        default_schema=tgt_snap["default_schema"],
                    )
                    w_dialect.sql_compatibility = tgt_sql_compat
                    w_dialect.server_version = tgt_server_ver
                    try:
                        w_dialect.probe_runtime_mode(w_sess)
                    except Exception:
                        pass
                    if not w_dialect.sql_compatibility and tgt_sql_compat:
                        w_dialect.sql_compatibility = tgt_sql_compat
                    if not w_dialect.server_version and tgt_server_ver:
                        w_dialect.server_version = tgt_server_ver
                    yield (w_sess, w_dialect)

            total_items = len(source_items)
            prog_lock = threading.Lock()
            prog_done = 0

            def _inspect_one(
                _idx: int,
                it: Dict[str, Any],
                sess_pair: Tuple[Any, Any],
            ) -> Tuple[Dict[str, Any], str, int, bool]:
                nonlocal prog_done
                w_sess, w_dialect = sess_pair
                src_sch = str(it.get("schema_name") or "").strip()
                tbl = str(it.get("table_name") or "").strip()
                req_tgt_sch = options["target_schema_override"] or (
                    tgt_default_schema if tgt_dialect_id == "SQLITE" else (src_sch or tgt_default_schema)
                )
                tgt_info = w_dialect.inspect_target_table_for_sync(w_sess, req_tgt_sch, tbl, env=tgt_env)
                eff_tgt_sch = (
                    str(tgt_info.get("actual_schema") or req_tgt_sch).strip()
                    if tgt_dialect_id != "SQLITE"
                    else req_tgt_sch
                ) or req_tgt_sch
                src_fq = f"{src_sch}.{tbl}" if src_sch else tbl
                tgt_fq = f"{eff_tgt_sch}.{tbl}" if eff_tgt_sch else tbl

                san = sanitize_ddl_for_target(
                    it["ddl_content"],
                    target_dialect=tgt_dialect_id,
                    target_pg_ver_num=int(tgt_env.get("pg_ver_num") or 160000),
                    target_has_jsonb=bool(tgt_env.get("has_jsonb", True)),
                    source_schema=src_sch,
                    target_schema=eff_tgt_sch,
                    include_comments=options["include_comments"],
                    include_indexes=options["include_indexes"],
                    include_foreign_keys=options["include_foreign_keys"],
                    include_partitions=options["include_partitions"],
                )

                t_warnings: List[str] = []
                t_blockers: List[str] = []
                if not san.executable_stmts:
                    t_blockers.append("清洗后无可执行的建表 DDL 语句")
                elif tgt_dialect_id in ("INCEPTOR", "ARGODB"):
                    san_low = san.preview_sql.lower()
                    if (
                        re.search(r"['\"]transactional['\"]\s*=\s*['\"]true['\"]", san_low)
                        and "stored as holodesk" not in san_low
                        and not re.search(r"\bclustered\s+by\b", san_low)
                    ):
                        t_warnings.append(
                            "ORC 事务表未包含 CLUSTERED BY 分桶声明，部分 Inceptor 版本可能要求分桶表才允许开启 transactional=true"
                        )

                tgt_exists = bool(tgt_info.get("exists"))
                tgt_schema_exists = bool(tgt_info.get("schema_exists", True))
                tgt_has_data = bool(tgt_info.get("has_data"))
                t_transforms = list(san.transformations)
                bucket = "blocked"

                if t_blockers:
                    action = "BLOCKED"
                    status = "BLOCKED"
                elif tgt_exists:
                    if options["existing_table_policy"] == "skip_existing":
                        action = "SKIP_EXISTING"
                        status = "SKIP"
                        bucket = "skip"
                    elif options["existing_table_policy"] == "rebuild_no_data":
                        action = "BACKUP_REBUILD_NO_DATA"
                        status = "READY"
                        bucket = "rebuild"
                        if tgt_has_data:
                            t_warnings.append("目标表已有数据，将备份为 _bak_ 并新建空表（不回插数据）")
                    else:
                        action = "BACKUP_REBUILD"
                        status = "READY"
                        bucket = "rebuild"
                        # 列差异对比：检测原表列在新 DDL 中是否消失及数据类型变更
                        incoming_cols = {c.lower() for c in (it.get("columns") or extract_ddl_column_names(san.preview_sql))}
                        old_col_objs = list(tgt_info.get("columns") or [])
                        old_cols = [str(c["name"]) for c in old_col_objs if isinstance(c, dict) and c.get("name")]
                        if incoming_cols and old_cols:
                            dropped = [c for c in old_cols if c.lower() not in incoming_cols]
                            if dropped:
                                sample_drop = ", ".join(dropped[:4]) + ("…" if len(dropped) > 4 else "")
                                t_warnings.append(f"原表 {len(dropped)} 列不在新结构中（{sample_drop}），数据仅保留于备份表")

                        new_col_types = _extract_ddl_column_types(san.preview_sql)
                        if new_col_types and old_col_objs:
                            changed_types: List[str] = []
                            for c_obj in old_col_objs:
                                if not isinstance(c_obj, dict):
                                    continue
                                cname = str(c_obj.get("name") or "").strip()
                                old_t = str(
                                    c_obj.get("data_type") or c_obj.get("type") or c_obj.get("raw_type") or ""
                                ).strip()
                                new_t = new_col_types.get(cname.lower(), "")
                                if not cname or not old_t or not new_t:
                                    continue
                                if _normalize_col_type_for_diff(old_t) != _normalize_col_type_for_diff(new_t):
                                    changed_types.append(f"{cname}: {old_t}→{new_t}")
                            if changed_types:
                                sample_chg = ", ".join(changed_types[:3]) + ("…" if len(changed_types) > 3 else "")
                                if tgt_dialect_id in _INCEPTOR_DB_TYPES:
                                    t_warnings.append(
                                        f"检测到 {len(changed_types)} 列类型变更（{sample_chg}）："
                                        f"Inceptor/ArgoDB 回插 CAST 无法转换的值将静默置为 NULL，请核对精度"
                                    )
                                else:
                                    t_warnings.append(
                                        f"检测到 {len(changed_types)} 列类型变更（{sample_chg}）："
                                        f"回插将尝试类型转换，不兼容数据可能触发回插异常"
                                    )

                    if action in ("BACKUP_REBUILD", "BACKUP_REBUILD_NO_DATA"):
                        tgt_raw_ddl = str(tgt_info.get("raw_ddl") or tgt_info.get("ddl_content") or "")
                        tgt_storage_hint = str(tgt_info.get("storage_type") or tgt_info.get("storage_engine") or "")
                        tgt_part_meta_raw = tgt_info.get("partition_keys") or tgt_info.get("part_keys")
                        if not tgt_raw_ddl and not tgt_storage_hint and w_dialect.capabilities.supports_ddl_extract:
                            try:
                                tgt_ext = w_dialect.extract_table_ddl(w_sess, eff_tgt_sch, tbl, env=tgt_env)
                                if isinstance(tgt_ext, dict):
                                    tgt_raw_ddl = str(tgt_ext.get("ddl_content") or "")
                                    tgt_storage_hint = str(tgt_ext.get("storage_type") or "")
                            except Exception:
                                pass

                        # 存储引擎变更预警
                        old_eng = _detect_ddl_storage_engine_hint(tgt_raw_ddl, tgt_storage_hint)
                        new_eng = _detect_ddl_storage_engine_hint(
                            san.preview_sql,
                            str(it.get("storage_type") or ""),
                        )
                        if old_eng and new_eng and old_eng != new_eng:
                            t_warnings.append(f"目标表存储引擎将由 [{old_eng}] 变更为 [{new_eng}]")

                        # 分区键变更预警
                        old_has_part_meta = bool(tgt_raw_ddl) or any(
                            k in tgt_info for k in ("partition_keys", "part_keys", "is_partitioned")
                        )
                        if old_has_part_meta:
                            if isinstance(tgt_part_meta_raw, (list, tuple)):
                                old_pkeys = [str(k).strip('"`') for k in tgt_part_meta_raw if str(k).strip()]
                            else:
                                old_pkeys = _extract_ddl_partition_keys_hint(tgt_raw_ddl)
                            new_pkeys = _extract_ddl_partition_keys_hint(san.preview_sql)
                            if [k.lower() for k in old_pkeys] != [k.lower() for k in new_pkeys]:
                                old_p_desc = ", ".join(old_pkeys) if old_pkeys else "非分区"
                                new_p_desc = ", ".join(new_pkeys) if new_pkeys else "非分区"
                                t_warnings.append(
                                    f"分区键发生变更（原: {old_p_desc} → 新: {new_p_desc}），重建回插时请确认分区覆盖与动态分区配置"
                                )
                else:
                    action = "CREATE_NEW"
                    status = "READY"
                    bucket = "create"
                    if tgt_dialect_id != "SQLITE" and not tgt_schema_exists and eff_tgt_sch:
                        t_transforms.insert(0, f"自动创建目标 Schema ({eff_tgt_sch})")

                fk_cnt = len(san.deferred_fk_stmts)
                entry = {
                    "fq_name": src_fq,
                    "schema_name": src_sch,
                    "table_name": tbl,
                    "target_schema": eff_tgt_sch,
                    "target_fq_name": tgt_fq,
                    "action": action,
                    "status": status,
                    "col_count": int(it.get("col_count") or len(extract_ddl_column_names(it["ddl_content"]))),
                    "storage_type": it.get("storage_type") or "",
                    "dist_type": it.get("dist_type") or "",
                    "part_type": it.get("part_type") or "",
                    "is_partitioned": bool(it.get("is_partitioned")),
                    "has_fk": fk_cnt > 0,
                    "fk_count": fk_cnt,
                    "target_exists": tgt_exists,
                    "target_schema_exists": tgt_schema_exists,
                    "target_has_data": tgt_has_data,
                    "raw_ddl": it["ddl_content"],
                    "sanitized_ddl": san.preview_sql,
                    "transformations": t_transforms,
                    "warnings": t_warnings,
                    "blockers": t_blockers,
                    "item_payload": it,
                }
                if progress_cb:
                    with prog_lock:
                        prog_done += 1
                        cur_done = prog_done
                    pct = 50 + int(48 * cur_done / max(1, total_items))
                    progress_cb(pct, "核对目标库", f"正在评估 {src_sch}.{tbl} ({cur_done}/{total_items})…", cur_done, total_items)
                return (entry, bucket, fk_cnt, bool(t_transforms))

            raw_inspected = run_parallel_with_sessions(
                source_items,
                max_workers=inspect_workers,
                session_factory=_plan_tgt_session_factory,
                worker_fn=_inspect_one,
                cancel_check=cancel_check,
            )
            if cancel_check and cancel_check():
                raise RuntimeError("预检已取消")

            for res in raw_inspected:
                if res is None:
                    continue
                entry, bucket, fk_cnt, has_tf = res
                plan_tables.append(entry)
                total_fk += fk_cnt
                if has_tf:
                    transformed_cnt += 1
                if bucket == "create":
                    create_new_cnt += 1
                elif bucket == "rebuild":
                    rebuild_cnt += 1
                elif bucket == "skip":
                    skip_cnt += 1

        for err in extract_errors:
            plan_tables.append(
                {
                    "fq_name": err["fq_name"],
                    "schema_name": err["schema_name"],
                    "table_name": err["table_name"],
                    "target_schema": options["target_schema_override"] or err["schema_name"],
                    "target_fq_name": err["fq_name"],
                    "action": "BLOCKED",
                    "status": "BLOCKED",
                    "col_count": 0,
                    "storage_type": "-",
                    "dist_type": "-",
                    "part_type": "-",
                    "is_partitioned": False,
                    "has_fk": False,
                    "fk_count": 0,
                    "target_exists": False,
                    "target_has_data": False,
                    "raw_ddl": "",
                    "sanitized_ddl": "",
                    "transformations": [],
                    "warnings": [],
                    "blockers": [err["error"]],
                    "item_payload": None,
                }
            )

        src_tag = src_snap.get("db_type") or snapshot_meta.get("source_db_type") or "快照"
        tgt_tag = tgt_snap.get("db_type") or ""
        direction = f"{src_tag} → {tgt_tag}"
        executable_cnt = create_new_cnt + rebuild_cnt

        if progress_cb:
            progress_cb(
                100,
                "预检完成",
                f"命中 {len(plan_tables)} 表（新建 {create_new_cnt} / 备份重建 {rebuild_cnt} / 跳过 {skip_cnt}）",
                len(plan_tables),
                max(1, len(plan_tables)),
            )

        exec_eff, exec_note = resolve_effective_concurrency(
            options["concurrency"],
            db_type=tgt_snap["db_type"],
            item_count=len(source_items),
            writable=True,
        )

        return {
            "ok": True,
            "mode": mode,
            "snapshot_id": snapshot_meta.get("snapshot_id") or "",
            "snapshot_name": snapshot_meta.get("name") or "",
            "source_connection_id": src_conn_id,
            "source_connection_name": src_snap.get("connection_name") or snapshot_meta.get("name") or "",
            "source_db_type": src_snap.get("db_type") or snapshot_meta.get("source_db_type") or "",
            "source_env_name": src_env.get("env_name") or "",
            "target_connection_id": tgt_conn_id,
            "target_connection_name": tgt_snap.get("connection_name") or "",
            "target_db_type": tgt_snap.get("db_type") or "",
            "target_env_name": tgt_env.get("env_name") or "",
            "dialect_direction": direction,
            "options": options,
            "requested_concurrency": int(options["concurrency"]),
            "effective_concurrency": int(exec_eff),
            "concurrency_note": exec_note,
            "summary": {
                "total": len(plan_tables),
                "executable": executable_cnt,
                "create_new": create_new_cnt,
                "backup_rebuild": rebuild_cnt,
                "skip_existing": skip_cnt,
                "blocked": sum(1 for t in plan_tables if t["status"] == "BLOCKED"),
                "fk_count": total_fk,
                "partitioned_count": sum(1 for t in plan_tables if t.get("is_partitioned")),
                "transformed_count": transformed_cnt,
            },
            "tables": plan_tables,
            "unmatched_rules": unmatched_rules,
            "reversed_hits": reversed_hits,
            "warnings": warnings,
        }

    def execute(
        self,
        ctx: Any,
        params: Dict[str, Any],
        *,
        task_id: str = "",
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """执行结构提取导出、双库直连同步或快照还原，全程写入不可变 SHA-256 审计账本."""
        mode, src_conn_id, tgt_conn_id, options = self._validate_inputs(params)
        t_start = time.perf_counter()
        audit = AuditService(ctx.store)

        if mode == "extract_only":
            return self._execute_extract_only(
                ctx,
                params=params,
                src_conn_id=src_conn_id,
                options=options,
                audit=audit,
                task_id=task_id,
                t_start=t_start,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
            )

        # 写模式防呆安全确认锁（对应原存储过程 p_confirm 包含“确认”）
        if not bool(params.get("confirm_restore", False)):
            raise ValueError("执行结构同步/还原前必须显式确认（confirm_restore=true），以防误重建目标库表")

        return self._execute_sync_or_restore(
            ctx,
            mode=mode,
            params=params,
            src_conn_id=src_conn_id,
            tgt_conn_id=tgt_conn_id,
            options=options,
            audit=audit,
            task_id=task_id,
            t_start=t_start,
            progress_cb=progress_cb,
            cancel_check=cancel_check,
        )

    def _execute_extract_only(
        self,
        ctx: Any,
        *,
        params: Dict[str, Any],
        src_conn_id: str,
        options: Dict[str, Any],
        audit: AuditService,
        task_id: str,
        t_start: float,
        progress_cb: Optional[Callable[..., None]],
        cancel_check: Optional[Callable[[], bool]],
    ) -> Dict[str, Any]:
        src_snap_init = get_connection_profile_snapshot(ctx, src_conn_id)
        src_dialect_init = create_dialect_adapter(
            src_snap_init["db_type"], default_schema=src_snap_init["default_schema"]
        )
        if not src_dialect_init.capabilities.supports_ddl_extract:
            raise ValueError(f"源数据源方言 [{src_dialect_init.capabilities.display_name}] 暂不支持结构化 DDL 提取")

        run_id = f"RUN-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        prog_key = str(task_id or run_id).strip()
        task_progress = getattr(ctx, "task_progress", None)
        ext_eff_box = [1]
        ext_note_box = [""]
        progress_inited = [False]

        with RunLifecycleGuard(
            store=ctx.store,
            run_id=run_id,
            task_id=prog_key,
            tool_id=self.descriptor.tool_id,
            connection_id=src_conn_id,
            tables=(),
            task_progress=task_progress,
            cancel_check=cancel_check,
        ) as guard:
            audit.create_run(
                run_id=run_id,
                tool_id=self.descriptor.tool_id,
                tool_version=self.descriptor.version,
                connection_id=src_conn_id,
                connection_name=src_snap_init["connection_name"],
                db_type=src_snap_init["db_type"],
                connection_target_snapshot=src_snap_init["target_snapshot"],
                params={
                    "mode": "extract_only",
                    "source_connection_id": src_conn_id,
                    "selected_tables": params.get("selected_tables") or [],
                    "table_patterns": str(params.get("table_patterns") or ""),
                },
                options=options,
                task_id=prog_key,
                parent_run_id=str(params.get("parent_run_id") or ""),
            )

            def _on_ext_resolved(
                resolved_src_snap: Dict[str, Any],
                filtered_tables: List[Tuple[str, str]],
                eff_w: int,
                c_note: str,
            ) -> None:
                guard.touch()
                ext_eff_box[0] = int(eff_w)
                ext_note_box[0] = str(c_note or "")
                fqs = [f"{s}.{t}" if s else t for s, t in filtered_tables]
                DDL_SYNC_PROGRESS_STORE.init_run(
                    prog_key,
                    run_id=run_id,
                    mode="extract_only",
                    connection_label=resolved_src_snap["connection_name"],
                    tables=fqs,
                    requested_concurrency=int(options["concurrency"]),
                    concurrency=int(eff_w),
                    concurrency_note=str(c_note or ""),
                )
                progress_inited[0] = True

            def _on_ext_start(idx: int, sch: str, tbl: str) -> None:
                guard.touch()
                fq = f"{sch}.{tbl}" if sch else tbl
                DDL_SYNC_PROGRESS_STORE.update(
                    prog_key,
                    active_table=fq,
                    active_stage="提取结构",
                    active_phase_idx=0,
                    table_idx=idx,
                    table_patch={"status": "RUNNING", "stage": "提取结构", "message": "正在提取结构…"},
                )

            def _on_ext_done(idx: int, _sch: str, _tbl: str, ok_flag: bool, msg: str) -> None:
                guard.touch()
                DDL_SYNC_PROGRESS_STORE.update(
                    prog_key,
                    done_steps_delta=1,
                    table_idx=idx,
                    table_patch={
                        "status": "SUCCESS" if ok_flag else "FAILED",
                        "stage": "",
                        "action_kind": "EXTRACT",
                        "message": msg,
                    },
                )

            src_snap, src_env, extracted, extract_errors = self._extract_source_items(
                ctx,
                source_connection_id=src_conn_id,
                selected_tables=params.get("selected_tables") or [],
                table_patterns=str(params.get("table_patterns") or ""),
                options=options,
                progress_cb=progress_cb,
                cancel_check=guard.is_cancelled,
                run_handle=guard.handle,
                on_resolved=_on_ext_resolved,
                on_table_start=_on_ext_start,
                on_table_done=_on_ext_done,
            )

            ext_eff = ext_eff_box[0]
            ext_note = ext_note_box[0]

            all_fqs = [f"{it['schema_name']}.{it['table_name']}" for it in extracted] + [e["fq_name"] for e in extract_errors]
            if not progress_inited[0]:
                DDL_SYNC_PROGRESS_STORE.init_run(
                    prog_key,
                    run_id=run_id,
                    mode="extract_only",
                    connection_label=src_snap["connection_name"],
                    tables=all_fqs,
                    requested_concurrency=int(options["concurrency"]),
                    concurrency=ext_eff,
                    concurrency_note=ext_note,
                )
            else:
                DDL_SYNC_PROGRESS_STORE.update(prog_key, run_id=run_id)

            seq = 0
            table_results: List[Dict[str, Any]] = []
            detail_lines: List[str] = []

            for idx, it in enumerate(extracted):
                seq += 1
                fq = f"{it['schema_name']}.{it['table_name']}" if it.get("schema_name") else it["table_name"]
                msg = f"{it['col_count']} 列 · {it['storage_type']} · {it['dist_type']} · {it['part_type']}"
                audit.append_item(
                    run_id=run_id,
                    seq=seq,
                    schema_name=it["schema_name"],
                    table_name=it["table_name"],
                    phase="TABLE_SUMMARY",
                    action_type="EXTRACT_DDL",
                    status="SUCCESS",
                    affected_rows=int(it.get("col_count") or 0),
                    duration_ms=0,
                    executed_sql=it["ddl_content"],
                    error_message=msg,
                )
                table_results.append(
                    {
                        "fq_name": fq,
                        "schema_name": it["schema_name"],
                        "table_name": it["table_name"],
                        "status": "SUCCESS",
                        "action_kind": "EXTRACT",
                        "col_count": it["col_count"],
                        "restored_rows": 0,
                        "backup_name": "",
                        "duration_ms": 0,
                        "message": msg,
                    }
                )
                detail_lines.append(
                    f"  [导出成功] {fq:<36} | 字段: {it['col_count']:<4} | {it['storage_type']} | {it['dist_type']} | {it['part_type']}"
                )
                if not progress_inited[0]:
                    DDL_SYNC_PROGRESS_STORE.update(
                        prog_key,
                        percent=int(80 * (idx + 1) / max(1, len(all_fqs))),
                        done_steps=idx + 1,
                        active_table=fq,
                        active_stage="提取结构",
                        active_phase_idx=0,
                        table_idx=idx,
                        table_patch={"status": "SUCCESS", "stage": "", "action_kind": "EXTRACT", "message": msg},
                    )

            for err_i, err in enumerate(extract_errors):
                seq += 1
                audit.append_item(
                    run_id=run_id,
                    seq=seq,
                    schema_name=err["schema_name"],
                    table_name=err["table_name"],
                    phase="TABLE_SUMMARY",
                    action_type="EXTRACT_DDL",
                    status="FAILED",
                    affected_rows=0,
                    duration_ms=0,
                    executed_sql="",
                    error_message=err["error"],
                )
                table_results.append(
                    {
                        "fq_name": err["fq_name"],
                        "schema_name": err["schema_name"],
                        "table_name": err["table_name"],
                        "status": "FAILED",
                        "action_kind": "EXTRACT",
                        "col_count": 0,
                        "restored_rows": 0,
                        "backup_name": "",
                        "duration_ms": 0,
                        "message": err["error"],
                    }
                )
                detail_lines.append(f"  [导出失败] {err['fq_name']:<36} | 原因: {err['error']}")
                if not progress_inited[0]:
                    DDL_SYNC_PROGRESS_STORE.update(
                        prog_key,
                        table_idx=len(extracted) + err_i,
                        table_patch={"status": "FAILED", "stage": "", "message": err["error"]},
                    )

            snapshot_id = ""
            snapshot_name = ""
            if options.get("save_snapshot", True) and extracted:
                guard.touch()
                DDL_SYNC_PROGRESS_STORE.update(prog_key, percent=92, active_stage="保存快照", active_phase_idx=1)
                default_snap_name = options.get("snapshot_name") or (
                    f"{src_snap['connection_name']}_{datetime.datetime.now().strftime('%Y%m%d_%H%M')}"
                )
                saved = DdlSnapshotService(ctx.store).save_snapshot(
                    name=default_snap_name,
                    items=extracted,
                    source_connection_id=src_conn_id,
                    source_connection_name=src_snap["connection_name"],
                    source_db_type=src_snap["db_type"],
                    source_env_label=src_env.get("env_name") or src_snap["db_type"],
                    notes=f"由审计批次 {run_id} 提取生成",
                )
                snapshot_id = saved["snapshot_id"]
                snapshot_name = saved["name"]

            duration_ms = int(round((time.perf_counter() - t_start) * 1000.0))
            if guard.handle.cancel_event.is_set() or guard.handle.reclaimed:
                final_status = "CANCELLED"
            elif extracted and not extract_errors:
                final_status = "SUCCESS"
            elif extracted and extract_errors:
                final_status = "PARTIAL"
            elif not extracted and not extract_errors:
                final_status = "SKIPPED"
            else:
                final_status = "FAILED"

            report_lines = [
                "================================================================================",
                "                     【表结构同步报告 - EXPORT 导出完成】                       ",
                "================================================================================",
                f"  当前环境 : {src_env.get('env_name') or src_snap['db_type']}",
                f"  并发线程 : {_format_concurrency_desc(ext_eff, ext_note)}",
                f"  执行时间 : {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                f"  快照存档 : {snapshot_name or '-'} ({snapshot_id or '未存档'})",
                f"  统计汇总 : 共扫描 {len(all_fqs)} 张表 | 成功导出 {len(extracted)} 张 | 失败 {len(extract_errors)} 张",
                "--------------------------------------------------------------------------------",
                "【明细列表】:",
                *(detail_lines if detail_lines else ["  (未匹配到任何符合条件的表)"]),
                "================================================================================",
            ]
            report_text = "\n".join(report_lines)

            fk_cnt = sum(1 for it in extracted if it.get("has_fk"))
            part_cnt = sum(1 for it in extracted if it.get("is_partitioned"))
            plan_snapshot = {
                "mode": "extract_only",
                "source_connection_name": src_snap["connection_name"],
                "target_connection_name": "",
                "dialect_direction": f"{src_snap['db_type']} → 快照导出",
                "snapshot_id": snapshot_id,
                "snapshot_name": snapshot_name,
                "requested_concurrency": int(options["concurrency"]),
                "effective_concurrency": int(ext_eff),
                "concurrency_note": ext_note,
                "extracted_count": len(extracted),
                "partitioned_count": part_cnt,
                "fk_total": fk_cnt,
                "created_count": 0,
                "rebuilt_count": 0,
                "backed_up_count": 0,
                "restored_tables_count": 0,
                "restored_rows": 0,
                "fk_succeeded": 0,
                "fk_failed": 0,
            }
            final_run = audit.finalize_run(
                run_id,
                status=final_status,
                matched_tables=len(all_fqs),
                succeeded_tables=len(extracted),
                failed_tables=len(extract_errors),
                skipped_tables=0,
                duration_ms=duration_ms,
                report_text=report_text,
                plan_snapshot=plan_snapshot,
            )
            guard.mark_finalized()
            if not guard.handle.reclaimed:
                DDL_SYNC_PROGRESS_STORE.update(prog_key, percent=100, done_steps=len(all_fqs), status=final_status)

            return {
                "ok": True,
                "tool_id": self.descriptor.tool_id,
                "mode": "extract_only",
                "run_id": run_id,
                "status": str(final_run.get("status") or final_status),
                "snapshot_id": snapshot_id,
                "snapshot_name": snapshot_name,
                "connection_name": src_snap["connection_name"],
                "dialect_direction": plan_snapshot["dialect_direction"],
                "audit_digest": final_run.get("audit_digest") or "",
                "digest_valid": True,
                "report_text": report_text,
                "message": f"已提取 {len(extracted)} 张表结构" + (f"并存档快照 {snapshot_name}" if snapshot_id else ""),
                "summary": {
                    "matched_tables": len(all_fqs),
                    "succeeded_tables": len(extracted),
                    "failed_tables": len(extract_errors),
                    "skipped_tables": 0,
                    "partitioned_count": part_cnt,
                    "fk_total": fk_cnt,
                    "duration_ms": duration_ms,
                    "source_db_type": src_snap["db_type"],
                    "requested_concurrency": int(options["concurrency"]),
                    "effective_concurrency": int(ext_eff),
                    "concurrency_note": ext_note,
                },
                "tables": table_results,
                "failed_tables": [e["fq_name"] for e in extract_errors],
            }

    def _execute_sync_or_restore(
        self,
        ctx: Any,
        *,
        mode: str,
        params: Dict[str, Any],
        src_conn_id: str,
        tgt_conn_id: str,
        options: Dict[str, Any],
        audit: AuditService,
        task_id: str,
        t_start: float,
        progress_cb: Optional[Callable[..., None]],
        cancel_check: Optional[Callable[[], bool]],
    ) -> Dict[str, Any]:
        src_snap: Dict[str, Any] = {}
        snapshot_meta: Dict[str, Any] = {}
        extract_errors: List[Dict[str, Any]] = []

        if mode == "direct_sync":
            src_snap, _, source_items, extract_errors = self._extract_source_items(
                ctx,
                source_connection_id=src_conn_id,
                selected_tables=params.get("selected_tables") or [],
                table_patterns=str(params.get("table_patterns") or ""),
                options=options,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
            )
        else:
            snapshot_meta, source_items = self._load_snapshot_items(ctx, params, options)

        tgt_snap = get_connection_profile_snapshot(ctx, tgt_conn_id)
        tgt_dialect = create_dialect_adapter(tgt_snap["db_type"], default_schema=tgt_snap["default_schema"])
        if not tgt_dialect.capabilities.supports_ddl_extract:
            raise ValueError(f"目标数据源方言 [{tgt_dialect.capabilities.display_name}] 暂不支持结构同步还原")

        src_label = src_snap.get("connection_name") or snapshot_meta.get("name") or "外部快照"
        src_db_tag = src_snap.get("db_type") or snapshot_meta.get("source_db_type") or "快照"
        direction = f"{src_db_tag} → {tgt_snap['db_type']}"

        eff_workers, conc_note = resolve_effective_concurrency(
            options["concurrency"],
            db_type=tgt_snap["db_type"],
            item_count=len(source_items),
            writable=True,
        )

        # 统一以 run_id 作为表级并发互斥锁 owner，并在创建 RUNNING 主单前安全清理失活/中止中旧锁
        run_id = f"RUN-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        prog_key = str(task_id or run_id).strip()
        task_progress = getattr(ctx, "task_progress", None)
        lock_targets = [
            f"{options['target_schema_override'] or it['schema_name']}.{it['table_name']}"
            for it in source_items
        ]
        held_locks = acquire_table_locks_safely(
            ctx.store,
            tgt_conn_id,
            lock_targets,
            run_id,
            task_progress=task_progress,
        )

        with RunLifecycleGuard(
            store=ctx.store,
            run_id=run_id,
            task_id=prog_key,
            tool_id=self.descriptor.tool_id,
            connection_id=tgt_conn_id,
            tables=lock_targets,
            task_progress=task_progress,
            cancel_check=cancel_check,
            acquired_locks=held_locks,
        ) as guard:
            audit.create_run(
                run_id=run_id,
                tool_id=self.descriptor.tool_id,
                tool_version=self.descriptor.version,
                connection_id=src_conn_id or tgt_conn_id,
                connection_name=src_label if mode == "direct_sync" else tgt_snap["connection_name"],
                db_type=tgt_snap["db_type"],
                connection_target_snapshot=f"{src_label} -> {tgt_snap['target_snapshot']}",
                target_connection_id=tgt_conn_id,
                target_connection_name=tgt_snap["connection_name"],
                params={
                    "mode": mode,
                    "source_connection_id": src_conn_id,
                    "target_connection_id": tgt_conn_id,
                    "snapshot_id": str(params.get("snapshot_id") or ""),
                    "selected_tables": params.get("selected_tables") or [],
                    "table_patterns": str(params.get("table_patterns") or ""),
                },
                options=options,
                task_id=prog_key,
                parent_run_id=str(params.get("parent_run_id") or ""),
            )

            target_fqs = [
                (
                    f"{options['target_schema_override'] or it.get('schema_name')}.{it['table_name']}"
                    if (options["target_schema_override"] or it.get("schema_name"))
                    else str(it["table_name"])
                )
                for it in source_items
            ]
            DDL_SYNC_PROGRESS_STORE.init_run(
                prog_key,
                run_id=run_id,
                mode=mode,
                connection_label=f"{src_label} → {tgt_snap['connection_name']}",
                tables=target_fqs,
                requested_concurrency=int(options["concurrency"]),
                concurrency=int(eff_workers),
                concurrency_note=conc_note,
            )

            bak_suffix = "_bak_" + datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            seq_lock = threading.Lock()
            seq = 0

            def _next_seq() -> int:
                nonlocal seq
                with seq_lock:
                    seq += 1
                    return seq

            stop_event = threading.Event()
            cancel_lock = threading.Lock()
            cancelled = False

            def _mark_cancelled() -> None:
                nonlocal cancelled
                with cancel_lock:
                    cancelled = True
                stop_event.set()

            def _check_cancelled() -> bool:
                with cancel_lock:
                    if cancelled:
                        return True
                if guard.handle.cancel_event.is_set() or guard.handle.reclaimed or guard.is_cancelled():
                    _mark_cancelled()
                    return True
                return False

            created_cnt = 0
            rebuilt_cnt = 0
            backed_up_cnt = 0
            restored_tbl_cnt = 0
            total_restored_rows = 0
            skipped_cnt = 0
            failed_cnt = len(extract_errors)
            table_results: List[Dict[str, Any]] = []
            backup_tables_meta: List[Dict[str, Any]] = []
            detail_lines: List[str] = []
            failed_table_names: List[str] = [e["fq_name"] for e in extract_errors]
            deferred_fk_queue: List[Tuple[str, str, str]] = []  # (schema, fq, fk_sql)
            fk_total = 0
            fk_succ = 0
            fk_fail = 0
            tgt_env: Dict[str, Any] = {}

            # Phase 0 (单会话预探查 + 目标 Schema 去重预创建，杜绝 PG/DWS 并发 CREATE SCHEMA 竞态)
            resolved_schemas: Dict[str, str] = {}
            schema_errors: Dict[str, str] = {}
            pre_sanitized: List[Any] = []
            tgt_dialect_id = tgt_dialect.capabilities.dialect_id
            tgt_default_schema = tgt_snap["default_schema"] or "public"
            is_pg_family = False
            tgt_sql_compat = ""
            tgt_server_ver = ""

            tgt_rw_timeout = _resolve_ddl_timeout_sec(tgt_snap["db_type"], options, writable=True)

            def _make_session_progress_cb(stage_hint: str = "") -> Callable[..., None]:
                def _on_sess_progress(*args: Any, **kwargs: Any) -> None:
                    guard.touch()
                    payload = args[0] if (args and isinstance(args[0], dict)) else None
                    if payload is not None:
                        state_txt = str(payload.get("state") or payload.get("stage") or payload.get("detail") or "").strip()
                        elapsed_s = payload.get("elapsed_sec")
                    else:
                        state_txt = str(kwargs.get("state") or (args[0] if args else "") or "").strip()
                        elapsed_s = kwargs.get("elapsed_sec")
                        if elapsed_s is None and len(args) >= 2:
                            elapsed_s = args[1]
                    if state_txt or elapsed_s is not None:
                        parts = [stage_hint] if stage_hint else []
                        if state_txt:
                            parts.append(state_txt)
                        if elapsed_s is not None:
                            try:
                                parts.append(f"{int(float(elapsed_s))}s")
                            except Exception:
                                pass
                        DDL_SYNC_PROGRESS_STORE.update(
                            prog_key,
                            active_stage=" · ".join(parts) if parts else None,
                        )
                return _on_sess_progress

            with _open_ddl_session(
                ctx,
                tgt_conn_id,
                writable=True,
                timeout_sec=tgt_rw_timeout,
                supports_savepoint=tgt_dialect.capabilities.supports_savepoint,
                run_handle=guard.handle,
                cancel_event=guard.handle.cancel_event,
                progress_cb=_make_session_progress_cb("预探查"),
            ) as pre_sess:
                tgt_dialect.probe_runtime_mode(pre_sess)
                tgt_env = tgt_dialect.probe_ddl_env(pre_sess)
                tgt_dialect_id = "DWS" if tgt_env.get("is_dws") else tgt_dialect.capabilities.dialect_id
                tgt_default_schema = tgt_dialect.get_current_schema(pre_sess) or tgt_snap["default_schema"] or "public"
                is_pg_family = tgt_dialect_id in ("POSTGRESQL", "DWS")
                pre_use_tx = bool(tgt_dialect.capabilities.supports_transactional_ddl) and not getattr(
                    pre_sess, "is_thrift", False
                )
                tgt_sql_compat = tgt_dialect.sql_compatibility
                tgt_server_ver = tgt_dialect.server_version

                # 预清洗以识别可执行条目并收集去重后的目标 Schema 列表
                needed_schemas: List[str] = []
                seen_sch_low: set[str] = set()
                for it in source_items:
                    src_sch = str(it.get("schema_name") or "").strip()
                    eff_sch = options["target_schema_override"] or (
                        tgt_default_schema if tgt_dialect_id == "SQLITE" else (src_sch or tgt_default_schema)
                    )
                    san0 = sanitize_ddl_for_target(
                        it["ddl_content"],
                        target_dialect=tgt_dialect_id,
                        target_pg_ver_num=int(tgt_env.get("pg_ver_num") or 160000),
                        target_has_jsonb=bool(tgt_env.get("has_jsonb", True)),
                        source_schema=src_sch,
                        target_schema=eff_sch,
                        include_comments=options["include_comments"],
                        include_indexes=options["include_indexes"],
                        include_foreign_keys=options["include_foreign_keys"],
                        include_partitions=options["include_partitions"],
                    )
                    pre_sanitized.append(san0)
                    if san0.executable_stmts and eff_sch and eff_sch.lower() not in seen_sch_low:
                        seen_sch_low.add(eff_sch.lower())
                        needed_schemas.append(eff_sch)

                for req_sch in needed_schemas:
                    if _check_cancelled():
                        break
                    guard.touch()
                    sch_t0 = time.perf_counter()
                    try:
                        if pre_use_tx:
                            pre_sess.begin()
                        tgt_dialect.apply_lock_timeout(pre_sess, options["lock_timeout_sec"])
                        act_sch, sch_sql = tgt_dialect.ensure_schema_exists(pre_sess, req_sch)
                        if pre_use_tx:
                            pre_sess.commit()
                        resolved_schemas[req_sch.lower()] = act_sch
                        if isinstance(tgt_env.get("known_databases"), dict) and act_sch:
                            tgt_env["known_databases"][act_sch.lower()] = act_sch
                        if sch_sql:
                            sch_dur_ms = int(round((time.perf_counter() - sch_t0) * 1000.0))
                            audit.append_item(
                                run_id=run_id,
                                seq=_next_seq(),
                                schema_name=act_sch,
                                table_name="",
                                phase="PREPARE_SCHEMA",
                                action_type="CREATE_SCHEMA",
                                status="SUCCESS",
                                duration_ms=sch_dur_ms,
                                executed_sql=sch_sql,
                                error_message=f"自动创建目标 Schema [{act_sch}]",
                            )
                    except Exception as sch_exc:
                        if pre_use_tx:
                            try:
                                pre_sess.rollback()
                            except Exception:
                                pass
                        if _check_cancelled():
                            break
                        sch_dur_ms = int(round((time.perf_counter() - sch_t0) * 1000.0))
                        schema_errors[req_sch.lower()] = str(sch_exc)
                        audit.append_item(
                            run_id=run_id,
                            seq=_next_seq(),
                            schema_name=req_sch,
                            table_name="",
                            phase="PREPARE_SCHEMA",
                            action_type="CREATE_SCHEMA",
                            status="FAILED",
                            duration_ms=sch_dur_ms,
                            executed_sql="",
                            error_message=str(sch_exc),
                        )

            @contextlib.contextmanager
            def _writable_worker_session_factory():
                with _open_ddl_session(
                    ctx,
                    tgt_conn_id,
                    writable=True,
                    timeout_sec=tgt_rw_timeout,
                    supports_savepoint=tgt_dialect.capabilities.supports_savepoint,
                    run_handle=guard.handle,
                    cancel_event=guard.handle.cancel_event,
                    progress_cb=_make_session_progress_cb("执行中"),
                ) as w_sess:
                    w_dialect = create_dialect_adapter(
                        tgt_snap["db_type"],
                        default_schema=tgt_snap["default_schema"],
                    )
                    w_dialect.sql_compatibility = tgt_sql_compat
                    w_dialect.server_version = tgt_server_ver
                    try:
                        w_dialect.probe_runtime_mode(w_sess)
                    except Exception:
                        pass
                    if not w_dialect.sql_compatibility and tgt_sql_compat:
                        w_dialect.sql_compatibility = tgt_sql_compat
                    if not w_dialect.server_version and tgt_server_ver:
                        w_dialect.server_version = tgt_server_ver

                    orig_app_name = ""
                    orig_search_path = ""
                    if is_pg_family:
                        orig_app_name = str(
                            w_sess.probe_scalar(
                                "SELECT setting FROM pg_catalog.pg_settings WHERE name = 'application_name' LIMIT 1",
                                default="",
                            )
                            or ""
                        )
                        orig_search_path = str(
                            w_sess.probe_scalar(
                                "SELECT setting FROM pg_catalog.pg_settings WHERE name = 'search_path' LIMIT 1",
                                default="",
                            )
                            or ""
                        )
                    try:
                        yield (w_sess, w_dialect)
                    finally:
                        if is_pg_family:
                            try:
                                w_sess.reset_idle_transaction()
                                if orig_app_name:
                                    w_sess.probe_one(
                                        "SELECT pg_catalog.set_config('application_name', %s, false)",
                                        (orig_app_name,),
                                    )
                                if orig_search_path:
                                    w_sess.probe_one(
                                        "SELECT pg_catalog.set_config('search_path', %s, false)",
                                        (orig_search_path,),
                                    )
                            except Exception:
                                pass

            # Pass 1: 多线程按表并发执行（单表原子事务：备份原表 → 重建结构 → 回插数据与序列重同步）
            total_plan = len(source_items)
            prog_lock = threading.Lock()
            prog_done = 0

            def _bump_progress_cb(fq_label: str) -> None:
                nonlocal prog_done
                guard.touch()
                if not progress_cb:
                    return
                with prog_lock:
                    prog_done += 1
                    cur_done = prog_done
                progress_cb(
                    10 + int(75 * cur_done / max(1, total_plan)),
                    "同步表结构",
                    f"正在同步 {fq_label} ({cur_done}/{total_plan})…",
                    cur_done,
                    max(1, total_plan),
                )

            def _sync_one_table(
                idx: int,
                it: Dict[str, Any],
                sess_pair: Tuple[Any, Any],
            ) -> Optional[Dict[str, Any]]:
                if _check_cancelled() or should_stop(None, stop_event):
                    return None
                guard.touch()

                w_sess, w_dialect = sess_pair
                w_use_tx = bool(w_dialect.capabilities.supports_transactional_ddl) and not getattr(
                    w_sess, "is_thrift", False
                )

                t_item_start = time.perf_counter()
                src_sch = str(it.get("schema_name") or "").strip()
                tbl = str(it.get("table_name") or "").strip()
                eff_sch = options["target_schema_override"] or (
                    tgt_default_schema if tgt_dialect_id == "SQLITE" else (src_sch or tgt_default_schema)
                )
                act_sch = resolved_schemas.get(eff_sch.lower(), eff_sch) if eff_sch else eff_sch
                fq_disp = f"{eff_sch}.{tbl}" if eff_sch else tbl

                DDL_SYNC_PROGRESS_STORE.update(
                    prog_key,
                    active_table=fq_disp,
                    active_stage="备份原表",
                    active_phase_idx=0,
                    table_idx=idx,
                    table_patch={
                        "fq_name": fq_disp,
                        "status": "RUNNING",
                        "stage": "备份原表",
                        "message": "正在处理…",
                    },
                )

                san = pre_sanitized[idx] if idx < len(pre_sanitized) else sanitize_ddl_for_target(
                    it["ddl_content"],
                    target_dialect=tgt_dialect_id,
                    target_pg_ver_num=int(tgt_env.get("pg_ver_num") or 160000),
                    target_has_jsonb=bool(tgt_env.get("has_jsonb", True)),
                    source_schema=src_sch,
                    target_schema=eff_sch,
                    include_comments=options["include_comments"],
                    include_indexes=options["include_indexes"],
                    include_foreign_keys=options["include_foreign_keys"],
                    include_partitions=options["include_partitions"],
                )
                if not san.executable_stmts:
                    err_m = "DDL 清洗后无可执行的建表语句"
                    audit.append_item(
                        run_id=run_id,
                        seq=_next_seq(),
                        schema_name=eff_sch,
                        table_name=tbl,
                        phase="TABLE_SUMMARY",
                        action_type="CREATE_DDL",
                        status="FAILED",
                        error_message=err_m,
                    )
                    DDL_SYNC_PROGRESS_STORE.update(
                        prog_key,
                        done_steps_delta=1,
                        table_idx=idx,
                        table_patch={"status": "FAILED", "stage": "", "message": err_m},
                    )
                    _bump_progress_cb(fq_disp)
                    if not options["continue_on_error"]:
                        stop_event.set()
                    return {
                        "table_result": {
                            "fq_name": fq_disp,
                            "schema_name": eff_sch,
                            "table_name": tbl,
                            "status": "FAILED",
                            "action_kind": "FAILED",
                            "backup_name": "",
                            "restored_rows": 0,
                            "duration_ms": 0,
                            "message": err_m,
                        },
                        "detail_line": f"  [还原失败] {fq_disp:<34} | 报错: {err_m}",
                        "failed": True,
                        "failed_fq": fq_disp,
                    }

                if eff_sch and eff_sch.lower() in schema_errors:
                    err_str = schema_errors[eff_sch.lower()]
                    dur_ms = int(round((time.perf_counter() - t_item_start) * 1000.0))
                    audit.append_item(
                        run_id=run_id,
                        seq=_next_seq(),
                        schema_name=eff_sch,
                        table_name=tbl,
                        phase="TABLE_SUMMARY",
                        action_type="SYNC_FAILED",
                        status="FAILED",
                        affected_rows=0,
                        duration_ms=dur_ms,
                        executed_sql="",
                        error_message=err_str,
                    )
                    DDL_SYNC_PROGRESS_STORE.update(
                        prog_key,
                        done_steps_delta=1,
                        table_idx=idx,
                        table_patch={"status": "FAILED", "stage": "", "duration_ms": dur_ms, "message": err_str},
                    )
                    _bump_progress_cb(fq_disp)
                    if not options["continue_on_error"]:
                        stop_event.set()
                    return {
                        "table_result": {
                            "fq_name": fq_disp,
                            "schema_name": eff_sch,
                            "table_name": tbl,
                            "status": "FAILED",
                            "action_kind": "FAILED",
                            "backup_name": "",
                            "restored_rows": 0,
                            "duration_ms": dur_ms,
                            "message": err_str,
                        },
                        "detail_line": f"  [还原失败] {fq_disp:<34} | 耗时: {_format_duration_sec(dur_ms):>6} | 报错: {err_str}",
                        "failed": True,
                        "failed_fq": fq_disp,
                    }

                if act_sch and act_sch != eff_sch:
                    san = sanitize_ddl_for_target(
                        it["ddl_content"],
                        target_dialect=tgt_dialect_id,
                        target_pg_ver_num=int(tgt_env.get("pg_ver_num") or 160000),
                        target_has_jsonb=bool(tgt_env.get("has_jsonb", True)),
                        source_schema=src_sch,
                        target_schema=act_sch,
                        include_comments=options["include_comments"],
                        include_indexes=options["include_indexes"],
                        include_foreign_keys=options["include_foreign_keys"],
                        include_partitions=options["include_partitions"],
                    )

                executed_sqls: List[str] = []
                backup_name = ""
                bak_info: Optional[Dict[str, Any]] = None
                restored_rows = 0
                restored_tbl_flag = 0
                restore_note = ""
                table_status = "SUCCESS"
                action_kind = "NEW"

                try:
                    if w_use_tx:
                        w_sess.begin()
                    lt_sql = w_dialect.apply_lock_timeout(w_sess, options["lock_timeout_sec"])
                    if lt_sql:
                        executed_sqls.append(lt_sql)

                    if is_pg_family:
                        app_msg = f"ddl_sync:SYNC[{idx + 1}/{total_plan}] {tbl}"[:63]
                        try:
                            with w_sess.savepoint("sp_app_name"):
                                w_sess.execute(
                                    "SELECT pg_catalog.set_config('application_name', %s, true)", (app_msg,)
                                )
                        except Exception:
                            pass

                    if is_pg_family:
                        _apply_local_search_path(
                            w_sess,
                            w_dialect,
                            act_sch,
                            savepoint_name="sp_search_path",
                            executed_sqls=executed_sqls,
                        )

                    tgt_info = w_dialect.inspect_target_table_for_sync(w_sess, act_sch, tbl, env=tgt_env)
                    if tgt_info.get("exists") and options["existing_table_policy"] == "skip_existing":
                        if w_use_tx:
                            w_sess.rollback()
                        dur_ms = int(round((time.perf_counter() - t_item_start) * 1000.0))
                        msg = "目标表已存在，按策略跳过"
                        audit.append_item(
                            run_id=run_id,
                            seq=_next_seq(),
                            schema_name=act_sch,
                            table_name=tbl,
                            phase="TABLE_SUMMARY",
                            action_type="SKIP_EXISTING",
                            status="SKIPPED",
                            duration_ms=dur_ms,
                            error_message=msg,
                        )
                        DDL_SYNC_PROGRESS_STORE.update(
                            prog_key,
                            done_steps_delta=1,
                            table_idx=idx,
                            table_patch={
                                "status": "SKIPPED",
                                "stage": "",
                                "action_kind": "SKIP",
                                "message": msg,
                                "duration_ms": dur_ms,
                            },
                        )
                        _bump_progress_cb(fq_disp)
                        return {
                            "table_result": {
                                "fq_name": fq_disp,
                                "schema_name": act_sch,
                                "table_name": tbl,
                                "status": "SKIPPED",
                                "action_kind": "SKIP",
                                "backup_name": "",
                                "restored_rows": 0,
                                "duration_ms": dur_ms,
                                "message": msg,
                            },
                            "detail_line": f"  [已存在跳过] {fq_disp:<32} | 耗时: {_format_duration_sec(dur_ms):>6}",
                            "skipped": True,
                        }

                    # Stage 1: 安全备份老表（目标库无此表则直接新建）
                    if tgt_info.get("exists"):
                        action_kind = "REBUILD"
                        bak_info = w_dialect.backup_existing_table(w_sess, tgt_info, bak_suffix, env=tgt_env)
                        backup_name = str(bak_info["backup_table_name"])
                        executed_sqls.extend(bak_info.get("executed_sqls") or [])

                    # Stage 2: 执行清洗后的建表/子分区/索引/注释语句
                    build_stage = "重建结构" if bak_info is not None else "创建新表"
                    DDL_SYNC_PROGRESS_STORE.update(
                        prog_key,
                        active_stage=build_stage,
                        active_phase_idx=1,
                        table_idx=idx,
                        table_patch={"stage": build_stage},
                    )
                    for _, stmt_sql in san.executable_stmts:
                        executed_sqls.append(stmt_sql)
                        w_sess.execute(stmt_sql)

                    # Stage 3: 从备份表回插数据并重同步序列
                    if bak_info is not None:
                        if options["existing_table_policy"] == "rebuild_no_data":
                            restore_note = "（仅建结构，跳过数据回插）"
                        elif not tgt_info.get("has_data"):
                            restore_note = "（原表为空表，无需回插）"
                        else:
                            DDL_SYNC_PROGRESS_STORE.update(
                                prog_key,
                                active_stage="回插数据",
                                active_phase_idx=2,
                                table_idx=idx,
                                table_patch={"stage": "回插数据"},
                            )
                            try:
                                with w_sess.savepoint("sp_ddl_restore_data"):
                                    rest = w_dialect.restore_data_from_backup(
                                        w_sess,
                                        act_sch,
                                        tbl,
                                        str(bak_info["backup_schema"]),
                                        backup_name,
                                        env=tgt_env,
                                    )
                                raw_restored = int(
                                    rest.get("restored_rows") if rest.get("restored_rows") is not None else 0
                                )
                                restored_rows = max(0, raw_restored)
                                executed_sqls.extend(rest.get("executed_sqls") or [])
                                rest_warns = [str(w).strip() for w in (rest.get("warnings") or []) if str(w).strip()]
                                if int(rest.get("common_col_count") or 0) > 0:
                                    restored_tbl_flag = 1
                                    seq_note = (
                                        f"，同步 {len(rest.get('resynced_sequences') or [])} 个序列"
                                        if rest.get("resynced_sequences")
                                        else ""
                                    )
                                    if raw_restored < 0:
                                        warn_tail = f"（{rest_warns[0]}）" if rest_warns else "（行数复核超时/受限）"
                                        restore_note = f"，已完成回插{warn_tail}（匹配 {rest['common_col_count']} 列{seq_note}）"
                                    else:
                                        restore_note = f"，已回插 {restored_rows} 行（匹配 {rest['common_col_count']} 列{seq_note}）"
                                else:
                                    restore_note = "，新旧表无同名字段，未回插数据"
                            except Exception as rest_exc:
                                if options["on_restore_error"] == "rollback":
                                    if w_use_tx:
                                        raise RuntimeError(f"数据回插失败并已整表原子回滚: {rest_exc}") from rest_exc
                                    raise RuntimeError(f"数据回插失败: {rest_exc}") from rest_exc
                                table_status = "PARTIAL"
                                restore_note = f"，但数据回插失败({rest_exc})，原数据安全保留在备份表 [{backup_name}]"

                    if w_use_tx:
                        w_sess.commit()

                    # 仅在表提交成功后，收集其延迟外键待 Pass 2 串行应用（修复原存储过程隐患）
                    item_fks = [(act_sch, fq_disp, fk_sql) for fk_sql in san.deferred_fk_stmts]

                    backup_meta: Optional[Dict[str, Any]] = None
                    if bak_info is not None:
                        bak_sch = str(bak_info.get("backup_schema") or act_sch or "").strip()
                        if backup_name and is_ddl_sync_backup_table(backup_name):
                            backup_meta = {
                                "schema_name": bak_sch,
                                "table_name": backup_name,
                                "fq_name": f"{bak_sch}.{backup_name}" if bak_sch else backup_name,
                                "origin_fq_name": fq_disp,
                                "restored_rows": restored_rows,
                            }

                    dur_ms = int(round((time.perf_counter() - t_item_start) * 1000.0))
                    summary_msg = (
                        f"备份为 [{backup_name}]{restore_note}"
                        if backup_name
                        else f"全新创建 · {it.get('col_count', 0)} 列"
                    )
                    audit.append_item(
                        run_id=run_id,
                        seq=_next_seq(),
                        schema_name=act_sch,
                        table_name=tbl,
                        phase="TABLE_SUMMARY",
                        action_type="BACKUP_REBUILD" if backup_name else "CREATE_NEW",
                        status=table_status,
                        affected_rows=restored_rows,
                        duration_ms=dur_ms,
                        executed_sql=";\n".join(executed_sqls) + (";" if executed_sqls else ""),
                        error_message=summary_msg,
                    )
                    tag = "[备份重建]" if backup_name else "[全新创建]"
                    DDL_SYNC_PROGRESS_STORE.update(
                        prog_key,
                        done_steps_delta=1,
                        table_idx=idx,
                        table_patch={
                            "status": table_status,
                            "stage": "",
                            "action_kind": action_kind,
                            "backup_name": backup_name,
                            "restored_rows": restored_rows,
                            "duration_ms": dur_ms,
                            "message": summary_msg,
                        },
                    )
                    _bump_progress_cb(fq_disp)
                    return {
                        "table_result": {
                            "fq_name": fq_disp,
                            "schema_name": act_sch,
                            "table_name": tbl,
                            "status": table_status,
                            "action_kind": action_kind,
                            "backup_name": backup_name,
                            "restored_rows": restored_rows,
                            "duration_ms": dur_ms,
                            "message": summary_msg,
                        },
                        "detail_line": f"  {tag} {fq_disp:<34} | 耗时: {_format_duration_sec(dur_ms):>6} | {summary_msg}",
                        "created": 0 if bak_info is not None else 1,
                        "rebuilt": 1 if bak_info is not None else 0,
                        "backed_up": 1 if bak_info is not None else 0,
                        "restored_tbl": restored_tbl_flag,
                        "restored_rows": restored_rows,
                        "backup_meta": backup_meta,
                        "deferred_fks": item_fks,
                    }
                except Exception as exc:
                    err_str = str(exc)
                    if w_use_tx:
                        try:
                            w_sess.rollback()
                        except Exception:
                            pass
                    elif bak_info is not None and options["on_restore_error"] == "rollback" and backup_name:
                        # 非事务 DDL 方言（如 Inceptor/ArgoDB）补偿回滚：清理半成品新表并将备份表还原回原名
                        # 若底层 Thrift/JDBC 通道已因超时或断连损坏，自动重连干净会话执行补偿并写入明确审计记录
                        rb_t0 = time.perf_counter()
                        b_sch = str(bak_info.get("backup_schema") or act_sch or eff_sch)
                        new_fq_rb = w_dialect.format_fq_table(act_sch or eff_sch, tbl)
                        bak_fq_rb = w_dialect.format_fq_table(b_sch, backup_name)
                        drop_rb = f"DROP TABLE IF EXISTS {new_fq_rb}"
                        ren_rb = f"ALTER TABLE {bak_fq_rb} RENAME TO {new_fq_rb}"
                        rb_sqls: List[str] = []
                        rb_ok = False
                        rb_err = ""
                        rb_reconnected = False

                        exc_broken = _is_transport_broken_exc(exc)
                        exc_cancelled = (
                            bool(guard.handle.cancel_event.is_set())
                            or bool(guard.handle.reclaimed)
                            or bool(getattr(w_sess, "interrupted", False))
                            or isinstance(exc, InterruptedError)
                            or isinstance(getattr(exc, "__cause__", None), InterruptedError)
                            or isinstance(getattr(exc, "__context__", None), InterruptedError)
                        )
                        if (exc_broken or exc_cancelled) and callable(getattr(w_sess, "mark_broken", None)):
                            try:
                                w_sess.mark_broken(exc)
                            except Exception:
                                pass

                        def _run_rb_on(target_sess: Any) -> None:
                            target_sess.execute(drop_rb)
                            rb_sqls.append(drop_rb)
                            target_sess.execute(ren_rb)
                            rb_sqls.append(ren_rb)

                        sess_broken = bool(getattr(w_sess, "is_broken", False)) or exc_broken or exc_cancelled
                        if not sess_broken:
                            try:
                                _run_rb_on(w_sess)
                                rb_ok = True
                            except Exception as rb_exc1:
                                rb_err = str(rb_exc1)
                                if (
                                    _is_transport_broken_exc(rb_exc1)
                                    or isinstance(rb_exc1, InterruptedError)
                                    or bool(getattr(w_sess, "is_broken", False))
                                    or bool(guard.handle.cancel_event.is_set())
                                ):
                                    sess_broken = True
                                    if callable(getattr(w_sess, "mark_broken", None)):
                                        try:
                                            w_sess.mark_broken(rb_exc1)
                                        except Exception:
                                            pass

                        if not rb_ok and sess_broken:
                            rb_reconnected = True
                            rb_sqls.clear()
                            rb_timeout = min(120, int(tgt_rw_timeout or 120))
                            # 若当前任务已处于取消态，严禁复用绑定了已置位 cancel_event 的 worker_local.reconnect_session()，
                            # 必须打开独立非取消会话（未置位的 threading.Event）保证 DROP + RENAME 补偿原子完成，绝不遗留生产表为 _bak_
                            reconnected_sess: Any = None
                            if not exc_cancelled and not guard.handle.cancel_event.is_set():
                                wl_obj = getattr(_concurrency_mod, "WORKER_LOCAL", None) or getattr(
                                    _concurrency_mod, "worker_local", None
                                )
                                reconnect_fn = getattr(wl_obj, "reconnect_session", None) if wl_obj is not None else None
                                if callable(reconnect_fn):
                                    try:
                                        fresh_pair = reconnect_fn()
                                        if isinstance(fresh_pair, tuple) and fresh_pair:
                                            reconnected_sess = fresh_pair[0]
                                        elif fresh_pair is not None:
                                            reconnected_sess = fresh_pair
                                    except Exception as rec_exc:
                                        rb_err = str(rec_exc)
                            if reconnected_sess is not None:
                                try:
                                    _run_rb_on(reconnected_sess)
                                    rb_ok = True
                                    rb_err = ""
                                except Exception as rb_exc2:
                                    rb_err = str(rb_exc2)
                            if not rb_ok:
                                rb_sqls.clear()
                                try:
                                    with _open_ddl_session(
                                        ctx,
                                        tgt_conn_id,
                                        writable=True,
                                        timeout_sec=rb_timeout,
                                        supports_savepoint=False,
                                        run_handle=None,
                                        cancel_event=threading.Event(),
                                        progress_cb=_make_session_progress_cb("补偿回滚"),
                                    ) as fresh_rb_sess:
                                        _run_rb_on(fresh_rb_sess)
                                    rb_ok = True
                                    rb_err = ""
                                except Exception as rb_exc3:
                                    rb_err = str(rb_exc3)

                        rb_dur_ms = int(round((time.perf_counter() - rb_t0) * 1000.0))
                        executed_sqls.extend(rb_sqls)
                        rb_audit_msg = (
                            f"已通过{'重连新会话' if rb_reconnected else '当前会话'}清理半成品新表并将备份表 [{backup_name}] 还原为原表"
                            if rb_ok
                            else f"补偿回滚失败（{rb_err}），原表备份保留为 [{backup_name}]，请人工核查并执行 RENAME 恢复"
                        )
                        audit.append_item(
                            run_id=run_id,
                            seq=_next_seq(),
                            schema_name=act_sch or eff_sch,
                            table_name=tbl,
                            phase="COMPENSATION_ROLLBACK",
                            action_type="ROLLBACK_RENAME_BACKUP",
                            status="SUCCESS" if rb_ok else "FAILED",
                            affected_rows=0,
                            duration_ms=rb_dur_ms,
                            executed_sql=";\n".join(rb_sqls) + (";" if rb_sqls else ""),
                            error_message=rb_audit_msg,
                        )
                        if rb_ok:
                            err_str = f"{err_str}（已自动还原原表 {act_sch or eff_sch}.{tbl}）"
                        else:
                            err_str = f"{err_str}（补偿回滚失败: {rb_err}；原表备份保留为 {backup_name}，请人工核查）"
                    if _check_cancelled():
                        dur_ms = int(round((time.perf_counter() - t_item_start) * 1000.0))
                        audit.append_item(
                            run_id=run_id,
                            seq=_next_seq(),
                            schema_name=eff_sch,
                            table_name=tbl,
                            phase="TABLE_SUMMARY",
                            action_type="CANCELLED",
                            status="CANCELLED",
                            affected_rows=0,
                            duration_ms=dur_ms,
                            executed_sql=";\n".join(executed_sqls) + (";" if executed_sqls else ""),
                            error_message="任务已取消，当前表未提交变更已回滚",
                        )
                        return None
                    dur_ms = int(round((time.perf_counter() - t_item_start) * 1000.0))
                    audit.append_item(
                        run_id=run_id,
                        seq=_next_seq(),
                        schema_name=eff_sch,
                        table_name=tbl,
                        phase="TABLE_SUMMARY",
                        action_type="SYNC_FAILED",
                        status="FAILED",
                        affected_rows=0,
                        duration_ms=dur_ms,
                        executed_sql=";\n".join(executed_sqls) + (";" if executed_sqls else ""),
                        error_message=err_str,
                    )
                    DDL_SYNC_PROGRESS_STORE.update(
                        prog_key,
                        done_steps_delta=1,
                        table_idx=idx,
                        table_patch={"status": "FAILED", "stage": "", "duration_ms": dur_ms, "message": err_str},
                    )
                    _bump_progress_cb(fq_disp)
                    if not options["continue_on_error"]:
                        stop_event.set()
                    return {
                        "table_result": {
                            "fq_name": fq_disp,
                            "schema_name": eff_sch,
                            "table_name": tbl,
                            "status": "FAILED",
                            "action_kind": "FAILED",
                            "backup_name": "",
                            "restored_rows": 0,
                            "duration_ms": dur_ms,
                            "message": err_str,
                        },
                        "detail_line": f"  [还原失败] {fq_disp:<34} | 耗时: {_format_duration_sec(dur_ms):>6} | 报错: {err_str}",
                        "failed": True,
                        "failed_fq": fq_disp,
                    }

            pass1_outcomes: List[Optional[Dict[str, Any]]] = []
            if source_items and not _check_cancelled():
                pass1_outcomes = run_parallel_with_sessions(
                    source_items,
                    max_workers=eff_workers,
                    session_factory=_writable_worker_session_factory,
                    worker_fn=_sync_one_table,
                    cancel_check=_check_cancelled,
                    stop_event=stop_event,
                    run_handle=guard.handle,
                )

            _check_cancelled()

            # 按原始表顺序确定性聚合 Pass 1 结果、备份表与延迟外键队列
            for idx, outcome in enumerate(pass1_outcomes):
                if outcome is None:
                    DDL_SYNC_PROGRESS_STORE.update(
                        prog_key,
                        table_idx=idx,
                        table_patch={
                            "status": "CANCELLED" if cancelled else "SKIPPED",
                            "stage": "",
                            "message": "任务已取消" if cancelled else "因前置表失败已中止",
                        },
                    )
                    continue
                table_results.append(outcome["table_result"])
                detail_lines.append(outcome["detail_line"])
                if outcome.get("failed"):
                    failed_cnt += 1
                    failed_table_names.append(outcome["failed_fq"])
                elif outcome.get("skipped"):
                    skipped_cnt += 1
                else:
                    created_cnt += int(outcome.get("created") or 0)
                    rebuilt_cnt += int(outcome.get("rebuilt") or 0)
                    backed_up_cnt += int(outcome.get("backed_up") or 0)
                    restored_tbl_cnt += int(outcome.get("restored_tbl") or 0)
                    total_restored_rows += int(outcome.get("restored_rows") or 0)
                    if outcome.get("backup_meta"):
                        backup_tables_meta.append(outcome["backup_meta"])
                    if outcome.get("deferred_fks"):
                        deferred_fk_queue.extend(outcome["deferred_fks"])

            # BARRIER -> Pass 2: 所有 Pass 1 工作线程全部完成后，在单可写会话上串行应用延迟外键约束
            fk_total = len(deferred_fk_queue)
            if fk_total > 0 and not cancelled:
                DDL_SYNC_PROGRESS_STORE.update(
                    prog_key,
                    percent=90,
                    active_table=f"延迟外键 ({fk_total} 条)",
                    active_stage="延迟外键",
                    active_phase_idx=3,
                    fk_total=fk_total,
                )
                with _writable_worker_session_factory() as (fk_sess, fk_dialect):
                    fk_use_tx = bool(fk_dialect.capabilities.supports_transactional_ddl) and not getattr(
                        fk_sess, "is_thrift", False
                    )
                    for fk_sch, fk_fq, fk_sql in deferred_fk_queue:
                        if _check_cancelled():
                            break
                        guard.touch()
                        fk_t0 = time.perf_counter()
                        try:
                            if fk_use_tx:
                                fk_sess.begin()
                            fk_dialect.apply_lock_timeout(fk_sess, options["lock_timeout_sec"])
                            if is_pg_family:
                                _apply_local_search_path(
                                    fk_sess,
                                    fk_dialect,
                                    fk_sch,
                                    savepoint_name="sp_fk_sp",
                                )
                            fk_sess.execute(fk_sql)
                            if fk_use_tx:
                                fk_sess.commit()
                            fk_succ += 1
                            audit.append_item(
                                run_id=run_id,
                                seq=_next_seq(),
                                schema_name=fk_sch,
                                table_name=fk_fq.split(".", 1)[-1],
                                phase="DEFERRED_FK",
                                action_type="ADD_FOREIGN_KEY",
                                status="SUCCESS",
                                duration_ms=int(round((time.perf_counter() - fk_t0) * 1000.0)),
                                executed_sql=fk_sql,
                            )
                        except Exception as fk_exc:
                            if fk_use_tx:
                                try:
                                    fk_sess.rollback()
                                except Exception:
                                    pass
                            if _check_cancelled():
                                break
                            fk_fail += 1
                            audit.append_item(
                                run_id=run_id,
                                seq=_next_seq(),
                                schema_name=fk_sch,
                                table_name=fk_fq.split(".", 1)[-1],
                                phase="DEFERRED_FK",
                                action_type="ADD_FOREIGN_KEY",
                                status="FAILED",
                                duration_ms=int(round((time.perf_counter() - fk_t0) * 1000.0)),
                                executed_sql=fk_sql,
                                error_message=str(fk_exc),
                            )
                            detail_lines.append(f"  [外键失败] {fk_fq:<34} | 报错: {fk_exc}")
                        DDL_SYNC_PROGRESS_STORE.update(prog_key, fk_succeeded=fk_succ, fk_failed=fk_fail)

                if fk_succ > 0:
                    detail_lines.append(f"  [外键恢复] 已应用延迟外键约束 {fk_succ}/{fk_total} 条")

            succeeded_cnt = created_cnt + rebuilt_cnt
            has_partial_tbl = any(t["status"] == "PARTIAL" for t in table_results)
            if cancelled or guard.handle.cancel_event.is_set() or guard.handle.reclaimed:
                final_status = "CANCELLED"
            elif failed_cnt == 0 and fk_fail == 0 and not has_partial_tbl:
                final_status = "SUCCESS" if (succeeded_cnt > 0 or skipped_cnt > 0) else "SKIPPED"
            elif succeeded_cnt > 0 or skipped_cnt > 0:
                final_status = "PARTIAL"
            else:
                final_status = "FAILED"

            duration_ms = int(round((time.perf_counter() - t_start) * 1000.0))
            fk_summary_line = f" | 外键 {fk_succ}/{fk_total}" if fk_total > 0 else ""
            report_lines = [
                "================================================================================",
                "                     【表结构同步报告 - IMPORT 还原完成】                       ",
                "================================================================================",
                f"  目标环境 : {tgt_env.get('env_name') or tgt_snap['db_type']}",
                f"  同步方向 : {src_label} -> {tgt_snap['connection_name']} ({direction})",
                f"  并发线程 : {_format_concurrency_desc(eff_workers, conc_note)}",
                "  安全确认 : 已校验通过",
                f"  执行时间 : {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                (
                    f"  统计汇总 : 共处理 {len(source_items)} 张表 | 成功 {succeeded_cnt} 张 "
                    f"(新建 {created_cnt}, 备份重建 {rebuilt_cnt}, 回插 {restored_tbl_cnt} 表 / {total_restored_rows} 行) "
                    f"| 跳过 {skipped_cnt} 张 | 失败 {failed_cnt} 张{fk_summary_line}"
                ),
                "--------------------------------------------------------------------------------",
                "【明细列表】:",
                *(detail_lines if detail_lines else ["  (未匹配到任何待同步表)"]),
                "================================================================================",
            ]
            report_text = "\n".join(report_lines)

            plan_snapshot = {
                "mode": mode,
                "source_connection_name": src_label,
                "target_connection_id": tgt_conn_id,
                "target_connection_name": tgt_snap["connection_name"],
                "dialect_direction": direction,
                "snapshot_id": str(params.get("snapshot_id") or ""),
                "requested_concurrency": int(options["concurrency"]),
                "effective_concurrency": int(eff_workers),
                "concurrency_note": conc_note,
                "created_count": created_cnt,
                "rebuilt_count": rebuilt_cnt,
                "backed_up_count": backed_up_cnt,
                "backup_tables": backup_tables_meta,
                "restored_tables_count": restored_tbl_cnt,
                "restored_rows": total_restored_rows,
                "fk_total": fk_total,
                "fk_succeeded": fk_succ,
                "fk_failed": fk_fail,
            }
            final_run = audit.finalize_run(
                run_id,
                status=final_status,
                matched_tables=len(source_items) + len(extract_errors),
                succeeded_tables=succeeded_cnt,
                failed_tables=failed_cnt,
                skipped_tables=skipped_cnt,
                total_inserted_rows=total_restored_rows,
                duration_ms=duration_ms,
                report_text=report_text,
                plan_snapshot=plan_snapshot,
            )
            guard.mark_finalized()
            if not guard.handle.reclaimed:
                DDL_SYNC_PROGRESS_STORE.finalize_pending(
                    prog_key,
                    status="CANCELLED" if final_status == "CANCELLED" else "SKIPPED",
                    message="任务已取消" if final_status == "CANCELLED" else "已中止",
                )
                DDL_SYNC_PROGRESS_STORE.update(
                    prog_key,
                    percent=100,
                    done_steps=len(source_items) if final_status != "CANCELLED" and not stop_event.is_set() else None,
                    status=final_status,
                )

            return {
                "ok": True,
                "tool_id": self.descriptor.tool_id,
                "mode": mode,
                "run_id": run_id,
                "status": str(final_run.get("status") or final_status),
                "connection_name": f"{src_label} → {tgt_snap['connection_name']}",
                "target_connection_id": tgt_conn_id,
                "target_connection_name": tgt_snap["connection_name"],
                "dialect_direction": direction,
                "audit_digest": final_run.get("audit_digest") or "",
                "digest_valid": True,
                "report_text": report_text,
                "message": (
                    f"同步完成：成功 {succeeded_cnt} 表（新建 {created_cnt} / 重建 {rebuilt_cnt} / 回插 {total_restored_rows} 行）"
                    + (f"，失败 {failed_cnt} 表" if failed_cnt else "")
                ),
                "warning": f"存在 {fk_fail} 条延迟外键约束应用失败，请查看回执明细" if fk_fail > 0 else "",
                "summary": {
                    "matched_tables": len(source_items) + len(extract_errors),
                    "succeeded_tables": succeeded_cnt,
                    "failed_tables": failed_cnt,
                    "skipped_tables": skipped_cnt,
                    "created_count": created_cnt,
                    "rebuilt_count": rebuilt_cnt,
                    "backed_up_count": backed_up_cnt,
                    "restored_tables_count": restored_tbl_cnt,
                    "total_inserted_rows": total_restored_rows,
                    "fk_total": fk_total,
                    "fk_succeeded": fk_succ,
                    "fk_failed": fk_fail,
                    "duration_ms": duration_ms,
                    "requested_concurrency": int(options["concurrency"]),
                    "effective_concurrency": int(eff_workers),
                    "concurrency_note": conc_note,
                },
                "tables": table_results,
                "backup_tables": backup_tables_meta,
                "failed_tables": failed_table_names,
            }

    # ==================== 一键清理备份表（列表探查 + 安全清理 + 审计存证） ====================

    def list_backups(
        self,
        ctx: Any,
        *,
        connection_id: str = "",
        run_id: str = "",
        schema_filter: str = "",
    ) -> Dict[str, Any]:
        """探查目标库或指定审计批次下仍存留的 *_bak_YYYYMMDD_HHMMSS 安全备份表."""
        audit = AuditService(ctx.store)
        eff_conn_id = str(connection_id or "").strip()
        clean_run_id = str(run_id or "").strip()
        recorded_items: List[Dict[str, Any]] = []

        if clean_run_id:
            detail = audit.get_run_detail(clean_run_id)
            run_row = detail.get("run") or {}
            params = run_row.get("params") or {}
            snap = run_row.get("plan_snapshot") or {}
            if not eff_conn_id:
                eff_conn_id = str(
                    run_row.get("target_connection_id")
                    or snap.get("target_connection_id")
                    or params.get("target_connection_id")
                    or run_row.get("connection_id")
                    or ""
                ).strip()
            recorded_items = _extract_backup_tables_from_audit_detail(detail)

        if not eff_conn_id:
            raise ValueError("请先选择目标数据源连接")

        conn_snap = get_connection_profile_snapshot(ctx, eff_conn_id)
        dialect = create_dialect_adapter(conn_snap["db_type"], default_schema=conn_snap["default_schema"])
        if not dialect.capabilities.supports_ddl_extract:
            raise ValueError(f"数据源方言 [{dialect.capabilities.display_name}] 暂不支持备份表扫描与清理")

        list_bak_timeout = _resolve_ddl_timeout_sec(conn_snap["db_type"], {"timeout_sec": 0}, writable=False)
        with _open_ddl_session(ctx, eff_conn_id, writable=False, timeout_sec=list_bak_timeout) as sess:
            dialect.probe_runtime_mode(sess)
            env = dialect.probe_ddl_env(sess)
            live_items = dialect.list_backup_tables(sess, schema_filter=schema_filter, env=env)

        is_pg_family = dialect.capabilities.dialect_id in ("POSTGRESQL", "DWS")
        live_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
        live_by_tbl: Dict[str, Dict[str, Any]] = {}
        for lv in live_items:
            sch_l = str(lv.get("schema_name") or "").lower()
            tbl_l = str(lv.get("table_name") or "").lower()
            live_by_key[(sch_l, tbl_l)] = lv
            live_by_tbl.setdefault(tbl_l, lv)

        def _preview_drop_sql(sch: str, tbl: str) -> str:
            if dialect.capabilities.dialect_id == "SQLITE":
                return f"DROP TABLE IF EXISTS {dialect.quote_ident(tbl)};"
            return f"DROP TABLE IF EXISTS {dialect.format_fq_table(sch, tbl)};"

        result_items: List[Dict[str, Any]] = []
        if clean_run_id:
            for rec in recorded_items:
                sch = str(rec.get("schema_name") or "")
                tbl = str(rec.get("table_name") or "")
                parsed = parse_ddl_sync_backup_table(tbl) or {}
                live = live_by_key.get((sch.lower(), tbl.lower())) or live_by_tbl.get(tbl.lower())
                eff_sch = str(live["schema_name"]) if live else sch
                eff_tbl = str(live["table_name"]) if live else tbl
                result_items.append(
                    {
                        "schema_name": eff_sch,
                        "table_name": eff_tbl,
                        "fq_name": f"{eff_sch}.{eff_tbl}" if eff_sch else eff_tbl,
                        "origin_fq_name": str(rec.get("origin_fq_name") or ""),
                        "source_run_id": clean_run_id,
                        "backup_time": (live or {}).get("backup_time") or parsed.get("backup_time") or "",
                        "base_hint": (live or {}).get("base_hint") or parsed.get("base_hint") or "",
                        "row_count_est": int((live or {}).get("row_count_est") or 0),
                        "size_bytes": int((live or {}).get("size_bytes") or 0),
                        "is_partitioned": bool((live or {}).get("is_partitioned")),
                        "exists": live is not None,
                        "drop_sql": _preview_drop_sql(eff_sch, eff_tbl),
                    }
                )
        else:
            # 结合近期审计回执补充原表名与批次号提示（轻量非致命）
            origin_map: Dict[Tuple[str, str], Tuple[str, str]] = {}
            try:
                recent = audit.list_runs(tool_id=self.descriptor.tool_id, page=1, page_size=40)
                for r in recent.get("items") or []:
                    snap = r.get("plan_snapshot") or {}
                    for bt in snap.get("backup_tables") or []:
                        if not isinstance(bt, dict):
                            continue
                        k = (
                            str(bt.get("schema_name") or "").lower(),
                            str(bt.get("table_name") or "").lower(),
                        )
                        origin_map.setdefault(k, (str(bt.get("origin_fq_name") or ""), str(r.get("run_id") or "")))
            except Exception:
                pass

            for lv in live_items:
                sch = str(lv.get("schema_name") or "")
                tbl = str(lv.get("table_name") or "")
                orig_fq, src_rid = origin_map.get((sch.lower(), tbl.lower()), ("", ""))
                result_items.append(
                    {
                        **lv,
                        "origin_fq_name": orig_fq,
                        "source_run_id": src_rid,
                        "drop_sql": _preview_drop_sql(sch, tbl),
                    }
                )

        existing_cnt = sum(1 for it in result_items if it.get("exists"))
        gone_cnt = len(result_items) - existing_cnt
        total_bytes = sum(int(it.get("size_bytes") or 0) for it in result_items if it.get("exists"))

        return {
            "ok": True,
            "connection_id": eff_conn_id,
            "connection_name": conn_snap["connection_name"],
            "db_type": conn_snap["db_type"],
            "supports_cascade": is_pg_family,
            "run_id": clean_run_id,
            "items": result_items,
            "summary": {
                "total": len(result_items),
                "existing": existing_cnt,
                "already_gone": gone_cnt,
                "total_size_bytes": total_bytes,
            },
        }

    def cleanup_backups(
        self,
        ctx: Any,
        params: Dict[str, Any],
        *,
        task_id: str = "",
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """安全清理已确认无误的 *_bak_YYYYMMDD_HHMMSS 备份表，全程写入不可变 SHA-256 审计账本."""
        if not bool(params.get("confirm_drop", False)):
            raise ValueError("执行备份表清理前必须显式确认（confirm_drop=true）")

        conn_id = str(params.get("connection_id") or "").strip()
        if not conn_id:
            raise ValueError("请先指定目标数据源连接")

        raw_targets = params.get("backup_tables") or []
        if not isinstance(raw_targets, list) or not raw_targets:
            raise ValueError("请至少选择一张待清理的备份表")

        source_run_id = str(params.get("source_run_id") or "").strip()
        lock_timeout_sec = max(1, min(300, int(params.get("lock_timeout_sec") or 5)))
        cascade = bool(params.get("cascade", False))
        continue_on_error = bool(params.get("continue_on_error", True))

        # 入口前置白名单硬校验：任一非备份表或系统目录立即拒绝，绝不打开可写会话
        targets: List[Tuple[str, str]] = []
        seen: set[Tuple[str, str]] = set()
        for raw in raw_targets:
            if isinstance(raw, dict):
                sch = str(raw.get("schema_name") or "").strip().strip('"').strip("`")
                tbl = str(raw.get("table_name") or "").strip().strip('"').strip("`")
            else:
                s_raw = str(raw or "").strip()
                if "." in s_raw:
                    sch, tbl = [p.strip().strip('"').strip("`") for p in s_raw.split(".", 1)]
                else:
                    sch, tbl = "", s_raw.strip('"').strip("`")
            if not tbl:
                continue
            if is_system_schema(sch):
                raise ValueError(f"安全护栏拦截：禁止清理系统目录 [{sch}] 下的对象")
            if not is_ddl_sync_backup_table(tbl):
                raise ValueError(f"安全护栏拦截：[{tbl}] 不是结构同步生成的 *_bak_YYYYMMDD_HHMMSS 备份表，禁止清理")
            key = (sch.lower(), tbl.lower())
            if key not in seen:
                seen.add(key)
                targets.append((sch, tbl))

        if not targets:
            raise ValueError("未提供有效的待清理备份表")

        t_start = time.perf_counter()
        conn_snap = get_connection_profile_snapshot(ctx, conn_id)
        dialect = create_dialect_adapter(conn_snap["db_type"], default_schema=conn_snap["default_schema"])
        if not dialect.capabilities.supports_ddl_extract:
            raise ValueError(f"数据源方言 [{dialect.capabilities.display_name}] 暂不支持备份表清理")

        run_id = f"RUN-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        prog_key = str(task_id or run_id).strip()
        task_progress = getattr(ctx, "task_progress", None)
        lock_targets = [f"{s}.{t}" if s else t for s, t in targets]
        held_locks = acquire_table_locks_safely(
            ctx.store,
            conn_id,
            lock_targets,
            run_id,
            task_progress=task_progress,
        )

        audit = AuditService(ctx.store)

        with RunLifecycleGuard(
            store=ctx.store,
            run_id=run_id,
            task_id=prog_key,
            tool_id=self.descriptor.tool_id,
            connection_id=conn_id,
            tables=lock_targets,
            task_progress=task_progress,
            cancel_check=cancel_check,
            acquired_locks=held_locks,
        ) as guard:
            audit.create_run(
                run_id=run_id,
                tool_id=self.descriptor.tool_id,
                tool_version=self.descriptor.version,
                connection_id=conn_id,
                connection_name=conn_snap["connection_name"],
                db_type=conn_snap["db_type"],
                connection_target_snapshot=conn_snap["target_snapshot"],
                target_connection_id=conn_id,
                target_connection_name=conn_snap["connection_name"],
                params={
                    "mode": "cleanup_backups",
                    "target_connection_id": conn_id,
                    "source_run_id": source_run_id,
                    "backup_tables": [{"schema_name": s, "table_name": t} for s, t in targets],
                },
                options={
                    "lock_timeout_sec": lock_timeout_sec,
                    "cascade": cascade,
                    "continue_on_error": continue_on_error,
                },
                task_id=prog_key,
                parent_run_id=source_run_id,
            )

            dropped_cnt = 0
            already_gone_cnt = 0
            failed_cnt = 0
            cancelled = False
            dropped_fqs: List[str] = []
            already_gone_fqs: List[str] = []
            failed_tables: List[str] = []
            table_results: List[Dict[str, Any]] = []
            detail_lines: List[str] = []
            seq = 0

            cleanup_timeout = _resolve_ddl_timeout_sec(
                conn_snap["db_type"],
                {
                    "lock_timeout_sec": lock_timeout_sec,
                    "timeout_sec": int(params.get("timeout_sec") or 0),
                },
                writable=True,
            )
            with _open_ddl_session(
                ctx,
                conn_id,
                writable=True,
                timeout_sec=cleanup_timeout,
                supports_savepoint=dialect.capabilities.supports_savepoint,
                run_handle=guard.handle,
                cancel_event=guard.handle.cancel_event,
                progress_cb=lambda *_a, **_kw: guard.touch(),
            ) as sess:
                dialect.probe_runtime_mode(sess)
                env = dialect.probe_ddl_env(sess)
                use_tx = bool(dialect.capabilities.supports_transactional_ddl) and not getattr(sess, "is_thrift", False)
                total = len(targets)

                for idx, (sch, tbl) in enumerate(targets, start=1):
                    if guard.is_cancelled():
                        cancelled = True
                        break
                    guard.touch()
                    fq_disp = f"{sch}.{tbl}" if sch else tbl
                    if progress_cb:
                        pct = int(95 * idx / max(1, total))
                        progress_cb(pct, "清理备份表", f"正在清理 {fq_disp} ({idx}/{total})…", idx, total)

                    t_item = time.perf_counter()
                    executed_sqls: List[str] = []
                    try:
                        if use_tx:
                            sess.begin()
                        lt_sql = dialect.apply_lock_timeout(sess, lock_timeout_sec)
                        if lt_sql:
                            executed_sqls.append(lt_sql)
                        res = dialect.drop_backup_table(sess, sch, tbl, cascade=cascade, env=env)
                        if res.get("executed_sql"):
                            executed_sqls.append(str(res["executed_sql"]))
                        if use_tx:
                            sess.commit()

                        dur_ms = int(round((time.perf_counter() - t_item) * 1000.0))
                        act_sch = str(res.get("actual_schema") or sch or "")
                        act_tbl = str(res.get("actual_table") or tbl)
                        act_fq = f"{act_sch}.{act_tbl}" if act_sch else act_tbl

                        if res.get("already_gone"):
                            already_gone_cnt += 1
                            already_gone_fqs.append(act_fq)
                            msg = "备份表已不存在（已跳过）"
                            status_item = "SKIPPED"
                            detail_lines.append(f"  [已不存在] {act_fq:<40} | 耗时: {_format_duration_sec(dur_ms):>6}")
                        else:
                            dropped_cnt += 1
                            dropped_fqs.append(act_fq)
                            msg = "已安全清理备份表" + (" (CASCADE)" if cascade else "")
                            status_item = "SUCCESS"
                            detail_lines.append(f"  [清理成功] {act_fq:<40} | 耗时: {_format_duration_sec(dur_ms):>6}")

                        seq += 1
                        audit.append_item(
                            run_id=run_id,
                            seq=seq,
                            schema_name=act_sch,
                            table_name=act_tbl,
                            phase="TABLE_SUMMARY",
                            action_type="DROP_BACKUP_TABLE",
                            status=status_item,
                            affected_rows=0,
                            duration_ms=dur_ms,
                            executed_sql=";\n".join(executed_sqls) + (";" if executed_sqls else ""),
                            error_message=msg,
                        )
                        table_results.append(
                            {
                                "fq_name": act_fq,
                                "schema_name": act_sch,
                                "table_name": act_tbl,
                                "status": status_item,
                                "duration_ms": dur_ms,
                                "message": msg,
                            }
                        )
                    except Exception as exc:
                        if use_tx:
                            try:
                                sess.rollback()
                            except Exception:
                                pass
                        if guard.is_cancelled():
                            cancelled = True
                            break
                        dur_ms = int(round((time.perf_counter() - t_item) * 1000.0))
                        failed_cnt += 1
                        failed_tables.append(fq_disp)
                        err_str = str(exc)
                        seq += 1
                        audit.append_item(
                            run_id=run_id,
                            seq=seq,
                            schema_name=sch,
                            table_name=tbl,
                            phase="TABLE_SUMMARY",
                            action_type="DROP_BACKUP_TABLE",
                            status="FAILED",
                            affected_rows=0,
                            duration_ms=dur_ms,
                            executed_sql=";\n".join(executed_sqls) + (";" if executed_sqls else ""),
                            error_message=err_str,
                        )
                        table_results.append(
                            {
                                "fq_name": fq_disp,
                                "schema_name": sch,
                                "table_name": tbl,
                                "status": "FAILED",
                                "duration_ms": dur_ms,
                                "message": err_str,
                            }
                        )
                        detail_lines.append(f"  [清理失败] {fq_disp:<40} | 报错: {err_str}")
                        if not continue_on_error:
                            break

            duration_ms = int(round((time.perf_counter() - t_start) * 1000.0))
            if cancelled or guard.handle.cancel_event.is_set() or guard.handle.reclaimed:
                final_status = "CANCELLED"
            elif failed_cnt == 0:
                final_status = "SUCCESS" if dropped_cnt > 0 else "SKIPPED"
            elif dropped_cnt > 0 or already_gone_cnt > 0:
                final_status = "PARTIAL"
            else:
                final_status = "FAILED"

            report_lines = [
                "================================================================================",
                "                     【表结构同步 - 历史备份表清理报告】                       ",
                "================================================================================",
                f"  目标连接 : {conn_snap['connection_name']} ({conn_snap['db_type']})",
                f"  关联批次 : {source_run_id or '全局扫描'}",
                f"  级联模式 : {'CASCADE' if cascade else 'RESTRICT（安全默认）'}",
                f"  执行时间 : {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                f"  统计汇总 : 目标 {len(targets)} 表 | 已清理 {dropped_cnt} 表 | 已不存在 {already_gone_cnt} 表 | 失败 {failed_cnt} 表",
                "--------------------------------------------------------------------------------",
                "【明细列表】:",
                *(detail_lines if detail_lines else ["  (无待清理记录)"]),
                "================================================================================",
            ]
            report_text = "\n".join(report_lines)

            plan_snapshot = {
                "mode": "cleanup_backups",
                "source_run_id": source_run_id,
                "target_connection_id": conn_id,
                "target_connection_name": conn_snap["connection_name"],
                "dialect_direction": f"{conn_snap['db_type']} · 清理备份",
                "dropped_count": dropped_cnt,
                "already_gone_count": already_gone_cnt,
                "failed_count": failed_cnt,
                "cascade": cascade,
            }
            final_run = audit.finalize_run(
                run_id,
                status=final_status,
                matched_tables=len(targets),
                succeeded_tables=dropped_cnt,
                failed_tables=failed_cnt,
                skipped_tables=already_gone_cnt,
                duration_ms=duration_ms,
                report_text=report_text,
                plan_snapshot=plan_snapshot,
            )
            guard.mark_finalized()

            if progress_cb:
                progress_cb(
                    100,
                    "清理完成",
                    f"已清理 {dropped_cnt} 张备份表" + (f"，失败 {failed_cnt} 张" if failed_cnt else ""),
                    dropped_cnt + already_gone_cnt,
                    max(1, len(targets)),
                )

            return {
                "ok": True,
                "tool_id": self.descriptor.tool_id,
                "mode": "cleanup_backups",
                "run_id": run_id,
                "source_run_id": source_run_id,
                "connection_id": conn_id,
                "connection_name": conn_snap["connection_name"],
                "dialect_direction": plan_snapshot["dialect_direction"],
                "status": str(final_run.get("status") or final_status),
                "audit_digest": final_run.get("audit_digest") or "",
                "digest_valid": True,
                "report_text": report_text,
                "message": (
                    f"已清理 {dropped_cnt} 张备份表"
                    + (f"（{already_gone_cnt} 张已不存在）" if already_gone_cnt else "")
                    + (f"，失败 {failed_cnt} 张" if failed_cnt else "")
                ),
                "summary": {
                    "matched_tables": len(targets),
                    "succeeded_tables": dropped_cnt,
                    "dropped_count": dropped_cnt,
                    "already_gone_count": already_gone_cnt,
                    "skipped_tables": already_gone_cnt,
                    "failed_tables": failed_cnt,
                    "duration_ms": duration_ms,
                },
                "tables": table_results,
                "dropped_fqs": dropped_fqs,
                "already_gone_fqs": already_gone_fqs,
                "failed_tables": failed_tables,
            }
