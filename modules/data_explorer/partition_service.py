"""Data.O.G 跨数据库分区表、数据分布与倾斜透视服务 (partition_service.py).

核心设计原则：
1. 100% 只读安全隔离：优先通过 `ConnectionHub.readonly_session` 执行（硬件只读 + 退出无条件回滚），
   仅对 Doris/StarRocks 经 `MYSQL` 模板接入时 `START TRANSACTION READ ONLY` 不兼容场景自动回退 `probe_session`；
2. 强容错降级与事务自愈：所有可选系统视图/统计函数均带异常捕获与 PG/JDBC 事务 `rollback()` 恢复，
   绝不因权限受限或数据库小版本差异导致整个探查崩溃；
3. 全程 SQL 存证：记录每一步探查语句、耗时、行数与回退说明，前端可随时在「SQL 存证」面板透明核查；
4. 快/准双模式：默认 `fast` 模式走系统目录元数据零扫表秒出结果；按需触发 `exact` 模式执行可控有界精确统计；
5. 支持 Schema 级分区表一键扫描 (`scan_schema_partitions`) 与任意表/字段值倾斜试算 (`profile_column_distribution`)。
"""

from __future__ import annotations

import contextlib
import re
import textwrap
import time
from typing import Any, Callable, Dict, Generator, List, Optional, Sequence, Tuple

from core.platform.context import PlatformContext
from core.platform.dialects import (
    clean_identifier_input,
    format_partition_boundary_val,
    parse_dws_tabledef,
    quote_literal_str,
    validate_identifier,
)
from core.platform.driver_manager import JdbcConnectionAdapter
from core.platform.import_progress import ProgressCallback, noop_progress
from core.platform.inceptor_client import InceptorThriftClient
from core.platform.models import ConnectionProfile, TableMeta
from core.platform.query_engine import serialize_cell_value
from modules.data_explorer.partition_dialects import (
    build_column_distribution_sql,
    build_exact_partition_count_batches,
    build_partition_preview_sql,
    detect_engine_flavor,
    extract_key_names_from_expr,
    format_dws_locator_type,
    format_synthesized_partition_ddl,
    normalize_partition_strategy,
    parse_doris_show_partitions,
    parse_doris_show_tablets,
    parse_inceptor_ddl_and_describe,
    parse_inceptor_show_partitions,
    parse_mysql_family_ddl,
    qualify_table_ref,
    quote_ident_for_engine,
)
from modules.data_explorer.partition_metrics import (
    build_partition_insights,
    compute_distribution_skew,
    parse_human_size_to_bytes,
    safe_nonneg_int,
)

MAX_DISPLAY_PARTITIONS = 2000
MAX_EXACT_PARTITIONS = 120


class PartitionInspectorService:
    """跨数据库分区表、数据分布与倾斜分析核心服务."""

    def __init__(self, ctx: PlatformContext) -> None:
        self.ctx = ctx

    # =========================================================================
    # 底层只读会话与统一跨驱动查询原语
    # =========================================================================

    @contextlib.contextmanager
    def _open_readonly(
        self,
        connection_id: str,
        profile: ConnectionProfile,
        timeout_sec: int = 15,
    ) -> Generator[Any, None, None]:
        """打开硬件只读会话；仅在 Doris/StarRocks 经 MYSQL 模板拒绝 READ ONLY 事务时平滑回退 probe_session."""
        try:
            with self.ctx.connection_hub.readonly_session(connection_id, timeout_sec=timeout_sec) as conn:
                yield conn
                return
        except Exception as exc:
            msg = str(exc).lower()
            is_mysql_olap_tx_err = profile.db_type in ("MYSQL", "DORIS", "STARROCKS") and any(
                tok in msg for tok in ("read only", "transaction", "syntax error", "not support", "unsupported")
            )
            if not is_mysql_olap_tx_err:
                raise
        with self.ctx.connection_hub.probe_session(connection_id, timeout_sec=timeout_sec) as conn:
            yield conn

    @staticmethod
    def _driver_kind(conn: Any, profile: ConnectionProfile) -> str:
        if isinstance(conn, InceptorThriftClient):
            return "inceptor"
        if isinstance(conn, JdbcConnectionAdapter):
            return "jdbc"
        if profile.db_type == "SQLITE":
            return "sqlite"
        if profile.db_type in ("MYSQL", "MARIADB", "OCEANBASE", "DORIS", "STARROCKS", "TIDB"):
            return "mysql"
        return "pg"

    @staticmethod
    def _adapt_sql_placeholders(sql: str, driver_kind: str) -> str:
        """统一内部模板中的 `%s` 占位符，在 SQLite / JDBC 上自动转为 `?`."""
        if driver_kind in ("sqlite", "jdbc"):
            return sql.replace("%s", "?")
        return sql

    @staticmethod
    def _safe_rollback(conn: Any) -> None:
        try:
            if hasattr(conn, "rollback") and not getattr(conn, "autocommit", False):
                conn.rollback()
        except Exception:
            pass

    def _apply_session_timeout(self, conn: Any, driver_kind: str, timeout_sec: int) -> None:
        ms = max(2000, min(120000, int(timeout_sec) * 1000))
        if driver_kind == "pg":
            try:
                with conn.cursor() as cur:
                    cur.execute(f"SET LOCAL statement_timeout = {ms}")
                    cur.execute(f"SET LOCAL lock_timeout = {min(3000, ms)}")
            except Exception:
                self._safe_rollback(conn)
        elif driver_kind == "mysql":
            try:
                with conn.cursor() as cur:
                    cur.execute(f"SET SESSION max_execution_time = {ms}")
            except Exception:
                pass

    def _query(
        self,
        conn: Any,
        profile: ConnectionProfile,
        sql: str,
        params: Optional[Sequence[Any]] = None,
        *,
        step: str,
        audit: List[Dict[str, Any]],
        max_rows: int = MAX_DISPLAY_PARTITIONS + 1,
        timeout_sec: int = 12,
        optional: bool = False,
        note_on_fail: str = "",
    ) -> Tuple[List[str], List[List[Any]], bool]:
        """执行单条只读查询并自动记录 SQL 存证；optional=True 时失败自动回滚事务并平滑降级."""
        dk = self._driver_kind(conn, profile)
        eff_sql = self._adapt_sql_placeholders(sql, dk)
        t0 = time.perf_counter()
        try:
            cols: List[str] = []
            rows: List[List[Any]] = []
            if dk == "inceptor":
                q_cols, raw_rows, _trunc = conn.execute_query_with_meta(eff_sql, max_rows=max_rows)
                cols = [str(c.column_name or f"col_{i + 1}") for i, c in enumerate(q_cols)]
                rows = [[serialize_cell_value(cell) for cell in r] for r in raw_rows]
            elif dk == "jdbc":
                with conn.cursor() as cur:
                    cur.execute(eff_sql, params=params, timeout_sec=timeout_sec, max_rows=max_rows)
                    if cur.description:
                        cols = [str(d[0] or f"col_{i + 1}") for i, d in enumerate(cur.description)]
                        raw = cur.fetchmany(max_rows)
                        rows = [[serialize_cell_value(cell) for cell in r] for r in raw]
            else:
                self._apply_session_timeout(conn, dk, timeout_sec)
                cur = conn.cursor()
                try:
                    if params:
                        cur.execute(eff_sql, tuple(params))
                    else:
                        cur.execute(eff_sql)
                    if cur.description:
                        cols = [str(d[0] or f"col_{i + 1}") for i, d in enumerate(cur.description)]
                        raw = cur.fetchmany(max_rows)
                        rows = [[serialize_cell_value(cell) for cell in r] for r in raw]
                finally:
                    try:
                        cur.close()
                    except Exception:
                        pass

            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            audit.append(
                {
                    "step": step,
                    "sql": textwrap.dedent(eff_sql).strip(),
                    "params": [serialize_cell_value(p) for p in (params or [])],
                    "status": "ok",
                    "row_count": len(rows),
                    "elapsed_ms": elapsed_ms,
                    "note": "",
                }
            )
            return cols, rows, True
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            if dk in ("pg", "jdbc"):
                self._safe_rollback(conn)
            err_msg = str(exc).strip()[:280]
            audit.append(
                {
                    "step": step,
                    "sql": textwrap.dedent(eff_sql).strip(),
                    "params": [serialize_cell_value(p) for p in (params or [])],
                    "status": "fallback" if optional else "error",
                    "row_count": 0,
                    "elapsed_ms": elapsed_ms,
                    "note": note_on_fail or err_msg,
                }
            )
            if not optional:
                raise
            return [], [], False

    def _detect_runtime_flavor(
        self,
        conn: Any,
        profile: ConnectionProfile,
        audit: List[Dict[str, Any]],
    ) -> Dict[str, str]:
        """探测数据库运行时真实子引擎（区分 MySQL/OceanBase/Doris/StarRocks/TiDB、PG/openGauss/Kingbase 及自定义 JDBC）."""
        dk = self._driver_kind(conn, profile)
        version_text = ""
        version_comment = ""
        product_name = ""

        if dk == "jdbc":
            try:
                dbmd = conn.raw_jdbc_conn.getMetaData()
                product_name = str(dbmd.getDatabaseProductName() or "").strip()
                version_text = str(dbmd.getDatabaseProductVersion() or "").strip()
            except Exception:
                pass
        elif dk == "mysql":
            _, rows, ok = self._query(
                conn,
                profile,
                "SELECT VERSION(), @@version_comment",
                step="识别数据库引擎版本",
                audit=audit,
                max_rows=1,
                timeout_sec=5,
                optional=True,
                note_on_fail="不支持 @@version_comment，尝试回退 SELECT VERSION()",
            )
            if ok and rows:
                version_text = str(rows[0][0] or "")
                version_comment = str(rows[0][1] or "") if len(rows[0]) > 1 else ""
            else:
                _, rows2, ok2 = self._query(
                    conn,
                    profile,
                    "SELECT VERSION()",
                    step="识别数据库版本 (回退)",
                    audit=audit,
                    max_rows=1,
                    timeout_sec=5,
                    optional=True,
                )
                if ok2 and rows2:
                    version_text = str(rows2[0][0] or "")
        elif dk == "pg":
            _, rows, ok = self._query(
                conn,
                profile,
                "SELECT version()",
                step="识别数据库引擎版本",
                audit=audit,
                max_rows=1,
                timeout_sec=5,
                optional=True,
            )
            if ok and rows:
                version_text = str(rows[0][0] or "")
        elif dk == "sqlite":
            _, rows, ok = self._query(
                conn,
                profile,
                "SELECT sqlite_version()",
                step="识别 SQLite 版本",
                audit=audit,
                max_rows=1,
                timeout_sec=4,
                optional=True,
            )
            if ok and rows:
                version_text = str(rows[0][0] or "")

        return detect_engine_flavor(
            profile.db_type,
            version_text=version_text,
            version_comment=version_comment,
            jdbc_url=profile.jdbc_url,
            driver_class=profile.jdbc_driver_class,
            product_name=product_name,
        )

    def _safe_load_table_meta(
        self,
        connection_id: str,
        schema_name: str,
        table_name: str,
    ) -> Optional[TableMeta]:
        """优先读取缓存的 TableMeta（零网络开销），为界面提供列清单、主键与类型元信息."""
        try:
            cached = self.ctx.store.get_cached_table_meta(
                connection_id,
                schema_name,
                table_name,
            )
            if cached and cached.exists and cached.columns:
                return cached
        except Exception:
            pass
        return None

    # =========================================================================
    # 主入口 1：单表分区定义、数据分布与倾斜全景探查 (inspect_table)
    # =========================================================================

    def inspect_table(
        self,
        connection_id: str,
        schema_name: str,
        table_name: str,
        *,
        mode: str = "fast",
        timeout_sec: int = 15,
        exact_max_partitions: int = MAX_EXACT_PARTITIONS,
        progress_cb: ProgressCallback = noop_progress,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """执行指定表的跨库分区定义、数据分布、物理节点分布与倾斜诊断探查."""
        profile = self.ctx.connection_hub.require_profile(connection_id)
        eff_table = validate_identifier(table_name, "表名")
        eff_schema = (schema_name or profile.default_schema or "").strip()
        if not eff_schema and profile.db_type == "SQLITE":
            eff_schema = "main"
        elif not eff_schema and profile.db_type in ("DWS", "PGSQL", "KINGBASE"):
            eff_schema = "public"
        elif not eff_schema and profile.db_type == "INCEPTOR":
            eff_schema = profile.dbname or "default"
        elif not eff_schema and profile.db_type in ("MYSQL", "MARIADB", "OCEANBASE", "DORIS", "STARROCKS", "TIDB"):
            eff_schema = profile.dbname or ""

        eff_mode = "exact" if str(mode or "").strip().lower() == "exact" else "fast"
        eff_timeout = max(5, min(120, int(timeout_sec or 15)))
        eff_exact_cap = max(10, min(400, int(exact_max_partitions or MAX_EXACT_PARTITIONS)))

        t_start = time.perf_counter()
        audit: List[Dict[str, Any]] = []
        warnings: List[str] = []

        progress_cb(10, "建立只读会话", f"正在连接 {profile.name} ({profile.db_type})...", 0, 4)
        cached_meta = self._safe_load_table_meta(connection_id, eff_schema, eff_table)

        with self._open_readonly(connection_id, profile, timeout_sec=min(20, eff_timeout)) as conn:
            if cancel_check and cancel_check():
                raise RuntimeError("分区探查任务已取消")

            progress_cb(24, "识别数据库引擎", "正在探测数据库版本与分区目录能力...", 1, 4)
            flavor = self._detect_runtime_flavor(conn, profile, audit)
            family = flavor["family"]
            engine = flavor["engine"]

            progress_cb(45, "探查分区与分布", f"正在读取 {eff_table} 的分区定义与统计信息...", 2, 4)
            if family == "DWS":
                raw = self._inspect_dws(
                    conn, profile, flavor, eff_schema, eff_table, eff_mode, eff_timeout, eff_exact_cap, audit, warnings, cancel_check
                )
            elif family == "PGSQL":
                raw = self._inspect_pg_family(
                    conn, profile, flavor, eff_schema, eff_table, eff_mode, eff_timeout, eff_exact_cap, audit, warnings, cancel_check
                )
            elif family == "INCEPTOR":
                raw = self._inspect_inceptor(
                    conn, profile, flavor, eff_schema, eff_table, eff_mode, eff_timeout, audit, warnings, cancel_check
                )
            elif family == "DORIS_FAMILY":
                raw = self._inspect_doris_family(
                    conn, profile, flavor, eff_schema, eff_table, eff_mode, eff_timeout, eff_exact_cap, audit, warnings, cancel_check
                )
            elif family in ("MYSQL_FAMILY", "GBASE8A"):
                raw = self._inspect_mysql_family(
                    conn, profile, flavor, eff_schema, eff_table, eff_mode, eff_timeout, eff_exact_cap, audit, warnings, cancel_check
                )
            elif family in ("ORACLE", "DM8"):
                raw = self._inspect_oracle_dm8(
                    conn, profile, flavor, eff_schema, eff_table, eff_mode, eff_timeout, eff_exact_cap, audit, warnings, cancel_check
                )
            elif family == "DB2":
                raw = self._inspect_db2(
                    conn, profile, flavor, eff_schema, eff_table, eff_mode, eff_timeout, audit, warnings, cancel_check
                )
            elif family == "GBASE8S":
                raw = self._inspect_gbase8s(
                    conn, profile, flavor, eff_schema, eff_table, audit, warnings
                )
            elif family == "CLICKHOUSE":
                raw = self._inspect_clickhouse(
                    conn, profile, flavor, eff_schema, eff_table, audit, warnings
                )
            elif family == "SQLSERVER":
                raw = self._inspect_sqlserver(
                    conn, profile, flavor, eff_schema, eff_table, audit, warnings
                )
            elif family == "SQLITE":
                raw = self._inspect_sqlite(
                    conn, profile, flavor, eff_schema, eff_table, cached_meta, audit, warnings
                )
            else:
                raw = self._inspect_generic_jdbc(
                    conn, profile, flavor, eff_schema, eff_table, cached_meta, eff_mode, eff_timeout, audit, warnings
                )

        if cancel_check and cancel_check():
            raise RuntimeError("分区探查任务已取消")

        progress_cb(82, "计算倾斜指标", "正在计算分区倾斜指数、分布占比与健康评级...", 3, 4)

        actual_schema = raw.get("schema_name") or eff_schema
        actual_table = raw.get("table_name") or eff_table
        partitions: List[Dict[str, Any]] = list(raw.get("partitions") or [])
        nodes: List[Dict[str, Any]] = list(raw.get("nodes") or [])
        definition: Dict[str, Any] = dict(raw.get("definition") or {})
        stats_source = str(raw.get("stats_source") or ("exact" if eff_mode == "exact" else "catalog"))
        truncated_partitions = bool(raw.get("truncated_partitions", False))

        # 补充标准化策略标签
        strat_code, strat_label = normalize_partition_strategy(definition.get("partition_strategy") or "NONE")
        definition["partition_strategy"] = strat_code
        definition["partition_strategy_label"] = strat_label
        sub_code, sub_label = normalize_partition_strategy(definition.get("subpartition_strategy") or "NONE")
        definition["subpartition_strategy"] = sub_code
        definition["subpartition_strategy_label"] = sub_label

        is_partitioned = bool(raw.get("is_partitioned", False) or strat_code != "NONE" or len(partitions) > 0)

        # 补充预览 SQL 与叶子标记
        for idx, p in enumerate(partitions, start=1):
            p.setdefault("ordinal", idx)
            p.setdefault("subpartition_name", "")
            p.setdefault("parent_partition", "")
            p.setdefault("level", 1)
            p.setdefault("boundary", "-")
            p.setdefault("row_count", 0)
            p.setdefault("size_bytes", None)
            p.setdefault("index_bytes", None)
            p.setdefault("tablespace", "-")
            p["preview_sql"] = build_partition_preview_sql(
                profile.db_type,
                engine,
                actual_schema,
                actual_table,
                p,
                limit=200,
            )

        # 计算分区间倾斜（优先以行数为主指标；若行数为 0 但容量有值，则以容量为主指标）
        leaf_partitions = [p for p in partitions if not p.get("is_intermediate")]
        has_row_signal = any(int(p.get("row_count") or 0) > 0 for p in leaf_partitions)
        has_size_signal = any((p.get("size_bytes") or 0) > 0 for p in leaf_partitions)
        primary_metric_key = "row_count" if (has_row_signal or not has_size_signal) else "size_bytes"
        stats_reliable = bool(
            stats_source == "exact"
            or has_row_signal
            or has_size_signal
            or (raw.get("table_row_count") == 0 and raw.get("table_row_count_exact"))
        )

        row_skew, enriched_by_rows = compute_distribution_skew(
            leaf_partitions,
            value_key="row_count",
            name_key="partition_name",
            stats_reliable=bool(stats_source == "exact" or has_row_signal),
            is_mpp_node=False,
        )
        size_skew, enriched_by_size = compute_distribution_skew(
            leaf_partitions,
            value_key="size_bytes",
            name_key="partition_name",
            stats_reliable=has_size_signal,
            is_mpp_node=False,
        )
        primary_skew = row_skew if primary_metric_key == "row_count" else size_skew
        primary_enriched = enriched_by_rows if primary_metric_key == "row_count" else enriched_by_size

        # 写回增强字段到 partitions 列表
        by_ord = {p.get("ordinal"): p for p in primary_enriched}
        final_partitions: List[Dict[str, Any]] = []
        for p in partitions:
            if p.get("is_intermediate"):
                cp = dict(p)
                cp.setdefault("share_pct", 0.0)
                cp.setdefault("ratio_to_avg", 0.0)
                cp.setdefault("deviation_pct", 0.0)
                cp.setdefault("status_tag", "parent")
                cp.setdefault("status_label", "父分区")
                final_partitions.append(cp)
            else:
                final_partitions.append(by_ord.get(p.get("ordinal"), p))

        # 计算 MPP 物理节点/分桶倾斜（DWS DN / Doris·StarRocks BE / TiDB Store / OB Server）
        node_skew: Optional[Dict[str, Any]] = None
        enriched_nodes: List[Dict[str, Any]] = []
        if nodes:
            node_has_rows = any(int(nd.get("row_count") or 0) > 0 for nd in nodes)
            node_has_size = any(int(nd.get("size_bytes") or 0) > 0 for nd in nodes)
            node_metric_key = "row_count" if (node_has_rows and eff_mode == "exact") or (node_has_rows and not node_has_size) else "size_bytes"
            node_skew, enriched_nodes = compute_distribution_skew(
                nodes,
                value_key=node_metric_key,
                name_key="node_name",
                stats_reliable=bool(node_has_rows or node_has_size),
                is_mpp_node=True,
            )

        # 整理表列元数据（供前端分区键类型显示与「字段倾斜试算」下拉框）
        columns_info: List[Dict[str, Any]] = []
        if cached_meta and cached_meta.columns:
            for c in cached_meta.columns:
                columns_info.append(
                    {
                        "column_name": c.column_name,
                        "data_type": c.data_type,
                        "is_primary_key": bool(c.is_primary_key),
                        "column_comment": c.column_comment or "",
                    }
                )
        elif raw.get("columns"):
            columns_info = list(raw["columns"])

        # 若原始 DDL 缺失则自动合成清晰分区定义摘要
        raw_ddl = str(raw.get("raw_ddl") or (cached_meta.raw_ddl if cached_meta else "") or "").strip()
        if not raw_ddl:
            raw_ddl = format_synthesized_partition_ddl(
                schema_name=actual_schema,
                table_name=actual_table,
                engine_label=flavor["label"],
                definition=definition,
                partitions=final_partitions,
            )

        total_rows = int(raw.get("table_row_count") or 0)
        if leaf_partitions:
            part_row_sum = sum(int(p.get("row_count") or 0) for p in leaf_partitions)
            if stats_source == "exact" or part_row_sum > total_rows:
                total_rows = part_row_sum

        total_bytes = raw.get("table_total_bytes")
        if leaf_partitions and (total_bytes is None or total_bytes == 0):
            part_bytes_sum = sum(int(p.get("size_bytes") or 0) for p in leaf_partitions if p.get("size_bytes") is not None)
            if part_bytes_sum > 0:
                total_bytes = part_bytes_sum

        insights = build_partition_insights(
            is_partitioned=is_partitioned,
            engine_label=flavor["label"],
            stats_source=stats_source,
            partition_metrics=primary_skew,
            node_metrics=node_skew,
            truncated_partitions=truncated_partitions,
        )

        # 推荐用于字段倾斜试算的默认列（分布键 > 分区键 > 主键 > 首列）
        suggested_column = ""
        for cand_list in (
            definition.get("distribute_keys") or [],
            definition.get("partition_keys") or [],
            [c["column_name"] for c in columns_info if c.get("is_primary_key")],
            [c["column_name"] for c in columns_info],
        ):
            if cand_list:
                suggested_column = str(cand_list[0])
                break

        elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
        progress_cb(100, "探查完成", f"已完成 {actual_schema}.{actual_table} 分区与倾斜分析", 4, 4)

        return {
            "connection_id": connection_id,
            "connection_name": profile.name,
            "db_type": profile.db_type,
            "engine": engine,
            "engine_label": flavor["label"],
            "engine_version": flavor.get("version_short") or "",
            "schema_name": actual_schema,
            "table_name": actual_table,
            "is_partitioned": is_partitioned,
            "mode": eff_mode,
            "stats_source": stats_source,
            "supports_exact_mode": bool(raw.get("supports_exact_mode", is_partitioned)),
            "supports_node_distribution": bool(raw.get("supports_node_distribution", False)),
            "node_unit_label": str(raw.get("node_unit_label") or "存储节点"),
            "truncated_partitions": truncated_partitions,
            "summary": {
                "partition_count": len(leaf_partitions),
                "total_entries": len(final_partitions),
                "subpartition_count": sum(1 for p in leaf_partitions if p.get("subpartition_name") or int(p.get("level") or 1) > 1),
                "empty_partition_count": int(primary_skew.get("empty_count") or 0),
                "total_rows": total_rows,
                "total_bytes": total_bytes,
                "has_row_stats": bool(has_row_signal or stats_source == "exact"),
                "has_size_stats": bool(has_size_signal),
                "primary_metric_key": primary_metric_key,
                "stats_reliable": stats_reliable,
            },
            "definition": definition,
            "skew": {
                "primary": primary_skew,
                "by_rows": row_skew,
                "by_size": size_skew,
                "by_nodes": node_skew,
            },
            "partitions": final_partitions,
            "nodes": enriched_nodes,
            "columns": columns_info,
            "suggested_profile_column": suggested_column,
            "raw_ddl": raw_ddl,
            "insights": insights,
            "warnings": warnings,
            "sql_audit": audit,
            "elapsed_ms": elapsed_ms,
        }

    # =========================================================================
    # 主入口 2：单字段数据分布与倾斜试算 (profile_column_distribution)
    # =========================================================================

    def profile_column_distribution(
        self,
        connection_id: str,
        schema_name: str,
        table_name: str,
        column_name: str,
        *,
        where_clause: str = "",
        top_n: int = 30,
        timeout_sec: int = 15,
        progress_cb: ProgressCallback = noop_progress,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """对任意表的指定字段执行只读 Top-N 频次分布与倾斜试算（适用于未分区表、SQLite 或分布键/分区键评估）."""
        profile = self.ctx.connection_hub.require_profile(connection_id)
        eff_table = validate_identifier(table_name, "表名")
        eff_col = validate_identifier(column_name, "分析字段")
        eff_schema = (schema_name or profile.default_schema or "").strip()
        if not eff_schema and profile.db_type == "SQLITE":
            eff_schema = "main"
        eff_timeout = max(5, min(120, int(timeout_sec or 15)))
        cap = max(5, min(200, int(top_n or 30)))

        t0 = time.perf_counter()
        audit: List[Dict[str, Any]] = []
        progress_cb(15, "建立只读会话", f"正在对 {eff_table}.{eff_col} 执行分布与倾斜分析...", 0, 3)

        with self._open_readonly(connection_id, profile, timeout_sec=min(20, eff_timeout)) as conn:
            if cancel_check and cancel_check():
                raise RuntimeError("字段分布分析已取消")
            flavor = self._detect_runtime_flavor(conn, profile, audit)
            summary_sql, top_sql = build_column_distribution_sql(
                profile.db_type,
                flavor["engine"],
                eff_schema,
                eff_table,
                eff_col,
                where_clause=where_clause,
                top_n=cap,
            )

            progress_cb(45, "统计基数与空值", "正在统计总行数、非空行数与去重基数...", 1, 3)
            _, s_rows, ok_s = self._query(
                conn,
                profile,
                summary_sql,
                step=f"字段基数汇总 ({eff_col})",
                audit=audit,
                max_rows=1,
                timeout_sec=eff_timeout,
                optional=True,
            )
            total_rows = safe_nonneg_int(s_rows[0][0]) if (ok_s and s_rows and len(s_rows[0]) > 0) else None
            non_null_rows = safe_nonneg_int(s_rows[0][1]) if (ok_s and s_rows and len(s_rows[0]) > 1) else None
            distinct_cnt = safe_nonneg_int(s_rows[0][2]) if (ok_s and s_rows and len(s_rows[0]) > 2) else None

            if cancel_check and cancel_check():
                raise RuntimeError("字段分布分析已取消")

            progress_cb(72, "采集热点值分布", f"正在统计 Top {cap} 高频取值...", 2, 3)
            _, t_rows, _ = self._query(
                conn,
                profile,
                top_sql,
                step=f"字段 Top {cap} 倾斜分布 ({eff_col})",
                audit=audit,
                max_rows=cap,
                timeout_sec=eff_timeout,
                optional=False,
            )

        buckets: List[Dict[str, Any]] = []
        top_sum = 0
        for idx, r in enumerate(t_rows, start=1):
            raw_v = r[0] if len(r) > 0 else None
            cnt = safe_nonneg_int(r[1] if len(r) > 1 else 0) or 0
            label = "NULL" if raw_v is None else (str(raw_v) if str(raw_v) != "" else "(空字符串)")
            top_sum += cnt
            buckets.append(
                {
                    "ordinal": idx,
                    "partition_name": label,
                    "value": raw_v,
                    "is_null": raw_v is None,
                    "row_count": cnt,
                }
            )

        eff_total = total_rows if total_rows is not None else top_sum
        null_rows = max(0, (eff_total - non_null_rows)) if (non_null_rows is not None) else 0
        null_pct = round((null_rows / float(eff_total)) * 100.0, 2) if eff_total > 0 else 0.0
        cardinality_pct = round((distinct_cnt / float(eff_total)) * 100.0, 2) if (distinct_cnt is not None and eff_total > 0) else 0.0
        other_rows = max(0, eff_total - top_sum)

        skew_metrics, enriched_buckets = compute_distribution_skew(
            buckets,
            value_key="row_count",
            name_key="partition_name",
            stats_reliable=True,
            is_mpp_node=False,
        )
        # 占比按全表总行数重新校准，避免仅 Top-N 之和被放大到 100%
        if eff_total > 0:
            for b in enriched_buckets:
                b["global_share_pct"] = round((int(b["row_count"]) / float(eff_total)) * 100.0, 2)
            skew_metrics["top1_global_share_pct"] = (
                enriched_buckets[0]["global_share_pct"] if enriched_buckets else 0.0
            )
            skew_metrics["top_n_coverage_pct"] = round((top_sum / float(eff_total)) * 100.0, 2)
        else:
            skew_metrics["top1_global_share_pct"] = 0.0
            skew_metrics["top_n_coverage_pct"] = 0.0

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        progress_cb(100, "分析完成", f"已完成字段 {eff_col} 的分布与倾斜评估", 3, 3)
        return {
            "connection_id": connection_id,
            "schema_name": eff_schema,
            "table_name": eff_table,
            "column_name": eff_col,
            "where_clause": where_clause.strip(),
            "total_rows": eff_total,
            "non_null_rows": non_null_rows if non_null_rows is not None else eff_total,
            "null_rows": null_rows,
            "null_pct": null_pct,
            "distinct_count": distinct_cnt if distinct_cnt is not None else len(buckets),
            "cardinality_pct": cardinality_pct,
            "other_rows": other_rows,
            "top_n": cap,
            "buckets": enriched_buckets,
            "skew": skew_metrics,
            "sql_audit": audit,
            "elapsed_ms": elapsed_ms,
        }

    # =========================================================================
    # 主入口 3：Schema 级分区表快速发现 (scan_schema_partitions)
    # =========================================================================

    def scan_schema_partitions(
        self,
        connection_id: str,
        schema_name: str = "",
        *,
        limit: int = 200,
        progress_cb: ProgressCallback = noop_progress,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """快速扫描指定 Schema 下的全部分区表清单（走轻量系统目录，毫秒级返回）."""
        profile = self.ctx.connection_hub.require_profile(connection_id)
        eff_schema = (schema_name or profile.default_schema or "").strip()
        if not eff_schema and profile.db_type in ("DWS", "PGSQL", "KINGBASE"):
            eff_schema = "public"
        elif not eff_schema and profile.db_type in ("MYSQL", "MARIADB", "OCEANBASE", "DORIS", "STARROCKS", "TIDB"):
            eff_schema = profile.dbname or ""
        elif not eff_schema and profile.db_type == "INCEPTOR":
            eff_schema = profile.dbname or "default"
        elif not eff_schema and profile.db_type == "SQLITE":
            eff_schema = "main"

        cap = max(10, min(500, int(limit or 200)))
        t0 = time.perf_counter()
        audit: List[Dict[str, Any]] = []
        tables: List[Dict[str, Any]] = []
        note = ""

        progress_cb(20, "连接数据源", f"正在扫描 {profile.name} 的分区表目录...", 0, 2)

        with self._open_readonly(connection_id, profile, timeout_sec=12) as conn:
            if cancel_check and cancel_check():
                raise RuntimeError("扫描已取消")
            flavor = self._detect_runtime_flavor(conn, profile, audit)
            family = flavor["family"]

            if family == "SQLITE":
                note = "SQLite 不支持原生分区表，可直接点选任意表进行字段分布与倾斜分析"
            elif family == "DWS":
                _, rows, ok = self._query(
                    conn,
                    profile,
                    f"""
                    SELECT n.nspname, c.relname,
                           COALESCE(pm.partstrategy::text, 'r') AS strategy,
                           COUNT(pc.oid) AS part_cnt,
                           GREATEST(0, COALESCE(SUM(pc.reltuples), COALESCE(c.reltuples, 0)))::bigint AS est_rows
                    FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    JOIN pg_catalog.pg_partition pc ON pc.parentid = c.oid AND pc.parttype = 'p'
                    LEFT JOIN pg_catalog.pg_partition pm ON pm.parentid = c.oid AND pm.parttype = 'r'
                    WHERE n.nspname = %s AND c.relkind = 'r'
                    GROUP BY n.nspname, c.relname, c.oid, c.reltuples, pm.partstrategy
                    ORDER BY part_cnt DESC, c.relname ASC
                    LIMIT {cap}
                    """,
                    (eff_schema,),
                    step="扫描 DWS 分区表 (pg_partition)",
                    audit=audit,
                    max_rows=cap,
                    optional=True,
                )
                if ok:
                    for r in rows:
                        code, lbl = normalize_partition_strategy(str(r[2] or "r"))
                        tables.append(
                            {
                                "schema_name": str(r[0]),
                                "table_name": str(r[1]),
                                "partition_strategy": code,
                                "partition_strategy_label": lbl,
                                "partition_count": safe_nonneg_int(r[3]) or 0,
                                "est_rows": safe_nonneg_int(r[4]) or 0,
                                "total_bytes": None,
                            }
                        )
            elif family == "PGSQL":
                _, rows, ok = self._query(
                    conn,
                    profile,
                    f"""
                    SELECT n.nspname, c.relname,
                           COALESCE(pt.partstrat::text, 'r') AS strategy,
                           COUNT(i.inhrelid) AS part_cnt,
                           GREATEST(0, COALESCE(SUM(child.reltuples), 0))::bigint AS est_rows
                    FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    JOIN pg_catalog.pg_partitioned_table pt ON pt.partrelid = c.oid
                    LEFT JOIN pg_catalog.pg_inherits i ON i.inhparent = c.oid
                    LEFT JOIN pg_catalog.pg_class child ON child.oid = i.inhrelid
                    WHERE n.nspname = %s AND c.relkind = 'p'
                    GROUP BY n.nspname, c.relname, pt.partstrat
                    ORDER BY part_cnt DESC, c.relname ASC
                    LIMIT {cap}
                    """,
                    (eff_schema,),
                    step="扫描 PostgreSQL 声明式分区表",
                    audit=audit,
                    max_rows=cap,
                    optional=True,
                )
                if ok and rows:
                    for r in rows:
                        code, lbl = normalize_partition_strategy(str(r[2] or "r"))
                        tables.append(
                            {
                                "schema_name": str(r[0]),
                                "table_name": str(r[1]),
                                "partition_strategy": code,
                                "partition_strategy_label": lbl,
                                "partition_count": safe_nonneg_int(r[3]) or 0,
                                "est_rows": safe_nonneg_int(r[4]) or 0,
                                "total_bytes": None,
                            }
                        )
                elif not ok:
                    # openGauss 回退 pg_partition
                    _, rows_og, ok_og = self._query(
                        conn,
                        profile,
                        f"""
                        SELECT n.nspname, c.relname,
                               COALESCE(pm.partstrategy::text, 'r') AS strategy,
                               COUNT(pc.oid) AS part_cnt,
                               GREATEST(0, COALESCE(SUM(pc.reltuples), 0))::bigint AS est_rows
                        FROM pg_catalog.pg_class c
                        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                        JOIN pg_catalog.pg_partition pc ON pc.parentid = c.oid AND pc.parttype = 'p'
                        LEFT JOIN pg_catalog.pg_partition pm ON pm.parentid = c.oid AND pm.parttype = 'r'
                        WHERE n.nspname = %s AND c.relkind = 'r'
                        GROUP BY n.nspname, c.relname, pm.partstrategy
                        ORDER BY part_cnt DESC, c.relname ASC
                        LIMIT {cap}
                        """,
                        (eff_schema,),
                        step="扫描 openGauss 分区表 (pg_partition 回退)",
                        audit=audit,
                        max_rows=cap,
                        optional=True,
                    )
                    if ok_og:
                        for r in rows_og:
                            code, lbl = normalize_partition_strategy(str(r[2] or "r"))
                            tables.append(
                                {
                                    "schema_name": str(r[0]),
                                    "table_name": str(r[1]),
                                    "partition_strategy": code,
                                    "partition_strategy_label": lbl,
                                    "partition_count": safe_nonneg_int(r[3]) or 0,
                                    "est_rows": safe_nonneg_int(r[4]) or 0,
                                    "total_bytes": None,
                                }
                            )
            elif family in ("MYSQL_FAMILY", "GBASE8A", "DORIS_FAMILY"):
                _, rows, ok = self._query(
                    conn,
                    profile,
                    f"""
                    SELECT TABLE_SCHEMA, TABLE_NAME,
                           MAX(PARTITION_METHOD) AS strategy,
                           COUNT(*) AS part_cnt,
                           SUM(COALESCE(TABLE_ROWS, 0)) AS est_rows,
                           SUM(COALESCE(DATA_LENGTH, 0) + COALESCE(INDEX_LENGTH, 0)) AS total_bytes
                    FROM information_schema.PARTITIONS
                    WHERE TABLE_SCHEMA = %s AND PARTITION_NAME IS NOT NULL
                    GROUP BY TABLE_SCHEMA, TABLE_NAME
                    ORDER BY part_cnt DESC, TABLE_NAME ASC
                    LIMIT {cap}
                    """,
                    (eff_schema,),
                    step="扫描分区表 (information_schema.PARTITIONS)",
                    audit=audit,
                    max_rows=cap,
                    optional=True,
                )
                if ok and rows:
                    for r in rows:
                        code, lbl = normalize_partition_strategy(str(r[2] or ""))
                        tables.append(
                            {
                                "schema_name": str(r[0]),
                                "table_name": str(r[1]),
                                "partition_strategy": code,
                                "partition_strategy_label": lbl,
                                "partition_count": safe_nonneg_int(r[3]) or 0,
                                "est_rows": safe_nonneg_int(r[4]) or 0,
                                "total_bytes": safe_nonneg_int(r[5]),
                            }
                        )
                elif family == "DORIS_FAMILY":
                    note = "部分 Doris / StarRocks 版本不填充 information_schema.PARTITIONS，请从左侧目录树直接点选目标表查看分区与 Tablet 分布"
            elif family in ("ORACLE", "DM8"):
                _, rows, ok = self._query(
                    conn,
                    profile,
                    """
                    SELECT OWNER, TABLE_NAME, PARTITIONING_TYPE, PARTITION_COUNT
                    FROM ALL_PART_TABLES
                    WHERE UPPER(OWNER) = UPPER(%s)
                    ORDER BY PARTITION_COUNT DESC, TABLE_NAME ASC
                    """,
                    (eff_schema,),
                    step="扫描 Oracle/DM8 分区表 (ALL_PART_TABLES)",
                    audit=audit,
                    max_rows=cap,
                    optional=True,
                )
                if ok:
                    for r in rows:
                        code, lbl = normalize_partition_strategy(str(r[2] or ""))
                        tables.append(
                            {
                                "schema_name": str(r[0]),
                                "table_name": str(r[1]),
                                "partition_strategy": code,
                                "partition_strategy_label": lbl,
                                "partition_count": safe_nonneg_int(r[3]) or 0,
                                "est_rows": None,
                                "total_bytes": None,
                            }
                        )
            elif family == "DB2":
                _, rows, ok = self._query(
                    conn,
                    profile,
                    f"""
                    SELECT TABSCHEMA, TABNAME, COUNT(*) AS PART_CNT
                    FROM SYSCAT.DATAPARTITIONS
                    WHERE UPPER(TABSCHEMA) = UPPER(%s)
                    GROUP BY TABSCHEMA, TABNAME
                    HAVING COUNT(*) > 1
                    ORDER BY PART_CNT DESC, TABNAME ASC
                    FETCH FIRST {cap} ROWS ONLY
                    """,
                    (eff_schema,),
                    step="扫描 Db2 分区表 (SYSCAT.DATAPARTITIONS)",
                    audit=audit,
                    max_rows=cap,
                    optional=True,
                )
                if ok:
                    for r in rows:
                        tables.append(
                            {
                                "schema_name": str(r[0]).strip(),
                                "table_name": str(r[1]).strip(),
                                "partition_strategy": "RANGE",
                                "partition_strategy_label": "RANGE 范围分区",
                                "partition_count": safe_nonneg_int(r[2]) or 0,
                                "est_rows": None,
                                "total_bytes": None,
                            }
                        )
            elif family == "CLICKHOUSE":
                _, rows, ok = self._query(
                    conn,
                    profile,
                    f"""
                    SELECT database, table, COUNT(DISTINCT partition) AS part_cnt,
                           SUM(rows) AS total_rows, SUM(bytes_on_disk) AS total_bytes
                    FROM system.parts
                    WHERE active = 1 AND database = %s
                    GROUP BY database, table
                    ORDER BY part_cnt DESC, table ASC
                    LIMIT {cap}
                    """,
                    (eff_schema,),
                    step="扫描 ClickHouse 分区表 (system.parts)",
                    audit=audit,
                    max_rows=cap,
                    optional=True,
                )
                if ok:
                    for r in rows:
                        tables.append(
                            {
                                "schema_name": str(r[0]),
                                "table_name": str(r[1]),
                                "partition_strategy": "CUSTOM",
                                "partition_strategy_label": "MergeTree 分区",
                                "partition_count": safe_nonneg_int(r[2]) or 0,
                                "est_rows": safe_nonneg_int(r[3]) or 0,
                                "total_bytes": safe_nonneg_int(r[4]),
                            }
                        )
            elif family == "SQLSERVER":
                _, rows, ok = self._query(
                    conn,
                    profile,
                    f"""
                    SELECT TOP {cap} s.name, t.name, COUNT(DISTINCT p.partition_number) AS part_cnt,
                           SUM(p.rows) AS total_rows
                    FROM sys.tables t
                    JOIN sys.schemas s ON s.schema_id = t.schema_id
                    JOIN sys.partitions p ON p.object_id = t.object_id AND p.index_id IN (0, 1)
                    WHERE s.name = %s
                    GROUP BY s.name, t.name
                    HAVING COUNT(DISTINCT p.partition_number) > 1
                    ORDER BY part_cnt DESC, t.name ASC
                    """,
                    (eff_schema,),
                    step="扫描 SQL Server 分区表 (sys.partitions)",
                    audit=audit,
                    max_rows=cap,
                    optional=True,
                )
                if ok:
                    for r in rows:
                        tables.append(
                            {
                                "schema_name": str(r[0]),
                                "table_name": str(r[1]),
                                "partition_strategy": "RANGE",
                                "partition_strategy_label": "RANGE 范围分区",
                                "partition_count": safe_nonneg_int(r[2]) or 0,
                                "est_rows": safe_nonneg_int(r[3]) or 0,
                                "total_bytes": None,
                            }
                        )
            elif family == "INCEPTOR":
                # 优先从已缓存元数据识别 Inceptor 分区表，避免对整个库批量发数百次 DESCRIBE FORMATTED
                cached_tree = self.ctx.metadata_hub.get_cached_catalog(connection_id)
                for item in (cached_tree.get("tables") or []):
                    if eff_schema and str(item.get("schema_name") or "").lower() != eff_schema.lower():
                        continue
                    pk = item.get("partition_keys") or []
                    pc = str(item.get("partition_clause") or "")
                    if pk or pc:
                        strat = "RANGE" if "RANGE" in pc.upper() else ("LIST" if "LIST" in pc.upper() else ("MULTI_LEVEL" if len(pk) > 1 else "SINGLE_VALUE"))
                        code, lbl = normalize_partition_strategy(strat)
                        tables.append(
                            {
                                "schema_name": str(item.get("schema_name") or eff_schema),
                                "table_name": str(item.get("table_name") or ""),
                                "partition_strategy": code,
                                "partition_strategy_label": lbl,
                                "partition_count": None,
                                "est_rows": safe_nonneg_int(item.get("row_count")),
                                "total_bytes": None,
                                "partition_keys": list(pk),
                            }
                        )
                if not tables:
                    note = "Inceptor / Hive 未提供单条系统表列出所有分区表，可从左侧目录树直接点选表查看分区详情"
            else:
                note = "当前数据源请从左侧目录树直接点选目标表查看分区与数据分布"

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        progress_cb(100, "扫描完成", f"共发现 {len(tables)} 张分区表", 2, 2)
        return {
            "connection_id": connection_id,
            "schema_name": eff_schema,
            "engine": flavor["engine"],
            "engine_label": flavor["label"],
            "tables": tables,
            "total": len(tables),
            "note": note,
            "sql_audit": audit,
            "elapsed_ms": elapsed_ms,
        }

    # =========================================================================
    # 引擎专属探查器 1：华为云 GaussDB(DWS)
    # =========================================================================

    def _inspect_dws(
        self,
        conn: Any,
        profile: ConnectionProfile,
        flavor: Dict[str, str],
        schema_name: str,
        table_name: str,
        mode: str,
        timeout_sec: int,
        exact_max_partitions: int,
        audit: List[Dict[str, Any]],
        warnings: List[str],
        cancel_check: Optional[Callable[[], bool]],
    ) -> Dict[str, Any]:
        # 1. 表基础 OID 与大小
        _, t_rows, ok = self._query(
            conn,
            profile,
            """
            SELECT c.oid, n.nspname, c.relname, c.relkind::text,
                   COALESCE(c.parttype::text, 'n') AS parttype,
                   GREATEST(0, COALESCE(c.reltuples, 0))::bigint AS reltuples,
                   GREATEST(0, COALESCE(c.relpages, 0))::bigint AS relpages,
                   COALESCE(array_to_string(c.reloptions, ','), '') AS reloptions,
                   pg_catalog.pg_table_size(c.oid)::bigint AS table_bytes,
                   pg_catalog.pg_total_relation_size(c.oid)::bigint AS total_bytes
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s AND c.relname = %s
            LIMIT 1
            """,
            (schema_name, table_name),
            step="探测 DWS 表元数据与总容量",
            audit=audit,
            max_rows=1,
            timeout_sec=min(8, timeout_sec),
            optional=True,
            note_on_fail="pg_table_size 或 parttype 探测受限，回退精简 pg_class 查询",
        )
        if not ok:
            _, t_rows, _ = self._query(
                conn,
                profile,
                """
                SELECT c.oid, n.nspname, c.relname, c.relkind::text,
                       'n' AS parttype,
                       GREATEST(0, COALESCE(c.reltuples, 0))::bigint AS reltuples,
                       GREATEST(0, COALESCE(c.relpages, 0))::bigint AS relpages,
                       COALESCE(array_to_string(c.reloptions, ','), '') AS reloptions,
                       NULL AS table_bytes,
                       NULL AS total_bytes
                FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = %s AND c.relname = %s
                LIMIT 1
                """,
                (schema_name, table_name),
                step="探测 DWS 表基础元数据 (回退)",
                audit=audit,
                max_rows=1,
                timeout_sec=min(8, timeout_sec),
                optional=False,
            )
        if not t_rows:
            raise LookupError(f"未在数据源中查到表 {schema_name}.{table_name}")

        tr = t_rows[0]
        rel_oid = int(tr[0])
        actual_schema = str(tr[1])
        actual_table = str(tr[2])
        rel_parttype = str(tr[4] or "n").strip().lower()
        table_est_rows = safe_nonneg_int(tr[5]) or 0
        rel_pages = safe_nonneg_int(tr[6]) or 0
        reloptions = str(tr[7] or "")
        total_bytes = safe_nonneg_int(tr[9]) or safe_nonneg_int(tr[8]) or (rel_pages * 8192 if rel_pages > 0 else None)
        orientation = "COLUMN (列存)" if ("orientation=column" in reloptions.lower() or "orc" in reloptions.lower()) else "ROW (行存)"

        # 2. DDL 与分布/分区定义
        raw_ddl = ""
        parsed_ddl: Dict[str, Any] = {}
        _, d_rows, ok_d = self._query(
            conn,
            profile,
            "SELECT pg_catalog.pg_get_tabledef(%s)",
            (rel_oid,),
            step="读取 DWS 建表定义 (pg_get_tabledef)",
            audit=audit,
            max_rows=1,
            timeout_sec=min(8, timeout_sec),
            optional=True,
        )
        if ok_d and d_rows and d_rows[0] and d_rows[0][0]:
            raw_ddl = str(d_rows[0][0]).strip()
            parsed_ddl = parse_dws_tabledef(raw_ddl)

        dist_strategy = ""
        dist_keys: List[str] = list(parsed_ddl.get("distribute_keys") or [])
        dist_clause = str(parsed_ddl.get("distribute_clause") or "")
        node_group = ""

        _, xc_rows, ok_xc = self._query(
            conn,
            profile,
            """
            SELECT xc.pclocatortype::text,
                   COALESCE(pg_catalog.getdistributekey(xc.pcrelid), '') AS dist_key,
                   COALESCE(xc.pgroup::text, '') AS node_group
            FROM pg_catalog.pgxc_class xc
            WHERE xc.pcrelid = %s
            LIMIT 1
            """,
            (rel_oid,),
            step="读取 DWS 分布策略 (pgxc_class)",
            audit=audit,
            max_rows=1,
            timeout_sec=min(6, timeout_sec),
            optional=True,
        )
        if ok_xc and xc_rows:
            loc_code = str(xc_rows[0][0] or "").strip()
            dist_strategy = format_dws_locator_type(loc_code)
            if not dist_keys and xc_rows[0][1]:
                dist_keys = [clean_identifier_input(k) for k in str(xc_rows[0][1]).split(",") if clean_identifier_input(k)]
            node_group = str(xc_rows[0][2] or "").strip()
            if not dist_clause and dist_strategy:
                dist_clause = f"DISTRIBUTE BY {dist_strategy}({', '.join(dist_keys)})" if dist_keys else f"DISTRIBUTE BY {dist_strategy}"

        # 3. 分区策略与子分区清单 (pg_partition)
        part_strategy = "NONE"
        part_keys: List[str] = list(parsed_ddl.get("partition_keys") or [])
        part_clause = str(parsed_ddl.get("partition_clause") or "")
        sub_strategy = "NONE"

        _, pm_rows, ok_pm = self._query(
            conn,
            profile,
            """
            SELECT COALESCE(partstrategy::text, 'n'),
                   COALESCE(interval::text, ''),
                   COALESCE(relname, '')
            FROM pg_catalog.pg_partition
            WHERE parentid = %s AND parttype = 'r'
            LIMIT 1
            """,
            (rel_oid,),
            step="探测 DWS 分区主元数据 (pg_partition)",
            audit=audit,
            max_rows=1,
            timeout_sec=min(6, timeout_sec),
            optional=True,
        )
        interval_expr = ""
        if ok_pm and pm_rows:
            raw_ps = str(pm_rows[0][0] or "n").strip().lower()
            interval_expr = str(pm_rows[0][1] or "").strip()
            part_strategy = "INTERVAL" if interval_expr else raw_ps

        partitions: List[Dict[str, Any]] = []
        truncated = False
        if rel_parttype in ("p", "s") or part_strategy not in ("NONE", "n") or part_clause:
            _, p_rows, ok_p = self._query(
                conn,
                profile,
                f"""
                SELECT p.oid, p.relname,
                       COALESCE(p.partstrategy::text, ''),
                       COALESCE(array_to_string(p.boundaries, ', '), ''),
                       GREATEST(0, COALESCE(p.reltuples, 0))::bigint,
                       GREATEST(0, COALESCE(p.relpages, 0))::bigint,
                       COALESCE(ts.spcname, 'pg_default'),
                       pg_catalog.pg_partition_size(p.parentid, p.oid)::bigint
                FROM pg_catalog.pg_partition p
                LEFT JOIN pg_catalog.pg_tablespace ts ON ts.oid = p.reltablespace
                WHERE p.parentid = %s AND p.parttype = 'p'
                ORDER BY p.oid ASC
                LIMIT {MAX_DISPLAY_PARTITIONS + 1}
                """,
                (rel_oid,),
                step="采集 DWS 分区清单与物理容量 (pg_partition_size)",
                audit=audit,
                max_rows=MAX_DISPLAY_PARTITIONS + 1,
                timeout_sec=min(12, timeout_sec),
                optional=True,
                note_on_fail="pg_partition_size 不可用或超时，回退按 relpages 估算容量",
            )
            if not ok_p:
                _, p_rows, ok_p = self._query(
                    conn,
                    profile,
                    f"""
                    SELECT p.oid, p.relname,
                           COALESCE(p.partstrategy::text, ''),
                           COALESCE(array_to_string(p.boundaries, ', '), ''),
                           GREATEST(0, COALESCE(p.reltuples, 0))::bigint,
                           GREATEST(0, COALESCE(p.relpages, 0))::bigint,
                           COALESCE(ts.spcname, 'pg_default'),
                           NULL
                    FROM pg_catalog.pg_partition p
                    LEFT JOIN pg_catalog.pg_tablespace ts ON ts.oid = p.reltablespace
                    WHERE p.parentid = %s AND p.parttype = 'p'
                    ORDER BY p.oid ASC
                    LIMIT {MAX_DISPLAY_PARTITIONS + 1}
                    """,
                    (rel_oid,),
                    step="采集 DWS 分区清单 (pg_partition 回退)",
                    audit=audit,
                    max_rows=MAX_DISPLAY_PARTITIONS + 1,
                    timeout_sec=min(10, timeout_sec),
                    optional=True,
                )
            if ok_p and p_rows:
                if len(p_rows) > MAX_DISPLAY_PARTITIONS:
                    truncated = True
                    p_rows = p_rows[:MAX_DISPLAY_PARTITIONS]
                for idx, pr in enumerate(p_rows, start=1):
                    if part_strategy in ("NONE", "n") and pr[2]:
                        part_strategy = str(pr[2])
                    raw_b = str(pr[3] or "").strip()
                    est_r = safe_nonneg_int(pr[4]) or 0
                    pgs = safe_nonneg_int(pr[5]) or 0
                    p_bytes = safe_nonneg_int(pr[7])
                    if p_bytes is None and pgs > 0:
                        p_bytes = pgs * 8192
                    partitions.append(
                        {
                            "ordinal": idx,
                            "part_oid": int(pr[0]),
                            "partition_name": str(pr[1]),
                            "subpartition_name": "",
                            "parent_partition": "",
                            "level": 1,
                            "boundary": format_partition_boundary_val(raw_b) if raw_b else "-",
                            "row_count": est_r,
                            "size_bytes": p_bytes,
                            "index_bytes": None,
                            "tablespace": str(pr[6] or "pg_default"),
                        }
                    )
                # 若为 DWS 二级复合分区表 (rel_parttype == 's')，探测子分区 (parttype = 's')
                if rel_parttype == "s" and partitions:
                    _, sp_rows, ok_sp = self._query(
                        conn,
                        profile,
                        f"""
                        SELECT sp.oid, p.relname AS parent_name, sp.relname AS sub_name,
                               COALESCE(sp.partstrategy::text, ''),
                               COALESCE(array_to_string(sp.boundaries, ', '), ''),
                               GREATEST(0, COALESCE(sp.reltuples, 0))::bigint,
                               GREATEST(0, COALESCE(sp.relpages, 0))::bigint,
                               COALESCE(ts.spcname, 'pg_default')
                        FROM pg_catalog.pg_partition p
                        JOIN pg_catalog.pg_partition sp ON sp.parentid = p.oid AND sp.parttype = 's'
                        LEFT JOIN pg_catalog.pg_tablespace ts ON ts.oid = sp.reltablespace
                        WHERE p.parentid = %s AND p.parttype = 'p'
                        ORDER BY p.oid ASC, sp.oid ASC
                        LIMIT {MAX_DISPLAY_PARTITIONS + 1}
                        """,
                        (rel_oid,),
                        step="采集 DWS 二级子分区清单 (pg_partition parttype='s')",
                        audit=audit,
                        max_rows=MAX_DISPLAY_PARTITIONS + 1,
                        timeout_sec=min(10, timeout_sec),
                        optional=True,
                    )
                    if ok_sp and sp_rows:
                        if len(sp_rows) > MAX_DISPLAY_PARTITIONS:
                            truncated = True
                            sp_rows = sp_rows[:MAX_DISPLAY_PARTITIONS]
                        expanded: List[Dict[str, Any]] = []
                        for s_idx, sr in enumerate(sp_rows, start=1):
                            if sub_strategy == "NONE" and sr[3]:
                                sub_strategy = str(sr[3])
                            s_raw_b = str(sr[4] or "").strip()
                            s_pgs = safe_nonneg_int(sr[6]) or 0
                            expanded.append(
                                {
                                    "ordinal": s_idx,
                                    "part_oid": int(sr[0]),
                                    "partition_name": str(sr[1]),
                                    "subpartition_name": str(sr[2]),
                                    "parent_partition": str(sr[1]),
                                    "level": 2,
                                    "boundary": format_partition_boundary_val(s_raw_b) if s_raw_b else "-",
                                    "row_count": safe_nonneg_int(sr[5]) or 0,
                                    "size_bytes": s_pgs * 8192 if s_pgs > 0 else None,
                                    "index_bytes": None,
                                    "tablespace": str(sr[7] or "pg_default"),
                                }
                            )
                        partitions = expanded

        # 4. DWS DataNode (DN) 物理存储分布与倾斜（零扫表秒级查询）
        nodes: List[Dict[str, Any]] = []
        if dist_strategy != "REPLICATION":
            _, dn_rows, ok_dn = self._query(
                conn,
                profile,
                "SELECT nodename, dnsize FROM pg_catalog.table_distribution(%s, %s) ORDER BY dnsize DESC",
                (actual_schema, actual_table),
                step="采集 DWS DataNode 物理存储分布 (table_distribution)",
                audit=audit,
                max_rows=512,
                timeout_sec=min(10, timeout_sec),
                optional=True,
                note_on_fail="双参 table_distribution(schema, table) 不可用，尝试单参重载",
            )
            if not ok_dn:
                _, dn_rows, ok_dn = self._query(
                    conn,
                    profile,
                    "SELECT nodename, dnsize FROM pg_catalog.table_distribution(%s) ORDER BY dnsize DESC",
                    (f"{actual_schema}.{actual_table}",),
                    step="采集 DWS DataNode 物理存储分布 (单参回退)",
                    audit=audit,
                    max_rows=512,
                    timeout_sec=min(10, timeout_sec),
                    optional=True,
                    note_on_fail="当前账号无 table_distribution 权限或非分布式表，跳过快速 DN 容量探查",
                )
            if ok_dn and dn_rows:
                for nr in dn_rows:
                    nodes.append(
                        {
                            "node_name": str(nr[0] or ""),
                            "size_bytes": safe_nonneg_int(nr[1]) or 0,
                            "row_count": 0,
                        }
                    )

        # 5. Exact 模式：分区精确计数 + 物理 DN 精确行数 (xc_node_id)
        stats_source = "catalog"
        if mode == "exact":
            if partitions:
                plan = build_exact_partition_count_batches(
                    profile.db_type,
                    flavor["engine"],
                    actual_schema,
                    actual_table,
                    partitions,
                    partition_keys=part_keys,
                    strategy=part_strategy,
                    max_partitions=exact_max_partitions,
                )
                exact_map: Dict[str, int] = {}
                any_ok = False
                for b_idx, q_sql in enumerate(plan.get("queries") or [], start=1):
                    if cancel_check and cancel_check():
                        raise RuntimeError("精确统计已取消")
                    _, e_rows, ok_e = self._query(
                        conn,
                        profile,
                        q_sql,
                        step=f"实测 DWS 分区精确行数 (批次 {b_idx}/{len(plan['queries'])})",
                        audit=audit,
                        max_rows=200,
                        timeout_sec=timeout_sec,
                        optional=True,
                    )
                    if ok_e:
                        any_ok = True
                        for er in e_rows:
                            exact_map[str(er[0])] = safe_nonneg_int(er[1]) or 0
                if any_ok:
                    stats_source = "exact"
                    for p in partitions:
                        key = f"{p['partition_name']}::{p['subpartition_name']}" if p.get("subpartition_name") else p["partition_name"]
                        if key in exact_map:
                            p["row_count"] = exact_map[key]
                    if plan.get("capped"):
                        warnings.append(f"分区数超过 {exact_max_partitions}，已仅对前 {exact_max_partitions} 个分区执行精确计数")

            if dist_strategy != "REPLICATION":
                fq = qualify_table_ref(actual_schema, actual_table, profile.db_type, flavor["engine"])
                _, xcr, ok_xcr = self._query(
                    conn,
                    profile,
                    f"""
                    SELECT COALESCE(pn.node_name, 'dn_' || t.xc_node_id::text) AS node_name,
                           t.row_cnt
                    FROM (
                      SELECT xc_node_id, COUNT(*) AS row_cnt
                      FROM {fq}
                      GROUP BY xc_node_id
                    ) t
                    LEFT JOIN pg_catalog.pgxc_node pn ON pn.node_id = t.xc_node_id
                    ORDER BY t.row_cnt DESC
                    """,
                    step="实测 DWS DataNode 精确行数分布 (xc_node_id)",
                    audit=audit,
                    max_rows=512,
                    timeout_sec=timeout_sec,
                    optional=True,
                )
                if ok_xcr and xcr:
                    if nodes:
                        by_nm = {nd["node_name"]: nd for nd in nodes}
                        for r in xcr:
                            nm = str(r[0])
                            cnt = safe_nonneg_int(r[1]) or 0
                            if nm in by_nm:
                                by_nm[nm]["row_count"] = cnt
                            else:
                                nodes.append({"node_name": nm, "size_bytes": 0, "row_count": cnt})
                    else:
                        nodes = [{"node_name": str(r[0]), "size_bytes": 0, "row_count": safe_nonneg_int(r[1]) or 0} for r in xcr]

        return {
            "schema_name": actual_schema,
            "table_name": actual_table,
            "is_partitioned": len(partitions) > 0 or part_strategy not in ("NONE", "n"),
            "stats_source": stats_source,
            "supports_exact_mode": True,
            "supports_node_distribution": dist_strategy != "REPLICATION",
            "node_unit_label": "DataNode (DN)",
            "truncated_partitions": truncated,
            "table_row_count": table_est_rows,
            "table_total_bytes": total_bytes,
            "definition": {
                "partition_strategy": part_strategy,
                "partition_keys": part_keys,
                "partition_expression": ", ".join(part_keys),
                "partition_clause": part_clause,
                "subpartition_strategy": sub_strategy,
                "subpartition_keys": [],
                "distribute_strategy": dist_strategy,
                "distribute_keys": dist_keys,
                "distribute_clause": dist_clause,
                "storage_engine": orientation,
                "node_group": node_group,
                "interval": interval_expr,
                "properties": {"reloptions": reloptions} if reloptions else {},
            },
            "partitions": partitions,
            "nodes": nodes,
            "raw_ddl": raw_ddl,
        }

    # =========================================================================
    # 引擎专属探查器 2：PostgreSQL 10+ / openGauss / KingbaseES
    # =========================================================================

    def _inspect_pg_family(
        self,
        conn: Any,
        profile: ConnectionProfile,
        flavor: Dict[str, str],
        schema_name: str,
        table_name: str,
        mode: str,
        timeout_sec: int,
        exact_max_partitions: int,
        audit: List[Dict[str, Any]],
        warnings: List[str],
        cancel_check: Optional[Callable[[], bool]],
    ) -> Dict[str, Any]:
        # openGauss 若走 pg_partition 且不具备 pg_partitioned_table，直接复用 DWS pg_partition 分支的兼容路径
        _, t_rows, _ = self._query(
            conn,
            profile,
            """
            SELECT c.oid, n.nspname, c.relname, c.relkind::text,
                   GREATEST(0, COALESCE(c.reltuples, 0))::bigint,
                   GREATEST(0, COALESCE(c.relpages, 0))::bigint,
                   COALESCE(pg_catalog.pg_table_size(c.oid), 0)::bigint,
                   COALESCE(pg_catalog.pg_total_relation_size(c.oid), 0)::bigint,
                   COALESCE(array_to_string(c.reloptions, ','), '')
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s AND c.relname = %s
            LIMIT 1
            """,
            (schema_name, table_name),
            step="探测 PostgreSQL/兼容库表基础元数据",
            audit=audit,
            max_rows=1,
            timeout_sec=min(8, timeout_sec),
            optional=False,
        )
        if not t_rows:
            raise LookupError(f"未查到表 {schema_name}.{table_name}")

        tr = t_rows[0]
        rel_oid = int(tr[0])
        actual_schema = str(tr[1])
        actual_table = str(tr[2])
        relkind = str(tr[3] or "r").strip()
        table_est_rows = safe_nonneg_int(tr[4]) or 0
        total_bytes = safe_nonneg_int(tr[7]) or safe_nonneg_int(tr[6])
        reloptions = str(tr[8] or "")

        part_strategy = "NONE"
        part_expr = ""
        part_keys: List[str] = []
        sub_strategy = "NONE"
        partitions: List[Dict[str, Any]] = []
        truncated = False

        # Branch A: PG 10+ 声明式分区 (pg_partitioned_table)
        _, pt_rows, ok_pt = self._query(
            conn,
            profile,
            """
            SELECT pt.partstrat::text,
                   pg_catalog.pg_get_partkeydef(c.oid) AS partkey_def
            FROM pg_catalog.pg_partitioned_table pt
            JOIN pg_catalog.pg_class c ON c.oid = pt.partrelid
            WHERE c.oid = %s
            LIMIT 1
            """,
            (rel_oid,),
            step="读取声明式分区策略 (pg_partitioned_table)",
            audit=audit,
            max_rows=1,
            timeout_sec=min(6, timeout_sec),
            optional=True,
        )
        if ok_pt and pt_rows:
            part_strategy = str(pt_rows[0][0] or "r")
            pk_def = str(pt_rows[0][1] or "").strip()
            m_paren = re.search(r"\((.+)\)", pk_def)
            part_expr = m_paren.group(1).strip() if m_paren else pk_def
            part_keys = extract_key_names_from_expr(part_expr)

            _, c_rows, ok_c = self._query(
                conn,
                profile,
                f"""
                WITH RECURSIVE part_tree AS (
                  SELECT c.oid,
                         n.nspname AS part_schema,
                         c.relname AS part_name,
                         c.relkind::text AS relkind,
                         1 AS lvl,
                         ''::text AS parent_name,
                         pg_catalog.pg_get_expr(c.relpartbound, c.oid) AS bound_expr,
                         GREATEST(0, COALESCE(c.reltuples, 0))::bigint AS reltuples,
                         GREATEST(0, COALESCE(c.relpages, 0))::bigint AS relpages,
                         c.reltablespace
                  FROM pg_catalog.pg_inherits i
                  JOIN pg_catalog.pg_class c ON c.oid = i.inhrelid
                  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                  WHERE i.inhparent = %s
                  UNION ALL
                  SELECT c.oid,
                         n.nspname,
                         c.relname,
                         c.relkind::text,
                         pt.lvl + 1,
                         pt.part_name,
                         pg_catalog.pg_get_expr(c.relpartbound, c.oid),
                         GREATEST(0, COALESCE(c.reltuples, 0))::bigint,
                         GREATEST(0, COALESCE(c.relpages, 0))::bigint,
                         c.reltablespace
                  FROM part_tree pt
                  JOIN pg_catalog.pg_inherits i ON i.inhparent = pt.oid
                  JOIN pg_catalog.pg_class c ON c.oid = i.inhrelid
                  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                  WHERE pt.lvl < 4
                )
                SELECT pt.oid, pt.part_schema, pt.part_name, pt.relkind, pt.lvl, pt.parent_name,
                       COALESCE(pt.bound_expr, ''),
                       GREATEST(0, COALESCE(NULLIF(st.n_live_tup, 0), pt.reltuples, 0))::bigint AS est_rows,
                       COALESCE(st.n_dead_tup, 0)::bigint AS dead_rows,
                       CASE WHEN pt.relkind = 'p' THEN 0 ELSE COALESCE(pg_catalog.pg_table_size(pt.oid), 0)::bigint END AS data_bytes,
                       CASE WHEN pt.relkind = 'p' THEN 0 ELSE COALESCE(pg_catalog.pg_total_relation_size(pt.oid), 0)::bigint END AS total_bytes,
                       COALESCE(ts.spcname, 'pg_default') AS tablespace_name,
                       COALESCE(st.last_analyze::text, st.last_autoanalyze::text, '') AS last_analyzed
                FROM part_tree pt
                LEFT JOIN pg_catalog.pg_stat_user_tables st ON st.relid = pt.oid
                LEFT JOIN pg_catalog.pg_tablespace ts ON ts.oid = pt.reltablespace
                ORDER BY pt.lvl ASC, pt.part_name ASC
                LIMIT {MAX_DISPLAY_PARTITIONS + 1}
                """,
                (rel_oid,),
                step="递归采集声明式分区树、边界与容量 (pg_inherits + pg_stat_user_tables)",
                audit=audit,
                max_rows=MAX_DISPLAY_PARTITIONS + 1,
                timeout_sec=min(12, timeout_sec),
                optional=True,
            )
            if ok_c and c_rows:
                if len(c_rows) > MAX_DISPLAY_PARTITIONS:
                    truncated = True
                    c_rows = c_rows[:MAX_DISPLAY_PARTITIONS]
                for idx, cr in enumerate(c_rows, start=1):
                    lvl = int(cr[4] or 1)
                    if lvl > 1 and sub_strategy == "NONE":
                        sub_strategy = "COMPOSITE"
                    is_mid = str(cr[3] or "").strip() == "p"
                    d_bytes = safe_nonneg_int(cr[9]) or 0
                    tot_b = safe_nonneg_int(cr[10]) or d_bytes
                    idx_b = max(0, tot_b - d_bytes)
                    partitions.append(
                        {
                            "ordinal": idx,
                            "child_oid": int(cr[0]),
                            "child_schema_name": str(cr[1]),
                            "child_table_name": str(cr[2]),
                            "partition_name": str(cr[5]) if lvl > 1 else str(cr[2]),
                            "subpartition_name": str(cr[2]) if lvl > 1 else "",
                            "parent_partition": str(cr[5] or ""),
                            "level": lvl,
                            "is_intermediate": is_mid,
                            "boundary": str(cr[6] or "-"),
                            "row_count": safe_nonneg_int(cr[7]) or 0,
                            "dead_rows": safe_nonneg_int(cr[8]) or 0,
                            "size_bytes": None if is_mid else tot_b,
                            "data_bytes": None if is_mid else d_bytes,
                            "index_bytes": None if is_mid else idx_b,
                            "tablespace": str(cr[11] or "pg_default"),
                            "last_analyzed": str(cr[12] or ""),
                        }
                    )

        # Branch B: openGauss `pg_partition` 回退
        if not partitions and (flavor["engine"] == "OPENGAUSS" or not ok_pt):
            _, og_rows, ok_og = self._query(
                conn,
                profile,
                f"""
                SELECT p.oid, p.relname,
                       COALESCE(p.partstrategy::text, 'r'),
                       COALESCE(array_to_string(p.boundaries, ', '), ''),
                       GREATEST(0, COALESCE(p.reltuples, 0))::bigint,
                       GREATEST(0, COALESCE(p.relpages, 0))::bigint,
                       COALESCE(ts.spcname, 'pg_default')
                FROM pg_catalog.pg_partition p
                LEFT JOIN pg_catalog.pg_tablespace ts ON ts.oid = p.reltablespace
                WHERE p.parentid = %s AND p.parttype = 'p'
                ORDER BY p.oid ASC
                LIMIT {MAX_DISPLAY_PARTITIONS + 1}
                """,
                (rel_oid,),
                step="探测 openGauss 分区清单 (pg_partition)",
                audit=audit,
                max_rows=MAX_DISPLAY_PARTITIONS + 1,
                timeout_sec=min(10, timeout_sec),
                optional=True,
            )
            if ok_og and og_rows:
                if len(og_rows) > MAX_DISPLAY_PARTITIONS:
                    truncated = True
                    og_rows = og_rows[:MAX_DISPLAY_PARTITIONS]
                for idx, r in enumerate(og_rows, start=1):
                    if part_strategy == "NONE" and r[2]:
                        part_strategy = str(r[2])
                    pgs = safe_nonneg_int(r[5]) or 0
                    partitions.append(
                        {
                            "ordinal": idx,
                            "partition_name": str(r[1]),
                            "subpartition_name": "",
                            "parent_partition": "",
                            "level": 1,
                            "boundary": str(r[3] or "-"),
                            "row_count": safe_nonneg_int(r[4]) or 0,
                            "size_bytes": pgs * 8192 if pgs > 0 else None,
                            "index_bytes": None,
                            "tablespace": str(r[6] or "pg_default"),
                        }
                    )

        # Branch C: 传统继承分区 (pg_inherits)
        if not partitions and relkind == "r":
            _, inh_rows, ok_inh = self._query(
                conn,
                profile,
                f"""
                SELECT c.oid, n.nspname, c.relname,
                       GREATEST(0, COALESCE(c.reltuples, 0))::bigint,
                       COALESCE(pg_catalog.pg_total_relation_size(c.oid), 0)::bigint,
                       COALESCE(ts.spcname, 'pg_default')
                FROM pg_catalog.pg_inherits i
                JOIN pg_catalog.pg_class c ON c.oid = i.inhrelid
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                LEFT JOIN pg_catalog.pg_tablespace ts ON ts.oid = c.reltablespace
                WHERE i.inhparent = %s
                ORDER BY c.relname ASC
                LIMIT {MAX_DISPLAY_PARTITIONS + 1}
                """,
                (rel_oid,),
                step="探测传统继承子表 (pg_inherits)",
                audit=audit,
                max_rows=MAX_DISPLAY_PARTITIONS + 1,
                timeout_sec=min(8, timeout_sec),
                optional=True,
            )
            if ok_inh and inh_rows:
                part_strategy = "INHERITANCE"
                for idx, ir in enumerate(inh_rows[:MAX_DISPLAY_PARTITIONS], start=1):
                    partitions.append(
                        {
                            "ordinal": idx,
                            "child_oid": int(ir[0]),
                            "child_schema_name": str(ir[1]),
                            "child_table_name": str(ir[2]),
                            "partition_name": str(ir[2]),
                            "subpartition_name": "",
                            "parent_partition": "",
                            "level": 1,
                            "boundary": "INHERITS",
                            "row_count": safe_nonneg_int(ir[3]) or 0,
                            "size_bytes": safe_nonneg_int(ir[4]),
                            "index_bytes": None,
                            "tablespace": str(ir[5] or "pg_default"),
                        }
                    )

        # Exact 模式：PG 单条 GROUP BY tableoid 极速精确统计
        stats_source = "catalog"
        if mode == "exact" and partitions:
            plan = build_exact_partition_count_batches(
                profile.db_type,
                flavor["engine"],
                actual_schema,
                actual_table,
                partitions,
                partition_keys=part_keys,
                strategy=part_strategy,
                max_partitions=exact_max_partitions,
            )
            if plan["kind"] == "pg_tableoid" and plan["queries"]:
                if cancel_check and cancel_check():
                    raise RuntimeError("精确统计已取消")
                _, e_rows, ok_e = self._query(
                    conn,
                    profile,
                    plan["queries"][0],
                    step="实测 PostgreSQL 各分区精确行数 (GROUP BY tableoid)",
                    audit=audit,
                    max_rows=MAX_DISPLAY_PARTITIONS + 1,
                    timeout_sec=timeout_sec,
                    optional=True,
                )
                if ok_e:
                    stats_source = "exact"
                    by_oid = {int(er[0]): safe_nonneg_int(er[3]) or 0 for er in e_rows}
                    for p in partitions:
                        if not p.get("is_intermediate") and p.get("child_oid"):
                            p["row_count"] = by_oid.get(int(p["child_oid"]), 0)
            elif plan["kind"] == "partition_union":
                exact_map: Dict[str, int] = {}
                any_ok = False
                for b_idx, q_sql in enumerate(plan.get("queries") or [], start=1):
                    _, e_rows, ok_e = self._query(
                        conn,
                        profile,
                        q_sql,
                        step=f"实测分区精确行数 (批次 {b_idx}/{len(plan['queries'])})",
                        audit=audit,
                        max_rows=200,
                        timeout_sec=timeout_sec,
                        optional=True,
                    )
                    if ok_e:
                        any_ok = True
                        for er in e_rows:
                            exact_map[str(er[0])] = safe_nonneg_int(er[1]) or 0
                if any_ok:
                    stats_source = "exact"
                    for p in partitions:
                        if p["partition_name"] in exact_map:
                            p["row_count"] = exact_map[p["partition_name"]]

        return {
            "schema_name": actual_schema,
            "table_name": actual_table,
            "is_partitioned": len(partitions) > 0 or part_strategy != "NONE",
            "stats_source": stats_source,
            "supports_exact_mode": len(partitions) > 0,
            "supports_node_distribution": False,
            "truncated_partitions": truncated,
            "table_row_count": table_est_rows,
            "table_total_bytes": total_bytes,
            "definition": {
                "partition_strategy": part_strategy,
                "partition_keys": part_keys,
                "partition_expression": part_expr,
                "partition_clause": f"PARTITION BY {normalize_partition_strategy(part_strategy)[0]} ({part_expr})" if part_expr else "",
                "subpartition_strategy": sub_strategy,
                "subpartition_keys": [],
                "distribute_strategy": "",
                "distribute_keys": [],
                "distribute_clause": "",
                "storage_engine": "Heap",
                "properties": {"reloptions": reloptions} if reloptions else {},
            },
            "partitions": partitions,
            "nodes": [],
            "raw_ddl": "",
        }

    # =========================================================================
    # 引擎专属探查器 3：星环 Transwarp Inceptor / Hive / Holodesk / Stargate
    # =========================================================================

    def _inspect_inceptor(
        self,
        conn: Any,
        profile: ConnectionProfile,
        flavor: Dict[str, str],
        schema_name: str,
        table_name: str,
        mode: str,
        timeout_sec: int,
        audit: List[Dict[str, Any]],
        warnings: List[str],
        cancel_check: Optional[Callable[[], bool]],
    ) -> Dict[str, Any]:
        fq = qualify_table_ref(schema_name, table_name, "INCEPTOR", "INCEPTOR")
        _, desc_rows, ok_desc = self._query(
            conn,
            profile,
            f"DESCRIBE FORMATTED {fq}",
            step="读取 Inceptor/Hive 表详情与存储参数 (DESCRIBE FORMATTED)",
            audit=audit,
            max_rows=500,
            timeout_sec=timeout_sec,
            optional=True,
        )
        _, ddl_rows, ok_ddl = self._query(
            conn,
            profile,
            f"SHOW CREATE TABLE {fq}",
            step="读取 Inceptor/Hive 建表定义 (SHOW CREATE TABLE)",
            audit=audit,
            max_rows=400,
            timeout_sec=timeout_sec,
            optional=True,
        )
        raw_ddl = "\n".join(str(r[0]) for r in ddl_rows if r and r[0] is not None).strip() if ok_ddl else ""
        parsed = parse_inceptor_ddl_and_describe(raw_ddl, desc_rows if ok_desc else [])
        strategy = parsed["partition_strategy"]
        part_keys = list(parsed["partition_keys"])
        ddl_bounds = dict(parsed["ddl_partition_bounds"])

        partitions: List[Dict[str, Any]] = []
        truncated = False
        if strategy != "NONE" or ddl_bounds:
            _, sp_rows, ok_sp = self._query(
                conn,
                profile,
                f"SHOW PARTITIONS {fq}",
                step="采集 Inceptor/Hive 分区列表 (SHOW PARTITIONS)",
                audit=audit,
                max_rows=MAX_DISPLAY_PARTITIONS + 1,
                timeout_sec=timeout_sec,
                optional=True,
                note_on_fail="表可能未分区或 SHOW PARTITIONS 受限",
            )
            if ok_sp and sp_rows:
                if len(sp_rows) > MAX_DISPLAY_PARTITIONS:
                    truncated = True
                    sp_rows = sp_rows[:MAX_DISPLAY_PARTITIONS]
                partitions = parse_inceptor_show_partitions(
                    sp_rows,
                    strategy=strategy if strategy != "NONE" else "SINGLE_VALUE",
                    ddl_bounds=ddl_bounds,
                )
            elif ddl_bounds:
                for idx, (pn, bd) in enumerate(ddl_bounds.items(), start=1):
                    partitions.append(
                        {
                            "ordinal": idx,
                            "partition_name": pn,
                            "subpartition_name": "",
                            "parent_partition": "",
                            "level": 1,
                            "boundary": bd,
                            "row_count": 0,
                            "size_bytes": None,
                            "index_bytes": None,
                            "tablespace": "-",
                        }
                    )

        stats_source = "catalog"
        # Fast 模式：分区数 <= 12 的标准 Hive 单值分区，读取纯 Metastore 统计（零扫表）
        if mode == "fast" and partitions and strategy in ("SINGLE_VALUE", "MULTI_LEVEL") and len(partitions) <= 12:
            for p in partitions:
                if cancel_check and cancel_check():
                    break
                kvs = p.get("kv_pairs") or []
                if not kvs or any(v is None for _, v in kvs):
                    continue
                spec_expr = ", ".join(
                    f"{quote_ident_for_engine(k, 'INCEPTOR', 'INCEPTOR')}={quote_literal_str(str(v))}" for k, v in kvs
                )
                _, pd_rows, ok_pd = self._query(
                    conn,
                    profile,
                    f"DESCRIBE FORMATTED {fq} PARTITION ({spec_expr})",
                    step=f"读取分区 Metastore 统计 ({p['partition_name']})",
                    audit=audit,
                    max_rows=200,
                    timeout_sec=min(8, timeout_sec),
                    optional=True,
                )
                if ok_pd and pd_rows:
                    p_info = parse_inceptor_ddl_and_describe("", pd_rows)
                    if p_info.get("est_rows") is not None:
                        p["row_count"] = int(p_info["est_rows"])
                    if p_info.get("total_bytes") is not None:
                        p["size_bytes"] = int(p_info["total_bytes"])
                    if p_info.get("location"):
                        p["tablespace"] = p_info["location"]

        # Exact 模式：单条 GROUP BY 精准统计各分区行数（可同时暴露 0 行空分区！）
        if mode == "exact" and partitions:
            plan = build_exact_partition_count_batches(
                "INCEPTOR",
                "INCEPTOR",
                schema_name,
                table_name,
                partitions,
                partition_keys=part_keys,
                strategy=strategy,
            )
            if plan["kind"] == "inceptor_group_by" and plan["queries"]:
                _, g_rows, ok_g = self._query(
                    conn,
                    profile,
                    plan["queries"][0],
                    step="实测 Inceptor/Hive 各分区精确行数 (GROUP BY 分区键)",
                    audit=audit,
                    max_rows=MAX_DISPLAY_PARTITIONS + 1,
                    timeout_sec=timeout_sec,
                    optional=True,
                )
                if ok_g:
                    stats_source = "exact"
                    k_cnt = int(plan.get("key_count") or len(part_keys))
                    group_map: Dict[Tuple[str, ...], int] = {}
                    for gr in g_rows:
                        sig = tuple("" if gr[i] is None else str(gr[i]) for i in range(k_cnt))
                        group_map[sig] = safe_nonneg_int(gr[k_cnt]) or 0
                    matched_sigs = set()
                    for p in partitions:
                        kvs = p.get("kv_pairs") or []
                        if len(kvs) == k_cnt:
                            sig = tuple("" if v is None else str(v) for _, v in kvs)
                            p["row_count"] = group_map.get(sig, 0)
                            matched_sigs.add(sig)
                    # 若有 GROUP BY 出现但不在 SHOW PARTITIONS 中的动态分区也一并补齐
                    for sig, cnt in group_map.items():
                        if sig not in matched_sigs and len(partitions) < MAX_DISPLAY_PARTITIONS:
                            label = "/".join(f"{part_keys[i]}={sig[i] or 'NULL'}" for i in range(k_cnt))
                            partitions.append(
                                {
                                    "ordinal": len(partitions) + 1,
                                    "partition_name": label,
                                    "subpartition_name": "",
                                    "parent_partition": "",
                                    "level": k_cnt,
                                    "boundary": ", ".join(f"{part_keys[i]} = {sig[i] or 'NULL'}" for i in range(k_cnt)),
                                    "row_count": cnt,
                                    "size_bytes": None,
                                    "index_bytes": None,
                                    "tablespace": "-",
                                }
                            )
            elif plan["kind"] == "key_group_fallback" and plan["queries"]:
                warnings.append("RANGE/LIST 分区表暂以分区键分组聚合展示数据分布")
                _, g_rows, ok_g = self._query(
                    conn,
                    profile,
                    plan["queries"][0],
                    step="按分区键实测数据分布 (RANGE/LIST 回退)",
                    audit=audit,
                    max_rows=200,
                    timeout_sec=timeout_sec,
                    optional=True,
                )
                if ok_g and g_rows:
                    stats_source = "exact"
                    partitions = [
                        {
                            "ordinal": idx,
                            "partition_name": str(gr[0] if gr[0] is not None else "NULL"),
                            "subpartition_name": "",
                            "parent_partition": "",
                            "level": 1,
                            "boundary": f"{part_keys[0]} = {gr[0]}",
                            "row_count": safe_nonneg_int(gr[1]) or 0,
                            "size_bytes": None,
                            "index_bytes": None,
                            "tablespace": "-",
                        }
                        for idx, gr in enumerate(g_rows, start=1)
                    ]

        dist_clause = ""
        if parsed.get("bucket_columns") or parsed.get("bucket_count"):
            bcols = ", ".join(parsed.get("bucket_columns") or [])
            bcnt = parsed.get("bucket_count") or ""
            dist_clause = f"CLUSTERED BY ({bcols}) INTO {bcnt} BUCKETS" if bcols and bcnt else (f"{bcnt} BUCKETS" if bcnt else bcols)

        return {
            "schema_name": schema_name,
            "table_name": table_name,
            "is_partitioned": strategy != "NONE" or len(partitions) > 0,
            "stats_source": stats_source,
            "supports_exact_mode": len(partitions) > 0,
            "supports_node_distribution": False,
            "truncated_partitions": truncated,
            "table_row_count": parsed.get("est_rows") or 0,
            "table_total_bytes": parsed.get("total_bytes"),
            "definition": {
                "partition_strategy": strategy,
                "partition_keys": part_keys,
                "partition_expression": ", ".join(part_keys),
                "partition_clause": parsed.get("partition_clause") or "",
                "subpartition_strategy": "NONE",
                "subpartition_keys": [],
                "distribute_strategy": "BUCKET" if parsed.get("bucket_count") else "",
                "distribute_keys": list(parsed.get("bucket_columns") or []),
                "distribute_clause": dist_clause,
                "bucket_count": parsed.get("bucket_count"),
                "storage_engine": parsed.get("storage_format") or "Hive",
                "location": parsed.get("location") or "",
                "properties": {
                    k: v
                    for k, v in {
                        "table_type": parsed.get("table_type"),
                        "num_files": parsed.get("num_files"),
                        "transactional": parsed.get("transactional"),
                    }.items()
                    if v not in (None, "")
                },
            },
            "partitions": partitions,
            "nodes": [],
            "raw_ddl": raw_ddl,
        }

    # =========================================================================
    # 引擎专属探查器 4：Apache Doris / StarRocks (OLAP 分区 + BE Tablet 倾斜)
    # =========================================================================

    def _inspect_doris_family(
        self,
        conn: Any,
        profile: ConnectionProfile,
        flavor: Dict[str, str],
        schema_name: str,
        table_name: str,
        mode: str,
        timeout_sec: int,
        exact_max_partitions: int,
        audit: List[Dict[str, Any]],
        warnings: List[str],
        cancel_check: Optional[Callable[[], bool]],
    ) -> Dict[str, Any]:
        fq = qualify_table_ref(schema_name, table_name, "MYSQL", flavor["engine"])
        raw_ddl = ""
        _, ddl_rows, ok_ddl = self._query(
            conn,
            profile,
            f"SHOW CREATE TABLE {fq}",
            step=f"读取 {flavor['label']} 建表定义 (SHOW CREATE TABLE)",
            audit=audit,
            max_rows=2,
            timeout_sec=min(8, timeout_sec),
            optional=True,
        )
        if ok_ddl and ddl_rows and len(ddl_rows[0]) >= 2:
            raw_ddl = str(ddl_rows[0][1] or "").strip()
        ddl_info = parse_mysql_family_ddl(raw_ddl)

        p_cols, p_rows, ok_p = self._query(
            conn,
            profile,
            f"SHOW PARTITIONS FROM {fq}",
            step=f"采集 {flavor['label']} 分区列表与容量 (SHOW PARTITIONS)",
            audit=audit,
            max_rows=MAX_DISPLAY_PARTITIONS + 1,
            timeout_sec=min(12, timeout_sec),
            optional=True,
        )
        truncated = False
        partitions: List[Dict[str, Any]] = []
        p_meta: Dict[str, Any] = {}
        if ok_p and p_rows:
            if len(p_rows) > MAX_DISPLAY_PARTITIONS:
                truncated = True
                p_rows = p_rows[:MAX_DISPLAY_PARTITIONS]
            partitions, p_meta = parse_doris_show_partitions(p_cols, p_rows)

        # BE / Tablet 物理节点倾斜（Doris 用 SHOW TABLETS FROM，StarRocks 兼容 SHOW TABLET FROM）
        nodes: List[Dict[str, Any]] = []
        t_cols, t_rows, ok_t = self._query(
            conn,
            profile,
            f"SHOW TABLETS FROM {fq} LIMIT 2000",
            step=f"采集 {flavor['label']} Tablet 与 BE 节点分布 (SHOW TABLETS)",
            audit=audit,
            max_rows=2000,
            timeout_sec=min(12, timeout_sec),
            optional=True,
            note_on_fail="尝试 StarRocks 语法 SHOW TABLET FROM",
        )
        if not ok_t:
            t_cols, t_rows, ok_t = self._query(
                conn,
                profile,
                f"SHOW TABLET FROM {fq}",
                step=f"采集 {flavor['label']} Tablet 分布 (SHOW TABLET 回退)",
                audit=audit,
                max_rows=2000,
                timeout_sec=min(12, timeout_sec),
                optional=True,
            )
        if ok_t and t_rows:
            nodes = parse_doris_show_tablets(t_cols, t_rows)

        stats_source = "catalog"
        if mode == "exact" and partitions:
            plan = build_exact_partition_count_batches(
                "MYSQL",
                flavor["engine"],
                schema_name,
                table_name,
                partitions,
                max_partitions=exact_max_partitions,
            )
            exact_map: Dict[str, int] = {}
            any_ok = False
            for b_idx, q_sql in enumerate(plan.get("queries") or [], start=1):
                if cancel_check and cancel_check():
                    raise RuntimeError("精确统计已取消")
                _, e_rows, ok_e = self._query(
                    conn,
                    profile,
                    q_sql,
                    step=f"实测 {flavor['label']} 分区精确行数 (批次 {b_idx}/{len(plan['queries'])})",
                    audit=audit,
                    max_rows=200,
                    timeout_sec=timeout_sec,
                    optional=True,
                )
                if ok_e:
                    any_ok = True
                    for er in e_rows:
                        exact_map[str(er[0])] = safe_nonneg_int(er[1]) or 0
            if any_ok:
                stats_source = "exact"
                for p in partitions:
                    if p["partition_name"] in exact_map:
                        p["row_count"] = exact_map[p["partition_name"]]

        part_keys = ddl_info["partition_keys"] or p_meta.get("partition_keys") or []
        dist_keys = ddl_info["distribute_keys"] or p_meta.get("distribute_keys") or []
        is_part = ddl_info["partition_strategy"] != "NONE" or len(partitions) > 1 or bool(part_keys)

        return {
            "schema_name": schema_name,
            "table_name": table_name,
            "is_partitioned": is_part,
            "stats_source": stats_source,
            "supports_exact_mode": len(partitions) > 0,
            "supports_node_distribution": len(nodes) > 0,
            "node_unit_label": "BE 节点 (Tablet 聚合)",
            "truncated_partitions": truncated,
            "table_row_count": sum(int(p.get("row_count") or 0) for p in partitions),
            "table_total_bytes": sum(int(p.get("size_bytes") or 0) for p in partitions if p.get("size_bytes") is not None) or None,
            "definition": {
                "partition_strategy": ddl_info["partition_strategy"] if ddl_info["partition_strategy"] != "NONE" else ("RANGE" if is_part else "NONE"),
                "partition_keys": part_keys,
                "partition_expression": ddl_info["partition_expression"] or ", ".join(part_keys),
                "partition_clause": ddl_info["partition_clause"],
                "subpartition_strategy": "NONE",
                "subpartition_keys": [],
                "distribute_strategy": ddl_info["distribute_strategy"] or ("HASH" if dist_keys else ""),
                "distribute_keys": dist_keys,
                "distribute_clause": ddl_info["distribute_clause"],
                "bucket_count": ddl_info["bucket_count"] or p_meta.get("bucket_count"),
                "storage_engine": ddl_info["storage_engine"] or "OLAP",
                "properties": ddl_info.get("properties") or {},
            },
            "partitions": partitions,
            "nodes": nodes,
            "raw_ddl": raw_ddl,
        }

    # =========================================================================
    # 引擎专属探查器 5：MySQL / MariaDB / OceanBase / TiDB / GBase 8a
    # =========================================================================

    def _inspect_mysql_family(
        self,
        conn: Any,
        profile: ConnectionProfile,
        flavor: Dict[str, str],
        schema_name: str,
        table_name: str,
        mode: str,
        timeout_sec: int,
        exact_max_partitions: int,
        audit: List[Dict[str, Any]],
        warnings: List[str],
        cancel_check: Optional[Callable[[], bool]],
    ) -> Dict[str, Any]:
        fq = qualify_table_ref(schema_name, table_name, "MYSQL", flavor["engine"])

        # 1. information_schema.PARTITIONS（带字段降级兜底以兼容 OceanBase / TiDB / GBase 8a）
        _, p_rows, ok_p = self._query(
            conn,
            profile,
            f"""
            SELECT PARTITION_NAME, SUBPARTITION_NAME,
                   PARTITION_ORDINAL_POSITION, SUBPARTITION_ORDINAL_POSITION,
                   PARTITION_METHOD, SUBPARTITION_METHOD,
                   PARTITION_EXPRESSION, SUBPARTITION_EXPRESSION,
                   PARTITION_DESCRIPTION,
                   COALESCE(TABLE_ROWS, 0) AS est_rows,
                   COALESCE(DATA_LENGTH, 0) AS data_bytes,
                   COALESCE(INDEX_LENGTH, 0) AS index_bytes,
                   COALESCE(DATA_FREE, 0) AS data_free,
                   COALESCE(TABLESPACE_NAME, '') AS tablespace_name,
                   COALESCE(PARTITION_COMMENT, '') AS part_comment
            FROM information_schema.PARTITIONS
            WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
            ORDER BY PARTITION_ORDINAL_POSITION ASC, SUBPARTITION_ORDINAL_POSITION ASC
            LIMIT {MAX_DISPLAY_PARTITIONS + 1}
            """,
            (schema_name, table_name),
            step="采集分区目录与容量 (information_schema.PARTITIONS)",
            audit=audit,
            max_rows=MAX_DISPLAY_PARTITIONS + 1,
            timeout_sec=min(10, timeout_sec),
            optional=True,
            note_on_fail="部分扩展列不存在，回退精简 information_schema.PARTITIONS",
        )
        if not ok_p:
            _, p_rows, ok_p = self._query(
                conn,
                profile,
                f"""
                SELECT PARTITION_NAME, SUBPARTITION_NAME,
                       PARTITION_ORDINAL_POSITION, SUBPARTITION_ORDINAL_POSITION,
                       PARTITION_METHOD, SUBPARTITION_METHOD,
                       PARTITION_EXPRESSION, SUBPARTITION_EXPRESSION,
                       PARTITION_DESCRIPTION,
                       COALESCE(TABLE_ROWS, 0),
                       COALESCE(DATA_LENGTH, 0),
                       COALESCE(INDEX_LENGTH, 0),
                       0, '', ''
                FROM information_schema.PARTITIONS
                WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
                ORDER BY PARTITION_ORDINAL_POSITION ASC, SUBPARTITION_ORDINAL_POSITION ASC
                LIMIT {MAX_DISPLAY_PARTITIONS + 1}
                """,
                (schema_name, table_name),
                step="采集分区目录 (精简回退)",
                audit=audit,
                max_rows=MAX_DISPLAY_PARTITIONS + 1,
                timeout_sec=min(10, timeout_sec),
                optional=True,
            )

        # 2. SHOW CREATE TABLE 提取完整分区/分布定义
        raw_ddl = ""
        _, ddl_rows, ok_ddl = self._query(
            conn,
            profile,
            f"SHOW CREATE TABLE {fq}",
            step="读取原始建表 DDL (SHOW CREATE TABLE)",
            audit=audit,
            max_rows=2,
            timeout_sec=min(8, timeout_sec),
            optional=True,
        )
        if ok_ddl and ddl_rows and len(ddl_rows[0]) >= 2:
            raw_ddl = str(ddl_rows[0][1] or "").strip()
        ddl_info = parse_mysql_family_ddl(raw_ddl)

        partitions: List[Dict[str, Any]] = []
        truncated = False
        part_strategy = ddl_info["partition_strategy"]
        sub_strategy = ddl_info["subpartition_strategy"]
        part_expr = ddl_info["partition_expression"]
        sub_expr = ddl_info["subpartition_expression"]
        table_rows = 0
        table_bytes = 0

        if ok_p and p_rows:
            if len(p_rows) > MAX_DISPLAY_PARTITIONS:
                truncated = True
                p_rows = p_rows[:MAX_DISPLAY_PARTITIONS]
            # MySQL 未分区表会返回 1 行且 PARTITION_NAME IS NULL
            real_part_rows = [r for r in p_rows if r[0] is not None and str(r[0]).strip() != ""]
            if not real_part_rows and p_rows:
                table_rows = safe_nonneg_int(p_rows[0][9]) or 0
                table_bytes = (safe_nonneg_int(p_rows[0][10]) or 0) + (safe_nonneg_int(p_rows[0][11]) or 0)
            for idx, r in enumerate(real_part_rows, start=1):
                if part_strategy == "NONE" and r[4]:
                    part_strategy = str(r[4])
                if sub_strategy == "NONE" and r[5]:
                    sub_strategy = str(r[5])
                if not part_expr and r[6]:
                    part_expr = str(r[6])
                if not sub_expr and r[7]:
                    sub_expr = str(r[7])
                d_b = safe_nonneg_int(r[10]) or 0
                i_b = safe_nonneg_int(r[11]) or 0
                p_nm = str(r[0])
                sub_nm = str(r[1] or "").strip()
                partitions.append(
                    {
                        "ordinal": idx,
                        "partition_name": p_nm,
                        "subpartition_name": sub_nm,
                        "parent_partition": p_nm if sub_nm else "",
                        "level": 2 if sub_nm else 1,
                        "boundary": str(r[8] if r[8] is not None else "-"),
                        "row_count": safe_nonneg_int(r[9]) or 0,
                        "size_bytes": d_b + i_b,
                        "data_bytes": d_b,
                        "index_bytes": i_b,
                        "tablespace": str(r[13] or ddl_info["storage_engine"] or "InnoDB"),
                        "comment": str(r[14] or ""),
                    }
                )

        # 3. 子引擎节点倾斜增强（TiDB TiKV Store / OceanBase Server）
        nodes: List[Dict[str, Any]] = []
        node_unit = "存储节点"
        if flavor["engine"] == "TIDB":
            node_unit = "TiKV Store"
            _, tk_rows, ok_tk = self._query(
                conn,
                profile,
                """
                SELECT p.STORE_ID, COUNT(DISTINCT s.REGION_ID) AS region_cnt,
                       SUM(COALESCE(s.APPROXIMATE_SIZE, 0)) AS approx_mb,
                       SUM(COALESCE(s.APPROXIMATE_KEYS, 0)) AS approx_keys
                FROM information_schema.TIKV_REGION_STATUS s
                JOIN information_schema.TIKV_REGION_PEERS p ON p.REGION_ID = s.REGION_ID AND p.IS_LEADER = 1
                WHERE s.DB_NAME = %s AND s.TABLE_NAME = %s
                GROUP BY p.STORE_ID
                ORDER BY approx_mb DESC
                """,
                (schema_name, table_name),
                step="采集 TiDB TiKV Store Leader 分布 (TIKV_REGION_STATUS)",
                audit=audit,
                max_rows=256,
                timeout_sec=min(8, timeout_sec),
                optional=True,
                note_on_fail="当前账号无 TiKV 视图权限，跳过 Store 倾斜采集",
            )
            if ok_tk and tk_rows:
                for kr in tk_rows:
                    nodes.append(
                        {
                            "node_name": f"Store-{kr[0]}",
                            "size_bytes": (safe_nonneg_int(kr[2]) or 0) * 1024 * 1024,
                            "row_count": safe_nonneg_int(kr[3]) or 0,
                            "region_count": safe_nonneg_int(kr[1]) or 0,
                        }
                    )
        elif flavor["engine"] == "OCEANBASE":
            node_unit = "OB Server"
            _, ob_rows, ok_ob = self._query(
                conn,
                profile,
                """
                SELECT SVR_IP, COUNT(*) AS tablet_cnt
                FROM oceanbase.DBA_OB_TABLE_LOCATIONS
                WHERE DATABASE_NAME = %s AND TABLE_NAME = %s AND ROLE = 'LEADER'
                GROUP BY SVR_IP
                ORDER BY tablet_cnt DESC
                """,
                (schema_name, table_name),
                step="采集 OceanBase Leader 分片节点分布",
                audit=audit,
                max_rows=256,
                timeout_sec=min(8, timeout_sec),
                optional=True,
                note_on_fail="当前账号无 DBA_OB_TABLE_LOCATIONS 权限，跳过节点分布",
            )
            if ok_ob and ob_rows:
                for obr in ob_rows:
                    nodes.append(
                        {
                            "node_name": str(obr[0]),
                            "size_bytes": 0,
                            "row_count": safe_nonneg_int(obr[1]) or 0,
                        }
                    )

        # 4. Exact 模式：批次 PARTITION(p) 精确行数
        stats_source = "catalog"
        if mode == "exact" and partitions:
            plan = build_exact_partition_count_batches(
                "MYSQL",
                flavor["engine"],
                schema_name,
                table_name,
                partitions,
                max_partitions=exact_max_partitions,
            )
            exact_map: Dict[str, int] = {}
            any_ok = False
            for b_idx, q_sql in enumerate(plan.get("queries") or [], start=1):
                if cancel_check and cancel_check():
                    raise RuntimeError("精确统计已取消")
                _, e_rows, ok_e = self._query(
                    conn,
                    profile,
                    q_sql,
                    step=f"实测 {flavor['label']} 分区精确行数 (批次 {b_idx}/{len(plan['queries'])})",
                    audit=audit,
                    max_rows=200,
                    timeout_sec=timeout_sec,
                    optional=True,
                )
                if ok_e:
                    any_ok = True
                    for er in e_rows:
                        exact_map[str(er[0])] = safe_nonneg_int(er[1]) or 0
            if any_ok:
                stats_source = "exact"
                for p in partitions:
                    key = f"{p['partition_name']}::{p['subpartition_name']}" if p.get("subpartition_name") else p["partition_name"]
                    if key in exact_map:
                        p["row_count"] = exact_map[key]
                if plan.get("capped"):
                    warnings.append(f"分区数超过 {exact_max_partitions}，已仅对前 {exact_max_partitions} 个分区执行精确计数")

        part_keys = ddl_info["partition_keys"] or extract_key_names_from_expr(part_expr)
        sub_keys = ddl_info["subpartition_keys"] or extract_key_names_from_expr(sub_expr)

        return {
            "schema_name": schema_name,
            "table_name": table_name,
            "is_partitioned": len(partitions) > 0,
            "stats_source": stats_source,
            "supports_exact_mode": len(partitions) > 0,
            "supports_node_distribution": len(nodes) > 0,
            "node_unit_label": node_unit,
            "truncated_partitions": truncated,
            "table_row_count": table_rows,
            "table_total_bytes": table_bytes if table_bytes > 0 else None,
            "definition": {
                "partition_strategy": part_strategy,
                "partition_keys": part_keys,
                "partition_expression": part_expr,
                "partition_clause": ddl_info["partition_clause"],
                "subpartition_strategy": sub_strategy,
                "subpartition_keys": sub_keys,
                "subpartition_expression": sub_expr,
                "distribute_strategy": ddl_info["distribute_strategy"],
                "distribute_keys": ddl_info["distribute_keys"],
                "distribute_clause": ddl_info["distribute_clause"],
                "storage_engine": ddl_info["storage_engine"] or "InnoDB",
                "properties": ddl_info.get("properties") or {},
            },
            "partitions": partitions,
            "nodes": nodes,
            "raw_ddl": raw_ddl,
        }

    # =========================================================================
    # 引擎专属探查器 6：Oracle Database / 达梦 DM8 (JDBC)
    # =========================================================================

    def _inspect_oracle_dm8(
        self,
        conn: Any,
        profile: ConnectionProfile,
        flavor: Dict[str, str],
        schema_name: str,
        table_name: str,
        mode: str,
        timeout_sec: int,
        exact_max_partitions: int,
        audit: List[Dict[str, Any]],
        warnings: List[str],
        cancel_check: Optional[Callable[[], bool]],
    ) -> Dict[str, Any]:
        # 1. ALL_PART_TABLES（先尝试含 INTERVAL，失败回退兼容旧版 Oracle/DM8）
        _, pt_rows, ok_pt = self._query(
            conn,
            profile,
            """
            SELECT OWNER, TABLE_NAME, PARTITIONING_TYPE, SUBPARTITIONING_TYPE,
                   PARTITION_COUNT, DEF_TABLESPACE_NAME, INTERVAL
            FROM ALL_PART_TABLES
            WHERE UPPER(OWNER) = UPPER(%s) AND UPPER(TABLE_NAME) = UPPER(%s)
            """,
            (schema_name, table_name),
            step=f"读取 {flavor['label']} 分区表定义 (ALL_PART_TABLES)",
            audit=audit,
            max_rows=5,
            timeout_sec=min(8, timeout_sec),
            optional=True,
            note_on_fail="尝试不带 INTERVAL 列回退查询 ALL_PART_TABLES",
        )
        if not ok_pt:
            _, pt_rows, ok_pt = self._query(
                conn,
                profile,
                """
                SELECT OWNER, TABLE_NAME, PARTITIONING_TYPE, SUBPARTITIONING_TYPE,
                       PARTITION_COUNT, DEF_TABLESPACE_NAME, NULL
                FROM ALL_PART_TABLES
                WHERE UPPER(OWNER) = UPPER(%s) AND UPPER(TABLE_NAME) = UPPER(%s)
                """,
                (schema_name, table_name),
                step="读取 ALL_PART_TABLES (精简回退)",
                audit=audit,
                max_rows=5,
                timeout_sec=min(8, timeout_sec),
                optional=True,
            )

        actual_owner = schema_name
        actual_table = table_name
        part_strategy = "NONE"
        sub_strategy = "NONE"
        def_ts = ""
        interval_expr = ""
        if ok_pt and pt_rows:
            actual_owner = str(pt_rows[0][0] or schema_name)
            actual_table = str(pt_rows[0][1] or table_name)
            part_strategy = str(pt_rows[0][2] or "NONE")
            sub_strategy = str(pt_rows[0][3] or "NONE")
            def_ts = str(pt_rows[0][5] or "")
            interval_expr = str(pt_rows[0][6] or "").strip()
            if interval_expr and part_strategy.upper() == "RANGE":
                part_strategy = "INTERVAL"

        # 2. 分区键 & 子分区键
        part_keys: List[str] = []
        sub_keys: List[str] = []
        if part_strategy != "NONE":
            _, pk_rows, ok_pk = self._query(
                conn,
                profile,
                """
                SELECT COLUMN_NAME
                FROM ALL_PART_KEY_COLUMNS
                WHERE OBJECT_TYPE = 'TABLE' AND UPPER(OWNER) = UPPER(%s) AND UPPER(NAME) = UPPER(%s)
                ORDER BY COLUMN_POSITION ASC
                """,
                (actual_owner, actual_table),
                step="读取分区键字段 (ALL_PART_KEY_COLUMNS)",
                audit=audit,
                max_rows=32,
                timeout_sec=min(6, timeout_sec),
                optional=True,
            )
            if ok_pk:
                part_keys = [str(r[0]) for r in pk_rows if r and r[0]]

            if sub_strategy and sub_strategy.upper() != "NONE":
                _, sk_rows, ok_sk = self._query(
                    conn,
                    profile,
                    """
                    SELECT COLUMN_NAME
                    FROM ALL_SUBPART_KEY_COLUMNS
                    WHERE OBJECT_TYPE = 'TABLE' AND UPPER(OWNER) = UPPER(%s) AND UPPER(NAME) = UPPER(%s)
                    ORDER BY COLUMN_POSITION ASC
                    """,
                    (actual_owner, actual_table),
                    step="读取子分区键字段 (ALL_SUBPART_KEY_COLUMNS)",
                    audit=audit,
                    max_rows=32,
                    timeout_sec=min(6, timeout_sec),
                    optional=True,
                )
                if ok_sk:
                    sub_keys = [str(r[0]) for r in sk_rows if r and r[0]]

        # 3. 物理段容量映射 (USER_SEGMENTS，无权限静默跳过，严禁因无 DBA_SEGMENTS 报错)
        seg_bytes_map: Dict[str, int] = {}
        if part_strategy != "NONE":
            _, seg_rows, ok_seg = self._query(
                conn,
                profile,
                """
                SELECT PARTITION_NAME, SUM(BYTES)
                FROM USER_SEGMENTS
                WHERE UPPER(SEGMENT_NAME) = UPPER(%s) AND PARTITION_NAME IS NOT NULL
                GROUP BY PARTITION_NAME
                """,
                (actual_table,),
                step="读取分区物理段容量 (USER_SEGMENTS)",
                audit=audit,
                max_rows=MAX_DISPLAY_PARTITIONS + 1,
                timeout_sec=min(8, timeout_sec),
                optional=True,
                note_on_fail="跨 Schema 表或无 USER_SEGMENTS 访问权，按 BLOCKS 估算容量",
            )
            if ok_seg:
                for sr in seg_rows:
                    if sr and sr[0]:
                        seg_bytes_map[str(sr[0]).upper()] = safe_nonneg_int(sr[1]) or 0

        # 4. ALL_TAB_PARTITIONS（严格直接投影 HIGH_VALUE LONG 列，不对其执行 SQL 函数或排序）
        partitions: List[Dict[str, Any]] = []
        truncated = False
        if part_strategy != "NONE":
            _, p_rows, ok_p = self._query(
                conn,
                profile,
                """
                SELECT PARTITION_NAME, PARTITION_POSITION, HIGH_VALUE,
                       NUM_ROWS, BLOCKS, TABLESPACE_NAME, COMPRESSION,
                       TO_CHAR(LAST_ANALYZED, 'YYYY-MM-DD HH24:MI:SS')
                FROM ALL_TAB_PARTITIONS
                WHERE UPPER(TABLE_OWNER) = UPPER(%s) AND UPPER(TABLE_NAME) = UPPER(%s)
                ORDER BY PARTITION_POSITION ASC
                """,
                (actual_owner, actual_table),
                step="采集分区定义与统计 (ALL_TAB_PARTITIONS)",
                audit=audit,
                max_rows=MAX_DISPLAY_PARTITIONS + 1,
                timeout_sec=min(12, timeout_sec),
                optional=True,
                note_on_fail="尝试不带 COMPRESSION 回退查询 ALL_TAB_PARTITIONS",
            )
            if not ok_p:
                _, p_rows, ok_p = self._query(
                    conn,
                    profile,
                    """
                    SELECT PARTITION_NAME, PARTITION_POSITION, HIGH_VALUE,
                           NUM_ROWS, BLOCKS, TABLESPACE_NAME, NULL, NULL
                    FROM ALL_TAB_PARTITIONS
                    WHERE UPPER(TABLE_OWNER) = UPPER(%s) AND UPPER(TABLE_NAME) = UPPER(%s)
                    ORDER BY PARTITION_POSITION ASC
                    """,
                    (actual_owner, actual_table),
                    step="采集分区定义 (ALL_TAB_PARTITIONS 回退)",
                    audit=audit,
                    max_rows=MAX_DISPLAY_PARTITIONS + 1,
                    timeout_sec=min(12, timeout_sec),
                    optional=True,
                )
            if ok_p and p_rows:
                if len(p_rows) > MAX_DISPLAY_PARTITIONS:
                    truncated = True
                    p_rows = p_rows[:MAX_DISPLAY_PARTITIONS]
                for idx, pr in enumerate(p_rows, start=1):
                    p_nm = str(pr[0] or f"P_{idx}")
                    blocks = safe_nonneg_int(pr[4]) or 0
                    p_bytes = seg_bytes_map.get(p_nm.upper())
                    if p_bytes is None and blocks > 0:
                        p_bytes = blocks * 8192
                    partitions.append(
                        {
                            "ordinal": idx,
                            "partition_name": p_nm,
                            "subpartition_name": "",
                            "parent_partition": "",
                            "level": 1,
                            "boundary": str(pr[2] if pr[2] is not None else "-").strip(),
                            "row_count": safe_nonneg_int(pr[3]) or 0,
                            "size_bytes": p_bytes,
                            "index_bytes": None,
                            "tablespace": str(pr[5] or def_ts or "-"),
                            "compression": str(pr[6] or ""),
                            "last_analyzed": str(pr[7] or ""),
                        }
                    )
                # 复合分区表额外探测二级子分区 (ALL_TAB_SUBPARTITIONS)
                if sub_strategy and sub_strategy.upper() != "NONE":
                    _, sp_rows, ok_sp = self._query(
                        conn,
                        profile,
                        """
                        SELECT PARTITION_NAME, SUBPARTITION_NAME, SUBPARTITION_POSITION,
                               HIGH_VALUE, NUM_ROWS, BLOCKS, TABLESPACE_NAME
                        FROM ALL_TAB_SUBPARTITIONS
                        WHERE UPPER(TABLE_OWNER) = UPPER(%s) AND UPPER(TABLE_NAME) = UPPER(%s)
                        ORDER BY PARTITION_NAME ASC, SUBPARTITION_POSITION ASC
                        """,
                        (actual_owner, actual_table),
                        step="采集复合二级子分区 (ALL_TAB_SUBPARTITIONS)",
                        audit=audit,
                        max_rows=MAX_DISPLAY_PARTITIONS + 1,
                        timeout_sec=min(12, timeout_sec),
                        optional=True,
                    )
                    if ok_sp and sp_rows:
                        if len(sp_rows) > MAX_DISPLAY_PARTITIONS:
                            truncated = True
                            sp_rows = sp_rows[:MAX_DISPLAY_PARTITIONS]
                        parent_bounds = {p["partition_name"]: p["boundary"] for p in partitions}
                        expanded_ora: List[Dict[str, Any]] = []
                        for s_idx, sr in enumerate(sp_rows, start=1):
                            p_nm = str(sr[0] or "")
                            sub_nm = str(sr[1] or f"SUB_{s_idx}")
                            s_blks = safe_nonneg_int(sr[5]) or 0
                            s_bytes = seg_bytes_map.get(sub_nm.upper())
                            if s_bytes is None and s_blks > 0:
                                s_bytes = s_blks * 8192
                            sub_hv = str(sr[3] if sr[3] is not None else "").strip()
                            p_hv = parent_bounds.get(p_nm, "")
                            bound_txt = f"{p_hv} / {sub_hv}" if (p_hv and p_hv != "-" and sub_hv) else (sub_hv or p_hv or "-")
                            expanded_ora.append(
                                {
                                    "ordinal": s_idx,
                                    "partition_name": p_nm,
                                    "subpartition_name": sub_nm,
                                    "parent_partition": p_nm,
                                    "level": 2,
                                    "boundary": bound_txt,
                                    "row_count": safe_nonneg_int(sr[4]) or 0,
                                    "size_bytes": s_bytes,
                                    "index_bytes": None,
                                    "tablespace": str(sr[6] or def_ts or "-"),
                                }
                            )
                        partitions = expanded_ora

        # 5. 非分区表则读 ALL_TABLES 行数与块数
        table_rows = 0
        table_bytes = None
        if not partitions:
            _, tb_rows, ok_tb = self._query(
                conn,
                profile,
                """
                SELECT NUM_ROWS, BLOCKS, TABLESPACE_NAME
                FROM ALL_TABLES
                WHERE UPPER(OWNER) = UPPER(%s) AND UPPER(TABLE_NAME) = UPPER(%s)
                """,
                (actual_owner, actual_table),
                step="读取非分区表统计信息 (ALL_TABLES)",
                audit=audit,
                max_rows=1,
                timeout_sec=min(6, timeout_sec),
                optional=True,
            )
            if ok_tb and tb_rows:
                table_rows = safe_nonneg_int(tb_rows[0][0]) or 0
                blks = safe_nonneg_int(tb_rows[0][1]) or 0
                table_bytes = blks * 8192 if blks > 0 else None
                def_ts = def_ts or str(tb_rows[0][2] or "")

        # 6. 可选 DBMS_METADATA.GET_DDL
        raw_ddl = ""
        _, ddl_rows, ok_ddl = self._query(
            conn,
            profile,
            "SELECT DBMS_METADATA.GET_DDL('TABLE', %s, %s) FROM DUAL",
            (actual_table.upper(), actual_owner.upper()),
            step="读取表原始 DDL (DBMS_METADATA.GET_DDL)",
            audit=audit,
            max_rows=1,
            timeout_sec=min(8, timeout_sec),
            optional=True,
            note_on_fail="当前账号无 DBMS_METADATA 权限，将自动合成结构化分区 DDL 摘要",
        )
        if ok_ddl and ddl_rows and ddl_rows[0] and ddl_rows[0][0]:
            raw_ddl = str(ddl_rows[0][0]).strip()

        # 7. Exact 模式：批次 PARTITION ("P_NAME") 精确计数
        stats_source = "catalog"
        if mode == "exact" and partitions:
            plan = build_exact_partition_count_batches(
                profile.db_type,
                flavor["engine"],
                actual_owner,
                actual_table,
                partitions,
                max_partitions=exact_max_partitions,
            )
            exact_map: Dict[str, int] = {}
            any_ok = False
            for b_idx, q_sql in enumerate(plan.get("queries") or [], start=1):
                if cancel_check and cancel_check():
                    raise RuntimeError("精确统计已取消")
                _, e_rows, ok_e = self._query(
                    conn,
                    profile,
                    q_sql,
                    step=f"实测 {flavor['label']} 分区精确行数 (批次 {b_idx}/{len(plan['queries'])})",
                    audit=audit,
                    max_rows=200,
                    timeout_sec=timeout_sec,
                    optional=True,
                )
                if ok_e:
                    any_ok = True
                    for er in e_rows:
                        exact_map[str(er[0])] = safe_nonneg_int(er[1]) or 0
            if any_ok:
                stats_source = "exact"
                for p in partitions:
                    if p["partition_name"] in exact_map:
                        p["row_count"] = exact_map[p["partition_name"]]

        return {
            "schema_name": actual_owner,
            "table_name": actual_table,
            "is_partitioned": len(partitions) > 0 or part_strategy != "NONE",
            "stats_source": stats_source,
            "supports_exact_mode": len(partitions) > 0,
            "supports_node_distribution": False,
            "truncated_partitions": truncated,
            "table_row_count": table_rows,
            "table_total_bytes": table_bytes,
            "definition": {
                "partition_strategy": part_strategy,
                "partition_keys": part_keys,
                "partition_expression": ", ".join(part_keys),
                "partition_clause": "",
                "subpartition_strategy": sub_strategy,
                "subpartition_keys": sub_keys,
                "subpartition_expression": ", ".join(sub_keys),
                "distribute_strategy": "",
                "distribute_keys": [],
                "distribute_clause": "",
                "storage_engine": flavor["label"],
                "interval": interval_expr,
                "tablespace": def_ts,
                "properties": {"def_tablespace": def_ts} if def_ts else {},
            },
            "partitions": partitions,
            "nodes": [],
            "raw_ddl": raw_ddl,
        }

    # =========================================================================
    # 引擎专属探查器 7：IBM Db2 (SYSCAT.DATAPARTITIONS + DPF 分布键)
    # =========================================================================

    def _inspect_db2(
        self,
        conn: Any,
        profile: ConnectionProfile,
        flavor: Dict[str, str],
        schema_name: str,
        table_name: str,
        mode: str,
        timeout_sec: int,
        audit: List[Dict[str, Any]],
        warnings: List[str],
        cancel_check: Optional[Callable[[], bool]],
    ) -> Dict[str, Any]:
        _, key_rows, ok_k = self._query(
            conn,
            profile,
            """
            SELECT DATAPARTITIONEXPRESSION
            FROM SYSCAT.DATAPARTITIONEXPRESSION
            WHERE UPPER(TABSCHEMA) = UPPER(%s) AND UPPER(TABNAME) = UPPER(%s)
            ORDER BY DATAPARTITIONKEYSEQ ASC
            """,
            (schema_name, table_name),
            step="读取 Db2 范围分区键 (SYSCAT.DATAPARTITIONEXPRESSION)",
            audit=audit,
            max_rows=32,
            timeout_sec=min(8, timeout_sec),
            optional=True,
        )
        part_keys = [extract_key_names_from_expr(str(r[0]))[0] for r in key_rows if r and r[0] and extract_key_names_from_expr(str(r[0]))] if ok_k else []
        part_expr = ", ".join(str(r[0]).strip() for r in key_rows if r and r[0]) if ok_k else ""

        _, dk_rows, ok_dk = self._query(
            conn,
            profile,
            """
            SELECT COLNAME
            FROM SYSCAT.COLUMNS
            WHERE UPPER(TABSCHEMA) = UPPER(%s) AND UPPER(TABNAME) = UPPER(%s) AND PARTKEYSEQ > 0
            ORDER BY PARTKEYSEQ ASC
            """,
            (schema_name, table_name),
            step="读取 Db2 DPF 哈希分布键 (SYSCAT.COLUMNS)",
            audit=audit,
            max_rows=32,
            timeout_sec=min(8, timeout_sec),
            optional=True,
        )
        dist_keys = [str(r[0]).strip() for r in dk_rows if r and r[0]] if ok_dk else []

        _, p_rows, ok_p = self._query(
            conn,
            profile,
            f"""
            SELECT DATAPARTITIONNAME, SEQNO, LOWVALUE, LOWINCLUSIVE, HIGHVALUE, HIGHINCLUSIVE, STATUS, CARD
            FROM SYSCAT.DATAPARTITIONS
            WHERE UPPER(TABSCHEMA) = UPPER(%s) AND UPPER(TABNAME) = UPPER(%s)
            ORDER BY SEQNO ASC
            FETCH FIRST {MAX_DISPLAY_PARTITIONS + 1} ROWS ONLY
            """,
            (schema_name, table_name),
            step="采集 Db2 数据分区清单 (SYSCAT.DATAPARTITIONS)",
            audit=audit,
            max_rows=MAX_DISPLAY_PARTITIONS + 1,
            timeout_sec=min(10, timeout_sec),
            optional=True,
            note_on_fail="尝试不带 CARD 列回退查询 SYSCAT.DATAPARTITIONS",
        )
        if not ok_p:
            _, p_rows, ok_p = self._query(
                conn,
                profile,
                f"""
                SELECT DATAPARTITIONNAME, SEQNO, LOWVALUE, LOWINCLUSIVE, HIGHVALUE, HIGHINCLUSIVE, STATUS, NULL
                FROM SYSCAT.DATAPARTITIONS
                WHERE UPPER(TABSCHEMA) = UPPER(%s) AND UPPER(TABNAME) = UPPER(%s)
                ORDER BY SEQNO ASC
                FETCH FIRST {MAX_DISPLAY_PARTITIONS + 1} ROWS ONLY
                """,
                (schema_name, table_name),
                step="采集 Db2 数据分区清单 (回退)",
                audit=audit,
                max_rows=MAX_DISPLAY_PARTITIONS + 1,
                timeout_sec=min(10, timeout_sec),
                optional=True,
            )

        # 可选容量查询 (SYSIBMADM.ADMINTABINFO)
        size_by_part: Dict[int, int] = {}
        _, adm_rows, ok_adm = self._query(
            conn,
            profile,
            """
            SELECT DATA_PARTITION_ID, (COALESCE(DATA_OBJECT_P_SIZE, 0) + COALESCE(INDEX_OBJECT_P_SIZE, 0)) * 1024
            FROM SYSIBMADM.ADMINTABINFO
            WHERE UPPER(TABSCHEMA) = UPPER(%s) AND UPPER(TABNAME) = UPPER(%s)
            """,
            (schema_name, table_name),
            step="采集 Db2 分区物理占用 (ADMINTABINFO)",
            audit=audit,
            max_rows=MAX_DISPLAY_PARTITIONS + 1,
            timeout_sec=min(8, timeout_sec),
            optional=True,
        )
        if ok_adm:
            for ar in adm_rows:
                pid = safe_nonneg_int(ar[0])
                if pid is not None:
                    size_by_part[pid] = safe_nonneg_int(ar[1]) or 0

        partitions: List[Dict[str, Any]] = []
        is_part = False
        if ok_p and p_rows and (len(p_rows) > 1 or bool(part_keys)):
            is_part = True
            for idx, r in enumerate(p_rows[:MAX_DISPLAY_PARTITIONS], start=1):
                lo_op = "[" if str(r[3] or "").upper() == "Y" else "("
                hi_op = "]" if str(r[5] or "").upper() == "Y" else ")"
                bound = f"{lo_op}{r[2] or 'MINVALUE'}, {r[4] or 'MAXVALUE'}{hi_op}"
                seq = safe_nonneg_int(r[1])
                partitions.append(
                    {
                        "ordinal": idx,
                        "partition_name": str(r[0] or f"PART{idx}").strip(),
                        "subpartition_name": "",
                        "parent_partition": "",
                        "level": 1,
                        "boundary": bound,
                        "row_count": safe_nonneg_int(r[7]) or 0,
                        "size_bytes": size_by_part.get(seq) if seq is not None else None,
                        "index_bytes": None,
                        "tablespace": f"STATUS={str(r[6] or '').strip() or 'A'}",
                    }
                )

        return {
            "schema_name": schema_name,
            "table_name": table_name,
            "is_partitioned": is_part,
            "stats_source": "catalog",
            "supports_exact_mode": False,
            "supports_node_distribution": False,
            "table_row_count": sum(int(p.get("row_count") or 0) for p in partitions),
            "table_total_bytes": sum(int(p.get("size_bytes") or 0) for p in partitions if p.get("size_bytes") is not None) or None,
            "definition": {
                "partition_strategy": "RANGE" if is_part else "NONE",
                "partition_keys": part_keys,
                "partition_expression": part_expr,
                "partition_clause": "",
                "subpartition_strategy": "NONE",
                "subpartition_keys": [],
                "distribute_strategy": "HASH" if dist_keys else "",
                "distribute_keys": dist_keys,
                "distribute_clause": f"DISTRIBUTE BY HASH ({', '.join(dist_keys)})" if dist_keys else "",
                "storage_engine": "IBM Db2",
                "properties": {},
            },
            "partitions": partitions,
            "nodes": [],
            "raw_ddl": "",
        }

    # =========================================================================
    # 引擎专属探查器 8：GBase 8s / ClickHouse / SQL Server / SQLite / Generic JDBC
    # =========================================================================

    def _inspect_gbase8s(
        self,
        conn: Any,
        profile: ConnectionProfile,
        flavor: Dict[str, str],
        schema_name: str,
        table_name: str,
        audit: List[Dict[str, Any]],
        warnings: List[str],
    ) -> Dict[str, Any]:
        _, rows, ok = self._query(
            conn,
            profile,
            """
            SELECT f.partition, f.strategy, f.exprtext, f.dbspace, f.nrows, f.npused
            FROM systables t
            JOIN sysfragments f ON f.tabid = t.tabid AND f.fragtype = 'T'
            WHERE LOWER(t.tabname) = LOWER(%s)
            ORDER BY f.evalpos ASC
            """,
            (table_name,),
            step="采集 GBase 8s 分片定义 (sysfragments)",
            audit=audit,
            max_rows=MAX_DISPLAY_PARTITIONS,
            timeout_sec=10,
            optional=True,
        )
        strat_map = {"R": "ROUNDROBIN", "E": "EXPRESSION", "L": "LIST", "I": "INTERVAL", "N": "RANGE"}
        partitions: List[Dict[str, Any]] = []
        strategy = "NONE"
        if ok and rows:
            for idx, r in enumerate(rows, start=1):
                if strategy == "NONE" and r[1]:
                    strategy = strat_map.get(str(r[1]).strip().upper(), "CUSTOM")
                npused = safe_nonneg_int(r[5]) or 0
                partitions.append(
                    {
                        "ordinal": idx,
                        "partition_name": str(r[0] or f"frag_{idx}").strip(),
                        "subpartition_name": "",
                        "parent_partition": "",
                        "level": 1,
                        "boundary": str(r[2] or "-").strip(),
                        "row_count": safe_nonneg_int(r[4]) or 0,
                        "size_bytes": npused * 2048 if npused > 0 else None,
                        "index_bytes": None,
                        "tablespace": str(r[3] or "-").strip(),
                    }
                )
        return {
            "schema_name": schema_name,
            "table_name": table_name,
            "is_partitioned": len(partitions) > 0,
            "stats_source": "catalog",
            "supports_exact_mode": False,
            "supports_node_distribution": False,
            "table_row_count": sum(int(p["row_count"]) for p in partitions),
            "table_total_bytes": sum(int(p["size_bytes"] or 0) for p in partitions if p.get("size_bytes") is not None) or None,
            "definition": {
                "partition_strategy": strategy,
                "partition_keys": [],
                "partition_expression": "",
                "partition_clause": "",
                "subpartition_strategy": "NONE",
                "subpartition_keys": [],
                "distribute_strategy": "",
                "distribute_keys": [],
                "distribute_clause": "",
                "storage_engine": "GBase 8s",
                "properties": {},
            },
            "partitions": partitions,
            "nodes": [],
            "raw_ddl": "",
        }

    def _inspect_clickhouse(
        self,
        conn: Any,
        profile: ConnectionProfile,
        flavor: Dict[str, str],
        schema_name: str,
        table_name: str,
        audit: List[Dict[str, Any]],
        warnings: List[str],
    ) -> Dict[str, Any]:
        _, rows, ok = self._query(
            conn,
            profile,
            f"""
            SELECT partition, COUNT(*) AS parts_cnt, SUM(rows) AS total_rows,
                   SUM(bytes_on_disk) AS disk_bytes, MAX(disk_name) AS disk_name
            FROM system.parts
            WHERE active = 1 AND database = %s AND table = %s
            GROUP BY partition
            ORDER BY partition ASC
            LIMIT {MAX_DISPLAY_PARTITIONS + 1}
            """,
            (schema_name, table_name),
            step="采集 ClickHouse 活动分区统计 (system.parts)",
            audit=audit,
            max_rows=MAX_DISPLAY_PARTITIONS + 1,
            timeout_sec=10,
            optional=True,
        )
        _, tmeta, ok_t = self._query(
            conn,
            profile,
            """
            SELECT engine, partition_key, sorting_key, create_table_query
            FROM system.tables
            WHERE database = %s AND name = %s
            LIMIT 1
            """,
            (schema_name, table_name),
            step="读取 ClickHouse 分区键与排序键 (system.tables)",
            audit=audit,
            max_rows=1,
            timeout_sec=6,
            optional=True,
        )
        part_expr = str(tmeta[0][1] or "") if (ok_t and tmeta) else ""
        sort_key = str(tmeta[0][2] or "") if (ok_t and tmeta) else ""
        eng_nm = str(tmeta[0][0] or "MergeTree") if (ok_t and tmeta) else "MergeTree"
        raw_ddl = str(tmeta[0][3] or "") if (ok_t and tmeta) else ""

        partitions: List[Dict[str, Any]] = []
        if ok and rows:
            for idx, r in enumerate(rows[:MAX_DISPLAY_PARTITIONS], start=1):
                partitions.append(
                    {
                        "ordinal": idx,
                        "partition_name": str(r[0] or f"part_{idx}"),
                        "subpartition_name": "",
                        "parent_partition": "",
                        "level": 1,
                        "boundary": f"partition = {r[0]} ({r[1]} parts)",
                        "row_count": safe_nonneg_int(r[2]) or 0,
                        "size_bytes": safe_nonneg_int(r[3]),
                        "index_bytes": None,
                        "tablespace": str(r[4] or "default"),
                    }
                )
        return {
            "schema_name": schema_name,
            "table_name": table_name,
            "is_partitioned": bool(part_expr) or len(partitions) > 1,
            "stats_source": "exact",
            "supports_exact_mode": False,
            "supports_node_distribution": False,
            "table_row_count": sum(int(p["row_count"]) for p in partitions),
            "table_total_bytes": sum(int(p["size_bytes"] or 0) for p in partitions if p.get("size_bytes") is not None) or None,
            "definition": {
                "partition_strategy": "CUSTOM" if (part_expr or len(partitions) > 1) else "NONE",
                "partition_keys": extract_key_names_from_expr(part_expr),
                "partition_expression": part_expr,
                "partition_clause": f"PARTITION BY {part_expr}" if part_expr else "",
                "subpartition_strategy": "NONE",
                "subpartition_keys": [],
                "distribute_strategy": "ORDER BY" if sort_key else "",
                "distribute_keys": extract_key_names_from_expr(sort_key),
                "distribute_clause": f"ORDER BY ({sort_key})" if sort_key else "",
                "storage_engine": eng_nm,
                "properties": {},
            },
            "partitions": partitions,
            "nodes": [],
            "raw_ddl": raw_ddl,
        }

    def _inspect_sqlserver(
        self,
        conn: Any,
        profile: ConnectionProfile,
        flavor: Dict[str, str],
        schema_name: str,
        table_name: str,
        audit: List[Dict[str, Any]],
        warnings: List[str],
    ) -> Dict[str, Any]:
        _, rows, ok = self._query(
            conn,
            profile,
            """
            SELECT p.partition_number, p.rows,
                   SUM(au.total_pages) * 8192 AS total_bytes,
                   CAST(rv.value AS NVARCHAR(4000)) AS boundary_val,
                   fg.name AS filegroup_name,
                   pf.boundary_value_on_right
            FROM sys.tables t
            JOIN sys.schemas s ON s.schema_id = t.schema_id
            JOIN sys.indexes i ON i.object_id = t.object_id AND i.index_id IN (0, 1)
            JOIN sys.partitions p ON p.object_id = t.object_id AND p.index_id = i.index_id
            LEFT JOIN sys.allocation_units au ON au.container_id = p.partition_id
            LEFT JOIN sys.partition_schemes ps ON ps.data_space_id = i.data_space_id
            LEFT JOIN sys.partition_functions pf ON pf.function_id = ps.function_id
            LEFT JOIN sys.partition_range_values rv ON rv.function_id = pf.function_id AND rv.boundary_id = p.partition_number
            LEFT JOIN sys.destination_data_spaces dds ON dds.partition_scheme_id = ps.data_space_id AND dds.destination_id = p.partition_number
            LEFT JOIN sys.filegroups fg ON fg.data_space_id = dds.data_space_id
            WHERE s.name = %s AND t.name = %s
            GROUP BY p.partition_number, p.rows, rv.value, fg.name, pf.boundary_value_on_right
            ORDER BY p.partition_number ASC
            """,
            (schema_name, table_name),
            step="采集 SQL Server 分区与文件组容量 (sys.partitions)",
            audit=audit,
            max_rows=MAX_DISPLAY_PARTITIONS,
            timeout_sec=10,
            optional=True,
        )
        partitions: List[Dict[str, Any]] = []
        if ok and rows and len(rows) > 1:
            for idx, r in enumerate(rows, start=1):
                bval = str(r[3] if r[3] is not None else "MAXVALUE")
                side = "RIGHT" if r[5] else "LEFT"
                partitions.append(
                    {
                        "ordinal": idx,
                        "partition_name": f"P{r[0]}",
                        "subpartition_name": "",
                        "parent_partition": "",
                        "level": 1,
                        "boundary": f"RANGE {side}: {bval}",
                        "row_count": safe_nonneg_int(r[1]) or 0,
                        "size_bytes": safe_nonneg_int(r[2]),
                        "index_bytes": None,
                        "tablespace": str(r[4] or "PRIMARY"),
                    }
                )
        return {
            "schema_name": schema_name,
            "table_name": table_name,
            "is_partitioned": len(partitions) > 1,
            "stats_source": "catalog",
            "supports_exact_mode": False,
            "supports_node_distribution": False,
            "table_row_count": sum(int(p["row_count"]) for p in partitions),
            "table_total_bytes": sum(int(p["size_bytes"] or 0) for p in partitions if p.get("size_bytes") is not None) or None,
            "definition": {
                "partition_strategy": "RANGE" if len(partitions) > 1 else "NONE",
                "partition_keys": [],
                "partition_expression": "",
                "partition_clause": "",
                "subpartition_strategy": "NONE",
                "subpartition_keys": [],
                "distribute_strategy": "",
                "distribute_keys": [],
                "distribute_clause": "",
                "storage_engine": "SQL Server",
                "properties": {},
            },
            "partitions": partitions,
            "nodes": [],
            "raw_ddl": "",
        }

    def _inspect_sqlite(
        self,
        conn: Any,
        profile: ConnectionProfile,
        flavor: Dict[str, str],
        schema_name: str,
        table_name: str,
        cached_meta: Optional[TableMeta],
        audit: List[Dict[str, Any]],
        warnings: List[str],
    ) -> Dict[str, Any]:
        fq = qualify_table_ref(schema_name, table_name, "SQLITE", "SQLITE")
        _, m_rows, ok_m = self._query(
            conn,
            profile,
            "SELECT name, type, sql FROM sqlite_master WHERE LOWER(name) = LOWER(%s) AND type IN ('table', 'view') LIMIT 1",
            (table_name,),
            step="读取 SQLite 表定义 (sqlite_master)",
            audit=audit,
            max_rows=1,
            timeout_sec=5,
            optional=False,
        )
        if not ok_m or not m_rows:
            raise LookupError(f"未在 SQLite 数据库中找到表 {table_name}")

        actual_tbl = str(m_rows[0][0])
        raw_ddl = str(m_rows[0][2] or "")

        fq_actual = qualify_table_ref("main", actual_tbl, "SQLITE", "SQLITE")
        _, c_rows, ok_c = self._query(
            conn,
            profile,
            f"SELECT COUNT(*) FROM {fq_actual}",
            step="统计 SQLite 表总行数",
            audit=audit,
            max_rows=1,
            timeout_sec=8,
            optional=True,
        )
        total_rows = safe_nonneg_int(c_rows[0][0]) if (ok_c and c_rows) else 0

        # 若未命中 TableMeta 缓存，直接通过 PRAGMA table_info 补齐字段清单供字段分布试算
        columns: List[Dict[str, Any]] = []
        if not (cached_meta and cached_meta.columns):
            _, ti_rows, ok_ti = self._query(
                conn,
                profile,
                f"PRAGMA table_info({fq_actual})",
                step="读取 SQLite 表字段结构 (PRAGMA table_info)",
                audit=audit,
                max_rows=500,
                timeout_sec=5,
                optional=True,
            )
            if ok_ti:
                for ir in ti_rows:
                    columns.append(
                        {
                            "column_name": str(ir[1]),
                            "data_type": str(ir[2] or "TEXT"),
                            "is_primary_key": int(ir[5] or 0) > 0,
                            "column_comment": "",
                        }
                    )

        total_bytes = None
        _, dbstat_rows, ok_dbstat = self._query(
            conn,
            profile,
            "SELECT SUM(pgsize) FROM dbstat WHERE name = %s",
            (actual_tbl,),
            step="估算 SQLite 表占用字节 (dbstat)",
            audit=audit,
            max_rows=1,
            timeout_sec=5,
            optional=True,
            note_on_fail="当前 SQLite 未启用 dbstat 虚拟表，跳过字节估算",
        )
        if ok_dbstat and dbstat_rows and dbstat_rows[0][0] is not None:
            total_bytes = safe_nonneg_int(dbstat_rows[0][0])

        warnings.append("SQLite 原生不支持分区表；可使用下方「按字段分析分布」实时查看任意字段的数据倾斜与热点取值")

        return {
            "schema_name": "main",
            "table_name": actual_tbl,
            "is_partitioned": False,
            "stats_source": "exact",
            "table_row_count_exact": True,
            "supports_exact_mode": False,
            "supports_node_distribution": False,
            "table_row_count": total_rows or 0,
            "table_total_bytes": total_bytes,
            "definition": {
                "partition_strategy": "NONE",
                "partition_keys": [],
                "partition_expression": "",
                "partition_clause": "",
                "subpartition_strategy": "NONE",
                "subpartition_keys": [],
                "distribute_strategy": "",
                "distribute_keys": [],
                "distribute_clause": "",
                "storage_engine": "SQLite B-Tree",
                "properties": {},
            },
            "partitions": [],
            "nodes": [],
            "columns": columns,
            "raw_ddl": raw_ddl,
        }

    def _inspect_generic_jdbc(
        self,
        conn: Any,
        profile: ConnectionProfile,
        flavor: Dict[str, str],
        schema_name: str,
        table_name: str,
        cached_meta: Optional[TableMeta],
        mode: str,
        timeout_sec: int,
        audit: List[Dict[str, Any]],
        warnings: List[str],
    ) -> Dict[str, Any]:
        fq = qualify_table_ref(schema_name, table_name, profile.db_type, flavor["engine"])
        total_rows = cached_meta.row_count if cached_meta else 0
        stats_source = "catalog"
        if mode == "exact":
            _, c_rows, ok_c = self._query(
                conn,
                profile,
                f"SELECT COUNT(*) FROM {fq}",
                step="统计表总行数 (通用 JDBC)",
                audit=audit,
                max_rows=1,
                timeout_sec=timeout_sec,
                optional=True,
            )
            if ok_c and c_rows:
                total_rows = safe_nonneg_int(c_rows[0][0]) or 0
                stats_source = "exact"

        warnings.append(f"当前自定义 JDBC 引擎（{flavor['label']}）未匹配专属分区系统表，可直接通过下方「按字段分析分布」评估数据倾斜")
        return {
            "schema_name": schema_name,
            "table_name": table_name,
            "is_partitioned": False,
            "stats_source": stats_source,
            "supports_exact_mode": True,
            "supports_node_distribution": False,
            "table_row_count": total_rows,
            "table_total_bytes": None,
            "definition": {
                "partition_strategy": "NONE",
                "partition_keys": list(cached_meta.partition_keys) if cached_meta else [],
                "partition_expression": "",
                "partition_clause": cached_meta.partition_clause if cached_meta else "",
                "subpartition_strategy": "NONE",
                "subpartition_keys": [],
                "distribute_strategy": "",
                "distribute_keys": list(cached_meta.distribute_keys) if cached_meta else [],
                "distribute_clause": cached_meta.distribute_clause if cached_meta else "",
                "storage_engine": flavor["label"],
                "properties": {},
            },
            "partitions": [],
            "nodes": [],
            "raw_ddl": cached_meta.raw_ddl if cached_meta else "",
        }
