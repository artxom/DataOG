"""库级动态落标适配引擎 (Dynamic Compliance Adaptation Policy).

将「1. 官方数据标准字典」与「特定目标数据库的物理类型特性」彻底解耦：
- 支持按数据源连接独立挂接动态适配策略（内置预设 + 团队自定义模板）；
- 支持跨方言基础类型改写（如 VARCHAR(n) 按原长度直转 NVARCHAR2(n)、DATETIME -> TIMESTAMP(0)）；
- 支持字符类长度倍率扩容与上限溢出升级（如 UTF-8 1:3 / UTF-8MB4 1:4、>4000 转 TEXT）；
- 支持有序条件细分例外（按原类型 / 长度区间 / 字典数据类别 / 引用域 / 名称关键字自上而下命中首条）；
- 支持防缩水保护（实库宽于适配标准含无界 TEXT/CLOB 时，落标核验标为 PARTIAL_COMPLIANT 且入队保留现网类型不缩窄）。
"""

from __future__ import annotations

import copy
import json
import math
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core.platform.dialects.types import (
    analyze_cross_column_compatibility,
    clean_sql_type_input,
    is_national_char_type,
    parse_sql_type_spec,
)

BUILTIN_PRESET_IDS = frozenset(
    {"passthrough", "utf8_byte_3x", "utf8mb4_byte_4x", "dws_nvarchar2"}
)

_ALLOWED_APPLY_TYPES = (
    "VARCHAR",
    "VARCHAR2",
    "CHARACTER VARYING",
    "CHAR",
    "CHARACTER",
    "BPCHAR",
    "NVARCHAR",
    "NVARCHAR2",
    "NCHAR",
)


def _norm_base_token(raw: str) -> str:
    s = clean_sql_type_input(raw or "")
    s = re.sub(r"\([^)]*\)", "", s)
    s = " ".join(s.split()).strip().upper()
    return s


def _norm_str_list(raw: Any, *, upper: bool = False) -> List[str]:
    if raw is None:
        return []
    tokens: List[str] = []
    if isinstance(raw, str):
        tokens = [p.strip() for p in re.split(r"[,，;；\r\n]+", raw) if p.strip()]
    elif isinstance(raw, (list, tuple, set)):
        for item in raw:
            if item is None:
                continue
            if isinstance(item, str):
                for p in re.split(r"[,，;；\r\n]+", item):
                    if p.strip():
                        tokens.append(p.strip())
            else:
                txt = str(item).strip()
                if txt:
                    tokens.append(txt)
    out: List[str] = []
    seen = set()
    for t in tokens:
        val = " ".join(t.split())
        if upper:
            val = val.upper()
        key = val.lower()
        if val and key not in seen:
            seen.add(key)
            out.append(val)
    return out


def _clamp_float(val: Any, default: float, lo: float, hi: float) -> float:
    try:
        num = float(val)
        if not math.isfinite(num):
            return default
        return max(lo, min(hi, round(num, 4)))
    except Exception:
        return default


def _clamp_int(val: Any, default: Optional[int], lo: int, hi: int) -> Optional[int]:
    if val is None or val == "":
        return default
    try:
        num = int(float(val))
        return max(lo, min(hi, num))
    except Exception:
        return default


def _fmt_factor(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return f"{val:g}"


def _build_raw_preset(
    *,
    preset_id: str,
    name: str,
    short_label: str,
    description: str,
    enabled: bool,
    anti_shrink: bool,
    strict_national_char: bool,
    string_scaling: Dict[str, Any],
    type_mappings: List[Dict[str, Any]],
    conditional_rules: List[Dict[str, Any]],
) -> Dict[str, Any]:
    policy = {
        "enabled": enabled,
        "preset_id": preset_id,
        "name": name,
        "anti_shrink": anti_shrink,
        "strict_national_char": strict_national_char,
        "string_scaling": string_scaling,
        "type_mappings": type_mappings,
        "conditional_rules": conditional_rules,
    }
    return {
        "policy_id": preset_id,
        "name": name,
        "short_label": short_label,
        "description": description,
        "is_builtin": True,
        "policy": policy,
    }


BUILTIN_ADAPTATION_PRESETS: Tuple[Dict[str, Any], ...] = (
    _build_raw_preset(
        preset_id="passthrough",
        name="原样直通（官方标准）",
        short_label="原样",
        description="完全遵照所选官方数据字典格式列，不做长度倍率或基础类型改写。",
        enabled=False,
        anti_shrink=False,
        strict_national_char=False,
        string_scaling={
            "enabled": False,
            "multiplier": 1.0,
            "apply_to": ["VARCHAR", "VARCHAR2", "CHARACTER VARYING"],
            "skip_explicit_byte_unit": True,
            "min_length": 2,
            "max_length": 4000,
            "overflow_type": "TEXT",
        },
        type_mappings=[],
        conditional_rules=[],
    ),
    _build_raw_preset(
        preset_id="utf8_byte_3x",
        name="UTF-8 字节库 1:3 扩容",
        short_label="×3 扩容",
        description="适用于 DWS / Oracle BYTE / 达梦等按字节计长库：VARCHAR 长度 ×3（超 4000 转 TEXT），编码/指示器类及 CHAR(1) 保持原长，开启防缩水。",
        enabled=True,
        anti_shrink=True,
        strict_national_char=False,
        string_scaling={
            "enabled": True,
            "multiplier": 3.0,
            "apply_to": ["VARCHAR", "VARCHAR2", "CHARACTER VARYING"],
            "skip_explicit_byte_unit": True,
            "min_length": 2,
            "max_length": 4000,
            "overflow_type": "TEXT",
        },
        type_mappings=[
            {
                "from_types": ["DATETIME"],
                "to_type": "TIMESTAMP(0)",
                "preserve_args": False,
                "note": "DATETIME 转 TIMESTAMP(0)",
            },
            {
                "from_types": ["TINYINT"],
                "to_type": "SMALLINT",
                "preserve_args": False,
                "note": "TINYINT 转 SMALLINT",
            },
        ],
        conditional_rules=[
            {
                "id": "rule_char1",
                "name": "单字符/标志位保持原长",
                "enabled": True,
                "match": {
                    "base_types": ["CHAR", "VARCHAR", "VARCHAR2"],
                    "min_len": None,
                    "max_len": 1,
                    "data_categories": [],
                    "domain_keywords": [],
                    "name_keywords": [],
                },
                "action": {
                    "mode": "keep_raw",
                    "to_type": "",
                    "multiplier": 1.0,
                    "fixed_length": None,
                    "max_length": None,
                    "overflow_type": "",
                },
            },
            {
                "id": "rule_ascii_code",
                "name": "编码/指示器类纯 ASCII 不扩容",
                "enabled": True,
                "match": {
                    "base_types": ["VARCHAR", "VARCHAR2", "CHAR"],
                    "min_len": None,
                    "max_len": None,
                    "data_categories": ["编码类", "指示器类", "代码类"],
                    "domain_keywords": [],
                    "name_keywords": [],
                },
                "action": {
                    "mode": "keep_raw",
                    "to_type": "",
                    "multiplier": 1.0,
                    "fixed_length": None,
                    "max_length": None,
                    "overflow_type": "",
                },
            },
        ],
    ),
    _build_raw_preset(
        preset_id="utf8mb4_byte_4x",
        name="UTF-8MB4 1:4 宽容扩容",
        short_label="×4 扩容",
        description="按 4 字节满额扩容 VARCHAR（超 4000 转 TEXT），兼容生僻字/Emoji，保留编码类与 CHAR(1) 原长并开启防缩水。",
        enabled=True,
        anti_shrink=True,
        strict_national_char=False,
        string_scaling={
            "enabled": True,
            "multiplier": 4.0,
            "apply_to": ["VARCHAR", "VARCHAR2", "CHARACTER VARYING"],
            "skip_explicit_byte_unit": True,
            "min_length": 2,
            "max_length": 4000,
            "overflow_type": "TEXT",
        },
        type_mappings=[
            {
                "from_types": ["DATETIME"],
                "to_type": "TIMESTAMP(0)",
                "preserve_args": False,
                "note": "DATETIME 转 TIMESTAMP(0)",
            },
            {
                "from_types": ["TINYINT"],
                "to_type": "SMALLINT",
                "preserve_args": False,
                "note": "TINYINT 转 SMALLINT",
            },
        ],
        conditional_rules=[
            {
                "id": "rule_char1",
                "name": "单字符/标志位保持原长",
                "enabled": True,
                "match": {
                    "base_types": ["CHAR", "VARCHAR", "VARCHAR2"],
                    "min_len": None,
                    "max_len": 1,
                    "data_categories": [],
                    "domain_keywords": [],
                    "name_keywords": [],
                },
                "action": {
                    "mode": "keep_raw",
                    "to_type": "",
                    "multiplier": 1.0,
                    "fixed_length": None,
                    "max_length": None,
                    "overflow_type": "",
                },
            },
            {
                "id": "rule_ascii_code",
                "name": "编码/指示器类纯 ASCII 不扩容",
                "enabled": True,
                "match": {
                    "base_types": ["VARCHAR", "VARCHAR2", "CHAR"],
                    "min_len": None,
                    "max_len": None,
                    "data_categories": ["编码类", "指示器类", "代码类"],
                    "domain_keywords": [],
                    "name_keywords": [],
                },
                "action": {
                    "mode": "keep_raw",
                    "to_type": "",
                    "multiplier": 1.0,
                    "fixed_length": None,
                    "max_length": None,
                    "overflow_type": "",
                },
            },
        ],
    ),
    _build_raw_preset(
        preset_id="dws_nvarchar2",
        name="字符语义直转（NVARCHAR2）",
        short_label="→NVARCHAR2",
        description="将 VARCHAR/VARCHAR2 按原长度直接改写为按字符计数的 NVARCHAR2（超 4000 转 TEXT），严格区分 NVARCHAR2 与 VARCHAR，开启防缩水。",
        enabled=True,
        anti_shrink=True,
        strict_national_char=True,
        string_scaling={
            "enabled": False,
            "multiplier": 1.0,
            "apply_to": ["VARCHAR", "VARCHAR2", "CHARACTER VARYING"],
            "skip_explicit_byte_unit": True,
            "min_length": 2,
            "max_length": 4000,
            "overflow_type": "TEXT",
        },
        type_mappings=[
            {
                "from_types": ["VARCHAR", "VARCHAR2", "CHARACTER VARYING"],
                "to_type": "NVARCHAR2",
                "preserve_args": True,
                "note": "按原长度转为字符语义 NVARCHAR2",
            },
            {
                "from_types": ["DATETIME"],
                "to_type": "TIMESTAMP(0)",
                "preserve_args": False,
                "note": "DATETIME 转 TIMESTAMP(0)",
            },
        ],
        conditional_rules=[],
    ),
)

_BUILTIN_PRESET_MAP: Dict[str, Dict[str, Any]] = {
    p["policy_id"]: p for p in BUILTIN_ADAPTATION_PRESETS
}


def default_adaptation_policy() -> Dict[str, Any]:
    """返回默认的原样直通策略（完全向后兼容既有工作区）."""
    return copy.deepcopy(_BUILTIN_PRESET_MAP["passthrough"]["policy"])


def get_builtin_adaptation_preset(preset_id: str) -> Optional[Dict[str, Any]]:
    pid = str(preset_id or "").strip()
    hit = _BUILTIN_PRESET_MAP.get(pid)
    return copy.deepcopy(hit) if hit else None


def list_builtin_adaptation_presets() -> List[Dict[str, Any]]:
    return [copy.deepcopy(p) for p in BUILTIN_ADAPTATION_PRESETS]


def normalize_adaptation_policy(raw: Any) -> Dict[str, Any]:
    """将任意输入（None / JSON 字符串 / 字典 / preset_id）规范化为合法完整的适配策略字典."""
    base = default_adaptation_policy()
    if raw is None or raw == "":
        return base

    obj: Any = raw
    if isinstance(raw, str):
        txt = raw.strip()
        if not txt or txt == "{}":
            return base
        if txt in _BUILTIN_PRESET_MAP:
            return copy.deepcopy(_BUILTIN_PRESET_MAP[txt]["policy"])
        try:
            obj = json.loads(txt)
        except Exception:
            return base

    if not isinstance(obj, dict) or not obj:
        return base

    # 若仅传入 preset_id 且未覆盖细节，则以内置预设为底
    pid = str(obj.get("preset_id") or "").strip()
    if pid in _BUILTIN_PRESET_MAP and len(obj) <= 2 and "string_scaling" not in obj and "type_mappings" not in obj:
        preset_pol = copy.deepcopy(_BUILTIN_PRESET_MAP[pid]["policy"])
        if "enabled" in obj:
            preset_pol["enabled"] = bool(obj["enabled"])
        return preset_pol

    enabled = bool(obj.get("enabled", False))
    preset_id = pid or ("custom" if enabled else "passthrough")
    name = str(obj.get("name") or "").strip()
    if not name:
        if preset_id in _BUILTIN_PRESET_MAP:
            name = _BUILTIN_PRESET_MAP[preset_id]["name"]
        else:
            name = "自定义适配策略" if enabled else "原样直通（官方标准）"

    anti_shrink = bool(obj.get("anti_shrink", False))
    strict_nc = bool(obj.get("strict_national_char", False))

    raw_sc = obj.get("string_scaling") if isinstance(obj.get("string_scaling"), dict) else {}
    apply_to = _norm_str_list(raw_sc.get("apply_to"), upper=True)
    if not apply_to:
        apply_to = ["VARCHAR", "VARCHAR2", "CHARACTER VARYING"]
    overflow_raw = clean_sql_type_input(str(raw_sc.get("overflow_type") or "TEXT")).upper()
    if not overflow_raw:
        overflow_raw = "TEXT"

    string_scaling = {
        "enabled": bool(raw_sc.get("enabled", False)),
        "multiplier": _clamp_float(raw_sc.get("multiplier"), 1.0, 0.1, 20.0),
        "apply_to": apply_to,
        "skip_explicit_byte_unit": bool(raw_sc.get("skip_explicit_byte_unit", True)),
        "min_length": int(_clamp_int(raw_sc.get("min_length"), 2, 0, 100000) or 0),
        "max_length": int(_clamp_int(raw_sc.get("max_length"), 4000, 0, 1000000) or 0),
        "overflow_type": overflow_raw,
    }

    type_mappings: List[Dict[str, Any]] = []
    for m in obj.get("type_mappings") or []:
        if not isinstance(m, dict):
            continue
        from_types = [_norm_base_token(x) for x in _norm_str_list(m.get("from_types"), upper=True)]
        from_types = [x for x in from_types if x]
        to_type = clean_sql_type_input(str(m.get("to_type") or "")).upper()
        if not from_types or not to_type:
            continue
        type_mappings.append(
            {
                "from_types": from_types,
                "to_type": to_type,
                "preserve_args": bool(m.get("preserve_args", True)),
                "note": str(m.get("note") or "").strip()[:120],
            }
        )

    conditional_rules: List[Dict[str, Any]] = []
    for idx, r in enumerate(obj.get("conditional_rules") or [], start=1):
        if not isinstance(r, dict):
            continue
        rm = r.get("match") if isinstance(r.get("match"), dict) else {}
        ra = r.get("action") if isinstance(r.get("action"), dict) else {}
        mode = str(ra.get("mode") or "keep_raw").strip().lower()
        if mode not in ("keep_raw", "scale_and_rewrite"):
            mode = "keep_raw"
        rule_id = str(r.get("id") or f"rule_{idx}").strip()[:48] or f"rule_{idx}"
        rule_name = str(r.get("name") or f"条件规则 {idx}").strip()[:80]
        to_type_act = clean_sql_type_input(str(ra.get("to_type") or "")).upper()
        ov_act = clean_sql_type_input(str(ra.get("overflow_type") or "")).upper()
        conditional_rules.append(
            {
                "id": rule_id,
                "name": rule_name,
                "enabled": bool(r.get("enabled", True)),
                "match": {
                    "base_types": [
                        _norm_base_token(x)
                        for x in _norm_str_list(rm.get("base_types"), upper=True)
                        if _norm_base_token(x)
                    ],
                    "min_len": _clamp_int(rm.get("min_len"), None, 0, 1000000),
                    "max_len": _clamp_int(rm.get("max_len"), None, 0, 1000000),
                    "data_categories": _norm_str_list(rm.get("data_categories")),
                    "domain_keywords": _norm_str_list(rm.get("domain_keywords")),
                    "name_keywords": _norm_str_list(rm.get("name_keywords")),
                },
                "action": {
                    "mode": mode,
                    "to_type": to_type_act,
                    "multiplier": _clamp_float(ra.get("multiplier"), 1.0, 0.1, 20.0),
                    "fixed_length": _clamp_int(ra.get("fixed_length"), None, 1, 1000000),
                    "max_length": _clamp_int(ra.get("max_length"), None, 0, 1000000),
                    "overflow_type": ov_act,
                },
            }
        )

    return {
        "enabled": enabled,
        "preset_id": preset_id,
        "name": name,
        "anti_shrink": anti_shrink,
        "strict_national_char": strict_nc,
        "string_scaling": string_scaling,
        "type_mappings": type_mappings,
        "conditional_rules": conditional_rules,
    }


def serialize_adaptation_policy(raw: Any) -> str:
    """将适配策略序列化为稳定 JSON 字符串（未启用且为默认原样时存 '{}'）."""
    pol = normalize_adaptation_policy(raw)
    if (
        not pol["enabled"]
        and not pol["anti_shrink"]
        and not pol["strict_national_char"]
        and not pol["type_mappings"]
        and not pol["conditional_rules"]
        and not pol["string_scaling"]["enabled"]
    ):
        return "{}"
    return json.dumps(pol, ensure_ascii=False, separators=(",", ":"))


def policy_is_active(policy: Any) -> bool:
    if not policy:
        return False
    if isinstance(policy, dict) and not policy.get("enabled"):
        return False
    return bool(normalize_adaptation_policy(policy).get("enabled"))


def policy_distinguishes_national_char(policy: Any) -> bool:
    """判断当前适配策略是否要求严格区分 NVARCHAR/NVARCHAR2/NCHAR 与 VARCHAR/CHAR."""
    if not policy_is_active(policy):
        return False
    pol = normalize_adaptation_policy(policy)
    if pol.get("strict_national_char"):
        return True
    for m in pol.get("type_mappings") or []:
        if is_national_char_type(m.get("to_type") or ""):
            return True
    for r in pol.get("conditional_rules") or []:
        if not r.get("enabled", True):
            continue
        act = r.get("action") or {}
        if act.get("mode") == "scale_and_rewrite" and is_national_char_type(act.get("to_type") or ""):
            return True
    return False


def summarize_adaptation_policy(policy: Any) -> Dict[str, Any]:
    """生成前端抽屉/徽标与离线报告展示的精简摘要."""
    pol = normalize_adaptation_policy(policy)
    enabled = bool(pol.get("enabled"))
    if not enabled:
        return {
            "enabled": False,
            "preset_id": "passthrough",
            "name": "原样直通（官方标准）",
            "short_badge": "原样",
            "summary_text": "按官方字典原样对标",
            "anti_shrink": False,
            "strict_national_char": False,
            "rule_count": 0,
            "mapping_count": 0,
        }

    sc = pol["string_scaling"]
    mappings = pol.get("type_mappings") or []
    rules = [r for r in (pol.get("conditional_rules") or []) if r.get("enabled", True)]
    distinguishes_nc = policy_distinguishes_national_char(pol)

    parts: List[str] = []
    short_badge = ""

    # 检查是否存在 VARCHAR -> NVARCHAR2 这类核心字符语义直转
    nc_map = next(
        (m for m in mappings if is_national_char_type(m.get("to_type") or "")),
        None,
    )
    if sc.get("enabled") and abs(float(sc.get("multiplier") or 1.0) - 1.0) > 1e-6:
        f_txt = _fmt_factor(float(sc["multiplier"]))
        short_badge = f"×{f_txt} 扩容"
        parts.append(f"字符 ×{f_txt}")
        if int(sc.get("max_length") or 0) > 0:
            ov = sc.get("overflow_type") or "TEXT"
            parts.append(f">{sc['max_length']}→{ov}")
    elif nc_map is not None:
        tgt_nc = str(nc_map.get("to_type") or "NVARCHAR2")
        short_badge = f"→{tgt_nc}"
        parts.append(f"VARCHAR→{tgt_nc}(原长)")
        if int(sc.get("max_length") or 0) > 0:
            ov = sc.get("overflow_type") or "TEXT"
            parts.append(f">{sc['max_length']}→{ov}")
    elif mappings:
        first_m = mappings[0]
        short_badge = f"→{first_m['to_type']}"
        parts.append(f"{len(mappings)}条类型改写")
    else:
        short_badge = "已适配"

    if mappings and not nc_map:
        parts.append(f"{len(mappings)}条类型改写")
    if rules:
        parts.append(f"{len(rules)}条例外")
    if pol.get("anti_shrink"):
        parts.append("防缩水")

    return {
        "enabled": True,
        "preset_id": pol["preset_id"],
        "name": pol["name"],
        "short_badge": short_badge,
        "summary_text": " · ".join(parts) if parts else pol["name"],
        "anti_shrink": bool(pol.get("anti_shrink")),
        "strict_national_char": distinguishes_nc,
        "rule_count": len(rules),
        "mapping_count": len(mappings),
    }


def _parse_type_parts(raw_type: str) -> Dict[str, Any]:
    cleaned = clean_sql_type_input(raw_type or "")
    if not cleaned:
        return {
            "raw": "",
            "base": "",
            "args_raw": "",
            "first_len": None,
            "unit": "",
            "has_parens": False,
        }
    m = re.search(r"\(([^)]*)\)", cleaned)
    args_raw = m.group(1).strip() if m else ""
    base = re.sub(r"\([^)]*\)", "", cleaned)
    base = " ".join(base.split()).strip().upper()
    unit = ""
    first_len: Optional[int] = None
    if args_raw:
        if re.search(r"\bbyte\b", args_raw, re.IGNORECASE):
            unit = "BYTE"
        elif re.search(r"\bchar\b", args_raw, re.IGNORECASE):
            unit = "CHAR"
        first_tok = re.sub(r"\b(?:byte|char)\b", "", args_raw.split(",")[0], flags=re.IGNORECASE).strip()
        if re.fullmatch(r"\d+", first_tok):
            first_len = int(first_tok)
    return {
        "raw": cleaned,
        "base": base,
        "args_raw": args_raw,
        "first_len": first_len,
        "unit": unit,
        "has_parens": bool(m),
    }


def _rule_matches(
    rule: Dict[str, Any],
    parts: Dict[str, Any],
    std_item: Optional[Dict[str, Any]],
) -> bool:
    if not rule.get("enabled", True):
        return False
    m = rule.get("match") or {}
    base_types = m.get("base_types") or []
    min_len = m.get("min_len")
    max_len = m.get("max_len")
    data_cats = m.get("data_categories") or []
    dom_kws = m.get("domain_keywords") or []
    name_kws = m.get("name_keywords") or []

    # 没有任何过滤条件的规则不盲目吞掉所有列，除非显式填写了至少一项条件
    if not any((base_types, min_len is not None, max_len is not None, data_cats, dom_kws, name_kws)):
        return False

    if base_types:
        if parts["base"] not in set(base_types):
            return False

    if min_len is not None:
        if parts["first_len"] is None or parts["first_len"] < int(min_len):
            return False

    if max_len is not None:
        if parts["first_len"] is None or parts["first_len"] > int(max_len):
            return False

    item = std_item or {}
    if data_cats:
        dcat = str(item.get("data_category") or "").strip().lower()
        if not dcat or not any(c.lower() in dcat for c in data_cats):
            return False

    if dom_kws:
        dom = str(item.get("domain_name") or "").strip().lower()
        if not dom or not any(k.lower() in dom for k in dom_kws):
            return False

    if name_kws:
        haystack = " ".join(
            str(item.get(k) or "") for k in ("std_code", "en_abbr", "en_name", "cn_name", "cn_alias")
        ).lower()
        if not haystack.strip() or not any(k.lower() in haystack for k in name_kws):
            return False

    return True


def _apply_length_cap(
    target_base: str,
    length_val: int,
    max_length: int,
    overflow_type: str,
) -> Tuple[str, bool]:
    if max_length > 0 and length_val > max_length:
        ov = (overflow_type or "TEXT").strip().upper()
        if ov == "CLAMP":
            return f"{target_base}({max_length})", True
        return ov, True
    return f"{target_base}({length_val})", False


def apply_adaptation_policy(
    raw_type: str,
    *,
    std_item: Optional[Dict[str, Any]] = None,
    policy: Any = None,
    db_type: str = "",
) -> Dict[str, Any]:
    """将官方原始物理类型按库级动态适配策略换算为最终有效落标类型，并返回完整溯源."""
    del db_type  # 保留扩展位
    cleaned_raw = clean_sql_type_input(raw_type or "")
    if not cleaned_raw or not policy_is_active(policy):
        return {
            "adapted_type": cleaned_raw,
            "raw_type": cleaned_raw,
            "changed": False,
            "rule_name": "",
            "reason": "",
            "detail": "",
            "factor": None,
            "overflowed": False,
        }

    pol = normalize_adaptation_policy(policy)
    parts = _parse_type_parts(cleaned_raw)
    sc = pol["string_scaling"]
    base_max_len = int(sc.get("max_length") or 0)
    base_overflow = str(sc.get("overflow_type") or "TEXT").strip().upper() or "TEXT"

    # 1. 有序条件细分例外（自上而下命中首条优先）
    for rule in pol.get("conditional_rules") or []:
        if not _rule_matches(rule, parts, std_item):
            continue
        act = rule.get("action") or {}
        rname = str(rule.get("name") or "条件例外")
        mode = act.get("mode", "keep_raw")
        if mode == "keep_raw":
            return {
                "adapted_type": cleaned_raw,
                "raw_type": cleaned_raw,
                "changed": False,
                "rule_name": rname,
                "reason": f"例外:{rname}",
                "detail": f"命中例外「{rname}」，保持官方原类型 {cleaned_raw}",
                "factor": 1.0,
                "overflowed": False,
            }

        # mode == "scale_and_rewrite"
        target_to = str(act.get("to_type") or "").strip().upper()
        mult = float(act.get("multiplier") or 1.0)
        fixed_len = act.get("fixed_length")
        eff_max = base_max_len if act.get("max_length") is None else int(act["max_length"])
        eff_ov = str(act.get("overflow_type") or "").strip().upper() or base_overflow

        if target_to and "(" in target_to:
            adapted = target_to
            overflowed = False
            applied_factor = None
        else:
            out_base = target_to or parts["base"]
            if fixed_len is not None:
                adapted, overflowed = _apply_length_cap(out_base, int(fixed_len), eff_max, eff_ov)
                applied_factor = None
            elif parts["first_len"] is not None:
                new_len = max(1, int(math.ceil(parts["first_len"] * mult)))
                adapted, overflowed = _apply_length_cap(out_base, new_len, eff_max, eff_ov)
                applied_factor = mult if abs(mult - 1.0) > 1e-6 else None
            elif parts["has_parens"]:
                adapted = f"{out_base}({parts['args_raw']})"
                overflowed = False
                applied_factor = None
            else:
                adapted = out_base
                overflowed = False
                applied_factor = None

        changed = adapted.upper() != cleaned_raw.upper()
        reason_bits: List[str] = []
        if target_to and _norm_base_token(target_to) != parts["base"]:
            reason_bits.append(f"→{target_to}")
        if fixed_len is not None:
            reason_bits.append(f"定长{fixed_len}")
        elif applied_factor is not None:
            reason_bits.append(f"×{_fmt_factor(applied_factor)}")
        if overflowed:
            reason_bits.append(f"超{eff_max}→{eff_ov}")
        reason = " ".join(reason_bits) or f"例外:{rname}"
        return {
            "adapted_type": adapted,
            "raw_type": cleaned_raw,
            "changed": changed,
            "rule_name": rname,
            "reason": reason,
            "detail": f"命中例外「{rname}」：{cleaned_raw} → {adapted}",
            "factor": applied_factor,
            "overflowed": overflowed,
        }

    # 2. 通用基线：先基础类型改写，再字符长度倍率与封顶
    out_base = parts["base"]
    out_args = parts["args_raw"]
    out_has_parens = parts["has_parens"]
    out_len = parts["first_len"]
    full_replaced = False
    mapping_note = ""
    base_rewritten = False

    for mp in pol.get("type_mappings") or []:
        if parts["base"] in set(mp.get("from_types") or []):
            to_t = str(mp.get("to_type") or "").strip().upper()
            if not to_t:
                continue
            mapping_note = str(mp.get("note") or "").strip()
            if "(" in to_t or not mp.get("preserve_args", True):
                out_base = to_t
                out_args = ""
                out_has_parens = False
                out_len = None
                full_replaced = True
            else:
                out_base = to_t
            base_rewritten = True
            break

    if full_replaced:
        adapted = out_base
        changed = adapted.upper() != cleaned_raw.upper()
        return {
            "adapted_type": adapted,
            "raw_type": cleaned_raw,
            "changed": changed,
            "rule_name": mapping_note or f"{parts['base']}→{out_base}",
            "reason": f"→{out_base}",
            "detail": f"类型改写：{cleaned_raw} → {adapted}" + (f"（{mapping_note}）" if mapping_note else ""),
            "factor": None,
            "overflowed": False,
        }

    # 3. 字符类长度倍率与封顶
    applied_factor: Optional[float] = None
    overflowed = False
    scaled_len = out_len
    apply_set = set(sc.get("apply_to") or [])
    if (
        sc.get("enabled")
        and parts["base"] in apply_set
        and out_len is not None
        and out_len >= int(sc.get("min_length") or 0)
        and not (sc.get("skip_explicit_byte_unit", True) and parts["unit"] == "BYTE")
    ):
        mult = float(sc.get("multiplier") or 1.0)
        if abs(mult - 1.0) > 1e-6:
            scaled_len = max(1, int(math.ceil(out_len * mult)))
            applied_factor = mult

    # 组装结果并检查字符串上限溢出（适用于扩容后或原长转 NVARCHAR2 超阈值）
    is_string_out = parse_sql_type_spec(out_base).get("family") == "STRING"
    if is_string_out and scaled_len is not None:
        if (applied_factor is not None or base_rewritten) and base_max_len > 0 and scaled_len > base_max_len:
            adapted, overflowed = _apply_length_cap(out_base, scaled_len, base_max_len, base_overflow)
        elif applied_factor is not None or base_rewritten:
            adapted = f"{out_base}({scaled_len})"
        else:
            adapted = cleaned_raw
    elif base_rewritten:
        adapted = f"{out_base}({out_args})" if out_has_parens else out_base
    else:
        adapted = cleaned_raw

    changed = adapted.upper() != cleaned_raw.upper()
    reason_bits = []
    if base_rewritten:
        reason_bits.append(f"→{out_base}")
    if applied_factor is not None:
        reason_bits.append(f"×{_fmt_factor(applied_factor)}")
    if overflowed:
        reason_bits.append(f"超{base_max_len}→{base_overflow}")
    reason = " ".join(reason_bits)
    rule_name = mapping_note or (f"字符倍率 ×{_fmt_factor(applied_factor)}" if applied_factor is not None else "")
    detail = f"动态适配：{cleaned_raw} → {adapted}" if changed else ""
    return {
        "adapted_type": adapted,
        "raw_type": cleaned_raw,
        "changed": changed,
        "rule_name": rule_name,
        "reason": reason,
        "detail": detail,
        "factor": applied_factor,
        "overflowed": overflowed,
    }


def evaluate_capacity_and_anti_shrink(
    actual_type: str,
    target_type: str,
    *,
    db_type: str = "",
    anti_shrink: bool = False,
    preserve_national_char: bool = False,
) -> Dict[str, Any]:
    """判定实库字段类型相对于适配目标类型的容量不足与防缩水放行状态.

    - is_insufficient: True 表示实库容量小于适配目标（存在截断/溢出风险），必须严判 NON_COMPLIANT；
    - anti_shrink_pass: True 表示开启防缩水且实库属兼容更宽类型（含无界 TEXT/CLOB 宽于定长 VARCHAR/NVARCHAR2），
      落标检查标为 PARTIAL_COMPLIANT，纳入贯标队列时保留实库类型不缩窄。
    """
    act = parse_sql_type_spec(actual_type or "", db_type=db_type)
    tgt = parse_sql_type_spec(target_type or "", db_type=db_type)
    if act["empty"] or tgt["empty"]:
        return {"is_insufficient": False, "anti_shrink_pass": False, "detail": ""}

    af, tf = act["family"], tgt["family"]
    asub, tsub = act["sub"], tgt["sub"]

    is_insufficient = False
    anti_shrink_pass = False
    detail = ""

    if af == "STRING" and tf == "STRING":
        if tgt["unbounded"]:
            if not act["unbounded"]:
                is_insufficient = True
                detail = f"实库定长 {actual_type} 小于无界目标 {target_type}"
        elif act["unbounded"]:
            # 无界 TEXT / CLOB / STRING 宽于定长 VARCHAR / NVARCHAR2 / CHAR
            if anti_shrink:
                anti_shrink_pass = True
                detail = f"防缩水放行：实库无界类型 {actual_type} 宽于适配标准 {target_type}"
        else:
            a_len = int(act["char_len"] or 0)
            t_len = int(tgt["char_len"] or 0)
            if preserve_national_char and tgt.get("is_national") and not act.get("is_national"):
                # 目标明确要求 NVARCHAR2(N)，实库仍是按字节计数的 VARCHAR(M)
                if a_len < t_len * 3:
                    is_insufficient = True
                    detail = f"实库字节类型 {actual_type} 无法保证容纳字符语义目标 {target_type}"
            elif a_len < t_len:
                is_insufficient = True
                detail = f"实库长度 {actual_type} 小于适配标准 {target_type}"
            elif a_len > t_len and anti_shrink:
                same_sub = asub == tsub
                same_nc = (not preserve_national_char) or (
                    bool(act.get("is_national")) == bool(tgt.get("is_national"))
                )
                if same_sub and same_nc:
                    anti_shrink_pass = True
                    detail = f"防缩水放行：实库 {actual_type} 宽于适配标准 {target_type}"
    elif af == "NUMERIC" and tf == "NUMERIC" and asub == "DECIMAL" and tsub == "DECIMAL":
        if tgt["unbounded"]:
            if not act["unbounded"]:
                is_insufficient = True
                detail = f"实库定长 {actual_type} 小于无界数值 {target_type}"
        elif act["unbounded"]:
            if anti_shrink:
                anti_shrink_pass = True
                detail = f"防缩水放行：实库无界数值 {actual_type} 宽于适配标准 {target_type}"
        else:
            a_i, a_s = int(act["int_digits"] or 0), int(act["scale"] or 0)
            t_i, t_s = int(tgt["int_digits"] or 0), int(tgt["scale"] or 0)
            if a_i < t_i or a_s < t_s:
                is_insufficient = True
                detail = f"实库精度 {actual_type} 小于适配标准 {target_type}"
            elif anti_shrink and (a_i > t_i or a_s > t_s):
                anti_shrink_pass = True
                detail = f"防缩水放行：实库 {actual_type} 宽于适配标准 {target_type}"
    elif af == "NUMERIC" and tf == "NUMERIC" and asub == "INT" and tsub == "INT":
        a_b, t_b = int(act["bits"] or 32), int(tgt["bits"] or 32)
        if a_b < t_b:
            is_insufficient = True
            detail = f"实库整型位宽 {actual_type} 小于适配标准 {target_type}"
        elif anti_shrink and a_b > t_b:
            anti_shrink_pass = True
            detail = f"防缩水放行：实库 {actual_type} 宽于适配标准 {target_type}"
    elif af == "BINARY" and tf == "BINARY":
        if tgt["unbounded"]:
            if not act["unbounded"]:
                is_insufficient = True
                detail = f"实库定长 {actual_type} 小于无界目标 {target_type}"
        elif act["unbounded"]:
            if anti_shrink:
                anti_shrink_pass = True
                detail = f"防缩水放行：实库 {actual_type} 宽于适配标准 {target_type}"
        else:
            a_b, t_b = int(act["byte_len"] or 0), int(tgt["byte_len"] or 0)
            if a_b < t_b:
                is_insufficient = True
                detail = f"实库字节长 {actual_type} 小于适配标准 {target_type}"
            elif anti_shrink and a_b > t_b:
                anti_shrink_pass = True
                detail = f"防缩水放行：实库 {actual_type} 宽于适配标准 {target_type}"
    else:
        # 跨语义族或混合数值：检查 actual 是否能够包住 target（source=target, dest=actual）
        compat = analyze_cross_column_compatibility(
            target_type,
            actual_type,
            source_db_type=db_type,
            target_db_type=db_type,
        )
        if compat.get("applicable") and compat.get("capacity_status") == "INSUFFICIENT":
            is_insufficient = True
            detail = str(compat.get("capacity_detail") or f"实库 {actual_type} 无法容纳适配标准 {target_type}")

    return {
        "is_insufficient": is_insufficient,
        "anti_shrink_pass": anti_shrink_pass,
        "detail": detail,
    }
