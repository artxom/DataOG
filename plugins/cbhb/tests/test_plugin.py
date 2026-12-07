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
                        "storage_mode": "A5",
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
            v_put = client.put("/api/modules/cbhb/vocab", json={"vocab": {"storage_mode": ["A1", "A2", "A6"]}})
            self.assertEqual(v_put.status_code, 200)
            self.assertIn("A6", v_put.json()["vocab"]["storage_mode"])

            v_rst = client.post("/api/modules/cbhb/vocab/reset")
            self.assertEqual(v_rst.status_code, 200)
            self.assertEqual(v_rst.json()["vocab"]["storage_mode"], ["A1", "A2", "A3", "A4", "A5"])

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
            # 非 A5 存储方式搭配「永久」+「长期保留历史数据」时自动纠偏为 A5
            self.assertEqual(prop["suggested"].get("storage_mode"), "A5")
            self.assertTrue(any("A5" in w for w in prop["warnings"]))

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
                    "storage_mode": "A5",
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

    def test_ddm_preview_readonly_overwrite_scope_and_invalid_workbook(self) -> None:
        """验证 DDM 只读预览不写库、覆盖更新含字段覆写清理、matched_only/selected_tables 过滤及非法文件拦截."""

        def _build_ddm_for_demo_bytes(col_names: List[str]) -> bytes:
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
                "表", 1, "客户主数据表(DDM新)", "dim_customer", "main", "客户主数据定义",
                "客户-客户通用信息-客户基本信息", "李四", "A1", "永久", "手工清理",
                "冗余表", "主本", None, None, "否", "长期保留历史数据", None,
            ])
            ws_cat.append([
                "表", 2, "未在当前库表", "ghost_unmatched_table", "main", "未命中表",
                "业务支撑-科技系统管理信息-DDM新词条", "李四", "A1", "30天", "定期自动删除",
                "业务表", "主本", None, None, "否", "近 30 天", None,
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
            c0 = col_names[0]
            c1 = col_names[1]
            ws_f.append([
                1, "main", "客户主数据表(DDM新)", "dim_customer", "客户唯一标识(DDM)", c0, c0,
                "varchar(32)", "Y", "Y", "Y", None, None, None, "DDM自定义客户主键定义",
                None, None, None, None, "None", None, "Y",
                None, None, None, None, "4", None, "Y",
            ])
            ws_f.append([
                2, "main", "客户主数据表(DDM新)", "dim_customer", "客户名称(DDM)", c1, "cust_full_name",
                "varchar(120)", None, None, None, None, None, None, "客户名称(DDM)",
                None, None, None, None, "None", None, "N",
                None, None, None, None, "2", None, "Y",
            ])
            buf = io.BytesIO()
            wb.save(buf)
            return buf.getvalue()

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)

            det0 = client.get(
                "/api/modules/cbhb/table-detail?connection_id=conn_demo_sqlite&schema_name=main&table_name=dim_customer"
            ).json()
            col_names = [c["column_name"] for c in det0["columns"]]
            self.assertGreaterEqual(len(col_names), 2)

            # 预置旧配置与旧字段安全等级覆写(c0 security_level='3')
            client.put(
                "/api/modules/cbhb/table-config",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "table_name": "dim_customer",
                    "table_type": "业务表",
                    "model_designer": "张三",
                    "column_overrides": [
                        {"column_name": col_names[0], "security_level": "3"}
                    ],
                },
            )

            ddm_bytes = _build_ddm_for_demo_bytes(col_names)

            # 1) 只读预览：应识别 PG、命中 1 张、未命中 1 张，且不修改数据库
            st_pre, raw_pre = _post_multipart(
                app,
                "/api/modules/cbhb/import-ddm-preview",
                fields={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "merge_mode": "overwrite",
                    "match_scope": "matched_only",
                },
                file_field="file",
                filename="Model_4_PG_demo.xlsx",
                file_bytes=ddm_bytes,
            )
            self.assertEqual(st_pre, 200)
            pre_j = json.loads(raw_pre.decode("utf-8"))
            self.assertTrue(pre_j["ok"])
            self.assertEqual(pre_j["summary"]["detected_profile"], "PG")
            self.assertEqual(pre_j["summary"]["total_ddm_tables"], 2)
            self.assertEqual(pre_j["summary"]["matched_tables"], 1)
            self.assertEqual(pre_j["summary"]["unmatched_tables"], 1)
            self.assertEqual(len(pre_j["tables"]), 1)
            self.assertEqual(pre_j["tables"][0]["table_name"], "dim_customer")
            self.assertIn("table_type", pre_j["tables"][0]["changed_fields"])
            self.assertEqual(pre_j["tables"][0]["diffs"]["table_type"], {"before": "业务表", "after": "冗余表"})
            self.assertGreaterEqual(pre_j["summary"]["vocab_new_count"], 1)

            # 预览绝不写库
            det_check = client.get(
                "/api/modules/cbhb/table-detail?connection_id=conn_demo_sqlite&schema_name=main&table_name=dim_customer"
            ).json()
            self.assertEqual(det_check["config"]["table_type"], "业务表")
            self.assertEqual(det_check["config"]["model_designer"], "张三")

            # 2) 执行覆盖更新（matched_only + selected_tables_json）
            st_imp, raw_imp = _post_multipart(
                app,
                "/api/modules/cbhb/import-history",
                fields={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "merge_mode": "overwrite",
                    "match_scope": "matched_only",
                    "selected_tables_json": json.dumps(["dim_customer"]),
                    "sync_column_overrides": "true",
                    "sync_relations": "true",
                    "sync_vocab": "true",
                },
                file_field="file",
                filename="Model_4_PG_demo.xlsx",
                file_bytes=ddm_bytes,
            )
            self.assertEqual(st_imp, 200)
            imp_j = json.loads(raw_imp.decode("utf-8"))
            self.assertTrue(imp_j["ok"])
            self.assertEqual(imp_j["imported_tables"], 1)
            self.assertEqual(imp_j["skipped_tables"], 1)

            det_after = client.get(
                "/api/modules/cbhb/table-detail?connection_id=conn_demo_sqlite&schema_name=main&table_name=dim_customer"
            ).json()
            self.assertEqual(det_after["config"]["table_type"], "冗余表")
            self.assertEqual(det_after["config"]["model_designer"], "李四")
            cols_by_name = {c["column_name"]: c for c in det_after["columns"]}
            # c0 旧的 security_level='3' 被 DDM 的默认 '4' 覆盖清理，且中文名/定义更新
            self.assertEqual(cols_by_name[col_names[0]]["security_level"], "4")
            self.assertEqual(cols_by_name[col_names[0]]["col_cn_name"], "客户唯一标识(DDM)")
            # c1 安全等级更新为 '2'，英文名更新为 'cust_full_name'
            self.assertEqual(cols_by_name[col_names[1]]["security_level"], "2")
            self.assertEqual(cols_by_name[col_names[1]]["col_en_name"], "cust_full_name")

            # 3) 非法工作簿（不含 DDM 工作表）返回 400
            bad_wb = openpyxl.Workbook()
            bad_wb.active.title = "Sheet1"
            bad_wb.active.append(["foo", "bar"])
            bad_buf = io.BytesIO()
            bad_wb.save(bad_buf)
            st_bad, raw_bad = _post_multipart(
                app,
                "/api/modules/cbhb/import-ddm-preview",
                fields={"connection_id": "conn_demo_sqlite", "schema_name": "main"},
                file_field="file",
                filename="not_ddm.xlsx",
                file_bytes=bad_buf.getvalue(),
            )
            self.assertEqual(st_bad, 400)
            self.assertFalse(json.loads(raw_bad.decode("utf-8"))["ok"])

    def test_frontend_activity_bar_track_call_signatures(self) -> None:
        """静态守卫：确保前端所有 activityBar.track(...) 调用第二参数为异步函数，杜绝 asyncFn is not a function."""
        import re

        frontend_dir = os.path.join(_ROOT, "frontend")
        bad_calls: List[str] = []
        pattern = re.compile(r"activityBar(?:\?\.)?\.track\s*\(([^,]+),([^,)]+)", re.S)
        for cur_root, _, files in os.walk(frontend_dir):
            for fname in files:
                if not fname.endswith(".js"):
                    continue
                fpath = os.path.join(cur_root, fname)
                with open(fpath, "r", encoding="utf-8") as fh:
                    src = fh.read()
                for m in pattern.finditer(src):
                    second_arg = m.group(2).strip()
                    if second_arg.startswith(('"', "'", "`")):
                        bad_calls.append(f"{os.path.relpath(fpath, _ROOT)}: {m.group(0)[:80]}")
        self.assertEqual(bad_calls, [], f"发现错误的 activityBar.track 参数顺序: {bad_calls}")

    def test_bulk_save_tables_single_transaction_and_preserve_unmentioned(self) -> None:
        """验证 tables-bulk-save 单事务多表独立保存、词汇规范化及保留未提及字段与主键."""
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)

            ws = client.get("/api/modules/cbhb/schema-workspace?connection_id=conn_demo_sqlite&schema_name=main").json()
            t_names = [t["table_name"] for t in ws["tables"]]
            self.assertGreaterEqual(len(t_names), 2)
            t0, t1 = t_names[0], t_names[1]

            # 预置 t0 的业务主键与表中文名，确保 bulk_save_tables 仅改指定字段不丢失原有字段
            client.put(
                "/api/modules/cbhb/table-config",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "table_name": t0,
                    "table_cn_name": "保留中文名",
                    "business_pk": ["cust_id"] if t0 == "dim_customer" else ["id"],
                },
            )

            resp = client.post(
                "/api/modules/cbhb/tables-bulk-save",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "items": [
                        {
                            "table_name": t0,
                            "updates": {
                                "asset_catalog": "客户-客户通用信息-客户基本信息",
                                "table_type": "业务表",
                                "retention_period": "3 年",
                            },
                        },
                        {
                            "table_name": t1,
                            "updates": {
                                "table_type": "冗余表",
                                "master_replica_flag": "主本",
                                "model_designer": "王五",
                            },
                        },
                    ],
                },
            )
            self.assertEqual(resp.status_code, 200)
            rj = resp.json()
            self.assertTrue(rj["ok"])
            self.assertEqual(rj["saved_count"], 2)

            d0 = client.get(
                f"/api/modules/cbhb/table-detail?connection_id=conn_demo_sqlite&schema_name=main&table_name={t0}"
            ).json()
            self.assertEqual(d0["config"]["table_cn_name"], "保留中文名")
            self.assertEqual(d0["config"]["asset_catalog"], "客户-客户通用信息-客户基本信息")
            self.assertEqual(d0["config"]["retention_period"], "3年")
            self.assertTrue(len(d0["business_pk"]) >= 1)

            d1 = client.get(
                f"/api/modules/cbhb/table-detail?connection_id=conn_demo_sqlite&schema_name=main&table_name={t1}"
            ).json()
            self.assertEqual(d1["config"]["table_type"], "冗余表")
            self.assertEqual(d1["config"]["master_replica_flag"], "主本")
            self.assertEqual(d1["config"]["model_designer"], "王五")

    def test_pg_partition_child_tables_excluded_keeping_parent(self) -> None:
        """验证 PGSQL 连接读取表清单、离线缓存回退与导出时自动过滤分区子表，仅保留分区主表与常规表."""
        from contextlib import contextmanager
        from dataog_plugins.cbhb.db_inspector import clear_pg_partition_cache

        class _FakePgCursor:
            def __init__(self) -> None:
                self._rows: List[Tuple[Any, ...]] = []

            def execute(self, sql: str, params: Any = None) -> None:
                s = " ".join(sql.split()).lower()
                if "relispartition" in s and "pg_attribute" in s:
                    self._rows = [(1,)]
                elif "from pg_catalog.pg_class c" in s and "pg_inherits" in s:
                    self._rows = [
                        ("public", "orders_part_202501"),
                        ("public", "orders_part_202502"),
                    ]
                else:
                    self._rows = []

            def fetchone(self) -> Any:
                return self._rows[0] if self._rows else None

            def fetchall(self) -> List[Tuple[Any, ...]]:
                return list(self._rows)

        class _FakePgConn:
            def cursor(self) -> _FakePgCursor:
                return _FakePgCursor()

            def rollback(self) -> None:
                pass

        clear_pg_partition_cache()
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            ctx = app.state.platform_ctx
            client = dev_host.DevTestClient(app)

            orig_list_profiles = ctx.connection_hub.list_profiles
            orig_get_catalog_tree = ctx.metadata_hub.get_catalog_tree
            orig_readonly_session = ctx.connection_hub.readonly_session

            ctx.connection_hub.list_profiles = lambda: [
                {"connection_id": "conn_pg_part", "name": "PG主库", "db_type": "PGSQL"},
                *(orig_list_profiles() or []),
            ]
            ctx.metadata_hub.get_catalog_tree = lambda cid, auto_refresh=False: (
                {
                    "schemas": [{"schema_name": "public"}],
                    "tables": [
                        {"schema_name": "public", "table_name": "orders_part", "object_type": "PARTITIONED TABLE", "table_comment": "订单分区主表"},
                        {"schema_name": "public", "table_name": "orders_part_202501", "object_type": "TABLE", "table_comment": "1月分区"},
                        {"schema_name": "public", "table_name": "orders_part_202502", "object_type": "TABLE", "table_comment": "2月分区"},
                        {"schema_name": "public", "table_name": "dim_customer", "object_type": "TABLE", "table_comment": "客户表"},
                    ],
                }
                if cid == "conn_pg_part"
                else orig_get_catalog_tree(cid, auto_refresh=auto_refresh)
            )

            @contextmanager
            def _fake_ro(cid: str, timeout_sec: int = 12):
                if cid == "conn_pg_part":
                    yield _FakePgConn()
                    return
                with orig_readonly_session(cid, timeout_sec=timeout_sec) as c:
                    yield c

            ctx.connection_hub.readonly_session = _fake_ro

            # 1) 在线探测：保留分区主表 orders_part 与 dim_customer，剔除两张分区子表
            ws1 = client.get("/api/modules/cbhb/schema-workspace?connection_id=conn_pg_part&schema_name=public")
            self.assertEqual(ws1.status_code, 200)
            names1 = [t["table_name"] for t in ws1.json()["tables"]]
            self.assertEqual(names1, ["dim_customer", "orders_part"])

            # 2) 模拟数据库离线 + 清空内存缓存：应自动命中持久化缓存，依然剔除分区子表
            clear_pg_partition_cache()

            @contextmanager
            def _offline_ro(cid: str, timeout_sec: int = 12):
                if cid == "conn_pg_part":
                    raise RuntimeError("network offline")
                with orig_readonly_session(cid, timeout_sec=timeout_sec) as c:
                    yield c

            ctx.connection_hub.readonly_session = _offline_ro
            ws2 = client.get("/api/modules/cbhb/schema-workspace?connection_id=conn_pg_part&schema_name=public")
            self.assertEqual(ws2.status_code, 200)
            names2 = [t["table_name"] for t in ws2.json()["tables"]]
            self.assertEqual(names2, ["dim_customer", "orders_part"])

            # 3) 导出 Excel 中目录 Sheet 也不包含分区子表
            exp = client.post(
                "/api/modules/cbhb/export-excel",
                json={
                    "connection_id": "conn_pg_part",
                    "schema_name": "public",
                    "template_profile": "PG",
                    "auto_fetch_uncached": False,
                },
            )
            self.assertEqual(exp.status_code, 200)
            wb = openpyxl.load_workbook(io.BytesIO(exp.content), data_only=True)
            cat_tables = [
                str(r[3]).strip()
                for r in wb["目录"].iter_rows(min_row=2, values_only=True)
                if r and r[0] == "表"
            ]
            wb.close()
            self.assertEqual(cat_tables, ["dim_customer", "orders_part"])

    def test_export_sanitizes_illegal_control_chars_and_preserves_dws_formulas(self) -> None:
        """回归验证：导出 PG/DWS 模板时自动清洗 PK\\x02、PK\\x0b 等非法控制字符，同时保留 DWS 公式与纯文本 '='."""
        import datetime
        from decimal import Decimal
        from dataog_plugins.cbhb.excel_io import build_cbhb_workbook_bytes, sanitize_excel_cell

        # 1) 单元校验 sanitize_excel_cell
        illegal_sample = "PK" + "".join(chr(c) for c in list(range(0, 9)) + [11, 12] + list(range(14, 32)) + [127])
        illegal_sample += "\ufffe\uffff\ud800"
        self.assertEqual(sanitize_excel_cell(illegal_sample), "PK")
        self.assertEqual(sanitize_excel_cell("PK\x0b"), "PK")
        self.assertEqual(sanitize_excel_cell("PK\x02\x00"), "PK")
        self.assertEqual(sanitize_excel_cell("line1\tcol2\nline2\r\n"), "line1\tcol2\nline2\r\n")
        self.assertIsNone(sanitize_excel_cell(None))
        self.assertIs(sanitize_excel_cell(True), True)
        self.assertEqual(sanitize_excel_cell(42), 42)
        self.assertEqual(sanitize_excel_cell(3.5), 3.5)
        self.assertEqual(sanitize_excel_cell(Decimal("12.34")), Decimal("12.34"))
        self.assertEqual(sanitize_excel_cell(b"PK\x0b\xe4\xb8\xad"), "PK中")
        tz_dt = datetime.datetime(2026, 12, 7, 13, 30, 0, tzinfo=datetime.timezone.utc)
        self.assertEqual(sanitize_excel_cell(tz_dt), "2026-12-07 13:30:00+00:00")

        # 2) 构建含全套脏控制字符的 4-Sheet 数据并分别导出 PG / DWS
        table_records = [
            {
                "schema_name": "main\x02",
                "table_name": "t_dirty_pk",
                "table_comment": "PK\x0b表",
                "config": {
                    "table_cn_name": "PK\x02客户表",
                    "table_definition": "第一行\n第二行\x00\x0c",
                    "asset_catalog": "客户-客户通用信息-客户基本信息\x0b",
                    "model_designer": "设计师\x02",
                    "trade_log_note": "\x02",
                },
                "effective_pk": ["id\x02"],
                "effective_bpk": ["id\x02"],
                "pk_index_name": "pk_tbl\x02",
                "extra_indexes": [
                    {"index_name": "idx_pk\x0b", "index_type": "NonUniqueKey", "columns": ["code\x03"], "is_unique": False}
                ],
                "columns": [
                    {
                        "column_name": "id\x02",
                        "data_type": "VARCHAR(32)",
                        "is_not_null": True,
                        "column_default": "PK\x03",
                        "column_comment": "PK\x02",
                        "std_code": "STD01\x02",
                        "std_item": {
                            "cn_name": "主键编号\x0b",
                            "en_name": "id_no\x0e",
                            "biz_definition": "标准定义\x0b",
                            "data_format": "c..32\x02",
                            "domain_name": "客户域\x0b",
                            "cat_l1": "一级\x02",
                            "cat_l2": "二级\x0b",
                            "cat_l3": "三级\x0c",
                            "security_level": "4\x02",
                            "version_no": "V1.0\x0b",
                            "ref_code_no": "CD01\x02",
                        },
                        "override": {
                            "col_cn_name": "\x02",  # 纯控制字符应干净回退到 column_comment ("PK")
                            "col_definition": "=1表示有效",
                        },
                    },
                    {
                        "column_name": "code\x03",
                        "data_type": "INTEGER",
                        "is_not_null": False,
                        "column_default": "\x02",  # 纯控制字符应变成 None
                        "column_comment": "状态码\x0b",
                        "std_code": "",
                        "std_item": {},
                        "override": {
                            "col_definition": "-1",
                        },
                    },
                ],
            }
        ]
        relations = [
            {
                "relation_name": "fk_pk\x02",
                "relation_definition": "外键定义\x0b",
                "relation_desc": "说明\x00\x0b",
                "parent_schema": "main\x02",
                "parent_table": "t_dirty_pk",
                "parent_key": "pk_tbl\x02",
                "parent_key_members": "id\x02",
                "child_schema": "main\x02",
                "child_table": "t_dirty_pk",
                "child_key_name": "fk_pk\x02",
                "child_key_members": "code\x03",
                "uml_relation_type": "\x02",
            }
        ]
        settings = {"include_non_pk_indexes": True, "fill_extended_std_cols": True}

        pg_bytes = build_cbhb_workbook_bytes(
            template_profile="PG",
            schema_name="main\x02",
            table_records=table_records,
            relations=relations,
            schema_settings=settings,
        )
        dws_bytes = build_cbhb_workbook_bytes(
            template_profile="DWS",
            schema_name="main\x02",
            table_records=table_records,
            relations=relations,
            schema_settings=settings,
        )

        wb_pg = openpyxl.load_workbook(io.BytesIO(pg_bytes), data_only=False)
        wb_dws = openpyxl.load_workbook(io.BytesIO(dws_bytes), data_only=False)
        try:
            # PG 校验
            self.assertEqual(wb_pg["目录"].cell(3, 3).value, "PK客户表")
            self.assertEqual(wb_pg["目录"].cell(3, 6).value, "第一行\n第二行")
            self.assertIsNone(wb_pg["目录"].cell(3, 18).value)
            self.assertEqual(wb_pg["所有字段"].cell(1, 1).value, "Id\n(Build-In Id)")
            self.assertEqual(wb_pg["所有字段"].cell(2, 5).value, "PK")
            self.assertEqual(wb_pg["所有字段"].cell(2, 14).value, "PK")
            self.assertEqual(wb_pg["所有字段"].cell(2, 15).data_type, "s")
            self.assertEqual(wb_pg["所有字段"].cell(2, 15).value, "=1表示有效")
            self.assertIsNone(wb_pg["所有字段"].cell(3, 14).value)
            self.assertEqual(wb_pg["所有字段"].cell(3, 15).value, "-1")
            self.assertEqual(wb_pg["索引"].cell(2, 5).value, "pk_tbl")
            self.assertEqual(wb_pg["索引"].cell(3, 5).value, "idx_pk")
            self.assertEqual(wb_pg["关系"].cell(2, 2).value, "fk_pk")
            self.assertEqual(wb_pg["关系"].cell(2, 4).value, "说明")

            # DWS 校验：公式必须保留为 formula ('f')，且扩展列与多行表头正常
            self.assertEqual(wb_dws["目录"].cell(1, 2).value, "Id\n\n(Build-In Id)")
            self.assertEqual(wb_dws["目录"].cell(3, 2).data_type, "f")
            self.assertEqual(wb_dws["目录"].cell(3, 2).value, "=ROW()-2")
            self.assertEqual(wb_dws["所有字段"].cell(2, 1).data_type, "f")
            self.assertEqual(wb_dws["所有字段"].cell(2, 1).value, "=ROW()-1")
            self.assertEqual(wb_dws["所有字段"].cell(2, 8).value, "c..32")
            self.assertEqual(wb_dws["所有字段"].cell(2, 16).data_type, "s")
            self.assertEqual(wb_dws["所有字段"].cell(2, 16).value, "=1表示有效")
            self.assertIsNone(wb_dws["关系"].cell(2, 16).value)
        finally:
            wb_pg.close()
            wb_dws.close()

        # 3) 端到端 API 测试：写入含 PK\x02 / PK\x0b 的配置与字段覆写后执行 /export-excel
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)

            det = client.get(
                "/api/modules/cbhb/table-detail?connection_id=conn_demo_sqlite&schema_name=main&table_name=dim_customer"
            ).json()
            col0 = det["columns"][0]["column_name"]

            save_res = client.put(
                "/api/modules/cbhb/table-config",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "table_name": "dim_customer",
                    "table_cn_name": "PK\x02客户维度表",
                    "table_definition": "说明\x0b含控制符",
                    "column_overrides": [
                        {
                            "column_name": col0,
                            "col_cn_name": "PK\x02",
                            "col_definition": "PK\x0b主键标识",
                        }
                    ],
                },
            )
            self.assertEqual(save_res.status_code, 200)

            exp = client.post(
                "/api/modules/cbhb/export-excel",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "template_profile": "PG",
                    "export_scope": "SELECTED",
                    "selected_tables": ["dim_customer"],
                },
            )
            self.assertEqual(exp.status_code, 200)
            wb_api = openpyxl.load_workbook(io.BytesIO(exp.content), data_only=False)
            try:
                self.assertEqual(wb_api["目录"].cell(3, 3).value, "PK客户维度表")
                self.assertEqual(wb_api["所有字段"].cell(2, 5).value, "PK")
                self.assertEqual(wb_api["所有字段"].cell(2, 15).value, "PK主键标识")
            finally:
                wb_api.close()

    def test_dws_nvarchar2_type_preserved_in_detail_and_export(self) -> None:
        """验证华为 DWS 库中 nvarchar2 / character(1) / timestamp without time zone 等物理类型不被降级为 varchar."""
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            ctx = app.state.platform_ctx
            client = dev_host.DevTestClient(app)

            orig_list_profiles = ctx.connection_hub.list_profiles
            orig_get_catalog_tree = ctx.metadata_hub.get_catalog_tree
            ctx.connection_hub.list_profiles = lambda: [
                {"connection_id": "conn_dws_nv", "name": "华为DWS库", "db_type": "DWS"},
                *(orig_list_profiles() or []),
            ]
            ctx.metadata_hub.get_catalog_tree = lambda cid, auto_refresh=False: (
                {
                    "schemas": [{"schema_name": "dwd"}],
                    "tables": [
                        {"schema_name": "dwd", "table_name": "t_dws_types", "object_type": "TABLE", "table_comment": "DWS类型表"}
                    ],
                }
                if cid == "conn_dws_nv"
                else orig_get_catalog_tree(cid, auto_refresh=auto_refresh)
            )

            with ctx.store.module_db(scope="workspace") as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS meta_tables (
                        connection_id TEXT NOT NULL,
                        schema_name TEXT NOT NULL,
                        table_name TEXT NOT NULL,
                        object_type TEXT NOT NULL DEFAULT 'TABLE',
                        table_comment TEXT NOT NULL DEFAULT '',
                        primary_keys_json TEXT NOT NULL DEFAULT '[]',
                        unique_keys_json TEXT NOT NULL DEFAULT '[]',
                        columns_cached INTEGER NOT NULL DEFAULT 1,
                        row_count INTEGER NOT NULL DEFAULT 0
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS meta_columns (
                        connection_id TEXT NOT NULL,
                        schema_name TEXT NOT NULL,
                        table_name TEXT NOT NULL,
                        ordinal_position INTEGER NOT NULL,
                        column_name TEXT NOT NULL,
                        data_type TEXT NOT NULL DEFAULT '',
                        normalized_type TEXT NOT NULL DEFAULT '',
                        is_not_null INTEGER NOT NULL DEFAULT 0,
                        column_default TEXT,
                        column_comment TEXT NOT NULL DEFAULT '',
                        is_primary_key INTEGER NOT NULL DEFAULT 0,
                        index_names_json TEXT NOT NULL DEFAULT '[]'
                    );
                    """
                )
                conn.execute(
                    """
                    INSERT INTO meta_tables (connection_id, schema_name, table_name, object_type, table_comment, primary_keys_json, columns_cached)
                    VALUES ('conn_dws_nv', 'dwd', 't_dws_types', 'TABLE', 'DWS类型表', '["id"]', 1)
                    """
                )
                cols_seed = [
                    (1, "id", "character varying(32)", "varchar(32)", 1),
                    (2, "cust_name", "nvarchar2(100)", "varchar(100)", 0),
                    (3, "ext_note", "nvarchar2", "varchar", 0),
                    (4, "flag", "character(1)", "char(1)", 0),
                    (5, "crt_ts", "timestamp without time zone", "timestamp", 0),
                ]
                for ord_pos, cname, raw_t, norm_t, is_pk in cols_seed:
                    conn.execute(
                        """
                        INSERT INTO meta_columns (
                            connection_id, schema_name, table_name, ordinal_position,
                            column_name, data_type, normalized_type, is_not_null, is_primary_key
                        ) VALUES ('conn_dws_nv', 'dwd', 't_dws_types', ?, ?, ?, ?, ?, ?)
                        """,
                        (ord_pos, cname, raw_t, norm_t, is_pk, is_pk),
                    )

            det = client.get(
                "/api/modules/cbhb/table-detail?connection_id=conn_dws_nv&schema_name=dwd&table_name=t_dws_types"
            )
            self.assertEqual(det.status_code, 200)
            det_types = {c["column_name"]: c["data_type"] for c in det.json()["columns"]}
            self.assertEqual(det_types["cust_name"], "nvarchar2(100)")
            self.assertEqual(det_types["ext_note"], "nvarchar2")
            self.assertEqual(det_types["flag"], "character(1)")
            self.assertEqual(det_types["crt_ts"], "timestamp without time zone")

            # DWS 模板导出：全部保留库内物理类型
            exp_dws = client.post(
                "/api/modules/cbhb/export-excel",
                json={
                    "connection_id": "conn_dws_nv",
                    "schema_name": "dwd",
                    "template_profile": "DWS",
                    "auto_fetch_uncached": False,
                },
            )
            self.assertEqual(exp_dws.status_code, 200)
            wb_dws = openpyxl.load_workbook(io.BytesIO(exp_dws.content), data_only=False)
            try:
                ws_f = wb_dws["所有字段"]
                exported_types = {ws_f.cell(r, 6).value: ws_f.cell(r, 9).value for r in range(2, ws_f.max_row + 1)}
                self.assertEqual(exported_types["cust_name"], "nvarchar2(100)")
                self.assertEqual(exported_types["ext_note"], "nvarchar2")
                self.assertEqual(exported_types["flag"], "character(1)")
                self.assertEqual(exported_types["crt_ts"], "timestamp without time zone")
            finally:
                wb_dws.close()

            # PG 模板导出：nvarchar2 仍强制保留，character varying 可正常使用归一化 varchar(32)
            exp_pg = client.post(
                "/api/modules/cbhb/export-excel",
                json={
                    "connection_id": "conn_dws_nv",
                    "schema_name": "dwd",
                    "template_profile": "PG",
                    "auto_fetch_uncached": False,
                },
            )
            self.assertEqual(exp_pg.status_code, 200)
            wb_pg = openpyxl.load_workbook(io.BytesIO(exp_pg.content), data_only=False)
            try:
                ws_f_pg = wb_pg["所有字段"]
                exported_pg_types = {ws_f_pg.cell(r, 6).value: ws_f_pg.cell(r, 8).value for r in range(2, ws_f_pg.max_row + 1)}
                self.assertEqual(exported_pg_types["id"], "varchar(32)")
                self.assertEqual(exported_pg_types["cust_name"], "nvarchar2(100)")
                self.assertEqual(exported_pg_types["ext_note"], "nvarchar2")
            finally:
                wb_pg.close()

    def test_storage_mode_definitions_and_a5_only_permanent_rule(self) -> None:
        """验证 A1~A5 存储方式定义、仅 A5 可用「永久」硬性校验、历史遗留冲突体检以及 AI 纠偏."""
        from dataog_plugins.cbhb.ai_infer import _validate_and_diff_item
        from dataog_plugins.cbhb.constants import STORAGE_MODE_DEFINITIONS, normalize_vocab_value

        self.assertEqual(
            STORAGE_MODE_DEFINITIONS,
            {
                "A1": "全量切片",
                "A2": "增量切片",
                "A3": "全量拉链",
                "A4": "增量拉链",
                "A5": "主表装载",
            },
        )
        self.assertEqual(normalize_vocab_value("storage_mode", "A5 · 主表装载"), "A5")
        self.assertEqual(normalize_vocab_value("storage_mode", "主表装载"), "A5")
        self.assertEqual(normalize_vocab_value("storage_mode", "a3"), "A3")

        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)

            ov = client.get("/api/modules/cbhb/overview").json()
            self.assertEqual(ov["vocab"]["storage_mode"], ["A1", "A2", "A3", "A4", "A5"])
            self.assertEqual(ov["storage_mode_definitions"], STORAGE_MODE_DEFINITIONS)

            ws0 = client.get("/api/modules/cbhb/schema-workspace?connection_id=conn_demo_sqlite&schema_name=main").json()
            self.assertEqual(ws0["storage_mode_definitions"], STORAGE_MODE_DEFINITIONS)
            tname = ws0["tables"][0]["table_name"]

            # 1) 非 A5 不可设置「永久」：table-config / batch-update / bulk-save 均拦截返回 400
            for bad_mode in ("A1", "A2", "A3", "A4"):
                r_bad = client.put(
                    "/api/modules/cbhb/table-config",
                    json={
                        "connection_id": "conn_demo_sqlite",
                        "schema_name": "main",
                        "table_name": tname,
                        "storage_mode": bad_mode,
                        "retention_period": "永久",
                    },
                )
                self.assertEqual(r_bad.status_code, 400, f"{bad_mode} + 永久 应返回 400")
                self.assertIn("A5", r_bad.json().get("error", ""))

            r_batch_bad = client.post(
                "/api/modules/cbhb/tables-batch-update",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "table_names": [tname],
                    "updates": {"storage_mode": "A2", "retention_period": "永久"},
                    "mode": "overwrite",
                },
            )
            self.assertEqual(r_batch_bad.status_code, 400)

            r_bulk_bad = client.post(
                "/api/modules/cbhb/tables-bulk-save",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "items": [{"table_name": tname, "updates": {"storage_mode": "A3", "retention_period": "永久"}}],
                },
            )
            self.assertEqual(r_bulk_bad.status_code, 400)

            # 2) A5 + 永久，以及 A1~A4 + 有限期限（3年/30天/1天）均允许
            r_ok_a5 = client.put(
                "/api/modules/cbhb/table-config",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "table_name": tname,
                    "storage_mode": "A5",
                    "retention_period": "永久",
                    "retention_policy": "长期保留历史数据",
                },
            )
            self.assertEqual(r_ok_a5.status_code, 200)

            r_ok_a2 = client.put(
                "/api/modules/cbhb/table-config",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "table_name": tname,
                    "storage_mode": "A2",
                    "retention_period": "30天",
                    "retention_policy": "近 30 天",
                },
            )
            self.assertEqual(r_ok_a2.status_code, 200)

            # 3) 历史 DDM 导入保留兼容性，但在工作区状态和导出体检中标红提示冲突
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
                "表", 1, "历史遗留表", tname, "main", "历史遗留表",
                "客户-客户通用信息-客户基本信息", "李四", "A1", "永久", "手工清理",
                "业务表", "主本", None, None, "否", "长期保留历史数据", None,
            ])
            ws_cat.append(["列表", "所有字段"])
            buf = io.BytesIO()
            wb.save(buf)

            st_imp, _ = _post_multipart(
                app,
                "/api/modules/cbhb/import-history",
                fields={"connection_id": "conn_demo_sqlite", "schema_name": "main", "merge_mode": "overwrite"},
                file_field="file",
                filename="legacy_a1_perm.xlsx",
                file_bytes=buf.getvalue(),
            )
            self.assertEqual(st_imp, 200)

            ws1 = client.get("/api/modules/cbhb/schema-workspace?connection_id=conn_demo_sqlite&schema_name=main").json()
            row_t = next(r for r in ws1["tables"] if r["table_name"] == tname)
            self.assertFalse(row_t["is_gov_complete"])
            self.assertTrue(row_t["governance_issues"])

            pre = client.post(
                "/api/modules/cbhb/export-preflight",
                json={"connection_id": "conn_demo_sqlite", "schema_name": "main", "export_scope": "SELECTED", "selected_tables": [tname]},
            ).json()
            self.assertGreaterEqual(pre["stats"]["storage_retention_conflict_count"], 1)
            self.assertTrue(any("非A5不可设永久" in it["issues"] for it in pre["issue_tables"]))

            # 不涉及 storage/retention 的常规属性仍可保存（不锁死），随后切回 A5 恢复完整
            r_other = client.post(
                "/api/modules/cbhb/tables-bulk-save",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "schema_name": "main",
                    "items": [{"table_name": tname, "updates": {"model_designer": "赵六"}}],
                },
            )
            self.assertEqual(r_other.status_code, 200)

            # 4) AI 推断校验两条路径：
            #    (a) A1 + 永久 + 长期保留历史数据 -> 自动改写 storage_mode='A5'
            res_a = _validate_and_diff_item(
                {
                    "table_name": tname,
                    "storage_mode": "A1",
                    "retention_period": "永久",
                    "retention_policy": "长期保留历史数据",
                },
                {"table_name": tname, "columns": []},
                ov["vocab"],
                {"governance"},
            )
            self.assertEqual(res_a["suggested"]["storage_mode"], "A5")
            #    (b) A1 + 永久 + 近 30 天 -> 自动改写 retention_period='30天'
            res_b = _validate_and_diff_item(
                {
                    "table_name": tname,
                    "storage_mode": "A1",
                    "retention_period": "永久",
                    "retention_policy": "近 30 天",
                },
                {"table_name": tname, "columns": []},
                ov["vocab"],
                {"governance"},
            )
            self.assertEqual(res_b["suggested"]["storage_mode"], "A1")
            self.assertEqual(res_b["suggested"]["retention_period"], "30天")


if __name__ == "__main__":
    unittest.main()
