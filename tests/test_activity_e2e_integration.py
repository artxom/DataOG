"""Data.O.G 全局运行时活动守护 × 版本自动同步 × 活动监视器 端到端全链路集成测试.

验证所有 3 个并行分支合并后的真实跨层联调（零 Mock 替换核心中枢）：
1. 真实 `PlatformContext` + 真实 FastAPI `create_app` + 真实 `ActivityHub` + 真实 `VcsSyncHub` + 真实本地 bare Git 仓库；
2. 真实 L1 显式租约 / L2 在途 HTTP / L4 真实工作子进程 / L6 前端心跳与打开应用窗口 -> `/api/platform/activity/{summary,snapshot}` & `vcs_guard` 实时呈现；
3. 真实 `VcsSyncHub` 定时自动同步在 L1 租约、L4 真实工作子进程、L6 前端心跳活跃期间严格硬阻断进入 `deferred_due_to_activity=True`（零错误、零工作区修改），空闲+冷却结束后自动唤醒补同步；
4. 真实 `POST /vcs/sync`、`/vcs/commit`、`/vcs/rollback`、`/workspaces/{id}/switch`、`/workspaces`、`/workspaces/import`、`/workspaces/merge/execute` 的 HTTP 409 `ACTIVE_TASKS_RUNNING` 拦截与 `force`/`force_when_busy` 放行，且空闲时手动同步绝不因自身 HTTP 请求或 `git` 子进程发生自我死锁；
5. `plugin_sdk_exporter` 导出包含 `activity_hub.pyi` / `frontend_api.d.ts` / `CONTRACT.md`，以及前端 `activityHub` 自回显去重、`http.js` 零自我阻断竞态与 `WorkspaceView` 409 确认重试。
"""

from __future__ import annotations

import datetime
import io
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app import create_app
from core.platform.context import PlatformContext
from core.platform.license_hub import (
    SCOPE_GLOBAL,
    ed25519_derive_pubkey,
    issue_activation_code_for_seed,
)
from core.platform.module_registry import ModuleSpec
from core.platform.plugin_sdk_exporter import export_plugin_sdk_zip_bytes
from tests.test_activity_monitor_ui import _run_node_script
from tests.test_modules_and_api import TestClient

REPO_ROOT = Path(__file__).resolve().parent.parent


def _activate_ctx(ctx: PlatformContext) -> None:
    seed = b"dataog-activity-e2e-seed-0000001"
    ctx.license_hub._bind_test_pubkey(ed25519_derive_pubkey(seed))
    code = issue_activation_code_for_seed(
        seed,
        scope=SCOPE_GLOBAL,
        duration_days=90,
        expiry_date=datetime.date.today() + datetime.timedelta(days=89),
    )
    ctx.license_hub.activate(code)


def _git_cmd(args: list[str], cwd: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=30,
    )


def _init_bare_git_repo(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    _git_cmd(["init", "--bare", "--initial-branch=main"], cwd=path)
    return path


def _add_std(ctx: PlatformContext, code: str, name: str) -> None:
    ctx.standard_catalog.upsert_item(
        {
            "std_code": code,
            "cn_name": name,
            "en_abbr": code.lower(),
            "type_dws": "VARCHAR(64)",
        }
    )


def _wait_until(pred, *, timeout: float = 8.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return bool(pred())


class ActivityVcsE2EIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dataog_act_e2e_")
        self.root = self._tmp.name
        self.bare_repo = _init_bare_git_repo(os.path.join(self.root, "team_bare.git"))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_ctx(self, tag: str, *, cooldown_sec: float = 0.25) -> PlatformContext:
        ctx = PlatformContext(private_root=os.path.join(self.root, f"home_{tag}"))
        _activate_ctx(ctx)
        ctx.activity_hub.idle_cooldown_sec = cooldown_sec
        return ctx

    def _bind_git(
        self,
        ctx: PlatformContext,
        *,
        sync_immediately: bool = True,
        auto_sync_enabled: bool = True,
        auto_pull_on_startup: bool = False,
    ) -> dict:
        return ctx.vcs_sync_hub.save_config(
            {
                "enabled": True,
                "provider": "git",
                "repo_url": self.bare_repo,
                "branch": "main",
                "auth_mode": "none",
                "author_name": "E2E Tester",
                "author_email": "e2e@dataog.local",
                "auto_sync_enabled": auto_sync_enabled,
                "auto_commit_interval_minutes": 15,
                "auto_pull_on_startup": auto_pull_on_startup,
                "include_metadata_cache": False,
            },
            sync_immediately=sync_immediately,
        )

    def test_01_real_layers_surface_in_summary_snapshot_and_vcs_guard(self) -> None:
        """L1 租约 / L2 在途 HTTP / L4 真实工作子进程 / L6 前端心跳全链路汇入 /activity/{summary,snapshot}."""
        ctx = self._make_ctx("layers", cooldown_sec=0.0)

        # 通过 ModuleSpec 挂载一个真实慢速业务端点用于验证 L2 在途 HTTP 追踪
        in_flight_entered = threading.Event()
        release_in_flight = threading.Event()
        e2e_router = APIRouter(prefix="/api/modules/e2e_probe", tags=["e2e_probe"])

        @e2e_router.post("/slow-op")
        def _slow_op():
            in_flight_entered.set()
            release_in_flight.wait(timeout=5.0)
            return JSONResponse({"ok": True})

        probe_spec = ModuleSpec(
            module_id="e2e_probe",
            title="E2E探针",
            router=e2e_router,
            order=99,
        )
        app = create_app(ctx=ctx, extra_modules=[probe_spec])

        cli = TestClient(app)
        child_proc = None
        slow_thread = None
        try:
            # 绑定真实 VCS 使 vcs_guard 为活跃配置状态
            _add_std(ctx, "STD_L0", "基线标准")
            self._bind_git(ctx, sync_immediately=True, auto_sync_enabled=False)

            # --- L1: 显式租约完整 REST 生命周期 ---
            r_acq = cli.post(
                "/api/platform/activity/leases",
                json={
                    "source": "data_migrator",
                    "title": "大表分区迁移",
                    "stage": "写入第 1 批",
                    "ttl_sec": 30.0,
                },
            )
            self.assertEqual(r_acq.status_code, 200, r_acq.text)
            lease_id = r_acq.json()["lease_id"]

            r_hb = cli.post(
                f"/api/platform/activity/leases/{lease_id}/heartbeat",
                json={"stage": "写入第 2 批", "percent": 55.0},
            )
            self.assertEqual(r_hb.status_code, 200, r_hb.text)
            self.assertEqual(r_hb.json()["lease"]["percent"], 55.0)

            r_sum = cli.get("/api/platform/activity/summary")
            self.assertEqual(r_sum.status_code, 200, r_sum.text)
            sum_body = r_sum.json()
            self.assertTrue(sum_body["busy"])
            self.assertGreaterEqual(sum_body["blocking_count"], 1)
            self.assertIsInstance(sum_body["vcs_guard"], dict)
            self.assertTrue(sum_body["vcs_guard"]["enabled"])
            lease_task = next((t for t in sum_body["active_tasks"] if t["id"] == lease_id), None)
            self.assertIsNotNone(lease_task)
            self.assertEqual(lease_task["source_label"], "数据迁移")
            self.assertEqual(lease_task["percent"], 55.0)

            r_rel = cli.delete(f"/api/platform/activity/leases/{lease_id}?status=completed")
            self.assertEqual(r_rel.status_code, 200, r_rel.text)
            self.assertTrue(r_rel.json()["released"])

            r_snap_after = cli.get("/api/platform/activity/snapshot?include_resources=false")
            self.assertEqual(r_snap_after.status_code, 200)
            recent_ids = [t["id"] for t in r_snap_after.json()["recent_tasks"]]
            self.assertIn(lease_id, recent_ids)

            # --- L2: 真实并发在途 HTTP POST 请求 ---
            slow_resp_holder: list = []

            def _run_slow():
                slow_resp_holder.append(
                    cli.post(
                        "/api/modules/e2e_probe/slow-op",
                        headers={"X-DataOG-App": "data_migrator"},
                    )
                )

            slow_thread = threading.Thread(target=_run_slow, daemon=True)
            slow_thread.start()
            self.assertTrue(in_flight_entered.wait(timeout=3.0), "慢速业务请求未进入处理函数")

            r_sum_l2 = cli.get("/api/platform/activity/summary")
            self.assertEqual(r_sum_l2.status_code, 200)
            l2_body = r_sum_l2.json()
            self.assertTrue(l2_body["busy"])
            http_items = [t for t in l2_body["active_tasks"] if t["layer"] == "http"]
            self.assertTrue(
                any("/slow-op" in str(it.get("detail") or it.get("title") or "") for it in http_items),
                f"未在 L2 活跃任务中捕获在途 HTTP 请求: {l2_body['active_tasks']}",
            )
            release_in_flight.set()
            slow_thread.join(timeout=3.0)
            self.assertEqual(len(slow_resp_holder), 1)
            self.assertEqual(slow_resp_holder[0].status_code, 200)

            # --- L4: 真实工作子进程采样 ---
            child_proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(20)"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.assertTrue(
                _wait_until(
                    lambda: any(
                        int(c.get("pid") or 0) == child_proc.pid and c.get("blocking")
                        for c in (
                            cli.get("/api/platform/activity/snapshot?include_resources=true&force=true")
                            .json()
                            .get("resources", {})
                            .get("children", [])
                        )
                    ),
                    timeout=4.0,
                    interval=0.1,
                ),
                "真实工作子进程未出现在 /activity/snapshot 的 resources.children 中",
            )
            snap_l4 = cli.get("/api/platform/activity/snapshot?include_resources=true&force=true").json()
            self.assertTrue(snap_l4["busy"])
            self.assertGreaterEqual(snap_l4["worker_child_count"], 1)
            self.assertTrue(
                any(t["id"] == f"proc:{child_proc.pid}" and t["layer"] == "process" for t in snap_l4["active_tasks"]),
                f"工作子进程未进入 active_tasks: {snap_l4['active_tasks']}",
            )
            child_proc.terminate()
            child_proc.wait(timeout=5)
            child_proc = None

            # 强制重采样确认子进程退出后恢复空闲
            snap_after_l4 = cli.get("/api/platform/activity/snapshot?include_resources=true&force=true").json()
            self.assertEqual(snap_after_l4["worker_child_count"], 0)

            # --- L6: 前端心跳（含 active_leases 与 focused/minimized open_apps） ---
            started_ms = int((time.time() - 3.0) * 1000)
            r_fe_busy = cli.post(
                "/api/platform/activity/heartbeat",
                json={
                    "client_id": "tab_e2e_1",
                    "active_leases": [
                        {
                            "id": "fe_job_7",
                            "source": "toolkit",
                            "title": "批量分区复制",
                            "stage": "进度 2/4",
                            "blocking": True,
                            "started_at": started_ms,
                        }
                    ],
                    "open_apps": [
                        {
                            "app_id": "explorer",
                            "title": "数据探查",
                            "summary": "SQL 工作台",
                            "focused": True,
                            "minimized": False,
                            "opened_at": started_ms,
                        },
                        {
                            "app_id": "settings",
                            "title": "系统配置",
                            "summary": "版本同步",
                            "focused": False,
                            "minimized": True,
                            "opened_at": started_ms,
                        },
                    ],
                    "ttl_sec": 15.0,
                },
            )
            self.assertEqual(r_fe_busy.status_code, 200, r_fe_busy.text)
            fe_sum = r_fe_busy.json()
            self.assertTrue(fe_sum["busy"])
            fe_item = next((t for t in fe_sum["active_tasks"] if t["layer"] == "frontend"), None)
            self.assertIsNotNone(fe_item)
            self.assertEqual(fe_item["metadata"]["local_id"], "fe_job_7")
            self.assertGreaterEqual(float(fe_item["elapsed_sec"]), 1.0)

            fe_snap = cli.get("/api/platform/activity/snapshot?include_resources=false").json()
            apps_by_id = {a["app_id"]: a for a in fe_snap["open_apps"]}
            self.assertEqual(apps_by_id["explorer"]["state"], "active")
            self.assertTrue(apps_by_id["explorer"]["focused"])
            self.assertEqual(apps_by_id["settings"]["state"], "minimized")
            self.assertTrue(apps_by_id["settings"]["minimized"])

            # 仅保留 open_apps、清空 active_leases 后必须立即空闲（打开窗口永不阻断自动同步）
            r_fe_idle = cli.post(
                "/api/platform/activity/heartbeat",
                json={
                    "client_id": "tab_e2e_1",
                    "active_leases": [],
                    "open_apps": [
                        {"app_id": "explorer", "title": "数据探查", "focused": True, "minimized": False}
                    ],
                    "ttl_sec": 15.0,
                },
            )
            self.assertEqual(r_fe_idle.status_code, 200)
            self.assertFalse(r_fe_idle.json()["busy"])
            self.assertEqual(r_fe_idle.json()["blocking_count"], 0)
            self.assertEqual(r_fe_idle.json()["open_app_count"], 1)
        finally:
            release_in_flight.set()
            if slow_thread is not None and slow_thread.is_alive():
                slow_thread.join(timeout=3.0)
            if child_proc is not None:
                try:
                    child_proc.kill()
                    child_proc.wait(timeout=3)
                except Exception:
                    pass
            ctx.close()

    def test_02_real_vcs_auto_sync_hard_blocked_by_l1_l4_l6_and_catches_up_after_cooldown(self) -> None:
        """真实 ActivityHub + 真实 VcsSyncHub：L1 租约 / L4 工作子进程 / L6 前端心跳硬阻断自动同步，空闲+冷却后自动补拉."""
        ctx_peer = self._make_ctx("peer_auto", cooldown_sec=0.0)
        ctx_client = self._make_ctx("client_auto", cooldown_sec=0.30)
        app_client = create_app(ctx=ctx_client)
        cli = TestClient(app_client)
        child_proc = None
        try:
            # 1. Peer 初始化仓库基线并让 Client 绑定同步
            _add_std(ctx_peer, "STD_BASE", "基线")
            self._bind_git(ctx_peer, sync_immediately=True, auto_sync_enabled=False)

            ctx_client.vcs_sync_hub._interval_seconds_override = 0.20
            ctx_client.vcs_sync_hub._poll_sleep_sec = 0.08
            self._bind_git(ctx_client, sync_immediately=True, auto_sync_enabled=True)
            self.assertIsNotNone(ctx_client.standard_catalog.get_item("STD_BASE"))

            # === 场景 A：L1 显式租约硬阻断自动同步 -> 冷却期仍阻断 -> 冷却结束后自动补拉 ===
            _add_std(ctx_peer, "STD_E2E_L1", "L1远端更新")
            ctx_peer.vcs_sync_hub.force_commit(message="peer l1 update", force=True)

            lease_id = ctx_client.activity_hub.acquire_lease(
                source="data_migrator",
                title="执行批量数据迁移",
                ttl_sec=30.0,
            )
            self.assertTrue(
                _wait_until(
                    lambda: bool(ctx_client.vcs_sync_hub.get_guard_summary().get("deferred_due_to_activity")),
                    timeout=3.0,
                ),
                "L1 活跃租约期间自动同步应进入 deferred_due_to_activity=True",
            )
            st_l1 = ctx_client.vcs_sync_hub.get_status(include_dirty_check=False)["state"]
            self.assertTrue(st_l1["deferred_due_to_activity"])
            self.assertEqual(st_l1["last_error"], "")
            self.assertIsNone(
                ctx_client.standard_catalog.get_item("STD_E2E_L1"),
                "任务运行期间严禁修改客户端工作区",
            )
            act_sum = cli.get("/api/platform/activity/summary").json()
            self.assertTrue(act_sum["vcs_guard"]["deferred_due_to_activity"])

            # 释放租约：进入 0.30s 冷却窗后应自动唤醒补同步并拉取 STD_E2E_L1
            ctx_client.activity_hub.release_lease(lease_id)
            self.assertTrue(
                ctx_client.activity_hub.get_blocking_summary(include_cooldown=True)["in_cooldown"],
                "刚释放租约时应处于静默冷却窗内",
            )
            self.assertTrue(
                _wait_until(
                    lambda: ctx_client.standard_catalog.get_item("STD_E2E_L1") is not None,
                    timeout=8.0,
                ),
                "L1 租约结束并度过冷却窗后，VcsSyncHub 未自动补同步远端更新",
            )
            self.assertTrue(
                _wait_until(
                    lambda: not ctx_client.vcs_sync_hub.get_guard_summary()["deferred_due_to_activity"],
                    timeout=3.0,
                )
            )

            # === 场景 B：L4 真实工作子进程硬阻断自动同步 -> 子进程退出后自动补拉 ===
            # 加速采样缓存 TTL 以便测试快速验证真实子进程退出检测
            ctx_client.activity_hub.resource_sampler._cache_ttl_sec = 0.15
            child_proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(20)"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.assertTrue(
                _wait_until(
                    lambda: ctx_client.activity_hub.has_blocking_activity(),
                    timeout=3.0,
                ),
                "ActivityHub 应实时感知 L4 工作子进程",
            )

            _add_std(ctx_peer, "STD_E2E_L4", "L4远端更新")
            ctx_peer.vcs_sync_hub.force_commit(message="peer l4 update", force=True)

            self.assertTrue(
                _wait_until(
                    lambda: bool(ctx_client.vcs_sync_hub.get_guard_summary().get("deferred_due_to_activity")),
                    timeout=3.0,
                ),
                "L4 工作子进程存活期间自动同步应进入延后态",
            )
            self.assertEqual(ctx_client.vcs_sync_hub.get_status(include_dirty_check=False)["state"]["last_error"], "")
            self.assertIsNone(ctx_client.standard_catalog.get_item("STD_E2E_L4"))

            # 结束子进程，验证 ActivityHub Watchdog + 冷却结束后自动唤醒 VcsSyncHub 补拉
            child_proc.terminate()
            child_proc.wait(timeout=5)
            child_proc = None

            self.assertTrue(
                _wait_until(
                    lambda: ctx_client.standard_catalog.get_item("STD_E2E_L4") is not None,
                    timeout=8.0,
                ),
                "L4 子进程退出并度过冷却窗后，VcsSyncHub 未自动补同步",
            )

            # === 场景 C：L6 前端心跳硬阻断自动同步 -> 心跳清空（仅留 open_apps）后自动补拉 ===
            r_hb_busy = cli.post(
                "/api/platform/activity/heartbeat",
                json={
                    "client_id": "tab_auto_c",
                    "active_leases": [
                        {
                            "id": "fe_wizard_1",
                            "source": "standard",
                            "title": "批量落标执行向导",
                            "blocking": True,
                        }
                    ],
                    "open_apps": [{"app_id": "standard", "title": "数据落标", "focused": True}],
                    "ttl_sec": 20.0,
                },
            )
            self.assertEqual(r_hb_busy.status_code, 200)

            _add_std(ctx_peer, "STD_E2E_L6", "L6远端更新")
            ctx_peer.vcs_sync_hub.force_commit(message="peer l6 update", force=True)

            self.assertTrue(
                _wait_until(
                    lambda: bool(ctx_client.vcs_sync_hub.get_guard_summary().get("deferred_due_to_activity")),
                    timeout=3.0,
                ),
                "L6 前端心跳租约活跃期间自动同步应进入延后态",
            )
            self.assertEqual(ctx_client.vcs_sync_hub.get_status(include_dirty_check=False)["state"]["last_error"], "")
            self.assertIsNone(ctx_client.standard_catalog.get_item("STD_E2E_L6"))

            # 前端任务完成（保留 open_apps 仅用于展示）
            r_hb_clear = cli.post(
                "/api/platform/activity/heartbeat",
                json={
                    "client_id": "tab_auto_c",
                    "active_leases": [],
                    "open_apps": [{"app_id": "standard", "title": "数据落标", "focused": True}],
                    "ttl_sec": 20.0,
                },
            )
            self.assertEqual(r_hb_clear.status_code, 200)

            self.assertTrue(
                _wait_until(
                    lambda: ctx_client.standard_catalog.get_item("STD_E2E_L6") is not None,
                    timeout=8.0,
                ),
                "L6 前端心跳归零（仅留 open_apps）并度过冷却窗后，VcsSyncHub 未自动补同步",
            )
        finally:
            if child_proc is not None:
                try:
                    child_proc.kill()
                    child_proc.wait(timeout=3)
                except Exception:
                    pass
            ctx_peer.close()
            ctx_client.close()

    def test_03_real_manual_vcs_and_workspace_409_force_and_no_self_deadlock(self) -> None:
        """真实 ActivityHub 下手动 VCS/工作区路由 409 拦截、force 放行，以及空闲时零自我死锁与 git PID 对称注册."""
        ctx = self._make_ctx("manual_e2e", cooldown_sec=2.0)
        app = create_app(ctx=ctx)
        cli = TestClient(app)
        try:
            _add_std(ctx, "STD_M1", "版本1")
            self._bind_git(ctx, sync_immediately=True, auto_sync_enabled=False)
            rev_v1 = ctx.vcs_sync_hub.get_status()["state"]["current_revision"]
            self.assertTrue(bool(rev_v1))

            # 1. 空闲态：追踪 git 子进程 PID 注册/反注册并验证零自我死锁
            reg_pids: list[int] = []
            unreg_pids: list[int] = []
            orig_reg = ctx.activity_hub.register_vcs_pid
            orig_unreg = ctx.activity_hub.unregister_pid

            def _spy_reg(pid: int) -> None:
                reg_pids.append(int(pid))
                orig_reg(pid)

            def _spy_unreg(pid: int) -> None:
                unreg_pids.append(int(pid))
                orig_unreg(pid)

            with (
                mock.patch.object(ctx.activity_hub, "register_vcs_pid", side_effect=_spy_reg),
                mock.patch.object(ctx.activity_hub, "unregister_pid", side_effect=_spy_unreg),
            ):
                _add_std(ctx, "STD_M2", "版本2")
                r_commit_idle = cli.post(
                    "/api/platform/vcs/commit",
                    json={"message": "idle commit v2", "force": True},
                )
                self.assertEqual(r_commit_idle.status_code, 200, r_commit_idle.text)

                r_sync_idle = cli.post("/api/platform/vcs/sync")
                self.assertEqual(r_sync_idle.status_code, 200, r_sync_idle.text)

            self.assertGreater(len(reg_pids), 0, "真实 git 同步应向 ActivityHub 注册子进程 PID")
            self.assertEqual(sorted(reg_pids), sorted(unreg_pids), "git 子进程 PID 必须成对反注册")
            self.assertEqual(len(ctx.activity_hub._vcs_pids), 0)

            # 空闲态：POST /workspaces/{id}/switch 亦不得因自身 HTTP POST 请求触发自我 409！
            ws1_id = ctx.workspace_hub.get_active_workspace_summary()["workspace_id"]
            ws2 = ctx.workspace_hub.create_workspace(name="第二工作区", switch_immediately=False)
            ws2_id = ws2["workspace_id"]
            r_sw_idle = cli.post(f"/api/platform/workspaces/{ws2_id}/switch")
            self.assertEqual(r_sw_idle.status_code, 200, f"空闲切换工作区不应自我阻断: {r_sw_idle.text}")
            r_sw_back = cli.post(f"/api/platform/workspaces/{ws1_id}/switch")
            self.assertEqual(r_sw_back.status_code, 200, r_sw_back.text)

            # 准备导入与合并测试载荷
            export_bytes, _ = ctx.workspace_hub.export_workspace_bytes(include_metadata_cache=False)
            merge_token = ctx.workspace_hub.inspect_merge_source(
                filename="teammate.dataog.db",
                raw_bytes=export_bytes,
            )["merge_token"]

            # 2. 激活真实 L1 活动租约 -> 全部破坏性手动路由返回 HTTP 409 ACTIVE_TASKS_RUNNING，force 放行
            r_acq = cli.post(
                "/api/platform/activity/leases",
                json={"source": "data_migrator", "title": "全量迁移作业", "ttl_sec": 60.0},
            )
            self.assertEqual(r_acq.status_code, 200)
            lease_id = r_acq.json()["lease_id"]

            # 2a. POST /vcs/sync
            for body in (None, {"force": False}):
                r = cli.post("/api/platform/vcs/sync", json=body) if body is not None else cli.post("/api/platform/vcs/sync")
                self.assertEqual(r.status_code, 409, r.text)
                j = r.json()
                self.assertEqual(j["code"], "ACTIVE_TASKS_RUNNING")
                self.assertGreaterEqual(j["blocking_count"], 1)
                self.assertTrue(any(t["id"] == lease_id for t in j["active_tasks"]))
                self.assertTrue(bool(j.get("detail")))
            self.assertEqual(ctx.vcs_sync_hub.get_status(include_dirty_check=False)["state"]["last_error"], "")

            r_sync_ok = cli.post("/api/platform/vcs/sync", json={"force": True})
            self.assertEqual(r_sync_ok.status_code, 200, r_sync_ok.text)

            # 2b. POST /vcs/commit (force=True 空提交语义保留，未传 force_when_busy -> 409)
            r_cm_409 = cli.post("/api/platform/vcs/commit", json={"message": "blocked", "force": True})
            self.assertEqual(r_cm_409.status_code, 409, r_cm_409.text)
            self.assertEqual(r_cm_409.json()["code"], "ACTIVE_TASKS_RUNNING")

            r_cm_ok = cli.post(
                "/api/platform/vcs/commit",
                json={"message": "forced commit", "force": True, "force_when_busy": True},
            )
            self.assertEqual(r_cm_ok.status_code, 200, r_cm_ok.text)

            # 2c. POST /vcs/rollback
            r_rb_409 = cli.post(
                "/api/platform/vcs/rollback",
                json={"revision": rev_v1, "push_as_new_commit": True},
            )
            self.assertEqual(r_rb_409.status_code, 409, r_rb_409.text)
            self.assertEqual(r_rb_409.json()["code"], "ACTIVE_TASKS_RUNNING")

            r_rb_ok = cli.post(
                "/api/platform/vcs/rollback",
                json={"revision": rev_v1, "push_as_new_commit": True, "force": True},
            )
            self.assertEqual(r_rb_ok.status_code, 200, r_rb_ok.text)

            # 2d. POST /workspaces/{id}/switch
            r_ws_409 = cli.post(f"/api/platform/workspaces/{ws2_id}/switch")
            self.assertEqual(r_ws_409.status_code, 409, r_ws_409.text)
            self.assertEqual(r_ws_409.json()["code"], "ACTIVE_TASKS_RUNNING")

            r_ws_ok = cli.post(f"/api/platform/workspaces/{ws2_id}/switch", json={"force": True})
            self.assertEqual(r_ws_ok.status_code, 200, r_ws_ok.text)

            # 2e. POST /workspaces (switch_immediately=True -> 409; force=True -> 200)
            r_wsc_409 = cli.post(
                "/api/platform/workspaces",
                json={"name": "新工作区A", "switch_immediately": True},
            )
            self.assertEqual(r_wsc_409.status_code, 409, r_wsc_409.text)
            self.assertEqual(r_wsc_409.json()["code"], "ACTIVE_TASKS_RUNNING")

            r_wsc_ok = cli.post(
                "/api/platform/workspaces",
                json={"name": "新工作区A", "switch_immediately": True, "force": True},
            )
            self.assertEqual(r_wsc_ok.status_code, 200, r_wsc_ok.text)

            # 2f. POST /workspaces/import (switch_immediately=true -> 409; force=true -> 200)
            r_imp_409 = cli.post(
                "/api/platform/workspaces/import",
                data={"name": "导入工作区", "switch_immediately": "true", "force": "false"},
                files={"file": ("teammate.dataog.db", export_bytes, "application/octet-stream")},
            )
            self.assertEqual(r_imp_409.status_code, 409, r_imp_409.text)
            self.assertEqual(r_imp_409.json()["code"], "ACTIVE_TASKS_RUNNING")

            r_imp_ok = cli.post(
                "/api/platform/workspaces/import",
                data={"name": "导入工作区", "switch_immediately": "true", "force": "true"},
                files={"file": ("teammate.dataog.db", export_bytes, "application/octet-stream")},
            )
            self.assertEqual(r_imp_ok.status_code, 200, r_imp_ok.text)

            # 2g. POST /workspaces/merge/execute (force=false -> 409; force=true -> 200)
            r_mrg_409 = cli.post(
                "/api/platform/workspaces/merge/execute",
                json={
                    "merge_token": merge_token,
                    "selected_modules": ["standard_dictionary"],
                    "strategy": "supplement",
                },
            )
            self.assertEqual(r_mrg_409.status_code, 409, r_mrg_409.text)
            self.assertEqual(r_mrg_409.json()["code"], "ACTIVE_TASKS_RUNNING")

            r_mrg_ok = cli.post(
                "/api/platform/workspaces/merge/execute",
                json={
                    "merge_token": merge_token,
                    "selected_modules": ["standard_dictionary"],
                    "strategy": "supplement",
                    "force": True,
                },
            )
            self.assertEqual(r_mrg_ok.status_code, 200, r_mrg_ok.text)

            # 3. 释放租约后立刻进入 2.0s 冷却窗：手动操作绝不被冷却窗误拦！
            cli.delete(f"/api/platform/activity/leases/{lease_id}")
            self.assertTrue(ctx.activity_hub.get_blocking_summary(include_cooldown=True)["in_cooldown"])
            self.assertEqual(cli.post("/api/platform/vcs/sync").status_code, 200)
            self.assertEqual(cli.post(f"/api/platform/workspaces/{ws1_id}/switch").status_code, 200)
        finally:
            ctx.close()

    def test_04_plugin_sdk_export_and_frontend_seam_invariants(self) -> None:
        """SDK 导出含 activity_hub.pyi + frontend_api.d.ts；前端去重、零自我阻断心跳竞态与 WorkspaceView 409 确认重试."""
        zip_bytes, _fname, _meta = export_plugin_sdk_zip_bytes(
            plugin_id="e2e_activity_plugin",
            name="活动守护测试插件",
            version="1.0.0",
            summary="Verify activity SDK export",
        )
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            names = zf.namelist()
            pyi_name = next((n for n in names if n.endswith("stubs/core/platform/activity_hub.pyi")), None)
            self.assertIsNotNone(pyi_name, f"SDK 导出缺少 activity_hub.pyi: {names}")
            pyi_text = zf.read(pyi_name).decode("utf-8")
            for token in ("class ActivityHub", "def acquire_lease", "def heartbeat", "def release_lease", "def track", "def category_scope"):
                self.assertIn(token, pyi_text)

            contract_name = next(n for n in names if n.endswith(".dataog_sdk/CONTRACT.md"))
            self.assertIn("ctx.activity_hub", zf.read(contract_name).decode("utf-8"))

            dts_name = next(n for n in names if n.endswith("frontend_api.d.ts"))
            dts_text = zf.read(dts_name).decode("utf-8")
            for sym in ("activityHub", "activityMonitor", "activityApi", "confirmProceedWithActiveTasks"):
                self.assertIn(sym, dts_text)

        # Node.js 实测前端 seam 修复：
        # 1) backend fe:<clientId>:<localId> 回显与本地租约 1:1 去重不翻倍；
        # 2) vcsApi.syncNow / workspaceApi.switchTo 不触发 _onHttpStart 心跳自我阻断竞态；
        # 3) WorkspaceView 切换工作区遇 409 弹出确认框并在确认后携带 force=true 重试。
        node_script = r"""
const env = setupEnv();
const { activityHub } = await imp("static/js/core/activity_hub.js");
const { vcsApi, workspaceApi } = await imp("static/js/core/platform_api.js");
const { store } = await imp("static/js/core/state.js");
const { WorkspaceView } = await imp("static/js/views/workspace_view.js");

const fetchLog = [];
let switchAttempts = [];
globalThis.fetch = async (url, opts = {}) => {
  const u = String(url);
  const bodyObj = opts.body ? JSON.parse(opts.body) : null;
  fetchLog.push({ url: u, method: opts.method || "GET", body: bodyObj });

  if (u === "/api/platform/activity/heartbeat") {
    const cid = bodyObj?.client_id || "default";
    const echoed = (bodyObj?.active_leases || []).map((fl) => ({
      id: `fe:${cid}:${fl.id}`,
      layer: "frontend",
      source: fl.source || "frontend",
      source_label: fl.source_label || "前端",
      title: fl.title || "前端任务",
      stage: fl.stage || "执行中",
      blocking: true,
      cancellable: false,
      elapsed_sec: 1.2,
      metadata: { client_id: cid, local_id: fl.id },
    }));
    const payload = {
      ok: true,
      busy: echoed.length > 0,
      blocking_count: echoed.length,
      active_count: echoed.length,
      in_cooldown: false,
      cooldown_remaining_sec: 0,
      active_tasks: echoed,
      items: echoed,
    };
    return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => payload };
  }

  if (u === "/api/platform/activity/summary") {
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      json: async () => ({ ok: true, busy: false, blocking_count: 0, active_count: 0, active_tasks: [] }),
    };
  }

  if (u === "/api/platform/workspaces/ws-2/switch") {
    switchAttempts.push(bodyObj);
    if (!bodyObj?.force) {
      const p409 = {
        ok: false,
        code: "ACTIVE_TASKS_RUNNING",
        detail: "有 1 个运行任务",
        blocking_count: 1,
        active_tasks: [{ id: "m1", source: "data_migrator", source_label: "数据迁移", title: "数据迁移中" }],
      };
      return { ok: false, status: 409, headers: { get: () => "application/json" }, json: async () => p409 };
    }
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      json: async () => ({
        ok: true,
        message: "已切换",
        active_workspace: { workspace_id: "ws-2", name: "第二工作区", is_active: true },
        workspaces: [
          { workspace_id: "ws-1", name: "默认工作区", is_active: false, is_default: true },
          { workspace_id: "ws-2", name: "第二工作区", is_active: true },
        ],
      }),
    };
  }

  return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => ({ ok: true }) };
};

activityHub.attach({ getActiveApp: () => "settings", getAppTitle: (id) => id });
activityHub.setAuthorized(true);
await new Promise((r) => setTimeout(r, 20));
fetchLog.length = 0;

// 1) 空闲时调用 vcsApi.syncNow() 绝不发送任何把 /vcs/sync 当成 blocking lease 的 heartbeat！
await vcsApi.syncNow();
await new Promise((r) => setTimeout(r, 20));
const badHb = fetchLog.find(
  (r) => r.url === "/api/platform/activity/heartbeat" && (r.body?.active_leases || []).length > 0
);
assertEq(Boolean(badHb), false, "vcsApi.syncNow must NOT emit blocking heartbeat lease that self-blocks");

// 2) 本地 lease + 后端 fe:<clientId>:<localId> 回显必须去重为 1 条且保留 localCancel
let localCancelCalled = false;
const lid = activityHub.beginLease({
  source: "toolkit",
  title: "日期复制任务",
  stage: "1/3",
  cancellable: true,
  onCancel: () => { localCancelCalled = true; },
});
await new Promise((r) => setTimeout(r, 20));
const merged = activityHub.getMergedActiveItems();
assertEq(merged.length, 1, `expected deduplicated 1 item, got ${merged.length}: ${JSON.stringify(merged)}`);
assertEq(merged[0].id, lid, "merged item keeps local lease id");
assertEq(merged[0].cancellable, true, "merged item preserves local cancellable flag");
await activityHub.cancelItem(merged[0]);
assertEq(localCancelCalled, true, "cancelItem invokes localCancel on deduplicated lease");
assertEq(activityHub.getMergedActiveItems().length, 0, "stale echo suppressed immediately after endLease");

// 3) WorkspaceView 切换工作区遇 409 弹出确认框并在确认后携带 force=true 重试
store.updateWorkspaces(
  { workspace_id: "ws-1", name: "默认工作区", is_active: true, is_default: true },
  [
    { workspace_id: "ws-1", name: "默认工作区", is_active: true, is_default: true },
    { workspace_id: "ws-2", name: "第二工作区", is_active: false },
  ]
);
const wv = new WorkspaceView();
wv.render();
const switchBtn = findNode(wv.root, (n) => n.tagName === "BUTTON" && collectAllText(n).trim() === "切换");
assert(Boolean(switchBtn), "WorkspaceView renders 切换 button");
switchBtn.click();
await new Promise((r) => setTimeout(r, 25));
const modalFooter = env.byId.get("global-modal-footer");
const forceBtn = findNode(modalFooter, (n) => n.tagName === "BUTTON" && collectAllText(n).includes("仍要切换"));
assert(Boolean(forceBtn), "WorkspaceView 409 opens confirmProceedWithActiveTasks modal");
forceBtn.click();
await new Promise((r) => setTimeout(r, 25));
assertEq(switchAttempts.length, 2, "WorkspaceView retried switchTo with force=true");
assertEq(switchAttempts[0], null, "first switch attempt omitted force");
assertEq(switchAttempts[1]?.force, true, "second switch attempt sent force=true");

activityHub.destroy();
console.log("E2E_FRONTEND_SEAMS_OK");
"""
        _run_node_script(node_script, "E2E_FRONTEND_SEAMS_OK")


if __name__ == "__main__":
    unittest.main()
