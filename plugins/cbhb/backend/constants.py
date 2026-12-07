"""渤海银行元数据登记模板常量、精确表头与默认治理词表 (constants.py)."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

SHEET_NAMES: Tuple[str, ...] = ("目录", "所有字段", "索引", "关系", "主题域")

PG_HEADERS: Dict[str, List[str]] = {
    "目录": [
        "类型",
        "Id\n(Build-In Id)",
        "中文名",
        "名称",
        "Schema",
        "定义\n(Definition)",
        "资产目录",
        "模型设计师",
        "数据存储方式",
        "数据存储期限",
        "数据清理方式",
        "表类型",
        "主副本标识",
        "副本数据来源系统",
        "副本数据来源数据表",
        "是否交易日志表",
        "数据保留策略",
        "交易日志",
    ],
    "所有字段": [
        "Id\n(Build-In Id)",
        "Schema",
        "表中文名\n(Table Logical Name)",
        "表名\n(Table Physical Name)",
        "字段中文名\n(Column Logical Name)",
        "字段名\n(Column Physical Name)",
        "字段英文名\n(Column English Name)",
        "数据类型\n(Data Type)",
        "主键\n(PK)",
        "非空\n(NOT NULL)",
        "唯一\n(UNIQUE)",
        "外键\n(FK)",
        "自增\n(Auto Increment)",
        "默认值\n(Default Value)",
        "定义\n(Definition)",
        "数据标准编码\n(Data Standard Code)",
        "数据标准\n(Data Standard)",
        "数据标准版本\n(Data Standard Version)",
        "枚举代码\n(Standard Code)",
        "代码引用类型",
        "引用内建ID",
        "业务主键",
        "主题",
        "一级分类",
        "二级分类",
        "三级分类",
        "安全等级",
        "交易日志",
        "非空(NOT [NULL])",
    ],
    "索引": [
        "Id\n(Build-In Id)",
        "Schema",
        "表中文名",
        "表名",
        "索引名称",
        "索引类型",
        "索引成员",
        "宏",
        "是否唯一",
        "不产生ddl",
        "类型",
    ],
    "关系": [
        "Id\n(Build-In Id)",
        "关系名称",
        "关系定义",
        "关系说明",
        "关联类型",
        "父表Schema",
        "父表名",
        "父键",
        "父键类型",
        "父键成员",
        "子表Schema",
        "子表名",
        "子键名",
        "子键成员",
        "关系基数",
        "关系类型",
        "子类型",
    ],
    "主题域": ["主题域", "Schema", "中文名", "名称", "类型"],
}

DWS_HEADERS: Dict[str, List[str]] = {
    "目录": [
        "类型",
        "Id\n\n(Build-In Id)",
        "中文名",
        "名称",
        "Schema",
        "定义\n\n(Definition)",
        "资产目录",
        "模型设计师",
        "数据存储方式",
        "数据存储期限",
        "数据清理方式",
        "表类型",
        "主副本标识",
        "副本数据来源系统",
        "副本数据来源数据表",
        "是否交易日志表",
        "数据保留策略",
        "交易日志",
    ],
    "所有字段": [
        "Id\n\n(Build-In Id)",
        "Schema",
        "表中文名\n\n(Table Logical Name)",
        "表名\n\n(Table Physical Name)",
        "字段中文名\n\n(Column Logical Name)",
        "字段名\n\n(Column Physical Name)",
        "字段英文名\n\n(Column English Name)",
        "数据格式\n\n(Data Format)",
        "数据类型\n\n(Data Type)",
        "主键\n\n(PK)",
        "非空\n\n(NOT [NULL])",
        "唯一\n\n(UNIQUE)",
        "外键\n\n(FK)",
        "自增\n\n(Auto Increment)",
        "默认值\n\n(Default Value)",
        "定义\n\n(Definition)",
        "数据标准编码\n\n(Data Standard Code)",
        "数据标准\n\n(Data Standard)",
        "数据标准版本\n\n(Data Standard Version)",
        "枚举代码\n\n(Standard Code)",
        "代码引用类型",
        "引用内建ID",
        "业务主键",
        "主题",
        "一级分类",
        "二级分类",
        "三级分类",
        "安全等级",
    ],
    "索引": [
        "Id\n\n(Build-In Id)",
        "Schema",
        "表中文名",
        "表名",
        "索引名称",
        "索引类型",
        "索引成员",
        "宏",
        "是否唯一",
        "不产生ddl",
        "类型",
    ],
    "关系": [
        "Id\n\n(Build-In Id)",
        "关系名称",
        "关系定义",
        "关系说明",
        "关联类型",
        "父表Schema",
        "父表名",
        "父键",
        "父键类型",
        "父键成员",
        "子表Schema",
        "子表名",
        "子键名",
        "子键成员",
        "关系基数",
        "UML关系类型",
        "关系类型",
        "子类型",
    ],
    "主题域": ["主题域", "Schema", "中文名", "名称", "类型"],
}

DEFAULT_VOCAB: Dict[str, List[str]] = {
    "asset_catalog": [
        "业务支撑-科技系统管理信息-数据字典信息",
        "业务支撑-科技系统管理信息-系统运维信息",
        "业务支撑-科技系统管理信息-运行日志信息",
        "业务支撑-科技系统管理信息-配置信息",
        "业务支撑-统计分析信息-客户经营分析信息",
        "业务支撑-行政信息-信息披露信息",
        "合约协议-投资理财业务信息-理财业务信息",
        "客户-个人客户信息-个人客户信贷信息",
        "客户-个人客户信息-个人客户风险标签信息",
        "客户-客户通用信息-客户司法信息",
        "客户-客户通用信息-客户基本信息",
        "客户-客户通用信息-客户统计汇总信息",
        "机构员工-员工通用信息-员工基本信息",
        "机构员工-机构通用信息-机构基本信息",
        "用户-员工用户信息-员工用户基本信息",
        "用户-员工用户信息-员工用户岗位信息",
        "财务与资债管理-财务信息-财务会计信息",
        "财务与资债管理-资产负债信息-经营指标信息",
        "账户-账户通用信息-冻结信息",
        "账户-贷款账户信息-对公贷款账户信息",
        "风险管理-风险管控信息-风险监测信息",
    ],
    "storage_mode": ["A1", "A2", "A3", "A4", "A5"],
    "retention_period": ["永久", "3年", "30天", "1天"],
    "cleanup_method": ["手工清理", "定期自动删除"],
    "table_type": [
        "业务表",
        "冗余表",
        "技术表-参数配置",
        "技术表-操作记录",
        "技术表-中间表/临时表",
    ],
    "master_replica_flag": ["主本", "副本"],
    "replica_source_system": ["风险领域集市", "员工统一认证平台"],
    "is_trade_log": ["否", "是"],
    "retention_policy": [
        "长期保留历史数据",
        "近30天 及 近3年月末",
        "近 30 天",
        "仅保留跑批当天",
    ],
    "cardinality": ["1:N", "1:1", "N:1", "M:N"],
    "assoc_type": ["NonIdentifying", "Identifying"],
    "security_level": ["1", "2", "3", "4"],
}

VOCAB_LABELS: Dict[str, str] = {
    "asset_catalog": "资产目录（三级分类）",
    "storage_mode": "数据存储方式",
    "retention_period": "数据存储期限",
    "cleanup_method": "数据清理方式",
    "table_type": "表类型",
    "master_replica_flag": "主副本标识",
    "replica_source_system": "副本数据来源系统",
    "is_trade_log": "是否交易日志表",
    "retention_policy": "数据保留策略",
    "cardinality": "外键关系基数",
    "assoc_type": "外键关联类型",
    "security_level": "字段安全等级",
}

GOVERNANCE_FIELDS: Tuple[str, ...] = (
    "table_cn_name",
    "table_definition",
    "asset_catalog",
    "model_designer",
    "storage_mode",
    "retention_period",
    "cleanup_method",
    "table_type",
    "master_replica_flag",
    "replica_source_system",
    "replica_source_table",
    "is_trade_log",
    "retention_policy",
    "trade_log_note",
)

CORE_REQUIRED_GOVERNANCE_FIELDS: Tuple[str, ...] = (
    "asset_catalog",
    "model_designer",
    "storage_mode",
    "retention_period",
    "cleanup_method",
    "table_type",
    "master_replica_flag",
    "is_trade_log",
    "retention_policy",
)

COL_WIDTHS_CATALOG: Dict[int, float] = {
    1: 10.0,
    2: 14.0,
    3: 28.0,
    4: 38.0,
    5: 14.0,
    6: 30.0,
    7: 34.0,
    8: 14.0,
    9: 14.0,
    10: 14.0,
    11: 16.0,
    12: 20.0,
    13: 12.0,
    14: 20.0,
    15: 22.0,
    16: 14.0,
    17: 24.0,
    18: 14.0,
}

COL_WIDTHS_INDEX: Dict[int, float] = {
    1: 14.0,
    2: 14.0,
    3: 28.0,
    4: 36.0,
    5: 38.0,
    6: 16.0,
    7: 42.0,
    8: 22.0,
    9: 12.0,
    10: 12.0,
    11: 10.0,
}


def resolve_template_profile(requested: str, db_type: str = "") -> str:
    """将 AUTO / PG / DWS 解析为具体模板规格 ('PG' 或 'DWS')."""
    req = str(requested or "AUTO").strip().upper()
    if req in ("PG", "PGSQL", "POSTGRES", "POSTGRESQL"):
        return "PG"
    if req in ("DWS", "GAUSSDB", "OPENGAUSS"):
        return "DWS"
    dt = str(db_type or "").strip().upper()
    if dt in ("DWS", "GAUSSDB", "OPENGAUSS"):
        return "DWS"
    return "PG"


def normalize_vocab_value(vocab_key: str, raw: str) -> str:
    """规范化常见空白差异与存储方式定义别名（如 '3 年' -> '3年'、'A5 · 主表装载' -> 'A5'）."""
    val = str(raw or "").strip()
    if not val:
        return ""
    if vocab_key == "retention_period":
        compact = val.replace(" ", "")
        if compact in ("3年", "30天", "1天", "永久"):
            return compact
    elif vocab_key == "storage_mode":
        for code, label in STORAGE_MODE_DEFINITIONS.items():
            if val == label:
                return code
        m = re.match(r"^(A[1-5])(?:\s*[\-·:：/（(].*)?$", val, re.IGNORECASE)
        if m:
            return m.group(1).upper()
    return val


STORAGE_MODE_DEFINITIONS: Dict[str, str] = {
    "A1": "全量切片",
    "A2": "增量切片",
    "A3": "全量拉链",
    "A4": "增量拉链",
    "A5": "主表装载",
}
PERMANENT_RETENTION_STORAGE_MODE = "A5"

_NATIONAL_CHAR_BASES = frozenset(
    {
        "nvarchar2",
        "nvarchar",
        "nchar",
        "national character varying",
        "national char varying",
        "national character",
        "national char",
    }
)


def check_storage_retention_violation(
    storage_mode: str,
    retention_period: str,
    retention_policy: str = "",
) -> str:
    """校验「仅 A5（主表装载）可使用永久保存策略」；合规返回空字符串，违规返回中文原因."""
    period = normalize_vocab_value("retention_period", retention_period)
    policy = str(retention_policy or "").strip()
    if period != "永久" and "永久" not in policy:
        return ""
    mode = normalize_vocab_value("storage_mode", storage_mode)
    if mode != PERMANENT_RETENTION_STORAGE_MODE:
        mode_label = (
            f"{mode}（{STORAGE_MODE_DEFINITIONS[mode]}）"
            if mode in STORAGE_MODE_DEFINITIONS
            else (mode or "未设置")
        )
        return f"仅 A5（主表装载）可使用「永久」保存策略，当前存储方式为 {mode_label}"
    return ""


def format_column_data_type(
    raw_data_type: Any,
    normalized_type: Any = "",
    *,
    template_profile: str = "PG",
) -> str:
    """格式化输出给前端与 Excel 的字段物理类型.

    - DWS 模板保留库内真实物理类型（如 nvarchar2(100)、character(1)、timestamp without time zone）；
    - 所有模板均强制保留国家字符类型（nvarchar2 / nvarchar / nchar），绝不降级为 varchar。
    """
    raw = str(raw_data_type or "").strip()
    norm = str(normalized_type or "").strip()
    raw_clean = ""
    if raw:
        raw_clean = re.sub(r"^pg_catalog\.", "", raw, flags=re.IGNORECASE).strip()
        raw_clean = re.sub(r'^"([^"]+)"', r"\1", raw_clean)
        raw_clean = re.sub(r"\(\s*", "(", raw_clean)
        raw_clean = re.sub(r"\s*,\s*", ",", raw_clean)
        raw_clean = re.sub(r"\s*\)", ")", raw_clean)

    base_low = " ".join(re.sub(r"\([^)]*\)", "", raw_clean).strip().lower().split())
    is_national_char = base_low in _NATIONAL_CHAR_BASES
    profile = "DWS" if str(template_profile or "").upper() == "DWS" else "PG"

    if raw_clean and (profile == "DWS" or is_national_char):
        return raw_clean.lower()
    return norm or raw_clean
