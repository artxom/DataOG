"""Data.O.G v5.0.0 独立应用「数据比对」(comparator) 全栈自动化测试套件.

覆盖：
1. 比对链路 (cmp_links) 跨库/同库 CRUD、旧工作区无损迁移与 `.dataog.db` 导出导入；
2. 无数据标准直连映射、智能自动配对 (同名/去前缀/同注释) 与 N:1 多源表跨方言容量诊断；
3. 分层异构白名单归一化引擎（空串↔NULL、去尾空格、数值尾零/容差、日期对齐、布尔等价、自定义空符）与统一条件列名翻译；
4. 全量数据一致性核对（有主键流式临时索引、无主键多重集、仅聚合快检、共享参数、Excel 5-Sheet 与离线 HTML 回执）；
5. 超大表跨方言确定性主键区间分桶聚合定位与差异桶精准下钻 + 物理只读防注入硬拦截；
6. 阶段一 Excel 预览/导入 (N:1 + 主键) 与阶段二存储过程静态预解析 + AI 多轮穿透追问闭环；
7. Node.js 真实 ES Module 前端验证（StandardView 3 步拆分 + ComparatorView 独立四步流 + 零 XSS + CSS 变量守卫）。
"""

from __future__ import annotations

import datetime
import decimal
import io
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

import openpyxl

from core.app_kernel import create_app, resolve_static_dir
from tests.test_modules_and_api import TestClient
from core.platform.context import PlatformContext
from core.platform.readonly_guard import ReadOnlyViolationError
from modules.cross_comparator.lineage_service import (
    LineageAnalyzerService,
    analyze_procedure_static,
)
from modules.cross_comparator.reconcile_engine import DataReconcileEngine
from modules.cross_comparator.reconcile_export import (
    build_reconcile_receipt_html_bytes,
    build_reconcile_receipt_xlsx_bytes,
)
from modules.cross_comparator.service import CrossComparatorService
from modules.cross_comparator.whitelist import (
    WhitelistConfig,
    extract_filter_params,
    get_whitelist_preset,
    render_filter_sql,
    translate_unified_filter,
    values_equal,
)


def _make_sqlite_db(path: str, ddl_and_dml: str) -> str:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(ddl_and_dml)
        conn.commit()
    finally:
        conn.close()
    return path


class TestComparatorV5(unittest.TestCase):
    """Data.O.G v5.0.0 数据比对全链路验证."""

    def test_links_lifecycle_same_db_cross_db_and_workspace_export(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dataog_v5_links_") as td:
            app = create_app(db_path=os.path.join(td, "state.db"))
            client = TestClient(app)

            src_db = _make_sqlite_db(os.path.join(td, "src.db"), "CREATE TABLE ods_cust (id INTEGER PRIMARY KEY, nm TEXT);")
            tgt_db = _make_sqlite_db(os.path.join(td, "tgt.db"), "CREATE TABLE dwd_cust (id INTEGER PRIMARY KEY, nm VARCHAR(64));")

            r_c1 = client.post("/api/platform/connections", json={"name": "源库A", "db_type": "SQLITE", "sqlite_path": src_db}).json()
            r_c2 = client.post("/api/platform/connections", json={"name": "目标库B", "db_type": "SQLITE", "sqlite_path": tgt_db}).json()
            c1 = r_c1["connection"]["connection_id"]
            c2 = r_c2["connection"]["connection_id"]

            # 创建跨库链路与同库链路
            lk_cross = client.post(
                "/api/modules/cross_comparator/links",
                json={
                    "name": "源库A → 目标库B",
                    "link_mode": "cross_db",
                    "source_connection_id": c1,
                    "target_connection_id": c2,
                    "default_source_schema": "main",
                    "default_target_schema": "main",
                },
            ).json()
            self.assertTrue(lk_cross["ok"])
            cross_id = lk_cross["link"]["link_id"]

            lk_same = client.post(
                "/api/modules/cross_comparator/links",
                json={
                    "name": "源库A 同库上下游",
                    "link_mode": "same_db",
                    "source_connection_id": c1,
                    "default_source_schema": "main",
                    "default_target_schema": "main",
                },
            ).json()
            self.assertTrue(lk_same["ok"])
            self.assertEqual(lk_same["link"]["source_connection_id"], c1)
            self.assertEqual(lk_same["link"]["target_connection_id"], c1)
            self.assertEqual(lk_same["link"]["link_mode"], "same_db")
            same_id = lk_same["link"]["link_id"]

            # 批量建表对并挂到 cross_id
            r_batch = client.post(
                f"/api/modules/cross_comparator/links/{cross_id}/pairs/batch",
                json={"pairs": [{"source_schema": "main", "source_table": "ods_cust", "target_schema": "main", "target_table": "dwd_cust"}]},
            ).json()
            self.assertTrue(r_batch["ok"])
            self.assertEqual(r_batch["created_count"], 1)

            # 导出工作区 .dataog.db 并确认 cmp_links 完整随工作区导出且零密钥
            exp_resp = client.get("/api/platform/workspaces/export")
            self.assertEqual(exp_resp.status_code, 200)
            exp_path = os.path.join(td, "exported.dataog.db")
            with open(exp_path, "wb") as fh:
                fh.write(exp_resp.content)
            econn = sqlite3.connect(exp_path)
            try:
                link_names = {r[0] for r in econn.execute("SELECT name FROM cmp_links").fetchall()}
                self.assertIn("源库A → 目标库B", link_names)
                self.assertIn("源库A 同库上下游", link_names)
            finally:
                econn.close()

            # 删除 same_id 链路，确认剩余链路保留
            del_r = client.delete(f"/api/modules/cross_comparator/links/{same_id}").json()
            self.assertTrue(del_r["ok"])
            self.assertTrue(any(l["link_id"] == cross_id for l in del_r["links"]))

    def test_direct_mapping_without_standards_smart_auto_pair_and_n_to_1_multi_source(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dataog_v5_map_") as td:
            ctx = PlatformContext(os.path.join(td, "state.db"))
            try:
                db_path = _make_sqlite_db(
                    os.path.join(td, "dwh.db"),
                    """
                    CREATE TABLE ods_cust_base (
                        cust_no VARCHAR(32) PRIMARY KEY,
                        ods_cust_name VARCHAR(120),
                        open_dt VARCHAR(20)
                    );
                    CREATE TABLE ods_cust_ext (
                        cust_no VARCHAR(32) PRIMARY KEY,
                        risk_desc VARCHAR(200)
                    );
                    CREATE TABLE dwd_cust_wide (
                        cust_no VARCHAR(32) PRIMARY KEY,
                        cust_name VARCHAR(64),
                        open_date VARCHAR(20),
                        risk_desc VARCHAR(50)
                    );
                    """,
                )
                prof = ctx.connection_hub.save_profile({"name": "同库DWH", "db_type": "SQLITE", "sqlite_path": db_path})
                svc = CrossComparatorService(ctx)
                lk = svc.create_link(
                    {
                        "name": "同库 ODS→DWD",
                        "link_mode": "same_db",
                        "source_connection_id": prof.connection_id,
                    }
                )

                # 1. 无数据标准，验证智能自动配对（精确同名 + 去前缀模糊同名 + 同中文注释）
                matched = svc.smart_auto_pair_columns(
                    [
                        {"column_name": "cust_no", "column_comment": "客户号", "is_key": True},
                        {"column_name": "ods_cust_name", "column_comment": "客户名称"},
                        {"column_name": "open_dt", "column_comment": "开户日期"},
                    ],
                    [
                        {"column_name": "cust_no", "column_comment": "客户编号"},
                        {"column_name": "cust_name", "column_comment": "名称"},
                        {"column_name": "open_date", "column_comment": "开户日期"},
                    ],
                )
                pair_dict = {m["source_col"]: (m["target_col"], m["lineage_source"]) for m in matched}
                self.assertEqual(pair_dict["cust_no"][0], "cust_no")
                self.assertEqual(pair_dict["ods_cust_name"], ("cust_name", "auto_name"))
                self.assertEqual(pair_dict["open_dt"], ("open_date", "auto_comment"))

                # 2. 保存 N:1 多源表映射（ods_cust_base + ods_cust_ext -> dwd_cust_wide），零数据标准
                save_res = svc.save_pairings(
                    std_table_key="dwd_cust_wide",
                    source_schema="main",
                    source_table="ods_cust_base",
                    target_schema="main",
                    target_table="dwd_cust_wide",
                    link_id=lk["link_id"],
                    sync_to_field_bindings=False,
                    pairings=[
                        {"source_col": "cust_no", "target_col": "cust_no", "is_key": True, "lineage_source": "manual"},
                        {"source_col": "ods_cust_name", "target_col": "cust_name", "lineage_source": "manual"},
                        {
                            "source_col": "risk_desc",
                            "target_col": "risk_desc",
                            "source_schema_override": "main",
                            "source_table_override": "ods_cust_ext",
                            "transform_expr": "LEFT JOIN ods_cust_ext",
                            "lineage_source": "excel",
                        },
                    ],
                )
                comp = save_res["active_comparison"]
                self.assertEqual(comp["bookmark_summary"]["extra_source_tables"], 1)
                rows_by_tgt = {r["target_col"]["column_name"]: r for r in comp["dual_rows"] if r.get("target_col")}
                # 验证多源表字段 risk_desc 也正确拉取了 ods_cust_ext 的 VARCHAR(200) 并检出 200 -> 50 容量不足！
                self.assertEqual(rows_by_tgt["risk_desc"]["source_table_override"], "ods_cust_ext")
                self.assertEqual(rows_by_tgt["risk_desc"]["source_col"]["data_type"].upper(), "VARCHAR(200)")
                self.assertEqual(rows_by_tgt["risk_desc"]["cross_compat"]["capacity_status"], "INSUFFICIENT")
                self.assertEqual(rows_by_tgt["cust_name"]["cross_compat"]["capacity_status"], "INSUFFICIENT")
            finally:
                ctx.close()

    def test_whitelist_normalizer_and_unified_filter_translation(self) -> None:
        cfg = get_whitelist_preset("default_heterogeneous")
        # 空串 ↔ NULL
        self.assertEqual(values_equal("", None, config=cfg), (True, "empty_vs_null"))
        self.assertEqual(values_equal("   ", None, config=cfg), (True, "empty_vs_null"))
        # 去尾空格
        self.assertEqual(values_equal("Alice   ", "Alice", config=cfg), (True, "trim_whitespace"))
        # 数值尾零与科学计数法
        self.assertEqual(values_equal(decimal.Decimal("100.00"), 100, config=cfg), (True, "numeric_scale"))
        self.assertEqual(values_equal("1E+2", "100.0", config=cfg), (True, "numeric_scale"))
        # 日期时间戳对齐
        self.assertEqual(
            values_equal(datetime.datetime(2026, 12, 9, 0, 0, 0), datetime.date(2026, 12, 9), config=cfg),
            (True, "datetime_format"),
        )
        self.assertEqual(values_equal("20261209", "2026-12-09 00:00:00", config=cfg), (True, "datetime_format"))

        # 严格模式全部判差异
        strict = get_whitelist_preset("strict_exact")
        self.assertEqual(values_equal("", None, config=strict)[0], False)
        self.assertEqual(values_equal("Alice  ", "Alice", config=strict)[0], False)

        # 布尔与自定义空值符号与浮点容差
        custom_cfg = WhitelistConfig(
            boolean_equiv=True,
            float_tolerance=0.001,
            custom_null_tokens=["\\N"],
            case_insensitive=True,
        )
        self.assertEqual(values_equal(1, "Y", config=custom_cfg), (True, "boolean_equiv"))
        self.assertEqual(values_equal("\\N", None, config=custom_cfg), (True, "custom_null_token"))
        self.assertEqual(values_equal("10.0004", "10.0000", config=custom_cfg), (True, "float_tolerance"))
        self.assertEqual(values_equal("AbC", "abc", config=custom_cfg), (True, "case_insensitive"))

        # 参数提取、防注入校验与统一 WHERE 列名翻译（跳过字符串字面量）
        self.assertEqual(extract_filter_params(["etl_dt = '${biz_date}' AND org = '${org_id}'"]), ["biz_date", "org_id"])
        rendered = render_filter_sql("WHERE src_dt = '${biz_date}' AND tag = 'src_dt'", {"biz_date": "2026-12-09"})
        self.assertEqual(rendered, "src_dt = '2026-12-09' AND tag = 'src_dt'")
        translated = translate_unified_filter(rendered, {"src_dt": "tgt_dt"})
        self.assertEqual(translated, "tgt_dt = '2026-12-09' AND tag = 'src_dt'")
        with self.assertRaises(ValueError):
            render_filter_sql("dt = '${d}'", {"d": "2026'; DROP TABLE x;--"})

    def test_full_reconcile_streaming_keyed_keyless_whitelist_and_exports(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dataog_v5_rec_") as td:
            ctx = PlatformContext(os.path.join(td, "state.db"))
            try:
                src_db = _make_sqlite_db(
                    os.path.join(td, "src_a.db"),
                    """
                    CREATE TABLE t_src (
                        cust_no TEXT PRIMARY KEY,
                        cust_nm TEXT,
                        remark TEXT,
                        bal NUMERIC,
                        open_dt TEXT,
                        src_dt TEXT
                    );
                    INSERT INTO t_src VALUES
                        ('C001', 'Alice   ', '', 100.00, '2026-12-09 00:00:00', '2026-12-09'),
                        ('C002', 'Bob', 'ok', 250.50, '2026-12-09', '2026-12-09'),
                        ('C003', 'Carol', 'only_src', 99.00, '2026-12-09', '2026-12-09'),
                        ('C099', 'OtherDay', '', 10.0, '2026-12-08', '2026-12-08');
                    """,
                )
                tgt_db = _make_sqlite_db(
                    os.path.join(td, "tgt_b.db"),
                    """
                    CREATE TABLE t_tgt (
                        cust_id TEXT PRIMARY KEY,
                        cust_name TEXT,
                        memo TEXT,
                        balance NUMERIC,
                        open_date TEXT,
                        tgt_dt TEXT
                    );
                    INSERT INTO t_tgt VALUES
                        ('C001', 'Alice', NULL, 100, '2026-12-09', '2026-12-09'),
                        ('C002', 'Bob', 'CHANGED', 250.5, '2026-12-09', '2026-12-09'),
                        ('C004', 'Dave', 'only_tgt', 88, '2026-12-09', '2026-12-09'),
                        ('C099', 'OtherDay', NULL, 10, '2026-12-08', '2026-12-08');
                    """,
                )
                p_src = ctx.connection_hub.save_profile({"name": "源库Oracle模拟", "db_type": "SQLITE", "sqlite_path": src_db})
                p_tgt = ctx.connection_hub.save_profile({"name": "目标DWS模拟", "db_type": "SQLITE", "sqlite_path": tgt_db})

                svc = CrossComparatorService(ctx)
                lk = svc.create_link(
                    {
                        "name": "异构装卸核对",
                        "link_mode": "cross_db",
                        "source_connection_id": p_src.connection_id,
                        "target_connection_id": p_tgt.connection_id,
                    }
                )
                svc.save_pairings(
                    std_table_key="t_tgt",
                    source_schema="main",
                    source_table="t_src",
                    target_schema="main",
                    target_table="t_tgt",
                    link_id=lk["link_id"],
                    sync_to_field_bindings=False,
                    pairings=[
                        {"source_col": "cust_no", "target_col": "cust_id", "is_key": True},
                        {"source_col": "cust_nm", "target_col": "cust_name"},
                        {"source_col": "remark", "target_col": "memo"},
                        {"source_col": "bal", "target_col": "balance"},
                        {"source_col": "open_dt", "target_col": "open_date"},
                        {"source_col": "src_dt", "target_col": "tgt_dt"},
                    ],
                )

                engine = DataReconcileEngine(ctx, svc)
                # 1. 带白名单 + 共享参数 + 统一条件自动列名翻译 (src_dt -> tgt_dt)
                res_wl = engine.start_run(
                    {
                        "link_id": lk["link_id"],
                        "table_keys": ["t_tgt"],
                        "filter_sql": "src_dt = '${biz_date}'",
                        "params": {"biz_date": "2026-12-09"},
                        "whitelist": get_whitelist_preset("default_heterogeneous").to_dict(),
                    },
                    sync=True,
                )
                run = res_wl["run"]
                self.assertEqual(run["status"], "diff")
                self.assertTrue(len(run["sha256_digest"]) == 64)
                it = run["items"][0]
                self.assertEqual(it["row_count_source"], 3)
                self.assertEqual(it["row_count_target"], 3)
                # C001 经白名单全部豁免一致！C002 值差异 (remark/memo)，C003 仅源，C004 仅目
                self.assertEqual(it["matched_rows"], 1)
                self.assertEqual(it["value_diff_rows"], 1)
                self.assertEqual(it["only_in_source_count"], 1)
                self.assertEqual(it["only_in_target_count"], 1)
                self.assertGreaterEqual(it["exempt_cell_count"], 3)
                self.assertGreaterEqual(it["exempt_by_rule"].get("empty_vs_null", 0), 1)
                self.assertGreaterEqual(it["exempt_by_rule"].get("trim_whitespace", 0), 1)
                self.assertGreaterEqual(it["exempt_by_rule"].get("datetime_format", 0), 1)

                # 2. 导出 Excel 5-Sheet 与离线 HTML 回执
                xlsx_bytes = build_reconcile_receipt_xlsx_bytes(run)
                wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes))
                self.assertEqual(wb.sheetnames, ["回执总览", "表级汇总", "列级指纹", "差异明细", "SQL存证"])
                html_bytes = build_reconcile_receipt_html_bytes(run)
                html_str = html_bytes.decode("utf-8")
                self.assertIn(run["batch_code"], html_str)
                self.assertIn(run["sha256_digest"], html_str)
                self.assertIn("CHANGED", html_str)

                # 3. 严格模式：C001 也应报字段值差异
                res_strict = engine.start_run(
                    {
                        "link_id": lk["link_id"],
                        "table_keys": ["t_tgt"],
                        "filter_sql": "src_dt = '${biz_date}'",
                        "params": {"biz_date": "2026-12-09"},
                        "whitelist": get_whitelist_preset("strict_exact").to_dict(),
                    },
                    sync=True,
                )
                it_s = res_strict["run"]["items"][0]
                self.assertEqual(it_s["matched_rows"], 0)
                self.assertEqual(it_s["value_diff_rows"], 2)

                # 4. 无主键多重集模式验证
                res_keyless = engine.start_run(
                    {
                        "link_id": lk["link_id"],
                        "table_keys": ["t_tgt"],
                        "key_columns": [],
                        "key_columns_by_table": {"t_tgt": []},
                        "filter_sql": "src_dt = '2026-12-08'",
                        "whitelist": get_whitelist_preset("default_heterogeneous").to_dict(),
                    },
                    sync=True,
                )
                # 2026-12-08 仅 C099 一行，经空串↔NULL 豁免后 100% 一致
                self.assertEqual(res_keyless["run"]["status"], "matched")
                self.assertEqual(res_keyless["run"]["items"][0]["matched_rows"], 1)
            finally:
                ctx.close()

    def test_bucketed_range_reconcile_and_readonly_sql_guard(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dataog_v5_bkt_") as td:
            ctx = PlatformContext(os.path.join(td, "state.db"))
            try:
                src_path = os.path.join(td, "big_a.db")
                tgt_path = os.path.join(td, "big_b.db")
                for pth, mutate in ((src_path, False), (tgt_path, True)):
                    c = sqlite3.connect(pth)
                    c.execute("CREATE TABLE t_big (id INTEGER PRIMARY KEY, amt REAL, note TEXT)")
                    rows = [(i, float(i * 10), f"row_{i}") for i in range(1, 201)]
                    if mutate:
                        # 注入 2 处精确差异（分别位于不同区间桶）：id=17 金额改动，删除 id=165
                        rows = [(i, (a + 5.0 if i == 17 else a), n) for (i, a, n) in rows if i != 165]
                    c.executemany("INSERT INTO t_big VALUES (?, ?, ?)", rows)
                    c.commit()
                    c.close()

                p_a = ctx.connection_hub.save_profile({"name": "BigA", "db_type": "SQLITE", "sqlite_path": src_path})
                p_b = ctx.connection_hub.save_profile({"name": "BigB", "db_type": "SQLITE", "sqlite_path": tgt_path})
                svc = CrossComparatorService(ctx)
                lk = svc.create_link({"name": "大表分桶", "source_connection_id": p_a.connection_id, "target_connection_id": p_b.connection_id})
                svc.save_pairings(
                    std_table_key="t_big",
                    source_schema="main",
                    source_table="t_big",
                    target_schema="main",
                    target_table="t_big",
                    link_id=lk["link_id"],
                    sync_to_field_bindings=False,
                    pairings=[
                        {"source_col": "id", "target_col": "id", "is_key": True},
                        {"source_col": "amt", "target_col": "amt"},
                        {"source_col": "note", "target_col": "note"},
                    ],
                )
                engine = DataReconcileEngine(ctx, svc)
                res = engine.start_run(
                    {
                        "link_id": lk["link_id"],
                        "table_keys": ["t_big"],
                        "engine_mode": "auto",
                        "streaming_threshold": 100,
                        "bucket_count": 10,
                    },
                    sync=True,
                )
                it = res["run"]["items"][0]
                self.assertEqual(it["engine_used"], "bucketed_range_drilldown")
                self.assertEqual(it["matched_rows"], 198)
                self.assertEqual(it["value_diff_rows"], 1)
                self.assertEqual(it["only_in_source_count"], 1)
                self.assertEqual(it["only_in_target_count"], 0)
                b_sum = it["bucket_summary"]
                self.assertEqual(b_sum["dirty_buckets"], 2)
                self.assertGreaterEqual(b_sum["matched_buckets"], 8)

                # 验证只读流式通道严格阻断写语句注入
                with self.assertRaises(ReadOnlyViolationError):
                    list(ctx.query_engine.iter_readonly_batches(p_a.connection_id, "DELETE FROM t_big"))
            finally:
                ctx.close()

    def test_stage1_excel_preview_upload_and_stage2_code_lineage_qa_loop(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dataog_v5_lin_") as td:
            ctx = PlatformContext(os.path.join(td, "state.db"))
            try:
                db_path = _make_sqlite_db(
                    os.path.join(td, "dw.db"),
                    """
                    CREATE TABLE ods_loan_raw (loan_id TEXT, prin_amt NUMERIC, cust_id TEXT);
                    CREATE TABLE ads_loan_rpt (loan_no TEXT, loan_bal NUMERIC, org_code TEXT);
                    """,
                )
                prof = ctx.connection_hub.save_profile({"name": "DWS同库", "db_type": "SQLITE", "sqlite_path": db_path})
                svc = CrossComparatorService(ctx)
                lk = svc.create_link({"name": "DWS 血缘链路", "link_mode": "same_db", "source_connection_id": prof.connection_id})

                # Stage 1: Excel 模板、预览与 N:1 导入
                wb = openpyxl.Workbook()
                ws = wb.active
                ws.append(["来源模式名", "来源表名", "来源字段名", "目标模式名", "目标表名", "目标字段名", "是否对齐键", "加工逻辑", "过滤条件"])
                ws.append(["main", "ods_loan_raw", "loan_id", "main", "ads_loan_rpt", "loan_no", "是", "主键直取", "1=1"])
                ws.append(["main", "ods_loan_raw", "prin_amt", "main", "ads_loan_rpt", "loan_bal", "", "SUM(prin_amt)", ""])
                ws.append(["main", "dim_org", "org_cd", "main", "ads_loan_rpt", "org_code", "", "JOIN dim_org", ""])
                buf = io.BytesIO()
                wb.save(buf)
                xlsx_raw = buf.getvalue()

                pv = svc.preview_pairings_excel(filename="map.xlsx", content=xlsx_raw, link_id=lk["link_id"])
                self.assertEqual(pv["table_count"], 1)
                self.assertTrue(pv["tables"][0]["is_multi_source"])
                self.assertEqual(pv["tables"][0]["key_columns"], ["loan_id"])

                up = svc.upload_pairings_excel(filename="map.xlsx", content=xlsx_raw, link_id=lk["link_id"])
                self.assertEqual(up["imported_count"], 3)

                # Stage 2: 静态存储过程预解析
                sp_ads = """
                CREATE OR REPLACE PROCEDURE sp_ads_loan_rpt() AS $$
                BEGIN
                    CREATE TEMP TABLE tmp_loan_mid AS
                    SELECT d.loan_id, d.loan_bal, o.org_cd
                    FROM dwd.dwd_loan_detail d
                    LEFT JOIN dim.dim_org o ON d.org_id = o.org_id;
                    INSERT INTO ads.ads_loan_rpt (loan_no, loan_bal, org_code)
                    SELECT loan_id, loan_bal, org_cd FROM tmp_loan_mid;
                END;
                $$ LANGUAGE plpgsql;
                """
                st = analyze_procedure_static(sp_ads, "sp_ads_loan_rpt.sql")
                self.assertIn("ads.ads_loan_rpt", st["target_tables"])
                self.assertIn("tmp_loan_mid", st["temp_tables"])
                self.assertIn("dwd.dwd_loan_detail", st["external_upstream_tables"])

                # 模拟大模型两轮可控穿透追问闭环
                ctx.llm_hub.save_provider(
                    {
                        "name": "MockLLM",
                        "provider_type": "CUSTOM",
                        "base_url": "http://127.0.0.1:1/v1",
                        "api_key": "test-key",
                        "default_model": "mock-v1",
                        "models": ["mock-v1"],
                        "enabled": True,
                    }
                )
                turn1_json = json.dumps(
                    {
                        "target_schema": "main",
                        "target_table": "ads_loan_rpt",
                        "assistant_summary": "已穿透临时表 tmp_loan_mid，需补充 dwd.dwd_loan_detail 加工存储过程",
                        "resolved_mappings": [
                            {
                                "source_schema": "dwd",
                                "source_table": "dwd_loan_detail",
                                "source_col": "loan_id",
                                "target_col": "loan_no",
                                "transform_expr": "直取",
                                "intermediate_path": "dwd_loan_detail -> tmp_loan_mid -> ads_loan_rpt",
                                "is_key": True,
                                "confidence": 0.96,
                                "evidence_ref": "sp_ads_loan_rpt.sql:L7",
                            },
                            {
                                "source_schema": "dim",
                                "source_table": "dim_org",
                                "source_col": "org_cd",
                                "target_col": "org_code",
                                "transform_expr": "LEFT JOIN dim_org",
                                "is_key": False,
                                "confidence": 0.92,
                                "evidence_ref": "sp_ads_loan_rpt.sql:L8",
                            },
                        ],
                        "pending_requests": [
                            {
                                "table_ref": "dwd.dwd_loan_detail",
                                "question": "请提供 dwd.dwd_loan_detail 的完整加工存储过程以追至 ODS 层",
                                "affected_target_cols": ["loan_no", "loan_bal"],
                                "reason": "上游中间加工表",
                            },
                            {
                                "table_ref": "dim.dim_org",
                                "question": "请确认 dim.dim_org 是否需要继续向上穿透",
                                "affected_target_cols": ["org_code"],
                                "reason": "维表",
                            },
                        ],
                        "table_edges": [{"from": "dwd.dwd_loan_detail", "to": "main.ads_loan_rpt", "via_temp": ["tmp_loan_mid"]}],
                    },
                    ensure_ascii=False,
                )
                turn2_json = json.dumps(
                    {
                        "target_schema": "main",
                        "target_table": "ads_loan_rpt",
                        "assistant_summary": "已完成跨层拼接，全部字段血缘穿透至 ods_loan_raw",
                        "resolved_mappings": [
                            {
                                "source_schema": "main",
                                "source_table": "ods_loan_raw",
                                "source_col": "loan_id",
                                "target_col": "loan_no",
                                "transform_expr": "直取",
                                "intermediate_path": "ods_loan_raw -> dwd_loan_detail -> ads_loan_rpt",
                                "is_key": True,
                                "confidence": 0.98,
                                "evidence_ref": "sp_dwd_loan.sql:L3",
                            },
                            {
                                "source_schema": "main",
                                "source_table": "ods_loan_raw",
                                "source_col": "prin_amt",
                                "target_col": "loan_bal",
                                "transform_expr": "COALESCE(prin_amt, 0)",
                                "intermediate_path": "ods_loan_raw -> dwd_loan_detail -> ads_loan_rpt",
                                "is_key": False,
                                "confidence": 0.95,
                                "evidence_ref": "sp_dwd_loan.sql:L3",
                            },
                        ],
                        "pending_requests": [],
                        "table_edges": [{"from": "main.ods_loan_raw", "to": "main.ads_loan_rpt", "via_temp": ["dwd_loan_detail"]}],
                    },
                    ensure_ascii=False,
                )

                lin = LineageAnalyzerService(ctx, svc)
                with mock.patch.object(
                    ctx.llm_hub,
                    "chat_completion",
                    side_effect=[{"content": turn1_json}, {"content": turn2_json}],
                ):
                    s1 = lin.create_session(
                        {
                            "link_id": lk["link_id"],
                            "dialect": "DWS",
                            "stop_boundary": "ods",
                            "scripts": [{"filename": "sp_ads_loan_rpt.sql", "content": sp_ads}],
                        }
                    )
                    self.assertEqual(s1["status"], "awaiting_upstream")
                    self.assertEqual(len(s1["pending_requests"]), 2)

                    # 用户对 dim.dim_org 点击「以此为终点」
                    s2 = lin.mark_upstream_terminal(s1["session_id"], "dim.dim_org")
                    self.assertEqual(len(s2["pending_requests"]), 1)
                    self.assertIn("dim.dim_org", s2["terminal_tables"])

                    # 用户为 dwd.dwd_loan_detail 补充上游加工存储过程 -> 收敛
                    s3 = lin.supply_upstream_script(
                        s1["session_id"],
                        {
                            "filename": "sp_dwd_loan.sql",
                            "for_table": "dwd.dwd_loan_detail",
                            "content": "INSERT INTO dwd.dwd_loan_detail SELECT loan_id, COALESCE(prin_amt,0) FROM main.ods_loan_raw;",
                        },
                    )
                    self.assertEqual(s3["status"], "converged")
                    self.assertEqual(len(s3["pending_requests"]), 0)
                    self.assertEqual(len(s3["resolved_mappings"]), 2)

                    # 一键写入链路映射
                    cmt = lin.commit_session_to_link(s1["session_id"])
                    self.assertTrue(cmt["ok"])
                    self.assertEqual(cmt["committed_count"], 2)
                    saved_cols = ctx.store.list_cross_columns(cmt["table_key"])
                    self.assertTrue(any(c.get("lineage_source") == "code_ai" for c in saved_cols))
            finally:
                ctx.close()

    def test_legacy_unassigned_inbox_rescue_metadata_inference_and_batch_move(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dataog_v51_inbox_") as td:
            app = create_app(db_path=os.path.join(td, "state.db"))
            client = TestClient(app)
            ctx = app.state.platform_ctx

            db_ora = _make_sqlite_db(
                os.path.join(td, "ora.db"),
                "CREATE TABLE t_cust_addr (id TEXT); CREATE TABLE t_other_ora (id TEXT);",
            )
            db_inc = _make_sqlite_db(
                os.path.join(td, "inc.db"),
                "CREATE TABLE ods_pay_flow (id TEXT);",
            )
            db_dws = _make_sqlite_db(
                os.path.join(td, "dws.db"),
                "CREATE TABLE dwd_cust_addr_df (id TEXT); CREATE TABLE dwd_pay_flow_di (id TEXT);",
            )
            c_ora = client.post("/api/platform/connections", json={"name": "核心Oracle", "db_type": "SQLITE", "sqlite_path": db_ora}).json()["connection"]["connection_id"]
            c_inc = client.post("/api/platform/connections", json={"name": "星环Inceptor", "db_type": "SQLITE", "sqlite_path": db_inc}).json()["connection"]["connection_id"]
            c_dws = client.post("/api/platform/connections", json={"name": "华为数仓DWS", "db_type": "SQLITE", "sqlite_path": db_dws}).json()["connection"]["connection_id"]

            # 刷新元数据缓存以便反查推断
            ctx.metadata_hub.refresh_catalog(c_ora)
            ctx.metadata_hub.refresh_catalog(c_inc)
            ctx.metadata_hub.refresh_catalog(c_dws)

            # 构造三类表对：
            # 1) 旧版无 link_id 的历史表对 (t_cust_addr -> dwd_cust_addr_df)
            # 2) v5.0 曾误扫入 link_default 但无连接归属的历史表对 (ods_pay_flow -> dwd_pay_flow_di)
            # 3) 无法唯一命中的未知表对 (ghost_src -> ghost_tgt)
            ctx.store.upsert_cross_table_binding(
                "dwd_cust_addr_df",
                source_schema="main",
                source_table="t_cust_addr",
                target_schema="main",
                target_table="dwd_cust_addr_df",
                link_id="",
                source_connection_id="",
                target_connection_id="",
            )
            ctx.store.upsert_cross_table_binding(
                "dwd_pay_flow_di",
                source_schema="main",
                source_table="ods_pay_flow",
                target_schema="main",
                target_table="dwd_pay_flow_di",
                link_id="link_default",
                source_connection_id="",
                target_connection_id="",
            )
            ctx.store.upsert_cross_table_binding(
                "ghost_tgt",
                source_schema="legacy",
                source_table="ghost_src",
                target_schema="legacy",
                target_table="ghost_tgt",
                link_id="",
                source_connection_id="",
                target_connection_id="",
            )

            # 读取总览：确认 3 对历史表均留在未归属收件箱，不再强塞进默认链路
            ov = client.get("/api/modules/cross_comparator/overview").json()
            self.assertTrue(ov["ok"])
            self.assertEqual(ov["unassigned_count"], 3)
            self.assertEqual(len(ov["link_pairs"]), 0)

            # 查询未归属收件箱，验证元数据缓存精准反查出 2 组源→目标库归属
            inbox = client.get("/api/modules/cross_comparator/pairs/unassigned").json()
            self.assertEqual(inbox["count"], 3)
            by_key = {p["std_table_key"]: p for p in inbox["pairs"]}
            self.assertEqual(by_key["dwd_cust_addr_df"]["inferred_source_connection_id"], c_ora)
            self.assertEqual(by_key["dwd_cust_addr_df"]["inferred_target_connection_id"], c_dws)
            self.assertEqual(by_key["dwd_cust_addr_df"]["inferred_confidence"], "high")
            self.assertEqual(by_key["dwd_pay_flow_di"]["inferred_source_connection_id"], c_inc)
            self.assertEqual(by_key["dwd_pay_flow_di"]["inferred_target_connection_id"], c_dws)
            self.assertEqual(by_key["ghost_tgt"]["inferred_confidence"], "none")

            # 一键按元数据推断自动归组 -> 自动新建 2 条独立库对并移入对应表对，剩余 ghost_tgt 1 对
            auto_r = client.post("/api/modules/cross_comparator/pairs/auto-assign", json={}).json()
            self.assertTrue(auto_r["ok"])
            self.assertEqual(auto_r["assigned_count"], 2)
            self.assertEqual(len(auto_r["created_links"]), 2)
            self.assertEqual(auto_r["remaining_unassigned"], 1)

            # 手动批量转移 ghost_tgt 到新建的 核心Oracle -> 华为数仓DWS 库对
            ora_dws_lk = next(
                lk for lk in auto_r["links"]
                if lk["source_connection_id"] == c_ora and lk["target_connection_id"] == c_dws
            )
            inc_dws_lk = next(
                lk for lk in auto_r["links"]
                if lk["source_connection_id"] == c_inc and lk["target_connection_id"] == c_dws
            )
            mv_r = client.post(
                "/api/modules/cross_comparator/pairs/batch-move",
                json={"table_keys": ["ghost_tgt"], "target_link_id": ora_dws_lk["link_id"]},
            ).json()
            self.assertTrue(mv_r["ok"])
            self.assertEqual(mv_r["moved_count"], 1)
            self.assertEqual(mv_r["unassigned_count"], 0)

            # 将 ghost_tgt 跨链路批量转移至 inc_dws_lk，再批量删除
            mv2 = client.post(
                "/api/modules/cross_comparator/pairs/batch-move",
                json={"table_keys": ["ghost_tgt"], "target_link_id": inc_dws_lk["link_id"]},
            ).json()
            self.assertTrue(mv2["ok"])
            inc_pairs = client.get(f"/api/modules/cross_comparator/links/{inc_dws_lk['link_id']}/pairs").json()["pairs"]
            self.assertTrue(any(p["std_table_key"] == "ghost_tgt" for p in inc_pairs))

            del_r = client.post(
                "/api/modules/cross_comparator/pairs/batch-delete",
                json={"table_keys": ["ghost_tgt"]},
            ).json()
            self.assertTrue(del_r["ok"])
            self.assertEqual(del_r["deleted_count"], 1)

    def test_hybrid_table_and_column_similarity_matching_thresholds_and_top_k(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dataog_v51_sim_") as td:
            app = create_app(db_path=os.path.join(td, "state.db"))
            client = TestClient(app)
            ctx = app.state.platform_ctx

            src_db = _make_sqlite_db(
                os.path.join(td, "src_sim.db"),
                """
                CREATE TABLE dim_org_info (id TEXT);
                CREATE TABLE t_cust_info (id TEXT);
                CREATE TABLE cb_card_tx_log (id TEXT);
                CREATE TABLE sys_batch_ctrl_99 (id TEXT);
                """,
            )
            tgt_db = _make_sqlite_db(
                os.path.join(td, "tgt_sim.db"),
                """
                CREATE TABLE dim_org_info (id TEXT);
                CREATE TABLE dwd_cust_info_df (id TEXT);
                CREATE TABLE dwd_card_txn_log_di (id TEXT);
                CREATE TABLE dwd_card_acct_info_df (id TEXT);
                CREATE TABLE dwd_etl_job_monitor (id TEXT);
                """,
            )
            c1 = client.post("/api/platform/connections", json={"name": "源核心", "db_type": "SQLITE", "sqlite_path": src_db}).json()["connection"]["connection_id"]
            c2 = client.post("/api/platform/connections", json={"name": "目标DWS", "db_type": "SQLITE", "sqlite_path": tgt_db}).json()["connection"]["connection_id"]
            ctx.metadata_hub.refresh_catalog(c1)
            ctx.metadata_hub.refresh_catalog(c2)

            lk = client.post(
                "/api/modules/cross_comparator/links",
                json={"name": "源核心 → 目标DWS", "source_connection_id": c1, "target_connection_id": c2},
            ).json()["link"]

            sug = client.post(
                f"/api/modules/cross_comparator/links/{lk['link_id']}/pairs/suggest",
                json={"min_similarity": 50, "top_k": 3},
            ).json()
            self.assertTrue(sug["ok"])
            by_src = {s["source_table"]: s for s in sug["suggestions"]}

            # 1) 100% 完全一致 -> 默认勾选
            self.assertIn("dim_org_info", by_src)
            self.assertEqual(by_src["dim_org_info"]["similarity"], 100)
            self.assertTrue(by_src["dim_org_info"]["default_checked"])
            self.assertEqual(by_src["dim_org_info"]["match_tier"], "exact")

            # 2) 前后缀不同 (t_cust_info <-> dwd_cust_info_df) -> 高相似 70-99%，不默认勾选
            self.assertIn("t_cust_info", by_src)
            self.assertEqual(by_src["t_cust_info"]["target_table"], "dwd_cust_info_df")
            self.assertGreaterEqual(by_src["t_cust_info"]["similarity"], 70)
            self.assertLess(by_src["t_cust_info"]["similarity"], 100)
            self.assertFalse(by_src["t_cust_info"]["default_checked"])

            # 3) 词元缩写差异 (cb_card_tx_log <-> dwd_card_txn_log_di) -> 命中且带 Top-K 候选
            self.assertIn("cb_card_tx_log", by_src)
            self.assertEqual(by_src["cb_card_tx_log"]["target_table"], "dwd_card_txn_log_di")
            self.assertGreaterEqual(by_src["cb_card_tx_log"]["similarity"], 50)
            self.assertFalse(by_src["cb_card_tx_log"]["default_checked"])
            self.assertGreaterEqual(len(by_src["cb_card_tx_log"]["candidates"]), 1)

            # 4) 低于 50% 的无关表 sys_batch_ctrl_99 必须过滤不匹配
            self.assertNotIn("sys_batch_ctrl_99", by_src)
            self.assertGreaterEqual(sug["filtered_out_count"], 1)

            # 5) 字段级相似度匹配 API 验证（100%默认勾，50-99%人工判断，<50%忽略）
            cm = client.post(
                "/api/modules/cross_comparator/pairs/auto-match",
                json={
                    "source_columns": [
                        {"column_name": "cust_id", "data_type": "VARCHAR(32)", "column_comment": "客户号"},
                        {"column_name": "cert_expire_dt", "data_type": "DATE", "column_comment": "证件到期日期"},
                        {"column_name": "legacy_xyz_99", "data_type": "CHAR(1)", "column_comment": "废弃标记"},
                    ],
                    "target_columns": [
                        {"column_name": "cust_id", "data_type": "VARCHAR(32)", "column_comment": "客户号"},
                        {"column_name": "id_expire_date", "data_type": "DATE", "column_comment": "证件到期日期"},
                        {"column_name": "etl_batch_ts", "data_type": "TIMESTAMP", "column_comment": "批处理时间"},
                    ],
                    "min_similarity": 50,
                    "top_k": 3,
                },
            ).json()
            self.assertTrue(cm["ok"])
            c_by_src = {s["source_col"]: s for s in cm["suggestions"]}
            self.assertEqual(c_by_src["cust_id"]["similarity"], 100)
            self.assertTrue(c_by_src["cust_id"]["default_checked"])
            self.assertEqual(c_by_src["cert_expire_dt"]["target_col"], "id_expire_date")
            self.assertGreaterEqual(c_by_src["cert_expire_dt"]["similarity"], 70)
            self.assertFalse(c_by_src["cert_expire_dt"]["default_checked"])
            self.assertNotIn("legacy_xyz_99", c_by_src)
            self.assertGreaterEqual(cm["filtered_out_count"], 1)

    def test_four_level_excel_template_and_multi_link_import_with_env_mapping(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dataog_v51_tpl_") as td:
            app = create_app(db_path=os.path.join(td, "state.db"))
            client = TestClient(app)

            db1 = _make_sqlite_db(os.path.join(td, "d1.db"), "CREATE TABLE t_a (c1 TEXT);")
            db2 = _make_sqlite_db(os.path.join(td, "d2.db"), "CREATE TABLE t_b (c1 TEXT);")
            db3 = _make_sqlite_db(os.path.join(td, "d3.db"), "CREATE TABLE t_c (c1 TEXT);")
            c1 = client.post("/api/platform/connections", json={"name": "核心Oracle", "db_type": "SQLITE", "sqlite_path": db1}).json()["connection"]["connection_id"]
            c2 = client.post("/api/platform/connections", json={"name": "华为数仓DWS", "db_type": "SQLITE", "sqlite_path": db2}).json()["connection"]["connection_id"]
            c3 = client.post("/api/platform/connections", json={"name": "渠道CRM库", "db_type": "SQLITE", "sqlite_path": db3}).json()["connection"]["connection_id"]

            lk1 = client.post(
                "/api/modules/cross_comparator/links",
                json={"name": "核心Oracle → 华为数仓DWS", "source_connection_id": c1, "target_connection_id": c2},
            ).json()["link"]

            # 1) 验证新版四级模板列序、可用数据源 Sheet 与 Excel 下拉校验
            tpl_resp = client.get(f"/api/modules/cross_comparator/pairings/template.xlsx?link_id={lk1['link_id']}")
            self.assertEqual(tpl_resp.status_code, 200)
            wb = openpyxl.load_workbook(io.BytesIO(tpl_resp.content))
            self.assertIn("跨环境字段映射", wb.sheetnames)
            self.assertIn("可用数据源", wb.sheetnames)
            ws = wb["跨环境字段映射"]
            hdr = [ws.cell(1, i).value for i in range(1, 9)]
            self.assertEqual(
                hdr,
                ["来源库环境", "来源Schema", "来源表名", "来源字段名", "目标库环境", "目标Schema", "目标表名", "目标字段名"],
            )
            self.assertGreaterEqual(len(ws.data_validations.dataValidation), 1)
            env_names_in_sheet = [r[0] for r in wb["可用数据源"].iter_rows(min_row=2, values_only=True) if r[0]]
            self.assertIn("核心Oracle", env_names_in_sheet)
            self.assertIn("华为数仓DWS", env_names_in_sheet)

            # 2) 构造一份混写 2 组库对的四级 Excel（含 1 个未识别库名 "外部CRM别名"）
            wb_in = openpyxl.Workbook()
            ws_in = wb_in.active
            ws_in.append(hdr + ["是否对齐键(选填)", "加工逻辑/映射说明(选填)"])
            ws_in.append(["核心Oracle", "ods", "t_a", "c1", "华为数仓DWS", "dwd", "t_b", "c1", "是", "直取"])
            ws_in.append(["外部CRM别名", "crm", "t_c", "c1", "华为数仓DWS", "dwd", "t_b", "c1", "是", "多库同目标表"])
            buf = io.BytesIO()
            wb_in.save(buf)
            raw_xlsx = buf.getvalue()

            # 预览：应识别出 2 组库对及 1 个待映射库名
            pv1 = client.post(
                "/api/modules/cross_comparator/pairings/preview",
                files={"file": ("multi.xlsx", raw_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                data={"link_id": lk1["link_id"]},
            ).json()
            self.assertTrue(pv1["ok"])
            self.assertTrue(pv1["has_env_columns"])
            self.assertEqual(len(pv1["env_groups"]), 2)
            self.assertEqual(pv1["unresolved_envs"], ["外部CRM别名"])

            # 传入 env_map_json 纠偏后预览 -> 零未识别，第二组标记将自动新建库对
            env_map_str = json.dumps({"外部CRM别名": c3}, ensure_ascii=False)
            pv2 = client.post(
                "/api/modules/cross_comparator/pairings/preview",
                files={"file": ("multi.xlsx", raw_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                data={"link_id": lk1["link_id"], "env_map_json": env_map_str},
            ).json()
            self.assertEqual(pv2["unresolved_envs"], [])
            self.assertTrue(any(g["will_create_link"] for g in pv2["env_groups"]))

            # 提交导入 -> 自动归入 lk1 并自动新建 c3 -> c2 库对，两张同名目标表互不覆盖
            up = client.post(
                "/api/modules/cross_comparator/pairings/upload",
                files={"file": ("multi.xlsx", raw_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                data={"link_id": lk1["link_id"], "env_map_json": env_map_str},
            ).json()
            self.assertTrue(up["ok"])
            self.assertEqual(up["imported_count"], 2)
            self.assertEqual(len(up["created_links"]), 1)
            new_lk_id = up["created_links"][0]["link_id"]
            self.assertEqual(len(client.get(f"/api/modules/cross_comparator/links/{lk1['link_id']}/pairs").json()["pairs"]), 1)
            self.assertEqual(len(client.get(f"/api/modules/cross_comparator/links/{new_lk_id}/pairs").json()["pairs"]), 1)

            # 验证导出当前库对全量模板
            exp_all = client.get(
                f"/api/modules/cross_comparator/pairings/template.xlsx?link_id={lk1['link_id']}&export_link_all=true"
            )
            self.assertEqual(exp_all.status_code, 200)
            wb_all = openpyxl.load_workbook(io.BytesIO(exp_all.content), data_only=True)
            rows_all = list(wb_all["跨环境字段映射"].iter_rows(min_row=2, values_only=True))
            self.assertEqual(len(rows_all), 1)
            self.assertEqual(rows_all[0][0], "核心Oracle")
            self.assertEqual(rows_all[0][4], "华为数仓DWS")

    def test_frontend_comparator_app_and_3step_standard_view_via_node(self) -> None:
        static_dir = resolve_static_dir()
        cmp_dir = os.path.join(static_dir, "js", "apps", "comparator")
        # 1. 静态零 XSS、零阻塞弹窗、CSS 变量完整性守卫
        with open(os.path.join(static_dir, "css", "tokens.css"), "r", encoding="utf-8") as f:
            tokens_css = f.read()
        with open(os.path.join(static_dir, "css", "workbench.css"), "r", encoding="utf-8") as f:
            wb_css = f.read()
        with open(os.path.join(cmp_dir, "style.css"), "r", encoding="utf-8") as f:
            cmp_css = f.read()
        defined_vars = set(re.findall(r"(--[a-zA-Z0-9_-]+)\s*:", tokens_css + "\n" + wb_css + "\n" + cmp_css))
        for raw_call in re.findall(r"var\(([^)]+)\)", cmp_css):
            if "," not in raw_call:
                self.assertIn(raw_call.strip(), defined_vars, f"undefined CSS var: {raw_call}")

        forbidden_js = ("innerHTML", "outerHTML", "insertAdjacentHTML", "window.alert", "window.confirm", "window.prompt")
        for fn in os.listdir(cmp_dir):
            if fn.endswith(".js"):
                with open(os.path.join(cmp_dir, fn), "r", encoding="utf-8") as f:
                    src = f.read()
                for bad in forbidden_js:
                    self.assertNotIn(bad, src, f"{fn} must not contain {bad}")
                self.assertNotIn('"ok"', src if "badge(" in src else "")

        # 2. Node.js 真实 ES Module 运行时挂载验证 StandardView (3步) 与 ComparatorView (独立4步)
        project_root = os.path.dirname(static_dir)
        node_script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

const root = process.argv[1];
const imp = (rel) => import(pathToFileURL(path.join(root, rel)).href);

class FakeNode {
  constructor(tag, ns = "") {
    this.tagName = String(tag || "").toUpperCase();
    this.ns = ns;
    this.children = [];
    this.className = "";
    this.style = {};
    this.dataset = {};
    this.attrs = {};
    this.listeners = {};
    this.textContent = "";
    this.value = "";
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.classList = {
      add: (...cls) => {
        const s = new Set(this.className.split(/\s+/).filter(Boolean));
        cls.forEach((c) => s.add(c));
        this.className = [...s].join(" ");
      },
      remove: (...cls) => {
        const s = new Set(this.className.split(/\s+/).filter(Boolean));
        cls.forEach((c) => s.delete(c));
        this.className = [...s].join(" ");
      },
      toggle: (c, f) => {
        if (f) this.classList.add(c); else this.classList.remove(c);
      },
    };
  }
  appendChild(ch) { this.children.push(ch); return ch; }
  replaceChildren(...chs) { this.children = []; chs.forEach((c) => this.appendChild(c)); }
  setAttribute(k, v) { this.attrs[k] = String(v); if (k === "class") this.className = String(v); }
  addEventListener(t, fn) { (this.listeners[t] ||= []).push(fn); }
  removeEventListener() {}
  getBoundingClientRect() { return { width: 1200, height: 800, left: 0, top: 0, right: 1200, bottom: 800 }; }
  contains() { return false; }
}
globalThis.Node = FakeNode;
globalThis.HTMLDialogElement = class {};
globalThis.window = { innerWidth: 1400, addEventListener() {}, removeEventListener() {} };
globalThis.localStorage = { getItem: () => null, setItem: () => {} };
globalThis.document = {
  body: new FakeNode("body"),
  head: new FakeNode("head"),
  createElement: (t) => new FakeNode(t),
  createElementNS: (ns, t) => new FakeNode(t, ns),
  createTextNode: (t) => { const n = new FakeNode("#text"); n.textContent = String(t); return n; },
  getElementById: () => null,
  querySelector: () => null,
  addEventListener() {},
  removeEventListener() {},
};
globalThis.fetch = async (url) => {
  const u = String(url);
  let body = { ok: true };
  if (u.includes("/overview")) {
    body = {
      ok: true,
      links: [{ link_id: "link_default", name: "Oracle → DWS", link_mode: "cross_db", source_connection_id: "c1", target_connection_id: "c2", source_connection_name: "核心Oracle", target_connection_name: "华为数仓DWS", source_db_type: "ORACLE", target_db_type: "DWS", whitelist: {} }],
      active_link: { link_id: "link_default", name: "Oracle → DWS", link_mode: "cross_db", source_connection_id: "c1", target_connection_id: "c2", source_connection_name: "核心Oracle", target_connection_name: "华为数仓DWS", source_db_type: "ORACLE", target_db_type: "DWS", whitelist: {} },
      link_pairs: [{ std_table_key: "dwd_cust", source_schema: "ods", source_table: "cust_info", target_schema: "dwd", target_table: "dwd_cust", paired_count: 1, key_col_count: 1 }],
      unassigned_count: 2,
      whitelist_presets: [{ id: "default_heterogeneous", label: "通用异构装卸", desc: "", config: { empty_string_as_null: true } }],
      connections: [],
      source_connection: { configured: true, tables: [] },
      target_connection: { configured: true, tables: [] },
      active_table_key: "dwd_cust",
      active_comparison: {
        table_binding: { std_table_key: "dwd_cust", source_schema: "ods", source_table: "cust_info", target_schema: "dwd", target_table: "dwd_cust" },
        source_panel: { configured: true, connection_name: "核心Oracle", db_type: "ORACLE", schema_name: "ods", table_name: "cust_info", columns: [{ column_name: "cust_no", data_type: "VARCHAR2(32)", is_key: true }, { column_name: "extra_src", data_type: "DATE" }] },
        target_panel: { configured: true, connection_name: "华为数仓DWS", db_type: "DWS", schema_name: "dwd", table_name: "dwd_cust", columns: [{ column_name: "cust_id", data_type: "varchar(32)" }, { column_name: "extra_tgt", data_type: "TIMESTAMP" }] },
        dual_rows: [
          {
            row_id: "r1", paired: true, is_key: true, lineage_source: "manual",
            source_col: { column_name: "cust_no", data_type: "VARCHAR2(32)", column_comment: "客户号" },
            target_col: { column_name: "cust_id", data_type: "varchar(32)", column_comment: "客户号" },
            cross_compat: { applicable: true, capacity_status: "OK", has_type_conversion: false },
          },
          {
            row_id: "r2", paired: false,
            source_col: { column_name: "extra_src", data_type: "DATE", column_comment: "来源独有" },
            target_col: null,
            cross_compat: { applicable: false },
          },
          {
            row_id: "r3", paired: false,
            source_col: null,
            target_col: { column_name: "extra_tgt", data_type: "TIMESTAMP", column_comment: "目标独有" },
            cross_compat: { applicable: false },
          },
        ],
      },
    };
  } else if (u.includes("/reconcile/runs")) {
    body = { ok: true, runs: [] };
  } else if (u.includes("/lineage/sessions")) {
    body = { ok: true, sessions: [] };
  } else if (u.includes("/llm/providers")) {
    body = { ok: true, providers: [] };
  }
  return { ok: true, status: 200, headers: new Map([["content-type", "application/json"]]), json: async () => body, text: async () => JSON.stringify(body) };
};

// 1. 验证桌面应用注册：comparator 已独立注册在 Dock 清单中，legacyRoutes 承接 cross_comparator
await imp("static/js/apps/index.js");
const { getDesktopApps, resolveAppRoute } = await imp("static/js/core/app_registry.js");
const apps = getDesktopApps();
if (!apps.some((a) => a.id === "comparator" && a.title === "数据比对")) {
  throw new Error("comparator app not registered in Dock");
}
const legacy = resolveAppRoute("cross_comparator");
if (legacy?.appId !== "comparator") {
  throw new Error(`cross_comparator legacyRoute expected comparator, got ${legacy?.appId}`);
}

// 2. 验证 StandardView 仅保留 3 个分段页签（已移除 3. 跨环境比对）
const { StandardView } = await imp("static/js/views/standard_view.js");
const sv = new StandardView();
const svHdr = sv.getHeaderParts();
const svLabels = svHdr.center.children.map((b) => b.textContent);
if (JSON.stringify(svLabels) !== JSON.stringify(["1. 标准字典", "2. 落标绑定与贯标", "3. 贯标后代码调整"])) {
  throw new Error(`StandardView expected 3 tabs, got ${JSON.stringify(svLabels)}`);
}
sv.destroy();

// 3. 验证 ComparatorView 挂载、4 分段切换、环形进度与回执渲染
const { ComparatorView } = await imp("static/js/apps/comparator/view.js");
const { renderReceiptCard } = await imp("static/js/apps/comparator/reconcile_pane.js");
const cv = new ComparatorView();
const host = new FakeNode("div");
await cv.mount(host, {}, () => {});
const cvHdr = cv.getHeaderParts();
const cvLabels = cvHdr.center.children.map((b) => b.textContent);
if (JSON.stringify(cvLabels) !== JSON.stringify(["映射与结构", "血缘解析", "数据核对", "历史回执"])) {
  throw new Error(`ComparatorView expected 4 tabs, got ${JSON.stringify(cvLabels)}`);
}
// 验证顶部常驻库对横幅、历史未归属徽章与一体化 Diff 表格挂载
const collectText = (n) => {
  if (!n) return "";
  return [n.textContent || "", ...(n.children || []).map(collectText)].join(" ");
};
const bannerTxt = collectText(cv.bannerEl);
if (!bannerTxt.includes("核心Oracle") || !bannerTxt.includes("华为数仓DWS") || !bannerTxt.includes("历史未归属表对")) {
  throw new Error(`Banner missing DB pair or unassigned inbox info: ${bannerTxt}`);
}
const mappingTxt = collectText(cv.mappingPane.root);
if (!mappingTxt.includes("cust_no") || !mappingTxt.includes("extra_src") || !mappingTxt.includes("选择对应目标字段")) {
  throw new Error(`Unified diff table missing expected mapped/unmatched content: ${mappingTxt}`);
}
cv.mappingPane.showStandards = true;
cv.mappingPane.showTransform = true;
cv.mappingPane._renderTableBody();
const expandedTxt = collectText(cv.mappingPane.tableMount);
if (!expandedTxt.includes("数据标准") || !expandedTxt.includes("加工逻辑")) {
  throw new Error(`Optional Standard/Transform columns failed to render: ${expandedTxt}`);
}
await cv.switchMode("lineage");
await cv.switchMode("reconcile");
await cv.switchMode("history");
const rc = renderReceiptCard({
  run_id: "r1", batch_code: "REC-TEST-01", link_name: "Oracle → DWS", status: "matched",
  engine_mode: "auto", total_tables: 1, completed_tables: 1, passed_tables: 1,
  total_diff_rows: 0, total_exempt_cells: 12, elapsed_ms: 1200,
  sha256_digest: "a".repeat(64), summary: { match_rate_pct: 100 }, items: [],
});
if (!rc || rc.children.length < 3) throw new Error("Receipt card failed to render");
cv.destroy();

console.log("COMPARATOR_V5_FRONTEND_OK");
process.exit(0);
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", node_script, project_root],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node v5 前端校验失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("COMPARATOR_V5_FRONTEND_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
