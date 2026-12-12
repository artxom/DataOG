"""Data.O.G 4.0「数据迁移」插件离线全链路自动化测试套件 (tests/test_plugin.py)."""

from __future__ import annotations

import contextlib
import datetime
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
import pack_plugin
import validate_plugin


class TestDataMigratorPlugin(unittest.TestCase):
    def test_01_contract_and_pack_check(self) -> None:
        res = validate_plugin.validate_plugin_dir(_ROOT)
        self.assertTrue(res["ok"])
        self.assertEqual(res["plugin_id"], "data_migrator")
        pack_res = pack_plugin.pack_plugin(_ROOT, check_only=True)
        self.assertTrue(pack_res["ok"])
        self.assertGreaterEqual(pack_res["file_count"], 12)

    def test_02_write_guard_blocks_locked_target_and_audits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)

            ov = client.get("/api/modules/data_migrator/overview")
            self.assertEqual(ov.status_code, 200)
            data = ov.json()
            self.assertTrue(data["ok"])
            self.assertTrue(data["connections"][0]["write_locked"])

            # 默认锁定状态下启动写入必须返回 403 且记入审计账本
            blocked = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": "conn_demo_sqlite",
                    "tgt_conn_id": "conn_demo_sqlite",
                    "write_mode": "truncate",
                    "run_sync": True,
                    "tables": [{"src_schema": "main", "src_table": "dim_customer", "tgt_table": "dim_customer_blocked"}],
                },
            )
            self.assertEqual(blocked.status_code, 403)

            rcps = client.get("/api/modules/data_migrator/receipts?action_type=write_blocked").json()
            self.assertEqual(len(rcps["items"]), 1)
            self.assertEqual(rcps["items"][0]["status"], "blocked")
            self.assertTrue(rcps["items"][0]["digest_valid"])

            # PROD 临时解锁必须带自动回锁时间
            prod_unlock = client.put(
                "/api/modules/data_migrator/guards/conn_demo_sqlite",
                json={"env_tier": "PROD", "write_locked": False, "unlock_minutes": 15},
            ).json()
            self.assertTrue(prod_unlock["ok"])
            self.assertFalse(prod_unlock["item"]["write_locked"])
            self.assertTrue(bool(prod_unlock["item"]["unlock_until_at"]))

    def test_03_financial_decimal_redline_and_star_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dev_host.create_dev_app(_ROOT, data_dir=tmp)
            from dataog_plugins.data_migrator.type_mapper import map_column_type, validate_no_financial_downgrade

            with self.assertRaises(ValueError):
                validate_no_financial_downgrade("DECIMAL(18,2)", "DOUBLE PRECISION")
            with self.assertRaises(ValueError):
                validate_no_financial_downgrade("NUMERIC(18,4)", "FLOAT")

            up = map_column_type("BIGINT UNSIGNED", "MYSQL", "DWS")
            self.assertEqual(up["target_type"], "NUMERIC(20,0)")
            self.assertEqual(up["diag_level"], "precision_adjust")

            amt = map_column_type("DECIMAL(18,2)", "DWS", "ORACLE")
            self.assertEqual(amt["target_type"], "NUMBER(18,2)")
            self.assertTrue(amt["is_financial_decimal"])

    def test_04_db2db_masking_derived_and_reconcile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)

            # 解锁沙箱 SQLite 为 DEV 可写
            client.put(
                "/api/modules/data_migrator/guards/conn_demo_sqlite",
                json={"env_tier": "DEV", "write_locked": False},
            )

            # 1) 体检
            pf = client.post(
                "/api/modules/data_migrator/preflight",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": "conn_demo_sqlite",
                    "tgt_conn_id": "conn_demo_sqlite",
                    "write_mode": "recreate",
                    "variables": {"biz_date": "20261211"},
                    "tables": [
                        {
                            "src_schema": "main",
                            "src_table": "dim_customer",
                            "tgt_table": "dim_customer_masked",
                            "column_mappings": [
                                {"source_column": "cust_id", "target_column": "cust_id", "target_type": "TEXT", "keep": True, "mask_rule": "none"},
                                {"source_column": "cust_name", "target_column": "cust_name", "target_type": "TEXT", "keep": True, "mask_rule": "name"},
                                {"source_column": "id_no", "target_column": "id_no", "target_type": "TEXT", "keep": True, "mask_rule": "id_card"},
                                {"source_column": "risk_grade", "target_column": "risk_grade", "target_type": "TEXT", "keep": True, "mask_rule": "none"},
                                {"source_column": "open_date", "target_column": "open_date", "target_type": "TEXT", "keep": True, "mask_rule": "none"},
                            ],
                            "derived_columns": [
                                {"expr": "'${biz_date}'", "target_column": "etl_batch_dt", "target_type": "TEXT", "keep": True}
                            ],
                        },
                        {
                            "src_schema": "main",
                            "src_table": "fact_transactions",
                            "tgt_table": "fact_transactions_copy",
                        },
                    ],
                },
            )
            self.assertEqual(pf.status_code, 200)
            self.assertEqual(len(pf.json()["tables"]), 2)

            # 2) 同步执行迁移
            run = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": "conn_demo_sqlite",
                    "tgt_conn_id": "conn_demo_sqlite",
                    "write_mode": "recreate",
                    "run_sync": True,
                    "variables": {"biz_date": "20261211"},
                    "tables": [
                        {
                            "src_schema": "main",
                            "src_table": "dim_customer",
                            "tgt_table": "dim_customer_masked",
                            "column_mappings": [
                                {"source_column": "cust_id", "target_column": "cust_id", "target_type": "TEXT", "keep": True, "mask_rule": "none"},
                                {"source_column": "cust_name", "target_column": "cust_name", "target_type": "TEXT", "keep": True, "mask_rule": "name"},
                                {"source_column": "id_no", "target_column": "id_no", "target_type": "TEXT", "keep": True, "mask_rule": "id_card"},
                                {"source_column": "risk_grade", "target_column": "risk_grade", "target_type": "TEXT", "keep": True, "mask_rule": "none"},
                                {"source_column": "open_date", "target_column": "open_date", "target_type": "TEXT", "keep": True, "mask_rule": "none"},
                            ],
                            "derived_columns": [
                                {"expr": "'${biz_date}'", "target_column": "etl_batch_dt", "target_type": "TEXT", "keep": True}
                            ],
                        },
                        {
                            "src_schema": "main",
                            "src_table": "fact_transactions",
                            "tgt_table": "fact_transactions_copy",
                        },
                    ],
                },
            )
            self.assertEqual(run.status_code, 200)
            job = run.json()["job"]
            self.assertEqual(job["status"], "done")
            self.assertEqual(job["rows_done"], 6)
            self.assertTrue(job["receipt"]["digest_valid"])

            # 校验真实落盘脱敏与派生列值
            db_path = os.path.join(tmp, "demo_warehouse.sqlite3")
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                row = conn.execute(
                    "SELECT cust_name, id_no, etl_batch_dt FROM dim_customer_masked WHERE cust_id = 'C001'"
                ).fetchone()
                self.assertEqual(row[0], "张*")
                self.assertEqual(row[1], "110101********1234")
                self.assertEqual(row[2], "20261211")

            # 3) 跨库并发轧差核对（行数 + Decimal 金额汇总）
            rec = client.post(
                "/api/modules/data_migrator/reconcile",
                json={"job_id": job["job_id"]},
            )
            self.assertEqual(rec.status_code, 200)
            rec_data = rec.json()
            self.assertTrue(rec_data["matched"])
            tx_rec = [t for t in rec_data["tables"] if t["table_key"].endswith("fact_transactions")][0]
            self.assertEqual(tx_rec["row_diff"], 0)
            self.assertEqual(tx_rec["columns"][0]["diff"], "0")

            # 4) 下载验收凭证
            rcp_id = job["receipt"]["receipt_id"]
            dl_html = client.get(f"/api/modules/data_migrator/receipts/{rcp_id}/download?fmt=html")
            self.assertEqual(dl_html.status_code, 200)
            self.assertIn("SHA-256", dl_html.text)

    def test_05_stage_upsert_and_resume_no_truncate_and_index_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            client.put(
                "/api/modules/data_migrator/guards/conn_demo_sqlite",
                json={"env_tier": "DEV", "write_locked": False},
            )

            db_path = os.path.join(tmp, "demo_warehouse.sqlite3")
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                conn.executescript(
                    """
                    CREATE TABLE tgt_upsert (
                        tx_id TEXT PRIMARY KEY,
                        cust_id TEXT NOT NULL,
                        tx_amt REAL NOT NULL,
                        ccy_code TEXT NOT NULL,
                        tx_time TEXT NOT NULL
                    );
                    INSERT INTO tgt_upsert VALUES ('TX1001', 'C001', 1.00, 'CNY', 'old');
                    CREATE INDEX idx_tgt_upsert_cust ON tgt_upsert(cust_id);
                    """
                )
                conn.commit()

            # 1) 验证 STAGE_UPSERT（临时表高速灌入 + ON CONFLICT DO UPDATE）与二级索引自动卸建
            res = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": "conn_demo_sqlite",
                    "tgt_conn_id": "conn_demo_sqlite",
                    "write_mode": "upsert",
                    "perf_preset": "balanced",
                    "run_sync": True,
                    "tables": [
                        {
                            "src_schema": "main",
                            "src_table": "fact_transactions",
                            "tgt_table": "tgt_upsert",
                            "key_columns": ["tx_id"],
                        }
                    ],
                },
            )
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()["job"]["status"], "done")

            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                cnt = conn.execute("SELECT COUNT(*) FROM tgt_upsert").fetchone()[0]
                amt = conn.execute("SELECT tx_amt FROM tgt_upsert WHERE tx_id = 'TX1001'").fetchone()[0]
                idxs = [
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='tgt_upsert' AND name='idx_tgt_upsert_cust'"
                    ).fetchall()
                ]
                stgs = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '_dog_stg_%'"
                ).fetchall()
            self.assertEqual(cnt, 3)
            self.assertAlmostEqual(amt, 12800.50, places=2)
            self.assertEqual(idxs, ["idx_tgt_upsert_cust"])
            self.assertEqual(stgs, [])

            # 2) 验证「索引备份合并防覆盖铁律」：连续两次备份卸载（第二次表上为 0 索引），不能覆盖丢失定义
            from dataog_plugins.data_migrator.index_guard import backup_and_drop_secondary_indexes

            ctx = app.state.platform_ctx
            bk1 = backup_and_drop_secondary_indexes(
                ctx, connection_id="conn_demo_sqlite", schema_name="main", table_name="tgt_upsert", job_id="J1"
            )
            self.assertEqual(len(bk1["indexes"]), 1)
            bk2 = backup_and_drop_secondary_indexes(
                ctx, connection_id="conn_demo_sqlite", schema_name="main", table_name="tgt_upsert", job_id="J2"
            )
            self.assertTrue(bk2["merged_from_existing"])
            self.assertEqual(len(bk2["indexes"]), 1)

            restored = client.post(f"/api/modules/data_migrator/index-backups/{bk2['backup_id']}/restore")
            self.assertEqual(restored.status_code, 200)
            self.assertTrue(restored.json()["result"]["ok"])

            # 3) 验证「断点续跑严禁清表红线」
            base_run = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": "conn_demo_sqlite",
                    "tgt_conn_id": "conn_demo_sqlite",
                    "write_mode": "truncate",
                    "run_sync": True,
                    "tables": [
                        {
                            "src_schema": "main",
                            "src_table": "fact_transactions",
                            "tgt_table": "tgt_resume_test",
                            "shard_strategy": "custom",
                            "custom_predicates": ["tx_id = 'TX1001'", "tx_id <> 'TX1001'"],
                        }
                    ],
                },
            ).json()["job"]
            orig_job_id = base_run["job_id"]

            # 模拟第 0 片已完成落库，第 1 片中断未落库
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                conn.execute("DELETE FROM tgt_resume_test WHERE tx_id <> 'TX1001'")
                conn.commit()
            with ctx.store.module_db(scope="private") as pconn:
                pconn.execute("UPDATE plg_data_migrator_jobs SET status = 'paused' WHERE job_id = ?", (orig_job_id,))
                pconn.execute(
                    "UPDATE plg_data_migrator_shards SET status = 'pending', rows_done = 0 WHERE job_id = ? AND shard_idx = 1",
                    (orig_job_id,),
                )

            resumed = client.post(
                f"/api/modules/data_migrator/jobs/{orig_job_id}/resume",
                json={"mode": "unfinished", "run_sync": True},
            )
            self.assertEqual(resumed.status_code, 200)
            self.assertEqual(resumed.json()["job"]["status"], "done")
            # 如果误触发了 TRUNCATE，TX1001 会被清掉只剩 2 行；正确跳过清表应保住全部 3 行！
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                final_cnt = conn.execute("SELECT COUNT(*) FROM tgt_resume_test").fetchone()[0]
            self.assertEqual(final_cnt, 3)

    def test_06_dogarc_atomic_export_restore_and_plans_cli_cron(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            client.put(
                "/api/modules/data_migrator/guards/conn_demo_sqlite",
                json={"env_tier": "DEV", "write_locked": False},
            )

            arc_dir = os.path.join(tmp, "ferry_pack.dogarc")
            exp = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "export",
                    "src_conn_id": "conn_demo_sqlite",
                    "archive_path": arc_dir,
                    "archive_compression": "gzip",
                    "run_sync": True,
                    "tables": [{"src_schema": "main", "src_table": "fact_transactions"}],
                },
            )
            self.assertEqual(exp.status_code, 200)
            self.assertEqual(exp.json()["job"]["status"], "done")
            self.assertTrue(os.path.isfile(os.path.join(arc_dir, "manifest.json")))
            self.assertFalse(any(f.endswith(".tmp") for f in os.listdir(arc_dir)))

            insp = client.post(
                "/api/modules/data_migrator/archive/inspect",
                json={"archive_path": arc_dir, "verify_checksums": True},
            )
            self.assertEqual(insp.status_code, 200)
            self.assertTrue(insp.json()["archive"]["checksum_ok"])

            rst = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "restore",
                    "tgt_conn_id": "conn_demo_sqlite",
                    "archive_path": arc_dir,
                    "write_mode": "recreate",
                    "run_sync": True,
                    "tables": [{"src_schema": "main", "src_table": "fact_transactions", "tgt_table": "fact_tx_from_arc"}],
                },
            )
            self.assertEqual(rst.status_code, 200)
            self.assertEqual(rst.json()["job"]["rows_done"], 3)

            # 方案集 CRUD + 零密码 Sidecar CLI 导出 + 轻定时 Cron 校验
            saved = client.post(
                "/api/modules/data_migrator/plans",
                json={
                    "name": "每日交易归档方案",
                    "job_mode": "export",
                    "src_conn_id": "conn_demo_sqlite",
                    "archive_path": arc_dir,
                    "variables": {"biz_date": "20261211"},
                    "tables": [{"src_schema": "main", "src_table": "fact_transactions"}],
                },
            )
            self.assertEqual(saved.status_code, 200)
            pid = saved.json()["item"]["plan_id"]

            cli = client.get(f"/api/modules/data_migrator/plans/{pid}/cli-export")
            self.assertEqual(cli.status_code, 200)
            bundle = cli.json()["bundle"]
            self.assertIn("DATAOG_SRC_PASSWORD", json.dumps(bundle["manifest"]))
            self.assertNotIn("secret", json.dumps(bundle["manifest"]).lower())

            sch = client.put(
                f"/api/modules/data_migrator/plans/{pid}/schedule",
                json={"cron_expr": "30 2 * * *", "enabled": True, "skip_if_running": True},
            )
            self.assertEqual(sch.status_code, 200)
            self.assertTrue(sch.json()["schedule"]["enabled"])
            self.assertTrue(bool(sch.json()["schedule"]["next_run_at"]))

            from dataog_plugins.data_migrator.scheduler import cron_matches

            self.assertTrue(cron_matches("30 2 * * *", datetime.datetime(2026, 12, 11, 2, 30)))
            self.assertFalse(cron_matches("30 2 * * *", datetime.datetime(2026, 12, 11, 2, 31)))


if __name__ == "__main__":
    unittest.main()
