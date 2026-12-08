"""Data.O.G v3.6.0 落标危险四级分级、结构化变更日志、Checkpoint 与 LIFO 一键回滚测试."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

import openpyxl

from app import create_app
from core.dws_engine import ColumnMeta, DWSMigratorEngine, TableMeta
from core.platform.context import PlatformContext
from core.platform.dialects import classify_migration_risk
from modules.standard_migrator.service import StandardMigratorService
from tests.test_modules_and_api import TestClient


class _FakeDWSState:
    """内存模拟 DWS 物理表结构、备份表与原子事务，用于真实测试执行与逆向回滚链路."""

    def __init__(self) -> None:
        self.tables: Dict[Tuple[str, str], TableMeta] = {}
        self.fail_on_sql_substr: Optional[str] = None
        self.executed_sqls: List[str] = []

    def add_table(self, meta: TableMeta) -> None:
        self.tables[(meta.schema_name.lower(), meta.table_name.lower())] = meta

    def get_table(self, schema_name: str, table_name: str) -> TableMeta:
        key = (schema_name.lower(), table_name.lower())
        if key not in self.tables:
            return TableMeta(schema_name=schema_name, table_name=table_name, exists=False)
        m = self.tables[key]
        return TableMeta(
            schema_name=m.schema_name,
            table_name=m.table_name,
            exists=True,
            table_comment=m.table_comment,
            orientation=m.orientation,
            with_clause=m.with_clause,
            distribute_clause=m.distribute_clause,
            distribute_keys=list(m.distribute_keys),
            partition_clause=m.partition_clause,
            partition_keys=list(m.partition_keys),
            columns=[
                ColumnMeta(
                    ordinal_position=c.ordinal_position,
                    column_name=c.column_name,
                    data_type=c.data_type,
                    is_not_null=c.is_not_null,
                    column_default=c.column_default,
                    column_comment=c.column_comment,
                )
                for c in m.columns
            ],
        )


class _FakeDWSCursor:
    def __init__(self, conn: "_FakeDWSConn") -> None:
        self.conn = conn
        self._rows: List[Tuple[Any, ...]] = []

    def __enter__(self) -> "_FakeDWSCursor":
        return self

    def __exit__(self, *_a: Any) -> None:
        return None

    def execute(self, sql: str, params: Tuple[Any, ...] = ()) -> None:
        state = self.conn.state
        if state.fail_on_sql_substr and state.fail_on_sql_substr.lower() in sql.lower():
            raise RuntimeError(f"模拟物理执行失败: {state.fail_on_sql_substr}")
        state.executed_sqls.append(sql)
        sql_s = sql.strip()

        if "FROM pg_catalog.pg_class c" in sql_s and "pg_attribute" in sql_s:
            sch, tbl = params[0], params[1]
            meta = self.conn.working_tables.get((sch.lower(), tbl.lower()))
            cols = sorted(meta.columns, key=lambda x: x.ordinal_position) if meta else []
            self._rows = [
                (c.column_name, c.data_type, c.column_comment)
                for c in cols
            ]
            return

        if "FROM pg_catalog.pg_class c" in sql_s and "c.relkind IN ('r', 'p')" in sql_s:
            sch, tbl = params[0], params[1]
            meta = state.get_table(sch, tbl)
            self._rows = [(1,)] if meta.exists else []
            return

        if sql_s.upper().startswith("SELECT COUNT(*) FROM "):
            self._rows = [(10,)]
            return

        m_rename_tbl = re.match(
            r'^\s*ALTER\s+TABLE\s+"?([^"\s.]+)"?\."?([^"\s]+)"?\s+RENAME\s+TO\s+"?([^"\s;]+)"?\s*;?\s*$',
            sql_s,
            re.IGNORECASE,
        )
        if m_rename_tbl:
            sch, old_t, new_t = m_rename_tbl.groups()
            key = (sch.lower(), old_t.lower())
            tbl_obj = self.conn.working_tables.pop(key)
            tbl_obj.table_name = new_t
            self.conn.working_tables[(sch.lower(), new_t.lower())] = tbl_obj
            return

        m_drop_tbl = re.match(
            r'^\s*DROP\s+TABLE\s+"?([^"\s.]+)"?\."?([^"\s;]+)"?\s*;?\s*$',
            sql_s,
            re.IGNORECASE,
        )
        if m_drop_tbl:
            sch, tbl = m_drop_tbl.groups()
            self.conn.working_tables.pop((sch.lower(), tbl.lower()), None)
            return

        m_create = re.match(
            r'^\s*CREATE\s+TABLE\s+"?([^"\s.]+)"?\."?([^"\s(]+)"?\s*\((.+)\)(?:[^;]*);?\s*$',
            sql_s,
            re.IGNORECASE | re.DOTALL,
        )
        if m_create:
            sch, tbl, cols_raw = m_create.groups()
            cols: List[ColumnMeta] = []
            for idx, part in enumerate(cols_raw.split(","), start=1):
                p = part.strip()
                m_c = re.match(r'^"?([^"\s]+)"?\s+(.+)$', p)
                if m_c:
                    cname, rest = m_c.groups()
                    ctype = rest.split(" DEFAULT ")[0].split(" NOT NULL")[0].strip()
                    cols.append(ColumnMeta(ordinal_position=idx, column_name=cname, data_type=ctype))
            self.conn.working_tables[(sch.lower(), tbl.lower())] = TableMeta(
                schema_name=sch,
                table_name=tbl,
                exists=True,
                columns=cols,
            )
            return

        if sql_s.upper().startswith("INSERT INTO "):
            return

        m_ren_col = re.match(
            r'^\s*ALTER\s+TABLE\s+"?([^"\s.]+)"?\."?([^"\s]+)"?\s+RENAME\s+COLUMN\s+"?([^"\s]+)"?\s+TO\s+"?([^"\s;]+)"?\s*;?\s*$',
            sql_s,
            re.IGNORECASE,
        )
        if m_ren_col:
            sch, tbl, old_c, new_c = m_ren_col.groups()
            meta = self.conn.working_tables[(sch.lower(), tbl.lower())]
            for c in meta.columns:
                if c.column_name.lower() == old_c.lower():
                    c.column_name = new_c
                    break
            return

        m_type = re.match(
            r'^\s*ALTER\s+TABLE\s+"?([^"\s.]+)"?\."?([^"\s]+)"?\s+ALTER\s+COLUMN\s+"?([^"\s]+)"?\s+TYPE\s+(.+?)\s+USING\s+.+;?\s*$',
            sql_s,
            re.IGNORECASE,
        )
        if m_type:
            sch, tbl, col_n, new_t = m_type.groups()
            meta = self.conn.working_tables[(sch.lower(), tbl.lower())]
            for c in meta.columns:
                if c.column_name.lower() == col_n.lower():
                    c.data_type = new_t.strip()
                    break
            return

        m_comm_null = re.match(
            r'^\s*COMMENT\s+ON\s+COLUMN\s+"?([^"\s.]+)"?\."?([^"\s.]+)"?\."?([^"\s]+)"?\s+IS\s+NULL\s*;?\s*$',
            sql_s,
            re.IGNORECASE,
        )
        if m_comm_null:
            sch, tbl, col_n = m_comm_null.groups()
            meta = self.conn.working_tables[(sch.lower(), tbl.lower())]
            for c in meta.columns:
                if c.column_name.lower() == col_n.lower():
                    c.column_comment = ""
                    break
            return

        m_comm = re.match(
            r'^\s*COMMENT\s+ON\s+COLUMN\s+"?([^"\s.]+)"?\."?([^"\s.]+)"?\."?([^"\s]+)"?\s+IS\s+%s\s*;?\s*$',
            sql_s,
            re.IGNORECASE,
        )
        if m_comm:
            sch, tbl, col_n = m_comm.groups()
            meta = self.conn.working_tables[(sch.lower(), tbl.lower())]
            for c in meta.columns:
                if c.column_name.lower() == col_n.lower():
                    c.column_comment = str(params[0] or "")
                    break
            return

    def fetchone(self) -> Optional[Tuple[Any, ...]]:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> List[Tuple[Any, ...]]:
        return list(self._rows)


class _FakeDWSConn:
    def __init__(self, state: _FakeDWSState) -> None:
        self.state = state
        self.autocommit = True
        self.working_tables: Dict[Tuple[str, str], TableMeta] = {
            k: state.get_table(v.schema_name, v.table_name)
            for k, v in state.tables.items()
        }

    def cursor(self) -> _FakeDWSCursor:
        return _FakeDWSCursor(self)

    def commit(self) -> None:
        self.state.tables = {
            k: TableMeta(
                schema_name=v.schema_name,
                table_name=v.table_name,
                exists=True,
                table_comment=v.table_comment,
                orientation=v.orientation,
                with_clause=v.with_clause,
                distribute_clause=v.distribute_clause,
                distribute_keys=list(v.distribute_keys),
                partition_clause=v.partition_clause,
                partition_keys=list(v.partition_keys),
                columns=[
                    ColumnMeta(
                        ordinal_position=c.ordinal_position,
                        column_name=c.column_name,
                        data_type=c.data_type,
                        is_not_null=c.is_not_null,
                        column_default=c.column_default,
                        column_comment=c.column_comment,
                    )
                    for c in v.columns
                ],
            )
            for k, v in self.working_tables.items()
        }

    def rollback(self) -> None:
        self.working_tables = {
            k: self.state.get_table(v.schema_name, v.table_name)
            for k, v in self.state.tables.items()
        }

    def close(self) -> None:
        return None


class TestMigrationRiskAndRollback(unittest.TestCase):
    def test_classify_migration_risk_four_levels_matrix(self) -> None:
        """验证 L1~L4 四级危险程度分级规则与组合取高危逻辑."""
        # L1: 字段改名（优先级最高，即使同时包含类型转换与精度缩减也定为 L1）
        r_rename = classify_migration_risk(
            {
                "old_col_name": "cust_id_old",
                "old_col_type": "varchar(64)",
                "new_col_name": "cust_id",
                "new_col_type": "varchar(64)",
            }
        )
        self.assertEqual(r_rename["risk_level"], "L1")
        self.assertEqual(r_rename["risk_rank"], 1)
        self.assertTrue(r_rename["has_rename"])

        r_combo = classify_migration_risk(
            {
                "old_col_name": "amt_str",
                "old_col_type": "varchar(100)",
                "new_col_name": "tx_amt",
                "new_col_type": "numeric(12,2)",
            }
        )
        self.assertEqual(r_combo["risk_level"], "L1")
        self.assertTrue(r_combo["has_rename"])
        self.assertTrue(r_combo["has_type_conversion"])
        self.assertTrue(r_combo["is_lossy"])

        # L2: 字段类型转换（不改名）
        for old_t, new_t in (
            ("varchar(32)", "integer"),
            ("integer", "numeric(18,2)"),
            ("date", "timestamp"),
            ("numeric(10,2)", "integer"),
        ):
            r_conv = classify_migration_risk(
                {
                    "old_col_name": "f_col",
                    "old_col_type": old_t,
                    "new_col_name": "f_col",
                    "new_col_type": new_t,
                }
            )
            self.assertEqual(r_conv["risk_level"], "L2", f"{old_t}->{new_t} 应判为 L2")
            self.assertEqual(r_conv["risk_rank"], 2)
            self.assertTrue(r_conv["is_lossy"])

        # L3: 精度缩略或长度缩减（同语义族内缩容）
        for old_t, new_t in (
            ("varchar(100)", "varchar(50)"),
            ("text", "varchar(200)"),
            ("numeric(18,4)", "numeric(16,2)"),
            ("numeric(18,4)", "numeric(18,2)"),
            ("bigint", "integer"),
        ):
            r_shrink = classify_migration_risk(
                {
                    "old_col_name": "f_col",
                    "old_col_type": old_t,
                    "new_col_name": "f_col",
                    "new_col_type": new_t,
                }
            )
            self.assertEqual(r_shrink["risk_level"], "L3", f"{old_t}->{new_t} 应判为 L3")
            self.assertEqual(r_shrink["risk_rank"], 3)
            self.assertTrue(r_shrink["has_precision_shrink"])
            self.assertTrue(r_shrink["is_lossy"])

        # L4: 同族无损扩容与仅注释更新
        for old_t, new_t, old_c, new_c in (
            ("varchar(32)", "varchar(64)", "", ""),
            ("integer", "bigint", "", ""),
            ("numeric(10,2)", "numeric(18,4)", "", ""),
            ("varchar(32)", "varchar(32)", "旧注释", "新注释"),
            ("varchar(32)", "varchar(32)", "一致", "一致"),
        ):
            r_safe = classify_migration_risk(
                {
                    "old_col_name": "f_col",
                    "old_col_type": old_t,
                    "old_col_comment": old_c,
                    "new_col_name": "f_col",
                    "new_col_type": new_t,
                    "new_col_comment": new_c,
                }
            )
            self.assertEqual(r_safe["risk_level"], "L4", f"{old_t}->{new_t} 应判为 L4")
            self.assertEqual(r_safe["risk_rank"], 4)
            self.assertFalse(r_safe["is_lossy"])

    def test_workspace_export_import_preserves_changelog_and_checkpoints(self) -> None:
        """验证变更日志与 Checkpoint 随 .dataog.db 工作区无损导出导入且零密码泄露."""
        with tempfile.TemporaryDirectory() as tmp:
            ctx = PlatformContext(private_root=tmp, legacy_data_dir="")
            try:
                svc = StandardMigratorService(ctx)
                cp = svc.create_checkpoint("基准还原点", description="导入测试", connection_id="conn-1")
                self.assertTrue(cp["ok"])
                rec = svc._record_committed_change(
                    {
                        "schema_name": "dwd",
                        "table_name": "t_acct",
                        "ordinal_position": 2,
                        "before_col_name": "old_acct",
                        "before_col_type": "varchar(32)",
                        "before_col_comment": "",
                        "after_col_name": "acct_no",
                        "after_col_type": "varchar(64)",
                        "after_col_comment": "账号",
                        "strategy": "DIRECT_ALTER",
                        "forward_sql": "ALTER TABLE ...",
                        "rollback_sql": "ALTER TABLE ...",
                    },
                    conn_id="conn-1",
                    conn_name="数仓DWS",
                    db_type="DWS",
                )
                self.assertEqual(rec["risk_level"], "L1")

                exported_bytes, _fname = ctx.workspace_hub.export_workspace_bytes()
                export_file = os.path.join(tmp, "exported_cp.dataog.db")
                with open(export_file, "wb") as fh:
                    fh.write(exported_bytes)
                with contextlib.closing(sqlite3.connect(export_file)) as econn:
                    tables = {
                        str(r[0])
                        for r in econn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        ).fetchall()
                    }
                    self.assertIn("migration_change_logs", tables)
                    self.assertIn("migration_checkpoints", tables)
                    self.assertNotIn("connection_credentials", tables)

                ctx.workspace_hub.import_workspace_as_new(
                    filename="exported_cp.dataog.db",
                    raw_bytes=exported_bytes,
                    name="协作工作区2",
                    switch_immediately=True,
                )
                state = svc.list_changelog_state()
                self.assertEqual(state["summary"]["applied_count"], 1)
                self.assertEqual(len(state["checkpoints"]), 1)
                self.assertEqual(state["checkpoints"][0]["changes_since_count"], 1)
            finally:
                ctx.close()

    def test_execution_changelog_rollback_and_breakpoint_resume(self) -> None:
        """端到端测试单条/批量/重建日志落盘、冲突拦截、Checkpoint LIFO 回滚、断点续滚及绑标联动还原."""
        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(private_root=tmp)
            ctx: PlatformContext = app.state.platform_ctx
            try:
                client = TestClient(app)
                prof = ctx.connection_hub.save_profile(
                    {
                        "connection_id": "dws-test-1",
                        "name": "DWS测试库",
                        "driver_track": "NATIVE",
                        "db_type": "DWS",
                        "host": "127.0.0.1",
                        "port": 8000,
                        "dbname": "dw_test",
                        "user": "tester",
                        "password": "secret",
                    },
                    connection_id="dws-test-1",
                )
                ctx.store.save_meta("migrator_connection_id", prof.connection_id)

                # 初始化标准字典与字段绑定，验证改名执行及回滚后绑定自动迁移/还原
                ctx.standard_catalog.upsert_item(
                    {
                        "std_code": "STD_CUST",
                        "cn_name": "客户编号",
                        "en_abbr": "cust_id",
                        "type_dws": "varchar(64)",
                    }
                )
                ctx.standard_catalog.upsert_field_bindings(
                    prof.connection_id,
                    [
                        {
                            "schema_name": "dwd",
                            "table_name": "t_cust",
                            "column_name": "old_cust",
                            "std_code": "STD_CUST",
                        }
                    ],
                )

                fake_state = _FakeDWSState()
                fake_state.add_table(
                    TableMeta(
                        schema_name="dwd",
                        table_name="t_cust",
                        exists=True,
                        columns=[
                            ColumnMeta(1, "old_cust", "varchar(32)", column_comment=""),
                            ColumnMeta(2, "tx_amt", "numeric(18,4)", column_comment="原金额"),
                        ],
                    )
                )
                fake_state.add_table(
                    TableMeta(
                        schema_name="dwd",
                        table_name="t_dist",
                        exists=True,
                        distribute_keys=["dist_key"],
                        distribute_clause="DISTRIBUTE BY HASH(dist_key)",
                        columns=[
                            ColumnMeta(1, "dist_key", "varchar(32)", column_comment="分布键"),
                            ColumnMeta(2, "remark", "varchar(100)", column_comment="备注"),
                        ],
                    )
                )

                ctx.store.replace_all_items(
                    [
                        {
                            "connection_id": prof.connection_id,
                            "schema_name": "dwd",
                            "table_name": "t_cust",
                            "old_col_name": "old_cust",
                            "old_col_type": "varchar(32)",
                            "old_col_comment": "",
                            "new_col_name": "cust_id",
                            "new_col_type": "varchar(64)",
                            "new_col_comment": "客户编号",
                            "status": "PENDING",
                        },
                        {
                            "connection_id": prof.connection_id,
                            "schema_name": "dwd",
                            "table_name": "t_cust",
                            "old_col_name": "tx_amt",
                            "old_col_type": "numeric(18,4)",
                            "old_col_comment": "原金额",
                            "new_col_name": "tx_amt",
                            "new_col_type": "numeric(16,2)",
                            "new_col_comment": "交易金额",
                            "status": "PENDING",
                        },
                        {
                            "connection_id": prof.connection_id,
                            "schema_name": "dwd",
                            "table_name": "t_dist",
                            "old_col_name": "dist_key",
                            "old_col_type": "varchar(32)",
                            "old_col_comment": "分布键",
                            "new_col_name": "acct_key",
                            "new_col_type": "varchar(64)",
                            "new_col_comment": "账户键",
                            "is_distribute_key": 1,
                            "status": "PENDING",
                        },
                    ],
                    "test_mig.xlsx",
                    preserve_history=False,
                )

                svc = StandardMigratorService(ctx)

                def _open_conn(self_eng: DWSMigratorEngine):
                    return _FakeDWSConn(fake_state)

                def _inspect(self_eng: DWSMigratorEngine, sch: str, tbl: str) -> TableMeta:
                    return fake_state.get_table(sch, tbl)

                def _fetch_batch(self_eng: DWSMigratorEngine, pairs: List[Tuple[str, str]]) -> Dict[Tuple[str, str], TableMeta]:
                    out: Dict[Tuple[str, str], TableMeta] = {}
                    for s, t in pairs:
                        m = fake_state.get_table(s, t)
                        if m.exists:
                            out[(s.lower(), t.lower())] = m
                    return out

                with (
                    mock.patch.object(DWSMigratorEngine, "_open_dws_connection", _open_conn),
                    mock.patch.object(DWSMigratorEngine, "inspect_table_metadata", _inspect),
                    mock.patch.object(DWSMigratorEngine, "_fetch_real_tables_metadata_batch", _fetch_batch),
                    mock.patch.object(
                        svc,
                        "get_table_compliance",
                        return_value={"ok": True, "columns": []},
                    ),
                ):
                    ws0 = svc.get_workspace_state()
                    self.assertEqual(ws0["summary"]["risk_counts"]["L1"], 2)
                    self.assertEqual(ws0["summary"]["risk_counts"]["L3"], 1)
                    items_by_col = {it["old_col_name"]: it for it in ws0["items"]}

                    # 1. 创建初始手动 Checkpoint
                    cp0 = client.post(
                        "/api/modules/standard_migrator/checkpoints",
                        json={"name": "初始安全点", "connection_id": prof.connection_id},
                    ).json()["checkpoint"]

                    # 2. 单条执行 L1 改名（old_cust -> cust_id）
                    res_s = svc.execute_single(items_by_col["old_cust"]["id"])
                    self.assertEqual(res_s["item"]["status"], "COMPLETED")
                    self.assertEqual(fake_state.get_table("dwd", "t_cust").columns[0].column_name, "cust_id")

                    # 绑标应同步迁移到 cust_id
                    with ctx.store.module_db(scope="workspace") as conn:
                        b_cols = [
                            r["column_name"]
                            for r in conn.execute(
                                "SELECT column_name FROM field_standard_bindings WHERE std_code = 'STD_CUST'"
                            ).fetchall()
                        ]
                    self.assertEqual(b_cols, ["cust_id"])

                    # 3. 批量执行剩余（含 L3 tx_amt + 分布键重建 t_dist + auto_checkpoint）
                    res_b = svc.execute_batch(
                        [items_by_col["tx_amt"]["id"], items_by_col["dist_key"]["id"]],
                        max_workers=1,
                        keep_backup=True,
                        auto_checkpoint=True,
                        checkpoint_name="批前自动点",
                    )
                    self.assertEqual(res_b["batch_result"]["success_count"], 2)
                    self.assertIn("created_checkpoint", res_b)
                    self.assertEqual(fake_state.get_table("dwd", "t_dist").columns[0].column_name, "acct_key")

                    # 校验备份表名与日志完全一致且物理存在
                    cl_state = client.get("/api/modules/standard_migrator/changelog").json()
                    self.assertEqual(cl_state["summary"]["applied_count"], 3)
                    logs_desc = cl_state["logs"]
                    reb_log = next(x for x in logs_desc if x["strategy"] == "TABLE_REBUILD")
                    self.assertTrue(reb_log["backup_table_name"])
                    self.assertTrue(fake_state.get_table("dwd", reb_log["backup_table_name"]).exists)

                    # 4. 测试单条同列或链式冲突拦截：先在同一表追加第 2 次对 cust_id 的变更
                    rec_chain = svc._record_committed_change(
                        {
                            "schema_name": "dwd",
                            "table_name": "t_cust",
                            "ordinal_position": 1,
                            "before_col_name": "cust_id",
                            "before_col_type": "varchar(64)",
                            "before_col_comment": "客户编号",
                            "after_col_name": "cust_no",
                            "after_col_type": "varchar(64)",
                            "after_col_comment": "客户号",
                            "strategy": "DIRECT_ALTER",
                        },
                        conn_id=prof.connection_id,
                        conn_name=prof.name,
                        db_type="DWS",
                    )
                    # 同时更新假表列名到 cust_no
                    fake_state.tables[("dwd", "t_cust")].columns[0].column_name = "cust_no"

                    first_cust_log = next(
                        x for x in logs_desc if x["before_col_name"] == "old_cust"
                    )
                    pv_conflict = client.post(
                        "/api/modules/standard_migrator/rollback/preview",
                        json={"change_ids": [first_cust_log["id"]]},
                    ).json()
                    self.assertTrue(pv_conflict["has_conflict"])
                    self.assertIn("存在更新的生效变更", pv_conflict["conflict_message"] or pv_conflict["conflicts"][0]["reason"])

                    # 5. 测试 JSON 底座导出（链式 old_cust -> cust_id -> cust_no 应自动折叠为 old_cust -> cust_no）
                    json_resp = client.get("/api/modules/standard_migrator/changelog/export.json")
                    self.assertEqual(json_resp.status_code, 200)
                    exported_json = json.loads(json_resp.text)
                    cust_map = [
                        m
                        for m in exported_json["effective_column_mappings"]
                        if m["table_name"] == "t_cust" and m["original_col_name"] == "old_cust"
                    ]
                    self.assertEqual(len(cust_map), 1)
                    self.assertEqual(cust_map[0]["current_col_name"], "cust_no")

                    # 测试美观可编辑 5-Sheet Excel 导出（默认首屏激活「变更总览」）
                    xlsx_resp = client.get("/api/modules/standard_migrator/changelog/export.xlsx")
                    self.assertEqual(xlsx_resp.status_code, 200)
                    wb = openpyxl.load_workbook(io.BytesIO(xlsx_resp.content))
                    self.assertEqual(
                        wb.sheetnames,
                        ["变更总览", "有效变更清单", "变更日志台账", "DDL与回滚脚本", "Checkpoint快照"],
                    )
                    self.assertEqual(wb.active.title, "变更总览")

                    # 6. 预览 Checkpoint #cp0 回滚计划（应按 LIFO：先 rec_chain，再重建组/tx_amt，最后 old_cust）
                    pv_cp0 = client.post(
                        "/api/modules/standard_migrator/rollback/preview",
                        json={"checkpoint_id": cp0["id"], "prefer_backup_table": True},
                    ).json()
                    self.assertFalse(pv_cp0["has_conflict"])
                    self.assertEqual(pv_cp0["target_change_count"], 4)
                    self.assertTrue(any(s["mode"] == "BACKUP_SWAP" for s in pv_cp0["steps"]))
                    self.assertIn("IS NULL", pv_cp0["combined_rollback_sql"])

                    # 无备份表偏好时，L3 变更步骤应提示无法还原旧精度数值
                    pv_no_bak = client.post(
                        "/api/modules/standard_migrator/rollback/preview",
                        json={"checkpoint_id": cp0["id"], "prefer_backup_table": False},
                    ).json()
                    self.assertTrue(any("无法还原已截断" in w for w in pv_no_bak["warnings"]))

                    # 7. 测试遇错即停保留断点：在回滚 tx_amt (numeric(18,4)) 时注入失败
                    fake_state.fail_on_sql_substr = "numeric(18,4)"
                    rb_partial = svc.execute_rollback(checkpoint_id=cp0["id"], prefer_backup_table=True)
                    self.assertFalse(rb_partial["ok"])
                    self.assertTrue(rb_partial["partial_rolled_back"])
                    self.assertGreaterEqual(rb_partial["completed_steps"], 1)
                    self.assertIn("numeric(18,4)", rb_partial["error"])

                    # 清除故障，再次一键回滚同一 Checkpoint，自动续滚剩余步骤直到全部恢复
                    fake_state.fail_on_sql_substr = None
                    rb_done = svc.execute_rollback(checkpoint_id=cp0["id"], prefer_backup_table=True)
                    self.assertTrue(rb_done["ok"])
                    self.assertFalse(rb_done["partial_rolled_back"])

                    # 物理表字段、注释与备份表应完全回滚到位
                    t_cust_final = fake_state.get_table("dwd", "t_cust")
                    self.assertEqual(t_cust_final.columns[0].column_name, "old_cust")
                    self.assertEqual(t_cust_final.columns[0].data_type, "varchar(32)")
                    self.assertEqual(t_cust_final.columns[0].column_comment, "")
                    self.assertEqual(t_cust_final.columns[1].data_type, "numeric(18,4)")
                    self.assertEqual(fake_state.get_table("dwd", "t_dist").columns[0].column_name, "dist_key")

                    # 绑标也应自动逆向还原回 old_cust
                    with ctx.store.module_db(scope="workspace") as conn:
                        b_cols_after = [
                            r["column_name"]
                            for r in conn.execute(
                                "SELECT column_name FROM field_standard_bindings WHERE std_code = 'STD_CUST'"
                            ).fetchall()
                        ]
                    self.assertEqual(b_cols_after, ["old_cust"])

                    # 队列状态应已同步复位为非 COMPLETED
                    ws_after = svc.get_workspace_state()
                    self.assertEqual(ws_after["summary"]["completed"], 0)

                    # 删除 Checkpoint 不影响审计日志留存
                    del_cp = client.delete(
                        f"/api/modules/standard_migrator/checkpoints/{cp0['id']}"
                    ).json()
                    self.assertTrue(del_cp["ok"])
                    cl_final = client.get("/api/modules/standard_migrator/changelog").json()
                    self.assertEqual(cl_final["summary"]["applied_count"], 0)
                    self.assertGreaterEqual(cl_final["summary"]["rolled_back_count"], 4)
                    self.assertGreaterEqual(cl_final["summary"]["rollback_event_count"], 3)
            finally:
                ctx.close()

    def test_changelog_5sheet_excel_export_styling_formulas_roundtrip_and_sanitization(self) -> None:
        """校验 5-Sheet 美观可编辑 Excel 导出、公式+缓存初值、下拉/条件格式、防注入清洗与回导复放无重复."""
        from core.excel_handler import parse_excel_checklist

        with tempfile.TemporaryDirectory() as tmpdir:
            app = create_app(private_root=tmpdir)
            ctx: PlatformContext = app.state.platform_ctx
            try:
                prof = ctx.connection_hub.save_profile(
                    {
                        "connection_id": "dws-excel-1",
                        "name": "DWS_EXCEL_TEST",
                        "driver_track": "NATIVE",
                        "db_type": "DWS",
                        "host": "127.0.0.1",
                        "port": 8000,
                        "dbname": "dw_test",
                        "user": "tester",
                        "password": "secret",
                    },
                    connection_id="dws-excel-1",
                )
                svc = StandardMigratorService(ctx)
                svc._ensure_changelog_tables()

                # 预置表中文名与标准字典，验证自动补全
                with ctx.store.module_db(scope="workspace") as conn:
                    conn.execute(
                        """
                        INSERT INTO meta_tables (connection_id, schema_name, table_name, table_comment)
                        VALUES (?, 'dwd', 't_cust', '客户基础信息表')
                        """,
                        (prof.connection_id,),
                    )
                    conn.execute(
                        """
                        INSERT INTO standard_dictionary (std_code, cn_name)
                        VALUES ('STD_CUST', '统一客户编号')
                        """
                    )

                # 1) 链式变更 old_cust -> cust_id -> cust_no（应折为 1 条净变更）
                svc._record_committed_change(
                    {
                        "schema_name": "dwd",
                        "table_name": "t_cust",
                        "ordinal_position": 1,
                        "std_code": "STD_CUST",
                        "before_col_name": "old_cust",
                        "before_col_type": "varchar(32)",
                        "before_col_comment": "老客户号",
                        "after_col_name": "cust_id",
                        "after_col_type": "varchar(64)",
                        "after_col_comment": "客户号",
                        "strategy": "DIRECT_ALTER",
                        "note": "=CMD|' /C calc'!A0",
                    },
                    conn_id=prof.connection_id,
                    conn_name=prof.name,
                    db_type="DWS",
                )
                svc._record_committed_change(
                    {
                        "schema_name": "dwd",
                        "table_name": "t_cust",
                        "ordinal_position": 1,
                        "std_code": "STD_CUST",
                        "before_col_name": "cust_id",
                        "before_col_type": "varchar(64)",
                        "before_col_comment": "客户号",
                        "after_col_name": "cust_no",
                        "after_col_type": "varchar(64)",
                        "after_col_comment": "统一客户编号",
                        "strategy": "DIRECT_ALTER",
                        "note": "=SUM(1,2)人工备注",
                    },
                    conn_id=prof.connection_id,
                    conn_name=prof.name,
                    db_type="DWS",
                )
                # 2) 净抵消变更 a->b 再 b->a（应从有效变更清单自动剔除）
                svc._record_committed_change(
                    {
                        "schema_name": "dwd",
                        "table_name": "t_cust",
                        "ordinal_position": 2,
                        "before_col_name": "tmp_col",
                        "before_col_type": "varchar(20)",
                        "before_col_comment": "临时",
                        "after_col_name": "tmp_col_2",
                        "after_col_type": "varchar(20)",
                        "after_col_comment": "临时",
                        "strategy": "DIRECT_ALTER",
                    },
                    conn_id=prof.connection_id,
                    conn_name=prof.name,
                    db_type="DWS",
                )
                svc._record_committed_change(
                    {
                        "schema_name": "dwd",
                        "table_name": "t_cust",
                        "ordinal_position": 2,
                        "before_col_name": "tmp_col_2",
                        "before_col_type": "varchar(20)",
                        "before_col_comment": "临时",
                        "after_col_name": "tmp_col",
                        "after_col_type": "varchar(20)",
                        "after_col_comment": "临时",
                        "strategy": "DIRECT_ALTER",
                    },
                    conn_id=prof.connection_id,
                    conn_name=prof.name,
                    db_type="DWS",
                )
                # 3) 仅改注释 (L4) + 一条已回滚记录 + 一条 ROLLBACK 审计记录
                r_cmt = svc._record_committed_change(
                    {
                        "schema_name": "dwd",
                        "table_name": "t_cust",
                        "ordinal_position": 3,
                        "before_col_name": "memo",
                        "before_col_type": "varchar(200)",
                        "before_col_comment": "",
                        "after_col_name": "memo",
                        "after_col_type": "varchar(200)",
                        "after_col_comment": "业务备注说明",
                        "strategy": "DIRECT_ALTER",
                    },
                    conn_id=prof.connection_id,
                    conn_name=prof.name,
                    db_type="DWS",
                )
                r_rb = svc._record_committed_change(
                    {
                        "schema_name": "dwd",
                        "table_name": "t_cust",
                        "ordinal_position": 4,
                        "before_col_name": "drop_col",
                        "before_col_type": "varchar(10)",
                        "before_col_comment": "",
                        "after_col_name": "drop_col_new",
                        "after_col_type": "varchar(20)",
                        "after_col_comment": "",
                        "strategy": "DIRECT_ALTER",
                    },
                    conn_id=prof.connection_id,
                    conn_name=prof.name,
                    db_type="DWS",
                )
                svc._mark_changes_rolled_back(
                    step={
                        "change_ids": [r_rb["id"]],
                        "connection_id": prof.connection_id,
                        "connection_name": prof.name,
                        "db_type": "DWS",
                        "schema_name": "dwd",
                        "table_name": "t_cust",
                        "changes_preview": [r_rb],
                    },
                    executed_sql="ALTER TABLE dwd.t_cust RENAME COLUMN drop_col_new TO drop_col;",
                    mode_used="REVERSE_ALTER",
                    rollback_batch_id="rb_test001",
                )

                raw = svc.export_changelog_excel_bytes()
                wb_formula = openpyxl.load_workbook(io.BytesIO(raw), data_only=False)
                wb_cached = openpyxl.load_workbook(io.BytesIO(raw), data_only=True)

                self.assertEqual(
                    wb_formula.sheetnames,
                    ["变更总览", "有效变更清单", "变更日志台账", "DDL与回滚脚本", "Checkpoint快照"],
                )
                self.assertEqual(wb_formula.active.title, "变更总览")

                # Sheet 1: 变更总览（无网格线 + 公式 + 初始缓存值 + 超链接）
                ws_ov = wb_formula["变更总览"]
                self.assertFalse(ws_ov.views.sheetView[0].showGridLines)
                self.assertTrue(str(ws_ov["C5"].value).startswith("=COUNTA("))
                self.assertTrue(str(ws_ov["E5"].value).startswith("=COUNTIF("))
                self.assertEqual(wb_cached["变更总览"]["C5"].value, 2)
                self.assertEqual(wb_cached["变更总览"]["E5"].value, 1)  # L1: old_cust -> cust_no
                self.assertEqual(wb_cached["变更总览"]["J5"].value, 1)  # L4: memo 仅改注释
                self.assertIsNotNone(ws_ov["D9"].hyperlink)
                self.assertIn("有效变更清单", str(ws_ov["D9"].hyperlink.location))

                # Sheet 2: 有效变更清单（数据区零合并单元格、折叠正确、中文名补全、公式防注入、下拉与条件格式）
                ws_eff = wb_formula["有效变更清单"]
                for rng in ws_eff.merged_cells.ranges:
                    self.assertLessEqual(rng.max_row, 2, f"数据区不应存在合并单元格: {rng}")
                self.assertEqual(ws_eff.max_row, 4)  # Row 1-2 表头 + 2 条净变更 (cust_no + memo)
                self.assertEqual(ws_eff["E3"].value, "客户基础信息表")
                self.assertEqual(ws_eff["F3"].value, "old_cust")
                self.assertEqual(ws_eff["I3"].value, "cust_no")
                self.assertEqual(ws_eff["O3"].value, "统一客户编号")
                self.assertEqual(ws_eff["S3"].value, "待确认")
                # 防公式注入：=SUM(...) 应被转义
                self.assertTrue(str(ws_eff["U3"].value).startswith("'="))
                self.assertGreaterEqual(len(ws_eff.data_validations.dataValidation), 1)
                cf_rule_cnt = sum(len(cf.rules) for cf in ws_eff.conditional_formatting)
                self.assertGreaterEqual(cf_rule_cnt, 4)

                # Sheet 3: 变更日志台账（ROLLBACK 状态为「已执行回滚」而非「生效中」，已回滚行带删除线）
                ws_aud = wb_formula["变更日志台账"]
                statuses = [ws_aud.cell(row=r, column=5).value for r in range(2, ws_aud.max_row + 1)]
                self.assertIn("已执行回滚", statuses)
                self.assertIn("已回滚", statuses)
                for r in range(2, ws_aud.max_row + 1):
                    if ws_aud.cell(row=r, column=4).value == "物理回滚":
                        self.assertEqual(ws_aud.cell(row=r, column=5).value, "已执行回滚")
                    if ws_aud.cell(row=r, column=5).value == "已回滚":
                        self.assertTrue(ws_aud.cell(row=r, column=8).font.strike)

                # 回导复放：直接上传 5-Sheet 工作簿应仅解析「有效变更清单」的 2 条净变更，无重复无污染
                reimported = parse_excel_checklist(raw, "DataOG_落标变更清单_test.xlsx")
                self.assertEqual(len(reimported), 2)
                cols_re = {(it["old_col_name"], it["new_col_name"]) for it in reimported}
                self.assertEqual(cols_re, {("old_cust", "cust_no"), ("memo", "memo")})
                cust_re = next(it for it in reimported if it["old_col_name"] == "old_cust")
                self.assertEqual(cust_re["old_col_type"], "varchar(32)")
                self.assertEqual(cust_re["new_col_type"], "varchar(64)")
                self.assertEqual(cust_re["new_col_comment"], "统一客户编号")

                # 定制导出：单 Sheet 且关闭协作列
                raw_min = svc.export_changelog_excel_bytes(
                    sheets="effective",
                    include_collab_cols=False,
                )
                wb_min = openpyxl.load_workbook(io.BytesIO(raw_min))
                self.assertEqual(wb_min.sheetnames, ["有效变更清单"])
                self.assertEqual(wb_min["有效变更清单"].max_column, 17)
            finally:
                ctx.close()

    def test_changelog_filters_transitive_conflicts_note_edit_and_receipt_resume(self) -> None:
        """校验筛选修复(total_events/L4)、传递闭包冲突消解、备注/还原点编辑与多选断点续滚回执."""
        with tempfile.TemporaryDirectory() as tmpdir:
            app = create_app(private_root=tmpdir)
            ctx: PlatformContext = app.state.platform_ctx
            try:
                prof1 = ctx.connection_hub.save_profile(
                    {
                        "connection_id": "dws-a",
                        "name": "DWS_A",
                        "driver_track": "NATIVE",
                        "db_type": "DWS",
                        "host": "127.0.0.1",
                        "port": 8000,
                        "dbname": "dw_a",
                        "user": "tester",
                        "password": "secret",
                    },
                    connection_id="dws-a",
                )
                prof2 = ctx.connection_hub.save_profile(
                    {
                        "connection_id": "dws-b",
                        "name": "DWS_B",
                        "driver_track": "NATIVE",
                        "db_type": "DWS",
                        "host": "127.0.0.1",
                        "port": 8001,
                        "dbname": "dw_b",
                        "user": "tester",
                        "password": "secret",
                    },
                    connection_id="dws-b",
                )
                fake_state = _FakeDWSState()
                fake_state.add_table(
                    TableMeta(
                        schema_name="dwd",
                        table_name="t_chain",
                        exists=True,
                        columns=[
                            ColumnMeta(1, "c_v3", "varchar(64)", column_comment="v3"),
                            ColumnMeta(2, "amt", "numeric(10,2)", column_comment="金额"),
                        ],
                    )
                )
                fake_state.add_table(
                    TableMeta(
                        schema_name="dwd",
                        table_name="t_other",
                        exists=True,
                        columns=[ColumnMeta(1, "x_new", "varchar(32)", column_comment="")],
                    )
                )

                client = TestClient(app)
                svc = StandardMigratorService(ctx)

                def _open_conn(self_eng: DWSMigratorEngine):
                    return _FakeDWSConn(fake_state)

                def _inspect(self_eng: DWSMigratorEngine, sch: str, tbl: str) -> TableMeta:
                    return fake_state.get_table(sch, tbl)

                def _fetch_batch(self_eng: DWSMigratorEngine, pairs: List[Tuple[str, str]]) -> Dict[Tuple[str, str], TableMeta]:
                    out: Dict[Tuple[str, str], TableMeta] = {}
                    for s, t in pairs:
                        m = fake_state.get_table(s, t)
                        if m.exists:
                            out[(s.lower(), t.lower())] = m
                    return out

                with (
                    mock.patch.object(DWSMigratorEngine, "_open_dws_connection", _open_conn),
                    mock.patch.object(DWSMigratorEngine, "inspect_table_metadata", _inspect),
                    mock.patch.object(DWSMigratorEngine, "_fetch_real_tables_metadata_batch", _fetch_batch),
                    mock.patch.object(
                        StandardMigratorService,
                        "get_table_compliance",
                        return_value={"ok": True, "columns": []},
                    ),
                ):
                    # 在 prof1 上构造 3 层链式变更：c_v0 -> c_v1 (#1) -> c_v2 (#2) -> c_v3 (#3)
                    r1 = svc._record_committed_change(
                        {
                            "schema_name": "dwd",
                            "table_name": "t_chain",
                            "ordinal_position": 1,
                            "before_col_name": "c_v0",
                            "before_col_type": "varchar(16)",
                            "before_col_comment": "v0",
                            "after_col_name": "c_v1",
                            "after_col_type": "varchar(32)",
                            "after_col_comment": "v1",
                            "strategy": "DIRECT_ALTER",
                        },
                        conn_id=prof1.connection_id,
                        conn_name=prof1.name,
                        db_type="DWS",
                    )
                    cp_mid = svc.create_checkpoint("中间基准点", connection_id=prof1.connection_id)["checkpoint"]
                    r2 = svc._record_committed_change(
                        {
                            "schema_name": "dwd",
                            "table_name": "t_chain",
                            "ordinal_position": 1,
                            "before_col_name": "c_v1",
                            "before_col_type": "varchar(32)",
                            "before_col_comment": "v1",
                            "after_col_name": "c_v2",
                            "after_col_type": "varchar(48)",
                            "after_col_comment": "v2",
                            "strategy": "DIRECT_ALTER",
                        },
                        conn_id=prof1.connection_id,
                        conn_name=prof1.name,
                        db_type="DWS",
                    )
                    r3 = svc._record_committed_change(
                        {
                            "schema_name": "dwd",
                            "table_name": "t_chain",
                            "ordinal_position": 1,
                            "before_col_name": "c_v2",
                            "before_col_type": "varchar(48)",
                            "before_col_comment": "v2",
                            "after_col_name": "c_v3",
                            "after_col_type": "varchar(64)",
                            "after_col_comment": "v3",
                            "strategy": "DIRECT_ALTER",
                        },
                        conn_id=prof1.connection_id,
                        conn_name=prof1.name,
                        db_type="DWS",
                    )
                    # 在 prof2 上也写入一条 L4 变更
                    r_p2 = svc._record_committed_change(
                        {
                            "schema_name": "dwd",
                            "table_name": "t_other",
                            "ordinal_position": 1,
                            "before_col_name": "x_new",
                            "before_col_type": "varchar(16)",
                            "before_col_comment": "",
                            "after_col_name": "x_new",
                            "after_col_type": "varchar(32)",
                            "after_col_comment": "扩容",
                            "strategy": "DIRECT_ALTER",
                        },
                        conn_id=prof2.connection_id,
                        conn_name=prof2.name,
                        db_type="DWS",
                    )

                    # 1) get_workspace_state 附带 applied_changelog_count
                    ws_state = svc.get_workspace_state()
                    self.assertEqual(ws_state["summary"]["applied_changelog_count"], 4)

                    # 2) summary.total_events 严格按 connection_id 统计 + since_checkpoint_id 过滤
                    cl_p1 = client.get(
                        f"/api/modules/standard_migrator/changelog?connection_id={prof1.connection_id}"
                    ).json()
                    self.assertEqual(cl_p1["summary"]["total_events"], 3)
                    cl_since = client.get(
                        f"/api/modules/standard_migrator/changelog?since_checkpoint_id={cp_mid['id']}"
                    ).json()
                    self.assertEqual(cl_since["summary"]["total_events"], 2)

                    # 3) 备注编辑 + 还原点编辑 + 详情查询
                    note_res = client.patch(
                        f"/api/modules/standard_migrator/changelog/{r3['id']}/note",
                        json={"note": "已通知下游报表组改造"},
                    ).json()
                    self.assertTrue(note_res["ok"])
                    self.assertEqual(note_res["log"]["note"], "已通知下游报表组改造")

                    det_res = client.get(
                        f"/api/modules/standard_migrator/changelog/{r3['id']}"
                    ).json()
                    self.assertEqual(det_res["log"]["note"], "已通知下游报表组改造")

                    cp_upd = client.patch(
                        f"/api/modules/standard_migrator/checkpoints/{cp_mid['id']}",
                        json={"name": "重命名基准点", "description": "新说明"},
                    ).json()
                    self.assertTrue(cp_upd["ok"])
                    self.assertEqual(cp_upd["checkpoint"]["name"], "重命名基准点")

                    # 4) 3 层链式传递闭包冲突检测：只选 #r1，应一次性找出 #r2 和 #r3 全部阻塞项
                    pv_block = client.post(
                        "/api/modules/standard_migrator/rollback/preview",
                        json={"change_ids": [r1["id"]]},
                    ).json()
                    self.assertTrue(pv_block["has_conflict"])
                    self.assertEqual(set(pv_block["blocking_change_ids"]), {r2["id"], r3["id"]})
                    self.assertEqual(set(pv_block["suggested_change_ids"]), {r1["id"], r2["id"], r3["id"]})

                    # 传入 include_blocking=True 一键消解冲突
                    pv_resolved = client.post(
                        "/api/modules/standard_migrator/rollback/preview",
                        json={"change_ids": [r1["id"]], "include_blocking": True},
                    ).json()
                    self.assertFalse(pv_resolved["has_conflict"])
                    self.assertEqual(pv_resolved["target_change_count"], 3)

                    # 5) 多选 change_ids 断点中断 + 回执单字段 + 使用 remaining_change_ids 一键续滚
                    fake_state.fail_on_sql_substr = "varchar(32)"
                    rb_part = svc.execute_rollback(
                        change_ids=[r1["id"]],
                        include_blocking=True,
                    )
                    self.assertFalse(rb_part["ok"])
                    self.assertTrue(rb_part["partial_rolled_back"])
                    self.assertTrue(rb_part["rollback_batch_id"].startswith("rb_"))
                    self.assertEqual(len(rb_part["step_results"]), 3)
                    self.assertEqual(rb_part["step_results"][0]["status"], "COMPLETED")
                    self.assertEqual(rb_part["step_results"][1]["status"], "FAILED")
                    self.assertEqual(rb_part["step_results"][2]["status"], "PENDING")
                    self.assertEqual(rb_part["remaining_change_ids"], [r2["id"], r1["id"]])
                    self.assertTrue(rb_part["remaining_rollback_sql"])

                    # 清除故障，使用 remaining_change_ids 一键断点续滚
                    fake_state.fail_on_sql_substr = None
                    rb_resume = svc.execute_rollback(change_ids=rb_part["remaining_change_ids"])
                    self.assertTrue(rb_resume["ok"])
                    self.assertEqual(rb_resume["completed_steps"], 2)
                    self.assertEqual(rb_resume["remaining_change_ids"], [])
                    self.assertEqual(fake_state.get_table("dwd", "t_chain").columns[0].column_name, "c_v0")

                    # 6) 筛选 L4 绝不混入刚才产生的 ROLLBACK 审计事件
                    cl_l4 = client.get(
                        f"/api/modules/standard_migrator/changelog?connection_id={prof1.connection_id}&risk_level=L4"
                    ).json()
                    self.assertEqual(cl_l4["logs"], [])
                    self.assertGreaterEqual(cl_l4["summary"]["rollback_event_count"], 3)
                    self.assertGreaterEqual(r_p2["id"], 1)
            finally:
                ctx.close()

    def test_frontend_migrator_risk_and_changelog_modules_syntax_and_security(self) -> None:
        """校验新增与修改的前端 ES Modules 严格零 XSS、零阻塞弹窗且语法通过 Node.js 检查."""
        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        js_files = [
            os.path.join(root_dir, "static", "js", "api", "migrator_api.js"),
            os.path.join(root_dir, "static", "js", "ui", "data_grid.js"),
            os.path.join(root_dir, "static", "js", "views", "standard_view.js"),
            os.path.join(root_dir, "static", "js", "views", "standard_migrator", "changelog_panel.js"),
            os.path.join(root_dir, "static", "js", "views", "standard_migrator", "changelog_modals.js"),
            os.path.join(root_dir, "static", "js", "views", "standard_migrator", "modals.js"),
            os.path.join(root_dir, "static", "js", "views", "standard_migrator_view.js"),
        ]
        node_bin = shutil.which("node")
        for jf in js_files:
            with open(jf, "r", encoding="utf-8") as fh:
                src = fh.read()
            self.assertNotIn("innerHTML", src)
            self.assertNotIn("outerHTML", src)
            self.assertNotIn("insertAdjacentHTML", src)
            self.assertNotRegex(src, r"\bwindow\.(?:alert|confirm|prompt)\s*\(")
            if node_bin:
                proc = subprocess.run(
                    [node_bin, "--check", jf],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, f"{jf} 语法校验失败: {proc.stderr}")
