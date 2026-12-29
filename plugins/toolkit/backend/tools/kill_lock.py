"""Tool #2: 表锁清场与会话守护引擎 (rdam.kill_lock 系统化升级, tool_id='dws_session_guard').

核心能力：
- 双引擎精准探测：真实表锁视图 (pgxc_locks / pg_locks) + 活跃查询文本词边界匹配 (pgxc_stat_activity / pg_stat_activity)；
- 彻底修复原存储过程隐患：默认过滤无锁 idle 连接、捕获 idle in transaction 真实持锁、仅当剩余阻塞为 0 时推进静默倒计时、
  连续权限拒绝自动熔断杜绝假清场、严格校验 CN 节点名与 PID 防注入；
- 支持「持续守护清场」（完整复刻连续静默 N 秒释放 + 超时兜底 + 0.2s 粒度响应停止）与「单次精准查杀」（支持全库阻塞扫描）；
- 全程写入不可变审计账本 (SHA-256) 并输出经典文本审计报告。
"""

from __future__ import annotations

import datetime
import inspect
import re
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ..audit import AuditService
from ..db_session import (
    get_connection_profile_snapshot,
    open_readonly_session,
    open_writable_session,
)
from ..run_lifecycle import (
    RunLifecycleGuard,
    acquire_table_locks_safely,
    register_progress_terminator,
)
from ..dialects import create_dialect_adapter
from ..dialects.base import make_short_query, match_query_against_tables, validate_pid
from ..dialects.dws import DwsDialectAdapter
from .base import BaseTool, ToolCategory, ToolDescriptor

_WRITE_SQL_RE = re.compile(
    r"\b(?:UPDATE|DELETE|INSERT|MERGE|ALTER|TRUNCATE|DROP|COPY|VACUUM|REINDEX|CLUSTER)\b",
    re.IGNORECASE,
)
_VALID_MODES = frozenset({"guard", "single"})
_VALID_ACTION_MODES = frozenset({"terminate", "cancel"})
_VALID_MATCH_MODES = frozenset({"word_boundary", "fuzzy_ilike"})
_INCEPTOR_DB_TYPES = frozenset({"INCEPTOR", "ARGODB"})
_SAFE_INCEPTOR_TARGET_RE = re.compile(r"^[A-Za-z0-9_.:@/-]{1,160}$")

DEFAULT_KILL_LOCK_OPTIONS: Dict[str, Any] = {
    "mode": "guard",  # guard | single
    "action_mode": "terminate",  # terminate | cancel
    "quiet_seconds": 10,
    "max_timeout_sec": 300,
    "poll_interval_sec": 1.0,
    "match_mode": "word_boundary",  # word_boundary | fuzzy_ilike
    "include_idle": False,
    "same_database_only": True,
    "min_duration_sec": 0,
    "exclude_users": [],
    "exclude_apps": [],
    "exclude_ips": [],
    "simulate_demo": False,
}


def _now_hms() -> str:
    return datetime.datetime.now().strftime("%H:%M:%S")


def _format_duration_sec(ms: int) -> str:
    return f"{round(max(0, ms) / 1000.0, 2):.2f}s"


def _normalize_str_list(raw: Any) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        tokens = re.split(r"[,，;\n]+", raw)
    elif isinstance(raw, (list, tuple, set)):
        tokens = [str(x) for x in raw]
    else:
        return []
    out: List[str] = []
    for t in tokens:
        s = t.strip()
        if s and s not in out:
            out.append(s)
    return out


def _merge_options(raw_opts: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    merged = dict(DEFAULT_KILL_LOCK_OPTIONS)
    if isinstance(raw_opts, dict):
        for k, v in raw_opts.items():
            if v is not None:
                merged[k] = v

    mode = str(merged.get("mode") or "guard").strip().lower()
    if mode not in _VALID_MODES:
        raise ValueError(f"非法清场模式 [{mode}]，可选: guard / single")
    merged["mode"] = mode

    action_mode = str(merged.get("action_mode") or "terminate").strip().lower()
    if action_mode not in _VALID_ACTION_MODES:
        raise ValueError(f"非法查杀动作 [{action_mode}]，可选: terminate / cancel")
    merged["action_mode"] = action_mode

    match_mode = str(merged.get("match_mode") or "word_boundary").strip().lower()
    if match_mode not in _VALID_MATCH_MODES:
        raise ValueError(f"非法匹配精度 [{match_mode}]，可选: word_boundary / fuzzy_ilike")
    merged["match_mode"] = match_mode

    merged["quiet_seconds"] = max(3, min(120, int(merged.get("quiet_seconds") or 10)))
    merged["max_timeout_sec"] = max(10, min(3600, int(merged.get("max_timeout_sec") or 300)))
    raw_interval = float(merged.get("poll_interval_sec") or 1.0)
    merged["poll_interval_sec"] = max(0.05, min(10.0, raw_interval))
    merged["min_duration_sec"] = max(0, min(86400, int(merged.get("min_duration_sec") or 0)))
    merged["include_idle"] = bool(merged.get("include_idle", False))
    merged["same_database_only"] = bool(merged.get("same_database_only", True))
    merged["simulate_demo"] = bool(merged.get("simulate_demo", False))
    merged["exclude_users"] = _normalize_str_list(merged.get("exclude_users"))
    merged["exclude_apps"] = _normalize_str_list(merged.get("exclude_apps"))
    merged["exclude_ips"] = _normalize_str_list(merged.get("exclude_ips"))
    return merged


def parse_target_tables(selected_tables: Sequence[str], table_patterns: str) -> List[Tuple[str, str, str]]:
    """解析目标表为去重后的 [(schema_name, table_name, display_name), ...]."""
    raw_tokens: List[str] = [str(t).strip() for t in (selected_tables or ()) if str(t).strip()]
    for tok in re.split(r"[,，;\n]+", str(table_patterns or "")):
        s = tok.strip()
        if s:
            raw_tokens.append(s)

    out: List[Tuple[str, str, str]] = []
    seen: set[Tuple[str, str]] = set()
    for raw in raw_tokens:
        clean = raw.strip().strip('"').strip("`")
        if not clean:
            continue
        if "." in clean:
            sch, tbl = clean.split(".", 1)
            sch = sch.strip().strip('"').strip("`")
            tbl = tbl.strip().strip('"').strip("`")
        else:
            sch, tbl = "", clean
        if not tbl:
            continue
        key = (sch.lower(), tbl.lower())
        if key in seen:
            continue
        seen.add(key)
        disp = f"{sch}.{tbl}" if sch else tbl
        out.append((sch, tbl, disp))
    return out


class _KillLockProgressStore:
    """线程安全的表锁清场实时状态缓存（供前端 SVG 静默倒计时圆环与实时流水轮询）."""

    def __init__(self, max_entries: int = 64) -> None:
        self._lock = threading.Lock()
        self._max_entries = max_entries
        self._items: Dict[str, Dict[str, Any]] = {}

    def init_run(
        self,
        key: str,
        *,
        run_id: str,
        connection_name: str,
        mode: str,
        action_mode: str,
        target_tables: List[str],
        quiet_target_sec: int,
        max_timeout_sec: int,
    ) -> None:
        if not key:
            return
        now = time.monotonic()
        with self._lock:
            if len(self._items) >= self._max_entries:
                oldest = sorted(self._items.items(), key=lambda kv: kv[1].get("_ts", 0.0))
                for k, _ in oldest[: max(1, len(self._items) - self._max_entries + 1)]:
                    self._items.pop(k, None)
            self._items[key] = {
                "_ts": now,
                "_started_mono": now,
                "task_id": key,
                "run_id": run_id,
                "connection_name": connection_name,
                "mode": mode,
                "action_mode": action_mode,
                "target_tables": list(target_tables),
                "status": "RUNNING",
                "phase": "SCANNING",  # SCANNING | KILLING | QUIET_COUNTDOWN | DONE
                "quiet_sec": 0,
                "quiet_target_sec": int(quiet_target_sec),
                "max_timeout_sec": int(max_timeout_sec),
                "poll_round": 0,
                "reset_count": 0,
                "total_killed": 0,
                "total_gone": 0,
                "total_failed": 0,
                "last_loop_killed": 0,
                "last_loop_matched": 0,
                "last_event": "正在连接集群并巡检持锁会话…",
                "active_nodes": [],
                "events": [],
            }

    def update(self, key: str, **fields: Any) -> None:
        if not key:
            return
        with self._lock:
            rec = self._items.get(key)
            if not rec:
                return
            rec["_ts"] = time.monotonic()
            for k, v in fields.items():
                if v is not None and k != "events":
                    rec[k] = v

    def append_event(self, key: str, event: Dict[str, Any]) -> None:
        if not key:
            return
        with self._lock:
            rec = self._items.get(key)
            if not rec:
                return
            rec["_ts"] = time.monotonic()
            ev_list = rec["events"]
            ev_list.insert(0, dict(event))
            if len(ev_list) > 80:
                del ev_list[80:]

    def mark_terminal(self, key: str, status: str, message: str = "") -> None:
        clean_key = str(key or "").strip()
        if not clean_key:
            return
        term_status = str(status or "INTERRUPTED").strip().upper()
        term_msg = str(message or "").strip() or (
            "守护已被用户停止" if term_status == "CANCELLED" else "守护任务已异常中断"
        )
        with self._lock:
            targets: List[Dict[str, Any]] = []
            direct = self._items.get(clean_key)
            if direct is not None:
                targets.append(direct)
            else:
                for rec in self._items.values():
                    if rec.get("run_id") == clean_key or rec.get("task_id") == clean_key:
                        targets.append(rec)
            now = time.monotonic()
            for rec in targets:
                if str(rec.get("status") or "").upper() != "RUNNING":
                    continue
                rec["_ts"] = now
                rec["status"] = term_status
                rec["phase"] = "DONE"
                rec["last_event"] = term_msg

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        if not key:
            return None
        with self._lock:
            rec = self._items.get(key)
            if not rec:
                return None
            elapsed_ms = int((time.monotonic() - float(rec.get("_started_mono", time.monotonic()))) * 1000)
            snap = {k: v for k, v in rec.items() if not k.startswith("_")}
            snap["elapsed_ms"] = max(0, elapsed_ms)
            snap["elapsed_sec"] = round(max(0.0, elapsed_ms / 1000.0), 1)
            snap["events"] = [dict(e) for e in rec["events"]]
            snap["active_nodes"] = list(rec["active_nodes"])
            return snap


KILL_LOCK_PROGRESS_STORE = _KillLockProgressStore()
register_progress_terminator(KILL_LOCK_PROGRESS_STORE.mark_terminal)


class _DwsDemoSimulator:
    """离线 SDK SQLite 沙箱专用 DWS 多 CN 集群仿真器（仅当 db_type=SQLITE 且显式开启 simulate_demo 时使用）."""

    def __init__(self, targets: Sequence[Tuple[str, str, str]]) -> None:
        self._dialect = DwsDialectAdapter(db_type="DWS", default_schema="rdam")
        if targets:
            self._primary_schema = targets[0][0] or "rdam"
            self._primary_table = targets[0][1]
            self._primary_disp = targets[0][2]
        else:
            self._primary_schema = "rdam"
            self._primary_table = "fact_sales"
            self._primary_disp = "rdam.fact_sales"

        self._poll_count = 0
        self._killed_keys: set[str] = set()
        self._wave2_injected = False
        self._initial_sessions: List[Dict[str, Any]] = [
            {
                "session_key": "cn_5001:48201",
                "coorname": "cn_5001",
                "pid": 48201,
                "datname": "dws_prod",
                "usename": "etl_batch",
                "application_name": "kettle_daily",
                "client_ip": "10.20.4.18",
                "state": "idle in transaction",
                "waiting": False,
                "query_sec": 96,
                "xact_sec": 142,
                "duration_sec": 142,
                "query": "SELECT 1 /* 事务未提交但仍持有表级锁 */",
                "short_query": "SELECT 1 /* 事务未提交但仍持有表级锁 */",
                "locks": [
                    {
                        "schema_name": self._primary_schema,
                        "table_name": self._primary_table,
                        "fq_name": self._primary_disp,
                        "mode": "RowExclusiveLock",
                        "granted": True,
                    }
                ],
                "blocking_pids": [],
                "is_self": False,
                "is_same_db": True,
                "is_meta_query": False,
                "lock_source": "pgxc_locks",
            },
            {
                "session_key": "cn_5002:51904",
                "coorname": "cn_5002",
                "pid": 51904,
                "datname": "dws_prod",
                "usename": "bi_report",
                "application_name": "FineBI",
                "client_ip": "10.20.8.42",
                "state": "active",
                "waiting": True,
                "query_sec": 38,
                "xact_sec": 38,
                "duration_sec": 38,
                "query": f"SELECT region, SUM(amt) FROM {self._primary_disp} GROUP BY region ORDER BY 2 DESC",
                "short_query": make_short_query(
                    f"SELECT region, SUM(amt) FROM {self._primary_disp} GROUP BY region ORDER BY 2 DESC", 80
                ),
                "locks": [
                    {
                        "schema_name": self._primary_schema,
                        "table_name": self._primary_table,
                        "fq_name": self._primary_disp,
                        "mode": "AccessShareLock",
                        "granted": True,
                    }
                ],
                "blocking_pids": [],
                "is_self": False,
                "is_same_db": True,
                "is_meta_query": False,
                "lock_source": "pgxc_locks",
            },
            {
                "session_key": "cn_5001:49112",
                "coorname": "cn_5001",
                "pid": 49112,
                "datname": "dws_prod",
                "usename": "app_sync",
                "application_name": "flink_cdc",
                "client_ip": "10.20.5.77",
                "state": "active",
                "waiting": False,
                "query_sec": 19,
                "xact_sec": 19,
                "duration_sec": 19,
                "query": f"UPDATE {self._primary_disp} SET amt = amt + 10 WHERE biz_dt = '2026-03-01'",
                "short_query": make_short_query(
                    f"UPDATE {self._primary_disp} SET amt = amt + 10 WHERE biz_dt = '2026-03-01'", 80
                ),
                "locks": [],
                "blocking_pids": [],
                "is_self": False,
                "is_same_db": True,
                "is_meta_query": False,
                "lock_source": "pgxc_locks",
            },
            # 无锁 idle 连接（应被默认安全忽略，证明无误杀）
            {
                "session_key": "cn_5002:50330",
                "coorname": "cn_5002",
                "pid": 50330,
                "datname": "dws_prod",
                "usename": "pool_reader",
                "application_name": "HikariCP",
                "client_ip": "10.20.9.11",
                "state": "idle",
                "waiting": False,
                "query_sec": 320,
                "xact_sec": 0,
                "duration_sec": 320,
                "query": f"SELECT COUNT(1) FROM {self._primary_disp}",
                "short_query": f"SELECT COUNT(1) FROM {self._primary_disp}",
                "locks": [],
                "blocking_pids": [],
                "is_self": False,
                "is_same_db": True,
                "is_meta_query": False,
                "lock_source": "pgxc_locks",
            },
            # 当前监控自身连接（应被自动保护）
            {
                "session_key": "cn_5001:10001",
                "coorname": "cn_5001",
                "pid": 10001,
                "datname": "dws_prod",
                "usename": "dba_ops",
                "application_name": "Data.O.G",
                "client_ip": "127.0.0.1",
                "state": "active",
                "waiting": False,
                "query_sec": 0,
                "xact_sec": 0,
                "duration_sec": 0,
                "query": "SELECT * FROM pgxc_stat_activity",
                "short_query": "SELECT * FROM pgxc_stat_activity",
                "locks": [],
                "blocking_pids": [],
                "is_self": True,
                "is_same_db": True,
                "is_meta_query": True,
                "lock_source": "pgxc_locks",
            },
        ]

    @property
    def dialect(self) -> DwsDialectAdapter:
        return self._dialect

    def list_sessions(self, *, guard_tick: bool = False) -> List[Dict[str, Any]]:
        if guard_tick:
            self._poll_count += 1
        active: List[Dict[str, Any]] = []
        for s in self._initial_sessions:
            if s["session_key"] not in self._killed_keys:
                active.append(dict(s))
        # 在守护第 4 轮模拟一个新闯入的 BI 重连查询，验证静默清零重计
        if guard_tick and self._poll_count == 4 and not self._wave2_injected:
            self._wave2_injected = True
            wave2 = {
                "session_key": "cn_5002:58819",
                "coorname": "cn_5002",
                "pid": 58819,
                "datname": "dws_prod",
                "usename": "bi_retry",
                "application_name": "Superset",
                "client_ip": "10.20.8.95",
                "state": "active",
                "waiting": False,
                "query_sec": 1,
                "xact_sec": 1,
                "duration_sec": 1,
                "query": f"SELECT * FROM {self._primary_disp} LIMIT 200",
                "short_query": f"SELECT * FROM {self._primary_disp} LIMIT 200",
                "locks": [
                    {
                        "schema_name": self._primary_schema,
                        "table_name": self._primary_table,
                        "fq_name": self._primary_disp,
                        "mode": "AccessShareLock",
                        "granted": True,
                    }
                ],
                "blocking_pids": [],
                "is_self": False,
                "is_same_db": True,
                "is_meta_query": False,
                "lock_source": "pgxc_locks",
            }
            self._initial_sessions.append(wave2)
            active.append(dict(wave2))
        return active

    def terminate(self, pid: int, *, mode: str = "terminate", coorname: str = "") -> Dict[str, Any]:
        exec_sql = self._dialect.build_terminate_sql(pid, mode=mode, coorname=coorname)
        skey = f"{coorname}:{pid}" if coorname else f"local:{pid}"
        if skey in self._killed_keys:
            return {
                "ok": True,
                "status": "GONE",
                "signaled": False,
                "executed_sql": exec_sql,
                "error": "",
                "error_kind": "",
                "elapsed_ms": 12,
            }
        self._killed_keys.add(skey)
        return {
            "ok": True,
            "status": "KILLED",
            "signaled": True,
            "executed_sql": exec_sql,
            "error": "",
            "error_kind": "",
            "elapsed_ms": 24,
        }


def _lock_matches_targets(
    locks: Sequence[Dict[str, Any]],
    targets: Sequence[Tuple[str, str, str]],
) -> List[Dict[str, Any]]:
    if not locks:
        return []
    if not targets:
        return list(locks)
    hits: List[Dict[str, Any]] = []
    for lk in locks:
        l_sch = str(lk.get("schema_name") or "").strip().lower()
        l_tbl = str(lk.get("table_name") or "").strip().lower()
        for t_sch, t_tbl, _ in targets:
            if l_tbl != t_tbl.lower():
                continue
            if t_sch and l_sch and l_sch != t_sch.lower():
                continue
            hits.append(lk)
            break
    return hits


def filter_and_classify_sessions(
    raw_sessions: Sequence[Dict[str, Any]],
    targets: Sequence[Tuple[str, str, str]],
    options: Dict[str, Any],
    *,
    build_sql_fn: Callable[[int, str, str], str],
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """双引擎筛选会话：真实表锁优先 + 词边界/模糊 SQL 文本匹配 + 无锁空闲过滤 + 白名单保护."""
    stats = {
        "total_raw": len(raw_sessions),
        "ignored_self": 0,
        "ignored_meta": 0,
        "ignored_other_db": 0,
        "ignored_whitelist": 0,
        "ignored_idle": 0,
    }
    action_mode = str(options.get("action_mode") or "terminate")
    match_mode = str(options.get("match_mode") or "word_boundary")
    include_idle = bool(options.get("include_idle", False))
    same_db_only = bool(options.get("same_database_only", True))
    min_dur = int(options.get("min_duration_sec") or 0)
    ex_users = {u.lower() for u in (options.get("exclude_users") or [])}
    ex_apps = {a.lower() for a in (options.get("exclude_apps") or [])}
    ex_ips = {ip.lower() for ip in (options.get("exclude_ips") or [])}

    matched: List[Dict[str, Any]] = []
    for raw in raw_sessions:
        if raw.get("is_self"):
            stats["ignored_self"] += 1
            continue
        if raw.get("is_meta_query"):
            stats["ignored_meta"] += 1
            continue
        if same_db_only and raw.get("is_same_db") is False:
            stats["ignored_other_db"] += 1
            continue

        uname = str(raw.get("usename") or "")
        app = str(raw.get("application_name") or "")
        cip = str(raw.get("client_ip") or "local")
        if (
            (uname and uname.lower() in ex_users)
            or (app and any(p in app.lower() for p in ex_apps))
            or (cip and cip.lower() in ex_ips)
        ):
            stats["ignored_whitelist"] += 1
            continue

        state_low = str(raw.get("state") or "").strip().lower()
        is_idle = state_low == "idle"
        query = str(raw.get("query") or "")
        locks = raw.get("locks") or []
        dur_sec = int(raw.get("duration_sec") or raw.get("query_sec") or 0)

        lock_hits = _lock_matches_targets(locks, targets)
        sql_hits = match_query_against_tables(query, targets, match_mode=match_mode) if targets else []

        if targets:
            if lock_hits:
                match_source = "LOCK_AND_SQL" if sql_hits else "LOCK"
            elif sql_hits:
                if is_idle and not include_idle:
                    stats["ignored_idle"] += 1
                    continue
                match_source = "SQL"
            else:
                continue
        else:
            # 单次全库扫描模式：命中持锁或非空闲会话（满足最小时长）
            if is_idle and not lock_hits and not include_idle:
                stats["ignored_idle"] += 1
                continue
            if min_dur > 0 and dur_sec < min_dur and not lock_hits:
                continue
            match_source = "LOCK" if lock_hits else "ACTIVE"

        pid = int(raw.get("pid") or 0)
        cn = str(raw.get("coorname") or "").strip()
        try:
            preview_sql = build_sql_fn(pid, action_mode, cn)
        except Exception:
            preview_sql = ""

        lock_modes = sorted({str(l.get("mode") or "") for l in lock_hits if l.get("mode")})
        is_holding_lock = any(bool(l.get("granted", True)) for l in lock_hits)
        is_waiting_lock = bool(raw.get("waiting")) or any(not bool(l.get("granted", True)) for l in lock_hits)
        is_write_tx = bool(
            _WRITE_SQL_RE.search(query)
            or any("exclusive" in m.lower() for m in lock_modes)
            or "in transaction" in state_low
        )

        item = dict(raw)
        item.update(
            {
                "target_id": str(raw.get("target_id") or pid),
                "target_kind": str(raw.get("target_kind") or "backend"),
                "can_terminate": bool(raw.get("can_terminate", True)),
                "match_source": match_source,
                "matched_tables": sorted(
                    set(sql_hits) | {str(l.get("fq_name") or l.get("table_name") or "") for l in lock_hits if l.get("table_name")}
                ),
                "lock_modes": lock_modes,
                "is_holding_lock": is_holding_lock,
                "is_waiting_lock": is_waiting_lock,
                "is_write_tx": is_write_tx,
                "preview_sql": preview_sql,
            }
        )
        matched.append(item)

    # 真实持锁优先，其次事务未提交，其次按耗时降序
    matched.sort(
        key=lambda x: (
            0 if x.get("is_holding_lock") else (1 if "transaction" in str(x.get("state") or "").lower() else 2),
            -int(x.get("duration_sec") or 0),
            str(x.get("coorname") or ""),
            int(x.get("pid") or 0),
        )
    )
    return matched, stats


def _build_inceptor_preview_sql(
    target_kind: str,
    target_id: str,
    pid: int,
    can_terminate: bool,
) -> str:
    kind = str(target_kind or "").strip().lower()
    tid = str(target_id or (str(pid) if pid > 0 else "")).strip()
    if not can_terminate or kind == "lock" or not tid:
        return f"-- 仅锁诊断（不执行 UNLOCK TABLE）: {tid or '-'}"
    if kind == "txn":
        return f"ABORT TRANSACTIONS {tid}"
    if kind == "query":
        safe_tid = tid.replace("'", "''")
        return f"KILL QUERY '{safe_tid}'"
    return f"ABORT TRANSACTIONS {tid}"


def _fetch_inceptor_blockers(
    dialect: Any,
    sess: Any,
    targets: Sequence[Tuple[str, str, str]],
    options: Dict[str, Any],
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """调用 Inceptor 方言 list_blocking_sessions 并归一化为统一的阻塞会话/事务/锁列表."""
    fn = getattr(dialect, "list_blocking_sessions", None)
    if not callable(fn):
        raise ValueError(f"当前数据源方言 [{dialect.capabilities.display_name}] 未提供 Inceptor 锁/事务探查接口")

    try:
        sig = inspect.signature(fn)
        params_map = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params_map.values())
    except Exception:
        params_map = {}
        has_var_kw = True

    def _call_one(sch: str, tbl: str) -> List[Dict[str, Any]]:
        if "targets" in params_map and "table_name" not in params_map:
            t_arg = [(sch, tbl)] if tbl else []
            kw: Dict[str, Any] = {"targets": t_arg}
            if has_var_kw or "options" in params_map:
                kw["options"] = options
            return list(fn(sess, **kw) or [])
        kw = {}
        if has_var_kw or "options" in params_map:
            kw["options"] = options
        if "schema_name" in params_map and "table_name" in params_map:
            return list(fn(sess, schema_name=sch, table_name=tbl, **kw) or [])
        return list(fn(sess, sch, tbl, **kw) or [])

    raw_rows: List[Tuple[Dict[str, Any], str]] = []
    if targets:
        for sch, tbl, disp in targets:
            for r in _call_one(sch, tbl):
                if isinstance(r, dict):
                    raw_rows.append((r, disp))
    else:
        for r in _call_one("", ""):
            if isinstance(r, dict):
                raw_rows.append((r, ""))

    stats = {
        "total_raw": len(raw_rows),
        "ignored_self": 0,
        "ignored_meta": 0,
        "ignored_other_db": 0,
        "ignored_whitelist": 0,
        "ignored_idle": 0,
    }
    ex_users = {u.lower() for u in (options.get("exclude_users") or [])}
    ex_ips = {ip.lower() for ip in (options.get("exclude_ips") or [])}
    min_dur = int(options.get("min_duration_sec") or 0)

    dedup: Dict[str, Dict[str, Any]] = {}
    for raw, matched_disp in raw_rows:
        if raw.get("is_self"):
            stats["ignored_self"] += 1
            continue
        uname = str(raw.get("usename") or raw.get("username") or raw.get("user") or "").strip()
        cip = str(raw.get("client_ip") or raw.get("client_addr") or raw.get("host") or "-").strip()
        if (uname and uname.lower() in ex_users) or (cip and cip.lower() in ex_ips):
            stats["ignored_whitelist"] += 1
            continue

        raw_kind = str(raw.get("target_kind") or "").strip().lower()
        if raw_kind not in ("txn", "query", "lock"):
            raw_kind = "lock" if not raw.get("can_terminate", True) else "txn"

        raw_pid = raw.get("pid")
        pid = 0
        if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0:
            pid = raw_pid
        elif isinstance(raw_pid, str) and raw_pid.strip().isdigit():
            pid = int(raw_pid.strip())

        target_id = str(raw.get("target_id") or (str(pid) if pid > 0 else "")).strip()
        if raw_kind == "lock":
            can_term = False
        else:
            can_term = bool(raw.get("can_terminate", bool(target_id))) and bool(target_id)

        try:
            dur_sec = max(0, int(float(raw.get("duration_sec") or 0)))
        except Exception:
            dur_sec = 0
        if not targets and min_dur > 0 and dur_sec < min_dur and raw_kind != "lock":
            continue

        cn = str(raw.get("node_name") or raw.get("coorname") or "Inceptor-HS2").strip() or "Inceptor-HS2"
        lock_mode = str(raw.get("lock_mode") or "").strip()
        lock_modes = list(raw.get("lock_modes") or ([lock_mode] if lock_mode else []))
        wait_status = str(raw.get("wait_status") or "").strip()
        state = str(raw.get("state") or wait_status or ("LOCKED" if raw_kind == "lock" else "OPEN")).strip()
        query = str(raw.get("query") or raw.get("query_text") or "").strip()
        short_query = str(raw.get("short_query") or make_short_query(query, 80) or f"[{raw_kind.upper()}] {target_id or lock_mode or '-'}")

        tbl_set: set[str] = set()
        for t in raw.get("matched_tables") or ():
            ts = str(t or "").strip()
            if ts:
                tbl_set.add(ts)
        r_sch = str(raw.get("schema_name") or raw.get("database") or "").strip()
        r_tbl = str(raw.get("table_name") or "").strip()
        if r_tbl:
            tbl_set.add(f"{r_sch}.{r_tbl}" if r_sch else r_tbl)
        if matched_disp:
            tbl_set.add(matched_disp)

        if target_id:
            skey = str(raw.get("session_key") or f"{raw_kind}:{target_id}")
        else:
            skey = str(raw.get("session_key") or f"{raw_kind}:{','.join(sorted(tbl_set))}:{lock_mode}:{uname}:{cip}")

        if skey in dedup:
            prev = dedup[skey]
            prev["matched_tables"] = sorted(set(prev.get("matched_tables") or []) | tbl_set)
            prev["lock_modes"] = sorted(set(prev.get("lock_modes") or []) | set(lock_modes))
            continue

        is_holding = bool(
            raw.get(
                "is_holding_lock",
                raw_kind == "lock" or bool(lock_modes) or wait_status.upper() == "ACQUIRED",
            )
        )
        is_waiting = bool(raw.get("is_waiting_lock", wait_status.upper() in ("WAITING", "WAIT")))
        is_write = bool(
            raw.get(
                "is_write_tx",
                raw_kind == "txn"
                or any("exclusive" in m.lower() or "write" in m.lower() for m in lock_modes)
                or bool(_WRITE_SQL_RE.search(query)),
            )
        )
        preview_sql = str(
            raw.get("preview_sql") or _build_inceptor_preview_sql(raw_kind, target_id, pid, can_term)
        )

        dedup[skey] = {
            **raw,
            "session_key": skey,
            "coorname": cn,
            "node_name": cn,
            "pid": pid,
            "target_id": target_id,
            "target_kind": raw_kind,
            "can_terminate": can_term,
            "usename": uname or "-",
            "username": uname or "-",
            "client_ip": cip,
            "client_addr": cip,
            "state": state,
            "wait_status": wait_status,
            "query": query,
            "short_query": short_query,
            "duration_sec": dur_sec,
            "lock_mode": lock_mode,
            "lock_modes": sorted(set(lock_modes)),
            "is_holding_lock": is_holding,
            "is_waiting_lock": is_waiting,
            "is_write_tx": is_write,
            "match_source": "LOCK" if raw_kind == "lock" else raw_kind.upper(),
            "matched_tables": sorted(tbl_set),
            "preview_sql": preview_sql,
        }

    matched = sorted(
        dedup.values(),
        key=lambda x: (
            0 if x.get("can_terminate") else 1,
            0 if x.get("is_holding_lock") else 1,
            -int(x.get("duration_sec") or 0),
            str(x.get("target_kind") or ""),
            str(x.get("target_id") or ""),
        ),
    )
    return matched, stats


def _terminate_inceptor_target(
    dialect: Any,
    sess: Any,
    sess_info: Dict[str, Any],
    *,
    action_mode: str,
) -> Dict[str, Any]:
    """安全调用 Inceptor terminate_session；遇到不可终结的仅锁诊断记录时优雅跳过，绝不执行 UNLOCK TABLE."""
    target_kind = str(sess_info.get("target_kind") or "").strip().lower()
    target_id = str(sess_info.get("target_id") or "").strip()
    raw_pid = sess_info.get("pid")
    pid = int(raw_pid) if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0 else (
        int(str(raw_pid).strip()) if str(raw_pid or "").strip().isdigit() else 0
    )
    if not target_id and pid > 0:
        target_id = str(pid)
    can_term = bool(sess_info.get("can_terminate", target_kind in ("txn", "query") and bool(target_id)))

    if target_kind == "lock" or not can_term or not target_id:
        return {
            "ok": True,
            "status": "DIAGNOSTIC_ONLY",
            "diagnostic_only": True,
            "signaled": False,
            "executed_sql": "",
            "error": "",
            "error_kind": "diagnostic_only",
            "elapsed_ms": 0,
        }

    if not _SAFE_INCEPTOR_TARGET_RE.match(target_id):
        raise ValueError(f"非法 Inceptor 目标标识 [{target_id!r}]")
    if target_kind == "txn" and not target_id.isdigit():
        raise ValueError(f"非法 Inceptor 事务号 [{target_id!r}]，必须为数字")

    cn = str(sess_info.get("node_name") or sess_info.get("coorname") or "").strip()
    fn = dialect.terminate_session
    try:
        sig = inspect.signature(fn)
        params_map = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params_map.values())
    except Exception:
        params_map = {}
        has_var_kw = True

    kw: Dict[str, Any] = {}
    if has_var_kw or "node_name" in params_map:
        kw["node_name"] = cn
    elif "coorname" in params_map:
        kw["coorname"] = cn
    if has_var_kw or "cancel_only" in params_map:
        kw["cancel_only"] = action_mode == "cancel"
    elif "mode" in params_map:
        kw["mode"] = action_mode
    if has_var_kw or "target_id" in params_map:
        kw["target_id"] = target_id
    if has_var_kw or "target_kind" in params_map:
        kw["target_kind"] = target_kind

    pid_arg: Any = pid if "pid" in params_map else target_id
    res = fn(sess, pid_arg, **kw)
    if not isinstance(res, dict):
        return {
            "ok": False,
            "status": "FAILED",
            "signaled": False,
            "executed_sql": _build_inceptor_preview_sql(target_kind, target_id, pid, True),
            "error": "方言未返回有效结果",
            "error_kind": "unknown",
            "elapsed_ms": 0,
        }
    out = dict(res)
    if out.get("diagnostic_only") or str(out.get("status") or "").upper() == "DIAGNOSTIC_ONLY":
        out["status"] = "DIAGNOSTIC_ONLY"
        out["ok"] = True
        out["diagnostic_only"] = True
        out.setdefault("error_kind", "diagnostic_only")
    elif "status" not in out:
        out["status"] = "KILLED" if out.get("ok") else "FAILED"
    out.setdefault("executed_sql", _build_inceptor_preview_sql(target_kind, target_id, pid, True))
    out.setdefault("error", "")
    out.setdefault("error_kind", "")
    out.setdefault("elapsed_ms", 0)
    return out


def _interruptible_sleep(seconds: float, cancel_check: Optional[Callable[[], bool]]) -> bool:
    """按 0.2 秒分片休眠，确保用户点击「停止守护」在 300ms 内响应退出；返回 True 表示收到取消."""
    deadline = time.monotonic() + max(0.0, float(seconds))
    while True:
        if cancel_check and cancel_check():
            return True
        rem = deadline - time.monotonic()
        if rem <= 0:
            return False
        time.sleep(min(0.2, rem))


def _format_audit_sql_with_meta(exec_sql: str, sess: Dict[str, Any]) -> str:
    uname = str(sess.get("usename") or "-")
    cip = str(sess.get("client_ip") or "local")
    st = str(sess.get("state") or "-")
    sq = make_short_query(str(sess.get("query") or sess.get("short_query") or ""), 120)
    return f"{exec_sql}\n-- user={uname} | ip={cip} | state={st} | sql={sq}"


class KillLockTool(BaseTool):
    """表锁清场与会话守护引擎（rdam.kill_lock 系统化升级）."""

    @property
    def descriptor(self) -> ToolDescriptor:
        return ToolDescriptor(
            tool_id="dws_session_guard",
            name="表锁清场与会话守护",
            category=ToolCategory.CLUSTER_OPS,
            version="1.1.0",
            summary=(
                "脱胎于 rdam.kill_lock 存储过程，融合 DWS/PG 真实表锁与跨 CN 活跃会话扫描及星环 Inceptor/ArgoDB "
                "锁/事务/查询探查与 ABORT TRANSACTIONS / KILL QUERY 清场，支持单次精准处置、连续静默守护、防假清场熔断及不可变 SHA-256 审计回执。"
            ),
            status="active",
            supported_dialects=("DWS", "POSTGRESQL", "INCEPTOR", "ARGODB"),
            requires_write_access=True,
            supports_plan=True,
            supports_cancel=True,
            supports_retry=False,
            supports_ai_assist=True,
            capabilities=(
                "session_monitor",
                "session_kill",
                "guard_loop",
                "cross_cn_direct",
                "inceptor_lock_txn",
                "audit_ledger",
            ),
        )

    def _validate_inputs(
        self,
        params: Dict[str, Any],
    ) -> Tuple[str, List[Tuple[str, str, str]], Dict[str, Any]]:
        conn_id = str(params.get("connection_id") or "").strip()
        if not conn_id:
            raise ValueError("请先选择目标数据源连接")
        options = _merge_options(params.get("options"))
        targets = parse_target_tables(
            params.get("selected_tables") or [],
            str(params.get("table_patterns") or ""),
        )
        if options["mode"] == "guard" and not targets:
            raise ValueError("持续守护清场模式必须指定至少一张目标表，防止误杀全库会话")
        return conn_id, targets, options

    def plan(
        self,
        ctx: Any,
        params: Dict[str, Any],
        *,
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """只读扫描当前命中目标表的持锁与活跃会话快照."""
        conn_id, targets, options = self._validate_inputs(params)
        prof_snap = get_connection_profile_snapshot(ctx, conn_id)
        db_type = prof_snap["db_type"]
        dialect = create_dialect_adapter(db_type, default_schema=prof_snap["default_schema"])

        if progress_cb:
            progress_cb(15, "扫描会话", "正在读取集群活跃会话与表锁视图…", 0, 1)

        kill_mode = str(getattr(dialect.capabilities, "session_kill_mode", "") or "").strip()
        if not kill_mode:
            kill_mode = "inceptor_lock_txn" if db_type in _INCEPTOR_DB_TYPES else "pg_backend"
        is_inceptor_kill = kill_mode == "inceptor_lock_txn"

        if db_type == "SQLITE" and not options["simulate_demo"]:
            return {
                "ok": True,
                "supported": False,
                "simulated": False,
                "session_kill_mode": "pg_backend",
                "message": "SQLite 为单文件本地库，无集群会话与表锁视图；请切换至 DWS / PostgreSQL / Inceptor 连接，或开启「仿真演练」体验完整清场流程。",
                "connection_id": conn_id,
                "connection_name": prof_snap["connection_name"],
                "db_type": db_type,
                "dialect": dialect.capabilities.to_dict(),
                "target_tables": [t[2] for t in targets],
                "mode": options["mode"],
                "action_mode": options["action_mode"],
                "summary": {
                    "matched": 0,
                    "holding_lock": 0,
                    "write_tx": 0,
                    "terminable": 0,
                    "diagnostic_only": 0,
                    "nodes": [],
                    "ignored_idle": 0,
                    "ignored_self": 0,
                    "ignored_whitelist": 0,
                },
                "sessions": [],
                "warnings": ["当前数据源为 SQLite，不支持真实集群会话查杀。"],
            }

        if db_type != "SQLITE" and not dialect.capabilities.supports_session_kill and not (
            is_inceptor_kill and callable(getattr(dialect, "list_blocking_sessions", None))
        ):
            raise ValueError(
                f"当前数据源方言 [{dialect.capabilities.display_name}] 暂不支持表锁会话查杀"
                "（目前支持 DWS / PostgreSQL / Inceptor / ArgoDB）"
            )

        simulated = False
        if db_type == "SQLITE" and options["simulate_demo"]:
            simulated = True
            kill_mode = "pg_backend"
            is_inceptor_kill = False
            sim = _DwsDemoSimulator(targets)
            raw_sessions = sim.list_sessions(guard_tick=False)
            eff_dialect = sim.dialect
            matched, stats = filter_and_classify_sessions(
                raw_sessions,
                targets,
                options,
                build_sql_fn=lambda pid, m, cn: eff_dialect.build_terminate_sql(pid, mode=m, coorname=cn),
            )
        elif is_inceptor_kill:
            with open_readonly_session(ctx, conn_id, timeout_sec=60) as sess:
                dialect.probe_runtime_mode(sess)
                matched, stats = _fetch_inceptor_blockers(dialect, sess, targets, options)
            eff_dialect = dialect
        else:
            with open_readonly_session(ctx, conn_id, timeout_sec=30) as sess:
                dialect.probe_runtime_mode(sess)
                raw_sessions = dialect.list_active_sessions(sess)
            eff_dialect = dialect
            matched, stats = filter_and_classify_sessions(
                raw_sessions,
                targets,
                options,
                build_sql_fn=lambda pid, m, cn: eff_dialect.build_terminate_sql(pid, mode=m, coorname=cn),
            )

        if cancel_check and cancel_check():
            raise RuntimeError("扫描已取消")

        nodes = sorted({str(s.get("coorname") or s.get("node_name") or "local") for s in matched})
        holding_cnt = sum(1 for s in matched if s.get("is_holding_lock"))
        write_cnt = sum(1 for s in matched if s.get("is_write_tx"))
        terminable_cnt = sum(1 for s in matched if s.get("can_terminate", True) and s.get("target_kind") != "lock")
        diag_only_cnt = len(matched) - terminable_cnt

        warnings: List[str] = []
        if simulated:
            warnings.append("当前处于离线 DWS 双 CN 仿真演练模式，不会对真实数据库产生影响。")
        if is_inceptor_kill:
            if diag_only_cnt > 0:
                warnings.append(
                    f"检测到 {diag_only_cnt} 条仅锁诊断记录（无关联事务号/查询 ID），系统不会执行高危 UNLOCK TABLE，仅作只读诊断展示。"
                )
            if terminable_cnt > 0:
                warnings.append(
                    f"命中 {terminable_cnt} 条可安全终结的 Inceptor 事务/查询（将执行 ABORT TRANSACTIONS / KILL QUERY）。"
                )
        else:
            if options["match_mode"] == "fuzzy_ilike" and any(len(t[1]) <= 2 for t in targets):
                warnings.append("模糊匹配模式下存在过短表名（≤2 字符），可能误命中无关查询，建议改用精准词边界匹配。")
            if write_cnt > 0:
                warnings.append(f"检测到 {write_cnt} 个写事务/未提交事务会话，终结后将触发数据库回滚以释放表锁。")
            if options["action_mode"] == "cancel" and any("in transaction" in str(s.get("state") or "").lower() for s in matched):
                warnings.append("存在 idle in transaction 会话，温和取消 (pg_cancel_backend) 无法释放其事务锁，建议切换强杀会话。")

        if progress_cb:
            progress_cb(100, "扫描完成", f"命中 {len(matched)} 个会话（真实持锁 {holding_cnt} 个）", len(matched), max(1, len(matched)))

        return {
            "ok": True,
            "supported": True,
            "simulated": simulated,
            "session_kill_mode": kill_mode,
            "connection_id": conn_id,
            "connection_name": prof_snap["connection_name"],
            "db_type": "DWS" if simulated else db_type,
            "dialect": eff_dialect.capabilities.to_dict(),
            "target_tables": [t[2] for t in targets],
            "mode": options["mode"],
            "action_mode": options["action_mode"],
            "options": options,
            "summary": {
                "matched": len(matched),
                "holding_lock": holding_cnt,
                "write_tx": write_cnt,
                "terminable": terminable_cnt,
                "diagnostic_only": diag_only_cnt,
                "nodes": nodes,
                "total_raw": stats["total_raw"],
                "ignored_self": stats["ignored_self"],
                "ignored_meta": stats["ignored_meta"],
                "ignored_idle": stats["ignored_idle"],
                "ignored_whitelist": stats["ignored_whitelist"],
                "ignored_other_db": stats["ignored_other_db"],
            },
            "sessions": matched,
            "warnings": warnings,
        }

    def execute(
        self,
        ctx: Any,
        params: Dict[str, Any],
        *,
        task_id: str = "",
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """执行单次精准查杀或持续静默守护清场，全程写入不可变审计账本."""
        conn_id, targets, options = self._validate_inputs(params)
        prof_snap = get_connection_profile_snapshot(ctx, conn_id)
        db_type = prof_snap["db_type"]
        dialect = create_dialect_adapter(db_type, default_schema=prof_snap["default_schema"])

        simulated = bool(db_type == "SQLITE" and options["simulate_demo"])
        kill_mode = "pg_backend" if simulated else str(getattr(dialect.capabilities, "session_kill_mode", "") or "").strip()
        if not kill_mode:
            kill_mode = "inceptor_lock_txn" if db_type in _INCEPTOR_DB_TYPES else "pg_backend"
        is_inceptor_kill = (not simulated) and (kill_mode == "inceptor_lock_txn")

        if db_type == "SQLITE" and not simulated:
            raise ValueError("SQLite 本地库不支持真实集群会话查杀，请切换至 DWS / PostgreSQL / Inceptor 或开启「仿真演练」。")
        if not simulated and not dialect.capabilities.supports_session_kill and not (
            is_inceptor_kill and callable(getattr(dialect, "list_blocking_sessions", None))
        ):
            raise ValueError(f"当前数据源方言 [{dialect.capabilities.display_name}] 暂不支持表锁会话查杀")

        mode = options["mode"]
        action_mode = options["action_mode"]
        action_type_label = "PG_CANCEL" if action_mode == "cancel" else "PG_TERMINATE"
        selected_sessions = list(params.get("selected_sessions") or [])
        if mode == "single" and not selected_sessions:
            raise ValueError("单次精准查杀模式请至少勾选一个待终结会话")

        target_names = [t[2] for t in targets]
        lock_keys = [f"__kill_lock__:{t.lower()}" for t in (target_names or ["__cluster__"])]
        run_id = f"RUN-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        prog_key = str(task_id or run_id).strip()
        task_progress = getattr(ctx, "task_progress", None)

        acquired = acquire_table_locks_safely(
            ctx.store,
            conn_id,
            lock_keys,
            run_id,
            task_progress=task_progress,
        )
        audit = AuditService(ctx.store)
        t_start = time.perf_counter()

        with RunLifecycleGuard(
            store=ctx.store,
            run_id=run_id,
            task_id=prog_key,
            tool_id=self.descriptor.tool_id,
            connection_id=conn_id,
            tables=lock_keys,
            task_progress=task_progress,
            cancel_check=cancel_check,
            acquired_locks=acquired,
        ) as guard:
            eff_dialect = DwsDialectAdapter(db_type="DWS", default_schema="rdam") if simulated else dialect
            audit.create_run(
                run_id=run_id,
                task_id=prog_key,
                tool_id=self.descriptor.tool_id,
                tool_version=self.descriptor.version,
                connection_id=conn_id,
                connection_name=prof_snap["connection_name"],
                db_type="DWS (仿真)" if simulated else db_type,
                connection_target_snapshot=prof_snap["target_snapshot"],
                params={
                    "selected_tables": params.get("selected_tables") or [],
                    "table_patterns": params.get("table_patterns") or "",
                    "target_tables": target_names,
                    "mode": mode,
                    "action_mode": action_mode,
                    "selected_session_count": len(selected_sessions),
                },
                options=options,
                plan_snapshot={"target_tables": target_names, "mode": mode, "simulated": simulated},
            )

            KILL_LOCK_PROGRESS_STORE.init_run(
                prog_key,
                run_id=run_id,
                connection_name=prof_snap["connection_name"],
                mode=mode,
                action_mode=action_mode,
                target_tables=target_names,
                quiet_target_sec=options["quiet_seconds"],
                max_timeout_sec=options["max_timeout_sec"],
            )

            def _is_cancelled() -> bool:
                return guard.is_cancelled()

            seq = 0

            def _next_seq() -> int:
                nonlocal seq
                seq += 1
                return seq

            total_killed = 0
            total_gone = 0
            total_failed = 0
            total_diagnostic = 0
            poll_rounds = 0
            quiet_sec = 0
            reset_count = 0
            seen_nodes: set[str] = set()
            seen_session_keys: set[str] = set()
            action_records: List[Dict[str, Any]] = []
            report_lines: List[str] = []
            unkillable_sessions: List[Dict[str, Any]] = []
            fatal_err = ""
            final_status = "SUCCESS"
            released = False

            def _record_attempt(sess_info: Dict[str, Any], res: Dict[str, Any]) -> None:
                nonlocal total_killed, total_gone, total_failed, total_diagnostic
                cn = str(sess_info.get("coorname") or sess_info.get("node_name") or "").strip()
                raw_pid = sess_info.get("pid")
                pid = int(raw_pid) if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0 else (
                    int(str(raw_pid).strip()) if str(raw_pid or "").strip().isdigit() else 0
                )
                target_id = str(sess_info.get("target_id") or (str(pid) if pid > 0 else "")).strip()
                target_kind = str(sess_info.get("target_kind") or ("backend" if not is_inceptor_kill else "txn")).strip().lower()
                uname = str(sess_info.get("usename") or sess_info.get("username") or "")
                cip = str(sess_info.get("client_ip") or sess_info.get("client_addr") or "local")
                sq = make_short_query(str(sess_info.get("query") or sess_info.get("short_query") or ""), 64)
                eff_node = cn or ("Inceptor-HS2" if is_inceptor_kill else "local")
                seen_nodes.add(eff_node)
                seen_session_keys.add(
                    str(sess_info.get("session_key") or (f"{target_kind}:{target_id}" if is_inceptor_kill else (f"{cn}:{pid}" if cn else f"local:{pid}")))
                )

                st = str(res.get("status") or "FAILED").upper()
                if is_inceptor_kill:
                    if st == "DIAGNOSTIC_ONLY" or target_kind == "lock":
                        eff_action = "INCEPTOR_LOCK_DIAG"
                    elif target_kind == "query":
                        eff_action = "INCEPTOR_KILL_QUERY"
                    else:
                        eff_action = "INCEPTOR_ABORT_TXN"
                    tbl_label = f"{target_kind.upper()}:{target_id or '-'}"
                else:
                    eff_action = action_type_label
                    tbl_label = f"PID:{pid}"

                if st == "KILLED":
                    total_killed += 1
                    audit_st = "SUCCESS"
                    tag = "已终结" if action_mode == "terminate" else "已取消"
                elif st == "GONE":
                    total_gone += 1
                    audit_st = "SKIPPED"
                    tag = "已自行退出"
                elif st == "DIAGNOSTIC_ONLY":
                    total_diagnostic += 1
                    audit_st = "SKIPPED"
                    tag = "仅锁诊断"
                else:
                    total_failed += 1
                    audit_st = "FAILED"
                    tag = "执行异常"

                exec_sql = str(res.get("executed_sql") or "")
                err_msg = str(res.get("error") or "")
                elapsed_ms = int(res.get("elapsed_ms") or 0)

                cur_seq = _next_seq()
                audit.append_item(
                    run_id=run_id,
                    seq=cur_seq,
                    schema_name=eff_node,
                    table_name=tbl_label,
                    target_date=f"{uname or '-'}@{cip}",
                    phase="SESSION_KILL",
                    action_type=eff_action,
                    status=audit_st,
                    affected_rows=1 if st == "KILLED" else 0,
                    duration_ms=elapsed_ms,
                    executed_sql=_format_audit_sql_with_meta(exec_sql, sess_info),
                    error_message=err_msg if err_msg else ("仅锁诊断记录，已安全跳过（不执行 UNLOCK TABLE）" if st == "DIAGNOSTIC_ONLY" else ""),
                )

                rec = {
                    "seq": cur_seq,
                    "time": _now_hms(),
                    "coorname": eff_node,
                    "pid": pid,
                    "target_id": target_id,
                    "target_kind": target_kind,
                    "can_terminate": bool(sess_info.get("can_terminate", st != "DIAGNOSTIC_ONLY")),
                    "usename": uname or "-",
                    "client_ip": cip,
                    "state": str(sess_info.get("state") or ""),
                    "action": eff_action,
                    "status": audit_st,
                    "raw_status": st,
                    "executed_sql": exec_sql,
                    "short_query": sq,
                    "error": err_msg,
                    "error_kind": str(res.get("error_kind") or ""),
                    "duration_ms": elapsed_ms,
                }
                action_records.append(rec)
                KILL_LOCK_PROGRESS_STORE.append_event(prog_key, rec)

                if st == "DIAGNOSTIC_ONLY":
                    report_lines.append(
                        f">>> [{tag}] {tbl_label} | 节点: {eff_node} | 用户: {uname or '-'}, IP: {cip} | 无关联事务/查询 ID，已安全跳过（不执行 UNLOCK TABLE）"
                    )
                elif err_msg:
                    report_lines.append(
                        f">>> [{tag}] 节点: {eff_node}, {tbl_label} | 用户: {uname or '-'}, IP: {cip} | 异常: {err_msg}"
                    )
                else:
                    report_lines.append(
                        f">>> [{tag}] {exec_sql} | 目标用户: {uname or '-'}, 客户端IP: {cip}, SQL前缀: [{sq}]"
                    )

            def _run_with_backend(
                list_fn: Callable[[bool], List[Dict[str, Any]]],
                kill_fn: Callable[[int, str, str], Dict[str, Any]],
                build_fn: Callable[[int, str, str], str],
            ) -> None:
                nonlocal poll_rounds, quiet_sec, reset_count, final_status, released, fatal_err, unkillable_sessions

                if mode == "single":
                    poll_rounds = 1
                    KILL_LOCK_PROGRESS_STORE.update(
                        prog_key,
                        phase="KILLING",
                        poll_round=1,
                        last_event=f"正在精准处理 {len(selected_sessions)} 个已选会话…",
                    )
                    for idx, item in enumerate(selected_sessions, start=1):
                        if _is_cancelled():
                            final_status = "CANCELLED"
                            return
                        guard.touch()
                        pid = validate_pid(item.get("pid"))
                        cn = str(item.get("coorname") or "").strip()
                        res = kill_fn(pid, action_mode, cn)
                        _record_attempt(item, res)
                        KILL_LOCK_PROGRESS_STORE.update(
                            prog_key,
                            total_killed=total_killed,
                            total_gone=total_gone,
                            total_failed=total_failed,
                            active_nodes=sorted(seen_nodes),
                            last_event=f"已处理 {idx} / {len(selected_sessions)} 个会话",
                        )
                        if progress_cb:
                            pct = min(98, int(idx * 100 / max(1, len(selected_sessions))))
                            progress_cb(pct, "精准查杀", f"已处理 {idx}/{len(selected_sessions)} 个会话", idx, len(selected_sessions))
                    if total_failed > 0 and total_killed > 0:
                        final_status = "PARTIAL"
                    elif total_failed > 0:
                        final_status = "FAILED"
                    else:
                        final_status = "SUCCESS"
                        released = True
                    return

                # 持续守护清场模式 (guard)
                perm_fail_counts: Dict[str, int] = {}
                quiet_target = int(options["quiet_seconds"])
                max_timeout = int(options["max_timeout_sec"])
                poll_interval = float(options["poll_interval_sec"])

                while True:
                    if _is_cancelled():
                        final_status = "CANCELLED"
                        return

                    guard.touch()
                    poll_rounds += 1
                    raw_sessions = list_fn(True)
                    matched_now, _ = filter_and_classify_sessions(
                        raw_sessions,
                        targets,
                        options,
                        build_sql_fn=build_fn,
                    )

                    loop_killed = 0
                    loop_failed = 0
                    loop_perm_denied_keys: set[str] = set()

                    if matched_now:
                        if quiet_sec > 0:
                            reset_count += 1
                        quiet_sec = 0
                        KILL_LOCK_PROGRESS_STORE.update(
                            prog_key,
                            phase="KILLING",
                            poll_round=poll_rounds,
                            quiet_sec=0,
                            reset_count=reset_count,
                            last_loop_matched=len(matched_now),
                            last_event=f"第 {poll_rounds} 轮命中 {len(matched_now)} 个阻塞进程，正在下发清场…",
                        )

                        for s in matched_now:
                            if _is_cancelled():
                                final_status = "CANCELLED"
                                return
                            pid = int(s["pid"])
                            cn = str(s.get("coorname") or "").strip()
                            skey = str(s.get("session_key") or f"{cn or 'local'}:{pid}")
                            res = kill_fn(pid, action_mode, cn)
                            _record_attempt(s, res)
                            if res.get("status") == "KILLED":
                                loop_killed += 1
                                perm_fail_counts.pop(skey, None)
                            elif res.get("status") == "FAILED":
                                loop_failed += 1
                                if res.get("error_kind") == "permission_denied":
                                    perm_fail_counts[skey] = perm_fail_counts.get(skey, 0) + 1
                                    loop_perm_denied_keys.add(skey)

                        KILL_LOCK_PROGRESS_STORE.update(
                            prog_key,
                            phase="KILLING",
                            poll_round=poll_rounds,
                            quiet_sec=0,
                            reset_count=reset_count,
                            total_killed=total_killed,
                            total_gone=total_gone,
                            total_failed=total_failed,
                            last_loop_killed=loop_killed,
                            last_loop_matched=len(matched_now),
                            active_nodes=sorted(seen_nodes),
                            last_event=(
                                f"发现新阻塞 · 本轮击杀 +{loop_killed}"
                                if loop_killed > 0
                                else f"存在 {len(matched_now)} 个未释放进程（异常 {loop_failed}）"
                            ),
                        )

                        # 权限顽固 PID 熔断：若当前所有剩余命中进程均连续 >= 3 轮权限拒绝，立即停止并报错，绝不假清场
                        if loop_perm_denied_keys and len(loop_perm_denied_keys) == len(matched_now):
                            if all(perm_fail_counts.get(k, 0) >= 3 for k in loop_perm_denied_keys):
                                unkillable_sessions = [
                                    {
                                        "coorname": str(s.get("coorname") or "local"),
                                        "pid": int(s["pid"]),
                                        "usename": str(s.get("usename") or "-"),
                                        "client_ip": str(s.get("client_ip") or "local"),
                                    }
                                    for s in matched_now
                                ]
                                fatal_err = (
                                    f"检测到 {len(unkillable_sessions)} 个无权限终结的持锁进程"
                                    f"（如 {unkillable_sessions[0]['coorname']}:{unkillable_sessions[0]['pid']} / "
                                    f"{unkillable_sessions[0]['usename']}），目标表尚未释放，请联系高权限 DBA 账号处理"
                                )
                                final_status = "PARTIAL" if total_killed > 0 else "FAILED"
                                released = False
                                return
                    else:
                        # 仅当本轮真实无任何剩余阻塞会话时，推进静默倒计时
                        quiet_sec += 1
                        KILL_LOCK_PROGRESS_STORE.update(
                            prog_key,
                            phase="QUIET_COUNTDOWN",
                            poll_round=poll_rounds,
                            quiet_sec=quiet_sec,
                            reset_count=reset_count,
                            total_killed=total_killed,
                            total_gone=total_gone,
                            total_failed=total_failed,
                            last_loop_killed=0,
                            last_loop_matched=0,
                            active_nodes=sorted(seen_nodes),
                            last_event=f"暂无新阻塞进程 · 连续静默 {quiet_sec} / {quiet_target} 秒",
                        )

                    if progress_cb:
                        pct = min(98, int(quiet_sec * 100 / max(1, quiet_target)))
                        progress_cb(
                            pct,
                            "静默清场" if quiet_sec > 0 else "查杀清场",
                            f"静默 {quiet_sec}/{quiet_target}s · 累计终结 {total_killed} 进程",
                            quiet_sec,
                            quiet_target,
                        )

                    if quiet_sec >= quiet_target:
                        final_status = "SUCCESS"
                        released = True
                        return

                    elapsed_sec = time.perf_counter() - t_start
                    if elapsed_sec >= max_timeout:
                        final_status = "TIMEOUT"
                        released = False
                        return

                    if _interruptible_sleep(poll_interval, _is_cancelled):
                        final_status = "CANCELLED"
                        return

            def _run_inceptor_backend(sess: Any) -> None:
                nonlocal poll_rounds, quiet_sec, reset_count, final_status, released, fatal_err, unkillable_sessions

                if mode == "single":
                    poll_rounds = 1
                    KILL_LOCK_PROGRESS_STORE.update(
                        prog_key,
                        phase="KILLING",
                        poll_round=1,
                        last_event=f"正在精准处理 {len(selected_sessions)} 个 Inceptor 目标…",
                    )
                    for idx, item in enumerate(selected_sessions, start=1):
                        if _is_cancelled():
                            final_status = "CANCELLED"
                            return
                        guard.touch()
                        res = _terminate_inceptor_target(eff_dialect, sess, item, action_mode=action_mode)
                        _record_attempt(item, res)
                        KILL_LOCK_PROGRESS_STORE.update(
                            prog_key,
                            total_killed=total_killed,
                            total_gone=total_gone,
                            total_failed=total_failed,
                            active_nodes=sorted(seen_nodes),
                            last_event=f"已处理 {idx} / {len(selected_sessions)} 个目标",
                        )
                        if progress_cb:
                            pct = min(98, int(idx * 100 / max(1, len(selected_sessions))))
                            progress_cb(pct, "精准查杀", f"已处理 {idx}/{len(selected_sessions)} 个目标", idx, len(selected_sessions))
                    if total_failed > 0 and total_killed > 0:
                        final_status = "PARTIAL"
                    elif total_failed > 0:
                        final_status = "FAILED"
                    elif total_killed == 0 and total_diagnostic > 0:
                        final_status = "SKIPPED"
                        released = False
                    else:
                        final_status = "SUCCESS"
                        released = total_diagnostic == 0
                    return

                # Inceptor 持续守护清场模式 (guard)
                perm_fail_counts: Dict[str, int] = {}
                seen_diag_keys: set[str] = set()
                diag_only_rounds = 0
                quiet_target = int(options["quiet_seconds"])
                max_timeout = int(options["max_timeout_sec"])
                poll_interval = float(options["poll_interval_sec"])

                while True:
                    if _is_cancelled():
                        final_status = "CANCELLED"
                        return

                    guard.touch()
                    poll_rounds += 1
                    matched_now, _ = _fetch_inceptor_blockers(eff_dialect, sess, targets, options)
                    terminable_now = [
                        s for s in matched_now if s.get("can_terminate", False) and s.get("target_kind") != "lock"
                    ]
                    diag_only_now = [
                        s for s in matched_now if not (s.get("can_terminate", False) and s.get("target_kind") != "lock")
                    ]

                    if terminable_now:
                        if quiet_sec > 0:
                            reset_count += 1
                        quiet_sec = 0
                        diag_only_rounds = 0
                        loop_killed = 0
                        loop_failed = 0
                        loop_perm_denied_keys: set[str] = set()

                        KILL_LOCK_PROGRESS_STORE.update(
                            prog_key,
                            phase="KILLING",
                            poll_round=poll_rounds,
                            quiet_sec=0,
                            reset_count=reset_count,
                            last_loop_matched=len(matched_now),
                            last_event=f"第 {poll_rounds} 轮命中 {len(terminable_now)} 个可终结事务/查询，正在下发清场…",
                        )

                        for s in terminable_now:
                            if _is_cancelled():
                                final_status = "CANCELLED"
                                return
                            skey = str(s.get("session_key") or f"{s.get('target_kind')}:{s.get('target_id')}")
                            res = _terminate_inceptor_target(eff_dialect, sess, s, action_mode=action_mode)
                            _record_attempt(s, res)
                            if res.get("status") == "KILLED":
                                loop_killed += 1
                                perm_fail_counts.pop(skey, None)
                            elif res.get("status") == "FAILED":
                                loop_failed += 1
                                if res.get("error_kind") == "permission_denied":
                                    perm_fail_counts[skey] = perm_fail_counts.get(skey, 0) + 1
                                    loop_perm_denied_keys.add(skey)

                        KILL_LOCK_PROGRESS_STORE.update(
                            prog_key,
                            phase="KILLING",
                            poll_round=poll_rounds,
                            quiet_sec=0,
                            reset_count=reset_count,
                            total_killed=total_killed,
                            total_gone=total_gone,
                            total_failed=total_failed,
                            last_loop_killed=loop_killed,
                            last_loop_matched=len(matched_now),
                            active_nodes=sorted(seen_nodes),
                            last_event=(
                                f"发现新阻塞 · 本轮清场 +{loop_killed}"
                                if loop_killed > 0
                                else f"存在 {len(terminable_now)} 个未释放事务/查询（异常 {loop_failed}）"
                            ),
                        )

                        if loop_perm_denied_keys and len(loop_perm_denied_keys) == len(terminable_now):
                            if all(perm_fail_counts.get(k, 0) >= 3 for k in loop_perm_denied_keys):
                                unkillable_sessions = [
                                    {
                                        "coorname": str(s.get("coorname") or "Inceptor-HS2"),
                                        "pid": int(s.get("pid") or 0),
                                        "target_id": str(s.get("target_id") or ""),
                                        "target_kind": str(s.get("target_kind") or "txn"),
                                        "usename": str(s.get("usename") or "-"),
                                        "client_ip": str(s.get("client_ip") or "-"),
                                    }
                                    for s in terminable_now
                                ]
                                fatal_err = (
                                    f"检测到 {len(unkillable_sessions)} 个无权限终结的 Inceptor 事务/查询"
                                    f"（如 {unkillable_sessions[0]['target_kind']}:{unkillable_sessions[0]['target_id']}），"
                                    "目标表尚未释放，请联系集群管理员账号处理"
                                )
                                final_status = "PARTIAL" if total_killed > 0 else "FAILED"
                                released = False
                                return
                    elif diag_only_now:
                        # 仅剩不可安全自动终结的表锁诊断记录：不推进静默倒计时、绝不假报释放，连续 2 轮确认后优雅收口
                        for ds in diag_only_now:
                            dkey = str(ds.get("session_key") or "")
                            if dkey and dkey not in seen_diag_keys:
                                seen_diag_keys.add(dkey)
                                res = _terminate_inceptor_target(eff_dialect, sess, ds, action_mode=action_mode)
                                _record_attempt(ds, res)
                        diag_only_rounds += 1
                        KILL_LOCK_PROGRESS_STORE.update(
                            prog_key,
                            phase="SCANNING",
                            poll_round=poll_rounds,
                            quiet_sec=quiet_sec,
                            total_killed=total_killed,
                            total_gone=total_gone,
                            total_failed=total_failed,
                            last_loop_killed=0,
                            last_loop_matched=len(diag_only_now),
                            active_nodes=sorted(seen_nodes),
                            last_event=f"仅剩 {len(diag_only_now)} 条仅锁诊断记录（不可自动 UNLOCK）",
                        )
                        if diag_only_rounds >= 2:
                            unkillable_sessions = [
                                {
                                    "coorname": str(s.get("coorname") or "Inceptor-HS2"),
                                    "pid": int(s.get("pid") or 0),
                                    "target_id": str(s.get("target_id") or ""),
                                    "target_kind": "lock",
                                    "usename": str(s.get("usename") or "-"),
                                    "client_ip": str(s.get("client_ip") or "-"),
                                }
                                for s in diag_only_now
                            ]
                            final_status = "PARTIAL" if total_killed > 0 else "SKIPPED"
                            released = False
                            return
                    else:
                        diag_only_rounds = 0
                        quiet_sec += 1
                        KILL_LOCK_PROGRESS_STORE.update(
                            prog_key,
                            phase="QUIET_COUNTDOWN",
                            poll_round=poll_rounds,
                            quiet_sec=quiet_sec,
                            reset_count=reset_count,
                            total_killed=total_killed,
                            total_gone=total_gone,
                            total_failed=total_failed,
                            last_loop_killed=0,
                            last_loop_matched=0,
                            active_nodes=sorted(seen_nodes),
                            last_event=f"暂无新阻塞锁/事务 · 连续静默 {quiet_sec} / {quiet_target} 秒",
                        )

                    if progress_cb:
                        pct = min(98, int(quiet_sec * 100 / max(1, quiet_target)))
                        progress_cb(
                            pct,
                            "静默清场" if quiet_sec > 0 else "查杀清场",
                            f"静默 {quiet_sec}/{quiet_target}s · 累计终结 {total_killed} 项",
                            quiet_sec,
                            quiet_target,
                        )

                    if quiet_sec >= quiet_target:
                        final_status = "SUCCESS"
                        released = True
                        return

                    elapsed_sec = time.perf_counter() - t_start
                    if elapsed_sec >= max_timeout:
                        final_status = "TIMEOUT"
                        released = False
                        return

                    if _interruptible_sleep(poll_interval, _is_cancelled):
                        final_status = "CANCELLED"
                        return

            try:
                if simulated:
                    sim = _DwsDemoSimulator(targets)
                    _run_with_backend(
                        lambda gt: sim.list_sessions(guard_tick=gt),
                        lambda pid, m, cn: sim.terminate(pid, mode=m, coorname=cn),
                        lambda pid, m, cn: sim.dialect.build_terminate_sql(pid, mode=m, coorname=cn),
                    )
                elif is_inceptor_kill:
                    with open_writable_session(
                        ctx,
                        conn_id,
                        timeout_sec=max(180, int(options["max_timeout_sec"]) + 30),
                        supports_savepoint=False,
                        run_handle=guard.handle,
                    ) as sess:
                        eff_dialect.probe_runtime_mode(sess)
                        _run_inceptor_backend(sess)
                else:
                    with open_writable_session(
                        ctx,
                        conn_id,
                        timeout_sec=max(60, int(options["max_timeout_sec"]) + 30),
                        supports_savepoint=False,
                        run_handle=guard.handle,
                    ) as sess:
                        sess.set_autocommit(True)
                        eff_dialect.probe_runtime_mode(sess)
                        _run_with_backend(
                            lambda _gt: eff_dialect.list_active_sessions(sess),
                            lambda pid, m, cn: eff_dialect.terminate_session(sess, str(pid), mode=m, coorname=cn),
                            lambda pid, m, cn: eff_dialect.build_terminate_sql(pid, mode=m, coorname=cn),
                        )
            except Exception as run_exc:
                if guard.handle.cancel_event.is_set() or guard.handle.reclaimed or _is_cancelled():
                    final_status = "CANCELLED"
                    fatal_err = ""
                else:
                    fatal_err = str(run_exc)
                    final_status = "FAILED"

            total_ms = int((time.perf_counter() - t_start) * 1000)
            nodes_list = sorted(seen_nodes)
            if is_inceptor_kill:
                action_label_txt = "ABORT TRANSACTIONS / KILL QUERY"
            else:
                action_label_txt = "强杀 pg_terminate_backend" if action_mode == "terminate" else "取消 pg_cancel_backend"
            mode_desc = (
                f"持续守护清场 ({action_label_txt}"
                f" · 连续静默 {options['quiet_seconds']}s / 超时 {options['max_timeout_sec']}s)"
                if mode == "guard"
                else f"单次精准查杀 ({action_label_txt})"
            )
            if final_status == "SUCCESS" and mode == "guard":
                conclusion = f"目标表连续 {options['quiet_seconds']} 秒无新活动，已成功释放！"
            elif final_status == "SUCCESS":
                conclusion = f"单次精准查杀完成，共终结 {total_killed} 个{'事务/查询' if is_inceptor_kill else '会话'}。"
            elif final_status == "SKIPPED" and is_inceptor_kill and total_diagnostic > 0:
                conclusion = f"检测到 {total_diagnostic} 条仅锁诊断记录（无关联事务/查询 ID），已安全跳过且未执行 UNLOCK TABLE。"
            elif final_status == "PARTIAL" and is_inceptor_kill and total_diagnostic > 0 and not fatal_err:
                conclusion = f"已终结 {total_killed} 个事务/查询，但仍有 {len(unkillable_sessions) or total_diagnostic} 条仅锁诊断记录未自动解锁，请结合锁明细排查。"
            elif final_status == "TIMEOUT":
                conclusion = f"已达最大运行时长 ({options['max_timeout_sec']} 秒)，退出守护，表可能仍有持续抢锁来源。"
            elif final_status == "CANCELLED":
                conclusion = "守护已被用户手动停止，已完成当前审计封存。"
            else:
                conclusion = fatal_err or "部分或全部目标会话终结失败，请查看异常明细。"

            report_text = "\n".join(
                [
                    f"【便利工具箱 · 表锁清场与会话守护报告 ({eff_dialect.capabilities.display_name})】",
                    "=" * 80,
                    f"审计批次       : {run_id}",
                    f"目标数据源     : {prof_snap['connection_name']} [{'DWS 仿真' if simulated else db_type}]",
                    f"目标表清单     : {', '.join(target_names) if target_names else '全库阻塞/活跃会话'}",
                    f"执行模式       : {mode_desc}",
                    f"清场结论       : {conclusion}",
                    f"累计终结进程数 : {total_killed} 个 (已退出跳过 {total_gone} 个 / 失败 {total_failed} 个)",
                    f"巡检轮次       : {poll_rounds} 轮 (静默重置 {reset_count} 次 · 最终静默 {quiet_sec}/{options['quiet_seconds']} 秒)",
                    f"涉及集群节点   : {', '.join(nodes_list) if nodes_list else '-'}",
                    f"总执行耗时     : {_format_duration_sec(total_ms)}",
                    "-" * 80,
                    "[下发明细]",
                    *(report_lines or ["(本次守护期间未发现需终结的阻塞进程)"]),
                    "=" * 80,
                ]
            )

            final_snapshot = {
                "tool_id": self.descriptor.tool_id,
                "session_kill_mode": kill_mode,
                "mode": mode,
                "action_mode": action_mode,
                "simulated": simulated,
                "target_tables": target_names,
                "released": released,
                "quiet_sec": quiet_sec,
                "quiet_target_sec": int(options["quiet_seconds"]),
                "max_timeout_sec": int(options["max_timeout_sec"]),
                "poll_rounds": poll_rounds,
                "reset_count": reset_count,
                "nodes": nodes_list,
                "total_killed": total_killed,
                "total_gone": total_gone,
                "total_failed": total_failed,
                "total_diagnostic": total_diagnostic,
                "conclusion": conclusion,
                "unkillable_sessions": unkillable_sessions,
            }

            run_record = audit.finalize_run(
                run_id,
                status=final_status,
                matched_tables=max(len(seen_session_keys), len(action_records)),
                succeeded_tables=total_killed,
                failed_tables=total_failed,
                skipped_tables=total_gone + total_diagnostic,
                duration_ms=total_ms,
                report_text=report_text,
                error_message=fatal_err,
                plan_snapshot=final_snapshot,
            )
            guard.mark_finalized()

            if not guard.handle.reclaimed:
                KILL_LOCK_PROGRESS_STORE.update(
                    prog_key,
                    status=final_status,
                    phase="DONE",
                    quiet_sec=quiet_sec,
                    poll_round=poll_rounds,
                    reset_count=reset_count,
                    total_killed=total_killed,
                    total_gone=total_gone,
                    total_failed=total_failed,
                    active_nodes=nodes_list,
                    last_event=conclusion,
                )

            if progress_cb:
                progress_cb(
                    100,
                    "清场完成" if final_status == "SUCCESS" else f"结束 ({final_status})",
                    conclusion,
                    total_killed,
                    max(1, total_killed + total_failed),
                )

            warning_msg = ""
            if final_status == "TIMEOUT":
                warning_msg = f"已达最大超时 ({options['max_timeout_sec']}s) 退出守护，请排查上游重连任务"
            elif final_status == "CANCELLED":
                warning_msg = "守护已被用户手动停止"
            elif final_status == "PARTIAL":
                warning_msg = fatal_err or f"部分进程终结失败（成功 {total_killed} / 失败 {total_failed}）"

            eff_status = str(run_record.get("status") or final_status)
            return {
                "ok": eff_status not in ("FAILED",),
                "tool_id": self.descriptor.tool_id,
                "session_kill_mode": kill_mode,
                "run_id": run_id,
                "status": eff_status,
                "released": released,
                "simulated": simulated,
                "error": fatal_err,
                "warning": warning_msg,
                "message": conclusion,
                "audit_digest": run_record.get("audit_digest", ""),
                "target_tables": target_names,
                "mode": mode,
                "action_mode": action_mode,
                "summary": {
                    "matched_sessions": max(len(seen_session_keys), len(action_records)),
                    "total_killed": total_killed,
                    "total_gone": total_gone,
                    "total_failed": total_failed,
                    "total_diagnostic": total_diagnostic,
                    "quiet_sec": quiet_sec,
                    "quiet_target_sec": int(options["quiet_seconds"]),
                    "poll_rounds": poll_rounds,
                    "reset_count": reset_count,
                    "nodes": nodes_list,
                    "duration_ms": total_ms,
                },
                "sessions": action_records,
                "unkillable_sessions": unkillable_sessions,
                "report_text": report_text,
            }
