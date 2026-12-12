"""传输中流式合规脱敏算子、控制字符清洗与参数化派生列求值 (masking.py)."""

from __future__ import annotations

import hashlib
import re
from typing import Any, Callable, Dict, List, Optional, Sequence

MASK_RULES: Dict[str, Dict[str, str]] = {
    "none": {"label": "原样传输", "example": "保持原值"},
    "phone": {"label": "手机号掩码", "example": "138****8899"},
    "id_card": {"label": "身份证掩码", "example": "110101********1234"},
    "bank_card": {"label": "银行卡掩码", "example": "622202******8910"},
    "name": {"label": "姓名脱敏", "example": "张**"},
    "hash_salt": {"label": "加盐单向哈希", "example": "sha256(salt+val)[:16]"},
    "ctrl_clean": {"label": "控制字符清洗", "example": "剔除 \\x00 等非法字符"},
}

_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_VAR_TOKEN_RE = re.compile(r"\$\{([a-zA-Z_][a-zA-Z0-9_]{0,47})\}")


def mask_phone(val: Any) -> Any:
    if val is None:
        return None
    s = str(val).strip()
    if len(s) >= 7:
        return s[:3] + "*" * max(4, len(s) - 7) + s[-4:]
    if len(s) >= 3:
        return s[0] + "*" * (len(s) - 2) + s[-1]
    return "*" * len(s)


def mask_id_card(val: Any) -> Any:
    if val is None:
        return None
    s = str(val).strip()
    if len(s) >= 12:
        return s[:6] + "*" * (len(s) - 10) + s[-4:]
    if len(s) >= 6:
        return s[:2] + "*" * (len(s) - 4) + s[-2:]
    return "*" * len(s)


def mask_bank_card(val: Any) -> Any:
    if val is None:
        return None
    s = str(val).strip()
    if len(s) >= 12:
        return s[:6] + "*" * (len(s) - 10) + s[-4:]
    if len(s) >= 6:
        return s[:2] + "*" * (len(s) - 4) + s[-2:]
    return "*" * len(s)


def mask_name(val: Any) -> Any:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return s
    if len(s) == 1:
        return "*"
    return s[0] + "*" * (len(s) - 1)


def make_salted_hash(salt: str) -> Callable[[Any], Any]:
    prefix = f"{salt or 'dataog-migrator'}:"

    def _fn(val: Any) -> Any:
        if val is None:
            return None
        raw = (prefix + str(val)).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:24]

    return _fn


def clean_control_chars(val: Any) -> Any:
    if isinstance(val, str):
        return _CTRL_RE.sub("", val)
    return val


def get_mask_fn(rule: str, *, salt: str = "dataog-migrator") -> Optional[Callable[[Any], Any]]:
    r = str(rule or "none").strip().lower()
    if r in ("", "none"):
        return None
    if r == "phone":
        return mask_phone
    if r == "id_card":
        return mask_id_card
    if r == "bank_card":
        return mask_bank_card
    if r == "name":
        return mask_name
    if r == "hash_salt":
        return make_salted_hash(salt)
    if r == "ctrl_clean":
        return clean_control_chars
    raise ValueError(f"不支持的脱敏算子: {rule}")


def has_active_masking(column_mappings: Sequence[Dict[str, Any]]) -> bool:
    for col in column_mappings:
        if not col.get("keep", True):
            continue
        rule = str(col.get("mask_rule") or "none").strip().lower()
        if rule not in ("", "none"):
            return True
    return False


def compile_row_transformer(
    column_mappings: Sequence[Dict[str, Any]],
    *,
    salt: str = "dataog-migrator",
    always_clean_nul: bool = True,
) -> Optional[Callable[[Sequence[Any]], List[Any]]]:
    """为一批选中列编译高速流式行转换器；若无需转换且不清洗返回 None 以启用零解析快车道."""
    kept = [c for c in column_mappings if c.get("keep", True)]
    fns: List[Optional[Callable[[Any], Any]]] = [
        get_mask_fn(str(c.get("mask_rule") or "none"), salt=salt) for c in kept
    ]
    any_fn = any(fn is not None for fn in fns)
    if not any_fn and not always_clean_nul:
        return None

    active_pairs = [(idx, fn) for idx, fn in enumerate(fns) if fn is not None]

    def _transform(row: Sequence[Any]) -> List[Any]:
        out = list(row)
        if always_clean_nul:
            for idx, v in enumerate(out):
                if isinstance(v, str) and "\x00" in v:
                    out[idx] = v.replace("\x00", "")
        for idx, fn in active_pairs:
            if idx < len(out):
                out[idx] = fn(out[idx])
        return out

    return _transform


def render_sql_variables(expr: str, variables: Optional[Dict[str, Any]] = None) -> str:
    """安全渲染 ${biz_date} 等任务参数（自动防单引号注入与多语句注入）."""
    raw = str(expr or "")
    if not raw or "${" not in raw:
        return raw
    vals = variables or {}

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in vals:
            raise ValueError(f"SQL 条件或派生列引用了未提供的参数变量: ${{{key}}}")
        v = str(vals[key])
        if any(tok in v for tok in (";", "--", "/*", "*/", "\x00")):
            raise ValueError(f"参数变量 {key} 含非法 SQL 控制字符，已拦截")
        return v.replace("'", "''")

    return _VAR_TOKEN_RE.sub(_replace, raw)


def preview_mask_sample(rule: str, sample_value: str, *, salt: str = "dataog-migrator") -> str:
    fn = get_mask_fn(rule, salt=salt)
    if fn is None:
        return sample_value
    return str(fn(sample_value))
