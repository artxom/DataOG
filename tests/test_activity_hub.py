"""Data.O.G 全局 6 层运行态活动守护 (ActivityHub)、零依赖系统资源采样器与 REST API 回归测试."""

from __future__ import annotations

import asyncio
import datetime
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from app import create_app
from core.platform.activity_hub import ActivityHub, infer_source_from_path, is_excluded_http_path
from core.platform.context import PlatformContext, get_platform_context
from core.platform.http_utils import run_tracked_task
from core.platform.import_progress import ImportProgressHub
from core.platform.license_hub import (
    SCOPE_GLOBAL,
    ed25519_derive_pubkey,
    issue_activation_code_for_seed,
)
from core.platform.module_registry import ModuleSpec
from core.platform.resource_sampler import (
    SystemResourceSampler,
    classify_child_process,
    register_global_benign_pid,
    unregister_global_benign_pid,
)
from tests.test_modules_and_api import TestClient


def _activate_test_ctx(ctx: PlatformContext) -> None:
    seed = b"dataog-activity-hub-test-seed-01"
    ctx.license_hub._bind_test_pubkey(ed25519_derive_pubkey(seed))
    code = issue_activation_code_for_seed(
        seed,
        scope=SCOPE_GLOBAL,
        duration_days=90,
        expiry_date=datetime.date.today() + datetime.timedelta(days=89),
    )
    ctx.license_hub.activate(code)


class TestResourceSampler(unittest.TestCase):
    def test_live_probe_schema_cache_and_history(self) -> None:
        sampler = SystemResourceSampler(cache_ttl_sec=1.5, history_size=10)
        s1 = sampler.sample(force=True)

        self.assertEqual(s1["platform"], sys.platform)
        self.assertGreaterEqual(s1["cpu_count"], 1)
        proc = s1["process"]
        self.assertEqual(proc["pid"], os.getpid())
        self.assertGreater(proc["rss_bytes"], 0)
        self.assertGreaterEqual(proc["footprint_bytes"], 0)
        self.assertGreaterEqual(proc["os_threads"], proc["python_threads"])
        self.assertGreaterEqual(proc["python_threads"], 1)
        self.assertIn("cpu_percent", proc)
        self.assertIn("cpu_raw_percent", proc)
        self.assertIn("disk_read_bytes", proc)
        self.assertIn("disk_write_bytes", proc)

        host = s1["host"]
        self.assertGreater(host["memory_total_bytes"], 0)
        self.assertGreaterEqual(host["memory_percent"], 0.0)
        self.assertLessEqual(host["memory_percent"], 100.0)

        self.assertEqual(len(s1["history"]), 1)
        # 缓存命中不重复追加历史点
        s_cached = sampler.sample(force=False)
        self.assertEqual(len(s_cached["history"]), 1)

        # force=True 触发重新采样并计算 CPU 差值
        time.sleep(0.04)
        s2 = sampler.sample(force=True)
        self.assertEqual(len(s2["history"]), 2)
        self.assertGreaterEqual(s2["process"]["cpu_percent"], 0.0)
        self.assertLessEqual(s2["process"]["cpu_percent"], 100.0)

    def test_child_process_detection_and_role_overrides(self) -> None:
        sampler = SystemResourceSampler(cache_ttl_sec=0.0)
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            # 等待子进程完成启动
            found = None
            for _ in range(20):
                snap = sampler.sample(force=True)
                found = next((c for c in snap["children"] if c["pid"] == child.pid), None)
                if found is not None:
                    break
                time.sleep(0.05)

            self.assertIsNotNone(found, "应通过原生 OS 内核接口发现子进程")
            assert found is not None
            self.assertEqual(found["ppid"], os.getpid())
            self.assertEqual(found["role"], "worker")
            self.assertTrue(found["blocking"])
            self.assertGreaterEqual(snap["aggregate"]["worker_child_count"], 1)

            # 登记为良性浏览器进程后变为非阻断
            snap_benign = sampler.sample(force=True, benign_pids={child.pid})
            c_benign = next(c for c in snap_benign["children"] if c["pid"] == child.pid)
            self.assertEqual(c_benign["role"], "browser")
            self.assertFalse(c_benign["blocking"])

            # 通过全局注册表登记同样生效
            register_global_benign_pid(child.pid)
            try:
                snap_glob = sampler.sample(force=True)
                c_glob = next(c for c in snap_glob["children"] if c["pid"] == child.pid)
                self.assertEqual(c_glob["role"], "browser")
                self.assertFalse(c_glob["blocking"])
            finally:
                unregister_global_benign_pid(child.pid)

            # 登记为 VCS 子进程后变为 vcs 非阻断
            snap_vcs = sampler.sample(force=True, vcs_pids={child.pid})
            c_vcs = next(c for c in snap_vcs["children"] if c["pid"] == child.pid)
            self.assertEqual(c_vcs["role"], "vcs")
            self.assertFalse(c_vcs["blocking"])
        finally:
            child.terminate()
            child.wait(timeout=5)

        snap_after = sampler.sample(force=True)
        self.assertIsNone(next((c for c in snap_after["children"] if c["pid"] == child.pid), None))

    def test_classify_child_process_matrix(self) -> None:
        self.assertEqual(classify_child_process(101, "Google Chrome Helper"), ("browser", False))
        self.assertEqual(classify_child_process(102, "msedge.exe"), ("browser", False))
        self.assertEqual(classify_child_process(103, "firefox"), ("browser", False))
        self.assertEqual(classify_child_process(104, "explorer.exe"), ("system", False))
        self.assertEqual(classify_child_process(105, "conhost.exe"), ("system", False))
        self.assertEqual(classify_child_process(106, "crashpad_handler"), ("system", False))
        self.assertEqual(classify_child_process(107, "data-migrator-worker"), ("worker", True))
        self.assertEqual(classify_child_process(108, "cargo"), ("worker", True))
        self.assertEqual(classify_child_process(109, "git", vcs_active=True), ("vcs", False))
        self.assertEqual(classify_child_process(110, "git", vcs_active=False), ("worker", True))
        self.assertEqual(classify_child_process(111, "unknown_helper", inherited_role="browser"), ("browser", False))
        self.assertEqual(classify_child_process(112, "ssh", inherited_role="vcs"), ("vcs", False))


class TestActivityHubSixLayers(unittest.TestCase):
    def test_l1_tasks_leases_ttl_cancel_and_providers(self) -> None:
        tp = ImportProgressHub()
        hub = ActivityHub(task_progress=tp, idle_cooldown_sec=0.0)
        try:
            self.assertFalse(hub.has_blocking_activity())

            # 1a. ImportProgressHub 活跃任务
            tp.start("tsk_alpha_01", "批量执行落标", detail="处理中...", source="standard_migrator")
            self.assertTrue(hub.has_blocking_activity())
            summ = hub.get_summary()
            self.assertEqual(summ["blocking_count"], 1)
            self.assertEqual(summ["active_tasks"][0]["source_label"], "数据落标")

            # 取消任务
            cres = hub.cancel_activity("tsk_alpha_01")
            self.assertTrue(cres["cancelled"])
            self.assertTrue(tp.is_cancelled("tsk_alpha_01"))
            self.assertFalse(hub.has_blocking_activity())

            # 1b. 显式 Lease + 心跳续期 + 自定义取消回调
            cancelled_flag = threading.Event()
            lid = hub.acquire_lease(
                source="data_migrator",
                title="高并发数据迁移",
                stage="分片写入",
                ttl_sec=30.0,
                cancel_fn=cancelled_flag.set,
            )
            self.assertTrue(hub.has_blocking_activity())
            renewed = hub.heartbeat(lid, stage="核对中", percent=66.5)
            self.assertIsNotNone(renewed)
            assert renewed is not None
            self.assertEqual(renewed["stage"], "核对中")
            self.assertEqual(renewed["percent"], 66.5)

            cres2 = hub.cancel_activity(lid)
            self.assertTrue(cres2["cancelled"])
            self.assertTrue(cancelled_flag.is_set())
            self.assertFalse(hub.has_blocking_activity())

            # 1c. TTL 自动过期
            lid_exp = hub.acquire_lease(source="toolkit", title="短租约任务", ttl_sec=1.0)
            self.assertTrue(hub.has_blocking_activity())
            with hub._lock:
                hub._leases[lid_exp]["expires_mono"] = time.monotonic() - 0.1
            self.assertFalse(hub.has_blocking_activity())
            snap = hub.get_snapshot(include_resources=False)
            recent_ids = [r["id"] for r in snap["recent_tasks"]]
            self.assertIn(lid_exp, recent_ids)

            # 1d. Provider 注册与取消
            prov_active = True
            def _prov_list():
                if not prov_active:
                    return []
                return [
                    {
                        "id": "prov_job_1",
                        "source": "ai_assistant",
                        "title": "AI 深度分析",
                        "stage": "推理中",
                        "blocking": True,
                        "cancellable": True,
                    }
                ]

            def _prov_cancel(aid: str) -> bool:
                nonlocal prov_active
                if aid == "prov_job_1":
                    prov_active = False
                    return True
                return False

            hub.register_provider("demo_prov", _prov_list, cancel_fn=_prov_cancel)
            self.assertTrue(hub.has_blocking_activity())
            self.assertTrue(hub.cancel_activity("prov_job_1")["cancelled"])
            self.assertFalse(hub.has_blocking_activity())
        finally:
            hub.close()

    def test_l2_http_in_flight_streaming_and_self_exclusion(self) -> None:
        hub = ActivityHub(idle_cooldown_sec=0.0, http_slow_threshold_sec=0.2)
        try:
            # 轮询和静态路径必须被排除
            for p in (
                "/api/platform/activity/summary",
                "/api/platform/tasks/t123",
                "/api/platform/import-progress/p1",
                "/api/platform/vcs/status",
                "/api/platform/diagnostics/ping",
                "/api/platform/auth/status",
                "/api/platform/logs",
                "/api/platform/bootstrap",
                "/api/health",
                "/static/js/main.js",
            ):
                self.assertTrue(is_excluded_http_path(p), f"应排除路径 {p}")
                rid, tok = hub.begin_http_request(method="POST", path=p)
                self.assertIsNone(rid)
                self.assertIsNone(tok)

            self.assertEqual(infer_source_from_path("/api/modules/data_migrator/preflight"), "data_migrator")
            self.assertEqual(infer_source_from_path("/api/platform/query/execute", "explorer"), "explorer")

            # POST 写请求立即阻断，且在自身请求上下文内 exclude_current_request=True 不自我阻断
            rid_post, tok_post = hub.begin_http_request(
                method="POST",
                path="/api/modules/data_migrator/preflight",
            )
            self.assertIsNotNone(rid_post)
            self.assertFalse(hub.has_blocking_activity(exclude_current_request=True))
            self.assertTrue(hub.has_blocking_activity(exclude_current_request=False))
            hub.end_http_request(rid_post, tok_post)
            self.assertFalse(hub.has_blocking_activity(exclude_current_request=False))

            # 快速 GET 不阻断，升级为流式 SSE 后立即阻断
            rid_get, tok_get = hub.begin_http_request(
                method="GET",
                path="/api/modules/data_migrator/jobs/j1/events",
            )
            self.assertFalse(hub.has_blocking_activity(exclude_current_request=False))
            hub.mark_http_streaming(rid_get)
            blk = hub.get_blocking_summary(exclude_current_request=False)
            self.assertTrue(blk["busy"])
            self.assertEqual(blk["items"][0]["layer"], "stream")
            hub.end_http_request(rid_get, tok_get)
            self.assertFalse(hub.has_blocking_activity(exclude_current_request=False))

            # 慢速 GET 超过阈值后自动升级为阻断
            rid_slow, tok_slow = hub.begin_http_request(
                method="GET",
                path="/api/modules/toolkit/tools/ddl-sync/snapshots",
            )
            with hub._lock:
                hub._http_requests[rid_slow]["started_mono"] = time.monotonic() - 1.0
            self.assertTrue(hub.has_blocking_activity(exclude_current_request=False))
            hub.end_http_request(rid_slow, tok_slow)
        finally:
            hub.close()

    def test_l3_io_scope_and_vcs_category_no_self_deadlock(self) -> None:
        hub = ActivityHub(idle_cooldown_sec=0.2)
        try:
            with hub.io_scope("db", source="toolkit", detail="dws_prod"):
                self.assertTrue(hub.has_blocking_activity(exclude_categories={"vcs_sync"}))
                snap = hub.get_snapshot(include_resources=False)
                self.assertEqual(snap["active_db_sessions"], 1)
                self.assertEqual(snap["db_pool"]["active_sessions"], 1)

            # 等冷却结束
            time.sleep(0.25)
            self.assertFalse(hub.has_blocking_activity(exclude_categories={"vcs_sync"}, include_cooldown=True))

            # VCS 自身的 DB 操作在 category_scope("vcs_sync") 内绝不自我阻断，也不会触发冷却
            with hub.category_scope("vcs_sync", source="vcs_sync"):
                with hub.io_scope("db", detail="workspace_sqlite"):
                    self.assertFalse(hub.has_blocking_activity(exclude_categories={"vcs_sync"}))
                    self.assertTrue(hub.has_blocking_activity(exclude_categories=None))
            self.assertFalse(hub.has_blocking_activity(exclude_categories={"vcs_sync"}, include_cooldown=True))
        finally:
            hub.close()

    def test_l5_rogue_plugin_thread_attribution_without_false_positives(self) -> None:
        hub = ActivityHub(idle_cooldown_sec=0.0, thread_scan_ttl_sec=0.05)
        benign_stop = threading.Event()
        benign_started = threading.Event()
        rogue_stop = threading.Event()
        rogue_started = threading.Event()

        def _benign_waiter() -> None:
            benign_started.set()
            benign_stop.wait(5.0)

        # 构造模拟外置插件命名空间 `dataog_plugins.rogue_etl.worker` 的后台线程
        ns: dict = {"__name__": "dataog_plugins.rogue_etl.worker"}
        exec(
            "def _rogue_worker(started_ev, stop_ev):\n"
            "    started_ev.set()\n"
            "    stop_ev.wait(5.0)\n",
            ns,
        )
        rogue_fn = ns["_rogue_worker"]

        t_benign = threading.Thread(target=_benign_waiter, name="test-benign-waiter", daemon=True)
        t_rogue = threading.Thread(
            target=rogue_fn,
            args=(rogue_started, rogue_stop),
            name="rogue-etl-thread",
            daemon=True,
        )
        try:
            t_benign.start()
            benign_started.wait(2.0)
            # 良性非插件线程必须零误报
            self.assertFalse(hub.has_blocking_activity())

            t_rogue.start()
            rogue_started.wait(2.0)
            time.sleep(0.06)
            blk = hub.get_blocking_summary()
            self.assertTrue(blk["busy"])
            rogue_items = [it for it in blk["items"] if it["layer"] == "thread" and it["source"] == "rogue_etl"]
            self.assertEqual(len(rogue_items), 1)
        finally:
            rogue_stop.set()
            benign_stop.set()
            t_rogue.join(timeout=2.0)
            t_benign.join(timeout=2.0)
            hub.close()

        time.sleep(0.06)
        self.assertFalse(hub.has_blocking_activity())

    def test_l6_frontend_heartbeat_and_open_apps_informational(self) -> None:
        hub = ActivityHub(idle_cooldown_sec=0.0)
        try:
            # 仅上报已打开窗口（无活跃租约）绝不阻断自动同步
            hub.ingest_frontend_heartbeat(
                client_id="tab-1",
                active_leases=[],
                open_apps=[
                    {"app_id": "explorer", "title": "数据探查", "state": "active", "summary": "SQL 终端"},
                    {"app_id": "comparator", "title": "多维比对", "state": "minimized"},
                ],
                ttl_sec=15.0,
            )
            self.assertFalse(hub.has_blocking_activity())
            snap = hub.get_snapshot(include_resources=False)
            self.assertEqual(snap["open_app_count"], 2)
            self.assertEqual({a["app_id"] for a in snap["open_apps"]}, {"explorer", "comparator"})

            # 上报前端活跃租约后进入阻断态
            hub.ingest_frontend_heartbeat(
                client_id="tab-1",
                active_leases=[
                    {
                        "id": "wiz-run-1",
                        "source": "data_migrator",
                        "title": "批量迁移配置向导",
                        "stage": "执行中",
                        "blocking": True,
                    }
                ],
                open_apps=[{"app_id": "data_migrator", "title": "数据迁移", "state": "active"}],
                ttl_sec=15.0,
            )
            blk = hub.get_blocking_summary()
            self.assertTrue(blk["busy"])
            self.assertEqual(blk["items"][0]["layer"], "frontend")
            self.assertEqual(blk["items"][0]["source"], "data_migrator")

            # 清空租约后恢复空闲
            hub.ingest_frontend_heartbeat(client_id="tab-1", active_leases=[], open_apps=[])
            self.assertFalse(hub.has_blocking_activity())
        finally:
            hub.close()

    def test_cooldown_window_and_idle_listener(self) -> None:
        hub = ActivityHub(idle_cooldown_sec=0.25)
        idle_ev = threading.Event()
        idle_calls = []

        def _on_idle() -> None:
            idle_calls.append(time.monotonic())
            idle_ev.set()

        hub.add_idle_listener(_on_idle)
        try:
            lid = hub.acquire_lease(source="explorer", title="长耗时查询")
            self.assertTrue(hub.has_blocking_activity(include_cooldown=True))
            self.assertTrue(hub.has_blocking_activity(include_cooldown=False))

            hub.release_lease(lid)
            # 刚结束进入冷却窗口：自动同步阻断 (include_cooldown=True)，人工同步放行 (include_cooldown=False)
            auto_blk = hub.get_blocking_summary(include_cooldown=True)
            manual_blk = hub.get_blocking_summary(include_cooldown=False)
            self.assertTrue(auto_blk["busy"])
            self.assertTrue(auto_blk["in_cooldown"])
            self.assertGreater(auto_blk["cooldown_remaining_sec"], 0.0)
            self.assertFalse(manual_blk["busy"])
            self.assertFalse(manual_blk["in_cooldown"])
            self.assertFalse(idle_ev.is_set())

            # 等待冷却窗结束，idle_listener 自动触发
            self.assertTrue(idle_ev.wait(timeout=1.5), "冷却结束后应自动触发 idle_listener")
            self.assertEqual(len(idle_calls), 1)
            after_blk = hub.get_blocking_summary(include_cooldown=True)
            self.assertFalse(after_blk["busy"])
            self.assertFalse(after_blk["in_cooldown"])
        finally:
            hub.close()


class TestActivityRestAndKernelIntegration(unittest.TestCase):
    def test_rest_endpoints_auto_tracked_task_sse_and_module_providers(self) -> None:
        probe_router = APIRouter(prefix="/api/modules/act_probe", tags=["act_probe"])
        stream_observed_busy = {"during_stream": False}

        @probe_router.post("/auto-task")
        async def api_auto_task(
            request: Request,
            ctx: PlatformContext = Depends(get_platform_context),
        ):
            def _work(*, progress_cb=None):
                if progress_cb:
                    progress_cb(50, "处理中", "无 task_id 自动追踪验证", 1, 2)
                return {
                    "ok": True,
                    "saw_active": ctx.activity_hub.has_blocking_activity(exclude_current_request=False),
                    "active_count": len(ctx.task_progress.list_active()),
                }

            return await run_tracked_task(
                request=request,
                task_id="",
                ctx=ctx,
                title="自动补全追踪 ID 任务",
                start_detail="启动中...",
                fn=_work,
            )

        @probe_router.get("/live-stream")
        async def api_live_stream(
            ctx: PlatformContext = Depends(get_platform_context),
        ):
            async def _gen():
                yield "data: step1\n\n"
                await asyncio.sleep(0.02)
                # 在流式迭代期间，L2 中间件必须保持流式请求为活跃阻断态
                blk = ctx.activity_hub.get_blocking_summary(exclude_current_request=False)
                stream_observed_busy["during_stream"] = any(
                    it["layer"] == "stream" and "/api/modules/act_probe/live-stream" in it["title"]
                    for it in blk["items"]
                )
                yield "data: step2\n\n"

            return StreamingResponse(_gen(), media_type="text/event-stream")

        spec = ModuleSpec(
            module_id="act_probe",
            title="活动探针模块",
            router=probe_router,
            order=98,
        )

        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(private_root=tmp, extra_modules=[spec])
            ctx: PlatformContext = app.state.platform_ctx
            ctx.activity_hub.idle_cooldown_sec = 0.0
            _activate_test_ctx(ctx)
            client = TestClient(app)

            try:
                # 1. GET /summary & /snapshot 契约核验
                r_sum = client.get("/api/platform/activity/summary")
                self.assertEqual(r_sum.status_code, 200)
                body_sum = r_sum.json()
                self.assertTrue(body_sum["ok"])
                self.assertFalse(body_sum["busy"])
                self.assertIn("active_tasks", body_sum)
                self.assertIn("vcs_guard", body_sum)

                r_snap = client.get("/api/platform/activity/snapshot?include_resources=true&force=true")
                self.assertEqual(r_snap.status_code, 200)
                body_snap = r_snap.json()
                self.assertTrue(body_snap["ok"])
                self.assertIn("resources", body_snap)
                self.assertIsNotNone(body_snap["resources"])
                self.assertIn("db_pool", body_snap)
                self.assertIn("recent_tasks", body_snap)
                self.assertIn("open_apps", body_snap)

                r_nores = client.get("/api/platform/activity/snapshot?include_resources=false")
                self.assertEqual(r_nores.status_code, 200)
                self.assertIsNone(r_nores.json()["resources"])

                # 2. REST Lease 创建 -> 续期 -> 释放生命周期
                r_acq = client.post(
                    "/api/platform/activity/leases",
                    json={
                        "source": "data_migrator",
                        "title": "外部插件租约",
                        "stage": "导入中",
                        "ttl_sec": 30,
                    },
                )
                self.assertEqual(r_acq.status_code, 200)
                lid = r_acq.json()["lease_id"]
                self.assertTrue(client.get("/api/platform/activity/summary").json()["busy"])

                r_hb = client.post(
                    f"/api/platform/activity/leases/{lid}/heartbeat",
                    json={"stage": "校验中", "percent": 80},
                )
                self.assertEqual(r_hb.status_code, 200)
                self.assertEqual(r_hb.json()["lease"]["percent"], 80.0)

                r_rel = client.delete(f"/api/platform/activity/leases/{lid}")
                self.assertEqual(r_rel.status_code, 200)
                self.assertTrue(r_rel.json()["released"])
                self.assertFalse(client.get("/api/platform/activity/summary").json()["busy"])

                # 3. REST 前端心跳
                r_fe = client.post(
                    "/api/platform/activity/heartbeat",
                    json={
                        "client_id": "browser-1",
                        "active_leases": [
                            {"id": "fe_1", "source": "explorer", "title": "前端批量导出", "blocking": True}
                        ],
                        "open_apps": [{"app_id": "explorer", "title": "数据探查", "state": "active"}],
                        "ttl_sec": 15,
                    },
                )
                self.assertEqual(r_fe.status_code, 200)
                self.assertTrue(r_fe.json()["busy"])
                client.post(
                    "/api/platform/activity/heartbeat",
                    json={"client_id": "browser-1", "active_leases": [], "open_apps": []},
                )

                # 4. REST 取消 task_progress 任务
                ctx.task_progress.start("tsk_rest_cancel_1", "待取消任务", source="toolkit")
                r_can = client.post("/api/platform/activity/tasks/tsk_rest_cancel_1/cancel")
                self.assertEqual(r_can.status_code, 200)
                self.assertTrue(r_can.json()["cancelled"])
                self.assertTrue(ctx.task_progress.is_cancelled("tsk_rest_cancel_1"))

                # 5. run_tracked_task 未传 task_id 仍自动追踪
                r_auto = client.post("/api/modules/act_probe/auto-task", headers={"X-DataOG-App": "act_probe"})
                self.assertEqual(r_auto.status_code, 200)
                self.assertTrue(r_auto.json()["saw_active"])
                self.assertGreaterEqual(r_auto.json()["active_count"], 1)
                self.assertFalse(ctx.activity_hub.has_blocking_activity())

                # 6. StreamingResponse SSE 中间件在流式期间保持活跃、流结束后自动释放
                r_sse = client.get("/api/modules/act_probe/live-stream")
                self.assertEqual(r_sse.status_code, 200)
                self.assertIn("step2", r_sse.text)
                self.assertTrue(stream_observed_busy["during_stream"])
                self.assertFalse(ctx.activity_hub.has_blocking_activity())

                # 7. GoalRunner & DataReconcileEngine Provider 自动接入与取消
                from modules.ai_assistant.goal_runner import get_run_runtime_hub
                from modules.cross_comparator.reconcile_engine import get_reconcile_hub

                ai_hub = get_run_runtime_hub(ctx)
                ai_ev = ai_hub.register_run("goal_run_99", title="AI 目标分析")
                self.assertTrue(ctx.activity_hub.has_blocking_activity())
                self.assertTrue(ctx.activity_hub.cancel_activity("goal_run_99")["cancelled"])
                self.assertTrue(ai_ev.is_set())
                ai_hub.unregister_run("goal_run_99")

                rec_hub = get_reconcile_hub(ctx)
                rec_ev = rec_hub.register("rec_run_88", title="全量表对核对")
                self.assertTrue(ctx.activity_hub.has_blocking_activity())
                self.assertTrue(ctx.activity_hub.cancel_activity("rec_run_88")["cancelled"])
                self.assertTrue(rec_ev.is_set())
                rec_hub.unregister("rec_run_88")

                # 8. ConnectionHub session() 自动触发 L3 DB io_scope 与 active_sessions 计数
                sqlite_file = os.path.join(tmp, "sample.db")
                saved_conn = ctx.connection_hub.save_profile(
                    {"name": "测试SQLite", "db_type": "SQLITE", "sqlite_path": sqlite_file}
                )
                with ctx.connection_hub.session(saved_conn.connection_id):
                    self.assertTrue(ctx.activity_hub.has_blocking_activity())
                    self.assertEqual(ctx.connection_hub.get_pool_stats()["active_sessions"], 1)
                self.assertEqual(ctx.connection_hub.get_pool_stats()["active_sessions"], 0)
                self.assertFalse(ctx.activity_hub.has_blocking_activity())
            finally:
                ctx.close()


if __name__ == "__main__":
    unittest.main()
