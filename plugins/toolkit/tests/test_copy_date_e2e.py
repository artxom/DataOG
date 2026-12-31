"""批量日期复制端到端集成测试（真实 SQLite 读写 + 事务回滚 + 并发锁 + 取消 + 崩溃恢复 + 多格式审计导出）(tests/test_copy_date_e2e.py)."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SDK_DIR = os.environ.get("DATAOG_SDK_DIR", "").strip() or os.path.join(_ROOT, ".dataog_sdk")
if _SDK_DIR not in sys.path:
    sys.path.insert(0, _SDK_DIR)

import dev_host


def _seed_test_tables(sqlite_path: str) -> None:
    conn = sqlite3.connect(sqlite_path)
    try:
        conn.executescript(
            """
            CREATE TABLE fact_sales_ymd (
                biz_dt CHAR(8) NOT NULL,
                order_id TEXT NOT NULL,
                amt REAL NOT NULL,
                PRIMARY KEY (biz_dt, order_id)
            );
            INSERT INTO fact_sales_ymd VALUES
                ('20260301', 'O1', 100.5),
                ('20260301', 'O2', 250.0);

            CREATE TABLE fact_sales_iso (
                biz_dt TEXT NOT NULL,
                order_id TEXT NOT NULL,
                amt REAL NOT NULL,
                PRIMARY KEY (biz_dt, order_id)
            );
            INSERT INTO fact_sales_iso VALUES
                ('2026-03-01', 'I1', 88.0);

            CREATE TABLE fact_sales_int (
                biz_dt INTEGER NOT NULL,
                order_id TEXT NOT NULL,
                amt REAL NOT NULL,
                PRIMARY KEY (biz_dt, order_id)
            );
            INSERT INTO fact_sales_int VALUES
                (20260301, 'N1', 66.0);

            CREATE TABLE fact_events_ts (
                biz_dt TIMESTAMP NOT NULL,
                ev_id TEXT NOT NULL,
                note TEXT NOT NULL
            );
            INSERT INTO fact_events_ts VALUES
                ('2026-03-01 14:25:30', 'E1', 'afternoon'),
                ('2026-03-01 09:05:10', 'E2', 'morning');

            CREATE TABLE fact_rollback_guard (
                biz_dt TEXT NOT NULL,
                rec_id TEXT NOT NULL,
                val INT NOT NULL,
                PRIMARY KEY (biz_dt, rec_id)
            );
            INSERT INTO fact_rollback_guard VALUES ('2026-03-01', 'R1', 10);
            CREATE TRIGGER trg_fail_on_0303
            BEFORE INSERT ON fact_rollback_guard
            WHEN NEW.biz_dt = '2026-03-03'
            BEGIN
                SELECT RAISE(ABORT, 'simulated failure on day 2');
            END;

            CREATE VIEW v_sales_view AS SELECT * FROM fact_sales_ymd;
            """
        )
        conn.commit()
    finally:
        conn.close()


class TestCopyDateEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.app = dev_host.create_dev_app(_ROOT, data_dir=self._tmp.name)
        self.client = dev_host.DevTestClient(self.app)
        self.ctx = self.app.state.platform_ctx
        self.demo_db = self.ctx.connection_hub.sample_db_path
        _seed_test_tables(self.demo_db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _query_demo(self, sql: str):
        conn = sqlite3.connect(self.demo_db)
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()

    def test_plan_execute_multiformat_overlap_and_idempotency(self) -> None:
        # 1. 预检评估（包含 4 种不同日期存储格式的表，且目标区间有意覆盖来源日 2026-03-01）
        plan_resp = self.client.post(
            "/api/modules/toolkit/tools/copy-date/plan",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": [
                    "main.fact_sales_ymd",
                    "main.fact_sales_iso",
                    "main.fact_sales_int",
                    "main.fact_events_ts",
                ],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-01 ~ 2026-03-03",
            },
        )
        self.assertEqual(plan_resp.status_code, 200)
        plan = plan_resp.json()
        self.assertTrue(plan["ok"])
        self.assertTrue(plan["source_date_overlap"])
        self.assertEqual(plan["summary"]["matched"], 4)
        self.assertEqual(plan["summary"]["blocked"], 0)

        by_tbl = {t["table_name"]: t for t in plan["tables"]}
        self.assertEqual(by_tbl["fact_sales_ymd"]["detected_date_format"], "YYYYMMDD")
        self.assertEqual(by_tbl["fact_sales_iso"]["detected_date_format"], "YYYY-MM-DD")
        self.assertEqual(by_tbl["fact_sales_int"]["detected_date_format"], "INT_YYYYMMDD")
        self.assertEqual(by_tbl["fact_events_ts"]["detected_date_format"], "TIMESTAMP_RANGE")
        self.assertEqual(by_tbl["fact_sales_ymd"]["source_row_count"], 2)

        # 2. 执行复制
        exec_resp = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": [
                    "main.fact_sales_ymd",
                    "main.fact_sales_iso",
                    "main.fact_sales_int",
                    "main.fact_events_ts",
                ],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-01 ~ 2026-03-03",
            },
        )
        self.assertEqual(exec_resp.status_code, 200)
        ex = exec_resp.json()
        self.assertTrue(ex["ok"])
        self.assertEqual(ex["status"], "SUCCESS")
        self.assertEqual(ex["summary"]["succeeded_tables"], 4)
        self.assertEqual(ex["summary"]["total_inserted_rows"], (2 + 1 + 1 + 2) * 2)  # 跳过 03-01，复制 03-02 & 03-03

        # 验证来源日 2026-03-01 数据完好无损（无自毁），且目标两天数据精确写入
        ymd_rows = self._query_demo("SELECT biz_dt, COUNT(1) FROM fact_sales_ymd GROUP BY biz_dt ORDER BY biz_dt")
        self.assertEqual(ymd_rows, [("20260301", 2), ("20260302", 2), ("20260303", 2)])

        int_rows = self._query_demo("SELECT biz_dt, COUNT(1) FROM fact_sales_int GROUP BY biz_dt ORDER BY biz_dt")
        self.assertEqual(int_rows, [(20260301, 1), (20260302, 1), (20260303, 1)])

        # 验证 TIMESTAMP 保留原时分秒偏移
        ts_0302 = sorted(r[0] for r in self._query_demo("SELECT biz_dt FROM fact_events_ts WHERE biz_dt LIKE '2026-03-02%'"))
        self.assertEqual(ts_0302, ["2026-03-02 09:05:10", "2026-03-02 14:25:30"])

        # 3. 幂等重跑 2026-03-02：先删旧再插，总行数保持精确不变
        rerun = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_sales_ymd"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-02",
            },
        ).json()
        self.assertEqual(rerun["status"], "SUCCESS")
        self.assertEqual(rerun["summary"]["total_deleted_rows"], 2)
        self.assertEqual(rerun["summary"]["total_inserted_rows"], 2)
        self.assertEqual(self._query_demo("SELECT COUNT(1) FROM fact_sales_ymd WHERE biz_dt='20260302'")[0][0], 2)

        # 4. 审计账本校验 + 全部 4 种格式导出 + 篡改检测
        run_id = ex["run_id"]
        detail = self.client.get(f"/api/modules/toolkit/audit/runs/{run_id}").json()
        self.assertTrue(detail["ok"])
        self.assertTrue(detail["digest_valid"])
        self.assertGreater(detail["item_count"], 10)

        for fmt in ("xlsx", "csv", "json", "txt"):
            exp = self.client.get(f"/api/modules/toolkit/audit/runs/{run_id}/export?fmt={fmt}")
            self.assertEqual(exp.status_code, 200, msg=f"Export failed for {fmt}")
            self.assertGreater(len(exp.content), 20)
            if fmt == "json":
                parsed = json.loads(exp.text)
                self.assertTrue(parsed["digest_valid"])
            elif fmt == "csv":
                self.assertTrue(exp.content.startswith(b"\xef\xbb\xbf"))
            elif fmt == "xlsx":
                import openpyxl

                wb = openpyxl.load_workbook(io.BytesIO(exp.content))
                self.assertEqual(wb.sheetnames, ["执行汇总", "步骤与SQL明细"])

        # 模拟私有库审计明细被篡改 -> digest_valid 必须立刻报警 False
        with self.ctx.store.module_db(scope="private") as pconn:
            pconn.execute("UPDATE plg_toolkit_audit_items SET affected_rows = 99999 WHERE run_id = ? AND seq = 1", (run_id,))
        tampered = self.client.get(f"/api/modules/toolkit/audit/runs/{run_id}").json()
        self.assertFalse(tampered["digest_valid"])

    def test_empty_source_protection(self) -> None:
        # 2026-01-01 为 0 行，不应清空 2026-03-01 的现有数据
        res = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_sales_ymd"],
                "date_column": "biz_dt",
                "source_date": "2026-01-01",
                "target_date": "2026-03-01",
                "options": {"skip_empty_source": True},
            },
        ).json()
        self.assertEqual(res["status"], "SUCCESS")
        self.assertEqual(res["summary"]["skipped_tables"], 1)
        self.assertEqual(self._query_demo("SELECT COUNT(1) FROM fact_sales_ymd WHERE biz_dt='20260301'")[0][0], 2)

    def test_per_table_atomic_rollback_cross_table_isolation_and_retry(self) -> None:
        # fact_sales_iso 成功；fact_rollback_guard 在第 1 天(03-02)成功后，第 2 天(03-03)触发异常 -> 整表回滚！
        res = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_sales_iso", "main.fact_rollback_guard"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-02 ~ 2026-03-03",
            },
        ).json()
        self.assertEqual(res["status"], "PARTIAL")
        self.assertEqual(res["summary"]["succeeded_tables"], 1)
        self.assertEqual(res["summary"]["failed_tables"], 1)
        self.assertEqual(res["failed_tables"], ["main.fact_rollback_guard"])

        # fact_sales_iso 两日均提交成功
        self.assertEqual(self._query_demo("SELECT COUNT(1) FROM fact_sales_iso")[0][0], 3)
        # fact_rollback_guard 第 1 天(03-02)的写入必须被原子回滚，仅保留原本 03-01 的 1 行！
        self.assertEqual(
            self._query_demo("SELECT biz_dt FROM fact_rollback_guard ORDER BY biz_dt"),
            [("2026-03-01",)],
        )

        # AI 故障诊断端点
        diag = self.client.post("/api/modules/toolkit/ai/diagnose-run", json={"run_id": res["run_id"]}).json()
        self.assertTrue(diag["ok"])
        self.assertTrue(diag["can_retry"])

        # 修复触发器后，携带 parent_run_id 一键重试失败表
        conn = sqlite3.connect(self.demo_db)
        conn.execute("DROP TRIGGER trg_fail_on_0303")
        conn.commit()
        conn.close()

        retry = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": res["failed_tables"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-02 ~ 2026-03-03",
                "parent_run_id": res["run_id"],
            },
        ).json()
        self.assertEqual(retry["status"], "SUCCESS")
        self.assertEqual(retry["parent_run_id"], res["run_id"])
        self.assertEqual(self._query_demo("SELECT COUNT(1) FROM fact_rollback_guard")[0][0], 3)

    def test_table_lock_conflict_cancel_and_crash_recovery(self) -> None:
        from dataog_plugins.toolkit.audit import AuditService
        from dataog_plugins.toolkit.db_session import TABLE_LOCK_REGISTRY
        from dataog_plugins.toolkit.run_lifecycle import ACTIVE_RUN_REGISTRY
        from dataog_plugins.toolkit.service import ToolkitService

        # 1a. 真正存活占锁者的表级并发写互斥锁拦截（HTTP 409 TABLE_LOCK_CONFLICT）
        ACTIVE_RUN_REGISTRY.register(
            "RUN-BUSY-001",
            task_id="task-busy-001",
            tool_id="copy_date",
            connection_id="conn_demo_sqlite",
            tables=("main.fact_sales_ymd",),
        )
        held = TABLE_LOCK_REGISTRY.acquire_many("conn_demo_sqlite", ["main.fact_sales_ymd"], "RUN-BUSY-001")
        try:
            conflict = self.client.post(
                "/api/modules/toolkit/tools/copy-date/execute",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "selected_tables": ["main.fact_sales_ymd"],
                    "date_column": "biz_dt",
                    "source_date": "2026-03-01",
                    "target_date": "2026-03-02",
                },
            )
            self.assertEqual(conflict.status_code, 409)
            payload = conflict.json()
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["code"], "TABLE_LOCK_CONFLICT")
            self.assertEqual(payload["conflict_run_ids"], ["RUN-BUSY-001"])
            self.assertIn("RUN-BUSY-001", payload["error"])
        finally:
            TABLE_LOCK_REGISTRY.release_many(held, "RUN-BUSY-001")
            ACTIVE_RUN_REGISTRY.unregister("RUN-BUSY-001")

        # 1b. 已失活（未注册存活句柄）的僵尸表锁自动回收，绝不阻断后续执行
        TABLE_LOCK_REGISTRY.acquire_many("conn_demo_sqlite", ["main.fact_sales_ymd"], "RUN-STALE-DEAD-001")
        reclaim_resp = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_sales_ymd"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-02",
            },
        )
        self.assertEqual(reclaim_resp.status_code, 200)
        self.assertEqual(reclaim_resp.json()["status"], "SUCCESS")
        self.assertEqual(TABLE_LOCK_REGISTRY.snapshot(), {})

        # 2. 协作式取消（第 2 天取消 -> 当前表整表回滚）
        calls = {"n": 0}

        def cancel_after_day1() -> bool:
            calls["n"] += 1
            return calls["n"] >= 3

        svc = ToolkitService(self.ctx)
        cancelled_res = svc.execute_copy_date(
            {
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_sales_iso"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-05 ~ 2026-03-07",
            },
            cancel_check=cancel_after_day1,
        )
        self.assertEqual(cancelled_res["status"], "CANCELLED")
        # 确认 03-05 已被回滚，库中不存在 03-05
        self.assertEqual(self._query_demo("SELECT COUNT(1) FROM fact_sales_iso WHERE biz_dt='2026-03-05'")[0][0], 0)

        # 3. 进程异常退出遗留 RUNNING 恢复为 INTERRUPTED
        audit = AuditService(self.ctx.store)
        stale_id = audit.create_run(
            tool_id="copy_date",
            tool_version="1.0.0",
            connection_id="conn_demo_sqlite",
            connection_name="demo",
            db_type="SQLITE",
            connection_target_snapshot="sqlite://demo",
            params={},
            options={},
        )
        ToolkitService.on_startup(self.ctx)
        reconciled = audit.get_run_detail(stale_id)
        self.assertEqual(reconciled["run"]["status"], "INTERRUPTED")
        self.assertTrue(reconciled["digest_valid"])

    def test_presets_suggestions_ai_and_roadmap(self) -> None:
        ov = self.client.get("/api/modules/toolkit/overview").json()
        self.assertTrue(ov["ok"])
        tool_ids = [t["tool_id"] for t in ov["tools"]]
        self.assertIn("copy_date", tool_ids)
        self.assertIn("ddl_extract_restore", tool_ids)
        self.assertIn("dws_session_guard", tool_ids)
        self.assertIn("table_physical_tuning", tool_ids)

        # 日期列自动联想
        sug = self.client.post(
            "/api/modules/toolkit/tools/copy-date/suggest-columns",
            json={"connection_id": "conn_demo_sqlite", "tables": ["main.fact_sales_ymd", "main.dim_customer"]},
        ).json()
        self.assertTrue(sug["ok"])
        col_names = [s["column_name"] for s in sug["suggestions"]]
        self.assertIn("biz_dt", col_names)
        self.assertIn("open_date", col_names)

        # 工作区模板 CRUD
        saved = self.client.post(
            "/api/modules/toolkit/presets",
            json={
                "tool_id": "copy_date",
                "name": "日终核心表模板",
                "connection_id": "conn_demo_sqlite",
                "config": {"selectedTables": ["main.fact_sales_ymd"], "dateColumn": "biz_dt"},
            },
        ).json()
        self.assertTrue(saved["ok"])
        pid = saved["item"]["preset_id"]

        listed = self.client.get("/api/modules/toolkit/presets?tool_id=copy_date").json()
        self.assertEqual(len(listed["items"]), 1)

        deleted = self.client.delete(f"/api/modules/toolkit/presets/{pid}").json()
        self.assertTrue(deleted["deleted"])

        # AI 参数解析（离线规则兜底）
        ai_p = self.client.post(
            "/api/modules/toolkit/ai/assist-params",
            json={
                "instruction": "把 main.fact_sales_% 从 2026-03-01 补到 2026-03-02 ~ 2026-03-05，日期字段是 biz_dt",
                "connection_id": "conn_demo_sqlite",
            },
        ).json()
        self.assertTrue(ai_p["ok"])
        self.assertEqual(ai_p["suggestion"]["table_patterns"], "main.fact_sales_%")
        self.assertEqual(ai_p["suggestion"]["date_column"], "biz_dt")
        self.assertEqual(ai_p["suggestion"]["source_date"], "2026-03-01")
        self.assertEqual(ai_p["suggestion"]["target_date"], "2026-03-02 ~ 2026-03-05")

        ai_p2 = self.client.post(
            "/api/modules/toolkit/ai/assist-params",
            json={
                "instruction": "把 fact_sales_% 从昨天复制到今天，日期列 biz_dt",
                "connection_id": "conn_demo_sqlite",
            },
        ).json()
        self.assertTrue(ai_p2["ok"])
        self.assertEqual(ai_p2["suggestion"]["table_patterns"], "fact_sales_%")
        self.assertTrue(bool(ai_p2["suggestion"]["source_date"]))
        self.assertTrue(bool(ai_p2["suggestion"]["target_date"]))

    def test_wildcards_exclusions_missing_col_verify_and_ai_plan(self) -> None:
        # 通配符匹配 main.fact_sales_% + 缺失日期列的 dim_customer
        plan = self.client.post(
            "/api/modules/toolkit/tools/copy-date/plan",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.dim_customer"],
                "table_patterns": "main.fact_sales_%",
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-04",
            },
        ).json()
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["summary"]["matched"], 4)  # dim_customer + 3 fact_sales_*
        self.assertEqual(plan["summary"]["blocked"], 1)  # dim_customer 缺 biz_dt

        # AI 预检风险解读
        ai_plan = self.client.post(
            "/api/modules/toolkit/ai/analyze-plan",
            json={"plan_result": plan},
        ).json()
        self.assertTrue(ai_plan["ok"])
        self.assertIn("阻断", ai_plan["analysis"])

        # 带 exclude_tables + verify_rowcount="always" 执行
        ex = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute",
            json={
                "connection_id": "conn_demo_sqlite",
                "table_patterns": "main.fact_sales_%",
                "exclude_tables": ["main.fact_sales_int"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-04",
                "options": {"verify_rowcount": "always"},
            },
        ).json()
        self.assertEqual(ex["status"], "SUCCESS")
        self.assertEqual(ex["summary"]["matched_tables"], 2)  # int 被排除
        self.assertEqual(self._query_demo("SELECT COUNT(1) FROM fact_sales_int WHERE biz_dt=20260304")[0][0], 0)
        self.assertEqual(self._query_demo("SELECT COUNT(1) FROM fact_sales_ymd WHERE biz_dt='20260304'")[0][0], 2)

        detail = self.client.get(f"/api/modules/toolkit/audit/runs/{ex['run_id']}").json()
        verify_items = [it for it in detail["items"] if it["action_type"] == "VERIFY_COUNT"]
        self.assertEqual(len(verify_items), 2)

    def test_per_day_partial_commit_accounting_and_cancel(self) -> None:
        from dataog_plugins.toolkit.service import ToolkitService

        # 1. per_day 模式：第 1 天(03-02)提交 1 行，第 2 天(03-03)触发器失败回滚第 2 天 -> 审计主单必须如实记录已提交的 1 行！
        res = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_rollback_guard"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-02 ~ 2026-03-03",
                "options": {"commit_mode": "per_day"},
            },
        ).json()
        self.assertEqual(res["status"], "FAILED")
        self.assertEqual(res["summary"]["total_inserted_rows"], 1)
        self.assertEqual(res["summary"]["total_deleted_rows"], 0)
        self.assertEqual(
            self._query_demo("SELECT biz_dt FROM fact_rollback_guard ORDER BY biz_dt"),
            [("2026-03-01",), ("2026-03-02",)],
        )

        # 2. per_day 模式中途取消：第 1 天已提交，审计必须如实记录 1 行且不误报"已回滚"
        calls = {"n": 0}

        def cancel_after_day1() -> bool:
            calls["n"] += 1
            return calls["n"] >= 3

        svc = ToolkitService(self.ctx)
        cres = svc.execute_copy_date(
            {
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_sales_iso"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-05 ~ 2026-03-07",
                "options": {"commit_mode": "per_day"},
            },
            cancel_check=cancel_after_day1,
        )
        self.assertEqual(cres["status"], "CANCELLED")
        self.assertEqual(cres["summary"]["total_inserted_rows"], 1)
        self.assertIn("已提交 1 天", cres["tables"][0]["message"])

    def test_view_blocker_unmatched_rules_enum_validation_and_string_ms_timestamp(self) -> None:
        # 1. 显式点名视图 + 拼写错误表名：plan 必须标出 VIEW 阻断且在 unmatched_rules 提示拼写错误
        plan = self.client.post(
            "/api/modules/toolkit/tools/copy-date/plan",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.v_sales_view"],
                "table_patterns": "main.typo_nonexistent_tbl",
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-02",
            },
        ).json()
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["summary"]["matched"], 1)
        self.assertEqual(plan["summary"]["blocked"], 1)
        self.assertEqual(plan["tables"][0]["object_type"], "VIEW")
        self.assertIn("main.typo_nonexistent_tbl", plan["unmatched_rules"])

        # 2. 直接对阻断对象执行 -> 必须返回 FAILED，不能误报 SUCCESS
        ex_blk = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.v_sales_view", "main.dim_customer"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-02",
            },
        ).json()
        self.assertEqual(ex_blk["status"], "FAILED")
        self.assertEqual(ex_blk["summary"]["failed_tables"], 2)
        self.assertEqual(ex_blk["summary"]["succeeded_tables"], 0)

        # 篡改审计主单 error_message 字段（非空更新） -> SHA-256 必须检出异常
        run_id = ex_blk["run_id"]
        self.assertTrue(self.client.get(f"/api/modules/toolkit/audit/runs/{run_id}").json()["digest_valid"])
        with self.ctx.store.module_db(scope="private") as pconn:
            pconn.execute("UPDATE plg_toolkit_audit_runs SET error_message = 'tampered' WHERE run_id = ?", (run_id,))
        self.assertFalse(self.client.get(f"/api/modules/toolkit/audit/runs/{run_id}").json()["digest_valid"])

        # 3. 非法枚举选项必须被 Pydantic 严格拦截 (HTTP 422)
        bad_opt = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_sales_ymd"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-02",
                "options": {"commit_mode": "per_days"},
            },
        )
        self.assertEqual(bad_opt.status_code, 422)

        # 4. TEXT 列存 ISO-8601 带 'T' 与毫秒时间戳：端到端完整保留后缀
        conn = sqlite3.connect(self.demo_db)
        conn.executescript(
            """
            CREATE TABLE fact_str_ms (
                tx_time TEXT NOT NULL,
                ev_id TEXT NOT NULL
            );
            INSERT INTO fact_str_ms VALUES ('2026-03-01T14:25:30.456', 'M1');
            """
        )
        conn.commit()
        conn.close()

        ex_ms = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_str_ms"],
                "date_column": "tx_time",
                "source_date": "2026-03-01",
                "target_date": "2026-03-05",
            },
        ).json()
        self.assertEqual(ex_ms["status"], "SUCCESS")
        rows_ms = self._query_demo("SELECT tx_time FROM fact_str_ms ORDER BY tx_time")
        self.assertEqual(rows_ms, [("2026-03-01T14:25:30.456",), ("2026-03-05T14:25:30.456",)])

    def test_llm_hallucinated_enum_sanitization_and_fallback_set_dedup(self) -> None:
        from dataog_plugins.toolkit.ai_assistant import ToolkitAIAssistant
        from dataog_plugins.toolkit.dialects.base import DayStepAction
        from dataog_plugins.toolkit.dialects.sqlite import SqliteDialectAdapter
        from dataog_plugins.toolkit.service import ToolkitService

        # 1. 模拟 DeepSeek V4 flash 返回带 <think> 标签及非法枚举值的 JSON，验证严格清洗为合法枚举
        class FakeLlmHub:
            def list_available_models(self):
                return [{"model": "deepseek-v4-flash"}]

            def chat_completion(self, **_kwargs):
                return {
                    "model": "deepseek-v4-flash",
                    "content": (
                        "<think>分析用户需求...</think>\n"
                        '```json\n{"table_patterns":"rdam.fact_%","date_column":"biz_dt",'
                        '"source_date":"2026-03-01","target_date":"2026-03-02 ~ 2026-03-04",'
                        '"split_partition_mode":"hallucinated_mode","inceptor_write_mode":"overwrite_magic"}\n```'
                    ),
                }

        fake_ctx = type("FakeCtx", (), {"llm_hub": FakeLlmHub()})()
        ai = ToolkitAIAssistant(fake_ctx)
        res_ai = ai.assist_copy_date_params(instruction="把 rdam.fact_% 补数")
        self.assertEqual(res_ai["source"], "llm")
        self.assertEqual(res_ai["suggestion"]["split_partition_mode"], "auto_maxvalue_and_gap")
        self.assertEqual(res_ai["suggestion"]["inceptor_write_mode"], "auto")

        # 2. 验证 SET_SESSION 多日去重 + 非事务 fallback_sql 自动降级执行
        orig_build = SqliteDialectAdapter.build_day_steps

        def patched_build(self_adapter, meta, live_part_info, source_date, target_date, options):
            base_steps = orig_build(self_adapter, meta, live_part_info, source_date, target_date, options)
            prep = DayStepAction(phase="PREPARE", action_type="SET_SESSION", sql="SELECT 1", description="session prep")
            del_with_fb = DayStepAction(
                phase="CLEANUP",
                action_type="TRUNCATE_PARTITION",
                sql="INVALID SQL THAT FAILS",
                description="test fallback",
                use_savepoint=True,
                fallback_sql=base_steps[0].sql,
                fallback_action_type="DELETE",
            )
            return [prep, del_with_fb, base_steps[1]]

        SqliteDialectAdapter.build_day_steps = patched_build  # type: ignore[assignment]
        try:
            svc = ToolkitService(self.ctx)
            ex = svc.execute_copy_date(
                {
                    "connection_id": "conn_demo_sqlite",
                    "selected_tables": ["main.fact_sales_ymd"],
                    "date_column": "biz_dt",
                    "source_date": "2026-03-01",
                    "target_date": "2026-03-02 ~ 2026-03-04",
                }
            )
        finally:
            SqliteDialectAdapter.build_day_steps = orig_build  # type: ignore[assignment]

        self.assertEqual(ex["status"], "SUCCESS")
        self.assertEqual(ex["summary"]["total_inserted_rows"], 6)
        detail = self.client.get(f"/api/modules/toolkit/audit/runs/{ex['run_id']}").json()
        set_items = [it for it in detail["items"] if it["action_type"] == "SET_SESSION"]
        fb_items = [it for it in detail["items"] if it["action_type"] == "TRUNCATE_PARTITION_FALLBACK"]
        # 3 天内相同 SET_SESSION 仅执行 1 次，且每天都触发了 SAVEPOINT 降级为 DELETE
        self.assertEqual(len(set_items), 1)
        self.assertEqual(len(fb_items), 3)

    def test_live_progress_endpoint_records_structured_table_and_day_progress(self) -> None:
        resp = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute?task_id=tsk_progress_e2e_1",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_sales_ymd", "main.fact_sales_iso"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-02 ~ 2026-03-03",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "SUCCESS")

        prog_resp = self.client.get("/api/modules/toolkit/tools/copy-date/progress/tsk_progress_e2e_1")
        self.assertEqual(prog_resp.status_code, 200)
        pdata = prog_resp.json()
        self.assertTrue(pdata["ok"])
        self.assertTrue(pdata["found"])
        prog = pdata["progress"]
        self.assertEqual(prog["status"], "SUCCESS")
        self.assertEqual(prog["percent"], 100)
        self.assertEqual(prog["days"], ["2026-03-02", "2026-03-03"])
        self.assertEqual(len(prog["tables"]), 2)
        self.assertEqual(prog["tables"][0]["status"], "SUCCESS")
        self.assertEqual(prog["tables"][0]["days_done"], 2)

    def test_inceptor_e2e_stargate_holodesk_auto_recovery_and_audit(self) -> None:
        """端到端模拟真实星环 Inceptor/Holodesk/Stargate 集群：
        1. # Single Value Partition Information + VARCHAR(10) 分区键通过 SHOW PARTITIONS 识别为 YYYYMMDD；
        2. 单键分区遭遇 INSERT OVERWRITE 不支持 -> 自动降级 ACID DELETE + INSERT INTO；
        3. 紧接着遭遇 Stargate Code=20014 静态分区不存在 -> 自动 ADD PARTITION（含 IF NOT EXISTS 降级）后重放成功；
        4. 多键 CRUD 分区表遭遇 Code=11340 -> 自动 SET hive.crud.dynamic.partition=true 并切纯动态分区重放成功。
        """
        from backend.audit import AuditService
        from backend.service import ToolkitService

        state = {
            "t_sv_partitions": {"20260301"},
            "t_sv_rows": {"20260301": 5},
            "crud_dyn_enabled": False,
            "t_multi_rows": {"20260301": 4},
            "executed": [],
        }

        class FakeInceptorConn:
            def execute_query(self, sql: str, max_rows: int = 500):
                _ = max_rows
                s = sql.strip()
                up = s.upper()
                state["executed"].append(s)

                if up == "SELECT CURRENT_DATABASE()":
                    return [("dw",)]
                if up.startswith("SELECT VERSION()"):
                    return [("Inceptor 9.3.1",)]
                if up.startswith("SHOW TABLES IN "):
                    return [("t_sv",), ("t_multi",)]
                if up.startswith("DESCRIBE FORMATTED ") and "T_SV" in up:
                    return [
                        ("# col_name", "data_type", "comment"),
                        ("id", "bigint", ""),
                        ("amt", "decimal(18,2)", ""),
                        ("# Single Value Partition Information", "", ""),
                        ("# col_name", "data_type", "comment"),
                        ("biz_dt", "varchar(10)", "业务日期"),
                        ("# Detailed Table Information", "", ""),
                        ("Table Type:", "MANAGED_TABLE", ""),
                        ("Table Parameters:", "", ""),
                        ("", "shiva.table.name", "dw.t_sv"),
                    ]
                if up.startswith("DESCRIBE FORMATTED ") and "T_MULTI" in up:
                    return [
                        ("# col_name", "data_type", "comment"),
                        ("id", "bigint", ""),
                        ("# Partition Information", "", ""),
                        ("# col_name", "data_type", "comment"),
                        ("biz_dt", "varchar(8)", ""),
                        ("org_cd", "varchar(8)", ""),
                        ("# Detailed Table Information", "", ""),
                        ("Table Type:", "MANAGED_TABLE", ""),
                        ("Table Parameters:", "", ""),
                        ("", "transactional", "true"),
                    ]
                if up.startswith("SHOW CREATE TABLE "):
                    return []
                if up.startswith("SHOW PARTITIONS ") and "T_SV" in up:
                    return [(f"biz_dt={p}",) for p in sorted(state["t_sv_partitions"])]
                if up.startswith("SHOW PARTITIONS ") and "T_MULTI" in up:
                    return [("biz_dt=20260301/org_cd=01",)]
                if up.startswith("SELECT COUNT(1) FROM ") and "T_SV" in up:
                    if "'20260301'" in s:
                        return [(state["t_sv_rows"].get("20260301", 0),)]
                    if "'20260302'" in s:
                        return [(state["t_sv_rows"].get("20260302", 0),)]
                    return [(0,)]
                if up.startswith("SELECT COUNT(1) FROM ") and "T_MULTI" in up:
                    if "'20260301'" in s:
                        return [(state["t_multi_rows"].get("20260301", 0),)]
                    if "'20260302'" in s:
                        return [(state["t_multi_rows"].get("20260302", 0),)]
                    return [(0,)]
                if up.startswith("SET HIVE.CRUD.DYNAMIC.PARTITION=TRUE"):
                    state["crud_dyn_enabled"] = True
                    return []
                if up.startswith("SET "):
                    return []
                if up.startswith("DELETE FROM ") and "T_SV" in up:
                    if "'20260302'" in s:
                        state["t_sv_rows"]["20260302"] = 0
                    return []
                if up.startswith("DELETE FROM ") and "T_MULTI" in up:
                    if "'20260302'" in s:
                        state["t_multi_rows"]["20260302"] = 0
                    return []
                if up.startswith("ALTER TABLE ") and "ADD IF NOT EXISTS PARTITION" in up:
                    raise RuntimeError("ParseException: IF NOT EXISTS not supported in this dialect")
                if up.startswith("ALTER TABLE ") and "ADD PARTITION" in up and "'20260302'" in s:
                    state["t_sv_partitions"].add("20260302")
                    return []
                if up.startswith("INSERT OVERWRITE TABLE ") and "T_SV" in up:
                    raise RuntimeError("INSERT OVERWRITE is not supported on Holodesk transactional table")
                if up.startswith("INSERT INTO TABLE ") and "T_SV" in up:
                    if "20260302" not in state["t_sv_partitions"]:
                        raise RuntimeError("Code=20014 STARGATE_NONEXIST_STATIC_PARTITION: non-existence partiton")
                    state["t_sv_rows"]["20260302"] = state["t_sv_rows"]["20260301"]
                    return []
                if up.startswith("INSERT INTO TABLE ") and "T_MULTI" in up:
                    if not state["crud_dyn_enabled"] or "`biz_dt`='20260302'" in s:
                        raise RuntimeError("Code=11340 hive.crud.dynamic.partition must be true for CRUD dynamic partition")
                    state["t_multi_rows"]["20260302"] = state["t_multi_rows"]["20260301"]
                    return []
                return []

            def close(self) -> None:
                pass

        fake_prof = type(
            "FakeInceptorProf",
            (),
            {
                "id": "conn_inceptor_fake",
                "name": "星环测试库",
                "db_type": "INCEPTOR",
                "host": "10.0.0.88",
                "port": 10000,
                "dbname": "dw",
                "username": "etl",
                "default_schema": "dw",
            },
        )()

        import contextlib

        orig_require = self.ctx.connection_hub.require_profile
        orig_ro_session = self.ctx.connection_hub.readonly_session
        orig_rw_session = getattr(self.ctx.connection_hub, "session", None)

        def patched_require(cid: str):
            if cid == "conn_inceptor_fake":
                return fake_prof
            return orig_require(cid)

        @contextlib.contextmanager
        def patched_ro_session(cid: str, timeout_sec: int = 30):
            if cid == "conn_inceptor_fake":
                yield FakeInceptorConn()
                return
            with orig_ro_session(cid, timeout_sec=timeout_sec) as raw:
                yield raw

        @contextlib.contextmanager
        def patched_rw_session(cid: str, timeout_sec: int = 120):
            if cid == "conn_inceptor_fake":
                yield FakeInceptorConn()
                return
            if orig_rw_session is not None:
                with orig_rw_session(cid, timeout_sec=timeout_sec) as raw:
                    yield raw
                return
            raise RuntimeError("No writable session for non-fake connection")

        self.ctx.connection_hub.require_profile = patched_require
        self.ctx.connection_hub.readonly_session = patched_ro_session
        self.ctx.connection_hub.session = patched_rw_session
        try:
            svc = ToolkitService(self.ctx)
            plan = svc.plan_copy_date(
                {
                    "connection_id": "conn_inceptor_fake",
                    "selected_tables": ["dw.t_sv", "dw.t_multi"],
                    "date_column": " `biz_dt` ",
                    "source_date": "2026-03-01",
                    "target_date": "2026-03-02",
                }
            )
            self.assertEqual(plan["summary"]["blocked"], 0)
            self.assertEqual(plan["summary"]["executable"], 2)
            by_fq = {t["fq_name"]: t for t in plan["tables"]}
            self.assertEqual(by_fq["dw.t_sv"]["detected_date_format"], "YYYYMMDD")
            self.assertTrue(by_fq["dw.t_sv"]["is_date_column_partition_key"])
            self.assertEqual(by_fq["dw.t_sv"]["storage_engine"], "HOLODESK")
            self.assertTrue(by_fq["dw.t_multi"]["is_date_column_partition_key"])

            ex = svc.execute_copy_date(
                {
                    "connection_id": "conn_inceptor_fake",
                    "selected_tables": ["dw.t_sv", "dw.t_multi"],
                    "date_column": "biz_dt",
                    "source_date": "2026-03-01",
                    "target_date": "2026-03-02",
                }
            )
        finally:
            self.ctx.connection_hub.require_profile = orig_require
            self.ctx.connection_hub.readonly_session = orig_ro_session
            if orig_rw_session is None:
                delattr(self.ctx.connection_hub, "session")
            else:
                self.ctx.connection_hub.session = orig_rw_session

        self.assertEqual(ex["status"], "SUCCESS")
        self.assertEqual(ex["summary"]["succeeded_tables"], 2)
        self.assertEqual(ex["summary"]["total_added_partitions"], 1)
        self.assertEqual(ex["summary"]["total_inserted_rows"], 9)

        audit = AuditService(self.ctx.store)
        detail = audit.get_run_detail(ex["run_id"])
        self.assertTrue(detail["digest_valid"])
        act_types = [it["action_type"] for it in detail["items"]]
        self.assertIn("INSERT_OVERWRITE_RECOVER", act_types)
        self.assertIn("INSERT_RECOVER", act_types)
        self.assertIn("ADD_PARTITION_FALLBACK", act_types)
        self.assertIn("ADD_PARTITION", act_types)
        self.assertIn("VERIFY_COUNT", act_types)

    def test_suggest_date_columns_boosts_partition_keys_and_varchar_names(self) -> None:
        from backend.service import ToolkitService

        orig_get_meta = self.ctx.metadata_hub.get_table_metadata

        def fake_get_meta(cid: str, sch: str, tbl: str):
            if tbl == "fact_inceptor_part":
                return {
                    "columns": [
                        {"column_name": "acct_no", "data_type": "varchar(32)"},
                        {"column_name": "create_time", "data_type": "timestamp"},
                        {"column_name": "sjrq", "data_type": "varchar(20)"},
                    ],
                    "partition_keys": ["sjrq"],
                    "raw_ddl": (
                        "CREATE TABLE dw.fact_inceptor_part (acct_no varchar(32), create_time timestamp) "
                        "PARTITIONED BY (sjrq varchar(20), dw_snsh_dt varchar(8)) STORED AS HOLODESK"
                    ),
                }
            return orig_get_meta(cid, sch, tbl)

        self.ctx.metadata_hub.get_table_metadata = fake_get_meta
        try:
            svc = ToolkitService(self.ctx)
            res = svc.suggest_date_columns("conn_demo_sqlite", ["dw.fact_inceptor_part"])
        finally:
            self.ctx.metadata_hub.get_table_metadata = orig_get_meta

        self.assertTrue(res["ok"])
        sugs = res["suggestions"]
        by_name = {s["column_name"]: s for s in sugs}
        # 分区键 sjrq 与仅出现在 raw_ddl 中的分区键 dw_snsh_dt 均被召回并标记 is_partition_key=True，且排在普通时间列之前
        self.assertIn("sjrq", by_name)
        self.assertTrue(by_name["sjrq"]["is_partition_key"])
        self.assertIn("dw_snsh_dt", by_name)
        self.assertTrue(by_name["dw_snsh_dt"]["is_partition_key"])
        self.assertEqual(by_name["dw_snsh_dt"]["data_type"], "varchar(8)")
        self.assertTrue(sugs[0]["is_partition_key"])

    def test_inceptor_error_10221_acidoutputformat_after_20014_add_partition_and_multiday_memory(self) -> None:
        """精确复现真实星环集群连环异常：
        未显式标注 transactional=true 的 ORC 表在集群开启 ACID 事务管理器时：
        Day 1 (2026-08-01):
          1) INSERT OVERWRITE -> Code=20014 静态分区不存在 -> 自愈 ADD IF NOT EXISTS PARTITION;
          2) 重放 INSERT OVERWRITE -> [SQLSTATE=42000, Code=10221] INSERT OVERWRITE not allowed on table with OutputFormat that implements AcidOutputFormat while transaction manager that supports ACID is in use -> 自愈 ACID DELETE + INSERT INTO;
          3) INSERT INTO 遭遇 Code=20132 transaction.type -> 自愈 SET transaction.type=inceptor -> 写入成功；
        Day 2 (2026-08-02):
          直接复用记忆的 ACID DELETE + ADD_PARTITION + INSERT INTO，零报错一次通过！
        """
        import contextlib

        from backend.audit import AuditService
        from backend.service import ToolkitService

        state = {
            "partitions": {"2025-12-31"},
            "rows": {"2025-12-31": 6},
            "txn_type_on": False,
            "overwrite_attempts": 0,
        }

        class FakeBrskInceptorConn:
            def execute_query(self, sql: str, max_rows: int = 500):
                _ = max_rows
                s = sql.strip()
                up = s.upper()

                if up == "SELECT CURRENT_DATABASE()":
                    return [("brsk_data",)]
                if up.startswith("SELECT VERSION()"):
                    return [("Inceptor 9.3.1",)]
                if up.startswith("SHOW TABLES IN "):
                    return [("brsk_crdt_sngl_cust_indx_info_rd_s",)]
                if up.startswith("DESCRIBE FORMATTED "):
                    # 刻意不返回 transactional=true，也不返回 AcidOutputFormat，模拟集群级隐式开启 ACID 事务管理器
                    return [
                        ("# col_name", "data_type", "comment"),
                        ("seq_no", "string", ""),
                        ("entpr_nm", "string", ""),
                        ("cust_no", "string", ""),
                        ("# Partition Information", "", ""),
                        ("# col_name", "data_type", "comment"),
                        ("dw_snsh_dt", "date", ""),
                        ("# Detailed Table Information", "", ""),
                        ("Table Type:", "MANAGED_TABLE", ""),
                        ("# Storage Information", "", ""),
                        ("OutputFormat:", "io.transwarp.inceptor.orc.OrcOutputFormat", ""),
                    ]
                if up.startswith("SHOW CREATE TABLE "):
                    return []
                if up.startswith("SHOW PARTITIONS "):
                    return [(f"dw_snsh_dt={p}",) for p in sorted(state["partitions"])]
                if up.startswith("SELECT COUNT(1) FROM "):
                    for dt_k in ("2025-12-31", "2026-08-01", "2026-08-02"):
                        if dt_k in s:
                            return [(state["rows"].get(dt_k, 0),)]
                    return [(0,)]
                if up == "SET TRANSACTION.TYPE=INCEPTOR":
                    state["txn_type_on"] = True
                    return []
                if up.startswith("SET "):
                    return []
                if up.startswith("ALTER TABLE ") and "ADD IF NOT EXISTS PARTITION" in up:
                    for dt_k in ("2026-08-01", "2026-08-02"):
                        if dt_k in s:
                            state["partitions"].add(dt_k)
                    return []
                if up.startswith("INSERT OVERWRITE TABLE "):
                    state["overwrite_attempts"] += 1
                    for dt_k in ("2026-08-01", "2026-08-02"):
                        if dt_k in s and dt_k not in state["partitions"]:
                            raise RuntimeError("Code=20014: non-existence partiton")
                    raise RuntimeError(
                        "星环 Inceptor 执行异常 [SQLSTATE=42000, Code=10221] COMPILE FAILED "
                        "Semantic error [Error 10221] INSERT OVERWRITE not allowed on table with OutputFormat "
                        "that implements AcidOutputFormat while transaction manager that supports ACID is in use"
                    )
                if up.startswith("DELETE FROM "):
                    for dt_k in ("2026-08-01", "2026-08-02"):
                        if dt_k in s:
                            state["rows"][dt_k] = 0
                    return []
                if up.startswith("INSERT INTO TABLE "):
                    if not state["txn_type_on"]:
                        raise RuntimeError("Code=20132: Please SET transaction.type=inceptor before CRUD insert")
                    for dt_k in ("2026-08-01", "2026-08-02"):
                        if dt_k in s:
                            if dt_k not in state["partitions"]:
                                raise RuntimeError("Code=20014: non-existence partiton")
                            state["rows"][dt_k] = state["rows"]["2025-12-31"]
                    return []
                return []

            def close(self) -> None:
                pass

        fake_prof = type(
            "FakeBrskProf",
            (),
            {
                "id": "conn_brsk_inc",
                "name": "星环风险库",
                "db_type": "INCEPTOR",
                "host": "10.0.0.99",
                "port": 10000,
                "dbname": "brsk_data",
                "username": "etl",
                "default_schema": "brsk_data",
            },
        )()

        orig_require = self.ctx.connection_hub.require_profile
        orig_ro = self.ctx.connection_hub.readonly_session
        orig_rw = getattr(self.ctx.connection_hub, "session", None)

        def patched_require(cid: str):
            return fake_prof if cid == "conn_brsk_inc" else orig_require(cid)

        @contextlib.contextmanager
        def patched_ro(cid: str, timeout_sec: int = 30):
            if cid == "conn_brsk_inc":
                yield FakeBrskInceptorConn()
                return
            with orig_ro(cid, timeout_sec=timeout_sec) as raw:
                yield raw

        @contextlib.contextmanager
        def patched_rw(cid: str, timeout_sec: int = 120):
            if cid == "conn_brsk_inc":
                yield FakeBrskInceptorConn()
                return
            if orig_rw is not None:
                with orig_rw(cid, timeout_sec=timeout_sec) as raw:
                    yield raw
                return
            raise RuntimeError("No writable session")

        self.ctx.connection_hub.require_profile = patched_require
        self.ctx.connection_hub.readonly_session = patched_ro
        self.ctx.connection_hub.session = patched_rw
        try:
            svc = ToolkitService(self.ctx)
            ex = svc.execute_copy_date(
                {
                    "connection_id": "conn_brsk_inc",
                    "selected_tables": ["brsk_data.brsk_crdt_sngl_cust_indx_info_rd_s"],
                    "date_column": "dw_snsh_dt",
                    "source_date": "2025-12-31",
                    "target_date": "2026-08-01..2026-08-02",
                }
            )
        finally:
            self.ctx.connection_hub.require_profile = orig_require
            self.ctx.connection_hub.readonly_session = orig_ro
            if orig_rw is None:
                delattr(self.ctx.connection_hub, "session")
            else:
                self.ctx.connection_hub.session = orig_rw

        self.assertEqual(ex["status"], "SUCCESS", ex)
        self.assertEqual(ex["summary"]["succeeded_tables"], 1)
        self.assertEqual(ex["summary"]["total_inserted_rows"], 12)
        self.assertEqual(state["rows"].get("2026-08-01"), 6)
        self.assertEqual(state["rows"].get("2026-08-02"), 6)
        # Day 1 尝试 2 次 OVERWRITE (先 20014 再 10221)，Day 2 记忆后 0 次尝试 OVERWRITE！
        self.assertEqual(state["overwrite_attempts"], 2)

        audit = AuditService(self.ctx.store)
        detail = audit.get_run_detail(ex["run_id"])
        self.assertTrue(detail["digest_valid"])
        day2_acts = [it["action_type"] for it in detail["items"] if it["target_date"] == "2026-08-02"]
        self.assertNotIn("INSERT_OVERWRITE", day2_acts)
        self.assertNotIn("INSERT_OVERWRITE_RECOVER", day2_acts)
        self.assertIn("DELETE", day2_acts)
        self.assertIn("ADD_PARTITION", day2_acts)
        self.assertIn("INSERT", day2_acts)

    def test_inceptor_resilience_isolation_retry_fallback_guard_verify_graceful_and_heartbeat(self) -> None:
        """端到端覆盖星环 Inceptor 核心韧性改造全链路：
        1) plan() 源日计数超时绝不误判为 SKIP(0行)，且自动换连接继续巡检后续表；
        2) execute() 单表 inspect_table / count_rows_for_date 失败在单表 try 内隔离，不中止同批次健康表；
        3) 瞬态 LockException 退避重试 + 断连 TimeoutError 触发 DAY_RETRY（先重跑 DELETE 再 INSERT，绝不盲目重复 INSERT INTO）；
        4) fallback_sql 在 TimeoutError / LockException 时绝不误触发；
        5) 跨引擎表（ORC_ACID -> HIVE_NON_ACID）切换自动重建干净会话，不泄漏 transaction.type；
        6) VERIFY_COUNT 在 auto 模式下超时记录 WARNING 并估算行数，off 模式跳过，always 模式严格失败；
        7) progress_cb 持续刷新 LIVE_PROGRESS_STORE 实时 HS2 状态，readonly timeout 移除 60s 硬顶。
        """
        import contextlib
        from unittest import mock

        from backend.audit import AuditService
        from backend.service import ToolkitService
        import backend.tools.copy_date as copy_date_mod

        state: Dict[str, Any] = {
            "ro_timeouts": [],
            "rw_timeouts": [],
            "rw_opened": 0,
            "t_acid_del_attempts": 0,
            "t_acid_ins_attempts": 0,
            "t_acid_verify_attempts": 0,
            "t_acid_rows": {"20260301": 5, "20260302": 0},
            "t_non_acid_rows": {"20260301": 4, "20260302": 0},
            "t_non_acid_saw_txn_type": False,
            "t_range_trunc_attempts": 0,
            "t_range_del_called": 0,
            "t_range_rows": {"20260301": 3, "20260302": 0},
            "plan_count_fail_once": True,
            "hb_seen_stage": "",
        }

        class _ResilientInceptorConn:
            def __init__(self, cid: int) -> None:
                self.cid = cid
                self.is_broken = False
                self.txn_type_set = False

            def execute_statement(self, sql: str, *, timeout_sec=None, cancel_event=None, progress_cb=None) -> None:
                _ = (timeout_sec, cancel_event)
                if callable(progress_cb):
                    progress_cb({"state": "RUNNING", "elapsed_sec": 42})
                self.execute_query(sql, max_rows=1)

            def execute_query(self, sql: str, max_rows: int = 500, *, timeout_sec=None, cancel_event=None, progress_cb=None):
                _ = (max_rows, timeout_sec, cancel_event)
                if callable(progress_cb):
                    progress_cb({"state": "RUNNING", "elapsed_sec": 42})
                s = sql.strip()
                up = s.upper()
                if up == "SELECT CURRENT_DATABASE()":
                    return [("dw",)]
                if up.startswith("SELECT VERSION()"):
                    return [("Inceptor 9.3.1",)]
                if up.startswith("SHOW TABLES IN "):
                    return [("t_bad_inspect",), ("t_acid",), ("t_non_acid",), ("t_range_fb",)]
                if up.startswith("DESCRIBE FORMATTED "):
                    if "T_BAD_INSPECT" in up:
                        self.is_broken = True
                        raise TimeoutError("DESCRIBE timed out on t_bad_inspect")
                    if "T_ACID" in up:
                        return [
                            ("# col_name", "data_type", "comment"),
                            ("id", "bigint", ""),
                            ("biz_dt", "varchar(8)", ""),
                            ("# Detailed Table Information", "", ""),
                            ("Table Type:", "MANAGED_TABLE", ""),
                            ("Table Parameters:", "", ""),
                            ("", "transactional", "true"),
                        ]
                    if "T_NON_ACID" in up:
                        return [
                            ("# col_name", "data_type", "comment"),
                            ("id", "bigint", ""),
                            ("# Partition Information", "", ""),
                            ("# col_name", "data_type", "comment"),
                            ("biz_dt", "varchar(8)", ""),
                            ("# Detailed Table Information", "", ""),
                            ("Table Type:", "MANAGED_TABLE", ""),
                        ]
                    if "T_RANGE_FB" in up:
                        return [
                            ("# col_name", "data_type", "comment"),
                            ("id", "bigint", ""),
                            ("biz_dt", "varchar(8)", ""),
                            ("# Detailed Table Information", "", ""),
                            ("Table Type:", "MANAGED_TABLE", ""),
                            ("Table Parameters:", "", ""),
                            ("", "shiva.table.name", "dw.t_range_fb"),
                        ]
                if up.startswith("SHOW CREATE TABLE "):
                    if "T_RANGE_FB" in up:
                        return [
                            (
                                "CREATE TABLE `dw`.`t_range_fb` (`id` bigint, `biz_dt` varchar(8)) "
                                "PARTITIONED BY RANGE (`biz_dt`) ("
                                "PARTITION `p_20260301` VALUES LESS THAN ('20260302'),"
                                "PARTITION `p_20260302` VALUES LESS THAN ('20260303')"
                                ") STORED AS HOLODESK",
                            )
                        ]
                    return []
                if up.startswith("SHOW PARTITIONS ") and "T_NON_ACID" in up:
                    return [("biz_dt=20260301",)]
                if up.startswith("SET TRANSACTION.TYPE="):
                    self.txn_type_set = True
                    return []
                if up.startswith("SET "):
                    return []
                if up.startswith("SELECT COUNT(1) FROM "):
                    if "T_ACID" in up and "'20260301'" in s:
                        if state["plan_count_fail_once"]:
                            state["plan_count_fail_once"] = False
                            self.is_broken = True
                            raise TimeoutError("plan count timed out")
                        return [(state["t_acid_rows"]["20260301"],)]
                    if "T_ACID" in up and "'20260302'" in s:
                        state["t_acid_verify_attempts"] += 1
                        self.is_broken = True
                        raise TimeoutError("verify count timed out after insert")
                    if "T_NON_ACID" in up:
                        if "'20260301'" in s:
                            return [(state["t_non_acid_rows"]["20260301"],)]
                        return [(state["t_non_acid_rows"].get("20260302", 0),)]
                    if "T_RANGE_FB" in up:
                        if "'20260301'" in s:
                            return [(state["t_range_rows"]["20260301"],)]
                        return [(state["t_range_rows"].get("20260302", 0),)]
                    return [(0,)]
                if up.startswith("DELETE FROM ") and "T_ACID" in up:
                    state["t_acid_del_attempts"] += 1
                    if state["t_acid_del_attempts"] == 1:
                        raise RuntimeError("LockException: could not acquire lock on dw.t_acid")
                    state["t_acid_rows"]["20260302"] = 0
                    return []
                if up.startswith("INSERT INTO ") and "T_ACID" in up:
                    state["t_acid_ins_attempts"] += 1
                    if state["t_acid_ins_attempts"] == 1:
                        # 模拟首轮 INSERT 断连超时 -> 必须重连并走 DAY_RETRY（先重跑 DELETE 再 INSERT）
                        self.is_broken = True
                        raise TimeoutError("HS2 insert timed out")
                    # 校验 LIVE_PROGRESS_STORE 已被 HS2 progress_cb 刷新
                    prog_now = copy_date_mod.LIVE_PROGRESS_STORE.get("tsk_inc_resilience")
                    if prog_now and not state["hb_seen_stage"] and "HS2" in str(prog_now.get("active_stage") or ""):
                        state["hb_seen_stage"] = str(prog_now.get("active_stage") or "")
                    state["t_acid_rows"]["20260302"] += state["t_acid_rows"]["20260301"]
                    return []
                if up.startswith("INSERT OVERWRITE TABLE ") and "T_NON_ACID" in up:
                    if self.txn_type_set:
                        state["t_non_acid_saw_txn_type"] = True
                    state["t_non_acid_rows"]["20260302"] = state["t_non_acid_rows"]["20260301"]
                    return []
                if up.startswith("TRUNCATE TABLE ") and "T_RANGE_FB" in up:
                    state["t_range_trunc_attempts"] += 1
                    if state["t_range_trunc_attempts"] == 1:
                        # 瞬态锁争用绝不可误触发 fallback_sql DELETE，应直接重试 TRUNCATE 成功
                        raise RuntimeError("LockException: table currently locked")
                    state["t_range_rows"]["20260302"] = 0
                    return []
                if up.startswith("DELETE FROM ") and "T_RANGE_FB" in up:
                    state["t_range_del_called"] += 1
                    return []
                if up.startswith("INSERT INTO ") and "T_RANGE_FB" in up:
                    state["t_range_rows"]["20260302"] = state["t_range_rows"]["20260301"]
                    return []
                return []

            def close(self) -> None:
                pass

        fake_prof = type(
            "FakeResProf",
            (),
            {
                "id": "conn_inc_res",
                "name": "星环韧性测试库",
                "db_type": "INCEPTOR",
                "host": "10.0.0.77",
                "port": 10000,
                "dbname": "dw",
                "username": "etl",
                "default_schema": "dw",
            },
        )()

        orig_require = self.ctx.connection_hub.require_profile
        orig_ro = self.ctx.connection_hub.readonly_session
        orig_rw = getattr(self.ctx.connection_hub, "session", None)

        @contextlib.contextmanager
        def patched_ro(cid: str, timeout_sec: int = 30):
            if cid == "conn_inc_res":
                state["ro_timeouts"].append(timeout_sec)
                yield _ResilientInceptorConn(900)
                return
            with orig_ro(cid, timeout_sec=timeout_sec) as raw:
                yield raw

        @contextlib.contextmanager
        def patched_rw(cid: str, timeout_sec: int = 120):
            if cid == "conn_inc_res":
                state["rw_timeouts"].append(timeout_sec)
                state["rw_opened"] += 1
                yield _ResilientInceptorConn(state["rw_opened"])
                return
            if orig_rw is not None:
                with orig_rw(cid, timeout_sec=timeout_sec) as raw:
                    yield raw
                return
            raise RuntimeError("No writable session")

        self.ctx.connection_hub.require_profile = lambda cid: fake_prof if cid == "conn_inc_res" else orig_require(cid)
        self.ctx.connection_hub.readonly_session = patched_ro
        self.ctx.connection_hub.session = patched_rw
        try:
            svc = ToolkitService(self.ctx)
            with mock.patch.object(copy_date_mod, "_RETRY_BASE_DELAYS", (0.001, 0.001)), mock.patch.object(
                copy_date_mod, "_RETRY_JITTER_MAX", 0.0
            ):
                # 1) plan(): t_acid 计数超时 -> WARNING（绝不误判为 SKIP），且 ro_timeout=240（不截断在 60s）
                plan = svc.plan_copy_date(
                    {
                        "connection_id": "conn_inc_res",
                        "selected_tables": ["dw.t_acid", "dw.t_non_acid"],
                        "date_column": "biz_dt",
                        "source_date": "2026-03-01",
                        "target_date": "2026-03-02",
                        "options": {"timeout_sec": 240, "concurrency": 1},
                    }
                )
                self.assertTrue(all(t == 240 for t in state["ro_timeouts"]), msg=f"RO timeout capped: {state['ro_timeouts']}")
                by_fq_p = {t["fq_name"]: t for t in plan["tables"]}
                self.assertEqual(by_fq_p["dw.t_acid"]["status"], "WARNING")
                self.assertEqual(by_fq_p["dw.t_acid"]["source_row_count"], -1)
                self.assertTrue(any("源日行数探测超时或断连" in w for w in by_fq_p["dw.t_acid"]["warnings"]))
                self.assertEqual(by_fq_p["dw.t_non_acid"]["status"], "READY")

                # 2) execute(): t_bad_inspect 失败隔离 + t_acid(锁重试+DAY_RETRY+auto复核超时WARNING) + t_non_acid(跨引擎换会话) + t_range_fb(fallback守卫)
                ex = svc.execute_copy_date(
                    {
                        "connection_id": "conn_inc_res",
                        "selected_tables": ["dw.t_bad_inspect", "dw.t_acid", "dw.t_non_acid", "dw.t_range_fb"],
                        "date_column": "biz_dt",
                        "source_date": "2026-03-01",
                        "target_date": "2026-03-02",
                        "options": {
                            "timeout_sec": 600,
                            "concurrency": 1,
                            "continue_on_error": True,
                            "verify_rowcount": "auto",
                            "retry_transient": True,
                            "max_retries": 2,
                        },
                    },
                    task_id="tsk_inc_resilience",
                )

                # 3) verify_rowcount="off" 跳过 VERIFY_COUNT；verify_rowcount="always" 复核超时严格失败
                state["t_acid_verify_attempts"] = 0
                state["t_acid_del_attempts"] = 10
                state["t_acid_ins_attempts"] = 10
                ex_off = svc.execute_copy_date(
                    {
                        "connection_id": "conn_inc_res",
                        "selected_tables": ["dw.t_acid"],
                        "date_column": "biz_dt",
                        "source_date": "2026-03-01",
                        "target_date": "2026-03-02",
                        "options": {"verify_rowcount": "off", "concurrency": 1},
                    }
                )
                ex_always = svc.execute_copy_date(
                    {
                        "connection_id": "conn_inc_res",
                        "selected_tables": ["dw.t_acid"],
                        "date_column": "biz_dt",
                        "source_date": "2026-03-01",
                        "target_date": "2026-03-02",
                        "options": {"verify_rowcount": "always", "concurrency": 1},
                    }
                )
        finally:
            self.ctx.connection_hub.require_profile = orig_require
            self.ctx.connection_hub.readonly_session = orig_ro
            if orig_rw is None:
                delattr(self.ctx.connection_hub, "session")
            else:
                self.ctx.connection_hub.session = orig_rw

        # 校验 RO 上限 300s 与 RW 完整 600s
        self.assertIn(300, state["ro_timeouts"])
        self.assertIn(600, state["rw_timeouts"])

        # 校验结果：t_bad_inspect 失败但不影响后 3 张表全部成功
        self.assertEqual(ex["status"], "PARTIAL", msg=ex)
        by_fq = {t["fq_name"]: t for t in ex["tables"]}
        self.assertEqual(by_fq["dw.t_bad_inspect"]["status"], "FAILED")
        self.assertEqual(by_fq["dw.t_acid"]["status"], "SUCCESS")
        self.assertEqual(by_fq["dw.t_acid"]["inserted_rows"], 5)  # auto 复核超时按源日估算且不重复写入
        self.assertEqual(state["t_acid_rows"]["20260302"], 5)
        self.assertGreaterEqual(state["t_acid_del_attempts"], 3)  # 第1次锁失败 + 第2次成功 + DAY_RETRY 重跑 DELETE
        self.assertEqual(by_fq["dw.t_non_acid"]["status"], "SUCCESS")
        self.assertFalse(state["t_non_acid_saw_txn_type"], msg="切换 ORC_ACID -> HIVE_NON_ACID 必须重连，绝不泄漏 transaction.type")
        self.assertEqual(by_fq["dw.t_range_fb"]["status"], "SUCCESS")
        self.assertEqual(state["t_range_trunc_attempts"], 2)
        self.assertEqual(state["t_range_del_called"], 0, msg="LockException 绝不可误触发 TRUNCATE 的 fallback_sql DELETE")
        self.assertIn("HS2 RUNNING (42s)", state["hb_seen_stage"])

        # 校验审计明细包含重试与 VERIFY_COUNT WARNING
        audit = AuditService(self.ctx.store)
        det = audit.get_run_detail(ex["run_id"])
        self.assertTrue(det["digest_valid"])
        acts = [(it["action_type"], it["status"]) for it in det["items"]]
        self.assertIn(("DELETE_RETRY", "SKIPPED"), acts)
        self.assertIn(("DAY_RETRY", "SKIPPED"), acts)
        self.assertIn(("TRUNCATE_PARTITION_RETRY", "SKIPPED"), acts)
        self.assertIn(("VERIFY_COUNT", "WARNING"), acts)

        # verify_rowcount="off" 成功且不执行 VERIFY_COUNT；"always" 严格失败
        self.assertEqual(ex_off["status"], "SUCCESS")
        self.assertEqual(state["t_acid_verify_attempts"], 1)  # 仅 ex_always 执行了 1 次
        self.assertEqual(ex_always["status"], "FAILED")

    def test_inceptor_never_blindly_retries_non_idempotent_insert_without_cleanup(self) -> None:
        """当当日计划仅有 ADD_PARTITION + INSERT（无 DELETE/TRUNCATE 清理步骤）时，INSERT 失败绝不可盲目重试造成重复写入."""
        import contextlib
        from unittest import mock

        from backend.service import ToolkitService
        import backend.tools.copy_date as copy_date_mod

        ins_calls = {"n": 0}

        class _AddOnlyRangeConn:
            def execute_query(self, sql: str, max_rows: int = 500):
                _ = max_rows
                up = sql.strip().upper()
                if up == "SELECT CURRENT_DATABASE()":
                    return [("dw",)]
                if up.startswith("SELECT VERSION()"):
                    return [("Inceptor 9.3.1",)]
                if up.startswith("SHOW TABLES IN "):
                    return [("t_add_only",)]
                if up.startswith("DESCRIBE FORMATTED "):
                    return [
                        ("# col_name", "data_type", "comment"),
                        ("id", "bigint", ""),
                        ("biz_dt", "varchar(8)", ""),
                        ("# Detailed Table Information", "", ""),
                        ("Table Type:", "MANAGED_TABLE", ""),
                        ("Table Parameters:", "", ""),
                        ("", "shiva.table.name", "dw.t_add_only"),
                    ]
                if up.startswith("SHOW CREATE TABLE "):
                    return [
                        (
                            "CREATE TABLE `dw`.`t_add_only` (`id` bigint, `biz_dt` varchar(8)) "
                            "PARTITIONED BY RANGE (`biz_dt`) ("
                            "PARTITION `p_20260301` VALUES LESS THAN ('20260302')"
                            ") STORED AS HOLODESK",
                        )
                    ]
                if up.startswith("SELECT COUNT(1)"):
                    return [(3,)]
                if up.startswith("ALTER TABLE ") and "ADD PARTITION" in up:
                    return []
                if up.startswith("INSERT INTO "):
                    ins_calls["n"] += 1
                    raise TimeoutError("insert timed out after partial write")
                return []

            def close(self) -> None:
                pass

        fake_prof = type(
            "FakeAddProf",
            (),
            {
                "id": "conn_inc_add",
                "name": "星环防重测试库",
                "db_type": "INCEPTOR",
                "host": "10.0.0.78",
                "port": 10000,
                "dbname": "dw",
                "username": "etl",
                "default_schema": "dw",
            },
        )()

        orig_require = self.ctx.connection_hub.require_profile
        orig_ro = self.ctx.connection_hub.readonly_session
        orig_rw = getattr(self.ctx.connection_hub, "session", None)

        @contextlib.contextmanager
        def patched_ro(cid: str, timeout_sec: int = 30):
            if cid == "conn_inc_add":
                yield _AddOnlyRangeConn()
                return
            with orig_ro(cid, timeout_sec=timeout_sec) as raw:
                yield raw

        @contextlib.contextmanager
        def patched_rw(cid: str, timeout_sec: int = 120):
            if cid == "conn_inc_add":
                yield _AddOnlyRangeConn()
                return
            if orig_rw is not None:
                with orig_rw(cid, timeout_sec=timeout_sec) as raw:
                    yield raw
                return
            raise RuntimeError("No writable session")

        self.ctx.connection_hub.require_profile = lambda cid: fake_prof if cid == "conn_inc_add" else orig_require(cid)
        self.ctx.connection_hub.readonly_session = patched_ro
        self.ctx.connection_hub.session = patched_rw
        try:
            svc = ToolkitService(self.ctx)
            with mock.patch.object(copy_date_mod, "_RETRY_BASE_DELAYS", (0.001, 0.001)), mock.patch.object(
                copy_date_mod, "_RETRY_JITTER_MAX", 0.0
            ):
                ex = svc.execute_copy_date(
                    {
                        "connection_id": "conn_inc_add",
                        "selected_tables": ["dw.t_add_only"],
                        "date_column": "biz_dt",
                        "source_date": "2026-03-01",
                        "target_date": "2026-03-05",
                        "options": {"retry_transient": True, "max_retries": 2, "concurrency": 1},
                    }
                )
        finally:
            self.ctx.connection_hub.require_profile = orig_require
            self.ctx.connection_hub.readonly_session = orig_ro
            if orig_rw is None:
                delattr(self.ctx.connection_hub, "session")
            else:
                self.ctx.connection_hub.session = orig_rw

        self.assertEqual(ex["status"], "FAILED")
        self.assertEqual(ins_calls["n"], 1, msg="无清理步骤的裸 INSERT INTO 绝不可盲目重试！")

    def test_inceptor_cross_table_storage_engine_switch_reconnects_clean_session(self) -> None:
        """同一工作线程顺序执行 ORC_ACID（健康结束且设置了 SET transaction.type=inceptor）-> HIVE_NON_ACID 时，
        必须自动重连新会话，确保 transaction.type 绝不泄漏至非 ACID 表！"""
        import contextlib

        from backend.service import ToolkitService

        state: Dict[str, Any] = {
            "rw_opened": 0,
            "acid_cid": 0,
            "non_acid_cid": 0,
            "non_acid_saw_txn_type": False,
        }

        class _IsolationConn:
            def __init__(self, cid: int) -> None:
                self.cid = cid
                self.txn_type_set = False

            def execute_query(self, sql: str, max_rows: int = 500):
                _ = max_rows
                up = sql.strip().upper()
                if up == "SELECT CURRENT_DATABASE()":
                    return [("dw",)]
                if up.startswith("SELECT VERSION()"):
                    return [("Inceptor 9.3.1",)]
                if up.startswith("SHOW TABLES IN "):
                    return [("t1_acid",), ("t2_non_acid",)]
                if up.startswith("DESCRIBE FORMATTED "):
                    if "T1_ACID" in up:
                        return [
                            ("# col_name", "data_type", "comment"),
                            ("id", "bigint", ""),
                            ("biz_dt", "varchar(8)", ""),
                            ("# Detailed Table Information", "", ""),
                            ("Table Type:", "MANAGED_TABLE", ""),
                            ("Table Parameters:", "", ""),
                            ("", "transactional", "true"),
                        ]
                    return [
                        ("# col_name", "data_type", "comment"),
                        ("id", "bigint", ""),
                        ("# Partition Information", "", ""),
                        ("# col_name", "data_type", "comment"),
                        ("biz_dt", "varchar(8)", ""),
                        ("# Detailed Table Information", "", ""),
                        ("Table Type:", "MANAGED_TABLE", ""),
                    ]
                if up.startswith("SHOW CREATE TABLE "):
                    return []
                if up.startswith("SHOW PARTITIONS "):
                    return [("biz_dt=20260301",)]
                if up.startswith("SELECT COUNT(1)"):
                    return [(2,)]
                if up == "SET TRANSACTION.TYPE=INCEPTOR":
                    self.txn_type_set = True
                    return []
                if up.startswith("DELETE FROM ") and "T1_ACID" in up:
                    if not self.txn_type_set:
                        raise RuntimeError("Code=20132: Please SET transaction.type=inceptor")
                    return []
                if up.startswith("INSERT INTO ") and "T1_ACID" in up:
                    state["acid_cid"] = self.cid
                    return []
                if up.startswith("INSERT OVERWRITE TABLE ") and "T2_NON_ACID" in up:
                    state["non_acid_cid"] = self.cid
                    state["non_acid_saw_txn_type"] = self.txn_type_set
                    return []
                return []

            def close(self) -> None:
                pass

        fake_prof = type(
            "FakeIsoProf",
            (),
            {
                "id": "conn_inc_iso",
                "name": "星环跨引擎隔离测试",
                "db_type": "INCEPTOR",
                "host": "10.0.0.79",
                "port": 10000,
                "dbname": "dw",
                "username": "etl",
                "default_schema": "dw",
            },
        )()

        orig_require = self.ctx.connection_hub.require_profile
        orig_ro = self.ctx.connection_hub.readonly_session
        orig_rw = getattr(self.ctx.connection_hub, "session", None)

        @contextlib.contextmanager
        def patched_ro(cid: str, timeout_sec: int = 30):
            if cid == "conn_inc_iso":
                yield _IsolationConn(0)
                return
            with orig_ro(cid, timeout_sec=timeout_sec) as raw:
                yield raw

        @contextlib.contextmanager
        def patched_rw(cid: str, timeout_sec: int = 120):
            if cid == "conn_inc_iso":
                state["rw_opened"] += 1
                yield _IsolationConn(state["rw_opened"])
                return
            if orig_rw is not None:
                with orig_rw(cid, timeout_sec=timeout_sec) as raw:
                    yield raw
                return
            raise RuntimeError("No writable session")

        self.ctx.connection_hub.require_profile = lambda cid: fake_prof if cid == "conn_inc_iso" else orig_require(cid)
        self.ctx.connection_hub.readonly_session = patched_ro
        self.ctx.connection_hub.session = patched_rw
        try:
            svc = ToolkitService(self.ctx)
            ex = svc.execute_copy_date(
                {
                    "connection_id": "conn_inc_iso",
                    "selected_tables": ["dw.t1_acid", "dw.t2_non_acid"],
                    "date_column": "biz_dt",
                    "source_date": "2026-03-01",
                    "target_date": "2026-03-02",
                    "options": {"concurrency": 1},
                }
            )
        finally:
            self.ctx.connection_hub.require_profile = orig_require
            self.ctx.connection_hub.readonly_session = orig_ro
            if orig_rw is None:
                delattr(self.ctx.connection_hub, "session")
            else:
                self.ctx.connection_hub.session = orig_rw

        self.assertEqual(ex["status"], "SUCCESS", ex)
        self.assertEqual(state["acid_cid"], 1)
        self.assertEqual(state["non_acid_cid"], 2, msg="ORC_ACID -> HIVE_NON_ACID 必须打开新会话")
        self.assertFalse(state["non_acid_saw_txn_type"], msg="新会话绝不可携带上一表的 transaction.type=inceptor")

    def test_inceptor_retry_runs_backoff_before_reconnect_across_all_retry_paths(self) -> None:
        """验证 4 条重连重试路径（INSPECT_RETRY / COUNT_RETRY / DELETE_RETRY / DAY_RETRY）均严格先退避等待，再重连会话与重放 SET."""
        import contextlib
        from unittest import mock

        from backend.service import ToolkitService
        import backend.tools.copy_date as copy_date_mod

        timeline: List[str] = []
        counts = {"desc": 0, "src_cnt": 0, "del": 0, "ins": 0, "rw_open": 0}

        class _OrderCheckConn:
            def __init__(self, cid: int) -> None:
                self.cid = cid
                self.is_broken = False

            def execute_query(self, sql: str, max_rows: int = 500):
                _ = max_rows
                s = sql.strip()
                up = s.upper()
                if up == "SELECT CURRENT_DATABASE()":
                    return [("dw",)]
                if up.startswith("SELECT VERSION()"):
                    return [("Inceptor 9.3.1",)]
                if up.startswith("SHOW TABLES IN "):
                    return [("t_order",)]
                if up.startswith("DESCRIBE FORMATTED "):
                    counts["desc"] += 1
                    if counts["desc"] == 1:
                        self.is_broken = True
                        timeline.append("fail:inspect")
                        raise TimeoutError("inspect timeout")
                    return [
                        ("# col_name", "data_type", "comment"),
                        ("id", "bigint", ""),
                        ("biz_dt", "varchar(8)", ""),
                        ("# Detailed Table Information", "", ""),
                        ("Table Type:", "MANAGED_TABLE", ""),
                        ("Table Parameters:", "", ""),
                        ("", "transactional", "true"),
                    ]
                if up.startswith("SHOW CREATE TABLE "):
                    return []
                if up.startswith("SET "):
                    timeline.append(f"set:{self.cid}")
                    return []
                if up.startswith("SELECT COUNT(1)"):
                    if "'20260301'" in s:
                        counts["src_cnt"] += 1
                        if counts["src_cnt"] == 1:
                            self.is_broken = True
                            timeline.append("fail:count")
                            raise TimeoutError("count timeout")
                        return [(3,)]
                    return [(3,)]
                if up.startswith("DELETE FROM "):
                    counts["del"] += 1
                    if counts["del"] == 1:
                        self.is_broken = True
                        timeline.append("fail:delete")
                        raise TimeoutError("delete timeout")
                    return []
                if up.startswith("INSERT INTO "):
                    counts["ins"] += 1
                    if counts["ins"] == 1:
                        self.is_broken = True
                        timeline.append("fail:insert")
                        raise TimeoutError("insert timeout")
                    return []
                return []

            def close(self) -> None:
                pass

        fake_prof = type(
            "FakeOrdProf",
            (),
            {
                "id": "conn_inc_ord",
                "name": "星环退避时序测试",
                "db_type": "INCEPTOR",
                "host": "10.0.0.80",
                "port": 10000,
                "dbname": "dw",
                "username": "etl",
                "default_schema": "dw",
            },
        )()

        orig_require = self.ctx.connection_hub.require_profile
        orig_ro = self.ctx.connection_hub.readonly_session
        orig_rw = getattr(self.ctx.connection_hub, "session", None)

        @contextlib.contextmanager
        def patched_ro(cid: str, timeout_sec: int = 30):
            if cid == "conn_inc_ord":
                yield _OrderCheckConn(0)
                return
            with orig_ro(cid, timeout_sec=timeout_sec) as raw:
                yield raw

        @contextlib.contextmanager
        def patched_rw(cid: str, timeout_sec: int = 120):
            if cid == "conn_inc_ord":
                counts["rw_open"] += 1
                timeline.append(f"open:{counts['rw_open']}")
                yield _OrderCheckConn(counts["rw_open"])
                return
            if orig_rw is not None:
                with orig_rw(cid, timeout_sec=timeout_sec) as raw:
                    yield raw
                return
            raise RuntimeError("No writable session")

        def _fake_sleep(attempt_idx: int, **_kw) -> bool:
            timeline.append(f"backoff:{attempt_idx}")
            return False

        self.ctx.connection_hub.require_profile = lambda cid: fake_prof if cid == "conn_inc_ord" else orig_require(cid)
        self.ctx.connection_hub.readonly_session = patched_ro
        self.ctx.connection_hub.session = patched_rw
        try:
            svc = ToolkitService(self.ctx)
            with mock.patch.object(copy_date_mod, "_sleep_retry_backoff", side_effect=_fake_sleep):
                ex = svc.execute_copy_date(
                    {
                        "connection_id": "conn_inc_ord",
                        "selected_tables": ["dw.t_order"],
                        "date_column": "biz_dt",
                        "source_date": "2026-03-01",
                        "target_date": "2026-03-02",
                        "options": {
                            "concurrency": 1,
                            "inceptor_txn_type": "inceptor",
                            "retry_transient": True,
                            "max_retries": 2,
                        },
                    }
                )
        finally:
            self.ctx.connection_hub.require_profile = orig_require
            self.ctx.connection_hub.readonly_session = orig_ro
            if orig_rw is None:
                delattr(self.ctx.connection_hub, "session")
            else:
                self.ctx.connection_hub.session = orig_rw

        self.assertEqual(ex["status"], "SUCCESS", ex)
        # 严格校验每次断连失败后的时序均为: fail:* -> backoff:0 -> open:<next>（且 DELETE 重连后才重放 SET）
        expected_pairs = [
            ("fail:inspect", "backoff:0", "open:2"),
            ("fail:count", "backoff:0", "open:3"),
            ("fail:delete", "backoff:0", "open:4"),
            ("fail:insert", "backoff:0", "open:5"),
        ]
        for fail_ev, bo_ev, open_ev in expected_pairs:
            idx_fail = timeline.index(fail_ev)
            self.assertEqual(timeline[idx_fail + 1], bo_ev, msg=f"backoff must precede reconnect after {fail_ev}: {timeline}")
            self.assertEqual(timeline[idx_fail + 2], open_ev, msg=f"reconnect must follow backoff after {fail_ev}: {timeline}")
        # DELETE 重连到 open:4 后才重放 set:4
        self.assertLess(timeline.index("open:4"), timeline.index("set:4"), msg=f"SET replay must follow reconnect: {timeline}")

    def test_sampling_limit_percent_cap_validation_and_ai_assist_e2e(self) -> None:
        # 构造一张 200 行的源日大样本表用于验证 LIMIT、按比例抽样及按比例+封顶的真实写入行为
        conn = sqlite3.connect(self.demo_db)
        try:
            conn.execute(
                """
                CREATE TABLE fact_big_sample (
                    biz_dt CHAR(8) NOT NULL,
                    seq_id INTEGER NOT NULL,
                    amt REAL NOT NULL,
                    PRIMARY KEY (biz_dt, seq_id)
                )
                """
            )
            conn.executemany(
                "INSERT INTO fact_big_sample VALUES (?, ?, ?)",
                [("20260301", i, float(i) * 1.5) for i in range(1, 201)],
            )
            conn.commit()
        finally:
            conn.close()

        # 1. LIMIT 模式：预检精确估算 + 执行每表每天精确复制 15 行 + 幂等重跑
        plan_lim = self.client.post(
            "/api/modules/toolkit/tools/copy-date/plan",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_big_sample"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-02 ~ 2026-03-03",
                "options": {"sample_mode": "limit", "sample_limit": 15},
            },
        ).json()
        self.assertTrue(plan_lim["ok"])
        self.assertEqual(plan_lim["sampling"]["mode"], "limit")
        self.assertEqual(plan_lim["sampling"]["limit"], 15)
        self.assertEqual(plan_lim["sampling"]["label"], "限 15 行/天")
        self.assertEqual(plan_lim["tables"][0]["source_row_count"], 200)
        self.assertEqual(plan_lim["tables"][0]["estimated_rows_per_day"], 15)

        ex_lim = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_big_sample"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-02 ~ 2026-03-03",
                "options": {"sample_mode": "limit", "sample_limit": 15},
            },
        ).json()
        self.assertEqual(ex_lim["status"], "SUCCESS")
        self.assertEqual(ex_lim["summary"]["total_inserted_rows"], 30)
        self.assertEqual(ex_lim["summary"]["sampling"]["label"], "限 15 行/天")
        self.assertIn("抽样规则: 限 15 行/天", ex_lim["report_text"])
        self.assertEqual(
            self._query_demo("SELECT biz_dt, COUNT(1) FROM fact_big_sample GROUP BY biz_dt ORDER BY biz_dt"),
            [("20260301", 200), ("20260302", 15), ("20260303", 15)],
        )

        # 确认审计 SQL 存证中仅 INSERT 带 LIMIT 15，DELETE 绝不带 LIMIT
        detail = self.client.get(f"/api/modules/toolkit/audit/runs/{ex_lim['run_id']}").json()
        self.assertTrue(detail["digest_valid"])
        del_sqls = [it["executed_sql"] for it in detail["items"] if it["action_type"] == "DELETE"]
        ins_sqls = [it["executed_sql"] for it in detail["items"] if it["action_type"] == "INSERT"]
        self.assertEqual(len(del_sqls), 2)
        self.assertEqual(len(ins_sqls), 2)
        for s in del_sqls:
            self.assertNotIn("LIMIT", s)
        for s in ins_sqls:
            self.assertTrue(s.endswith("LIMIT 15"), s)

        # 2. 按比例抽样 + 封顶行数：50% 抽样且最多 25 行/天 -> 实际行数严格 <= 25 且 > 0（P(0) = 0.5^200 ≈ 0）
        plan_pct = self.client.post(
            "/api/modules/toolkit/tools/copy-date/plan",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_big_sample"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-04",
                "options": {"sample_mode": "percent", "sample_percent": 50, "sample_limit": 25},
            },
        ).json()
        self.assertTrue(plan_pct["ok"])
        self.assertEqual(plan_pct["tables"][0]["estimated_rows_per_day"], 25)
        self.assertEqual(plan_pct["sampling"]["label"], "抽样 50% · 封顶 25 行/天")

        ex_pct = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_big_sample"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-04",
                "options": {"sample_mode": "percent", "sample_percent": 50, "sample_limit": 25},
            },
        ).json()
        self.assertEqual(ex_pct["status"], "SUCCESS")
        cnt_0304 = self._query_demo("SELECT COUNT(1) FROM fact_big_sample WHERE biz_dt = '20260304'")[0][0]
        self.assertGreater(cnt_0304, 0)
        self.assertLessEqual(cnt_0304, 25)
        self.assertEqual(ex_pct["summary"]["total_inserted_rows"], cnt_0304)

        # 3. 纯按比例抽样（不封顶）：30% 抽样 -> 严格少于全量 200 行且 > 0
        ex_pct_only = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_big_sample"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-05",
                "options": {"sample_mode": "percent", "sample_percent": 30},
            },
        ).json()
        self.assertEqual(ex_pct_only["status"], "SUCCESS")
        cnt_0305 = self._query_demo("SELECT COUNT(1) FROM fact_big_sample WHERE biz_dt = '20260305'")[0][0]
        self.assertGreater(cnt_0305, 0)
        self.assertLess(cnt_0305, 200)

        # 4. 极小表（2 行）配 10% 抽样：预检应给出可能出现 0 行的友善提醒
        plan_tiny = self.client.post(
            "/api/modules/toolkit/tools/copy-date/plan",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_sales_ymd"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-06",
                "options": {"sample_mode": "percent", "sample_percent": 10},
            },
        ).json()
        self.assertTrue(plan_tiny["ok"])
        self.assertEqual(plan_tiny["tables"][0]["status"], "WARNING")
        self.assertTrue(any("0 行" in w for w in plan_tiny["tables"][0]["warnings"]))

        # 5. 非法抽样入参必须被 Pydantic 严格拦截 (HTTP 422)
        for bad_opts in (
            {"sample_mode": "invalid_mode"},
            {"sample_mode": "limit", "sample_limit": 0},
            {"sample_mode": "percent", "sample_percent": 0},
            {"sample_mode": "percent", "sample_percent": 101},
        ):
            r_bad = self.client.post(
                "/api/modules/toolkit/tools/copy-date/execute",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "selected_tables": ["main.fact_big_sample"],
                    "date_column": "biz_dt",
                    "source_date": "2026-03-01",
                    "target_date": "2026-03-02",
                    "options": bad_opts,
                },
            )
            self.assertEqual(r_bad.status_code, 422, msg=f"Expected 422 for {bad_opts!r}")

        # 6. AI 自然语言填参支持解析 LIMIT 与按比例抽样
        ai_lim = self.client.post(
            "/api/modules/toolkit/ai/assist-params",
            json={
                "instruction": "把 main.fact_big_sample 从 2026-03-01 复制到 2026-03-02，日期列 biz_dt，每表限制 1000 行",
                "connection_id": "conn_demo_sqlite",
            },
        ).json()
        self.assertTrue(ai_lim["ok"])
        self.assertEqual(ai_lim["suggestion"]["sample_mode"], "limit")
        self.assertEqual(ai_lim["suggestion"]["sample_limit"], 1000)

        ai_pct = self.client.post(
            "/api/modules/toolkit/ai/assist-params",
            json={
                "instruction": "把 main.fact_big_sample 从 2026-03-01 补到 2026-03-02，日期列 biz_dt，随机抽样 5% 最多 2万 条",
                "connection_id": "conn_demo_sqlite",
            },
        ).json()
        self.assertTrue(ai_pct["ok"])
        self.assertEqual(ai_pct["suggestion"]["sample_mode"], "percent")
        self.assertEqual(ai_pct["suggestion"]["sample_percent"], 5.0)
        self.assertEqual(ai_pct["suggestion"]["sample_limit"], 20000)


if __name__ == "__main__":
    unittest.main()
