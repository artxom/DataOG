"""Data.O.G 跨数据库分区表与数据分布方言解析与安全 SQL 构造引擎 (partition_dialects.py).

覆盖系统全部数据源与主流子引擎：
- 华为云 GaussDB(DWS)（pg_partition + pgxc_class + table_distribution / xc_node_id）
- PostgreSQL 10+ / openGauss / KingbaseES（pg_partitioned_table + 递归 pg_inherits + tableoid / pg_partition 回退）
- 星环 Transwarp Inceptor / Hive / Holodesk / Stargate（DESCRIBE FORMATTED + SHOW CREATE TABLE + SHOW PARTITIONS 单值/多级/RANGE/LIST）
- MySQL / MariaDB / OceanBase / Doris / StarRocks / TiDB（自动探测子引擎：information_schema.PARTITIONS / SHOW PARTITIONS / SHOW TABLETS / TIKV_REGION_STATUS）
- Oracle / 达梦 DM8（ALL_PART_TABLES + ALL_TAB_PARTITIONS + ALL_PART_KEY_COLUMNS + ALL_TAB_SUBPARTITIONS + USER_SEGMENTS，规避 LONG 陷阱）
- IBM Db2（SYSCAT.DATAPARTITIONS + SYSCAT.DATAPARTITIONEXPRESSION + SYSCAT.COLUMNS PARTKEYSEQ + ADMINTABINFO）
- 南大通用 GBase 8a / 8s（information_schema.PARTITIONS + DISTRIBUTED BY / sysfragments 回退）
- SQLite 3（无原生分区，提供单表画像与字段分布倾斜试算）
- 自定义 JDBC（自动嗅探 ClickHouse / SQL Server / 上述各大主流数据库，未知引擎平滑降级）
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import unquote as _url_unquote

from core.platform.dialects import (
    BACKTICK_DIALECTS,
    clean_identifier_input,
    find_matching_paren,
    quote_dialect_ident,
    quote_literal_str,
    validate_identifier,
)
from modules.data_explorer.data_editor_sql import validate_safe_sql_fragment
from modules.data_explorer.partition_metrics import parse_human_size_to_bytes, safe_nonneg_int

_HIVE_DEFAULT_PARTITION = "__HIVE_DEFAULT_PARTITION__"

_STRATEGY_LABELS: Dict[str, str] = {
    "RANGE": "RANGE 范围分区",
    "RANGE COLUMNS": "RANGE COLUMNS 范围分区",
    "INTERVAL": "INTERVAL 自动间隔分区",
    "LIST": "LIST 列表分区",
    "LIST COLUMNS": "LIST COLUMNS 列表分区",
    "HASH": "HASH 哈希分区",
    "LINEAR HASH": "LINEAR HASH 线性哈希",
    "KEY": "KEY 键值分区",
    "LINEAR KEY": "LINEAR KEY 线性键值",
    "VALUE": "VALUE 单值分区",
    "SINGLE_VALUE": "Hive/Inceptor 单值分区",
    "MULTI_LEVEL": "Hive/Inceptor 多级分区",
    "SYSTEM": "SYSTEM 系统分区",
    "REFERENCE": "REFERENCE 引用分区",
    "INHERITANCE": "INHERITANCE 继承分区",
    "EXPRESSION": "EXPRESSION 表达式分区",
    "ROUNDROBIN": "ROUNDROBIN 轮询分片",
    "CUSTOM": "自定义分区",
    "NONE": "未分区",
}

_DWS_PART_STRATEGY_MAP: Dict[str, str] = {
    "r": "RANGE",
    "i": "INTERVAL",
    "v": "VALUE",
    "l": "LIST",
    "h": "HASH",
    "n": "NONE",
}

_PG_PART_STRATEGY_MAP: Dict[str, str] = {
    "r": "RANGE",
    "l": "LIST",
    "h": "HASH",
}

_DWS_LOCATOR_MAP: Dict[str, str] = {
    "H": "HASH",
    "R": "REPLICATION",
    "N": "ROUNDROBIN",
    "M": "MODULO",
    "L": "LIST",
    "G": "RANGE",
}


def normalize_partition_strategy(raw: str) -> Tuple[str, str]:
    """返回 `(canonical_code, display_label)`."""
    s = re.sub(r"\s+", " ", str(raw or "").strip()).upper()
    if not s or s in ("NONE", "N", "NO", "NULL"):
        return "NONE", _STRATEGY_LABELS["NONE"]
    if s in ("R",):
        s = "RANGE"
    elif s in ("L",):
        s = "LIST"
    elif s in ("H",):
        s = "HASH"
    elif s in ("I",):
        s = "INTERVAL"
    elif s in ("V",):
        s = "VALUE"
    label = _STRATEGY_LABELS.get(s, f"{s} 分区")
    return s, label


def format_dws_locator_type(code: str) -> str:
    return _DWS_LOCATOR_MAP.get(str(code or "").strip().upper(), str(code or "").strip().upper() or "UNKNOWN")


def detect_engine_flavor(
    db_type: str,
    *,
    version_text: str = "",
    version_comment: str = "",
    jdbc_url: str = "",
    driver_class: str = "",
    product_name: str = "",
) -> Dict[str, str]:
    """结合连接档案与服务端版本/JDBC 特征识别精确数据库引擎与家族."""
    dt = (db_type or "").strip().upper()
    combined = " ".join(
        x for x in (version_text, version_comment, product_name, jdbc_url, driver_class) if x
    ).lower()
    ver_short = _extract_short_version(version_text or product_name)

    if dt == "DWS" or "gaussdb(dws)" in combined or "dws" in (product_name or "").lower():
        return {
            "engine": "DWS",
            "family": "DWS",
            "label": "华为云 GaussDB(DWS)",
            "version_short": ver_short,
        }

    if dt == "INCEPTOR":
        if "stargate" in combined:
            lbl = "星环 Inceptor · Stargate"
        elif "holodesk" in combined:
            lbl = "星环 Inceptor · Holodesk"
        else:
            lbl = "星环 Inceptor / Hive"
        return {
            "engine": "INCEPTOR",
            "family": "INCEPTOR",
            "label": lbl,
            "version_short": ver_short,
        }

    if dt == "SQLITE":
        return {
            "engine": "SQLITE",
            "family": "SQLITE",
            "label": "SQLite 3",
            "version_short": ver_short,
        }

    if dt == "ORACLE":
        return {
            "engine": "ORACLE",
            "family": "ORACLE",
            "label": "Oracle Database",
            "version_short": ver_short,
        }

    if dt == "DM8":
        return {
            "engine": "DM8",
            "family": "DM8",
            "label": "达梦 DM8",
            "version_short": ver_short,
        }

    if dt == "DB2":
        return {
            "engine": "DB2",
            "family": "DB2",
            "label": "IBM Db2",
            "version_short": ver_short,
        }

    if dt == "KINGBASE":
        return {
            "engine": "KINGBASE",
            "family": "PGSQL",
            "label": "人大金仓 KingbaseES",
            "version_short": ver_short,
        }

    if dt == "GBASE":
        if "8s" in combined or "informix" in combined or "gbasedbt" in combined:
            return {
                "engine": "GBASE8S",
                "family": "GBASE8S",
                "label": "南大通用 GBase 8s",
                "version_short": ver_short,
            }
        return {
            "engine": "GBASE8A",
            "family": "GBASE8A",
            "label": "南大通用 GBase 8a MPP",
            "version_short": ver_short,
        }

    if dt in ("PGSQL", "POSTGRES", "POSTGRESQL"):
        if "opengauss" in combined or "mogdb" in combined or "vastbase" in combined:
            return {
                "engine": "OPENGAUSS",
                "family": "PGSQL",
                "label": "openGauss",
                "version_short": ver_short,
            }
        if "kingbase" in combined:
            return {
                "engine": "KINGBASE",
                "family": "PGSQL",
                "label": "人大金仓 KingbaseES",
                "version_short": ver_short,
            }
        return {
            "engine": "PGSQL",
            "family": "PGSQL",
            "label": "PostgreSQL",
            "version_short": ver_short,
        }

    if dt in ("MYSQL", "MARIADB", "OCEANBASE", "DORIS", "STARROCKS", "TIDB"):
        if dt == "STARROCKS" or "starrocks" in combined:
            return {
                "engine": "STARROCKS",
                "family": "DORIS_FAMILY",
                "label": "StarRocks",
                "version_short": ver_short,
            }
        if dt == "DORIS" or "doris" in combined or "selectdb" in combined:
            return {
                "engine": "DORIS",
                "family": "DORIS_FAMILY",
                "label": "Apache Doris",
                "version_short": ver_short,
            }
        if dt == "OCEANBASE" or "oceanbase" in combined:
            return {
                "engine": "OCEANBASE",
                "family": "MYSQL_FAMILY",
                "label": "OceanBase (MySQL)",
                "version_short": ver_short,
            }
        if dt == "TIDB" or "tidb" in combined:
            return {
                "engine": "TIDB",
                "family": "MYSQL_FAMILY",
                "label": "TiDB",
                "version_short": ver_short,
            }
        if dt == "MARIADB" or "mariadb" in combined:
            return {
                "engine": "MARIADB",
                "family": "MYSQL_FAMILY",
                "label": "MariaDB",
                "version_short": ver_short,
            }
        return {
            "engine": "MYSQL",
            "family": "MYSQL_FAMILY",
            "label": "MySQL",
            "version_short": ver_short,
        }

    # CUSTOM_JDBC 嗅探
    if "oracle" in combined or "ojdbc" in combined:
        return {"engine": "ORACLE", "family": "ORACLE", "label": "Oracle (JDBC)", "version_short": ver_short}
    if "dm.jdbc" in combined or "dameng" in combined or "jdbc:dm:" in combined:
        return {"engine": "DM8", "family": "DM8", "label": "达梦 DM8 (JDBC)", "version_short": ver_short}
    if "db2" in combined:
        return {"engine": "DB2", "family": "DB2", "label": "IBM Db2 (JDBC)", "version_short": ver_short}
    if "clickhouse" in combined:
        return {"engine": "CLICKHOUSE", "family": "CLICKHOUSE", "label": "ClickHouse (JDBC)", "version_short": ver_short}
    if "sqlserver" in combined or "microsoft sql server" in combined or "mssql" in combined:
        return {"engine": "SQLSERVER", "family": "SQLSERVER", "label": "SQL Server (JDBC)", "version_short": ver_short}
    if "starrocks" in combined:
        return {"engine": "STARROCKS", "family": "DORIS_FAMILY", "label": "StarRocks (JDBC)", "version_short": ver_short}
    if "doris" in combined:
        return {"engine": "DORIS", "family": "DORIS_FAMILY", "label": "Apache Doris (JDBC)", "version_short": ver_short}
    if "oceanbase" in combined:
        return {"engine": "OCEANBASE", "family": "MYSQL_FAMILY", "label": "OceanBase (JDBC)", "version_short": ver_short}
    if "tidb" in combined:
        return {"engine": "TIDB", "family": "MYSQL_FAMILY", "label": "TiDB (JDBC)", "version_short": ver_short}
    if "mysql" in combined or "mariadb" in combined:
        return {"engine": "MYSQL", "family": "MYSQL_FAMILY", "label": "MySQL (JDBC)", "version_short": ver_short}
    if "gbase" in combined:
        if "8s" in combined or "informix" in combined:
            return {"engine": "GBASE8S", "family": "GBASE8S", "label": "GBase 8s (JDBC)", "version_short": ver_short}
        return {"engine": "GBASE8A", "family": "GBASE8A", "label": "GBase 8a (JDBC)", "version_short": ver_short}
    if "kingbase" in combined:
        return {"engine": "KINGBASE", "family": "PGSQL", "label": "KingbaseES (JDBC)", "version_short": ver_short}
    if "opengauss" in combined or "gauss" in combined:
        return {"engine": "OPENGAUSS", "family": "PGSQL", "label": "openGauss (JDBC)", "version_short": ver_short}
    if "postgres" in combined:
        return {"engine": "PGSQL", "family": "PGSQL", "label": "PostgreSQL (JDBC)", "version_short": ver_short}

    return {
        "engine": "CUSTOM_JDBC",
        "family": "GENERIC_JDBC",
        "label": product_name.strip() if product_name.strip() else "自定义 JDBC",
        "version_short": ver_short,
    }


def _extract_short_version(raw: str) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    m = re.search(r"(\d+\.\d+(?:\.\d+)?)", txt)
    if m:
        return m.group(1)
    return txt[:28]


def effective_quote_dialect(db_type: str, engine: str = "") -> str:
    eng = (engine or db_type or "DWS").strip().upper()
    if eng in ("MYSQL", "MARIADB", "OCEANBASE", "DORIS", "STARROCKS", "TIDB", "INCEPTOR", "GBASE8A", "CLICKHOUSE"):
        return "MYSQL"
    if eng == "SQLSERVER":
        return "SQLSERVER"
    return (db_type or "DWS").strip().upper()


def quote_ident_for_engine(ident: str, db_type: str, engine: str = "") -> str:
    validated = validate_identifier(ident)
    qd = effective_quote_dialect(db_type, engine)
    if qd == "SQLSERVER":
        return "[" + validated.replace("]", "]]") + "]"
    return quote_dialect_ident(validated, qd)


def qualify_table_ref(schema_name: str, table_name: str, db_type: str, engine: str = "") -> str:
    q_tbl = quote_ident_for_engine(table_name, db_type, engine)
    dt = (db_type or "").strip().upper()
    sch = (schema_name or "").strip()
    if dt == "SQLITE" and (not sch or sch.lower() == "main"):
        return q_tbl
    if sch:
        q_sch = quote_ident_for_engine(sch, db_type, engine)
        return f"{q_sch}.{q_tbl}"
    return q_tbl


def _split_top_level_csv(text: str) -> List[str]:
    parts: List[str] = []
    cur: List[str] = []
    depth = 0
    in_sq = False
    in_dq = False
    for ch in text or "":
        if ch == "'" and not in_dq and (not cur or cur[-1] != "\\"):
            in_sq = not in_sq
        elif ch == '"' and not in_sq and (not cur or cur[-1] != "\\"):
            in_dq = not in_dq
        elif not in_sq and not in_dq:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                seg = "".join(cur).strip()
                if seg:
                    parts.append(seg)
                cur = []
                continue
        cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def extract_key_names_from_expr(expr: str) -> List[str]:
    """从 PARTITION BY / DISTRIBUTED BY 表达式（如 `to_days(biz_date)` 或 `dt, region`）提取字段名列表."""
    raw = str(expr or "").strip()
    if not raw:
        return []
    keys: List[str] = []
    seen = set()
    for seg in _split_top_level_csv(raw):
        cleaned = seg.strip()
        if not cleaned:
            continue
        # 若为单层函数调用，如 TO_DAYS(`dt`) 或 YEAR(create_time)，提取内部首列
        m_fn = re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*\((.+)\)$", cleaned)
        inner = m_fn.group(1).strip() if m_fn else cleaned
        # 去掉字段类型定义（Hive PARTITIONED BY (dt STRING, ...)）或排序修饰
        m_col = re.match(r"^(?:`([^`]+)`|\"([^\"]+)\"|\[([^\]]+)\]|([A-Za-z_][A-Za-z0-9_$]*))", inner)
        if not m_col:
            continue
        name = (m_col.group(1) or m_col.group(2) or m_col.group(3) or m_col.group(4) or "").strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            keys.append(name)
    return keys


# =========================================================================
# 1. MySQL / MariaDB / OceanBase / Doris / StarRocks / TiDB / GBase 8a DDL 解析
# =========================================================================


def parse_mysql_family_ddl(raw_ddl: str) -> Dict[str, Any]:
    """从 MySQL / OceanBase / Doris / StarRocks / TiDB / GBase 8a 的 SHOW CREATE TABLE 提取分区、分布与引擎信息."""
    info: Dict[str, Any] = {
        "partition_strategy": "NONE",
        "partition_expression": "",
        "partition_keys": [],
        "partition_clause": "",
        "subpartition_strategy": "NONE",
        "subpartition_expression": "",
        "subpartition_keys": [],
        "distribute_strategy": "",
        "distribute_clause": "",
        "distribute_keys": [],
        "bucket_count": None,
        "storage_engine": "",
        "properties": {},
    }
    ddl = str(raw_ddl or "").strip()
    if not ddl:
        return info

    m_eng = re.search(r"\bENGINE\s*=\s*([A-Za-z0-9_]+)", ddl, flags=re.IGNORECASE)
    if m_eng:
        info["storage_engine"] = m_eng.group(1)

    # Doris / StarRocks / GBase 8a: DISTRIBUTED BY HASH(`col`) BUCKETS 32 | DISTRIBUTED BY RANDOM BUCKETS AUTO | DISTRIBUTED BY('col')
    m_dist_hash = re.search(
        r"\bDISTRIBUTED\s+BY\s+(HASH|RANDOM)\s*(?:\(([^)]*)\))?(?:\s+BUCKETS\s+(\d+|AUTO))?",
        ddl,
        flags=re.IGNORECASE,
    )
    if m_dist_hash:
        d_mode = m_dist_hash.group(1).upper()
        d_cols_raw = (m_dist_hash.group(2) or "").strip()
        d_buckets = (m_dist_hash.group(3) or "").strip()
        info["distribute_strategy"] = d_mode
        info["distribute_keys"] = extract_key_names_from_expr(d_cols_raw)
        if d_buckets and d_buckets.isdigit():
            info["bucket_count"] = int(d_buckets)
        clause = f"DISTRIBUTED BY {d_mode}"
        if d_cols_raw:
            clause += f"({d_cols_raw})"
        if d_buckets:
            clause += f" BUCKETS {d_buckets}"
        info["distribute_clause"] = clause
    else:
        m_gb = re.search(r"\bDISTRIBUTED\s+BY\s*\(([^)]+)\)", ddl, flags=re.IGNORECASE)
        if m_gb:
            d_cols_raw = m_gb.group(1).strip()
            info["distribute_strategy"] = "HASH"
            info["distribute_keys"] = [
                clean_identifier_input(x) for x in _split_top_level_csv(d_cols_raw) if clean_identifier_input(x)
            ]
            info["distribute_clause"] = f"DISTRIBUTED BY ({d_cols_raw})"
        elif re.search(r"\bREPLICATED\b", ddl, flags=re.IGNORECASE):
            info["distribute_strategy"] = "REPLICATION"
            info["distribute_clause"] = "REPLICATED"

    # PARTITION BY <METHOD> (<expr>)
    m_part = re.search(
        r"\bPARTITION\s+BY\s+(RANGE\s+COLUMNS|LIST\s+COLUMNS|LINEAR\s+HASH|LINEAR\s+KEY|RANGE|LIST|HASH|KEY)\s*\(",
        ddl,
        flags=re.IGNORECASE,
    )
    if m_part:
        strat_code, _ = normalize_partition_strategy(m_part.group(1))
        info["partition_strategy"] = strat_code
        p_open = ddl.find("(", m_part.start())
        p_close = find_matching_paren(ddl, p_open) if p_open != -1 else -1
        if p_close != -1:
            expr = ddl[p_open + 1 : p_close].strip()
            info["partition_expression"] = expr
            info["partition_keys"] = extract_key_names_from_expr(expr)
        info["partition_clause"] = ddl[m_part.start() :].strip().rstrip("*/").strip()

    m_sub = re.search(
        r"\bSUBPARTITION\s+BY\s+(LINEAR\s+HASH|LINEAR\s+KEY|RANGE\s+COLUMNS|LIST\s+COLUMNS|RANGE|LIST|HASH|KEY)\s*\(",
        ddl,
        flags=re.IGNORECASE,
    )
    if m_sub:
        sub_code, _ = normalize_partition_strategy(m_sub.group(1))
        info["subpartition_strategy"] = sub_code
        s_open = ddl.find("(", m_sub.start())
        s_close = find_matching_paren(ddl, s_open) if s_open != -1 else -1
        if s_close != -1:
            sub_expr = ddl[s_open + 1 : s_close].strip()
            info["subpartition_expression"] = sub_expr
            info["subpartition_keys"] = extract_key_names_from_expr(sub_expr)

    # Doris / StarRocks PROPERTIES ("replication_num" = "3", "dynamic_partition.enable" = "true", ...)
    m_props = re.search(r"\bPROPERTIES\s*\(", ddl, flags=re.IGNORECASE)
    if m_props:
        pr_open = ddl.find("(", m_props.start())
        pr_close = find_matching_paren(ddl, pr_open) if pr_open != -1 else -1
        if pr_close != -1:
            block = ddl[pr_open + 1 : pr_close]
            for kv in re.finditer(r'["\']([^"\']+)["\']\s*=\s*["\']([^"\']*)["\']', block):
                k = kv.group(1).strip()
                v = kv.group(2).strip()
                if k in (
                    "replication_num",
                    "replication_allocation",
                    "storage_format",
                    "storage_medium",
                    "dynamic_partition.enable",
                    "dynamic_partition.time_unit",
                    "dynamic_partition.start",
                    "dynamic_partition.end",
                    "compression",
                    "in_memory",
                ):
                    info["properties"][k] = v

    return info


def parse_doris_show_partitions(
    columns: Sequence[str],
    rows: Sequence[Sequence[Any]],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """解析 Apache Doris / StarRocks `SHOW PARTITIONS FROM db.tbl` 结果."""
    col_idx = {str(c or "").strip().lower(): i for i, c in enumerate(columns)}

    def _get(row: Sequence[Any], *names: str) -> Any:
        for nm in names:
            idx = col_idx.get(nm.lower())
            if idx is not None and idx < len(row):
                return row[idx]
        return None

    partitions: List[Dict[str, Any]] = []
    part_key_expr = ""
    dist_key_expr = ""
    buckets_set: List[int] = []

    for ordinal, row in enumerate(rows, start=1):
        p_name = str(_get(row, "PartitionName", "Name") or f"p_{ordinal}").strip()
        rng = str(_get(row, "Range", "List", "PartitionValues") or "").strip()
        if not part_key_expr:
            part_key_expr = str(_get(row, "PartitionKey") or "").strip()
        if not dist_key_expr:
            dist_key_expr = str(_get(row, "DistributionKey") or "").strip()
        b_cnt = safe_nonneg_int(_get(row, "Buckets"))
        if b_cnt:
            buckets_set.append(b_cnt)
        rc = safe_nonneg_int(_get(row, "RowCount"))
        ds_bytes = parse_human_size_to_bytes(_get(row, "DataSize"))
        state = str(_get(row, "State") or "NORMAL").strip()
        medium = str(_get(row, "StorageMedium") or "").strip()
        repl = str(_get(row, "ReplicationNum") or "").strip()
        extra_bits = [x for x in (medium, f"副本 {repl}" if repl else "", f"{b_cnt} 桶" if b_cnt else "") if x]

        partitions.append(
            {
                "ordinal": ordinal,
                "partition_name": p_name,
                "subpartition_name": "",
                "parent_partition": "",
                "level": 1,
                "boundary": rng or "-",
                "row_count": rc if rc is not None else 0,
                "row_count_known": rc is not None,
                "size_bytes": ds_bytes,
                "index_bytes": None,
                "tablespace": " · ".join(extra_bits) if extra_bits else "-",
                "status_extra": state,
                "last_analyzed": str(_get(row, "LastConsistencyCheckTime", "VisibleVersionTime") or "").strip(),
                "bucket_count": b_cnt,
            }
        )

    meta = {
        "partition_keys": extract_key_names_from_expr(part_key_expr),
        "distribute_keys": extract_key_names_from_expr(dist_key_expr),
        "bucket_count": max(buckets_set) if buckets_set else None,
    }
    return partitions, meta


def parse_doris_show_tablets(
    columns: Sequence[str],
    rows: Sequence[Sequence[Any]],
) -> List[Dict[str, Any]]:
    """按 BackendId 聚合 Doris / StarRocks `SHOW TABLETS FROM db.tbl`，生成 BE 节点倾斜分布."""
    col_idx = {str(c or "").strip().lower(): i for i, c in enumerate(columns)}

    def _get(row: Sequence[Any], *names: str) -> Any:
        for nm in names:
            idx = col_idx.get(nm.lower())
            if idx is not None and idx < len(row):
                return row[idx]
        return None

    by_be: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        be_id = str(_get(row, "BackendId", "Backend") or "").strip()
        if not be_id:
            continue
        state = str(_get(row, "State") or "NORMAL").strip().upper()
        if state in ("DROPPED", "CLONE"):
            continue
        sz = parse_human_size_to_bytes(_get(row, "DataSize", "LocalDataSize")) or 0
        rc = safe_nonneg_int(_get(row, "RowCount")) or 0
        entry = by_be.setdefault(
            be_id,
            {
                "node_name": f"BE-{be_id}",
                "node_id": be_id,
                "size_bytes": 0,
                "row_count": 0,
                "tablet_count": 0,
            },
        )
        entry["size_bytes"] += sz
        entry["row_count"] += rc
        entry["tablet_count"] += 1

    out = list(by_be.values())
    out.sort(key=lambda x: (x["size_bytes"], x["row_count"]), reverse=True)
    return out


# =========================================================================
# 2. 星环 Inceptor / Apache Hive 解析器
# =========================================================================


def parse_inceptor_ddl_and_describe(
    raw_ddl: str,
    describe_rows: Sequence[Sequence[Any]],
) -> Dict[str, Any]:
    """解析星环 Inceptor / Hive 的 DESCRIBE FORMATTED 与 SHOW CREATE TABLE 输出."""
    info: Dict[str, Any] = {
        "partition_strategy": "NONE",
        "partition_keys": [],
        "partition_key_types": {},
        "ddl_partition_bounds": {},  # partition_name -> boundary expression
        "partition_clause": "",
        "bucket_count": None,
        "bucket_columns": [],
        "sort_columns": [],
        "storage_format": "",
        "location": "",
        "table_type": "",
        "est_rows": None,
        "total_bytes": None,
        "num_files": None,
        "transactional": "",
        "properties": {},
    }

    section = "COLUMNS"
    range_or_list = ""
    for row in describe_rows or []:
        c0 = str(row[0] if len(row) > 0 and row[0] is not None else "").strip()
        c1 = str(row[1] if len(row) > 1 and row[1] is not None else "").strip()
        c2 = str(row[2] if len(row) > 2 and row[2] is not None else "").strip()
        if c0.startswith("#"):
            low = c0.lower()
            if "range partition" in low:
                section = "RANGE_PARTITION"
                range_or_list = "RANGE"
            elif "list partition" in low:
                section = "LIST_PARTITION"
                range_or_list = "LIST"
            elif low.startswith("# partition information") or ("partition info" in low and "not" not in low):
                section = "PARTITION"
            elif "detailed" in low or "storage" in low or "not partitioned" in low or "table param" in low:
                section = "DETAILED"
            elif "col_name" in low and section not in ("PARTITION", "RANGE_PARTITION", "LIST_PARTITION"):
                section = "COLUMNS"
            elif section in ("PARTITION", "RANGE_PARTITION", "LIST_PARTITION") and "col_name" not in low:
                section = "DETAILED"
            continue

        if section in ("PARTITION", "RANGE_PARTITION", "LIST_PARTITION"):
            if c0 and not c0.startswith("#"):
                if not any(pk.lower() == c0.lower() for pk in info["partition_keys"]):
                    info["partition_keys"].append(c0)
                if c1:
                    info["partition_key_types"][c0] = c1
            continue

        if section == "DETAILED":
            k0 = c0.lower().rstrip(":")
            k1 = c1.lower().rstrip(":")
            if k0 == "location" and c1:
                info["location"] = c1
            elif k0 in ("table type", "type") and c1:
                info["table_type"] = c1
            elif k0 == "num buckets":
                nb = safe_nonneg_int(c1)
                if nb and nb > 0:
                    info["bucket_count"] = nb
            elif k0 == "bucket columns" and c1:
                cleaned_bc = c1.strip("[]() ")
                if cleaned_bc:
                    info["bucket_columns"] = [
                        clean_identifier_input(x) for x in cleaned_bc.split(",") if clean_identifier_input(x)
                    ]
            elif k0 == "sort columns" and c1:
                cleaned_sc = c1.strip("[]() ")
                if cleaned_sc:
                    info["sort_columns"] = [x.strip() for x in cleaned_sc.split(",") if x.strip()]
            elif k0 in ("inputformat", "serde library") and c1 and not info["storage_format"]:
                low_fmt = c1.lower()
                if "holodesk" in low_fmt:
                    info["storage_format"] = "Holodesk"
                elif "orc" in low_fmt:
                    info["storage_format"] = "ORC"
                elif "parquet" in low_fmt:
                    info["storage_format"] = "Parquet"
                elif "stargate" in low_fmt or "hyperbase" in low_fmt:
                    info["storage_format"] = "Hyperbase/Stargate"
                elif "text" in low_fmt:
                    info["storage_format"] = "TextFile"
                else:
                    info["storage_format"] = c1.rsplit(".", 1)[-1]
            # Table Parameters 行格式通常为 ("", "numRows", "12345") 或 ("numRows", "12345", "")
            param_k, param_v = (k1, c2) if (not c0 and c1) else (k0, c1)
            if param_k == "numrows":
                info["est_rows"] = safe_nonneg_int(param_v)
            elif param_k in ("totalsize", "rawdatasize"):
                sz = parse_human_size_to_bytes(param_v)
                if sz is not None and (param_k == "totalsize" or info["total_bytes"] is None):
                    info["total_bytes"] = sz
            elif param_k == "numfiles":
                info["num_files"] = safe_nonneg_int(param_v)
            elif param_k == "transactional" and param_v:
                info["transactional"] = param_v
                info["properties"]["transactional"] = param_v

    ddl = str(raw_ddl or "").strip()
    if ddl:
        m_stored = re.search(r"\bSTORED\s+AS\s+([A-Za-z0-9_]+)", ddl, flags=re.IGNORECASE)
        if m_stored:
            info["storage_format"] = m_stored.group(1).upper()

        m_clust = re.search(
            r"\bCLUSTERED\s+BY\s*\(([^)]+)\)\s*(?:SORTED\s+BY\s*\([^)]+\)\s*)?INTO\s+(\d+)\s+BUCKETS",
            ddl,
            flags=re.IGNORECASE,
        )
        if m_clust:
            if not info["bucket_columns"]:
                info["bucket_columns"] = extract_key_names_from_expr(m_clust.group(1))
            if not info["bucket_count"]:
                info["bucket_count"] = int(m_clust.group(2))

        m_part = re.search(r"\bPARTITIONED\s+BY\s+(?:(RANGE|LIST)\s*)?\(", ddl, flags=re.IGNORECASE)
        if m_part:
            if m_part.group(1):
                range_or_list = m_part.group(1).upper()
            p_open = ddl.find("(", m_part.start())
            p_close = find_matching_paren(ddl, p_open) if p_open != -1 else -1
            if p_close != -1:
                block = ddl[p_open + 1 : p_close]
                if not info["partition_keys"]:
                    info["partition_keys"] = extract_key_names_from_expr(block)
                # 捕获紧随其后的 RANGE / LIST 分区定义块: (PARTITION p1 VALUES LESS THAN (...), ...)
                tail = ddl[p_close + 1 :].lstrip()
                clause_end = p_close + 1
                if tail.startswith("(") and range_or_list in ("RANGE", "LIST"):
                    t_open = ddl.find("(", p_close + 1)
                    t_close = find_matching_paren(ddl, t_open) if t_open != -1 else -1
                    if t_close != -1:
                        clause_end = t_close + 1
                        def_block = ddl[t_open + 1 : t_close]
                        for pm in re.finditer(
                            r"\bPARTITION\s+(?:`([^`]+)`|\"([^\"]+)\"|([A-Za-z0-9_$]+))\s+VALUES\s+(LESS\s+THAN|IN)\s*\(([^)]+)\)",
                            def_block,
                            flags=re.IGNORECASE,
                        ):
                            pn = (pm.group(1) or pm.group(2) or pm.group(3) or "").strip()
                            op = re.sub(r"\s+", " ", pm.group(4).strip().upper())
                            val_expr = pm.group(5).strip()
                            if pn:
                                info["ddl_partition_bounds"][pn] = f"VALUES {op} ({val_expr})"
                info["partition_clause"] = ddl[m_part.start() : clause_end].strip()

    if range_or_list:
        info["partition_strategy"] = range_or_list
    elif len(info["partition_keys"]) >= 2:
        info["partition_strategy"] = "MULTI_LEVEL"
    elif len(info["partition_keys"]) == 1:
        info["partition_strategy"] = "SINGLE_VALUE"

    return info


def parse_inceptor_show_partitions(
    rows: Sequence[Sequence[Any]],
    *,
    strategy: str = "SINGLE_VALUE",
    ddl_bounds: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """解析星环 Inceptor / Hive `SHOW PARTITIONS` 输出（兼容单值、多级、URL转义、默认分区及 RANGE/LIST）."""
    bounds_map = ddl_bounds or {}
    bounds_low = {k.lower(): v for k, v in bounds_map.items()}
    out: List[Dict[str, Any]] = []

    for idx, row in enumerate(rows or [], start=1):
        spec = str(row[0] if row and row[0] is not None else "").strip()
        if not spec:
            continue

        if strategy in ("RANGE", "LIST"):
            # Inceptor Range/List SHOW PARTITIONS 可能输出 `p202601` 或 `p202601 = ('2026-02-01')` 或 `p202601=2026-02-01`
            if "=" in spec and "/" not in spec:
                left, right = spec.split("=", 1)
                p_name = left.strip().strip("`\"")
                bound_expr = bounds_map.get(p_name) or bounds_low.get(p_name.lower()) or right.strip()
            else:
                p_name = spec.strip().strip("`\"")
                bound_expr = bounds_map.get(p_name) or bounds_low.get(p_name.lower()) or spec
            out.append(
                {
                    "ordinal": idx,
                    "partition_name": p_name,
                    "subpartition_name": "",
                    "parent_partition": "",
                    "level": 1,
                    "boundary": bound_expr,
                    "row_count": 0,
                    "row_count_known": False,
                    "size_bytes": None,
                    "index_bytes": None,
                    "tablespace": "-",
                    "kv_pairs": [],
                    "predicate": "",
                }
            )
            continue

        # 标准 Hive/Inceptor 单值/多级分区: dt=2026-01-01/region=east
        segs = spec.split("/")
        kv_pairs: List[Tuple[str, Optional[str]]] = []
        predicates: List[str] = []
        valid_kv = True
        for seg in segs:
            if "=" not in seg:
                valid_kv = False
                break
            pk, pv = seg.split("=", 1)
            pk = pk.strip().strip("`\"")
            pv = pv.strip()
            if len(pv) >= 2 and ((pv[0] == "'" and pv[-1] == "'") or (pv[0] == '"' and pv[-1] == '"')):
                pv = pv[1:-1]
            if pv != _HIVE_DEFAULT_PARTITION and "%" in pv:
                pv = _url_unquote(pv)
            if not pk:
                valid_kv = False
                break
            q_pk = quote_dialect_ident(pk, "INCEPTOR")
            if pv == _HIVE_DEFAULT_PARTITION:
                kv_pairs.append((pk, None))
                predicates.append(f"({q_pk} IS NULL OR CAST({q_pk} AS STRING) = '')")
            else:
                kv_pairs.append((pk, pv))
                predicates.append(f"{q_pk} = {quote_literal_str(pv)}")

        out.append(
            {
                "ordinal": idx,
                "partition_name": spec,
                "subpartition_name": "",
                "parent_partition": segs[0] if len(segs) > 1 else "",
                "level": len(segs) if valid_kv else 1,
                "boundary": ", ".join(
                    f"{k} = {'NULL/DEFAULT' if v is None else repr(v)}" for k, v in kv_pairs
                )
                if valid_kv and kv_pairs
                else spec,
                "row_count": 0,
                "row_count_known": False,
                "size_bytes": None,
                "index_bytes": None,
                "tablespace": "-",
                "kv_pairs": kv_pairs if valid_kv else [],
                "predicate": " AND ".join(predicates) if valid_kv and predicates else "",
            }
        )
    return out


# =========================================================================
# 3. 安全跨方言 SQL 生成器（单分区预览 / 精确重算 / 字段分布倾斜）
# =========================================================================


def build_partition_preview_sql(
    db_type: str,
    engine: str,
    schema_name: str,
    table_name: str,
    part: Dict[str, Any],
    *,
    limit: int = 200,
) -> str:
    """为指定分区构造可直接投入「SQL 查询」执行的分区裁剪预览语句."""
    cap = max(1, min(2000, int(limit or 200)))
    eng = (engine or db_type or "").strip().upper()
    fq = qualify_table_ref(schema_name, table_name, db_type, eng)
    p_name = str(part.get("partition_name") or "").strip()
    sub_name = str(part.get("subpartition_name") or "").strip()
    target_part = sub_name or p_name

    # PostgreSQL / Kingbase 声明式/继承子表可直接查子表（100% 分区裁剪）
    if eng in ("PGSQL", "KINGBASE") and part.get("child_table_name"):
        child_sch = str(part.get("child_schema_name") or schema_name or "public").strip()
        child_tbl = str(part.get("child_table_name") or "").strip()
        child_fq = qualify_table_ref(child_sch, child_tbl, db_type, eng)
        return f"SELECT * FROM {child_fq}\nLIMIT {cap};"

    # Inceptor / Hive 单值/多级分区使用 WHERE 分区键裁剪
    if eng == "INCEPTOR":
        pred = str(part.get("predicate") or "").strip()
        if pred:
            return f"SELECT * FROM {fq}\nWHERE {pred}\nLIMIT {cap};"
        return f"SELECT * FROM {fq}\nLIMIT {cap};"

    # DWS / openGauss 原生 PARTITION (part_name) 语法
    if eng in ("DWS", "OPENGAUSS") and target_part:
        q_p = quote_ident_for_engine(target_part, db_type, eng)
        kw = "SUBPARTITION" if sub_name else "PARTITION"
        return f"SELECT * FROM {fq} {kw} ({q_p})\nLIMIT {cap};"

    # Oracle
    if eng == "ORACLE":
        if target_part:
            q_p = quote_ident_for_engine(target_part, db_type, eng)
            kw = "SUBPARTITION" if sub_name else "PARTITION"
            return f"SELECT * FROM {fq} {kw} ({q_p})\nWHERE ROWNUM <= {cap};"
        return f"SELECT * FROM {fq}\nWHERE ROWNUM <= {cap};"

    # 达梦 DM8
    if eng == "DM8":
        if target_part:
            q_p = quote_ident_for_engine(target_part, db_type, eng)
            kw = "SUBPARTITION" if sub_name else "PARTITION"
            return f"SELECT * FROM {fq} {kw} ({q_p})\nLIMIT {cap};"
        return f"SELECT * FROM {fq}\nLIMIT {cap};"

    # MySQL / MariaDB / OceanBase / TiDB / Doris / StarRocks / GBase 8a
    if eng in ("MYSQL", "MARIADB", "OCEANBASE", "TIDB", "DORIS", "STARROCKS", "GBASE8A"):
        if target_part:
            q_p = quote_ident_for_engine(target_part, db_type, eng)
            return f"SELECT * FROM {fq} PARTITION ({q_p})\nLIMIT {cap};"
        return f"SELECT * FROM {fq}\nLIMIT {cap};"

    # IBM Db2
    if eng == "DB2":
        pred = str(part.get("predicate") or "").strip()
        where_sql = f"\nWHERE {pred}" if pred else ""
        return f"SELECT * FROM {fq}{where_sql}\nFETCH FIRST {cap} ROWS ONLY;"

    # SQL Server
    if eng == "SQLSERVER":
        return f"SELECT TOP {cap} * FROM {fq};"

    return f"SELECT * FROM {fq}\nLIMIT {cap};"


def build_column_distribution_sql(
    db_type: str,
    engine: str,
    schema_name: str,
    table_name: str,
    column_name: str,
    *,
    where_clause: str = "",
    top_n: int = 30,
) -> Tuple[str, str]:
    """构造跨数据库 100% 只读安全的单字段总览与 Top-N 倾斜分布 SQL."""
    eng = (engine or db_type or "").strip().upper()
    fq = qualify_table_ref(schema_name, table_name, db_type, eng)
    q_col = quote_ident_for_engine(column_name, db_type, eng)
    safe_where = validate_safe_sql_fragment(where_clause, "WHERE 过滤条件") if (where_clause or "").strip() else ""
    where_sql = f"\nWHERE {safe_where}" if safe_where else ""
    cap = max(5, min(200, int(top_n or 30)))

    summary_sql = (
        f"SELECT COUNT(*) AS total_rows, "
        f"COUNT({q_col}) AS non_null_rows, "
        f"COUNT(DISTINCT {q_col}) AS distinct_cnt\n"
        f"FROM {fq}{where_sql}"
    )

    if eng == "ORACLE":
        top_sql = (
            f"SELECT * FROM (\n"
            f"  SELECT {q_col} AS bucket_val, COUNT(*) AS row_cnt\n"
            f"  FROM {fq}{where_sql}\n"
            f"  GROUP BY {q_col}\n"
            f"  ORDER BY COUNT(*) DESC\n"
            f") WHERE ROWNUM <= {cap}"
        )
    elif eng == "DB2":
        top_sql = (
            f"SELECT {q_col} AS bucket_val, COUNT(*) AS row_cnt\n"
            f"FROM {fq}{where_sql}\n"
            f"GROUP BY {q_col}\n"
            f"ORDER BY COUNT(*) DESC\n"
            f"FETCH FIRST {cap} ROWS ONLY"
        )
    elif eng == "SQLSERVER":
        top_sql = (
            f"SELECT TOP {cap} {q_col} AS bucket_val, COUNT(*) AS row_cnt\n"
            f"FROM {fq}{where_sql}\n"
            f"GROUP BY {q_col}\n"
            f"ORDER BY COUNT(*) DESC"
        )
    else:
        top_sql = (
            f"SELECT {q_col} AS bucket_val, COUNT(*) AS row_cnt\n"
            f"FROM {fq}{where_sql}\n"
            f"GROUP BY {q_col}\n"
            f"ORDER BY COUNT(*) DESC\n"
            f"LIMIT {cap}"
        )
    return summary_sql, top_sql


def build_exact_partition_count_batches(
    db_type: str,
    engine: str,
    schema_name: str,
    table_name: str,
    partitions: Sequence[Dict[str, Any]],
    *,
    partition_keys: Sequence[str] = (),
    strategy: str = "NONE",
    batch_size: int = 12,
    max_partitions: int = 120,
) -> Dict[str, Any]:
    """为精确行数实测生成安全、高效的跨方言只读查询计划."""
    eng = (engine or db_type or "").strip().upper()
    fq = qualify_table_ref(schema_name, table_name, db_type, eng)

    # 1. PostgreSQL 声明式/继承分区：单条 tableoid 分组统计（零循环，覆盖全部分区）
    if eng in ("PGSQL", "KINGBASE") and any(p.get("child_oid") for p in partitions):
        sql = (
            f"SELECT c.oid, n.nspname, c.relname, t.exact_rows\n"
            f"FROM (\n"
            f"  SELECT tableoid, COUNT(*) AS exact_rows\n"
            f"  FROM {fq}\n"
            f"  GROUP BY tableoid\n"
            f") t\n"
            f"JOIN pg_catalog.pg_class c ON c.oid = t.tableoid\n"
            f"JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
        )
        return {"kind": "pg_tableoid", "queries": [sql], "capped": False}

    # 2. Inceptor / Hive 单值/多级分区：单条 GROUP BY 分区键统计
    if eng == "INCEPTOR" and strategy in ("SINGLE_VALUE", "MULTI_LEVEL") and partition_keys:
        q_keys = [quote_ident_for_engine(k, db_type, eng) for k in partition_keys]
        key_csv = ", ".join(q_keys)
        sql = (
            f"SELECT {key_csv}, COUNT(*) AS exact_rows\n"
            f"FROM {fq}\n"
            f"GROUP BY {key_csv}\n"
            f"ORDER BY exact_rows DESC\n"
            f"LIMIT 2001"
        )
        return {"kind": "inceptor_group_by", "queries": [sql], "key_count": len(q_keys), "capped": False}

    # 3. 支持 PARTITION (p_name) 语法的数据库：按小批次 UNION ALL 精准计数
    if eng in ("DWS", "OPENGAUSS", "MYSQL", "MARIADB", "OCEANBASE", "TIDB", "DORIS", "STARROCKS", "ORACLE", "DM8", "GBASE8A"):
        targets = [p for p in partitions if p.get("partition_name")][:max_partitions]
        capped = len(partitions) > max_partitions
        queries: List[str] = []
        bsize = max(1, min(20, int(batch_size or 12)))
        for start in range(0, len(targets), bsize):
            chunk = targets[start : start + bsize]
            branches: List[str] = []
            for p in chunk:
                p_name = str(p.get("partition_name") or "")
                sub_name = str(p.get("subpartition_name") or "")
                match_key = f"{p_name}::{sub_name}" if sub_name else p_name
                target_nm = sub_name or p_name
                kw = "SUBPARTITION" if (sub_name and eng in ("DWS", "OPENGAUSS", "ORACLE", "DM8")) else "PARTITION"
                q_p = quote_ident_for_engine(target_nm, db_type, eng)
                branches.append(
                    f"SELECT {quote_literal_str(match_key)} AS part_key, COUNT(*) AS exact_rows "
                    f"FROM {fq} {kw} ({q_p})"
                )
            if branches:
                queries.append("\nUNION ALL\n".join(branches))
        return {"kind": "partition_union", "queries": queries, "capped": capped}

    # 4. Inceptor RANGE / LIST 或其他有分区键但无 PARTITION() 语法的数据库：回退按首分区键分组
    if partition_keys:
        q_k = quote_ident_for_engine(partition_keys[0], db_type, eng)
        if eng == "DB2":
            sql = (
                f"SELECT {q_k}, COUNT(*) AS exact_rows FROM {fq} "
                f"GROUP BY {q_k} ORDER BY COUNT(*) DESC FETCH FIRST 200 ROWS ONLY"
            )
        else:
            sql = (
                f"SELECT {q_k}, COUNT(*) AS exact_rows FROM {fq} "
                f"GROUP BY {q_k} ORDER BY COUNT(*) DESC LIMIT 200"
            )
        return {"kind": "key_group_fallback", "queries": [sql], "capped": False}

    return {"kind": "unsupported", "queries": [], "capped": False}


def format_synthesized_partition_ddl(
    *,
    schema_name: str,
    table_name: str,
    engine_label: str,
    definition: Dict[str, Any],
    partitions: Sequence[Dict[str, Any]],
) -> str:
    """当目标库缺乏完整原始 DDL 权限时，根据探查元数据合成清晰可读的分区与分布定义摘要."""
    lines: List[str] = [f"-- [{engine_label}] 分区与分布结构定义摘要 ({schema_name}.{table_name})"]
    strat = str(definition.get("partition_strategy") or "NONE")
    p_keys = definition.get("partition_keys") or []
    p_expr = str(definition.get("partition_expression") or "").strip() or ", ".join(p_keys)
    sub_strat = str(definition.get("subpartition_strategy") or "NONE")
    sub_keys = definition.get("subpartition_keys") or []
    dist_clause = str(definition.get("distribute_clause") or "").strip()

    if dist_clause:
        lines.append(dist_clause)

    if strat and strat != "NONE":
        header = f"PARTITION BY {strat} ({p_expr})" if p_expr else f"PARTITION BY {strat}"
        if sub_strat and sub_strat != "NONE":
            sub_expr = str(definition.get("subpartition_expression") or "").strip() or ", ".join(sub_keys)
            header += f"\nSUBPARTITION BY {sub_strat} ({sub_expr})" if sub_expr else f"\nSUBPARTITION BY {sub_strat}"
        lines.append(header + " (")
        preview_parts = list(partitions[:40])
        for idx, p in enumerate(preview_parts):
            nm = p.get("subpartition_name") or p.get("partition_name") or f"p_{idx + 1}"
            bd = str(p.get("boundary") or "").strip()
            comma = "," if idx < len(preview_parts) - 1 else ""
            if bd and bd != "-":
                lines.append(f"    PARTITION {nm} /* {bd} */{comma}")
            else:
                lines.append(f"    PARTITION {nm}{comma}")
        if len(partitions) > 40:
            lines.append(f"    -- ... 共 {len(partitions)} 个分区（其余 {len(partitions) - 40} 个略）")
        lines.append(");")
    else:
        lines.append("-- 该表当前未定义原生分区")
    return "\n".join(lines)
