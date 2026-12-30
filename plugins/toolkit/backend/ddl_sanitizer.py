"""确定性 DDL 语句切分、双向方言清洗 (DWS <-> PG / SQLite) 与 63 字节安全命名引擎 (ddl_sanitizer.py).

完全独立、零数据库连接依赖，可直接用于单测、Step 2 预检预览与 Step 3 同步执行。
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
from typing import Callable, FrozenSet, List, Optional, Sequence, Tuple

DWS_ONLY_WITH_OPTIONS: FrozenSet[str] = frozenset(
    {
        "orientation",
        "compression",
        "colversion",
        "enable_delta",
        "deltarow_threshold",
        "max_batchrow",
        "partial_cluster_rows",
        "bitmap_columns",
        "dictionary_encoding_columns",
        "storage_type",
        "segment",
        "enable_hstore",
        "enable_hstore_opt",
        "enable_turbo_store",
        "secondary_part_column",
        "secondary_part_num",
        "internal_mask",
        "version",
        "appendonly",
        "compresstype",
        "compresslevel",
        "blocksize",
        "wait_clean_gpi",
        "enable_binlog",
        "hasuids",
        "enable_tde",
        "tde_key_id",
        "encrypt_algo",
        "dek_cipher",
        "cmk_id",
    }
)

PG_ONLY_WITH_OPTIONS: FrozenSet[str] = frozenset(
    {
        "toast_tuple_target",
        "parallel_workers",
        "vacuum_index_cleanup",
        "vacuum_truncate",
        "deduplicate_items",
        "buffering",
        "autosummarize",
        "gin_pending_list_limit",
    }
)

_DOLLAR_TAG_RE = re.compile(r"^\$([a-zA-Z_][a-zA-Z0-9_]*)?\$$")
_SET_SEARCH_PATH_RE = re.compile(
    r"^SET\s+(?:LOCAL\s+|SESSION\s+)?(?:search_path|current_schema)\b",
    re.IGNORECASE,
)
_COMMENT_ON_RE = re.compile(r"^COMMENT\s+ON\b", re.IGNORECASE)
_DEFERRED_FK_RE = re.compile(
    r"^ALTER\s+TABLE\b[\s\S]*\bADD\s+CONSTRAINT\b[\s\S]*\bFOREIGN\s+KEY\b",
    re.IGNORECASE,
)
_PARTITION_OF_RE = re.compile(
    r"^CREATE\s+(?:UNLOGGED\s+|GLOBAL\s+TEMP\s+|TEMP\s+|TEMPORARY\s+)?TABLE\b[\s\S]*\bPARTITION\s+OF\b",
    re.IGNORECASE,
)
_CREATE_TABLE_RE = re.compile(
    r"^CREATE\s+(?:(?:EXTERNAL|UNLOGGED|GLOBAL\s+TEMP|TEMP|TEMPORARY|TRANSACTIONAL|HOLODESK)\s+)*TABLE\b",
    re.IGNORECASE,
)
_CREATE_INDEX_RE = re.compile(r"^CREATE\s+(?:UNIQUE\s+)?INDEX\b", re.IGNORECASE)

INCEPTOR_DIALECTS: FrozenSet[str] = frozenset({"INCEPTOR", "ARGODB"})
# 兼容历史导出名：Inceptor/Hive 统计与集群运行时易变属性（实际清洗采用下方按存储引擎划分的严格白名单）
INCEPTOR_VOLATILE_TBLPROPERTIES: FrozenSet[str] = frozenset(
    {
        "transient_lastddltime",
        "numfiles",
        "numrows",
        "rawdatasize",
        "totalsize",
        "column_stats_accurate",
        "last_modified_by",
        "last_modified_time",
        "stats_generated_via_stats_task",
        "numpartitions",
        "totalnumberfiles",
        "bucketing_version",
    }
)
# 各存储引擎跨库/跨集群建表可安全保留的 TBLPROPERTIES 严格白名单（全小写）：
# - HOLODESK：Shiva/Holodesk 表在 Metastore 中自动写入大量源表/源集群绑定属性
#   （如 holodesk.* / shiva.* / stargate.* / storage_handler / storage_policy / replica / transactional 等），
#   跨库或备份重建时透传极易触发 Shiva 物理表冲突、副本数/介质不匹配或解析器拦截，必须整体剥离，
#   仅保留 `STORED AS HOLODESK` 由目标集群按本集群规范全新初始化。
# - ORC：仅保留合法的事务标记与标准压缩/索引参数，剥离统计与集群绑定属性。
# - PARQUET / TEXTFILE：仅保留标准格式控制参数。
INCEPTOR_SAFE_TBLPROPERTIES_ORC: FrozenSet[str] = frozenset(
    {
        "transactional",
        "transactional_properties",
        "orc.compress",
        "orc.compress.size",
        "orc.stripe.size",
        "orc.row.index.stride",
        "orc.create.index",
        "orc.bloom.filter.columns",
        "orc.bloom.filter.fpp",
    }
)
INCEPTOR_SAFE_TBLPROPERTIES_PARQUET: FrozenSet[str] = frozenset(
    {
        "parquet.compression",
    }
)
INCEPTOR_SAFE_TBLPROPERTIES_TEXT: FrozenSet[str] = frozenset(
    {
        "skip.header.line.count",
        "skip.footer.line.count",
        "serialization.null.format",
    }
)

_EXCLUDED_BACKUP_PATTERNS = (
    re.compile(r"^ddl_sync_meta$", re.IGNORECASE),
    re.compile(r"_tmp_swap$", re.IGNORECASE),
    re.compile(r"_tmp_part$", re.IGNORECASE),
    re.compile(r"_old_bak$", re.IGNORECASE),
    re.compile(r"_bak_", re.IGNORECASE),
)

# 严格匹配 ddl_sync 自动生成的安全备份表后缀（含碰撞序号 _1/_2）
DDL_SYNC_BACKUP_TABLE_RE = re.compile(
    r"^(?P<base>.+?)_bak_(?P<ymd>\d{8})_(?P<hms>\d{6})(?:_(?P<seq>\d+))?$",
    re.IGNORECASE,
)

_SYSTEM_SCHEMAS_LOWER = frozenset(
    {
        "pg_catalog",
        "information_schema",
        "pg_toast",
        "cstore",
        "dbe_perf",
        "sqlite_master",
        "sqlite_temp_master",
    }
)

_IDENT_PART = r'(?:"(?:[^"]|"")+"|`(?:[^`]|``)+`|[a-zA-Z_][a-zA-Z0-9_$]*)'


def is_excluded_backup_table(table_name: str) -> bool:
    """判断表名是否属于 rdam.ddl_sync 默认忽略的元数据表、临时交换表或历史备份表."""
    name = str(table_name or "").strip()
    if not name:
        return True
    return any(p.search(name) for p in _EXCLUDED_BACKUP_PATTERNS)


def is_system_schema(schema_name: str) -> bool:
    """判断 Schema 是否属于数据库系统目录（严禁执行清理/删除）."""
    low = str(schema_name or "").strip().strip('"').strip("`").lower()
    if not low:
        return False
    return low in _SYSTEM_SCHEMAS_LOWER or low.startswith("pg_toast") or low.startswith("pg_temp")


def parse_ddl_sync_backup_table(table_name: str) -> Optional[Dict[str, str]]:
    """严格解析由 ddl_sync 生成的时间戳备份表名；非备份表返回 None."""
    clean = str(table_name or "").strip().strip('"')
    if not clean or clean.lower().startswith("sqlite_"):
        return None
    m = DDL_SYNC_BACKUP_TABLE_RE.match(clean)
    if not m:
        return None
    ymd = m.group("ymd")
    hms = m.group("hms")
    backup_time = f"{ymd[0:4]}-{ymd[4:6]}-{ymd[6:8]} {hms[0:2]}:{hms[2:4]}:{hms[4:6]}"
    return {
        "base_hint": m.group("base"),
        "backup_time": backup_time,
        "ymd": ymd,
        "hms": hms,
        "seq": m.group("seq") or "",
    }


def is_ddl_sync_backup_table(table_name: str) -> bool:
    """硬性白名单校验：仅允许清理严格符合 *_bak_YYYYMMDD_HHMMSS[_N] 规范的备份表."""
    return parse_ddl_sync_backup_table(table_name) is not None


def split_sql_statements(sql_text: str, *, backslash_escapes: bool = False) -> List[str]:
    """引号/注释/美元引号感知的 SQL 语句切分器（默认保护 PG 标准 'C:\\'，Inceptor/Hive 模式启用反斜杠转义）."""
    src = str(sql_text or "")
    n = len(src)
    if n == 0:
        return []

    stmts: List[str] = []
    buf: List[str] = []
    pos = 0
    in_squote = False
    in_squote_escape = False
    in_dquote = False
    in_bquote = False
    in_line_cmt = False
    block_cmt_depth = 0
    dollar_tag: Optional[str] = None

    while pos < n:
        ch = src[pos]
        ch2 = src[pos : pos + 2]

        if in_line_cmt:
            buf.append(ch)
            if ch == "\n":
                in_line_cmt = False
            pos += 1
            continue

        if block_cmt_depth > 0:
            if ch2 == "/*":
                block_cmt_depth += 1
                buf.append(ch2)
                pos += 2
            elif ch2 == "*/":
                block_cmt_depth -= 1
                buf.append(ch2)
                pos += 2
            else:
                buf.append(ch)
                pos += 1
            continue

        if dollar_tag is not None:
            tlen = len(dollar_tag)
            if src[pos : pos + tlen] == dollar_tag:
                buf.append(dollar_tag)
                pos += tlen
                dollar_tag = None
            else:
                buf.append(ch)
                pos += 1
            continue

        if in_squote:
            buf.append(ch)
            if ch == "'":
                if pos + 1 < n and src[pos + 1] == "'":
                    buf.append("'")
                    pos += 2
                else:
                    in_squote = False
                    in_squote_escape = False
                    pos += 1
            elif in_squote_escape and ch == "\\":
                if pos + 1 < n:
                    buf.append(src[pos + 1])
                    pos += 2
                else:
                    pos += 1
            else:
                pos += 1
            continue

        if in_dquote:
            buf.append(ch)
            if ch == '"':
                if pos + 1 < n and src[pos + 1] == '"':
                    buf.append('"')
                    pos += 2
                else:
                    in_dquote = False
                    pos += 1
            else:
                pos += 1
            continue

        if in_bquote:
            buf.append(ch)
            if ch == "`":
                if pos + 1 < n and src[pos + 1] == "`":
                    buf.append("`")
                    pos += 2
                else:
                    in_bquote = False
                    pos += 1
            else:
                pos += 1
            continue

        # 顶层 SQL 语境
        if ch2 == "--":
            in_line_cmt = True
            buf.append(ch2)
            pos += 2
        elif ch2 == "/*":
            block_cmt_depth = 1
            buf.append(ch2)
            pos += 2
        elif ch == "'":
            in_squote = True
            # 默认仅对 PostgreSQL 显式 E'...' / e'...' 启用反斜杠转义，保护标准 'C:\' 字面量；Hive/Inceptor 模式按参数开启
            prev_is_e = pos > 0 and src[pos - 1] in ("E", "e")
            before_e_ok = pos < 2 or not (src[pos - 2].isalnum() or src[pos - 2] in ("_", "$"))
            in_squote_escape = bool(backslash_escapes or (prev_is_e and before_e_ok))
            buf.append(ch)
            pos += 1
        elif ch == '"':
            in_dquote = True
            buf.append(ch)
            pos += 1
        elif ch == "`":
            in_bquote = True
            buf.append(ch)
            pos += 1
        elif ch == "$":
            end_idx = src.find("$", pos + 1)
            if end_idx != -1:
                cand = src[pos : end_idx + 1]
                if _DOLLAR_TAG_RE.match(cand):
                    dollar_tag = cand
                    buf.append(dollar_tag)
                    pos += len(dollar_tag)
                    continue
            buf.append(ch)
            pos += 1
        elif ch == ";":
            piece = "".join(buf).strip(" \t\r\n")
            if piece:
                stmts.append(piece)
            buf = []
            pos += 1
        else:
            buf.append(ch)
            pos += 1

    tail = "".join(buf).strip(" \t\r\n")
    if tail:
        stmts.append(tail)
    return stmts


def strip_leading_comments(stmt: str) -> str:
    """去除语句头部的空白、-- 单行注释和可嵌套 /* ... */ 块注释，以便精确识别语句类型."""
    src = str(stmt or "")
    n = len(src)
    pos = 0
    while pos < n:
        while pos < n and src[pos] in " \t\r\n":
            pos += 1
        if pos >= n:
            break
        if src[pos : pos + 2] == "--":
            nl = src.find("\n", pos + 2)
            if nl == -1:
                return ""
            pos = nl + 1
            continue
        if src[pos : pos + 2] == "/*":
            depth = 1
            pos += 2
            while pos < n and depth > 0:
                if src[pos : pos + 2] == "/*":
                    depth += 1
                    pos += 2
                elif src[pos : pos + 2] == "*/":
                    depth -= 1
                    pos += 2
                else:
                    pos += 1
            continue
        break
    return src[pos:].strip(" \t\r\n")


def classify_ddl_statement(stmt: str) -> str:
    """识别单条 DDL 语句类别."""
    head = strip_leading_comments(stmt)
    if not head:
        return "EMPTY"
    if _SET_SEARCH_PATH_RE.match(head):
        return "SET_SEARCH_PATH"
    if _COMMENT_ON_RE.match(head):
        return "COMMENT"
    if _DEFERRED_FK_RE.match(head):
        return "FOREIGN_KEY"
    if _PARTITION_OF_RE.match(head):
        return "PARTITION_OF"
    if _CREATE_TABLE_RE.match(head):
        return "CREATE_TABLE"
    if _CREATE_INDEX_RE.match(head):
        return "CREATE_INDEX"
    return "OTHER"


def _scan_balanced_paren(sql: str, open_paren_idx: int, *, backslash_in_dquote: bool = False) -> int:
    """从 '(' 位置扫描到配对 ')' 的下一个索引（感知单双引号与反引号）; 若未闭合则返回 len(sql)."""
    n = len(sql)
    pos = open_paren_idx + 1
    depth = 1
    in_sq = False
    in_dq = False
    in_bt = False
    while pos < n and depth > 0:
        ch = sql[pos]
        if in_sq:
            if ch == "\\":
                pos += 2
                continue
            if ch == "'":
                if pos + 1 < n and sql[pos + 1] == "'":
                    pos += 2
                    continue
                in_sq = False
        elif in_dq:
            if backslash_in_dquote and ch == "\\":
                pos += 2
                continue
            if ch == '"':
                if pos + 1 < n and sql[pos + 1] == '"':
                    pos += 2
                    continue
                in_dq = False
        elif in_bt:
            if ch == "`":
                if pos + 1 < n and sql[pos + 1] == "`":
                    pos += 2
                    continue
                in_bt = False
        else:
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
        pos += 1
    return pos


def strip_dws_inline_partition_clause(sql: str) -> Tuple[str, bool]:
    """剥离 DWS 内联 PARTITION BY (RANGE|LIST|HASH) (...) [INTERVAL (...)] (<balanced>)，同时保留原生 PG 声明式分区."""
    cur = str(sql or "")
    stripped = False
    part_re = re.compile(r"\s+PARTITION\s+BY\s+(?:RANGE|LIST|HASH)\s*\(", re.IGNORECASE)
    interval_re = re.compile(r"^\s+INTERVAL\s*\(", re.IGNORECASE)
    open_list_re = re.compile(r"^\s*\(")
    row_mv_re = re.compile(r"\s+(?:ENABLE|DISABLE)\s+ROW\s+MOVEMENT\s*$", re.IGNORECASE)

    search_from = 0
    while True:
        m = part_re.search(cur, search_from)
        if not m:
            break
        part_start = m.start()
        open_key_paren = m.end() - 1
        pos = _scan_balanced_paren(cur, open_key_paren)

        # 跳过可选 INTERVAL (...)
        m_int = interval_re.match(cur[pos:])
        if m_int:
            pos = _scan_balanced_paren(cur, pos + m_int.end() - 1)

        # 判断后面是否紧跟 DWS 内联分区定义列表 '( ... )'
        m_list = open_list_re.match(cur[pos:])
        if not m_list:
            # 原生 PG 声明式 PARTITION BY RANGE (col)，必须保留！
            search_from = pos
            continue

        list_end = _scan_balanced_paren(cur, pos + m_list.end() - 1)
        cur = cur[:part_start] + cur[list_end:]
        cur = row_mv_re.sub("", cur)
        stripped = True
        search_from = 0

    return cur, stripped


def filter_with_options(sql: str, forbidden_keys: FrozenSet[str]) -> Tuple[str, List[str]]:
    """过滤 CREATE TABLE/INDEX 中 WITH (...) 不支持的存储参数，保留合法项（如 fillfactor）."""
    m = re.search(r"(\s*)\bWITH\s*\(([^()]*)\)", sql, re.IGNORECASE)
    if not m:
        return sql, []

    raw_items = m.group(2).split(",")
    kept: List[str] = []
    removed: List[str] = []
    for item in raw_items:
        clean = item.strip(" \t\r\n")
        if not clean:
            continue
        key = clean.split("=", 1)[0].strip(" \t\r\n\"'").lower()
        if key in forbidden_keys:
            removed.append(key)
        else:
            kept.append(clean)

    if not removed:
        return sql, []

    if kept:
        replacement = f" WITH ({', '.join(kept)})"
    else:
        replacement = ""
    updated = sql[: m.start()] + replacement + sql[m.end() :]
    return updated, removed


def _quote_ident(ident: str, q: str = '"') -> str:
    esc = str(ident).replace(q, q + q)
    return f"{q}{esc}{q}"


def _unquote_ident(ident: str) -> str:
    s = str(ident or "").strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1].replace('""', '"')
    if len(s) >= 2 and s[0] == "`" and s[-1] == "`":
        return s[1:-1].replace("``", "`")
    return s


def extract_schema_from_set_search_path(stmt: str) -> str:
    """从 `SET [LOCAL|SESSION] search_path|current_schema (=|TO) ...` 提取首个具体业务 Schema 名."""
    head = strip_leading_comments(stmt)
    m = re.match(
        r"^SET\s+(?:LOCAL\s+|SESSION\s+)?(?:search_path|current_schema)\s*(?:=|TO)\s*(.+)$",
        head,
        re.IGNORECASE | re.DOTALL,
    )
    if not m:
        return ""
    rhs = m.group(1).strip().rstrip(";").strip()
    if not rhs or rhs.upper() == "DEFAULT":
        return ""
    # 按顶层逗号切分，兼容引号内逗号与 `"$user", rdam, public` 写法
    parts: List[str] = []
    buf: List[str] = []
    in_dq = False
    in_sq = False
    for ch in rhs:
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            buf.append(ch)
        elif ch == "'" and not in_dq:
            in_sq = not in_sq
            buf.append(ch)
        elif ch == "," and not in_dq and not in_sq:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())

    skip_tokens = {"$user", "pg_catalog", "pg_temp"}
    fallback = ""
    for raw_tok in parts:
        tok = raw_tok.strip()
        if not tok:
            continue
        if len(tok) >= 2 and tok[0] == "'" and tok[-1] == "'":
            tok = tok[1:-1].replace("''", "'").strip()
        clean = _unquote_ident(tok).strip()
        if not clean or clean.lower() in skip_tokens:
            continue
        if clean.lower() == "public":
            if not fallback:
                fallback = clean
            continue
        return clean
    return fallback


def _make_schema_prefix_re(old_schema: str) -> re.Pattern[str]:
    clean = _unquote_ident(old_schema)
    esc = re.escape(clean)
    return re.compile(rf'(?:"{esc}"|{esc})\s*\.', re.IGNORECASE)


def _should_replace_schema_token(
    raw_schema_tok: str,
    old_clean: str,
    new_clean: str,
    *,
    quote_char: str = '"',
) -> bool:
    """判断已有 Schema 前缀是否需要重写为目标 Schema（含跨 Schema 映射、引号方言转换与大小写精确对齐）."""
    if not new_clean:
        return False
    found_clean = _unquote_ident(raw_schema_tok)
    if not found_clean:
        return False
    matches_source = (bool(old_clean) and found_clean.lower() == old_clean.lower()) or (
        found_clean.lower() == new_clean.lower()
    )
    if not matches_source:
        return False
    # 跨引号方言转换（如 PG/DWS "..." 与 Inceptor `...` 互转）
    other_q = "`" if quote_char == '"' else '"'
    if len(raw_schema_tok) >= 2 and raw_schema_tok[0] == other_q and raw_schema_tok[-1] == other_q:
        return True
    if found_clean != new_clean:
        return True
    # 目标 Schema 含大写或特殊字符而源码未加引号时，必须补引号防止自动折叠小写
    is_quoted = len(raw_schema_tok) >= 2 and raw_schema_tok[0] == quote_char and raw_schema_tok[-1] == quote_char
    if not is_quoted and (new_clean != new_clean.lower()):
        return True
    return False


def _rewrite_or_qualify_two_part(
    stmt: str,
    prefix_pat: str,
    old_clean: str,
    new_clean: str,
    *,
    suffix_lookahead: str = "",
    quote_char: str = '"',
) -> Tuple[str, bool]:
    """重写已有 Schema 前缀，或为无 Schema 前缀对象补齐 `<q>new_clean<q>.`；返回 (new_stmt, qualified_unprefixed)."""
    q_new = f"{_quote_ident(new_clean, quote_char)}."
    pat = re.compile(
        prefix_pat + rf"({_IDENT_PART})(?:\s*\.\s*({_IDENT_PART}))?" + suffix_lookahead,
        re.IGNORECASE,
    )
    qualified = False

    def _repl(m: re.Match[str]) -> str:
        nonlocal qualified
        lead, tok1, tok2 = m.group(1), m.group(2), m.group(3)
        if tok2 is not None:
            if _should_replace_schema_token(tok1, old_clean, new_clean, quote_char=quote_char):
                return f"{lead}{q_new}{tok2}"
            return m.group(0)
        # 兼容 Hive / Inceptor SHOW CREATE TABLE 常见的单反引号合并写法 `db.tbl`
        if quote_char == "`" and len(tok1) >= 2 and tok1[0] == "`" and tok1[-1] == "`":
            unq1 = _unquote_ident(tok1)
            if "." in unq1:
                inner_sch, inner_tbl = unq1.split(".", 1)
                inner_sch_c = inner_sch.strip()
                inner_tbl_c = inner_tbl.strip()
                if inner_sch_c and inner_tbl_c:
                    target_sch = (
                        new_clean
                        if (
                            (old_clean and inner_sch_c.lower() == old_clean.lower())
                            or inner_sch_c.lower() == new_clean.lower()
                        )
                        else inner_sch_c
                    )
                    return f"{lead}{_quote_ident(target_sch, '`')}.{_quote_ident(inner_tbl_c, '`')}"
        qualified = True
        return f"{lead}{q_new}{tok1}"

    out = pat.sub(_repl, stmt, count=1)
    return out, qualified


def _rewrite_or_qualify_comment_column(
    stmt: str,
    old_clean: str,
    new_clean: str,
) -> Tuple[str, bool]:
    """处理 `COMMENT ON COLUMN [schema.]table.column IS ...`，精确区分 2 段无 Schema 与 3 段带 Schema."""
    q_new = f"{_quote_ident(new_clean)}."
    pat = re.compile(
        rf"^(COMMENT\s+ON\s+COLUMN\s+)({_IDENT_PART})\s*\.\s*({_IDENT_PART})(?:\s*\.\s*({_IDENT_PART}))?(?=\s+IS\b)",
        re.IGNORECASE,
    )
    qualified = False

    def _repl(m: re.Match[str]) -> str:
        nonlocal qualified
        lead, tok1, tok2, tok3 = m.group(1), m.group(2), m.group(3), m.group(4)
        if tok3 is not None:
            if _should_replace_schema_token(tok1, old_clean, new_clean):
                return f"{lead}{q_new}{tok2}.{tok3}"
            return m.group(0)
        qualified = True
        return f"{lead}{q_new}{tok1}.{tok2}"

    out = pat.sub(_repl, stmt, count=1)
    return out, qualified


def rewrite_statement_schema(
    stmt: str,
    kind: str,
    old_schema: str,
    new_schema: str,
    *,
    target_dialect: str = "",
) -> str:
    """安全重写或补齐语句头部的 Schema 限定符（仅修改对象声明位置，不触碰字符串常量或注释正文）."""
    old_clean = _unquote_ident(old_schema)
    new_clean = _unquote_ident(new_schema)
    norm_dialect = str(target_dialect or "").upper()

    # SQLite 单库下剥离源/目标 Schema 前缀
    if norm_dialect == "SQLITE":
        schemas_to_strip = [s for s in dict.fromkeys([old_clean, new_clean]) if s]
        out = stmt
        for sch in schemas_to_strip:
            s_re = _make_schema_prefix_re(sch)
            if kind == "CREATE_TABLE":
                out = re.sub(
                    r"(CREATE\s+(?:UNLOGGED\s+|GLOBAL\s+TEMP\s+|TEMP\s+|TEMPORARY\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)"
                    + s_re.pattern,
                    r"\1",
                    out,
                    count=1,
                    flags=re.IGNORECASE,
                )
            elif kind == "CREATE_INDEX":
                out = re.sub(
                    rf"^(CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(?:(?!ON\b){_IDENT_PART}\s+)?ON\s+(?:ONLY\s+)?)"
                    + s_re.pattern,
                    r"\1",
                    out,
                    count=1,
                    flags=re.IGNORECASE,
                )
        return out

    if not new_clean:
        return stmt

    q_ch = "`" if norm_dialect in INCEPTOR_DIALECTS else '"'

    if kind == "CREATE_TABLE":
        out, _ = _rewrite_or_qualify_two_part(
            stmt,
            r"^(CREATE\s+(?:(?:EXTERNAL|UNLOGGED|GLOBAL\s+TEMP|TEMP|TEMPORARY|TRANSACTIONAL|HOLODESK)\s+)*TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)",
            old_clean,
            new_clean,
            quote_char=q_ch,
        )
        return out

    if kind == "PARTITION_OF":
        out, _ = _rewrite_or_qualify_two_part(
            stmt,
            r"^(CREATE\s+(?:(?:EXTERNAL|UNLOGGED|GLOBAL\s+TEMP|TEMP|TEMPORARY|TRANSACTIONAL|HOLODESK)\s+)*TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)",
            old_clean,
            new_clean,
            quote_char=q_ch,
        )
        out, _ = _rewrite_or_qualify_two_part(
            out,
            r"(\bPARTITION\s+OF\s+)",
            old_clean,
            new_clean,
            quote_char=q_ch,
        )
        return out

    if kind == "CREATE_INDEX":
        out, _ = _rewrite_or_qualify_two_part(
            stmt,
            rf"^(CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(?:(?!ON\b){_IDENT_PART}\s+)?ON\s+(?:ONLY\s+)?)",
            old_clean,
            new_clean,
            quote_char=q_ch,
        )
        return out

    if kind == "COMMENT":
        if re.match(r"^COMMENT\s+ON\s+COLUMN\b", stmt, re.IGNORECASE):
            out, _ = _rewrite_or_qualify_comment_column(stmt, old_clean, new_clean)
            return out
        if re.match(r"^COMMENT\s+ON\s+TABLE\b", stmt, re.IGNORECASE):
            out, _ = _rewrite_or_qualify_two_part(
                stmt,
                r"^(COMMENT\s+ON\s+TABLE\s+)",
                old_clean,
                new_clean,
                suffix_lookahead=r"(?=\s+IS\b)",
            )
            return out
        return stmt

    if kind == "FOREIGN_KEY":
        out, _ = _rewrite_or_qualify_two_part(
            stmt,
            r"^(ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?)",
            old_clean,
            new_clean,
        )
        out, _ = _rewrite_or_qualify_two_part(
            out,
            r"(\bFOREIGN\s+KEY\s*\([^\)]*\)\s*REFERENCES\s+)",
            old_clean,
            new_clean,
        )
        return out

    if kind == "OTHER":
        if re.match(r"^ALTER\s+TABLE\b", stmt, re.IGNORECASE):
            out, _ = _rewrite_or_qualify_two_part(
                stmt,
                r"^(ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?)",
                old_clean,
                new_clean,
            )
            return out
        if re.match(r"^CREATE\s+(?:TEMP\s+|TEMPORARY\s+|UNLOGGED\s+)?SEQUENCE\b", stmt, re.IGNORECASE):
            out, _ = _rewrite_or_qualify_two_part(
                stmt,
                r"^(CREATE\s+(?:TEMP\s+|TEMPORARY\s+|UNLOGGED\s+)?SEQUENCE\s+(?:IF\s+NOT\s+EXISTS\s+)?)",
                old_clean,
                new_clean,
            )
            return out
        return stmt

    return stmt


@dataclasses.dataclass
class SanitizedDdlPlan:
    """单表清洗后的可执行语句计划与转换摘要."""

    executable_stmts: List[Tuple[str, str]] = dataclasses.field(default_factory=list)
    deferred_fk_stmts: List[str] = dataclasses.field(default_factory=list)
    skipped_stmts: List[Tuple[str, str]] = dataclasses.field(default_factory=list)
    transformations: List[str] = dataclasses.field(default_factory=list)
    preview_sql: str = ""

    def to_dict(self) -> dict:
        return {
            "executable_count": len(self.executable_stmts),
            "deferred_fk_count": len(self.deferred_fk_stmts),
            "skipped_count": len(self.skipped_stmts),
            "transformations": list(self.transformations),
            "preview_sql": self.preview_sql,
        }


def _add_note(notes: List[str], msg: str) -> None:
    if msg and msg not in notes:
        notes.append(msg)


def _strip_common_env_clauses(sql: str, notes: List[str]) -> str:
    out = sql
    for pat, label in (
        (r'\s+USING\s+INDEX\s+TABLESPACE\s+("[^"]+"|[a-zA-Z0-9_\'\.]+)', "剥离 INDEX TABLESPACE"),
        (r'\s+TABLESPACE\s+("[^"]+"|[a-zA-Z0-9_\'\.]+)', "剥离 TABLESPACE"),
        (r'\s+TO\s+GROUP\s+("[^"]+"|[a-zA-Z0-9_\'\.]+)', "剥离 TO GROUP"),
        (r"\s+TO\s+NODE\s*\([^\)]+\)", "剥离 TO NODE"),
    ):
        nxt = re.sub(pat, "", out, flags=re.IGNORECASE)
        if nxt != out:
            out = nxt
            _add_note(notes, label)
    return out


def _sanitize_create_table_to_pg(sql: str, *, pg_ver_num: int, notes: List[str]) -> str:
    out = _strip_common_env_clauses(sql, notes)

    for pat, label in (
        (r",\s*PARTIAL\s+CLUSTER\s+KEY\s*\([^\)]+\)", "剥离 PARTIAL CLUSTER KEY"),
        (
            r"\s+DISTRIBUTE\s+BY\s+(?:HASH\s*\([^\)]+\)|MODULO\s*\([^\)]+\)|REPLICATION|ROUND\s*ROBIN|RANGE\s*\([^\)]+\)\s*\([^\)]+\)|LIST\s*\([^\)]+\)\s*\([^\)]+\))",
            "剥离 DWS DISTRIBUTE BY",
        ),
        (r"\s+PARTITION\s+BY\s+VALUES\s*\([^\)]+\)", "剥离 PARTITION BY VALUES"),
        (r"\s+(?:ENABLE|DISABLE)\s+ROW\s+MOVEMENT\s*$", "剥离 ROW MOVEMENT"),
        (r"\s+NOT\s+ENFORCED\b", "剥离 NOT ENFORCED"),
    ):
        nxt = re.sub(pat, "", out, flags=re.IGNORECASE)
        if nxt != out:
            out = nxt
            _add_note(notes, label)

    out, stripped_part = strip_dws_inline_partition_clause(out)
    if stripped_part:
        _add_note(notes, "剥离 DWS 内联分区定义")

    forbidden = set(DWS_ONLY_WITH_OPTIONS)
    if pg_ver_num >= 120000:
        forbidden.add("oids")
    out, removed_with = filter_with_options(out, frozenset(forbidden))
    if removed_with:
        sample = ", ".join(removed_with[:3]) + ("…" if len(removed_with) > 3 else "")
        _add_note(notes, f"过滤 DWS WITH 参数 ({sample})")

    # Oracle/DWS 默认值与类型映射
    mapped_types: List[str] = []
    for pat, repl, tag in (
        (r"\bDEFAULT\s+pg_systimestamp\s*\(\s*\)", "DEFAULT CURRENT_TIMESTAMP", "pg_systimestamp→CURRENT_TIMESTAMP"),
        (r"\bDEFAULT\s+sysdate\b", "DEFAULT CURRENT_TIMESTAMP", "sysdate→CURRENT_TIMESTAMP"),
        (r"\bnvarchar2\b", "character varying", "nvarchar2→varchar"),
        (r"\bvarchar2\b", "character varying", "varchar2→varchar"),
        (r"\bsmalldatetime\b", "timestamp(0) without time zone", "smalldatetime→timestamp(0)"),
        (r"\bbinary_double\b", "double precision", "binary_double→double precision"),
        (r"\bbinary_float\b", "real", "binary_float→real"),
    ):
        nxt = re.sub(pat, repl, out, flags=re.IGNORECASE)
        if nxt != out:
            out = nxt
            mapped_types.append(tag)

    # 列位置限定替换，保护名为 "number" / "raw" / "clob" / "tinyint" / "blob" 的列名
    col_prefix = r'([\(,]\s*(?:"[^"]+"|[a-zA-Z_][a-zA-Z0-9_$]*)\s+)'
    for pat, repl, tag in (
        (col_prefix + r"tinyint\b", r"\1smallint", "tinyint→smallint"),
        (col_prefix + r"clob\b", r"\1text", "clob→text"),
        (col_prefix + r"blob\b", r"\1bytea", "blob→bytea"),
        (col_prefix + r"raw\s*\(\s*\d+\s*\)", r"\1bytea", "raw→bytea"),
        (col_prefix + r"raw\b", r"\1bytea", "raw→bytea"),
        (col_prefix + r"number(\s*\(\s*\d+(?:\s*,\s*\d+)?\s*\))?\b", r"\1numeric\2", "number→numeric"),
    ):
        nxt = re.sub(pat, repl, out, flags=re.IGNORECASE)
        if nxt != out:
            out = nxt
            if tag not in mapped_types:
                mapped_types.append(tag)

    if mapped_types:
        _add_note(notes, f"类型/默认值映射 ({', '.join(mapped_types[:4])}{'…' if len(mapped_types) > 4 else ''})")
    return out


def _sanitize_create_table_to_dws(sql: str, *, has_jsonb: bool, notes: List[str]) -> str:
    out = _strip_common_env_clauses(sql, notes)
    col_prefix = r'([\(,]\s*(?:"[^"]+"|[a-zA-Z_][a-zA-Z0-9_$]*)\s+)'

    ident_changed = False
    for pat, repl in (
        (
            col_prefix + r"smallint\s+GENERATED\s+(?:ALWAYS|BY\s+DEFAULT)\s+AS\s+IDENTITY(?:\s*\([^\)]*\))?",
            r"\1smallserial",
        ),
        (
            col_prefix + r"integer\s+GENERATED\s+(?:ALWAYS|BY\s+DEFAULT)\s+AS\s+IDENTITY(?:\s*\([^\)]*\))?",
            r"\1serial",
        ),
        (
            col_prefix + r"bigint\s+GENERATED\s+(?:ALWAYS|BY\s+DEFAULT)\s+AS\s+IDENTITY(?:\s*\([^\)]*\))?",
            r"\1bigserial",
        ),
    ):
        nxt = re.sub(pat, repl, out, flags=re.IGNORECASE)
        if nxt != out:
            out = nxt
            ident_changed = True
    if ident_changed:
        _add_note(notes, "IDENTITY 降级为 serial/bigserial")

    # 支持表达式内嵌套括号如 GENERATED ALWAYS AS (length(payload)) VIRTUAL -> STORED
    gen_virt_re = re.compile(r"\bGENERATED\s+ALWAYS\s+AS\s*\(", re.IGNORECASE)
    g_from = 0
    virt_changed = False
    while True:
        gm = gen_virt_re.search(out, g_from)
        if not gm:
            break
        end_p = _scan_balanced_paren(out, gm.end() - 1)
        vm = re.match(r"^(\s+)VIRTUAL\b", out[end_p:], re.IGNORECASE)
        if vm:
            out = out[:end_p] + vm.group(1) + "STORED" + out[end_p + vm.end() :]
            virt_changed = True
            g_from = end_p + len(vm.group(1)) + 6
        else:
            g_from = end_p
    if virt_changed:
        _add_note(notes, "VIRTUAL 生成列转为 STORED")

    nxt = re.sub(r"\s+NULLS\s+NOT\s+DISTINCT\b", "", out, flags=re.IGNORECASE)
    if nxt != out:
        out = nxt
        _add_note(notes, "剥离 NULLS NOT DISTINCT")

    # 剥离 PG 声明式 PARTITION BY (RANGE|LIST|HASH) (...)（仅当后续无 DWS 内联分区列表 '(' 时）
    pg_part_re = re.compile(r"\s+PARTITION\s+BY\s+(?:RANGE|LIST|HASH)\s*\(", re.IGNORECASE)
    p_from = 0
    pg_part_stripped = False
    while True:
        pm = pg_part_re.search(out, p_from)
        if not pm:
            break
        end_p = _scan_balanced_paren(out, pm.end() - 1)
        rest = out[end_p:]
        if re.match(r"^\s*(?:INTERVAL\s*\(|\()", rest, re.IGNORECASE):
            # 属于 DWS 内联分区定义，保留
            p_from = end_p
            continue
        out = out[: pm.start()] + rest
        pg_part_stripped = True
        p_from = pm.start()
    if pg_part_stripped:
        _add_note(notes, "剥离 PG 声明式 PARTITION BY")

    if not has_jsonb:
        nxt = re.sub(col_prefix + r"jsonb\b", r"\1json", out, flags=re.IGNORECASE)
        if nxt != out:
            out = nxt
            _add_note(notes, "jsonb 降级为 json")

    out, removed_with = filter_with_options(out, PG_ONLY_WITH_OPTIONS)
    if removed_with:
        sample = ", ".join(removed_with[:3]) + ("…" if len(removed_with) > 3 else "")
        _add_note(notes, f"过滤 PG WITH 参数 ({sample})")

    return out


def _convert_dquotes_to_backticks(sql: str) -> str:
    """将 SQL 中引号外的双引号标识符 `"ident"` 转为反引号 `` `ident` ``（保护单引号字面量）."""
    out: List[str] = []
    i = 0
    n = len(sql)
    in_sq = False
    while i < n:
        ch = sql[i]
        if in_sq:
            out.append(ch)
            if ch == "\\":
                if i + 1 < n:
                    out.append(sql[i + 1])
                    i += 2
                    continue
            elif ch == "'":
                if i + 1 < n and sql[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                in_sq = False
            i += 1
            continue
        if ch == "'":
            in_sq = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            j = i + 1
            buf: List[str] = []
            while j < n:
                if sql[j] == '"':
                    if j + 1 < n and sql[j + 1] == '"':
                        buf.append('"')
                        j += 2
                        continue
                    j += 1
                    break
                buf.append(sql[j])
                j += 1
            ident = "".join(buf).replace("`", "``")
            out.append(f"`{ident}`")
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _split_top_level_csv_quoted(text: str) -> List[str]:
    """按顶层逗号拆分参数列表（同时感知单引号、双引号、反引号与 ()/{}/[] 嵌套）."""
    parts: List[str] = []
    buf: List[str] = []
    in_sq = False
    in_dq = False
    in_bt = False
    depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_sq:
            buf.append(ch)
            if ch == "\\":
                if i + 1 < n:
                    buf.append(text[i + 1])
                    i += 2
                    continue
            elif ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_sq = False
        elif in_dq:
            buf.append(ch)
            if ch == "\\":
                if i + 1 < n:
                    buf.append(text[i + 1])
                    i += 2
                    continue
            elif ch == '"':
                if i + 1 < n and text[i + 1] == '"':
                    buf.append('"')
                    i += 2
                    continue
                in_dq = False
        elif in_bt:
            buf.append(ch)
            if ch == "`":
                if i + 1 < n and text[i + 1] == "`":
                    buf.append("`")
                    i += 2
                    continue
                in_bt = False
        else:
            if ch == "'":
                in_sq = True
                buf.append(ch)
            elif ch == '"':
                in_dq = True
                buf.append(ch)
            elif ch == "`":
                in_bt = True
                buf.append(ch)
            elif ch in "({[":
                depth += 1
                buf.append(ch)
            elif ch in ")}]":
                depth = max(0, depth - 1)
                buf.append(ch)
            elif ch == "," and depth == 0:
                piece = "".join(buf).strip()
                if piece:
                    parts.append(piece)
                buf = []
            else:
                buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _split_kv_quoted(entry: str) -> Optional[Tuple[str, str]]:
    """按引号外首个 `=` 拆分 TBLPROPERTIES 单条键值对，返回 (key_clean_lower, val_clean) 或 None."""
    in_sq = False
    in_dq = False
    in_bt = False
    i = 0
    n = len(entry)
    eq_idx = -1
    while i < n:
        ch = entry[i]
        if in_sq:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "'":
                if i + 1 < n and entry[i + 1] == "'":
                    i += 2
                    continue
                in_sq = False
        elif in_dq:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                if i + 1 < n and entry[i + 1] == '"':
                    i += 2
                    continue
                in_dq = False
        elif in_bt:
            if ch == "`":
                in_bt = False
        else:
            if ch == "'":
                in_sq = True
            elif ch == '"':
                in_dq = True
            elif ch == "`":
                in_bt = True
            elif ch == "=":
                eq_idx = i
                break
        i += 1
    if eq_idx == -1:
        return None
    k_raw = entry[:eq_idx].strip()
    v_raw = entry[eq_idx + 1 :].strip()
    k_clean = k_raw.strip("'\"` ").lower()
    v_clean = v_raw.strip("'\"` ")
    return (k_clean, v_clean) if k_clean else None


def _mask_sql_literals_and_comments(text: str) -> str:
    """将 SQL 文本中的单/双引号字面量、反引号标识符与注释替换为空格（保持索引长度完全一致），用于安全关键词定位."""
    out: List[str] = []
    i = 0
    n = len(text)
    in_sq = False
    in_dq = False
    in_bt = False
    in_line_cmt = False
    block_depth = 0
    while i < n:
        ch = text[i]
        ch2 = text[i : i + 2]
        if in_line_cmt:
            out.append("\n" if ch == "\n" else " ")
            if ch == "\n":
                in_line_cmt = False
            i += 1
            continue
        if block_depth > 0:
            if ch2 == "/*":
                block_depth += 1
                out.append("  ")
                i += 2
            elif ch2 == "*/":
                block_depth -= 1
                out.append("  ")
                i += 2
            else:
                out.append("\n" if ch == "\n" else " ")
                i += 1
            continue
        if in_sq:
            if ch == "\\" and i + 1 < n:
                out.append("  ")
                i += 2
                continue
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    out.append("  ")
                    i += 2
                    continue
                in_sq = False
            out.append("\n" if ch == "\n" else " ")
            i += 1
            continue
        if in_dq:
            if ch == "\\" and i + 1 < n:
                out.append("  ")
                i += 2
                continue
            if ch == '"':
                if i + 1 < n and text[i + 1] == '"':
                    out.append("  ")
                    i += 2
                    continue
                in_dq = False
            out.append("\n" if ch == "\n" else " ")
            i += 1
            continue
        if in_bt:
            if ch == "`":
                if i + 1 < n and text[i + 1] == "`":
                    out.append("  ")
                    i += 2
                    continue
                in_bt = False
            out.append("\n" if ch == "\n" else " ")
            i += 1
            continue
        if ch2 == "--":
            in_line_cmt = True
            out.append("  ")
            i += 2
        elif ch2 == "/*":
            block_depth = 1
            out.append("  ")
            i += 2
        elif ch == "'":
            in_sq = True
            out.append(" ")
            i += 1
        elif ch == '"':
            in_dq = True
            out.append(" ")
            i += 1
        elif ch == "`":
            in_bt = True
            out.append(" ")
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _find_regex_outside_quotes(text: str, pattern: str, *, start: int = 0) -> Optional[re.Match[str]]:
    """在引号与注释外部安全搜索正则匹配，返回的 Match 索引直接对应原文本."""
    masked = _mask_sql_literals_and_comments(text)
    return re.search(pattern, masked[start:], re.IGNORECASE)


def _extract_inceptor_tblproperties_pairs(tail: str) -> List[Tuple[str, str]]:
    """从列定义之后的子句中提取 TBLPROPERTIES 键值清单，用于存储引擎判定."""
    m = _find_regex_outside_quotes(tail, r"\bTBLPROPERTIES\s*\(")
    if not m:
        return []
    open_p = m.end() - 1
    close_p = _scan_balanced_paren(tail, open_p, backslash_in_dquote=True)
    inner = tail[open_p + 1 : max(open_p + 1, close_p - 1)]
    pairs: List[Tuple[str, str]] = []
    for entry in _split_top_level_csv_quoted(inner):
        kv = _split_kv_quoted(entry)
        if kv:
            pairs.append(kv)
    return pairs


def _detect_inceptor_storage_engine(header: str, tail: str, tbl_pairs: Sequence[Tuple[str, str]]) -> str:
    """精确判定 Inceptor/ArgoDB 建表语句所属存储引擎：HOLODESK / HYPERDRIVE / HYPERBASE / ORC_ACID / ORC / PARQUET / TEXTFILE / OTHER."""
    if re.match(r"^\s*CREATE\s+(?:(?:EXTERNAL|TEMP|TEMPORARY|TRANSACTIONAL)\s+)*HOLODESK\s+TABLE\b", header, re.IGNORECASE):
        return "HOLODESK"

    masked_tail = _mask_sql_literals_and_comments(tail)
    if re.search(r"\b(?:STORED\s+AS|USING)\s+HOLODESK\b", masked_tail, re.IGNORECASE):
        return "HOLODESK"
    if re.search(r"\b(?:STORED\s+AS|USING)\s+HYPERDRIVE\b", masked_tail, re.IGNORECASE):
        return "HYPERDRIVE"
    if re.search(r"\b(?:STORED\s+AS|USING)\s+HYPERBASE\b", masked_tail, re.IGNORECASE):
        return "HYPERBASE"

    explicit_non_txn = any(k == "transactional" and v.lower() == "false" for k, v in tbl_pairs)
    has_txn_true = any(k == "transactional" and v.lower() == "true" for k, v in tbl_pairs)
    has_create_txn = bool(
        re.match(r"^\s*CREATE\s+(?:(?:EXTERNAL|TEMP|TEMPORARY)\s+)*TRANSACTIONAL\s+TABLE\b", header, re.IGNORECASE)
    )

    # 检查 STORED BY / ROW FORMAT SERDE / INPUTFORMAT / OUTPUTFORMAT 指向的存储类名
    saw_orc_cls = False
    saw_acid_output = False
    for m in re.finditer(
        r"\b(?:STORED\s+BY|ROW\s+FORMAT\s+SERDE|INPUTFORMAT|OUTPUTFORMAT)\s+(?:'([^']*)'|\"([^\"]*)\")",
        tail,
        re.IGNORECASE,
    ):
        cls_name = (m.group(1) or m.group(2) or "").lower()
        if any(tok in cls_name for tok in ("holodesk", "argodb", "memstore2", "stargate")):
            return "HOLODESK"
        if "hyperdrive" in cls_name:
            return "HYPERDRIVE"
        if "hyperbase" in cls_name:
            return "HYPERBASE"
        if "acidoutputformat" in cls_name:
            saw_acid_output = True
            saw_orc_cls = True
        elif "orc" in cls_name:
            saw_orc_cls = True
        if "parquet" in cls_name:
            return "PARQUET"
        if "textinputformat" in cls_name or "textoutputformat" in cls_name:
            return "TEXTFILE"

    if saw_acid_output or (saw_orc_cls and (has_txn_true or has_create_txn) and not explicit_non_txn):
        return "ORC_ACID"
    if saw_orc_cls:
        return "ORC"

    if re.search(r"\bSTORED\s+AS\s+ORC\b", masked_tail, re.IGNORECASE):
        if (has_txn_true or has_create_txn) and not explicit_non_txn:
            return "ORC_ACID"
        return "ORC"
    if re.search(r"\bSTORED\s+AS\s+PARQUET\b", masked_tail, re.IGNORECASE):
        return "PARQUET"
    if re.search(r"\bSTORED\s+AS\s+TEXTFILE\b|\bROW\s+FORMAT\s+DELIMITED\b", masked_tail, re.IGNORECASE):
        return "TEXTFILE"

    # 兜底：部分 ArgoDB/Inceptor SHOW CREATE TABLE 省略 STORED AS，仅在 TBLPROPERTIES 中暴露 holodesk.*/shiva.*/inceptor.crud/hyperdrive
    for k, v in tbl_pairs:
        vl = v.lower()
        if (
            k == "holodesk"
            or k.startswith("holodesk.")
            or k.startswith("shiva.")
            or k.startswith("argodb.")
            or k.startswith("stargate.")
            or k == "inceptor.crud"
            or (k == "storage_handler" and any(tok in vl for tok in ("holodesk", "argodb", "stargate")))
        ):
            return "HOLODESK"
        if k.startswith("hyperdrive.") or (k == "storage_handler" and "hyperdrive" in vl):
            return "HYPERDRIVE"
        if k.startswith("hyperbase.") or (k == "storage_handler" and "hyperbase" in vl):
            return "HYPERBASE"

    # 隐式 ORC ACID：CREATE TRANSACTIONAL TABLE 或带 transactional=true 且无其他显式非 ORC 引擎
    if (has_create_txn or has_txn_true) and not explicit_non_txn:
        return "ORC_ACID"

    return "OTHER"


def _strip_clause_with_optional_serdeprops(tail: str, start_idx: int, after_str_idx: int) -> str:
    """移除从 start_idx 到 after_str_idx 的子句，并一并吃掉紧随其后的 `WITH SERDEPROPERTIES (...)`."""
    end_idx = after_str_idx
    m_sp = re.match(r"^\s*WITH\s+SERDEPROPERTIES\s*\(", tail[end_idx:], re.IGNORECASE)
    if m_sp:
        end_idx = _scan_balanced_paren(tail, end_idx + m_sp.end() - 1, backslash_in_dquote=True)
    return tail[:start_idx] + tail[end_idx:]


def _normalize_inceptor_holodesk_storage(header: str, tail: str, notes: List[str]) -> Tuple[str, str]:
    """将 Holodesk 表的内部 SerDe/StorageHandler/InputFormat、EXTERNAL 修饰与介质速写标准化为便携 `STORED AS HOLODESK`."""
    out_head = header
    out_tail = tail
    normalized = False

    # 1. `CREATE HOLODESK TABLE` -> 通用 `CREATE TABLE`（下方统一保证 `STORED AS HOLODESK`）
    nxt_head = re.sub(
        r"^(CREATE\s+(?:(?:EXTERNAL|TEMP|TEMPORARY|TRANSACTIONAL)\s+)*)HOLODESK\s+(TABLE\b)",
        r"\1\2",
        out_head,
        count=1,
        flags=re.IGNORECASE,
    )
    if nxt_head != out_head:
        out_head = nxt_head
        normalized = True

    # 2. Holodesk 由 Shiva/TDDMS 托管，剥离 LOCATION 后的 EXTERNAL 修饰会触发建表报错，自动转为托管表
    nxt_head = re.sub(
        r"^(CREATE\s+)EXTERNAL\s+(TABLE\b)",
        r"\1\2",
        out_head,
        count=1,
        flags=re.IGNORECASE,
    )
    if nxt_head != out_head:
        out_head = nxt_head
        _add_note(notes, "Holodesk 转为托管表（移除 EXTERNAL 修饰）")

    # 3. 剥离 Holodesk 表上可能残留的 ROW FORMAT SERDE / STORED BY / STORED AS INPUTFORMAT+OUTPUTFORMAT
    #    （包括通用 LazySimpleSerDe 与 HolodeskStorageHandler 组合），统一归一化为 `STORED AS HOLODESK`
    for pat in (
        r"\s*\bROW\s+FORMAT\s+SERDE\s+(?:'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.|\"\")*\")",
        r"\s*\bSTORED\s+BY\s+(?:'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.|\"\")*\")",
        r"\s*\bSTORED\s+AS\s+INPUTFORMAT\s+(?:'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.|\"\")*\")\s+OUTPUTFORMAT\s+(?:'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.|\"\")*\")",
    ):
        while True:
            masked = _mask_sql_literals_and_comments(out_tail)
            hit: Optional[re.Match[str]] = None
            for cand in re.finditer(pat, out_tail, re.IGNORECASE):
                kw_pos = cand.start() + len(cand.group(0)) - len(cand.group(0).lstrip())
                if kw_pos < len(masked) and masked[kw_pos] != " ":
                    hit = cand
                    break
            if not hit:
                break
            out_tail = _strip_clause_with_optional_serdeprops(out_tail, hit.start(), hit.end())
            normalized = True

    # 4. 剥离独立介质速写如 `HOLODESK.STORAGE.POLICY = 'HOT'`（避免跨集群冷热介质标签缺失报错）
    while True:
        m_pol = _find_regex_outside_quotes(out_tail, r"\s*\bHOLODESK\.STORAGE\.POLICY\s*=")
        if not m_pol:
            break
        m_val = re.match(r"^\s*(?:'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.|\"\")*\"|[a-zA-Z0-9_]+)", out_tail[m_pol.end() :])
        end_p = m_pol.end() + (m_val.end() if m_val else 0)
        out_tail = out_tail[: m_pol.start()] + out_tail[end_p:]
        _add_note(notes, "剥离集群介质策略 HOLODESK.STORAGE.POLICY")

    # 5. 确保最终具备规范的 `STORED AS HOLODESK`（插在 TBLPROPERTIES 之前或末尾）
    if not _find_regex_outside_quotes(out_tail, r"\b(?:STORED\s+AS|USING)\s+HOLODESK\b"):
        m_tbl = _find_regex_outside_quotes(out_tail, r"\bTBLPROPERTIES\s*\(")
        if m_tbl:
            out_tail = out_tail[: m_tbl.start()].rstrip() + "\nSTORED AS HOLODESK\n" + out_tail[m_tbl.start() :].lstrip()
        else:
            out_tail = out_tail.rstrip() + "\nSTORED AS HOLODESK"
        normalized = True

    if normalized:
        _add_note(notes, "标准化 Holodesk 存储声明为 STORED AS HOLODESK")

    return out_head, out_tail


def _normalize_inceptor_orc_storage(
    header: str,
    tail: str,
    *,
    is_acid: bool,
    notes: List[str],
) -> Tuple[str, str]:
    """将冗长的 ORC / AcidOutputFormat SerDe/InputFormat/OutputFormat 或 CREATE TRANSACTIONAL TABLE 标准化为便携 `STORED AS ORC`."""
    out_head = header
    out_tail = tail
    normalized = False
    had_create_txn = False
    had_acid_of = False

    # 1. `CREATE [EXTERNAL] TRANSACTIONAL TABLE` -> `CREATE TABLE`（并在下方保障 STORED AS ORC + transactional=true）
    nxt_head = re.sub(
        r"^(CREATE\s+(?:(?:EXTERNAL|TEMP|TEMPORARY)\s+)*)TRANSACTIONAL\s+(TABLE\b)",
        r"\1\2",
        out_head,
        count=1,
        flags=re.IGNORECASE,
    )
    if nxt_head != out_head:
        out_head = nxt_head
        had_create_txn = True
        normalized = True

    # 2. 剥离标准 ORC SerDe 与 INPUTFORMAT/OUTPUTFORMAT（含 AcidOutputFormat），替换为规范 `STORED AS ORC`
    serde_pat = r"\s*\bROW\s+FORMAT\s+SERDE\s+(?:'([^']*)'|\"([^\"]*)\")"
    while True:
        masked = _mask_sql_literals_and_comments(out_tail)
        hit_s: Optional[re.Match[str]] = None
        for cand in re.finditer(serde_pat, out_tail, re.IGNORECASE):
            kw_pos = cand.start() + len(cand.group(0)) - len(cand.group(0).lstrip())
            if kw_pos < len(masked) and masked[kw_pos] != " ":
                cls_low = (cand.group(1) or cand.group(2) or "").lower()
                if "orc" in cls_low:
                    hit_s = cand
                    break
        if not hit_s:
            break
        out_tail = _strip_clause_with_optional_serdeprops(out_tail, hit_s.start(), hit_s.end())
        normalized = True

    io_pat = (
        r"\s*\bSTORED\s+AS\s+INPUTFORMAT\s+(?:'([^']*)'|\"([^\"]*)\")\s+"
        r"OUTPUTFORMAT\s+(?:'([^']*)'|\"([^\"]*)\")"
    )
    while True:
        masked = _mask_sql_literals_and_comments(out_tail)
        hit_io: Optional[re.Match[str]] = None
        for cand in re.finditer(io_pat, out_tail, re.IGNORECASE):
            kw_pos = cand.start() + len(cand.group(0)) - len(cand.group(0).lstrip())
            if kw_pos < len(masked) and masked[kw_pos] != " ":
                in_cls = (cand.group(1) or cand.group(2) or "").lower()
                out_cls = (cand.group(3) or cand.group(4) or "").lower()
                if "orc" in in_cls or "orc" in out_cls or "acidoutputformat" in out_cls:
                    if "acidoutputformat" in out_cls:
                        had_acid_of = True
                    hit_io = cand
                    break
        if not hit_io:
            break
        out_tail = _strip_clause_with_optional_serdeprops(out_tail, hit_io.start(), hit_io.end())
        normalized = True

    # 3. 确保具备规范的 `STORED AS ORC`
    if not _find_regex_outside_quotes(out_tail, r"\bSTORED\s+AS\s+ORC\b"):
        m_tbl = _find_regex_outside_quotes(out_tail, r"\bTBLPROPERTIES\s*\(")
        if m_tbl:
            out_tail = out_tail[: m_tbl.start()].rstrip() + "\nSTORED AS ORC\n" + out_tail[m_tbl.start() :].lstrip()
        else:
            out_tail = out_tail.rstrip() + "\nSTORED AS ORC"
        normalized = True

    # 4. 若源表为隐式 ORC ACID（CREATE TRANSACTIONAL TABLE 或 AcidOutputFormat）且无显式 transactional 属性，自动补齐 'transactional'='true'
    if is_acid or had_create_txn or had_acid_of:
        pairs = _extract_inceptor_tblproperties_pairs(out_tail)
        has_txn_key = any(k == "transactional" for k, _ in pairs)
        if not has_txn_key:
            m_tbl = _find_regex_outside_quotes(out_tail, r"\bTBLPROPERTIES\s*\(")
            if m_tbl:
                open_p = m_tbl.end() - 1
                close_p = _scan_balanced_paren(out_tail, open_p, backslash_in_dquote=True)
                inner = out_tail[open_p + 1 : max(open_p + 1, close_p - 1)].strip()
                new_inner = f"{inner},\n  'transactional'='true'" if inner else "'transactional'='true'"
                out_tail = out_tail[: open_p + 1] + "\n  " + new_inner + "\n)" + out_tail[close_p:]
            else:
                out_tail = out_tail.rstrip() + "\nTBLPROPERTIES (\n  'transactional'='true'\n)"
            normalized = True

    if normalized:
        _add_note(notes, "标准化 ORC 存储声明为 STORED AS ORC")

    return out_head, out_tail


def _filter_inceptor_tblproperties(
    sql: str,
    volatile_keys: FrozenSet[str] = INCEPTOR_VOLATILE_TBLPROPERTIES,
    *,
    storage_engine: str = "OTHER",
) -> Tuple[str, List[str]]:
    """按 Inceptor 存储引擎特征对 `TBLPROPERTIES (...)` 执行严格白名单净化.

    核心原则：
    - HOLODESK：Shiva/Holodesk 在 Metastore 自动写入大量源表物理绑定与集群拓扑参数（holodesk.* / shiva.* /
      stargate.* / storage_handler / storage_policy / replica / transactional 等），必须整体剥离以由目标集群重新初始化；
    - ORC：仅保留合法的 transactional=true（非 false）、transactional_properties 与标准 orc.* 压缩/索引参数；
    - PARQUET / TEXTFILE / OTHER：仅保留对应格式的标准安全属性；
    - 严禁把源集群统计类、路径类、内部版本类、未知扩展或空 TBLPROPERTIES() 透传到目标库。
    """
    _ = volatile_keys
    open_col_idx = sql.find("(")
    search_start = _scan_balanced_paren(sql, open_col_idx, backslash_in_dquote=True) if open_col_idx != -1 else 0
    tail = sql[search_start:]
    m = _find_regex_outside_quotes(tail, r"(\s*)\bTBLPROPERTIES\s*\(")
    if not m:
        return sql, []

    abs_start = search_start + m.start()
    open_p = search_start + m.end() - 1
    close_p = _scan_balanced_paren(sql, open_p, backslash_in_dquote=True)
    inner = sql[open_p + 1 : max(open_p + 1, close_p - 1)]

    entries = _split_top_level_csv_quoted(inner)
    eng = str(storage_engine or "OTHER").strip().upper()
    is_orc_eng = eng in ("ORC", "ORC_ACID")
    is_hyper_eng = eng in ("HYPERDRIVE", "HYPERBASE")
    if eng == "HOLODESK":
        allowed_keys: FrozenSet[str] = frozenset()
    elif is_orc_eng:
        allowed_keys = INCEPTOR_SAFE_TBLPROPERTIES_ORC
    elif eng == "PARQUET":
        allowed_keys = INCEPTOR_SAFE_TBLPROPERTIES_PARQUET
    else:
        allowed_keys = INCEPTOR_SAFE_TBLPROPERTIES_TEXT

    # 预先判断 ORC 是否真实启用 transactional=true，用于决定 transactional_properties 是否可保留
    parsed_entries: List[Tuple[str, Optional[Tuple[str, str]]]] = [
        (entry, _split_kv_quoted(entry)) for entry in entries
    ]
    orc_has_txn_true = is_orc_eng and any(
        kv is not None and kv[0] == "transactional" and kv[1].lower() == "true"
        for _, kv in parsed_entries
    )

    kept: List[str] = []
    removed: List[str] = []
    for entry, kv in parsed_entries:
        if kv is None:
            removed.append(entry[:32].strip() or "<invalid>")
            continue
        k_clean, v_clean = kv
        if is_hyper_eng:
            # HyperDrive/HyperBase 依赖大量功能性 storage_handler / hbase.* / hyperdrive.* 映射属性，仅剥离易变统计属性
            if k_clean in INCEPTOR_VOLATILE_TBLPROPERTIES:
                removed.append(k_clean)
                continue
            kept.append(entry)
            continue
        if k_clean not in allowed_keys:
            removed.append(k_clean)
            continue
        if k_clean == "transactional" and v_clean.lower() != "true":
            removed.append(k_clean)
            continue
        if k_clean == "transactional_properties" and not orc_has_txn_true:
            removed.append(k_clean)
            continue
        kept.append(entry)

    # 即使原句是空的 `TBLPROPERTIES ()`，也应干净剥离
    if not removed and entries:
        return sql, []
    if kept:
        replacement = "\nTBLPROPERTIES (\n  " + ",\n  ".join(kept) + "\n)"
    else:
        replacement = ""
    updated = sql[:abs_start] + replacement + sql[close_p:]
    return updated, removed


def _strip_inceptor_location(sql: str) -> Tuple[str, bool]:
    """引号感知地剥离列定义区之后的 `LOCATION '...'` / `LOCATION "..."`（不误伤 COMMENT 正文）."""
    open_col_idx = sql.find("(")
    if open_col_idx == -1:
        return sql, False
    tail_start = _scan_balanced_paren(sql, open_col_idx, backslash_in_dquote=True)
    head = sql[:tail_start]
    tail = sql[tail_start:]

    stripped = False
    while True:
        masked = _mask_sql_literals_and_comments(tail)
        matched_span: Optional[Tuple[int, int]] = None
        for m_kw in re.finditer(r"(?:\s+|(?<=\)))\bLOCATION\b", masked, re.IGNORECASE):
            m_lit = re.match(
                r"^\s*(?:'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.|\"\")*\")",
                tail[m_kw.end() :],
            )
            if m_lit:
                matched_span = (m_kw.start(), m_kw.end() + m_lit.end())
                break
        if matched_span is None:
            break
        tail = tail[: matched_span[0]] + tail[matched_span[1] :]
        stripped = True

    if not stripped:
        return sql, False
    return head + tail, True


def _map_pg_type_to_inceptor(raw_type_clause: str) -> str:
    """将 PG / DWS 单个列定义中的数据类型与约束安全转换为 Inceptor / Hive 合法列定义."""
    clean = raw_type_clause.strip()
    if not clean:
        return ""
    m_col = re.match(rf"^({_IDENT_PART})\s+([\s\S]+)$", clean)
    if not m_col:
        return clean
    raw_ident = m_col.group(1)
    rest = m_col.group(2).strip()

    # 剥离列内联 PG/DWS 约束、默认值、排序规则与身份列（Inceptor/Hive 不支持 DEFAULT nextval / CHECK / UNIQUE 等）
    rest = re.sub(
        r"\bGENERATED\s+(?:ALWAYS|BY\s+DEFAULT)\s+AS\s+IDENTITY(?:\s*\([^\)]*\))?",
        "",
        rest,
        flags=re.IGNORECASE,
    )
    rest = re.sub(
        r"\bGENERATED\s+ALWAYS\s+AS\s*\([^\)]*\)\s*(?:STORED|VIRTUAL)?",
        "",
        rest,
        flags=re.IGNORECASE,
    )
    rest = re.sub(r"\bCOLLATE\s+(?:\"[^\"]+\"|[a-zA-Z0-9_.\"-]+)", "", rest, flags=re.IGNORECASE)
    # 剥离 DEFAULT ...（直到 NOT NULL / NULL / PRIMARY KEY / UNIQUE / CHECK / REFERENCES / CONSTRAINT / COMMENT 或末尾）
    rest = re.sub(
        r"\bDEFAULT\s+[\s\S]*?(?=\b(?:NOT\s+NULL|NULL|PRIMARY\s+KEY|UNIQUE|CHECK|REFERENCES|CONSTRAINT|COMMENT)\b|$)",
        "",
        rest,
        flags=re.IGNORECASE,
    )
    rest = re.sub(r"\bREFERENCES\s+[^\s(]+(?:\s*\([^\)]*\))?(?:\s+ON\s+(?:DELETE|UPDATE)\s+(?:NO\s+ACTION|RESTRICT|CASCADE|SET\s+NULL|SET\s+DEFAULT))*", "", rest, flags=re.IGNORECASE)
    rest = re.sub(r"\bCHECK\s*\([^\)]*\)", "", rest, flags=re.IGNORECASE)
    rest = re.sub(r"\bCONSTRAINT\s+" + _IDENT_PART, "", rest, flags=re.IGNORECASE)
    rest = re.sub(r"\b(?:PRIMARY\s+KEY|UNIQUE|NOT\s+NULL|NULL)\b", "", rest, flags=re.IGNORECASE)
    rest = re.sub(r"::[a-zA-Z0-9_ \"()]+", "", rest)
    rest = re.sub(r"\s+", " ", rest).strip()

    # PG 数组类型（如 text[] / integer[] / varchar(32)[]）统一映射为 STRING，防 Inceptor 语法报错
    if re.search(r"\[\s*\]\s*$", rest):
        rest = "STRING"

    # 精确类型映射（保护列名不被误替，处理 Inceptor VARCHAR/CHAR/DECIMAL 长度与精度红线）
    def _repl_varchar(m: re.Match[str]) -> str:
        if m.group(1):
            ln = int(m.group(1))
            return "STRING" if ln > 65535 else f"VARCHAR({ln})"
        return "STRING"

    def _repl_char(m: re.Match[str]) -> str:
        if m.group(1):
            ln = int(m.group(1))
            if ln > 65535:
                return "STRING"
            if ln > 255:
                return f"VARCHAR({ln})"
            return f"CHAR({ln})"
        return "STRING"

    def _repl_decimal(m: re.Match[str]) -> str:
        if m.group(1):
            p = min(38, int(m.group(1)))
            if m.group(2) is not None:
                s = min(p, int(m.group(2)))
                return f"DECIMAL({p},{s})"
            return f"DECIMAL({p},0)"
        return "DECIMAL(38,10)"

    rest = re.sub(
        r"^(?:character\s+varying|nvarchar2|varchar2|nvarchar|varchar)\b(?:\s*\(\s*(\d+)\s*(?:char|byte)?\s*\))?",
        _repl_varchar,
        rest,
        flags=re.IGNORECASE,
    )
    rest = re.sub(
        r"^(?:character|bpchar|nchar|char)\b(?:\s*\(\s*(\d+)\s*(?:char|byte)?\s*\))?",
        _repl_char,
        rest,
        flags=re.IGNORECASE,
    )
    rest = re.sub(
        r"^(?:numeric|decimal|number)\b(?:\s*\(\s*(\d+)(?:\s*,\s*(\d+))?\s*\))?",
        _repl_decimal,
        rest,
        flags=re.IGNORECASE,
    )
    for pat, repl in (
        (r"^timestamp\b(?:\s*\(\s*\d+\s*\))?\s+(?:without|with)\s+time\s+zone\b", "TIMESTAMP"),
        (r"^timestamp\b(?:\s*\(\s*\d+\s*\))?", "TIMESTAMP"),
        (r"^(?:timestamptz|smalldatetime|datetime)\b", "TIMESTAMP"),
        (r"^time\b(?:\s*\(\s*\d+\s*\))?(?:\s+(?:without|with)\s+time\s+zone\b)?", "STRING"),
        (r"^(?:double\s+precision|binary_double|float8)\b", "DOUBLE"),
        (r"^(?:real|binary_float|float4)\b", "FLOAT"),
        (r"^(?:smallserial|smallint|int2)\b", "SMALLINT"),
        (r"^(?:bigserial|bigint|int8)\b", "BIGINT"),
        (r"^(?:serial|integer|int4|int)\b", "INT"),
        (r"^(?:boolean|bool)\b", "BOOLEAN"),
        (r"^money\b", "DECIMAL(19,4)"),
        (r"^(?:text|clob|nclob|jsonb|json|uuid|xml|inet|cidr|macaddr|interval)\b", "STRING"),
        (r"^(?:bytea\b|blob\b|raw\b(?:\s*\(\s*\d+\s*\))?)", "BINARY"),
    ):
        nxt = re.sub(pat, repl, rest, flags=re.IGNORECASE)
        if nxt != rest:
            rest = nxt
            break

    if not rest:
        rest = "STRING"
    q_ident = _quote_ident(_unquote_ident(raw_ident), "`")
    return f"  {q_ident} {rest}"


def _sanitize_create_table_to_inceptor(
    sql: str,
    *,
    include_partitions: bool,
    notes: List[str],
    target_dialect: str = "INCEPTOR",
) -> str:
    """将 Inceptor/ArgoDB（或跨方言 PG/DWS）CREATE TABLE 清洗为目标 Inceptor/ArgoDB 可执行 DDL."""
    out = sql.strip()
    masked_all = _mask_sql_literals_and_comments(out)
    is_hive_style = bool(
        re.search(
            r"\b(?:STORED\s+AS|ROW\s+FORMAT|TBLPROPERTIES|CLUSTERED\s+BY|PARTITIONED\s+BY|STORED\s+BY|USING\s+HOLODESK)\b"
            r"|^CREATE\s+(?:(?:EXTERNAL|TEMP|TEMPORARY|TRANSACTIONAL)\s+)*HOLODESK\s+TABLE\b",
            masked_all,
            re.IGNORECASE,
        )
        or "`" in out
    )

    if not is_hive_style:
        # 跨方言（如 PG/DWS → Inceptor/ArgoDB）严格语法适配
        out = _strip_common_env_clauses(out, notes)
        for pat, label in (
            (r"^CREATE\s+UNLOGGED\s+TABLE\b", "移除 UNLOGGED 修饰"),
            (r",\s*PARTIAL\s+CLUSTER\s+KEY\s*\([^\)]+\)", "剥离 PARTIAL CLUSTER KEY"),
            (
                r"\s+DISTRIBUTE\s+BY\s+(?:HASH\s*\([^\)]+\)|MODULO\s*\([^\)]+\)|REPLICATION|ROUND\s*ROBIN|RANGE\s*\([^\)]+\)\s*\([^\)]+\)|LIST\s*\([^\)]+\)\s*\([^\)]+\))",
                "剥离 DISTRIBUTE BY",
            ),
            (r"\s+(?:ENABLE|DISABLE)\s+ROW\s+MOVEMENT\s*$", "剥离 ROW MOVEMENT"),
            (r"\s+NOT\s+ENFORCED\b", "剥离 NOT ENFORCED"),
        ):
            repl = "CREATE TABLE" if "UNLOGGED" in pat else ""
            nxt = re.sub(pat, repl, out, flags=re.IGNORECASE)
            if nxt != out:
                out = nxt
                _add_note(notes, label)
        out, stripped_part = strip_dws_inline_partition_clause(out)
        if stripped_part:
            _add_note(notes, "剥离 DWS 内联分区定义")

        # 剥离 PG 声明式 PARTITION BY (RANGE|LIST|HASH) (...)（Inceptor 使用 PARTITIONED BY，不识别 PARTITION BY）
        pg_part_m = _find_regex_outside_quotes(out, r"\s+PARTITION\s+BY\s+(?:RANGE|LIST|HASH)\s*\(")
        while pg_part_m:
            end_p = _scan_balanced_paren(out, pg_part_m.end() - 1)
            out = out[: pg_part_m.start()] + out[end_p:]
            _add_note(notes, "剥离 PG 声明式 PARTITION BY")
            pg_part_m = _find_regex_outside_quotes(out, r"\s+PARTITION\s+BY\s+(?:RANGE|LIST|HASH)\s*\(")

        out = re.sub(r"\s*\bWITH\s*\([^()]*\)", "", out, flags=re.IGNORECASE)

        # 逐列重写列定义区：剔除表级 CONSTRAINT/PRIMARY KEY/UNIQUE/CHECK/FOREIGN KEY，精准映射类型并保护列名
        open_col = out.find("(")
        if open_col != -1:
            close_col = _scan_balanced_paren(out, open_col)
            head_prefix = out[: open_col + 1]
            body = out[open_col + 1 : max(open_col + 1, close_col - 1)]
            tail_suffix = out[close_col:]
            raw_items = _split_top_level_csv_quoted(body)
            skip_heads = ("constraint", "primary", "unique", "check", "foreign", "exclude", "like", "partial")
            mapped_cols: List[str] = []
            dropped_constraints = False
            for item in raw_items:
                c_item = strip_leading_comments(item)
                if not c_item:
                    continue
                m_first = re.match(rf"^({_IDENT_PART})\b", c_item)
                if m_first and not m_first.group(1).startswith(('"', "`")):
                    if _unquote_ident(m_first.group(1)).lower() in skip_heads:
                        dropped_constraints = True
                        continue
                mapped_cols.append(_map_pg_type_to_inceptor(c_item))
            if dropped_constraints:
                _add_note(notes, "剥离 PG/DWS 表级约束 (PRIMARY KEY/UNIQUE/CHECK)")
            if mapped_cols:
                out = head_prefix + "\n" + ",\n".join(mapped_cols) + "\n)" + tail_suffix

        if '"' in out:
            out = _convert_dquotes_to_backticks(out)
        if str(target_dialect or "").upper() == "ARGODB" and not _find_regex_outside_quotes(
            out, r"\bSTORED\s+AS\b"
        ):
            out = out.rstrip() + "\nSTORED AS HOLODESK"
        _add_note(notes, "跨方言适配 Inceptor/Hive 建表语法")
        return out.strip()

    # 原生 Inceptor / ArgoDB DDL 清洗：
    # 1. 先按完整 DDL + TBLPROPERTIES 识别真实存储引擎（HOLODESK / ORC / PARQUET / TEXTFILE / OTHER）
    open_col_idx = out.find("(")
    tail_start = _scan_balanced_paren(out, open_col_idx, backslash_in_dquote=True) if open_col_idx != -1 else 0
    head_part = out[:tail_start]
    tail_part = out[tail_start:]
    tbl_pairs = _extract_inceptor_tblproperties_pairs(tail_part)
    storage_engine = _detect_inceptor_storage_engine(head_part, tail_part, tbl_pairs)

    # 2. Holodesk / ORC 专项标准化：将内部 Java StorageHandler/SerDe/InputFormat/AcidOutputFormat 归一化为便携语法
    if storage_engine == "HOLODESK":
        head_part, tail_part = _normalize_inceptor_holodesk_storage(head_part, tail_part, notes)
        out = head_part + tail_part
    elif storage_engine in ("ORC", "ORC_ACID"):
        head_part, tail_part = _normalize_inceptor_orc_storage(
            head_part,
            tail_part,
            is_acid=(storage_engine == "ORC_ACID"),
            notes=notes,
        )
        out = head_part + tail_part

    # 3. 剥离源集群 LOCATION（避免跨集群指向源 Nameservice 或同集群抢占目录）
    out, stripped_loc = _strip_inceptor_location(out)
    if stripped_loc:
        _add_note(notes, "剥离源集群 LOCATION（由目标库自动分配存储路径）")
        if storage_engine != "HOLODESK" and re.match(r"^\s*CREATE\s+EXTERNAL\s+TABLE\b", out, re.IGNORECASE):
            out = re.sub(
                r"^(\s*CREATE\s+)EXTERNAL\s+(TABLE\b)",
                r"\1\2",
                out,
                count=1,
                flags=re.IGNORECASE,
            )
            _add_note(notes, "已剥离 LOCATION 并移除 EXTERNAL 修饰（转为目标库托管表）")

    # 4. 按存储引擎执行 TBLPROPERTIES 严格白名单净化
    out, removed_props = _filter_inceptor_tblproperties(
        out,
        INCEPTOR_VOLATILE_TBLPROPERTIES,
        storage_engine=storage_engine,
    )
    if removed_props:
        sample = ", ".join(removed_props[:3]) + ("…" if len(removed_props) > 3 else "")
        if storage_engine == "HOLODESK":
            _add_note(notes, f"剥离 Holodesk 集群/内部 TBLPROPERTIES ({sample})，交由目标集群自动初始化")
        else:
            _add_note(notes, f"清理源库非便携 TBLPROPERTIES ({sample})")

    # 5. 按策略可选剥离 PARTITIONED BY / SUBPARTITIONED BY（兼容 Hive、SINGLE VALUE、RANGE / LIST 与二级子分区）
    if not include_partitions:
        open_col = out.find("(")
        if open_col != -1:
            t_start = _scan_balanced_paren(out, open_col, backslash_in_dquote=True)
            head, tail = out[:t_start], out[t_start:]
            stripped_any_part = False
            pm = _find_regex_outside_quotes(
                tail,
                r"\s+PARTITIONED\s+BY\s+(?:(?:RANGE|LIST|SINGLE\s+VALUE|VALUE)\s*)?\(",
            )
            if pm:
                end_p = _scan_balanced_paren(tail, pm.end() - 1, backslash_in_dquote=True)
                # 兼容 RANGE / LIST 分区后紧跟的分区定义括号 (...)
                m_extra = re.match(r"^\s*\(", tail[end_p:])
                if m_extra:
                    end_p = _scan_balanced_paren(tail, end_p + m_extra.end() - 1, backslash_in_dquote=True)
                tail = tail[: pm.start()] + tail[end_p:]
                stripped_any_part = True

            # 同步剥离紧随其后或独立的 SUBPARTITIONED BY (...) [(...) | PARTITIONS N]
            while True:
                sm = _find_regex_outside_quotes(
                    tail,
                    r"\s+SUBPARTITIONED\s+BY\s+(?:(?:RANGE|LIST|SINGLE\s+VALUE|VALUE|HASH)\s*)?\(",
                )
                if not sm:
                    break
                end_s = _scan_balanced_paren(tail, sm.end() - 1, backslash_in_dquote=True)
                m_sub_extra = re.match(r"^\s*\(", tail[end_s:])
                if m_sub_extra:
                    end_s = _scan_balanced_paren(tail, end_s + m_sub_extra.end() - 1, backslash_in_dquote=True)
                else:
                    m_sub_cnt = re.match(r"^\s*PARTITIONS\s+\d+\b", tail[end_s:], re.IGNORECASE)
                    if m_sub_cnt:
                        end_s += m_sub_cnt.end()
                tail = tail[: sm.start()] + tail[end_s:]
                stripped_any_part = True

            if stripped_any_part:
                out = head + tail
                _add_note(notes, "按策略剥离 PARTITIONED BY / SUBPARTITIONED BY 分区定义")

    # 压缩因剥离 LOCATION / TBLPROPERTIES 产生的连续空行
    out = re.sub(r"\n[ \t]*\n+", "\n", out)
    return out.strip()


def _has_unquoted_backtick(sql: str) -> bool:
    """仅当反引号 `` ` `` 出现在 SQL 注释与引号/美元字面量外部（顶层标识符位置）时返回 True."""
    s = str(sql or "")
    n = len(s)
    i = 0
    in_sq = False
    in_dq = False
    in_line_cmt = False
    block_depth = 0
    dollar_tag: Optional[str] = None
    while i < n:
        ch = s[i]
        ch2 = s[i : i + 2]
        if in_line_cmt:
            if ch == "\n":
                in_line_cmt = False
            i += 1
            continue
        if block_depth > 0:
            if ch2 == "/*":
                block_depth += 1
                i += 2
            elif ch2 == "*/":
                block_depth -= 1
                i += 2
            else:
                i += 1
            continue
        if dollar_tag is not None:
            if s.startswith(dollar_tag, i):
                i += len(dollar_tag)
                dollar_tag = None
            else:
                i += 1
            continue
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
        if in_dq:
            if ch == '"':
                if i + 1 < n and s[i + 1] == '"':
                    i += 2
                    continue
                in_dq = False
            i += 1
            continue
        if ch2 == "--":
            in_line_cmt = True
            i += 2
        elif ch2 == "/*":
            block_depth = 1
            i += 2
        elif ch == "'":
            in_sq = True
            i += 1
        elif ch == '"':
            in_dq = True
            i += 1
        elif ch == "$":
            m_tag = re.match(r"\$(?:[a-zA-Z_][a-zA-Z0-9_]*)?\$", s[i:])
            if m_tag:
                dollar_tag = m_tag.group(0)
                i += len(dollar_tag)
            else:
                i += 1
        elif ch == "`":
            return True
        else:
            i += 1
    return False


def _is_inceptor_hive_create_table(sql: str) -> bool:
    """判定 CREATE TABLE 语句是否源自 Inceptor/Hive/ArgoDB 语法（对原生 PG/DWS DDL 零误判）."""
    if _has_unquoted_backtick(sql):
        return True
    masked = _mask_sql_literals_and_comments(sql)
    return bool(
        re.search(
            r"\b(?:STORED\s+AS|STORED\s+BY|ROW\s+FORMAT|TBLPROPERTIES|CLUSTERED\s+BY|PARTITIONED\s+BY|USING\s+HOLODESK)\b"
            r"|^CREATE\s+(?:(?:EXTERNAL|TEMP|TEMPORARY|TRANSACTIONAL)\s+)*HOLODESK\s+TABLE\b"
            r"|^CREATE\s+(?:EXTERNAL\s+)?TRANSACTIONAL\s+TABLE\b"
            r"|^CREATE\s+EXTERNAL\s+TABLE\b",
            masked,
            re.IGNORECASE,
        )
    )


def _unescape_hive_single_quoted(raw_literal: str) -> str:
    """将 Hive/Inceptor 单引号字符串内容安全反转为纯文本."""
    s = str(raw_literal or "")
    s = s.replace("\\'", "'").replace("''", "'").replace("\\\\", "\\")
    return s


def _pg_quote_literal(val: str) -> str:
    return "'" + str(val or "").replace("'", "''") + "'"


def _map_inceptor_col_to_pg_dws(raw_col_clause: str) -> Optional[Tuple[str, str, str]]:
    """将单条 Inceptor/Hive 列定义转换为 (raw_col_name, pg_dws_col_def, extracted_comment)."""
    clean = strip_leading_comments(raw_col_clause).strip()
    if not clean:
        return None
    m_col = re.match(rf"^({_IDENT_PART})\s+([\s\S]+)$", clean)
    if not m_col:
        return None
    raw_ident = m_col.group(1)
    col_name = _unquote_ident(raw_ident)
    if not col_name:
        return None
    skip_heads = ("constraint", "primary", "unique", "check", "foreign", "index", "key", "shard", "like")
    if not raw_ident.startswith(("`", '"')) and col_name.lower() in skip_heads:
        return None

    rest = m_col.group(2).strip()
    # 提取并剥离列内联 COMMENT '...'
    col_comment = ""
    m_cmt = re.search(r"\bCOMMENT\s+'((?:[^'\\]|\\.|'')*)'", rest, re.IGNORECASE)
    if m_cmt:
        col_comment = _unescape_hive_single_quoted(m_cmt.group(1))
        rest = (rest[: m_cmt.start()] + " " + rest[m_cmt.end() :]).strip()

    has_not_null = bool(re.search(r"\bNOT\s+NULL\b", rest, re.IGNORECASE))
    # 剥离 Inceptor/Hive 列修饰符（保留核心类型）
    rest = re.sub(r"\b(?:NOT\s+NULL|NULL|NOT\s+ENFORCED|ENABLE|DISABLE|VALIDATE|NOVALIDATE|RELY|NORELY)\b", "", rest, flags=re.IGNORECASE)
    rest = re.sub(r"\bDEFAULT\s+[\s\S]*$", "", rest, flags=re.IGNORECASE)
    rest = re.sub(r"\s+", " ", rest).strip()

    # 复杂嵌套类型统一映射为 text（PG/DWS 通用安全）
    if re.match(r"^(?:array|map|struct|uniontype)\s*<", rest, re.IGNORECASE):
        pg_type = "text"
    else:
        pg_type = rest
        for pat, repl in (
            (r"^string\b", "text"),
            (r"^tinyint\b", "smallint"),
            (r"^smallint\b", "smallint"),
            (r"^(?:int|integer)\b", "integer"),
            (r"^bigint\b", "bigint"),
            (r"^float\b", "real"),
            (r"^double(?:\s+precision)?\b", "double precision"),
            (r"^(?:decimal|numeric|number)\s*(\(\s*\d+(?:\s*,\s*\d+)?\s*\))", r"numeric\1"),
            (r"^(?:decimal|numeric|number)\b", "numeric"),
            (r"^(?:nvarchar2?|varchar2?)\s*(\(\s*\d+\s*\))", r"character varying\1"),
            (r"^(?:nvarchar2?|varchar2?)\b", "text"),
            (r"^(?:nchar|char)\s*(\(\s*\d+\s*\))", r"character\1"),
            (r"^(?:nchar|char)\b", "character(1)"),
            (r"^(?:boolean|bool)\b", "boolean"),
            (r"^(?:timestamp|datetime)\b(?:\s*\(\s*\d+\s*\))?", "timestamp without time zone"),
            (r"^date\b", "date"),
            (r"^(?:binary|varbinary|blob)\b", "bytea"),
        ):
            nxt = re.sub(pat, repl, pg_type, flags=re.IGNORECASE)
            if nxt != pg_type:
                pg_type = nxt
                break
        if not pg_type:
            pg_type = "text"

    nn_sql = " NOT NULL" if has_not_null else ""
    q_col = _quote_ident(col_name, '"')
    col_sql = f"    {q_col} {pg_type}{nn_sql}"
    return (col_name, col_sql, col_comment)


def _convert_inceptor_create_table_to_pg_dws(
    sql: str,
    *,
    target_dialect: str,
    include_comments: bool,
    notes: List[str],
) -> Tuple[str, List[str]]:
    """将 Inceptor/Hive/ArgoDB CREATE TABLE 跨方言清洗为 PG / DWS / SQLite 可执行建表语句及 COMMENT ON 语句."""
    head_clean = strip_leading_comments(sql).strip()
    open_col = head_clean.find("(")
    if open_col == -1:
        return head_clean, []
    close_col = _scan_balanced_paren(head_clean, open_col, backslash_in_dquote=True)
    if close_col <= open_col:
        return head_clean, []

    prefix = head_clean[:open_col]
    col_body = head_clean[open_col + 1 : max(open_col + 1, close_col - 1)]
    tail = head_clean[close_col:]

    # 1. 提取表名（支持 `db.tbl`、`db`.`tbl`、db.tbl、tbl）
    m_tgt = re.search(
        rf"\bTABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?({_IDENT_PART})(?:\s*\.\s*({_IDENT_PART}))?",
        prefix,
        re.IGNORECASE,
    )
    sch_name = ""
    tbl_name = ""
    if m_tgt:
        if m_tgt.group(2):
            sch_name = _unquote_ident(m_tgt.group(1))
            tbl_name = _unquote_ident(m_tgt.group(2))
        else:
            raw_t1 = m_tgt.group(1)
            unq_t1 = _unquote_ident(raw_t1)
            if len(raw_t1) >= 2 and raw_t1[0] == "`" and raw_t1[-1] == "`" and "." in unq_t1:
                sch_name, tbl_name = [p.strip() for p in unq_t1.split(".", 1)]
            else:
                tbl_name = unq_t1
    if not tbl_name:
        return head_clean, []

    if sch_name and target_dialect != "SQLITE":
        q_sch = _quote_ident(sch_name, '"')
        q_tbl = _quote_ident(tbl_name, '"')
        fq_tbl = f"{q_sch}.{q_tbl}"
    else:
        fq_tbl = _quote_ident(tbl_name, '"')

    # 2. 解析主列定义
    col_defs: List[str] = []
    seen_cols: set[str] = set()
    col_comments: List[Tuple[str, str]] = []
    for raw_item in _split_top_level_csv_quoted(col_body):
        mapped = _map_inceptor_col_to_pg_dws(raw_item)
        if not mapped:
            continue
        cname, cdef, ccmt = mapped
        if cname.lower() not in seen_cols:
            seen_cols.add(cname.lower())
            col_defs.append(cdef)
            if ccmt:
                col_comments.append((cname, ccmt))

    # 3. 提取表级 COMMENT '...'（位于主列定义之后、PARTITIONED BY 之前，注意 _find_regex_outside_quotes 会将引号串替换为空格，故不可带尾部 \s+）
    table_comment = ""
    m_part_pos = _find_regex_outside_quotes(
        tail, r"\bPARTITIONED\s+BY\s+(?:(?:RANGE|LIST|SINGLE\s+VALUE|VALUE)\s*)?\("
    )
    tail_for_tcmt = tail[: m_part_pos.start()] if m_part_pos else tail
    m_tcmt = _find_regex_outside_quotes(tail_for_tcmt, r"\bCOMMENT\b")
    if m_tcmt:
        m_lit = re.match(r"^\s*'((?:[^'\\]|\\.|'')*)'", tail_for_tcmt[m_tcmt.end() :])
        if m_lit:
            table_comment = _unescape_hive_single_quoted(m_lit.group(1))

    # 4. 合并 Hive/Inceptor 独立分区列（如 PARTITIONED BY (biz_dt STRING)）到 PG/DWS 主列中防丢列
    m_part = _find_regex_outside_quotes(
        tail, r"\bPARTITIONED\s+BY\s+(?:(?:RANGE|LIST|SINGLE\s+VALUE|VALUE)\s*)?\("
    )
    merged_part_cols: List[str] = []
    if m_part:
        p_open = m_part.end() - 1
        p_close = _scan_balanced_paren(tail, p_open, backslash_in_dquote=True)
        p_body = tail[p_open + 1 : max(p_open + 1, p_close - 1)]
        for p_item in _split_top_level_csv_quoted(p_body):
            mapped_p = _map_inceptor_col_to_pg_dws(p_item)
            if not mapped_p:
                continue
            pname, pdef, pcmt = mapped_p
            if pname.lower() not in seen_cols:
                seen_cols.add(pname.lower())
                col_defs.append(pdef)
                merged_part_cols.append(pname)
                if pcmt:
                    col_comments.append((pname, pcmt))
        _add_note(notes, "剥离 Inceptor PARTITIONED BY（已将独立分区列合入主表列）" if merged_part_cols else "剥离 Inceptor PARTITIONED BY")

    # 5. 记录剥离的 Hive/Inceptor 存储子句
    masked_tail = _mask_sql_literals_and_comments(tail)
    for kw_pat, note_lbl in (
        (r"\b(?:STORED\s+AS|STORED\s+BY|USING\s+HOLODESK)\b", "剥离 Inceptor STORED AS/BY"),
        (r"\bTBLPROPERTIES\b", "剥离 Inceptor TBLPROPERTIES"),
        (r"\bCLUSTERED\s+BY\b", "剥离 Inceptor CLUSTERED BY"),
        (r"\bROW\s+FORMAT\b", "剥离 Inceptor ROW FORMAT"),
        (r"\bLOCATION\b", "剥离 Inceptor LOCATION"),
    ):
        if re.search(kw_pat, masked_tail, re.IGNORECASE):
            _add_note(notes, note_lbl)

    create_sql = f"CREATE TABLE {fq_tbl} (\n" + ",\n".join(col_defs) + "\n)"
    _add_note(notes, f"跨方言适配 Inceptor→{target_dialect} 建表语法")

    extra_comments: List[str] = []
    if include_comments and target_dialect in ("POSTGRESQL", "DWS"):
        if table_comment:
            extra_comments.append(f"COMMENT ON TABLE {fq_tbl} IS {_pg_quote_literal(table_comment)}")
        for cname, ccmt in col_comments:
            q_cname = _quote_ident(cname, '"')
            extra_comments.append(
                f"COMMENT ON COLUMN {fq_tbl}.{q_cname} IS {_pg_quote_literal(ccmt)}"
            )
        if extra_comments:
            _add_note(notes, f"转换 Inceptor 内联注释为 {len(extra_comments)} 条 COMMENT ON")

    if target_dialect == "SQLITE":
        create_sql = _sanitize_create_table_to_sqlite(create_sql, notes)
        extra_comments = []

    return create_sql, extra_comments


def _sanitize_create_table_to_sqlite(sql: str, notes: List[str]) -> str:
    """将 PG/DWS/SQLite CREATE TABLE 适配为 SQLite 可执行语法（用于离线沙箱与本地测试）."""
    out = _sanitize_create_table_to_pg(sql, pg_ver_num=160000, notes=notes)
    out = re.sub(r"^CREATE\s+UNLOGGED\s+TABLE\b", "CREATE TABLE", out, flags=re.IGNORECASE)
    out = re.sub(r"\s+PARTITION\s+BY\s+(?:RANGE|LIST|HASH)\s*\([^\)]+\)\s*$", "", out, flags=re.IGNORECASE)
    out = re.sub(r"\s*\bWITH\s*\([^()]*\)", "", out, flags=re.IGNORECASE)
    out = re.sub(r"\bGENERATED\s+(?:ALWAYS|BY\s+DEFAULT)\s+AS\s+IDENTITY(?:\s*\([^\)]*\))?", "", out, flags=re.IGNORECASE)
    out = re.sub(r"\b(?:smallserial|serial|bigserial)\b", "INTEGER", out, flags=re.IGNORECASE)
    out = re.sub(r"\bcharacter\s+varying(?:\s*\(\s*\d+\s*\))?", "TEXT", out, flags=re.IGNORECASE)
    out = re.sub(r"\btimestamp(?:\s*\(\s*\d+\s*\))?\s+(?:without|with)\s+time\s+zone\b", "TEXT", out, flags=re.IGNORECASE)
    out = re.sub(r"\bdouble\s+precision\b", "REAL", out, flags=re.IGNORECASE)
    out = re.sub(r"::[a-zA-Z0-9_ \"()]+", "", out)
    return out.strip()


def _sanitize_create_index(sql: str, *, target_dialect: str, notes: List[str]) -> str:
    out = re.sub(r'\s+TABLESPACE\s+("[^"]+"|[a-zA-Z0-9_\'\.]+)', "", sql, flags=re.IGNORECASE)
    if out != sql:
        _add_note(notes, "剥离索引 TABLESPACE")

    if target_dialect == "DWS":
        nxt = re.sub(r"\s+INCLUDE\s*\([^\)]+\)", "", out, flags=re.IGNORECASE)
        if nxt != out:
            out = nxt
            _add_note(notes, "剥离索引 INCLUDE 子句")
        nxt = re.sub(r"\s+NULLS\s+NOT\s+DISTINCT\b", "", out, flags=re.IGNORECASE)
        if nxt != out:
            out = nxt
            _add_note(notes, "剥离索引 NULLS NOT DISTINCT")
    elif target_dialect == "SQLITE":
        out = re.sub(r"\s+USING\s+[a-zA-Z0-9_]+\b", "", out, flags=re.IGNORECASE)
        out = re.sub(r"\s+INCLUDE\s*\([^\)]+\)", "", out, flags=re.IGNORECASE)
        out = re.sub(r"\s+NULLS\s+NOT\s+DISTINCT\b", "", out, flags=re.IGNORECASE)
        out = re.sub(r"\s+LOCAL\s*\([^\)]*(?:\([^\)]*\)[^\)]*)*\)\s*$", "", out, flags=re.IGNORECASE)
        out = re.sub(r"\s+(?:LOCAL|GLOBAL)\s*$", "", out, flags=re.IGNORECASE)
        out = re.sub(r"\s*\bWITH\s*\([^()]*\)", "", out, flags=re.IGNORECASE)
        if not re.search(r"\bIF\s+NOT\s+EXISTS\b", out, re.IGNORECASE):
            out = re.sub(r"^(CREATE\s+(?:UNIQUE\s+)?INDEX)\s+", r"\1 IF NOT EXISTS ", out, count=1, flags=re.IGNORECASE)
    else:
        # Native PostgreSQL
        nxt = re.sub(r"\bUSING\s+(?:psort|cbtree|ubtree)\b", "USING btree", out, flags=re.IGNORECASE)
        if nxt != out:
            out = nxt
            _add_note(notes, "DWS 索引类型转为 btree")
        nxt = re.sub(r"\bUSING\s+cgin\b", "USING gin", out, flags=re.IGNORECASE)
        if nxt != out:
            out = nxt
            _add_note(notes, "DWS cgin 索引转为 gin")
        for pat in (
            r"\s+LOCAL\s*\([^\)]*(?:\([^\)]*\)[^\)]*)*\)\s*$",
            r"\s+(?:LOCAL|GLOBAL)\s*$",
            r"\s+(?:LOCAL|GLOBAL)\s+(?=TABLESPACE|WITH|WHERE)",
        ):
            nxt = re.sub(pat, " " if "TABLESPACE" in pat else "", out, flags=re.IGNORECASE)
            if nxt != out:
                out = nxt
                _add_note(notes, "剥离 DWS LOCAL/GLOBAL 索引修饰")
    return out.strip()


def sanitize_ddl_for_target(
    ddl_content: str,
    *,
    target_dialect: str,
    target_pg_ver_num: int = 160000,
    target_has_jsonb: bool = True,
    source_schema: str = "",
    target_schema: str = "",
    include_comments: bool = True,
    include_indexes: bool = True,
    include_foreign_keys: bool = True,
    include_partitions: bool = True,
) -> SanitizedDdlPlan:
    """将源表 DDL 文本按目标数据库方言与同步策略清洗为结构化可执行计划."""
    norm_target = str(target_dialect or "POSTGRESQL").strip().upper()
    if norm_target in ("PG", "POSTGRES", "PGSQL"):
        norm_target = "POSTGRESQL"
    elif norm_target in ("TRANSWARP_INCEPTOR", "TDH", "HIVE"):
        norm_target = "INCEPTOR"
    elif norm_target == "HOLODESK":
        norm_target = "ARGODB"
    is_inceptor_target = norm_target in INCEPTOR_DIALECTS

    stmts = split_sql_statements(ddl_content, backslash_escapes=is_inceptor_target)
    plan = SanitizedDdlPlan()
    eff_source_schema = str(source_schema or "").strip()
    eff_target_schema = str(target_schema or "").strip() or eff_source_schema
    auto_qualified = False

    for raw_stmt in stmts:
        kind = classify_ddl_statement(raw_stmt)
        if kind == "EMPTY":
            continue

        if kind == "SET_SEARCH_PATH":
            parsed_sp = extract_schema_from_set_search_path(raw_stmt)
            if parsed_sp:
                if not eff_source_schema:
                    eff_source_schema = parsed_sp
                if not eff_target_schema:
                    eff_target_schema = parsed_sp
            plan.skipped_stmts.append(("跳过 SET search_path", raw_stmt))
            continue

        if kind == "COMMENT":
            if not include_comments or norm_target == "SQLITE" or is_inceptor_target:
                reason = (
                    "Inceptor 表/列注释内联于 CREATE TABLE，跳过 PG COMMENT ON"
                    if is_inceptor_target
                    else ("SQLite 不支持 COMMENT ON" if norm_target == "SQLITE" else "已关闭注释同步")
                )
                plan.skipped_stmts.append((reason, raw_stmt))
                if norm_target == "SQLITE":
                    _add_note(plan.transformations, "跳过 COMMENT ON (SQLite)")
                elif is_inceptor_target:
                    _add_note(plan.transformations, "跳过 PG COMMENT ON (Inceptor)")
                continue
            cleaned = strip_leading_comments(raw_stmt)
            remapped = rewrite_statement_schema(
                cleaned, kind, eff_source_schema, eff_target_schema, target_dialect=norm_target
            )
            if remapped != cleaned and eff_source_schema.lower() == eff_target_schema.lower():
                auto_qualified = True
            plan.executable_stmts.append((kind, remapped))
            continue

        if kind == "FOREIGN_KEY":
            if not include_foreign_keys or norm_target == "SQLITE" or is_inceptor_target:
                reason = (
                    "Inceptor 不支持延迟 ALTER TABLE ADD FOREIGN KEY"
                    if is_inceptor_target
                    else ("SQLite 不支持 ALTER TABLE ADD FOREIGN KEY" if norm_target == "SQLITE" else "已关闭外键同步")
                )
                plan.skipped_stmts.append((reason, raw_stmt))
                if is_inceptor_target:
                    _add_note(plan.transformations, "跳过外键约束 (Inceptor)")
                continue
            cleaned = strip_leading_comments(raw_stmt)
            remapped = rewrite_statement_schema(
                cleaned, kind, eff_source_schema, eff_target_schema, target_dialect=norm_target
            )
            if remapped != cleaned and eff_source_schema.lower() == eff_target_schema.lower():
                auto_qualified = True
            plan.deferred_fk_stmts.append(remapped)
            continue

        if kind == "PARTITION_OF":
            if not include_partitions or norm_target in ("DWS", "SQLITE") or is_inceptor_target:
                reason = (
                    f"{norm_target} 不支持 PG 声明式 PARTITION OF"
                    if (norm_target in ("DWS", "SQLITE") or is_inceptor_target)
                    else "已关闭声明式子分区同步"
                )
                plan.skipped_stmts.append((reason, raw_stmt))
                _add_note(plan.transformations, f"跳过声明式子分区 ({norm_target})")
                continue
            cleaned = strip_leading_comments(raw_stmt)
            cleaned = re.sub(r'\s+TABLESPACE\s+("[^"]+"|[a-zA-Z0-9_\'\.]+)', "", cleaned, flags=re.IGNORECASE)
            remapped = rewrite_statement_schema(
                cleaned, kind, eff_source_schema, eff_target_schema, target_dialect=norm_target
            )
            if remapped != cleaned and eff_source_schema.lower() == eff_target_schema.lower():
                auto_qualified = True
            plan.executable_stmts.append((kind, remapped))
            continue

        if kind == "CREATE_TABLE":
            cleaned = strip_leading_comments(raw_stmt)
            extra_comment_stmts: List[str] = []
            if is_inceptor_target:
                cleaned = _sanitize_create_table_to_inceptor(
                    cleaned,
                    include_partitions=include_partitions,
                    notes=plan.transformations,
                    target_dialect=norm_target,
                )
            elif _is_inceptor_hive_create_table(cleaned):
                cleaned, extra_comment_stmts = _convert_inceptor_create_table_to_pg_dws(
                    cleaned,
                    target_dialect=norm_target,
                    include_comments=include_comments,
                    notes=plan.transformations,
                )
            elif norm_target == "DWS":
                cleaned = _sanitize_create_table_to_dws(cleaned, has_jsonb=target_has_jsonb, notes=plan.transformations)
            elif norm_target == "SQLITE":
                cleaned = _sanitize_create_table_to_sqlite(cleaned, notes=plan.transformations)
            else:
                cleaned = _sanitize_create_table_to_pg(cleaned, pg_ver_num=target_pg_ver_num, notes=plan.transformations)
            remapped = rewrite_statement_schema(
                cleaned, kind, eff_source_schema, eff_target_schema, target_dialect=norm_target
            )
            if remapped != cleaned and eff_source_schema.lower() == eff_target_schema.lower():
                auto_qualified = True
            plan.executable_stmts.append((kind, remapped))
            for c_stmt in extra_comment_stmts:
                c_remapped = rewrite_statement_schema(
                    c_stmt, "COMMENT", eff_source_schema, eff_target_schema, target_dialect=norm_target
                )
                plan.executable_stmts.append(("COMMENT", c_remapped))
            continue

        if kind == "CREATE_INDEX":
            if not include_indexes or is_inceptor_target:
                reason = "Inceptor 跳过通用 CREATE INDEX 语句" if is_inceptor_target else "已关闭索引同步"
                plan.skipped_stmts.append((reason, raw_stmt))
                if is_inceptor_target:
                    _add_note(plan.transformations, "跳过 CREATE INDEX (Inceptor)")
                continue
            cleaned = strip_leading_comments(raw_stmt)
            cleaned = _sanitize_create_index(cleaned, target_dialect=norm_target, notes=plan.transformations)
            remapped = rewrite_statement_schema(
                cleaned, kind, eff_source_schema, eff_target_schema, target_dialect=norm_target
            )
            if remapped != cleaned and eff_source_schema.lower() == eff_target_schema.lower():
                auto_qualified = True
            plan.executable_stmts.append((kind, remapped))
            continue

        # OTHER
        cleaned = strip_leading_comments(raw_stmt)
        if cleaned:
            remapped = rewrite_statement_schema(
                cleaned, kind, eff_source_schema, eff_target_schema, target_dialect=norm_target
            )
            if remapped != cleaned and eff_source_schema.lower() == eff_target_schema.lower():
                auto_qualified = True
            plan.executable_stmts.append((kind, remapped))

    if plan.deferred_fk_stmts:
        _add_note(plan.transformations, f"延迟 {len(plan.deferred_fk_stmts)} 条外键至 Pass 2")
    if eff_source_schema and eff_target_schema and eff_source_schema.lower() != eff_target_schema.lower():
        _add_note(plan.transformations, f"Schema 映射 {eff_source_schema}→{eff_target_schema}")
    elif auto_qualified and eff_target_schema and norm_target != "SQLITE":
        _add_note(plan.transformations, f"补齐 Schema 前缀 ({eff_target_schema})")

    preview_parts: List[str] = [f"{sql};" for _, sql in plan.executable_stmts]
    if plan.deferred_fk_stmts:
        preview_parts.append("-- [Pass 2 延迟外键约束]")
        preview_parts.extend(f"{fk};" for fk in plan.deferred_fk_stmts)
    plan.preview_sql = "\n\n".join(preview_parts)
    return plan


def make_safe_backup_name(
    orig_name: str,
    suffix: str,
    existing_names_lower: set[str],
    *,
    max_bytes: int = 63,
) -> str:
    """生成严格 <= 63 UTF-8 字节且无目录冲突的备份对象名（精确复刻 rdam.ddl_sync 算法）."""
    raw_orig = str(orig_name or "tbl")
    raw_suf = str(suffix or "_bak")
    attempt = 0
    while attempt < 10000:
        cand_suffix = raw_suf if attempt == 0 else f"{raw_suf}_{attempt}"
        full_cand = raw_orig + cand_suffix
        if len(full_cand.encode("utf-8")) <= max_bytes:
            cand_name = full_cand
        else:
            cand_hash = "_" + hashlib.md5(raw_orig.encode("utf-8")).hexdigest()[:6]
            tail = cand_hash + cand_suffix
            max_base_bytes = max(1, max_bytes - len(tail.encode("utf-8")))
            base = raw_orig
            while len(base.encode("utf-8")) > max_base_bytes and len(base) > 0:
                base = base[:-1]
            cand_name = base + tail
        if cand_name.lower() not in existing_names_lower:
            existing_names_lower.add(cand_name.lower())
            return cand_name
        attempt += 1
    raise RuntimeError(f"无法为对象 [{orig_name}] 分配唯一的 {max_bytes} 字节安全备份名")


def build_restore_column_select_expr(
    old_col: str,
    old_type: str,
    new_type: str,
    *,
    target_dialect: str,
    quote_fn: Callable[[str], str],
) -> Tuple[str, bool]:
    """为数据回插构造类型安全的 SELECT 投影表达式，返回 (expr_sql, type_changed)."""
    q_old = quote_fn(old_col)
    o_low = str(old_type or "").strip().lower()
    n_low = str(new_type or "").strip().lower()
    if not n_low or o_low == n_low:
        return q_old, False

    norm_d = str(target_dialect or "POSTGRESQL").strip().upper()
    if norm_d == "SQLITE":
        return q_old, True
    if norm_d in INCEPTOR_DIALECTS:
        return f"CAST({q_old} AS {new_type})", True

    if n_low == "date":
        return f"NULLIF(trim({q_old}::text), '')::date", True

    if (
        o_low.startswith("text")
        or o_low.startswith("character varying")
        or o_low.startswith("character(")
        or o_low == "character"
        or o_low.startswith("varchar")
        or o_low.startswith("char")
    ):
        return f"NULLIF(trim({q_old}::text), '')::{new_type}", True

    return f"{q_old}::{new_type}", True


def extract_ddl_column_names(ddl_content: str) -> List[str]:
    """轻量解析 CREATE TABLE (...) 中的顶层物理列名，供 Step 2 预检对比目标表现有列."""
    for raw_stmt in split_sql_statements(ddl_content):
        if classify_ddl_statement(raw_stmt) != "CREATE_TABLE":
            continue
        head = strip_leading_comments(raw_stmt)
        open_idx = head.find("(")
        if open_idx == -1:
            continue
        close_idx = _scan_balanced_paren(head, open_idx)
        body = head[open_idx + 1 : max(open_idx + 1, close_idx - 1)]
        # 按顶层逗号切分列定义与表级约束
        parts: List[str] = []
        buf: List[str] = []
        depth = 0
        in_sq = False
        in_dq = False
        in_bt = False
        i = 0
        while i < len(body):
            ch = body[i]
            if in_sq:
                buf.append(ch)
                if ch == "\\":
                    if i + 1 < len(body):
                        buf.append(body[i + 1])
                        i += 2
                        continue
                elif ch == "'":
                    if i + 1 < len(body) and body[i + 1] == "'":
                        buf.append("'")
                        i += 2
                        continue
                    in_sq = False
            elif in_dq:
                buf.append(ch)
                if ch == '"':
                    if i + 1 < len(body) and body[i + 1] == '"':
                        buf.append('"')
                        i += 2
                        continue
                    in_dq = False
            elif in_bt:
                buf.append(ch)
                if ch == "`":
                    if i + 1 < len(body) and body[i + 1] == "`":
                        buf.append("`")
                        i += 2
                        continue
                    in_bt = False
            else:
                if ch == "'":
                    in_sq = True
                    buf.append(ch)
                elif ch == '"':
                    in_dq = True
                    buf.append(ch)
                elif ch == "`":
                    in_bt = True
                    buf.append(ch)
                elif ch == "(":
                    depth += 1
                    buf.append(ch)
                elif ch == ")":
                    depth = max(0, depth - 1)
                    buf.append(ch)
                elif ch == "," and depth == 0:
                    parts.append("".join(buf).strip())
                    buf = []
                else:
                    buf.append(ch)
            i += 1
        if buf:
            parts.append("".join(buf).strip())

        cols: List[str] = []
        skip_heads = ("constraint", "primary", "unique", "check", "foreign", "exclude", "like", "partial")
        for item in parts:
            clean = strip_leading_comments(item)
            if not clean:
                continue
            m = re.match(rf"^({_IDENT_PART})\s+", clean)
            if not m:
                continue
            ident = _unquote_ident(m.group(1))
            if ident.lower() in skip_heads and not m.group(1).startswith(('"', "`")):
                continue
            if ident and ident not in cols:
                cols.append(ident)
        # 兼容 Hive/Inceptor 独立分区列（含 SINGLE VALUE / RANGE / LIST 分区键）
        tail_after_cols = head[close_idx:]
        m_part = _find_regex_outside_quotes(
            tail_after_cols,
            r"\bPARTITIONED\s+BY\s+(?:(?:RANGE|LIST|SINGLE\s+VALUE|VALUE)\s*)?\(",
        )
        if m_part:
            p_open = m_part.end() - 1
            p_close = _scan_balanced_paren(tail_after_cols, p_open, backslash_in_dquote=True)
            p_body = tail_after_cols[p_open + 1 : max(p_open + 1, p_close - 1)]
            seen_low = {c.lower() for c in cols}
            part_skip = {"partition", "values", "less", "than", "in", "maxvalue", "default", "constraint"}
            for p_item in _split_top_level_csv_quoted(p_body):
                p_clean = strip_leading_comments(p_item)
                mp = re.match(rf"^({_IDENT_PART})(?:\s+|$)", p_clean)
                if not mp:
                    continue
                p_ident = _unquote_ident(mp.group(1))
                if p_ident and p_ident.lower() not in part_skip and p_ident.lower() not in seen_low:
                    seen_low.add(p_ident.lower())
                    cols.append(p_ident)
        return cols
    return []


def extract_table_target_from_statement(stmt: str, default_schema: str = "public") -> Tuple[str, str]:
    """从 CREATE TABLE / PARTITION OF / INDEX / COMMENT / ALTER TABLE 语句中提取 (schema, table)."""
    kind = classify_ddl_statement(stmt)
    head = strip_leading_comments(stmt)
    if kind in ("CREATE_TABLE", "PARTITION_OF"):
        m = re.search(
            rf"^CREATE\s+(?:(?:EXTERNAL|UNLOGGED|GLOBAL\s+TEMP|TEMP|TEMPORARY|TRANSACTIONAL|HOLODESK)\s+)*TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?({_IDENT_PART})(?:\s*\.\s*({_IDENT_PART}))?",
            head,
            re.IGNORECASE,
        )
        if m:
            if m.group(2):
                return _unquote_ident(m.group(1)), _unquote_ident(m.group(2))
            tok1 = m.group(1)
            unq1 = _unquote_ident(tok1)
            if len(tok1) >= 2 and tok1[0] == "`" and tok1[-1] == "`" and "." in unq1:
                s_p, t_p = unq1.split(".", 1)
                if s_p.strip() and t_p.strip():
                    return s_p.strip(), t_p.strip()
            return default_schema, unq1
    elif kind == "CREATE_INDEX":
        m = re.search(
            rf"\bON\s+(?:ONLY\s+)?({_IDENT_PART})(?:\s*\.\s*({_IDENT_PART}))?",
            head,
            re.IGNORECASE,
        )
        if m:
            if m.group(2):
                return _unquote_ident(m.group(1)), _unquote_ident(m.group(2))
            tok1 = m.group(1)
            unq1 = _unquote_ident(tok1)
            if len(tok1) >= 2 and tok1[0] == "`" and tok1[-1] == "`" and "." in unq1:
                s_p, t_p = unq1.split(".", 1)
                if s_p.strip() and t_p.strip():
                    return s_p.strip(), t_p.strip()
            return default_schema, unq1
    elif kind == "COMMENT":
        m = re.search(
            rf"^COMMENT\s+ON\s+(?:TABLE|COLUMN)\s+({_IDENT_PART})(?:\s*\.\s*({_IDENT_PART}))?(?:\s*\.\s*({_IDENT_PART}))?",
            head,
            re.IGNORECASE,
        )
        if m:
            if head.upper().startswith("COMMENT ON COLUMN"):
                if m.group(3):
                    return _unquote_ident(m.group(1)), _unquote_ident(m.group(2))
                if m.group(2):
                    return default_schema, _unquote_ident(m.group(1))
            else:
                if m.group(2):
                    return _unquote_ident(m.group(1)), _unquote_ident(m.group(2))
                return default_schema, _unquote_ident(m.group(1))
    elif kind == "FOREIGN_KEY":
        m = re.search(
            rf"^ALTER\s+TABLE\s+(?:ONLY\s+)?({_IDENT_PART})(?:\s*\.\s*({_IDENT_PART}))?",
            head,
            re.IGNORECASE,
        )
        if m:
            if m.group(2):
                return _unquote_ident(m.group(1)), _unquote_ident(m.group(2))
            tok1 = m.group(1)
            unq1 = _unquote_ident(tok1)
            if len(tok1) >= 2 and tok1[0] == "`" and tok1[-1] == "`" and "." in unq1:
                s_p, t_p = unq1.split(".", 1)
                if s_p.strip() and t_p.strip():
                    return s_p.strip(), t_p.strip()
            return default_schema, unq1
    return "", ""
