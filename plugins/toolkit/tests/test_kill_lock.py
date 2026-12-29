"""表锁清场与会话守护 (rdam.kill_lock / dws_session_guard) 单元测试与 ASGI 端到端集成测试 (tests/test_kill_lock.py)."""

from __future__ import annotations

import contextlib
import os
import sys
import tempfile
import unittest
from typing import Any, Dict, List, Optional
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SDK_DIR = os.environ.get("DATAOG_SDK_DIR", "").strip() or os.path.join(_ROOT, ".dataog_sdk")
if _SDK_DIR not in sys.path:
    sys.path.insert(0, _SDK_DIR)

import dev_host

dev_host.install_dev_platform()
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from backend.dialects.base import (
    match_query_against_tables,
    validate_node_name,
    validate_pid,
)
from backend.dialects.dws import DwsDialectAdapter
from backend.dialects.postgresql import PostgresDialectAdapter
from backend.tools.kill_lock import (
    KillLockTool,
    filter_and_classify_sessions,
    parse_target_tables,
)


class _FakeManagedSession:
    """最小化模拟 ManagedDbSession，用于验证 DWS/PG 查杀逻辑与防假清场边界."""

    def __init__(self, *, scalar_fn: Any = None, probe_one_fn: Any = None, probe_all_fn: Any = None) -> None:
        self.autocommit_calls: List[bool] = []
        self.executed_sqls: List[str] = []
        self.reset_count = 0
        self._scalar_fn = scalar_fn
        self._probe_one_fn = probe_one_fn
        self._probe_all_fn = probe_all_fn

    def set_autocommit(self, enabled: bool, *, strict: bool = False) -> bool:
        _ = strict
        self.autocommit_calls.append(bool(enabled))
        return True

    def reset_idle_transaction(self) -> None:
        self.reset_count += 1

    def query_scalar(self, sql: str, params: Any = None, default: Any = None) -> Any:
        _ = (params, default)
        self.executed_sqls.append(sql)
        if self._scalar_fn:
            return self._scalar_fn(sql)
        return True

    def probe_one(self, sql: str, params: Any = None) -> Any:
        _ = params
        if self._probe_one_fn:
            return self._probe_one_fn(sql)
        return None

    def probe_all(self, sql: str, params: Any = None) -> Any:
        _ = params
        if self._probe_all_fn:
            return self._probe_all_fn(sql)
        return None

    def probe_scalar(self, sql: str, params: Any = None, default: Any = None) -> Any:
        _ = (sql, params)
        return default


class TestKillLockDialectsAndMatching(unittest.TestCase):
    def test_node_name_and_pid_injection_guards(self) -> None:
        self.assertEqual(validate_node_name("cn_5001"), "cn_5001")
        self.assertEqual(validate_pid(12345), 12345)
        self.assertEqual(validate_pid("9876543210"), 9876543210)

        for bad_cn in ("", "cn_5001; DROP TABLE t", "cn-5001", "123cn", "cn_5001) $$"):
            with self.assertRaises(ValueError, msg=f"Should reject CN {bad_cn!r}"):
                validate_node_name(bad_cn)

        for bad_pid in (0, -1, True, False, "123; DROP TABLE x", "abc", ""):
            with self.assertRaises(ValueError, msg=f"Should reject PID {bad_pid!r}"):
                validate_pid(bad_pid)

    def test_dws_and_pg_terminate_sql_generation(self) -> None:
        dws = DwsDialectAdapter(db_type="DWS")
        self.assertEqual(
            dws.build_terminate_sql(48201, mode="terminate", coorname="cn_5001"),
            "EXECUTE DIRECT ON (cn_5001) $$SELECT pg_terminate_backend(48201)$$",
        )
        self.assertEqual(
            dws.build_terminate_sql(48201, mode="cancel", coorname="cn_5002"),
            "EXECUTE DIRECT ON (cn_5002) $$SELECT pg_cancel_backend(48201)$$",
        )
        self.assertEqual(
            dws.build_terminate_sql(48201, mode="terminate", coorname=""),
            "SELECT pg_terminate_backend(48201)",
        )

        pg = PostgresDialectAdapter(db_type="POSTGRESQL")
        self.assertEqual(pg.build_terminate_sql(9001, mode="terminate"), "SELECT pg_terminate_backend(9001)")
        self.assertEqual(pg.build_terminate_sql(9001, mode="cancel"), "SELECT pg_cancel_backend(9001)")

    def test_word_boundary_vs_fuzzy_matching(self) -> None:
        targets = parse_target_tables(["rdam.t_order"], "")
        # 精准词边界：命中 rdam.t_order 与无 schema 的 t_order，但不误杀 t_order_bak 或 ods.t_order
        self.assertEqual(match_query_against_tables("SELECT * FROM rdam.t_order WHERE id = 1", targets), ["rdam.t_order"])
        self.assertEqual(match_query_against_tables('SELECT * FROM "t_order" LIMIT 10', targets), ["rdam.t_order"])
        self.assertEqual(match_query_against_tables("SELECT * FROM rdam.t_order_bak", targets), [])
        self.assertEqual(match_query_against_tables("SELECT * FROM ods.t_order", targets), [])

        # 模糊模式兼容原存储过程语义
        bare_targets = parse_target_tables([], "t_order")
        self.assertEqual(
            match_query_against_tables("SELECT * FROM rdam.t_order_bak", bare_targets, match_mode="fuzzy_ilike"),
            ["t_order"],
        )

    def test_dual_engine_catches_idle_in_tx_lock_and_ignores_lockfree_idle(self) -> None:
        dws = DwsDialectAdapter(db_type="DWS")
        targets = parse_target_tables(["rdam.fact_sales"], "")
        raw = [
            # idle in transaction 真实持锁（SQL 文本不含表名，必须被锁引擎捕获）
            {
                "session_key": "cn_5001:101",
                "coorname": "cn_5001",
                "pid": 101,
                "usename": "etl",
                "application_name": "kettle",
                "client_ip": "10.0.0.1",
                "state": "idle in transaction",
                "query": "SELECT 1",
                "short_query": "SELECT 1",
                "duration_sec": 60,
                "locks": [{"schema_name": "rdam", "table_name": "fact_sales", "fq_name": "rdam.fact_sales", "mode": "RowExclusiveLock", "granted": True}],
                "is_self": False,
                "is_same_db": True,
                "is_meta_query": False,
            },
            # 无锁 idle 连接（虽然 query 残留目标表名，默认应忽略防误杀）
            {
                "session_key": "cn_5002:102",
                "coorname": "cn_5002",
                "pid": 102,
                "usename": "pool",
                "application_name": "HikariCP",
                "client_ip": "10.0.0.2",
                "state": "idle",
                "query": "SELECT * FROM rdam.fact_sales",
                "short_query": "SELECT * FROM rdam.fact_sales",
                "duration_sec": 120,
                "locks": [],
                "is_self": False,
                "is_same_db": True,
                "is_meta_query": False,
            },
            # 自身连接（自动保护）
            {
                "session_key": "cn_5001:103",
                "coorname": "cn_5001",
                "pid": 103,
                "usename": "dba",
                "application_name": "Data.O.G",
                "client_ip": "127.0.0.1",
                "state": "active",
                "query": "SELECT * FROM rdam.fact_sales",
                "short_query": "SELECT * FROM rdam.fact_sales",
                "duration_sec": 1,
                "locks": [],
                "is_self": True,
                "is_same_db": True,
                "is_meta_query": False,
            },
        ]
        matched, stats = filter_and_classify_sessions(
            raw,
            targets,
            {"action_mode": "terminate", "match_mode": "word_boundary", "include_idle": False, "same_database_only": True},
            build_sql_fn=lambda pid, m, cn: dws.build_terminate_sql(pid, mode=m, coorname=cn),
        )
        self.assertEqual([m["pid"] for m in matched], [101])
        self.assertEqual(matched[0]["match_source"], "LOCK")
        self.assertTrue(matched[0]["is_holding_lock"])
        self.assertEqual(stats["ignored_idle"], 1)
        self.assertEqual(stats["ignored_self"], 1)

    def test_dws_terminate_session_distinguishes_killed_gone_and_permission_denied(self) -> None:
        dws = DwsDialectAdapter(db_type="DWS")
        s_ok = _FakeManagedSession(scalar_fn=lambda _sql: True)
        r1 = dws.terminate_session(s_ok, "101", mode="terminate", coorname="cn_5001")
        self.assertEqual(r1["status"], "KILLED")
        self.assertTrue(s_ok.autocommit_calls[0])

        s_gone = _FakeManagedSession(scalar_fn=lambda _sql: False)
        r2 = dws.terminate_session(s_gone, "102", mode="terminate", coorname="cn_5001")
        self.assertEqual(r2["status"], "GONE")

        def _raise_perm(_sql: str) -> Any:
            raise RuntimeError("ERROR: must be superuser or a member of the role whose process is being terminated")

        s_perm = _FakeManagedSession(scalar_fn=_raise_perm)
        r3 = dws.terminate_session(s_perm, "103", mode="terminate", coorname="cn_5001")
        self.assertEqual(r3["status"], "FAILED")
        self.assertEqual(r3["error_kind"], "permission_denied")
        self.assertEqual(s_perm.reset_count, 1)


class TestKillLockGuardEngineEdgeCases(unittest.TestCase):
    def _make_dws_ctx(self, data_dir: str) -> Any:
        app = dev_host.create_dev_app(_ROOT, data_dir=data_dir)
        ctx = app.state.platform_ctx
        fake_prof = type(
            "FakeDwsProfile",
            (),
            {
                "connection_id": "conn_mock_dws",
                "name": "Mock DWS 生产集群",
                "db_type": "DWS",
                "host": "10.0.0.10",
                "port": 8000,
                "dbname": "dws_prod",
                "default_schema": "rdam",
                "sqlite_path": "",
            },
        )()
        orig_require = ctx.connection_hub.require_profile

        def _patched_require(cid: str) -> Any:
            if cid == "conn_mock_dws":
                return fake_prof
            return orig_require(cid)

        ctx.connection_hub.require_profile = _patched_require
        return ctx

    def test_guard_permission_denied_never_falsely_reports_released(self) -> None:
        """核心防回归：原存储过程在权限报错时会错误把静默秒数累加至 10 并谎报释放，系统必须熔断报错."""
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._make_dws_ctx(tmp)
            tool = KillLockTool()

            stubborn_session = {
                "session_key": "cn_5001:9999",
                "coorname": "cn_5001",
                "pid": 9999,
                "datname": "dws_prod",
                "usename": "rdsadmin",
                "application_name": "sys_job",
                "client_ip": "10.1.1.1",
                "state": "active",
                "waiting": False,
                "query_sec": 30,
                "xact_sec": 30,
                "duration_sec": 30,
                "query": "ALTER TABLE rdam.t_order ADD COLUMN x INT",
                "short_query": "ALTER TABLE rdam.t_order ADD COLUMN x INT",
                "locks": [{"schema_name": "rdam", "table_name": "t_order", "fq_name": "rdam.t_order", "mode": "AccessExclusiveLock", "granted": True}],
                "blocking_pids": [],
                "is_self": False,
                "is_same_db": True,
                "is_meta_query": False,
                "lock_source": "pgxc_locks",
            }

            @contextlib.contextmanager
            def _fake_open_writable(*_args: Any, **_kwargs: Any) -> Any:
                yield _FakeManagedSession()

            with mock.patch("backend.tools.kill_lock.open_writable_session", _fake_open_writable), mock.patch.object(
                DwsDialectAdapter, "list_active_sessions", return_value=[stubborn_session]
            ), mock.patch.object(
                DwsDialectAdapter,
                "terminate_session",
                return_value={
                    "ok": False,
                    "status": "FAILED",
                    "signaled": False,
                    "executed_sql": "EXECUTE DIRECT ON (cn_5001) $$SELECT pg_terminate_backend(9999)$$",
                    "error": "must be superuser to terminate superuser process",
                    "error_kind": "permission_denied",
                    "elapsed_ms": 5,
                },
            ):
                res = tool.execute(
                    ctx,
                    {
                        "connection_id": "conn_mock_dws",
                        "selected_tables": ["rdam.t_order"],
                        "options": {
                            "mode": "guard",
                            "quiet_seconds": 3,
                            "max_timeout_sec": 30,
                            "poll_interval_sec": 0.05,
                        },
                    },
                    task_id="test_perm_fail",
                )

            self.assertEqual(res["status"], "FAILED")
            self.assertFalse(res["released"])
            self.assertEqual(res["summary"]["quiet_sec"], 0)
            self.assertEqual(len(res["unkillable_sessions"]), 1)
            self.assertIn("无权限终结", res["error"])

    def test_guard_rejects_empty_target_tables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._make_dws_ctx(tmp)
            tool = KillLockTool()
            with self.assertRaises(ValueError):
                tool.plan(
                    ctx,
                    {
                        "connection_id": "conn_mock_dws",
                        "selected_tables": [],
                        "table_patterns": "",
                        "options": {"mode": "guard"},
                    },
                )

    def test_guard_cancel_exits_promptly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._make_dws_ctx(tmp)
            tool = KillLockTool()
            ticks = {"n": 0}

            def _cancel_after_two() -> bool:
                ticks["n"] += 1
                return ticks["n"] >= 3

            res = tool.execute(
                ctx,
                {
                    "connection_id": "conn_demo_sqlite",
                    "selected_tables": ["rdam.fact_sales"],
                    "options": {
                        "mode": "guard",
                        "quiet_seconds": 10,
                        "max_timeout_sec": 60,
                        "poll_interval_sec": 0.05,
                        "simulate_demo": True,
                    },
                },
                task_id="test_cancel_guard",
                cancel_check=_cancel_after_two,
            )
            self.assertEqual(res["status"], "CANCELLED")
            self.assertTrue(res["audit_digest"])


class TestKillLockAsgiEndToEnd(unittest.TestCase):
    def test_scan_guard_single_audit_export_ai_and_presets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = dev_host.create_dev_app(_ROOT, data_dir=tmp)
            client = dev_host.DevTestClient(app)

            # 1. 未开启仿真演练时，SQLite 明确提示 supported=False
            r_unsup = client.post(
                "/api/modules/toolkit/tools/kill-lock/scan",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "selected_tables": ["rdam.fact_sales"],
                    "options": {"mode": "guard", "simulate_demo": False},
                },
            )
            self.assertEqual(r_unsup.status_code, 200)
            self.assertFalse(r_unsup.json()["supported"])

            # 2. 开启仿真演练扫描：命中 3 个阻塞会话（含 1 个 idle in transaction 真实持锁），忽略 1 个无锁 idle 和 1 个自身连接
            r_scan = client.post(
                "/api/modules/toolkit/tools/kill-lock/scan",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "selected_tables": ["rdam.fact_sales"],
                    "options": {"mode": "guard", "simulate_demo": True},
                },
            )
            self.assertEqual(r_scan.status_code, 200)
            scan_data = r_scan.json()
            self.assertTrue(scan_data["ok"])
            self.assertTrue(scan_data["simulated"])
            self.assertEqual(scan_data["summary"]["matched"], 3)
            self.assertEqual(scan_data["summary"]["holding_lock"], 2)
            self.assertEqual(scan_data["summary"]["ignored_idle"], 1)
            self.assertEqual(scan_data["summary"]["ignored_self"], 1)

            # 3. 执行持续守护清场（快速 0.05s 轮询，quiet=4s，完整触发第 4 轮新闯入重置与最终清场释放）
            r_guard = client.post(
                "/api/modules/toolkit/tools/kill-lock/execute?task_id=kl_e2e_guard_1",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "selected_tables": ["rdam.fact_sales"],
                    "options": {
                        "mode": "guard",
                        "quiet_seconds": 4,
                        "max_timeout_sec": 30,
                        "poll_interval_sec": 0.05,
                        "simulate_demo": True,
                    },
                },
            )
            self.assertEqual(r_guard.status_code, 200)
            guard_data = r_guard.json()
            self.assertEqual(guard_data["status"], "SUCCESS")
            self.assertTrue(guard_data["released"])
            # 初始 3 个 + 第 4 轮动态闯入 1 个 = 4 个进程终结
            self.assertEqual(guard_data["summary"]["total_killed"], 4)
            self.assertEqual(guard_data["summary"]["reset_count"], 1)
            self.assertIn("EXECUTE DIRECT ON (cn_5001) $$SELECT pg_terminate_backend(48201)$$", guard_data["report_text"])

            # 验证进度缓存可查
            r_prog = client.get("/api/modules/toolkit/tools/kill-lock/progress/kl_e2e_guard_1")
            self.assertEqual(r_prog.status_code, 200)
            self.assertTrue(r_prog.json()["found"])
            self.assertEqual(r_prog.json()["progress"]["total_killed"], 4)

            # 验证不可变审计账本、SHA-256 与多格式导出
            run_id = guard_data["run_id"]
            r_detail = client.get(f"/api/modules/toolkit/audit/runs/{run_id}")
            self.assertEqual(r_detail.status_code, 200)
            detail = r_detail.json()
            self.assertTrue(detail["digest_valid"])
            self.assertEqual(detail["run"]["tool_id"], "dws_session_guard")
            self.assertEqual(len(detail["items"]), 4)

            for fmt in ("xlsx", "csv", "json", "txt"):
                r_exp = client.get(f"/api/modules/toolkit/audit/runs/{run_id}/export?fmt={fmt}")
                self.assertEqual(r_exp.status_code, 200, msg=f"Export failed for {fmt}")
                self.assertGreater(len(r_exp.content), 20)

            # 4. 单次精准查杀模式（空表全库扫描 + 勾选单个会话）
            r_single_scan = client.post(
                "/api/modules/toolkit/tools/kill-lock/scan",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "selected_tables": [],
                    "table_patterns": "",
                    "options": {"mode": "single", "simulate_demo": True},
                },
            )
            self.assertEqual(r_single_scan.status_code, 200)
            first_sess = r_single_scan.json()["sessions"][0]

            r_single_exec = client.post(
                "/api/modules/toolkit/tools/kill-lock/execute",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "selected_tables": [],
                    "selected_sessions": [
                        {
                            "coorname": first_sess["coorname"],
                            "pid": first_sess["pid"],
                            "usename": first_sess["usename"],
                            "client_ip": first_sess["client_ip"],
                            "state": first_sess["state"],
                            "short_query": first_sess["short_query"],
                            "query": first_sess["query"],
                        }
                    ],
                    "options": {"mode": "single", "action_mode": "cancel", "simulate_demo": True},
                },
            )
            self.assertEqual(r_single_exec.status_code, 200)
            self.assertEqual(r_single_exec.json()["status"], "SUCCESS")
            self.assertEqual(r_single_exec.json()["summary"]["total_killed"], 1)
            self.assertIn("pg_cancel_backend", r_single_exec.json()["report_text"])

            # 5. 工作区模板 CRUD (tool_id='dws_session_guard')
            r_psave = client.post(
                "/api/modules/toolkit/presets",
                json={
                    "tool_id": "dws_session_guard",
                    "name": "核心事实表清锁模板",
                    "connection_id": "conn_demo_sqlite",
                    "config": {"selected_tables": ["rdam.fact_sales"], "options": {"quiet_seconds": 15}},
                },
            )
            self.assertEqual(r_psave.status_code, 200)
            r_plist = client.get("/api/modules/toolkit/presets?tool_id=dws_session_guard")
            self.assertEqual(len(r_plist.json()["items"]), 1)


class TestKillLockInceptorHardening(unittest.TestCase):
    """星环 Inceptor/ArgoDB 表锁诊断与事务/查询清场单测 + DWS 非回归检查."""

    def _make_inceptor_app(self, data_dir: str) -> Any:
        app = dev_host.create_dev_app(_ROOT, data_dir=data_dir)
        ctx = app.state.platform_ctx
        fake_prof = type(
            "FakeInceptorProfile",
            (),
            {
                "connection_id": "conn_mock_inceptor",
                "name": "Mock Inceptor 生产集群",
                "db_type": "INCEPTOR",
                "host": "10.0.8.10",
                "port": 10000,
                "dbname": "brsk",
                "default_schema": "brsk",
                "sqlite_path": "",
            },
        )()
        orig_require = ctx.connection_hub.require_profile

        def _patched_require(cid: str) -> Any:
            if cid == "conn_mock_inceptor":
                return fake_prof
            return orig_require(cid)

        ctx.connection_hub.require_profile = _patched_require
        return app, ctx

    def test_inceptor_scan_single_and_guard_lifecycle(self) -> None:
        from backend.dialects.inceptor import InceptorDialectAdapter

        with tempfile.TemporaryDirectory() as tmp:
            app, ctx = self._make_inceptor_app(tmp)
            client = dev_host.DevTestClient(app)

            blockers_state = {
                "items": [
                    {
                        "pid": 0,
                        "target_id": "10086",
                        "target_kind": "txn",
                        "can_terminate": True,
                        "node_name": "Inceptor-HS2",
                        "lock_mode": "SHARED_WRITE",
                        "state": "OPEN",
                        "username": "etl_user",
                        "client_addr": "10.0.8.21",
                        "query_text": "INSERT INTO brsk.fact_tx SELECT ...",
                        "duration_sec": 45,
                        "wait_status": "ACQUIRED",
                        "schema_name": "brsk",
                        "table_name": "fact_tx",
                    },
                    {
                        "pid": 0,
                        "target_id": "q_20261229_abc123",
                        "target_kind": "query",
                        "can_terminate": True,
                        "node_name": "Inceptor-HS2",
                        "lock_mode": "",
                        "state": "RUNNING",
                        "username": "bi_user",
                        "client_addr": "10.0.8.22",
                        "query_text": "SELECT COUNT(1) FROM brsk.fact_tx",
                        "duration_sec": 20,
                        "wait_status": "",
                        "schema_name": "brsk",
                        "table_name": "fact_tx",
                    },
                    {
                        "pid": 0,
                        "target_id": "",
                        "target_kind": "lock",
                        "can_terminate": False,
                        "node_name": "ZooKeeper",
                        "lock_mode": "EXCLUSIVE",
                        "state": "ACQUIRED",
                        "username": "unknown",
                        "client_addr": "-",
                        "query_text": "",
                        "duration_sec": 120,
                        "wait_status": "ACQUIRED",
                        "schema_name": "brsk",
                        "table_name": "fact_tx",
                    },
                ]
            }
            term_calls: List[Dict[str, Any]] = []

            def _fake_list_blockers(
                _self: Any, _sess: Any, schema_name: str = "", table_name: str = "", options: Any = None
            ) -> List[Dict[str, Any]]:
                _ = (schema_name, table_name, options)
                return [dict(x) for x in blockers_state["items"]]

            def _fake_terminate(
                _self: Any,
                _sess: Any,
                pid: Any,
                *,
                node_name: str = "",
                cancel_only: bool = False,
                target_id: str = "",
                target_kind: str = "",
            ) -> Dict[str, Any]:
                term_calls.append(
                    {
                        "pid": pid,
                        "node_name": node_name,
                        "cancel_only": cancel_only,
                        "target_id": target_id,
                        "target_kind": target_kind,
                    }
                )
                if target_kind == "txn":
                    sql = f"ABORT TRANSACTIONS {target_id}"
                else:
                    sql = f"KILL QUERY '{target_id}'"
                blockers_state["items"] = [
                    x for x in blockers_state["items"] if str(x.get("target_id") or "") != str(target_id)
                ]
                return {
                    "ok": True,
                    "status": "KILLED",
                    "signaled": True,
                    "executed_sql": sql,
                    "error": "",
                    "error_kind": "",
                    "elapsed_ms": 15,
                }

            @contextlib.contextmanager
            def _fake_sess(*_args: Any, **_kwargs: Any) -> Any:
                yield _FakeManagedSession()

            # dev_host 可能以 dataog_plugins.toolkit.* 加载模块，同时对两套命名空间打桩确保 ASGI 命中
            kl_modules = [
                m
                for k, m in list(sys.modules.items())
                if k == "backend.tools.kill_lock" or k.endswith(".tools.kill_lock")
            ]
            inc_classes = []
            for k, m in list(sys.modules.items()):
                if k == "backend.dialects.inceptor" or k.endswith(".dialects.inceptor"):
                    cls = getattr(m, "InceptorDialectAdapter", None)
                    if cls is not None and cls not in inc_classes:
                        inc_classes.append(cls)
            if InceptorDialectAdapter not in inc_classes:
                inc_classes.append(InceptorDialectAdapter)

            with contextlib.ExitStack() as stack:
                for kl_m in kl_modules:
                    stack.enter_context(mock.patch.object(kl_m, "open_readonly_session", _fake_sess))
                    stack.enter_context(mock.patch.object(kl_m, "open_writable_session", _fake_sess))
                for inc_cls in inc_classes:
                    stack.enter_context(
                        mock.patch.object(inc_cls, "list_blocking_sessions", _fake_list_blockers, create=True)
                    )
                    stack.enter_context(
                        mock.patch.object(inc_cls, "terminate_session", _fake_terminate, create=True)
                    )
                # 1. Scan returns session_kill_mode="inceptor_lock_txn" with txn/query/lock normalized
                r_scan = client.post(
                    "/api/modules/toolkit/tools/kill-lock/scan",
                    json={
                        "connection_id": "conn_mock_inceptor",
                        "selected_tables": ["brsk.fact_tx"],
                        "options": {"mode": "single"},
                    },
                )
                self.assertEqual(r_scan.status_code, 200)
                sd = r_scan.json()
                self.assertTrue(sd["ok"])
                self.assertEqual(sd["session_kill_mode"], "inceptor_lock_txn")
                self.assertEqual(sd["summary"]["matched"], 3)
                self.assertEqual(sd["summary"]["terminable"], 2)
                self.assertEqual(sd["summary"]["diagnostic_only"], 1)
                self.assertTrue(any("UNLOCK TABLE" in w for w in sd["warnings"]))

                # 2. Single execute with pid=0 + target_id/target_kind; diagnostic lock skipped cleanly (no UNLOCK TABLE)
                r_single = client.post(
                    "/api/modules/toolkit/tools/kill-lock/execute",
                    json={
                        "connection_id": "conn_mock_inceptor",
                        "selected_tables": ["brsk.fact_tx"],
                        "selected_sessions": [
                            {
                                "pid": 0,
                                "target_id": "10086",
                                "target_kind": "txn",
                                "coorname": "Inceptor-HS2",
                                "usename": "etl_user",
                            },
                            {
                                "pid": 0,
                                "target_id": "q_20261229_abc123",
                                "target_kind": "query",
                                "coorname": "Inceptor-HS2",
                                "usename": "bi_user",
                            },
                            {
                                "pid": 0,
                                "target_id": "",
                                "target_kind": "lock",
                                "coorname": "ZooKeeper",
                                "usename": "unknown",
                            },
                        ],
                        "options": {"mode": "single"},
                    },
                )
                self.assertEqual(r_single.status_code, 200)
                se = r_single.json()
                self.assertEqual(se["session_kill_mode"], "inceptor_lock_txn")
                self.assertEqual(se["status"], "SUCCESS")
                self.assertEqual(se["summary"]["total_killed"], 2)
                self.assertEqual(se["summary"]["total_failed"], 0)
                self.assertEqual(se["summary"]["total_diagnostic"], 1)
                self.assertEqual(len(term_calls), 2)
                self.assertEqual({c["target_kind"] for c in term_calls}, {"txn", "query"})
                self.assertNotIn("pg_terminate_backend", se["report_text"])

                # 3. Guard mode when ONLY diagnostic-only lock remains -> exits gracefully with released=False
                r_guard_diag = client.post(
                    "/api/modules/toolkit/tools/kill-lock/execute",
                    json={
                        "connection_id": "conn_mock_inceptor",
                        "selected_tables": ["brsk.fact_tx"],
                        "options": {
                            "mode": "guard",
                            "quiet_seconds": 3,
                            "max_timeout_sec": 20,
                            "poll_interval_sec": 0.05,
                        },
                    },
                )
                self.assertEqual(r_guard_diag.status_code, 200)
                gd = r_guard_diag.json()
                self.assertFalse(gd["released"])
                self.assertEqual(gd["status"], "SKIPPED")
                self.assertEqual(len(gd["unkillable_sessions"]), 1)

                # 4. Guard mode with terminable txn that clears -> reaches quiet countdown -> released=True
                blockers_state["items"] = [
                    {
                        "pid": 0,
                        "target_id": "20001",
                        "target_kind": "txn",
                        "can_terminate": True,
                        "node_name": "Inceptor-HS2",
                        "lock_mode": "EXCLUSIVE",
                        "state": "OPEN",
                        "username": "etl_user",
                        "client_addr": "10.0.8.21",
                        "query_text": "DELETE FROM brsk.fact_tx",
                        "duration_sec": 12,
                        "wait_status": "ACQUIRED",
                        "schema_name": "brsk",
                        "table_name": "fact_tx",
                    }
                ]
                r_guard_ok = client.post(
                    "/api/modules/toolkit/tools/kill-lock/execute",
                    json={
                        "connection_id": "conn_mock_inceptor",
                        "selected_tables": ["brsk.fact_tx"],
                        "options": {
                            "mode": "guard",
                            "quiet_seconds": 3,
                            "max_timeout_sec": 20,
                            "poll_interval_sec": 0.05,
                        },
                    },
                )
                self.assertEqual(r_guard_ok.status_code, 200)
                go = r_guard_ok.json()
                self.assertEqual(go["status"], "SUCCESS")
                self.assertTrue(go["released"])
                self.assertEqual(go["summary"]["total_killed"], 1)

    def test_inceptor_real_dialect_show_locks_txns_and_abort_e2e(self) -> None:
        """端到端直连真实 InceptorDialectAdapter.list_blocking_sessions & terminate_session（仅模拟 Thrift 客户端）."""

        class _FakeInceptorLockThrift:
            def __init__(self) -> None:
                self.aborted: List[str] = []
                self.executed: List[str] = []

            def execute_query(self, sql: str, max_rows: int = 0) -> List[List[Any]]:
                _ = max_rows
                s = sql.strip().rstrip(";").strip()
                self.executed.append(s)
                up = s.upper()
                if up == "SELECT VERSION()":
                    return [["Transwarp Inceptor 9.3.2"]]
                if up.startswith("SHOW LOCKS"):
                    if "77889" in self.aborted:
                        return []
                    return [
                        ["lockid", "database", "table", "partition", "state", "type", "transaction_id", "last_heartbeat", "acquired_at", "user", "hostname", "agent_info"],
                        ["101.1", "brsk", "fact_tx", "", "ACQUIRED", "SHARED_WRITE", "77889", "0", "0", "etl_batch", "10.0.8.50", "INSERT INTO brsk.fact_tx"],
                    ]
                if up.startswith("SHOW TRANSACTIONS"):
                    if "77889" in self.aborted:
                        return []
                    return [
                        ["txnid", "state", "started_time", "last_heartbeat", "user", "hostname"],
                        ["77889", "OPEN", "0", "0", "etl_batch", "10.0.8.50"],
                    ]
                if up.startswith("ABORT TRANSACTIONS"):
                    txid = s.split()[-1]
                    self.aborted.append(txid)
                    return []
                return []

            def close(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as tmp:
            app, ctx = self._make_inceptor_app(tmp)
            client = dev_host.DevTestClient(app)
            fake_cli = _FakeInceptorLockThrift()

            @contextlib.contextmanager
            def _open_inc(cid: str, timeout_sec: int = 60, **_kw: Any):
                _ = (cid, timeout_sec)
                yield fake_cli

            ctx.connection_hub.readonly_session = _open_inc
            ctx.connection_hub.session = _open_inc

            r_scan = client.post(
                "/api/modules/toolkit/tools/kill-lock/scan",
                json={
                    "connection_id": "conn_mock_inceptor",
                    "selected_tables": ["brsk.fact_tx"],
                    "options": {"mode": "guard"},
                },
            )
            self.assertEqual(r_scan.status_code, 200)
            sd = r_scan.json()
            self.assertEqual(sd["session_kill_mode"], "inceptor_lock_txn")
            self.assertGreaterEqual(sd["summary"]["terminable"], 1)
            self.assertTrue(any(s["target_id"] == "77889" and s["target_kind"] == "txn" for s in sd["sessions"]))

            r_exec = client.post(
                "/api/modules/toolkit/tools/kill-lock/execute",
                json={
                    "connection_id": "conn_mock_inceptor",
                    "selected_tables": ["brsk.fact_tx"],
                    "options": {
                        "mode": "guard",
                        "quiet_seconds": 3,
                        "max_timeout_sec": 15,
                        "poll_interval_sec": 0.05,
                    },
                },
            )
            self.assertEqual(r_exec.status_code, 200)
            ed = r_exec.json()
            self.assertEqual(ed["status"], "SUCCESS")
            self.assertTrue(ed["released"])
            self.assertIn("77889", fake_cli.aborted)
            self.assertTrue(any("ABORT TRANSACTIONS 77889" in q for q in fake_cli.executed))


if __name__ == "__main__":
    unittest.main()
