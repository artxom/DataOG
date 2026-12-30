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

    def _asgi_multipart_post(self, app, path: str, field_name: str, filename: str, content: bytes):
        import asyncio

        boundary = "----DataOGTestBoundary7MA4YWxkTrZu0gW"
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("utf-8")

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": b"",
            "headers": [
                (b"host", b"127.0.0.1:18090"),
                (b"sec-fetch-site", b"same-origin"),
                (b"content-type", f"multipart/form-data; boundary={boundary}".encode("ascii")),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
            "client": ("127.0.0.1", 54321),
            "server": ("127.0.0.1", 18090),
        }

        async def _call():
            sent = False
            done = asyncio.Event()
            st = 500
            rh = []
            chunks = []

            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                await done.wait()
                return {"type": "http.disconnect"}

            async def send(msg):
                nonlocal st, rh
                if msg["type"] == "http.response.start":
                    st = msg["status"]
                    rh = msg.get("headers") or []
                elif msg["type"] == "http.response.body":
                    chunks.append(msg.get("body") or b"")
                    if not msg.get("more_body", False):
                        done.set()

            await app(scope, receive, send)
            return dev_host._DevAsgiResponse(st, rh, b"".join(chunks))

        return asyncio.run(_call())

    def test_07_rust_sidecar_auto_discovery_selftest_and_managed_upload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)

            sc = client.get("/api/modules/data_migrator/sidecar")
            self.assertEqual(sc.status_code, 200)
            info = sc.json()["sidecar"]
            self.assertNotIn(tmp, json.dumps(info, ensure_ascii=False))

            # 非可执行伪文件上传在任何环境下都必须被拒绝
            bad = self._asgi_multipart_post(
                app,
                "/api/modules/data_migrator/sidecar/upload",
                "file",
                "fake.bin",
                b"not-an-executable-binary",
            )
            self.assertEqual(bad.status_code, 400)

            if not info["binary_found"]:
                self.skipTest("当前纯 Python CI 环境未预编译 Rust Sidecar 二进制，跳过二进制自检与托管上传断言")

            self.assertTrue(info["available"])
            self.assertIn("data-migrator-worker", info["version"])
            self.assertEqual(len(info["sha256"]), 64)
            self.assertIn("pg_dws_zero_parse_copy_pipe", info["capabilities"].get("features", []))

            st = client.post("/api/modules/data_migrator/sidecar/selftest")
            self.assertEqual(st.status_code, 200)
            bench = st.json()["selftest"]
            self.assertTrue(bench["ok"])
            self.assertEqual(bench["rows_verified"], 60000)
            self.assertGreater(bench["csv_scan_mb_per_sec"], 10.0)

            # 上传真实编译产物到 Layer 2 托管目录并校验路径严格脱敏
            from dataog_plugins.data_migrator.sidecar_bridge import resolve_active_sidecar_binary

            real_bin = resolve_active_sidecar_binary(app.state.platform_ctx.store)
            self.assertTrue(real_bin and os.path.isfile(real_bin))
            with open(real_bin, "rb") as fh:
                bin_bytes = fh.read()
            up = self._asgi_multipart_post(
                app,
                "/api/modules/data_migrator/sidecar/upload",
                "file",
                "data-migrator-worker",
                bin_bytes,
            )
            self.assertEqual(up.status_code, 200)
            up_info = up.json()["sidecar"]
            self.assertTrue(up_info["available"])
            self.assertEqual(up_info["source"], "managed")
            self.assertNotIn(tmp, json.dumps(up_info, ensure_ascii=False))

    def test_08_rust_sidecar_cross_db_masking_upsert_and_resume_no_truncate(self) -> None:
        import types

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            ctx = app.state.platform_ctx

            # 创建独立源/目标 SQLite 数据库以强制走跨库 Rust Sidecar 通道（而非 Tier 0 同库内推）
            src_db = os.path.join(tmp, "src_big.sqlite3")
            tgt_db = os.path.join(tmp, "tgt_big.sqlite3")
            with contextlib.closing(sqlite3.connect(src_db)) as conn:
                conn.execute(
                    """
                    CREATE TABLE big_orders (
                        id INTEGER PRIMARY KEY,
                        cust_name TEXT,
                        phone TEXT,
                        id_no TEXT,
                        note TEXT,
                        amt REAL
                    )
                    """
                )
                rows_seed = [
                    (
                        i,
                        "张三" if i % 2 == 0 else "欧阳修",
                        f"138{i:08d}",
                        f"11010119900101{i:04d}",
                        f'line1\nline2,"quoted-{i}"' if i % 50 == 0 else (None if i % 17 == 0 else f"ok-{i}"),
                        round(i * 1.25, 2),
                    )
                    for i in range(1, 2001)
                ]
                conn.executemany("INSERT INTO big_orders VALUES (?, ?, ?, ?, ?, ?)", rows_seed)
                conn.commit()
            with contextlib.closing(sqlite3.connect(tgt_db)) as conn:
                conn.execute("CREATE TABLE _init (x INT)")
                conn.commit()

            # 在离线 ConnectionHub 中注册源/目标独立连接，并按 sqlite_path 打开只读会话
            src_p = types.SimpleNamespace(
                connection_id="conn_src_big",
                name="源SQLite大表",
                db_type="SQLITE",
                host="",
                port=0,
                sqlite_path=src_db,
                dbname=src_db,
                default_schema="main",
                standard_format="AUTO",
            )
            tgt_p = types.SimpleNamespace(
                connection_id="conn_tgt_big",
                name="目标SQLite大表",
                db_type="SQLITE",
                host="",
                port=0,
                sqlite_path=tgt_db,
                dbname=tgt_db,
                default_schema="main",
                standard_format="AUTO",
            )
            ctx.connection_hub._profiles["conn_src_big"] = src_p
            ctx.connection_hub._profiles["conn_tgt_big"] = tgt_p

            @contextlib.contextmanager
            def _multi_readonly(connection_id: str, timeout_sec: int = 12):
                _ = timeout_sec
                prof = ctx.connection_hub.require_profile(connection_id)
                conn = sqlite3.connect(f"file:{prof.sqlite_path}?mode=ro", uri=True, timeout=10.0)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA query_only = ON;")
                try:
                    yield conn
                finally:
                    conn.close()

            ctx.connection_hub.readonly_session = _multi_readonly

            client.put(
                "/api/modules/data_migrator/guards/conn_tgt_big",
                json={"env_tier": "DEV", "write_locked": False},
            )

            # 1) 2000 行跨库 Rust Sidecar 并发脱敏迁移（含多行引号、NULL 与派生列）
            run = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": "conn_src_big",
                    "tgt_conn_id": "conn_tgt_big",
                    "write_mode": "recreate",
                    "perf_preset": "balanced",
                    "run_sync": True,
                    "variables": {"biz_date": "20261212"},
                    "tables": [
                        {
                            "src_schema": "main",
                            "src_table": "big_orders",
                            "tgt_table": "big_orders_out",
                            "key_columns": ["id"],
                            "column_mappings": [
                                {"source_column": "id", "target_column": "id", "target_type": "INTEGER", "keep": True, "mask_rule": "none"},
                                {"source_column": "cust_name", "target_column": "cust_name", "target_type": "TEXT", "keep": True, "mask_rule": "name"},
                                {"source_column": "phone", "target_column": "phone", "target_type": "TEXT", "keep": True, "mask_rule": "phone"},
                                {"source_column": "id_no", "target_column": "id_no", "target_type": "TEXT", "keep": True, "mask_rule": "id_card"},
                                {"source_column": "note", "target_column": "note", "target_type": "TEXT", "keep": True, "mask_rule": "none"},
                                {"source_column": "amt", "target_column": "amt", "target_type": "REAL", "keep": True, "mask_rule": "none"},
                            ],
                            "derived_columns": [
                                {"expr": "'${biz_date}'", "target_column": "etl_dt", "target_type": "TEXT", "keep": True}
                            ],
                        }
                    ],
                },
            )
            self.assertEqual(run.status_code, 200)
            job = run.json()["job"]
            self.assertEqual(job["status"], "done")
            sc_status = client.get("/api/modules/data_migrator/sidecar").json()["sidecar"]
            if sc_status.get("available"):
                self.assertIn("Rust", job["engine_used"])
            self.assertEqual(job["rows_done"], 2000)

            from dataog_plugins.data_migrator.masking import mask_id_card, mask_name, mask_phone

            with contextlib.closing(sqlite3.connect(tgt_db)) as conn:
                cnt = conn.execute("SELECT COUNT(*) FROM big_orders_out").fetchone()[0]
                r50 = conn.execute(
                    "SELECT cust_name, phone, id_no, note, etl_dt FROM big_orders_out WHERE id = 50"
                ).fetchone()
                r17 = conn.execute("SELECT note FROM big_orders_out WHERE id = 17").fetchone()
            self.assertEqual(cnt, 2000)
            self.assertEqual(r50[0], mask_name("张三"))
            self.assertEqual(r50[1], mask_phone("13800000050"))
            self.assertEqual(r50[2], mask_id_card("110101199001010050"))
            self.assertEqual(r50[3], 'line1\nline2,"quoted-50"')
            self.assertEqual(r50[4], "20261212")
            self.assertIsNone(r17[0])

            # 2) Rust Sidecar 跨库 STAGE_UPSERT（修改一条并重灌）
            with contextlib.closing(sqlite3.connect(tgt_db)) as conn:
                conn.execute("UPDATE big_orders_out SET amt = -999.0 WHERE id = 1")
                conn.commit()
            up_res = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": "conn_src_big",
                    "tgt_conn_id": "conn_tgt_big",
                    "write_mode": "upsert",
                    "run_sync": True,
                    "tables": [
                        {
                            "src_schema": "main",
                            "src_table": "big_orders",
                            "tgt_table": "big_orders_out",
                            "key_columns": ["id"],
                            "where_sql": "id <= 5",
                        }
                    ],
                },
            )
            self.assertEqual(up_res.status_code, 200)
            self.assertEqual(up_res.json()["job"]["status"], "done")
            with contextlib.closing(sqlite3.connect(tgt_db)) as conn:
                amt1 = conn.execute("SELECT amt FROM big_orders_out WHERE id = 1").fetchone()[0]
                stgs = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '_dog_stg_%'"
                ).fetchall()
            self.assertAlmostEqual(float(amt1), 1.25, places=2)
            self.assertEqual(stgs, [])

            # 3) Rust Sidecar 断点续跑禁清表红线
            res_run = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": "conn_src_big",
                    "tgt_conn_id": "conn_tgt_big",
                    "write_mode": "truncate",
                    "run_sync": True,
                    "tables": [
                        {
                            "src_schema": "main",
                            "src_table": "big_orders",
                            "tgt_table": "big_orders_resume",
                            "shard_strategy": "custom",
                            "custom_predicates": ["id <= 10", "id > 10 AND id <= 20"],
                        }
                    ],
                },
            ).json()["job"]
            orig_id = res_run["job_id"]
            with contextlib.closing(sqlite3.connect(tgt_db)) as conn:
                conn.execute("DELETE FROM big_orders_resume WHERE id > 10")
                conn.commit()
            with ctx.store.module_db(scope="private") as pconn:
                pconn.execute("UPDATE plg_data_migrator_jobs SET status = 'paused' WHERE job_id = ?", (orig_id,))
                pconn.execute(
                    "UPDATE plg_data_migrator_shards SET status = 'pending', rows_done = 0 WHERE job_id = ? AND shard_idx = 1",
                    (orig_id,),
                )
            resumed = client.post(
                f"/api/modules/data_migrator/jobs/{orig_id}/resume",
                json={"mode": "unfinished", "run_sync": True},
            )
            self.assertEqual(resumed.status_code, 200)
            self.assertEqual(resumed.json()["job"]["status"], "done")
            with contextlib.closing(sqlite3.connect(tgt_db)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM big_orders_resume").fetchone()[0], 20)

    def test_09_rust_sidecar_zstd_dogarc_export_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            client.put(
                "/api/modules/data_migrator/guards/conn_demo_sqlite",
                json={"env_tier": "DEV", "write_locked": False},
            )

            sc_status = client.get("/api/modules/data_migrator/sidecar").json()["sidecar"]
            if not sc_status.get("available"):
                self.skipTest("当前纯 Python CI 环境未预编译 Rust Sidecar，跳过原生 Zstd .dogarc 压解校验")
            arc_dir = os.path.join(tmp, "zstd_pack.dogarc")
            exp = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "export",
                    "src_conn_id": "conn_demo_sqlite",
                    "archive_path": arc_dir,
                    "archive_compression": "zstd",
                    "run_sync": True,
                    "tables": [{"src_schema": "main", "src_table": "fact_transactions"}],
                },
            )
            self.assertEqual(exp.status_code, 200)
            job = exp.json()["job"]
            self.assertEqual(job["status"], "done")
            self.assertIn("Rust", job["engine_used"])
            zst_files = [f for f in os.listdir(arc_dir) if f.endswith(".csv.zst")]
            self.assertEqual(len(zst_files), 1)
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
                    "tables": [{"src_schema": "main", "src_table": "fact_transactions", "tgt_table": "fact_tx_zstd"}],
                },
            )
            self.assertEqual(rst.status_code, 200)
            self.assertEqual(rst.json()["job"]["status"], "done")
            self.assertEqual(rst.json()["job"]["rows_done"], 3)

    def test_10_async_nonblocking_start_and_sse_progress_stream(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            client.put(
                "/api/modules/data_migrator/guards/conn_demo_sqlite",
                json={"env_tier": "DEV", "write_locked": False},
            )

            t0 = time.perf_counter()
            started = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": "conn_demo_sqlite",
                    "tgt_conn_id": "conn_demo_sqlite",
                    "write_mode": "recreate",
                    "run_sync": False,
                    "tables": [{"src_schema": "main", "src_table": "fact_transactions", "tgt_table": "fact_async_copy"}],
                },
            )
            start_ms = (time.perf_counter() - t0) * 1000
            self.assertEqual(started.status_code, 200)
            self.assertLess(start_ms, 1500.0)
            job_id = started.json()["job_id"]

            # 消费 SSE 实时事件流直到 done
            sse_resp = client.get(f"/api/modules/data_migrator/jobs/{job_id}/events")
            self.assertEqual(sse_resp.status_code, 200)
            self.assertIn("text/event-stream", sse_resp.headers.get("content-type", ""))
            self.assertIn("event: progress", sse_resp.text)
            self.assertIn("event: done", sse_resp.text)

            detail = client.get(f"/api/modules/data_migrator/jobs/{job_id}").json()["job"]
            self.assertEqual(detail["status"], "done")
            self.assertEqual(detail["rows_done"], 3)

    def test_11_rust_sidecar_real_tcp_dws_copy_pipe_e2e(self) -> None:
        """在 localhost 启动真实 PostgreSQL/DWS v3 协议模拟服务端，端到端验证 Rust Sidecar
        Tier 1 COPY TO STDOUT -> 有界内存块环形管道 -> 多路并发 COPY FROM STDIN 零解析直通与实时遥测."""
        import hashlib
        import socket
        import struct
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            from dataog_plugins.data_migrator.sidecar_bridge import resolve_active_sidecar_binary, run_sidecar_ipc_job

            binary = resolve_active_sidecar_binary(app.state.platform_ctx.store)
            if not binary:
                self.skipTest("当前纯 Python CI 环境未预编译 Rust Sidecar，跳过本地 TCP DWS COPY 压测")

            total_seed_rows = 12000
            received_lock = threading.Lock()
            received_chunks: list[bytes] = []
            writer_conns_used = [0]

            def _send_be(sock: socket.socket, tag: bytes, payload: bytes) -> None:
                sock.sendall(tag + struct.pack("!I", len(payload) + 4) + payload)

            def _recv_exact(sock: socket.socket, n: int) -> bytes:
                buf = bytearray()
                while len(buf) < n:
                    chunk = sock.recv(n - len(buf))
                    if not chunk:
                        raise EOFError("eof")
                    buf.extend(chunk)
                return bytes(buf)

            def _recv_fe(sock: socket.socket) -> tuple[bytes, bytes]:
                hdr = _recv_exact(sock, 5)
                mlen = struct.unpack("!I", hdr[1:5])[0]
                body = _recv_exact(sock, mlen - 4) if mlen > 4 else b""
                return hdr[:1], body

            def _serve_client(conn: socket.socket, role: str) -> None:
                try:
                    # SSLRequest + Startup
                    raw_len = struct.unpack("!I", _recv_exact(conn, 4))[0]
                    body = _recv_exact(conn, raw_len - 4)
                    if raw_len == 8 and body == b"\x04\xd2\x16\x2f":
                        conn.sendall(b"N")
                        raw_len = struct.unpack("!I", _recv_exact(conn, 4))[0]
                        _recv_exact(conn, raw_len - 4)

                    # MD5 Auth
                    salt = b"\x01\x02\x03\x04"
                    _send_be(conn, b"R", struct.pack("!i", 5) + salt)
                    ptag, pbody = _recv_fe(conn)
                    assert ptag == b"p"
                    got_pwd = pbody.rstrip(b"\x00").decode("ascii")
                    inner = hashlib.md5(b"dws_passdws_user").hexdigest().encode("ascii")
                    exp_pwd = "md5" + hashlib.md5(inner + salt).hexdigest()
                    assert got_pwd == exp_pwd

                    _send_be(conn, b"R", struct.pack("!i", 0))
                    _send_be(conn, b"K", struct.pack("!ii", 1001, 2002))
                    _send_be(conn, b"Z", b"I")

                    while True:
                        tag, payload = _recv_fe(conn)
                        if tag == b"X":
                            break
                        sql = payload.rstrip(b"\x00").decode("utf-8", errors="replace").strip()
                        if sql.upper().startswith(("SET ", "BEGIN", "COMMIT", "CREATE ", "DROP ", "TRUNCATE ")):
                            _send_be(conn, b"C", b"OK\x00")
                            _send_be(conn, b"Z", b"I")
                        elif role == "src" and sql.upper().startswith("COPY (SELECT"):
                            _send_be(conn, b"H", struct.pack("!BHHH", 0, 2, 0, 0))
                            # 分块发送 12000 行含引号换行与 \N 空值的真实 CSV 线协议包
                            batch_lines = []
                            for i in range(1, total_seed_rows + 1):
                                if i % 1000 == 0:
                                    batch_lines.append(f'{i},"multi\nline""{i}"\n'.encode("utf-8"))
                                elif i % 100 == 0:
                                    batch_lines.append(f"{i},\\N\n".encode("utf-8"))
                                else:
                                    batch_lines.append(f"{i},dws_payload_row_{i:06d}_abcdefghijklmnopqrstuvwxyz\n".encode("utf-8"))
                                if len(batch_lines) >= 200:
                                    _send_be(conn, b"d", b"".join(batch_lines))
                                    batch_lines.clear()
                            if batch_lines:
                                _send_be(conn, b"d", b"".join(batch_lines))
                            _send_be(conn, b"c", b"")
                            _send_be(conn, b"C", f"COPY {total_seed_rows}\x00".encode("ascii"))
                            _send_be(conn, b"Z", b"I")
                        elif role == "tgt" and "FROM STDIN" in sql.upper():
                            with received_lock:
                                writer_conns_used[0] += 1
                            _send_be(conn, b"G", struct.pack("!BHHH", 0, 2, 0, 0))
                            local_buf = bytearray()
                            while True:
                                ctag, cdata = _recv_fe(conn)
                                if ctag == b"d":
                                    local_buf.extend(cdata)
                                elif ctag == b"c":
                                    break
                            with received_lock:
                                received_chunks.append(bytes(local_buf))
                            _send_be(conn, b"C", b"COPY 0\x00")
                            _send_be(conn, b"Z", b"T")
                        else:
                            _send_be(conn, b"C", b"OK\x00")
                            _send_be(conn, b"Z", b"I")
                except EOFError:
                    pass
                finally:
                    conn.close()

            stop_srv = threading.Event()

            def _start_mock_server(role: str) -> tuple[socket.socket, int, threading.Thread]:
                srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                srv.bind(("127.0.0.1", 0))
                srv.listen(32)
                srv.settimeout(0.2)
                port = srv.getsockname()[1]

                def _accept_loop() -> None:
                    while not stop_srv.is_set():
                        try:
                            c, _ = srv.accept()
                            threading.Thread(target=_serve_client, args=(c, role), daemon=True).start()
                        except socket.timeout:
                            continue
                        except OSError:
                            break

                th = threading.Thread(target=_accept_loop, daemon=True)
                th.start()
                return srv, port, th

            s_srv, s_port, s_th = _start_mock_server("src")
            t_srv, t_port, t_th = _start_mock_server("tgt")
            try:
                events: list[dict] = []
                envelope = {
                    "protocol_version": 1,
                    "job_id": "TEST-DWS-PIPE",
                    "job_mode": "db2db",
                    "table_key": "public.dws_fact",
                    "table_slug": "public_dws_fact",
                    "source": {
                        "db_type": "DWS",
                        "host": "127.0.0.1",
                        "port": s_port,
                        "dbname": "gaussdb",
                        "user": "dws_user",
                        "password": "dws_pass",
                        "sslmode": "prefer",
                    },
                    "target": {
                        "db_type": "DWS",
                        "host": "127.0.0.1",
                        "port": t_port,
                        "dbname": "gaussdb",
                        "user": "dws_user",
                        "password": "dws_pass",
                        "sslmode": "prefer",
                    },
                    "src_schema": "public",
                    "src_table": "dws_fact",
                    "tgt_schema": "public",
                    "tgt_table": "dws_fact_tgt",
                    "select_exprs": ['"id"', '"val"'],
                    "target_cols": ["id", "val"],
                    "column_mappings": [
                        {"source_column": "id", "target_column": "id", "keep": True, "mask_rule": "none"},
                        {"source_column": "val", "target_column": "val", "keep": True, "mask_rule": "none"},
                    ],
                    "mask_salt": "dataog-migrator",
                    "write_mode": "append",
                    "create_ddl": "",
                    "delete_where_sql": "",
                    "key_columns": [],
                    "auto_create_target": False,
                    "is_resume": False,
                    "shards": [
                        {"shard_id": "s0", "shard_idx": 0, "label": "全表流", "predicate_sql": "", "status": "pending"}
                    ],
                    "perf": {
                        "reader_concurrency": 1,
                        "writer_concurrency": 4,
                        "chunk_bytes_mb": 1,
                        "commit_bytes_mb": 8,
                        "memory_budget_mb": 256,
                        "lag_limit_ms": 0,
                        "shard_sleep_ms": 0,
                    },
                    "archive_path": "",
                    "archive_compression": "zstd",
                }
                done = run_sidecar_ipc_job(binary, envelope, on_event=events.append)
                self.assertTrue(done["ok"])
                self.assertEqual(done["rows_done"], total_seed_rows)
                self.assertEqual(done["done_shards"], 1)
                self.assertGreaterEqual(writer_conns_used[0], 1)

                # 解析目标端收到的所有 COPY IN CSV 记录，校验 12000 行（含跨行引号与 \N）零丢失！
                import csv
                import io

                all_csv = b"".join(received_chunks).decode("utf-8")
                parsed_rows = list(csv.reader(io.StringIO(all_csv)))
                self.assertEqual(len(parsed_rows), total_seed_rows)
                by_id = {int(r[0]): r[1] for r in parsed_rows}
                self.assertEqual(by_id[1000], 'multi\nline"1000')
                self.assertEqual(by_id[100], r"\N")
            finally:
                stop_srv.set()
                s_srv.close()
                t_srv.close()
                s_th.join(timeout=2)
                t_th.join(timeout=2)

    def test_12_builtin_pg_dws_quote_aware_copy_pipe_unit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dev_host.create_dev_app(_ROOT, data_dir=tmp)
            from dataog_plugins.data_migrator.engines.base import CancelToken
            from dataog_plugins.data_migrator.engines.pg_dws import _MultiChunkCopyReader, _QuoteAwareCsvPipeSink

            chunks: list[tuple[bytes, int]] = []
            sink = _QuoteAwareCsvPipeSink(
                target_chunk_bytes=256 * 1024,
                on_chunk=lambda b, r: chunks.append((b, r)),
                cancel_token=CancelToken(),
            )
            payload = (
                b'1,"lineA\nlineB","a""b"\n'
                b"2,plain,val\n"
                b'3,"x\ny\nz",\\N\n'
            )
            # 模拟任意字节边界拆分写入
            sink.write(payload[:11])
            sink.write(payload[11:27])
            sink.write(payload[27:])
            sink.flush()

            self.assertEqual(sum(r for _, r in chunks), 3)
            reader = _MultiChunkCopyReader([b for b, _ in chunks])
            reconstructed = bytearray()
            while True:
                part = reader.read(7)
                if not part:
                    break
                reconstructed.extend(part)
            self.assertEqual(bytes(reconstructed), payload)

    def test_13_sidecar_toggle_fallback_and_empty_table_edge_case(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            client.put(
                "/api/modules/data_migrator/guards/conn_demo_sqlite",
                json={"env_tier": "DEV", "write_locked": False},
            )

            # 创建 0 行空表验证 Rust 与内置双引擎均能平滑处理
            db_path = os.path.join(tmp, "demo_warehouse.sqlite3")
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                conn.execute("CREATE TABLE empty_src (id INTEGER PRIMARY KEY, name TEXT)")
                conn.commit()

            # 1) 启用 Sidecar 时导出空表
            arc_dir = os.path.join(tmp, "empty_arc.dogarc")
            r1 = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "export",
                    "src_conn_id": "conn_demo_sqlite",
                    "archive_path": arc_dir,
                    "archive_compression": "gzip",
                    "run_sync": True,
                    "tables": [{"src_schema": "main", "src_table": "empty_src"}],
                },
            )
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.json()["job"]["status"], "done")
            self.assertEqual(r1.json()["job"]["rows_done"], 0)

            # 2) 手动关闭 Sidecar 后优雅回退内置引擎仍 100% 正常工作
            off = client.put("/api/modules/data_migrator/sidecar", json={"enabled": False})
            self.assertEqual(off.status_code, 200)
            self.assertFalse(off.json()["sidecar"]["available"])

            arc_dir2 = os.path.join(tmp, "builtin_arc.dogarc")
            r2 = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "export",
                    "src_conn_id": "conn_demo_sqlite",
                    "archive_path": arc_dir2,
                    "archive_compression": "gzip",
                    "run_sync": True,
                    "tables": [{"src_schema": "main", "src_table": "fact_transactions"}],
                },
            )
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.json()["job"]["status"], "done")
            self.assertIn("内置", r2.json()["job"]["engine_used"])
            self.assertEqual(r2.json()["job"]["rows_done"], 3)

    def test_14_numeric_range_sharding_zero_gap_and_jdbc_routing_guard(self) -> None:
        import types

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            ctx = app.state.platform_ctx
            from dataog_plugins.data_migrator.planner import plan_table_shards, select_adaptive_highway

            # 1) 验证 JDBC 轨道的 KINGBASE / GBASE 绝不误路由至 Rust Sidecar
            kb_jdbc = types.SimpleNamespace(
                connection_id="kb_j",
                db_type="KINGBASE",
                driver_track="JDBC",
                host="",
                port=0,
                dbname="",
                jdbc_url="jdbc:kingbase8://10.0.0.1:54321/prod",
            )
            dws_native = types.SimpleNamespace(
                connection_id="dws_n",
                db_type="DWS",
                driver_track="NATIVE",
                host="10.0.0.2",
                port=8000,
                dbname="gaussdb",
            )
            hw_jdbc = select_adaptive_highway(
                job_mode="db2db",
                src_profile=kb_jdbc,
                tgt_profile=dws_native,
                column_mappings=[],
                rust_sidecar_ready=True,
            )
            self.assertEqual(hw_jdbc["engine"], "builtin")

            hw_dws = select_adaptive_highway(
                job_mode="db2db",
                src_profile=dws_native,
                tgt_profile=types.SimpleNamespace(
                    connection_id="dws_n2",
                    db_type="DWS",
                    driver_track="NATIVE",
                    host="10.0.0.3",
                    port=8000,
                    dbname="gaussdb",
                ),
                column_mappings=[],
                rust_sidecar_ready=True,
            )
            self.assertEqual(hw_dws["engine"], "rust_sidecar")
            self.assertEqual(hw_dws["tier"], 1)

            # 2) 验证 pg_stats 直方图滞后时，开区间两端 + 半开中段 100% 覆盖低于下界、高于上界、小数及 NULL 行
            class _FakePgCursor:
                def __init__(self) -> None:
                    self._res = None

                def execute(self, sql: str, params=None) -> None:
                    _ = params
                    s = sql.lower()
                    if "pg_class" in s:
                        self._res = (50000,)
                    elif "pg_stats" in s:
                        # 模拟 ANALYZE 滞后：直方图只覆盖 [100, 200, 300, 400]，表内实际有 10、250.5、99999 和 NULL
                        self._res = ("{100,200,300,400}",)
                    else:
                        self._res = None

                def fetchone(self):
                    return self._res

                def close(self) -> None:
                    pass

            class _FakePgConn:
                def cursor(self):
                    return _FakePgCursor()

                def rollback(self) -> None:
                    pass

            ctx.connection_hub._profiles["fake_dws"] = dws_native
            orig_ro = ctx.connection_hub.readonly_session

            @contextlib.contextmanager
            def _fake_ro(cid: str, timeout_sec: int = 12):
                _ = (cid, timeout_sec)
                yield _FakePgConn()

            ctx.connection_hub.readonly_session = _fake_ro
            try:
                plan = plan_table_shards(
                    ctx,
                    src_conn_id="fake_dws",
                    schema_name="public",
                    table_name="orders",
                    columns=[{"column_name": "id", "data_type": "NUMERIC(18,2)", "is_primary_key": True}],
                    highway=hw_dws,
                    perf_cfg={"reader_concurrency": 4, "writer_concurrency": 8, "null_fallback_shard": True},
                )
            finally:
                ctx.connection_hub.readonly_session = orig_ro

            self.assertEqual(plan["strategy_used"], "range_numeric")
            preds = [sh["predicate_sql"] for sh in plan["shards"]]
            # 验证真实 SQL 语义覆盖 10 (<100)、100、250.5 (小数)、99999 (>400)、NULL 且每行恰好命中 1 片！
            with contextlib.closing(sqlite3.connect(":memory:")) as mem:
                mem.execute('CREATE TABLE t ("id" REAL)')
                sample_vals = [10, 100, 150, 200, 250.5, 300, 400, 99999, None]
                mem.executemany('INSERT INTO t VALUES (?)', [(v,) for v in sample_vals])
                hits = []
                for p in preds:
                    rows = [r[0] for r in mem.execute(f"SELECT \"id\" FROM t WHERE {p}").fetchall()]
                    hits.extend(rows)
            self.assertEqual(len(hits), len(sample_vals))
            self.assertEqual(sorted(x for x in hits if x is not None), sorted(x for x in sample_vals if x is not None))
            self.assertEqual(sum(1 for x in hits if x is None), 1)

    def test_15_quote_aware_pipe_sink_no_split_inside_historical_quoted_newline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dev_host.create_dev_app(_ROOT, data_dir=tmp)
            from dataog_plugins.data_migrator.engines.base import CancelToken
            from dataog_plugins.data_migrator.engines.pg_dws import _QuoteAwareCsvPipeSink

            chunks: list[tuple[bytes, int]] = []
            sink = _QuoteAwareCsvPipeSink(
                target_chunk_bytes=256 * 1024,
                on_chunk=lambda b, r: chunks.append((b, r)),
                cancel_token=CancelToken(),
            )
            # 构造临界输入：第 1 批恰好包含多列且最后一个已闭合跨行引号字段使总长度接近 target_bytes，无未加引号换行；
            # 第 2 批不含双引号且不含换行使总长度超过 target_bytes —— 绝不可在历史引号内换行处劈断！
            pad_a = b"a" * (64 * 1024)
            part1 = b'1,' + pad_a + b',' + pad_a + b',' + pad_a + b',"' + (b"b" * (64 * 1024 - 16)) + b'\nline2"'
            part2 = b",tail_col_no_quote_no_nl"
            part3 = b"\n2,c1,c2,c3,second_row,ok\n"
            sink.write(part1)
            sink.write(part2)
            # part2 到达后仍无引号外换行，绝不可误切出残缺块！
            self.assertEqual(len(chunks), 0)
            sink.write(part3)
            sink.flush()

            import csv
            import io

            self.assertGreaterEqual(len(chunks), 1)
            for ch_bytes, ch_rows in chunks:
                parsed = list(csv.reader(io.StringIO(ch_bytes.decode("utf-8"))))
                self.assertEqual(len(parsed), ch_rows)
            all_rows = []
            for ch_bytes, _ in chunks:
                all_rows.extend(csv.reader(io.StringIO(ch_bytes.decode("utf-8"))))
            self.assertEqual(len(all_rows), 2)
            self.assertTrue(all_rows[0][4].endswith("\nline2"))
            self.assertEqual(all_rows[0][5], "tail_col_no_quote_no_nl")
            self.assertEqual(all_rows[1], ["2", "c1", "c2", "c3", "second_row", "ok"])

    def test_16_dogarc_restore_column_drop_and_rename_projection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            client.put(
                "/api/modules/data_migrator/guards/conn_demo_sqlite",
                json={"env_tier": "DEV", "write_locked": False},
            )
            db_path = os.path.join(tmp, "demo_warehouse.sqlite3")
            sc_status = client.get("/api/modules/data_migrator/sidecar").json()["sidecar"]

            # 分别测试 Rust Sidecar (若可用) 与内置引擎，验证归档还原丢列+重命名 100% 准确
            modes_to_test = [("builtin", False, "gzip")]
            if sc_status.get("binary_found"):
                modes_to_test.insert(0, ("rust", True, "zstd"))

            for tag, enable_rust, comp in modes_to_test:
                client.put("/api/modules/data_migrator/sidecar", json={"enabled": enable_rust})
                arc_dir = os.path.join(tmp, f"proj_{tag}.dogarc")
                exp = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "export",
                        "src_conn_id": "conn_demo_sqlite",
                        "archive_path": arc_dir,
                        "archive_compression": comp,
                        "run_sync": True,
                        "tables": [{"src_schema": "main", "src_table": "fact_transactions"}],
                    },
                )
                self.assertEqual(exp.status_code, 200)
                self.assertEqual(exp.json()["job"]["status"], "done")

                tgt_tbl = f"fact_proj_{tag}"
                rst = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "restore",
                        "tgt_conn_id": "conn_demo_sqlite",
                        "archive_path": arc_dir,
                        "write_mode": "recreate",
                        "run_sync": True,
                        "tables": [
                            {
                                "src_schema": "main",
                                "src_table": "fact_transactions",
                                "tgt_table": tgt_tbl,
                                "column_mappings": [
                                    {"source_column": "tx_id", "target_column": "tx_id", "target_type": "TEXT", "keep": True},
                                    {"source_column": "cust_id", "target_column": "cust_id", "target_type": "TEXT", "keep": False},
                                    {"source_column": "tx_amt", "target_column": "amount_val", "target_type": "NUMERIC(18,2)", "keep": True},
                                    {"source_column": "ccy_code", "target_column": "ccy_code", "target_type": "TEXT", "keep": False},
                                    {"source_column": "tx_time", "target_column": "tx_time", "target_type": "TEXT", "keep": True},
                                ],
                            }
                        ],
                    },
                )
                self.assertEqual(rst.status_code, 200)
                self.assertEqual(rst.json()["job"]["status"], "done")
                self.assertEqual(rst.json()["job"]["rows_done"], 3)

                with contextlib.closing(sqlite3.connect(db_path)) as conn:
                    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({tgt_tbl})").fetchall()]
                    row = conn.execute(f"SELECT tx_id, amount_val, tx_time FROM {tgt_tbl} WHERE tx_id = 'TX1001'").fetchone()
                self.assertEqual(cols, ["tx_id", "amount_val", "tx_time"])
                self.assertAlmostEqual(float(row[1]), 12800.50, places=2)

    def test_17_rust_sidecar_midflight_abort_and_writer_error_fast_stop(self) -> None:
        """端到端验证 Rust Sidecar 在慢速流式 DWS 传输中的秒级强停 (CancelRequest) 与目标写失败即时止损."""
        import socket
        import struct
        import threading
        import time

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            from dataog_plugins.data_migrator.sidecar_bridge import resolve_active_sidecar_binary, run_sidecar_ipc_job

            binary = resolve_active_sidecar_binary(app.state.platform_ctx.store)
            if not binary:
                self.skipTest("当前纯 Python CI 环境未预编译 Rust Sidecar，跳过秒级强停与写失败止损压测")

            def _send_be(sock: socket.socket, tag: bytes, payload: bytes) -> None:
                sock.sendall(tag + struct.pack("!I", len(payload) + 4) + payload)

            def _recv_exact(sock: socket.socket, n: int) -> bytes:
                buf = bytearray()
                while len(buf) < n:
                    chunk = sock.recv(n - len(buf))
                    if not chunk:
                        raise EOFError("eof")
                    buf.extend(chunk)
                return bytes(buf)

            def _recv_fe(sock: socket.socket) -> tuple[bytes, bytes]:
                hdr = _recv_exact(sock, 5)
                mlen = struct.unpack("!I", hdr[1:5])[0]
                body = _recv_exact(sock, mlen - 4) if mlen > 4 else b""
                return hdr[:1], body

            cancel_received = threading.Event()
            src_batches_sent = [0]
            mode_flag = ["slow_abort"]  # slow_abort | writer_fail
            stop_srv = threading.Event()

            def _serve(conn: socket.socket, role: str) -> None:
                try:
                    raw_len = struct.unpack("!I", _recv_exact(conn, 4))[0]
                    body = _recv_exact(conn, raw_len - 4)
                    # CancelRequest?
                    if raw_len == 16 and body[:4] == struct.pack("!I", 80877102):
                        cancel_received.set()
                        return
                    if raw_len == 8 and body == b"\x04\xd2\x16\x2f":
                        conn.sendall(b"N")
                        raw_len = struct.unpack("!I", _recv_exact(conn, 4))[0]
                        _recv_exact(conn, raw_len - 4)

                    _send_be(conn, b"R", struct.pack("!i", 0))
                    _send_be(conn, b"K", struct.pack("!ii", 7777, 8888))
                    _send_be(conn, b"Z", b"I")

                    while not stop_srv.is_set():
                        tag, payload = _recv_fe(conn)
                        if tag == b"X":
                            break
                        sql = payload.rstrip(b"\x00").decode("utf-8", errors="replace").strip()
                        if sql.upper().startswith(("SET ", "BEGIN", "COMMIT", "ROLLBACK")):
                            _send_be(conn, b"C", b"OK\x00")
                            _send_be(conn, b"Z", b"I")
                        elif role == "src" and sql.upper().startswith("COPY (SELECT"):
                            _send_be(conn, b"H", struct.pack("!BHHH", 0, 2, 0, 0))
                            row_blk = b"".join(f"{i},payload_{'x' * 80}\n".encode("ascii") for i in range(500))
                            for _ in range(400):
                                if stop_srv.is_set() or cancel_received.is_set():
                                    break
                                src_batches_sent[0] += 1
                                try:
                                    _send_be(conn, b"d", row_blk)
                                except OSError:
                                    break
                                if mode_flag[0] == "slow_abort":
                                    time.sleep(0.05)
                                elif mode_flag[0] == "writer_fail":
                                    # 限速模拟真实流式源端（400 批约 4s），避免 Linux 高速回环在目标报错前 30ms 内全部灌入 64MB 通道
                                    time.sleep(0.01)
                            try:
                                _send_be(conn, b"c", b"")
                                _send_be(conn, b"C", b"COPY 0\x00")
                                _send_be(conn, b"Z", b"I")
                            except OSError:
                                pass
                        elif role == "tgt" and "FROM STDIN" in sql.upper():
                            if mode_flag[0] == "writer_fail":
                                _send_be(conn, b"E", b"C23505\x00Mduplicate key value violates unique constraint\x00\x00")
                                _send_be(conn, b"Z", b"E")
                            else:
                                _send_be(conn, b"G", struct.pack("!BHHH", 0, 2, 0, 0))
                                while True:
                                    ct, _ = _recv_fe(conn)
                                    if ct in (b"c", b"f"):
                                        break
                                _send_be(conn, b"C", b"COPY 0\x00")
                                _send_be(conn, b"Z", b"T")
                        else:
                            _send_be(conn, b"C", b"OK\x00")
                            _send_be(conn, b"Z", b"I")
                except (EOFError, OSError):
                    pass
                finally:
                    conn.close()

            def _start_srv(role: str):
                srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                srv.bind(("127.0.0.1", 0))
                srv.listen(32)
                srv.settimeout(0.2)
                port = srv.getsockname()[1]

                def _loop():
                    while not stop_srv.is_set():
                        try:
                            c, _ = srv.accept()
                            threading.Thread(target=_serve, args=(c, role), daemon=True).start()
                        except socket.timeout:
                            continue
                        except OSError:
                            break

                th = threading.Thread(target=_loop, daemon=True)
                th.start()
                return srv, port, th

            s_srv, s_port, s_th = _start_srv("src")
            t_srv, t_port, t_th = _start_srv("tgt")
            try:
                base_env = {
                    "protocol_version": 1,
                    "job_id": "TEST-ABORT",
                    "job_mode": "db2db",
                    "table_key": "public.slow_tbl",
                    "table_slug": "public_slow_tbl",
                    "source": {"db_type": "DWS", "host": "127.0.0.1", "port": s_port, "dbname": "db", "user": "u", "password": "p", "sslmode": "disable"},
                    "target": {"db_type": "DWS", "host": "127.0.0.1", "port": t_port, "dbname": "db", "user": "u", "password": "p", "sslmode": "disable"},
                    "src_schema": "public",
                    "src_table": "slow_tbl",
                    "tgt_schema": "public",
                    "tgt_table": "slow_tbl_tgt",
                    "select_exprs": ['"id"', '"v"'],
                    "target_cols": ["id", "v"],
                    "column_mappings": [{"source_column": "id", "target_column": "id", "keep": True, "mask_rule": "none"}],
                    "write_mode": "append",
                    "auto_create_target": False,
                    "shards": [{"shard_id": "s0", "shard_idx": 0, "label": "s0", "predicate_sql": "", "status": "pending"}],
                    "perf": {"reader_concurrency": 1, "writer_concurrency": 2, "chunk_bytes_mb": 1, "commit_bytes_mb": 8, "memory_budget_mb": 64},
                }

                # 子测试 A：运行 0.35s 后触发 force_abort，应在 <2.5s 内发出真实 PG CancelRequest 并退出！
                mode_flag[0] = "slow_abort"
                t0 = time.perf_counter()
                abort_now = [False]

                def _trigger():
                    time.sleep(0.35)
                    abort_now[0] = True

                threading.Thread(target=_trigger, daemon=True).start()
                run_sidecar_ipc_job(binary, base_env, cancel_check=lambda: "abort" if abort_now[0] else "")
                elapsed = time.perf_counter() - t0
                self.assertTrue(cancel_received.is_set(), "强停必须向 DWS 发送原生 CancelRequest")
                self.assertLess(elapsed, 3.0)

                # 子测试 B：目标端 COPY IN 报错后，源端读取器必须立即止损（绝不跑完 400 批！）
                mode_flag[0] = "writer_fail"
                cancel_received.clear()
                src_batches_sent[0] = 0
                done_fail = run_sidecar_ipc_job(binary, base_env)
                self.assertFalse(done_fail["ok"])
                self.assertIn("23505", json.dumps(done_fail.get("errors") or []))
                self.assertLess(src_batches_sent[0], 200)
            finally:
                stop_srv.set()
                s_srv.close()
                t_srv.close()
                s_th.join(timeout=2)
                t_th.join(timeout=2)

    def test_18_headless_cli_plan_execution_and_frontend_contract(self) -> None:
        """验证无密码 CLI 清单端到端执行与前端平台 API 签名契约对齐."""
        import subprocess

        # 1) 验证前端关键平台 API 调用契约（防回归：SSE onEvent 位置参数、pickLocalFile 字符串参数、downloadApiFile 对象参数）
        with open(os.path.join(_ROOT, "frontend", "views", "wizard_view.js"), "r", encoding="utf-8") as fh:
            wjs = fh.read()
        self.assertIn("onEvent: (event, data) =>", wjs)
        self.assertNotIn("onEvent: ({ event, data })", wjs)

        with open(os.path.join(_ROOT, "frontend", "views", "sheets.js"), "r", encoding="utf-8") as fh:
            sjs = fh.read()
        self.assertNotIn("pickLocalFile({", sjs)
        self.assertIn('pickLocalFile("")', sjs)

        with open(os.path.join(_ROOT, "frontend", "api.js"), "r", encoding="utf-8") as fh:
            ajs = fh.read()
        self.assertIn("fallbackName:", ajs)

        # 2) 验证 Rust Sidecar 独立无界面 CLI (`data-migrator-worker run --plan ...`) 真实搬运
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            from dataog_plugins.data_migrator.sidecar_bridge import resolve_active_sidecar_binary

            binary = resolve_active_sidecar_binary(app.state.platform_ctx.store)
            if not binary:
                return
            src_db = os.path.join(tmp, "cli_src.sqlite3")
            tgt_db = os.path.join(tmp, "cli_tgt.sqlite3")
            with contextlib.closing(sqlite3.connect(src_db)) as conn:
                conn.execute("CREATE TABLE cli_t (id INTEGER PRIMARY KEY, phone TEXT)")
                conn.executemany("INSERT INTO cli_t VALUES (?, ?)", [(1, "13812348899"), (2, "13900001111")])
                conn.commit()
            plan_path = os.path.join(tmp, "headless.plan.json")
            plan_doc = {
                "schema_version": 1,
                "plan_id": "PLN-CLI",
                "name": "CLI Test",
                "job_mode": "db2db",
                "write_mode": "recreate",
                "perf_preset": "gentle",
                "variables": {"biz_date": "20261212"},
                "source": {"db_type": "SQLITE", "sqlite_path": src_db},
                "target": {"db_type": "SQLITE", "sqlite_path": tgt_db},
                "tables": [
                    {
                        "src_schema": "main",
                        "src_table": "cli_t",
                        "tgt_schema": "main",
                        "tgt_table": "cli_t_out",
                        "create_ddl": 'CREATE TABLE IF NOT EXISTS "cli_t_out" ("id" INTEGER, "phone" TEXT, "batch_dt" TEXT)',
                        "column_mappings": [
                            {"source_column": "id", "target_column": "id", "keep": True, "mask_rule": "none"},
                            {"source_column": "phone", "target_column": "phone", "keep": True, "mask_rule": "phone"},
                        ],
                        "derived_columns": [
                            {"expr": "'${biz_date}'", "target_column": "batch_dt", "target_type": "TEXT", "keep": True}
                        ],
                    }
                ],
            }
            with open(plan_path, "w", encoding="utf-8") as fh:
                json.dump(plan_doc, fh)

            proc = subprocess.run([binary, "run", "--plan", plan_path], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
            with contextlib.closing(sqlite3.connect(tgt_db)) as conn:
                rows = conn.execute("SELECT id, phone, batch_dt FROM cli_t_out ORDER BY id").fetchall()
            self.assertEqual(rows, [(1, "138****8899", "20261212"), (2, "139****1111", "20261212")])

    def test_19_schema_memoization_and_live_job_get_short_circuit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            ctx = app.state.platform_ctx
            from dataog_plugins.data_migrator.service import DataMigratorService, _LIVE_JOBS, _LIVE_JOBS_LOCK, _LiveJobState

            reg_calls = [0]
            orig_reg = ctx.store.register_table_schema

            def _counting_reg(*args, **kwargs):
                reg_calls[0] += 1
                return orig_reg(*args, **kwargs)

            ctx.store.register_table_schema = _counting_reg
            try:
                # 1) 稳态 API 请求与 Service 初始化：已按 (id(store), private_db_path, workspace_db_path) 记忆化，0 次 DDL 锁争用！
                DataMigratorService(ctx)
                DataMigratorService(ctx)
                self.assertEqual(client.get("/api/modules/data_migrator/overview").status_code, 200)
                self.assertEqual(client.get("/api/modules/data_migrator/plans").status_code, 200)
                self.assertEqual(reg_calls[0], 0)

                # 2) 热切换工作区 DB 路径后必须自动失效缓存并重建全部 10 张插件表，随后再次稳态 0 次 DDL！
                new_ws_db = os.path.join(tmp, "switched_workspace.db")
                with contextlib.closing(sqlite3.connect(new_ws_db)) as conn:
                    conn.execute("CREATE TABLE IF NOT EXISTS workspace_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                    conn.commit()
                ctx.store.workspace_db_path = new_ws_db
                DataMigratorService(ctx)
                self.assertEqual(reg_calls[0], 10)
                DataMigratorService(ctx)
                self.assertEqual(reg_calls[0], 10)
            finally:
                ctx.store.register_table_schema = orig_reg

            # 3) 运行中作业 GET /jobs/{job_id} 必须直读内存快照、零 SQLite 锁访问！
            live_id = "JOB-LIVE-SHORTCIRCUIT"
            live_state = _LiveJobState(live_id, 1, 4, "Rust COPY", mem_budget_mb=1024)
            live_state.add_progress(1234, 65536, 1024 * 1024)
            with _LIVE_JOBS_LOCK:
                _LIVE_JOBS[live_id] = live_state
            orig_mod_db = ctx.store.module_db
            try:
                def _forbid_sqlite(*args, **kwargs):
                    raise AssertionError("运行中任务 GET /jobs/{job_id} 不应触碰 SQLite！")

                ctx.store.module_db = _forbid_sqlite
                resp = client.get(f"/api/modules/data_migrator/jobs/{live_id}")
                self.assertEqual(resp.status_code, 200)
                body = resp.json()
                self.assertTrue(body["ok"])
                self.assertEqual(body["job"]["rows_done"], 1234)
                self.assertEqual(body["job"]["status"], "running")
            finally:
                ctx.store.module_db = orig_mod_db
                with _LIVE_JOBS_LOCK:
                    _LIVE_JOBS.pop(live_id, None)

    def test_20_sidecar_prestream_auth_fallback_vs_target_sql_error(self) -> None:
        import types
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            ctx = app.state.platform_ctx
            import dataog_plugins.data_migrator.service as svc_mod

            # 1) 错误分类器红线：仅连接/TLS/认证握手故障允许降级，目标 SQL/约束/DDL 错误严禁吞错降级
            self.assertTrue(svc_mod._is_sidecar_prestream_fallback_error("[28P01] Invalid username/password, login denied"))
            self.assertTrue(svc_mod._is_sidecar_prestream_fallback_error("不支持的 PG/DWS 认证机制 (code=10, method=3, len=80)"))
            self.assertTrue(svc_mod._is_sidecar_prestream_fallback_error("建立 TLS 会话失败: unexpected eof"))
            self.assertTrue(svc_mod._is_sidecar_prestream_fallback_error("Rust Sidecar 异常退出 (code=1): handshake failed"))
            self.assertFalse(svc_mod._is_sidecar_prestream_fallback_error("[23505] duplicate key value violates unique constraint"))
            self.assertFalse(svc_mod._is_sidecar_prestream_fallback_error('[42P01] relation "dw.missing" does not exist'))
            self.assertFalse(svc_mod._is_sidecar_prestream_fallback_error("[42601] syntax error at or near WITH"))
            self.assertFalse(svc_mod._is_sidecar_prestream_fallback_error("[22P02] invalid input syntax for type integer"))

            src_db = os.path.join(tmp, "fb_src.sqlite3")
            tgt_db = os.path.join(tmp, "fb_tgt.sqlite3")
            with contextlib.closing(sqlite3.connect(src_db)) as conn:
                conn.execute("CREATE TABLE fb_orders (id INTEGER PRIMARY KEY, val TEXT)")
                conn.executemany("INSERT INTO fb_orders VALUES (?, ?)", [(i, f"row-{i}") for i in range(1, 21)])
                conn.commit()
            with contextlib.closing(sqlite3.connect(tgt_db)) as conn:
                conn.execute("CREATE TABLE _init (x INT)")
                conn.commit()

            ctx.connection_hub._profiles["fb_src"] = types.SimpleNamespace(
                connection_id="fb_src",
                name="源库",
                db_type="SQLITE",
                driver_track="NATIVE",
                host="",
                port=0,
                sqlite_path=src_db,
                dbname=src_db,
                default_schema="main",
            )
            ctx.connection_hub._profiles["fb_tgt"] = types.SimpleNamespace(
                connection_id="fb_tgt",
                name="目标库",
                db_type="SQLITE",
                driver_track="NATIVE",
                host="",
                port=0,
                sqlite_path=tgt_db,
                dbname=tgt_db,
                default_schema="main",
            )

            @contextlib.contextmanager
            def _ro_sess(cid: str, timeout_sec: int = 12):
                _ = timeout_sec
                prof = ctx.connection_hub.require_profile(cid)
                c = sqlite3.connect(f"file:{prof.sqlite_path}?mode=ro", uri=True, timeout=10.0)
                c.row_factory = sqlite3.Row
                try:
                    yield c
                finally:
                    c.close()

            orig_ro = ctx.connection_hub.readonly_session
            ctx.connection_hub.readonly_session = _ro_sess
            try:
                client.put(
                    "/api/modules/data_migrator/guards/fb_tgt",
                    json={"env_tier": "DEV", "write_locked": False},
                )

                # Case A: 0 行握手认证失败 -> 自动重置分片并无缝回退至内置通道，20 行 100% 落库成功！
                def _fake_auth_fail(binary_path, envelope, *, on_event=None, cancel_check=None):
                    _ = (binary_path, cancel_check)
                    if on_event and envelope.get("shards"):
                        on_event({**envelope["shards"][0], "event": "shard_update", "status": "failed", "error_msg": "[28P01] login denied"})
                    return {
                        "event": "done",
                        "ok": False,
                        "rows_done": 0,
                        "bytes_done": 0,
                        "done_shards": 0,
                        "failed_shards": 1,
                        "sql_proofs": [],
                        "errors": ["[28P01] Invalid username/password, login denied"],
                        "archive_shards": [],
                    }

                with mock.patch.object(svc_mod, "resolve_active_sidecar_binary", return_value="/fake/sidecar"), \
                     mock.patch.object(svc_mod, "probe_sidecar_status", return_value={"available": True, "binary_found": True}), \
                     mock.patch.object(svc_mod, "run_sidecar_ipc_job", side_effect=_fake_auth_fail):
                    r_ok = client.post(
                        "/api/modules/data_migrator/jobs/start",
                        json={
                            "job_mode": "db2db",
                            "src_conn_id": "fb_src",
                            "tgt_conn_id": "fb_tgt",
                            "write_mode": "recreate",
                            "run_sync": True,
                            "tables": [{"src_schema": "main", "src_table": "fb_orders", "tgt_table": "fb_out_ok"}],
                        },
                    )
                self.assertEqual(r_ok.status_code, 200)
                j_ok = r_ok.json()["job"]
                self.assertEqual(j_ok["status"], "done")
                self.assertEqual(j_ok["failed_shards"], 0)
                self.assertEqual(j_ok["rows_done"], 20)
                self.assertIn("降级", j_ok["engine_used"])
                with contextlib.closing(sqlite3.connect(tgt_db)) as conn:
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM fb_out_ok").fetchone()[0], 20)

                # Case B: 目标约束冲突 (23505) -> 绝不降级，原样暴露业务错误！
                def _fake_sql_err(binary_path, envelope, *, on_event=None, cancel_check=None):
                    _ = (binary_path, envelope, on_event, cancel_check)
                    return {
                        "event": "done",
                        "ok": False,
                        "rows_done": 0,
                        "bytes_done": 0,
                        "done_shards": 0,
                        "failed_shards": 1,
                        "sql_proofs": [],
                        "errors": ["[23505] duplicate key value violates unique constraint"],
                        "archive_shards": [],
                    }

                with mock.patch.object(svc_mod, "resolve_active_sidecar_binary", return_value="/fake/sidecar"), \
                     mock.patch.object(svc_mod, "probe_sidecar_status", return_value={"available": True, "binary_found": True}), \
                     mock.patch.object(svc_mod, "run_sidecar_ipc_job", side_effect=_fake_sql_err):
                    r_fail = client.post(
                        "/api/modules/data_migrator/jobs/start",
                        json={
                            "job_mode": "db2db",
                            "src_conn_id": "fb_src",
                            "tgt_conn_id": "fb_tgt",
                            "write_mode": "recreate",
                            "run_sync": True,
                            "tables": [{"src_schema": "main", "src_table": "fb_orders", "tgt_table": "fb_out_err"}],
                        },
                    )
                self.assertEqual(r_fail.status_code, 200)
                j_fail = r_fail.json()["job"]
                self.assertEqual(j_fail["status"], "failed")
                self.assertIn("23505", j_fail["error_msg"])

                # Case C: 已写出部分行后断线 (rows_done > 0) -> 严禁降级重跑以防重复写入！
                def _fake_midstream_err(binary_path, envelope, *, on_event=None, cancel_check=None):
                    _ = (binary_path, envelope, on_event, cancel_check)
                    return {
                        "event": "done",
                        "ok": False,
                        "rows_done": 10,
                        "bytes_done": 1024,
                        "done_shards": 0,
                        "failed_shards": 1,
                        "sql_proofs": [],
                        "errors": ["握手读取失败: connection reset"],
                        "archive_shards": [],
                    }

                with mock.patch.object(svc_mod, "resolve_active_sidecar_binary", return_value="/fake/sidecar"), \
                     mock.patch.object(svc_mod, "probe_sidecar_status", return_value={"available": True, "binary_found": True}), \
                     mock.patch.object(svc_mod, "run_sidecar_ipc_job", side_effect=_fake_midstream_err):
                    r_mid = client.post(
                        "/api/modules/data_migrator/jobs/start",
                        json={
                            "job_mode": "db2db",
                            "src_conn_id": "fb_src",
                            "tgt_conn_id": "fb_tgt",
                            "write_mode": "recreate",
                            "run_sync": True,
                            "tables": [{"src_schema": "main", "src_table": "fb_orders", "tgt_table": "fb_out_mid"}],
                        },
                    )
                self.assertEqual(r_mid.status_code, 200)
                self.assertEqual(r_mid.json()["job"]["status"], "failed")
            finally:
                ctx.connection_hub.readonly_session = orig_ro

    def test_21_dws_partition_sharding_and_sql_generation(self) -> None:
        import socket
        import struct
        import threading
        import time
        import types

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            ctx = app.state.platform_ctx
            from dataog_plugins.data_migrator.engines.pg_dws import PgDwsAdapter
            from dataog_plugins.data_migrator.planner import plan_table_shards
            from dataog_plugins.data_migrator.sidecar_bridge import resolve_active_sidecar_binary, run_sidecar_ipc_job

            dws_prof = types.SimpleNamespace(
                connection_id="dws_part_src",
                db_type="DWS",
                driver_track="NATIVE",
                host="10.0.0.10",
                port=8000,
                dbname="gaussdb",
            )
            ctx.connection_hub._profiles["dws_part_src"] = dws_prof

            part_mode = ["three"]  # three | error | overflow

            class _FakeDwsCur:
                def __init__(self) -> None:
                    self._one = None
                    self._all = []

                def execute(self, sql: str, params=None) -> None:
                    _ = params
                    s = sql.lower()
                    if "set local statement_timeout" in s:
                        self._one = None
                        self._all = []
                    elif "from pg_class" in s:
                        self._one = (200000,)
                    elif "from pg_partition" in s:
                        if part_mode[0] == "error":
                            raise RuntimeError("permission denied for relation pg_partition")
                        if part_mode[0] == "grouped_513":
                            self._all = [(f"p_{i:04d}", 1000 + (i % 7) * 500) for i in range(513)]
                        elif part_mode[0] == "overflow":
                            self._all = [(f"p_{i:05d}", 100) for i in range(10001)]
                        else:
                            self._all = [("p_202610", 1000), ("p_202611", 2000), ("p_202612", 3000)]

                def fetchone(self):
                    return self._one

                def fetchall(self):
                    return self._all

                def close(self) -> None:
                    pass

            class _FakeDwsConn:
                def cursor(self):
                    return _FakeDwsCur()

                def rollback(self) -> None:
                    pass

            orig_ro = ctx.connection_hub.readonly_session

            @contextlib.contextmanager
            def _fake_dws_ro(cid: str, timeout_sec: int = 12):
                _ = (cid, timeout_sec)
                yield _FakeDwsConn()

            ctx.connection_hub.readonly_session = _fake_dws_ro
            try:
                hw = {"engine": "rust_sidecar", "tier": 1, "highway": "Tier 1 · Rust COPY 零解析直通"}
                # 无数值主键（VARCHAR 主键）的 DWS 分区表应自动按 pg_partition 切分为 3 个无重复分区切片！
                cols_no_num_pk = [{"column_name": "order_no", "data_type": "VARCHAR(32)", "is_primary_key": True}]
                plan = plan_table_shards(
                    ctx,
                    src_conn_id="dws_part_src",
                    schema_name="dw",
                    table_name="fact_orders",
                    columns=cols_no_num_pk,
                    highway=hw,
                    perf_cfg={"reader_concurrency": 4, "writer_concurrency": 8},
                    base_where="biz_date >= '20261001'",
                )
                self.assertEqual(plan["strategy_used"], "partition")
                self.assertEqual([s["partition_name"] for s in plan["shards"]], ["p_202610", "p_202611", "p_202612"])

                # Python PgDwsAdapter SQL 构造校验
                adapter = PgDwsAdapter("DWS")
                sql_part = adapter.build_select_sql(
                    "dw", "fact_orders", ['"order_no"'], "biz_date >= '20261001'", partition_name="p_202610"
                )
                self.assertEqual(
                    sql_part,
                    'SELECT "order_no" FROM "dw"."fact_orders" PARTITION ("p_202610") WHERE biz_date >= \'20261001\'',
                )

                # 513 个分区现在应通过 LPT 均衡打包为多路分组分片，全部 513 个分区一个不漏、绝不降级单流！
                part_mode[0] = "grouped_513"
                grp_plan = plan_table_shards(
                    ctx,
                    src_conn_id="dws_part_src",
                    schema_name="dw",
                    table_name="fact_orders",
                    columns=cols_no_num_pk,
                    highway=hw,
                    perf_cfg={"reader_concurrency": 4, "writer_concurrency": 8},
                )
                self.assertEqual(grp_plan["strategy_used"], "partition")
                self.assertEqual(len(grp_plan["shards"]), 32)
                all_grouped_parts = [pn for sh in grp_plan["shards"] for pn in (sh.get("partition_names") or [])]
                self.assertEqual(len(all_grouped_parts), 513)
                self.assertEqual(len(set(all_grouped_parts)), 513)

                # pg_partition 查询失败或超过 10000 分区上限时必须安全降级为单流扇出，绝不报错或静默漏分区！
                for mode_val in ("error", "overflow"):
                    part_mode[0] = mode_val
                    fb_plan = plan_table_shards(
                        ctx,
                        src_conn_id="dws_part_src",
                        schema_name="dw",
                        table_name="fact_orders",
                        columns=cols_no_num_pk,
                        highway=hw,
                        perf_cfg={"reader_concurrency": 4, "writer_concurrency": 8},
                    )
                    self.assertEqual(fb_plan["strategy_used"], "single_stream_fanout")
                    self.assertEqual(len(fb_plan["shards"]), 1)
            finally:
                ctx.connection_hub.readonly_session = orig_ro

            # 若 Rust Sidecar 二进制存在，验证真实 TCP COPY OUT SQL 包含 PARTITION ("p_202612")
            binary = resolve_active_sidecar_binary(ctx.store)
            if not binary:
                return

            seen_copy_sqls: list[str] = []
            stop_srv = threading.Event()

            def _send_be(sock: socket.socket, tag: bytes, payload: bytes) -> None:
                sock.sendall(tag + struct.pack("!I", len(payload) + 4) + payload)

            def _recv_exact(sock: socket.socket, n: int) -> bytes:
                buf = bytearray()
                while len(buf) < n:
                    ch = sock.recv(n - len(buf))
                    if not ch:
                        raise EOFError("eof")
                    buf.extend(ch)
                return bytes(buf)

            def _recv_fe(sock: socket.socket) -> tuple[bytes, bytes]:
                hdr = _recv_exact(sock, 5)
                mlen = struct.unpack("!I", hdr[1:5])[0]
                return hdr[:1], (_recv_exact(sock, mlen - 4) if mlen > 4 else b"")

            def _serve(conn: socket.socket) -> None:
                try:
                    raw_len = struct.unpack("!I", _recv_exact(conn, 4))[0]
                    body = _recv_exact(conn, raw_len - 4)
                    if raw_len == 8 and body == b"\x04\xd2\x16\x2f":
                        conn.sendall(b"N")
                        raw_len = struct.unpack("!I", _recv_exact(conn, 4))[0]
                        _recv_exact(conn, raw_len - 4)
                    _send_be(conn, b"R", struct.pack("!i", 0))
                    _send_be(conn, b"Z", b"I")
                    while not stop_srv.is_set():
                        tag, payload = _recv_fe(conn)
                        if tag == b"X":
                            break
                        sql = payload.rstrip(b"\x00").decode("utf-8", errors="replace").strip()
                        if sql.upper().startswith("COPY (SELECT"):
                            seen_copy_sqls.append(sql)
                            _send_be(conn, b"H", struct.pack("!BHHH", 0, 1, 0, 0))
                            _send_be(conn, b"d", b"ORD01\n")
                            _send_be(conn, b"c", b"")
                            _send_be(conn, b"C", b"COPY 1\x00")
                            _send_be(conn, b"Z", b"I")
                        elif "FROM STDIN" in sql.upper():
                            _send_be(conn, b"G", struct.pack("!BHHH", 0, 1, 0, 0))
                            while True:
                                ct, _ = _recv_fe(conn)
                                if ct in (b"c", b"f"):
                                    break
                            _send_be(conn, b"C", b"COPY 1\x00")
                            _send_be(conn, b"Z", b"T")
                        else:
                            _send_be(conn, b"C", b"OK\x00")
                            _send_be(conn, b"Z", b"I")
                except (EOFError, OSError):
                    pass
                finally:
                    conn.close()

            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 0))
            srv.listen(16)
            srv.settimeout(0.2)
            port = srv.getsockname()[1]

            def _loop():
                while not stop_srv.is_set():
                    try:
                        c, _ = srv.accept()
                        threading.Thread(target=_serve, args=(c,), daemon=True).start()
                    except socket.timeout:
                        continue
                    except OSError:
                        break

            th = threading.Thread(target=_loop, daemon=True)
            th.start()
            try:
                env = {
                    "protocol_version": 1,
                    "job_id": "TEST-DWS-PART",
                    "job_mode": "db2db",
                    "table_key": "dw.fact_orders",
                    "source": {"db_type": "DWS", "host": "127.0.0.1", "port": port, "dbname": "gaussdb", "user": "u", "password": "p", "sslmode": "disable"},
                    "target": {"db_type": "DWS", "host": "127.0.0.1", "port": port, "dbname": "gaussdb", "user": "u", "password": "p", "sslmode": "disable"},
                    "src_schema": "dw",
                    "src_table": "fact_orders",
                    "tgt_schema": "dw",
                    "tgt_table": "fact_orders_tgt",
                    "select_exprs": ['"order_no"'],
                    "target_cols": ["order_no"],
                    "column_mappings": [{"source_column": "order_no", "target_column": "order_no", "keep": True, "mask_rule": "none"}],
                    "write_mode": "append",
                    "auto_create_target": False,
                    "shards": [
                        {"shard_id": "p0", "shard_idx": 0, "label": "分区 p_202612", "partition_name": "p_202612", "predicate_sql": "biz_date='20261201'", "status": "pending"}
                    ],
                    "perf": {"reader_concurrency": 1, "writer_concurrency": 1, "chunk_bytes_mb": 1, "commit_bytes_mb": 8, "memory_budget_mb": 64},
                }
                done = run_sidecar_ipc_job(binary, env)
                self.assertTrue(done["ok"])
                self.assertEqual(done["rows_done"], 1)
                self.assertTrue(any('PARTITION ("p_202612") WHERE biz_date=\'20261201\'' in s for s in seen_copy_sqls), msg=seen_copy_sqls)
            finally:
                stop_srv.set()
                srv.close()
                th.join(timeout=2)

    def test_22_builtin_copy_pipe_2mb_warmup_streaming_and_frontend_contracts(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            ctx = app.state.platform_ctx
            from dataog_plugins.data_migrator.engines.base import CancelToken
            import dataog_plugins.data_migrator.engines.pg_dws as pg_mod
            from dataog_plugins.data_migrator.sidecar_bridge import _discover_sidecar_candidates

            # 1) 验证内置 PgDwsAdapter.stream_copy_pipe_shard：2MB buffer size、首段预热切块与流式实时遥测（不等 64MB COMMIT）
            seed_rows = 8000
            seed_payload = b"".join(
                (f'{i},"line1\nline2_{i}"\n' if i % 400 == 0 else f"{i},payload_{'x' * 120}_{i}\n").encode("utf-8")
                for i in range(1, seed_rows + 1)
            )
            seen_sizes: list[int] = []
            written_payloads: list[bytes] = []
            commits = [0]
            progress_events: list[tuple[int, int, int]] = []
            read_events: list[tuple[int, int, int]] = []

            class _MockCopyCur:
                def __init__(self, role: str) -> None:
                    self._role = role

                def copy_expert(self, sql: str, file_obj, size: int = 8192) -> None:
                    seen_sizes.append(size)
                    if self._role == "src":
                        # 按 64KB 切片推送模拟 COPY TO STDOUT
                        for off in range(0, len(seed_payload), 65536):
                            file_obj.write(seed_payload[off : off + 65536])
                    else:
                        buf = bytearray()
                        while True:
                            part = file_obj.read(size)
                            if not part:
                                break
                            buf.extend(part)
                        written_payloads.append(bytes(buf))

                def close(self) -> None:
                    pass

            class _MockCopyConn:
                def __init__(self, role: str) -> None:
                    self._role = role

                def cursor(self):
                    return _MockCopyCur(self._role)

                def commit(self) -> None:
                    commits[0] += 1

                def rollback(self) -> None:
                    pass

            @contextlib.contextmanager
            def _ro_mock(*args, **kwargs):
                yield _MockCopyConn("src")

            @contextlib.contextmanager
            def _rw_mock(*args, **kwargs):
                yield _MockCopyConn("tgt")

            adapter = pg_mod.PgDwsAdapter("DWS")
            with mock.patch.object(pg_mod, "open_readonly_conn", side_effect=_ro_mock), \
                 mock.patch.object(pg_mod, "open_writable_conn", side_effect=_rw_mock):
                tot_rows, tot_bytes = adapter.stream_copy_pipe_shard(
                    ctx,
                    src_conn_id="s",
                    tgt_conn_id="t",
                    select_sql='SELECT "id", "v" FROM "public"."demo"',
                    tgt_schema="public",
                    write_table="demo_tgt",
                    target_cols=["id", "v"],
                    fanout_writers=2,
                    chunk_bytes=8 * 1024 * 1024,
                    commit_bytes=64 * 1024 * 1024,
                    mem_budget_bytes=1024 * 1024 * 1024,
                    cancel_token=CancelToken(),
                    on_progress=lambda r, b, m: progress_events.append((r, b, m)),
                    on_read_progress=lambda r, b, m: read_events.append((r, b, m)),
                )

            self.assertEqual(tot_rows, seed_rows)
            self.assertEqual(tot_bytes, len(seed_payload))
            self.assertEqual(sum(r for r, _, _ in progress_events), seed_rows)
            self.assertEqual(sum(b for _, b, _ in progress_events), len(seed_payload))
            # 1 MB 数据在 8 MB chunk_bytes + 64 MB commit_bytes 下应由预热切块触发多次进度回调！
            self.assertGreaterEqual(len(progress_events), 2)
            self.assertGreaterEqual(len(read_events), 2)
            self.assertTrue(all(s == 2 * 1024 * 1024 for s in seen_sizes), msg=seen_sizes)
            self.assertGreaterEqual(commits[0], 1)

            # 2) 验证 sidecar_bridge 自动发现包含 exe_dir/plugins/data_migrator/sidecar/bin/
            cands = _discover_sidecar_candidates(ctx.store)
            self.assertTrue(
                any("plugins/data_migrator/sidecar/bin/" in disp for _, _, disp in cands),
                msg=cands,
            )

            # 3) 验证前端低速可读性、no-store 轮询防缓存与按钮防连点/忙碌态契约
            with open(os.path.join(_ROOT, "frontend", "api.js"), "r", encoding="utf-8") as fh:
                api_js = fh.read()
            self.assertIn('cache: "no-store"', api_js)

            with open(os.path.join(_ROOT, "frontend", "views", "wizard_view.js"), "r", encoding="utf-8") as fh:
                wiz_js = fh.read()
            with open(os.path.join(_ROOT, "frontend", "views", "csv_components.js"), "r", encoding="utf-8") as fh:
                comp_js = fh.read()
            wiz_bundle = wiz_js + "\n" + comp_js
            self.assertIn("function fmtSpeed(", wiz_bundle)
            self.assertIn("KB/s", wiz_bundle)
            self.assertIn("Math.max(...pts, 0.05)", wiz_js)
            self.assertIn('btn.textContent = "保存中..."', wiz_js)

            with open(os.path.join(_ROOT, "frontend", "views", "history_view.js"), "r", encoding="utf-8") as fh:
                hist_js = fh.read()
            self.assertIn('btn.textContent = "导出中..."', hist_js)
            self.assertIn('btn.textContent = "恢复中..."', hist_js)
            self.assertIn('btn.textContent = "续跑启动中..."', hist_js)

            with open(os.path.join(_ROOT, "frontend", "views", "plans_view.js"), "r", encoding="utf-8") as fh:
                plans_js = fh.read()
            self.assertIn('btn.textContent = "导出中..."', plans_js)
            self.assertIn('btn.textContent = "删除中..."', plans_js)
            self.assertIn('btn.textContent = "保存中..."', plans_js)

            with open(os.path.join(_ROOT, "frontend", "views", "sheets.js"), "r", encoding="utf-8") as fh:
                sheets_js = fh.read()
            self.assertIn('btn.textContent = "保存探测中..."', sheets_js)

    def test_23_rollback_accounting_live_race_low_speed_and_workspace_drop(self) -> None:
        import types
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            ctx = app.state.platform_ctx
            import dataog_plugins.data_migrator.service as svc_mod
            from dataog_plugins.data_migrator.engines.pg_dws import PgDwsAdapter, _format_pg_csv_cell
            from dataog_plugins.data_migrator.planner import probe_source_table_stats
            from dataog_plugins.data_migrator.storage_schema import ensure_migrator_schema

            # 1) 工作区表被卸载清理后，ensure_migrator_schema 必须自动失效记忆化缓存并重建工作区表
            for attr in ("_plugin_workspace_tables", "_workspace_tables"):
                tbls = getattr(ctx.store, attr, None)
                if isinstance(tbls, set):
                    tbls.discard("plg_data_migrator_plans")
            with ctx.store.module_db(scope="workspace") as c:
                c.execute("DROP TABLE IF EXISTS plg_data_migrator_plans")
            ensure_migrator_schema(ctx.store)
            with ctx.store.module_db(scope="workspace") as c:
                exists = c.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='plg_data_migrator_plans'"
                ).fetchone()
            self.assertIsNotNone(exists)

            # 2) OS 二进制启动/架构不兼容/openGauss 混合认证错误允许 0 行安全回退；目标 SQL/表权限错误严禁回退
            self.assertTrue(svc_mod._is_sidecar_prestream_fallback_error("[Errno 8] Exec format error"))
            self.assertTrue(svc_mod._is_sidecar_prestream_fallback_error("[WinError 193] %1 is not a valid Win32 application"))
            self.assertTrue(svc_mod._is_sidecar_prestream_fallback_error("不支持的 GaussDB/openGauss 混合认证 (AUTH_REQ_MD5SHA256, code=11)"))
            self.assertFalse(svc_mod._is_sidecar_prestream_fallback_error("ERROR: permission denied for table dw.orders"))

            # 3) 低速 4 KB/s 保留 4 位小数（0.0039 MB/s），绝不被截断成 0.0 MB/s
            st = svc_mod._LiveJobState("J-LOW", 1, 1, "builtin")
            st.started_ts -= 1.0
            st._window[0] = (st.started_ts, 0, 0)
            st.add_progress(40, 4096, 4096)
            self.assertGreater(st.mb_per_sec, 0.001)
            self.assertLess(st.mb_per_sec, 0.01)

            # 4) get_live_job_snapshot 仅在 status == 'running' 时返回内存快照，防止终态丢 receipt
            with svc_mod._LIVE_JOBS_LOCK:
                svc_mod._LIVE_JOBS["J-LOW"] = st
            try:
                self.assertIsNotNone(svc_mod.get_live_job_snapshot("J-LOW"))
                with st.lock:
                    st.status = "done"
                self.assertIsNone(svc_mod.get_live_job_snapshot("J-LOW"))
            finally:
                with svc_mod._LIVE_JOBS_LOCK:
                    svc_mod._LIVE_JOBS.pop("J-LOW", None)

            # 5) PgDwsAdapter.write_batch 精确区分 SQL NULL (\N) 与字面文本 "\\N" ("\\N")
            self.assertEqual(_format_pg_csv_cell(None), r"\N")
            self.assertEqual(_format_pg_csv_cell(r"\N"), r'"\N"')
            self.assertEqual(_format_pg_csv_cell('a,"b"'), '"a,""b"""')
            captured_csv: list[str] = []

            class _CapCur:
                def copy_expert(self, sql: str, fobj, size: int = 8192) -> None:
                    _ = (sql, size)
                    captured_csv.append(fobj.read())

                def close(self) -> None:
                    pass

            class _CapConn:
                def cursor(self):
                    return _CapCur()

                def commit(self) -> None:
                    pass

                def rollback(self) -> None:
                    pass

            adp = PgDwsAdapter("DWS")
            self.assertEqual(adp.write_batch(_CapConn(), "public", "t", ["c1", "c2"], [[None, r"\N"]]), 1)
            self.assertEqual(captured_csv[0], '\\N,"\\N"\n')

            # 6) 内置流式 COPY 推送进度后发生回滚：落盘 job.rows_done 与 SHA-256 审计回执必须精确归零（严禁虚报！）
            src_db = os.path.join(tmp, "rb_src.db")
            tgt_db = os.path.join(tmp, "rb_tgt.db")
            with contextlib.closing(sqlite3.connect(src_db)) as c:
                c.execute("CREATE TABLE t1 (id INT PRIMARY KEY, v TEXT)")
                c.execute("INSERT INTO t1 VALUES (1, 'a')")
                c.commit()
            with contextlib.closing(sqlite3.connect(tgt_db)) as c:
                c.execute("CREATE TABLE _x (a INT)")
                c.commit()
            ctx.connection_hub._profiles["rb_s"] = types.SimpleNamespace(
                connection_id="rb_s", name="S", db_type="SQLITE", driver_track="NATIVE",
                host="", port=0, sqlite_path=src_db, dbname=src_db, default_schema="main",
            )
            ctx.connection_hub._profiles["rb_t"] = types.SimpleNamespace(
                connection_id="rb_t", name="T", db_type="SQLITE", driver_track="NATIVE",
                host="", port=0, sqlite_path=tgt_db, dbname=tgt_db, default_schema="main",
            )
            client.put("/api/modules/data_migrator/guards/rb_t", json={"env_tier": "DEV", "write_locked": False})

            @contextlib.contextmanager
            def _ro_s(cid: str, timeout_sec: int = 12):
                _ = timeout_sec
                p = ctx.connection_hub.require_profile(cid)
                c = sqlite3.connect(f"file:{p.sqlite_path}?mode=ro", uri=True)
                c.row_factory = sqlite3.Row
                try:
                    yield c
                finally:
                    c.close()

            def _fake_rollback_decoupled(*args, **kwargs):
                _ = args
                kwargs["on_progress"](5000, 500000, 0)
                return {
                    "rows_done": 0,
                    "bytes_done": 0,
                    "done_shards": 0,
                    "failed_shards": 1,
                    "sql_proofs": [],
                    "errors": ["[23505] unique constraint violation"],
                }

            orig_ro = ctx.connection_hub.readonly_session
            ctx.connection_hub.readonly_session = _ro_s
            try:
                with mock.patch.object(svc_mod, "resolve_active_sidecar_binary", return_value=None), \
                     mock.patch.object(svc_mod, "probe_sidecar_status", return_value={"available": False, "binary_found": False}), \
                     mock.patch.object(svc_mod, "run_decoupled_db2db_table", side_effect=_fake_rollback_decoupled):
                    resp = client.post(
                        "/api/modules/data_migrator/jobs/start",
                        json={
                            "job_mode": "db2db",
                            "src_conn_id": "rb_s",
                            "tgt_conn_id": "rb_t",
                            "write_mode": "append",
                            "run_sync": True,
                            "tables": [{"src_schema": "main", "src_table": "t1", "tgt_table": "t1_out"}],
                        },
                    )
                self.assertEqual(resp.status_code, 200)
                job = resp.json()["job"]
                self.assertEqual(job["status"], "failed")
                self.assertEqual(job["rows_done"], 0)
                self.assertEqual(job["bytes_done"], 0)
                self.assertEqual(job["receipt"]["summary"]["total_rows"], 0)

                # 7) DWS 分区表父表 pg_class.reltuples=0 时，必须自动汇总 pg_partition.reltuples 补全预估行数
                ctx.connection_hub._profiles["dws_zero_parent"] = types.SimpleNamespace(
                    connection_id="dws_zero_parent", db_type="DWS", driver_track="NATIVE", host="10.0.0.1", port=8000, dbname="db",
                )

                class _PartCur:
                    def __init__(self) -> None:
                        self._one = None
                        self._all = []

                    def execute(self, sql: str, params=None) -> None:
                        _ = params
                        s = sql.lower()
                        if "from pg_class" in s:
                            self._one = (0,)
                        elif "from pg_partition" in s:
                            self._all = [("p1", 40000), ("p2", 45000)]

                    def fetchone(self):
                        return self._one

                    def fetchall(self):
                        return self._all

                    def close(self) -> None:
                        pass

                class _PartConn:
                    def cursor(self):
                        return _PartCur()

                @contextlib.contextmanager
                def _dws_zero_ro(cid: str, timeout_sec: int = 12):
                    _ = (cid, timeout_sec)
                    yield _PartConn()

                ctx.connection_hub.readonly_session = _dws_zero_ro
                st_part = probe_source_table_stats(ctx, "dws_zero_parent", "dw", "fact_part")
                self.assertEqual(st_part["estimated_rows"], 85000)
                self.assertEqual(st_part["partitions"], ["p1", "p2"])
            finally:
                ctx.connection_hub.readonly_session = orig_ro

            # 8) 前端防卡死/防永驻禁用契约检查
            with open(os.path.join(_ROOT, "frontend", "views", "wizard_view.js"), "r", encoding="utf-8") as fh:
                wjs = fh.read()
            self.assertIn("this.loadingPreflightVisible", wjs)
            self.assertIn("if (this.step !== 3) this.render();", wjs)
            with open(os.path.join(_ROOT, "frontend", "views", "sheets.js"), "r", encoding="utf-8") as fh:
                sjs = fh.read()
            self.assertIn('sel.value = c.env_tier || "UNCLASSIFIED"', sjs)

    def test_24_real_psycopg2_copy_expert_e2e_and_midstream_rollback(self) -> None:
        """使用真实 psycopg2 C 扩展直连 localhost mock PG v3 服务，验证 2MB copy_expert 流式管道与目标报错回滚."""
        import socket
        import struct
        import threading
        from unittest import mock

        try:
            import psycopg2
        except ImportError:
            self.skipTest("psycopg2 not installed")

        if "dataog_plugins.data_migrator.engines.pg_dws" not in sys.modules:
            with tempfile.TemporaryDirectory() as _boot_tmp:
                dev_host.create_dev_app(_ROOT, data_dir=_boot_tmp)

        import dataog_plugins.data_migrator.engines.pg_dws as pg_mod
        from dataog_plugins.data_migrator.engines.base import CancelToken

        def _send_be(sock: socket.socket, tag: bytes, payload: bytes) -> None:
            sock.sendall(tag + struct.pack("!I", len(payload) + 4) + payload)

        def _recv_exact(sock: socket.socket, n: int) -> bytes:
            buf = bytearray()
            while len(buf) < n:
                ch = sock.recv(n - len(buf))
                if not ch:
                    raise EOFError("eof")
                buf.extend(ch)
            return bytes(buf)

        def _recv_fe(sock: socket.socket) -> tuple[bytes, bytes]:
            hdr = _recv_exact(sock, 5)
            mlen = struct.unpack("!I", hdr[1:5])[0]
            return hdr[:1], (_recv_exact(sock, mlen - 4) if mlen > 4 else b"")

        seed_rows = 12000
        seed_payload = b"".join(
            (f'{i},"line1\nline2_{i}"\n' if i % 400 == 0 else f"{i},payload_{'x' * 90}_{i}\n").encode("utf-8")
            for i in range(1, seed_rows + 1)
        )
        received = bytearray()
        recv_lock = threading.Lock()
        stop_srv = threading.Event()
        fail_tgt = [False]

        def _serve(conn: socket.socket, role: str) -> None:
            try:
                raw_len = struct.unpack("!I", _recv_exact(conn, 4))[0]
                body = _recv_exact(conn, raw_len - 4)
                if raw_len == 8 and body == b"\x04\xd2\x16\x2f":
                    conn.sendall(b"N")
                    raw_len = struct.unpack("!I", _recv_exact(conn, 4))[0]
                    _recv_exact(conn, raw_len - 4)
                _send_be(conn, b"R", struct.pack("!i", 0))
                _send_be(conn, b"S", b"server_encoding\x00UTF8\x00")
                _send_be(conn, b"S", b"client_encoding\x00UTF8\x00")
                _send_be(conn, b"S", b"standard_conforming_strings\x00on\x00")
                _send_be(conn, b"K", struct.pack("!ii", 2222, 3333))
                _send_be(conn, b"Z", b"I")
                tx = b"I"
                while not stop_srv.is_set():
                    tag, payload = _recv_fe(conn)
                    if tag == b"X":
                        break
                    sql = payload.rstrip(b"\x00").decode("utf-8", errors="replace").strip()
                    up = sql.upper()
                    if up.startswith("BEGIN"):
                        tx = b"T"
                        _send_be(conn, b"C", b"BEGIN\x00")
                        _send_be(conn, b"Z", tx)
                    elif up.startswith("COMMIT"):
                        tx = b"I"
                        _send_be(conn, b"C", b"COMMIT\x00")
                        _send_be(conn, b"Z", tx)
                    elif up.startswith("ROLLBACK"):
                        tx = b"I"
                        _send_be(conn, b"C", b"ROLLBACK\x00")
                        _send_be(conn, b"Z", tx)
                    elif up.startswith(("SET ", "SHOW ")):
                        _send_be(conn, b"C", b"SET\x00")
                        _send_be(conn, b"Z", tx)
                    elif role == "src" and up.startswith("COPY (SELECT"):
                        _send_be(conn, b"H", struct.pack("!BHHH", 0, 2, 0, 0))
                        for off in range(0, len(seed_payload), 32768):
                            _send_be(conn, b"d", seed_payload[off : off + 32768])
                        _send_be(conn, b"c", b"")
                        _send_be(conn, b"C", f"COPY {seed_rows}\x00".encode("ascii"))
                        _send_be(conn, b"Z", tx)
                    elif role == "tgt" and "FROM STDIN" in up:
                        _send_be(conn, b"G", struct.pack("!BHHH", 0, 2, 0, 0))
                        local_buf = bytearray()
                        while True:
                            ct, cd = _recv_fe(conn)
                            if ct == b"d":
                                local_buf.extend(cd)
                            elif ct in (b"c", b"f"):
                                break
                        if fail_tgt[0]:
                            tx = b"E"
                            _send_be(conn, b"E", b"SERROR\x00C23505\x00Mduplicate key value violates unique constraint\x00\x00")
                            _send_be(conn, b"Z", tx)
                        else:
                            with recv_lock:
                                received.extend(local_buf)
                            _send_be(conn, b"C", b"COPY 1\x00")
                            _send_be(conn, b"Z", tx)
                    else:
                        _send_be(conn, b"C", b"OK\x00")
                        _send_be(conn, b"Z", tx)
            except (EOFError, OSError):
                pass
            finally:
                conn.close()

        def _start_srv(role: str):
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 0))
            srv.listen(16)
            srv.settimeout(0.2)
            port = srv.getsockname()[1]

            def _loop():
                while not stop_srv.is_set():
                    try:
                        c, _ = srv.accept()
                        threading.Thread(target=_serve, args=(c, role), daemon=True).start()
                    except socket.timeout:
                        continue
                    except OSError:
                        break

            th = threading.Thread(target=_loop, daemon=True)
            th.start()
            return srv, port, th

        s_srv, s_port, s_th = _start_srv("src")
        t_srv, t_port, t_th = _start_srv("tgt")
        try:
            @contextlib.contextmanager
            def _ro_conn(ctx, cid, timeout_sec=300):
                _ = (ctx, cid, timeout_sec)
                c = psycopg2.connect(host="127.0.0.1", port=s_port, dbname="db", user="u", password="p", sslmode="disable")
                try:
                    yield c
                finally:
                    c.close()

            @contextlib.contextmanager
            def _rw_conn(ctx, cid, timeout_sec=300):
                _ = (ctx, cid, timeout_sec)
                c = psycopg2.connect(host="127.0.0.1", port=t_port, dbname="db", user="u", password="p", sslmode="disable")
                try:
                    yield c
                finally:
                    c.close()

            adp = pg_mod.PgDwsAdapter("DWS")
            prog: list[tuple[int, int, int]] = []
            rprog: list[tuple[int, int, int]] = []
            with mock.patch.object(pg_mod, "open_readonly_conn", side_effect=_ro_conn), \
                 mock.patch.object(pg_mod, "open_writable_conn", side_effect=_rw_conn):
                rows, nbytes = adp.stream_copy_pipe_shard(
                    None,
                    src_conn_id="s",
                    tgt_conn_id="t",
                    select_sql='SELECT "id", "v" FROM "public"."demo"',
                    tgt_schema="public",
                    write_table="demo_tgt",
                    target_cols=["id", "v"],
                    fanout_writers=2,
                    chunk_bytes=2 * 1024 * 1024,
                    commit_bytes=64 * 1024 * 1024,
                    mem_budget_bytes=256 * 1024 * 1024,
                    cancel_token=CancelToken(),
                    on_progress=lambda r, b, m: prog.append((r, b, m)),
                    on_read_progress=lambda r, b, m: rprog.append((r, b, m)),
                )
                self.assertEqual(rows, seed_rows)
                self.assertEqual(nbytes, len(seed_payload))
                self.assertEqual(len(received), len(seed_payload))
                self.assertGreaterEqual(len(prog), 2)
                self.assertGreaterEqual(len(rprog), 2)

                # 目标 COPY IN 报错 23505 时必须干净回滚并透出根因错误
                fail_tgt[0] = True
                with self.assertRaises(Exception) as cm:
                    adp.stream_copy_pipe_shard(
                        None,
                        src_conn_id="s",
                        tgt_conn_id="t",
                        select_sql='SELECT "id", "v" FROM "public"."demo"',
                        tgt_schema="public",
                        write_table="demo_tgt",
                        target_cols=["id", "v"],
                        fanout_writers=2,
                        chunk_bytes=2 * 1024 * 1024,
                        commit_bytes=64 * 1024 * 1024,
                        mem_budget_bytes=256 * 1024 * 1024,
                        cancel_token=CancelToken(),
                    )
                self.assertIn("duplicate key", str(cm.exception).lower())
        finally:
            stop_srv.set()
            s_srv.close()
            t_srv.close()
            s_th.join(timeout=2)
            t_th.join(timeout=2)

    def test_25_streaming_copy_reader_eof_no_sentinel_steal_and_slow_commit_join(self) -> None:
        """确定性回归：验证 _StreamingCopyCommitReader EOF 绝不窃取兄弟哨兵，且队列满/慢提交时不丢哨兵、不丢行."""
        import queue as _queue
        import time as _time
        from unittest import mock

        if "dataog_plugins.data_migrator.engines.pg_dws" not in sys.modules:
            with tempfile.TemporaryDirectory() as _boot_tmp:
                dev_host.create_dev_app(_ROOT, data_dir=_boot_tmp)

        import dataog_plugins.data_migrator.engines.base as base_mod
        import dataog_plugins.data_migrator.engines.pg_dws as pg_mod
        from dataog_plugins.data_migrator.engines.base import BaseProtocolAdapter, CancelToken

        # 1) _StreamingCopyCommitReader: 首块 < 2MB 且队列中已存在 2 个 None 哨兵（双写场景）
        cq: "_queue.Queue[object]" = _queue.Queue(maxsize=4)
        cq.put((b"1,alpha\n2,beta\n", 2))
        first = cq.get_nowait()
        cq.put(None)  # Writer A 的 EOF 哨兵
        cq.put(None)  # Writer B 的 EOF 哨兵（绝不能被 Writer A 窃取！）

        done_events: list[tuple[int, int, int]] = []
        reader = pg_mod._StreamingCopyCommitReader(
            first_item=first,
            chunk_q=cq,
            commit_bytes=64 * 1024 * 1024,
            cancel_token=CancelToken(),
            writer_err=[],
            on_chunk_done=lambda r, rem, tot: done_events.append((r, rem, tot)),
        )
        # 第一次 read() 返回完整首块，并在同次循环中消费 1 个 None 将 eof 置 True
        first_out = reader.read(2 * 1024 * 1024)
        self.assertEqual(first_out, b"1,alpha\n2,beta\n")
        self.assertTrue(reader.eof)
        self.assertEqual(cq.qsize(), 1)  # Writer B 的 None 哨兵必须仍在队列中

        # 第二次 read()（psycopg2 copy_expert 的 EOF 探针）必须立即返回 b"" 且绝不触碰队列
        second_out = reader.read(2 * 1024 * 1024)
        self.assertEqual(second_out, b"")
        self.assertEqual(cq.qsize(), 1)  # 兄弟哨兵毫发无损！
        # 再调用一次依然幂等返回 b""
        self.assertEqual(reader.read(2 * 1024 * 1024), b"")
        self.assertEqual(cq.qsize(), 1)
        self.assertEqual(done_events, [(2, len(b"1,alpha\n2,beta\n"), len(b"1,alpha\n2,beta\n"))])
        # 验证单写场景（队列中无剩余哨兵）也不会阻塞
        self.assertIsNone(cq.get_nowait())
        cq.task_done()
        self.assertEqual(cq.qsize(), 0)
        self.assertEqual(reader.read(2 * 1024 * 1024), b"")

        # 2) stream_copy_pipe_shard: 满队列 + 目标慢提交(>0.7s，超过旧 0.5s 哨兵超时) + 单写/双写/空表
        for fanout in (1, 2):
            for total_rows in (0, 2000):
                payload = b"".join(f"{i},{'z' * 800}\n".encode("utf-8") for i in range(1, total_rows + 1))
                written_buf = bytearray()
                buf_lock = __import__("threading").Lock()

                class _FakeCur:
                    def __init__(self, role: str) -> None:
                        self.role = role

                    def copy_expert(self, sql: str, fobj: object, size: int = 8192) -> None:
                        _ = sql
                        if self.role == "src":
                            if payload:
                                for off in range(0, len(payload), 65536):
                                    fobj.write(payload[off : off + 65536])  # type: ignore[attr-defined]
                        else:
                            local = bytearray()
                            while True:
                                part = fobj.read(size)  # type: ignore[attr-defined]
                                if not part:
                                    break
                                local.extend(part)
                            with buf_lock:
                                written_buf.extend(local)

                    def close(self) -> None:
                        pass

                class _FakeConn:
                    def __init__(self, role: str) -> None:
                        self.role = role

                    def cursor(self) -> _FakeCur:
                        return _FakeCur(self.role)

                    def commit(self) -> None:
                        if self.role == "tgt" and total_rows > 0:
                            # 模拟 DWS 慢 COMMIT，确保队列持续满载超过旧 0.5s 超时窗口
                            _time.sleep(0.75)

                    def rollback(self) -> None:
                        pass

                @contextlib.contextmanager
                def _ro(_ctx, _cid, timeout_sec=300):
                    _ = timeout_sec
                    yield _FakeConn("src")

                @contextlib.contextmanager
                def _rw(_ctx, _cid, timeout_sec=300):
                    _ = timeout_sec
                    yield _FakeConn("tgt")

                adp = pg_mod.PgDwsAdapter("DWS")
                with mock.patch.object(pg_mod, "open_readonly_conn", side_effect=_ro), \
                     mock.patch.object(pg_mod, "open_writable_conn", side_effect=_rw):
                    r_cnt, b_cnt = adp.stream_copy_pipe_shard(
                        None,
                        src_conn_id="s",
                        tgt_conn_id="t",
                        select_sql='SELECT "id", "v" FROM "public"."t"',
                        tgt_schema="public",
                        write_table="t_out",
                        target_cols=["id", "v"],
                        fanout_writers=fanout,
                        chunk_bytes=256 * 1024,
                        commit_bytes=256 * 1024,
                        mem_budget_bytes=1024 * 1024,  # max_q = 4，必然触发满队列与慢提交竞争
                        cancel_token=CancelToken(),
                    )
                self.assertEqual(r_cnt, total_rows)
                self.assertEqual(b_cnt, len(payload))
                self.assertEqual(len(written_buf), len(payload))

        # 3) base.py run_decoupled_db2db_table: 满队列 + 慢写批(>0.7s) 时绝不丢哨兵，且单分片失败不泄漏背压配额
        class _SlowMemAdapter(BaseProtocolAdapter):
            dialect_name = "GENERIC"
            max_writer_concurrency = 4
            supports_native_copy_pipe = False

            def __init__(self, *, fail_shard_val: int = -1) -> None:
                self.fail_shard_val = fail_shard_val
                self.written: list[list[object]] = []
                self._lock = __import__("threading").Lock()

            def prepare_target_table(self, raw_conn, **kwargs):
                _ = (raw_conn, kwargs)
                return []

            def iter_read_batches(self, raw_conn, select_sql, batch_size, cancel_token):
                _ = (raw_conn, batch_size, cancel_token)
                # 通过 WHERE 区分分片
                base_val = 1000 if "shard_b" in select_sql else 0
                for b in range(6):
                    yield [[base_val + b * 10 + i, "v" * 64] for i in range(10)]

            def write_batch(self, raw_conn, schema_name, table_name, target_cols, rows, *, profile=None):
                _ = (raw_conn, schema_name, table_name, target_cols, profile)
                if self.fail_shard_val >= 0 and rows and int(rows[0][0]) >= self.fail_shard_val:
                    raise RuntimeError("injected target write failure")
                _time.sleep(0.18)  # 6 批总写耗时 > 0.7s，使有界队列满载
                with self._lock:
                    self.written.extend(rows)
                return len(rows)

        class _DummyCtx:
            class _Hub:
                def require_profile(self, cid: str):
                    return type("P", (), {"id": cid, "db_type": "GENERIC"})()

            connection_hub = _Hub()

        @contextlib.contextmanager
        def _dummy_conn(_ctx, _cid, timeout_sec=300):
            _ = timeout_sec
            yield object()

        ok_adp = _SlowMemAdapter()
        with mock.patch.object(base_mod, "open_readonly_conn", side_effect=_dummy_conn), \
             mock.patch.object(base_mod, "open_writable_conn", side_effect=_dummy_conn):
            res_ok = base_mod.run_decoupled_db2db_table(
                _DummyCtx(),
                src_conn_id="s",
                tgt_conn_id="t",
                src_adapter=ok_adp,
                tgt_adapter=ok_adp,
                src_schema="public",
                src_table="src_t",
                tgt_schema="public",
                tgt_table="tgt_t",
                select_exprs=['"id"', '"v"'],
                target_cols=["id", "v"],
                create_ddl="CREATE TABLE tgt_t (id INT, v TEXT)",
                write_mode="append",
                delete_where_sql="",
                key_cols=[],
                shards=[{"shard_id": "s1", "label": "shard_a", "predicate_sql": "1=1", "status": "pending"}],
                perf_cfg={
                    "batch_size": 10,
                    "memory_budget_mb": 32,
                    "reader_concurrency": 1,
                    "writer_concurrency": 2,
                },
                row_transformer=None,
                cancel_token=CancelToken(),
            )
        self.assertEqual(res_ok["failed_shards"], 0)
        self.assertEqual(res_ok["rows_done"], 60)
        self.assertEqual(len(ok_adp.written), 60)

        # 验证多片中一片报错时，另一片不会被泄漏的 in_flight_bytes 卡死
        fail_adp = _SlowMemAdapter(fail_shard_val=1000)
        with mock.patch.object(base_mod, "open_readonly_conn", side_effect=_dummy_conn), \
             mock.patch.object(base_mod, "open_writable_conn", side_effect=_dummy_conn):
            res_partial = base_mod.run_decoupled_db2db_table(
                _DummyCtx(),
                src_conn_id="s",
                tgt_conn_id="t",
                src_adapter=fail_adp,
                tgt_adapter=fail_adp,
                src_schema="public",
                src_table="src_t",
                tgt_schema="public",
                tgt_table="tgt_t",
                select_exprs=['"id"', '"v"'],
                target_cols=["id", "v"],
                create_ddl="CREATE TABLE tgt_t (id INT, v TEXT)",
                write_mode="append",
                delete_where_sql="",
                key_cols=[],
                shards=[
                    {"shard_id": "s_fail", "label": "shard_b", "predicate_sql": "'shard_b'='shard_b'", "status": "pending"},
                    {"shard_id": "s_ok", "label": "shard_a", "predicate_sql": "'shard_a'='shard_a'", "status": "pending"},
                ],
                perf_cfg={
                    "batch_size": 10,
                    "memory_budget_mb": 32,
                    "reader_concurrency": 2,
                    "writer_concurrency": 2,
                },
                row_transformer=None,
                cancel_token=CancelToken(),
            )
        self.assertEqual(res_partial["failed_shards"], 1)
        self.assertEqual(res_partial["done_shards"], 1)
        self.assertEqual(res_partial["rows_done"], 60)

    def test_26_source_error_rollback_fast_cancel_ipc_race_and_midcommit_abort(self) -> None:
        """深度回归：源端中途报错严禁提交部分数据（Python & Rust）、写错秒撤慢源、IPC首行无竞态、非阻塞强停与真 psycopg2 提交中强停."""
        import socket
        import struct
        import threading
        import time as _time
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            ctx = app.state.platform_ctx
            import dataog_plugins.data_migrator.engines.pg_dws as pg_mod
            from dataog_plugins.data_migrator.engines.base import CancelToken, JobAbortedError
            from dataog_plugins.data_migrator.sidecar_bridge import resolve_active_sidecar_binary, run_sidecar_ipc_job

            # 1) Python PgDwsAdapter: 源端中途报错必须回滚目标在途 COPY（commits == 0）且透出真实源端错误
            commits = [0]
            rollbacks = [0]
            writer_started = threading.Event()

            class _SrcFailCur:
                def __init__(self, role: str) -> None:
                    self.role = role

                def copy_expert(self, sql: str, fobj: object, size: int = 8192) -> None:
                    _ = sql
                    if self.role == "src":
                        fobj.write(b"1,hello_world\n" * 30000)  # type: ignore[attr-defined]
                        writer_started.wait(timeout=3.0)
                        _time.sleep(0.05)
                        raise RuntimeError("simulated source TCP reset mid-stream")
                    writer_started.set()
                    while True:
                        part = fobj.read(size)  # type: ignore[attr-defined]
                        if not part:
                            break

                def close(self) -> None:
                    pass

            class _SrcFailConn:
                def __init__(self, role: str) -> None:
                    self.role = role

                def cursor(self) -> _SrcFailCur:
                    return _SrcFailCur(self.role)

                def commit(self) -> None:
                    if self.role == "tgt":
                        commits[0] += 1

                def rollback(self) -> None:
                    if self.role == "tgt":
                        rollbacks[0] += 1

            @contextlib.contextmanager
            def _ro_sf(_ctx, _cid, timeout_sec=300):
                _ = timeout_sec
                yield _SrcFailConn("src")

            @contextlib.contextmanager
            def _rw_sf(_ctx, _cid, timeout_sec=300):
                _ = timeout_sec
                yield _SrcFailConn("tgt")

            adp = pg_mod.PgDwsAdapter("DWS")
            with mock.patch.object(pg_mod, "open_readonly_conn", side_effect=_ro_sf), \
                 mock.patch.object(pg_mod, "open_writable_conn", side_effect=_rw_sf):
                with self.assertRaises(RuntimeError) as cm:
                    adp.stream_copy_pipe_shard(
                        None,
                        src_conn_id="s",
                        tgt_conn_id="t",
                        select_sql='SELECT "a", "b" FROM "public"."t"',
                        tgt_schema="public",
                        write_table="t_out",
                        target_cols=["a", "b"],
                        fanout_writers=1,
                        chunk_bytes=2 * 1024 * 1024,
                        commit_bytes=64 * 1024 * 1024,
                        mem_budget_bytes=32 * 1024 * 1024,
                        cancel_token=CancelToken(),
                    )
            self.assertIn("source tcp reset", str(cm.exception).lower())
            self.assertEqual(commits[0], 0)
            self.assertGreaterEqual(rollbacks[0], 1)

            # 2) Python PgDwsAdapter: 目标写失败时立即并发取消慢源查询 (rconn.cancel)，绝不干等源表扫完
            src_cancelled = threading.Event()

            class _SlowSrcCur:
                def copy_expert(self, sql: str, fobj: object, size: int = 8192) -> None:
                    _ = (sql, size)
                    fobj.write(b"1,hello\n" * 45000)  # type: ignore[attr-defined]
                    if src_cancelled.wait(timeout=3.0):
                        raise RuntimeError("canceling statement due to user request")

                def close(self) -> None:
                    pass

            class _FailTgtCur:
                def copy_expert(self, sql: str, fobj: object, size: int = 8192) -> None:
                    _ = sql
                    fobj.read(size)  # type: ignore[attr-defined]
                    raise RuntimeError("[23505] duplicate key value violates unique constraint")

                def close(self) -> None:
                    pass

            class _SlowSrcConn:
                def cursor(self) -> _SlowSrcCur:
                    return _SlowSrcCur()

                def cancel(self) -> None:
                    src_cancelled.set()

                def rollback(self) -> None:
                    pass

            class _FailTgtConn:
                def cursor(self) -> _FailTgtCur:
                    return _FailTgtCur()

                def commit(self) -> None:
                    pass

                def rollback(self) -> None:
                    pass

            @contextlib.contextmanager
            def _ro_slow(_ctx, _cid, timeout_sec=300):
                _ = timeout_sec
                yield _SlowSrcConn()

            @contextlib.contextmanager
            def _rw_fail(_ctx, _cid, timeout_sec=300):
                _ = timeout_sec
                yield _FailTgtConn()

            t0 = _time.monotonic()
            with mock.patch.object(pg_mod, "open_readonly_conn", side_effect=_ro_slow), \
                 mock.patch.object(pg_mod, "open_writable_conn", side_effect=_rw_fail):
                with self.assertRaises(RuntimeError) as cm_w:
                    adp.stream_copy_pipe_shard(
                        None,
                        src_conn_id="s",
                        tgt_conn_id="t",
                        select_sql='SELECT "a", "b" FROM "public"."t"',
                        tgt_schema="public",
                        write_table="t_out",
                        target_cols=["a", "b"],
                        fanout_writers=1,
                        chunk_bytes=2 * 1024 * 1024,
                        commit_bytes=64 * 1024 * 1024,
                        mem_budget_bytes=32 * 1024 * 1024,
                        cancel_token=CancelToken(),
                    )
            self.assertIn("23505", str(cm_w.exception))
            self.assertTrue(src_cancelled.is_set())
            self.assertLess(_time.monotonic() - t0, 1.0)

            # 3) CancelToken.request_force_abort 非阻塞并发取消 + 迟到 register_handle 立即补发取消
            tok = CancelToken()
            cancelled_ids: list[int] = []
            c_lock = threading.Lock()
            all_done = threading.Event()

            class _SlowCancelConn:
                def __init__(self, cid: int) -> None:
                    self.cid = cid

                def cancel(self) -> None:
                    _time.sleep(0.25)
                    with c_lock:
                        cancelled_ids.append(self.cid)
                        if len(cancelled_ids) >= 4:
                            all_done.set()

            for i in range(4):
                tok.register_handle(_SlowCancelConn(i), "DWS")
            t_ab = _time.monotonic()
            tok.request_force_abort()
            # 绝不串行阻塞 HTTP 强停端点 (4 * 0.25s = 1.0s，并发下调用线程必须 < 0.1s 立刻返回)
            self.assertLess(_time.monotonic() - t_ab, 0.15)
            self.assertTrue(all_done.wait(timeout=1.5))
            late_fired = threading.Event()

            class _LateConn:
                def cancel(self) -> None:
                    late_fired.set()

            tok.register_handle(_LateConn(), "DWS")
            self.assertTrue(late_fired.wait(timeout=1.0))

            # 4) 真实 psycopg2 mid-COMMIT 强停集成测试：Writer A 阻塞在 COMMIT，Writer B 处于 COPY IN，强停必须立刻解除并抛 JobAbortedError
            try:
                import psycopg2
            except ImportError:
                psycopg2 = None  # type: ignore[assignment]

            if psycopg2 is not None:
                def _send_be(sock: socket.socket, tag: bytes, payload: bytes) -> None:
                    sock.sendall(tag + struct.pack("!I", len(payload) + 4) + payload)

                def _recv_exact(sock: socket.socket, n: int) -> bytes:
                    buf = bytearray()
                    while len(buf) < n:
                        ch = sock.recv(n - len(buf))
                        if not ch:
                            raise EOFError("eof")
                        buf.extend(ch)
                    return bytes(buf)

                def _recv_fe(sock: socket.socket) -> tuple[bytes, bytes]:
                    hdr = _recv_exact(sock, 5)
                    mlen = struct.unpack("!I", hdr[1:5])[0]
                    return hdr[:1], (_recv_exact(sock, mlen - 4) if mlen > 4 else b"")

                stop_mc = threading.Event()
                in_commit_evt = threading.Event()
                cancel_req_evt = threading.Event()
                mc_commits_succeeded = [0]
                mc_lock = threading.Lock()
                mc_payload = b"".join(f"{i},{'x' * 300}\n".encode("utf-8") for i in range(1, 3501))

                def _serve_mc(conn: socket.socket, role: str) -> None:
                    try:
                        raw_len = struct.unpack("!I", _recv_exact(conn, 4))[0]
                        body = _recv_exact(conn, raw_len - 4)
                        if raw_len == 16 and len(body) == 12 and struct.unpack("!I", body[:4])[0] == 80877102:
                            cancel_req_evt.set()
                            return
                        if raw_len == 8 and body == b"\x04\xd2\x16\x2f":
                            conn.sendall(b"N")
                            raw_len = struct.unpack("!I", _recv_exact(conn, 4))[0]
                            _recv_exact(conn, raw_len - 4)
                        _send_be(conn, b"R", struct.pack("!i", 0))
                        _send_be(conn, b"S", b"server_encoding\x00UTF8\x00")
                        _send_be(conn, b"S", b"client_encoding\x00UTF8\x00")
                        _send_be(conn, b"S", b"standard_conforming_strings\x00on\x00")
                        _send_be(conn, b"K", struct.pack("!ii", 7777, 8888))
                        _send_be(conn, b"Z", b"I")
                        tx = b"I"
                        while not stop_mc.is_set():
                            tag, payload = _recv_fe(conn)
                            if tag == b"X":
                                break
                            sql = payload.rstrip(b"\x00").decode("utf-8", errors="replace").strip().upper()
                            if sql.startswith("BEGIN"):
                                tx = b"T"
                                _send_be(conn, b"C", b"BEGIN\x00")
                                _send_be(conn, b"Z", tx)
                            elif sql.startswith("COMMIT"):
                                in_commit_evt.set()
                                if cancel_req_evt.wait(timeout=3.0):
                                    tx = b"I"
                                    _send_be(conn, b"E", b"SERROR\x00C57014\x00Mcanceling statement due to user request\x00\x00")
                                    _send_be(conn, b"Z", tx)
                                else:
                                    with mc_lock:
                                        mc_commits_succeeded[0] += 1
                                    tx = b"I"
                                    _send_be(conn, b"C", b"COMMIT\x00")
                                    _send_be(conn, b"Z", tx)
                            elif sql.startswith("ROLLBACK"):
                                tx = b"I"
                                _send_be(conn, b"C", b"ROLLBACK\x00")
                                _send_be(conn, b"Z", tx)
                            elif role == "src" and sql.startswith("COPY (SELECT"):
                                _send_be(conn, b"H", struct.pack("!BHHH", 0, 2, 0, 0))
                                for off in range(0, len(mc_payload), 65536):
                                    _send_be(conn, b"d", mc_payload[off : off + 65536])
                                _send_be(conn, b"c", b"")
                                _send_be(conn, b"C", b"COPY 3500\x00")
                                _send_be(conn, b"Z", tx)
                            elif role == "tgt" and "FROM STDIN" in sql:
                                _send_be(conn, b"G", struct.pack("!BHHH", 0, 2, 0, 0))
                                saw_f = False
                                while True:
                                    ct, _ = _recv_fe(conn)
                                    if ct == b"c":
                                        break
                                    if ct == b"f":
                                        saw_f = True
                                        break
                                if saw_f:
                                    tx = b"E"
                                    _send_be(conn, b"E", b"SERROR\x00C57014\x00Mcopy aborted\x00\x00")
                                    _send_be(conn, b"Z", tx)
                                else:
                                    _send_be(conn, b"C", b"COPY 1\x00")
                                    _send_be(conn, b"Z", tx)
                            else:
                                _send_be(conn, b"C", b"OK\x00")
                                _send_be(conn, b"Z", tx)
                    except (EOFError, OSError):
                        pass
                    finally:
                        conn.close()

                def _mk_srv(role: str):
                    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    s.bind(("127.0.0.1", 0))
                    s.listen(16)
                    s.settimeout(0.2)
                    p = s.getsockname()[1]

                    def _lp():
                        while not stop_mc.is_set():
                            try:
                                c, _ = s.accept()
                                threading.Thread(target=_serve_mc, args=(c, role), daemon=True).start()
                            except socket.timeout:
                                continue
                            except OSError:
                                break

                    th = threading.Thread(target=_lp, daemon=True)
                    th.start()
                    return s, p, th

                ms_s, ms_p, ms_th = _mk_srv("src")
                mt_s, mt_p, mt_th = _mk_srv("tgt")
                try:
                    mc_tok = CancelToken()

                    def _trigger_abort() -> None:
                        if in_commit_evt.wait(timeout=3.0):
                            mc_tok.request_force_abort()

                    ab_th = threading.Thread(target=_trigger_abort, daemon=True)
                    ab_th.start()

                    @contextlib.contextmanager
                    def _ro_mc(_ctx, _cid, timeout_sec=300):
                        _ = timeout_sec
                        c = psycopg2.connect(host="127.0.0.1", port=ms_p, dbname="db", user="u", password="p", sslmode="disable")
                        try:
                            yield c
                        finally:
                            c.close()

                    @contextlib.contextmanager
                    def _rw_mc(_ctx, _cid, timeout_sec=300):
                        _ = timeout_sec
                        c = psycopg2.connect(host="127.0.0.1", port=mt_p, dbname="db", user="u", password="p", sslmode="disable")
                        try:
                            yield c
                        finally:
                            c.close()

                    with mock.patch.object(pg_mod, "open_readonly_conn", side_effect=_ro_mc), \
                         mock.patch.object(pg_mod, "open_writable_conn", side_effect=_rw_mc):
                        with self.assertRaises(Exception):
                            adp.stream_copy_pipe_shard(
                                None,
                                src_conn_id="s",
                                tgt_conn_id="t",
                                select_sql='SELECT "id", "v" FROM "public"."demo"',
                                tgt_schema="public",
                                write_table="demo_tgt",
                                target_cols=["id", "v"],
                                fanout_writers=2,
                                chunk_bytes=256 * 1024,
                                commit_bytes=256 * 1024,
                                mem_budget_bytes=8 * 1024 * 1024,
                                cancel_token=mc_tok,
                            )
                    ab_th.join(timeout=2.0)
                    self.assertTrue(in_commit_evt.is_set())
                    self.assertTrue(cancel_req_evt.is_set())
                    self.assertEqual(mc_commits_succeeded[0], 0)
                finally:
                    stop_mc.set()
                    ms_s.close()
                    mt_s.close()
                    ms_th.join(timeout=2)
                    mt_th.join(timeout=2)

            # 5) Rust Sidecar: 源端中途 ErrorResponse 必须撤销在途 COPY（tgt_commits == 0, tgt_rollbacks >= 1），且 IPC 启动取消零竞态
            binary = resolve_active_sidecar_binary(ctx.store)
            if binary:
                # 5a) IPC 首行竞态验证（连续 20 次在 cancel_check 立即返回 abort 下调用，绝不把 {"cmd":"abort"} 当成空 JobEnvelope）
                for idx_r in range(20):
                    env_r = {
                        "protocol_version": 1,
                        "job_id": f"IPC-RACE-{idx_r}",
                        "job_mode": "db2db",
                        "table_key": "main.t",
                        "source": {"db_type": "SQLITE", "sqlite_path": os.path.join(tmp, "missing_src.db")},
                        "target": {"db_type": "SQLITE", "sqlite_path": os.path.join(tmp, "missing_tgt.db")},
                        "src_schema": "main",
                        "src_table": "t",
                        "tgt_schema": "main",
                        "tgt_table": "t",
                        "select_exprs": ['"id"'],
                        "target_cols": ["id"],
                        "column_mappings": [],
                        "write_mode": "append",
                        "auto_create_target": False,
                        "shards": [],
                    }
                    r_race = run_sidecar_ipc_job(binary, env_r, cancel_check=lambda: "abort")
                    err_joined = " ".join(str(x) for x in (r_race.get("errors") or []))
                    self.assertNotIn("缺少源端配置", err_joined)

                # 5b) Rust Sidecar 真实 TCP 源端中途报错回滚验证
                stop_rs = threading.Event()
                rs_commits = [0]
                rs_rollbacks = [0]
                rs_tgt_started = threading.Event()
                rs_lock = threading.Lock()

                def _rs_send_be(sock: socket.socket, tag: bytes, payload: bytes) -> None:
                    sock.sendall(tag + struct.pack("!I", len(payload) + 4) + payload)

                def _rs_recv_exact(sock: socket.socket, n: int) -> bytes:
                    buf = bytearray()
                    while len(buf) < n:
                        ch = sock.recv(n - len(buf))
                        if not ch:
                            raise EOFError("eof")
                        buf.extend(ch)
                    return bytes(buf)

                def _rs_recv_fe(sock: socket.socket) -> tuple[bytes, bytes]:
                    hdr = _rs_recv_exact(sock, 5)
                    mlen = struct.unpack("!I", hdr[1:5])[0]
                    return hdr[:1], (_rs_recv_exact(sock, mlen - 4) if mlen > 4 else b"")

                def _serve_rs(conn: socket.socket, role: str) -> None:
                    try:
                        raw_len = struct.unpack("!I", _rs_recv_exact(conn, 4))[0]
                        body = _rs_recv_exact(conn, raw_len - 4)
                        if raw_len == 8 and body == b"\x04\xd2\x16\x2f":
                            conn.sendall(b"N")
                            raw_len = struct.unpack("!I", _rs_recv_exact(conn, 4))[0]
                            _rs_recv_exact(conn, raw_len - 4)
                        _rs_send_be(conn, b"R", struct.pack("!i", 0))
                        _rs_send_be(conn, b"K", struct.pack("!ii", 311, 422))
                        _rs_send_be(conn, b"Z", b"I")
                        while not stop_rs.is_set():
                            tag, payload = _rs_recv_fe(conn)
                            if tag == b"X":
                                break
                            sql = payload.rstrip(b"\x00").decode("utf-8", errors="replace").strip().upper()
                            if role == "src" and sql.startswith("COPY (SELECT"):
                                _rs_send_be(conn, b"H", struct.pack("!BHHH", 0, 2, 0, 0))
                                _rs_send_be(conn, b"d", b"1,hello_world_payload_1234567890\n" * 12000)
                                rs_tgt_started.wait(timeout=3.0)
                                _time.sleep(0.05)
                                _rs_send_be(conn, b"E", b"SERROR\x00C57P01\x00Msource node crashed mid-stream\x00\x00")
                                _rs_send_be(conn, b"Z", b"I")
                            elif role == "tgt" and "FROM STDIN" in sql:
                                rs_tgt_started.set()
                                _rs_send_be(conn, b"G", struct.pack("!BHHH", 0, 2, 0, 0))
                                saw_f = False
                                while True:
                                    ct, _ = _rs_recv_fe(conn)
                                    if ct == b"c":
                                        break
                                    if ct == b"f":
                                        saw_f = True
                                        break
                                if saw_f:
                                    _rs_send_be(conn, b"E", b"SERROR\x00C57014\x00Mcopy aborted\x00\x00")
                                    _rs_send_be(conn, b"Z", b"E")
                                else:
                                    _rs_send_be(conn, b"C", b"COPY 12000\x00")
                                    _rs_send_be(conn, b"Z", b"T")
                            elif sql == "COMMIT":
                                with rs_lock:
                                    rs_commits[0] += 1
                                _rs_send_be(conn, b"C", b"COMMIT\x00")
                                _rs_send_be(conn, b"Z", b"I")
                            elif sql == "ROLLBACK":
                                with rs_lock:
                                    rs_rollbacks[0] += 1
                                _rs_send_be(conn, b"C", b"ROLLBACK\x00")
                                _rs_send_be(conn, b"Z", b"I")
                            else:
                                _rs_send_be(conn, b"C", b"OK\x00")
                                _rs_send_be(conn, b"Z", b"I")
                    except (EOFError, OSError):
                        pass
                    finally:
                        conn.close()

                def _mk_rs_srv(role: str):
                    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    s.bind(("127.0.0.1", 0))
                    s.listen(16)
                    s.settimeout(0.2)
                    p = s.getsockname()[1]

                    def _lp():
                        while not stop_rs.is_set():
                            try:
                                c, _ = s.accept()
                                threading.Thread(target=_serve_rs, args=(c, role), daemon=True).start()
                            except socket.timeout:
                                continue
                            except OSError:
                                break

                    th = threading.Thread(target=_lp, daemon=True)
                    th.start()
                    return s, p, th

                rss, rsp, rsth = _mk_rs_srv("src")
                rts, rtp, rtth = _mk_rs_srv("tgt")
                try:
                    env_rs = {
                        "protocol_version": 1,
                        "job_id": "RUST-SRC-FAIL-RB",
                        "job_mode": "db2db",
                        "table_key": "public.demo",
                        "source": {"db_type": "DWS", "host": "127.0.0.1", "port": rsp, "dbname": "db", "user": "u", "password": "p", "sslmode": "disable"},
                        "target": {"db_type": "DWS", "host": "127.0.0.1", "port": rtp, "dbname": "db", "user": "u", "password": "p", "sslmode": "disable"},
                        "src_schema": "public",
                        "src_table": "demo",
                        "tgt_schema": "public",
                        "tgt_table": "demo_tgt",
                        "select_exprs": ['"id"', '"v"'],
                        "target_cols": ["id", "v"],
                        "column_mappings": [
                            {"source_column": "id", "target_column": "id", "keep": True, "mask_rule": "none"},
                            {"source_column": "v", "target_column": "v", "keep": True, "mask_rule": "none"},
                        ],
                        "write_mode": "append",
                        "auto_create_target": False,
                        "shards": [{"shard_id": "s0", "shard_idx": 0, "label": "all", "predicate_sql": "", "status": "pending"}],
                        "perf": {"reader_concurrency": 1, "writer_concurrency": 1, "chunk_bytes_mb": 2, "commit_bytes_mb": 64, "memory_budget_mb": 64},
                    }
                    rs_res = run_sidecar_ipc_job(binary, env_rs)
                    self.assertFalse(rs_res.get("ok"))
                    self.assertEqual(rs_res.get("rows_done"), 0)
                    self.assertEqual(rs_commits[0], 0)
                    self.assertGreaterEqual(rs_rollbacks[0], 1)
                finally:
                    stop_rs.set()
                    rss.close()
                    rts.close()
                    rsth.join(timeout=2)
                    rtth.join(timeout=2)

            # 6) 前端 SSE 断流看门狗与侧边弹窗关闭防泄漏契约校验
            with open(os.path.join(_ROOT, "frontend", "views", "wizard_view.js"), "r", encoding="utf-8") as fh:
                wjs = fh.read()
            self.assertIn("armStallWatchdog", wjs)
            with open(os.path.join(_ROOT, "frontend", "views", "sheets.js"), "r", encoding="utf-8") as fh:
                sjs = fh.read()
            self.assertIn("stopBuildPoll(true)", sjs)

    def test_27_inceptor_rust_routing_probe_conn_and_fallback_diagnostics(self) -> None:
        """验证星环 Inceptor 纳入 Rust 原生路由、分页 NULL 位图解码、Rust probe-conn 诊断及握手降级原因留存."""
        import socket
        import sqlite3
        import struct
        import threading
        import types

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            ctx = app.state.platform_ctx

            from dataog_plugins.data_migrator.engines.inceptor import _extract_rows_with_null_mask
            from dataog_plugins.data_migrator.planner import select_adaptive_highway
            from dataog_plugins.data_migrator.sidecar_bridge import (
                probe_sidecar_connection,
                resolve_active_sidecar_binary,
                run_sidecar_ipc_job,
            )

            # 1) 验证 INCEPTOR ↔ DWS / PGSQL / export 均原生路由至 Rust Sidecar
            inc_prof = types.SimpleNamespace(
                connection_id="inc_1",
                driver_track="NATIVE",
                db_type="INCEPTOR",
                host="10.0.0.9",
                port=10000,
                dbname="dw_bank",
                auth_mode="LDAP",
            )
            dws_prof = types.SimpleNamespace(
                connection_id="dws_1",
                driver_track="NATIVE",
                db_type="DWS",
                host="10.0.0.8",
                port=8000,
                dbname="gaussdb",
            )
            hw_i2d = select_adaptive_highway(
                job_mode="db2db",
                src_profile=inc_prof,
                tgt_profile=dws_prof,
                column_mappings=[],
                rust_sidecar_ready=True,
            )
            self.assertEqual(hw_i2d["engine"], "rust_sidecar")
            self.assertIn("Inceptor", hw_i2d["highway"])

            hw_i_exp = select_adaptive_highway(
                job_mode="export",
                src_profile=inc_prof,
                tgt_profile=None,
                column_mappings=[],
                rust_sidecar_ready=True,
                archive_compression="zstd",
            )
            self.assertEqual(hw_i_exp["engine"], "rust_sidecar")

            # 2) 验证 Python 兜底 InceptorAdapter NULL 位图精确解码
            rowset_col = {
                3: [
                    {4: {1: [101, 0, 103], 2: bytes([0b00000010])}},  # row 1 id is NULL
                    {7: {1: [b"a", b"b", b""], 2: bytes([0b00000100])}},  # row 2 name is NULL
                ]
            }
            decoded = _extract_rows_with_null_mask(rowset_col)
            self.assertEqual(decoded, [[101, "a"], [None, "b"], [103, None]])

            # 3) 端到端验证 Rust probe-conn 与 Mock HiveServer2 Thrift -> SQLite 分页流式迁移
            binary = resolve_active_sidecar_binary(ctx.store)
            if not binary:
                self.skipTest("当前纯 Python CI 环境未预编译 Rust Sidecar，跳过 probe-conn 与 Inceptor Rust E2E")

            # 3a) API 级 probe-connection（内置 SQLite）
            pr = client.post(
                "/api/modules/data_migrator/sidecar/probe-connection",
                json={"connection_id": "conn_demo_sqlite"},
            )
            self.assertEqual(pr.status_code, 200)
            pdata = pr.json()["probe"]
            self.assertTrue(pdata["ok"], pdata)
            self.assertEqual(pdata["dialect"], "SQLITE")
            self.assertIn("SQLite", pdata.get("server_version", ""))

            # 3b) 启动 localhost Mock HiveServer2 (SASL PLAIN + 分页 FetchResults + nulls 位图)
            def _wh(ftype: int, fid: int) -> bytes:
                return struct.pack(">Bh", ftype, fid)

            def _wb(raw: bytes) -> bytes:
                return struct.pack(">I", len(raw)) + raw

            def _ok_status() -> bytes:
                return _wh(12, 1) + _wh(8, 1) + struct.pack(">i", 0) + b"\x00"

            def _pack_reply(method: str, seq: int, body: bytes) -> bytes:
                mb = method.encode("utf-8")
                msg = struct.pack(">II", 0x80010002, len(mb)) + mb + struct.pack(">i", seq) + body + b"\x00"
                return struct.pack(">I", len(msg)) + msg

            def _recv_exact(sock: socket.socket, n: int) -> bytes:
                buf = bytearray()
                while len(buf) < n:
                    ch = sock.recv(n - len(buf))
                    if not ch:
                        raise EOFError("eof")
                    buf.extend(ch)
                return bytes(buf)

            def _build_col_page(ids: list[int], id_nulls: bytes, names: list[bytes], nm_nulls: bytes) -> bytes:
                out = bytearray()
                out += _wh(12, 0) + _ok_status()
                out += _wh(2, 2) + b"\x00"  # hasMoreRows=false (verify Rust keeps fetching until empty!)
                out += _wh(12, 3) + _wh(10, 1) + struct.pack(">q", 0)
                out += _wh(15, 3) + bytes([12]) + struct.pack(">I", 2)
                # col 0: i32Val (fid=4)
                out += _wh(12, 4) + _wh(15, 1) + bytes([8]) + struct.pack(">I", len(ids))
                for v in ids:
                    out += struct.pack(">i", v)
                out += _wh(11, 2) + _wb(id_nulls) + b"\x00\x00"
                # col 1: stringVal (fid=7)
                out += _wh(12, 7) + _wh(15, 1) + bytes([11]) + struct.pack(">I", len(names))
                for nm in names:
                    out += _wb(nm)
                out += _wh(11, 2) + _wb(nm_nulls) + b"\x00\x00"
                out += b"\x00\x00"
                return bytes(out)

            stop_inc = threading.Event()
            inc_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            inc_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            inc_srv.bind(("127.0.0.1", 0))
            inc_port = inc_srv.getsockname()[1]
            inc_srv.listen(8)
            inc_srv.settimeout(0.2)

            def _serve_inc(conn: socket.socket) -> None:
                try:
                    # SASL PLAIN handshake
                    h1 = _recv_exact(conn, 5)
                    l1 = struct.unpack(">BI", h1)[1]
                    _recv_exact(conn, l1)
                    h2 = _recv_exact(conn, 5)
                    l2 = struct.unpack(">BI", h2)[1]
                    _recv_exact(conn, l2)
                    conn.sendall(struct.pack(">BI", 5, 0))  # SASL_COMPLETE

                    page_no = 0
                    while True:
                        flen = struct.unpack(">I", _recv_exact(conn, 4))[0]
                        raw = _recv_exact(conn, flen)
                        nlen = struct.unpack_from(">I", raw, 4)[0]
                        method = raw[8 : 8 + nlen].decode("utf-8")
                        seq = struct.unpack_from(">i", raw, 8 + nlen)[0]
                        if method == "OpenSession":
                            hid = _wh(11, 1) + _wb(b"1234567890abcdef") + _wh(11, 2) + _wb(b"fedcba0987654321") + b"\x00"
                            sh = _wh(12, 1) + hid + b"\x00"
                            body = _wh(12, 0) + _ok_status() + _wh(8, 2) + struct.pack(">i", 4) + _wh(12, 3) + sh + b"\x00"
                            conn.sendall(_pack_reply(method, seq, body))
                        elif method == "ExecuteStatement":
                            has_rs = b"SELECT" in raw.upper() or b"SHOW" in raw.upper()
                            hid = _wh(11, 1) + _wb(b"op1234567890abcd") + _wh(11, 2) + _wb(b"opsec_0987654321") + b"\x00"
                            oph = _wh(12, 1) + hid + _wh(8, 2) + struct.pack(">i", 0) + _wh(2, 3) + (b"\x01" if has_rs else b"\x00") + b"\x00"
                            body = _wh(12, 0) + _ok_status() + _wh(12, 2) + oph + b"\x00"
                            conn.sendall(_pack_reply(method, seq, body))
                            page_no = 0
                        elif method == "FetchResults":
                            page_no += 1
                            if page_no == 1:
                                body = _build_col_page([1, 0], bytes([0x02]), [b"row_one", b"row_two"], bytes([0x00]))
                            elif page_no == 2:
                                body = _build_col_page([3], bytes([0x00]), [b""], bytes([0x01]))
                            else:
                                body = _build_col_page([], b"", [], b"")
                            conn.sendall(_pack_reply(method, seq, body))
                        elif method in ("CloseOperation", "CloseSession"):
                            body = _wh(12, 0) + _ok_status() + b"\x00"
                            conn.sendall(_pack_reply(method, seq, body))
                            if method == "CloseSession":
                                break
                except Exception:
                    pass
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass

            def _accept_inc() -> None:
                while not stop_inc.is_set():
                    try:
                        c, _ = inc_srv.accept()
                        threading.Thread(target=_serve_inc, args=(c,), daemon=True).start()
                    except socket.timeout:
                        continue
                    except OSError:
                        break

            ath = threading.Thread(target=_accept_inc, daemon=True)
            ath.start()
            try:
                # 3c) 测试 probe_sidecar_connection 探测星环 Inceptor
                ctx.connection_hub._profiles["mock_inceptor"] = types.SimpleNamespace(
                    connection_id="mock_inceptor",
                    name="Mock Inceptor",
                    driver_track="NATIVE",
                    db_type="INCEPTOR",
                    host="127.0.0.1",
                    port=inc_port,
                    dbname="dw_bank",
                    default_schema="dw_bank",
                    user="hive",
                    password="secret",
                    auth_mode="LDAP",
                    sslmode="prefer",
                    sqlite_path="",
                    extra_props={},
                )
                probe_inc = probe_sidecar_connection(ctx, "mock_inceptor")
                self.assertTrue(probe_inc["ok"], probe_inc)
                self.assertEqual(probe_inc["dialect"], "INCEPTOR")
                self.assertEqual(probe_inc["transport"], "thrift-sasl")
                self.assertEqual(probe_inc["auth_mechanism"], "sasl-plain")

                # 3d) 真实 Rust Sidecar IPC: Mock Inceptor -> 目标 SQLite 表（含 2 页分页 + NULL 保真）
                tgt_sq = os.path.join(tmp, "inc_to_sq.db")
                env_inc = {
                    "protocol_version": 1,
                    "job_id": "RUST-INC-E2E",
                    "job_mode": "db2db",
                    "table_key": "dw_bank.orders",
                    "source": {
                        "db_type": "INCEPTOR",
                        "host": "127.0.0.1",
                        "port": inc_port,
                        "dbname": "dw_bank",
                        "user": "hive",
                        "password": "secret",
                        "auth_mode": "LDAP",
                    },
                    "target": {
                        "db_type": "SQLITE",
                        "sqlite_path": tgt_sq,
                    },
                    "src_schema": "dw_bank",
                    "src_table": "orders",
                    "tgt_schema": "main",
                    "tgt_table": "orders_out",
                    "select_exprs": ["`id`", "`name`"],
                    "target_cols": ["id", "name"],
                    "column_mappings": [
                        {"source_column": "id", "target_column": "id", "keep": True, "mask_rule": "none"},
                        {"source_column": "name", "target_column": "name", "keep": True, "mask_rule": "none"},
                    ],
                    "write_mode": "recreate",
                    "create_ddl": 'CREATE TABLE "main"."orders_out" ("id" INTEGER, "name" TEXT)',
                    "auto_create_target": True,
                    "shards": [{"shard_id": "s0", "shard_idx": 0, "label": "all", "predicate_sql": "", "status": "pending"}],
                    "perf": {"reader_concurrency": 1, "writer_concurrency": 1, "batch_size": 2000, "chunk_bytes_mb": 1, "commit_bytes_mb": 8, "memory_budget_mb": 64},
                }
                res_inc = run_sidecar_ipc_job(binary, env_inc)
                self.assertTrue(res_inc.get("ok"), res_inc)
                self.assertEqual(res_inc.get("rows_done"), 3)

                sconn = sqlite3.connect(tgt_sq)
                try:
                    got_rows = sconn.execute('SELECT "id", "name" FROM "orders_out" ORDER BY rowid').fetchall()
                finally:
                    sconn.close()
                self.assertEqual(got_rows, [(1, "row_one"), (None, "row_two"), (3, None)])
            finally:
                stop_inc.set()
                inc_srv.close()
                ath.join(timeout=2)

    def test_28_dws_dn_sharding_inceptor_buckets_large_partitions_and_temporal_hash(self) -> None:
        """覆盖 v1.3.0 全部读并发新切片引擎：DWS xc_node_id 物理 DN（严禁复制表）、Inceptor 大分区与分桶 TABLESAMPLE、
        Inceptor execute_query 数值区间、时间列直方图区间、PG ctid 物理页与显式 hash_mod 切片。"""
        import types

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            ctx = app.state.platform_ctx
            from dataog_plugins.data_migrator.planner import plan_table_shards

            # 1) DWS xc_node_id 物理 DN 并行切片：Hash 分布表开启，Replication ('R') 复制表与含同名列必须严格拒绝！
            ctx.connection_hub._profiles["dws_dn_src"] = types.SimpleNamespace(
                connection_id="dws_dn_src",
                db_type="DWS",
                driver_track="NATIVE",
                host="10.0.0.11,10.0.0.12",
                port=8000,
                dbname="gaussdb",
            )
            loc_type = ["H"]

            class _FakeDwsDnCur:
                def __init__(self) -> None:
                    self._one = None
                    self._all = []

                def execute(self, sql: str, params=None) -> None:
                    _ = params
                    s = sql.lower()
                    if "set local statement_timeout" in s:
                        self._one, self._all = None, []
                    elif "from pg_class" in s and "pgxc_class" not in s:
                        self._one = (150_000_000,)
                    elif "from pg_partition" in s:
                        self._all = []
                    elif "from pgxc_class" in s:
                        self._one = (loc_type[0], "1001 1002 1003 1004 1005 1006 1007 1008")
                    elif "from pgxc_node" in s:
                        # 真实华为 DWS 中 node_id 为有符号 int4（常见负数哈希），同时校验正/负 node_id
                        self._all = [
                            (1001, -1654789213),
                            (1002, -88123456),
                            (1003, 10003),
                            (1004, 10004),
                            (1005, 10005),
                            (1006, 10006),
                            (1007, 10007),
                            (1008, 10008),
                        ]
                    elif "from pg_stats" in s:
                        self._one = ('{"20260101","20260401","20260701","20261001"}',)
                    else:
                        self._one, self._all = None, []

                def fetchone(self):
                    return self._one

                def fetchall(self):
                    return self._all

                def close(self) -> None:
                    pass

            class _FakeDwsDnConn:
                def cursor(self):
                    return _FakeDwsDnCur()

                def rollback(self) -> None:
                    pass

            orig_ro = ctx.connection_hub.readonly_session

            @contextlib.contextmanager
            def _fake_dws_dn_ro(cid: str, timeout_sec: int = 12):
                _ = (cid, timeout_sec)
                yield _FakeDwsDnConn()

            ctx.connection_hub.readonly_session = _fake_dws_dn_ro
            hw_dws = {"engine": "rust_sidecar", "tier": 1, "highway": "Tier 1 · Rust COPY 零解析直通"}
            try:
                cols_str = [{"column_name": "acct_no", "data_type": "VARCHAR(32)", "is_primary_key": True}]
                # 1a) Hash 分布表 -> 4 个 DN 分片，覆盖全部 8 个 DN，绝无重复
                p_dn = plan_table_shards(
                    ctx,
                    src_conn_id="dws_dn_src",
                    schema_name="dw",
                    table_name="fact_huge",
                    columns=cols_str,
                    highway=hw_dws,
                    perf_cfg={"reader_concurrency": 4, "writer_concurrency": 8},
                )
                self.assertEqual(p_dn["strategy_used"], "dws_dn")
                self.assertEqual(len(p_dn["shards"]), 4)
                all_dn_sql = " ".join(s["predicate_sql"] for s in p_dn["shards"])
                for nid in (-1654789213, -88123456, 10003, 10004, 10005, 10006, 10007, 10008):
                    self.assertIn(str(nid), all_dn_sql)

                # 1b) Replication ('R') 复制表 -> 严禁按 xc_node_id 切片（否则数据膨胀 N 倍）！
                loc_type[0] = "R"
                p_rep = plan_table_shards(
                    ctx,
                    src_conn_id="dws_dn_src",
                    schema_name="dw",
                    table_name="dim_small",
                    columns=cols_str,
                    highway=hw_dws,
                    perf_cfg={"reader_concurrency": 4, "writer_concurrency": 8},
                )
                self.assertEqual(p_rep["strategy_used"], "single_stream_fanout")

                # 1c) 用户表存在同名列 xc_node_id -> 禁止误命中系统隐藏列！
                loc_type[0] = "H"
                p_shadow = plan_table_shards(
                    ctx,
                    src_conn_id="dws_dn_src",
                    schema_name="dw",
                    table_name="weird_tbl",
                    columns=[{"column_name": "xc_node_id", "data_type": "VARCHAR(16)"}],
                    highway=hw_dws,
                    perf_cfg={"reader_concurrency": 4, "writer_concurrency": 8},
                )
                self.assertEqual(p_shadow["strategy_used"], "single_stream_fanout")

                # 1d) DWS/PG 字符串日期列 (CHAR(8) YYYYMMDD) 通过 pg_stats 直方图切分 -> 零重叠、覆盖越界值与 NULL
                p_time = plan_table_shards(
                    ctx,
                    src_conn_id="dws_dn_src",
                    schema_name="dw",
                    table_name="fact_dt",
                    columns=[{"column_name": "biz_date", "data_type": "CHAR(8)"}],
                    highway=hw_dws,
                    perf_cfg={"reader_concurrency": 4, "writer_concurrency": 8, "null_fallback_shard": True},
                    shard_strategy="range_time",
                    shard_column="biz_date",
                )
                self.assertEqual(p_time["strategy_used"], "range_time")
                with contextlib.closing(sqlite3.connect(":memory:")) as mem:
                    mem.execute('CREATE TABLE t ("biz_date" TEXT)')
                    samples = ["20251231", "20260101", "20260315", "20260401", "20260701", "20261231", None]
                    mem.executemany("INSERT INTO t VALUES (?)", [(v,) for v in samples])
                    hits = []
                    for sh in p_time["shards"]:
                        hits.extend(r[0] for r in mem.execute(f'SELECT "biz_date" FROM t WHERE {sh["predicate_sql"]}').fetchall())
                self.assertEqual(len(hits), len(samples))
                self.assertEqual(sorted(x for x in hits if x is not None), sorted(x for x in samples if x is not None))
                self.assertEqual(sum(1 for x in hits if x is None), 1)

                # 1e) 显式 hash_mod 切片（仅用户显式指定时生效，自动包含 NULL 兜底）
                p_hash = plan_table_shards(
                    ctx,
                    src_conn_id="dws_dn_src",
                    schema_name="dw",
                    table_name="fact_hash",
                    columns=cols_str,
                    highway=hw_dws,
                    perf_cfg={"reader_concurrency": 4, "writer_concurrency": 8, "null_fallback_shard": True},
                    shard_strategy="hash_mod",
                    shard_column="acct_no",
                    requested_shards=4,
                )
                self.assertEqual(p_hash["strategy_used"], "hash_mod")
                self.assertEqual(len(p_hash["shards"]), 5)  # 4 hash buckets + 1 NULL fallback
                self.assertIn("HASHTEXT", p_hash["shards"][0]["predicate_sql"])
                self.assertIn("IS NULL", p_hash["shards"][-1]["predicate_sql"])
            finally:
                ctx.connection_hub.readonly_session = orig_ro

            # 2) 星环 Inceptor（无 .cursor()，仅暴露 execute_query!）：大分区打包 + __HIVE_DEFAULT_PARTITION__ + 分桶 TABLESAMPLE + 数值区间
            ctx.connection_hub._profiles["inc_plan_src"] = types.SimpleNamespace(
                connection_id="inc_plan_src",
                db_type="INCEPTOR",
                driver_track="NATIVE",
                host="10.0.0.21,10.0.0.22",
                port=10000,
                dbname="dw_inc",
            )
            inc_mode = ["large_parts"]  # large_parts | bucketed | numeric

            class _FakeInceptorConnNoCursor:
                """严格模拟真实 InceptorThriftClient：只有 execute_query(sql, max_rows=...) -> List[List[Any]]，没有 .cursor()！"""

                def execute_query(self, sql: str, max_rows: int = 5000):
                    _ = max_rows
                    u = sql.upper()
                    if "SHOW PARTITIONS" in u:
                        if inc_mode[0] == "large_parts":
                            rows = [[f"dt=2026{m:02d}{d:02d}"] for m in range(1, 11) for d in range(1, 31)]
                            rows.append(["dt=__HIVE_DEFAULT_PARTITION__"])
                            return rows
                        raise RuntimeError("Table is not partitioned")
                    if "DESCRIBE FORMATTED" in u:
                        if inc_mode[0] == "bucketed":
                            return [
                                ["Num Buckets:", "16", ""],
                                ["", "numRows", "500000"],
                            ]
                        return [["", "numRows", "120000"]]
                    if "MIN(" in u and "MAX(" in u:
                        return [[1000, 9000, 120000]]
                    return []

            @contextlib.contextmanager
            def _fake_inc_ro(cid: str, timeout_sec: int = 12):
                _ = (cid, timeout_sec)
                yield _FakeInceptorConnNoCursor()

            ctx.connection_hub.readonly_session = _fake_inc_ro
            hw_inc = {"engine": "rust_sidecar", "tier": 1, "highway": "Tier 1 · Rust Inceptor 原生直连"}
            try:
                # 2a) 301 个分区（含 __HIVE_DEFAULT_PARTITION__）打包为 <=32 个分组分片且不抛 AttributeError
                p_inc_part = plan_table_shards(
                    ctx,
                    src_conn_id="inc_plan_src",
                    schema_name="dw_inc",
                    table_name="fact_txn",
                    columns=[{"column_name": "acct_id", "data_type": "STRING"}],
                    highway=hw_inc,
                    perf_cfg={"reader_concurrency": 4, "writer_concurrency": 8},
                )
                self.assertEqual(p_inc_part["strategy_used"], "partition")
                self.assertLessEqual(len(p_inc_part["shards"]), 33)
                self.assertGreaterEqual(len(p_inc_part["shards"]), 8)
                all_inc_preds = " || ".join(s["predicate_sql"] for s in p_inc_part["shards"])
                self.assertIn("__HIVE_DEFAULT_PARTITION__", all_inc_preds)
                self.assertIn("IS NULL", all_inc_preds)

                # 2b) 非分区但分桶表 (Num Buckets = 16, numRows = 500000) -> TABLESAMPLE(BUCKET i OUT OF 4)
                inc_mode[0] = "bucketed"
                p_inc_bkt = plan_table_shards(
                    ctx,
                    src_conn_id="inc_plan_src",
                    schema_name="dw_inc",
                    table_name="fact_bucketed",
                    columns=[{"column_name": "acct_id", "data_type": "STRING"}],
                    highway=hw_inc,
                    perf_cfg={"reader_concurrency": 4, "writer_concurrency": 8},
                )
                self.assertEqual(p_inc_bkt["strategy_used"], "inceptor_bucket")
                self.assertEqual(p_inc_bkt["estimated_rows"], 500000)
                self.assertEqual(
                    [s["table_sample_sql"] for s in p_inc_bkt["shards"]],
                    [
                        "TABLESAMPLE(BUCKET 1 OUT OF 4)",
                        "TABLESAMPLE(BUCKET 2 OUT OF 4)",
                        "TABLESAMPLE(BUCKET 3 OUT OF 4)",
                        "TABLESAMPLE(BUCKET 4 OUT OF 4)",
                    ],
                )

                # 2c) 非分区非分桶但有数值主键 -> 经由 execute_query 准确算出 MIN/MAX 切分（验证修复 .cursor() 崩溃！）
                inc_mode[0] = "numeric"
                p_inc_num = plan_table_shards(
                    ctx,
                    src_conn_id="inc_plan_src",
                    schema_name="dw_inc",
                    table_name="fact_num",
                    columns=[{"column_name": "seq_id", "data_type": "BIGINT", "is_primary_key": True}],
                    highway=hw_inc,
                    perf_cfg={"reader_concurrency": 4, "writer_concurrency": 8, "null_fallback_shard": False},
                )
                self.assertEqual(p_inc_num["strategy_used"], "range_numeric")
                self.assertEqual(len(p_inc_num["shards"]), 4)
            finally:
                ctx.connection_hub.readonly_session = orig_ro

            # 3) PostgreSQL 堆表 ctid 物理页切片 (relpages=4000, relkind='r')
            ctx.connection_hub._profiles["pg_ctid_src"] = types.SimpleNamespace(
                connection_id="pg_ctid_src",
                db_type="PGSQL",
                driver_track="NATIVE",
                host="127.0.0.1",
                port=5432,
                dbname="postgres",
            )

            class _FakePgCtidCur:
                def __init__(self) -> None:
                    self._one = None
                    self._all = []

                def execute(self, sql: str, params=None) -> None:
                    _ = params
                    s = sql.lower()
                    if "relpages" in s:
                        self._one = (200_000, 4000, "r", "")
                    elif "from pg_class" in s:
                        self._one = (200_000,)
                    else:
                        self._one, self._all = None, []

                def fetchone(self):
                    return self._one

                def fetchall(self):
                    return self._all

                def close(self) -> None:
                    pass

            class _FakePgCtidConn:
                def cursor(self):
                    return _FakePgCtidCur()

                def rollback(self) -> None:
                    pass

            @contextlib.contextmanager
            def _fake_pg_ctid_ro(cid: str, timeout_sec: int = 12):
                _ = (cid, timeout_sec)
                yield _FakePgCtidConn()

            ctx.connection_hub.readonly_session = _fake_pg_ctid_ro
            try:
                p_ctid = plan_table_shards(
                    ctx,
                    src_conn_id="pg_ctid_src",
                    schema_name="public",
                    table_name="pg_heap_big",
                    columns=[{"column_name": "uuid_str", "data_type": "TEXT"}],
                    highway=hw_dws,
                    perf_cfg={"reader_concurrency": 4, "writer_concurrency": 8},
                )
                self.assertEqual(p_ctid["strategy_used"], "ctid")
                self.assertEqual(len(p_ctid["shards"]), 4)
                self.assertEqual(p_ctid["shards"][0]["predicate_sql"], "ctid < '(1000,0)'::tid")
                self.assertEqual(p_ctid["shards"][-1]["predicate_sql"], "ctid >= '(3000,0)'::tid")
            finally:
                ctx.connection_hub.readonly_session = orig_ro

    def test_29_false_10060_fallback_guard_sidecar_retry_grouped_partitions_and_multitable(self) -> None:
        """回归验证：1) COPY TO STDOUT / FetchResults 的 Windows os error 10060 严禁误判为握手不兼容；
        2) 已读出数据字节 (rows_read > 0) 严禁误触发握手降级；3) Rust Sidecar 单连接串行读多分区组、
        零提交瞬断安全重试零重复、Inceptor TABLESAMPLE 发送；4) 多表并行导出/迁移汇总零串账。"""
        import socket
        import struct
        import threading
        import time
        import types
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            ctx = app.state.platform_ctx
            import dataog_plugins.data_migrator.service as svc_mod
            from dataog_plugins.data_migrator.sidecar_bridge import resolve_active_sidecar_binary, run_sidecar_ipc_job

            # 1) 精准回归用户的原话报错：包含中文“连接”与 os error 10060，但属于 COPY TO STDOUT / FetchResults 流读取中断 -> 必须返回 False！
            self.assertFalse(
                svc_mod._is_sidecar_prestream_fallback_error(
                    "顺序流: COPY TO STDOUT 读取中断：由于连接方在一段时间后没有正确答复或连接的主机没有反应，连接尝试失败 (os error 10060)"
                )
            )
            self.assertFalse(
                svc_mod._is_sidecar_prestream_fallback_error(
                    "Inceptor FetchResults 流读取中断: 由于连接方在一段时间后没有正确答复，连接尝试失败 (os error 10060)"
                )
            )
            # 真正的建连握手阶段失败仍允许降级
            self.assertTrue(
                svc_mod._is_sidecar_prestream_fallback_error(
                    "连接 DWS/PGSQL 失败 (10.0.0.1:8000): connection timed out (os error 10060)"
                )
            )

            # 2) 已读出数据 (rows_read > 0, rows_done == 0) 时哪怕错误串含 connection reset 也严禁归类为握手不兼容！
            src_db = os.path.join(tmp, "mt_src.sqlite3")
            tgt_db = os.path.join(tmp, "mt_tgt.sqlite3")
            with contextlib.closing(sqlite3.connect(src_db)) as conn:
                conn.execute("CREATE TABLE tbl_a (id INTEGER PRIMARY KEY, val TEXT)")
                conn.execute("CREATE TABLE tbl_b (id INTEGER PRIMARY KEY, val TEXT)")
                conn.executemany("INSERT INTO tbl_a VALUES (?, ?)", [(i, f"a-{i}") for i in range(1, 31)])
                conn.executemany("INSERT INTO tbl_b VALUES (?, ?)", [(i, f"b-{i}") for i in range(1, 41)])
                conn.commit()
            with contextlib.closing(sqlite3.connect(tgt_db)) as conn:
                conn.execute("CREATE TABLE _init (x INT)")
                conn.commit()

            ctx.connection_hub._profiles["mt_src"] = types.SimpleNamespace(
                connection_id="mt_src",
                name="MT源",
                db_type="SQLITE",
                driver_track="NATIVE",
                host="",
                port=0,
                sqlite_path=src_db,
                dbname=src_db,
                default_schema="main",
            )
            ctx.connection_hub._profiles["mt_tgt"] = types.SimpleNamespace(
                connection_id="mt_tgt",
                name="MT目标",
                db_type="SQLITE",
                driver_track="NATIVE",
                host="",
                port=0,
                sqlite_path=tgt_db,
                dbname=tgt_db,
                default_schema="main",
            )

            @contextlib.contextmanager
            def _ro_sess(cid: str, timeout_sec: int = 12):
                _ = timeout_sec
                prof = ctx.connection_hub.require_profile(cid)
                c = sqlite3.connect(f"file:{prof.sqlite_path}?mode=ro", uri=True, timeout=10.0)
                c.row_factory = sqlite3.Row
                try:
                    yield c
                finally:
                    c.close()

            orig_ro = ctx.connection_hub.readonly_session
            ctx.connection_hub.readonly_session = _ro_sess
            try:
                client.put("/api/modules/data_migrator/guards/mt_tgt", json={"env_tier": "DEV", "write_locked": False})

                def _fake_after_read_drop(binary_path, envelope, *, on_event=None, cancel_check=None):
                    _ = (binary_path, envelope, on_event, cancel_check)
                    return {
                        "event": "done",
                        "ok": False,
                        "rows_done": 0,
                        "bytes_done": 0,
                        "rows_read": 50000,
                        "bytes_read": 4194304,
                        "done_shards": 0,
                        "failed_shards": 1,
                        "sql_proofs": [],
                        "errors": ["connection reset by peer"],
                        "archive_shards": [],
                    }

                with mock.patch.object(svc_mod, "resolve_active_sidecar_binary", return_value="/fake/sidecar"), \
                     mock.patch.object(svc_mod, "probe_sidecar_status", return_value={"available": True, "binary_found": True}), \
                     mock.patch.object(svc_mod, "run_sidecar_ipc_job", side_effect=_fake_after_read_drop):
                    r_no_fb = client.post(
                        "/api/modules/data_migrator/jobs/start",
                        json={
                            "job_mode": "db2db",
                            "src_conn_id": "mt_src",
                            "tgt_conn_id": "mt_tgt",
                            "write_mode": "recreate",
                            "run_sync": True,
                            "tables": [{"src_schema": "main", "src_table": "tbl_a", "tgt_table": "tbl_a_nofb"}],
                        },
                    )
                self.assertEqual(r_no_fb.status_code, 200)
                self.assertEqual(r_no_fb.json()["job"]["status"], "failed")
                self.assertNotIn("降级", r_no_fb.json()["job"]["engine_used"])

                # 3) 多表并行导出 (table_concurrency=2) -> 校验 2 表并发执行汇总 70 行且 manifest 顺序严格保真！
                arc_dir = os.path.join(tmp, "mt_export.dogarc")
                client.put("/api/modules/data_migrator/sidecar", json={"enabled": False})
                r_mt = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "export",
                        "src_conn_id": "mt_src",
                        "archive_path": arc_dir,
                        "archive_compression": "gzip",
                        "perf_preset": "balanced",
                        "advanced": {"table_concurrency": 2, "reader_concurrency": 4, "writer_concurrency": 4},
                        "run_sync": True,
                        "tables": [
                            {"src_schema": "main", "src_table": "tbl_a"},
                            {"src_schema": "main", "src_table": "tbl_b"},
                        ],
                    },
                )
                self.assertEqual(r_mt.status_code, 200)
                j_mt = r_mt.json()["job"]
                self.assertEqual(j_mt["status"], "done", j_mt)
                self.assertEqual(j_mt["done_tables"], 2)
                self.assertEqual(j_mt["rows_done"], 70)
                with open(os.path.join(arc_dir, "manifest.json"), "r", encoding="utf-8") as mf:
                    manifest = json.load(mf)
                self.assertEqual([t["table_name"] for t in manifest["tables"]], ["tbl_a", "tbl_b"])
                self.assertEqual([t["total_rows"] for t in manifest["tables"]], [30, 40])
            finally:
                ctx.connection_hub.readonly_session = orig_ro

            # 4) Rust Sidecar 真实端到端：分组多分区单连接串行读 + 零提交瞬断安全重试零重复
            client.put("/api/modules/data_migrator/sidecar", json={"enabled": True})
            binary = resolve_active_sidecar_binary(ctx.store)
            if not binary:
                return

            def _send_be(sock: socket.socket, tag: bytes, payload: bytes) -> None:
                sock.sendall(tag + struct.pack("!I", len(payload) + 4) + payload)

            def _recv_exact(sock: socket.socket, n: int) -> bytes:
                buf = bytearray()
                while len(buf) < n:
                    ch = sock.recv(n - len(buf))
                    if not ch:
                        raise EOFError("eof")
                    buf.extend(ch)
                return bytes(buf)

            def _recv_fe(sock: socket.socket) -> tuple[bytes, bytes]:
                hdr = _recv_exact(sock, 5)
                mlen = struct.unpack("!I", hdr[1:5])[0]
                return hdr[:1], (_recv_exact(sock, mlen - 4) if mlen > 4 else b"")

            seen_sqls: list[str] = []
            src_conn_count = [0]
            drop_first_copy = [True]
            stop_srv = threading.Event()
            lock_s = threading.Lock()

            def _serve_pg(conn: socket.socket, role: str) -> None:
                if role == "src":
                    with lock_s:
                        src_conn_count[0] += 1
                try:
                    raw_len = struct.unpack("!I", _recv_exact(conn, 4))[0]
                    body = _recv_exact(conn, raw_len - 4)
                    if raw_len == 8 and body == b"\x04\xd2\x16\x2f":
                        conn.sendall(b"N")
                        raw_len = struct.unpack("!I", _recv_exact(conn, 4))[0]
                        _recv_exact(conn, raw_len - 4)
                    _send_be(conn, b"R", struct.pack("!i", 0))
                    _send_be(conn, b"Z", b"I")
                    while not stop_srv.is_set():
                        tag, payload = _recv_fe(conn)
                        if tag == b"X":
                            break
                        sql = payload.rstrip(b"\x00").decode("utf-8", errors="replace").strip()
                        if role == "src" and sql.upper().startswith("COPY (SELECT"):
                            with lock_s:
                                seen_sqls.append(sql)
                                should_drop = drop_first_copy[0]
                                if should_drop:
                                    drop_first_copy[0] = False
                            if should_drop:
                                # 模拟第 1 次拉流在 0 提交行时发生网络闪断（无 CopyDone，直接断连接）
                                _send_be(conn, b"H", struct.pack("!BHHH", 0, 1, 0, 0))
                                conn.close()
                                return
                            _send_be(conn, b"H", struct.pack("!BHHH", 0, 1, 0, 0))
                            _send_be(conn, b"d", b"R1\nR2\n")
                            _send_be(conn, b"c", b"")
                            _send_be(conn, b"C", b"COPY 2\x00")
                            _send_be(conn, b"Z", b"I")
                        elif role == "tgt" and "FROM STDIN" in sql.upper():
                            _send_be(conn, b"G", struct.pack("!BHHH", 0, 1, 0, 0))
                            while True:
                                ct, _ = _recv_fe(conn)
                                if ct in (b"c", b"f"):
                                    break
                            _send_be(conn, b"C", b"COPY 2\x00")
                            _send_be(conn, b"Z", b"T")
                        else:
                            _send_be(conn, b"C", b"OK\x00")
                            _send_be(conn, b"Z", b"I")
                except (EOFError, OSError):
                    pass
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass

            def _bind_pg(role: str):
                srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                srv.bind(("127.0.0.1", 0))
                srv.listen(16)
                srv.settimeout(0.2)
                port = srv.getsockname()[1]

                def _loop():
                    while not stop_srv.is_set():
                        try:
                            c, _ = srv.accept()
                            threading.Thread(target=_serve_pg, args=(c, role), daemon=True).start()
                        except socket.timeout:
                            continue
                        except OSError:
                            break

                th = threading.Thread(target=_loop, daemon=True)
                th.start()
                return srv, port, th

            s_srv, s_port, s_th = _bind_pg("src")
            t_srv, t_port, t_th = _bind_pg("tgt")
            try:
                # 4a) 含 2 个分区的分组分片 + 首次闪断自动重试：最终读完 p_a (2行) + p_b (2行) = 4行，零重复！
                env_grp = {
                    "protocol_version": 1,
                    "job_id": "TEST-GRP-RETRY",
                    "job_mode": "db2db",
                    "table_key": "dw.big_part",
                    "source": {"db_type": "DWS", "host": "127.0.0.1", "port": s_port, "dbname": "gaussdb", "user": "u", "password": "p", "sslmode": "disable"},
                    "target": {"db_type": "DWS", "host": "127.0.0.1", "port": t_port, "dbname": "gaussdb", "user": "u", "password": "p", "sslmode": "disable"},
                    "src_schema": "dw",
                    "src_table": "big_part",
                    "tgt_schema": "dw",
                    "tgt_table": "big_part_tgt",
                    "select_exprs": ['"id"'],
                    "target_cols": ["id"],
                    "column_mappings": [{"source_column": "id", "target_column": "id", "keep": True, "mask_rule": "none"}],
                    "write_mode": "append",
                    "auto_create_target": False,
                    "shards": [
                        {
                            "shard_id": "g0",
                            "shard_idx": 0,
                            "label": "分区组 #1 (2 个分区)",
                            "partition_names": ["p_202610", "p_202611"],
                            "predicate_sql": "",
                            "status": "pending",
                        }
                    ],
                    "perf": {"reader_concurrency": 1, "writer_concurrency": 1, "chunk_bytes_mb": 1, "commit_bytes_mb": 8, "memory_budget_mb": 64},
                }
                res_grp = run_sidecar_ipc_job(binary, env_grp)
                self.assertTrue(res_grp.get("ok"), res_grp)
                self.assertEqual(res_grp.get("rows_done"), 4)
                self.assertEqual(res_grp.get("rows_read"), 4)
                # 第 1 次尝试建 1 条源连接闪断，第 2 次尝试仅建 1 条源连接完成全部 2 个分区 -> 总连接数 == 2！
                self.assertEqual(src_conn_count[0], 2)
                self.assertTrue(any('PARTITION ("p_202610")' in s for s in seen_sqls), seen_sqls)
                self.assertTrue(any('PARTITION ("p_202611")' in s for s in seen_sqls), seen_sqls)
            finally:
                stop_srv.set()
                s_srv.close()
                t_srv.close()
                s_th.join(timeout=2)
                t_th.join(timeout=2)

            # 4b) Rust Sidecar Inceptor TABLESAMPLE(BUCKET i OUT OF d) 端到端 SQL 发送验证
            inc_seen_sqls: list[str] = []
            stop_inc = threading.Event()

            def _wh(ftype: int, fid: int) -> bytes:
                return struct.pack(">Bh", ftype, fid)

            def _wb(raw: bytes) -> bytes:
                return struct.pack(">I", len(raw)) + raw

            def _ok_status() -> bytes:
                return _wh(12, 1) + _wh(8, 1) + struct.pack(">i", 0) + b"\x00"

            def _pack_reply(method: str, seq: int, body: bytes) -> bytes:
                mb = method.encode("utf-8")
                msg = struct.pack(">II", 0x80010002, len(mb)) + mb + struct.pack(">i", seq) + body + b"\x00"
                return struct.pack(">I", len(msg)) + msg

            def _build_single_int_page(vals: list[int]) -> bytes:
                out = bytearray()
                out += _wh(12, 0) + _ok_status()
                out += _wh(2, 2) + b"\x00"
                out += _wh(12, 3) + _wh(10, 1) + struct.pack(">q", 0)
                out += _wh(15, 3) + bytes([12]) + struct.pack(">I", 1)
                out += _wh(12, 4) + _wh(15, 1) + bytes([8]) + struct.pack(">I", len(vals))
                for v in vals:
                    out += struct.pack(">i", v)
                out += _wh(11, 2) + _wb(b"\x00") + b"\x00\x00"
                out += b"\x00\x00"
                return bytes(out)

            def _serve_inc_sample(conn: socket.socket) -> None:
                try:
                    h1 = _recv_exact(conn, 5)
                    _recv_exact(conn, struct.unpack(">BI", h1)[1])
                    h2 = _recv_exact(conn, 5)
                    _recv_exact(conn, struct.unpack(">BI", h2)[1])
                    conn.sendall(struct.pack(">BI", 5, 0))
                    page_no = 0
                    while True:
                        flen = struct.unpack(">I", _recv_exact(conn, 4))[0]
                        raw = _recv_exact(conn, flen)
                        nlen = struct.unpack_from(">I", raw, 4)[0]
                        method = raw[8 : 8 + nlen].decode("utf-8")
                        seq = struct.unpack_from(">i", raw, 8 + nlen)[0]
                        if method == "OpenSession":
                            hid = _wh(11, 1) + _wb(b"1234567890abcdef") + _wh(11, 2) + _wb(b"fedcba0987654321") + b"\x00"
                            sh = _wh(12, 1) + hid + b"\x00"
                            body = _wh(12, 0) + _ok_status() + _wh(8, 2) + struct.pack(">i", 4) + _wh(12, 3) + sh + b"\x00"
                            conn.sendall(_pack_reply(method, seq, body))
                        elif method == "ExecuteStatement":
                            with lock_s:
                                inc_seen_sqls.append(raw.decode("utf-8", errors="ignore"))
                            hid = _wh(11, 1) + _wb(b"op1234567890abcd") + _wh(11, 2) + _wb(b"opsec_0987654321") + b"\x00"
                            oph = _wh(12, 1) + hid + _wh(8, 2) + struct.pack(">i", 0) + _wh(2, 3) + b"\x01\x00"
                            body = _wh(12, 0) + _ok_status() + _wh(12, 2) + oph + b"\x00"
                            conn.sendall(_pack_reply(method, seq, body))
                            page_no = 0
                        elif method == "FetchResults":
                            page_no += 1
                            body = _build_single_int_page([101, 102]) if page_no == 1 else _build_single_int_page([])
                            conn.sendall(_pack_reply(method, seq, body))
                        elif method in ("CloseOperation", "CloseSession"):
                            conn.sendall(_pack_reply(method, seq, _wh(12, 0) + _ok_status() + b"\x00"))
                            if method == "CloseSession":
                                break
                except Exception:
                    pass
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass

            inc_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            inc_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            inc_srv.bind(("127.0.0.1", 0))
            inc_port = inc_srv.getsockname()[1]
            inc_srv.listen(8)
            inc_srv.settimeout(0.2)

            def _accept_inc():
                while not stop_inc.is_set():
                    try:
                        c, _ = inc_srv.accept()
                        threading.Thread(target=_serve_inc_sample, args=(c,), daemon=True).start()
                    except socket.timeout:
                        continue
                    except OSError:
                        break

            ith = threading.Thread(target=_accept_inc, daemon=True)
            ith.start()
            try:
                tgt_sq = os.path.join(tmp, "inc_bucket_out.db")
                env_bkt = {
                    "protocol_version": 1,
                    "job_id": "TEST-INC-BKT",
                    "job_mode": "db2db",
                    "table_key": "dw_bank.bucketed_tbl",
                    "source": {
                        "db_type": "INCEPTOR",
                        "host": "127.0.0.1",
                        "port": inc_port,
                        "dbname": "dw_bank",
                        "user": "hive",
                        "password": "secret",
                        "auth_mode": "LDAP",
                    },
                    "target": {"db_type": "SQLITE", "sqlite_path": tgt_sq},
                    "src_schema": "dw_bank",
                    "src_table": "bucketed_tbl",
                    "tgt_schema": "main",
                    "tgt_table": "bucketed_out",
                    "select_exprs": ["`id`"],
                    "target_cols": ["id"],
                    "column_mappings": [{"source_column": "id", "target_column": "id", "keep": True, "mask_rule": "none"}],
                    "write_mode": "recreate",
                    "create_ddl": 'CREATE TABLE "main"."bucketed_out" ("id" INTEGER)',
                    "auto_create_target": True,
                    "shards": [
                        {
                            "shard_id": "b0",
                            "shard_idx": 0,
                            "label": "分桶 1/2",
                            "predicate_sql": "dt = '20261214'",
                            "table_sample_sql": "TABLESAMPLE(BUCKET 1 OUT OF 2)",
                            "status": "pending",
                        },
                        {
                            "shard_id": "b1",
                            "shard_idx": 1,
                            "label": "分桶 2/2",
                            "predicate_sql": "dt = '20261214'",
                            "table_sample_sql": "TABLESAMPLE(BUCKET 2 OUT OF 2)",
                            "status": "pending",
                        },
                    ],
                    "perf": {"reader_concurrency": 2, "writer_concurrency": 2, "batch_size": 1000, "chunk_bytes_mb": 1, "commit_bytes_mb": 8, "memory_budget_mb": 64},
                }
                res_bkt = run_sidecar_ipc_job(binary, env_bkt)
                self.assertTrue(res_bkt.get("ok"), res_bkt)
                self.assertEqual(res_bkt.get("rows_done"), 4)
                joined_inc = " | ".join(inc_seen_sqls)
                self.assertIn("TABLESAMPLE(BUCKET 1 OUT OF 2) WHERE dt = '20261214'", joined_inc)
                self.assertIn("TABLESAMPLE(BUCKET 2 OUT OF 2) WHERE dt = '20261214'", joined_inc)
            finally:
                stop_inc.set()
                inc_srv.close()
                ith.join(timeout=2)

    def test_30_compare_bridge_import_reverse_silent_match_and_plan_refresh(self) -> None:
        """端到端验证 v1.4.0 异构同步：数据对比正/反向导入、静默自动匹配、已有目标表非空护栏、
        transform_expr 显式下推、异名主键 STAGE_UPSERT、双端过滤轧差与方案集按需刷新."""
        import types

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            ctx = app.state.platform_ctx

            # 1) 创建独立的异构目标 SQLite 库（已有异名表、异名列、额外必填列 etl_src_sys）
            tgt_db = os.path.join(tmp, "het_target.sqlite3")
            with contextlib.closing(sqlite3.connect(tgt_db)) as conn:
                conn.executescript(
                    """
                    CREATE TABLE dwd_customer_info (
                        customer_code TEXT PRIMARY KEY,
                        full_name TEXT NOT NULL,
                        cert_no TEXT,
                        risk_lvl TEXT,
                        biz_dt TEXT,
                        etl_src_sys TEXT NOT NULL
                    );
                    INSERT INTO dwd_customer_info VALUES ('C001', '旧姓名', 'OLD_ID', 'C', '2024-01-15', 'LEGACY');
                    """
                )
                conn.commit()

            ctx.connection_hub._profiles["conn_het_tgt"] = types.SimpleNamespace(
                connection_id="conn_het_tgt",
                name="异构目标数仓",
                db_type="SQLITE",
                host="",
                port=0,
                sqlite_path=tgt_db,
                dbname=tgt_db,
                default_schema="main",
                standard_format="AUTO",
            )

            @contextlib.contextmanager
            def _multi_readonly(connection_id: str, timeout_sec: int = 12):
                _ = timeout_sec
                prof = ctx.connection_hub.require_profile(connection_id)
                conn = sqlite3.connect(f"file:{prof.sqlite_path}?mode=ro", uri=True, timeout=10.0)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA query_only = ON;")
                try:
                    yield conn
                finally:
                    conn.close()

            ctx.connection_hub.readonly_session = _multi_readonly
            client.put(
                "/api/modules/data_migrator/guards/conn_het_tgt",
                json={"env_tier": "DEV", "write_locked": False},
            )
            client.put(
                "/api/modules/data_migrator/guards/conn_demo_sqlite",
                json={"env_tier": "DEV", "write_locked": False},
            )

            # 2) 在工作区库中种入平台「数据对比」共享表 (cmp_links / cross_table_bindings / cross_column_bindings)
            with ctx.store.module_db(scope="workspace") as wconn:
                wconn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS cmp_links (
                        link_id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        link_mode TEXT NOT NULL DEFAULT 'cross_db',
                        source_connection_id TEXT NOT NULL DEFAULT '',
                        target_connection_id TEXT NOT NULL DEFAULT '',
                        default_source_schema TEXT NOT NULL DEFAULT '',
                        default_target_schema TEXT NOT NULL DEFAULT '',
                        whitelist_json TEXT NOT NULL DEFAULT '{}',
                        default_filter_sql TEXT NOT NULL DEFAULT '',
                        default_params_json TEXT NOT NULL DEFAULT '{}',
                        notes TEXT NOT NULL DEFAULT '',
                        sort_order INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS cross_table_bindings (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        std_table_key TEXT NOT NULL UNIQUE,
                        std_schema_name TEXT NOT NULL DEFAULT 'main',
                        std_table_name TEXT NOT NULL,
                        std_table_comment TEXT NOT NULL DEFAULT '',
                        source_schema TEXT NOT NULL DEFAULT '',
                        source_table TEXT NOT NULL DEFAULT '',
                        target_schema TEXT NOT NULL DEFAULT '',
                        target_table TEXT NOT NULL DEFAULT '',
                        link_id TEXT NOT NULL DEFAULT '',
                        source_connection_id TEXT NOT NULL DEFAULT '',
                        target_connection_id TEXT NOT NULL DEFAULT '',
                        key_columns_json TEXT NOT NULL DEFAULT '[]',
                        filter_sql TEXT NOT NULL DEFAULT '',
                        source_filter_sql TEXT NOT NULL DEFAULT '',
                        target_filter_sql TEXT NOT NULL DEFAULT '',
                        whitelist_override_json TEXT NOT NULL DEFAULT '',
                        lineage_mode TEXT NOT NULL DEFAULT 'manual',
                        notes TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS cross_column_bindings (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        std_table_key TEXT NOT NULL,
                        row_index INTEGER NOT NULL,
                        orig_col_name TEXT NOT NULL DEFAULT '',
                        orig_col_type TEXT NOT NULL DEFAULT '',
                        orig_col_comment TEXT NOT NULL DEFAULT '',
                        std_col_name TEXT NOT NULL,
                        std_col_type TEXT NOT NULL DEFAULT '',
                        std_col_comment TEXT NOT NULL DEFAULT '',
                        bound_source_col TEXT NOT NULL DEFAULT '',
                        bound_target_col TEXT NOT NULL DEFAULT '',
                        source_std_code TEXT NOT NULL DEFAULT '',
                        target_std_code TEXT NOT NULL DEFAULT '',
                        source_schema_override TEXT NOT NULL DEFAULT '',
                        source_table_override TEXT NOT NULL DEFAULT '',
                        transform_expr TEXT NOT NULL DEFAULT '',
                        lineage_source TEXT NOT NULL DEFAULT 'manual',
                        is_key INTEGER NOT NULL DEFAULT 0,
                        ignore_in_data_diff INTEGER NOT NULL DEFAULT 0,
                        col_whitelist_json TEXT NOT NULL DEFAULT '',
                        confidence REAL NOT NULL DEFAULT 1.0,
                        evidence_ref TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL
                    );
                    INSERT INTO cmp_links (
                        link_id, name, link_mode, source_connection_id, target_connection_id,
                        default_source_schema, default_target_schema, default_filter_sql, default_params_json,
                        created_at, updated_at
                    ) VALUES (
                        'lk_core_to_dwd', '核心库 → 异构目标数仓', 'cross_db',
                        'conn_demo_sqlite', 'conn_het_tgt', 'main', 'main',
                        '', '{"min_dt": "2024-01-01"}', '2026-12-15 10:00:00', '2026-12-15 10:00:00'
                    );
                    INSERT INTO cross_table_bindings (
                        std_table_key, std_schema_name, std_table_name,
                        source_schema, source_table, target_schema, target_table,
                        link_id, source_connection_id, target_connection_id,
                        key_columns_json, filter_sql, updated_at
                    ) VALUES (
                        'dwd_customer_info', 'main', 'dwd_customer_info',
                        'main', 'dim_customer', 'main', 'dwd_customer_info',
                        'lk_core_to_dwd', 'conn_demo_sqlite', 'conn_het_tgt',
                        '["cust_id"]', 'open_date >= ''${min_dt}''', '2026-12-15 10:00:00'
                    );
                    INSERT INTO cross_column_bindings (
                        std_table_key, row_index, std_col_name, bound_source_col, bound_target_col,
                        source_table_override, transform_expr, is_key, ignore_in_data_diff, updated_at
                    ) VALUES
                        ('dwd_customer_info', 1, 'customer_code', 'cust_id', 'customer_code', '', '', 1, 0, '2026-12-15 10:00:00'),
                        ('dwd_customer_info', 2, 'full_name', 'cust_name', 'full_name', '', '客户姓名去空白处理说明', 0, 0, '2026-12-15 10:00:00'),
                        ('dwd_customer_info', 3, 'cert_no', 'id_no', 'cert_no', '', '', 0, 1, '2026-12-15 10:00:00'),
                        ('dwd_customer_info', 4, 'biz_dt', 'open_date', 'biz_dt', '', '', 0, 0, '2026-12-15 10:00:00'),
                        ('dwd_customer_info', 5, 'aux_score', 'score_val', 'aux_score', 'aux_risk_tbl', '', 0, 0, '2026-12-15 10:00:00');
                    """
                )

            # 3) 验证概览计数与数据对比目录读取
            ov = client.get("/api/modules/data_migrator/overview").json()
            self.assertEqual(ov["compare_pair_count"], 1)

            cat = client.get("/api/modules/data_migrator/compare/catalog").json()
            self.assertTrue(cat["ok"])
            self.assertTrue(cat["available"])
            self.assertEqual(cat["total_pairs"], 1)
            pair0 = cat["links"][0]["pairs"][0]
            self.assertTrue(pair0["is_renamed_table"])
            self.assertTrue(pair0["has_transform"])
            self.assertTrue(pair0["is_multi_source"])
            self.assertEqual(pair0["extra_source_tables"], 1)
            self.assertEqual(pair0["paired_count"], 5)

            # 4) 正向导入：验证主键翻译、双端过滤自动翻译、多源副表跳过、ignore_in_data_diff 保留、transform_expr 仅作提示不下推
            imp = client.post(
                "/api/modules/data_migrator/compare/import-specs",
                json={"table_keys": ["dwd_customer_info"], "reversed": False},
            ).json()
            self.assertTrue(imp["ok"])
            self.assertEqual(imp["src_conn_id"], "conn_demo_sqlite")
            self.assertEqual(imp["tgt_conn_id"], "conn_het_tgt")
            self.assertEqual(imp["variables"].get("min_dt"), "2024-01-01")
            spec = imp["tables"][0]
            self.assertEqual(spec["tgt_table"], "dwd_customer_info")
            self.assertEqual(spec["key_columns"], ["customer_code"])
            self.assertEqual(spec["where_sql"], "open_date >= '${min_dt}'")
            self.assertEqual(spec["tgt_where_sql"], "biz_dt >= '${min_dt}'")
            self.assertEqual(len(spec["skipped_multi_source_columns"]), 1)
            self.assertEqual(spec["skipped_multi_source_columns"][0]["source_table"], "aux_risk_tbl")
            by_src = {c["source_column"]: c for c in spec["column_mappings"]}
            self.assertEqual(by_src["cust_name"]["transform_hint"], "客户姓名去空白处理说明")
            self.assertEqual(by_src["cust_name"]["source_expr"], "")
            self.assertTrue(by_src["id_no"]["keep"])
            self.assertTrue(by_src["id_no"]["compare_ignored"])

            # 5) 体检护栏：已有目标表自动探测 target_exists=True、auto_create_target=False，且检出未映射 NOT NULL 列 etl_src_sys
            pf1 = client.post(
                "/api/modules/data_migrator/preflight",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": imp["src_conn_id"],
                    "tgt_conn_id": imp["tgt_conn_id"],
                    "write_mode": "upsert",
                    "variables": imp["variables"],
                    "tables": [spec],
                },
            ).json()
            self.assertTrue(pf1["ok"])
            t1 = pf1["tables"][0]
            self.assertTrue(t1["target_exists"])
            self.assertFalse(t1["auto_create_target"])
            self.assertEqual(t1["missing_required_count"], 1)
            self.assertEqual(t1["missing_required_target_cols"][0]["column_name"], "etl_src_sys")
            self.assertEqual(len(t1["skipped_multi_source_columns"]), 1)
            self.assertEqual(t1["skipped_multi_source_columns"][0]["source_table"], "aux_risk_tbl")

            # 6) 补齐 etl_src_sys 派生常量列 + 显式开启单列 source_expr 下推，执行异名主键 STAGE_UPSERT 与双端过滤轧差
            spec_ready = {
                **spec,
                "column_mappings": [
                    (
                        {**c, "source_expr": "TRIM(cust_name) || '_VIP'"}
                        if c["source_column"] == "cust_name"
                        else c
                    )
                    for c in spec["column_mappings"]
                ],
                "derived_columns": [
                    {"expr": "'CORE_MIG'", "target_column": "etl_src_sys", "target_type": "TEXT", "keep": True}
                ],
            }
            pf2 = client.post(
                "/api/modules/data_migrator/preflight",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": imp["src_conn_id"],
                    "tgt_conn_id": imp["tgt_conn_id"],
                    "write_mode": "upsert",
                    "variables": imp["variables"],
                    "tables": [spec_ready],
                },
            ).json()
            self.assertEqual(pf2["tables"][0]["missing_required_count"], 0)
            self.assertEqual(pf2["tables"][0]["expr_count"], 1)

            job_res = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": imp["src_conn_id"],
                    "tgt_conn_id": imp["tgt_conn_id"],
                    "write_mode": "upsert",
                    "variables": imp["variables"],
                    "run_sync": True,
                    "tables": [spec_ready],
                },
            )
            self.assertEqual(job_res.status_code, 200, job_res.text)
            job = job_res.json()["job"]
            self.assertEqual(job["status"], "done", job)
            self.assertEqual(job["rows_done"], 3)

            with contextlib.closing(sqlite3.connect(tgt_db)) as conn:
                rows = conn.execute(
                    "SELECT customer_code, full_name, cert_no, biz_dt, etl_src_sys FROM dwd_customer_info ORDER BY customer_code"
                ).fetchall()
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[0], ("C001", "张明_VIP", "110101199001011234", "2024-03-15", "CORE_MIG"))

            # 双端异名过滤条件 (open_date vs biz_dt) 下轧差核对必须通过
            rec = client.post(
                "/api/modules/data_migrator/reconcile",
                json={"job_id": job["job_id"]},
            ).json()
            self.assertTrue(rec["ok"])
            self.assertTrue(rec["matched"], rec)
            self.assertEqual(rec["tables"][0]["source_rows"], 3)
            self.assertEqual(rec["tables"][0]["target_rows"], 3)

            # 7) 手动选表（未传 tgt_table 和 column_mappings）时自动静默命中对比映射
            pf_silent = client.post(
                "/api/modules/data_migrator/preflight",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": "conn_demo_sqlite",
                    "tgt_conn_id": "conn_het_tgt",
                    "variables": {"min_dt": "2024-01-01"},
                    "tables": [{"src_schema": "main", "src_table": "dim_customer"}],
                },
            ).json()
            ts = pf_silent["tables"][0]
            self.assertEqual(ts["mapping_source"], "compare")
            self.assertEqual(ts["tgt_table"], "dwd_customer_info")
            self.assertEqual(ts["key_columns"], ["customer_code"])
            self.assertEqual(ts["tgt_where_sql"], "biz_dt >= '${min_dt}'")

            # 8) 反向导入翻转验证 (目标 -> 来源)
            imp_rev = client.post(
                "/api/modules/data_migrator/compare/import-specs",
                json={"table_keys": ["dwd_customer_info"], "reversed": True},
            ).json()
            self.assertEqual(imp_rev["src_conn_id"], "conn_het_tgt")
            self.assertEqual(imp_rev["tgt_conn_id"], "conn_demo_sqlite")
            rev_spec = imp_rev["tables"][0]
            self.assertEqual(rev_spec["src_table"], "dwd_customer_info")
            self.assertEqual(rev_spec["tgt_table"], "dim_customer")
            self.assertEqual(rev_spec["key_columns"], ["cust_id"])
            self.assertEqual(rev_spec["where_sql"], "biz_dt >= '${min_dt}'")
            self.assertEqual(rev_spec["tgt_where_sql"], "open_date >= '${min_dt}'")
            rev_by_src = {c["source_column"]: c for c in rev_spec["column_mappings"]}
            self.assertTrue(rev_by_src["full_name"]["transform_hint"].startswith("[原方向逻辑参考]"))

            # 9) 方案集快照保存 + 数据对比新增列后按需刷新（保留原有脱敏与源端表达式）
            saved_plan = client.post(
                "/api/modules/data_migrator/plans",
                json={
                    "name": "异构客户同步方案",
                    "job_mode": "db2db",
                    "src_conn_id": "conn_demo_sqlite",
                    "tgt_conn_id": "conn_het_tgt",
                    "write_mode": "upsert",
                    "variables": {"min_dt": "2024-01-01"},
                    "tables": [
                        {
                            **spec_ready,
                            "column_mappings": [
                                (
                                    {**c, "mask_rule": "id_card"}
                                    if c["source_column"] == "id_no"
                                    else c
                                )
                                for c in spec_ready["column_mappings"]
                            ],
                        }
                    ],
                },
            ).json()["item"]
            self.assertEqual(saved_plan["tables"][0]["compare_table_key"], "dwd_customer_info")

            # 在数据对比里新配对第 5 个字段 risk_grade -> risk_lvl
            with ctx.store.module_db(scope="workspace") as wconn:
                wconn.execute(
                    """
                    INSERT INTO cross_column_bindings (
                        std_table_key, row_index, std_col_name, bound_source_col, bound_target_col,
                        source_table_override, transform_expr, is_key, ignore_in_data_diff, updated_at
                    ) VALUES (
                        'dwd_customer_info', 6, 'risk_lvl', 'risk_grade', 'risk_lvl', '', '', 0, 0, '2026-12-15 11:00:00'
                    )
                    """
                )

            refreshed = client.post(
                f"/api/modules/data_migrator/plans/{saved_plan['plan_id']}/refresh-compare"
            ).json()
            self.assertTrue(refreshed["ok"])
            self.assertEqual(refreshed["refreshed_count"], 1)
            ref_cols = {c["source_column"]: c for c in refreshed["plan"]["tables"][0]["column_mappings"]}
            self.assertIn("risk_grade", ref_cols)
            self.assertEqual(ref_cols["risk_grade"]["target_column"], "risk_lvl")
            # 确认原脱敏与显式表达式未被刷新冲掉
            self.assertEqual(ref_cols["id_no"]["mask_rule"], "id_card")
            self.assertEqual(ref_cols["cust_name"]["source_expr"], "TRIM(cust_name) || '_VIP'")

    def test_31_target_catalog_smart_match_std_code_and_existing_type_diagnostics(self) -> None:
        """验证无对比映射时的自由异构能力：目标目录检索、同 std_code 优先智能配对、已有目标列类型诊断与协议无损值兼容."""
        import types

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            ctx = app.state.platform_ctx

            # 创建目标库表（含完全异名但同数据标准列 c_partner_key、归一化列 name_str 等）
            tgt_db = os.path.join(tmp, "smart_target.sqlite3")
            with contextlib.closing(sqlite3.connect(tgt_db)) as conn:
                conn.executescript(
                    """
                    CREATE TABLE ads_cust_profile (
                        c_partner_key TEXT PRIMARY KEY,
                        f_cust_name TEXT NOT NULL,
                        open_date TEXT,
                        extra_note TEXT
                    );
                    """
                )
                conn.commit()
            ctx.connection_hub._profiles["conn_smart_tgt"] = types.SimpleNamespace(
                connection_id="conn_smart_tgt",
                name="智能配对目标库",
                db_type="SQLITE",
                host="",
                port=0,
                sqlite_path=tgt_db,
                dbname=tgt_db,
                default_schema="main",
                standard_format="AUTO",
            )

            @contextlib.contextmanager
            def _multi_readonly(connection_id: str, timeout_sec: int = 12):
                _ = timeout_sec
                prof = ctx.connection_hub.require_profile(connection_id)
                conn = sqlite3.connect(f"file:{prof.sqlite_path}?mode=ro", uri=True, timeout=10.0)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA query_only = ON;")
                try:
                    yield conn
                finally:
                    conn.close()

            ctx.connection_hub.readonly_session = _multi_readonly

            # 在工作区种入 field_standard_bindings：将源表 cust_id 与目标表 c_partner_key 绑定至同一标准 STD_CUST_ID
            with ctx.store.module_db(scope="workspace") as wconn:
                wconn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS field_standard_bindings (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        connection_id TEXT NOT NULL,
                        schema_name TEXT NOT NULL DEFAULT 'main',
                        table_name TEXT NOT NULL,
                        column_name TEXT NOT NULL,
                        col_key TEXT NOT NULL,
                        std_code TEXT NOT NULL DEFAULT '',
                        bind_source TEXT NOT NULL DEFAULT 'MANUAL',
                        compliance_status TEXT NOT NULL DEFAULT 'UNCHECKED',
                        compliance_detail TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL DEFAULT ''
                    );
                    INSERT INTO field_standard_bindings (connection_id, schema_name, table_name, column_name, col_key, std_code)
                    VALUES
                        ('conn_demo_sqlite', 'main', 'dim_customer', 'cust_id', 'main.dim_customer.cust_id', 'STD_CUST_ID'),
                        ('conn_smart_tgt', 'main', 'ads_cust_profile', 'c_partner_key', 'main.ads_cust_profile.c_partner_key', 'STD_CUST_ID');
                    """
                )

            # 1) 目标库目录与表元数据查询
            tcat = client.get("/api/modules/data_migrator/target/catalog?connection_id=conn_smart_tgt&query=profile").json()
            self.assertTrue(tcat["ok"])
            self.assertEqual(len(tcat["tables"]), 1)
            self.assertEqual(tcat["tables"][0]["table_name"], "ads_cust_profile")

            tmeta = client.get(
                "/api/modules/data_migrator/target/table-meta?connection_id=conn_smart_tgt&schema_name=main&table_name=ads_cust_profile"
            ).json()
            self.assertTrue(tmeta["exists"])
            self.assertEqual(tmeta["primary_keys"], ["c_partner_key"])

            # 2) 本地零延迟智能配对：std_code 优先 > 精确同名 > 归一化去前缀，未匹配列自动 keep=False
            sm = client.post(
                "/api/modules/data_migrator/mapping/smart-match",
                json={
                    "src_conn_id": "conn_demo_sqlite",
                    "src_schema": "main",
                    "src_table": "dim_customer",
                    "tgt_conn_id": "conn_smart_tgt",
                    "tgt_schema": "main",
                    "tgt_table": "ads_cust_profile",
                },
            ).json()
            self.assertTrue(sm["ok"])
            self.assertEqual(sm["matched_count"], 3)
            sm_by_src = {c["source_column"]: c for c in sm["column_mappings"]}
            self.assertEqual(sm_by_src["cust_id"]["target_column"], "c_partner_key")
            self.assertIn("STD_CUST_ID", sm_by_src["cust_id"]["match_reason"])
            self.assertEqual(sm_by_src["cust_name"]["target_column"], "f_cust_name")
            self.assertEqual(sm_by_src["open_date"]["target_column"], "open_date")
            self.assertFalse(sm_by_src["id_no"]["keep"])
            self.assertEqual(sm_by_src["id_no"]["target_column"], "")

            # 3) 已有目标列跨方言诊断、过滤列名安全翻译与协议无损值兼容单元测试
            from dataog_plugins.data_migrator.compare_bridge import translate_filter_columns
            from dataog_plugins.data_migrator.masking import compile_row_transformer
            from dataog_plugins.data_migrator.type_mapper import diagnose_existing_target_column

            # 金融小数 -> 浮点告警（不抛异常而是标 manual_confirm + is_financial_downgrade）
            d_flt = diagnose_existing_target_column("DECIMAL(18,4)", "DOUBLE PRECISION", "ORACLE", "DWS", src_col="AMT")
            self.assertEqual(d_flt["diag_level"], "manual_confirm")
            self.assertTrue(d_flt["is_financial_downgrade"])

            # 长度缩窄严格告警（绝不静默截断）
            d_narrow = diagnose_existing_target_column("VARCHAR(200)", "VARCHAR(50)", "MYSQL", "DWS", src_col="memo")
            self.assertEqual(d_narrow["diag_level"], "semantic_warn")
            self.assertIn("严禁静默截断", d_narrow["diag_note"])

            # CHAR -> VARCHAR 推荐 TRIM
            d_char = diagnose_existing_target_column("CHAR(20)", "VARCHAR(30)", "ORACLE", "DWS", src_col="CODE")
            self.assertIn("TRIM", d_char["suggested_expr"])

            # VARCHAR -> DATE 推荐显式 CAST
            d_date = diagnose_existing_target_column("VARCHAR(20)", "DATE", "MYSQL", "DWS", src_col="biz_dt")
            self.assertEqual(d_date["diag_level"], "semantic_warn")
            self.assertIn("AS DATE", d_date["suggested_expr"])

            # 0/1 <-> BOOLEAN 协议级无损值兼容
            d_b1 = diagnose_existing_target_column("TINYINT", "BOOLEAN", "MYSQL", "PGSQL", src_col="is_vip")
            self.assertEqual(d_b1["coercion"], "to_bool")
            d_b2 = diagnose_existing_target_column("BOOLEAN", "INTEGER", "PGSQL", "ORACLE", src_col="is_vip")
            self.assertEqual(d_b2["coercion"], "bool_to_int")

            tf = compile_row_transformer(
                [
                    {"source_column": "a", "target_column": "a", "keep": True, "coercion": "to_bool"},
                    {"source_column": "b", "target_column": "b", "keep": True, "coercion": "bool_to_int"},
                ],
                always_clean_nul=False,
            )
            self.assertIsNotNone(tf)
            self.assertEqual(tf([1, True]), [True, 1])  # type: ignore[misc]
            self.assertEqual(tf(["0", False]), [False, 0])  # type: ignore[misc]

            # 过滤条件列名翻译：严禁误改字符串字面量与 ${var}
            tr_sql = translate_filter_columns(
                "open_date >= '${open_date}' AND cust_id != 'cust_id' AND TRIM(cust_name) != ''",
                {"open_date": "biz_dt", "cust_id": "customer_code", "cust_name": "full_name"},
            )
            self.assertEqual(
                tr_sql,
                "biz_dt >= '${open_date}' AND customer_code != 'cust_id' AND TRIM(full_name) != ''",
            )

    def test_32_detailed_failure_diagnostics_log_export_and_large_target_catalog(self) -> None:
        """验证执行失败时全阶段结构化诊断日志采集、敏感密码脱敏、详细多格式导出 (.log/.md/.html/.json) 及目标目录 >500 表检索."""
        import types

        with tempfile.TemporaryDirectory() as tmpdir:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmpdir)
            client = dev_host.DevTestClient(app)
            ctx = app.state.platform_ctx

            tgt_db = os.path.join(tmpdir, "diag_target.db")
            with contextlib.closing(sqlite3.connect(tgt_db)) as conn:
                conn.executescript(
                    """
                    CREATE TABLE tgt_pk_conflict (
                        cust_id TEXT PRIMARY KEY,
                        cust_name TEXT NOT NULL
                    );
                    INSERT INTO tgt_pk_conflict (cust_id, cust_name) VALUES ('C001', '已存在主键值');
                    """
                )
            ctx.connection_hub._profiles["conn_diag_tgt"] = types.SimpleNamespace(
                connection_id="conn_diag_tgt",
                name="诊断目标库",
                db_type="SQLITE",
                host="",
                port=0,
                sqlite_path=tgt_db,
                dbname=tgt_db,
                default_schema="main",
                password="SuperSecretPassword999!",
                standard_format="AUTO",
            )

            @contextlib.contextmanager
            def _multi_ro(connection_id: str, timeout_sec: int = 12):
                _ = timeout_sec
                prof = ctx.connection_hub.require_profile(connection_id)
                c = sqlite3.connect(f"file:{prof.sqlite_path}?mode=ro", uri=True, timeout=10.0)
                c.row_factory = sqlite3.Row
                c.execute("PRAGMA query_only = ON;")
                try:
                    yield c
                finally:
                    c.close()

            ctx.connection_hub.readonly_session = _multi_ro
            client.put(
                "/api/modules/data_migrator/guards/conn_diag_tgt",
                json={"env_tier": "DEV", "write_locked": False},
            )
            client.put("/api/modules/data_migrator/sidecar", json={"enabled": False})

            # 1) 触发目标写入主键冲突失败（append 写入已有主键 C001），验证结构化诊断、排查建议、时间线与多格式导出
            res_pk = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": "conn_demo_sqlite",
                    "tgt_conn_id": "conn_diag_tgt",
                    "write_mode": "append",
                    "run_sync": True,
                    "tables": [
                        {
                            "src_schema": "main",
                            "src_table": "dim_customer",
                            "tgt_schema": "main",
                            "tgt_table": "tgt_pk_conflict",
                            "auto_create_target": False,
                            "column_mappings": [
                                {"source_column": "cust_id", "target_column": "cust_id", "keep": True},
                                {"source_column": "cust_name", "target_column": "cust_name", "keep": True},
                                {"source_column": "id_no", "target_column": "", "keep": False},
                                {"source_column": "risk_grade", "target_column": "", "keep": False},
                                {"source_column": "open_date", "target_column": "", "keep": False},
                            ],
                        }
                    ],
                },
            )
            self.assertEqual(res_pk.status_code, 200, res_pk.text)
            job_pk = res_pk.json()["job"]
            self.assertEqual(job_pk["status"], "failed")
            self.assertEqual(len(job_pk["error_details"]), 1)
            ed0 = job_pk["error_details"][0]
            self.assertEqual(ed0["stage"], "write")
            self.assertEqual(ed0["category"], "主键或唯一约束冲突")
            self.assertIn("主键", ed0["hint"])
            self.assertIn("INSERT INTO", ed0["sql"])
            self.assertTrue(len(job_pk["logs"]) >= 3)
            self.assertTrue(any(x["level"] == "ERROR" for x in job_pk["logs"]))
            self.assertTrue(len(job_pk["failed_shards_detail"]) >= 1)
            self.assertEqual(job_pk["table_states"][0]["status"], "failed")
            self.assertTrue(len(job_pk["table_states"][0]["error_details"]) >= 1)

            # 2) 验证 /jobs/{job_id}/diagnostic-log 及 4 种导出格式 (log / md / html / json) 与回执下载端点
            diag_resp = client.get(f"/api/modules/data_migrator/jobs/{job_pk['job_id']}/diagnostic-log")
            self.assertEqual(diag_resp.status_code, 200, diag_resp.text)
            report = diag_resp.json()["report"]
            self.assertTrue(report["summary"]["error_details"])
            self.assertTrue(report["summary"]["logs"])

            rcp_id = job_pk["receipt"]["receipt_id"]
            for fmt, expect_token in (
                ("log", "异常诊断明细"),
                ("md", "## 异常诊断明细"),
                ("html", "异常诊断明细"),
                ("json", "error_details"),
            ):
                dl_j = client.get(f"/api/modules/data_migrator/jobs/{job_pk['job_id']}/diagnostic-log/download?fmt={fmt}")
                self.assertEqual(dl_j.status_code, 200, dl_j.text)
                body_j = dl_j.content.decode("utf-8")
                self.assertIn(expect_token, body_j)
                self.assertIn("主键或唯一约束冲突", body_j)
                self.assertNotIn("SuperSecretPassword999!", body_j)

                dl_r = client.get(f"/api/modules/data_migrator/receipts/{rcp_id}/download?fmt={fmt}")
                self.assertEqual(dl_r.status_code, 200, dl_r.text)
                body_r = dl_r.content.decode("utf-8")
                self.assertIn(expect_token, body_r)
                self.assertIn("执行时间线日志" if fmt != "json" else "logs", body_r)
                self.assertNotIn("SuperSecretPassword999!", body_r)

            # 3) 触发目标准备阶段失败 (DELETE_INSERT 非法 WHERE 语法)：验证表状态正确标记 failed 且捕获精确失败 SQL
            res_prep = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": "conn_demo_sqlite",
                    "tgt_conn_id": "conn_diag_tgt",
                    "write_mode": "delete_insert",
                    "run_sync": True,
                    "tables": [
                        {
                            "src_schema": "main",
                            "src_table": "dim_customer",
                            "tgt_schema": "main",
                            "tgt_table": "tgt_pk_conflict",
                            "auto_create_target": False,
                            "delete_where_sql": "non_existent_col_xyz = '1'",
                            "column_mappings": [
                                {"source_column": "cust_id", "target_column": "cust_id", "keep": True},
                                {"source_column": "cust_name", "target_column": "cust_name", "keep": True},
                            ],
                        }
                    ],
                },
            )
            self.assertEqual(res_prep.status_code, 200, res_prep.text)
            job_prep = res_prep.json()["job"]
            self.assertEqual(job_prep["status"], "failed")
            self.assertEqual(job_prep["table_states"][0]["status"], "failed")
            prep_ed = job_prep["error_details"][0]
            self.assertEqual(prep_ed["stage"], "prepare")
            self.assertIn("DELETE FROM", prep_ed["sql"])
            self.assertIn("non_existent_col_xyz", prep_ed["sql"])

            # 4) 验证诊断脱敏器严防密码与私有路径泄露
            from dataog_plugins.data_migrator.diagnostics import sanitize_diagnostic_text

            scrubbed = sanitize_diagnostic_text(
                "connect failed postgres://admin:TopSecret88@10.0.0.1/db password=MyPwd123 /Users/u/.dataog_vault/x.db",
                secrets=("TopSecret88", "MyPwd123"),
            )
            self.assertNotIn("TopSecret88", scrubbed)
            self.assertNotIn("MyPwd123", scrubbed)
            self.assertNotIn(".dataog_vault", scrubbed)

            # 5) 验证目标目录接口 /target/catalog 突破 500 上限并返回 truncated 标记与精确总匹配数
            fake_big_tree = {
                "schemas": [{"schema_name": "ods"}],
                "tables": [{"schema_name": "ods", "table_name": f"tgt_t_{i:04d}", "object_type": "TABLE"} for i in range(1200)],
            }
            orig_get_tree = ctx.metadata_hub.get_catalog_tree
            ctx.metadata_hub.get_catalog_tree = lambda cid, **kw: fake_big_tree if cid == "conn_diag_tgt" else orig_get_tree(cid, **kw)  # type: ignore[method-assign]
            try:
                r_500 = client.get("/api/modules/data_migrator/target/catalog?connection_id=conn_diag_tgt&limit=500").json()
                self.assertTrue(r_500["ok"])
                self.assertEqual(len(r_500["tables"]), 500)
                self.assertEqual(r_500["total_matched"], 1200)
                self.assertTrue(r_500["truncated"])

                r_q = client.get("/api/modules/data_migrator/target/catalog?connection_id=conn_diag_tgt&schema_name=ods&query=tgt_t_1199&limit=500").json()
                self.assertEqual(r_q["total_matched"], 1)
                self.assertFalse(r_q["truncated"])
                self.assertEqual(r_q["tables"][0]["table_name"], "tgt_t_1199")

                r_all = client.get("/api/modules/data_migrator/target/catalog?connection_id=conn_diag_tgt&limit=2000").json()
                self.assertEqual(len(r_all["tables"]), 1200)
                self.assertFalse(r_all["truncated"])
            finally:
                ctx.metadata_hub.get_catalog_tree = orig_get_tree  # type: ignore[method-assign]

    def test_33_python311_syntax_compatibility(self) -> None:
        """守卫插件全部后端源码 100% 兼容 Windows DataOG.exe 内嵌的 Python 3.11 语法（严禁 PEP 701 f-string 反斜杠等 3.12+ 专属语法）."""
        import ast
        import io
        import tokenize
        from pathlib import Path

        fstr_start = getattr(tokenize, "FSTRING_START", None)
        fstr_end = getattr(tokenize, "FSTRING_END", None)
        root_path = Path(_ROOT)
        backend_dir = root_path / "backend"
        violations: list[str] = []

        for py_file in sorted(backend_dir.rglob("*.py")):
            src = py_file.read_text(encoding="utf-8")
            rel = py_file.relative_to(root_path)
            try:
                ast.parse(src, filename=str(rel), feature_version=(3, 11))
            except SyntaxError as exc:
                violations.append(f"{rel}:{exc.lineno}: AST(3.11) {exc.msg}")
                continue

            if fstr_start is None or fstr_end is None:
                continue

            fstack: list[list[object]] = []
            for tok in tokenize.generate_tokens(io.StringIO(src).readline):
                tt = tok.type
                ts = tok.string
                if tt == fstr_start:
                    q = ts.lstrip("rRbBuUfF")
                    is_triple = len(q) == 3
                    qchar = q[0]
                    if fstack:
                        outer_q, outer_triple, _ = fstack[-1]
                        if not outer_triple and not is_triple and qchar == outer_q:
                            violations.append(f"{rel}:{tok.start[0]}: nested f-string reuses outer quote {qchar!r}")
                    fstack.append([qchar, is_triple, 0])
                elif tt == fstr_end:
                    if fstack:
                        fstack.pop()
                elif fstack:
                    qchar, is_triple, depth = fstack[-1]
                    if tt == tokenize.OP and ts == "{":
                        fstack[-1][2] = int(depth) + 1
                    elif tt == tokenize.OP and ts == "}":
                        fstack[-1][2] = max(0, int(depth) - 1)
                    elif int(depth) > 0:
                        if "\\" in ts:
                            violations.append(f"{rel}:{tok.start[0]}: backslash inside f-string expression ({ts!r})")
                        if tt == tokenize.STRING:
                            sq = ts.lstrip("rRbBuUfF")
                            if sq and sq[0] == qchar and not is_triple:
                                violations.append(f"{rel}:{tok.start[0]}: same quote {qchar!r} inside f-string expression")
                        if tt == tokenize.COMMENT:
                            violations.append(f"{rel}:{tok.start[0]}: comment inside f-string expression")
                        if tt in (tokenize.NL, tokenize.NEWLINE) and not is_triple:
                            violations.append(f"{rel}:{tok.start[0]}: newline inside single-quoted f-string expression")

        self.assertEqual(violations, [], "发现不兼容 Python 3.11 的语法：\n" + "\n".join(violations))

    def test_34_inceptor_diagnostics_partition_pruning_and_reconcile(self) -> None:
        """验证星环 Inceptor 分区 WHERE 精确剪枝、范围分区误判拦截、Sidecar 失败 SQL/阶段精确归因与无 cursor 轧差兼容."""
        import types
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmpdir:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmpdir)
            ctx = app.state.platform_ctx

            from dataog_plugins.data_migrator.diagnostics import build_error_detail_from_text, classify_error_hint
            from dataog_plugins.data_migrator.planner import plan_table_shards
            from dataog_plugins.data_migrator.reconciler import reconcile_table_pair
            from dataog_plugins.data_migrator.service import DataMigratorService, _is_sidecar_prestream_fallback_error

            ctx.connection_hub._profiles["inc_p34"] = types.SimpleNamespace(
                connection_id="inc_p34",
                name="Inceptor-Prod",
                db_type="INCEPTOR",
                driver_track="NATIVE",
                host="10.0.0.31",
                port=10000,
                dbname="dw_inc",
                default_schema="dw_inc",
                user="etl",
                password="secret",
            )
            mode_ref = ["single_value"]

            class _FakeInceptorConn:
                def execute_query(self, sql: str, max_rows: int = 5000):
                    _ = max_rows
                    u = sql.upper()
                    if "SHOW PARTITIONS" in u:
                        if mode_ref[0] == "single_value":
                            return [
                                ["dw_snsh_dt='2026-05-31'"],
                                ["dw_snsh_dt=2026-06-30"],
                                ["dw_snsh_dt=2026-07-31"],
                                ["dw_snsh_dt=2026-08-31"],
                                ["dw_snsh_dt=__HIVE_DEFAULT_PARTITION__"],
                            ]
                        if mode_ref[0] == "range_part":
                            return [
                                ["p_202606 = 2026-07-01"],
                                ["p_202607 = 2026-08-01"],
                                ["p_202608 = 2026-09-01"],
                            ]
                        if mode_ref[0] == "url_encoded":
                            return [
                                ["ts=2026-07-30%2000%3A00%3A00"],
                                ["ts=2026-07-31%2000%3A00%3A00"],
                            ]
                        return []
                    if "DESCRIBE FORMATTED" in u:
                        return [["", "numRows", "300000"]]
                    if "COUNT(*)" in u:
                        return [[120, "8800.50", 0]]
                    return []

            @contextlib.contextmanager
            def _fake_ro(cid: str, timeout_sec: int = 12):
                _ = (cid, timeout_sec)
                yield _FakeInceptorConn()

            orig_ro = ctx.connection_hub.readonly_session
            ctx.connection_hub.readonly_session = _fake_ro  # type: ignore[method-assign]
            hw = {"engine": "rust_sidecar", "tier": 2, "highway": "Tier 2 · Rust Inceptor 流式直通"}
            try:
                # 1) 用户带 WHERE dw_snsh_dt = '2026-07-31' 时精确剪枝为 1 片，不再把全表无关分区与 __HIVE_DEFAULT_PARTITION__ 拉进来！
                p_eq = plan_table_shards(
                    ctx,
                    src_conn_id="inc_p34",
                    schema_name="dw_inc",
                    table_name="t_snsh",
                    columns=[{"column_name": "acct_id", "data_type": "STRING"}, {"column_name": "dw_snsh_dt", "data_type": "STRING"}],
                    highway=hw,
                    perf_cfg={"reader_concurrency": 4, "writer_concurrency": 8},
                    base_where="dw_snsh_dt = '2026-07-31'",
                )
                self.assertEqual(p_eq["strategy_used"], "partition")
                self.assertEqual(len(p_eq["shards"]), 1)
                self.assertEqual(p_eq["shards"][0]["predicate_sql"], "dw_snsh_dt = '2026-07-31'")

                # 2) BETWEEN ... AND ... AND 其它条件 正确只剪出范围内 2 个分区（不误吞第二个 AND，并自动排除默认分区）
                p_bt = plan_table_shards(
                    ctx,
                    src_conn_id="inc_p34",
                    schema_name="dw_inc",
                    table_name="t_snsh",
                    columns=[{"column_name": "acct_id", "data_type": "STRING"}, {"column_name": "dw_snsh_dt", "data_type": "STRING"}],
                    highway=hw,
                    perf_cfg={"reader_concurrency": 4, "writer_concurrency": 8},
                    base_where="dw_snsh_dt BETWEEN '2026-06-01' AND '2026-07-31' AND status = '1'",
                )
                self.assertEqual(p_bt["strategy_used"], "partition")
                self.assertEqual(len(p_bt["shards"]), 2)
                joined_bt = " | ".join(s["predicate_sql"] for s in p_bt["shards"])
                self.assertIn("2026-06-30", joined_bt)
                self.assertIn("2026-07-31", joined_bt)
                self.assertNotIn("2026-05-31", joined_bt)
                self.assertNotIn("__HIVE_DEFAULT_PARTITION__", joined_bt)

                # 3) 剥离外层单引号（dw_snsh_dt='2026-05-31' 不应生成 '\''2026-05-31'\''）
                p_all = plan_table_shards(
                    ctx,
                    src_conn_id="inc_p34",
                    schema_name="dw_inc",
                    table_name="t_snsh",
                    columns=[{"column_name": "acct_id", "data_type": "STRING"}],
                    highway=hw,
                    perf_cfg={"reader_concurrency": 4, "writer_concurrency": 8},
                )
                self.assertIn("`dw_snsh_dt` = '2026-05-31'", p_all["shards"][0]["predicate_sql"])
                self.assertNotIn("\\'", p_all["shards"][0]["predicate_sql"])

                # 4) Inceptor 范围分区名 `p_202606 = 2026-07-01`（每行键名不同）必须拒绝，严禁生成 WHERE `p_202606` = ...
                mode_ref[0] = "range_part"
                p_rng = plan_table_shards(
                    ctx,
                    src_conn_id="inc_p34",
                    schema_name="dw_inc",
                    table_name="t_range",
                    columns=[{"column_name": "acct_id", "data_type": "STRING"}],
                    highway=hw,
                    perf_cfg={"reader_concurrency": 4, "writer_concurrency": 8},
                )
                self.assertEqual(p_rng["strategy_used"], "single_stream_fanout")
                self.assertNotIn("p_202606", p_rng["shards"][0]["predicate_sql"])

                # 5) URL 编码分区值解码
                mode_ref[0] = "url_encoded"
                p_url = plan_table_shards(
                    ctx,
                    src_conn_id="inc_p34",
                    schema_name="dw_inc",
                    table_name="t_ts",
                    columns=[{"column_name": "acct_id", "data_type": "STRING"}],
                    highway=hw,
                    perf_cfg={"reader_concurrency": 4, "writer_concurrency": 8},
                )
                self.assertIn("2026-07-31 00:00:00", p_url["shards"][1]["predicate_sql"])

                # 6) 轧差核对 reconciler 兼容无 .cursor() 的 InceptorThriftClient
                rec = reconcile_table_pair(
                    ctx,
                    src_conn_id="inc_p34",
                    src_schema="dw_inc",
                    src_table="t_snsh",
                    tgt_conn_id="inc_p34",
                    tgt_schema="dw_inc",
                    tgt_table="t_snsh",
                    sum_columns=[{"source_column": "amt", "target_column": "amt"}],
                    src_where="dw_snsh_dt = '2026-07-31'",
                )
                self.assertTrue(rec["matched"])
                self.assertEqual(rec["source_rows"], 120)
                self.assertEqual(rec["target_rows"], 120)
            finally:
                ctx.connection_hub.readonly_session = orig_ro  # type: ignore[method-assign]

            # 7) 诊断分类与非降级守卫：Inceptor 42000 / Permission denied / SemanticException 绝不误判为握手不兼容
            self.assertFalse(
                _is_sidecar_prestream_fallback_error(
                    "星环 Inceptor 执行异常 [SQLSTATE=42000, Code=40000]: FAILED: HiveAccessControlException Permission denied: user [etl] does not have [SELECT] privilege"
                )
            )
            self.assertFalse(
                _is_sidecar_prestream_fallback_error(
                    "星环 Inceptor 执行异常 [SQLSTATE=42000, Code=10004]: FAILED: SemanticException Invalid column"
                )
            )
            ed_perm = build_error_detail_from_text(
                "星环 Inceptor 执行异常 [SQLSTATE=42000, Code=40000]: FAILED: HiveAccessControlException Permission denied: user [etl] does not have [SELECT] privilege",
                stage="extract",
                sql="SELECT `id` FROM `dw_inc`.`t_snsh` WHERE `dw_snsh_dt` = '2026-07-31'",
            )
            self.assertEqual(ed_perm["sqlstate"], "42000")
            self.assertEqual(ed_perm["category"], "数据库权限不足")
            self.assertEqual(ed_perm["stage"], "extract")
            self.assertIn("2026-07-31", ed_perm["sql"])

            cat42, hint42 = classify_error_hint("星环 Inceptor 执行异常 [SQLSTATE=42000]", sqlstate="42000")
            self.assertIn("42000", cat42)
            self.assertIn("并发", hint42)

            # 8) 验证 Sidecar 失败分片精确回传真实失败 SQL（不再误挂 done_sql_proofs[-1] 也不产生重复错误卡）
            from dataog_plugins.data_migrator.guard import update_connection_guard

            svc = DataMigratorService(ctx)
            update_connection_guard(ctx, "conn_demo_sqlite", env_tier="DEV", write_locked=False)
            fake_sidecar_status = {
                "available": True,
                "binary_found": True,
                "enabled": True,
                "version": "data-migrator-worker 1.3.1",
            }

            def _fake_ipc_job(_bin, envelope, *, on_event=None, cancel_check=None):
                _ = cancel_check
                sh0 = envelope["shards"][0]
                if on_event:
                    on_event(
                        {
                            "event": "shard_update",
                            "shard_id": sh0["shard_id"],
                            "shard_idx": sh0["shard_idx"],
                            "label": sh0["label"],
                            "status": "failed",
                            "rows_done": 0,
                            "bytes_done": 0,
                            "elapsed_ms": 42,
                            "stage": "write",
                            "sql": "INSERT INTO `dw_tgt`.`t_out` (`cust_id`) VALUES (...)",
                            "error_msg": "星环 Inceptor 执行异常 [SQLSTATE=42000, Code=10294]: Only transactional table supports INSERT VALUES",
                        }
                    )
                return {
                    "event": "done",
                    "ok": False,
                    "rows_done": 0,
                    "bytes_done": 0,
                    "rows_read": 10,
                    "bytes_read": 256,
                    "done_shards": 0,
                    "failed_shards": 1,
                    "sql_proofs": ["SELECT `cust_id` FROM `dw_src`.`t_in` WHERE `dw_snsh_dt` = '2026-07-31'"],
                    "errors": [
                        f"{sh0['label']}: 星环 Inceptor 执行异常 [SQLSTATE=42000, Code=10294]: Only transactional table supports INSERT VALUES"
                    ],
                    "error_details": [
                        {
                            "shard_id": sh0["shard_id"],
                            "shard_idx": sh0["shard_idx"],
                            "label": sh0["label"],
                            "stage": "write",
                            "sql": "INSERT INTO `dw_tgt`.`t_out` (`cust_id`) VALUES (...)",
                            "message": "星环 Inceptor 执行异常 [SQLSTATE=42000, Code=10294]: Only transactional table supports INSERT VALUES",
                            "rows_done": 0,
                            "elapsed_ms": 42,
                        }
                    ],
                    "archive_shards": [],
                    "elapsed_ms": 42,
                }

            with mock.patch("dataog_plugins.data_migrator.service.probe_sidecar_status", return_value=fake_sidecar_status), \
                 mock.patch("dataog_plugins.data_migrator.service.resolve_active_sidecar_binary", return_value="/fake/worker"), \
                 mock.patch("dataog_plugins.data_migrator.service.run_sidecar_ipc_job", side_effect=_fake_ipc_job):
                res_j = svc.start_job(
                    {
                        "job_mode": "db2db",
                        "src_conn_id": "conn_demo_sqlite",
                        "tgt_conn_id": "conn_demo_sqlite",
                        "write_mode": "append",
                        "perf_preset": "balanced",
                        "run_sync": True,
                        "tables": [
                            {
                                "src_schema": "main",
                                "src_table": "dim_customer",
                                "tgt_schema": "main",
                                "tgt_table": "dim_customer_inceptor_err_check",
                                "column_mappings": [
                                    {"source_column": "cust_id", "target_column": "cust_id", "keep": True, "mask_rule": "hash_salt"}
                                ],
                            }
                        ],
                    }
                )
            job_detail = res_j["job"]
            err_list = job_detail.get("error_details") or []
            self.assertEqual(len(err_list), 1, f"不应因 done_errors 产生重复错误卡: {err_list}")
            self.assertEqual(err_list[0]["stage"], "write")
            self.assertIn("INSERT INTO `dw_tgt`.`t_out`", err_list[0]["sql"])
            self.assertNotIn("2026-07-31", err_list[0]["sql"])
            self.assertIn("Only transactional table supports INSERT VALUES", err_list[0]["message"])

    def test_35_inceptor_partitioned_target_write_and_metadata(self) -> None:
        """验证星环 Inceptor 分区表元数据传递、无 VALUES 通用 SELECT...system.dual 分区写入、Tier0 下推、无 cursor 兼容与预检护栏."""
        import types
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            ctx = app.state.platform_ctx
            from dataog_plugins.data_migrator.compare_bridge import parse_inceptor_partition_info
            from dataog_plugins.data_migrator.diagnostics import classify_error_hint
            from dataog_plugins.data_migrator.engines.inceptor import (
                InceptorAdapter,
                parse_exact_partition_equality_where,
            )
            from dataog_plugins.data_migrator.service import DataMigratorService

            # 1) parse_inceptor_partition_info: 单值分区 / 多键带括号类型 / 范围分区 / 非分区
            pks1, mode1 = parse_inceptor_partition_info(
                "CREATE TABLE `ods`.`t_acct` (`id` int, `name` string) PARTITIONED BY (`dw_snsh_dt` date) STORED AS ORC"
            )
            self.assertEqual(pks1, ["dw_snsh_dt"])
            self.assertEqual(mode1, "single_value")

            pks2, mode2 = parse_inceptor_partition_info(
                "CREATE TABLE t (id int) PARTITIONED BY (`dw_snsh_dt` date, `branch_cd` varchar(16), `bucket_no` decimal(10,0))"
            )
            self.assertEqual(pks2, ["dw_snsh_dt", "branch_cd", "bucket_no"])
            self.assertEqual(mode2, "single_value")

            pks3, mode3 = parse_inceptor_partition_info(
                "CREATE TABLE t (id int, dw_snsh_dt date) PARTITIONED BY RANGE (`dw_snsh_dt` date) (PARTITION p1 VALUES LESS THAN ('2026-04-01'))",
                existing_part_keys=["dw_snsh_dt"],
            )
            self.assertEqual(mode3, "range")
            self.assertEqual(pks3, ["dw_snsh_dt"])

            pks4, mode4 = parse_inceptor_partition_info("CREATE TABLE t (id int) STORED AS ORC")
            self.assertEqual((pks4, mode4), ([], "none"))

            # 2) InceptorAdapter.write_batch（无 cursor() 的模拟 InceptorThriftClient）：静态分组 + 缺列补 CAST(NULL) + 日期规范化 + NULL 走动态分区
            class _FakeInceptorConn:
                def __init__(self, *, reject_dual: bool = False, reject_delete: bool = False) -> None:
                    self.sqls: List[str] = []
                    self.reject_dual = reject_dual
                    self.reject_delete = reject_delete

                def execute_statement(self, sql: str) -> None:
                    self.sqls.append(sql)
                    if self.reject_dual and "system.dual" in sql.lower():
                        raise RuntimeError("SemanticException [Error 10001]: Table not found system.dual")
                    if self.reject_delete and sql.upper().startswith("DELETE FROM"):
                        raise RuntimeError("SemanticException [Error 10294]: Non-transactional table does not support DELETE")

                def execute_query(self, sql: str, max_rows: int = 100) -> List[List[Any]]:
                    _ = max_rows
                    self.sqls.append(sql)
                    if sql.upper().startswith("SELECT COUNT(*)"):
                        return [[4]]
                    return []

            adapter = InceptorAdapter()
            self.assertEqual(adapter.max_writer_concurrency, 12)
            fake_prof = types.SimpleNamespace(db_type="INCEPTOR")
            tgt_table_cols = [
                {"column_name": "id", "data_type": "INT"},
                {"column_name": "extra_amt", "data_type": "DECIMAL(18,2)"},
                {"column_name": "name", "data_type": "VARCHAR(64)"},
                {"column_name": "dw_snsh_dt", "data_type": "DATE"},
            ]
            c1 = _FakeInceptorConn()
            written = adapter.write_batch(
                c1,
                "ods",
                "t_acct",
                ["id", "name", "dw_snsh_dt"],
                [
                    [1, "Alice", "2026-03-24 00:00:00"],
                    [2, "Bob", "2026-03-24"],
                    [3, "Carol", "2026-03-25"],
                    [4, "Dave", None],
                ],
                profile=fake_prof,
                target_partition_keys=["dw_snsh_dt"],
                target_table_columns=tgt_table_cols,
            )
            self.assertEqual(written, 4)
            s24 = [s for s in c1.sqls if "PARTITION (`dw_snsh_dt` = '2026-03-24')" in s]
            self.assertEqual(len(s24), 1, f"应将同分区行合并为 1 条批量语句: {c1.sqls}")
            self.assertIn("INSERT INTO TABLE `ods`.`t_acct` PARTITION (`dw_snsh_dt` = '2026-03-24')", s24[0])
            self.assertIn("CAST(1 AS INT) AS `c0`, CAST(NULL AS DECIMAL(18,2)) AS `c1`, 'Alice' AS `c2` FROM system.dual", s24[0])
            self.assertIn("UNION ALL", s24[0])
            self.assertNotIn("VALUES", s24[0])

            s25 = [s for s in c1.sqls if "PARTITION (`dw_snsh_dt` = '2026-03-25')" in s]
            self.assertEqual(len(s25), 1)
            self.assertIn("CAST(3 AS INT) AS `c0`, CAST(NULL AS DECIMAL(18,2)) AS `c1`, 'Carol' AS `c2` FROM system.dual", s25[0])

            self.assertIn("SET hive.exec.dynamic.partition=true", c1.sqls)
            self.assertIn("SET hive.exec.dynamic.partition.mode=nonstrict", c1.sqls)
            sdyn = [s for s in c1.sqls if "PARTITION (`dw_snsh_dt`)" in s]
            self.assertEqual(len(sdyn), 1)
            self.assertIn("CAST(NULL AS DATE) AS `c3`", sdyn[0])

            # 缺分区键映射必须立即报清晰中文错
            with self.assertRaises(ValueError) as cm_miss:
                adapter.write_batch(
                    c1,
                    "ods",
                    "t_acct",
                    ["id", "name"],
                    [[1, "Alice"]],
                    profile=fake_prof,
                    target_partition_keys=["dw_snsh_dt"],
                    target_table_columns=tgt_table_cols,
                )
            self.assertIn("dw_snsh_dt", str(cm_miss.exception))

            # system.dual 不存在时（如纯 Apache Hive 误配为 INCEPTOR）自动无损回退为无 FROM SELECT
            c_hive = _FakeInceptorConn(reject_dual=True)
            n_fb = adapter.write_batch(
                c_hive,
                "ods",
                "t_acct",
                ["id", "name", "dw_snsh_dt"],
                [[1, "Alice", "2026-03-24"]],
                profile=fake_prof,
                target_partition_keys=["dw_snsh_dt"],
                target_table_columns=tgt_table_cols,
            )
            self.assertEqual(n_fb, 1)
            self.assertTrue(any("FROM system.dual" not in s and "PARTITION (`dw_snsh_dt` = '2026-03-24')" in s for s in c_hive.sqls))

            # 3) prepare_target_table（无 cursor）在非事务表 DELETE 失败时，仅对精确分区等值条件安全回退 DROP PARTITION
            self.assertEqual(
                parse_exact_partition_equality_where("`dw_snsh_dt` = '2026-03-24'", ["dw_snsh_dt"]),
                [("dw_snsh_dt", "'2026-03-24'")],
            )
            self.assertIsNone(
                parse_exact_partition_equality_where("dw_snsh_dt = '2026-03-24' AND id = 1", ["dw_snsh_dt"])
            )
            c_del = _FakeInceptorConn(reject_delete=True)
            prep_proofs = adapter.prepare_target_table(
                c_del,
                schema_name="ods",
                table_name="t_acct",
                create_ddl="",
                write_mode="delete_insert",
                delete_where_sql="`dw_snsh_dt` = '2026-03-24'",
                auto_create=False,
                is_resume=False,
                target_partition_keys=["dw_snsh_dt"],
            )
            self.assertTrue(
                any("ALTER TABLE `ods`.`t_acct` DROP IF EXISTS PARTITION (`dw_snsh_dt` = '2026-03-24')" in s for s in prep_proofs)
            )
            # 非纯分区条件绝不误删整分区
            with self.assertRaises(RuntimeError):
                adapter.prepare_target_table(
                    _FakeInceptorConn(reject_delete=True),
                    schema_name="ods",
                    table_name="t_acct",
                    create_ddl="",
                    write_mode="delete_insert",
                    delete_where_sql="dw_snsh_dt = '2026-03-24' AND id = 1",
                    auto_create=False,
                    is_resume=False,
                    target_partition_keys=["dw_snsh_dt"],
                )

            # 4) Tier 0 同实例直传 execute_in_db_pushdown（无 cursor + 动态分区列尾对齐）
            c_push = _FakeInceptorConn()
            rc_push, push_sql = adapter.execute_in_db_pushdown(
                c_push,
                src_schema="stg",
                src_table="s_acct",
                tgt_schema="ods",
                tgt_table="t_acct",
                select_exprs=["`id`", "`name`", "`dw_snsh_dt`"],
                target_cols=["id", "name", "dw_snsh_dt"],
                predicate_sql="`dw_snsh_dt` = '2026-03-24'",
                target_partition_keys=["dw_snsh_dt"],
                target_table_columns=tgt_table_cols,
            )
            self.assertEqual(rc_push, 4)
            self.assertIn("INSERT INTO TABLE `ods`.`t_acct` PARTITION (`dw_snsh_dt`)", push_sql)
            self.assertIn("SELECT `id`, CAST(NULL AS DECIMAL(18,2)), `name`, `dw_snsh_dt` FROM `stg`.`s_acct`", push_sql)

            # 5) preflight 端到端透传 target_partition_keys / target_write_columns，并在漏映射分区键时触发缺失必填列护栏
            svc = DataMigratorService(ctx)
            mock_inc_prof = types.SimpleNamespace(
                connection_id="conn_mock_inceptor_tgt",
                name="Mock Inceptor Target",
                db_type="INCEPTOR",
                host="127.0.0.1",
                port=10000,
                dbname="ods",
                default_schema="ods",
                user="hive",
                password="",
                sslmode="prefer",
                auth_mode="NOSASL",
                sqlite_path="",
                extra_props={},
            )
            mock_tgt_meta = {
                "exists": True,
                "schema_name": "ods",
                "table_name": "t_acct",
                "columns": tgt_table_cols,
                "primary_keys": [],
                "unique_keys": [],
                "distribute_keys": [],
                "partition_keys": ["dw_snsh_dt"],
                "partition_mode": "single_value",
                "raw_ddl": "CREATE TABLE `ods`.`t_acct` (`id` int, `extra_amt` decimal(18,2), `name` varchar(64)) PARTITIONED BY (`dw_snsh_dt` date) STORED AS ORC",
            }
            orig_get_prof = ctx.connection_hub.get_profile
            orig_req_prof = ctx.connection_hub.require_profile

            def _mock_get_prof(cid: str):
                if cid == "conn_mock_inceptor_tgt":
                    return mock_inc_prof
                return orig_get_prof(cid)

            def _mock_req_prof(cid: str):
                if cid == "conn_mock_inceptor_tgt":
                    return mock_inc_prof
                return orig_req_prof(cid)

            with mock.patch.object(ctx.connection_hub, "get_profile", side_effect=_mock_get_prof), \
                 mock.patch.object(ctx.connection_hub, "require_profile", side_effect=_mock_req_prof), \
                 mock.patch("dataog_plugins.data_migrator.service.try_get_table_metadata", return_value=mock_tgt_meta):
                plan_ok = svc.preflight(
                    {
                        "job_mode": "db2db",
                        "src_conn_id": "conn_demo_sqlite",
                        "tgt_conn_id": "conn_mock_inceptor_tgt",
                        "write_mode": "append",
                        "tables": [
                            {
                                "src_schema": "main",
                                "src_table": "dim_customer",
                                "tgt_schema": "ods",
                                "tgt_table": "t_acct",
                                "column_mappings": [
                                    {"source_column": "cust_id", "target_column": "id", "keep": True},
                                    {"source_column": "cust_name", "target_column": "name", "keep": True},
                                ],
                                "derived_columns": [
                                    {"expr": "'2026-03-24'", "target_column": "dw_snsh_dt", "target_type": "DATE", "keep": True}
                                ],
                            }
                        ],
                    }
                )
                tp0 = plan_ok["tables"][0]
                self.assertEqual(tp0["target_partition_keys"], ["dw_snsh_dt"])
                self.assertEqual(tp0["target_partition_mode"], "single_value")
                self.assertEqual(len(tp0["target_write_columns"]), 4)
                self.assertEqual(tp0["missing_required_target_cols"], [])

                # 漏映射分区键时必须告警
                plan_miss = svc.preflight(
                    {
                        "job_mode": "db2db",
                        "src_conn_id": "conn_demo_sqlite",
                        "tgt_conn_id": "conn_mock_inceptor_tgt",
                        "write_mode": "append",
                        "tables": [
                            {
                                "src_schema": "main",
                                "src_table": "dim_customer",
                                "tgt_schema": "ods",
                                "tgt_table": "t_acct",
                                "column_mappings": [
                                    {"source_column": "cust_id", "target_column": "id", "keep": True},
                                ],
                            }
                        ],
                    }
                )
                miss_cols = plan_miss["tables"][0]["missing_required_target_cols"]
                self.assertEqual(len(miss_cols), 1)
                self.assertEqual(miss_cols[0]["column_name"], "dw_snsh_dt")
                self.assertTrue(miss_cols[0]["is_partition_key"])

                # recreate 模式重建新表时不得沿用旧表分区键
                plan_recreate = svc.preflight(
                    {
                        "job_mode": "db2db",
                        "src_conn_id": "conn_demo_sqlite",
                        "tgt_conn_id": "conn_mock_inceptor_tgt",
                        "write_mode": "recreate",
                        "tables": [
                            {
                                "src_schema": "main",
                                "src_table": "dim_customer",
                                "tgt_schema": "ods",
                                "tgt_table": "t_acct",
                                "column_mappings": [
                                    {"source_column": "cust_id", "target_column": "id", "keep": True},
                                ],
                            }
                        ],
                    }
                )
                self.assertEqual(plan_recreate["tables"][0]["target_partition_keys"], [])

            # 6) 诊断分类覆盖 10965 / 10797
            cat_10965, hint_10965 = classify_error_hint("星环 Inceptor 执行异常 [SQLSTATE=42000, Code=10965]", sqlstate="42000")
            self.assertIn("分区", cat_10965)
            self.assertIn("PARTITION", hint_10965)
            cat_10797, _ = classify_error_hint("星环 Inceptor 执行异常 [SQLSTATE=42000, Code=10797]: Only allow to single insert", sqlstate="42000")
            self.assertIn("事务", cat_10797)

    def test_36_inceptor_stargate_20014_and_comprehensive_insert_hardening(self) -> None:
        """全面验证星环 Inceptor/Stargate/Holodesk 数据写入 10 类障碍自愈：20014 自动预建/并发串行/无 ALTER 动态降级/CRUD 动态开关/宽表二分/锁重试/类型边角/DDL 净化/诊断."""
        import decimal
        import threading
        import types

        with tempfile.TemporaryDirectory() as tmp:
            dev_host.create_dev_app(_ROOT, data_dir=tmp)
            from dataog_plugins.data_migrator.compare_bridge import parse_inceptor_partition_info
            from dataog_plugins.data_migrator.diagnostics import classify_error_hint
            from dataog_plugins.data_migrator.engines.inceptor import (
                InceptorAdapter,
                InceptorTableWriteState,
                format_inceptor_partition_literal,
                format_inceptor_typed_expr,
                parse_exact_partition_equality_where,
            )
            from dataog_plugins.data_migrator.type_mapper import build_create_table_ddl, map_column_type

            adapter = InceptorAdapter()
            self.assertEqual(adapter.max_writer_concurrency, 12)
            fake_prof = types.SimpleNamespace(db_type="INCEPTOR")
            tcols = [
                {"column_name": "id", "data_type": "INT"},
                {"column_name": "amt", "data_type": "DECIMAL(18,8)"},
                {"column_name": "ts", "data_type": "TIMESTAMP"},
                {"column_name": "raw_bin", "data_type": "BINARY"},
                {"column_name": "note", "data_type": "STRING"},
                {"column_name": "dw_snsh_dt", "data_type": "DATE"},
            ]

            # 1) Stargate Code=20014 -> ADD IF NOT EXISTS PARTITION -> 重放成功；后续新分区自动预建零二次 20014
            class _StargateMockConn:
                def __init__(self, *, reject_if_not_exists: bool = False, deny_alter: bool = False, require_crud_dyn: bool = False) -> None:
                    self.sqls: List[str] = []
                    self.parts: set[str] = set()
                    self.flags: set[str] = set()
                    self.reject_if_not_exists = reject_if_not_exists
                    self.deny_alter = deny_alter
                    self.require_crud_dyn = require_crud_dyn
                    self.lock = threading.Lock()

                def execute_statement(self, sql: str) -> None:
                    with self.lock:
                        self.sqls.append(sql)
                        up = sql.upper()
                        if up.startswith("SET "):
                            self.flags.add(sql.strip().lower())
                            return
                        if "ADD IF NOT EXISTS PARTITION (" in sql:
                            if self.deny_alter:
                                raise RuntimeError("HiveAccessControlException: Permission denied for ALTER")
                            if self.reject_if_not_exists:
                                raise RuntimeError("ParseException: cannot recognize input near 'IF' 'NOT' 'EXISTS'")
                            spec = sql.split("ADD IF NOT EXISTS PARTITION (", 1)[1].split(")", 1)[0]
                            self.parts.add(spec)
                            return
                        if "ADD PARTITION (" in sql:
                            if self.deny_alter:
                                raise RuntimeError("HiveAccessControlException: Permission denied for ALTER")
                            spec = sql.split("ADD PARTITION (", 1)[1].split(")", 1)[0]
                            if spec in self.parts:
                                raise RuntimeError("AlreadyExistsException: Partition already exists")
                            self.parts.add(spec)
                            return
                        if "PARTITION (`dw_snsh_dt` = " in sql:
                            spec = sql.split("PARTITION (", 1)[1].split(")", 1)[0]
                            if spec not in self.parts:
                                raise RuntimeError(
                                    "星环 Inceptor 执行异常 [SQLSTATE=42000, Code=20014]: Stargate partition table doesn't support insert into a non-existence partiton"
                                )
                            return
                        if "PARTITION (`dw_snsh_dt`)" in sql:
                            if "set stargate.dynamic.partition.enabled=true" not in self.flags:
                                raise RuntimeError("Stargate dynamic partition disabled")
                            if self.require_crud_dyn and "set hive.crud.dynamic.partition=true" not in self.flags:
                                raise RuntimeError("SemanticException [Error 11335]: Please set hive.crud.dynamic.partition=true")
                            return

            c_sg = _StargateMockConn()
            st_sg = InceptorTableWriteState()
            n1 = adapter.write_batch(
                c_sg, "ods", "t_sg",
                ["id", "amt", "ts", "raw_bin", "note", "dw_snsh_dt"],
                [
                    [1, decimal.Decimal("0E-8"), "2026-03-24T12:34:56.123456+08:00", b"\xde\xad", "a\tb_${x}", "2026/3/24"],
                    [2, "1.25E-5", "2026-03-24", memoryview(b"\xbe\xef"), "ok", "20260324"],
                ],
                profile=fake_prof,
                target_partition_keys=["dw_snsh_dt"],
                target_table_columns=tcols,
                table_state=st_sg,
            )
            self.assertEqual(n1, 2)
            self.assertIn("SET hive.variable.substitute=false", c_sg.sqls)
            add24 = [s for s in c_sg.sqls if "ADD IF NOT EXISTS PARTITION (`dw_snsh_dt` = '2026-03-24')" in s]
            self.assertEqual(len(add24), 1)
            ins24 = [s for s in c_sg.sqls if s.startswith("INSERT INTO TABLE `ods`.`t_sg` PARTITION (`dw_snsh_dt` = '2026-03-24')")]
            self.assertEqual(len(ins24), 2)  # 第 1 次 20014，ADD 后第 2 次成功
            self.assertIn("CAST('0.00000000' AS DECIMAL(18,8))", ins24[0])
            self.assertIn("CAST('0.0000125' AS DECIMAL(18,8))", ins24[0])
            self.assertIn("CAST('2026-03-24 12:34:56.123456' AS TIMESTAMP)", ins24[0])
            self.assertIn("CAST('2026-03-24 00:00:00' AS TIMESTAMP)", ins24[0])
            self.assertIn("UNHEX('dead')", ins24[0])
            self.assertIn("UNHEX('beef')", ins24[0])
            self.assertIn("'a\\tb_${x}'", ins24[0])

            # 后续新分区 2026-03-25 应主动预建（零二次 20014）
            adapter.write_batch(
                c_sg, "ods", "t_sg",
                ["id", "dw_snsh_dt"],
                [[3, "2026-03-25"]],
                profile=fake_prof,
                target_partition_keys=["dw_snsh_dt"],
                target_table_columns=tcols,
                table_state=st_sg,
            )
            add25_idx = next(i for i, s in enumerate(c_sg.sqls) if "ADD IF NOT EXISTS PARTITION (`dw_snsh_dt` = '2026-03-25')" in s)
            ins25_idxs = [i for i, s in enumerate(c_sg.sqls) if s.startswith("INSERT INTO TABLE `ods`.`t_sg` PARTITION (`dw_snsh_dt` = '2026-03-25')")]
            self.assertEqual(len(ins25_idxs), 1)
            self.assertLess(add25_idx, ins25_idxs[0])

            # 2) 老版本不支持 ADD IF NOT EXISTS 语法时自动降级 ADD PARTITION
            c_old = _StargateMockConn(reject_if_not_exists=True)
            adapter.write_batch(
                c_old, "ods", "t_old", ["id", "dw_snsh_dt"], [[1, "2026-03-24"]],
                profile=fake_prof, target_partition_keys=["dw_snsh_dt"], target_table_columns=tcols,
            )
            self.assertTrue(any("ALTER TABLE `ods`.`t_old` ADD PARTITION (`dw_snsh_dt` = '2026-03-24')" in s for s in c_old.sqls))

            # 3) 多线程并发写入同一新分区时，共享 InceptorTableWriteState 保证仅执行一次 ADD PARTITION
            shared_st = InceptorTableWriteState()
            shared_parts: set[str] = set()
            shared_lock = threading.Lock()
            add_counter = [0]

            class _ConcurrentStargateConn:
                def execute_statement(self, sql: str) -> None:
                    with shared_lock:
                        if "ADD IF NOT EXISTS PARTITION (" in sql:
                            add_counter[0] += 1
                            spec = sql.split("ADD IF NOT EXISTS PARTITION (", 1)[1].split(")", 1)[0]
                            shared_parts.add(spec)
                            return
                        if "PARTITION (`dw_snsh_dt` = " in sql:
                            spec = sql.split("PARTITION (", 1)[1].split(")", 1)[0]
                            if spec not in shared_parts:
                                raise RuntimeError("Code=20014: Stargate partition table doesn't support insert into a non-existence partiton")

            errs: List[Exception] = []
            def _worker(rid: int) -> None:
                try:
                    adapter.write_batch(
                        _ConcurrentStargateConn(), "ods", "t_conc", ["id", "dw_snsh_dt"], [[rid, "2026-07-31"]],
                        profile=fake_prof, target_partition_keys=["dw_snsh_dt"], target_table_columns=tcols, table_state=shared_st,
                    )
                except Exception as exc:
                    errs.append(exc)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
            self.assertEqual(errs, [])
            self.assertEqual(add_counter[0], 1, "4 路并发写同一未建分区时仅应执行 1 次 ADD PARTITION")

            # 4) 无 ALTER 权限 + CRUD 动态分区开关 (11335) -> 无缝切换 Stargate 动态分区并锁定连接
            c_no_alt = _StargateMockConn(deny_alter=True, require_crud_dyn=True)
            st_no_alt = InceptorTableWriteState()
            adapter.write_batch(
                c_no_alt, "ods", "t_noalt", ["id", "dw_snsh_dt"], [[1, "2026-03-24"], [2, "2026-03-24"]],
                profile=fake_prof, target_partition_keys=["dw_snsh_dt"], target_table_columns=tcols, table_state=st_no_alt,
            )
            adapter.write_batch(
                c_no_alt, "ods", "t_noalt", ["id", "dw_snsh_dt"], [[3, "2026-03-25"]],
                profile=fake_prof, target_partition_keys=["dw_snsh_dt"], target_table_columns=tcols, table_state=st_no_alt,
            )
            self.assertIn("SET stargate.dynamic.partition.enabled=true", c_no_alt.sqls)
            self.assertIn("SET hive.exec.max.dynamic.partitions=100000", c_no_alt.sqls)
            self.assertIn("SET hive.crud.dynamic.partition=true", c_no_alt.sqls)
            self.assertEqual(sum(1 for s in c_no_alt.sqls if "ADD IF NOT EXISTS PARTITION" in s), 1)
            self.assertTrue(any("PARTITION (`dw_snsh_dt`)" in s and "CAST('2026-03-25' AS DATE)" in s for s in c_no_alt.sqls))

            # 5) 宽表 Janino/CodeGenerator 64KB 报错自动二分拆批 + 锁冲突重试 + transaction.type + bucketing 自愈
            class _ChaosConn:
                def __init__(self) -> None:
                    self.sqls: List[str] = []
                    self.flags: set[str] = set()
                    self.lock_once = False

                def execute_statement(self, sql: str) -> None:
                    self.sqls.append(sql)
                    if sql.upper().startswith("SET "):
                        self.flags.add(sql.strip().lower())
                        return
                    if "set transaction.type=inceptor" not in self.flags:
                        raise RuntimeError("HiveException [Error 20132]: please set transaction.type=inceptor")
                    if "set hive.enforce.bucketing=true" not in self.flags:
                        raise RuntimeError("SemanticException: hive.enforce.bucketing must be true for bucketed table")
                    if "UNION ALL" in sql:
                        raise RuntimeError("org.codehaus.janino.InternalCompilerException: Method code too large")
                    if not self.lock_once:
                        self.lock_once = True
                        raise RuntimeError("LockException: Unable to acquire lock on bulk_transaction")

            c_chaos = _ChaosConn()
            n_ch = adapter.write_batch(
                c_chaos, "ods", "t_chaos", ["id", "note"], [[1, "r1"], [2, "r2"]],
                profile=fake_prof, target_table_columns=[{"column_name": "id", "data_type": "INT"}, {"column_name": "note", "data_type": "STRING"}],
            )
            self.assertEqual(n_ch, 2)
            self.assertIn("SET transaction.type=inceptor", c_chaos.sqls)
            self.assertIn("SET hive.enforce.bucketing=true", c_chaos.sqls)

            # 6) 边角格式化 + DATE/CAST 精确分区 WHERE + prepare 外部表/非事务回退
            self.assertEqual(format_inceptor_typed_expr(float("nan"), "double", "DOUBLE"), "CAST(NULL AS DOUBLE)")
            self.assertEqual(format_inceptor_typed_expr("42.00", "int", "INT"), "CAST(42 AS INT)")
            self.assertEqual(format_inceptor_partition_literal(True, "boolean"), "true")
            self.assertEqual(
                parse_exact_partition_equality_where("dw_snsh_dt = DATE '2026-03-24'", ["dw_snsh_dt"]),
                [("dw_snsh_dt", "'2026-03-24'")],
            )
            self.assertEqual(
                parse_exact_partition_equality_where("dw_snsh_dt = CAST('2026-03-24' AS DATE)", ["dw_snsh_dt"]),
                [("dw_snsh_dt", "'2026-03-24'")],
            )

            class _PrepEdgeConn:
                def __init__(self, mode: str) -> None:
                    self.mode = mode
                    self.sqls: List[str] = []

                def execute_statement(self, sql: str) -> None:
                    self.sqls.append(sql)
                    if self.mode == "del_empty" and sql.startswith("DELETE FROM"):
                        raise RuntimeError("Non-transactional table does not support DELETE")
                    if self.mode == "ext_trunc" and sql.startswith("TRUNCATE TABLE"):
                        raise RuntimeError("SemanticException: Cannot truncate non-managed table `ods`.`t_ext`")

            p_del_empty = adapter.prepare_target_table(
                _PrepEdgeConn("del_empty"), schema_name="ods", table_name="t1", create_ddl="",
                write_mode="delete_insert", delete_where_sql="", auto_create=False, is_resume=False,
                allow_empty_delete=True,
            )
            self.assertIn("TRUNCATE TABLE `ods`.`t1`", p_del_empty)
            with self.assertRaises(RuntimeError):
                adapter.prepare_target_table(
                    _PrepEdgeConn("ext_trunc"), schema_name="ods", table_name="t_ext", create_ddl="",
                    write_mode="truncate", auto_create=False, is_resume=False,
                )

            # 7) type_mapper Inceptor DDL 修复 (BINARY / STRING / 禁 NOT NULL)
            self.assertEqual(map_column_type("BYTEA", "PGSQL", "INCEPTOR")["target_type"], "BINARY")
            self.assertEqual(map_column_type("JSONB", "PGSQL", "INCEPTOR")["target_type"], "STRING")
            inc_ddl = build_create_table_ddl(
                "ods", "t_new",
                [{"target_column": "id", "target_type": "BIGINT", "is_not_null": True, "keep": True}],
                "INCEPTOR",
            )
            self.assertNotIn("NOT NULL", inc_ddl)

            # 8) parse_inceptor_partition_info 结合 partition_clause 在无 raw_ddl 时仍准确区分 RANGE
            pks_r, mode_r = parse_inceptor_partition_info("", ["dw_snsh_dt"], partition_clause="PARTITION BY RANGE (dw_snsh_dt)")
            self.assertEqual((pks_r, mode_r), (["dw_snsh_dt"], "range"))

            # 9) diagnostics 全面分类覆盖 20014 / Range 越界 / 10044 / 20132 / 外部表 TRUNCATE / bulk_transaction 锁
            c20014, h20014 = classify_error_hint("Code=20014 Stargate partition table doesn't support insert into a non-existence partiton", sqlstate="42000")
            self.assertIn("20014", c20014)
            self.assertIn("ADD IF NOT EXISTS PARTITION", h20014)
            crng, _ = classify_error_hint("inserted partition key does not map to any partition")
            self.assertIn("范围分区", crng)
            c10044, _ = classify_error_hint("SemanticException [Error 10044]: TARGET_TABLE_COLUMN_MISMATCH")
            self.assertIn("10044", c10044)
            c20132, _ = classify_error_hint("Error 20132: you should set transaction.type before any DCL")
            self.assertIn("事务", c20132)
            cext, _ = classify_error_hint("Cannot truncate non-managed table ods.t_ext")
            self.assertIn("外部表", cext)
            clk, _ = classify_error_hint("LockException: Unable to acquire lock on bulk_transaction")
            self.assertIn("锁", clk)

    def test_37_inceptor_r2_hardening_cli_bundle_merge_set_diag_and_range_guard(self) -> None:
        """验证第二轮星环全链路加固：VARCHAR(>65535)->STRING、RANGE/LIST 解析与预检、CLI 清单元数据补齐、MERGE 禁更新分区键、集群预开 CRUD 动态开关、alter_denied/adaptive_max_rows 缓存、confwhitelist 透传与严格 WHERE."""
        import types
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            ctx = app.state.platform_ctx
            from dataog_plugins.data_migrator.compare_bridge import parse_inceptor_partition_info
            from dataog_plugins.data_migrator.diagnostics import classify_error_hint
            from dataog_plugins.data_migrator.engines.inceptor import (
                InceptorAdapter,
                InceptorTableWriteState,
                format_inceptor_partition_literal,
                format_inceptor_typed_expr,
                parse_exact_partition_equality_where,
            )
            from dataog_plugins.data_migrator.service import DataMigratorService
            from dataog_plugins.data_migrator.sidecar_bridge import export_plan_cli_bundle
            from dataog_plugins.data_migrator.type_mapper import map_column_type

            # 1) type_mapper: Inceptor VARCHAR/CHAR > 65535 -> STRING，<= 65535 保留
            self.assertEqual(map_column_type("VARCHAR(100000)", "PGSQL", "INCEPTOR")["target_type"], "STRING")
            self.assertEqual(map_column_type("CHAR(70000)", "PGSQL", "INCEPTOR")["target_type"], "STRING")
            self.assertEqual(map_column_type("VARCHAR(65535)", "PGSQL", "INCEPTOR")["target_type"], "VARCHAR(65535)")

            # 2) compare_bridge: 无预设 partition_keys 时可从 PARTITIONED BY RANGE/LIST (...) 中抽取键
            pks_rng, mode_rng = parse_inceptor_partition_info(
                "CREATE TABLE `ods`.`t_r` (`id` int, `dw_snsh_dt` date) PARTITIONED BY RANGE (`dw_snsh_dt`) (PARTITION p1 VALUES LESS THAN ('2026-04-01'))",
                [],
            )
            self.assertEqual((pks_rng, mode_rng), (["dw_snsh_dt"], "range"))
            pks_lst, mode_lst = parse_inceptor_partition_info(
                "CREATE TABLE `ods`.`t_l` (`id` int, `region_cd` string) PARTITIONED BY LIST (`region_cd`) (PARTITION p_sh VALUES IN ('SH'))",
                [],
            )
            self.assertEqual((pks_lst, mode_lst), (["region_cd"], "range"))

            # 3) service.preflight 对未映射的 RANGE 分区键也必须告警 + CLI 清单导出自动补齐 Inceptor 分区键与列序
            svc = DataMigratorService(ctx)
            mock_inc_prof = types.SimpleNamespace(
                connection_id="conn_mock_inceptor_r2",
                name="Mock Inceptor R2",
                db_type="INCEPTOR",
                host="127.0.0.1",
                port=10000,
                dbname="ods",
                default_schema="ods",
                user="hive",
                password="",
                sslmode="prefer",
                auth_mode="NOSASL",
                sqlite_path="",
                extra_props={},
            )
            mock_rng_meta = {
                "exists": True,
                "schema_name": "ods",
                "table_name": "t_rng",
                "columns": [
                    {"column_name": "id", "data_type": "int", "is_not_null": False, "column_default": None},
                    {"column_name": "dw_snsh_dt", "data_type": "date", "is_not_null": False, "column_default": None},
                ],
                "primary_keys": [],
                "unique_keys": [],
                "distribute_keys": [],
                "partition_keys": ["dw_snsh_dt"],
                "partition_mode": "range",
                "raw_ddl": "CREATE TABLE `ods`.`t_rng` (`id` int, `dw_snsh_dt` date) PARTITIONED BY RANGE (`dw_snsh_dt`) (PARTITION p1 VALUES LESS THAN ('2026-04-01'))",
            }
            mock_sv_meta = {
                "exists": True,
                "schema_name": "ods",
                "table_name": "t_sv",
                "columns": [
                    {"column_name": "id", "data_type": "int"},
                    {"column_name": "dw_snsh_dt", "data_type": "date"},
                ],
                "partition_keys": ["dw_snsh_dt"],
                "partition_mode": "single_value",
                "raw_ddl": "CREATE TABLE `ods`.`t_sv` (`id` int) PARTITIONED BY (`dw_snsh_dt` date)",
            }
            orig_get_prof = ctx.connection_hub.get_profile
            orig_req_prof = ctx.connection_hub.require_profile

            def _get_p(cid: str):
                return mock_inc_prof if cid == "conn_mock_inceptor_r2" else orig_get_prof(cid)

            def _req_p(cid: str):
                return mock_inc_prof if cid == "conn_mock_inceptor_r2" else orig_req_prof(cid)

            with mock.patch.object(ctx.connection_hub, "get_profile", side_effect=_get_p), \
                 mock.patch.object(ctx.connection_hub, "require_profile", side_effect=_req_p), \
                 mock.patch("dataog_plugins.data_migrator.service.try_get_table_metadata", return_value=mock_rng_meta), \
                 mock.patch("dataog_plugins.data_migrator.sidecar_bridge.try_get_table_metadata", return_value=mock_sv_meta):
                plan_rng = svc.preflight(
                    {
                        "job_mode": "db2db",
                        "src_conn_id": "conn_demo_sqlite",
                        "tgt_conn_id": "conn_mock_inceptor_r2",
                        "write_mode": "append",
                        "tables": [
                            {
                                "src_schema": "main",
                                "src_table": "dim_customer",
                                "tgt_schema": "ods",
                                "tgt_table": "t_rng",
                                "column_mappings": [
                                    {"source_column": "cust_id", "target_column": "id", "keep": True},
                                ],
                            }
                        ],
                    }
                )
                miss_rng = plan_rng["tables"][0]["missing_required_target_cols"]
                self.assertEqual(len(miss_rng), 1)
                self.assertEqual(miss_rng[0]["column_name"], "dw_snsh_dt")
                self.assertTrue(miss_rng[0]["is_partition_key"])

                cli_bundle = export_plan_cli_bundle(
                    ctx,
                    {
                        "plan_id": "plan_r2_cli",
                        "job_mode": "db2db",
                        "src_conn_id": "conn_demo_sqlite",
                        "tgt_conn_id": "conn_mock_inceptor_r2",
                        "write_mode": "append",
                        "tables": [
                            {
                                "src_schema": "main",
                                "src_table": "dim_customer",
                                "tgt_schema": "ods",
                                "tgt_table": "t_sv",
                                "column_mappings": [
                                    {"source_column": "cust_id", "target_column": "id", "keep": True},
                                ],
                            }
                        ],
                    },
                )
                cli_tbl0 = cli_bundle["manifest"]["tables"][0]
                self.assertEqual(cli_tbl0["target_partition_keys"], ["dw_snsh_dt"])
                self.assertEqual([c["column_name"] for c in cli_tbl0["target_table_columns"]], ["id", "dw_snsh_dt"])

            # 4) InceptorAdapter.merge_staging_to_target 排除分区键于 UPDATE SET + transaction.type 自愈
            adapter = InceptorAdapter()
            self.assertEqual(adapter.max_writer_concurrency, 12)
            fake_prof = types.SimpleNamespace(db_type="INCEPTOR")

            class _MergeConn:
                def __init__(self) -> None:
                    self.sqls: List[str] = []
                    self.flags: set[str] = set()

                def execute_statement(self, sql: str) -> None:
                    self.sqls.append(sql)
                    if sql.upper().startswith("SET "):
                        self.flags.add(sql.strip().lower())
                        return
                    if "set transaction.type=inceptor" not in self.flags:
                        raise RuntimeError("Error 20132: please set transaction.type=inceptor")

            c_m = _MergeConn()
            m_sql = adapter.merge_staging_to_target(
                c_m,
                schema_name="ods",
                staging_table="stg_t",
                target_table="tgt_t",
                target_cols=["id", "val", "dw_snsh_dt"],
                key_cols=["id"],
                target_partition_keys=["dw_snsh_dt"],
            )
            self.assertIn("UPDATE SET t.`val` = s.`val`", m_sql)
            self.assertNotIn("t.`dw_snsh_dt` =", m_sql)
            self.assertIn("INSERT (`id`, `val`, `dw_snsh_dt`)", m_sql)
            self.assertIn("SET transaction.type=inceptor", c_m.sqls)

            # 5) 集群预开 hive.crud.dynamic.partition=true (Code=11340) 静态写入切动态 + Range 表 20015 自愈
            tcols = [
                {"column_name": "id", "data_type": "INT"},
                {"column_name": "dw_snsh_dt", "data_type": "DATE"},
            ]

            class _ClusterCrudConn:
                def __init__(self) -> None:
                    self.sqls: List[str] = []
                    self.flags: set[str] = set()

                def execute_statement(self, sql: str) -> None:
                    self.sqls.append(sql)
                    if sql.upper().startswith("SET "):
                        self.flags.add(sql.strip().lower())
                        return
                    if "PARTITION (`dw_snsh_dt` = " in sql:
                        raise RuntimeError("SemanticException [Error 11340]: Cannot insert static partition when hive.crud.dynamic.partition=true")
                    if "PARTITION (`dw_snsh_dt`)" in sql and "set stargate.dynamic.partition.enabled=true" not in self.flags:
                        raise RuntimeError("Code=20015: stargate.dynamic.partition.enabled is false")

            st_cc = InceptorTableWriteState()
            c_cc = _ClusterCrudConn()
            self.assertEqual(
                adapter.write_batch(
                    c_cc, "ods", "t_cc", ["id", "dw_snsh_dt"], [[1, "2026-03-24"]],
                    profile=fake_prof, target_partition_keys=["dw_snsh_dt"], target_table_columns=tcols, table_state=st_cc,
                ),
                1,
            )
            self.assertTrue(st_cc.prefer_dynamic_partition)
            self.assertTrue(any("PARTITION (`dw_snsh_dt`)" in s and "`dw_snsh_dt` =" not in s for s in c_cc.sqls))

            class _Range20015Conn:
                def __init__(self) -> None:
                    self.sqls: List[str] = []
                    self.flags: set[str] = set()

                def execute_statement(self, sql: str) -> None:
                    self.sqls.append(sql)
                    if sql.upper().startswith("SET "):
                        self.flags.add(sql.strip().lower())
                        return
                    if "set stargate.dynamic.partition.enabled=true" not in self.flags:
                        raise RuntimeError("Code=20015: stargate.dynamic.partition.enabled is false")

            c_r15 = _Range20015Conn()
            self.assertEqual(
                adapter.write_batch(
                    c_r15, "ods", "t_r15", ["id", "dw_snsh_dt"], [[1, "2026-03-24"]],
                    profile=fake_prof, target_partition_keys=[], target_table_columns=tcols,
                ),
                1,
            )
            self.assertIn("SET stargate.dynamic.partition.enabled=true", c_r15.sqls)

            # 6) Janino 二分拆批后 adaptive_max_rows 持久收窄，后续批次不再盲打大 UNION ALL
            class _ShrinkConn:
                def __init__(self) -> None:
                    self.sqls: List[str] = []

                def execute_statement(self, sql: str) -> None:
                    self.sqls.append(sql)
                    if sql.count("UNION ALL") >= 2:
                        raise RuntimeError("org.codehaus.janino.InternalCompilerException: Method code too large")

            st_sh = InceptorTableWriteState()
            c_sh = _ShrinkConn()
            adapter.write_batch(
                c_sh, "ods", "t_sh", ["id", "dw_snsh_dt"],
                [[1, "2026-03-24"], [2, "2026-03-24"], [3, "2026-03-24"], [4, "2026-03-24"]],
                profile=fake_prof, target_table_columns=tcols, table_state=st_sh,
            )
            self.assertEqual(st_sh.effective_max_rows(200), 2)
            before_len = len(c_sh.sqls)
            adapter.write_batch(
                c_sh, "ods", "t_sh", ["id", "dw_snsh_dt"],
                [[5, "2026-03-24"], [6, "2026-03-24"], [7, "2026-03-24"], [8, "2026-03-24"]],
                profile=fake_prof, target_table_columns=tcols, table_state=st_sh,
            )
            second_batch_sqls = c_sh.sqls[before_len:]
            self.assertTrue(all(s.count("UNION ALL") <= 1 for s in second_batch_sqls))

            # 7) confwhitelist 拒绝 SET 时错误详情中透传失败 SET 摘要
            class _WhitelistConn:
                def execute_statement(self, sql: str) -> None:
                    if sql.upper().startswith("SET "):
                        raise RuntimeError("Cannot modify stargate.dynamic.partition.enabled at runtime (confwhitelist)")
                    if "ADD IF NOT EXISTS PARTITION" in sql or "ADD PARTITION" in sql:
                        raise RuntimeError("Permission denied: no ALTER privilege")
                    raise RuntimeError("Code=20014: Stargate partition table doesn't support insert into a non-existence partiton")

            with self.assertRaises(RuntimeError) as wl_ctx:
                adapter.write_batch(
                    _WhitelistConn(), "ods", "t_wl", ["id", "dw_snsh_dt"], [[1, "2026-03-24"]],
                    profile=fake_prof, target_partition_keys=["dw_snsh_dt"], target_table_columns=tcols,
                )
            self.assertIn("会话参数设置被拒", str(wl_ctx.exception))
            self.assertIn("confwhitelist", str(wl_ctx.exception))

            # 8) 严格 WHERE 解析（外层括号 / TO_DATE / 拒绝 !=、<=、OR）+ 数字/字符串分区值边界
            self.assertEqual(
                parse_exact_partition_equality_where("((`dw_snsh_dt` = TO_DATE('2026/3/24')))", ["dw_snsh_dt"]),
                [("dw_snsh_dt", "'2026-03-24'")],
            )
            self.assertIsNone(parse_exact_partition_equality_where("dw_snsh_dt != '2026-03-24'", ["dw_snsh_dt"]))
            self.assertIsNone(parse_exact_partition_equality_where("dw_snsh_dt <= '2026-03-24'", ["dw_snsh_dt"]))
            self.assertIsNone(parse_exact_partition_equality_where("dw_snsh_dt = '2026-03-24' OR dw_snsh_dt = '2026-03-25'", ["dw_snsh_dt"]))
            self.assertEqual(format_inceptor_partition_literal("  A ", "string"), "'  A '")
            self.assertEqual(format_inceptor_typed_expr("+.5", "decimal", "DECIMAL(10,2)"), "CAST('0.5' AS DECIMAL(10,2))")
            self.assertEqual(format_inceptor_typed_expr("-.5", "decimal", "DECIMAL(10,2)"), "CAST('-0.5' AS DECIMAL(10,2))")
            self.assertEqual(format_inceptor_typed_expr("123.", "decimal", "DECIMAL(10,2)"), "CAST('123' AS DECIMAL(10,2))")
            self.assertEqual(format_inceptor_typed_expr(".5e2", "decimal", "DECIMAL(10,2)"), "CAST('50' AS DECIMAL(10,2))")

            # 9) diagnostics 新增 11424 与 confwhitelist 诊断分类
            c11424, _ = classify_error_hint("SemanticException [Error 11424]: INVALID_OP_ON_RANGEPARTITION")
            self.assertIn("范围分区", c11424)
            cwl, hwl = classify_error_hint("Cannot modify stargate.dynamic.partition.enabled at runtime")
            self.assertIn("会话参数", cwl)
            self.assertIn("confwhitelist", hwl)

    def test_38_inceptor_vector_explode_disk_spill_and_async_drain_hardening(self) -> None:
        """全面验证星环 Inceptor 极速化改造与满内存硬盘中转：
        1) 极速模式预设 (4096MB + 盘中转) 与高级参数钳位、Sidecar SemVer 最高版本优先选取；
        2) Python Gear 1 向量化 LATERAL VIEW explode (特殊字符/空串/NULL/波浪号/@/二进制/中文/Stargate 20014 自愈保挡/Gear 2 回退/分页预热与 TBinaryColumn)；
        3) Python 内置管道 _PythonSpillArena 满内存自动溢出硬盘、异常零残留、零物理路径泄露与 _LiveJobState 5s 平滑窗口 + spill_mb 汇总；
        4) Rust Sidecar v1.4.0 真实 IPC：多分区向星环 Inceptor 温连接池复用 + Gear 1 向量化灌入 + 盘中转异步排空 + 跨分片写故障联动中止 (0 提交分片归 pending、不误标 done)。"""
        import collections
        import decimal
        import socket
        import sqlite3
        import struct
        import threading
        import time
        import types
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            ctx = app.state.platform_ctx
            import dataog_plugins.data_migrator.sidecar_bridge as sb_mod
            from dataog_plugins.data_migrator.engines.base import (
                CancelToken,
                _PythonSpillArena,
                run_decoupled_db2db_table,
            )
            from dataog_plugins.data_migrator.engines.sqlite_engine import SqliteAdapter
            from dataog_plugins.data_migrator.engines.inceptor import (
                InceptorAdapter,
                InceptorTableWriteState,
                _extract_rows_with_null_mask,
            )
            from dataog_plugins.data_migrator.engines.pg_dws import _format_pg_csv_cell
            from dataog_plugins.data_migrator.planner import (
                PERF_PRESETS,
                _default_turbo_memory_budget_mb,
                resolve_perf_config,
            )
            from dataog_plugins.data_migrator.service import _LiveJobState

            # 1) 极速模式动态物理内存配额 (45% 宿主机内存，[4096, 16384] MB) + 4 核云桌面不降级 12 路并发 + 32768 MB 手动上限
            self.assertEqual(_default_turbo_memory_budget_mb(8192), 4096)
            self.assertEqual(_default_turbo_memory_budget_mb(16384), 7168)
            self.assertEqual(_default_turbo_memory_budget_mb(32768), 14336)
            self.assertEqual(_default_turbo_memory_budget_mb(65536), 16384)
            self.assertGreaterEqual(PERF_PRESETS["turbo"]["memory_budget_mb"], 4096)
            self.assertLessEqual(PERF_PRESETS["turbo"]["memory_budget_mb"], 16384)
            self.assertEqual(PERF_PRESETS["turbo"]["reader_concurrency"], 12)
            self.assertEqual(PERF_PRESETS["turbo"]["writer_concurrency"], 16)
            self.assertTrue(PERF_PRESETS["turbo"]["disk_spill_enabled"])
            self.assertEqual(PERF_PRESETS["turbo"]["disk_spill_limit_gb"], 128)
            self.assertFalse(PERF_PRESETS["balanced"]["disk_spill_enabled"])
            self.assertFalse(PERF_PRESETS["gentle"]["disk_spill_enabled"])

            with mock.patch("os.cpu_count", return_value=4):
                cfg_vdi_turbo = resolve_perf_config("turbo")
            self.assertEqual(cfg_vdi_turbo["reader_concurrency"], 12)
            self.assertEqual(cfg_vdi_turbo["writer_concurrency"], 16)

            cfg_clamped = resolve_perf_config(
                "turbo",
                {"memory_budget_mb": 65536, "disk_spill_limit_gb": 999},
            )
            self.assertEqual(cfg_clamped["memory_budget_mb"], 32768)
            self.assertEqual(cfg_clamped["disk_spill_limit_gb"], 512)
            self.assertTrue(cfg_clamped["disk_spill_enabled"])

            cfg_bal_spill = resolve_perf_config(
                "balanced",
                {"disk_spill_enabled": True, "disk_spill_limit_gb": 16},
            )
            self.assertTrue(cfg_bal_spill["disk_spill_enabled"])
            self.assertEqual(cfg_bal_spill["disk_spill_limit_gb"], 16)

            # 2) Sidecar SemVer 自动优选（防止旧 @managed 二进制遮蔽新版编译产物）
            old_bin = os.path.join(tmp, "worker_old")
            new_bin = os.path.join(tmp, "worker_new")
            with open(old_bin, "wb") as fp:
                fp.write(b"old")
            with open(new_bin, "wb") as fp:
                fp.write(b"new")

            def _fake_probe(p: str):
                if p == old_bin:
                    return True, "data-migrator-worker 1.4.0", {}, ""
                return True, "data-migrator-worker 1.5.0", {"features": ["hybrid_ram_disk_spill"]}, ""

            with mock.patch.object(
                sb_mod,
                "_discover_sidecar_candidates",
                return_value=[("managed", old_bin, "托管旧版"), ("workspace_auto", new_bin, "内置新版")],
            ), mock.patch.object(sb_mod, "_probe_binary_executable", side_effect=_fake_probe):
                best, _ = sb_mod._select_best_sidecar_candidate(ctx.store)
                self.assertIsNotNone(best)
                self.assertEqual(best[1], new_bin)
                self.assertIn("1.5.0", best[3])

            # 3) Python InceptorAdapter Gear 1 向量化 LATERAL VIEW explode + 20014 保挡 + Gear 2 回退 + TBinaryColumn
            rowset_bin = {
                3: [
                    {8: {1: [b"\xde\xad\x00\xbe\xef", b"", b"\xff"], 2: bytes([0b00000100])}},
                ]
            }
            dec_bin = _extract_rows_with_null_mask(rowset_bin)
            self.assertEqual(dec_bin, [[b"\xde\xad\x00\xbe\xef"], [b""], [None]])
            self.assertEqual(_format_pg_csv_cell(b"\xde\xad\x00\xbe\xef"), "\\xdead00beef")
            self.assertEqual(_format_pg_csv_cell(b""), "")

            from dataog_plugins.data_migrator.engines.doris_starrocks import DorisStarRocksAdapter

            captured_doris_body: List[bytes] = []

            class _FakeHTTPResp:
                status = 200

                def read(self) -> bytes:
                    return b'{"Status":"Success"}'

            class _FakeHTTPConn:
                def __init__(self, *a, **kw) -> None:
                    _ = (a, kw)

                def request(self, _m: str, _p: str, body: bytes = b"", headers=None) -> None:
                    _ = headers
                    captured_doris_body.append(body)

                def getresponse(self) -> _FakeHTTPResp:
                    return _FakeHTTPResp()

                def close(self) -> None:
                    pass

            with mock.patch("http.client.HTTPConnection", _FakeHTTPConn):
                doris_adp = DorisStarRocksAdapter()
                n_doris = doris_adp._stream_load_http(
                    host="127.0.0.1",
                    http_port=8030,
                    user="root",
                    password="",
                    db="ods",
                    table="t_bin",
                    target_cols=["id", "raw_bin", "empty_bin", "nil_bin"],
                    rows=[[1, b"\xde\xad\x00\xbe\xef", b"", None]],
                )
            self.assertEqual(n_doris, 1)
            self.assertEqual(captured_doris_body[0], b"1\x1f\\xdead00beef\x1f\x1f\\N\n")

            adapter = InceptorAdapter()
            self.assertEqual(adapter.max_writer_concurrency, 12)
            fake_prof = types.SimpleNamespace(db_type="INCEPTOR")
            vec_tcols = [
                {"column_name": "id", "data_type": "INT"},
                {"column_name": "amt", "data_type": "DECIMAL(18,8)"},
                {"column_name": "flag", "data_type": "BOOLEAN"},
                {"column_name": "raw_bin", "data_type": "BINARY"},
                {"column_name": "note", "data_type": "STRING"},
                {"column_name": "p_tag", "data_type": "STRING"},
            ]

            class _VecStargateConn:
                def __init__(self, *, reject_lateral_view: bool = False) -> None:
                    self.sqls: List[str] = []
                    self.parts: set[str] = set()
                    self.reject_lateral_view = reject_lateral_view

                def execute_statement(self, sql: str) -> None:
                    self.sqls.append(sql)
                    if sql.upper().startswith("SET "):
                        return
                    if "ADD IF NOT EXISTS PARTITION (" in sql:
                        spec = sql.split("ADD IF NOT EXISTS PARTITION (", 1)[1].split(")", 1)[0]
                        self.parts.add(spec)
                        return
                    if self.reject_lateral_view and "LATERAL VIEW" in sql:
                        raise RuntimeError("ParseException: cannot recognize input near 'LATERAL' 'VIEW'")
                    if "PARTITION (`p_tag` = " in sql:
                        spec = sql.split("PARTITION (", 1)[1].split(")", 1)[0]
                        if spec not in self.parts:
                            raise RuntimeError("Code=20014: Stargate partition table doesn't support insert into a non-existence partiton")

            vec_rows = []
            for idx in range(1, 41):
                note_v = {
                    1: None,
                    2: "",
                    3: "~",
                    4: "@head",
                    5: "a,b;c'd\\e${var}\n\t",
                    6: '{"k":1,"arr":[10,20],"semi":"x;y"}',
                }.get(idx, f"星环向量化文本_{idx}")
                vec_rows.append(
                    [
                        idx,
                        decimal.Decimal("0E-8") if idx == 1 else "12.34000000",
                        (idx % 2 == 0),
                        b"\xde\xad\x00\xbe\xef",
                        note_v,
                        "tpl_${env}",
                    ]
                )

            c_vec = _VecStargateConn()
            st_vec = InceptorTableWriteState()
            sub_progress: List[int] = []
            written_vec = adapter.write_batch(
                c_vec,
                "ods",
                "t_vec_py",
                ["id", "amt", "flag", "raw_bin", "note", "p_tag"],
                vec_rows,
                profile=fake_prof,
                target_partition_keys=["p_tag"],
                target_table_columns=vec_tcols,
                table_state=st_vec,
                on_batch_progress=sub_progress.append,
            )
            self.assertEqual(written_vec, 40)
            self.assertEqual(sub_progress, [40])
            self.assertFalse(st_vec.vector_explode_disabled, "20014 分区自愈严禁误关 Gear 1 向量化")
            set_pos = next(i for i, s in enumerate(c_vec.sqls) if s == "SET hive.variable.substitute=false")
            vec_ins = [(i, s) for i, s in enumerate(c_vec.sqls) if "LATERAL VIEW explode(array(" in s]
            self.assertEqual(len(vec_ins), 2)  # 首次 20014 -> ADD PARTITION -> 二次单句向量化写入成功
            self.assertLess(set_pos, vec_ins[0][0])
            self.assertIn("@fg==", vec_ins[0][1])  # 字面量 '~' 受 Base64 保护
            self.assertIn("3q0Avu8=", vec_ins[0][1])  # b'\xde\xad\x00\xbe\xef' Base64
            self.assertIn('{"k":1,"arr":[10,20],"semi":"x;y"}', vec_ins[0][1])  # JSON 逗号/分号零 Base64 直通
            self.assertIn("CAST(`_c`[0] AS INT) AS `c0`", vec_ins[0][1])  # 非空整型列极简稀疏投影（零 CASE WHEN）

            # 超大向量批触发 Janino/语句超限时自动二分收窄向量限额且保持 Gear 1 开启（绝不退回 250 行 UNION ALL）
            class _VecTooLargeOnceConn:
                def __init__(self) -> None:
                    self.sqls: List[str] = []
                    self.first = True

                def execute_statement(self, sql: str) -> None:
                    self.sqls.append(sql)
                    if "LATERAL VIEW" in sql and self.first:
                        self.first = False
                        raise RuntimeError("org.codehaus.janino.InternalCompilerException: Constant pool has grown past JVM limit")

            c_vbig = _VecTooLargeOnceConn()
            st_vbig = InceptorTableWriteState()
            big_vec_rows = [[i, "1.25", True, b"", f"plain_{i}", "p1"] for i in range(1, 81)]
            self.assertEqual(
                adapter.write_batch(
                    c_vbig,
                    "ods",
                    "t_vec_bisect",
                    ["id", "amt", "flag", "raw_bin", "note", "p_tag"],
                    big_vec_rows,
                    profile=fake_prof,
                    target_table_columns=vec_tcols,
                    table_state=st_vbig,
                ),
                80,
            )
            self.assertFalse(st_vbig.vector_explode_disabled)
            self.assertLess(st_vbig.effective_vector_limits()[0], 30000)
            # 纯非空/无转义字符串列应生成零 CASE WHEN 的直取投影 `_c`[4] AS `c4`
            self.assertTrue(any("`_c`[4] AS `c4`" in s for s in c_vbig.sqls if "LATERAL VIEW" in s))

            # 方言不支持 LATERAL VIEW 时自动降级 Gear 2 UNION ALL
            c_fb = _VecStargateConn(reject_lateral_view=True)
            st_fb = InceptorTableWriteState()
            written_fb = adapter.write_batch(
                c_fb,
                "ods",
                "t_vec_fb",
                ["id", "amt", "flag", "raw_bin", "note", "p_tag"],
                vec_rows,
                profile=fake_prof,
                target_partition_keys=["p_tag"],
                target_table_columns=vec_tcols,
                table_state=st_fb,
            )
            self.assertEqual(written_fb, 40)
            self.assertTrue(st_fb.vector_explode_disabled)
            self.assertTrue(any("UNION ALL" in s for s in c_fb.sqls))

            # FetchResults 首包 2500 行快速预热 + 稳态 15000 行上限（即使传入 batch_size=50000）
            class _FakePaginatedThriftConn:
                T_STRUCT = 12
                T_I32 = 8
                T_I64 = 10

                def __init__(self) -> None:
                    self.requested_max_rows: List[int] = []
                    self._calls = 0

                def _execute_statement_raw(self, sql: str):
                    _ = sql
                    return b"\x00", True

                def _send_framed_rpc(self, method: str, payload: bytes) -> bytes:
                    self.assert_method = method
                    req_sz = struct.unpack(">q", payload[-9:-1])[0]
                    self.requested_max_rows.append(req_sz)
                    self._calls += 1
                    return b"resp"

                def _parse_thrift_message(self, resp: bytes):
                    _ = resp
                    if self._calls <= 2:
                        return {0: {1: {}, 3: {3: [{4: {1: [1, 2], 2: b"\x00"}}]}}}
                    return {0: {1: {}, 3: {}}}

                def _check_status(self, st) -> None:
                    _ = st

                def _close_operation(self, op: bytes) -> None:
                    _ = op

            fake_pconn = _FakePaginatedThriftConn()
            pages = list(adapter.iter_read_batches(fake_pconn, "SELECT id FROM t", 50000, CancelToken()))
            self.assertEqual(len(pages), 2)
            self.assertEqual(fake_pconn.requested_max_rows[:2], [2500, 25000])

            # 4) Python 内置管道满内存溢出本机硬盘中转 + 异常零残留 + _LiveJobState 5s 平滑窗口
            arena = _PythonSpillArena()
            arena_dir = arena._dir
            sp_file = arena.spill_batch([[1, "alpha"], [2, "beta"]])
            self.assertTrue(os.path.isfile(sp_file))
            loaded = arena.load_and_unlink(sp_file)
            self.assertEqual(loaded, [[1, "alpha"], [2, "beta"]])
            self.assertFalse(os.path.exists(sp_file))
            arena.cleanup()
            self.assertFalse(os.path.exists(arena_dir))

            src_sp_db = os.path.join(tmp, "spill_src.sqlite3")
            tgt_sp_db = os.path.join(tmp, "spill_tgt.sqlite3")
            with contextlib.closing(sqlite3.connect(src_sp_db)) as s_c:
                s_c.execute("CREATE TABLE big_t (id INTEGER PRIMARY KEY, payload TEXT)")
                s_c.executemany(
                    "INSERT INTO big_t VALUES (?, ?)",
                    [(i, f"payload_{i}_" + ("X" * 900)) for i in range(1, 241)],
                )
                s_c.commit()
            with contextlib.closing(sqlite3.connect(tgt_sp_db)) as t_c:
                t_c.execute("CREATE TABLE _init (x INT)")
                t_c.commit()

            ctx.connection_hub._profiles["sp_src"] = types.SimpleNamespace(
                connection_id="sp_src",
                name="SpillSrc",
                db_type="SQLITE",
                driver_track="NATIVE",
                host="",
                port=0,
                sqlite_path=src_sp_db,
                dbname=src_sp_db,
                default_schema="main",
            )
            ctx.connection_hub._profiles["sp_tgt"] = types.SimpleNamespace(
                connection_id="sp_tgt",
                name="SpillTgt",
                db_type="SQLITE",
                driver_track="NATIVE",
                host="",
                port=0,
                sqlite_path=tgt_sp_db,
                dbname=tgt_sp_db,
                default_schema="main",
            )

            @contextlib.contextmanager
            def _sp_ro(cid: str, timeout_sec: int = 12):
                _ = timeout_sec
                prof = ctx.connection_hub.require_profile(cid)
                c = sqlite3.connect(f"file:{prof.sqlite_path}?mode=ro", uri=True, timeout=10.0)
                try:
                    yield c
                finally:
                    c.close()

            orig_ro = ctx.connection_hub.readonly_session
            ctx.connection_hub.readonly_session = _sp_ro
            spill_events: List[int] = []
            try:
                import dataog_plugins.data_migrator.engines.base as base_mod

                # 放大单批字节估值以在小型单测数据量下 100% 真实触发 Python 满内存硬盘中转与回读清理
                orig_est = base_mod.estimate_batch_bytes
                sq_adp = SqliteAdapter()
                with mock.patch.object(base_mod, "estimate_batch_bytes", side_effect=lambda b: max(18 * 1024 * 1024, orig_est(b))):
                    res_sp = run_decoupled_db2db_table(
                        ctx,
                        src_conn_id="sp_src",
                        tgt_conn_id="sp_tgt",
                        src_adapter=sq_adp,
                        tgt_adapter=sq_adp,
                        src_schema="main",
                        src_table="big_t",
                        tgt_schema="main",
                        tgt_table="big_t_out",
                        select_exprs=['"id"', '"payload"'],
                        target_cols=["id", "payload"],
                        create_ddl='CREATE TABLE "main"."big_t_out" ("id" INTEGER PRIMARY KEY, "payload" TEXT)',
                        write_mode="recreate",
                        delete_where_sql="",
                        key_cols=[],
                        shards=[
                            {"shard_id": "s0", "shard_idx": 0, "label": "p1", "predicate_sql": "id <= 120", "status": "pending"},
                            {"shard_id": "s1", "shard_idx": 1, "label": "p2", "predicate_sql": "id > 120", "status": "pending"},
                        ],
                        perf_cfg={
                            "reader_concurrency": 2,
                            "writer_concurrency": 1,
                            "batch_size": 30,
                            "memory_budget_mb": 32,
                            "disk_spill_enabled": True,
                            "disk_spill_limit_gb": 4,
                        },
                        row_transformer=None,
                        cancel_token=CancelToken(),
                        on_spill_progress=spill_events.append,
                    )
                self.assertEqual(res_sp["failed_shards"], 0, res_sp)
                self.assertEqual(res_sp["rows_done"], 240)
                self.assertTrue(any(v > 0 for v in spill_events), f"应触发真实硬盘临时中转: {spill_events}")
                self.assertEqual(spill_events[-1], 0, "任务结束时盘中转计量必须归零")
                with contextlib.closing(sqlite3.connect(tgt_sp_db)) as t_c:
                    cnt_out = t_c.execute('SELECT COUNT(*) FROM "big_t_out"').fetchone()[0]
                self.assertEqual(cnt_out, 240)

                # 回归守护：当 in_flight <= memory_budget_mb 但 in_flight + b_size > memory_budget_mb 时，
                # disk_spill_limit_gb 必须严格生效反压（严禁绕过硬盘中转空间上限无限写满磁盘！）
                class _SlowSqliteAdapter(SqliteAdapter):
                    def write_batch(self, raw_conn, schema_name, table_name, target_cols, rows, *, profile=None) -> int:
                        time.sleep(0.025)
                        return super().write_batch(raw_conn, schema_name, table_name, target_cols, rows, profile=profile)

                capped_spill_events: List[int] = []
                # 12 批 × 300 MB = 3.6 GB 总估值，memory_budget_mb=500 (单批 300MB 入内存后 300<=500 且 300+300>500)，disk_spill_limit_gb=1 (1024 MB)
                with mock.patch.object(base_mod, "estimate_batch_bytes", return_value=300 * 1024 * 1024):
                    res_cap = run_decoupled_db2db_table(
                        ctx,
                        src_conn_id="sp_src",
                        tgt_conn_id="sp_tgt",
                        src_adapter=sq_adp,
                        tgt_adapter=_SlowSqliteAdapter(),
                        src_schema="main",
                        src_table="big_t",
                        tgt_schema="main",
                        tgt_table="big_t_capped",
                        select_exprs=['"id"', '"payload"'],
                        target_cols=["id", "payload"],
                        create_ddl='CREATE TABLE "main"."big_t_capped" ("id" INTEGER PRIMARY KEY, "payload" TEXT)',
                        write_mode="recreate",
                        delete_where_sql="",
                        key_cols=[],
                        shards=[
                            {"shard_id": "sc0", "shard_idx": 0, "label": "c1", "predicate_sql": "", "status": "pending"},
                        ],
                        perf_cfg={
                            "reader_concurrency": 1,
                            "writer_concurrency": 1,
                            "batch_size": 20,
                            "memory_budget_mb": 500,
                            "disk_spill_enabled": True,
                            "disk_spill_limit_gb": 1,
                        },
                        row_transformer=None,
                        cancel_token=CancelToken(),
                        on_spill_progress=capped_spill_events.append,
                    )
                self.assertEqual(res_cap["failed_shards"], 0, res_cap)
                self.assertEqual(res_cap["rows_done"], 240)
                self.assertTrue(any(v > 0 for v in capped_spill_events))
                self.assertLessEqual(
                    max(capped_spill_events),
                    1024 * 1024 * 1024,
                    f"单读线程下盘中转峰值严禁突破 disk_spill_limit_gb=1GB: max={max(capped_spill_events)}",
                )
            finally:
                ctx.connection_hub.readonly_session = orig_ro

            # 校验 _LiveJobState spill_mb 多表槽位聚合与 5s 平滑速率窗口（4s 大批提交中途绝不跌落 0.0 MB/s，16s 真停滞诚实归零）
            live = _LiveJobState("JOB-SPILL", 2, 4, "rust_sidecar", mem_budget_mb=4096)
            live.set_spill_progress(256 * 1024 * 1024, t_idx=0)
            live.apply_sidecar_progress({"rows_done": 100, "bytes_done": 1024, "spill_mb": 128.0}, t_idx=1)
            self.assertAlmostEqual(live.snapshot()["spill_mb"], 384.0, places=1)

            win_q: collections.deque = collections.deque()
            _LiveJobState._sample_window(win_q, 0.0, 0, 0)
            mb_t1, _ = _LiveJobState._sample_window(win_q, 2.0, 20 * 1024 * 1024, 20000)
            self.assertGreater(mb_t1, 9.0)
            # 模拟下一批 Spark 5000 行提交耗时 4.5s（超过旧版 2s 窗口）：在 t=6.0s 时仍保留锚点平滑衰减，绝不突变为 0.0！
            _LiveJobState._sample_window(win_q, 4.0, 20 * 1024 * 1024, 20000)
            mb_mid, _ = _LiveJobState._sample_window(win_q, 6.0, 20 * 1024 * 1024, 20000)
            self.assertGreater(mb_mid, 2.5)
            # 超过 15s 空闲真停滞后诚实跌回 0.0 MB/s；而 active_io=True（活跃大包提交中）则可平滑保持锚点至 45s
            win_active = collections.deque(win_q)
            mb_active_24, _ = _LiveJobState._sample_window(win_active, 24.0, 20 * 1024 * 1024, 20000, active_io=True)
            self.assertGreater(mb_active_24, 0.5)
            _LiveJobState._sample_window(win_active, 48.0, 20 * 1024 * 1024, 20000, active_io=True)
            mb_active_52, _ = _LiveJobState._sample_window(win_active, 52.0, 20 * 1024 * 1024, 20000, active_io=True)
            self.assertEqual(mb_active_52, 0.0)

            _LiveJobState._sample_window(win_q, 18.0, 20 * 1024 * 1024, 20000)
            mb_stalled, _ = _LiveJobState._sample_window(win_q, 24.0, 20 * 1024 * 1024, 20000)
            self.assertEqual(mb_stalled, 0.0)

            # 5) Rust Sidecar v1.5.0 真实 IPC E2E：12 分区错峰温连接池复用 + 超向量稀疏灌入 + 盘中转异步排空 + 跨分片写失败联动中止
            binary = sb_mod.resolve_active_sidecar_binary(ctx.store)
            if not binary:
                self.skipTest("当前环境未编译 Rust Sidecar，跳过 Rust v1.5.0 E2E")

            import re as _re
            st_info = sb_mod.probe_sidecar_status(ctx.store, force_refresh=True)
            ver_m = _re.search(r"(\d+)\.(\d+)\.(\d+)", str(st_info.get("version") or ""))
            self.assertIsNotNone(ver_m, st_info)
            self.assertGreaterEqual(tuple(int(x) for x in ver_m.groups()), (1, 5, 0))
            feats = st_info.get("capabilities", {}).get("features", [])
            for req_feat in (
                "inceptor_zero_ast_columnar_fetch",
                "inceptor_vector_explode_bulk",
                "inceptor_hyper_vector_sparse_8mb",
                "inceptor_v12_staggered_partition_guard",
                "inceptor_warm_session_pool",
                "hybrid_ram_disk_spill",
            ):
                self.assertIn(req_feat, feats)

            def _wh(ftype: int, fid: int) -> bytes:
                return struct.pack(">Bh", ftype, fid)

            def _wb(raw: bytes) -> bytes:
                return struct.pack(">I", len(raw)) + raw

            def _ok_status() -> bytes:
                return _wh(12, 1) + _wh(8, 1) + struct.pack(">i", 0) + b"\x00"

            def _err_status(code: int, msg: str) -> bytes:
                mb = msg.encode("utf-8")
                return (
                    _wh(12, 1)
                    + _wh(8, 1) + struct.pack(">i", 3)
                    + _wh(11, 3) + _wb(b"42000")
                    + _wh(8, 4) + struct.pack(">i", code)
                    + _wh(11, 5) + _wb(mb)
                    + b"\x00"
                )

            def _pack_reply(method: str, seq: int, body: bytes) -> bytes:
                mb = method.encode("utf-8")
                msg = struct.pack(">II", 0x80010002, len(mb)) + mb + struct.pack(">i", seq) + body + b"\x00"
                return struct.pack(">I", len(msg)) + msg

            def _recv_exact(sock: socket.socket, n: int) -> bytes:
                buf = bytearray()
                while len(buf) < n:
                    ch = sock.recv(n - len(buf))
                    if not ch:
                        raise EOFError("eof")
                    buf.extend(ch)
                return bytes(buf)

            def _extract_stmt_sql(raw: bytes, nlen: int) -> str:
                # TExecuteStatementReq: struct(fid=1) -> struct(sessionHandle, fid=1 ending in \x00\x00) -> string(statement, fid=2)
                marker = b"\x00\x00" + _wh(11, 2)
                pos = raw.find(marker, 12 + nlen)
                if pos < 0:
                    return ""
                slen = struct.unpack_from(">I", raw, pos + 5)[0]
                return raw[pos + 9 : pos + 9 + slen].decode("utf-8", errors="replace")

            stop_evt = threading.Event()
            srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv_sock.bind(("127.0.0.1", 0))
            inc_port = srv_sock.getsockname()[1]
            srv_sock.listen(16)
            srv_sock.settimeout(0.2)

            srv_lock = threading.Lock()
            open_sessions = [0]
            received_sqls: List[str] = []
            fail_writes = [False]

            def _serve_conn(conn: socket.socket) -> None:
                try:
                    h1 = _recv_exact(conn, 5)
                    _recv_exact(conn, struct.unpack(">BI", h1)[1])
                    h2 = _recv_exact(conn, 5)
                    _recv_exact(conn, struct.unpack(">BI", h2)[1])
                    conn.sendall(struct.pack(">BI", 5, 0))
                    while True:
                        flen = struct.unpack(">I", _recv_exact(conn, 4))[0]
                        raw = _recv_exact(conn, flen)
                        nlen = struct.unpack_from(">I", raw, 4)[0]
                        method = raw[8 : 8 + nlen].decode("utf-8")
                        seq = struct.unpack_from(">i", raw, 8 + nlen)[0]
                        if method == "OpenSession":
                            with srv_lock:
                                open_sessions[0] += 1
                            hid = _wh(11, 1) + _wb(b"1234567890abcdef") + _wh(11, 2) + _wb(b"fedcba0987654321") + b"\x00"
                            sh = _wh(12, 1) + hid + b"\x00"
                            body = _wh(12, 0) + _ok_status() + _wh(8, 2) + struct.pack(">i", 4) + _wh(12, 3) + sh + b"\x00"
                            conn.sendall(_pack_reply(method, seq, body))
                        elif method == "ExecuteStatement":
                            sql = _extract_stmt_sql(raw, nlen)
                            with srv_lock:
                                received_sqls.append(sql)
                                should_fail = fail_writes[0] and sql.upper().startswith("INSERT INTO")
                            if should_fail:
                                time.sleep(0.05)
                                body = _wh(12, 0) + _err_status(40000, "HiveAccessControlException: Permission denied on target table") + b"\x00"
                                conn.sendall(_pack_reply(method, seq, body))
                            else:
                                if sql.upper().startswith("INSERT INTO"):
                                    time.sleep(0.09 if "big_spill_inc" in sql else 0.03)
                                hid = _wh(11, 1) + _wb(b"op1234567890abcd") + _wh(11, 2) + _wb(b"opsec_0987654321") + b"\x00"
                                oph = _wh(12, 1) + hid + _wh(8, 2) + struct.pack(">i", 0) + _wh(2, 3) + b"\x00\x00"
                                body = _wh(12, 0) + _ok_status() + _wh(12, 2) + oph + b"\x00"
                                conn.sendall(_pack_reply(method, seq, body))
                        elif method in ("CloseOperation", "CloseSession"):
                            body = _wh(12, 0) + _ok_status() + b"\x00"
                            conn.sendall(_pack_reply(method, seq, body))
                            if method == "CloseSession":
                                break
                except Exception:
                    pass
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass

            def _accept_loop() -> None:
                while not stop_evt.is_set():
                    try:
                        c, _ = srv_sock.accept()
                        threading.Thread(target=_serve_conn, args=(c,), daemon=True).start()
                    except socket.timeout:
                        continue
                    except OSError:
                        break

            ath = threading.Thread(target=_accept_loop, daemon=True)
            ath.start()
            try:
                # 构造 12 个分区 × 每分区 45 行 = 540 行的源 SQLite 表 -> 灌入目标星环 Inceptor (读 12 路、写 6 路 + 盘中转开启)
                inc_src_sq = os.path.join(tmp, "sq_to_inc_12parts.db")
                with contextlib.closing(sqlite3.connect(inc_src_sq)) as sc:
                    sc.execute("CREATE TABLE fact_p (id INTEGER PRIMARY KEY, note TEXT, dt TEXT)")
                    rows_12p = []
                    for p_i in range(1, 13):
                        dt_s = f"2026-03-{p_i:02d}"
                        for r_i in range(1, 46):
                            gid = (p_i - 1) * 45 + r_i
                            note_s = "~" if r_i == 1 else ('{"a":1,"b":"c;d"}' if r_i == 2 else f"val_{gid}")
                            rows_12p.append((gid, note_s, dt_s))
                    sc.executemany("INSERT INTO fact_p VALUES (?, ?, ?)", rows_12p)
                    sc.commit()

                shards_12p = [
                    {
                        "shard_id": f"p{p_i}",
                        "shard_idx": p_i - 1,
                        "label": f"分区 dt=2026-03-{p_i:02d}",
                        "predicate_sql": f"dt = '2026-03-{p_i:02d}'",
                        "status": "pending",
                    }
                    for p_i in range(1, 13)
                ]

                def _make_env(job_id: str) -> dict:
                    return {
                        "protocol_version": 1,
                        "job_id": job_id,
                        "job_mode": "db2db",
                        "table_key": "main.fact_p",
                        "source": {"db_type": "SQLITE", "sqlite_path": inc_src_sq},
                        "target": {
                            "db_type": "INCEPTOR",
                            "host": "127.0.0.1",
                            "port": inc_port,
                            "dbname": "ods",
                            "default_schema": "ods",
                            "user": "hive",
                            "password": "secret",
                            "auth_mode": "LDAP",
                        },
                        "src_schema": "main",
                        "src_table": "fact_p",
                        "tgt_schema": "ods",
                        "tgt_table": "fact_p_inc",
                        "select_exprs": ['"id"', '"note"', '"dt"'],
                        "target_cols": ["id", "note", "dt"],
                        "target_partition_keys": ["dt"],
                        "target_table_columns": [
                            {"column_name": "id", "data_type": "INT"},
                            {"column_name": "note", "data_type": "STRING"},
                            {"column_name": "dt", "data_type": "DATE"},
                        ],
                        "column_mappings": [
                            {"source_column": "id", "target_column": "id", "keep": True, "mask_rule": "none"},
                            {"source_column": "note", "target_column": "note", "keep": True, "mask_rule": "none"},
                            {"source_column": "dt", "target_column": "dt", "keep": True, "mask_rule": "none"},
                        ],
                        "write_mode": "append",
                        "auto_create_target": False,
                        "shards": [dict(s) for s in shards_12p],
                        "perf": {
                            "reader_concurrency": 12,
                            "writer_concurrency": 6,
                            "batch_size": 50000,
                            "chunk_bytes_mb": 1,
                            "commit_bytes_mb": 8,
                            "memory_budget_mb": 64,
                            "disk_spill_enabled": True,
                            "disk_spill_limit_gb": 4,
                        },
                    }

                # 5a) 正常 12 分片极速灌入：校验全部走 Gear 1 超向量稀疏 LATERAL VIEW explode 且温连接池复用 (1 次 prepare + <=6 次 writer OpenSession，绝非 1+12=13 次！)
                res_ok = sb_mod.run_sidecar_ipc_job(binary, _make_env("RUST-INC-TURBO-OK"))
                self.assertTrue(res_ok.get("ok"), res_ok)
                self.assertEqual(res_ok.get("rows_done"), 540)
                self.assertEqual(res_ok.get("done_shards"), 12)
                with srv_lock:
                    vec_sqls = [s for s in received_sqls if "LATERAL VIEW explode(array(" in s]
                    sess_cnt = open_sessions[0]
                self.assertEqual(len(vec_sqls), 12, f"12 个 45 行分区应各生成 1 条单句超向量 INSERT: {received_sqls}")
                self.assertTrue(all('{"a":1,"b":"c;d"}' in s for s in vec_sqls), "Rust Sidecar JSON 逗号/分号必须免 Base64 直通")
                self.assertTrue(all("CAST(`_c`[0] AS INT) AS `c0`" in s for s in vec_sqls), "非空列必须生成稀疏极简投影")
                self.assertLessEqual(sess_cnt, 7, f"InceptorConnPool 应在 12 个分区间复用 <=6 条写入温会话 (+1 prepare): got {sess_cnt}")

                # 5b) 目标端写入致命权限异常：并发排空中的其余 0 提交分片必须联动中止并归为 pending（绝不误标 done，也绝不继续盲建新连接撞库）
                with srv_lock:
                    fail_writes[0] = True
                    open_sessions[0] = 0
                    received_sqls.clear()
                shard_statuses: Dict[str, str] = {}

                def _track_evt(ev: dict) -> None:
                    if ev.get("event") == "shard":
                        shard_statuses[str(ev.get("shard_id"))] = str(ev.get("status"))

                res_fail = sb_mod.run_sidecar_ipc_job(binary, _make_env("RUST-INC-TURBO-FAIL"), on_event=_track_evt)
                self.assertFalse(res_fail.get("ok"), res_fail)
                self.assertEqual(res_fail.get("done_shards"), 0)
                self.assertGreaterEqual(int(res_fail.get("failed_shards") or 0), 1)
                self.assertNotIn("done", shard_statuses.values(), f"任何分片均严禁误标为 done: {shard_statuses}")
                self.assertTrue(
                    any("Permission denied" in e for e in (res_fail.get("errors") or [])),
                    res_fail,
                )

                # 5c) 真实 >64 MB 数据流跨过 Rust memory_budget_mb=64 上限：验证子进程真实落盘 SpillArena、遥测上报 spill_mb > 0 且完成后临时目录 0 残留
                with srv_lock:
                    fail_writes[0] = False
                    received_sqls.clear()
                heavy_sq = os.path.join(tmp, "heavy_75mb.db")
                pad_4k = "S" * 4200
                with contextlib.closing(sqlite3.connect(heavy_sq)) as hc:
                    hc.execute("CREATE TABLE big_spill (id INTEGER PRIMARY KEY, body TEXT)")
                    hc.executemany(
                        "INSERT INTO big_spill VALUES (?, ?)",
                        [(i, pad_4k) for i in range(1, 18501)],  # ~77.7 MB > 64 MB budget
                    )
                    hc.commit()

                seen_spill_mbs: List[float] = []

                def _track_spill_evt(ev: dict) -> None:
                    if ev.get("event") == "progress":
                        seen_spill_mbs.append(float(ev.get("spill_mb") or 0.0))

                env_heavy = {
                    "protocol_version": 1,
                    "job_id": "RUST-INC-REAL-SPILL",
                    "job_mode": "db2db",
                    "table_key": "main.big_spill",
                    "source": {"db_type": "SQLITE", "sqlite_path": heavy_sq},
                    "target": {
                        "db_type": "INCEPTOR",
                        "host": "127.0.0.1",
                        "port": inc_port,
                        "dbname": "ods",
                        "default_schema": "ods",
                        "user": "hive",
                        "password": "secret",
                        "auth_mode": "LDAP",
                    },
                    "src_schema": "main",
                    "src_table": "big_spill",
                    "tgt_schema": "ods",
                    "tgt_table": "big_spill_inc",
                    "select_exprs": ['"id"', '"body"'],
                    "target_cols": ["id", "body"],
                    "target_partition_keys": [],
                    "target_table_columns": [
                        {"column_name": "id", "data_type": "INT"},
                        {"column_name": "body", "data_type": "STRING"},
                    ],
                    "column_mappings": [
                        {"source_column": "id", "target_column": "id", "keep": True, "mask_rule": "none"},
                        {"source_column": "body", "target_column": "body", "keep": True, "mask_rule": "none"},
                    ],
                    "write_mode": "append",
                    "auto_create_target": False,
                    "shards": [
                        {"shard_id": "hs0", "shard_idx": 0, "label": "h0", "predicate_sql": "id <= 9250", "status": "pending"},
                        {"shard_id": "hs1", "shard_idx": 1, "label": "h1", "predicate_sql": "id > 9250", "status": "pending"},
                    ],
                    "perf": {
                        "reader_concurrency": 2,
                        "writer_concurrency": 1,
                        "batch_size": 50000,
                        "chunk_bytes_mb": 4,
                        "commit_bytes_mb": 16,
                        "memory_budget_mb": 64,
                        "disk_spill_enabled": True,
                        "disk_spill_limit_gb": 4,
                    },
                }
                res_heavy = sb_mod.run_sidecar_ipc_job(binary, env_heavy, on_event=_track_spill_evt)
                self.assertTrue(res_heavy.get("ok"), res_heavy)
                self.assertEqual(res_heavy.get("rows_done"), 18500)
                self.assertTrue(
                    any(v > 0.0 for v in seen_spill_mbs),
                    f"77.7MB 数据在 64MB 内存配额 + 慢目标下应真实触发 Rust 硬盘中转遥测: {seen_spill_mbs}",
                )

                # 5d) 36 分片 (> drain_q_cap 有界异步排空窗口) + SM3 脱敏并发盘中转灌入：验证多分区句柄门控不爆线程且 0 漏数
                shards_36 = [
                    {
                        "shard_id": f"m{idx}",
                        "shard_idx": idx,
                        "label": f"m_{idx}",
                        "predicate_sql": f"(id % 36) = {idx}",
                        "status": "pending",
                    }
                    for idx in range(36)
                ]
                env_36 = dict(_make_env("RUST-INC-36SHARDS-MASKED"))
                env_36["target_partition_keys"] = []
                env_36["shards"] = shards_36
                env_36["column_mappings"] = [
                    {"source_column": "id", "target_column": "id", "keep": True, "mask_rule": "none"},
                    {"source_column": "note", "target_column": "note", "keep": True, "mask_rule": "hash_salt"},
                    {"source_column": "dt", "target_column": "dt", "keep": True, "mask_rule": "none"},
                ]
                env_36["perf"] = {
                    "reader_concurrency": 6,
                    "writer_concurrency": 2,
                    "batch_size": 5000,
                    "chunk_bytes_mb": 1,
                    "commit_bytes_mb": 8,
                    "memory_budget_mb": 64,
                    "disk_spill_enabled": True,
                    "disk_spill_limit_gb": 2,
                }
                res_36 = sb_mod.run_sidecar_ipc_job(binary, env_36)
                self.assertTrue(res_36.get("ok"), res_36)
                self.assertEqual(res_36.get("done_shards"), 36)
                self.assertEqual(res_36.get("rows_done"), 540)
            finally:
                stop_evt.set()
                srv_sock.close()
                ath.join(timeout=2)

    def test_39_inceptor_typed_partition_pruning_and_range_list_ddl_sharding(self) -> None:
        """验证星环 Inceptor 强类型分区裁剪 (DATE CAST / INT 免引号) 与零扫表 SHOW CREATE TABLE RANGE/LIST 分片规划."""
        import types

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            ctx = app.state.platform_ctx
            from dataog_plugins.data_migrator.planner import plan_table_shards

            ctx.connection_hub._profiles["inc_src"] = types.SimpleNamespace(
                connection_id="inc_src",
                name="InceptorSrc",
                db_type="INCEPTOR",
                driver_track="NATIVE",
                host="127.0.0.1",
                port=10000,
                dbname="brsk_data",
                default_schema="brsk_data",
            )
            ctx.connection_hub._profiles["pg_tgt"] = types.SimpleNamespace(
                connection_id="pg_tgt",
                name="PgTgt",
                db_type="PGSQL",
                driver_track="NATIVE",
                host="127.0.0.1",
                port=5432,
                dbname="dw",
                default_schema="public",
            )

            current_mock_conn: List[Any] = [None]

            @contextlib.contextmanager
            def _mock_ro(cid: str, timeout_sec: int = 12):
                _ = (cid, timeout_sec)
                yield current_mock_conn[0]

            orig_ro = ctx.connection_hub.readonly_session
            ctx.connection_hub.readonly_session = _mock_ro
            try:
                # 1) DATE 单值分区表（12 分区）：谓词必须使用 CAST('YYYY-MM-DD' AS DATE) 触发分区裁剪，且支持 CAST/DATE WHERE 过滤裁剪
                class _DatePartConn:
                    def __init__(self) -> None:
                        self.queries: List[str] = []

                    def execute_query(self, sql: str, max_rows: int = 500):
                        _ = max_rows
                        self.queries.append(sql)
                        up = sql.upper()
                        if up.startswith("DESCRIBE FORMATTED"):
                            return [
                                ["id", "bigint", ""],
                                ["dw_snsh_dt", "date", ""],
                                ["# Detailed Table Information", "", ""],
                                ["", "numRows", "4200000"],
                            ]
                        if up.startswith("SHOW PARTITIONS"):
                            return [[f"dw_snsh_dt=2026-08-{d:02d}"] for d in range(1, 13)]
                        return []

                hw_rust = {"engine": "rust_sidecar", "highway": "Rust 极速"}
                turbo_perf = {"reader_concurrency": 12, "writer_concurrency": 16, "null_fallback_shard": True}

                c_dt = _DatePartConn()
                current_mock_conn[0] = c_dt
                plan_dt = plan_table_shards(
                    ctx,
                    src_conn_id="inc_src",
                    schema_name="brsk_data",
                    table_name="t_date_12p",
                    columns=[{"column_name": "id", "data_type": "BIGINT"}, {"column_name": "dw_snsh_dt", "data_type": "DATE"}],
                    highway=hw_rust,
                    perf_cfg=turbo_perf,
                    base_where="dw_snsh_dt >= CAST('2026-08-05' AS DATE) AND dw_snsh_dt <= DATE '2026-08-08'",
                )
                self.assertEqual(plan_dt["strategy_used"], "partition")
                self.assertIn("Inceptor 分区并行", plan_dt["strategy_label"])
                self.assertEqual(len(plan_dt["shards"]), 4)
                self.assertTrue(
                    all("CAST('2026-08-0" in s["predicate_sql"] and "AS DATE)" in s["predicate_sql"] for s in plan_dt["shards"]),
                    plan_dt["shards"],
                )

                # 2) INT 单值分区表（40 分区打包分组）：IN (...) 必须使用无引号整型常量，杜绝 Hive UDFToDouble 全表扫
                class _IntPartConn:
                    def execute_query(self, sql: str, max_rows: int = 500):
                        _ = max_rows
                        up = sql.upper()
                        if up.startswith("DESCRIBE FORMATTED"):
                            return [["id", "bigint", ""], ["ym", "int", ""], ["", "numRows", "3600000"]]
                        if up.startswith("SHOW PARTITIONS"):
                            return [[f"ym={202301 + i}"] for i in range(40)]
                        return []

                current_mock_conn[0] = _IntPartConn()
                plan_int = plan_table_shards(
                    ctx,
                    src_conn_id="inc_src",
                    schema_name="brsk_data",
                    table_name="t_int_40p",
                    columns=[{"column_name": "id", "data_type": "BIGINT"}, {"column_name": "ym", "data_type": "INT"}],
                    highway=hw_rust,
                    perf_cfg=turbo_perf,
                )
                self.assertEqual(plan_int["strategy_used"], "partition")
                self.assertIn("Inceptor 分区分组并行", plan_int["strategy_label"])
                self.assertTrue(all("`ym` IN (2023" in s["predicate_sql"] or "`ym` = 2023" in s["predicate_sql"] for s in plan_int["shards"]))
                self.assertFalse(any("'2023" in s["predicate_sql"] for s in plan_int["shards"]), "整型分区键严禁加单引号字符串比较")

                # 3) 星环 Holodesk / ArgoDB PARTITIONED BY RANGE 零扫表 DDL 分片（严禁触发 SELECT MIN/MAX 全表扫描）
                class _RangeDdlConn:
                    def __init__(self) -> None:
                        self.queries: List[str] = []

                    def execute_query(self, sql: str, max_rows: int = 500):
                        _ = max_rows
                        self.queries.append(sql)
                        up = sql.upper()
                        if up.startswith("DESCRIBE FORMATTED"):
                            return [["id", "bigint", ""], ["tx_dt", "date", ""], ["", "numRows", "4800000"]]
                        if up.startswith("SHOW PARTITIONS"):
                            raise RuntimeError("Table is range partitioned")
                        if up.startswith("SHOW CREATE TABLE"):
                            return [
                                [
                                    "CREATE TABLE `brsk_data`.`t_holo_rng` (`id` BIGINT, `tx_dt` DATE)\n"
                                    "PARTITIONED BY RANGE (`tx_dt`) (\n"
                                    "  PARTITION `p202601` VALUES LESS THAN ('2026-02-01'),\n"
                                    "  PARTITION `p202602` VALUES LESS THAN ('2026-03-01'),\n"
                                    "  PARTITION `p202603` VALUES LESS THAN ('2026-04-01'),\n"
                                    "  PARTITION `pmax` VALUES LESS THAN (MAXVALUE)\n"
                                    ") STORED AS HOLODESK"
                                ]
                            ]
                        raise AssertionError(f"RANGE 分区表不应触发扫表 SQL: {sql}")

                c_rng = _RangeDdlConn()
                current_mock_conn[0] = c_rng
                plan_rng = plan_table_shards(
                    ctx,
                    src_conn_id="inc_src",
                    schema_name="brsk_data",
                    table_name="t_holo_rng",
                    columns=[{"column_name": "id", "data_type": "BIGINT"}, {"column_name": "tx_dt", "data_type": "DATE"}],
                    highway=hw_rust,
                    perf_cfg=turbo_perf,
                )
                self.assertEqual(plan_rng["strategy_used"], "partition")
                self.assertIn("Inceptor Range 分区并行", plan_rng["strategy_label"])
                self.assertEqual(len(plan_rng["shards"]), 5)  # <02-01, [02-01,03-01), [03-01,04-01), >=04-01, IS NULL
                self.assertFalse(any("MIN(" in q.upper() for q in c_rng.queries))
                self.assertIn("CAST('2026-02-01' AS DATE)", plan_rng["shards"][0]["predicate_sql"])
                self.assertIn("IS NULL", plan_rng["shards"][-1]["predicate_sql"])

                # 4) 星环 PARTITIONED BY LIST 零扫表 DDL 分片
                class _ListDdlConn:
                    def execute_query(self, sql: str, max_rows: int = 500):
                        _ = max_rows
                        up = sql.upper()
                        if up.startswith("DESCRIBE FORMATTED"):
                            return [["id", "bigint", ""], ["org_cd", "string", ""], ["", "numRows", "1200000"]]
                        if up.startswith("SHOW PARTITIONS"):
                            return []
                        if up.startswith("SHOW CREATE TABLE"):
                            return [
                                [
                                    "CREATE TABLE `brsk_data`.`t_list` (`id` BIGINT, `org_cd` STRING) "
                                    "PARTITIONED BY LIST (`org_cd`) ("
                                    "PARTITION p_north VALUES IN ('BJ', 'TJ'), "
                                    "PARTITION p_east VALUES IN ('SH', 'HZ'), "
                                    "PARTITION p_def VALUES IN (DEFAULT))"
                                ]
                            ]
                        return []

                current_mock_conn[0] = _ListDdlConn()
                plan_lst = plan_table_shards(
                    ctx,
                    src_conn_id="inc_src",
                    schema_name="brsk_data",
                    table_name="t_list",
                    columns=[{"column_name": "id", "data_type": "BIGINT"}, {"column_name": "org_cd", "data_type": "STRING"}],
                    highway=hw_rust,
                    perf_cfg=turbo_perf,
                )
                self.assertEqual(plan_lst["strategy_used"], "partition")
                self.assertIn("Inceptor List 分区并行", plan_lst["strategy_label"])
                self.assertEqual(len(plan_lst["shards"]), 3)  # p_north, p_east, NULL/DEFAULT 兜底
                self.assertIn("IN ('BJ', 'TJ')", plan_lst["shards"][0]["predicate_sql"])
                self.assertIn("NOT IN", plan_lst["shards"][-1]["predicate_sql"])
            finally:
                ctx.connection_hub.readonly_session = orig_ro

    def test_40_diagnostic_mode_full_lifecycle_builtin_and_rust_sidecar(self) -> None:
        """端到端验证底层诊断模式：设置持久化、关闭零开销、Python 内置通道 & Rust Sidecar 全链路追踪、慢动作/报错导出与脱敏、续跑继承及缓存清理."""
        import json as _json
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            ctx = app.state.platform_ctx
            src_conn_id = "conn_demo_sqlite"
            secret_pw = "SuperSecretDiagPass#99"
            prof = ctx.connection_hub.require_profile(src_conn_id)
            prof.password = secret_pw

            # 准备独立目标库连接并解锁写入
            tgt_db = os.path.join(tmp, "diag_target.sqlite")
            sqlite3.connect(tgt_db).close()
            tgt_conn_id = "conn_diag_tgt"
            ctx.connection_hub._profiles[tgt_conn_id] = type(prof)(
                connection_id=tgt_conn_id,
                name="Diag Target SQLite",
                db_type="SQLITE",
                driver_track="NATIVE",
                host="",
                port=0,
                dbname=tgt_db,
                default_schema="main",
                user="diag_u",
                password=secret_pw,
                sqlite_path=tgt_db,
            )
            r_unlock = client.put(
                f"/api/modules/data_migrator/guards/{tgt_conn_id}",
                json={"env_tier": "DEV", "write_locked": False},
            )
            self.assertEqual(r_unlock.status_code, 200)

            # 1) 默认关闭状态核验与 GET/PUT 持久化
            r_ov = client.get("/api/modules/data_migrator/overview")
            self.assertEqual(r_ov.status_code, 200)
            self.assertIn("diagnostic", r_ov.json())
            self.assertFalse(r_ov.json()["diagnostic"]["enabled"])

            r_get = client.get("/api/modules/data_migrator/diagnostic-settings")
            self.assertEqual(r_get.status_code, 200)
            self.assertEqual(r_get.json()["diagnostic"]["slow_threshold_ms"], 1000)

            # 2) 诊断模式关闭时执行一次迁移 -> 零轨迹落库（保证零膨胀）
            client.put("/api/modules/data_migrator/sidecar", json={"enabled": False})
            r_off = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": src_conn_id,
                    "tgt_conn_id": tgt_conn_id,
                    "write_mode": "recreate",
                    "perf_preset": "balanced",
                    "tables": [{"src_schema": "main", "src_table": "fact_transactions", "tgt_schema": "main", "tgt_table": "tx_off"}],
                    "run_sync": True,
                },
            )
            self.assertEqual(r_off.status_code, 200, r_off.text)
            off_job = r_off.json()["job"]
            self.assertEqual(off_job["status"], "done")
            self.assertFalse(off_job.get("diagnostic_mode"))
            st_off = client.get("/api/modules/data_migrator/diagnostic-settings").json()["diagnostic"]
            self.assertEqual(st_off["trace_count"], 0)
            # 非诊断任务导出 .jsonl 也应优雅兜底不报错
            r_off_jsonl = client.get(f"/api/modules/data_migrator/jobs/{off_job['job_id']}/diagnostic-log/download?fmt=jsonl")
            self.assertEqual(r_off_jsonl.status_code, 200)
            off_lines = [ln for ln in r_off_jsonl.text.splitlines() if ln.strip()]
            self.assertGreaterEqual(len(off_lines), 2)
            self.assertEqual(_json.loads(off_lines[0])["record_type"], "header")

            # 3) 开启全局诊断模式（设置阈值 50ms 与采样 500ms）
            r_put = client.put(
                "/api/modules/data_migrator/diagnostic-settings",
                json={
                    "enabled": True,
                    "slow_threshold_ms": 50,
                    "sample_interval_ms": 500,
                    "capture_sql_preview": True,
                },
            )
            self.assertEqual(r_put.status_code, 200)
            self.assertTrue(r_put.json()["diagnostic"]["enabled"])
            self.assertEqual(r_put.json()["diagnostic"]["slow_threshold_ms"], 50)

            # 4) Builtin Python 通道 + 诊断模式 ON 端到端迁移与多格式导出验证
            r_py = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": src_conn_id,
                    "tgt_conn_id": tgt_conn_id,
                    "write_mode": "recreate",
                    "perf_preset": "balanced",
                    "tables": [{"src_schema": "main", "src_table": "fact_transactions", "tgt_schema": "main", "tgt_table": "tx_py_diag"}],
                    "run_sync": True,
                },
            )
            self.assertEqual(r_py.status_code, 200, r_py.text)
            py_job = r_py.json()["job"]
            self.assertEqual(py_job["status"], "done")
            self.assertTrue(py_job["diagnostic_mode"])
            py_ds = py_job["diagnostic_summary"]
            self.assertTrue(py_ds["enabled"])
            self.assertIn("environment", py_ds)
            self.assertTrue(len(py_ds["findings"]) >= 1)
            self.assertTrue(len(py_ds["op_stats"]) >= 3)
            self.assertGreater(py_ds["counts"]["trace_events"], 0)

            # 校验详情接口完整 diagnostic_trace
            r_rep = client.get(f"/api/modules/data_migrator/jobs/{py_job['job_id']}/diagnostic-log?include_trace=true")
            self.assertEqual(r_rep.status_code, 200)
            rep = r_rep.json()["report"]
            trace = rep.get("diagnostic_trace")
            self.assertIsNotNone(trace)
            self.assertTrue(trace["enabled"])
            self.assertGreater(len(trace["trace_events"]), 0)
            self.assertGreater(len(trace["shard_profiles"]), 0)
            ops_seen = {e["op"] for e in trace["trace_events"]}
            self.assertIn("preflight_metadata", ops_seen)
            self.assertIn("prepare_target", ops_seen)
            self.assertIn("py_write_batch", ops_seen)

            # 校验 .md / .jsonl / .log / .html 导出及零敏感密码泄露
            rid = py_job["receipt"]["receipt_id"]
            for url, expected_token in (
                (f"/api/modules/data_migrator/receipts/{rid}/download?fmt=md&scope=all", "自动性能瓶颈剖析"),
                (f"/api/modules/data_migrator/receipts/{rid}/download?fmt=md&scope=slow_errors", "仅慢动作与报错"),
                (f"/api/modules/data_migrator/receipts/{rid}/download?fmt=log&scope=all", "底层动作耗时统计"),
                (f"/api/modules/data_migrator/receipts/{rid}/download?fmt=html&scope=all", "底层诊断性能剖析"),
                (f"/api/modules/data_migrator/jobs/{py_job['job_id']}/diagnostic-log/download?fmt=jsonl&scope=all", '"record_type": "trace"'),
            ):
                dl = client.get(url)
                self.assertEqual(dl.status_code, 200, url)
                self.assertIn(expected_token, dl.text, url)
                self.assertNotIn(secret_pw, dl.text, f"密码泄露于 {url}")

            dl_jsonl = client.get(f"/api/modules/data_migrator/receipts/{rid}/download?fmt=jsonl&scope=all")
            self.assertEqual(dl_jsonl.status_code, 200)
            recs = [_json.loads(ln) for ln in dl_jsonl.text.splitlines() if ln.strip()]
            rtypes = [x["record_type"] for x in recs]
            self.assertEqual(rtypes[0], "header")
            self.assertEqual(rtypes[-1], "summary")
            self.assertIn("shard_profile", rtypes)
            self.assertIn("trace", rtypes)

            # 5) 诊断模式下故意触发 SQL 错误 -> 验证错误采集、scope=slow_errors 精准聚焦与续跑继承
            r_err = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": src_conn_id,
                    "tgt_conn_id": tgt_conn_id,
                    "write_mode": "append",
                    "perf_preset": "balanced",
                    "tables": [
                        {
                            "src_schema": "main",
                            "src_table": "fact_transactions",
                            "tgt_schema": "main",
                            "tgt_table": "tx_err_diag",
                            "where_sql": "non_existent_col_xyz = 1",
                        }
                    ],
                    "run_sync": True,
                },
            )
            self.assertEqual(r_err.status_code, 200, r_err.text)
            err_job = r_err.json()["job"]
            self.assertEqual(err_job["status"], "failed")
            self.assertTrue(err_job["diagnostic_mode"])
            self.assertGreaterEqual(err_job["diagnostic_summary"]["counts"]["error_events"], 1)

            err_jsonl_slow = client.get(
                f"/api/modules/data_migrator/jobs/{err_job['job_id']}/diagnostic-log/download?fmt=jsonl&scope=slow_errors"
            )
            self.assertEqual(err_jsonl_slow.status_code, 200)
            err_recs = [_json.loads(ln) for ln in err_jsonl_slow.text.splitlines() if ln.strip()]
            err_traces = [x for x in err_recs if x["record_type"] == "trace"]
            self.assertTrue(any(x.get("level") == "ERROR" for x in err_traces))
            self.assertTrue(any("non_existent_col_xyz" in str(x.get("message") or "") + str(x.get("sql") or "") for x in err_traces))

            # 5b) 验证对关闭诊断时跑过的任务执行「续跑」会自动继承当前全局已开启的诊断模式！
            r_res = client.post(
                f"/api/modules/data_migrator/jobs/{off_job['job_id']}/resume",
                json={"mode": "fresh", "run_sync": True},
            )
            self.assertEqual(r_res.status_code, 200, r_res.text)
            res_job = r_res.json()["job"]
            self.assertEqual(res_job["status"], "done")
            self.assertTrue(res_job["diagnostic_mode"])

            # 6) 若本机已编译 Rust Sidecar v1.6.0+，验证 Rust Sidecar 全链路诊断追踪
            client.put("/api/modules/data_migrator/sidecar", json={"enabled": True})
            from dataog_plugins.data_migrator.sidecar_bridge import probe_sidecar_status

            sc_st = probe_sidecar_status(ctx.store, force_refresh=True)
            sc_feats = (sc_st.get("capabilities") or {}).get("features") or []
            if sc_st.get("available") and "diagnostic_trace_v1" in sc_feats:
                r_rs = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "db2db",
                        "src_conn_id": src_conn_id,
                        "tgt_conn_id": tgt_conn_id,
                        "write_mode": "recreate",
                        "perf_preset": "balanced",
                        "tables": [{"src_schema": "main", "src_table": "fact_transactions", "tgt_schema": "main", "tgt_table": "tx_rust_diag"}],
                        "run_sync": True,
                    },
                )
                self.assertEqual(r_rs.status_code, 200, r_rs.text)
                rs_job = r_rs.json()["job"]
                self.assertEqual(rs_job["status"], "done")
                self.assertIn("Rust", rs_job["engine_used"])
                self.assertTrue(rs_job["diagnostic_mode"])
                r_rs_rep = client.get(f"/api/modules/data_migrator/jobs/{rs_job['job_id']}/diagnostic-log?include_trace=true")
                self.assertEqual(r_rs_rep.status_code, 200)
                rs_trace = r_rs_rep.json()["report"]["diagnostic_trace"]
                rust_events = [e for e in rs_trace["trace_events"] if e.get("source") == "rust"]
                self.assertGreater(len(rust_events), 0)
                rust_ops = {e["op"] for e in rust_events}
                self.assertIn("rust_job_config", rust_ops)
                self.assertIn("shard_done", rust_ops)
                self.assertGreater(len(rs_trace["shard_profiles"]), 0)

            # 7) 清理轨迹缓存接口验证
            st_before = client.get("/api/modules/data_migrator/diagnostic-settings").json()["diagnostic"]
            self.assertGreaterEqual(st_before["trace_count"], 2)
            r_prune1 = client.delete("/api/modules/data_migrator/diagnostic-traces?keep_latest=1")
            self.assertEqual(r_prune1.status_code, 200)
            self.assertEqual(r_prune1.json()["trace_count"], 1)
            r_prune0 = client.delete("/api/modules/data_migrator/diagnostic-traces?keep_latest=0")
            self.assertEqual(r_prune0.status_code, 200)
            self.assertEqual(r_prune0.json()["trace_count"], 0)

            # 8) 前端契约静态守卫：确保所有新诊断面板与按钮不含 XSS 且已接通 API
            for rel_p, must_have in (
                (("frontend", "view.js"), "openDiagnosticSettingsSheet"),
                (("frontend", "views", "sheets.js"), "openDiagnosticSettingsSheet"),
                (("frontend", "views", "wizard_view.js"), "导出慢/错 (.md)"),
                (("frontend", "views", "history_view.js"), "导出 .jsonl"),
            ):
                with open(os.path.join(_ROOT, *rel_p), "r", encoding="utf-8") as fh:
                    src_js = fh.read()
                self.assertIn(must_have, src_js)

    def test_41_p0_p3_inceptor_boost_planner_index_guard_bridge_and_diag(self) -> None:
        """验证 P0-P3 性能与诊断闭环：宽表 2000 行探查+DDL 分桶兜底、IndexGuard 方言跳过、IPC done 瞬时收口、并发归一化瓶颈判定与 Sidecar 能力."""
        import contextlib
        import io
        import threading
        import time
        import types
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            ctx = app.state.platform_ctx
            base_prof = ctx.connection_hub.require_profile("conn_demo_sqlite")
            for cid_inc in ("conn_inc_wide", "conn_inc_ddl"):
                ctx.connection_hub._profiles[cid_inc] = type(base_prof)(
                    connection_id=cid_inc,
                    name=f"Mock {cid_inc}",
                    db_type="INCEPTOR",
                    driver_track="NATIVE",
                    host="127.0.0.1",
                    port=10000,
                    dbname="ods",
                    default_schema="ods",
                    user="hive",
                    password="",
                )

            # 1) P2: 450 列宽表 DESCRIBE FORMATTED 必须传 max_rows=2000 且不截断末尾 numRows / Num Buckets
            from dataog_plugins.data_migrator.planner import (
                _parse_inceptor_buckets_from_ddl,
                probe_source_table_stats,
            )

            seen_calls: list[tuple[str, int]] = []

            class _WideInceptorConn:
                def execute_query(self, sql: str, max_rows: int = 100):
                    seen_calls.append((sql, max_rows))
                    if sql.upper().startswith("DESCRIBE FORMATTED"):
                        rows = [["# col_name", "data_type", "comment"]]
                        for i in range(450):
                            rows.append([f"col_{i:03d}", "string", ""])
                        rows.extend([
                            ["# Detailed Table Information", "", ""],
                            ["Table Parameters:", "", ""],
                            ["", "numRows", "367432"],
                            ["# Storage Information", "", ""],
                            ["Num Buckets:", "32", ""],
                        ])
                        return rows[:max_rows]
                    return []

            @contextlib.contextmanager
            def _fake_ro_wide(_ctx, _cid, timeout_sec=12):
                _ = timeout_sec
                yield _WideInceptorConn()

            with mock.patch("dataog_plugins.data_migrator.planner.open_readonly_conn", _fake_ro_wide):
                st_wide = probe_source_table_stats(
                    ctx, "conn_inc_wide", "ods", "t_wide_450", columns=[]
                )
            self.assertEqual(st_wide["inceptor_num_buckets"], 32)
            self.assertEqual(st_wide["estimated_rows"], 367432)
            desc_call = next(c for c in seen_calls if c[0].upper().startswith("DESCRIBE FORMATTED"))
            self.assertGreaterEqual(desc_call[1], 2000)

            # 2) P2: DESCRIBE 未返回分桶时，SHOW CREATE TABLE 兜底解析分桶，且忽略注释/字符串里的干扰字面量
            self.assertEqual(
                _parse_inceptor_buckets_from_ddl(
                    "CREATE TABLE ods.t (\n"
                    "  note STRING COMMENT 'CLUSTERED BY (x) INTO 8 BUCKETS',\n"
                    "  -- CLUSTERED BY (y) INTO 64 BUCKETS\n"
                    "  cust_id STRING\n"
                    ") CLUSTERED BY (cust_id) INTO 16 BUCKETS STORED AS ORC"
                ),
                16,
            )
            self.assertEqual(
                _parse_inceptor_buckets_from_ddl(
                    "CREATE TABLE ods.t_no_bkt (\n"
                    "  note STRING COMMENT 'it\\'s CLUSTERED BY (x) INTO 8 BUCKETS',\n"
                    '  note2 STRING COMMENT "CLUSTERED BY (y) INTO 16 BUCKETS",\n'
                    "  /* CLUSTERED BY (z) INTO 32 BUCKETS */\n"
                    "  id STRING\n"
                    ") STORED AS ORC"
                ),
                0,
            )
            self.assertEqual(
                _parse_inceptor_buckets_from_ddl(
                    "CREATE TABLE ods.t_esc (\n"
                    "  note STRING COMMENT 'a''b CLUSTERED BY (x) INTO 8 BUCKETS'\n"
                    ") /* INTO 99 BUCKETS */ CLUSTERED BY (`id`) INTO 24 BUCKETS STORED AS ORC"
                ),
                24,
            )
            from dataog_plugins.data_migrator.planner import _parse_inceptor_describe_formatted_with_types
            nb_sp, _, _ = _parse_inceptor_describe_formatted_with_types([["Num Buckets :", "16", ""]])
            self.assertEqual(nb_sp, 16)

            seen_ddl_calls: list[tuple[str, int]] = []

            class _DdlBucketInceptorConn:
                def execute_query(self, sql: str, max_rows: int = 100):
                    seen_ddl_calls.append((sql, max_rows))
                    if sql.upper().startswith("DESCRIBE FORMATTED"):
                        return [["# col_name", "data_type", "comment"], ["cust_id", "string", ""]]
                    if sql.upper().startswith("SHOW CREATE TABLE"):
                        return [
                            ["CREATE TABLE `ods`.`t_bkt_ddl` ("],
                            ["  `cust_id` string COMMENT 'INTO 99 BUCKETS'"],
                            [") CLUSTERED BY (`cust_id`) INTO 12 BUCKETS STORED AS HOLODESK"],
                        ]
                    return []

            @contextlib.contextmanager
            def _fake_ro_ddl(_ctx, _cid, timeout_sec=12):
                _ = timeout_sec
                yield _DdlBucketInceptorConn()

            with mock.patch("dataog_plugins.data_migrator.planner.open_readonly_conn", _fake_ro_ddl):
                st_ddl = probe_source_table_stats(
                    ctx, "conn_inc_ddl", "ods", "t_bkt_ddl", columns=[]
                )
            self.assertEqual(st_ddl["inceptor_num_buckets"], 12)
            sct_call = next(c for c in seen_ddl_calls if c[0].upper().startswith("SHOW CREATE TABLE"))
            self.assertGreaterEqual(sct_call[1], 2000)

            # 3) P3: index_guard 对 INCEPTOR / DORIS / STARROCKS 与无 cursor 客户端零建连、零异常跳过
            from dataog_plugins.data_migrator.index_guard import (
                backup_and_drop_secondary_indexes,
                inspect_secondary_indexes,
            )

            self.assertEqual(inspect_secondary_indexes(object(), "INCEPTOR", "ods", "t1"), [])
            self.assertEqual(inspect_secondary_indexes(object(), "PGSQL", "public", "t1"), [])

            for unsup_dt in ("INCEPTOR", "DORIS", "STARROCKS"):
                fake_ctx = types.SimpleNamespace(
                    connection_hub=types.SimpleNamespace(
                        require_profile=lambda _cid, _dt=unsup_dt: types.SimpleNamespace(db_type=_dt)
                    ),
                    store=ctx.store,
                )
                with mock.patch(
                    "dataog_plugins.data_migrator.index_guard.open_writable_conn",
                    side_effect=AssertionError("unsupported dialect must not open writable conn"),
                ):
                    bk = backup_and_drop_secondary_indexes(
                        fake_ctx,
                        connection_id="cid_unsup",
                        schema_name="ods",
                        table_name="t_unsup",
                        job_id="JOB-1",
                    )
                self.assertTrue(bk.get("skipped"))
                self.assertEqual(bk.get("backup_id"), "")
                self.assertEqual(bk.get("dropped_now"), [])
                self.assertIn(unsup_dt, bk.get("skip_reason") or "")

            # 4) P3: diag_tracer 并发归一化瓶颈分析 + decode_ms 追踪（复现生产日志场景不再误报 WRITER_BOUND）
            from dataog_plugins.data_migrator.diag_tracer import JobDiagnosticTracer
            from dataog_plugins.data_migrator.diagnostics import format_diagnostic_report_text

            tr_prod = JobDiagnosticTracer("JOB-PROD-REPLAY", enabled=True, slow_threshold_ms=1000)
            tr_prod.ingest_rust_trace_event(
                {
                    "level": "INFO",
                    "stage": "prepare",
                    "op": "rust_job_config",
                    "duration_ms": 0,
                    "message": "config",
                    "meta": {"pending_shards": 1, "eff_readers": 1, "eff_writers": 12, "fanout_writers": 12},
                },
                table_key="ods.t_big",
            )
            tr_prod.ingest_rust_telemetry_sample(
                {"active_readers": 1, "active_writers": 12, "queue_depth": 0, "buffer_mb": 28.4, "rss_mb": 1615.9, "spill_mb": 0.0}
            )
            tr_prod.ingest_rust_diag_summary(
                {
                    "peak_rss_mb": 1615.9,
                    "peak_buffer_mb": 28.4,
                    "peak_spill_mb": 0.0,
                    "total_spilled_bytes": 0,
                    "total_spill_chunks": 0,
                    "op_stats": [
                        {"stage": "extract", "op": "inceptor_fetch_page", "count": 19, "total_ms": 65413, "max_ms": 4800, "p95_ms": 4500, "rows": 367432, "bytes": 258285000},
                        {"stage": "write", "op": "inceptor_explode_batch", "count": 46, "total_ms": 289872, "max_ms": 11000, "p95_ms": 9200, "rows": 367432, "bytes": 249790000},
                    ],
                    "shard_profiles": [
                        {
                            "shard_idx": 0,
                            "label": "单流全表",
                            "status": "done",
                            "elapsed_ms": 214413,
                            "read_ms": 65413,
                            "decode_ms": 0,
                            "write_ms": 289872,
                            "commit_ms": 0,
                            "backpressure_wait_ms": 0,
                            "lock_wait_ms": 0,
                            "rows_done": 367432,
                        }
                    ],
                },
                table_key="ods.t_big",
            )
            comp_prod = tr_prod.build_compact_summary(total_elapsed_ms=214413)
            self.assertNotEqual(comp_prod["primary_code"], "WRITER_BOUND")
            self.assertEqual(comp_prod["primary_code"], "READER_BOUND")

            # 4b) 真正 WRITER_BOUND（存在反压或溢出）必须仍精准识别
            tr_wb = JobDiagnosticTracer("JOB-WB", enabled=True, slow_threshold_ms=1000)
            tr_wb.ingest_rust_trace_event(
                {
                    "level": "INFO",
                    "stage": "prepare",
                    "op": "rust_job_config",
                    "duration_ms": 0,
                    "meta": {"pending_shards": 1, "eff_readers": 1, "eff_writers": 8, "fanout_writers": 8},
                }
            )
            tr_wb.ingest_rust_diag_summary(
                {
                    "total_spill_chunks": 6,
                    "total_spilled_bytes": 96 * 1024 * 1024,
                    "shard_profiles": [
                        {"shard_idx": 0, "status": "done", "elapsed_ms": 50000, "read_ms": 8000, "write_ms": 240000, "backpressure_wait_ms": 18000, "rows_done": 100000}
                    ],
                }
            )
            comp_wb = tr_wb.build_compact_summary(total_elapsed_ms=50000)
            self.assertEqual(comp_wb["primary_code"], "WRITER_BOUND")

            # 4c) DECODE_CPU_BOUND 与文本/Markdown 报告展示 decode_ms
            tr_dec = JobDiagnosticTracer("JOB-DEC", enabled=True, slow_threshold_ms=1000)
            tr_dec.ingest_rust_diag_summary(
                {
                    "shard_profiles": [
                        {
                            "shard_idx": 0,
                            "table_key": "ods.t_v5",
                            "label": "分片0",
                            "status": "done",
                            "elapsed_ms": 200000,
                            "read_ms": 175000,
                            "decode_ms": 118000,
                            "write_ms": 25000,
                            "rows_done": 367432,
                        }
                    ]
                },
                table_key="ods.t_v5",
            )
            comp_dec = tr_dec.build_compact_summary(total_elapsed_ms=200000)
            self.assertEqual(comp_dec["phase_ms"]["decode_ms"], 118000)
            self.assertIn("DECODE_CPU_BOUND", [f["code"] for f in comp_dec["findings"]])
            txt_rep = format_diagnostic_report_text(
                {"job_id": "JOB-DEC", "status": "done", "summary": {"diagnostic_summary": comp_dec}},
                format_kind="log",
            )
            md_rep = format_diagnostic_report_text(
                {"job_id": "JOB-DEC", "status": "done", "summary": {"diagnostic_summary": comp_dec}},
                format_kind="md",
            )
            self.assertIn("decode=118000ms", txt_rep)
            self.assertIn("解码 118,000", md_rep)

            # 4d) 多读并发下 DECODE_CPU_BOUND 必须按 eff_r_conc 归一化，避免 8 路 × 400ms=3200ms 在 10s 作业中误报或输出 >100%
            tr_dec_multi = JobDiagnosticTracer("JOB-DEC-MULTI", enabled=True, slow_threshold_ms=1000)
            tr_dec_multi.ingest_rust_trace_event(
                {
                    "level": "INFO",
                    "stage": "prepare",
                    "op": "rust_job_config",
                    "duration_ms": 0,
                    "meta": {"pending_shards": 8, "eff_readers": 8, "eff_writers": 8, "fanout_writers": 1},
                }
            )
            tr_dec_multi.ingest_rust_diag_summary(
                {
                    "shard_profiles": [
                        {"shard_idx": i, "status": "done", "elapsed_ms": 10000, "read_ms": 9000, "decode_ms": 400, "write_ms": 3000, "rows_done": 10000}
                        for i in range(8)
                    ]
                }
            )
            comp_dec_multi = tr_dec_multi.build_compact_summary(total_elapsed_ms=10000)
            self.assertNotIn("DECODE_CPU_BOUND", [f["code"] for f in comp_dec_multi["findings"]])

            # 4e) 4 分片 fanout=1 (eff_writers=16) 实际最大写并发为 4 而非 16，真正写瓶颈不被误稀释
            tr_4sh = JobDiagnosticTracer("JOB-4SH", enabled=True, slow_threshold_ms=1000)
            tr_4sh.ingest_rust_trace_event(
                {
                    "level": "INFO",
                    "stage": "prepare",
                    "op": "rust_job_config",
                    "duration_ms": 0,
                    "meta": {"pending_shards": 4, "eff_readers": 4, "eff_writers": 16, "fanout_writers": 1},
                }
            )
            tr_4sh.ingest_rust_diag_summary(
                {
                    "shard_profiles": [
                        {"shard_idx": i, "status": "done", "elapsed_ms": 10000, "read_ms": 2000, "write_ms": 8000, "rows_done": 5000}
                        for i in range(4)
                    ]
                }
            )
            comp_4sh = tr_4sh.build_compact_summary(total_elapsed_ms=10000)
            self.assertEqual(comp_4sh["primary_code"], "WRITER_BOUND")

            # 5) P1-B: sidecar_bridge 收到 done 后立刻关闭 proc.stdin 并 break，不阻塞等待僵死管道
            from dataog_plugins.data_migrator.sidecar_bridge import run_sidecar_ipc_job

            class _FakeStdin:
                def __init__(self, on_close_evt):
                    self.closed = False
                    self._evt = on_close_evt

                def write(self, _s: str) -> int:
                    return len(_s)

                def flush(self) -> None:
                    pass

                def close(self) -> None:
                    self.closed = True
                    self._evt.set()

            class _SlowAfterDoneStdout:
                def __init__(self):
                    self.closed = False
                    self._yielded = False

                def __iter__(self):
                    return self

                def __next__(self) -> str:
                    if not self._yielded:
                        self._yielded = True
                        return '{"event":"done","ok":true,"rows_done":42}\n'
                    # 若 bridge 未在收到 done 后立刻 break，这里会休眠 5 秒导致测试失败！
                    time.sleep(5.0)
                    raise StopIteration

                def close(self) -> None:
                    self.closed = True

            stdin_closed_evt = threading.Event()
            fake_proc = types.SimpleNamespace(
                stdin=_FakeStdin(stdin_closed_evt),
                stdout=_SlowAfterDoneStdout(),
                stderr=io.StringIO(""),
                poll=lambda: 0 if stdin_closed_evt.is_set() else None,
                wait=lambda timeout=None: (stdin_closed_evt.wait(timeout=timeout), 0)[1],
                terminate=lambda: stdin_closed_evt.set(),
                kill=lambda: stdin_closed_evt.set(),
            )
            t0_ipc = time.perf_counter()
            with mock.patch("dataog_plugins.data_migrator.sidecar_bridge.subprocess.Popen", return_value=fake_proc):
                res_ipc = run_sidecar_ipc_job("/fake/sidecar", {"job_id": "J1"})
            dt_ipc = time.perf_counter() - t0_ipc
            self.assertTrue(res_ipc.get("ok"))
            self.assertEqual(res_ipc.get("rows_done"), 42)
            self.assertTrue(stdin_closed_evt.is_set())
            self.assertLess(dt_ipc, 1.5, f"sidecar_bridge should break & close stdin immediately on done, took {dt_ipc:.2f}s")

            # 6) 若本机已编译 Rust Sidecar，校验新能力标记与旧契约并存
            from dataog_plugins.data_migrator.sidecar_bridge import probe_sidecar_status

            sc_st = probe_sidecar_status(ctx.store, force_refresh=True)
            if sc_st.get("available"):
                feats = set((sc_st.get("capabilities") or {}).get("features") or [])
                self.assertIn("inceptor_zero_ast_legacy_rows_fetch", feats)
                self.assertIn("inceptor_v16_parallel_pool", feats)
                self.assertIn("inceptor_v12_staggered_partition_guard", feats)
                self.assertIn("csv_zero_parse_dws_copy", feats)
                self.assertIn("csv_multicore_transcode_import", feats)

    def test_42_csv_inspect_upload_security_smart_match_and_sqlite_e2e(self) -> None:
        """全面验证 CSV 高速导入基础闭环：UTF-8 BOM/GB18030/Gzip TSV/无表头探查、前导零与金融小数保护、
        托管上传零路径泄露、中文表头按注释智能配对与按列序映射、写锁拦截、SQLite 端到端导入（Rust + Python）、
        方案保存复跑与目标行数验收及 SHA-256 防篡改回执。"""
        import gzip
        import types

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            ctx = app.state.platform_ctx
            priv_dir = os.path.dirname(os.path.abspath(str(ctx.store.private_db_path)))

            # 1) UTF-8 BOM + 多行引号 + 前导零编码 + 高精度金融小数探查
            p_utf8 = os.path.join(tmp, "orders_2026.csv")
            csv_utf8 = (
                "acct_code,cust_name,mobile,amt,biz_dt,memo\r\n"
                "0012345,张三,13812348899,98765432101234.5678,2026-12-22,\"第一行\n第二行\"\r\n"
                "0098765,李四,13900001111,120.00,2026-12-22,\"含,逗号\"\r\n"
                "0000001,王五,13722223333,,2026-12-22,normal\r\n"
            )
            with open(p_utf8, "wb") as f:
                f.write(b"\xef\xbb\xbf" + csv_utf8.encode("utf-8"))

            r_insp = client.post("/api/modules/data_migrator/csv/inspect", json={"file_path": p_utf8})
            self.assertEqual(r_insp.status_code, 200, r_insp.text)
            c_info = r_insp.json()["csv"]
            self.assertEqual(c_info["encoding"], "utf-8-sig")
            self.assertEqual(c_info["delimiter"], ",")
            self.assertTrue(c_info["has_header"])
            self.assertTrue(c_info["multiline_quoted"])
            self.assertEqual(c_info["column_count"], 6)
            col_types = {c["column_name"]: c["data_type"] for c in c_info["columns"]}
            # 前导零编号严禁误判为整数！高精度金额必须保持 DECIMAL！
            self.assertTrue(col_types["acct_code"].startswith("VARCHAR"), col_types)
            self.assertTrue(col_types["amt"].startswith("DECIMAL"), col_types)
            self.assertEqual(col_types["biz_dt"], "DATE")

            # 2) GB18030 中文 + 竖线分隔符 + NULL 令牌探查
            p_gbk = os.path.join(tmp, "cn_pipe.csv")
            gbk_txt = "客户编号|客户姓名|手机号|金额\nC001|赵六|13611112222|500.25\nC002|钱七|13533334444|NULL\n"
            with open(p_gbk, "wb") as f:
                f.write(gbk_txt.encode("gb18030"))
            r_gbk = client.post("/api/modules/data_migrator/csv/inspect", json={"file_path": p_gbk})
            self.assertEqual(r_gbk.status_code, 200, r_gbk.text)
            g_info = r_gbk.json()["csv"]
            self.assertEqual(g_info["encoding"], "gb18030")
            self.assertEqual(g_info["delimiter"], "|")
            self.assertEqual([c["column_name"] for c in g_info["columns"]], ["客户编号", "客户姓名", "手机号", "金额"])
            self.assertIsNone(g_info["sample_rows"][1][3])

            # 3) Gzip 压缩 TSV + skip_rows=2 + 无表头模式探查
            p_gz = os.path.join(tmp, "dump_nohdr.tsv.gz")
            with gzip.open(p_gz, "wb") as gz:
                gz.write(b"# banner 1\n# banner 2\n101\tAlpha\t12.5\n102\tBeta\t99.0\n")
            r_gz = client.post(
                "/api/modules/data_migrator/csv/inspect",
                json={"file_path": p_gz, "skip_rows": 2, "has_header": False},
            )
            self.assertEqual(r_gz.status_code, 200, r_gz.text)
            gz_info = r_gz.json()["csv"]
            self.assertEqual(gz_info["compression"], "gzip")
            self.assertEqual(gz_info["delimiter"], "\t")
            self.assertFalse(gz_info["has_header"])
            self.assertEqual([c["column_name"] for c in gz_info["columns"]], ["col_1", "col_2", "col_3"])
            self.assertEqual(len(gz_info["sample_rows"]), 2)

            # 4) 托管流式上传 -> 不透明 @csv_upload: 令牌，严禁泄露 Layer 2 物理目录路径！
            r_up = self._asgi_multipart_post(
                app,
                "/api/modules/data_migrator/csv/upload",
                "file",
                "secret_batch.csv",
                b"\xef\xbb\xbf" + csv_utf8.encode("utf-8"),
            )
            self.assertEqual(r_up.status_code, 200, r_up.text)
            up_body = r_up.json()
            tok = up_body["upload_token"]
            self.assertTrue(tok.startswith("@csv_upload:"))
            self.assertNotIn(priv_dir, r_up.text)

            r_insp_tok = client.post("/api/modules/data_migrator/csv/inspect", json={"file_path": tok})
            self.assertEqual(r_insp_tok.status_code, 200, r_insp_tok.text)
            self.assertNotIn(priv_dir, r_insp_tok.text)
            self.assertEqual(r_insp_tok.json()["csv"]["display_name"], "secret_batch.csv")

            # 5) 准备 SQLite 目标库与带中文注释的目标表元数据，校验中文 CSV 表头智能配对与按列序映射
            tgt_db = os.path.join(tmp, "csv_tgt.sqlite3")
            with contextlib.closing(sqlite3.connect(tgt_db)) as conn:
                conn.execute(
                    """
                    CREATE TABLE target_cust (
                        cust_no TEXT PRIMARY KEY,
                        full_name TEXT NOT NULL,
                        phone_no TEXT,
                        tx_amt REAL,
                        batch_dt TEXT NOT NULL
                    )
                    """
                )
                conn.commit()
            ctx.connection_hub._profiles["csv_sq_tgt"] = types.SimpleNamespace(
                connection_id="csv_sq_tgt",
                name="CSV目标SQLite",
                db_type="SQLITE",
                driver_track="NATIVE",
                host="",
                port=0,
                sqlite_path=tgt_db,
                dbname=tgt_db,
                default_schema="main",
            )
            orig_get_meta = ctx.metadata_hub.get_table_metadata
            orig_ro = ctx.connection_hub.readonly_session

            def _fake_meta(cid: str, sch: str, tbl: str):
                if cid == "csv_sq_tgt" and tbl == "target_cust":
                    return {
                        "columns": [
                            {"column_name": "cust_no", "data_type": "TEXT", "column_comment": "客户编号", "is_primary_key": True, "is_not_null": True},
                            {"column_name": "full_name", "data_type": "TEXT", "column_comment": "客户姓名", "is_primary_key": False, "is_not_null": True},
                            {"column_name": "phone_no", "data_type": "TEXT", "column_comment": "手机号", "is_primary_key": False, "is_not_null": False},
                            {"column_name": "tx_amt", "data_type": "REAL", "column_comment": "金额", "is_primary_key": False, "is_not_null": False},
                            {"column_name": "batch_dt", "data_type": "TEXT", "column_comment": "批次日期", "is_primary_key": False, "is_not_null": True},
                        ],
                        "primary_keys": ["cust_no"],
                    }
                return orig_get_meta(cid, sch, tbl)

            @contextlib.contextmanager
            def _sq_ro(cid: str, timeout_sec: int = 12):
                _ = timeout_sec
                if cid == "csv_sq_tgt":
                    c = sqlite3.connect(f"file:{tgt_db}?mode=ro", uri=True, timeout=10.0)
                    try:
                        yield c
                    finally:
                        c.close()
                else:
                    with orig_ro(cid, timeout_sec=timeout_sec) as c:
                        yield c

            ctx.metadata_hub.get_table_metadata = _fake_meta
            ctx.connection_hub.readonly_session = _sq_ro
            try:
                # 5a) 中文 CSV 表头自动按目标表注释精准配对！
                r_sm = client.post(
                    "/api/modules/data_migrator/csv/smart-match",
                    json={
                        "file_path": p_gbk,
                        "tgt_conn_id": "csv_sq_tgt",
                        "tgt_schema": "main",
                        "tgt_table": "target_cust",
                        "mode": "smart",
                    },
                )
                self.assertEqual(r_sm.status_code, 200, r_sm.text)
                sm_d = r_sm.json()
                self.assertEqual(sm_d["matched_count"], 4)
                paired_map = {m["source_column"]: m["target_column"] for m in sm_d["column_mappings"] if m["keep"]}
                self.assertEqual(
                    paired_map,
                    {"客户编号": "cust_no", "客户姓名": "full_name", "手机号": "phone_no", "金额": "tx_amt"},
                )

                # 5b) 按列序映射无表头 Gzip TSV
                r_pos = client.post(
                    "/api/modules/data_migrator/csv/smart-match",
                    json={
                        "file_path": p_gz,
                        "csv_options": {"skip_rows": 2, "has_header": False},
                        "tgt_conn_id": "csv_sq_tgt",
                        "tgt_schema": "main",
                        "tgt_table": "target_cust",
                        "mode": "positional",
                    },
                )
                self.assertEqual(r_pos.status_code, 200, r_pos.text)
                pos_map = {m["source_column"]: m["target_column"] for m in r_pos.json()["column_mappings"] if m["keep"]}
                self.assertEqual(pos_map, {"col_1": "cust_no", "col_2": "full_name", "col_3": "phone_no"})

                # 6) 写锁默认阻断 CSV 导入（403 + 审计）
                r_blk = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "csv_import",
                        "tgt_conn_id": "csv_sq_tgt",
                        "write_mode": "append",
                        "run_sync": True,
                        "tables": [{"csv_path": p_gbk, "tgt_schema": "main", "tgt_table": "target_cust"}],
                    },
                )
                self.assertEqual(r_blk.status_code, 403)

                # 解锁目标库，校验 preflight 识别缺失必填列 batch_dt
                client.put("/api/modules/data_migrator/guards/csv_sq_tgt", json={"env_tier": "DEV", "write_locked": False})
                r_pf = client.post(
                    "/api/modules/data_migrator/preflight",
                    json={
                        "job_mode": "csv_import",
                        "tgt_conn_id": "csv_sq_tgt",
                        "write_mode": "truncate",
                        "variables": {"biz_date": "20261222"},
                        "tables": [{"csv_path": p_gbk, "tgt_schema": "main", "tgt_table": "target_cust"}],
                    },
                )
                self.assertEqual(r_pf.status_code, 200, r_pf.text)
                t0 = r_pf.json()["tables"][0]
                self.assertEqual([c["column_name"] for c in t0["missing_required_target_cols"]], ["batch_dt"])

                # 7) 补齐常量列 batch_dt='${biz_date}' + 手机脱敏，分别跑 Rust Sidecar 与 Python 内置通道
                col_maps = [
                    {**m, "mask_rule": "phone" if m["target_column"] == "phone_no" else "none"}
                    for m in sm_d["column_mappings"]
                ]
                for engine_on, expected_batch in ((True, "20261222"), (False, "20261223")):
                    client.put("/api/modules/data_migrator/sidecar", json={"enabled": engine_on})
                    r_run = client.post(
                        "/api/modules/data_migrator/jobs/start",
                        json={
                            "job_mode": "csv_import",
                            "tgt_conn_id": "csv_sq_tgt",
                            "write_mode": "truncate",
                            "variables": {"biz_date": expected_batch},
                            "run_sync": True,
                            "tables": [
                                {
                                    "csv_path": p_gbk,
                                    "tgt_schema": "main",
                                    "tgt_table": "target_cust",
                                    "auto_create_target": False,
                                    "column_mappings": col_maps,
                                    "derived_columns": [
                                        {"target_column": "batch_dt", "expr": "'${biz_date}'", "target_type": "TEXT", "keep": True}
                                    ],
                                }
                            ],
                        },
                    )
                    self.assertEqual(r_run.status_code, 200, r_run.text)
                    job = r_run.json()["job"]
                    self.assertEqual(job["status"], "done", job)
                    self.assertEqual(job["rows_done"], 2)
                    self.assertEqual(job["receipt"]["action_type"], "csv_import")
                    self.assertTrue(job["receipt"]["digest_valid"])
                    self.assertNotIn(priv_dir, r_run.text)

                    with contextlib.closing(sqlite3.connect(tgt_db)) as conn:
                        rows = conn.execute(
                            "SELECT cust_no, full_name, phone_no, tx_amt, batch_dt FROM target_cust ORDER BY cust_no"
                        ).fetchall()
                    self.assertEqual(
                        rows,
                        [
                            ("C001", "赵六", "136****2222", 500.25, expected_batch),
                            ("C002", "钱七", "135****4444", None, expected_batch),
                        ],
                    )

                    # 8) 目标表行数一键验收
                    r_rec = client.post("/api/modules/data_migrator/reconcile", json={"job_id": job["job_id"]})
                    self.assertEqual(r_rec.status_code, 200, r_rec.text)
                    self.assertTrue(r_rec.json()["matched"], r_rec.json())
                    self.assertEqual(r_rec.json()["tables"][0]["target_rows"], 2)

                # 9) 保存为 CSV 导入方案、列表读取与一键复跑
                r_save = client.post(
                    "/api/modules/data_migrator/plans",
                    json={
                        "name": "每日客户CSV导入",
                        "job_mode": "csv_import",
                        "tgt_conn_id": "csv_sq_tgt",
                        "write_mode": "truncate",
                        "variables": {"biz_date": "20261224"},
                        "tables": [
                            {
                                "src_schema": "csv",
                                "src_table": "cn_pipe.csv",
                                "tgt_schema": "main",
                                "tgt_table": "target_cust",
                                "auto_create_target": False,
                                "csv_path": p_gbk,
                                "csv_options": {"encoding": "gb18030", "delimiter": "|", "file_path": p_gbk},
                                "column_mappings": col_maps,
                                "derived_columns": [
                                    {"target_column": "batch_dt", "expr": "'${biz_date}'", "target_type": "TEXT", "keep": True}
                                ],
                            }
                        ],
                    },
                )
                self.assertEqual(r_save.status_code, 200, r_save.text)
                pid = r_save.json()["item"]["plan_id"]
                self.assertEqual(r_save.json()["item"]["tables"][0]["csv_path"], p_gbk)

                r_rp = client.post(
                    f"/api/modules/data_migrator/plans/{pid}/run",
                    json={"variables": {"biz_date": "20261225"}, "run_sync": True},
                )
                self.assertEqual(r_rp.status_code, 200, r_rp.text)
                self.assertEqual(r_rp.json()["job"]["status"], "done")
                with contextlib.closing(sqlite3.connect(tgt_db)) as conn:
                    got_dt = conn.execute("SELECT DISTINCT batch_dt FROM target_cust").fetchall()
                self.assertEqual(got_dt, [("20261225",)])
            finally:
                ctx.metadata_hub.get_table_metadata = orig_get_meta
                ctx.connection_hub.readonly_session = orig_ro

    def test_43_csv_import_real_tcp_dws_zero_parse_multicore_and_throughput(self) -> None:
        """在 localhost 启动真实华为 DWS (PG v3) 协议服务，端到端压测 Rust Sidecar 零解析并行 COPY
        （50,000 行大 CSV）、多核 GB18030 转码投影脱敏 COPY，以及内置 Python psycopg2 copy_expert 并发回退。"""
        import csv as _csv
        import hashlib
        import io as _io
        import socket
        import struct
        import threading
        import time
        import types

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            ctx = app.state.platform_ctx
            from dataog_plugins.data_migrator.sidecar_bridge import resolve_active_sidecar_binary

            binary = resolve_active_sidecar_binary(ctx.store)
            self.assertIsNotNone(binary, "测试前必须已编译最新 Rust Sidecar 二进制")

            received_lock = threading.Lock()
            received_chunks: list[bytes] = []
            copy_sqls: list[str] = []
            writer_sessions = [0]

            def _send_be(sock: socket.socket, tag: bytes, payload: bytes) -> None:
                sock.sendall(tag + struct.pack("!I", len(payload) + 4) + payload)

            def _recv_exact(sock: socket.socket, n: int) -> bytes:
                buf = bytearray()
                while len(buf) < n:
                    ch = sock.recv(n - len(buf))
                    if not ch:
                        raise EOFError("eof")
                    buf.extend(ch)
                return bytes(buf)

            def _recv_fe(sock: socket.socket) -> tuple[bytes, bytes]:
                hdr = _recv_exact(sock, 5)
                mlen = struct.unpack("!I", hdr[1:5])[0]
                body = _recv_exact(sock, mlen - 4) if mlen > 4 else b""
                return hdr[:1], body

            def _serve_dws(conn: socket.socket) -> None:
                try:
                    raw_len = struct.unpack("!I", _recv_exact(conn, 4))[0]
                    body = _recv_exact(conn, raw_len - 4)
                    if raw_len == 8 and body == b"\x04\xd2\x16\x2f":
                        conn.sendall(b"N")
                        raw_len = struct.unpack("!I", _recv_exact(conn, 4))[0]
                        _recv_exact(conn, raw_len - 4)

                    salt = b"\x05\x06\x07\x08"
                    _send_be(conn, b"R", struct.pack("!i", 5) + salt)
                    ptag, pbody = _recv_fe(conn)
                    assert ptag == b"p"
                    got_pwd = pbody.rstrip(b"\x00").decode("ascii")
                    inner = hashlib.md5(b"dws_passdws_user").hexdigest().encode("ascii")
                    assert got_pwd == "md5" + hashlib.md5(inner + salt).hexdigest()

                    _send_be(conn, b"R", struct.pack("!i", 0))
                    _send_be(conn, b"S", b"client_encoding\x00UTF8\x00")
                    _send_be(conn, b"S", b"server_encoding\x00UTF8\x00")
                    _send_be(conn, b"S", b"standard_conforming_strings\x00on\x00")
                    _send_be(conn, b"K", struct.pack("!ii", 2001, 3002))
                    _send_be(conn, b"Z", b"I")

                    in_tx = False
                    while True:
                        tag, payload = _recv_fe(conn)
                        if tag == b"X":
                            break
                        sql = payload.rstrip(b"\x00").decode("utf-8", errors="replace").strip()
                        u = sql.upper()
                        if "FROM STDIN" in u:
                            with received_lock:
                                copy_sqls.append(sql)
                                writer_sessions[0] += 1
                            n_cols = 4
                            _send_be(conn, b"G", struct.pack("!BH" + "H" * n_cols, 0, n_cols, *([0] * n_cols)))
                            local_buf = bytearray()
                            while True:
                                ctag, cdata = _recv_fe(conn)
                                if ctag == b"d":
                                    local_buf.extend(cdata)
                                elif ctag == b"c":
                                    break
                                elif ctag == b"f":
                                    _send_be(conn, b"E", b"SERROR\x00Maborted\x00\x00")
                                    _send_be(conn, b"Z", b"E")
                                    local_buf.clear()
                                    break
                            if local_buf:
                                with received_lock:
                                    received_chunks.append(bytes(local_buf))
                                _send_be(conn, b"C", b"COPY 0\x00")
                                _send_be(conn, b"Z", b"T" if in_tx else b"I")
                        elif u.startswith("BEGIN"):
                            in_tx = True
                            _send_be(conn, b"C", b"BEGIN\x00")
                            _send_be(conn, b"Z", b"T")
                        elif u.startswith("COMMIT"):
                            in_tx = False
                            _send_be(conn, b"C", b"COMMIT\x00")
                            _send_be(conn, b"Z", b"I")
                        elif u.startswith("ROLLBACK"):
                            in_tx = False
                            _send_be(conn, b"C", b"ROLLBACK\x00")
                            _send_be(conn, b"Z", b"I")
                        else:
                            _send_be(conn, b"C", b"OK\x00")
                            _send_be(conn, b"Z", b"T" if in_tx else b"I")
                except EOFError:
                    pass
                finally:
                    conn.close()

            stop_srv = threading.Event()
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 0))
            srv.listen(64)
            srv.settimeout(0.2)
            dws_port = srv.getsockname()[1]

            def _accept() -> None:
                while not stop_srv.is_set():
                    try:
                        c, _ = srv.accept()
                        threading.Thread(target=_serve_dws, args=(c,), daemon=True).start()
                    except socket.timeout:
                        continue
                    except OSError:
                        break

            ath = threading.Thread(target=_accept, daemon=True)
            ath.start()

            ctx.connection_hub._profiles["mock_dws_tgt"] = types.SimpleNamespace(
                connection_id="mock_dws_tgt",
                name="Mock华为DWS",
                db_type="DWS",
                driver_track="NATIVE",
                host="127.0.0.1",
                port=dws_port,
                dbname="gaussdb",
                default_schema="dw",
                user="dws_user",
                password="dws_pass",
                sslmode="disable",
                sqlite_path="",
                extra_props={},
            )
            client.put("/api/modules/data_migrator/guards/mock_dws_tgt", json={"env_tier": "DEV", "write_locked": False})
            orig_meta = ctx.metadata_hub.get_table_metadata

            def _fake_dws_meta(cid: str, sch: str, tbl: str):
                if cid == "mock_dws_tgt" and tbl == "fact_big_csv":
                    return {
                        "columns": [
                            {"column_name": "id", "data_type": "BIGINT", "is_primary_key": True},
                            {"column_name": "acct_no", "data_type": "VARCHAR(32)"},
                            {"column_name": "amt", "data_type": "NUMERIC(18,2)"},
                            {"column_name": "memo", "data_type": "TEXT"},
                        ],
                        "primary_keys": ["id"],
                    }
                if cid == "mock_dws_tgt" and tbl == "fact_cn_mapped":
                    return {
                        "columns": [
                            {"column_name": "cust_name", "data_type": "VARCHAR(64)", "column_comment": "客户姓名"},
                            {"column_name": "mobile", "data_type": "VARCHAR(32)", "column_comment": "手机号"},
                            {"column_name": "amt", "data_type": "NUMERIC(18,2)", "column_comment": "交易金额"},
                            {"column_name": "biz_dt", "data_type": "CHAR(8)", "column_comment": "业务日期", "is_not_null": True},
                        ],
                        "primary_keys": [],
                    }
                return orig_meta(cid, sch, tbl)

            ctx.metadata_hub.get_table_metadata = _fake_dws_meta
            try:
                # Part A: 50,000 行 (~4.5 MB) UTF-8 CSV -> Rust 零解析并行 COPY 直灌 DWS 压测！
                total_rows_a = 50_000
                p_big = os.path.join(tmp, "dws_50k.csv")
                with open(p_big, "wb") as f:
                    f.write(b"\xef\xbb\xbfid,acct_no,amt,memo\n")
                    lines_buf = []
                    for i in range(1, total_rows_a + 1):
                        if i % 2500 == 0:
                            lines_buf.append(f'{i},000{i:06d},1234.56,"multi\nline""{i}"\n'.encode("utf-8"))
                        elif i % 500 == 0:
                            lines_buf.append(f"{i},000{i:06d},,blank_amt\n".encode("utf-8"))
                        else:
                            lines_buf.append(
                                f"{i},000{i:06d},{i}.50,dws_fast_csv_payload_record_{i:06d}_abcdefghij\n".encode("utf-8")
                            )
                        if len(lines_buf) >= 2000:
                            f.write(b"".join(lines_buf))
                            lines_buf.clear()
                    if lines_buf:
                        f.write(b"".join(lines_buf))

                r_pf_a = client.post(
                    "/api/modules/data_migrator/preflight",
                    json={
                        "job_mode": "csv_import",
                        "tgt_conn_id": "mock_dws_tgt",
                        "perf_preset": "turbo",
                        "tables": [{"csv_path": p_big, "tgt_schema": "dw", "tgt_table": "fact_big_csv"}],
                    },
                )
                self.assertEqual(r_pf_a.status_code, 200, r_pf_a.text)
                t_pf_a = r_pf_a.json()["tables"][0]
                self.assertTrue(t_pf_a["csv_zero_parse"], t_pf_a)
                self.assertIn("零解析", t_pf_a["highway"]["highway"])

                t0_a = time.perf_counter()
                r_a = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "csv_import",
                        "tgt_conn_id": "mock_dws_tgt",
                        "write_mode": "append",
                        "perf_preset": "turbo",
                        "advanced": {"writer_concurrency": 6, "chunk_bytes_mb": 1, "commit_bytes_mb": 16},
                        "run_sync": True,
                        "tables": [{"csv_path": p_big, "tgt_schema": "dw", "tgt_table": "fact_big_csv"}],
                    },
                )
                dt_a = time.perf_counter() - t0_a
                self.assertEqual(r_a.status_code, 200, r_a.text)
                j_a = r_a.json()["job"]
                self.assertEqual(j_a["status"], "done", j_a)
                self.assertEqual(j_a["rows_done"], total_rows_a)
                self.assertGreaterEqual(writer_sessions[0], 2, "多连接并行 COPY 应启用 >=2 路并发连接")
                self.assertTrue(any("NULL ''" in s for s in copy_sqls), copy_sqls)

                parsed_a = list(_csv.reader(_io.StringIO(b"".join(received_chunks).decode("utf-8"))))
                self.assertEqual(len(parsed_a), total_rows_a)
                ids_seen = {int(r[0]) for r in parsed_a}
                self.assertEqual(len(ids_seen), total_rows_a)
                self.assertLess(dt_a, 8.0, f"50,000 行零解析并发 COPY 到 DWS 应极速完成，实际 {dt_a:.2f}s")

                # Part B: 多核 GB18030 + 竖线分隔 + 列子集重排 + 常量日期列 + 手机号脱敏 -> Rust 多核并行 COPY DWS
                received_chunks.clear()
                copy_sqls.clear()
                writer_sessions[0] = 0
                p_gb = os.path.join(tmp, "dws_gbk_proj.csv")
                with open(p_gb, "wb") as f:
                    rows_gb = ["无关列|交易金额|手机号|客户姓名"]
                    for i in range(1, 2001):
                        rows_gb.append(f"skip_{i}|{i}.25|138{i:08d}|客户{i}")
                    f.write(("\n".join(rows_gb) + "\n").encode("gb18030"))

                r_b = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "csv_import",
                        "tgt_conn_id": "mock_dws_tgt",
                        "write_mode": "append",
                        "perf_preset": "balanced",
                        "variables": {"biz_date": "20261222"},
                        "run_sync": True,
                        "tables": [
                            {
                                "csv_path": p_gb,
                                "tgt_schema": "dw",
                                "tgt_table": "fact_cn_mapped",
                                "column_mappings": [
                                    {"source_column": "客户姓名", "target_column": "cust_name", "keep": True, "mask_rule": "none"},
                                    {"source_column": "手机号", "target_column": "mobile", "keep": True, "mask_rule": "phone"},
                                    {"source_column": "交易金额", "target_column": "amt", "keep": True, "mask_rule": "none"},
                                ],
                                "derived_columns": [
                                    {"target_column": "biz_dt", "expr": "'${biz_date}'", "target_type": "CHAR(8)", "keep": True}
                                ],
                            }
                        ],
                    },
                )
                self.assertEqual(r_b.status_code, 200, r_b.text)
                j_b = r_b.json()["job"]
                self.assertEqual(j_b["status"], "done", j_b)
                self.assertEqual(j_b["rows_done"], 2000)
                parsed_b = list(_csv.reader(_io.StringIO(b"".join(received_chunks).decode("utf-8"))))
                self.assertEqual(len(parsed_b), 2000)
                # 校验 COPY 列清单与数据列精准对齐（amt, mobile, cust_name, biz_dt）
                self.assertTrue(
                    any('"amt", "mobile", "cust_name", "biz_dt"' in s for s in copy_sqls),
                    copy_sqls,
                )
                row_map_b = {r[2]: r for r in parsed_b}
                self.assertEqual(row_map_b["客户1"], ["1.25", "138****0001", "客户1", "20261222"])
                self.assertEqual(row_map_b["客户2000"], ["2000.25", "138****2000", "客户2000", "20261222"])

                # Part C: 关闭 Sidecar，验证 Python 内置并行 psycopg2 copy_expert 通道直连 Mock DWS
                try:
                    import psycopg2
                    has_pg2 = True
                except Exception:
                    psycopg2 = None  # type: ignore[assignment]
                    has_pg2 = False
                if has_pg2:
                    received_chunks.clear()
                    client.put("/api/modules/data_migrator/sidecar", json={"enabled": False})
                    orig_sess = getattr(ctx.connection_hub, "session", None)

                    @contextlib.contextmanager
                    def _pg2_session(cid: str, timeout_sec: int = 30):
                        _ = (cid, timeout_sec)
                        c = psycopg2.connect(
                            host="127.0.0.1",
                            port=dws_port,
                            dbname="gaussdb",
                            user="dws_user",
                            password="dws_pass",
                            sslmode="disable",
                        )
                        try:
                            yield c
                        finally:
                            c.close()

                    ctx.connection_hub.session = _pg2_session
                    try:
                        r_c = client.post(
                            "/api/modules/data_migrator/jobs/start",
                            json={
                                "job_mode": "csv_import",
                                "tgt_conn_id": "mock_dws_tgt",
                                "write_mode": "append",
                                "perf_preset": "balanced",
                                "variables": {"biz_date": "20261222"},
                                "run_sync": True,
                                "tables": [
                                    {
                                        "csv_path": p_gb,
                                        "tgt_schema": "dw",
                                        "tgt_table": "fact_cn_mapped",
                                        "column_mappings": [
                                            {"source_column": "客户姓名", "target_column": "cust_name", "keep": True, "mask_rule": "none"},
                                            {"source_column": "手机号", "target_column": "mobile", "keep": True, "mask_rule": "phone"},
                                            {"source_column": "交易金额", "target_column": "amt", "keep": True, "mask_rule": "none"},
                                        ],
                                        "derived_columns": [
                                            {"target_column": "biz_dt", "expr": "'${biz_date}'", "target_type": "CHAR(8)", "keep": True}
                                        ],
                                    }
                                ],
                            },
                        )
                        self.assertEqual(r_c.status_code, 200, r_c.text)
                        self.assertEqual(r_c.json()["job"]["status"], "done", r_c.json()["job"])
                        self.assertEqual(r_c.json()["job"]["rows_done"], 2000)
                        parsed_c = list(_csv.reader(_io.StringIO(b"".join(received_chunks).decode("utf-8"))))
                        self.assertEqual(len(parsed_c), 2000)
                    finally:
                        if orig_sess is None:
                            delattr(ctx.connection_hub, "session")
                        else:
                            ctx.connection_hub.session = orig_sess
            finally:
                ctx.metadata_hub.get_table_metadata = orig_meta
                stop_srv.set()
                srv.close()
                ath.join(timeout=2)

    def test_44_csv_import_real_tcp_inceptor_partitioned_stargate_and_contracts(self) -> None:
        """在 localhost 启动真实星环 Inceptor (HiveServer2 Thrift SASL-PLAIN) 协议服务，
        端到端验证 25,000 行 GB18030 中文 CSV 经 Rust Sidecar 多核解析 + 超向量 LATERAL VIEW explode
        并发灌入分区表（含分区键缺失护栏、常量 ${biz_date} 注入、Stargate 20014 自动建分区自愈），
        并守卫全部新增前端源码零 XSS 与 pickLocalFile 字符串契约。"""
        import re
        import socket
        import struct
        import threading
        import time
        import types

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            ctx = app.state.platform_ctx
            from dataog_plugins.data_migrator.sidecar_bridge import resolve_active_sidecar_binary

            binary = resolve_active_sidecar_binary(ctx.store)
            self.assertIsNotNone(binary)

            def _wh(t: int, fid: int) -> bytes:
                return struct.pack(">Bh", t, fid)

            def _wb(b: bytes) -> bytes:
                return struct.pack(">I", len(b)) + b

            def _ok_status() -> bytes:
                return _wh(12, 1) + _wh(8, 1) + struct.pack(">i", 0) + b"\x00"

            def _err_status(code: int, msg: str) -> bytes:
                mb = msg.encode("utf-8")
                return _wh(12, 1) + _wh(8, 1) + struct.pack(">i", 3) + _wh(8, 4) + struct.pack(">i", code) + _wh(11, 5) + _wb(mb) + b"\x00"

            def _pack_reply(method: str, seq: int, body: bytes) -> bytes:
                m = method.encode("utf-8")
                inner = struct.pack(">II", 0x80010002, len(m)) + m + struct.pack(">i", seq) + body + b"\x00"
                return struct.pack(">I", len(inner)) + inner

            def _recv_exact(sock: socket.socket, n: int) -> bytes:
                buf = bytearray()
                while len(buf) < n:
                    ch = sock.recv(n - len(buf))
                    if not ch:
                        raise EOFError("eof")
                    buf.extend(ch)
                return bytes(buf)

            def _extract_thrift_sql(raw: bytes, method_end: int) -> str:
                # ExecuteStatement args: field 1 = TExecuteStatementReq struct -> field 2 = statement (string)
                pos = method_end + 4
                try:
                    # Skip outer args field 1 header (12, 1)
                    if pos + 3 <= len(raw) and raw[pos] == 12:
                        pos += 3
                    while pos < len(raw):
                        ft = raw[pos]
                        if ft == 0:
                            break
                        fid = struct.unpack_from(">H", raw, pos + 1)[0]
                        pos += 3
                        if ft == 12:  # struct (sessionHandle) -> skip until STOP
                            depth = 1
                            while pos < len(raw) and depth > 0:
                                sft = raw[pos]
                                pos += 1
                                if sft == 0:
                                    depth -= 1
                                    continue
                                pos += 2
                                if sft == 12:
                                    depth += 1
                                elif sft == 11:
                                    sl = struct.unpack_from(">I", raw, pos)[0]
                                    pos += 4 + sl
                                elif sft == 8:
                                    pos += 4
                                elif sft == 2:
                                    pos += 1
                                else:
                                    break
                        elif ft == 11:
                            sl = struct.unpack_from(">I", raw, pos)[0]
                            sval = raw[pos + 4 : pos + 4 + sl].decode("utf-8", errors="replace")
                            pos += 4 + sl
                            if fid == 2:
                                return sval
                        elif ft == 2:
                            pos += 1
                        elif ft == 8:
                            pos += 4
                        else:
                            break
                except Exception:
                    pass
                return raw.decode("utf-8", errors="replace")

            sql_lock = threading.Lock()
            executed_sqls: list[str] = []
            added_partitions: set[str] = set()
            stargate_fired = [False]

            def _serve_inc(conn: socket.socket) -> None:
                try:
                    h1 = _recv_exact(conn, 5)
                    _recv_exact(conn, struct.unpack(">BI", h1)[1])
                    h2 = _recv_exact(conn, 5)
                    _recv_exact(conn, struct.unpack(">BI", h2)[1])
                    conn.sendall(struct.pack(">BI", 5, 0))  # SASL_COMPLETE

                    while True:
                        flen = struct.unpack(">I", _recv_exact(conn, 4))[0]
                        raw = _recv_exact(conn, flen)
                        nlen = struct.unpack_from(">I", raw, 4)[0]
                        method = raw[8 : 8 + nlen].decode("utf-8")
                        seq = struct.unpack_from(">i", raw, 8 + nlen)[0]
                        if method == "OpenSession":
                            hid = _wh(11, 1) + _wb(b"1234567890abcdef") + _wh(11, 2) + _wb(b"fedcba0987654321") + b"\x00"
                            sh = _wh(12, 1) + hid + b"\x00"
                            body = _wh(12, 0) + _ok_status() + _wh(8, 2) + struct.pack(">i", 4) + _wh(12, 3) + sh + b"\x00"
                            conn.sendall(_pack_reply(method, seq, body))
                        elif method == "ExecuteStatement":
                            sql = _extract_thrift_sql(raw, 8 + nlen)
                            u = sql.upper()
                            fail_20014 = False
                            with sql_lock:
                                executed_sqls.append(sql)
                                if "ADD IF NOT EXISTS PARTITION" in u or "ADD PARTITION" in u:
                                    added_partitions.add("20261222")
                                elif "INSERT INTO" in u and "20261222" not in added_partitions and not stargate_fired[0]:
                                    stargate_fired[0] = True
                                    fail_20014 = True
                            if fail_20014:
                                body = _wh(12, 0) + _err_status(20014, "COMPILE FAILED: Semantic error: [Error 20014] Partition does not exist") + b"\x00"
                                conn.sendall(_pack_reply(method, seq, body))
                            else:
                                hid = _wh(11, 1) + _wb(b"op1234567890abcd") + _wh(11, 2) + _wb(b"opsec_0987654321") + b"\x00"
                                oph = _wh(12, 1) + hid + _wh(8, 2) + struct.pack(">i", 0) + _wh(2, 3) + b"\x00\x00"
                                body = _wh(12, 0) + _ok_status() + _wh(12, 2) + oph + b"\x00"
                                conn.sendall(_pack_reply(method, seq, body))
                        elif method in ("CloseOperation", "CloseSession"):
                            body = _wh(12, 0) + _ok_status() + b"\x00"
                            conn.sendall(_pack_reply(method, seq, body))
                            if method == "CloseSession":
                                break
                except Exception:
                    pass
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass

            stop_inc = threading.Event()
            inc_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            inc_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            inc_srv.bind(("127.0.0.1", 0))
            inc_port = inc_srv.getsockname()[1]
            inc_srv.listen(32)
            inc_srv.settimeout(0.2)

            def _accept_inc() -> None:
                while not stop_inc.is_set():
                    try:
                        c, _ = inc_srv.accept()
                        threading.Thread(target=_serve_inc, args=(c,), daemon=True).start()
                    except socket.timeout:
                        continue
                    except OSError:
                        break

            ath = threading.Thread(target=_accept_inc, daemon=True)
            ath.start()

            ctx.connection_hub._profiles["mock_inc_tgt"] = types.SimpleNamespace(
                connection_id="mock_inc_tgt",
                name="Mock星环Inceptor",
                db_type="INCEPTOR",
                driver_track="NATIVE",
                host="127.0.0.1",
                port=inc_port,
                dbname="dw_inc",
                default_schema="dw_inc",
                user="hive",
                password="secret",
                auth_mode="LDAP",
                sslmode="prefer",
                sqlite_path="",
                extra_props={},
            )
            client.put("/api/modules/data_migrator/guards/mock_inc_tgt", json={"env_tier": "DEV", "write_locked": False})
            orig_meta = ctx.metadata_hub.get_table_metadata
            orig_ro = ctx.connection_hub.readonly_session

            def _fake_inc_meta(cid: str, sch: str, tbl: str, **kwargs):
                _ = kwargs
                if cid == "mock_inc_tgt" and tbl == "fact_inc_part":
                    return {
                        "columns": [
                            {"column_name": "txn_id", "data_type": "BIGINT", "column_comment": "流水号"},
                            {"column_name": "cust_name", "data_type": "STRING", "column_comment": "客户名称"},
                            {"column_name": "amt", "data_type": "DECIMAL(18,2)", "column_comment": "交易金额"},
                            {"column_name": "extra_note", "data_type": "STRING", "column_comment": "备注"},
                            {"column_name": "dt", "data_type": "STRING", "column_comment": "分区日期"},
                        ],
                        "primary_keys": [],
                        "partition_keys": ["dt"],
                        "raw_ddl": (
                            "CREATE TABLE dw_inc.fact_inc_part (txn_id BIGINT, cust_name STRING, amt DECIMAL(18,2), extra_note STRING) "
                            "PARTITIONED BY (dt STRING) STORED AS HOLODESK"
                        ),
                    }
                return orig_meta(cid, sch, tbl)

            class _FakeIncShowCreateConn:
                def execute_query(self, sql: str, max_rows: int = 5000):
                    _ = max_rows
                    if "SHOW CREATE TABLE" in sql.upper():
                        return [[
                            "CREATE TABLE dw_inc.fact_inc_part (txn_id BIGINT, cust_name STRING, amt DECIMAL(18,2), extra_note STRING) "
                            "PARTITIONED BY (dt STRING) STORED AS HOLODESK"
                        ]]
                    return []

            @contextlib.contextmanager
            def _fake_inc_ro(cid: str, timeout_sec: int = 12):
                _ = timeout_sec
                if cid == "mock_inc_tgt":
                    yield _FakeIncShowCreateConn()
                else:
                    with orig_ro(cid, timeout_sec=timeout_sec) as c:
                        yield c

            ctx.metadata_hub.get_table_metadata = _fake_inc_meta
            ctx.connection_hub.readonly_session = _fake_inc_ro
            try:
                # 1) 生成 25,000 行 (~2.2 MB) GB18030 中文 CSV（不含分区键 dt，模拟企业日常数据文件！）
                total_inc_rows = 25_000
                p_inc = os.path.join(tmp, "inc_25k_gbk.csv")
                with open(p_inc, "wb") as f:
                    f.write("流水号,客户名称,交易金额\n".encode("gb18030"))
                    lines_b = []
                    for i in range(1, total_inc_rows + 1):
                        lines_b.append(f"{i},客户姓名_{i:05d},{i}.88\n".encode("gb18030"))
                        if len(lines_b) >= 2500:
                            f.write(b"".join(lines_b))
                            lines_b.clear()
                    if lines_b:
                        f.write(b"".join(lines_b))

                # 2) Preflight 必须命中中文注释配对、精准检出星环单值分区键 dt 必填护栏，且选定 Rust 超向量高速通道！
                r_pf = client.post(
                    "/api/modules/data_migrator/preflight",
                    json={
                        "job_mode": "csv_import",
                        "tgt_conn_id": "mock_inc_tgt",
                        "perf_preset": "turbo",
                        "variables": {"biz_date": "20261222"},
                        "tables": [{"csv_path": p_inc, "tgt_schema": "dw_inc", "tgt_table": "fact_inc_part"}],
                    },
                )
                self.assertEqual(r_pf.status_code, 200, r_pf.text)
                t_pf = r_pf.json()["tables"][0]
                self.assertEqual(t_pf["target_partition_keys"], ["dt"])
                self.assertIn("超向量", t_pf["highway"]["highway"])
                miss_req = t_pf["missing_required_target_cols"]
                self.assertEqual(len(miss_req), 1)
                self.assertEqual(miss_req[0]["column_name"], "dt")
                self.assertTrue(miss_req[0]["is_partition_key"])
                self.assertEqual(miss_req[0]["suggested_expr"], "'${biz_date}'")

                # 3) 注入分区常量列 dt='${biz_date}'，启动 Rust Sidecar 25,000 行超向量并发写入！
                t0_inc = time.perf_counter()
                r_go = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "csv_import",
                        "tgt_conn_id": "mock_inc_tgt",
                        "write_mode": "append",
                        "perf_preset": "turbo",
                        "advanced": {"writer_concurrency": 6, "chunk_bytes_mb": 2},
                        "variables": {"biz_date": "20261222"},
                        "run_sync": True,
                        "tables": [
                            {
                                "csv_path": p_inc,
                                "tgt_schema": "dw_inc",
                                "tgt_table": "fact_inc_part",
                                "auto_create_target": False,
                                "column_mappings": t_pf["column_mappings"],
                                "derived_columns": [
                                    {"target_column": "dt", "expr": "'${biz_date}'", "target_type": "STRING", "keep": True}
                                ],
                            }
                        ],
                    },
                )
                dt_inc = time.perf_counter() - t0_inc
                self.assertEqual(r_go.status_code, 200, r_go.text)
                j_inc = r_go.json()["job"]
                self.assertEqual(j_inc["status"], "done", j_inc)
                self.assertEqual(j_inc["rows_done"], total_inc_rows)
                self.assertLess(dt_inc, 8.0, f"25,000 行 CSV 超向量导入 Inceptor 应极速完成，实际 {dt_inc:.2f}s")

                # 校验 Stargate 20014 自动触发了 ADD IF NOT EXISTS PARTITION，且写入语句为超向量 LATERAL VIEW explode（极少 RPC 次数）！
                self.assertTrue(
                    any("ADD IF NOT EXISTS PARTITION" in s.upper() and "20261222" in s for s in executed_sqls),
                    "应自动触发 Stargate 20014 ADD PARTITION 自愈",
                )
                insert_sqls = [s for s in executed_sqls if "INSERT INTO" in s.upper()]
                self.assertTrue(insert_sqls, "应发送 INSERT INTO 批量 SQL")
                self.assertTrue(
                    all("LATERAL VIEW" in s.upper() and "EXPLODE" in s.upper() for s in insert_sqls),
                    "应走超向量 LATERAL VIEW explode 通道而非逐行 VALUES",
                )
                self.assertLessEqual(
                    len(insert_sqls),
                    20,
                    f"25,000 行应合并为极少批超向量 RPC（彻底碾压 DBeaver 逐行插入），实际 {len(insert_sqls)} 批",
                )
                self.assertTrue(any("客户姓名_00001" in s for s in insert_sqls), "GB18030 中文应正确转码入库")
            finally:
                ctx.metadata_hub.get_table_metadata = orig_meta
                ctx.connection_hub.readonly_session = orig_ro
                stop_inc.set()
                inc_srv.close()
                ath.join(timeout=2)

            # 4) 前端零 XSS 与 pickLocalFile 字符串参数静态守卫（覆盖全部新增 CSV 前端代码）
            fe_root = os.path.join(_ROOT, "frontend")
            for dirpath, _, filenames in os.walk(fe_root):
                for fn in filenames:
                    if not fn.endswith(".js"):
                        continue
                    fp = os.path.join(dirpath, fn)
                    with open(fp, "r", encoding="utf-8") as fh:
                        src_js = fh.read()
                    code_only = re.sub(r"/\*[\s\S]*?\*/", "", src_js)
                    code_only = re.sub(r"//[^\n]*", "", code_only)
                    for forbidden in (".innerHTML", ".outerHTML", "insertAdjacentHTML", "document.write", "window.alert", "window.confirm", "window.prompt"):
                        self.assertNotIn(forbidden, code_only, f"{fn} 禁止使用 {forbidden}")
                    for m in re.finditer(r"pickLocalFile\s*\(([^)]*)\)", code_only):
                        arg = m.group(1).strip()
                        self.assertFalse(arg.startswith("{"), f"{fn} 中 pickLocalFile 禁止传对象参数: {arg}")

    def test_45_csv_export_preview_sqlite_multitable_custom_sql_split_gzip_masking_and_download(self) -> None:
        """端到端验证高速 CSV 导出与 CSV 导入预览新能力：
        1) 单表/多表/自定义只读 SQL 预览 + ReadOnlySqlGuard 严防 DML/DDL/多语句注入；
        2) SQLite 端到端导出（Rust Sidecar 与 Python 内置通道）：UTF-8 BOM、GB18030、Gzip .csv.gz、
           split_rows 按行分卷且每卷重复表头、列裁剪/重排/别名/脱敏、${biz_date} WHERE 过滤、原子落盘、
           0 行仍提交合法表头文件、SHA-256 回执、托管 /download 单文件与自动 .zip 打包下载（严禁泄露 Layer 2 路径！）；
        3) 方案保存/重载/复跑、历史账本回执与 /csv/preview-mapped 映射落地预览。"""
        import csv as _csv
        import gzip
        import hashlib
        import io as _io
        import types
        import zipfile

        with tempfile.TemporaryDirectory() as tmp:
            app_dir = os.path.join(tmp, "app_data")
            out_root = os.path.join(tmp, "user_exports")
            os.makedirs(app_dir, exist_ok=True)
            os.makedirs(out_root, exist_ok=True)
            app = dev_host.create_dev_app(_ROOT, data_dir=app_dir)
            client = dev_host.DevTestClient(app)
            ctx = app.state.platform_ctx
            priv_dir = os.path.dirname(os.path.abspath(str(ctx.store.private_db_path)))

            # 0) /overview 暴露 native_dialog_supported 布尔字段，且 conn_demo_sqlite 保持写锁状态（导出无需解锁！）
            ov = client.get("/api/modules/data_migrator/overview")
            self.assertEqual(ov.status_code, 200, ov.text)
            ov_data = ov.json()
            self.assertIn("native_dialog_supported", ov_data)
            self.assertIsInstance(ov_data["native_dialog_supported"], bool)
            self.assertTrue(ov_data["connections"][0]["write_locked"])

            # 1) /csv-export/preview：单表、多表、自定义只读 SELECT SQL
            r_pv1 = client.post(
                "/api/modules/data_migrator/csv-export/preview",
                json={
                    "src_conn_id": "conn_demo_sqlite",
                    "source_mode": "tables",
                    "tables": [{"src_schema": "main", "src_table": "dim_customer"}],
                    "csv_export_options": {"encoding": "utf-8-bom", "delimiter": ","},
                },
            )
            self.assertEqual(r_pv1.status_code, 200, r_pv1.text)
            pv1 = r_pv1.json()
            self.assertTrue(pv1["ok"])
            self.assertEqual(len(pv1["tables"]), 1)
            self.assertEqual(pv1["tables"][0]["estimated_rows"], 3)
            self.assertEqual(len(pv1["tables"][0]["sample_rows"]), 3)
            self.assertTrue(pv1["tables"][0]["suggested_filename"].endswith(".csv"))
            self.assertIn("route_mode", pv1["tables"][0]["route"])
            self.assertIn("reason", pv1["tables"][0]["route"])

            r_pv2 = client.post(
                "/api/modules/data_migrator/csv-export/preview",
                json={
                    "src_conn_id": "conn_demo_sqlite",
                    "source_mode": "tables",
                    "tables": [
                        {"src_schema": "main", "src_table": "dim_customer"},
                        {"src_schema": "main", "src_table": "fact_transactions"},
                    ],
                },
            )
            self.assertEqual(r_pv2.status_code, 200, r_pv2.text)
            self.assertEqual(len(r_pv2.json()["tables"]), 2)

            r_pvs = client.post(
                "/api/modules/data_migrator/csv-export/preview",
                json={
                    "src_conn_id": "conn_demo_sqlite",
                    "source_mode": "sql",
                    "source_sql": (
                        "SELECT c.cust_id, c.cust_name, t.tx_amt "
                        "FROM dim_customer c JOIN fact_transactions t ON c.cust_id = t.cust_id "
                        "WHERE t.tx_amt >= 10000 ORDER BY c.cust_id"
                    ),
                },
            )
            self.assertEqual(r_pvs.status_code, 200, r_pvs.text)
            pvs = r_pvs.json()["tables"][0]
            self.assertEqual([c["column_name"] for c in pvs["columns"]], ["cust_id", "cust_name", "tx_amt"])
            self.assertEqual(len(pvs["sample_rows"]), 2)
            self.assertEqual(pvs["sample_rows"][0][0], "C001")

            # ReadOnlySqlGuard 严防 DML / DDL / 多语句注入与危险 WHERE
            for bad_sql in (
                "DELETE FROM dim_customer",
                "DROP TABLE dim_customer",
                "UPDATE dim_customer SET cust_name = 'hack'",
                "INSERT INTO dim_customer VALUES ('X','Y','1','L','2026-01-01')",
                "SELECT * FROM dim_customer; DROP TABLE dim_customer",
            ):
                r_bad = client.post(
                    "/api/modules/data_migrator/csv-export/preview",
                    json={"src_conn_id": "conn_demo_sqlite", "source_mode": "sql", "source_sql": bad_sql},
                )
                self.assertEqual(r_bad.status_code, 400, f"应拦截危险 SQL: {bad_sql} -> {r_bad.status_code} {r_bad.text}")

            r_bad_where = client.post(
                "/api/modules/data_migrator/csv-export/preview",
                json={
                    "src_conn_id": "conn_demo_sqlite",
                    "source_mode": "tables",
                    "tables": [{"src_schema": "main", "src_table": "dim_customer", "where_sql": "1=1; DROP TABLE dim_customer"}],
                },
            )
            self.assertEqual(r_bad_where.status_code, 400, r_bad_where.text)

            # 2) 构建独立 SQLite 源库（2 张表：exp_users 15 行含中文/引号/逗号/NULL/手机号/biz_dt，exp_orders 6 行）
            src_db = os.path.join(tmp, "csv_export_src.sqlite3")
            with contextlib.closing(sqlite3.connect(src_db)) as conn:
                conn.executescript(
                    """
                    CREATE TABLE exp_users (
                        id INTEGER PRIMARY KEY,
                        cust_name TEXT,
                        mobile TEXT,
                        amt REAL,
                        biz_dt TEXT,
                        memo TEXT
                    );
                    CREATE TABLE exp_orders (
                        ord_id TEXT PRIMARY KEY,
                        user_id INTEGER,
                        amount REAL,
                        biz_dt TEXT
                    );
                    """
                )
                user_rows = []
                for i in range(1, 16):
                    dt = "20261223" if i <= 10 else "20261222"
                    nm = f'客户_{i:02d}' if i != 3 else '张三,含"引号"'
                    amt = None if i == 5 else round(i * 100.25, 2)
                    memo = f"备注_{i}" if i != 7 else "第一行\n第二行"
                    user_rows.append((i, nm, f"138{i:08d}", amt, dt, memo))
                conn.executemany("INSERT INTO exp_users VALUES (?, ?, ?, ?, ?, ?)", user_rows)
                conn.executemany(
                    "INSERT INTO exp_orders VALUES (?, ?, ?, ?)",
                    [(f"ORD{i:03d}", i, i * 50.5, "20261223") for i in range(1, 7)],
                )
                conn.commit()

            ctx.connection_hub._profiles["csv_exp_sq"] = types.SimpleNamespace(
                connection_id="csv_exp_sq",
                name="CSV导出源SQLite",
                db_type="SQLITE",
                driver_track="NATIVE",
                host="",
                port=0,
                sqlite_path=src_db,
                dbname=src_db,
                default_schema="main",
            )
            orig_get_meta = ctx.metadata_hub.get_table_metadata
            orig_ro = ctx.connection_hub.readonly_session

            def _fake_exp_meta(cid: str, sch: str, tbl: str):
                if cid == "csv_exp_sq" and tbl == "exp_users":
                    return {
                        "columns": [
                            {"column_name": "id", "data_type": "INTEGER", "is_primary_key": True, "is_not_null": True},
                            {"column_name": "cust_name", "data_type": "TEXT", "is_not_null": False},
                            {"column_name": "mobile", "data_type": "TEXT", "is_not_null": False},
                            {"column_name": "amt", "data_type": "REAL", "is_not_null": False},
                            {"column_name": "biz_dt", "data_type": "TEXT", "is_not_null": False},
                            {"column_name": "memo", "data_type": "TEXT", "is_not_null": False},
                        ],
                        "primary_keys": ["id"],
                    }
                if cid == "csv_exp_sq" and tbl == "exp_orders":
                    return {
                        "columns": [
                            {"column_name": "ord_id", "data_type": "TEXT", "is_primary_key": True, "is_not_null": True},
                            {"column_name": "user_id", "data_type": "INTEGER"},
                            {"column_name": "amount", "data_type": "REAL"},
                            {"column_name": "biz_dt", "data_type": "TEXT"},
                        ],
                        "primary_keys": ["ord_id"],
                    }
                return orig_get_meta(cid, sch, tbl)

            @contextlib.contextmanager
            def _sq_exp_ro(cid: str, timeout_sec: int = 12):
                _ = timeout_sec
                if cid == "csv_exp_sq":
                    c = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=10.0)
                    try:
                        yield c
                    finally:
                        c.close()
                else:
                    with orig_ro(cid, timeout_sec=timeout_sec) as c:
                        yield c

            ctx.metadata_hub.get_table_metadata = _fake_exp_meta
            ctx.connection_hub.readonly_session = _sq_exp_ro
            try:
                # 2a) 本地零拷贝导出（Rust Sidecar）：先校验禁止写入 Layer 2 私有目录的安全拦截，再验证正常本地导出
                r_sec_blk = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "csv_export",
                        "src_conn_id": "csv_exp_sq",
                        "run_sync": True,
                        "csv_export_options": {
                            "output_mode": "local",
                            "output_path": os.path.join(priv_dir, "escape.csv"),
                        },
                        "tables": [{"src_schema": "main", "src_table": "exp_users"}],
                    },
                )
                self.assertEqual(r_sec_blk.status_code, 200, r_sec_blk.text)
                self.assertEqual(r_sec_blk.json()["job"]["status"], "failed")
                self.assertIn("私有目录", r_sec_blk.json()["job"].get("error_msg", ""))

                local_out_dir = os.path.join(out_root, "local_exports")
                os.makedirs(local_out_dir, exist_ok=True)
                local_csv_path = os.path.join(local_out_dir, "users_bom.csv")

                client.put("/api/modules/data_migrator/sidecar", json={"enabled": True})
                r_loc = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "csv_export",
                        "src_conn_id": "csv_exp_sq",
                        "variables": {"biz_date": "20261223"},
                        "run_sync": True,
                        "csv_export_options": {
                            "output_mode": "local",
                            "output_path": local_csv_path,
                            "encoding": "utf-8-bom",
                            "delimiter": ",",
                            "include_header": True,
                            "null_token": "NULL",
                            "line_ending": "lf",
                            "compression": "none",
                            "split_rows": 0,
                            "overwrite_policy": "overwrite",
                        },
                        "tables": [
                            {
                                "src_schema": "main",
                                "src_table": "exp_users",
                                "where_sql": "biz_dt = '${biz_date}'",
                                "column_mappings": [
                                    {"source_column": "cust_name", "target_column": "客户名称", "keep": True, "mask_rule": "none"},
                                    {"source_column": "mobile", "target_column": "手机号", "keep": True, "mask_rule": "phone"},
                                    {"source_column": "amt", "target_column": "交易金额", "keep": True, "mask_rule": "none"},
                                    {"source_column": "memo", "target_column": "备注", "keep": True, "mask_rule": "none"},
                                ],
                            }
                        ],
                    },
                )
                self.assertEqual(r_loc.status_code, 200, r_loc.text)
                j_loc = r_loc.json()["job"]
                self.assertEqual(j_loc["status"], "done", j_loc)
                self.assertEqual(j_loc["rows_done"], 10)
                self.assertEqual(j_loc["receipt"]["action_type"], "csv_export")
                self.assertTrue(j_loc["receipt"]["digest_valid"])
                self.assertEqual(len(j_loc["exported_files"]), 1)
                f0 = j_loc["exported_files"][0]
                self.assertEqual(f0["rows"], 10)
                self.assertTrue(f0["revealable"])
                self.assertEqual(f0["display_path"], os.path.abspath(local_csv_path))
                self.assertNotIn(priv_dir, r_loc.text)

                # 校验原子落盘无残留 .tmp 文件，字节级 UTF-8 BOM、表头、脱敏、多行引号、NULL 与 SHA-256
                self.assertEqual([fn for fn in os.listdir(local_out_dir) if ".tmp." in fn], [])
                with open(local_csv_path, "rb") as fh:
                    raw_bom = fh.read()
                self.assertTrue(raw_bom.startswith(b"\xef\xbb\xbf"))
                self.assertEqual(hashlib.sha256(raw_bom).hexdigest(), f0["sha256"])
                self.assertEqual(len(raw_bom), f0["bytes"])
                parsed_loc = list(_csv.reader(_io.StringIO(raw_bom[3:].decode("utf-8"))))
                self.assertEqual(parsed_loc[0], ["客户名称", "手机号", "交易金额", "备注"])
                self.assertEqual(len(parsed_loc), 11)  # 1 header + 10 data rows
                by_name = {r[0]: r for r in parsed_loc[1:]}
                self.assertEqual(by_name['张三,含"引号"'][1], "138****0003")
                self.assertEqual(by_name["客户_05"][2], "NULL")
                self.assertEqual(by_name["客户_07"][3], "第一行\n第二行")

                # Reconcile 核验导出行数与源库一致
                r_rec = client.post("/api/modules/data_migrator/reconcile", json={"job_id": j_loc["job_id"]})
                self.assertEqual(r_rec.status_code, 200, r_rec.text)
                self.assertTrue(r_rec.json()["matched"], r_rec.json())

                # 2b) 托管模式（Rust Sidecar）：GB18030 + Gzip .csv.gz + split_rows=4（10 行拆 3 卷，每卷重复表头）
                #     + /download 单卷与自动 .zip 打包 + 严防 Layer 2 路径泄露 + 禁止 reveal 托管目录！
                r_mng = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "csv_export",
                        "src_conn_id": "csv_exp_sq",
                        "variables": {"biz_date": "20261223"},
                        "run_sync": True,
                        "csv_export_options": {
                            "output_mode": "managed",
                            "encoding": "gb18030",
                            "delimiter": "|",
                            "include_header": True,
                            "null_token": "",
                            "line_ending": "crlf",
                            "compression": "gzip",
                            "split_rows": 4,
                        },
                        "tables": [
                            {
                                "src_schema": "main",
                                "src_table": "exp_users",
                                "where_sql": "biz_dt = '${biz_date}'",
                                "output_filename": "cn_users_${biz_date}.csv.gz",
                                "column_mappings": [
                                    {"source_column": "id", "target_column": "编号", "keep": True, "mask_rule": "none"},
                                    {"source_column": "cust_name", "target_column": "姓名", "keep": True, "mask_rule": "none"},
                                    {"source_column": "mobile", "target_column": "手机", "keep": True, "mask_rule": "phone"},
                                ],
                            }
                        ],
                    },
                )
                self.assertEqual(r_mng.status_code, 200, r_mng.text)
                self.assertNotIn(priv_dir, r_mng.text)
                j_mng = r_mng.json()["job"]
                self.assertEqual(j_mng["status"], "done", j_mng)
                self.assertEqual(j_mng["rows_done"], 10)
                exp_files = j_mng["exported_files"]
                self.assertEqual(len(exp_files), 3, exp_files)
                self.assertEqual([f["rows"] for f in exp_files], [4, 4, 2])
                for ef in exp_files:
                    self.assertTrue(ef["downloadable"])
                    self.assertFalse(ef["revealable"])
                    self.assertEqual(ef["display_path"], "")
                    self.assertTrue(ef["file_name"].endswith(".csv.gz"), ef["file_name"])

                # 校验 GET /jobs/{id}, GET /receipts, GET /receipts/{id}/download?fmt=json|html|log 均零 Layer 2 路径泄露
                mng_jid = j_mng["job_id"]
                mng_rid = j_mng["receipt"]["receipt_id"]
                for chk_url in (
                    f"/api/modules/data_migrator/jobs/{mng_jid}",
                    "/api/modules/data_migrator/receipts?action_type=csv_export",
                    f"/api/modules/data_migrator/receipts/{mng_rid}/download?fmt=json",
                    f"/api/modules/data_migrator/receipts/{mng_rid}/download?fmt=html",
                    f"/api/modules/data_migrator/receipts/{mng_rid}/download?fmt=log",
                ):
                    r_chk = client.get(chk_url)
                    self.assertEqual(r_chk.status_code, 200, f"{chk_url}: {r_chk.text}")
                    self.assertNotIn(priv_dir, r_chk.text, f"Layer 2 路径严禁出现在 {chk_url}")

                # 禁止 reveal-output 打开托管私有目录（403）
                r_rev_blk = client.post(
                    "/api/modules/data_migrator/csv-export/reveal-output",
                    json={"job_id": mng_jid, "file_index": 0},
                )
                self.assertEqual(r_rev_blk.status_code, 403, r_rev_blk.text)

                # 下载单个分卷 (?part=0)，校验 Gzip + GB18030 + CRLF + SHA-256 + 脱敏
                r_dl0 = client.get(f"/api/modules/data_migrator/jobs/{mng_jid}/csv-export/download?part=0")
                self.assertEqual(r_dl0.status_code, 200)
                self.assertIn("attachment", r_dl0.headers.get("content-disposition", "").lower())
                self.assertEqual(hashlib.sha256(r_dl0.content).hexdigest(), exp_files[0]["sha256"])
                raw_p0 = gzip.decompress(r_dl0.content)
                self.assertIn(b"\r\n", raw_p0)
                txt_p0 = raw_p0.decode("gb18030")
                rows_p0 = list(_csv.reader(_io.StringIO(txt_p0), delimiter="|"))
                self.assertEqual(rows_p0[0], ["编号", "姓名", "手机"])
                self.assertEqual(len(rows_p0), 5)  # header + 4 rows
                self.assertEqual(rows_p0[1][2], "138****0001")

                # 不带 part 下载 -> 自动打包为 .zip 包含全部 3 个 .csv.gz 且每卷均重复表头
                r_dlz = client.get(f"/api/modules/data_migrator/jobs/{mng_jid}/csv-export/download")
                self.assertEqual(r_dlz.status_code, 200)
                self.assertIn(".zip", r_dlz.headers.get("content-disposition", "").lower())
                with zipfile.ZipFile(_io.BytesIO(r_dlz.content), "r") as zf:
                    znames = zf.namelist()
                    self.assertEqual(len(znames), 3, znames)
                    total_zip_rows = 0
                    for zn, ef in zip(znames, exp_files):
                        zb = zf.read(zn)
                        self.assertEqual(hashlib.sha256(zb).hexdigest(), ef["sha256"])
                        p_rows = list(_csv.reader(_io.StringIO(gzip.decompress(zb).decode("gb18030")), delimiter="|"))
                        self.assertEqual(p_rows[0], ["编号", "姓名", "手机"])
                        total_zip_rows += len(p_rows) - 1
                    self.assertEqual(total_zip_rows, 10)

                # 2c) Python 内置回退通道：多表批量导出 + 自定义只读 SQL 导出 + 0 行导出仍提交合法表头文件
                client.put("/api/modules/data_migrator/sidecar", json={"enabled": False})
                r_multi = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "csv_export",
                        "src_conn_id": "csv_exp_sq",
                        "run_sync": True,
                        "csv_export_options": {"output_mode": "managed", "encoding": "utf-8-bom", "compression": "none"},
                        "tables": [
                            {"src_schema": "main", "src_table": "exp_users", "where_sql": "id <= 3"},
                            {"src_schema": "main", "src_table": "exp_orders"},
                        ],
                    },
                )
                self.assertEqual(r_multi.status_code, 200, r_multi.text)
                j_multi = r_multi.json()["job"]
                self.assertEqual(j_multi["status"], "done", j_multi)
                self.assertEqual(j_multi["rows_done"], 9)
                self.assertEqual(len(j_multi["exported_files"]), 2)
                self.assertNotIn(priv_dir, r_multi.text)

                r_sql_job = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "csv_export",
                        "src_conn_id": "csv_exp_sq",
                        "source_mode": "sql",
                        "source_sql": (
                            "SELECT u.id, u.cust_name, o.ord_id, o.amount "
                            "FROM exp_users u JOIN exp_orders o ON u.id = o.user_id "
                            "WHERE o.biz_dt = '${biz_date}' ORDER BY u.id"
                        ),
                        "variables": {"biz_date": "20261223"},
                        "run_sync": True,
                        "csv_export_options": {"output_mode": "managed", "encoding": "utf-8-bom"},
                        "tables": [{"output_filename": "joined_orders.csv"}],
                    },
                )
                self.assertEqual(r_sql_job.status_code, 200, r_sql_job.text)
                j_sql = r_sql_job.json()["job"]
                self.assertEqual(j_sql["status"], "done", j_sql)
                self.assertEqual(j_sql["rows_done"], 6)
                r_sql_dl = client.get(f"/api/modules/data_migrator/jobs/{j_sql['job_id']}/csv-export/download")
                self.assertEqual(r_sql_dl.status_code, 200)
                self.assertTrue(r_sql_dl.content.startswith(b"\xef\xbb\xbf"))
                sql_rows = list(_csv.reader(_io.StringIO(r_sql_dl.content[3:].decode("utf-8"))))
                self.assertEqual(sql_rows[0], ["id", "cust_name", "ord_id", "amount"])
                self.assertEqual(len(sql_rows), 7)

                # 0 行结果仍提交 1 份带 BOM + 表头的合法 CSV 文件，下载不 404
                r_zero = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "csv_export",
                        "src_conn_id": "csv_exp_sq",
                        "run_sync": True,
                        "csv_export_options": {"output_mode": "managed", "encoding": "utf-8-bom", "include_header": True},
                        "tables": [{"src_schema": "main", "src_table": "exp_users", "where_sql": "id < 0"}],
                    },
                )
                self.assertEqual(r_zero.status_code, 200, r_zero.text)
                j_zero = r_zero.json()["job"]
                self.assertEqual(j_zero["status"], "done", j_zero)
                self.assertEqual(j_zero["rows_done"], 0)
                self.assertEqual(len(j_zero["exported_files"]), 1)
                self.assertGreater(j_zero["exported_files"][0]["bytes"], 3)
                r_zero_dl = client.get(f"/api/modules/data_migrator/jobs/{j_zero['job_id']}/csv-export/download")
                self.assertEqual(r_zero_dl.status_code, 200)
                self.assertTrue(r_zero_dl.content.startswith(b"\xef\xbb\xbf"))
                self.assertIn("cust_name", r_zero_dl.content[3:].decode("utf-8"))

                # 3) 方案保存 / 重载 / 一键复跑 + History Wallet 回执校验
                client.put("/api/modules/data_migrator/sidecar", json={"enabled": True})
                r_plan = client.post(
                    "/api/modules/data_migrator/plans",
                    json={
                        "name": "每日用户CSV导出方案",
                        "job_mode": "csv_export",
                        "src_conn_id": "csv_exp_sq",
                        "variables": {"biz_date": "20261223"},
                        "csv_export_options": {
                            "output_mode": "managed",
                            "encoding": "utf-8-bom",
                            "delimiter": ",",
                            "compression": "none",
                        },
                        "tables": [
                            {
                                "src_schema": "main",
                                "src_table": "exp_users",
                                "where_sql": "biz_dt = '${biz_date}'",
                                "output_filename": "daily_users_${biz_date}.csv",
                            }
                        ],
                    },
                )
                self.assertEqual(r_plan.status_code, 200, r_plan.text)
                pid = r_plan.json()["item"]["plan_id"]

                r_plist = client.get("/api/modules/data_migrator/plans")
                self.assertEqual(r_plist.status_code, 200, r_plist.text)
                found_plan = next((p for p in r_plist.json()["items"] if p["plan_id"] == pid), None)
                self.assertIsNotNone(found_plan)
                self.assertEqual(found_plan["job_mode"], "csv_export")
                self.assertEqual(found_plan["csv_export_options"]["encoding"], "utf-8-bom")
                self.assertEqual(found_plan["tables"][0]["where_sql"], "biz_dt = '${biz_date}'")

                # 用 20261222 覆盖复跑（应导出 5 行：id 11..15）
                r_prun = client.post(
                    f"/api/modules/data_migrator/plans/{pid}/run",
                    json={"variables": {"biz_date": "20261222"}, "run_sync": True},
                )
                self.assertEqual(r_prun.status_code, 200, r_prun.text)
                self.assertEqual(r_prun.json()["job"]["status"], "done", r_prun.json()["job"])
                self.assertEqual(r_prun.json()["job"]["rows_done"], 5)

                r_rcps = client.get("/api/modules/data_migrator/receipts?action_type=csv_export")
                self.assertEqual(r_rcps.status_code, 200, r_rcps.text)
                self.assertGreaterEqual(len(r_rcps.json()["items"]), 4)
                self.assertTrue(all(x["digest_valid"] for x in r_rcps.json()["items"]))

                # 4) CSV 导入 Step 2 新端点：POST /csv/preview-mapped（映射 + 脱敏 + 常量列 + 路由解释 + 缺失非空警告）
                sample_imp = os.path.join(tmp, "preview_imp.csv")
                with open(sample_imp, "wb") as fh:
                    fh.write(b"\xef\xbb\xbfcust_id,cust_name,phone_raw\nC101,\xe5\xbc\xa0\xe4\xb8\x89,13812345678\nC102,\xe6\x9d\x8e\xe5\x9b\x9b,13987654321\n")
                r_pm = client.post(
                    "/api/modules/data_migrator/csv/preview-mapped",
                    json={
                        "file_path": sample_imp,
                        "tgt_conn_id": "conn_demo_sqlite",
                        "tgt_schema": "main",
                        "tgt_table": "dim_customer",
                        "write_mode": "append",
                        "variables": {"biz_date": "2026-12-23"},
                        "column_mappings": [
                            {"source_column": "cust_id", "target_column": "cust_id", "keep": True, "mask_rule": "none"},
                            {"source_column": "cust_name", "target_column": "cust_name", "keep": True, "mask_rule": "none"},
                            {"source_column": "phone_raw", "target_column": "id_no", "keep": True, "mask_rule": "phone"},
                        ],
                        "derived_columns": [
                            {"target_column": "open_date", "expr": "'${biz_date}'", "target_type": "TEXT", "keep": True}
                        ],
                        "limit": 5,
                    },
                )
                self.assertEqual(r_pm.status_code, 200, r_pm.text)
                pm = r_pm.json()
                self.assertTrue(pm["ok"])
                self.assertEqual([c["name"] for c in pm["columns"]], ["cust_id", "cust_name", "id_no", "open_date"])
                self.assertEqual(pm["rows"][0], ["C101", "张三", "138****5678", "2026-12-23"])
                self.assertEqual(len(pm["raw_rows"]), 2)
                self.assertIn("route_mode", pm["route"])
                self.assertIn("reason", pm["route"])
                # risk_grade 为 NOT NULL 且未映射，应在 warnings 中给出明确提示
                self.assertTrue(any("risk_grade" in w for w in pm["warnings"]), pm["warnings"])
            finally:
                ctx.metadata_hub.get_table_metadata = orig_get_meta
                ctx.connection_hub.readonly_session = orig_ro

    def test_46_csv_export_real_tcp_dws_copy_stdout_zero_parse_and_transcode(self) -> None:
        """在 localhost 启动真实华为 DWS (PG v3) 协议服务（支持 COPY (...) TO STDOUT），
        端到端压测：
        1) Rust Sidecar 零解析直出 COPY TO STDOUT（50,000 行含中文/多行引号/空值 + UTF-8 BOM + SHA-256）；
        2) Rust Sidecar 多核转码 COPY TO STDOUT（10,000 行 GB18030 + 竖线 + CRLF + 手机脱敏 + split_rows 分卷 + .csv.gz）；
        3) Built-in Python psycopg2 copy_expert 回退（零解析 UTF-8 BOM 与多核转码分卷压缩双通道）。"""
        import csv as _csv
        import gzip
        import hashlib
        import io as _io
        import socket
        import struct
        import threading
        import time
        import types

        with tempfile.TemporaryDirectory() as tmp:
            app_dir = os.path.join(tmp, "app_data")
            out_root = os.path.join(tmp, "dws_exports")
            os.makedirs(app_dir, exist_ok=True)
            os.makedirs(out_root, exist_ok=True)
            app = dev_host.create_dev_app(_ROOT, data_dir=app_dir)
            client = dev_host.DevTestClient(app)
            ctx = app.state.platform_ctx
            from dataog_plugins.data_migrator.sidecar_bridge import probe_sidecar_status, resolve_active_sidecar_binary

            binary = resolve_active_sidecar_binary(ctx.store)
            self.assertIsNotNone(binary, "测试前必须已编译最新 Rust Sidecar v1.8.0 二进制")
            sc_stat = probe_sidecar_status(ctx.store, force_refresh=True)
            feats = set(sc_stat.get("capabilities", {}).get("features") or [])
            self.assertIn("csv_zero_parse_dws_copy_out", feats)
            self.assertIn("csv_multicore_transcode_export", feats)

            copy_sqls: list[str] = []
            copy_lock = threading.Lock()
            dataset_rows = [50_000]

            def _send_be(sock: socket.socket, tag: bytes, payload: bytes) -> None:
                sock.sendall(tag + struct.pack("!I", len(payload) + 4) + payload)

            def _recv_exact(sock: socket.socket, n: int) -> bytes:
                buf = bytearray()
                while len(buf) < n:
                    ch = sock.recv(n - len(buf))
                    if not ch:
                        raise EOFError("eof")
                    buf.extend(ch)
                return bytes(buf)

            def _recv_fe(sock: socket.socket) -> tuple[bytes, bytes]:
                hdr = _recv_exact(sock, 5)
                mlen = struct.unpack("!I", hdr[1:5])[0]
                body = _recv_exact(sock, mlen - 4) if mlen > 4 else b""
                return hdr[:1], body

            def _serve_dws_out(conn: socket.socket) -> None:
                try:
                    raw_len = struct.unpack("!I", _recv_exact(conn, 4))[0]
                    body = _recv_exact(conn, raw_len - 4)
                    if raw_len == 8 and body == b"\x04\xd2\x16\x2f":
                        conn.sendall(b"N")
                        raw_len = struct.unpack("!I", _recv_exact(conn, 4))[0]
                        _recv_exact(conn, raw_len - 4)

                    salt = b"\x09\x08\x07\x06"
                    _send_be(conn, b"R", struct.pack("!i", 5) + salt)
                    ptag, pbody = _recv_fe(conn)
                    assert ptag == b"p"
                    got_pwd = pbody.rstrip(b"\x00").decode("ascii")
                    inner = hashlib.md5(b"dws_passdws_user").hexdigest().encode("ascii")
                    assert got_pwd == "md5" + hashlib.md5(inner + salt).hexdigest()

                    _send_be(conn, b"R", struct.pack("!i", 0))
                    _send_be(conn, b"S", b"client_encoding\x00UTF8\x00")
                    _send_be(conn, b"S", b"server_encoding\x00UTF8\x00")
                    _send_be(conn, b"S", b"standard_conforming_strings\x00on\x00")
                    _send_be(conn, b"K", struct.pack("!ii", 4101, 4102))
                    _send_be(conn, b"Z", b"I")

                    tx = b"I"
                    while True:
                        tag, payload = _recv_fe(conn)
                        if tag == b"X":
                            break
                        sql = payload.rstrip(b"\x00").decode("utf-8", errors="replace").strip()
                        up = sql.upper()
                        if up.startswith("BEGIN"):
                            tx = b"T"
                            _send_be(conn, b"C", b"BEGIN\x00")
                            _send_be(conn, b"Z", tx)
                        elif up.startswith("COMMIT"):
                            tx = b"I"
                            _send_be(conn, b"C", b"COMMIT\x00")
                            _send_be(conn, b"Z", tx)
                        elif up.startswith("ROLLBACK"):
                            tx = b"I"
                            _send_be(conn, b"C", b"ROLLBACK\x00")
                            _send_be(conn, b"Z", tx)
                        elif "TO STDOUT" in up and up.startswith("COPY "):
                            with copy_lock:
                                copy_sqls.append(sql)
                            nrows = dataset_rows[0]
                            use_pg_null = "\\N" in sql
                            null_tok = "\\N" if use_pg_null else ""
                            want_hdr = "HEADER TRUE" in up or "CSV HEADER" in up
                            _send_be(conn, b"H", struct.pack("!BH" + "H" * 5, 0, 5, 0, 0, 0, 0, 0))
                            buf_lines: list[bytes] = []
                            if want_hdr:
                                buf_lines.append(b"id,cust_name,mobile,amt,memo\n")
                            for i in range(1, nrows + 1):
                                if i % 2500 == 0:
                                    buf_lines.append(
                                        f'{i},"客户_{i:06d},含""引号""",138{i:08d},{i}.50,"第一行\n第二行_{i}"\n'.encode("utf-8")
                                    )
                                elif i % 500 == 0:
                                    buf_lines.append(
                                        f"{i},客户_{i:06d},138{i:08d},{null_tok},null_amt_row\n".encode("utf-8")
                                    )
                                else:
                                    buf_lines.append(
                                        f"{i},客户_{i:06d},138{i:08d},{i}.25,dws_export_fast_payload_{i:06d}\n".encode("utf-8")
                                    )
                                if len(buf_lines) >= 1000:
                                    _send_be(conn, b"d", b"".join(buf_lines))
                                    buf_lines.clear()
                            if buf_lines:
                                _send_be(conn, b"d", b"".join(buf_lines))
                            _send_be(conn, b"c", b"")
                            _send_be(conn, b"C", f"COPY {nrows}\x00".encode("ascii"))
                            _send_be(conn, b"Z", tx)
                        else:
                            _send_be(conn, b"C", b"SET\x00" if up.startswith("SET ") else b"OK\x00")
                            _send_be(conn, b"Z", tx)
                except EOFError:
                    pass
                finally:
                    conn.close()

            stop_srv = threading.Event()
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 0))
            srv.listen(32)
            srv.settimeout(0.2)
            dws_port = srv.getsockname()[1]

            def _accept() -> None:
                while not stop_srv.is_set():
                    try:
                        c, _ = srv.accept()
                        threading.Thread(target=_serve_dws_out, args=(c,), daemon=True).start()
                    except socket.timeout:
                        continue
                    except OSError:
                        break

            ath = threading.Thread(target=_accept, daemon=True)
            ath.start()

            ctx.connection_hub._profiles["mock_dws_src"] = types.SimpleNamespace(
                connection_id="mock_dws_src",
                name="Mock华为DWS源库",
                db_type="DWS",
                driver_track="NATIVE",
                host="127.0.0.1",
                port=dws_port,
                dbname="gaussdb",
                default_schema="dw",
                user="dws_user",
                password="dws_pass",
                sslmode="disable",
                sqlite_path="",
                extra_props={},
            )
            orig_meta = ctx.metadata_hub.get_table_metadata
            orig_ro = ctx.connection_hub.readonly_session

            def _fake_dws_meta(cid: str, sch: str, tbl: str):
                if cid == "mock_dws_src" and tbl == "fact_dws_big":
                    return {
                        "columns": [
                            {"column_name": "id", "data_type": "BIGINT", "is_primary_key": True},
                            {"column_name": "cust_name", "data_type": "VARCHAR(64)"},
                            {"column_name": "mobile", "data_type": "VARCHAR(32)"},
                            {"column_name": "amt", "data_type": "NUMERIC(18,2)"},
                            {"column_name": "memo", "data_type": "TEXT"},
                        ],
                        "primary_keys": ["id"],
                    }
                return orig_meta(cid, sch, tbl)

            ctx.metadata_hub.get_table_metadata = _fake_dws_meta
            try:
                # Part A: Rust Sidecar 零解析直出 COPY TO STDOUT — 50,000 行 UTF-8 BOM 压测！
                dataset_rows[0] = 50_000
                out_zp = os.path.join(out_root, "dws_50k_zp.csv")
                client.put("/api/modules/data_migrator/sidecar", json={"enabled": True})

                r_pf_a = client.post(
                    "/api/modules/data_migrator/preflight",
                    json={
                        "job_mode": "csv_export",
                        "src_conn_id": "mock_dws_src",
                        "csv_export_options": {"output_mode": "local", "output_path": out_zp, "encoding": "utf-8-bom"},
                        "tables": [{"src_schema": "dw", "src_table": "fact_dws_big"}],
                    },
                )
                self.assertEqual(r_pf_a.status_code, 200, r_pf_a.text)
                hw_a = r_pf_a.json()["tables"][0]["highway"]
                self.assertEqual(hw_a["route_mode"], "dws_zero_parse_copy_out", hw_a)
                self.assertTrue(hw_a["zero_parse"], hw_a)

                t0_a = time.perf_counter()
                r_a = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "csv_export",
                        "src_conn_id": "mock_dws_src",
                        "perf_preset": "turbo",
                        "run_sync": True,
                        "csv_export_options": {
                            "output_mode": "local",
                            "output_path": out_zp,
                            "encoding": "utf-8-bom",
                            "delimiter": ",",
                            "include_header": True,
                            "null_token": "",
                            "line_ending": "lf",
                            "compression": "none",
                            "split_rows": 0,
                        },
                        "tables": [{"src_schema": "dw", "src_table": "fact_dws_big"}],
                    },
                )
                dt_a = time.perf_counter() - t0_a
                self.assertEqual(r_a.status_code, 200, r_a.text)
                j_a = r_a.json()["job"]
                self.assertEqual(j_a["status"], "done", j_a)
                self.assertEqual(j_a["rows_done"], 50_000)
                self.assertEqual(j_a["route_mode"], "dws_zero_parse_copy_out")
                self.assertLess(dt_a, 8.0, f"50,000 行 DWS 零解析 COPY TO STDOUT 应极速完成，实际 {dt_a:.2f}s")
                self.assertTrue(any("TO STDOUT" in s.upper() for s in copy_sqls), copy_sqls)

                with open(out_zp, "rb") as fh:
                    raw_a = fh.read()
                self.assertTrue(raw_a.startswith(b"\xef\xbb\xbf"))
                self.assertEqual(hashlib.sha256(raw_a).hexdigest(), j_a["exported_files"][0]["sha256"])
                parsed_a = list(_csv.reader(_io.StringIO(raw_a[3:].decode("utf-8"))))
                self.assertEqual(parsed_a[0], ["id", "cust_name", "mobile", "amt", "memo"])
                self.assertEqual(len(parsed_a), 50_001)
                self.assertEqual(parsed_a[1], ["1", "客户_000001", "13800000001", "1.25", "dws_export_fast_payload_000001"])
                self.assertEqual(parsed_a[500][3], "")
                self.assertEqual(parsed_a[2500][1], '客户_002500,含"引号"')
                self.assertEqual(parsed_a[2500][4], "第一行\n第二行_2500")
                self.assertEqual(parsed_a[50_000][0], "50000")

                # Part B: Rust Sidecar 多核转码 COPY TO STDOUT — 10,000 行 GB18030 + 竖线 + CRLF + 手机脱敏 + split_rows=3500 + .csv.gz
                copy_sqls.clear()
                dataset_rows[0] = 10_000
                out_tc = os.path.join(out_root, "dws_10k_tc.csv.gz")
                r_b = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "csv_export",
                        "src_conn_id": "mock_dws_src",
                        "perf_preset": "turbo",
                        "run_sync": True,
                        "csv_export_options": {
                            "output_mode": "local",
                            "output_path": out_tc,
                            "encoding": "gb18030",
                            "delimiter": "|",
                            "include_header": True,
                            "null_token": "NULL",
                            "line_ending": "crlf",
                            "compression": "gzip",
                            "split_rows": 3500,
                        },
                        "tables": [
                            {
                                "src_schema": "dw",
                                "src_table": "fact_dws_big",
                                "column_mappings": [
                                    {"source_column": "id", "target_column": "流水ID", "keep": True, "mask_rule": "none"},
                                    {"source_column": "cust_name", "target_column": "客户名", "keep": True, "mask_rule": "none"},
                                    {"source_column": "mobile", "target_column": "脱敏手机", "keep": True, "mask_rule": "phone"},
                                    {"source_column": "amt", "target_column": "金额", "keep": True, "mask_rule": "none"},
                                    {"source_column": "memo", "target_column": "备注", "keep": True, "mask_rule": "none"},
                                ],
                            }
                        ],
                    },
                )
                self.assertEqual(r_b.status_code, 200, r_b.text)
                j_b = r_b.json()["job"]
                self.assertEqual(j_b["status"], "done", j_b)
                self.assertEqual(j_b["rows_done"], 10_000)
                self.assertEqual(j_b["route_mode"], "dws_transcode_copy_out")
                self.assertEqual([f["rows"] for f in j_b["exported_files"]], [3500, 3500, 3000])

                total_b_rows = 0
                seen_row1 = None
                seen_row500 = None
                for ef in j_b["exported_files"]:
                    fp = ef["display_path"]
                    self.assertTrue(os.path.isfile(fp), fp)
                    with open(fp, "rb") as fh:
                        gz_bytes = fh.read()
                    self.assertEqual(hashlib.sha256(gz_bytes).hexdigest(), ef["sha256"])
                    raw_dec = gzip.decompress(gz_bytes)
                    self.assertIn(b"\r\n", raw_dec)
                    p_rows = list(_csv.reader(_io.StringIO(raw_dec.decode("gb18030")), delimiter="|"))
                    self.assertEqual(p_rows[0], ["流水ID", "客户名", "脱敏手机", "金额", "备注"])
                    total_b_rows += len(p_rows) - 1
                    for r in p_rows[1:]:
                        if r[0] == "1":
                            seen_row1 = r
                        elif r[0] == "500":
                            seen_row500 = r
                self.assertEqual(total_b_rows, 10_000)
                self.assertEqual(seen_row1, ["1", "客户_000001", "138****0001", "1.25", "dws_export_fast_payload_000001"])
                self.assertEqual(seen_row500[3], "NULL")

                # Part C: 关闭 Sidecar，校验 Built-in Python psycopg2 copy_expert 双通道回退（零解析 + 转码分卷压缩）
                try:
                    import psycopg2
                    has_pg2 = True
                except Exception:
                    psycopg2 = None  # type: ignore[assignment]
                    has_pg2 = False
                if has_pg2:
                    client.put("/api/modules/data_migrator/sidecar", json={"enabled": False})

                    @contextlib.contextmanager
                    def _pg2_ro(cid: str, timeout_sec: int = 30):
                        if cid == "mock_dws_src":
                            c = psycopg2.connect(
                                host="127.0.0.1",
                                port=dws_port,
                                dbname="gaussdb",
                                user="dws_user",
                                password="dws_pass",
                                sslmode="disable",
                            )
                            try:
                                yield c
                            finally:
                                c.close()
                        else:
                            with orig_ro(cid, timeout_sec=timeout_sec) as c:
                                yield c

                    ctx.connection_hub.readonly_session = _pg2_ro
                    dataset_rows[0] = 5_000

                    # C1: 内置零解析 COPY TO STDOUT (UTF-8 BOM)
                    out_py_zp = os.path.join(out_root, "py_dws_5k_zp.csv")
                    r_c1 = client.post(
                        "/api/modules/data_migrator/jobs/start",
                        json={
                            "job_mode": "csv_export",
                            "src_conn_id": "mock_dws_src",
                            "run_sync": True,
                            "csv_export_options": {"output_mode": "local", "output_path": out_py_zp, "encoding": "utf-8-bom"},
                            "tables": [{"src_schema": "dw", "src_table": "fact_dws_big"}],
                        },
                    )
                    self.assertEqual(r_c1.status_code, 200, r_c1.text)
                    j_c1 = r_c1.json()["job"]
                    self.assertEqual(j_c1["status"], "done", j_c1)
                    self.assertEqual(j_c1["rows_done"], 5_000)
                    with open(out_py_zp, "rb") as fh:
                        raw_c1 = fh.read()
                    self.assertTrue(raw_c1.startswith(b"\xef\xbb\xbf"))
                    self.assertEqual(hashlib.sha256(raw_c1).hexdigest(), j_c1["exported_files"][0]["sha256"])
                    rows_c1 = list(_csv.reader(_io.StringIO(raw_c1[3:].decode("utf-8"))))
                    self.assertEqual(len(rows_c1), 5_001)
                    self.assertEqual(rows_c1[2500][4], "第一行\n第二行_2500")

                    # C2: 内置转码 COPY TO STDOUT (GB18030 + 脱敏 + split_rows=2000 + .csv.gz)
                    out_py_tc = os.path.join(out_root, "py_dws_5k_tc.csv.gz")
                    r_c2 = client.post(
                        "/api/modules/data_migrator/jobs/start",
                        json={
                            "job_mode": "csv_export",
                            "src_conn_id": "mock_dws_src",
                            "run_sync": True,
                            "csv_export_options": {
                                "output_mode": "local",
                                "output_path": out_py_tc,
                                "encoding": "gb18030",
                                "compression": "gzip",
                                "split_rows": 2000,
                            },
                            "tables": [
                                {
                                    "src_schema": "dw",
                                    "src_table": "fact_dws_big",
                                    "column_mappings": [
                                        {"source_column": "id", "target_column": "id", "keep": True, "mask_rule": "none"},
                                        {"source_column": "cust_name", "target_column": "cust_name", "keep": True, "mask_rule": "none"},
                                        {"source_column": "mobile", "target_column": "mobile", "keep": True, "mask_rule": "phone"},
                                        {"source_column": "amt", "target_column": "amt", "keep": True, "mask_rule": "none"},
                                        {"source_column": "memo", "target_column": "memo", "keep": True, "mask_rule": "none"},
                                    ],
                                }
                            ],
                        },
                    )
                    self.assertEqual(r_c2.status_code, 200, r_c2.text)
                    j_c2 = r_c2.json()["job"]
                    self.assertEqual(j_c2["status"], "done", j_c2)
                    self.assertEqual(j_c2["rows_done"], 5_000)
                    self.assertEqual([f["rows"] for f in j_c2["exported_files"]], [2000, 2000, 1000])
                    with open(j_c2["exported_files"][0]["display_path"], "rb") as fh_c2:
                        raw_c2_p0 = fh_c2.read()
                    p0_rows_c2 = list(_csv.reader(_io.StringIO(gzip.decompress(raw_c2_p0).decode("gb18030"))))
                    self.assertEqual(p0_rows_c2[1][2], "138****0001")
            finally:
                ctx.metadata_hub.get_table_metadata = orig_meta
                ctx.connection_hub.readonly_session = orig_ro
                stop_srv.set()
                srv.close()
                ath.join(timeout=2)

    def test_47_csv_export_real_tcp_inceptor_columnar_and_frontend_contracts(self) -> None:
        """在 localhost 启动真实星环 Inceptor (HS2-V6+ 列式 Thrift SASL-PLAIN) 协议服务，
        端到端验证：
        1) Rust Sidecar 25,000 行列式 FetchResults（含 TColumn.nulls 位图、TBinaryColumn、脱敏、UTF-8 BOM）表导出；
        2) Rust Sidecar 自定义只读 SQL + GetResultSetMetadata 表头自动探测 + GB18030 转码导出；
        3) Built-in Python Inceptor 流式回退导出（表导出 + 自定义 SQL）；
        4) 全部前端 JS/CSS 零 XSS 与 CSV 导入/导出契约静态扫描。"""
        import csv as _csv
        import hashlib
        import io as _io
        import re
        import socket
        import struct
        import threading
        import time
        import types

        with tempfile.TemporaryDirectory() as tmp:
            app_dir = os.path.join(tmp, "app_data")
            out_root = os.path.join(tmp, "inc_exports")
            os.makedirs(app_dir, exist_ok=True)
            os.makedirs(out_root, exist_ok=True)
            app = dev_host.create_dev_app(_ROOT, data_dir=app_dir)
            client = dev_host.DevTestClient(app)
            ctx = app.state.platform_ctx
            from dataog_plugins.data_migrator.sidecar_bridge import resolve_active_sidecar_binary

            binary = resolve_active_sidecar_binary(ctx.store)
            self.assertIsNotNone(binary)

            def _wh(t: int, fid: int) -> bytes:
                return struct.pack(">Bh", t, fid)

            def _wb(b: bytes) -> bytes:
                return struct.pack(">I", len(b)) + b

            def _ok_status() -> bytes:
                return _wh(12, 1) + _wh(8, 1) + struct.pack(">i", 0) + b"\x00"

            def _pack_reply(method: str, seq: int, body: bytes) -> bytes:
                m = method.encode("utf-8")
                inner = struct.pack(">II", 0x80010002, len(m)) + m + struct.pack(">i", seq) + body + b"\x00"
                return struct.pack(">I", len(inner)) + inner

            def _recv_exact(sock: socket.socket, n: int) -> bytes:
                buf = bytearray()
                while len(buf) < n:
                    ch = sock.recv(n - len(buf))
                    if not ch:
                        raise EOFError("eof")
                    buf.extend(ch)
                return bytes(buf)

            total_inc_rows = 25_000
            meta_called = [0]
            meta_lock = threading.Lock()

            def _build_inc_page(offset: int, take: int) -> bytes:
                out = bytearray()
                out += _wh(12, 0) + _ok_status()
                out += _wh(2, 2) + (b"\x01" if offset + take < total_inc_rows else b"\x00")
                out += _wh(12, 3) + _wh(10, 1) + struct.pack(">q", offset)
                out += _wh(15, 2) + bytes([12]) + struct.pack(">I", 0)  # empty legacy rows
                if take == 0:
                    out += _wh(15, 3) + bytes([12]) + struct.pack(">I", 0)
                    out += b"\x00\x00"
                    return bytes(out)

                null_len = (take + 7) // 8
                zero_nulls = bytes(null_len)
                out += _wh(15, 3) + bytes([12]) + struct.pack(">I", 4)

                # Col 0: TI64Column (fid=5) -> id (1..N)
                out += _wh(12, 5) + _wh(15, 1) + bytes([10]) + struct.pack(">I", take)
                out += struct.pack(f">{take}q", *range(offset + 1, offset + take + 1))
                out += _wh(11, 2) + _wb(zero_nulls) + b"\x00\x00"

                # Col 1: TStringColumn (fid=7) -> cust_name, every 5th row (0-based gidx % 5 == 0) is NULL via nulls bitmask
                str_nulls = bytearray(null_len)
                out += _wh(12, 7) + _wh(15, 1) + bytes([11]) + struct.pack(">I", take)
                for r in range(take):
                    gidx = offset + r
                    if gidx % 5 == 0:
                        str_nulls[r // 8] |= 1 << (r % 8)
                        out += _wb(b"")
                    else:
                        val = f'北京,客户"{gidx + 1}"'.encode("utf-8")
                        out += _wb(val)
                out += _wh(11, 2) + _wb(bytes(str_nulls)) + b"\x00\x00"

                # Col 2: TStringColumn (fid=7) -> mobile
                out += _wh(12, 7) + _wh(15, 1) + bytes([11]) + struct.pack(">I", take)
                for r in range(take):
                    row_id = offset + r + 1
                    out += _wb(f"139{row_id:08d}".encode("ascii"))
                out += _wh(11, 2) + _wb(zero_nulls) + b"\x00\x00"

                # Col 3: TBinaryColumn (fid=8) -> raw_bin
                out += _wh(12, 8) + _wh(15, 1) + bytes([11]) + struct.pack(">I", take)
                for r in range(take):
                    out += _wb(b"\xde\xad\xbe\xef" if r % 2 == 0 else b"\x01\x02")
                out += _wh(11, 2) + _wb(zero_nulls) + b"\x00\x00"

                out += b"\x00\x00"
                return bytes(out)

            def _serve_inc_out(conn: socket.socket) -> None:
                try:
                    h1 = _recv_exact(conn, 5)
                    _recv_exact(conn, struct.unpack(">BI", h1)[1])
                    h2 = _recv_exact(conn, 5)
                    _recv_exact(conn, struct.unpack(">BI", h2)[1])
                    conn.sendall(struct.pack(">BI", 5, 0))  # SASL_COMPLETE

                    fetched = 0
                    while True:
                        flen = struct.unpack(">I", _recv_exact(conn, 4))[0]
                        raw = _recv_exact(conn, flen)
                        nlen = struct.unpack_from(">I", raw, 4)[0]
                        method = raw[8 : 8 + nlen].decode("utf-8")
                        seq = struct.unpack_from(">i", raw, 8 + nlen)[0]
                        if method == "OpenSession":
                            hid = _wh(11, 1) + _wb(b"inc1234567890abc") + _wh(11, 2) + _wb(b"sec1234567890abc") + b"\x00"
                            sh = _wh(12, 1) + hid + b"\x00"
                            body = _wh(12, 0) + _ok_status() + _wh(8, 2) + struct.pack(">i", 5) + _wh(12, 3) + sh + b"\x00"
                            conn.sendall(_pack_reply(method, seq, body))
                        elif method == "ExecuteStatement":
                            fetched = 0
                            hid = _wh(11, 1) + _wb(b"op_inc_012345678") + _wh(11, 2) + _wb(b"op_sec_012345678") + b"\x00"
                            oph = _wh(12, 1) + hid + _wh(8, 2) + struct.pack(">i", 0) + _wh(2, 3) + b"\x01\x00"
                            body = _wh(12, 0) + _ok_status() + _wh(12, 2) + oph + b"\x00"
                            conn.sendall(_pack_reply(method, seq, body))
                        elif method == "GetResultSetMetadata":
                            with meta_lock:
                                meta_called[0] += 1
                            sch = bytearray()
                            sch += _wh(12, 0) + _ok_status()
                            sch += _wh(12, 2) + _wh(15, 1) + bytes([12]) + struct.pack(">I", 4)
                            for pos, cname in enumerate(("t.id", "t.cust_name", "t.mobile", "t.raw_bin"), start=1):
                                sch += _wh(11, 1) + _wb(cname.encode("utf-8")) + _wh(8, 3) + struct.pack(">i", pos) + b"\x00"
                            sch += b"\x00\x00"
                            conn.sendall(_pack_reply(method, seq, bytes(sch)))
                        elif method == "FetchResults":
                            take = min(5000, max(0, total_inc_rows - fetched))
                            body = _build_inc_page(fetched, take)
                            fetched += take
                            conn.sendall(_pack_reply(method, seq, body))
                        elif method in ("CloseOperation", "CloseSession"):
                            body = _wh(12, 0) + _ok_status() + b"\x00"
                            conn.sendall(_pack_reply(method, seq, body))
                            if method == "CloseSession":
                                break
                except Exception:
                    pass
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass

            stop_inc = threading.Event()
            inc_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            inc_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            inc_srv.bind(("127.0.0.1", 0))
            inc_port = inc_srv.getsockname()[1]
            inc_srv.listen(32)
            inc_srv.settimeout(0.2)

            def _accept_inc() -> None:
                while not stop_inc.is_set():
                    try:
                        c, _ = inc_srv.accept()
                        threading.Thread(target=_serve_inc_out, args=(c,), daemon=True).start()
                    except socket.timeout:
                        continue
                    except OSError:
                        break

            ath = threading.Thread(target=_accept_inc, daemon=True)
            ath.start()

            ctx.connection_hub._profiles["mock_inc_src"] = types.SimpleNamespace(
                connection_id="mock_inc_src",
                name="Mock星环Inceptor源库",
                db_type="INCEPTOR",
                driver_track="NATIVE",
                host="127.0.0.1",
                port=inc_port,
                dbname="dw_inc",
                default_schema="dw_inc",
                user="hive",
                password="secret",
                auth_mode="LDAP",
                sslmode="prefer",
                sqlite_path="",
                extra_props={},
            )
            orig_meta = ctx.metadata_hub.get_table_metadata
            orig_ro = ctx.connection_hub.readonly_session

            def _fake_inc_meta(cid: str, sch: str, tbl: str, **kwargs):
                _ = kwargs
                if cid == "mock_inc_src" and tbl == "fact_inc_orders":
                    return {
                        "columns": [
                            {"column_name": "id", "data_type": "BIGINT"},
                            {"column_name": "cust_name", "data_type": "STRING"},
                            {"column_name": "mobile", "data_type": "STRING"},
                            {"column_name": "raw_bin", "data_type": "BINARY"},
                        ],
                        "primary_keys": [],
                    }
                return orig_meta(cid, sch, tbl)

            class _FakePyInceptorConn:
                """模拟 InceptorThriftClient 用于测试 Python 内置流式导出回退通道."""

                def execute_query(self, sql: str, max_rows: int = 50000):
                    _ = sql
                    n = min(1200, max_rows)
                    rows = []
                    for r in range(n):
                        rid = r + 1
                        nm = None if r % 5 == 0 else f'北京,客户"{rid}"'
                        rows.append([rid, nm, f"139{rid:08d}", b"\xde\xad\xbe\xef" if r % 2 == 0 else b"\x01\x02"])
                    return rows

                def execute_query_with_meta(self, sql: str, max_rows: int = 50000):
                    cols = [
                        {"name": "id", "type": "BIGINT"},
                        {"name": "cust_name", "type": "STRING"},
                        {"name": "mobile", "type": "STRING"},
                        {"name": "raw_bin", "type": "BINARY"},
                    ]
                    return cols, self.execute_query(sql, max_rows=max_rows), False

            @contextlib.contextmanager
            def _fake_inc_ro(cid: str, timeout_sec: int = 12):
                _ = timeout_sec
                if cid == "mock_inc_src":
                    yield _FakePyInceptorConn()
                else:
                    with orig_ro(cid, timeout_sec=timeout_sec) as c:
                        yield c

            ctx.metadata_hub.get_table_metadata = _fake_inc_meta
            ctx.connection_hub.readonly_session = _fake_inc_ro
            try:
                # Part A: Rust Sidecar 25,000 行列式表导出 (UTF-8 BOM + TColumn.nulls + 手机脱敏)
                out_inc_tbl = os.path.join(out_root, "inc_25k_tbl.csv")
                client.put("/api/modules/data_migrator/sidecar", json={"enabled": True})
                t0_a = time.perf_counter()
                r_a = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "csv_export",
                        "src_conn_id": "mock_inc_src",
                        "perf_preset": "turbo",
                        "run_sync": True,
                        "csv_export_options": {
                            "output_mode": "local",
                            "output_path": out_inc_tbl,
                            "encoding": "utf-8-bom",
                            "null_token": "NULL",
                            "include_header": True,
                        },
                        "tables": [
                            {
                                "src_schema": "dw_inc",
                                "src_table": "fact_inc_orders",
                                "column_mappings": [
                                    {"source_column": "id", "target_column": "id", "keep": True, "mask_rule": "none"},
                                    {"source_column": "cust_name", "target_column": "cust_name", "keep": True, "mask_rule": "none"},
                                    {"source_column": "mobile", "target_column": "mobile", "keep": True, "mask_rule": "phone"},
                                    {"source_column": "raw_bin", "target_column": "raw_bin", "keep": True, "mask_rule": "none"},
                                ],
                            }
                        ],
                    },
                )
                dt_a = time.perf_counter() - t0_a
                self.assertEqual(r_a.status_code, 200, r_a.text)
                j_a = r_a.json()["job"]
                self.assertEqual(j_a["status"], "done", j_a)
                self.assertEqual(j_a["rows_done"], total_inc_rows)
                self.assertEqual(j_a["route_mode"], "inceptor_columnar_csv_export")
                self.assertLess(dt_a, 8.0, f"25,000 行 Inceptor 列式 CSV 导出应极速完成，实际 {dt_a:.2f}s")

                with open(out_inc_tbl, "rb") as fh:
                    raw_a = fh.read()
                self.assertTrue(raw_a.startswith(b"\xef\xbb\xbf"))
                self.assertEqual(hashlib.sha256(raw_a).hexdigest(), j_a["exported_files"][0]["sha256"])
                rows_a = list(_csv.reader(_io.StringIO(raw_a[3:].decode("utf-8"))))
                self.assertEqual(rows_a[0], ["id", "cust_name", "mobile", "raw_bin"])
                self.assertEqual(len(rows_a), total_inc_rows + 1)
                self.assertEqual(rows_a[1][1], "NULL")  # gidx=0 -> nulls bitmask=1
                self.assertEqual(rows_a[1][2], "139****0001")
                self.assertEqual(rows_a[2][1], '北京,客户"2"')
                self.assertEqual(rows_a[25_000][0], "25000")

                # Part B: Rust Sidecar 自定义只读 SQL + GetResultSetMetadata 自动探测表头 + GB18030 转码
                # （先暂不注入 Python _FakePyInceptorConn，确保 preflight 不提前填死 headers，强制 Rust 走真 TCP GetResultSetMetadata！）
                out_inc_sql = os.path.join(out_root, "inc_25k_sql_gbk.csv")
                ctx.connection_hub.readonly_session = orig_ro
                r_b = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "csv_export",
                        "src_conn_id": "mock_inc_src",
                        "source_mode": "sql",
                        "variables": {"biz_date": "20261223"},
                        "run_sync": True,
                        "csv_export_options": {
                            "output_mode": "local",
                            "output_path": out_inc_sql,
                            "encoding": "gb18030",
                            "null_token": "",
                            "include_header": True,
                        },
                        "tables": [
                            {
                                "source_sql": "SELECT id, cust_name, mobile, raw_bin FROM dw_inc.fact_inc_orders WHERE dt = '${biz_date}'",
                            }
                        ],
                    },
                )
                ctx.connection_hub.readonly_session = _fake_inc_ro
                self.assertEqual(r_b.status_code, 200, r_b.text)
                j_b = r_b.json()["job"]
                self.assertEqual(j_b["status"], "done", j_b)
                self.assertEqual(j_b["rows_done"], total_inc_rows)
                self.assertGreaterEqual(meta_called[0], 1, "自定义 SQL 无预设列映射时应调用 GetResultSetMetadata")
                with open(out_inc_sql, "rb") as fh:
                    raw_b = fh.read()
                self.assertEqual(hashlib.sha256(raw_b).hexdigest(), j_b["exported_files"][0]["sha256"])
                rows_b = list(_csv.reader(_io.StringIO(raw_b.decode("gb18030"))))
                self.assertEqual(rows_b[0], ["id", "cust_name", "mobile", "raw_bin"])
                self.assertEqual(len(rows_b), total_inc_rows + 1)
                self.assertEqual(rows_b[1][1], "")
                self.assertEqual(rows_b[2][1], '北京,客户"2"')

                # Part C: Built-in Python Inceptor 流式回退导出（表导出 + 自定义 SQL）
                client.put("/api/modules/data_migrator/sidecar", json={"enabled": False})
                out_py_inc = os.path.join(out_root, "inc_py_fallback.csv")
                r_c = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "csv_export",
                        "src_conn_id": "mock_inc_src",
                        "source_mode": "sql",
                        "run_sync": True,
                        "csv_export_options": {
                            "output_mode": "local",
                            "output_path": out_py_inc,
                            "encoding": "utf-8-bom",
                            "null_token": "NULL",
                        },
                        "tables": [{"source_sql": "SELECT id, cust_name, mobile, raw_bin FROM dw_inc.fact_inc_orders"}],
                    },
                )
                self.assertEqual(r_c.status_code, 200, r_c.text)
                j_c = r_c.json()["job"]
                self.assertEqual(j_c["status"], "done", j_c)
                self.assertEqual(j_c["rows_done"], 1200)
                with open(out_py_inc, "rb") as fh:
                    raw_c = fh.read()
                self.assertTrue(raw_c.startswith(b"\xef\xbb\xbf"))
                rows_c = list(_csv.reader(_io.StringIO(raw_c[3:].decode("utf-8"))))
                self.assertEqual(rows_c[0], ["id", "cust_name", "mobile", "raw_bin"])
                self.assertEqual(len(rows_c), 1201)
                self.assertEqual(rows_c[1][1], "NULL")
                self.assertEqual(rows_c[2][1], '北京,客户"2"')
            finally:
                ctx.metadata_hub.get_table_metadata = orig_meta
                ctx.connection_hub.readonly_session = orig_ro
                stop_inc.set()
                inc_srv.close()
                ath.join(timeout=2)

            # Part D: 全部前端 JS/CSS 安全、严格 ESM 语法与新接口契约静态扫描
            import shutil
            import subprocess

            fe_root = os.path.join(_ROOT, "frontend")
            node_bin = shutil.which("node")
            all_js_text = ""
            for dirpath, _, filenames in os.walk(fe_root):
                for fn in filenames:
                    fp = os.path.join(dirpath, fn)
                    if fn.endswith(".js"):
                        with open(fp, "r", encoding="utf-8") as fh:
                            src_js = fh.read()
                        all_js_text += "\n" + src_js
                        if node_bin:
                            proc = subprocess.run(
                                [node_bin, "--input-type=module", "--check"],
                                input=src_js.encode("utf-8"),
                                capture_output=True,
                                timeout=10,
                            )
                            self.assertEqual(
                                proc.returncode,
                                0,
                                f"{fn} 未通过严格 ESM 语法校验: {proc.stderr.decode('utf-8', errors='replace')}",
                            )
                        code_only = re.sub(r"/\*[\s\S]*?\*/", "", src_js)
                        code_only = re.sub(r"//[^\n]*", "", code_only)
                        for forbidden in (
                            ".innerHTML",
                            ".outerHTML",
                            "insertAdjacentHTML",
                            "document.write",
                            "eval(",
                            "new Function",
                            "window.alert",
                            "window.confirm",
                            "window.prompt",
                        ):
                            self.assertNotIn(forbidden, code_only, f"{fn} 禁止使用 {forbidden}")
                    elif fn.endswith(".css"):
                        with open(fp, "r", encoding="utf-8") as fh:
                            src_css = fh.read()
                        self.assertNotIn("expression(", src_css.lower(), f"{fn} 禁止使用 CSS expression()")

            with open(os.path.join(fe_root, "api.js"), "r", encoding="utf-8") as fh:
                api_js = fh.read()
            for ep in (
                "/csv/preview-mapped",
                "/csv-export/pick-output",
                "/csv-export/preview",
                "/csv-export/reveal-output",
                "/csv-export/download",
            ):
                self.assertIn(ep, api_js, f"frontend/api.js 必须接入 {ep}")

            for rel in ("view.js", "views/wizard_view.js", "views/history_view.js", "views/plans_view.js"):
                with open(os.path.join(fe_root, rel), "r", encoding="utf-8") as fh:
                    txt = fh.read()
                self.assertIn("csv_export", txt, f"frontend/{rel} 必须支持 csv_export 模式")
                self.assertIn("csv_import", txt, f"frontend/{rel} 必须保留 csv_import 模式")

            self.assertIn("SidebarResizer", all_js_text, "前端必须保留 SidebarResizer")
            self.assertIn("DatabaseTree", all_js_text, "前端必须保留 DatabaseTree")

    def test_48_logical_key_upsert_conflict_modes_strategy_options_and_guardrails(self) -> None:
        """全面验证任意逻辑业务键 Upsert（含 update/skip、全方言 SQL、Rust Sidecar 端到端）、策略元数据、高级选项与空删护栏."""
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)
            client.put(
                "/api/modules/data_migrator/guards/conn_demo_sqlite",
                json={"env_tier": "DEV", "write_locked": False},
            )

            from dataog_plugins.data_migrator.engines.inceptor import InceptorAdapter
            from dataog_plugins.data_migrator.engines.mysql_family import MysqlFamilyAdapter
            from dataog_plugins.data_migrator.engines.pg_dws import PgDwsAdapter
            from dataog_plugins.data_migrator.engines.sqlite_engine import SqliteAdapter
            from dataog_plugins.data_migrator.planner import PERF_PRESETS

            # 1) 校验 PERF_PRESETS short_name 与紧凑文案（不破坏既有键）
            self.assertEqual(PERF_PRESETS["gentle"]["short_name"], "温和")
            self.assertEqual(PERF_PRESETS["balanced"]["short_name"], "均衡")
            self.assertEqual(PERF_PRESETS["turbo"]["short_name"], "极速")
            for pid in ("gentle", "balanced", "turbo"):
                self.assertTrue(str(PERF_PRESETS[pid].get("desc") or "").strip())

            # 2) 全方言 SQL 生成与 42P10 自动回退单测（PG / DWS / MySQL / Inceptor / SQLite）
            class _FakeCursor:
                def __init__(self, conn: "_FakeDbConn") -> None:
                    self._conn = conn

                def execute(self, sql: str, params: Any = None) -> None:
                    self._conn.executed.append(sql)
                    if self._conn.raise_42p10_once and "ON CONFLICT" in sql:
                        self._conn.raise_42p10_once = False
                        exc = RuntimeError(
                            "ERROR: [42P10] there is no unique or exclusion constraint matching the ON CONFLICT specification"
                        )
                        setattr(exc, "pgcode", "42P10")
                        raise exc

                def close(self) -> None:
                    pass

            class _FakeDbConn:
                def __init__(self, *, raise_42p10_once: bool = False) -> None:
                    self.executed: List[str] = []
                    self.commits = 0
                    self.rollbacks = 0
                    self.raise_42p10_once = raise_42p10_once

                def cursor(self) -> _FakeCursor:
                    return _FakeCursor(self)

                def commit(self) -> None:
                    self.commits += 1

                def rollback(self) -> None:
                    self.rollbacks += 1

            # 2a) PostgreSQL logical-key merge (update + skip) & native ON CONFLICT + 42P10 auto-fallback
            pg = PgDwsAdapter("PGSQL")
            c_pg_upd = _FakeDbConn()
            sql_pg_upd = pg.merge_staging_to_target(
                c_pg_upd,
                schema_name="dw",
                staging_table="stg_orders",
                target_table="tgt_orders",
                target_cols=["biz_id", "amt", "note"],
                key_cols=["biz_id"],
                conflict_mode="update",
                has_physical_unique_key=False,
            )
            self.assertEqual(len(c_pg_upd.executed), 2)
            self.assertIn('UPDATE "dw"."tgt_orders" AS t SET "amt" = s."amt", "note" = s."note"', c_pg_upd.executed[0])
            self.assertIn('SELECT DISTINCT ON ("biz_id")', c_pg_upd.executed[0])
            self.assertIn('INSERT INTO "dw"."tgt_orders"', c_pg_upd.executed[1])
            self.assertIn("WHERE NOT EXISTS", c_pg_upd.executed[1])
            self.assertEqual(c_pg_upd.commits, 1)
            self.assertIn("UPDATE", sql_pg_upd)

            c_pg_skip = _FakeDbConn()
            sql_pg_skip = pg.merge_staging_to_target(
                c_pg_skip,
                schema_name="dw",
                staging_table="stg_orders",
                target_table="tgt_orders",
                target_cols=["biz_id", "amt"],
                key_cols=["biz_id"],
                conflict_mode="skip",
                has_physical_unique_key=False,
            )
            self.assertEqual(len(c_pg_skip.executed), 1)
            self.assertNotIn("UPDATE ", sql_pg_skip)
            self.assertIn("WHERE NOT EXISTS", sql_pg_skip)

            c_pg_nat = _FakeDbConn()
            sql_pg_nat = pg.merge_staging_to_target(
                c_pg_nat,
                schema_name="dw",
                staging_table="stg_orders",
                target_table="tgt_orders",
                target_cols=["biz_id", "amt"],
                key_cols=["biz_id"],
                conflict_mode="skip",
                has_physical_unique_key=True,
            )
            self.assertIn('ON CONFLICT ("biz_id") DO NOTHING', sql_pg_nat)

            c_pg_fb = _FakeDbConn(raise_42p10_once=True)
            sql_pg_fb = pg.merge_staging_to_target(
                c_pg_fb,
                schema_name="dw",
                staging_table="stg_orders",
                target_table="tgt_orders",
                target_cols=["biz_id", "amt"],
                key_cols=["biz_id"],
                conflict_mode="update",
                has_physical_unique_key=True,
            )
            self.assertEqual(c_pg_fb.rollbacks, 1)
            self.assertEqual(c_pg_fb.commits, 1)
            self.assertIn("SELECT DISTINCT ON", sql_pg_fb)

            # 2b) PG truncate_method="delete" vs "truncate"
            c_pg_tr_del = _FakeDbConn()
            proofs_del = pg.prepare_target_table(
                c_pg_tr_del,
                schema_name="dw",
                table_name="tgt_orders",
                create_ddl="",
                write_mode="truncate",
                auto_create=False,
                is_resume=False,
                truncate_method="delete",
            )
            self.assertEqual(proofs_del, ['DELETE FROM "dw"."tgt_orders"'])
            c_pg_tr_def = _FakeDbConn()
            proofs_def = pg.prepare_target_table(
                c_pg_tr_def,
                schema_name="dw",
                table_name="tgt_orders",
                create_ddl="",
                write_mode="truncate",
                auto_create=False,
                is_resume=False,
                truncate_method="truncate",
            )
            self.assertEqual(proofs_def, ['TRUNCATE TABLE "dw"."tgt_orders"'])

            # 2c) DWS ANSI MERGE INTO update vs skip
            dws = PgDwsAdapter("DWS")
            c_dws_skip = _FakeDbConn()
            sql_dws_skip = dws.merge_staging_to_target(
                c_dws_skip,
                schema_name="dw",
                staging_table="stg_orders",
                target_table="tgt_orders",
                target_cols=["biz_id", "amt"],
                key_cols=["biz_id"],
                conflict_mode="skip",
            )
            self.assertIn("MERGE INTO", sql_dws_skip)
            self.assertNotIn("WHEN MATCHED THEN UPDATE", sql_dws_skip)
            self.assertIn("WHEN NOT MATCHED THEN INSERT", sql_dws_skip)

            # 2d) MySQL logical-key merge (update + skip) & physical key (ON DUPLICATE KEY / INSERT IGNORE)
            my = MysqlFamilyAdapter("MYSQL")
            c_my_upd = _FakeDbConn()
            my.merge_staging_to_target(
                c_my_upd,
                schema_name="db1",
                staging_table="stg_t",
                target_table="tgt_t",
                target_cols=["k1", "v1"],
                key_cols=["k1"],
                conflict_mode="update",
                has_physical_unique_key=False,
            )
            self.assertEqual(len(c_my_upd.executed), 2)
            self.assertIn("UPDATE `db1`.`tgt_t` t INNER JOIN `db1`.`stg_t` s", c_my_upd.executed[0])
            self.assertIn("LEFT JOIN `db1`.`tgt_t` t", c_my_upd.executed[1])
            self.assertIn("WHERE t.`k1` IS NULL", c_my_upd.executed[1])

            c_my_skip = _FakeDbConn()
            my.merge_staging_to_target(
                c_my_skip,
                schema_name="db1",
                staging_table="stg_t",
                target_table="tgt_t",
                target_cols=["k1", "v1"],
                key_cols=["k1"],
                conflict_mode="skip",
                has_physical_unique_key=False,
            )
            self.assertEqual(len(c_my_skip.executed), 1)
            self.assertNotIn("UPDATE ", c_my_skip.executed[0])
            self.assertIn("WHERE t.`k1` IS NULL", c_my_skip.executed[0])

            c_my_phys_skip = _FakeDbConn()
            sql_my_phys_skip = my.merge_staging_to_target(
                c_my_phys_skip,
                schema_name="db1",
                staging_table="stg_t",
                target_table="tgt_t",
                target_cols=["k1", "v1"],
                key_cols=["k1"],
                conflict_mode="skip",
                has_physical_unique_key=True,
            )
            self.assertTrue(sql_my_phys_skip.startswith("INSERT IGNORE INTO"))

            # 2e) Inceptor MERGE skip + truncate_method="delete"
            class _FakeIncConn:
                def __init__(self) -> None:
                    self.sqls: List[str] = []

                def execute_statement(self, sql: str) -> None:
                    self.sqls.append(sql)

            inc = InceptorAdapter()
            c_inc = _FakeIncConn()
            sql_inc_skip = inc.merge_staging_to_target(
                c_inc,
                schema_name="ods",
                staging_table="stg_x",
                target_table="tgt_x",
                target_cols=["id", "val", "dt"],
                key_cols=["id"],
                target_partition_keys=["dt"],
                conflict_mode="skip",
            )
            self.assertNotIn("WHEN MATCHED THEN UPDATE", sql_inc_skip)
            self.assertIn("WHEN NOT MATCHED THEN INSERT", sql_inc_skip)
            c_inc_tr = _FakeIncConn()
            inc_tr_proofs = inc.prepare_target_table(
                c_inc_tr,
                schema_name="ods",
                table_name="tgt_x",
                create_ddl="",
                write_mode="truncate",
                auto_create=False,
                is_resume=False,
                truncate_method="delete",
            )
            self.assertEqual(inc_tr_proofs, ["DELETE FROM `ods`.`tgt_x`"])

            # 3) 端到端集成校验：overview write_modes、无物理 PK 表逻辑键 Upsert (update/skip + 未映射列保留 + Rust Sidecar)、空删护栏、recreate_inherit_keys、方案持久化

            # 3a) overview write_modes 元数据
            ov = client.get("/api/modules/data_migrator/overview").json()
            wm_by_id = {w["id"]: w for w in ov["write_modes"]}
            self.assertEqual(set(wm_by_id.keys()), {"append", "truncate", "delete_insert", "recreate", "upsert"})
            self.assertEqual(wm_by_id["delete_insert"]["label"], "按条件先删后写")
            for wid, meta in wm_by_id.items():
                self.assertTrue(meta.get("summary"), f"{wid} 缺少 summary")

            # 3b) 创建无任何 PRIMARY KEY / UNIQUE 约束的目标表（且含未映射列 extra_keep）
            db_path = os.path.join(tmp, "demo_warehouse.sqlite3")
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                conn.executescript(
                    """
                    CREATE TABLE tgt_logical_nopk (
                        tx_id TEXT,
                        cust_id TEXT,
                        tx_amt REAL,
                        extra_keep TEXT DEFAULT 'orig_default'
                    );
                    INSERT INTO tgt_logical_nopk VALUES
                        ('TX1001', 'C001', 1.00, 'keep_tx1001'),
                        ('TX_LOCAL_ONLY', 'C999', 88.88, 'keep_local');
                    """
                )
                src_tx_cnt = conn.execute("SELECT COUNT(*) FROM fact_transactions").fetchone()[0]
                src_tx1001_amt = conn.execute(
                    "SELECT tx_amt FROM fact_transactions WHERE tx_id = 'TX1001'"
                ).fetchone()[0]
                conn.commit()

            # 3c) Preflight 校验：physical_key_matched=False, logical_key_merge=True, advanced.upsert_conflict_mode 兜底
            pf_res = client.post(
                "/api/modules/data_migrator/preflight",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": "conn_demo_sqlite",
                    "tgt_conn_id": "conn_demo_sqlite",
                    "write_mode": "upsert",
                    "advanced": {"upsert_conflict_mode": "skip"},
                    "tables": [
                        {
                            "src_schema": "main",
                            "src_table": "fact_transactions",
                            "tgt_schema": "main",
                            "tgt_table": "tgt_logical_nopk",
                            "key_columns": ["tx_id"],
                            "column_mappings": [
                                {"source_column": "tx_id", "target_column": "tx_id", "keep": True},
                                {"source_column": "cust_id", "target_column": "cust_id", "keep": True},
                                {"source_column": "tx_amt", "target_column": "tx_amt", "keep": True},
                            ],
                        }
                    ],
                },
            )
            self.assertEqual(pf_res.status_code, 200, pf_res.text)
            pf_t0 = pf_res.json()["tables"][0]
            self.assertEqual(pf_t0["upsert_conflict_mode"], "skip")
            self.assertFalse(pf_t0["physical_key_matched"])
            self.assertTrue(pf_t0["logical_key_merge"])
            self.assertFalse(pf_t0["empty_delete_blocked"])
            self.assertFalse(pf_t0["empty_upsert_key_blocked"])
            self.assertEqual(pf_t0["target_unique_keys"], [])
            self.assertIsInstance(pf_t0["src_partition_keys"], list)
            self.assertTrue(pf_t0["create_ddl"])

            # 3d) 内置通道运行逻辑键 Upsert (update)：更新命中行、保留未映射列、新增缺失行
            client.put("/api/modules/data_migrator/sidecar", json={"enabled": False})
            res_upd = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": "conn_demo_sqlite",
                    "tgt_conn_id": "conn_demo_sqlite",
                    "write_mode": "upsert",
                    "run_sync": True,
                    "tables": [
                        {
                            "src_schema": "main",
                            "src_table": "fact_transactions",
                            "tgt_schema": "main",
                            "tgt_table": "tgt_logical_nopk",
                            "key_columns": ["tx_id"],
                            "upsert_conflict_mode": "update",
                            "column_mappings": [
                                {"source_column": "tx_id", "target_column": "tx_id", "keep": True},
                                {"source_column": "cust_id", "target_column": "cust_id", "keep": True},
                                {"source_column": "tx_amt", "target_column": "tx_amt", "keep": True},
                            ],
                        }
                    ],
                },
            )
            self.assertEqual(res_upd.status_code, 200, res_upd.text)
            self.assertEqual(res_upd.json()["job"]["status"], "done", res_upd.json())

            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                cnt_after = conn.execute("SELECT COUNT(*) FROM tgt_logical_nopk").fetchone()[0]
                row_1001 = conn.execute(
                    "SELECT tx_amt, extra_keep FROM tgt_logical_nopk WHERE tx_id = 'TX1001'"
                ).fetchone()
                row_local = conn.execute(
                    "SELECT tx_amt, extra_keep FROM tgt_logical_nopk WHERE tx_id = 'TX_LOCAL_ONLY'"
                ).fetchone()
                self.assertEqual(cnt_after, src_tx_cnt + 1)
                self.assertAlmostEqual(float(row_1001[0]), float(src_tx1001_amt), places=2)
                self.assertEqual(row_1001[1], "keep_tx1001")
                self.assertEqual(row_local, (88.88, "keep_local"))

                # 改写 TX1001 金额并删除一条源记录，验证 skip 模式跳过已存在键且仅插新增行
                conn.execute("UPDATE tgt_logical_nopk SET tx_amt = 777.77 WHERE tx_id = 'TX1001'")
                other_tx = conn.execute(
                    "SELECT tx_id FROM fact_transactions WHERE tx_id != 'TX1001' LIMIT 1"
                ).fetchone()[0]
                conn.execute("DELETE FROM tgt_logical_nopk WHERE tx_id = ?", (other_tx,))
                conn.commit()

            res_skip = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": "conn_demo_sqlite",
                    "tgt_conn_id": "conn_demo_sqlite",
                    "write_mode": "upsert",
                    "advanced": {"upsert_conflict_mode": "skip"},
                    "run_sync": True,
                    "tables": [
                        {
                            "src_schema": "main",
                            "src_table": "fact_transactions",
                            "tgt_schema": "main",
                            "tgt_table": "tgt_logical_nopk",
                            "key_columns": ["tx_id"],
                            "column_mappings": [
                                {"source_column": "tx_id", "target_column": "tx_id", "keep": True},
                                {"source_column": "cust_id", "target_column": "cust_id", "keep": True},
                                {"source_column": "tx_amt", "target_column": "tx_amt", "keep": True},
                            ],
                        }
                    ],
                },
            )
            self.assertEqual(res_skip.status_code, 200, res_skip.text)
            self.assertEqual(res_skip.json()["job"]["status"], "done", res_skip.json())

            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                row_1001_skip = conn.execute(
                    "SELECT tx_amt, extra_keep FROM tgt_logical_nopk WHERE tx_id = 'TX1001'"
                ).fetchone()
                re_ins = conn.execute(
                    "SELECT COUNT(*) FROM tgt_logical_nopk WHERE tx_id = ?", (other_tx,)
                ).fetchone()[0]
                self.assertAlmostEqual(float(row_1001_skip[0]), 777.77, places=2)
                self.assertEqual(row_1001_skip[1], "keep_tx1001")
                self.assertEqual(re_ins, 1)

            # 3e) SQLite adapter has_physical_unique_key=True 在无物理约束表上自动兜底回退
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                conn.executescript(
                    """
                    CREATE TABLE stg_fb_test (tx_id TEXT, cust_id TEXT, tx_amt REAL);
                    INSERT INTO stg_fb_test VALUES ('TX1001', 'C001', 555.55), ('TX_FB_NEW', 'C888', 12.34);
                    """
                )
                conn.commit()
                sq_ad = SqliteAdapter()
                fb_sql = sq_ad.merge_staging_to_target(
                    conn,
                    schema_name="main",
                    staging_table="stg_fb_test",
                    target_table="tgt_logical_nopk",
                    target_cols=["tx_id", "cust_id", "tx_amt"],
                    key_cols=["tx_id"],
                    conflict_mode="update",
                    has_physical_unique_key=True,
                )
                self.assertIn("UPDATE", fb_sql)
                self.assertAlmostEqual(
                    float(conn.execute("SELECT tx_amt FROM tgt_logical_nopk WHERE tx_id = 'TX1001'").fetchone()[0]),
                    555.55,
                    places=2,
                )
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM tgt_logical_nopk WHERE tx_id = 'TX_FB_NEW'").fetchone()[0],
                    1,
                )

            # 3f) 若 Rust Sidecar 就绪，额外验证跨 SQLite 库的 Rust 逻辑键 Upsert (update + skip)
            sc_st = client.put("/api/modules/data_migrator/sidecar", json={"enabled": True}).json()["sidecar"]
            if sc_st.get("available"):
                tgt_rs_path = os.path.join(tmp, "tgt_rust_nopk.sqlite3")
                with contextlib.closing(sqlite3.connect(tgt_rs_path)) as rconn:
                    rconn.executescript(
                        """
                        CREATE TABLE tgt_rs_nopk (
                            tx_id TEXT,
                            cust_id TEXT,
                            tx_amt REAL,
                            unmapped_col TEXT DEFAULT 'rs_def'
                        );
                        INSERT INTO tgt_rs_nopk VALUES ('TX1001', 'C001', 9.99, 'rs_keep');
                        """
                    )
                    rconn.commit()
                import types

                ctx = app.state.platform_ctx
                tgt_rs_prof = types.SimpleNamespace(
                    connection_id="conn_rs_nopk",
                    name="RustNoPK",
                    db_type="SQLITE",
                    host="",
                    port=0,
                    sqlite_path=tgt_rs_path,
                    dbname=tgt_rs_path,
                    default_schema="main",
                    standard_format="AUTO",
                )
                ctx.connection_hub._profiles["conn_rs_nopk"] = tgt_rs_prof
                orig_ro_48 = ctx.connection_hub.readonly_session

                @contextlib.contextmanager
                def _ro_48(connection_id: str, timeout_sec: int = 12):
                    if connection_id == "conn_rs_nopk":
                        c = sqlite3.connect(f"file:{tgt_rs_path}?mode=ro", uri=True, timeout=10.0)
                        c.row_factory = sqlite3.Row
                        c.execute("PRAGMA query_only = ON;")
                        try:
                            yield c
                        finally:
                            c.close()
                    else:
                        with orig_ro_48(connection_id, timeout_sec=timeout_sec) as c:
                            yield c

                ctx.connection_hub.readonly_session = _ro_48
                client.put(
                    "/api/modules/data_migrator/guards/conn_rs_nopk",
                    json={"env_tier": "DEV", "write_locked": False},
                )
                rs_upd = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "db2db",
                        "src_conn_id": "conn_demo_sqlite",
                        "tgt_conn_id": "conn_rs_nopk",
                        "write_mode": "upsert",
                        "run_sync": True,
                        "tables": [
                            {
                                "src_schema": "main",
                                "src_table": "fact_transactions",
                                "tgt_schema": "main",
                                "tgt_table": "tgt_rs_nopk",
                                "key_columns": ["tx_id"],
                                "upsert_conflict_mode": "update",
                                "column_mappings": [
                                    {"source_column": "tx_id", "target_column": "tx_id", "keep": True},
                                    {"source_column": "cust_id", "target_column": "cust_id", "keep": True},
                                    {"source_column": "tx_amt", "target_column": "tx_amt", "keep": True},
                                ],
                            }
                        ],
                    },
                )
                self.assertEqual(rs_upd.status_code, 200, rs_upd.text)
                self.assertEqual(rs_upd.json()["job"]["status"], "done", rs_upd.json())
                with contextlib.closing(sqlite3.connect(tgt_rs_path)) as rconn:
                    r1001 = rconn.execute(
                        "SELECT tx_amt, unmapped_col FROM tgt_rs_nopk WHERE tx_id = 'TX1001'"
                    ).fetchone()
                    self.assertAlmostEqual(float(r1001[0]), float(src_tx1001_amt), places=2)
                    self.assertEqual(r1001[1], "rs_keep")
                    rconn.execute("UPDATE tgt_rs_nopk SET tx_amt = 666.66 WHERE tx_id = 'TX1001'")
                    rconn.execute("DELETE FROM tgt_rs_nopk WHERE tx_id = ?", (other_tx,))
                    rconn.commit()
                rs_skip = client.post(
                    "/api/modules/data_migrator/jobs/start",
                    json={
                        "job_mode": "db2db",
                        "src_conn_id": "conn_demo_sqlite",
                        "tgt_conn_id": "conn_rs_nopk",
                        "write_mode": "upsert",
                        "run_sync": True,
                        "tables": [
                            {
                                "src_schema": "main",
                                "src_table": "fact_transactions",
                                "tgt_schema": "main",
                                "tgt_table": "tgt_rs_nopk",
                                "key_columns": ["tx_id"],
                                "upsert_conflict_mode": "skip",
                                "column_mappings": [
                                    {"source_column": "tx_id", "target_column": "tx_id", "keep": True},
                                    {"source_column": "cust_id", "target_column": "cust_id", "keep": True},
                                    {"source_column": "tx_amt", "target_column": "tx_amt", "keep": True},
                                ],
                            }
                        ],
                    },
                )
                self.assertEqual(rs_skip.status_code, 200, rs_skip.text)
                self.assertEqual(rs_skip.json()["job"]["status"], "done", rs_skip.json())
                with contextlib.closing(sqlite3.connect(tgt_rs_path)) as rconn:
                    r1001_s = rconn.execute("SELECT tx_amt FROM tgt_rs_nopk WHERE tx_id = 'TX1001'").fetchone()[0]
                    self.assertAlmostEqual(float(r1001_s), 666.66, places=2)
                    self.assertEqual(
                        rconn.execute("SELECT COUNT(*) FROM tgt_rs_nopk WHERE tx_id = ?", (other_tx,)).fetchone()[0],
                        1,
                    )

            # 3g) delete_insert 空删除条件护栏：preflight 标红不崩溃、start_job 拒绝、补齐条件后放行
            pf_del_blk = client.post(
                "/api/modules/data_migrator/preflight",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": "conn_demo_sqlite",
                    "tgt_conn_id": "conn_demo_sqlite",
                    "write_mode": "delete_insert",
                    "tables": [
                        {
                            "src_schema": "main",
                            "src_table": "fact_transactions",
                            "tgt_schema": "main",
                            "tgt_table": "tgt_logical_nopk",
                        }
                    ],
                },
            )
            self.assertEqual(pf_del_blk.status_code, 200, pf_del_blk.text)
            self.assertTrue(pf_del_blk.json()["tables"][0]["empty_delete_blocked"])

            blk_start = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": "conn_demo_sqlite",
                    "tgt_conn_id": "conn_demo_sqlite",
                    "write_mode": "delete_insert",
                    "run_sync": True,
                    "tables": [
                        {
                            "src_schema": "main",
                            "src_table": "fact_transactions",
                            "tgt_schema": "main",
                            "tgt_table": "tgt_logical_nopk",
                        }
                    ],
                },
            )
            self.assertEqual(blk_start.status_code, 400)
            self.assertIn("按条件先删后写", blk_start.text)

            ok_del_start = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": "conn_demo_sqlite",
                    "tgt_conn_id": "conn_demo_sqlite",
                    "write_mode": "delete_insert",
                    "run_sync": True,
                    "tables": [
                        {
                            "src_schema": "main",
                            "src_table": "fact_transactions",
                            "tgt_schema": "main",
                            "tgt_table": "tgt_logical_nopk",
                            "where_sql": "tx_id = 'TX1001'",
                            "delete_where_sql": "tx_id = 'TX1001'",
                            "column_mappings": [
                                {"source_column": "tx_id", "target_column": "tx_id", "keep": True},
                                {"source_column": "cust_id", "target_column": "cust_id", "keep": True},
                                {"source_column": "tx_amt", "target_column": "tx_amt", "keep": True},
                            ],
                        }
                    ],
                },
            )
            self.assertEqual(ok_del_start.status_code, 200, ok_del_start.text)
            self.assertEqual(ok_del_start.json()["job"]["status"], "done", ok_del_start.json())

            # 3h) advanced.recreate_inherit_keys=False 剥离建表 DDL 主键
            pf_rec_no_k = client.post(
                "/api/modules/data_migrator/preflight",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": "conn_demo_sqlite",
                    "tgt_conn_id": "conn_demo_sqlite",
                    "write_mode": "recreate",
                    "advanced": {"recreate_inherit_keys": False},
                    "tables": [
                        {
                            "src_schema": "main",
                            "src_table": "fact_transactions",
                            "tgt_schema": "main",
                            "tgt_table": "tgt_recreate_nokey",
                            "key_columns": ["tx_id"],
                        }
                    ],
                },
            )
            self.assertEqual(pf_rec_no_k.status_code, 200, pf_rec_no_k.text)
            rec_t0 = pf_rec_no_k.json()["tables"][0]
            self.assertNotIn("PRIMARY KEY", rec_t0["create_ddl"].upper())
            self.assertFalse(rec_t0["physical_key_matched"])

            pf_rec_with_k = client.post(
                "/api/modules/data_migrator/preflight",
                json={
                    "job_mode": "db2db",
                    "src_conn_id": "conn_demo_sqlite",
                    "tgt_conn_id": "conn_demo_sqlite",
                    "write_mode": "recreate",
                    "advanced": {"recreate_inherit_keys": True},
                    "tables": [
                        {
                            "src_schema": "main",
                            "src_table": "fact_transactions",
                            "tgt_schema": "main",
                            "tgt_table": "tgt_recreate_withkey",
                            "key_columns": ["tx_id"],
                        }
                    ],
                },
            )
            self.assertEqual(pf_rec_with_k.status_code, 200, pf_rec_with_k.text)
            self.assertIn("PRIMARY KEY", pf_rec_with_k.json()["tables"][0]["create_ddl"].upper())
            self.assertTrue(pf_rec_with_k.json()["tables"][0]["physical_key_matched"])

            # 3i) Plan save/load 持久化 upsert_conflict_mode
            save_res = client.post(
                "/api/modules/data_migrator/plans",
                json={
                    "name": "逻辑键仅插新增方案",
                    "job_mode": "db2db",
                    "src_conn_id": "conn_demo_sqlite",
                    "tgt_conn_id": "conn_demo_sqlite",
                    "write_mode": "upsert",
                    "advanced": {"truncate_method": "delete", "recreate_inherit_keys": False},
                    "tables": [
                        {
                            "src_schema": "main",
                            "src_table": "fact_transactions",
                            "tgt_schema": "main",
                            "tgt_table": "tgt_logical_nopk",
                            "key_columns": ["tx_id"],
                            "upsert_conflict_mode": "skip",
                        }
                    ],
                },
            )
            self.assertEqual(save_res.status_code, 200, save_res.text)
            saved_plan = save_res.json()["item"]
            self.assertEqual(saved_plan["tables"][0]["upsert_conflict_mode"], "skip")

            plans_res = client.get("/api/modules/data_migrator/plans").json()
            reloaded = next(p for p in plans_res["items"] if p["plan_id"] == saved_plan["plan_id"])
            self.assertEqual(reloaded["tables"][0]["upsert_conflict_mode"], "skip")
            self.assertEqual(reloaded["advanced"]["truncate_method"], "delete")
            self.assertFalse(reloaded["advanced"]["recreate_inherit_keys"])

            # 3j) CSV 导入无物理 PK 表逻辑键 Upsert (empty_upsert_key_blocked + update + skip)
            csv_path = os.path.join(tmp, "logical_upsert.csv")
            with open(csv_path, "w", encoding="utf-8", newline="") as fh:
                fh.write("tx_id,cust_id,tx_amt\nTX1001,C001,321.00\nTX_CSV_NEW,C777,45.67\n")
            pf_csv_nokey = client.post(
                "/api/modules/data_migrator/preflight",
                json={
                    "job_mode": "csv_import",
                    "tgt_conn_id": "conn_demo_sqlite",
                    "write_mode": "upsert",
                    "tables": [
                        {
                            "csv_path": csv_path,
                            "tgt_schema": "main",
                            "tgt_table": "tgt_logical_nopk",
                        }
                    ],
                },
            )
            self.assertEqual(pf_csv_nokey.status_code, 200, pf_csv_nokey.text)
            self.assertTrue(pf_csv_nokey.json()["tables"][0]["empty_upsert_key_blocked"])

            client.put("/api/modules/data_migrator/sidecar", json={"enabled": False})
            csv_skip_res = client.post(
                "/api/modules/data_migrator/jobs/start",
                json={
                    "job_mode": "csv_import",
                    "tgt_conn_id": "conn_demo_sqlite",
                    "write_mode": "upsert",
                    "run_sync": True,
                    "tables": [
                        {
                            "csv_path": csv_path,
                            "tgt_schema": "main",
                            "tgt_table": "tgt_logical_nopk",
                            "key_columns": ["tx_id"],
                            "upsert_conflict_mode": "skip",
                        }
                    ],
                },
            )
            self.assertEqual(csv_skip_res.status_code, 200, csv_skip_res.text)
            self.assertEqual(csv_skip_res.json()["job"]["status"], "done", csv_skip_res.json())
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                # TX1001 保留已有值（skip），TX_CSV_NEW 被插入
                amt_1001 = conn.execute("SELECT tx_amt FROM tgt_logical_nopk WHERE tx_id = 'TX1001'").fetchone()[0]
                self.assertNotAlmostEqual(float(amt_1001), 321.0, places=2)
                row_new = conn.execute(
                    "SELECT cust_id, tx_amt, extra_keep FROM tgt_logical_nopk WHERE tx_id = 'TX_CSV_NEW'"
                ).fetchone()
                self.assertEqual(row_new[0], "C777")
                self.assertAlmostEqual(float(row_new[1]), 45.67, places=2)
                self.assertEqual(row_new[2], "orig_default")


if __name__ == "__main__":
    unittest.main()
