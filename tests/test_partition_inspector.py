"""Data.O.G v5.4.0 跨数据库分区表、数据分布与倾斜透视全链路自动化回归测试."""

from __future__ import annotations

import contextlib
import datetime
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from app import create_app, resolve_static_dir
from core.platform.context import PlatformContext
from core.platform.driver_manager import JdbcConnectionAdapter
from core.platform.inceptor_client import InceptorThriftClient
from core.platform.license_hub import (
    SCOPE_GLOBAL,
    ed25519_derive_pubkey,
    issue_activation_code_for_seed,
)
from core.platform.models import ColumnMeta
from modules.data_explorer.partition_dialects import (
    build_column_distribution_sql,
    build_exact_partition_count_batches,
    build_partition_preview_sql,
    detect_engine_flavor,
    parse_doris_show_partitions,
    parse_doris_show_tablets,
    parse_inceptor_ddl_and_describe,
    parse_inceptor_show_partitions,
    parse_mysql_family_ddl,
)
from modules.data_explorer.partition_metrics import (
    build_partition_insights,
    compute_distribution_skew,
    parse_human_size_to_bytes,
)
from tests.test_modules_and_api import TestClient


def _activate_test_ctx(ctx: PlatformContext) -> None:
    seed = b"dataog-partition-v54-test-seed01"
    ctx.license_hub._bind_test_pubkey(ed25519_derive_pubkey(seed))
    code = issue_activation_code_for_seed(
        seed,
        scope=SCOPE_GLOBAL,
        duration_days=90,
        expiry_date=datetime.date.today() + datetime.timedelta(days=89),
    )
    ctx.license_hub.activate(code)


class _FakeDbApiCursor:
    def __init__(self, handler):
        self._handler = handler
        self.description = None
        self._rows = []

    def execute(self, sql, params=None):
        cols, rows = self._handler(sql, params)
        self.description = [(c,) for c in cols] if cols else None
        self._rows = list(rows)

    def fetchmany(self, size=100):
        out = self._rows[:size]
        self._rows = self._rows[size:]
        return out

    def fetchall(self):
        out = list(self._rows)
        self._rows = []
        return out

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class _FakeDbApiConn:
    def __init__(self, handler):
        self._handler = handler
        self.closed = 0
        self.open = True
        self.autocommit = False
        self.rollbacks = 0

    def cursor(self):
        return _FakeDbApiCursor(self._handler)

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = 1
        self.open = False


class _FakeJdbcAdapter(JdbcConnectionAdapter):
    def __init__(self, handler, product_name="Oracle", product_version="19.0.0"):
        self._handler = handler
        self._product_name = product_name
        self._product_version = product_version
        self._readonly = True
        self.rollbacks = 0

        class _FakeDbmd:
            def __init__(self, pn, pv):
                self._pn = pn
                self._pv = pv

            def getDatabaseProductName(self):
                return self._pn

            def getDatabaseProductVersion(self):
                return self._pv

        class _FakeRaw:
            def __init__(self, pn, pv):
                self._dbmd = _FakeDbmd(pn, pv)

            def getMetaData(self):
                return self._dbmd

            def isClosed(self):
                return False

            def close(self):
                pass

            def rollback(self):
                pass

            def getAutoCommit(self):
                return False

            def setAutoCommit(self, _v):
                pass

            def setReadOnly(self, _v):
                pass

        self.raw_jdbc_conn = _FakeRaw(product_name, product_version)

    def cursor(self):
        handler = self._handler

        class _Cur(_FakeDbApiCursor):
            def execute(self, sql, params=None, timeout_sec=0, max_rows=0):
                super().execute(sql, params)
                return self

        return _Cur(handler)

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass


class _FakeInceptorConn(InceptorThriftClient):
    def __init__(self, handler):
        self._handler = handler
        self._sock = object()

    def execute_query_with_meta(self, sql, max_rows=500):
        cols, rows = self._handler(sql)
        col_metas = [ColumnMeta(idx + 1, c, "STRING") for idx, c in enumerate(cols)]
        truncated = len(rows) > max_rows
        return col_metas, rows[:max_rows], truncated

    def close(self):
        self._sock = None


class TestPartitionInspectorV54(unittest.TestCase):
    def test_partition_metrics_and_size_parser(self) -> None:
        """验证容量单位解析、均衡/严重倾斜统计、空统计防误判与 MPP 节点敏感度阈值."""
        self.assertEqual(parse_human_size_to_bytes("12.5 MB"), int(round(12.5 * 1024 * 1024)))
        self.assertEqual(parse_human_size_to_bytes("2 GiB"), 2 * 1024 ** 3)
        self.assertEqual(parse_human_size_to_bytes("0.000 "), 0)
        self.assertIsNone(parse_human_size_to_bytes("N/A"))

        # 1. 完全均匀分布
        uniform = [{"partition_name": f"p_{i}", "row_count": 10000} for i in range(1, 9)]
        m_u, rows_u = compute_distribution_skew(uniform, value_key="row_count")
        self.assertEqual(m_u["health_level"], "healthy")
        self.assertAlmostEqual(m_u["gini"], 0.0, places=3)
        self.assertAlmostEqual(m_u["max_avg_ratio"], 1.0, places=2)
        self.assertTrue(all(r["status_tag"] == "normal" for r in rows_u))

        # 2. 高度倾斜 + 空分区
        skewed = [
            {"partition_name": "p_hot", "row_count": 900000},
            {"partition_name": "p_2", "row_count": 40000},
            {"partition_name": "p_3", "row_count": 35000},
            {"partition_name": "p_4", "row_count": 25000},
            {"partition_name": "p_e1", "row_count": 0},
            {"partition_name": "p_e2", "row_count": 0},
            {"partition_name": "p_e3", "row_count": 0},
        ]
        m_s, rows_s = compute_distribution_skew(skewed, value_key="row_count")
        self.assertEqual(m_s["health_level"], "severe")
        self.assertEqual(m_s["top1_name"], "p_hot")
        self.assertEqual(m_s["empty_count"], 3)
        self.assertEqual(rows_s[0]["status_tag"], "hotspot")
        self.assertEqual(rows_s[-1]["status_tag"], "empty")
        insights = build_partition_insights(
            is_partitioned=True,
            engine_label="DWS",
            stats_source="catalog",
            partition_metrics=m_s,
            node_metrics=None,
        )
        self.assertTrue(any("p_hot" in ins["text"] for ins in insights))
        self.assertTrue(any("空分区" in ins["text"] for ins in insights))

        # 3. 统计缺失（全 0 且未实测）：绝不能误报分布均衡，必须提示 run_exact
        zero_parts = [{"partition_name": f"p_{i}", "row_count": 0} for i in range(4)]
        m_z, _ = compute_distribution_skew(zero_parts, value_key="row_count", stats_reliable=False)
        self.assertEqual(m_z["health_level"], "unavailable")
        ins_z = build_partition_insights(
            is_partitioned=True,
            engine_label="Oracle",
            stats_source="catalog",
            partition_metrics=m_z,
            node_metrics=None,
        )
        self.assertTrue(any(ins.get("action") == "run_exact" for ins in ins_z))

        # 4. MPP 节点倾斜（DWS DN 35% 偏差应判严重）
        dn_nodes = [
            {"node_name": "dn_6001", "size_bytes": 1800},
            {"node_name": "dn_6002", "size_bytes": 1000},
            {"node_name": "dn_6003", "size_bytes": 1000},
            {"node_name": "dn_6004", "size_bytes": 1000},
        ]
        m_dn, _ = compute_distribution_skew(
            dn_nodes, value_key="size_bytes", name_key="node_name", is_mpp_node=True
        )
        self.assertEqual(m_dn["health_level"], "severe")
        self.assertGreater(m_dn["node_skew_pct"], 40.0)

    def test_cross_dialect_detection_parsers_and_sql_builders(self) -> None:
        """验证 15+ 数据库子引擎识别、DDL/SHOW 输出解析与安全跨方言 SQL 生成."""
        self.assertEqual(detect_engine_flavor("MYSQL", version_comment="StarRocks 3.2.4")["engine"], "STARROCKS")
        self.assertEqual(detect_engine_flavor("MYSQL", version_text="5.7.99-Doris-2.1.3")["engine"], "DORIS")
        self.assertEqual(detect_engine_flavor("MYSQL", version_text="5.7.25-OceanBase_CE-v4.2.1")["engine"], "OCEANBASE")
        self.assertEqual(detect_engine_flavor("MYSQL", version_text="8.0.11-TiDB-v7.5.1")["engine"], "TIDB")
        self.assertEqual(detect_engine_flavor("PGSQL", version_text="openGauss 5.0.0")["engine"], "OPENGAUSS")
        self.assertEqual(detect_engine_flavor("GBASE", jdbc_url="jdbc:gbasedbt-sqli://h:9088/db")["engine"], "GBASE8S")
        self.assertEqual(detect_engine_flavor("CUSTOM_JDBC", product_name="ClickHouse")["engine"], "CLICKHOUSE")
        self.assertEqual(detect_engine_flavor("CUSTOM_JDBC", product_name="Microsoft SQL Server")["engine"], "SQLSERVER")

        # Doris / StarRocks DDL + SHOW PARTITIONS + SHOW TABLETS
        doris_ddl = """
        CREATE TABLE `dw`.`t_sales` (
          `dt` date NOT NULL,
          `user_id` bigint NOT NULL
        ) ENGINE=OLAP
        PARTITION BY RANGE(`dt`) (
          PARTITION p202601 VALUES [('2026-01-01'), ('2026-02-01'))
        )
        DISTRIBUTED BY HASH(`user_id`) BUCKETS 32
        PROPERTIES ("replication_num" = "3", "dynamic_partition.enable" = "true");
        """
        d_info = parse_mysql_family_ddl(doris_ddl)
        self.assertEqual(d_info["partition_strategy"], "RANGE")
        self.assertEqual(d_info["partition_keys"], ["dt"])
        self.assertEqual(d_info["distribute_strategy"], "HASH")
        self.assertEqual(d_info["distribute_keys"], ["user_id"])
        self.assertEqual(d_info["bucket_count"], 32)
        self.assertEqual(d_info["properties"].get("replication_num"), "3")

        p_list, p_meta = parse_doris_show_partitions(
            ["PartitionName", "PartitionKey", "Range", "DistributionKey", "Buckets", "DataSize", "RowCount", "State"],
            [
                ["p202601", "dt", "[2026-01-01, 2026-02-01)", "user_id", 32, "128.5 MB", 500000, "NORMAL"],
                ["p202602", "dt", "[2026-02-01, 2026-03-01)", "user_id", 32, "12.0 MB", 50000, "NORMAL"],
            ],
        )
        self.assertEqual(len(p_list), 2)
        self.assertEqual(p_list[0]["row_count"], 500000)
        self.assertGreater(p_list[0]["size_bytes"], 100 * 1024 * 1024)
        self.assertEqual(p_meta["bucket_count"], 32)

        be_nodes = parse_doris_show_tablets(
            ["TabletId", "BackendId", "DataSize", "RowCount", "State"],
            [
                [1, 10001, "64 MB", 200000, "NORMAL"],
                [2, 10001, "32 MB", 100000, "NORMAL"],
                [3, 10002, "16 MB", 50000, "NORMAL"],
            ],
        )
        self.assertEqual(be_nodes[0]["node_name"], "BE-10001")
        self.assertEqual(be_nodes[0]["row_count"], 300000)
        self.assertEqual(be_nodes[0]["tablet_count"], 2)

        # Inceptor RANGE DDL + SHOW PARTITIONS URL 解码与默认分区
        inc_ddl = """
        CREATE TABLE `dwd`.`t_tx`( `id` bigint, `tx_date` date )
        PARTITIONED BY RANGE (`tx_date` date) (
          PARTITION p202601 VALUES LESS THAN ('2026-02-01'),
          PARTITION p202602 VALUES LESS THAN ('2026-03-01')
        )
        CLUSTERED BY (`id`) INTO 16 BUCKETS
        STORED AS HOLODESK
        """
        inc_parsed = parse_inceptor_ddl_and_describe(inc_ddl, [])
        self.assertEqual(inc_parsed["partition_strategy"], "RANGE")
        self.assertEqual(inc_parsed["partition_keys"], ["tx_date"])
        self.assertEqual(inc_parsed["bucket_count"], 16)
        self.assertEqual(inc_parsed["storage_format"], "HOLODESK")
        self.assertIn("p202601", inc_parsed["ddl_partition_bounds"])

        sp = parse_inceptor_show_partitions(
            [["dt='2026-01-01'/region=east%20zone"], ["dt=__HIVE_DEFAULT_PARTITION__/region=west"]],
            strategy="MULTI_LEVEL",
        )
        self.assertEqual(sp[0]["kv_pairs"], [("dt", "2026-01-01"), ("region", "east zone")])
        self.assertIn("IS NULL", sp[1]["predicate"])

        # 跨方言单分区预览 SQL 与字段分布 SQL 安全防注入
        self.assertIn('PARTITION ("p1")', build_partition_preview_sql("DWS", "DWS", "dwd", "t1", {"partition_name": "p1"}))
        self.assertIn("WHERE ROWNUM <= 200", build_partition_preview_sql("ORACLE", "ORACLE", "HR", "EMP", {"partition_name": "P2026"}))
        self.assertIn('"dwd"."t1_p2026"', build_partition_preview_sql("PGSQL", "PGSQL", "dwd", "t1", {"partition_name": "t1_p2026", "child_schema_name": "dwd", "child_table_name": "t1_p2026"}))

        s_ora, t_ora = build_column_distribution_sql("ORACLE", "ORACLE", "HR", "EMP", "DEPT_ID", top_n=20)
        self.assertIn("COUNT(DISTINCT", s_ora)
        self.assertIn("ROWNUM <= 20", t_ora)

        _, t_db2 = build_column_distribution_sql("DB2", "DB2", "DW", "FACT", "ORG_ID", top_n=15)
        self.assertIn("FETCH FIRST 15 ROWS ONLY", t_db2)

        with self.assertRaises(ValueError):
            build_column_distribution_sql("PGSQL", "PGSQL", "public", "t1", "c1", where_clause="1=1; DROP TABLE t1")

        # Exact batch 规划
        pg_plan = build_exact_partition_count_batches(
            "PGSQL", "PGSQL", "public", "events", [{"partition_name": "events_p1", "child_oid": 12345}]
        )
        self.assertEqual(pg_plan["kind"], "pg_tableoid")
        self.assertIn("GROUP BY tableoid", pg_plan["queries"][0])

    def test_end_to_end_sqlite_api_and_column_skew(self) -> None:
        """端到端验证 SQLite 真实库：分区探查降级提示、字段倾斜分布试算、WHERE 防注入与 SQL 存证."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "demo_skew.db")
            with contextlib.closing(sqlite3.connect(db_path)) as sc:
                sc.execute(
                    """
                    CREATE TABLE t_orders (
                        id INTEGER PRIMARY KEY,
                        region TEXT,
                        amount REAL
                    )
                    """
                )
                rows = (
                    [(i, "华东", 100.0) for i in range(1, 81)]
                    + [(i, "华北", 80.0) for i in range(81, 93)]
                    + [(i, "华南", 60.0) for i in range(93, 98)]
                    + [(98, None, 50.0), (99, None, 50.0), (100, "西北", 10.0)]
                )
                sc.executemany("INSERT INTO t_orders VALUES (?, ?, ?)", rows)
                sc.commit()

            app = create_app(private_root=tmp)
            ctx: PlatformContext = app.state.platform_ctx
            _activate_test_ctx(ctx)
            client = TestClient(app)

            conn_res = client.post(
                "/api/platform/connections",
                json={
                    "name": "本地SQLite测试库",
                    "driver_track": "NATIVE",
                    "db_type": "SQLITE",
                    "sqlite_path": db_path,
                    "default_schema": "main",
                    "auto_refresh_metadata": True,
                },
            )
            self.assertEqual(conn_res.status_code, 200, conn_res.text)
            cid = conn_res.json()["connection"]["connection_id"]

            # 1. 分区透视
            resp = client.post(
                "/api/modules/data_explorer/partitions/inspect",
                json={"connection_id": cid, "schema_name": "main", "table_name": "t_orders", "mode": "fast"},
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            rep = resp.json()["report"]
            self.assertFalse(rep["is_partitioned"])
            self.assertEqual(rep["engine"], "SQLITE")
            self.assertEqual(rep["summary"]["total_rows"], 100)
            self.assertGreaterEqual(len(rep["columns"]), 3)
            self.assertTrue(len(rep["sql_audit"]) >= 2)

            # 2. 字段值倾斜分布试算
            p_resp = client.post(
                "/api/modules/data_explorer/partitions/profile-column",
                json={
                    "connection_id": cid,
                    "schema_name": "main",
                    "table_name": "t_orders",
                    "column_name": "region",
                    "top_n": 10,
                },
            )
            self.assertEqual(p_resp.status_code, 200, p_resp.text)
            prof = p_resp.json()["profile"]
            self.assertEqual(prof["total_rows"], 100)
            self.assertEqual(prof["null_rows"], 2)
            self.assertEqual(prof["buckets"][0]["partition_name"], "华东")
            self.assertEqual(prof["buckets"][0]["row_count"], 80)
            self.assertEqual(prof["buckets"][0]["global_share_pct"], 80.0)
            self.assertIn(prof["skew"]["health_level"], ("moderate", "severe"))

            # 3. WHERE 过滤注入拦截
            bad_resp = client.post(
                "/api/modules/data_explorer/partitions/profile-column",
                json={
                    "connection_id": cid,
                    "schema_name": "main",
                    "table_name": "t_orders",
                    "column_name": "region",
                    "where_clause": "1=1 UNION SELECT name FROM sqlite_master",
                },
            )
            self.assertEqual(bad_resp.status_code, 400)

            # 4. Schema 分区表扫描优雅提示
            sc_resp = client.post(
                "/api/modules/data_explorer/partitions/scan-schema",
                json={"connection_id": cid, "schema_name": "main"},
            )
            self.assertEqual(sc_resp.status_code, 200)
            self.assertEqual(sc_resp.json()["total"], 0)
            self.assertIn("SQLite", sc_resp.json()["note"])

    def test_multi_database_service_dws_pg_starrocks_inceptor_oracle_db2(self) -> None:
        """全引擎仿真测试：验证 DWS(含回退与DN倾斜)、PG(含tableoid精确计数)、StarRocks(含只读回退+BE倾斜)、Inceptor、Oracle(含LONG规避)与 Db2."""
        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(private_root=tmp)
            ctx: PlatformContext = app.state.platform_ctx
            _activate_test_ctx(ctx)
            client = TestClient(app)

            # 1) 华为云 DWS：模拟 pg_partition_size 失败后 rollback 自动回退 + table_distribution DN 倾斜 + exact 模式
            dws_id = ctx.connection_hub.save_profile(
                {"name": "生产DWS", "db_type": "DWS", "host": "10.0.0.1", "port": 8000, "dbname": "dw", "user": "u"}
            ).connection_id

            def dws_handler(sql, params):
                low = sql.lower()
                if "select version()" in low:
                    return ["version"], [("GaussDB(DWS) 8.2.1",)]
                if "pg_get_tabledef" in low:
                    return ["def"], [
                        (
                            "CREATE TABLE dwd.t_fact (cust_id varchar(32), dt date) "
                            "WITH (orientation=column) DISTRIBUTE BY HASH(cust_id) "
                            "PARTITION BY RANGE (dt) (PARTITION p1 VALUES LESS THAN ('2026-02-01'));",
                        )
                    ]
                if "from pg_catalog.pg_class" in low and "pg_partition pc" not in low:
                    return ["oid", "nsp", "rel", "kind", "pt", "tup", "pg", "opt", "tb", "tot"], [
                        (9901, "dwd", "t_fact", "r", "p", 500000, 1200, "orientation=column", 104857600, 125829120)
                    ]
                if "pgxc_class" in low:
                    return ["loc", "dk", "grp"], [("H", "cust_id", "group_version1")]
                if "pg_partition pc" in low:
                    return ["nsp", "rel", "strat", "cnt", "rows"], [("dwd", "t_fact", "r", 4, 500000)]
                if "parttype = 'r'" in low:
                    return ["ps", "itv", "nm"], [("r", "", "t_fact")]
                if "pg_partition_size" in low:
                    raise RuntimeError("permission denied for function pg_partition_size")
                if "from pg_catalog.pg_partition p" in low:
                    return ["oid", "nm", "ps", "bd", "tup", "pg", "ts", "sz"], [
                        (101, "p202601", "r", "2026-02-01", 420000, 900, "pg_default", None),
                        (102, "p202602", "r", "2026-03-01", 60000, 200, "pg_default", None),
                        (103, "p202603", "r", "2026-04-01", 20000, 100, "pg_default", None),
                        (104, "p202604", "r", "2026-05-01", 0, 0, "pg_default", None),
                    ]
                if "table_distribution" in low:
                    return ["nodename", "dnsize"], [
                        ("dn_6001", 90_000_000),
                        ("dn_6002", 20_000_000),
                        ("dn_6003", 18_000_000),
                        ("dn_6004", 17_000_000),
                    ]
                if "union all" in low and "partition (" in low:
                    return ["part_key", "exact_rows"], [
                        ("p202601", 430000),
                        ("p202602", 62000),
                        ("p202603", 18000),
                        ("p202604", 0),
                    ]
                if "xc_node_id" in low:
                    return ["node_name", "row_cnt"], [
                        ("dn_6001", 310000),
                        ("dn_6002", 70000),
                        ("dn_6003", 65000),
                        ("dn_6004", 65000),
                    ]
                if "pg_partition pc" in low:
                    return ["nsp", "rel", "strat", "cnt", "rows"], [("dwd", "t_fact", "r", 4, 500000)]
                return [], []

            fake_dws_conn = _FakeDbApiConn(dws_handler)
            with mock.patch.object(ctx.driver_manager, "open_connection", return_value=fake_dws_conn):
                r_dws = client.post(
                    "/api/modules/data_explorer/partitions/inspect",
                    json={"connection_id": dws_id, "schema_name": "dwd", "table_name": "t_fact", "mode": "exact"},
                )
            self.assertEqual(r_dws.status_code, 200, r_dws.text)
            rep_dws = r_dws.json()["report"]
            self.assertTrue(rep_dws["is_partitioned"])
            self.assertEqual(rep_dws["engine"], "DWS")
            self.assertEqual(rep_dws["stats_source"], "exact")
            self.assertEqual(rep_dws["summary"]["partition_count"], 4)
            self.assertEqual(rep_dws["summary"]["total_rows"], 510000)
            self.assertEqual(rep_dws["definition"]["distribute_keys"], ["cust_id"])
            self.assertEqual(len(rep_dws["nodes"]), 4)
            self.assertEqual(rep_dws["skew"]["by_nodes"]["health_level"], "severe")
            self.assertGreaterEqual(fake_dws_conn.rollbacks, 1)  # pg_partition_size 失败后已自动 rollback

            with mock.patch.object(ctx.driver_manager, "open_connection", return_value=_FakeDbApiConn(dws_handler)):
                r_scan = client.post(
                    "/api/modules/data_explorer/partitions/scan-schema",
                    json={"connection_id": dws_id, "schema_name": "dwd"},
                )
            self.assertEqual(r_scan.status_code, 200)
            self.assertEqual(r_scan.json()["total"], 1)

            # 2) PostgreSQL 16 声明式分区 + tableoid 单条精确统计
            pg_id = ctx.connection_hub.save_profile(
                {"name": "PG16", "db_type": "PGSQL", "host": "10.0.0.2", "port": 5432, "dbname": "app", "user": "pg"}
            ).connection_id

            def pg_handler(sql, params):
                low = sql.lower()
                if "select version()" in low:
                    return ["v"], [("PostgreSQL 16.2",)]
                if "from pg_catalog.pg_class c" in low and "pg_inherits" not in low:
                    return ["oid", "n", "r", "k", "t", "p", "tb", "tot", "opt"], [
                        (2001, "public", "events", "p", 0, 0, 0, 0, "")
                    ]
                if "pg_partitioned_table" in low:
                    return ["strat", "def"], [("r", "RANGE (created_at)")]
                if "with recursive part_tree" in low:
                    return ["oid", "sch", "nm", "k", "lvl", "par", "bd", "rows", "dead", "db", "tb", "ts", "la"], [
                        (2011, "public", "events_2026_01", "r", 1, "", "FOR VALUES FROM ('2026-01-01') TO ('2026-02-01')", 1000, 12, 81920, 98304, "pg_default", "2026-02-01"),
                        (2012, "public", "events_2026_02", "r", 1, "", "FOR VALUES FROM ('2026-02-01') TO ('2026-03-01')", 950, 5, 73728, 90112, "pg_default", "2026-03-01"),
                    ]
                if "group by tableoid" in low:
                    return ["oid", "nsp", "rel", "cnt"], [
                        (2011, "public", "events_2026_01", 1050),
                        (2012, "public", "events_2026_02", 950),
                    ]
                return [], []

            with mock.patch.object(ctx.driver_manager, "open_connection", return_value=_FakeDbApiConn(pg_handler)):
                r_pg = client.post(
                    "/api/modules/data_explorer/partitions/inspect",
                    json={"connection_id": pg_id, "schema_name": "public", "table_name": "events", "mode": "exact"},
                )
            self.assertEqual(r_pg.status_code, 200, r_pg.text)
            rep_pg = r_pg.json()["report"]
            self.assertEqual(rep_pg["engine"], "PGSQL")
            self.assertEqual(rep_pg["summary"]["total_rows"], 2000)
            self.assertEqual(rep_pg["skew"]["primary"]["health_level"], "healthy")
            self.assertIn("events_2026_01", rep_pg["partitions"][0]["preview_sql"])

            # 3) StarRocks 经 MYSQL 模板接入：验证 readonly 失败平滑回退 probe_session + BE 节点倾斜
            sr_id = ctx.connection_hub.save_profile(
                {"name": "StarRocks分析库", "db_type": "MYSQL", "host": "10.0.0.3", "port": 9030, "dbname": "olap", "user": "root"}
            ).connection_id

            def sr_handler(sql, params):
                low = sql.lower()
                if "version_comment" in low:
                    return ["v", "vc"], [("5.1.0", "StarRocks version 3.2.8")]
                if "show create table" in low:
                    return ["Table", "Create Table"], [
                        (
                            "t_ods",
                            "CREATE TABLE `t_ods` (`dt` date, `uid` bigint) ENGINE=OLAP "
                            "PARTITION BY RANGE(`dt`) (PARTITION p1 VALUES LESS THAN ('2026-02-01')) "
                            "DISTRIBUTED BY HASH(`uid`) BUCKETS 16 PROPERTIES ('replication_num' = '3')",
                        )
                    ]
                if "show partitions from" in low:
                    return ["PartitionName", "PartitionKey", "Range", "DistributionKey", "Buckets", "DataSize", "RowCount", "State"], [
                        ["p202601", "dt", "[2026-01-01, 2026-02-01)", "uid", 16, "200 MB", 200000, "NORMAL"],
                        ["p202602", "dt", "[2026-02-01, 2026-03-01)", "uid", 16, "195 MB", 198000, "NORMAL"],
                    ]
                if "show tablets from" in low:
                    raise RuntimeError("StarRocks uses SHOW TABLET FROM")
                if "show tablet from" in low:
                    return ["TabletId", "BackendId", "DataSize", "RowCount", "State"], [
                        [11, 1001, "150 MB", 150000, "NORMAL"],
                        [12, 1002, "148 MB", 149000, "NORMAL"],
                        [13, 1003, "97 MB", 99000, "NORMAL"],
                    ]
                return [], []

            def open_sr_conn(profile, timeout_sec=10, *, readonly=False):
                if readonly:
                    raise RuntimeError("START TRANSACTION READ ONLY not supported in StarRocks")
                return _FakeDbApiConn(sr_handler)

            with mock.patch.object(ctx.driver_manager, "open_connection", side_effect=open_sr_conn):
                r_sr = client.post(
                    "/api/modules/data_explorer/partitions/inspect",
                    json={"connection_id": sr_id, "schema_name": "olap", "table_name": "t_ods", "mode": "fast"},
                )
            self.assertEqual(r_sr.status_code, 200, r_sr.text)
            rep_sr = r_sr.json()["report"]
            self.assertEqual(rep_sr["engine"], "STARROCKS")
            self.assertEqual(len(rep_sr["nodes"]), 3)
            self.assertEqual(rep_sr["definition"]["bucket_count"], 16)

            # 4) 星环 Inceptor：单值多分区 + exact 模式自动发现空分区
            inc_id = ctx.connection_hub.save_profile(
                {"name": "星环Inceptor", "db_type": "INCEPTOR", "host": "10.0.0.4", "port": 10000, "dbname": "dw", "user": "hive"}
            ).connection_id

            def inc_handler(sql):
                up = sql.upper()
                if up.startswith("DESCRIBE FORMATTED"):
                    return ["col_name", "data_type", "comment"], [
                        ["id", "bigint", ""],
                        ["# Partition Information", "", ""],
                        ["dt", "string", "日期"],
                        ["# Detailed Table Information", "", ""],
                        ["Location:", "hdfs://ns/dw/t_log", ""],
                        ["Num Buckets:", "8", ""],
                        ["Bucket Columns:", "[id]", ""],
                        ["InputFormat:", "org.apache.hadoop.hive.ql.io.orc.OrcInputFormat", ""],
                    ]
                if up.startswith("SHOW CREATE TABLE"):
                    return ["createtab_stmt"], [["CREATE TABLE dw.t_log (id bigint) PARTITIONED BY (dt string) STORED AS ORC"]]
                if up.startswith("SHOW PARTITIONS"):
                    return ["partition"], [["dt=2026-01-01"], ["dt=2026-01-02"], ["dt=2026-01-03"]]
                if "GROUP BY" in up:
                    return ["dt", "exact_rows"], [["2026-01-01", 80000], ["2026-01-02", 20000]]
                return [], []

            with mock.patch.object(ctx.driver_manager, "open_connection", return_value=_FakeInceptorConn(inc_handler)):
                r_inc = client.post(
                    "/api/modules/data_explorer/partitions/inspect",
                    json={"connection_id": inc_id, "schema_name": "dw", "table_name": "t_log", "mode": "exact"},
                )
            self.assertEqual(r_inc.status_code, 200, r_inc.text)
            rep_inc = r_inc.json()["report"]
            self.assertEqual(rep_inc["engine"], "INCEPTOR")
            self.assertEqual(rep_inc["summary"]["partition_count"], 3)
            self.assertEqual(rep_inc["summary"]["empty_partition_count"], 1)  # 2026-01-03 未命中 GROUP BY -> 空分区
            self.assertEqual(rep_inc["definition"]["bucket_count"], 8)

            # 5) Oracle JDBC：验证 INTERVAL 列回退、LONG HIGH_VALUE 安全直读、DBMS_METADATA 无权自动合成 DDL
            ora_id = ctx.connection_hub.save_profile(
                {"name": "核心Oracle", "driver_track": "JDBC", "db_type": "ORACLE", "jdbc_url": "jdbc:oracle:thin:@//10.0.0.5:1521/orcl", "default_schema": "CORE"}
            ).connection_id

            def ora_handler(sql, params):
                up = sql.upper()
                self.assertNotIn("TO_CHAR(HIGH_VALUE)", up)
                if "FROM ALL_PART_TABLES" in up and "INTERVAL" in up:
                    raise RuntimeError("ORA-00904: INTERVAL invalid identifier")
                if "FROM ALL_PART_TABLES" in up:
                    return ["OWNER", "TABLE_NAME", "PT", "SPT", "CNT", "TS", "ITV"], [
                        ("CORE", "T_LEDGER", "RANGE", "NONE", 2, "USERS", None)
                    ]
                if "ALL_PART_KEY_COLUMNS" in up:
                    return ["COLUMN_NAME"], [("BIZ_DATE",)]
                if "USER_SEGMENTS" in up:
                    return ["PARTITION_NAME", "BYTES"], [("P202601", 52428800), ("P202602", 48234496)]
                if "ALL_TAB_PARTITIONS" in up:
                    return ["PN", "POS", "HV", "NR", "BLK", "TS", "CMP", "LA"], [
                        ("P202601", 1, "TO_DATE(' 2026-02-01 00:00:00')", 120000, 6400, "USERS", "DISABLED", "2026-02-02 01:00:00"),
                        ("P202602", 2, "TO_DATE(' 2026-03-01 00:00:00')", 115000, 5900, "USERS", "DISABLED", "2026-03-02 01:00:00"),
                    ]
                if "DBMS_METADATA" in up:
                    raise RuntimeError("ORA-31603: insufficient privileges")
                return [], []

            with mock.patch.object(ctx.driver_manager, "open_connection", return_value=_FakeJdbcAdapter(ora_handler, "Oracle", "19.3.0")):
                r_ora = client.post(
                    "/api/modules/data_explorer/partitions/inspect",
                    json={"connection_id": ora_id, "schema_name": "CORE", "table_name": "T_LEDGER", "mode": "fast"},
                )
            self.assertEqual(r_ora.status_code, 200, r_ora.text)
            rep_ora = r_ora.json()["report"]
            self.assertEqual(rep_ora["engine"], "ORACLE")
            self.assertEqual(rep_ora["definition"]["partition_keys"], ["BIZ_DATE"])
            self.assertIn("PARTITION BY RANGE (BIZ_DATE)", rep_ora["raw_ddl"])
            self.assertEqual(rep_ora["skew"]["primary"]["health_level"], "healthy")

            # 6) IBM Db2 JDBC：范围分区 + DPF 分布键
            db2_id = ctx.connection_hub.save_profile(
                {"name": "核心Db2", "driver_track": "JDBC", "db_type": "DB2", "jdbc_url": "jdbc:db2://10.0.0.6:50000/CORE", "default_schema": "DW"}
            ).connection_id

            def db2_handler(sql, params):
                up = sql.upper()
                if "DATAPARTITIONEXPRESSION" in up:
                    return ["EXPR"], [("TX_DATE",)]
                if "PARTKEYSEQ > 0" in up:
                    return ["COLNAME"], [("ACCT_NO",)]
                if "SYSCAT.DATAPARTITIONS" in up:
                    return ["NM", "SEQ", "LO", "LI", "HI", "HII", "ST", "CARD"], [
                        ("PART0", 0, "'2026-01-01'", "Y", "'2026-02-01'", "N", "A", 80000),
                        ("PART1", 1, "'2026-02-01'", "Y", "'2026-03-01'", "N", "A", 82000),
                    ]
                if "ADMINTABINFO" in up:
                    return ["PID", "SZ"], [(0, 41943040), (1, 43000000)]
                return [], []

            with mock.patch.object(ctx.driver_manager, "open_connection", return_value=_FakeJdbcAdapter(db2_handler, "DB2/LINUXX8664", "11.5.8")):
                r_db2 = client.post(
                    "/api/modules/data_explorer/partitions/inspect",
                    json={"connection_id": db2_id, "schema_name": "DW", "table_name": "T_ACCT", "mode": "fast"},
                )
            self.assertEqual(r_db2.status_code, 200, r_db2.text)
            rep_db2 = r_db2.json()["report"]
            self.assertEqual(rep_db2["engine"], "DB2")
            self.assertEqual(rep_db2["definition"]["distribute_keys"], ["ACCT_NO"])
            self.assertEqual(rep_db2["summary"]["partition_count"], 2)

    def test_additional_engines_mysql_tidb_dm8_opengauss_clickhouse_sqlserver_gbase8s(self) -> None:
        """覆盖 MySQL 复合分区、TiDB TiKV Store 倾斜、达梦 DM8 二级分区、openGauss 回退、ClickHouse、SQL Server 与 GBase 8s."""
        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(private_root=tmp)
            ctx: PlatformContext = app.state.platform_ctx
            _activate_test_ctx(ctx)
            client = TestClient(app)

            # 1) TiDB (经 MYSQL 模板接入): information_schema.PARTITIONS + TIKV_REGION_STATUS Store 分布
            tidb_id = ctx.connection_hub.save_profile(
                {"name": "TiDB交易库", "db_type": "MYSQL", "host": "10.0.1.1", "port": 4000, "dbname": "trade", "user": "root"}
            ).connection_id

            def tidb_handler(sql, params):
                low = sql.lower()
                if "version_comment" in low:
                    return ["v", "vc"], [("8.0.11-TiDB-v7.5.1", "TiDB Server")]
                if "information_schema.partitions" in low:
                    return ["p", "sp", "po", "spo", "pm", "spm", "pe", "spe", "pd", "rows", "db", "ib", "df", "ts", "cm"], [
                        ("p202601", "sp0", 1, 1, "RANGE", "HASH", "biz_date", "acct_id", "'2026-02-01'", 300000, 30000000, 8000000, 0, "", ""),
                        ("p202601", "sp1", 1, 2, "RANGE", "HASH", "biz_date", "acct_id", "'2026-02-01'", 120000, 12000000, 3000000, 0, "", ""),
                        ("p202602", "sp0", 2, 1, "RANGE", "HASH", "biz_date", "acct_id", "'2026-03-01'", 110000, 11000000, 2800000, 0, "", ""),
                    ]
                if "show create table" in low:
                    return ["Table", "Create Table"], [("t_pay", "CREATE TABLE `t_pay` (`biz_date` date, `acct_id` bigint) ENGINE=InnoDB PARTITION BY RANGE (`biz_date`) SUBPARTITION BY HASH (`acct_id`) (PARTITION p202601 VALUES LESS THAN ('2026-02-01'))")]
                if "tikv_region_status" in low:
                    return ["sid", "rc", "mb", "keys"], [(1, 18, 920, 400000), (2, 8, 310, 130000)]
                return [], []

            with mock.patch.object(ctx.driver_manager, "open_connection", return_value=_FakeDbApiConn(tidb_handler)):
                r_ti = client.post(
                    "/api/modules/data_explorer/partitions/inspect",
                    json={"connection_id": tidb_id, "schema_name": "trade", "table_name": "t_pay", "mode": "fast"},
                )
            self.assertEqual(r_ti.status_code, 200, r_ti.text)
            rep_ti = r_ti.json()["report"]
            self.assertEqual(rep_ti["engine"], "TIDB")
            self.assertEqual(rep_ti["summary"]["subpartition_count"], 3)
            self.assertEqual(len(rep_ti["nodes"]), 2)
            self.assertEqual(rep_ti["node_unit_label"], "TiKV Store")

            # 2) 达梦 DM8 复合二级子分区
            dm_id = ctx.connection_hub.save_profile(
                {"name": "达梦DM8", "driver_track": "JDBC", "db_type": "DM8", "jdbc_url": "jdbc:dm://10.0.1.2:5236/DMDB", "default_schema": "SYSDBA"}
            ).connection_id

            def dm_handler(sql, params):
                up = sql.upper()
                if "ALL_PART_TABLES" in up:
                    return ["O", "T", "PT", "SPT", "CNT", "TS", "ITV"], [("SYSDBA", "T_ORDER", "RANGE", "HASH", 2, "MAIN", None)]
                if "ALL_PART_KEY_COLUMNS" in up:
                    return ["C"], [("ORDER_DT",)]
                if "ALL_SUBPART_KEY_COLUMNS" in up:
                    return ["C"], [("CUST_ID",)]
                if "USER_SEGMENTS" in up:
                    return ["PN", "B"], [("P1_H0", 20971520), ("P1_H1", 21500000)]
                if "ALL_TAB_PARTITIONS" in up:
                    return ["PN", "POS", "HV", "NR", "BLK", "TS", "CMP", "LA"], [("P1", 1, "'2026-02-01'", 40000, 1000, "MAIN", "", "")]
                if "ALL_TAB_SUBPARTITIONS" in up:
                    return ["PN", "SPN", "POS", "HV", "NR", "BLK", "TS"], [
                        ("P1", "P1_H0", 1, "", 20000, 500, "MAIN"),
                        ("P1", "P1_H1", 2, "", 20500, 510, "MAIN"),
                    ]
                if "DBMS_METADATA" in up:
                    raise RuntimeError("no priv")
                return [], []

            with mock.patch.object(ctx.driver_manager, "open_connection", return_value=_FakeJdbcAdapter(dm_handler, "DM DBMS", "8.1.3")):
                r_dm = client.post(
                    "/api/modules/data_explorer/partitions/inspect",
                    json={"connection_id": dm_id, "schema_name": "SYSDBA", "table_name": "T_ORDER", "mode": "fast"},
                )
            self.assertEqual(r_dm.status_code, 200, r_dm.text)
            rep_dm = r_dm.json()["report"]
            self.assertEqual(rep_dm["engine"], "DM8")
            self.assertEqual(rep_dm["definition"]["subpartition_strategy"], "HASH")
            self.assertEqual(rep_dm["summary"]["subpartition_count"], 2)
            self.assertIn('SUBPARTITION ("P1_H0")', rep_dm["partitions"][0]["preview_sql"])

            # 3) openGauss (pg_partitioned_table 不存在自动回退 pg_partition)
            og_id = ctx.connection_hub.save_profile(
                {"name": "openGauss", "db_type": "PGSQL", "host": "10.0.1.3", "port": 5432, "dbname": "og", "user": "omm"}
            ).connection_id

            def og_handler(sql, params):
                low = sql.lower()
                if "select version()" in low:
                    return ["v"], [("openGauss 5.0.1",)]
                if "from pg_catalog.pg_class c" in low:
                    return ["oid", "n", "r", "k", "t", "p", "tb", "tot", "opt"], [(5001, "public", "t_og", "r", 30000, 200, 1638400, 2048000, "")]
                if "pg_partitioned_table" in low:
                    raise RuntimeError('relation "pg_catalog.pg_partitioned_table" does not exist')
                if "from pg_catalog.pg_partition p" in low:
                    return ["oid", "nm", "ps", "bd", "tup", "pg", "ts"], [
                        (5101, "p1", "r", "2026-02-01", 18000, 120, "pg_default"),
                        (5102, "p2", "r", "2026-03-01", 12000, 80, "pg_default"),
                    ]
                return [], []

            with mock.patch.object(ctx.driver_manager, "open_connection", return_value=_FakeDbApiConn(og_handler)):
                r_og = client.post(
                    "/api/modules/data_explorer/partitions/inspect",
                    json={"connection_id": og_id, "schema_name": "public", "table_name": "t_og", "mode": "fast"},
                )
            self.assertEqual(r_og.status_code, 200, r_og.text)
            rep_og = r_og.json()["report"]
            self.assertEqual(rep_og["engine"], "OPENGAUSS")
            self.assertEqual(rep_og["summary"]["partition_count"], 2)

            # 4) ClickHouse (CUSTOM_JDBC 嗅探)
            ch_id = ctx.connection_hub.save_profile(
                {"name": "ClickHouse日志", "driver_track": "JDBC", "db_type": "CUSTOM_JDBC", "jdbc_url": "jdbc:clickhouse://10.0.1.4:8123/logs", "default_schema": "logs"}
            ).connection_id

            def ch_handler(sql, params):
                low = sql.lower()
                if "system.parts" in low:
                    return ["p", "cnt", "rows", "bytes", "disk"], [("202601", 4, 800000, 45000000, "default"), ("202602", 3, 750000, 41000000, "default")]
                if "system.tables" in low:
                    return ["eng", "pk", "sk", "ddl"], [("ReplacingMergeTree", "toYYYYMM(ts)", "service, ts", "CREATE TABLE logs.t_evt (...) ENGINE = ReplacingMergeTree PARTITION BY toYYYYMM(ts) ORDER BY (service, ts)")]
                return [], []

            with mock.patch.object(ctx.driver_manager, "open_connection", return_value=_FakeJdbcAdapter(ch_handler, "ClickHouse", "24.3.1")):
                r_ch = client.post(
                    "/api/modules/data_explorer/partitions/inspect",
                    json={"connection_id": ch_id, "schema_name": "logs", "table_name": "t_evt", "mode": "fast"},
                )
            self.assertEqual(r_ch.status_code, 200, r_ch.text)
            self.assertEqual(r_ch.json()["report"]["engine"], "CLICKHOUSE")
            self.assertEqual(r_ch.json()["report"]["summary"]["partition_count"], 2)

            # 5) SQL Server (CUSTOM_JDBC 嗅探) & GBase 8s
            ss_id = ctx.connection_hub.save_profile(
                {"name": "MSSQL", "driver_track": "JDBC", "db_type": "CUSTOM_JDBC", "jdbc_url": "jdbc:sqlserver://10.0.1.5:1433", "default_schema": "dbo"}
            ).connection_id

            def ss_handler(sql, params):
                if "sys.partitions" in sql.lower():
                    return ["pn", "rows", "bytes", "bv", "fg", "right"], [
                        (1, 50000, 10485760, "2026-01-01", "FG1", 1),
                        (2, 55000, 11534336, "2026-02-01", "FG2", 1),
                    ]
                return [], []

            with mock.patch.object(ctx.driver_manager, "open_connection", return_value=_FakeJdbcAdapter(ss_handler, "Microsoft SQL Server", "16.0")):
                r_ss = client.post(
                    "/api/modules/data_explorer/partitions/inspect",
                    json={"connection_id": ss_id, "schema_name": "dbo", "table_name": "Orders", "mode": "fast"},
                )
            self.assertEqual(r_ss.status_code, 200, r_ss.text)
            self.assertEqual(r_ss.json()["report"]["engine"], "SQLSERVER")
            self.assertEqual(r_ss.json()["report"]["summary"]["partition_count"], 2)

            g8s_id = ctx.connection_hub.save_profile(
                {"name": "GBase8s", "driver_track": "JDBC", "db_type": "GBASE", "jdbc_url": "jdbc:gbasedbt-sqli://10.0.1.6:9088/core", "default_schema": "informix"}
            ).connection_id

            def g8s_handler(sql, params):
                if "sysfragments" in sql.lower():
                    return ["part", "strat", "expr", "dbs", "nrows", "npused"], [
                        ("p1", "E", "dt < '2026-02-01'", "dbs1", 40000, 2000),
                        ("p2", "E", "dt >= '2026-02-01'", "dbs2", 42000, 2100),
                    ]
                return [], []

            with mock.patch.object(ctx.driver_manager, "open_connection", return_value=_FakeJdbcAdapter(g8s_handler, "GBase 8s", "8.8")):
                r_g8s = client.post(
                    "/api/modules/data_explorer/partitions/inspect",
                    json={"connection_id": g8s_id, "schema_name": "informix", "table_name": "t_core", "mode": "fast"},
                )
            self.assertEqual(r_g8s.status_code, 200, r_g8s.text)
            self.assertEqual(r_g8s.json()["report"]["engine"], "GBASE8S")
            self.assertEqual(r_g8s.json()["report"]["summary"]["partition_count"], 2)

    def test_frontend_zero_xss_and_node_render_verification(self) -> None:
        """验证前端新模块严格零 XSS/阻塞弹窗，并通过 Node.js 真实执行图表与工作台渲染."""
        static_dir = resolve_static_dir()
        rel_files = [
            "js/api/explorer_api.js",
            "js/views/sql_console_view.js",
            "js/views/explorer/partition_charts.js",
            "js/views/explorer/partition_inspector_pane.js",
        ]
        for rel in rel_files:
            with open(os.path.join(static_dir, rel), encoding="utf-8") as fh:
                src = fh.read()
            self.assertIsNone(
                re.search(
                    r"\.\s*(?:innerHTML|outerHTML|insertAdjacentHTML)\b|\bdocument\.write\b|\bwindow\.(?:alert|confirm|prompt)\s*\(",
                    src,
                ),
                f"{rel} 存在禁用 DOM API 或阻塞弹窗",
            )

        if getattr(sys, "frozen", False) or not shutil.which("node"):
            return

        project_root = os.path.dirname(static_dir)
        node_script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

class MockNode {
  constructor(tag) {
    this.tagName = String(tag || "div").toUpperCase();
    this.children = [];
    this.attributes = new Map();
    this.listeners = new Map();
    this.style = {};
    this.dataset = {};
    this.className = "";
    this.textContent = "";
    this.value = "";
    this.hidden = false;
    const self = this;
    this.classList = {
      add(...cs) { self.className = [...new Set([...(self.className||"").split(/\s+/).filter(Boolean), ...cs])].join(" "); },
      remove(...cs) { const s = new Set(cs); self.className = (self.className||"").split(/\s+/).filter(x => x && !s.has(x)).join(" "); },
      toggle(c, f) { const has = (self.className||"").split(/\s+/).includes(c); const on = f === undefined ? !has : Boolean(f); if (on) this.add(c); else this.remove(c); },
      contains(c) { return (self.className||"").split(/\s+/).includes(c); },
    };
  }
  appendChild(c) { this.children.push(c); return c; }
  replaceChildren(...ns) { this.children = ns.filter(Boolean); }
  setAttribute(k, v) { this.attributes.set(k, String(v)); }
  getAttribute(k) { return this.attributes.get(k) ?? null; }
  addEventListener(e, fn) { (this.listeners.get(e) || this.listeners.set(e, []).get(e)).push(fn); }
  removeEventListener() {}
  getBoundingClientRect() { return { left: 0, top: 0, width: 800, height: 400 }; }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  closest() { return null; }
  remove() {}
}

globalThis.Node = MockNode;
globalThis.window = { addEventListener() {}, removeEventListener() {}, dispatchEvent() {} };
globalThis.document = {
  head: new MockNode("head"),
  body: new MockNode("body"),
  createElement: (tag) => new MockNode(tag),
  createElementNS: (_ns, tag) => new MockNode(tag),
  createTextNode: (t) => Object.assign(new MockNode("#text"), { textContent: String(t) }),
  getElementById: () => null,
  querySelector: () => null,
  addEventListener() {},
  removeEventListener() {},
};

const root = process.argv[1];
const imp = (rel) => import(pathToFileURL(path.join(root, rel)).href);

const charts = await imp("static/js/views/explorer/partition_charts.js");
const { PartitionInspectorPane } = await imp("static/js/views/explorer/partition_inspector_pane.js");

const sampleParts = [
  { ordinal: 1, partition_name: "p202601", boundary: "'2026-02-01'", row_count: 500000, size_bytes: 52428800, share_pct: 62.5, ratio_to_avg: 2.5, status_tag: "hotspot", status_label: "热点", tablespace: "pg_default", preview_sql: "SELECT * FROM dwd.t PARTITION (p202601) LIMIT 200;" },
  { ordinal: 2, partition_name: "p202602", boundary: "'2026-03-01'", row_count: 200000, size_bytes: 20971520, share_pct: 25.0, ratio_to_avg: 1.0, status_tag: "normal", status_label: "正常", tablespace: "pg_default", preview_sql: "SELECT * FROM dwd.t PARTITION (p202602) LIMIT 200;" },
  { ordinal: 3, partition_name: "p202603", boundary: "'2026-04-01'", row_count: 100000, size_bytes: 10485760, share_pct: 12.5, ratio_to_avg: 0.5, status_tag: "normal", status_label: "正常", tablespace: "pg_default", preview_sql: "SELECT * FROM dwd.t PARTITION (p202603) LIMIT 200;" },
  { ordinal: 4, partition_name: "p202604", boundary: "'2026-05-01'", row_count: 0, size_bytes: 0, share_pct: 0.0, ratio_to_avg: 0.0, status_tag: "empty", status_label: "空分区", tablespace: "pg_default", preview_sql: "SELECT * FROM dwd.t PARTITION (p202604) LIMIT 200;" },
];
const sampleSkew = {
  count: 4, empty_count: 1, empty_pct: 25.0, total: 800000, mean: 200000, active_median: 200000,
  max_avg_ratio: 2.5, max_median_ratio: 2.5, gini: 0.43, cv: 0.94, top1_name: "p202601", top1_share_pct: 62.5,
  top10_pct_share: 62.5, skew_score: 56, health_level: "moderate", health_label: "中度倾斜", stats_reliable: true,
  bucket_summary: { hotspot: 1, elevated: 0, normal: 2, tiny: 0, empty: 1 },
};

const bar = charts.renderPartitionBarChart({ partitions: sampleParts, skew: sampleSkew, metricKey: "row_count" });
const gauge = charts.renderSkewGaugePanel({ skew: sampleSkew });
const prog = charts.renderCalmProgressCard({ percent: 64, stage: "探查分区", detail: "DWS" });
if (!bar || !gauge || !prog) throw new Error("SVG chart renderers failed");

const pane = new PartitionInspectorPane();
pane.report = {
  connection_id: "c1", db_type: "DWS", engine: "DWS", engine_label: "华为云 GaussDB(DWS)", engine_version: "8.2.1",
  schema_name: "dwd", table_name: "t_fact", is_partitioned: true, mode: "fast", stats_source: "catalog",
  supports_exact_mode: true, supports_node_distribution: true, node_unit_label: "DataNode (DN)",
  summary: { partition_count: 4, subpartition_count: 0, empty_partition_count: 1, total_rows: 800000, total_bytes: 83886080, has_row_stats: true, has_size_stats: true, primary_metric_key: "row_count", stats_reliable: true },
  definition: { partition_strategy: "RANGE", partition_strategy_label: "RANGE 范围分区", partition_keys: ["dt"], distribute_clause: "DISTRIBUTE BY HASH(cust_id)", distribute_keys: ["cust_id"], storage_engine: "COLUMN (列存)" },
  skew: { primary: sampleSkew, by_rows: sampleSkew, by_size: sampleSkew, by_nodes: { ...sampleSkew, node_skew_pct: 48.2, max_deviation_pct: 42.0, metric_key: "size_bytes" } },
  partitions: sampleParts,
  nodes: [{ node_name: "dn_6001", size_bytes: 50000000, deviation_pct: 42.0, status_tag: "hotspot" }, { node_name: "dn_6002", size_bytes: 25000000, deviation_pct: -20.0, status_tag: "normal" }],
  columns: [{ column_name: "cust_id", data_type: "varchar(32)" }, { column_name: "dt", data_type: "date" }],
  suggested_profile_column: "cust_id",
  raw_ddl: "CREATE TABLE dwd.t_fact (cust_id varchar(32), dt date);",
  insights: [{ severity: "warn", text: "热点分区 p202601 占总量 62.5%" }],
  warnings: [],
  sql_audit: [{ step: "pg_partition", sql: "SELECT 1", status: "ok", row_count: 4, elapsed_ms: 12 }],
  elapsed_ms: 28.4,
};
pane.status = "ready";
for (const tab of ["overview", "list", "definition"]) {
  pane.subTab = tab;
  pane.render();
  if (!pane.root.children.length) throw new Error(`Empty render for tab ${tab}`);
}
const hdr = pane.buildHeaderRightControls();
if (!hdr || !hdr.children.length) throw new Error("Header controls missing");
pane.destroy();
console.log("PARTITION_FRONTEND_RENDER_OK");
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", node_script, project_root],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, f"Node 前端渲染测试失败:\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("PARTITION_FRONTEND_RENDER_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
