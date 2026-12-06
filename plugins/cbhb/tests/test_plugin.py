"""Data.O.G 4.0 渤海银行元数据模板导出插件离线自动化单元测试 (tests/test_plugin.py)."""

from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import tempfile
import unittest
from typing import Any, Dict, List, Tuple

import openpyxl

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SDK_DIR = os.environ.get("DATAOG_SDK_DIR", "").strip() or os.path.join(_ROOT, ".dataog_sdk")
if _SDK_DIR not in sys.path:
    sys.path.insert(0, _SDK_DIR)

import dev_host
import validate_plugin


def _post_multipart(
    app: Any,
    path: str,
    *,
    fields: Dict[str, str],
    file_field: str,
    filename: str,
    file_bytes: bytes,
    content_type: str = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
) -> Tuple[int, bytes]:
    boundary = "----CbhbTestBoundary987654321"
    parts: List[bytes] = []
    for k, v in fields.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
            f"{v}\r\n".encode("utf-8")
        )
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
        + file_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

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

    async def _run() -> Tuple[int, bytes]:
        sent = False
        done = asyncio.Event()
        status_code = 500
        chunks: List[bytes] = []

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await done.wait()
            return {"type": "http.disconnect"}

        async def send(msg):
            nonlocal status_code
            if msg["type"] == "http.response.start":
                status_code = int(msg["status"])
            elif msg["type"] == "http.response.body":
                chunks.append(msg.get("body") or b"")
                if not msg.get("more_body", False):
                    done.set()

        await app(scope, receive, send)
        return status_code, b"".join(chunks)

    return asyncio.run(_run())


def _seed_standard_and_cross_tables(ctx: Any, conn_id: str, schema_name: str, table_name: str, cols: List[str]) -> None:
    """在测试工作区 SQLite 中构造标准字典、模块2落标绑定与模块3跨环境对比表."""
    with ctx.store.module_db(scope="workspace") as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS standard_dictionary (
                std_code TEXT PRIMARY KEY,
                cn_name TEXT NOT NULL DEFAULT '',
                en_name TEXT NOT NULL DEFAULT '',
                biz_definition TEXT NOT NULL DEFAULT '',
                data_format TEXT NOT NULL DEFAULT '',
                ref_code_no TEXT NOT NULL DEFAULT '',
                security_level TEXT NOT NULL DEFAULT '',
                domain_name TEXT NOT NULL DEFAULT '',
                cat_l1 TEXT NOT NULL DEFAULT '',
                cat_l2 TEXT NOT NULL DEFAULT '',
                cat_l3 TEXT NOT NULL DEFAULT '',
                version_no TEXT NOT NULL DEFAULT ''
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS field_standard_bindings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                connection_id TEXT NOT NULL,
                schema_name TEXT NOT NULL,
                table_name TEXT NOT NULL,
                column_name TEXT NOT NULL,
                col_key TEXT NOT NULL,
                std_code TEXT NOT NULL DEFAULT '',
                compliance_status TEXT NOT NULL DEFAULT 'COMPLIANT'
            );
            """
        )
        conn.execute(
            """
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
                updated_at TEXT NOT NULL DEFAULT ''
            );
            """
        )
        conn.execute(
            """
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
                updated_at TEXT NOT NULL DEFAULT ''
            );
            """
        )

        # 标准字典 2 条
        conn.execute(
            """
            INSERT OR REPLACE INTO standard_dictionary
            (std_code, cn_name, en_name, biz_definition, data_format, ref_code_no, security_level, domain_name, cat_l1, cat_l2, cat_l3, version_no)
            VALUES
            ('I002980', '客户编号', 'Customer ID', '全行统一分配给客户的唯一标识编码', 'c..32', '', '3', '客户域', '客户', '客户通用信息', '客户基本信息', 'V2.0'),
            ('RDCR000614', '客户名称', 'Customer Name', '客户有效开户证件上的完整名称', 'c..120', 'CD001', '4', '客户域', '客户', '客户通用信息', '客户基本信息', 'V2.0')
            """
        )

        # 第一列由模块2绑定 I002980；第二列仅在模块3绑定 RDCR000614（验证模块2优先 + 模块3兜底）
        if len(cols) >= 1:
            c0 = cols[0]
            conn.execute(
                """
                INSERT INTO field_standard_bindings (connection_id, schema_name, table_name, column_name, col_key, std_code)
                VALUES (?, ?, ?, ?, ?, 'I002980')
                """,
                (conn_id, schema_name, table_name, c0, f"{schema_name.lower()}::{table_name.lower()}::{c0.lower()}"),
            )
        conn.execute(
            """
            INSERT OR REPLACE INTO cross_table_bindings
            (std_table_key, std_schema_name, std_table_name, std_table_comment, source_schema, source_table, target_schema, target_table)
            VALUES ('k1', ?, ?, '客户维度表', ?, ?, ?, ?)
            """,
            (schema_name, table_name, schema_name, table_name, schema_name, table_name),
        )
        if len(cols) >= 1:
            # 故意在模块3对第一列填不同标准码，验证模块2优先生效
            conn.execute(
                """
                INSERT INTO cross_column_bindings
                (std_table_key, row_index, std_col_name, std_col_comment, bound_target_col, target_std_code)
                VALUES ('k1', 1, ?, '跨库客户编号', ?, 'WRONG_FALLBACK')
                """,
                (cols[0], cols[0]),
            )
        if len(cols) >= 2:
            conn.execute(
                """
                INSERT INTO cross_column_bindings
                (std_table_key, row_index, std_col_name, std_col_comment, bound_target_col, target_std_code)
                VALUES ('k1', 2, ?, '客户名称', ?, 'RDCR000614')
                """,
                (cols[1], cols[1]),
            )


class TestCbhbPlugin(unittest.TestCase):
    def test_contract_validation(self) -> None:
        res = validate_plugin.validate_plugin_dir(_ROOT)
        self.assertTrue(res["ok"])
        self.assertEqual(res["plugin_id"], "cbhb")

    def test_crud_vocab_relations_and_batch_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)

            ov = client.get("/api/modules/cbhb/overview")
            self.assertEqual(ov.status_code, 200)
            ov_j = ov.json()
            self.assertTrue(ov_j["ok"])
            self.assertGreaterEqual(len(ov_j["vocab"]["asset_catalog"]), 21)

            ws = client.get("/api/modules/cbhb/schema-workspace?connection_id=conn_demo_sqlite&schema_name=main")
            self.assertEqual(ws.status_code, 200)
            ws_j = ws.json()
            self.assertTrue(ws_j["ok"])
            table_names = [t["table_name"] for t in ws_j["tables"]]
            self.assertIn("dim_customer", table_names)

            # 同步元数据与约束
            sync = client.post(
                "/api/modules/cbhb/schema-sync",
                json={"connection_id": "conn_demo_sqlite", "schema_name": "main", "force_refresh": False},
            )
            self.assertEqual(sync.status_code, 200)
            self.assertTrue(sync.json()["ok"])

            # 批量更新治理属性
            batch = client.post(
                "/api/modules/cbhb/tables-batch-update",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "table_names": table_names,
                    "updates": {
                        "asset_catalog": "客户-客户通用信息-客户基本信息",
                        "table_type": "业务表",
                        "master_replica_flag": "主本",
                        "retention_period": "永久",
                        "cleanup_method": "手工清理",
                        "retention_policy": "长期保留历史数据",
                        "model_designer": "示例设计师",
                    },
                    "mode": "overwrite",
                },
            )
            self.assertEqual(batch.status_code, 200)
            self.assertEqual(batch.json()["updated_count"], len(table_names))

            # 单表配置（含业务主键 + 字段覆写）
            save_t = client.put(
                "/api/modules/cbhb/table-config",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "table_name": "dim_customer",
                    "table_cn_name": "客户维度表",
                    "business_pk": ["cust_id"],
                    "column_overrides": [
                        {"column_name": "cust_name", "col_cn_name": "客户全称", "security_level": "3"}
                    ],
                },
            )
            self.assertEqual(save_t.status_code, 200)
            self.assertEqual(save_t.json()["column_overrides_saved"], 1)

            # 外键 CRUD
            rel_c = client.post(
                "/api/modules/cbhb/relations",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "parent_table": "dim_customer",
                    "parent_key_members": "cust_id",
                    "child_table": table_names[-1],
                    "child_key_members": "cust_id",
                    "cardinality": "1:N",
                },
            )
            self.assertEqual(rel_c.status_code, 200)
            rid = rel_c.json()["relation"]["relation_id"]

            rels = client.get("/api/modules/cbhb/relations?connection_id=conn_demo_sqlite&schema_name=main").json()
            self.assertTrue(any(r["relation_id"] == rid for r in rels["relations"]))

            rel_d = client.delete(f"/api/modules/cbhb/relations/{rid}")
            self.assertEqual(rel_d.status_code, 200)
            self.assertTrue(rel_d.json()["deleted"])

            # 词表新增与重置
            v_put = client.put("/api/modules/cbhb/vocab", json={"vocab": {"storage_mode": ["A1", "A2"]}})
            self.assertEqual(v_put.status_code, 200)
            self.assertIn("A2", v_put.json()["vocab"]["storage_mode"])

            v_rst = client.post("/api/modules/cbhb/vocab/reset")
            self.assertEqual(v_rst.status_code, 200)
            self.assertEqual(v_rst.json()["vocab"]["storage_mode"], ["A1"])

    def test_ai_infer_preview_no_mutation_and_adopt_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            ctx = app.state.platform_ctx
            client = dev_host.DevTestClient(app)

            # 先手工设置 dim_customer 的 table_type 为「业务表」，测试 fill_empty 保护与 overwrite 覆盖
            client.put(
                "/api/modules/cbhb/table-config",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "table_name": "dim_customer",
                    "table_type": "业务表",
                },
            )

            # Mock LLM 返回含 1 个非法词条和 1 个不存在字段的混合响应
            mock_payload = {
                "items": [
                    {
                        "table_name": "dim_customer",
                        "asset_catalog": "客户-客户通用信息-客户基本信息",
                        "table_type": "冗余表",
                        "master_replica_flag": "主本",
                        "replica_source_system": "不存在的系统",
                        "storage_mode": "A1",
                        "retention_period": "永久",
                        "cleanup_method": "手工清理",
                        "retention_policy": "长期保留历史数据",
                        "is_trade_log": "否",
                        "logical_pk": ["cust_id", "non_existent_col"],
                        "business_pk": ["cust_id"],
                        "reason": "客户主数据表，长期保留",
                    }
                ]
            }
            ctx.llm_hub.chat_completion = lambda **kwargs: {
                "content": f"```json\n{json.dumps(mock_payload, ensure_ascii=False)}\n```",
                "model": "mock-llm",
                "provider_id": "mock",
            }

            prev = client.post(
                "/api/modules/cbhb/ai-infer-preview",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "table_names": ["dim_customer"],
                    "targets": ["governance", "logical_pk", "business_pk"],
                },
            )
            self.assertEqual(prev.status_code, 200)
            pj = prev.json()
            self.assertEqual(pj["proposal_count"], 1)
            prop = pj["proposals"][0]
            self.assertEqual(prop["suggested"]["asset_catalog"], "客户-客户通用信息-客户基本信息")
            # 非法词条应被过滤并记录 warning
            self.assertTrue(any("不存在的系统" in w for w in prop["warnings"]))
            # 主本表自动清空 replica_source_system
            self.assertEqual(prop["suggested"].get("replica_source_system", ""), "")

            # 关键断言：预览接口绝不直接写库！
            detail_before = client.get(
                "/api/modules/cbhb/table-detail?connection_id=conn_demo_sqlite&schema_name=main&table_name=dim_customer"
            ).json()
            self.assertEqual(detail_before["config"].get("asset_catalog", ""), "")
            self.assertEqual(detail_before["config"].get("table_type", ""), "业务表")

            # 采纳模式 1：fill_empty（补齐 asset_catalog，但保护人工已填的 table_type='业务表'）
            ad1 = client.post(
                "/api/modules/cbhb/ai-adopt",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "mode": "fill_empty",
                    "items": [{"table_name": "dim_customer", "suggested": prop["suggested"]}],
                },
            )
            self.assertEqual(ad1.status_code, 200)
            detail_after1 = client.get(
                "/api/modules/cbhb/table-detail?connection_id=conn_demo_sqlite&schema_name=main&table_name=dim_customer"
            ).json()
            self.assertEqual(detail_after1["config"]["asset_catalog"], "客户-客户通用信息-客户基本信息")
            self.assertEqual(detail_after1["config"]["table_type"], "业务表")

            # 采纳模式 2：overwrite（覆盖 table_type 为 '冗余表'）
            ad2 = client.post(
                "/api/modules/cbhb/ai-adopt",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "mode": "overwrite",
                    "items": [{"table_name": "dim_customer", "suggested": prop["suggested"]}],
                },
            )
            self.assertEqual(ad2.status_code, 200)
            detail_after2 = client.get(
                "/api/modules/cbhb/table-detail?connection_id=conn_demo_sqlite&schema_name=main&table_name=dim_customer"
            ).json()
            self.assertEqual(detail_after2["config"]["table_type"], "冗余表")

    def test_module2_module3_fusion_and_dual_template_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            ctx = app.state.platform_ctx
            client = dev_host.DevTestClient(app)

            # 读取 dim_customer 真实字段
            det = client.get(
                "/api/modules/cbhb/table-detail?connection_id=conn_demo_sqlite&schema_name=main&table_name=dim_customer"
            ).json()
            cols = [c["column_name"] for c in det["columns"]]
            self.assertGreaterEqual(len(cols), 2)

            _seed_standard_and_cross_tables(ctx, "conn_demo_sqlite", "main", "dim_customer", cols)

            # 配置治理属性、业务主键与人工外键
            client.put(
                "/api/modules/cbhb/table-config",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "table_name": "dim_customer",
                    "table_cn_name": "客户维度表",
                    "asset_catalog": "客户-客户通用信息-客户基本信息",
                    "model_designer": "示例设计师",
                    "storage_mode": "A1",
                    "retention_period": "永久",
                    "cleanup_method": "手工清理",
                    "table_type": "业务表",
                    "master_replica_flag": "主本",
                    "is_trade_log": "否",
                    "retention_policy": "长期保留历史数据",
                    "business_pk": [cols[0]],
                },
            )
            client.post(
                "/api/modules/cbhb/relations",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "relation_name": "fk_demo_cust",
                    "parent_table": "dim_customer",
                    "parent_key_members": cols[0],
                    "child_table": "dim_customer",
                    "child_key_members": cols[1],
                    "cardinality": "1:N",
                },
            )

            # 导出前体检
            pre = client.post(
                "/api/modules/cbhb/export-preflight",
                json={"connection_id": "conn_demo_sqlite", "schema_name": "main", "export_scope": "BOUND_ONLY"},
            )
            self.assertEqual(pre.status_code, 200)
            pre_j = pre.json()
            self.assertEqual(pre_j["stats"]["export_table_count"], 1)
            self.assertEqual(pre_j["stats"]["bound_column_count"], 2)
            self.assertEqual(pre_j["stats"]["relation_count"], 1)

            # 1) 导出 PG 版 (29列 所有字段 / 17列 关系)
            exp_pg = client.post(
                "/api/modules/cbhb/export-excel",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "template_profile": "PG",
                    "export_scope": "BOUND_ONLY",
                    "fill_extended_std_cols": False,
                },
            )
            self.assertEqual(exp_pg.status_code, 200)
            wb_pg = openpyxl.load_workbook(io.BytesIO(exp_pg.content), data_only=False)
            self.assertEqual(wb_pg.sheetnames, ["目录", "所有字段", "索引", "关系", "主题域"])
            self.assertEqual(wb_pg["目录"].max_column, 18)
            self.assertEqual(wb_pg["目录"].cell(2, 1).value, "索引")
            self.assertEqual(wb_pg["目录"].cell(2, 2).hyperlink.location, "'目录'!A1")
            self.assertEqual(wb_pg["目录"].cell(3, 4).value, "dim_customer")
            self.assertEqual(wb_pg["目录"].cell(4, 1).value, "列表")
            self.assertEqual(wb_pg["目录"].cell(4, 2).hyperlink.location, "'所有字段'!A1")

            ws_f_pg = wb_pg["所有字段"]
            self.assertEqual(ws_f_pg.max_column, 29)
            # 第1列命中模块2 I002980（覆盖模块3的 WRONG_FALLBACK）
            self.assertEqual(ws_f_pg.cell(2, 16).value, "I002980")
            self.assertEqual(ws_f_pg.cell(2, 22).value, "Y")  # 业务主键
            self.assertEqual(ws_f_pg.cell(2, 27).value, "3")  # 安全等级来自数标
            self.assertIsNone(ws_f_pg.cell(2, 17).value)      # 默认不填扩展列
            # 第2列由模块3兜底命中 RDCR000614，且为手动外键子列 -> 外键(FK)=Y
            self.assertEqual(ws_f_pg.cell(3, 16).value, "RDCR000614")
            self.assertEqual(ws_f_pg.cell(3, 12).value, "Y")

            self.assertEqual(wb_pg["关系"].max_column, 17)
            self.assertEqual(wb_pg["关系"].cell(2, 2).value, "fk_demo_cust")
            self.assertEqual(wb_pg["主题域"].max_row, 1)  # 主题域正文留空

            # 2) 导出 DWS 版 (28列 所有字段 / 18列 关系 / 开启扩展数标列)
            exp_dws = client.post(
                "/api/modules/cbhb/export-excel",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "template_profile": "DWS",
                    "export_scope": "BOUND_ONLY",
                    "fill_extended_std_cols": True,
                },
            )
            self.assertEqual(exp_dws.status_code, 200)
            wb_dws = openpyxl.load_workbook(io.BytesIO(exp_dws.content), data_only=False)
            self.assertEqual(wb_dws["目录"].cell(3, 2).value, "=ROW()-2")
            ws_f_dws = wb_dws["所有字段"]
            self.assertEqual(ws_f_dws.max_column, 28)
            self.assertEqual(ws_f_dws.cell(2, 1).value, "=ROW()-1")
            self.assertEqual(ws_f_dws.cell(2, 8).value, "c..32")   # 数据格式扩展列
            self.assertEqual(ws_f_dws.cell(2, 17).value, "I002980")
            self.assertEqual(ws_f_dws.cell(2, 18).value, "客户编号")  # 数据标准扩展列
            self.assertEqual(ws_f_dws.cell(2, 24).value, "客户域")    # 主题扩展列
            self.assertEqual(wb_dws["关系"].max_column, 18)

    def test_import_synthetic_pg_and_dws_history_templates(self) -> None:
        """在内存中构造脱敏 PG(29列) 与 DWS(28列) 历史模板 Excel，验证回导治理属性、代理键业务主键分离与新词条提取."""

        def _build_pg_sample_bytes() -> bytes:
            wb = openpyxl.Workbook()
            ws_cat = wb.active
            ws_cat.title = "目录"
            ws_cat.append([
                "类型", "Id\n(Build-In Id)", "中文名", "名称", "Schema", "定义\n(Definition)",
                "资产目录", "模型设计师", "数据存储方式", "数据存储期限", "数据清理方式",
                "表类型", "主副本标识", "副本数据来源系统", "副本数据来源数据表",
                "是否交易日志表", "数据保留策略", "交易日志",
            ])
            ws_cat.append(["索引", "目录"])
            ws_cat.append([
                "表", 1, "卡片权限配置表", "dp_wt_cardcatalog_auth", "rdam", "卡片权限配置表",
                "业务支撑-科技系统管理信息-自定义新目录", "示例设计师", "A1", "永久", "手工清理",
                "技术表-参数配置", "主本", None, None, "否", "长期保留历史数据", None,
            ])
            ws_cat.append(["列表", "所有字段"])

            ws_f = wb.create_sheet("所有字段")
            ws_f.append([
                "Id\n(Build-In Id)", "Schema", "表中文名\n(Table Logical Name)", "表名\n(Table Physical Name)",
                "字段中文名\n(Column Logical Name)", "字段名\n(Column Physical Name)",
                "字段英文名\n(Column English Name)", "数据类型\n(Data Type)", "主键\n(PK)",
                "非空\n(NOT NULL)", "唯一\n(UNIQUE)", "外键\n(FK)", "自增\n(Auto Increment)",
                "默认值\n(Default Value)", "定义\n(Definition)", "数据标准编码\n(Data Standard Code)",
                "数据标准\n(Data Standard)", "数据标准版本\n(Data Standard Version)",
                "枚举代码\n(Standard Code)", "代码引用类型", "引用内建ID", "业务主键",
                "主题", "一级分类", "二级分类", "三级分类", "安全等级", "交易日志", "非空(NOT [NULL])",
            ])
            for idx, (cn, col, is_pk, is_bpk) in enumerate(
                [
                    ("流水号", "serialno", "Y", "N"),
                    ("卡片类型", "cardtype", None, "Y"),
                    ("角色编号", "roleid", None, "Y"),
                    ("机构编号", "corporgid", None, "Y"),
                ],
                1,
            ):
                ws_f.append([
                    idx, "rdam", "卡片权限配置表", "dp_wt_cardcatalog_auth", cn, col, col,
                    "varchar(32)", is_pk, is_pk, is_pk, None, None, None, cn,
                    "STD001", None, None, None, "None", None, is_bpk,
                    None, None, None, None, "4", None, "Y",
                ])

            ws_r = wb.create_sheet("关系")
            ws_r.append([
                "Id\n(Build-In Id)", "关系名称", "关系定义", "关系说明", "关联类型",
                "父表Schema", "父表名", "父键", "父键类型", "父键成员",
                "子表Schema", "子表名", "子键名", "子键成员", "关系基数", "关系类型", "子类型",
            ])
            ws_r.append([
                1, "fk_auth_role", "角色关联", "", "NonIdentifying",
                "rdam", "sys_role", "sys_role_pkey", "PrimaryKey", "roleid",
                "rdam", "dp_wt_cardcatalog_auth", "fk_auth_role", "roleid", "1:N", "NonIdentifying", None,
            ])

            buf = io.BytesIO()
            wb.save(buf)
            return buf.getvalue()

        def _build_dws_sample_bytes() -> bytes:
            wb = openpyxl.Workbook()
            ws_cat = wb.active
            ws_cat.title = "目录"
            ws_cat.append([
                "类型", "Id\n\n(Build-In Id)", "中文名", "名称", "Schema", "定义\n\n(Definition)",
                "资产目录", "模型设计师", "数据存储方式", "数据存储期限", "数据清理方式",
                "表类型", "主副本标识", "副本数据来源系统", "副本数据来源数据表",
                "是否交易日志表", "数据保留策略", "交易日志",
            ])
            ws_cat.append(["索引", "目录"])
            ws_cat.append([
                "表", 1, "风险客户快照表", "rdam_api_cust_snap_rd_s", "rdam", "风险客户快照表",
                "风险管理-风险管控信息-风险监测信息", "示例设计师", "A1", "3 年", "定期自动删除",
                "冗余表", "副本", "风险领域集市", None, "否", "近30天 及 近3年月末", None,
            ])
            ws_cat.append(["列表", "所有字段"])

            ws_i = wb.create_sheet("索引")
            ws_i.append([
                "Id\n\n(Build-In Id)", "Schema", "表中文名", "表名", "索引名称",
                "索引类型", "索引成员", "宏", "是否唯一", "不产生ddl", "类型",
            ])
            ws_i.append([
                1, "rdam", "风险客户快照表", "rdam_api_cust_snap_rd_s",
                "rdam_api_cust_snap_rd_s_pkey", "PrimaryKey", "dw_snsh_dt,cust_no",
                "pk_%owner%_%keyid%", "Y", None, "表",
            ])

            buf = io.BytesIO()
            wb.save(buf)
            return buf.getvalue()

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)

            st_pg, raw_pg = _post_multipart(
                app,
                "/api/modules/cbhb/import-history",
                fields={"connection_id": "conn_pg_test", "schema_name": "rdam", "merge_mode": "overwrite"},
                file_field="file",
                filename="synthetic_pg.xlsx",
                file_bytes=_build_pg_sample_bytes(),
            )
            self.assertEqual(st_pg, 200)
            res_pg = json.loads(raw_pg.decode("utf-8"))
            self.assertTrue(res_pg["ok"])
            self.assertEqual(res_pg["imported_tables"], 1)
            self.assertEqual(res_pg["imported_relations"], 1)
            self.assertIn("asset_catalog", res_pg["vocab_added"])

            det_pg = client.get(
                "/api/modules/cbhb/table-detail?connection_id=conn_pg_test&schema_name=rdam&table_name=dp_wt_cardcatalog_auth"
            ).json()
            self.assertEqual([c.lower() for c in det_pg["logical_pk"]], ["serialno"])
            self.assertEqual({c.lower() for c in det_pg["business_pk"]}, {"cardtype", "roleid", "corporgid"})

            st_dws, raw_dws = _post_multipart(
                app,
                "/api/modules/cbhb/import-history",
                fields={"connection_id": "conn_dws_test", "schema_name": "rdam", "merge_mode": "fill_empty"},
                file_field="file",
                filename="synthetic_dws.xlsx",
                file_bytes=_build_dws_sample_bytes(),
            )
            self.assertEqual(st_dws, 200)
            res_dws = json.loads(raw_dws.decode("utf-8"))
            self.assertTrue(res_dws["ok"])
            self.assertEqual(res_dws["imported_tables"], 1)

            det_dws = client.get(
                "/api/modules/cbhb/table-detail?connection_id=conn_dws_test&schema_name=rdam&table_name=rdam_api_cust_snap_rd_s"
            ).json()
            self.assertEqual([c.lower() for c in det_dws["logical_pk"]], ["dw_snsh_dt", "cust_no"])
            self.assertEqual(det_dws["config"]["retention_period"], "3年")


if __name__ == "__main__":
    unittest.main()
