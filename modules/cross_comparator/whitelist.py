"""异构数据库全量数据比对 — 分层差异白名单归一化引擎与双轨条件翻译 (whitelist.py).

支持：
1. 链路级 / 单表级 / 列级分层白名单配置与常用异构装卸预设（Oracle→DWS、Inceptor→DWS、MySQL→DWS、严格一致）；
2. 零误判细胞级等价归一化：空串 ↔ NULL、字符去尾空格、数值尾零/科学计数法/浮点容差、日期时间戳对齐、
   布尔标识等价（true/false ↔ 1/0 ↔ Y/N）、大小写忽略、自定义空值符号（如 \\N）与自定义值等价映射；
3. 精准返回白名单豁免命中原因，供回执单统计「白名单豁免总数」；
4. `${param}` 共享参数渲染与统一 WHERE 条件跨表列名自动翻译（跳过单引号字符串字面量）。
"""

from __future__ import annotations

import datetime
import decimal
import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple


_BOOL_TRUE = frozenset({"1", "true", "t", "y", "yes"})
_BOOL_FALSE = frozenset({"0", "false", "f", "n", "no"})

_PARAM_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]{0,47})\}")
_DANGEROUS_PARAM_RE = re.compile(r"(;|--|/\*|\*/|\x00)")

# 日期时间常见跨方言格式解析
_DT_PATTERNS = (
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
    "%Y/%m/%d %H:%M:%S.%f",
    "%Y/%m/%d %H:%M:%S",
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%Y%m%d",
    "%Y%m%d%H%M%S",
)

_NUM_STR_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")


@dataclass
class WhitelistConfig:
    """分层异构数据差异白名单配置."""

    preset: str = "default_heterogeneous"
    empty_string_as_null: bool = True
    trim_trailing_spaces: bool = True
    trim_leading_spaces: bool = False
    normalize_numeric: bool = True
    float_tolerance: float = 0.0
    normalize_datetime: bool = True
    datetime_date_only_when_midnight: bool = True
    boolean_equiv: bool = False
    case_insensitive: bool = False
    custom_null_tokens: List[str] = field(default_factory=list)
    custom_value_maps: List[Dict[str, str]] = field(default_factory=list)  # [{"from": "\\N", "to": ""}]
    ignored_columns: List[str] = field(default_factory=list)
    column_overrides: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "preset": self.preset,
            "empty_string_as_null": bool(self.empty_string_as_null),
            "trim_trailing_spaces": bool(self.trim_trailing_spaces),
            "trim_leading_spaces": bool(self.trim_leading_spaces),
            "normalize_numeric": bool(self.normalize_numeric),
            "float_tolerance": float(self.float_tolerance or 0.0),
            "normalize_datetime": bool(self.normalize_datetime),
            "datetime_date_only_when_midnight": bool(self.datetime_date_only_when_midnight),
            "boolean_equiv": bool(self.boolean_equiv),
            "case_insensitive": bool(self.case_insensitive),
            "custom_null_tokens": list(self.custom_null_tokens or []),
            "custom_value_maps": [
                {"from": str(m.get("from", "")), "to": str(m.get("to", ""))}
                for m in (self.custom_value_maps or [])
                if isinstance(m, dict)
            ],
            "ignored_columns": list(self.ignored_columns or []),
            "column_overrides": dict(self.column_overrides or {}),
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "WhitelistConfig":
        if not isinstance(data, dict) or not data:
            return cls()
        preset = str(data.get("preset") or "default_heterogeneous").strip()
        base = get_whitelist_preset(preset)
        merged = {**base.to_dict(), **data}
        try:
            tol = max(0.0, float(merged.get("float_tolerance") or 0.0))
        except (TypeError, ValueError):
            tol = 0.0
        raw_nulls = merged.get("custom_null_tokens")
        nulls = [str(x) for x in raw_nulls] if isinstance(raw_nulls, list) else []
        raw_maps = merged.get("custom_value_maps")
        maps = (
            [
                {"from": str(m.get("from", "")), "to": str(m.get("to", ""))}
                for m in raw_maps
                if isinstance(m, dict)
            ]
            if isinstance(raw_maps, list)
            else []
        )
        raw_ign = merged.get("ignored_columns")
        ignored = [str(x).strip().lower() for x in raw_ign if str(x).strip()] if isinstance(raw_ign, list) else []
        raw_ovr = merged.get("column_overrides")
        overrides = (
            {str(k).strip().lower(): dict(v) for k, v in raw_ovr.items() if isinstance(v, dict)}
            if isinstance(raw_ovr, dict)
            else {}
        )
        return cls(
            preset=preset,
            empty_string_as_null=bool(merged.get("empty_string_as_null", True)),
            trim_trailing_spaces=bool(merged.get("trim_trailing_spaces", True)),
            trim_leading_spaces=bool(merged.get("trim_leading_spaces", False)),
            normalize_numeric=bool(merged.get("normalize_numeric", True)),
            float_tolerance=tol,
            normalize_datetime=bool(merged.get("normalize_datetime", True)),
            datetime_date_only_when_midnight=bool(merged.get("datetime_date_only_when_midnight", True)),
            boolean_equiv=bool(merged.get("boolean_equiv", False)),
            case_insensitive=bool(merged.get("case_insensitive", False)),
            custom_null_tokens=nulls,
            custom_value_maps=maps,
            ignored_columns=ignored,
            column_overrides=overrides,
        )

    def effective_for_column(self, col_name: str, extra_override: Optional[Dict[str, Any]] = None) -> "WhitelistConfig":
        key = (col_name or "").strip().lower()
        ovr = dict(self.column_overrides.get(key) or {})
        if isinstance(extra_override, dict):
            ovr.update(extra_override)
        if not ovr:
            return self
        base = self.to_dict()
        base.update(ovr)
        base["column_overrides"] = {}
        return WhitelistConfig.from_dict(base)


def get_whitelist_preset(preset_id: str) -> WhitelistConfig:
    """获取内置异构装卸白名单预设."""
    pid = (preset_id or "default_heterogeneous").strip().lower()
    if pid == "strict_exact":
        return WhitelistConfig(
            preset="strict_exact",
            empty_string_as_null=False,
            trim_trailing_spaces=False,
            trim_leading_spaces=False,
            normalize_numeric=False,
            float_tolerance=0.0,
            normalize_datetime=False,
            datetime_date_only_when_midnight=False,
            boolean_equiv=False,
            case_insensitive=False,
        )
    if pid == "oracle_to_dws":
        return WhitelistConfig(
            preset="oracle_to_dws",
            empty_string_as_null=True,
            trim_trailing_spaces=True,
            normalize_numeric=True,
            normalize_datetime=True,
            datetime_date_only_when_midnight=True,
            custom_null_tokens=["\\N"],
        )
    if pid == "inceptor_to_dws":
        return WhitelistConfig(
            preset="inceptor_to_dws",
            empty_string_as_null=True,
            trim_trailing_spaces=True,
            normalize_numeric=True,
            normalize_datetime=True,
            datetime_date_only_when_midnight=True,
            custom_null_tokens=["\\N", "NULL"],
        )
    if pid == "mysql_to_dws":
        return WhitelistConfig(
            preset="mysql_to_dws",
            empty_string_as_null=True,
            trim_trailing_spaces=True,
            normalize_numeric=True,
            normalize_datetime=True,
            datetime_date_only_when_midnight=True,
            boolean_equiv=True,
        )
    return WhitelistConfig(preset="default_heterogeneous")


def list_whitelist_presets() -> List[Dict[str, Any]]:
    return [
        {
            "id": "default_heterogeneous",
            "label": "通用异构装卸 (推荐)",
            "desc": "空串↔NULL · 去尾空格 · 数值尾零 · 日期对齐",
            "config": get_whitelist_preset("default_heterogeneous").to_dict(),
        },
        {
            "id": "oracle_to_dws",
            "label": "Oracle / DM8 → DWS",
            "desc": "空串↔NULL · 去尾空格 · 数值精度 · 含 \\N 视为空",
            "config": get_whitelist_preset("oracle_to_dws").to_dict(),
        },
        {
            "id": "inceptor_to_dws",
            "label": "Inceptor / Hive → DWS",
            "desc": "空串↔NULL · 含 \\N / NULL 字面量视为空 · 日期对齐",
            "config": get_whitelist_preset("inceptor_to_dws").to_dict(),
        },
        {
            "id": "mysql_to_dws",
            "label": "MySQL / OB → DWS",
            "desc": "空串↔NULL · 布尔 1/0↔true/false 等价 · 数值日期对齐",
            "config": get_whitelist_preset("mysql_to_dws").to_dict(),
        },
        {
            "id": "strict_exact",
            "label": "严格逐字符一致",
            "desc": "关闭全部白名单豁免，严格区分 NULL 与空串及尾随空格",
            "config": get_whitelist_preset("strict_exact").to_dict(),
        },
    ]


def serialize_raw_display(val: Any) -> Any:
    """将数据库原始值转为清晰可展示的 JSON 安全值（保留 None 与 "" 区别）."""
    if val is None:
        return None
    if isinstance(val, (bool, int, float, str)):
        return val
    if isinstance(val, decimal.Decimal):
        return format(val, "f") if abs(val) < decimal.Decimal("1e20") else str(val)
    if isinstance(val, datetime.datetime):
        return val.isoformat(sep=" ")
    if isinstance(val, (datetime.date, datetime.time)):
        return val.isoformat()
    if isinstance(val, (bytes, bytearray, memoryview)):
        raw = bytes(val)
        return f"0x{raw[:48].hex()}" + ("..." if len(raw) > 48 else "")
    return str(val)


def _try_parse_decimal(val: Any) -> Optional[decimal.Decimal]:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, decimal.Decimal):
        return val if val.is_finite() else None
    if isinstance(val, int):
        return decimal.Decimal(val)
    if isinstance(val, float):
        if val != val or val in (float("inf"), float("-inf")):
            return None
        return decimal.Decimal(str(val))
    if isinstance(val, str):
        s = val.strip()
        if not s or len(s) > 64 or not _NUM_STR_RE.match(s):
            return None
        # 保留前导零编码（如 '00123' 通常是账户/机构编号，不应在字符串对比中被误当纯数字，除非另一侧本身就是数字类型）
        if len(s) > 1 and s[0] == "0" and s[1].isdigit():
            return None
        if len(s) > 2 and s[0] in "+-" and s[1] == "0" and s[2].isdigit():
            return None
        try:
            d = decimal.Decimal(s)
            return d if d.is_finite() else None
        except decimal.InvalidOperation:
            return None
    return None


def _format_canonical_decimal(d: decimal.Decimal) -> str:
    if d == 0:
        return "0"
    norm = d.normalize()
    s = format(norm, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _try_parse_datetime(val: Any) -> Optional[Tuple[datetime.datetime, bool]]:
    """返回 (datetime, is_date_only)."""
    if isinstance(val, datetime.datetime):
        return val.replace(tzinfo=None), False
    if isinstance(val, datetime.date):
        return datetime.datetime(val.year, val.month, val.day), True
    if isinstance(val, str):
        s = val.strip()
        if len(s) < 8 or len(s) > 35:
            return None
        # 去掉末尾 Z 或时区偏移 +08:00
        s_clean = re.sub(r"(?:Z|[+-]\d{2}:?\d{2})$", "", s).strip()
        for fmt in _DT_PATTERNS:
            try:
                dt = datetime.datetime.strptime(s_clean, fmt)
                is_date = fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d")
                return dt, is_date
            except ValueError:
                continue
    return None


def _apply_custom_maps(text: str, cfg: WhitelistConfig) -> Tuple[str, bool]:
    changed = False
    out = text
    for m in cfg.custom_value_maps:
        frm = str(m.get("from", ""))
        to = str(m.get("to", ""))
        if out == frm:
            out = to
            changed = True
            break
    return out, changed


def _is_null_like(val: Any, cfg: WhitelistConfig) -> Tuple[bool, str]:
    """判定某值在白名单规则下是否等价为 NULL，并返回命中原因."""
    if val is None:
        return True, ""
    if isinstance(val, str):
        s = val
        mapped, map_hit = _apply_custom_maps(s, cfg)
        if map_hit:
            s = mapped
        if cfg.custom_null_tokens and s in cfg.custom_null_tokens:
            return True, "custom_null_token"
        if cfg.empty_string_as_null:
            if s == "":
                return True, "empty_vs_null"
            if cfg.trim_trailing_spaces and s.rstrip(" \t") == "":
                return True, "empty_vs_null"
            if cfg.trim_leading_spaces and s.strip(" \t") == "":
                return True, "empty_vs_null"
        if map_hit and s == "" and cfg.empty_string_as_null:
            return True, "custom_value_map"
    return False, ""


def canonical_cell_token(
    val: Any,
    *,
    col_name: str = "",
    config: Optional[WhitelistConfig] = None,
    col_override: Optional[Dict[str, Any]] = None,
) -> str:
    """将任意单元格值归一化为确定性规范键（用于临时索引关联与无主键多重集哈希）."""
    cfg = (config or WhitelistConfig()).effective_for_column(col_name, col_override)

    is_null, _ = _is_null_like(val, cfg)
    if is_null:
        return "__NULL__"

    if cfg.boolean_equiv:
        if isinstance(val, bool):
            return "B:1" if val else "B:0"
        s_bool = str(val).strip().lower()
        if s_bool in _BOOL_TRUE:
            return "B:1"
        if s_bool in _BOOL_FALSE:
            return "B:0"

    if cfg.normalize_numeric:
        d = _try_parse_decimal(val)
        if d is not None:
            return f"N:{_format_canonical_decimal(d)}"

    if cfg.normalize_datetime:
        parsed_dt = _try_parse_datetime(val)
        if parsed_dt is not None:
            dt, is_date = parsed_dt
            if is_date or (
                cfg.datetime_date_only_when_midnight
                and dt.hour == 0
                and dt.minute == 0
                and dt.second == 0
                and dt.microsecond == 0
            ):
                return f"D:{dt.strftime('%Y-%m-%d')}"
            if dt.microsecond == 0:
                return f"T:{dt.strftime('%Y-%m-%d %H:%M:%S')}"
            frac = f"{dt.microsecond:06d}".rstrip("0")
            return f"T:{dt.strftime('%Y-%m-%d %H:%M:%S')}.{frac}"

    if isinstance(val, (bytes, bytearray, memoryview)):
        return f"X:{bytes(val).hex()}"

    s = str(val)
    s, _ = _apply_custom_maps(s, cfg)
    if cfg.trim_trailing_spaces:
        s = s.rstrip(" \t")
    if cfg.trim_leading_spaces:
        s = s.lstrip(" \t")
    if cfg.case_insensitive:
        s = s.lower()
    return f"S:{s}"


def values_equal(
    raw_a: Any,
    raw_b: Any,
    *,
    col_name: str = "",
    config: Optional[WhitelistConfig] = None,
    col_override: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """比较异构库 A / B 的两个单元格值，返回 (是否一致, 白名单豁免原因).

    exemption_reason == "" 表示原生严格一致或不一致；
    非空字符串（如 "empty_vs_null" / "trim_whitespace" / "numeric_scale" 等）表示原生不同但因白名单豁免判定一致。
    """
    cfg = (config or WhitelistConfig()).effective_for_column(col_name, col_override)

    # 1. 原生严格一致快速通道
    if raw_a is None and raw_b is None:
        return True, ""
    if type(raw_a) is type(raw_b) and raw_a == raw_b:
        return True, ""

    # 2. 空值 / 空串 / 自定义空值标记白名单
    null_a, reason_a = _is_null_like(raw_a, cfg)
    null_b, reason_b = _is_null_like(raw_b, cfg)
    if null_a and null_b:
        return True, (reason_a or reason_b or "empty_vs_null")
    if null_a != null_b:
        return False, ""

    # 3. 布尔等价白名单
    if cfg.boolean_equiv:
        sa_b = "1" if raw_a is True else ("0" if raw_a is False else str(raw_a).strip().lower())
        sb_b = "1" if raw_b is True else ("0" if raw_b is False else str(raw_b).strip().lower())
        a_is_t, a_is_f = sa_b in _BOOL_TRUE, sa_b in _BOOL_FALSE
        b_is_t, b_is_f = sb_b in _BOOL_TRUE, sb_b in _BOOL_FALSE
        if (a_is_t and b_is_t) or (a_is_f and b_is_f):
            return True, "boolean_equiv"

    # 4. 数值归一化与浮点容差（处理 Decimal('10.00') vs 10 vs '10.0'）
    if cfg.normalize_numeric or cfg.float_tolerance > 0:
        da = _try_parse_decimal(raw_a)
        db = _try_parse_decimal(raw_b)
        # 若一侧是纯数字类型而另一侧是有前导零字符串（如 12 vs '012'），仅当两侧皆成功解析才做数值等价
        if da is not None and db is not None:
            if da == db:
                return True, "numeric_scale"
            if cfg.float_tolerance > 0:
                if abs(da - db) <= decimal.Decimal(str(cfg.float_tolerance)):
                    return True, "float_tolerance"
            return False, ""

    # 5. 日期 / 时间戳对齐白名单
    if cfg.normalize_datetime:
        pa = _try_parse_datetime(raw_a)
        pb = _try_parse_datetime(raw_b)
        if pa is not None and pb is not None:
            dta, is_da = pa
            dtb, is_db = pb
            if dta == dtb:
                return True, "datetime_format"
            if (
                cfg.datetime_date_only_when_midnight
                and (is_da or is_db)
                and dta.date() == dtb.date()
                and dta.hour == 0
                and dta.minute == 0
                and dta.second == 0
                and dta.microsecond == 0
                and dtb.hour == 0
                and dtb.minute == 0
                and dtb.second == 0
                and dtb.microsecond == 0
            ):
                return True, "datetime_format"
            return False, ""

    # 6. 字符串自定义值映射 / 去空格 / 大小写忽略
    sa = str(raw_a)
    sb = str(raw_b)
    if sa == sb:
        return True, ""

    sa_m, hit_ma = _apply_custom_maps(sa, cfg)
    sb_m, hit_mb = _apply_custom_maps(sb, cfg)
    if sa_m == sb_m and (hit_ma or hit_mb):
        return True, "custom_value_map"

    sa_t = sa_m
    sb_t = sb_m
    trim_hit = False
    if cfg.trim_trailing_spaces:
        na, nb = sa_t.rstrip(" \t"), sb_t.rstrip(" \t")
        if na != sa_t or nb != sb_t:
            trim_hit = True
        sa_t, sb_t = na, nb
    if cfg.trim_leading_spaces:
        na, nb = sa_t.lstrip(" \t"), sb_t.lstrip(" \t")
        if na != sa_t or nb != sb_t:
            trim_hit = True
        sa_t, sb_t = na, nb
    if sa_t == sb_t:
        return True, ("custom_value_map" if (hit_ma or hit_mb) else "trim_whitespace")

    if cfg.case_insensitive and sa_t.lower() == sb_t.lower():
        return True, "case_insensitive"

    return False, ""


def extract_filter_params(sql_texts: Sequence[str]) -> List[str]:
    """从一组过滤条件模板中按出现顺序提取 `${param}` 占位符名."""
    out: List[str] = []
    seen: Set[str] = set()
    for txt in sql_texts:
        for m in _PARAM_RE.finditer(str(txt or "")):
            name = m.group(1)
            if name not in seen:
                seen.add(name)
                out.append(name)
    return out


def render_filter_sql(template: str, params: Optional[Dict[str, Any]] = None) -> str:
    """将过滤条件模板中的 `${param}` 替换为安全参数值（防分号/注释注入）."""
    raw = (template or "").strip()
    if not raw:
        return ""
    if raw.upper().startswith("WHERE "):
        raw = raw[6:].strip()
    pmap = params if isinstance(params, dict) else {}

    def _sub(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in pmap or pmap[key] is None or str(pmap[key]).strip() == "":
            raise ValueError(f"过滤条件包含未填写的参数占位符 `${{{key}}}`，请先填写参数值")
        val = str(pmap[key]).strip()
        if _DANGEROUS_PARAM_RE.search(val):
            raise ValueError(f"参数 `${{{key}}}` 包含非法 SQL 分隔符或注释字符")
        return val

    rendered = _PARAM_RE.sub(_sub, raw).strip()
    while rendered.endswith(";"):
        rendered = rendered[:-1].rstrip()
    return rendered


def translate_unified_filter(filter_sql: str, src_to_tgt_col_map: Dict[str, str]) -> str:
    """将统一 WHERE 条件中的来源列名安全翻译为目标列名（跳过单引号字面量与双引号标识外边界）."""
    text = (filter_sql or "").strip()
    if not text or not src_to_tgt_col_map:
        return text
    # 规范化映射字典（仅映射源≠目标的列）
    norm_map: Dict[str, str] = {}
    for k, v in src_to_tgt_col_map.items():
        kl = (k or "").strip().lower()
        vt = (v or "").strip()
        if kl and vt and kl != vt.lower():
            norm_map[kl] = vt
    if not norm_map:
        return text

    out: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        # 单引号字符串字面量原样跳过
        if ch == "'":
            j = i + 1
            while j < n:
                if text[j] == "'":
                    if j + 1 < n and text[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(text[i:j])
            i = j
            continue
        # 标识符 token
        if ch.isalpha() or ch == "_":
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] == "_"):
                j += 1
            tok = text[i:j]
            # 若紧随 '(' 则为函数名不替换
            k_next = j
            while k_next < n and text[k_next] in " \t":
                k_next += 1
            if k_next < n and text[k_next] == "(":
                out.append(tok)
            else:
                repl = norm_map.get(tok.lower())
                out.append(repl if repl is not None else tok)
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def parse_json_safe(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not raw or not isinstance(raw, str):
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default
