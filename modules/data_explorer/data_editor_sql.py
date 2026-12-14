"""Data.O.G 数据探查在线编辑 SQL 分析器、四级行定位规划器与参数化 DML/回滚生成器.

核心职责（纯函数与零外部依赖，便于全量跨方言单元测试）：
1. 单表 SELECT 词法解析：精准识别可编辑单表查询，自动拦截 JOIN / GROUP BY / DISTINCT / UNION / 子查询 / 聚合函数并给出清晰只读原因；
2. 跨库快速 WHERE 过滤与服务端分页 SQL 构建（PG/DWS/MySQL系/SQLite/Oracle/DM8/DB2/Inceptor）；
3. 跨数据库与分布式四级智能行定位策略：
   - Tier 1: PRIMARY_KEY（主键）
   - Tier 2: UNIQUE_KEY（最小全非空唯一约束/唯一索引）
   - Tier 3: PHYSICAL_ROWID（DWS 分布式行存 (xc_node_id, tableoid, ctid)、PG/Kingbase (tableoid, ctid)、Oracle/DM8 ROWID、SQLite rowid）
   - Tier 4: ALL_COLUMNS（全字段快照回退，自动排除截断二进制列）
   - 支持用户显式指定 CUSTOM_KEY（自定义虚拟唯一键）
4. 单表 SELECT 隐藏定位列静默注入与结果剥离；
5. 参数化 DML（UPDATE / INSERT / DELETE）、单行预检 COUNT SQL 与精准逆向回滚 SQL 生成。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import datetime
import decimal
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from core.platform.dialects import (
    BACKTICK_DIALECTS,
    clean_identifier_input,
    quote_dialect_ident,
    validate_identifier,
)
from core.platform.models import ColumnMeta, TableMeta

HIDDEN_KEY_PREFIX = "__dog_k_"
HIDDEN_RID_PREFIX = "__dog_rid_"
ORACLE_RN_ALIAS = "__dog_rn_"

_TRUNCATED_BIN_RE = re.compile(r"^0x[0-9a-fA-F]+\.\.\.\s*\(\d+\s+bytes\)$")
_BINARY_TYPE_RE = re.compile(
    r"\b(?:BYTEA|BLOB|TINYBLOB|MEDIUMBLOB|LONGBLOB|BINARY|VARBINARY|RAW|LONG\s+RAW|IMAGE|BIT\s+VARYING)\b",
    re.IGNORECASE,
)
_AGG_FUNC_RE = re.compile(
    r"\b(?:COUNT|SUM|AVG|MIN|MAX|GROUP_CONCAT|STRING_AGG|ARRAY_AGG|JSON_AGG|JSONB_AGG|STDDEV|VARIANCE|MEDIAN|PERCENTILE_CONT|PERCENTILE_DISC|RANK|DENSE_RANK|ROW_NUMBER|LAG|LEAD|FIRST_VALUE|LAST_VALUE)\s*\(",
    re.IGNORECASE,
)
_AUTO_INC_DEFAULT_RE = re.compile(
    r"(?:nextval\s*\(|auto_increment|identity|generated\s+(?:always|by\s+default)\s+as\s+identity)",
    re.IGNORECASE,
)
_FORBIDDEN_FILTER_TOKENS = frozenset(
    {
        "INSERT",
        "UPDATE",
        "DELETE",
        "DROP",
        "ALTER",
        "CREATE",
        "TRUNCATE",
        "MERGE",
        "REPLACE",
        "GRANT",
        "REVOKE",
        "EXEC",
        "EXECUTE",
        "CALL",
        "COPY",
        "LOAD",
        "ATTACH",
        "DETACH",
        "PRAGMA",
        "UNION",
        "INTERSECT",
        "EXCEPT",
        "INTO",
        "COMMIT",
        "ROLLBACK",
        "SAVEPOINT",
    }
)
_NON_TRANSACTIONAL_DIALECTS = frozenset({"INCEPTOR", "DORIS", "STARROCKS"})
_DOLLAR_TAG_RE = re.compile(r"^\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")


@dataclass(frozen=True)
class SqlTok:
    kind: str  # WORD | QIDENT | STRING | NUMBER | LP | RP | SEMI | COMMA | DOT | STAR | OP
    raw: str
    upper: str
    start: int
    end: int


@dataclass
class SelectItemInfo:
    raw: str
    is_star: bool = False
    star_qualifier: str = ""
    source_column: str = ""
    output_alias: str = ""
    is_expression: bool = False


@dataclass
class EditableSqlAnalysis:
    is_single_table: bool
    readonly_reason: str = ""
    schema_name: str = ""
    table_name: str = ""
    table_alias: str = ""
    from_ref_sql: str = ""
    select_list_start: int = -1
    select_list_end: int = -1
    select_items: List[SelectItemInfo] = field(default_factory=list)
    has_star: bool = False


@dataclass(frozen=True)
class PhysicalRowIdSpec:
    """物理/分布式系统行标识规格."""

    db_type: str
    columns: Tuple[Tuple[str, str], ...]  # ((expr_name, sql_cast_type), ...)
    label: str
    use_oracle_rowid_funcs: bool = False


def tokenize_sql(sql: str) -> List[SqlTok]:
    """容错确定性词法扫描：跳过行/块注释，保留引号字符串、双引号/反引号/方括号标识符与字符偏移."""
    tokens: List[SqlTok] = []
    text = sql or ""
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "-" and i + 1 < n and text[i + 1] == "-":
            nl = text.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            if end == -1:
                raise ValueError("SQL 存在未闭合的块注释 /*")
            i = end + 2
            continue
        if ch == "$":
            m = _DOLLAR_TAG_RE.match(text[i:])
            if m:
                tag = m.group(0)
                close = text.find(tag, i + len(tag))
                if close == -1:
                    raise ValueError(f"SQL 存在未闭合的 {tag} 块")
                end = close + len(tag)
                tokens.append(SqlTok("STRING", text[i:end], text[i:end], i, end))
                i = end
                continue
        if ch == "'":
            j = i + 1
            closed = False
            while j < n:
                if text[j] == "'":
                    if j + 1 < n and text[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    closed = True
                    break
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                j += 1
            if not closed:
                raise ValueError("SQL 存在未闭合的单引号字符串")
            raw = text[i:j]
            tokens.append(SqlTok("STRING", raw, raw, i, j))
            i = j
            continue
        if ch in ('"', "`"):
            quote = ch
            j = i + 1
            closed = False
            while j < n:
                if text[j] == quote:
                    if j + 1 < n and text[j + 1] == quote:
                        j += 2
                        continue
                    j += 1
                    closed = True
                    break
                j += 1
            if not closed:
                raise ValueError(f"SQL 存在未闭合的标识符引号 {quote}")
            raw = text[i:j]
            tokens.append(SqlTok("QIDENT", raw, raw.upper(), i, j))
            i = j
            continue
        if ch == "[":
            end = text.find("]", i + 1)
            if end != -1:
                raw = text[i : end + 1]
                tokens.append(SqlTok("QIDENT", raw, raw.upper(), i, end + 1))
                i = end + 1
                continue
        if ch == "(":
            tokens.append(SqlTok("LP", "(", "(", i, i + 1))
            i += 1
            continue
        if ch == ")":
            tokens.append(SqlTok("RP", ")", ")", i, i + 1))
            i += 1
            continue
        if ch == ";":
            tokens.append(SqlTok("SEMI", ";", ";", i, i + 1))
            i += 1
            continue
        if ch == ",":
            tokens.append(SqlTok("COMMA", ",", ",", i, i + 1))
            i += 1
            continue
        if ch == ".":
            tokens.append(SqlTok("DOT", ".", ".", i, i + 1))
            i += 1
            continue
        if ch == "*":
            tokens.append(SqlTok("STAR", "*", "*", i, i + 1))
            i += 1
            continue
        if ch.isdigit():
            j = i + 1
            while j < n and (text[j].isdigit() or text[j] == "."):
                j += 1
            raw = text[i:j]
            tokens.append(SqlTok("NUMBER", raw, raw, i, j))
            i = j
            continue
        if ch.isalpha() or ch == "_" or ord(ch) > 127:
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] in ("_", "$") or ord(text[j]) > 127):
                j += 1
            raw = text[i:j]
            tokens.append(SqlTok("WORD", raw, raw.upper(), i, j))
            i = j
            continue
        tokens.append(SqlTok("OP", ch, ch, i, i + 1))
        i += 1
    return tokens


def unquote_ident_token(tok: SqlTok) -> str:
    raw = tok.raw
    if tok.kind == "QIDENT":
        if raw.startswith('"') and raw.endswith('"'):
            return raw[1:-1].replace('""', '"')
        if raw.startswith("`") and raw.endswith("`"):
            return raw[1:-1].replace("``", "`")
        if raw.startswith("[") and raw.endswith("]"):
            return raw[1:-1]
    return raw


def _parse_select_item(item_tokens: List[SqlTok], full_sql: str) -> SelectItemInfo:
    if not item_tokens:
        return SelectItemInfo(raw="", is_expression=True)
    raw = full_sql[item_tokens[0].start : item_tokens[-1].end].strip()

    # * 或 t.*
    if len(item_tokens) == 1 and item_tokens[0].kind == "STAR":
        return SelectItemInfo(raw=raw, is_star=True)
    if (
        len(item_tokens) == 3
        and item_tokens[0].kind in ("WORD", "QIDENT")
        and item_tokens[1].kind == "DOT"
        and item_tokens[2].kind == "STAR"
    ):
        return SelectItemInfo(
            raw=raw,
            is_star=True,
            star_qualifier=unquote_ident_token(item_tokens[0]),
        )

    # 检测顶层聚合/窗口函数
    if _AGG_FUNC_RE.search(raw):
        return SelectItemInfo(raw=raw, is_expression=True)

    # 拆离末尾别名: expr AS alias 或 expr alias
    expr_tokens = list(item_tokens)
    out_alias = ""
    if (
        len(expr_tokens) >= 3
        and expr_tokens[-2].kind == "WORD"
        and expr_tokens[-2].upper == "AS"
        and expr_tokens[-1].kind in ("WORD", "QIDENT")
    ):
        out_alias = unquote_ident_token(expr_tokens[-1])
        expr_tokens = expr_tokens[:-2]
    elif (
        len(expr_tokens) >= 2
        and expr_tokens[-1].kind in ("WORD", "QIDENT")
        and expr_tokens[-2].kind not in ("DOT", "OP", "COMMA", "LP")
        and expr_tokens[-2].upper not in ("AS", "AND", "OR", "NOT", "IS", "IN", "LIKE", "BETWEEN", "CASE", "WHEN", "THEN", "ELSE", "END")
    ):
        # 例如 SELECT col_a my_alias 或 SELECT t.col_a my_alias
        # 仅当剩余部分是合法单列或括号表达式时认定末尾为别名
        if len(expr_tokens) in (2, 4) or expr_tokens[-2].kind == "RP":
            out_alias = unquote_ident_token(expr_tokens[-1])
            expr_tokens = expr_tokens[:-1]

    # 识别简单列引用: col 或 tbl.col 或 sch.tbl.col
    if len(expr_tokens) == 1 and expr_tokens[0].kind in ("WORD", "QIDENT"):
        col = unquote_ident_token(expr_tokens[0])
        return SelectItemInfo(
            raw=raw,
            source_column=col,
            output_alias=out_alias or col,
            is_expression=False,
        )
    if (
        len(expr_tokens) == 3
        and expr_tokens[0].kind in ("WORD", "QIDENT")
        and expr_tokens[1].kind == "DOT"
        and expr_tokens[2].kind in ("WORD", "QIDENT")
    ):
        col = unquote_ident_token(expr_tokens[2])
        return SelectItemInfo(
            raw=raw,
            source_column=col,
            output_alias=out_alias or col,
            is_expression=False,
        )
    if (
        len(expr_tokens) == 5
        and expr_tokens[0].kind in ("WORD", "QIDENT")
        and expr_tokens[1].kind == "DOT"
        and expr_tokens[2].kind in ("WORD", "QIDENT")
        and expr_tokens[3].kind == "DOT"
        and expr_tokens[4].kind in ("WORD", "QIDENT")
    ):
        col = unquote_ident_token(expr_tokens[4])
        return SelectItemInfo(
            raw=raw,
            source_column=col,
            output_alias=out_alias or col,
            is_expression=False,
        )
    return SelectItemInfo(raw=raw, output_alias=out_alias, is_expression=True)


def analyze_editable_select(
    sql: str,
    *,
    db_type: str = "",
    default_schema: str = "",
) -> EditableSqlAnalysis:
    """确定性词法分析 SQL 是否为可在线编辑的单表 SELECT 查询."""
    text = (sql or "").strip()
    if not text:
        return EditableSqlAnalysis(False, "SQL 为空")
    try:
        tokens = tokenize_sql(text)
    except ValueError as exc:
        return EditableSqlAnalysis(False, str(exc))

    # 去掉末尾多余分号
    while tokens and tokens[-1].kind == "SEMI":
        tokens.pop()
    if not tokens:
        return EditableSqlAnalysis(False, "SQL 为空")
    if any(t.kind == "SEMI" for t in tokens):
        return EditableSqlAnalysis(False, "多语句脚本不支持直接在线编辑，请执行单条单表 SELECT")
    if tokens[0].kind != "WORD" or tokens[0].upper != "SELECT":
        return EditableSqlAnalysis(False, "仅单表 SELECT 查询结果支持在线编辑（CTE / 非 SELECT 语句为只读）")

    # 检查顶层（depth == 0）关键字并找到 SELECT 列表与 FROM 位置
    depth = 0
    from_idx = -1
    select_end_clause_idx = len(tokens)
    clause_terminators = {
        "WHERE",
        "GROUP",
        "HAVING",
        "ORDER",
        "LIMIT",
        "OFFSET",
        "FETCH",
        "FOR",
        "WINDOW",
        "QUALIFY",
    }
    set_ops = {"UNION", "INTERSECT", "EXCEPT"}

    for idx, tok in enumerate(tokens):
        if tok.kind == "LP":
            depth += 1
            continue
        if tok.kind == "RP":
            depth = max(0, depth - 1)
            continue
        if depth != 0:
            continue
        if tok.kind == "WORD":
            up = tok.upper
            if idx == 1 and up == "DISTINCT":
                return EditableSqlAnalysis(False, "包含 DISTINCT 去重的查询结果不支持直接编辑")
            if up in set_ops:
                return EditableSqlAnalysis(False, f"包含 {up} 集合运算的查询结果不支持直接编辑")
            if up == "GROUP":
                return EditableSqlAnalysis(False, "包含 GROUP BY 分组聚合的查询结果不支持直接编辑")
            if up == "HAVING":
                return EditableSqlAnalysis(False, "包含 HAVING 聚合过滤的查询结果不支持直接编辑")
            if up == "JOIN":
                return EditableSqlAnalysis(False, "多表 JOIN 关联查询结果不支持直接编辑")
            if up == "WINDOW":
                return EditableSqlAnalysis(False, "包含窗口定义 (WINDOW) 的查询结果不支持直接编辑")
            if up == "INTO" and from_idx == -1:
                return EditableSqlAnalysis(False, "SELECT INTO 语句不支持在线编辑")
            if up == "FROM" and from_idx == -1:
                from_idx = idx
            elif from_idx != -1 and idx > from_idx and up in clause_terminators:
                if select_end_clause_idx == len(tokens):
                    select_end_clause_idx = idx

    if from_idx == -1:
        return EditableSqlAnalysis(False, "当前查询未指定物理表（无 FROM 子句），仅支持只读浏览")
    if from_idx <= 1:
        return EditableSqlAnalysis(False, "未解析到有效的 SELECT 字段列表")

    # 解析 SELECT 列表项
    sel_tokens = tokens[1:from_idx]
    # 跳过 SELECT ALL / TOP N 等修饰
    if sel_tokens and sel_tokens[0].kind == "WORD" and sel_tokens[0].upper == "ALL":
        sel_tokens = sel_tokens[1:]
    if not sel_tokens:
        return EditableSqlAnalysis(False, "未解析到有效的 SELECT 字段列表")

    items: List[SelectItemInfo] = []
    cur_item: List[SqlTok] = []
    d = 0
    for tok in sel_tokens:
        if tok.kind == "LP":
            d += 1
            cur_item.append(tok)
        elif tok.kind == "RP":
            d = max(0, d - 1)
            cur_item.append(tok)
        elif tok.kind == "COMMA" and d == 0:
            items.append(_parse_select_item(cur_item, text))
            cur_item = []
        else:
            cur_item.append(tok)
    if cur_item:
        items.append(_parse_select_item(cur_item, text))

    # 若 SELECT 列表全为聚合/计算表达式且无 * 或真实列，判只读
    if any(_AGG_FUNC_RE.search(it.raw) for it in items):
        return EditableSqlAnalysis(False, "查询包含聚合或窗口函数结果，不支持直接编辑")
    if not any(it.is_star or it.source_column for it in items):
        return EditableSqlAnalysis(False, "查询结果全部为计算表达式列，不支持直接编辑")

    # 解析 FROM 子句（from_idx + 1 到 select_end_clause_idx）
    from_tokens = tokens[from_idx + 1 : select_end_clause_idx]
    if not from_tokens:
        return EditableSqlAnalysis(False, "FROM 子句缺少表名")

    # 检测顶层逗号（隐式多表笛卡尔积）或子查询 FROM (...)
    if from_tokens[0].kind == "LP":
        return EditableSqlAnalysis(False, "FROM 子查询 / 派生表结果不支持直接编辑")
    d = 0
    for tok in from_tokens:
        if tok.kind == "LP":
            d += 1
        elif tok.kind == "RP":
            d = max(0, d - 1)
        elif d == 0:
            if tok.kind == "COMMA":
                return EditableSqlAnalysis(False, "多表关联查询结果不支持直接编辑")
            if tok.kind == "WORD" and tok.upper in ("JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS", "NATURAL", "LATERAL", "APPLY"):
                return EditableSqlAnalysis(False, "多表 JOIN / LATERAL 查询结果不支持直接编辑")

    # 提取 [catalog.]schema.table 或 table
    pos = 0
    # 跳过 PG/DWS 的 ONLY 关键字
    if from_tokens[pos].kind == "WORD" and from_tokens[pos].upper == "ONLY":
        pos += 1
        if pos >= len(from_tokens):
            return EditableSqlAnalysis(False, "FROM 子句缺少表名")

    ident_parts: List[str] = []
    if from_tokens[pos].kind not in ("WORD", "QIDENT"):
        return EditableSqlAnalysis(False, "FROM 目标非标准物理表名，暂不支持在线编辑")
    ref_start = from_tokens[pos].start
    ref_end = from_tokens[pos].end
    ident_parts.append(unquote_ident_token(from_tokens[pos]))
    pos += 1
    while pos + 1 < len(from_tokens) and from_tokens[pos].kind == "DOT" and from_tokens[pos + 1].kind in ("WORD", "QIDENT"):
        ident_parts.append(unquote_ident_token(from_tokens[pos + 1]))
        ref_end = from_tokens[pos + 1].end
        pos += 2
    from_ref_sql = text[ref_start:ref_end].strip()

    # 检测表函数 FROM func(...)
    if pos < len(from_tokens) and from_tokens[pos].kind == "LP":
        return EditableSqlAnalysis(False, "表值函数查询结果不支持直接编辑")

    # 解析可选表别名: [AS] alias
    table_alias = ""
    if pos < len(from_tokens):
        if from_tokens[pos].kind == "WORD" and from_tokens[pos].upper == "AS":
            pos += 1
            if pos < len(from_tokens) and from_tokens[pos].kind in ("WORD", "QIDENT"):
                table_alias = unquote_ident_token(from_tokens[pos])
                pos += 1
        elif from_tokens[pos].kind in ("WORD", "QIDENT"):
            cand_alias = from_tokens[pos]
            if cand_alias.upper not in ("USE", "FORCE", "IGNORE", "WITH", "PARTITION", "SUBPARTITION", "TABLESAMPLE"):
                table_alias = unquote_ident_token(cand_alias)
                pos += 1

    if len(ident_parts) == 1:
        schema_name = (default_schema or "").strip()
        table_name = ident_parts[0]
    elif len(ident_parts) == 2:
        schema_name, table_name = ident_parts[0], ident_parts[1]
    else:
        schema_name, table_name = ident_parts[-2], ident_parts[-1]

    if not table_name:
        return EditableSqlAnalysis(False, "未能解析到目标物理表名")

    return EditableSqlAnalysis(
        is_single_table=True,
        schema_name=clean_identifier_input(schema_name),
        table_name=clean_identifier_input(table_name),
        table_alias=table_alias,
        from_ref_sql=from_ref_sql,
        select_list_start=sel_tokens[0].start,
        select_list_end=sel_tokens[-1].end,
        select_items=items,
        has_star=any(it.is_star for it in items),
    )


def format_qualified_table(schema_name: str, table_name: str, db_type: str) -> str:
    dt = (db_type or "").strip().upper()
    q_tbl = quote_dialect_ident(validate_identifier(table_name, "表名"), dt)
    eff_sch = (schema_name or "").strip()
    if dt == "SQLITE" and (not eff_sch or eff_sch.lower() == "main"):
        return q_tbl
    if eff_sch:
        q_sch = quote_dialect_ident(validate_identifier(eff_sch, "模式名"), dt)
        return f"{q_sch}.{q_tbl}"
    return q_tbl


def validate_safe_sql_fragment(fragment: str, label: str = "筛选条件") -> str:
    """安全校验用户输入的 WHERE / ORDER BY 片段：阻断分号多语句、写操作与未闭合引号/括号."""
    raw = (fragment or "").strip()
    if not raw:
        return ""
    if len(raw) > 2000:
        raise ValueError(f"{label}过长（上限 2000 字符）")
    tokens = tokenize_sql(raw)
    if not tokens:
        return ""
    depth = 0
    for tok in tokens:
        if tok.kind == "SEMI":
            raise ValueError(f"{label}不允许包含分号或多条语句")
        if tok.kind == "LP":
            depth += 1
        elif tok.kind == "RP":
            depth -= 1
            if depth < 0:
                raise ValueError(f"{label}存在多余的右括号 )")
        elif tok.kind == "WORD" and tok.upper in _FORBIDDEN_FILTER_TOKENS:
            raise ValueError(f"{label}包含不允许的关键字 {tok.upper}")
    if depth != 0:
        raise ValueError(f"{label}存在未闭合的括号")
    return raw


def build_table_browse_sql(
    db_type: str,
    schema_name: str,
    table_name: str,
    *,
    where_clause: str = "",
    order_by: str = "",
    page: int = 1,
    page_size: int = 200,
    hidden_projections: Optional[List[Tuple[str, str]]] = None,
    select_expr: str = "*",
) -> Tuple[str, str]:
    """构建带快速 WHERE、ORDER BY 与跨库服务端分页的浏览 SQL，返回 `(exec_sql_with_plus1, display_sql)`."""
    dt = (db_type or "").strip().upper()
    safe_page = max(1, int(page or 1))
    safe_size = max(1, min(2000, int(page_size or 200)))
    offset = (safe_page - 1) * safe_size

    clean_where = validate_safe_sql_fragment(where_clause, "WHERE 筛选条件")
    clean_order = validate_safe_sql_fragment(order_by, "ORDER BY 排序表达式")
    clean_where = re.sub(r"^WHERE\s+", "", clean_where, count=1, flags=re.IGNORECASE).strip()
    clean_order = re.sub(r"^ORDER\s+BY\s+", "", clean_order, count=1, flags=re.IGNORECASE).strip()

    target_ref = format_qualified_table(schema_name, table_name, dt)
    where_sql = f" WHERE {clean_where}" if clean_where else ""
    order_sql = f" ORDER BY {clean_order}" if clean_order else ""

    # 展示给用户的干净 SQL（绝不暴露内部隐藏定位列）
    if dt == "ORACLE":
        if offset == 0:
            disp_base = f"SELECT * FROM {target_ref}{where_sql}{order_sql}"
            display_sql = (
                f"SELECT * FROM ({disp_base}) WHERE ROWNUM <= {safe_size}"
                if clean_order
                else f"SELECT * FROM {target_ref}"
                + (f" WHERE ({clean_where}) AND ROWNUM <= {safe_size}" if clean_where else f" WHERE ROWNUM <= {safe_size}")
            )
        else:
            display_sql = (
                f"SELECT * FROM (SELECT t.*, ROWNUM AS rn FROM "
                f"(SELECT * FROM {target_ref}{where_sql}{order_sql}) t "
                f"WHERE ROWNUM <= {offset + safe_size}) WHERE rn > {offset}"
            )
    elif dt == "DB2":
        if offset == 0:
            display_sql = f"SELECT * FROM {target_ref}{where_sql}{order_sql} FETCH FIRST {safe_size} ROWS ONLY"
        else:
            display_sql = (
                f"SELECT * FROM {target_ref}{where_sql}{order_sql} "
                f"OFFSET {offset} ROWS FETCH FIRST {safe_size} ROWS ONLY"
            )
    else:
        if offset == 0:
            display_sql = f"SELECT * FROM {target_ref}{where_sql}{order_sql} LIMIT {safe_size}"
        else:
            display_sql = f"SELECT * FROM {target_ref}{where_sql}{order_sql} LIMIT {safe_size} OFFSET {offset}"

    # 实际执行 SQL（取 safe_size + 1 行判断 has_more，并可选附带隐藏定位列）
    # 直接使用 target_ref 限定列与 target_ref.*，不引入额外表别名，确保用户 WHERE 中写 table.col 始终合法
    resolved_pieces: List[str] = []
    for expr, alias in hidden_projections or []:
        q_al = quote_dialect_ident(alias, dt)
        resolved_pieces.append(f"{expr.format(alias=target_ref)} AS {q_al}")

    if resolved_pieces:
        eff_sel = f"{target_ref}.*" if select_expr.strip() == "*" else select_expr
        proj = f"{', '.join(resolved_pieces)}, {eff_sel}"
    else:
        proj = select_expr
    from_part = target_ref

    probe_limit = safe_size + 1
    if dt == "ORACLE":
        inner = f"SELECT {proj} FROM {from_part}{where_sql}{order_sql}"
        if offset == 0:
            exec_sql = f"SELECT * FROM ({inner}) WHERE ROWNUM <= {probe_limit}"
        else:
            q_rn = quote_dialect_ident(ORACLE_RN_ALIAS, dt)
            exec_sql = (
                f"SELECT * FROM (SELECT __dog_p.*, ROWNUM AS {q_rn} FROM ({inner}) __dog_p "
                f"WHERE ROWNUM <= {offset + probe_limit}) WHERE {q_rn} > {offset}"
            )
    elif dt == "DB2":
        if offset == 0:
            exec_sql = f"SELECT {proj} FROM {from_part}{where_sql}{order_sql} FETCH FIRST {probe_limit} ROWS ONLY"
        else:
            exec_sql = (
                f"SELECT {proj} FROM {from_part}{where_sql}{order_sql} "
                f"OFFSET {offset} ROWS FETCH FIRST {probe_limit} ROWS ONLY"
            )
    else:
        if offset == 0:
            exec_sql = f"SELECT {proj} FROM {from_part}{where_sql}{order_sql} LIMIT {probe_limit}"
        else:
            exec_sql = f"SELECT {proj} FROM {from_part}{where_sql}{order_sql} LIMIT {probe_limit} OFFSET {offset}"

    return exec_sql, display_sql


def get_physical_rowid_candidates(
    db_type: str,
    meta: TableMeta,
) -> List[PhysicalRowIdSpec]:
    """根据数据库方言与表存储特征，返回按精度排序的物理/分布式系统行标识候选链."""
    dt = (db_type or "").strip().upper()
    orient = (meta.orientation or "ROW").strip().upper()
    raw_ddl_up = (meta.raw_ddl or "").upper()
    col_names_low = {c.column_name.lower() for c in (meta.columns or [])}

    if dt == "DWS":
        if orient == "COLUMN":
            # DWS 列存表不依赖 ctid，直接返回空以走逻辑键或全字段
            return []
        return [
            PhysicalRowIdSpec(
                db_type=dt,
                columns=(("xc_node_id", "integer"), ("tableoid", "oid"), ("ctid", "tid")),
                label="分布式物理键 (xc_node_id + tableoid + ctid)",
            ),
            PhysicalRowIdSpec(
                db_type=dt,
                columns=(("tableoid", "oid"), ("ctid", "tid")),
                label="物理行号 (tableoid + ctid)",
            ),
        ]

    if dt in ("PGSQL", "KINGBASE"):
        return [
            PhysicalRowIdSpec(
                db_type=dt,
                columns=(("tableoid", "oid"), ("ctid", "tid")),
                label="物理行号 (tableoid + ctid)",
            ),
        ]

    if dt == "ORACLE":
        return [
            PhysicalRowIdSpec(
                db_type=dt,
                columns=(("ROWID", "rowid"),),
                label="Oracle 物理行号 (ROWID)",
                use_oracle_rowid_funcs=True,
            ),
        ]

    if dt == "DM8":
        return [
            PhysicalRowIdSpec(
                db_type=dt,
                columns=(("ROWID", "rowid"),),
                label="达梦物理行号 (ROWID)",
                use_oracle_rowid_funcs=False,
            ),
        ]

    if dt == "SQLITE":
        if "WITHOUT ROWID" in raw_ddl_up:
            return []
        for cand in ("rowid", "_rowid_", "oid"):
            if cand not in col_names_low:
                return [
                    PhysicalRowIdSpec(
                        db_type=dt,
                        columns=((cand, "integer"),),
                        label=f"SQLite 物理行号 ({cand})",
                    )
                ]
        return []

    return []


def build_physical_projection_exprs(spec: PhysicalRowIdSpec) -> List[Tuple[str, str]]:
    """生成带 `{alias}` 占位符的隐藏物理行标识投影表达式 `(expr_template, alias_name)`."""
    out: List[Tuple[str, str]] = []
    for idx, (col_expr, cast_tp) in enumerate(spec.columns):
        alias_nm = f"{HIDDEN_RID_PREFIX}{idx}_{col_expr.lower()}"
        if spec.use_oracle_rowid_funcs and col_expr.upper() == "ROWID":
            expr = "ROWIDTOCHAR({alias}.ROWID)"
        elif spec.db_type in ("DWS", "PGSQL", "KINGBASE"):
            expr = f"CAST({{alias}}.{col_expr} AS TEXT)"
        elif spec.db_type == "DM8" and col_expr.upper() == "ROWID":
            expr = "CAST({alias}.ROWID AS VARCHAR(64))"
        else:
            expr = f"{{alias}}.{col_expr}"
        out.append((expr, alias_nm))
    return out


def augment_select_sql_with_hidden_cols(
    sql: str,
    analysis: EditableSqlAnalysis,
    db_type: str,
    hidden_projections: List[Tuple[str, str]],
) -> str:
    """在单表 SELECT 语句的投影列表前部静默注入隐藏定位列."""
    if not hidden_projections or not analysis.is_single_table or analysis.select_list_start < 0:
        return sql
    dt = (db_type or "").strip().upper()
    if analysis.table_alias:
        qual = quote_dialect_ident(analysis.table_alias, dt)
    elif analysis.from_ref_sql:
        qual = analysis.from_ref_sql
    else:
        qual = format_qualified_table(analysis.schema_name, analysis.table_name, dt)

    prefix_parts = []
    for expr_tpl, alias_nm in hidden_projections:
        q_al = quote_dialect_ident(alias_nm, dt)
        expr = expr_tpl.format(alias=qual)
        prefix_parts.append(f"{expr} AS {q_al}")

    # 若原语句包含未限定的裸 *（如 SELECT * FROM t），在 Oracle/DM8/DB2 中需转为 qual.* 才能与额外列共存
    sel_segment = sql[analysis.select_list_start : analysis.select_list_end]
    if sel_segment.strip() == "*":
        sel_segment = f"{qual}.*"

    return (
        sql[: analysis.select_list_start]
        + ", ".join(prefix_parts)
        + ", "
        + sel_segment
        + sql[analysis.select_list_end :]
    )


def choose_best_logical_locator(
    meta: TableMeta,
    custom_key_columns: Optional[Sequence[str]] = None,
) -> Tuple[str, List[str], str]:
    """从元数据中选择最佳逻辑唯一键（不涉及物理 rowid），返回 `(tier, columns, label)`."""
    col_by_low: Dict[str, ColumnMeta] = {c.column_name.lower(): c for c in (meta.columns or [])}

    # 0. 用户手动指定的虚拟唯一键
    if custom_key_columns:
        valid_custom: List[str] = []
        seen: Set[str] = set()
        for raw_c in custom_key_columns:
            low = str(raw_c or "").strip().lower()
            if low in col_by_low and low not in seen:
                seen.add(low)
                valid_custom.append(col_by_low[low].column_name)
        if valid_custom:
            return ("CUSTOM_KEY", valid_custom, f"虚拟唯一键 ({', '.join(valid_custom)})")

    # 1. 主键 (PK)
    pks = [col_by_low[k.lower()].column_name for k in (meta.primary_keys or []) if k.lower() in col_by_low]
    if pks:
        return ("PRIMARY_KEY", pks, f"主键 PK ({', '.join(pks)})")

    # 2. 最小全非空唯一索引/约束 (UK)
    valid_uks: List[List[str]] = []
    for grp in meta.unique_keys or []:
        resolved: List[str] = []
        all_not_null = True
        for cname in grp:
            cm = col_by_low.get(str(cname).lower())
            if cm is None:
                all_not_null = False
                break
            if not cm.is_not_null:
                all_not_null = False
                break
            resolved.append(cm.column_name)
        if resolved and all_not_null:
            valid_uks.append(resolved)
    if valid_uks:
        valid_uks.sort(key=lambda g: (len(g), [x.lower() for x in g]))
        best_uk = valid_uks[0]
        return ("UNIQUE_KEY", best_uk, f"非空唯一键 UK ({', '.join(best_uk)})")

    return ("NONE", [], "")


def build_column_edit_metadata(
    result_col_names: Sequence[str],
    meta: TableMeta,
    db_type: str,
    select_items: Optional[Sequence[SelectItemInfo]] = None,
) -> List[Dict[str, Any]]:
    """结合表结构元数据与 SELECT 投影项，为每个可见列生成编辑权限与键属性描述."""
    dt = (db_type or "").strip().upper()
    col_by_low: Dict[str, ColumnMeta] = {c.column_name.lower(): c for c in (meta.columns or [])}
    pk_low = {k.lower() for k in (meta.primary_keys or [])}
    uk_low = {c.lower() for grp in (meta.unique_keys or []) for c in grp}
    dist_low = {k.lower() for k in (meta.distribute_keys or [])}
    part_low = {k.lower() for k in (meta.partition_keys or [])}

    # 若无 * 且提供了显式 select_items，建立可见列位置 -> SelectItemInfo 映射
    explicit_items: Optional[List[SelectItemInfo]] = None
    if select_items and not any(it.is_star for it in select_items) and len(select_items) == len(result_col_names):
        explicit_items = list(select_items)

    # 识别单列 SQLite INTEGER PRIMARY KEY（隐式自增）
    sqlite_rowid_pk = ""
    if dt == "SQLITE" and len(meta.primary_keys or []) == 1:
        pk_cm = col_by_low.get(meta.primary_keys[0].lower())
        if pk_cm and pk_cm.data_type.strip().upper() == "INTEGER":
            sqlite_rowid_pk = pk_cm.column_name.lower()

    out: List[Dict[str, Any]] = []
    for idx, vis_name in enumerate(result_col_names):
        item_info = explicit_items[idx] if explicit_items is not None else None
        if item_info is not None:
            if item_info.is_expression or not item_info.source_column:
                out.append(
                    {
                        "index": idx,
                        "name": vis_name,
                        "source_column": "",
                        "column_comment": "",
                        "data_type": "",
                        "is_not_null": False,
                        "column_default": None,
                        "has_default": False,
                        "is_primary_key": False,
                        "is_unique_key": False,
                        "is_distribute_key": False,
                        "is_partition_key": False,
                        "is_binary": False,
                        "is_auto_increment": False,
                        "editable_update": False,
                        "editable_insert": False,
                        "readonly_reason": "计算表达式列不可直接编辑",
                    }
                )
                continue
            lookup_key = item_info.source_column.lower()
        else:
            lookup_key = str(vis_name or "").strip().lower()

        cm = col_by_low.get(lookup_key)
        if cm is None:
            out.append(
                {
                    "index": idx,
                    "name": vis_name,
                    "source_column": "",
                    "column_comment": "",
                    "data_type": "",
                    "is_not_null": False,
                    "column_default": None,
                    "has_default": False,
                    "is_primary_key": False,
                    "is_unique_key": False,
                    "is_distribute_key": False,
                    "is_partition_key": False,
                    "is_binary": False,
                    "is_auto_increment": False,
                    "editable_update": False,
                    "editable_insert": False,
                    "readonly_reason": "非表物理字段（表达式或未知别名列）不可直接编辑",
                }
            )
            continue

        c_low = cm.column_name.lower()
        is_pk = cm.is_primary_key or (c_low in pk_low)
        is_uk = c_low in uk_low
        is_dist = dt == "DWS" and (c_low in dist_low)
        is_part = c_low in part_low
        is_bin = bool(_BINARY_TYPE_RE.search(cm.data_type or ""))
        col_def = cm.column_default
        is_auto = bool(
            (col_def and _AUTO_INC_DEFAULT_RE.search(str(col_def)))
            or ("SERIAL" in (cm.data_type or "").upper())
            or (c_low == sqlite_rowid_pk)
        )
        has_def = bool(col_def is not None or is_auto)

        editable_update = True
        editable_insert = True
        reason = ""
        if is_dist:
            editable_update = False
            reason = "分布式表分布键不支持原地 UPDATE，如需修改请使用「复制为新行 + 标记删除旧行」"
        elif is_bin:
            editable_update = False
            editable_insert = False
            reason = "二进制大对象 (BLOB/BYTEA) 字段已启用只读保护"

        out.append(
            {
                "index": idx,
                "name": vis_name,
                "source_column": cm.column_name,
                "column_comment": cm.column_comment or "",
                "data_type": cm.data_type or "",
                "is_not_null": bool(cm.is_not_null),
                "column_default": col_def,
                "has_default": has_def,
                "is_primary_key": is_pk,
                "is_unique_key": is_uk,
                "is_distribute_key": is_dist,
                "is_partition_key": is_part,
                "is_binary": is_bin,
                "is_auto_increment": is_auto,
                "editable_update": editable_update,
                "editable_insert": editable_insert,
                "readonly_reason": reason,
            }
        )
    return out


def is_truncated_binary_value(val: Any) -> bool:
    return isinstance(val, str) and bool(_TRUNCATED_BIN_RE.match(val))


def coerce_cell_value_for_column(val: Any, col_meta: Optional[ColumnMeta]) -> Any:
    """结合目标列类型安全规整前端提交的单元格值，严格保留 None (NULL) 与空字符串区分."""
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    if col_meta is None:
        return val
    dt_up = (col_meta.data_type or "").upper()
    if isinstance(val, str):
        stripped = val.strip()
        if any(k in dt_up for k in ("BOOL",)):
            low = stripped.lower()
            if low in ("true", "t", "1", "yes"):
                return True
            if low in ("false", "f", "0", "no"):
                return False
        if any(k in dt_up for k in ("INT", "BIGINT", "SMALLINT", "TINYINT", "SERIAL")):
            if stripped and re.fullmatch(r"[+-]?\d+", stripped):
                try:
                    return int(stripped)
                except ValueError:
                    return val
        if any(k in dt_up for k in ("DECIMAL", "NUMERIC", "NUMBER", "FLOAT", "DOUBLE", "REAL")):
            if stripped and re.fullmatch(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?", stripped):
                try:
                    return decimal.Decimal(stripped) if any(k in dt_up for k in ("DECIMAL", "NUMERIC", "NUMBER")) else float(stripped)
                except Exception:
                    return val
    return val


def format_sql_literal(val: Any, db_type: str = "") -> str:
    """将 Python 值安全格式化为只用于日志展示、SQL 预览或无绑定驱动 (Inceptor) 的 SQL 字面量."""
    if val is None:
        return "NULL"
    if isinstance(val, bool):
        dt = (db_type or "").strip().upper()
        if dt in ("SQLITE", "ORACLE", "DM8"):
            return "1" if val else "0"
        return "TRUE" if val else "FALSE"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, (float, decimal.Decimal)):
        return str(val)
    if isinstance(val, (datetime.datetime, datetime.date, datetime.time)):
        s = val.isoformat(sep=" ") if isinstance(val, datetime.datetime) else val.isoformat()
        return "'" + s.replace("'", "''") + "'"
    s = str(val)
    return "'" + s.replace("'", "''") + "'"


def sql_param_placeholder(driver_style: str) -> str:
    """根据底层驱动绑定风格返回参数占位符: 'qmark' (?) | 'pyformat' (%s) | 'literal'."""
    if driver_style == "pyformat":
        return "%s"
    return "?"


def detect_driver_param_style(db_type: str, driver_track: str = "NATIVE") -> str:
    dt = (db_type or "").strip().upper()
    track = (driver_track or "NATIVE").strip().upper()
    if track == "JDBC" or dt == "SQLITE":
        return "qmark"
    if dt == "INCEPTOR":
        return "literal"
    return "pyformat"


def supports_atomic_transaction(db_type: str) -> bool:
    return (db_type or "").strip().upper() not in _NON_TRANSACTIONAL_DIALECTS


def _build_where_clause_from_conditions(
    conditions: List[Tuple[str, Any, Optional[str], bool]],
    db_type: str,
    param_style: str,
) -> Tuple[str, List[Any], str]:
    """根据 `(col_or_sys_expr, value, cast_type_or_none, is_system_expr)` 构建参数化与展示用 WHERE 子句."""
    dt = (db_type or "").strip().upper()
    ph = sql_param_placeholder(param_style)
    exec_parts: List[str] = []
    disp_parts: List[str] = []
    params: List[Any] = []

    for col_name, val, cast_type, is_sys in conditions:
        lhs = col_name if is_sys else quote_dialect_ident(col_name, dt)
        if val is None:
            exec_parts.append(f"{lhs} IS NULL")
            disp_parts.append(f"{lhs} IS NULL")
            continue

        lit = format_sql_literal(val, dt)
        if is_sys and cast_type == "oracle_rowid":
            disp_parts.append(f"{lhs} = CHARTOROWID({lit})")
            if param_style == "literal":
                exec_parts.append(f"{lhs} = CHARTOROWID({lit})")
            else:
                exec_parts.append(f"{lhs} = CHARTOROWID({ph})")
                params.append(str(val))
        elif is_sys and cast_type in ("oid", "tid", "integer") and dt in ("DWS", "PGSQL", "KINGBASE"):
            disp_parts.append(f"{lhs} = CAST({lit} AS {cast_type})")
            if param_style == "literal":
                exec_parts.append(f"{lhs} = CAST({lit} AS {cast_type})")
            else:
                exec_parts.append(f"{lhs} = CAST({ph} AS {cast_type})")
                params.append(int(val) if cast_type == "integer" and str(val).lstrip("-").isdigit() else str(val))
        else:
            disp_parts.append(f"{lhs} = {lit}")
            if param_style == "literal":
                exec_parts.append(f"{lhs} = {lit}")
            else:
                exec_parts.append(f"{lhs} = {ph}")
                params.append(val)

    if not exec_parts:
        raise ValueError("无法为该行构建有效的定位 WHERE 条件（缺少任何可用定位列）")
    return " AND ".join(exec_parts), params, " AND ".join(disp_parts)


@dataclass
class PlannedDmlItem:
    item_index: int
    op_type: str  # UPDATE | INSERT | DELETE
    row_ref: str  # 前端行标识，便于报错高亮定位
    locator_tier: str
    locator_columns: List[str]
    needs_preflight_count: bool
    preflight_sql: str
    preflight_params: List[Any]
    forward_sql_exec: str
    forward_params: List[Any]
    forward_sql_display: str
    rollback_sql_exec: str
    rollback_params: List[Any]
    rollback_sql_display: str
    before_row: Dict[str, Any]
    after_row: Dict[str, Any]
    changed_columns: List[str] = field(default_factory=list)
    pg_returning_pk: List[str] = field(default_factory=list)


def plan_dml_batch(
    *,
    db_type: str,
    driver_track: str,
    meta: TableMeta,
    locator_tier: str,
    locator_columns: Sequence[str],
    operations: Sequence[Dict[str, Any]],
) -> Tuple[List[PlannedDmlItem], List[str]]:
    """为整批行变更（UPDATE/INSERT/DELETE）生成经过安全校验的正向与逆向回滚 DML 执行计划."""
    dt = (db_type or "").strip().upper()
    param_style = detect_driver_param_style(dt, driver_track)
    ph = sql_param_placeholder(param_style)
    target_ref = format_qualified_table(meta.schema_name, meta.table_name, dt)

    col_by_low: Dict[str, ColumnMeta] = {c.column_name.lower(): c for c in (meta.columns or [])}
    dist_low = {k.lower() for k in (meta.distribute_keys or [])} if dt == "DWS" else set()
    pk_cols = [col_by_low[k.lower()].column_name for k in (meta.primary_keys or []) if k.lower() in col_by_low]
    uk_not_null = []
    for grp in meta.unique_keys or []:
        if grp and all(c.lower() in col_by_low and col_by_low[c.lower()].is_not_null for c in grp):
            uk_not_null = [col_by_low[c.lower()].column_name for c in grp]
            break

    eff_tier = (locator_tier or "ALL_COLUMNS").strip().upper()
    eff_loc_cols = [str(c) for c in (locator_columns or []) if str(c).strip()]
    warnings: List[str] = []
    if eff_tier == "ALL_COLUMNS":
        warnings.append("当前表无主键/唯一键且无可用物理行号，将按全字段原值匹配并强制校验每条语句仅命中 1 行。")
    elif eff_tier == "CUSTOM_KEY":
        warnings.append(f"当前使用用户自定义虚拟唯一键 ({', '.join(eff_loc_cols)})，提交前将做单行命中校验。")
    if not supports_atomic_transaction(dt):
        warnings.append(f"{dt} 可能不支持跨多语句原子回滚，系统将在执行任何写入前先对全部修改/删除行执行单行命中预检。")

    planned: List[PlannedDmlItem] = []

    for idx, op in enumerate(operations):
        op_type = str(op.get("op_type") or "").strip().upper()
        row_ref = str(op.get("row_ref") or f"row_{idx}")
        if op_type not in ("UPDATE", "INSERT", "DELETE"):
            raise ValueError(f"不支持的变更操作类型: {op_type!r}")

        raw_before = op.get("before_row") or {}
        raw_after = op.get("after_row") or {}
        raw_changes = op.get("changes") or {}
        row_token = op.get("row_token") or {}

        # 规整 before / after 为真实物理列字典
        before_row: Dict[str, Any] = {}
        for k, v in raw_before.items():
            cm = col_by_low.get(str(k).lower())
            if cm is not None:
                before_row[cm.column_name] = v

        after_row: Dict[str, Any] = dict(before_row)
        for k, v in raw_after.items():
            cm = col_by_low.get(str(k).lower())
            if cm is not None:
                after_row[cm.column_name] = v

        if op_type == "UPDATE":
            if not isinstance(raw_changes, dict) or not raw_changes:
                raise ValueError(f"第 {idx + 1} 条 UPDATE 变更缺少修改字段")

            set_exec: List[str] = []
            set_disp: List[str] = []
            set_params: List[Any] = []
            changed_cols: List[str] = []

            for raw_col, new_val in raw_changes.items():
                cm = col_by_low.get(str(raw_col).lower())
                if cm is None:
                    raise ValueError(f"字段 {raw_col!r} 不属于物理表 {meta.table_name}，禁止更新")
                if cm.column_name.lower() in dist_low:
                    raise ValueError(
                        f"分布式表分布键字段 {cm.column_name} 不支持直接 UPDATE，请通过「复制为新行 + 标记删除旧行」完成"
                    )
                if _BINARY_TYPE_RE.search(cm.data_type or "") or is_truncated_binary_value(new_val):
                    raise ValueError(f"二进制大字段 {cm.column_name} 已启用只读保护，禁止直接编辑")
                coerced = coerce_cell_value_for_column(new_val, cm)
                after_row[cm.column_name] = coerced
                changed_cols.append(cm.column_name)

                q_col = quote_dialect_ident(cm.column_name, dt)
                if coerced is None:
                    set_exec.append(f"{q_col} = NULL")
                    set_disp.append(f"{q_col} = NULL")
                elif param_style == "literal":
                    lit = format_sql_literal(coerced, dt)
                    set_exec.append(f"{q_col} = {lit}")
                    set_disp.append(f"{q_col} = {lit}")
                else:
                    set_exec.append(f"{q_col} = {ph}")
                    set_disp.append(f"{q_col} = {format_sql_literal(coerced, dt)}")
                    set_params.append(coerced)

            # 构建定位 WHERE 条件（使用旧值 / 隐藏 token）
            where_conds, used_tier, used_cols = _build_row_locator_conditions(
                db_type=dt,
                meta=meta,
                locator_tier=eff_tier,
                locator_columns=eff_loc_cols,
                row_snapshot=before_row,
                row_token=row_token,
                col_by_low=col_by_low,
            )
            where_exec, where_params, where_disp = _build_where_clause_from_conditions(
                where_conds, dt, param_style
            )

            fwd_exec = f"UPDATE {target_ref} SET {', '.join(set_exec)} WHERE {where_exec}"
            fwd_params = set_params + where_params
            fwd_disp = f"UPDATE {target_ref} SET {', '.join(set_disp)} WHERE {where_disp}"

            # 预检 SQL（无强键或非事务库必跑）
            needs_preflight = used_tier in ("ALL_COLUMNS", "CUSTOM_KEY") or not supports_atomic_transaction(dt)
            pf_sql = f"SELECT COUNT(*) FROM {target_ref} WHERE {where_exec}"
            pf_params = list(where_params)

            # 逆向回滚 SQL：把改过的列还原为 before_row 的旧值，WHERE 使用变更后的定位键
            rb_set_exec: List[str] = []
            rb_set_disp: List[str] = []
            rb_set_params: List[Any] = []
            for c_nm in changed_cols:
                cm = col_by_low[c_nm.lower()]
                old_v = coerce_cell_value_for_column(before_row.get(c_nm), cm)
                q_col = quote_dialect_ident(c_nm, dt)
                if old_v is None:
                    rb_set_exec.append(f"{q_col} = NULL")
                    rb_set_disp.append(f"{q_col} = NULL")
                elif param_style == "literal":
                    lit = format_sql_literal(old_v, dt)
                    rb_set_exec.append(f"{q_col} = {lit}")
                    rb_set_disp.append(f"{q_col} = {lit}")
                else:
                    rb_set_exec.append(f"{q_col} = {ph}")
                    rb_set_disp.append(f"{q_col} = {format_sql_literal(old_v, dt)}")
                    rb_set_params.append(old_v)

            # MVCC 注意：PG/DWS UPDATE 后 ctid 会变，因此 PHYSICAL_ROWID 在 PG/DWS 的回滚 WHERE 改用变更后完整列快照
            rb_tier = used_tier
            if used_tier == "PHYSICAL_ROWID" and dt in ("DWS", "PGSQL", "KINGBASE"):
                rb_tier = "ALL_COLUMNS"
            rb_where_conds, _, _ = _build_row_locator_conditions(
                db_type=dt,
                meta=meta,
                locator_tier=rb_tier,
                locator_columns=used_cols if rb_tier != "ALL_COLUMNS" else [],
                row_snapshot=after_row,
                row_token=row_token if rb_tier == "PHYSICAL_ROWID" else {},
                col_by_low=col_by_low,
            )
            rb_where_exec, rb_where_params, rb_where_disp = _build_where_clause_from_conditions(
                rb_where_conds, dt, param_style
            )
            rb_exec = f"UPDATE {target_ref} SET {', '.join(rb_set_exec)} WHERE {rb_where_exec}"
            rb_params = rb_set_params + rb_where_params
            rb_disp = f"UPDATE {target_ref} SET {', '.join(rb_set_disp)} WHERE {rb_where_disp}"

            planned.append(
                PlannedDmlItem(
                    item_index=idx,
                    op_type="UPDATE",
                    row_ref=row_ref,
                    locator_tier=used_tier,
                    locator_columns=used_cols,
                    needs_preflight_count=needs_preflight,
                    preflight_sql=pf_sql,
                    preflight_params=pf_params,
                    forward_sql_exec=fwd_exec,
                    forward_params=fwd_params,
                    forward_sql_display=fwd_disp,
                    rollback_sql_exec=rb_exec,
                    rollback_params=rb_params,
                    rollback_sql_display=rb_disp,
                    before_row=before_row,
                    after_row=after_row,
                    changed_columns=changed_cols,
                )
            )
            continue

        if op_type == "DELETE":
            where_conds, used_tier, used_cols = _build_row_locator_conditions(
                db_type=dt,
                meta=meta,
                locator_tier=eff_tier,
                locator_columns=eff_loc_cols,
                row_snapshot=before_row,
                row_token=row_token,
                col_by_low=col_by_low,
            )
            where_exec, where_params, where_disp = _build_where_clause_from_conditions(
                where_conds, dt, param_style
            )
            fwd_exec = f"DELETE FROM {target_ref} WHERE {where_exec}"
            fwd_params = list(where_params)
            fwd_disp = f"DELETE FROM {target_ref} WHERE {where_disp}"

            needs_preflight = used_tier in ("ALL_COLUMNS", "CUSTOM_KEY") or not supports_atomic_transaction(dt)
            pf_sql = f"SELECT COUNT(*) FROM {target_ref} WHERE {where_exec}"
            pf_params = list(where_params)

            # 逆向回滚 SQL：INSERT 回删除前的完整行快照（跳过截断二进制列）
            rb_cols: List[str] = []
            rb_vals_exec: List[str] = []
            rb_vals_disp: List[str] = []
            rb_params: List[Any] = []
            for cm in meta.columns or []:
                if cm.column_name not in before_row:
                    continue
                val = before_row[cm.column_name]
                if _BINARY_TYPE_RE.search(cm.data_type or "") or is_truncated_binary_value(val):
                    continue
                coerced = coerce_cell_value_for_column(val, cm)
                rb_cols.append(quote_dialect_ident(cm.column_name, dt))
                if coerced is None:
                    rb_vals_exec.append("NULL")
                    rb_vals_disp.append("NULL")
                elif param_style == "literal":
                    lit = format_sql_literal(coerced, dt)
                    rb_vals_exec.append(lit)
                    rb_vals_disp.append(lit)
                else:
                    rb_vals_exec.append(ph)
                    rb_vals_disp.append(format_sql_literal(coerced, dt))
                    rb_params.append(coerced)

            if rb_cols:
                rb_exec = f"INSERT INTO {target_ref} ({', '.join(rb_cols)}) VALUES ({', '.join(rb_vals_exec)})"
                rb_disp = f"INSERT INTO {target_ref} ({', '.join(rb_cols)}) VALUES ({', '.join(rb_vals_disp)})"
            else:
                rb_exec = ""
                rb_disp = "-- 无足够列快照可用于逆向恢复此删除行"
                rb_params = []

            planned.append(
                PlannedDmlItem(
                    item_index=idx,
                    op_type="DELETE",
                    row_ref=row_ref,
                    locator_tier=used_tier,
                    locator_columns=used_cols,
                    needs_preflight_count=needs_preflight,
                    preflight_sql=pf_sql,
                    preflight_params=pf_params,
                    forward_sql_exec=fwd_exec,
                    forward_params=fwd_params,
                    forward_sql_display=fwd_disp,
                    rollback_sql_exec=rb_exec,
                    rollback_params=rb_params,
                    rollback_sql_display=rb_disp,
                    before_row=before_row,
                    after_row={},
                )
            )
            continue

        # op_type == "INSERT"
        omitted_defaults = {str(c).lower() for c in (op.get("omit_default_columns") or [])}
        ins_cols: List[str] = []
        ins_col_names: List[str] = []
        ins_vals_exec: List[str] = []
        ins_vals_disp: List[str] = []
        ins_params: List[Any] = []
        clean_after: Dict[str, Any] = {}

        for cm in meta.columns or []:
            c_nm = cm.column_name
            c_low = c_nm.lower()
            if c_nm not in after_row:
                continue
            if c_low in omitted_defaults:
                continue
            raw_v = after_row[c_nm]
            if _BINARY_TYPE_RE.search(cm.data_type or "") or is_truncated_binary_value(raw_v):
                continue
            # 新增行中对带 DEFAULT 或自增列若保持 None 且未显式填值，自动省略由数据库生成
            is_auto = bool(
                (cm.column_default and _AUTO_INC_DEFAULT_RE.search(str(cm.column_default)))
                or ("SERIAL" in (cm.data_type or "").upper())
                or (dt == "SQLITE" and len(pk_cols) == 1 and pk_cols[0].lower() == c_low and cm.data_type.strip().upper() == "INTEGER")
            )
            if raw_v is None and (cm.column_default is not None or is_auto) and c_low not in {
                str(k).lower() for k in (op.get("explicit_null_columns") or [])
            }:
                continue

            coerced = coerce_cell_value_for_column(raw_v, cm)
            clean_after[c_nm] = coerced
            ins_cols.append(quote_dialect_ident(c_nm, dt))
            ins_col_names.append(c_nm)
            if coerced is None:
                ins_vals_exec.append("NULL")
                ins_vals_disp.append("NULL")
            elif param_style == "literal":
                lit = format_sql_literal(coerced, dt)
                ins_vals_exec.append(lit)
                ins_vals_disp.append(lit)
            else:
                ins_vals_exec.append(ph)
                ins_vals_disp.append(format_sql_literal(coerced, dt))
                ins_params.append(coerced)

        if not ins_cols:
            if dt in ("DWS", "PGSQL", "KINGBASE", "SQLITE"):
                fwd_exec = f"INSERT INTO {target_ref} DEFAULT VALUES"
                fwd_disp = fwd_exec
            else:
                raise ValueError(f"第 {idx + 1} 条新增行未填写任何有效字段值")
        else:
            fwd_exec = f"INSERT INTO {target_ref} ({', '.join(ins_cols)}) VALUES ({', '.join(ins_vals_exec)})"
            fwd_disp = f"INSERT INTO {target_ref} ({', '.join(ins_cols)}) VALUES ({', '.join(ins_vals_disp)})"

        # 逆向回滚 SQL：优先用已填写的 PK/UK，否则用全部已插入列
        rb_key_cols: List[str] = []
        if pk_cols and all(k in clean_after and clean_after[k] is not None for k in pk_cols):
            rb_key_cols = list(pk_cols)
        elif uk_not_null and all(k in clean_after and clean_after[k] is not None for k in uk_not_null):
            rb_key_cols = list(uk_not_null)
        else:
            rb_key_cols = list(ins_col_names)

        if rb_key_cols:
            rb_conds = [(c, clean_after.get(c), None, False) for c in rb_key_cols]
            rb_where_exec, rb_where_params, rb_where_disp = _build_where_clause_from_conditions(
                rb_conds, dt, param_style
            )
            rb_exec = f"DELETE FROM {target_ref} WHERE {rb_where_exec}"
            rb_params = list(rb_where_params)
            rb_disp = f"DELETE FROM {target_ref} WHERE {rb_where_disp}"
        else:
            rb_exec = ""
            rb_params = []
            rb_disp = "-- 新增行全由数据库生成默认值，待提交捕获主键后自动补全回滚 SQL"

        # 对 PGSQL/DWS 且主键未在插入值中指定时，可在执行阶段尝试 RETURNING 主键以精确记录回滚条件
        pg_ret_pk: List[str] = []
        if dt in ("PGSQL", "DWS", "KINGBASE") and pk_cols and not all(k in clean_after for k in pk_cols):
            pg_ret_pk = list(pk_cols)

        planned.append(
            PlannedDmlItem(
                item_index=idx,
                op_type="INSERT",
                row_ref=row_ref,
                locator_tier="PRIMARY_KEY" if pk_cols and rb_key_cols == pk_cols else eff_tier,
                locator_columns=rb_key_cols,
                needs_preflight_count=False,
                preflight_sql="",
                preflight_params=[],
                forward_sql_exec=fwd_exec,
                forward_params=ins_params,
                forward_sql_display=fwd_disp,
                rollback_sql_exec=rb_exec,
                rollback_params=rb_params,
                rollback_sql_display=rb_disp,
                before_row={},
                after_row=clean_after,
                changed_columns=ins_col_names,
                pg_returning_pk=pg_ret_pk,
            )
        )

    return planned, warnings


def _build_row_locator_conditions(
    *,
    db_type: str,
    meta: TableMeta,
    locator_tier: str,
    locator_columns: Sequence[str],
    row_snapshot: Dict[str, Any],
    row_token: Dict[str, Any],
    col_by_low: Dict[str, ColumnMeta],
) -> Tuple[List[Tuple[str, Any, Optional[str], bool]], str, List[str]]:
    """根据四级定位策略与行快照/隐藏 token 构建精确 WHERE 条件列表."""
    dt = (db_type or "").strip().upper()
    tier = (locator_tier or "ALL_COLUMNS").strip().upper()
    token_phys = row_token.get("physical") if isinstance(row_token, dict) else None
    token_keys = row_token.get("keys") if isinstance(row_token, dict) else None

    # 1. 物理/分布式行号定位
    if tier == "PHYSICAL_ROWID" and isinstance(token_phys, dict) and token_phys:
        specs = get_physical_rowid_candidates(dt, meta)
        for spec in specs:
            if all(col_expr in token_phys and token_phys[col_expr] is not None for col_expr, _ in spec.columns):
                conds: List[Tuple[str, Any, Optional[str], bool]] = []
                used: List[str] = []
                for col_expr, cast_tp in spec.columns:
                    eff_cast = "oracle_rowid" if (spec.use_oracle_rowid_funcs and col_expr.upper() == "ROWID") else cast_tp
                    conds.append((col_expr, token_phys[col_expr], eff_cast, True))
                    used.append(col_expr)
                return conds, "PHYSICAL_ROWID", used

    # 2. 逻辑键定位 (PRIMARY_KEY / UNIQUE_KEY / CUSTOM_KEY)
    if tier in ("PRIMARY_KEY", "UNIQUE_KEY", "CUSTOM_KEY") and locator_columns:
        conds = []
        used = []
        complete = True
        for raw_c in locator_columns:
            cm = col_by_low.get(str(raw_c).lower())
            if cm is None:
                complete = False
                break
            c_nm = cm.column_name
            if c_nm in row_snapshot:
                val = coerce_cell_value_for_column(row_snapshot[c_nm], cm)
            elif isinstance(token_keys, dict) and c_nm in token_keys:
                val = coerce_cell_value_for_column(token_keys[c_nm], cm)
            else:
                complete = False
                break
            conds.append((c_nm, val, None, False))
            used.append(c_nm)
        if complete and conds:
            return conds, tier, used

    # 3. 回退全字段快照匹配（自动跳过二进制大对象与截断值）
    all_conds: List[Tuple[str, Any, Optional[str], bool]] = []
    all_used: List[str] = []
    for cm in meta.columns or []:
        c_nm = cm.column_name
        if c_nm not in row_snapshot:
            continue
        raw_v = row_snapshot[c_nm]
        if _BINARY_TYPE_RE.search(cm.data_type or "") or is_truncated_binary_value(raw_v):
            continue
        val = coerce_cell_value_for_column(raw_v, cm)
        all_conds.append((c_nm, val, None, False))
        all_used.append(c_nm)

    if not all_conds:
        raise ValueError(f"表 {meta.table_name} 缺少可用于定位目标行的有效字段值")
    return all_conds, "ALL_COLUMNS", all_used
