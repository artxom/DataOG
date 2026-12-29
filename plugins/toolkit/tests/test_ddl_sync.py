"""Tool #3: 表结构提取与跨库同步 (rdam.ddl_sync) 全链路单元测试与 ASGI 集成测试 (tests/test_ddl_sync.py)."""

from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import types
import unittest
from typing import Any, Dict, List, Optional, Sequence, Tuple

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SDK_DIR = os.environ.get("DATAOG_SDK_DIR", "").strip() or os.path.join(_ROOT, ".dataog_sdk")
if _SDK_DIR not in sys.path:
    sys.path.insert(0, _SDK_DIR)
import dev_host

dev_host.install_dev_platform()
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from backend.db_session import ManagedDbSession
from backend.ddl_sanitizer import (
    build_restore_column_select_expr,
    classify_ddl_statement,
    extract_ddl_column_names,
    extract_schema_from_set_search_path,
    is_ddl_sync_backup_table,
    is_excluded_backup_table,
    is_system_schema,
    make_safe_backup_name,
    parse_ddl_sync_backup_table,
    sanitize_ddl_for_target,
    split_sql_statements,
    strip_dws_inline_partition_clause,
)
from backend.ddl_snapshots import parse_imported_bundle
from backend.dialects.dws import DwsDialectAdapter
from backend.dialects.postgresql import PostgresDialectAdapter
from backend.tools.ddl_sync import _apply_local_search_path


class TestDdlSanitizerAndSplitter(unittest.TestCase):
    """纯函数单元测试：SQL 切分、DWS<->PG 双向清洗、63 字节命名、回插类型转换."""

    def test_statement_splitter_handles_quotes_comments_dollar_quotes_and_trailing_backslash(self) -> None:
        sql = r"""
        -- 顶部注释 ; 不应切分
        /* 嵌套块注释 /* 内层 ; 分号 */ 仍不切分 */
        CREATE TABLE rdam.t_demo (
            id integer,
            path text DEFAULT 'C:\',
            esc_str text DEFAULT E'hello \; world \' end',
            "weird;col" text DEFAULT $$dollar;quoted$$,
            tag_str text DEFAULT $fn$semi;inside;tag$fn$
        );
        COMMENT ON TABLE rdam.t_demo IS '包含;分号与''引号''的注释';
        """
        stmts = split_sql_statements(sql)
        self.assertEqual(len(stmts), 2)
        self.assertEqual(classify_ddl_statement(stmts[0]), "CREATE_TABLE")
        self.assertEqual(classify_ddl_statement(stmts[1]), "COMMENT")
        self.assertIn("DEFAULT 'C:\\'", stmts[0])
        self.assertIn("$$dollar;quoted$$", stmts[0])
        self.assertIn("$fn$semi;inside;tag$fn$", stmts[0])

    def test_dws_to_pg_bidirectional_sanitization_and_column_name_protection(self) -> None:
        dws_ddl = """
        SET search_path = rdam;
        CREATE TABLE rdam.fact_order (
            id number(18, 0) NOT NULL,
            "number" varchar2(32) DEFAULT 'raw',
            raw raw(16),
            tiny_flag tinyint,
            doc clob,
            bin_data blob,
            amt binary_double,
            rate binary_float,
            biz_dt smalldatetime DEFAULT pg_systimestamp(),
            upd_dt timestamp DEFAULT sysdate,
            note nvarchar2(128) NOT ENFORCED,
            PARTIAL CLUSTER KEY (id, biz_dt)
        )
        WITH (orientation=column, compression=low, fillfactor=80, oids=false)
        DISTRIBUTE BY HASH (id)
        TO GROUP group_version1
        PARTITION BY RANGE (biz_dt) INTERVAL ('1 day') (
            PARTITION p_20260101 VALUES LESS THAN (TO_DATE('2026-01-02', 'YYYY-MM-DD')),
            PARTITION p_max VALUES LESS THAN (MAXVALUE)
        )
        ENABLE ROW MOVEMENT
        TABLESPACE pg_default;

        CREATE INDEX idx_fact_order_dt ON rdam.fact_order USING cbtree (biz_dt) LOCAL (
            PARTITION idx_p1,
            PARTITION idx_p2
        ) TABLESPACE pg_default;

        COMMENT ON COLUMN rdam.fact_order."number" IS 'DWS varchar2 DISTRIBUTE BY 注释正文不可被误改';

        ALTER TABLE rdam.fact_order ADD CONSTRAINT fk_fact_cust FOREIGN KEY (id) REFERENCES rdam.dim_cust(id);
        """
        plan = sanitize_ddl_for_target(
            dws_ddl,
            target_dialect="POSTGRESQL",
            target_pg_ver_num=160000,
            source_schema="rdam",
            target_schema="rdam",
        )
        self.assertEqual(len(plan.executable_stmts), 3)  # CREATE_TABLE, CREATE_INDEX, COMMENT
        self.assertEqual(len(plan.deferred_fk_stmts), 1)

        ct_sql = plan.executable_stmts[0][1]
        self.assertNotIn("DISTRIBUTE BY", ct_sql.upper())
        self.assertNotIn("PARTIAL CLUSTER KEY", ct_sql.upper())
        self.assertNotIn("TO GROUP", ct_sql.upper())
        self.assertNotIn("TABLESPACE", ct_sql.upper())
        self.assertNotIn("ENABLE ROW MOVEMENT", ct_sql.upper())
        self.assertNotIn("NOT ENFORCED", ct_sql.upper())
        self.assertNotIn("PARTITION BY RANGE", ct_sql.upper())
        self.assertNotIn("orientation", ct_sql.lower())
        self.assertNotIn("oids", ct_sql.lower())
        self.assertIn("WITH (fillfactor=80)", ct_sql)
        self.assertIn("id numeric(18, 0)", ct_sql)
        # 列名 "number" 与 raw 不应被类型映射误改
        self.assertIn('"number" character varying(32)', ct_sql)
        self.assertIn("raw bytea", ct_sql)
        self.assertIn("tiny_flag smallint", ct_sql)
        self.assertIn("doc text", ct_sql)
        self.assertIn("bin_data bytea", ct_sql)
        self.assertIn("amt double precision", ct_sql)
        self.assertIn("rate real", ct_sql)
        self.assertIn("DEFAULT CURRENT_TIMESTAMP", ct_sql)

        idx_sql = plan.executable_stmts[1][1]
        self.assertIn("USING btree", idx_sql)
        self.assertNotIn("LOCAL", idx_sql.upper())
        self.assertNotIn("TABLESPACE", idx_sql.upper())

        # COMMENT ON 原文受保护
        cmt_sql = plan.executable_stmts[2][1]
        self.assertIn("DWS varchar2 DISTRIBUTE BY 注释正文不可被误改", cmt_sql)

    def test_pg_declarative_partition_preserved_on_pg_but_stripped_on_dws(self) -> None:
        pg_ddl = """
        CREATE TABLE rdam.events (
            id bigint GENERATED ALWAYS AS IDENTITY,
            calc_len integer GENERATED ALWAYS AS (length(payload)) VIRTUAL,
            payload text,
            meta jsonb,
            dt date NOT NULL,
            CONSTRAINT uq_events UNIQUE NULLS NOT DISTINCT (id, dt)
        ) PARTITION BY RANGE (dt) WITH (toast_tuple_target=128, fillfactor=90);

        CREATE TABLE rdam.events_p2026 PARTITION OF rdam.events FOR VALUES FROM ('2026-01-01') TO ('2027-01-01');
        CREATE INDEX idx_events_dt ON rdam.events (dt) INCLUDE (payload);
        """
        # PG -> PG：保留声明式 PARTITION BY 与 PARTITION OF
        pg_plan = sanitize_ddl_for_target(pg_ddl, target_dialect="POSTGRESQL", target_pg_ver_num=160000)
        self.assertEqual(len(pg_plan.executable_stmts), 3)
        self.assertIn("PARTITION BY RANGE (dt)", pg_plan.executable_stmts[0][1])
        self.assertEqual(pg_plan.executable_stmts[1][0], "PARTITION_OF")

        # PG -> DWS (has_jsonb=False)：跳过 PARTITION OF，转换 IDENTITY->bigserial，VIRTUAL->STORED，jsonb->json，剥离 INCLUDE
        dws_plan = sanitize_ddl_for_target(pg_ddl, target_dialect="DWS", target_has_jsonb=False)
        self.assertEqual(len(dws_plan.executable_stmts), 2)
        self.assertEqual(len(dws_plan.skipped_stmts), 1)
        ct_dws = dws_plan.executable_stmts[0][1]
        self.assertIn("id bigserial", ct_dws)
        self.assertIn("STORED", ct_dws)
        self.assertNotIn("VIRTUAL", ct_dws)
        self.assertIn("meta json", ct_dws)
        self.assertNotIn("NULLS NOT DISTINCT", ct_dws)
        self.assertNotIn("PARTITION BY RANGE", ct_dws)
        self.assertNotIn("toast_tuple_target", ct_dws)
        self.assertIn("WITH (fillfactor=90)", ct_dws)
        self.assertNotIn("INCLUDE", dws_plan.executable_stmts[1][1])

    def test_schema_remapping_and_63_byte_utf8_safe_backup_naming(self) -> None:
        ddl = """
        CREATE TABLE rdam.t_user (id integer PRIMARY KEY, name text);
        CREATE INDEX idx_user_name ON rdam.t_user (name);
        COMMENT ON TABLE rdam.t_user IS '来源表 rdam.t_user 注释';
        ALTER TABLE rdam.t_user ADD CONSTRAINT fk_u FOREIGN KEY (id) REFERENCES rdam.t_org(id);
        """
        plan = sanitize_ddl_for_target(
            ddl,
            target_dialect="POSTGRESQL",
            source_schema="rdam",
            target_schema="rdam_uat",
        )
        self.assertIn('CREATE TABLE "rdam_uat".t_user', plan.executable_stmts[0][1])
        self.assertIn('ON "rdam_uat".t_user', plan.executable_stmts[1][1])
        self.assertIn('COMMENT ON TABLE "rdam_uat".t_user', plan.executable_stmts[2][1])
        self.assertIn("来源表 rdam.t_user 注释", plan.executable_stmts[2][1])
        self.assertIn('ALTER TABLE "rdam_uat".t_user', plan.deferred_fk_stmts[0])
        self.assertIn('REFERENCES "rdam_uat".t_org', plan.deferred_fk_stmts[0])

        # 63 字节 UTF-8 安全命名与碰撞去重
        existing: set[str] = set()
        long_cjk = "超长中文业务核心交易流水汇总明细表名称测试边界长度"
        n1 = make_safe_backup_name(long_cjk, "_bak_20261208_180000", existing)
        n2 = make_safe_backup_name(long_cjk, "_bak_20261208_180000", existing)
        self.assertLessEqual(len(n1.encode("utf-8")), 63)
        self.assertLessEqual(len(n2.encode("utf-8")), 63)
        self.assertNotEqual(n1, n2)
        self.assertTrue(n2.endswith("_1"))

    def test_restore_cast_expressions_and_backup_exclusion(self) -> None:
        q = lambda c: f'"{c}"'
        e1, ch1 = build_restore_column_select_expr("a", "integer", "integer", target_dialect="POSTGRESQL", quote_fn=q)
        self.assertEqual((e1, ch1), ('"a"', False))
        e2, ch2 = build_restore_column_select_expr("dt", "character varying(10)", "date", target_dialect="POSTGRESQL", quote_fn=q)
        self.assertEqual((e2, ch2), ("NULLIF(trim(\"dt\"::text), '')::date", True))
        e3, ch3 = build_restore_column_select_expr("amt", "text", "numeric(18,2)", target_dialect="POSTGRESQL", quote_fn=q)
        self.assertEqual((e3, ch3), ("NULLIF(trim(\"amt\"::text), '')::numeric(18,2)", True))
        e4, ch4 = build_restore_column_select_expr("cnt", "integer", "bigint", target_dialect="POSTGRESQL", quote_fn=q)
        self.assertEqual((e4, ch4), ('"cnt"::bigint', True))

        self.assertTrue(is_excluded_backup_table("ddl_sync_meta"))
        self.assertTrue(is_excluded_backup_table("fact_sales_bak_20261208_180000"))
        self.assertTrue(is_excluded_backup_table("fact_sales_tmp_swap"))
        self.assertFalse(is_excluded_backup_table("fact_sales"))
        cols = extract_ddl_column_names('CREATE TABLE rdam.t ("id" int, name varchar(30), CONSTRAINT pk PRIMARY KEY (id))')
        self.assertEqual(cols, ["id", "name"])

    def test_unqualified_dws_tabledef_is_explicitly_qualified_without_public(self) -> None:
        dws_raw = """
        SET search_path = rdam;
        CREATE  TABLE fact_sales (
            id integer NOT NULL,
            biz_dt date
        )
        WITH (orientation=row, compression=no)
        DISTRIBUTE BY HASH (id);

        CREATE INDEX idx_fact_sales_dt ON fact_sales USING btree (biz_dt);
        CREATE INDEX ON fact_sales (id) WHERE biz_dt IS NOT NULL;
        COMMENT ON TABLE fact_sales IS '销售事实表';
        COMMENT ON COLUMN fact_sales.id IS '主键编号';
        ALTER TABLE fact_sales ADD CONSTRAINT pk_fact_sales PRIMARY KEY (id);
        ALTER TABLE fact_sales ADD CONSTRAINT fk_sales_cust FOREIGN KEY (id) REFERENCES dim_cust(id);
        """
        plan = sanitize_ddl_for_target(
            dws_raw,
            target_dialect="POSTGRESQL",
            source_schema="rdam",
            target_schema="rdam",
        )
        self.assertNotIn("public", plan.preview_sql.lower())
        self.assertIn('CREATE  TABLE "rdam".fact_sales', plan.executable_stmts[0][1])
        self.assertIn('ON "rdam".fact_sales USING btree', plan.executable_stmts[1][1])
        self.assertIn('CREATE INDEX ON "rdam".fact_sales (id)', plan.executable_stmts[2][1])
        self.assertIn('COMMENT ON TABLE "rdam".fact_sales IS', plan.executable_stmts[3][1])
        self.assertIn('COMMENT ON COLUMN "rdam".fact_sales.id IS', plan.executable_stmts[4][1])
        self.assertIn('ALTER TABLE "rdam".fact_sales ADD CONSTRAINT pk_fact_sales', plan.executable_stmts[5][1])
        self.assertIn('ALTER TABLE "rdam".fact_sales ADD CONSTRAINT fk_sales_cust', plan.deferred_fk_stmts[0])
        self.assertIn('REFERENCES "rdam".dim_cust(id)', plan.deferred_fk_stmts[0])

        # 目标 Schema 为大写 "RDAM" 时必须加双引号精确对齐，防止折叠为小写
        upper_plan = sanitize_ddl_for_target(
            "CREATE TABLE rdam.t_case (id int); COMMENT ON COLUMN rdam.t_case.id IS 'x';",
            target_dialect="DWS",
            source_schema="rdam",
            target_schema="RDAM",
        )
        self.assertIn('CREATE TABLE "RDAM".t_case', upper_plan.executable_stmts[0][1])
        self.assertIn('COMMENT ON COLUMN "RDAM".t_case.id', upper_plan.executable_stmts[1][1])

        # SQL 导入必须跟踪 SET search_path / SET current_schema，不能丢弃并回退为 public
        self.assertEqual(extract_schema_from_set_search_path("SET search_path = rdam;"), "rdam")
        self.assertEqual(extract_schema_from_set_search_path('SET search_path TO "$user", rdam, public;'), "rdam")
        self.assertEqual(extract_schema_from_set_search_path('SET LOCAL current_schema = "RDAM";'), "RDAM")

        parsed = parse_imported_bundle(dws_raw, filename="dws_export.sql", default_schema="public")
        self.assertEqual(len(parsed["items"]), 1)
        self.assertEqual(parsed["items"][0]["schema_name"], "rdam")
        self.assertEqual(parsed["items"][0]["table_name"], "fact_sales")

    def test_apply_local_search_path_never_injects_public_and_jdbc_adapter_detected(self) -> None:
        pg = PostgresDialectAdapter(db_type="POSTGRESQL", default_schema="rdam")
        sess = _MockPgSession(is_dws=False)
        exec_log: List[str] = []
        _apply_local_search_path(sess, pg, "rdam", executed_sqls=exec_log)
        self.assertEqual(exec_log, ['SET LOCAL search_path TO "rdam"'])
        self.assertTrue(all("public" not in s.lower() for s in sess.executed))

        # 验证 get_current_schema 优先尊重显式配置的非 public 默认 Schema
        self.assertEqual(pg.get_current_schema(sess), "rdam")

        # 验证 Data.O.G JdbcConnectionAdapter (raw_jdbc_conn) 被识别为 JDBC qmark 风格
        fake_java_conn = types.SimpleNamespace(
            getAutoCommit=lambda: True,
            setAutoCommit=lambda flag: None,
            commit=lambda: None,
            rollback=lambda: None,
        )
        fake_adapter = types.SimpleNamespace(
            raw_jdbc_conn=fake_java_conn,
            set_autocommit=lambda flag: None,
            commit=lambda: None,
            rollback=lambda: None,
        )
        ms = ManagedDbSession(fake_adapter, db_type="KINGBASE", writable=True)
        self.assertTrue(ms._is_jdbc)
        self.assertEqual(ms._param_style, "qmark")


class _MockPgSession:
    """轻量模拟 PG/DWS ManagedDbSession，验证目录提取、备份重命名与回插 SQL 生成."""

    def __init__(self, *, is_dws: bool = False) -> None:
        self.is_dws = is_dws
        self.executed: List[str] = []

    @contextlib.contextmanager
    def savepoint(self, _name: str):
        yield

    def execute(self, sql: str, params: Optional[Sequence[Any]] = None, *, fetch: str = "none") -> Any:
        _ = (params, fetch)
        self.executed.append(sql)
        return types.SimpleNamespace(rowcount=42, columns=[], rows=[], elapsed_ms=1)

    def probe_scalar(self, sql: str, params: Optional[Sequence[Any]] = None, default: Any = None) -> Any:
        low = sql.lower()
        if "server_version_num" in low:
            return 160000
        if "server_version" in low:
            return "16.2"
        if "pg_get_partkeydef" in low:
            return "RANGE (dt)"
        if "pg_get_serial_sequence" in low:
            return "rdam.t_pg_id_seq" if params and params[1] == "id" else None
        if "select max(" in low:
            return 999
        return default

    def probe_one(self, sql: str, params: Optional[Sequence[Any]] = None) -> Optional[Tuple[Any, ...]]:
        _ = params
        low = sql.lower()
        if "pgxc_class" in low and "pclocatortype" in low:
            return ("H", "分区表") if self.is_dws else ("NONE", "普通表")
        if "pgxc_class" in low:
            return (1,) if self.is_dws else None
        if "pg_get_tabledef" in low:
            return (1,) if self.is_dws else None
        if any(k in low for k in ("relispartition", "attidentity", "attgenerated", "pg_get_partkeydef", "jsonb")):
            return (1,)
        return None

    def query_scalar(self, sql: str, params: Optional[Sequence[Any]] = None, default: Any = None) -> Any:
        _ = params
        if "pg_get_tabledef" in sql.lower():
            return (
                "CREATE TABLE rdam.t_dws (id int) WITH (orientation=column) "
                "DISTRIBUTE BY HASH (id) TO GROUP g1 TABLESPACE ts1;"
            )
        return default

    def query_one(self, sql: str, params: Optional[Sequence[Any]] = None) -> Optional[Tuple[Any, ...]]:
        low = sql.lower()
        if "from pg_catalog.pg_class c" in low and "relpersistence" in low:
            return (101, "rdam", "t_pg", "p", "p", None)
        if "from pg_catalog.pg_class c" in low and "reloptions" in low:
            return (201, "rdam", "t_dws", "r", ["orientation=column"])
        if "from pg_catalog.pg_class c" in low:
            tbl = params[1] if params and len(params) > 1 else "t_pg"
            return (301 if "bak" not in str(tbl) else 101, "rdam", tbl)
        return None

    def query_all(self, sql: str, params: Optional[Sequence[Any]] = None) -> List[Tuple[Any, ...]]:
        _ = params
        low = sql.lower()
        if "is_owned_serial" in low:
            return [
                ("id", "integer", True, "nextval('rdam.t_pg_id_seq'::regclass)", "", "", None, True),
                ("seq_id", "bigint", True, None, "a", "", None, False),
                ("calc", "integer", False, "id * 2", "", "s", None, False),
                ("dt", "date", True, None, "", "", None, False),
            ]
        if "n_attr.attname" in low:
            return [
                ("id", "id", "integer", "integer", "", ""),
                ("seq_id", "seq_id", "bigint", "bigint", "a", ""),
                ("calc", "calc", "integer", "integer", "", "s"),
                ("dt", "dt", "date", "character varying(10)", "", ""),
            ]
        return []

    def probe_all(self, sql: str, params: Optional[Sequence[Any]] = None) -> List[Tuple[Any, ...]]:
        _ = params
        low = sql.lower()
        if "pg_constraint" in low and "contype = 'f'" in low:
            return [("fk_pg_parent", "FOREIGN KEY (id) REFERENCES rdam.parent(id)")]
        if "pg_constraint" in low:
            return [("t_pg_pkey", "PRIMARY KEY (id, dt)")]
        if "with recursive ptree" in low and "part_bound" in low:
            return [(102, "rdam", "t_pg_2026", "rdam", "t_pg", "r", "p", "FOR VALUES FROM ('2026-01-01') TO ('2027-01-01')", None, None)]
        if "with recursive ptree" in low:
            return [(102, "rdam", "t_pg_2026")]
        if "pg_get_indexdef" in low:
            return [("CREATE INDEX idx_t_pg_dt ON rdam.t_pg USING btree (dt) TABLESPACE pg_default",)]
        if "pg_description" in low:
            return [(0, None, "主表注释"), (1, "id", "主键ID")]
        if "from pg_catalog.pg_depend" in low:
            return [("rdam", "t_pg_id_seq")]
        if "from pg_catalog.pg_index i" in low:
            return [("rdam", "idx_t_pg_dt")]
        if "select lower(c.relname" in low:
            return [("t_pg",), ("t_pg_2026",)]
        if "select a.attname::text" in low:
            return [("id",), ("seq_id",), ("dt",)]
        return []


class TestDdlDialectsCatalogExtractionAndRestore(unittest.TestCase):
    """验证 PG / DWS 目录提取、63 字节安全备份重命名与数据回插 + 序列重同步."""

    def test_pg_and_dws_catalog_ddl_extraction(self) -> None:
        pg = PostgresDialectAdapter(db_type="POSTGRESQL", default_schema="rdam")
        pg_sess = _MockPgSession(is_dws=False)
        pg_env = pg.probe_ddl_env(pg_sess)
        self.assertFalse(pg_env["is_dws"])
        item = pg.extract_table_ddl(pg_sess, "rdam", "t_pg", env=pg_env)
        ddl = item["ddl_content"]
        self.assertIn('"id" serial NOT NULL', ddl)
        self.assertIn('"seq_id" bigint GENERATED ALWAYS AS IDENTITY', ddl)
        self.assertIn('"calc" integer GENERATED ALWAYS AS (id * 2) STORED', ddl)
        self.assertIn("PARTITION BY RANGE (dt)", ddl)
        self.assertIn('PARTITION OF "rdam"."t_pg"', ddl)
        self.assertIn("COMMENT ON TABLE", ddl)
        self.assertIn("ADD CONSTRAINT \"fk_pg_parent\" FOREIGN KEY", ddl)
        self.assertTrue(item["is_partitioned"])
        self.assertTrue(item["has_fk"])

        dws = DwsDialectAdapter(db_type="DWS", default_schema="rdam")
        dws_sess = _MockPgSession(is_dws=True)
        dws_env = dws.probe_ddl_env(dws_sess)
        self.assertTrue(dws_env["is_dws"])
        dws_item = dws.extract_table_ddl(dws_sess, "rdam", "t_dws", env=dws_env)
        self.assertEqual(dws_item["storage_type"], "列存(COLUMN)")
        self.assertNotIn("TO GROUP", dws_item["ddl_content"])
        self.assertNotIn("TABLESPACE", dws_item["ddl_content"])

    def test_pg_backup_and_restore_with_overriding_system_value_and_setval(self) -> None:
        pg = PostgresDialectAdapter(db_type="POSTGRESQL", default_schema="rdam")
        sess = _MockPgSession(is_dws=False)
        env = pg.probe_ddl_env(sess)

        lt_sql = pg.apply_lock_timeout(sess, 5)
        self.assertEqual(lt_sql, "SET LOCAL lock_timeout = '5s'")

        bak = pg.backup_existing_table(
            sess,
            {"oid": 101, "actual_schema": "rdam", "actual_table": "t_pg", "relkind": "p"},
            "_bak_20261208_180000",
            env=env,
        )
        self.assertTrue(bak["backup_table_name"].startswith("t_pg_bak_"))
        self.assertTrue(any("ALTER SEQUENCE" in s for s in bak["executed_sqls"]))
        self.assertTrue(any("ALTER TABLE" in s and "t_pg_2026" in s for s in bak["executed_sqls"]))

        rest = pg.restore_data_from_backup(sess, "rdam", "t_pg", "rdam", bak["backup_table_name"], env=env)
        self.assertEqual(rest["restored_rows"], 42)
        self.assertEqual(rest["common_col_count"], 3)  # calc 生成列被跳过
        ins_sql = rest["executed_sqls"][0]
        self.assertIn("OVERRIDING SYSTEM VALUE", ins_sql)
        self.assertNotIn('"calc"', ins_sql)
        self.assertIn("NULLIF(trim(\"dt\"::text), '')::date", ins_sql)
        self.assertTrue(any("pg_catalog.setval('rdam.t_pg_id_seq', 999, true)" in s for s in rest["executed_sqls"]))


class TestDdlSyncEndToEndAsgi(unittest.TestCase):
    """基于 dev_host.DevTestClient 与真实双 SQLite 库的全链路 ASGI 集成测试."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.app = dev_host.create_dev_app(_ROOT, data_dir=self._tmp.name)
        self.client = dev_host.DevTestClient(self.app)
        self.ctx = self.app.state.platform_ctx

        # 注册第二个真实 SQLite 目标库 conn_target_sqlite
        self.target_db_path = os.path.join(self._tmp.name, "target_warehouse.sqlite3")
        with contextlib.closing(sqlite3.connect(self.target_db_path)) as conn:
            conn.executescript(
                """
                CREATE TABLE dim_customer (
                    cust_id TEXT PRIMARY KEY,
                    cust_name TEXT NOT NULL,
                    legacy_col TEXT DEFAULT 'old_val'
                );
                INSERT INTO dim_customer VALUES
                    ('C001', '旧客户甲', 'keep_in_bak_1'),
                    ('C002', '旧客户乙', 'keep_in_bak_2');
                """
            )
            conn.commit()

        self.ctx.connection_hub._profiles["conn_target_sqlite"] = types.SimpleNamespace(
            connection_id="conn_target_sqlite",
            name="目标沙箱库 (SQLite)",
            db_type="SQLITE",
            host="",
            port=0,
            dbname="target_warehouse",
            default_schema="main",
            sqlite_path=self.target_db_path,
            standard_format="AUTO",
        )
        orig_ro = self.ctx.connection_hub.readonly_session

        @contextlib.contextmanager
        def _multi_ro(connection_id: str, timeout_sec: int = 12):
            if connection_id == "conn_target_sqlite":
                conn = sqlite3.connect(f"file:{self.target_db_path}?mode=ro", uri=True, timeout=10.0)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA query_only = ON;")
                try:
                    yield conn
                finally:
                    conn.close()
                return
            with orig_ro(connection_id, timeout_sec=timeout_sec) as c:
                yield c

        self.ctx.connection_hub.readonly_session = _multi_ro

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_extract_export_import_roundtrip_and_direct_sync_backup_rebuild(self) -> None:
        # 1. 提取快照模式：提取源库全部表并存档工作区快照
        plan_ext = self.client.post(
            "/api/modules/toolkit/tools/ddl-sync/plan",
            json={
                "mode": "extract_only",
                "source_connection_id": "conn_demo_sqlite",
                "table_patterns": "all",
            },
        )
        self.assertEqual(plan_ext.status_code, 200)
        p_ext_data = plan_ext.json()
        self.assertTrue(p_ext_data["ok"])
        self.assertGreaterEqual(p_ext_data["summary"]["executable"], 2)

        exec_ext = self.client.post(
            "/api/modules/toolkit/tools/ddl-sync/execute",
            json={
                "mode": "extract_only",
                "source_connection_id": "conn_demo_sqlite",
                "table_patterns": "all",
                "options": {"save_snapshot": True, "snapshot_name": "测试提取快照"},
            },
        )
        self.assertEqual(exec_ext.status_code, 200)
        ext_res = exec_ext.json()
        self.assertEqual(ext_res["status"], "SUCCESS")
        snap_id = ext_res["snapshot_id"]
        self.assertTrue(snap_id.startswith("SNP-"))

        # 2. 验证快照导出 (.sql / .csv rdam.ddl_sync_meta 兼容 / .json) 及重新导入解析
        for fmt in ("sql", "csv", "json"):
            exp = self.client.get(f"/api/modules/toolkit/tools/ddl-sync/snapshots/{snap_id}/export?fmt={fmt}")
            self.assertEqual(exp.status_code, 200, msg=f"export {fmt} failed")
            text = exp.content.decode("utf-8-sig")
            parsed = parse_imported_bundle(text, filename=f"test.{fmt}", default_schema="main")
            self.assertGreaterEqual(len(parsed["items"]), 2)

            imp = self.client.post(
                "/api/modules/toolkit/tools/ddl-sync/snapshots/import",
                json={"name": f"重导入_{fmt}", "filename": f"test.{fmt}", "content": text, "default_schema": "main"},
            )
            self.assertEqual(imp.status_code, 200)
            self.assertTrue(imp.json()["ok"])
            self.assertGreaterEqual(imp.json()["snapshot"]["table_count"], 2)

        # 3. 双库直连同步预检：dim_customer 应为 BACKUP_REBUILD（且告警 legacy_col 不在新结构），fact_transactions 为 CREATE_NEW
        plan_sync = self.client.post(
            "/api/modules/toolkit/tools/ddl-sync/plan",
            json={
                "mode": "direct_sync",
                "source_connection_id": "conn_demo_sqlite",
                "target_connection_id": "conn_target_sqlite",
                "selected_tables": ["main.dim_customer", "main.fact_transactions"],
            },
        )
        self.assertEqual(plan_sync.status_code, 200)
        ps = plan_sync.json()
        by_tbl = {t["table_name"]: t for t in ps["tables"]}
        self.assertEqual(by_tbl["dim_customer"]["action"], "BACKUP_REBUILD")
        self.assertTrue(any("legacy_col" in w for w in by_tbl["dim_customer"]["warnings"]))
        self.assertEqual(by_tbl["fact_transactions"]["action"], "CREATE_NEW")

        # 4. 未确认 (confirm_restore=False) 必须拦截拒绝执行
        blocked_exec = self.client.post(
            "/api/modules/toolkit/tools/ddl-sync/execute",
            json={
                "mode": "direct_sync",
                "source_connection_id": "conn_demo_sqlite",
                "target_connection_id": "conn_target_sqlite",
                "selected_tables": ["main.dim_customer", "main.fact_transactions"],
                "confirm_restore": False,
            },
        )
        self.assertEqual(blocked_exec.status_code, 400)

        # 5. 显式确认执行直连同步（含安全备份 + 建新表 + 同名列回插）
        # Note: target dim_customer has NOT NULL on open_date in new DDL, so let's test restore_snapshot with nullable cols first
        # AND test rollback on NOT NULL constraint violation!
        rb_exec = self.client.post(
            "/api/modules/toolkit/tools/ddl-sync/execute",
            json={
                "mode": "direct_sync",
                "source_connection_id": "conn_demo_sqlite",
                "target_connection_id": "conn_target_sqlite",
                "selected_tables": ["main.dim_customer", "main.fact_transactions"],
                "confirm_restore": True,
                "options": {"on_restore_error": "rollback", "continue_on_error": True},
            },
        )
        self.assertEqual(rb_exec.status_code, 200)
        rb_res = rb_exec.json()
        # fact_transactions 成功全新创建；dim_customer 因新表 NOT NULL 列缺值触发回插失败并整表原子回滚！
        self.assertEqual(rb_res["status"], "PARTIAL")
        self.assertEqual(rb_res["summary"]["created_count"], 1)
        self.assertEqual(rb_res["summary"]["failed_tables"], 1)
        with contextlib.closing(sqlite3.connect(self.target_db_path)) as conn:
            # 原 dim_customer 毫发无损（原子回滚验证）
            cnt_old = conn.execute("SELECT COUNT(1) FROM dim_customer WHERE legacy_col LIKE 'keep_in_bak%'").fetchone()[0]
            self.assertEqual(cnt_old, 2)
            # fact_transactions 已创建
            ft_exists = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='fact_transactions'").fetchone()
            self.assertIsNotNone(ft_exists)

        # 6. 验证 AI 诊断与不可变审计账本
        run_id = rb_res["run_id"]
        detail = self.client.get(f"/api/modules/toolkit/audit/runs/{run_id}").json()
        self.assertTrue(detail["digest_valid"])
        diag = self.client.post("/api/modules/toolkit/ai/diagnose-run", json={"run_id": run_id}).json()
        self.assertTrue(diag["ok"])
        self.assertTrue(bool(diag["diagnosis"]))

        # 7. 导入一个兼容目标旧数据的快照执行成功备份重建 + 数据回插 + skip_existing 策略验证
        compat_sql = """
        CREATE TABLE dim_customer (
            cust_id TEXT PRIMARY KEY,
            cust_name TEXT NOT NULL,
            region TEXT DEFAULT 'CN'
        );
        CREATE INDEX idx_dim_cust_name ON dim_customer (cust_name);
        """
        imp_compat = self.client.post(
            "/api/modules/toolkit/tools/ddl-sync/snapshots/import",
            json={"name": "兼容演进快照", "filename": "compat.sql", "content": compat_sql, "default_schema": "main"},
        ).json()
        compat_snap_id = imp_compat["snapshot"]["snapshot_id"]

        ok_exec = self.client.post(
            "/api/modules/toolkit/tools/ddl-sync/execute",
            json={
                "mode": "restore_snapshot",
                "target_connection_id": "conn_target_sqlite",
                "snapshot_id": compat_snap_id,
                "confirm_restore": True,
                "options": {"existing_table_policy": "backup_rebuild"},
            },
        ).json()
        self.assertEqual(ok_exec["status"], "SUCCESS")
        self.assertEqual(ok_exec["summary"]["rebuilt_count"], 1)
        self.assertEqual(ok_exec["summary"]["total_inserted_rows"], 2)

        with contextlib.closing(sqlite3.connect(self.target_db_path)) as conn:
            rows = conn.execute("SELECT cust_id, cust_name, region FROM dim_customer ORDER BY cust_id").fetchall()
            self.assertEqual(rows, [("C001", "旧客户甲", "CN"), ("C002", "旧客户乙", "CN")])
            bak_tbls = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'dim_customer_bak_%'"
            ).fetchall()
            self.assertEqual(len(bak_tbls), 1)

        # 8. skip_existing 策略验证：再次还原应直接跳过
        skip_exec = self.client.post(
            "/api/modules/toolkit/tools/ddl-sync/execute",
            json={
                "mode": "restore_snapshot",
                "target_connection_id": "conn_target_sqlite",
                "snapshot_id": compat_snap_id,
                "confirm_restore": True,
                "options": {"existing_table_policy": "skip_existing"},
            },
        ).json()
        self.assertEqual(skip_exec["status"], "SUCCESS")
        self.assertEqual(skip_exec["summary"]["skipped_tables"], 1)

        # 9. 一键清理备份表全链路验证（批次探查 + 全局扫描 + 安全拦截 + 原子清理 + 不可变审计存证 + 幂等复跑）
        sync_run_id = ok_exec["run_id"]
        self.assertEqual(ok_exec["target_connection_id"], "conn_target_sqlite")
        self.assertEqual(len(ok_exec["backup_tables"]), 1)
        bak_tbl_name = ok_exec["backup_tables"][0]["table_name"]
        self.assertTrue(is_ddl_sync_backup_table(bak_tbl_name))
        self.assertFalse(is_ddl_sync_backup_table("dim_customer"))
        self.assertFalse(is_ddl_sync_backup_table("dim_customer_bak"))
        self.assertFalse(is_ddl_sync_backup_table("sqlite_sequence"))
        self.assertTrue(is_system_schema("pg_catalog"))
        self.assertTrue(is_system_schema("pg_toast_temp_1"))
        self.assertIsNotNone(parse_ddl_sync_backup_table(f"{bak_tbl_name}_2"))

        # 9a. 按批次实时探查备份表
        list_run = self.client.post(
            "/api/modules/toolkit/tools/ddl-sync/backups/list",
            json={"run_id": sync_run_id},
        )
        self.assertEqual(list_run.status_code, 200)
        lr_data = list_run.json()
        self.assertTrue(lr_data["ok"])
        self.assertEqual(lr_data["connection_id"], "conn_target_sqlite")
        self.assertEqual(lr_data["summary"]["existing"], 1)
        self.assertEqual(lr_data["items"][0]["table_name"], bak_tbl_name)
        self.assertTrue(lr_data["items"][0]["exists"])
        self.assertEqual(lr_data["items"][0]["row_count_est"], 2)
        self.assertEqual(lr_data["items"][0]["origin_fq_name"], "main.dim_customer")

        # 9b. 按目标连接全局扫描备份表
        list_conn = self.client.post(
            "/api/modules/toolkit/tools/ddl-sync/backups/list",
            json={"connection_id": "conn_target_sqlite"},
        ).json()
        self.assertTrue(list_conn["ok"])
        self.assertTrue(any(it["table_name"] == bak_tbl_name for it in list_conn["items"]))

        # 9c. 安全防呆锁：缺少 confirm_drop=True 必须拦截
        no_confirm = self.client.post(
            "/api/modules/toolkit/tools/ddl-sync/backups/cleanup",
            json={
                "connection_id": "conn_target_sqlite",
                "backup_tables": [{"schema_name": "main", "table_name": bak_tbl_name}],
                "confirm_drop": False,
            },
        )
        self.assertEqual(no_confirm.status_code, 400)

        # 9d. 安全白名单硬护栏：尝试清理非备份正式业务表必须被拦截且原表毫发无损
        bad_drop = self.client.post(
            "/api/modules/toolkit/tools/ddl-sync/backups/cleanup",
            json={
                "connection_id": "conn_target_sqlite",
                "backup_tables": [{"schema_name": "main", "table_name": "dim_customer"}],
                "confirm_drop": True,
            },
        )
        self.assertEqual(bad_drop.status_code, 400)
        self.assertIn("安全护栏拦截", bad_drop.json().get("error", ""))

        # 9e. 确认清理备份表并校验审计回执与物理落盘结果
        clean_resp = self.client.post(
            "/api/modules/toolkit/tools/ddl-sync/backups/cleanup",
            json={
                "connection_id": "conn_target_sqlite",
                "backup_tables": [{"schema_name": "main", "table_name": bak_tbl_name}],
                "source_run_id": sync_run_id,
                "confirm_drop": True,
            },
        )
        self.assertEqual(clean_resp.status_code, 200)
        clean_res = clean_resp.json()
        self.assertEqual(clean_res["status"], "SUCCESS")
        self.assertEqual(clean_res["mode"], "cleanup_backups")
        self.assertEqual(clean_res["summary"]["dropped_count"], 1)
        self.assertEqual(clean_res["dropped_fqs"], [f"main.{bak_tbl_name}"])

        with contextlib.closing(sqlite3.connect(self.target_db_path)) as conn:
            rem_baks = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'dim_customer_bak_%'"
            ).fetchall()
            self.assertEqual(len(rem_baks), 0)
            live_cnt = conn.execute("SELECT COUNT(1) FROM dim_customer").fetchone()[0]
            self.assertEqual(live_cnt, 2)

        # 校验原同步回执不可变摘要仍然有效，新清理回执摘要有效且记录精确 DROP SQL
        orig_detail = self.client.get(f"/api/modules/toolkit/audit/runs/{sync_run_id}").json()
        self.assertTrue(orig_detail["digest_valid"])
        clean_detail = self.client.get(f"/api/modules/toolkit/audit/runs/{clean_res['run_id']}").json()
        self.assertTrue(clean_detail["digest_valid"])
        self.assertEqual(clean_detail["run"]["parent_run_id"], sync_run_id)
        self.assertEqual(clean_detail["items"][0]["action_type"], "DROP_BACKUP_TABLE")
        self.assertIn("DROP TABLE IF EXISTS", clean_detail["items"][0]["executed_sql"])

        # 9f. 再次探查原批次应显示已清理 (exists=False)，重复清理幂等跳过
        list_after = self.client.post(
            "/api/modules/toolkit/tools/ddl-sync/backups/list",
            json={"run_id": sync_run_id},
        ).json()
        self.assertEqual(list_after["summary"]["existing"], 0)
        self.assertEqual(list_after["summary"]["already_gone"], 1)
        self.assertFalse(list_after["items"][0]["exists"])

        clean_again = self.client.post(
            "/api/modules/toolkit/tools/ddl-sync/backups/cleanup",
            json={
                "connection_id": "conn_target_sqlite",
                "backup_tables": [{"schema_name": "main", "table_name": bak_tbl_name}],
                "source_run_id": sync_run_id,
                "confirm_drop": True,
            },
        ).json()
        self.assertEqual(clean_again["status"], "SKIPPED")
        self.assertEqual(clean_again["summary"]["already_gone_count"], 1)

    def test_pg_dialect_backup_list_and_drop_guards(self) -> None:
        pg = PostgresDialectAdapter(db_type="POSTGRESQL", default_schema="rdam")
        dws = DwsDialectAdapter(db_type="DWS", default_schema="rdam")

        class _PgBakSess(_MockPgSession):
            def probe_all(self, sql: str, params: Optional[Sequence[Any]] = None) -> Optional[List[Tuple[Any, ...]]]:
                _ = params
                if "pg_total_relation_size" in sql.lower():
                    return [
                        ("rdam", "fact_sales_bak_20261211_175500", "r", 1200, 65536),
                        ("rdam", "fact_sales_bak_manual", "r", 10, 8192),
                        ("pg_catalog", "sys_bak_20261211_175500", "r", 1, 8192),
                    ]
                return []

            def probe_one(self, sql: str, params: Optional[Sequence[Any]] = None) -> Optional[Tuple[Any, ...]]:
                _ = params
                if "c.relkind in ('r', 'p')" in sql.lower():
                    return ("rdam", "fact_sales_bak_20261211_175500")
                return super().probe_one(sql, params)

        sess = _PgBakSess(is_dws=False)
        listed = dws.list_backup_tables(sess, env={"has_relispartition": True})
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["fq_name"], "rdam.fact_sales_bak_20261211_175500")
        self.assertEqual(listed[0]["size_bytes"], 65536)

        with self.assertRaises(ValueError):
            pg.drop_backup_table(sess, "rdam", "fact_sales")
        with self.assertRaises(ValueError):
            pg.drop_backup_table(sess, "pg_catalog", "fact_sales_bak_20261211_175500")

        res_restrict = pg.drop_backup_table(sess, "rdam", "fact_sales_bak_20261211_175500", cascade=False)
        self.assertTrue(res_restrict["dropped"])
        self.assertEqual(res_restrict["executed_sql"], 'DROP TABLE IF EXISTS "rdam"."fact_sales_bak_20261211_175500"')

        res_cascade = dws.drop_backup_table(sess, "rdam", "fact_sales_bak_20261211_175500", cascade=True)
        self.assertTrue(res_cascade["dropped"])
        self.assertEqual(
            res_cascade["executed_sql"],
            'DROP TABLE IF EXISTS "rdam"."fact_sales_bak_20261211_175500" CASCADE',
        )

    def test_direct_sync_creates_missing_target_table_and_detects_reversed_direction(self) -> None:
        # 1. 目标库缺少 fact_transactions：即使选择 skip_existing 策略，缺失表仍必须走 CREATE_NEW 并成功新建表
        plan_missing = self.client.post(
            "/api/modules/toolkit/tools/ddl-sync/plan",
            json={
                "mode": "direct_sync",
                "source_connection_id": "conn_demo_sqlite",
                "target_connection_id": "conn_target_sqlite",
                "table_patterns": "fact_transactions, dim_customer",
                "options": {"existing_table_policy": "skip_existing"},
            },
        )
        self.assertEqual(plan_missing.status_code, 200)
        pm = plan_missing.json()
        self.assertEqual(pm["unmatched_rules"], [])
        self.assertEqual(pm["reversed_hits"], [])
        by_tbl = {t["table_name"]: t for t in pm["tables"]}
        self.assertEqual(by_tbl["fact_transactions"]["action"], "CREATE_NEW")
        self.assertFalse(by_tbl["fact_transactions"]["target_exists"])
        self.assertEqual(by_tbl["dim_customer"]["action"], "SKIP_EXISTING")
        self.assertTrue(by_tbl["dim_customer"]["target_exists"])

        # 2. 若用户误把来源与目标选反（来源=target 库无 fact_transactions，目标=demo 库有该表），预检应给出反向命中预警
        plan_rev = self.client.post(
            "/api/modules/toolkit/tools/ddl-sync/plan",
            json={
                "mode": "direct_sync",
                "source_connection_id": "conn_target_sqlite",
                "target_connection_id": "conn_demo_sqlite",
                "table_patterns": "fact_transactions",
            },
        )
        self.assertEqual(plan_rev.status_code, 200)
        pr = plan_rev.json()
        self.assertEqual(pr["summary"]["total"], 0)
        self.assertEqual(pr["unmatched_rules"], ["fact_transactions"])
        self.assertEqual(pr["reversed_hits"], ["main.fact_transactions"])
        self.assertTrue(any("对调来源与目标数据源" in w for w in pr["warnings"]))

        # 3. 执行跨库直连：自动在目标库新建缺失的 fact_transactions，并跳过已存在的 dim_customer
        exec_res = self.client.post(
            "/api/modules/toolkit/tools/ddl-sync/execute",
            json={
                "mode": "direct_sync",
                "source_connection_id": "conn_demo_sqlite",
                "target_connection_id": "conn_target_sqlite",
                "table_patterns": "fact_transactions, dim_customer",
                "confirm_restore": True,
                "options": {"existing_table_policy": "skip_existing"},
            },
        ).json()
        self.assertEqual(exec_res["status"], "SUCCESS")
        self.assertEqual(exec_res["summary"]["created_count"], 1)
        self.assertEqual(exec_res["summary"]["skipped_tables"], 1)

        with contextlib.closing(sqlite3.connect(self.target_db_path)) as conn:
            created = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='fact_transactions'"
            ).fetchone()
            self.assertIsNotNone(created)

    def test_schemaless_fallback_and_explicit_backup_name_resolution(self) -> None:
        from backend.tools.ddl_sync import (
            _collect_explicit_table_keys,
            _collect_schemaless_fallback_rules,
            _find_unmatched_ddl_rules,
        )

        # 1. 裸表名在默认 Schema (public) 未命中时自动回退至 %.<table>，带 Schema 的规则不盲目回退
        exact_fb, wild_fb = _collect_schemaless_fallback_rules(
            ["rdam.fixed_tbl"],
            "new_tbl, fact_%, all",
            resolved=[("rdam", "fixed_tbl")],
            default_schema="public",
            escape_underscore=True,
        )
        self.assertEqual(exact_fb, ["%.new_tbl"])
        self.assertEqual(wild_fb, ["%.fact_%"])

        exact_all, wild_all = _collect_schemaless_fallback_rules(
            [],
            "all",
            resolved=[],
            default_schema="public",
            escape_underscore=True,
        )
        self.assertEqual(exact_all, [])
        self.assertEqual(wild_all, ["%.%"])

        # 2. 精确输入的 *_bak_* 表名进入显式白名单，不会被 exclude_backup_tables 误滤
        exp_keys = _collect_explicit_table_keys(
            [],
            "rdam.order_bak_v1, fact_%, all",
            escape_underscore=True,
        )
        self.assertIn("rdam.order_bak_v1", exp_keys)
        self.assertIn("order_bak_v1", exp_keys)
        self.assertNotIn("fact_%", exp_keys)

        # 3. 未命中规则精准识别
        unmatched = _find_unmatched_ddl_rules(
            [],
            "new_tbl, missing_tbl",
            resolved=[("rdam", "new_tbl")],
            default_schema="public",
            escape_underscore=True,
        )
        self.assertEqual(unmatched, ["missing_tbl"])

        # 4. DWS resolve_tables 支持 relkind='p' 并能在旧版缺 relispartition 时自动降级回退
        dws = DwsDialectAdapter(db_type="DWS", default_schema="public")

        class _MultiSchemaDwsSess(_MockPgSession):
            def __init__(self, has_relispart: bool) -> None:
                super().__init__(is_dws=True)
                self._has_relispart = has_relispart

            def probe_all(self, sql: str, params: Optional[Sequence[Any]] = None) -> Optional[List[Tuple[Any, ...]]]:
                _ = params
                if "relispartition" in sql:
                    if not self._has_relispart:
                        return None
                    return [("rdam", "fact_part_new", "p"), ("rdam", "dim_plain", "r")]
                return super().probe_all(sql, params)

            def query_all(self, sql: str, params: Optional[Sequence[Any]] = None) -> List[Tuple[Any, ...]]:
                _ = params
                if "pg_class c" in sql.lower():
                    return [("rdam", "dim_legacy", "r")]
                return super().query_all(sql, params)

        sess_new = _MultiSchemaDwsSess(has_relispart=True)
        hits_new = dws.resolve_tables(sess_new, selected_tables=(), table_patterns="%.fact_part_new, %.dim_%")
        self.assertEqual(hits_new, [("rdam", "dim_plain"), ("rdam", "fact_part_new")])

        sess_old = _MultiSchemaDwsSess(has_relispart=False)
        hits_old = dws.resolve_tables(sess_old, selected_tables=(), table_patterns="%.dim_legacy")
        self.assertEqual(hits_old, [("rdam", "dim_legacy")])


class _FakeInceptorThriftClient:
    """模拟 Data.O.G 原生 InceptorThriftClient（无 .cursor()/.commit()/.rollback()，仅暴露 execute_query）."""

    def __init__(
        self,
        *,
        current_db: str = "default",
        databases: Optional[List[str]] = None,
        tables_by_db: Optional[Dict[str, Dict[str, Dict[str, Any]]]] = None,
        deny_show_tables_dbs: Optional[set[str]] = None,
        fail_create_table: bool = False,
    ) -> None:
        self.current_db = current_db
        self.databases: List[str] = list(databases or ["default"])
        self.tables: Dict[str, Dict[str, Dict[str, Any]]] = {
            db.lower(): {t.lower(): dict(meta) for t, meta in tbls.items()}
            for db, tbls in (tables_by_db or {}).items()
        }
        self.deny_show_tables_dbs = {d.lower() for d in (deny_show_tables_dbs or set())}
        self.fail_create_table = fail_create_table
        self.executed_sqls: List[str] = []
        self.last_max_rows: Optional[int] = None

    def _split_fq(self, raw: str) -> Tuple[str, str]:
        clean = raw.strip().rstrip(";").strip()
        if "." in clean:
            d, t = clean.split(".", 1)
            return d.strip().strip("`").strip('"'), t.strip().strip("`").strip('"')
        return self.current_db, clean.strip("`").strip('"')

    def execute_query(self, sql: str, max_rows: Optional[int] = 5000) -> List[List[Any]]:
        self.last_max_rows = max_rows
        s = sql.strip().rstrip(";").strip()
        self.executed_sqls.append(s)
        up = s.upper()

        if up == "SELECT VERSION()":
            return [["Transwarp Inceptor 9.3.2"]]
        if up == "SELECT CURRENT_DATABASE()":
            return [[self.current_db]]
        if up == "SHOW DATABASES":
            return [[db] for db in self.databases]

        m_show_t = re.match(r"^SHOW\s+TABLES\s+IN\s+(.+)$", s, re.IGNORECASE)
        if m_show_t:
            db = m_show_t.group(1).strip().strip("`").strip('"')
            if db.lower() in self.deny_show_tables_dbs:
                raise RuntimeError(f"Permission denied: SHOW TABLES IN {db}")
            if db.lower() not in self.tables:
                if not any(d.lower() == db.lower() for d in self.databases):
                    raise RuntimeError(f"Database does not exist: {db}")
                return []
            return [[t_meta["name"]] for t_meta in self.tables[db.lower()].values()]

        m_desc = re.match(r"^DESCRIBE\s+FORMATTED\s+(.+)$", s, re.IGNORECASE)
        if m_desc:
            db, tbl = self._split_fq(m_desc.group(1))
            t_meta = self.tables.get(db.lower(), {}).get(tbl.lower())
            if not t_meta:
                raise RuntimeError(f"Table not found: {db}.{tbl}")
            rows: List[List[Any]] = [["# col_name", "data_type", "comment"]]
            for cname, ctype in t_meta.get("columns", []):
                rows.append([cname, ctype, ""])
            if t_meta.get("part_columns"):
                rows.append(["# Partition Information", "", ""])
                rows.append(["# col_name", "data_type", "comment"])
                for cname, ctype in t_meta["part_columns"]:
                    rows.append([cname, ctype, ""])
            rows.append(["# Detailed Table Information", "", ""])
            rows.append(["Table Type:", t_meta.get("table_type", "MANAGED_TABLE"), ""])
            rows.append(["Table Parameters:", "transactional", "true" if t_meta.get("acid") else "false"])
            rows.append(["# Storage Information", "", ""])
            rows.append(["InputFormat:", t_meta.get("inputformat", "org.apache.hadoop.hive.ql.io.orc.OrcInputFormat"), ""])
            return rows

        m_show_c = re.match(r"^SHOW\s+CREATE\s+TABLE\s+(.+)$", s, re.IGNORECASE)
        if m_show_c:
            db, tbl = self._split_fq(m_show_c.group(1))
            t_meta = self.tables.get(db.lower(), {}).get(tbl.lower())
            if not t_meta:
                raise RuntimeError(f"Table not found: {db}.{tbl}")
            return [[line] for line in str(t_meta["ddl"]).splitlines()]

        m_create_db = re.match(r"^CREATE\s+DATABASE\s+(?:IF\s+NOT\s+EXISTS\s+)?(.+)$", s, re.IGNORECASE)
        if m_create_db:
            db = m_create_db.group(1).strip().strip("`").strip('"')
            if not any(d.lower() == db.lower() for d in self.databases):
                self.databases.append(db)
            self.tables.setdefault(db.lower(), {})
            return []

        m_create_tbl = re.match(
            r"^CREATE\s+(?:(?:EXTERNAL|TEMPORARY|TRANSACTIONAL)\s+)*TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(`[^`]+`|[a-zA-Z0-9_]+)(?:\s*\.\s*(`[^`]+`|[a-zA-Z0-9_]+))?",
            s,
            re.IGNORECASE,
        )
        if m_create_tbl:
            if self.fail_create_table:
                raise RuntimeError("Simulated Inceptor CREATE TABLE failure")
            if m_create_tbl.group(2):
                db = m_create_tbl.group(1).strip("`")
                tbl = m_create_tbl.group(2).strip("`")
            else:
                db, tbl = self._split_fq(m_create_tbl.group(1))
            if not any(d.lower() == db.lower() for d in self.databases):
                raise RuntimeError(f"Database does not exist: {db}")
            cols = [(c, "string") for c in extract_ddl_column_names(s)]
            part_cols: List[Tuple[str, str]] = []
            mp = re.search(r"PARTITIONED\s+BY\s*\(([^)]+)\)", s, re.IGNORECASE)
            if mp:
                for p_line in mp.group(1).split(","):
                    toks = p_line.strip().split()
                    if len(toks) >= 2:
                        part_cols.append((toks[0].strip("`"), toks[1]))
            self.tables.setdefault(db.lower(), {})[tbl.lower()] = {
                "name": tbl,
                "columns": cols,
                "part_columns": part_cols,
                "ddl": s,
                "rows": 0,
                "acid": "transactional" in s.lower(),
            }
            return []

        m_ren = re.match(r"^ALTER\s+TABLE\s+([^\s]+)\s+RENAME\s+TO\s+([^\s]+)$", s, re.IGNORECASE)
        if m_ren:
            src_db, src_tbl = self._split_fq(m_ren.group(1))
            dst_db, dst_tbl = self._split_fq(m_ren.group(2))
            t_meta = self.tables.get(src_db.lower(), {}).pop(src_tbl.lower(), None)
            if not t_meta:
                raise RuntimeError(f"Table not found for rename: {src_db}.{src_tbl}")
            t_meta = dict(t_meta)
            t_meta["name"] = dst_tbl
            self.tables.setdefault(dst_db.lower(), {})[dst_tbl.lower()] = t_meta
            return []

        m_drop = re.match(r"^DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?([^\s]+)$", s, re.IGNORECASE)
        if m_drop:
            db, tbl = self._split_fq(m_drop.group(1))
            self.tables.get(db.lower(), {}).pop(tbl.lower(), None)
            return []

        m_sel1 = re.match(r"^SELECT\s+1\s+FROM\s+([^\s]+)\s+LIMIT\s+1$", s, re.IGNORECASE)
        if m_sel1:
            db, tbl = self._split_fq(m_sel1.group(1))
            t_meta = self.tables.get(db.lower(), {}).get(tbl.lower())
            return [[1]] if (t_meta and int(t_meta.get("rows") or 0) > 0) else []

        m_cnt = re.match(r"^SELECT\s+COUNT\(1\)\s+FROM\s+([^\s]+)$", s, re.IGNORECASE)
        if m_cnt:
            db, tbl = self._split_fq(m_cnt.group(1))
            t_meta = self.tables.get(db.lower(), {}).get(tbl.lower())
            return [[int(t_meta.get("rows") or 0)]] if t_meta else [[0]]

        m_ins = re.match(r"^INSERT\s+INTO\s+TABLE\s+([^\s(]+).*?\bFROM\s+([^\s]+)$", s, re.IGNORECASE | re.DOTALL)
        if m_ins:
            dst_db, dst_tbl = self._split_fq(m_ins.group(1))
            src_db, src_tbl = self._split_fq(m_ins.group(2))
            src_meta = self.tables.get(src_db.lower(), {}).get(src_tbl.lower())
            dst_meta = self.tables.get(dst_db.lower(), {}).get(dst_tbl.lower())
            if src_meta and dst_meta:
                dst_meta["rows"] = int(dst_meta.get("rows") or 0) + int(src_meta.get("rows") or 0)
            return []

        if up.startswith("SET "):
            return []

        return []

    def close(self) -> None:
        return None


class TestInceptorDdlSync(unittest.TestCase):
    """星环 Inceptor (Thrift 无 .cursor()) 跨环境表结构同步全链路测试."""

    def test_managed_session_supports_inceptor_thrift_without_cursor(self) -> None:
        from backend.db_session import ManagedDbSession

        thrift = _FakeInceptorThriftClient(
            current_db="brsk",
            databases=["default", "brsk"],
            tables_by_db={
                "brsk": {
                    "t_cust": {
                        "name": "t_cust",
                        "columns": [("id", "bigint")],
                        "ddl": "CREATE TABLE `brsk`.`t_cust` (`id` bigint) STORED AS ORC",
                    }
                }
            },
        )
        self.assertFalse(hasattr(thrift, "cursor"))
        sess = ManagedDbSession(thrift, db_type="INCEPTOR", writable=True, supports_savepoint=True)
        self.assertTrue(sess.is_thrift)
        self.assertFalse(sess.supports_savepoint)
        self.assertEqual(sess.query_scalar("SELECT current_database()"), "brsk")
        rows = sess.query_all("SHOW TABLES IN brsk")
        self.assertEqual(rows, [("t_cust",)])
        # query_all 必须传 max_rows=0，严防 5000 行截断漏表
        self.assertEqual(thrift.last_max_rows, 0)
        # 非事务 Thrift 下 begin/commit/rollback/cleanup 均安全空操作不报错
        sess.begin()
        sess.commit()
        sess.rollback()
        sess.cleanup_for_pool()

    def test_inceptor_ddl_sanitizer_handles_single_backtick_location_and_tblprops(self) -> None:
        raw_ddl = """
        CREATE TABLE `brsk.t_cust_info`(
          `cust_id` string COMMENT '客户号;主键',
          `remark` string COMMENT '客户\\'备注'
        )
        COMMENT '客户基础表'
        PARTITIONED BY (
          `etl_dt` string COMMENT '日期'
        )
        CLUSTERED BY (`cust_id`) INTO 8 BUCKETS
        ROW FORMAT SERDE 'org.apache.hadoop.hive.ql.io.orc.OrcSerde'
        STORED AS INPUTFORMAT 'org.apache.hadoop.hive.ql.io.orc.OrcInputFormat'
        OUTPUTFORMAT 'org.apache.hadoop.hive.ql.io.orc.OrcOutputFormat'
        LOCATION 'hdfs://uat-nameservice/inceptor1/user/hive/warehouse/brsk.db/t_cust_info'
        TBLPROPERTIES (
          'COLUMN_STATS_ACCURATE'='true',
          'numFiles'='14',
          'numRows'='12000',
          'rawDataSize'='999999',
          'totalSize'='123456',
          'transient_lastDdlTime'='1734321111',
          'transactional'='true'
        )
        """
        plan = sanitize_ddl_for_target(
            raw_ddl,
            target_dialect="INCEPTOR",
            source_schema="brsk",
            target_schema="prod_brsk",
        )
        self.assertEqual(len(plan.executable_stmts), 1)
        out_sql = plan.executable_stmts[0][1]
        # 正确拆开 Hive 单反引号 `db.tbl` 并用反引号重写目标库前缀（严禁生成 `prod_brsk`.`brsk.t_cust_info`）
        self.assertIn("CREATE TABLE `prod_brsk`.`t_cust_info`", out_sql)
        self.assertNotIn("`brsk.t_cust_info`", out_sql)
        self.assertNotIn("LOCATION", out_sql.upper())
        self.assertNotIn("transient_lastDdlTime", out_sql)
        self.assertNotIn("numFiles", out_sql)
        self.assertIn("'transactional'='true'", out_sql)
        self.assertIn("PARTITIONED BY", out_sql)
        self.assertIn("CLUSTERED BY", out_sql)
        self.assertIn("客户号;主键", out_sql)

    def test_inceptor_to_inceptor_create_new_and_backup_rebuild_e2e(self) -> None:
        import contextlib
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace

        src_ddl_new = """CREATE TABLE `brsk.t_new_policy`(
  `policy_id` string COMMENT '保单号',
  `amt` decimal(18,2) COMMENT '金额'
)
PARTITIONED BY (
  `etl_dt` string COMMENT '日期'
)
STORED AS ORC
LOCATION 'hdfs://uat-ns/warehouse/brsk.db/t_new_policy'
TBLPROPERTIES (
  'transactional'='true',
  'numRows'='888',
  'transient_lastDdlTime'='1734300000'
)"""
        src_ddl_existing = """CREATE TABLE `brsk`.`t_existing_cust`(
  `cust_id` string COMMENT '客户号',
  `cust_name` string COMMENT '姓名',
  `grade` string COMMENT '等级'
)
STORED AS ORC
LOCATION 'hdfs://uat-ns/warehouse/brsk.db/t_existing_cust'
TBLPROPERTIES ('transactional'='true', 'numFiles'='3')"""

        tgt_ddl_old = """CREATE TABLE `brsk`.`t_existing_cust`(
  `cust_id` string,
  `cust_name` string
)
STORED AS ORC
TBLPROPERTIES ('transactional'='true')"""

        src_thrift = _FakeInceptorThriftClient(
            current_db="brsk",
            databases=["default", "brsk", "restricted_db"],
            tables_by_db={
                "brsk": {
                    "t_new_policy": {
                        "name": "t_new_policy",
                        "columns": [("policy_id", "string"), ("amt", "decimal(18,2)")],
                        "part_columns": [("etl_dt", "string")],
                        "ddl": src_ddl_new,
                        "acid": True,
                        "rows": 10,
                    },
                    "t_existing_cust": {
                        "name": "t_existing_cust",
                        "columns": [("cust_id", "string"), ("cust_name", "string"), ("grade", "string")],
                        "part_columns": [],
                        "ddl": src_ddl_existing,
                        "acid": True,
                        "rows": 20,
                    },
                },
                "restricted_db": {
                    "t_exact_only": {
                        "name": "t_exact_only",
                        "columns": [("k", "string")],
                        "part_columns": [],
                        "ddl": "CREATE TABLE `restricted_db`.`t_exact_only` (`k` string) STORED AS ORC",
                        "acid": False,
                        "rows": 1,
                    }
                },
            },
            deny_show_tables_dbs={"restricted_db"},
        )
        # 下游目标环境：缺少 brsk.t_new_policy，且尚未建 restricted_db 库，仅有旧版 brsk.t_existing_cust (含 5 行数据)
        tgt_thrift = _FakeInceptorThriftClient(
            current_db="default",
            databases=["default", "brsk"],
            tables_by_db={
                "brsk": {
                    "t_existing_cust": {
                        "name": "t_existing_cust",
                        "columns": [("cust_id", "string"), ("cust_name", "string")],
                        "part_columns": [],
                        "ddl": tgt_ddl_old,
                        "acid": True,
                        "rows": 5,
                    }
                }
            },
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmpdir)
            ctx = app.state.platform_ctx
            ctx.connection_hub._profiles["conn_uat"] = types.SimpleNamespace(
                connection_id="conn_uat",
                name="UAT-BRSK",
                db_type="INCEPTOR",
                host="10.0.0.1",
                port=10000,
                dbname="brsk",
                default_schema="brsk",
                sqlite_path="",
                standard_format="AUTO",
            )
            ctx.connection_hub._profiles["conn_prod"] = types.SimpleNamespace(
                connection_id="conn_prod",
                name="PROD-BRSK",
                db_type="INCEPTOR",
                host="10.0.0.2",
                port=10000,
                dbname="brsk",
                default_schema="brsk",
                sqlite_path="",
                standard_format="AUTO",
            )
            clients = {"conn_uat": src_thrift, "conn_prod": tgt_thrift}
            orig_ro = ctx.connection_hub.readonly_session

            @contextlib.contextmanager
            def _inceptor_ro(cid: str, timeout_sec: int = 30):
                if cid in clients:
                    yield clients[cid]
                    return
                with orig_ro(cid, timeout_sec=timeout_sec) as c:
                    yield c

            @contextlib.contextmanager
            def _inceptor_rw(cid: str, timeout_sec: int = 120):
                if cid in clients:
                    yield clients[cid]
                    return
                with orig_ro(cid, timeout_sec=timeout_sec) as c:
                    yield c

            ctx.connection_hub.readonly_session = _inceptor_ro
            ctx.connection_hub.session = _inceptor_rw

            from backend.tools.ddl_sync import DdlSyncTool

            tool = DdlSyncTool()

            # 1. 预检：来源库 UAT-BRSK 选中 3 张表（含目标库完全不存在的表、SHOW TABLES 受限库里的精确表、以及目标已有旧表）
            plan_res = tool.plan(
                ctx,
                {
                    "mode": "direct_sync",
                    "source_connection_id": "conn_uat",
                    "target_connection_id": "conn_prod",
                    "selected_tables": [
                        "brsk.t_new_policy",
                        "brsk.t_existing_cust",
                        "restricted_db.t_exact_only",
                    ],
                },
            )
            self.assertTrue(plan_res["ok"])
            self.assertEqual(plan_res["unmatched_rules"], [])
            self.assertEqual(plan_res["summary"]["total"], 3)
            self.assertEqual(plan_res["summary"]["create_new"], 2)
            self.assertEqual(plan_res["summary"]["backup_rebuild"], 1)

            by_fq = {t["fq_name"]: t for t in plan_res["tables"]}
            self.assertEqual(by_fq["brsk.t_new_policy"]["action"], "CREATE_NEW")
            self.assertFalse(by_fq["brsk.t_new_policy"]["target_exists"])
            self.assertNotIn("LOCATION", by_fq["brsk.t_new_policy"]["sanitized_ddl"].upper())
            self.assertEqual(by_fq["restricted_db.t_exact_only"]["action"], "CREATE_NEW")
            self.assertFalse(by_fq["restricted_db.t_exact_only"]["target_schema_exists"])
            self.assertEqual(by_fq["brsk.t_existing_cust"]["action"], "BACKUP_REBUILD")

            # 2. 执行同步：缺失表直接按上游新建（含自动建 restricted_db 库），已有表备份重建并回插 5 行数据
            exec_res = tool.execute(
                ctx,
                {
                    "mode": "direct_sync",
                    "source_connection_id": "conn_uat",
                    "target_connection_id": "conn_prod",
                    "selected_tables": [
                        "brsk.t_new_policy",
                        "brsk.t_existing_cust",
                        "restricted_db.t_exact_only",
                    ],
                    "confirm_restore": True,
                },
            )
            self.assertEqual(exec_res["status"], "SUCCESS")
            self.assertEqual(exec_res["summary"]["created_count"], 2)
            self.assertEqual(exec_res["summary"]["rebuilt_count"], 1)
            self.assertEqual(exec_res["summary"]["total_inserted_rows"], 5)
            # 确认目标环境真实创建了两张新表及新库，且旧表数据完整回插
            self.assertIn("t_new_policy", tgt_thrift.tables["brsk"])
            self.assertIn("t_exact_only", tgt_thrift.tables["restricted_db"])
            self.assertEqual(tgt_thrift.tables["brsk"]["t_existing_cust"]["rows"], 5)

            # 3. 备份表扫描与一键安全清理
            baks = tool.list_backups(ctx, connection_id="conn_prod")
            self.assertEqual(len(baks["items"]), 1)
            bak_item = baks["items"][0]
            clean_res = tool.cleanup_backups(
                ctx,
                {
                    "connection_id": "conn_prod",
                    "backup_tables": [
                        {"schema_name": bak_item["schema_name"], "table_name": bak_item["table_name"]}
                    ],
                    "confirm_drop": True,
                },
            )
            self.assertEqual(clean_res["status"], "SUCCESS")
            self.assertEqual(clean_res["summary"]["dropped_count"], 1)

            # 4. 非事务 Inceptor 建表失败时的补偿回滚：老表被备份后新表建表失败，应自动把备份表还原回原表名
            tgt_thrift.fail_create_table = True
            rb_res = tool.execute(
                ctx,
                {
                    "mode": "direct_sync",
                    "source_connection_id": "conn_uat",
                    "target_connection_id": "conn_prod",
                    "selected_tables": ["brsk.t_existing_cust"],
                    "confirm_restore": True,
                    "options": {"on_restore_error": "rollback"},
                },
            )
            self.assertEqual(rb_res["status"], "FAILED")
            self.assertIn("已自动还原原表", rb_res["tables"][0]["message"])
            self.assertIn("t_existing_cust", tgt_thrift.tables["brsk"])
            self.assertEqual(tgt_thrift.tables["brsk"]["t_existing_cust"]["rows"], 5)

    def test_holodesk_strips_all_tblproperties_including_cluster_shiva_and_quoted_values(self) -> None:
        raw_ddl = """
        CREATE TABLE `brsk.t_holo_ledger`(
          `cust_id` string COMMENT '客户号',
          `biz_dt` string COMMENT '业务日期',
          `amt` decimal(18,2) COMMENT '金额'
        )
        COMMENT '含 LOCATION 和 TBLPROPERTIES (a=1) 的正常中文备注'
        PARTITIONED BY RANGE (`biz_dt`) (
          PARTITION `p_202601` VALUES LESS THAN ('20260201'),
          PARTITION `p_max` VALUES LESS THAN (MAXVALUE)
        )
        CLUSTERED BY (`cust_id`) INTO 8 BUCKETS
        STORED AS HOLODESK
        LOCATION 'hdfs://uat-nameservice/inceptor1/user/hive/warehouse/brsk.db/t_holo_ledger'
        TBLPROPERTIES (
          'holodesk.datablock.path'='/shiva/brsk/t_holo_ledger_1001',
          'holodesk.shiva.table.name'='inceptor1_brsk_t_holo_ledger_1001',
          "holodesk.dimension"="cust_id, biz_dt",
          'holodesk.meta'='{"version":2,"sections":[1,2]}',
          'holodesk.datablock.replica'='3',
          'holodesk.storage.policy'='HOT',
          'holodesk.rowkey.version'='v1',
          'shiva.table.id'='998877',
          'stargate.table'='true',
          'storage_handler'='io.transwarp.inceptor.storagehandler.HolodeskStorageHandler',
          'transactional'='true',
          'transient_lastDdlTime'='1734321111'
        )
        """
        plan = sanitize_ddl_for_target(
            raw_ddl,
            target_dialect="INCEPTOR",
            source_schema="brsk",
            target_schema="prod_brsk",
        )
        self.assertEqual(len(plan.executable_stmts), 1)
        out_sql = plan.executable_stmts[0][1]
        self.assertIn("CREATE TABLE `prod_brsk`.`t_holo_ledger`", out_sql)
        self.assertIn("STORED AS HOLODESK", out_sql)
        self.assertIn("PARTITIONED BY RANGE", out_sql)
        self.assertIn("CLUSTERED BY (`cust_id`) INTO 8 BUCKETS", out_sql)
        # 表注释中的字样必须完整保留，不可被 LOCATION/TBLPROPERTIES 清洗误伤
        self.assertIn("含 LOCATION 和 TBLPROPERTIES (a=1) 的正常中文备注", out_sql)
        # 所有 TBLPROPERTIES 与源集群 LOCATION 必须整体剥离
        self.assertNotIn("hdfs://uat-nameservice", out_sql)
        self.assertNotIn("holodesk.datablock", out_sql.lower())
        self.assertNotIn("holodesk.shiva", out_sql.lower())
        self.assertNotIn("holodesk.dimension", out_sql.lower())
        self.assertNotIn("holodesk.storage.policy", out_sql.lower())
        self.assertNotIn("shiva.table.id", out_sql.lower())
        self.assertNotIn("transactional", out_sql.lower())
        self.assertNotRegex(out_sql, r"\n\s*TBLPROPERTIES\s*\(")
        self.assertTrue(any("Holodesk" in n and "TBLPROPERTIES" in n for n in plan.transformations))

    def test_holodesk_normalizes_legacy_serde_external_and_implicit_holodesk(self) -> None:
        # 1) 旧版 TDH Inceptor SHOW CREATE TABLE 吐出的 EXTERNAL + LazySimpleSerDe + HolodeskStorageHandler + SERDEPROPERTIES + 双引号 LOCATION
        legacy_ddl = """
        CREATE EXTERNAL TABLE `brsk.t_holo_legacy`(
          `id` bigint,
          `val` string
        )
        ROW FORMAT SERDE
          'org.apache.hadoop.hive.serde2.lazy.LazySimpleSerDe'
        STORED BY
          'io.transwarp.inceptor.storagehandler.HolodeskStorageHandler'
        WITH SERDEPROPERTIES (
          'serialization.format'='1'
        )
        LOCATION "hdfs://uat-ns/warehouse/brsk.db/t_holo_legacy"
        TBLPROPERTIES (
          'holodesk.datablock.size'='256',
          'inceptor.crud'='true',
          'EXTERNAL'='TRUE'
        )
        """
        plan1 = sanitize_ddl_for_target(legacy_ddl, target_dialect="INCEPTOR", source_schema="brsk", target_schema="brsk")
        sql1 = plan1.executable_stmts[0][1]
        self.assertIn("CREATE TABLE `brsk`.`t_holo_legacy`", sql1)
        self.assertNotIn("EXTERNAL", sql1.upper())
        self.assertNotIn("ROW FORMAT", sql1.upper())
        self.assertNotIn("STORED BY", sql1.upper())
        self.assertNotIn("SERDEPROPERTIES", sql1.upper())
        self.assertNotIn("LOCATION", sql1.upper())
        self.assertNotIn("TBLPROPERTIES", sql1.upper())
        self.assertIn("STORED AS HOLODESK", sql1)

        # 2) 省略 STORED AS、仅在 TBLPROPERTIES 暴露 holodesk.*/shiva.* 的隐式 Holodesk 表：剥离 TBLPROPERTIES 时补齐 STORED AS HOLODESK
        implicit_ddl = """
        CREATE TABLE `brsk`.`t_holo_implicit`(
          `id` bigint
        )
        TBLPROPERTIES (
          'holodesk.datablock.version'='2',
          'shiva.table.name'='brsk_t_holo_implicit_1'
        )
        """
        plan2 = sanitize_ddl_for_target(implicit_ddl, target_dialect="INCEPTOR", source_schema="brsk", target_schema="brsk")
        sql2 = plan2.executable_stmts[0][1]
        self.assertNotIn("TBLPROPERTIES", sql2.upper())
        self.assertIn("STORED AS HOLODESK", sql2)

        # 3) CREATE HOLODESK TABLE + 独立 HOLODESK.STORAGE.POLICY = 'HOT'
        shorthand_ddl = """
        CREATE HOLODESK TABLE brsk.t_holo_short (
          `id` int
        )
        STORED AS HOLODESK
        HOLODESK.STORAGE.POLICY = 'HOT'
        """
        plan3 = sanitize_ddl_for_target(shorthand_ddl, target_dialect="ARGODB", source_schema="brsk", target_schema="prod")
        sql3 = plan3.executable_stmts[0][1]
        self.assertIn("CREATE TABLE `prod`.t_holo_short", sql3)
        self.assertIn("STORED AS HOLODESK", sql3)
        self.assertNotIn("STORAGE.POLICY", sql3.upper())

    def test_inceptor_tblproperties_whitelist_per_storage_engine_and_location_safety(self) -> None:
        # 1) ORC ACID：仅保留 transactional=true / transactional_properties / orc.*，剥离 holodesk.*/stats/EXTERNAL，且保护名为 location 的分桶列
        orc_ddl = """
        CREATE TABLE `brsk`.`t_orc_ok`(
          `id` bigint,
          `location` string
        )
        CLUSTERED BY (id, location) INTO 8 BUCKETS
        STORED AS ORC
        LOCATION 'hdfs://uat-ns/warehouse/brsk.db/t_orc_ok'
        TBLPROPERTIES (
          'transactional'='true',
          'transactional_properties'='default',
          'orc.compress'='SNAPPY',
          'holodesk.stray'='bad',
          'EXTERNAL'='FALSE',
          'compactorthreshold.hive.compactor.delta.num.threshold'='10',
          'transient_lastDdlTime'='1734321111'
        )
        """
        p_orc = sanitize_ddl_for_target(orc_ddl, target_dialect="INCEPTOR", source_schema="brsk", target_schema="brsk")
        s_orc = p_orc.executable_stmts[0][1]
        self.assertIn("CLUSTERED BY (id, location) INTO 8 BUCKETS", s_orc)
        self.assertNotIn("hdfs://uat-ns", s_orc)
        self.assertIn("'transactional'='true'", s_orc)
        self.assertIn("'transactional_properties'='default'", s_orc)
        self.assertIn("'orc.compress'='SNAPPY'", s_orc)
        self.assertNotIn("holodesk.stray", s_orc)
        self.assertNotIn("compactorthreshold", s_orc)
        self.assertNotIn("EXTERNAL", s_orc)

        # 2) ORC 非事务（transactional=false）与空 TBLPROPERTIES ()：均整体剥离
        orc_non_acid = """
        CREATE TABLE `brsk`.`t_orc_plain`(`id` bigint)
        STORED AS ORC
        TBLPROPERTIES ('transactional'='false', 'transactional_properties'='default', 'numFiles'='2')
        """
        s_plain = sanitize_ddl_for_target(orc_non_acid, target_dialect="INCEPTOR", source_schema="brsk", target_schema="brsk").executable_stmts[0][1]
        self.assertNotIn("TBLPROPERTIES", s_plain.upper())

        empty_tblp = "CREATE TABLE `brsk`.`t_empty_p`(`id` int) STORED AS PARQUET TBLPROPERTIES ()"
        s_empty = sanitize_ddl_for_target(empty_tblp, target_dialect="INCEPTOR", source_schema="brsk", target_schema="brsk").executable_stmts[0][1]
        self.assertNotIn("TBLPROPERTIES", s_empty.upper())

        # 3) PARQUET 与 TEXTFILE 严格白名单（绝不透传 transactional=true）
        pq_ddl = """
        CREATE TABLE `brsk`.`t_pq`(`id` int)
        STORED AS PARQUET
        TBLPROPERTIES ('parquet.compression'='SNAPPY', 'transactional'='true', 'numRows'='100')
        """
        s_pq = sanitize_ddl_for_target(pq_ddl, target_dialect="INCEPTOR", source_schema="brsk", target_schema="brsk").executable_stmts[0][1]
        self.assertIn("'parquet.compression'='SNAPPY'", s_pq)
        self.assertNotIn("transactional", s_pq.lower())

        txt_ddl = """
        CREATE TABLE `brsk`.`t_csv`(`id` string)
        ROW FORMAT DELIMITED FIELDS TERMINATED BY ','
        STORED AS TEXTFILE
        TBLPROPERTIES ('skip.header.line.count'='1', 'transactional'='true', 'numFiles'='3')
        """
        s_txt = sanitize_ddl_for_target(txt_ddl, target_dialect="INCEPTOR", source_schema="brsk", target_schema="brsk").executable_stmts[0][1]
        self.assertIn("'skip.header.line.count'='1'", s_txt)
        self.assertNotIn("transactional", s_txt.lower())

    def test_pg_dws_to_inceptor_cross_dialect_constraints_types_and_column_safety(self) -> None:
        pg_ddl = """
        CREATE TABLE public.t_orders (
          order_id bigserial PRIMARY KEY,
          cust_code character varying(64) NOT NULL,
          memo character varying DEFAULT ''::character varying,
          big_vc varchar(100000),
          long_ch char(300),
          raw_num numeric,
          huge_num numeric(50, 4),
          payload jsonb,
          tags text[],
          "text" text NOT NULL,
          created_at timestamp(6) without time zone DEFAULT pg_systimestamp(),
          CONSTRAINT pk_orders PRIMARY KEY (order_id),
          CONSTRAINT chk_amt CHECK (raw_num >= 0)
        )
        WITH (orientation=row, compression=no)
        DISTRIBUTE BY HASH (order_id)
        PARTITION BY RANGE (created_at);
        """
        plan = sanitize_ddl_for_target(
            pg_ddl,
            target_dialect="ARGODB",
            source_schema="public",
            target_schema="ods_fin",
        )
        sql = plan.executable_stmts[0][1]
        self.assertIn("CREATE TABLE `ods_fin`.t_orders", sql)
        self.assertIn("`order_id` BIGINT", sql)
        self.assertIn("`cust_code` VARCHAR(64)", sql)
        # 裸 character varying / 超 65535 varchar 必须转 STRING（Inceptor 禁止裸 VARCHAR）
        self.assertIn("`memo` STRING", sql)
        self.assertIn("`big_vc` STRING", sql)
        # 超 255 CHAR 必须升 VARCHAR（Inceptor CHAR 上限 255）
        self.assertIn("`long_ch` VARCHAR(300)", sql)
        # 裸 numeric 必须转 DECIMAL(38,10)（避免 Hive 默认 DECIMAL(10,0) 静默截断）；超 38 位钳位 38
        self.assertIn("`raw_num` DECIMAL(38,10)", sql)
        self.assertIn("`huge_num` DECIMAL(38,4)", sql)
        self.assertIn("`payload` STRING", sql)
        self.assertIn("`tags` STRING", sql)
        # 列名本身为 "text" 时绝不可被误改
        self.assertIn("`text` STRING", sql)
        self.assertIn("`created_at` TIMESTAMP", sql)
        self.assertIn("STORED AS HOLODESK", sql)
        for forbidden in ("PRIMARY KEY", "CONSTRAINT", "CHECK", "DEFAULT", "NOT NULL", "DISTRIBUTE BY", "PARTITION BY", "WITH ("):
            self.assertNotIn(forbidden, sql.upper())

    def test_inceptor_synthesize_ddl_and_restore_range_and_non_acid_fallback(self) -> None:
        from backend.db_session import ManagedDbSession
        from backend.dialects.inceptor import InceptorDialectAdapter, parse_describe_formatted_rows

        adapter = InceptorDialectAdapter(db_type="INCEPTOR", default_schema="brsk")

        # 1) _synthesize_create_table_ddl: Holodesk 表即使 table_params 含 transactional=true 也绝不拼 TBLPROPERTIES
        holo_desc = [
            ("# col_name", "data_type", "comment"),
            ("cust_id", "string", "客户号"),
            ("amt", "decimal(18,2)", "金额"),
            ("# Detailed Table Information", "", ""),
            ("Table Type:", "MANAGED_TABLE", ""),
            ("Table Parameters:", "transactional", "true"),
            ("", "holodesk.datablock.replica", "3"),
            ("# Storage Information", "", ""),
            ("Storage Handler:", "io.transwarp.inceptor.storagehandler.HolodeskStorageHandler", ""),
        ]
        holo_ddl = adapter._synthesize_create_table_ddl("brsk", "t_holo_syn", parse_describe_formatted_rows(holo_desc))
        self.assertIn("STORED AS HOLODESK", holo_ddl)
        self.assertIn("COMMENT '客户号'", holo_ddl)
        self.assertNotIn("TBLPROPERTIES", holo_ddl)

        # 2) _synthesize_create_table_ddl: ORC ACID 表保留分桶声明与 transactional=true
        orc_desc = [
            ("# col_name", "data_type", "comment"),
            ("cust_id", "string", ""),
            ("# Detailed Table Information", "", ""),
            ("Table Type:", "MANAGED_TABLE", ""),
            ("Table Parameters:", "transactional", "true"),
            ("# Storage Information", "", ""),
            ("InputFormat:", "org.apache.hadoop.hive.ql.io.orc.OrcInputFormat", ""),
            ("Num Buckets:", "8", ""),
            ("Bucket Columns:", "[cust_id]", ""),
        ]
        orc_ddl = adapter._synthesize_create_table_ddl("brsk", "t_orc_syn", parse_describe_formatted_rows(orc_desc))
        self.assertIn("CLUSTERED BY (`cust_id`) INTO 8 BUCKETS", orc_ddl)
        self.assertIn("STORED AS ORC", orc_ddl)
        self.assertIn("TBLPROPERTIES ('transactional'='true')", orc_ddl)

        # 3) restore_data_from_backup: Range 分区 Holodesk 表（即便 DESCRIBE 把 Range 键归入 # Partition Information）不可误拼 Hive PARTITION(...)
        class _RangeAndNonAcidClient:
            def __init__(self) -> None:
                self.sqls: List[str] = []
                self.reject_col_list_once = True

            def execute_query(self, sql: str, max_rows: int = 0) -> List[List[Any]]:
                s = sql.strip()
                self.sqls.append(s)
                up = s.upper()
                if up.startswith("DESCRIBE FORMATTED") and "T_RANGE_HOLO" in up:
                    return [
                        ["# col_name", "data_type", "comment"],
                        ["id", "bigint", ""],
                        ["# Partition Information", "", ""],
                        ["# col_name", "data_type", "comment"],
                        ["biz_dt", "string", ""],
                    ]
                if up.startswith("SHOW CREATE TABLE") and "T_RANGE_HOLO" in up:
                    return [[
                        "CREATE TABLE `brsk`.`t_range_holo` (`id` bigint, `biz_dt` string) "
                        "PARTITIONED BY RANGE (`biz_dt`) (PARTITION `p_max` VALUES LESS THAN (MAXVALUE)) "
                        "STORED AS HOLODESK"
                    ]]
                if up.startswith("DESCRIBE FORMATTED") and "T_NON_ACID_NEW" in up:
                    return [
                        ["# col_name", "data_type", "comment"],
                        ["id", "bigint", ""],
                        ["new_col", "string", ""],
                    ]
                if up.startswith("DESCRIBE FORMATTED") and "T_NON_ACID_BAK" in up:
                    return [
                        ["# col_name", "data_type", "comment"],
                        ["id", "bigint", ""],
                    ]
                if up.startswith("SHOW CREATE TABLE") and "T_NON_ACID_NEW" in up:
                    return [["CREATE TABLE `brsk`.`t_non_acid_new` (`id` bigint, `new_col` string) STORED AS ORC"]]
                if up.startswith("INSERT INTO TABLE") and "(`ID`)" in up and self.reject_col_list_once:
                    self.reject_col_list_once = False
                    raise RuntimeError("ParseException: Column list in INSERT is not supported for non-ACID table")
                if up.startswith("SELECT COUNT(1)"):
                    return [[42]]
                return []

        cli = _RangeAndNonAcidClient()
        sess = ManagedDbSession(cli, db_type="INCEPTOR", writable=True, supports_savepoint=False)

        r_range = adapter.restore_data_from_backup(sess, "brsk", "t_range_holo", "brsk", "t_range_holo_bak")
        self.assertEqual(r_range["restored_rows"], 42)
        range_ins = [x for x in r_range["executed_sqls"] if x.upper().startswith("INSERT INTO")]
        self.assertEqual(len(range_ins), 1)
        self.assertNotIn("PARTITION (", range_ins[0].upper())
        self.assertIn("SELECT `id`, `biz_dt` FROM `brsk`.`t_range_holo_bak`", range_ins[0])

        # 4) 非 ACID 表新增列显式列清单被拒时，自动降级为位置回插 + CAST(NULL AS string)
        r_non_acid = adapter.restore_data_from_backup(sess, "brsk", "t_non_acid_new", "brsk", "t_non_acid_bak")
        self.assertEqual(r_non_acid["restored_rows"], 42)
        self.assertTrue(
            any("SELECT `id`, CAST(NULL AS string) FROM `brsk`.`t_non_acid_bak`" in s for s in r_non_acid["executed_sqls"])
        )

    def test_holodesk_e2e_target_rejects_holodesk_tblproperties(self) -> None:
        """端到端模拟真实星环集群：目标库严格拒绝含 holodesk/shiva TBLPROPERTIES 的 CREATE TABLE，验证同步一次成功."""
        import contextlib
        import tempfile

        src_holo_ddl = """CREATE TABLE `brsk.t_holo_prod`(
  `acct_no` string COMMENT '账号',
  `bal` decimal(18,2) COMMENT '余额'
)
STORED AS HOLODESK
LOCATION 'hdfs://uat-ns/inceptor1/user/hive/warehouse/brsk.db/t_holo_prod'
TBLPROPERTIES (
  'holodesk.datablock.path'='/shiva/uat/t_holo_prod',
  'holodesk.shiva.table.name'='uat_brsk_t_holo_prod_001',
  'holodesk.replica'='1',
  'holodesk.storage.policy'='HOT',
  'transient_lastDdlTime'='1734300000'
)"""

        class _StrictHolodeskTargetClient(_FakeInceptorThriftClient):
            def execute_query(self, sql: str, max_rows: int = 0) -> List[List[Any]]:
                s_low = sql.lower()
                if s_low.strip().startswith("create ") and "tblproperties" in s_low and ("holodesk" in s_low or "shiva" in s_low):
                    raise RuntimeError("Execution Error: invalid holodesk TBLPROPERTIES in CREATE TABLE")
                return super().execute_query(sql, max_rows=max_rows)

        src_thrift = _FakeInceptorThriftClient(
            current_db="brsk",
            databases=["default", "brsk"],
            tables_by_db={
                "brsk": {
                    "t_holo_prod": {
                        "name": "t_holo_prod",
                        "columns": [("acct_no", "string"), ("bal", "decimal(18,2)")],
                        "part_columns": [],
                        "ddl": src_holo_ddl,
                        "inputformat": "io.transwarp.inceptor.holodesk.HolodeskInputFormat",
                        "acid": True,
                        "rows": 8,
                    }
                }
            },
        )
        tgt_thrift = _StrictHolodeskTargetClient(
            current_db="brsk",
            databases=["default", "brsk"],
            tables_by_db={"brsk": {}},
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmpdir)
            ctx = app.state.platform_ctx
            for cid, name, host in (("conn_src_h", "UAT-HOLO", "10.0.1.1"), ("conn_tgt_h", "PROD-HOLO", "10.0.1.2")):
                ctx.connection_hub._profiles[cid] = types.SimpleNamespace(
                    connection_id=cid,
                    name=name,
                    db_type="INCEPTOR",
                    host=host,
                    port=10000,
                    dbname="brsk",
                    default_schema="brsk",
                    sqlite_path="",
                    standard_format="AUTO",
                )
            clients = {"conn_src_h": src_thrift, "conn_tgt_h": tgt_thrift}

            @contextlib.contextmanager
            def _open_inc(cid: str, timeout_sec: int = 60):
                _ = timeout_sec
                yield clients[cid]

            ctx.connection_hub.readonly_session = _open_inc
            ctx.connection_hub.session = _open_inc

            from backend.tools.ddl_sync import DdlSyncTool

            tool = DdlSyncTool()
            plan = tool.plan(
                ctx,
                {
                    "mode": "direct_sync",
                    "source_connection_id": "conn_src_h",
                    "target_connection_id": "conn_tgt_h",
                    "selected_tables": ["brsk.t_holo_prod"],
                },
            )
            self.assertEqual(plan["summary"]["create_new"], 1)
            san_sql = plan["tables"][0]["sanitized_ddl"]
            self.assertIn("STORED AS HOLODESK", san_sql)
            self.assertNotIn("TBLPROPERTIES", san_sql.upper())

            res = tool.execute(
                ctx,
                {
                    "mode": "direct_sync",
                    "source_connection_id": "conn_src_h",
                    "target_connection_id": "conn_tgt_h",
                    "selected_tables": ["brsk.t_holo_prod"],
                    "confirm_restore": True,
                },
            )
            self.assertEqual(res["status"], "SUCCESS")
            self.assertEqual(res["summary"]["created_count"], 1)
            self.assertIn("t_holo_prod", tgt_thrift.tables["brsk"])

    def test_inceptor_sanitizer_hardening_acid_implicit_hyperdrive_external_partitions_and_cross_dialect(self) -> None:
        # 1) Verbose ORC AcidOutputFormat + SerDe -> clean STORED AS ORC + transactional=true
        acid_verbose = """
        CREATE TABLE `brsk.t_acid_fmt`(
          `id` bigint COMMENT '主键',
          `amt` decimal(18,2)
        )
        CLUSTERED BY (`id`) INTO 8 BUCKETS
        ROW FORMAT SERDE 'org.apache.hadoop.hive.ql.io.orc.OrcSerde'
        STORED AS INPUTFORMAT 'org.apache.hadoop.hive.ql.io.orc.OrcInputFormat'
        OUTPUTFORMAT 'io.transwarp.inceptor.AcidOutputFormat'
        LOCATION 'hdfs://uat/warehouse/brsk.db/t_acid_fmt'
        TBLPROPERTIES ('transactional'='true', 'numFiles'='4')
        """
        p_acid = sanitize_ddl_for_target(acid_verbose, target_dialect="INCEPTOR", source_schema="brsk", target_schema="prod")
        s_acid = p_acid.executable_stmts[0][1]
        self.assertIn("STORED AS ORC", s_acid)
        self.assertNotIn("AcidOutputFormat", s_acid)
        self.assertNotIn("OrcSerde", s_acid)
        self.assertIn("'transactional'='true'", s_acid)
        self.assertNotIn("numFiles", s_acid)

        # 2) Implicit ORC ACID (CREATE TRANSACTIONAL TABLE / transactional=true without explicit STORED AS ORC)
        implicit_acid = """
        CREATE TRANSACTIONAL TABLE `brsk`.`t_imp_acid` (`id` bigint)
        CLUSTERED BY (`id`) INTO 4 BUCKETS
        TBLPROPERTIES ('transactional'='true', 'transient_lastDdlTime'='12345')
        """
        p_imp = sanitize_ddl_for_target(implicit_acid, target_dialect="INCEPTOR", source_schema="brsk", target_schema="brsk")
        s_imp = p_imp.executable_stmts[0][1]
        self.assertNotIn("CREATE TRANSACTIONAL TABLE", s_imp.upper())
        self.assertIn("STORED AS ORC", s_imp)
        self.assertIn("'transactional'='true'", s_imp)
        self.assertNotIn("transient_lastDdlTime", s_imp)

        # 3) HYPERDRIVE / HYPERBASE keeps functional TBLPROPERTIES and strips volatile stats
        hd_ddl = """
        CREATE TABLE `brsk`.`t_hd` (`k` string, `v` string)
        STORED AS HYPERDRIVE
        TBLPROPERTIES (
          'hbase.columns.mapping'=':key,cf:v',
          'hyperdrive.table.name'='hd_t_hd',
          'numFiles'='9',
          'transient_lastDdlTime'='1734321111'
        )
        """
        s_hd = sanitize_ddl_for_target(hd_ddl, target_dialect="INCEPTOR", source_schema="brsk", target_schema="brsk").executable_stmts[0][1]
        self.assertIn("'hbase.columns.mapping'=':key,cf:v'", s_hd)
        self.assertIn("'hyperdrive.table.name'='hd_t_hd'", s_hd)
        self.assertNotIn("numFiles", s_hd)
        self.assertNotIn("transient_lastDdlTime", s_hd)

        # 4) CREATE EXTERNAL TABLE with stripped LOCATION drops EXTERNAL and logs transformation note
        ext_ddl = """
        CREATE EXTERNAL TABLE `brsk`.`t_ext` (`id` string)
        STORED AS PARQUET
        LOCATION 'hdfs://uat/external/t_ext'
        """
        p_ext = sanitize_ddl_for_target(ext_ddl, target_dialect="INCEPTOR", source_schema="brsk", target_schema="prod")
        s_ext = p_ext.executable_stmts[0][1]
        self.assertNotIn("EXTERNAL", s_ext.upper())
        self.assertNotIn("LOCATION", s_ext.upper())
        self.assertTrue(any("EXTERNAL" in t for t in p_ext.transformations))

        # 5) include_partitions=False strips SINGLE VALUE and SUBPARTITIONED BY; extract_ddl_column_names captures them
        sv_ddl = """
        CREATE TABLE `brsk`.`t_sv` (`id` bigint, `amt` decimal(18,2))
        PARTITIONED BY SINGLE VALUE (`biz_dt` string)
        SUBPARTITIONED BY (`region` string) PARTITIONS 4
        STORED AS HOLODESK
        """
        self.assertEqual(extract_ddl_column_names(sv_ddl), ["id", "amt", "biz_dt"])
        p_nopart = sanitize_ddl_for_target(
            sv_ddl, target_dialect="INCEPTOR", source_schema="brsk", target_schema="brsk", include_partitions=False
        )
        s_nopart = p_nopart.executable_stmts[0][1]
        self.assertNotIn("PARTITIONED BY", s_nopart.upper())
        self.assertNotIn("SUBPARTITIONED BY", s_nopart.upper())

        # 6) Inceptor -> PG / DWS cross-dialect sanitization
        inc_to_dws_ddl = """
        CREATE TABLE `brsk.t_hive_src` (
          `id` bigint COMMENT '主键ID',
          `flag` tinyint,
          `name` string COMMENT '客户名',
          `score` double,
          `raw_bin` binary,
          `is_vip` boolean,
          `created_at` timestamp
        )
        COMMENT '源星环表'
        PARTITIONED BY (`etl_dt` string COMMENT '分区日期')
        CLUSTERED BY (`id`) INTO 8 BUCKETS
        ROW FORMAT SERDE 'org.apache.hadoop.hive.ql.io.orc.OrcSerde'
        STORED AS ORC
        LOCATION 'hdfs://uat/brsk/t_hive_src'
        TBLPROPERTIES ('transactional'='true')
        """
        p_dws = sanitize_ddl_for_target(
            inc_to_dws_ddl,
            target_dialect="DWS",
            source_schema="brsk",
            target_schema="rdam",
            include_comments=True,
        )
        ct_dws = p_dws.executable_stmts[0][1]
        self.assertIn('CREATE TABLE "rdam"."t_hive_src"', ct_dws)
        self.assertIn('"id" bigint', ct_dws)
        self.assertIn('"flag" smallint', ct_dws)
        self.assertIn('"name" text', ct_dws)
        self.assertIn('"score" double precision', ct_dws)
        self.assertIn('"raw_bin" bytea', ct_dws)
        self.assertIn('"is_vip" boolean', ct_dws)
        self.assertIn('"created_at" timestamp', ct_dws)
        self.assertIn('"etl_dt" text', ct_dws)
        for forbidden in ("STORED AS", "TBLPROPERTIES", "CLUSTERED BY", "ROW FORMAT", "LOCATION", "`"):
            self.assertNotIn(forbidden, ct_dws)
        comment_sqls = [sql for kind, sql in p_dws.executable_stmts if kind == "COMMENT"]
        self.assertTrue(any('COMMENT ON TABLE "rdam"."t_hive_src" IS \'源星环表\'' in s for s in comment_sqls))
        self.assertTrue(any('COMMENT ON COLUMN "rdam"."t_hive_src"."id" IS \'主键ID\'' in s for s in comment_sqls))
        self.assertTrue(any('COMMENT ON COLUMN "rdam"."t_hive_src"."etl_dt" IS \'分区日期\'' in s for s in comment_sqls))

    def test_inceptor_timeout_decoupling_dead_socket_rollback_backtick_cleanup_and_plan_diff_warnings(self) -> None:
        from backend.tools.ddl_sync import DdlSyncTool, _resolve_ddl_timeout_sec

        # 1) Timeout decoupling: DWS preserves max(60, lock_timeout*6) & 60s RO; Inceptor defaults to 600s RW / 180s RO
        self.assertEqual(_resolve_ddl_timeout_sec("DWS", {"lock_timeout_sec": 5, "timeout_sec": 0}, writable=True), 60)
        self.assertEqual(_resolve_ddl_timeout_sec("DWS", {"lock_timeout_sec": 20, "timeout_sec": 0}, writable=True), 120)
        self.assertEqual(_resolve_ddl_timeout_sec("DWS", {"lock_timeout_sec": 5, "timeout_sec": 0}, writable=False), 60)
        self.assertEqual(_resolve_ddl_timeout_sec("INCEPTOR", {"lock_timeout_sec": 5, "timeout_sec": 0}, writable=True), 600)
        self.assertEqual(_resolve_ddl_timeout_sec("INCEPTOR", {"lock_timeout_sec": 5, "timeout_sec": 0}, writable=False), 180)
        self.assertEqual(_resolve_ddl_timeout_sec("INCEPTOR", {"lock_timeout_sec": 5, "timeout_sec": 420}, writable=True), 420)

        # 2) Dead Thrift socket during restore_data_from_backup triggers fresh-session compensation rollback + explicit audit item
        src_ddl = """CREATE TABLE `brsk`.`t_rb_sock`(
  `id` bigint,
  `amt` decimal(18,2)
)
PARTITIONED BY (`etl_dt` string)
STORED AS HOLODESK"""
        tgt_old_ddl = """CREATE TABLE `brsk`.`t_rb_sock`(
  `id` string,
  `amt` string,
  `etl_dt` string
)
STORED AS ORC
TBLPROPERTIES ('transactional'='true')"""

        class _SocketDropTargetClient(_FakeInceptorThriftClient):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                self.session_open_count = 0
                self.opened_timeouts: List[int] = []
                self.broken_once = False
                self.fail_on_broken_instance = False

            def make_handle(self, timeout_sec: int) -> Any:
                self.session_open_count += 1
                self.opened_timeouts.append(timeout_sec)
                parent = self
                state = {"dead": False}

                class _Handle:
                    def execute_query(self, sql: str, max_rows: int = 0) -> List[List[Any]]:
                        if state["dead"]:
                            raise BrokenPipeError("Thrift socket already closed")
                        if sql.strip().upper().startswith("INSERT INTO") and not parent.broken_once:
                            parent.broken_once = True
                            state["dead"] = True
                            raise TimeoutError("Thrift socket read timed out during restore")
                        return parent.execute_query(sql, max_rows=max_rows)

                    def close(self) -> None:
                        return None

                return _Handle()

        src_thrift = _FakeInceptorThriftClient(
            current_db="brsk",
            databases=["default", "brsk"],
            tables_by_db={
                "brsk": {
                    "t_rb_sock": {
                        "name": "t_rb_sock",
                        "columns": [("id", "bigint"), ("amt", "decimal(18,2)")],
                        "part_columns": [("etl_dt", "string")],
                        "ddl": src_ddl,
                        "inputformat": "io.transwarp.inceptor.holodesk.HolodeskInputFormat",
                        "acid": True,
                        "rows": 3,
                    }
                }
            },
        )
        tgt_mgr = _SocketDropTargetClient(
            current_db="brsk",
            databases=["default", "brsk"],
            tables_by_db={
                "brsk": {
                    "t_rb_sock": {
                        "name": "t_rb_sock",
                        "columns": [("id", "string"), ("amt", "string"), ("etl_dt", "string")],
                        "part_columns": [],
                        "ddl": tgt_old_ddl,
                        "acid": True,
                        "rows": 7,
                    },
                    "t_rb_sock_bak_20261208_180000": {
                        "name": "t_rb_sock_bak_20261208_180000",
                        "columns": [("id", "string")],
                        "part_columns": [],
                        "ddl": "CREATE TABLE `brsk`.`t_rb_sock_bak_20261208_180000` (`id` string) STORED AS ORC",
                        "acid": False,
                        "rows": 1,
                    },
                }
            },
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmpdir)
            ctx = app.state.platform_ctx
            for cid, name, host in (("conn_inc_s", "UAT-INC", "10.0.2.1"), ("conn_inc_t", "PROD-INC", "10.0.2.2")):
                ctx.connection_hub._profiles[cid] = types.SimpleNamespace(
                    connection_id=cid,
                    name=name,
                    db_type="INCEPTOR",
                    host=host,
                    port=10000,
                    dbname="brsk",
                    default_schema="brsk",
                    sqlite_path="",
                    standard_format="AUTO",
                )

            @contextlib.contextmanager
            def _open_ro(cid: str, timeout_sec: int = 60):
                if cid == "conn_inc_s":
                    yield src_thrift
                else:
                    yield tgt_mgr.make_handle(timeout_sec)

            @contextlib.contextmanager
            def _open_rw(cid: str, timeout_sec: int = 60):
                if cid == "conn_inc_s":
                    yield src_thrift
                else:
                    yield tgt_mgr.make_handle(timeout_sec)

            ctx.connection_hub.readonly_session = _open_ro
            ctx.connection_hub.session = _open_rw

            tool = DdlSyncTool()

            # Step 2 Plan diff warnings: type change (CAST silent-NULL), storage engine change, partition key change
            plan_res = tool.plan(
                ctx,
                {
                    "mode": "direct_sync",
                    "source_connection_id": "conn_inc_s",
                    "target_connection_id": "conn_inc_t",
                    "selected_tables": ["brsk.t_rb_sock"],
                },
            )
            self.assertEqual(plan_res["summary"]["backup_rebuild"], 1)
            warns = plan_res["tables"][0]["warnings"]
            self.assertTrue(any("静默置为 NULL" in w for w in warns), msg=f"Missing CAST NULL warning: {warns}")
            self.assertTrue(any("存储引擎" in w for w in warns), msg=f"Missing storage engine warning: {warns}")
            self.assertTrue(any("分区键发生变更" in w for w in warns), msg=f"Missing partition key warning: {warns}")
            # RO timeout for Inceptor should be 180s
            self.assertIn(180, tgt_mgr.opened_timeouts)

            # Execute triggers socket timeout on INSERT -> reconnects fresh session -> DROP + RENAME succeeds!
            exec_res = tool.execute(
                ctx,
                {
                    "mode": "direct_sync",
                    "source_connection_id": "conn_inc_s",
                    "target_connection_id": "conn_inc_t",
                    "selected_tables": ["brsk.t_rb_sock"],
                    "confirm_restore": True,
                    "options": {"on_restore_error": "rollback"},
                },
            )
            self.assertEqual(exec_res["status"], "FAILED")
            self.assertIn("已自动还原原表", exec_res["tables"][0]["message"])
            self.assertIn(600, tgt_mgr.opened_timeouts)
            # Original table restored intact with 7 rows
            self.assertIn("t_rb_sock", tgt_mgr.tables["brsk"])
            self.assertEqual(tgt_mgr.tables["brsk"]["t_rb_sock"]["rows"], 7)

            # Audit must record explicit COMPENSATION_ROLLBACK item with SUCCESS
            from backend.audit import AuditService

            detail = AuditService(ctx.store).get_run_detail(exec_res["run_id"], include_items=True)
            rb_items = [it for it in detail["items"] if it["phase"] == "COMPENSATION_ROLLBACK"]
            self.assertEqual(len(rb_items), 1)
            self.assertEqual(rb_items[0]["action_type"], "ROLLBACK_RENAME_BACKUP")
            self.assertEqual(rb_items[0]["status"], "SUCCESS")
            self.assertIn("重连新会话", rb_items[0]["error_message"])

            # 3) cleanup_backups strips backticks cleanly
            clean_res = tool.cleanup_backups(
                ctx,
                {
                    "connection_id": "conn_inc_t",
                    "backup_tables": ["`brsk`.`t_rb_sock_bak_20261208_180000`"],
                    "confirm_drop": True,
                },
            )
            self.assertEqual(clean_res["status"], "SUCCESS")
            self.assertEqual(clean_res["summary"]["dropped_count"], 1)
            self.assertNotIn("t_rb_sock_bak_20261208_180000", tgt_mgr.tables["brsk"])

    def test_dws_ddl_with_backtick_in_comment_or_literal_never_misrouted_as_inceptor(self) -> None:
        """DWS 防回归：-- 注释、/* 注释 */、字符串 DEFAULT 与美元引号中的反引号绝不可误触发 Inceptor 跨方言分支."""
        dws_ddl = """
        -- 备注含反引号 `not_hive` 不应误判
        CREATE TABLE rdam.fact_dws_bt (
            /* 块注释里的 `id` 也不应误判 */
            id bigint NOT NULL,
            tag varchar2(32) DEFAULT '`ok`',
            expr_txt text DEFAULT $$raw `backtick` literal$$,
            biz_dt date NOT NULL
        )
        WITH (orientation=column, compression=low)
        DISTRIBUTE BY HASH (id)
        PARTITION BY RANGE (biz_dt) (
            PARTITION p_202601 VALUES LESS THAN (TO_DATE('2026-02-01', 'YYYY-MM-DD')),
            PARTITION p_max VALUES LESS THAN (MAXVALUE)
        );
        """
        plan = sanitize_ddl_for_target(
            dws_ddl,
            target_dialect="DWS",
            source_schema="rdam",
            target_schema="rdam",
        )
        self.assertEqual(len(plan.executable_stmts), 1)
        ct_sql = plan.executable_stmts[0][1]
        self.assertIn("WITH (orientation=column, compression=low)", ct_sql)
        self.assertIn("DISTRIBUTE BY HASH (id)", ct_sql)
        self.assertIn("PARTITION BY RANGE (biz_dt)", ct_sql)
        self.assertIn("DEFAULT '`ok`'", ct_sql)
        self.assertFalse(any("Inceptor→DWS" in t for t in plan.transformations))

    def test_inceptor_cancel_mid_restore_runs_compensation_rollback_on_fresh_non_cancelled_session(self) -> None:
        """用户取消 Inceptor 回插时，补偿回滚必须使用独立未取消会话完成 DROP + RENAME，绝不将生产表滞留为 _bak_."""
        from backend.audit import AuditService
        from backend.run_lifecycle import ACTIVE_RUN_REGISTRY
        from backend.tools.ddl_sync import DdlSyncTool

        src_ddl = "CREATE TABLE `brsk`.`t_cancel_rb` (`id` bigint, `name` string) STORED AS ORC TBLPROPERTIES ('transactional'='true')"
        tgt_ddl = "CREATE TABLE `brsk`.`t_cancel_rb` (`id` bigint, `name` string) STORED AS ORC TBLPROPERTIES ('transactional'='true')"

        src_thrift = _FakeInceptorThriftClient(
            current_db="brsk",
            databases=["default", "brsk"],
            tables_by_db={
                "brsk": {
                    "t_cancel_rb": {
                        "name": "t_cancel_rb",
                        "columns": [("id", "bigint"), ("name", "string")],
                        "part_columns": [],
                        "ddl": src_ddl,
                        "acid": True,
                        "rows": 3,
                    }
                }
            },
        )
        tgt_store = _FakeInceptorThriftClient(
            current_db="brsk",
            databases=["default", "brsk"],
            tables_by_db={
                "brsk": {
                    "t_cancel_rb": {
                        "name": "t_cancel_rb",
                        "columns": [("id", "bigint"), ("name", "string")],
                        "part_columns": [],
                        "ddl": tgt_ddl,
                        "acid": True,
                        "rows": 9,
                    }
                }
            },
        )

        cancelled_box = {"triggered": False}
        rb_cancel_states: List[bool] = []
        opened_timeouts: List[int] = []

        class _CancelAwareThriftHandle:
            def __init__(self, timeout_sec: int) -> None:
                self._timeout_sec = timeout_sec

            def execute_statement(
                self,
                sql: str,
                *,
                timeout_sec: Optional[int] = None,
                cancel_event: Any = None,
                progress_cb: Any = None,
            ) -> None:
                _ = (timeout_sec, progress_cb)
                up = sql.strip().upper()
                if up.startswith("INSERT INTO") and not cancelled_box["triggered"]:
                    cancelled_box["triggered"] = True
                    # 模拟用户在回插中途触发中止：置位 run_handle.cancel_event 并抛出 InterruptedError
                    for snap in ACTIVE_RUN_REGISTRY.snapshot():
                        ACTIVE_RUN_REGISTRY.request_cancel(snap["run_id"], reason="用户取消测试", interrupt_sessions=False)
                    raise InterruptedError("user cancelled mid-restore")
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("cancel_event already set on rollback session!")
                if up.startswith(("DROP TABLE", "ALTER TABLE")):
                    rb_cancel_states.append(bool(cancel_event is not None and cancel_event.is_set()))
                tgt_store.execute_query(sql, max_rows=0)

            def execute_query(
                self,
                sql: str,
                max_rows: Optional[int] = 5000,
                *,
                timeout_sec: Optional[int] = None,
                cancel_event: Any = None,
                progress_cb: Any = None,
            ) -> List[List[Any]]:
                _ = (timeout_sec, progress_cb)
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("cancel_event already set!")
                return tgt_store.execute_query(sql, max_rows=max_rows)

            def close(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as tmpdir:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmpdir)
            ctx = app.state.platform_ctx
            for cid, name, host in (("conn_c_src", "UAT-C", "10.0.3.1"), ("conn_c_tgt", "PROD-C", "10.0.3.2")):
                ctx.connection_hub._profiles[cid] = types.SimpleNamespace(
                    connection_id=cid,
                    name=name,
                    db_type="INCEPTOR",
                    host=host,
                    port=10000,
                    dbname="brsk",
                    default_schema="brsk",
                    sqlite_path="",
                    standard_format="AUTO",
                )

            @contextlib.contextmanager
            def _open_sess(cid: str, timeout_sec: int = 60, **_kw: Any):
                if cid == "conn_c_src":
                    yield src_thrift
                else:
                    opened_timeouts.append(int(timeout_sec))
                    yield _CancelAwareThriftHandle(int(timeout_sec))

            ctx.connection_hub.readonly_session = _open_sess
            ctx.connection_hub.session = _open_sess

            tool = DdlSyncTool()
            res = tool.execute(
                ctx,
                {
                    "mode": "direct_sync",
                    "source_connection_id": "conn_c_src",
                    "target_connection_id": "conn_c_tgt",
                    "selected_tables": ["brsk.t_cancel_rb"],
                    "confirm_restore": True,
                    "options": {"on_restore_error": "rollback"},
                },
                cancel_check=lambda: cancelled_box["triggered"],
            )
            self.assertEqual(res["status"], "CANCELLED")
            # 生产原表必须已通过独立非取消会话完整还原，绝不滞留为 _bak_
            self.assertIn("t_cancel_rb", tgt_store.tables["brsk"])
            self.assertEqual(tgt_store.tables["brsk"]["t_cancel_rb"]["rows"], 9)
            self.assertFalse(any("_bak_" in t for t in tgt_store.tables["brsk"]))
            # 补偿回滚会话超时应有界（<=120s）且 cancel_event 未置位
            self.assertTrue(any(t <= 120 for t in opened_timeouts), msg=f"opened_timeouts={opened_timeouts}")
            self.assertTrue(rb_cancel_states and all(st is False for st in rb_cancel_states))

            detail = AuditService(ctx.store).get_run_detail(res["run_id"], include_items=True)
            rb_items = [it for it in detail["items"] if it["phase"] == "COMPENSATION_ROLLBACK"]
            self.assertEqual(len(rb_items), 1)
            self.assertEqual(rb_items[0]["action_type"], "ROLLBACK_RENAME_BACKUP")
            self.assertEqual(rb_items[0]["status"], "SUCCESS")


if __name__ == "__main__":
    unittest.main()
