"""星型中间类型映射体系 (2N 替代 N^2)、4 级兼容诊断、金融小数守卫与跨方言建表 DDL 生成 (type_mapper.py)."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    from core.platform.dialects import (
        build_dialect_ddl as _host_build_ddl,
        quote_dialect_ident as _host_quote_ident,
        translate_column_type as _host_translate_type,
    )
except Exception:  # pragma: no cover - 离线 SDK 沙箱回退
    _host_build_ddl = None
    _host_quote_ident = None
    _host_translate_type = None


_TYPE_PARAM_RE = re.compile(r"^\s*([a-zA-Z0-9_ ]+?)(?:\s*\(\s*([^)]+)\s*\))?\s*(unsigned)?\s*$", re.IGNORECASE)
_FLOAT_TOKENS = ("float", "double", "real", "binary_float", "binary_double")
_DECIMAL_TOKENS = ("decimal", "numeric", "number", "money", "dec")

BACKTICK_DIALECTS = frozenset({"MYSQL", "MARIADB", "OCEANBASE", "DORIS", "STARROCKS", "TIDB", "INCEPTOR", "HIVE", "GBASE"})


def normalize_dialect(db_type: str) -> str:
    dt = str(db_type or "PGSQL").strip().upper()
    if dt in ("POSTGRES", "POSTGRESQL", "OPENGAUSS"):
        return "PGSQL"
    if dt in ("GAUSSDB", "GAUSSDB_DWS"):
        return "DWS"
    if dt in ("HIVE", "ARGODB"):
        return "INCEPTOR"
    if dt in ("MARIADB",):
        return "MYSQL"
    return dt or "PGSQL"


def quote_ident(name: str, db_type: str) -> str:
    raw = str(name or "").strip().strip('"').strip("`").strip("[]")
    if _host_quote_ident is not None:
        try:
            return str(_host_quote_ident(raw, normalize_dialect(db_type)))
        except Exception:
            pass
    dt = normalize_dialect(db_type)
    if dt in BACKTICK_DIALECTS:
        return "`" + raw.replace("`", "``") + "`"
    return '"' + raw.replace('"', '""') + '"'


def qualify_table(schema_name: str, table_name: str, db_type: str) -> str:
    dt = normalize_dialect(db_type)
    q_tbl = quote_ident(table_name, dt)
    sc = str(schema_name or "").strip()
    if not sc or (dt == "SQLITE" and sc.lower() == "main"):
        return q_tbl
    return f"{quote_ident(sc, dt)}.{q_tbl}"


def _parse_type(raw_type: str) -> Tuple[str, Optional[int], Optional[int], bool]:
    txt = str(raw_type or "VARCHAR(255)").strip()
    m = _TYPE_PARAM_RE.match(txt)
    if not m:
        return txt.lower(), None, None, "unsigned" in txt.lower()
    base = re.sub(r"\s+", " ", m.group(1).strip().lower())
    unsigned = bool(m.group(3)) or ("unsigned" in base)
    base = base.replace(" unsigned", "").strip()
    p1: Optional[int] = None
    p2: Optional[int] = None
    if m.group(2):
        parts = [p.strip() for p in m.group(2).split(",")]
        if parts and re.match(r"^\d+", parts[0]):
            p1 = int(re.match(r"^(\d+)", parts[0]).group(1))  # type: ignore[union-attr]
        if len(parts) > 1 and re.match(r"^\d+", parts[1]):
            p2 = int(re.match(r"^(\d+)", parts[1]).group(1))  # type: ignore[union-attr]
    return base, p1, p2, unsigned


def to_canonical_type(src_type: str) -> Dict[str, Any]:
    """第一段转换：源方言类型 -> 星型标准中间类型."""
    base, p1, p2, unsigned = _parse_type(src_type)

    if any(tok in base for tok in _DECIMAL_TOKENS):
        if base == "money":
            return {"kind": "decimal", "precision": 19, "scale": 4, "unsigned": False, "raw": src_type}
        if base == "number" and p1 is None and p2 is None:
            return {"kind": "decimal", "precision": 38, "scale": 10, "unsigned": False, "raw": src_type}
        if base == "number" and (p2 is None or p2 == 0) and p1 is not None and p1 <= 18:
            return {"kind": "int64" if p1 > 9 else "int32", "precision": p1, "scale": 0, "unsigned": False, "raw": src_type}
        return {
            "kind": "decimal",
            "precision": p1 or 18,
            "scale": p2 if p2 is not None else 2,
            "unsigned": unsigned,
            "raw": src_type,
        }
    if base in ("tinyint", "int1"):
        return {"kind": "int16" if unsigned else "int8", "unsigned": unsigned, "raw": src_type}
    if base in ("smallint", "int2", "short"):
        return {"kind": "int32" if unsigned else "int16", "unsigned": unsigned, "raw": src_type}
    if base in ("int", "integer", "int4", "mediumint", "serial"):
        return {"kind": "int64" if unsigned else "int32", "unsigned": unsigned, "raw": src_type}
    if base in ("bigint", "int8", "bigserial"):
        if unsigned:
            return {"kind": "decimal", "precision": 20, "scale": 0, "unsigned": True, "upgraded_unsigned": True, "raw": src_type}
        return {"kind": "int64", "unsigned": False, "raw": src_type}
    if any(tok in base for tok in _FLOAT_TOKENS):
        return {"kind": "float64", "raw": src_type}
    if base in ("bool", "boolean", "bit"):
        return {"kind": "bool", "raw": src_type}
    if base == "date":
        return {"kind": "date", "raw": src_type}
    if "timestamp" in base or base == "datetime":
        tz = "with time zone" in base or "timestamptz" in base
        return {"kind": "timestamp", "with_tz": tz, "raw": src_type}
    if base == "time":
        return {"kind": "time", "raw": src_type}
    if base in ("char", "nchar", "character"):
        return {"kind": "char", "length": p1 or 32, "raw": src_type}
    if base in ("varchar", "varchar2", "nvarchar", "nvarchar2", "character varying", "string"):
        return {"kind": "varchar", "length": p1 or 255, "raw": src_type}
    if base in ("text", "clob", "nclob", "longtext", "mediumtext", "tinytext"):
        return {"kind": "text", "raw": src_type}
    if base in ("blob", "bytea", "binary", "varbinary", "raw", "longblob"):
        return {"kind": "binary", "raw": src_type}
    if base in ("json", "jsonb"):
        return {"kind": "json", "raw": src_type}
    return {"kind": "unknown", "raw": src_type}


def from_canonical_type(canon: Dict[str, Any], target_db_type: str) -> Tuple[str, str, str]:
    """第二段转换：星型中间类型 -> 目标方言类型，返回 (target_type, diag_level, diag_note)."""
    dt = normalize_dialect(target_db_type)
    kind = canon["kind"]

    if kind == "decimal":
        p = int(canon["precision"]) if canon.get("precision") is not None else 18
        s = int(canon["scale"]) if canon.get("scale") is not None else 2
        if dt == "SQLITE":
            return f"NUMERIC({p},{s})", "semantic_warn", "SQLite 内部弱类型存储，金融金额已保留 NUMERIC 声明并以精确文本/Decimal 核对"
        if dt == "ORACLE":
            tgt = f"NUMBER({min(38, p)},{s})"
        elif dt in ("DWS", "PGSQL", "KINGBASE"):
            tgt = f"NUMERIC({p},{s})"
        else:
            tgt = f"DECIMAL({min(38, p)},{s})"
        if canon.get("upgraded_unsigned"):
            return tgt, "precision_adjust", "无符号 BIGINT 自动升档为 DECIMAL(20,0) 防溢出"
        return tgt, "lossless", "金融高精度小数严格保真（禁降浮点）"

    if kind in ("int8", "int16", "int32", "int64"):
        is_up = bool(canon.get("unsigned"))
        note = "无符号整数已自动升档位宽防溢出" if is_up else "无损兼容"
        lvl = "precision_adjust" if is_up else "lossless"
        if dt == "SQLITE":
            return "INTEGER", lvl, note
        if dt == "ORACLE":
            width = {"int8": 3, "int16": 5, "int32": 10, "int64": 19}[kind]
            return f"NUMBER({width})", lvl, note
        mapping = {"int8": "SMALLINT", "int16": "SMALLINT", "int32": "INTEGER", "int64": "BIGINT"}
        if dt in ("MYSQL", "DORIS", "STARROCKS", "INCEPTOR", "OCEANBASE", "TIDB") and kind == "int8":
            return "TINYINT", lvl, note
        return mapping[kind], lvl, note

    if kind == "float64":
        if dt == "SQLITE":
            return "REAL", "lossless", "无损兼容"
        if dt == "ORACLE":
            return "BINARY_DOUBLE", "lossless", "无损兼容"
        if dt in ("DWS", "PGSQL", "KINGBASE"):
            return "DOUBLE PRECISION", "lossless", "无损兼容"
        return "DOUBLE", "lossless", "无损兼容"

    if kind == "bool":
        if dt in ("ORACLE", "DB2"):
            return "NUMBER(1)" if dt == "ORACLE" else "SMALLINT", "semantic_warn", "目标库无原生 BOOLEAN，映射为 0/1 数值"
        if dt == "SQLITE":
            return "INTEGER", "semantic_warn", "SQLite 使用 0/1 存储布尔值"
        return "BOOLEAN", "lossless", "无损兼容"

    if kind == "date":
        if dt == "SQLITE":
            return "TEXT", "semantic_warn", "SQLite 按 ISO-8601 文本保存日期"
        return "DATE", "lossless", "无损兼容"

    if kind == "timestamp":
        tz = bool(canon.get("with_tz"))
        note = "带时区时间戳跨库需确认会话时区一致" if tz else "无损兼容"
        lvl = "semantic_warn" if tz else "lossless"
        if dt == "SQLITE":
            return "TEXT", "semantic_warn", "SQLite 按 ISO-8601 文本保存时间戳"
        if dt in ("MYSQL", "DORIS", "STARROCKS", "OCEANBASE", "TIDB"):
            return "DATETIME", lvl, note
        return "TIMESTAMP", lvl, note

    if kind == "time":
        if dt in ("ORACLE", "SQLITE", "DORIS", "STARROCKS", "INCEPTOR"):
            return "VARCHAR(16)" if dt != "SQLITE" else "TEXT", "semantic_warn", "目标库映射为时间文本"
        return "TIME", "lossless", "无损兼容"

    if kind == "char":
        ln = int(canon.get("length") or 32)
        if dt == "SQLITE":
            return "TEXT", "lossless", "无损兼容"
        if dt == "INCEPTOR":
            if ln > 65535:
                return "STRING", "precision_adjust", "超过 Inceptor VARCHAR(65535) 上限，自动映射为 STRING"
            return f"VARCHAR({ln})", "lossless", "无损兼容"
        return f"CHAR({ln})", "lossless", "无损兼容"

    if kind == "varchar":
        ln = int(canon.get("length") or 255)
        if dt == "SQLITE":
            return "TEXT", "lossless", "无损兼容"
        if dt == "INCEPTOR" and ln > 65535:
            return "STRING", "precision_adjust", "超过 Inceptor VARCHAR(65535) 上限，自动映射为 STRING"
        if dt == "ORACLE":
            return (f"VARCHAR2({ln})" if ln <= 4000 else "CLOB"), ("semantic_warn" if ln > 4000 else "lossless"), (
                "超 4000 字符转为 CLOB" if ln > 4000 else "无损兼容"
            )
        if dt in ("DORIS", "STARROCKS"):
            return f"VARCHAR({max(ln * 3, 64)})", "precision_adjust", "UTF-8 字节长度自动扩充防中文截断"
        return f"VARCHAR({ln})", "lossless", "无损兼容"

    if kind == "text":
        if dt == "ORACLE":
            return "CLOB", "semantic_warn", "大文本映射为 Oracle CLOB"
        if dt in ("DORIS", "STARROCKS", "INCEPTOR"):
            return "STRING", "lossless", "无损兼容"
        if dt == "DM8":
            return "CLOB", "semantic_warn", "大文本映射为达梦 CLOB"
        return "TEXT", "lossless", "无损兼容"

    if kind == "binary":
        if dt in ("DWS", "PGSQL", "KINGBASE"):
            return "BYTEA", "semantic_warn", "二进制列需确认编码一致"
        if dt == "INCEPTOR":
            return "BINARY", "semantic_warn", "二进制列需确认编码一致"
        if dt == "SQLITE":
            return "BLOB", "semantic_warn", "二进制列"
        return "BLOB", "semantic_warn", "二进制列需确认编码一致"

    if kind == "json":
        if dt in ("DWS", "PGSQL", "KINGBASE"):
            return "JSONB", "lossless", "无损兼容"
        if dt in ("MYSQL", "DORIS", "STARROCKS"):
            return "JSON", "lossless", "无损兼容"
        if dt == "INCEPTOR":
            return "STRING", "semantic_warn", "目标库无原生 JSON 类型，按 STRING 文本保存"
        return "TEXT" if dt != "ORACLE" else "CLOB", "semantic_warn", "目标库无原生 JSON 类型，按文本保存"

    return "VARCHAR(512)" if dt != "SQLITE" else "TEXT", "manual_confirm", f"源类型 {canon.get('raw')} 需人工确认目标映射"


def validate_no_financial_downgrade(src_type: str, target_type: str) -> None:
    """金融核心红线：严禁高精度小数 (DECIMAL/NUMERIC/NUMBER/MONEY) 降级为浮点类型."""
    s_base = _parse_type(src_type)[0]
    t_base = _parse_type(target_type)[0]
    is_src_dec = any(tok in s_base for tok in _DECIMAL_TOKENS)
    is_tgt_flt = any(tok in t_base for tok in _FLOAT_TOKENS)
    if is_src_dec and is_tgt_flt:
        raise ValueError(
            f"触发金融精度红线：严禁将高精度小数列 [{src_type}] 降级映射为浮点类型 [{target_type}]，请改用 DECIMAL/NUMERIC。"
        )


def map_column_type(src_type: str, src_db_type: str, tgt_db_type: str) -> Dict[str, Any]:
    """将单列类型通过星型中间体系映射至目标方言，并附带 4 级兼容诊断."""
    canon = to_canonical_type(src_type)
    tgt_type, diag_level, diag_note = from_canonical_type(canon, tgt_db_type)

    # 若运行在真实 Data.O.G 底座且非未知类型，参考底座方言翻译（但仍严守金融小数不降级红线）
    if _host_translate_type is not None and canon["kind"] not in ("decimal", "unknown"):
        try:
            host_res = _host_translate_type(src_type, normalize_dialect(src_db_type), normalize_dialect(tgt_db_type))
            if isinstance(host_res, str) and host_res.strip():
                candidate = host_res.strip()
                validate_no_financial_downgrade(src_type, candidate)
                tgt_type = candidate
        except Exception:
            pass

    return {
        "canonical_kind": canon["kind"],
        "target_type": tgt_type,
        "diag_level": diag_level,  # lossless | precision_adjust | semantic_warn | manual_confirm
        "diag_note": diag_note,
        "is_financial_decimal": canon["kind"] == "decimal",
    }


_INT_WIDTH = {"int8": 8, "int16": 16, "int32": 32, "int64": 64}
_STRING_KINDS = frozenset({"char", "varchar", "text"})


def _suggest_source_cast_expr(
    src_col: str,
    target_kind: str,
    target_type: str,
    src_db_type: str,
) -> str:
    """为存在语义/类型差异的异构列生成可供用户一键套用的推荐源端 SQL 转换表达式."""
    if not src_col:
        return ""
    q = quote_ident(src_col, src_db_type)
    dt = normalize_dialect(src_db_type)
    if target_kind == "date":
        if dt == "ORACLE":
            return f"TO_DATE(TRIM({q}), 'YYYY-MM-DD')"
        return f"CAST(NULLIF(TRIM({q}), '') AS DATE)"
    if target_kind == "timestamp":
        if dt == "ORACLE":
            return f"TO_TIMESTAMP(TRIM({q}), 'YYYY-MM-DD HH24:MI:SS')"
        return f"CAST(NULLIF(TRIM({q}), '') AS TIMESTAMP)"
    if target_kind == "decimal":
        return f"CAST(NULLIF(TRIM({q}), '') AS DECIMAL(38,10))"
    if target_kind in _INT_WIDTH:
        return f"CAST(NULLIF(TRIM({q}), '') AS BIGINT)"
    if target_kind == "bool":
        return f"CASE WHEN LOWER(TRIM(CAST({q} AS VARCHAR(16)))) IN ('1','true','t','y','yes') THEN TRUE ELSE FALSE END"
    if target_kind in ("varchar", "text"):
        return f"TRIM({q})"
    _ = target_type
    return ""


def diagnose_existing_target_column(
    src_type: str,
    tgt_type: str,
    src_db_type: str,
    tgt_db_type: str,
    *,
    src_col: str = "",
) -> Dict[str, Any]:
    """针对「已存在异构目标表」逐列比对源类型与目标真实类型，识别截断、精度、金融红线与可兼容值转换.

    严守原则：
    - 绝不建议或执行静默截断/静默丢精度；
    - 对无损跨库值差异（0/1 <-> BOOLEAN、日期时间格式）标记 protocol_coercion；
    - 对需显式转换的差异提供一键套用的 recommended_expr（由用户决定是否开启下推）。
    """
    s_can = to_canonical_type(src_type)
    t_can = to_canonical_type(tgt_type)
    s_kind = s_can["kind"]
    t_kind = t_can["kind"]
    tgt_dt = normalize_dialect(tgt_db_type)
    src_dt = normalize_dialect(src_db_type)
    is_fin_dec = s_kind == "decimal"

    diag_level = "lossless"
    diag_note = "与目标真实类型兼容"
    suggested_expr = ""
    coercion = ""

    # 1. 金融高精度小数 -> 浮点目标列（硬性人工确认告警）
    if s_kind == "decimal" and t_kind == "float64":
        return {
            "canonical_kind": s_kind,
            "target_type": tgt_type,
            "diag_level": "manual_confirm",
            "diag_note": f"金融精度预警：源列 {src_type} 对应已存在浮点目标列 {tgt_type}，存在精度失真风险",
            "is_financial_decimal": True,
            "is_financial_downgrade": True,
            "suggested_expr": "",
            "coercion": "",
        }

    # 2. 同为高精度小数：核验整数位与小数位包络
    if s_kind == "decimal" and t_kind == "decimal":
        sp = int(s_can.get("precision") or 18)
        ss = int(s_can.get("scale") or 0)
        tp = int(t_can.get("precision") or 18)
        ts = int(t_can.get("scale") or 0)
        s_int = sp - ss
        t_int = tp - ts
        if t_int < s_int or ts < ss:
            diag_level = "manual_confirm"
            diag_note = f"小数精度/位宽缩窄：源 {src_type} → 目标 {tgt_type}（严禁静默舍入，超界将报错）"
            if ts < ss and src_col:
                suggested_expr = f"ROUND({quote_ident(src_col, src_dt)}, {ts})"
        else:
            diag_level = "lossless"
            diag_note = "金融高精度小数完全兼容目标精度"
    # 3. 整型互转：检查位宽缩窄
    elif s_kind in _INT_WIDTH and t_kind in _INT_WIDTH:
        sw = _INT_WIDTH[s_kind]
        tw = _INT_WIDTH[t_kind]
        if tw < sw or (s_can.get("unsigned") and not t_can.get("unsigned") and tw <= sw):
            diag_level = "semantic_warn"
            diag_note = f"目标整型位宽 ({tgt_type}) 小于源列 ({src_type})，大值可能溢出"
    # 4. 整型 -> 小数
    elif s_kind in _INT_WIDTH and t_kind == "decimal":
        req_digits = {8: 3, 16: 5, 32: 10, 64: 19}[_INT_WIDTH[s_kind]]
        t_int = int(t_can.get("precision") or 18) - int(t_can.get("scale") or 0)
        if t_int < req_digits:
            diag_level = "semantic_warn"
            diag_note = f"目标整数位 ({t_int}) 可能小于源整型 ({src_type})"
    # 5. 小数 -> 整型
    elif s_kind == "decimal" and t_kind in _INT_WIDTH:
        ss = int(s_can.get("scale") or 0)
        if ss > 0:
            diag_level = "manual_confirm"
            diag_note = f"源小数列 ({src_type}) 写入整型目标 ({tgt_type})，小数部分无法保留"
        else:
            diag_level = "precision_adjust"
            diag_note = f"零小数位数值 ({src_type}) 写入整型 ({tgt_type})"
    # 6. 字符/文本之间：严检长度缩窄（绝不静默截断）
    elif s_kind in _STRING_KINDS and t_kind in _STRING_KINDS:
        if t_kind == "text" or tgt_dt == "SQLITE":
            if s_kind == "char" and src_col:
                diag_level = "precision_adjust"
                diag_note = "定长 CHAR 写入变长文本，可选 TRIM 去除尾部空格"
                suggested_expr = f"TRIM({quote_ident(src_col, src_dt)})"
        elif s_kind == "text" and t_kind in ("char", "varchar"):
            t_len = int(t_can.get("length") or 255)
            diag_level = "manual_confirm"
            diag_note = f"大文本 ({src_type}) 写入定宽 ({tgt_type})，超过 {t_len} 字符将报错（严禁静默截断）"
        else:
            s_len = int(s_can.get("length") or 255)
            t_len = int(t_can.get("length") or 255)
            if t_len < s_len:
                diag_level = "semantic_warn"
                diag_note = f"目标长度 ({t_len}) 小于源长度 ({s_len})，超长将报错（严禁静默截断）"
                if s_kind == "char" and src_col:
                    suggested_expr = f"TRIM({quote_ident(src_col, src_dt)})"
            elif s_kind == "char" and t_kind == "varchar" and src_col:
                diag_level = "precision_adjust"
                diag_note = "定长 CHAR → VARCHAR，可按需一键启用 TRIM 去尾部空格"
                suggested_expr = f"TRIM({quote_ident(src_col, src_dt)})"
    # 7. 布尔 <-> 数值（协议级无损值兼容）
    elif s_kind in _INT_WIDTH and t_kind == "bool":
        diag_level = "precision_adjust"
        diag_note = f"跨库 0/1 → BOOLEAN（内置通道自动值兼容，也可显式下推转换）"
        coercion = "to_bool"
        suggested_expr = _suggest_source_cast_expr(src_col, "bool", tgt_type, src_db_type)
    elif s_kind == "bool" and t_kind in _INT_WIDTH:
        diag_level = "precision_adjust"
        diag_note = f"跨库 BOOLEAN → {tgt_type}（自动兼容为 0/1）"
        coercion = "bool_to_int"
        if src_col:
            suggested_expr = f"CASE WHEN {quote_ident(src_col, src_dt)} THEN 1 ELSE 0 END"
    # 8. 字符 -> 日期/时间戳
    elif s_kind in _STRING_KINDS and t_kind in ("date", "timestamp"):
        diag_level = "semantic_warn"
        diag_note = f"文本列 ({src_type}) 写入 {tgt_type}，建议确认日期格式一致或启用显式 CAST"
        suggested_expr = _suggest_source_cast_expr(src_col, t_kind, tgt_type, src_db_type)
    # 9. 日期/时间戳 -> 字符
    elif s_kind in ("date", "timestamp") and t_kind in _STRING_KINDS:
        min_len = 10 if s_kind == "date" else 19
        t_len = int(t_can.get("length") or 255) if t_kind != "text" else 9999
        coercion = "date_iso" if s_kind == "date" else "timestamp_iso"
        if tgt_dt != "SQLITE" and t_len < min_len:
            diag_level = "semantic_warn"
            diag_note = f"目标字符长度 ({t_len}) 小于标准 ISO 日期时间长度 ({min_len})"
        else:
            diag_level = "precision_adjust"
            diag_note = f"日期/时间 ({src_type}) 自动按 ISO 标准文本写入 {tgt_type}"
    # 10. 日期 <-> 时间戳
    elif s_kind == "timestamp" and t_kind == "date":
        diag_level = "semantic_warn"
        diag_note = "时间戳写入 DATE 目标列，时分秒部分将被丢弃"
        coercion = "date_iso"
        if src_col:
            suggested_expr = f"CAST({quote_ident(src_col, src_dt)} AS DATE)"
    elif s_kind == "date" and t_kind == "timestamp":
        diag_level = "lossless"
        diag_note = "DATE 无损兼容 TIMESTAMP 目标列"
    # 11. 字符 -> 数值/布尔
    elif s_kind in _STRING_KINDS and (t_kind in _INT_WIDTH or t_kind in ("decimal", "float64", "bool")):
        if tgt_dt == "SQLITE" and t_kind == "text":
            diag_level = "lossless"
        else:
            diag_level = "manual_confirm"
            diag_note = f"文本列 ({src_type}) 写入 {tgt_type}，请确认无空串/非数字脏值或启用显式转换"
            suggested_expr = _suggest_source_cast_expr(src_col, t_kind, tgt_type, src_db_type)
            if t_kind == "bool":
                coercion = "to_bool"
    # 12. 数值/布尔 -> 字符（通常安全，检查长度）
    elif (s_kind in _INT_WIDTH or s_kind in ("decimal", "float64", "bool")) and t_kind in _STRING_KINDS:
        diag_level = "precision_adjust"
        diag_note = f"数值/布尔 ({src_type}) 转文本写入 {tgt_type}"
    # 13. 二进制 <-> 非二进制
    elif (s_kind == "binary") != (t_kind == "binary"):
        diag_level = "manual_confirm"
        diag_note = f"二进制与非二进制类型不兼容 ({src_type} → {tgt_type})"
    # 14. 任意未知类型
    elif s_kind == "unknown" or t_kind == "unknown":
        if str(src_type).strip().lower() != str(tgt_type).strip().lower():
            diag_level = "semantic_warn"
            diag_note = f"自定义/方言特有类型 ({src_type} → {tgt_type})，请核对目标兼容性"

    return {
        "canonical_kind": s_kind,
        "target_type": tgt_type,
        "diag_level": diag_level,
        "diag_note": diag_note,
        "is_financial_decimal": is_fin_dec,
        "is_financial_downgrade": False,
        "suggested_expr": suggested_expr,
        "coercion": coercion,
    }


def build_create_table_ddl(
    schema_name: str,
    table_name: str,
    columns: Sequence[Dict[str, Any]],
    target_db_type: str,
    *,
    primary_keys: Optional[Sequence[str]] = None,
    distribute_keys: Optional[Sequence[str]] = None,
    enforce_financial_guard: bool = True,
) -> str:
    """根据映射后的列清单生成目标方言 CREATE TABLE DDL."""
    dt = normalize_dialect(target_db_type)
    fq = qualify_table(schema_name, table_name, dt)
    col_defs: List[str] = []
    valid_col_lookup: Dict[str, str] = {}

    for col in columns:
        if not col.get("keep", True):
            continue
        cname = str(col.get("target_column") or col.get("column_name") or "").strip()
        ctype = str(col.get("target_type") or col.get("data_type") or "TEXT").strip()
        if not cname:
            continue
        src_t = str(col.get("source_type") or col.get("data_type") or "")
        if src_t and enforce_financial_guard:
            validate_no_financial_downgrade(src_t, ctype)
        valid_col_lookup[cname.lower()] = cname
        nn = " NOT NULL" if (col.get("is_not_null") and dt != "INCEPTOR") else ""
        col_defs.append(f"    {quote_ident(cname, dt)} {ctype}{nn}")

    pks: List[str] = []
    for raw_k in primary_keys or []:
        ck = str(raw_k or "").strip()
        if ck and ck.lower() in valid_col_lookup:
            real_k = valid_col_lookup[ck.lower()]
            if real_k not in pks:
                pks.append(real_k)

    if pks and dt not in ("INCEPTOR", "DORIS", "STARROCKS"):
        pk_expr = ", ".join(quote_ident(k, dt) for k in pks)
        col_defs.append(f"    PRIMARY KEY ({pk_expr})")

    if not col_defs:
        raise ValueError(f"表 {table_name} 至少需要保留 1 个有效字段才能生成建表语句")

    body = ",\n".join(col_defs)
    if dt in ("DWS",):
        dk_raw = [str(k).strip() for k in (distribute_keys or pks[:1]) if str(k).strip()]
        dk = [valid_col_lookup[k.lower()] for k in dk_raw if k.lower() in valid_col_lookup]
        dist = f"\nDISTRIBUTE BY HASH ({', '.join(quote_ident(k, dt) for k in dk)})" if dk else "\nDISTRIBUTE BY ROUNDROBIN"
        return f"CREATE TABLE IF NOT EXISTS {fq} (\n{body}\n){dist}"
    if dt in ("DORIS", "STARROCKS"):
        first_col = next(iter(valid_col_lookup.values()), "")
        keys = pks or ([first_col] if first_col else [])
        k_expr = ", ".join(quote_ident(k, dt) for k in keys if k)
        return (
            f"CREATE TABLE IF NOT EXISTS {fq} (\n{body}\n)\n"
            f"DUPLICATE KEY({k_expr})\n"
            f"DISTRIBUTED BY HASH({k_expr}) BUCKETS AUTO"
        )
    if dt == "ORACLE":
        return f"CREATE TABLE {fq} (\n{body}\n)"
    return f"CREATE TABLE IF NOT EXISTS {fq} (\n{body}\n)"
