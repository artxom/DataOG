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
    r"^CREATE\s+(?:(?:EXTERNAL|UNLOGGED|GLOBAL\s+TEMP|TEMP|TEMPORARY|TRANSACTIONAL)\s+)*TABLE\b",
    re.IGNORECASE,
)
_CREATE_INDEX_RE = re.compile(r"^CREATE\s+(?:UNIQUE\s+)?INDEX\b", re.IGNORECASE)

INCEPTOR_DIALECTS: FrozenSet[str] = frozenset({"INCEPTOR", "ARGODB"})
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


def _scan_balanced_paren(sql: str, open_paren_idx: int) -> int:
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
            r"^(CREATE\s+(?:(?:EXTERNAL|UNLOGGED|GLOBAL\s+TEMP|TEMP|TEMPORARY|TRANSACTIONAL)\s+)*TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)",
            old_clean,
            new_clean,
            quote_char=q_ch,
        )
        return out

    if kind == "PARTITION_OF":
        out, _ = _rewrite_or_qualify_two_part(
            stmt,
            r"^(CREATE\s+(?:(?:EXTERNAL|UNLOGGED|GLOBAL\s+TEMP|TEMP|TEMPORARY|TRANSACTIONAL)\s+)*TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)",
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
    """按顶层逗号拆分参数列表（感知单引号与括号）."""
    parts: List[str] = []
    buf: List[str] = []
    in_sq = False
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
        else:
            if ch == "'":
                in_sq = True
                buf.append(ch)
            elif ch == "(":
                depth += 1
                buf.append(ch)
            elif ch == ")":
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


def _filter_inceptor_tblproperties(sql: str, volatile_keys: FrozenSet[str]) -> Tuple[str, List[str]]:
    """过滤 Inceptor / Hive `TBLPROPERTIES (...)` 中的源集群统计类动态属性，保留事务/压缩/存储关键属性."""
    open_col_idx = sql.find("(")
    search_start = _scan_balanced_paren(sql, open_col_idx) if open_col_idx != -1 else 0
    m = re.search(r"(\s*)\bTBLPROPERTIES\s*\(", sql[search_start:], re.IGNORECASE)
    if not m:
        return sql, []
    abs_start = search_start + m.start()
    open_p = search_start + m.end() - 1
    close_p = _scan_balanced_paren(sql, open_p)
    inner = sql[open_p + 1 : max(open_p + 1, close_p - 1)]

    entries = _split_top_level_csv_quoted(inner)
    kept: List[str] = []
    removed: List[str] = []
    for entry in entries:
        if "=" not in entry:
            kept.append(entry)
            continue
        k_raw = entry.split("=", 1)[0].strip()
        k_clean = k_raw.strip("'\"` ").lower()
        if k_clean in volatile_keys:
            removed.append(k_clean)
        else:
            kept.append(entry)

    if not removed:
        return sql, []
    if kept:
        replacement = "\nTBLPROPERTIES (\n  " + ",\n  ".join(kept) + "\n)"
    else:
        replacement = ""
    updated = sql[:abs_start] + replacement + sql[close_p:]
    return updated, removed


def _strip_inceptor_location(sql: str) -> Tuple[str, bool]:
    """剥离列定义区之后的 `LOCATION '...'`（避免跨集群同步指向源集群 HDFS Nameservice 路径）."""
    open_col_idx = sql.find("(")
    if open_col_idx == -1:
        return sql, False
    tail_start = _scan_balanced_paren(sql, open_col_idx)
    head = sql[:tail_start]
    tail = sql[tail_start:]
    loc_re = re.compile(r"\s+\bLOCATION\s+'(?:[^'\\]|\\.|'')*'", re.IGNORECASE)
    new_tail, cnt = loc_re.subn("", tail)
    if cnt <= 0:
        return sql, False
    return head + new_tail, True


def _sanitize_create_table_to_inceptor(sql: str, *, include_partitions: bool, notes: List[str]) -> str:
    """将 Inceptor/ArgoDB（或跨方言 PG/DWS）CREATE TABLE 清洗为目标 Inceptor/ArgoDB 可执行 DDL."""
    out = sql.strip()
    is_hive_style = bool(
        re.search(
            r"\b(?:STORED\s+AS|ROW\s+FORMAT|TBLPROPERTIES|CLUSTERED\s+BY|PARTITIONED\s+BY|STORED\s+BY)\b",
            out,
            re.IGNORECASE,
        )
        or "`" in out
    )

    if not is_hive_style:
        # 跨方言（如 PG/DWS → Inceptor）基础语法适配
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
        out = re.sub(r"\s*\bWITH\s*\([^()]*\)", "", out, flags=re.IGNORECASE)
        out = re.sub(
            r"\bGENERATED\s+(?:ALWAYS|BY\s+DEFAULT)\s+AS\s+IDENTITY(?:\s*\([^\)]*\))?",
            "",
            out,
            flags=re.IGNORECASE,
        )
        out = re.sub(r"::[a-zA-Z0-9_ \"()]+", "", out)
        for pat, repl in (
            (r"\bcharacter\s+varying\b", "VARCHAR"),
            (r"\bcharacter\b", "CHAR"),
            (r"\btimestamp(?:\s*\(\s*\d+\s*\))?\s+(?:without|with)\s+time\s+zone\b", "TIMESTAMP"),
            (r"\bdouble\s+precision\b", "DOUBLE"),
            (r"\bsmallserial\b", "SMALLINT"),
            (r"\bbigserial\b", "BIGINT"),
            (r"\bserial\b", "INT"),
            (r"\binteger\b", "INT"),
            (r"\bnumeric\b", "DECIMAL"),
            (r"\btext\b", "STRING"),
            (r"\bbytea\b", "BINARY"),
        ):
            out = re.sub(pat, repl, out, flags=re.IGNORECASE)
        if '"' in out:
            out = _convert_dquotes_to_backticks(out)
        _add_note(notes, "跨方言适配 Inceptor/Hive 建表语法")
        return out.strip()

    # 原生 Inceptor / ArgoDB DDL 清洗：完整保留列定义、注释、分区、分桶与存储格式，仅剥离源集群路径与动态统计属性
    out, stripped_loc = _strip_inceptor_location(out)
    if stripped_loc:
        _add_note(notes, "剥离源集群 LOCATION（由目标库自动分配存储路径）")

    out, removed_props = _filter_inceptor_tblproperties(out, INCEPTOR_VOLATILE_TBLPROPERTIES)
    if removed_props:
        sample = ", ".join(removed_props[:3]) + ("…" if len(removed_props) > 3 else "")
        _add_note(notes, f"清理源库动态统计属性 ({sample})")

    if not include_partitions:
        open_col = out.find("(")
        if open_col != -1:
            tail_start = _scan_balanced_paren(out, open_col)
            head, tail = out[:tail_start], out[tail_start:]
            pm = re.search(r"\s+PARTITIONED\s+BY\s+(?:RANGE\s*)?\(", tail, re.IGNORECASE)
            if pm:
                end_p = _scan_balanced_paren(tail, pm.end() - 1)
                # 兼容 RANGE 分区后紧跟的分区定义括号 (...)
                m_extra = re.match(r"^\s*\(", tail[end_p:])
                if m_extra:
                    end_p = _scan_balanced_paren(tail, end_p + m_extra.end() - 1)
                out = head + tail[: pm.start()] + tail[end_p:]
                _add_note(notes, "按策略剥离 PARTITIONED BY 分区定义")

    return out.strip()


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
            if norm_target == "DWS":
                cleaned = _sanitize_create_table_to_dws(cleaned, has_jsonb=target_has_jsonb, notes=plan.transformations)
            elif norm_target == "SQLITE":
                cleaned = _sanitize_create_table_to_sqlite(cleaned, notes=plan.transformations)
            elif is_inceptor_target:
                cleaned = _sanitize_create_table_to_inceptor(
                    cleaned, include_partitions=include_partitions, notes=plan.transformations
                )
            else:
                cleaned = _sanitize_create_table_to_pg(cleaned, pg_ver_num=target_pg_ver_num, notes=plan.transformations)
            remapped = rewrite_statement_schema(
                cleaned, kind, eff_source_schema, eff_target_schema, target_dialect=norm_target
            )
            if remapped != cleaned and eff_source_schema.lower() == eff_target_schema.lower():
                auto_qualified = True
            plan.executable_stmts.append((kind, remapped))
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
    if o_low == n_low:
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
        return cols
    return []


def extract_table_target_from_statement(stmt: str, default_schema: str = "public") -> Tuple[str, str]:
    """从 CREATE TABLE / PARTITION OF / INDEX / COMMENT / ALTER TABLE 语句中提取 (schema, table)."""
    kind = classify_ddl_statement(stmt)
    head = strip_leading_comments(stmt)
    if kind in ("CREATE_TABLE", "PARTITION_OF"):
        m = re.search(
            rf"^CREATE\s+(?:(?:EXTERNAL|UNLOGGED|GLOBAL\s+TEMP|TEMP|TEMPORARY|TRANSACTIONAL)\s+)*TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?({_IDENT_PART})(?:\s*\.\s*({_IDENT_PART}))?",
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
