"""任务全生命周期守卫、失活 RUNNING 自动收敛、在途 SQL 中断与表锁自愈测试 (tests/test_run_lifecycle.py)."""

from __future__ import annotations

import contextlib
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import types
import typing
import unittest
from typing import Any, Dict, List, Optional
from unittest import mock

from fastapi import Depends

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SDK_DIR = os.environ.get("DATAOG_SDK_DIR", "").strip() or os.path.join(_ROOT, ".dataog_sdk")
if _SDK_DIR not in sys.path:
    sys.path.insert(0, _SDK_DIR)

import dev_host


def _seed_source_db(sqlite_path: str) -> None:
    with contextlib.closing(sqlite3.connect(sqlite_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS fact_sales_ymd (
                biz_dt CHAR(8) NOT NULL,
                order_id TEXT NOT NULL,
                amt REAL NOT NULL,
                PRIMARY KEY (biz_dt, order_id)
            );
            DELETE FROM fact_sales_ymd;
            INSERT INTO fact_sales_ymd VALUES
                ('20260301', 'O1', 100.5),
                ('20260301', 'O2', 250.0);

            CREATE TABLE IF NOT EXISTS ddl_src_tbl (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL
            );
            DELETE FROM ddl_src_tbl;
            INSERT INTO ddl_src_tbl VALUES (1, 'alpha'), (2, 'beta');
            """
        )
        conn.commit()


def _seed_target_db(sqlite_path: str) -> None:
    with contextlib.closing(sqlite3.connect(sqlite_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS ddl_src_tbl_bak_20260301_120000 (
                id INTEGER PRIMARY KEY,
                title TEXT
            );
            INSERT OR IGNORE INTO ddl_src_tbl_bak_20260301_120000 VALUES (1, 'bak_row');
            """
        )
        conn.commit()


def _wrap_open_writable_with_blocking_dml(
    orig_open_writable: Any,
    *,
    entered_event: threading.Event,
    interrupt_called_event: threading.Event,
    allow_finish_event: Optional[threading.Event] = None,
) -> Any:
    """包装真实的 open_writable_session：保持真实的 run_handle.add_session/remove_session 链路，仅在执行 DML 时阻塞直到被 interrupt() 唤醒."""
    unblock = threading.Event()

    @contextlib.contextmanager
    def _wrapped(
        ctx: Any,
        connection_id: str,
        *,
        timeout_sec: int = 120,
        supports_savepoint: bool = True,
        run_handle: Any = None,
    ):
        with orig_open_writable(
            ctx,
            connection_id,
            timeout_sec=timeout_sec,
            supports_savepoint=supports_savepoint,
            run_handle=run_handle,
        ) as real_sess:
            orig_execute = real_sess.execute
            orig_interrupt = real_sess.interrupt

            def _blocking_interrupt() -> bool:
                interrupt_called_event.set()
                unblock.set()
                return bool(orig_interrupt())

            def _blocking_execute(sql: str, params: Any = None, *, fetch: str = "none") -> Any:
                upper = str(sql or "").strip().upper()
                if upper.startswith(("INSERT", "DELETE", "UPDATE", "REPLACE")):
                    entered_event.set()
                    if allow_finish_event is not None:
                        deadline = time.monotonic() + 10.0
                        while time.monotonic() < deadline:
                            if unblock.is_set():
                                raise sqlite3.OperationalError("interrupted")
                            if allow_finish_event.is_set():
                                return orig_execute(sql, params, fetch=fetch)
                            time.sleep(0.01)
                        raise TimeoutError("blocking session wait timed out")
                    woke = unblock.wait(timeout=10.0)
                    if not woke:
                        raise TimeoutError("blocking session was never interrupted")
                    raise sqlite3.OperationalError("interrupted")
                return orig_execute(sql, params, fetch=fetch)

            real_sess.interrupt = _blocking_interrupt  # type: ignore[method-assign]
            real_sess.execute = _blocking_execute  # type: ignore[method-assign]
            yield real_sess

    return _wrapped


class TestRunLifecycleAndSelfHealing(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.app = dev_host.create_dev_app(_ROOT, data_dir=self._tmp.name)
        self.client = dev_host.DevTestClient(self.app)
        self.ctx = self.app.state.platform_ctx
        self.demo_db = self.ctx.connection_hub.sample_db_path
        _seed_source_db(self.demo_db)

        self.target_db_path = os.path.join(self._tmp.name, "target_ddl.sqlite3")
        _seed_target_db(self.target_db_path)

        self.ctx.connection_hub._profiles["conn_target_sqlite"] = types.SimpleNamespace(
            connection_id="conn_target_sqlite",
            name="目标沙箱库 (SQLite)",
            db_type="SQLITE",
            host="",
            port=0,
            dbname="target_ddl",
            default_schema="main",
            sqlite_path=self.target_db_path,
            standard_format="AUTO",
        )
        orig_ro = self.ctx.connection_hub.readonly_session

        @contextlib.contextmanager
        def _multi_ro(connection_id: str, timeout_sec: int = 12):
            if connection_id == "conn_target_sqlite":
                conn = sqlite3.connect(
                    f"file:{self.target_db_path}?mode=ro",
                    uri=True,
                    timeout=10.0,
                    check_same_thread=False,
                )
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA query_only = ON;")
                try:
                    yield conn
                finally:
                    conn.close()
                return
            with orig_ro(connection_id, timeout_sec=timeout_sec) as c:
                yield c

        self.ctx.connection_hub.readonly_session = _multi_ro

    def tearDown(self) -> None:
        # 确保清理单测注册表，防止状态泄漏
        try:
            from dataog_plugins.toolkit.db_session import TABLE_LOCK_REGISTRY
            from dataog_plugins.toolkit.run_lifecycle import ACTIVE_RUN_REGISTRY

            for snap in list(ACTIVE_RUN_REGISTRY.snapshot(task_progress=self.ctx.task_progress)):
                ACTIVE_RUN_REGISTRY.unregister(snap["run_id"])
            for owner_id in set(TABLE_LOCK_REGISTRY.snapshot().values()):
                TABLE_LOCK_REGISTRY.release_owner(owner_id)
        except Exception:
            pass
        self._tmp.cleanup()

    def _pkg(self):
        import dataog_plugins.toolkit.audit as audit_mod
        import dataog_plugins.toolkit.db_session as db_session_mod
        import dataog_plugins.toolkit.router as router_mod
        import dataog_plugins.toolkit.run_lifecycle as rl_mod
        import dataog_plugins.toolkit.service as service_mod
        import dataog_plugins.toolkit.tools.copy_date as copy_date_mod
        import dataog_plugins.toolkit.tools.ddl_sync as ddl_sync_mod
        import dataog_plugins.toolkit.tools.kill_lock as kill_lock_mod

        return types.SimpleNamespace(
            audit=audit_mod,
            db_session=db_session_mod,
            router=router_mod,
            rl=rl_mod,
            service=service_mod,
            copy_date=copy_date_mod,
            ddl_sync=ddl_sync_mod,
            kill_lock=kill_lock_mod,
        )

    def _insert_stale_running_run(self, *, run_id: str, tool_id: str = "copy_date", task_id: str = "") -> str:
        pkg = self._pkg()
        audit = pkg.audit.AuditService(self.ctx.store)
        return audit.create_run(
            run_id=run_id,
            tool_id=tool_id,
            tool_version="1.2.0",
            connection_id="conn_demo_sqlite",
            connection_name="demo",
            db_type="SQLITE",
            connection_target_snapshot="sqlite://demo",
            params={"selected_tables": ["main.fact_sales_ymd"]},
            options={},
            task_id=task_id or f"stale_{run_id}",
        )

    # ==================== 1. 失活 RUNNING 自愈与残留表锁零阻滞 ====================

    def test_stale_running_auto_reconciles_on_all_read_paths_and_startup(self) -> None:
        pkg = self._pkg()
        audit = pkg.audit.AuditService(self.ctx.store)

        # (a) list_audit_runs 自动收敛
        r1 = self._insert_stale_running_run(run_id="RUN-STALE-LIST-001")
        list_resp = self.client.get("/api/modules/toolkit/audit/runs")
        self.assertEqual(list_resp.status_code, 200)
        items_by_id = {x["run_id"]: x for x in list_resp.json()["items"]}
        self.assertEqual(items_by_id[r1]["status"], "INTERRUPTED")
        self.assertFalse(items_by_id[r1]["is_live"])
        d1 = audit.get_run_detail(r1)
        self.assertEqual(d1["run"]["status"], "INTERRUPTED")
        self.assertTrue(d1["digest_valid"])

        # (b) get_audit_run 自动收敛
        r2 = self._insert_stale_running_run(run_id="RUN-STALE-GET-002")
        get_resp = self.client.get(f"/api/modules/toolkit/audit/runs/{r2}")
        self.assertEqual(get_resp.status_code, 200)
        g2 = get_resp.json()
        self.assertEqual(g2["run"]["status"], "INTERRUPTED")
        self.assertFalse(g2["run"]["is_live"])
        self.assertTrue(g2["digest_valid"])

        # (c) get_overview 自动收敛
        r3 = self._insert_stale_running_run(run_id="RUN-STALE-OV-003")
        ov_resp = self.client.get("/api/modules/toolkit/overview")
        self.assertEqual(ov_resp.status_code, 200)
        ov = ov_resp.json()
        self.assertIn("active_runs", ov)
        ov_by_id = {x["run_id"]: x for x in ov["recent_runs"]}
        self.assertEqual(ov_by_id[r3]["status"], "INTERRUPTED")
        self.assertFalse(ov_by_id[r3]["is_live"])
        self.assertTrue(audit.get_run_detail(r3)["digest_valid"])

        # (d) on_startup 自动收敛
        r4 = self._insert_stale_running_run(run_id="RUN-STALE-BOOT-004")
        pkg.service.ToolkitService.on_startup(self.ctx)
        d4 = audit.get_run_detail(r4)
        self.assertEqual(d4["run"]["status"], "INTERRUPTED")
        self.assertTrue(d4["digest_valid"])
        self.assertEqual(audit.list_running_runs(), [])

    def test_stale_running_and_leaked_table_lock_never_block_copy_date_or_ddl_sync(self) -> None:
        pkg = self._pkg()
        audit = pkg.audit.AuditService(self.ctx.store)

        # 同时遗留 RUNNING 主单 + TABLE_LOCK_REGISTRY 僵尸锁
        stale_cd = self._insert_stale_running_run(run_id="RUN-CRASH-CD-001", tool_id="copy_date")
        pkg.db_session.TABLE_LOCK_REGISTRY.acquire_many("conn_demo_sqlite", ["main.fact_sales_ymd"], stale_cd)

        stale_ddl = self._insert_stale_running_run(run_id="RUN-CRASH-DDL-001", tool_id="ddl_extract_restore")
        pkg.db_session.TABLE_LOCK_REGISTRY.acquire_many("conn_target_sqlite", ["main.ddl_src_tbl"], stale_ddl)

        # 1. 同表 copy_date.execute 应零阻滞成功
        cd_resp = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_sales_ymd"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-02",
            },
        )
        self.assertEqual(cd_resp.status_code, 200, msg=cd_resp.text)
        self.assertEqual(cd_resp.json()["status"], "SUCCESS")

        # 2. 同表 ddl_sync.execute (direct_sync) 应零阻滞成功
        ddl_resp = self.client.post(
            "/api/modules/toolkit/tools/ddl-sync/execute",
            json={
                "mode": "direct_sync",
                "source_connection_id": "conn_demo_sqlite",
                "target_connection_id": "conn_target_sqlite",
                "selected_tables": ["main.ddl_src_tbl"],
                "confirm_restore": True,
            },
        )
        self.assertEqual(ddl_resp.status_code, 200, msg=ddl_resp.text)
        self.assertEqual(ddl_resp.json()["status"], "SUCCESS")

        # 两条僵尸记录均已收敛为 INTERRUPTED 且摘要合法，锁表清空
        for rid in (stale_cd, stale_ddl):
            det = audit.get_run_detail(rid)
            self.assertEqual(det["run"]["status"], "INTERRUPTED")
            self.assertTrue(det["digest_valid"])
        self.assertEqual(audit.list_running_runs(), [])
        self.assertEqual(pkg.db_session.TABLE_LOCK_REGISTRY.snapshot(), {})

    # ==================== 2. RunLifecycleGuard 异常 / BaseException 兜底封存 ====================

    def test_lifecycle_guard_guarantees_finalization_across_all_tools_on_runtime_error_and_base_exception(self) -> None:
        pkg = self._pkg()
        audit = pkg.audit.AuditService(self.ctx.store)
        svc = pkg.service.ToolkitService(self.ctx)

        def _assert_clean_after(prev_run_ids: set[str], expected_statuses: tuple[str, ...], prog_store: Any, prog_key: str) -> None:
            self.assertEqual(audit.list_running_runs(), [], msg="绝不允许遗留 RUNNING 主单")
            self.assertEqual(pkg.db_session.TABLE_LOCK_REGISTRY.snapshot(), {}, msg="表锁必须 100% 释放")
            self.assertEqual(pkg.rl.ACTIVE_RUN_REGISTRY.snapshot(task_progress=self.ctx.task_progress), [])
            all_runs = audit.list_runs(page=1, page_size=50)["items"]
            new_runs = [r for r in all_runs if r["run_id"] not in prev_run_ids]
            self.assertGreaterEqual(len(new_runs), 1, msg="应已落库并收敛新建的审计主单")
            for nr in new_runs:
                self.assertIn(nr["status"], expected_statuses, msg=f"unexpected status {nr['status']} for {nr['run_id']}")
                det = audit.get_run_detail(nr["run_id"])
                self.assertTrue(det["digest_valid"], msg=f"digest_valid must be True for {nr['run_id']}")
            if prog_store is not None and prog_key:
                snap = prog_store.get(prog_key)
                if snap is not None:
                    self.assertNotEqual(str(snap.get("status") or "").upper(), "RUNNING")

        for exc_cls, expected in ((RuntimeError, ("FAILED",)), (KeyboardInterrupt, ("INTERRUPTED",))):
            # ---- (1) copy_date.execute ----
            prev = {r["run_id"] for r in audit.list_runs(page=1, page_size=100)["items"]}
            tid_cd = f"task_cd_{exc_cls.__name__}"

            @contextlib.contextmanager
            def _boom_cd(*_a, **_kw):
                raise exc_cls("injected copy_date boom")
                yield  # pragma: no cover

            with mock.patch.object(pkg.copy_date, "open_writable_session", side_effect=_boom_cd):
                if exc_cls is KeyboardInterrupt:
                    with self.assertRaises(KeyboardInterrupt):
                        svc.execute_copy_date(
                            {
                                "connection_id": "conn_demo_sqlite",
                                "selected_tables": ["main.fact_sales_ymd"],
                                "date_column": "biz_dt",
                                "source_date": "2026-03-01",
                                "target_date": "2026-03-02",
                            },
                            task_id=tid_cd,
                        )
                else:
                    # copy_date 捕获单次 Exception 后走 audit.finalize_run(FAILED) 亦满足不留 RUNNING；
                    # 同时测试未捕获 RuntimeError 穿过 RunLifecycleGuard.__exit__
                    with mock.patch.object(pkg.copy_date.LIVE_PROGRESS_STORE, "init_run", side_effect=exc_cls("injected unguarded boom")):
                        with self.assertRaises(RuntimeError):
                            svc.execute_copy_date(
                                {
                                    "connection_id": "conn_demo_sqlite",
                                    "selected_tables": ["main.fact_sales_ymd"],
                                    "date_column": "biz_dt",
                                    "source_date": "2026-03-01",
                                    "target_date": "2026-03-02",
                                },
                                task_id=tid_cd,
                            )
            _assert_clean_after(prev, expected, pkg.copy_date.LIVE_PROGRESS_STORE, tid_cd)

            # ---- (2) ddl_sync.execute (extract_only) ----
            prev = {r["run_id"] for r in audit.list_runs(page=1, page_size=100)["items"]}
            tid_ext = f"task_ext_{exc_cls.__name__}"
            with mock.patch.object(
                pkg.ddl_sync.DdlSyncTool,
                "_extract_source_items",
                side_effect=exc_cls("injected extract boom"),
            ):
                with self.assertRaises(exc_cls):
                    svc.execute_ddl_sync(
                        {
                            "mode": "extract_only",
                            "source_connection_id": "conn_demo_sqlite",
                            "selected_tables": ["main.ddl_src_tbl"],
                        },
                        task_id=tid_ext,
                    )
            _assert_clean_after(prev, expected, pkg.ddl_sync.DDL_SYNC_PROGRESS_STORE, tid_ext)

            # ---- (3) ddl_sync.execute (direct_sync) ----
            prev = {r["run_id"] for r in audit.list_runs(page=1, page_size=100)["items"]}
            tid_sync = f"task_sync_{exc_cls.__name__}"

            @contextlib.contextmanager
            def _boom_sync(*_a, **_kw):
                raise exc_cls("injected direct_sync boom")
                yield  # pragma: no cover

            with mock.patch.object(pkg.ddl_sync, "open_writable_session", side_effect=_boom_sync):
                with self.assertRaises(exc_cls):
                    svc.execute_ddl_sync(
                        {
                            "mode": "direct_sync",
                            "source_connection_id": "conn_demo_sqlite",
                            "target_connection_id": "conn_target_sqlite",
                            "selected_tables": ["main.ddl_src_tbl"],
                            "confirm_restore": True,
                        },
                        task_id=tid_sync,
                    )
            _assert_clean_after(prev, expected, pkg.ddl_sync.DDL_SYNC_PROGRESS_STORE, tid_sync)

            # ---- (4) ddl_sync.cleanup_backups ----
            prev = {r["run_id"] for r in audit.list_runs(page=1, page_size=100)["items"]}
            tid_clean = f"task_clean_{exc_cls.__name__}"

            @contextlib.contextmanager
            def _boom_clean(*_a, **_kw):
                raise exc_cls("injected cleanup boom")
                yield  # pragma: no cover

            with mock.patch.object(pkg.ddl_sync, "open_writable_session", side_effect=_boom_clean):
                with self.assertRaises(exc_cls):
                    svc.cleanup_ddl_backups(
                        {
                            "connection_id": "conn_target_sqlite",
                            "backup_tables": [{"schema_name": "main", "table_name": "ddl_src_tbl_bak_20260301_120000"}],
                            "confirm_drop": True,
                        },
                        task_id=tid_clean,
                    )
            _assert_clean_after(prev, expected, None, "")

            # ---- (5) kill_lock.execute ----
            prev = {r["run_id"] for r in audit.list_runs(page=1, page_size=100)["items"]}
            tid_kl = f"task_kl_{exc_cls.__name__}"
            with mock.patch.object(
                pkg.kill_lock._DwsDemoSimulator,
                "list_sessions",
                side_effect=exc_cls("injected kill_lock boom"),
            ):
                if exc_cls is KeyboardInterrupt:
                    with self.assertRaises(KeyboardInterrupt):
                        svc.execute_kill_lock(
                            {
                                "connection_id": "conn_demo_sqlite",
                                "selected_tables": ["main.fact_sales_ymd"],
                                "options": {
                                    "mode": "guard",
                                    "quiet_seconds": 3,
                                    "max_timeout_sec": 15,
                                    "simulate_demo": True,
                                },
                            },
                            task_id=tid_kl,
                        )
                else:
                    res_kl = svc.execute_kill_lock(
                        {
                            "connection_id": "conn_demo_sqlite",
                            "selected_tables": ["main.fact_sales_ymd"],
                            "options": {
                                "mode": "guard",
                                "quiet_seconds": 3,
                                "max_timeout_sec": 15,
                                "simulate_demo": True,
                            },
                        },
                        task_id=tid_kl,
                    )
                    self.assertEqual(res_kl["status"], "FAILED")
            _assert_clean_after(prev, expected, pkg.kill_lock.KILL_LOCK_PROGRESS_STORE, tid_kl)

    # ==================== 3. 在途 SQL 实时中断（abort & terminate） ====================

    def _run_live_blocking_copy_and_interrupt(self, *, via: str) -> None:
        pkg = self._pkg()
        audit = pkg.audit.AuditService(self.ctx.store)
        svc = pkg.service.ToolkitService(self.ctx)

        entered = threading.Event()
        interrupt_called = threading.Event()
        orig_open_writable = pkg.copy_date.open_writable_session
        wrapped_writable = _wrap_open_writable_with_blocking_dml(
            orig_open_writable,
            entered_event=entered,
            interrupt_called_event=interrupt_called,
        )
        task_id = f"live_abort_{via}_001"
        result_box: Dict[str, Any] = {}
        err_box: List[BaseException] = []

        self.ctx.task_progress.start(task_id, "copy_date_live_test")

        def _bg() -> None:
            try:
                with mock.patch.object(pkg.copy_date, "open_writable_session", side_effect=wrapped_writable):
                    result_box["res"] = svc.execute_copy_date(
                        {
                            "connection_id": "conn_demo_sqlite",
                            "selected_tables": ["main.fact_sales_ymd"],
                            "date_column": "biz_dt",
                            "source_date": "2026-03-01",
                            "target_date": "2026-03-02",
                        },
                        task_id=task_id,
                        cancel_check=lambda: self.ctx.task_progress.is_cancelled(task_id),
                    )
            except BaseException as exc:  # pragma: no cover
                err_box.append(exc)

        t = threading.Thread(target=_bg, daemon=True)
        t.start()
        self.assertTrue(entered.wait(timeout=5.0), msg="blocking query did not start in time")

        # 确认此时处于真实存活 RUNNING 状态，读取审计不会误收敛
        active_snaps = pkg.rl.ACTIVE_RUN_REGISTRY.snapshot(task_progress=self.ctx.task_progress)
        self.assertEqual(len(active_snaps), 1)
        live_run_id = active_snaps[0]["run_id"]
        live_get = self.client.get(f"/api/modules/toolkit/audit/runs/{live_run_id}").json()
        self.assertEqual(live_get["run"]["status"], "RUNNING")
        self.assertTrue(live_get["run"]["is_live"])

        # 发起中止端点调用
        if via == "abort":
            resp = self.client.post(f"/api/modules/toolkit/tasks/{task_id}/abort")
        else:
            resp = self.client.post(f"/api/modules/toolkit/audit/runs/{live_run_id}/terminate")
        self.assertEqual(resp.status_code, 200, msg=resp.text)
        self.assertTrue(resp.json()["ok"])

        # 验证 session.interrupt() 立即触发且线程迅速退出
        self.assertTrue(interrupt_called.wait(timeout=2.0), msg="session.interrupt() was not called")
        t.join(timeout=4.0)
        self.assertFalse(t.is_alive(), msg="background execution thread failed to exit promptly")
        self.assertEqual(err_box, [])

        # 验证审计主单收敛为 CANCELLED 且摘要合法，锁清空
        detail = audit.get_run_detail(live_run_id)
        self.assertEqual(detail["run"]["status"], "CANCELLED")
        self.assertTrue(detail["digest_valid"])
        prog = pkg.copy_date.LIVE_PROGRESS_STORE.get(task_id)
        self.assertIsNotNone(prog)
        self.assertEqual(prog["status"], "CANCELLED")
        self.assertEqual(pkg.db_session.TABLE_LOCK_REGISTRY.snapshot(), {})
        self.assertEqual(pkg.rl.ACTIVE_RUN_REGISTRY.snapshot(task_progress=self.ctx.task_progress), [])

        # 紧接着对同一张表再次执行真实 copy_date.execute 应立即成功
        follow_up = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_sales_ymd"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-02",
            },
        )
        self.assertEqual(follow_up.status_code, 200, msg=follow_up.text)
        self.assertEqual(follow_up.json()["status"], "SUCCESS")

    def test_live_abort_endpoint_interrupts_inflight_sql_and_unblocks_retry(self) -> None:
        self._run_live_blocking_copy_and_interrupt(via="abort")

    def test_live_terminate_endpoint_interrupts_inflight_sql_and_unblocks_retry(self) -> None:
        self._run_live_blocking_copy_and_interrupt(via="terminate")

    def test_managed_db_session_interrupt_covers_all_driver_families(self) -> None:
        pkg = self._pkg()
        ManagedDbSession = pkg.db_session.ManagedDbSession

        # 1. SQLite
        raw_sq = sqlite3.connect(":memory:", check_same_thread=False)
        try:
            sess_sq = ManagedDbSession(raw_sq, db_type="SQLITE", writable=True)
            self.assertTrue(sess_sq.interrupt())
            self.assertTrue(sess_sq.interrupted)
        finally:
            raw_sq.close()

        # 2. PostgreSQL / psycopg2 cancel()
        pg_cancelled = {"called": False}

        class _FakePgRaw:
            autocommit = True

            def cancel(self) -> None:
                pg_cancelled["called"] = True

            def cursor(self):
                raise NotImplementedError

        sess_pg = ManagedDbSession(_FakePgRaw(), db_type="POSTGRESQL", writable=True)
        self.assertTrue(sess_pg.interrupt())
        self.assertTrue(pg_cancelled["called"])

        # 3. Thrift socket shutdown/close
        sock_events: List[str] = []

        class _FakeSock:
            def shutdown(self, how: int) -> None:
                self.how = how
                sock_events.append(f"shutdown:{how == socket.SHUT_RDWR}")

            def close(self) -> None:
                sock_events.append("close")

        class _FakeThriftRaw:
            def __init__(self) -> None:
                self._sock = _FakeSock()

            def execute_query(self, *_a, **_kw):
                return ([], [])

        sess_th = ManagedDbSession(_FakeThriftRaw(), db_type="INCEPTOR", writable=True)
        self.assertTrue(sess_th.interrupt())
        self.assertIn("shutdown:True", sock_events)
        self.assertIn("close", sock_events)

        # 4. JDBC active cursor stmt.cancel()
        jdbc_events: List[str] = []

        class _FakeStmt:
            def cancel(self) -> None:
                jdbc_events.append("stmt.cancel")

        class _FakeJdbcCursor:
            _stmt = _FakeStmt()

            def close(self) -> None:
                jdbc_events.append("cur.close")

        class _FakeJdbcRaw:
            jconn = object()

            def cursor(self):
                return _FakeJdbcCursor()

        sess_jdbc = ManagedDbSession(_FakeJdbcRaw(), db_type="ORACLE", writable=True)
        sess_jdbc._active_cursor = _FakeJdbcCursor()
        self.assertTrue(sess_jdbc.interrupt())
        self.assertIn("stmt.cancel", jdbc_events)

    # ==================== 4. 取消中占锁等待、强制回收与防僵尸覆盖 ====================

    def test_cancelling_zombie_lock_wait_forced_reclaim_and_finalize_protection(self) -> None:
        pkg = self._pkg()
        audit = pkg.audit.AuditService(self.ctx.store)

        zombie_run_id = "RUN-ZOMBIE-CANCEL-001"
        zombie_task_id = "task-zombie-cancel-001"
        zombie_ready = threading.Event()
        release_zombie = threading.Event()
        zombie_finalize_returned: Dict[str, Any] = {}
        interrupt_hits = {"n": 0}

        class _StubbornSession:
            def interrupt(self) -> bool:
                interrupt_hits["n"] += 1
                return True

        def _zombie_worker() -> None:
            acquired = pkg.rl.acquire_table_locks_safely(
                self.ctx.store, "conn_demo_sqlite", ["main.fact_sales_ymd"], zombie_run_id
            )
            with pkg.rl.RunLifecycleGuard(
                store=self.ctx.store,
                run_id=zombie_run_id,
                task_id=zombie_task_id,
                tool_id="copy_date",
                connection_id="conn_demo_sqlite",
                tables=("main.fact_sales_ymd",),
                acquired_locks=acquired,
            ) as guard:
                audit.create_run(
                    run_id=zombie_run_id,
                    tool_id="copy_date",
                    tool_version="1.2.0",
                    connection_id="conn_demo_sqlite",
                    connection_name="demo",
                    db_type="SQLITE",
                    connection_target_snapshot="sqlite://demo",
                    params={"selected_tables": ["main.fact_sales_ymd"]},
                    options={},
                    task_id=zombie_task_id,
                )
                guard.handle.add_session(_StubbornSession())
                # 模拟已进入取消态但线程无响应的僵尸任务
                guard.handle.request_cancel(reason="用户取消但 SQL 拒绝退出", interrupt_sessions=False)
                zombie_ready.set()
                release_zombie.wait(timeout=10.0)
                # 僵尸稍后苏醒并尝试以 SUCCESS 覆盖已强收的审计主单
                zombie_finalize_returned["row"] = audit.finalize_run(
                    zombie_run_id,
                    status="SUCCESS",
                    matched_tables=1,
                    succeeded_tables=1,
                    report_text="ZOMBIE_CLOBBER_ATTEMPT",
                )
                guard.mark_finalized()

        zt = threading.Thread(target=_zombie_worker, daemon=True)
        zt.start()
        self.assertTrue(zombie_ready.wait(timeout=3.0))

        # 新任务对同表请求锁：应短暂等待 cancel_wait_sec 后强制回收僵尸锁并成功加锁
        t0 = time.monotonic()
        new_locks = pkg.rl.acquire_table_locks_safely(
            self.ctx.store,
            "conn_demo_sqlite",
            ["main.fact_sales_ymd"],
            "RUN-NEW-CLAIM-002",
            cancel_wait_sec=0.25,
        )
        elapsed = time.monotonic() - t0
        self.assertGreaterEqual(elapsed, 0.2, msg="should wait briefly for cancelling owner before forced reclaim")
        self.assertGreaterEqual(interrupt_hits["n"], 1, msg="should push interrupt to cancelling owner session")
        self.assertEqual(len(new_locks), 1)
        pkg.db_session.TABLE_LOCK_REGISTRY.release_many(new_locks, "RUN-NEW-CLAIM-002")

        # 此时僵尸审计记录已被收敛为 CANCELLED 且摘要合法
        reclaimed_det = audit.get_run_detail(zombie_run_id)
        self.assertEqual(reclaimed_det["run"]["status"], "CANCELLED")
        self.assertTrue(reclaimed_det["digest_valid"])
        orig_digest = reclaimed_det["run"]["audit_digest"]

        # 新任务直接跑 copy_date.execute 应成功
        exec_ok = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_sales_ymd"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-02",
            },
        )
        self.assertEqual(exec_ok.status_code, 200, msg=exec_ok.text)
        self.assertEqual(exec_ok.json()["status"], "SUCCESS")

        # 放行僵尸线程，验证滞后 finalize_run 绝不覆盖已收敛主单
        release_zombie.set()
        zt.join(timeout=3.0)
        self.assertFalse(zt.is_alive())
        after_det = audit.get_run_detail(zombie_run_id)
        self.assertEqual(after_det["run"]["status"], "CANCELLED")
        self.assertEqual(after_det["run"]["audit_digest"], orig_digest)
        self.assertNotIn("ZOMBIE_CLOBBER_ATTEMPT", after_det["run"]["report_text"])
        self.assertTrue(after_det["digest_valid"])
        self.assertEqual(zombie_finalize_returned["row"]["status"], "CANCELLED")

    # ==================== 5. 真正并发存活冲突 (409 TABLE_LOCK_CONFLICT) 与终止重试 ====================

    def test_true_live_concurrent_conflict_returns_409_and_terminate_unblocks_retry(self) -> None:
        pkg = self._pkg()
        svc = pkg.service.ToolkitService(self.ctx)

        entered = threading.Event()
        interrupt_called = threading.Event()
        allow_finish = threading.Event()
        orig_open_writable = pkg.copy_date.open_writable_session
        wrapped_writable = _wrap_open_writable_with_blocking_dml(
            orig_open_writable,
            entered_event=entered,
            interrupt_called_event=interrupt_called,
            allow_finish_event=allow_finish,
        )
        bg_errors: List[BaseException] = []

        def _first_run() -> None:
            try:
                with mock.patch.object(pkg.copy_date, "open_writable_session", side_effect=wrapped_writable):
                    svc.execute_copy_date(
                        {
                            "connection_id": "conn_demo_sqlite",
                            "selected_tables": ["main.fact_sales_ymd"],
                            "date_column": "biz_dt",
                            "source_date": "2026-03-01",
                            "target_date": "2026-03-02",
                        },
                        task_id="live_first_copy_001",
                    )
            except BaseException as exc:  # pragma: no cover
                bg_errors.append(exc)

        t1 = threading.Thread(target=_first_run, daemon=True)
        t1.start()
        self.assertTrue(entered.wait(timeout=5.0), msg="first live run did not enter blocking execute")

        snaps = pkg.rl.ACTIVE_RUN_REGISTRY.snapshot(task_progress=self.ctx.task_progress)
        self.assertEqual(len(snaps), 1)
        first_run_id = snaps[0]["run_id"]

        # 第二次同表 copy_date 请求 -> HTTP 409 TABLE_LOCK_CONFLICT
        c_resp = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute?task_id=conflict_task_002",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_sales_ymd"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-02",
            },
        )
        self.assertEqual(c_resp.status_code, 409, msg=c_resp.text)
        cj = c_resp.json()
        self.assertFalse(cj["ok"])
        self.assertEqual(cj["code"], "TABLE_LOCK_CONFLICT")
        self.assertEqual(cj["conflict_run_ids"], [first_run_id])
        self.assertIn("main.fact_sales_ymd", cj["locked_tables"])
        self.assertEqual(cj["locked_tables"]["main.fact_sales_ymd"], first_run_id)
        # 平台 task_progress 也被标记为 failed
        tp_snap = self.ctx.task_progress.get("conflict_task_002")
        self.assertIsNotNone(tp_snap)
        self.assertEqual(tp_snap["status"], "failed")

        # 顺带验证 ddl-sync/execute、kill-lock/execute、ddl-sync/backups/cleanup 的 409 结构化响应
        live_ddl_owner = "RUN-LIVE-DDL-999"
        pkg.rl.ACTIVE_RUN_REGISTRY.register(
            live_ddl_owner,
            task_id="task-live-ddl-999",
            tool_id="ddl_extract_restore",
            connection_id="conn_target_sqlite",
            tables=("main.ddl_src_tbl", "main.ddl_src_tbl_bak_20260301_120000"),
        )
        held_ddl = pkg.db_session.TABLE_LOCK_REGISTRY.acquire_many(
            "conn_target_sqlite",
            ["main.ddl_src_tbl", "main.ddl_src_tbl_bak_20260301_120000"],
            live_ddl_owner,
        )
        held_kl = pkg.db_session.TABLE_LOCK_REGISTRY.acquire_many(
            "conn_demo_sqlite",
            ["__kill_lock__:main.fact_sales_ymd"],
            live_ddl_owner,
        )
        try:
            ddl_c = self.client.post(
                "/api/modules/toolkit/tools/ddl-sync/execute",
                json={
                    "mode": "direct_sync",
                    "source_connection_id": "conn_demo_sqlite",
                    "target_connection_id": "conn_target_sqlite",
                    "selected_tables": ["main.ddl_src_tbl"],
                    "confirm_restore": True,
                },
            )
            self.assertEqual(ddl_c.status_code, 409)
            self.assertEqual(ddl_c.json()["code"], "TABLE_LOCK_CONFLICT")
            self.assertEqual(ddl_c.json()["conflict_run_ids"], [live_ddl_owner])

            clean_c = self.client.post(
                "/api/modules/toolkit/tools/ddl-sync/backups/cleanup",
                json={
                    "connection_id": "conn_target_sqlite",
                    "backup_tables": [{"schema_name": "main", "table_name": "ddl_src_tbl_bak_20260301_120000"}],
                    "confirm_drop": True,
                },
            )
            self.assertEqual(clean_c.status_code, 409)
            self.assertEqual(clean_c.json()["code"], "TABLE_LOCK_CONFLICT")
            self.assertEqual(clean_c.json()["conflict_run_ids"], [live_ddl_owner])

            kl_c = self.client.post(
                "/api/modules/toolkit/tools/kill-lock/execute",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "selected_tables": ["main.fact_sales_ymd"],
                    "options": {
                        "mode": "guard",
                        "quiet_seconds": 3,
                        "max_timeout_sec": 15,
                        "simulate_demo": True,
                    },
                },
            )
            self.assertEqual(kl_c.status_code, 409)
            self.assertEqual(kl_c.json()["code"], "TABLE_LOCK_CONFLICT")
            self.assertEqual(kl_c.json()["conflict_run_ids"], [live_ddl_owner])
        finally:
            pkg.db_session.TABLE_LOCK_REGISTRY.release_many(held_ddl, live_ddl_owner)
            pkg.db_session.TABLE_LOCK_REGISTRY.release_many(held_kl, live_ddl_owner)
            pkg.rl.ACTIVE_RUN_REGISTRY.unregister(live_ddl_owner)

        # 中止第一个活跃 copy_date 任务，随后重试 -> HTTP 200 SUCCESS
        term_resp = self.client.post(f"/api/modules/toolkit/audit/runs/{first_run_id}/terminate")
        self.assertEqual(term_resp.status_code, 200, msg=term_resp.text)
        t1.join(timeout=4.0)
        self.assertFalse(t1.is_alive())
        self.assertEqual(bg_errors, [])

        retry_resp = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_sales_ymd"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-02",
            },
        )
        self.assertEqual(retry_resp.status_code, 200, msg=retry_resp.text)
        self.assertEqual(retry_resp.json()["status"], "SUCCESS")

    # ==================== 6. 不可变审计账本与 Gate 2 强守卫 ====================

    def test_immutable_completed_audit_run_never_mutated_by_terminate_or_reconcile(self) -> None:
        pkg = self._pkg()
        audit = pkg.audit.AuditService(self.ctx.store)

        exec_resp = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_sales_ymd"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-02",
            },
        )
        self.assertEqual(exec_resp.status_code, 200)
        completed_run_id = exec_resp.json()["run_id"]
        before = self.client.get(f"/api/modules/toolkit/audit/runs/{completed_run_id}").json()
        self.assertEqual(before["run"]["status"], "SUCCESS")
        self.assertTrue(before["digest_valid"])

        # 对已完结 SUCCESS 批次调用 terminate 端点，绝不可篡改状态或摘要
        term = self.client.post(f"/api/modules/toolkit/audit/runs/{completed_run_id}/terminate")
        self.assertEqual(term.status_code, 200)
        term_data = term.json()
        self.assertTrue(term_data["ok"])
        self.assertFalse(term_data["reconciled"])
        self.assertEqual(term_data["status"], "SUCCESS")

        # 直接调用 AuditService.reconcile_running_run 亦返回 False
        self.assertFalse(audit.reconcile_running_run(completed_run_id, status="INTERRUPTED", error_message="tamper"))

        after = self.client.get(f"/api/modules/toolkit/audit/runs/{completed_run_id}").json()
        self.assertEqual(after["run"]["status"], "SUCCESS")
        self.assertEqual(after["run"]["audit_digest"], before["run"]["audit_digest"])
        self.assertEqual(after["run"]["finished_at"], before["run"]["finished_at"])
        self.assertEqual(after["run"]["error_message"], before["run"]["error_message"])
        self.assertTrue(after["digest_valid"])

    def test_router_gate2_compliance_and_no_audit_delete_or_put(self) -> None:
        router_mod = sys.modules["dataog_plugins.toolkit.router"]
        router = router_mod.router
        routes = [r for r in router.routes if hasattr(r, "endpoint")]
        self.assertGreaterEqual(len(routes), 20)

        found_terminate = False
        found_abort = False
        for route in routes:
            path = str(getattr(route, "path", ""))
            methods = {str(m).upper() for m in (getattr(route, "methods", None) or ())}
            if "/audit/" in path:
                self.assertNotIn("DELETE", methods, msg=f"Forbidden DELETE on audit route {path}")
                self.assertNotIn("PUT", methods, msg=f"Forbidden PUT on audit route {path}")
            if path.endswith("/audit/runs/{run_id}/terminate") and "POST" in methods:
                found_terminate = True
            if path.endswith("/tasks/{task_id}/abort") and "POST" in methods:
                found_abort = True

            # Gate 2: 每个端点必须注入 ctx: PlatformContext = Depends(get_platform_context) 且类型注解可解析
            fn = route.endpoint
            hints = typing.get_type_hints(fn, include_extras=True)
            self.assertIn("ctx", hints, msg=f"Endpoint {fn.__name__} missing ctx annotation")
            self.assertIn("return", hints, msg=f"Endpoint {fn.__name__} missing return annotation")

            import inspect

            sig = inspect.signature(fn)
            self.assertIn("ctx", sig.parameters, msg=f"Endpoint {fn.__name__} missing ctx parameter")
            default_val = sig.parameters["ctx"].default
            self.assertEqual(type(default_val), type(Depends(lambda: None)), msg=f"Endpoint {fn.__name__} ctx must use Depends(...)")

        self.assertTrue(found_terminate, msg="Missing POST /audit/runs/{run_id}/terminate")
        self.assertTrue(found_abort, msg="Missing POST /tasks/{task_id}/abort")

    def test_managed_session_thrift_async_kwargs_jdbc_timeout_and_statement_timeout_detection(self) -> None:
        pkg = self._pkg()
        ManagedDbSession = pkg.db_session.ManagedDbSession

        # 1) 升级态 InceptorThriftClient: fetch="none" 走 execute_statement 并透传 timeout_sec / cancel_event / progress_cb；interrupt() 优先走 thread-safe cancel()
        calls: List[Any] = []

        class _UpgradedThrift:
            def __init__(self) -> None:
                self.is_broken = False
                self.cancelled = False

            def execute_statement(self, sql: str, *, timeout_sec=None, cancel_event=None, progress_cb=None) -> None:
                calls.append(("stmt", sql, timeout_sec, cancel_event is not None, callable(progress_cb)))
                if callable(progress_cb):
                    progress_cb({"state": "RUNNING", "elapsed_sec": 3})

            def execute_query(self, sql: str, max_rows: int = 500, *, timeout_sec=None, cancel_event=None, progress_cb=None):
                calls.append(("query", sql, max_rows, timeout_sec, cancel_event is not None, callable(progress_cb)))
                return [(42,)]

            def cancel(self) -> None:
                self.cancelled = True

        hb_seen: List[Dict[str, Any]] = []
        ev = threading.Event()
        raw_up = _UpgradedThrift()
        sess_up = ManagedDbSession(
            raw_up,
            db_type="INCEPTOR",
            writable=True,
            timeout_sec=300,
            cancel_event=ev,
            progress_cb=lambda info: hb_seen.append(info),
        )
        sess_up.execute("INSERT INTO dw.t1 VALUES (1)")
        self.assertEqual(calls[0], ("stmt", "INSERT INTO dw.t1 VALUES (1)", 300, True, True))
        self.assertEqual(hb_seen, [{"state": "RUNNING", "elapsed_sec": 3}])
        val = sess_up.query_scalar("SELECT COUNT(1) FROM dw.t1")
        self.assertEqual(val, 42)
        self.assertEqual(calls[1], ("query", "SELECT COUNT(1) FROM dw.t1", 1, 300, True, True))
        self.assertTrue(sess_up.interrupt())
        self.assertTrue(raw_up.cancelled)

        # 2) 旧版 Thrift Mock（无 execute_statement 与额外 kwargs）平滑回退
        legacy_sqls: List[str] = []

        class _LegacyThrift:
            def execute_query(self, sql: str, max_rows: int = 500):
                _ = max_rows
                legacy_sqls.append(sql)
                return []

        sess_leg = ManagedDbSession(_LegacyThrift(), db_type="INCEPTOR", writable=True, timeout_sec=180)
        sess_leg.execute("DELETE FROM dw.t1 WHERE dt='20260302'")
        self.assertEqual(legacy_sqls, ["DELETE FROM dw.t1 WHERE dt='20260302'"])

        # 3) JDBC JdbcCursorAdapter 透传 timeout_sec
        jdbc_seen: List[Any] = []

        class _JdbcCur:
            description = None
            rowcount = 1

            def execute(self, sql: str, params=None, *, timeout_sec=None) -> None:
                jdbc_seen.append((sql, params, timeout_sec))

            def close(self) -> None:
                pass

        class _JdbcRaw:
            jconn = object()

            def cursor(self):
                return _JdbcCur()

        sess_j = ManagedDbSession(_JdbcRaw(), db_type="ORACLE", writable=True, timeout_sec=240)
        sess_j.execute("DELETE FROM t WHERE id = %s", (7,))
        self.assertEqual(jdbc_seen, [("DELETE FROM t WHERE id = ?", (7,), 240)])

        # 4) open_readonly_session / open_writable_session 特性探测 statement_timeout_sec
        seen_hub_kw: List[Dict[str, Any]] = []

        @contextlib.contextmanager
        def _upgraded_hub_session(cid: str, timeout_sec: int = 12, *, statement_timeout_sec=None):
            _ = cid
            seen_hub_kw.append({"timeout_sec": timeout_sec, "statement_timeout_sec": statement_timeout_sec})
            yield _UpgradedThrift()

        fake_ctx = types.SimpleNamespace(
            connection_hub=types.SimpleNamespace(
                require_profile=lambda cid: types.SimpleNamespace(db_type="INCEPTOR", name="inc", default_schema="dw"),
                session=_upgraded_hub_session,
                readonly_session=_upgraded_hub_session,
            )
        )
        with pkg.db_session.open_writable_session(fake_ctx, "c_inc", timeout_sec=600, cancel_event=ev) as ws:
            self.assertEqual(ws._timeout_sec, 600)
            self.assertIs(ws._cancel_event, ev)
        with pkg.db_session.open_readonly_session(fake_ctx, "c_inc", timeout_sec=180) as rs:
            self.assertEqual(rs._timeout_sec, 180)
        self.assertEqual(
            seen_hub_kw,
            [
                {"timeout_sec": 600, "statement_timeout_sec": 600},
                {"timeout_sec": 180, "statement_timeout_sec": 180},
            ],
        )


if __name__ == "__main__":
    unittest.main()
