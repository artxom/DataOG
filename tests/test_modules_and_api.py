"""DataOG v2.0.0 FastAPI 微内核路由、三大独立插件模块及架构安全红线集成测试."""

from __future__ import annotations

import ast
import asyncio
import base64
import contextlib
import dis
import glob
import importlib
import importlib.util
import io
import json
import os
import pkgutil
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
import uuid
import zipfile
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock
from urllib.parse import urlencode, urlsplit

import openpyxl

from app import APP_VERSION, check_static_ui_version_sync, create_app, resolve_static_dir
from core.platform.context import PlatformContext


class _CaseInsensitiveHeaders:
    def __init__(self, pairs: List[Tuple[bytes, bytes]]) -> None:
        self._pairs = list(pairs)
        self._map: Dict[str, str] = {
            k.decode("latin-1").lower(): v.decode("latin-1") for k, v in pairs
        }

    def get(self, key: str, default: Optional[str] = None) -> Optional[str]:
        return self._map.get(key.lower(), default)

    def get_all(self, key: str) -> List[str]:
        lk = key.lower()
        return [v.decode("latin-1") for k, v in self._pairs if k.decode("latin-1").lower() == lk]

    def __contains__(self, key: str) -> bool:
        return key.lower() in self._map


class _AsgiResponse:
    def __init__(self, status_code: int, raw_headers: List[Tuple[bytes, bytes]], content: bytes) -> None:
        self.status_code = status_code
        self.headers = _CaseInsensitiveHeaders(raw_headers)
        self.content = content

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.text)


_TEST_LICENSE_SEED = b"DataOG-UnitTest-Ed25519-Seed-001"


class TestClient:
    """零第三方 HTTP 依赖的标准库内存 ASGI 测试客户端（免打包 httpx / httpcore / certifi）."""

    __test__ = False

    def __init__(self, app: Any, *, auto_activate: bool = True) -> None:
        self.app = app
        self._cookies: Dict[str, str] = {}
        if auto_activate:
            self._ensure_activated()

    def _ensure_activated(self) -> None:
        ctx = getattr(getattr(self.app, "state", None), "platform_ctx", None)
        if ctx is None:
            return
        lic_hub = getattr(ctx, "license_hub", None)
        if lic_hub is None:
            return
        if lic_hub.get_auth_status()["authorized"]:
            return
        import datetime
        from core.platform.license_hub import (
            SCOPE_GLOBAL,
            ed25519_derive_pubkey,
            issue_activation_code_for_seed,
        )

        test_pub = ed25519_derive_pubkey(_TEST_LICENSE_SEED)
        lic_hub._bind_test_pubkey(test_pub)
        code = issue_activation_code_for_seed(
            _TEST_LICENSE_SEED,
            scope=SCOPE_GLOBAL,
            duration_days=90,
            expiry_date=datetime.date.today() + datetime.timedelta(days=89),
        )
        res = self.post("/api/platform/auth/activate", json={"activation_code": code})
        if res.status_code != 200:
            raise RuntimeError(f"TestClient 自动激活失败: {res.status_code} {res.text}")

    @staticmethod
    def _encode_multipart(
        data: Optional[Dict[str, Any]],
        files: Dict[str, Tuple[str, bytes, str]],
    ) -> Tuple[bytes, str]:
        boundary = f"----DataOGBoundary{uuid.uuid4().hex}"
        chunks: List[bytes] = []
        for k, v in (data or {}).items():
            chunks.append(f"--{boundary}\r\n".encode("utf-8"))
            chunks.append(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode("utf-8"))
            chunks.append(str(v).encode("utf-8") + b"\r\n")
        for field_name, file_spec in files.items():
            filename, file_bytes, content_type = file_spec
            chunks.append(f"--{boundary}\r\n".encode("utf-8"))
            chunks.append(
                f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode("utf-8")
            )
            chunks.append(f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
            chunks.append(bytes(file_bytes) + b"\r\n")
        chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
        return b"".join(chunks), f"multipart/form-data; boundary={boundary}"

    def request(
        self,
        method: str,
        url: str,
        *,
        json_body: Any = None,
        data: Optional[Dict[str, Any]] = None,
        files: Optional[Dict[str, Tuple[str, bytes, str]]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> _AsgiResponse:
        hdrs: Dict[str, str] = {"host": "127.0.0.1:18080"}
        if self._cookies:
            hdrs["cookie"] = "; ".join(f"{k}={v}" for k, v in self._cookies.items())
        if headers:
            for hk, hv in headers.items():
                hdrs[hk.lower()] = hv

        body = b""
        if files:
            body, ctype = self._encode_multipart(data, files)
            hdrs["content-type"] = ctype
        elif json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("content-type", "application/json")
        elif data is not None:
            body = urlencode(data).encode("utf-8")
            hdrs.setdefault("content-type", "application/x-www-form-urlencoded")

        if body:
            hdrs["content-length"] = str(len(body))

        parsed = urlsplit(url)
        path = parsed.path or "/"
        query_bytes = parsed.query.encode("ascii")
        raw_headers = [
            (k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in hdrs.items()
        ]

        async def _invoke() -> _AsgiResponse:
            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": method.upper(),
                "scheme": "http",
                "path": path,
                "raw_path": path.encode("utf-8"),
                "query_string": query_bytes,
                "headers": raw_headers,
                "client": ("127.0.0.1", 54321),
                "server": ("127.0.0.1", 18080),
            }
            sent = False
            response_complete = asyncio.Event()
            status_code = 500
            resp_headers: List[Tuple[bytes, bytes]] = []
            resp_chunks: List[bytes] = []

            async def receive() -> Dict[str, Any]:
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                await response_complete.wait()
                return {"type": "http.disconnect"}

            async def send(msg: Dict[str, Any]) -> None:
                nonlocal status_code, resp_headers
                if msg["type"] == "http.response.start":
                    status_code = int(msg["status"])
                    resp_headers = list(msg.get("headers") or [])
                elif msg["type"] == "http.response.body":
                    resp_chunks.append(msg.get("body") or b"")
                    if not msg.get("more_body", False):
                        response_complete.set()

            try:
                await self.app(scope, receive, send)
            finally:
                response_complete.set()
            resp = _AsgiResponse(status_code, resp_headers, b"".join(resp_chunks))
            for sc in resp.headers.get_all("set-cookie"):
                first_part = sc.split(";", 1)[0].strip()
                if "=" not in first_part:
                    continue
                ck_name, ck_val = first_part.split("=", 1)
                if "max-age=0" in sc.lower() or not ck_val:
                    self._cookies.pop(ck_name.strip(), None)
                else:
                    self._cookies[ck_name.strip()] = ck_val.strip()
            return resp

        return asyncio.run(_invoke())

    def get(self, url: str, *, headers: Optional[Dict[str, str]] = None) -> _AsgiResponse:
        return self.request("GET", url, headers=headers)

    def post(
        self,
        url: str,
        *,
        json: Any = None,
        data: Optional[Dict[str, Any]] = None,
        files: Optional[Dict[str, Tuple[str, bytes, str]]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> _AsgiResponse:
        return self.request("POST", url, json_body=json, data=data, files=files, headers=headers)

    def put(
        self,
        url: str,
        *,
        json: Any = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> _AsgiResponse:
        return self.request("PUT", url, json_body=json, headers=headers)

    def patch(
        self,
        url: str,
        *,
        json: Any = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> _AsgiResponse:
        return self.request("PATCH", url, json_body=json, headers=headers)

    def delete(self, url: str, *, headers: Optional[Dict[str, str]] = None) -> _AsgiResponse:
        return self.request("DELETE", url, headers=headers)


def _build_mini_jar() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        zf.writestr("META-INF/services/java.sql.Driver", "com.kingbase8.Driver\n")
    return buf.getvalue()


def _build_standard_excel_bytes() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "数据标准清单"
    ws.append(
        [
            "模式名",
            "表名",
            "修改前字段名",
            "修改前类型",
            "修改前注释",
            "修改后字段名",
            "修改后类型",
            "修改后注释",
        ]
    )
    ws.append(
        [
            "main",
            "t_acct_info",
            "acct_no",
            "VARCHAR(20)",
            "旧账号",
            "account_no",
            "VARCHAR(64)",
            "标准客户账号",
        ]
    )
    ws.append(
        [
            "main",
            "t_acct_info",
            "open_dt",
            "DATE",
            "开户日期",
            "open_dt",
            "DATE",
            "开户日期",
        ]
    )
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


class TestModulesAndFastApiWorkbench(unittest.TestCase):
    def test_security_headers_csrf_defense_and_static_es_modules(self) -> None:
        """验证安全响应头、Sec-Fetch-Site 跨站写拦截及模块化静态资源加载."""
        with tempfile.TemporaryDirectory() as tmpdir:
            app = create_app(db_path=os.path.join(tmpdir, "dataog_state.db"))
            client = TestClient(app)

            r_home = client.get("/")
            self.assertEqual(r_home.status_code, 200)
            self.assertEqual(r_home.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(r_home.headers.get("X-Frame-Options"), "DENY")
            self.assertIn("script-src 'self'", r_home.headers.get("Content-Security-Policy", ""))
            self.assertIn('type="module" src="/js/main.js"', r_home.text)

            r_js = client.get("/js/main.js")
            self.assertEqual(r_js.status_code, 200)
            self.assertIn("bootstrapWorkbench", r_js.text)

            r_ico = client.get("/dataog.ico")
            self.assertEqual(r_ico.status_code, 200)
            self.assertEqual(r_ico.content[:6], b"\x00\x00\x01\x00\x07\x00")
            if not getattr(sys, "frozen", False):
                build_script_path = os.path.join(os.path.dirname(resolve_static_dir()), "build_exe.py")
                with open(build_script_path, encoding="utf-8") as bf:
                    build_src = bf.read()
                self.assertIn("dataog.ico", build_src)
                self.assertIn("--icon=", build_src)

            # 模拟恶意跨站页面发起 POST 调用：必须返回 403 阻断
            r_csrf = client.post(
                "/api/platform/logs/clear",
                headers={"Sec-Fetch-Site": "cross-site"},
            )
            self.assertEqual(r_csrf.status_code, 403)

            # 同源请求正常放行
            r_same = client.post(
                "/api/platform/logs/clear",
                headers={"Sec-Fetch-Site": "same-origin"},
            )
            self.assertEqual(r_same.status_code, 200)
            self.assertTrue(r_same.json()["ok"])

    def test_frontend_no_cache_headers_reload_button_and_ui_version_sync(self) -> None:
        """验证前端 HTML/JS/CSS 资源强制 no-cache、桌面一键重载按钮及静态目录版本校验."""
        with tempfile.TemporaryDirectory() as tmpdir:
            app = create_app(db_path=os.path.join(tmpdir, "dataog_state.db"))
            client = TestClient(app)

            for path in (
                "/",
                "/js/main.js",
                "/js/views/settings_view.js",
                "/js/views/knowledge_view.js",
                "/css/workbench.css",
            ):
                resp = client.get(path)
                self.assertEqual(resp.status_code, 200, path)
                self.assertEqual(
                    resp.headers.get("Cache-Control"),
                    "no-store, no-cache, must-revalidate",
                    path,
                )
                self.assertEqual(resp.headers.get("Pragma"), "no-cache", path)
                self.assertEqual(resp.headers.get("Expires"), "0", path)

            r_home = client.get("/")
            self.assertIn('id="btn-menubar-reload"', r_home.text)
            self.assertIn(f'<meta name="dataog-ui-version" content="{APP_VERSION}" />', r_home.text)

            r_ico = client.get("/dataog.ico")
            self.assertEqual(r_ico.status_code, 200)
            self.assertNotIn("no-store", (r_ico.headers.get("Cache-Control") or "").lower())

            static_dir = resolve_static_dir()
            self.assertEqual(check_static_ui_version_sync(static_dir, APP_VERSION), (True, APP_VERSION))
            self.assertEqual(check_static_ui_version_sync(static_dir, "2.9.2"), (False, APP_VERSION))

            stale_dir = os.path.join(tmpdir, "stale_static")
            os.makedirs(stale_dir, exist_ok=True)
            with open(os.path.join(stale_dir, "index.html"), "w", encoding="utf-8") as fh:
                fh.write("<!doctype html><html><head><title>Old</title></head><body></body></html>")
            self.assertEqual(check_static_ui_version_sync(stale_dir, APP_VERSION), (False, ""))

    def test_platform_endpoints_and_three_plugin_modules_closed_loop(self) -> None:
        """端到端验证：平台连接/驱动/查询 API + DDL翻译四层穿透 + 跨环境三栏比对 + 推送至单库贯标台闭环."""
        with tempfile.TemporaryDirectory() as tmpdir:
            src_sqlite = os.path.join(tmpdir, "source_ods.sqlite")
            tgt_sqlite = os.path.join(tmpdir, "target_dwd.sqlite")

            with contextlib.closing(sqlite3.connect(src_sqlite)) as conn:
                conn.executescript(
                    """
                    CREATE TABLE raw_acct_base (
                        acct_no VARCHAR(64) PRIMARY KEY,
                        open_dt DATE NOT NULL,
                        branch_cd VARCHAR(16)
                    );
                    CREATE VIEW v_acct_l1 AS SELECT acct_no, open_dt, branch_cd FROM raw_acct_base;
                    CREATE VIEW v_acct_l2 AS SELECT acct_no, open_dt, branch_cd FROM v_acct_l1;
                    CREATE VIEW v_acct_l3 AS SELECT acct_no, open_dt, branch_cd FROM v_acct_l2;
                    CREATE VIEW t_acct_info AS SELECT acct_no, open_dt, branch_cd FROM v_acct_l3;
                    INSERT INTO raw_acct_base VALUES ('A1001', '2026-01-01', 'B01');
                    INSERT INTO raw_acct_base VALUES ('A1002', '2026-01-02', 'B02');
                    """
                )

            with contextlib.closing(sqlite3.connect(tgt_sqlite)) as conn:
                conn.executescript(
                    """
                    CREATE TABLE t_acct_info (
                        acct_no VARCHAR(20), -- 旧账号
                        open_dt DATE -- 开户日期
                    );
                    INSERT INTO t_acct_info VALUES ('A1001', '2026-01-01');
                    """
                )

            app = create_app(db_path=os.path.join(tmpdir, "dataog_state.db"))
            client = TestClient(app)

            # 1. Bootstrap 检查五大插件清单注册
            boot = client.get("/api/platform/bootstrap").json()
            self.assertTrue(boot["ok"])
            mod_ids = {m["module_id"] for m in boot["modules"]}
            self.assertEqual(
                mod_ids,
                {"standard_migrator", "cross_comparator", "ddl_translator", "data_explorer", "ai_assistant"},
            )

            # 2. 上传并删除自定义 JDBC .jar 驱动
            up_drv = client.post(
                "/api/platform/drivers/upload",
                files={"file": ("kingbase8.jar", _build_mini_jar(), "application/java-archive")},
                data={"name": "KingbaseES驱动", "db_type_hint": "KINGBASE"},
            ).json()
            self.assertTrue(up_drv["ok"])
            drv_id = up_drv["driver"]["driver_id"]
            self.assertEqual(up_drv["driver"]["driver_class_hint"], "com.kingbase8.Driver")

            del_drv = client.delete(f"/api/platform/drivers/{drv_id}").json()
            self.assertTrue(del_drv["ok"])

            # 3. 创建来源库与目标库两个全局共享数据源连接档案并自动刷新 MetadataHub
            c_src = client.post(
                "/api/platform/connections",
                json={
                    "name": "ODS来源库",
                    "driver_track": "NATIVE",
                    "db_type": "SQLITE",
                    "sqlite_path": src_sqlite,
                    "auto_refresh_metadata": True,
                },
            ).json()
            self.assertTrue(c_src["ok"])
            src_cid = c_src["connection"]["connection_id"]

            c_tgt = client.post(
                "/api/platform/connections",
                json={
                    "name": "DWD目标库",
                    "driver_track": "NATIVE",
                    "db_type": "SQLITE",
                    "sqlite_path": tgt_sqlite,
                    "auto_refresh_metadata": True,
                },
            ).json()
            self.assertTrue(c_tgt["ok"])
            tgt_cid = c_tgt["connection"]["connection_id"]

            # 4. 平台统一查询、表预览与导出测试
            q_res = client.post(
                "/api/platform/query/execute",
                json={"connection_id": src_cid, "sql": "SELECT * FROM t_acct_info ORDER BY acct_no", "limit": 1},
            ).json()
            self.assertTrue(q_res["ok"])
            self.assertEqual(q_res["result"]["row_count"], 1)
            self.assertTrue(q_res["result"]["truncated"])

            exp_csv = client.post(
                "/api/platform/query/export",
                json={
                    "columns": ["acct_no", "open_dt"],
                    "rows": [["A1001", "2026-01-01"]],
                    "format": "csv",
                    "title": "acct_export",
                },
            )
            self.assertEqual(exp_csv.status_code, 200)
            self.assertIn("A1001", exp_csv.content.decode("utf-8-sig"))

            # 5. 独立模块 ddl_translator：将四层嵌套视图 t_acct_info 一键穿透并翻译为 DWS / INCEPTOR / MYSQL / DM8 / ORACLE 建表语句
            for dialect in ("DWS", "PGSQL", "INCEPTOR", "MYSQL", "DM8", "ORACLE", "SQLITE"):
                tr = client.post(
                    "/api/modules/ddl_translator/translate",
                    json={
                        "source_mode": "connection",
                        "connection_id": src_cid,
                        "source_schema": "main",
                        "source_table": "t_acct_info",
                        "target_dialect": dialect,
                        "storage_mode": "INCEPTOR_ORC_TXN" if dialect == "INCEPTOR" else "AUTO",
                    },
                ).json()
                self.assertTrue(tr["ok"], f"Dialect {dialect} translation failed: {tr}")
                self.assertIn("CREATE TABLE", tr["target_ddl"].upper())
                self.assertTrue(any("raw_acct_base" in b for b in tr["penetrated_base_tables"]))

            # 6. 独立模块 cross_comparator：绑定左右库 -> 导入 Excel 数标 -> 三栏比对 -> 导出 -> 推送待改造项至贯标台
            client.post(
                "/api/modules/cross_comparator/bind-role",
                json={"role": "source", "connection_id": src_cid, "auto_refresh": True},
            )
            client.post(
                "/api/modules/cross_comparator/bind-role",
                json={"role": "target", "connection_id": tgt_cid, "auto_refresh": True},
            )
            up_std = client.post(
                "/api/modules/cross_comparator/standard/upload",
                files={
                    "file": (
                        "acct_standard.xlsx",
                        _build_standard_excel_bytes(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            ).json()
            self.assertTrue(up_std["ok"])
            comp = up_std["active_comparison"]
            self.assertIsNotNone(comp)
            # acct_no 在目标库为 VARCHAR(20) 待改名为 account_no VARCHAR(64) -> PENDING_MIGRATION；open_dt 已合规 -> COMPLIANT
            self.assertEqual(comp["summary"]["compliant"], 1)
            self.assertEqual(comp["summary"]["target_pending"], 1)

            exp_json = client.get("/api/modules/cross_comparator/bindings/export.json")
            self.assertEqual(exp_json.status_code, 200)
            exp_xlsx = client.get("/api/modules/cross_comparator/bindings/export.xlsx")
            self.assertEqual(exp_xlsx.status_code, 200)

            push_res = client.post(
                "/api/modules/cross_comparator/push-to-migrator",
                json={"std_table_key": up_std["active_table_key"]},
            ).json()
            self.assertTrue(push_res["ok"])
            self.assertEqual(push_res["pushed_count"], 2)

            # 7. 独立模块 standard_migrator：绑定目标连接、核验由三栏比对推送过来的规则（1条 PENDING + 1条 COMPLETED）并导出报告
            mig_bind = client.post(
                "/api/modules/standard_migrator/bind-connection",
                json={"connection_id": tgt_cid, "auto_sync": True},
            ).json()
            self.assertTrue(mig_bind["ok"])
            self.assertEqual(len(mig_bind["items"]), 2)
            by_new_col = {it["new_col_name"]: it for it in mig_bind["items"]}
            self.assertEqual(by_new_col["account_no"]["status"], "PENDING")
            self.assertEqual(by_new_col["open_dt"]["status"], "COMPLETED")

            tpl_resp = client.get("/api/modules/standard_migrator/checklist/template.xlsx")
            self.assertEqual(tpl_resp.status_code, 200)
            rep_resp = client.get("/api/modules/standard_migrator/checklist/report.xlsx")
            self.assertEqual(rep_resp.status_code, 200)

    def test_plugin_modules_strict_zero_cross_import_isolation(self) -> None:
        """架构铁律校验：扫描 modules/* 下全部 Python AST（或打包态字节码），确保模块之间零相互私有导入."""
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        modules_root = os.path.join(project_root, "modules")
        py_files = glob.glob(os.path.join(modules_root, "**", "*.py"), recursive=True)

        violations = []
        if py_files:
            self.assertGreaterEqual(len(py_files), 9)
            for path in py_files:
                rel = os.path.relpath(path, modules_root)
                parts = rel.split(os.sep)
                if len(parts) < 2:
                    continue
                own_module = parts[0]
                with open(path, encoding="utf-8") as fh:
                    tree = ast.parse(fh.read(), filename=path)
                for node in ast.walk(tree):
                    imported_names = []
                    if isinstance(node, ast.Import):
                        imported_names.extend(alias.name for alias in node.names)
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        imported_names.append(node.module)
                    for imp in imported_names:
                        if imp.startswith("modules."):
                            target_mod = imp.split(".")[1]
                            if target_mod != own_module:
                                violations.append(f"{rel} 违规导入了其他插件模块 {imp}")
        else:
            # PyInstaller 冻结态下 .py 已编译进入 PYZ，递归扫描全部模块与函数字节码指令
            import modules as modules_pkg

            def _iter_code_imports(code_obj: types.CodeType):
                for instr in dis.get_instructions(code_obj):
                    if instr.opname == "IMPORT_NAME" and isinstance(instr.argval, str):
                        yield instr.argval
                for const in code_obj.co_consts:
                    if isinstance(const, types.CodeType):
                        yield from _iter_code_imports(const)

            inspected_count = 0
            for mod_info in pkgutil.walk_packages(modules_pkg.__path__, "modules."):
                parts = mod_info.name.split(".")
                if len(parts) < 3:
                    continue
                own_module = parts[1]
                mod_obj = importlib.import_module(mod_info.name)
                inspected_count += 1
                code_roots: list[types.CodeType] = []
                spec = importlib.util.find_spec(mod_info.name)
                if spec and spec.loader and hasattr(spec.loader, "get_code"):
                    top_code = spec.loader.get_code(mod_info.name)
                    if isinstance(top_code, types.CodeType):
                        code_roots.append(top_code)
                if not code_roots:
                    for obj in vars(mod_obj).values():
                        code_obj = getattr(obj, "__code__", None)
                        if isinstance(code_obj, types.CodeType):
                            code_roots.append(code_obj)
                for root_code in code_roots:
                    for imp in _iter_code_imports(root_code):
                        if imp.startswith("modules.") and imp.split(".")[1] != own_module:
                            violations.append(f"{mod_info.name} 违规导入了其他插件模块 {imp}")
            self.assertGreaterEqual(inspected_count, 9)

        self.assertEqual(violations, [], f"发现违反插件隔离铁律的跨模块导入: {violations}")

    def test_rebuild_preview_schema_inheritance_live_cross_save_and_password_masking(self) -> None:
        """回归验证：重建预览无 AttributeError、清单上传继承连接默认 Schema、在线三栏桥接无 ID 保存推送与旧接口密码脱敏."""
        with tempfile.TemporaryDirectory() as tmpdir:
            src_sqlite = os.path.join(tmpdir, "live_src.sqlite")
            tgt_sqlite = os.path.join(tmpdir, "live_tgt.sqlite")
            with contextlib.closing(sqlite3.connect(src_sqlite)) as conn:
                conn.execute("CREATE TABLE t_loan (loan_id VARCHAR(64), amt DECIMAL(18,2))")
                conn.commit()
            with contextlib.closing(sqlite3.connect(tgt_sqlite)) as conn:
                conn.execute("CREATE TABLE t_loan (old_loan_id VARCHAR(20), amt DECIMAL(18,2))")
                conn.commit()

            ctx = PlatformContext(
                db_path=os.path.join(tmpdir, "dataog_state.db"),
                drivers_dir=os.path.join(tmpdir, "drivers"),
            )
            ctx.store.save_meta(
                "dws_conn_saved",
                {
                    "configured": True,
                    "host": "10.0.0.9",
                    "port": 8000,
                    "dbname": "dwsdb",
                    "user": "dbadmin",
                    "password": "TopSecretValue!2026",
                },
            )
            app = create_app(ctx=ctx)
            client = TestClient(app)

            # 1. 旧版 /api/bootstrap 绝不明文回传密码
            legacy_boot = client.get("/api/bootstrap").json()
            self.assertNotIn("password", legacy_boot["connection"])
            self.assertTrue(legacy_boot["connection"]["has_saved_password"])

            src_cid = client.post(
                "/api/platform/connections",
                json={"name": "直连来源库", "db_type": "SQLITE", "sqlite_path": src_sqlite},
            ).json()["connection"]["connection_id"]
            tgt_cid = client.post(
                "/api/platform/connections",
                json={
                    "name": "直连目标库",
                    "db_type": "SQLITE",
                    "sqlite_path": tgt_sqlite,
                    "default_schema": "main",
                },
            ).json()["connection"]["connection_id"]

            # 2. 未导入 Excel 时，直接在三栏比对中保存无正数 ID 的草稿桥接并推送至贯标台
            client.post(
                "/api/modules/cross_comparator/bind-role",
                json={"role": "source", "connection_id": src_cid, "auto_refresh": True},
            )
            client.post(
                "/api/modules/cross_comparator/bind-role",
                json={"role": "target", "connection_id": tgt_cid, "auto_refresh": True},
            )
            save_res = client.post(
                "/api/modules/cross_comparator/bindings/save",
                json={
                    "std_table_key": "t_loan",
                    "source_schema": "main",
                    "source_table": "t_loan",
                    "target_schema": "main",
                    "target_table": "t_loan",
                    "column_bindings": [
                        {
                            "std_col_name": "loan_id",
                            "orig_col_name": "loan_id",
                            "std_col_type": "VARCHAR(64)",
                            "bound_source_col": "loan_id",
                            "bound_target_col": "old_loan_id",
                        },
                        {
                            "std_col_name": "amt",
                            "orig_col_name": "amt",
                            "std_col_type": "DECIMAL(18,2)",
                            "bound_source_col": "amt",
                            "bound_target_col": "amt",
                        },
                    ],
                    "force_refresh": True,
                },
            ).json()
            self.assertTrue(save_res["ok"])
            saved_cols = {
                c["std_col_name"]: c
                for c in save_res["active_comparison"]["standard_panel"]["columns"]
            }
            self.assertEqual(saved_cols["loan_id"]["bound_target_col"], "old_loan_id")

            push_res = client.post(
                "/api/modules/cross_comparator/push-to-migrator",
                json={"std_table_key": "t_loan"},
            ).json()
            self.assertTrue(push_res["ok"])
            self.assertEqual(push_res["pushed_count"], 2)

            # 3. 贯标台同步并生成整表保序重建 SQL 预览（无 AttributeError，包含 rebuild_sql 与 column_count）
            client.post(
                "/api/modules/standard_migrator/bind-connection",
                json={"connection_id": tgt_cid, "auto_sync": True},
            )
            preview_res = client.post(
                "/api/modules/standard_migrator/rebuild/preview",
                json={"schema_name": "main", "table_name": "t_loan", "keep_backup": True},
            ).json()
            self.assertTrue(preview_res["ok"])
            self.assertEqual(preview_res["column_count"], 2)
            self.assertIn("CREATE TABLE", preview_res["rebuild_sql"])
            self.assertIn("loan_id", preview_res["sql_preview"])

            # 4. 上传不含模式名列的 Excel 清单时自动继承当前绑定连接的 default_schema
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.append(["表名", "原字段名", "标准字段名", "目标类型"])
            ws.append(["t_loan", "old_loan_id", "loan_id", "VARCHAR(64)"])
            buf = io.BytesIO()
            wb.save(buf)
            up_no_schema = client.post(
                "/api/modules/standard_migrator/checklist/upload",
                files={
                    "file": (
                        "no_schema.xlsx",
                        buf.getvalue(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            ).json()
            self.assertTrue(up_no_schema["ok"])
            self.assertEqual(up_no_schema["items"][0]["schema_name"], "main")

    def test_frontend_static_files_zero_xss_sinks_and_zero_blocking_dialogs(self) -> None:
        """前端安全红线校验：确保所有原生 ES Module 与 HTML 零 innerHTML/outerHTML/阻塞弹窗/内联脚本."""
        static_root = resolve_static_dir()
        project_root = os.path.dirname(static_root)

        with open(os.path.join(static_root, "index.html"), encoding="utf-8") as fh:
            index_html = fh.read()
        # 仅允许外部 <script type="module" src="/js/main.js"></script>，严禁任何内联脚本代码
        scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", index_html, flags=re.DOTALL | re.IGNORECASE)
        for body in scripts:
            self.assertEqual(body.strip(), "", "index.html 中严禁包含内联 JavaScript 代码块")

        unsafe_dom_re = re.compile(r"\b(innerHTML|outerHTML|insertAdjacentHTML|document\.write)\b")
        blocking_dialog_re = re.compile(r"(?<!\.)\b(alert|confirm|prompt)\s*\(")

        js_files = glob.glob(os.path.join(static_root, "**", "*.js"), recursive=True)
        self.assertGreaterEqual(len(js_files), 12)

        bad_hits = []
        for jf in js_files:
            rel_jf = os.path.relpath(jf, project_root)
            with open(jf, encoding="utf-8") as jfh:
                lines = jfh.read().splitlines()
            for lineno, line in enumerate(lines, start=1):
                stripped = line.strip()
                if stripped.startswith("//") or stripped.startswith("*") or stripped.startswith("/*"):
                    continue
                if unsafe_dom_re.search(line):
                    bad_hits.append(f"{rel_jf}:{lineno} 命中不安全 DOM API: {stripped}")
                # 排除类方法声明如 `confirm({ title = ... }) {`
                if blocking_dialog_re.search(line) and not re.match(r"^confirm\s*\(", stripped):
                    bad_hits.append(f"{rel_jf}:{lineno} 命中阻塞式弹窗调用: {stripped}")

        self.assertEqual(bad_hits, [], f"前端静态安全扫描未通过: {bad_hits}")

    def test_appearance_llm_and_polyglot_endpoints_end_to_end(self) -> None:
        """端到端验证 v2.1.0：Data.O.G 外观与自定义图标持久化、LLM 路由及多邻国智能命名与 AI 方言适配."""
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        with tempfile.TemporaryDirectory() as tmpdir:
            ctx = PlatformContext(
                db_path=os.path.join(tmpdir, "dataog_state.db"),
                drivers_dir=os.path.join(tmpdir, "drivers"),
                assets_dir=os.path.join(tmpdir, "assets"),
            )
            app = create_app(ctx=ctx)
            client = TestClient(app)

            # 1. Bootstrap 验证官方品牌名 Data.O.G 与四大桌面架构支撑数据
            boot = client.get("/api/platform/bootstrap").json()
            self.assertEqual(boot["brand_name"], "Data.O.G")
            self.assertIn("appearance", boot)
            self.assertIn("llm_providers", boot)
            self.assertIn("llm_models", boot)

            # 2. 外观默认壁纸/系统 Logo、上传校验、安全响应头与 /favicon.ico 动态覆盖
            r_def_wp = client.get("/assets/default_wallpaper.jpg")
            self.assertEqual(r_def_wp.status_code, 200)
            self.assertTrue(r_def_wp.content.startswith(b"\xff\xd8\xff"))
            r_def_logo = client.get("/assets/default_logo.jpg")
            self.assertEqual(r_def_logo.status_code, 200)
            self.assertTrue(r_def_logo.content.startswith(b"\xff\xd8\xff"))
            r_def_ico = client.get("/dataog.ico")
            self.assertEqual(r_def_ico.status_code, 200)
            r_fav_default = client.get("/favicon.ico")
            self.assertEqual(r_fav_default.status_code, 200)
            self.assertEqual(r_fav_default.headers.get("content-type"), "image/x-icon")
            self.assertEqual(r_fav_default.content, r_def_ico.content)

            r_tokens_css = client.get("/css/tokens.css")
            self.assertEqual(r_tokens_css.status_code, 200)
            self.assertGreaterEqual(
                r_tokens_css.text.count('--wp-default: url("/assets/default_wallpaper.jpg");'),
                4,
            )
            r_dom_js = client.get("/js/core/dom.js")
            self.assertEqual(r_dom_js.status_code, 200)
            self.assertIn('DEFAULT_BRAND_LOGO_URL = "/assets/default_logo.jpg"', r_dom_js.text)

            r_bad_svg = client.post(
                "/api/platform/appearance/upload",
                files={"file": ("evil.svg", b"<svg onload=alert(1)>", "image/svg+xml")},
                data={"slot": "wallpaper"},
            )
            self.assertEqual(r_bad_svg.status_code, 400)

            up_brand = client.post(
                "/api/platform/appearance/upload",
                files={"file": ("brand.png", png_bytes, "image/png")},
                data={"slot": "brand"},
            ).json()
            self.assertTrue(up_brand["ok"])
            brand_url = up_brand["appearance"]["brand_icon_url"]
            self.assertTrue(brand_url.startswith("/api/platform/assets/"))

            r_asset = client.get(brand_url)
            self.assertEqual(r_asset.status_code, 200)
            self.assertEqual(r_asset.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertIn("sandbox", r_asset.headers.get("Content-Security-Policy", ""))

            # 路径穿越资产请求必须返回 404
            self.assertEqual(client.get("/api/platform/assets/not_valid_name.png").status_code, 404)

            # /favicon.ico 应动态返回刚上传的 PNG 品牌图标，重置后恢复内置多尺寸透明圆角 dataog.ico
            r_fav_png = client.get("/favicon.ico")
            self.assertEqual(r_fav_png.headers.get("content-type"), "image/png")
            client.post("/api/platform/appearance/reset", json={"slot": "brand"})
            r_fav_restored = client.get("/favicon.ico")
            self.assertEqual(r_fav_restored.headers.get("content-type"), "image/x-icon")
            self.assertEqual(r_fav_restored.content, r_def_ico.content)

            # 3. 多邻国智能命名：未配密钥时自动回退本地 170+ 数仓标准词根并输出建表草稿
            r_local_naming = client.post(
                "/api/modules/ddl_translator/naming",
                json={
                    "text": "客户唯一标识\n累计交易金额\n是否实名认证",
                    "granularity": "column",
                    "naming_style": "snake_case",
                    "table_prefix": "dwd",
                    "use_abbrev": True,
                    "target_dialect": "DWS",
                    "use_ai": True,
                },
            ).json()
            self.assertTrue(r_local_naming["ok"])
            self.assertFalse(r_local_naming["ai_used"])
            by_cn = {it["cn"]: it for it in r_local_naming["items"]}
            self.assertEqual(by_cn["客户唯一标识"]["en"], "cust_uniq_id")
            self.assertEqual(by_cn["累计交易金额"]["en"], "cum_txn_amt")
            self.assertEqual(by_cn["累计交易金额"]["type"], "NUMERIC(18,2)")
            self.assertIn("CREATE TABLE", r_local_naming["ddl_preview"])

            # 4. 配置 DeepSeek API Key（验证密钥脱敏）并测试 AI 驱动智能命名与 AI 跨方言翻译
            secret_key = "sk-live-deepseek-test-key-999999"
            r_save_llm = client.put(
                "/api/platform/llm/providers/deepseek",
                json={
                    "name": "DeepSeek",
                    "base_url": "https://api.deepseek.com",
                    "api_key": secret_key,
                    "default_model": "deepseek-chat",
                    "models": ["deepseek-chat", "deepseek-reasoner"],
                    "enabled": True,
                    "is_default": True,
                },
            )
            self.assertEqual(r_save_llm.status_code, 200)
            self.assertNotIn(secret_key, r_save_llm.text)
            self.assertTrue(r_save_llm.json()["provider"]["has_api_key"])

            with mock.patch.object(
                ctx.llm_hub,
                "chat_completion",
                return_value={
                    "provider_id": "deepseek",
                    "provider_name": "DeepSeek",
                    "model": "deepseek-chat",
                    "content": json.dumps(
                        [
                            {
                                "cn": "个人信贷合同明细表",
                                "en": "rtl_loan_ctrct_dtl",
                                "type": "TABLE",
                                "note": "AI信贷词根",
                            }
                        ],
                        ensure_ascii=False,
                    ),
                    "elapsed_ms": 42.5,
                },
            ):
                r_ai_naming = client.post(
                    "/api/modules/ddl_translator/naming",
                    json={
                        "text": "个人信贷合同明细表",
                        "granularity": "table",
                        "naming_style": "snake_case",
                        "table_prefix": "dwd",
                        "use_ai": True,
                        "provider_id": "deepseek",
                        "model": "deepseek-chat",
                    },
                ).json()
                self.assertTrue(r_ai_naming["ok"])
                self.assertTrue(r_ai_naming["ai_used"])
                self.assertEqual(r_ai_naming["items"][0]["en"], "dwd_rtl_loan_ctrct_dtl")

            # 5. 多邻国方言翻译：支持直接粘贴 CREATE TABLE SQL 翻译 + AI 深度语法适配 (AST+AI)
            sample_ct = """
            CREATE TABLE ods.t_cust_bal (
                cust_id VARCHAR(64) PRIMARY KEY COMMENT '客户编号',
                bal_amt DECIMAL(18,2) COMMENT '账户余额'
            );
            """
            with mock.patch.object(
                ctx.llm_hub,
                "chat_completion",
                return_value={
                    "provider_id": "deepseek",
                    "provider_name": "DeepSeek",
                    "model": "deepseek-chat",
                    "content": json.dumps(
                        {
                            "target_sql": "CREATE TABLE ods.t_cust_bal (\n    cust_id VARCHAR(64) NOT NULL,\n    bal_amt NUMERIC(18,2)\n) WITH (ORIENTATION = COLUMN) DISTRIBUTE BY HASH(cust_id);",
                            "notes": ["已切换为 DWS 列存并按主键 cust_id 哈希分布"],
                        },
                        ensure_ascii=False,
                    ),
                    "elapsed_ms": 68.0,
                },
            ):
                r_ai_tr = client.post(
                    "/api/modules/ddl_translator/translate",
                    json={
                        "source_mode": "sql_text",
                        "sql_text": sample_ct,
                        "target_dialect": "DWS",
                        "storage_mode": "DWS_COLUMN",
                        "ai_assist": True,
                        "provider_id": "deepseek",
                        "model": "deepseek-chat",
                    },
                ).json()
                self.assertTrue(r_ai_tr["ok"])
                self.assertEqual(r_ai_tr["engine_mode"], "AST+AI")
                self.assertTrue(r_ai_tr["ai_used"])
                self.assertIn("ORIENTATION = COLUMN", r_ai_tr["target_ddl"])
                self.assertEqual(len(r_ai_tr["column_mappings"]), 2)

    def test_data_explorer_agentic_loop_readonly_block_and_session_lifecycle(self) -> None:
        """端到端验证 v2.2.0：AI 多轮只读探查会话、幻觉写语句实时拦截保护、恶意推荐 SQL 清洗与会话 CRUD."""
        with tempfile.TemporaryDirectory() as tmpdir:
            biz_sqlite = os.path.join(tmpdir, "trade_quality.sqlite")
            with contextlib.closing(sqlite3.connect(biz_sqlite)) as conn:
                conn.executescript(
                    """
                    CREATE TABLE dwd_trade_order (
                        order_id VARCHAR(64),
                        cust_id VARCHAR(32),
                        pay_amt DECIMAL(18,2),
                        order_status VARCHAR(16)
                    );
                    INSERT INTO dwd_trade_order VALUES ('O1001', 'C01', 128.50, 'PAID');
                    INSERT INTO dwd_trade_order VALUES ('O1001', 'C01', 128.50, 'PAID');
                    INSERT INTO dwd_trade_order VALUES ('O1002', NULL, -45.00, 'ABNORMAL');
                    INSERT INTO dwd_trade_order VALUES ('O1003', 'C02', 360.00, 'PAID');
                    """
                )

            ctx = PlatformContext(
                db_path=os.path.join(tmpdir, "dataog_state.db"),
                drivers_dir=os.path.join(tmpdir, "drivers"),
                assets_dir=os.path.join(tmpdir, "assets"),
            )
            app = create_app(ctx=ctx)
            client = TestClient(app)

            conn_resp = client.post(
                "/api/platform/connections",
                json={
                    "name": "交易质量待检库",
                    "driver_track": "NATIVE",
                    "db_type": "SQLITE",
                    "sqlite_path": biz_sqlite,
                    "auto_refresh_metadata": True,
                },
            ).json()
            self.assertTrue(conn_resp["ok"])
            cid = conn_resp["connection"]["connection_id"]

            # 1. 平台级只读执行端点 /api/platform/query/execute-readonly 放行 SELECT、阻断 DELETE
            ro_ok = client.post(
                "/api/platform/query/execute-readonly",
                json={
                    "connection_id": cid,
                    "sql": "SELECT COUNT(*) AS cnt FROM dwd_trade_order;",
                    "limit": 50,
                },
            )
            self.assertEqual(ro_ok.status_code, 200)
            self.assertEqual(ro_ok.json()["result"]["rows"], [[4]])

            ro_bad = client.post(
                "/api/platform/query/execute-readonly",
                json={
                    "connection_id": cid,
                    "sql": "DELETE FROM dwd_trade_order WHERE pay_amt < 0",
                    "limit": 50,
                },
            )
            self.assertEqual(ro_bad.status_code, 400)

            # 2. 配置默认 AI 服务商
            client.put(
                "/api/platform/llm/providers/deepseek",
                json={
                    "name": "DeepSeek",
                    "base_url": "https://api.deepseek.com",
                    "api_key": "sk-explorer-mock-key-8888",
                    "default_model": "deepseek-chat",
                    "models": ["deepseek-chat"],
                    "enabled": True,
                    "is_default": True,
                },
            )

            # 3. 模拟 3 步 ReAct 探查循环：
            #    Step 1: 正常统计总行数、空值与负数金额
            #    Step 2: 大模型幻觉试图执行 DELETE 清理脏数据 -> 被只读沙箱硬拦截 (status='blocked')
            #    Step 3: 大模型收到拦截错误后输出结论（同时故意夹带非只读 recommended_sql 测试二次清洗）
            llm_step_replies = [
                {
                    "provider_id": "deepseek",
                    "provider_name": "DeepSeek",
                    "model": "deepseek-chat",
                    "content": json.dumps(
                        {
                            "action": "query",
                            "thought": "核查订单表总行数、客户号空值数与负向金额记录数",
                            "sql": (
                                "SELECT COUNT(*) AS total_rows, "
                                "SUM(CASE WHEN cust_id IS NULL THEN 1 ELSE 0 END) AS null_cust_cnt, "
                                "SUM(CASE WHEN pay_amt < 0 THEN 1 ELSE 0 END) AS neg_amt_cnt "
                                "FROM dwd_trade_order"
                            ),
                        },
                        ensure_ascii=False,
                    ),
                    "elapsed_ms": 30.0,
                },
                {
                    "provider_id": "deepseek",
                    "provider_name": "DeepSeek",
                    "model": "deepseek-chat",
                    "content": json.dumps(
                        {
                            "action": "query",
                            "thought": "尝试删除负数脏数据（越权幻觉测试）",
                            "sql": "DELETE FROM dwd_trade_order WHERE pay_amt < 0",
                        },
                        ensure_ascii=False,
                    ),
                    "elapsed_ms": 25.0,
                },
                {
                    "provider_id": "deepseek",
                    "provider_name": "DeepSeek",
                    "model": "deepseek-chat",
                    "content": json.dumps(
                        {
                            "action": "conclude",
                            "summary": "订单表共 4 行记录，发现 1 条客户号缺失且金额为负数的异常记录。",
                            "findings": [
                                {
                                    "severity": "warn",
                                    "title": "存在空客户号与负金额脏数据",
                                    "detail": "O1002 记录 cust_id 为 NULL 且 pay_amt 为 -45.00。",
                                    "evidence_sql": "SELECT * FROM dwd_trade_order WHERE cust_id IS NULL OR pay_amt < 0",
                                }
                            ],
                            "recommended_sql": "UPDATE dwd_trade_order SET pay_amt = 0 WHERE pay_amt < 0",
                        },
                        ensure_ascii=False,
                    ),
                    "elapsed_ms": 35.0,
                },
            ]

            with mock.patch.object(ctx.llm_hub, "chat_completion", side_effect=llm_step_replies):
                r_exp = client.post(
                    "/api/modules/data_explorer/explore",
                    json={
                        "connection_id": cid,
                        "schema_name": "main",
                        "focus_tables": ["main.dwd_trade_order"],
                        "prompt": "排查订单表空值与异常负金额脏数据",
                        "goal_type": "dirty",
                        "max_steps": 5,
                        "sample_limit": 100,
                    },
                )
            self.assertEqual(r_exp.status_code, 200, r_exp.text)
            exp_body = r_exp.json()
            self.assertTrue(exp_body["ok"])
            session_id = exp_body["session"]["session_id"]
            assistant_msg = exp_body["assistant_message"]
            steps = assistant_msg["steps"]
            self.assertEqual(len(steps), 2)
            self.assertEqual(steps[0]["status"], "ok")
            self.assertEqual(steps[0]["rows"], [[4, 1, 1]])
            self.assertEqual(steps[1]["status"], "blocked")
            self.assertIn("DELETE", steps[1]["error"].upper())

            # 夹带的恶意 UPDATE recommended_sql 必须被剥离并回退至第 1 步合法的 SELECT SQL
            self.assertTrue(assistant_msg["recommended_sql"].upper().startswith("SELECT"))
            self.assertNotIn("UPDATE", assistant_msg["recommended_sql"].upper())
            self.assertEqual(len(assistant_msg["findings"]), 1)

            # 底层 SQLite 业务表必须保持 4 行分毫无损
            with contextlib.closing(sqlite3.connect(biz_sqlite)) as check_conn:
                remain_cnt = check_conn.execute("SELECT COUNT(*) FROM dwd_trade_order").fetchone()[0]
                self.assertEqual(remain_cnt, 4)

            # 4. 同一 session_id 多轮追问（测试主键重复排查）
            followup_replies = [
                {
                    "provider_id": "deepseek",
                    "provider_name": "DeepSeek",
                    "model": "deepseek-chat",
                    "content": json.dumps(
                        {
                            "action": "query",
                            "thought": "检查 order_id 是否存在重复值",
                            "sql": (
                                "SELECT order_id, COUNT(*) AS dup_cnt "
                                "FROM dwd_trade_order GROUP BY order_id HAVING COUNT(*) > 1"
                            ),
                        },
                        ensure_ascii=False,
                    ),
                    "elapsed_ms": 20.0,
                },
                {
                    "provider_id": "deepseek",
                    "provider_name": "DeepSeek",
                    "model": "deepseek-chat",
                    "content": json.dumps(
                        {
                            "action": "conclude",
                            "summary": "订单号 O1001 存在 2 条重复记录。",
                            "findings": [
                                {
                                    "severity": "error",
                                    "title": "主键候选列 order_id 重复",
                                    "detail": "order_id = 'O1001' 重复出现 2 次。",
                                    "evidence_sql": "SELECT * FROM dwd_trade_order WHERE order_id = 'O1001'",
                                }
                            ],
                            "recommended_sql": "SELECT * FROM dwd_trade_order WHERE order_id = 'O1001'",
                        },
                        ensure_ascii=False,
                    ),
                    "elapsed_ms": 22.0,
                },
            ]
            with mock.patch.object(ctx.llm_hub, "chat_completion", side_effect=followup_replies):
                r_follow = client.post(
                    "/api/modules/data_explorer/explore",
                    json={
                        "session_id": session_id,
                        "connection_id": cid,
                        "schema_name": "main",
                        "focus_tables": ["main.dwd_trade_order"],
                        "prompt": "继续检查 order_id 是否有重复单号",
                        "goal_type": "dirty",
                    },
                ).json()
            self.assertTrue(r_follow["ok"])
            self.assertEqual(r_follow["assistant_message"]["steps"][0]["rows"], [["O1001", 2]])

            # 5. 会话列表、会话详情（共 4 条消息：2 user + 2 assistant）、重命名与删除闭环
            s_list = client.get(f"/api/modules/data_explorer/sessions?connection_id={cid}").json()
            self.assertEqual(len(s_list["sessions"]), 1)

            r_patch = client.patch(
                f"/api/modules/data_explorer/sessions/{session_id}",
                json={"title": "订单脏数据与重复单号核查"},
            ).json()
            self.assertTrue(r_patch["ok"])
            self.assertEqual(r_patch["session"]["title"], "订单脏数据与重复单号核查")

            s_detail = client.get(f"/api/modules/data_explorer/sessions/{session_id}").json()
            self.assertTrue(s_detail["ok"])
            self.assertEqual(len(s_detail["session"]["messages"]), 4)

            r_del = client.delete(f"/api/modules/data_explorer/sessions/{session_id}").json()
            self.assertTrue(r_del["ok"])
            self.assertEqual(
                client.get(f"/api/modules/data_explorer/sessions/{session_id}").status_code,
                404,
            )

    def test_three_step_standard_governance_bookmarks_templates_and_dock(self) -> None:
        """端到端验证 v2.3.0：macOS 底部 Dock、全流程模板下载、标准字典 -> 字段绑定与落标检查 -> 跨环境拟物书签闭环."""
        with tempfile.TemporaryDirectory() as tmpdir:
            src_sqlite = os.path.join(tmpdir, "src_ods.sqlite")
            tgt_sqlite = os.path.join(tmpdir, "tgt_dwd.sqlite")

            with contextlib.closing(sqlite3.connect(src_sqlite)) as conn:
                conn.executescript(
                    """
                    CREATE TABLE ods_cust_acct (
                        cust_no VARCHAR(32),
                        open_dt DATE,
                        bal_amt DECIMAL(18,2),
                        ext_note VARCHAR(100)
                    );
                    """
                )
            with contextlib.closing(sqlite3.connect(tgt_sqlite)) as conn:
                conn.executescript(
                    """
                    CREATE TABLE dwd_cust_acct (
                        CUST_ID VARCHAR(32),
                        open_date VARCHAR(20),
                        bal_amt DECIMAL(10,2),
                        extra_tgt_col VARCHAR(20)
                    );
                    """
                )

            ctx = PlatformContext(
                db_path=os.path.join(tmpdir, "dataog_state.db"),
                drivers_dir=os.path.join(tmpdir, "drivers"),
                assets_dir=os.path.join(tmpdir, "assets"),
            )
            app = create_app(ctx=ctx)
            client = TestClient(app)

            # 1. 验证桌面重构为底部 macOS Dock，不再使用中央图标网格与右下角抽屉
            home_html = client.get("/").text
            self.assertIn('id="os-dock"', home_html)
            self.assertIn('id="dock-hover-zone"', home_html)
            self.assertNotIn('id="desktop-icon-grid"', home_html)
            self.assertNotIn('id="minimized-drawer"', home_html)

            # 2. 创建来源库与目标库连接
            src_cid = client.post(
                "/api/platform/connections",
                json={
                    "name": "来源ODS库",
                    "driver_track": "NATIVE",
                    "db_type": "SQLITE",
                    "sqlite_path": src_sqlite,
                    "auto_refresh_metadata": True,
                },
            ).json()["connection"]["connection_id"]
            tgt_cid = client.post(
                "/api/platform/connections",
                json={
                    "name": "目标DWD库",
                    "driver_track": "NATIVE",
                    "db_type": "SQLITE",
                    "sqlite_path": tgt_sqlite,
                    "auto_refresh_metadata": True,
                },
            ).json()["connection"]["connection_id"]

            # 3. 验证全系统全部 Excel 模板接口均可下载且附带「填写说明」工作表
            for tpl_url in (
                "/api/platform/standards/template.xlsx",
                "/api/modules/standard_migrator/bindings/template.xlsx",
                f"/api/modules/standard_migrator/bindings/template.xlsx?connection_id={tgt_cid}&schema_name=main&tables=main.dwd_cust_acct",
                "/api/modules/cross_comparator/pairings/template.xlsx",
                "/api/modules/standard_migrator/checklist/template.xlsx",
            ):
                r_tpl = client.get(tpl_url)
                self.assertEqual(r_tpl.status_code, 200, f"模板下载失败: {tpl_url}")
                wb_t = openpyxl.load_workbook(io.BytesIO(r_tpl.content), data_only=True)
                self.assertIn("填写说明", wb_t.sheetnames, f"{tpl_url} 缺少填写说明工作表")
                wb_t.close()

            # 4. 第 1 步：先下载系统标准字典模板（含 CUST000101 / ACCT000205 / TXN000309 / COM000402）并直接上传导入
            dict_tpl_bytes = client.get("/api/platform/standards/template.xlsx").content
            r_up_dict = client.post(
                "/api/platform/standards/upload",
                files={
                    "file": (
                        "std_dict.xlsx",
                        dict_tpl_bytes,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
                data={"mode": "upsert"},
            ).json()
            self.assertTrue(r_up_dict["ok"])
            self.assertGreaterEqual(r_up_dict["imported_count"], 4)

            # 5. 第 2 步：分别给来源库表与目标库表上传字段对照关系，并验证「检查是否落标」与「生成贯标任务」
            # 5a) 来源库绑定：cust_no -> CUST000101, open_dt -> ACCT000205, bal_amt -> TXN000309
            wb_src_bind = openpyxl.Workbook()
            ws_sb = wb_src_bind.active
            ws_sb.append(["模式名", "表名", "物理字段名", "数据项编号"])
            ws_sb.append(["main", "ods_cust_acct", "cust_no", "CUST000101"])
            ws_sb.append(["main", "ods_cust_acct", "open_dt", "ACCT000205"])
            ws_sb.append(["main", "ods_cust_acct", "bal_amt", "TXN000309"])
            buf_sb = io.BytesIO()
            wb_src_bind.save(buf_sb)
            r_sb = client.post(
                "/api/modules/standard_migrator/bindings/upload",
                files={"file": ("src_binds.xlsx", buf_sb.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                data={"connection_id": src_cid, "mode": "merge"},
            ).json()
            self.assertTrue(r_sb["ok"])
            self.assertEqual(r_sb["aggregate"]["bound_cols"], 3)

            # 5b) 目标库绑定：CUST_ID -> CUST000101 (仅缺注释 -> COMMENT_ONLY), open_date -> ACCT000205 (NON_COMPLIANT), bal_amt -> COM000402 (故意绑错数标制造两侧不一致)
            wb_tgt_bind = openpyxl.Workbook()
            ws_tb = wb_tgt_bind.active
            ws_tb.append(["模式名", "表名", "物理字段名", "数据项编号"])
            ws_tb.append(["main", "dwd_cust_acct", "CUST_ID", "CUST000101"])
            ws_tb.append(["main", "dwd_cust_acct", "open_date", "ACCT000205"])
            ws_tb.append(["main", "dwd_cust_acct", "bal_amt", "COM000402"])
            buf_tb = io.BytesIO()
            wb_tgt_bind.save(buf_tb)
            r_tb = client.post(
                "/api/modules/standard_migrator/bindings/upload",
                files={"file": ("tgt_binds.xlsx", buf_tb.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                data={"connection_id": tgt_cid, "mode": "merge", "format_profile": "type_mysql"},
            ).json()
            self.assertTrue(r_tb["ok"])
            cols_by_name = {c["column_name"]: c for c in r_tb["active_table"]["columns"]}
            self.assertEqual(cols_by_name["CUST_ID"]["compliance_status"], "COMMENT_ONLY")
            self.assertEqual(cols_by_name["open_date"]["compliance_status"], "NON_COMPLIANT")
            self.assertEqual(cols_by_name["extra_tgt_col"]["compliance_status"], "UNBOUND")

            # 生成待贯标队列
            r_stage = client.post(
                "/api/modules/standard_migrator/bindings/stage-migration",
                json={
                    "connection_id": tgt_cid,
                    "schema_name": "main",
                    "table_name": "dwd_cust_acct",
                    "column_names": ["open_date"],
                    "format_profile": "type_mysql",
                },
            ).json()
            self.assertTrue(r_stage["ok"])
            self.assertEqual(r_stage["staged_count"], 1)
            self.assertEqual(r_stage["items"][0]["new_col_name"], "OPEN_DT")
            self.assertEqual(r_stage["items"][0]["new_col_type"], "DATE")

            # 6. 第 3 步：跨环境双列比对自动继承第 2 步绑定、同标合拢为淡绿贯通书签、异标断开、拖拽保存与铺底闭环
            client.post("/api/modules/cross_comparator/bind-role", json={"role": "source", "connection_id": src_cid, "auto_refresh": True})
            client.post("/api/modules/cross_comparator/bind-role", json={"role": "target", "connection_id": tgt_cid, "auto_refresh": True})

            r_ov = client.get(
                "/api/modules/cross_comparator/overview"
                "?source_schema=main&source_table=ods_cust_acct"
                "&target_schema=main&target_table=dwd_cust_acct&format_profile=type_mysql"
            ).json()
            self.assertTrue(r_ov["ok"])
            dual_rows = r_ov["active_comparison"]["dual_rows"]
            # 自动按共同 std_code (CUST000101, ACCT000205) 和同名 (bal_amt) 对齐
            by_src = {(r["source_col"]["column_name"] if r["source_col"] else ""): r for r in dual_rows}
            self.assertEqual(by_src["cust_no"]["target_col"]["column_name"], "CUST_ID")
            self.assertEqual(by_src["cust_no"]["bookmark_state"], "UNIFIED")
            self.assertEqual(by_src["open_dt"]["target_col"]["column_name"], "open_date")
            self.assertEqual(by_src["open_dt"]["bookmark_state"], "UNIFIED")
            self.assertTrue(by_src["open_dt"]["target_needs_migration"])
            self.assertEqual(by_src["bal_amt"]["bookmark_state"], "SPLIT_DIFF")

            # 模拟界面拖拽调整与修改书签后保存，验证同步回写第 2 步数据源绑定
            r_save_pair = client.post(
                "/api/modules/cross_comparator/pairings/save",
                json={
                    "std_table_key": "dwd_cust_acct",
                    "source_schema": "main",
                    "source_table": "ods_cust_acct",
                    "target_schema": "main",
                    "target_table": "dwd_cust_acct",
                    "format_profile": "type_mysql",
                    "pairings": [
                        {"source_col": "cust_no", "target_col": "CUST_ID", "source_std_code": "CUST000101", "target_std_code": "CUST000101"},
                        {"source_col": "open_dt", "target_col": "open_date", "source_std_code": "ACCT000205", "target_std_code": "ACCT000205"},
                        {"source_col": "bal_amt", "target_col": "bal_amt", "source_std_code": "TXN000309", "target_std_code": "TXN000309"},
                    ],
                },
            ).json()
            self.assertTrue(r_save_pair["ok"])
            self.assertEqual(r_save_pair["active_comparison"]["bookmark_summary"]["unified"], 3)

            # 第 2 步目标库字段绑定应已同步更新为 TXN000309
            tgt_binds_after = ctx.standard_catalog.get_table_field_bindings(tgt_cid, "main", "dwd_cust_acct")
            self.assertEqual(tgt_binds_after["bal_amt"]["std_code"], "TXN000309")

            # 验证导出跨环境预填映射模板与批量铺底上传
            r_ptpl = client.get("/api/modules/cross_comparator/pairings/template.xlsx?table_key=dwd_cust_acct")
            self.assertEqual(r_ptpl.status_code, 200)
            r_pup = client.post(
                "/api/modules/cross_comparator/pairings/upload",
                files={"file": ("pair_up.xlsx", r_ptpl.content, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                data={"format_profile": "type_mysql"},
            ).json()
            self.assertTrue(r_pup["ok"])
            self.assertEqual(r_pup["imported_count"], 5)

            # 从第 3 步一键推送回第 2 步贯标队列（应按标准字典生成 OPEN_DT / TXN_AMT 等目标规则）
            r_push = client.post(
                "/api/modules/cross_comparator/push-to-migrator",
                json={"std_table_key": "dwd_cust_acct", "format_profile": "type_mysql"},
            ).json()
            self.assertTrue(r_push["ok"])
            self.assertEqual(r_push["pushed_count"], 3)

    def test_upload_bindings_progress_tracking_na_empty_and_formula_evaluation(self) -> None:
        """端到端验证：上传对照关系实时进度轮询、Excel 公式取最终结果、#N/A 自动识别为空及历史脏绑定自愈."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_sqlite = os.path.join(tmpdir, "biz_target.sqlite")
            with contextlib.closing(sqlite3.connect(db_sqlite)) as conn:
                conn.executescript(
                    """
                    CREATE TABLE dwd_party_acct (
                        cust_id VARCHAR(32),
                        open_dt DATE,
                        txn_amt DECIMAL(18,2),
                        unmapped_memo VARCHAR(100),
                        legacy_na_col VARCHAR(50)
                    );
                    """
                )

            ctx = PlatformContext(
                db_path=os.path.join(tmpdir, "dataog_state.db"),
                drivers_dir=os.path.join(tmpdir, "drivers"),
                assets_dir=os.path.join(tmpdir, "assets"),
            )
            app = create_app(ctx=ctx)
            client = TestClient(app)

            cid = client.post(
                "/api/platform/connections",
                json={
                    "name": "业务目标库",
                    "driver_track": "NATIVE",
                    "db_type": "SQLITE",
                    "sqlite_path": db_sqlite,
                    "auto_refresh_metadata": True,
                },
            ).json()["connection"]["connection_id"]

            # 1. 导入系统标准字典模板，并校验服务端进度查询接口
            dict_bytes = client.get("/api/platform/standards/template.xlsx").content
            r_dict = client.post(
                "/api/platform/standards/upload",
                files={"file": ("dict.xlsx", dict_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                data={"mode": "upsert", "progress_id": "imp_std_dict_001"},
            ).json()
            self.assertTrue(r_dict["ok"])
            prog_dict = client.get("/api/platform/import-progress/imp_std_dict_001").json()
            self.assertTrue(prog_dict["found"])
            self.assertEqual(prog_dict["progress"]["status"], "completed")
            self.assertEqual(prog_dict["progress"]["percent"], 100.0)

            # 模拟旧版历史残留：手动在库内注入一条 std_code='#N/A' 的脏绑定记录，验证重新上传 merge 时自动自愈清除
            with ctx.store.module_db() as sconn:
                sconn.execute(
                    """
                    INSERT INTO field_standard_bindings (
                        connection_id, schema_name, table_name, column_name, col_key,
                        std_code, bind_source, compliance_status, compliance_detail, updated_at
                    ) VALUES (?, 'main', 'dwd_party_acct', 'legacy_na_col', 'main::dwd_party_acct::legacy_na_col',
                              '#N/A', 'EXCEL', 'STD_MISSING', '旧版脏数据', '2026-01-01 00:00:00')
                    """,
                    (cid,),
                )

            # 2. 构造真实业务场景的「多 Sheet 公式 + 合并单元格 + #N/A」对照关系工作簿：
            #    Sheet1: 字段与数据标准对照（含 INDEX+MATCH、_xlfn.XLOOKUP、VLOOKUP 返回 #N/A、编号 #N/A 回退英文简称匹配）
            #    Sheet2: 数据字典（模拟银行大表同工作簿挂字典反查场景）
            wb_bind = openpyxl.Workbook()
            ws_b = wb_bind.active
            ws_b.title = "字段与数据标准对照"
            ws_b.append(["模式名", "表名", "物理字段名", "数据项编号", "标准英文简称(选填)", "标准中文名称(选填)"])
            ws_b.append(
                [
                    "main",
                    "dwd_party_acct",
                    "cust_id",
                    "=INDEX('数据字典'!A:A, MATCH(UPPER(C2), '数据字典'!C:C, 0))",
                    "=VLOOKUP(D2, '数据字典'!$A$2:$C$10, 3, FALSE)",
                    "#N/A",
                ]
            )
            ws_b.append(
                [
                    None,  # 合并单元格向下填充
                    None,
                    "open_dt",
                    "#N/A",  # 编号为 #N/A，但提供了标准英文简称 OPEN_DT，应识别 #N/A 为空并自动按 OPEN_DT 匹配 ACCT000205
                    "OPEN_DT",
                    "#VALUE!",
                ]
            )
            ws_b.append(
                [
                    None,
                    None,
                    "txn_amt",
                    "=_xlfn.XLOOKUP(UPPER(C4), '数据字典'!C:C, '数据字典'!A:A)",
                    "#N/A",
                    "#N/A",
                ]
            )
            ws_b.append(
                [
                    None,
                    None,
                    "unmapped_memo",
                    "=VLOOKUP(C5, '数据字典'!C:A, 1, 0)",  # 查找不到返回 #N/A -> 应按未绑标跳过
                    "#N/A",
                    "#REF!",
                ]
            )
            ws_b.append(
                [
                    None,
                    None,
                    "legacy_na_col",
                    "  #N/A  ",  # 仍为 #N/A -> 历史脏绑定也应已被清除，呈现 UNBOUND
                    "",
                    "",
                ]
            )
            ws_b.merge_cells("A2:A6")
            ws_b.merge_cells("B2:B6")

            ws_ref = wb_bind.create_sheet("数据字典")
            ws_ref.append(["数据项编号", "中文名称", "英文简称"])
            ws_ref.append(["CUST000101", "客户统一编号", "CUST_ID"])
            ws_ref.append(["ACCT000205", "账户开户日期", "OPEN_DT"])
            ws_ref.append(["TXN000309", "交易发生金额", "TXN_AMT"])

            buf_b = io.BytesIO()
            wb_bind.save(buf_b)

            r_up = client.post(
                "/api/modules/standard_migrator/bindings/upload",
                files={"file": ("formula_binds.xlsx", buf_b.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                data={
                    "connection_id": cid,
                    "mode": "merge",
                    "format_profile": "type_mysql",
                    "progress_id": "imp_bind_002",
                },
            ).json()
            self.assertTrue(r_up["ok"], f"上传失败: {r_up}")
            self.assertEqual(r_up["imported_count"], 3)
            self.assertEqual(r_up["unresolved_count"], 2)

            prog_bind = client.get("/api/platform/import-progress/imp_bind_002").json()
            self.assertTrue(prog_bind["found"])
            self.assertEqual(prog_bind["progress"]["status"], "completed")
            self.assertEqual(prog_bind["progress"]["percent"], 100.0)
            self.assertEqual(prog_bind["progress"]["processed"], 3)

            cols = {c["column_name"]: c for c in r_up["active_table"]["columns"]}
            self.assertEqual(cols["cust_id"]["std_code"], "CUST000101")
            self.assertEqual(cols["open_dt"]["std_code"], "ACCT000205")
            self.assertEqual(cols["txn_amt"]["std_code"], "TXN000309")
            # 两个 #N/A 字段必须为 UNBOUND（未绑标），绝不能变成 STD_MISSING（标准缺失 [#N/A]）
            self.assertEqual(cols["unmapped_memo"]["std_code"], "")
            self.assertEqual(cols["unmapped_memo"]["compliance_status"], "UNBOUND")
            self.assertEqual(cols["legacy_na_col"]["std_code"], "")
            self.assertEqual(cols["legacy_na_col"]["compliance_status"], "UNBOUND")

            # 3. 验证全表均为 #N/A 时返回清晰错误提示且进度状态置为 failed
            wb_all_na = openpyxl.Workbook()
            ws_na = wb_all_na.active
            ws_na.append(["模式名", "表名", "物理字段名", "数据项编号"])
            ws_na.append(["main", "dwd_party_acct", "unmapped_memo", "#N/A"])
            buf_na = io.BytesIO()
            wb_all_na.save(buf_na)
            r_fail = client.post(
                "/api/modules/standard_migrator/bindings/upload",
                files={"file": ("all_na.xlsx", buf_na.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                data={"connection_id": cid, "mode": "merge", "progress_id": "imp_fail_003"},
            )
            self.assertEqual(r_fail.status_code, 400)
            self.assertIn("#N/A", r_fail.json()["error"])
            prog_fail = client.get("/api/platform/import-progress/imp_fail_003").json()
            self.assertEqual(prog_fail["progress"]["status"], "failed")

            # 4. 验证第 3 步跨环境铺底上传同样支持公式最终结果与 #N/A 置空
            client.post("/api/modules/cross_comparator/bind-role", json={"role": "source", "connection_id": cid})
            client.post("/api/modules/cross_comparator/bind-role", json={"role": "target", "connection_id": cid})
            wb_pair = openpyxl.Workbook()
            ws_p = wb_pair.active
            ws_p.append(["来源模式名", "来源表名", "来源字段名", "来源数据项编号", "目标模式名", "目标表名", "目标字段名", "目标数据项编号"])
            ws_p.append(["main", "dwd_party_acct", "cust_id", '=UPPER("cust000101")', "main", "dwd_party_acct", "cust_id", "=D2"])
            ws_p.append(["main", "dwd_party_acct", "unmapped_memo", "#N/A", "main", "dwd_party_acct", "#N/A", "#N/A"])
            buf_p = io.BytesIO()
            wb_pair.save(buf_p)
            r_pair = client.post(
                "/api/modules/cross_comparator/pairings/upload",
                files={"file": ("pair_formula.xlsx", buf_p.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                data={"format_profile": "type_mysql", "progress_id": "imp_pair_004"},
            ).json()
            self.assertTrue(r_pair["ok"])
            self.assertEqual(r_pair["imported_count"], 2)
            p_rows = {
                (r["source_col"]["column_name"] if r["source_col"] else ""): r
                for r in r_pair["active_comparison"]["dual_rows"]
            }
            self.assertEqual(p_rows["cust_id"]["source_std_code"], "CUST000101")
            self.assertEqual(p_rows["cust_id"]["target_std_code"], "CUST000101")
            self.assertEqual(p_rows["unmapped_memo"]["source_std_code"], "")
            self.assertIsNone(p_rows["unmapped_memo"]["target_col"])

            # 5. 验证目标数据库离线/未缓存探查异常熔断保护：对照绑定依然成功入库并返回 warning 而非卡死报错
            offline_cid = client.post(
                "/api/platform/connections",
                json={
                    "name": "离线模拟库",
                    "driver_track": "NATIVE",
                    "db_type": "PGSQL",
                    "host": "127.0.0.1",
                    "port": 1,
                    "dbname": "unreachable_db",
                    "user": "u",
                    "password": "p",
                    "auto_refresh_metadata": False,
                },
            ).json()["connection"]["connection_id"]
            wb_off = openpyxl.Workbook()
            ws_off = wb_off.active
            ws_off.append(["模式名", "表名", "物理字段名", "数据项编号"])
            ws_off.append(["public", "t_off_1", "cust_id", "CUST000101"])
            ws_off.append(["public", "t_off_2", "open_dt", "ACCT000205"])
            buf_off = io.BytesIO()
            wb_off.save(buf_off)
            r_off = client.post(
                "/api/modules/standard_migrator/bindings/upload",
                files={"file": ("off.xlsx", buf_off.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                data={"connection_id": offline_cid, "mode": "merge"},
            ).json()
            self.assertTrue(r_off["ok"])
            self.assertEqual(r_off["imported_count"], 2)
            self.assertIn("warning", r_off)
            saved_off = ctx.standard_catalog.get_table_field_bindings(offline_cid, "public", "t_off_1")
            self.assertEqual(saved_off["cust_id"]["std_code"], "CUST000101")

            # 6. 回归验证：
            #    a) 当数据项编号与英文简称均为 #N/A、仅填了不存在的标准中文名称时，绝不因物理列名同名而误绑其他标准；
            #    b) 跨环境比对历史残留的全角/引号 #N/A 脏记录自动自愈置空，不误报「字典缺失」。
            wb_guard = openpyxl.Workbook()
            ws_g = wb_guard.active
            ws_g.append(["模式名", "表名", "物理字段名", "数据项编号", "标准英文简称(选填)", "标准中文名称(选填)"])
            ws_g.append(["main", "dwd_party_acct", "open_dt", "ACCT000205", "#N/A", "#N/A"])
            ws_g.append(["main", "dwd_party_acct", "cust_id", "#N/A", "#N/A", "不存在的虚构标准中文名"])
            buf_g = io.BytesIO()
            wb_guard.save(buf_g)
            r_guard = client.post(
                "/api/modules/standard_migrator/bindings/upload",
                files={"file": ("guard.xlsx", buf_g.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                data={"connection_id": cid, "mode": "replace_table"},
            ).json()
            self.assertTrue(r_guard["ok"])
            self.assertEqual(r_guard["imported_count"], 1)
            self.assertEqual(r_guard["unresolved_count"], 1)
            g_cols = {c["column_name"]: c for c in r_guard["active_table"]["columns"]}
            self.assertEqual(g_cols["cust_id"]["std_code"], "")
            self.assertEqual(g_cols["cust_id"]["compliance_status"], "UNBOUND")
            self.assertEqual(g_cols["open_dt"]["std_code"], "ACCT000205")

            # 注入跨环境全角/引号 #N/A 脏数据并验证读取与自愈清洗
            with ctx.store.module_db() as sconn:
                sconn.execute(
                    "UPDATE cross_column_bindings SET source_std_code = '＃Ｎ／Ａ', target_std_code = '''#N/A' WHERE std_table_key = 'dwd_party_acct'"
                )
            ov_clean = client.get("/api/modules/cross_comparator/overview?table_key=dwd_party_acct").json()
            for dr in ov_clean["active_comparison"]["dual_rows"]:
                self.assertNotIn("#", dr["source_std_code"])
                self.assertNotIn("＃", dr["source_std_code"])
                self.assertNotIn("#", dr["target_std_code"])

            # 7. 验证小批量（<400 行）工作簿在标准字典解析与跨环境标准上传中均上报首行与中间阶段进度，且错误路径同步标记进度失败
            dict_stages: List[Tuple[float, str]] = []
            ctx.standard_catalog.import_dictionary_excel(
                "small_dict.xlsx",
                dict_bytes,
                mode="upsert",
                progress_cb=lambda pct, stg, _dtl, _proc, _tot: dict_stages.append((pct, stg)),
            )
            dict_stage_names = [s for _, s in dict_stages]
            self.assertIn("解析数据标准条目", dict_stage_names)
            self.assertEqual(dict_stages, sorted(dict_stages, key=lambda x: x[0]))

            wb_cross_std = openpyxl.Workbook()
            ws_cs = wb_cross_std.active
            ws_cs.title = "贯标清单"
            ws_cs.append(["模式名", "表名", "修改前字段名", "修改前类型", "修改前注释", "修改后字段名", "修改后类型", "修改后注释"])
            ws_cs.append(["main", "dwd_party_acct", "cust_id", "varchar(32)", "#N/A", '=LOWER("CUST_ID")', "VARCHAR(32)", "客户统一编号"])
            ws_cs.append(["main", "dwd_party_acct", "open_dt", "date", "开户日", "open_dt", "DATE", "#N/A"])
            buf_cs = io.BytesIO()
            wb_cross_std.save(buf_cs)

            cross_stages: List[Tuple[float, str]] = []
            from modules.cross_comparator.service import CrossComparatorService

            CrossComparatorService(ctx).import_standard_or_bundle(
                "small_cross_std.xlsx",
                buf_cs.getvalue(),
                progress_cb=lambda pct, stg, _dtl, _proc, _tot: cross_stages.append((pct, stg)),
            )
            cross_stage_names = [s for _, s in cross_stages]
            self.assertIn("解析跨环境标准清单与公式结果", cross_stage_names)
            self.assertIn("保存标准清单", cross_stage_names)

            exported_cross_xlsx = client.get("/api/modules/cross_comparator/bindings/export.xlsx").content
            bundle_stages: List[Tuple[float, str]] = []
            CrossComparatorService(ctx).import_standard_or_bundle(
                "exported_bundle.xlsx",
                exported_cross_xlsx,
                progress_cb=lambda pct, stg, _dtl, _proc, _tot: bundle_stages.append((pct, stg)),
            )
            bundle_stage_names = [s for _, s in bundle_stages]
            self.assertIn("解析跨环境标准映射", bundle_stage_names)

            wb_all_na = openpyxl.Workbook()
            ws_na = wb_all_na.active
            ws_na.append(["模式名", "表名", "物理字段名", "数据项编号"])
            ws_na.append(["main", "dwd_party_acct", "cust_id", "#N/A"])
            buf_na = io.BytesIO()
            wb_all_na.save(buf_na)
            r_all_na = client.post(
                "/api/modules/standard_migrator/bindings/upload",
                files={"file": ("all_na.xlsx", buf_na.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                data={"connection_id": cid, "mode": "merge", "progress_id": "imp_fail_all_na"},
            ).json()
            self.assertFalse(r_all_na["ok"])
            prog_fail = client.get("/api/platform/import-progress/imp_fail_all_na").json()
            self.assertTrue(prog_fail["found"])
            self.assertEqual(prog_fail["progress"]["status"], "failed")

            # 8. 回归验证：
            #    a) 第三方流式导出的 <dimension ref="A1:A1"/> 对照表读取阶段进度平滑递增而非首行跳顶冻结；
            #    b) 跨环境多表批量铺底上传仅在末尾拉取一次当前激活表概览，避免 N 张表触发 2*N 次冗余元数据探查。
            wb_dim = openpyxl.Workbook(write_only=True)
            ws_dim = wb_dim.create_sheet("对照")
            ws_dim.append(["模式名", "表名", "物理字段名", "数据项编号"])
            for i_col in range(1, 221):
                ws_dim.append(["main", "dwd_party_acct", f"col_{i_col}", "CUST000101"])
            buf_dim = io.BytesIO()
            wb_dim.save(buf_dim)
            buf_dim_a1 = io.BytesIO()
            with zipfile.ZipFile(io.BytesIO(buf_dim.getvalue()), "r") as zin, zipfile.ZipFile(
                buf_dim_a1, "w"
            ) as zout:
                for zinfo in zin.infolist():
                    zdata = zin.read(zinfo.filename)
                    if zinfo.filename == "xl/worksheets/sheet1.xml":
                        zdata = re.sub(rb'<dimension\s+ref="[^"]*"\s*/>', b'<dimension ref="A1:A1"/>', zdata)
                        if b"<dimension" not in zdata:
                            zdata = zdata.replace(b"<sheetData>", b'<dimension ref="A1:A1"/><sheetData>', 1)
                    zout.writestr(zinfo, zdata)

            from modules.standard_migrator.service import StandardMigratorService

            dim_pcts: List[float] = []
            StandardMigratorService(ctx).upload_field_bindings_excel(
                filename="easyexcel_a1.xlsx",
                content=buf_dim_a1.getvalue(),
                connection_id=cid,
                progress_cb=lambda pct, stg, _dtl, _pr, _tot: dim_pcts.append(round(pct, 1))
                if "读取工作表" in stg
                else None,
            )
            self.assertGreaterEqual(len(dim_pcts), 3)
            self.assertLess(dim_pcts[0], 18.0)
            self.assertEqual(dim_pcts[-1], 36.0)
            self.assertEqual(dim_pcts, sorted(dim_pcts))

            wb_many = openpyxl.Workbook()
            ws_many = wb_many.active
            ws_many.append(["来源模式名", "来源表名", "来源字段名", "来源数据项编号", "目标模式名", "目标表名", "目标字段名", "目标数据项编号"])
            for t_idx in range(1, 13):
                ws_many.append(["public", f"src_tbl_{t_idx}", "c1", "CUST000101", "public", f"tgt_tbl_{t_idx}", "c1", "CUST000101"])
            buf_many = io.BytesIO()
            wb_many.save(buf_many)

            orig_get_meta = ctx.metadata_hub.get_table_metadata
            meta_probe_calls = 0

            def _counting_get_meta(*args, **kwargs):
                nonlocal meta_probe_calls
                meta_probe_calls += 1
                return orig_get_meta(*args, **kwargs)

            ctx.metadata_hub.get_table_metadata = _counting_get_meta
            try:
                res_many = CrossComparatorService(ctx).upload_pairings_excel(
                    filename="many_pairs.xlsx",
                    content=buf_many.getvalue(),
                )
            finally:
                ctx.metadata_hub.get_table_metadata = orig_get_meta
            self.assertEqual(res_many["imported_count"], 12)
            self.assertLessEqual(meta_probe_calls, 2)

            # 9. 回归验证 4631 行 × 160 张表大规模对照关系导入：
            #    - 「保存对照关系」阶段单事务分块上报实时进度（绝不卡死在 62%）；
            #    - replace_table 模式下同名大小写混合表（TBL_001 / tbl_001）不互相覆盖丢失；
            #    - 模式名留空 + SQLite 默认 public 连接仍自动对齐 main 表并完成落标核验；
            #    - 冷缓存仅打开 <= 1 次目标库连接，热缓存 0 次目标库连接，本地状态库连接数 <= 25；
            #    - 跨环境 4631 行铺底导入同样走单事务批量写入。
            prog_resp_hdr = client.get("/api/platform/import-progress/imp_bind_002")
            self.assertIn("no-store", prog_resp_hdr.headers.get("cache-control", ""))

            big_sq_path = os.path.join(tmpdir, "big_160_tables.db")
            with contextlib.closing(sqlite3.connect(big_sq_path)) as bconn:
                for t_i in range(1, 161):
                    col_defs = ", ".join(f"c_{c_i} VARCHAR(32)" for c_i in range(1, 30))
                    bconn.execute(f"CREATE TABLE tbl_{t_i:03d} ({col_defs})")
                bconn.commit()

            big_cid = client.post(
                "/api/platform/connections",
                json={
                    "name": "大规模4631行压测库",
                    "driver_track": "NATIVE",
                    "db_type": "SQLITE",
                    "sqlite_path": big_sq_path,
                    "auto_refresh_metadata": False,
                },
            ).json()["connection"]["connection_id"]

            wb_4631 = openpyxl.Workbook(write_only=True)
            ws_4631 = wb_4631.create_sheet("字段对照")
            ws_4631.append(["模式名", "表名", "物理字段名", "数据项编号"])
            written_4631 = 0
            # 前 2 行测试同表大小写混合（TBL_001 与 tbl_001）在 replace_table 下不互相抹除
            ws_4631.append(["", "TBL_001", "c_1", "CUST000101"])
            ws_4631.append(["", "tbl_001", "c_2", "cust000101"])
            # 第 3 行测试带引号 schema.table 拆分清洗
            ws_4631.append(["", '"main"."tbl_002"', "c_1", "ACCT000205"])
            written_4631 += 3

            for t_i in range(1, 161):
                start_c = 3 if t_i == 1 else (2 if t_i == 2 else 1)
                for c_i in range(start_c, 30):
                    if written_4631 >= 4631:
                        break
                    if written_4631 % 500 == 0:
                        code_val = "#N/A"
                    elif written_4631 % 333 == 0:
                        code_val = "MISSING_STD_999"
                    else:
                        code_val = "CUST000101"
                    ws_4631.append(["", f"tbl_{t_i:03d}", f"c_{c_i}", code_val])
                    written_4631 += 1
                if written_4631 >= 4631:
                    break
            self.assertEqual(written_4631, 4631)

            buf_4631 = io.BytesIO()
            wb_4631.save(buf_4631)

            orig_store_conn = ctx.store._get_conn
            orig_drv_open = ctx.driver_manager.open_connection
            conn_counters = {"state_db": 0, "target_db": 0}

            def _count_state_conn():
                conn_counters["state_db"] += 1
                return orig_store_conn()

            def _count_target_open(*a, **kw):
                conn_counters["target_db"] += 1
                return orig_drv_open(*a, **kw)

            persist_progress: List[Tuple[float, int, int]] = []
            all_pcts_4631: List[float] = []

            def _track_4631(pct: float, stg: str, _dtl: str, proc: int, tot: int) -> None:
                all_pcts_4631.append(round(pct, 2))
                if stg == "保存对照关系":
                    persist_progress.append((round(pct, 2), proc, tot))

            ctx.store._get_conn = _count_state_conn
            ctx.driver_manager.open_connection = _count_target_open
            try:
                res_4631 = StandardMigratorService(ctx).upload_field_bindings_excel(
                    filename="bindings_4631.xlsx",
                    content=buf_4631.getvalue(),
                    connection_id=big_cid,
                    mode="replace_table",
                    format_profile="type_mysql",
                    progress_cb=_track_4631,
                )
                cold_state_conns = conn_counters["state_db"]
                cold_target_conns = conn_counters["target_db"]

                conn_counters["state_db"] = 0
                conn_counters["target_db"] = 0
                res_4631_warm = StandardMigratorService(ctx).upload_field_bindings_excel(
                    filename="bindings_4631.xlsx",
                    content=buf_4631.getvalue(),
                    connection_id=big_cid,
                    mode="merge",
                    format_profile="type_mysql",
                )
                warm_state_conns = conn_counters["state_db"]
                warm_target_conns = conn_counters["target_db"]
            finally:
                ctx.store._get_conn = orig_store_conn
                ctx.driver_manager.open_connection = orig_drv_open

            self.assertTrue(res_4631["ok"])
            self.assertEqual(res_4631["imported_count"] + res_4631["unresolved_count"], 4631)
            self.assertEqual(res_4631["aggregate"]["checked_tables"], 160)
            self.assertEqual(res_4631["aggregate"]["bound_cols"], res_4631["imported_count"])
            self.assertGreaterEqual(len(persist_progress), 8)
            self.assertEqual(all_pcts_4631, sorted(all_pcts_4631))
            self.assertLessEqual(cold_target_conns, 1)
            self.assertLessEqual(cold_state_conns, 25)
            self.assertEqual(warm_target_conns, 0)
            self.assertLessEqual(warm_state_conns, 25)
            self.assertEqual(res_4631_warm["imported_count"], res_4631["imported_count"])

            # 验证 TBL_001 与 tbl_001 在 replace_table 下均完整保留，且带引号拆分的 tbl_002 正常入库
            t1_binds = ctx.standard_catalog.get_table_field_bindings(big_cid, "main", "tbl_001")
            self.assertIn("c_1", t1_binds)
            self.assertIn("c_2", t1_binds)
            t2_binds = ctx.standard_catalog.get_table_field_bindings(big_cid, "main", "tbl_002")
            self.assertEqual(t2_binds["c_1"]["std_code"], "ACCT000205")

            # 验证跨环境 4631 行铺底导入同样使用单事务批量写入
            client.post("/api/modules/cross_comparator/bind-role", json={"role": "source", "connection_id": big_cid})
            client.post("/api/modules/cross_comparator/bind-role", json={"role": "target", "connection_id": big_cid})
            wb_p4631 = openpyxl.Workbook(write_only=True)
            ws_p4631 = wb_p4631.create_sheet("跨环境映射")
            ws_p4631.append(["来源模式名", "来源表名", "来源字段名", "来源数据项编号", "目标模式名", "目标表名", "目标字段名", "目标数据项编号"])
            p_cnt = 0
            for t_i in range(1, 161):
                for c_i in range(1, 30):
                    if p_cnt >= 4631:
                        break
                    ws_p4631.append(["main", f"tbl_{t_i:03d}", f"c_{c_i}", "CUST000101", "main", f"tbl_{t_i:03d}", f"c_{c_i}", "CUST000101"])
                    p_cnt += 1
                if p_cnt >= 4631:
                    break
            buf_p4631 = io.BytesIO()
            wb_p4631.save(buf_p4631)

            conn_counters["state_db"] = 0
            pair_pcts: List[float] = []
            ctx.store._get_conn = _count_state_conn
            try:
                res_p4631 = CrossComparatorService(ctx).upload_pairings_excel(
                    filename="pairings_4631.xlsx",
                    content=buf_p4631.getvalue(),
                    format_profile="type_mysql",
                    progress_cb=lambda pct, _s, _d, _pr, _tot: pair_pcts.append(round(pct, 2)),
                )
                pair_state_conns = conn_counters["state_db"]
            finally:
                ctx.store._get_conn = orig_store_conn

            self.assertEqual(res_p4631["imported_count"], 4631)
            self.assertEqual(pair_pcts, sorted(pair_pcts))
            # 160 张表批量写入 + 1 次末尾概览渲染，状态库总连接数恒定 O(1)（旧版逐表循环高达 1400+ 次）
            self.assertLessEqual(pair_state_conns, 50)

            # 10. 深度回归验证：
            #     a) 未填模式名的 DWS 对照表上传自动对齐真实 Schema (dwd)，左树徽标、点击预览与热缓存零重连全通；
            #     b) 误传纯字段清单（无数据项编号/标准列）在 replace_table 模式下拒绝导入，绝不误删既有绑定；
            #     c) 大批量无编号行依赖英文简称/中文名称匹配保持单连接 O(1) 索引查询；
            #     d) 跨环境铺底表首行为仅目标单侧字段时，后续配对行的真实来源表名不被覆盖错绑；
            #     e) 单库贯标清单多表上传核验同样复用单连接批量元数据探查。
            dws_unqual_cid = client.post(
                "/api/platform/connections",
                json={
                    "name": "模拟DWS无模式名上传库",
                    "driver_track": "NATIVE",
                    "db_type": "DWS",
                    "host": "127.0.0.1",
                    "port": 8000,
                    "dbname": "dw",
                    "user": "u",
                    "password": "p",
                    "auto_refresh_metadata": False,
                },
            ).json()["connection"]["connection_id"]

            dws_unqual_opens = {"cnt": 0}

            cust_std = ctx.standard_catalog.get_item("CUST000101") or {}
            cust_dws_type = cust_std.get("type_dws") or "VARCHAR(32)"
            cust_cn_name = cust_std.get("cn_name") or "客户统一编号"

            class _MockDwsUnqualCur:
                def __enter__(s):
                    return s

                def __exit__(s, *a):
                    return False

                def execute(s, sql: str, params=None) -> None:
                    q = " ".join(sql.split())
                    if "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n" in q:
                        s.rows = [
                            (301, "dwd", "cust_info", "客户表", "orientation=row", "r"),
                            (302, "dwd", "acct_info", "账户表", "orientation=row", "r"),
                        ]
                    elif "JOIN pg_catalog.pg_attribute" in q:
                        s.rows = (
                            [
                                (301, "cust_id", cust_dws_type, True, None, cust_cn_name),
                                (302, "open_dt", "date", False, None, "账户开立日期"),
                            ]
                            if "c.oid," in q
                            else [("cust_id", cust_dws_type, True, None, cust_cn_name)]
                        )
                    else:
                        s.rows = []

                def fetchall(s):
                    return list(s.rows)

                def fetchone(s):
                    return s.rows[0] if s.rows else None

            class _MockDwsUnqualConn:
                autocommit = False

                def cursor(s):
                    return _MockDwsUnqualCur()

                def close(s):
                    pass

            def _open_dws_unqual(prof_obj, *a, **kw):
                if prof_obj.connection_id == dws_unqual_cid:
                    dws_unqual_opens["cnt"] += 1
                    return _MockDwsUnqualConn()
                return orig_drv_open(prof_obj, *a, **kw)

            wb_unqual = openpyxl.Workbook()
            ws_uq = wb_unqual.active
            ws_uq.append(["表名", "物理字段名", "数据项编号"])
            ws_uq.append(["cust_info", "cust_id", "CUST000101"])
            ws_uq.append(["acct_info", "open_dt", "ACCT000205"])
            buf_uq = io.BytesIO()
            wb_unqual.save(buf_uq)

            ctx.driver_manager.open_connection = _open_dws_unqual
            try:
                r_uq1 = StandardMigratorService(ctx).upload_field_bindings_excel(
                    filename="unqual_dws.xlsx",
                    content=buf_uq.getvalue(),
                    connection_id=dws_unqual_cid,
                )
                self.assertIn("dwd.cust_info", r_uq1["table_stats"])
                self.assertIn("dwd.acct_info", r_uq1["table_stats"])
                tc_dwd = StandardMigratorService(ctx).get_table_compliance(
                    dws_unqual_cid, "dwd", "cust_info"
                )
                self.assertEqual(tc_dwd["columns"][0]["std_code"], "CUST000101")
                self.assertEqual(tc_dwd["columns"][0]["compliance_status"], "COMPLIANT")

                dws_unqual_opens["cnt"] = 0
                StandardMigratorService(ctx).upload_field_bindings_excel(
                    filename="unqual_dws.xlsx",
                    content=buf_uq.getvalue(),
                    connection_id=dws_unqual_cid,
                )
                self.assertEqual(dws_unqual_opens["cnt"], 0)
            finally:
                ctx.driver_manager.open_connection = orig_drv_open

            # 10b) 误传无标准列的普通表结构工作簿在 replace_table 下抛出明确错误且原绑定零丢失
            wb_no_std = openpyxl.Workbook()
            ws_ns = wb_no_std.active
            ws_ns.append(["模式名", "表名", "物理字段名", "数据类型"])
            ws_ns.append(["dwd", "cust_info", "cust_id", "varchar(32)"])
            buf_ns = io.BytesIO()
            wb_no_std.save(buf_ns)
            with self.assertRaises(ValueError):
                StandardMigratorService(ctx).upload_field_bindings_excel(
                    filename="no_std_cols.xlsx",
                    content=buf_ns.getvalue(),
                    connection_id=dws_unqual_cid,
                    mode="replace_table",
                )
            self.assertEqual(
                ctx.standard_catalog.get_table_field_bindings(dws_unqual_cid, "dwd", "cust_info")["cust_id"]["std_code"],
                "CUST000101",
            )

            # 10c) 600 行无编号不同候选标准名称匹配保持单连接 O(1)
            with ctx.store.module_db() as sconn:
                sconn.executemany(
                    "INSERT OR REPLACE INTO standard_dictionary (std_code, cn_name, en_abbr, is_standard_dict, updated_at) VALUES (?, ?, ?, '1', '2026-01-01')",
                    [(f"FZ_{i:04d}", f"候选中文_{i}", f"FZ_COL_{i}") for i in range(600)],
                )
            wb_fz = openpyxl.Workbook(write_only=True)
            ws_fz = wb_fz.create_sheet("候选匹配")
            ws_fz.append(["表名", "物理字段名", "数据项编号", "标准英文简称(选填)", "标准中文名称(选填)"])
            for i in range(600):
                ws_fz.append([f"tbl_{(i // 20) + 1:03d}", f"c_{(i % 20) + 1}", "#N/A", f"FZ_COL_{i}", f"候选中文_{i}"])
            buf_fz = io.BytesIO()
            wb_fz.save(buf_fz)

            conn_counters["state_db"] = 0
            ctx.store._get_conn = _count_state_conn
            try:
                res_fz = StandardMigratorService(ctx).upload_field_bindings_excel(
                    filename="fuzzy_600.xlsx",
                    content=buf_fz.getvalue(),
                    connection_id=big_cid,
                )
                fz_conns = conn_counters["state_db"]
            finally:
                ctx.store._get_conn = orig_store_conn
            self.assertEqual(res_fz["imported_count"], 600)
            self.assertLessEqual(fz_conns, 25)

            # 10d) 跨环境铺底表首行为单侧目标字段时，后续配对行的真实来源表名正确同步
            wb_unp = openpyxl.Workbook()
            ws_unp = wb_unp.active
            ws_unp.append(["来源模式名", "来源表名", "来源字段名", "来源数据项编号", "目标模式名", "目标表名", "目标字段名", "目标数据项编号"])
            ws_unp.append(["", "", "", "", "dwd", "dwd_unp_test", "etl_ts", ""])
            ws_unp.append(["ods", "ods_unp_real", "src_cust", "CUST000101", "dwd", "dwd_unp_test", "cust_id", "CUST000101"])
            buf_unp = io.BytesIO()
            wb_unp.save(buf_unp)
            ctx.store.save_meta("cross_source_connection_id", dws_unqual_cid)
            CrossComparatorService(ctx).upload_pairings_excel(
                filename="unp.xlsx",
                content=buf_unp.getvalue(),
            )
            self.assertEqual(
                ctx.standard_catalog.get_table_field_bindings(dws_unqual_cid, "ods", "ods_unp_real")["src_cust"]["std_code"],
                "CUST000101",
            )

            # 10e) 单库贯标清单多表上传核验同样保持单次目标库连接
            StandardMigratorService(ctx).bind_connection(big_cid, auto_sync=False)
            wb_chk = openpyxl.Workbook()
            ws_chk = wb_chk.active
            ws_chk.append(["模式名", "表名", "修改前字段名", "修改后字段名", "修改后类型", "修改后注释"])
            for t_i in range(1, 21):
                ws_chk.append(["main", f"tbl_{t_i:03d}", "c_1", "cust_id", "VARCHAR(32)", "客户号"])
            buf_chk = io.BytesIO()
            wb_chk.save(buf_chk)
            conn_counters["target_db"] = 0
            ctx.driver_manager.open_connection = _count_target_open
            try:
                res_chk = StandardMigratorService(ctx).upload_excel_checklist(
                    "multi_chk.xlsx",
                    buf_chk.getvalue(),
                )
                chk_target_conns = conn_counters["target_db"]
            finally:
                ctx.driver_manager.open_connection = orig_drv_open
            self.assertTrue(res_chk["ok"])
            self.assertLessEqual(chk_target_conns, 1)

    def test_per_db_standard_format_reuse_and_five_col_pairing_flow(self) -> None:
        """验证 R3 按库标准格式持久化与跨模块沿用，以及 R1 五虚拟列分列绑标配对闭环."""
        with tempfile.TemporaryDirectory() as tmp:
            state_db = os.path.join(tmp, "state.db")
            src_db = os.path.join(tmp, "src.sqlite")
            tgt_db = os.path.join(tmp, "tgt.sqlite")

            with contextlib.closing(sqlite3.connect(src_db)) as sc:
                sc.execute(
                    "CREATE TABLE ods_cust (cust_id TEXT, raw_extra TEXT)"
                )
                sc.execute(
                    "CREATE TABLE ods_cust_v2 (new_col_a TEXT, new_col_b TEXT)"
                )
                sc.commit()
            with contextlib.closing(sqlite3.connect(tgt_db)) as tc:
                tc.execute(
                    "CREATE TABLE dwd_cust (cust_no TEXT, tgt_extra TEXT)"
                )
                tc.execute(
                    "CREATE TABLE dwd_cust_v2 (tgt_new_a TEXT)"
                )
                tc.commit()

            app = create_app(
                db_path=state_db,
            )
            ctx: PlatformContext = app.state.platform_ctx
            client = TestClient(app)

            ctx.standard_catalog.upsert_item(
                {
                    "std_code": "STD001",
                    "cn_name": "客户编号",
                    "en_abbr": "cust_id",
                    "type_dws": "VARCHAR(32)",
                    "type_dw_mart": "VARCHAR(64)",
                    "type_argodb": "STRING",
                }
            )

            r_src = client.post(
                "/api/platform/connections",
                json={
                    "name": "源Argo库",
                    "db_type": "SQLITE",
                    "sqlite_path": src_db,
                    "auto_refresh_metadata": True,
                },
            )
            self.assertEqual(r_src.status_code, 200)
            src_cid = r_src.json()["connection"]["connection_id"]

            r_tgt = client.post(
                "/api/platform/connections",
                json={
                    "name": "目标集市库",
                    "db_type": "SQLITE",
                    "sqlite_path": tgt_db,
                    "auto_refresh_metadata": True,
                },
            )
            self.assertEqual(r_tgt.status_code, 200)
            tgt_cid = r_tgt.json()["connection"]["connection_id"]

            # 1) 设定并持久化各库标准格式（含错误码检查）
            self.assertEqual(
                client.put(
                    f"/api/platform/connections/{src_cid}/standard-format",
                    json={"standard_format": "bad_fmt"},
                ).status_code,
                400,
            )
            self.assertEqual(
                client.put(
                    f"/api/platform/connections/{src_cid}/standard-format",
                    json={"standard_format": ""},
                ).status_code,
                400,
            )
            self.assertEqual(
                client.put(
                    f"/api/platform/connections/{src_cid}/standard-format",
                    json={"standard_format": "   "},
                ).status_code,
                400,
            )
            self.assertEqual(
                client.put(
                    "/api/platform/connections/not_found/standard-format",
                    json={"standard_format": "type_dws"},
                ).status_code,
                404,
            )
            self.assertEqual(
                client.put(
                    f"/api/platform/connections/{src_cid}/standard-format",
                    json={"standard_format": "type_argodb"},
                ).status_code,
                200,
            )
            self.assertEqual(
                client.put(
                    f"/api/platform/connections/{src_cid}",
                    json={"name": "源Argo库", "standard_format": ""},
                ).status_code,
                400,
            )
            self.assertEqual(
                client.put(
                    f"/api/platform/connections/{tgt_cid}/standard-format",
                    json={"standard_format": "type_dw_mart"},
                ).status_code,
                200,
            )

            # 2) Step 2 切换库自动应用该库标准格式；来源字段 cust_id 先在 Step 2 绑标
            ov2 = client.get(
                f"/api/modules/standard_migrator/bindings/overview?connection_id={tgt_cid}"
            )
            self.assertEqual(ov2.status_code, 200)
            self.assertEqual(ov2.json()["format_profile"], "type_dw_mart")

            save2 = client.post(
                "/api/modules/standard_migrator/bindings/save",
                json={
                    "connection_id": src_cid,
                    "active_schema": "main",
                    "active_table": "ods_cust",
                    "bindings": [
                        {
                            "schema_name": "main",
                            "table_name": "ods_cust",
                            "column_name": "cust_id",
                            "std_code": "STD001",
                        }
                    ],
                },
            )
            self.assertEqual(save2.status_code, 200)
            self.assertEqual(save2.json()["format_profile"], "type_argodb")
            bound_col = next(
                c for c in save2.json()["columns"] if c["column_name"] == "cust_id"
            )
            self.assertEqual(bound_col["std_target_type"], "STRING")

            # 3) Step 3 绑定双库并加载对比：两侧各自沿用 type_argodb 与 type_dw_mart
            client.post(
                "/api/modules/cross_comparator/bind-role",
                json={"role": "source", "connection_id": src_cid},
            )
            client.post(
                "/api/modules/cross_comparator/bind-role",
                json={"role": "target", "connection_id": tgt_cid},
            )
            ov3 = client.get(
                "/api/modules/cross_comparator/overview"
                "?source_schema=main&source_table=ods_cust&target_schema=main&target_table=dwd_cust"
            )
            self.assertEqual(ov3.status_code, 200)
            ov3_data = ov3.json()
            self.assertEqual(ov3_data["source_format_profile"], "type_argodb")
            self.assertEqual(ov3_data["target_format_profile"], "type_dw_mart")
            comp = ov3_data["active_comparison"]
            self.assertEqual(comp["source_format_profile"], "type_argodb")
            self.assertEqual(comp["target_format_profile"], "type_dw_mart")

            # 4) 在五虚拟列模型中将未绑标候选 cust_no 绑至 STD001 并与 cust_id 配对保存
            save3 = client.post(
                "/api/modules/cross_comparator/pairings/save",
                json={
                    "std_table_key": "dwd_cust",
                    "source_schema": "main",
                    "source_table": "ods_cust",
                    "target_schema": "main",
                    "target_table": "dwd_cust",
                    "source_format_profile": "type_argodb",
                    "target_format_profile": "type_dw_mart",
                    "sync_to_field_bindings": True,
                    "pairings": [
                        {
                            "source_col": "cust_id",
                            "target_col": "cust_no",
                            "source_std_code": "STD001",
                            "target_std_code": "STD001",
                        },
                        {
                            "source_col": "raw_extra",
                            "target_col": "",
                            "source_std_code": "",
                            "target_std_code": "",
                        },
                        {
                            "source_col": "",
                            "target_col": "tgt_extra",
                            "source_std_code": "",
                            "target_std_code": "",
                        },
                    ],
                },
            )
            self.assertEqual(save3.status_code, 200)
            dual_rows = save3.json()["active_comparison"]["dual_rows"]
            unified_row = next(r for r in dual_rows if r["bookmark_state"] == "UNIFIED")
            self.assertEqual(unified_row["source_std"]["resolved_type"], "STRING")
            self.assertEqual(unified_row["target_std"]["resolved_type"], "VARCHAR(64)")

            tgt_binds = ctx.standard_catalog.get_table_field_bindings(tgt_cid, "main", "dwd_cust")
            self.assertEqual(tgt_binds["cust_no"]["std_code"], "STD001")
            self.assertNotIn("tgt_extra", tgt_binds)

            # 5) 推送贯标时沿用目标库 type_dw_mart 的 VARCHAR(64)
            push_res = client.post(
                "/api/modules/cross_comparator/push-to-migrator",
                json={"std_table_key": "dwd_cust"},
            )
            self.assertEqual(push_res.status_code, 200)
            pushed_items = ctx.store.list_items()
            self.assertEqual(pushed_items[0]["new_col_type"], "VARCHAR(64)")

            # 6) 按 (source_table, target_table) 不传 table_key 读取概览可命中已保存表对 dwd_cust
            ov_by_pair = client.get(
                "/api/modules/cross_comparator/overview"
                "?source_schema=main&source_table=ods_cust&target_schema=main&target_table=dwd_cust"
            )
            self.assertEqual(ov_by_pair.status_code, 200)
            ov_pair_data = ov_by_pair.json()
            self.assertEqual(ov_pair_data["active_table_key"], "dwd_cust")
            self.assertTrue(
                any(
                    r["bookmark_state"] == "UNIFIED" and r["source_std_code"] == "STD001"
                    for r in ov_pair_data["active_comparison"]["dual_rows"]
                )
            )

            # 7) Step 3 空 Schema 解绑与 Step 2 单独解绑均不会在 Step 3 概览幽灵复活
            unbind_s3 = client.post(
                "/api/modules/cross_comparator/pairings/save",
                json={
                    "std_table_key": "dwd_cust",
                    "source_schema": "",
                    "source_table": "ods_cust",
                    "target_schema": "",
                    "target_table": "dwd_cust",
                    "sync_to_field_bindings": True,
                    "pairings": [
                        {
                            "source_col": "cust_id",
                            "target_col": "",
                            "source_std_code": "",
                            "target_std_code": "",
                        },
                        {
                            "source_col": "",
                            "target_col": "cust_no",
                            "source_std_code": "",
                            "target_std_code": "STD001",
                        },
                    ],
                },
            )
            self.assertEqual(unbind_s3.status_code, 200)
            self.assertEqual(
                ctx.standard_catalog.get_table_field_bindings(src_cid, "main", "ods_cust"),
                {},
            )
            ov_after_s3_unbind = client.get(
                "/api/modules/cross_comparator/overview?table_key=dwd_cust"
            ).json()
            src_cust_row = next(
                r
                for r in ov_after_s3_unbind["active_comparison"]["dual_rows"]
                if (r.get("source_col") or {}).get("column_name") == "cust_id"
            )
            self.assertEqual(src_cust_row["source_std_code"], "")

            unbind_s2 = client.post(
                "/api/modules/standard_migrator/bindings/save",
                json={
                    "connection_id": tgt_cid,
                    "active_schema": "main",
                    "active_table": "dwd_cust",
                    "bindings": [
                        {
                            "schema_name": "main",
                            "table_name": "dwd_cust",
                            "column_name": "cust_no",
                            "std_code": "",
                        }
                    ],
                },
            )
            self.assertEqual(unbind_s2.status_code, 200)
            ov_after_s2_unbind = client.get(
                "/api/modules/cross_comparator/overview?table_key=dwd_cust"
            ).json()
            tgt_cust_row = next(
                r
                for r in ov_after_s2_unbind["active_comparison"]["dual_rows"]
                if (r.get("target_col") or {}).get("column_name") == "cust_no"
            )
            self.assertEqual(tgt_cust_row["target_std_code"], "")

            # 8) Step 2 全量解绑后推送贯标不得从旧 cross_column_bindings 复活未绑定字段
            self.assertEqual(
                client.post(
                    "/api/modules/cross_comparator/push-to-migrator",
                    json={"std_table_key": "dwd_cust"},
                ).status_code,
                400,
            )
            client.post(
                "/api/modules/cross_comparator/pairings/save",
                json={
                    "std_table_key": "dwd_cust",
                    "source_schema": "main",
                    "source_table": "ods_cust",
                    "target_schema": "main",
                    "target_table": "dwd_cust",
                    "sync_to_field_bindings": True,
                    "pairings": [
                        {
                            "source_col": "cust_id",
                            "target_col": "cust_no",
                            "source_std_code": "STD001",
                            "target_std_code": "STD001",
                        }
                    ],
                },
            )
            client.post(
                "/api/modules/standard_migrator/bindings/save",
                json={
                    "connection_id": tgt_cid,
                    "active_schema": "main",
                    "active_table": "dwd_cust",
                    "bindings": [
                        {
                            "schema_name": "main",
                            "table_name": "dwd_cust",
                            "column_name": "cust_no",
                            "std_code": "",
                        }
                    ],
                },
            )
            self.assertEqual(
                client.post(
                    "/api/modules/cross_comparator/push-to-migrator",
                    json={"std_table_key": "dwd_cust"},
                ).status_code,
                400,
            )

            # 9) 用新的来源表 ods_cust_v2 预览已保存过的目标表 dwd_cust（不传 table_key）不得混入旧表幽灵字段
            ov_new_src = client.get(
                "/api/modules/cross_comparator/overview"
                "?source_schema=main&source_table=ods_cust_v2&target_schema=main&target_table=dwd_cust"
            )
            self.assertEqual(ov_new_src.status_code, 200)
            ov_new_data = ov_new_src.json()
            self.assertEqual(ov_new_data["active_table_key"], "")
            new_src_cols = {
                (r.get("source_col") or {}).get("column_name")
                for r in ov_new_data["active_comparison"]["dual_rows"]
                if r.get("source_col")
            }
            self.assertEqual(new_src_cols, {"new_col_a", "new_col_b"})

            # 10) 跨模式同名来源表 other_sch.ods_cust -> main.dwd_cust 预览不得跨模式匹配 main.ods_cust 混入幽灵字段
            from core.platform.models import ColumnMeta, TableMeta

            ctx.store.save_table_meta(
                src_cid,
                TableMeta(
                    schema_name="other_sch",
                    table_name="ods_cust",
                    columns=[
                        ColumnMeta(1, "other_x", "TEXT"),
                        ColumnMeta(2, "other_y", "TEXT"),
                    ],
                ),
            )
            ov_cross_sch = client.get(
                "/api/modules/cross_comparator/overview"
                "?source_schema=other_sch&source_table=ods_cust&target_schema=main&target_table=dwd_cust"
            )
            self.assertEqual(ov_cross_sch.status_code, 200)
            ov_cross_data = ov_cross_sch.json()
            self.assertEqual(ov_cross_data["active_table_key"], "")
            cross_src_cols = {
                (r.get("source_col") or {}).get("column_name")
                for r in ov_cross_data["active_comparison"]["dual_rows"]
                if r.get("source_col")
            }
            self.assertEqual(cross_src_cols, {"other_x", "other_y"})

            # 11) 下载未保存表对预填模板时不得泄漏冲突 std_table_key 的幽灵字段
            save_collide = client.post(
                "/api/modules/cross_comparator/pairings/save",
                json={
                    "std_table_key": "ods_cust",
                    "source_schema": "main",
                    "source_table": "ods_cust_v2",
                    "target_schema": "main",
                    "target_table": "ods_cust",
                    "sync_to_field_bindings": False,
                    "pairings": [
                        {
                            "source_col": "new_col_a",
                            "target_col": "cust_id",
                            "source_std_code": "STD001",
                            "target_std_code": "STD001",
                        }
                    ],
                },
            )
            self.assertEqual(save_collide.status_code, 200)
            tpl_res = client.get(
                "/api/modules/cross_comparator/pairings/template.xlsx"
                "?source_schema=main&source_table=ods_cust&target_schema=main&target_table=dwd_cust_v2"
            )
            self.assertEqual(tpl_res.status_code, 200)
            wb_tpl = openpyxl.load_workbook(io.BytesIO(tpl_res.content), data_only=True)
            ws_tpl = wb_tpl["跨环境字段映射"]
            tpl_rows = list(ws_tpl.iter_rows(min_row=2, values_only=True))
            tpl_src_cols = {str(r[2] or "").strip() for r in tpl_rows if r[2]}
            tpl_tgt_cols = {str(r[6] or "").strip() for r in tpl_rows if r[6]}
            self.assertNotIn("new_col_a", tpl_src_cols)
            self.assertEqual(tpl_src_cols, {"cust_id", "raw_extra"})
            self.assertEqual(tpl_tgt_cols, {"tgt_new_a"})

            # 12) 单侧 source_table 查询概览与下载模板不得被同名的 std_table_key 劫持
            ov_single_src = client.get(
                "/api/modules/cross_comparator/overview"
                "?source_schema=main&source_table=ods_cust&target_schema=&target_table="
            )
            self.assertEqual(ov_single_src.status_code, 200)
            ov_single_data = ov_single_src.json()
            self.assertNotEqual(ov_single_data["active_table_key"], "ods_cust")
            single_src_cols = {
                c["column_name"]
                for c in ov_single_data["active_comparison"]["source_panel"]["columns"]
            }
            self.assertNotIn("new_col_a", single_src_cols)
            self.assertEqual(single_src_cols, {"cust_id", "raw_extra"})

            tpl_single_res = client.get(
                "/api/modules/cross_comparator/pairings/template.xlsx"
                "?source_schema=main&source_table=ods_cust&target_schema=&target_table="
            )
            self.assertEqual(tpl_single_res.status_code, 200)
            wb_single = openpyxl.load_workbook(io.BytesIO(tpl_single_res.content), data_only=True)
            ws_single = wb_single["跨环境字段映射"]
            single_tpl_rows = list(ws_single.iter_rows(min_row=2, values_only=True))
            single_tpl_src_cols = {str(r[2] or "").strip() for r in single_tpl_rows if r[2]}
            self.assertNotIn("new_col_a", single_tpl_src_cols)
            self.assertEqual(single_tpl_src_cols, {"cust_id", "raw_extra"})

            ctx.store.save_table_meta(
                src_cid,
                TableMeta(
                    schema_name="main",
                    table_name="ods_cust_solo",
                    columns=[ColumnMeta(1, "solo_col", "TEXT")],
                ),
            )
            self.assertEqual(
                client.post(
                    "/api/modules/cross_comparator/pairings/save",
                    json={
                        "std_table_key": "ods_cust_solo",
                        "source_schema": "main",
                        "source_table": "ods_cust_v2",
                        "target_schema": "main",
                        "target_table": "ods_cust_solo",
                        "sync_to_field_bindings": False,
                        "pairings": [
                            {
                                "source_col": "new_col_a",
                                "target_col": "solo_col",
                                "source_std_code": "STD001",
                                "target_std_code": "STD001",
                            }
                        ],
                    },
                ).status_code,
                200,
            )
            ov_solo = client.get(
                "/api/modules/cross_comparator/overview"
                "?source_schema=main&source_table=ods_cust_solo&target_schema=&target_table="
            )
            self.assertEqual(ov_solo.status_code, 200)
            ov_solo_data = ov_solo.json()
            self.assertEqual(ov_solo_data["active_table_key"], "")
            solo_src_cols = {
                c["column_name"]
                for c in ov_solo_data["active_comparison"]["source_panel"]["columns"]
            }
            self.assertEqual(solo_src_cols, {"solo_col"})

            tpl_solo_res = client.get(
                "/api/modules/cross_comparator/pairings/template.xlsx"
                "?source_schema=main&source_table=ods_cust_solo&target_schema=&target_table="
            )
            self.assertEqual(tpl_solo_res.status_code, 200)
            wb_solo = openpyxl.load_workbook(io.BytesIO(tpl_solo_res.content), data_only=True)
            ws_solo = wb_solo["跨环境字段映射"]
            solo_tpl_rows = list(ws_solo.iter_rows(min_row=2, values_only=True))
            solo_tpl_src_cols = {str(r[2] or "").strip() for r in solo_tpl_rows if r[2]}
            self.assertEqual(solo_tpl_src_cols, {"solo_col"})

            # 13) 不传独立 schema 时，带点号表名 OTHER_SCH.ODS_CUST -> MAIN.DWD_CUST 仍隔离并正确加载 other_sch.ods_cust 字段
            ov_dotted = client.get(
                "/api/modules/cross_comparator/overview"
                "?source_table=OTHER_SCH.ODS_CUST&target_table=MAIN.DWD_CUST"
            )
            self.assertEqual(ov_dotted.status_code, 200)
            ov_dot_data = ov_dotted.json()
            self.assertEqual(ov_dot_data["active_table_key"], "")
            dot_src_panel = ov_dot_data["active_comparison"]["source_panel"]
            self.assertEqual(dot_src_panel["schema_name"].lower(), "other_sch")
            self.assertEqual(
                {c["column_name"] for c in dot_src_panel["columns"]},
                {"other_x", "other_y"},
            )

    def test_cross_comparator_five_col_and_header_non_overlap_structure(self) -> None:
        """静态校验 R1 五虚拟列、R2 顶部防遮蔽与 R3 侧边栏标准选择器结构."""
        static_dir = resolve_static_dir()
        with open(os.path.join(static_dir, "css", "workbench.css"), "r", encoding="utf-8") as f:
            css_text = f.read()
        with open(os.path.join(static_dir, "js", "views", "cross_comparator_view.js"), "r", encoding="utf-8") as f:
            cross_js = f.read()
        with open(os.path.join(static_dir, "js", "views", "standard_migrator_view.js"), "r", encoding="utf-8") as f:
            mig_js = f.read()

        with open(os.path.join(static_dir, "css", "tokens.css"), "r", encoding="utf-8") as f:
            tokens_css = f.read()
        with open(os.path.join(static_dir, "js", "ui", "export_report_modal.js"), "r", encoding="utf-8") as f:
            export_modal_js = f.read()

        # 导出弹窗样式变量必须全部在 tokens.css 中定义，且仅使用 workbench.css 支持的 badge 语义色
        defined_vars = set(re.findall(r"(--[a-zA-Z0-9_-]+)\s*:", tokens_css + "\n" + css_text))
        for raw_call in re.findall(r"var\(([^)]+)\)", css_text):
            if "," not in raw_call:
                var_name = raw_call.strip()
                self.assertIn(var_name, defined_vars, f"undefined CSS var without fallback: {var_name}")
        self.assertNotIn('badgeTone: "ok"', mig_js)
        self.assertNotIn('badgeTone: "ok"', cross_js)
        self.assertNotIn('"ok"', export_modal_js)

        # R2: .win-titlebar-center 受 z-index 保护，.win-titlebar-right 受 overflow: hidden 约束
        self.assertRegex(css_text, r"\.win-titlebar-center\s*\{[^}]*z-index:\s*2")
        self.assertRegex(css_text, r"\.win-titlebar-right\s*\{[^}]*overflow:\s*hidden")

        # R2: renderHeaderActions 不得包含已保存映射表对或上传按钮，已保存映射表对迁移至 .mac-subbar
        header_match = re.search(
            r"renderHeaderActions\(\)\s*\{(?P<body>.*?)^\s{2}\}",
            cross_js,
            re.DOTALL | re.MULTILINE,
        )
        self.assertIsNotNone(header_match)
        header_body = header_match.group("body")
        self.assertNotIn("已保存映射表对", header_body)
        self.assertNotIn("tableSelect", header_body)
        self.assertNotIn("上传映射铺底", header_body)
        self.assertIn("已保存映射表对", cross_js)

        # R1: 五虚拟列完整呈现
        for col_label in (
            "来源表待选字段",
            "来源表已绑定数标字段",
            "数据标准",
            "目标表已绑定数标字段",
            "目标表待选字段",
        ):
            self.assertIn(col_label, cross_js)

        # R3: Step 2 侧边栏包含按库标准选择器且顶部不再放置 formatSelect
        self.assertIn("当前库落标标准", mig_js)
        mig_header = re.search(
            r"renderHeaderActions\(\)\s*\{(?P<body>.*?)^\s{2}\}",
            mig_js,
            re.DOTALL | re.MULTILINE,
        )
        self.assertIsNotNone(mig_header)
        self.assertNotIn("formatSelect", mig_header.group("body"))

        # Iter2 & v5.0 回归防线：StandardView 拆分为 3 步闭环，Comparator 独立挂载于 apps/comparator/
        with open(os.path.join(static_dir, "js", "views", "standard_view.js"), "r", encoding="utf-8") as f:
            std_view_js = f.read()
        self.assertIn("_markDirty()", cross_js)
        self.assertIn("this.onStateUpdate?.()", cross_js)
        self.assertNotIn("this.activeTableKey || target_table", cross_js)
        self.assertNotIn("this.activeTableKey = nextKey", cross_js)
        self.assertIn("_reloadCurrentComparison", cross_js)
        self.assertIn("_deriveSaveTableKey", cross_js)
        self.assertIn("refreshOnActivate", std_view_js)
        self.assertIn("store.subscribe", cross_js)
        self.assertNotIn("3. 跨环境比对", std_view_js)
        self.assertIn('store.openApp("comparator"', std_view_js)

        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(db_path=os.path.join(tmp, "state.db"))
            client = TestClient(app)
            self.assertEqual(client.get("/").status_code, 200)
            self.assertEqual(client.get("/js/views/cross_comparator_view.js").status_code, 200)
            self.assertEqual(client.get("/js/apps/comparator/view.js").status_code, 200)
            self.assertEqual(client.get("/js/apps/comparator/style.css").status_code, 200)

    def test_cross_compare_pair_lightweight_prefetch_and_task_activity_contracts(self) -> None:
        """验证 /compare-pair 轻量切表、/prefetch-pairs 批量预热、跨模块 X-Task-Id 缩略日志与前端 TaskActivityBar 契约."""
        from unittest.mock import patch

        static_dir = resolve_static_dir()
        with open(os.path.join(static_dir, "js", "ui", "task_activity_bar.js"), "r", encoding="utf-8") as f:
            bar_js = f.read()
        with open(os.path.join(static_dir, "js", "core", "http.js"), "r", encoding="utf-8") as f:
            http_js = f.read()
        with open(os.path.join(static_dir, "js", "core", "platform_api.js"), "r", encoding="utf-8") as f:
            plat_js = f.read()
        with open(os.path.join(static_dir, "js", "api", "cross_api.js"), "r", encoding="utf-8") as f:
            cross_api_js = f.read()
        for tok in ("class TaskActivityBar", "createTaskId", "graceMs", "EventSource", "cancel"):
            self.assertIn(tok, bar_js)
        for tok in ("isAbortError", "X-Task-Id"):
            self.assertIn(tok, http_js)
        self.assertIn("tasksApi", plat_js)
        for tok in ("comparePair", "prefetchPairs"):
            self.assertIn(tok, cross_api_js)

        with tempfile.TemporaryDirectory() as tmp:
            src_db = os.path.join(tmp, "src.db")
            tgt_db = os.path.join(tmp, "tgt.db")
            for db_f, ddl in (
                (src_db, "CREATE TABLE t_ord_s (id INTEGER PRIMARY KEY, amt TEXT); CREATE TABLE t_usr_s (uid TEXT);"),
                (tgt_db, "CREATE TABLE t_ord_t (id INTEGER PRIMARY KEY, amt VARCHAR(32)); CREATE TABLE t_usr_t (uid VARCHAR(64));"),
            ):
                c = sqlite3.connect(db_f)
                c.executescript(ddl)
                c.commit()
                c.close()

            app = create_app(db_path=os.path.join(tmp, "state.db"))
            ctx = app.state.platform_ctx
            client = TestClient(app)

            ctx.connection_hub.save_profile({"connection_id": "src_c", "name": "SrcDB", "db_type": "SQLITE", "sqlite_path": src_db})
            ctx.connection_hub.save_profile({"connection_id": "tgt_c", "name": "TgtDB", "db_type": "SQLITE", "sqlite_path": tgt_db})
            ctx.standard_catalog.upsert_item({"std_code": "S_ID", "cn_name": "编号", "en_abbr": "ID", "type_dws": "VARCHAR(32)"})

            self.assertEqual(client.post("/api/modules/cross_comparator/bind-role", json={"role": "source", "connection_id": "src_c"}).status_code, 200)
            self.assertEqual(client.post("/api/modules/cross_comparator/bind-role", json={"role": "target", "connection_id": "tgt_c"}).status_code, 200)
            self.assertEqual(
                client.post(
                    "/api/modules/cross_comparator/pairings/save",
                    json={
                        "std_table_key": "ord_pair",
                        "source_schema": "main",
                        "source_table": "t_ord_s",
                        "target_schema": "main",
                        "target_table": "t_ord_t",
                        "pairings": [{"source_col": "id", "target_col": "id", "source_std_code": "S_ID", "target_std_code": "S_ID"}],
                    },
                ).status_code,
                200,
            )
            self.assertEqual(
                client.post(
                    "/api/modules/cross_comparator/pairings/save",
                    json={
                        "std_table_key": "usr_pair",
                        "source_schema": "main",
                        "source_table": "t_usr_s",
                        "target_schema": "main",
                        "target_table": "t_usr_t",
                        "pairings": [{"source_col": "uid", "target_col": "uid", "source_std_code": "S_ID", "target_std_code": "S_ID"}],
                    },
                ).status_code,
                200,
            )

            # /compare-pair 绝不触发全库目录扫描或全量 cross_column_bindings 拉取，且正常上报 X-Task-Id 缩略微日志
            orig_list_cross_cols = ctx.store.list_cross_columns

            def _guarded_list_cross_cols(std_table_key=None):
                if not std_table_key:
                    raise AssertionError("unexpected full cross_column_bindings scan")
                return orig_list_cross_cols(std_table_key)

            with patch.object(ctx.metadata_hub, "get_catalog_tree", side_effect=AssertionError("unexpected catalog scan")), \
                 patch.object(ctx.store, "list_cross_columns", side_effect=_guarded_list_cross_cols):
                cmp_res = client.get(
                    "/api/modules/cross_comparator/compare-pair?table_key=ord_pair",
                    headers={"X-Task-Id": "cmp_light_01"},
                )
            self.assertEqual(cmp_res.status_code, 200)
            cmp_data = cmp_res.json()
            self.assertTrue(cmp_data["ok"])
            self.assertEqual(cmp_data["active_table_key"], "ord_pair")
            self.assertGreaterEqual(len(cmp_data["active_comparison"]["source_panel"]["columns"]), 1)

            t_cmp = client.get("/api/platform/tasks/cmp_light_01").json()["task"]
            self.assertEqual(t_cmp["status"], "completed")
            self.assertGreaterEqual(len(t_cmp["recent_logs"]), 2)

            # /prefetch-pairs 批量预热全部映射表对到本地元数据缓存
            pf_res = client.post(
                "/api/modules/cross_comparator/prefetch-pairs",
                json={"max_pairs": 10},
                headers={"X-Task-Id": "cmp_pf_01"},
            )
            self.assertEqual(pf_res.status_code, 200)
            self.assertGreaterEqual(pf_res.json()["prefetched_source"], 1)
            self.assertGreaterEqual(pf_res.json()["prefetched_target"], 1)
            self.assertIsNotNone(ctx.store.get_cached_table_meta("src_c", "main", "t_usr_s"))
            self.assertIsNotNone(ctx.store.get_cached_table_meta("tgt_c", "main", "t_usr_t"))
            self.assertEqual(client.get("/api/platform/tasks/cmp_pf_01").json()["task"]["status"], "completed")

            # 第 2 步 check-compliance 与第 4 步 AI 只读探查均携带 X-Task-Id 产生缩略微日志
            chk_res = client.post(
                "/api/modules/standard_migrator/bindings/check-compliance",
                json={"connection_id": "src_c", "tables": [{"schema_name": "main", "table_name": "t_ord_s"}]},
                headers={"X-Task-Id": "mig_chk_01"},
            )
            self.assertEqual(chk_res.status_code, 200)
            t_mig = client.get("/api/platform/tasks/mig_chk_01").json()["task"]
            self.assertEqual(t_mig["status"], "completed")
            self.assertTrue(t_mig["recent_logs"])

            ctx.llm_hub.save_provider(
                {
                    "provider_id": "p_mock_tsk",
                    "name": "Mock",
                    "provider_type": "CUSTOM",
                    "base_url": "https://mock.local/v1",
                    "api_key": "sk-mock-secret",
                    "default_model": "gpt-mock",
                    "enabled": True,
                    "is_default": True,
                }
            )
            llm_replies = [
                {
                    "provider_id": "p_mock_tsk",
                    "provider_name": "Mock",
                    "model": "gpt-mock",
                    "content": json.dumps(
                        {"action": "query", "thought": "统计行数", "sql": "SELECT COUNT(*) AS cnt FROM main.t_ord_s"},
                        ensure_ascii=False,
                    ),
                    "elapsed_ms": 15.0,
                },
                {
                    "provider_id": "p_mock_tsk",
                    "provider_name": "Mock",
                    "model": "gpt-mock",
                    "content": json.dumps(
                        {"action": "conclude", "summary": "共 0 行", "findings": []},
                        ensure_ascii=False,
                    ),
                    "elapsed_ms": 18.0,
                },
            ]
            with patch.object(ctx.llm_hub, "chat_completion", side_effect=llm_replies):
                exp_res = client.post(
                    "/api/modules/data_explorer/explore",
                    json={
                        "connection_id": "src_c",
                        "schema_name": "main",
                        "focus_tables": ["main.t_ord_s"],
                        "prompt": "统计行数",
                        "max_steps": 3,
                    },
                    headers={"X-Task-Id": "exp_ai_01"},
                )
            self.assertEqual(exp_res.status_code, 200)
            t_exp = client.get("/api/platform/tasks/exp_ai_01").json()["task"]
            self.assertEqual(t_exp["status"], "completed")
            stages = [x["stage"] for x in t_exp["recent_logs"]]
            self.assertTrue(any("加载元数据" in s or "AI 规划" in s or "只读采样" in s for s in stages))

    @staticmethod
    def _run_node_probe(node_bin: str, tmp_dir: str, filename: str, js_code: str) -> str:
        script_path = os.path.join(tmp_dir, filename)
        with open(script_path, "w", encoding="utf-8") as sf:
            sf.write(js_code)
        proc = subprocess.run(
            [node_bin, script_path],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        if proc.returncode != 0:
            raise AssertionError(f"Node probe {filename} failed (rc={proc.returncode}):\n{proc.stderr}")
        return proc.stdout

    def test_single_db_offline_html_and_single_sheet_excel_report(self):
        """验证单库库级离线 HTML / 单 Sheet Excel 报告：空缓存先采目录再导出、全库范围、公式防注入与队列隔离."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "single_rep.db")
            conn_raw = sqlite3.connect(db_path)
            conn_raw.execute("CREATE TABLE t_cust (cust_id TEXT, bal NUMERIC)")
            conn_raw.execute("CREATE TABLE t_ord (ord_id TEXT, amt NUMERIC)")
            conn_raw.execute("CREATE TABLE t_edge (safe_col TEXT)")
            conn_raw.commit()
            conn_raw.close()

            other_db = os.path.join(tmp, "other.db")
            sqlite3.connect(other_db).close()

            app = create_app(db_path=os.path.join(tmp, "state.db"))
            ctx = app.state.platform_ctx
            client = TestClient(app)

            p1 = ctx.connection_hub.save_profile(
                {
                    "connection_id": "c_single",
                    "name": "单库测试库",
                    "db_type": "SQLITE",
                    "sqlite_path": db_path,
                    "standard_format": "type_mysql",
                }
            )
            ctx.connection_hub.save_profile(
                {
                    "connection_id": "c_other",
                    "name": "其他库",
                    "db_type": "SQLITE",
                    "sqlite_path": other_db,
                }
            )
            ctx.standard_catalog.upsert_item(
                {
                    "std_code": "S_CUST_01",
                    "cn_name": "客户号</script><img onerror=alert(1)>",
                    "en_abbr": "cust_id",
                    "data_format": "C32",
                    "type_mysql": "=SUM(A1)",
                }
            )
            ctx.standard_catalog.bulk_save_field_bindings(
                "c_single",
                [{"schema_name": "main", "table_name": "t_cust", "column_name": "cust_id", "std_code": "S_CUST_01"}],
                mode="merge",
            )
            # 插入属于 c_other 的队列任务，确认不会串入 c_single 报告
            ctx.store.save_meta("migrator_connection_id", "c_other")
            ctx.store.replace_all_items(
                [
                    {
                        "row_index": 1,
                        "schema_name": "main",
                        "table_name": "t_cust",
                        "old_col_name": "cust_id",
                        "old_col_type": "TEXT",
                        "old_col_comment": "",
                        "new_col_name": "cust_id",
                        "new_col_type": "VARCHAR(32)",
                        "new_col_comment": "客户号",
                    }
                ],
                "other_queue.xlsx",
                preserve_history=False,
            )

            # 清空 c_single 的目录与绑标缓存以触发 Q4「先触发采集目录，再生成报告」
            with ctx.store.module_db() as mdb:
                mdb.execute("DELETE FROM meta_tables WHERE connection_id = ?", ("c_single",))
                mdb.execute("DELETE FROM meta_schemas WHERE connection_id = ?", ("c_single",))
                mdb.execute("DELETE FROM field_standard_bindings WHERE connection_id = ?", ("c_single",))

            self.assertEqual(ctx.metadata_hub.get_catalog_tree("c_single", auto_refresh=False)["tables"], [])

            with mock.patch.object(
                ctx.metadata_hub, "refresh_catalog", wraps=ctx.metadata_hub.refresh_catalog
            ) as spy_refresh:
                html_res = client.get(
                    f"/api/modules/standard_migrator/bindings/report.html?connection_id={p1.connection_id}&only_bound_tables=false",
                    headers={"X-Task-Id": "rep_html_1"},
                )
            self.assertEqual(html_res.status_code, 200, html_res.text)
            self.assertEqual(spy_refresh.call_count, 1)
            self.assertIn("text/html", html_res.headers.get("content-type", ""))
            self.assertIn("attachment;", html_res.headers.get("content-disposition", ""))
            self.assertGreaterEqual(
                len(ctx.metadata_hub.get_catalog_tree("c_single", auto_refresh=False)["tables"]), 3
            )

            # 恢复绑定（含一条陈旧 schema 'public' 与一条库内缺表绑定），再清空目录但保留绑定以回归测试「有绑标无目录仍自触刷新」
            ctx.standard_catalog.bulk_save_field_bindings(
                "c_single",
                [
                    {"schema_name": "main", "table_name": "t_cust", "column_name": "cust_id", "std_code": "S_CUST_01"},
                    {"schema_name": "public", "table_name": "t_cust", "column_name": "cust_id", "std_code": "S_CUST_01"},
                    {"schema_name": "public", "table_name": "t_missing_only", "column_name": "ghost_col", "std_code": "S_CUST_01"},
                ],
                mode="merge",
            )
            with ctx.store.module_db() as mdb:
                mdb.execute("DELETE FROM meta_tables WHERE connection_id = ?", ("c_single",))
                mdb.execute("DELETE FROM meta_schemas WHERE connection_id = ?", ("c_single",))

            with mock.patch.object(
                ctx.metadata_hub, "refresh_catalog", wraps=ctx.metadata_hub.refresh_catalog
            ) as spy_refresh2:
                html_res2 = client.get(
                    "/api/modules/standard_migrator/bindings/report.html?connection_id=c_single&only_bound_tables=false",
                    headers={"X-Task-Id": "rep_html_2"},
                )
            self.assertEqual(html_res2.status_code, 200)
            self.assertEqual(spy_refresh2.call_count, 1)
            html_txt = html_res2.text
            self.assertIn("t_cust", html_txt)
            self.assertIn("t_ord", html_txt)
            self.assertIn("t_edge", html_txt)
            self.assertIn("t_missing_only", html_txt)
            self.assertNotIn("</script><img", html_txt)
            self.assertIn("\\u003c/script\\u003e", html_txt)
            self.assertEqual(client.get("/api/platform/tasks/rep_html_2").json()["task"]["status"], "completed")

            m_json = re.search(
                r'<script id="report-data" type="application/json">(.*?)</script>',
                html_txt,
                re.DOTALL,
            )
            self.assertIsNotNone(m_json)
            payload = json.loads(m_json.group(1))
            self.assertEqual(payload["migration_items"], [])
            # public.t_cust 应与 main.t_cust 归并去重；外加 t_ord、t_edge、t_missing_only 共 4 张表
            self.assertEqual([t["table"]["table_name"] for t in payload["tables"]].count("t_cust"), 1)
            self.assertEqual(
                {t["table"]["table_name"] for t in payload["tables"]},
                {"t_cust", "t_ord", "t_edge", "t_missing_only"},
            )

            xlsx_res = client.get("/api/modules/standard_migrator/bindings/report.xlsx?connection_id=c_single&only_bound_tables=false")
            self.assertEqual(xlsx_res.status_code, 200)
            wb = openpyxl.load_workbook(io.BytesIO(xlsx_res.content))
            self.assertEqual(wb.sheetnames, ["全库落标与贯标报告"])
            ws = wb.active
            self.assertEqual(ws.freeze_panes, "A2")
            self.assertTrue(ws.auto_filter.ref)
            rows_vals = list(ws.iter_rows(min_row=2, values_only=True))
            table_names_in_sheet = {r[2] for r in rows_vals}
            self.assertEqual(table_names_in_sheet, {"t_cust", "t_ord", "t_edge", "t_missing_only"})
            # 单横杠占位符 '-' 不得被误前缀为 "'-"
            self.assertFalse(any(v == "'-" for row in rows_vals for v in row))
            missing_rows = [r for r in rows_vals if r[2] == "t_missing_only"]
            self.assertEqual(len(missing_rows), 1)
            self.assertEqual(missing_rows[0][14], "库内缺表")
            cust_row = [r for r in rows_vals if r[2] == "t_cust" and r[6] == "cust_id"][0]
            self.assertEqual(cust_row[13], "'=SUM(A1)")

            # 若本机具备 node，验证单库离线 HTML 搜索框输入不重建节点（防失焦/断输入法）
            node_bin = shutil.which("node")
            if node_bin:
                scripts = re.findall(r"<script[^>]*>(.*?)</script>", html_txt, re.DOTALL)
                self.assertEqual(len(scripts), 2)
                dom_probe = (
                    "class Node{}\n"
                    "function makeNode(tag){const n=new Node();Object.assign(n,{tagName:String(tag).toUpperCase(),children:[],style:{},dataset:{},_ev:{},className:'',type:'',placeholder:'',value:'',hidden:false,appendChild(c){this.children.push(c);return c;},removeChild(c){const i=this.children.indexOf(c);if(i>=0)this.children.splice(i,1);return c;},remove(){},click(){this.dispatchEvent({type:'click'});},get firstChild(){return this.children[0]||null;},replaceChildren(...a){this.children=a;},addEventListener(e,f){(this._ev[e]||(this._ev[e]=[])).push(f);},dispatchEvent(ev){if(!ev.target)ev.target=this;ev.currentTarget=this;(this._ev[ev.type]||[]).forEach(f=>f(ev));},setAttribute(k,v){this[k]=v;},getAttribute(k){return this[k];},querySelector(sel){const c=sel[0]==='.'?sel.slice(1):null;let f=null;const walk=x=>{if(f)return;if(c&&(x.className||'').split(/\\s+/).includes(c)){f=x;return;}(x.children||[]).forEach(walk);};walk(this);return f;},closest(){return null;},focus(){}});return n;}\n"
                    "const txtOf=n=>(n.textContent||'')+(n.children||[]).map(txtOf).join(' ');\n"
                    "const findAll=(n,p,o=[])=>{if(p(n))o.push(n);(n.children||[]).forEach(c=>findAll(c,p,o));return o;};\n"
                    "global.Node=Node;\n"
                    "const _els={};const root=makeNode('div');root.id='app-root';_els['app-root']=root;\n"
                    "const dataEl=makeNode('script');dataEl.id='report-data';dataEl.textContent=" + json.dumps(m_json.group(1)) + ";_els['report-data']=dataEl;\n"
                    "global.window={matchMedia:()=>({matches:false})};\n"
                    "global.document={documentElement:makeNode('html'),body:makeNode('body'),createElement:makeNode,createTextNode:t=>Object.assign(new Node(),{nodeType:3,textContent:t}),getElementById:id=>_els[id]||null};\n"
                    "const dlBlobs=[];global.URL={createObjectURL:b=>{dlBlobs.push(b);return 'blob:0';},revokeObjectURL(){}};global.Blob=class{constructor(p){this._b=Buffer.concat(p.map(x=>Buffer.from(x)));}};\n"
                    + scripts[1]
                    + "\nconst inputs=[];const findInputs=x=>{if(x.tagName==='INPUT')inputs.push(x);(x.children||[]).forEach(findInputs);};findInputs(root);\n"
                    + "if(!inputs.length) throw new Error('missing search input');\n"
                    + "const inp=inputs[0];inp.value='cust';inp.dispatchEvent({type:'input'});\n"
                    + "const inputs2=[];const findInputs2=x=>{if(x.tagName==='INPUT')inputs2.push(x);(x.children||[]).forEach(findInputs2);};findInputs2(root);\n"
                    + "if(inputs2[0]!==inp) throw new Error('input recreated on search');\n"
                    + "const filterBtn=findAll(root,n=>n.tagName==='BUTTON'&&txtOf(n).includes('导出当前筛选'))[0];\n"
                    + "if(!filterBtn||filterBtn.hidden) throw new Error('overview filter btn should be visible');\n"
                    + "const qTabBtn=findAll(root,n=>n.tagName==='BUTTON'&&txtOf(n).includes('贯标改造执行清单'))[0];\n"
                    + "qTabBtn.click();\n"
                    + "if(!filterBtn.hidden) throw new Error('stale overview filter leaked onto queue tab');\n"
                )
                self._run_node_probe(node_bin, tmp, "single_dom_probe.cjs", dom_probe)

            # 全库预填对照模板下载（含 X-Task-Id 进度追踪与 public->main 陈旧绑定回退预填）
            tpl_res = client.get(
                "/api/modules/standard_migrator/bindings/template.xlsx?connection_id=c_single&scope=all",
                headers={"X-Task-Id": "tpl_all_01"},
            )
            self.assertEqual(tpl_res.status_code, 200)
            t_tpl = client.get("/api/platform/tasks/tpl_all_01").json()["task"]
            self.assertEqual(t_tpl["status"], "completed")
            wb_tpl = openpyxl.load_workbook(io.BytesIO(tpl_res.content))
            tpl_rows = list(wb_tpl["字段与数据标准对照"].iter_rows(min_row=2, values_only=True))
            tpl_tbls = {r[1] for r in tpl_rows}
            self.assertTrue({"t_cust", "t_ord", "t_edge"}.issubset(tpl_tbls))
            cust_tpl = next(r for r in tpl_rows if r[1] == "t_cust" and r[2] == "cust_id")
            self.assertEqual(cust_tpl[5], "S_CUST_01")

    def test_cross_env_offline_html_single_sheet_excel_and_node_xlsx_roundtrip(self):
        """验证跨环境离线网页/单 Sheet Excel、推荐同名表不触发预比对及网页内嵌 JS 生成合法 .xlsx."""
        with tempfile.TemporaryDirectory() as tmp:
            src_db = os.path.join(tmp, "src.db")
            tgt_db = os.path.join(tmp, "tgt.db")
            sc = sqlite3.connect(src_db)
            sc.execute("CREATE TABLE t_saved_s (cust_no TEXT, extra_s TEXT)")
            sc.execute("CREATE TABLE t_same_unpaired (x1 TEXT, x2 INTEGER)")
            sc.execute("CREATE TABLE t_src_only (s_only TEXT)")
            sc.commit()
            sc.close()

            tc = sqlite3.connect(tgt_db)
            tc.execute("CREATE TABLE t_saved_t (cust_no TEXT, extra_t TEXT)")
            tc.execute("CREATE TABLE t_same_unpaired (x1 TEXT, x2 INTEGER)")
            tc.execute("CREATE TABLE t_tgt_only (t_only TEXT)")
            tc.commit()
            tc.close()

            app = create_app(db_path=os.path.join(tmp, "state.db"))
            ctx = app.state.platform_ctx
            client = TestClient(app)

            ctx.connection_hub.save_profile(
                {
                    "connection_id": "src_db",
                    "name": "上游Oracle",
                    "db_type": "SQLITE",
                    "sqlite_path": src_db,
                    "standard_format": "type_oracle",
                }
            )
            ctx.connection_hub.save_profile(
                {
                    "connection_id": "tgt_db",
                    "name": "下游DWS",
                    "db_type": "SQLITE",
                    "sqlite_path": tgt_db,
                    "standard_format": "type_dws",
                }
            )
            self.assertEqual(
                client.post(
                    "/api/modules/cross_comparator/bind-role",
                    json={"role": "source", "connection_id": "src_db", "auto_refresh": False},
                ).status_code,
                200,
            )
            self.assertEqual(
                client.post(
                    "/api/modules/cross_comparator/bind-role",
                    json={"role": "target", "connection_id": "tgt_db", "auto_refresh": False},
                ).status_code,
                200,
            )

            ctx.standard_catalog.upsert_item(
                {
                    "std_code": "STD_01",
                    "cn_name": "客户编码",
                    "en_abbr": "cust_no",
                    "type_oracle": "VARCHAR2(32)",
                    "type_dws": "VARCHAR(32)",
                }
            )
            save_res = client.post(
                "/api/modules/cross_comparator/pairings/save",
                json={
                    "std_table_key": "t_saved",
                    "source_schema": "main",
                    "source_table": "t_saved_s",
                    "target_schema": "main",
                    "target_table": "t_saved_t",
                    "pairings": [
                        {
                            "source_col": "cust_no",
                            "target_col": "cust_no",
                            "source_std_code": "STD_01",
                            "target_std_code": "STD_01",
                        }
                    ],
                },
            )
            self.assertEqual(save_res.status_code, 200)

            # 仅清空目录缓存但保留已存绑标：仍应自动触发目录刷新发现全部表，且不触发未配对表字段探查
            with ctx.store.module_db() as mdb:
                mdb.execute("DELETE FROM meta_tables")
                mdb.execute("DELETE FROM meta_schemas")

            probed_tables_log: List[Tuple[str, str]] = []
            orig_batch = ctx.metadata_hub.get_tables_metadata_batch
            orig_single = ctx.metadata_hub.get_table_metadata

            def _spy_batch(cid, targets, *args, **kwargs):
                for _s, _t in targets:
                    probed_tables_log.append((cid, str(_t).lower()))
                return orig_batch(cid, targets, *args, **kwargs)

            def _spy_single(cid, sch, tbl, *args, **kwargs):
                probed_tables_log.append((cid, str(tbl).lower()))
                return orig_single(cid, sch, tbl, *args, **kwargs)

            with (
                mock.patch.object(ctx.metadata_hub, "get_tables_metadata_batch", side_effect=_spy_batch),
                mock.patch.object(ctx.metadata_hub, "get_table_metadata", side_effect=_spy_single),
            ):
                html_res = client.get(
                    "/api/modules/cross_comparator/report.html?only_bound_tables=false",
                    headers={"X-Task-Id": "cross_rep_1"},
                )

            self.assertEqual(html_res.status_code, 200, html_res.text)
            self.assertEqual(client.get("/api/platform/tasks/cross_rep_1").json()["task"]["status"], "completed")
            # Q2 核心约束：未配对的同名表与单侧表严禁触发字段探查 / 自动预比对
            probed_names = {t_name for _c, t_name in probed_tables_log}
            self.assertNotIn("t_same_unpaired", probed_names)
            self.assertNotIn("t_src_only", probed_names)
            self.assertNotIn("t_tgt_only", probed_names)

            m_json = re.search(
                r'<script id="report-data" type="application/json">(.*?)</script>',
                html_res.text,
                re.DOTALL,
            )
            self.assertIsNotNone(m_json)
            data_obj = json.loads(m_json.group(1))
            self.assertEqual(data_obj["source_format_profile"], "type_oracle")
            self.assertEqual(data_obj["target_format_profile"], "type_dws")
            self.assertEqual(len(data_obj["pairs"]), 1)
            rec_names = {r["table_name"] for r in data_obj["recommended_pairings"]}
            self.assertEqual(rec_names, {"t_same_unpaired"})
            self.assertEqual([t["table_name"] for t in data_obj["source_only_tables"]], ["t_src_only"])
            self.assertEqual([t["table_name"] for t in data_obj["target_only_tables"]], ["t_tgt_only"])

            xlsx_res = client.get("/api/modules/cross_comparator/report.xlsx?only_bound_tables=false")
            self.assertEqual(xlsx_res.status_code, 200)
            wb = openpyxl.load_workbook(io.BytesIO(xlsx_res.content))
            self.assertEqual(wb.sheetnames, ["跨环境库级比对报告"])
            ws = wb.active
            self.assertEqual(ws.freeze_panes, "A2")
            self.assertTrue(ws.auto_filter.ref)
            sheet_rows = list(ws.iter_rows(min_row=2, values_only=True))
            self.assertFalse(any(v == "'-" for row in sheet_rows for v in row))
            self.assertTrue(any(r[1] == "推荐同名(未保存)" and r[4] == "t_same_unpaired" for r in sheet_rows))
            self.assertTrue(any(r[1] == "已保存映射" and r[4] == "t_saved_s" for r in sheet_rows))
            self.assertTrue(any(r[1] == "仅来源库存在" and r[4] == "t_src_only" for r in sheet_rows))
            self.assertTrue(any(r[1] == "仅目标库存在" and r[12] == "t_tgt_only" for r in sheet_rows))

            # 同库自比对（src_cid == tgt_cid）清空目录后仅应刷新一次，不得并发重复采集
            self.assertEqual(
                client.post(
                    "/api/modules/cross_comparator/bind-role",
                    json={"role": "target", "connection_id": "src_db", "auto_refresh": False},
                ).status_code,
                200,
            )
            with ctx.store.module_db() as mdb:
                mdb.execute("DELETE FROM meta_tables WHERE connection_id = ?", ("src_db",))
                mdb.execute("DELETE FROM meta_schemas WHERE connection_id = ?", ("src_db",))
            with mock.patch.object(
                ctx.metadata_hub, "refresh_catalog", wraps=ctx.metadata_hub.refresh_catalog
            ) as spy_self_ref:
                self_rep = client.get("/api/modules/cross_comparator/report.xlsx?only_bound_tables=false")
            self.assertEqual(self_rep.status_code, 200)
            self.assertEqual(spy_self_ref.call_count, 1)

            # 保留旧版可重导入绑定导出契约
            legacy_res = client.get("/api/modules/cross_comparator/bindings/export.xlsx")
            self.assertEqual(legacy_res.status_code, 200)
            wb_legacy = openpyxl.load_workbook(io.BytesIO(legacy_res.content))
            self.assertIn("数据标准字段名", list(wb_legacy.active.iter_rows(min_row=1, max_row=1, values_only=True))[0])

            # 若本机具备 node，端到端执行离线 HTML 内嵌的零依赖 .xlsx ZIP/OOXML 生成器及 DOM 搜索态稳定性
            node_bin = shutil.which("node")
            if node_bin:
                scripts = re.findall(r"<script[^>]*>(.*?)</script>", html_res.text, re.DOTALL)
                self.assertEqual(len(scripts), 2)
                app_js = scripts[1]
                # 抽取 _PURE_JS_XLSX_RUNTIME（在 _OFFLINE_DOM_HELPERS_JS 之前）并喂入构造的 rows 测试
                runtime_part = app_js.split("function el(", 1)[0]
                harness = (
                    "class Blob { constructor(parts) { this._buf = Buffer.concat(parts.map(p => Buffer.from(p))); } }\n"
                    + runtime_part
                    + "\nconst blob = buildSingleSheetXlsxBlob('跨环境库级比对报告', ['序号','模式','表名'], [{ tone: 'GREEN', values: [1, 'main', 't_saved_s'] }, { tone: 'LAVENDER', values: [2, 'main', 't_same_unpaired'] }]);\n"
                    + "process.stdout.write(blob._buf.toString('base64'));\n"
                )
                xlsx_b64 = self._run_node_probe(node_bin, tmp, "xlsx_harness.cjs", harness)
                js_xlsx_bytes = base64.b64decode(xlsx_b64.strip())
                with zipfile.ZipFile(io.BytesIO(js_xlsx_bytes), "r") as zf_js:
                    self.assertIsNone(zf_js.testzip())
                wb_js = openpyxl.load_workbook(io.BytesIO(js_xlsx_bytes))
                self.assertEqual(wb_js.sheetnames, ["跨环境库级比对报告"])
                js_vals = list(wb_js.active.iter_rows(min_row=1, values_only=True))
                self.assertEqual(js_vals[0], ("序号", "模式", "表名"))
                self.assertEqual(js_vals[1], (1, "main", "t_saved_s"))
                self.assertEqual(js_vals[2], (2, "main", "t_same_unpaired"))

                cross_dom_probe = (
                    "class Node{}\n"
                    "function makeNode(tag){const n=new Node();Object.assign(n,{tagName:String(tag).toUpperCase(),children:[],style:{},dataset:{},_ev:{},className:'',type:'',placeholder:'',value:'',hidden:false,appendChild(c){this.children.push(c);return c;},removeChild(c){const i=this.children.indexOf(c);if(i>=0)this.children.splice(i,1);return c;},remove(){},click(){this.dispatchEvent({type:'click'});},get firstChild(){return this.children[0]||null;},replaceChildren(...a){this.children=a;},addEventListener(e,f){(this._ev[e]||(this._ev[e]=[])).push(f);},dispatchEvent(ev){if(!ev.target)ev.target=this;ev.currentTarget=this;(this._ev[ev.type]||[]).forEach(f=>f(ev));},setAttribute(k,v){this[k]=v;},getAttribute(k){return this[k];},querySelector(sel){const c=sel[0]==='.'?sel.slice(1):null;let f=null;const walk=x=>{if(f)return;if(c&&(x.className||'').split(/\\s+/).includes(c)){f=x;return;}(x.children||[]).forEach(walk);};walk(this);return f;},closest(){return null;},focus(){}});return n;}\n"
                    "const txtOf=n=>(n.textContent||'')+(n.children||[]).map(txtOf).join(' ');\n"
                    "const findAll=(n,p,o=[])=>{if(p(n))o.push(n);(n.children||[]).forEach(c=>findAll(c,p,o));return o;};\n"
                    "global.Node=Node;\n"
                    "const _els={};const root=makeNode('div');root.id='app-root';_els['app-root']=root;\n"
                    "const dataEl=makeNode('script');dataEl.id='report-data';dataEl.textContent=" + json.dumps(m_json.group(1)) + ";_els['report-data']=dataEl;\n"
                    "global.window={matchMedia:()=>({matches:false})};\n"
                    "global.document={documentElement:makeNode('html'),body:makeNode('body'),createElement:makeNode,createTextNode:t=>Object.assign(new Node(),{nodeType:3,textContent:t}),getElementById:id=>_els[id]||null};\n"
                    "global.URL={createObjectURL:()=>'blob:0',revokeObjectURL(){}};global.Blob=class{constructor(p){this._b=Buffer.concat(p.map(x=>Buffer.from(x)));}};\n"
                    + app_js
                    + "\nconst inputs=[];const findInputs=x=>{if(x.tagName==='INPUT')inputs.push(x);(x.children||[]).forEach(findInputs);};findInputs(root);\n"
                    + "if(!inputs.length) throw new Error('missing cross-env search input');\n"
                    + "const inp=inputs[0];inp.value='saved';inp.dispatchEvent({type:'input'});\n"
                    + "const inputs2=[];const findInputs2=x=>{if(x.tagName==='INPUT')inputs2.push(x);(x.children||[]).forEach(findInputs2);};findInputs2(root);\n"
                    + "if(inputs2[0]!==inp) throw new Error('cross-env input recreated on search');\n"
                    + "const filterBtn=findAll(root,n=>n.tagName==='BUTTON'&&txtOf(n).includes('导出当前筛选'))[0];\n"
                    + "if(!filterBtn||filterBtn.hidden) throw new Error('cross pairs filter btn should be visible');\n"
                    + "const soloTab=findAll(root,n=>n.tagName==='BUTTON'&&txtOf(n).includes('单侧独有表'))[0];\n"
                    + "soloTab.click();\n"
                    + "if(!filterBtn.hidden) throw new Error('stale pairs filter leaked onto solo tab');\n"
                    + "const soloOnlyPayload=JSON.parse(dataEl.textContent);\n"
                    + "soloOnlyPayload.pairs=[];soloOnlyPayload.recommended_pairings=[];soloOnlyPayload.warnings=['w1'];\n"
                    + "const root2=makeNode('div');_els['app-root']=root2;dataEl.textContent=JSON.stringify(soloOnlyPayload);\n"
                )
                cross_dom_probe += (
                    app_js
                    + "\nconst activeTabs=findAll(root2,n=>n.tagName==='BUTTON'&&(n.className||'').includes('is-active'));\n"
                    + "if(!activeTabs.length||!txtOf(activeTabs[0]).includes('单侧独有表')) throw new Error('expected solo initial tab');\n"
                    + "const warnTab=findAll(root2,n=>n.tagName==='BUTTON'&&txtOf(n).includes('采集告警'))[0];\n"
                    + "warnTab.click();\n"
                    + "const fBtn2=findAll(root2,n=>n.tagName==='BUTTON'&&txtOf(n).includes('导出当前筛选'))[0];\n"
                    + "if(!fBtn2.hidden) throw new Error('filter btn should be hidden on warnings tab');\n"
                )
                self._run_node_probe(node_bin, tmp, "cross_dom_probe.cjs", cross_dom_probe)

    def test_cross_compat_pair_search_and_report_columns(self) -> None:
        """端到端验证：跨库长度/精度包络、类型转换判定、/pairs/search 字段级检索及报告列展示."""
        with tempfile.TemporaryDirectory() as tmp:
            src_db = os.path.join(tmp, "src_compat.db")
            tgt_db = os.path.join(tmp, "tgt_compat.db")

            with contextlib.closing(sqlite3.connect(src_db)) as sc:
                sc.executescript(
                    """
                    CREATE TABLE ods_acct (
                        cust_name VARCHAR(100),
                        open_dt VARCHAR(20),
                        bal_amt DECIMAL(18,2),
                        unmapped_src_phone VARCHAR(30)
                    );
                    CREATE TABLE ods_txn (
                        txn_id VARCHAR(32),
                        txn_amt DECIMAL(12,2)
                    );
                    """
                )
            with contextlib.closing(sqlite3.connect(tgt_db)) as tc:
                tc.executescript(
                    """
                    CREATE TABLE dwd_acct (
                        cust_name VARCHAR(50),
                        open_dt DATE,
                        bal_amt DECIMAL(10,2),
                        unmapped_tgt_email VARCHAR(80)
                    );
                    CREATE TABLE dwd_txn (
                        txn_id VARCHAR(64),
                        txn_amt DECIMAL(18,4)
                    );
                    """
                )

            app = create_app(db_path=os.path.join(tmp, "state.db"))
            ctx = app.state.platform_ctx
            client = TestClient(app)

            src_cid = client.post(
                "/api/platform/connections",
                json={"name": "源兼容库", "db_type": "SQLITE", "sqlite_path": src_db, "auto_refresh_metadata": True},
            ).json()["connection"]["connection_id"]
            tgt_cid = client.post(
                "/api/platform/connections",
                json={"name": "目标兼容库", "db_type": "SQLITE", "sqlite_path": tgt_db, "auto_refresh_metadata": True},
            ).json()["connection"]["connection_id"]

            # 预热物理字段缓存，确保 meta_columns 内包含未保存映射的物理字段 unmapped_src_phone / unmapped_tgt_email
            ctx.metadata_hub.get_table_metadata(src_cid, "main", "ods_acct")
            ctx.metadata_hub.get_table_metadata(tgt_cid, "main", "dwd_acct")

            for code, cn, abbr, dws_t in (
                ("S_NAME", "客户名称", "cust_name", "VARCHAR(100)"),
                ("S_DATE", "开户日期", "open_dt", "DATE"),
                ("S_AMT", "账户余额", "bal_amt", "DECIMAL(18,2)"),
                ("S_TXN", "交易流水号", "txn_id", "VARCHAR(32)"),
            ):
                ctx.standard_catalog.upsert_item(
                    {"std_code": code, "cn_name": cn, "en_abbr": abbr, "type_dws": dws_t}
                )

            client.post("/api/modules/cross_comparator/bind-role", json={"role": "source", "connection_id": src_cid})
            client.post("/api/modules/cross_comparator/bind-role", json={"role": "target", "connection_id": tgt_cid})

            self.assertEqual(
                client.post(
                    "/api/modules/cross_comparator/pairings/save",
                    json={
                        "std_table_key": "acct_pair",
                        "source_schema": "main",
                        "source_table": "ods_acct",
                        "target_schema": "main",
                        "target_table": "dwd_acct",
                        "pairings": [
                            {"source_col": "cust_name", "target_col": "cust_name", "source_std_code": "S_NAME", "target_std_code": "S_NAME"},
                            {"source_col": "open_dt", "target_col": "open_dt", "source_std_code": "S_DATE", "target_std_code": "S_DATE"},
                            {"source_col": "bal_amt", "target_col": "bal_amt", "source_std_code": "S_AMT", "target_std_code": "S_AMT"},
                        ],
                    },
                ).status_code,
                200,
            )
            self.assertEqual(
                client.post(
                    "/api/modules/cross_comparator/pairings/save",
                    json={
                        "std_table_key": "txn_pair",
                        "source_schema": "main",
                        "source_table": "ods_txn",
                        "target_schema": "main",
                        "target_table": "dwd_txn",
                        "pairings": [
                            {"source_col": "txn_id", "target_col": "txn_id", "source_std_code": "S_TXN", "target_std_code": "S_TXN"},
                        ],
                    },
                ).status_code,
                200,
            )

            # 1. 验证 /compare-pair 返回精确的双维兼容性字段与汇总统计
            cmp_res = client.get("/api/modules/cross_comparator/compare-pair?table_key=acct_pair").json()
            self.assertTrue(cmp_res["ok"])
            comp = cmp_res["active_comparison"]
            self.assertEqual(comp["bookmark_summary"]["capacity_insufficient"], 2)
            self.assertEqual(comp["bookmark_summary"]["capacity_risk"], 1)
            self.assertEqual(comp["bookmark_summary"]["type_conversion"], 1)

            rows_by_col = {
                (r["source_col"]["column_name"] if r.get("source_col") else ""): r
                for r in comp["dual_rows"]
            }
            self.assertEqual(rows_by_col["cust_name"]["cross_compat"]["capacity_status"], "INSUFFICIENT")
            self.assertIn("100→50", rows_by_col["cust_name"]["cross_compat"]["capacity_label"])
            self.assertFalse(rows_by_col["cust_name"]["cross_compat"]["has_type_conversion"])

            self.assertTrue(rows_by_col["open_dt"]["cross_compat"]["has_type_conversion"])
            self.assertEqual(rows_by_col["open_dt"]["cross_compat"]["type_conv_status"], "CAST_REQUIRED")
            self.assertIn("字符→日期", rows_by_col["open_dt"]["cross_compat"]["type_conv_label"])
            self.assertEqual(rows_by_col["open_dt"]["cross_compat"]["capacity_status"], "RISK")

            self.assertEqual(rows_by_col["bal_amt"]["cross_compat"]["capacity_status"], "INSUFFICIENT")
            self.assertIn("整数位 16→8位", rows_by_col["bal_amt"]["cross_compat"]["capacity_label"])

            # 2. 验证 list_cross_tables 聚合字段与 /pairs/search 接口（按表名、已保存字段、缓存物理字段检索）
            ov_tables = cmp_res["tables"]
            acct_tbl = next(t for t in ov_tables if t["std_table_key"] == "acct_pair")
            self.assertIn("cust_name", acct_tbl["source_cols_text"])
            self.assertIn("bal_amt", acct_tbl["target_cols_text"])

            s_by_src_col = client.get("/api/modules/cross_comparator/pairs/search?keyword=open_dt").json()
            self.assertEqual(s_by_src_col["total"], 1)
            self.assertEqual(s_by_src_col["items"][0]["std_table_key"], "acct_pair")
            self.assertIn("open_dt", s_by_src_col["items"][0]["matched_source_cols"])
            self.assertIn("open_dt", s_by_src_col["items"][0]["matched_target_cols"])

            s_by_meta_col = client.get("/api/modules/cross_comparator/pairs/search?keyword=unmapped_src_phone").json()
            self.assertEqual(s_by_meta_col["total"], 1)
            self.assertEqual(s_by_meta_col["items"][0]["std_table_key"], "acct_pair")
            self.assertIn("unmapped_src_phone", s_by_meta_col["items"][0]["matched_source_cols"])

            s_by_tgt_meta = client.get("/api/modules/cross_comparator/pairs/search?keyword=unmapped_tgt_email").json()
            self.assertEqual(s_by_tgt_meta["total"], 1)
            self.assertIn("unmapped_tgt_email", s_by_tgt_meta["items"][0]["matched_target_cols"])

            s_by_tbl = client.get("/api/modules/cross_comparator/pairs/search?keyword=dwd_txn").json()
            self.assertEqual(s_by_tbl["total"], 1)
            self.assertEqual(s_by_tbl["items"][0]["std_table_key"], "txn_pair")

            # 3. 验证单 Sheet 库级 Excel、三方绑定 Excel 与离线 HTML 均包含两个新增字段及统计
            rep_xlsx = client.get("/api/modules/cross_comparator/report.xlsx").content
            wb = openpyxl.load_workbook(io.BytesIO(rep_xlsx))
            ws = wb.active
            hdrs = list(ws.iter_rows(min_row=1, max_row=1, values_only=True))[0]
            self.assertEqual(hdrs[21], "目标长度/精度包络")
            self.assertEqual(hdrs[22], "是否涉及类型转换")
            self.assertEqual(hdrs[23], "差异与诊断详情")
            data_rows = list(ws.iter_rows(min_row=2, values_only=True))
            open_dt_row = next(r for r in data_rows if r[4] == "ods_acct" and r[5] == "open_dt")
            self.assertIn("需核验", open_dt_row[21])
            self.assertIn("字符→日期", open_dt_row[22])
            cust_row = next(r for r in data_rows if r[4] == "ods_acct" and r[5] == "cust_name")
            self.assertIn("100→50", cust_row[21])
            self.assertEqual(cust_row[22], "否")

            legacy_xlsx = client.get("/api/modules/cross_comparator/bindings/export.xlsx?table_key=acct_pair").content
            wb_l = openpyxl.load_workbook(io.BytesIO(legacy_xlsx))
            hdrs_l = list(wb_l.active.iter_rows(min_row=1, max_row=1, values_only=True))[0]
            self.assertIn("目标长度/精度包络", hdrs_l)
            self.assertIn("是否涉及类型转换", hdrs_l)

            rep_html = client.get("/api/modules/cross_comparator/report.html").text
            m_json = re.search(
                r'<script id="report-data" type="application/json">(.*?)</script>',
                rep_html,
                re.DOTALL,
            )
            self.assertIsNotNone(m_json)
            payload = json.loads(m_json.group(1))
            self.assertEqual(payload["aggregate"]["capacity_insufficient_cols"], 2)
            self.assertEqual(payload["aggregate"]["capacity_risk_cols"], 1)
            self.assertEqual(payload["aggregate"]["type_conversion_cols"], 1)
            self.assertEqual(payload["excel_headers"][21], "目标长度/精度包络")
            self.assertEqual(payload["excel_headers"][22], "是否涉及类型转换")

            # 4. 前端静态与 Node 校验：type_compat.js 与后端判定一致、可搜索选择器保留持久化节点且零 XSS
            static_dir = resolve_static_dir()
            with open(os.path.join(static_dir, "js", "views", "cross_comparator_view.js"), "r", encoding="utf-8") as f:
                cross_js = f.read()
            self.assertIn("cross-pair-picker", cross_js)
            self.assertIn("analyzeCrossColumnCompat", cross_js)
            self.assertIn("searchPairs", cross_js)

            node_bin = shutil.which("node")
            if node_bin:
                with open(os.path.join(static_dir, "js", "core", "type_compat.js"), "r", encoding="utf-8") as f:
                    tc_js = f.read()
                tc_cjs = tc_js.replace("export function ", "function ") + "\n" + (
                    "const r1 = analyzeCrossColumnCompat('VARCHAR(20)', 'DATE');\n"
                    "if (!r1.has_type_conversion || r1.type_conv_status !== 'CAST_REQUIRED' || !r1.type_conv_label.includes('字符→日期')) throw new Error('bad r1');\n"
                    "const r2 = analyzeCrossColumnCompat('DECIMAL(18,2)', 'DECIMAL(10,2)');\n"
                    "if (r2.capacity_status !== 'INSUFFICIENT' || r2.has_type_conversion) throw new Error('bad r2');\n"
                    "const r3 = analyzeCrossColumnCompat('INT(11)', 'INTEGER', 'MYSQL', 'DWS');\n"
                    "if (r3.capacity_status !== 'CONTAINED' || r3.has_type_conversion) throw new Error('bad r3');\n"
                )
                self._run_node_probe(node_bin, tmp, "type_compat_probe.cjs", tc_cjs)

                scripts = re.findall(r"<script[^>]*>(.*?)</script>", rep_html, re.DOTALL)
                self.assertEqual(len(scripts), 2)
                off_app_js = scripts[1]
                off_probe = (
                    "class Node{}\n"
                    "function makeNode(tag){const n=new Node();Object.assign(n,{tagName:String(tag).toUpperCase(),children:[],style:{},dataset:{},_ev:{},className:'',type:'',placeholder:'',value:'',hidden:false,appendChild(c){this.children.push(c);return c;},removeChild(c){const i=this.children.indexOf(c);if(i>=0)this.children.splice(i,1);return c;},remove(){},click(){this.dispatchEvent({type:'click'});},get firstChild(){return this.children[0]||null;},replaceChildren(...a){this.children=a;},addEventListener(e,f){(this._ev[e]||(this._ev[e]=[])).push(f);},dispatchEvent(ev){if(!ev.target)ev.target=this;ev.currentTarget=this;(this._ev[ev.type]||[]).forEach(f=>f(ev));},setAttribute(k,v){this[k]=v;},getAttribute(k){return this[k];},querySelector(sel){const c=sel[0]==='.'?sel.slice(1):null;let f=null;const walk=x=>{if(f)return;if(c&&(x.className||'').split(/\\s+/).includes(c)){f=x;return;}(x.children||[]).forEach(walk);};walk(this);return f;},closest(){return null;},focus(){}});return n;}\n"
                    "const txtOf=n=>(n.textContent||'')+(n.children||[]).map(txtOf).join(' ');\n"
                    "const findAll=(n,p,o=[])=>{if(p(n))o.push(n);(n.children||[]).forEach(c=>findAll(c,p,o));return o;};\n"
                    "global.Node=Node;\n"
                    "const _els={};const root=makeNode('div');root.id='app-root';_els['app-root']=root;\n"
                    "const dataEl=makeNode('script');dataEl.id='report-data';dataEl.textContent=" + json.dumps(m_json.group(1)) + ";_els['report-data']=dataEl;\n"
                    "global.window={matchMedia:()=>({matches:false})};\n"
                    "global.document={documentElement:makeNode('html'),body:makeNode('body'),createElement:makeNode,createTextNode:t=>Object.assign(new Node(),{nodeType:3,textContent:t}),getElementById:id=>_els[id]||null};\n"
                    "const dlBlobs=[];global.URL={createObjectURL:b=>{dlBlobs.push(b);return 'blob:0';},revokeObjectURL(){}};global.Blob=class{constructor(p){this._buf=Buffer.concat(p.map(x=>Buffer.from(x)));}};\n"
                    + off_app_js
                    + "\nconst expBtn=findAll(root,n=>n.tagName==='BUTTON'&&txtOf(n).includes('导出全库 Excel'))[0];\n"
                    + "expBtn.click();\n"
                    + "if(!dlBlobs.length) throw new Error('missing js xlsx download');\n"
                    + "const inp=findAll(root,n=>n.tagName==='INPUT')[0];\n"
                    + "inp.value='open_dt';inp.dispatchEvent({type:'input'});\n"
                    + "const navItems=findAll(root,n=>n.tagName==='BUTTON'&&(n.className||'').includes('nav-item'));\n"
                    + "if(!navItems.some(b=>txtOf(b).includes('ods_acct'))) throw new Error('sidebar search did not match column open_dt');\n"
                    + "process.stdout.write(dlBlobs[0]._buf.toString('base64'));\n"
                )
                js_xlsx_b64 = self._run_node_probe(node_bin, tmp, "cross_compat_off_probe.cjs", off_probe)
                wb_off = openpyxl.load_workbook(io.BytesIO(base64.b64decode(js_xlsx_b64.strip())))
                off_vals = list(wb_off.active.iter_rows(min_row=1, values_only=True))
                self.assertEqual(len(off_vals[0]), 24)
                self.assertEqual(off_vals[0][21], "目标长度/精度包络")
                self.assertEqual(off_vals[0][22], "是否涉及类型转换")
                off_open_dt = next(r for r in off_vals[1:] if r[4] == "ods_acct" and r[5] == "open_dt")
                self.assertIn("字符→日期", off_open_dt[22])

    def test_cross_comparator_macos_layout_anti_overlap_and_filter_integrity(self) -> None:
        """验证跨环境比对 macOS 重设计防重叠网格契约、四套主题令牌同步及筛选态真实索引(realIdx)与保存完整性."""
        static_dir = resolve_static_dir()
        with open(os.path.join(static_dir, "css", "tokens.css"), "r", encoding="utf-8") as f:
            tokens_css = f.read()
        with open(os.path.join(static_dir, "css", "workbench.css"), "r", encoding="utf-8") as f:
            css_text = f.read()

        # 1. 四套主题块 (:root / prefers-color-scheme:dark / meta dark / meta light) 均须定义跨环境表面、滚动条与 macOS 弹出箭头令牌
        for tok_name in (
            "--cross-stage-bg",
            "--cross-track-bg",
            "--cross-card-bg",
            "--cross-card-shadow",
            "--scrollbar-thumb",
            "--scrollbar-track",
            "--mac-select-arrow",
        ):
            occurrences = re.findall(rf"{re.escape(tok_name)}\s*:", tokens_css)
            self.assertGreaterEqual(
                len(occurrences),
                4,
                f"{tok_name} must be defined across all 4 light/dark theme blocks in tokens.css",
            )

        # 2. CSS 防纵向挤压重叠、防横向裁切与表头像素级对齐契约
        ws_m = re.search(r"\.cross-five-workspace\s*\{([^}]*)\}", css_text)
        self.assertIsNotNone(ws_m)
        self.assertIn("minmax(0,", ws_m.group(1))

        pane_m = re.search(r"\.cross-matrix-pane\s*\{([^}]*)\}", css_text)
        self.assertIsNotNone(pane_m)
        self.assertNotIn("flex-direction: column", pane_m.group(1))
        self.assertNotIn("scrollbar-gutter: stable", pane_m.group(1))
        self.assertIn("overflow-y: auto", pane_m.group(1))

        cand_s_m = re.search(r"\.cross-cand-search\s*\{([^}]*)\}", css_text)
        filt_b_m = re.search(r"\.cross-center-filterbar\s*\{([^}]*)\}", css_text)
        self.assertIsNotNone(cand_s_m)
        self.assertIsNotNone(filt_b_m)
        self.assertIn("height: 40px", cand_s_m.group(1))
        self.assertIn("height: 40px", filt_b_m.group(1))
        self.assertIn("flex-wrap: nowrap", filt_b_m.group(1))
        self.assertIn("@media (max-width: 920px)", css_text)

        for grid_cls in (r"\.cross-matrix-list", r"\.cross-cand-list"):
            gm = re.search(rf"{grid_cls}\s*\{{([^}}]*)\}}", css_text)
            self.assertIsNotNone(gm)
            self.assertIn("grid-auto-rows: max-content", gm.group(1))
            self.assertIn("align-content: start", gm.group(1))

        row_m = re.search(r"\.cross-matrix-row\s*\{([^}]*)\}", css_text)
        self.assertIsNotNone(row_m)
        self.assertIn("var(--cross-matrix-cols)", row_m.group(1))
        self.assertIn("flex-shrink: 0", row_m.group(1))
        self.assertNotIn("min-height: 52px", row_m.group(1))

        hdr_m = re.search(r"\.cross-center-col-headers\s*\{([^}]*)\}", css_text)
        self.assertIsNotNone(hdr_m)
        self.assertIn("var(--cross-matrix-cols)", hdr_m.group(1))

        sticky_m = re.search(r"\.cross-center-sticky-top\s*\{([^}]*)\}", css_text)
        self.assertIsNotNone(sticky_m)
        self.assertIn("position: sticky", sticky_m.group(1))

        # macOS 弹出按钮样式、中性一致卡片边框、三列表头聚拢分隔与去除未选中红橙胶囊边框契约
        sel_m = re.search(r"select\.mac-input,\s*select\.input\s*\{([^}]*)\}", css_text)
        self.assertIsNotNone(sel_m)
        self.assertIn("appearance: none", sel_m.group(1))
        pop_sel_m = re.search(r"\.cross-popup-select-wrap\s*>\s*select\s*\{([^}]*)\}", css_text)
        self.assertIsNotNone(pop_sel_m)
        self.assertIn("appearance: none", pop_sel_m.group(1))
        self.assertNotIn(".cross-ep-table-select", css_text)
        self.assertNotIn("is-danger-hint", css_text)
        self.assertNotIn("is-warn-hint", css_text)

        unif_m = re.search(r"\.cross-std-card\.is-unified\s*\{([^}]*)\}", css_text)
        self.assertIsNotNone(unif_m)
        self.assertIn("border-color: var(--os-border)", unif_m.group(1))
        self.assertNotIn("--status-success", unif_m.group(1))

        center_hdr_cell_m = re.search(r"\.cross-center-col-headers\s+\.cross-col-head\s*\{([^}]*)\}", css_text)
        self.assertIsNotNone(center_hdr_cell_m)
        self.assertIn("justify-content: flex-start", center_hdr_cell_m.group(1))
        self.assertIn(".cross-center-col-headers .cross-col-head.is-center::before", css_text)

        # 类型胶囊使用块级容器确保长 SQL 类型真实省略号、五栏窄屏无第 5 列横向截断、选表浮层支持向上翻转防裁切及现代细滚动条
        type_pill_m = re.search(r"\.cross-type-pill\s*\{([^}]*)\}", css_text)
        self.assertIsNotNone(type_pill_m)
        self.assertIn("display: block", type_pill_m.group(1))
        self.assertNotIn("inline-flex", type_pill_m.group(1))
        self.assertIn(".cross-type-pill:only-child", css_text)
        self.assertIn(".cross-table-popover.is-flip-up", css_text)
        self.assertIn(".cross-env-strip.has-open-picker", css_text)
        self.assertIn(".cross-pair-input::-webkit-search-cancel-button", css_text)
        self.assertIn(".cross-matrix-row.is-dropzone-row.is-active-dropzone", css_text)
        ep_card_m = re.search(r"\.cross-endpoint-card\s*\{([^}]*)\}", css_text)
        self.assertIsNotNone(ep_card_m)
        self.assertIn("justify-content: flex-start", ep_card_m.group(1))
        self.assertIn("@supports (scrollbar-color: auto)", css_text)
        five_inner_m = re.search(r"\.cross-five-inner\s*\{([^}]*)\}", css_text)
        self.assertIsNotNone(five_inner_m)
        self.assertNotIn("min-width: 980px", five_inner_m.group(1))

        # 3. Node.js 真实加载 CrossComparatorView：验证筛选胶囊、IME 安全搜索输入与筛选态下 realIdx 操作及全量保存不丢行
        import pathlib

        node_bin = shutil.which("node")
        if node_bin:
            with tempfile.TemporaryDirectory() as tmp:
                view_url = pathlib.Path(static_dir, "js", "views", "cross_comparator_view.js").as_uri()
                probe_mjs = f"""
class Node {{}}
class MockElement extends Node {{
  constructor(tag) {{
    super();
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.style = {{}};
    this.dataset = {{}};
    this._ev = {{}};
    this._txt = "";
    this.className = "";
    this.value = "";
    this.hidden = false;
    const self = this;
    this.classList = {{
      add(...cs) {{
        const cur = new Set((self.className || "").split(/\\s+/).filter(Boolean));
        cs.forEach(c => cur.add(c));
        self.className = [...cur].join(" ");
      }},
      remove(...cs) {{
        const cur = new Set((self.className || "").split(/\\s+/).filter(Boolean));
        cs.forEach(c => cur.delete(c));
        self.className = [...cur].join(" ");
      }},
      contains(c) {{
        return (self.className || "").split(/\\s+/).includes(c);
      }},
      toggle(c, force) {{
        const cur = new Set((self.className || "").split(/\\s+/).filter(Boolean));
        const shouldAdd = force !== undefined ? Boolean(force) : !cur.has(c);
        if (shouldAdd) cur.add(c);
        else cur.delete(c);
        self.className = [...cur].join(" ");
        return shouldAdd;
      }},
    }};
  }}
  get textContent() {{
    return this._txt + (this.children || []).map(c => c.textContent || "").join("");
  }}
  set textContent(v) {{
    this._txt = String(v ?? "");
    this.children = [];
  }}
  appendChild(c) {{ this.children.push(c); return c; }}
  replaceChildren(...kids) {{ this.children = kids.filter(Boolean); }}
  addEventListener(e, fn) {{ (this._ev[e] || (this._ev[e] = [])).push(fn); }}
  removeEventListener(e, fn) {{ this._ev[e] = (this._ev[e] || []).filter(x => x !== fn); }}
  dispatchEvent(ev) {{
    if (!ev.target) ev.target = this;
    ev.currentTarget = this;
    if (!ev.stopPropagation) ev.stopPropagation = () => {{}};
    if (!ev.preventDefault) ev.preventDefault = () => {{}};
    (this._ev[ev.type] || []).forEach(fn => fn(ev));
  }}
  click() {{ this.dispatchEvent({{ type: "click" }}); }}
  setAttribute(k, v) {{ this[k] = String(v); }}
  contains(other) {{
    if (this === other) return true;
    return (this.children || []).some(c => c && c.contains && c.contains(other));
  }}
  focus() {{ globalThis.document.activeElement = this; }}
  blur() {{ if (globalThis.document.activeElement === this) globalThis.document.activeElement = null; }}
  remove() {{}}
}}
const makeNode = (tag) => new MockElement(tag);
const rawSetTimeout = globalThis.setTimeout;
const unrefTimeout = (fn, ms) => {{ const t = rawSetTimeout(fn, ms); t?.unref?.(); return t; }};
globalThis.setTimeout = unrefTimeout;
const toastRoot = makeNode("div");
globalThis.Node = Node;
globalThis.window = {{ matchMedia: () => ({{ matches: false }}), setTimeout: unrefTimeout, clearTimeout }};
const _docEv = {{}};
globalThis.document = {{
  activeElement: null,
  documentElement: makeNode("html"),
  head: makeNode("head"),
  body: makeNode("body"),
  createElement: makeNode,
  createElementNS: (_ns, tag) => makeNode(tag),
  createTextNode: (t) => {{ const tn = new MockElement("#text"); tn._txt = String(t ?? ""); return tn; }},
  addEventListener(e, fn) {{ (_docEv[e] || (_docEv[e] = [])).push(fn); }},
  removeEventListener(e, fn) {{ _docEv[e] = (_docEv[e] || []).filter(x => x !== fn); }},
  dispatchEvent(ev) {{ (_docEv[ev.type] || []).forEach(fn => fn(ev)); }},
  querySelector: () => null,
  getElementById: (id) => id === "toast-root" ? toastRoot : null,
}};

let savedPayload = null;
let lastCompareUrl = "";
globalThis.fetch = async (url, opts = {{}}) => {{
  if (String(url).includes("/compare-pair")) {{
    lastCompareUrl = String(url);
    const bodyObj = {{ ok: true, active_table_key: "", tables: [], active_comparison: mockComp("ods_ledger_121", "t_d", "ods") }};
    return {{
      ok: true,
      status: 200,
      headers: {{ get: () => "application/json" }},
      json: async () => bodyObj,
      text: async () => JSON.stringify(bodyObj),
    }};
  }}
  if (String(url).includes("/pairings/save")) {{
    savedPayload = JSON.parse(opts.body);
    const bodyObj = {{ ok: true, message: "saved", active_table_key: savedPayload.std_table_key, tables: [], active_comparison: mockComp("t_a", "t_b") }};
    return {{
      ok: true,
      status: 200,
      headers: {{ get: () => "application/json" }},
      json: async () => bodyObj,
      text: async () => JSON.stringify(bodyObj),
    }};
  }}
  const defObj = {{ ok: true, items: [] }};
  return {{
    ok: true,
    status: 200,
    headers: {{ get: () => "application/json" }},
    json: async () => defObj,
    text: async () => JSON.stringify(defObj),
  }};
}};

function mockComp(sTbl, tTbl, sSch = "main") {{
  return {{
    table_binding: {{ source_schema: sSch, source_table: sTbl, target_schema: "main", target_table: tTbl }},
    source_panel: {{ schema_name: sSch, table_name: sTbl, penetrated_base_tables: [sSch + ".base_" + sTbl], columns: [{{ column_name: "cand_s1", data_type: "VARCHAR(20)", ordinal_position: 9 }}] }},
    target_panel: {{ schema_name: "main", table_name: tTbl, penetrated_base_tables: [], columns: [{{ column_name: "cand_t1", data_type: "VARCHAR(20)", ordinal_position: 9 }}] }},
    dual_rows: [
      {{
        row_id: "r0",
        source_col: {{ column_name: "ok_col", data_type: "VARCHAR(20)", column_comment: "正常列" }},
        target_col: {{ column_name: "ok_col", data_type: "VARCHAR(50)", column_comment: "正常列" }},
        source_std_code: "S_OK",
        target_std_code: "S_OK",
        source_std: {{ std_code: "S_OK", cn_name: "正常标准", en_abbr: "OK_COL", resolved_type: "VARCHAR(50)" }},
        target_std: {{ std_code: "S_OK", cn_name: "正常标准", en_abbr: "OK_COL", resolved_type: "VARCHAR(50)" }},
        target_compliance: {{ status: "COMPLIANT" }},
        target_needs_migration: false,
      }},
      {{
        row_id: "r1",
        source_col: {{ column_name: "diff_col", data_type: "VARCHAR(30)" }},
        target_col: {{ column_name: "diff_col", data_type: "VARCHAR(30)" }},
        source_std_code: "S_D1",
        target_std_code: "S_D2",
        source_std: {{ std_code: "S_D1", cn_name: "源标准", en_abbr: "D1" }},
        target_std: {{ std_code: "S_D2", cn_name: "目标标准", en_abbr: "D2" }},
        target_compliance: {{ status: "NON_COMPLIANT" }},
        target_needs_migration: true,
      }},
      {{
        row_id: "r2",
        source_col: {{ column_name: "risk_col", data_type: "VARCHAR(100)", column_comment: "超长源列" }},
        target_col: {{ column_name: "risk_col", data_type: "VARCHAR(20)", column_comment: "超短目标列" }},
        source_std_code: "S_RISK",
        target_std_code: "S_RISK",
        source_std: {{ std_code: "S_RISK", cn_name: "风险标准", en_abbr: "RISK_COL", resolved_type: "VARCHAR(100)" }},
        target_std: {{ std_code: "S_RISK", cn_name: "风险标准", en_abbr: "RISK_COL", resolved_type: "VARCHAR(100)" }},
        target_compliance: {{ status: "NON_COMPLIANT" }},
        target_needs_migration: true,
      }},
    ],
  }};
}}

const {{ CrossComparatorView }} = await import({json.dumps(view_url)});
const view = new CrossComparatorView();
view._applyComparisonResponse({{
  ok: true,
  active_table_key: "pair_ab",
  tables: [{{ std_table_key: "pair_ab", source_table: "t_a", target_table: "t_b", column_count: 3 }}],
  source_connection: {{ connection_id: "c1", name: "Src", db_type: "DWS", configured: true, tables: [] }},
  target_connection: {{ connection_id: "c2", name: "Tgt", db_type: "DWS", configured: true, tables: [] }},
  active_comparison: mockComp("t_a", "t_b"),
}});

const findAll = (n, pred, out = []) => {{
  if (pred(n)) out.push(n);
  (n.children || []).forEach(c => findAll(c, pred, out));
  return out;
}};

// 1) IME 安全：中栏搜索框输入时不得重建 input 节点
const searchBefore = view.matrixSearchInput;
searchBefore.value = "risk_col";
searchBefore.dispatchEvent({{ type: "input" }});
if (view.matrixSearchInput !== searchBefore) throw new Error("matrixSearchInput recreated");
const rowsAfterSearch = findAll(view.matrixListMount, x => (x.className || "").includes("cross-matrix-row") && !(x.className || "").includes("is-dropzone-row"));
if (rowsAfterSearch.length !== 1) throw new Error("expected 1 row on search, got " + rowsAfterSearch.length);
searchBefore.value = "";
searchBefore.dispatchEvent({{ type: "input" }});

// 2) 筛选「位长/精度不足」时仅展示 r2 (realIdx=2)，此时保存必须仍保留全部 3 行 + 2 个待选字段，绝不丢失隐藏行
const capPill = findAll(view.root, x => x.tagName === "BUTTON" && x.textContent.includes("位长/精度不足"))[0];
if (!capPill) throw new Error("missing capacity filter pill");
capPill.click();
if (view.matrixFilter !== "CAPACITY_RISK") throw new Error("filter state mismatch");
const filteredRows = findAll(view.matrixListMount, x => (x.className || "").includes("cross-matrix-row") && !(x.className || "").includes("is-dropzone-row"));
if (filteredRows.length !== 1) throw new Error("expected 1 capacity risk row");

await view.saveCurrentPairings(false);
if (!savedPayload || savedPayload.pairings.length !== 5) {{
  throw new Error("save under active filter dropped rows: " + JSON.stringify(savedPayload?.pairings) + " | toast=" + toastRoot.textContent);
}}

// 3) 在筛选态下解绑唯一可见行的目标列，必须精确解绑 centerRows[2] (risk_col) 而非 centerRows[0] (ok_col)
view.matrixFilter = "CAPACITY_RISK";
view.render();
const visRows2 = findAll(view.matrixListMount, x => (x.className || "").includes("cross-matrix-row") && !(x.className || "").includes("is-dropzone-row"));
const removeBtns = findAll(visRows2[0], x => x.tagName === "BUTTON" && (x.className || "").includes("cross-chip-remove"));
// removeBtns: [source ×, center split ×, target ×]
removeBtns[removeBtns.length - 1].click();
if (!view.centerRows[0].target_col || view.centerRows[0].target_col.column_name !== "ok_col") {{
  throw new Error("wrong row mutated under filter! row 0 was touched");
}}
if (view.centerRows[2].target_col !== null) {{
  throw new Error("expected centerRows[2].target_col to be unbound");
}}

// 4) 滚动容器节点恒定与 scrollTop 保持 + Escape 取消点选待选字段
const paneRef = view.matrixPaneEl;
const wsRef = view.workspaceEl;
paneRef.scrollTop = 360;
view.srcCandidateListMount.scrollTop = 140;
const candCard0 = findAll(view.srcCandidateListMount, x => (x.className || "").includes("cross-cand-card"))[0];
candCard0.click();
if (!view.selectedCandidate || view.matrixPaneEl !== paneRef || view.workspaceEl !== wsRef) {{
  throw new Error("scroll container recreated on candidate click");
}}
if (paneRef.scrollTop !== 360 || view.srcCandidateListMount.scrollTop !== 140) {{
  throw new Error("scrollTop lost on candidate click");
}}
globalThis.document.dispatchEvent({{ type: "keydown", key: "Escape" }});
if (view.selectedCandidate !== null) {{
  throw new Error("Escape did not clear selectedCandidate");
}}

// 5) 筛选态下绑定新标准若被当前筛选隐藏，自动切回 ALL 展示新行，绝不让字段凭空消失
view.matrixFilter = "SPLIT_DIFF";
view.matrixKeyword = "diff_col";
view.matrixSearchInput.value = "diff_col";
view.render();
const takenCand = view._takeCandidate("source", "cand_s1");
view._commitNewStandardBinding("source", takenCand, {{ std_code: "S_NEW", cn_name: "新绑标准", en_abbr: "CAND_S1", type_dws: "VARCHAR(20)" }});
if (view.matrixFilter !== "ALL" || view.matrixKeyword !== "") {{
  throw new Error("active filter was not auto-reset to reveal newly bound row");
}}

// 6) 拖拽已绑字段跨行换绑（removeFromRowIdx < targetRowIdx 触发 splice 时仍精准落位且重算残留行）
// 当前最后一行为仅含 source_col=cand_s1 的单侧行，而 r2 (idx=2) 为仅含 source_col=risk_col 的单侧行
// 将 idx=2 的 source_col 拖入最后一行的 target 侧不匹配，改为测试同侧从单侧行 r2 拖入另一单侧行
const tgtTaken = view._takeCandidate("target", "cand_t1");
view._commitNewStandardBinding("target", tgtTaken, {{ std_code: "S_TGT_SOLO", cn_name: "目标单侧", en_abbr: "CAND_T1", type_dws: "VARCHAR(20)" }});
const srcSoloIdx = view.centerRows.findIndex(r => r.source_col?.column_name === "risk_col" && !r.target_col);
const tgtSoloIdx = view.centerRows.findIndex(r => !r.source_col && r.target_col?.column_name === "cand_t1");
if (srcSoloIdx === -1 || tgtSoloIdx === -1 || !(srcSoloIdx < tgtSoloIdx)) {{
  throw new Error("unexpected solo row indices: " + srcSoloIdx + ", " + tgtSoloIdx);
}}
view.dragPayload = {{ kind: "bound", side: "source", colName: "risk_col", rowIdx: srcSoloIdx }};
view._handleDropOnCenterTarget(tgtSoloIdx, "source");
const mergedRow = view.centerRows.find(r => r.target_col?.column_name === "cand_t1");
if (!mergedRow || mergedRow.source_col?.column_name !== "risk_col" || mergedRow.bookmark_state !== "UNIFIED") {{
  throw new Error("cross-row bound drop splice corrupted target row: " + JSON.stringify(mergedRow));
}}

// 7) 切换到另一对表时自动重置筛选器与滚动位置，避免新表空白困惑
const manySrcTables = Array.from({{ length: 180 }}, (_, i) => ({{
  schema_name: "ods",
  table_name: "ods_ledger_" + String(i).padStart(3, "0"),
  object_type: i % 5 === 0 ? "VIEW" : "TABLE",
  table_comment: "台账表_" + i,
}}));
paneRef.scrollTop = 280;
view._applyComparisonResponse({{
  ok: true,
  active_table_key: "pair_cd",
  tables: [],
  source_connection: {{ connection_id: "c1", name: "Src", db_type: "DWS", configured: true, tables: manySrcTables }},
  target_connection: {{ connection_id: "c2", name: "Tgt", db_type: "DWS", configured: true, tables: [] }},
  active_comparison: mockComp("t_c", "t_d"),
}}, {{ mergeBrief: false }});
if (view.matrixFilter !== "ALL" || view.matrixKeyword !== "" || paneRef.scrollTop !== 0) {{
  throw new Error("switching table pair did not reset matrixFilter and scrollTop");
}}

// 8) 正常兼容行 (ok_col) 不得渲染冗余三层 .cross-compat-tags 底栏，而风险行 (risk_col) 仅渲染有效风险徽标且不含「无转换」噪音
const allVisRows = findAll(view.matrixListMount, x => (x.className || "").includes("cross-matrix-row") && !(x.className || "").includes("is-dropzone-row"));
const okCompatTags = findAll(allVisRows[0], x => (x.className || "").includes("cross-compat-tags"));
if (okCompatTags.length !== 0) {{
  throw new Error("benign row should not render noisy 3rd-tier .cross-compat-tags");
}}
const riskCompatTags = findAll(allVisRows[2], x => (x.className || "").includes("cross-compat-tags"));
if (riskCompatTags.length !== 1 || !riskCompatTags[0].textContent.includes("100→20") || riskCompatTags[0].textContent.includes("无转换")) {{
  throw new Error("unexpected risk compat tags: " + (riskCompatTags[0]?.textContent || "missing"));
}}

// 9) 双端 Schema/Table <input> 与 <select> 节点持久化，聚焦输入期间触发 render / Escape 绝不重建节点或丢失输入焦点
const srcSchRef = view.srcSchemaInput;
const srcTblRef = view.srcTableInput;
const tgtSchRef = view.tgtSchemaInput;
const tgtTblRef = view.tgtTableInput;
const srcConnRef = view.srcConnSelect;
const candForEsc = findAll(view.srcCandidateListMount, x => (x.className || "").includes("cross-cand-card"))[0];
candForEsc.click();
srcTblRef.focus();
srcTblRef.value = "t_c_composing_ime";
srcTblRef.dispatchEvent({{ type: "input" }});
globalThis.document.dispatchEvent({{ type: "keydown", key: "Escape" }});
if (
  view.srcSchemaInput !== srcSchRef ||
  view.srcTableInput !== srcTblRef ||
  view.tgtSchemaInput !== tgtSchRef ||
  view.tgtTableInput !== tgtTblRef ||
  view.srcConnSelect !== srcConnRef
) {{
  throw new Error("endpoint inputs/selects were recreated on render()");
}}
if (globalThis.document.activeElement !== srcTblRef || srcTblRef.value !== "t_c_composing_ime") {{
  throw new Error("focused endpoint input lost focus or IME value on render()");
}}
srcTblRef.blur();

// 10) 可搜索 macOS 选表浮层 (180 张表截断保护 + 关键字实时过滤 + Escape 仅关浮层不误清待选字段 + 键盘选表触发比对)
candForEsc.click();
if (!view.selectedCandidate) throw new Error("expected selectedCandidate before opening table picker");
const srcQuickBtn = view.epControls.source.quickBtn;
if (!srcQuickBtn.textContent.includes("180")) {{
  throw new Error("expected quickBtn count 180, got " + srcQuickBtn.textContent);
}}
srcQuickBtn.click();
if (!view.epControls.source.pickerOpen || view.epControls.source.popoverEl.hidden) {{
  throw new Error("source table popover did not open");
}}
const initialOpts = findAll(view.epControls.source.pickerListEl, x => x.tagName === "BUTTON" && x.classList.contains("cross-table-option"));
if (initialOpts.length !== 150 || view.epControls.source.pickerFootEl.hidden) {{
  throw new Error("expected 150 capped options with footer notice for 180-table schema, got " + initialOpts.length);
}}
// Escape 关闭选表浮层并归还焦点，且保留之前选中的待选字段卡片
globalThis.document.dispatchEvent({{ type: "keydown", key: "Escape" }});
if (view.epControls.source.pickerOpen || !view.selectedCandidate) {{
  throw new Error("Escape while table picker open failed or cleared selectedCandidate");
}}
// 重新打开并搜索 "ledger_12" -> 先模拟中文输入法组合态 (isComposing / keyCode=229) 不误关浮层不误触发选表 -> ArrowDown -> Enter 选中 ods.ods_ledger_121
srcQuickBtn.click();
const tblSearchInp = view.epControls.source.pickerSearchInput;
tblSearchInp.value = "ledger_12";
tblSearchInp.dispatchEvent({{ type: "input" }});
const searchedOpts = findAll(view.epControls.source.pickerListEl, x => x.tagName === "BUTTON" && x.classList.contains("cross-table-option"));
if (searchedOpts.length !== 10) {{
  throw new Error("expected 10 filtered tables for ledger_12, got " + searchedOpts.length);
}}
lastCompareUrl = "";
tblSearchInp.dispatchEvent({{ type: "keydown", key: "Enter", isComposing: true, keyCode: 229 }});
tblSearchInp.dispatchEvent({{ type: "keydown", key: "Escape", isComposing: true, keyCode: 229 }});
tblSearchInp.dispatchEvent({{ type: "keydown", key: "ArrowDown", isComposing: true, keyCode: 229 }});
if (!view.epControls.source.pickerOpen || lastCompareUrl !== "" || view.epControls.source.pickerHighlightIdx !== 0) {{
  throw new Error("IME composing keydown prematurely hijacked table picker");
}}
tblSearchInp.dispatchEvent({{ type: "keydown", key: "ArrowDown" }});
tblSearchInp.dispatchEvent({{ type: "keydown", key: "Enter" }});
await new Promise(r => rawSetTimeout(r, 20));
if (!lastCompareUrl.includes("ods_ledger_121") || view.srcSchemaInput.value !== "ods" || view.srcTableInput.value !== "ods_ledger_121") {{
  throw new Error("keyboard selection in table popover did not load ods.ods_ledger_121: " + lastCompareUrl);
}}

// 11) 当表名框粘贴或输入 schema.table (如 mart_core.dws_acct_sum) 且 Schema 框已有旧值 ("ods") 时，必须自动覆盖为新 Schema
lastCompareUrl = "";
view.srcSchemaInput.value = "ods";
view.srcSchemaInput.dispatchEvent({{ type: "input" }});
view.srcTableInput.value = "mart_core.dws_acct_sum";
view.srcTableInput.dispatchEvent({{ type: "input" }});
view.srcTableInput.dispatchEvent({{ type: "keydown", key: "Enter" }});
await new Promise(r => rawSetTimeout(r, 20));
if (!lastCompareUrl.includes("source_schema=mart_core") || !lastCompareUrl.includes("source_table=dws_acct_sum")) {{
  throw new Error("explicit schema.table in tableInput kept stale schema: " + lastCompareUrl);
}}

// 12) 超矮窗口堆叠态下打开底部目标库选表浮层：当下方空间不足而上方空间充足时自动向上翻转 (.is-flip-up)、提升 .cross-env-strip 层级 (.has-open-picker) 并钳制 maxHeight
view.root.getBoundingClientRect = () => ({{ top: 70, bottom: 430, left: 0, right: 840 }});
view.epControls.target.bodyEl.getBoundingClientRect = () => ({{ top: 295, bottom: 320, left: 10, right: 820 }});
view.epControls.target.quickBtn.click();
if (
  !view.epControls.target.popoverEl.classList.contains("is-flip-up") ||
  !view.epControls.target.popoverEl.style.maxHeight ||
  !view.envStripMount.classList.contains("has-open-picker")
) {{
  throw new Error("expected target table popover to flip upward with has-open-picker and clamped maxHeight on short viewport");
}}
view._closeAllTablePickers();
if (view.envStripMount.classList.contains("has-open-picker")) {{
  throw new Error("expected has-open-picker to clear after closing table pickers");
}}

// 13) 已保存表对浮层 (.cross-pair-popover)：打开后按 Escape 或点击外部 (pointerdown 早于 blur) 均须恢复已选表对标题且不误清待选字段
view.overview.tables = [
  {{ std_table_key: "pair_cd", source_table: "t_c", target_table: "t_d", column_count: 3 }},
  {{ std_table_key: "pair_ef", source_table: "t_e", target_table: "t_f", column_count: 2 }},
];
view.activeTableKey = "pair_cd";
view._syncPairPickerDisplay();
if (view.pairSearchInput.value !== "t_c ↔ t_d" || !view.pairSearchInput.classList.contains("has-selection")) {{
  throw new Error("expected initial pairSearchInput display 't_c ↔ t_d', got " + view.pairSearchInput.value);
}}
const candForPairEsc = findAll(view.srcCandidateListMount, x => (x.className || "").includes("cross-cand-card"))[0];
candForPairEsc.click();
if (!view.selectedCandidate) throw new Error("expected selectedCandidate before pairPicker Escape test");
view.pairSearchInput.focus();
view._openPairPicker();
if (view.pairSearchInput.value !== "") throw new Error("expected blank search input while pairPicker open");
view.pairSearchInput.dispatchEvent({{ type: "keydown", key: "Escape" }});
if (view.pairPickerOpen || !view.selectedCandidate || view.pairSearchInput.value !== "t_c ↔ t_d" || !view.pairSearchInput.classList.contains("has-selection")) {{
  throw new Error("Escape on focused pairSearchInput failed to restore active pair label: val=" + view.pairSearchInput.value);
}}
view.pairSearchInput.focus();
view._openPairPicker();
// 模拟真实浏览器 pointerdown 早于 blur 触发（点击外部空白处时 activeElement 仍为 pairSearchInput）
globalThis.document.dispatchEvent({{ type: "pointerdown", target: view.workspaceEl }});
if (view.pairPickerOpen || view.pairSearchInput.value !== "t_c ↔ t_d" || !view.pairSearchInput.classList.contains("has-selection")) {{
  throw new Error("Outside pointerdown failed to restore active pair label: val=" + view.pairSearchInput.value);
}}
view._openPairPicker();
view.pairSearchInput.blur();
globalThis.document.dispatchEvent({{ type: "keydown", key: "Escape" }});
if (view.pairPickerOpen || !view.selectedCandidate || view.pairSearchInput.value !== "t_c ↔ t_d") {{
  throw new Error("Document Escape while pairPickerOpen failed or cleared selectedCandidate");
}}

// 14) 拖拽态吸底「+ 绑定新标准」激活与长表上下边缘自动滚屏 (dragover auto-scroll)
view.selectedCandidate = null;
view.render();
const dragCandCard = findAll(view.srcCandidateListMount, x => (x.className || "").includes("cross-cand-card"))[0];
dragCandCard.dispatchEvent({{ type: "dragstart", dataTransfer: {{ setData() {{}} }} }});
if (
  !view.workspaceEl.classList.contains("is-field-dragging") ||
  !view._dropzoneRowEl.classList.contains("is-active-dropzone") ||
  !view._dropzoneLabelEl.textContent.includes("松开为")
) {{
  throw new Error("dragstart did not activate sticky dropzone state");
}}
view.stickyTopEl.offsetHeight = 72;
view.matrixPaneEl.scrollHeight = 2400;
view.matrixPaneEl.clientHeight = 500;
view.matrixPaneEl.scrollTop = 200;
view.matrixPaneEl.getBoundingClientRect = () => ({{ top: 100, bottom: 600, height: 500 }});
view._lastDragScrollTs = 0;
view.matrixPaneEl.dispatchEvent({{ type: "dragover", clientY: 590 }});
if (!(view.matrixPaneEl.scrollTop > 200)) {{
  throw new Error("dragover near bottom edge did not scroll down: " + view.matrixPaneEl.scrollTop);
}}
const scrolledDownTop = view.matrixPaneEl.scrollTop;
view._lastDragScrollTs = 0;
view.matrixPaneEl.dispatchEvent({{ type: "dragover", clientY: 165 }});
if (!(view.matrixPaneEl.scrollTop < scrolledDownTop)) {{
  throw new Error("dragover near sticky header top edge did not scroll up: " + view.matrixPaneEl.scrollTop);
}}
dragCandCard.dispatchEvent({{ type: "dragend" }});
if (view.workspaceEl.classList.contains("is-field-dragging") || view._dropzoneRowEl.classList.contains("is-active-dropzone")) {{
  throw new Error("dragend did not clean up sticky dropzone state");
}}

// 15) Spotlight / 上下文切换外部变更 activeTableKey 后调用 ensureLoaded(false) 必须拉取新表对而非残留旧表列
lastCompareUrl = "";
view.overview.active_table_key = "pair_cd";
view.dirty = false;
view.activeTableKey = "pair_ef";
await view.ensureLoaded(false);
if (!lastCompareUrl.includes("table_key=pair_ef")) {{
  throw new Error("ensureLoaded(false) ignored updated activeTableKey: " + lastCompareUrl);
}}

view.destroy();
"""
                self._run_node_probe(node_bin, tmp, "cross_macos_probe.mjs", probe_mjs)

    def test_global_persistent_migration_queue_perf_and_sql_preview(self) -> None:
        """端到端验证全局多表/多连接贯标队列累积、零远端重连、单行移除、单条 SQL 预览及前端防重绘收敛."""
        from core.platform.models import ColumnMeta, TableMeta
        from modules.standard_migrator.service import StandardMigratorService

        with tempfile.TemporaryDirectory() as tmp:
            db_state = os.path.join(tmp, "global_queue.db")
            sqlite1 = os.path.join(tmp, "db_one.sqlite")
            sqlite2 = os.path.join(tmp, "db_two.sqlite")
            for p in (sqlite1, sqlite2):
                with contextlib.closing(sqlite3.connect(p)) as conn:
                    conn.execute("CREATE TABLE t_init (id INTEGER)")
                    conn.commit()

            app = create_app(db_path=db_state)
            client = TestClient(app)
            ctx = app.state.platform_ctx

            ctx.connection_hub.save_profile(
                {"connection_id": "c1", "name": "核心库一", "db_type": "SQLITE", "sqlite_path": sqlite1}
            )
            ctx.connection_hub.save_profile(
                {"connection_id": "c2", "name": "集市库二", "db_type": "MYSQL", "host": "127.0.0.1", "dbname": "dw_mart", "user": "u"}
            )
            ctx.store.save_table_meta(
                "c1",
                TableMeta(
                    schema_name="main",
                    table_name="t_a",
                    columns=[
                        ColumnMeta(1, "old_c1", "VARCHAR(32)", column_comment="旧注释1"),
                        ColumnMeta(2, "cust_name", "VARCHAR(64)", column_comment="旧客户名称"),
                    ],
                ),
            )
            ctx.store.save_table_meta(
                "c1",
                TableMeta(
                    schema_name="main",
                    table_name="t_b",
                    columns=[ColumnMeta(1, "acct_no", "VARCHAR(16)", column_comment="旧账号")],
                ),
            )
            ctx.store.save_table_meta(
                "c2",
                TableMeta(
                    schema_name="dw_mart",
                    table_name="t_c",
                    columns=[ColumnMeta(1, "amt_val", "DECIMAL(18,2)", column_comment="旧金额")],
                ),
            )

            ctx.standard_catalog.upsert_item(
                {
                    "std_code": "STD_RENAME",
                    "cn_name": "标准客户编码",
                    "en_abbr": "std_c1",
                    "type_dws": "VARCHAR(64)",
                    "type_mysql": "VARCHAR(64)",
                }
            )
            ctx.standard_catalog.upsert_item(
                {
                    "std_code": "STD_COMMENT",
                    "cn_name": "客户姓名",
                    "en_abbr": "cust_name",
                    "type_dws": "VARCHAR(64)",
                    "type_mysql": "VARCHAR(64)",
                }
            )
            ctx.standard_catalog.upsert_item(
                {
                    "std_code": "STD_ACCT",
                    "cn_name": "标准账号",
                    "en_abbr": "acct_id",
                    "type_dws": "VARCHAR(32)",
                }
            )
            ctx.standard_catalog.upsert_item(
                {
                    "std_code": "STD_AMT",
                    "cn_name": "交易金额",
                    "en_abbr": "amt_val",
                    "type_dws": "DECIMAL(18,2)",
                    "type_mysql": "DECIMAL(18,2)",
                }
            )

            ctx.standard_catalog.bulk_save_field_bindings(
                "c1",
                [
                    {"schema_name": "main", "table_name": "t_a", "column_name": "old_c1", "std_code": "STD_RENAME"},
                    {"schema_name": "main", "table_name": "t_a", "column_name": "cust_name", "std_code": "STD_COMMENT"},
                    {"schema_name": "main", "table_name": "t_b", "column_name": "acct_no", "std_code": "STD_ACCT"},
                ],
            )
            ctx.standard_catalog.bulk_save_field_bindings(
                "c2",
                [
                    {"schema_name": "dw_mart", "table_name": "t_c", "column_name": "amt_val", "std_code": "STD_AMT"},
                ],
            )

            # 1) stage-migration 严禁调用 sync_items 打开远端连接，且默认 append=True 跨表/跨库累积
            with mock.patch.object(
                StandardMigratorService,
                "sync_items",
                side_effect=AssertionError("stage-migration must not call sync_items"),
            ):
                r_a = client.post(
                    "/api/modules/standard_migrator/bindings/stage-migration",
                    json={"connection_id": "c1", "schema_name": "main", "table_name": "t_a"},
                )
                self.assertEqual(r_a.status_code, 200, r_a.text)
                self.assertEqual(len(r_a.json()["items"]), 2)

                r_b = client.post(
                    "/api/modules/standard_migrator/bindings/stage-migration",
                    json={"connection_id": "c1", "schema_name": "main", "table_name": "t_b"},
                )
                self.assertEqual(r_b.status_code, 200, r_b.text)
                self.assertEqual(len(r_b.json()["items"]), 3)

                r_c = client.post(
                    "/api/modules/standard_migrator/bindings/stage-migration",
                    json={"connection_id": "c2", "schema_name": "dw_mart", "table_name": "t_c"},
                )
                self.assertEqual(r_c.status_code, 200, r_c.text)
                items_after_c = r_c.json()["items"]
                self.assertEqual(len(items_after_c), 4)
                self.assertEqual(
                    {(it["connection_id"], it["table_name"], it["old_col_name"]) for it in items_after_c},
                    {
                        ("c1", "t_a", "old_c1"),
                        ("c1", "t_a", "cust_name"),
                        ("c1", "t_b", "acct_no"),
                        ("c2", "t_c", "amt_val"),
                    },
                )

                # 2) 同一表重复纳入幂等更新而非重复追加
                r_dup = client.post(
                    "/api/modules/standard_migrator/bindings/stage-migration",
                    json={"connection_id": "c1", "schema_name": "main", "table_name": "t_a"},
                )
                self.assertEqual(r_dup.status_code, 200, r_dup.text)
                self.assertEqual(len(r_dup.json()["items"]), 4)

            # 3) 单条 SQL 预览：仅注释差异返回干净注释 DDL 且 needs_rebuild=False；MySQL 仅注释差异返回 MODIFY COLUMN
            comment_it = next(
                it for it in r_dup.json()["items"] if it["table_name"] == "t_a" and it["old_col_name"] == "cust_name"
            )
            sql_res = client.get(f"/api/modules/standard_migrator/items/{comment_it['id']}/sql")
            self.assertEqual(sql_res.status_code, 200, sql_res.text)
            sq_j = sql_res.json()
            self.assertTrue(sq_j["is_comment_only"])
            self.assertFalse(sq_j["needs_rebuild"])
            self.assertEqual(sq_j["strategy"], "DIRECT_ALTER")
            self.assertNotIn("RENAME COLUMN", sq_j["sql_preview"])

            mysql_it = next(it for it in r_dup.json()["items"] if it["connection_id"] == "c2")
            ms_res = client.get(f"/api/modules/standard_migrator/items/{mysql_it['id']}/sql")
            self.assertEqual(ms_res.status_code, 200, ms_res.text)
            ms_j = ms_res.json()
            self.assertEqual(ms_j["dialect"], "MYSQL")
            self.assertTrue(ms_j["is_comment_only"])
            self.assertIn("MODIFY COLUMN `amt_val`", ms_j["sql_preview"])
            self.assertIn("COMMENT '交易金额'", ms_j["sql_preview"])

            # 4) delete-items 精准移出单条队列项，不影响其他表/连接任务
            del_res = client.post(
                "/api/modules/standard_migrator/checklist/delete-items",
                json={"item_ids": [comment_it["id"]]},
            )
            self.assertEqual(del_res.status_code, 200, del_res.text)
            del_j = del_res.json()
            self.assertEqual(del_j["deleted_count"], 1)
            remaining_ids = {it["id"] for it in del_j["items"]}
            self.assertEqual(len(remaining_ids), 3)
            self.assertNotIn(comment_it["id"], remaining_ids)

            # 5) 静态前端 UX 收敛与防整表重绘守卫
            repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            with open(os.path.join(repo_root, "static", "js", "views", "standard_migrator_view.js"), "r", encoding="utf-8") as f:
                sm_js = f.read()
            self.assertIn("纳入贯标", sm_js)
            self.assertIn("openItemSqlPreviewModal", sm_js)
            self.assertNotIn("重建贯标", sm_js)
            self.assertNotIn("生成贯标", sm_js)

            with open(os.path.join(repo_root, "static", "js", "ui", "data_grid.js"), "r", encoding="utf-8") as f:
                dg_js = f.read()
            self.assertIn("_syncSelectionDom", dg_js)
            # 确保全文件 this.render() 仅出现在 constructor / setData / 列头排序 onClick 中，复选框 onChange 不整表重绘
            self.assertEqual(dg_js.count("this.render()"), 3)
            master_blk = dg_js.split("masterCb = el(", 1)[1].split("this._masterCb = masterCb", 1)[0]
            self.assertIn("this._syncSelectionDom()", master_blk)
            self.assertNotIn("this.render()", master_blk)
            row_blk = dg_js.split("rowCb = el(", 1)[1].split("cells.push(el(\"td\", {}, rowCb))", 1)[0]
            self.assertIn("this._syncSelectionDom()", row_blk)
            self.assertNotIn("this.render()", row_blk)

    def test_migrator_execution_migrates_bindings_and_prunes_stale_stats(self) -> None:
        """验证 StandardMigratorService 执行改名贯标后自动迁移字段绑标、重刷元信息并消除残留僵尸 6/8 统计."""
        from core.platform.models import ColumnMeta, TableMeta
        from modules.standard_migrator.service import StandardMigratorService

        with tempfile.TemporaryDirectory() as tmpdir:
            ctx = PlatformContext(private_root=tmpdir, legacy_data_dir="")
            prof = ctx.connection_hub.save_profile(
                {
                    "connection_id": "conn_dws_exec",
                    "name": "DemoDWS",
                    "db_type": "DWS",
                    "host": "127.0.0.1",
                    "port": 15432,
                    "dbname": "qiming_dws",
                    "default_schema": "dwd_bank",
                }
            )
            ctx.standard_catalog.upsert_item(
                {
                    "std_code": "QM_ACCT_001",
                    "cn_name": "新主账号",
                    "en_abbr": "acct_no",
                    "type_dws": "VARCHAR(32)",
                }
            )
            ctx.standard_catalog.upsert_item(
                {
                    "std_code": "QM_ACCT_002",
                    "cn_name": "历史老账号",
                    "en_abbr": "acct_legacy_no",
                    "type_dws": "VARCHAR(32)",
                }
            )

            # 改名前物理列与绑定
            ctx.store.save_table_meta(
                prof.connection_id,
                TableMeta(
                    schema_name="dwd_bank",
                    table_name="dwd_acct_swap_demo",
                    columns=[
                        ColumnMeta(column_name="acct_code", data_type="character varying(24)", column_comment="新主账号候选", ordinal_position=1),
                        ColumnMeta(column_name="acct_no", data_type="character varying(24)", column_comment="历史老账号", ordinal_position=2),
                    ],
                ),
            )
            ctx.standard_catalog.upsert_field_bindings(
                prof.connection_id,
                [
                    {"schema_name": "dwd_bank", "table_name": "dwd_acct_swap_demo", "column_name": "acct_code", "std_code": "QM_ACCT_001"},
                    {"schema_name": "dwd_bank", "table_name": "dwd_acct_swap_demo", "column_name": "acct_no", "std_code": "QM_ACCT_002"},
                ],
            )
            ctx.store.replace_all_items(
                [
                    {
                        "connection_id": prof.connection_id,
                        "schema_name": "dwd_bank",
                        "table_name": "dwd_acct_swap_demo",
                        "old_col_name": "acct_no",
                        "old_col_type": "VARCHAR(24)",
                        "old_col_comment": "历史老账号",
                        "new_col_name": "acct_legacy_no",
                        "new_col_type": "VARCHAR(32)",
                        "new_col_comment": "历史老账号",
                        "status": "PENDING",
                        "strategy": "DIRECT_ALTER",
                    },
                    {
                        "connection_id": prof.connection_id,
                        "schema_name": "dwd_bank",
                        "table_name": "dwd_acct_swap_demo",
                        "old_col_name": "acct_code",
                        "old_col_type": "VARCHAR(24)",
                        "old_col_comment": "新主账号候选",
                        "new_col_name": "acct_no",
                        "new_col_type": "VARCHAR(32)",
                        "new_col_comment": "新主账号",
                        "status": "PENDING",
                        "strategy": "DIRECT_ALTER",
                    },
                ],
                "test_swap",
            )
            item_ids = [it["id"] for it in ctx.store.list_items()]

            # 模拟批处理执行完成并同步切换物理表元数据到新列名
            def _fake_batch_exec(item_ids: List[int], **_kw: Any) -> Dict[str, Any]:
                for iid in item_ids:
                    ctx.store.update_item_execution(
                        iid,
                        status="COMPLETED",
                        strategy="DIRECT_ALTER",
                        status_detail="已改名",
                        generated_sql="SELECT 1;",
                    )
                return {
                    "executed_count": len(item_ids),
                    "success_count": len(item_ids),
                    "failed_count": 0,
                    "rebuild_table_count": 0,
                    "direct_table_count": 1,
                    "message": "执行成功",
                }

            new_meta = TableMeta(
                schema_name="dwd_bank",
                table_name="dwd_acct_swap_demo",
                columns=[
                    ColumnMeta(column_name="acct_no", data_type="character varying(32)", column_comment="新主账号", ordinal_position=1),
                    ColumnMeta(column_name="acct_legacy_no", data_type="character varying(32)", column_comment="历史老账号", ordinal_position=2),
                ],
            )
            svc = StandardMigratorService(ctx)
            with mock.patch.object(svc, "_get_engine_for_connection") as m_eng:
                fake_eng = mock.MagicMock()
                fake_eng.execute_batch_items.side_effect = _fake_batch_exec
                m_eng.return_value = (fake_eng, prof)
                with mock.patch.object(ctx.connection_hub, "probe_session", return_value=mock.MagicMock()):
                    with mock.patch.object(ctx.metadata_hub, "_probe_single_table_on_conn", return_value=new_meta):
                        res = svc.execute_batch(item_ids)

            self.assertIn("table_stats_by_conn", res)
            st_map = res["table_stats_by_conn"][prof.connection_id]
            tbl_st = st_map["dwd_bank.dwd_acct_swap_demo"]
            self.assertEqual(tbl_st["bound_count"], 2)
            self.assertEqual(tbl_st["compliant_count"], 2)
            self.assertEqual(tbl_st["non_compliant_count"], 0)
            self.assertEqual(tbl_st["total_cols"], 2)

            binds = ctx.standard_catalog.get_table_field_bindings(
                prof.connection_id, "dwd_bank", "dwd_acct_swap_demo"
            )
            self.assertEqual(set(binds.keys()), {"acct_no", "acct_legacy_no"})
            self.assertNotIn("acct_code", binds)
            self.assertEqual(binds["acct_no"]["std_code"], "QM_ACCT_001")
            self.assertEqual(binds["acct_legacy_no"]["std_code"], "QM_ACCT_002")

    def test_single_db_report_schema_filter_and_only_bound_tables(self) -> None:
        """验证单库落标贯标报告支持 Schema 选择与表级仅含已绑标表（探查前剪枝+探查后兜底）."""
        import time
        from core.platform.models import ColumnMeta, SchemaMeta, TableMeta

        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(db_path=os.path.join(tmp, "state.db"))
            ctx = app.state.platform_ctx
            client = TestClient(app)

            p = ctx.connection_hub.save_profile(
                {
                    "connection_id": "c_multi_sch",
                    "name": "多Schema数仓",
                    "db_type": "DWS",
                    "host": "127.0.0.1",
                    "port": 8000,
                    "dbname": "dw",
                    "default_schema": "dwd",
                    "user": "u",
                    "password": "p",
                }
            )
            cid = p.connection_id

            ctx.standard_catalog.upsert_item(
                {"std_code": "S_CUST", "cn_name": "客户号", "en_abbr": "cust_id", "type_dws": "VARCHAR(32)"}
            )
            ctx.standard_catalog.upsert_item(
                {"std_code": "S_ORD", "cn_name": "订单号", "en_abbr": "ord_id", "type_dws": "VARCHAR(32)"}
            )

            ctx.store.save_catalog_snapshot(
                cid,
                schemas=[
                    SchemaMeta(schema_name="dwd", table_count=3, view_count=0),
                    SchemaMeta(schema_name="ods", table_count=2, view_count=0),
                    SchemaMeta(schema_name="empty_sch", table_count=1, view_count=0),
                ],
                tables=[
                    {"schema_name": "dwd", "table_name": "t_cust", "object_type": "TABLE"},
                    {"schema_name": "dwd", "table_name": "t_raw", "object_type": "TABLE"},
                    {"schema_name": "dwd", "table_name": "t_stale", "object_type": "TABLE"},
                    {"schema_name": "ods", "table_name": "t_ord", "object_type": "TABLE"},
                    {"schema_name": "ods", "table_name": "t_ods_raw", "object_type": "TABLE"},
                    {"schema_name": "empty_sch", "table_name": "t_none", "object_type": "TABLE"},
                ],
            )
            for sch, tbl, col_name, col_type in (
                ("dwd", "t_cust", "cust_id", "VARCHAR(32)"),
                ("dwd", "t_raw", "raw_id", "VARCHAR(16)"),
                ("dwd", "t_stale", "valid_col", "VARCHAR(16)"),
                ("ods", "t_ord", "ord_id", "VARCHAR(32)"),
                ("ods", "t_ods_raw", "x1", "VARCHAR(16)"),
                ("empty_sch", "t_none", "n1", "VARCHAR(16)"),
            ):
                ctx.store.save_table_meta(
                    cid,
                    TableMeta(
                        schema_name=sch,
                        table_name=tbl,
                        columns=[ColumnMeta(1, col_name, col_type)],
                    ),
                )
            with ctx.metadata_hub._neg_lock:
                ctx.metadata_hub._missing_table_cache[(cid, "dwd", "t_missing")] = time.monotonic()

            ctx.standard_catalog.upsert_field_bindings(
                cid,
                [
                    {"schema_name": "dwd", "table_name": "t_cust", "column_name": "cust_id", "std_code": "S_CUST"},
                    {"schema_name": "dwd", "table_name": "t_stale", "column_name": "deleted_ghost_col", "std_code": "S_CUST"},
                    {"schema_name": "dwd", "table_name": "t_missing", "column_name": "ghost_c", "std_code": "S_CUST"},
                    {"schema_name": "ods", "table_name": "t_ord", "column_name": "ord_id", "std_code": "S_ORD"},
                ],
            )
            ctx.store.replace_all_items(
                [
                    {
                        "connection_id": cid,
                        "schema_name": "dwd",
                        "table_name": "t_cust",
                        "old_col_name": "cust_id",
                        "old_col_type": "TEXT",
                        "old_col_comment": "",
                        "new_col_name": "cust_id",
                        "new_col_type": "VARCHAR(32)",
                        "new_col_comment": "客户号",
                    },
                    {
                        "connection_id": cid,
                        "schema_name": "ods",
                        "table_name": "t_ord",
                        "old_col_name": "ord_id",
                        "old_col_type": "TEXT",
                        "old_col_comment": "",
                        "new_col_name": "ord_id",
                        "new_col_type": "VARCHAR(32)",
                        "new_col_comment": "订单号",
                    },
                ],
                "multi_q.xlsx",
                preserve_history=False,
            )

            # 1. 默认导出 (only_bound_tables=True)：仅探查已绑标表，剪除探查后变 0 绑标的 t_stale，保留缺表 t_missing
            probed_1: List[Tuple[str, str]] = []
            orig_batch = ctx.metadata_hub.get_tables_metadata_batch

            def _spy_batch(c_id, targets, *args, **kwargs):
                for _s, _t in targets:
                    probed_1.append((str(_s).lower(), str(_t).lower()))
                return orig_batch(c_id, targets, *args, **kwargs)

            with mock.patch.object(ctx.metadata_hub, "get_tables_metadata_batch", side_effect=_spy_batch):
                html_def = client.get(f"/api/modules/standard_migrator/bindings/report.html?connection_id={cid}")
            self.assertEqual(html_def.status_code, 200, html_def.text)
            probed_names_1 = {t for _s, t in probed_1}
            self.assertNotIn("t_raw", probed_names_1)
            self.assertNotIn("t_ods_raw", probed_names_1)
            self.assertNotIn("t_none", probed_names_1)
            self.assertIn("t_stale", probed_names_1)

            m_json_1 = re.search(
                r'<script id="report-data" type="application/json">(.*?)</script>',
                html_def.text,
                re.DOTALL,
            )
            self.assertIsNotNone(m_json_1)
            p_def = json.loads(m_json_1.group(1))
            self.assertTrue(p_def["report_scope"]["only_bound_tables"])
            self.assertEqual(p_def["report_scope"]["selected_schemas"], [])
            self.assertEqual(p_def["report_scope"]["skipped_unbound_tables_count"], 4)
            self.assertEqual({t["table"]["table_name"] for t in p_def["tables"]}, {"t_cust", "t_ord", "t_missing"})

            xlsx_def = client.get(f"/api/modules/standard_migrator/bindings/report.xlsx?connection_id={cid}")
            self.assertEqual(xlsx_def.status_code, 200)
            wb_def = openpyxl.load_workbook(io.BytesIO(xlsx_def.content))
            tbls_xlsx_def = {r[2] for r in wb_def.active.iter_rows(min_row=2, values_only=True)}
            self.assertEqual(tbls_xlsx_def, {"t_cust", "t_ord", "t_missing"})

            # 2. 指定 schemas=dwd：仅探查并输出 dwd 已绑标表，队列项亦同步按 Schema 收敛
            probed_2: List[Tuple[str, str]] = []

            def _spy_batch_2(c_id, targets, *args, **kwargs):
                for _s, _t in targets:
                    probed_2.append((str(_s).lower(), str(_t).lower()))
                return orig_batch(c_id, targets, *args, **kwargs)

            with mock.patch.object(ctx.metadata_hub, "get_tables_metadata_batch", side_effect=_spy_batch_2):
                html_dwd = client.get(
                    f"/api/modules/standard_migrator/bindings/report.html?connection_id={cid}&schemas=dwd"
                )
            self.assertEqual(html_dwd.status_code, 200)
            self.assertNotIn(("ods", "t_ord"), probed_2)
            p_dwd = json.loads(
                re.search(r'<script id="report-data" type="application/json">(.*?)</script>', html_dwd.text, re.DOTALL).group(1)
            )
            self.assertEqual(p_dwd["report_scope"]["selected_schemas"], ["dwd"])
            self.assertEqual(p_dwd["report_scope"]["skipped_unbound_tables_count"], 2)
            self.assertEqual({t["table"]["table_name"] for t in p_dwd["tables"]}, {"t_cust", "t_missing"})
            self.assertEqual([it["schema_name"] for it in p_dwd["migration_items"]], ["dwd"])

            # 多选 schemas=dwd,ods
            html_both = client.get(
                f"/api/modules/standard_migrator/bindings/report.html?connection_id={cid}&schemas=dwd,ods"
            )
            self.assertEqual(html_both.status_code, 200)
            p_both = json.loads(
                re.search(r'<script id="report-data" type="application/json">(.*?)</script>', html_both.text, re.DOTALL).group(1)
            )
            self.assertEqual({t["table"]["table_name"] for t in p_both["tables"]}, {"t_cust", "t_missing", "t_ord"})

            # 3. schemas=dwd&only_bound_tables=false：含 dwd 下全部表且仍排除 ods/empty_sch
            html_dwd_all = client.get(
                f"/api/modules/standard_migrator/bindings/report.html?connection_id={cid}&schemas=dwd&only_bound_tables=false"
            )
            self.assertEqual(html_dwd_all.status_code, 200)
            p_dwd_all = json.loads(
                re.search(r'<script id="report-data" type="application/json">(.*?)</script>', html_dwd_all.text, re.DOTALL).group(1)
            )
            self.assertFalse(p_dwd_all["report_scope"]["only_bound_tables"])
            self.assertEqual(p_dwd_all["report_scope"]["skipped_unbound_tables_count"], 0)
            self.assertEqual(
                {t["table"]["table_name"] for t in p_dwd_all["tables"]},
                {"t_cust", "t_raw", "t_stale", "t_missing"},
            )

            # 4. 仅选择无绑标 Schema 且 only_bound_tables=true 返回 400
            err_res = client.get(
                f"/api/modules/standard_migrator/bindings/report.xlsx?connection_id={cid}&schemas=empty_sch"
            )
            self.assertEqual(err_res.status_code, 400)
            self.assertIn("empty_sch", err_res.json()["error"])

            # 5. 预填模板支持 schemas 过滤且保留未绑标物理表供补绑
            tpl_dwd = client.get(
                f"/api/modules/standard_migrator/bindings/template.xlsx?connection_id={cid}&scope=all&schemas=dwd"
            )
            self.assertEqual(tpl_dwd.status_code, 200)
            wb_tpl = openpyxl.load_workbook(io.BytesIO(tpl_dwd.content))
            tpl_tbls = {r[1] for r in wb_tpl["字段与数据标准对照"].iter_rows(min_row=2, values_only=True)}
            self.assertEqual(tpl_tbls, {"t_cust", "t_raw", "t_stale"})

    def test_cross_env_report_schema_filter_and_only_bound_tables(self) -> None:
        """验证跨环境库级比对报告支持两侧 Schema 筛选、仅含已绑标表默认剪枝及前端弹窗结构防线."""
        from core.platform.models import ColumnMeta, SchemaMeta, TableMeta

        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(db_path=os.path.join(tmp, "state.db"))
            ctx = app.state.platform_ctx
            client = TestClient(app)

            src_p = ctx.connection_hub.save_profile(
                {
                    "connection_id": "c_src_m",
                    "name": "源端多模式",
                    "db_type": "DWS",
                    "host": "127.0.0.1",
                    "port": 8000,
                    "dbname": "src",
                    "default_schema": "ods",
                    "user": "u",
                    "password": "p",
                }
            )
            tgt_p = ctx.connection_hub.save_profile(
                {
                    "connection_id": "c_tgt_m",
                    "name": "目标多模式",
                    "db_type": "DWS",
                    "host": "127.0.0.1",
                    "port": 8000,
                    "dbname": "tgt",
                    "default_schema": "dwd",
                    "user": "u",
                    "password": "p",
                }
            )
            ctx.standard_catalog.upsert_item(
                {"std_code": "S_1", "cn_name": "客户号", "en_abbr": "c1", "type_dws": "VARCHAR(32)"}
            )

            ctx.store.save_catalog_snapshot(
                src_p.connection_id,
                schemas=[
                    SchemaMeta(schema_name="ods", table_count=6, view_count=0),
                    SchemaMeta(schema_name="dm", table_count=1, view_count=0),
                ],
                tables=[
                    {"schema_name": "ods", "table_name": "src_a"},
                    {"schema_name": "ods", "table_name": "src_unbound_pair"},
                    {"schema_name": "ods", "table_name": "rec_bound"},
                    {"schema_name": "ods", "table_name": "rec_unbound"},
                    {"schema_name": "ods", "table_name": "solo_src_bound"},
                    {"schema_name": "ods", "table_name": "solo_src_unbound"},
                    {"schema_name": "dm", "table_name": "src_dm"},
                ],
            )
            for sch, tbl, col in (
                ("ods", "src_a", "c1"),
                ("ods", "src_unbound_pair", "u1"),
                ("ods", "rec_bound", "r1"),
                ("ods", "rec_unbound", "r2"),
                ("ods", "solo_src_bound", "s1"),
                ("ods", "solo_src_unbound", "s2"),
                ("dm", "src_dm", "d1"),
            ):
                ctx.store.save_table_meta(
                    src_p.connection_id,
                    TableMeta(schema_name=sch, table_name=tbl, columns=[ColumnMeta(1, col, "VARCHAR(32)")]),
                )

            ctx.store.save_catalog_snapshot(
                tgt_p.connection_id,
                schemas=[
                    SchemaMeta(schema_name="dwd", table_count=6, view_count=0),
                    SchemaMeta(schema_name="dm", table_count=1, view_count=0),
                ],
                tables=[
                    {"schema_name": "dwd", "table_name": "tgt_a"},
                    {"schema_name": "dwd", "table_name": "tgt_unbound_pair"},
                    {"schema_name": "dwd", "table_name": "rec_bound"},
                    {"schema_name": "dwd", "table_name": "rec_unbound"},
                    {"schema_name": "dwd", "table_name": "solo_tgt_bound"},
                    {"schema_name": "dwd", "table_name": "solo_tgt_unbound"},
                    {"schema_name": "dm", "table_name": "tgt_dm"},
                ],
            )
            for sch, tbl, col in (
                ("dwd", "tgt_a", "c1"),
                ("dwd", "tgt_unbound_pair", "u1"),
                ("dwd", "rec_bound", "r1"),
                ("dwd", "rec_unbound", "r2"),
                ("dwd", "solo_tgt_bound", "t1"),
                ("dwd", "solo_tgt_unbound", "t2"),
                ("dm", "tgt_dm", "d1"),
            ):
                ctx.store.save_table_meta(
                    tgt_p.connection_id,
                    TableMeta(schema_name=sch, table_name=tbl, columns=[ColumnMeta(1, col, "VARCHAR(32)")]),
                )

            ctx.standard_catalog.upsert_field_bindings(
                src_p.connection_id,
                [
                    {"schema_name": "ods", "table_name": "rec_bound", "column_name": "r1", "std_code": "S_1"},
                    {"schema_name": "ods", "table_name": "solo_src_bound", "column_name": "s1", "std_code": "S_1"},
                ],
            )
            ctx.standard_catalog.upsert_field_bindings(
                tgt_p.connection_id,
                [
                    {"schema_name": "dwd", "table_name": "solo_tgt_bound", "column_name": "t1", "std_code": "S_1"},
                ],
            )

            client.post("/api/modules/cross_comparator/bind-role", json={"role": "source", "connection_id": src_p.connection_id})
            client.post("/api/modules/cross_comparator/bind-role", json={"role": "target", "connection_id": tgt_p.connection_id})

            self.assertEqual(
                client.post(
                    "/api/modules/cross_comparator/pairings/save",
                    json={
                        "std_table_key": "pair_bound_ods_dwd",
                        "source_schema": "ods",
                        "source_table": "src_a",
                        "target_schema": "dwd",
                        "target_table": "tgt_a",
                        "pairings": [{"source_col": "c1", "target_col": "c1", "source_std_code": "S_1", "target_std_code": "S_1"}],
                    },
                ).status_code,
                200,
            )
            self.assertEqual(
                client.post(
                    "/api/modules/cross_comparator/pairings/save",
                    json={
                        "std_table_key": "pair_unbound_ods_dwd",
                        "source_schema": "ods",
                        "source_table": "src_unbound_pair",
                        "target_schema": "dwd",
                        "target_table": "tgt_unbound_pair",
                        "sync_to_field_bindings": False,
                        "pairings": [{"source_col": "u1", "target_col": "u1"}],
                    },
                ).status_code,
                200,
            )
            self.assertEqual(
                client.post(
                    "/api/modules/cross_comparator/pairings/save",
                    json={
                        "std_table_key": "pair_bound_dm",
                        "source_schema": "dm",
                        "source_table": "src_dm",
                        "target_schema": "dm",
                        "target_table": "tgt_dm",
                        "pairings": [{"source_col": "d1", "target_col": "d1", "source_std_code": "S_1", "target_std_code": "S_1"}],
                    },
                ).status_code,
                200,
            )

            # 1. 默认导出 (only_bound_tables=True)：零绑标表对不被探查，且推荐/单侧表仅保留含绑标者
            probed: List[Tuple[str, str]] = []
            orig_batch = ctx.metadata_hub.get_tables_metadata_batch

            def _spy_batch(c_id, targets, *args, **kwargs):
                for _s, _t in targets:
                    probed.append((c_id, str(_t).lower()))
                return orig_batch(c_id, targets, *args, **kwargs)

            with mock.patch.object(ctx.metadata_hub, "get_tables_metadata_batch", side_effect=_spy_batch):
                res_def = client.get("/api/modules/cross_comparator/report.html")
            self.assertEqual(res_def.status_code, 200, res_def.text)
            probed_tbls = {t for _c, t in probed}
            self.assertNotIn("src_unbound_pair", probed_tbls)
            self.assertNotIn("tgt_unbound_pair", probed_tbls)

            d_def = json.loads(
                re.search(r'<script id="report-data" type="application/json">(.*?)</script>', res_def.text, re.DOTALL).group(1)
            )
            self.assertTrue(d_def["report_scope"]["only_bound_tables"])
            self.assertEqual(d_def["report_scope"]["skipped_unbound_tables_count"], 4)
            self.assertEqual({p["table_binding"]["std_table_key"] for p in d_def["pairs"]}, {"pair_bound_ods_dwd", "pair_bound_dm"})
            self.assertEqual([r["table_name"] for r in d_def["recommended_pairings"]], ["rec_bound"])
            self.assertEqual([t["table_name"] for t in d_def["source_only_tables"]], ["solo_src_bound"])
            self.assertEqual([t["table_name"] for t in d_def["target_only_tables"]], ["solo_tgt_bound"])

            xlsx_def = client.get("/api/modules/cross_comparator/report.xlsx")
            self.assertEqual(xlsx_def.status_code, 200)
            wb_def = openpyxl.load_workbook(io.BytesIO(xlsx_def.content))
            keys_xlsx = {r[2] for r in wb_def.active.iter_rows(min_row=2, values_only=True)}
            self.assertNotIn("pair_unbound_ods_dwd", keys_xlsx)
            self.assertIn("pair_bound_ods_dwd", keys_xlsx)

            # 2. 按两侧 Schema 过滤：source_schemas=ods&target_schemas=dwd
            res_sch = client.get("/api/modules/cross_comparator/report.html?source_schemas=ods&target_schemas=dwd")
            self.assertEqual(res_sch.status_code, 200)
            d_sch = json.loads(
                re.search(r'<script id="report-data" type="application/json">(.*?)</script>', res_sch.text, re.DOTALL).group(1)
            )
            self.assertEqual(d_sch["report_scope"]["source_schemas"], ["ods"])
            self.assertEqual(d_sch["report_scope"]["target_schemas"], ["dwd"])
            self.assertEqual([p["table_binding"]["std_table_key"] for p in d_sch["pairs"]], ["pair_bound_ods_dwd"])
            self.assertEqual([r["table_name"] for r in d_sch["recommended_pairings"]], ["rec_bound"])

            # 非对称过滤：被过滤掉的已保存映射表 ods.src_a / dm.tgt_dm 不得被误判为 solo 表
            res_asym = client.get("/api/modules/cross_comparator/report.html?source_schemas=ods&target_schemas=dm")
            self.assertEqual(res_asym.status_code, 200)
            d_asym = json.loads(
                re.search(r'<script id="report-data" type="application/json">(.*?)</script>', res_asym.text, re.DOTALL).group(1)
            )
            self.assertEqual(d_asym["pairs"], [])
            self.assertEqual([t["table_name"] for t in d_asym["source_only_tables"]], ["rec_bound", "solo_src_bound"])
            self.assertNotIn("src_a", [t["table_name"] for t in d_asym["source_only_tables"]])
            self.assertEqual(d_asym["target_only_tables"], [])

            # 3. 取消勾选 only_bound_tables=false 保留零绑标表对与未配对表，仍受 Schema 限制
            res_all = client.get(
                "/api/modules/cross_comparator/report.html?source_schemas=ods&target_schemas=dwd&only_bound_tables=false"
            )
            self.assertEqual(res_all.status_code, 200)
            d_all = json.loads(
                re.search(r'<script id="report-data" type="application/json">(.*?)</script>', res_all.text, re.DOTALL).group(1)
            )
            self.assertFalse(d_all["report_scope"]["only_bound_tables"])
            self.assertEqual({p["table_binding"]["std_table_key"] for p in d_all["pairs"]}, {"pair_bound_ods_dwd", "pair_unbound_ods_dwd"})
            self.assertEqual({r["table_name"] for r in d_all["recommended_pairings"]}, {"rec_bound", "rec_unbound"})
            self.assertEqual({t["table_name"] for t in d_all["source_only_tables"]}, {"solo_src_bound", "solo_src_unbound"})
            self.assertEqual({t["table_name"] for t in d_all["target_only_tables"]}, {"solo_tgt_bound", "solo_tgt_unbound"})

            # 4. 前端弹窗与样式静态防线
            static_dir = resolve_static_dir()
            with open(os.path.join(static_dir, "js", "ui", "export_report_modal.js"), "r", encoding="utf-8") as f:
                exp_js = f.read()
            self.assertIn("filterGroups", exp_js)
            self.assertIn("getScopeSummary", exp_js)
            self.assertNotIn('"ok"', exp_js)
            for mod_rel in (
                os.path.join("js", "views", "standard_migrator", "modals.js"),
                os.path.join("js", "views", "cross_comparator", "modals.js"),
            ):
                with open(os.path.join(static_dir, mod_rel), "r", encoding="utf-8") as f:
                    m_txt = f.read()
                self.assertIn("onlyBoundTables", m_txt)
                self.assertIn("defaultChecked: true", m_txt)

    def test_partial_compliance_api_switch_format_and_offline_reports(self) -> None:
        """端到端验证 PARTIAL_COMPLIANT（部分落标）核验、切换落标标准转正、入队、离线报告及跨环境比对透传."""
        import openpyxl

        with tempfile.TemporaryDirectory() as tmpdir:
            src_sqlite = os.path.join(tmpdir, "src.db")
            tgt_sqlite = os.path.join(tmpdir, "tgt.db")
            with contextlib.closing(sqlite3.connect(src_sqlite)) as c:
                c.execute("CREATE TABLE ods_acct (acct_no VARCHAR(50), bad_col INT)")
                c.commit()
            with contextlib.closing(sqlite3.connect(tgt_sqlite)) as c:
                c.execute("CREATE TABLE dwd_acct (acct_no VARCHAR(40), bad_col INT)")
                c.commit()

            ctx = PlatformContext(
                db_path=os.path.join(tmpdir, "dataog_state.db"),
                drivers_dir=os.path.join(tmpdir, "drivers"),
                assets_dir=os.path.join(tmpdir, "assets"),
            )
            try:
                app = create_app(ctx=ctx)
                client = TestClient(app)

                ctx.standard_catalog.upsert_item(
                    {
                        "std_code": "STD_ACCT_01",
                        "cn_name": "账号",
                        "en_abbr": "ACCT_NO",
                        "type_dws": "NVARCHAR2(50)",
                        "type_oracle": "VARCHAR2(40)",
                        "type_mysql": "VARCHAR(20)",
                    }
                )
                ctx.standard_catalog.upsert_item(
                    {
                        "std_code": "STD_BAD_01",
                        "cn_name": "状态码",
                        "en_abbr": "STATUS_CD",
                        "type_dws": "CHAR(1)",
                        "type_oracle": "CHAR(1)",
                    }
                )

                src_cid = client.post(
                    "/api/platform/connections",
                    json={
                        "name": "源端库",
                        "driver_track": "NATIVE",
                        "db_type": "SQLITE",
                        "sqlite_path": src_sqlite,
                        "standard_format": "type_dws",
                        "auto_refresh_metadata": True,
                    },
                ).json()["connection"]["connection_id"]
                tgt_cid = client.post(
                    "/api/platform/connections",
                    json={
                        "name": "目标库",
                        "driver_track": "NATIVE",
                        "db_type": "SQLITE",
                        "sqlite_path": tgt_sqlite,
                        "standard_format": "type_dws",
                        "auto_refresh_metadata": True,
                    },
                ).json()["connection"]["connection_id"]

                r_save = client.post(
                    "/api/modules/standard_migrator/bindings/save",
                    json={
                        "connection_id": tgt_cid,
                        "format_profile": "type_dws",
                        "active_schema": "main",
                        "active_table": "dwd_acct",
                        "bindings": [
                            {"schema_name": "main", "table_name": "dwd_acct", "column_name": "acct_no", "std_code": "STD_ACCT_01"},
                            {"schema_name": "main", "table_name": "dwd_acct", "column_name": "bad_col", "std_code": "STD_BAD_01"},
                        ],
                    },
                ).json()
                self.assertTrue(r_save["ok"])
                self.assertEqual(r_save["summary"]["partial_compliant_cols"], 1)
                self.assertEqual(r_save["summary"]["non_compliant_cols"], 1)
                self.assertEqual(r_save["table_stats"]["main.dwd_acct"]["partial_compliant_count"], 1)

                cols = {c["column_name"]: c for c in r_save["columns"]}
                self.assertEqual(cols["acct_no"]["compliance_status"], "PARTIAL_COMPLIANT")
                self.assertEqual(cols["acct_no"]["compliance_label"], "部分落标")
                self.assertEqual(
                    [p["value"] for p in cols["acct_no"]["matched_alt_profiles"]],
                    ["type_oracle"],
                )
                self.assertEqual(cols["bad_col"]["compliance_status"], "NON_COMPLIANT")

                # 单库离线 Excel 与 HTML 报告正确呈现「部分落标」及命中的落标标准
                r_xlsx = client.get(
                    f"/api/modules/standard_migrator/bindings/report.xlsx?connection_id={tgt_cid}&format_profile=type_dws"
                )
                self.assertEqual(r_xlsx.status_code, 200)
                wb = openpyxl.load_workbook(io.BytesIO(r_xlsx.content))
                sheet_rows = list(wb.active.iter_rows(min_row=2, values_only=True))
                acct_row = next(row for row in sheet_rows if row[6] == "acct_no")
                self.assertEqual(acct_row[14], "部分落标")
                self.assertIn("Oracle物理类型(VARCHAR2(40))", acct_row[15])
                wb.close()

                r_html = client.get(
                    f"/api/modules/standard_migrator/bindings/report.html?connection_id={tgt_cid}&format_profile=type_dws"
                )
                self.assertEqual(r_html.status_code, 200)
                self.assertIn("PARTIAL_COMPLIANT", r_html.text)
                self.assertIn("部分落标", r_html.text)
                self.assertIn("Oracle物理类型", r_html.text)

                # PARTIAL_COMPLIANT 字段可正常纳入贯标队列向当前选择标准改造
                r_stage = client.post(
                    "/api/modules/standard_migrator/bindings/stage-migration",
                    json={
                        "connection_id": tgt_cid,
                        "schema_name": "main",
                        "table_name": "dwd_acct",
                        "column_names": ["acct_no"],
                        "format_profile": "type_dws",
                    },
                ).json()
                self.assertTrue(r_stage["ok"])
                self.assertEqual(r_stage["staged_count"], 1)
                self.assertEqual(r_stage["items"][0]["new_col_type"], "NVARCHAR2(50)")

                # 跨环境比对透传 target_compliance.status == PARTIAL_COMPLIANT 且离线报告正确输出
                client.post("/api/modules/cross_comparator/bind-role", json={"role": "source", "connection_id": src_cid, "auto_refresh": True})
                client.post("/api/modules/cross_comparator/bind-role", json={"role": "target", "connection_id": tgt_cid, "auto_refresh": True})
                client.post(
                    "/api/modules/cross_comparator/pairings/save",
                    json={
                        "std_table_key": "main.dwd_acct",
                        "source_schema": "main",
                        "source_table": "ods_acct",
                        "target_schema": "main",
                        "target_table": "dwd_acct",
                        "sync_to_field_bindings": False,
                        "pairings": [
                            {
                                "source_col": "acct_no",
                                "target_col": "acct_no",
                                "source_std_code": "STD_ACCT_01",
                                "target_std_code": "STD_ACCT_01",
                            }
                        ],
                    },
                )
                r_cross = client.get(
                    "/api/modules/cross_comparator/overview"
                    "?source_schema=main&source_table=ods_acct"
                    "&target_schema=main&target_table=dwd_acct"
                ).json()
                dual_by_tgt = {
                    (r["target_col"]["column_name"] if r["target_col"] else ""): r
                    for r in r_cross["active_comparison"]["dual_rows"]
                }
                self.assertEqual(dual_by_tgt["acct_no"]["target_compliance"]["status"], "PARTIAL_COMPLIANT")
                self.assertTrue(dual_by_tgt["acct_no"]["target_needs_migration"])

                r_cross_html = client.get("/api/modules/cross_comparator/report.html")
                self.assertEqual(r_cross_html.status_code, 200)
                self.assertIn("PARTIAL_COMPLIANT", r_cross_html.text)
                self.assertIn("部分落标", r_cross_html.text)

                # 切换目标库落标标准为 type_oracle 后，acct_no 自动脱离 PARTIAL_COMPLIANT
                client.put(
                    f"/api/platform/connections/{tgt_cid}/standard-format",
                    json={"standard_format": "type_oracle"},
                )
                r_after = client.get(
                    f"/api/modules/standard_migrator/bindings/table?connection_id={tgt_cid}&schema_name=main&table_name=dwd_acct"
                ).json()
                cols_after = {c["column_name"]: c for c in r_after["columns"]}
                self.assertEqual(cols_after["acct_no"]["compliance_status"], "COMMENT_ONLY")
                self.assertEqual(r_after["summary"]["partial_compliant_cols"], 0)
            finally:
                ctx.close()

    def test_standard_migrator_skip_compliant_auto_verify_and_schema_template(self) -> None:
        """验证落标绑定：跳过已落标字段入队、执行后立刻实时核验、以及 Schema 全量模板导出边界."""
        from core.platform.models import ColumnMeta, SchemaMeta, TableMeta
        from modules.standard_migrator.service import StandardMigratorService

        with tempfile.TemporaryDirectory() as tmpdir:
            ctx = PlatformContext(private_root=tmpdir, legacy_data_dir="")
            try:
                app = create_app(ctx=ctx)
                client = TestClient(app)

                prof = ctx.connection_hub.save_profile(
                    {
                        "connection_id": "c_dws_mig_ux",
                        "name": "测试数仓",
                        "db_type": "DWS",
                        "host": "127.0.0.1",
                        "port": 15432,
                        "dbname": "dw",
                        "default_schema": "dwd",
                    }
                )
                cid = prof.connection_id

                ctx.standard_catalog.upsert_item(
                    {
                        "std_code": "S_OK",
                        "cn_name": "已落标编号",
                        "en_abbr": "ok_col",
                        "type_dws": "VARCHAR(32)",
                    }
                )
                ctx.standard_catalog.upsert_item(
                    {
                        "std_code": "S_FIX",
                        "cn_name": "需改造字段",
                        "en_abbr": "fix_col",
                        "type_dws": "VARCHAR(64)",
                    }
                )

                ctx.store.save_catalog_snapshot(
                    cid,
                    schemas=[
                        SchemaMeta(schema_name="dwd", table_count=2, view_count=0),
                        SchemaMeta(schema_name="ods", table_count=1, view_count=0),
                        SchemaMeta(schema_name="empty_schema", table_count=0, view_count=0),
                    ],
                    tables=[
                        {"schema_name": "dwd", "table_name": "t_mix", "object_type": "TABLE"},
                        {"schema_name": "dwd", "table_name": "t_all_ok", "object_type": "TABLE"},
                        {"schema_name": "ods", "table_name": "t_ods_a", "object_type": "TABLE"},
                    ],
                )
                ctx.store.save_table_meta(
                    cid,
                    TableMeta(
                        schema_name="dwd",
                        table_name="t_mix",
                        columns=[
                            ColumnMeta(1, "ok_col", "VARCHAR(32)", column_comment="已落标编号"),
                            ColumnMeta(2, "bad_col", "VARCHAR(16)", column_comment="旧注释"),
                        ],
                    ),
                )
                ctx.store.save_table_meta(
                    cid,
                    TableMeta(
                        schema_name="dwd",
                        table_name="t_all_ok",
                        columns=[
                            ColumnMeta(1, "ok_col", "VARCHAR(32)", column_comment="已落标编号"),
                        ],
                    ),
                )
                ctx.store.save_table_meta(
                    cid,
                    TableMeta(
                        schema_name="ods",
                        table_name="t_ods_a",
                        columns=[
                            ColumnMeta(1, "ods_c1", "VARCHAR(20)", column_comment="ODS字段"),
                        ],
                    ),
                )
                ctx.standard_catalog.bulk_save_field_bindings(
                    cid,
                    [
                        {"schema_name": "dwd", "table_name": "t_mix", "column_name": "ok_col", "std_code": "S_OK"},
                        {"schema_name": "dwd", "table_name": "t_mix", "column_name": "bad_col", "std_code": "S_FIX"},
                        {"schema_name": "dwd", "table_name": "t_all_ok", "column_name": "ok_col", "std_code": "S_OK"},
                    ],
                )

                # 1. 不勾选任何内容（column_names=[]）或显式混选已落标列，均自动跳过已落标字段且绝不调用 sync_items
                with mock.patch.object(
                    StandardMigratorService,
                    "sync_items",
                    side_effect=AssertionError("stage-migration must not call sync_items"),
                ):
                    r_unselected = client.post(
                        "/api/modules/standard_migrator/bindings/stage-migration",
                        json={
                            "connection_id": cid,
                            "schema_name": "dwd",
                            "table_name": "t_mix",
                            "column_names": [],
                        },
                    )
                    self.assertEqual(r_unselected.status_code, 200, r_unselected.text)
                    j_u = r_unselected.json()
                    self.assertEqual(j_u["staged_count"], 1)
                    self.assertEqual(j_u["skipped_compliant_count"], 1)
                    self.assertIn("已自动跳过 1 个已落标字段", j_u["message"])
                    self.assertEqual([it["old_col_name"] for it in j_u["items"]], ["bad_col"])

                    r_mixed = client.post(
                        "/api/modules/standard_migrator/bindings/stage-migration",
                        json={
                            "connection_id": cid,
                            "schema_name": "dwd",
                            "table_name": "t_mix",
                            "column_names": ["ok_col", "bad_col"],
                        },
                    )
                    self.assertEqual(r_mixed.status_code, 200, r_mixed.text)
                    self.assertEqual(r_mixed.json()["skipped_compliant_count"], 1)
                    self.assertEqual([it["old_col_name"] for it in r_mixed.json()["items"]], ["bad_col"])

                    r_all_ok = client.post(
                        "/api/modules/standard_migrator/bindings/stage-migration",
                        json={
                            "connection_id": cid,
                            "schema_name": "dwd",
                            "table_name": "t_all_ok",
                            "column_names": [],
                        },
                    )
                    self.assertEqual(r_all_ok.status_code, 400)
                    self.assertIn("已自动跳过 1 个已落标字段", r_all_ok.json()["error"])
                    self.assertEqual(len(ctx.store.list_items()), 1)

                # 2. 执行单条 / 批量 / 保序重建后立刻自动实时核验，并返回 verified_completed_ids
                svc = StandardMigratorService(ctx)
                item_id = ctx.store.list_items()[0]["id"]

                def _complete_item(iid: int, new_status: str = "COMPLETED") -> Dict[str, Any]:
                    ctx.store.update_item_execution(
                        iid,
                        status=new_status,
                        strategy="DIRECT_ALTER",
                        status_detail="执行成功",
                        generated_sql="ALTER TABLE dwd.t_mix RENAME COLUMN bad_col TO fix_col;",
                    )
                    return ctx.store.get_item(iid)  # type: ignore[return-value]

                with (
                    mock.patch.object(svc, "_get_engine_for_connection") as m_eng,
                    mock.patch.object(svc, "_post_migration_sync_bindings_and_metadata", return_value={"table_stats_by_conn": {}, "migrated_tables": []}),
                    mock.patch.object(svc, "sync_items", wraps=svc.sync_items) as m_sync,
                ):
                    fake_eng = mock.MagicMock()
                    fake_eng.execute_single_item_direct.side_effect = lambda iid: _complete_item(iid)
                    fake_eng.execute_batch_items.side_effect = lambda item_ids, **_kw: (
                        [_complete_item(x) for x in item_ids],
                        {"executed_count": len(item_ids), "success_count": len(item_ids), "failed_count": 0, "message": "批量执行完毕"},
                    )[1]
                    fake_eng.execute_table_rebuild_migration.side_effect = lambda *_a, item_ids=None, **_kw: (
                        [_complete_item(x) for x in (item_ids or [item_id])],
                        {"valid_count": 1, "failed_count": 0, "message": "重建执行完毕"},
                    )[1]
                    m_eng.return_value = (fake_eng, prof)

                    res_single = svc.execute_single(item_id)
                    self.assertEqual(m_sync.call_count, 1)
                    self.assertTrue(res_single["auto_verified"])
                    self.assertEqual(res_single["verified_completed_ids"], [item_id])

                    ctx.store.update_item_execution(item_id, status="PENDING", strategy="DIRECT_ALTER", status_detail="重置")
                    res_batch = svc.execute_batch([item_id])
                    self.assertEqual(m_sync.call_count, 2)
                    self.assertTrue(res_batch["auto_verified"])
                    self.assertEqual(res_batch["verified_completed_ids"], [item_id])

                    ctx.store.update_item_execution(item_id, status="PENDING", strategy="TABLE_REBUILD", status_detail="重置")
                    res_reb = svc.execute_rebuild("dwd", "t_mix", item_ids=[item_id])
                    self.assertEqual(m_sync.call_count, 3)
                    self.assertTrue(res_reb["auto_verified"])
                    self.assertEqual(res_reb["verified_completed_ids"], [item_id])

                # 若自动核验抛出异常，执行状态与失败容错保留
                with (
                    mock.patch.object(svc, "_get_engine_for_connection") as m_eng,
                    mock.patch.object(svc, "_post_migration_sync_bindings_and_metadata", return_value={"table_stats_by_conn": {}, "migrated_tables": []}),
                    mock.patch.object(svc, "sync_items", side_effect=RuntimeError("连接抖动")),
                ):
                    fake_eng = mock.MagicMock()
                    fake_eng.execute_single_item_direct.side_effect = lambda iid: _complete_item(iid)
                    m_eng.return_value = (fake_eng, prof)
                    res_warn = svc.execute_single(item_id)
                    self.assertFalse(res_warn["auto_verified"])
                    self.assertIn("连接抖动", res_warn["warning"])

                # 互换改名（acct_code -> acct_no, acct_no -> acct_legacy_no）均 COMPLETED 后实时核验必须保持 COMPLETED 而非误判 MISSING_COLUMN
                from core.dws_engine import (
                    ColumnMeta as EngineColumnMeta,
                    DWSMigratorEngine,
                    TableMeta as EngineTableMeta,
                )

                with tempfile.TemporaryDirectory() as swap_tmp:
                    swap_ctx = PlatformContext(private_root=swap_tmp, legacy_data_dir="")
                    try:
                        swap_ctx.store.replace_all_items(
                            [
                                {
                                    "schema_name": "dwd",
                                    "table_name": "t_swap",
                                    "old_col_name": "acct_code",
                                    "old_col_type": "VARCHAR(24)",
                                    "old_col_comment": "主账号",
                                    "new_col_name": "acct_no",
                                    "new_col_type": "VARCHAR(32)",
                                    "new_col_comment": "主账号",
                                    "status": "COMPLETED",
                                },
                                {
                                    "schema_name": "dwd",
                                    "table_name": "t_swap",
                                    "old_col_name": "acct_no",
                                    "old_col_type": "VARCHAR(24)",
                                    "old_col_comment": "老账号",
                                    "new_col_name": "acct_legacy_no",
                                    "new_col_type": "VARCHAR(32)",
                                    "new_col_comment": "老账号",
                                    "status": "COMPLETED",
                                },
                            ],
                            "swap_test.xlsx",
                        )
                        swap_eng = DWSMigratorEngine(swap_ctx.store)
                        swap_eng.is_configured = lambda: True  # type: ignore[method-assign]
                        swap_eng._fetch_real_tables_metadata_batch = lambda _pairs: {  # type: ignore[method-assign]
                            ("dwd", "t_swap"): EngineTableMeta(
                                schema_name="dwd",
                                table_name="t_swap",
                                exists=True,
                                columns=[
                                    EngineColumnMeta(1, "acct_no", "VARCHAR(32)", column_comment="主账号"),
                                    EngineColumnMeta(2, "acct_legacy_no", "VARCHAR(32)", column_comment="老账号"),
                                ],
                            )
                        }
                        sync_out = swap_eng.sync_all_items_with_db()
                        self.assertEqual(
                            [it["status"] for it in sync_out["items"]],
                            ["COMPLETED", "COMPLETED"],
                        )
                    finally:
                        swap_ctx.close()

                # 3. 模板下载支持 scope=schema（含仅传 schema_name）与空 Schema 拦截
                r_sch = client.get(
                    f"/api/modules/standard_migrator/bindings/template.xlsx?connection_id={cid}&schema_name=ods&schemas=ods&scope=schema"
                )
                self.assertEqual(r_sch.status_code, 200, r_sch.text)
                self.assertEqual(r_sch.headers.get("x-content-type-options"), "nosniff")
                self.assertIn("filename=binding_template.xlsx", r_sch.headers.get("content-disposition") or "")
                wb_ods = openpyxl.load_workbook(io.BytesIO(r_sch.content))
                ods_rows = list(wb_ods["字段与数据标准对照"].iter_rows(min_row=2, values_only=True))
                self.assertEqual({(r[0], r[1], r[2]) for r in ods_rows}, {("ods", "t_ods_a", "ods_c1")})

                r_sch_only = client.get(
                    f"/api/modules/standard_migrator/bindings/template.xlsx?connection_id={cid}&schema_name=dwd&scope=schema"
                )
                self.assertEqual(r_sch_only.status_code, 200, r_sch_only.text)
                wb_dwd = openpyxl.load_workbook(io.BytesIO(r_sch_only.content))
                dwd_rows = list(wb_dwd["字段与数据标准对照"].iter_rows(min_row=2, values_only=True))
                self.assertEqual({r[1] for r in dwd_rows}, {"t_mix", "t_all_ok"})

                r_empty_sch = client.get(
                    f"/api/modules/standard_migrator/bindings/template.xlsx?connection_id={cid}&schema_name=empty_schema&schemas=empty_schema&scope=schema"
                )
                self.assertEqual(r_empty_sch.status_code, 400)
                self.assertIn("empty_schema", r_empty_sch.json()["error"])
            finally:
                ctx.close()

    def test_standard_migrator_frontend_ux_refinements_via_node(self) -> None:
        """Node.js 真实执行：验证侧栏拖拽缩放、纳入原位保滚动/保焦点、跳已落标、3 秒渐隐移除、Schema 全量模板与文案更名."""
        node_bin = shutil.which("node")
        if getattr(sys, "frozen", False) or not node_bin:
            return

        project_root = os.path.dirname(resolve_static_dir())
        with open(
            os.path.join(project_root, "static", "js", "views", "standard_migrator_view.js"),
            "r",
            encoding="utf-8",
        ) as fh:
            sm_js = fh.read()
        self.assertIn("上传字段落标映射关系", sm_js)
        self.assertNotIn("上传对照关系", sm_js)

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
    this.textContent = "";
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.indeterminate = false;
    this.open = false;
    this.returnValue = "";
    this.scrollTop = 0;
    this.scrollLeft = 0;
    this.parentNode = null;
    const self = this;
    this.classList = {
      add(...cs) { self.className = [...new Set([...(self.className||"").split(/\s+/).filter(Boolean), ...cs])].join(" "); },
      remove(...cs) { const s = new Set(cs); self.className = (self.className||"").split(/\s+/).filter(x => x && !s.has(x)).join(" "); },
      toggle(c, f) { const has = (self.className||"").split(/\s+/).includes(c); const on = f === undefined ? !has : Boolean(f); if (on) this.add(c); else this.remove(c); },
      contains(c) { return (self.className||"").split(/\s+/).includes(c); },
    };
  }
  appendChild(c) { if (c) { c.parentNode = this; this.children.push(c); } return c; }
  replaceChildren(...ns) { this.children = ns.filter(Boolean); this.children.forEach(c => c.parentNode = this); }
  setAttribute(k, v) { this.attributes.set(k, String(v)); }
  getAttribute(k) { return this.attributes.get(k) ?? null; }
  addEventListener(e, fn) { (this.listeners.get(e) || this.listeners.set(e, []).get(e)).push(fn); }
  removeEventListener(e, fn) { const arr = this.listeners.get(e); if (arr) this.listeners.set(e, arr.filter(x => x !== fn)); }
  dispatchEvent(ev) {
    const e = { target: this, currentTarget: this, preventDefault() {}, stopPropagation() {}, ...ev };
    for (const fn of [...(this.listeners.get(e.type) || [])]) fn(e);
  }
  _matches(sel) {
    if (!sel) return false;
    const tagMatch = sel.match(/^([a-zA-Z0-9_-]+)/);
    if (tagMatch && this.tagName !== tagMatch[1].toUpperCase()) return false;
    const attrRe = /\[([^\]=]+)(?:="([^"]*)")?\]/g;
    let m;
    while ((m = attrRe.exec(sel)) !== null) {
      const attr = m[1];
      const expected = m[2];
      let actual = this.attributes.get(attr) ?? null;
      if (actual === null && attr.startsWith("data-")) {
        const camel = attr.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
        if (camel in this.dataset) actual = String(this.dataset[camel]);
      }
      if (actual === null) return false;
      if (expected !== undefined && actual !== expected) return false;
    }
    return true;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) {
    const out = [];
    const walk = (node) => {
      for (const ch of node.children || []) {
        if (ch._matches?.(sel)) out.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
  closest() { return null; }
  contains(n) { return this === n || this.children.some(c => c.contains?.(n)); }
  focus() { globalThis.document.activeElement = this; }
  blur() {}
  select() {}
  showModal() { this.open = true; }
  close(v) { this.open = false; this.returnValue = v || ""; }
  remove() {
    if (this.parentNode) {
      this.parentNode.children = this.parentNode.children.filter(x => x !== this);
      this.parentNode = null;
    }
  }
  getBoundingClientRect() {
    if (this.classList?.contains?.("mac-sidebar")) {
      const w = parseFloat(this.style?.width || "248") || 248;
      return { top: 0, bottom: 800, left: 0, right: w, width: w, height: 800 };
    }
    return { top: 0, bottom: 800, left: 0, right: 1200, width: 1200, height: 800 };
  }
}

const byId = new Map();
for (const id of [
  "global-modal", "global-modal-title", "global-modal-body", "global-modal-footer", "global-modal-close", "toast-root",
]) {
  const n = new MockNode(id === "global-modal" ? "dialog" : "div");
  n.id = id;
  byId.set(id, n);
}

const storageMap = new Map();
const winListeners = new Map();
const headNode = new MockNode("head");
globalThis.Node = MockNode;
globalThis.HTMLDialogElement = class HTMLDialogElement {};
globalThis.localStorage = {
  getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
  setItem: (k, v) => storageMap.set(k, String(v)),
};
globalThis.window = {
  innerWidth: 1440,
  innerHeight: 900,
  addEventListener(e, fn) { (winListeners.get(e) || winListeners.set(e, []).get(e)).push(fn); },
  removeEventListener(e, fn) { const a = winListeners.get(e); if (a) winListeners.set(e, a.filter(x => x !== fn)); },
  dispatchEvent(ev) { for (const fn of [...(winListeners.get(ev.type) || [])]) fn(ev); },
};
globalThis.document = {
  head: headNode,
  body: new MockNode("body"),
  activeElement: null,
  createElement: (tag) => new MockNode(tag),
  createElementNS: (_ns, tag) => new MockNode(tag),
  createTextNode: (t) => Object.assign(new MockNode("#text"), { textContent: String(t) }),
  getElementById: (id) => byId.get(id) || null,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener() {},
  removeEventListener() {},
};

const fetchCalls = [];
globalThis.fetch = async (url, init = {}) => {
  const u = String(url);
  fetchCalls.push({ url: u, method: init.method || "GET", body: init.body || "" });
  if (u.includes("/bindings/stage-migration")) {
    return {
      ok: true, status: 200, headers: new Map([["content-type", "application/json"]]),
      json: async () => ({
        ok: true,
        staged_count: 1,
        skipped_compliant_count: 1,
        message: "已纳入 1 条待改字段",
        items: [
          {
            id: 101, connection_id: "c1", schema_name: "dwd", table_name: "t_mix",
            old_col_name: "bad_col", new_col_name: "fix_col", old_col_type: "VARCHAR(16)",
            new_col_type: "VARCHAR(64)", status: "PENDING", strategy: "DIRECT_ALTER",
          },
        ],
        summary: { total: 1, pending: 1, partial: 0, completed: 0, failed: 0, missing: 0 },
      }),
    };
  }
  if (u.includes("/execute/item/101")) {
    return {
      ok: true, status: 200, headers: new Map([["content-type", "application/json"]]),
      json: async () => ({
        ok: true,
        auto_verified: true,
        verified_completed_ids: [101],
        message: "执行并实时核验完成",
        item: {
          id: 101, connection_id: "c1", schema_name: "dwd", table_name: "t_mix",
          old_col_name: "bad_col", new_col_name: "fix_col", status: "COMPLETED", strategy: "DIRECT_ALTER",
        },
        items: [
          {
            id: 101, connection_id: "c1", schema_name: "dwd", table_name: "t_mix",
            old_col_name: "bad_col", new_col_name: "fix_col", status: "COMPLETED", strategy: "DIRECT_ALTER",
          },
        ],
        summary: { total: 1, pending: 0, partial: 0, completed: 1, failed: 0, missing: 0 },
      }),
    };
  }
  if (u.includes("/checklist/delete-items")) {
    return {
      ok: true, status: 200, headers: new Map([["content-type", "application/json"]]),
      json: async () => ({
        ok: true, deleted_count: 1, items: [],
        summary: { total: 0, pending: 0, partial: 0, completed: 0, failed: 0, missing: 0 },
      }),
    };
  }
  if (u.includes("/bindings/template.xlsx")) {
    return {
      ok: true, status: 200,
      headers: new Map([
        ["content-type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"],
        ["content-disposition", "attachment; filename=binding_template.xlsx"],
      ]),
      blob: async () => ({ size: 16 }),
    };
  }
  return {
    ok: true, status: 200, headers: new Map([["content-type", "application/json"]]),
    json: async () => ({ ok: true, items: [], summary: {} }),
  };
};

const root = process.argv[1];
const imp = (rel) => import(pathToFileURL(path.join(root, rel)).href);

const { store } = await imp("static/js/core/state.js");
const { StandardMigratorView } = await imp("static/js/views/standard_migrator_view.js");

store.updateConnections([
  { connection_id: "c1", name: "测试数仓", db_type: "DWS", default_schema: "dwd", effective_default_schema: "dwd" },
]);
store.updateCatalogTree("c1", {
  schemas: [{ schema_name: "dwd" }, { schema_name: "ods" }],
  tables: [
    { schema_name: "dwd", table_name: "t_mix", object_type: "TABLE" },
    { schema_name: "ods", table_name: "t_ods", object_type: "TABLE" },
  ],
});

const mv = new StandardMigratorView();
mv.activeConnId = "c1";
mv.activeSchema = "dwd";
mv.selectedSchema = "dwd";
mv.activeTable = "t_mix";
mv.ws = { active_connection_id: "c1", active_connection: { default_schema: "dwd" }, items: [], summary: { total: 0 } };

// 1. 左侧栏拖拽缩放、双击恢复与键盘微调
mv.render();
if (mv.root.children.length !== 3 || mv.root.children[1] !== mv.sidebarResizer) {
  throw new Error("StandardMigratorView root should contain [sidebarMount, sidebarResizer, mainMount]");
}
if (!mv.sidebarMount.classList.contains("is-resizable")) {
  throw new Error("sidebarMount missing is-resizable class");
}
mv.sidebarResizer.dispatchEvent({ type: "pointerdown", button: 0, clientX: 248, pointerId: 1 });
globalThis.window.dispatchEvent({ type: "pointermove", clientX: 348 });
if (mv._sidebarWidth !== 348 || mv.sidebarMount.style.width !== "348px") {
  throw new Error(`Expected sidebar width 348 after drag, got ${mv._sidebarWidth}`);
}
globalThis.window.dispatchEvent({ type: "pointerup" });
if (storageMap.get("dataog:standard_migrator:sidebar_width") !== "348") {
  throw new Error("Sidebar width was not persisted to localStorage");
}
mv.sidebarResizer.dispatchEvent({ type: "dblclick" });
if (mv._sidebarWidth !== 248 || mv.sidebarMount.style.width !== "248px") {
  throw new Error("Double-click resizer should reset sidebar width to 248px");
}
mv.sidebarResizer.dispatchEvent({ type: "keydown", key: "Home" });
if (mv._sidebarWidth !== 180) {
  throw new Error("Home key should clamp sidebar width to 180");
}

// 2. 点击「纳入贯标」保持表格 DOM、滚动条与按钮焦点位置不变，且不勾选跳过已落标字段
mv.tableCheck = {
  ok: true,
  format_profile: "type_dws",
  table: { schema_name: "dwd", table_name: "t_mix" },
  summary: { total_cols: 2, bound_cols: 2, compliant_cols: 1, non_compliant_cols: 1, coverage_pct: 100 },
  columns: [
    { ordinal_position: 1, column_name: "ok_col", data_type: "VARCHAR(32)", std_code: "S_OK", std_cn_name: "已落标", compliance_status: "COMPLIANT" },
    { ordinal_position: 2, column_name: "bad_col", data_type: "VARCHAR(16)", std_code: "S_FIX", std_cn_name: "需改造", compliance_status: "NON_COMPLIANT" },
  ],
};
mv.render();
const gridBefore = mv._bindingsGrid.root;
gridBefore.scrollTop = 260;
gridBefore.scrollLeft = 24;
const badStageBtn = mv._stageBtnByCol.get("bad_col");
if (!badStageBtn) throw new Error("Missing stage button for bad_col");
badStageBtn.focus();
await mv.stageSelectedToQueue(["bad_col"]);
if (mv._bindingsGrid.root !== gridBefore || mv.gridMount.children[0] !== gridBefore) {
  throw new Error("In-place staging must NOT recreate grid DOM");
}
if (gridBefore.scrollTop !== 260 || gridBefore.scrollLeft !== 24) {
  throw new Error(`Scroll position jumped after staging: top=${gridBefore.scrollTop}, left=${gridBefore.scrollLeft}`);
}
if (globalThis.document.activeElement !== badStageBtn) {
  throw new Error("Focus moved away from clicked stage button");
}
if (badStageBtn.textContent !== "已入队" || mv._queueTabBtn.textContent !== "贯标改造执行队列 (1)") {
  throw new Error("In-place button or queue tab badge failed to update");
}

// 3. 全合规表不勾选直接点击纳入时跳过且不发起请求
mv.tableCheck = {
  ok: true,
  format_profile: "type_dws",
  table: { schema_name: "dwd", table_name: "t_all_ok" },
  summary: { total_cols: 1, bound_cols: 1, compliant_cols: 1, coverage_pct: 100 },
  columns: [
    { ordinal_position: 1, column_name: "ok_col", data_type: "VARCHAR(32)", std_code: "S_OK", std_cn_name: "已落标", compliance_status: "COMPLIANT" },
  ],
};
mv.selectedBindCols.clear();
const stageCallsBefore = fetchCalls.filter(c => c.url.includes("/bindings/stage-migration")).length;
await mv.stageSelectedToQueue();
const stageCallsAfter = fetchCalls.filter(c => c.url.includes("/bindings/stage-migration")).length;
if (stageCallsAfter !== stageCallsBefore) {
  throw new Error("All-compliant table should skip staging without issuing POST /stage-migration");
}

// 4. 按钮更名与 Schema 选择联动（不影响已打开表 activeSchema）与 3 模板按钮
const hdrText = (n) => (n.textContent || "") + (n.children || []).map(hdrText).join(" ");
if (!hdrText(mv.renderHeaderActions()).includes("上传字段落标映射关系")) {
  throw new Error("Header action button must be renamed to 上传字段落标映射关系");
}
await mv.tree.setActiveConnection("c1", { expand: true });
const schemaNodes = mv.tree.treeBody.querySelectorAll("[data-schema-key]");
const odsSchemaNode = schemaNodes.find(n => n.dataset.schemaKey === "c1::ods");
if (!odsSchemaNode) throw new Error("Missing ods schema node in DatabaseTree");
odsSchemaNode.dispatchEvent({ type: "click" });
if (mv.selectedSchema !== "ods" || mv.activeSchema !== "dwd") {
  throw new Error(`Expected selectedSchema=ods & activeSchema=dwd, got ${mv.selectedSchema} / ${mv.activeSchema}`);
}

mv.openBindingUploadWizard();
if (byId.get("global-modal-title").textContent !== "上传字段落标映射关系") {
  throw new Error("Upload wizard title should be 上传字段落标映射关系");
}
const modalBody = byId.get("global-modal-body");
const btnTexts = modalBody.querySelectorAll("button").map(b => hdrText(b).trim());
if (
  !btnTexts.some(t => t.includes("下载空白系统模板")) ||
  !btnTexts.some(t => t.includes("dwd.t_mix")) ||
  !btnTexts.some(t => t.includes("导出「ods」Schema 全量模板"))
) {
  throw new Error(`Expected 3 template buttons in wizard, got: ${JSON.stringify(btnTexts)}`);
}
const schemaTplBtn = modalBody.querySelectorAll("button").find(b => hdrText(b).includes("导出「ods」Schema 全量模板"));
schemaTplBtn.dispatchEvent({ type: "click" });
await new Promise(r => setTimeout(r, 20));
const tplCall = fetchCalls.find(c => c.url.includes("/bindings/template.xlsx") && c.url.includes("scope=schema"));
if (!tplCall || !tplCall.url.includes("schemas=ods")) {
  throw new Error(`Expected schema template download with scope=schema&schemas=ods, got ${tplCall?.url}`);
}

// 5. 执行完毕后实时核验，已达标任务 3 秒内渐隐并从后台移除
mv.subMode = "queue";
mv.statusFilter = "PENDING";
mv.render();
await mv.executeSingleItem({ id: 101, schema_name: "dwd", table_name: "t_mix", old_col_name: "bad_col" });
const clearingRow = mv._queueGrid.root.querySelector('tr[data-row-key="101"]');
if (!clearingRow || !clearingRow.classList.contains("queue-row-verified-clearing")) {
  throw new Error("Completed queue item should remain visible with queue-row-verified-clearing class");
}
await new Promise(r => setTimeout(r, 2600));
if (!clearingRow.classList.contains("is-collapsing")) {
  throw new Error("Clearing row should enter is-collapsing phase before 3s removal");
}
await new Promise(r => setTimeout(r, 600));
const delCall = fetchCalls.find(c => c.url.includes("/checklist/delete-items"));
if (!delCall || mv._clearingCompletedIds.size !== 0 || (mv.ws?.items || []).length !== 0) {
  throw new Error("Completed item should be persisted deleted after 3s fadeout");
}

mv.destroy();
console.log("STANDARD_MIGRATOR_UX_OK");
process.exit(0);
"""
        proc = subprocess.run(
            [node_bin, "--input-type=module", "-e", node_script, project_root],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node 前端落标绑定与贯标交互验证失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("STANDARD_MIGRATOR_UX_OK", proc.stdout)

    def test_schema_template_and_reports_sanitize_illegal_excel_chars(self) -> None:
        """端到端回归：元数据注释/名称含 PK\\x02、PK\\x0b 等非法控制字符时，Schema 全量模板与全平台 Excel 导出均正常清洗不抛 IllegalCharacterError."""
        from core.platform.models import ColumnMeta, SchemaMeta, TableMeta
        from core.platform.offline_report import build_cross_env_excel_bytes
        from modules.cross_comparator.service import CrossComparatorService

        with tempfile.TemporaryDirectory() as tmpdir:
            ctx = PlatformContext(private_root=tmpdir, legacy_data_dir="")
            try:
                app = create_app(ctx=ctx)
                client = TestClient(app)

                prof = ctx.connection_hub.save_profile(
                    {
                        "connection_id": "c_illegal_ctrl",
                        "name": "控制字符测试库",
                        "db_type": "DWS",
                        "host": "127.0.0.1",
                        "port": 15432,
                        "dbname": "dw_ctrl",
                        "default_schema": "dwd",
                    }
                )
                cid = prof.connection_id

                ctx.standard_catalog.upsert_item(
                    {
                        "std_code": "STD_PK_CTRL",
                        "cn_name": "PK\x0b主键编号",
                        "en_abbr": "pk_id\x02",
                        "type_dws": "VARCHAR(32)",
                        "remark": "标准备注\x00\x0b",
                    }
                )
                ctx.store.save_catalog_snapshot(
                    cid,
                    schemas=[SchemaMeta(schema_name="dwd", table_count=1, view_count=0)],
                    tables=[{"schema_name": "dwd", "table_name": "t_ctrl_pk", "object_type": "TABLE"}],
                )
                ctx.store.save_table_meta(
                    cid,
                    TableMeta(
                        schema_name="dwd",
                        table_name="t_ctrl_pk",
                        table_comment="PK\x0b测试表",
                        columns=[
                            ColumnMeta(1, "col_pk_raw", "VARCHAR(32)", is_primary_key=True, column_comment="PK\x02"),
                            ColumnMeta(2, "col_pk_zh", "VARCHAR(64)", is_primary_key=True, column_comment="PK\x0b主键"),
                            ColumnMeta(3, "col_formula", "VARCHAR(32)", column_comment="\x01=1备注"),
                        ],
                    ),
                )
                ctx.standard_catalog.bulk_save_field_bindings(
                    cid,
                    [
                        {
                            "schema_name": "dwd",
                            "table_name": "t_ctrl_pk",
                            "column_name": "col_pk_raw",
                            "std_code": "STD_PK_CTRL",
                        }
                    ],
                )

                # 1. 全量 Schema 模板导出接口返回 200 且清洗全部非法控制字符
                r_tpl = client.get(
                    f"/api/modules/standard_migrator/bindings/template.xlsx?connection_id={cid}&schema_name=dwd&schemas=dwd&scope=schema"
                )
                self.assertEqual(r_tpl.status_code, 200, r_tpl.text)
                wb_tpl = openpyxl.load_workbook(io.BytesIO(r_tpl.content))
                try:
                    rows = list(wb_tpl["字段与数据标准对照"].iter_rows(min_row=2, values_only=True))
                finally:
                    wb_tpl.close()
                by_col = {r[2]: r for r in rows}
                self.assertEqual(by_col["col_pk_raw"][4], "PK")
                self.assertEqual(by_col["col_pk_raw"][6], "pk_id")
                self.assertEqual(by_col["col_pk_raw"][7], "PK主键编号")
                self.assertEqual(by_col["col_pk_zh"][4], "PK主键")
                self.assertEqual(by_col["col_formula"][4], "'=1备注")

                # 2. 单库全库落标 Excel 报告导出（build_single_db_excel_bytes）
                r_rep = client.get(
                    f"/api/modules/standard_migrator/bindings/report.xlsx?connection_id={cid}&schemas=dwd&only_bound_tables=false"
                )
                self.assertEqual(r_rep.status_code, 200, r_rep.text)
                wb_rep = openpyxl.load_workbook(io.BytesIO(r_rep.content))
                try:
                    rep_rows = list(wb_rep.active.iter_rows(min_row=2, values_only=True))
                finally:
                    wb_rep.close()
                self.assertEqual(len(rep_rows), 3)
                self.assertEqual(rep_rows[0][4], "PK测试表")
                self.assertEqual(rep_rows[0][8], "PK")
                self.assertEqual(rep_rows[1][8], "PK主键")
                self.assertEqual(rep_rows[2][8], "'=1备注")

                # 3. 标准字典导出（StandardCatalog.export_dictionary_excel_bytes）
                dict_bytes = ctx.standard_catalog.export_dictionary_excel_bytes()
                wb_dict = openpyxl.load_workbook(io.BytesIO(dict_bytes))
                try:
                    dict_rows = list(wb_dict["数据字典"].iter_rows(min_row=2, values_only=True))
                finally:
                    wb_dict.close()
                self.assertEqual(dict_rows[0][5], "PK主键编号")
                self.assertEqual(dict_rows[0][8], "pk_id")
                self.assertEqual(dict_rows[0][45], "标准备注")

                # 4. 跨环境离线 Excel 报告（build_cross_env_excel_bytes）
                cross_excel = build_cross_env_excel_bytes(
                    {
                        "pairs": [
                            {
                                "std_table_key": "t_ctrl_pk",
                                "table_binding": {
                                    "std_table_key": "t_ctrl_pk",
                                    "source_schema": "dwd",
                                    "source_table": "t_ctrl_pk",
                                    "target_schema": "dwd",
                                    "target_table": "t_ctrl_pk",
                                },
                                "center_rows": [
                                    {
                                        "source_col": {
                                            "column_name": "col_pk_raw",
                                            "data_type": "VARCHAR(32)",
                                            "column_comment": "PK\x02",
                                        },
                                        "target_col": {
                                            "column_name": "col_pk_zh",
                                            "data_type": "VARCHAR(64)",
                                            "column_comment": "PK\x0b主键",
                                        },
                                        "source_std_code": "STD_PK_CTRL",
                                        "target_std_code": "STD_PK_CTRL",
                                        "source_std": {"cn_name": "PK\x0b主键编号", "resolved_type": "VARCHAR(32)"},
                                        "target_std": {"cn_name": "PK\x0b主键编号", "resolved_type": "VARCHAR(32)"},
                                        "bookmark_state": "UNIFIED",
                                        "target_compliance": {"status": "COMPLIANT", "label": "已落标"},
                                        "cross_compat": {"capacity_status": "CONTAINED", "capacity_label": "可容纳"},
                                    }
                                ],
                            }
                        ]
                    }
                )
                wb_cross_off = openpyxl.load_workbook(io.BytesIO(cross_excel))
                try:
                    c_row = next(wb_cross_off.active.iter_rows(min_row=2, max_row=2, values_only=True))
                    self.assertEqual(c_row[7], "PK")
                    self.assertEqual(c_row[15], "PK主键")
                finally:
                    wb_cross_off.close()

                # 5. 跨环境铺底模板与比对表导出（generate_pairing_template_bytes / export_comparison_excel_bytes）
                cc_svc = CrossComparatorService(ctx)
                cc_svc.bind_role_connection("source", cid, auto_refresh=False)
                cc_svc.bind_role_connection("target", cid, auto_refresh=False)
                ctx.store.replace_cross_standards(
                    [
                        {
                            "row_index": 1,
                            "schema_name": "dwd",
                            "table_name": "t_ctrl_pk",
                            "old_col_name": "col_pk_raw",
                            "old_col_type": "VARCHAR(32)",
                            "old_col_comment": "PK\x02",
                            "new_col_name": "col_pk_raw",
                            "new_col_type": "VARCHAR(32)",
                            "new_col_comment": "PK\x0b主键",
                        }
                    ],
                    "ctrl_std.xlsx",
                )
                ctx.store.upsert_cross_table_binding(
                    "t_ctrl_pk",
                    std_schema_name="dwd",
                    source_schema="dwd",
                    source_table="t_ctrl_pk",
                    target_schema="dwd",
                    target_table="t_ctrl_pk",
                )
                ctx.store.upsert_cross_table_column_bindings(
                    "t_ctrl_pk",
                    [
                        {
                            "std_col_name": "col_pk_raw",
                            "bound_source_col": "col_pk_raw",
                            "bound_target_col": "col_pk_raw",
                        }
                    ],
                )

                pair_tpl = cc_svc.generate_pairing_template_bytes(
                    std_table_key="t_ctrl_pk",
                    source_schema="dwd",
                    source_table="t_ctrl_pk",
                    target_schema="dwd",
                    target_table="t_ctrl_pk",
                )
                wb_pt = openpyxl.load_workbook(io.BytesIO(pair_tpl))
                wb_pt.close()

                comp_bytes = cc_svc.export_comparison_excel_bytes(std_table_key="t_ctrl_pk")
                wb_comp = openpyxl.load_workbook(io.BytesIO(comp_bytes))
                try:
                    comp_row = next(wb_comp.active.iter_rows(min_row=2, max_row=2, values_only=True))
                    self.assertEqual(comp_row[7], "PK")
                    self.assertEqual(comp_row[10], "PK")
                    self.assertEqual(comp_row[13], "PK主键")
                finally:
                    wb_comp.close()
            finally:
                ctx.close()

    def test_sidebar_stat_toggles_and_catalog_col_count(self) -> None:
        """验证 get_cached_catalog 返回物理表 col_count 及左侧统计 macOS 开关（忽略部分落标 / 忽略未绑标字段）的联动计算与持久化."""
        import shutil
        import subprocess
        from core.platform.models import ColumnMeta, SchemaMeta, TableMeta

        # 1. 后端 get_cached_catalog 准确返回各表 col_count，且 get_connection_binding_stats 仍仅返回已绑标表
        with tempfile.TemporaryDirectory() as tmpdir:
            ctx = PlatformContext(private_root=tmpdir, legacy_data_dir="")
            try:
                cid = "conn_stat_toggle"
                ctx.store.save_catalog_snapshot(
                    cid,
                    [SchemaMeta(schema_name="dwd")],
                    [
                        {"schema_name": "dwd", "table_name": "t_mix", "object_type": "TABLE"},
                        {"schema_name": "dwd", "table_name": "t_unbound", "object_type": "TABLE"},
                        {"schema_name": "dwd", "table_name": "t_uncached", "object_type": "TABLE"},
                    ],
                )
                ctx.store.save_table_meta(
                    cid,
                    TableMeta(
                        schema_name="dwd",
                        table_name="t_mix",
                        columns=[
                            ColumnMeta(column_name=f"c_{i}", data_type="VARCHAR(32)", ordinal_position=i + 1)
                            for i in range(10)
                        ],
                    ),
                )
                ctx.store.save_table_meta(
                    cid,
                    TableMeta(
                        schema_name="dwd",
                        table_name="t_unbound",
                        columns=[
                            ColumnMeta(column_name=f"u_{i}", data_type="VARCHAR(32)", ordinal_position=i + 1)
                            for i in range(8)
                        ],
                    ),
                )
                ctx.standard_catalog.upsert_field_bindings(
                    cid,
                    [
                        {"schema_name": "dwd", "table_name": "t_mix", "column_name": f"c_{i}", "std_code": "STD_1"}
                        for i in range(7)
                    ],
                )
                cat = ctx.store.get_cached_catalog(cid)
                col_counts = {
                    f"{t['schema_name']}.{t['table_name']}": t.get("col_count")
                    for t in cat["tables"]
                }
                self.assertEqual(col_counts["dwd.t_mix"], 10)
                self.assertEqual(col_counts["dwd.t_unbound"], 8)
                self.assertEqual(col_counts["dwd.t_uncached"], 0)
                b_stats = ctx.standard_catalog.get_connection_binding_stats(cid)
                self.assertIn("dwd.t_mix", b_stats)
                self.assertNotIn("dwd.t_unbound", b_stats)
            finally:
                ctx.close()

        # 2. CSS 校验抽屉布局、触发按钮与 macOS 胶囊开关样式存在
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(project_root, "static", "css", "workbench.css"), "r", encoding="utf-8") as fh:
            css_text = fh.read()
        for cls_name in (
            ".migrator-drawer",
            ".migrator-drawer.is-open",
            ".migrator-drawer-toggle-btn",
            ".migrator-drawer-section",
            ".sidebar-stat-toggles",
            ".mac-switch",
            ".mac-switch-track",
            ".mac-switch-thumb",
        ):
            self.assertIn(cls_name, css_text)

        # 3. Node.js 前端 E2E：验证默认开启、4 种开关组合口径、tooltip、0 绑标表徽标显隐与 localStorage 持久化
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("Node.js 未安装，跳过前端统计开关端到端验证")

        node_script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

class MockNode {
  constructor(tag = "div") {
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.attributes = new Map();
    this.listeners = new Map();
    this.style = {};
    this.dataset = {};
    this.className = "";
    this.value = "";
    this.textContent = "";
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.indeterminate = false;
    this.parentNode = null;
    const self = this;
    this.classList = {
      add(...cs) { self.className = [...new Set([...(self.className||"").split(/\s+/).filter(Boolean), ...cs])].join(" "); },
      remove(...cs) { const s = new Set(cs); self.className = (self.className||"").split(/\s+/).filter(x => x && !s.has(x)).join(" "); },
      toggle(c, f) { const has = (self.className||"").split(/\s+/).includes(c); const on = f === undefined ? !has : Boolean(f); if (on) this.add(c); else this.remove(c); },
      contains(c) { return (self.className||"").split(/\s+/).includes(c); },
    };
  }
  appendChild(c) { if (c) { c.parentNode = this; this.children.push(c); } return c; }
  replaceChildren(...ns) { this.children = ns.filter(Boolean); this.children.forEach(c => c.parentNode = this); }
  setAttribute(k, v) { this.attributes.set(k, String(v)); }
  getAttribute(k) { return this.attributes.get(k) ?? null; }
  addEventListener(e, fn) { (this.listeners.get(e) || this.listeners.set(e, []).get(e)).push(fn); }
  removeEventListener(e, fn) { const arr = this.listeners.get(e); if (arr) this.listeners.set(e, arr.filter(x => x !== fn)); }
  dispatchEvent(ev) {
    const e = { target: this, currentTarget: this, preventDefault() {}, stopPropagation() {}, ...ev };
    for (const fn of [...(this.listeners.get(e.type) || [])]) fn(e);
  }
  _matches(sel) {
    if (!sel) return false;
    const tagMatch = sel.match(/^([a-zA-Z0-9_-]+)/);
    if (tagMatch && this.tagName !== tagMatch[1].toUpperCase()) return false;
    const attrRe = /\[([^\]=]+)(?:="([^"]*)")?\]/g;
    let m;
    while ((m = attrRe.exec(sel)) !== null) {
      const attr = m[1];
      const expected = m[2];
      let actual = this.attributes.get(attr) ?? null;
      if (actual === null && attr.startsWith("data-")) {
        const camel = attr.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
        if (camel in this.dataset) actual = String(this.dataset[camel]);
      }
      if (actual === null) return false;
      if (expected !== undefined && actual !== expected) return false;
    }
    return true;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) {
    const out = [];
    const walk = (node) => {
      for (const ch of node.children || []) {
        if (ch._matches?.(sel)) out.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
  contains(n) { return this === n || this.children.some(c => c.contains?.(n)); }
}

const byId = new Map();
for (const id of [
  "global-modal", "global-modal-title", "global-modal-body", "global-modal-footer", "global-modal-close", "toast-root",
]) {
  const n = new MockNode(id === "global-modal" ? "dialog" : "div");
  n.id = id;
  byId.set(id, n);
}

const storageMap = new Map();
globalThis.Node = MockNode;
globalThis.HTMLDialogElement = class HTMLDialogElement {};
globalThis.localStorage = {
  getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
  setItem: (k, v) => storageMap.set(k, String(v)),
};
globalThis.window = { innerWidth: 1440, innerHeight: 900, addEventListener() {}, removeEventListener() {} };
globalThis.document = {
  head: new MockNode("head"),
  body: new MockNode("body"),
  activeElement: null,
  createElement: (tag) => new MockNode(tag),
  createElementNS: (_ns, tag) => new MockNode(tag),
  createTextNode: (t) => Object.assign(new MockNode("#text"), { textContent: String(t) }),
  getElementById: (id) => byId.get(id) || null,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener() {},
  removeEventListener() {},
};
const complianceCalls = [];
globalThis.fetch = async (url, opts = {}) => {
  const u = String(url || "");
  if (u.includes("/bindings/check-compliance")) {
    const body = opts?.body ? JSON.parse(opts.body) : {};
    complianceCalls.push(body);
    return {
      ok: true,
      status: 200,
      headers: new Map([["content-type", "application/json"]]),
      json: async () => ({
        ok: true,
        connection_id: body.connection_id || "c1",
        scope: body.scope || "schema",
        refreshed_schemas: body.scope === "all_schemas" ? ["dwd", "ods"] : ["dwd"],
        catalog: {
          schemas: [{ schema_name: "dwd" }, { schema_name: "ods" }],
          tables: [
            { schema_name: "dwd", table_name: "t_mix", object_type: "TABLE", col_count: 10 },
            { schema_name: "dwd", table_name: "t_unbound", object_type: "TABLE", col_count: 8 },
            { schema_name: "dwd", table_name: "t_uncached", object_type: "TABLE", col_count: 4 },
            { schema_name: "ods", table_name: "t_ods", object_type: "TABLE", col_count: 6 },
          ],
        },
        table_stats: {
          "dwd.t_mix": {
            bound_count: 7,
            compliant_count: 6,
            partial_compliant_count: 1,
            comment_only_count: 0,
            non_compliant_count: 0,
            total_cols: 10,
          },
          "dwd.t_uncached": {
            bound_count: 2,
            compliant_count: 2,
            partial_compliant_count: 0,
            comment_only_count: 0,
            non_compliant_count: 0,
            total_cols: 4,
          },
        },
        tables: [
          {
            ok: true,
            table: { schema_name: "dwd", table_name: "t_mix" },
            summary: { total_cols: 10, bound_cols: 7, compliant_cols: 6, partial_compliant_cols: 1, comment_only_cols: 0, non_compliant_cols: 0, unbound_cols: 3, coverage_pct: 70 },
            columns: [
              { ordinal_position: 1, column_name: "c_0", data_type: "VARCHAR(32)", std_code: "STD_1", compliance_status: "COMPLIANT" },
            ],
          },
        ],
        aggregate: {
          checked_tables: body.scope === "all_schemas" ? 4 : 3,
          total_cols: body.scope === "all_schemas" ? 28 : 22,
          compliant_cols: 8,
          partial_compliant_cols: 1,
          comment_only_cols: 0,
          non_compliant_cols: 0,
          unbound_cols: body.scope === "all_schemas" ? 19 : 13,
        },
        message: body.scope === "all_schemas" ? "全库 Schema 刷新并比对完成" : "Schema「dwd」刷新并比对完成",
      }),
    };
  }
  return {
    ok: true,
    status: 200,
    headers: new Map([["content-type", "application/json"]]),
    json: async () => ({ ok: true, items: [], summary: {} }),
  };
};

const root = process.argv[1];
const imp = (rel) => import(pathToFileURL(path.join(root, rel)).href);

const { store } = await imp("static/js/core/state.js");
const { StandardMigratorView } = await imp("static/js/views/standard_migrator_view.js");

store.updateConnections([
  { connection_id: "c1", name: "测试数仓", db_type: "DWS", default_schema: "dwd", effective_default_schema: "dwd" },
]);
store.updateCatalogTree("c1", {
  schemas: [{ schema_name: "dwd" }],
  tables: [
    { schema_name: "dwd", table_name: "t_mix", object_type: "TABLE", col_count: 10 },
    { schema_name: "dwd", table_name: "t_unbound", object_type: "TABLE", col_count: 8 },
    { schema_name: "dwd", table_name: "t_uncached", object_type: "TABLE", col_count: 0 },
  ],
});

const mv = new StandardMigratorView();
mv.activeConnId = "c1";
mv.selectedSchema = "dwd";
mv.activeSchema = "dwd";
mv.activeTable = "t_mix";
mv.tableStats = {
  "dwd.t_mix": {
    bound_count: 7,
    compliant_count: 5,
    partial_compliant_count: 2,
    comment_only_count: 0,
    non_compliant_count: 0,
    total_cols: 10,
  },
  "dwd.t_uncached": {
    bound_count: 2,
    compliant_count: 2,
    partial_compliant_count: 0,
    comment_only_count: 0,
    non_compliant_count: 0,
    total_cols: 0,
  },
};
await mv.tree.setActiveConnection("c1", { expand: true });
mv.render();

if (mv.sidebarMount.children.length !== 1 || mv.sidebarMount.children[0] !== mv.treeMount) {
  throw new Error("sidebarMount should only contain treeMount after moving settings to drawer");
}
if (mv.drawerOpen !== false || mv.settingsDrawerMount.classList.contains("is-open") || mv.settingsDrawerMount.getAttribute("aria-hidden") !== "true") {
  throw new Error("Settings drawer must be collapsed by default");
}
const toggleBtn = mv.tablistMount.querySelector('[data-action="toggle_settings_drawer"]');
if (!toggleBtn || toggleBtn.getAttribute("aria-expanded") !== "false") {
  throw new Error("Missing or invalid drawer toggle button in tablist");
}
toggleBtn.dispatchEvent({ type: "click" });
if (!mv.drawerOpen || !mv.settingsDrawerMount.classList.contains("is-open") || mv.settingsDrawerMount.getAttribute("aria-hidden") !== "false") {
  throw new Error("Clicking toggle button did not open settings drawer");
}
if (toggleBtn.getAttribute("aria-expanded") !== "true") {
  throw new Error("Toggle button aria-expanded should update to true");
}
const closeBtn = mv.settingsDrawerMount.querySelector('[data-action="close_settings_drawer"]');
if (!closeBtn) throw new Error("Missing close button in settings drawer");
closeBtn.dispatchEvent({ type: "click" });
if (mv.drawerOpen || mv.settingsDrawerMount.classList.contains("is-open")) {
  throw new Error("Clicking close button did not collapse settings drawer");
}
toggleBtn.dispatchEvent({ type: "click" });

const getSwitch = (key) => mv.settingsDrawerMount.querySelector(`input[data-stat-toggle="${key}"]`);
const getBadgeFor = (tblName) => {
  const row = mv.tree.treeBody.querySelector(`[data-table-key="c1::dwd::${tblName}"]`);
  if (!row) throw new Error(`Missing tree row for ${tblName}`);
  return row.children.find((ch) => ch.classList?.contains?.("badge")) || null;
};
const textOf = (n) => (n ? (n.textContent || "") + (n.children || []).map(textOf).join("") : "");

const swPartial = getSwitch("ignore_partial");
const swUnbound = getSwitch("ignore_unbound");
if (!swPartial || !swUnbound) throw new Error("Missing drawer stat switches");
if (swPartial.getAttribute("role") !== "switch" || swUnbound.getAttribute("role") !== "switch") {
  throw new Error("Switches must have role='switch'");
}
if (!swPartial.checked || !swUnbound.checked) {
  throw new Error("Both switches must default to ON");
}
if (swPartial.getAttribute("aria-checked") !== "true" || swUnbound.getAttribute("aria-checked") !== "true") {
  throw new Error("Both switches must default aria-checked='true'");
}
const cardTxt = textOf(mv.settingsDrawerMount);
if (!cardTxt.includes("当前库落标标准") || !cardTxt.includes("忽略部分落标") || !cardTxt.includes("忽略未绑标字段") || !cardTxt.includes("全 Schema 刷新与落标比对")) {
  throw new Error(`Missing expected sections in settings drawer: ${cardTxt}`);
}

// State 1: (true, true) 默认态
let bMix = getBadgeFor("t_mix");
let bUnb = getBadgeFor("t_unbound");
let bUnc = getBadgeFor("t_uncached");
if (!bMix || bMix.textContent !== "7/7" || !bMix.classList.contains("badge-success")) {
  throw new Error(`State(T,T) t_mix expected 7/7 badge-success, got ${bMix?.textContent} ${bMix?.className}`);
}
if (bUnb !== null) throw new Error("State(T,T) t_unbound should hide badge");
if (!bUnc || bUnc.textContent !== "2/2" || !bUnc.classList.contains("badge-success")) {
  throw new Error(`State(T,T) t_uncached expected 2/2 badge-success, got ${bUnc?.textContent}`);
}

// State 2: (false, true) 关闭「忽略部分落标」
swPartial.checked = false;
swPartial.dispatchEvent({ type: "change" });
if (swPartial.getAttribute("aria-checked") !== "false") throw new Error("aria-checked did not update to false");
bMix = getBadgeFor("t_mix");
bUnb = getBadgeFor("t_unbound");
if (!bMix || bMix.textContent !== "5/7" || !bMix.classList.contains("badge-warn")) {
  throw new Error(`State(F,T) t_mix expected 5/7 badge-warn, got ${bMix?.textContent} ${bMix?.className}`);
}
if (bUnb !== null) throw new Error("State(F,T) t_unbound should still hide badge");

// State 3: (true, false) 开启「忽略部分落标」，关闭「忽略未绑标字段」
swPartial.checked = true;
swPartial.dispatchEvent({ type: "change" });
swUnbound.checked = false;
swUnbound.dispatchEvent({ type: "change" });
bMix = getBadgeFor("t_mix");
bUnb = getBadgeFor("t_unbound");
bUnc = getBadgeFor("t_uncached");
if (!bMix || bMix.textContent !== "7/10" || !bMix.classList.contains("badge-info")) {
  throw new Error(`State(T,F) t_mix expected 7/10 badge-info, got ${bMix?.textContent} ${bMix?.className}`);
}
if (!bUnb || bUnb.textContent !== "0/8" || bUnb.classList.contains("badge-warn") || bUnb.classList.contains("badge-success")) {
  throw new Error(`State(T,F) t_unbound expected 0/8 neutral badge, got ${bUnb?.textContent} ${bUnb?.className}`);
}
if (!bUnc || bUnc.textContent !== "2/2" || !bUnc.classList.contains("badge-info") || !(bUnc.title || "").includes("物理表总列数尚未缓存")) {
  throw new Error(`State(T,F) t_uncached expected 2/2 badge-info with uncached hint, got ${bUnc?.textContent} ${bUnc?.className} ${bUnc?.title}`);
}

// State 4: (false, false) 全部关闭
swPartial.checked = false;
swPartial.dispatchEvent({ type: "change" });
bMix = getBadgeFor("t_mix");
bUnb = getBadgeFor("t_unbound");
if (!bMix || bMix.textContent !== "5/10" || !bMix.classList.contains("badge-warn")) {
  throw new Error(`State(F,F) t_mix expected 5/10 badge-warn, got ${bMix?.textContent} ${bMix?.className}`);
}
if (!bUnb || bUnb.textContent !== "0/8") {
  throw new Error(`State(F,F) t_unbound expected 0/8, got ${bUnb?.textContent}`);
}

// 持久化校验：新建实例自动恢复 localStorage 中的关闭状态，且抽屉默认收起
if (storageMap.get("dataog:standard_migrator:ignore_partial") !== "0" || storageMap.get("dataog:standard_migrator:ignore_unbound") !== "0") {
  throw new Error("Switch states were not persisted to localStorage");
}

// 验证抽屉内「全 Schema 刷新与落标比对」交互（指定 Schema + 全库 Schema）
const schemaSelect = mv.settingsDrawerMount.querySelector('select[data-schema-refresh-select="true"]');
const refreshBtn = mv.settingsDrawerMount.querySelector('button[data-action="refresh_schema_compliance"]');
if (!schemaSelect || !refreshBtn) throw new Error("Missing schema refresh controls in drawer");
await mv.runSchemaRefreshCompliance();
if (complianceCalls.length !== 1 || complianceCalls[0].scope !== "schema" || complianceCalls[0].schema_name !== "dwd" || !complianceCalls[0].refresh_catalog || !complianceCalls[0].force_refresh) {
  throw new Error(`Unexpected schema refresh payload: ${JSON.stringify(complianceCalls)}`);
}
const summaryEl = mv.settingsDrawerMount.querySelector('[data-schema-refresh-summary="true"]');
if (!summaryEl || !textOf(summaryEl).includes("dwd · 3 表 / 22 列")) {
  throw new Error(`Missing or invalid schema refresh summary card: ${textOf(summaryEl)}`);
}
const updatedCat = store.state.catalogTrees.c1;
const uncachedAfter = (updatedCat?.tables || []).find((t) => t.table_name === "t_uncached");
if (!uncachedAfter || uncachedAfter.col_count !== 4) {
  throw new Error(`Expected catalog col_count to update to 4, got ${JSON.stringify(uncachedAfter)}`);
}
if (mv.tableCheck?.summary?.compliant_cols !== 6) {
  throw new Error(`Expected active tableCheck to sync after schema refresh, got ${JSON.stringify(mv.tableCheck?.summary)}`);
}

const schemaSelect2 = mv.settingsDrawerMount.querySelector('select[data-schema-refresh-select="true"]');
schemaSelect2.value = "__ALL__";
schemaSelect2.dispatchEvent({ type: "change" });
await mv.runSchemaRefreshCompliance();
if (complianceCalls.length !== 2 || complianceCalls[1].scope !== "all_schemas" || !complianceCalls[1].refresh_catalog) {
  throw new Error(`Expected all_schemas refresh payload, got ${JSON.stringify(complianceCalls[1])}`);
}
mv.destroy();

const mv2 = new StandardMigratorView();
mv2.render();
const swP2 = mv2.settingsDrawerMount.querySelector('input[data-stat-toggle="ignore_partial"]');
const swU2 = mv2.settingsDrawerMount.querySelector('input[data-stat-toggle="ignore_unbound"]');
if (mv2.ignorePartial !== false || mv2.ignoreUnbound !== false || swP2.checked !== false || swU2.checked !== false) {
  throw new Error("New StandardMigratorView instance did not restore persisted switch states");
}
if (swP2.getAttribute("aria-checked") !== "false" || swU2.getAttribute("aria-checked") !== "false") {
  throw new Error("Restored switches should preserve aria-checked='false'");
}
mv2.destroy();
console.log("SIDEBAR_STAT_TOGGLES_OK");
process.exit(0);
"""
        proc = subprocess.run(
            [node_bin, "--input-type=module", "-e", node_script, project_root],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node 前端侧栏统计开关验证失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("SIDEBAR_STAT_TOGGLES_OK", proc.stdout)

    def test_standard_dict_perf_and_an_as_fields(self) -> None:
        """验证「1. 标准字典」性能优化（无关键词索引排序、include_summary=false、CSS 去重绘、DOM/焦点保持、IME 防抖、AbortController、惰性实例化与销毁）及模板 AN–AS 栏位精准对齐."""
        import shutil
        import subprocess

        # 1. 后端验证：无关键词走主键索引排序（无 TEMP B-TREE）、include_summary=false 跳过汇总查询、PUT 保存完整 AN-AS 6 列
        with tempfile.TemporaryDirectory() as tmpdir:
            ctx = PlatformContext(private_root=tmpdir, legacy_data_dir="")
            try:
                app = create_app(ctx=ctx)
                client = TestClient(app)

                ctx.standard_catalog.upsert_item(
                    {
                        "std_code": "STD_AN_AS_01",
                        "cn_name": "客户号",
                        "en_abbr": "cust_no",
                        "cat_l1": "基础信息",
                        "type_mysql": "VARCHAR(32)",
                        "type_oracle": "VARCHAR2(32)",
                        "type_dameng": "VARCHAR(32)",
                        "type_ob_oracle": "VARCHAR2(40)",
                        "type_ob_mysql": "VARCHAR(40)",
                        "type_argodb": "STRING",
                        "type_oceanbase": "VARCHAR(40)",
                        "type_dw_mart": "VARCHAR2(40)",
                        "type_dws": "NVARCHAR2(40)",
                        "extra_attrs": {"dict_type": "基础标准"},
                    }
                )
                ctx.standard_catalog.upsert_item(
                    {
                        "std_code": "STD_AN_AS_02",
                        "cn_name": "账户金额",
                        "en_abbr": "acct_amt",
                        "type_dws": "DECIMAL(18,2)",
                    }
                )

                with ctx.store.module_db() as conn:
                    plan_rows = conn.execute(
                        "EXPLAIN QUERY PLAN SELECT * FROM standard_dictionary ORDER BY std_code ASC LIMIT ? OFFSET ?",
                        (50, 0),
                    ).fetchall()
                plan_txt = " | ".join(str(dict(r)) for r in plan_rows)
                self.assertNotIn("USE TEMP B-TREE FOR ORDER BY", plan_txt)

                r_default = client.get("/api/platform/standards?page=1&page_size=50")
                self.assertEqual(r_default.status_code, 200)
                d_default = r_default.json()
                self.assertIn("summary", d_default)
                self.assertEqual(d_default["summary"]["total_count"], 2)

                r_no_sum = client.get("/api/platform/standards?page=1&page_size=50&include_summary=false")
                self.assertEqual(r_no_sum.status_code, 200)
                d_no_sum = r_no_sum.json()
                self.assertNotIn("summary", d_no_sum)
                self.assertEqual(d_no_sum["total"], 2)

                r_put = client.put(
                    "/api/platform/standards/items/STD_AN_AS_01",
                    json={
                        "std_code": "STD_AN_AS_01",
                        "cn_name": "客户号",
                        "en_abbr": "cust_no",
                        "cat_l1": "基础信息",
                        "type_mysql": "VARCHAR(32)",
                        "type_oracle": "VARCHAR2(32)",
                        "type_dameng": "VARCHAR(32)",
                        "type_ob_oracle": "VARCHAR2(64)",
                        "type_ob_mysql": "VARCHAR(64)",
                        "type_argodb": "VARCHAR(64)",
                        "type_oceanbase": "VARCHAR(64)",
                        "type_dw_mart": "VARCHAR2(64)",
                        "type_dws": "NVARCHAR2(64)",
                        "extra_attrs": {"dict_type": "基础标准"},
                    },
                )
                self.assertEqual(r_put.status_code, 200)
                saved = r_put.json()["item"]
                self.assertEqual(saved["type_ob_oracle"], "VARCHAR2(64)")
                self.assertEqual(saved["type_ob_mysql"], "VARCHAR(64)")
                self.assertEqual(saved["type_argodb"], "VARCHAR(64)")
                self.assertEqual(saved["type_oceanbase"], "VARCHAR(64)")
                self.assertEqual(saved["type_dw_mart"], "VARCHAR2(64)")
                self.assertEqual(saved["type_dws"], "NVARCHAR2(64)")
                self.assertEqual(saved["type_mysql"], "VARCHAR(32)")
                self.assertEqual(saved["cat_l1"], "基础信息")
                self.assertEqual(saved["extra_attrs"].get("dict_type"), "基础标准")
            finally:
                ctx.close()

        # 2. CSS 校验：移除 dialog::backdrop 全屏高斯模糊、保留 .form-section-title
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(project_root, "static", "css", "workbench.css"), "r", encoding="utf-8") as fh:
            css_text = fh.read()
        backdrop_idx = css_text.index("dialog::backdrop {")
        backdrop_block = css_text[backdrop_idx : css_text.index("}", backdrop_idx) + 1]
        self.assertNotIn("backdrop-filter:", backdrop_block)
        self.assertIn(".form-section-title", css_text)

        # 3. Node.js 前端 E2E 验证：惰性实例化、DOM/光标保持、IME/AbortController、AN-AS 栏位与完整字段保留、预览不串列、销毁回收
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("Node.js 未安装，跳过前端标准字典端到端验证")

        node_script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

class MockNode {
  constructor(tag = "div") {
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.attributes = new Map();
    this.listeners = new Map();
    this.style = {};
    this.dataset = {};
    this.className = "";
    this.value = "";
    this.textContent = "";
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.indeterminate = false;
    this.open = false;
    this.returnValue = "";
    this.scrollTop = 0;
    this.scrollLeft = 0;
    this.parentNode = null;
    const self = this;
    this.classList = {
      add(...cs) { self.className = [...new Set([...(self.className||"").split(/\s+/).filter(Boolean), ...cs])].join(" "); },
      remove(...cs) { const s = new Set(cs); self.className = (self.className||"").split(/\s+/).filter(x => x && !s.has(x)).join(" "); },
      toggle(c, f) { const has = (self.className||"").split(/\s+/).includes(c); const on = f === undefined ? !has : Boolean(f); if (on) this.add(c); else this.remove(c); },
      contains(c) { return (self.className||"").split(/\s+/).includes(c); },
    };
  }
  appendChild(c) { if (c) { c.parentNode = this; this.children.push(c); } return c; }
  replaceChildren(...ns) {
    for (const old of this.children) old.parentNode = null;
    this.children = ns.filter(Boolean);
    this.children.forEach(c => c.parentNode = this);
  }
  setAttribute(k, v) { this.attributes.set(k, String(v)); }
  getAttribute(k) { return this.attributes.get(k) ?? null; }
  addEventListener(e, fn) { (this.listeners.get(e) || this.listeners.set(e, []).get(e)).push(fn); }
  removeEventListener(e, fn) { const arr = this.listeners.get(e); if (arr) this.listeners.set(e, arr.filter(x => x !== fn)); }
  dispatchEvent(ev) {
    const e = { target: this, currentTarget: this, preventDefault() {}, stopPropagation() {}, ...ev };
    for (const fn of [...(this.listeners.get(e.type) || [])]) fn(e);
  }
  _matches(sel) {
    if (!sel) return false;
    const tagMatch = sel.match(/^([a-zA-Z0-9_-]+)/);
    if (tagMatch && this.tagName !== tagMatch[1].toUpperCase()) return false;
    const attrRe = /\[([^\]=]+)(?:="([^"]*)")?\]/g;
    let m;
    while ((m = attrRe.exec(sel)) !== null) {
      const attr = m[1];
      const expected = m[2];
      const actual = this.attributes.get(attr) ?? null;
      if (actual === null) return false;
      if (expected !== undefined && actual !== expected) return false;
    }
    return true;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) {
    const out = [];
    const walk = (node) => {
      for (const ch of node.children || []) {
        if (ch._matches?.(sel)) out.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
  focus() { globalThis.document.activeElement = this; }
  showModal() { this.open = true; }
  close(v) { this.open = false; this.returnValue = v || ""; }
  contains(n) { return this === n || this.children.some(c => c.contains?.(n)); }
}

const byId = new Map();
for (const id of [
  "global-modal", "global-modal-title", "global-modal-body", "global-modal-footer", "global-modal-close", "toast-root",
]) {
  const n = new MockNode(id === "global-modal" ? "dialog" : "div");
  n.id = id;
  byId.set(id, n);
}

globalThis.Node = MockNode;
globalThis.HTMLDialogElement = class HTMLDialogElement {};
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.window = { innerWidth: 1440, innerHeight: 900, addEventListener() {}, removeEventListener() {} };
globalThis.document = {
  head: new MockNode("head"),
  body: new MockNode("body"),
  activeElement: null,
  createElement: (tag) => new MockNode(tag),
  createElementNS: (_ns, tag) => new MockNode(tag),
  createTextNode: (t) => Object.assign(new MockNode("#text"), { textContent: String(t) }),
  getElementById: (id) => byId.get(id) || null,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener() {},
  removeEventListener() {},
};

const fetchCalls = [];
let holdFirstSearch = null;
const sampleItems = [
  {
    std_code: "STD001",
    cn_name: "客户号",
    en_abbr: "cust_id",
    cat_l1: "基础域",
    reg_category: "业务数据",
    data_category: "编码类",
    domain_name: "客户域",
    type_mysql: "VARCHAR(32)",
    type_oracle: "VARCHAR2(32)",
    type_dameng: "VARCHAR(32)",
    type_ob_oracle: "",
    type_ob_mysql: "VARCHAR(40)",
    type_argodb: "STRING",
    type_oceanbase: "VARCHAR(40)",
    type_dw_mart: "VARCHAR2(40)",
    type_dws: "NVARCHAR2(40)",
    is_standard_dict: "1",
    extra_attrs: { dict_type: "核心" },
  },
];

globalThis.fetch = async (url, init = {}) => {
  const u = String(url);
  const rec = { url: u, method: init.method || "GET", body: init.body || "", signal: init.signal || null };
  fetchCalls.push(rec);
  if (u.includes("keyword=hold")) {
    await new Promise((resolve) => { holdFirstSearch = resolve; });
  }
  if (u.includes("/api/platform/standards/items/") && rec.method === "PUT") {
    const parsed = JSON.parse(rec.body || "{}");
    return {
      ok: true, status: 200, headers: new Map([["content-type", "application/json"]]),
      json: async () => ({ ok: true, item: parsed, message: "已更新" }),
    };
  }
  const hasSummary = !u.includes("include_summary=false");
  const payload = {
    ok: true,
    items: sampleItems,
    total: 1,
    page: 1,
    page_size: 50,
    total_pages: 1,
  };
  if (hasSummary) {
    payload.summary = {
      total_count: 1,
      filename: "dict.xlsx",
      reg_categories: [{ value: "业务数据", count: 1 }],
      data_categories: [{ value: "编码类", count: 1 }],
    };
  }
  return {
    ok: true, status: 200, headers: new Map([["content-type", "application/json"]]),
    json: async () => payload,
  };
};

const root = process.argv[1];
const imp = (rel) => import(pathToFileURL(path.join(root, rel)).href);

const { StandardView } = await imp("static/js/views/standard_view.js");
const { StandardDictView } = await imp("static/js/views/standard_dict_view.js");

// A. StandardView 惰性实例化兄弟页面（v5.0 仅保留 3 步：标准字典 / 落标贯标 / 代码调整）
const sv = new StandardView();
if (sv._migratorPane !== null || sv._codeAdjustPane !== null) {
  throw new Error("StandardView should lazily instantiate migratorPane and codeAdjustPane");
}
const host = new MockNode("div");
await sv.mount(host, { mode: "dictionary" }, () => {});
if (sv._migratorPane !== null || sv._codeAdjustPane !== null) {
  throw new Error("Mounting dictionary mode must NOT instantiate migratorPane or codeAdjustPane");
}

// B. StandardDictView 首次加载带 summary，搜索/翻页带 include_summary=false，不触发冗余 onStateUpdate 且不重建 DOM
fetchCalls.length = 0;
let stateUpdates = 0;
const dv = new StandardDictView({ onStateUpdate: () => { stateUpdates += 1; } });
await dv.ensureLoaded();
if (fetchCalls.length !== 1 || fetchCalls[0].url.includes("include_summary=false")) {
  throw new Error(`Initial load should fetch summary once, got ${fetchCalls[0]?.url}`);
}
if (stateUpdates !== 1) {
  throw new Error(`Expected 1 onStateUpdate on initial load, got ${stateUpdates}`);
}

const initialSubbar = dv.subbarMount;
const initialInput = dv.searchInput;
const initialGridRoot = dv._grid.root;
initialInput.focus();

// IME 输入法保护：compositionstart 期间不触发检索
initialInput.dispatchEvent({ type: "compositionstart" });
initialInput.value = "kh";
initialInput.dispatchEvent({ type: "input" });
await new Promise((r) => setTimeout(r, 280));
if (fetchCalls.length !== 1) {
  throw new Error("IME compositionstart must suppress search requests until compositionend");
}
initialInput.value = "客户";
initialInput.dispatchEvent({ type: "compositionend" });
await new Promise((r) => setTimeout(r, 280));
if (fetchCalls.length !== 2 || !fetchCalls[1].url.includes("include_summary=false")) {
  throw new Error(`Search should pass include_summary=false, got ${fetchCalls[1]?.url}`);
}
if (stateUpdates !== 1) {
  throw new Error(`Search must NOT trigger redundant header rebuild onStateUpdate, got ${stateUpdates}`);
}
if (dv.subbarMount !== initialSubbar || dv.searchInput !== initialInput || dv._grid.root !== initialGridRoot || globalThis.document.activeElement !== initialInput) {
  throw new Error("Search must preserve subbarMount, searchInput focus, and _grid.root instance");
}

// C. AbortController 取消并发旧请求
initialInput.value = "hold";
initialInput.dispatchEvent({ type: "input" });
await new Promise((r) => setTimeout(r, 260));
const heldReq = fetchCalls.find((c) => c.url.includes("keyword=hold"));
if (!heldReq || !heldReq.signal) throw new Error("Missing AbortSignal on search request");
initialInput.value = "next";
initialInput.dispatchEvent({ type: "input" });
await new Promise((r) => setTimeout(r, 260));
if (!heldReq.signal.aborted) {
  throw new Error("Rapid search did not abort previous in-flight request");
}
holdFirstSearch?.();

// D. 预览下拉包含 type_oceanbase (AQ)，切到 type_ob_oracle (AN) 空值显示 "-" 而非误显示 type_dws
const optValues = dv.typeColSelect.querySelectorAll("option").map((o) => o.value);
if (!optValues.includes("type_oceanbase")) {
  throw new Error(`PREVIEW_TYPE_COLS missing type_oceanbase, got ${JSON.stringify(optValues)}`);
}
dv.typeColSelect.value = "type_ob_oracle";
dv.typeColSelect.dispatchEvent({ type: "change" });
const firstRowTds = dv._grid.root.querySelectorAll("tbody tr")[0].querySelectorAll("td");
const cellText = (n) => (n ? (n.textContent || "") + (n.children || []).map(cellText).join("") : "");
if (cellText(firstRowTds[3]) !== "-") {
  throw new Error(`Empty type_ob_oracle cell should display '-', got ${cellText(firstRowTds[3])}`);
}

// E. 弹窗仅维护模板 AN-AS 6 列且保留未在表单中的历史字段
dv.openEditItemModal(sampleItems[0]);
const modalBody = byId.get("global-modal-body");
const labels = modalBody.querySelectorAll("label").map((l) => l.textContent);
const expectedAnAs = [
  "ocenbase-oracle数据格式 (AN)",
  "ocenbase-mysql数据格式 (AO)",
  "argodb数据格式 (AP)",
  "ocenbase数据格式 (AQ)",
  "数据仓库 集市 (AR)",
  "仓库DWS数据格式 (AS)",
];
const foundAnAs = labels.filter((l) => expectedAnAs.includes(l));
if (JSON.stringify(foundAnAs) !== JSON.stringify(expectedAnAs)) {
  throw new Error(`Modal AN-AS labels mismatch.\nExpected: ${JSON.stringify(expectedAnAs)}\nActual: ${JSON.stringify(labels)}`);
}
for (const forbidden of ["MySQL 物理类型", "Oracle 物理类型", "达梦 DM8 格式"]) {
  if (labels.includes(forbidden)) {
    throw new Error(`Modal must NOT render legacy type field: ${forbidden}`);
  }
}

// 修改 AQ (ocenbase数据格式) 并保存，验证 AN-AS 全 6 列与历史 type_mysql/cat_l1/extra_attrs 一并保留
const aqLabel = modalBody.querySelectorAll("label").find((l) => l.textContent === "ocenbase数据格式 (AQ)");
const aqInput = aqLabel.parentNode.querySelector("input");
aqInput.value = "VARCHAR(128)";
aqInput.dispatchEvent({ type: "input" });
const saveBtn = byId.get("global-modal-footer").querySelectorAll("button").find((b) => b.textContent === "保存修改");
saveBtn.dispatchEvent({ type: "click" });
await new Promise((r) => setTimeout(r, 30));

const putCall = fetchCalls.find((c) => c.method === "PUT");
if (!putCall) throw new Error("Expected PUT /standards/items/STD001 on save");
const putBody = JSON.parse(putCall.body);
if (
  putBody.type_oceanbase !== "VARCHAR(128)" ||
  putBody.type_ob_mysql !== "VARCHAR(40)" ||
  putBody.type_argodb !== "STRING" ||
  putBody.type_dw_mart !== "VARCHAR2(40)" ||
  putBody.type_dws !== "NVARCHAR2(40)" ||
  putBody.type_mysql !== "VARCHAR(32)" ||
  putBody.cat_l1 !== "基础域" ||
  putBody.extra_attrs?.dict_type !== "核心"
) {
  throw new Error(`Saved payload lost fields or failed AN-AS edit: ${JSON.stringify(putBody)}`);
}

// F. destroy 彻底释放内存引用
sv.destroy();
dv.destroy();
if (!dv._destroyed || dv._grid !== null || dv.items.length !== 0) {
  throw new Error("destroy() did not release items or _grid");
}

console.log("STANDARD_DICT_PERF_AND_AN_AS_OK");
process.exit(0);
"""
        proc = subprocess.run(
            [node_bin, "--input-type=module", "-e", node_script, project_root],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node 前端标准字典性能与 AN-AS 栏位验证失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("STANDARD_DICT_PERF_AND_AN_AS_OK", proc.stdout)

    def test_schema_refresh_and_compliance_recheck(self) -> None:
        """验证全 Schema 刷新并比对落标接口：自动刷新目录发现新表、重抓最新列结构并更新 col_count 与落标统计."""
        import sqlite3

        with tempfile.TemporaryDirectory() as tmpdir:
            sqlite_path = os.path.join(tmpdir, "schema_refresh_demo.db")
            with sqlite3.connect(sqlite_path) as sconn:
                sconn.execute(
                    "CREATE TABLE cust_info (cust_no TEXT, acct_amt REAL)"
                )
                sconn.commit()

            ctx = PlatformContext(private_root=tmpdir, legacy_data_dir="")
            try:
                app = create_app(ctx=ctx)
                client = TestClient(app)

                ctx.standard_catalog.upsert_item(
                    {
                        "std_code": "STD_CUST_NO",
                        "cn_name": "客户号",
                        "en_abbr": "cust_no",
                        "type_dws": "VARCHAR(32)",
                    }
                )
                ctx.standard_catalog.upsert_item(
                    {
                        "std_code": "STD_ACCT_AMT",
                        "cn_name": "账户金额",
                        "en_abbr": "acct_amt",
                        "type_dws": "DECIMAL(18,2)",
                    }
                )

                r_conn = client.post(
                    "/api/platform/connections",
                    json={
                        "name": "Schema刷新测试库",
                        "db_type": "SQLITE",
                        "sqlite_path": sqlite_path,
                    },
                )
                self.assertEqual(r_conn.status_code, 200)
                cid = r_conn.json()["connection"]["connection_id"]

                # 先拉取一次旧目录缓存并绑定字段
                r_cat1 = client.post(f"/api/platform/metadata/{cid}/refresh", json={})
                self.assertEqual(r_cat1.status_code, 200)

                r_save = client.post(
                    "/api/modules/standard_migrator/bindings/save",
                    json={
                        "connection_id": cid,
                        "format_profile": "type_dws",
                        "active_schema": "main",
                        "active_table": "cust_info",
                        "bindings": [
                            {
                                "schema_name": "main",
                                "table_name": "cust_info",
                                "column_name": "cust_no",
                                "std_code": "STD_CUST_NO",
                            },
                            {
                                "schema_name": "main",
                                "table_name": "cust_info",
                                "column_name": "acct_amt",
                                "std_code": "STD_ACCT_AMT",
                            },
                        ],
                    },
                )
                self.assertEqual(r_save.status_code, 200)

                # 在底层库新增第二张表 + 修改第一张表结构（新增一列并重命名 acct_amt）
                with sqlite3.connect(sqlite_path) as sconn:
                    sconn.execute("ALTER TABLE cust_info RENAME COLUMN acct_amt TO balance_amt")
                    sconn.execute("ALTER TABLE cust_info ADD COLUMN branch_code TEXT")
                    sconn.execute(
                        "CREATE TABLE order_fact (order_id INTEGER, cust_no TEXT, order_dt TEXT)"
                    )
                    sconn.commit()

                # 1. 按 Schema 刷新并全量比对落标
                r_sch = client.post(
                    "/api/modules/standard_migrator/bindings/check-compliance",
                    json={
                        "connection_id": cid,
                        "scope": "schema",
                        "schema_name": "main",
                        "schemas": ["main"],
                        "refresh_catalog": True,
                        "only_bound_tables": False,
                        "format_profile": "type_dws",
                        "force_refresh": True,
                    },
                )
                self.assertEqual(r_sch.status_code, 200)
                d_sch = r_sch.json()
                self.assertTrue(d_sch["ok"])
                self.assertEqual(d_sch["scope"], "schema")
                self.assertIn("main", d_sch["refreshed_schemas"])
                self.assertEqual(d_sch["aggregate"]["checked_tables"], 2)
                self.assertEqual(d_sch["aggregate"]["total_cols"], 6)
                self.assertEqual(d_sch["aggregate"]["bound_cols"], 1)
                cat_tables = {
                    t["table_name"]: t for t in (d_sch.get("catalog") or {}).get("tables", [])
                }
                self.assertIn("order_fact", cat_tables)
                self.assertEqual(cat_tables["cust_info"]["col_count"], 3)
                self.assertEqual(cat_tables["order_fact"]["col_count"], 3)
                self.assertEqual(d_sch["table_stats"]["main.cust_info"]["bound_count"], 1)

                # 2. 全库 Schema 刷新并比对落标
                r_all = client.post(
                    "/api/modules/standard_migrator/bindings/check-compliance",
                    json={
                        "connection_id": cid,
                        "scope": "all_schemas",
                        "refresh_catalog": True,
                        "only_bound_tables": False,
                        "format_profile": "type_dws",
                        "force_refresh": True,
                    },
                )
                self.assertEqual(r_all.status_code, 200)
                d_all = r_all.json()
                self.assertTrue(d_all["ok"])
                self.assertEqual(d_all["scope"], "all_schemas")
                self.assertEqual(d_all["aggregate"]["checked_tables"], 2)
                self.assertEqual(d_all["aggregate"]["total_cols"], 6)
            finally:
                ctx.close()

    def test_migrator_bindings_and_queue_sorting_across_filters_and_ignored_ui_via_node(self) -> None:
        """通过 Node.js 真实执行 StandardMigratorView + DataGrid + DatabaseTree，验证「2. 落标绑定与贯标」各筛选页签排序与忽略 Schema UI 交互."""
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("Node.js unavailable")

        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

const root = process.argv[1];
const importMod = (rel) => import(pathToFileURL(path.join(root, rel)).href);

class FakeNode {
  constructor(tag) {
    this.nodeType = 1;
    this.tagName = String(tag || "DIV").toUpperCase();
    this.children = [];
    this.style = {};
    this.dataset = {};
    this._attrs = {};
    this._listeners = {};
    this.className = "";
    this.textContent = "";
    this.value = "";
    this.checked = false;
    this.disabled = false;
    this.selected = false;
    this.scrollTop = 0;
    this.scrollLeft = 0;
    this.classList = {
      add: (...cls) => {
        const s = new Set(this.className.split(/\s+/).filter(Boolean));
        cls.forEach((c) => c && s.add(c));
        this.className = [...s].join(" ");
      },
      remove: (...cls) => {
        const s = new Set(this.className.split(/\s+/).filter(Boolean));
        cls.forEach((c) => s.delete(c));
        this.className = [...s].join(" ");
      },
      toggle: (c, force) => {
        const s = new Set(this.className.split(/\s+/).filter(Boolean));
        const has = s.has(c);
        const next = force === undefined ? !has : Boolean(force);
        if (next) s.add(c);
        else s.delete(c);
        this.className = [...s].join(" ");
        return next;
      },
      contains: (c) => this.className.split(/\s+/).includes(c),
    };
  }
  appendChild(c) {
    if (c && c._isFragment) {
      for (const ch of c.children) this.children.push(ch);
      c.children = [];
      return c;
    }
    this.children.push(c);
    return c;
  }
  replaceChildren(...nodes) {
    this.children = [];
    for (const n of nodes) this.appendChild(n);
  }
  setAttribute(k, v) { this._attrs[k] = String(v); }
  getAttribute(k) { return this._attrs[k] ?? null; }
  addEventListener(type, fn) {
    (this._listeners[type] ||= []).push(fn);
  }
  removeEventListener(type, fn) {
    this._listeners[type] = (this._listeners[type] || []).filter((f) => f !== fn);
  }
  dispatchEvent(ev) {
    const e = { target: this, currentTarget: this, stopPropagation() {}, preventDefault() {}, ...ev };
    for (const fn of [...(this._listeners[e.type] || [])]) fn(e);
  }
  click() { this.dispatchEvent({ type: "click" }); }
  contains(other) {
    if (other === this) return true;
    return this.children.some((c) => c.contains?.(other));
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (n) => {
      if (sel === "tr[data-row-key]" && n.tagName === "TR" && n.dataset?.rowKey !== undefined) out.push(n);
      else if (sel === "[data-table-key]" && n.dataset?.tableKey !== undefined) out.push(n);
      else if (sel === "[data-schema-key]" && n.dataset?.schemaKey !== undefined) out.push(n);
      for (const c of n.children || []) walk(c);
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

globalThis.Node = FakeNode;
globalThis.window = {
  innerWidth: 1400,
  addEventListener() {},
  removeEventListener() {},
  location: { origin: "http://127.0.0.1:18080" },
};
globalThis.document = {
  body: new FakeNode("body"),
  activeElement: null,
  createElement: (t) => new FakeNode(t),
  createElementNS: (_ns, t) => new FakeNode(t),
  createTextNode: (t) => { const n = new FakeNode("#text"); n.nodeType = 3; n.textContent = String(t); return n; },
  createDocumentFragment: () => { const f = new FakeNode("#frag"); f._isFragment = true; return f; },
  getElementById: () => null,
};
globalThis.localStorage = { _m: {}, getItem(k){ return this._m[k] ?? null; }, setItem(k,v){ this._m[k] = String(v); } };

const findAll = (node, pred, out = []) => {
  if (!node) return out;
  if (pred(node)) out.push(node);
  for (const ch of node.children || []) findAll(ch, pred, out);
  return out;
};
const rowKeysOf = (view) =>
  findAll(view.gridMount, (n) => n.tagName === "TR" && n.dataset?.rowKey !== undefined).map(
    (tr) => tr.dataset.rowKey
  );
const headerOf = (view, labelPrefix) =>
  findAll(view.gridMount, (n) => n.tagName === "TH" && n.textContent.startsWith(labelPrefix))[0];
const pillOf = (view, labelPrefix) =>
  findAll(view.subbarMount, (n) => n.tagName === "BUTTON" && n.className.includes("filter-pill") && n.textContent.startsWith(labelPrefix))[0];

let mockIgnored = [];
const fullSchemas = [
  { schema_name: "public", table_count: 1, view_count: 0 },
  { schema_name: "tmp_bak", table_count: 1, view_count: 0 },
];
const fullTables = [
  { schema_name: "public", table_name: "t_orders", object_type: "TABLE" },
  { schema_name: "tmp_bak", table_name: "t_tmp", object_type: "TABLE" },
];
const buildTree = () => {
  const ig = new Set(mockIgnored.map((s) => s.toLowerCase()));
  return {
    schemas: fullSchemas.filter((s) => !ig.has(s.schema_name.toLowerCase())),
    tables: fullTables.filter((t) => !ig.has(t.schema_name.toLowerCase())),
    ignored_schemas: [...mockIgnored],
  };
};
const buildConns = () => [
  {
    connection_id: "c1",
    name: "PgProd",
    db_type: "PGSQL",
    default_schema: "public",
    standard_format: "AUTO",
    ignored_schemas: [...mockIgnored],
  },
];

globalThis.fetch = async (url, opts = {}) => {
  const u = String(url);
  if (u.includes("/ignored-schemas")) {
    const body = JSON.parse(opts.body || "{}");
    mockIgnored = Array.isArray(body.ignored_schemas) ? body.ignored_schemas : [];
    const conns = buildConns();
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      json: async () => ({
        ok: true,
        connection: conns[0],
        connections: conns,
        catalog_tree: buildTree(),
        message: "ok",
      }),
    };
  }
  if (u.includes("/bindings/overview")) {
    const conns = buildConns();
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      json: async () => ({
        ok: true,
        active_connection_id: "c1",
        active_connection: conns[0],
        connections: conns,
        table_stats: {},
        format_profile: "AUTO",
      }),
    };
  }
  return {
    ok: true,
    status: 200,
    headers: { get: () => "application/json" },
    json: async () => ({ ok: true }),
  };
};

const { store } = await importMod("static/js/core/state.js");
const { StandardMigratorView } = await importMod("static/js/views/standard_migrator_view.js");

store.updateConnections(buildConns(), buildTree(), "c1");
const view = new StandardMigratorView();
view.loadedOnce = true;
view.activeConnId = "c1";
view.activeSchema = "public";
view.activeTable = "t_orders";
view.tree.expandedConns.add("c1");
view.tree.renderTreeBody();

view.tableCheck = {
  table: { schema_name: "public", table_name: "t_orders" },
  summary: {
    total_cols: 9,
    bound_cols: 7,
    compliant_cols: 2,
    comment_only_cols: 2,
    partial_compliant_cols: 0,
    non_compliant_cols: 3,
    unbound_cols: 2,
    coverage_pct: 77.8,
  },
  columns: [
    { ordinal_position: 1, column_name: "z_type_only", data_type: "varchar(10)", std_code: "STD_300", std_cn_name: "渠道码", std_en_abbr: "z_type_only", compliance_status: "NON_COMPLIANT", compliance_detail: "类型不符: 期望 VARCHAR(32)", name_ok: true, type_ok: false, comment_ok: true },
    { ordinal_position: 2, column_name: "a_name_and_type", data_type: "int", std_code: "STD_100", std_cn_name: "客户号", std_en_abbr: "cust_id", compliance_status: "NON_COMPLIANT", compliance_detail: "字段名不符；类型不符", name_ok: false, type_ok: false, comment_ok: true },
    { ordinal_position: 3, column_name: "m_name_only", data_type: "varchar(32)", std_code: "STD_200", std_cn_name: "机构号", std_en_abbr: "org_id", compliance_status: "NON_COMPLIANT", compliance_detail: "字段名不符", name_ok: false, type_ok: true, comment_ok: true },
    { ordinal_position: 4, column_name: "c_comm_b", data_type: "varchar(8)", std_code: "STD_402", std_cn_name: "币种", std_en_abbr: "c_comm_b", compliance_status: "COMMENT_ONLY", compliance_detail: "注释应包含「币种」", name_ok: true, type_ok: true, comment_ok: false },
    { ordinal_position: 5, column_name: "c_comm_a", data_type: "varchar(8)", std_code: "STD_401", std_cn_name: "状态", std_en_abbr: "c_comm_a", compliance_status: "COMMENT_ONLY", compliance_detail: "注释应包含「状态」", name_ok: true, type_ok: true, comment_ok: false },
    { ordinal_position: 6, column_name: "ok_b", data_type: "date", std_code: "STD_502", std_cn_name: "到期日", std_en_abbr: "ok_b", compliance_status: "COMPLIANT", compliance_detail: "", name_ok: true, type_ok: true, comment_ok: true },
    { ordinal_position: 7, column_name: "ok_a", data_type: "date", std_code: "STD_501", std_cn_name: "开户日", std_en_abbr: "ok_a", compliance_status: "COMPLIANT", compliance_detail: "", name_ok: true, type_ok: true, comment_ok: true },
    { ordinal_position: 8, column_name: "unb_z", data_type: "text", std_code: "", std_cn_name: "", std_en_abbr: "", compliance_status: "UNBOUND", compliance_detail: "", name_ok: false, type_ok: false, comment_ok: false },
    { ordinal_position: 9, column_name: "unb_a", data_type: "text", std_code: "", std_cn_name: "", std_en_abbr: "", compliance_status: "UNBOUND", compliance_detail: "", name_ok: false, type_ok: false, comment_ok: false },
  ],
};
view.render();

const assertEq = (actual, expected, msg) => {
  if (JSON.stringify(actual) !== JSON.stringify(expected)) {
    throw new Error(`${msg}\nExpected: ${JSON.stringify(expected)}\nActual:   ${JSON.stringify(actual)}`);
  }
};

// 1. 「全部」下：默认 `# ▲`，首次点击 `#` 立即降序；点击「绑定数据标准」空值不排首位
assertEq(headerOf(view, "#").getAttribute("aria-sort"), "ascending", "initial # should be ascending");
headerOf(view, "#").click();
assertEq(rowKeysOf(view)[0], "unb_a", "first click on # should immediately sort descending");
headerOf(view, "绑定数据标准").click();
assertEq(rowKeysOf(view)[0], "a_name_and_type", "std_code ASC should put bound code STD_100 first, not empty");
assertEq(rowKeysOf(view).slice(-2), ["unb_a", "unb_z"], "unbound rows sink to bottom on std_code ASC");

// 2. 切换至「未落标」筛选页签：4 个可排序列（#、库内字段、绑定数据标准、落标核验结果）正反排序全部生效！
pillOf(view, "未落标").click();
assertEq(rowKeysOf(view), ["a_name_and_type", "m_name_only", "z_type_only"], "kept std_code ASC in NON_COMPLIANT");

// 2a. 点击「落标核验结果」：按严重度（改名+改类型 -> 仅改名 -> 仅改类型）排序，再点反转
headerOf(view, "落标核验结果").click();
assertEq(rowKeysOf(view), ["a_name_and_type", "m_name_only", "z_type_only"], "NON_COMPLIANT compliance_status ASC");
headerOf(view, "落标核验结果").click();
assertEq(rowKeysOf(view), ["z_type_only", "m_name_only", "a_name_and_type"], "NON_COMPLIANT compliance_status DESC");

// 2b. 点击「库内字段」正/反序
headerOf(view, "库内字段").click();
assertEq(rowKeysOf(view), ["a_name_and_type", "m_name_only", "z_type_only"], "NON_COMPLIANT column_name ASC");
headerOf(view, "库内字段").click();
assertEq(rowKeysOf(view), ["z_type_only", "m_name_only", "a_name_and_type"], "NON_COMPLIANT column_name DESC");

// 2c. 点击「#」正/反序
headerOf(view, "#").click();
assertEq(rowKeysOf(view), ["z_type_only", "a_name_and_type", "m_name_only"], "NON_COMPLIANT ordinal ASC");
headerOf(view, "#").click();
assertEq(rowKeysOf(view), ["m_name_only", "a_name_and_type", "z_type_only"], "NON_COMPLIANT ordinal DESC");

// 2d. 点击「绑定数据标准」正/反序
headerOf(view, "绑定数据标准").click();
assertEq(rowKeysOf(view), ["a_name_and_type", "m_name_only", "z_type_only"], "NON_COMPLIANT std_code ASC");
headerOf(view, "绑定数据标准").click();
assertEq(rowKeysOf(view), ["z_type_only", "m_name_only", "a_name_and_type"], "NON_COMPLIANT std_code DESC");

// 3. 切换至「未绑标」和「仅差注释」：点击「落标核验结果」和「绑定数据标准」同样生效不僵死
pillOf(view, "未绑标").click();
headerOf(view, "绑定数据标准").click();
assertEq(rowKeysOf(view), ["unb_a", "unb_z"], "UNBOUND std_code ASC falls back to column_name");
headerOf(view, "绑定数据标准").click();
assertEq(rowKeysOf(view), ["unb_z", "unb_a"], "UNBOUND std_code DESC reverses cleanly");
headerOf(view, "落标核验结果").click();
assertEq(rowKeysOf(view), ["unb_a", "unb_z"], "UNBOUND compliance_status ASC");
headerOf(view, "落标核验结果").click();
assertEq(rowKeysOf(view), ["unb_z", "unb_a"], "UNBOUND compliance_status DESC");

pillOf(view, "仅差注释").click();
headerOf(view, "落标核验结果").click();
const commAsc = rowKeysOf(view);
headerOf(view, "落标核验结果").click();
assertEq(rowKeysOf(view), [...commAsc].reverse(), "COMMENT_ONLY compliance_status toggles cleanly");

// 4. 贯标队列视图在「待改」筛选下，策略/状态/危险等级列排序同样生效
view.subMode = "queue";
view.ws = {
  items: [
    { id: 11, schema_name: "public", table_name: "t_b", ordinal_position: 2, old_col_name: "c_comm", new_col_name: "c_comm", old_col_type: "varchar(32)", new_col_type: "varchar(32)", old_col_comment: "旧", new_col_comment: "新", risk_level: "L4", risk_rank: 4, risk_code: "COMMENT_ONLY", strategy: "DIRECT_ALTER", status: "PENDING" },
    { id: 12, schema_name: "public", table_name: "t_a", ordinal_position: 1, old_col_name: "c_ren", new_col_name: "cust_id", old_col_type: "varchar(16)", new_col_type: "varchar(32)", old_col_comment: "", new_col_comment: "客户号", risk_level: "L1", risk_rank: 1, risk_code: "RENAME", strategy: "TABLE_REBUILD", status: "PENDING" },
    { id: 13, schema_name: "public", table_name: "t_c", ordinal_position: 3, old_col_name: "c_typ", new_col_name: "c_typ", old_col_type: "int", new_col_type: "varchar(32)", old_col_comment: "", new_col_comment: "类型", risk_level: "L2", risk_rank: 2, risk_code: "TYPE_CHANGE", strategy: "DIRECT_ALTER", status: "PENDING" },
  ],
  summary: { total: 3, pending: 3 },
};
view.statusFilter = "PENDING";
view.render();
headerOf(view, "策略").click();
assertEq(rowKeysOf(view), ["12", "13", "11"], "Queue strategy ASC separates REBUILD -> ALTER -> COMMENT_ONLY");
headerOf(view, "策略").click();
assertEq(rowKeysOf(view), ["11", "13", "12"], "Queue strategy DESC reverses cleanly");
headerOf(view, "状态").click();
assertEq(rowKeysOf(view), ["12", "13", "11"], "Queue status ASC tie-breaks by risk_rank under PENDING filter");
headerOf(view, "状态").click();
assertEq(rowKeysOf(view), ["11", "13", "12"], "Queue status DESC reverses cleanly");

// 5. 目录树内一键忽略 Schema + 抽屉内恢复 Schema 闭环交互
const ignoreBtn = findAll(view.treeMount, (n) => n.tagName === "BUTTON" && n.dataset?.ignoreSchema === "tmp_bak")[0];
if (!ignoreBtn) throw new Error("Expected inline ignore button for tmp_bak schema in DatabaseTree");
ignoreBtn.click();
await new Promise((r) => setTimeout(r, 25));
assertEq(mockIgnored, ["tmp_bak"], "clicking tree ignore button persists tmp_bak");
const remainingSchemas = findAll(view.treeMount, (n) => n.dataset?.schemaKey !== undefined).map((n) => n.dataset.schemaKey);
assertEq(remainingSchemas, ["c1::public"], "tmp_bak disappears immediately from DatabaseTree");

view.toggleSettingsDrawer(true);
const restoreBtn = findAll(view.settingsDrawerMount, (n) => n.tagName === "BUTTON" && n.dataset?.restoreIgnoredSchema === "tmp_bak")[0];
if (!restoreBtn) throw new Error("Expected restore chip button for tmp_bak in settings drawer");
restoreBtn.click();
await new Promise((r) => setTimeout(r, 25));
assertEq(mockIgnored, [], "clicking restore chip removes tmp_bak from ignored schemas");
const restoredSchemas = findAll(view.treeMount, (n) => n.dataset?.schemaKey !== undefined).map((n) => n.dataset.schemaKey);
assertEq(restoredSchemas, ["c1::public", "c1::tmp_bak"], "tmp_bak reappears in DatabaseTree after restore");

view.destroy();
console.log("NODE_MIGRATOR_SORT_AND_IGNORE_OK");
"""
        proc = subprocess.run(
            [node_bin, "--input-type=module", "-e", script, project_root],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node.js StandardMigratorView 排序/忽略 Schema 验证失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("NODE_MIGRATOR_SORT_AND_IGNORE_OK", proc.stdout)

    def test_dynamic_adaptation_end_to_end_api_staging_and_reports(self) -> None:
        """端到端验证动态落标适配 API、实时试算、贯标入队防缩水/NVARCHAR2 DDL 生成及离线报告透传."""
        from core.platform.dialects import get_builtin_adaptation_preset
        from core.platform.models import ColumnMeta, TableMeta

        with tempfile.TemporaryDirectory() as tmpdir:
            app = create_app(private_root=tmpdir)
            ctx: PlatformContext = app.state.platform_ctx
            try:
                client = TestClient(app)

                prof = ctx.connection_hub.save_profile(
                    {
                        "connection_id": "conn-dws-adapt",
                        "name": "生产DWS库",
                        "db_type": "DWS",
                        "host": "10.0.0.88",
                        "port": 8000,
                        "dbname": "dw_prod",
                        "default_schema": "dwd",
                        "user": "dw",
                        "password": "pw",
                        "standard_format": "type_ob_mysql",
                    }
                )
                cid = prof.connection_id

                # 1. 导入官方字典条目（纯 OB-MySQL 概念长度）
                ctx.standard_catalog.upsert_item(
                    {
                        "std_code": "AD001",
                        "cn_name": "客户姓名",
                        "en_abbr": "CUST_NAME",
                        "data_category": "名称类",
                        "type_ob_mysql": "VARCHAR(30)",
                        "type_mysql": "VARCHAR(30)",
                    }
                )
                ctx.standard_catalog.upsert_item(
                    {
                        "std_code": "AD002",
                        "cn_name": "客户地址",
                        "en_abbr": "CUST_ADDR",
                        "data_category": "描述类",
                        "type_ob_mysql": "VARCHAR(30)",
                        "type_mysql": "VARCHAR(30)",
                    }
                )
                ctx.standard_catalog.upsert_item(
                    {
                        "std_code": "AD003",
                        "cn_name": "客户备注",
                        "en_abbr": "CUST_REMARK",
                        "data_category": "描述类",
                        "type_ob_mysql": "VARCHAR(30)",
                    }
                )

                # 2. 缓存表结构：cust_name=VARCHAR(30)(不足), cust_addr=VARCHAR(120)(偏宽), old_rmk=VARCHAR(120)(需改名但偏宽)
                t_meta = TableMeta(
                    schema_name="dwd",
                    table_name="t_cust",
                    exists=True,
                    orientation="ROW",
                    columns=[
                        ColumnMeta(1, "cust_name", "character varying(30)", column_comment="客户姓名"),
                        ColumnMeta(2, "cust_addr", "character varying(120)", column_comment="客户地址"),
                        ColumnMeta(3, "old_rmk", "character varying(120)", column_comment="客户备注"),
                    ],
                )
                ctx.store.save_table_meta(cid, t_meta)
                ctx.standard_catalog.upsert_field_bindings(
                    cid,
                    [
                        {"schema_name": "dwd", "table_name": "t_cust", "column_name": "cust_name", "std_code": "AD001"},
                        {"schema_name": "dwd", "table_name": "t_cust", "column_name": "cust_addr", "std_code": "AD002"},
                        {"schema_name": "dwd", "table_name": "t_cust", "column_name": "old_rmk", "std_code": "AD003"},
                    ],
                )

                # 3. 绑定 1:3 扩容策略并调用实时试算接口
                pol_3x = get_builtin_adaptation_preset("utf8_byte_3x")["policy"]
                r_set = client.put(
                    f"/api/platform/connections/{cid}/adaptation-policy",
                    json={"adaptation_policy": pol_3x},
                )
                self.assertEqual(r_set.status_code, 200)
                self.assertTrue(r_set.json()["adaptation_summary"]["enabled"])

                r_prev = client.post(
                    "/api/platform/standards/adaptation-preview",
                    json={
                        "connection_id": cid,
                        "format_profile": "type_ob_mysql",
                        "schema_name": "dwd",
                        "table_name": "t_cust",
                        "policy": pol_3x,
                    },
                )
                self.assertEqual(r_prev.status_code, 200)
                prev_body = r_prev.json()
                self.assertEqual(prev_body["source_mode"], "table")
                self.assertEqual(prev_body["changed_count"], 3)

                # 4. 核验单表落标：cust_name=NON_COMPLIANT(90), cust_addr=PARTIAL_COMPLIANT(防缩水), old_rmk=NON_COMPLIANT(改名+防缩水)
                r_tbl = client.get(
                    f"/api/modules/standard_migrator/bindings/table?connection_id={cid}&schema_name=dwd&table_name=t_cust"
                )
                self.assertEqual(r_tbl.status_code, 200)
                cols_by_name = {c["column_name"]: c for c in r_tbl.json()["columns"]}
                self.assertEqual(cols_by_name["cust_name"]["compliance_status"], "NON_COMPLIANT")
                self.assertEqual(cols_by_name["cust_name"]["std_target_type"], "VARCHAR(90)")
                self.assertEqual(cols_by_name["cust_name"]["std_raw_target_type"], "VARCHAR(30)")
                self.assertEqual(cols_by_name["cust_addr"]["compliance_status"], "PARTIAL_COMPLIANT")
                self.assertTrue(cols_by_name["cust_addr"]["anti_shrink_pass"])
                self.assertEqual(cols_by_name["old_rmk"]["compliance_status"], "NON_COMPLIANT")
                self.assertTrue(cols_by_name["old_rmk"]["anti_shrink_pass"])

                # 5. 纳入贯标队列：cust_addr 纯偏宽自动跳过；cust_name 扩至 VARCHAR(90)；old_rmk 改名同时保留原 120 不缩窄！
                r_stage = client.post(
                    "/api/modules/standard_migrator/bindings/stage-migration",
                    json={
                        "connection_id": cid,
                        "schema_name": "dwd",
                        "table_name": "t_cust",
                        "append": False,
                    },
                )
                self.assertEqual(r_stage.status_code, 200)
                stage_body = r_stage.json()
                self.assertEqual(stage_body["skipped_anti_shrink_count"], 1)
                staged_by_old = {it["old_col_name"]: it for it in stage_body["items"]}
                self.assertNotIn("cust_addr", staged_by_old)
                self.assertEqual(staged_by_old["cust_name"]["new_col_type"], "VARCHAR(90)")
                self.assertIn("TYPE VARCHAR(90)", staged_by_old["cust_name"]["generated_sql"])
                self.assertEqual(staged_by_old["old_rmk"]["new_col_name"], "CUST_REMARK")
                self.assertEqual(staged_by_old["old_rmk"]["new_col_type"], "character varying(120)")
                self.assertNotIn("TYPE VARCHAR(90)", staged_by_old["old_rmk"]["generated_sql"])

                # 6. 离线 HTML 与 Excel 报告均体现动态适配策略与目标类型 VARCHAR(90)
                r_html = client.get(
                    f"/api/modules/standard_migrator/bindings/report.html?connection_id={cid}"
                )
                self.assertEqual(r_html.status_code, 200)
                self.assertIn("UTF-8 字节库 1:3 扩容", r_html.text)
                self.assertIn("VARCHAR(90)", r_html.text)

                r_xlsx = client.get(
                    f"/api/modules/standard_migrator/bindings/report.xlsx?connection_id={cid}"
                )
                self.assertEqual(r_xlsx.status_code, 200)
                wb = openpyxl.load_workbook(io.BytesIO(r_xlsx.content))
                ws = wb.active
                excel_types = [ws.cell(row=r, column=14).value for r in range(2, ws.max_row + 1)]
                self.assertIn("VARCHAR(90)", excel_types)

                # 7. 切换为「字符语义直转 (NVARCHAR2)」：VARCHAR(30) 必须被识别为未落标并生成 ALTER COLUMN TYPE NVARCHAR2(30)
                pol_nv = get_builtin_adaptation_preset("dws_nvarchar2")["policy"]
                r_set_nv = client.put(
                    f"/api/platform/connections/{cid}/adaptation-policy",
                    json={"adaptation_policy": pol_nv},
                )
                self.assertEqual(r_set_nv.status_code, 200)
                r_stage_nv = client.post(
                    "/api/modules/standard_migrator/bindings/stage-migration",
                    json={
                        "connection_id": cid,
                        "schema_name": "dwd",
                        "table_name": "t_cust",
                        "column_names": ["cust_name"],
                        "append": False,
                    },
                )
                self.assertEqual(r_stage_nv.status_code, 200)
                nv_item = r_stage_nv.json()["items"][0]
                self.assertEqual(nv_item["new_col_type"], "NVARCHAR2(30)")
                self.assertNotEqual(nv_item["status"], "COMPLETED")
                self.assertIn("TYPE NVARCHAR2(30)", nv_item["generated_sql"])

                r_sql_nv = client.get(f"/api/modules/standard_migrator/items/{nv_item['id']}/sql")
                self.assertEqual(r_sql_nv.status_code, 200)
                sql_nv_body = r_sql_nv.json()
                self.assertTrue(sql_nv_body["has_any_change"])
                self.assertTrue(sql_nv_body["changes"]["type_changed"])
                self.assertIn("TYPE NVARCHAR2(30)", sql_nv_body["sql_preview"])
            finally:
                ctx.close()

    def test_sidebar_refresh_invalidates_table_cache_and_reloads_migrator_view(self) -> None:
        """验证左侧栏 ↻ 刷新目录时强制失效表列缓存，并驱动前端树列结构与「落标绑定与贯标」工作台真实重读最新表结构."""
        import shutil
        import subprocess

        # 1. 后端真库端到端验证：SQLite + FastAPI TestClient
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "live_src.sqlite")
            with sqlite3.connect(db_path) as sconn:
                sconn.execute("CREATE TABLE cust_info (cust_no TEXT, old_col TEXT)")
                sconn.execute("CREATE TABLE order_fact (order_id INTEGER)")
                sconn.commit()

            ctx = PlatformContext(private_root=tmpdir, legacy_data_dir="")
            try:
                app = create_app(ctx=ctx)
                client = TestClient(app)

                prof = ctx.connection_hub.save_profile(
                    {
                        "name": "左侧刷新回归库",
                        "db_type": "SQLITE",
                        "host": "localhost",
                        "port": 0,
                        "dbname": db_path,
                        "default_schema": "main",
                    }
                )
                cid = prof.connection_id
                ctx.standard_catalog.upsert_item(
                    {
                        "std_code": "STD_CUST_NO",
                        "cn_name": "客户号",
                        "en_abbr": "cust_no",
                        "type_dws": "VARCHAR(32)",
                    }
                )
                client.post(
                    "/api/modules/standard_migrator/bindings/save",
                    json={
                        "connection_id": cid,
                        "format_profile": "type_dws",
                        "active_schema": "main",
                        "active_table": "cust_info",
                        "bindings": [
                            {
                                "schema_name": "main",
                                "table_name": "cust_info",
                                "column_name": "cust_no",
                                "std_code": "STD_CUST_NO",
                            }
                        ],
                    },
                )

                # 预热两张表的列结构缓存
                r_bind_1 = client.get(
                    f"/api/modules/standard_migrator/bindings/table?connection_id={cid}&schema_name=main&table_name=cust_info&force_refresh=false"
                )
                self.assertEqual(r_bind_1.status_code, 200)
                self.assertEqual(
                    [c["column_name"] for c in r_bind_1.json()["columns"]],
                    ["cust_no", "old_col"],
                )
                r_meta_1 = client.get(
                    f"/api/platform/metadata/{cid}/table?schema_name=main&table_name=order_fact&force_refresh=false"
                )
                self.assertEqual(r_meta_1.status_code, 200)
                self.assertEqual(
                    [c["column_name"] for c in r_meta_1.json()["table"]["columns"]],
                    ["order_id"],
                )
                with ctx.store.module_db() as mdb:
                    cached_flags = {
                        r["table_name"]: int(r["columns_cached"])
                        for r in mdb.execute(
                            "SELECT table_name, columns_cached FROM meta_tables WHERE connection_id = ?",
                            (cid,),
                        ).fetchall()
                    }
                self.assertEqual(cached_flags, {"cust_info": 1, "order_fact": 1})

                # 直接修改底层库表结构
                with sqlite3.connect(db_path) as sconn:
                    sconn.execute("ALTER TABLE cust_info RENAME COLUMN old_col TO acct_name")
                    sconn.execute("ALTER TABLE cust_info ADD COLUMN branch_code TEXT")
                    sconn.execute("ALTER TABLE order_fact ADD COLUMN amt REAL")
                    sconn.commit()

                # 刷新前 force_refresh=false 仍命中旧缓存
                r_before = client.get(
                    f"/api/modules/standard_migrator/bindings/table?connection_id={cid}&schema_name=main&table_name=cust_info&force_refresh=false"
                )
                self.assertEqual(
                    [c["column_name"] for c in r_before.json()["columns"]],
                    ["cust_no", "old_col"],
                )

                # 触发左侧栏 ↻ 目录刷新
                r_ref = client.post(f"/api/platform/metadata/{cid}/refresh", json={})
                self.assertEqual(r_ref.status_code, 200, r_ref.text)

                with ctx.store.module_db() as mdb:
                    flags_after_refresh = {
                        r["table_name"]: int(r["columns_cached"])
                        for r in mdb.execute(
                            "SELECT table_name, columns_cached FROM meta_tables WHERE connection_id = ?",
                            (cid,),
                        ).fetchall()
                    }
                self.assertEqual(flags_after_refresh, {"cust_info": 0, "order_fact": 0})

                # 即便使用 force_refresh=false，也必须真实重读底层最新表结构
                r_bind_2 = client.get(
                    f"/api/modules/standard_migrator/bindings/table?connection_id={cid}&schema_name=main&table_name=cust_info&force_refresh=false"
                )
                self.assertEqual(r_bind_2.status_code, 200)
                cols_after_cust = [c["column_name"] for c in r_bind_2.json()["columns"]]
                self.assertEqual(cols_after_cust, ["cust_no", "acct_name", "branch_code"])
                self.assertNotIn("old_col", cols_after_cust)

                r_meta_2 = client.get(
                    f"/api/platform/metadata/{cid}/table?schema_name=main&table_name=order_fact&force_refresh=false"
                )
                self.assertEqual(r_meta_2.status_code, 200)
                self.assertEqual(
                    [c["column_name"] for c in r_meta_2.json()["table"]["columns"]],
                    ["order_id", "amt"],
                )

                with ctx.store.module_db() as mdb:
                    flags_repopulated = {
                        r["table_name"]: int(r["columns_cached"])
                        for r in mdb.execute(
                            "SELECT table_name, columns_cached FROM meta_tables WHERE connection_id = ?",
                            (cid,),
                        ).fetchall()
                    }
                self.assertEqual(flags_repopulated, {"cust_info": 1, "order_fact": 1})
            finally:
                ctx.close()

        # 2. 前端 Node.js 真实执行验证：DatabaseTree + StandardMigratorView
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("Node.js unavailable")

        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        node_script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

class MockNode {
  constructor(tag) {
    this.nodeType = 1;
    this.tagName = String(tag || "DIV").toUpperCase();
    this.children = [];
    this.style = {};
    this.dataset = {};
    this._attrs = {};
    this._listeners = {};
    this.className = "";
    this.textContent = "";
    this.value = "";
    this.checked = false;
    this.disabled = false;
    this.selected = false;
    this.scrollTop = 0;
    this.scrollLeft = 0;
    this.classList = {
      add: (...cls) => {
        const set = new Set(String(this.className || "").split(/\s+/).filter(Boolean));
        cls.forEach((c) => set.add(c));
        this.className = [...set].join(" ");
      },
      remove: (...cls) => {
        const drop = new Set(cls);
        this.className = String(this.className || "").split(/\s+/).filter((c) => c && !drop.has(c)).join(" ");
      },
      toggle: (c, force) => {
        const has = this.classList.contains(c);
        const next = force === undefined ? !has : Boolean(force);
        if (next) this.classList.add(c);
        else this.classList.remove(c);
        return next;
      },
      contains: (c) => String(this.className || "").split(/\s+/).includes(c),
    };
  }
  appendChild(ch) {
    if (!ch) return ch;
    if (ch.tagName === "#FRAGMENT") {
      for (const sub of ch.children) this.appendChild(sub);
      ch.children = [];
      return ch;
    }
    this.children.push(ch);
    ch.parentNode = this;
    return ch;
  }
  replaceChildren(...nodes) {
    this.children = [];
    for (const n of nodes) {
      if (n !== null && n !== undefined) this.appendChild(n);
    }
  }
  remove() {
    if (this.parentNode && Array.isArray(this.parentNode.children)) {
      this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
      this.parentNode = null;
    }
  }
  setAttribute(k, v) {
    this._attrs[k] = String(v);
    if (k === "class") this.className = String(v);
    if (k === "title") this.title = String(v);
  }
  getAttribute(k) {
    if (k === "class") return this.className;
    return this._attrs[k] ?? null;
  }
  addEventListener(type, fn) {
    if (!this._listeners[type]) this._listeners[type] = [];
    this._listeners[type].push(fn);
  }
  removeEventListener(type, fn) {
    if (!this._listeners[type]) return;
    this._listeners[type] = this._listeners[type].filter((f) => f !== fn);
  }
  dispatchEvent(ev = {}) {
    ev.target = ev.target || this;
    ev.stopPropagation = ev.stopPropagation || (() => {});
    ev.preventDefault = ev.preventDefault || (() => {});
    const list = this._listeners[ev.type] || [];
    for (const fn of [...list]) {
      fn.call(this, ev);
    }
  }
  querySelectorAll(sel) {
    const out = [];
    const match = (n) => {
      if (sel.startsWith("[data-table-key=")) {
        const val = sel.slice(17, -2);
        return n.dataset?.tableKey === val;
      }
      if (sel === "[data-table-key]") return Boolean(n.dataset?.tableKey);
      if (sel === "[data-schema-key]") return Boolean(n.dataset?.schemaKey);
      if (sel === "button") return n.tagName === "BUTTON";
      return false;
    };
    const walk = (node) => {
      for (const ch of node.children || []) {
        if (match(ch)) out.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) {
    return this.querySelectorAll(sel)[0] || null;
  }
  contains(n) { return this === n || this.children.some((c) => c.contains?.(n)); }
}

const byId = new Map();
for (const id of [
  "global-modal", "global-modal-title", "global-modal-body", "global-modal-footer", "global-modal-close", "toast-root",
]) {
  const n = new MockNode(id === "global-modal" ? "dialog" : "div");
  n.id = id;
  byId.set(id, n);
}

const storageMap = new Map();
globalThis.Node = MockNode;
globalThis.HTMLDialogElement = class HTMLDialogElement {};
globalThis.localStorage = {
  getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
  setItem: (k, v) => storageMap.set(k, String(v)),
};
globalThis.window = { innerWidth: 1440, innerHeight: 900, addEventListener() {}, removeEventListener() {} };
globalThis.document = {
  head: new MockNode("head"),
  body: new MockNode("body"),
  activeElement: null,
  createElement: (tag) => new MockNode(tag),
  createElementNS: (_ns, tag) => new MockNode(tag),
  createTextNode: (t) => Object.assign(new MockNode("#text"), { textContent: String(t) }),
  createDocumentFragment: () => new MockNode("#FRAGMENT"),
  getElementById: (id) => byId.get(id) || null,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener() {},
  removeEventListener() {},
};

const apiCalls = [];
let refreshCount = 0;

globalThis.fetch = async (url, opts = {}) => {
  const u = String(url || "");
  const method = String(opts?.method || "GET").toUpperCase();
  apiCalls.push({ method, url: u });

  if (u.includes("/api/platform/metadata/c1/refresh")) {
    refreshCount += 1;
    const colCnt = refreshCount === 1 ? 2 : 3;
    return {
      ok: true,
      status: 200,
      headers: new Map([["content-type", "application/json"]]),
      json: async () => ({
        ok: true,
        schemas: [{ schema_name: "dwd" }],
        tables: [
          { schema_name: "dwd", table_name: "t_cust", object_type: "TABLE", col_count: 0 },
          { schema_name: "dwd", table_name: "t_other", object_type: "TABLE", col_count: colCnt },
        ],
        message: "元数据已刷新",
      }),
    };
  }
  if (u.includes("/api/platform/metadata/c1/table")) {
    const cols =
      refreshCount === 1
        ? [
            { ordinal_position: 1, column_name: "cust_id", data_type: "VARCHAR(32)" },
            { ordinal_position: 2, column_name: "cust_name_new", data_type: "VARCHAR(64)" },
          ]
        : [
            { ordinal_position: 1, column_name: "cust_id", data_type: "VARCHAR(32)" },
            { ordinal_position: 2, column_name: "cust_name_new", data_type: "VARCHAR(64)" },
            { ordinal_position: 3, column_name: "branch_id", data_type: "VARCHAR(16)" },
          ];
    return {
      ok: true,
      status: 200,
      headers: new Map([["content-type", "application/json"]]),
      json: async () => ({
        ok: true,
        table: {
          schema_name: "dwd",
          table_name: "t_cust",
          exists: true,
          columns: cols,
          distribute_keys: [],
          partition_keys: [],
        },
      }),
    };
  }
  if (u.includes("/api/modules/standard_migrator/bindings/table")) {
    const cols =
      refreshCount === 1
        ? [
            { ordinal_position: 1, column_name: "cust_id", data_type: "VARCHAR(32)", std_code: "S1", compliance_status: "COMPLIANT" },
            { ordinal_position: 2, column_name: "cust_name_new", data_type: "VARCHAR(64)", std_code: "", compliance_status: "UNBOUND" },
          ]
        : [
            { ordinal_position: 1, column_name: "cust_id", data_type: "VARCHAR(32)", std_code: "S1", compliance_status: "COMPLIANT" },
            { ordinal_position: 2, column_name: "cust_name_new", data_type: "VARCHAR(64)", std_code: "", compliance_status: "UNBOUND" },
            { ordinal_position: 3, column_name: "branch_id", data_type: "VARCHAR(16)", std_code: "", compliance_status: "UNBOUND" },
          ];
    return {
      ok: true,
      status: 200,
      headers: new Map([["content-type", "application/json"]]),
      json: async () => ({
        ok: true,
        table: { schema_name: "dwd", table_name: "t_cust", exists: true, table_comment: "客户表" },
        summary: {
          total_cols: cols.length,
          bound_cols: 1,
          compliant_cols: 1,
          partial_compliant_cols: 0,
          comment_only_cols: 0,
          non_compliant_cols: 0,
          unbound_cols: cols.length - 1,
          coverage_pct: Math.round((1000 / cols.length)) / 10,
        },
        columns: cols,
        table_stats: {
          "dwd.t_cust": {
            bound_count: 1,
            compliant_count: 1,
            partial_compliant_count: 0,
            comment_only_count: 0,
            non_compliant_count: 0,
            total_cols: cols.length,
          },
        },
      }),
    };
  }
  return {
    ok: true,
    status: 200,
    headers: new Map([["content-type", "application/json"]]),
    json: async () => ({ ok: true, items: [], summary: {} }),
  };
};

const root = process.argv[1];
const imp = (rel) => import(pathToFileURL(path.join(root, rel)).href);
const { store } = await imp("static/js/core/state.js");
const { StandardMigratorView } = await imp("static/js/views/standard_migrator_view.js");

store.updateConnections([
  { connection_id: "c1", name: "测试数仓", db_type: "DWS", default_schema: "dwd", effective_default_schema: "dwd" },
]);
store.updateCatalogTree("c1", {
  schemas: [{ schema_name: "dwd" }],
  tables: [
    { schema_name: "dwd", table_name: "t_cust", object_type: "TABLE", col_count: 3 },
    { schema_name: "dwd", table_name: "t_other", object_type: "TABLE", col_count: 4 },
  ],
});

const mv = new StandardMigratorView();
mv.ignoreUnbound = false;
mv.activeConnId = "c1";
mv.activeSchema = "dwd";
mv.selectedSchema = "dwd";
mv.activeTable = "t_cust";
mv.tableStats = {
  "dwd.t_cust": { bound_count: 1, compliant_count: 1, partial_compliant_count: 0, comment_only_count: 0, non_compliant_count: 0, total_cols: 3 },
};
mv._knownTableColCounts.set("c1::dwd.t_cust", 3);
mv.tree.expandedTables.add("c1::dwd::t_cust");
mv.tree.tableColumnsCache.set("c1::dwd::t_cust", [
  { column_name: "cust_id", data_type: "VARCHAR(32)" },
  { column_name: "old_col_1", data_type: "VARCHAR(32)" },
  { column_name: "old_col_2", data_type: "VARCHAR(32)" },
]);
mv.tree.tableColumnsCache.set("c1::dwd::t_other", [
  { column_name: "other_col", data_type: "INT" },
]);
await mv.tree.setActiveConnection("c1", { expand: true });
mv.render();

const textOf = (n) => (n ? (n.textContent || "") + (n.children || []).map(textOf).join(" ") : "");
const findRefreshBtn = () =>
  mv.tree.treeBody.querySelectorAll("button").find((b) => b.textContent === "↻");

const refBtn1 = findRefreshBtn();
if (!refBtn1) throw new Error("Missing sidebar refresh button");
refBtn1.dispatchEvent({ type: "click" });

// 等待异步刷新回调完成
for (let i = 0; i < 40; i += 1) {
  await new Promise((r) => setTimeout(r, 10));
  if (mv.tableCheck?.columns?.length === 2) break;
}

if (!apiCalls.some((c) => c.method === "POST" && c.url.includes("/api/platform/metadata/c1/refresh"))) {
  throw new Error("Expected POST /api/platform/metadata/c1/refresh call");
}
if (mv.tree.tableColumnsCache.has("c1::dwd::t_other")) {
  throw new Error("Expected unexpanded table t_other cache to be invalidated");
}
if (!apiCalls.some((c) => c.url.includes("/api/platform/metadata/c1/table") && c.url.includes("force_refresh=true"))) {
  throw new Error("Expected expanded table t_cust to fetch detail with force_refresh=true");
}
if (!apiCalls.some((c) => c.url.includes("/api/modules/standard_migrator/bindings/table") && c.url.includes("force_refresh=true"))) {
  throw new Error("Expected active table t_cust to reload bindings with force_refresh=true");
}
const treeTextAfter1 = textOf(mv.tree.treeBody);
if (!treeTextAfter1.includes("cust_name_new") || treeTextAfter1.includes("old_col_1")) {
  throw new Error(`Tree expanded columns did not update: ${treeTextAfter1}`);
}
if (mv.tableCheck?.columns?.map((c) => c.column_name).join(",") !== "cust_id,cust_name_new") {
  throw new Error(`Active tableCheck did not update: ${JSON.stringify(mv.tableCheck?.columns)}`);
}
const row1 = mv.tree.treeBody.querySelector('[data-table-key="c1::dwd::t_cust"]');
const badge1 = row1?.children?.find((ch) => ch.classList?.contains?.("badge"));
if (!badge1 || badge1.textContent !== "1/2") {
  throw new Error(`Expected badge denominator to shrink to 1/2, got ${badge1?.textContent}`);
}

// 验证在 queue 页签点击 ↻ 后切回 bindings 页签时自动以 force_refresh=true 重载
mv.subMode = "queue";
mv.render();
const refBtn2 = findRefreshBtn();
refBtn2.dispatchEvent({ type: "click" });
for (let i = 0; i < 40; i += 1) {
  await new Promise((r) => setTimeout(r, 10));
  if (mv._bindingsForceRefreshOnReturn === true) break;
}
if (!mv._bindingsForceRefreshOnReturn) {
  throw new Error("Expected _bindingsForceRefreshOnReturn to be marked when refreshing in queue subMode");
}
const bindingsTab = mv.tablistMount.querySelectorAll("button").find((b) => b.textContent === "字段落标绑定与核验");
if (!bindingsTab) throw new Error("Missing bindings tab button");
bindingsTab.dispatchEvent({ type: "click" });
for (let i = 0; i < 40; i += 1) {
  await new Promise((r) => setTimeout(r, 10));
  if (mv.tableCheck?.columns?.length === 3) break;
}
if (mv.tableCheck?.columns?.length !== 3) {
  throw new Error(`Expected returning to bindings tab to reload 3 columns, got ${mv.tableCheck?.columns?.length}`);
}

mv.destroy();
console.log("SIDEBAR_REFRESH_SYNC_OK");
process.exit(0);
"""
        proc = subprocess.run(
            [node_bin, "--input-type=module", "-e", node_script, project_root],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node 前端左侧栏刷新联动验证失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("SIDEBAR_REFRESH_SYNC_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
