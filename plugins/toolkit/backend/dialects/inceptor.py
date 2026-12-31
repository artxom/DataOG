"""星环 Inceptor / ArgoDB 方言适配器 (dialects/inceptor.py).

全面覆盖：
- ORC ACID 事务表（非分区、单键 Hive 分区、多键 Hive 分区、Range 分区）；
- ArgoDB / Holodesk 表（原生 CRUD、单值分区、Range 分区、多键分区）；
- 非 ACID 普通 Hive/Inceptor 表（单键/多键分区走 INSERT OVERWRITE 或 DROP+动态分区 INSERT；非分区非 ACID 预检精准阻断）；
- 兼容 JDBC `rowcount == -1`，配合执行后计数核验确保审计行数真实可靠。
"""

from __future__ import annotations

import datetime
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import unquote as _url_unquote

from ..db_session import ManagedDbSession, is_transport_broken_error
from ..ddl_sanitizer import (
    build_restore_column_select_expr,
    is_ddl_sync_backup_table,
    is_system_schema,
    make_safe_backup_name,
    parse_ddl_sync_backup_table,
)
from .base import (
    SYSTEM_SCHEMAS,
    ColumnMeta,
    DateFormatKind,
    DayStepAction,
    DialectAdapter,
    DialectCapabilities,
    PartitionInfo,
    PartitionRangeItem,
    TableInspectMeta,
    classify_date_string_sample,
    clean_column_name_input,
    compile_table_rule,
    extract_string_type_length,
    format_ratio_literal,
    is_string_column_type,
    make_short_query,
    match_query_against_tables,
    pattern_matches,
    try_parse_boundary_date,
    validate_pid,
)

_HIVE_DEFAULT_PARTITION = "__HIVE_DEFAULT_PARTITION__"
_SAFE_QUERY_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
_COL_IDENT_RE = re.compile(r"^[A-Za-z_\u4e00-\u9fff][A-Za-z0-9_$\u4e00-\u9fff]*$")
_DDL_CONSTRAINT_HEADS = frozenset(
    {
        "primary",
        "constraint",
        "unique",
        "check",
        "foreign",
        "index",
        "key",
        "shard",
        "clustered",
        "sorted",
        "partition",
        "subpartition",
        "like",
        "exclude",
        "partial",
    }
)
_DDL_NON_TYPE_HEADS = frozenset(
    {
        "comment",
        "not",
        "null",
        "default",
        "primary",
        "unique",
        "check",
        "references",
        "collate",
        "generated",
        "auto_increment",
        "as",
        "values",
        "less",
        "in",
    }
)
_HOLODESK_STORAGE_TOKENS = (
    "holodesk",
    "argodb",
    "memstore2",
    "stargate",
    "inceptor.crud",
    "shiva.",
    "stored as holodesk",
    "stored as hyperbase",
    "stored as hyperdrive",
)
_CRUD_DYN_CODE_RE = re.compile(r"\b113(?:3[5-9]|[4-8]\d|9[0-7])\b")


def _find_matching_paren(text: str, open_idx: int) -> int:
    """从 open_idx ('(') 出发扫描配对的 ')'，忽略单/双/反引号字面量与 SQL 注释."""
    if open_idx < 0 or open_idx >= len(text) or text[open_idx] != "(":
        return -1
    depth = 0
    in_sq = False
    in_dq = False
    in_bt = False
    i = open_idx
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
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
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
        if ch == "-" and i + 1 < n and text[i + 1] == "-":
            nl = text.find("\n", i + 2)
            i = n if nl < 0 else nl + 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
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
                return i
        i += 1
    return -1


def _split_top_level_csv(text: str) -> List[str]:
    """按顶层逗号拆分片段（保留圆括号 `VARCHAR(8)`/`DECIMAL(18,2)` 与尖括号 `MAP<K,V>` 内部逗号）."""
    parts: List[str] = []
    cur: List[str] = []
    p_depth = 0
    a_depth = 0
    in_sq = False
    in_dq = False
    in_bt = False
    i = 0
    n = len(text or "")
    while i < n:
        ch = text[i]
        if in_sq:
            cur.append(ch)
            if ch == "\\" and i + 1 < n:
                cur.append(text[i + 1])
                i += 2
                continue
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    cur.append("'")
                    i += 2
                    continue
                in_sq = False
            i += 1
            continue
        if in_dq:
            cur.append(ch)
            if ch == "\\" and i + 1 < n:
                cur.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                if i + 1 < n and text[i + 1] == '"':
                    cur.append('"')
                    i += 2
                    continue
                in_dq = False
            i += 1
            continue
        if in_bt:
            cur.append(ch)
            if ch == "`":
                in_bt = False
            i += 1
            continue
        if ch == "-" and i + 1 < n and text[i + 1] == "-":
            nl = text.find("\n", i + 2)
            i = n if nl < 0 else nl + 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        if ch == "'":
            in_sq = True
            cur.append(ch)
        elif ch == '"':
            in_dq = True
            cur.append(ch)
        elif ch == "`":
            in_bt = True
            cur.append(ch)
        elif ch == "(":
            p_depth += 1
            cur.append(ch)
        elif ch == ")":
            p_depth = max(0, p_depth - 1)
            cur.append(ch)
        elif ch == "<":
            a_depth += 1
            cur.append(ch)
        elif ch == ">":
            a_depth = max(0, a_depth - 1)
            cur.append(ch)
        elif ch == "," and p_depth == 0 and a_depth == 0:
            seg = "".join(cur).strip()
            if seg:
                parts.append(seg)
            cur = []
        else:
            cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def _strip_leading_sql_comments(text: str) -> str:
    s = str(text or "").lstrip()
    while s:
        if s.startswith("--"):
            nl = s.find("\n")
            s = "" if nl < 0 else s[nl + 1 :].lstrip()
        elif s.startswith("/*"):
            end = s.find("*/", 2)
            s = "" if end < 0 else s[end + 2 :].lstrip()
        else:
            break
    return s


def _extract_col_name_and_type(seg: str) -> Optional[Tuple[str, str]]:
    """从单条列或分区键定义中提取 (列名, 类型字符串)；支持带括号类型如 VARCHAR(8)/DECIMAL(18,2) 与无类型分区键名."""
    clean = _strip_leading_sql_comments(seg)
    if not clean:
        return None
    m = re.match(r"^(?:`([^`]+)`|\"([^\"]+)\"|([A-Za-z_\u4e00-\u9fff][A-Za-z0-9_$\u4e00-\u9fff]*))", clean)
    if not m:
        return None
    quoted = bool(m.group(1) or m.group(2))
    col_name = clean_column_name_input(m.group(1) or m.group(2) or m.group(3) or "")
    if not col_name:
        return None
    if not quoted and col_name.lower() in _DDL_CONSTRAINT_HEADS:
        return None

    rest = clean[m.end() :].strip()
    if not rest:
        return (col_name, "")

    m_head = re.match(r"^([A-Za-z][A-Za-z0-9_]*)", rest)
    if not m_head:
        return (col_name, "")
    head_word = m_head.group(1)
    if head_word.lower() in _DDL_NON_TYPE_HEADS:
        return (col_name, "")

    # 扫描完整类型声明（支持 CHARACTER VARYING(10) / DOUBLE PRECISION / VARCHAR2(10 BYTE) / MAP<STRING,STRING>）
    pos = m_head.end()
    low_head = head_word.lower()
    if low_head in ("character", "char", "double", "unsigned", "national"):
        m_next = re.match(r"^\s+(varying|precision|char|character|varchar|int|bigint|smallint|tinyint)\b", rest[pos:], re.IGNORECASE)
        if m_next:
            pos += m_next.end()
    tail_ws = rest[pos:]
    m_open = re.match(r"^\s*([(<])", tail_ws)
    if m_open:
        opener = m_open.group(1)
        rel_open = pos + m_open.start(1)
        if opener == "(":
            rel_close = _find_matching_paren(rest, rel_open)
            if rel_close != -1:
                pos = rel_close + 1
        else:
            depth = 0
            k = rel_open
            while k < len(rest):
                if rest[k] == "<":
                    depth += 1
                elif rest[k] == ">":
                    depth -= 1
                    if depth == 0:
                        pos = k + 1
                        break
                k += 1

    raw_type = re.sub(r"\s+", " ", rest[:pos].strip())
    return (col_name, raw_type)


def _is_plausible_col_ident(name: str) -> bool:
    clean = clean_column_name_input(name)
    if not clean or len(clean) > 128:
        return False
    low = clean.lower()
    if low in ("null", "none", "col_name", "column_name", "data_type", "comment", "maxvalue", "default"):
        return False
    return bool(_COL_IDENT_RE.match(clean))


def _is_plausible_sql_type(text: str) -> bool:
    s = str(text or "").strip().lower()
    if not s:
        return False
    return bool(
        re.match(
            r"^(?:string|varchar2?|nvarchar2?|char|nchar|character|text|clob|date|timestamp|datetime|"
            r"tinyint|smallint|int|integer|bigint|float|double|decimal|numeric|number|boolean|bool|"
            r"binary|varbinary|blob|array|map|struct|uniontype)\b",
            s,
        )
    )


def _normalize_describe_row(row: Sequence[Any]) -> Tuple[str, str, str]:
    """统一清洗 DESCRIBE [FORMATTED] 单行：兼容 1/2/3/4+ 列、Tab/多空格单列与字符串化 NULL/None."""
    raw0 = str(row[0] if len(row) > 0 and row[0] is not None else "")
    raw1 = str(row[1] if len(row) > 1 and row[1] is not None else "")
    raw2 = str(row[2] if len(row) > 2 and row[2] is not None else "")

    c0 = raw0.strip()
    c1 = raw1.strip()
    c2 = raw2.strip()

    # 兼容部分 JDBC/CLI 包装返回单列 Tab 或多空格对齐文本行
    if c0 and not c1 and not c2:
        if "\t" in raw0:
            parts = [p.strip() for p in raw0.split("\t", 2)]
            c0 = parts[0] if len(parts) > 0 else ""
            c1 = parts[1] if len(parts) > 1 else ""
            c2 = parts[2] if len(parts) > 2 else ""
        elif not c0.startswith("#") and ":" not in c0 and re.search(r"\s{2,}", c0):
            parts = re.split(r"\s{2,}", c0, maxsplit=2)
            if len(parts) >= 2 and _is_plausible_col_ident(parts[0]):
                c0 = parts[0].strip()
                c1 = parts[1].strip()
                c2 = parts[2].strip() if len(parts) > 2 else ""

    if c0.lower() in ("null", "none"):
        c0 = ""
    if c1.lower() in ("null", "none"):
        c1 = ""
    if c2.lower() in ("null", "none"):
        c2 = ""
    return (c0, c1, c2)


def parse_describe_formatted_rows(rows: Sequence[Tuple[Any, ...]]) -> Dict[str, Any]:
    """解析 Inceptor / Hive / ArgoDB `DESCRIBE FORMATTED` / `DESCRIBE` 输出结构.

    全面兼容：
    - 多版本 TDH 5/6/7/8/9、ArgoDB Holodesk、Stargate、Hive 1/2/3、Spark Thrift 缩进与列布局；
    - `# col_name` / `#col_name` / 无 `#` 表头 / `# Table Columns` / `# Column Information`；
    - `# Partition Information` / `# Single Value Partition` / `# Range Partition` / `# List Partition` / `# Subpartition`；
    - 严防 `# Not a partitioned table`、`# Partition Parameters:` 与分区实例定义行污染列清单；
    - 兼容分区键缺少类型列 (`c1=""`)、键值标签行 (`Range Partition Key: biz_dt`) 与缩进移位行 (`("", "biz_dt", "varchar(8)")`)。
    """
    regular_cols: List[ColumnMeta] = []
    hive_part_cols: List[ColumnMeta] = []
    range_part_cols: List[str] = []
    range_part_col_metas: List[ColumnMeta] = []
    list_part_cols: List[str] = []
    list_part_col_metas: List[ColumnMeta] = []
    table_type = "MANAGED_TABLE"
    table_params: Dict[str, str] = {}
    storage_info: Dict[str, str] = {}
    col_comments: Dict[str, str] = {}
    has_subpartitions = False

    reg_seen: set[str] = set()
    hive_seen: set[str] = set()
    range_seen: set[str] = set()
    list_seen: set[str] = set()
    seen_meta_footer = False

    section = "columns"
    ordinal = 0

    def _record_part_col(target_sec: str, raw_name: str, raw_type: str, comment: str = "") -> None:
        nonlocal ordinal
        cname = clean_column_name_input(raw_name)
        if not _is_plausible_col_ident(cname):
            return
        low_n = cname.lower()
        ctype = raw_type.strip()
        if comment and comment.lower() not in ("none", "null", "from deserializer"):
            col_comments.setdefault(low_n, comment)
        if target_sec == "hive_part":
            if low_n not in hive_seen:
                hive_seen.add(low_n)
                ordinal += 1
                hive_part_cols.append(ColumnMeta(name=cname, raw_type=ctype, ordinal=ordinal, is_partition_key=True))
            elif ctype:
                for ex in hive_part_cols:
                    if ex.name.lower() == low_n and not ex.raw_type:
                        ex.raw_type = ctype
                        break
        elif target_sec == "range_part":
            if low_n not in range_seen:
                range_seen.add(low_n)
                range_part_cols.append(cname)
                ordinal += 1
                range_part_col_metas.append(ColumnMeta(name=cname, raw_type=ctype, ordinal=ordinal, is_partition_key=True))
            elif ctype:
                for ex in range_part_col_metas:
                    if ex.name.lower() == low_n and not ex.raw_type:
                        ex.raw_type = ctype
                        break
        elif target_sec == "list_part":
            if low_n not in list_seen:
                list_seen.add(low_n)
                list_part_cols.append(cname)
                ordinal += 1
                list_part_col_metas.append(ColumnMeta(name=cname, raw_type=ctype, ordinal=ordinal, is_partition_key=True))
            elif ctype:
                for ex in list_part_col_metas:
                    if ex.name.lower() == low_n and not ex.raw_type:
                        ex.raw_type = ctype
                        break

    for row in rows or ():
        c0, c1, c2 = _normalize_describe_row(row)
        if not c0 and not c1 and not c2:
            continue

        # 跳过无 `#` 前缀的标准表头行 ("col_name", "data_type", "comment")
        if c0.lower() in ("col_name", "column_name") and c1.lower() in ("data_type", "type", "data type"):
            continue

        if c0.startswith("#"):
            hdr = re.sub(r"\s+", " ", c0.lstrip("#").strip().lower())
            # 1) 优先匹配明确的非列/终止段落表头（防止 # Not a partitioned table / # Partition Parameters 误入分区段）
            if any(tok in hdr for tok in ("not partitioned", "not a partitioned", "partition param", "partition stat", "partition spec")):
                section = "other"
                continue
            if any(tok in hdr for tok in ("partition name", "partition value", "partition definition", "partition list")):
                section = "part_defs"
                continue
            if "detailed" in hdr or "view information" in hdr or hdr == "view text":
                section = "detailed"
                seen_meta_footer = True
                continue
            if "storage" in hdr:
                section = "storage"
                seen_meta_footer = True
                continue
            # 2) `# col_name` / `#col_name` 保持当前列/分区段落不变
            if hdr.startswith("col_name") or hdr in ("column_name", "name", "field"):
                if section == "other" and not seen_meta_footer and not regular_cols:
                    section = "columns"
                continue
            # 3) 显式主列段落表头
            if hdr in ("columns", "table columns", "column information", "schema", "table schema", "fields"):
                section = "columns"
                continue
            # 4) Range / List / Single-Value / Hive / Subpartition 分区段落表头（优先于泛化尾注词，防含 sorted/indexed 后缀误拦截）
            if "subpartition" in hdr or "sub-partition" in hdr or "sub partition" in hdr:
                has_subpartitions = True
            if any(tok in hdr for tok in ("range partition", "range-partition", "range key", "interval partition", "partitioned by range")):
                section = "range_part"
                continue
            if any(tok in hdr for tok in ("list partition", "list-partition", "list key", "partitioned by list")):
                section = "list_part"
                continue
            if any(
                tok in hdr
                for tok in (
                    "single value partition",
                    "single-value partition",
                    "value partition",
                    "partition information",
                    "partition info",
                    "partition column",
                    "partition key",
                    "partitioned by",
                    "partitioning",
                    "multi-level partition",
                    "multilevel partition",
                    "subpartition",
                    "sub-partition",
                    "sub partition",
                )
            ):
                section = "hive_part"
                continue
            section = "other"
            continue

        if section == "columns":
            if c0 and c1 and not c0.endswith(":"):
                cname = clean_column_name_input(c0)
                if _is_plausible_col_ident(cname) and cname.lower() not in reg_seen:
                    reg_seen.add(cname.lower())
                    ordinal += 1
                    regular_cols.append(ColumnMeta(name=cname, raw_type=c1, ordinal=ordinal))
                    if c2 and c2.lower() not in ("none", "null", "from deserializer"):
                        col_comments[cname.lower()] = c2
        elif section in ("hive_part", "range_part", "list_part"):
            # 拦截混入分区段落的分区实例定义行（如 PARTITION p1 VALUES LESS THAN (...) 或 p_20260301 | VALUES LESS THAN (...)）
            if c0.upper().startswith("PARTITION ") or re.match(
                r"^(?:VALUES\s+|LESS\s+THAN\b|IN\s*\(|MAXVALUE\b|\()", c1, re.IGNORECASE
            ):
                continue
            # 兼容键值标签行，如 ("Range Partition Key:", "biz_dt", "") / ("Partition Columns:", "[biz_dt, org_cd]", "")
            if c0 and (
                c0.endswith(":")
                or re.match(
                    r"^(?:range|list|single[\s-]*value|sub)?\s*partition\s*(?:key|keys|col|cols|column|columns)\s*:?$",
                    c0,
                    re.IGNORECASE,
                )
            ):
                if c1:
                    raw_keys = [x.strip() for x in c1.strip("[]() ").split(",") if x.strip()]
                    for rk in raw_keys:
                        extracted = _extract_col_name_and_type(rk)
                        if extracted:
                            k_name, k_type = extracted
                            if not k_type and len(raw_keys) == 1 and _is_plausible_sql_type(c2):
                                k_type = c2
                            _record_part_col(section, k_name, k_type)
                continue
            # 兼容缩进移位行 ("", "biz_dt", "varchar(8)")
            if not c0 and c1:
                if _is_plausible_col_ident(c1):
                    _record_part_col(section, c1, c2 if _is_plausible_sql_type(c2) else "")
                continue
            if c0:
                if "=" in c0 or c0.startswith(("'", '"')):
                    continue
                if c1 and not _is_plausible_sql_type(c1):
                    continue
                _record_part_col(section, c0, c1, c2)
        elif section == "detailed":
            k = c0.rstrip(":").strip().lower()
            if k in ("table type", "type"):
                table_type = c1.upper() or table_type
            elif k == "table parameters":
                if c1:
                    table_params[c1.strip().lower()] = c2.strip()
            elif not c0 and c1:
                table_params[c1.strip().lower()] = c2.strip()
            elif c0 and not c0.endswith(":") and c1:
                # 兼容某些 JDBC 驱动剥离空首列后变为 (param_key, param_val) 的行布局
                table_params[k] = c1.strip()
        elif section == "storage":
            k = c0.rstrip(":").strip().lower()
            if k in ("storage desc params", "storage parameters"):
                if c1:
                    storage_info[c1.strip().lower()] = c2.strip()
            elif k:
                storage_info[k] = c1.strip()
            elif c1:
                storage_info[c1.strip().lower()] = c2.strip()

    bucket_cols: List[str] = []
    raw_bcols = str(storage_info.get("bucket columns") or "").strip().strip("[]()")
    if raw_bcols:
        for tok in raw_bcols.split(","):
            bc = tok.strip().strip("`\"' ")
            if bc:
                bucket_cols.append(bc)
    num_buckets = 0
    raw_nb = str(storage_info.get("num buckets") or "").strip()
    if raw_nb and re.match(r"^\d+$", raw_nb):
        num_buckets = int(raw_nb)

    sort_cols: List[Tuple[str, str]] = []
    raw_scols = str(storage_info.get("sort columns") or "").strip()
    if raw_scols and raw_scols not in ("[]", "()"):
        order_matches = re.findall(
            r"Order\s*\(\s*col\s*:\s*([^,\s)]+)\s*,\s*order\s*:\s*(\d+)\s*\)",
            raw_scols,
            re.IGNORECASE,
        )
        if order_matches:
            for col_raw, ord_raw in order_matches:
                sc_name = clean_column_name_input(col_raw)
                if sc_name:
                    sort_cols.append((sc_name, "ASC" if str(ord_raw) == "1" else "DESC"))
        else:
            inner_sc = raw_scols.strip("[]() ")
            for tok in inner_sc.split(","):
                seg = tok.strip()
                if not seg:
                    continue
                m_sd = re.match(r"^(`[^`]+`|\"[^\"]+\"|[A-Za-z0-9_$\u4e00-\u9fff]+)(?:\s+(ASC|DESC))?$", seg, re.IGNORECASE)
                if m_sd:
                    sc_name = clean_column_name_input(m_sd.group(1))
                    sc_dir = (m_sd.group(2) or "").upper()
                    if sc_name:
                        sort_cols.append((sc_name, sc_dir))

    return {
        "regular_cols": regular_cols,
        "hive_part_cols": hive_part_cols,
        "range_part_cols": range_part_cols,
        "range_part_col_metas": range_part_col_metas,
        "list_part_cols": list_part_cols,
        "list_part_col_metas": list_part_col_metas,
        "has_subpartitions": has_subpartitions,
        "table_type": table_type,
        "table_params": table_params,
        "storage_info": storage_info,
        "col_comments": col_comments,
        "bucket_cols": bucket_cols,
        "num_buckets": num_buckets,
        "sort_cols": sort_cols,
    }


def parse_inceptor_create_table_ddl(ddl_text: str) -> Dict[str, Any]:
    """结构化解析 Inceptor / Hive / ArgoDB `SHOW CREATE TABLE` DDL（全括号配平，全面兼容 VARCHAR(n)/TO_DATE/RANGE/LIST/SUBPARTITION）."""
    text = str(ddl_text or "").strip()
    out: Dict[str, Any] = {
        "is_view": False,
        "is_external": False,
        "is_holodesk": False,
        "is_orc_acid": False,
        "regular_cols": [],
        "partition_kind": "none",  # none | hive | range | list
        "partition_cols": [],
        "range_items": [],
        "list_items": [],
        "has_subpartitions": False,
    }
    if not text:
        return out

    low_ddl = text.lower()
    if re.match(r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:MATERIALIZED\s+)?VIEW\b", text, re.IGNORECASE):
        out["is_view"] = True
    if re.match(r"^\s*CREATE\s+EXTERNAL\s+TABLE\b", text, re.IGNORECASE):
        out["is_external"] = True
    if any(tok in low_ddl for tok in _HOLODESK_STORAGE_TOKENS):
        out["is_holodesk"] = True
    explicit_non_txn = bool(re.search(r"['\"]transactional['\"]\s*=\s*['\"]false['\"]", text, re.IGNORECASE))
    if not explicit_non_txn and (
        re.search(r"['\"]transactional['\"]\s*=\s*['\"]true['\"]", text, re.IGNORECASE)
        or re.search(r"\bCREATE\s+(?:EXTERNAL\s+)?TRANSACTIONAL\s+TABLE\b", text, re.IGNORECASE)
        or "acidoutputformat" in low_ddl
    ):
        out["is_orc_acid"] = True
    if re.search(r"\bSUBPARTITIONED\s+BY\b|\bSUBPARTITION\s+", text, re.IGNORECASE):
        out["has_subpartitions"] = True

    # 1) 提取主列定义块 CREATE ... TABLE [IF NOT EXISTS] tbl ( ... )
    m_tbl = re.search(
        r"\bCREATE\s+(?:(?:EXTERNAL|TEMPORARY|TEMP|TRANSACTIONAL|HOLODESK)\s+)*TABLE\s+"
        r"(?:IF\s+NOT\s+EXISTS\s+)?(?:`[^`]+`|\"[^\"]+\"|[A-Za-z0-9_$.]+)(?:\s*\.\s*(?:`[^`]+`|\"[^\"]+\"|[A-Za-z0-9_$]+))?\s*\(",
        text,
        re.IGNORECASE,
    )
    tail_start = 0
    if m_tbl:
        open_idx = m_tbl.end() - 1
        close_idx = _find_matching_paren(text, open_idx)
        if close_idx != -1:
            col_block = text[open_idx + 1 : close_idx]
            seen_reg: set[str] = set()
            reg_cols: List[ColumnMeta] = []
            for seg in _split_top_level_csv(col_block):
                extracted = _extract_col_name_and_type(seg)
                if not extracted:
                    continue
                cname, ctype = extracted
                if cname.lower() not in seen_reg:
                    seen_reg.add(cname.lower())
                    reg_cols.append(ColumnMeta(name=cname, raw_type=ctype, ordinal=len(reg_cols) + 1))
            out["regular_cols"] = reg_cols
            tail_start = close_idx + 1

    # 2) 提取 PARTITIONED BY [RANGE|LIST|SINGLE VALUE]? (...) 及后续分区定义块
    tail = text[tail_start:]
    m_part = re.search(r"\bPARTITIONED\s+BY\s+(?:(RANGE|LIST|SINGLE\s+VALUE|VALUE)\s*)?\(", tail, re.IGNORECASE)
    if m_part:
        explicit_kind = re.sub(r"\s+", " ", (m_part.group(1) or "").strip().lower())
        p_kind = explicit_kind if explicit_kind in ("range", "list") else "hive"
        out["partition_kind"] = p_kind

        p_open = m_part.end() - 1
        p_close = _find_matching_paren(tail, p_open)
        if p_close != -1:
            p_block = tail[p_open + 1 : p_close]
            p_cols: List[ColumnMeta] = []
            seen_p: set[str] = set()
            for seg in _split_top_level_csv(p_block):
                extracted = _extract_col_name_and_type(seg)
                if not extracted:
                    continue
                pk_name, pk_type = extracted
                if pk_name.lower() not in seen_p:
                    seen_p.add(pk_name.lower())
                    p_cols.append(
                        ColumnMeta(
                            name=pk_name,
                            raw_type=pk_type,
                            ordinal=len(out["regular_cols"]) + len(p_cols) + 1,
                            is_partition_key=True,
                        )
                    )
            out["partition_cols"] = p_cols

            # 解析紧随其后的 RANGE / LIST 分区边界块: (PARTITION p1 VALUES LESS THAN (...), ...)
            after_keys = tail[p_close + 1 :]
            if p_kind in ("range", "list"):
                m_defs_open = re.match(r"\s*\(", after_keys)
                if m_defs_open:
                    d_open = m_defs_open.end() - 1
                    d_close = _find_matching_paren(after_keys, d_open)
                    defs_block = after_keys[d_open + 1 : d_close] if d_close != -1 else after_keys[d_open + 1 :]
                else:
                    defs_block = after_keys

                if p_kind == "range":
                    items: List[PartitionRangeItem] = []
                    for pm in re.finditer(
                        r"\bPARTITION\s+(?:`([^`]+)`|\"([^\"]+)\"|([A-Za-z0-9_$]+))\s+VALUES\s+LESS\s+THAN\s*\(",
                        defs_block,
                        re.IGNORECASE,
                    ):
                        pname = clean_column_name_input(pm.group(1) or pm.group(2) or pm.group(3) or "")
                        v_open = pm.end() - 1
                        v_close = _find_matching_paren(defs_block, v_open)
                        if not pname or v_close == -1:
                            continue
                        braw = defs_block[v_open + 1 : v_close].strip()
                        is_max = braw.upper() == "MAXVALUE"
                        bdate = None if is_max else try_parse_boundary_date(braw)
                        items.append(
                            PartitionRangeItem(
                                name=pname,
                                upper_bound_raw=braw,
                                upper_bound_date=bdate,
                                is_maxvalue=is_max,
                            )
                        )
                    if items:
                        items.sort(key=lambda x: (1 if x.is_maxvalue else 0, x.upper_bound_date or datetime.date.max, x.name))
                        prev_u: Optional[datetime.date] = None
                        for it in items:
                            it.lower_bound_date = prev_u
                            if not it.is_maxvalue and it.upper_bound_date is not None:
                                prev_u = it.upper_bound_date
                    out["range_items"] = items
                elif p_kind == "list":
                    l_items: List[PartitionRangeItem] = []
                    for pm in re.finditer(
                        r"\bPARTITION\s+(?:`([^`]+)`|\"([^\"]+)\"|([A-Za-z0-9_$]+))\s+VALUES\s+(?:IN\s*)?\(",
                        defs_block,
                        re.IGNORECASE,
                    ):
                        pname = clean_column_name_input(pm.group(1) or pm.group(2) or pm.group(3) or "")
                        v_open = pm.end() - 1
                        v_close = _find_matching_paren(defs_block, v_open)
                        if not pname or v_close == -1:
                            continue
                        raw_vals = defs_block[v_open + 1 : v_close].strip()
                        val_tokens = [v.strip() for v in _split_top_level_csv(raw_vals) if v.strip()]
                        is_def = any(v.upper() == "DEFAULT" for v in val_tokens)
                        l_items.append(
                            PartitionRangeItem(
                                name=pname,
                                upper_bound_raw=raw_vals,
                                is_default=is_def,
                                list_values=val_tokens,
                            )
                        )
                    out["list_items"] = l_items

    return out


def parse_inceptor_create_table_range_partitions(ddl_text: str) -> Tuple[List[str], List[PartitionRangeItem]]:
    """从 `SHOW CREATE TABLE` 文本中解析 Range 分区键与各分区上界（兼容带括号类型如 VARCHAR(8) 与 TO_DATE 边界）."""
    parsed = parse_inceptor_create_table_ddl(ddl_text)
    if parsed["partition_kind"] != "range":
        return ([], [])
    keys = [c.name for c in parsed["partition_cols"]]
    return (keys, list(parsed["range_items"]))


def parse_inceptor_create_table_list_partitions(ddl_text: str) -> Tuple[List[str], List[PartitionRangeItem]]:
    """从 `SHOW CREATE TABLE` 文本中解析 List 分区键与各分区枚举值."""
    parsed = parse_inceptor_create_table_ddl(ddl_text)
    if parsed["partition_kind"] != "list":
        return ([], [])
    keys = [c.name for c in parsed["partition_cols"]]
    return (keys, list(parsed["list_items"]))


def parse_show_partitions_rows(rows: Sequence[Tuple[Any, ...]]) -> Dict[str, Any]:
    """解析 `SHOW PARTITIONS db.tbl` 输出中的 Hive 单/多级分区键名顺序及各键样本值（自动 URL 解码并过滤默认分区）."""
    inferred_keys: List[str] = []
    values_by_key: Dict[str, List[str]] = {}
    seen_vals_by_key: Dict[str, set[str]] = {}

    for row in rows or ():
        if not row or row[0] is None:
            continue
        spec = str(row[0]).strip()
        if not spec or "=" not in spec:
            continue
        segs = [s.strip() for s in spec.split("/") if s.strip() and "=" in s]
        if not segs:
            continue
        row_keys: List[str] = []
        for seg in segs:
            k_raw, v_raw = seg.split("=", 1)
            k = clean_column_name_input(k_raw)
            v = _url_unquote(v_raw.strip()).strip().strip("'\"")
            if not _is_plausible_col_ident(k):
                continue
            row_keys.append(k)
            if not v or v == _HIVE_DEFAULT_PARTITION or v.lower() in ("null", "none"):
                continue
            kl = k.lower()
            seen = seen_vals_by_key.setdefault(kl, set())
            if v not in seen:
                seen.add(v)
                values_by_key.setdefault(kl, []).append(v)
        if row_keys and not inferred_keys:
            inferred_keys = row_keys

    return {
        "keys": inferred_keys,
        "values_by_key": values_by_key,
    }


class InceptorDialectAdapter(DialectAdapter):
    """星环 Inceptor / ArgoDB (ORC ACID & Holodesk) 方言适配器."""

    @property
    def capabilities(self) -> DialectCapabilities:
        is_argo = self.db_type == "ARGODB"
        return DialectCapabilities(
            dialect_id="ARGODB" if is_argo else "INCEPTOR",
            display_name="星环 ArgoDB (Holodesk)" if is_argo else "星环 Inceptor (ORC ACID / ArgoDB)",
            identifier_quote="`",
            supports_transactional_ddl=False,
            supports_dml_rollback=False,
            supports_savepoint=False,
            supports_split_partition=False,
            supports_insert_overwrite=True,
            supports_acid_delete=True,
            rowcount_reliable=False,
            default_commit_mode="per_day",
            supports_session_kill=True,
            session_kill_mode="inceptor_lock_txn",
            supports_ddl_extract=True,
            supports_physical_tuning=True,
            notes="全面支持 ORC ACID 事务表、ArgoDB Holodesk CRUD 表与单/多键 Hive 及 Range 分区，自动按天落账并核验写入行数",
        )

    def probe_runtime_mode(self, session: ManagedDbSession) -> Dict[str, str]:
        self.sql_compatibility = "ARGODB" if self.db_type == "ARGODB" else "INCEPTOR"
        ver = session.probe_scalar("SELECT version()", default="")
        if ver:
            self.server_version = str(ver).strip()
        return {"sql_compatibility": self.sql_compatibility, "server_version": self.server_version}

    def get_current_schema(self, session: ManagedDbSession) -> str:
        cur = session.probe_scalar("SELECT current_database()", default="")
        if cur:
            return str(cur).strip()
        return self.default_schema or "default"

    def format_string_timestamp_select_expr(self, qcol: str, target_date: datetime.date) -> str:
        return f"CONCAT('{target_date.strftime('%Y-%m-%d')}', SUBSTR({qcol}, 11))"

    def format_random_sample_predicate(self, percent: float) -> str:
        if percent >= 100.0:
            return ""
        return f"RAND() < {format_ratio_literal(percent)}"

    def format_date_literal(self, d: datetime.date, fmt: DateFormatKind, col_raw_type: str = "") -> str:
        if fmt == DateFormatKind.YYYYMMDD:
            return f"'{d.strftime('%Y%m%d')}'"
        if fmt == DateFormatKind.YYYY_MM_DD:
            return f"'{d.strftime('%Y-%m-%d')}'"
        if fmt == DateFormatKind.YYYY_SLASH_MM_DD:
            return f"'{d.strftime('%Y/%m/%d')}'"
        if fmt == DateFormatKind.INT_YYYYMMDD:
            return d.strftime("%Y%m%d")
        if fmt == DateFormatKind.TIMESTAMP_RANGE:
            if is_string_column_type(col_raw_type):
                return f"'{d.strftime('%Y-%m-%d')} 00:00:00'"
            return f"CAST('{d.strftime('%Y-%m-%d')} 00:00:00' AS TIMESTAMP)"
        if is_string_column_type(col_raw_type):
            return f"'{d.strftime('%Y-%m-%d')}'"
        return f"CAST('{d.strftime('%Y-%m-%d')}' AS DATE)"

    def format_partition_bound_literal(self, d: datetime.date, fmt: DateFormatKind, col_raw_type: str = "") -> str:
        if fmt == DateFormatKind.YYYYMMDD:
            return f"'{d.strftime('%Y%m%d')}'"
        if fmt == DateFormatKind.YYYY_MM_DD:
            return f"'{d.strftime('%Y-%m-%d')}'"
        if fmt == DateFormatKind.YYYY_SLASH_MM_DD:
            return f"'{d.strftime('%Y/%m/%d')}'"
        if fmt == DateFormatKind.INT_YYYYMMDD:
            return d.strftime("%Y%m%d")
        if fmt == DateFormatKind.TIMESTAMP_RANGE:
            return f"'{d.strftime('%Y-%m-%d')} 00:00:00'"
        return f"'{d.strftime('%Y-%m-%d')}'"

    def format_target_date_select_expr(
        self,
        col_name: str,
        source_date: datetime.date,
        target_date: datetime.date,
        fmt: DateFormatKind,
        col_raw_type: str = "",
    ) -> str:
        if fmt == DateFormatKind.TIMESTAMP_RANGE:
            delta_days = (target_date - source_date).days
            qcol = self.quote_ident(col_name)
            if delta_days == 0:
                return qcol
            if is_string_column_type(col_raw_type):
                return self.format_string_timestamp_select_expr(qcol, target_date)
            delta_sec = delta_days * 86400
            sign = "+" if delta_sec > 0 else "-"
            return f"CAST(FROM_UNIXTIME(UNIX_TIMESTAMP({qcol}) {sign} {abs(delta_sec)}) AS TIMESTAMP)"
        return self.format_date_literal(target_date, fmt, col_raw_type)

    _PLAIN_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")

    def _safe_plain_or_quoted(self, ident: str) -> str:
        clean = str(ident or "").strip().strip("`").strip('"')
        if self._PLAIN_IDENT_RE.match(clean):
            return clean
        return self.quote_ident(clean)

    def _query_show_databases(self, session: ManagedDbSession) -> List[str]:
        rows = session.query_all("SHOW DATABASES")
        out: List[str] = []
        seen: set[str] = set()
        for r in rows or ():
            if not r or not r[0]:
                continue
            db = str(r[0]).strip()
            if db and db.lower() not in seen:
                seen.add(db.lower())
                out.append(db)
        return out

    def _query_show_tables(self, session: ManagedDbSession, db: str) -> List[str]:
        """兼容多版本 Inceptor / Hive `SHOW TABLES IN db`（优先自然标识符，失败回退反引号，严禁吞掉底层驱动异常）."""
        clean_db = str(db or "").strip().strip("`").strip('"')
        if not clean_db:
            return []
        plain = self._safe_plain_or_quoted(clean_db)
        quoted = self.quote_ident(clean_db)
        candidates = [plain] if plain == quoted else [plain, quoted]
        trows: Optional[List[Tuple[Any, ...]]] = None
        last_exc: Optional[Exception] = None
        for expr in candidates:
            try:
                trows = session.query_all(f"SHOW TABLES IN {expr}")
                break
            except (AttributeError, InterruptedError, TimeoutError, ConnectionError, OSError, EOFError):
                raise
            except Exception as exc:
                if is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                    raise
                last_exc = exc
        if trows is None:
            if last_exc is not None:
                raise last_exc
            return []

        names: List[str] = []
        seen: set[str] = set()
        db_low = clean_db.lower()
        for tr in trows:
            if not tr:
                continue
            c0 = str(tr[0] if tr[0] is not None else "").strip()
            if len(tr) >= 2 and (c0.lower() == db_low or not c0):
                tname = str(tr[1] if tr[1] is not None else "").strip()
            else:
                tname = c0
            if tname and tname.lower() not in seen:
                seen.add(tname.lower())
                names.append(tname)
        return names

    def _candidate_table_refs(self, db: str, tbl: str) -> List[str]:
        clean_db = str(db or "").strip().strip("`").strip('"')
        clean_tbl = str(tbl or "").strip().strip("`").strip('"')
        if not clean_tbl:
            return []
        plain_fq = (
            f"{self._safe_plain_or_quoted(clean_db)}.{self._safe_plain_or_quoted(clean_tbl)}"
            if clean_db
            else self._safe_plain_or_quoted(clean_tbl)
        )
        quoted_fq = self.format_fq_table(clean_db, clean_tbl)
        return [plain_fq] if plain_fq == quoted_fq else [plain_fq, quoted_fq]

    def _describe_formatted_rows(
        self,
        session: ManagedDbSession,
        db: str,
        tbl: str,
    ) -> Optional[List[Tuple[Any, ...]]]:
        """探测单表 DESCRIBE FORMATTED（自然标识符优先，失败回退反引号；表不存在返回 None，连接/驱动异常直抛）."""
        for fq in self._candidate_table_refs(db, tbl):
            try:
                rows = session.query_all(f"DESCRIBE FORMATTED {fq}")
                if rows:
                    return rows
            except (AttributeError, InterruptedError, TimeoutError, ConnectionError, OSError, EOFError):
                raise
            except Exception as exc:
                if is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                    raise
                continue
        return None

    def _describe_table_rows(
        self,
        session: ManagedDbSession,
        db: str,
        tbl: str,
    ) -> Tuple[Optional[List[Tuple[Any, ...]]], bool, str]:
        """探测单表结构：优先 DESCRIBE FORMATTED（自然标识符 -> 反引号），失败自动降级 DESCRIBE。

        返回 (rows, used_plain_describe_fallback, last_error_msg)。
        """
        candidates = self._candidate_table_refs(db, tbl)
        if not candidates:
            return (None, False, "表名为空")

        last_err = ""
        for fq in candidates:
            try:
                rows = session.query_all(f"DESCRIBE FORMATTED {fq}")
                if rows:
                    return (rows, False, "")
            except (AttributeError, InterruptedError, TimeoutError, ConnectionError, OSError, EOFError):
                raise
            except Exception as exc:
                if is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                    raise
                last_err = str(exc)
                continue

        for fq in candidates:
            try:
                rows = session.query_all(f"DESCRIBE {fq}")
                if rows:
                    return (rows, True, "")
            except (AttributeError, InterruptedError, TimeoutError, ConnectionError, OSError, EOFError):
                raise
            except Exception as exc:
                if is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                    raise
                if not last_err:
                    last_err = str(exc)
                continue

        return (None, False, last_err)

    def _show_create_table_text(
        self,
        session: ManagedDbSession,
        db: str,
        tbl: str,
        *,
        prefer_probe: bool = False,
    ) -> str:
        """执行 SHOW CREATE TABLE 并拼接完整建表 DDL（自然标识符优先，失败回退反引号）."""
        candidates = self._candidate_table_refs(db, tbl)
        for fq in candidates:
            sql = f"SHOW CREATE TABLE {fq}"
            if prefer_probe:
                try:
                    rows = session.probe_all(sql)
                    text = "\n".join(str(r[0]) for r in (rows or ()) if r and r[0] is not None).strip()
                    if text:
                        return text
                except (AttributeError, InterruptedError, TimeoutError, ConnectionError, OSError, EOFError):
                    raise
                except Exception as exc:
                    if is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                        raise
            try:
                rows = session.query_all(sql)
                text = "\n".join(str(r[0]) for r in (rows or ()) if r and r[0] is not None).strip()
                if text:
                    return text
            except (AttributeError, InterruptedError, TimeoutError, ConnectionError, OSError, EOFError):
                raise
            except Exception as exc:
                if is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                    raise
                continue
        return ""

    def _show_partitions_rows(
        self,
        session: ManagedDbSession,
        db: str,
        tbl: str,
    ) -> List[Tuple[Any, ...]]:
        """轻量探测 SHOW PARTITIONS（纯 MetaStore 元数据查询，零全表扫描，兼容 strict 模式）."""
        for fq in self._candidate_table_refs(db, tbl):
            rows = session.probe_all(f"SHOW PARTITIONS {fq}")
            if rows:
                return rows
        return []

    def _probe_select_star_columns(
        self,
        session: ManagedDbSession,
        db: str,
        tbl: str,
    ) -> Optional[List[Tuple[str, str]]]:
        """零行编译期列结构探测 `SELECT * FROM db.tbl WHERE 1=0`（覆盖普通列与全部单值/范围/列表分区列）."""
        probe_fn = getattr(session, "probe_query_columns", None)
        if not callable(probe_fn):
            return None
        for fq in self._candidate_table_refs(db, tbl):
            cols = probe_fn(f"SELECT * FROM {fq} WHERE 1=0")
            if cols is not None and len(cols) > 0:
                return cols
        return None

    def _probe_single_column_exists(
        self,
        session: ManagedDbSession,
        db: str,
        tbl: str,
        col_name: str,
    ) -> Optional[Tuple[str, str]]:
        """兜底单列存在性探测 `SELECT `col` FROM db.tbl WHERE 1=0`（防止极端驱动裁剪元数据导致误报缺失字段）."""
        clean_col = clean_column_name_input(col_name)
        if not clean_col:
            return None
        probe_fn = getattr(session, "probe_query_columns", None)
        if not callable(probe_fn):
            return None
        qcol = self.quote_ident(clean_col)
        for fq in self._candidate_table_refs(db, tbl):
            cols = probe_fn(f"SELECT {qcol} FROM {fq} WHERE 1=0")
            if cols is not None:
                if cols:
                    return (cols[0][0] or clean_col, cols[0][1] or "")
                return (clean_col, "")
        return None

    def resolve_tables(
        self,
        session: ManagedDbSession,
        *,
        selected_tables: Sequence[str],
        table_patterns: str,
        escape_underscore: bool = True,
    ) -> List[Tuple[str, str]]:
        cur_db = self.get_current_schema(session)
        rules: List[Tuple[str, str, bool]] = []
        for fq in selected_tables or ():
            s, t, _ = compile_table_rule(fq, default_schema=cur_db, escape_underscore=True)
            if t:
                rules.append((s or cur_db, t, False))
        for raw_line in re.split(r"[,，;\n]+", str(table_patterns or "")):
            tok = raw_line.strip()
            if not tok:
                continue
            s, t, is_wild = compile_table_rule(tok, default_schema=cur_db, escape_underscore=escape_underscore)
            if t:
                rules.append((s or cur_db, t, is_wild))

        if not rules:
            return []

        explicit_dbs_low = {sp.lower() for sp, _, is_wild in rules if sp and not is_wild}

        # 确定需要扫描的数据库清单（无库名通配符时仅扫描规则指明的库，避免全集群 SHOW TABLES 慢）
        need_all_dbs = any(("%" in sp or "*" in sp or (not escape_underscore and "_" in sp)) for sp, _, _ in rules)
        if need_all_dbs:
            try:
                all_dbs = self._query_show_databases(session)
            except (AttributeError, InterruptedError, TimeoutError, ConnectionError, OSError, EOFError):
                raise
            except Exception as exc:
                if is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                    raise
                all_dbs = [cur_db]
            target_dbs = [
                db
                for db in all_dbs
                if (db.lower() not in SYSTEM_SCHEMAS or db.lower() in explicit_dbs_low)
                and any(
                    pattern_matches(db, sp, escape_underscore=(True if not iw else escape_underscore))
                    for sp, _, iw in rules
                )
            ]
        else:
            target_dbs = sorted(
                {
                    sp
                    for sp, _, is_wild in rules
                    if sp and (not is_wild or sp.lower() not in SYSTEM_SCHEMAS)
                }
            )

        matched: List[Tuple[str, str]] = []
        seen: set[Tuple[str, str]] = set()
        for db in target_dbs:
            try:
                table_names = self._query_show_tables(session, db)
            except (AttributeError, InterruptedError, TimeoutError, ConnectionError, OSError, EOFError):
                raise
            except Exception as exc:
                if is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                    raise
                continue
            for tname in table_names:
                for sp, tp, is_wild in rules:
                    eff_esc = True if not is_wild else escape_underscore
                    if pattern_matches(db, sp, escape_underscore=eff_esc) and pattern_matches(
                        tname, tp, escape_underscore=eff_esc
                    ):
                        key = (db, tname)
                        if key not in seen:
                            seen.add(key)
                            matched.append(key)
                        break

        # 对精确点选/点名的表做直连 DESCRIBE / SHOW CREATE 兜底核实（防止部分集群权限限制 SHOW TABLES 列库或大小写差异）
        matched_low = {(s.lower(), t.lower()) for s, t in matched}
        for sp, tp, is_wild in rules:
            if is_wild or not sp or not tp:
                continue
            if (sp.lower(), tp.lower()) in matched_low:
                continue
            desc, _, _ = self._describe_table_rows(session, sp, tp)
            if (
                desc
                or self._show_create_table_text(session, sp, tp, prefer_probe=True)
                or self._probe_select_star_columns(session, sp, tp)
            ):
                key = (sp, tp)
                if key not in seen:
                    seen.add(key)
                    matched.append(key)
                    matched_low.add((sp.lower(), tp.lower()))

        matched.sort(key=lambda x: (x[0].lower(), x[1].lower()))
        return matched

    @staticmethod
    def _pick_better_type(cur_type: str, new_type: str) -> str:
        c = str(cur_type or "").strip()
        n = str(new_type or "").strip()
        if not n or n.lower() == "unknown":
            return c
        if not c or c.lower() == "unknown":
            return n
        # 优先保留带精度/长度声明的精确类型（如 varchar(8) 优于裸 varchar/string）
        if "(" in n and "(" not in c:
            return n
        if c.lower() == "string" and n.lower() != "string":
            return n
        return c

    def inspect_table(
        self,
        session: ManagedDbSession,
        schema_name: str,
        table_name: str,
        date_column: str,
        source_date: datetime.date,
        options: Dict[str, Any],
    ) -> TableInspectMeta:
        meta = TableInspectMeta(
            schema_name=schema_name,
            table_name=table_name,
            sql_compatibility=self.sql_compatibility or ("ARGODB" if self.db_type == "ARGODB" else "INCEPTOR"),
        )
        target_col_clean = clean_column_name_input(date_column)
        target_col_low = target_col_clean.lower()

        # Layer 1：DESCRIBE FORMATTED（自然标识符优先 -> 反引号），受限时自动降级 DESCRIBE；连接断开/超时绝不吞掉
        try:
            desc_rows, used_plain_desc, desc_err = self._describe_table_rows(session, schema_name, table_name)
        except Exception as exc:
            if isinstance(exc, InterruptedError) or is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                raise
            meta.blockers.append(f"无法探测表结构 (DESCRIBE FORMATTED 失败): {exc}")
            return meta

        parsed = (
            parse_describe_formatted_rows(desc_rows)
            if desc_rows
            else {
                "regular_cols": [],
                "hive_part_cols": [],
                "range_part_cols": [],
                "range_part_col_metas": [],
                "list_part_cols": [],
                "list_part_col_metas": [],
                "has_subpartitions": False,
                "table_type": "MANAGED_TABLE",
                "table_params": {},
                "storage_info": {},
                "col_comments": {},
                "bucket_cols": [],
                "num_buckets": 0,
                "sort_cols": [],
            }
        )

        # Layer 2：始终在字段校验之前轻探 SHOW CREATE TABLE，同步提取完整普通列、单值/Range/List 分区键及存储引擎
        ddl_text = ""
        try:
            ddl_text = self._show_create_table_text(session, schema_name, table_name, prefer_probe=True)
        except Exception as exc:
            if isinstance(exc, InterruptedError) or is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                raise
            ddl_text = ""
        ddl_parsed = parse_inceptor_create_table_ddl(ddl_text)

        # 若 Layer 1 与 Layer 2 均为空，尝试 Layer 3 零行编译期探测后再决定是否报错
        runtime_cols: Optional[List[Tuple[str, str]]] = None
        if not desc_rows and not ddl_text:
            runtime_cols = self._probe_select_star_columns(session, schema_name, table_name)
            if not runtime_cols:
                err_msg = desc_err or "表不存在或无访问权限"
                meta.blockers.append(f"无法探测表结构 (DESCRIBE FORMATTED 失败): {err_msg}")
                return meta

        table_type = str(parsed.get("table_type") or "MANAGED_TABLE").upper()
        params = dict(parsed.get("table_params") or {})
        sinfo = dict(parsed.get("storage_info") or {})

        if "VIEW" in table_type or ddl_parsed["is_view"]:
            meta.object_type = "VIEW"
            meta.blockers.append("目标对象为虚拟视图 (VIRTUAL_VIEW)，无法执行写入复制")
            return meta
        if "EXTERNAL" in table_type or ddl_parsed["is_external"]:
            meta.object_type = "EXTERNAL_TABLE"
            meta.warnings.append("目标表为外部表 (EXTERNAL_TABLE)，请确认存储目录写权限与下游共享影响")

        # 统一识别存储引擎：ArgoDB Holodesk / Stargate / ORC ACID / 普通非 ACID Hive
        joined_storage = " ".join(
            [
                str(params.get("storage_handler") or ""),
                str(sinfo.get("storage handler") or ""),
                str(sinfo.get("storage_handler") or ""),
                str(sinfo.get("inputformat") or ""),
                str(sinfo.get("outputformat") or ""),
                str(sinfo.get("serde library") or ""),
                " ".join(str(k) for k in params.keys()),
                " ".join(str(v) for v in params.values()),
            ]
        ).lower()
        is_holodesk = ddl_parsed["is_holodesk"] or any(tok in joined_storage for tok in _HOLODESK_STORAGE_TOKENS)
        txn_param = str(params.get("transactional") or "").strip().lower()
        is_orc_acid = (
            ddl_parsed["is_orc_acid"]
            or txn_param == "true"
            or (txn_param != "false" and "acidoutputformat" in joined_storage)
        )

        if is_holodesk:
            meta.storage_engine = "HOLODESK"
            meta.is_transactional = True
        elif is_orc_acid:
            meta.storage_engine = "ORC_ACID"
            meta.is_transactional = True
        elif self.db_type == "ARGODB" and "textinputformat" not in joined_storage and "parquet" not in joined_storage:
            meta.storage_engine = "HOLODESK"
            meta.is_transactional = True
        else:
            meta.storage_engine = "HIVE_NON_ACID"
            meta.is_transactional = False

        # 汇聚所有来源的列类型字典（优先保留精确类型如 varchar(8)）
        type_by_low: Dict[str, str] = {}
        for cm in (
            list(parsed["regular_cols"])
            + list(parsed["hive_part_cols"])
            + list(parsed["range_part_col_metas"])
            + list(parsed["list_part_col_metas"])
            + list(ddl_parsed["regular_cols"])
            + list(ddl_parsed["partition_cols"])
        ):
            kl = cm.name.lower()
            type_by_low[kl] = self._pick_better_type(type_by_low.get(kl, ""), cm.raw_type)

        # 判定权威分区形态（SHOW CREATE TABLE 优先于 DESCRIBE FORMATTED，防 TDH 把 Range/List 键放入 # Partition Information）
        ddl_pkind = str(ddl_parsed["partition_kind"] or "none")
        if ddl_pkind in ("range", "list", "hive"):
            part_kind = ddl_pkind
        elif parsed["range_part_cols"]:
            part_kind = "range"
        elif parsed["list_part_cols"]:
            part_kind = "list"
        elif parsed["hive_part_cols"]:
            part_kind = "hive"
        else:
            part_kind = "none"

        has_subparts = bool(ddl_parsed["has_subpartitions"] or parsed.get("has_subpartitions"))

        # 合并普通列与分区列（严格去重，并补齐缺失的列类型）
        reg_merged: List[ColumnMeta] = []
        reg_seen: set[str] = set()
        for cm in list(parsed["regular_cols"]) + list(ddl_parsed["regular_cols"]):
            kl = cm.name.lower()
            if kl not in reg_seen:
                reg_seen.add(kl)
                reg_merged.append(
                    ColumnMeta(
                        name=cm.name,
                        raw_type=type_by_low.get(kl, cm.raw_type),
                        ordinal=len(reg_merged) + 1,
                    )
                )

        # 按权威顺序合并分区键
        raw_part_sources: List[ColumnMeta] = []
        if ddl_parsed["partition_cols"]:
            raw_part_sources.extend(ddl_parsed["partition_cols"])
        if part_kind == "range":
            raw_part_sources.extend(parsed["range_part_col_metas"])
            raw_part_sources.extend(parsed["hive_part_cols"])
        elif part_kind == "list":
            raw_part_sources.extend(parsed["list_part_col_metas"])
            raw_part_sources.extend(parsed["hive_part_cols"])
        elif part_kind == "hive":
            raw_part_sources.extend(parsed["hive_part_cols"])

        part_merged: List[ColumnMeta] = []
        part_seen: set[str] = set()
        for pm in raw_part_sources:
            kl = pm.name.lower()
            if kl not in part_seen:
                part_seen.add(kl)
                part_merged.append(
                    ColumnMeta(
                        name=pm.name,
                        raw_type=type_by_low.get(kl, pm.raw_type),
                        ordinal=len(reg_merged) + len(part_merged) + 1,
                        is_partition_key=True,
                    )
                )

        # 构造去重后的 all_cols、regular_cols_final、hive_part_cols_final
        if part_kind == "hive":
            hive_part_cols_final = list(part_merged)
            hive_low = {c.name.lower() for c in hive_part_cols_final}
            regular_cols_final = [c for c in reg_merged if c.name.lower() not in hive_low]
            all_cols: List[ColumnMeta] = list(regular_cols_final) + list(hive_part_cols_final)
        elif part_kind in ("range", "list"):
            hive_part_cols_final = []
            part_low = {c.name.lower() for c in part_merged}
            all_cols = []
            seen_all: set[str] = set()
            for c in reg_merged:
                kl = c.name.lower()
                if kl not in seen_all:
                    seen_all.add(kl)
                    c.is_partition_key = kl in part_low
                    all_cols.append(c)
            for pm in part_merged:
                kl = pm.name.lower()
                if kl not in seen_all:
                    seen_all.add(kl)
                    all_cols.append(pm)
            regular_cols_final = list(all_cols)
        else:
            hive_part_cols_final = []
            regular_cols_final = list(reg_merged)
            all_cols = list(reg_merged)

        # Layer 3：若列清单为空、尚未匹配到目标日期列、或日期列缺少类型，使用零行 SELECT * WHERE 1=0 探针补全
        found_col = next((c for c in all_cols if c.name.lower() == target_col_low), None)
        discovered_via_runtime = False
        if not all_cols or found_col is None or not str(found_col.raw_type or "").strip() or found_col.raw_type.lower() == "unknown":
            if runtime_cols is None:
                runtime_cols = self._probe_select_star_columns(session, schema_name, table_name)
            if runtime_cols:
                existing_map = {c.name.lower(): c for c in all_cols}
                for r_name, r_type in runtime_cols:
                    rl = r_name.lower()
                    if rl in existing_map:
                        existing_map[rl].raw_type = self._pick_better_type(existing_map[rl].raw_type, r_type)
                    else:
                        new_cm = ColumnMeta(name=r_name, raw_type=r_type, ordinal=len(all_cols) + 1)
                        all_cols.append(new_cm)
                        regular_cols_final.append(new_cm)
                        existing_map[rl] = new_cm
                        discovered_via_runtime = True
                found_col = existing_map.get(target_col_low)

        # Layer 4：终极兜底单列存在性探针 SELECT `date_column` FROM db.tbl WHERE 1=0（杜绝任何驱动/格式差异误报缺失）
        if found_col is None and target_col_clean:
            probed_one = self._probe_single_column_exists(session, schema_name, table_name, target_col_clean)
            if probed_one is not None:
                p_name, p_type = probed_one
                new_cm = ColumnMeta(name=p_name or target_col_clean, raw_type=p_type, ordinal=len(all_cols) + 1)
                all_cols.append(new_cm)
                regular_cols_final.append(new_cm)
                found_col = new_cm
                discovered_via_runtime = True

        # 当 DESCRIBE/SHOW CREATE 缺失分区段落时，借助 SHOW PARTITIONS 零扫描还原 Hive 分区键（如权限受限降级 DESCRIBE 场景）
        cached_sp_parsed: Optional[Dict[str, Any]] = None
        if part_kind == "none" and (used_plain_desc or not ddl_text or discovered_via_runtime):
            sp_rows = self._show_partitions_rows(session, schema_name, table_name)
            if sp_rows:
                cached_sp_parsed = parse_show_partitions_rows(sp_rows)
                inferred_keys = list(cached_sp_parsed.get("keys") or [])
                if inferred_keys:
                    part_kind = "hive"
                    by_low = {c.name.lower(): c for c in all_cols}
                    hive_part_cols_final = []
                    for pk in inferred_keys:
                        pkl = pk.lower()
                        cm_hit = by_low.get(pkl)
                        if cm_hit is not None:
                            cm_hit.is_partition_key = True
                            hive_part_cols_final.append(cm_hit)
                        else:
                            cm_new = ColumnMeta(
                                name=pk,
                                raw_type=type_by_low.get(pkl, ""),
                                ordinal=len(all_cols) + 1,
                                is_partition_key=True,
                            )
                            all_cols.append(cm_new)
                            by_low[pkl] = cm_new
                            hive_part_cols_final.append(cm_new)
                    hive_low = {c.name.lower() for c in hive_part_cols_final}
                    regular_cols_final = [c for c in all_cols if c.name.lower() not in hive_low]
                    all_cols = list(regular_cols_final) + list(hive_part_cols_final)
                    found_col = next((c for c in all_cols if c.name.lower() == target_col_low), None)

        # 归并序号并挂载至 meta
        for idx_c, cm in enumerate(all_cols, start=1):
            cm.ordinal = idx_c
        meta.columns = all_cols
        meta.extra["regular_columns"] = [c.name for c in regular_cols_final]
        meta.extra["hive_part_columns"] = [c.name for c in hive_part_cols_final]
        if cached_sp_parsed is not None:
            meta.extra["_show_partitions_parsed"] = cached_sp_parsed

        meta.date_column = found_col
        if meta.date_column is None:
            if all_cols:
                preview = ", ".join(c.name for c in all_cols[:12])
                more = f" 等共 {len(all_cols)} 列" if len(all_cols) > 12 else ""
                meta.blockers.append(f"缺失日期字段 [{date_column}]（已识别列: {preview}{more}）")
            else:
                meta.blockers.append(f"缺失日期字段 [{date_column}]（未能识别到该表任何列，请核查表名或权限）")
            return meta

        # 构建精确 PartitionInfo（全覆盖 hive_single / hive_multi / range / list / subpartition）
        pinfo = PartitionInfo(has_subpartitions=has_subparts)
        if part_kind == "range":
            rkeys = [c.name for c in part_merged] or list(parsed["range_part_cols"])
            ritems = list(ddl_parsed["range_items"])
            pinfo.is_partitioned = True
            pinfo.strategy = "range"
            pinfo.partition_keys = rkeys
            pinfo.date_col_is_partition_key = len(rkeys) == 1 and rkeys[0].lower() == target_col_low
            pinfo.has_maxvalue_partition = any(it.is_maxvalue for it in ritems)
            pinfo.partitions = ritems
            rkey_lows = {k.lower() for k in rkeys}
            for cm in meta.columns:
                if cm.name.lower() in rkey_lows:
                    cm.is_partition_key = True
            meta.extra["hive_part_columns"] = []
        elif part_kind == "list":
            lkeys = [c.name for c in part_merged] or list(parsed["list_part_cols"])
            litems = list(ddl_parsed["list_items"])
            pinfo.is_partitioned = True
            pinfo.strategy = "list"
            pinfo.partition_keys = lkeys
            pinfo.date_col_is_partition_key = len(lkeys) == 1 and lkeys[0].lower() == target_col_low
            pinfo.has_default_partition = any(it.is_default for it in litems)
            pinfo.partitions = litems
            lkey_lows = {k.lower() for k in lkeys}
            for cm in meta.columns:
                if cm.name.lower() in lkey_lows:
                    cm.is_partition_key = True
            meta.extra["hive_part_columns"] = []
        elif part_kind == "hive" and hive_part_cols_final:
            pinfo.is_partitioned = True
            pinfo.partition_keys = [c.name for c in hive_part_cols_final]
            pinfo.strategy = "hive_single" if len(hive_part_cols_final) == 1 else "hive_multi"
            pinfo.date_col_is_partition_key = any(c.name.lower() == target_col_low for c in hive_part_cols_final)
            meta.extra["date_col_is_first_part_key"] = hive_part_cols_final[0].name.lower() == target_col_low
            hkey_lows = {c.name.lower() for c in hive_part_cols_final}
            for cm in meta.columns:
                if cm.name.lower() in hkey_lows:
                    cm.is_partition_key = True

        meta.partition_info = pinfo

        # 探测日期格式（分区元数据零扫描优先 + VARCHAR/STRING/CHAR 精确探针）
        override = str((options or {}).get("date_format_override") or "auto")
        fmt, src_desc, has_time = self._probe_inceptor_date_format(
            session, meta, source_date, override=override
        )
        meta.detected_date_format = fmt
        meta.format_detection_source = src_desc
        meta.has_non_midnight_time = has_time

        # 若日期列类型未知但探测出字符日期格式，补齐为 string 确保下游生成字符串字面量而非 CAST(... AS DATE/TIMESTAMP)
        if not str(meta.date_column.raw_type or "").strip() and fmt in (
            DateFormatKind.YYYYMMDD,
            DateFormatKind.YYYY_MM_DD,
            DateFormatKind.YYYY_SLASH_MM_DD,
            DateFormatKind.TIMESTAMP_RANGE,
        ):
            meta.date_column.raw_type = "string"

        # 字符列声明长度与日期格式兼容性校验（如 VARCHAR(8) 强选 YYYY-MM-DD 提示风险）
        decl_len = extract_string_type_length(meta.date_column.raw_type)
        if decl_len is not None:
            needed_len = (
                8
                if fmt == DateFormatKind.YYYYMMDD
                else (10 if fmt in (DateFormatKind.YYYY_MM_DD, DateFormatKind.YYYY_SLASH_MM_DD) else (19 if fmt == DateFormatKind.TIMESTAMP_RANGE else 0))
            )
            if needed_len > 0 and decl_len < needed_len:
                meta.warnings.append(
                    f"日期字段类型 {meta.date_column.raw_type} 长度 ({decl_len}) 小于格式 {fmt.value} 所需长度 ({needed_len})，请核对日期格式策略"
                )

        # 非 ACID 可写性检查（提前阻断无法安全清理目标日的非 ACID 非分区/非日期分区表）
        if not meta.is_transactional:
            if not pinfo.is_partitioned or not pinfo.date_col_is_partition_key:
                meta.blockers.append(
                    "非 ACID 普通 Inceptor 表且未按日期列分区，不支持 DELETE，无法安全清理目标日数据；建议转换为 ORC ACID / ArgoDB Holodesk 表或按日期列分区"
                )
            elif pinfo.strategy == "range" and not pinfo.partitions:
                meta.blockers.append(
                    "非 ACID Range 分区表未能解析到精确单日分区边界，无法安全执行截断或 DELETE"
                )
            elif pinfo.strategy == "list" and not pinfo.partitions:
                meta.blockers.append(
                    "非 ACID List 分区表未能解析到精确单日分区定义，无法安全执行截断或 DELETE"
                )
        else:
            if meta.storage_engine == "ORC_ACID":
                meta.warnings.append("ORC ACID 事务表：支持 ACID DELETE/INSERT 与分区覆写（注意集群需启用事务模式）")
            elif meta.storage_engine == "HOLODESK":
                meta.warnings.append("ArgoDB Holodesk 表：原生支持 CRUD DELETE/INSERT 与多形态分区")

        if pinfo.has_subpartitions:
            meta.warnings.append("复合/二级子分区表：将避免直接截断或盲目新增父分区，优先采用安全 DML 路径")
        if pinfo.is_partitioned and pinfo.strategy == "hive_multi" and pinfo.date_col_is_partition_key:
            meta.warnings.append(
                f"多键分区表 ({','.join(pinfo.partition_keys)})：执行时将自动启用动态分区 (hive.exec.dynamic.partition.mode=nonstrict)"
            )

        return meta

    def _probe_inceptor_date_format(
        self,
        session: ManagedDbSession,
        meta: TableInspectMeta,
        source_date: datetime.date,
        *,
        override: str = "auto",
    ) -> Tuple[DateFormatKind, str, bool]:
        """星环 Inceptor 分区感知 & VARCHAR 优先日期格式探测器.

        1. 优先尊重手工 override；
        2. 无歧义字段类型（如 VARCHAR(8)/CHAR(8)/INT/DATE/TIMESTAMP）直接返回；
        3. 若日期列为 Hive 单/多键分区键，优先通过 SHOW PARTITIONS（纯 MetaStore 零扫描，兼容 strict 模式）识别实际格式；
        4. 否则按源日精确裁剪探针 (YYYYMMDD -> YYYY-MM-DD -> YYYY/MM/DD -> TIMESTAMP_RANGE) 检测；
        5. 源日无数据时，若为 Range/List 分区键则优先从分区边界/枚举值推断格式（零扫描），最后回退跳过空串的样本行探针。
        """
        assert meta.date_column is not None
        col = meta.date_column
        ov = str(override or "auto").strip()
        if ov and ov.lower() != "auto":
            for k in DateFormatKind:
                if k.value.lower() == ov.lower():
                    return (k, "manual_override", k == DateFormatKind.TIMESTAMP_RANGE)

        inferred, ambiguous = self.infer_date_format_from_type(col.raw_type, sql_compatibility=self.sql_compatibility)
        if not ambiguous:
            return (inferred, "column_type", inferred == DateFormatKind.TIMESTAMP_RANGE)

        pinfo = meta.partition_info
        col_low = col.name.lower()

        # 1) 零成本优先：Hive 单键/多键分区键通过 SHOW PARTITIONS（纯 MetaStore 零扫描，规避 strict 模式）
        if pinfo.is_partitioned and pinfo.strategy in ("hive_single", "hive_multi") and pinfo.date_col_is_partition_key:
            sp_parsed = meta.extra.get("_show_partitions_parsed")
            if not isinstance(sp_parsed, dict):
                sp_rows = self._show_partitions_rows(session, meta.schema_name, meta.table_name)
                sp_parsed = parse_show_partitions_rows(sp_rows) if sp_rows else {"keys": [], "values_by_key": {}}
                meta.extra["_show_partitions_parsed"] = sp_parsed
            part_vals: List[str] = list((sp_parsed.get("values_by_key") or {}).get(col_low) or [])
            if part_vals:
                src_ymd = source_date.strftime("%Y%m%d")
                src_dash = source_date.strftime("%Y-%m-%d")
                src_slash = source_date.strftime("%Y/%m/%d")
                val_set = set(part_vals)
                if src_ymd in val_set:
                    return (DateFormatKind.YYYYMMDD, "show_partitions_source_probe", False)
                if src_dash in val_set:
                    return (DateFormatKind.YYYY_MM_DD, "show_partitions_source_probe", False)
                if src_slash in val_set:
                    return (DateFormatKind.YYYY_SLASH_MM_DD, "show_partitions_source_probe", False)
                for pv in part_vals:
                    if pv.startswith(f"{src_dash} ") or pv.startswith(f"{src_dash}T"):
                        return (DateFormatKind.TIMESTAMP_RANGE, "show_partitions_source_probe", True)
                # 源日分区尚不存在时，从最新已有分区值推断格式
                for pv in reversed(part_vals):
                    hit_cls = classify_date_string_sample(pv)
                    if hit_cls is not None:
                        return (hit_cls[0], "show_partitions_probe", hit_cls[1])

        # 2) 零成本优先：Range / List 分区键直接从已解析 DDL 分区边界或枚举值推断格式（零 SQL 扫描！）
        if pinfo.is_partitioned and pinfo.date_col_is_partition_key and pinfo.partitions:
            raw_tokens: List[str] = []
            if pinfo.strategy == "range":
                for pit in reversed(pinfo.partitions):
                    if not pit.is_maxvalue and pit.upper_bound_raw:
                        m_q = re.search(r"['\"]([^'\"]+)['\"]", pit.upper_bound_raw)
                        raw_tokens.append(m_q.group(1) if m_q else pit.upper_bound_raw.strip())
            elif pinfo.strategy == "list":
                for pit in reversed(pinfo.partitions):
                    for lv in pit.list_values:
                        if lv.upper() == "DEFAULT":
                            continue
                        m_q = re.search(r"['\"]([^'\"]+)['\"]", lv)
                        raw_tokens.append(m_q.group(1) if m_q else lv.strip())
            for tok in raw_tokens:
                hit_cls = classify_date_string_sample(tok)
                if hit_cls is not None:
                    return (hit_cls[0], "partition_bound_probe", hit_cls[1])

        # 3) 按源日做精确分区裁剪探针（仅当零成本元数据未确定格式时执行）
        fq = self.format_fq_table(meta.schema_name, meta.table_name)
        qcol = self.quote_ident(col.name)
        for cand in (DateFormatKind.YYYYMMDD, DateFormatKind.YYYY_MM_DD, DateFormatKind.YYYY_SLASH_MM_DD):
            lit = self.format_date_literal(source_date, cand, col.raw_type)
            hit = session.probe_one(self.format_limit_one_query(f"SELECT 1 FROM {fq} WHERE {qcol} = {lit}"))
            if hit:
                return (cand, "source_date_probe", False)

        if is_string_column_type(col.raw_type) or not str(col.raw_type or "").strip():
            nxt = source_date + datetime.timedelta(days=1)
            lo_s = f"'{source_date.strftime('%Y-%m-%d')} 00:00:00'"
            hi_s = f"'{nxt.strftime('%Y-%m-%d')} 00:00:00'"
            hit_ts = session.probe_one(
                self.format_limit_one_query(f"SELECT 1 FROM {fq} WHERE {qcol} >= {lo_s} AND {qcol} < {hi_s}")
            )
            if hit_ts:
                return (DateFormatKind.TIMESTAMP_RANGE, "source_date_ts_probe", True)

        # 4) 跳过空串抽样非空样本行推断格式
        sample_rows: Optional[List[Tuple[Any, ...]]] = None
        if is_string_column_type(col.raw_type) or not str(col.raw_type or "").strip():
            sample_rows = session.probe_all(
                f"SELECT {qcol} FROM {fq} WHERE {qcol} IS NOT NULL AND TRIM({qcol}) <> '' LIMIT 5"
            )
        if not sample_rows:
            sample_rows = session.probe_all(f"SELECT {qcol} FROM {fq} WHERE {qcol} IS NOT NULL LIMIT 5")
        for srow in sample_rows or ():
            if not srow:
                continue
            hit_cls = classify_date_string_sample(srow[0])
            if hit_cls is not None:
                return (hit_cls[0], "sample_row_probe", hit_cls[1])

        return (inferred, "type_fallback", False)

    def _build_session_prep_steps(self, options: Dict[str, Any], *, need_dynamic_partition: bool = False) -> List[DayStepAction]:
        steps: List[DayStepAction] = []
        txn_type = str((options or {}).get("inceptor_txn_type") or "").strip()
        if txn_type and re.match(r"^[a-zA-Z0-9_.-]+$", txn_type):
            steps.append(
                DayStepAction(
                    phase="PREPARE",
                    action_type="SET_SESSION",
                    sql=f"SET transaction.type={txn_type}",
                    description=f"设置 Inceptor 事务模式 transaction.type={txn_type}",
                )
            )
        if need_dynamic_partition:
            steps.append(
                DayStepAction(
                    phase="PREPARE",
                    action_type="SET_SESSION",
                    sql="SET hive.exec.dynamic.partition=true",
                    description="启用 Hive/Inceptor 动态分区写入",
                )
            )
            steps.append(
                DayStepAction(
                    phase="PREPARE",
                    action_type="SET_SESSION",
                    sql="SET hive.exec.dynamic.partition.mode=nonstrict",
                    description="启用非严格动态分区模式",
                )
            )
        return steps

    def _plan_range_cleanup(
        self,
        meta: TableInspectMeta,
        live_part: PartitionInfo,
        target_date: datetime.date,
        options: Dict[str, Any],
    ) -> Tuple[str, List[DayStepAction]]:
        assert meta.date_column is not None
        fq = self.format_fq_table(meta.schema_name, meta.table_name)
        dcol = meta.date_column
        fmt = meta.detected_date_format
        pred = self.format_date_predicate(dcol.name, target_date, fmt, dcol.raw_type)
        del_sql = f"DELETE FROM {fq} WHERE {pred}"

        allow_part = bool(options.get("allow_partition_ops", True))
        if (
            not allow_part
            or live_part.has_subpartitions
            or not live_part.date_col_is_partition_key
            or not live_part.partitions
            or any((not p.is_maxvalue and p.upper_bound_date is None) for p in live_part.partitions)
        ):
            if meta.is_transactional:
                return (
                    "DELETE",
                    [DayStepAction(phase="CLEANUP", action_type="DELETE", sql=del_sql, description="按日 DELETE")],
                )
            raise RuntimeError(f"非 ACID Range 分区表 [{fq}] 无法执行安全单日分区截断，已阻断")

        nxt = target_date + datetime.timedelta(days=1)
        found: Optional[PartitionRangeItem] = None
        for p in live_part.partitions:
            if p.is_maxvalue or (p.upper_bound_date is not None and target_date < p.upper_bound_date):
                found = p
                break

        if found is None:
            last_u = live_part.partitions[-1].upper_bound_date if live_part.partitions else None
            existing_low = {p.name.lower() for p in live_part.partitions}
            base_name = f"p_{target_date.strftime('%Y%m%d')}"
            p_name = base_name
            if p_name.lower() in existing_low:
                for idx in range(1, 1000):
                    cand = f"{base_name}_{idx}"
                    if cand.lower() not in existing_low:
                        p_name = cand
                        break
            bound_lit = self.format_partition_bound_literal(nxt, fmt, dcol.raw_type)
            live_part.partitions.append(
                PartitionRangeItem(
                    name=p_name,
                    upper_bound_raw=bound_lit,
                    lower_bound_date=last_u,
                    upper_bound_date=nxt,
                )
            )
            return (
                "ADD_PARTITION",
                [
                    DayStepAction(
                        phase="CLEANUP",
                        action_type="ADD_PARTITION",
                        sql=f"ALTER TABLE {fq} ADD PARTITION {self.quote_ident(p_name)} VALUES LESS THAN ({bound_lit})",
                        description=f"新增 Range 分区 {p_name}",
                    )
                ],
            )

        if (not found.is_maxvalue) and found.lower_bound_date == target_date and found.upper_bound_date == nxt:
            # 外部表 (EXTERNAL_TABLE) 在 Inceptor 中禁止 TRUNCATE
            if meta.object_type == "EXTERNAL_TABLE":
                if meta.is_transactional:
                    return (
                        "DELETE (外部表安全降级)",
                        [DayStepAction(phase="CLEANUP", action_type="DELETE", sql=del_sql, description="外部表不支持 TRUNCATE，安全降级 ACID DELETE")],
                    )
                raise RuntimeError(f"非 ACID 外部 Range 分区表 [{fq}] 不支持 TRUNCATE 也不支持 DELETE，已阻断")

            # 使用 Inceptor/ArgoDB 原生 TRUNCATE TABLE ... PARTITION 语法，并在事务表上挂接 ACID DELETE 兜底
            return (
                "TRUNCATE_PARTITION",
                [
                    DayStepAction(
                        phase="CLEANUP",
                        action_type="TRUNCATE_PARTITION",
                        sql=f"TRUNCATE TABLE {fq} PARTITION ({self.quote_ident(found.name)})",
                        description=f"精确单日 Range 分区 {found.name} 安全截断（若版本语法差异自动降级 ACID DELETE）",
                        use_savepoint=False,
                        fallback_sql=del_sql if meta.is_transactional else "",
                        fallback_action_type="DELETE" if meta.is_transactional else "",
                    )
                ],
            )

        if meta.is_transactional:
            return (
                "DELETE (粗粒度/MAXVALUE Range 分区)",
                [DayStepAction(phase="CLEANUP", action_type="DELETE", sql=del_sql, description="粗粒度或 MAXVALUE Range 分区安全降级 ACID DELETE")],
            )
        raise RuntimeError(f"非 ACID Range 分区表命中非单日分区 [{found.name}]，拒绝执行以避免误清空多日数据")

    def _plan_list_cleanup(
        self,
        meta: TableInspectMeta,
        live_part: PartitionInfo,
        target_date: datetime.date,
        options: Dict[str, Any],
    ) -> Tuple[str, List[DayStepAction]]:
        assert meta.date_column is not None
        fq = self.format_fq_table(meta.schema_name, meta.table_name)
        dcol = meta.date_column
        fmt = meta.detected_date_format
        pred = self.format_date_predicate(dcol.name, target_date, fmt, dcol.raw_type)
        del_sql = f"DELETE FROM {fq} WHERE {pred}"

        allow_part = bool(options.get("allow_partition_ops", True))
        if (
            not allow_part
            or live_part.has_subpartitions
            or not live_part.date_col_is_partition_key
            or not live_part.partitions
        ):
            if meta.is_transactional:
                return (
                    "DELETE",
                    [DayStepAction(phase="CLEANUP", action_type="DELETE", sql=del_sql, description="按日 DELETE")],
                )
            raise RuntimeError(f"非 ACID List 分区表 [{fq}] 无法执行安全单日分区截断，已阻断")

        found: Optional[PartitionRangeItem] = None
        for p in live_part.partitions:
            if p.is_default:
                continue
            for lv in p.list_values:
                d_val = try_parse_boundary_date(lv)
                if d_val is not None and d_val == target_date:
                    found = p
                    break
            if found is not None:
                break

        if found is None:
            if live_part.has_default_partition:
                if meta.is_transactional:
                    return (
                        "DELETE (DEFAULT List 分区)",
                        [DayStepAction(phase="CLEANUP", action_type="DELETE", sql=del_sql, description="存在 DEFAULT List 分区，安全降级 ACID DELETE")],
                    )
                raise RuntimeError(f"非 ACID List 分区表 [{fq}] 存在 DEFAULT 分区，无法安全清理目标日数据")

            existing_low = {p.name.lower() for p in live_part.partitions}
            base_name = f"p_{target_date.strftime('%Y%m%d')}"
            p_name = base_name
            if p_name.lower() in existing_low:
                for idx in range(1, 1000):
                    cand = f"{base_name}_{idx}"
                    if cand.lower() not in existing_low:
                        p_name = cand
                        break
            val_lit = self.format_partition_bound_literal(target_date, fmt, dcol.raw_type)
            live_part.partitions.append(
                PartitionRangeItem(
                    name=p_name,
                    upper_bound_raw=val_lit,
                    list_values=[val_lit],
                )
            )
            return (
                "ADD_PARTITION",
                [
                    DayStepAction(
                        phase="CLEANUP",
                        action_type="ADD_PARTITION",
                        sql=f"ALTER TABLE {fq} ADD PARTITION {self.quote_ident(p_name)} VALUES IN ({val_lit})",
                        description=f"新增 List 分区 {p_name}",
                    )
                ],
            )

        if (not found.is_default) and len(found.list_values) == 1:
            if meta.object_type == "EXTERNAL_TABLE":
                if meta.is_transactional:
                    return (
                        "DELETE (外部表安全降级)",
                        [DayStepAction(phase="CLEANUP", action_type="DELETE", sql=del_sql, description="外部表不支持 TRUNCATE，安全降级 ACID DELETE")],
                    )
                raise RuntimeError(f"非 ACID 外部 List 分区表 [{fq}] 不支持 TRUNCATE 也不支持 DELETE，已阻断")
            return (
                "TRUNCATE_PARTITION",
                [
                    DayStepAction(
                        phase="CLEANUP",
                        action_type="TRUNCATE_PARTITION",
                        sql=f"TRUNCATE TABLE {fq} PARTITION ({self.quote_ident(found.name)})",
                        description=f"精确单日 List 分区 {found.name} 安全截断（若版本语法差异自动降级 ACID DELETE）",
                        use_savepoint=False,
                        fallback_sql=del_sql if meta.is_transactional else "",
                        fallback_action_type="DELETE" if meta.is_transactional else "",
                    )
                ],
            )

        if meta.is_transactional:
            return (
                "DELETE (多值 List 分区)",
                [DayStepAction(phase="CLEANUP", action_type="DELETE", sql=del_sql, description="多值 List 分区安全降级 ACID DELETE")],
            )
        raise RuntimeError(f"非 ACID List 分区表命中多值分区 [{found.name}]，拒绝执行以避免误清空多日数据")

    def describe_table_strategy(
        self,
        meta: TableInspectMeta,
        target_dates: Sequence[datetime.date],
        options: Dict[str, Any],
    ) -> str:
        if meta.blockers:
            return "阻断（无法执行）"
        p = meta.partition_info
        eng = "ArgoDB Holodesk" if meta.storage_engine == "HOLODESK" else (
            "ORC ACID" if meta.storage_engine == "ORC_ACID" else "Hive 非事务"
        )
        write_mode = str((options or {}).get("inceptor_write_mode") or "auto").lower()

        if not p.is_partitioned:
            return f"{eng} 非分区表 (DELETE + INSERT)"
        if p.strategy == "hive_single" and p.date_col_is_partition_key:
            use_acid_single = (
                (write_mode == "acid_dml" and meta.is_transactional)
                or (meta.storage_engine == "ORC_ACID" and write_mode != "insert_overwrite")
                or bool(meta.extra.get("runtime_disallow_insert_overwrite"))
            )
            if use_acid_single:
                return f"{eng} 单键分区 (ACID DELETE + INSERT)"
            return f"{eng} 单键分区 (原子 INSERT OVERWRITE)"
        if p.strategy == "hive_multi" and p.date_col_is_partition_key:
            is_first = bool(meta.extra.get("date_col_is_first_part_key"))
            if meta.is_transactional and (write_mode != "insert_overwrite" or not is_first):
                return f"{eng} 多键分区 (ACID DELETE + 动态分区 INSERT · 清除陈旧子分区)"
            if is_first and write_mode == "insert_overwrite":
                return f"{eng} 多键分区 (静态日+动态子分区 OVERWRITE)"
            return f"{eng} 多键分区 (DROP PARTITION + 动态分区 INSERT)"
        if p.strategy == "range" and p.date_col_is_partition_key:
            sim = p.clone()
            tags: List[str] = []
            for d in target_dates[:31]:
                try:
                    t, _ = self._plan_range_cleanup(meta, sim, d, options)
                except Exception:
                    t = "BLOCKED"
                if t not in tags:
                    tags.append(t)
            return f"{eng} Range 分区 ({' / '.join(tags[:3])})"
        if p.strategy == "list" and p.date_col_is_partition_key:
            sim = p.clone()
            tags = []
            for d in target_dates[:31]:
                try:
                    t, _ = self._plan_list_cleanup(meta, sim, d, options)
                except Exception:
                    t = "BLOCKED"
                if t not in tags:
                    tags.append(t)
            return f"{eng} List 分区 ({' / '.join(tags[:3])})"
        if meta.is_transactional:
            if meta.extra.get("hive_part_columns"):
                return f"{eng} 分区表(非日期键 · ACID DELETE + 动态分区 INSERT)"
            return f"{eng} {p.strategy.upper()} 分区表(非日期单键 · ACID DELETE + INSERT)"
        return "阻断（无法执行）"

    def _build_table_insert_action(
        self,
        meta: TableInspectMeta,
        source_date: datetime.date,
        target_date: datetime.date,
        *,
        description: str,
        options: Optional[Dict[str, Any]] = None,
    ) -> DayStepAction:
        """构造 Range/List/非分区表的 INSERT 步骤（非 ACID 直出位置对齐 INSERT INTO TABLE，事务表挂接位置对齐兜底）."""
        assert meta.date_column is not None
        fq = self.format_fq_table(meta.schema_name, meta.table_name)
        dcol = meta.date_column
        fmt = meta.detected_date_format
        src_pred = self.format_date_predicate(dcol.name, source_date, fmt, dcol.raw_type)
        src_clause = self.format_source_select_clause(src_pred, options)

        cols = self.get_insertable_columns(meta)
        col_names_sql = ", ".join(self.quote_ident(c.name) for c in cols)
        select_sql = ", ".join(
            self.format_target_date_select_expr(c.name, source_date, target_date, fmt, c.raw_type)
            if c.name.lower() == dcol.name.lower()
            else self.quote_ident(c.name)
            for c in cols
        )
        pos_sql = f"INSERT INTO TABLE {fq} SELECT {select_sql} FROM {fq} {src_clause}"
        col_list_sql = f"INSERT INTO {fq} ({col_names_sql}) SELECT {select_sql} FROM {fq} {src_clause}"
        if not meta.is_transactional:
            return DayStepAction(phase="INSERT", action_type="INSERT", sql=pos_sql, description=description)
        return DayStepAction(
            phase="INSERT",
            action_type="INSERT",
            sql=col_list_sql,
            description=description,
            fallback_sql=pos_sql if len(cols) == len(meta.columns) else "",
            fallback_action_type="INSERT" if len(cols) == len(meta.columns) else "",
        )

    def build_day_steps(
        self,
        meta: TableInspectMeta,
        live_part_info: PartitionInfo,
        source_date: datetime.date,
        target_date: datetime.date,
        options: Dict[str, Any],
    ) -> List[DayStepAction]:
        assert meta.date_column is not None
        fq = self.format_fq_table(meta.schema_name, meta.table_name)
        dcol = meta.date_column
        fmt = meta.detected_date_format
        write_mode = str((options or {}).get("inceptor_write_mode") or "auto").lower()

        src_pred = self.format_date_predicate(dcol.name, source_date, fmt, dcol.raw_type)
        src_clause = self.format_source_select_clause(src_pred, options)
        tgt_pred = self.format_date_predicate(dcol.name, target_date, fmt, dcol.raw_type)
        tgt_part_lit = self.format_partition_bound_literal(target_date, fmt, dcol.raw_type)

        hive_part_names: List[str] = list(meta.extra.get("hive_part_columns") or [])
        hive_part_low = {c.lower() for c in hive_part_names}
        raw_reg: List[str] = list(meta.extra.get("regular_columns") or [c.name for c in meta.columns if not c.is_partition_key])
        reg_col_names: List[str] = [c for c in raw_reg if c.lower() not in hive_part_low] if hive_part_low else raw_reg

        # 场景 1：单键 Hive / 单值分区表且分区键即为日期列
        if live_part_info.strategy == "hive_single" and live_part_info.date_col_is_partition_key:
            if not reg_col_names:
                raise RuntimeError(f"单键分区表 [{fq}] 未解析到普通业务列，无法安全构造 PARTITION INSERT")
            select_non_part = ", ".join(self.quote_ident(c) for c in reg_col_names)
            prep = self._build_session_prep_steps(options, need_dynamic_partition=False)
            part_spec_single = f"{self.quote_ident(dcol.name)}={tgt_part_lit}"
            pre_add_steps: List[DayStepAction] = []
            if bool(meta.extra.get("runtime_stargate_precreate")):
                pre_add_steps.append(
                    DayStepAction(
                        phase="PREPARE",
                        action_type="ADD_PARTITION",
                        sql=f"ALTER TABLE {fq} ADD IF NOT EXISTS PARTITION ({part_spec_single})",
                        description=f"预建目标静态分区 ({part_spec_single})",
                        fallback_sql=f"ALTER TABLE {fq} ADD PARTITION ({part_spec_single})",
                        fallback_action_type="ADD_PARTITION",
                    )
                )
            # ORC ACID (AcidOutputFormat) 在 ACID 事务管理器下禁止 INSERT OVERWRITE (Error 10221)，默认直走 ACID DELETE + INSERT INTO
            use_acid_single = (
                (write_mode == "acid_dml" and meta.is_transactional)
                or (meta.storage_engine == "ORC_ACID" and write_mode != "insert_overwrite")
                or bool(meta.extra.get("runtime_disallow_insert_overwrite"))
            )
            if use_acid_single:
                return (
                    prep
                    + [
                        DayStepAction(
                            phase="CLEANUP",
                            action_type="DELETE",
                            sql=f"DELETE FROM {fq} WHERE {tgt_pred}",
                            description=f"ACID 删除目标分区日 {target_date.isoformat()} 数据",
                        ),
                    ]
                    + pre_add_steps
                    + [
                        DayStepAction(
                            phase="INSERT",
                            action_type="INSERT",
                            sql=(
                                f"INSERT INTO TABLE {fq} PARTITION ({part_spec_single}) "
                                f"SELECT {select_non_part} FROM {fq} {src_clause}"
                            ),
                            description=f"写入目标分区 {dcol.name}={target_date.isoformat()}",
                        ),
                    ]
                )
            return (
                prep
                + pre_add_steps
                + [
                    DayStepAction(
                        phase="OVERWRITE",
                        action_type="INSERT_OVERWRITE",
                        sql=(
                            f"INSERT OVERWRITE TABLE {fq} PARTITION ({part_spec_single}) "
                            f"SELECT {select_non_part} FROM {fq} {src_clause}"
                        ),
                        description=f"原子覆写目标单键分区 {dcol.name}={target_date.isoformat()}",
                    )
                ]
            )

        # 场景 2：多键 Hive 分区表且日期列在分区键中
        if live_part_info.strategy == "hive_multi" and live_part_info.date_col_is_partition_key:
            if not reg_col_names:
                raise RuntimeError(f"多键分区表 [{fq}] 未解析到普通业务列，无法安全构造动态分区 INSERT")
            is_first = bool(meta.extra.get("date_col_is_first_part_key"))
            prep = self._build_session_prep_steps(options, need_dynamic_partition=True)
            other_part_cols = [c for c in hive_part_names if c.lower() != dcol.name.lower()]
            select_reg = [self.quote_ident(c) for c in reg_col_names]

            # 事务表 (ORC ACID / Holodesk) 默认走 ACID DELETE + 动态分区 INSERT，彻底清除目标日下陈旧/孤儿二级子分区
            if meta.is_transactional and (write_mode != "insert_overwrite" or not is_first):
                if is_first:
                    part_spec = ", ".join(
                        [f"{self.quote_ident(dcol.name)}={tgt_part_lit}"] + [self.quote_ident(c) for c in other_part_cols]
                    )
                    select_all = ", ".join(select_reg + [self.quote_ident(c) for c in other_part_cols])
                else:
                    part_spec = ", ".join(self.quote_ident(c) for c in hive_part_names)
                    part_selects = [
                        self.format_target_date_select_expr(c, source_date, target_date, fmt, dcol.raw_type)
                        if c.lower() == dcol.name.lower()
                        else self.quote_ident(c)
                        for c in hive_part_names
                    ]
                    select_all = ", ".join(select_reg + part_selects)
                return prep + [
                    DayStepAction(
                        phase="CLEANUP",
                        action_type="DELETE",
                        sql=f"DELETE FROM {fq} WHERE {tgt_pred}",
                        description=f"ACID 删除多键分区表目标日 {target_date.isoformat()} 全部子分区数据",
                    ),
                    DayStepAction(
                        phase="INSERT",
                        action_type="INSERT",
                        sql=f"INSERT INTO TABLE {fq} PARTITION ({part_spec}) SELECT {select_all} FROM {fq} {src_clause}",
                        description=f"动态分区写入目标日 {target_date.isoformat()}",
                    ),
                ]

            # 仅当用户显式强制 insert_overwrite 且日期列为首键时走静态日+动态子分区 OVERWRITE
            if is_first and write_mode == "insert_overwrite":
                part_spec = ", ".join(
                    [f"{self.quote_ident(dcol.name)}={tgt_part_lit}"] + [self.quote_ident(c) for c in other_part_cols]
                )
                select_all = ", ".join(select_reg + [self.quote_ident(c) for c in other_part_cols])
                return prep + [
                    DayStepAction(
                        phase="OVERWRITE",
                        action_type="INSERT_OVERWRITE",
                        sql=f"INSERT OVERWRITE TABLE {fq} PARTITION ({part_spec}) SELECT {select_all} FROM {fq} {src_clause}",
                        description=f"静态日+动态子分区覆写 {target_date.isoformat()}",
                    )
                ]

            # 非事务多键分区：统一先 DROP 目标日下全部子分区（消除源日缺少某子分区值导致的脏残留），再动态分区 INSERT
            if is_first:
                part_spec = ", ".join(
                    [f"{self.quote_ident(dcol.name)}={tgt_part_lit}"] + [self.quote_ident(c) for c in other_part_cols]
                )
                select_all = ", ".join(select_reg + [self.quote_ident(c) for c in other_part_cols])
            else:
                part_spec = ", ".join(self.quote_ident(c) for c in hive_part_names)
                part_selects = [
                    self.format_target_date_select_expr(c, source_date, target_date, fmt, dcol.raw_type)
                    if c.lower() == dcol.name.lower()
                    else self.quote_ident(c)
                    for c in hive_part_names
                ]
                select_all = ", ".join(select_reg + part_selects)
            return prep + [
                DayStepAction(
                    phase="CLEANUP",
                    action_type="DROP_PARTITION",
                    sql=f"ALTER TABLE {fq} DROP IF EXISTS PARTITION ({self.quote_ident(dcol.name)}={tgt_part_lit})",
                    description=f"删除目标日 {target_date.isoformat()} 全部相关子分区防残留",
                ),
                DayStepAction(
                    phase="INSERT",
                    action_type="INSERT",
                    sql=f"INSERT INTO TABLE {fq} PARTITION ({part_spec}) SELECT {select_all} FROM {fq} {src_clause}",
                    description=f"动态分区写入目标日 {target_date.isoformat()}",
                ),
            ]

        # 场景 3：Range 分区表（ORC ACID / ArgoDB Holodesk / 非 ACID 单日 Range）
        if live_part_info.strategy == "range" and live_part_info.date_col_is_partition_key:
            prep = self._build_session_prep_steps(options, need_dynamic_partition=False)
            _, cleanup_steps = self._plan_range_cleanup(meta, live_part_info, target_date, options)
            ins_action = self._build_table_insert_action(
                meta, source_date, target_date, description=f"写入 Range 分区表目标日 {target_date.isoformat()}", options=options
            )
            return prep + cleanup_steps + [ins_action]

        # 场景 3b：List 分区表（ORC ACID / ArgoDB Holodesk / 非 ACID 单日 List）
        if live_part_info.strategy == "list" and live_part_info.date_col_is_partition_key:
            prep = self._build_session_prep_steps(options, need_dynamic_partition=False)
            _, cleanup_steps = self._plan_list_cleanup(meta, live_part_info, target_date, options)
            ins_action = self._build_table_insert_action(
                meta, source_date, target_date, description=f"写入 List 分区表目标日 {target_date.isoformat()}", options=options
            )
            return prep + cleanup_steps + [ins_action]

        # 场景 4：ORC ACID / ArgoDB Holodesk 非分区表，或按非日期列分区（Hive/Range/List）的事务表
        if not meta.is_transactional:
            raise RuntimeError("非 ACID 非日期分区 Inceptor 表不支持 DELETE，已阻断")

        if hive_part_names:
            # 表按其他列（非日期列）Hive 分区：须带动态 PARTITION (...) 子句
            prep = self._build_session_prep_steps(options, need_dynamic_partition=True)
            reg_selects = [
                self.format_target_date_select_expr(c, source_date, target_date, fmt, dcol.raw_type)
                if c.lower() == dcol.name.lower()
                else self.quote_ident(c)
                for c in reg_col_names
            ]
            part_spec = ", ".join(self.quote_ident(c) for c in hive_part_names)
            select_all = ", ".join(reg_selects + [self.quote_ident(c) for c in hive_part_names])
            return prep + [
                DayStepAction(
                    phase="CLEANUP",
                    action_type="DELETE",
                    sql=f"DELETE FROM {fq} WHERE {tgt_pred}",
                    description=f"ACID 删除目标日 {target_date.isoformat()} 数据",
                ),
                DayStepAction(
                    phase="INSERT",
                    action_type="INSERT",
                    sql=f"INSERT INTO TABLE {fq} PARTITION ({part_spec}) SELECT {select_all} FROM {fq} {src_clause}",
                    description=f"保留原分区键并写入目标日 {target_date.isoformat()}",
                ),
            ]

        # 纯非分区或非日期 Range/List 分区 ORC ACID / ArgoDB Holodesk 表
        prep = self._build_session_prep_steps(options, need_dynamic_partition=False)
        del_action = DayStepAction(
            phase="CLEANUP",
            action_type="DELETE",
            sql=f"DELETE FROM {fq} WHERE {tgt_pred}",
            description=f"按日期条件安全删除目标日 {target_date.isoformat()} 数据",
        )
        ins_action = self._build_table_insert_action(
            meta, source_date, target_date, description=f"从基准日 {source_date.isoformat()} 复制写入 {target_date.isoformat()}", options=options
        )
        return prep + [del_action, ins_action]

    def try_recover_step_error(
        self,
        session: ManagedDbSession,
        meta: TableInspectMeta,
        step: DayStepAction,
        source_date: datetime.date,
        target_date: datetime.date,
        exc: Exception,
        options: Dict[str, Any],
    ) -> Optional[Tuple[List[DayStepAction], str]]:
        """星环 Inceptor / Stargate / Holodesk 写入异常自愈：
        1. Code=20014 静态分区不存在 -> 自动 ALTER TABLE ... ADD IF NOT EXISTS PARTITION (...) 后重放；
        2. Code=20015 / stargate.dynamic.partition 未开启 -> 自动 SET stargate.dynamic.partition.enabled=true 后重放；
        3. hive.crud.dynamic.partition / Code=11335..11397 -> 自动开启并按需切换纯动态分区语句重放；
        4. Holodesk / ACID 单键分区拒绝 INSERT OVERWRITE -> 自动降级为 ACID DELETE + 预建分区 + INSERT INTO。
        """
        _ = session
        if isinstance(exc, InterruptedError) or is_transport_broken_error(exc):
            return None
        low = str(exc or "").lower()
        if not low or meta.date_column is None:
            return None

        fq = self.format_fq_table(meta.schema_name, meta.table_name)
        dcol = meta.date_column
        fmt = meta.detected_date_format

        # 0) 会话需显式开启星环事务模式 (Code=20132 / 10294 / 10297 / transaction.type)
        if (
            "20132" in low
            or "10294" in low
            or "10297" in low
            or "transaction.type" in low
        ) and step.action_type in (
            "DELETE",
            "INSERT",
            "INSERT_OVERWRITE",
            "UPDATE",
        ):
            return (
                [
                    DayStepAction(
                        phase="PREPARE",
                        action_type="SET_SESSION",
                        sql="SET transaction.type=inceptor",
                        description="自动启用星环 Inceptor 事务会话模式",
                    )
                ],
                step.sql,
            )

        # 0b) hive.mapred.mode=strict 严格模式拦截 -> 自动切换非严格模式重试
        if (
            "hive.mapred.mode" in low
            or (
                "strict" in low
                and any(
                    tok in low
                    for tok in ("mapred", "nonstrict", "without a predicate", "partition column", "order by")
                )
            )
        ) and step.action_type in ("DELETE", "INSERT", "INSERT_OVERWRITE", "UPDATE"):
            return (
                [
                    DayStepAction(
                        phase="PREPARE",
                        action_type="SET_SESSION",
                        sql="SET hive.mapred.mode=nonstrict",
                        description="自动切换 hive.mapred.mode=nonstrict 规避严格模式拦截",
                    )
                ],
                step.sql,
            )

        # 1) Stargate / Holodesk Code=20014 静态分区不存在（兼容官方拼写 partiton）
        is_nonexist_part = (
            "20014" in low
            or "stargate_nonexist_static_partition" in low
            or "nonexist_static_partition" in low
            or "non-existence partit" in low
            or "non-existent partit" in low
            or "partition does not exist" in low
            or "partition not found" in low
            or "no such partition" in low
        )
        if is_nonexist_part and step.action_type in ("INSERT", "INSERT_OVERWRITE"):
            m_part = re.search(r"\bPARTITION\s*\(", step.sql, re.IGNORECASE)
            if m_part:
                p_open = m_part.end() - 1
                p_close = _find_matching_paren(step.sql, p_open)
                if p_close != -1:
                    spec = step.sql[p_open + 1 : p_close].strip()
                    parts = [s.strip() for s in _split_top_level_csv(spec) if s.strip()]
                    if parts and all("=" in seg for seg in parts):
                        meta.extra["runtime_stargate_precreate"] = True
                        add_step = DayStepAction(
                            phase="PREPARE",
                            action_type="ADD_PARTITION",
                            sql=f"ALTER TABLE {fq} ADD IF NOT EXISTS PARTITION ({spec})",
                            description=f"Stargate/Holodesk 静态分区不存在，自动预建分区 ({spec})",
                            fallback_sql=f"ALTER TABLE {fq} ADD PARTITION ({spec})",
                            fallback_action_type="ADD_PARTITION",
                        )
                        return ([add_step], step.sql)

        # 2) Stargate 动态分区开关未启用 (Code=20015 / stargate.dynamic.partition)
        if ("stargate.dynamic.partition" in low or "20015" in low) and step.action_type in ("INSERT", "INSERT_OVERWRITE"):
            return (
                [
                    DayStepAction(
                        phase="PREPARE",
                        action_type="SET_SESSION",
                        sql="SET stargate.dynamic.partition.enabled=true",
                        description="自动启用星环 Stargate 动态分区开关",
                    )
                ],
                step.sql,
            )

        # 3) 星环 CRUD 动态分区开关未启用 (hive.crud.dynamic.partition / Code 11335..11397)
        if (
            "hive.crud.dynamic.partition" in low
            or "crud.dynamic.partition" in low
            or "crud dynamic partition" in low
            or (_CRUD_DYN_CODE_RE.search(low) and ("partition" in low or "crud" in low))
        ) and step.action_type in ("INSERT", "INSERT_OVERWRITE"):
            retry_sql = step.sql
            hive_part_names: List[str] = list(meta.extra.get("hive_part_columns") or [])
            if meta.partition_info.strategy == "hive_multi" and hive_part_names:
                hive_part_low = {c.lower() for c in hive_part_names}
                raw_reg = list(meta.extra.get("regular_columns") or [])
                reg_cols = [c for c in raw_reg if c.lower() not in hive_part_low]
                if reg_cols:
                    src_pred = self.format_date_predicate(dcol.name, source_date, fmt, dcol.raw_type)
                    src_clause = self.format_source_select_clause(src_pred, options)
                    part_spec = ", ".join(self.quote_ident(c) for c in hive_part_names)
                    part_selects = [
                        self.format_target_date_select_expr(c, source_date, target_date, fmt, dcol.raw_type)
                        if c.lower() == dcol.name.lower()
                        else self.quote_ident(c)
                        for c in hive_part_names
                    ]
                    select_all = ", ".join([self.quote_ident(c) for c in reg_cols] + part_selects)
                    ins_verb = "INSERT OVERWRITE TABLE" if step.action_type == "INSERT_OVERWRITE" else "INSERT INTO TABLE"
                    retry_sql = f"{ins_verb} {fq} PARTITION ({part_spec}) SELECT {select_all} FROM {fq} {src_clause}"
            return (
                [
                    DayStepAction(
                        phase="PREPARE",
                        action_type="SET_SESSION",
                        sql="SET hive.crud.dynamic.partition=true",
                        description="自动启用星环 CRUD 动态分区写入开关",
                    )
                ],
                retry_sql,
            )

        # 4) AcidOutputFormat (Code=10221) / Holodesk / ACID 分区表拒绝 INSERT OVERWRITE 时，自动平滑降级为 ACID DELETE + INSERT INTO
        is_overwrite_rejected = (
            "10221" in low
            or "acidoutputformat" in low
            or (
                "overwrite" in low
                and any(
                    tok in low
                    for tok in (
                        "not allowed",
                        "not support",
                        "unsupported",
                        "cannot",
                        "invalid",
                        "crud",
                        "holodesk",
                        "transactional",
                        "acid",
                    )
                )
            )
        )
        if (
            step.action_type == "INSERT_OVERWRITE"
            and is_overwrite_rejected
            and meta.partition_info.strategy in ("hive_single", "hive_multi")
            and meta.partition_info.date_col_is_partition_key
        ):
            # Error 10221 / AcidOutputFormat / Holodesk 明确证明当前表与会话处于 ACID 事务模式，记忆后多日区间后续天直接跳过 OVERWRITE
            meta.is_transactional = True
            if meta.storage_engine == "HIVE_NON_ACID" and ("10221" in low or "acidoutputformat" in low or "acid" in low):
                meta.storage_engine = "ORC_ACID"
            meta.extra["runtime_disallow_insert_overwrite"] = True
            tgt_pred = self.format_date_predicate(dcol.name, target_date, fmt, dcol.raw_type)
            retry_ins = re.sub(r"^\s*INSERT\s+OVERWRITE\b", "INSERT INTO", step.sql, count=1, flags=re.IGNORECASE)
            if retry_ins != step.sql:
                del_step = DayStepAction(
                    phase="CLEANUP",
                    action_type="DELETE",
                    sql=f"DELETE FROM {fq} WHERE {tgt_pred}",
                    description=f"表引擎不支持 PARTITION OVERWRITE (ACID/10221)，自动切换 ACID DELETE 清理 {target_date.isoformat()}",
                )
                return ([del_step], retry_ins)

        return None

    # ------------------------------------------------------------------
    # 星环 Inceptor / ArgoDB DDL 结构化提取、目标探查、安全备份与数据回插
    # ------------------------------------------------------------------

    def probe_ddl_env(self, session: ManagedDbSession) -> Dict[str, Any]:
        is_argo = self.db_type == "ARGODB"
        known_dbs: Dict[str, str] = {}
        try:
            for db in self._query_show_databases(session):
                known_dbs[db.lower()] = db
        except Exception:
            pass
        return {
            "is_dws": False,
            "is_inceptor": True,
            "is_argodb": is_argo,
            "has_tabledef_func": False,
            "has_relispartition": False,
            "has_attidentity": False,
            "has_attgenerated": False,
            "has_partkeydef": False,
            "has_jsonb": False,
            "pg_version": self.server_version,
            "pg_ver_num": 0,
            "env_name": "星环 ArgoDB (Holodesk)" if is_argo else "星环 Inceptor (TDH / Hive)",
            "known_databases": known_dbs,
        }

    def _synthesize_create_table_ddl(
        self,
        schema_name: str,
        table_name: str,
        parsed: Dict[str, Any],
    ) -> str:
        """当 SHOW CREATE TABLE 不可用时，基于 DESCRIBE FORMATTED 合成标准便携 Inceptor 建表 DDL."""
        reg_cols: List[ColumnMeta] = list(parsed.get("regular_cols") or [])
        part_cols: List[ColumnMeta] = list(parsed.get("hive_part_cols") or [])
        range_part_cols: List[str] = list(parsed.get("range_part_cols") or [])
        list_part_cols: List[str] = list(parsed.get("list_part_cols") or [])
        params: Dict[str, str] = dict(parsed.get("table_params") or {})
        sinfo: Dict[str, str] = dict(parsed.get("storage_info") or {})
        col_comments: Dict[str, str] = dict(parsed.get("col_comments") or {})
        bucket_cols: List[str] = list(parsed.get("bucket_cols") or [])
        num_buckets = int(parsed.get("num_buckets") or 0)
        sort_cols: List[Tuple[str, str]] = list(parsed.get("sort_cols") or [])
        fq = self.format_fq_table(schema_name, table_name)

        def _fmt_col(c: ColumnMeta) -> str:
            cmt = str(col_comments.get(c.name.lower()) or "").strip()
            cmt_sql = " COMMENT '" + cmt.replace("'", "''") + "'" if cmt else ""
            return f"  {self.quote_ident(c.name)} {c.raw_type or 'STRING'}{cmt_sql}"

        col_lines = [_fmt_col(c) for c in reg_cols]
        parts: List[str] = [f"CREATE TABLE {fq} (\n" + ",\n".join(col_lines) + "\n)"]
        tbl_cmt = str(params.get("comment") or "").strip()
        if tbl_cmt:
            parts.append("COMMENT '" + tbl_cmt.replace("'", "''") + "'")
        if part_cols:
            p_lines = [_fmt_col(c) for c in part_cols]
            parts.append("PARTITIONED BY (\n" + ",\n".join(p_lines) + "\n)")
        elif range_part_cols:
            q_rcols = ", ".join(self.quote_ident(c) for c in range_part_cols)
            parts.append(f"PARTITIONED BY RANGE ({q_rcols})")
        elif list_part_cols:
            q_lcols = ", ".join(self.quote_ident(c) for c in list_part_cols)
            parts.append(f"PARTITIONED BY LIST ({q_lcols})")

        sort_exprs: List[str] = []
        for item in sort_cols:
            if isinstance(item, (tuple, list)) and len(item) >= 1:
                sc_n = str(item[0]).strip()
                sc_d = str(item[1]).strip().upper() if len(item) > 1 else ""
                if sc_n:
                    sort_exprs.append(f"{self.quote_ident(sc_n)} {sc_d}".strip())
            elif isinstance(item, str) and item.strip():
                sort_exprs.append(self.quote_ident(item.strip()))

        if bucket_cols and num_buckets > 0:
            q_bcols = ", ".join(self.quote_ident(b) for b in bucket_cols)
            sort_clause = f" SORTED BY ({', '.join(sort_exprs)})" if sort_exprs else ""
            parts.append(f"CLUSTERED BY ({q_bcols}){sort_clause} INTO {num_buckets} BUCKETS")
        elif sort_exprs:
            parts.append(f"SORTED BY ({', '.join(sort_exprs)})")

        joined = " ".join(
            [
                str(params.get("storage_handler") or ""),
                str(sinfo.get("storage handler") or ""),
                str(sinfo.get("storage_handler") or ""),
                str(sinfo.get("inputformat") or ""),
                str(sinfo.get("outputformat") or ""),
                str(sinfo.get("serde library") or ""),
                " ".join(params.keys()),
            ]
        ).lower()
        is_holodesk = any(tok in joined for tok in ("holodesk", "argodb", "memstore2", "stargate", "inceptor.crud", "shiva."))
        is_orc = (not is_holodesk) and ("orc" in joined)
        if is_holodesk:
            # Holodesk 原生支持 CRUD 且由目标集群 Shiva 自动初始化表属性，严禁附加 TBLPROPERTIES ('transactional'='true')
            parts.append("STORED AS HOLODESK")
        elif is_orc:
            parts.append("STORED AS ORC")
            if str(params.get("transactional") or "").strip().lower() == "true":
                parts.append("TBLPROPERTIES ('transactional'='true')")
        elif "parquet" in joined:
            parts.append("STORED AS PARQUET")
        elif "textinputformat" in joined:
            parts.append("STORED AS TEXTFILE")
        return "\n".join(parts)

    def _describe_table_with_fallback(
        self,
        session: ManagedDbSession,
        schema_name: str,
        table_name: str,
    ) -> Tuple[Dict[str, Any], str, bool]:
        """多层容错元数据探查：DESCRIBE FORMATTED -> DESCRIBE + SHOW CREATE TABLE 联合补全（绝不吞掉断连异常）."""
        desc_rows, _, _ = self._describe_table_rows(session, schema_name, table_name)
        parsed = (
            parse_describe_formatted_rows(desc_rows)
            if desc_rows
            else {
                "regular_cols": [],
                "hive_part_cols": [],
                "range_part_cols": [],
                "range_part_col_metas": [],
                "list_part_cols": [],
                "list_part_col_metas": [],
                "has_subpartitions": False,
                "table_type": "MANAGED_TABLE",
                "table_params": {},
                "storage_info": {},
                "col_comments": {},
                "bucket_cols": [],
                "num_buckets": 0,
                "sort_cols": [],
            }
        )
        ddl_text = self._show_create_table_text(session, schema_name, table_name, prefer_probe=True)
        ddl_parsed = parse_inceptor_create_table_ddl(ddl_text) if ddl_text else None
        found = bool(desc_rows or ddl_text)

        if ddl_parsed:
            if ddl_parsed.get("is_view") and "VIEW" not in str(parsed.get("table_type") or "").upper():
                parsed["table_type"] = "VIRTUAL_VIEW"
            # 若 DESCRIBE 受限或未返回分区/列，使用 SHOW CREATE TABLE 解析结果补全
            if not parsed["regular_cols"] and ddl_parsed.get("regular_cols"):
                parsed["regular_cols"] = list(ddl_parsed["regular_cols"])
            pkind = str(ddl_parsed.get("partition_kind") or "none")
            pcols: List[ColumnMeta] = list(ddl_parsed.get("partition_cols") or [])
            if pkind == "hive" and not parsed["hive_part_cols"] and pcols:
                parsed["hive_part_cols"] = pcols
                hive_low = {c.name.lower() for c in pcols}
                parsed["regular_cols"] = [c for c in parsed["regular_cols"] if c.name.lower() not in hive_low]
            elif pkind == "range" and pcols:
                if not parsed["range_part_cols"]:
                    parsed["range_part_cols"] = [c.name for c in pcols]
                if not parsed["range_part_col_metas"]:
                    # 从 DESCRIBE 的普通列与分区列字典中补齐 SHOW CREATE TABLE 省略的 Range 分区列类型
                    desc_types = {
                        c.name.lower(): c.raw_type
                        for c in (list(parsed["regular_cols"]) + list(parsed["hive_part_cols"]))
                        if c.name and c.raw_type
                    }
                    parsed["range_part_col_metas"] = [
                        ColumnMeta(
                            name=c.name,
                            raw_type=self._pick_better_type(c.raw_type, desc_types.get(c.name.lower(), "")),
                            ordinal=c.ordinal,
                            is_partition_key=True,
                        )
                        for c in pcols
                    ]
            elif pkind == "list" and pcols:
                if not parsed["list_part_cols"]:
                    parsed["list_part_cols"] = [c.name for c in pcols]
                if not parsed["list_part_col_metas"]:
                    desc_types = {
                        c.name.lower(): c.raw_type
                        for c in (list(parsed["regular_cols"]) + list(parsed["hive_part_cols"]))
                        if c.name and c.raw_type
                    }
                    parsed["list_part_col_metas"] = [
                        ColumnMeta(
                            name=c.name,
                            raw_type=self._pick_better_type(c.raw_type, desc_types.get(c.name.lower(), "")),
                            ordinal=c.ordinal,
                            is_partition_key=True,
                        )
                        for c in pcols
                    ]

        return parsed, ddl_text, found

    def extract_table_ddl(
        self,
        session: ManagedDbSession,
        schema_name: str,
        table_name: str,
        *,
        env: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        _ = env
        act_schema = str(schema_name or self.default_schema or "default").strip()
        act_table = str(table_name or "").strip()

        parsed, ddl_text, found = self._describe_table_with_fallback(session, act_schema, act_table)
        table_type = str(parsed.get("table_type") or "MANAGED_TABLE").upper()
        if "VIEW" in table_type:
            raise ValueError(f"对象 [{act_schema}.{act_table}] 为视图而非物理表，无法提取建表 DDL")
        if ddl_text and re.match(r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:MATERIALIZED\s+)?VIEW\b", ddl_text, re.IGNORECASE):
            raise ValueError(f"对象 [{act_schema}.{act_table}] 为视图而非物理表，无法提取建表 DDL")

        if not ddl_text:
            if not found:
                raise ValueError(f"物理表 [{act_schema}.{act_table}] 不存在或无访问权限")
            ddl_text = self._synthesize_create_table_ddl(act_schema, act_table, parsed)

        ddl_parsed = parse_inceptor_create_table_ddl(ddl_text)
        reg_cols: List[ColumnMeta] = list(parsed.get("regular_cols") or [])
        hive_part_cols: List[ColumnMeta] = list(parsed.get("hive_part_cols") or [])
        range_part_cols: List[str] = list(parsed.get("range_part_cols") or [])
        range_part_metas: List[ColumnMeta] = list(parsed.get("range_part_col_metas") or [])
        list_part_cols: List[str] = list(parsed.get("list_part_cols") or [])
        list_part_metas: List[ColumnMeta] = list(parsed.get("list_part_col_metas") or [])
        params: Dict[str, str] = dict(parsed.get("table_params") or {})
        sinfo: Dict[str, str] = dict(parsed.get("storage_info") or {})

        all_col_names: List[str] = []
        seen_cols: set[str] = set()
        for c in (
            reg_cols
            + hive_part_cols
            + range_part_metas
            + list_part_metas
            + list(ddl_parsed.get("regular_cols") or [])
            + list(ddl_parsed.get("partition_cols") or [])
        ):
            if c.name and c.name.lower() not in seen_cols:
                seen_cols.add(c.name.lower())
                all_col_names.append(c.name)

        joined_storage = " ".join(
            [
                str(params.get("storage_handler") or ""),
                str(sinfo.get("storage handler") or ""),
                str(sinfo.get("storage_handler") or ""),
                str(sinfo.get("inputformat") or ""),
                str(sinfo.get("outputformat") or ""),
                str(sinfo.get("serde library") or ""),
                " ".join(params.keys()),
                ddl_text,
            ]
        ).lower()
        is_acid = str(params.get("transactional") or "").strip().lower() == "true" or bool(
            re.search(r"['\"]transactional['\"]\s*=\s*['\"]true['\"]", ddl_text, re.IGNORECASE)
        )
        if any(tok in joined_storage for tok in ("holodesk", "argodb", "memstore2", "stargate", "inceptor.crud", "shiva.")):
            storage_type = "HOLODESK"
        elif "hyperdrive" in joined_storage:
            storage_type = "HYPERDRIVE"
        elif "orc" in joined_storage:
            storage_type = "ORC ACID" if is_acid else "ORC"
        elif "parquet" in joined_storage:
            storage_type = "PARQUET"
        elif "textinputformat" in joined_storage or "stored as textfile" in joined_storage:
            storage_type = "TEXTFILE"
        else:
            storage_type = "INCEPTOR"

        has_range_part = bool(range_part_cols) or ddl_parsed.get("partition_kind") == "range" or bool(
            re.search(r"\bPARTITIONED\s+BY\s+RANGE\b", ddl_text, re.IGNORECASE)
        )
        has_list_part = (not has_range_part) and (
            bool(list_part_cols)
            or ddl_parsed.get("partition_kind") == "list"
            or bool(re.search(r"\bPARTITIONED\s+BY\s+LIST\b", ddl_text, re.IGNORECASE))
        )
        has_hive_part = (not has_range_part) and (not has_list_part) and (
            bool(hive_part_cols) or bool(re.search(r"\bPARTITIONED\s+BY\s*\(", ddl_text, re.IGNORECASE))
        )
        is_partitioned = has_range_part or has_list_part or has_hive_part
        part_type = (
            "Range分区表"
            if has_range_part
            else ("List分区表" if has_list_part else ("Hive分区表" if has_hive_part else "普通表"))
        )

        m_clust = re.search(r"\bCLUSTERED\s+BY\s*\(([^)]+)\)", ddl_text, re.IGNORECASE)
        dist_type = f"CLUSTERED({m_clust.group(1).strip()})" if m_clust else "NONE"
        comment_count = len(re.findall(r"\bCOMMENT\s+'", ddl_text, re.IGNORECASE))

        return {
            "schema_name": act_schema,
            "table_name": act_table,
            "col_count": len(all_col_names),
            "storage_type": storage_type,
            "dist_type": dist_type,
            "part_type": part_type,
            "ddl_content": ddl_text.strip().rstrip(";") + ";\n",
            "export_time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "is_partitioned": is_partitioned,
            "has_fk": False,
            "index_count": 0,
            "comment_count": comment_count,
            "columns": all_col_names,
        }

    def inspect_target_table_for_sync(
        self,
        session: ManagedDbSession,
        schema_name: str,
        table_name: str,
        *,
        env: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        req_sch = str(schema_name or self.default_schema or "default").strip()
        req_tbl = str(table_name or "").strip()

        known_dbs: Dict[str, str] = {}
        if isinstance(env, dict) and isinstance(env.get("known_databases"), dict):
            known_dbs = dict(env["known_databases"])
        if not known_dbs:
            try:
                for db in self._query_show_databases(session):
                    known_dbs[db.lower()] = db
            except (InterruptedError, TimeoutError, ConnectionError, OSError, EOFError):
                raise
            except Exception as exc:
                if is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                    raise
                known_dbs = {}

        matched_db = known_dbs.get(req_sch.lower())
        schema_exists = matched_db is not None
        act_schema = matched_db or req_sch

        # 多层容错探测（DESCRIBE FORMATTED -> DESCRIBE + SHOW CREATE TABLE）
        parsed, _, found = self._describe_table_with_fallback(session, act_schema, req_tbl)
        if not found:
            return {
                "exists": False,
                "schema_exists": schema_exists,
                "actual_schema": act_schema,
                "actual_table": req_tbl,
                "oid": None,
                "relkind": "r",
                "has_data": False,
                "columns": [],
            }

        all_cols: List[ColumnMeta] = []
        seen_c: set[str] = set()
        for c in (
            list(parsed.get("regular_cols") or [])
            + list(parsed.get("hive_part_cols") or [])
            + list(parsed.get("range_part_col_metas") or [])
            + list(parsed.get("list_part_col_metas") or [])
        ):
            if c.name and c.name.lower() not in seen_c:
                seen_c.add(c.name.lower())
                all_cols.append(c)

        plain_fq = f"{self._safe_plain_or_quoted(act_schema)}.{self._safe_plain_or_quoted(req_tbl)}"
        has_data_row = session.probe_one(f"SELECT 1 FROM {plain_fq} LIMIT 1")
        if has_data_row is None and plain_fq != self.format_fq_table(act_schema, req_tbl):
            has_data_row = session.probe_one(f"SELECT 1 FROM {self.format_fq_table(act_schema, req_tbl)} LIMIT 1")

        return {
            "exists": True,
            "schema_exists": True,
            "actual_schema": act_schema,
            "actual_table": req_tbl,
            "oid": None,
            "relkind": "r",
            "has_data": has_data_row is not None,
            "columns": [{"name": c.name, "raw_type": c.raw_type} for c in all_cols],
        }

    def ensure_schema_exists(self, session: ManagedDbSession, schema_name: str) -> Tuple[str, Optional[str]]:
        clean = str(schema_name or self.default_schema or "default").strip().strip("`").strip('"')
        if not clean:
            return ("default", None)
        try:
            for db in self._query_show_databases(session):
                if db.lower() == clean.lower():
                    return (db, None)
        except (InterruptedError, TimeoutError, ConnectionError, OSError, EOFError):
            raise
        except Exception as exc:
            if is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                raise
        sql_quoted = f"CREATE DATABASE IF NOT EXISTS {self.quote_ident(clean)}"
        sql_plain = f"CREATE DATABASE IF NOT EXISTS {self._safe_plain_or_quoted(clean)}"
        try:
            session.execute(sql_quoted)
            return (clean, sql_quoted)
        except Exception as exc:
            if isinstance(exc, InterruptedError) or is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                raise
            if sql_plain != sql_quoted:
                session.execute(sql_plain)
                return (clean, sql_plain)
            raise

    def backup_existing_table(
        self,
        session: ManagedDbSession,
        target_info: Dict[str, Any],
        bak_suffix: str,
        *,
        env: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        _ = env
        act_schema = str(target_info.get("actual_schema") or self.default_schema or "default").strip()
        act_table = str(target_info.get("actual_table") or "").strip()
        existing_low: set[str] = set()
        try:
            existing_low = {t.lower() for t in self._query_show_tables(session, act_schema)}
        except (InterruptedError, TimeoutError, ConnectionError, OSError, EOFError):
            raise
        except Exception as exc:
            if is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                raise
            existing_low = {act_table.lower()}

        bak_table = make_safe_backup_name(act_table, bak_suffix, existing_low, max_bytes=128)
        fq_orig = self.format_fq_table(act_schema, act_table)
        fq_bak = self.format_fq_table(act_schema, bak_table)
        sql_quoted = f"ALTER TABLE {fq_orig} RENAME TO {fq_bak}"
        plain_orig = f"{self._safe_plain_or_quoted(act_schema)}.{self._safe_plain_or_quoted(act_table)}"
        plain_bak = f"{self._safe_plain_or_quoted(act_schema)}.{self._safe_plain_or_quoted(bak_table)}"
        sql_plain = f"ALTER TABLE {plain_orig} RENAME TO {plain_bak}"
        try:
            session.execute(sql_quoted)
            used_sql = sql_quoted
        except Exception as exc:
            if isinstance(exc, InterruptedError) or is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                raise
            if sql_plain != sql_quoted:
                session.execute(sql_plain)
                used_sql = sql_plain
            else:
                raise
        return {
            "backup_schema": act_schema,
            "backup_table_name": bak_table,
            "executed_sqls": [used_sql],
            "renamed_sequences": [],
            "renamed_indexes": [],
            "renamed_partitions": [],
        }

    @staticmethod
    def _detect_restore_session_fix(exc: Exception) -> Optional[str]:
        """识别 Inceptor 数据回插时的会话参数缺省错误并返回对应 SET 自愈语句."""
        if isinstance(exc, InterruptedError) or is_transport_broken_error(exc):
            return None
        low = str(exc or "").lower()
        if not low:
            return None
        if "20132" in low or "10294" in low or "10297" in low or "transaction.type" in low:
            return "SET transaction.type=inceptor"
        if (
            "hive.crud.dynamic.partition" in low
            or "crud.dynamic.partition" in low
            or "crud dynamic partition" in low
            or (_CRUD_DYN_CODE_RE.search(low) and ("partition" in low or "crud" in low))
        ):
            return "SET hive.crud.dynamic.partition=true"
        if "20015" in low or "stargate.dynamic.partition" in low:
            return "SET stargate.dynamic.partition.enabled=true"
        if "hive.mapred.mode" in low or (
            "strict" in low and any(tok in low for tok in ("mapred", "nonstrict", "without a predicate", "partition column"))
        ):
            return "SET hive.mapred.mode=nonstrict"
        return None

    def _execute_restore_insert_with_recovery(
        self,
        session: ManagedDbSession,
        sql: str,
        executed_sqls: List[str],
        applied_sets: set[str],
    ) -> None:
        """执行数据回插 INSERT，支持星环 20132 / 11335..11397 / 20015 / hive.mapred.mode=strict 自动会话自愈."""
        for _ in range(5):
            try:
                session.execute(sql)
                executed_sqls.append(sql)
                return
            except Exception as exc:
                if isinstance(exc, InterruptedError) or is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                    raise
                fix_sql = self._detect_restore_session_fix(exc)
                if fix_sql and fix_sql.lower() not in applied_sets:
                    session.execute(fix_sql)
                    applied_sets.add(fix_sql.lower())
                    executed_sqls.append(fix_sql)
                    continue
                raise

    def restore_data_from_backup(
        self,
        session: ManagedDbSession,
        new_schema: str,
        new_table: str,
        bak_schema: str,
        bak_table: str,
        *,
        env: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        _ = env
        new_parsed, new_ddl, new_found = self._describe_table_with_fallback(session, new_schema, new_table)
        bak_parsed, _, bak_found = self._describe_table_with_fallback(session, bak_schema, bak_table)
        if not new_found or not bak_found:
            raise RuntimeError(f"无法定位新建表 [{new_schema}.{new_table}] 或备份表 [{bak_schema}.{bak_table}]")

        bak_map: Dict[str, Tuple[str, str]] = {}
        for c in (
            list(bak_parsed.get("regular_cols") or [])
            + list(bak_parsed.get("hive_part_cols") or [])
            + list(bak_parsed.get("range_part_col_metas") or [])
            + list(bak_parsed.get("list_part_col_metas") or [])
        ):
            if c.name and c.name.lower() not in bak_map:
                bak_map[c.name.lower()] = (c.name, c.raw_type)

        new_reg: List[ColumnMeta] = list(new_parsed.get("regular_cols") or [])
        new_hive_part: List[ColumnMeta] = list(new_parsed.get("hive_part_cols") or [])
        new_range_part: List[ColumnMeta] = list(new_parsed.get("range_part_col_metas") or []) + list(
            new_parsed.get("list_part_col_metas") or []
        )

        # 关键防坑：部分 TDH 版本会将 Range / List 分区键放在 `# Partition Information` 下，
        # 通过 SHOW CREATE TABLE 核实后，若是 RANGE/LIST 分区则绝不可误拼 Hive 动态 PARTITION(...) 语法
        is_range_or_list = bool(
            new_range_part
            or (new_ddl and re.search(r"\bPARTITIONED\s+BY\s+(?:RANGE|LIST)\b", new_ddl, re.IGNORECASE))
        )
        if is_range_or_list and new_hive_part:
            new_range_part = list(new_range_part) + list(new_hive_part)
            new_hive_part = []

        executed_sqls: List[str] = []
        applied_sets: set[str] = set()
        new_fq = self.format_fq_table(new_schema, new_table)
        bak_fq = self.format_fq_table(bak_schema, bak_table)

        if new_hive_part:
            # Hive 单/多值分区表：分区列必须在 SELECT 末尾，并开启非严格动态分区
            reg_sel: List[str] = []
            part_sel: List[str] = []
            part_names: List[str] = []
            matched_cnt = 0
            for c in new_reg:
                hit = bak_map.get(c.name.lower())
                if hit:
                    expr, _ = build_restore_column_select_expr(
                        hit[0], hit[1], c.raw_type, target_dialect=self.capabilities.dialect_id, quote_fn=self.quote_ident
                    )
                    reg_sel.append(expr)
                    matched_cnt += 1
                else:
                    reg_sel.append(f"CAST(NULL AS {c.raw_type or 'STRING'})")
            for c in new_hive_part:
                hit = bak_map.get(c.name.lower())
                if not hit:
                    raise RuntimeError(f"备份表缺少目标分区列 [{c.name}]，无法自动动态分区回插")
                expr, _ = build_restore_column_select_expr(
                    hit[0], hit[1], c.raw_type, target_dialect=self.capabilities.dialect_id, quote_fn=self.quote_ident
                )
                part_sel.append(expr)
                part_names.append(self.quote_ident(c.name))
                matched_cnt += 1

            if matched_cnt == 0:
                return {"restored_rows": 0, "common_col_count": 0, "executed_sqls": [], "resynced_sequences": [], "warnings": []}

            for prep_sql in (
                "SET hive.exec.dynamic.partition = true",
                "SET hive.exec.dynamic.partition.mode = nonstrict",
            ):
                session.probe_one(prep_sql)
                executed_sqls.append(prep_sql)
                applied_sets.add(prep_sql.lower())

            ins_sql = (
                f"INSERT INTO TABLE {new_fq} PARTITION ({', '.join(part_names)}) "
                f"SELECT {', '.join(reg_sel + part_sel)} FROM {bak_fq}"
            )
            self._execute_restore_insert_with_recovery(session, ins_sql, executed_sqls, applied_sets)
        else:
            all_new: List[ColumnMeta] = []
            seen_n: Dict[str, ColumnMeta] = {}
            for c in new_reg + new_range_part:
                if not c.name:
                    continue
                kl = c.name.lower()
                if kl not in seen_n:
                    copied = ColumnMeta(
                        name=c.name,
                        raw_type=c.raw_type,
                        ordinal=c.ordinal,
                        is_partition_key=c.is_partition_key,
                    )
                    seen_n[kl] = copied
                    all_new.append(copied)
                else:
                    seen_n[kl].raw_type = self._pick_better_type(seen_n[kl].raw_type, c.raw_type)

            ins_cols: List[str] = []
            sel_exprs: List[str] = []
            pos_exprs: List[str] = []
            for c in all_new:
                hit = bak_map.get(c.name.lower())
                if hit:
                    expr, _ = build_restore_column_select_expr(
                        hit[0], hit[1], c.raw_type, target_dialect=self.capabilities.dialect_id, quote_fn=self.quote_ident
                    )
                    ins_cols.append(self.quote_ident(c.name))
                    sel_exprs.append(expr)
                    pos_exprs.append(expr)
                else:
                    pos_exprs.append(f"CAST(NULL AS {c.raw_type or 'STRING'})")

            matched_cnt = len(ins_cols)
            if matched_cnt == 0:
                return {"restored_rows": 0, "common_col_count": 0, "executed_sqls": [], "resynced_sequences": [], "warnings": []}

            pos_sql = f"INSERT INTO TABLE {new_fq} SELECT {', '.join(pos_exprs)} FROM {bak_fq}"
            if matched_cnt == len(all_new):
                # 全列位置对齐回插：兼容所有 Inceptor/Hive 版本（包括禁止显式列清单的非 ACID 表、ORC ACID 与 Holodesk）
                self._execute_restore_insert_with_recovery(session, pos_sql, executed_sqls, applied_sets)
            else:
                # 存在新增列时优先尝试显式列清单（保留 ArgoDB/Holodesk 新增列 DEFAULT），若低版本非 ACID 表不支持则自动降级位置回插
                col_list_sql = f"INSERT INTO TABLE {new_fq} ({', '.join(ins_cols)}) SELECT {', '.join(sel_exprs)} FROM {bak_fq}"
                try:
                    self._execute_restore_insert_with_recovery(session, col_list_sql, executed_sqls, applied_sets)
                except (InterruptedError, TimeoutError, ConnectionError, OSError, EOFError):
                    raise
                except Exception as exc:
                    if is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                        raise
                    self._execute_restore_insert_with_recovery(session, pos_sql, executed_sqls, applied_sets)

        warnings_out: List[str] = []
        restored_rows = 0
        try:
            cnt_val = session.query_scalar(f"SELECT COUNT(1) FROM {new_fq}", default=0)
            restored_rows = int(cnt_val or 0)
        except BaseException as cnt_exc:
            if isinstance(cnt_exc, (KeyboardInterrupt, SystemExit, InterruptedError)):
                raise
            # INSERT 已成功提交；行数复核超时或异常不应推翻已落库的数据回插，降级记录告警并返回 -1
            restored_rows = -1
            warnings_out.append(f"数据已回插完成，但回插后行数复核超时或受限（{cnt_exc}）")

        return {
            "restored_rows": restored_rows,
            "common_col_count": matched_cnt,
            "executed_sqls": executed_sqls,
            "resynced_sequences": [],
            "warnings": warnings_out,
        }

    def list_backup_tables(
        self,
        session: ManagedDbSession,
        *,
        schema_filter: str = "",
        env: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        _ = env
        sch_flt = str(schema_filter or "").strip().strip("`").strip('"')
        dbs = [sch_flt] if sch_flt else [db for db in self._query_show_databases(session) if db.lower() not in SYSTEM_SCHEMAS]
        out: List[Dict[str, Any]] = []
        for db in dbs:
            if is_system_schema(db):
                continue
            try:
                tlist = self._query_show_tables(session, db)
            except (InterruptedError, TimeoutError, ConnectionError, OSError, EOFError):
                raise
            except Exception as exc:
                if is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                    raise
                continue
            for tbl in tlist:
                parsed = parse_ddl_sync_backup_table(tbl)
                if not parsed:
                    continue
                out.append(
                    {
                        "schema_name": db,
                        "table_name": tbl,
                        "fq_name": f"{db}.{tbl}",
                        "exists": True,
                        "base_hint": parsed["base_hint"],
                        "origin_table_hint": parsed["base_hint"],
                        "backup_time": parsed["backup_time"],
                        "size_bytes": 0,
                        "size_pretty": "-",
                        "row_count_est": -1,
                        "row_estimate": -1,
                        "is_partitioned": False,
                    }
                )
        out.sort(key=lambda x: (x["backup_time"], x["fq_name"].lower()), reverse=True)
        return out

    def drop_backup_table(
        self,
        session: ManagedDbSession,
        schema_name: str,
        table_name: str,
        *,
        cascade: bool = False,
        env: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        _ = (cascade, env)
        sch_in = str(schema_name or self.default_schema or "default").strip().strip("`").strip('"')
        tbl_in = str(table_name or "").strip().strip("`").strip('"')
        if not is_ddl_sync_backup_table(tbl_in):
            raise ValueError(f"安全护栏拦截：[{tbl_in}] 不是结构同步生成的 *_bak_YYYYMMDD_HHMMSS 备份表，禁止清理")
        if is_system_schema(sch_in):
            raise ValueError(f"安全护栏拦截：禁止清理系统库 [{sch_in}] 下的对象")

        # 优先核验目标备份表是否真实存在，确保 already_gone 语义与 PG/DWS 一致
        act_tbl = tbl_in
        checked_absent = False
        try:
            live_tables = self._query_show_tables(session, sch_in)
            matched_tbl = next((t for t in live_tables if t.lower() == tbl_in.lower()), None)
            if matched_tbl is None:
                checked_absent = True
            else:
                act_tbl = matched_tbl
        except (InterruptedError, TimeoutError, ConnectionError, OSError, EOFError):
            raise
        except Exception as exc:
            if is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                raise
            low_e = str(exc or "").lower()
            if any(tok in low_e for tok in ("database does not exist", "no such database", "not found")):
                checked_absent = True

        if checked_absent:
            return {
                "exists": False,
                "dropped": False,
                "already_gone": True,
                "schema_name": sch_in,
                "table_name": tbl_in,
                "actual_schema": sch_in,
                "actual_table": tbl_in,
                "fq_name": f"{sch_in}.{tbl_in}",
                "size_bytes": 0,
                "executed_sql": "",
                "executed_sqls": [],
                "message": "备份表已不存在（跳过）",
            }

        fq = self.format_fq_table(sch_in, act_tbl)
        drop_sql = f"DROP TABLE IF EXISTS {fq}"
        try:
            session.execute(drop_sql)
        except Exception as exc:
            if isinstance(exc, InterruptedError) or is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                raise
            low_e = str(exc or "").lower()
            if any(tok in low_e for tok in ("table not found", "does not exist", "no such table")):
                return {
                    "exists": False,
                    "dropped": False,
                    "already_gone": True,
                    "schema_name": sch_in,
                    "table_name": act_tbl,
                    "actual_schema": sch_in,
                    "actual_table": act_tbl,
                    "fq_name": f"{sch_in}.{act_tbl}",
                    "size_bytes": 0,
                    "executed_sql": "",
                    "executed_sqls": [],
                    "message": "备份表已不存在（跳过）",
                }
            raise

        return {
            "exists": True,
            "dropped": True,
            "already_gone": False,
            "schema_name": sch_in,
            "table_name": act_tbl,
            "actual_schema": sch_in,
            "actual_table": act_tbl,
            "fq_name": f"{sch_in}.{act_tbl}",
            "size_bytes": 0,
            "executed_sql": drop_sql,
            "executed_sqls": [drop_sql],
            "message": "已安全清理",
        }

    # ------------------------------------------------------------------
    # 星环 Inceptor / ArgoDB 表锁与事务/查询诊断与精准终止 (kill_lock)
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_inceptor_duration_sec(raw_ts: Any) -> int:
        if raw_ts is None:
            return 0
        s = str(raw_ts).strip()
        if not s or s.lower() in ("null", "none", "n/a", "-", "0"):
            return 0
        # 直接秒数/毫秒时间戳
        if re.match(r"^\d+(?:\.\d+)?$", s):
            val = float(s)
            if val > 1e11:  # epoch ms
                return max(0, int(time.time() - val / 1000.0))
            if val > 1e9:  # epoch sec
                return max(0, int(time.time() - val))
            return max(0, int(val))
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                dt = datetime.datetime.strptime(s[:26], fmt)
                return max(0, int((datetime.datetime.now() - dt).total_seconds()))
            except ValueError:
                continue
        return 0

    @staticmethod
    def _clean_diag_cell(val: Any) -> str:
        if val is None:
            return ""
        s = str(val).strip()
        return "" if s.lower() in ("null", "none", "n/a") else s

    @staticmethod
    def _is_inceptor_meta_sql(sql_text: str) -> bool:
        low = str(sql_text or "").strip().lower()
        if not low:
            return False
        return any(
            low.startswith(p) or p in low
            for p in ("show locks", "show transactions", "show queries", "show sessions", "abort transactions", "kill query")
        )

    def _safe_diag_query(
        self,
        session: ManagedDbSession,
        sql: str,
    ) -> Optional[Tuple[List[str], List[Tuple[Any, ...]]]]:
        """执行诊断只读查询：仅忽略不支持的 SQL 语法异常，绝不吞掉网络断连/超时/中断异常."""
        try:
            res = session.execute(sql, fetch="all")
            return (list(res.columns or []), list(res.rows or []))
        except (KeyboardInterrupt, SystemExit, InterruptedError):
            raise
        except Exception as exc:
            if is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                raise
            return None

    def _parse_show_locks_result(
        self,
        columns: Sequence[str],
        rows: Sequence[Tuple[Any, ...]],
    ) -> List[Dict[str, Any]]:
        """同时解析 DbLockManager 表格型 SHOW LOCKS 与老版 ZooKeeper `db@table\tMODE` 输出."""
        if not rows:
            return []

        col_map: Dict[str, int] = {}
        data_rows: List[Tuple[Any, ...]] = list(rows)

        def _build_col_map(hdrs: Sequence[Any]) -> Dict[str, int]:
            m: Dict[str, int] = {}
            for i, h in enumerate(hdrs):
                k = re.sub(r"[^a-z0-9]+", "_", str(h or "").strip().lower()).strip("_")
                if k:
                    m[k] = i
            return m

        if columns:
            cm = _build_col_map(columns)
            if any(k in cm for k in ("lockid", "lock_id", "database", "db", "table", "tabname", "state", "lock_state")):
                col_map = cm

        # 若首行本身是表头行（如 Thrift 客户端未暴露 columns）
        if data_rows:
            first_cells = [str(x or "").strip().lower() for x in data_rows[0]]
            if any(h in first_cells for h in ("lockid", "lock id", "transaction id", "txnid", "lock_state", "tabname")):
                col_map = _build_col_map(data_rows[0])
                data_rows = data_rows[1:]

        out: List[Dict[str, Any]] = []
        for idx_r, row in enumerate(data_rows):
            if not row:
                continue
            cells = [self._clean_diag_cell(v) for v in row]
            if not any(cells):
                continue

            # 情况 1：老版 ZooKeeper `db@table[@part]\tEXCLUSIVE` 或 2 列 `(db@table, EXCLUSIVE)`
            if not col_map and (len(cells) <= 2):
                left = cells[0]
                right = cells[1] if len(cells) > 1 else ""
                if "\t" in left and not right:
                    seg_l, seg_r = left.split("\t", 1)
                    left, right = seg_l.strip(), seg_r.strip()
                if "@" in left:
                    parts = [p.strip() for p in left.split("@") if p.strip()]
                    db_n = parts[0] if len(parts) >= 1 else ""
                    tbl_n = parts[1] if len(parts) >= 2 else ""
                    part_n = "/".join(parts[2:]) if len(parts) >= 3 else ""
                    lock_mode = right or "EXCLUSIVE"
                    fq_t = f"{db_n}.{tbl_n}" if db_n and tbl_n else (tbl_n or db_n)
                    tid = f"{fq_t}/{part_n}" if part_n else (fq_t or f"lock_{idx_r + 1}")
                    out.append(
                        {
                            "lock_id": tid,
                            "db": db_n,
                            "table": tbl_n,
                            "partition": part_n,
                            "state": "ACQUIRED",
                            "lock_mode": lock_mode,
                            "txnid": 0,
                            "user": "",
                            "host": "",
                            "query": "",
                            "duration_sec": 0,
                            "lock_source": "show_locks_zk",
                        }
                    )
                    continue

            # 情况 2：DbLockManager 表格输出（表头映射优先，回退标准 12 列位置）
            def _pick(keys: Tuple[str, ...], pos: int) -> str:
                for k in keys:
                    if k in col_map and col_map[k] < len(cells):
                        return cells[col_map[k]]
                return cells[pos] if (not col_map and pos < len(cells)) else ""

            lock_id = _pick(("lockid", "lock_id", "id"), 0)
            db_n = _pick(("database", "db", "dbname", "schema"), 1)
            tbl_n = _pick(("table", "tabname", "table_name"), 2)
            part_n = _pick(("partition", "partname", "partition_name"), 3)
            state_v = _pick(("state", "lock_state"), 4) or "ACQUIRED"
            type_v = _pick(("type", "lock_type", "mode", "lock_mode"), 5) or "EXCLUSIVE"
            txn_raw = _pick(("transaction_id", "txnid", "txn_id", "transaction"), 6)
            acq_raw = _pick(("acquired_at", "lock_time", "last_heartbeat", "started_at", "started_time"), 8)
            if not acq_raw:
                acq_raw = _pick(("last_heartbeat", "heartbeat"), 7)
            user_v = _pick(("user", "username", "usename"), 9)
            host_v = _pick(("hostname", "host", "client_addr", "client_ip"), 10)
            query_v = _pick(("agent_info", "query", "query_id", "sql"), 11)

            txnid_int = 0
            if txn_raw and txn_raw.isdigit():
                val_i = int(txn_raw)
                if val_i > 0:
                    txnid_int = val_i

            if not (db_n or tbl_n or lock_id or txnid_int):
                continue

            out.append(
                {
                    "lock_id": lock_id or f"lock_{idx_r + 1}",
                    "db": db_n,
                    "table": tbl_n,
                    "partition": part_n,
                    "state": state_v,
                    "lock_mode": type_v,
                    "txnid": txnid_int,
                    "user": user_v,
                    "host": host_v,
                    "query": query_v,
                    "duration_sec": self._parse_inceptor_duration_sec(acq_raw),
                    "lock_source": "show_locks",
                }
            )
        return out

    def _parse_show_transactions_result(
        self,
        columns: Sequence[str],
        rows: Sequence[Tuple[Any, ...]],
    ) -> List[Dict[str, Any]]:
        if not rows:
            return []
        col_map: Dict[str, int] = {}
        data_rows: List[Tuple[Any, ...]] = list(rows)

        def _build_col_map(hdrs: Sequence[Any]) -> Dict[str, int]:
            m: Dict[str, int] = {}
            for i, h in enumerate(hdrs):
                k = re.sub(r"[^a-z0-9]+", "_", str(h or "").strip().lower()).strip("_")
                if k:
                    m[k] = i
            return m

        if columns:
            cm = _build_col_map(columns)
            if any(k in cm for k in ("txnid", "transaction_id", "txn_id", "state")):
                col_map = cm

        if data_rows:
            first_cells = [str(x or "").strip().lower() for x in data_rows[0]]
            if any(h in first_cells for h in ("txnid", "transaction id", "txn_id", "started time", "last heartbeat time")):
                col_map = _build_col_map(data_rows[0])
                data_rows = data_rows[1:]

        out: List[Dict[str, Any]] = []
        for row in data_rows:
            if not row:
                continue
            cells = [self._clean_diag_cell(v) for v in row]
            if not any(cells):
                continue

            def _pick(keys: Tuple[str, ...], pos: int) -> str:
                for k in keys:
                    if k in col_map and col_map[k] < len(cells):
                        return cells[col_map[k]]
                return cells[pos] if (not col_map and pos < len(cells)) else ""

            txn_raw = _pick(("txnid", "transaction_id", "txn_id", "id"), 0)
            if not txn_raw or not txn_raw.isdigit() or int(txn_raw) <= 0:
                continue
            txnid = int(txn_raw)
            state_v = _pick(("state", "txn_state", "status"), 1) or "OPEN"
            started_raw = _pick(("started_time", "started", "start_time"), 2)
            hb_raw = _pick(("last_heartbeat_time", "last_heartbeat", "heartbeat"), 3)
            user_v = _pick(("user", "username", "usename"), 4)
            host_v = _pick(("hostname", "host", "client_addr", "client_ip"), 5)
            db_v = _pick(("database", "db", "dbname"), 6) if ("database" in col_map or "db" in col_map or len(cells) > 6) else ""
            tbl_v = _pick(("table", "tabname", "table_name"), 7) if ("table" in col_map or "tabname" in col_map or len(cells) > 7) else ""
            query_v = _pick(("query", "sql", "agent_info"), 8) if ("query" in col_map or "sql" in col_map or len(cells) > 8) else ""

            out.append(
                {
                    "txnid": txnid,
                    "state": state_v,
                    "started": started_raw,
                    "last_heartbeat": hb_raw,
                    "user": user_v,
                    "host": host_v,
                    "db": db_v,
                    "table": tbl_v,
                    "query": query_v,
                    "duration_sec": self._parse_inceptor_duration_sec(started_raw or hb_raw),
                }
            )
        return out

    def _parse_show_queries_or_sessions(
        self,
        columns: Sequence[str],
        rows: Sequence[Tuple[Any, ...]],
        *,
        is_queries: bool,
    ) -> List[Dict[str, Any]]:
        if not rows:
            return []
        col_map: Dict[str, int] = {}
        data_rows: List[Tuple[Any, ...]] = list(rows)

        def _build_col_map(hdrs: Sequence[Any]) -> Dict[str, int]:
            m: Dict[str, int] = {}
            for i, h in enumerate(hdrs):
                k = re.sub(r"[^a-z0-9]+", "_", str(h or "").strip().lower()).strip("_")
                if k:
                    m[k] = i
            return m

        if columns:
            cm = _build_col_map(columns)
            if any(k in cm for k in ("query_id", "queryid", "session_id", "sessionid", "query", "sql", "user", "username")):
                col_map = cm

        if data_rows:
            first_cells = [str(x or "").strip().lower() for x in data_rows[0]]
            if any(h in first_cells for h in ("query_id", "query id", "queryid", "session_id", "session id", "sessionid", "username")):
                col_map = _build_col_map(data_rows[0])
                data_rows = data_rows[1:]

        out: List[Dict[str, Any]] = []
        for idx_r, row in enumerate(data_rows):
            if not row:
                continue
            cells = [self._clean_diag_cell(v) for v in row]
            if not any(cells):
                continue

            def _pick(keys: Tuple[str, ...], pos: int) -> str:
                for k in keys:
                    if k in col_map and col_map[k] < len(cells):
                        return cells[col_map[k]]
                return cells[pos] if (not col_map and pos < len(cells)) else ""

            qid = _pick(("query_id", "queryid", "id"), 0) if is_queries else _pick(("query_id", "queryid"), -1)
            sid = _pick(("session_id", "sessionid", "id"), 0) if not is_queries else ""
            user_v = _pick(("user", "username", "usename"), 1)
            host_v = _pick(("hostname", "host", "client_ip", "client_addr", "ip"), 2)
            state_v = _pick(("state", "status"), 3) or "RUNNING"
            dur_raw = _pick(("duration", "elapsed_sec", "elapsed", "start_time", "started_at"), 4)
            query_v = _pick(("query", "sql", "statement", "command", "current_query"), 5 if len(cells) > 5 else 4)
            if self._is_inceptor_meta_sql(query_v):
                continue

            if is_queries and qid:
                out.append(
                    {
                        "target_id": qid,
                        "target_kind": "query",
                        "can_terminate": bool(_SAFE_QUERY_ID_RE.match(qid)),
                        "user": user_v,
                        "host": host_v,
                        "state": state_v,
                        "query": query_v,
                        "duration_sec": self._parse_inceptor_duration_sec(dur_raw),
                        "lock_source": "show_queries",
                    }
                )
            elif (not is_queries) and (qid or sid):
                eff_id = qid or sid
                eff_kind = "query" if (qid and _SAFE_QUERY_ID_RE.match(qid)) else "lock"
                out.append(
                    {
                        "target_id": eff_id,
                        "target_kind": eff_kind,
                        "can_terminate": eff_kind == "query",
                        "user": user_v,
                        "host": host_v,
                        "state": state_v,
                        "query": query_v,
                        "duration_sec": self._parse_inceptor_duration_sec(dur_raw),
                        "lock_source": "show_sessions",
                    }
                )
        return out

    def list_blocking_sessions(
        self,
        session: ManagedDbSession,
        schema_name: str = "",
        table_name: str = "",
        options: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """探测星环 Inceptor / ArgoDB 表锁、事务与活跃查询，返回标准化阻塞诊断清单."""
        _ = options
        sch = str(schema_name or "").strip().strip("`").strip('"')
        tbl = str(table_name or "").strip().strip("`").strip('"')

        # 1. 探测 SHOW LOCKS（优先表级 EXTENDED -> 表级 -> 库级 -> 全局）
        lock_sqls: List[str] = []
        if tbl:
            fq_plain = (
                f"{self._safe_plain_or_quoted(sch)}.{self._safe_plain_or_quoted(tbl)}"
                if sch
                else self._safe_plain_or_quoted(tbl)
            )
            lock_sqls.extend([f"SHOW LOCKS {fq_plain} EXTENDED", f"SHOW LOCKS {fq_plain}"])
            if sch:
                lock_sqls.append(f"SHOW LOCKS DATABASE {self._safe_plain_or_quoted(sch)}")
            lock_sqls.append("SHOW LOCKS")
        elif sch:
            lock_sqls.extend(
                [
                    f"SHOW LOCKS DATABASE {self._safe_plain_or_quoted(sch)} EXTENDED",
                    f"SHOW LOCKS DATABASE {self._safe_plain_or_quoted(sch)}",
                    "SHOW LOCKS",
                ]
            )
        else:
            lock_sqls.extend(["SHOW LOCKS EXTENDED", "SHOW LOCKS"])

        lock_entries: List[Dict[str, Any]] = []
        for lsql in lock_sqls:
            res_pair = self._safe_diag_query(session, lsql)
            if res_pair is not None:
                lock_entries = self._parse_show_locks_result(res_pair[0], res_pair[1])
                break

        # 2. 探测 SHOW TRANSACTIONS
        txn_entries: List[Dict[str, Any]] = []
        txn_pair = self._safe_diag_query(session, "SHOW TRANSACTIONS")
        if txn_pair is not None:
            txn_entries = self._parse_show_transactions_result(txn_pair[0], txn_pair[1])
        txn_by_id: Dict[int, Dict[str, Any]] = {int(t["txnid"]): t for t in txn_entries}

        # 3. 优雅探测 SHOW QUERIES / SHOW SESSIONS（部分 TDH 版本不支持时静默跳过）
        query_entries: List[Dict[str, Any]] = []
        q_pair = self._safe_diag_query(session, "SHOW QUERIES")
        if q_pair is not None:
            query_entries.extend(self._parse_show_queries_or_sessions(q_pair[0], q_pair[1], is_queries=True))
        s_pair = self._safe_diag_query(session, "SHOW SESSIONS")
        if s_pair is not None:
            query_entries.extend(self._parse_show_queries_or_sessions(s_pair[0], s_pair[1], is_queries=False))

        targets_for_match: List[Tuple[str, str, str]] = []
        if tbl:
            disp = f"{sch}.{tbl}" if sch else tbl
            targets_for_match.append((sch, tbl, disp))

        def _matches_target(db_v: str, tbl_v: str, query_v: str) -> bool:
            if not tbl and not sch:
                return True
            if tbl:
                if tbl_v and tbl_v.lower() == tbl.lower():
                    if not sch or not db_v or db_v.lower() == sch.lower():
                        return True
                if query_v and match_query_against_tables(query_v, targets_for_match):
                    return True
                return False
            # 仅按库名过滤
            if db_v and db_v.lower() == sch.lower():
                return True
            return False

        blockers: List[Dict[str, Any]] = []
        seen_keys: set[Tuple[str, str]] = set()
        used_txn_ids: set[int] = set()

        def _make_record(
            *,
            pid: int,
            target_id: str,
            target_kind: str,
            can_terminate: bool,
            db_v: str,
            tbl_v: str,
            part_v: str,
            lock_mode: str,
            state: str,
            wait_status: str,
            username: str,
            client_addr: str,
            query_text: str,
            duration_sec: int,
            lock_source: str,
        ) -> Dict[str, Any]:
            fq_t = f"{db_v}.{tbl_v}" if db_v and tbl_v else (tbl_v or db_v)
            locks_list: List[Dict[str, Any]] = []
            if tbl_v:
                locks_list.append(
                    {
                        "schema_name": db_v,
                        "table_name": tbl_v,
                        "fq_name": fq_t,
                        "partition": part_v,
                        "mode": lock_mode or "EXCLUSIVE",
                        "granted": str(wait_status or "").upper() != "WAITING",
                    }
                )
            eff_query = query_text or (f"[{lock_mode or 'LOCK'}] {fq_t}" + (f" ({part_v})" if part_v else "") if fq_t else "")
            return {
                "session_key": f"Inceptor-HS2:{target_kind}:{target_id}",
                "coorname": "Inceptor-HS2",
                "node_name": "Inceptor-HS2",
                "pid": int(pid),
                "target_id": str(target_id),
                "target_kind": str(target_kind),
                "can_terminate": bool(can_terminate),
                "datname": db_v,
                "usename": username or "-",
                "username": username or "-",
                "application_name": "Inceptor-HS2",
                "client_ip": client_addr or "cluster",
                "client_addr": client_addr or "cluster",
                "state": state or "ACTIVE",
                "lock_mode": lock_mode or "",
                "wait_status": wait_status or state or "",
                "waiting": str(wait_status or "").upper() == "WAITING",
                "query_sec": int(duration_sec),
                "xact_sec": int(duration_sec),
                "duration_sec": int(duration_sec),
                "query": eff_query,
                "query_text": eff_query,
                "short_query": make_short_query(eff_query or f"{target_kind}:{target_id}", 80),
                "locks": locks_list,
                "blocking_pids": [],
                "is_self": False,
                "is_same_db": True,
                "is_meta_query": False,
                "lock_source": lock_source,
            }

        # 聚合 SHOW LOCKS 记录（关联 SHOW TRANSACTIONS 补全事务人/主机/耗时）
        for lk in lock_entries:
            txnid = int(lk.get("txnid") or 0)
            tinfo = txn_by_id.get(txnid) if txnid > 0 else None
            db_v = lk.get("db") or (tinfo.get("db") if tinfo else "") or ""
            tbl_v = lk.get("table") or (tinfo.get("table") if tinfo else "") or ""
            query_v = lk.get("query") or (tinfo.get("query") if tinfo else "") or ""
            if not _matches_target(db_v, tbl_v, query_v):
                continue

            if txnid > 0:
                target_kind = "txn"
                target_id = str(txnid)
                pid_val = txnid
                can_term = True
                used_txn_ids.add(txnid)
            else:
                target_kind = "lock"
                fq_l = f"{db_v}.{tbl_v}" if db_v and tbl_v else (tbl_v or db_v)
                target_id = str(lk.get("lock_id") or fq_l or "lock")
                pid_val = 0
                can_term = False

            dedup_key = (target_kind, target_id)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

            user_v = lk.get("user") or (tinfo.get("user") if tinfo else "") or ""
            host_v = lk.get("host") or (tinfo.get("host") if tinfo else "") or ""
            dur_v = max(int(lk.get("duration_sec") or 0), int(tinfo.get("duration_sec") or 0) if tinfo else 0)
            wait_st = str(lk.get("state") or "ACQUIRED")
            st_val = str((tinfo.get("state") if tinfo else "") or wait_st)

            blockers.append(
                _make_record(
                    pid=pid_val,
                    target_id=target_id,
                    target_kind=target_kind,
                    can_terminate=can_term,
                    db_v=db_v,
                    tbl_v=tbl_v,
                    part_v=str(lk.get("partition") or ""),
                    lock_mode=str(lk.get("lock_mode") or ""),
                    state=st_val,
                    wait_status=wait_st,
                    username=user_v,
                    client_addr=host_v,
                    query_text=query_v,
                    duration_sec=dur_v,
                    lock_source=str(lk.get("lock_source") or "show_locks"),
                )
            )

        # 补充未在 SHOW LOCKS 中出现但命中筛选条件的事务
        for tx in txn_entries:
            txnid = int(tx["txnid"])
            if txnid in used_txn_ids:
                continue
            db_v = str(tx.get("db") or "")
            tbl_v = str(tx.get("table") or "")
            query_v = str(tx.get("query") or "")
            if not _matches_target(db_v, tbl_v, query_v):
                continue
            dedup_key = ("txn", str(txnid))
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            blockers.append(
                _make_record(
                    pid=txnid,
                    target_id=str(txnid),
                    target_kind="txn",
                    can_terminate=True,
                    db_v=db_v,
                    tbl_v=tbl_v,
                    part_v="",
                    lock_mode="TXN",
                    state=str(tx.get("state") or "OPEN"),
                    wait_status=str(tx.get("state") or "OPEN"),
                    username=str(tx.get("user") or ""),
                    client_addr=str(tx.get("host") or ""),
                    query_text=query_v or f"TRANSACTION {txnid} ({tx.get('state') or 'OPEN'})",
                    duration_sec=int(tx.get("duration_sec") or 0),
                    lock_source="show_transactions",
                )
            )

        # 补充 SHOW QUERIES / SHOW SESSIONS 中命中的活跃查询
        for qe in query_entries:
            q_txt = str(qe.get("query") or "")
            if not _matches_target("", "", q_txt):
                continue
            tk = str(qe.get("target_kind") or "query")
            tid = str(qe.get("target_id") or "")
            if not tid:
                continue
            dedup_key = (tk, tid)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            blockers.append(
                _make_record(
                    pid=0,
                    target_id=tid,
                    target_kind=tk,
                    can_terminate=bool(qe.get("can_terminate", False)),
                    db_v=sch,
                    tbl_v=tbl if (tbl and match_query_against_tables(q_txt, targets_for_match)) else "",
                    part_v="",
                    lock_mode="",
                    state=str(qe.get("state") or "RUNNING"),
                    wait_status=str(qe.get("state") or "RUNNING"),
                    username=str(qe.get("user") or ""),
                    client_addr=str(qe.get("host") or ""),
                    query_text=q_txt,
                    duration_sec=int(qe.get("duration_sec") or 0),
                    lock_source=str(qe.get("lock_source") or "show_queries"),
                )
            )

        return blockers

    def list_active_sessions(
        self,
        session: ManagedDbSession,
        *,
        filters: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        flt = filters if isinstance(filters, dict) else {}
        return self.list_blocking_sessions(
            session,
            schema_name=str(flt.get("schema_name") or ""),
            table_name=str(flt.get("table_name") or ""),
            options=flt,
        )

    def build_terminate_sql(
        self,
        pid: Any = 0,
        *,
        mode: str = "terminate",
        coorname: str = "",
        target_id: str = "",
        target_kind: str = "",
    ) -> str:
        """构造星环 Inceptor 事务/查询终止 SQL（严防 SQL 注入，绝不构造 UNLOCK TABLE）."""
        _ = (mode, coorname)
        kind = str(target_kind or "").strip().lower()
        clean_tid = str(target_id or "").strip()

        if not kind:
            if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                kind = "txn"
            elif isinstance(pid, str) and pid.strip().isdigit() and int(pid.strip()) > 0:
                kind = "txn"
            elif clean_tid and clean_tid.isdigit() and int(clean_tid) > 0:
                kind = "txn"
            elif clean_tid:
                kind = "lock"
            else:
                # 兼容显式传入非法 pid（如 SQL 注入串），由 validate_pid 严格拦截
                if pid not in (0, "0", "", None):
                    validate_pid(pid)
                kind = "lock"

        if kind == "lock":
            return ""
        if kind == "txn":
            raw_txn = clean_tid if clean_tid else pid
            safe_txn = validate_pid(raw_txn)
            return f"ABORT TRANSACTIONS {safe_txn}"
        if kind == "query":
            if not clean_tid or not _SAFE_QUERY_ID_RE.match(clean_tid):
                raise ValueError(f"非法 Inceptor 查询 ID（仅允许字母/数字/_/.: -）: {target_id!r}")
            return f"KILL QUERY '{clean_tid}'"
        raise ValueError(f"不支持的 Inceptor 终止目标类型: {target_kind!r}")

    def terminate_session(
        self,
        session: ManagedDbSession,
        pid: Any = 0,
        *,
        mode: str = "terminate",
        coorname: str = "",
        node_name: str = "",
        cancel_only: bool = False,
        target_id: str = "",
        target_kind: str = "",
        session_id: Any = None,
    ) -> Dict[str, Any]:
        """终止星环 Inceptor 事务 (ABORT TRANSACTIONS) 或查询 (KILL QUERY)；纯表锁仅作诊断不执行 UNLOCK TABLE."""
        _ = (mode, coorname, node_name, cancel_only)
        eff_pid = session_id if (session_id is not None and pid in (0, "", None)) else pid
        kind = str(target_kind or "").strip().lower()
        clean_tid = str(target_id or "").strip()

        if kind == "lock" or (
            not kind
            and eff_pid in (0, "0", "", None)
            and (not clean_tid or not clean_tid.isdigit())
        ):
            return {
                "ok": False,
                "status": "SKIPPED",
                "diagnostic_only": True,
                "signaled": False,
                "executed_sql": "",
                "error": "",
                "error_kind": "diagnostic_only",
                "elapsed_ms": 0,
                "message": "仅检测到表级锁记录（无关联事务号/查询 ID），请核对关联事务后执行 ABORT TRANSACTIONS 或在 TDH Manager 处理",
            }

        exec_sql = self.build_terminate_sql(
            eff_pid,
            mode=mode,
            coorname=coorname,
            target_id=clean_tid,
            target_kind=kind,
        )
        t0 = time.perf_counter()
        try:
            session.execute(exec_sql)
            elapsed_ms = int(round((time.perf_counter() - t0) * 1000.0))
            return {
                "ok": True,
                "status": "KILLED",
                "diagnostic_only": False,
                "signaled": True,
                "executed_sql": exec_sql,
                "error": "",
                "error_kind": "",
                "elapsed_ms": elapsed_ms,
                "message": f"已执行 {exec_sql}",
            }
        except Exception as exc:
            elapsed_ms = int(round((time.perf_counter() - t0) * 1000.0))
            err_str = str(exc)
            low = err_str.lower()
            if any(tok in low for tok in ("no such transaction", "already aborted", "already committed", "not found", "does not exist")):
                return {
                    "ok": True,
                    "status": "GONE",
                    "diagnostic_only": False,
                    "signaled": False,
                    "executed_sql": exec_sql,
                    "error": "",
                    "error_kind": "",
                    "elapsed_ms": elapsed_ms,
                    "message": "目标事务或查询已自行结束",
                }
            if any(tok in low for tok in ("permission", "privilege", "access denied", "not authorized", "not allowed", "权限")):
                err_kind = "permission_denied"
            elif is_transport_broken_error(exc) or getattr(session, "is_broken", False):
                err_kind = "transport_broken"
            else:
                err_kind = "error"
            return {
                "ok": False,
                "status": "FAILED",
                "diagnostic_only": False,
                "signaled": False,
                "executed_sql": exec_sql,
                "error": err_str,
                "error_kind": err_kind,
                "elapsed_ms": elapsed_ms,
                "message": err_str,
            }
