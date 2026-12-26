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
            ctx_peer.vcs_sync_hub.force_commit(
                message="peer l4 update", force=True, force_when_busy=True
            )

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

    def test_05_verifier_regressions_fast_get_cache_heartbeat_coalesce_and_ui_mapping(self) -> None:
        """回归验证 verifier 6 项发现：常规 GET 不误标流式/冷却、L4 零盲区与历史隔离、Win32 WinDLL 隔离、心跳合并、模块应用映射与折线点防裁切."""
        import ctypes
        from core.platform.resource_sampler import _WindowsBackend

        # 1) 常规快速 GET（5s 冷却期开启）绝不触发 mark_http_streaming 或进入 in_cooldown=True
        ctx = self._make_ctx("fast_get_reg", cooldown_sec=5.0)
        app = create_app(ctx=ctx)
        cli = TestClient(app)
        child_proc = None
        try:
            r_conn = cli.get("/api/platform/connections")
            self.assertEqual(r_conn.status_code, 200, r_conn.text)
            r_sum = cli.get("/api/platform/activity/summary")
            self.assertEqual(r_sum.status_code, 200)
            s_body = r_sum.json()
            self.assertFalse(s_body["busy"], f"常规快速 GET 不应触发 busy: {s_body}")
            self.assertFalse(s_body["in_cooldown"], f"常规快速 GET 不应触发 5s 冷却期: {s_body}")
            self.assertEqual(s_body["blocking_count"], 0)
            self.assertEqual(len(ctx.activity_hub._http_requests), 0)

            # 2) L4 分类输入变化即时失效 1.5s 缓存 + get_blocking_summary 实时探查零盲区且不污染历史曲线
            ctx.activity_hub.resource_sampler._cache_ttl_sec = 5.0
            s_init = ctx.activity_hub.get_snapshot(include_resources=True, force_sample=True)
            hist_len_before = len(s_init["resources"]["history"])

            child_proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(15)"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.assertTrue(
                _wait_until(
                    lambda: ctx.activity_hub.has_blocking_activity(include_cooldown=False),
                    timeout=3.0,
                    interval=0.05,
                ),
                "即使在 5s 采样缓存窗内，has_blocking_activity 也应即时发现新工作子进程",
            )
            # 确认守卫高频查询未把历史折线图刷爆
            self.assertEqual(
                len(ctx.activity_hub.resource_sampler.get_history()),
                hist_len_before,
                "get_blocking_summary 探查不应向资源趋势历史追加噪声点",
            )

            # 将子进程登记为 vcs_pid 后，即使 force=False（5s 缓存期内）分类输入变化也应即时失效缓存
            snap_vcs = ctx.activity_hub.resource_sampler.sample(
                force=False,
                vcs_pids={child_proc.pid},
                vcs_active=True,
                record_history=False,
            )
            ch_entry = next((c for c in snap_vcs["children"] if int(c["pid"]) == child_proc.pid), None)
            self.assertIsNotNone(ch_entry)
            self.assertEqual(ch_entry["role"], "vcs")
            self.assertFalse(ch_entry["blocking"])

            child_proc.terminate()
            child_proc.wait(timeout=5)
            child_proc = None
            self.assertFalse(
                ctx.activity_hub.has_blocking_activity(include_cooldown=False),
                "工作子进程退出后 has_blocking_activity 应立即恢复空闲，无 1.5s 假 409 残留",
            )
        finally:
            if child_proc is not None:
                try:
                    child_proc.kill()
                    child_proc.wait(timeout=3)
                except Exception:
                    pass
            ctx.close()

        # 3) Windows ctypes 隔离与 32-bit pcPriClassBase 结构体校验
        pe_fields = dict(_WindowsBackend._PROCESSENTRY32W._fields_)
        self.assertIs(pe_fields["pcPriClassBase"], ctypes.c_int32)
        rs_src = (REPO_ROOT / "core" / "platform" / "resource_sampler.py").read_text("utf-8")
        self.assertNotIn("ctypes.windll", rs_src, "严禁修改全局 ctypes.windll.kernel32/psapi")
        self.assertIn('ctypes.WinDLL("kernel32", use_last_error=True)', rs_src)

        # 4) 前端 Node.js 验证：心跳合并防丢 endLease、模块 ID→桌面应用 ID 映射、折线末点防裁切
        node_script = r"""
const env = setupEnv();
const { activityHub } = await imp("static/js/core/activity_hub.js");
const { ActivityMonitorController, resolveDesktopAppId } = await imp("static/js/ui/activity_monitor.js");
const { registerDesktopApp } = await imp("static/js/core/app_registry.js");

registerDesktopApp({
  id: "standard",
  title: "数据落标",
  order: 20,
  loader: async () => ({ mount() {}, destroy() {}, getHeaderParts() { return {}; } }),
});

assertEq(resolveDesktopAppId("standard_migrator"), "standard", "standard_migrator maps to standard");
assertEq(resolveDesktopAppId("data_explorer"), "explorer", "data_explorer maps to explorer");
assertEq(resolveDesktopAppId("cross_comparator"), "comparator", "cross_comparator maps to comparator");
assertEq(resolveDesktopAppId("ddl_translator"), "polyglot", "ddl_translator maps to polyglot");

// 4a. 心跳合并测试：第 1 次含租约的心跳在途期间调用 endLease，必须立即归零计数并在第 1 次完成后自动补发空租约心跳
const hbBodies = [];
let releaseFirstHb = null;
let hbCount = 0;

globalThis.fetch = async (url, opts = {}) => {
  const u = String(url);
  const bodyObj = opts.body ? JSON.parse(opts.body) : null;
  if (u === "/api/platform/activity/heartbeat") {
    hbCount += 1;
    hbBodies.push(bodyObj);
    if (hbCount === 2) {
      // 模拟含租约的心跳网络在途阻塞
      await new Promise((resolve) => { releaseFirstHb = resolve; });
    }
    const cid = bodyObj?.client_id || "default";
    const echoed = (bodyObj?.active_leases || []).map((fl) => ({
      id: `fe:${cid}:${fl.id}`,
      layer: "frontend",
      source: fl.source || "frontend",
      title: fl.title || "任务",
      blocking: true,
      metadata: { client_id: cid, local_id: fl.id },
    }));
    const payload = {
      ok: true,
      busy: echoed.length > 0,
      blocking_count: echoed.length,
      active_count: echoed.length,
      in_cooldown: false,
      active_tasks: echoed,
      items: echoed,
    };
    return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => payload };
  }
  if (u.startsWith("/api/platform/activity/snapshot")) {
    const snap = {
      ok: true,
      busy: true,
      blocking_count: 1,
      active_count: 1,
      in_cooldown: false,
      active_tasks: [
        {
          id: "mig_std_1",
          layer: "task",
          source: "standard_migrator",
          source_label: "数据落标",
          title: "执行落标 DDL",
          stage: "执行中",
          blocking: true,
          cancellable: false,
          elapsed_sec: 5.0,
        },
      ],
      recent_tasks: [],
      db_pool: { active_sessions: 1, active_pooled_connections: 2 },
      resources: {
        platform: "darwin",
        cpu_count: 8,
        process: { pid: 100, cpu_percent: 10, rss_bytes: 64 * 1024 * 1024, os_threads: 8, python_threads: 4 },
        aggregate: { cpu_percent: 10, rss_bytes: 64 * 1024 * 1024, worker_child_count: 0, total_child_count: 0 },
        children: [],
        host: { cpu_percent: 20, memory_total_bytes: 16 * 1024 * 1024 * 1024, memory_used_bytes: 8 * 1024 * 1024 * 1024, memory_percent: 50 },
        history: [
          { ts: 1, app_cpu: 5, app_rss_mb: 60, host_cpu: 18 },
          { ts: 2, app_cpu: 10, app_rss_mb: 64, host_cpu: 20 },
        ],
      },
    };
    return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => snap };
  }
  return {
    ok: true,
    status: 200,
    headers: { get: () => "application/json" },
    json: async () => ({ ok: true, busy: false, blocking_count: 0, active_count: 0, active_tasks: [] }),
  };
};

activityHub.attach({ getActiveApp: () => "standard", getAppTitle: (id) => id });
activityHub.setAuthorized(true);
await new Promise((r) => setTimeout(r, 15));

const lid = activityHub.beginLease({ source: "toolkit", title: "在途心跳测试" });
await new Promise((r) => setTimeout(r, 15));
assert(typeof releaseFirstHb === "function", "lease heartbeat is in flight");

// 在途期间结束租约 -> _heartbeatPending=true；同时本地状态不得出现残留计数
activityHub.endLease(lid);
assertEq(activityHub.getSummaryState().blockingCount, 0, "local blockingCount immediately 0 after endLease");

// 放行第 1 次在途心跳 -> 其回显的旧租约被去重屏蔽，并立即触发补发空租约心跳
releaseFirstHb();
await new Promise((r) => setTimeout(r, 25));
assert(hbBodies.length >= 3, `expected coalesced follow-up heartbeat, got ${hbBodies.length}`);
assertEq(hbBodies[hbBodies.length - 1].active_leases.length, 0, "follow-up heartbeat cleared active_leases on backend");
assertEq(activityHub.getSummaryState().blockingCount, 0, "blockingCount stays 0 after stale echo and follow-up");

// 4b. ActivityMonitor: standard_migrator 任务展示「定位」按钮点击映射至 standard + 已打开应用计数 + 折线末点 cx<=236
const openedApps = [];
activityHub.syncOpenApps([
  { app_id: "standard", title: "数据落标", summary: "贯标", focused: true, minimized: false, opened_at: Date.now() },
]);
const monitor = new ActivityMonitorController({
  onOpenApp: (id) => openedApps.push(id),
});
monitor.open("tasks");
await new Promise((r) => setTimeout(r, 25));

const locateBtn = findNode(monitor._panelEl, (n) => n.tagName === "BUTTON" && collectAllText(n).trim() === "定位");
assert(Boolean(locateBtn), "standard_migrator task shows 定位 button via resolveDesktopAppId");
locateBtn.click();
assertEq(openedApps[0], "standard", "clicking 定位 opens desktop app id 'standard'");

monitor.open("apps");
assert(collectAllText(monitor._panelEl).includes("1 运行中"), "Open Apps tab shows '1 运行中' badge for standard_migrator task");

monitor.setActiveTab("resources");
const circles = monitor._bodyEl.querySelectorAll("circle");
assert(circles.length >= 2, "sparklines render terminal circles");
for (const c of circles) {
  const cx = Number(c.getAttribute("cx"));
  const r = Number(c.getAttribute("r"));
  assert(cx + r <= 240 && cx - r >= 0, `sparkline dot must not clip viewBox [0,240]: cx=${cx}, r=${r}`);
}

monitor.destroy();
activityHub.destroy();
console.log("VERIFIER_REGRESSIONS_OK");
"""
        _run_node_script(node_script, "VERIFIER_REGRESSIONS_OK")


if __name__ == "__main__":
    unittest.main()
