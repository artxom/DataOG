"""Data.O.G v4.2 数据探查在线编辑、跨库分布式四级行定位、4 位验证码与一键回滚日志全链路回归测试."""

from __future__ import annotations

import contextlib
import datetime
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from app import create_app, resolve_static_dir
from core.platform.context import PlatformContext
from core.platform.license_hub import (
    SCOPE_GLOBAL,
    ed25519_derive_pubkey,
    issue_activation_code_for_seed,
)
from core.platform.models import ColumnMeta, TableMeta
from modules.data_explorer.data_editor_sql import (
    analyze_editable_select,
    augment_select_sql_with_hidden_cols,
    build_column_edit_metadata,
    build_physical_projection_exprs,
    build_table_browse_sql,
    choose_best_logical_locator,
    get_physical_rowid_candidates,
    plan_dml_batch,
    validate_safe_sql_fragment,
)
from tests.test_modules_and_api import TestClient


def _activate_test_ctx(ctx: PlatformContext) -> None:
    seed = b"dataog-data-editor-v42-test-seed"
    ctx.license_hub._bind_test_pubkey(ed25519_derive_pubkey(seed))
    code = issue_activation_code_for_seed(
        seed,
        scope=SCOPE_GLOBAL,
        duration_days=90,
        expiry_date=datetime.date.today() + datetime.timedelta(days=89),
    )
    ctx.license_hub.activate(code)


def _create_sqlite_conn(client: TestClient, db_path: str, name: str = "测试库") -> str:
    res = client.post(
        "/api/platform/connections",
        json={
            "name": name,
            "driver_track": "NATIVE",
            "db_type": "SQLITE",
            "sqlite_path": db_path,
            "default_schema": "main",
            "auto_refresh_metadata": True,
        },
    )
    assert res.status_code == 200, res.text
    return res.json()["connection"]["connection_id"]


class TestDataEditorV42(unittest.TestCase):
    def test_single_table_select_analyzer_and_filter_guard(self) -> None:
        """验证单表 SELECT 词法识别、表达式列标记、多表/聚合/CTE 拦截与 WHERE 注入防线."""
        ok1 = analyze_editable_select("SELECT * FROM dwd.t_orders WHERE status = 'A' ORDER BY id DESC")
        self.assertTrue(ok1.is_single_table)
        self.assertEqual(ok1.schema_name, "dwd")
        self.assertEqual(ok1.table_name, "t_orders")
        self.assertTrue(ok1.has_star)

        ok2 = analyze_editable_select("SELECT u.name, u.score + 10 AS bonus FROM users u WHERE u.active = 1")
        self.assertTrue(ok2.is_single_table)
        self.assertEqual(ok2.table_name, "users")
        self.assertEqual(ok2.table_alias, "u")
        self.assertEqual(len(ok2.select_items), 2)
        self.assertEqual(ok2.select_items[0].source_column, "name")
        self.assertFalse(ok2.select_items[0].is_expression)
        self.assertTrue(ok2.select_items[1].is_expression)

        for readonly_sql in (
            "SELECT * FROM a JOIN b ON a.id = b.id",
            "SELECT * FROM a, b WHERE a.id = b.id",
            "SELECT dept, COUNT(*) FROM emp GROUP BY dept",
            "SELECT DISTINCT status FROM orders",
            "SELECT id FROM a UNION SELECT id FROM b",
            "WITH cte AS (SELECT * FROM users) SELECT * FROM cte",
            "SELECT * FROM (SELECT * FROM users) sub",
            "SELECT 1; SELECT 2",
            "SELECT 1 + 1",
        ):
            r = analyze_editable_select(readonly_sql)
            self.assertFalse(r.is_single_table, f"应判只读: {readonly_sql}")
            self.assertTrue(r.readonly_reason)

        # WHERE / ORDER BY 片段注入防线
        self.assertEqual(validate_safe_sql_fragment("status = 'A' AND amount > 10"), "status = 'A' AND amount > 10")
        for bad_frag in (
            "1=1; DROP TABLE users",
            "1=1 UNION SELECT * FROM sqlite_master",
            "1=1) OR (1=1",
        ):
            with self.assertRaises(ValueError):
                validate_safe_sql_fragment(bad_frag)

    def test_cross_dialect_distributed_locator_dws_pg_oracle_mysql(self) -> None:
        """验证 DWS 分布式行/列存、分布键锁定、PG 分区 MVCC 回滚、Oracle ROWID 与 MySQL 全字段回退."""
        # 1. 华为 DWS 分布式行存无主键表：采用 (xc_node_id, tableoid, ctid)，且分布键禁止原地 UPDATE
        dws_row_meta = TableMeta(
            schema_name="dwd",
            table_name="t_dist_orders",
            exists=True,
            orientation="ROW",
            distribute_keys=["cust_id"],
            primary_keys=[],
            unique_keys=[],
            columns=[
                ColumnMeta(1, "cust_id", "varchar(32)", is_not_null=True),
                ColumnMeta(2, "amt", "numeric(18,2)", is_not_null=False),
                ColumnMeta(3, "raw_bin", "bytea", is_not_null=False),
            ],
        )
        cands = get_physical_rowid_candidates("DWS", dws_row_meta)
        self.assertEqual([c[0] for c in cands[0].columns], ["xc_node_id", "tableoid", "ctid"])

        col_meta = build_column_edit_metadata(["cust_id", "amt", "raw_bin"], dws_row_meta, "DWS")
        self.assertFalse(col_meta[0]["editable_update"])
        self.assertTrue(col_meta[0]["editable_insert"])
        self.assertTrue(col_meta[0]["is_distribute_key"])
        self.assertTrue(col_meta[1]["editable_update"])
        self.assertFalse(col_meta[2]["editable_update"])  # bytea 只读保护

        # 后端纵深防御：禁止直接 UPDATE DWS 分布键
        with self.assertRaises(ValueError):
            plan_dml_batch(
                db_type="DWS",
                driver_track="NATIVE",
                meta=dws_row_meta,
                locator_tier="PHYSICAL_ROWID",
                locator_columns=["xc_node_id", "tableoid", "ctid"],
                operations=[
                    {
                        "op_type": "UPDATE",
                        "before_row": {"cust_id": "C1", "amt": "100.00"},
                        "changes": {"cust_id": "C2"},
                        "row_token": {"physical": {"xc_node_id": "1024", "tableoid": "16384", "ctid": "(0,1)"}},
                    }
                ],
            )

        # DWS 合法更新非分布键：正向用 (xc_node_id, tableoid, ctid)，MVCC 逆向回滚自动改用新值全字段
        planned_dws, _ = plan_dml_batch(
            db_type="DWS",
            driver_track="NATIVE",
            meta=dws_row_meta,
            locator_tier="PHYSICAL_ROWID",
            locator_columns=["xc_node_id", "tableoid", "ctid"],
            operations=[
                {
                    "op_type": "UPDATE",
                    "before_row": {"cust_id": "C1", "amt": "100.00"},
                    "changes": {"amt": "188.50"},
                    "row_token": {"physical": {"xc_node_id": "1024", "tableoid": "16384", "ctid": "(0,1)"}},
                }
            ],
        )
        self.assertIn("xc_node_id = CAST(%s AS integer)", planned_dws[0].forward_sql_exec)
        self.assertIn("tableoid = CAST(%s AS oid)", planned_dws[0].forward_sql_exec)
        self.assertIn("ctid = CAST(%s AS tid)", planned_dws[0].forward_sql_exec)
        self.assertNotIn("ctid", planned_dws[0].rollback_sql_exec)
        self.assertIn('"cust_id" = %s', planned_dws[0].rollback_sql_exec)
        self.assertIn('"amt" = %s', planned_dws[0].rollback_sql_exec)

        # 2. DWS 列存表跳过物理行号
        dws_col_meta = TableMeta(schema_name="dwd", table_name="t_col", exists=True, orientation="COLUMN")
        self.assertEqual(get_physical_rowid_candidates("DWS", dws_col_meta), [])

        # 3. Oracle 物理 ROWID + ROWNUM 分页
        ora_meta = TableMeta(
            schema_name="HR",
            table_name="EMP",
            exists=True,
            columns=[ColumnMeta(1, "EMP_NAME", "VARCHAR2(64)")],
        )
        ora_cands = get_physical_rowid_candidates("ORACLE", ora_meta)
        self.assertEqual(ora_cands[0].columns, (("ROWID", "rowid"),))
        ora_projs = build_physical_projection_exprs(ora_cands[0])
        ora_exec, _ = build_table_browse_sql("ORACLE", "HR", "EMP", page=2, page_size=50, hidden_projections=ora_projs)
        self.assertIn("ROWIDTOCHAR", ora_exec)
        self.assertIn("ROWNUM", ora_exec)
        ora_plan, _ = plan_dml_batch(
            db_type="ORACLE",
            driver_track="JDBC",
            meta=ora_meta,
            locator_tier="PHYSICAL_ROWID",
            locator_columns=["ROWID"],
            operations=[
                {
                    "op_type": "DELETE",
                    "before_row": {"EMP_NAME": "Alice"},
                    "row_token": {"physical": {"ROWID": "AAAR3sAAEAAAACXAAA"}},
                }
            ],
        )
        self.assertIn("ROWID = CHARTOROWID(?)", ora_plan[0].forward_sql_exec)

        # 4. MySQL 无主键有非空唯一索引 -> Tier 2 UNIQUE_KEY；可空唯一索引不作为 Tier 2
        mysql_meta = TableMeta(
            schema_name="biz",
            table_name="accounts",
            exists=True,
            primary_keys=[],
            unique_keys=[["nullable_email"], ["tenant_id", "acct_no"]],
            columns=[
                ColumnMeta(1, "nullable_email", "varchar(128)", is_not_null=False),
                ColumnMeta(2, "tenant_id", "varchar(32)", is_not_null=True),
                ColumnMeta(3, "acct_no", "varchar(32)", is_not_null=True),
            ],
        )
        tier, cols, _ = choose_best_logical_locator(mysql_meta)
        self.assertEqual(tier, "UNIQUE_KEY")
        self.assertEqual(cols, ["tenant_id", "acct_no"])
        self.assertEqual(get_physical_rowid_candidates("MYSQL", mysql_meta), [])

        # 5. 单表部分列 SELECT 静默补列
        sel_an = analyze_editable_select("SELECT name FROM users WHERE active = 1")
        aug = augment_select_sql_with_hidden_cols(
            "SELECT name FROM users WHERE active = 1",
            sel_an,
            "PGSQL",
            [('{alias}."id"', "__dog_k_0_id")],
        )
        self.assertIn('users."id" AS "__dog_k_0_id"', aug)

    def test_end_to_end_browse_paging_edit_captcha_conflict_and_rollback(self) -> None:
        """端到端测试：分页筛选、唯一键四级探测、纯 UPDATE 直提、INSERT/DELETE 4 位验证码、并发/重复行回滚与私有库日志隔离."""
        with tempfile.TemporaryDirectory() as tmp:
            priv_root = os.path.join(tmp, "priv_vault")
            biz_db = os.path.join(tmp, "biz_test.sqlite3")

            # 准备 4 种典型表结构：PK 表、无 PK 非空唯一键表、无 PK 无 UK 物理 rowid 表、WITHOUT ROWID/全字段重复行测试表
            with contextlib.closing(sqlite3.connect(biz_db)) as conn:
                conn.executescript(
                    """
                    CREATE TABLE users_pk (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        score INTEGER DEFAULT 60,
                        remark TEXT
                    );
                    INSERT INTO users_pk (name, score, remark) VALUES
                        ('Alice', 90, 'vip'),
                        ('Bob', 80, NULL),
                        ('Carol', 70, ''),
                        ('Dave', 85, 'ok'),
                        ('Eve', 95, 'top');

                    CREATE TABLE items_uk (
                        sku TEXT NOT NULL,
                        title TEXT NOT NULL,
                        price INTEGER NOT NULL
                    );
                    CREATE UNIQUE INDEX idx_items_uk_sku ON items_uk (sku);
                    INSERT INTO items_uk (sku, title, price) VALUES
                        ('SKU-1', 'Apple', 10),
                        ('SKU-2', 'Banana', 20);

                    CREATE TABLE logs_keyless (
                        tag TEXT,
                        val INTEGER
                    );
                    INSERT INTO logs_keyless (tag, val) VALUES
                        ('dup', 100),
                        ('dup', 100),
                        ('uniq', 200);

                    CREATE VIEW v_users AS SELECT id, name FROM users_pk;
                    """
                )
                conn.commit()

            app = create_app(private_root=priv_root)
            ctx: PlatformContext = app.state.platform_ctx
            _activate_test_ctx(ctx)
            client = TestClient(app)
            cid = _create_sqlite_conn(client, biz_db, "本地业务库")

            # --- 1. 快速 WHERE 筛选 + 服务端分页 ---
            p1 = client.post(
                "/api/modules/data_explorer/editor/browse",
                json={
                    "connection_id": cid,
                    "schema_name": "main",
                    "table_name": "users_pk",
                    "where_clause": "score >= 80",
                    "order_by": "id ASC",
                    "page": 1,
                    "page_size": 2,
                },
            )
            self.assertEqual(p1.status_code, 200, p1.text)
            b1 = p1.json()
            self.assertEqual(b1["result"]["row_count"], 2)
            self.assertTrue(b1["edit_context"]["editable"])
            self.assertEqual(b1["edit_context"]["locator_tier"], "PRIMARY_KEY")
            self.assertEqual(b1["edit_context"]["locator_columns"], ["id"])
            self.assertTrue(b1["edit_context"]["pagination"]["has_more"])
            self.assertFalse(b1["edit_context"]["pagination"]["has_prev"])

            p2 = client.post(
                "/api/modules/data_explorer/editor/browse",
                json={
                    "connection_id": cid,
                    "schema_name": "main",
                    "table_name": "users_pk",
                    "where_clause": "score >= 80",
                    "order_by": "id ASC",
                    "page": 2,
                    "page_size": 2,
                },
            )
            self.assertEqual(p2.status_code, 200)
            b2 = p2.json()
            self.assertEqual(b2["result"]["row_count"], 2)
            self.assertTrue(b2["edit_context"]["pagination"]["has_prev"])
            self.assertFalse(b2["edit_context"]["pagination"]["has_more"])

            # 视图浏览自动锁定只读
            pv = client.post(
                "/api/modules/data_explorer/editor/browse",
                json={"connection_id": cid, "schema_name": "main", "table_name": "v_users"},
            )
            self.assertEqual(pv.status_code, 200)
            self.assertFalse(pv.json()["edit_context"]["editable"])
            self.assertIn("视图", pv.json()["edit_context"]["readonly_reason"])

            # --- 2. 唯一索引表自动命中 Tier 2 UNIQUE_KEY ---
            p_uk = client.post(
                "/api/modules/data_explorer/editor/browse",
                json={"connection_id": cid, "schema_name": "main", "table_name": "items_uk"},
            )
            self.assertEqual(p_uk.status_code, 200, p_uk.text)
            self.assertEqual(p_uk.json()["edit_context"]["locator_tier"], "UNIQUE_KEY")
            self.assertEqual(p_uk.json()["edit_context"]["locator_columns"], ["sku"])

            # --- 3. 自由单表部分列 SELECT 自动静默补主键并可编辑 ---
            q_part = client.post(
                "/api/modules/data_explorer/editor/query",
                json={"connection_id": cid, "sql": "SELECT name, score FROM users_pk WHERE name = 'Alice'"},
            )
            self.assertEqual(q_part.status_code, 200, q_part.text)
            qp = q_part.json()
            self.assertEqual([c["name"] for c in qp["result"]["columns"]], ["name", "score"])
            self.assertEqual(qp["edit_context"]["locator_tier"], "PRIMARY_KEY")
            self.assertEqual(qp["edit_context"]["row_tokens"][0]["keys"]["id"], 1)

            # --- 4. 纯 UPDATE 免验证码直接提交 + 自动落盘回滚日志 ---
            c_upd = client.post(
                "/api/modules/data_explorer/editor/commit",
                json={
                    "connection_id": cid,
                    "schema_name": "main",
                    "table_name": "users_pk",
                    "locator_tier": "PRIMARY_KEY",
                    "locator_columns": ["id"],
                    "operations": [
                        {
                            "op_type": "UPDATE",
                            "row_ref": "orig:0",
                            "before_row": {"name": "Alice", "score": 90},
                            "changes": {"score": 99},
                            "row_token": qp["edit_context"]["row_tokens"][0],
                        }
                    ],
                },
            )
            self.assertEqual(c_upd.status_code, 200, c_upd.text)
            upd_batch_id = c_upd.json()["batch"]["batch_id"]
            with contextlib.closing(sqlite3.connect(biz_db)) as conn:
                self.assertEqual(conn.execute("SELECT score FROM users_pk WHERE id = 1").fetchone()[0], 99)

            # --- 5. 包含 INSERT + DELETE：缺验证码 / 错验证码拦截，正确 4 位码放行 ---
            mixed_ops = [
                {
                    "op_type": "INSERT",
                    "row_ref": "ins:ins_1",
                    "after_row": {"id": None, "name": "Frank", "score": None, "remark": "newbie"},
                },
                {
                    "op_type": "DELETE",
                    "row_ref": "orig:1",
                    "before_row": {"id": 2, "name": "Bob", "score": 80, "remark": None},
                },
            ]
            # 预览接口标明 requires_captcha = True
            prev_res = client.post(
                "/api/modules/data_explorer/editor/preview-changes",
                json={
                    "connection_id": cid,
                    "schema_name": "main",
                    "table_name": "users_pk",
                    "locator_tier": "PRIMARY_KEY",
                    "locator_columns": ["id"],
                    "operations": mixed_ops,
                },
            )
            self.assertEqual(prev_res.status_code, 200)
            self.assertTrue(prev_res.json()["preview"]["requires_captcha"])
            self.assertEqual(prev_res.json()["preview"]["insert_count"], 1)
            self.assertEqual(prev_res.json()["preview"]["delete_count"], 1)

            # 无验证码直接提交 -> 400 INVALID_VERIFICATION_CODE
            no_cap = client.post(
                "/api/modules/data_explorer/editor/commit",
                json={
                    "connection_id": cid,
                    "schema_name": "main",
                    "table_name": "users_pk",
                    "locator_tier": "PRIMARY_KEY",
                    "locator_columns": ["id"],
                    "operations": mixed_ops,
                },
            )
            self.assertEqual(no_cap.status_code, 400)
            self.assertEqual(no_cap.json()["error_code"], "INVALID_VERIFICATION_CODE")

            # 获取 4 位纯数字验证码
            ch_res = client.post(
                "/api/modules/data_explorer/editor/challenge",
                json={
                    "action_kind": "commit",
                    "connection_id": cid,
                    "schema_name": "main",
                    "table_name": "users_pk",
                },
            )
            self.assertEqual(ch_res.status_code, 200)
            chal_id = ch_res.json()["challenge_id"]
            chal_code = ch_res.json()["code"]
            self.assertRegex(chal_code, r"^\d{4}$")

            # 错验证码 -> 400
            bad_code = "0000" if chal_code != "0000" else "9999"
            bad_cap = client.post(
                "/api/modules/data_explorer/editor/commit",
                json={
                    "connection_id": cid,
                    "schema_name": "main",
                    "table_name": "users_pk",
                    "locator_tier": "PRIMARY_KEY",
                    "locator_columns": ["id"],
                    "operations": mixed_ops,
                    "challenge_id": chal_id,
                    "verification_code": bad_code,
                },
            )
            self.assertEqual(bad_cap.status_code, 400)
            self.assertEqual(bad_cap.json()["error_code"], "INVALID_VERIFICATION_CODE")

            # 正确验证码 -> 提交成功（自增 id 与 DEFAULT score 自动生成并记录精确回滚 SQL）
            ok_cap = client.post(
                "/api/modules/data_explorer/editor/commit",
                json={
                    "connection_id": cid,
                    "schema_name": "main",
                    "table_name": "users_pk",
                    "locator_tier": "PRIMARY_KEY",
                    "locator_columns": ["id"],
                    "operations": mixed_ops,
                    "challenge_id": chal_id,
                    "verification_code": chal_code,
                    "note": "新增 Frank 并移除 Bob",
                },
            )
            self.assertEqual(ok_cap.status_code, 200, ok_cap.text)
            mixed_batch = ok_cap.json()["batch"]
            mixed_batch_id = mixed_batch["batch_id"]
            self.assertEqual(mixed_batch["insert_count"], 1)
            self.assertEqual(mixed_batch["delete_count"], 1)
            with contextlib.closing(sqlite3.connect(biz_db)) as conn:
                frank = conn.execute("SELECT id, score FROM users_pk WHERE name = 'Frank'").fetchone()
                self.assertIsNotNone(frank)
                self.assertEqual(frank[1], 60)  # 省略 DEFAULT 列生效！
                self.assertIsNone(conn.execute("SELECT id FROM users_pk WHERE id = 2").fetchone())

            # --- 6. 无主键表：Tier 3 物理 rowid 精准修改一条重复行；强行按 ALL_COLUMNS 遇重复行则 409 拦截回滚 ---
            p_kl = client.post(
                "/api/modules/data_explorer/editor/browse",
                json={"connection_id": cid, "schema_name": "main", "table_name": "logs_keyless"},
            )
            self.assertEqual(p_kl.status_code, 200)
            kl_ctx = p_kl.json()["edit_context"]
            self.assertEqual(kl_ctx["locator_tier"], "PHYSICAL_ROWID")
            self.assertEqual([c["name"] for c in p_kl.json()["result"]["columns"]], ["tag", "val"])

            # 用物理 rowid 仅修改第 1 条 ('dup', 100) -> 222，不影响第 2 条完全相同的 ('dup', 100)！
            c_rid = client.post(
                "/api/modules/data_explorer/editor/commit",
                json={
                    "connection_id": cid,
                    "schema_name": "main",
                    "table_name": "logs_keyless",
                    "locator_tier": "PHYSICAL_ROWID",
                    "locator_columns": kl_ctx["locator_columns"],
                    "operations": [
                        {
                            "op_type": "UPDATE",
                            "row_ref": "orig:0",
                            "before_row": {"tag": "dup", "val": 100},
                            "changes": {"val": 222},
                            "row_token": kl_ctx["row_tokens"][0],
                        }
                    ],
                },
            )
            self.assertEqual(c_rid.status_code, 200, c_rid.text)
            with contextlib.closing(sqlite3.connect(biz_db)) as conn:
                vals = sorted(r[0] for r in conn.execute("SELECT val FROM logs_keyless WHERE tag = 'dup'").fetchall())
                self.assertEqual(vals, [100, 222])

            # 复原为两条完全一样的 ('dup', 100) 并测试 ALL_COLUMNS 遇重复行 409 原子回滚守卫
            with contextlib.closing(sqlite3.connect(biz_db)) as conn:
                conn.execute("UPDATE logs_keyless SET val = 100 WHERE tag = 'dup'")
                conn.commit()
            c_dup_conflict = client.post(
                "/api/modules/data_explorer/editor/commit",
                json={
                    "connection_id": cid,
                    "schema_name": "main",
                    "table_name": "logs_keyless",
                    "locator_tier": "ALL_COLUMNS",
                    "locator_columns": ["tag", "val"],
                    "operations": [
                        {
                            "op_type": "UPDATE",
                            "row_ref": "orig:2",
                            "before_row": {"tag": "uniq", "val": 200},
                            "changes": {"val": 999},
                        },
                        {
                            "op_type": "UPDATE",
                            "row_ref": "orig:0",
                            "before_row": {"tag": "dup", "val": 100},
                            "changes": {"val": 333},
                        },
                    ],
                },
            )
            self.assertEqual(c_dup_conflict.status_code, 409)
            self.assertEqual(c_dup_conflict.json()["error_code"], "ROW_MATCH_CONFLICT")
            self.assertEqual(c_dup_conflict.json()["failed_row_ref"], "orig:0")
            self.assertEqual(c_dup_conflict.json()["matched_rows"], 2)
            # 确认同一批次内第 1 条合法修改 ('uniq', 200 -> 999) 也已完整回滚！
            with contextlib.closing(sqlite3.connect(biz_db)) as conn:
                self.assertEqual(
                    conn.execute("SELECT val FROM logs_keyless WHERE tag = 'uniq'").fetchone()[0],
                    200,
                )

            # --- 7. 变更日志查询、Layer 2 私有库隔离（工作区导出零泄露）与一键在线回滚 ---
            logs_res = client.get(f"/api/modules/data_explorer/editor/logs?connection_id={cid}&table_name=users_pk")
            self.assertEqual(logs_res.status_code, 200)
            self.assertEqual(len(logs_res.json()["batches"]), 2)

            # 校验导出的团队共享工作区 .dataog.db 中绝不泄露私有日志表或业务行内容
            exp = client.get("/api/platform/workspaces/export?include_metadata_cache=true")
            self.assertEqual(exp.status_code, 200)
            self.assertNotIn(b"explorer_edit_batches", exp.content)
            self.assertNotIn(b"explorer_edit_items", exp.content)
            self.assertNotIn("新增 Frank 并移除 Bob".encode("utf-8"), exp.content)

            # 一键在线回滚 mixed_batch（需 4 位验证码）
            rb_ch = client.post(
                "/api/modules/data_explorer/editor/challenge",
                json={"action_kind": "rollback", "batch_id": mixed_batch_id},
            ).json()
            rb_res = client.post(
                f"/api/modules/data_explorer/editor/logs/{mixed_batch_id}/rollback",
                json={
                    "challenge_id": rb_ch["challenge_id"],
                    "verification_code": rb_ch["code"],
                    "note": "测试一键回滚",
                },
            )
            self.assertEqual(rb_res.status_code, 200, rb_res.text)
            self.assertEqual(rb_res.json()["original_batch"]["status"], "ROLLED_BACK")
            self.assertEqual(rb_res.json()["rollback_batch"]["batch_kind"], "ROLLBACK")

            # 验证数据库恢复到混合提交前状态：Bob 回来、Frank 删除！
            with contextlib.closing(sqlite3.connect(biz_db)) as conn:
                bob = conn.execute("SELECT name, score, remark FROM users_pk WHERE id = 2").fetchone()
                self.assertEqual(bob, ("Bob", 80, None))
                self.assertIsNone(conn.execute("SELECT id FROM users_pk WHERE name = 'Frank'").fetchone())

            # 禁止重复回滚同一批次
            rb_ch2 = client.post(
                "/api/modules/data_explorer/editor/challenge",
                json={"action_kind": "rollback", "batch_id": mixed_batch_id},
            ).json()
            rb_dup = client.post(
                f"/api/modules/data_explorer/editor/logs/{mixed_batch_id}/rollback",
                json={"challenge_id": rb_ch2["challenge_id"], "verification_code": rb_ch2["code"]},
            )
            self.assertEqual(rb_dup.status_code, 400)

            # 同时回滚纯 UPDATE 批次，确认 Alice score 还原为 90
            rb_u_ch = client.post(
                "/api/modules/data_explorer/editor/challenge",
                json={"action_kind": "rollback", "batch_id": upd_batch_id},
            ).json()
            rb_u = client.post(
                f"/api/modules/data_explorer/editor/logs/{upd_batch_id}/rollback",
                json={"challenge_id": rb_u_ch["challenge_id"], "verification_code": rb_u_ch["code"]},
            )
            self.assertEqual(rb_u.status_code, 200, rb_u.text)
            with contextlib.closing(sqlite3.connect(biz_db)) as conn:
                self.assertEqual(conn.execute("SELECT score FROM users_pk WHERE id = 1").fetchone()[0], 90)

    def test_frontend_data_editor_grid_runtime_and_zero_xss(self) -> None:
        """验证前端在线编辑组件零 XSS/阻塞弹窗，并在 Node.js 中真实执行草稿增删改与载荷组装."""
        static_dir = resolve_static_dir()
        checked_files = [
            os.path.join(static_dir, "js", "api", "explorer_api.js"),
            os.path.join(static_dir, "js", "views", "sql_console_view.js"),
            os.path.join(static_dir, "js", "views", "explorer", "data_editor_grid.js"),
            os.path.join(static_dir, "js", "views", "explorer", "data_editor_modals.js"),
            os.path.join(static_dir, "js", "views", "explorer", "clipboard_table_parser.js"),
            os.path.join(static_dir, "js", "views", "explorer", "paste_rows_modal.js"),
            os.path.join(static_dir, "js", "views", "explorer", "edit_changelog_panel.js"),
        ]
        for fpath in checked_files:
            with open(fpath, encoding="utf-8") as fh:
                src = fh.read()
            for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "window.alert", "window.confirm", "window.prompt"):
                self.assertNotIn(banned, src, f"{fpath} 违反安全红线: {banned}")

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
  closest() { return null; }
  focus() {}
  select() {}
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
const { DataEditorGrid } = await imp("static/js/views/explorer/data_editor_grid.js");

const grid = new DataEditorGrid();
grid.setData(
  {
    connection_id: "conn-1",
    columns: [{ name: "id" }, { name: "name" }, { name: "note" }],
    rows: [
      [1, "Alice", null],
      [2, "Bob", "old"],
    ],
    row_count: 2,
  },
  {
    editable: true,
    connection_id: "conn-1",
    schema_name: "main",
    table_name: "users",
    locator_tier: "PRIMARY_KEY",
    locator_columns: ["id"],
    row_tokens: [{}, {}],
    column_meta: [
      { index: 0, name: "id", source_column: "id", is_primary_key: true, is_auto_increment: true, editable_update: true, editable_insert: true },
      { index: 1, name: "name", source_column: "name", editable_update: true, editable_insert: true },
      { index: 2, name: "note", source_column: "note", editable_update: true, editable_insert: true },
    ],
    pagination: { mode: "table_browse", page: 1, page_size: 50, has_prev: false, has_more: false },
  }
);

// 1. 修改单元格：NULL -> "" 必须识别为脏修改；还原为 NULL 自动清除脏状态
grid._setOrigCellValue(0, 2, "");
if (grid.getPendingSummary().updateCellCount !== 1) throw new Error("NULL -> empty string should mark dirty");
grid._setOrigCellValue(0, 2, null);
if (grid.getPendingSummary().totalOps !== 0) throw new Error("Revert to NULL should clear dirty");

// 2. 修改第 0 行 + 标记删除第 1 行 + 复制第 0 行新增
grid._setOrigCellValue(0, 1, "Alice2");
grid.selectedRowRef = "orig:1";
grid.toggleDeleteSelectedRow();
grid.addNewRow("orig:0");

const summary = grid.getPendingSummary();
if (summary.updateRowCount !== 1 || summary.deleteCount !== 1 || summary.insertCount !== 1 || !summary.hasInsertOrDelete) {
  throw new Error(`Unexpected pending summary: ${JSON.stringify(summary)}`);
}

const payload = grid.buildOperationsPayload();
const types = payload.operations.map((o) => o.op_type).sort().join(",");
if (types !== "DELETE,INSERT,UPDATE") {
  throw new Error(`Unexpected operations payload types: ${types}`);
}
// 复制行时应自动清空自增主键 id
const insOp = payload.operations.find((o) => o.op_type === "INSERT");
if (insOp.after_row.id !== null || insOp.after_row.name !== "Alice2") {
  throw new Error(`Clone row did not clear auto-inc PK or copy updated value: ${JSON.stringify(insOp.after_row)}`);
}
grid.destroy();
console.log("DATA_EDITOR_GRID_NODE_OK");
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", node_script, project_root],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node 前端在线编辑网格测试失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("DATA_EDITOR_GRID_NODE_OK", proc.stdout)

    def test_sidebar_resizer_and_ignore_other_schemas_ui_via_node(self) -> None:
        """验证「忽略其他」按钮与全局统一 SidebarResizer（数据探查 / 数据落标 / 系统配置 / AI 助手）在 Node.js 中真实交互."""
        static_dir = resolve_static_dir()
        for rel in (
            ("js", "ui", "sidebar_resizer.js"),
            ("js", "ui", "database_tree.js"),
            ("js", "views", "sql_console_view.js"),
            ("js", "views", "standard_migrator_view.js"),
            ("js", "views", "settings_view.js"),
            ("js", "apps", "ai_assistant", "view.js"),
        ):
            fpath = os.path.join(static_dir, *rel)
            with open(fpath, encoding="utf-8") as fh:
                src = fh.read()
            self.assertNotRegex(
                src,
                r"\.(?:innerHTML|outerHTML)\b|\.insertAdjacentHTML\s*\(|\bwindow\.(?:alert|confirm|prompt)\s*\(",
                f"{fpath} 违反零 XSS/非阻塞红线",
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
    this.value = "";
    this.hidden = false;
    this.textContent = "";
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
  removeEventListener(e, fn) {
    const arr = this.listeners.get(e);
    if (arr) this.listeners.set(e, arr.filter((x) => x !== fn));
  }
  dispatchEvent(ev) {
    const evt = { preventDefault() {}, stopPropagation() {}, ...ev };
    for (const fn of [...(this.listeners.get(evt.type) || [])]) fn(evt);
  }
  getBoundingClientRect() {
    const w = parseFloat(this.style.width) || (this.className.includes("mac-split-view") ? 1400 : 248);
    return { width: w, height: 600, left: 0, top: 0, right: w, bottom: 600 };
  }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  closest() { return null; }
  focus() {}
}

function findAll(node, pred, out = []) {
  if (!node) return out;
  if (pred(node)) out.push(node);
  for (const ch of node.children || []) findAll(ch, pred, out);
  return out;
}

const winListeners = new Map();
const storageMap = new Map();
globalThis.Node = MockNode;
globalThis.localStorage = {
  getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
  setItem: (k, v) => storageMap.set(k, String(v)),
};
globalThis.window = {
  innerWidth: 1400,
  innerHeight: 900,
  addEventListener(e, fn) { (winListeners.get(e) || winListeners.set(e, []).get(e)).push(fn); },
  removeEventListener(e, fn) {
    const arr = winListeners.get(e);
    if (arr) winListeners.set(e, arr.filter((x) => x !== fn));
  },
  dispatchEvent(ev) {
    for (const fn of [...(winListeners.get(ev.type) || [])]) fn(ev);
  },
};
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

let serverIgnored = [];
const allSchemas = ["public", "ods", "tmp_bak"];
const allTables = [
  { schema_name: "public", table_name: "t_main", object_type: "TABLE" },
  { schema_name: "ods", table_name: "t_ods", object_type: "TABLE" },
  { schema_name: "tmp_bak", table_name: "t_tmp", object_type: "TABLE" },
];
const putCalls = [];

globalThis.fetch = async (url, opts = {}) => {
  const method = String(opts.method || "GET").toUpperCase();
  if (method === "PUT" && String(url).includes("/ignored-schemas")) {
    const body = JSON.parse(opts.body || "{}");
    serverIgnored = body.ignored_schemas || [];
    putCalls.push([...serverIgnored]);
    const igSet = new Set(serverIgnored.map((s) => s.toLowerCase()));
    const tree = {
      schemas: allSchemas.filter((s) => !igSet.has(s)).map((s) => ({ schema_name: s })),
      tables: allTables.filter((t) => !igSet.has(t.schema_name)),
      ignored_schemas: [...serverIgnored],
    };
    const payload = {
      ok: true,
      connections: [{ connection_id: "c1", name: "PG测试", db_type: "PGSQL", default_schema: "public", ignored_schemas: [...serverIgnored] }],
      catalog_tree: tree,
      message: "ok",
    };
    return { ok: true, status: 200, headers: new Headers({ "content-type": "application/json" }), json: async () => payload };
  }
  return { ok: true, status: 200, headers: new Headers({ "content-type": "application/json" }), json: async () => ({ ok: true }) };
};

const root = process.argv[1];
const imp = (rel) => import(pathToFileURL(path.join(root, rel)).href);
const { store } = await imp("static/js/core/state.js");
const { SqlConsoleView } = await imp("static/js/views/sql_console_view.js");
const { SettingsView } = await imp("static/js/views/settings_view.js");
const { AiAssistantView } = await imp("static/js/apps/ai_assistant/view.js");

store.state.connections = [
  { connection_id: "c1", name: "PG测试", db_type: "PGSQL", default_schema: "public", ignored_schemas: [] },
];
store.state.catalogTrees = {
  c1: {
    schemas: allSchemas.map((s) => ({ schema_name: s })),
    tables: allTables,
    ignored_schemas: [],
  },
};

// 1. 数据探查 (SqlConsoleView)：左侧可拖拽调宽 + 隐藏时同步隐藏分隔条 + 「忽略其他」
const exp = new SqlConsoleView();
exp.dbTree.expandedConns.add("c1");
exp.dbTree.renderTreeBody();
exp.render();

if (exp.root.children.length !== 3 || exp.root.children[1] !== exp.sidebarResizer) {
  throw new Error("SqlConsoleView should render [treeHost, sidebarResizer, rightPane]");
}
if (!exp.treeHost.classList.contains("is-resizable")) {
  throw new Error("SqlConsoleView treeHost should have is-resizable class");
}

// 拖拽宽度 248 -> 348 并持久化
exp.sidebarResizer.dispatchEvent({ type: "pointerdown", button: 0, clientX: 248, pointerId: 1 });
globalThis.window.dispatchEvent({ type: "pointermove", clientX: 348 });
globalThis.window.dispatchEvent({ type: "pointerup", clientX: 348 });
if (exp.treeHost.style.width !== "348px" || storageMap.get("dataog:explorer:sidebar_width") !== "348") {
  throw new Error(`Expected explorer sidebar 348px persisted, got width=${exp.treeHost.style.width} storage=${storageMap.get("dataog:explorer:sidebar_width")}`);
}

// 双击恢复默认 248px；Home 键缩至 180px
exp.sidebarResizer.dispatchEvent({ type: "dblclick" });
if (exp.treeHost.style.width !== "248px") throw new Error("Expected dblclick reset to 248px");
exp.sidebarResizer.dispatchEvent({ type: "keydown", key: "Home" });
if (exp.treeHost.style.width !== "180px") throw new Error("Expected Home key to clamp to 180px");

// 隐藏侧栏时应连同 sidebarResizer 一起隐藏
exp.sidebarVisible = false;
exp.render();
if (exp.root.children.length !== 1) throw new Error("Expected only rightPane when sidebarVisible=false");
exp.sidebarVisible = true;
exp.render();

// 即使搜索框筛选出单个 Schema（public），点击「忽略其他」仍应把 ods 和 tmp_bak 一并忽略！
exp.dbTree.filterText = "public";
exp.dbTree.renderTreeBody();
const ignoreOtherBtn = findAll(
  exp.treeHost,
  (n) => n.tagName === "BUTTON" && n.dataset?.ignoreOtherSchema === "public"
)[0];
if (!ignoreOtherBtn) {
  throw new Error("Expected 忽略其他 button on public schema row");
}
ignoreOtherBtn.dispatchEvent({ type: "click" });
await new Promise((r) => setTimeout(r, 20));

if (putCalls.length !== 1 || putCalls[0].sort().join(",") !== "ods,tmp_bak") {
  throw new Error(`Expected PUT ignored-schemas ['ods','tmp_bak'], got ${JSON.stringify(putCalls)}`);
}
exp.dbTree.filterText = "";
exp.dbTree.renderTreeBody();
const remainingOtherBtns = findAll(
  exp.treeHost,
  (n) => n.tagName === "BUTTON" && Boolean(n.dataset?.ignoreOtherSchema)
);
if (remainingOtherBtns.length !== 0) {
  throw new Error("When only 1 schema remains visible, 忽略其他 button should not render");
}
exp.destroy();

// 2. 系统配置 (SettingsView) 与 AI 助手 (AiAssistantView) 均具备统一可拖拽侧栏
const sv = new SettingsView();
sv.render();
if (sv.root.children.length !== 3 || sv.root.children[1] !== sv.sidebarResizer) {
  throw new Error("SettingsView should render [sidebar, sidebarResizer, pane]");
}
sv.sidebarResizer.dispatchEvent({ type: "keydown", key: "ArrowRight" });
if (storageMap.get("dataog:settings:sidebar_width") !== "226") {
  throw new Error(`Expected SettingsView sidebar 226px, got ${storageMap.get("dataog:settings:sidebar_width")}`);
}
sv.destroy();

const av = new AiAssistantView();
av.render();
if (av.root.children[1] !== av.sidebarResizer) {
  throw new Error("AiAssistantView should render sidebarResizer right after sidebar");
}
av.sidebarResizer.dispatchEvent({ type: "keydown", key: "ArrowRight" });
if (storageMap.get("dataog:ai_assistant:sidebar_width") !== "258") {
  throw new Error(`Expected AiAssistantView sidebar 258px, got ${storageMap.get("dataog:ai_assistant:sidebar_width")}`);
}
av.destroy();

console.log("SIDEBAR_RESIZER_AND_IGNORE_OTHER_OK");
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", node_script, project_root],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node 侧栏拖拽与忽略其他 Schema 验证失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("SIDEBAR_RESIZER_AND_IGNORE_OTHER_OK", proc.stdout)

    def test_clipboard_multi_row_paste_insert_end_to_end(self) -> None:
        """验证 Excel/CSV 多行粘贴解析、中文注释表头识别、自增列自动跳过、顺序保真与 500+ 行批量提交回滚."""
        # 1. 后端 build_column_edit_metadata 透出 column_comment 供中文表头智能匹配
        meta_with_comments = TableMeta(
            schema_name="main",
            table_name="users_cn",
            exists=True,
            primary_keys=["id"],
            columns=[
                ColumnMeta(1, "id", "INTEGER", is_primary_key=True, is_not_null=True, column_comment="编号"),
                ColumnMeta(2, "name", "TEXT", is_not_null=True, column_comment="姓名"),
                ColumnMeta(3, "score", "INTEGER", column_default="60", column_comment="分数"),
                ColumnMeta(4, "remark", "TEXT", column_comment="备注"),
            ],
        )
        cm_list = build_column_edit_metadata(["id", "name", "score", "remark"], meta_with_comments, "SQLITE")
        self.assertEqual([c["column_comment"] for c in cm_list], ["编号", "姓名", "分数", "备注"])

        # 2. 后端支持单次 520 行批量粘贴新增（突破原 500 上限）及一键原子回滚
        with tempfile.TemporaryDirectory() as tmp:
            priv_root = os.path.join(tmp, "priv_vault")
            biz_db = os.path.join(tmp, "bulk_paste.sqlite3")
            with contextlib.closing(sqlite3.connect(biz_db)) as conn:
                conn.execute(
                    """
                    CREATE TABLE users_bulk (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        score INTEGER DEFAULT 60,
                        remark TEXT
                    )
                    """
                )
                conn.commit()

            app = create_app(private_root=priv_root)
            ctx: PlatformContext = app.state.platform_ctx
            _activate_test_ctx(ctx)
            client = TestClient(app)
            cid = _create_sqlite_conn(client, biz_db, "批量粘贴库")

            bulk_ops = [
                {
                    "op_type": "INSERT",
                    "row_ref": f"ins:ins_{i + 1}",
                    "after_row": {"id": None, "name": f"User_{i + 1}", "score": 70 + (i % 30), "remark": None},
                }
                for i in range(520)
            ]
            prev = client.post(
                "/api/modules/data_explorer/editor/preview-changes",
                json={
                    "connection_id": cid,
                    "schema_name": "main",
                    "table_name": "users_bulk",
                    "locator_tier": "PRIMARY_KEY",
                    "locator_columns": ["id"],
                    "operations": bulk_ops,
                },
            )
            self.assertEqual(prev.status_code, 200, prev.text)
            self.assertEqual(prev.json()["preview"]["insert_count"], 520)

            ch = client.post(
                "/api/modules/data_explorer/editor/challenge",
                json={
                    "action_kind": "commit",
                    "connection_id": cid,
                    "schema_name": "main",
                    "table_name": "users_bulk",
                },
            ).json()
            cmt = client.post(
                "/api/modules/data_explorer/editor/commit",
                json={
                    "connection_id": cid,
                    "schema_name": "main",
                    "table_name": "users_bulk",
                    "locator_tier": "PRIMARY_KEY",
                    "locator_columns": ["id"],
                    "operations": bulk_ops,
                    "challenge_id": ch["challenge_id"],
                    "verification_code": ch["code"],
                    "note": "Excel 批量粘贴 520 行",
                },
            )
            self.assertEqual(cmt.status_code, 200, cmt.text)
            batch_id = cmt.json()["batch"]["batch_id"]
            with contextlib.closing(sqlite3.connect(biz_db)) as conn:
                cnt = conn.execute("SELECT COUNT(*) FROM users_bulk").fetchone()[0]
                first_name = conn.execute("SELECT name FROM users_bulk ORDER BY id ASC LIMIT 1").fetchone()[0]
                last_name = conn.execute("SELECT name FROM users_bulk ORDER BY id DESC LIMIT 1").fetchone()[0]
                self.assertEqual(cnt, 520)
                self.assertEqual(first_name, "User_1")
                self.assertEqual(last_name, "User_520")

            rb_ch = client.post(
                "/api/modules/data_explorer/editor/challenge",
                json={"action_kind": "rollback", "batch_id": batch_id},
            ).json()
            rb = client.post(
                f"/api/modules/data_explorer/editor/logs/{batch_id}/rollback",
                json={"challenge_id": rb_ch["challenge_id"], "verification_code": rb_ch["code"]},
            )
            self.assertEqual(rb.status_code, 200, rb.text)
            with contextlib.closing(sqlite3.connect(biz_db)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM users_bulk").fetchone()[0], 0)

        # 3. Node.js 真实执行剪贴板解析、列映射、网格直接粘贴、空白新行替换、调整映射与安全防误拦测试
        if getattr(sys, "frozen", False) or not shutil.which("node"):
            return

        static_dir = resolve_static_dir()
        project_root = os.path.dirname(static_dir)
        node_script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

class MockNode {
  constructor(tag) {
    this.tagName = String(tag || "div").toUpperCase();
    this.nodeType = 1;
    this.parentNode = null;
    this.parentElement = null;
    this.children = [];
    this.attributes = new Map();
    this.listeners = new Map();
    this.style = {};
    this.dataset = {};
    this.className = "";
    this.value = "";
    this.hidden = false;
    this.isConnected = true;
    this.scrollTop = 120;
    const self = this;
    this.classList = {
      add(...cs) { self.className = [...new Set([...(self.className||"").split(/\s+/).filter(Boolean), ...cs])].join(" "); },
      remove(...cs) { const s = new Set(cs); self.className = (self.className||"").split(/\s+/).filter(x => x && !s.has(x)).join(" "); },
      toggle(c, f) { const has = (self.className||"").split(/\s+/).includes(c); const on = f === undefined ? !has : Boolean(f); if (on) this.add(c); else this.remove(c); },
      contains(c) { return (self.className||"").split(/\s+/).includes(c); },
    };
  }
  appendChild(c) {
    if (c && c.tagName === "#FRAGMENT") {
      for (const ch of c.children) this.appendChild(ch);
      return c;
    }
    if (c) {
      c.parentNode = this;
      c.parentElement = this;
    }
    this.children.push(c);
    return c;
  }
  replaceChildren(...ns) {
    this.children = [];
    for (const n of ns) if (n) this.appendChild(n);
  }
  contains(node) {
    let cur = node;
    while (cur) {
      if (cur === this) return true;
      cur = cur.parentNode || cur.parentElement || null;
    }
    return false;
  }
  closest(sel) {
    let cur = this;
    while (cur) {
      if (sel.startsWith(".") && cur.classList?.contains(sel.slice(1))) return cur;
      cur = cur.parentElement || cur.parentNode || null;
    }
    return null;
  }
  setAttribute(k, v) { this.attributes.set(k, String(v)); }
  getAttribute(k) { return this.attributes.get(k) ?? null; }
  addEventListener(e, fn) { (this.listeners.get(e) || this.listeners.set(e, []).get(e)).push(fn); }
  removeEventListener(e, fn) {
    const arr = this.listeners.get(e) || [];
    const idx = arr.indexOf(fn);
    if (idx >= 0) arr.splice(idx, 1);
  }
  focus() {}
  select() {}
}

const docListeners = new Map();
let openDialogFlag = false;

const modalNodes = {
  "global-modal": Object.assign(new MockNode("dialog"), {
    open: false,
    returnValue: "",
    showModal() { this.open = true; openDialogFlag = true; },
    close(v = "") {
      this.returnValue = String(v);
      this.open = false;
      openDialogFlag = false;
      for (const fn of [...(this.listeners.get("close") || [])]) fn();
    },
  }),
  "global-modal-title": new MockNode("h2"),
  "global-modal-body": new MockNode("div"),
  "global-modal-footer": new MockNode("div"),
  "global-modal-close": new MockNode("button"),
};

globalThis.Node = MockNode;
globalThis.HTMLDialogElement = class HTMLDialogElement {};
globalThis.window = { addEventListener() {}, removeEventListener() {}, dispatchEvent() {} };
globalThis.document = {
  head: new MockNode("head"),
  body: new MockNode("body"),
  createElement: (tag) => new MockNode(tag),
  createElementNS: (_ns, tag) => new MockNode(tag),
  createTextNode: (t) => Object.assign(new MockNode("#text"), { nodeType: 3, textContent: String(t) }),
  createDocumentFragment: () => new MockNode("#fragment"),
  getElementById: (id) => modalNodes[id] || null,
  querySelector: (sel) => (sel === "dialog[open]" && openDialogFlag ? modalNodes["global-modal"] : null),
  addEventListener(e, fn) { (docListeners.get(e) || docListeners.set(e, []).get(e)).push(fn); },
  removeEventListener(e, fn) {
    const arr = docListeners.get(e) || [];
    const idx = arr.indexOf(fn);
    if (idx >= 0) arr.splice(idx, 1);
  },
};

function dispatchDocPaste({ target, plain = "", html = "" }) {
  let prevented = false;
  const ev = {
    target,
    clipboardData: {
      getData(type) {
        if (type === "text/plain") return plain;
        if (type === "text/html") return html;
        return "";
      },
    },
    preventDefault() { prevented = true; },
    stopPropagation() {},
  };
  for (const fn of [...(docListeners.get("paste") || [])]) {
    fn(ev);
  }
  return prevented;
}

function findFirst(node, pred) {
  if (!node) return null;
  if (pred(node)) return node;
  for (const ch of node.children || []) {
    const hit = findFirst(ch, pred);
    if (hit) return hit;
  }
  return null;
}

const root = process.argv[1];
const imp = (rel) => import(pathToFileURL(path.join(root, rel)).href);
const parser = await imp("static/js/views/explorer/clipboard_table_parser.js");
const { DataEditorGrid } = await imp("static/js/views/explorer/data_editor_grid.js");
const { openPasteRowsModal } = await imp("static/js/views/explorer/paste_rows_modal.js");

const assert = (cond, msg) => {
  if (!cond) throw new Error(msg);
};

// A. 纯解析器测试：BOM + RFC 4180 引号转义 + 内嵌换行 + Excel TSV + 中段引号 + 分号 CSV + 单列多行
{
  const q = '"';
  const csv = `\ufeffname,score,remark\r\n${q}Smith, ${q}${q}Alice${q}${q}${q},95,${q}line1\r\nline2${q}\r\nBob,NULL,\\N\r\n\r\n`;
  const p = parser.parseClipboardTable(csv);
  assert(p.delimiter === ",", `Expected comma CSV, got ${p.delimiter}`);
  assert(p.rows.length === 3, `Expected 3 rows, got ${p.rows.length}`);
  assert(p.rows[1][0] === 'Smith, "Alice"', `Bad escaped quote: ${p.rows[1][0]}`);
  assert(p.rows[1][2] === "line1\nline2", `Bad multiline cell: ${JSON.stringify(p.rows[1][2])}`);
  assert(p.rows[2][1] === "NULL" && p.rows[2][2] === "\\N", "NULL/\\N tokens preserved");

  const tsv = '1\t15" Monitor, Pro\t1,299.00\r\n2\t27" Display\t2,599.00\r\n';
  const pt = parser.parseClipboardTable(tsv);
  assert(pt.delimiter === "\t", `Expected TSV, got ${pt.delimiter}`);
  assert(pt.rows[0][1] === '15" Monitor, Pro', `Bad unquoted mid-field quote: ${pt.rows[0][1]}`);
  assert(pt.rows[0][2] === "1,299.00", `Commas inside TSV must not split: ${pt.rows[0][2]}`);

  const semi = "1;Alice;90,50\n2;Bob;80,25";
  const ps = parser.parseClipboardTable(semi);
  assert(ps.delimiter === ";" && ps.rows[0][2] === "90,50", `Expected semicolon CSV, got ${JSON.stringify(ps)}`);

  const oneCol = "Alpha\r\nBeta\r\nGamma\r\n";
  const po = parser.parseClipboardTable(oneCol);
  assert(po.delimiter === "none" && po.rows.length === 3 && po.maxCols === 1, "Single-column multi-row failed");
}

// B. 表头匹配（中文字段注释 + 乱序映射）与自增列自动跳过
{
  const cols = parser.normalizeTableColumns(
    [{ name: "id" }, { name: "name" }, { name: "score" }, { name: "remark" }],
    [
      { index: 0, name: "id", source_column: "id", column_comment: "编号", is_primary_key: true, is_auto_increment: true, has_default: true, editable_insert: true },
      { index: 1, name: "name", source_column: "name", column_comment: "姓名", editable_insert: true },
      { index: 2, name: "score", source_column: "score", column_comment: "分数", has_default: true, editable_insert: true },
      { index: 3, name: "remark", source_column: "remark", column_comment: "备注", editable_insert: true },
    ]
  );

  // 中文表头乱序 + 多余未知列
  const cnCsv = "备注,姓名,分数,多余列\n重点,张三,98,ignored\n普通,李四,,ignored2";
  const pCn = parser.parseClipboardTable(cnCsv);
  const mCn = parser.computeColumnMapping(pCn, cols);
  assert(mCn.hasHeader === true && mCn.headerMappedByName === true, "Chinese comment header should auto-detect");
  assert(mCn.colMapping.join(",") === "3,1,2,-1", `Unexpected Chinese header mapping: ${mCn.colMapping}`);
  assert(mCn.unmatchedHeaders.join(",") === "多余列", "Should report unmatched header");
  const recs = parser.buildInsertedRowRecords(mCn.dataRows, mCn.colMapping, cols);
  assert(recs.length === 2, "Expected 2 data rows");
  assert(recs[0].values[0] === null && recs[0].values[1] === "张三" && recs[0].values[2] === "98" && recs[0].values[3] === "重点", "Row 0 values mismatch");
  assert(recs[1].values[2] === null && !recs[1].explicitNullCols.has("score"), "Empty score should become DEFAULT (not explicit NULL)");

  // 无表头 3 列 -> 自动跳过自增列 id
  const noHdr = "Frank\t92\tvip\nGrace\tNULL\t\n";
  const pNo = parser.parseClipboardTable(noHdr);
  const mNo = parser.computeColumnMapping(pNo, cols);
  assert(mNo.hasHeader === false && mNo.skippedAutoIncrement === true, "Should auto-skip auto-inc PK");
  assert(mNo.colMapping.join(",") === "1,2,3", `Unexpected auto-skip mapping: ${mNo.colMapping}`);
  const recsNo = parser.buildInsertedRowRecords(mNo.dataRows, mNo.colMapping, cols);
  assert(recsNo[1].values[2] === null && recsNo[1].explicitNullCols.has("score"), "Explicit NULL token must set explicitNullCols");
  assert(recsNo[1].values[3] === null && !recsNo[1].explicitNullCols.has("remark"), "Empty cell should be null without explicitNullCols");
}

// C. DataEditorGrid 真实交互：直接 ⌘V 粘贴顺序保真、替换空白新行、防误拦、调整粘贴与部分撤销
{
  let activeFlag = true;
  const grid = new DataEditorGrid({ isActive: () => activeFlag });
  grid.setData(
    {
      connection_id: "conn-1",
      columns: [{ name: "id" }, { name: "name" }, { name: "score" }, { name: "remark" }],
      rows: [[1, "Alice", 90, "vip"]],
      row_count: 1,
    },
    {
      editable: true,
      connection_id: "conn-1",
      schema_name: "main",
      table_name: "users_pk",
      locator_tier: "PRIMARY_KEY",
      locator_columns: ["id"],
      row_tokens: [{}],
      column_meta: [
        { index: 0, name: "id", source_column: "id", column_comment: "编号", is_primary_key: true, is_auto_increment: true, has_default: true, editable_update: true, editable_insert: true },
        { index: 1, name: "name", source_column: "name", column_comment: "姓名", editable_update: true, editable_insert: true },
        { index: 2, name: "score", source_column: "score", column_comment: "分数", has_default: true, editable_update: true, editable_insert: true },
        { index: 3, name: "remark", source_column: "remark", column_comment: "备注", editable_update: true, editable_insert: true },
      ],
      pagination: { mode: "table_browse", page: 1, page_size: 50, has_prev: false, has_more: false },
    }
  );

  // 1) 在 SQL 编辑器 textarea / WHERE input / 弹窗开启 / 非激活态下粘贴绝不误拦
  const sqlTa = new MockNode("textarea");
  assert(!dispatchDocPaste({ target: sqlTa, plain: "SELECT 1\nFROM t" }), "Must not intercept SQL textarea");
  const filterInp = new MockNode("input");
  assert(!dispatchDocPaste({ target: filterInp, plain: "a,b\nc,d" }), "Must not intercept filter input");
  openDialogFlag = true;
  assert(!dispatchDocPaste({ target: document.body, plain: "Frank\t92\tvip\nGrace\t88\tnew" }), "Must not intercept when modal dialog is open");
  openDialogFlag = false;
  activeFlag = false;
  assert(!dispatchDocPaste({ target: document.body, plain: "Frank\t92\tvip\nGrace\t88\tnew" }), "Must not intercept when explorer rows tab is inactive");
  activeFlag = true;

  // 2) 点击「+ 新增行」后自动进入第 1 列单元格编辑，此时按 ⌘V 粘贴 3 行 Excel TSV：
  //    应无缝替换该空白新行（不留空行），且展示顺序与提交 INSERT 顺序均为 Frank -> Grace -> Henry
  grid.addNewRow("");
  assert(grid.insertedRows.length === 1, "addNewRow should create 1 blank row");
  const cellInput = findFirst(grid.root, (n) => n.classList?.contains("de-cell-input"));
  assert(Boolean(cellInput), "addNewRow should open inline cell input");

  // 单行含逗号普通文本在单元格内粘贴绝不误拦
  assert(!dispatchDocPaste({ target: cellInput, plain: "Beijing, China" }), "Single-line comma text inside cell input must not be intercepted");
  assert(grid.insertedRows.length === 1, "Blank row should remain untouched after non-tabular paste");

  // 多行 Excel TSV 粘贴
  const intercepted = dispatchDocPaste({
    target: cellInput,
    plain: "Frank\t92\tvip\r\nGrace\t88\tnew\r\nHenry\t77\tok\r\n",
  });
  assert(intercepted === true, "Multi-row TSV inside blank row cell input should be intercepted");
  assert(grid.insertedRows.length === 3, `Blank row should be replaced with 3 rows, got ${grid.insertedRows.length}`);
  assert(
    grid.insertedRows.map((r) => r.values[1]).join(",") === "Frank,Grace,Henry",
    `Display order should be top-to-bottom Frank,Grace,Henry, got ${grid.insertedRows.map((r) => r.values[1]).join(",")}`
  );
  const payload1 = grid.buildOperationsPayload();
  assert(
    payload1.operations.map((o) => o.after_row.name).join(",") === "Frank,Grace,Henry",
    `INSERT execution order should be Frank,Grace,Henry, got ${payload1.operations.map((o) => o.after_row.name).join(",")}`
  );
  assert(payload1.operations[0].after_row.id === null, "Auto-inc id should stay null (DEFAULT)");

  // 3) 叠加 1 条手动 UPDATE，再对刚才粘贴的 3 行执行「调整粘贴」替换与「仅撤销本次粘贴」
  grid._setOrigCellValue(0, 2, "99");
  const lastBatchIds = [...grid._getActiveLastPasteBatch().tempIds];
  grid.pasteTabularText("name,score\nFrank2,93\nGrace2,89", {
    replaceBatchTempIds: lastBatchIds,
    silentToast: true,
  });
  assert(grid.insertedRows.length === 2, "Adjust paste should replace 3 rows with 2 rows");
  assert(grid.getPendingSummary().updateRowCount === 1, "Manual UPDATE must be preserved during adjust paste");
  assert(grid.insertedRows.map((r) => r.values[1]).join(",") === "Frank2,Grace2", "Updated rows mismatch");

  // 仅撤销本次粘贴 -> UPDATE 仍保留
  grid.removeInsertedRowsByIds(grid._getActiveLastPasteBatch().tempIds);
  assert(grid.insertedRows.length === 0 && grid.getPendingSummary().updateRowCount === 1, "Undo paste batch should keep manual UPDATE");

  // 4) 开启只读保护锁时禁止粘贴新增
  grid.readOnlyLock = true;
  const blocked = dispatchDocPaste({ target: grid.root, plain: "X\t1\ta\nY\t2\tb" });
  assert(blocked === true && grid.insertedRows.length === 0, "ReadOnly lock should prevent inserting pasted rows");
  grid.readOnlyLock = false;

  // 5) 在页面直接 ⌘V 粘贴带完整 4 列的数据（自动聚焦 col 1 救援回退从 col 0 对齐）
  grid.addNewRow("");
  const cellInput2 = findFirst(grid.root, (n) => n.classList?.contains("de-cell-input"));
  const interceptedFull = dispatchDocPaste({
    target: cellInput2,
    plain: "101\tIvan\t91\tnote1\r\n102\tJudy\t82\tnote2\r\n",
  });
  assert(interceptedFull === true && grid.insertedRows.length === 2, "Full 4-col paste into col 1 should replace blank row");
  assert(
    grid.insertedRows[0].values.join("|") === "101|Ivan|91|note1",
    `Full 4-col paste should align from col 0, got ${grid.insertedRows[0].values.join("|")}`
  );

  // 6) 超出 2000 行上限守卫
  const hugeLines = Array.from({ length: 2005 }, (_, i) => `User${i},10,ok`).join("\n");
  const overRes = grid.pasteTabularText(hugeLines, { silentToast: true });
  assert(overRes.ok === false && overRes.reason === "limit_exceeded", "Should reject >2000 pending ops");
  assert(grid.insertedRows.length === 2, "Over-limit paste must not mutate existing draft rows");

  // 7) 粘贴映射弹窗（openPasteRowsModal）真实打开、解析预览、手工改列映射并提交
  let appliedPayload = null;
  openPasteRowsModal({
    tableColumns: grid._getTableColumns(),
    existingPendingOps: grid.getPendingSummary().totalOps,
    onApply: (p) => { appliedPayload = p; },
  });
  assert(modalNodes["global-modal"].open === true, "Paste modal should open");
  const pasteTa = findFirst(modalNodes["global-modal-body"], (n) => n.classList?.contains("de-paste-textarea"));
  assert(Boolean(pasteTa), "Paste modal should contain textarea");
  pasteTa.value = "name,remark\nKate,vip\nLeo,";
  for (const fn of pasteTa.listeners.get("input") || []) fn({ target: pasteTa });
  const submitBtn = findFirst(modalNodes["global-modal-footer"], (n) => n.classList?.contains("mac-btn-primary"));
  assert(Boolean(submitBtn) && !submitBtn.disabled, "Submit button should enable after valid paste");
  assert(String(submitBtn.textContent || "").includes("2"), `Submit button should show 2 rows, got ${submitBtn.textContent}`);
  for (const fn of submitBtn.listeners.get("click") || []) fn({});
  assert(Boolean(appliedPayload) && appliedPayload.useHeader === true, "Paste modal should emit onApply with detected header");
  assert(appliedPayload.customMapping.join(",") === "1,3", `Expected mapping 1,3, got ${appliedPayload.customMapping}`);

  grid.destroy();
}

console.log("CLIPBOARD_MULTI_ROW_PASTE_NODE_OK");
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", node_script, project_root],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node 剪贴板多行粘贴测试失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("CLIPBOARD_MULTI_ROW_PASTE_NODE_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
