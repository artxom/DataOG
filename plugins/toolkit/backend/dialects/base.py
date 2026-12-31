"""多数据库方言抽象层、严格日期解析器与通用元数据模型 (dialects/base.py)."""

from __future__ import annotations

import abc
import dataclasses
import datetime
import enum
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from ..db_session import ManagedDbSession

SYSTEM_SCHEMAS = frozenset(
    {
        "pg_catalog",
        "information_schema",
        "pg_toast",
        "pg_temp_1",
        "pg_toast_temp_1",
        "cstore",
        "dbe_perf",
        "snapshot",
        "db4ai",
        "pkg_service",
        "blockchain",
        "dbe_pldeveloper",
        "dbe_pldebugger",
        "dbe_sql_util",
        "sqladvisor",
        "sys",
        "system",
        "mysql",
        "performance_schema",
        "ndbinfo",
        "__internal_schema",
    }
)


class DateFormatKind(str, enum.Enum):
    """日期字段底层存储格式枚举."""

    AUTO = "auto"
    YYYYMMDD = "YYYYMMDD"
    YYYY_MM_DD = "YYYY-MM-DD"
    YYYY_SLASH_MM_DD = "YYYY/MM/DD"
    INT_YYYYMMDD = "INT_YYYYMMDD"
    DATE = "DATE"
    TIMESTAMP_RANGE = "TIMESTAMP_RANGE"


_DATE_SEP_RE = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$")
_DATE_COMPACT_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
_DATETIME_BOUND_RE = re.compile(
    r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})"
    r"(?:[ T](\d{1,2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?)?"
    r"(?:\s*(?:Z|[+-]\d{2}(?::?\d{2})?))?$"
)
SAFE_NODE_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")
_META_QUERY_MARKERS = (
    "pgxc_stat_activity",
    "pg_stat_activity",
    "pg_terminate_backend",
    "pg_terminate_session",
    "pg_cancel_backend",
    "kill_lock",
    "pgxc_locks",
    "pg_locks",
)


def validate_node_name(node: str) -> str:
    """严格校验 DWS CN 节点名白名单，杜绝 EXECUTE DIRECT ON 拼接注入."""
    clean = str(node or "").strip()
    if not clean or not SAFE_NODE_NAME_RE.match(clean):
        raise ValueError(f"非法集群节点名: {node!r}")
    return clean


def validate_pid(pid: Any) -> int:
    """强校验后端会话 PID 为正整数，拒绝注入或非法类型."""
    if isinstance(pid, bool):
        raise ValueError(f"非法进程 PID: {pid!r}")
    if isinstance(pid, int):
        val = pid
    else:
        raw = str(pid or "").strip()
        if not raw.isdigit():
            raise ValueError(f"非法进程 PID: {pid!r}")
        val = int(raw)
    if val <= 0:
        raise ValueError(f"非法进程 PID（必须为正整数）: {pid!r}")
    return val


def is_meta_monitor_query(query: str) -> bool:
    """识别监控/查杀自身类查询语句，避免自伤与误报."""
    low = str(query or "").lower()
    if not low.strip():
        return False
    return any(m in low for m in _META_QUERY_MARKERS)


def make_short_query(query: str, limit: int = 80) -> str:
    """将多行 SQL 折叠为单行紧凑预览片段."""
    flat = " ".join(str(query or "").replace("\r", " ").replace("\n", " ").split())
    if len(flat) <= limit:
        return flat
    return flat[: max(1, limit - 1)] + "…"


def match_query_against_tables(
    query: str,
    targets: Sequence[Tuple[str, str, str]],
    *,
    match_mode: str = "word_boundary",
) -> List[str]:
    """判断 SQL 文本命中的目标表清单（支持词边界精确匹配与兼容原存储过程的模糊包含）."""
    q = str(query or "")
    if not q.strip() or not targets:
        return []
    mode = str(match_mode or "word_boundary").strip().lower()
    q_low = q.lower()
    hits: List[str] = []
    for sch, tbl, disp in targets:
        clean_tbl = str(tbl or "").strip().strip('"').strip("`")
        clean_sch = str(sch or "").strip().strip('"').strip("`")
        label = str(disp or (f"{clean_sch}.{clean_tbl}" if clean_sch else clean_tbl))
        if not clean_tbl:
            continue
        if mode == "fuzzy_ilike":
            token = f"{clean_sch}.{clean_tbl}".lower() if clean_sch else clean_tbl.lower()
            if token in q_low or (clean_sch and clean_tbl.lower() in q_low and f".{clean_tbl.lower()}" not in q_low):
                if label not in hits:
                    hits.append(label)
            continue

        # 默认 word_boundary 词边界精确匹配：防 t_order 误命中 t_order_bak 或 other_schema.t_order
        esc_tbl = re.escape(clean_tbl)
        if clean_sch:
            esc_sch = re.escape(clean_sch)
            pat_qualified = re.compile(
                rf'(?<![a-zA-Z0-9_$])["`]?{esc_sch}["`]?\s*\.\s*["`]?{esc_tbl}["`]?(?![a-zA-Z0-9_$])',
                re.IGNORECASE,
            )
            pat_unqualified = re.compile(
                rf'(?<![a-zA-Z0-9_$.])["`]?{esc_tbl}["`]?(?![a-zA-Z0-9_$])',
                re.IGNORECASE,
            )
            if pat_qualified.search(q) or pat_unqualified.search(q):
                if label not in hits:
                    hits.append(label)
        else:
            pat_bare = re.compile(
                rf'(?<![a-zA-Z0-9_$])["`]?{esc_tbl}["`]?(?![a-zA-Z0-9_$])',
                re.IGNORECASE,
            )
            if pat_bare.search(q):
                if label not in hits:
                    hits.append(label)
    return hits


VALID_SAMPLE_MODES = frozenset({"all", "limit", "percent"})
MAX_SAMPLE_LIMIT = 100_000_000


def parse_sampling_options(options: Optional[Dict[str, Any]]) -> Tuple[str, int, float]:
    """解析并校验复制数据抽样/限流规则，返回 (sample_mode, sample_limit, sample_percent).

    - all: 全量复制 -> ("all", 0, 100.0)
    - limit: 每表每天限制最多 sample_limit 行 -> ("limit", N >= 1, 100.0)
    - percent: 每表每天按比例随机抽样（可叠加 sample_limit 封顶）-> ("percent", cap >= 0, 0.01 <= pct <= 100.0)
    """
    opts = options if isinstance(options, dict) else {}
    raw_mode = str(opts.get("sample_mode") or "all").strip().lower()
    if raw_mode not in VALID_SAMPLE_MODES:
        raise ValueError(f"非法抽样模式 [{raw_mode}]，可选: {', '.join(sorted(VALID_SAMPLE_MODES))}")

    if raw_mode == "all":
        return ("all", 0, 100.0)

    raw_limit = opts.get("sample_limit")
    try:
        limit_val = int(raw_limit) if (raw_limit is not None and str(raw_limit).strip() != "") else 0
    except (TypeError, ValueError) as exc:
        raise ValueError(f"非法抽样行数上限 [{raw_limit}]，请填写正整数") from exc
    if limit_val < 0 or limit_val > MAX_SAMPLE_LIMIT:
        raise ValueError(f"抽样行数上限 [{limit_val}] 超出合法范围 (0 ~ {MAX_SAMPLE_LIMIT:,})")

    if raw_mode == "limit":
        if limit_val < 1:
            raise ValueError("限行数模式下 sample_limit 必须大于等于 1")
        return ("limit", limit_val, 100.0)

    # raw_mode == "percent"
    raw_pct = opts.get("sample_percent")
    try:
        pct_val = float(10.0 if (raw_pct is None or str(raw_pct).strip() == "") else raw_pct)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"非法抽样比例 [{raw_pct}]，请填写 0.01 ~ 100 之间的数字") from exc
    if pct_val < 0.01 or pct_val > 100.0:
        raise ValueError(f"抽样比例 [{pct_val}] 超出合法范围 (0.01 ~ 100)")
    return ("percent", limit_val, round(pct_val, 4))


def format_sample_percent(percent: float) -> str:
    """将抽样百分比格式化为紧凑文本（如 10.0 -> '10', 0.5 -> '0.5', 12.25 -> '12.25'）."""
    txt = f"{float(percent):.2f}".rstrip("0").rstrip(".")
    return txt or "0"


def format_sampling_label(options: Optional[Dict[str, Any]]) -> str:
    """生成人类可读的简明抽样规则标签（全量模式返回空串）."""
    mode, limit_n, pct = parse_sampling_options(options)
    if mode == "limit":
        return f"限 {limit_n:,} 行/天"
    if mode == "percent":
        pct_str = format_sample_percent(pct)
        if limit_n > 0:
            return f"抽样 {pct_str}% · 封顶 {limit_n:,} 行/天"
        return f"抽样 {pct_str}%"
    return ""


def build_sampling_summary(options: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """构造用于预检、审计快照与回执展示的结构化抽样摘要."""
    mode, limit_n, pct = parse_sampling_options(options)
    return {
        "mode": mode,
        "limit": limit_n,
        "percent": pct,
        "label": format_sampling_label({"sample_mode": mode, "sample_limit": limit_n, "sample_percent": pct}),
    }


def estimate_sampled_rows(source_rows: int, options: Optional[Dict[str, Any]]) -> int:
    """根据源日行数与抽样配置估算单日写入行数（保留负数表示源日统计失败）."""
    if source_rows <= 0:
        return int(source_rows)
    mode, limit_n, pct = parse_sampling_options(options)
    if mode == "all":
        return int(source_rows)
    if mode == "limit":
        return min(int(source_rows), limit_n)
    est = int(round(int(source_rows) * (pct / 100.0)))
    if limit_n > 0:
        est = min(est, limit_n)
    return max(0, min(int(source_rows), est))


def format_ratio_literal(percent: float) -> str:
    """将百分比转为不含科学计数法的 SQL 浮点字面量（如 0.01% -> '0.0001', 10% -> '0.1'）."""
    ratio = max(0.000001, min(1.0, float(percent) / 100.0))
    txt = f"{ratio:.6f}".rstrip("0").rstrip(".")
    return txt or "0"


def clean_column_name_input(raw: Any) -> str:
    """清洗用户或元数据中的列名（剥离反引号、双引号、首尾空白及零宽/不间断空格）."""
    s = str(raw or "").strip()
    if not s:
        return ""
    s = s.strip(" \t\r\n\u00a0\u200b\ufeff")
    if len(s) >= 2 and ((s[0] == "`" and s[-1] == "`") or (s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        s = s[1:-1].strip(" \t\r\n\u00a0\u200b\ufeff")
    return s.strip("`\"'")


def extract_string_type_length(raw_type: str) -> Optional[int]:
    """提取 VARCHAR(N) / VARCHAR2(N) / CHAR(N) / CHARACTER VARYING(N) 中的声明长度 N."""
    rt = str(raw_type or "").strip().lower()
    if not rt:
        return None
    m = re.search(r"(?:character\s+varying|varchar2?|nvarchar2?|character|char|nchar)\s*\(\s*(\d+)", rt)
    if not m:
        return None
    try:
        return int(m.group(1))
    except Exception:
        return None


def classify_date_string_sample(sample: Any) -> Optional[Tuple[DateFormatKind, bool]]:
    """根据字符串样本内容识别日期存储格式（校验合法年月日避免 8 位纯编号误判）."""
    if sample is None:
        return None
    s = str(sample).strip().strip("'\"")
    if not s:
        return None
    m8 = re.match(r"^(\d{4})(\d{2})(\d{2})$", s)
    if m8:
        try:
            datetime.date(int(m8.group(1)), int(m8.group(2)), int(m8.group(3)))
            return (DateFormatKind.YYYYMMDD, False)
        except ValueError:
            return None
    m_dash = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", s)
    if m_dash:
        try:
            datetime.date(int(m_dash.group(1)), int(m_dash.group(2)), int(m_dash.group(3)))
            return (DateFormatKind.YYYY_MM_DD, False)
        except ValueError:
            return None
    m_slash = re.match(r"^(\d{4})/(\d{2})/(\d{2})$", s)
    if m_slash:
        try:
            datetime.date(int(m_slash.group(1)), int(m_slash.group(2)), int(m_slash.group(3)))
            return (DateFormatKind.YYYY_SLASH_MM_DD, False)
        except ValueError:
            return None
    m_ts = re.match(r"^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})", s)
    if m_ts:
        try:
            datetime.date(int(m_ts.group(1)), int(m_ts.group(2)), int(m_ts.group(3)))
            return (DateFormatKind.TIMESTAMP_RANGE, True)
        except ValueError:
            return None
    return None


def is_string_column_type(raw_type: str) -> bool:
    """判断数据库列底层是否为字符/文本类型（用于 TIMESTAMP_RANGE 字符串列安全生成 SQL）."""
    rt = str(raw_type or "").strip().lower()
    if not rt:
        return False
    return any(k in rt for k in ("char", "text", "string", "clob", "nvarchar", "nchar", "varchar"))


def parse_single_date(raw: str) -> datetime.date:
    """严格解析单个日期，拒绝非法日期与静默溢出（如 2026-02-30 / 2026-3-1 被误拼）."""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("日期不能为空")
    m = _DATE_SEP_RE.match(text)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return datetime.date(y, mo, d)
        except ValueError as exc:
            raise ValueError(f"非法日期 [{text}]: {exc}") from exc
    m2 = _DATE_COMPACT_RE.match(text)
    if m2:
        y, mo, d = int(m2.group(1)), int(m2.group(2)), int(m2.group(3))
        try:
            return datetime.date(y, mo, d)
        except ValueError as exc:
            raise ValueError(f"非法日期 [{text}]: {exc}") from exc
    raise ValueError(f"无法识别的日期格式 [{text}]，请使用 YYYY-MM-DD 或 YYYYMMDD")


def try_parse_boundary_date(raw: str) -> Optional[datetime.date]:
    """宽容解析分区上界字符串（仅接受整日或 00:00:00 零点边界，非零点时间边界返回 None 防止误截断）."""
    text = str(raw or "").strip()
    if not text:
        return None
    upper = text.upper()
    if upper in ("MAXVALUE", "MINVALUE", "DEFAULT", "NULL"):
        return None
    # 剥离 TO_DATE('...', ...) / DATE '...' / TIMESTAMP '...' / 单引号 / 双引号
    to_date_m = re.search(
        r"['\"](\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?:[ T]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?(?:\s*(?:Z|[+-]\d{2}(?::?\d{2})?))?|\d{8})['\"]",
        text,
    )
    if to_date_m:
        text = to_date_m.group(1).strip()
    else:
        text = text.strip("'\" ")
    m_dt = _DATETIME_BOUND_RE.match(text)
    if m_dt:
        hh = int(m_dt.group(4)) if m_dt.group(4) is not None else 0
        mi = int(m_dt.group(5)) if m_dt.group(5) is not None else 0
        ss = int(m_dt.group(6)) if m_dt.group(6) is not None else 0
        frac = int(m_dt.group(7)) if m_dt.group(7) is not None else 0
        if hh != 0 or mi != 0 or ss != 0 or frac != 0:
            # 非零点时间分区边界（如 12:00:00），拒绝按整日边界处理以免误截断
            return None
        try:
            return datetime.date(int(m_dt.group(1)), int(m_dt.group(2)), int(m_dt.group(3)))
        except ValueError:
            return None
    m_c = _DATE_COMPACT_RE.match(text)
    if m_c:
        try:
            return datetime.date(int(m_c.group(1)), int(m_c.group(2)), int(m_c.group(3)))
        except ValueError:
            return None
    return None


@dataclasses.dataclass
class ParsedTargetDates:
    """解析后的目标日期集合与元信息."""

    dates: List[datetime.date]
    swapped_ranges: List[str] = dataclasses.field(default_factory=list)
    raw_expression: str = ""

    @property
    def total_days(self) -> int:
        return len(self.dates)

    @property
    def start_date(self) -> datetime.date:
        return self.dates[0]

    @property
    def end_date(self) -> datetime.date:
        return self.dates[-1]

    def display_range(self) -> str:
        if not self.dates:
            return ""
        if len(self.dates) == 1:
            return self.dates[0].isoformat()
        # 判断是否为连续区间
        expected = (self.end_date - self.start_date).days + 1
        if expected == len(self.dates):
            return f"{self.start_date.isoformat()} ~ {self.end_date.isoformat()}"
        if len(self.dates) <= 5:
            return ", ".join(d.isoformat() for d in self.dates)
        return f"{self.start_date.isoformat()} ~ {self.end_date.isoformat()} (离散 {len(self.dates)} 天)"


def parse_target_dates(raw_expr: str, *, max_days: int = 90) -> ParsedTargetDates:
    """解析目标日期表达式：支持单日、区间 (~/../至)、逗号/换行分隔离散多日及混合写法."""
    text = str(raw_expr or "").strip()
    if not text:
        raise ValueError("目标日期不能为空")
    cap = max(1, min(3660, int(max_days or 90)))
    tokens = [t.strip() for t in re.split(r"[,，;\n]+", text) if t.strip()]
    if not tokens:
        raise ValueError("目标日期不能为空")

    date_set: set[datetime.date] = set()
    swapped: List[str] = []

    for tok in tokens:
        range_parts = re.split(r"\s*(?:~|\.\.|至|到)\s*", tok)
        if len(range_parts) == 1:
            date_set.add(parse_single_date(range_parts[0]))
        elif len(range_parts) == 2:
            d1 = parse_single_date(range_parts[0])
            d2 = parse_single_date(range_parts[1])
            if d1 > d2:
                swapped.append(f"{d1.isoformat()} ~ {d2.isoformat()} -> {d2.isoformat()} ~ {d1.isoformat()}")
                d1, d2 = d2, d1
            span = (d2 - d1).days + 1
            if span > cap:
                raise ValueError(
                    f"目标日期区间 [{d1.isoformat()} ~ {d2.isoformat()}] 共 {span} 天，超过当前安全上限 {cap} 天；如确认需要请调高「最大天数上限」"
                )
            cur = d1
            while cur <= d2:
                date_set.add(cur)
                cur += datetime.timedelta(days=1)
        else:
            raise ValueError(f"目标日期区间语法无效 [{tok}]，区间仅允许包含一个分隔符 (~)")

    ordered = sorted(date_set)
    if len(ordered) > cap:
        raise ValueError(
            f"目标日期总计 {len(ordered)} 天，超过当前安全上限 {cap} 天；如确认需要请调高「最大天数上限」"
        )
    return ParsedTargetDates(dates=ordered, swapped_ranges=swapped, raw_expression=text)


def compile_table_rule(
    raw_rule: str,
    *,
    default_schema: str = "",
    escape_underscore: bool = True,
) -> Tuple[str, str, bool]:
    """解析单条表规则为 (schema_pattern, table_pattern, is_wildcard).

    - 若规则不含 '%' 和 '*'（且 escape_underscore=True），视为精确匹配而非 LIKE 模糊匹配。
    - 返回的 pattern 为 Python 正则友好格式或供 `match_name()` 使用。
    """
    rule = str(raw_rule or "").strip().strip('"').strip("`")
    if not rule:
        return ("", "", False)
    if "." in rule:
        sp, tp = rule.split(".", 1)
        sp = sp.strip().strip('"').strip("`")
        tp = tp.strip().strip('"').strip("`")
    else:
        sp = str(default_schema or "").strip()
        tp = rule
    has_wild = ("%" in sp) or ("*" in sp) or ("%" in tp) or ("*" in tp) or (not escape_underscore and ("_" in sp or "_" in tp))
    return (sp, tp, has_wild)


def pattern_matches(value: str, pattern: str, *, escape_underscore: bool = True, case_insensitive: bool = True) -> bool:
    """将 SQL LIKE/通配模式转换为严格正则进行本地匹配，杜绝下划线误命中."""
    if not pattern:
        return True
    v = value.lower() if case_insensitive else value
    p = pattern.lower() if case_insensitive else pattern
    # 若不含通配符且转义下划线，直接精确相等
    if "%" not in p and "*" not in p and (escape_underscore or "_" not in p):
        return v == p
    regex_parts: List[str] = ["^"]
    for ch in p:
        if ch in ("%", "*"):
            regex_parts.append(".*")
        elif ch == "_" and not escape_underscore:
            regex_parts.append(".")
        else:
            regex_parts.append(re.escape(ch))
    regex_parts.append("$")
    return re.match("".join(regex_parts), v) is not None


def parse_pg_array_text(raw: Any) -> List[str]:
    """兼容 psycopg2 返回的 Python list 与 JDBC 返回的 PostgreSQL 数组字符串 '{a,b}'."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(x) for x in raw]
    text = str(raw).strip()
    if not text:
        return []
    if text.startswith("{") and text.endswith("}"):
        inner = text[1:-1]
        if not inner:
            return []
        items: List[str] = []
        buf: List[str] = []
        in_quote = False
        esc = False
        for ch in inner:
            if esc:
                buf.append(ch)
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_quote = not in_quote
            elif ch == "," and not in_quote:
                items.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
        items.append("".join(buf).strip())
        return items
    return [text]


@dataclasses.dataclass(frozen=True)
class DialectCapabilities:
    """数据库方言能力声明清单."""

    dialect_id: str
    display_name: str
    identifier_quote: str = '"'
    supports_transactional_ddl: bool = False
    supports_dml_rollback: bool = True
    supports_savepoint: bool = False
    supports_split_partition: bool = False
    supports_insert_overwrite: bool = False
    supports_acid_delete: bool = True
    rowcount_reliable: bool = True
    default_commit_mode: str = "per_table"  # "per_table" | "per_day"
    supports_session_kill: bool = False
    session_kill_mode: str = "pg_backend"  # "pg_backend" | "inceptor_lock_txn"
    supports_ddl_extract: bool = False
    supports_physical_tuning: bool = False
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class ColumnMeta:
    name: str
    raw_type: str
    ordinal: int = 0
    is_nullable: bool = True
    is_primary_key: bool = False
    is_generated: bool = False
    is_identity_always: bool = False
    is_partition_key: bool = False


@dataclasses.dataclass
class PartitionRangeItem:
    name: str
    upper_bound_raw: str = ""
    upper_bound_date: Optional[datetime.date] = None
    lower_bound_date: Optional[datetime.date] = None
    is_maxvalue: bool = False
    is_default: bool = False
    list_values: List[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class PartitionInfo:
    is_partitioned: bool = False
    strategy: str = "none"  # none | range | interval | list | hash | hive_single | hive_multi | value | unknown
    partition_keys: List[str] = dataclasses.field(default_factory=list)
    date_col_is_partition_key: bool = False
    has_subpartitions: bool = False
    has_default_partition: bool = False
    has_maxvalue_partition: bool = False
    has_global_index: bool = False
    partitions: List[PartitionRangeItem] = dataclasses.field(default_factory=list)
    raw_detail: str = ""

    def clone(self) -> "PartitionInfo":
        return PartitionInfo(
            is_partitioned=self.is_partitioned,
            strategy=self.strategy,
            partition_keys=list(self.partition_keys),
            date_col_is_partition_key=self.date_col_is_partition_key,
            has_subpartitions=self.has_subpartitions,
            has_default_partition=self.has_default_partition,
            has_maxvalue_partition=self.has_maxvalue_partition,
            has_global_index=self.has_global_index,
            partitions=[
                PartitionRangeItem(
                    name=p.name,
                    upper_bound_raw=p.upper_bound_raw,
                    upper_bound_date=p.upper_bound_date,
                    lower_bound_date=p.lower_bound_date,
                    is_maxvalue=p.is_maxvalue,
                    is_default=p.is_default,
                    list_values=list(p.list_values),
                )
                for p in self.partitions
            ],
            raw_detail=self.raw_detail,
        )


@dataclasses.dataclass
class TableInspectMeta:
    schema_name: str
    table_name: str
    object_type: str = "TABLE"  # TABLE | VIEW | EXTERNAL_TABLE | PARTITIONED_TABLE
    storage_engine: str = "STANDARD"  # STANDARD | ORC_ACID | HOLODESK | HIVE_NON_ACID | COLUMN_STORE | ROW_STORE
    is_transactional: bool = True
    columns: List[ColumnMeta] = dataclasses.field(default_factory=list)
    date_column: Optional[ColumnMeta] = None
    detected_date_format: DateFormatKind = DateFormatKind.YYYY_MM_DD
    format_detection_source: str = "type"
    has_non_midnight_time: bool = False
    partition_info: PartitionInfo = dataclasses.field(default_factory=PartitionInfo)
    pk_columns: List[str] = dataclasses.field(default_factory=list)
    unique_constraints_missing_date: List[str] = dataclasses.field(default_factory=list)
    sql_compatibility: str = ""
    warnings: List[str] = dataclasses.field(default_factory=list)
    blockers: List[str] = dataclasses.field(default_factory=list)
    extra: Dict[str, Any] = dataclasses.field(default_factory=dict)

    @property
    def fq_key(self) -> str:
        return f"{self.schema_name}.{self.table_name}" if self.schema_name else self.table_name


@dataclasses.dataclass
class DayStepAction:
    """单日复制链路中的一个原子 SQL 步骤."""

    phase: str  # PREPARE | CLEANUP | INSERT | OVERWRITE | VERIFY | SKIP
    action_type: str  # TRUNCATE_PARTITION | ADD_PARTITION | SPLIT_PARTITION | DELETE | INSERT | INSERT_OVERWRITE | DROP_PARTITION | CREATE_PARTITION | SET_SESSION | VERIFY_COUNT | SKIP
    sql: str
    description: str = ""
    use_savepoint: bool = False
    fallback_sql: str = ""
    fallback_action_type: str = ""


class DialectAdapter(abc.ABC):
    """统一数据库方言适配基类（兼顾 copy_date 与后续 DDL 提取/会话查杀/物理调优工具扩展）."""

    def __init__(self, *, db_type: str = "", default_schema: str = "") -> None:
        self.db_type = str(db_type or "").upper()
        self.default_schema = str(default_schema or "").strip()
        self.sql_compatibility: str = ""
        self.server_version: str = ""

    @property
    @abc.abstractmethod
    def capabilities(self) -> DialectCapabilities:
        raise NotImplementedError

    def quote_ident(self, ident: str) -> str:
        q = self.capabilities.identifier_quote
        escaped = str(ident).replace(q, q + q)
        return f"{q}{escaped}{q}"

    def format_fq_table(self, schema_name: str, table_name: str) -> str:
        if schema_name:
            return f"{self.quote_ident(schema_name)}.{self.quote_ident(table_name)}"
        return self.quote_ident(table_name)

    def probe_runtime_mode(self, session: ManagedDbSession) -> Dict[str, str]:
        """探测数据库运行期版本与兼容模式（如 DWS ORA/PG 模式）."""
        return {"sql_compatibility": self.sql_compatibility, "server_version": self.server_version}

    def get_current_schema(self, session: ManagedDbSession) -> str:
        return self.default_schema

    @abc.abstractmethod
    def resolve_tables(
        self,
        session: ManagedDbSession,
        *,
        selected_tables: Sequence[str],
        table_patterns: str,
        escape_underscore: bool = True,
    ) -> List[Tuple[str, str]]:
        """解析并返回去重排序后的物理表清单 [(schema_name, table_name), ...]."""
        raise NotImplementedError

    @abc.abstractmethod
    def inspect_table(
        self,
        session: ManagedDbSession,
        schema_name: str,
        table_name: str,
        date_column: str,
        source_date: datetime.date,
        options: Dict[str, Any],
    ) -> TableInspectMeta:
        """探测单表的列结构、日期类型与实际格式、分区结构、存储引擎、主键/唯一约束风险."""
        raise NotImplementedError

    def infer_date_format_from_type(self, raw_type: str, *, sql_compatibility: str = "") -> Tuple[DateFormatKind, bool]:
        """根据字段类型推断默认日期格式及是否存在歧义（需要轻量探针）."""
        rt = str(raw_type or "").strip().lower()
        # 优先精确识别 char(8) / character(8) / varchar(8) / character varying(8)
        m_len = re.search(r"(?:character\s+varying|varchar2?|nvarchar2?|character|char|nchar)\s*\(\s*(\d+)", rt)
        if m_len:
            n = int(m_len.group(1))
            if n == 8:
                return (DateFormatKind.YYYYMMDD, False)
            if n == 10:
                return (DateFormatKind.YYYY_MM_DD, True)
            return (DateFormatKind.YYYY_MM_DD, True)
        if any(k in rt for k in ("string", "text", "clob", "varchar", "char")):
            return (DateFormatKind.YYYY_MM_DD, True)
        if any(k in rt for k in ("int", "bigint", "smallint", "numeric", "decimal", "number")):
            return (DateFormatKind.INT_YYYYMMDD, False)
        if "timestamp" in rt or "datetime" in rt:
            return (DateFormatKind.TIMESTAMP_RANGE, False)
        if rt == "date" or rt.startswith("date "):
            # DWS / Oracle ORA 兼容模式下 DATE 可能带时分秒，标记 ambiguous 以便轻量探测
            if str(sql_compatibility or "").upper() == "ORA":
                return (DateFormatKind.DATE, True)
            return (DateFormatKind.DATE, False)
        return (DateFormatKind.YYYY_MM_DD, True)

    def format_limit_one_query(self, select_sql: str) -> str:
        """为轻量探针查询附加单行截断限制（Oracle/DM8 子类覆写为 ROWNUM = 1）."""
        return f"{select_sql} LIMIT 1"

    def format_random_sample_predicate(self, percent: float) -> str:
        """生成方言原生的单行伯努利随机抽样谓词（默认适用于 PostgreSQL / DWS）."""
        if percent >= 100.0:
            return ""
        return f"random() < {format_ratio_literal(percent)}"

    def format_where_with_limit(self, where_expr: str, limit_rows: int) -> str:
        """构造带可选行数上限的 WHERE ... [LIMIT N] 子句（Oracle/DM8 子类覆写为 ROWNUM <= N）."""
        if limit_rows > 0:
            return f"WHERE {where_expr} LIMIT {int(limit_rows)}"
        return f"WHERE {where_expr}"

    def format_source_select_clause(
        self,
        src_pred: str,
        options: Optional[Dict[str, Any]] = None,
    ) -> str:
        """为源日 SELECT 构造带可选随机抽样与行数限制的 WHERE / LIMIT 子句（不影响分区裁剪）."""
        mode, limit_n, pct = parse_sampling_options(options)
        if mode == "all":
            return f"WHERE {src_pred}"
        base_pred = f"({src_pred})" if " OR " in src_pred.upper() else src_pred
        where_expr = base_pred
        if mode == "percent" and pct < 100.0:
            sample_pred = self.format_random_sample_predicate(pct)
            if sample_pred:
                where_expr = f"{base_pred} AND {sample_pred}"
        eff_limit = limit_n if limit_n > 0 else 0
        return self.format_where_with_limit(where_expr, eff_limit)

    def format_string_timestamp_select_expr(self, qcol: str, target_date: datetime.date) -> str:
        """对字符型时间戳列（如 VARCHAR 存 '2026-03-01 14:25:30'）安全替换前 10 位日期并保留时分秒/毫秒后缀."""
        return f"('{target_date.strftime('%Y-%m-%d')}' || SUBSTR({qcol}, 11))"

    def format_date_literal(self, d: datetime.date, fmt: DateFormatKind, col_raw_type: str = "") -> str:
        """生成 SQL 标量日期字面量."""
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
            return f"TIMESTAMP '{d.strftime('%Y-%m-%d')} 00:00:00'"
        # DateFormatKind.DATE
        if is_string_column_type(col_raw_type):
            return f"'{d.strftime('%Y-%m-%d')}'"
        return f"DATE '{d.strftime('%Y-%m-%d')}'"

    def format_partition_bound_literal(self, d: datetime.date, fmt: DateFormatKind, col_raw_type: str = "") -> str:
        """生成分区边界子句（VALUES LESS THAN / AT / PARTITION OF）中使用的字面量."""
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

    def format_date_predicate(self, col_name: str, d: datetime.date, fmt: DateFormatKind, col_raw_type: str = "") -> str:
        """生成精确过滤某一天数据的 WHERE 条件（对 TIMESTAMP/ORA-DATE 使用半开区间 [D, D+1)）."""
        qcol = self.quote_ident(col_name)
        if fmt == DateFormatKind.TIMESTAMP_RANGE:
            nxt = d + datetime.timedelta(days=1)
            lo = self.format_date_literal(d, fmt, col_raw_type)
            hi = self.format_date_literal(nxt, fmt, col_raw_type)
            return f"{qcol} >= {lo} AND {qcol} < {hi}"
        lit = self.format_date_literal(d, fmt, col_raw_type)
        return f"{qcol} = {lit}"

    def format_target_date_select_expr(
        self,
        col_name: str,
        source_date: datetime.date,
        target_date: datetime.date,
        fmt: DateFormatKind,
        col_raw_type: str = "",
    ) -> str:
        """生成 INSERT ... SELECT 中目标日期列的投影表达式（TIMESTAMP_RANGE 保留时分秒偏移）."""
        if fmt == DateFormatKind.TIMESTAMP_RANGE:
            delta_days = (target_date - source_date).days
            qcol = self.quote_ident(col_name)
            if delta_days == 0:
                return qcol
            if is_string_column_type(col_raw_type):
                return self.format_string_timestamp_select_expr(qcol, target_date)
            sign = "+" if delta_days > 0 else "-"
            return f"({qcol} {sign} INTERVAL '{abs(delta_days)} days')"
        return self.format_date_literal(target_date, fmt, col_raw_type)

    def probe_date_format(
        self,
        session: ManagedDbSession,
        schema_name: str,
        table_name: str,
        col: ColumnMeta,
        source_date: datetime.date,
        override: str = "auto",
    ) -> Tuple[DateFormatKind, str, bool]:
        """探测字段实际日期存储格式（全程事务安全，不污染 PG/DWS 事务）；返回 (DateFormatKind, source_desc, has_non_midnight_time)."""
        ov = str(override or "auto").strip()
        if ov and ov.lower() != "auto":
            for k in DateFormatKind:
                if k.value.lower() == ov.lower():
                    return (k, "manual_override", k == DateFormatKind.TIMESTAMP_RANGE)

        inferred, ambiguous = self.infer_date_format_from_type(col.raw_type, sql_compatibility=self.sql_compatibility)
        if not ambiguous:
            return (inferred, "column_type", inferred == DateFormatKind.TIMESTAMP_RANGE)

        fq = self.format_fq_table(schema_name, table_name)
        qcol = self.quote_ident(col.name)

        # ORA DATE 模式下探测源日是否含非零时分秒
        if inferred == DateFormatKind.DATE and str(self.sql_compatibility).upper() == "ORA":
            nxt = source_date + datetime.timedelta(days=1)
            lo = self.format_date_literal(source_date, DateFormatKind.TIMESTAMP_RANGE, col.raw_type)
            hi = self.format_date_literal(nxt, DateFormatKind.TIMESTAMP_RANGE, col.raw_type)
            hit_time = session.probe_one(
                self.format_limit_one_query(
                    f"SELECT 1 FROM {fq} WHERE {qcol} >= {lo} AND {qcol} < {hi} AND {qcol} <> {lo}"
                )
            )
            if hit_time:
                return (DateFormatKind.TIMESTAMP_RANGE, "ora_date_time_probe", True)
            return (DateFormatKind.DATE, "ora_date_probe", False)

        # 字符串类型按源日候选值做分区裁剪轻量探测（避免全表 DISTINCT）
        candidates: List[DateFormatKind] = [
            DateFormatKind.YYYYMMDD,
            DateFormatKind.YYYY_MM_DD,
            DateFormatKind.YYYY_SLASH_MM_DD,
        ]
        for cand in candidates:
            lit = self.format_date_literal(source_date, cand, col.raw_type)
            hit = session.probe_one(self.format_limit_one_query(f"SELECT 1 FROM {fq} WHERE {qcol} = {lit}"))
            if hit:
                return (cand, "source_date_probe", False)

        # 探测字符列在源日是否存有带时分秒的时间戳字符串（如 '2026-03-01 14:25:30'）
        if is_string_column_type(col.raw_type) or not str(col.raw_type or "").strip():
            nxt = source_date + datetime.timedelta(days=1)
            lo_s = f"'{source_date.strftime('%Y-%m-%d')} 00:00:00'"
            hi_s = f"'{nxt.strftime('%Y-%m-%d')} 00:00:00'"
            hit_ts = session.probe_one(
                self.format_limit_one_query(f"SELECT 1 FROM {fq} WHERE {qcol} >= {lo_s} AND {qcol} < {hi_s}")
            )
            if hit_ts:
                return (DateFormatKind.TIMESTAMP_RANGE, "source_date_ts_probe", True)

        # 若源日无命中，优先跳过空串轻取若干样本推断格式（防止首行为 '' 导致漏判 VARCHAR 真实格式）
        sample_rows: Optional[List[Tuple[Any, ...]]] = None
        if is_string_column_type(col.raw_type):
            sample_rows = session.probe_all(
                self.format_limit_one_query(f"SELECT {qcol} FROM {fq} WHERE {qcol} IS NOT NULL AND TRIM({qcol}) <> ''")
            )
        if not sample_rows:
            sample = session.probe_scalar(
                self.format_limit_one_query(f"SELECT {qcol} FROM {fq} WHERE {qcol} IS NOT NULL")
            )
            sample_rows = [(sample,)] if sample is not None else []
        for srow in sample_rows or ():
            if not srow:
                continue
            hit_cls = classify_date_string_sample(srow[0])
            if hit_cls is not None:
                return (hit_cls[0], "sample_row_probe", hit_cls[1])
        return (inferred, "type_fallback", False)

    def count_rows_for_date(
        self,
        session: ManagedDbSession,
        meta: TableInspectMeta,
        d: datetime.date,
    ) -> int:
        if meta.date_column is None:
            return 0
        fq = self.format_fq_table(meta.schema_name, meta.table_name)
        pred = self.format_date_predicate(meta.date_column.name, d, meta.detected_date_format, meta.date_column.raw_type)
        val = session.query_scalar(f"SELECT COUNT(1) FROM {fq} WHERE {pred}", default=0)
        try:
            return int(val or 0)
        except Exception:
            return 0

    def get_insertable_columns(self, meta: TableInspectMeta) -> List[ColumnMeta]:
        """剔除 GENERATED ALWAYS 计算列与 ALWAYS 自增列."""
        return [c for c in meta.columns if not c.is_generated and not c.is_identity_always]

    def build_standard_delete_insert_steps(
        self,
        meta: TableInspectMeta,
        source_date: datetime.date,
        target_date: datetime.date,
        options: Optional[Dict[str, Any]] = None,
    ) -> List[DayStepAction]:
        assert meta.date_column is not None
        fq = self.format_fq_table(meta.schema_name, meta.table_name)
        dcol = meta.date_column
        fmt = meta.detected_date_format

        tgt_pred = self.format_date_predicate(dcol.name, target_date, fmt, dcol.raw_type)
        src_pred = self.format_date_predicate(dcol.name, source_date, fmt, dcol.raw_type)
        src_clause = self.format_source_select_clause(src_pred, options)

        cols = self.get_insertable_columns(meta)
        col_names_sql = ", ".join(self.quote_ident(c.name) for c in cols)
        select_exprs = [
            self.format_target_date_select_expr(c.name, source_date, target_date, fmt, c.raw_type)
            if c.name.lower() == dcol.name.lower()
            else self.quote_ident(c.name)
            for c in cols
        ]
        select_sql = ", ".join(select_exprs)

        del_sql = f"DELETE FROM {fq} WHERE {tgt_pred}"
        ins_sql = f"INSERT INTO {fq} ({col_names_sql}) SELECT {select_sql} FROM {fq} {src_clause}"
        sample_lbl = format_sampling_label(options)
        ins_desc = f"从基准日 {source_date.isoformat()} 复制写入 {target_date.isoformat()}"
        if sample_lbl:
            ins_desc = f"{ins_desc}（{sample_lbl}）"
        return [
            DayStepAction(
                phase="CLEANUP",
                action_type="DELETE",
                sql=del_sql,
                description=f"按日期条件安全删除目标日 {target_date.isoformat()} 数据",
            ),
            DayStepAction(
                phase="INSERT",
                action_type="INSERT",
                sql=ins_sql,
                description=ins_desc,
            ),
        ]

    def describe_table_strategy(
        self,
        meta: TableInspectMeta,
        target_dates: Sequence[datetime.date],
        options: Dict[str, Any],
    ) -> str:
        """用于预检视图的人类可读策略标签."""
        if meta.blockers:
            return "阻断（无法执行）"
        return "普通表 (DELETE + INSERT)"

    @abc.abstractmethod
    def build_day_steps(
        self,
        meta: TableInspectMeta,
        live_part_info: PartitionInfo,
        source_date: datetime.date,
        target_date: datetime.date,
        options: Dict[str, Any],
    ) -> List[DayStepAction]:
        """为指定表的指定目标日生成执行 SQL 步骤，并原地演进 live_part_info."""
        raise NotImplementedError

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
        """单步 SQL 失败时的可选方言级自愈钩子：返回 (前置修复步骤, 重试 SQL) 或 None."""
        _ = (session, meta, step, source_date, target_date, exc, options)
        return None

    # ------------------------------------------------------------------
    # 后续工具扩展钩子（DDL 结构化批量提取、DWS 会话监听查杀、物理结构调优）
    # ------------------------------------------------------------------

    def probe_ddl_env(self, session: ManagedDbSession) -> Dict[str, Any]:
        _ = session
        return {
            "is_dws": self.capabilities.dialect_id == "DWS",
            "has_tabledef_func": False,
            "has_relispartition": False,
            "has_attidentity": False,
            "has_attgenerated": False,
            "has_partkeydef": False,
            "has_jsonb": False,
            "pg_version": self.server_version,
            "pg_ver_num": 0,
            "env_name": self.capabilities.display_name,
        }

    def extract_table_ddl(
        self,
        session: ManagedDbSession,
        schema_name: str,
        table_name: str,
        *,
        env: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        _ = (session, schema_name, table_name, env)
        raise NotImplementedError(f"{self.capabilities.display_name} 尚未实现结构化 DDL 提取")

    def inspect_target_table_for_sync(
        self,
        session: ManagedDbSession,
        schema_name: str,
        table_name: str,
        *,
        env: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        _ = (session, schema_name, table_name, env)
        raise NotImplementedError(f"{self.capabilities.display_name} 尚未实现目标表同步探查")

    def apply_lock_timeout(self, session: ManagedDbSession, seconds: int = 5) -> str:
        _ = (session, seconds)
        return ""

    def ensure_schema_exists(self, session: ManagedDbSession, schema_name: str) -> Tuple[str, Optional[str]]:
        _ = session
        return (str(schema_name or self.default_schema or ""), None)

    def backup_existing_table(
        self,
        session: ManagedDbSession,
        target_info: Dict[str, Any],
        bak_suffix: str,
        *,
        env: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        _ = (session, target_info, bak_suffix, env)
        raise NotImplementedError(f"{self.capabilities.display_name} 尚未实现老表安全备份重命名")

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
        _ = (session, new_schema, new_table, bak_schema, bak_table, env)
        raise NotImplementedError(f"{self.capabilities.display_name} 尚未实现备份表数据回插")

    def list_backup_tables(
        self,
        session: ManagedDbSession,
        *,
        schema_filter: str = "",
        env: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        _ = (session, schema_filter, env)
        raise NotImplementedError(f"{self.capabilities.display_name} 尚未实现历史备份表扫描")

    def drop_backup_table(
        self,
        session: ManagedDbSession,
        schema_name: str,
        table_name: str,
        *,
        cascade: bool = False,
        env: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        _ = (session, schema_name, table_name, cascade, env)
        raise NotImplementedError(f"{self.capabilities.display_name} 尚未实现备份表安全清理")

    def list_active_sessions(self, session: ManagedDbSession, *, filters: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        raise NotImplementedError(f"{self.capabilities.display_name} 尚未实现集群活跃会话监控")

    def list_blocking_sessions(
        self,
        session: ManagedDbSession,
        schema_name: str = "",
        table_name: str = "",
        options: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        _ = (session, schema_name, table_name, options)
        raise NotImplementedError(f"{self.capabilities.display_name} 尚未实现阻塞锁与会话诊断")

    def build_terminate_sql(
        self,
        pid: Any,
        *,
        mode: str = "terminate",
        coorname: str = "",
        target_id: str = "",
        target_kind: str = "",
    ) -> str:
        _ = (pid, mode, coorname, target_id, target_kind)
        raise NotImplementedError(f"{self.capabilities.display_name} 尚未实现会话查杀 SQL 构造")

    def terminate_session(
        self,
        session: ManagedDbSession,
        session_id: Any = 0,
        *,
        mode: str = "terminate",
        coorname: str = "",
        node_name: str = "",
        cancel_only: bool = False,
        target_id: str = "",
        target_kind: str = "",
    ) -> Dict[str, Any]:
        _ = (session, session_id, mode, coorname, node_name, cancel_only, target_id, target_kind)
        raise NotImplementedError(f"{self.capabilities.display_name} 尚未实现集群会话查杀")

    def inspect_physical_design(self, session: ManagedDbSession, schema_name: str, table_name: str) -> Dict[str, Any]:
        raise NotImplementedError(f"{self.capabilities.display_name} 尚未实现物理结构（分区/索引/聚簇/分布键）体检")
