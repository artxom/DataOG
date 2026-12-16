"""Data.O.G Windows [WinError 5] 拒绝访问根治回归测试与 SVN / Git 团队分发端到端测试."""

from __future__ import annotations

import datetime
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

from app import create_app
import build_update_pack
from core.platform.context import PlatformContext
from core.platform.license_hub import (
    SCOPE_GLOBAL,
    ed25519_derive_pubkey,
    issue_activation_code_for_seed,
)
from core.platform.plugin_package import build_plugin_package
from core.platform.storage_paths import (
    redact_private_storage_paths,
    same_filesystem_path,
)
from core.platform.vcs_sync.backends import SvnBackend, VcsBackendError
from core.platform.vcs_sync.distribution import DIST_DIR_NAME, is_valid_dist_rel_path
from core.platform.vcs_sync.sharded_bundle import diff_and_apply_bundle_to_worktree
from tests.test_incremental_updates import _clone_minimal_source, _stamp_cloned_version
from tests.test_modules_and_api import TestClient
from tests.test_vcs_sync import _create_svn_shim_executable, _init_bare_git_repo
from tools.export_plugin_sdk import export_plugin_sdk

_DIST_SIGN_SEED = b"DataOG-VcsDist-Test-Seed-0000001"
_DIST_SIGN_PUBKEY = ed25519_derive_pubkey(_DIST_SIGN_SEED)


def _activate_ctx(ctx: PlatformContext) -> None:
    lic_seed = b"dataog-vcs-dist-lic-seed-0000001"
    ctx.license_hub._bind_test_pubkey(ed25519_derive_pubkey(lic_seed))
    code = issue_activation_code_for_seed(
        lic_seed,
        scope=SCOPE_GLOBAL,
        duration_days=90,
        expiry_date=datetime.date.today() + datetime.timedelta(days=89),
    )
    ctx.license_hub.activate(code)


def _build_signed_update_zip(tmp_dir: str, version: str, *, summary: str = "", notes: str = "") -> bytes:
    """用临时签名密钥构建合法加密签名增量更新包 DataOG-Update-vX.Y.Z.zip（零触碰生产密钥）."""
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src_clone = os.path.join(tmp_dir, f"src_{version.replace('.', '_')}")
    if not os.path.isdir(src_clone):
        _clone_minimal_source(project_root, src_clone)
    _stamp_cloned_version(src_clone, version)
    out_dir = os.path.join(tmp_dir, f"out_upd_{version.replace('.', '_')}")
    res = build_update_pack.build_update_pack(
        source_dir=src_clone,
        output_dir=out_dir,
        version=version,
        seed=_DIST_SIGN_SEED,
        allow_custom_seed=True,
        summary=summary or f"Data.O.G {version} 增量更新",
        notes=notes or f"修复与增强 {version}",
    )
    with open(res["zip_path"], "rb") as fh:
        return fh.read()


def _build_signed_plugin_dogapp(
    tmp_dir: str,
    *,
    plugin_id: str,
    name: str,
    version: str,
    min_platform_version: str = "4.0.0",
    max_platform_version: str = "",
    summary: str = "",
) -> bytes:
    """导出标准插件骨架并用测试私钥签名生成 .dogapp 包."""
    plug_dir = os.path.join(tmp_dir, f"plug_{plugin_id}_{version.replace('.', '_')}")
    export_plugin_sdk(
        out_dir=plug_dir,
        zip_path=None,
        plugin_id=plugin_id,
        plugin_name=name,
    )
    manifest_path = os.path.join(plug_dir, "plugin.json")
    with open(manifest_path, "r", encoding="utf-8") as fh:
        mf = json.load(fh)
    mf["version"] = version
    mf["summary"] = summary or f"{name} v{version}"
    mf["min_platform_version"] = min_platform_version
    if max_platform_version:
        mf["max_platform_version"] = max_platform_version
    else:
        mf.pop("max_platform_version", None)
    with open(manifest_path, "w", encoding="utf-8") as fh:
        json.dump(mf, fh, ensure_ascii=False, indent=2)

    out_dir = os.path.join(tmp_dir, f"out_plug_{plugin_id}_{version.replace('.', '_')}")
    res = build_plugin_package(
        plugin_dir=plug_dir,
        output_dir=out_dir,
        seed=_DIST_SIGN_SEED,
        allow_custom_seed=True,
    )
    with open(res["dogapp_path"], "rb") as fh:
        return fh.read()


class TestWindowsWinError5Hardening(unittest.TestCase):
    """回归验证 Windows [WinError 5] 拒绝访问的根因修复、原子轮换兜底与 SVN 锁自愈."""

    def test_replace_workspace_rotates_cleanly_when_dst_locked_winerror5_and_gc_orphan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            priv_root = os.path.join(tmp, "vault_a")
            ctx = PlatformContext(private_root=priv_root)
            try:
                ws_id = ctx.workspace_hub.get_active_workspace_summary()["workspace_id"]
                old_rec = ctx.store.get_workspace_record(ws_id)
                assert old_rec is not None
                old_file_name = old_rec["file_name"]
                old_dst_path = ctx.workspace_hub._resolve_safe_workspace_path(old_file_name)

                # 先准备一份包含业务数据的导出字节流作为远端拉取快照
                ctx.workspace_hub.update_workspace(ws_id, name="同步后工作区")
                ctx.standard_catalog.upsert_item(
                    {
                        "std_code": "STD_WIN5_01",
                        "cn_name": "测试标准",
                        "en_abbr": "TEST_STD",
                        "data_type": "VARCHAR(64)",
                    }
                )
                remote_bytes, _ = ctx.workspace_hub.export_workspace_bytes(ws_id)

                # 本地修改数据后再用远端快照覆盖，同时模拟 Windows AV/EDR 对 dst_path 抛出 WinError 5
                ctx.standard_catalog.delete_item("STD_WIN5_01")
                self.assertEqual(ctx.standard_catalog.get_summary()["total_count"], 0)

                real_replace = os.replace
                blocked_calls = []

                def _flaky_replace(src: str, dst: str) -> None:
                    if same_filesystem_path(dst, old_dst_path):
                        blocked_calls.append((src, dst))
                        err = PermissionError(13, "拒绝访问。", src, None, dst)
                        err.winerror = 5  # type: ignore[attr-defined]
                        raise err
                    return real_replace(src, dst)

                with mock.patch("core.platform.storage_paths.os.replace", side_effect=_flaky_replace):
                    rep = ctx.workspace_hub.replace_workspace_from_bytes(
                        ws_id,
                        filename="trunk.dataog.db",
                        raw_bytes=remote_bytes,
                        update_meta=True,
                        switch_immediately=True,
                    )

                self.assertTrue(len(blocked_calls) >= 1, "应先尝试原地替换并在 WinError 5 后触发轮换")
                self.assertEqual(rep["workspace"]["name"], "同步后工作区")
                self.assertEqual(ctx.standard_catalog.get_summary()["total_count"], 1)

                new_rec = ctx.store.get_workspace_record(ws_id)
                assert new_rec is not None
                self.assertNotEqual(new_rec["file_name"], old_file_name)
                new_path = ctx.workspace_hub._resolve_safe_workspace_path(new_rec["file_name"])
                self.assertTrue(os.path.isfile(new_path))
                self.assertTrue(same_filesystem_path(ctx.store.workspace_db_path, new_path))

                # 模拟进程重启后自动挂载轮换后的新文件名，数据 100% 保持完整
                ctx.close()
                ctx2 = PlatformContext(private_root=priv_root)
                try:
                    self.assertTrue(same_filesystem_path(ctx2.store.workspace_db_path, new_path))
                    self.assertEqual(ctx2.standard_catalog.get_summary()["total_count"], 1)
                finally:
                    ctx2.close()
            finally:
                ctx.close()

    def test_replace_workspace_copyfile_fallback_when_source_rename_also_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            priv_root = os.path.join(tmp, "vault_b")
            ctx = PlatformContext(private_root=priv_root)
            try:
                ws_id = ctx.workspace_hub.get_active_workspace_summary()["workspace_id"]
                ctx.standard_catalog.upsert_item(
                    {
                        "std_code": "STD_COPY_01",
                        "cn_name": "复制兜底标准",
                        "en_abbr": "COPY_STD",
                        "data_type": "VARCHAR(32)",
                    }
                )
                remote_bytes, _ = ctx.workspace_hub.export_workspace_bytes(ws_id)
                ctx.standard_catalog.delete_item("STD_COPY_01")

                # 模拟 AV 扫描临时文件导致所有 os.replace 全部抛出 PermissionError (WinError 5)
                def _always_denied(src: str, dst: str) -> None:
                    err = PermissionError(13, "拒绝访问。", src, None, dst)
                    err.winerror = 5  # type: ignore[attr-defined]
                    raise err

                with mock.patch("core.platform.storage_paths.os.replace", side_effect=_always_denied):
                    rep = ctx.workspace_hub.replace_workspace_from_bytes(
                        ws_id,
                        filename="trunk.dataog.db",
                        raw_bytes=remote_bytes,
                        update_meta=True,
                        switch_immediately=True,
                    )

                self.assertEqual(rep["counts"]["standard_dictionary"], 1)
                self.assertEqual(ctx.standard_catalog.get_summary()["total_count"], 1)
            finally:
                ctx.close()

    def test_redaction_collapses_double_private_readonly_shards_and_svn_transient_lock_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. 验证脱敏不再拼接出 <private>/<private>
            priv_root = os.path.join(tmp, "vault_c")
            ctx = PlatformContext(private_root=priv_root)
            try:
                raw_win_err = (
                    f"[WinError 5] 拒绝访问。: '{priv_root}\\ws_store\\s_rep_1234.tmp' -> "
                    f"'{priv_root}\\ws_store\\s_abcd1234.dat'"
                )
                redacted = ctx.vcs_sync_hub._redact(raw_win_err)
                self.assertNotIn("<private>/<private>", redacted)
                self.assertNotIn("<private>\\<private>", redacted)
                self.assertNotIn("ws_store", redacted)
                self.assertNotIn(priv_root, redacted)

                # 2. 验证 diagnostics_hub 不绕过持久连接直接 sqlite3.connect 活动工作区
                snap = ctx.diagnostics_hub.collect_environment_snapshot()
                self.assertIn(snap["storage"]["workspace_journal_mode"], ("WAL", "DELETE", "MEMORY"))
            finally:
                ctx.close()

            # 3. 验证只读分片文件覆写与删除不会因只读属性报错
            wt_dir = os.path.join(tmp, "wt_ro")
            target_file = os.path.join(wt_dir, "trunk", "workspace_meta.json")
            obsolete_file = os.path.join(wt_dir, "trunk", "obsolete.jsonl")
            os.makedirs(os.path.dirname(target_file), exist_ok=True)
            with open(target_file, "wb") as fh:
                fh.write(b"old")
            with open(obsolete_file, "wb") as fh:
                fh.write(b"stale")
            os.chmod(target_file, stat.S_IREAD)
            os.chmod(obsolete_file, stat.S_IREAD)
            try:
                diff = diff_and_apply_bundle_to_worktree(
                    wt_dir,
                    "trunk",
                    {"workspace_meta.json": b"new-content"},
                    write_changes=True,
                )
                self.assertEqual(diff.modified, ["trunk/workspace_meta.json"])
                self.assertEqual(diff.deleted, ["trunk/obsolete.jsonl"])
                with open(target_file, "rb") as fh:
                    self.assertEqual(fh.read(), b"new-content")
                self.assertFalse(os.path.exists(obsolete_file))
            finally:
                if os.path.exists(target_file):
                    os.chmod(target_file, stat.S_IWRITE | stat.S_IREAD)

            # 4. 验证 SVN update 遇 Windows 瞬时锁 (E720005) 时自动 cleanup 并重试成功
            svn_wc = os.path.join(tmp, "svn_wc_retry")
            os.makedirs(os.path.join(svn_wc, ".svn"), exist_ok=True)
            backend = SvnBackend(repo_url="https://svn.example.local/svn/team/trunk", worktree_dir=svn_wc)
            calls = []

            def _fake_run_svn(sub_args, **_kwargs):
                sub = sub_args[0]
                calls.append(sub)
                if sub == "update" and calls.count("update") == 1:
                    raise VcsBackendError("svn: E720005: Can't move '.svn/tmp/x' to 'a': Access is denied.")
                return subprocess.CompletedProcess(args=["svn", *sub_args], returncode=0, stdout="", stderr="")

            with mock.patch.object(backend, "_is_valid_svn_worktree", return_value=True), \
                 mock.patch.object(backend, "_remove_unversioned_entries", return_value=None), \
                 mock.patch.object(backend, "get_head_revision", return_value="12"), \
                 mock.patch.object(backend, "_run_svn", side_effect=_fake_run_svn):
                res = backend.ensure_synced_worktree()
            self.assertEqual(res["remote_revision"], "12")
            self.assertEqual(calls.count("update"), 2)
            self.assertGreaterEqual(calls.count("cleanup"), 2)


class TestVcsTeamDistribution(unittest.TestCase):
    """SVN / Git 团队分发更新与插件（双轨推送、同版本兼容过滤、三选项偏好、安装与下架）端到端测试."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._pkg_tmp = tempfile.TemporaryDirectory(prefix="dataog_dist_pkgs_")
        cls.upd_521 = _build_signed_update_zip(
            cls._pkg_tmp.name, "5.2.1", summary="5.2.1 紧急修复", notes="修复 SVN 文件锁与并发问题"
        )
        cls.upd_530 = _build_signed_update_zip(
            cls._pkg_tmp.name, "5.3.0", summary="5.3.0 同大版本累计更新", notes="从 5.0.0 起累计平滑直升 5.3.0"
        )
        cls.upd_600 = _build_signed_update_zip(
            cls._pkg_tmp.name, "6.0.0", summary="6.0.0 跨大版本", notes="需升级完整客户端"
        )
        cls.plug_v110 = _build_signed_plugin_dogapp(
            cls._pkg_tmp.name,
            plugin_id="team_helper",
            name="团队小助手",
            version="1.1.0",
            min_platform_version="5.0.0",
            summary="团队协作辅助工具",
        )
        cls.plug_v120 = _build_signed_plugin_dogapp(
            cls._pkg_tmp.name,
            plugin_id="team_helper",
            name="团队小助手",
            version="1.2.0",
            min_platform_version="5.0.0",
            summary="新增批量校验能力",
        )
        cls.plug_future = _build_signed_plugin_dogapp(
            cls._pkg_tmp.name,
            plugin_id="future_tool",
            name="未来插件",
            version="1.0.0",
            min_platform_version="9.0.0",
            summary="仅支持 9.0+",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._pkg_tmp.cleanup()

    def _make_client_app(self, priv_root: str, *, base_version: str = "5.2.0"):
        ctx = PlatformContext(
            private_root=priv_root,
            base_version=base_version,
            verifier_pubkey=_DIST_SIGN_PUBKEY,
        )
        ctx.app_version = base_version
        ctx.update_hub.running_version = base_version
        ctx.update_hub.base_version = base_version
        ctx.plugin_hub.platform_version = base_version
        _activate_ctx(ctx)
        app = create_app(ctx=ctx)
        return ctx, TestClient(app)

    def test_svn_dual_track_distribution_full_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svn_store = os.path.join(tmp, "svn_repo_store")
            svn_cli = _create_svn_shim_executable(tmp, svn_store)
            svn_url = "https://svn.company.local/svn/dataog/trunk"

            ctx_admin, api_admin = self._make_client_app(os.path.join(tmp, "admin_vault"), base_version="5.0.0")
            ctx_member, api_member = self._make_client_app(os.path.join(tmp, "member_vault"), base_version="5.0.0")
            try:
                # 1. 管理员与成员分别接入同一个 SVN 仓库
                for api_cli, user in ((api_admin, "admin_user"), (api_member, "member_user")):
                    r = api_cli.put(
                        "/api/platform/vcs/config",
                        json={
                            "enabled": True,
                            "provider": "svn",
                            "repo_url": svn_url,
                            "auth_mode": "password",
                            "username": user,
                            "password": "secret-password-999",
                            "auto_sync_enabled": False,
                            "cli_path": svn_cli,
                            "sync_immediately": True,
                        },
                    )
                    self.assertEqual(r.status_code, 200, r.text)

                # 2. 管理员预检并推送 5.2.1 同大版本增量更新 + 团队小助手 v1.1.0 + 跨大版本 6.0.0 + 未来插件 9.0+
                r_insp = api_admin.post(
                    "/api/platform/vcs/distribution/inspect",
                    files={"file": ("DataOG-Update-v5.2.1.zip", self.upd_521, "application/zip")},
                )
                self.assertEqual(r_insp.status_code, 200, r_insp.text)
                insp = r_insp.json()
                self.assertEqual(insp["kind"], "update")
                self.assertEqual(insp["version"], "5.2.1")
                self.assertEqual(insp["series"], "5")
                self.assertEqual(insp["min_base_version"], "5.0.0")
                self.assertTrue(insp["compatible_with_self"])

                r_pub_upd = api_admin.post(
                    "/api/platform/vcs/distribution/publish",
                    files={"file": ("DataOG-Update-v5.2.1.zip", self.upd_521, "application/zip")},
                    data={"note": "请同组同事及时更新 5.2.1", "replace_existing": "true"},
                )
                self.assertEqual(r_pub_upd.status_code, 200, r_pub_upd.text)
                self.assertEqual(r_pub_upd.json()["published"]["rel_path"], "_dataog_dist/updates/DataOG-Update-v5.2.1.zip")

                r_pub_plg = api_admin.post(
                    "/api/platform/vcs/distribution/publish",
                    files={"file": ("team_helper-v1.1.0.dogapp", self.plug_v110, "application/octet-stream")},
                    data={"note": "团队必备小助手", "replace_existing": "true"},
                )
                self.assertEqual(r_pub_plg.status_code, 200, r_pub_plg.text)

                # 同时推送一个跨大版本 6.0.0 与不兼容未来插件（客户端应过滤，绝不弹窗）
                self.assertEqual(
                    api_admin.post(
                        "/api/platform/vcs/distribution/publish",
                        files={"file": ("DataOG-Update-v6.0.0.zip", self.upd_600, "application/zip")},
                        data={"replace_existing": "true"},
                    ).status_code,
                    200,
                )
                self.assertEqual(
                    api_admin.post(
                        "/api/platform/vcs/distribution/publish",
                        files={"file": ("future_tool-v1.0.0.dogapp", self.plug_future, "application/octet-stream")},
                        data={"replace_existing": "true"},
                    ).status_code,
                    200,
                )

                # 3. 模拟管理员用 TortoiseSVN 手工往 _dataog_dist/ 放一个非法篡改文件（零信任拦截）
                admin_backend = ctx_admin.vcs_sync_hub._build_backend(ctx_admin.vcs_sync_hub._load_config())
                bad_rel = "_dataog_dist/plugins/unsigned_fake.zip"
                bad_abs = os.path.join(admin_backend.worktree_dir, *bad_rel.split("/"))
                os.makedirs(os.path.dirname(bad_abs), exist_ok=True)
                with open(bad_abs, "wb") as fh:
                    fh.write(b"PK\x03\x04not-a-signed-package")
                admin_backend.commit_and_push([bad_rel], "manual drop bad zip")

                # 4. 成员端执行 SVN 同步（即使工作区无变化也自动发现 _dataog_dist/ 分发包）
                r_sync = api_member.post("/api/platform/vcs/sync")
                self.assertEqual(r_sync.status_code, 200, r_sync.text)

                boot = api_member.get("/api/platform/bootstrap").json()
                dist_sum = boot["vcs_sync"]["distribution"]
                self.assertEqual(dist_sum["pending_count"], 2)
                self.assertEqual(dist_sum["pending_updates"], 1)
                self.assertEqual(dist_sum["pending_plugins"], 1)
                pending_keys = [it["item_key"] for it in dist_sum["pending_items"]]
                self.assertEqual(pending_keys, ["update:5.2.1", "plugin:team_helper:1.1.0"])

                dist_full = api_member.get("/api/platform/vcs/distribution").json()["distribution"]
                self.assertEqual(len(dist_full["incompatible_items"]), 2)
                self.assertEqual(len(dist_full["invalid_items"]), 1)
                self.assertEqual(dist_full["invalid_items"][0]["rel_path"], bad_rel)
                # 严禁泄露任何私有物理路径
                self.assertNotIn(tmp, json.dumps(dist_full, ensure_ascii=False))

                # 5. 成员选择「不再提示此版本」(5.2.1) 与「不再提示此插件」(team_helper)
                r_pref1 = api_member.post(
                    "/api/platform/vcs/distribution/preference",
                    json={
                        "action": "dismiss_version",
                        "kind": "update",
                        "target_id": "dataog",
                        "version": "5.2.1",
                        "title": "Data.O.G v5.2.1",
                    },
                )
                self.assertEqual(r_pref1.status_code, 200, r_pref1.text)
                self.assertEqual(r_pref1.json()["distribution"]["summary"]["pending_count"], 1)

                r_pref2 = api_member.post(
                    "/api/platform/vcs/distribution/preference",
                    json={
                        "action": "mute_plugin",
                        "kind": "plugin",
                        "target_id": "team_helper",
                        "version": "1.1.0",
                        "title": "团队小助手",
                    },
                )
                self.assertEqual(r_pref2.status_code, 200, r_pref2.text)
                self.assertEqual(r_pref2.json()["distribution"]["summary"]["pending_count"], 0)
                self.assertEqual(len(r_pref2.json()["distribution"]["ignored_items"]), 2)

                # 6. 管理员发布同大版本更高特性版 5.3.0（自动替换同 5.x 的 5.2.1，但不误删 6.0.0）与 team_helper v1.2.0
                r_pub_530 = api_admin.post(
                    "/api/platform/vcs/distribution/publish",
                    files={"file": ("DataOG-Update-v5.3.0.zip", self.upd_530, "application/zip")},
                    data={"note": "5.3.0 同大版本累计更新", "replace_existing": "true"},
                )
                self.assertEqual(r_pub_530.status_code, 200, r_pub_530.text)
                self.assertIn("_dataog_dist/updates/DataOG-Update-v5.2.1.zip", r_pub_530.json()["replaced_paths"])
                self.assertNotIn("_dataog_dist/updates/DataOG-Update-v6.0.0.zip", r_pub_530.json()["replaced_paths"])

                r_pub_120 = api_admin.post(
                    "/api/platform/vcs/distribution/publish",
                    files={"file": ("team_helper-v1.2.0.dogapp", self.plug_v120, "application/octet-stream")},
                    data={"note": "1.2.0 升级", "replace_existing": "true"},
                )
                self.assertEqual(r_pub_120.status_code, 200, r_pub_120.text)
                self.assertIn("_dataog_dist/plugins/team_helper-v1.1.0.dogapp", r_pub_120.json()["replaced_paths"])

                # 成员刷新：5.3.0 为同大版本更高版本应重新提醒（5.0.0 底座可直接直升）；team_helper 整插件已静默保持不打扰
                r_ref = api_member.post("/api/platform/vcs/distribution/refresh")
                self.assertEqual(r_ref.status_code, 200, r_ref.text)
                ref_dist = r_ref.json()["distribution"]
                self.assertEqual([x["item_key"] for x in ref_dist["pending_items"]], ["update:5.3.0"])

                # 成员恢复 team_helper 提醒 -> 两项均回到 pending
                r_res = api_member.post(
                    "/api/platform/vcs/distribution/preference",
                    json={"action": "restore", "kind": "plugin", "target_id": "team_helper"},
                )
                self.assertEqual(r_res.status_code, 200, r_res.text)
                restored_pending = r_res.json()["distribution"]["pending_items"]
                self.assertEqual([x["item_key"] for x in restored_pending], ["update:5.3.0", "plugin:team_helper:1.2.0"])

                # 7. 成员一键批量安装 5.3.0 更新与 team_helper v1.2.0 插件
                r_inst = api_member.post(
                    "/api/platform/vcs/distribution/install",
                    json={
                        "items": [
                            {"rel_path": x["rel_path"], "sha256": x["sha256"]}
                            for x in restored_pending
                        ]
                    },
                )
                self.assertEqual(r_inst.status_code, 200, r_inst.text)
                inst_body = r_inst.json()
                self.assertTrue(inst_body["ok"])
                self.assertEqual(inst_body["installed_count"], 2)
                self.assertEqual(inst_body["failed_count"], 0)
                self.assertTrue(inst_body["restart_required"])
                self.assertEqual(inst_body["distribution"]["summary"]["pending_count"], 0)

                upd_st = ctx_member.update_hub.get_status()
                self.assertEqual(upd_st["active_patch_version"], "5.3.0")
                self.assertTrue(upd_st["restart_required"])

                plg_st = ctx_member.plugin_hub.get_status()
                installed_helper = next(p for p in plg_st["plugins"] if p["plugin_id"] == "team_helper")
                self.assertEqual(installed_helper["active_version"], "1.2.0")
                self.assertEqual(installed_helper["source"], "vcs_dist")

                # 8. 下架与路径穿越拦截测试
                r_bad_del = api_admin.delete("/api/platform/vcs/distribution/item?rel_path=trunk/trunk.dataog.json")
                self.assertEqual(r_bad_del.status_code, 400)
                r_bad_cat = api_admin.delete("/api/platform/vcs/distribution/item?rel_path=_dataog_dist/catalog.json")
                self.assertEqual(r_bad_cat.status_code, 400)
                r_del_fake = api_admin.delete(f"/api/platform/vcs/distribution/item?rel_path={bad_rel}")
                self.assertEqual(r_del_fake.status_code, 200, r_del_fake.text)
                self.assertEqual(len(r_del_fake.json()["distribution"]["invalid_items"]), 0)
            finally:
                ctx_admin.close()
                ctx_member.close()

    def test_git_real_bare_repo_distribution_publish_install_and_remove(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bare_repo = _init_bare_git_repo(os.path.join(tmp, "team_dist.git"))
            ctx_a, api_a = self._make_client_app(os.path.join(tmp, "git_a"), base_version="5.2.0")
            ctx_b, api_b = self._make_client_app(os.path.join(tmp, "git_b"), base_version="5.2.0")
            try:
                for api_cli in (api_a, api_b):
                    r = api_cli.put(
                        "/api/platform/vcs/config",
                        json={
                            "enabled": True,
                            "provider": "git",
                            "repo_url": bare_repo,
                            "auth_mode": "none",
                            "auto_sync_enabled": False,
                            "sync_immediately": True,
                        },
                    )
                    self.assertEqual(r.status_code, 200, r.text)

                # A 推送插件至 Git 仓库
                r_pub = api_a.post(
                    "/api/platform/vcs/distribution/publish",
                    files={"file": ("team_helper-v1.1.0.dogapp", self.plug_v110, "application/octet-stream")},
                    data={"note": "Git 团队插件首发"},
                )
                self.assertEqual(r_pub.status_code, 200, r_pub.text)

                # B 同步并安装
                self.assertEqual(api_b.post("/api/platform/vcs/sync").status_code, 200)
                dist_b = api_b.get("/api/platform/vcs/distribution").json()["distribution"]
                self.assertEqual(len(dist_b["pending_items"]), 1)
                target = dist_b["pending_items"][0]
                self.assertEqual(target["target_id"], "team_helper")

                r_inst = api_b.post(
                    "/api/platform/vcs/distribution/install",
                    json={"items": [{"rel_path": target["rel_path"], "sha256": target["sha256"]}]},
                )
                self.assertEqual(r_inst.status_code, 200, r_inst.text)
                self.assertEqual(r_inst.json()["installed_count"], 1)

                # A 下架该插件 -> B 刷新后不再可见
                r_rm = api_a.delete(f"/api/platform/vcs/distribution/item?rel_path={target['rel_path']}")
                self.assertEqual(r_rm.status_code, 200, r_rm.text)
                dist_b2 = api_b.post("/api/platform/vcs/distribution/refresh").json()["distribution"]
                self.assertEqual(len(dist_b2["all_items"]), 0)
            finally:
                ctx_a.close()
                ctx_b.close()

    def test_dist_rel_path_security_guard(self) -> None:
        self.assertTrue(is_valid_dist_rel_path("_dataog_dist/updates/DataOG-Update-v5.2.1.zip")[0])
        self.assertTrue(is_valid_dist_rel_path("team_a/_dataog_dist/plugins/toolkit-v1.0.0.dogapp")[0])
        self.assertFalse(is_valid_dist_rel_path("_dataog_dist/catalog.json", allow_catalog=False)[0])
        self.assertTrue(is_valid_dist_rel_path("_dataog_dist/catalog.json", allow_catalog=True)[0])
        self.assertFalse(is_valid_dist_rel_path("trunk/trunk.dataog.json")[0])
        self.assertFalse(is_valid_dist_rel_path("_dataog_dist/../evil.zip")[0])
        self.assertFalse(is_valid_dist_rel_path("_dataog_dist/updates/readme.txt")[0])

    def test_frontend_vcs_dist_prompt_three_options_and_zero_xss_via_node(self) -> None:
        """静态零 XSS 守卫 + Node.js 真实执行验证三态提醒弹窗（立即安装 / 现在不安装 / 不再提示）."""
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for rel in ("static/js/ui/vcs_dist_prompt.js", "static/js/views/vcs_sync_view.js"):
            with open(os.path.join(project_root, rel), "r", encoding="utf-8") as fh:
                src = fh.read()
            for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "window.alert", "window.confirm", "window.prompt"):
                self.assertNotIn(forbidden, src, f"{rel} 违规包含 {forbidden}")

        node_script = r"""
const assert = require("node:assert/strict");
const { pathToFileURL } = require("node:url");
const path = require("node:path");

class FakeNode {
  constructor(tag) {
    this.tagName = String(tag || "DIV").toUpperCase();
    this.children = [];
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.listeners = {};
    this.className = "";
    this.textContent = "";
    this.hidden = false;
    this.disabled = false;
    this.open = false;
    this.returnValue = "";
  }
  appendChild(ch) { this.children.push(ch); return ch; }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  setAttribute(k, v) { this.attributes[k] = String(v); if (k === "id") this.id = String(v); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
  removeEventListener(ev, fn) { this.listeners[ev] = (this.listeners[ev] || []).filter((f) => f !== fn); }
  dispatchEvent(ev) { for (const fn of [...(this.listeners[ev.type] || [])]) fn(ev); }
  showModal() { this.open = true; }
  close(val = "") { this.returnValue = val; this.open = false; this.dispatchEvent({ type: "close" }); }
  click() { this.dispatchEvent({ type: "click", stopPropagation() {}, preventDefault() {} }); }
}

const byId = {};
for (const id of ["global-modal", "global-modal-title", "global-modal-body", "global-modal-footer", "global-modal-close", "toast-root"]) {
  const n = new FakeNode(id === "global-modal" ? "dialog" : "div");
  n.id = id;
  byId[id] = n;
}

globalThis.Node = FakeNode;
globalThis.HTMLDialogElement = class HTMLDialogElement extends FakeNode {};
globalThis.window = {
  location: { href: "http://127.0.0.1:18080/", replace() {} },
  addEventListener() {},
  removeEventListener() {},
};
globalThis.document = {
  getElementById: (id) => byId[id] || null,
  createElement: (tag) => new FakeNode(tag),
  createElementNS: (_ns, tag) => new FakeNode(tag),
  createTextNode: (t) => { const n = new FakeNode("#text"); n.textContent = String(t); return n; },
  querySelector: () => null,
};

const apiCalls = [];
globalThis.fetch = async (url, opts = {}) => {
  const body = opts.body ? JSON.parse(opts.body) : null;
  apiCalls.push({ url, method: opts.method || "GET", body });
  if (url.includes("/vcs/distribution/preference")) {
    return {
      ok: true,
      status: 200,
      headers: new Map([["content-type", "application/json"]]),
      json: async () => ({
        ok: true,
        message: "已设置不再提示",
        vcs_sync: { enabled: true, provider: "svn", distribution: { pending_count: 0, pending_items: [] } },
      }),
    };
  }
  if (url.includes("/vcs/distribution/install")) {
    return {
      ok: true,
      status: 200,
      headers: new Map([["content-type", "application/json"]]),
      json: async () => ({
        ok: true,
        installed_count: body.items.length,
        failed_count: 0,
        restart_required: true,
        message: "安装就绪",
        results: body.items.map((x) => ({ ok: true, name: "Data.O.G v5.2.1", version: "5.2.1", rel_path: x.rel_path, message: "已安装就绪" })),
        vcs_sync: { enabled: true, provider: "svn", distribution: { pending_count: 0, pending_items: [] } },
      }),
    };
  }
  throw new Error("unexpected url: " + url);
};

function findButtons(root, acc = []) {
  if (!root) return acc;
  if (root.tagName === "BUTTON") acc.push(root);
  for (const ch of root.children || []) findButtons(ch, acc);
  return acc;
}

(async () => {
  const modUrl = pathToFileURL(path.resolve("static/js/ui/vcs_dist_prompt.js")).href;
  const mod = await import(modUrl);

  const sampleItem = {
    item_key: "update:5.2.1",
    kind: "update",
    action_kind: "update",
    target_id: "dataog",
    name: "Data.O.G v5.2.1",
    version: "5.2.1",
    current_version: "5.2.0",
    rel_path: "_dataog_dist/updates/DataOG-Update-v5.2.1.zip",
    sha256: "abc123",
    size_bytes: 2048,
    release_note: "修复 SVN 文件锁",
  };

  // 1. 自动弹窗 + 点击「现在不安装」 -> 本次会话静默，相同版本不再弹出
  const opened1 = mod.maybeAutoPromptVcsDistribution({
    enabled: true,
    provider: "svn",
    distribution: { pending_count: 1, pending_items: [sampleItem] },
  });
  assert.equal(opened1, true);
  assert.equal(byId["global-modal"].open, true);
  const btns1 = findButtons(byId["global-modal-footer"]);
  const btnTexts1 = btns1.map((b) => b.textContent);
  assert.ok(btnTexts1.includes("立即更新"), "缺少主操作「立即更新」: " + btnTexts1);
  assert.ok(btnTexts1.includes("现在不安装"), "缺少「现在不安装」: " + btnTexts1);
  assert.ok(btnTexts1.some((t) => t.includes("不再提示")), "缺少「不再提示」: " + btnTexts1);

  btns1.find((b) => b.textContent === "现在不安装").click();
  assert.equal(byId["global-modal"].open, false);
  const openedAgainSame = mod.maybeAutoPromptVcsDistribution({
    enabled: true,
    provider: "svn",
    distribution: { pending_count: 1, pending_items: [sampleItem] },
  });
  assert.equal(openedAgainSame, false, "点击「现在不安装」后本次会话内不应重复弹窗");

  // 2. 更高版本 5.2.2 到达 -> 立即弹出 + 点击「不再提示」调用 preference API
  const item522 = { ...sampleItem, item_key: "update:5.2.2", name: "Data.O.G v5.2.2", version: "5.2.2", sha256: "def456" };
  const opened2 = mod.maybeAutoPromptVcsDistribution({
    enabled: true,
    provider: "svn",
    distribution: { pending_count: 1, pending_items: [item522] },
  });
  assert.equal(opened2, true);
  const btns2 = findButtons(byId["global-modal-footer"]);
  btns2.find((b) => b.textContent.includes("不再提示")).click();
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(apiCalls.length, 1);
  assert.equal(apiCalls[0].body.action, "dismiss_batch");
  assert.equal(apiCalls[0].body.items[0].version, "5.2.2");

  // 3. 手动打开并点击「立即更新」 -> 调用 install API 并展示安装回执与重启按钮
  mod.clearDistributionSessionSnooze();
  const opened3 = mod.openVcsDistributionPromptModal({ items: [sampleItem], provider: "svn" });
  assert.equal(opened3, true);
  const btns3 = findButtons(byId["global-modal-footer"]);
  btns3.find((b) => b.textContent === "立即更新").click();
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(apiCalls.length, 2);
  assert.equal(apiCalls[1].body.items[0].rel_path, sampleItem.rel_path);
  const receiptBtns = findButtons(byId["global-modal-footer"]).map((b) => b.textContent);
  assert.ok(receiptBtns.includes("立即重启生效"), "安装完成后应展示「立即重启生效」: " + receiptBtns);
  assert.ok(receiptBtns.includes("稍后重启"), "安装完成后应展示「稍后重启」: " + receiptBtns);
  console.log("NODE_VCS_DIST_PROMPT_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        proc = subprocess.run(
            ["node", "-e", node_script],
            cwd=project_root,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"Node 前端验证失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("NODE_VCS_DIST_PROMPT_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
