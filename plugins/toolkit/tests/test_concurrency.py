"""多线程并发执行底座、CopyDateTool 与 DdlSyncTool 并发正确性测试 (tests/test_concurrency.py)."""

from __future__ import annotations

import contextlib
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SDK_DIR = os.environ.get("DATAOG_SDK_DIR", "").strip() or os.path.join(_ROOT, ".dataog_sdk")
if _SDK_DIR not in sys.path:
    sys.path.insert(0, _SDK_DIR)

import dev_host

dev_host.install_dev_platform()
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from backend.audit import AuditService
from backend.concurrency import (
    DEFAULT_CONCURRENCY,
    MAX_CONCURRENCY,
    MIN_CONCURRENCY,
    ensure_jvm_thread_attached,
    normalize_concurrency,
    resolve_effective_concurrency,
    run_parallel_with_sessions,
    should_stop,
)
from backend.schemas import CopyDateOptionsPayload, DdlSyncOptionsPayload
from backend.service import ToolkitService
from backend.tools.copy_date import LIVE_PROGRESS_STORE
from backend.tools.ddl_sync import DDL_SYNC_PROGRESS_STORE, DdlSyncTool


# ==================== 并发测试用线程安全多会话模拟 PG 引擎 ====================


class _FakePgCursor:
    def __init__(self, conn: "_FakePgConn") -> None:
        self._conn = conn
        self.description: Optional[List[Tuple[str, ...]]] = None
        self.rowcount: int = -1
        self._rows: List[Tuple[Any, ...]] = []
        self._idx: int = 0

    def execute(self, sql: str, params: Optional[Sequence[Any]] = None) -> None:
        cols, rows, rc = self._conn._dispatch(sql, params)
        self.description = [(c,) for c in cols] if cols else None
        self._rows = list(rows)
        self.rowcount = rc
        self._idx = 0

    def fetchone(self) -> Optional[Tuple[Any, ...]]:
        if self._idx < len(self._rows):
            row = self._rows[self._idx]
            self._idx += 1
            return row
        return None

    def fetchall(self) -> List[Tuple[Any, ...]]:
        rem = self._rows[self._idx :]
        self._idx = len(self._rows)
        return rem

    def close(self) -> None:
        pass


class _FakePgConn:
    """带独立事务缓冲区（支持 BEGIN/COMMIT/ROLLBACK）的线程安全伪 PG 连接."""

    def __init__(self, handler: Callable[["_FakePgConn", str, Optional[Sequence[Any]]], Tuple[List[str], List[Tuple[Any, ...]], int]], *, sid: int) -> None:
        self._handler = handler
        self.sid = sid
        self.autocommit = True
        self.staged_ops: List[Callable[[], None]] = []
        self.closed = False

    def cursor(self) -> _FakePgCursor:
        return _FakePgCursor(self)

    def _dispatch(self, sql: str, params: Optional[Sequence[Any]]) -> Tuple[List[str], List[Tuple[Any, ...]], int]:
        return self._handler(self, sql, params)

    def commit(self) -> None:
        ops = list(self.staged_ops)
        self.staged_ops.clear()
        for fn in ops:
            fn()

    def rollback(self) -> None:
        self.staged_ops.clear()

    def close(self) -> None:
        self.staged_ops.clear()
        self.closed = True


class _FakeCopyDatePgCluster:
    """线程安全多会话伪 PG 库，支持 CopyDateTool 并发 plan()/execute()、事务提交/回滚与 Barrier 验证."""

    def __init__(self, initial_tables: Dict[str, Dict[str, List[Tuple[str, int]]]]) -> None:
        # table_name -> {biz_dt -> [(order_id, amt), ...]}
        self.lock = threading.Lock()
        self.tables: Dict[str, Dict[str, List[Tuple[str, int]]]] = {
            t: {d: list(rows) for d, rows in dmap.items()} for t, dmap in initial_tables.items()
        }
        self.table_oids: Dict[str, int] = {t: 100 + i for i, t in enumerate(initial_tables.keys())}
        self.oid_to_table: Dict[int, str] = {v: k for k, v in self.table_oids.items()}
        self.ro_sessions_opened = 0
        self.rw_sessions_opened = 0
        self.rw_session_threads: Dict[int, set[int]] = {}
        self.inspect_barrier: Optional[threading.Barrier] = None
        self.inspect_barrier_tables: set[str] = set()
        self.insert_barrier: Optional[threading.Barrier] = None
        self.insert_barrier_tables: set[str] = set()
        self.insert_delays: Dict[str, float] = {}
        self.fail_on_insert: Dict[str, str] = {}
        self.on_insert_hook: Optional[Callable[[str, str], None]] = None
        self.on_barrier_passed: Optional[Callable[[], None]] = None
        self._barrier_fired: set[str] = set()

    def open_ro(self) -> _FakePgConn:
        with self.lock:
            self.ro_sessions_opened += 1
            sid = self.ro_sessions_opened
        return _FakePgConn(self._handle_sql, sid=sid)

    def open_rw(self) -> _FakePgConn:
        with self.lock:
            self.rw_sessions_opened += 1
            sid = self.rw_sessions_opened
            self.rw_session_threads[sid] = set()
        return _FakePgConn(self._handle_sql, sid=sid)

    def _handle_sql(
        self,
        conn: _FakePgConn,
        sql: str,
        params: Optional[Sequence[Any]],
    ) -> Tuple[List[str], List[Tuple[Any, ...]], int]:
        with self.lock:
            if conn.sid in self.rw_session_threads:
                self.rw_session_threads[conn.sid].add(threading.get_ident())

        s = " ".join(sql.strip().split())
        low = s.lower()

        if low == "select version()":
            return ["version"], [("PostgreSQL 16.2",)], 1
        if low == "select current_schema()":
            return ["current_schema"], [("rdam",)], 1
        if "from pg_catalog.pg_class c" in low and "relkind in" in low:
            with self.lock:
                rows = [("rdam", t, "r") for t in sorted(self.tables.keys())]
            return ["nspname", "relname", "relkind"], rows, len(rows)
        if "select c.oid, c.relkind from pg_class c" in low:
            tbl = str(params[1]) if params and len(params) >= 2 else ""
            with self.lock:
                oid = self.table_oids.get(tbl)
            return (["oid", "relkind"], [(oid, "r")], 1) if oid else (["oid", "relkind"], [], 0)
        if "from pg_attribute a join pg_class c" in low:
            return ["one"], [(1,)], 1
        if "select a.attnum, a.attname" in low:
            oid = int(params[0]) if params else 0
            tbl = self.oid_to_table.get(oid, "")
            if self.inspect_barrier is not None and tbl in self.inspect_barrier_tables:
                self.inspect_barrier.wait()
            if tbl in self.insert_delays and self.inspect_barrier is not None:
                time.sleep(self.insert_delays[tbl])
            rows = [
                (1, "biz_dt", "character(8)", True, "", ""),
                (2, "order_id", "text", True, "", ""),
                (3, "amt", "integer", False, "", ""),
            ]
            return ["attnum", "attname", "typ", "nn", "gen", "ident"], rows, len(rows)
        if "from pg_constraint" in low:
            return ["conname", "contype", "conkey"], [("pk_t", "p", "{1,2}")], 1

        # SELECT COUNT(1) FROM "rdam"."t_..." WHERE "biz_dt" = '20260301'
        m_cnt = re.match(
            r'^select count\(1\) from "rdam"\."([^"]+)" where "biz_dt" = \'(\d{8})\'$',
            low,
        )
        if m_cnt:
            tbl, dt_str = m_cnt.group(1), m_cnt.group(2)
            with self.lock:
                cnt = len(self.tables.get(tbl, {}).get(dt_str, []))
            return ["cnt"], [(cnt,)], 1

        # DELETE FROM "rdam"."t_..." WHERE "biz_dt" = '20260302'
        m_del = re.match(
            r'^delete from "rdam"\."([^"]+)" where "biz_dt" = \'(\d{8})\'$',
            low,
        )
        if m_del:
            tbl, dt_str = m_del.group(1), m_del.group(2)
            with self.lock:
                existing = len(self.tables.get(tbl, {}).get(dt_str, []))

            def _apply_del(t: str = tbl, d: str = dt_str) -> None:
                with self.lock:
                    self.tables[t].pop(d, None)

            if conn.autocommit:
                _apply_del()
            else:
                conn.staged_ops.append(_apply_del)
            return [], [], existing

        # INSERT INTO "rdam"."t_..." ("biz_dt", "order_id", "amt") SELECT '20260302', ... WHERE "biz_dt" = '20260301'
        m_ins = re.match(
            r'^insert into "rdam"\."([^"]+)" .+ select \'(\d{8})\', .+ from "rdam"\."[^"]+" where "biz_dt" = \'(\d{8})\'$',
            low,
        )
        if m_ins:
            tbl, tgt_dt, src_dt = m_ins.group(1), m_ins.group(2), m_ins.group(3)
            if self.insert_barrier is not None and tbl in self.insert_barrier_tables:
                fire_key = f"{tbl}:{tgt_dt}"
                should_wait = False
                with self.lock:
                    if tbl not in self._barrier_fired:
                        self._barrier_fired.add(tbl)
                        should_wait = True
                if should_wait:
                    self.insert_barrier.wait()
                    if self.on_barrier_passed is not None:
                        self.on_barrier_passed()
                _ = fire_key

            if self.on_insert_hook is not None:
                self.on_insert_hook(tbl, tgt_dt)

            if tbl in self.fail_on_insert:
                raise RuntimeError(self.fail_on_insert[tbl])

            delay = self.insert_delays.get(tbl, 0.0)
            if delay > 0:
                time.sleep(delay)

            with self.lock:
                src_rows = list(self.tables.get(tbl, {}).get(src_dt, []))

            def _apply_ins(t: str = tbl, d: str = tgt_dt, rlist: List[Tuple[str, int]] = src_rows) -> None:
                with self.lock:
                    self.tables[t][d] = list(rlist)

            if conn.autocommit:
                _apply_ins()
            else:
                conn.staged_ops.append(_apply_ins)
            return [], [], len(src_rows)

        if low.startswith("savepoint ") or low.startswith("rollback to savepoint ") or low.startswith("release savepoint "):
            return [], [], 0

        return [], [], 0


class _FakeDdlPgCluster:
    """线程安全多会话伪 PG 源/目标库，验证 DdlSyncTool 并发提取、Phase 0 Schema 预建、Pass 1 Barrier 与 Pass 2 FK 顺序."""

    def __init__(
        self,
        *,
        schemas: Sequence[str],
        tables: Dict[Tuple[str, str], Dict[str, Any]],
    ) -> None:
        # tables[(schema, table)] = {"cols": [(name, type, notnull), ...], "fks": [(conname, condef), ...], "rows": int}
        self.lock = threading.Lock()
        self.schemas: set[str] = set(schemas)
        self.tables: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.oids: Dict[Tuple[str, str], int] = {}
        self.oid_to_key: Dict[int, Tuple[str, str]] = {}
        self._next_oid = 1000
        for (sch, tbl), meta in tables.items():
            self._register_table_unlocked(sch, tbl, dict(meta))

        self.ro_sessions_opened = 0
        self.rw_sessions_opened = 0
        self.rw_session_threads: Dict[int, set[int]] = {}
        self.events: List[Tuple[int, str, str]] = []
        self._event_seq = 0
        self.schema_create_calls: List[str] = []
        self.applied_fks: List[str] = []

        self.extract_barrier: Optional[threading.Barrier] = None
        self.extract_barrier_tables: set[str] = set()
        self.extract_delays: Dict[str, float] = {}

        self.plan_inspect_barrier: Optional[threading.Barrier] = None
        self.plan_inspect_barrier_tables: set[str] = set()

        self.pass1_barrier: Optional[threading.Barrier] = None
        self.pass1_barrier_tables: set[str] = set()
        self.pass1_delays: Dict[str, float] = {}
        self.fail_on_create: Dict[str, str] = {}
        self.on_pass1_barrier_passed: Optional[Callable[[], None]] = None
        self.on_create_hook: Optional[Callable[[str], None]] = None
        self._pass1_barrier_fired: set[str] = set()
        self._extract_barrier_fired: set[str] = set()
        self._plan_barrier_fired: set[str] = set()

    def _register_table_unlocked(self, sch: str, tbl: str, meta: Dict[str, Any]) -> int:
        key = (sch, tbl)
        self._next_oid += 1
        oid = self._next_oid
        self.tables[key] = meta
        self.oids[key] = oid
        self.oid_to_key[oid] = key
        return oid

    def _record_event(self, kind: str, target: str) -> None:
        with self.lock:
            self._event_seq += 1
            self.events.append((self._event_seq, kind, target))

    def open_ro(self) -> _FakePgConn:
        with self.lock:
            self.ro_sessions_opened += 1
            sid = self.ro_sessions_opened
        return _FakePgConn(self._handle_sql, sid=sid)

    def open_rw(self) -> _FakePgConn:
        with self.lock:
            self.rw_sessions_opened += 1
            sid = self.rw_sessions_opened
            self.rw_session_threads[sid] = set()
        return _FakePgConn(self._handle_sql, sid=sid)

    def _find_table_key_unlocked(self, sch: str, tbl: str) -> Optional[Tuple[str, str]]:
        sl, tl = sch.lower(), tbl.lower()
        for k in self.tables:
            if k[0].lower() == sl and k[1].lower() == tl:
                return k
        return None

    def _handle_sql(
        self,
        conn: _FakePgConn,
        sql: str,
        params: Optional[Sequence[Any]],
    ) -> Tuple[List[str], List[Tuple[Any, ...]], int]:
        with self.lock:
            if conn.sid in self.rw_session_threads:
                self.rw_session_threads[conn.sid].add(threading.get_ident())

        s = " ".join(sql.strip().split())
        low = s.lower()

        if low == "select version()":
            return ["version"], [("PostgreSQL 16.2",)], 1
        if low == "select current_schema()":
            return ["current_schema"], [("rdam",)], 1
        if "server_version_num" in low:
            return ["v"], [(160002,)], 1
        if "server_version" in low:
            return ["v"], [("16.2",)], 1
        if "pgxc_class" in low or "pg_get_tabledef" in low:
            return ["one"], [], 0
        if any(k in low for k in ("relispartition", "attidentity", "attgenerated", "pg_get_partkeydef", "jsonb")) and "select 1 from pg_catalog" in low:
            return ["one"], [(1,)], 1
        if "pg_catalog.pg_settings" in low:
            return ["setting"], [("rdam",)], 1
        if "pg_catalog.set_config" in low or low.startswith("set local "):
            return ["ok"], [("ok",)], 1
        if low.startswith("savepoint ") or low.startswith("rollback to savepoint ") or low.startswith("release savepoint "):
            return [], [], 0

        # resolve_tables
        if "select n.nspname, c.relname, c.relkind" in low:
            with self.lock:
                rows = [(k[0], k[1], "r") for k in sorted(self.tables.keys())]
            return ["nspname", "relname", "relkind"], rows, len(rows)

        # ensure_schema_exists / inspect schema existence
        if "select n.nspname::text from pg_catalog.pg_namespace" in low:
            sch = str(params[0]) if params else ""
            with self.lock:
                hit = next((x for x in self.schemas if x.lower() == sch.lower()), None)
            return (["nspname"], [(hit,)], 1) if hit else (["nspname"], [], 0)

        # CREATE SCHEMA "xxx"
        m_cs = re.match(r'^create schema (?:"([^"]+)"|([a-zA-Z0-9_]+))$', low)
        if m_cs:
            sch = m_cs.group(1) or m_cs.group(2)
            def _do_cs(sc: str = sch) -> None:
                with self.lock:
                    if sc.lower() in {x.lower() for x in self.schemas}:
                        raise RuntimeError(f"duplicate schema race: {sc}")
                    self.schemas.add(sc)
                    self.schema_create_calls.append(sc)
                self._record_event("CREATE_SCHEMA", sc)

            if conn.autocommit:
                _do_cs()
            else:
                conn.staged_ops.append(_do_cs)
            return [], [], 0

        # extract_table_ddl: rel_row with relpersistence
        if "from pg_catalog.pg_class c" in low and "relpersistence" in low:
            sch, tbl = (str(params[0]), str(params[1])) if params and len(params) >= 2 else ("", "")
            if self.extract_barrier is not None and tbl in self.extract_barrier_tables:
                do_wait = False
                with self.lock:
                    if tbl not in self._extract_barrier_fired:
                        self._extract_barrier_fired.add(tbl)
                        do_wait = True
                if do_wait:
                    self.extract_barrier.wait()
            delay = self.extract_delays.get(tbl, 0.0)
            if delay > 0:
                time.sleep(delay)
            with self.lock:
                key = self._find_table_key_unlocked(sch, tbl)
                if not key:
                    return [], [], 0
                oid = self.oids[key]
            return ["oid", "nsp", "rel", "rk", "rp", "opts"], [(oid, key[0], key[1], "r", "p", None)], 1

        # extract_table_ddl: col_rows (is_owned_serial)
        if "is_owned_serial" in low:
            oid = int(params[0]) if params else 0
            with self.lock:
                key = self.oid_to_key.get(oid)
                cols = list(self.tables[key]["cols"]) if key and key in self.tables else []
            rows = [(c[0], c[1], c[2], None, "", "", None, False) for c in cols]
            return ["attname", "full_type", "nn", "def", "ident", "gen", "coll", "ser"], rows, len(rows)

        # extract_table_ddl: local constraints / FKs
        if "pg_catalog.pg_constraint" in low and "contype = 'f'" in low:
            oid = int(params[0]) if params else 0
            with self.lock:
                key = self.oid_to_key.get(oid)
                fks = list(self.tables[key].get("fks") or []) if key and key in self.tables else []
            return ["conname", "condef"], fks, len(fks)
        if "pg_catalog.pg_constraint" in low:
            return ["conname", "condef"], [("pk_id", "PRIMARY KEY (id)")], 1

        if "pg_get_indexdef" in low or "pg_description" in low or "pg_depend" in low or "pg_index" in low:
            return [], [], 0

        # inspect_target_table_for_sync: rel_row
        if "from pg_catalog.pg_class c" in low and "relkind in ('r', 'p')" in low:
            sch, tbl = (str(params[0]), str(params[1])) if params and len(params) >= 2 else ("", "")
            if self.plan_inspect_barrier is not None and tbl in self.plan_inspect_barrier_tables:
                do_wait = False
                with self.lock:
                    if tbl not in self._plan_barrier_fired:
                        self._plan_barrier_fired.add(tbl)
                        do_wait = True
                if do_wait:
                    self.plan_inspect_barrier.wait()
            with self.lock:
                key = self._find_table_key_unlocked(sch, tbl)
                if not key:
                    return [], [], 0
                oid = self.oids[key]
            return ["oid", "nsp", "rel", "rk"], [(oid, key[0], key[1], "r")], 1

        # SELECT 1 FROM "sch"."tbl" LIMIT 1 (has_data check)
        m_has = re.match(r'^select 1 from "([^"]+)"\."([^"]+)" limit 1$', low)
        if m_has:
            sch, tbl = m_has.group(1), m_has.group(2)
            with self.lock:
                key = self._find_table_key_unlocked(sch, tbl)
                cnt = int(self.tables[key].get("rows", 0)) if key else 0
            return (["one"], [(1,)], 1) if cnt > 0 else (["one"], [], 0)

        # inspect_target_table_for_sync: col_rows
        if "select a.attname::text, pg_catalog.format_type" in low:
            oid = int(params[0]) if params else 0
            with self.lock:
                key = self.oid_to_key.get(oid)
                cols = list(self.tables[key]["cols"]) if key and key in self.tables else []
            return ["attname", "typ"], [(c[0], c[1]) for c in cols], len(cols)

        # _list_schema_object_names_lower
        if "select lower(c.relname::text)" in low:
            sch = str(params[0]) if params else ""
            with self.lock:
                rows = [(k[1].lower(),) for k in self.tables if k[0].lower() == sch.lower()]
            return ["relname"], rows, len(rows)

        # ALTER TABLE "sch"."tbl" RENAME TO "bak"
        m_ren = re.match(r'^alter table "([^"]+)"\."([^"]+)" rename to "([^"]+)"$', low)
        if m_ren:
            sch, old_t, new_t = m_ren.group(1), m_ren.group(2), m_ren.group(3)
            with self.lock:
                key = self._find_table_key_unlocked(sch, old_t)
                if not key:
                    raise RuntimeError(f"cannot rename missing table {sch}.{old_t}")
                meta = self.tables.pop(key)
                oid = self.oids.pop(key)
                self.oid_to_key.pop(oid, None)
                new_key = (key[0], new_t)
                self.tables[new_key] = meta
                self.oids[new_key] = oid
                self.oid_to_key[oid] = new_key
            return [], [], 0

        # CREATE TABLE "sch"."tbl" (...)
        m_ct = re.match(r'^create\s+(?:unlogged\s+)?table\s+"([^"]+)"\.(?:"([^"]+)"|([a-zA-Z0-9_]+))\s*\((.+)\)$', s, re.IGNORECASE)
        if m_ct:
            sch = m_ct.group(1)
            tbl = m_ct.group(2) or m_ct.group(3)
            self._record_event("PASS1_START", f"{sch}.{tbl}")

            if self.pass1_barrier is not None and tbl in self.pass1_barrier_tables:
                do_wait = False
                with self.lock:
                    if tbl not in self._pass1_barrier_fired:
                        self._pass1_barrier_fired.add(tbl)
                        do_wait = True
                if do_wait:
                    self.pass1_barrier.wait()
                    if self.on_pass1_barrier_passed is not None:
                        self.on_pass1_barrier_passed()

            if self.on_create_hook is not None:
                self.on_create_hook(tbl)

            if tbl in self.fail_on_create:
                raise RuntimeError(self.fail_on_create[tbl])

            delay = self.pass1_delays.get(tbl, 0.0)
            if delay > 0:
                time.sleep(delay)

            with self.lock:
                if sch.lower() not in {x.lower() for x in self.schemas}:
                    raise RuntimeError(f"schema {sch} does not exist before Pass 1!")
                cols = [("id", "integer", True), ("val", "text", False)]
                self._register_table_unlocked(sch, tbl, {"cols": cols, "fks": [], "rows": 0})

            def _on_commit(fq_label: str = f"{sch}.{tbl}") -> None:
                self._record_event("PASS1_COMMIT", fq_label)

            if conn.autocommit:
                _on_commit()
            else:
                conn.staged_ops.append(_on_commit)
            return [], [], 0

        # restore_data_from_backup: lookup new & bak OIDs
        if "select c.oid, n.nspname::text, c.relname::text from pg_catalog.pg_class" in low:
            sch, tbl = (str(params[0]), str(params[1])) if params and len(params) >= 2 else ("", "")
            with self.lock:
                key = self._find_table_key_unlocked(sch, tbl)
                if not key:
                    return [], [], 0
                oid = self.oids[key]
            return ["oid", "nsp", "rel"], [(oid, key[0], key[1])], 1

        # restore_data_from_backup: common columns join (n_attr.attname)
        if "n_attr.attname" in low:
            return ["nc", "bc", "nt", "bt", "ni", "ng"], [
                ("id", "id", "integer", "integer", "", ""),
                ("val", "val", "text", "text", "", ""),
            ], 2

        # INSERT INTO "sch"."tbl" (...) SELECT ... FROM "sch"."bak"
        m_rest = re.match(r'^insert into "([^"]+)"\."([^"]+)" .+ from "([^"]+)"\."([^"]+)"$', low)
        if m_rest:
            n_sch, n_tbl, b_sch, b_tbl = m_rest.group(1), m_rest.group(2), m_rest.group(3), m_rest.group(4)
            with self.lock:
                bk = self._find_table_key_unlocked(b_sch, b_tbl)
                nk = self._find_table_key_unlocked(n_sch, n_tbl)
                rc = int(self.tables[bk].get("rows", 0)) if bk else 0
                if nk:
                    self.tables[nk]["rows"] = rc
            return [], [], rc

        # restore_data_from_backup: sequence lookup
        if "select a.attname::text" in low and "pg_catalog.pg_attribute" in low:
            return ["attname"], [], 0

        # Pass 2 deferred FK: ALTER TABLE "sch"."tbl" ADD CONSTRAINT ... FOREIGN KEY ... REFERENCES "sch"."parent"(id)
        m_fk = re.match(
            r'^alter table "([^"]+)"\.(?:"([^"]+)"|([a-zA-Z0-9_]+))\s+add constraint .+ foreign key .+ references "([^"]+)"\.(?:"([^"]+)"|([a-zA-Z0-9_]+))',
            s,
            re.IGNORECASE,
        )
        if m_fk:
            sch = m_fk.group(1)
            tbl = m_fk.group(2) or m_fk.group(3)
            ref_sch = m_fk.group(4)
            ref_tbl = m_fk.group(5) or m_fk.group(6)
            with self.lock:
                if self._find_table_key_unlocked(sch, tbl) is None:
                    raise RuntimeError(f"FK child missing: {sch}.{tbl}")
                if self._find_table_key_unlocked(ref_sch, ref_tbl) is None:
                    raise RuntimeError(f"FK parent missing: {ref_sch}.{ref_tbl}")
                self.applied_fks.append(f"{sch}.{tbl}->{ref_sch}.{ref_tbl}")
            self._record_event("PASS2_FK", f"{sch}.{tbl}->{ref_sch}.{ref_tbl}")
            return [], [], 0

        return [], [], 0


# ==================== 1. Concurrency Primitives Tests ====================


class TestConcurrencyPrimitives(unittest.TestCase):
    """验证 backend/concurrency.py 纯标准库并发原语契约与边界条件."""

    def test_constants_and_normalize_concurrency(self) -> None:
        self.assertEqual(DEFAULT_CONCURRENCY, 4)
        self.assertEqual(MIN_CONCURRENCY, 1)
        self.assertEqual(MAX_CONCURRENCY, 16)

        self.assertEqual(normalize_concurrency(None), 4)
        self.assertEqual(normalize_concurrency(""), 4)
        self.assertEqual(normalize_concurrency("   "), 4)
        self.assertEqual(normalize_concurrency("abc", default=6), 6)
        self.assertEqual(normalize_concurrency(True, default=5), 5)
        self.assertEqual(normalize_concurrency(False, default=3), 3)
        self.assertEqual(normalize_concurrency(0), 1)
        self.assertEqual(normalize_concurrency(-9), 1)
        self.assertEqual(normalize_concurrency(1), 1)
        self.assertEqual(normalize_concurrency("8"), 8)
        self.assertEqual(normalize_concurrency(16), 16)
        self.assertEqual(normalize_concurrency(99), 16)
        self.assertEqual(normalize_concurrency("100"), 16)

    def test_resolve_effective_concurrency_sqlite_vs_non_sqlite(self) -> None:
        # 1. SQLite writable -> auto-downgrade to 1 with exact note when requested > 1
        eff, note = resolve_effective_concurrency(4, db_type="SQLITE", item_count=5, writable=True)
        self.assertEqual(eff, 1)
        self.assertIn("SQLite", note)
        self.assertIn("1 线程", note)

        # SQLite writable with requested=1 -> no downgrade note
        eff1, note1 = resolve_effective_concurrency(1, db_type="sqlite", item_count=5, writable=True)
        self.assertEqual((eff1, note1), (1, ""))

        # SQLite writable with allow_sqlite_concurrent=True -> allowed
        eff_allow, note_allow = resolve_effective_concurrency(
            4, db_type="SQLITE", item_count=5, writable=True, allow_sqlite_concurrent=True
        )
        self.assertEqual((eff_allow, note_allow), (4, ""))

        # SQLite read-only -> multi-worker allowed!
        eff_ro, note_ro = resolve_effective_concurrency(4, db_type="SQLITE", item_count=6, writable=False)
        self.assertEqual((eff_ro, note_ro), (4, ""))

        # 2. DWS / PostgreSQL -> unchanged 1..16 range, capped to min(requested, item_count)
        self.assertEqual(resolve_effective_concurrency(8, db_type="DWS", item_count=3, writable=True), (3, ""))
        self.assertEqual(resolve_effective_concurrency(16, db_type="DWS", item_count=20, writable=True), (16, ""))
        self.assertEqual(resolve_effective_concurrency(12, db_type="GAUSSDB", item_count=20, writable=True), (12, ""))
        self.assertEqual(resolve_effective_concurrency(10, db_type="OPENGAUSS", item_count=20, writable=True), (10, ""))
        self.assertEqual(resolve_effective_concurrency(4, db_type="POSTGRESQL", item_count=10, writable=True), (4, ""))

        # 2b. Inceptor / ArgoDB -> safe max cap of 4 (1..4 allowed as requested, >4 clamped with clear Chinese note)
        self.assertEqual(resolve_effective_concurrency(2, db_type="INCEPTOR", item_count=10, writable=True), (2, ""))
        self.assertEqual(resolve_effective_concurrency(4, db_type="INCEPTOR", item_count=10, writable=True), (4, ""))
        eff_inc, note_inc = resolve_effective_concurrency(20, db_type="INCEPTOR", item_count=20, writable=True)
        self.assertEqual(eff_inc, 4)
        self.assertIn("4 线程", note_inc)
        eff_argo, note_argo = resolve_effective_concurrency(8, db_type="ARGODB", item_count=10, writable=True)
        self.assertEqual(eff_argo, 4)
        self.assertIn("4 线程", note_argo)

        # 3. Single item or empty -> always (1, "")
        self.assertEqual(resolve_effective_concurrency(8, db_type="DWS", item_count=1, writable=True), (1, ""))
        self.assertEqual(resolve_effective_concurrency(8, db_type="SQLITE", item_count=1, writable=True), (1, ""))
        self.assertEqual(resolve_effective_concurrency(8, db_type="DWS", item_count=0, writable=True), (1, ""))

    def test_ensure_jvm_thread_attached_and_should_stop(self) -> None:
        attached_calls: List[int] = []
        state = {"started": True, "attached": False, "raise_err": False}

        fake_jpype = types.ModuleType("jpype")
        fake_jpype.isJVMStarted = lambda: state["started"]  # type: ignore[attr-defined]
        fake_jpype.isThreadAttachedToJVM = lambda: state["attached"]  # type: ignore[attr-defined]

        def _attach() -> None:
            if state["raise_err"]:
                raise RuntimeError("boom")
            attached_calls.append(1)
            state["attached"] = True

        fake_jpype.attachThreadToJVM = _attach  # type: ignore[attr-defined]

        prev = sys.modules.get("jpype")
        sys.modules["jpype"] = fake_jpype
        try:
            ensure_jvm_thread_attached()
            self.assertEqual(len(attached_calls), 1)
            ensure_jvm_thread_attached()
            self.assertEqual(len(attached_calls), 1)
            state["started"] = False
            state["attached"] = False
            ensure_jvm_thread_attached()
            self.assertEqual(len(attached_calls), 1)
            state["started"] = True
            state["raise_err"] = True
            ensure_jvm_thread_attached()
        finally:
            if prev is None:
                sys.modules.pop("jpype", None)
            else:
                sys.modules["jpype"] = prev

        ev = threading.Event()
        self.assertFalse(should_stop(None, ev))
        ev.set()
        self.assertTrue(should_stop(None, ev))
        self.assertTrue(should_stop(lambda: True, None))
        self.assertFalse(should_stop(lambda: (_ for _ in ()).throw(RuntimeError("ignore")), None))

    def test_run_parallel_proves_true_concurrency_session_reuse_and_deterministic_order(self) -> None:
        barrier = threading.Barrier(3, timeout=5.0)
        sessions_opened = 0
        sessions_closed = 0
        session_threads: Dict[int, set[int]] = {}
        guard = threading.Lock()

        @contextlib.contextmanager
        def session_factory():
            nonlocal sessions_opened, sessions_closed
            with guard:
                sessions_opened += 1
                sid = sessions_opened
                session_threads[sid] = set()
            try:
                yield {"sid": sid}
            finally:
                with guard:
                    sessions_closed += 1

        def worker_fn(idx: int, item: str, sess: Dict[str, Any]) -> Dict[str, Any]:
            sid = sess["sid"]
            with guard:
                session_threads[sid].add(threading.get_ident())
            if idx < 3:
                barrier.wait()
            time.sleep(0.012 * (9 - idx))
            return {"idx": idx, "item": item, "sid": sid, "tid": threading.get_ident()}

        items = [f"tbl_{i}" for i in range(10)]
        res = run_parallel_with_sessions(
            items,
            max_workers=3,
            session_factory=session_factory,
            worker_fn=worker_fn,
        )

        self.assertEqual(len(res), 10)
        self.assertEqual([r["item"] for r in res], items)  # type: ignore[index]
        self.assertEqual([r["idx"] for r in res], list(range(10)))  # type: ignore[index]
        self.assertEqual(sessions_opened, 3)
        self.assertEqual(sessions_closed, 3)
        for sid, tids in session_threads.items():
            self.assertEqual(len(tids), 1, msg=f"Session {sid} used by multiple threads: {tids}")

    def test_run_parallel_sequential_fast_path_cancel_and_error_propagation(self) -> None:
        caller_tid = threading.get_ident()
        seen_tids: List[int] = []
        opened = 0

        @contextlib.contextmanager
        def sf():
            nonlocal opened
            opened += 1
            yield f"sess_{opened}"

        res_seq = run_parallel_with_sessions(
            ["a", "b", "c"],
            max_workers=1,
            session_factory=sf,
            worker_fn=lambda i, it, s: (seen_tids.append(threading.get_ident()), f"{i}:{it}:{s}")[1],
        )
        self.assertEqual(opened, 1)
        self.assertEqual(set(seen_tids), {caller_tid})
        self.assertEqual(res_seq, ["0:a:sess_1", "1:b:sess_1", "2:c:sess_1"])

        stop_ev = threading.Event()
        processed: List[int] = []
        lock = threading.Lock()

        def cancel_worker(idx: int, item: int, _sess: Any) -> int:
            with lock:
                processed.append(idx)
            if idx == 0:
                stop_ev.set()
            time.sleep(0.02)
            return item * 10

        res_cancel = run_parallel_with_sessions(
            list(range(12)),
            max_workers=2,
            session_factory=sf,
            worker_fn=cancel_worker,
            stop_event=stop_ev,
        )
        self.assertEqual(len(res_cancel), 12)
        self.assertTrue(any(v is None for v in res_cancel))

        def flaky_worker(idx: int, item: int, _sess: Any) -> str:
            if idx == 2:
                raise ValueError("bad_item_2")
            return f"ok:{item}"

        res_handled = run_parallel_with_sessions(
            [10, 20, 30, 40],
            max_workers=3,
            session_factory=sf,
            worker_fn=flaky_worker,
            on_worker_error=lambda idx, item, exc: f"err:{idx}:{exc}",
        )
        self.assertEqual(res_handled, ["ok:10", "ok:20", "err:2:bad_item_2", "ok:40"])

        with self.assertRaisesRegex(RuntimeError, "unhandled_boom"):
            run_parallel_with_sessions(
                [1, 2, 3, 4],
                max_workers=3,
                session_factory=sf,
                worker_fn=lambda idx, _it, _s: (_ for _ in ()).throw(RuntimeError("unhandled_boom"))
                if idx == 1
                else idx,
            )

        @contextlib.contextmanager
        def broken_sf():
            raise ConnectionError("cannot_connect")
            yield  # pragma: no cover

        with self.assertRaisesRegex(ConnectionError, "cannot_connect"):
            run_parallel_with_sessions(
                [1, 2, 3],
                max_workers=3,
                session_factory=broken_sf,
                worker_fn=lambda idx, it, s: it,
            )


# ==================== 2. Audit & Schema Validation Tests ====================


class TestAuditAndSchemaConcurrency(unittest.TestCase):
    """验证 AuditService 多线程写入线程安全及 Pydantic 并发度 422 强校验."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.app = dev_host.create_dev_app(_ROOT, data_dir=self._tmp.name)
        self.client = dev_host.DevTestClient(self.app)
        self.ctx = self.app.state.platform_ctx

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_audit_service_multithreaded_append_and_digest_integrity(self) -> None:
        audit = AuditService(self.ctx.store)
        run_id = audit.create_run(
            tool_id="copy_date",
            tool_version="1.0.0",
            connection_id="conn_demo_sqlite",
            connection_name="demo",
            db_type="DWS",
            connection_target_snapshot="10.0.0.1:8000/dw",
            params={"selected_tables": ["t1", "t2"]},
            options={"concurrency": 8},
        )
        seq_lock = threading.Lock()
        seq_box = {"n": 0}
        errors: List[Exception] = []

        def _next_seq() -> int:
            with seq_lock:
                seq_box["n"] += 1
                return seq_box["n"]

        def _worker(wid: int) -> None:
            try:
                for k in range(20):
                    audit.append_item(
                        run_id=run_id,
                        seq=_next_seq(),
                        schema_name="rdam",
                        table_name=f"tbl_{wid}",
                        target_date=f"2026-03-{(k % 28) + 1:02d}",
                        phase="INSERT",
                        action_type="INSERT",
                        status="SUCCESS",
                        affected_rows=k + 1,
                        duration_ms=5,
                        executed_sql=f"INSERT INTO rdam.tbl_{wid} VALUES ({k})",
                    )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        audit.finalize_run(
            run_id,
            status="SUCCESS",
            matched_tables=8,
            succeeded_tables=8,
            total_inserted_rows=1680,
            duration_ms=100,
        )
        detail = audit.get_run_detail(run_id)
        self.assertEqual(detail["item_count"], 160)
        self.assertTrue(detail["digest_valid"])
        seqs = [it["seq"] for it in detail["items"]]
        self.assertEqual(seqs, list(range(1, 161)))

    def test_schema_concurrency_validation_defaults_and_422_rejection(self) -> None:
        self.assertEqual(CopyDateOptionsPayload().concurrency, 4)
        self.assertEqual(DdlSyncOptionsPayload().concurrency, 4)

        for bad_val in (0, -1, 17, 99):
            r_cp_plan = self.client.post(
                "/api/modules/toolkit/tools/copy-date/plan",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "selected_tables": ["main.dim_customer"],
                    "date_column": "open_date",
                    "source_date": "2026-03-01",
                    "target_date": "2026-03-02",
                    "options": {"concurrency": bad_val},
                },
            )
            self.assertEqual(r_cp_plan.status_code, 422, msg=f"copy-date/plan should reject concurrency={bad_val}")

            r_cp_exec = self.client.post(
                "/api/modules/toolkit/tools/copy-date/execute",
                json={
                    "connection_id": "conn_demo_sqlite",
                    "selected_tables": ["main.dim_customer"],
                    "date_column": "open_date",
                    "source_date": "2026-03-01",
                    "target_date": "2026-03-02",
                    "options": {"concurrency": bad_val},
                },
            )
            self.assertEqual(r_cp_exec.status_code, 422, msg=f"copy-date/execute should reject concurrency={bad_val}")

            r_ddl_plan = self.client.post(
                "/api/modules/toolkit/tools/ddl-sync/plan",
                json={
                    "mode": "extract_only",
                    "source_connection_id": "conn_demo_sqlite",
                    "table_patterns": "all",
                    "options": {"concurrency": bad_val},
                },
            )
            self.assertEqual(r_ddl_plan.status_code, 422, msg=f"ddl-sync/plan should reject concurrency={bad_val}")

            r_ddl_exec = self.client.post(
                "/api/modules/toolkit/tools/ddl-sync/execute",
                json={
                    "mode": "extract_only",
                    "source_connection_id": "conn_demo_sqlite",
                    "table_patterns": "all",
                    "options": {"concurrency": bad_val},
                },
            )
            self.assertEqual(r_ddl_exec.status_code, 422, msg=f"ddl-sync/execute should reject concurrency={bad_val}")


# ==================== 3. CopyDateTool Concurrency Tests ====================


class TestCopyDateConcurrency(unittest.TestCase):
    """验证 CopyDateTool 真多线程 plan/execute、SQLite 降级、cancel 与 fail-fast 语义."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.app = dev_host.create_dev_app(_ROOT, data_dir=self._tmp.name)
        self.client = dev_host.DevTestClient(self.app)
        self.ctx = self.app.state.platform_ctx
        self.demo_db = self.ctx.connection_hub.sample_db_path

        conn = sqlite3.connect(self.demo_db)
        try:
            conn.executescript(
                """
                CREATE TABLE fact_c1 (biz_dt CHAR(8) NOT NULL, oid TEXT NOT NULL, amt REAL);
                INSERT INTO fact_c1 VALUES ('20260301', 'A1', 10.0), ('20260301', 'A2', 20.0);
                CREATE TABLE fact_c2 (biz_dt CHAR(8) NOT NULL, oid TEXT NOT NULL, amt REAL);
                INSERT INTO fact_c2 VALUES ('20260301', 'B1', 30.0);
                CREATE TABLE fact_c3 (biz_dt CHAR(8) NOT NULL, oid TEXT NOT NULL, amt REAL);
                INSERT INTO fact_c3 VALUES ('20260301', 'C1', 40.0), ('20260301', 'C2', 50.0), ('20260301', 'C3', 60.0);
                """
            )
            conn.commit()
        finally:
            conn.close()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    @contextlib.contextmanager
    def _mount_pg_cluster(self, conn_id: str, cluster: _FakeCopyDatePgCluster):
        fake_prof = types.SimpleNamespace(
            connection_id=conn_id,
            id=conn_id,
            name="并发测试 PG 集群",
            db_type="POSTGRESQL",
            host="10.10.0.1",
            port=5432,
            dbname="dw_prod",
            default_schema="rdam",
        )
        orig_require = self.ctx.connection_hub.require_profile
        orig_ro = self.ctx.connection_hub.readonly_session
        orig_rw = getattr(self.ctx.connection_hub, "session", None)

        def _req(cid: str):
            return fake_prof if cid == conn_id else orig_require(cid)

        @contextlib.contextmanager
        def _ro(cid: str, timeout_sec: int = 30):
            if cid == conn_id:
                c = cluster.open_ro()
                try:
                    yield c
                finally:
                    c.close()
                return
            with orig_ro(cid, timeout_sec=timeout_sec) as raw:
                yield raw

        @contextlib.contextmanager
        def _rw(cid: str, timeout_sec: int = 120):
            if cid == conn_id:
                c = cluster.open_rw()
                try:
                    yield c
                finally:
                    c.close()
                return
            if orig_rw is not None:
                with orig_rw(cid, timeout_sec=timeout_sec) as raw:
                    yield raw
                return
            raise RuntimeError("No writable session")

        self.ctx.connection_hub.require_profile = _req
        self.ctx.connection_hub.readonly_session = _ro
        self.ctx.connection_hub.session = _rw
        try:
            yield
        finally:
            self.ctx.connection_hub.require_profile = orig_require
            self.ctx.connection_hub.readonly_session = orig_ro
            if orig_rw is None:
                delattr(self.ctx.connection_hub, "session")
            else:
                self.ctx.connection_hub.session = orig_rw

    def test_copy_date_multithreaded_plan_and_execute_with_barrier_and_progress(self) -> None:
        cluster = _FakeCopyDatePgCluster(
            {
                "t_alpha": {"20260301": [("a1", 1), ("a2", 2)]},
                "t_beta": {"20260301": [("b1", 3), ("b2", 4), ("b3", 5)]},
                "t_gamma": {"20260301": [("g1", 6), ("g2", 7), ("g3", 8), ("g4", 9)]},
                "t_delta": {"20260301": [("d1", 10), ("d2", 11), ("d3", 12), ("d4", 13), ("d5", 14)]},
            }
        )
        # 1. plan() 真 3 线程并行巡检（Barrier(3) 强证明同时并发执行）
        # resolve_tables() 按字母排序为 t_alpha, t_beta, t_delta, t_gamma
        expected_fqs = ["rdam.t_alpha", "rdam.t_beta", "rdam.t_delta", "rdam.t_gamma"]
        cluster.inspect_barrier = threading.Barrier(3, timeout=5.0)
        cluster.inspect_barrier_tables = {"t_alpha", "t_beta", "t_delta"}
        cluster.insert_delays = {"t_alpha": 0.04, "t_beta": 0.025, "t_delta": 0.01, "t_gamma": 0.002}

        with self._mount_pg_cluster("conn_pg_mt", cluster):
            svc = ToolkitService(self.ctx)
            plan = svc.plan_copy_date(
                {
                    "connection_id": "conn_pg_mt",
                    "selected_tables": expected_fqs,
                    "date_column": "biz_dt",
                    "source_date": "2026-03-01",
                    "target_date": "2026-03-02 ~ 2026-03-03",
                    "options": {"concurrency": 3},
                }
            )
            self.assertTrue(plan["ok"])
            self.assertEqual(plan["requested_concurrency"], 3)
            self.assertEqual(plan["effective_concurrency"], 3)
            self.assertEqual(plan["concurrency_note"], "")
            self.assertEqual([t["fq_name"] for t in plan["tables"]], expected_fqs)
            # 1 initial resolve session + 3 worker sessions (NOT 4!)
            self.assertEqual(cluster.ro_sessions_opened, 4)

            # 2. execute() 真 3 线程并行写入（Barrier(3) 强证明 3 张表同时执行 INSERT）
            cluster.inspect_barrier = None
            cluster.insert_barrier = threading.Barrier(3, timeout=5.0)
            cluster.insert_barrier_tables = {"t_alpha", "t_beta", "t_delta"}

            task_id = "tsk_copy_date_mt_barrier"
            observed_max_active = {"workers": 0, "tables": 0}
            progress_samples: List[Tuple[int, int]] = []
            sample_lock = threading.Lock()

            def _sample_progress() -> None:
                snap = LIVE_PROGRESS_STORE.get(task_id)
                if not snap:
                    return
                with sample_lock:
                    observed_max_active["workers"] = max(observed_max_active["workers"], int(snap["active_workers"]))
                    observed_max_active["tables"] = max(observed_max_active["tables"], len(snap["active_tables"]))
                    progress_samples.append((int(snap["done_steps"]), int(snap["percent"])))

            cluster.on_barrier_passed = _sample_progress
            cluster.on_insert_hook = lambda _t, _d: _sample_progress()

            ex = svc.execute_copy_date(
                {
                    "connection_id": "conn_pg_mt",
                    "selected_tables": expected_fqs,
                    "date_column": "biz_dt",
                    "source_date": "2026-03-01",
                    "target_date": "2026-03-02 ~ 2026-03-03",
                    "options": {"concurrency": 3},
                },
                task_id=task_id,
            )

        self.assertEqual(ex["status"], "SUCCESS", ex)
        self.assertEqual(ex["summary"]["succeeded_tables"], 4)
        self.assertEqual(ex["summary"]["failed_tables"], 0)
        self.assertEqual(ex["summary"]["total_inserted_rows"], (2 + 3 + 4 + 5) * 2)
        self.assertEqual(ex["summary"]["requested_concurrency"], 3)
        self.assertEqual(ex["summary"]["effective_concurrency"], 3)
        self.assertEqual(ex["summary"]["concurrency_note"], "")
        self.assertIn("3 线程", ex["report_text"])

        # 确定性输出顺序（即使 t_alpha 最慢、t_gamma 最快）
        self.assertEqual([t["fq_name"] for t in ex["tables"]], expected_fqs)
        # 每工作线程仅开启 1 个可写会话（3 workers = 3 sessions, NOT 4!）
        self.assertEqual(cluster.rw_sessions_opened, 3)
        for sid, tids in cluster.rw_session_threads.items():
            self.assertEqual(len(tids), 1, msg=f"Writable session {sid} shared across threads: {tids}")

        # 验证每张表两天真实写入行数
        for tbl, expected in (("t_alpha", 2), ("t_beta", 3), ("t_gamma", 4), ("t_delta", 5)):
            self.assertEqual(len(cluster.tables[tbl].get("20260302", [])), expected)
            self.assertEqual(len(cluster.tables[tbl].get("20260303", [])), expected)

        # 验证实时进度曾观测到 >=2 活跃并行表且 done_steps / percent 单调递增
        self.assertGreaterEqual(observed_max_active["workers"], 2)
        self.assertGreaterEqual(observed_max_active["tables"], 2)
        for i in range(1, len(progress_samples)):
            self.assertGreaterEqual(progress_samples[i][0], progress_samples[i - 1][0])
            self.assertGreaterEqual(progress_samples[i][1], progress_samples[i - 1][1])

        final_prog = LIVE_PROGRESS_STORE.get(task_id)
        self.assertIsNotNone(final_prog)
        self.assertEqual(final_prog["status"], "SUCCESS")  # type: ignore[index]
        self.assertEqual(final_prog["percent"], 100)  # type: ignore[index]
        self.assertEqual(final_prog["concurrency"], 3)  # type: ignore[index]
        self.assertEqual(final_prog["requested_concurrency"], 3)  # type: ignore[index]
        self.assertEqual(final_prog["active_workers"], 0)  # type: ignore[index]
        self.assertEqual(final_prog["active_tables"], [])  # type: ignore[index]

        # 审计账本 SHA-256 完整性校验通过
        audit = AuditService(self.ctx.store)
        detail = audit.get_run_detail(ex["run_id"])
        self.assertTrue(detail["digest_valid"])
        summary_tables = [it["table_name"] for it in detail["items"] if it["phase"] == "TABLE_SUMMARY"]
        self.assertEqual(sorted(summary_tables), ["t_alpha", "t_beta", "t_delta", "t_gamma"])

    def test_copy_date_sqlite_writable_auto_downgrade(self) -> None:
        plan_resp = self.client.post(
            "/api/modules/toolkit/tools/copy-date/plan",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_c1", "main.fact_c2", "main.fact_c3"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-02 ~ 2026-03-03",
                "options": {"concurrency": 4},
            },
        )
        self.assertEqual(plan_resp.status_code, 200)
        plan = plan_resp.json()
        self.assertEqual(plan["requested_concurrency"], 4)
        self.assertEqual(plan["effective_concurrency"], 1)
        self.assertIn("SQLite", plan["concurrency_note"])

        exec_resp = self.client.post(
            "/api/modules/toolkit/tools/copy-date/execute?task_id=tsk_cp_sqlite_dg",
            json={
                "connection_id": "conn_demo_sqlite",
                "selected_tables": ["main.fact_c1", "main.fact_c2", "main.fact_c3"],
                "date_column": "biz_dt",
                "source_date": "2026-03-01",
                "target_date": "2026-03-02 ~ 2026-03-03",
                "options": {"concurrency": 4},
            },
        )
        self.assertEqual(exec_resp.status_code, 200)
        ex = exec_resp.json()
        self.assertEqual(ex["status"], "SUCCESS")
        self.assertEqual(ex["summary"]["succeeded_tables"], 3)
        self.assertEqual(ex["summary"]["total_inserted_rows"], (2 + 1 + 3) * 2)
        self.assertEqual(ex["summary"]["requested_concurrency"], 4)
        self.assertEqual(ex["summary"]["effective_concurrency"], 1)
        self.assertIn("SQLite", ex["summary"]["concurrency_note"])
        self.assertIn("SQLite", ex["report_text"])

        detail = self.client.get(f"/api/modules/toolkit/audit/runs/{ex['run_id']}").json()
        self.assertTrue(detail["digest_valid"])

    def test_copy_date_concurrent_fail_fast_does_not_misreport_cancelled(self) -> None:
        cluster = _FakeCopyDatePgCluster(
            {
                "t_1": {"20260301": [("1", 1)]},
                "t_2": {"20260301": [("2", 2)]},
                "t_3": {"20260301": [("3", 3)]},
                "t_4": {"20260301": [("4", 4)]},
                "t_5": {"20260301": [("5", 5)]},
            }
        )
        cluster.insert_barrier = threading.Barrier(2, timeout=5.0)
        cluster.insert_barrier_tables = {"t_1", "t_2"}
        cluster.fail_on_insert = {"t_1": "simulated disk full on t_1"}
        cluster.insert_delays = {"t_2": 0.03}

        task_id = "tsk_cp_failfast"
        with self._mount_pg_cluster("conn_pg_ff", cluster):
            svc = ToolkitService(self.ctx)
            ex = svc.execute_copy_date(
                {
                    "connection_id": "conn_pg_ff",
                    "selected_tables": ["rdam.t_1", "rdam.t_2", "rdam.t_3", "rdam.t_4", "rdam.t_5"],
                    "date_column": "biz_dt",
                    "source_date": "2026-03-01",
                    "target_date": "2026-03-02 ~ 2026-03-03",
                    "options": {"concurrency": 2, "continue_on_error": False},
                },
                task_id=task_id,
            )

        # continue_on_error=False 触发的 fail-fast 绝不可误报为 CANCELLED！
        self.assertIn(ex["status"], ("FAILED", "PARTIAL"))
        self.assertNotEqual(ex["status"], "CANCELLED")
        self.assertGreaterEqual(ex["summary"]["failed_tables"], 1)
        # 未开始的表被标记为 SKIPPED，不误标为 CANCELLED
        prog = LIVE_PROGRESS_STORE.get(task_id)
        self.assertIsNotNone(prog)
        statuses = {t["fq_name"]: t["status"] for t in prog["tables"]}  # type: ignore[index]
        self.assertEqual(statuses["rdam.t_1"], "FAILED")
        self.assertNotIn("CANCELLED", statuses.values())
        self.assertIn("SKIPPED", statuses.values())

        audit = AuditService(self.ctx.store)
        self.assertTrue(audit.get_run_detail(ex["run_id"])["digest_valid"])

    def test_copy_date_concurrent_cancel_rolls_back_and_marks_cancelled(self) -> None:
        cluster = _FakeCopyDatePgCluster(
            {
                "t_1": {"20260301": [("1", 1)]},
                "t_2": {"20260301": [("2", 2)]},
                "t_3": {"20260301": [("3", 3)]},
                "t_4": {"20260301": [("4", 4)]},
            }
        )
        cluster.insert_barrier = threading.Barrier(2, timeout=5.0)
        cluster.insert_barrier_tables = {"t_1", "t_2"}
        cancel_ev = threading.Event()
        cluster.on_barrier_passed = lambda: cancel_ev.set()

        task_id = "tsk_cp_cancel"
        with self._mount_pg_cluster("conn_pg_cn", cluster):
            svc = ToolkitService(self.ctx)
            ex = svc.execute_copy_date(
                {
                    "connection_id": "conn_pg_cn",
                    "selected_tables": ["rdam.t_1", "rdam.t_2", "rdam.t_3", "rdam.t_4"],
                    "date_column": "biz_dt",
                    "source_date": "2026-03-01",
                    "target_date": "2026-03-02 ~ 2026-03-04",
                    "options": {"concurrency": 2, "commit_mode": "per_table"},
                },
                task_id=task_id,
                cancel_check=cancel_ev.is_set,
            )

        self.assertEqual(ex["status"], "CANCELLED")
        # per_table 模式下在 day 1 后取消 -> 事务回滚，20260302 不得落库
        self.assertEqual(cluster.tables["t_1"].get("20260302", []), [])
        self.assertEqual(cluster.tables["t_2"].get("20260302", []), [])
        prog = LIVE_PROGRESS_STORE.get(task_id)
        self.assertIsNotNone(prog)
        statuses = {t["fq_name"]: t["status"] for t in prog["tables"]}  # type: ignore[index]
        self.assertEqual(statuses["rdam.t_3"], "CANCELLED")
        self.assertEqual(statuses["rdam.t_4"], "CANCELLED")

        audit = AuditService(self.ctx.store)
        self.assertTrue(audit.get_run_detail(ex["run_id"])["digest_valid"])


# ==================== 4. DdlSyncTool Concurrency Tests ====================


class TestDdlSyncConcurrency(unittest.TestCase):
    """验证 DdlSyncTool 并发提取、Phase 0 Schema 去重预建、Pass 1 Barrier、Pass 2 延迟外键屏障及 SQLite 降级."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.app = dev_host.create_dev_app(_ROOT, data_dir=self._tmp.name)
        self.client = dev_host.DevTestClient(self.app)
        self.ctx = self.app.state.platform_ctx

        # 构造目标 SQLite 库用于 SQLite 自动降级端到端验证
        self.target_db_path = os.path.join(self._tmp.name, "ddl_target_conc.sqlite3")
        with contextlib.closing(sqlite3.connect(self.target_db_path)) as conn:
            conn.execute("CREATE TABLE _placeholder (id INTEGER PRIMARY KEY)")
            conn.commit()

        # 补充源 SQLite 库多张简单表以便无 NOT NULL 冲突地同步
        with contextlib.closing(sqlite3.connect(self.ctx.connection_hub.sample_db_path)) as conn:
            conn.executescript(
                """
                CREATE TABLE ddl_t1 (id INTEGER PRIMARY KEY, name TEXT);
                CREATE TABLE ddl_t2 (id INTEGER PRIMARY KEY, code TEXT);
                CREATE TABLE ddl_t3 (id INTEGER PRIMARY KEY, note TEXT);
                """
            )
            conn.commit()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    @contextlib.contextmanager
    def _mount_ddl_pg_clusters(self, src_id: str, src_cluster: _FakeDdlPgCluster, tgt_id: str, tgt_cluster: _FakeDdlPgCluster):
        profs = {
            src_id: types.SimpleNamespace(
                connection_id=src_id,
                id=src_id,
                name="源 PG 库",
                db_type="POSTGRESQL",
                host="10.20.0.1",
                port=5432,
                dbname="src_db",
                default_schema="rdam",
            ),
            tgt_id: types.SimpleNamespace(
                connection_id=tgt_id,
                id=tgt_id,
                name="目标 PG 库",
                db_type="POSTGRESQL",
                host="10.20.0.2",
                port=5432,
                dbname="tgt_db",
                default_schema="rdam",
            ),
        }
        clusters = {src_id: src_cluster, tgt_id: tgt_cluster}
        orig_require = self.ctx.connection_hub.require_profile
        orig_ro = self.ctx.connection_hub.readonly_session
        orig_rw = getattr(self.ctx.connection_hub, "session", None)

        def _req(cid: str):
            return profs[cid] if cid in profs else orig_require(cid)

        @contextlib.contextmanager
        def _ro(cid: str, timeout_sec: int = 30):
            if cid in clusters:
                c = clusters[cid].open_ro()
                try:
                    yield c
                finally:
                    c.close()
                return
            with orig_ro(cid, timeout_sec=timeout_sec) as raw:
                yield raw

        @contextlib.contextmanager
        def _rw(cid: str, timeout_sec: int = 120):
            if cid in clusters:
                c = clusters[cid].open_rw()
                try:
                    yield c
                finally:
                    c.close()
                return
            if orig_rw is not None:
                with orig_rw(cid, timeout_sec=timeout_sec) as raw:
                    yield raw
                return
            raise RuntimeError("No writable session")

        self.ctx.connection_hub.require_profile = _req
        self.ctx.connection_hub.readonly_session = _ro
        self.ctx.connection_hub.session = _rw
        try:
            yield
        finally:
            self.ctx.connection_hub.require_profile = orig_require
            self.ctx.connection_hub.readonly_session = orig_ro
            if orig_rw is None:
                delattr(self.ctx.connection_hub, "session")
            else:
                self.ctx.connection_hub.session = orig_rw

    def _build_source_cluster(self) -> _FakeDdlPgCluster:
        base_cols = [("id", "integer", True), ("val", "text", False)]
        return _FakeDdlPgCluster(
            schemas=["rdam"],
            tables={
                ("rdam", "dim_cust"): {"cols": base_cols, "fks": [], "rows": 5},
                ("rdam", "dim_org"): {"cols": base_cols, "fks": [], "rows": 3},
                ("rdam", "fact_detail"): {
                    "cols": base_cols,
                    "fks": [("fk_detail_order", "FOREIGN KEY (id) REFERENCES rdam.fact_order(id)")],
                    "rows": 7,
                },
                ("rdam", "fact_order"): {
                    "cols": base_cols,
                    "fks": [("fk_order_cust", "FOREIGN KEY (id) REFERENCES rdam.dim_cust(id)")],
                    "rows": 9,
                },
            },
        )

    def test_ddl_sync_multithreaded_extract_plan_direct_sync_and_restore_snapshot(self) -> None:
        src = self._build_source_cluster()
        tgt = _FakeDdlPgCluster(schemas=["public"], tables={})  # 目标 schema "rdam_sync" 尚未存在！
        expected_order = ["dim_cust", "dim_org", "fact_detail", "fact_order"]

        with self._mount_ddl_pg_clusters("pg_src", src, "pg_tgt", tgt):
            svc = ToolkitService(self.ctx)
            tool = DdlSyncTool()

            # 1. _extract_source_items() 真 3 线程并行提取 + 确定性排序
            src.extract_barrier = threading.Barrier(3, timeout=5.0)
            src.extract_barrier_tables = {"dim_cust", "dim_org", "fact_detail"}
            src.extract_delays = {"dim_cust": 0.04, "dim_org": 0.025, "fact_detail": 0.01, "fact_order": 0.002}
            _, _, items, errs = tool._extract_source_items(
                self.ctx,
                source_connection_id="pg_src",
                selected_tables=["rdam.dim_cust", "rdam.dim_org", "rdam.fact_detail", "rdam.fact_order"],
                table_patterns="",
                options={"concurrency": 3, "escape_underscore_in_patterns": True, "exclude_backup_tables": True},
            )
            self.assertEqual(errs, [])
            self.assertEqual([it["table_name"] for it in items], expected_order)

            # 2. extract_only execute() 并发提取 + 进度追踪 + 快照存档
            src._extract_barrier_fired.clear()
            src.extract_barrier = threading.Barrier(3, timeout=5.0)
            ext_task_id = "tsk_ddl_ext_mt"
            ext_res = svc.execute_ddl_sync(
                {
                    "mode": "extract_only",
                    "source_connection_id": "pg_src",
                    "selected_tables": [f"rdam.{t}" for t in expected_order],
                    "options": {"concurrency": 3, "save_snapshot": True, "snapshot_name": "并发提取快照"},
                },
                task_id=ext_task_id,
            )
            self.assertEqual(ext_res["status"], "SUCCESS")
            self.assertEqual(ext_res["summary"]["requested_concurrency"], 3)
            self.assertEqual(ext_res["summary"]["effective_concurrency"], 3)
            self.assertEqual([t["table_name"] for t in ext_res["tables"]], expected_order)
            snap_id = ext_res["snapshot_id"]
            self.assertTrue(snap_id.startswith("SNP-"))
            self.assertTrue(AuditService(self.ctx.store).get_run_detail(ext_res["run_id"])["digest_valid"])

            # 3. direct_sync plan() 并发核对目标库
            src.extract_barrier = None
            src.extract_delays = {}
            tgt.plan_inspect_barrier = threading.Barrier(3, timeout=5.0)
            tgt.plan_inspect_barrier_tables = {"dim_cust", "dim_org", "fact_detail"}
            plan = svc.plan_ddl_sync(
                {
                    "mode": "direct_sync",
                    "source_connection_id": "pg_src",
                    "target_connection_id": "pg_tgt",
                    "selected_tables": [f"rdam.{t}" for t in expected_order],
                    "options": {"concurrency": 3, "target_schema_override": "rdam_sync"},
                }
            )
            self.assertTrue(plan["ok"])
            self.assertEqual(plan["requested_concurrency"], 3)
            self.assertEqual(plan["effective_concurrency"], 3)
            self.assertEqual(plan["concurrency_note"], "")
            self.assertEqual([t["table_name"] for t in plan["tables"]], expected_order)

            # 4. direct_sync execute() 真 3 线程并行 Pass 1 + Phase 0 Schema 单次预建 + Pass 2 外键屏障
            tgt.plan_inspect_barrier = None
            tgt.pass1_barrier = threading.Barrier(3, timeout=5.0)
            tgt.pass1_barrier_tables = {"dim_cust", "dim_org", "fact_detail"}
            tgt.pass1_delays = {"dim_cust": 0.04, "dim_org": 0.025, "fact_detail": 0.01, "fact_order": 0.002}
            tgt.rw_sessions_opened = 0
            tgt.rw_session_threads.clear()

            sync_task_id = "tsk_ddl_direct_mt"
            observed_max = {"workers": 0, "tables": 0}
            prog_samples: List[Tuple[int, int]] = []
            s_lock = threading.Lock()

            def _sample_ddl_prog() -> None:
                snap = DDL_SYNC_PROGRESS_STORE.get(sync_task_id)
                if not snap:
                    return
                with s_lock:
                    observed_max["workers"] = max(observed_max["workers"], int(snap["active_workers"]))
                    observed_max["tables"] = max(observed_max["tables"], len(snap["active_tables"]))
                    prog_samples.append((int(snap["done_steps"]), int(snap["percent"])))

            tgt.on_pass1_barrier_passed = _sample_ddl_prog
            tgt.on_create_hook = lambda _tbl: _sample_ddl_prog()

            sync_res = svc.execute_ddl_sync(
                {
                    "mode": "direct_sync",
                    "source_connection_id": "pg_src",
                    "target_connection_id": "pg_tgt",
                    "selected_tables": [f"rdam.{t}" for t in expected_order],
                    "confirm_restore": True,
                    "options": {"concurrency": 3, "target_schema_override": "rdam_sync"},
                },
                task_id=sync_task_id,
            )

            self.assertEqual(sync_res["status"], "SUCCESS", sync_res)
            self.assertEqual(sync_res["summary"]["created_count"], 4)
            self.assertEqual(sync_res["summary"]["fk_total"], 2)
            self.assertEqual(sync_res["summary"]["fk_succeeded"], 2)
            self.assertEqual(sync_res["summary"]["fk_failed"], 0)
            self.assertEqual(sync_res["summary"]["requested_concurrency"], 3)
            self.assertEqual(sync_res["summary"]["effective_concurrency"], 3)
            self.assertIn("3 线程并行", sync_res["report_text"])
            # 确定性结果顺序
            self.assertEqual([t["table_name"] for t in sync_res["tables"]], expected_order)

            # Phase 0: CREATE SCHEMA 严格仅执行 1 次且早于所有 Pass 1 建表！
            self.assertEqual(tgt.schema_create_calls, ["rdam_sync"])
            schema_seqs = [seq for seq, kind, _ in tgt.events if kind == "CREATE_SCHEMA"]
            pass1_start_seqs = [seq for seq, kind, _ in tgt.events if kind == "PASS1_START"]
            pass1_commit_seqs = [seq for seq, kind, _ in tgt.events if kind == "PASS1_COMMIT"]
            pass2_fk_seqs = [seq for seq, kind, _ in tgt.events if kind == "PASS2_FK"]

            self.assertEqual(len(schema_seqs), 1)
            self.assertEqual(len(pass1_commit_seqs), 4)
            self.assertEqual(len(pass2_fk_seqs), 2)
            self.assertLess(schema_seqs[0], min(pass1_start_seqs))
            # Pass 2 延迟外键严格晚于全部 4 张表 Pass 1 提交（硬屏障证明）！
            self.assertLess(max(pass1_commit_seqs), min(pass2_fk_seqs))
            # 延迟外键保持表顺序：fact_detail 在 fact_order 之前
            self.assertEqual(
                tgt.applied_fks,
                ["rdam_sync.fact_detail->rdam_sync.fact_order", "rdam_sync.fact_order->rdam_sync.dim_cust"],
            )

            # 实时进度观测到 >=2 并行表 + 单调递进
            self.assertGreaterEqual(observed_max["workers"], 2)
            self.assertGreaterEqual(observed_max["tables"], 2)
            for i in range(1, len(prog_samples)):
                self.assertGreaterEqual(prog_samples[i][0], prog_samples[i - 1][0])
                self.assertGreaterEqual(prog_samples[i][1], prog_samples[i - 1][1])
            # 会话复用：Phase 0 (1) + Pass 1 (3 workers, NOT 4!) + Pass 2 (1) = 5 sessions
            self.assertEqual(tgt.rw_sessions_opened, 5)
            self.assertTrue(AuditService(self.ctx.store).get_run_detail(sync_res["run_id"])["digest_valid"])

            # 5. restore_snapshot execute() 对已有数据目标表并发执行 BACKUP_REBUILD + 回插 + Pass 2 FK
            for t in expected_order:
                tgt.tables[("rdam_sync", t)]["rows"] = 10
            tgt._pass1_barrier_fired.clear()
            tgt.pass1_barrier = threading.Barrier(3, timeout=5.0)
            tgt.events.clear()
            tgt.applied_fks.clear()
            tgt.schema_create_calls.clear()

            rest_res = svc.execute_ddl_sync(
                {
                    "mode": "restore_snapshot",
                    "target_connection_id": "pg_tgt",
                    "snapshot_id": snap_id,
                    "confirm_restore": True,
                    "options": {
                        "concurrency": 3,
                        "target_schema_override": "rdam_sync",
                        "existing_table_policy": "backup_rebuild",
                    },
                },
                task_id="tsk_ddl_restore_mt",
            )
            self.assertEqual(rest_res["status"], "SUCCESS", rest_res)
            self.assertEqual(rest_res["summary"]["rebuilt_count"], 4)
            self.assertEqual(rest_res["summary"]["total_inserted_rows"], 40)
            self.assertEqual(rest_res["summary"]["fk_succeeded"], 2)
            # 确定性表顺序与备份表顺序
            self.assertEqual([t["table_name"] for t in rest_res["tables"]], expected_order)
            self.assertEqual(
                [b["origin_fq_name"] for b in rest_res["backup_tables"]],
                [f"rdam_sync.{t}" for t in expected_order],
            )
            # Schema 已存在，不再重复 CREATE SCHEMA
            self.assertEqual(tgt.schema_create_calls, [])
            # Pass 2 仍严格晚于全部 Pass 1
            p1_done = [seq for seq, kind, _ in tgt.events if kind == "PASS1_COMMIT"]
            p2_fks = [seq for seq, kind, _ in tgt.events if kind == "PASS2_FK"]
            self.assertLess(max(p1_done), min(p2_fks))
            self.assertTrue(AuditService(self.ctx.store).get_run_detail(rest_res["run_id"])["digest_valid"])

    def test_ddl_sync_sqlite_writable_auto_downgrade(self) -> None:
        self.ctx.connection_hub._profiles["conn_target_sqlite"] = types.SimpleNamespace(
            connection_id="conn_target_sqlite",
            name="目标 SQLite 沙箱",
            db_type="SQLITE",
            host="",
            port=0,
            dbname="ddl_target_conc",
            default_schema="main",
            sqlite_path=self.target_db_path,
            standard_format="AUTO",
        )
        orig_ro = self.ctx.connection_hub.readonly_session

        @contextlib.contextmanager
        def _multi_ro(cid: str, timeout_sec: int = 12):
            if cid == "conn_target_sqlite":
                c = sqlite3.connect(f"file:{self.target_db_path}?mode=ro", uri=True, timeout=10.0)
                c.row_factory = sqlite3.Row
                c.execute("PRAGMA query_only = ON;")
                try:
                    yield c
                finally:
                    c.close()
                return
            with orig_ro(cid, timeout_sec=timeout_sec) as raw:
                yield raw

        self.ctx.connection_hub.readonly_session = _multi_ro
        try:
            plan_resp = self.client.post(
                "/api/modules/toolkit/tools/ddl-sync/plan",
                json={
                    "mode": "direct_sync",
                    "source_connection_id": "conn_demo_sqlite",
                    "target_connection_id": "conn_target_sqlite",
                    "selected_tables": ["main.ddl_t1", "main.ddl_t2", "main.ddl_t3"],
                    "options": {"concurrency": 4},
                },
            )
            self.assertEqual(plan_resp.status_code, 200)
            plan = plan_resp.json()
            self.assertEqual(plan["requested_concurrency"], 4)
            self.assertEqual(plan["effective_concurrency"], 1)
            self.assertIn("SQLite", plan["concurrency_note"])

            exec_resp = self.client.post(
                "/api/modules/toolkit/tools/ddl-sync/execute?task_id=tsk_ddl_sqlite_dg",
                json={
                    "mode": "direct_sync",
                    "source_connection_id": "conn_demo_sqlite",
                    "target_connection_id": "conn_target_sqlite",
                    "selected_tables": ["main.ddl_t1", "main.ddl_t2", "main.ddl_t3"],
                    "confirm_restore": True,
                    "options": {"concurrency": 4},
                },
            )
            self.assertEqual(exec_resp.status_code, 200)
            ex = exec_resp.json()
            self.assertEqual(ex["status"], "SUCCESS", ex)
            self.assertEqual(ex["summary"]["created_count"], 3)
            self.assertEqual(ex["summary"]["requested_concurrency"], 4)
            self.assertEqual(ex["summary"]["effective_concurrency"], 1)
            self.assertIn("SQLite", ex["summary"]["concurrency_note"])
            self.assertIn("SQLite", ex["report_text"])

            detail = self.client.get(f"/api/modules/toolkit/audit/runs/{ex['run_id']}").json()
            self.assertTrue(detail["digest_valid"])
        finally:
            self.ctx.connection_hub.readonly_session = orig_ro

    def test_ddl_sync_concurrent_fail_fast_and_cancel(self) -> None:
        base_cols = [("id", "integer", True), ("val", "text", False)]
        src = _FakeDdlPgCluster(
            schemas=["rdam"],
            tables={
                ("rdam", f"tbl_{i}"): {
                    "cols": base_cols,
                    "fks": [("fk_self", f"FOREIGN KEY (id) REFERENCES rdam.tbl_{i}(id)")] if i == 1 else [],
                    "rows": 2,
                }
                for i in range(1, 6)
            },
        )
        tgt_ff = _FakeDdlPgCluster(schemas=["rdam"], tables={})
        tgt_ff.pass1_barrier = threading.Barrier(2, timeout=5.0)
        tgt_ff.pass1_barrier_tables = {"tbl_1", "tbl_2"}
        tgt_ff.fail_on_create = {"tbl_1": "simulated syntax error on tbl_1"}
        tgt_ff.pass1_delays = {"tbl_2": 0.03}

        with self._mount_ddl_pg_clusters("pg_src2", src, "pg_tgt_ff", tgt_ff):
            svc = ToolkitService(self.ctx)
            # 1. continue_on_error=False -> fail-fast must NOT report CANCELLED
            res_ff = svc.execute_ddl_sync(
                {
                    "mode": "direct_sync",
                    "source_connection_id": "pg_src2",
                    "target_connection_id": "pg_tgt_ff",
                    "selected_tables": [f"rdam.tbl_{i}" for i in range(1, 6)],
                    "confirm_restore": True,
                    "options": {"concurrency": 2, "continue_on_error": False},
                },
                task_id="tsk_ddl_ff",
            )
            self.assertIn(res_ff["status"], ("FAILED", "PARTIAL"))
            self.assertNotEqual(res_ff["status"], "CANCELLED")
            prog_ff = DDL_SYNC_PROGRESS_STORE.get("tsk_ddl_ff")
            self.assertIsNotNone(prog_ff)
            st_ff = {t["fq_name"]: t["status"] for t in prog_ff["tables"]}  # type: ignore[index]
            self.assertEqual(st_ff["rdam.tbl_1"], "FAILED")
            self.assertNotIn("CANCELLED", st_ff.values())
            self.assertIn("SKIPPED", st_ff.values())
            self.assertTrue(AuditService(self.ctx.store).get_run_detail(res_ff["run_id"])["digest_valid"])

        # 2. cancel_check mid-Pass 1 -> status == CANCELLED, Pass 2 FKs skipped, unstarted marked CANCELLED
        tgt_cn = _FakeDdlPgCluster(schemas=["rdam"], tables={})
        tgt_cn.pass1_barrier = threading.Barrier(2, timeout=5.0)
        tgt_cn.pass1_barrier_tables = {"tbl_1", "tbl_2"}
        cancel_ev = threading.Event()
        tgt_cn.on_pass1_barrier_passed = lambda: cancel_ev.set()

        with self._mount_ddl_pg_clusters("pg_src2", src, "pg_tgt_cn", tgt_cn):
            svc = ToolkitService(self.ctx)
            res_cn = svc.execute_ddl_sync(
                {
                    "mode": "direct_sync",
                    "source_connection_id": "pg_src2",
                    "target_connection_id": "pg_tgt_cn",
                    "selected_tables": [f"rdam.tbl_{i}" for i in range(1, 6)],
                    "confirm_restore": True,
                    "options": {"concurrency": 2},
                },
                task_id="tsk_ddl_cn",
                cancel_check=cancel_ev.is_set,
            )
            self.assertEqual(res_cn["status"], "CANCELLED")
            self.assertEqual(res_cn["summary"]["fk_succeeded"], 0)
            self.assertEqual(tgt_cn.applied_fks, [])
            prog_cn = DDL_SYNC_PROGRESS_STORE.get("tsk_ddl_cn")
            self.assertIsNotNone(prog_cn)
            st_cn = {t["fq_name"]: t["status"] for t in prog_cn["tables"]}  # type: ignore[index]
            self.assertIn("CANCELLED", st_cn.values())
            self.assertTrue(AuditService(self.ctx.store).get_run_detail(res_cn["run_id"])["digest_valid"])


class TestBrokenSessionReplacementAndReconnect(unittest.TestCase):
    """验证 run_parallel_with_sessions 对损坏会话自动替换、状态重置与 worker_local.reconnect_session()."""

    def test_broken_session_auto_replacement_and_explicit_reconnect_in_parallel_and_seq(self) -> None:
        from backend.concurrency import WORKER_LOCAL

        seq_num = {"n": 0}
        closed_ids: List[int] = []
        guard = threading.Lock()

        class _FakeSess:
            def __init__(self, sid: int) -> None:
                self.sid = sid
                self.is_broken = False

            def mark_broken(self) -> None:
                self.is_broken = True

        @contextlib.contextmanager
        def factory():
            with guard:
                seq_num["n"] += 1
                s = _FakeSess(seq_num["n"])
            try:
                yield s
            finally:
                with guard:
                    closed_ids.append(s.sid)

        wloc = threading.local()

        def worker(idx: int, item: str, sess: _FakeSess) -> Tuple[str, int, int]:
            if not hasattr(wloc, "applied_session_sets"):
                wloc.applied_session_sets = set()
            if idx == 0:
                wloc.applied_session_sets.add("set transaction.type=inceptor")
                wloc.last_storage_engine = "ORC_ACID"
                sess.mark_broken()
                return (item, sess.sid, len(wloc.applied_session_sets))
            if idx == 2:
                # 显式触发 worker_local.reconnect_session()，获得全新会话
                fresh = wloc.reconnect_session()
                return (item, fresh.sid, len(wloc.applied_session_sets))
            # idx == 1 应已自动换上全新会话且状态已清零
            return (item, sess.sid, len(wloc.applied_session_sets))

        # 顺序路径 (max_workers=1)
        out_seq = run_parallel_with_sessions(
            ["t0", "t1", "t2"],
            max_workers=1,
            session_factory=factory,
            worker_fn=worker,
            worker_local=wloc,
        )
        self.assertEqual(len(out_seq), 3)
        sid0 = out_seq[0][1]  # type: ignore[index]
        sid1 = out_seq[1][1]  # type: ignore[index]
        sid2 = out_seq[2][1]  # type: ignore[index]
        self.assertNotEqual(sid0, sid1, msg="损坏会话后下一项必须自动替换为新会话")
        self.assertEqual(out_seq[1][2], 0, msg="自动换会话后 applied_session_sets 必须已清空")  # type: ignore[index]
        self.assertNotEqual(sid1, sid2, msg="显式 reconnect_session() 必须返回新会话")
        self.assertEqual(sorted(closed_ids), sorted([sid0, sid1, sid2]))

        # 并行路径 + tuple 会话 ((sess, dialect)) 损坏自动替换
        tuple_opened: List[int] = []
        tuple_closed: List[int] = []

        @contextlib.contextmanager
        def tuple_factory():
            with guard:
                seq_num["n"] += 1
                s = _FakeSess(seq_num["n"])
                tuple_opened.append(s.sid)
            try:
                yield (s, "dialect_stub")
            finally:
                with guard:
                    tuple_closed.append(s.sid)

        def tuple_worker(idx: int, item: str, pair: Tuple[_FakeSess, str]) -> int:
            s, _ = pair
            if idx == 0:
                s.mark_broken()
                raise TimeoutError("boom_broken")
            if idx == 1:
                self.assertTrue(callable(getattr(WORKER_LOCAL, "reconnect_session", None)))
            return s.sid

        res_par = run_parallel_with_sessions(
            ["a", "b", "c", "d"],
            max_workers=2,
            session_factory=tuple_factory,
            worker_fn=tuple_worker,
            on_worker_error=lambda idx, item, exc: -1,
        )
        self.assertEqual(res_par[0], -1)
        self.assertTrue(all(isinstance(x, int) and x > 0 for x in res_par[1:]))
        # 至少打开了 3 个会话（2 初始 + 1 自动替换），且全部干净关闭
        self.assertGreaterEqual(len(tuple_opened), 3)
        self.assertEqual(sorted(tuple_opened), sorted(tuple_closed))


if __name__ == "__main__":
    unittest.main()
