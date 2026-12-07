"""华为云 GaussDB(DWS) 元数据联动核验与保序字段转换引擎.

核心能力：
1. 本地持久化保存华为 DWS 数据库连接配置（含账号密码，重启免重输）
2. 单连接批量高速查询 DWS 系统目录 (pg_class / pg_namespace / pg_attribute / pg_description / getdistributekey)
3. 智能比对 Excel 贯标清单与数据库内当前表结构（支持忽略大小写与跨 Schema 自动定位目标表），识别「已贯标」「待贯标」「部分完成」「缺失」
4. 双模式保序转换引擎：
   - 模式 A (DIRECT_ALTER)：原生 RENAME COLUMN + ALTER COLUMN TYPE USING + COMMENT ON COLUMN，并在事务内校验 pg_attribute.attnum 顺序完全一致
   - 模式 B (TABLE_REBUILD)：针对 DWS 分布列 (DISTRIBUTE BY)、列存表 (ORIENTATION=COLUMN) 或跨类型限制，严格按照原表 attnum 物理顺序创建影子表、转换迁移数据、校验行数并原子切换表名
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import contextlib
import copy
import datetime
import logging
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import psycopg2

from core.platform.dialects import (
    SYSTEM_SCHEMAS,
    analyze_item_changes,
    classify_migration_risk,
    clean_identifier_input,
    clean_sql_type_input,
    format_existing_db_ident,
    format_partition_boundary_val as _format_partition_boundary_val,
    format_reloptions_with_clause,
    item_requires_table_rebuild,
    normalize_dws_type,
    parse_dws_tabledef,
    partition_clause_has_child_defs as _partition_clause_has_child_defs,
    policy_distinguishes_national_char,
    quote_backtick_str,
    quote_ident_str,
    quote_literal_str,
    update_partition_clause_columns,
    validate_identifier,
    validate_sql_type,
)
from core.platform.storage import PlatformStateStore as StateStore

logger = logging.getLogger("dws_migrator")
_ACTIVE_COMMIT_CALLBACK = threading.local()


@contextlib.contextmanager
def bind_commit_callback(cb: Optional[Callable[[Dict[str, Any]], None]]):
    """线程安全地绑定执行提交回调，兼顾历史单测 Mock 方法签名兼容."""
    prev = getattr(_ACTIVE_COMMIT_CALLBACK, "fn", None)
    _ACTIVE_COMMIT_CALLBACK.fn = cb
    try:
        yield
    finally:
        _ACTIVE_COMMIT_CALLBACK.fn = prev


@dataclass
class ColumnMeta:
    ordinal_position: int
    column_name: str
    data_type: str
    is_not_null: bool = False
    column_default: Optional[str] = None
    column_comment: str = ""
    lineage_source: str = ""


@dataclass
class TableMeta:
    schema_name: str
    table_name: str
    exists: bool = True
    table_comment: str = ""
    orientation: str = "ROW"
    with_clause: str = ""
    distribute_clause: str = ""
    distribute_keys: List[str] = field(default_factory=list)
    partition_clause: str = ""
    partition_keys: List[str] = field(default_factory=list)
    columns: List[ColumnMeta] = field(default_factory=list)
    row_count: int = 0
    raw_ddl: str = ""
    object_type: str = "TABLE"
    view_definition: str = ""
    penetrated_base_tables: List[str] = field(default_factory=list)


class DWSMigratorEngine:
    """华为 DWS 数据库连接、元数据批量比对与保序字段转换核心引擎."""

    def __init__(self, store: StateStore) -> None:
        self.store = store
        self._conn_lock = threading.Lock()
        self._preserve_national_char: bool = False
        self._conn_config: Dict[str, Any] = {
            "configured": False,
            "host": "",
            "port": 8000,
            "dbname": "",
            "user": "",
            "password": "",
            "sslmode": "prefer",
        }
        self._catalog_cache: Dict[str, Any] = {
            "current_schema": "public",
            "schemas": [],
            "tables": [],
        }

        # 从本地 SQLite 直接加载已保存的完整连接信息（含全局 ConnectionHub 命名连接档案回填）
        saved_cfg = self.store.get_meta("dws_conn_saved")
        if isinstance(saved_cfg, dict) and saved_cfg.get("host"):
            for k in ("configured", "host", "port", "dbname", "user", "password", "sslmode"):
                if k in saved_cfg:
                    self._conn_config[k] = saved_cfg[k]
            self._conn_config["configured"] = True
        else:
            active_cid = str(self.store.get_meta("migrator_connection_id", "") or "")
            if active_cid and hasattr(self.store, "get_connection_profile"):
                prof = self.store.get_connection_profile(active_cid)
                if prof and prof.host:
                    self._apply_profile_to_conn_config(prof)

        saved_cat = self.store.get_meta("dws_catalog_cache")
        if isinstance(saved_cat, dict):
            self._catalog_cache = saved_cat

    def _apply_profile_to_conn_config(self, prof: Any) -> None:
        with self._conn_lock:
            self._preserve_national_char = policy_distinguishes_national_char(
                getattr(prof, "adaptation_policy", None)
            )
            self._conn_config = {
                "configured": bool(prof.host and prof.dbname and prof.user),
                "host": prof.host,
                "port": int(prof.port or (5432 if prof.db_type == "PGSQL" else 8000)),
                "dbname": prof.dbname,
                "user": prof.user,
                "password": prof.password or "",
                "sslmode": prof.sslmode or "prefer",
            }

    def is_configured(self) -> bool:
        return bool(
            self._conn_config.get("configured")
            and str(self._conn_config.get("host", "")).strip()
            and str(self._conn_config.get("dbname", "")).strip()
            and str(self._conn_config.get("user", "")).strip()
        )

    def get_public_conn_info(self) -> Dict[str, Any]:
        """返回本地保存的完整连接配置（含密码回填）及已探测到的目标库 Schema/表清单."""
        return {
            "configured": self.is_configured(),
            "host": self._conn_config.get("host", ""),
            "port": self._conn_config.get("port", 8000),
            "dbname": self._conn_config.get("dbname", ""),
            "user": self._conn_config.get("user", ""),
            "password": self._conn_config.get("password", ""),
            "sslmode": self._conn_config.get("sslmode", "prefer"),
            "current_schema": self._catalog_cache.get("current_schema", "public"),
            "schemas": self._catalog_cache.get("schemas", []),
            "discovered_table_count": len(self._catalog_cache.get("tables", [])),
            "discovered_tables": self._catalog_cache.get("tables", [])[:300],
        }

    def _open_dws_connection(self):
        if not self.is_configured():
            raise RuntimeError("尚未配置华为 DWS 数据库连接，请先点击顶部「数据库连接设置」")
        cfg = self._conn_config
        conn = psycopg2.connect(
            host=cfg["host"],
            port=int(cfg["port"]),
            dbname=cfg["dbname"],
            user=cfg["user"],
            password=cfg["password"],
            sslmode=cfg.get("sslmode", "prefer"),
            connect_timeout=8,
        )
        try:
            with conn.cursor() as cur:
                cur.execute("SET statement_timeout = 20000;")
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
        return conn

    @staticmethod
    def _rollback_if_needed(conn: Any) -> None:
        """确保只读探查兼容降级报错后不会遗留处于 INERROR 状态的事务."""
        if getattr(conn, "autocommit", False):
            return
        try:
            if hasattr(conn, "rollback"):
                conn.rollback()
        except Exception:
            pass

    def load_tables_from_database(
        self,
        schema_name: str = "",
        table_name: str = "",
        max_tables: int = 30,
    ) -> int:
        """直接从华为 DWS 数据库中读取真实表结构并加载到工作台清单中."""
        with contextlib.closing(self._open_dws_connection()) as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                has_relispartition = False
                try:
                    cur.execute(
                        """
                        SELECT 1
                        FROM pg_catalog.pg_attribute a
                        JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
                        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'pg_catalog'
                          AND c.relname = 'pg_class'
                          AND a.attname = 'relispartition'
                          AND NOT a.attisdropped
                        LIMIT 1;
                        """
                    )
                    has_relispartition = bool(cur.fetchone())
                except Exception:
                    self._rollback_if_needed(conn)

                params: List[Any] = [SYSTEM_SCHEMAS]
                where_clauses = [
                    "n.nspname NOT IN %s",
                    "n.nspname NOT LIKE 'pg_toast%%'",
                    "n.nspname NOT LIKE 'pg_temp%%'",
                    "c.relkind NOT IN ('i', 'I', 'S', 't', 'c')",
                    """NOT EXISTS (
                        SELECT 1
                        FROM pg_catalog.pg_inherits inh
                        JOIN pg_catalog.pg_class p ON p.oid = inh.inhparent
                        WHERE inh.inhrelid = c.oid
                          AND p.relkind IN ('r', 'p', 'f')
                    )""",
                ]
                if has_relispartition:
                    where_clauses.append("NOT COALESCE(c.relispartition, false)")
                if schema_name.strip():
                    where_clauses.append("LOWER(n.nspname) = LOWER(%s)")
                    params.append(schema_name.strip())
                if table_name.strip():
                    where_clauses.append("LOWER(c.relname) = LOWER(%s)")
                    params.append(table_name.strip())

                params.append(int(max_tables))
                sql_tables = f"""
                    SELECT c.oid, n.nspname, c.relname
                    FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    WHERE {' AND '.join(where_clauses)}
                    ORDER BY n.nspname ASC, c.relname ASC
                    LIMIT %s;
                """
                cur.execute(sql_tables, tuple(params))
                tbl_rows = cur.fetchall()
                if not tbl_rows:
                    return 0

                oids = [r[0] for r in tbl_rows]
                tbl_by_oid = {r[0]: (str(r[1]), str(r[2])) for r in tbl_rows}

                cur.execute(
                    """
                    SELECT
                        a.attrelid,
                        a.attnum,
                        a.attname,
                        pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type,
                        COALESCE(pg_catalog.col_description(a.attrelid, a.attnum), '') AS column_comment
                    FROM pg_catalog.pg_attribute a
                    WHERE a.attrelid = ANY(%s)
                      AND a.attnum > 0
                      AND NOT a.attisdropped
                    ORDER BY a.attrelid, a.attnum ASC;
                    """,
                    (oids,),
                )
                col_rows = cur.fetchall()

        items = []
        for r in col_rows:
            oid, _attnum, col_name, col_type, col_comment = r
            s_name, t_name = tbl_by_oid[oid]
            items.append(
                {
                    "row_index": len(items) + 1,
                    "schema_name": s_name,
                    "table_name": t_name,
                    "old_col_name": str(col_name),
                    "old_col_type": str(col_type),
                    "old_col_comment": str(col_comment or ""),
                    "new_col_name": str(col_name),
                    "new_col_type": str(col_type),
                    "new_col_comment": str(col_comment or ""),
                }
            )

        if items:
            target_desc = (
                f"DWS目标库表 [{schema_name + '.' if schema_name else ''}{table_name or '共' + str(len(tbl_rows)) + '张表'}]"
            )
            self.store.replace_all_items(items, target_desc, preserve_history=False)
            self.sync_all_items_with_db()
            logger.info("已从华为 DWS 目标库读取 %d 张表共 %d 个字段结构。", len(tbl_rows), len(items))
        return len(items)

    def inspect_table_metadata(self, schema_name: str, table_name: str) -> TableMeta:
        """获取单张表在 DWS 中的完整字段顺序 (attnum)、类型、注释、存储属性及分布列信息."""
        validate_identifier(schema_name, "模式名")
        validate_identifier(table_name, "表名")

        batch_map = self._fetch_real_tables_metadata_batch([(schema_name, table_name)])
        key = (schema_name.lower(), table_name.lower())
        return batch_map.get(
            key, TableMeta(schema_name=schema_name, table_name=table_name, exists=False)
        )

    def _fetch_real_tables_metadata_batch(
        self, requested_pairs: List[Tuple[str, str]]
    ) -> Dict[Tuple[str, str], TableMeta]:
        """使用单条 DWS 连接一次性批量查询多张表的完整表结构（含大小写不敏感匹配与跨 Schema 自动定位）."""
        result: Dict[Tuple[str, str], TableMeta] = {}
        if not requested_pairs:
            return result

        lower_table_names = list({t.strip().lower() for _, t in requested_pairs if t.strip()})
        if not lower_table_names:
            return result

        with contextlib.closing(self._open_dws_connection()) as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                current_schema = "public"
                try:
                    cur.execute("SELECT COALESCE(current_schema(), 'public');")
                    cs_row = cur.fetchone()
                    if cs_row and cs_row[0]:
                        current_schema = str(cs_row[0])
                except Exception:
                    self._rollback_if_needed(conn)

                # 1. 一次性查出所有同名候选表（忽略大小写）
                cur.execute(
                    """
                    SELECT
                        c.oid,
                        n.nspname AS schema_name,
                        c.relname AS table_name,
                        COALESCE(pg_catalog.obj_description(c.oid, 'pg_class'), '') AS table_comment,
                        COALESCE(pg_catalog.array_to_string(c.reloptions, ', '), '') AS reloptions
                    FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    WHERE LOWER(c.relname) = ANY(%s)
                      AND c.relkind NOT IN ('i', 'I', 'S', 't', 'c')
                      AND n.nspname NOT IN %s
                      AND n.nspname NOT LIKE 'pg_toast%%'
                      AND n.nspname NOT LIKE 'pg_temp%%';
                    """,
                    (lower_table_names, SYSTEM_SCHEMAS),
                )
                candidate_rows = cur.fetchall()

                exact_map: Dict[Tuple[str, str], Any] = {}
                by_table_lower: Dict[str, List[Any]] = {}
                for row in candidate_rows:
                    nsp_l = str(row[1]).lower()
                    rel_l = str(row[2]).lower()
                    exact_map[(nsp_l, rel_l)] = row
                    by_table_lower.setdefault(rel_l, []).append(row)

                login_user_lower = str(self._conn_config.get("user", "")).lower()
                cur_schema_lower = current_schema.lower()

                matched_oid_to_row: Dict[Any, Any] = {}
                pair_to_oid: Dict[Tuple[str, str], Any] = {}

                for req_schema, req_table in requested_pairs:
                    s_l = req_schema.strip().lower()
                    t_l = req_table.strip().lower()
                    chosen_row = exact_map.get((s_l, t_l))

                    if chosen_row is None:
                        # 若按指定的 schema 未找到，自动在数据库实际存在的同名候选表中智能匹配
                        candidates = by_table_lower.get(t_l, [])
                        if len(candidates) == 1:
                            chosen_row = candidates[0]
                        elif len(candidates) > 1:
                            def _schema_priority(r: Any) -> int:
                                cand_s = str(r[1]).lower()
                                if cand_s == cur_schema_lower:
                                    return 0
                                if cand_s == login_user_lower:
                                    return 1
                                if cand_s == "public":
                                    return 2
                                return 3

                            candidates_sorted = sorted(candidates, key=_schema_priority)
                            chosen_row = candidates_sorted[0]

                    if chosen_row is not None:
                        oid = chosen_row[0]
                        matched_oid_to_row[oid] = chosen_row
                        pair_to_oid[(s_l, t_l)] = oid
                    else:
                        result[(s_l, t_l)] = TableMeta(
                            schema_name=req_schema, table_name=req_table, exists=False
                        )

                if not matched_oid_to_row:
                    return result

                matched_oids = list(matched_oid_to_row.keys())

                # 2. 批量查询华为 DWS 分布列 (getdistributekey)
                dist_by_oid: Dict[Any, List[str]] = {}
                try:
                    cur.execute(
                        """
                        SELECT c.oid, pg_catalog.getdistributekey(c.oid)
                        FROM pg_catalog.pg_class c
                        WHERE c.oid = ANY(%s) AND c.relkind = 'r';
                        """,
                        (matched_oids,),
                    )
                    for oid_val, raw_dist in cur.fetchall():
                        if raw_dist:
                            keys = [
                                k.strip().strip('"')
                                for k in str(raw_dist).split(",")
                                if k.strip()
                            ]
                            dist_by_oid[oid_val] = keys
                except Exception:
                    self._rollback_if_needed(conn)

                # 3. 批量查询所有匹配表的字段列表（严格按 attnum 升序）
                cur.execute(
                    """
                    SELECT
                        a.attrelid,
                        a.attnum,
                        a.attname AS column_name,
                        pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type,
                        a.attnotnull AS is_not_null,
                        pg_catalog.pg_get_expr(d.adbin, d.adrelid) AS column_default,
                        COALESCE(pg_catalog.col_description(a.attrelid, a.attnum), '') AS column_comment
                    FROM pg_catalog.pg_attribute a
                    LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
                    WHERE a.attrelid = ANY(%s)
                      AND a.attnum > 0
                      AND NOT a.attisdropped
                    ORDER BY a.attrelid, a.attnum ASC;
                    """,
                    (matched_oids,),
                )
                cols_by_oid: Dict[Any, List[ColumnMeta]] = {oid: [] for oid in matched_oids}
                attnum_col_map: Dict[Tuple[Any, int], Tuple[str, str]] = {}
                for r in cur.fetchall():
                    oid_val = r[0]
                    attnum_val = int(r[1])
                    c_name = str(r[2])
                    c_type = str(r[3])
                    attnum_col_map[(oid_val, attnum_val)] = (c_name, c_type)
                    col_list = cols_by_oid.setdefault(oid_val, [])
                    col_list.append(
                        ColumnMeta(
                            ordinal_position=len(col_list) + 1,
                            column_name=c_name,
                            data_type=c_type,
                            is_not_null=bool(r[4]),
                            column_default=str(r[5]) if r[5] is not None else None,
                            column_comment=str(r[6] or ""),
                        )
                    )

                # 4. 批量查询华为 DWS 完整建表定义 pg_get_tabledef(c.oid) 以继承分区表起始分区与周期定义
                tabledef_by_oid: Dict[Any, str] = {}
                try:
                    cur.execute(
                        """
                        SELECT c.oid, pg_catalog.pg_get_tabledef(c.oid)
                        FROM pg_catalog.pg_class c
                        WHERE c.oid = ANY(%s) AND c.relkind = 'r';
                        """,
                        (matched_oids,),
                    )
                    for oid_val, raw_def in cur.fetchall():
                        if raw_def:
                            tabledef_by_oid[oid_val] = str(raw_def)
                except Exception:
                    self._rollback_if_needed(conn)
                    for oid_val in matched_oids:
                        try:
                            cur.execute(
                                "SELECT pg_catalog.pg_get_tabledef(%s);",
                                (oid_val,),
                            )
                            one_def = cur.fetchone()
                            if one_def and one_def[0]:
                                tabledef_by_oid[oid_val] = str(one_def[0])
                        except Exception:
                            self._rollback_if_needed(conn)

                # 5. 兜底查询 pg_catalog.pg_partition，防止 pg_get_tabledef 不可用或仅输出 period 未输出起始分区边界
                part_catalog_by_oid: Dict[Any, Tuple[str, List[str]]] = {}
                need_part_catalog_oids = [
                    oid_val
                    for oid_val in matched_oids
                    if not _partition_clause_has_child_defs(
                        parse_dws_tabledef(tabledef_by_oid.get(oid_val, "")).get(
                            "partition_clause", ""
                        )
                    )
                ]
                if need_part_catalog_oids:
                    try:
                        cur.execute(
                            """
                            SELECT
                                p.parentid,
                                p.parttype,
                                p.partstrategy,
                                p.relname,
                                CAST(p.partkey AS text) AS partkey_str,
                                COALESCE(pg_catalog.array_to_string(p.interval, ', '), '') AS interval_str,
                                COALESCE(pg_catalog.array_to_string(p.boundaries, ', '), '') AS boundary_str
                            FROM pg_catalog.pg_partition p
                            WHERE p.parentid = ANY(%s)
                              AND p.parttype IN ('r', 'p')
                            ORDER BY p.parentid, p.parttype DESC, p.oid ASC;
                            """,
                            (need_part_catalog_oids,),
                        )
                        part_table_info: Dict[Any, Tuple[str, List[Tuple[str, str]], str]] = {}
                        part_children: Dict[Any, List[Tuple[str, str]]] = {}
                        for p_row in cur.fetchall():
                            p_parent = p_row[0]
                            p_type = str(p_row[1] or "")
                            p_strat = str(p_row[2] or "r").lower()
                            p_relname = str(p_row[3] or "")
                            p_key_str = str(p_row[4] or "").strip()
                            p_interval = str(p_row[5] or "").strip()
                            p_bound = str(p_row[6] or "").strip()
                            if p_type == "r":
                                key_cols: List[Tuple[str, str]] = []
                                for tok in p_key_str.split():
                                    if tok.lstrip("-").isdigit():
                                        col_pair = attnum_col_map.get((p_parent, int(tok)))
                                        if col_pair:
                                            key_cols.append(col_pair)
                                part_table_info[p_parent] = (p_strat, key_cols, p_interval)
                            elif p_type == "p" and p_relname:
                                part_children.setdefault(p_parent, []).append((p_relname, p_bound))

                        for p_parent, (p_strat, key_cols, p_interval) in part_table_info.items():
                            children = part_children.get(p_parent, [])
                            if not key_cols or not children:
                                continue
                            strat_kw = "LIST" if p_strat == "l" else ("HASH" if p_strat == "h" else "RANGE")
                            key_names = [c_name for c_name, _ in key_cols]
                            primary_col_type = key_cols[0][1] if key_cols else ""
                            quoted_pkeys = ", ".join(quote_ident_str(k) for k in key_names)
                            child_defs: List[str] = []
                            for c_relname, c_bound in children:
                                p_name_q = quote_ident_str(c_relname)
                                if strat_kw == "HASH":
                                    child_defs.append(f"PARTITION {p_name_q}")
                                elif strat_kw == "LIST":
                                    vals = ", ".join(
                                        _format_partition_boundary_val(v, primary_col_type)
                                        for v in c_bound.split(",")
                                        if v.strip()
                                    )
                                    child_defs.append(f"PARTITION {p_name_q} VALUES ({vals})")
                                else:
                                    vals = ", ".join(
                                        _format_partition_boundary_val(v, primary_col_type)
                                        for v in c_bound.split(",")
                                        if v.strip()
                                    )
                                    child_defs.append(
                                        f"PARTITION {p_name_q} VALUES LESS THAN ({vals or 'MAXVALUE'})"
                                    )
                            interval_sql = (
                                f" INTERVAL ({quote_literal_str(p_interval.strip(chr(39)))})"
                                if p_interval and p_strat == "i"
                                else ""
                            )
                            reconstructed_clause = (
                                f"PARTITION BY {strat_kw} ({quoted_pkeys}){interval_sql} (\n"
                                + ",\n".join(f"    {cd}" for cd in child_defs)
                                + "\n)"
                            )
                            part_catalog_by_oid[p_parent] = (reconstructed_clause, key_names)
                    except Exception:
                        self._rollback_if_needed(conn)

                meta_by_oid: Dict[Any, TableMeta] = {}
                for oid_val, tbl_row in matched_oid_to_row.items():
                    actual_schema = str(tbl_row[1])
                    actual_table = str(tbl_row[2])
                    table_comment = str(tbl_row[3] or "")
                    reloptions = str(tbl_row[4] or "")
                    parsed_def = parse_dws_tabledef(tabledef_by_oid.get(oid_val, ""))

                    orientation = (
                        "COLUMN"
                        if "orientation=column" in reloptions.lower()
                        or "orientation=column" in parsed_def["with_clause"].lower()
                        else "ROW"
                    )
                    with_clause = (
                        parsed_def["with_clause"]
                        or format_reloptions_with_clause(reloptions)
                    )
                    d_keys = dist_by_oid.get(oid_val) or parsed_def["distribute_keys"] or []
                    distribute_clause = ""
                    if d_keys:
                        quoted = ", ".join(quote_ident_str(k) for k in d_keys)
                        distribute_clause = f"DISTRIBUTE BY HASH({quoted})"
                    elif parsed_def["distribute_clause"]:
                        distribute_clause = parsed_def["distribute_clause"]

                    partition_clause = parsed_def["partition_clause"]
                    partition_keys = list(parsed_def["partition_keys"] or [])
                    if not _partition_clause_has_child_defs(partition_clause) and oid_val in part_catalog_by_oid:
                        partition_clause, cat_pkeys = part_catalog_by_oid[oid_val]
                        if not partition_keys:
                            partition_keys = cat_pkeys

                    meta_by_oid[oid_val] = TableMeta(
                        schema_name=actual_schema,
                        table_name=actual_table,
                        exists=True,
                        table_comment=table_comment,
                        orientation=orientation,
                        with_clause=with_clause,
                        distribute_clause=distribute_clause,
                        distribute_keys=d_keys,
                        partition_clause=partition_clause,
                        partition_keys=partition_keys,
                        columns=cols_by_oid.get(oid_val, []),
                    )

                for pair_key, oid_val in pair_to_oid.items():
                    result[pair_key] = copy.deepcopy(meta_by_oid[oid_val])

        return result

    def sync_all_items_with_db(
        self,
        items_subset: Optional[List[Dict[str, Any]]] = None,
        *,
        dialect: str = "DWS",
    ) -> Dict[str, Any]:
        """将当前导入的清单与华为 DWS 数据库元数据做全量批量实时比对."""
        items = list(items_subset) if items_subset is not None else self.store.list_items()
        if not items:
            return {"summary": self.store.get_summary(), "items": []}

        if not self.is_configured():
            self.store.add_log(
                "INFO",
                "等待连接数据库",
                f"已载入 {len(items)} 条清单记录，请先配置华为 DWS 数据库连接以核验表结构。",
            )
            return {"summary": self.store.get_summary(), "items": items}

        grouped: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for item in items:
            key = (item["schema_name"].strip().lower(), item["table_name"].strip().lower())
            grouped.setdefault(key, []).append(item)

        req_pairs = [
            (grp[0]["schema_name"], grp[0]["table_name"]) for grp in grouped.values()
        ]
        table_meta_map = self._fetch_real_tables_metadata_batch(req_pairs)

        batch_updates: List[Dict[str, Any]] = []
        for pair_key, group_items in grouped.items():
            table_meta = table_meta_map.get(
                pair_key,
                TableMeta(
                    schema_name=group_items[0]["schema_name"],
                    table_name=group_items[0]["table_name"],
                    exists=False,
                ),
            )
            claimed_old_names = {
                clean_identifier_input(x["old_col_name"]).lower()
                for x in group_items
                if clean_identifier_input(x["old_col_name"])
                and x.get("status") != "COMPLETED"
            }
            for item in group_items:
                upd = self._build_single_item_sync_update(
                    item,
                    table_meta,
                    claimed_old_names=claimed_old_names,
                    dialect=dialect,
                )
                batch_updates.append(upd)

        self.store.batch_update_items_sync(batch_updates)
        self.store.add_log(
            "INFO",
            "元数据联动核验",
            f"已完成 {len(items)} 条字段规则（涉及 {len(grouped)} 张表）与华为 DWS 数据库的实时比对。",
        )
        return {
            "summary": self.store.get_summary(),
            "items": self.store.list_items(),
        }

    def _build_single_item_sync_update(
        self,
        item: Dict[str, Any],
        table_meta: TableMeta,
        claimed_old_names: Optional[set[str]] = None,
        *,
        dialect: str = "DWS",
        preserve_national_char: Optional[bool] = None,
    ) -> Dict[str, Any]:
        eff_pnc = (
            self._preserve_national_char
            if preserve_national_char is None
            else bool(preserve_national_char)
        )
        item_id = item["id"]
        if not table_meta.exists:
            avail_schemas = self._catalog_cache.get("schemas", [])
            schema_hint = (
                f"（当前库可用模式: {', '.join(avail_schemas[:8])}）" if avail_schemas else ""
            )
            return {
                "item_id": item_id,
                "status": "MISSING_TABLE",
                "strategy": "DIRECT_ALTER",
                "status_detail": f"数据库中未找到表 {table_meta.schema_name}.{table_meta.table_name} {schema_hint}".strip(),
                "ordinal_position": None,
                "total_columns": 0,
            }

        actual_schema = table_meta.schema_name
        actual_table = table_meta.table_name

        old_name = clean_identifier_input(item["old_col_name"])
        new_name = clean_identifier_input(item["new_col_name"]) or old_name
        new_type = item["new_col_type"].strip() or item["old_col_type"].strip()
        new_comment = item["new_col_comment"].strip()

        col_by_lower: Dict[str, ColumnMeta] = {}
        for c in table_meta.columns:
            col_by_lower.setdefault(clean_identifier_input(c.column_name).lower(), c)
            col_by_lower[c.column_name.lower()] = c

        total_cols = len(table_meta.columns)
        dist_keys_lower = {
            clean_identifier_input(k).lower() for k in table_meta.distribute_keys
        } | {clean_identifier_input(k).lower() for k in table_meta.partition_keys}

        old_col = col_by_lower.get(old_name.lower())
        new_col = col_by_lower.get(new_name.lower())

        matched_col: Optional[ColumnMeta] = None
        if old_name.lower() != new_name.lower():
            if (
                str(item.get("status") or "").upper() == "COMPLETED"
                and new_col is not None
                and new_name.lower() not in (claimed_old_names or set())
            ):
                matched_col = new_col
            elif old_col is not None:
                matched_col = old_col
            elif new_col is not None and new_name.lower() not in (claimed_old_names or set()):
                matched_col = new_col
        else:
            matched_col = old_col or new_col

        if matched_col is None:
            sample_cols = ", ".join(c.column_name for c in table_meta.columns[:6])
            more_hint = "..." if total_cols > 6 else ""
            return {
                "item_id": item_id,
                "schema_name": actual_schema,
                "table_name": actual_table,
                "status": "MISSING_COLUMN",
                "strategy": "DIRECT_ALTER",
                "status_detail": (
                    f"表 {actual_schema}.{actual_table} 共 {total_cols} 列 ({sample_cols}{more_hint})，"
                    f"未找到原字段 [{old_name}] 或新字段 [{new_name}]"
                ),
                "ordinal_position": None,
                "total_columns": total_cols,
                "table_orientation": table_meta.orientation,
            }

        is_dist = clean_identifier_input(matched_col.column_name).lower() in dist_keys_lower
        effective_new_type = new_type or matched_col.data_type
        type_matches_new = normalize_dws_type(
            matched_col.data_type, preserve_national_char=eff_pnc
        ) == normalize_dws_type(
            effective_new_type, preserve_national_char=eff_pnc
        )
        comment_matches_new = (
            True if new_comment == "" else (matched_col.column_comment == new_comment)
        )
        # 确保库内字段名不仅是同名，且本身不包含多余引号包裹 (matched_col.column_name == clean_identifier_input(...))
        name_matches_new = (
            matched_col.column_name.lower() == new_name.lower()
            and matched_col.column_name == clean_identifier_input(matched_col.column_name)
        )

        item_with_actual_tbl = dict(item)
        item_with_actual_tbl["schema_name"] = actual_schema
        item_with_actual_tbl["table_name"] = actual_table
        item_with_actual_tbl["is_distribute_key"] = is_dist
        item_with_actual_tbl["table_orientation"] = table_meta.orientation
        # 先按当前实库现状判定策略（不继承旧滞后 strategy）
        item_with_actual_tbl["strategy"] = "DIRECT_ALTER"
        needs_rebuild = item_requires_table_rebuild(
            item_with_actual_tbl,
            matched_col=matched_col,
            table_meta=table_meta,
            preserve_national_char=eff_pnc,
        )
        eff_strategy = "TABLE_REBUILD" if needs_rebuild else "DIRECT_ALTER"

        sql_preview = self.build_direct_alter_sql_preview(
            item=item_with_actual_tbl,
            matched_col=matched_col,
            table_meta=table_meta,
            dialect=dialect,
            preserve_national_char=eff_pnc,
        )

        if name_matches_new and type_matches_new and comment_matches_new:
            return {
                "item_id": item_id,
                "schema_name": actual_schema,
                "table_name": actual_table,
                "status": "COMPLETED",
                "strategy": "DIRECT_ALTER",
                "status_detail": (
                    f"已贯标完成（固定在第 {matched_col.ordinal_position}/{total_cols} 列，顺序一致）"
                ),
                "ordinal_position": matched_col.ordinal_position,
                "total_columns": total_cols,
                "db_current_col_name": matched_col.column_name,
                "db_current_type": matched_col.data_type,
                "db_current_comment": matched_col.column_comment,
                "is_distribute_key": is_dist,
                "table_orientation": table_meta.orientation,
                "generated_sql": sql_preview,
                "clear_error": True,
            }

        prev_status = item.get("status")
        prev_error = item.get("error_message", "")

        if name_matches_new and (not type_matches_new or not comment_matches_new):
            diffs = []
            if not type_matches_new:
                diffs.append(f"当前类型 [{matched_col.data_type}] -> 目标 [{effective_new_type}]")
            if not comment_matches_new:
                diffs.append(
                    f"当前注释 [{matched_col.column_comment or '空'}] -> 目标 [{new_comment}]"
                )
            rebuild_hint = (
                "（注意：该列需采用原序重建表）" if needs_rebuild else ""
            )
            detail_msg = (
                f"字段名已是 [{matched_col.column_name}]，待更新: "
                + "；".join(diffs)
                + rebuild_hint
            )
            new_status = "FAILED" if (prev_status == "FAILED" and prev_error) else "PARTIAL"
        else:
            dist_hint = (
                "（注意：该列为分布列，直接修改类型受限，建议使用原序重建表）"
                if needs_rebuild
                else ""
            )
            detail_msg = (
                f"待贯标：位于表内第 {matched_col.ordinal_position}/{total_cols} 列{dist_hint}"
            )
            new_status = "FAILED" if (prev_status == "FAILED" and prev_error) else "PENDING"

        return {
            "item_id": item_id,
            "schema_name": actual_schema,
            "table_name": actual_table,
            "status": new_status,
            "strategy": eff_strategy,
            "status_detail": detail_msg,
            "ordinal_position": matched_col.ordinal_position,
            "total_columns": total_cols,
            "db_current_col_name": matched_col.column_name,
            "db_current_type": matched_col.data_type,
            "db_current_comment": matched_col.column_comment,
            "is_distribute_key": is_dist,
            "table_orientation": table_meta.orientation,
            "generated_sql": sql_preview,
            "clear_error": False,
        }

    def build_direct_alter_sql_preview(
        self,
        item: Dict[str, Any],
        matched_col: Optional[ColumnMeta] = None,
        table_meta: Optional[TableMeta] = None,
        dialect: str = "DWS",
        preserve_national_char: Optional[bool] = None,
    ) -> str:
        """生成保证字段顺序不变、按真实变更项与目标方言精准裁剪的原生 DDL 预览语句."""
        eff_pnc = (
            self._preserve_national_char
            if preserve_national_char is None
            else bool(preserve_national_char)
        )
        schema_q = quote_ident_str(item["schema_name"])
        table_q = quote_ident_str(item["table_name"])
        full_table = f"{schema_q}.{table_q}"

        changes = analyze_item_changes(
            item,
            matched_col=matched_col,
            table_meta=table_meta,
            preserve_national_char=eff_pnc,
        )
        current_name = changes["cur_name"]
        current_type = changes["cur_type"] or "varchar(64)"
        current_comment = changes["cur_comment"]
        new_name = changes["new_name"]
        new_type = clean_sql_type_input(changes["new_type"] or current_type) or current_type
        new_comment = changes["new_comment"]

        name_changed = changes["name_changed"]
        type_changed = changes["type_changed"]
        comment_changed = changes["comment_changed"]
        is_comment_only = changes["is_comment_only"]
        has_any_change = changes["has_any_change"]

        cur_col_q = format_existing_db_ident(current_name)
        new_col_q = quote_ident_str(new_name)
        target_col_q = new_col_q if name_changed else cur_col_q

        pos_info = (
            f"第 {matched_col.ordinal_position}/{len(table_meta.columns)} 列"
            if (matched_col and table_meta)
            else "原位置"
        )
        tgt_d = (dialect or "DWS").strip().upper()
        if tgt_d in ("SQLITE",) and not has_any_change:
            return f"-- 目标表: {table_q}.{cur_col_q} | 字段名、物理类型与注释均已符合数据标准，无需执行 DDL 变更"
        if not has_any_change:
            return f"-- 目标表: {full_table}.{cur_col_q} | 字段名、物理类型与注释均已符合数据标准，无需执行 DDL 变更"

        eff_type = new_type if type_changed else current_type
        eff_comment = new_comment if comment_changed else current_comment

        if tgt_d in ("MYSQL", "MARIADB", "OCEANBASE", "DORIS", "STARROCKS", "TIDB"):
            bt_full = f"{quote_backtick_str(item['schema_name'])}.{quote_backtick_str(item['table_name'])}"
            bt_cur = quote_backtick_str(current_name)
            bt_tgt = quote_backtick_str(new_name) if name_changed else bt_cur
            nn_sql = " NOT NULL" if (matched_col is not None and getattr(matched_col, "is_not_null", False)) else ""
            comm_sql = f" COMMENT {quote_literal_str(eff_comment)}" if eff_comment else ""
            hdr = (
                f"-- [原地更新字段注释] 目标表: {bt_full} | 字段位置: {pos_info}（仅注释差异，保留原字段名与类型）"
                if is_comment_only
                else f"-- [原地字段变更] 目标表: {bt_full} | 字段位置: {pos_info}"
            )
            if name_changed:
                stmt = f"ALTER TABLE {bt_full} CHANGE COLUMN {bt_cur} {bt_tgt} {eff_type}{nn_sql}{comm_sql};"
            else:
                stmt = f"ALTER TABLE {bt_full} MODIFY COLUMN {bt_cur} {eff_type}{nn_sql}{comm_sql};"
            return f"{hdr}\n{stmt}"

        if tgt_d == "INCEPTOR":
            comm_sql = f" COMMENT {quote_literal_str(eff_comment)}" if eff_comment else ""
            hdr = (
                f"-- [原地更新字段注释] 目标表: {full_table} | 字段位置: {pos_info}"
                if is_comment_only
                else f"-- [原地字段变更] 目标表: {full_table} | 字段位置: {pos_info}"
            )
            stmt = f"ALTER TABLE {full_table} CHANGE COLUMN {cur_col_q} {target_col_q} {eff_type}{comm_sql};"
            return f"{hdr}\n{stmt}"

        if tgt_d == "SQLITE":
            lines = [f"-- [SQLite 字段调整] 目标表: {table_q} | 字段位置: {pos_info}"]
            if name_changed:
                lines.append(f"ALTER TABLE {table_q} RENAME COLUMN {cur_col_q} TO {new_col_q};")
            if type_changed:
                lines.append(
                    f"-- SQLite 不支持原生 ALTER COLUMN TYPE（目标类型: {new_type}），如需改类型请按新结构重建表。"
                )
            if comment_changed:
                lines.append(
                    f"-- SQLite 原生 DDL 不支持 COMMENT ON COLUMN（建议目标注释: {new_comment}）。"
                )
            return "\n".join(lines)

        if tgt_d in ("ORACLE", "DM8"):
            lines = [
                f"-- [{'原地更新字段注释' if is_comment_only else '原生 ALTER'}] 目标表: {full_table} | 字段位置: {pos_info}",
            ]
            if name_changed:
                lines.append(
                    f"ALTER TABLE {full_table} RENAME COLUMN {cur_col_q} TO {new_col_q};"
                )
            if type_changed:
                lines.append(
                    f"ALTER TABLE {full_table} MODIFY ({target_col_q} {new_type});"
                )
            if comment_changed:
                lines.append(
                    f"COMMENT ON COLUMN {full_table}.{target_col_q} IS {quote_literal_str(new_comment)};"
                )
            return "\n".join(lines)

        # DWS / PGSQL / KINGBASE 默认原生事务块
        if is_comment_only:
            lines = [
                f"-- [模式1: 原地更新字段注释] 目标表: {full_table} | 字段固定位置: {pos_info}（仅注释差异，不改动字段名与物理类型）",
                "BEGIN;",
                f"COMMENT ON COLUMN {full_table}.{cur_col_q} IS {quote_literal_str(new_comment)};",
                "COMMIT;",
            ]
            return "\n".join(lines)

        lines = [
            f"-- [模式1: 原生无损 ALTER] 目标表: {full_table} | 字段固定位置: {pos_info} (attnum 保持不变)",
            "BEGIN;",
        ]
        if name_changed:
            lines.append(
                f"ALTER TABLE {full_table} RENAME COLUMN {cur_col_q} TO {new_col_q};"
            )
        if type_changed:
            lines.append(
                f"ALTER TABLE {full_table} ALTER COLUMN {target_col_q} TYPE {new_type} USING {target_col_q}::{new_type};"
            )
        if comment_changed:
            lines.append(
                f"COMMENT ON COLUMN {full_table}.{target_col_q} IS {quote_literal_str(new_comment)};"
            )
        lines.append("COMMIT;")
        return "\n".join(lines)

    def _plan_table_items_for_columns(
        self,
        table_meta: TableMeta,
        table_items: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """对单张表下的多个贯标字段任务进行精确物理列绑定、重命名依赖拓扑排序与冲突去重编排，
        彻底杜绝单表多字段并发/同批次执行时出现：
        - ERROR: column "xxx" specified more than once (重建表或分布键中同一列名重复出现)
        - ERROR: column "xxx" of relation "yyy" already exists (多字段改名链 A->B, B->C 执行顺序颠倒或两列改名为同一目标名)
        """
        col_by_lower: Dict[str, ColumnMeta] = {}
        col_by_ordinal: Dict[int, ColumnMeta] = {}
        for col in table_meta.columns:
            col_by_ordinal[col.ordinal_position] = col
            col_by_lower.setdefault(clean_identifier_input(col.column_name).lower(), col)
            col_by_lower[col.column_name.lower()] = col

        claimed_old_names = {
            clean_identifier_input(it["old_col_name"]).lower()
            for it in table_items
            if it.get("status") != "COMPLETED"
            and clean_identifier_input(it["old_col_name"]).lower() in col_by_lower
        }

        mod_by_ordinal: Dict[int, Dict[str, Any]] = {}
        bound_items_by_ordinal: Dict[int, List[Dict[str, Any]]] = {}
        missing_items: List[Dict[str, Any]] = []
        conflict_items: List[Tuple[Dict[str, Any], str]] = []

        for it in table_items:
            if it.get("status") == "COMPLETED":
                continue
            old_clean = clean_identifier_input(it["old_col_name"])
            new_clean = clean_identifier_input(it["new_col_name"]) or old_clean
            cur_clean = clean_identifier_input(it.get("db_current_col_name") or "")

            matched_col = col_by_lower.get(old_clean.lower())
            if matched_col is None and cur_clean and cur_clean.lower() not in claimed_old_names:
                matched_col = col_by_lower.get(cur_clean.lower())
            if matched_col is None and new_clean.lower() not in claimed_old_names:
                matched_col = col_by_lower.get(new_clean.lower())

            if matched_col is None:
                missing_items.append(it)
                continue

            ord_pos = matched_col.ordinal_position
            if ord_pos in mod_by_ordinal:
                existing_it = mod_by_ordinal[ord_pos]
                existing_new = (
                    clean_identifier_input(existing_it["new_col_name"])
                    or clean_identifier_input(existing_it["old_col_name"])
                )
                if existing_new.lower() == new_clean.lower():
                    merged = dict(existing_it)
                    if (it.get("new_col_type") or "").strip():
                        merged["new_col_type"] = it["new_col_type"]
                    if (it.get("new_col_comment") or "").strip():
                        merged["new_col_comment"] = it["new_col_comment"]
                    mod_by_ordinal[ord_pos] = merged
                    bound_items_by_ordinal[ord_pos].append(it)
                else:
                    conflict_items.append(
                        (
                            it,
                            f"字段编排冲突：同一原字段 [{matched_col.column_name}] 存在多个不同的目标字段名 ({existing_new} vs {new_clean})",
                        )
                    )
            else:
                mod_by_ordinal[ord_pos] = dict(it)
                bound_items_by_ordinal[ord_pos] = [it]

        # Fixed-point 检查：确保所有物理列改造后的最终列名两两唯一，不与未改名现有列或其他改名目标列撞名
        while True:
            conflict_ord = None
            conflict_reason = ""
            seen_targets: Dict[str, Tuple[int, str]] = {}

            # 1) 未被纳入改造的物理列固定占用其自身列名
            for col in sorted(table_meta.columns, key=lambda c: c.ordinal_position):
                if col.ordinal_position not in mod_by_ordinal:
                    nat_name = clean_identifier_input(col.column_name) or col.column_name
                    seen_targets[nat_name.lower()] = (
                        col.ordinal_position,
                        f"表中现有未改名字段 [{nat_name}](第{col.ordinal_position}列)",
                    )

            # 2) 检查所有纳入改造的物理列的目标列名是否与未改名列或其他改造列冲突
            for ord_pos in sorted(mod_by_ordinal.keys()):
                col = col_by_ordinal[ord_pos]
                it = mod_by_ordinal[ord_pos]
                target_name = (
                    clean_identifier_input(it["new_col_name"])
                    or clean_identifier_input(col.column_name)
                    or col.column_name
                )
                t_lower = target_name.lower()
                if t_lower in seen_targets:
                    other_ord, other_desc = seen_targets[t_lower]
                    if other_ord != ord_pos:
                        conflict_ord = ord_pos
                        conflict_reason = (
                            f"目标字段名 [{target_name}] 冲突：原字段 [{col.column_name}](第{ord_pos}列) "
                            f"拟改名为 [{target_name}]，但与 {other_desc} 重名，会导致 column already exists / specified more than once"
                        )
                        break
                else:
                    seen_targets[t_lower] = (
                        ord_pos,
                        f"原字段 [{col.column_name}](第{ord_pos}列 -> {target_name})",
                    )

            if conflict_ord is not None:
                bad_items = bound_items_by_ordinal.pop(conflict_ord, [])
                mod_by_ordinal.pop(conflict_ord, None)
                for b_it in bad_items:
                    conflict_items.append((b_it, conflict_reason))
            else:
                break

        # 对 DIRECT_ALTER 执行顺序进行拓扑排序：若列 P 的目标名等于列 Q 的当前名（如 A->B 且 B->C），必须先执行 Q (B->C) 再执行 P (A->B)
        current_name_to_ord: Dict[str, int] = {}
        for ord_pos in mod_by_ordinal:
            col = col_by_ordinal[ord_pos]
            current_name_to_ord[clean_identifier_input(col.column_name).lower()] = ord_pos
            current_name_to_ord[col.column_name.lower()] = ord_pos

        deps: Dict[int, List[int]] = {ord_pos: [] for ord_pos in mod_by_ordinal}
        in_degree: Dict[int, int] = {ord_pos: 0 for ord_pos in mod_by_ordinal}

        for ord_pos, it in mod_by_ordinal.items():
            col = col_by_ordinal[ord_pos]
            target_lower = (
                clean_identifier_input(it["new_col_name"])
                or clean_identifier_input(col.column_name)
                or col.column_name
            ).lower()
            blocking_ord = current_name_to_ord.get(target_lower)
            if blocking_ord is not None and blocking_ord != ord_pos:
                # blocking_ord 必须先改名腾出位置，ord_pos 才能改名为 target_lower
                deps[blocking_ord].append(ord_pos)
                in_degree[ord_pos] += 1

        ready = sorted([o for o, deg in in_degree.items() if deg == 0])
        ordered_ordinals: List[int] = []
        while ready:
            curr = ready.pop(0)
            ordered_ordinals.append(curr)
            for nxt in sorted(deps[curr]):
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    ready.append(nxt)
                    ready.sort()

        has_rename_cycle = len(ordered_ordinals) < len(mod_by_ordinal)
        if has_rename_cycle:
            for ord_pos in sorted(mod_by_ordinal.keys()):
                if ord_pos not in ordered_ordinals:
                    ordered_ordinals.append(ord_pos)

        return {
            "mod_by_ordinal": mod_by_ordinal,
            "bound_items_by_ordinal": bound_items_by_ordinal,
            "ordered_ordinals": ordered_ordinals,
            "has_rename_cycle": has_rename_cycle,
            "missing_items": missing_items,
            "conflict_items": conflict_items,
        }

    def build_table_rebuild_sql_preview(
        self,
        schema_name: str,
        table_name: str,
        items_for_table: List[Dict[str, Any]],
        keep_backup: bool = True,
        table_meta_override: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """生成严格按照原表 pg_attribute.attnum 顺序重建表并完成类型转换与数据迁移的完整事务 SQL."""
        table_meta = (
            table_meta_override
            if table_meta_override is not None
            else self.inspect_table_metadata(schema_name, table_name)
        )
        if not table_meta.exists:
            raise ValueError(f"数据库中不存在表 {schema_name}.{table_name}，无法生成重建 SQL")

        actual_schema = table_meta.schema_name
        actual_table = table_meta.table_name

        col_plan = self._plan_table_items_for_columns(table_meta, items_for_table)
        mod_by_ordinal: Dict[int, Dict[str, Any]] = col_plan["mod_by_ordinal"]

        ts_suffix = datetime.datetime.now().strftime("%m%d%H%M%S")
        tmp_table_name = f"{actual_table[:42]}__mig_{ts_suffix}"
        bak_table_name = f"{actual_table[:42]}__bak_{ts_suffix}"

        schema_q = quote_ident_str(actual_schema)
        orig_table_q = quote_ident_str(actual_table)
        tmp_table_q = quote_ident_str(tmp_table_name)
        bak_table_q = quote_ident_str(bak_table_name)

        full_orig = f"{schema_q}.{orig_table_q}"
        full_tmp = f"{schema_q}.{tmp_table_q}"

        col_defs: List[str] = []
        insert_cols: List[str] = []
        select_exprs: List[str] = []
        comment_stmts: List[Tuple[str, str]] = []
        column_order_comparison: List[Dict[str, Any]] = []
        col_rename_map: Dict[str, str] = {}

        for col in sorted(table_meta.columns, key=lambda c: c.ordinal_position):
            matched_item = mod_by_ordinal.get(col.ordinal_position)
            src_col_q = format_existing_db_ident(col.column_name)
            orig_clean = clean_identifier_input(col.column_name) or col.column_name
            if matched_item:
                changes = analyze_item_changes(
                    matched_item,
                    matched_col=col,
                    table_meta=table_meta,
                    preserve_national_char=self._preserve_national_char,
                )
                name_changed = changes["name_changed"]
                type_changed = changes["type_changed"]
                target_name = changes["new_name"] if name_changed else orig_clean
                target_type = (
                    validate_sql_type(changes["new_type"] or col.data_type)
                    if type_changed
                    else col.data_type
                )
                target_comment = (
                    changes["new_comment"]
                    if changes["new_comment"] != ""
                    else col.column_comment
                )
                not_null_sql = " NOT NULL" if col.is_not_null else ""
                default_sql = f" DEFAULT {col.column_default}" if col.column_default else ""
                tag_note = (
                    " (仅更新注释)"
                    if (not name_changed and not type_changed)
                    else " (已转换)"
                )
                col_defs.append(
                    f"    {quote_ident_str(target_name)} {target_type}{default_sql}{not_null_sql} /* 第{col.ordinal_position}列{tag_note} */"
                )
                insert_cols.append(quote_ident_str(target_name))
                if type_changed:
                    select_exprs.append(
                        f"CAST({src_col_q} AS {target_type}) AS {quote_ident_str(target_name)}"
                    )
                elif name_changed:
                    select_exprs.append(
                        f"{src_col_q} AS {quote_ident_str(target_name)}"
                    )
                else:
                    select_exprs.append(src_col_q)
                if target_comment:
                    comment_stmts.append((target_name, target_comment))

                col_rename_map[col.column_name.lower()] = target_name
                col_rename_map[orig_clean.lower()] = target_name
                column_order_comparison.append(
                    {
                        "ordinal_position": col.ordinal_position,
                        "changed": True,
                        "before_name": col.column_name,
                        "before_type": col.data_type,
                        "before_comment": col.column_comment,
                        "after_name": target_name,
                        "after_type": target_type,
                        "after_comment": target_comment,
                    }
                )
            else:
                natural_col_name = orig_clean
                not_null_sql = " NOT NULL" if col.is_not_null else ""
                default_sql = f" DEFAULT {col.column_default}" if col.column_default else ""
                col_defs.append(
                    f"    {quote_ident_str(natural_col_name)} {col.data_type}{default_sql}{not_null_sql} /* 第{col.ordinal_position}列 (原样保留) */"
                )
                insert_cols.append(quote_ident_str(natural_col_name))
                select_exprs.append(src_col_q)
                if col.column_comment:
                    comment_stmts.append((natural_col_name, col.column_comment))
                col_rename_map[col.column_name.lower()] = natural_col_name
                col_rename_map[natural_col_name.lower()] = natural_col_name
                column_order_comparison.append(
                    {
                        "ordinal_position": col.ordinal_position,
                        "changed": False,
                        "before_name": col.column_name,
                        "before_type": col.data_type,
                        "before_comment": col.column_comment,
                        "after_name": natural_col_name,
                        "after_type": col.data_type,
                        "after_comment": col.column_comment,
                    }
                )

        # 一次性映射分布键并去重，防止链式改名（A->B, B->C）导致分布键被二次覆盖或重复
        updated_dist_keys: List[str] = []
        for raw_k in table_meta.distribute_keys:
            clean_k = clean_identifier_input(raw_k)
            mapped_k = col_rename_map.get(clean_k.lower(), clean_k)
            if mapped_k.lower() not in {x.lower() for x in updated_dist_keys}:
                updated_dist_keys.append(mapped_k)

        with_sql = f"\n{table_meta.with_clause}" if table_meta.with_clause else ""
        if updated_dist_keys:
            quoted_dist = ", ".join(quote_ident_str(k) for k in updated_dist_keys)
            dist_sql = f"\nDISTRIBUTE BY HASH({quoted_dist})"
        elif table_meta.distribute_clause:
            dist_sql = f"\n{table_meta.distribute_clause}"
        else:
            dist_sql = ""

        updated_partition_clause = update_partition_clause_columns(
            table_meta.partition_clause, col_rename_map
        )
        part_sql = f"\n{updated_partition_clause}" if updated_partition_clause else ""

        sql_lines = [
            "-- ============================================================================",
            f"-- [模式2: 华为 DWS 按原表物理顺序 (attnum 1..{len(table_meta.columns)}) 重建表与数据迁移脚本]",
            "-- 适用场景: 分布列修改类型、列存表跨类型转换、保证全表字段顺序与原表 100% 一致",
            "-- ============================================================================",
            "BEGIN;",
            "",
            "-- Step 1: 严格按照原表 attnum (1..N) 字段顺序创建新结构临时表",
            f"CREATE TABLE {full_tmp} (",
            ",\n".join(col_defs),
            f"){with_sql}{dist_sql}{part_sql};",
            "",
            "-- Step 2: 按精确列顺序执行类型转换并灌入全量数据",
            f"INSERT INTO {full_tmp} ({', '.join(insert_cols)})",
            "SELECT\n    " + ",\n    ".join(select_exprs),
            f"FROM {full_orig};",
            "",
            "-- Step 3: 恢复表级注释与全部字段注释",
        ]

        if table_meta.table_comment:
            sql_lines.append(
                f"COMMENT ON TABLE {full_tmp} IS {quote_literal_str(table_meta.table_comment)};"
            )
        for col_n, col_c in comment_stmts:
            sql_lines.append(
                f"COMMENT ON COLUMN {full_tmp}.{quote_ident_str(col_n)} IS {quote_literal_str(col_c)};"
            )

        sql_lines.append("")
        sql_lines.append("-- Step 4: 原子切换表名（保持原表名对外服务，全部字段顺序与原表完全一致）")
        if keep_backup:
            sql_lines.append(
                f"ALTER TABLE {full_orig} RENAME TO {bak_table_q}; -- 原表保留为备份表"
            )
        else:
            sql_lines.append(f"DROP TABLE {full_orig};")
        sql_lines.append(f"ALTER TABLE {full_tmp} RENAME TO {orig_table_q};")
        sql_lines.append("COMMIT;")

        return {
            "schema_name": actual_schema,
            "table_name": actual_table,
            "tmp_table_name": tmp_table_name,
            "bak_table_name": bak_table_name if keep_backup else "",
            "total_columns": len(table_meta.columns),
            "sql_preview": "\n".join(sql_lines),
            "column_order_comparison": column_order_comparison,
            "col_plan": col_plan,
            "table_meta": {
                "orientation": table_meta.orientation,
                "with_clause": table_meta.with_clause,
                "distribute_clause": table_meta.distribute_clause,
                "distribute_keys": table_meta.distribute_keys,
                "partition_clause": updated_partition_clause,
                "partition_keys": table_meta.partition_keys,
            },
        }

    @staticmethod
    def build_reverse_direct_alter_sql(
        schema_name: str,
        table_name: str,
        *,
        before_col_name: str,
        before_col_type: str = "",
        before_col_comment: str = "",
        after_col_name: str = "",
        after_col_type: str = "",
        after_col_comment: str = "",
        dialect: str = "DWS",
    ) -> str:
        """根据执行前后物理列快照生成单字段精确逆向回滚 DDL."""
        del dialect  # 当前在线直连回滚聚焦 DWS / PGSQL / KINGBASE 原生事务语法
        schema_q = quote_ident_str(schema_name or "public")
        table_q = quote_ident_str(table_name)
        full_table = f"{schema_q}.{table_q}"

        clean_before = clean_identifier_input(before_col_name) or str(before_col_name or "").strip()
        clean_after = (
            clean_identifier_input(after_col_name or before_col_name)
            or str(after_col_name or before_col_name or "").strip()
        )
        name_changed = bool(clean_before and clean_after) and (
            clean_before.lower() != clean_after.lower()
            or (before_col_name or "") != (after_col_name or "")
        )
        type_changed = bool(before_col_type) and (
            normalize_dws_type(before_col_type) != normalize_dws_type(after_col_type or "")
        )
        comment_changed = str(before_col_comment or "") != str(after_col_comment or "")

        if not name_changed and not type_changed and not comment_changed:
            return f"-- 无需结构回滚: {full_table}.{format_existing_db_ident(clean_after or clean_before)}"

        cur_after_q = format_existing_db_ident(after_col_name or clean_after)
        target_before_q = (
            format_existing_db_ident(before_col_name)
            if (before_col_name and before_col_name != clean_before)
            else quote_ident_str(clean_before)
        )
        eff_col_q = target_before_q if name_changed else cur_after_q

        lines = [
            f"-- [单字段结构逆向回滚] 目标表: {full_table} | {clean_after} → {clean_before}",
            "BEGIN;",
        ]
        if name_changed:
            lines.append(
                f"ALTER TABLE {full_table} RENAME COLUMN {cur_after_q} TO {target_before_q};"
            )
        if type_changed:
            safe_before_type = clean_sql_type_input(before_col_type) or before_col_type
            lines.append(
                f"ALTER TABLE {full_table} ALTER COLUMN {eff_col_q} TYPE {safe_before_type} USING {eff_col_q}::{safe_before_type};"
            )
        if comment_changed:
            if str(before_col_comment or "") == "":
                lines.append(f"COMMENT ON COLUMN {full_table}.{eff_col_q} IS NULL;")
            else:
                lines.append(
                    f"COMMENT ON COLUMN {full_table}.{eff_col_q} IS {quote_literal_str(str(before_col_comment))};"
                )
        lines.append("COMMIT;")
        return "\n".join(lines)

    @staticmethod
    def build_reverse_backup_swap_sql(
        schema_name: str,
        table_name: str,
        backup_table_name: str,
    ) -> str:
        """生成基于 _bak_ 备份表无损原子切回主表的事务回滚脚本."""
        schema_q = quote_ident_str(schema_name or "public")
        orig_q = quote_ident_str(table_name)
        bak_q = quote_ident_str(backup_table_name)
        tmp_rb_q = quote_ident_str(f"{table_name[:42]}__rb_tmp")
        full_orig = f"{schema_q}.{orig_q}"
        full_bak = f"{schema_q}.{bak_q}"
        full_tmp_rb = f"{schema_q}.{tmp_rb_q}"
        return "\n".join(
            [
                f"-- [备份表无损回滚] 将 {full_bak} 原子切回 {full_orig}",
                "BEGIN;",
                f"ALTER TABLE {full_orig} RENAME TO {tmp_rb_q};",
                f"ALTER TABLE {full_bak} RENAME TO {orig_q};",
                f"DROP TABLE {full_tmp_rb};",
                "COMMIT;",
            ]
        )

    def execute_single_item_direct(
        self,
        item_id: int,
        *,
        on_change_committed: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """使用模式 1 (原生 ALTER TABLE) 执行单条字段贯标，并严格核验前后字段顺序 attnum 一致."""
        item = self.store.get_item(item_id)
        if not item:
            raise ValueError(f"未找到 ID={item_id} 的贯标记录")

        schema_name = validate_identifier(item["schema_name"], "模式名")
        table_name = validate_identifier(item["table_name"], "表名")
        old_name = validate_identifier(item["old_col_name"], "原字段名")
        new_name = validate_identifier(item["new_col_name"] or old_name, "新字段名")

        table_meta = self.inspect_table_metadata(schema_name, table_name)
        if not table_meta.exists:
            err = f"目标表 {schema_name}.{table_name} 在数据库中不存在"
            self.store.update_item_execution(
                item_id,
                status="MISSING_TABLE",
                strategy="DIRECT_ALTER",
                status_detail=err,
                error_message=err,
            )
            self.store.add_log("ERROR", f"{schema_name}.{table_name}", err)
            return self.store.get_item(item_id)

        actual_schema = table_meta.schema_name
        actual_table = table_meta.table_name
        target_label = f"{actual_schema}.{actual_table}.{old_name} -> {new_name}"

        col_map: Dict[str, ColumnMeta] = {}
        for c in table_meta.columns:
            col_map.setdefault(clean_identifier_input(c.column_name).lower(), c)
            col_map[c.column_name.lower()] = c

        old_col = col_map.get(old_name.lower())
        new_col = col_map.get(new_name.lower())

        # 若原字段与目标字段在表中同时存在且是不同的两列，直接拦截并提示重名冲突
        if (
            old_col is not None
            and new_col is not None
            and old_col.ordinal_position != new_col.ordinal_position
        ):
            err = (
                f"字段名冲突：表 {actual_schema}.{actual_table} 中原字段 [{old_col.column_name}](第{old_col.ordinal_position}列) "
                f"拟改名为 [{new_name}]，但表中第 {new_col.ordinal_position} 列已存在同名字段 [{new_col.column_name}]"
            )
            self.store.update_item_execution(
                item_id,
                status="FAILED",
                strategy="DIRECT_ALTER",
                status_detail="目标字段名在表中已存在（请同时选中被占用的同名字段按序改名，或检查贯标清单是否把两列配成了同一个新字段名）",
                error_message=err,
            )
            self.store.add_log("ERROR", target_label, err)
            return self.store.get_item(item_id)

        matched_col = old_col or new_col
        if not matched_col:
            err = f"表 {actual_schema}.{actual_table} 中未找到字段 {old_name} 或 {new_name}"
            self.store.update_item_execution(
                item_id,
                status="MISSING_COLUMN",
                strategy="DIRECT_ALTER",
                status_detail=err,
                error_message=err,
            )
            self.store.add_log("ERROR", target_label, err)
            return self.store.get_item(item_id)

        changes = analyze_item_changes(
            item,
            matched_col=matched_col,
            table_meta=table_meta,
            preserve_national_char=self._preserve_national_char,
        )
        new_type = validate_sql_type(
            changes["new_type"] or matched_col.data_type
        )
        new_comment = changes["new_comment"]
        eff_col_name = (
            new_name
            if changes["name_changed"]
            else (clean_identifier_input(matched_col.column_name) or matched_col.column_name)
        )

        before_ordinal = matched_col.ordinal_position
        sql_preview = self.build_direct_alter_sql_preview(item, matched_col, table_meta)

        start_msg = (
            f"开始执行 [原地更新注释] {actual_schema}.{actual_table}.{matched_col.column_name}..."
            if changes["is_comment_only"]
            else f"开始执行 [原生 ALTER] {target_label} (位于第 {before_ordinal}/{len(table_meta.columns)} 列)..."
        )
        logger.info(start_msg)
        self.store.add_log("INFO", target_label, start_msg)
        try:
            after_ordinal, after_type, after_comment = self._run_real_direct_alter(
                schema_name=actual_schema,
                table_name=actual_table,
                current_col_name=matched_col.column_name,
                current_col_type=matched_col.data_type,
                current_col_comment=matched_col.column_comment,
                new_col_name=eff_col_name,
                new_col_type=new_type,
                new_col_comment=new_comment,
                expected_ordinal=before_ordinal,
            )

            if changes["is_comment_only"]:
                success_msg = (
                    f"执行成功！已原地更新字段 [{matched_col.column_name}] 注释，"
                    f"物理顺序保持在第 {after_ordinal}/{len(table_meta.columns)} 列不变"
                )
            else:
                success_msg = (
                    f"执行成功！字段已转换为 [{eff_col_name} {new_type}]，"
                    f"物理顺序保持在第 {after_ordinal}/{len(table_meta.columns)} 列不变"
                )
            logger.info(success_msg)
            self.store.update_item_execution(
                item_id,
                status="COMPLETED",
                strategy="DIRECT_ALTER",
                status_detail=success_msg,
                error_message="",
                generated_sql=sql_preview,
                ordinal_position=after_ordinal,
                db_current_col_name=eff_col_name,
                db_current_type=after_type,
                db_current_comment=after_comment,
            )
            self.store.add_log("SUCCESS", target_label, success_msg, sql_preview)
            eff_cb = on_change_committed or getattr(_ACTIVE_COMMIT_CALLBACK, "fn", None)
            if callable(eff_cb) and changes["has_any_change"]:
                rollback_sql = self.build_reverse_direct_alter_sql(
                    actual_schema,
                    actual_table,
                    before_col_name=matched_col.column_name,
                    before_col_type=matched_col.data_type,
                    before_col_comment=matched_col.column_comment,
                    after_col_name=eff_col_name,
                    after_col_type=after_type,
                    after_col_comment=after_comment,
                )
                eff_cb(
                    {
                        "source_item_id": item_id,
                        "execution_group_id": "",
                        "schema_name": actual_schema,
                        "table_name": actual_table,
                        "ordinal_position": after_ordinal,
                        "before_col_name": matched_col.column_name,
                        "before_col_type": matched_col.data_type,
                        "before_col_comment": matched_col.column_comment,
                        "after_col_name": eff_col_name,
                        "after_col_type": after_type,
                        "after_col_comment": after_comment,
                        "strategy": "DIRECT_ALTER",
                        "backup_table_name": "",
                        "forward_sql": sql_preview,
                        "rollback_sql": rollback_sql,
                        "table_orientation": table_meta.orientation,
                        "is_distribute_key": bool(item.get("is_distribute_key")),
                    }
                )
        except Exception as exc:
            err_str = str(exc).strip()
            logger.error("执行失败 [%s]: %s", target_label, err_str)
            self.store.update_item_execution(
                item_id,
                status="FAILED",
                strategy="DIRECT_ALTER",
                status_detail="原生 ALTER 执行报错（可点击「原序重建表」突破限制）",
                error_message=err_str,
                generated_sql=sql_preview,
            )
            self.store.add_log("ERROR", target_label, err_str, sql_preview)

        return self.store.get_item(item_id)

    def _run_real_direct_alter(
        self,
        *,
        schema_name: str,
        table_name: str,
        current_col_name: str,
        current_col_type: str,
        current_col_comment: str,
        new_col_name: str,
        new_col_type: str,
        new_col_comment: str,
        expected_ordinal: int,
    ) -> Tuple[int, str, str]:
        """在真实华为 DWS 事务内执行 RENAME / ALTER TYPE / COMMENT 并校验字段顺序."""
        with contextlib.closing(self._open_dws_connection()) as conn:
            conn.autocommit = False
            try:
                with conn.cursor() as cur:
                    full_table = f"{quote_ident_str(schema_name)}.{quote_ident_str(table_name)}"
                    name_changed = (
                        current_col_name.lower() != new_col_name.lower()
                        or current_col_name != clean_identifier_input(current_col_name)
                    )
                    target_col_ident = (
                        quote_ident_str(new_col_name)
                        if name_changed
                        else format_existing_db_ident(current_col_name)
                    )

                    if name_changed:
                        cur_col_ident = format_existing_db_ident(current_col_name)
                        cur.execute(
                            f"ALTER TABLE {full_table} RENAME COLUMN {cur_col_ident} TO {target_col_ident};"
                        )

                    if normalize_dws_type(
                        current_col_type, preserve_national_char=self._preserve_national_char
                    ) != normalize_dws_type(
                        new_col_type, preserve_national_char=self._preserve_national_char
                    ):
                        safe_type = validate_sql_type(new_col_type)
                        cur.execute(
                            f"ALTER TABLE {full_table} ALTER COLUMN {target_col_ident} TYPE {safe_type} USING {target_col_ident}::{safe_type};"
                        )

                    if new_col_comment != "" and current_col_comment != new_col_comment:
                        cur.execute(
                            f"COMMENT ON COLUMN {full_table}.{target_col_ident} IS %s;",
                            (new_col_comment,),
                        )

                    cur.execute(
                        """
                        SELECT
                            a.attname,
                            pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type,
                            COALESCE(col_description(c.oid, a.attnum), '') AS column_comment
                        FROM pg_catalog.pg_class c
                        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                        JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
                        WHERE n.nspname = %s
                          AND c.relname = %s
                          AND a.attnum > 0
                          AND NOT a.attisdropped
                        ORDER BY a.attnum ASC;
                        """,
                        (schema_name, table_name),
                    )
                    rows = cur.fetchall()
                    actual_ordinal = -1
                    actual_type = new_col_type
                    actual_comment = new_col_comment
                    for idx, r in enumerate(rows, start=1):
                        if clean_identifier_input(r[0]).lower() == clean_identifier_input(new_col_name).lower():
                            actual_ordinal = idx
                            actual_type = r[1]
                            actual_comment = r[2] or ""
                            break

                    if actual_ordinal != expected_ordinal:
                        raise RuntimeError(
                            f"字段顺序核验异常：期望位于第 {expected_ordinal} 列，实际位于第 {actual_ordinal} 列，已自动回滚事务"
                        )

                conn.commit()
                return actual_ordinal, actual_type, actual_comment
            except Exception:
                conn.rollback()
                raise

    def execute_table_rebuild_migration(
        self,
        schema_name: str,
        table_name: str,
        item_ids: Optional[List[int]] = None,
        keep_backup: bool = True,
        *,
        on_change_committed: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """使用模式 2 (按原表 attnum 顺序重建表并迁移数据) 批量完成指定表下的字段贯标."""
        validate_identifier(schema_name, "模式名")
        validate_identifier(table_name, "表名")

        all_items = self.store.list_items()
        if item_ids is not None:
            id_set = {int(i) for i in item_ids}
            table_items = [
                it
                for it in all_items
                if it["id"] in id_set and it["status"] != "COMPLETED"
            ]
        else:
            table_items = [
                it
                for it in all_items
                if clean_identifier_input(it["schema_name"]).lower() == clean_identifier_input(schema_name).lower()
                and clean_identifier_input(it["table_name"]).lower() == clean_identifier_input(table_name).lower()
                and it["status"] != "COMPLETED"
            ]
        if not table_items:
            raise ValueError(f"表 {schema_name}.{table_name} 下没有需要执行的待贯标或报错字段")

        plan = self.build_table_rebuild_sql_preview(
            schema_name, table_name, table_items, keep_backup=keep_backup
        )
        actual_schema = plan["schema_name"]
        actual_table = plan["table_name"]
        sql_preview = plan["sql_preview"]
        col_plan = plan["col_plan"]
        bound_items_by_ordinal: Dict[int, List[Dict[str, Any]]] = col_plan["bound_items_by_ordinal"]
        conflict_items: List[Tuple[Dict[str, Any], str]] = col_plan["conflict_items"]
        missing_items: List[Dict[str, Any]] = col_plan["missing_items"]
        target_label = f"{actual_schema}.{actual_table} (整表保序重建迁移)"

        # 先记录缺失列与重名冲突列
        for m_it in missing_items:
            err = f"表 {actual_schema}.{actual_table} 中未找到字段 {m_it['old_col_name']} 或 {m_it['new_col_name']}"
            self.store.update_item_execution(
                m_it["id"],
                status="MISSING_COLUMN",
                strategy="TABLE_REBUILD",
                status_detail=err,
                error_message=err,
            )
            self.store.add_log("ERROR", target_label, err)

        for c_it, c_reason in conflict_items:
            self.store.update_item_execution(
                c_it["id"],
                status="FAILED",
                strategy="TABLE_REBUILD",
                status_detail="字段编排存在重名冲突，已自动跳过该冲突项以防建表报错",
                error_message=c_reason,
                generated_sql=sql_preview,
            )
            self.store.add_log("ERROR", target_label, c_reason)

        valid_items = [
            it for grp in bound_items_by_ordinal.values() for it in grp
        ]
        if not valid_items:
            raise ValueError(
                f"表 {actual_schema}.{actual_table} 所选字段均存在重名冲突或字段缺失，无法执行重建迁移"
            )

        start_msg = f"开始执行 [按原表字段顺序重建表迁移] {target_label}，涉及 {len(valid_items)} 个有效改造字段..."
        logger.info(start_msg)
        self.store.add_log("INFO", target_label, start_msg)

        try:
            rebuild_exec = self._run_real_table_rebuild(
                actual_schema,
                actual_table,
                valid_items,
                keep_backup,
                tmp_table_name=plan.get("tmp_table_name", ""),
                bak_table_name=plan.get("bak_table_name", ""),
            )
            actual_bak_name = (
                str((rebuild_exec or {}).get("bak_table_name") or plan.get("bak_table_name") or "")
                if keep_backup
                else ""
            )
            execution_group_id = f"grp_{uuid.uuid4().hex[:12]}"
            comp_by_ord = {
                int(c.get("ordinal_position") or 0): c
                for c in (plan.get("column_order_comparison") or [])
            }

            updated_meta = self.inspect_table_metadata(actual_schema, actual_table)
            col_by_lower = {
                clean_identifier_input(c.column_name).lower(): c
                for c in updated_meta.columns
            }
            for ord_pos, grp in bound_items_by_ordinal.items():
                primary_it = grp[0]
                comp_entry = comp_by_ord.get(int(ord_pos), {})
                for it in grp:
                    clean_new = (
                        clean_identifier_input(it["new_col_name"])
                        or clean_identifier_input(it["old_col_name"])
                    )
                    new_col_meta = col_by_lower.get(clean_new.lower())
                    final_ord = (
                        new_col_meta.ordinal_position if new_col_meta else ord_pos
                    )
                    msg = (
                        f"原序重建表迁移成功！字段固定在第 {final_ord}/{len(updated_meta.columns)} 列"
                        + (f"（原表已备份为 {actual_bak_name}）" if actual_bak_name else "")
                    )
                    self.store.update_item_execution(
                        it["id"],
                        status="COMPLETED",
                        strategy="TABLE_REBUILD",
                        status_detail=msg,
                        error_message="",
                        generated_sql=sql_preview,
                        ordinal_position=final_ord,
                        db_current_col_name=new_col_meta.column_name if new_col_meta else clean_new,
                        db_current_type=new_col_meta.data_type if new_col_meta else it["new_col_type"],
                        db_current_comment=new_col_meta.column_comment if new_col_meta else it["new_col_comment"],
                    )
                eff_cb = on_change_committed or getattr(_ACTIVE_COMMIT_CALLBACK, "fn", None)
                if callable(eff_cb):
                    clean_new_p = (
                        clean_identifier_input(primary_it["new_col_name"])
                        or clean_identifier_input(primary_it["old_col_name"])
                    )
                    after_meta = col_by_lower.get(clean_new_p.lower())
                    before_name = str(
                        comp_entry.get("before_name")
                        or primary_it.get("db_current_col_name")
                        or primary_it.get("old_col_name")
                        or ""
                    )
                    before_type = str(
                        comp_entry.get("before_type")
                        or primary_it.get("db_current_type")
                        or primary_it.get("old_col_type")
                        or ""
                    )
                    before_comment = str(
                        comp_entry.get("before_comment")
                        if comp_entry
                        else (primary_it.get("db_current_comment") or primary_it.get("old_col_comment") or "")
                    )
                    after_name = (
                        after_meta.column_name
                        if after_meta is not None
                        else str(comp_entry.get("after_name") or clean_new_p)
                    )
                    after_type = (
                        after_meta.data_type
                        if after_meta is not None
                        else str(comp_entry.get("after_type") or primary_it.get("new_col_type") or before_type)
                    )
                    after_comment = (
                        after_meta.column_comment
                        if after_meta is not None
                        else str(comp_entry.get("after_comment") or primary_it.get("new_col_comment") or before_comment)
                    )
                    final_ord_p = (
                        after_meta.ordinal_position if after_meta is not None else ord_pos
                    )
                    changed_any = (
                        (clean_identifier_input(before_name).lower() != clean_identifier_input(after_name).lower())
                        or (before_name != after_name)
                        or (normalize_dws_type(before_type) != normalize_dws_type(after_type))
                        or (before_comment != after_comment)
                    )
                    if changed_any:
                        rb_sql = (
                            self.build_reverse_backup_swap_sql(
                                actual_schema, actual_table, actual_bak_name
                            )
                            if actual_bak_name
                            else self.build_reverse_direct_alter_sql(
                                actual_schema,
                                actual_table,
                                before_col_name=before_name,
                                before_col_type=before_type,
                                before_col_comment=before_comment,
                                after_col_name=after_name,
                                after_col_type=after_type,
                                after_col_comment=after_comment,
                            )
                        )
                        eff_cb(
                            {
                                "source_item_id": primary_it["id"],
                                "execution_group_id": execution_group_id,
                                "schema_name": actual_schema,
                                "table_name": actual_table,
                                "ordinal_position": final_ord_p,
                                "before_col_name": before_name,
                                "before_col_type": before_type,
                                "before_col_comment": before_comment,
                                "after_col_name": after_name,
                                "after_col_type": after_type,
                                "after_col_comment": after_comment,
                                "strategy": "TABLE_REBUILD",
                                "backup_table_name": actual_bak_name,
                                "forward_sql": sql_preview,
                                "rollback_sql": rb_sql,
                                "table_orientation": updated_meta.orientation,
                                "is_distribute_key": bool(primary_it.get("is_distribute_key")),
                            }
                        )

            log_msg = (
                f"成功完成表 {actual_schema}.{actual_table} 的按原序重建迁移，"
                f"共转换 {len(valid_items)} 个字段，全表 {len(updated_meta.columns)} 列顺序 100% 保持一致。"
            )
            logger.info(log_msg)
            self.store.add_log("SUCCESS", target_label, log_msg, sql_preview)
            return {
                "success": True,
                "message": log_msg,
                "valid_count": len(valid_items),
                "failed_count": len(missing_items) + len(conflict_items),
                "bak_table_name": actual_bak_name,
                "execution_group_id": execution_group_id,
                "items": self.store.list_items(),
                "summary": self.store.get_summary(),
            }
        except Exception as exc:
            err_str = f"原序重建表迁移失败（事务已安全回滚，原表未受影响）: {exc}"
            logger.error(err_str)
            for it in valid_items:
                self.store.update_item_execution(
                    it["id"],
                    status="FAILED",
                    strategy="TABLE_REBUILD",
                    status_detail="原序重建表执行失败（事务已回滚）",
                    error_message=err_str,
                    generated_sql=sql_preview,
                )
            self.store.add_log("ERROR", target_label, err_str, sql_preview)
            raise RuntimeError(err_str) from exc

    def execute_batch_items(
        self,
        item_ids: List[int],
        max_workers: int = 5,
        keep_backup: bool = True,
        *,
        on_change_committed: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """以表为单位智能判断执行策略，并通过多线程并发处理不同的表（默认 5 线程）：
        - 若某张表的选中任务中存在分布键/分区键调整要求，或存在字段互换改名环路（A<->B），则该表全部选中任务统一采用「按原表顺序重建表 (TABLE_REBUILD)」执行；
        - 若某张表的选中任务中无任何分布键/分区键调整要求，则按拓扑顺序采用「原生 ALTER COLUMN (DIRECT_ALTER)」逐列执行；
        - 每个工作线程独立负责不同的数据表，互不争抢同表锁。
        """
        id_set = {int(x) for x in (item_ids or [])}
        all_items = self.store.list_items()
        target_items = [
            it for it in all_items if it["id"] in id_set and it["status"] != "COMPLETED"
        ]
        if not target_items:
            return {
                "executed_count": 0,
                "success_count": 0,
                "failed_count": 0,
                "rebuild_table_count": 0,
                "direct_table_count": 0,
                "message": "所选记录均已贯标完成，无需重复执行",
            }

        table_groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for it in target_items:
            key = (
                clean_identifier_input(it["schema_name"]).lower(),
                clean_identifier_input(it["table_name"]).lower(),
            )
            table_groups.setdefault(key, []).append(it)

        total_tables = len(table_groups)
        worker_count = max(1, min(int(max_workers or 5), total_tables))
        batch_start_msg = (
            f"已提交批量贯标任务：共 {len(target_items)} 个字段（涉及 {total_tables} 张数据表），"
            f"启动 {worker_count} 个工作线程按表并发执行..."
        )
        logger.info(batch_start_msg)
        self.store.add_log("INFO", "多线程并发调度", batch_start_msg)

        parent_cb = on_change_committed or getattr(_ACTIVE_COMMIT_CALLBACK, "fn", None)

        def _process_single_table_group(
            group_items: List[Dict[str, Any]],
        ) -> Tuple[str, int, int]:
            with bind_commit_callback(parent_cb):
                return _process_single_table_group_impl(group_items)

        def _process_single_table_group_impl(
            group_items: List[Dict[str, Any]],
        ) -> Tuple[str, int, int]:
            t_name_tag = threading.current_thread().name
            req_schema = validate_identifier(group_items[0]["schema_name"], "模式名")
            req_table = validate_identifier(group_items[0]["table_name"], "表名")

            table_meta = self.inspect_table_metadata(req_schema, req_table)
            if not table_meta.exists:
                err = f"目标表 {req_schema}.{req_table} 在数据库中不存在"
                for it in group_items:
                    self.store.update_item_execution(
                        it["id"],
                        status="MISSING_TABLE",
                        strategy="DIRECT_ALTER",
                        status_detail=err,
                        error_message=err,
                    )
                self.store.add_log("ERROR", f"{req_schema}.{req_table}", f"[{t_name_tag}] {err}")
                return ("MISSING", 0, len(group_items))

            actual_schema = table_meta.schema_name
            actual_table = table_meta.table_name
            tbl_label = f"{actual_schema}.{actual_table}"

            col_plan = self._plan_table_items_for_columns(table_meta, group_items)
            dist_keys_lower = {
                clean_identifier_input(k).lower() for k in table_meta.distribute_keys
            }
            part_keys_lower = {
                clean_identifier_input(k).lower() for k in table_meta.partition_keys
            }
            col_map: Dict[str, ColumnMeta] = {}
            for c in table_meta.columns:
                col_map.setdefault(clean_identifier_input(c.column_name).lower(), c)
                col_map[c.column_name.lower()] = c

            rebuild_reasons: List[str] = []
            is_col_store = str(table_meta.orientation or "").upper() == "COLUMN"
            for it in group_items:
                old_c = clean_identifier_input(it["old_col_name"])
                new_c = clean_identifier_input(it["new_col_name"]) or old_c
                cur_c = clean_identifier_input(it.get("db_current_col_name") or "")
                matched_col = (
                    col_map.get(old_c.lower())
                    or col_map.get(new_c.lower())
                    or (col_map.get(cur_c.lower()) if cur_c else None)
                )
                changes = analyze_item_changes(
                    it,
                    matched_col=matched_col,
                    table_meta=table_meta,
                    preserve_national_char=self._preserve_national_char,
                )
                # 仅差注释或无列名/类型结构变更：绝不触发整表重建（即使位于分布键、分区键或列存表）
                if not changes["name_changed"] and not changes["type_changed"]:
                    continue
                is_dist_or_part = (
                    bool(it.get("is_distribute_key"))
                    or old_c.lower() in dist_keys_lower
                    or new_c.lower() in dist_keys_lower
                    or (cur_c and cur_c.lower() in dist_keys_lower)
                    or old_c.lower() in part_keys_lower
                    or new_c.lower() in part_keys_lower
                    or (
                        matched_col is not None
                        and clean_identifier_input(matched_col.column_name).lower()
                        in (dist_keys_lower | part_keys_lower)
                    )
                    or ("distribute" in (it.get("error_message") or "").lower())
                    or ("partition" in (it.get("error_message") or "").lower())
                )
                if is_dist_or_part:
                    rebuild_reasons.append(f"分布键/分区键字段 {old_c}")
                elif is_col_store and changes["type_changed"]:
                    rebuild_reasons.append(f"列存表字段类型变更 {old_c}")

            if col_plan["has_rename_cycle"]:
                rebuild_reasons.append("字段互换改名环路")

            # 策略 A：只要当前表选中的任务里存在分布键/分区键被调整或字段互换改名，整张表统一采用「按原表顺序重建表」修改
            if rebuild_reasons:
                route_msg = (
                    f"[{t_name_tag}] 表 {tbl_label} 检测到 {', '.join(rebuild_reasons)}，"
                    f"整表共 {len(group_items)} 个任务自动采用「按原表顺序重建表」模式执行..."
                )
                logger.info(route_msg)
                self.store.add_log("INFO", tbl_label, route_msg)
                try:
                    reb_res = self.execute_table_rebuild_migration(
                        schema_name=actual_schema,
                        table_name=actual_table,
                        item_ids=[it["id"] for it in group_items],
                        keep_backup=keep_backup,
                    )
                    return (
                        "REBUILD",
                        int(reb_res.get("valid_count", len(group_items))),
                        int(reb_res.get("failed_count", 0)),
                    )
                except Exception:
                    return ("REBUILD", 0, len(group_items))

            # 策略 B：整张表的选中任务中无任何分布键被调整，按拓扑顺序采用原生 ALTER COLUMN 逐列执行
            route_msg = (
                f"[{t_name_tag}] 表 {tbl_label} 无分布键调整要求，"
                f"共 {len(group_items)} 个任务采用「原生 ALTER COLUMN」模式按依赖顺序执行..."
            )
            logger.info(route_msg)
            self.store.add_log("INFO", tbl_label, route_msg)

            succ_cnt = 0
            fail_cnt = 0

            # 先处理未找到字段或重名冲突字段
            for m_it in col_plan["missing_items"]:
                err = f"表 {actual_schema}.{actual_table} 中未找到字段 {m_it['old_col_name']} 或 {m_it['new_col_name']}"
                self.store.update_item_execution(
                    m_it["id"],
                    status="MISSING_COLUMN",
                    strategy="DIRECT_ALTER",
                    status_detail=err,
                    error_message=err,
                )
                self.store.add_log("ERROR", tbl_label, err)
                fail_cnt += 1

            for c_it, c_reason in col_plan["conflict_items"]:
                self.store.update_item_execution(
                    c_it["id"],
                    status="FAILED",
                    strategy="DIRECT_ALTER",
                    status_detail="字段编排存在重名冲突，已自动拦截以防 column already exists 报错",
                    error_message=c_reason,
                )
                self.store.add_log("ERROR", tbl_label, c_reason)
                fail_cnt += 1

            hit_dist_error = False
            for ord_pos in col_plan["ordered_ordinals"]:
                bound_list = col_plan["bound_items_by_ordinal"][ord_pos]
                primary_item = bound_list[0]
                res = self.execute_single_item_direct(primary_item["id"])
                if res and res["status"] == "COMPLETED":
                    succ_cnt += 1
                    # 若贯标清单中同一物理列有重复行，同步更新为已完成
                    for dup_it in bound_list[1:]:
                        self.store.update_item_execution(
                            dup_it["id"],
                            status="COMPLETED",
                            strategy="DIRECT_ALTER",
                            status_detail=res["status_detail"],
                            error_message="",
                            generated_sql=res["generated_sql"],
                            ordinal_position=res["ordinal_position"],
                            db_current_col_name=res["db_current_col_name"],
                            db_current_type=res["db_current_type"],
                            db_current_comment=res["db_current_comment"],
                        )
                        succ_cnt += 1
                else:
                    err_txt = (res.get("error_message") if res else "") or ""
                    if (
                        "distribute" in err_txt.lower()
                        or "partition" in err_txt.lower()
                        or "0a000" in err_txt.lower()
                    ):
                        hit_dist_error = True
                        break
                    fail_cnt += len(bound_list)

            # 若执行原生 ALTER 过程中意外触发 DWS 分布键/分区键限制，自动将该表剩余任务升级为重建表
            if hit_dist_error:
                remaining_ids = [
                    it["id"]
                    for ord_pos in col_plan["ordered_ordinals"]
                    for it in col_plan["bound_items_by_ordinal"][ord_pos]
                    if (self.store.get_item(it["id"]) or {}).get("status") != "COMPLETED"
                ]
                fallback_msg = (
                    f"[{t_name_tag}] 表 {tbl_label} 在执行中触发分布键/分区键限制，"
                    f"自动切换为「按原表顺序重建表」模式处理剩余 {len(remaining_ids)} 个字段..."
                )
                logger.info(fallback_msg)
                self.store.add_log("INFO", tbl_label, fallback_msg)
                try:
                    reb_res = self.execute_table_rebuild_migration(
                        schema_name=actual_schema,
                        table_name=actual_table,
                        item_ids=remaining_ids,
                        keep_backup=keep_backup,
                    )
                    return (
                        "REBUILD",
                        succ_cnt + int(reb_res.get("valid_count", len(remaining_ids))),
                        fail_cnt + int(reb_res.get("failed_count", 0)),
                    )
                except Exception:
                    return ("REBUILD", succ_cnt, fail_cnt + len(remaining_ids))

            return ("DIRECT", succ_cnt, fail_cnt)

        executed_count = len(target_items)
        success_count = 0
        failed_count = 0
        rebuild_table_count = 0
        direct_table_count = 0

        with ThreadPoolExecutor(
            max_workers=worker_count, thread_name_prefix="DWS表线程"
        ) as executor:
            futures = [
                executor.submit(_process_single_table_group, grp)
                for grp in table_groups.values()
            ]
            for fut in as_completed(futures):
                mode, s_cnt, f_cnt = fut.result()
                success_count += s_cnt
                failed_count += f_cnt
                if mode == "REBUILD":
                    rebuild_table_count += 1
                elif mode == "DIRECT":
                    direct_table_count += 1

        finish_msg = (
            f"批量并发执行完毕：共处理 {total_tables} 张表（原序重建 {rebuild_table_count} 张、原生 ALTER {direct_table_count} 张），"
            f"成功 {success_count} 个字段，失败 {failed_count} 个字段。"
        )
        logger.info(finish_msg)
        self.store.add_log(
            "SUCCESS" if failed_count == 0 else "ERROR",
            "多线程并发调度",
            finish_msg,
        )
        return {
            "executed_count": executed_count,
            "success_count": success_count,
            "failed_count": failed_count,
            "rebuild_table_count": rebuild_table_count,
            "direct_table_count": direct_table_count,
            "message": finish_msg,
        }

    def _run_real_table_rebuild(
        self,
        schema_name: str,
        table_name: str,
        table_items: List[Dict[str, Any]],
        keep_backup: bool,
        *,
        tmp_table_name: str = "",
        bak_table_name: str = "",
    ) -> Dict[str, str]:
        """在真实华为 DWS 事务内执行临时表创建、按原序 CAST 灌数、行数核验、注释还原与表名原子切换."""
        table_meta = self.inspect_table_metadata(schema_name, table_name)
        col_plan = self._plan_table_items_for_columns(table_meta, table_items)
        mod_by_ordinal: Dict[int, Dict[str, Any]] = col_plan["mod_by_ordinal"]

        ts_suffix = datetime.datetime.now().strftime("%m%d%H%M%S")
        eff_tmp_name = str(tmp_table_name or "").strip() or f"{table_name[:42]}__mig_{ts_suffix}"
        eff_bak_name = (
            (str(bak_table_name or "").strip() or f"{table_name[:42]}__bak_{ts_suffix}")
            if keep_backup
            else ""
        )

        schema_q = quote_ident_str(schema_name)
        orig_table_q = quote_ident_str(table_name)
        tmp_table_q = quote_ident_str(eff_tmp_name)
        bak_table_q = quote_ident_str(eff_bak_name or f"{table_name[:42]}__bak_{ts_suffix}")

        full_orig = f"{schema_q}.{orig_table_q}"
        full_tmp = f"{schema_q}.{tmp_table_q}"

        col_defs: List[str] = []
        insert_cols: List[str] = []
        select_exprs: List[str] = []
        comment_pairs: List[Tuple[str, str]] = []
        col_rename_map: Dict[str, str] = {}

        for col in sorted(table_meta.columns, key=lambda c: c.ordinal_position):
            m = mod_by_ordinal.get(col.ordinal_position)
            src_col_q = format_existing_db_ident(col.column_name)
            orig_clean = clean_identifier_input(col.column_name) or col.column_name
            if m:
                changes = analyze_item_changes(
                    m,
                    matched_col=col,
                    table_meta=table_meta,
                    preserve_national_char=self._preserve_national_char,
                )
                t_name = validate_identifier(
                    changes["new_name"] if changes["name_changed"] else orig_clean,
                    "新字段名",
                )
                t_type = (
                    validate_sql_type(changes["new_type"] or col.data_type)
                    if changes["type_changed"]
                    else col.data_type
                )
                t_comment = (
                    changes["new_comment"]
                    if changes["new_comment"] != ""
                    else col.column_comment
                )
                not_null_sql = " NOT NULL" if col.is_not_null else ""
                default_sql = f" DEFAULT {col.column_default}" if col.column_default else ""
                col_defs.append(f"{quote_ident_str(t_name)} {t_type}{default_sql}{not_null_sql}")
                insert_cols.append(quote_ident_str(t_name))
                if changes["type_changed"]:
                    select_exprs.append(
                        f"CAST({src_col_q} AS {t_type})"
                    )
                else:
                    select_exprs.append(src_col_q)
                if t_comment:
                    comment_pairs.append((t_name, t_comment))
                col_rename_map[col.column_name.lower()] = t_name
                col_rename_map[orig_clean.lower()] = t_name
            else:
                natural_col_name = orig_clean
                not_null_sql = " NOT NULL" if col.is_not_null else ""
                default_sql = f" DEFAULT {col.column_default}" if col.column_default else ""
                col_defs.append(
                    f"{quote_ident_str(natural_col_name)} {col.data_type}{default_sql}{not_null_sql}"
                )
                insert_cols.append(quote_ident_str(natural_col_name))
                select_exprs.append(src_col_q)
                if col.column_comment:
                    comment_pairs.append((natural_col_name, col.column_comment))
                col_rename_map[col.column_name.lower()] = natural_col_name
                col_rename_map[natural_col_name.lower()] = natural_col_name

        updated_dist_keys: List[str] = []
        for raw_k in table_meta.distribute_keys:
            clean_k = clean_identifier_input(raw_k)
            mapped_k = col_rename_map.get(clean_k.lower(), clean_k)
            if mapped_k.lower() not in {x.lower() for x in updated_dist_keys}:
                updated_dist_keys.append(mapped_k)

        with_sql = f" {table_meta.with_clause}" if table_meta.with_clause else ""
        if updated_dist_keys:
            quoted_dist = ", ".join(quote_ident_str(k) for k in updated_dist_keys)
            dist_sql = f" DISTRIBUTE BY HASH({quoted_dist})"
        elif table_meta.distribute_clause:
            dist_sql = f" {table_meta.distribute_clause}"
        else:
            dist_sql = ""

        updated_partition_clause = update_partition_clause_columns(
            table_meta.partition_clause, col_rename_map
        )
        part_sql = f" {updated_partition_clause}" if updated_partition_clause else ""

        create_sql = (
            f"CREATE TABLE {full_tmp} ({', '.join(col_defs)}){with_sql}{dist_sql}{part_sql};"
        )
        insert_sql = (
            f"INSERT INTO {full_tmp} ({', '.join(insert_cols)}) "
            f"SELECT {', '.join(select_exprs)} FROM {full_orig};"
        )

        with contextlib.closing(self._open_dws_connection()) as conn:
            conn.autocommit = False
            try:
                with conn.cursor() as cur:
                    cur.execute(f"SELECT COUNT(*) FROM {full_orig};")
                    orig_cnt = cur.fetchone()[0]

                    cur.execute(create_sql)
                    cur.execute(insert_sql)

                    cur.execute(f"SELECT COUNT(*) FROM {full_tmp};")
                    new_cnt = cur.fetchone()[0]
                    if orig_cnt != new_cnt:
                        raise RuntimeError(
                            f"重建表前后数据行数不一致 (原表={orig_cnt}, 新表={new_cnt})，已中止并回滚"
                        )

                    if table_meta.table_comment:
                        cur.execute(
                            f"COMMENT ON TABLE {full_tmp} IS %s;",
                            (table_meta.table_comment,),
                        )
                    for col_n, col_c in comment_pairs:
                        cur.execute(
                            f"COMMENT ON COLUMN {full_tmp}.{quote_ident_str(col_n)} IS %s;",
                            (col_c,),
                        )

                    if keep_backup:
                        cur.execute(
                            f"ALTER TABLE {full_orig} RENAME TO {bak_table_q};"
                        )
                    else:
                        cur.execute(f"DROP TABLE {full_orig};")

                    cur.execute(
                        f"ALTER TABLE {full_tmp} RENAME TO {orig_table_q};"
                    )
                conn.commit()
                return {
                    "tmp_table_name": eff_tmp_name,
                    "bak_table_name": eff_bak_name,
                }
            except Exception:
                conn.rollback()
                raise

    def check_table_exists(self, schema_name: str, table_name: str) -> bool:
        """核验物理表（含重建备份表）在目标库中是否存在."""
        sch = validate_identifier(schema_name or "public", "模式名")
        tbl = validate_identifier(table_name, "表名")
        with contextlib.closing(self._open_dws_connection()) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT 1
                    FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    WHERE LOWER(n.nspname) = LOWER(%s)
                      AND LOWER(c.relname) = LOWER(%s)
                      AND c.relkind IN ('r', 'p')
                    LIMIT 1;
                    """,
                    (sch, tbl),
                )
                return cur.fetchone() is not None

    def execute_rollback_direct_alter(
        self,
        *,
        schema_name: str,
        table_name: str,
        before_col_name: str,
        before_col_type: str = "",
        before_col_comment: str = "",
        after_col_name: str = "",
        after_col_type: str = "",
        after_col_comment: str = "",
        expected_ordinal: int = 0,
    ) -> Dict[str, Any]:
        """单表事务原子执行单字段逆向 ALTER 回滚并校验物理列序不变."""
        sch = validate_identifier(schema_name or "public", "模式名")
        tbl = validate_identifier(table_name, "表名")
        clean_before = validate_identifier(before_col_name, "原字段名")
        clean_after = validate_identifier(after_col_name or before_col_name, "当前字段名")

        table_meta = self.inspect_table_metadata(sch, tbl)
        if not table_meta.exists:
            raise RuntimeError(f"目标表 {sch}.{tbl} 不存在，无法执行逆向回滚")

        actual_schema = table_meta.schema_name
        actual_table = table_meta.table_name
        col_map: Dict[str, ColumnMeta] = {}
        for c in table_meta.columns:
            col_map.setdefault(clean_identifier_input(c.column_name).lower(), c)
            col_map[c.column_name.lower()] = c

        cur_col = col_map.get(clean_after.lower())
        if cur_col is None:
            raise RuntimeError(
                f"表 {actual_schema}.{actual_table} 中未找到当前字段 [{clean_after}]，无法回滚至 [{clean_before}]"
            )

        target_before_col = col_map.get(clean_before.lower())
        if (
            target_before_col is not None
            and target_before_col.ordinal_position != cur_col.ordinal_position
        ):
            raise RuntimeError(
                f"字段名回滚冲突：表 {actual_schema}.{actual_table} 第 {target_before_col.ordinal_position} 列已存在 [{target_before_col.column_name}]，无法将 [{cur_col.column_name}] 回退为 [{clean_before}]"
            )

        name_changed = (clean_before.lower() != clean_after.lower()) or (
            cur_col.column_name != before_col_name
            and clean_identifier_input(cur_col.column_name).lower() != clean_before.lower()
        )
        type_changed = bool(before_col_type) and (
            normalize_dws_type(cur_col.data_type) != normalize_dws_type(before_col_type)
        )
        comment_changed = str(cur_col.column_comment or "") != str(before_col_comment or "")
        exp_ord = int(expected_ordinal or cur_col.ordinal_position)

        rollback_sql = self.build_reverse_direct_alter_sql(
            actual_schema,
            actual_table,
            before_col_name=before_col_name,
            before_col_type=before_col_type,
            before_col_comment=before_col_comment,
            after_col_name=cur_col.column_name,
            after_col_type=cur_col.data_type,
            after_col_comment=cur_col.column_comment,
        )

        with contextlib.closing(self._open_dws_connection()) as conn:
            conn.autocommit = False
            try:
                with conn.cursor() as cur:
                    full_table = f"{quote_ident_str(actual_schema)}.{quote_ident_str(actual_table)}"
                    cur_col_q = format_existing_db_ident(cur_col.column_name)
                    target_before_q = (
                        format_existing_db_ident(before_col_name)
                        if (before_col_name and before_col_name != clean_before)
                        else quote_ident_str(clean_before)
                    )
                    eff_col_q = target_before_q if name_changed else cur_col_q

                    if name_changed:
                        cur.execute(
                            f"ALTER TABLE {full_table} RENAME COLUMN {cur_col_q} TO {target_before_q};"
                        )
                    if type_changed:
                        safe_before_type = validate_sql_type(before_col_type)
                        cur.execute(
                            f"ALTER TABLE {full_table} ALTER COLUMN {eff_col_q} TYPE {safe_before_type} USING {eff_col_q}::{safe_before_type};"
                        )
                    if comment_changed:
                        if str(before_col_comment or "") == "":
                            cur.execute(f"COMMENT ON COLUMN {full_table}.{eff_col_q} IS NULL;")
                        else:
                            cur.execute(
                                f"COMMENT ON COLUMN {full_table}.{eff_col_q} IS %s;",
                                (str(before_col_comment),),
                            )

                    cur.execute(
                        """
                        SELECT a.attname
                        FROM pg_catalog.pg_class c
                        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                        JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
                        WHERE n.nspname = %s
                          AND c.relname = %s
                          AND a.attnum > 0
                          AND NOT a.attisdropped
                        ORDER BY a.attnum ASC;
                        """,
                        (actual_schema, actual_table),
                    )
                    rows = cur.fetchall()
                    actual_ord = -1
                    for idx, r in enumerate(rows, start=1):
                        if clean_identifier_input(r[0]).lower() == clean_before.lower():
                            actual_ord = idx
                            break
                    if actual_ord != exp_ord:
                        raise RuntimeError(
                            f"回滚后列序核验异常：期望第 {exp_ord} 列，实际第 {actual_ord} 列，已自动回滚事务"
                        )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        return {
            "ok": True,
            "mode": "REVERSE_ALTER",
            "schema_name": actual_schema,
            "table_name": actual_table,
            "restored_col_name": clean_before,
            "ordinal_position": exp_ord,
            "executed_sql": rollback_sql,
        }

    def execute_rollback_from_backup_table(
        self,
        *,
        schema_name: str,
        table_name: str,
        backup_table_name: str,
    ) -> Dict[str, Any]:
        """单连接事务内原子将重建备份表 (_bak_) 切回主表."""
        sch = validate_identifier(schema_name or "public", "模式名")
        tbl = validate_identifier(table_name, "表名")
        bak = validate_identifier(backup_table_name, "备份表名")

        bak_meta = self.inspect_table_metadata(sch, bak)
        if not bak_meta.exists:
            raise RuntimeError(f"备份表 {sch}.{bak} 在数据库中不存在，无法按备份表无损回滚")
        actual_schema = bak_meta.schema_name
        actual_bak = bak_meta.table_name

        cur_meta = self.inspect_table_metadata(actual_schema, tbl)
        actual_tbl = cur_meta.table_name if cur_meta.exists else tbl

        ts_suffix = datetime.datetime.now().strftime("%m%d%H%M%S")
        tmp_rb_name = f"{actual_tbl[:38]}__rb_{ts_suffix}"

        schema_q = quote_ident_str(actual_schema)
        orig_q = quote_ident_str(actual_tbl)
        bak_q = quote_ident_str(actual_bak)
        tmp_rb_q = quote_ident_str(tmp_rb_name)

        full_orig = f"{schema_q}.{orig_q}"
        full_bak = f"{schema_q}.{bak_q}"
        full_tmp_rb = f"{schema_q}.{tmp_rb_q}"

        executed_sql = self.build_reverse_backup_swap_sql(actual_schema, actual_tbl, actual_bak)
        with contextlib.closing(self._open_dws_connection()) as conn:
            conn.autocommit = False
            try:
                with conn.cursor() as cur:
                    if cur_meta.exists:
                        cur.execute(f"ALTER TABLE {full_orig} RENAME TO {tmp_rb_q};")
                    cur.execute(f"ALTER TABLE {full_bak} RENAME TO {orig_q};")
                    if cur_meta.exists:
                        cur.execute(f"DROP TABLE {full_tmp_rb};")
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        return {
            "ok": True,
            "mode": "BACKUP_SWAP",
            "schema_name": actual_schema,
            "table_name": actual_tbl,
            "backup_table_name": actual_bak,
            "executed_sql": executed_sql,
        }
