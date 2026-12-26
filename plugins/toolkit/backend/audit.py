"""本地不可变审计账本服务（private SQLite + SHA-256 完整性摘要 + 多格式导出）(audit.py)."""

from __future__ import annotations

import csv
import datetime
import hashlib
import io
import json
import threading
import uuid
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

AUDIT_RUNS_TABLE = "plg_toolkit_audit_runs"
AUDIT_ITEMS_TABLE = "plg_toolkit_audit_items"
_AUDIT_DB_LOCK = threading.RLock()


def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _elapsed_ms_between(started_at: str, finished_at: str) -> int:
    """计算两个 'YYYY-MM-DD HH:MM:SS' 时间戳之间的毫秒差（解析失败返回 0，最小为 0）."""
    try:
        t0 = datetime.datetime.strptime(str(started_at or "").strip(), "%Y-%m-%d %H:%M:%S")
        t1 = datetime.datetime.strptime(str(finished_at or "").strip(), "%Y-%m-%d %H:%M:%S")
        return max(0, int(round((t1 - t0).total_seconds() * 1000.0)))
    except Exception:
        return 0


def sanitize_formula_cell(val: Any) -> Any:
    """防止 Excel / CSV 公式注入（=, +, -, @, Tab, CR 开头字符串自动前置单引号）."""
    if isinstance(val, str) and val and val[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + val
    return val


def compute_audit_digest(run_row: Dict[str, Any], items: Sequence[Dict[str, Any]]) -> str:
    """基于规范化主单关键字段与有序明细项计算 SHA-256 防篡改完整性摘要."""
    canonical = {
        "run_id": str(run_row.get("run_id") or ""),
        "parent_run_id": str(run_row.get("parent_run_id") or ""),
        "tool_id": str(run_row.get("tool_id") or ""),
        "tool_version": str(run_row.get("tool_version") or ""),
        "connection_id": str(run_row.get("connection_id") or ""),
        "db_type": str(run_row.get("db_type") or ""),
        "connection_target_snapshot": str(run_row.get("connection_target_snapshot") or ""),
        "target_connection_id": str(run_row.get("target_connection_id") or ""),
        "status": str(run_row.get("status") or ""),
        "error_message": str(run_row.get("error_message") or ""),
        "params_json": str(run_row.get("params_json") or "{}"),
        "options_json": str(run_row.get("options_json") or "{}"),
        "matched_tables": int(run_row.get("matched_tables") or 0),
        "succeeded_tables": int(run_row.get("succeeded_tables") or 0),
        "failed_tables": int(run_row.get("failed_tables") or 0),
        "skipped_tables": int(run_row.get("skipped_tables") or 0),
        "total_deleted_rows": int(run_row.get("total_deleted_rows") or 0),
        "total_inserted_rows": int(run_row.get("total_inserted_rows") or 0),
        "total_truncated_partitions": int(run_row.get("total_truncated_partitions") or 0),
        "total_added_partitions": int(run_row.get("total_added_partitions") or 0),
        "total_split_partitions": int(run_row.get("total_split_partitions") or 0),
        "started_at": str(run_row.get("started_at") or ""),
        "finished_at": str(run_row.get("finished_at") or ""),
        "items": [
            {
                "seq": int(it.get("seq") or 0),
                "schema_name": str(it.get("schema_name") or ""),
                "table_name": str(it.get("table_name") or ""),
                "target_date": str(it.get("target_date") or ""),
                "phase": str(it.get("phase") or ""),
                "action_type": str(it.get("action_type") or ""),
                "status": str(it.get("status") or ""),
                "affected_rows": int(it.get("affected_rows") or 0),
                "executed_sql": str(it.get("executed_sql") or ""),
                "error_message": str(it.get("error_message") or ""),
            }
            for it in sorted(
                items,
                key=lambda x: (int(x.get("seq") or 0), str(x.get("item_id") or "")),
            )
        ],
    }
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class AuditService:
    """仅追加、不可删改的私有库审计账本（跨工作区永久保留）."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self.ensure_schema(store)

    @staticmethod
    def ensure_schema(store: Any) -> None:
        with _AUDIT_DB_LOCK:
            store.register_table_schema(
                AUDIT_RUNS_TABLE,
                f"""
                CREATE TABLE IF NOT EXISTS {AUDIT_RUNS_TABLE} (
                    run_id TEXT PRIMARY KEY,
                    parent_run_id TEXT NOT NULL DEFAULT '',
                    task_id TEXT NOT NULL DEFAULT '',
                    tool_id TEXT NOT NULL,
                    tool_version TEXT NOT NULL DEFAULT '1.0.0',
                    connection_id TEXT NOT NULL,
                    connection_name TEXT NOT NULL DEFAULT '',
                    db_type TEXT NOT NULL DEFAULT '',
                    connection_target_snapshot TEXT NOT NULL DEFAULT '',
                    target_connection_id TEXT NOT NULL DEFAULT '',
                    target_connection_name TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'RUNNING',
                    params_json TEXT NOT NULL DEFAULT '{{}}',
                    options_json TEXT NOT NULL DEFAULT '{{}}',
                    plan_snapshot_json TEXT NOT NULL DEFAULT '{{}}',
                    matched_tables INTEGER NOT NULL DEFAULT 0,
                    succeeded_tables INTEGER NOT NULL DEFAULT 0,
                    failed_tables INTEGER NOT NULL DEFAULT 0,
                    skipped_tables INTEGER NOT NULL DEFAULT 0,
                    total_deleted_rows INTEGER NOT NULL DEFAULT 0,
                    total_inserted_rows INTEGER NOT NULL DEFAULT 0,
                    total_truncated_partitions INTEGER NOT NULL DEFAULT 0,
                    total_added_partitions INTEGER NOT NULL DEFAULT 0,
                    total_split_partitions INTEGER NOT NULL DEFAULT 0,
                    started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL DEFAULT '',
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    report_text TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    audit_digest TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_plg_toolkit_runs_started ON {AUDIT_RUNS_TABLE}(started_at DESC);
                CREATE INDEX IF NOT EXISTS idx_plg_toolkit_runs_tool ON {AUDIT_RUNS_TABLE}(tool_id, status);
                """,
                [
                    ("parent_run_id", "TEXT NOT NULL DEFAULT ''"),
                    ("task_id", "TEXT NOT NULL DEFAULT ''"),
                    ("tool_version", "TEXT NOT NULL DEFAULT '1.0.0'"),
                    ("connection_name", "TEXT NOT NULL DEFAULT ''"),
                    ("db_type", "TEXT NOT NULL DEFAULT ''"),
                    ("connection_target_snapshot", "TEXT NOT NULL DEFAULT ''"),
                    ("target_connection_id", "TEXT NOT NULL DEFAULT ''"),
                    ("target_connection_name", "TEXT NOT NULL DEFAULT ''"),
                    ("params_json", "TEXT NOT NULL DEFAULT '{}'"),
                    ("options_json", "TEXT NOT NULL DEFAULT '{}'"),
                    ("plan_snapshot_json", "TEXT NOT NULL DEFAULT '{}'"),
                    ("matched_tables", "INTEGER NOT NULL DEFAULT 0"),
                    ("succeeded_tables", "INTEGER NOT NULL DEFAULT 0"),
                    ("failed_tables", "INTEGER NOT NULL DEFAULT 0"),
                    ("skipped_tables", "INTEGER NOT NULL DEFAULT 0"),
                    ("total_deleted_rows", "INTEGER NOT NULL DEFAULT 0"),
                    ("total_inserted_rows", "INTEGER NOT NULL DEFAULT 0"),
                    ("total_truncated_partitions", "INTEGER NOT NULL DEFAULT 0"),
                    ("total_added_partitions", "INTEGER NOT NULL DEFAULT 0"),
                    ("total_split_partitions", "INTEGER NOT NULL DEFAULT 0"),
                    ("finished_at", "TEXT NOT NULL DEFAULT ''"),
                    ("duration_ms", "INTEGER NOT NULL DEFAULT 0"),
                    ("report_text", "TEXT NOT NULL DEFAULT ''"),
                    ("error_message", "TEXT NOT NULL DEFAULT ''"),
                    ("audit_digest", "TEXT NOT NULL DEFAULT ''"),
                ],
                scope="private",
            )
            store.register_table_schema(
                AUDIT_ITEMS_TABLE,
                f"""
                CREATE TABLE IF NOT EXISTS {AUDIT_ITEMS_TABLE} (
                    item_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    schema_name TEXT NOT NULL DEFAULT '',
                    table_name TEXT NOT NULL DEFAULT '',
                    target_date TEXT NOT NULL DEFAULT '',
                    phase TEXT NOT NULL DEFAULT '',
                    action_type TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT '',
                    affected_rows INTEGER NOT NULL DEFAULT 0,
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    executed_sql TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_plg_toolkit_items_run_seq ON {AUDIT_ITEMS_TABLE}(run_id, seq);
                """,
                [
                    ("schema_name", "TEXT NOT NULL DEFAULT ''"),
                    ("table_name", "TEXT NOT NULL DEFAULT ''"),
                    ("target_date", "TEXT NOT NULL DEFAULT ''"),
                    ("phase", "TEXT NOT NULL DEFAULT ''"),
                    ("action_type", "TEXT NOT NULL DEFAULT ''"),
                    ("status", "TEXT NOT NULL DEFAULT ''"),
                    ("affected_rows", "INTEGER NOT NULL DEFAULT 0"),
                    ("duration_ms", "INTEGER NOT NULL DEFAULT 0"),
                    ("executed_sql", "TEXT NOT NULL DEFAULT ''"),
                    ("error_message", "TEXT NOT NULL DEFAULT ''"),
                    ("created_at", "TEXT NOT NULL DEFAULT ''"),
                ],
                scope="private",
            )

    def list_running_runs(self) -> List[Dict[str, Any]]:
        """线程安全地返回所有仍处于 RUNNING 状态的审计主单（已反序列化 JSON 字段）."""
        with _AUDIT_DB_LOCK:
            with self.store.module_db(scope="private") as conn:
                rows = conn.execute(
                    f"SELECT * FROM {AUDIT_RUNS_TABLE} WHERE status = 'RUNNING' ORDER BY started_at DESC, run_id DESC"
                ).fetchall()
        return [self._hydrate_run(dict(r)) for r in rows]

    def find_run(self, run_id_or_task_id: str) -> Optional[Dict[str, Any]]:
        """按 run_id 或 task_id 查找最新一条审计主单（未命中返回 None）."""
        key = str(run_id_or_task_id or "").strip()
        if not key:
            return None
        with _AUDIT_DB_LOCK:
            with self.store.module_db(scope="private") as conn:
                row = conn.execute(
                    f"SELECT * FROM {AUDIT_RUNS_TABLE} WHERE run_id = ?",
                    (key,),
                ).fetchone()
                if row is None:
                    row = conn.execute(
                        f"SELECT * FROM {AUDIT_RUNS_TABLE} WHERE task_id = ? ORDER BY started_at DESC, run_id DESC LIMIT 1",
                        (key,),
                    ).fetchone()
        return self._hydrate_run(dict(row)) if row is not None else None

    def reconcile_running_run(
        self,
        run_id: str,
        *,
        status: str = "INTERRUPTED",
        error_message: str = "",
        duration_ms: Optional[int] = None,
    ) -> bool:
        """将仍处于 RUNNING 状态的单条审计主单安全收敛至终态并重算 SHA-256 摘要.

        若主单不存在或已处于终态（status != 'RUNNING'），绝不修改历史不可变记录，直接返回 False。
        """
        rid = str(run_id or "").strip()
        if not rid:
            return False
        target_status = str(status or "INTERRUPTED").strip().upper() or "INTERRUPTED"
        finished_at = _now_str()
        log_payload: Optional[Tuple[str, str]] = None

        with _AUDIT_DB_LOCK:
            with self.store.module_db(scope="private") as conn:
                row = conn.execute(
                    f"SELECT * FROM {AUDIT_RUNS_TABLE} WHERE run_id = ?",
                    (rid,),
                ).fetchone()
                if not row:
                    return False
                rdict = dict(row)
                if str(rdict.get("status") or "").strip().upper() != "RUNNING":
                    return False

                eff_duration_ms = (
                    max(0, int(duration_ms))
                    if duration_ms is not None
                    else _elapsed_ms_between(str(rdict.get("started_at") or ""), finished_at)
                )
                eff_error = str(error_message or "").strip() or str(rdict.get("error_message") or "").strip()

                rdict["status"] = target_status
                rdict["finished_at"] = finished_at
                rdict["duration_ms"] = eff_duration_ms
                rdict["error_message"] = eff_error

                items = [
                    dict(ir)
                    for ir in conn.execute(
                        f"SELECT * FROM {AUDIT_ITEMS_TABLE} WHERE run_id = ? ORDER BY seq ASC, item_id ASC",
                        (rid,),
                    ).fetchall()
                ]
                digest = compute_audit_digest(rdict, items)
                rdict["audit_digest"] = digest

                cur = conn.execute(
                    f"""
                    UPDATE {AUDIT_RUNS_TABLE}
                    SET status = ?, finished_at = ?, duration_ms = ?, error_message = ?, audit_digest = ?
                    WHERE run_id = ? AND status = 'RUNNING'
                    """,
                    (target_status, finished_at, eff_duration_ms, eff_error, digest, rid),
                )
                if cur.rowcount == 0:
                    return False

                target_label = f"toolkit:{rdict.get('connection_name') or rdict.get('connection_id') or ''}"
                log_msg = (
                    f"[{rdict.get('tool_id')}] {rid} 运行态收敛={target_status} | "
                    f"{eff_error or '任务已收敛至终态'} | 耗时 {eff_duration_ms}ms"
                )
                log_payload = (target_label, log_msg)

            if log_payload is not None:
                try:
                    self.store.add_log("WARN", log_payload[0], log_payload[1], "")
                except Exception:
                    pass

        return True

    def mark_stale_running_interrupted(self, active_run_ids: Optional[Iterable[str]] = None) -> int:
        """将未在活跃集合中的遗留 RUNNING 记录安全封存为 INTERRUPTED."""
        active_set = {str(rid).strip() for rid in (active_run_ids or ()) if str(rid or "").strip()}
        updated = 0
        for rdict in self.list_running_runs():
            rid = str(rdict.get("run_id") or "").strip()
            if not rid or rid in active_set:
                continue
            msg = str(rdict.get("error_message") or "").strip() or "进程异常退出或服务重启，任务已自动标记为 INTERRUPTED"
            if self.reconcile_running_run(rid, status="INTERRUPTED", error_message=msg):
                updated += 1
        return updated

    def create_run(
        self,
        *,
        tool_id: str,
        tool_version: str,
        connection_id: str,
        connection_name: str,
        db_type: str,
        connection_target_snapshot: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
        plan_snapshot: Optional[Dict[str, Any]] = None,
        task_id: str = "",
        parent_run_id: str = "",
        target_connection_id: str = "",
        target_connection_name: str = "",
        run_id: Optional[str] = None,
    ) -> str:
        rid = run_id or f"RUN-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        now = _now_str()
        with _AUDIT_DB_LOCK:
            with self.store.module_db(scope="private") as conn:
                conn.execute(
                    f"""
                    INSERT INTO {AUDIT_RUNS_TABLE} (
                        run_id, parent_run_id, task_id, tool_id, tool_version,
                        connection_id, connection_name, db_type, connection_target_snapshot,
                        target_connection_id, target_connection_name,
                        status, params_json, options_json, plan_snapshot_json,
                        started_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'RUNNING', ?, ?, ?, ?)
                    """,
                    (
                        rid,
                        str(parent_run_id or ""),
                        str(task_id or ""),
                        str(tool_id),
                        str(tool_version or "1.0.0"),
                        str(connection_id),
                        str(connection_name or ""),
                        str(db_type or ""),
                        str(connection_target_snapshot or ""),
                        str(target_connection_id or ""),
                        str(target_connection_name or ""),
                        json.dumps(params or {}, ensure_ascii=False),
                        json.dumps(options or {}, ensure_ascii=False),
                        json.dumps(plan_snapshot or {}, ensure_ascii=False),
                        now,
                    ),
                )
        return rid

    def append_item(
        self,
        *,
        run_id: str,
        seq: int,
        schema_name: str = "",
        table_name: str = "",
        target_date: str = "",
        phase: str = "",
        action_type: str = "",
        status: str = "SUCCESS",
        affected_rows: int = 0,
        duration_ms: int = 0,
        executed_sql: str = "",
        error_message: str = "",
    ) -> str:
        item_id = f"ITM-{uuid.uuid4().hex[:10]}"
        now = _now_str()
        with _AUDIT_DB_LOCK:
            with self.store.module_db(scope="private") as conn:
                conn.execute(
                    f"""
                    INSERT INTO {AUDIT_ITEMS_TABLE} (
                        item_id, run_id, seq, schema_name, table_name, target_date,
                        phase, action_type, status, affected_rows, duration_ms,
                        executed_sql, error_message, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item_id,
                        run_id,
                        int(seq),
                        str(schema_name or ""),
                        str(table_name or ""),
                        str(target_date or ""),
                        str(phase or ""),
                        str(action_type or ""),
                        str(status or ""),
                        int(affected_rows or 0),
                        int(duration_ms or 0),
                        str(executed_sql or ""),
                        str(error_message or ""),
                        now,
                    ),
                )
        return item_id

    def finalize_run(
        self,
        run_id: str,
        *,
        status: str,
        matched_tables: int = 0,
        succeeded_tables: int = 0,
        failed_tables: int = 0,
        skipped_tables: int = 0,
        total_deleted_rows: int = 0,
        total_inserted_rows: int = 0,
        total_truncated_partitions: int = 0,
        total_added_partitions: int = 0,
        total_split_partitions: int = 0,
        duration_ms: int = 0,
        report_text: str = "",
        error_message: str = "",
        plan_snapshot: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        finished_at = _now_str()
        with _AUDIT_DB_LOCK:
            with self.store.module_db(scope="private") as conn:
                row = conn.execute(f"SELECT * FROM {AUDIT_RUNS_TABLE} WHERE run_id = ?", (run_id,)).fetchone()
                if not row:
                    raise ValueError(f"审计主单不存在: {run_id}")
                rdict = dict(row)
                if str(rdict.get("status") or "").strip().upper() != "RUNNING":
                    # 防止已被强收/封存的终态主单被滞留僵尸线程覆盖，严格保护审计不可变性
                    return self._hydrate_run(rdict)
                rdict.update(
                    {
                        "status": str(status),
                        "matched_tables": int(matched_tables),
                        "succeeded_tables": int(succeeded_tables),
                        "failed_tables": int(failed_tables),
                        "skipped_tables": int(skipped_tables),
                        "total_deleted_rows": int(total_deleted_rows),
                        "total_inserted_rows": int(total_inserted_rows),
                        "total_truncated_partitions": int(total_truncated_partitions),
                        "total_added_partitions": int(total_added_partitions),
                        "total_split_partitions": int(total_split_partitions),
                        "finished_at": finished_at,
                        "duration_ms": int(duration_ms),
                        "report_text": str(report_text or ""),
                        "error_message": str(error_message or ""),
                    }
                )
                if plan_snapshot is not None:
                    rdict["plan_snapshot_json"] = json.dumps(plan_snapshot, ensure_ascii=False)
                items = [
                    dict(ir)
                    for ir in conn.execute(
                        f"SELECT * FROM {AUDIT_ITEMS_TABLE} WHERE run_id = ? ORDER BY seq ASC, item_id ASC",
                        (run_id,),
                    ).fetchall()
                ]
                digest = compute_audit_digest(rdict, items)
                rdict["audit_digest"] = digest
                conn.execute(
                    f"""
                    UPDATE {AUDIT_RUNS_TABLE}
                    SET status = ?, matched_tables = ?, succeeded_tables = ?, failed_tables = ?, skipped_tables = ?,
                        total_deleted_rows = ?, total_inserted_rows = ?, total_truncated_partitions = ?,
                        total_added_partitions = ?, total_split_partitions = ?,
                        plan_snapshot_json = ?,
                        finished_at = ?, duration_ms = ?, report_text = ?, error_message = ?, audit_digest = ?
                    WHERE run_id = ? AND status = 'RUNNING'
                    """,
                    (
                        rdict["status"],
                        rdict["matched_tables"],
                        rdict["succeeded_tables"],
                        rdict["failed_tables"],
                        rdict["skipped_tables"],
                        rdict["total_deleted_rows"],
                        rdict["total_inserted_rows"],
                        rdict["total_truncated_partitions"],
                        rdict["total_added_partitions"],
                        rdict["total_split_partitions"],
                        rdict["plan_snapshot_json"],
                        finished_at,
                        rdict["duration_ms"],
                        rdict["report_text"],
                        rdict["error_message"],
                        digest,
                        run_id,
                    ),
                )

            # 同步一条精简摘要到底座全局执行日志
            try:
                lvl = "INFO" if status == "SUCCESS" else ("WARN" if status in ("PARTIAL", "CANCELLED", "TIMEOUT") else "ERROR")
                if rdict.get("tool_id") == "dws_session_guard":
                    msg = (
                        f"[dws_session_guard] {run_id} 状态={status} | 命中 {matched_tables} / 终结 {succeeded_tables} / "
                        f"失败 {failed_tables} / 跳过 {skipped_tables} 进程 | 耗时 {duration_ms}ms"
                    )
                elif rdict.get("tool_id") == "ddl_extract_restore":
                    msg = (
                        f"[ddl_extract_restore] {run_id} 状态={status} | 命中 {matched_tables} / 成功 {succeeded_tables} / "
                        f"失败 {failed_tables} / 跳过 {skipped_tables} 表 | 回插 {total_inserted_rows} 行 | 耗时 {duration_ms}ms"
                    )
                else:
                    msg = (
                        f"[{rdict['tool_id']}] {run_id} 状态={status} | 命中 {matched_tables} / 成功 {succeeded_tables} / "
                        f"失败 {failed_tables} / 跳过 {skipped_tables} | 插入 {total_inserted_rows} 行 | 耗时 {duration_ms}ms"
                    )
                self.store.add_log(lvl, f"toolkit:{rdict['connection_name'] or rdict['connection_id']}", msg, "")
            except Exception:
                pass

        return self._hydrate_run(rdict)

    @staticmethod
    def _hydrate_run(raw: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(raw)
        for jcol, key in (("params_json", "params"), ("options_json", "options"), ("plan_snapshot_json", "plan_snapshot")):
            try:
                out[key] = json.loads(out.get(jcol) or "{}")
            except Exception:
                out[key] = {}
        return out

    def list_runs(
        self,
        *,
        tool_id: str = "",
        connection_id: str = "",
        status: str = "",
        keyword: str = "",
        page: int = 1,
        page_size: int = 30,
    ) -> Dict[str, Any]:
        where: List[str] = []
        args: List[Any] = []
        if tool_id:
            where.append("tool_id = ?")
            args.append(tool_id.strip())
        if connection_id:
            where.append("connection_id = ?")
            args.append(connection_id.strip())
        if status:
            where.append("status = ?")
            args.append(status.strip().upper())
        if keyword:
            kw = f"%{keyword.strip()}%"
            where.append("(run_id LIKE ? OR connection_name LIKE ? OR params_json LIKE ? OR report_text LIKE ?)")
            args.extend([kw, kw, kw, kw])

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        p = max(1, int(page or 1))
        ps = max(1, min(200, int(page_size or 30)))
        offset = (p - 1) * ps

        with _AUDIT_DB_LOCK:
            with self.store.module_db(scope="private") as conn:
                total = int(conn.execute(f"SELECT COUNT(1) FROM {AUDIT_RUNS_TABLE} {where_sql}", args).fetchone()[0])
                rows = conn.execute(
                    f"SELECT * FROM {AUDIT_RUNS_TABLE} {where_sql} ORDER BY started_at DESC, run_id DESC LIMIT ? OFFSET ?",
                    args + [ps, offset],
                ).fetchall()
        return {
            "items": [self._hydrate_run(dict(r)) for r in rows],
            "total": total,
            "page": p,
            "page_size": ps,
        }

    def get_run_detail(self, run_id: str, *, include_items: bool = True) -> Dict[str, Any]:
        with _AUDIT_DB_LOCK:
            with self.store.module_db(scope="private") as conn:
                row = conn.execute(f"SELECT * FROM {AUDIT_RUNS_TABLE} WHERE run_id = ?", (run_id,)).fetchone()
                if not row:
                    raise ValueError(f"审计批次不存在: {run_id}")
                rdict = dict(row)
                items = [
                    dict(ir)
                    for ir in conn.execute(
                        f"SELECT * FROM {AUDIT_ITEMS_TABLE} WHERE run_id = ? ORDER BY seq ASC, item_id ASC",
                        (run_id,),
                    ).fetchall()
                ]
        expected_digest = compute_audit_digest(rdict, items)
        stored_digest = str(rdict.get("audit_digest") or "")
        digest_valid = bool(stored_digest and stored_digest == expected_digest)
        hydrated = self._hydrate_run(rdict)
        hydrated["digest_valid"] = digest_valid
        hydrated["failed_table_names"] = sorted(
            {
                f"{it['schema_name']}.{it['table_name']}" if it.get("schema_name") else it.get("table_name", "")
                for it in items
                if it.get("phase") == "TABLE_SUMMARY" and it.get("status") == "FAILED" and it.get("table_name")
            }
        )
        return {
            "run": hydrated,
            "items": items if include_items else [],
            "item_count": len(items),
            "digest_valid": digest_valid,
        }

    def export_run(self, run_id: str, fmt: str = "xlsx") -> Tuple[bytes, str, str]:
        """导出审计报告，返回 (bytes, filename, media_type). 支持 xlsx / csv / json / txt."""
        detail = self.get_run_detail(run_id, include_items=True)
        run = detail["run"]
        items: List[Dict[str, Any]] = detail["items"]
        norm_fmt = str(fmt or "xlsx").strip().lower()

        if norm_fmt == "json":
            payload = {
                "run": run,
                "items": items,
                "digest_valid": detail["digest_valid"],
                "exported_at": _now_str(),
            }
            data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            return data, f"toolkit_audit_{run_id}.json", "application/json; charset=utf-8"

        if norm_fmt == "txt":
            lines: List[str] = []
            if run.get("report_text"):
                lines.append(run["report_text"])
            else:
                lines.append(f"审计批次: {run_id} | 状态: {run.get('status')}")
            lines.append("")
            lines.append(f"审计完整性校验 (SHA-256): {run.get('audit_digest')} ({'VALID' if detail['digest_valid'] else 'MISMATCH'})")
            lines.append(f"目标连接快照: {run.get('connection_target_snapshot')}")
            if run.get("parent_run_id"):
                lines.append(f"父批次血缘 (重试来源): {run.get('parent_run_id')}")
            lines.append("")
            lines.append("========== 步骤与 SQL 执行明细 ==========")
            for it in items:
                fq = f"{it['schema_name']}.{it['table_name']}" if it.get("schema_name") else it.get("table_name", "")
                lines.append(
                    f"#{it['seq']:04d} [{it['created_at']}] [{it['status']}] {fq} | date={it['target_date']} | "
                    f"{it['phase']}/{it['action_type']} | rows={it['affected_rows']} | {it['duration_ms']}ms"
                )
                if it.get("executed_sql"):
                    lines.append(f"    SQL: {it['executed_sql']}")
                if it.get("error_message"):
                    lines.append(f"    ERR: {it['error_message']}")
            return "\n".join(lines).encode("utf-8"), f"toolkit_audit_{run_id}.txt", "text/plain; charset=utf-8"

        if norm_fmt == "csv":
            buf = io.StringIO()
            writer = csv.writer(buf)
            headers = [
                "序号",
                "时间",
                "Schema",
                "表名",
                "目标日期",
                "阶段",
                "动作类型",
                "状态",
                "影响行数",
                "耗时(ms)",
                "执行SQL",
                "错误信息",
            ]
            writer.writerow(headers)
            for it in items:
                writer.writerow(
                    [
                        sanitize_formula_cell(v)
                        for v in (
                            it["seq"],
                            it["created_at"],
                            it["schema_name"],
                            it["table_name"],
                            it["target_date"],
                            it["phase"],
                            it["action_type"],
                            it["status"],
                            it["affected_rows"],
                            it["duration_ms"],
                            it["executed_sql"],
                            it["error_message"],
                        )
                    ]
                )
            return (
                buf.getvalue().encode("utf-8-sig"),
                f"toolkit_audit_{run_id}.csv",
                "text/csv; charset=utf-8",
            )

        if norm_fmt == "xlsx":
            xlsx_bytes = self._build_xlsx_bytes(run, items, detail["digest_valid"])
            return (
                xlsx_bytes,
                f"toolkit_audit_{run_id}.xlsx",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )

        raise ValueError(f"不支持的审计导出格式: {fmt}（可选 xlsx / csv / json / txt）")

    def _build_xlsx_bytes(self, run: Dict[str, Any], items: List[Dict[str, Any]], digest_valid: bool) -> bytes:
        try:
            import openpyxl
            from openpyxl.styles import Alignment, Font, PatternFill

            wb = openpyxl.Workbook()
            # Sheet 1: 执行汇总
            ws1 = wb.active
            ws1.title = "执行汇总"
            header_font = Font(bold=True, color="FFFFFF")
            header_fill = PatternFill(start_color="0071E3", end_color="0071E3", fill_type="solid")

            ws1.append(["审计项", "内容"])
            for cell in ws1[1]:
                cell.font = header_font
                cell.fill = header_fill

            summary_rows = [
                ("审计批次 ID", run.get("run_id")),
                ("重试父批次 ID", run.get("parent_run_id") or "-"),
                ("工具 ID / 版本", f"{run.get('tool_id')} v{run.get('tool_version')}"),
                ("数据源名称", run.get("connection_name")),
                ("数据库方言", run.get("db_type")),
                ("目标连接快照", run.get("connection_target_snapshot")),
                ("执行状态", run.get("status")),
                ("开始时间", run.get("started_at")),
                ("结束时间", run.get("finished_at")),
                ("总耗时 (ms)", run.get("duration_ms")),
                ("命中表数", run.get("matched_tables")),
                ("成功表数", run.get("succeeded_tables")),
                ("失败表数", run.get("failed_tables")),
                ("跳过表数", run.get("skipped_tables")),
                ("总删除行数", run.get("total_deleted_rows")),
                ("总插入行数", run.get("total_inserted_rows")),
                ("截断分区数", run.get("total_truncated_partitions")),
                ("新建分区数", run.get("total_added_partitions")),
                ("分裂分区数 (SPLIT)", run.get("total_split_partitions")),
                ("入参快照", run.get("params_json")),
                ("选项快照", run.get("options_json")),
                ("SHA-256 防篡改摘要", run.get("audit_digest")),
                ("完整性校验", "通过 (VALID)" if digest_valid else "异常 (MISMATCH)"),
                ("错误信息", run.get("error_message") or ""),
                ("文本汇总报告", run.get("report_text") or ""),
            ]
            for k, v in summary_rows:
                ws1.append([sanitize_formula_cell(k), sanitize_formula_cell(v)])
            ws1.column_dimensions["A"].width = 24
            ws1.column_dimensions["B"].width = 92
            for row in ws1.iter_rows(min_row=2):
                row[1].alignment = Alignment(wrap_text=True, vertical="top")

            # Sheet 2: 步骤与 SQL 明细
            ws2 = wb.create_sheet(title="步骤与SQL明细")
            detail_headers = [
                "序号",
                "时间",
                "Schema",
                "表名",
                "目标日期",
                "阶段",
                "动作类型",
                "状态",
                "影响行数",
                "耗时(ms)",
                "执行SQL",
                "错误信息",
            ]
            ws2.append(detail_headers)
            for cell in ws2[1]:
                cell.font = header_font
                cell.fill = header_fill
            for it in items:
                ws2.append(
                    [
                        sanitize_formula_cell(v)
                        for v in (
                            it["seq"],
                            it["created_at"],
                            it["schema_name"],
                            it["table_name"],
                            it["target_date"],
                            it["phase"],
                            it["action_type"],
                            it["status"],
                            it["affected_rows"],
                            it["duration_ms"],
                            it["executed_sql"],
                            it["error_message"],
                        )
                    ]
                )
            widths = [8, 20, 16, 26, 13, 14, 20, 12, 12, 11, 72, 36]
            for idx, w in enumerate(widths, start=1):
                col_letter = openpyxl.utils.get_column_letter(idx)
                ws2.column_dimensions[col_letter].width = w

            out = io.BytesIO()
            wb.save(out)
            return out.getvalue()
        except ImportError:
            # 若精简运行环境缺少 openpyxl，尝试调用平台底座 excel_io
            try:
                from core.platform import excel_io  # type: ignore

                if hasattr(excel_io, "export_tabular_xlsx_bytes"):
                    cols = ["序号", "时间", "Schema", "表名", "目标日期", "阶段", "动作类型", "状态", "影响行数", "耗时(ms)", "执行SQL", "错误信息"]
                    rows = [
                        [
                            it["seq"],
                            it["created_at"],
                            it["schema_name"],
                            it["table_name"],
                            it["target_date"],
                            it["phase"],
                            it["action_type"],
                            it["status"],
                            it["affected_rows"],
                            it["duration_ms"],
                            it["executed_sql"],
                            it["error_message"],
                        ]
                        for it in items
                    ]
                    return excel_io.export_tabular_xlsx_bytes(cols, rows, sheet_title="步骤与SQL明细")
            except Exception:
                pass
            raise RuntimeError("当前 Python 环境未安装 openpyxl 且底座未提供 xlsx 导出能力，请改用 CSV / JSON / TXT 导出")
