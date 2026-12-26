"""Data.O.G 版本自动同步活动守护、两阶段竞态保护、空闲自动补同步与手动 409 拦截专项测试."""

from __future__ import annotations

import contextlib
import datetime
import os
import subprocess
import tempfile
import threading
import time
import unittest
from typing import Any, Callable, Dict, List, Optional, Set
from unittest import mock

from app import create_app
from core.platform.context import PlatformContext
from core.platform.license_hub import (
    SCOPE_GLOBAL,
    ed25519_derive_pubkey,
    issue_activation_code_for_seed,
)
from core.platform.vcs_sync.hub import ActiveTasksBlockingError, VcsSyncHub
from tests.test_modules_and_api import TestClient


def _activate_ctx(ctx: PlatformContext) -> None:
    seed = b"dataog-vcs-guard-test-seed-00001"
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


class MockActivityHub:
    """严格实现 VcsSyncHub / routes/workspaces.py 消费的 duck-typed ActivityHub 协议."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tasks: List[Dict[str, Any]] = []
        self._in_cooldown: bool = False
        self._cooldown_remaining_sec: float = 0.0
        self._idle_listeners: List[Callable[[], None]] = []
        self.active_categories: List[str] = []
        self.categories_seen: List[str] = []
        self.registered_pids: List[int] = []
        self.unregistered_pids: List[int] = []
        self.live_pids: Set[int] = set()

    def set_tasks(self, tasks: List[Dict[str, Any]], *, in_cooldown: bool = False, cooldown_sec: float = 0.0) -> None:
        with self._lock:
            self._tasks = [dict(t) for t in tasks]
            self._in_cooldown = bool(in_cooldown)
            self._cooldown_remaining_sec = float(cooldown_sec)

    def set_idle_and_notify(self) -> None:
        with self._lock:
            self._tasks = []
            self._in_cooldown = False
            self._cooldown_remaining_sec = 0.0
            listeners = list(self._idle_listeners)
        for cb in listeners:
            cb()

    def add_idle_listener(self, callback: Callable[[], None]) -> None:
        with self._lock:
            if callback not in self._idle_listeners:
                self._idle_listeners.append(callback)

    @contextlib.contextmanager
    def category_scope(self, category: str):
        with self._lock:
            self.active_categories.append(category)
            self.categories_seen.append(category)
        try:
            yield
        finally:
            with self._lock:
                if category in self.active_categories:
                    self.active_categories.remove(category)

    def register_vcs_pid(self, pid: int) -> None:
        with self._lock:
            self.registered_pids.append(int(pid))
            self.live_pids.add(int(pid))

    def unregister_pid(self, pid: int) -> None:
        with self._lock:
            self.unregistered_pids.append(int(pid))
            self.live_pids.discard(int(pid))

    def _filtered_tasks(self, exclude_categories: Optional[Set[str]]) -> List[Dict[str, Any]]:
        excl = set(exclude_categories or ())
        with self._lock:
            return [
                dict(t)
                for t in self._tasks
                if str(t.get("category") or "general") not in excl
            ]

    def has_blocking_activity(
        self,
        *,
        exclude_categories: Optional[Set[str]] = None,
        include_cooldown: bool = True,
    ) -> bool:
        tasks = self._filtered_tasks(exclude_categories)
        if tasks:
            return True
        if include_cooldown:
            with self._lock:
                return bool(self._in_cooldown)
        return False

    def get_blocking_summary(
        self,
        *,
        exclude_categories: Optional[Set[str]] = None,
        include_cooldown: bool = True,
    ) -> Dict[str, Any]:
        tasks = self._filtered_tasks(exclude_categories)
        with self._lock:
            in_cd = bool(self._in_cooldown)
            cd_rem = float(self._cooldown_remaining_sec)
        busy = bool(tasks) or (include_cooldown and in_cd)
        reason = ""
        if tasks:
            reason = "、".join(str(t.get("title") or t.get("source_label") or "运行任务") for t in tasks[:2])
        elif include_cooldown and in_cd:
            reason = "任务刚结束，等待空闲稳定"
        return {
            "busy": busy,
            "in_cooldown": in_cd,
            "cooldown_remaining_sec": cd_rem,
            "blocking_count": len(tasks),
            "reason": reason,
            "items": tasks,
        }


def _add_std(ctx: PlatformContext, code: str, cn_name: str) -> Dict[str, Any]:
    return ctx.standard_catalog.upsert_item(
        {
            "std_code": code,
            "cn_name": cn_name,
            "en_abbr": code.lower(),
            "type_dws": "VARCHAR(64)",
        }
    )


def _sample_blocking_task(
    task_id: str = "job-mig-1",
    title: str = "数据迁移 DWS → PG",
    category: str = "plugin",
) -> Dict[str, Any]:
    return {
        "id": task_id,
        "layer": "L1",
        "source": "data_migrator",
        "source_label": "数据迁移",
        "title": title,
        "stage": "写入目标表 42%",
        "elapsed_sec": 18.5,
        "category": category,
    }


def _wait_until(predicate: Callable[[], bool], timeout: float = 12.0, step: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


class VcsActivityGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dataog_vcs_guard_")
        self.root = self._tmp.name
        self.bare_repo = _init_bare_git_repo(os.path.join(self.root, "remote.git"))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_ctx(self, name: str) -> PlatformContext:
        ctx = PlatformContext(private_root=os.path.join(self.root, f"home_{name}"))
        _activate_ctx(ctx)
        return ctx

    def _bind_git(
        self,
        ctx: PlatformContext,
        *,
        sync_immediately: bool = True,
        auto_sync_enabled: bool = True,
        auto_pull_on_startup: bool = True,
    ) -> Dict[str, Any]:
        return ctx.vcs_sync_hub.save_config(
            {
                "enabled": True,
                "provider": "git",
                "repo_url": self.bare_repo,
                "branch": "main",
                "auto_sync_enabled": auto_sync_enabled,
                "auto_pull_on_startup": auto_pull_on_startup,
                "auto_commit_interval_minutes": 15,
                "conflict_strategy": "merge_newer",
            },
            sync_immediately=sync_immediately,
        )

    def test_auto_sync_deferred_when_busy_and_catches_up_on_idle(self) -> None:
        """定时自动同步在任务运行/冷却期间严格延后（零 last_error），任务空闲后由 on_idle 立即补同步."""
        ctx_peer = self._make_ctx("peer_auto")
        ctx_client = self._make_ctx("client_auto")
        mock_hub = MockActivityHub()
        try:
            # 1. Peer 初始化仓库并推送基线标准
            _add_std(ctx_peer, "STD_BASE", "基础标准")
            self._bind_git(ctx_peer, sync_immediately=True, auto_sync_enabled=False)

            # 2. Client 建联并拉取基线，同时挂接 MockActivityHub
            ctx_client.vcs_sync_hub.set_activity_hub(mock_hub)
            ctx_client.vcs_sync_hub._interval_seconds_override = 0.25
            ctx_client.vcs_sync_hub._poll_sleep_sec = 0.05
            self._bind_git(ctx_client, sync_immediately=True, auto_sync_enabled=True)
            self.assertIsNotNone(ctx_client.standard_catalog.get_item("STD_BASE"))

            # 3. 模拟运行中任务开启 + Peer 推送新标准 STD_REMOTE_V2
            mock_hub.set_tasks([_sample_blocking_task("job-1", "DWS 大表迁移")])
            _add_std(ctx_peer, "STD_REMOTE_V2", "远端新标准")
            ctx_peer.vcs_sync_hub.force_commit(message="peer push v2", force=True)

            # 4. 等待自动同步周期到期：必须被拦截至 deferred 态而非应用更新
            ok_deferred = _wait_until(
                lambda: ctx_client.vcs_sync_hub.get_guard_summary()["deferred_due_to_activity"],
                timeout=6.0,
            )
            self.assertTrue(ok_deferred, "自动同步到期时应进入 deferred_due_to_activity=True 状态")

            guard = ctx_client.vcs_sync_hub.get_guard_summary()
            self.assertTrue(guard["deferred_due_to_activity"])
            self.assertEqual(guard["deferred_trigger"], "auto")
            self.assertIsNotNone(guard["deferred_since"])
            self.assertEqual(guard["deferred_blocking_count"], 1)
            self.assertEqual(len(guard["deferred_tasks"]), 1)
            self.assertEqual(guard["deferred_tasks"][0]["id"], "job-1")

            st_full = ctx_client.vcs_sync_hub.get_status(include_dirty_check=True)
            self.assertTrue(st_full["state"]["deferred_due_to_activity"])
            self.assertEqual(st_full["state"]["last_error"], "")
            boot_sum = ctx_client.vcs_sync_hub.get_bootstrap_summary()
            self.assertTrue(boot_sum["deferred_due_to_activity"])
            # 工作区绝不可被静默替换
            self.assertIsNone(ctx_client.standard_catalog.get_item("STD_REMOTE_V2"))

            # 5. 任务刚结束但仍处于冷却期：自动同步仍须保持延后（include_cooldown=True）
            first_since = guard["deferred_since"]
            mock_hub.set_tasks([], in_cooldown=True, cooldown_sec=4.0)
            time.sleep(0.3)
            self.assertIsNone(ctx_client.standard_catalog.get_item("STD_REMOTE_V2"))
            self.assertTrue(ctx_client.vcs_sync_hub.get_guard_summary()["deferred_due_to_activity"])
            self.assertEqual(ctx_client.vcs_sync_hub.get_guard_summary()["deferred_since"], first_since)

            # 6. 冷却期结束触发 on_idle：立即唤醒调度线程完成补同步（无需再等 15 分钟！）
            ctx_client.vcs_sync_hub._interval_seconds_override = 600.0
            mock_hub.set_idle_and_notify()
            ok_caught_up = _wait_until(
                lambda: ctx_client.standard_catalog.get_item("STD_REMOTE_V2") is not None
                and not ctx_client.vcs_sync_hub.get_guard_summary()["deferred_due_to_activity"],
                timeout=10.0,
            )
            self.assertTrue(ok_caught_up, "on_idle 后应立即自动补同步并清除 deferred 状态")
            self.assertEqual(ctx_client.vcs_sync_hub.get_status()["state"]["last_error"], "")
            # 验证 category_scope 与 PID hooks 在真实 Git 同步中均被触发且无泄漏
            self.assertIn("vcs_sync", mock_hub.categories_seen)
            self.assertGreater(len(mock_hub.registered_pids), 0)
            self.assertEqual(len(mock_hub.live_pids), 0)
        finally:
            ctx_peer.close()
            ctx_client.close()

    def test_startup_sync_deferred_when_busy_and_catches_up_on_idle(self) -> None:
        """启动同步遇活动任务时保留 _startup_sync_pending，待空闲后自动补拉."""
        ctx_peer = self._make_ctx("peer_boot")
        ctx_client = self._make_ctx("client_boot")
        extra_hub: Optional[VcsSyncHub] = None
        try:
            _add_std(ctx_peer, "STD_BOOT_V1", "启动同步标准1")
            self._bind_git(ctx_peer, sync_immediately=True, auto_sync_enabled=False)

            # Client 先绑定并拉取 V1，随后停掉默认 hub 模拟重启
            self._bind_git(ctx_client, sync_immediately=True, auto_sync_enabled=False, auto_pull_on_startup=True)
            self.assertIsNotNone(ctx_client.standard_catalog.get_item("STD_BOOT_V1"))
            ctx_client.vcs_sync_hub.close()

            # Peer 推送 V2
            _add_std(ctx_peer, "STD_BOOT_V2", "启动同步标准2")
            ctx_peer.vcs_sync_hub.force_commit(message="boot v2", force=True)

            # 重启阶段：MockActivityHub 在构造 VcsSyncHub 时即处于忙碌态
            mock_hub = MockActivityHub()
            mock_hub.set_tasks([_sample_blocking_task("boot-job", "启动期长任务")])
            extra_hub = VcsSyncHub(
                ctx_client.store,
                ctx_client.workspace_hub,
                vcs_dir=ctx_client.vcs_sync_hub.vcs_dir,
                tmp_dir=ctx_client.vcs_sync_hub.tmp_dir,
                auto_start=True,
                activity_hub=mock_hub,
            )
            extra_hub._poll_sleep_sec = 0.05

            ok_def = _wait_until(
                lambda: extra_hub.get_guard_summary()["deferred_due_to_activity"],
                timeout=6.0,
            )
            self.assertTrue(ok_def)
            self.assertEqual(extra_hub.get_guard_summary()["deferred_trigger"], "startup")
            self.assertTrue(extra_hub._startup_sync_pending)
            self.assertIsNone(ctx_client.standard_catalog.get_item("STD_BOOT_V2"))
            self.assertEqual(extra_hub.get_status()["state"]["last_error"], "")

            # 任务结束 -> on_idle 唤醒 -> 补跑 startup sync（即使 auto_sync_enabled=False！）
            mock_hub.set_idle_and_notify()
            ok_pulled = _wait_until(
                lambda: ctx_client.standard_catalog.get_item("STD_BOOT_V2") is not None
                and not extra_hub._startup_sync_pending
                and not extra_hub.get_guard_summary()["deferred_due_to_activity"],
                timeout=10.0,
            )
            self.assertTrue(ok_pulled, "启动同步在空闲后应立即补拉并清除 _startup_sync_pending")
        finally:
            if extra_hub is not None:
                extra_hub.close()
            ctx_peer.close()
            ctx_client.close()

    def test_pre_apply_race_window_aborts_before_replace_and_merge(self) -> None:
        """两阶段竞态保护：远端拉取期间突然启动任务时，必须在 replace/merge 落盘前干净中止."""
        ctx_peer = self._make_ctx("peer_race")
        ctx_client = self._make_ctx("client_race")
        mock_hub = MockActivityHub()
        try:
            _add_std(ctx_peer, "STD_R0", "基线")
            self._bind_git(ctx_peer, sync_immediately=True, auto_sync_enabled=False)

            ctx_client.vcs_sync_hub.set_activity_hub(mock_hub)
            self._bind_git(ctx_client, sync_immediately=True, auto_sync_enabled=False)

            # --- Subcase A: Case B (远端前进，本地无改动 -> replace_workspace_from_bytes) ---
            _add_std(ctx_peer, "STD_R_PULL", "远端拉取项")
            ctx_peer.vcs_sync_hub.force_commit(message="peer pull race", force=True)

            orig_build = ctx_client.vcs_sync_hub._build_backend

            def _build_with_mid_fetch_task(cfg):
                backend = orig_build(cfg)
                orig_ensure = backend.ensure_synced_worktree

                def _wrapped_ensure():
                    res = orig_ensure()
                    # 模拟在慢速 git fetch 完成瞬间用户启动了迁移任务
                    mock_hub.set_tasks([_sample_blocking_task("race-pull-1", "拉取期间新起迁移任务")])
                    return res

                backend.ensure_synced_worktree = _wrapped_ensure  # type: ignore[method-assign]
                return backend

            with mock.patch.object(ctx_client.vcs_sync_hub, "_build_backend", side_effect=_build_with_mid_fetch_task), \
                 mock.patch.object(ctx_client.workspace_hub, "replace_workspace_from_bytes", wraps=ctx_client.workspace_hub.replace_workspace_from_bytes) as spy_replace:
                res_race_pull = ctx_client.vcs_sync_hub.sync_now(trigger="auto")

            self.assertEqual(res_race_pull["action"], "deferred_busy")
            self.assertTrue(res_race_pull["deferred"])
            self.assertFalse(res_race_pull["workspace_changed"])
            self.assertEqual(spy_replace.call_count, 0, "竞态触发后绝不可调用 replace_workspace_from_bytes")
            self.assertIsNone(ctx_client.standard_catalog.get_item("STD_R_PULL"))
            self.assertTrue(ctx_client.vcs_sync_hub.get_guard_summary()["deferred_due_to_activity"])
            self.assertEqual(ctx_client.vcs_sync_hub.get_status()["state"]["last_error"], "")

            # --- Subcase B: Case C/D (本地也修改 -> merge_newer -> merge_workspace_from_bytes) ---
            mock_hub.set_tasks([])
            _add_std(ctx_client, "STD_LOCAL_DIV", "本地分支修改")

            with mock.patch.object(ctx_client.vcs_sync_hub, "_build_backend", side_effect=_build_with_mid_fetch_task), \
                 mock.patch.object(ctx_client.workspace_hub, "merge_workspace_from_bytes", wraps=ctx_client.workspace_hub.merge_workspace_from_bytes) as spy_merge, \
                 mock.patch.object(ctx_client.workspace_hub, "switch_workspace", wraps=ctx_client.workspace_hub.switch_workspace) as spy_switch:
                res_race_merge = ctx_client.vcs_sync_hub.sync_now(trigger="auto")

            self.assertEqual(res_race_merge["action"], "deferred_busy")
            self.assertTrue(res_race_merge["deferred"])
            self.assertEqual(spy_merge.call_count, 0, "竞态触发后绝不可调用 merge_workspace_from_bytes")
            self.assertEqual(spy_switch.call_count, 0, "竞态触发后绝不可调用 switch_workspace")
            self.assertIsNone(ctx_client.standard_catalog.get_item("STD_R_PULL"))
            self.assertIsNotNone(ctx_client.standard_catalog.get_item("STD_LOCAL_DIV"))

            # 任务结束后再次同步应正常合并双方标准
            mock_hub.set_tasks([])
            res_ok = ctx_client.vcs_sync_hub.sync_now(trigger="auto")
            self.assertEqual(res_ok["action"], "merged_and_committed")
            self.assertIsNotNone(ctx_client.standard_catalog.get_item("STD_R_PULL"))
            self.assertIsNotNone(ctx_client.standard_catalog.get_item("STD_LOCAL_DIV"))
            self.assertFalse(ctx_client.vcs_sync_hub.get_guard_summary()["deferred_due_to_activity"])
        finally:
            ctx_peer.close()
            ctx_client.close()

    def test_status_skips_dirty_hash_when_busy(self) -> None:
        """任务运行期间 get_status(include_dirty_check=True) 跳过全库 SHA-256 哈希，返回缓存值并标记 skipped."""
        ctx = self._make_ctx("status_skip")
        mock_hub = MockActivityHub()
        try:
            ctx.vcs_sync_hub.set_activity_hub(mock_hub)
            _add_std(ctx, "STD_S1", "标准1")
            self._bind_git(ctx, sync_immediately=True, auto_sync_enabled=False)

            # 空闲时本地新增一条标准并查询状态 -> 触发真实哈希并缓存 has_local_changes=True
            _add_std(ctx, "STD_S2", "标准2")
            st_idle = ctx.vcs_sync_hub.get_status(include_dirty_check=True)
            self.assertTrue(st_idle["state"]["has_local_changes"])
            self.assertFalse(st_idle["dirty_check_skipped_busy"])
            self.assertFalse(st_idle["state"]["dirty_check_skipped_busy"])

            # 任务启动后再次调用 get_status(include_dirty_check=True) 与 get_bootstrap_summary()
            mock_hub.set_tasks([_sample_blocking_task("job-hash", "全量比对中")])
            with mock.patch.object(
                ctx.workspace_hub,
                "compute_workspace_content_digest",
                wraps=ctx.workspace_hub.compute_workspace_content_digest,
            ) as spy_digest:
                st_busy = ctx.vcs_sync_hub.get_status(include_dirty_check=True)
                boot_busy = ctx.vcs_sync_hub.get_bootstrap_summary()

            self.assertEqual(spy_digest.call_count, 0, "任务运行期间严禁执行全库 SHA-256 摘要扫描")
            self.assertTrue(st_busy["dirty_check_skipped_busy"])
            self.assertTrue(st_busy["state"]["dirty_check_skipped_busy"])
            self.assertTrue(st_busy["state"]["has_local_changes"])
            self.assertTrue(boot_busy["has_local_changes"])
        finally:
            ctx.close()

    def test_manual_vcs_and_workspace_routes_409_and_force_override(self) -> None:
        """手动 VCS / 工作区破坏性路由在有活跃任务时返回 409 ACTIVE_TASKS_RUNNING，force 放行；冷却期不拦手动操作."""
        ctx = self._make_ctx("routes_409")
        mock_hub = MockActivityHub()
        ctx.activity_hub = mock_hub  # type: ignore[attr-defined]
        ctx.vcs_sync_hub.set_activity_hub(mock_hub)
        app = create_app(ctx=ctx)
        cli = TestClient(app)
        try:
            # 建立 V1 + V2 两个提交历史，以及第二工作区和一份可合并/导入的工作区包
            _add_std(ctx, "STD_V1", "版本1")
            self._bind_git(ctx, sync_immediately=True, auto_sync_enabled=True)
            rev_v1 = ctx.vcs_sync_hub.get_status()["state"]["current_revision"]

            _add_std(ctx, "STD_V2", "版本2")
            r_c2 = cli.post("/api/platform/vcs/commit", json={"message": "v2 commit", "force": True})
            self.assertEqual(r_c2.status_code, 200, r_c2.text)

            ws2 = ctx.workspace_hub.create_workspace(name="第二工作区", switch_immediately=False)
            ws2_id = ws2["workspace_id"]
            export_bytes, _ = ctx.workspace_hub.export_workspace_bytes(include_metadata_cache=False)
            merge_preview = ctx.workspace_hub.inspect_merge_source(
                filename="teammate.dataog.db",
                raw_bytes=export_bytes,
            )
            merge_token = merge_preview["merge_token"]

            # --- 1. 冷却期（无真实运行任务）：自动同步被拦，但手动同步绝不被误拦 ---
            mock_hub.set_tasks([], in_cooldown=True, cooldown_sec=4.0)
            auto_cd = ctx.vcs_sync_hub.sync_now(trigger="auto")
            self.assertEqual(auto_cd["action"], "deferred_busy")
            r_sync_cd = cli.post("/api/platform/vcs/sync")
            self.assertEqual(r_sync_cd.status_code, 200, r_sync_cd.text)

            # --- 2. 激活阻塞任务：所有手动破坏性路由返回 HTTP 409 ACTIVE_TASKS_RUNNING ---
            mock_hub.set_tasks([_sample_blocking_task("job-409", "SQL 批量贯标")])

            # 2a. POST /vcs/sync (空 body & force=false -> 409; force=true -> 200)
            r_sync_empty = cli.post("/api/platform/vcs/sync")
            self.assertEqual(r_sync_empty.status_code, 409)
            body_409 = r_sync_empty.json()
            self.assertEqual(body_409["code"], "ACTIVE_TASKS_RUNNING")
            self.assertEqual(body_409["blocking_count"], 1)
            self.assertEqual(len(body_409["active_tasks"]), 1)
            self.assertIn("detail", body_409)
            self.assertEqual(ctx.vcs_sync_hub.get_status()["state"]["last_error"], "")

            r_sync_false = cli.post("/api/platform/vcs/sync", json={"force": False})
            self.assertEqual(r_sync_false.status_code, 409)
            self.assertEqual(r_sync_false.json()["code"], "ACTIVE_TASKS_RUNNING")

            r_sync_force = cli.post("/api/platform/vcs/sync", json={"force": True})
            self.assertEqual(r_sync_force.status_code, 200, r_sync_force.text)

            # 2b. POST /vcs/commit (首次点击带 force=True 但未带 force_when_busy -> 409; force_when_busy=True -> 200)
            r_commit_409 = cli.post("/api/platform/vcs/commit", json={"message": "blocked", "force": True})
            self.assertEqual(r_commit_409.status_code, 409)
            self.assertEqual(r_commit_409.json()["code"], "ACTIVE_TASKS_RUNNING")

            r_commit_ok = cli.post(
                "/api/platform/vcs/commit",
                json={"message": "forced ok", "force": True, "force_when_busy": True},
            )
            self.assertEqual(r_commit_ok.status_code, 200, r_commit_ok.text)

            # 2c. POST /vcs/rollback (force=False -> 409; force=True -> 200)
            r_rb_409 = cli.post(
                "/api/platform/vcs/rollback",
                json={"revision": rev_v1, "push_as_new_commit": True},
            )
            self.assertEqual(r_rb_409.status_code, 409)
            self.assertEqual(r_rb_409.json()["code"], "ACTIVE_TASKS_RUNNING")

            r_rb_ok = cli.post(
                "/api/platform/vcs/rollback",
                json={"revision": rev_v1, "push_as_new_commit": True, "force": True},
            )
            self.assertEqual(r_rb_ok.status_code, 200, r_rb_ok.text)

            # 2d. PUT /vcs/config (sync_immediately=True 且 force=False)：配置保存成功 (200) 且同步体面延后！
            r_cfg_def = cli.put(
                "/api/platform/vcs/config",
                json={
                    "enabled": True,
                    "provider": "git",
                    "repo_url": self.bare_repo,
                    "branch": "main",
                    "auto_sync_enabled": True,
                    "sync_immediately": True,
                },
            )
            self.assertEqual(r_cfg_def.status_code, 200, r_cfg_def.text)
            cfg_body = r_cfg_def.json()
            self.assertTrue(cfg_body["sync_result"]["deferred"])
            self.assertEqual(cfg_body["sync_result"]["action"], "deferred_busy")
            self.assertTrue(cfg_body["state"]["deferred_due_to_activity"])

            # 2e. POST /workspaces/{id}/switch (空 body -> 409; force=True -> 200)
            r_sw_409 = cli.post(f"/api/platform/workspaces/{ws2_id}/switch")
            self.assertEqual(r_sw_409.status_code, 409)
            self.assertEqual(r_sw_409.json()["code"], "ACTIVE_TASKS_RUNNING")

            r_sw_ok = cli.post(f"/api/platform/workspaces/{ws2_id}/switch", json={"force": True})
            self.assertEqual(r_sw_ok.status_code, 200, r_sw_ok.text)

            # 2f. POST /workspaces/merge/execute (force=False -> 409; force=True -> 200)
            r_mg_409 = cli.post(
                "/api/platform/workspaces/merge/execute",
                json={
                    "merge_token": merge_token,
                    "selected_modules": ["standard_dictionary"],
                    "strategy": "supplement",
                },
            )
            self.assertEqual(r_mg_409.status_code, 409)
            self.assertEqual(r_mg_409.json()["code"], "ACTIVE_TASKS_RUNNING")

            r_mg_ok = cli.post(
                "/api/platform/workspaces/merge/execute",
                json={
                    "merge_token": merge_token,
                    "selected_modules": ["standard_dictionary"],
                    "strategy": "supplement",
                    "force": True,
                },
            )
            self.assertEqual(r_mg_ok.status_code, 200, r_mg_ok.text)

            # 2g. POST /workspaces/import (switch_immediately=true, force=false -> 409; force=true -> 200)
            r_imp_409 = cli.post(
                "/api/platform/workspaces/import",
                files={"file": ("shared.dataog.db", export_bytes, "application/octet-stream")},
                data={"name": "导入测试A", "switch_immediately": "true", "force": "false"},
            )
            self.assertEqual(r_imp_409.status_code, 409)
            self.assertEqual(r_imp_409.json()["code"], "ACTIVE_TASKS_RUNNING")

            r_imp_ok = cli.post(
                "/api/platform/workspaces/import",
                files={"file": ("shared.dataog.db", export_bytes, "application/octet-stream")},
                data={"name": "导入测试A", "switch_immediately": "true", "force": "true"},
            )
            self.assertEqual(r_imp_ok.status_code, 200, r_imp_ok.text)
        finally:
            ctx.close()

    def test_local_rollback_precedence_and_disconnect_clears_deferred(self) -> None:
        """本地回退暂停态优先于延迟补同步；disconnect 与关闭 auto_sync_enabled 均清空延迟态."""
        ctx = self._make_ctx("rb_disc")
        mock_hub = MockActivityHub()
        try:
            ctx.vcs_sync_hub.set_activity_hub(mock_hub)
            _add_std(ctx, "STD_P1", "P1")
            self._bind_git(ctx, sync_immediately=True, auto_sync_enabled=True)
            rev_v1 = ctx.vcs_sync_hub.get_status()["state"]["current_revision"]

            _add_std(ctx, "STD_P2", "P2")
            ctx.vcs_sync_hub.force_commit(message="p2", force=True)

            # 先产生一个 deferred 态
            mock_hub.set_tasks([_sample_blocking_task("job-hold", "迁移中")])
            d_res = ctx.vcs_sync_hub.sync_now(trigger="auto")
            self.assertEqual(d_res["action"], "deferred_busy")
            self.assertTrue(ctx.vcs_sync_hub.get_guard_summary()["deferred_due_to_activity"])

            # 1) 本地回退（force=True 强行回退本地）：必须清空 deferred，且后续自动同步返回 paused_local_rollback
            ctx.vcs_sync_hub.rollback_to_revision(rev_v1, push_as_new_commit=False, force=True)
            self.assertFalse(ctx.vcs_sync_hub.get_guard_summary()["deferred_due_to_activity"])
            hold_res = ctx.vcs_sync_hub.sync_now(trigger="auto")
            self.assertEqual(hold_res["action"], "paused_local_rollback")
            self.assertFalse(ctx.vcs_sync_hub.get_guard_summary()["deferred_due_to_activity"])

            # 恢复同步解除本地回退
            ctx.vcs_sync_hub.sync_now(trigger="manual", force=True)

            # 2) 再次进入 deferred 态 -> 关闭 auto_sync_enabled 清除延迟态
            ctx.vcs_sync_hub.sync_now(trigger="auto")
            self.assertTrue(ctx.vcs_sync_hub.get_guard_summary()["deferred_due_to_activity"])
            ctx.vcs_sync_hub.save_config({"auto_sync_enabled": False}, sync_immediately=False)
            self.assertFalse(ctx.vcs_sync_hub.get_guard_summary()["deferred_due_to_activity"])

            # 3) 重新开启并进入 deferred 态 -> disconnect() 彻底清空延迟态
            ctx.vcs_sync_hub.save_config({"auto_sync_enabled": True}, sync_immediately=False)
            ctx.vcs_sync_hub.sync_now(trigger="auto")
            self.assertTrue(ctx.vcs_sync_hub.get_guard_summary()["deferred_due_to_activity"])
            ctx.vcs_sync_hub.disconnect()
            g_after = ctx.vcs_sync_hub.get_guard_summary()
            self.assertFalse(g_after["enabled"])
            self.assertFalse(g_after["deferred_due_to_activity"])
            self.assertIsNone(g_after["deferred_since"])
            self.assertEqual(g_after["deferred_tasks"], [])
        finally:
            ctx.close()

    def test_manual_methods_raise_active_tasks_blocking_error(self) -> None:
        """Python 层直接调用 sync_now / force_commit / rollback_to_revision 在忙碌时抛出 ActiveTasksBlockingError."""
        ctx = self._make_ctx("direct_exc")
        mock_hub = MockActivityHub()
        try:
            ctx.vcs_sync_hub.set_activity_hub(mock_hub)
            _add_std(ctx, "STD_E1", "E1")
            self._bind_git(ctx, sync_immediately=True, auto_sync_enabled=False)
            rev_v1 = ctx.vcs_sync_hub.get_status()["state"]["current_revision"]

            mock_hub.set_tasks([_sample_blocking_task("job-e1", "查询导出")])

            with self.assertRaises(ActiveTasksBlockingError) as cm1:
                ctx.vcs_sync_hub.sync_now(trigger="manual")
            self.assertEqual(cm1.exception.blocking_count, 1)
            self.assertEqual(cm1.exception.active_tasks[0]["id"], "job-e1")

            with self.assertRaises(ActiveTasksBlockingError) as cm2:
                ctx.vcs_sync_hub.force_commit(message="m", force=True)
            self.assertEqual(cm2.exception.blocking_count, 1)

            with self.assertRaises(ActiveTasksBlockingError) as cm3:
                ctx.vcs_sync_hub.rollback_to_revision(rev_v1, push_as_new_commit=True)
            self.assertEqual(cm3.exception.blocking_count, 1)

            # 强制放行成功
            res = ctx.vcs_sync_hub.force_commit(message="m", force=True, force_when_busy=True)
            self.assertTrue(res["pushed"])
        finally:
            ctx.close()

    def test_backend_pid_hooks_register_and_unregister_on_normal_and_timeout(self) -> None:
        """GitBackend / VcsBackendBase 子进程包装器在正常完成与超时强杀场景下均严格成对注册/反注册 PID."""
        import sys
        from core.platform.vcs_sync.backends import GitBackend

        started: List[int] = []
        ended: List[int] = []
        backend = GitBackend(
            repo_url=self.bare_repo,
            worktree_dir=os.path.join(self.root, "wt_pid_test"),
            pid_hooks=(started.append, ended.append),
        )
        proc = backend._run_subprocess([sys.executable, "-c", "print('ok')"], timeout=10)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(len(started), 1)
        self.assertGreater(started[0], 0)
        self.assertEqual(started, ended)

        # 超时场景也必须强杀进程并成对反注册 PID
        with self.assertRaises(subprocess.TimeoutExpired):
            backend._run_subprocess(
                [sys.executable, "-c", "import time; time.sleep(5)"],
                timeout=0.2,  # type: ignore[arg-type]
            )
        self.assertEqual(len(started), 2)
        self.assertEqual(started, ended)


if __name__ == "__main__":
    unittest.main()
