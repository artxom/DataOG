"""Data.O.G 4.0 操作系统化外置插件平台与 Antigravity Init SDK 端到端测试."""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

from app import create_app, resolve_static_dir
from core.platform.context import PlatformContext
from core.platform.license_hub import (
    SCOPE_GLOBAL,
    ed25519_derive_pubkey,
    issue_activation_code_for_seed,
)
from core.platform.plugin_package import (
    PluginVerificationError,
    build_plugin_package,
    extract_inner_dogapp_bytes,
    verify_plugin_package_bytes,
)
from core.platform.plugin_sdk_exporter import export_plugin_sdk_zip_bytes
from tests.test_modules_and_api import TestClient
from tools.export_plugin_sdk import export_plugin_sdk

_PLUGIN_SIGN_SEED = b"DataOG-40-Plugin-Test-Seed-00001"
_PLUGIN_SIGN_PUBKEY = ed25519_derive_pubkey(_PLUGIN_SIGN_SEED)


def _activate_app_ctx(ctx: PlatformContext) -> None:
    seed = b"dataog-plugin-platform-lic-seed1"
    ctx.license_hub._bind_test_pubkey(ed25519_derive_pubkey(seed))
    code = issue_activation_code_for_seed(
        seed,
        scope=SCOPE_GLOBAL,
        duration_days=90,
        expiry_date=datetime.date.today() + datetime.timedelta(days=89),
    )
    ctx.license_hub.activate(code)


class TestPluginPlatformV4(unittest.TestCase):
    def test_01_init_sdk_export_standalone_validation_unittest_and_gateway_safe_pack(self) -> None:
        """导出独立 Init SDK -> 在脱离主仓 PYTHONPATH 的子进程完成强合约校验、单元测试与签名打包."""
        with tempfile.TemporaryDirectory() as tmp:
            init_dir = os.path.join(tmp, "dq_demo_init")
            zip_out = os.path.join(tmp, "dq_demo_init.zip")
            exp_res = export_plugin_sdk(
                out_dir=init_dir,
                zip_path=zip_out,
                plugin_id="dq_demo",
                plugin_name="质检示范插件",
            )
            self.assertTrue(exp_res["ok"])
            self.assertTrue(os.path.isfile(zip_out))
            self.assertTrue(os.path.isfile(os.path.join(init_dir, ".dataog_sdk", "stubs", "core", "platform", "context.pyi")))
            self.assertTrue(os.path.isfile(os.path.join(init_dir, ".dataog_sdk", "frontend_api.d.ts")))
            self.assertTrue(os.path.isfile(os.path.join(init_dir, ".dataog_sdk", "CONTRACT.md")))
            self.assertTrue(os.path.isfile(os.path.join(init_dir, "AGENTS.md")))

            # 清空 PYTHONPATH 确保完全脱离 DataOG 主仓运行
            clean_env = dict(os.environ)
            clean_env.pop("PYTHONPATH", None)
            clean_env["DATAOG_UPDATE_SIGNING_KEY"] = _PLUGIN_SIGN_SEED.hex()

            # 1. 强合约校验
            val_proc = subprocess.run(
                [sys.executable, os.path.join(".dataog_sdk", "validate_plugin.py")],
                cwd=init_dir,
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(val_proc.returncode, 0, f"validate_plugin 失败:\n{val_proc.stdout}\n{val_proc.stderr}")
            self.assertIn("[VALIDATE] OK", val_proc.stdout)

            # 2. 离线单元测试
            ut_proc = subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py", "-v"],
                cwd=init_dir,
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(ut_proc.returncode, 0, f"Init 离线单测失败:\n{ut_proc.stdout}\n{ut_proc.stderr}")

            # 3. 签名打包（无主仓依赖）
            pack_proc = subprocess.run(
                [sys.executable, os.path.join(".dataog_sdk", "pack_plugin.py"), "--output-dir", "dist"],
                cwd=init_dir,
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(pack_proc.returncode, 0, f"pack_plugin 失败:\n{pack_proc.stdout}\n{pack_proc.stderr}")
            built_zip = os.path.join(init_dir, "dist", "DataOG-Plugin-dq_demo-v1.0.0.zip")
            built_dogapp = os.path.join(init_dir, "dist", "DataOG-Plugin-dq_demo-v1.0.0.dogapp")
            self.assertTrue(os.path.isfile(built_zip))
            self.assertTrue(os.path.isfile(built_dogapp))

            with open(built_dogapp, "rb") as fh:
                dogapp_bytes = fh.read()
            self.assertTrue(dogapp_bytes.startswith(b"DGAP"))
            self.assertNotIn(b"plugin.json", dogapp_bytes)
            self.assertNotIn(b"registerDesktopApp", dogapp_bytes)

            with open(built_zip, "rb") as fh:
                verified = verify_plugin_package_bytes(
                    fh.read(),
                    platform_version="4.0.0",
                    verifier_pubkey=_PLUGIN_SIGN_PUBKEY,
                )
            self.assertEqual(verified["manifest"]["plugin_id"], "dq_demo")

    def test_02_install_restart_crud_workspace_transfer_and_frontend_assets(self) -> None:
        """真实 Data.O.G 安装外置插件 -> 重启挂载 -> API CRUD -> .dataog.db 工作区导出导入 -> 前端静态与防穿越."""
        with tempfile.TemporaryDirectory() as tmp:
            init_dir = os.path.join(tmp, "init_plg")
            pkg_dir = os.path.join(tmp, "pkg_out")
            export_plugin_sdk(out_dir=init_dir, plugin_id="dq_demo", plugin_name="质检插件")
            pack_res = build_plugin_package(
                init_dir,
                output_dir=pkg_dir,
                seed=_PLUGIN_SIGN_SEED,
                allow_custom_seed=True,
            )
            with open(pack_res["zip_path"], "rb") as fh:
                zip_bytes = fh.read()

            vault = os.path.join(tmp, "vault")
            with mock.patch("update_bootstrap.resolve_verifier_pubkey", return_value=_PLUGIN_SIGN_PUBKEY):
                app1 = create_app(private_root=vault)
                _activate_app_ctx(app1.state.platform_ctx)
                client1 = TestClient(app1)

                ins = client1.post(
                    "/api/platform/plugins/inspect",
                    files={"file": ("dq_demo.zip", zip_bytes, "application/zip")},
                )
                self.assertEqual(ins.status_code, 200)
                self.assertTrue(ins.json()["compatible"])
                self.assertEqual(ins.json()["plugin_id"], "dq_demo")

                up = client1.post(
                    "/api/platform/plugins/upload",
                    files={"file": ("dq_demo.zip", zip_bytes, "application/zip")},
                )
                self.assertEqual(up.status_code, 200)
                self.assertTrue(up.json()["restart_required"])
                app1.state.platform_ctx.close()

                # 重启应用：自动验签加载 dq_demo
                app2 = create_app(private_root=vault)
                _activate_app_ctx(app2.state.platform_ctx)
                client2 = TestClient(app2)

                boot = client2.get("/api/platform/bootstrap").json()
                self.assertEqual(boot["platform_abi"], "4.0")
                plug_ids = [p["plugin_id"] for p in boot["plugins"]]
                self.assertIn("dq_demo", plug_ids)

                # 调用插件业务 API 创建记录并验证工作区持久化
                c_res = client2.post(
                    "/api/modules/dq_demo/notes",
                    json={"title": "贯标质检单", "content": "已挂载至 Data.O.G 4.0"},
                )
                self.assertEqual(c_res.status_code, 200)
                ov = client2.get("/api/modules/dq_demo/overview").json()
                self.assertEqual(len(ov["notes"]), 1)

                # 验证前端静态资源服务与路径穿越拦截
                js_resp = client2.get("/plugins/dq_demo/register.js")
                self.assertEqual(js_resp.status_code, 200)
                self.assertIn("registerDesktopApp", js_resp.text)
                self.assertIn("no-store", js_resp.headers.get("cache-control", ""))
                self.assertEqual(js_resp.headers.get("x-content-type-options"), "nosniff")

                trav_resp = client2.get("/plugins/dq_demo/../backend/__init__.py")
                self.assertEqual(trav_resp.status_code, 404)

                # 验证工作区 .dataog.db 导出与导入完整携带外置插件表
                exp_bytes, _ = app2.state.platform_ctx.workspace_hub.export_workspace_bytes()
                imp = app2.state.platform_ctx.workspace_hub.import_workspace_as_new(
                    filename="dq_ws.dataog.db",
                    raw_bytes=exp_bytes,
                    name="共享插件工作区",
                    switch_immediately=True,
                )
                self.assertTrue(imp["workspace"]["is_active"])
                ov_after = client2.get("/api/modules/dq_demo/overview").json()
                self.assertEqual(len(ov_after["notes"]), 1)
                self.assertNotIn("rt_plg", json.dumps(client2.get("/api/platform/plugins/status").json()))
                app2.state.platform_ctx.close()

    def test_03_tamper_cross_protocol_replay_binary_forbidden_and_scan_dir(self) -> None:
        """验证篡改拦截、DGP2 系统包跨协议防重放、禁止二进制/保留 ID 以及 plugins/ 目录吸纳."""
        import build_update_pack

        with tempfile.TemporaryDirectory() as tmp:
            init_dir = os.path.join(tmp, "init_sec")
            pkg_dir = os.path.join(tmp, "pkg_sec")
            export_plugin_sdk(out_dir=init_dir, plugin_id="sec_probe", plugin_name="安全探针")
            pack_res = build_plugin_package(
                init_dir,
                output_dir=pkg_dir,
                seed=_PLUGIN_SIGN_SEED,
                allow_custom_seed=True,
            )
            with open(pack_res["dogapp_path"], "rb") as fh:
                dogapp_bytes = bytearray(fh.read())

            # 1. 篡改密文末字节必须触发 BAD_SIGNATURE
            tampered = bytearray(dogapp_bytes)
            tampered[-1] ^= 0xFF
            with self.assertRaises(PluginVerificationError) as ctx_err:
                verify_plugin_package_bytes(bytes(tampered), verifier_pubkey=_PLUGIN_SIGN_PUBKEY)
            self.assertEqual(ctx_err.exception.code, "BAD_SIGNATURE")

            # 2. 跨协议重放：拿系统增量包 DGP2 充当插件上传必须被拒绝
            dgp2_zip_info = build_update_pack.build_update_pack(
                source_dir=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                output_dir=os.path.join(tmp, "upd_out"),
                seed=_PLUGIN_SIGN_SEED,
                allow_custom_seed=True,
            )
            with open(dgp2_zip_info["zip_path"], "rb") as fh:
                dgp2_zip_bytes = fh.read()
            with self.assertRaises(PluginVerificationError) as replay_err:
                extract_inner_dogapp_bytes(dgp2_zip_bytes)
            self.assertEqual(replay_err.exception.code, "WRONG_PACKAGE_TYPE")

            # 3. 禁止包含 .pyd 编译态二进制文件
            bad_bin = os.path.join(init_dir, "backend", "evil.pyd")
            with open(bad_bin, "wb") as fh:
                fh.write(b"MZ_FAKE_PYD")
            with self.assertRaises(PluginVerificationError) as bin_err:
                build_plugin_package(init_dir, output_dir=pkg_dir, seed=_PLUGIN_SIGN_SEED, allow_custom_seed=True)
            self.assertEqual(bin_err.exception.code, "FORBIDDEN_CONTENT")
            os.remove(bad_bin)

            # 4. 禁止冒用保留 plugin_id
            with open(os.path.join(init_dir, "plugin.json"), "r", encoding="utf-8") as fh:
                m_obj = json.load(fh)
            m_obj["plugin_id"] = "ai_assistant"
            with open(os.path.join(init_dir, "plugin.json"), "w", encoding="utf-8") as fh:
                json.dump(m_obj, fh)
            with self.assertRaises(PluginVerificationError) as res_err:
                build_plugin_package(init_dir, output_dir=pkg_dir, seed=_PLUGIN_SIGN_SEED, allow_custom_seed=True)
            self.assertEqual(res_err.exception.code, "RESERVED_ID")

            # 5. 验证 <install_dir>/plugins/ 自动吸纳
            vault = os.path.join(tmp, "vault_scan")
            fake_install = os.path.join(tmp, "install_dir")
            os.makedirs(os.path.join(fake_install, "plugins"), exist_ok=True)
            shutil.copy2(pack_res["zip_path"], os.path.join(fake_install, "plugins", "sec_probe.zip"))

            with mock.patch("update_bootstrap.resolve_verifier_pubkey", return_value=_PLUGIN_SIGN_PUBKEY), mock.patch.dict(
                os.environ, {"DATAOG_INSTALL_DIR": fake_install}
            ):
                app = create_app(private_root=vault)
                _activate_app_ctx(app.state.platform_ctx)
                client = TestClient(app)
                st = client.get("/api/platform/plugins/status").json()["plugin_hub"]
                self.assertEqual(st["active_count"], 1)
                self.assertEqual(st["plugins"][0]["plugin_id"], "sec_probe")
                app.state.platform_ctx.close()

    def test_04_fault_quarantine_rollback_and_safe_uninstall_purge(self) -> None:
        """验证故障插件自动隔离自愈、升级回退、卸载保留表 vs purge清表，且绝对禁止删除系统表."""
        with tempfile.TemporaryDirectory() as tmp:
            # 先构建 v1.0.0 正常插件与 v1.1.0 故障插件（init_hook 故意抛异常）
            plg_dir = os.path.join(tmp, "faulty_plg")
            pkg_out = os.path.join(tmp, "pkg_fault")
            export_plugin_sdk(out_dir=plg_dir, plugin_id="fault_demo", plugin_name="自愈测试插件")
            v1_pack = build_plugin_package(plg_dir, output_dir=pkg_out, seed=_PLUGIN_SIGN_SEED, allow_custom_seed=True)

            # 升级为 v1.1.0 并注入 init 异常
            with open(os.path.join(plg_dir, "plugin.json"), "r", encoding="utf-8") as fh:
                mj = json.load(fh)
            mj["version"] = "1.1.0"
            with open(os.path.join(plg_dir, "plugin.json"), "w", encoding="utf-8") as fh:
                json.dump(mj, fh)
            with open(os.path.join(plg_dir, "backend", "__init__.py"), "r", encoding="utf-8") as fh:
                init_src = fh.read()
            init_src = init_src.replace(
                "PluginService.ensure_schema(ctx.store)",
                'raise RuntimeError("模拟插件初始化崩溃")',
            )
            with open(os.path.join(plg_dir, "backend", "__init__.py"), "w", encoding="utf-8") as fh:
                fh.write(init_src)
            v2_pack = build_plugin_package(plg_dir, output_dir=pkg_out, seed=_PLUGIN_SIGN_SEED, allow_custom_seed=True)

            vault = os.path.join(tmp, "vault_q")
            with mock.patch("update_bootstrap.resolve_verifier_pubkey", return_value=_PLUGIN_SIGN_PUBKEY):
                # 1. 安装 v1.0.0 并重启写一条数据
                app1 = create_app(private_root=vault)
                _activate_app_ctx(app1.state.platform_ctx)
                c1 = TestClient(app1)
                with open(v1_pack["zip_path"], "rb") as fh:
                    c1.post("/api/platform/plugins/upload", files={"file": ("v1.zip", fh.read(), "application/zip")})
                app1.state.platform_ctx.close()

                app2 = create_app(private_root=vault)
                _activate_app_ctx(app2.state.platform_ctx)
                c2 = TestClient(app2)
                c2.post("/api/modules/fault_demo/notes", json={"title": "重要业务记录", "content": "keep"})
                # 升级到故意崩溃的 v1.1.0
                with open(v2_pack["zip_path"], "rb") as fh:
                    c2.post("/api/platform/plugins/upload", files={"file": ("v2.zip", fh.read(), "application/zip")})
                app2.state.platform_ctx.close()

                # 2. 重启后 v1.1.0 必须被自动隔离而不影响平台与 5 大内置模块
                app3 = create_app(private_root=vault)
                _activate_app_ctx(app3.state.platform_ctx)
                c3 = TestClient(app3)
                boot3 = c3.get("/api/platform/bootstrap").json()
                builtin_ids = {m["module_id"] for m in boot3["modules"]}
                self.assertTrue({"standard_migrator", "cross_comparator", "ddl_translator", "data_explorer", "ai_assistant"}.issubset(builtin_ids))
                st3 = c3.get("/api/platform/plugins/status").json()["plugin_hub"]
                self.assertEqual(st3["quarantined_count"], 1)
                p3 = st3["plugins"][0]
                self.assertTrue(p3["quarantined"])
                self.assertTrue(p3["can_rollback"])
                self.assertEqual(p3["previous_version"], "1.0.0")

                # 3. 回退到 v1.0.0 并验证业务数据表依然完好
                rb = c3.post("/api/platform/plugins/fault_demo/rollback")
                self.assertEqual(rb.status_code, 200)
                app3.state.platform_ctx.close()

                app4 = create_app(private_root=vault)
                _activate_app_ctx(app4.state.platform_ctx)
                c4 = TestClient(app4)
                ov4 = c4.get("/api/modules/fault_demo/overview").json()
                self.assertEqual(len(ov4["notes"]), 1)

                # 4. 默认卸载保留表 vs purge_data=True 清表（且 drop_plugin_tables 严禁删系统表）
                with self.assertRaises(ValueError):
                    app4.state.platform_ctx.store.drop_plugin_tables(workspace_tables=["standard_dictionary"])
                with self.assertRaises(ValueError):
                    app4.state.platform_ctx.store.drop_plugin_tables(private_tables=["llm_providers"])

                un1 = c4.delete("/api/platform/plugins/fault_demo?purge_data=true")
                self.assertEqual(un1.status_code, 200)
                app4.state.platform_ctx.close()

                # 重启后完成挂起卸载并确认插件业务表已清理、系统表完好
                app5 = create_app(private_root=vault)
                _activate_app_ctx(app5.state.platform_ctx)
                c5 = TestClient(app5)
                st5 = c5.get("/api/platform/plugins/status").json()["plugin_hub"]
                self.assertEqual(st5["installed_count"], 0)
                with app5.state.platform_ctx.store._get_workspace_conn() as wconn:
                    tbls = {r["name"] for r in wconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                self.assertNotIn("plg_fault_demo_notes", tbls)
                self.assertIn("standard_dictionary", tbls)
                app5.state.platform_ctx.close()

    def test_05_dev_plugin_hot_mount_and_frozen_rejection(self) -> None:
        """验证源码态 --dev-plugin 免签热挂载，以及冻结态严格拒绝未签名开发插件."""
        with tempfile.TemporaryDirectory() as tmp:
            dev_dir = os.path.join(tmp, "dev_hot_plg")
            export_plugin_sdk(out_dir=dev_dir, plugin_id="hot_dev", plugin_name="热挂测试")
            vault = os.path.join(tmp, "vault_dev")

            app = create_app(private_root=vault, dev_plugin_dirs=[dev_dir])
            _activate_app_ctx(app.state.platform_ctx)
            client = TestClient(app)
            ov = client.get("/api/modules/hot_dev/overview")
            self.assertEqual(ov.status_code, 200)
            st = client.get("/api/platform/plugins/status").json()["plugin_hub"]
            self.assertEqual(st["dev_count"], 1)
            self.assertTrue(st["plugins"][0]["dev_mode"])
            app.state.platform_ctx.close()

            # 模拟 sys.frozen=True 冻结态：必须拒绝加载未签名开发目录
            vault_f = os.path.join(tmp, "vault_frozen")
            with mock.patch.object(sys, "frozen", True, create=True):
                app_f = create_app(private_root=vault_f, dev_plugin_dirs=[dev_dir])
                _activate_app_ctx(app_f.state.platform_ctx)
                st_f = TestClient(app_f).get("/api/platform/plugins/status").json()["plugin_hub"]
                self.assertEqual(st_f["dev_count"], 0)
                self.assertEqual(st_f["active_count"], 0)
                app_f.state.platform_ctx.close()

    def test_06_frontend_dynamic_loader_and_plugins_view_xss_guard(self) -> None:
        """静态扫防线 + Node.js 运行时验证 loadExternalPluginApps 路径校验与故障隔离."""
        static_dir = resolve_static_dir()
        plugins_view_path = os.path.join(static_dir, "js", "views", "plugins_view.js")
        with open(plugins_view_path, encoding="utf-8") as fh:
            pv_src = fh.read()
        self.assertIsNone(
            re.search(r"\.\s*(?:innerHTML|outerHTML|insertAdjacentHTML)\b|\bwindow\.(?:alert|confirm|prompt)\s*\(", pv_src)
        )

        if getattr(sys, "frozen", False) or not shutil.which("node"):
            return

        project_root = os.path.dirname(static_dir)
        node_script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

globalThis.window = { addEventListener() {}, removeEventListener() {}, dispatchEvent() {} };
globalThis.document = {
  head: { children: [], appendChild() {} },
  createElement: () => ({ setAttribute() {}, style: {}, classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } }, appendChild() {} }),
  createElementNS: () => ({ setAttribute() {}, appendChild() {} }),
  createTextNode: (t) => ({ textContent: String(t) }),
  querySelectorAll: () => [],
};
globalThis.Node = class {};

const root = process.argv[1];
const { loadExternalPluginApps } = await import(pathToFileURL(path.join(root, "static/js/core/app_registry.js")).href);

const res = await loadExternalPluginApps([
  { plugin_id: "evil_path", entry_url: "/plugins/evil/../secret.js" },
  { plugin_id: "missing_plg", entry_url: "/plugins/not_exist_123/register.js" },
]);
if (res.loaded.length !== 0 || res.failed.length !== 2) {
  throw new Error(`Unexpected result: ${JSON.stringify(res)}`);
}
if (!res.failed[0].error.includes("非法")) {
  throw new Error("Path traversal entry_url was not blocked");
}
console.log("EXTERNAL_PLUGIN_LOADER_OK");
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", node_script, project_root],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, f"Node 验证失败:\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("EXTERNAL_PLUGIN_LOADER_OK", proc.stdout)

    def test_07_builtin_sdk_export_api_frozen_fallback_and_combinations(self) -> None:
        """验证平台内置 Init SDK 元数据/导出接口、参数校验、多组合独立校验与冻结态内省回退."""
        with tempfile.TemporaryDirectory() as tmp:
            vault = os.path.join(tmp, "vault")
            app = create_app(private_root=vault)
            _activate_app_ctx(app.state.platform_ctx)
            client = TestClient(app)

            # 1. bootstrap.about 与 /api/platform/plugins/sdk/meta 契约核验
            bs = client.get("/api/platform/bootstrap")
            self.assertEqual(bs.status_code, 200)
            about = bs.json().get("about") or {}
            self.assertEqual(about.get("author"), "artxom")
            self.assertEqual(about.get("phone"), "131-6111-4561")
            self.assertEqual(about.get("email"), "artxom@outlook.com")

            meta_res = client.get("/api/platform/plugins/sdk/meta")
            self.assertEqual(meta_res.status_code, 200)
            meta = meta_res.json()
            self.assertTrue(meta["ok"])
            self.assertEqual(meta["platform_abi"], "4.0")
            self.assertEqual(meta["default_author"], "artxom")
            self.assertTrue(meta["can_create_in_repo"])
            self.assertEqual(meta["plugins_rel_dir"], "plugins")
            self.assertEqual(len(meta["icon_presets"]), 8)
            self.assertEqual(len(meta["gradient_presets"]), 8)
            self.assertIn("standard_migrator", meta["reserved_ids"])

            # 2. 非法参数拦截（保留 ID、非法 plugin_id、非 SemVer 版本号）
            for bad_payload in (
                {"plugin_id": "standard_migrator", "name": "保留冲突"},
                {"plugin_id": "Bad-Id", "name": "命名非法"},
                {"plugin_id": "valid_demo", "name": "版本非法", "version": "1.2"},
            ):
                bad_res = client.post("/api/platform/plugins/sdk/export", json=bad_payload)
                self.assertEqual(bad_res.status_code, 400, f"预期 400: {bad_payload}")

            # 3. 测试 3 种表配置组合导出并独立零依赖运行校验/单测/打包检查
            combos = [
                {
                    "tag": "dual",
                    "payload": {
                        "plugin_id": "demo_dual_app",
                        "name": "双表工具",
                        "summary": "工作区与私有表协同工具",
                        "version": "1.2.3",
                        "author": "artxom",
                        "icon_preset": "bolt",
                        "icon_gradient": "linear-gradient(145deg, #10b981, #0d9488)",
                        "order": 85,
                        "reset_on_workspace_switch": False,
                        "include_workspace_table": True,
                        "workspace_table_name": "plg_dual_custom_items",
                        "include_private_table": True,
                        "private_table_name": "plg_dual_custom_prefs",
                        "goal_brief": "Build an automated SQL lineage health dashboard",
                    },
                },
                {
                    "tag": "ws_only",
                    "payload": {
                        "plugin_id": "demo_ws_only",
                        "name": "仅工作区表",
                        "version": "1.0.0",
                        "include_workspace_table": True,
                        "include_private_table": False,
                        "icon_preset": "shield",
                    },
                },
                {
                    "tag": "stateless",
                    "payload": {
                        "plugin_id": "demo_stateless",
                        "name": "纯无表工具",
                        "version": "2.0.1",
                        "include_workspace_table": False,
                        "include_private_table": False,
                        "icon_preset": "code",
                    },
                },
            ]

            clean_env = dict(os.environ)
            clean_env.pop("PYTHONPATH", None)

            for idx, item in enumerate(combos):
                payload = item["payload"]
                pid = payload["plugin_id"]
                ver = payload["version"]
                res = client.post("/api/platform/plugins/sdk/export", json=payload)
                self.assertEqual(res.status_code, 200, f"{item['tag']} 导出失败: {res.text}")
                self.assertIn("application/zip", res.headers.get("content-type", ""))
                disp = res.headers.get("content-disposition", "")
                self.assertIn(f"DataOG-Plugin-Init-{pid}-v{ver}.zip", disp)

                extract_parent = os.path.join(tmp, f"unzip_{idx}")
                os.makedirs(extract_parent, exist_ok=True)
                with zipfile.ZipFile(io.BytesIO(res.content), "r") as zf:
                    names = zf.namelist()
                    self.assertTrue(all(n.startswith(f"{pid}/") for n in names))
                    zf.extractall(extract_parent)

                ws_dir = os.path.join(extract_parent, pid)
                with open(os.path.join(ws_dir, "AGENTS.md"), encoding="utf-8") as fh:
                    agents_txt = fh.read()
                self.assertIn("面向 Gemini Antigravity 的自动执行铁律", agents_txt)
                self.assertIn("必须主动使用命令行/工具自动调用", agents_txt)
                self.assertIn("SidebarResizer", agents_txt)
                self.assertIn("DatabaseTree", agents_txt)
                if item["tag"] == "dual":
                    self.assertIn("Build an automated SQL lineage health dashboard", agents_txt)

                with open(os.path.join(ws_dir, "plugin.json"), encoding="utf-8") as fh:
                    pjson = json.load(fh)
                self.assertEqual(pjson["plugin_id"], pid)
                self.assertEqual(pjson["version"], ver)

                with open(os.path.join(ws_dir, "backend", "__init__.py"), encoding="utf-8") as fh:
                    init_py = fh.read()
                if item["tag"] == "dual":
                    self.assertIn("plg_dual_custom_items", init_py)
                    self.assertIn("plg_dual_custom_prefs", init_py)
                elif item["tag"] == "stateless":
                    self.assertIn("tables=()", init_py)

                val_proc = subprocess.run(
                    [sys.executable, os.path.join(".dataog_sdk", "validate_plugin.py")],
                    cwd=ws_dir,
                    env=clean_env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=30,
                )
                self.assertEqual(val_proc.returncode, 0, f"{pid} validate 失败:\n{val_proc.stdout}\n{val_proc.stderr}")

                ut_proc = subprocess.run(
                    [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
                    cwd=ws_dir,
                    env=clean_env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=30,
                )
                self.assertEqual(ut_proc.returncode, 0, f"{pid} unittest 失败:\n{ut_proc.stdout}\n{ut_proc.stderr}")

                pack_proc = subprocess.run(
                    [sys.executable, os.path.join(".dataog_sdk", "pack_plugin.py"), "--check-only"],
                    cwd=ws_dir,
                    env=clean_env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=30,
                )
                self.assertEqual(pack_proc.returncode, 0, f"{pid} pack --check-only 失败:\n{pack_proc.stdout}\n{pack_proc.stderr}")

            # 4. 冻结态 (sys.frozen=True) 运行时 inspect 桩回退验证
            with mock.patch.object(sys, "frozen", True, create=True):
                zbytes, fname, summary = export_plugin_sdk_zip_bytes(
                    plugin_id="frozen_probe",
                    name="冻结态探测",
                    summary="测试 PyInstaller 冻结态运行时反射生成 .pyi 桩",
                )
            self.assertEqual(fname, "DataOG-Plugin-Init-frozen_probe-v1.0.0.zip")
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["plugin_id"], "frozen_probe")
            with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
                manifest = json.loads(zf.read("frozen_probe/.dataog_sdk/sdk_manifest.json").decode("utf-8"))
                self.assertGreater(len(manifest["stubs"]), 5)
                ctx_pyi = zf.read("frozen_probe/.dataog_sdk/stubs/core/platform/context.pyi").decode("utf-8")
                self.assertIn("class PlatformContext", ctx_pyi)
                self.assertIn("def build_platform_bootstrap", ctx_pyi)

            app.state.platform_ctx.close()

    def test_08_frontend_apple_menu_about_and_sdk_wizard_via_node(self) -> None:
        """静态 XSS/逆向依赖防线 + Node.js 运行时验证 Apple 系统菜单、关于弹窗与开发新工具下载向导."""
        static_dir = resolve_static_dir()
        sys_menu_path = os.path.join(static_dir, "js", "ui", "system_menu.js")
        with open(sys_menu_path, encoding="utf-8") as fh:
            sm_src = fh.read()

        # 零 XSS 与 ui/ 层零逆向引用
        self.assertIsNone(
            re.search(r"\.\s*(?:innerHTML|outerHTML|insertAdjacentHTML)\b|\bwindow\.(?:alert|confirm|prompt)\s*\(", sm_src)
        )
        self.assertIsNone(
            re.search(r"""from\s+["']\.\./(?:api|views|apps)/""", sm_src)
        )

        if getattr(sys, "frozen", False) or not shutil.which("node"):
            return

        project_root = os.path.dirname(static_dir)
        node_script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

class MockNode {
  constructor(tag, ns = null) {
    this.tagName = String(tag || "").toUpperCase();
    this.ns = ns;
    this.children = [];
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.listeners = {};
    this.className = "";
    this.value = "";
    this.checked = false;
    this.hidden = false;
    this.disabled = false;
    this.textContent = "";
    this.returnValue = "";
    const cls = new Set();
    this.classList = {
      add: (...a) => a.forEach((x) => cls.add(x)),
      remove: (...a) => a.forEach((x) => cls.delete(x)),
      toggle: (x, f) => (f === undefined ? (cls.has(x) ? cls.delete(x) : cls.add(x)) : (f ? cls.add(x) : cls.delete(x))),
      contains: (x) => cls.has(x),
    };
  }
  set id(v) {
    this._id = String(v);
    if (this._id) byId.set(this._id, this);
  }
  get id() { return this._id || ""; }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === "id") this.id = v;
  }
  getAttribute(k) { return this.attributes[k] ?? null; }
  appendChild(c) {
    if (c) this.children.push(c);
    return c;
  }
  replaceChildren(...nodes) {
    this.children = [];
    for (const n of nodes) this.appendChild(n);
  }
  addEventListener(ev, fn) {
    (this.listeners[ev] ||= []).push(fn);
  }
  removeEventListener(ev, fn) {
    if (!this.listeners[ev]) return;
    this.listeners[ev] = this.listeners[ev].filter((f) => f !== fn);
  }
  contains(node) {
    if (node === this) return true;
    return this.children.some((c) => typeof c?.contains === "function" && c.contains(node));
  }
  dispatch(ev, payload = {}) {
    const evt = {
      type: ev,
      target: payload.target || this,
      stopPropagation() {},
      preventDefault() {},
      ...payload,
    };
    for (const fn of this.listeners[ev] || []) fn(evt);
  }
  click() { this.dispatch("click"); }
  showModal() { this.open = true; }
  close(val = "") {
    this.returnValue = val;
    this.open = false;
    this.dispatch("close");
  }
}

const byId = new Map();
const makeEl = (tag, ns = null) => new MockNode(tag, ns);
for (const id of [
  "global-modal", "global-modal-title", "global-modal-body", "global-modal-footer", "global-modal-close",
  "toast-host", "btn-menubar-home", "menubar-apple-menu",
]) {
  const n = makeEl(id === "global-modal" ? "dialog" : "div");
  n.id = id;
}

const docListeners = {};
globalThis.HTMLDialogElement = function HTMLDialogElement() {};
globalThis.HTMLDialogElement.prototype.closedBy = "";
globalThis.Node = MockNode;
globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
globalThis.window = { addEventListener() {}, removeEventListener() {}, dispatchEvent() {} };
const copiedTexts = [];
Object.defineProperty(globalThis, "navigator", {
  value: {
    clipboard: {
      writeText: async (txt) => {
        copiedTexts.push(String(txt));
      },
    },
  },
  configurable: true,
});
globalThis.document = {
  head: makeEl("head"),
  body: makeEl("body"),
  documentElement: makeEl("html"),
  getElementById: (id) => byId.get(id) || null,
  createElement: (tag) => makeEl(tag),
  createElementNS: (ns, tag) => makeEl(tag, ns),
  createTextNode: (txt) => ({ textContent: String(txt) }),
  querySelectorAll: () => [],
  addEventListener: (ev, fn) => (docListeners[ev] ||= []).push(fn),
  removeEventListener: (ev, fn) => {
    if (docListeners[ev]) docListeners[ev] = docListeners[ev].filter((f) => f !== fn);
  },
};

const apiCalls = [];
let mockCanCreateInRepo = true;
globalThis.URL = {
  createObjectURL: () => "blob:mock-url",
  revokeObjectURL: () => {},
};
globalThis.fetch = async (url, opts = {}) => {
  apiCalls.push({ url: String(url), method: opts.method || "GET", body: opts.body || null });
  if (String(url).endsWith("/api/platform/plugins/sdk/meta")) {
    const metaObj = {
      ok: true,
      platform_version: "4.6.1",
      platform_abi: "4.0",
      default_author: "artxom",
      can_create_in_repo: mockCanCreateInRepo,
      plugins_rel_dir: "plugins",
      existing_repo_plugin_ids: mockCanCreateInRepo ? ["cbhb"] : [],
      reserved_ids: ["standard_migrator"],
      icon_presets: [{ id: "cube", label: "积木", path: "M12 3l8 4.5v9L12 21z" }],
      gradient_presets: [{ id: "sky", label: "晴空", value: "linear-gradient(145deg, #0ea5e9, #6366f1)" }],
    };
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      async json() { return metaObj; },
      async text() { return JSON.stringify(metaObj); },
    };
  }
  if (String(url).endsWith("/api/platform/plugins/sdk/create-workspace")) {
    const parsed = JSON.parse(opts.body || "{}");
    const pid = parsed.plugin_id || "demo_repo_tool";
    const ver = parsed.version || "1.0.0";
    const resObj = {
      ok: true,
      plugin_id: pid,
      name: parsed.name || pid,
      version: ver,
      platform_abi: "4.0",
      workspace_rel_path: `plugins/${pid}`,
      release_tag: `plugin/${pid}/v${ver}`,
      commands: {
        dev_mount: `python3 app.py --dev-plugin plugins/${pid}`,
        verify: `python3 tools/ci_plugin_runner.py verify ${pid}`,
        sync_sdk: `python3 tools/ci_plugin_runner.py sync-sdk ${pid}`,
        release_tag: `git tag -a plugin/${pid}/v${ver} -m "Release plugin ${pid} v${ver}" && git push origin plugin/${pid}/v${ver}`,
      },
    };
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      async json() { return resObj; },
      async text() { return JSON.stringify(resObj); },
    };
  }
  if (String(url).endsWith("/api/platform/plugins/sdk/export")) {
    const buf = new Uint8Array([80, 75, 3, 4]).buffer;
    return {
      ok: true,
      status: 200,
      headers: {
        get: (h) => (String(h).toLowerCase() === "content-disposition"
          ? 'attachment; filename="DataOG-Plugin-Init-demo_tool-v1.0.0.zip"'
          : "application/zip"),
      },
      async blob() {
        return { size: 4, arrayBuffer: async () => buf };
      },
    };
  }
  throw new Error("Unexpected fetch: " + url);
};

function collectText(node, out = []) {
  if (!node) return out;
  if (typeof node.textContent === "string" && node.textContent) out.push(node.textContent);
  for (const c of node.children || []) collectText(c, out);
  return out;
}
function findAll(node, pred, out = []) {
  if (!node) return out;
  if (pred(node)) out.push(node);
  for (const c of node.children || []) findAll(c, pred, out);
  return out;
}

const root = process.argv[1];
const { store } = await import(pathToFileURL(path.join(root, "static/js/core/state.js")).href);
const { SystemMenuController, openAboutDialog, openNewToolWizardDialog } = await import(
  pathToFileURL(path.join(root, "static/js/ui/system_menu.js")).href
);

store.applyBootstrap({
  version: "4.4.0",
  platform_abi: "4.0",
  about: { author: "artxom", phone: "131-6111-4561", email: "artxom@outlook.com" },
  license: { authorized: true, expires_date: "2099-12-31" },
  workspaces: [],
  llm_providers: [],
  connections: [],
  standards_total: 0,
  execution_logs: [],
});

const btn = byId.get("btn-menubar-home");
const menu = byId.get("menubar-apple-menu");
const ctrl = new SystemMenuController({ buttonEl: btn, menuEl: menu, isAuthorizedFn: () => true });
btn.click();
if (!ctrl.isOpen || menu.hidden) throw new Error("Menu did not open on click");

const items = findAll(menu, (n) => n.attributes?.role === "menuitem");
if (items.length !== 9) throw new Error("Expected 9 menu items, got " + items.length);
if (!collectText(items[1]).join(" ").includes("功能演示手册")) {
  throw new Error("Expected 2nd menu item to be 功能演示手册");
}
if (!collectText(items[2]).join(" ").includes("指定 Wiki 压缩包")) {
  throw new Error("Expected 3rd menu item to be 指定 Wiki 压缩包");
}
if (!collectText(items[5]).join(" ").includes("活动监视器")) {
  throw new Error("Expected 6th menu item to be 活动监视器");
}
if (!collectText(items[7]).join(" ").includes("重启后台服务")) {
  throw new Error("Expected 8th menu item to be 重启后台服务");
}
if (!collectText(items[8]).join(" ").includes("退出 Data.O.G")) {
  throw new Error("Expected 9th menu item to be 退出 Data.O.G");
}

// 触发「关于 Data.O.G」
items[0].click();
if (ctrl.isOpen) throw new Error("Menu should close after item selection");
const aboutText = collectText(byId.get("global-modal-body")).join(" ");
if (!aboutText.includes("131-6111-4561") || !aboutText.includes("artxom@outlook.com") || !aboutText.includes("artxom")) {
  throw new Error("About dialog missing author/contact info: " + aboutText);
}
byId.get("global-modal").close("ok");

// 场景 A：源码态 (can_create_in_repo === true) 直接创建到 plugins/<plugin_id>/ 并展示成功回执卡
mockCanCreateInRepo = true;
await openNewToolWizardDialog();
const wizardBodyA = byId.get("global-modal-body");
const inputsA = findAll(wizardBodyA, (n) => n.tagName === "INPUT" && (n.attributes?.type === "text" || !n.attributes?.type));
inputsA[0].value = "血缘检查器";
inputsA[0].dispatch("input", { target: inputsA[0] });
inputsA[1].value = "demo_repo_tool";
inputsA[1].dispatch("input", { target: inputsA[1] });

const footerA = byId.get("global-modal-footer");
const createBtnA = findAll(footerA, (n) => n.tagName === "BUTTON" && n.textContent.includes("直接创建到 plugins/"))[0];
const zipAltBtnA = findAll(footerA, (n) => n.tagName === "BUTTON" && n.textContent.includes("导出为 ZIP"))[0];
if (!createBtnA || !zipAltBtnA) {
  throw new Error("Expected primary create-workspace button and secondary ZIP button in source mode");
}
createBtnA.click();
await new Promise((r) => setTimeout(r, 30));

const createCall = apiCalls.find((c) => c.url.includes("/api/platform/plugins/sdk/create-workspace"));
if (!createCall) throw new Error("Create workspace API was not called");
const sentCreate = JSON.parse(createCall.body);
if (sentCreate.plugin_id !== "demo_repo_tool" || sentCreate.name !== "血缘检查器") {
  throw new Error("Unexpected create-workspace payload: " + createCall.body);
}

const receiptText = collectText(byId.get("global-modal-body")).join(" ");
if (
  !receiptText.includes("plugins/demo_repo_tool") ||
  !receiptText.includes("可直接用 Antigravity 打开该子目录进行隔离开发") ||
  !receiptText.includes("python3 app.py --dev-plugin plugins/demo_repo_tool") ||
  !receiptText.includes("plugin/demo_repo_tool/v1.0.0")
) {
  throw new Error("Receipt card missing expected path/commands: " + receiptText);
}
const copyBtns = findAll(byId.get("global-modal-body"), (n) => n.tagName === "BUTTON" && collectText(n).join("").includes("复制"));
if (copyBtns.length < 3) throw new Error("Expected copy buttons on receipt card, got " + copyBtns.length);
copyBtns[0].click();
await new Promise((r) => setTimeout(r, 10));
if (!copiedTexts.includes("plugins/demo_repo_tool")) {
  throw new Error("Copy button did not copy workspace_rel_path: " + JSON.stringify(copiedTexts));
}
byId.get("global-modal").close("created");

// 场景 A2：源码态次要按钮「导出为 ZIP 压缩包」仍可正常导出
await openNewToolWizardDialog();
const inputsA2 = findAll(byId.get("global-modal-body"), (n) => n.tagName === "INPUT" && (n.attributes?.type === "text" || !n.attributes?.type));
inputsA2[0].value = "离线导出测试";
inputsA2[0].dispatch("input", { target: inputsA2[0] });
inputsA2[1].value = "demo_zip_alt";
inputsA2[1].dispatch("input", { target: inputsA2[1] });
const zipAltBtnA2 = findAll(byId.get("global-modal-footer"), (n) => n.tagName === "BUTTON" && n.textContent.includes("导出为 ZIP"))[0];
zipAltBtnA2.click();
await new Promise((r) => setTimeout(r, 30));

// 场景 B：冻结态 (can_create_in_repo === false) 自动回退为「生成并下载开发包 (.zip)」主按钮
mockCanCreateInRepo = false;
await openNewToolWizardDialog();
const wizardBodyB = byId.get("global-modal-body");
const inputsB = findAll(wizardBodyB, (n) => n.tagName === "INPUT" && (n.attributes?.type === "text" || !n.attributes?.type));
inputsB[0].value = "血缘检查器";
inputsB[0].dispatch("input", { target: inputsB[0] });
inputsB[1].value = "demo_tool";
inputsB[1].dispatch("input", { target: inputsB[1] });

const footerB = byId.get("global-modal-footer");
const unexpectedCreateB = findAll(footerB, (n) => n.tagName === "BUTTON" && n.textContent.includes("直接创建到 plugins/"))[0];
if (unexpectedCreateB) throw new Error("Frozen mode must not show direct repo workspace creation button");
const submitBtnB = findAll(footerB, (n) => n.tagName === "BUTTON" && n.textContent.includes("生成并下载"))[0];
if (!submitBtnB) throw new Error("Frozen mode ZIP submit button not found");
submitBtnB.click();
await new Promise((r) => setTimeout(r, 30));

const exportCalls = apiCalls.filter((c) => c.url.includes("/api/platform/plugins/sdk/export"));
if (exportCalls.length < 2) throw new Error("Expected both secondary and frozen ZIP export calls");
const sentFrozen = JSON.parse(exportCalls[exportCalls.length - 1].body);
if (sentFrozen.plugin_id !== "demo_tool" || sentFrozen.name !== "血缘检查器" || sentFrozen.author !== "artxom") {
  throw new Error("Unexpected export payload: " + exportCalls[exportCalls.length - 1].body);
}
ctrl.destroy();
console.log("APPLE_MENU_WIZARD_OK");
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", node_script, project_root],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, f"Node 验证失败:\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("APPLE_MENU_WIZARD_OK", proc.stdout)

    def test_09_create_repo_plugin_workspace_ci_compat_and_boundaries(self) -> None:
        """验证源码态直接创建 plugins/<plugin_id>/ 工作区、零路径脱敏、DATAOG_SDK_DIR 零漂移测试、409 防覆盖与冻结态 403 边界."""
        from core.platform import plugin_sdk_exporter

        with tempfile.TemporaryDirectory() as tmp:
            vault = os.path.join(tmp, "vault")
            tmp_plugins = os.path.join(tmp, "plugins")
            os.makedirs(tmp_plugins, exist_ok=True)
            app = create_app(private_root=vault)
            _activate_app_ctx(app.state.platform_ctx)
            client = TestClient(app)

            payload = {
                "plugin_id": "demo_repo_app",
                "name": "单仓示范插件",
                "summary": "用于验证单仓隔离开发与 CI 零漂移测试",
                "version": "1.2.0",
                "author": "artxom",
                "icon_preset": "sparkles",
                "include_workspace_table": True,
                "include_private_table": False,
                "goal_brief": "Align plugin workspace with monorepo CI runner",
            }

            with mock.patch.object(plugin_sdk_exporter, "_default_plugins_root", return_value=tmp_plugins):
                # 1. 成功创建到 plugins/demo_repo_app
                res = client.post("/api/platform/plugins/sdk/create-workspace", json=payload)
                self.assertEqual(res.status_code, 200, f"创建工作区失败: {res.text}")
                body = res.json()
                self.assertTrue(body["ok"])
                self.assertEqual(body["plugin_id"], "demo_repo_app")
                self.assertEqual(body["workspace_rel_path"], "plugins/demo_repo_app")
                self.assertEqual(body["release_tag"], "plugin/demo_repo_app/v1.2.0")
                self.assertEqual(
                    body["commands"]["dev_mount"],
                    "python3 app.py --dev-plugin plugins/demo_repo_app",
                )
                self.assertEqual(
                    body["commands"]["verify"],
                    "python3 tools/ci_plugin_runner.py verify demo_repo_app",
                )
                self.assertEqual(
                    body["commands"]["sync_sdk"],
                    "python3 tools/ci_plugin_runner.py sync-sdk demo_repo_app",
                )
                self.assertIn("plugin/demo_repo_app/v1.2.0", body["commands"]["release_tag"])

                # 严格脱敏：响应中绝不可泄露任何物理路径或私有库目录
                raw_json_txt = res.text
                for forbidden_fragment in (tmp, tmp_plugins, vault, plugin_sdk_exporter._repo_root(), "rt_plg"):
                    self.assertNotIn(forbidden_fragment, raw_json_txt)

                # 校验目录产物与模板内容
                created_dir = os.path.join(tmp_plugins, "demo_repo_app")
                self.assertTrue(os.path.isfile(os.path.join(created_dir, "plugin.json")))
                self.assertTrue(os.path.isfile(os.path.join(created_dir, ".dataog_sdk", "dev_host.py")))
                self.assertTrue(os.path.isfile(os.path.join(created_dir, ".agents", "skills", "dataog-plugin-dev", "SKILL.md")))

                with open(os.path.join(created_dir, "tests", "test_plugin.py"), encoding="utf-8") as fh:
                    test_py = fh.read()
                self.assertIn(
                    'os.environ.get("DATAOG_SDK_DIR", "").strip() or os.path.join(_ROOT, ".dataog_sdk")',
                    test_py,
                )

                with open(os.path.join(created_dir, "README.md"), encoding="utf-8") as fh:
                    readme_md = fh.read()
                self.assertIn("DataOG/plugins/demo_repo_app/", readme_md)
                self.assertIn("sync-sdk demo_repo_app", readme_md)
                self.assertIn("verify demo_repo_app", readme_md)
                self.assertIn("plugin/demo_repo_app/v1.2.0", readme_md)

                with open(os.path.join(created_dir, "AGENTS.md"), encoding="utf-8") as fh:
                    agents_md = fh.read()
                self.assertIn("plugins/demo_repo_app/", agents_md)
                self.assertIn("DATAOG_SDK_DIR", agents_md)
                self.assertIn("plugin/demo_repo_app/v1.2.0", agents_md)

                with open(os.path.join(created_dir, ".gitignore"), encoding="utf-8") as fh:
                    gi_txt = fh.read()
                self.assertIn(".dataog_sdk/", gi_txt)

                # 2. 模拟 CI 零漂移单测：删除插件内 .dataog_sdk/，改由 DATAOG_SDK_DIR 指向外部临时派生 SDK
                shutil.rmtree(os.path.join(created_dir, ".dataog_sdk"))
                ext_stage = os.path.join(tmp, "external_sdk_stage")
                export_plugin_sdk(out_dir=ext_stage, plugin_id="demo_repo_app", plugin_name="单仓示范插件", version="1.2.0")
                ci_env = dict(os.environ)
                ci_env.pop("PYTHONPATH", None)
                ci_env["DATAOG_SDK_DIR"] = os.path.join(ext_stage, ".dataog_sdk")
                ut_ci = subprocess.run(
                    [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py", "-v"],
                    cwd=created_dir,
                    env=ci_env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=30,
                )
                self.assertEqual(ut_ci.returncode, 0, f"DATAOG_SDK_DIR 零漂移单测失败:\n{ut_ci.stdout}\n{ut_ci.stderr}")

                # 3. 防覆盖保护：重复创建必须返回 409 且不得破坏已有文件
                sentinel_path = os.path.join(created_dir, "sentinel.txt")
                with open(sentinel_path, "w", encoding="utf-8") as fh:
                    fh.write("DO_NOT_OVERWRITE")
                dup_res = client.post("/api/platform/plugins/sdk/create-workspace", json=payload)
                self.assertEqual(dup_res.status_code, 409)
                self.assertTrue(os.path.isfile(sentinel_path))
                with open(sentinel_path, encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), "DO_NOT_OVERWRITE")

                # meta 同步反映已存在的 repo plugin_id
                meta_after = client.get("/api/platform/plugins/sdk/meta").json()
                self.assertIn("demo_repo_app", meta_after.get("existing_repo_plugin_ids", []))

                # 4. 非法 / 保留 ID 返回 400
                for bad in (
                    {"plugin_id": "standard_migrator", "name": "保留冲突"},
                    {"plugin_id": "Bad-Name", "name": "非法命名"},
                ):
                    bad_r = client.post("/api/platform/plugins/sdk/create-workspace", json=bad)
                    self.assertEqual(bad_r.status_code, 400)

                # 5. 冻结态安全边界：meta.can_create_in_repo=False，create-workspace 返回 403 且不写盘，ZIP 导出仍 200
                with mock.patch.object(sys, "frozen", True, create=True):
                    f_meta = client.get("/api/platform/plugins/sdk/meta").json()
                    self.assertFalse(f_meta["can_create_in_repo"])
                    self.assertEqual(f_meta["existing_repo_plugin_ids"], [])

                    f_create = client.post(
                        "/api/platform/plugins/sdk/create-workspace",
                        json={"plugin_id": "frozen_blocked_app", "name": "冻结态拦截"},
                    )
                    self.assertEqual(f_create.status_code, 403)
                    self.assertFalse(os.path.exists(os.path.join(tmp_plugins, "frozen_blocked_app")))

                    f_zip = client.post(
                        "/api/platform/plugins/sdk/export",
                        json={"plugin_id": "frozen_zip_ok", "name": "冻结态导出"},
                    )
                    self.assertEqual(f_zip.status_code, 200)

            app.state.platform_ctx.close()

    def test_10_external_plugin_native_dock_minimization_and_restore_via_node(self) -> None:
        """Node.js 运行时验证：任意外置插件（含无 this.root 直接渲染、异步挂载中最小化、别名与紧凑 Dock）原生最小化与无损恢复."""
        if getattr(sys, "frozen", False) or not shutil.which("node"):
            return

        project_root = os.path.dirname(resolve_static_dir())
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
    this.title = "";
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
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
  setAttribute(k, v) { this.attributes.set(k, String(v)); if (k === "id") this.id = String(v); }
  getAttribute(k) { return this.attributes.get(k) ?? null; }
  addEventListener(e, fn) { (this.listeners.get(e) || this.listeners.set(e, []).get(e)).push(fn); }
  removeEventListener() {}
  dispatchEvent(ev) {
    const fns = this.listeners.get(ev.type) || [];
    for (const fn of fns) fn(ev);
  }
  click() {
    this.dispatchEvent({ type: "click", target: this, stopPropagation() {}, preventDefault() {} });
  }
  findOne(pred) {
    if (pred(this)) return this;
    for (const c of this.children) {
      const hit = c?.findOne?.(pred);
      if (hit) return hit;
    }
    return null;
  }
  findAll(pred, out = []) {
    if (pred(this)) out.push(this);
    for (const c of this.children) c?.findAll?.(pred, out);
    return out;
  }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  closest() { return null; }
  contains(n) { return this === n || this.children.some(c => c.contains?.(n)); }
  focus() {}
  blur() {}
  select() {}
  showModal() { this.open = true; }
  close(v) { this.open = false; this.returnValue = v || ""; }
  remove() {}
  getBoundingClientRect() { return { top: 50, bottom: 100, left: 0, right: 800, width: 800, height: 50 }; }
}

const byId = new Map();
for (const id of [
  "os-root", "os-dock", "dock-hover-zone", "window-host", "os-login-gate",
  "menubar-active-app", "btn-menubar-workspace", "menubar-workspace-label",
  "btn-menubar-license", "menubar-license-dot", "menubar-license-label",
  "menubar-ai-dot", "menubar-ai-label", "menubar-log-badge", "menubar-clock",
  "menubar-theme-label", "dynamic-favicon", "menubar-brand-icon",
  "btn-menubar-home", "menubar-apple-menu", "btn-menubar-reload", "toast-root",
  "global-modal", "global-modal-title", "global-modal-body", "global-modal-footer", "global-modal-close",
]) {
  const n = new MockNode(id.includes("modal") ? "dialog" : "div");
  n.id = id;
  byId.set(id, n);
}

const headNode = new MockNode("head");
const colorSchemeMeta = new MockNode("meta");
colorSchemeMeta.setAttribute("content", "light dark");

globalThis.Node = MockNode;
globalThis.HTMLDialogElement = class HTMLDialogElement {};
globalThis.CustomEvent = class CustomEvent { constructor(t, d) { this.type = t; this.detail = d?.detail; } };
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.window = {
  location: { href: "http://127.0.0.1:18080/", replace() {} },
  history: { replaceState() {} },
  addEventListener() {},
  removeEventListener() {},
  dispatchEvent() {},
  innerWidth: 1440,
  innerHeight: 900,
};
globalThis.document = {
  head: headNode,
  body: new MockNode("body"),
  activeElement: null,
  createElement: (tag) => new MockNode(tag),
  createElementNS: (_ns, tag) => new MockNode(tag),
  createTextNode: (t) => Object.assign(new MockNode("#text"), { textContent: String(t) }),
  getElementById: (id) => byId.get(id) || null,
  querySelector: (sel) => (sel.includes("color-scheme") ? colorSchemeMeta : null),
  querySelectorAll: () => [],
  addEventListener() {},
  removeEventListener() {},
};
globalThis.fetch = async (url) => ({
  ok: true,
  status: 200,
  headers: new Map([["content-type", "application/json"]]),
  json: async () => {
    const u = String(url);
    if (u.includes("/auth/status")) {
      return { ok: true, authorized: true, license: { authorized: true, days_remaining: 30, expires_date: "2027-01-01" } };
    }
    return {
      ok: true, brand_name: "Data.O.G", version: "4.7.2", connections: [], catalog_trees: {}, drivers: [],
      driver_templates: [], java_runtime: {}, appearance: {}, llm_providers: [], llm_models: [],
      standard_dict_summary: {}, modules: [], logs: [], workspaces: [], active_workspace: { name: "默认" },
      plugins: [],
    };
  },
  text: async () => "{}",
});

const root = process.argv[1];
const imp = (rel) => import(pathToFileURL(path.join(root, rel)).href);
const { registerDesktopApp, registerAppAlias, getDesktopApp } = await imp("static/js/core/app_registry.js");
const { clearEl, el } = await imp("static/js/core/dom.js");
const { store } = await imp("static/js/core/state.js");

// 1. 无 this.root、直接向 container 追加多节点并缓存 this.container 的外置插件
let directMountCount = 0;
let directDestroyCount = 0;
let directInst = null;
registerDesktopApp({
  id: "plugin_direct",
  title: "无Root直渲插件",
  defaultSummary: "直接挂载容器",
  order: 70,
  loader: async () => {
    directInst = {
      container: null,
      inputEl: null,
      scrollEl: null,
      statusBadge: null,
      mount(container) {
        directMountCount += 1;
        this.container = container;
        this.inputEl = el("input", { value: "initial" });
        this.scrollEl = el("div", { className: "direct-scroll" }, el("div", { text: "row-1" }));
        this.statusBadge = el("span", { text: "v1" });
        clearEl(container, this.inputEl, this.scrollEl, this.statusBadge);
      },
      updateStatus(text) {
        this.statusBadge.textContent = text;
        this.container.appendChild(el("div", { text: `live:${text}` }));
      },
      destroy() { directDestroyCount += 1; },
      getHeaderParts() { return { center: el("span", { text: "DirectCenter" }), right: el("span", { text: "DirectRight" }) }; },
    };
    return directInst;
  },
});

// 2. 带 this.root 与可选 onMinimize / onRestore 钩子及动态摘要的外置插件
let hooksState = { min: 0, res: 0, mounts: 0 };
registerDesktopApp({
  id: "plugin_hooks",
  title: "钩子插件",
  defaultSummary: "默认摘要",
  order: 71,
  loader: async () => ({
    root: el("div", { className: "hooks-root", text: "HOOKS_BODY" }),
    mount(container) {
      hooksState.mounts += 1;
      clearEl(container, this.root);
      store.setAppSummary("plugin_hooks", "运行摘要: 已加载");
    },
    onMinimize() { hooksState.min += 1; },
    onRestore() { hooksState.res += 1; },
    destroy() {},
    getHeaderParts() { return { center: el("span", { text: "HooksCenter" }), right: null }; },
  }),
});

// 3. 异步挂载中最小化/恢复竞态验证插件
let slowMountResolve = null;
let slowMountCount = 0;
registerDesktopApp({
  id: "plugin_slow_mount",
  title: "慢挂载插件",
  order: 72,
  loader: async () => ({
    mount(container) {
      slowMountCount += 1;
      return new Promise((resolve) => {
        slowMountResolve = () => {
          clearEl(container, el("div", { text: "SLOW_MOUNT_DONE" }));
          resolve();
        };
      });
    },
    destroy() {},
    getHeaderParts() { return { center: el("span", { text: "SlowMounted" }), right: null }; },
  }),
});

// 4. 后台最小化期间挂载失败自动清理僵尸 Dock 项
let failMountReject = null;
let failDestroyCount = 0;
registerDesktopApp({
  id: "plugin_fail_bg",
  title: "后台失败插件",
  order: 73,
  loader: async () => ({
    mount() {
      return new Promise((_resolve, reject) => {
        failMountReject = () => reject(new Error("async bg mount failed"));
      });
    },
    destroy() { failDestroyCount += 1; },
    getHeaderParts() { return { center: null, right: null }; },
  }),
});

// 5. plugin_id != app_id 别名 + 额外插件填充以验证 Dock .is-compact
registerDesktopApp({
  id: "custom_alias_app",
  title: "别名插件",
  defaultSummary: "别名摘要",
  order: 74,
  loader: async () => ({
    mount(container) { clearEl(container, el("div", { text: "ALIAS_BODY" })); },
    destroy() {},
    getHeaderParts() { return { center: null, right: null }; },
  }),
});
if (!registerAppAlias("plugin_alias_pkg", "custom_alias_app")) {
  throw new Error("registerAppAlias should register alias -> target app_id");
}
for (let i = 0; i < 3; i += 1) {
  registerDesktopApp({
    id: `extra_plg_${i}`,
    title: `扩展${i}`,
    order: 80 + i,
    loader: async () => ({ mount(c) { clearEl(c, el("div", { text: `E${i}` })); }, getHeaderParts: () => ({}) }),
  });
}

await imp("static/js/main.js");
await new Promise((r) => setTimeout(r, 30));

const winHost = byId.get("window-host");
const dockEl = byId.get("os-dock");
const findTile = (appId) => dockEl.findOne((n) => n.dataset?.drawerApp === appId);
const findMinBtn = () => winHost.findOne((n) => n.className?.includes("tl-min"));
const findCloseBtn = () => winHost.findOne((n) => n.className?.includes("tl-close"));

// --- 场景 1: 无 this.root 插件最小化与无损恢复 ---
store.openApp("plugin_direct");
await new Promise((r) => setTimeout(r, 20));
if (directMountCount !== 1 || winHost.hidden) throw new Error("plugin_direct should open");
const origWinBody = winHost.children[0]?.children?.[1];
directInst.inputEl.value = "unsaved_user_edit";
directInst.scrollEl.scrollTop = 240;
directInst.scrollEl.scrollLeft = 18;

findMinBtn().click();
await new Promise((r) => setTimeout(r, 15));
if (!winHost.hidden || store.state.activeApp !== null) {
  throw new Error("Minimizing plugin_direct should return to desktop");
}
if (!store.state.minimizedApps.includes("plugin_direct") || !findTile("plugin_direct")) {
  throw new Error("plugin_direct minimized tile should appear in Dock");
}
if (!dockEl.findOne((n) => n.className === "dock-separator")) {
  throw new Error("Dock separator should appear when plugin is minimized");
}
// 模拟浏览器从 DOM 摘除后 scrollTop/scrollLeft 被重置为 0
directInst.scrollEl.scrollTop = 0;
directInst.scrollEl.scrollLeft = 0;

findTile("plugin_direct").click();
await new Promise((r) => setTimeout(r, 20));
const restoredWinBody = winHost.children[0]?.children?.[1];
if (restoredWinBody !== origWinBody) {
  throw new Error("Restored plugin should reuse the exact persistent winBody container");
}
if (directMountCount !== 1 || directInst.inputEl.value !== "unsaved_user_edit") {
  throw new Error("Restored plugin must not re-mount and must keep unsaved input");
}
if (directInst.scrollEl.scrollTop !== 240 || directInst.scrollEl.scrollLeft !== 18) {
  throw new Error(`Scroll position not restored: top=${directInst.scrollEl.scrollTop}, left=${directInst.scrollEl.scrollLeft}`);
}
directInst.updateStatus("after_restore");
if (!restoredWinBody.findOne((n) => n.textContent === "live:after_restore")) {
  throw new Error("Cached container reference must continue updating the restored window");
}

// --- 场景 2 & 3: 切换自动最小化、钩子触发与多最小化图标 ---
store.openApp("plugin_hooks");
await new Promise((r) => setTimeout(r, 20));
if (!findTile("plugin_direct")) {
  throw new Error("Opening plugin_hooks should auto-minimize plugin_direct into Dock");
}
store.openApp("settings");
await new Promise((r) => setTimeout(r, 20));
const hooksTile = findTile("plugin_hooks");
if (!hooksTile || hooksState.min !== 1) {
  throw new Error(`Expected plugin_hooks onMinimize=1 and Dock tile, got min=${hooksState.min}`);
}
const hooksTooltip = hooksTile.findOne((n) => n.className === "dock-tooltip");
if (!hooksTooltip?.textContent?.includes("运行摘要: 已加载")) {
  throw new Error(`Expected dynamic summary in Dock tooltip, got ${hooksTooltip?.textContent}`);
}
hooksTile.click();
await new Promise((r) => setTimeout(r, 20));
if (hooksState.res !== 1 || hooksState.mounts !== 1 || !findTile("settings")) {
  throw new Error("Restoring plugin_hooks from Dock failed");
}
findCloseBtn().click();
await new Promise((r) => setTimeout(r, 15));
if (findTile("plugin_hooks") || store.state.minimizedApps.includes("plugin_hooks")) {
  throw new Error("Closing plugin_hooks should remove it from Dock");
}

// --- 场景 4: 异步 mount 进行中最小化并立即恢复，不得重复调用 mount() ---
store.openApp("plugin_slow_mount");
await new Promise((r) => setTimeout(r, 15));
findMinBtn().click();
await new Promise((r) => setTimeout(r, 15));
if (!findTile("plugin_slow_mount")) throw new Error("plugin_slow_mount should minimize while mounting");
findTile("plugin_slow_mount").click();
await new Promise((r) => setTimeout(r, 15));
slowMountResolve();
await new Promise((r) => setTimeout(r, 20));
if (slowMountCount !== 1 || !winHost.findOne((n) => n.textContent === "SLOW_MOUNT_DONE")) {
  throw new Error(`Slow mount minimized+restored in-flight should mount once and render cleanly: count=${slowMountCount}`);
}
findCloseBtn().click();
await new Promise((r) => setTimeout(r, 15));

// --- 场景 5: 异步 mount 在后台最小化期间失败，自动清理 Dock 僵尸项 ---
store.openApp("plugin_fail_bg");
await new Promise((r) => setTimeout(r, 15));
findMinBtn().click();
await new Promise((r) => setTimeout(r, 15));
if (!findTile("plugin_fail_bg")) throw new Error("plugin_fail_bg should appear in Dock before failing");
failMountReject();
await new Promise((r) => setTimeout(r, 25));
if (failDestroyCount < 1 || findTile("plugin_fail_bg") || store.state.minimizedApps.includes("plugin_fail_bg")) {
  throw new Error("Failed background mount must destroy session and prune minimized tile");
}

// --- 场景 6: 别名路由 + 大小写归一化 + 紧凑 Dock (.is-compact) ---
store.openApp("PLUGIN_ALIAS_PKG");
await new Promise((r) => setTimeout(r, 20));
if (store.state.activeApp !== "custom_alias_app") {
  throw new Error(`Expected alias resolution to custom_alias_app, got ${store.state.activeApp}`);
}
store.minimizeApp("PLUGIN_ALIAS_PKG");
await new Promise((r) => setTimeout(r, 15));
if (!findTile("custom_alias_app")) {
  throw new Error("Minimizing via plugin_id alias should render target app_id in Dock");
}
if (!getDesktopApp("CUSTOM_ALIAS_APP")) {
  throw new Error("getDesktopApp should be case-insensitive");
}
if (!dockEl.classList.contains("is-compact")) {
  throw new Error("Dock should enable .is-compact when total items >= 11");
}

// 清理剩余最小化应用
for (const id of [...store.state.minimizedApps]) {
  store.closeApp(id);
}
if (directDestroyCount !== 1) {
  throw new Error(`Expected directInst destroy=1, got ${directDestroyCount}`);
}

console.log("EXTERNAL_PLUGIN_DOCK_MINIMIZE_OK");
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
            f"Node 外置插件 Dock 最小化回归验证失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("EXTERNAL_PLUGIN_DOCK_MINIMIZE_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
