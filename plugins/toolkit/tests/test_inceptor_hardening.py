"""Inceptor 加固专项测试：AI 助手方言规则、Pydantic 契约与异步执行 (HTTP 202) ASGI 生命周期 (tests/test_inceptor_hardening.py)."""

from __future__ import annotations

import os
import sys
import tempfile
import time
import types
import typing
import unittest
from typing import Any, Dict

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SDK_DIR = os.environ.get("DATAOG_SDK_DIR", "").strip() or os.path.join(_ROOT, ".dataog_sdk")
if _SDK_DIR not in sys.path:
    sys.path.insert(0, _SDK_DIR)

import dev_host

dev_host.install_dev_platform()
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from backend.ai_assistant import ToolkitAIAssistant
from backend.db_session import TABLE_LOCK_REGISTRY
from backend.router import router as toolkit_router
from backend.schemas import (
    CopyDateOptionsPayload,
    DdlSyncOptionsPayload,
    KillLockSessionTargetPayload,
)
from backend.service import _ASYNC_JOBS
from backend.tools.copy_date import LIVE_PROGRESS_STORE
from backend.tools.ddl_sync import DDL_SYNC_PROGRESS_STORE


class TestInceptorSchemasAndRouterGate2(unittest.TestCase):
    """验证新增 Pydantic 字段兼容性与 Gate 2 强契约（零破坏 DWS 入参）."""

    def test_schema_extensions_and_dws_backwards_compatibility(self) -> None:
        # CopyDateOptionsPayload defaults remain DWS-safe (timeout_sec=120) while adding retry_transient/max_retries/off
        c_def = CopyDateOptionsPayload()
        self.assertEqual(c_def.timeout_sec, 120)
        self.assertTrue(c_def.retry_transient)
        self.assertEqual(c_def.max_retries, 2)
        self.assertEqual(CopyDateOptionsPayload(verify_rowcount="off").verify_rowcount, "off")
        self.assertEqual(CopyDateOptionsPayload(verify_rowcount="never").verify_rowcount, "never")

        # DdlSyncOptionsPayload adds timeout_sec=0 (dialect auto)
        d_def = DdlSyncOptionsPayload()
        self.assertEqual(d_def.timeout_sec, 0)
        self.assertEqual(DdlSyncOptionsPayload(timeout_sec=600).timeout_sec, 600)

        # KillLockSessionTargetPayload accepts pid=0 with target_id/target_kind AND positive pid for DWS
        k_inc = KillLockSessionTargetPayload(pid=0, target_id="10086", target_kind="txn")
        self.assertEqual(k_inc.pid, 0)
        self.assertEqual(k_inc.target_id, "10086")
        self.assertEqual(k_inc.target_kind, "txn")
        k_dws = KillLockSessionTargetPayload(pid=48201, coorname="cn_5001")
        self.assertEqual(k_dws.pid, 48201)

    def test_all_router_endpoints_pass_gate2_type_hints_and_ctx_dependency(self) -> None:
        route_count = 0
        for route in toolkit_router.routes:
            endpoint = getattr(route, "endpoint", None)
            if endpoint is None:
                continue
            route_count += 1
            hints = typing.get_type_hints(endpoint, include_extras=True)
            self.assertIn("ctx", hints, msg=f"Route {route.path} missing ctx type hint")
            self.assertIn("return", hints, msg=f"Route {route.path} missing return type hint")
        self.assertGreaterEqual(route_count, 20)


class TestAIAssistantInceptorHardening(unittest.TestCase):
    """验证 ai_assistant 对 Inceptor/ArgoDB 的填参、预检建议与故障诊断（绝不误推 DWS pg_terminate_backend）."""

    def _make_ctx(self, data_dir: str) -> Any:
        app = dev_host.create_dev_app(_ROOT, data_dir=data_dir)
        ctx = app.state.platform_ctx
        # 禁用 mock LLM 以精准检验本地启发式规则与系统提示词分支
        ctx.llm_hub.list_available_models = lambda: []
        ctx.connection_hub._profiles["conn_inceptor"] = types.SimpleNamespace(
            connection_id="conn_inceptor",
            name="生产 Inceptor 集群",
            db_type="INCEPTOR",
            host="10.1.0.1",
            port=10000,
            dbname="brsk",
            default_schema="brsk",
            sqlite_path="",
        )
        ctx.connection_hub._profiles["conn_dws"] = types.SimpleNamespace(
            connection_id="conn_dws",
            name="生产 DWS 集群",
            db_type="DWS",
            host="10.1.0.2",
            port=8000,
            dbname="dws_prod",
            default_schema="rdam",
            sqlite_path="",
        )
        return ctx

    def test_param_assist_and_plan_advice_tailored_for_inceptor_vs_dws(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._make_ctx(tmp)
            ai = ToolkitAIAssistant(ctx)

            # 1) Copy Date 参数辅助：Inceptor 给出 timeout_sec=600, concurrency=2, split_partition_mode=disabled
            res_inc = ai.assist_copy_date_params(
                instruction="把 brsk.fact_tx 从 2026-03-01 复制到 2026-03-05，日期列 biz_dt，走 insert_overwrite",
                connection_id="conn_inceptor",
            )
            self.assertTrue(res_inc["ok"])
            sug_inc = res_inc["suggestion"]
            self.assertEqual(sug_inc.get("timeout_sec"), 600)
            self.assertEqual(sug_inc.get("concurrency"), 2)
            self.assertEqual(sug_inc.get("inceptor_write_mode"), "insert_overwrite")
            self.assertEqual(sug_inc.get("split_partition_mode"), "disabled")

            # DWS 保持 DWS 默认行为（不被注入 Inceptor 专属 timeout_sec=600 / concurrency=2）
            res_dws = ai.assist_copy_date_params(
                instruction="把 rdam.fact_tx 从 2026-03-01 复制到 2026-03-05，日期列 biz_dt",
                connection_id="conn_dws",
            )
            self.assertTrue(res_dws["ok"])
            sug_dws = res_dws["suggestion"]
            self.assertNotIn("timeout_sec", sug_dws)
            self.assertEqual(sug_dws.get("split_partition_mode"), "auto_maxvalue_and_gap")

            # 2) Copy Date Inceptor 预检建议
            advice_cd = ai.analyze_plan(
                {
                    "db_type": "INCEPTOR",
                    "effective_concurrency": 4,
                    "total_days": 7,
                    "options": {"timeout_sec": 120, "verify_rowcount": "always"},
                    "summary": {"matched": 2, "executable": 2, "blocked": 0, "total_source_rows": 500000},
                    "tables": [
                        {"fq_name": "brsk.t_holo", "storage_engine": "HOLODESK", "strategy": "Holodesk CRUD", "source_row_count": 250000},
                        {"fq_name": "brsk.t_orc", "storage_engine": "ORC_ACID", "strategy": "ORC ACID", "source_row_count": 250000},
                    ],
                }
            )
            self.assertTrue(advice_cd["ok"])
            joined_cd = "\n".join(advice_cd["highlights"])
            self.assertIn("并发", joined_cd)
            self.assertIn("超时", joined_cd)
            self.assertIn("COUNT(1)", joined_cd)
            self.assertIn("Holodesk", joined_cd)

            # 3) DDL Sync Inceptor 预检建议
            advice_ddl = ai.analyze_plan(
                {
                    "mode": "direct_sync",
                    "source_db_type": "INCEPTOR",
                    "target_db_type": "INCEPTOR",
                    "effective_concurrency": 4,
                    "summary": {"total": 2, "executable": 2, "backup_rebuild": 2, "blocked": 0},
                    "tables": [
                        {
                            "fq_name": "brsk.t1",
                            "sanitized_ddl": "CREATE TABLE `brsk`.`t1` (`id` int) STORED AS HOLODESK",
                            "warnings": ["检测到 1 列类型变更：Inceptor/ArgoDB 回插 CAST 无法转换的值将静默置为 NULL"],
                        }
                    ],
                }
            )
            joined_ddl = "\n".join(advice_ddl["highlights"])
            self.assertIn("补偿回滚", joined_ddl)
            self.assertIn("Holodesk", joined_ddl)
            self.assertIn("NULL", joined_ddl)

    def test_diagnose_failed_run_inceptor_error_matrix_never_recommends_dws_kill_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._make_ctx(tmp)
            ai = ToolkitAIAssistant(ctx)

            cases = [
                ("Thrift socket read timed out after 120s (Broken pipe)", "Thrift"),
                ("Error while processing statement: FAILED: Execution Error, return code 20014", "20014"),
                ("Inceptor Error Code=20015: cannot update non-transactional table", "20015"),
                ("Error Code=20132: single value partition dynamic insert required", "20132"),
                ("FAILED: Error Code=11340 CRUD dynamic partition failed", "11335"),
                ("ParseException Code=10221: AcidOutputFormat invalid storage", "10221"),
                ("hive.mapred.mode=strict requires partition filter", "strict"),
                ("ZooKeeper LockManager unable to acquire lock on brsk.t_fact", "表锁"),
                ("java.lang.OutOfMemoryError: GC overhead limit exceeded", "OOM"),
            ]
            for err_text, expected_kw in cases:
                res = ai.diagnose_failed_run(
                    {
                        "run": {
                            "tool_id": "copy_date",
                            "db_type": "INCEPTOR",
                            "status": "FAILED",
                            "error_message": err_text,
                        },
                        "items": [
                            {
                                "schema_name": "brsk",
                                "table_name": "t_fact",
                                "target_date": "2026-03-02",
                                "status": "FAILED",
                                "error_message": err_text,
                            }
                        ],
                    }
                )
                self.assertTrue(res["ok"])
                diag = res["diagnosis"]
                self.assertIn(expected_kw, diag, msg=f"Missing {expected_kw!r} in diagnosis for {err_text!r}: {diag}")
                # 核心防回归：Inceptor 错误绝不可误推 DWS pg_terminate_backend
                self.assertNotIn("pg_terminate_backend", diag)
                self.assertNotIn("锁超时 (lock_timeout)", diag)

            # DWS 锁超时仍必须保留「DWS 会话查杀」推荐
            res_dws = ai.diagnose_failed_run(
                {
                    "run": {
                        "tool_id": "copy_date",
                        "db_type": "DWS",
                        "status": "FAILED",
                        "error_message": "canceling statement due to lock timeout",
                    },
                    "items": [
                        {
                            "schema_name": "rdam",
                            "table_name": "fact_sales",
                            "target_date": "2026-03-02",
                            "status": "FAILED",
                            "error_message": "canceling statement due to lock timeout",
                        }
                    ],
                }
            )
            self.assertIn("DWS 会话查杀", res_dws["diagnosis"])


class TestAsyncExecuteAndPollingAsgiLifecycle(unittest.TestCase):
    """端到端 ASGI 测试：copy-date 与 ddl-sync 异步 202 提交、轮询收口、409 冲突透传与审计账本重建兜底."""

    def _poll_until_done(self, client: Any, url: str, timeout_sec: float = 10.0) -> Dict[str, Any]:
        deadline = time.monotonic() + timeout_sec
        last: Dict[str, Any] = {}
        while time.monotonic() < deadline:
            resp = client.get(url)
            self.assertEqual(resp.status_code, 200)
            last = resp.json()
            if last.get("done"):
                return last
            time.sleep(0.03)
        self.fail(f"Async task did not complete within {timeout_sec}s; last={last}")

    @staticmethod
    def _all_mod_attrs(suffix: str, attr: str) -> list[Any]:
        out: list[Any] = []
        for k, m in list(sys.modules.items()):
            if k == f"backend.{suffix}" or k.endswith(f".{suffix}"):
                obj = getattr(m, attr, None)
                if obj is not None and obj not in out:
                    out.append(obj)
        return out

    def _clear_all_async_caches(self, task_id: str) -> None:
        for store in self._all_mod_attrs("service", "_ASYNC_JOBS"):
            store.clear()
        for prog in self._all_mod_attrs("tools.copy_date", "LIVE_PROGRESS_STORE"):
            with prog._lock:
                prog._items.pop(task_id, None)
        for prog in self._all_mod_attrs("tools.ddl_sync", "DDL_SYNC_PROGRESS_STORE"):
            with prog._lock:
                prog._items.pop(task_id, None)

    def test_copy_date_async_202_poll_audit_fallback_and_409_conflict(self) -> None:
        import contextlib
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            self._clear_all_async_caches("cd_async_ok_1")

            # 在示例 SQLite 库建一张无自增主键冲突的日分区流水表供 copy_date 异步端到端验证
            db_path = app.state.platform_ctx.connection_hub.sample_db_path
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS fact_daily (
                        biz_dt TEXT NOT NULL,
                        region TEXT NOT NULL,
                        amt REAL NOT NULL
                    );
                    DELETE FROM fact_daily;
                    INSERT INTO fact_daily VALUES
                        ('2026-03-01', 'EAST', 100.5),
                        ('2026-03-01', 'WEST', 200.0);
                    """
                )
                conn.commit()

            # 1) 立即校验失败：非法日期在 async_mode=true 下同步返回 400（缺少必填字段返回 422）
            r_schema_bad = client.post(
                "/api/modules/toolkit/tools/copy-date/execute?async_mode=true",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "selected_tables": ["main.fact_daily"],
                    "date_column": "",
                    "source_date": "2026-03-01",
                    "target_date": "2026-03-02",
                },
            )
            self.assertEqual(r_schema_bad.status_code, 422)

            r_bad = client.post(
                "/api/modules/toolkit/tools/copy-date/execute?async_mode=true",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "selected_tables": ["main.fact_daily"],
                    "date_column": "biz_dt",
                    "source_date": "2026-02-30",
                    "target_date": "2026-03-02",
                },
            )
            self.assertEqual(r_bad.status_code, 400)

            # 2) 表锁冲突在 async_mode=true 下仍同步返回 409 TABLE_LOCK_CONFLICT
            lock_regs = self._all_mod_attrs("db_session", "TABLE_LOCK_REGISTRY")
            run_regs = self._all_mod_attrs("run_lifecycle", "ACTIVE_RUN_REGISTRY")
            acquired_pairs = []
            for rr in run_regs:
                rr.register("RUN-OTHER-LOCK", task_id="task_other_lock", tool_id="copy_date", connection_id="conn_demo_sqlite", tables=["main.fact_daily"])
            for lr in lock_regs:
                acquired_pairs.append((lr, lr.acquire_many("conn_demo_sqlite", ["main.fact_daily"], "RUN-OTHER-LOCK")))
            try:
                r_conflict = client.post(
                    "/api/modules/toolkit/tools/copy-date/execute?async_mode=true&task_id=cd_async_conflict",
                    json={
                        "connection_id": "conn_demo_sqlite",
                        "selected_tables": ["main.fact_daily"],
                        "date_column": "biz_dt",
                        "source_date": "2026-03-01",
                        "target_date": "2026-03-02",
                    },
                )
                self.assertEqual(r_conflict.status_code, 409)
                self.assertEqual(r_conflict.json().get("code"), "TABLE_LOCK_CONFLICT")
            finally:
                for lr, keys in acquired_pairs:
                    lr.release_many(keys, "RUN-OTHER-LOCK")
                for rr in run_regs:
                    rr.unregister("RUN-OTHER-LOCK")

            # 3) 正常异步提交 -> HTTP 202 + 轮询收口拿到完整回执
            r_sub = client.post(
                "/api/modules/toolkit/tools/copy-date/execute?async_mode=true&task_id=cd_async_ok_1",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "selected_tables": ["main.fact_daily"],
                    "date_column": "biz_dt",
                    "source_date": "2026-03-01",
                    "target_date": "2026-03-05",
                },
            )
            self.assertEqual(r_sub.status_code, 202)
            sub_body = r_sub.json()
            self.assertTrue(sub_body["ok"])
            self.assertTrue(sub_body["accepted"])
            self.assertEqual(sub_body["task_id"], "cd_async_ok_1")

            final_poll = self._poll_until_done(
                client,
                f"/api/modules/toolkit/tools/copy-date/progress/cd_async_ok_1?run_id={sub_body.get('run_id', '')}",
            )
            self.assertTrue(final_poll["found"])
            self.assertTrue(final_poll["done"])
            self.assertIsNone(final_poll["error"])
            res = final_poll["result"]
            self.assertEqual(res["status"], "SUCCESS")
            self.assertEqual(res["summary"]["total_inserted_rows"], 2)
            self.assertTrue(res["audit_digest"])
            run_id = res["run_id"]

            # 4) 缓存淘汰后，携带 run_id 仍可从 AuditService 重建终态回执（包含 copy_date 所需 inserted_rows 与 restored_rows）
            self._clear_all_async_caches("cd_async_ok_1")
            r_fb = client.get(f"/api/modules/toolkit/tools/copy-date/progress/cd_async_ok_1?run_id={run_id}")
            self.assertEqual(r_fb.status_code, 200)
            fb = r_fb.json()
            self.assertTrue(fb["found"])
            self.assertTrue(fb["done"])
            self.assertTrue(fb["result"]["reconstructed_from_audit"])
            self.assertEqual(fb["result"]["run_id"], run_id)
            self.assertEqual(fb["result"]["status"], "SUCCESS")
            self.assertEqual(len(fb["result"]["tables"]), 1)
            self.assertEqual(fb["result"]["tables"][0]["inserted_rows"], 2)
            self.assertEqual(fb["result"]["tables"][0]["restored_rows"], 2)

            # 5) 默认 async_mode=False 仍保持 100% 同步返回 200
            r_sync = client.post(
                "/api/modules/toolkit/tools/copy-date/execute",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "selected_tables": ["main.fact_daily"],
                    "date_column": "biz_dt",
                    "source_date": "2026-03-01",
                    "target_date": "2026-03-06",
                },
            )
            self.assertEqual(r_sync.status_code, 200)
            self.assertEqual(r_sync.json()["status"], "SUCCESS")

    def test_ddl_sync_async_202_poll_audit_fallback_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            self._clear_all_async_caches("ddl_async_ext_1")

            # 1) 写模式缺少 confirm_restore=True 立即同步 400
            r_noconf = client.post(
                "/api/modules/toolkit/tools/ddl-sync/execute?async_mode=true",
                json={
                    "mode": "direct_sync",
                    "source_connection_id": "conn_demo_sqlite",
                    "target_connection_id": "conn_demo_sqlite",
                    "selected_tables": ["main.dim_customer"],
                    "confirm_restore": False,
                },
            )
            self.assertEqual(r_noconf.status_code, 400)

            # 2) extract_only 异步提交 -> HTTP 202 + 轮询收口 + 审计重建兜底
            r_sub = client.post(
                "/api/modules/toolkit/tools/ddl-sync/execute?async_mode=true&task_id=ddl_async_ext_1",
                json={
                    "mode": "extract_only",
                    "source_connection_id": "conn_demo_sqlite",
                    "table_patterns": "all",
                    "options": {"save_snapshot": True, "snapshot_name": "异步提取测试"},
                },
            )
            self.assertEqual(r_sub.status_code, 202)
            sub_body = r_sub.json()
            self.assertTrue(sub_body["accepted"])
            self.assertEqual(sub_body["task_id"], "ddl_async_ext_1")

            final_poll = self._poll_until_done(
                client,
                f"/api/modules/toolkit/tools/ddl-sync/progress/ddl_async_ext_1?run_id={sub_body.get('run_id', '')}",
            )
            self.assertTrue(final_poll["done"])
            self.assertEqual(final_poll["result"]["status"], "SUCCESS")
            self.assertTrue(final_poll["result"]["snapshot_id"].startswith("SNP-"))
            run_id = final_poll["result"]["run_id"]

            # 缓存淘汰后兜底重建
            self._clear_all_async_caches("ddl_async_ext_1")
            r_fb = client.get(f"/api/modules/toolkit/tools/ddl-sync/progress/ddl_async_ext_1?run_id={run_id}")
            self.assertEqual(r_fb.status_code, 200)
            fb = r_fb.json()
            self.assertTrue(fb["found"])
            self.assertTrue(fb["done"])
            self.assertTrue(fb["result"]["reconstructed_from_audit"])
            self.assertEqual(fb["result"]["run_id"], run_id)

    def test_async_progress_no_premature_audit_fallback_race_while_job_active(self) -> None:
        """竞态防回归：audit.finalize_run() 先于 _ASYNC_JOBS.finish() 完成时，绝不提前返回精简回执."""
        from backend.audit import AuditService

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            ctx = app.state.platform_ctx
            client = dev_host.DevTestClient(app)

            tid = "cd_race_window_1"
            rid = "RUN-RACE-WINDOW-001"
            audit = AuditService(ctx.store)
            audit.create_run(
                run_id=rid,
                task_id=tid,
                tool_id="copy_date",
                tool_version="1.3.1",
                connection_id="conn_demo_sqlite",
                connection_name="SDK SQLite",
                db_type="SQLITE",
                connection_target_snapshot="sqlite://demo",
                params={},
                options={},
            )
            audit.append_item(
                run_id=rid,
                seq=1,
                schema_name="main",
                table_name="fact_daily",
                phase="TABLE_SUMMARY",
                action_type="COPY_SUMMARY",
                status="SUCCESS",
                affected_rows=12,
                duration_ms=5,
            )
            audit.finalize_run(
                rid,
                status="SUCCESS",
                matched_tables=1,
                succeeded_tables=1,
                total_inserted_rows=12,
                duration_ms=10,
                report_text="ok",
            )

            # 模拟后台线程尚未调用 _ASYNC_JOBS.finish()（job 仍处于 done=False）
            job_stores = self._all_mod_attrs("service", "_ASYNC_JOBS")
            for js in job_stores:
                js.create(tid, "copy_date")
                js.set_run_id(tid, rid)

            r_mid = client.get(f"/api/modules/toolkit/tools/copy-date/progress/{tid}?run_id={rid}")
            self.assertEqual(r_mid.status_code, 200)
            mid = r_mid.json()
            self.assertTrue(mid["found"])
            self.assertFalse(mid["done"])
            self.assertIsNone(mid["result"])

            # 后台线程落盘完整回执后，轮询立刻返回完整结果（非精简重建）
            full_receipt = {
                "ok": True,
                "run_id": rid,
                "status": "SUCCESS",
                "full_marker": "complete_payload",
                "summary": {"total_inserted_rows": 12},
            }
            for js in job_stores:
                js.finish(tid, full_receipt)

            r_done = client.get(f"/api/modules/toolkit/tools/copy-date/progress/{tid}?run_id={rid}")
            self.assertEqual(r_done.status_code, 200)
            done_body = r_done.json()
            self.assertTrue(done_body["done"])
            self.assertEqual(done_body["result"]["full_marker"], "complete_payload")
            self.assertNotIn("reconstructed_from_audit", done_body["result"])


if __name__ == "__main__":
    unittest.main()
