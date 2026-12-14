"""Data.O.G「数据迁移」插件核心编排主服务 (service.py).

统一协调：
- 概览、连接安全写锁、Rust Sidecar 引擎探测与配置；
- 迁移前置体检（元数据探测、星型类型诊断、金融小数锁、智能分片与通道规划）；
- 异步/同步作业运行、双级停止（安全暂停/秒级强停）、实时吞吐遥测与断点持久化；
- 断点续跑（铁律跳过清表与删表重建）、合并防丢索引卸建与恢复、.dogarc 原子归档导出与还原；
- 并发跨库行数/金额轧差核对、方案集与轻定时调度、不可篡改 SHA-256 审计账本。
"""

from __future__ import annotations

import collections
import concurrent.futures
import datetime
import json
import os
import re
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Sequence

from core.platform.context import PlatformContext

from .archive import (
    inspect_archive,
    iter_archive_shard_batches,
    resolve_builtin_compression,
    write_archive_manifest,
    write_csv_shard_atomic,
)
from .audit import attach_reconcile_to_receipt, get_receipt, list_receipts, record_receipt
from .db_session import get_endpoint_fingerprint, get_profile_summary, open_readonly_conn, open_writable_conn
from .engines import CancelToken, build_select_expressions, get_protocol_adapter, run_decoupled_db2db_table
from .guard import assert_write_allowed, get_connection_guard, list_connection_guards
from .index_guard import backup_and_drop_secondary_indexes, list_index_backups, restore_index_backup
from .masking import MASK_RULES, compile_row_transformer, render_sql_variables
from .planner import (
    PERF_PRESETS,
    compute_job_fingerprint,
    plan_table_shards,
    resolve_perf_config,
    select_adaptive_highway,
)
from .reconciler import reconcile_table_pair
from .scheduler import LOCAL_SCHEDULER, upsert_plan_schedule
from .sidecar_bridge import (
    SETTING_MASK_SALT,
    build_endpoint_credentials,
    export_plan_cli_bundle,
    get_setting,
    probe_sidecar_status,
    resolve_active_sidecar_binary,
    run_sidecar_ipc_job,
)
from .storage_schema import ensure_migrator_schema
from .type_mapper import (
    build_create_table_ddl,
    map_column_type,
    normalize_dialect,
    qualify_table,
    validate_no_financial_downgrade,
)


def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _safe_slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]+", "_", str(text or "table")).strip("_") or "table"


_SIDECAR_NON_FALLBACK_PATTERNS = (
    "23505",
    "23502",
    "23503",
    "23514",
    "22p02",
    "22001",
    "22003",
    "22007",
    "42p01",
    "42703",
    "42601",
    "42501",
    "duplicate key",
    "violates",
    "does not exist",
    "syntax error",
    "permission denied for",
    "invalid input syntax",
    "value too long",
    "constraint",
    "stage_upsert",
    # 严禁将已通过认证进入流式拉取/写入阶段的超时或网络中断误判为“握手不兼容”！
    "copy to stdout 读取中断",
    "发送 copy to stdout 失败",
    "回退 select 流读取失败",
    "copy in 发送数据失败",
    "读取 copy 完成响应失败",
    "发送 copydone 失败",
    "目标写入通道发生异常",
    "目标写入通道已关闭",
    "任务已强行中止",
    "inceptor fetchresults 流读取中断",
    "fetchresults",
    "executestatement",
)

_SIDECAR_FALLBACK_PATTERNS = (
    "28000",
    "28p01",
    "invalid username/password",
    "password authentication failed",
    "login denied",
    "pg_hba",
    "认证",
    "scram",
    "sha-256",
    "sha256",
    "md5",
    "sm3",
    "opengauss",
    "gaussdb",
    "ssl",
    "tls",
    "sslrequest",
    "certificate",
    "handshake",
    "握手",
    "连接 dws",
    "连接 pgsql",
    "连接 kingbase",
    "连接 mysql",
    "连接星环",
    "连接失败",
    "无法建立星环",
    "建立 tls",
    "建立 rustls",
    "解析地址",
    "startup",
    "rust sidecar 异常退出",
    "unexpectedeof",
    "unexpected eof",
    "broken pipe",
    "connection reset",
    "connection refused",
    "timed out",
    "timeout",
    "exec format error",
    "winerror",
    "bad cpu type",
    "no such file",
    "cannot execute",
    "permission denied",
    "dll",
    "oserror",
    "暂不支持方言",
)


def _is_sidecar_prestream_fallback_error(err_text: str) -> bool:
    """判断 Rust Sidecar 在写出 0 行前的异常是否属于连接/TLS/认证握手不兼容（严格排除目标 SQL/约束/DDL 错误）."""
    low = str(err_text or "").strip().lower()
    if not low:
        return False
    if any(tok in low for tok in _SIDECAR_NON_FALLBACK_PATTERNS):
        return False
    return any(tok in low for tok in _SIDECAR_FALLBACK_PATTERNS)


class _LiveJobState:
    """运行中任务的实时遥测内存态（供 SSE 与轮询零延迟、零 SQLite 锁争用读取）."""

    def __init__(
        self,
        job_id: str,
        total_tables: int,
        total_shards: int,
        engine_used: str,
        *,
        job_mode: str = "db2db",
        src_label: str = "",
        tgt_label: str = "",
        is_resume: bool = False,
        total_estimated_rows: int = 0,
        mem_budget_mb: int = 1024,
        phase: str = "preparing",
        phase_detail: str = "正在初始化传输通道...",
    ) -> None:
        self.lock = threading.Lock()
        self.job_id = job_id
        self.job_mode = job_mode
        self.src_label = src_label
        self.tgt_label = tgt_label
        self.is_resume = bool(is_resume)
        self.cancel_token = CancelToken()
        self.status = "running"
        self.engine_used = engine_used
        self.phase = phase
        self.phase_detail = phase_detail
        self.total_tables = total_tables
        self.done_tables = 0
        self.total_shards = max(1, total_shards)
        self.done_shards = 0
        self.failed_shards = 0
        self.total_estimated_rows = max(0, int(total_estimated_rows or 0))
        self.rows_done = 0
        self.rows_read = 0
        self.bytes_done = 0
        self.bytes_read = 0
        self.mem_mb = 0.0
        self.buffer_mb = 0.0
        self.rss_mb = 0.0
        self.mem_budget_mb = max(64, int(mem_budget_mb or 1024))
        self.mb_per_sec = 0.0
        self.rows_per_sec = 0
        self.active_readers = 0
        self.active_writers = 0
        self.queue_depth = 0
        self.sparkline: List[float] = [0.0]
        self.current_table = ""
        self.active_highway = ""
        self.started_ts = time.perf_counter()
        self.table_states: List[Dict[str, Any]] = []
        self.shards: List[Dict[str, Any]] = []
        self.error_msg = ""
        self._window: collections.deque = collections.deque([(self.started_ts, 0, 0)], maxlen=32)
        self._read_window: collections.deque = collections.deque([(self.started_ts, 0, 0)], maxlen=32)
        self._last_spark_ts = self.started_ts
        self._last_sidecar_ts = 0.0
        self._base_resume_rows = 0
        self._base_resume_bytes = 0
        self._table_slots: Dict[int, Dict[str, Any]] = {}

    def init_table_slots(self, table_states: Sequence[Dict[str, Any]], base_resume_rows: int, base_resume_bytes: int) -> None:
        with self.lock:
            self._base_resume_rows = int(base_resume_rows or 0)
            self._base_resume_bytes = int(base_resume_bytes or 0)
            self._table_slots = {
                idx: {
                    "resume_rows": int(ts.get("rows_done") or 0),
                    "rows_done": 0,
                    "bytes_done": 0,
                    "rows_read": 0,
                    "bytes_read": 0,
                    "active_readers": 0,
                    "active_writers": 0,
                    "queue_depth": 0,
                    "buffer_mb": 0.0,
                    "rss_mb": 0.0,
                    "mb_per_sec": 0.0,
                    "rows_per_sec": 0,
                    "sidecar_active": False,
                }
                for idx, ts in enumerate(table_states)
            }

    def _ensure_slot_locked(self, t_idx: int) -> Dict[str, Any]:
        slot = self._table_slots.get(t_idx)
        if slot is None:
            resume_r = int(self.table_states[t_idx].get("rows_done") or 0) if 0 <= t_idx < len(self.table_states) else 0
            slot = {
                "resume_rows": resume_r,
                "rows_done": 0,
                "bytes_done": 0,
                "rows_read": 0,
                "bytes_read": 0,
                "active_readers": 0,
                "active_writers": 0,
                "queue_depth": 0,
                "buffer_mb": 0.0,
                "rss_mb": 0.0,
                "mb_per_sec": 0.0,
                "rows_per_sec": 0,
                "sidecar_active": False,
            }
            self._table_slots[t_idx] = slot
        return slot

    def _recompute_totals_locked(self, now: float, *, use_sidecar_rates: bool = False) -> None:
        total_r_done = self._base_resume_rows + sum(int(s["rows_done"]) for s in self._table_slots.values())
        total_b_done = self._base_resume_bytes + sum(int(s["bytes_done"]) for s in self._table_slots.values())
        total_r_read = self._base_resume_rows + sum(max(int(s["rows_read"]), int(s["rows_done"])) for s in self._table_slots.values())
        total_b_read = self._base_resume_bytes + sum(max(int(s["bytes_read"]), int(s["bytes_done"])) for s in self._table_slots.values())
        self.rows_done = total_r_done
        self.bytes_done = total_b_done
        self.rows_read = max(total_r_read, total_r_done)
        self.bytes_read = max(total_b_read, total_b_done)
        self.active_readers = sum(int(s["active_readers"]) for s in self._table_slots.values())
        self.active_writers = sum(int(s["active_writers"]) for s in self._table_slots.values())
        self.queue_depth = sum(int(s["queue_depth"]) for s in self._table_slots.values())
        self.buffer_mb = round(sum(float(s["buffer_mb"]) for s in self._table_slots.values()), 1)
        self.rss_mb = round(sum(float(s["rss_mb"]) for s in self._table_slots.values()), 1)
        self.mem_mb = round(max(self.buffer_mb, self.rss_mb), 1)
        if use_sidecar_rates and any(s.get("sidecar_active") for s in self._table_slots.values()):
            self.mb_per_sec = round(sum(float(s["mb_per_sec"]) for s in self._table_slots.values()), 4)
            self.rows_per_sec = sum(int(s["rows_per_sec"]) for s in self._table_slots.values())
            if (now - self._last_spark_ts) >= 0.25:
                self.sparkline = (self.sparkline + [self.mb_per_sec])[-28:]
                self._last_spark_ts = now
        else:
            eff_b = self.bytes_done if self.bytes_done > 0 else self.bytes_read
            eff_r = self.rows_done if self.rows_done > 0 else self.rows_read
            self._record_window_locked(now, eff_b, eff_r)

    def refresh_current_table_label(self) -> None:
        with self.lock:
            running = [str(ts.get("table_key") or "") for ts in self.table_states if ts.get("status") == "running" and ts.get("table_key")]
            if len(running) == 1:
                self.current_table = running[0]
            elif len(running) > 1:
                self.current_table = f"{running[0]} (+{len(running) - 1} 表并行)"

    def reset_table_slot(self, t_idx: int) -> None:
        now = time.perf_counter()
        with self.lock:
            slot = self._ensure_slot_locked(t_idx)
            slot.update(
                {
                    "rows_done": 0,
                    "bytes_done": 0,
                    "rows_read": 0,
                    "bytes_read": 0,
                    "active_readers": 0,
                    "active_writers": 0,
                    "queue_depth": 0,
                    "buffer_mb": 0.0,
                    "rss_mb": 0.0,
                    "mb_per_sec": 0.0,
                    "rows_per_sec": 0,
                    "sidecar_active": False,
                }
            )
            if 0 <= t_idx < len(self.table_states):
                self.table_states[t_idx]["rows_done"] = slot["resume_rows"]
            self._recompute_totals_locked(now, use_sidecar_rates=False)

    def finalize_table_slot(self, t_idx: int, committed_rows: int, committed_bytes: int) -> None:
        now = time.perf_counter()
        with self.lock:
            slot = self._ensure_slot_locked(t_idx)
            slot["rows_done"] = int(committed_rows or 0)
            slot["bytes_done"] = int(committed_bytes or 0)
            slot["rows_read"] = max(int(slot["rows_read"]), int(committed_rows or 0))
            slot["bytes_read"] = max(int(slot["bytes_read"]), int(committed_bytes or 0))
            slot["active_readers"] = 0
            slot["active_writers"] = 0
            slot["queue_depth"] = 0
            slot["buffer_mb"] = 0.0
            slot["rss_mb"] = 0.0
            slot["mb_per_sec"] = 0.0
            slot["rows_per_sec"] = 0
            slot["sidecar_active"] = False
            if 0 <= t_idx < len(self.table_states):
                self.table_states[t_idx]["rows_done"] = slot["resume_rows"] + slot["rows_done"]
            self._recompute_totals_locked(now, use_sidecar_rates=any(s.get("sidecar_active") for s in self._table_slots.values()))

    def set_phase(self, phase: str, detail: str = "") -> None:
        with self.lock:
            if phase:
                self.phase = str(phase)
            if detail:
                self.phase_detail = str(detail)

    @staticmethod
    def _sample_window(win: collections.deque, now: float, total_bytes: int, total_rows: int) -> tuple[float, int]:
        win.append((now, total_bytes, total_rows))
        while len(win) > 2 and (now - win[0][0]) > 2.0:
            win.popleft()
        old_ts, old_b, old_r = win[0]
        dt = now - old_ts
        if dt >= 0.15:
            db = max(0, total_bytes - old_b)
            dr = max(0, total_rows - old_r)
            return round((db / (1024 * 1024)) / dt, 4), int(round(dr / dt))
        return 0.0, 0

    def _record_window_locked(self, now: float, eff_bytes: int, eff_rows: int) -> None:
        w_mb, w_rps = self._sample_window(self._window, now, self.bytes_done, self.rows_done)
        r_mb, r_rps = self._sample_window(self._read_window, now, self.bytes_read, self.rows_read)
        if self.bytes_done > 0:
            self.mb_per_sec = w_mb
            self.rows_per_sec = w_rps if w_rps > 0 else r_rps
        else:
            self.mb_per_sec = r_mb
            self.rows_per_sec = r_rps
        if (now - self._last_spark_ts) >= 0.25:
            self.sparkline = (self.sparkline + [self.mb_per_sec])[-28:]
            self._last_spark_ts = now

    def add_read_progress(self, rows: int, nbytes: int, mem_bytes: int, *, t_idx: Optional[int] = None) -> None:
        now = time.perf_counter()
        with self.lock:
            if t_idx is not None:
                slot = self._ensure_slot_locked(t_idx)
                slot["rows_read"] += int(rows or 0)
                slot["bytes_read"] += int(nbytes or 0)
                slot["buffer_mb"] = round(max(0, mem_bytes) / (1024 * 1024), 1)
                self._recompute_totals_locked(now, use_sidecar_rates=False)
                return
            self.rows_read += int(rows or 0)
            self.bytes_read += int(nbytes or 0)
            buf_mb = round(max(0, mem_bytes) / (1024 * 1024), 1)
            self.buffer_mb = buf_mb
            self.mem_mb = max(buf_mb, self.rss_mb)
            self._record_window_locked(now, self.bytes_read, self.rows_read)

    def add_progress(self, rows: int, nbytes: int, mem_bytes: int, *, t_idx: Optional[int] = None) -> None:
        now = time.perf_counter()
        with self.lock:
            r_inc = int(rows or 0)
            b_inc = int(nbytes or 0)
            if t_idx is not None:
                slot = self._ensure_slot_locked(t_idx)
                slot["rows_done"] += r_inc
                slot["bytes_done"] += b_inc
                slot["rows_read"] = max(slot["rows_read"], slot["rows_done"])
                slot["bytes_read"] = max(slot["bytes_read"], slot["bytes_done"])
                slot["buffer_mb"] = round(max(0, mem_bytes) / (1024 * 1024), 1)
                if 0 <= t_idx < len(self.table_states):
                    self.table_states[t_idx]["rows_done"] = slot["resume_rows"] + slot["rows_done"]
                self._recompute_totals_locked(now, use_sidecar_rates=False)
                return
            self.rows_done += r_inc
            self.bytes_done += b_inc
            self.rows_read = max(self.rows_read, self.rows_done)
            self.bytes_read = max(self.bytes_read, self.bytes_done)
            buf_mb = round(max(0, mem_bytes) / (1024 * 1024), 1)
            self.buffer_mb = buf_mb
            self.mem_mb = max(buf_mb, self.rss_mb)
            self._record_window_locked(now, self.bytes_done, self.rows_done)

    def apply_sidecar_progress(
        self,
        evt: Dict[str, Any],
        *,
        t_idx: int,
        base_rows: int = 0,
        base_bytes: int = 0,
        table_base_rows: int = 0,
    ) -> None:
        _ = (base_rows, base_bytes, table_base_rows)
        now = time.perf_counter()
        with self.lock:
            slot = self._ensure_slot_locked(t_idx)
            t_rows = int(evt.get("rows_done") or 0)
            t_bytes = int(evt.get("bytes_done") or 0)
            t_read_rows = int(evt.get("rows_read") or t_rows)
            t_read_bytes = int(evt.get("bytes_read") or t_bytes)
            slot["rows_done"] = t_rows
            slot["bytes_done"] = t_bytes
            slot["rows_read"] = max(t_read_rows, t_rows)
            slot["bytes_read"] = max(t_read_bytes, t_bytes)
            slot["buffer_mb"] = round(float(evt.get("buffer_mb") or 0.0), 1)
            slot["rss_mb"] = round(float(evt.get("rss_mb") or evt.get("mem_mb") or 0.0), 1)
            slot["mb_per_sec"] = round(float(evt.get("mb_per_sec") or 0.0), 4)
            slot["rows_per_sec"] = int(evt.get("rows_per_sec") or 0)
            slot["active_readers"] = int(evt.get("active_readers") or 0)
            slot["active_writers"] = int(evt.get("active_writers") or 0)
            slot["queue_depth"] = int(evt.get("queue_depth") or 0)
            slot["sidecar_active"] = True
            if 0 <= t_idx < len(self.table_states):
                self.table_states[t_idx]["rows_done"] = slot["resume_rows"] + t_rows
            if evt.get("phase"):
                self.phase = str(evt["phase"])
            if evt.get("phase_detail"):
                self.phase_detail = str(evt["phase_detail"])
            self._last_sidecar_ts = now
            self._recompute_totals_locked(now, use_sidecar_rates=True)

    def snapshot(self) -> Dict[str, Any]:
        now = time.perf_counter()
        with self.lock:
            elapsed_ms = int((now - self.started_ts) * 1000)
            elapsed_sec = max(0.05, elapsed_ms / 1000.0)
            eff_bytes = self.bytes_done if self.bytes_done > 0 else self.bytes_read
            eff_rows = self.rows_done if self.rows_done > 0 else self.rows_read
            avg_spd = round((eff_bytes / (1024 * 1024)) / elapsed_sec, 4)

            # 若非 Sidecar 刚推送过且超过 2 秒无新批到达，按滑动窗口诚实刷新瞬时速率（绝不卡死在旧峰值）
            if self.status == "running" and (now - self._last_sidecar_ts) > 1.5 and self._window:
                self._record_window_locked(now, eff_bytes, eff_rows)

            if self.status == "done":
                pct = 100
            else:
                shard_pct = int((self.done_shards / max(1, self.total_shards)) * 100)
                row_pct = (
                    min(99, int((eff_rows / self.total_estimated_rows) * 99))
                    if self.total_estimated_rows > 0 and eff_rows > 0
                    else 0
                )
                pct = min(99, max(shard_pct, row_pct))
                if self.status == "running" and pct == 0 and eff_rows > 0:
                    pct = 1

            eta_ms: Optional[int] = None
            if self.status == "running" and self.total_estimated_rows > eff_rows > 0:
                eff_rps = self.rows_per_sec if self.rows_per_sec > 0 else (eff_rows / elapsed_sec)
                if eff_rps > 0:
                    eta_ms = int(((self.total_estimated_rows - eff_rows) / eff_rps) * 1000)

            return {
                "job_id": self.job_id,
                "job_mode": self.job_mode,
                "src_label": self.src_label,
                "tgt_label": self.tgt_label,
                "is_resume": self.is_resume,
                "status": self.status,
                "phase": self.phase,
                "phase_detail": self.phase_detail,
                "engine_used": self.engine_used,
                "pct": pct,
                "total_tables": self.total_tables,
                "done_tables": self.done_tables,
                "total_shards": self.total_shards,
                "done_shards": self.done_shards,
                "failed_shards": self.failed_shards,
                "total_estimated_rows": self.total_estimated_rows,
                "rows_done": self.rows_done,
                "rows_read": self.rows_read,
                "bytes_done": self.bytes_done,
                "mem_mb": self.mem_mb,
                "buffer_mb": self.buffer_mb,
                "rss_mb": self.rss_mb,
                "mem_budget_mb": self.mem_budget_mb,
                "mb_per_sec": self.mb_per_sec,
                "rows_per_sec": self.rows_per_sec,
                "avg_mb_per_sec": avg_spd,
                "active_readers": self.active_readers,
                "active_writers": self.active_writers,
                "queue_depth": self.queue_depth,
                "sparkline": list(self.sparkline),
                "current_table": self.current_table,
                "active_highway": self.active_highway,
                "elapsed_ms": elapsed_ms,
                "eta_ms": eta_ms,
                "table_states": [dict(t) for t in self.table_states],
                "shards": [dict(s) for s in self.shards],
                "error_msg": self.error_msg,
            }


def get_live_job_snapshot(job_id: str) -> Optional[Dict[str, Any]]:
    """供 SSE 与轮询端点零 SQLite 锁争用直读运行态内存快照（在锁内严格核验 status 杜绝终态丢回执竞态）."""
    with _LIVE_JOBS_LOCK:
        live = _LIVE_JOBS.get(job_id)
    if live is None:
        return None
    snap = live.snapshot()
    if snap.get("status") != "running":
        return None
    snap["receipt"] = None
    return snap


_LIVE_JOBS_LOCK = threading.Lock()
_LIVE_JOBS: Dict[str, _LiveJobState] = {}


class DataMigratorService:
    """Data.O.G 数据迁移插件核心服务."""

    def __init__(self, ctx: PlatformContext) -> None:
        self.ctx = ctx
        ensure_migrator_schema(ctx.store)

    # =========================================================================
    # 1. 概览与基础字典
    # =========================================================================

    def get_overview(self) -> Dict[str, Any]:
        connections = list_connection_guards(self.ctx)
        sidecar = probe_sidecar_status(self.ctx.store)
        pending_indexes = list_index_backups(self.ctx.store, pending_only=True)
        plans = self.list_plans()
        receipts = list_receipts(self.ctx.store, limit=50)
        active_jobs = []
        with _LIVE_JOBS_LOCK:
            for j in _LIVE_JOBS.values():
                if j.status == "running":
                    active_jobs.append(j.snapshot())

        return {
            "ok": True,
            "plugin_id": "data_migrator",
            "connections": connections,
            "sidecar": sidecar,
            "presets": list(PERF_PRESETS.values()),
            "mask_rules": [{"id": k, **v} for k, v in MASK_RULES.items()],
            "write_modes": [
                {"id": "append", "label": "追加写入"},
                {"id": "truncate", "label": "清表重灌"},
                {"id": "delete_insert", "label": "按日期先删后写"},
                {"id": "recreate", "label": "删表重建"},
                {"id": "upsert", "label": "主键合并"},
            ],
            "last_src_conn_id": self.ctx.store.get_meta("data_migrator_last_src_conn_id", ""),
            "last_tgt_conn_id": self.ctx.store.get_meta("data_migrator_last_tgt_conn_id", ""),
            "plan_count": len(plans),
            "receipt_count": len(receipts),
            "pending_index_count": len(pending_indexes),
            "pending_indexes": pending_indexes,
            "active_jobs": active_jobs,
        }

    # =========================================================================
    # 2. 迁移前置体检：表结构探查、星型映射、智能分片与通道规划
    # =========================================================================

    def _get_source_columns(
        self,
        *,
        job_mode: str,
        src_conn_id: str,
        archive_manifest: Optional[Dict[str, Any]],
        src_schema: str,
        src_table: str,
    ) -> Dict[str, Any]:
        if job_mode == "restore":
            if not archive_manifest:
                raise ValueError("归档还原模式必须提供有效的 .dogarc 归档路径")
            for tbl in archive_manifest.get("tables") or []:
                if tbl.get("table_name") == src_table and (not src_schema or tbl.get("schema_name") == src_schema):
                    return {
                        "columns": tbl.get("columns") or [],
                        "primary_keys": tbl.get("primary_keys") or [],
                        "distribute_keys": tbl.get("distribute_keys") or [],
                        "archive_table_meta": tbl,
                    }
            raise ValueError(f"归档清单中未找到表 {src_schema}.{src_table}")

        meta = self.ctx.metadata_hub.get_table_metadata(src_conn_id, src_schema or "main", src_table)
        if hasattr(meta, "to_dict"):
            meta_dict = meta.to_dict()
        elif isinstance(meta, dict):
            meta_dict = meta
        else:
            meta_dict = {"columns": []}
        cols = meta_dict.get("columns") or []
        pks = list(meta_dict.get("primary_keys") or [])
        if not pks:
            pks = [str(c.get("column_name")) for c in cols if c.get("is_primary_key")]
        return {
            "columns": cols,
            "primary_keys": pks,
            "distribute_keys": list(meta_dict.get("distribute_keys") or []),
            "archive_table_meta": None,
        }

    def preflight(self, req: Dict[str, Any]) -> Dict[str, Any]:
        job_mode = str(req.get("job_mode") or "db2db").strip().lower()
        src_conn_id = str(req.get("src_conn_id") or "").strip()
        tgt_conn_id = str(req.get("tgt_conn_id") or "").strip()
        archive_path = str(req.get("archive_path") or "").strip()
        archive_comp = str(req.get("archive_compression") or "gzip").strip().lower()
        write_mode = str(req.get("write_mode") or "append").strip().lower()
        perf_preset = str(req.get("perf_preset") or "balanced").strip().lower()
        variables = dict(req.get("variables") or {})
        advanced = dict(req.get("advanced") or {})
        raw_tables = list(req.get("tables") or [])

        src_prof = self.ctx.connection_hub.require_profile(src_conn_id) if job_mode != "restore" and src_conn_id else None
        tgt_prof = self.ctx.connection_hub.require_profile(tgt_conn_id) if job_mode != "export" and tgt_conn_id else None
        archive_info = inspect_archive(archive_path) if job_mode == "restore" and archive_path else None

        if job_mode == "restore" and archive_info and not raw_tables:
            raw_tables = [
                {
                    "src_schema": t.get("schema_name", ""),
                    "src_table": t.get("table_name", ""),
                    "tgt_schema": getattr(tgt_prof, "default_schema", "") if tgt_prof else "",
                    "tgt_table": t.get("table_name", ""),
                }
                for t in archive_info.get("tables") or []
            ]

        if not raw_tables:
            raise ValueError("请至少选择 1 张需要迁移或归档的表")

        src_db_type = (
            normalize_dialect(archive_info.get("source_db_type", "SQLITE"))
            if job_mode == "restore" and archive_info
            else normalize_dialect(getattr(src_prof, "db_type", "SQLITE"))
        )
        tgt_db_type = (
            src_db_type
            if job_mode == "export"
            else normalize_dialect(getattr(tgt_prof, "db_type", "SQLITE"))
        )

        sidecar = probe_sidecar_status(self.ctx.store)
        perf_cfg = resolve_perf_config(perf_preset, advanced)
        tgt_guard = get_connection_guard(self.ctx.store, tgt_conn_id) if tgt_conn_id and job_mode != "export" else None

        def _plan_one_table(spec: Dict[str, Any]) -> Dict[str, Any]:
            src_schema = str(spec.get("src_schema") or (getattr(src_prof, "default_schema", "") if src_prof else "") or "main").strip()
            src_table = str(spec.get("src_table") or "").strip()
            tgt_schema = str(spec.get("tgt_schema") or (getattr(tgt_prof, "default_schema", "") if tgt_prof else src_schema) or "main").strip()
            tgt_table = str(spec.get("tgt_table") or src_table).strip()
            eff_write_mode = str(spec.get("write_mode") or write_mode).strip().lower()
            where_sql = str(spec.get("where_sql") or "").strip()
            delete_where_sql = str(spec.get("delete_where_sql") or where_sql).strip()

            meta_info = self._get_source_columns(
                job_mode=job_mode,
                src_conn_id=src_conn_id,
                archive_manifest=archive_info,
                src_schema=src_schema,
                src_table=src_table,
            )
            src_cols = meta_info["columns"]
            pks = list(spec.get("key_columns") or meta_info["primary_keys"])

            existing_map = {
                str(c.get("source_column") or "").lower(): c
                for c in (spec.get("column_mappings") or [])
                if c.get("source_column")
            }
            mappings: List[Dict[str, Any]] = []
            warn_cnt = 0
            confirm_cnt = 0
            mask_cnt = 0
            auto_reconcile_cols: List[str] = []

            for c in src_cols:
                cname = str(c.get("column_name") or "")
                ctype = str(c.get("data_type") or "TEXT")
                mapped = map_column_type(ctype, src_db_type, tgt_db_type)
                user_c = existing_map.get(cname.lower())

                tgt_col_name = str(user_c.get("target_column") or cname) if user_c else cname
                tgt_col_type = str(user_c.get("target_type") or mapped["target_type"]) if user_c else mapped["target_type"]
                keep = bool(user_c.get("keep", True)) if user_c else True
                mask_rule = str(user_c.get("mask_rule") or "none") if user_c else "none"
                if keep:
                    validate_no_financial_downgrade(ctype, tgt_col_type)
                    if mask_rule != "none":
                        mask_cnt += 1
                    if mapped["diag_level"] == "semantic_warn":
                        warn_cnt += 1
                    elif mapped["diag_level"] == "manual_confirm":
                        confirm_cnt += 1
                    if mapped["is_financial_decimal"] or any(
                        tok in ctype.lower() for tok in ("amt", "decimal", "numeric", "real", "double", "float")
                    ) or any(tok in cname.lower() for tok in ("amt", "amount", "bal", "balance", "limit")):
                        auto_reconcile_cols.append(cname)

                mappings.append(
                    {
                        "source_column": cname,
                        "source_type": ctype,
                        "target_column": tgt_col_name,
                        "target_type": tgt_col_type,
                        "is_not_null": bool(c.get("is_not_null")),
                        "is_primary_key": bool(c.get("is_primary_key")) or (cname in pks),
                        "keep": keep,
                        "mask_rule": mask_rule,
                        "diag_level": mapped["diag_level"],
                        "diag_note": mapped["diag_note"],
                        "is_financial_decimal": mapped["is_financial_decimal"],
                    }
                )

            derived_cols = list(spec.get("derived_columns") or [])
            ddl_cols = list(mappings) + [
                {
                    "target_column": d.get("target_column"),
                    "target_type": d.get("target_type") or "VARCHAR(64)",
                    "keep": bool(d.get("keep", True)),
                }
                for d in derived_cols
            ]
            create_ddl = build_create_table_ddl(
                tgt_schema,
                tgt_table,
                ddl_cols,
                tgt_db_type,
                primary_keys=pks,
                distribute_keys=meta_info["distribute_keys"],
            )

            highway = select_adaptive_highway(
                job_mode=job_mode,
                src_profile=src_prof,
                tgt_profile=tgt_prof,
                column_mappings=mappings,
                rust_sidecar_ready=bool(sidecar.get("available")),
                archive_compression=archive_comp,
            )

            if job_mode == "restore" and meta_info.get("archive_table_meta"):
                arc_shards = meta_info["archive_table_meta"].get("shards") or []
                shard_plan = {
                    "strategy_used": "archive_shards",
                    "strategy_label": f"归档分片直读 ({len(arc_shards)} 片)",
                    "estimated_rows": sum(int(s.get("rows") or 0) for s in arc_shards),
                    "shards": [
                        {
                            "shard_idx": int(s.get("shard_idx", i)),
                            "label": str(s.get("file") or f"shard_{i}"),
                            "predicate_sql": "",
                            "archive_shard": s,
                        }
                        for i, s in enumerate(arc_shards)
                    ],
                }
            else:
                shard_plan = plan_table_shards(
                    self.ctx,
                    src_conn_id=src_conn_id,
                    schema_name=src_schema,
                    table_name=src_table,
                    columns=src_cols,
                    highway=highway,
                    perf_cfg=perf_cfg,
                    shard_strategy=str(spec.get("shard_strategy") or "auto"),
                    shard_column=str(spec.get("shard_column") or ""),
                    requested_shards=int(spec.get("shard_count") or 0),
                    base_where=where_sql,
                    custom_predicates=spec.get("custom_predicates") or [],
                    variables=variables,
                )

            reconcile_cols = list(spec.get("reconcile_columns") or auto_reconcile_cols[:4])
            est_rows = int(shard_plan.get("estimated_rows") or 0)

            return {
                "table_key": f"{src_schema}.{src_table}",
                "src_db_type": src_db_type,
                "src_schema": src_schema,
                "src_table": src_table,
                "tgt_schema": tgt_schema,
                "tgt_table": tgt_table,
                "write_mode": eff_write_mode,
                "where_sql": where_sql,
                "delete_where_sql": delete_where_sql,
                "shard_strategy": str(spec.get("shard_strategy") or "auto"),
                "shard_column": str(spec.get("shard_column") or ""),
                "shard_count": int(spec.get("shard_count") or 0),
                "custom_predicates": list(spec.get("custom_predicates") or []),
                "key_columns": pks,
                "column_mappings": mappings,
                "derived_columns": derived_cols,
                "reconcile_columns": reconcile_cols,
                "auto_create_target": bool(spec.get("auto_create_target", True)),
                "create_ddl": create_ddl,
                "highway": highway,
                "shard_strategy_used": shard_plan["strategy_used"],
                "shard_strategy_label": shard_plan["strategy_label"],
                "shards": shard_plan["shards"],
                "estimated_rows": est_rows,
                "warn_count": warn_cnt,
                "confirm_count": confirm_cnt,
                "mask_count": mask_cnt,
            }

        if len(raw_tables) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(raw_tables))) as pool:
                planned_tables = list(pool.map(_plan_one_table, raw_tables))
        else:
            planned_tables = [_plan_one_table(raw_tables[0])]

        total_est_rows = sum(int(t.get("estimated_rows") or 0) for t in planned_tables)
        total_shards = sum(len(t.get("shards") or []) for t in planned_tables)

        src_fp = get_endpoint_fingerprint(src_prof) if src_prof else ""
        tgt_fp = get_endpoint_fingerprint(tgt_prof) if tgt_prof else ""
        fingerprint = compute_job_fingerprint(
            job_mode=job_mode,
            src_fp=src_fp,
            tgt_fp=tgt_fp,
            archive_path=archive_path,
            write_mode=write_mode,
            table_plans=planned_tables,
        )

        # 检查是否已有同指纹的未完成断点可续跑
        resumable_job_id = ""
        with self.ctx.store.module_db(scope="private") as conn:
            row = conn.execute(
                """
                SELECT job_id FROM plg_data_migrator_jobs
                WHERE fingerprint = ? AND status IN ('paused', 'aborted', 'failed', 'partial')
                ORDER BY started_at DESC LIMIT 1
                """,
                (fingerprint,),
            ).fetchone()
            if row:
                resumable_job_id = str(row["job_id"])

        return {
            "ok": True,
            "job_mode": job_mode,
            "src_db_type": src_db_type,
            "tgt_db_type": tgt_db_type,
            "source_summary": get_profile_summary(src_prof) if src_prof else {"name": archive_path, "db_type": src_db_type},
            "target_summary": get_profile_summary(tgt_prof) if tgt_prof else {"name": archive_path, "db_type": tgt_db_type},
            "target_guard": tgt_guard,
            "perf_config": perf_cfg,
            "sidecar_available": bool(sidecar.get("available")),
            "fingerprint": fingerprint,
            "resumable_job_id": resumable_job_id,
            "total_estimated_rows": total_est_rows,
            "total_shards": total_shards,
            "tables": planned_tables,
        }

    # =========================================================================
    # 3. 作业启动、断点持久化、双级停止与续跑（铁律禁清表）
    # =========================================================================

    def _load_completed_shards(
        self,
        *,
        is_resume: bool,
        resume_from_job_id: str,
        resume_mode: str,
    ) -> Dict[str, Dict[str, Any]]:
        completed_shard_keys: Dict[str, Dict[str, Any]] = {}
        if is_resume and resume_from_job_id and resume_mode != "fresh":
            with self.ctx.store.module_db(scope="private") as conn:
                rows = conn.execute(
                    "SELECT * FROM plg_data_migrator_shards WHERE job_id = ?",
                    (resume_from_job_id,),
                ).fetchall()
                for r in rows:
                    d = dict(r)
                    sk = f"{d['table_key']}::{d['shard_idx']}"
                    if d["status"] == "done":
                        completed_shard_keys[sk] = d
        return completed_shard_keys

    def _populate_job_plan_state(
        self,
        *,
        job_id: str,
        plan: Dict[str, Any],
        req: Dict[str, Any],
        live: _LiveJobState,
        completed_shard_keys: Dict[str, Dict[str, Any]],
    ) -> None:
        tables = plan["tables"]
        engine_used = tables[0]["highway"]["highway"] if tables else "builtin"
        total_shards = sum(len(t["shards"]) for t in tables)
        now_s = _now_str()
        title = str(req.get("title") or "").strip() or (
            f"{plan['source_summary'].get('name', '')} → {plan['target_summary'].get('name', '')}"
        )

        with self.ctx.store.module_db(scope="private") as conn:
            conn.execute(
                """
                UPDATE plg_data_migrator_jobs
                SET fingerprint = ?, title = ?, src_label = ?, tgt_label = ?,
                    engine_used = ?, total_tables = ?, total_shards = ?, done_shards = ?
                WHERE job_id = ?
                """,
                (
                    plan["fingerprint"],
                    title,
                    plan["source_summary"].get("name", ""),
                    plan["target_summary"].get("name", ""),
                    engine_used,
                    len(tables),
                    total_shards,
                    len(completed_shard_keys),
                    job_id,
                ),
            )
            for t in tables:
                for sh in t["shards"]:
                    sk = f"{t['table_key']}::{sh['shard_idx']}"
                    prev = completed_shard_keys.get(sk)
                    sid = f"{job_id}::{t['table_key']}::{sh['shard_idx']}"
                    sh["shard_id"] = sid
                    sh["table_key"] = t["table_key"]
                    sh["strategy"] = t["shard_strategy_used"]
                    if prev:
                        sh["status"] = "done"
                        sh["rows_done"] = int(prev.get("rows_done") or 0)
                        sh["bytes_done"] = int(prev.get("bytes_done") or 0)
                    else:
                        sh["status"] = "pending"
                        sh["rows_done"] = 0
                        sh["bytes_done"] = 0
                    conn.execute(
                        """
                        INSERT INTO plg_data_migrator_shards (
                            shard_id, job_id, fingerprint, table_key, shard_idx,
                            shard_label, predicate_sql, partition_name, partition_names_json,
                            table_sample_sql, status, rows_done, bytes_done,
                            elapsed_ms, error_msg, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', ?)
                        """,
                        (
                            sid,
                            job_id,
                            plan["fingerprint"],
                            t["table_key"],
                            int(sh["shard_idx"]),
                            str(sh.get("label") or ""),
                            str(sh.get("predicate_sql") or ""),
                            str(sh.get("partition_name") or ""),
                            json.dumps(sh.get("partition_names") or [], ensure_ascii=False),
                            str(sh.get("table_sample_sql") or ""),
                            sh["status"],
                            sh["rows_done"],
                            sh["bytes_done"],
                            now_s,
                        ),
                    )

        resume_rows_sum = sum(int(p.get("rows_done") or 0) for p in completed_shard_keys.values())
        resume_bytes_sum = sum(int(p.get("bytes_done") or 0) for p in completed_shard_keys.values())
        with live.lock:
            live.engine_used = engine_used
            live.active_highway = engine_used
            live.total_tables = len(tables)
            live.total_shards = max(1, total_shards)
            live.total_estimated_rows = int(plan.get("total_estimated_rows") or 0)
            live.mem_budget_mb = int(plan.get("perf_config", {}).get("memory_budget_mb") or 1024)
            live.done_shards = len(completed_shard_keys)
            live.rows_done = resume_rows_sum
            live.bytes_done = resume_bytes_sum
            live.table_states = [
                {
                    "table_key": t["table_key"],
                    "tgt_key": f"{t['tgt_schema']}.{t['tgt_table']}",
                    "status": "pending",
                    "rows_done": sum(int(s.get("rows_done") or 0) for s in t["shards"] if s.get("status") == "done"),
                    "highway": t["highway"]["highway"],
                    "shard_strategy": t["shard_strategy_label"],
                    "index_backup_id": "",
                    "sql_proofs": [],
                    "errors": [],
                }
                for t in tables
            ]
            live.shards = [
                {
                    "shard_id": sh["shard_id"],
                    "table_key": t["table_key"],
                    "shard_idx": sh["shard_idx"],
                    "label": sh.get("label", ""),
                    "partition_name": str(sh.get("partition_name") or ""),
                    "partition_names": list(sh.get("partition_names") or []),
                    "table_sample_sql": str(sh.get("table_sample_sql") or ""),
                    "status": sh["status"],
                    "rows_done": sh["rows_done"],
                }
                for t in tables
                for sh in t["shards"]
            ]
        live.init_table_slots(live.table_states, resume_rows_sum, resume_bytes_sum)

    def start_job(
        self,
        req: Dict[str, Any],
        *,
        is_resume: bool = False,
        resume_from_job_id: str = "",
        resume_mode: str = "unfinished",
    ) -> Dict[str, Any]:
        job_mode = str(req.get("job_mode") or "db2db").strip().lower()
        src_conn_id = str(req.get("src_conn_id") or "").strip()
        tgt_conn_id = str(req.get("tgt_conn_id") or "").strip()
        archive_path = str(req.get("archive_path") or "").strip()
        archive_comp = str(req.get("archive_compression") or "gzip").strip().lower()
        write_mode = str(req.get("write_mode") or "append").strip().lower()
        perf_preset = str(req.get("perf_preset") or "balanced").strip().lower()
        variables = dict(req.get("variables") or {})
        raw_tables = list(req.get("tables") or [])

        if job_mode == "export" and not archive_path:
            raise ValueError("导出本地归档模式必须指定归档目录路径")
        if job_mode != "restore" and not raw_tables:
            raise ValueError("请至少选择 1 张需要迁移或归档的表")

        src_prof = self.ctx.connection_hub.require_profile(src_conn_id) if job_mode != "restore" and src_conn_id else None
        tgt_prof = self.ctx.connection_hub.require_profile(tgt_conn_id) if job_mode != "export" and tgt_conn_id else None

        # 内核级写入安全护栏检查（纯 SQLite <5ms，未解锁目标库立即同步返回 403 并写不可篡改拦截日志）
        tgt_guard = None
        if job_mode != "export":
            target_objs = [
                f"{t.get('tgt_schema') or getattr(tgt_prof, 'default_schema', '') or 'main'}.{t.get('tgt_table') or t.get('src_table') or ''}"
                for t in raw_tables
            ] or [archive_path]
            tgt_guard = assert_write_allowed(
                self.ctx,
                tgt_conn_id,
                action=f"{job_mode}:{write_mode}",
                target_objects=target_objs,
                source_label=getattr(src_prof, "name", "") if src_prof else archive_path,
            )

        if src_conn_id:
            self.ctx.store.save_meta("data_migrator_last_src_conn_id", src_conn_id)
        if tgt_conn_id:
            self.ctx.store.save_meta("data_migrator_last_tgt_conn_id", tgt_conn_id)

        completed_shard_keys = self._load_completed_shards(
            is_resume=is_resume,
            resume_from_job_id=resume_from_job_id,
            resume_mode=resume_mode,
        )

        job_id = f"JOB-{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"
        src_label = getattr(src_prof, "name", "") if src_prof else archive_path
        tgt_label = getattr(tgt_prof, "name", "") if tgt_prof else archive_path
        title = str(req.get("title") or "").strip() or f"{src_label} → {tgt_label}"
        now_s = _now_str()
        env_tier = str(tgt_guard.get("env_tier", "")) if tgt_guard else "LOCAL"
        perf_preview = resolve_perf_config(perf_preset, req.get("advanced") or {})

        with self.ctx.store.module_db(scope="private") as conn:
            conn.execute(
                """
                INSERT INTO plg_data_migrator_jobs (
                    job_id, fingerprint, plan_id, title, job_mode,
                    src_conn_id, src_label, tgt_conn_id, tgt_label,
                    write_mode, perf_preset, engine_used, status, is_resume,
                    total_tables, done_tables, total_shards, done_shards, failed_shards,
                    total_rows, total_bytes, avg_mb_per_sec, elapsed_ms,
                    config_json, summary_json, reconcile_json, error_msg, started_at, finished_at
                ) VALUES (?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'preparing', 'running', ?, ?, 0, 1, ?, 0, 0, 0, 0.0, 0, ?, '{}', '{}', '', ?, '')
                """,
                (
                    job_id,
                    str(req.get("plan_id") or ""),
                    title,
                    job_mode,
                    src_conn_id,
                    src_label,
                    tgt_conn_id,
                    tgt_label,
                    write_mode,
                    perf_preset,
                    1 if is_resume else 0,
                    max(1, len(raw_tables)),
                    len(completed_shard_keys),
                    json.dumps(req, ensure_ascii=False),
                    now_s,
                ),
            )

        live = _LiveJobState(
            job_id,
            max(1, len(raw_tables)),
            1,
            "准备通道中...",
            job_mode=job_mode,
            src_label=src_label,
            tgt_label=tgt_label,
            is_resume=bool(is_resume),
            mem_budget_mb=int(perf_preview.get("memory_budget_mb") or 1024),
            phase="preparing",
            phase_detail="正在分析表结构、规划分片并唤醒高速引擎...",
        )
        live.table_states = [
            {
                "table_key": f"{t.get('src_schema') or 'main'}.{t.get('src_table') or ''}",
                "tgt_key": f"{t.get('tgt_schema') or ''}.{t.get('tgt_table') or t.get('src_table') or ''}",
                "status": "pending",
                "rows_done": 0,
                "highway": "准备中...",
                "shard_strategy": "",
                "index_backup_id": "",
                "sql_proofs": [],
                "errors": [],
            }
            for t in raw_tables
        ]
        with _LIVE_JOBS_LOCK:
            _LIVE_JOBS[job_id] = live
            # 清理已完成的历史内存态防止长时间运行积累内存
            if len(_LIVE_JOBS) > 64:
                finished_ids = [jid for jid, st in _LIVE_JOBS.items() if st.status != "running" and jid != job_id]
                for jid in finished_ids[: max(0, len(_LIVE_JOBS) - 48)]:
                    _LIVE_JOBS.pop(jid, None)

        # 同步模式（单元测试用）：同步执行体检与任务
        if req.get("run_sync"):
            plan = self.preflight(req)
            self._populate_job_plan_state(
                job_id=job_id,
                plan=plan,
                req=req,
                live=live,
                completed_shard_keys=completed_shard_keys,
            )
            self._execute_job_worker(
                job_id,
                plan,
                req,
                live,
                bool(is_resume),
                env_tier,
                archive_path,
                archive_comp,
                variables,
            )
            return {"ok": True, "job": self.get_job_detail(job_id)}

        # 异步零阻塞模式（桌面前端用）：立即 <25ms 返回，体检/分片/建表/搬运全部在后台线程实时推进！
        def _async_bootstrap_and_run() -> None:
            try:
                live.set_phase("preparing", "正在体检表结构、计算零重叠分片并建立通道...")
                plan = self.preflight(req)
                self._populate_job_plan_state(
                    job_id=job_id,
                    plan=plan,
                    req=req,
                    live=live,
                    completed_shard_keys=completed_shard_keys,
                )
            except Exception as exc:
                plan_id = str(req.get("plan_id") or "")
                if plan_id:
                    LOCAL_SCHEDULER.release_plan_run(plan_id)
                snap = live.snapshot()
                # 先落盘 SQLite 终态与审计回执，再切换 live.status 防止 SSE 读到未提交的旧态或空回执！
                with self.ctx.store.module_db(scope="private") as conn:
                    conn.execute(
                        "UPDATE plg_data_migrator_jobs SET status = 'failed', error_msg = ?, elapsed_ms = ?, finished_at = ? WHERE job_id = ?",
                        (str(exc), snap["elapsed_ms"], _now_str(), job_id),
                    )
                record_receipt(
                    self.ctx.store,
                    action_type="migration" if job_mode == "db2db" else f"archive_{job_mode}",
                    status="failed",
                    job_id=job_id,
                    env_tier=env_tier,
                    engine_used="preparing",
                    source_label=src_label,
                    target_label=tgt_label,
                    elapsed_ms=snap["elapsed_ms"],
                    summary={"errors": [str(exc)], "total_rows": 0},
                )
                with live.lock:
                    live.status = "failed"
                    live.phase = "failed"
                    live.error_msg = str(exc)
                return

            self._execute_job_worker(
                job_id,
                plan,
                req,
                live,
                bool(is_resume),
                env_tier,
                archive_path,
                archive_comp,
                variables,
            )

        th = threading.Thread(target=_async_bootstrap_and_run, daemon=True)
        th.start()
        return {"ok": True, "job_id": job_id, "job": live.snapshot()}

    def _persist_shard_state(self, sh: Dict[str, Any]) -> None:
        with self.ctx.store.module_db(scope="private") as conn:
            conn.execute(
                """
                UPDATE plg_data_migrator_shards
                SET status = ?, rows_done = ?, bytes_done = ?, elapsed_ms = ?, error_msg = ?, updated_at = ?
                WHERE shard_id = ?
                """,
                (
                    str(sh.get("status") or "pending"),
                    int(sh.get("rows_done") or 0),
                    int(sh.get("bytes_done") or 0),
                    int(sh.get("elapsed_ms") or 0),
                    str(sh.get("error_msg") or ""),
                    _now_str(),
                    str(sh.get("shard_id") or ""),
                ),
            )

    def _execute_job_worker(
        self,
        job_id: str,
        plan: Dict[str, Any],
        req: Dict[str, Any],
        live: _LiveJobState,
        is_resume: bool,
        env_tier: str,
        archive_path: str,
        archive_comp: str,
        variables: Dict[str, Any],
    ) -> None:
        job_mode = plan["job_mode"]
        src_conn_id = str(req.get("src_conn_id") or "").strip()
        tgt_conn_id = str(req.get("tgt_conn_id") or "").strip()
        perf_cfg = plan["perf_config"]
        mask_salt = get_setting(self.ctx.store, SETTING_MASK_SALT, "dataog-migrator")
        tables = plan["tables"]
        plan_id = str(req.get("plan_id") or "")

        src_adapter = get_protocol_adapter(plan["src_db_type"])
        tgt_adapter = get_protocol_adapter(plan["tgt_db_type"])
        archive_manifest_slots: Dict[int, Dict[str, Any]] = {}
        overall_errors: List[str] = []
        fallback_reasons: List[str] = []
        shard_db_lock = threading.Lock()
        job_meta_lock = threading.Lock()

        # 计算安全有效的多表并行度：单表、目标为 SQLite 或存在多张源表汇入同一目标表冲突时收敛为 1
        raw_table_conc = max(1, min(8, int(perf_cfg.get("table_concurrency") or 1)))
        tgt_keys_seen: set[tuple[str, str]] = set()
        has_tgt_collision = False
        if job_mode != "export":
            for tp in tables:
                tk = (
                    str(tp.get("tgt_schema") or "").strip().lower(),
                    str(tp.get("tgt_table") or "").strip().lower(),
                )
                if tk in tgt_keys_seen:
                    has_tgt_collision = True
                    break
                tgt_keys_seen.add(tk)
        if len(tables) <= 1 or has_tgt_collision or (job_mode != "export" and plan.get("tgt_db_type") == "SQLITE"):
            eff_table_conc = 1
        else:
            eff_table_conc = min(raw_table_conc, len(tables))

        if eff_table_conc > 1:
            table_perf_cfg = dict(perf_cfg)
            table_perf_cfg["reader_concurrency"] = max(1, int(perf_cfg.get("reader_concurrency") or 4) // eff_table_conc)
            table_perf_cfg["writer_concurrency"] = max(1, int(perf_cfg.get("writer_concurrency") or 8) // eff_table_conc)
            table_perf_cfg["memory_budget_mb"] = max(128, int(perf_cfg.get("memory_budget_mb") or 1024) // eff_table_conc)
        else:
            table_perf_cfg = dict(perf_cfg)

        def _on_shard_update(sh_upd: Dict[str, Any]) -> None:
            with shard_db_lock:
                self._persist_shard_state(sh_upd)
            with live.lock:
                for item in live.shards:
                    if item["shard_id"] == sh_upd.get("shard_id"):
                        item["status"] = sh_upd.get("status", item["status"])
                        if sh_upd.get("rows_done") is not None:
                            item["rows_done"] = int(sh_upd["rows_done"])
                        break
                live.done_shards = sum(1 for s in live.shards if s["status"] == "done")
                live.failed_shards = sum(1 for s in live.shards if s["status"] == "failed")

        sidecar_bin = resolve_active_sidecar_binary(self.ctx.store)

        def _run_table_via_rust_sidecar(
            *,
            t_idx: int,
            tplan: Dict[str, Any],
            select_exprs: List[str],
            target_cols: List[str],
            rendered_del_where: str,
        ) -> Dict[str, Any]:
            assert sidecar_bin is not None
            src_ep = (
                build_endpoint_credentials(self.ctx.connection_hub.require_profile(src_conn_id))
                if job_mode != "restore" and src_conn_id
                else None
            )
            tgt_ep = (
                build_endpoint_credentials(self.ctx.connection_hub.require_profile(tgt_conn_id))
                if job_mode != "export" and tgt_conn_id
                else None
            )

            envelope: Dict[str, Any] = {
                "protocol_version": 1,
                "job_id": job_id,
                "job_mode": job_mode,
                "table_key": tplan["table_key"],
                "table_slug": _safe_slug(tplan["table_key"]),
                "source": src_ep,
                "target": tgt_ep,
                "src_schema": tplan["src_schema"],
                "src_table": tplan["src_table"],
                "tgt_schema": tplan["tgt_schema"],
                "tgt_table": tplan["tgt_table"],
                "select_exprs": select_exprs,
                "target_cols": target_cols,
                "column_mappings": tplan["column_mappings"],
                "mask_salt": mask_salt,
                "write_mode": tplan["write_mode"],
                "create_ddl": tplan["create_ddl"],
                "delete_where_sql": rendered_del_where,
                "key_columns": tplan["key_columns"],
                "auto_create_target": bool(tplan.get("auto_create_target", True)),
                "is_resume": bool(is_resume),
                "shards": tplan["shards"],
                "perf": {
                    "reader_concurrency": int(table_perf_cfg.get("reader_concurrency") or 4),
                    "writer_concurrency": int(table_perf_cfg.get("writer_concurrency") or 8),
                    "batch_size": int(table_perf_cfg.get("batch_size") or 20000),
                    "memory_budget_mb": int(table_perf_cfg.get("memory_budget_mb") or 1024),
                    "chunk_bytes_mb": int(table_perf_cfg.get("chunk_bytes_mb") or 8),
                    "commit_bytes_mb": int(table_perf_cfg.get("commit_bytes_mb") or 64),
                    "lag_limit_ms": int(table_perf_cfg.get("lag_limit_ms") or 0),
                    "shard_sleep_ms": int(table_perf_cfg.get("shard_sleep_ms") or 0),
                },
                "archive_path": archive_path,
                "archive_compression": archive_comp,
            }

            def _handle_evt(evt: Dict[str, Any]) -> None:
                kind = str(evt.get("event") or "")
                if kind == "phase":
                    live.set_phase(str(evt.get("phase") or ""), str(evt.get("detail") or ""))
                elif kind == "progress":
                    live.apply_sidecar_progress(evt, t_idx=t_idx)
                elif kind == "shard_update":
                    _on_shard_update(evt)

            def _cancel_poll() -> str:
                if live.cancel_token.abort_requested:
                    return "abort"
                if live.cancel_token.pause_requested:
                    return "graceful"
                return ""

            try:
                done = run_sidecar_ipc_job(
                    sidecar_bin,
                    envelope,
                    on_event=_handle_evt,
                    cancel_check=_cancel_poll,
                )
            except Exception as sc_exc:
                with live.lock:
                    slot = live._ensure_slot_locked(t_idx)
                    cur_rows = int(slot.get("rows_done") or 0)
                    cur_read_rows = int(slot.get("rows_read") or 0)
                    cur_read_bytes = int(slot.get("bytes_read") or 0)
                if cur_rows <= 0:
                    return {
                        "rows_done": 0,
                        "bytes_done": 0,
                        "rows_read": cur_read_rows,
                        "bytes_read": cur_read_bytes,
                        "done_shards": 0,
                        "failed_shards": 1,
                        "sql_proofs": [],
                        "errors": [str(sc_exc)],
                        "archive_shards": [],
                    }
                raise
            final_rows = int(done.get("rows_done") or 0)
            final_bytes = int(done.get("bytes_done") or 0)
            with live.lock:
                slot = live._ensure_slot_locked(t_idx)
                slot_read_rows = int(slot.get("rows_read") or 0)
                slot_read_bytes = int(slot.get("bytes_read") or 0)
            final_read_rows = max(int(done.get("rows_read") or 0), final_rows, slot_read_rows)
            final_read_bytes = max(int(done.get("bytes_read") or 0), final_bytes, slot_read_bytes)
            live.finalize_table_slot(t_idx, final_rows, final_bytes)
            return {
                "rows_done": final_rows,
                "bytes_done": final_bytes,
                "rows_read": final_read_rows,
                "bytes_read": final_read_bytes,
                "done_shards": int(done.get("done_shards") or 0),
                "failed_shards": int(done.get("failed_shards") or 0),
                "sql_proofs": list(done.get("sql_proofs") or []),
                "errors": list(done.get("errors") or []),
                "archive_shards": list(done.get("archive_shards") or []),
            }

        def _should_fallback_to_builtin(sc_res: Dict[str, Any]) -> bool:
            if live.cancel_token.abort_requested or live.cancel_token.pause_requested:
                return False
            if int(sc_res.get("rows_done") or 0) != 0 or int(sc_res.get("done_shards") or 0) != 0:
                return False
            # 只要源端已成功拉出任何数据行或字节，说明认证/TLS 握手早已通过，严禁误判为“握手不兼容”
            if int(sc_res.get("rows_read") or 0) != 0 or int(sc_res.get("bytes_read") or 0) != 0:
                return False
            errs = sc_res.get("errors") or []
            if not errs:
                return False
            return _is_sidecar_prestream_fallback_error(" ; ".join(str(e) for e in errs))

        def _sanitize_fallback_reason(errs: Optional[Sequence[Any]]) -> str:
            raw = " ; ".join(str(e or "").strip() for e in (errs or []) if str(e or "").strip())
            clean = re.sub(r"\s+", " ", raw).strip()
            return clean[:220]

        def _reset_table_for_builtin_fallback(
            t_idx: int,
            tplan: Dict[str, Any],
            fallback_highway: str,
            fallback_errors: Optional[Sequence[Any]] = None,
        ) -> None:
            reason_txt = _sanitize_fallback_reason(fallback_errors)
            if reason_txt:
                with job_meta_lock:
                    fallback_reasons.append(f"{tplan['table_key']}: {reason_txt}")
                try:
                    self.ctx.store.add_log(
                        "WARN",
                        "数据迁移",
                        f"作业 [{job_id}] {tplan['table_key']} Rust 引擎握手降级至 {fallback_highway}，原始原因: {reason_txt}",
                    )
                except Exception:
                    pass
            for sh in tplan["shards"]:
                if sh.get("status") != "done":
                    sh["status"] = "pending"
                    sh["rows_done"] = 0
                    sh["bytes_done"] = 0
                    sh["error_msg"] = ""
                    _on_shard_update(
                        {
                            **sh,
                            "status": "pending",
                            "rows_done": 0,
                            "bytes_done": 0,
                            "elapsed_ms": 0,
                            "error_msg": "",
                        }
                    )
            live.reset_table_slot(t_idx)
            with live.lock:
                live.engine_used = fallback_highway
                live.active_highway = fallback_highway
                if 0 <= t_idx < len(live.table_states):
                    live.table_states[t_idx]["highway"] = fallback_highway
                    live.table_states[t_idx]["errors"] = []
                    if reason_txt:
                        live.table_states[t_idx]["fallback_reason"] = reason_txt
                if eff_table_conc <= 1:
                    live._last_sidecar_ts = 0.0
            reason_suffix = f"（{reason_txt[:90]}）" if reason_txt else ""
            live.set_phase(
                "streaming",
                f"Rust 引擎连接/认证握手不兼容{reason_suffix}，已无缝回退至 {fallback_highway} · {tplan['table_key']}",
            )
            with shard_db_lock:
                with self.ctx.store.module_db(scope="private") as pconn:
                    pconn.execute(
                        "UPDATE plg_data_migrator_jobs SET engine_used = ? WHERE job_id = ?",
                        (fallback_highway, job_id),
                    )

        def _run_one_table(t_idx: int, tplan: Dict[str, Any]) -> None:
            if live.cancel_token.pause_requested or live.cancel_token.abort_requested:
                return

            with live.lock:
                live.active_highway = tplan["highway"]["highway"]
                live.table_states[t_idx]["status"] = "running"
            live.refresh_current_table_label()

            select_exprs, target_cols = build_select_expressions(
                tplan["column_mappings"],
                tplan["derived_columns"],
                plan["src_db_type"],
                lambda expr: render_sql_variables(expr, variables),
            )
            row_transformer = compile_row_transformer(
                tplan["column_mappings"],
                salt=mask_salt,
                always_clean_nul=any(
                    str(c.get("mask_rule") or "none") != "none" for c in tplan["column_mappings"]
                ),
            )
            rendered_del_where = render_sql_variables(tplan.get("delete_where_sql") or "", variables)
            use_rust = bool(sidecar_bin) and tplan["highway"].get("engine") == "rust_sidecar"
            did_fallback = False

            # --- 模式 A：导出本地 .dogarc 归档 ---
            if job_mode == "export":
                exported_shards: List[Dict[str, Any]] = []
                t_rows = 0
                t_bytes = 0
                t_errors: List[str] = []
                t_sql_proofs: List[str] = []
                slug = _safe_slug(tplan["table_key"])
                eff_comp_used = resolve_builtin_compression(archive_comp)

                if use_rust:
                    live.set_phase("streaming", f"Rust 并发归档 {tplan['table_key']}...")
                    rres = _run_table_via_rust_sidecar(
                        t_idx=t_idx,
                        tplan=tplan,
                        select_exprs=select_exprs,
                        target_cols=target_cols,
                        rendered_del_where=rendered_del_where,
                    )
                    if _should_fallback_to_builtin(rres):
                        _reset_table_for_builtin_fallback(
                            t_idx,
                            tplan,
                            f"内置 {eff_comp_used.upper()} 流式归档 (Rust 握手降级)",
                            rres.get("errors"),
                        )
                        use_rust = False
                        did_fallback = True
                    else:
                        exported_shards = rres["archive_shards"]
                        t_rows = rres["rows_done"]
                        t_bytes = rres["bytes_done"]
                        t_errors = rres["errors"]
                        t_sql_proofs = rres["sql_proofs"]
                        if exported_shards and exported_shards[0].get("compression"):
                            eff_comp_used = str(exported_shards[0]["compression"])
                        if t_errors:
                            with job_meta_lock:
                                overall_errors.extend(t_errors)
                if not use_rust:
                    if not did_fallback:
                        live.set_phase("streaming", f"内置流式归档 {tplan['table_key']}...")
                    for sh in tplan["shards"]:
                        if live.cancel_token.pause_requested or live.cancel_token.abort_requested:
                            break
                        if sh.get("status") == "done":
                            continue
                        t0 = time.perf_counter()
                        _on_shard_update({**sh, "status": "running", "rows_done": 0, "bytes_done": 0})
                        p_names = [str(p).strip() for p in (sh.get("partition_names") or []) if str(p).strip()]
                        if p_names:
                            sel_sqls = [
                                src_adapter.build_select_sql(
                                    tplan["src_schema"],
                                    tplan["src_table"],
                                    select_exprs,
                                    str(sh.get("predicate_sql") or ""),
                                    partition_name=pn,
                                    table_sample_sql=str(sh.get("table_sample_sql") or ""),
                                )
                                for pn in p_names
                            ]
                        else:
                            sel_sqls = [
                                src_adapter.build_select_sql(
                                    tplan["src_schema"],
                                    tplan["src_table"],
                                    select_exprs,
                                    str(sh.get("predicate_sql") or ""),
                                    partition_name=str(sh.get("partition_name") or ""),
                                    table_sample_sql=str(sh.get("table_sample_sql") or ""),
                                )
                            ]
                        t_sql_proofs.extend(sel_sqls)
                        try:
                            def _iter_transformed_batches(_sel_sqls: List[str] = sel_sqls):
                                with open_readonly_conn(self.ctx, src_conn_id, timeout_sec=300) as rconn:
                                    hkey = live.cancel_token.register_handle(rconn, src_adapter.dialect_name)
                                    try:
                                        for cur_sql in _sel_sqls:
                                            for batch in src_adapter.iter_read_batches(
                                                rconn, cur_sql, int(table_perf_cfg["batch_size"]), live.cancel_token
                                            ):
                                                out_b = [row_transformer(r) for r in batch] if row_transformer else batch
                                                live.add_progress(len(out_b), len(out_b) * 48, len(out_b) * 48, t_idx=t_idx)
                                                yield out_b
                                    finally:
                                        live.cancel_token.unregister_handle(hkey)

                            sh_meta = write_csv_shard_atomic(
                                archive_path,
                                slug,
                                int(sh["shard_idx"]),
                                target_cols,
                                _iter_transformed_batches(),
                                compression=archive_comp,
                            )
                            exported_shards.append(sh_meta)
                            t_rows += int(sh_meta["rows"])
                            t_bytes += int(sh_meta["bytes"])
                            _on_shard_update(
                                {
                                    **sh,
                                    "status": "done",
                                    "rows_done": sh_meta["rows"],
                                    "bytes_done": sh_meta["bytes"],
                                    "elapsed_ms": int((time.perf_counter() - t0) * 1000),
                                }
                            )
                        except Exception as exc:
                            t_errors.append(str(exc))
                            with job_meta_lock:
                                overall_errors.append(f"{tplan['table_key']}: {exc}")
                            _on_shard_update(
                                {
                                    **sh,
                                    "status": "pending" if live.cancel_token.abort_requested else "failed",
                                    "error_msg": "" if live.cancel_token.abort_requested else str(exc),
                                }
                            )

                with job_meta_lock:
                    archive_manifest_slots[t_idx] = {
                        "schema_name": tplan["src_schema"],
                        "table_name": tplan["src_table"],
                        "primary_keys": tplan["key_columns"],
                        "columns": [
                            {
                                "column_name": c["target_column"],
                                "data_type": c["source_type"],
                                "is_not_null": c.get("is_not_null", False),
                                "is_primary_key": c.get("is_primary_key", False),
                                "mask_rule": c.get("mask_rule", "none"),
                            }
                            for c in tplan["column_mappings"]
                            if c.get("keep", True)
                        ],
                        "shards": exported_shards,
                        "total_rows": t_rows,
                        "total_bytes": t_bytes,
                        "compression": eff_comp_used,
                    }
                live.finalize_table_slot(t_idx, t_rows, t_bytes)
                with live.lock:
                    live.table_states[t_idx]["sql_proofs"] = t_sql_proofs
                    live.table_states[t_idx]["status"] = "failed" if t_errors else "done"
                    live.table_states[t_idx]["errors"] = t_errors
                    if not t_errors:
                        live.done_tables += 1
                live.refresh_current_table_label()
                return

            # --- 目标表索引合并备份与临时卸载（仅当开启卸索引加速） ---
            idx_backup_id = ""
            if perf_cfg.get("drop_indexes") and tplan["write_mode"] != "recreate":
                live.set_phase("indexing", f"正在备份并临时卸载 {tplan['tgt_table']} 二级索引...")
                try:
                    bk = backup_and_drop_secondary_indexes(
                        self.ctx,
                        connection_id=tgt_conn_id,
                        schema_name=tplan["tgt_schema"],
                        table_name=tplan["tgt_table"],
                        job_id=job_id,
                    )
                    idx_backup_id = str(bk.get("backup_id") or "")
                    with live.lock:
                        live.table_states[t_idx]["index_backup_id"] = idx_backup_id
                except Exception:
                    pass

            # --- 模式 B：.dogarc 本地归档还原至目标库 ---
            if job_mode == "restore":
                t_rows = 0
                t_bytes = 0
                t_errors = []
                sql_proofs: List[str] = []

                if use_rust:
                    live.set_phase("streaming", f"Rust 归档并发还原 {tplan['tgt_table']}...")
                    rres = _run_table_via_rust_sidecar(
                        t_idx=t_idx,
                        tplan=tplan,
                        select_exprs=select_exprs,
                        target_cols=target_cols,
                        rendered_del_where=rendered_del_where,
                    )
                    if _should_fallback_to_builtin(rres):
                        _reset_table_for_builtin_fallback(
                            t_idx,
                            tplan,
                            f"内置批量还原 ({plan['tgt_db_type']} · Rust 握手降级)",
                            rres.get("errors"),
                        )
                        use_rust = False
                        did_fallback = True
                    else:
                        t_rows = rres["rows_done"]
                        t_bytes = rres["bytes_done"]
                        t_errors = rres["errors"]
                        sql_proofs = rres["sql_proofs"]
                        if t_errors:
                            with job_meta_lock:
                                overall_errors.extend(t_errors)
                if not use_rust:
                    if not did_fallback:
                        live.set_phase("streaming", f"内置归档批量还原 {tplan['tgt_table']}...")
                    tgt_prof = self.ctx.connection_hub.require_profile(tgt_conn_id)
                    with open_writable_conn(self.ctx, tgt_conn_id, timeout_sec=120) as tconn:
                        sql_proofs.extend(
                            tgt_adapter.prepare_target_table(
                                tconn,
                                schema_name=tplan["tgt_schema"],
                                table_name=tplan["tgt_table"],
                                create_ddl=tplan["create_ddl"],
                                write_mode=tplan["write_mode"],
                                delete_where_sql=rendered_del_where,
                                auto_create=bool(tplan.get("auto_create_target", True)),
                                is_resume=is_resume,
                            )
                        )
                    for sh in tplan["shards"]:
                        if live.cancel_token.pause_requested or live.cancel_token.abort_requested:
                            break
                        if sh.get("status") == "done":
                            continue
                        t0 = time.perf_counter()
                        _on_shard_update({**sh, "status": "running", "rows_done": 0, "bytes_done": 0})
                        sh_rows = 0
                        try:
                            with open_writable_conn(self.ctx, tgt_conn_id, timeout_sec=300) as wconn:
                                hkey = live.cancel_token.register_handle(wconn, tgt_adapter.dialect_name)
                                try:
                                    for headers, batch in iter_archive_shard_batches(
                                        archive_path,
                                        sh.get("archive_shard") or {},
                                        batch_size=int(table_perf_cfg["batch_size"]),
                                    ):
                                        if live.cancel_token.abort_requested:
                                            raise RuntimeError("任务已强行中止")
                                        # 按用户勾选与重命名后的 column_mappings 精确投影列
                                        kept_maps = [c for c in (tplan.get("column_mappings") or []) if c.get("keep", True)]
                                        if kept_maps:
                                            hdr_idx = {h: idx for idx, h in enumerate(headers)}
                                            hdr_idx_ci = {h.lower(): idx for idx, h in enumerate(headers)}
                                            proj_indices = [
                                                hdr_idx.get(str(c.get("source_column") or ""), hdr_idx_ci.get(str(c.get("source_column") or "").lower()))
                                                for c in kept_maps
                                            ]
                                            eff_cols = [str(c.get("target_column") or c.get("source_column") or "") for c in kept_maps]
                                            proj_b = [
                                                [r[pi] if (pi is not None and pi < len(r)) else None for pi in proj_indices]
                                                for r in batch
                                            ]
                                        else:
                                            eff_cols = list(headers)
                                            proj_b = batch
                                        out_b = [row_transformer(r) for r in proj_b] if row_transformer else proj_b
                                        written = tgt_adapter.write_batch(
                                            wconn,
                                            tplan["tgt_schema"],
                                            tplan["tgt_table"],
                                            eff_cols,
                                            out_b,
                                            profile=tgt_prof,
                                        )
                                        sh_rows += written
                                        b_est = written * 48
                                        t_bytes += b_est
                                        live.add_progress(written, b_est, b_est, t_idx=t_idx)
                                finally:
                                    live.cancel_token.unregister_handle(hkey)
                            t_rows += sh_rows
                            _on_shard_update(
                                {
                                    **sh,
                                    "status": "done",
                                    "rows_done": sh_rows,
                                    "bytes_done": sh_rows * 48,
                                    "elapsed_ms": int((time.perf_counter() - t0) * 1000),
                                }
                            )
                        except Exception as exc:
                            t_errors.append(str(exc))
                            with job_meta_lock:
                                overall_errors.append(f"{tplan['table_key']}: {exc}")
                            _on_shard_update(
                                {
                                    **sh,
                                    "status": "pending" if live.cancel_token.abort_requested else "failed",
                                    "error_msg": "" if live.cancel_token.abort_requested else str(exc),
                                }
                            )
                if idx_backup_id and not t_errors and not live.cancel_token.pause_requested and not live.cancel_token.abort_requested:
                    live.set_phase("indexing", f"正在恢复 {tplan['tgt_table']} 二级索引...")
                    restore_index_backup(self.ctx, idx_backup_id)
                live.finalize_table_slot(t_idx, t_rows, t_bytes)
                with live.lock:
                    live.table_states[t_idx]["sql_proofs"] = sql_proofs
                    live.table_states[t_idx]["errors"] = t_errors
                    live.table_states[t_idx]["status"] = "failed" if t_errors else "done"
                    if not t_errors:
                        live.done_tables += 1
                live.refresh_current_table_label()
                return

            # --- 模式 C：库到库高速迁移（优先 Rust Sidecar 极速通道，否则走增强内置协议通道） ---
            res: Dict[str, Any] = {}
            if use_rust:
                live.set_phase("streaming", f"Rust 极速管道搬运 {tplan['table_key']}...")
                res = _run_table_via_rust_sidecar(
                    t_idx=t_idx,
                    tplan=tplan,
                    select_exprs=select_exprs,
                    target_cols=target_cols,
                    rendered_del_where=rendered_del_where,
                )
                if _should_fallback_to_builtin(res):
                    fb_hw = (
                        "Tier 3 · 内置 psycopg2 COPY 流直通 (Rust 握手降级)"
                        if plan["src_db_type"] in ("DWS", "PGSQL", "KINGBASE")
                        and plan["tgt_db_type"] in ("DWS", "PGSQL", "KINGBASE")
                        and row_transformer is None
                        else f"Tier 3 · 内置高速通道 ({plan['src_db_type']}→{plan['tgt_db_type']} · Rust 握手降级)"
                    )
                    _reset_table_for_builtin_fallback(t_idx, tplan, fb_hw, res.get("errors"))
                    use_rust = False
                    did_fallback = True
            if not use_rust:
                if not did_fallback:
                    live.set_phase("streaming", f"{tplan['highway']['highway']} · {tplan['table_key']}")
                res = run_decoupled_db2db_table(
                    self.ctx,
                    src_conn_id=src_conn_id,
                    tgt_conn_id=tgt_conn_id,
                    src_adapter=src_adapter,
                    tgt_adapter=tgt_adapter,
                    src_schema=tplan["src_schema"],
                    src_table=tplan["src_table"],
                    tgt_schema=tplan["tgt_schema"],
                    tgt_table=tplan["tgt_table"],
                    select_exprs=select_exprs,
                    target_cols=target_cols,
                    create_ddl=tplan["create_ddl"],
                    write_mode=tplan["write_mode"],
                    delete_where_sql=rendered_del_where,
                    key_cols=tplan["key_columns"],
                    shards=tplan["shards"],
                    perf_cfg=table_perf_cfg,
                    row_transformer=row_transformer,
                    cancel_token=live.cancel_token,
                    is_resume=is_resume,
                    auto_create=bool(tplan.get("auto_create_target", True)),
                    on_shard_update=_on_shard_update,
                    on_progress=lambda r, b, m, _ti=t_idx: live.add_progress(r, b, m, t_idx=_ti),
                    on_read_progress=lambda r, b, m, _ti=t_idx: live.add_read_progress(r, b, m, t_idx=_ti),
                )

            if idx_backup_id and not res["errors"] and not live.cancel_token.pause_requested and not live.cancel_token.abort_requested:
                live.set_phase("indexing", f"正在恢复 {tplan['tgt_table']} 二级索引...")
                restore_index_backup(self.ctx, idx_backup_id)

            if res["errors"]:
                with job_meta_lock:
                    overall_errors.extend(res["errors"])

            committed_rows = int(res.get("rows_done") or 0)
            committed_bytes = int(res.get("bytes_done") or 0)
            # 按真实已提交行数/字节数校正单表槽位与任务总账，杜绝流式回滚后虚报写入行数写入 SQLite 与审计回执
            live.finalize_table_slot(t_idx, committed_rows, committed_bytes)
            with live.lock:
                live.table_states[t_idx]["sql_proofs"] = res["sql_proofs"]
                live.table_states[t_idx]["errors"] = res["errors"]
                if live.cancel_token.abort_requested:
                    live.table_states[t_idx]["status"] = "aborted"
                elif live.cancel_token.pause_requested:
                    live.table_states[t_idx]["status"] = "paused"
                elif res["errors"]:
                    live.table_states[t_idx]["status"] = "failed"
                else:
                    live.table_states[t_idx]["status"] = "done"
                    live.done_tables += 1
            live.refresh_current_table_label()

        final_status = "done"
        final_err_msg = ""
        try:
            if eff_table_conc <= 1:
                for t_idx, tplan in enumerate(tables):
                    if live.cancel_token.pause_requested or live.cancel_token.abort_requested:
                        break
                    _run_one_table(t_idx, tplan)
            else:
                with concurrent.futures.ThreadPoolExecutor(
                    max_workers=eff_table_conc,
                    thread_name_prefix=f"dm-tbl-{job_id[:6]}",
                ) as tbl_pool:
                    futs = [tbl_pool.submit(_run_one_table, t_idx, tplan) for t_idx, tplan in enumerate(tables)]
                    for fut in concurrent.futures.as_completed(futs):
                        try:
                            fut.result()
                        except Exception as t_exc:
                            with job_meta_lock:
                                overall_errors.append(str(t_exc))

            archive_tables_manifest = [
                archive_manifest_slots[i] for i in sorted(archive_manifest_slots.keys())
            ]

            # 归档模式最终原子写入 manifest.json
            if job_mode == "export" and archive_tables_manifest and not live.cancel_token.abort_requested:
                live.set_phase("finalizing", "正在原子写入归档 manifest.json...")
                write_archive_manifest(
                    archive_path,
                    source_db_type=plan["src_db_type"],
                    source_name=plan["source_summary"].get("name", ""),
                    tables_meta=archive_tables_manifest,
                )

            if live.cancel_token.abort_requested:
                final_status = "aborted"
            elif live.cancel_token.pause_requested:
                final_status = "paused"
            elif overall_errors:
                with live.lock:
                    has_done = live.done_shards > 0
                final_status = "partial" if has_done else "failed"
                final_err_msg = "; ".join(overall_errors[:3])
            else:
                final_status = "done"

        except Exception as exc:
            overall_errors.append(str(exc))
            final_status = "aborted" if live.cancel_token.abort_requested else "failed"
            final_err_msg = str(exc)
        finally:
            if plan_id:
                LOCAL_SCHEDULER.release_plan_run(plan_id)

            snap = live.snapshot()
            finished_at = _now_str()
            summary_payload = {
                "total_tables": snap["total_tables"],
                "done_tables": snap["done_tables"],
                "total_shards": snap["total_shards"],
                "done_shards": snap["done_shards"],
                "failed_shards": snap["failed_shards"],
                "total_rows": snap["rows_done"],
                "total_bytes": snap["bytes_done"],
                "avg_mb_per_sec": snap["avg_mb_per_sec"],
                "is_resume": is_resume,
                "archive_path": archive_path if job_mode in ("export", "restore") else "",
                "tables": snap["table_states"],
                "errors": overall_errors[:10],
                "fallback_reasons": fallback_reasons[:10],
            }
            # 原子化落盘顺序：必须先完成 SQLite 任务终态更新与 SHA-256 审计回执落盘，再切换 live.status，
            # 彻底杜绝 SSE 消费者在竞态窗口读到 status=running 或 receipt=None 的问题！
            with self.ctx.store.module_db(scope="private") as conn:
                conn.execute(
                    """
                    UPDATE plg_data_migrator_jobs
                    SET status = ?, done_tables = ?, done_shards = ?, failed_shards = ?,
                        total_rows = ?, total_bytes = ?, avg_mb_per_sec = ?, elapsed_ms = ?,
                        summary_json = ?, error_msg = ?, finished_at = ?
                    WHERE job_id = ?
                    """,
                    (
                        final_status,
                        snap["done_tables"],
                        snap["done_shards"],
                        snap["failed_shards"],
                        snap["rows_done"],
                        snap["bytes_done"],
                        snap["avg_mb_per_sec"],
                        snap["elapsed_ms"],
                        json.dumps(summary_payload, ensure_ascii=False),
                        final_err_msg,
                        finished_at,
                        job_id,
                    ),
                )

            action_type = (
                "archive_export"
                if job_mode == "export"
                else ("archive_restore" if job_mode == "restore" else "migration")
            )
            record_receipt(
                self.ctx.store,
                action_type=action_type,
                status=final_status,
                job_id=job_id,
                env_tier=env_tier,
                engine_used=snap["engine_used"],
                source_label=plan["source_summary"].get("name", ""),
                target_label=plan["target_summary"].get("name", ""),
                elapsed_ms=snap["elapsed_ms"],
                summary=summary_payload,
            )

            with live.lock:
                live.status = final_status
                live.phase = final_status
                live.error_msg = final_err_msg

    def stop_job(self, job_id: str, mode: str = "graceful") -> Dict[str, Any]:
        with _LIVE_JOBS_LOCK:
            live = _LIVE_JOBS.get(job_id)
        if not live:
            return {"ok": False, "message": "未找到正在运行的目标任务"}
        m = str(mode or "graceful").strip().lower()
        with live.lock:
            cur_status = live.status
        if cur_status != "running":
            return {"ok": True, "mode": m, "message": "任务已结束"}
        if m == "abort":
            live.cancel_token.request_force_abort()
            return {"ok": True, "mode": "abort", "message": "已下发秒级强停与服务端取消查询指令"}
        live.cancel_token.request_graceful_pause()
        return {"ok": True, "mode": "graceful", "message": "已请求安全暂停：在途分片完成后自动停机保留干净断点"}

    def resume_job(self, job_id: str, *, mode: str = "unfinished", run_sync: bool = False) -> Dict[str, Any]:
        """断点续跑：自动复用原任务配置并在非 fresh 模式下严格跳过清表/删表重建."""
        with self.ctx.store.module_db(scope="private") as conn:
            row = conn.execute("SELECT * FROM plg_data_migrator_jobs WHERE job_id = ?", (job_id,)).fetchone()
        if not row:
            raise ValueError(f"未找到历史任务记录: {job_id}")
        orig_cfg = json.loads(row["config_json"] or "{}")
        orig_cfg["run_sync"] = run_sync
        is_resume = str(mode or "unfinished").lower() != "fresh"
        return self.start_job(orig_cfg, is_resume=is_resume, resume_from_job_id=job_id, resume_mode=mode)

    def get_job_detail(self, job_id: str) -> Dict[str, Any]:
        live_snap = get_live_job_snapshot(job_id)
        if live_snap is not None:
            return live_snap

        with self.ctx.store.module_db(scope="private") as conn:
            row = conn.execute("SELECT * FROM plg_data_migrator_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not row:
                raise ValueError(f"未找到迁移任务: {job_id}")
            shards = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM plg_data_migrator_shards WHERE job_id = ? ORDER BY table_key, shard_idx",
                    (job_id,),
                ).fetchall()
            ]
        d = dict(row)
        summary = json.loads(d.get("summary_json") or "{}")
        reconcile = json.loads(d.get("reconcile_json") or "{}")
        receipt = get_receipt(self.ctx.store, job_id)
        total_shards = max(1, int(d.get("total_shards") or 1))
        done_shards = int(d.get("done_shards") or 0)
        return {
            "job_id": d["job_id"],
            "fingerprint": d.get("fingerprint", ""),
            "plan_id": d.get("plan_id", ""),
            "title": d.get("title", ""),
            "job_mode": d.get("job_mode", "db2db"),
            "src_conn_id": d.get("src_conn_id", ""),
            "src_label": d.get("src_label", ""),
            "tgt_conn_id": d.get("tgt_conn_id", ""),
            "tgt_label": d.get("tgt_label", ""),
            "write_mode": d.get("write_mode", "append"),
            "perf_preset": d.get("perf_preset", "balanced"),
            "engine_used": d.get("engine_used", "builtin"),
            "status": d.get("status", "done"),
            "is_resume": bool(d.get("is_resume")),
            "pct": 100 if d.get("status") == "done" else int((done_shards / total_shards) * 100),
            "total_tables": int(d.get("total_tables") or 0),
            "done_tables": int(d.get("done_tables") or 0),
            "total_shards": int(d.get("total_shards") or 0),
            "done_shards": done_shards,
            "failed_shards": int(d.get("failed_shards") or 0),
            "rows_done": int(d.get("total_rows") or 0),
            "bytes_done": int(d.get("total_bytes") or 0),
            "avg_mb_per_sec": float(d.get("avg_mb_per_sec") or 0.0),
            "elapsed_ms": int(d.get("elapsed_ms") or 0),
            "table_states": summary.get("tables") or [],
            "shards": shards,
            "reconcile": reconcile,
            "receipt": receipt,
            "error_msg": d.get("error_msg", ""),
            "started_at": d.get("started_at", ""),
            "finished_at": d.get("finished_at", ""),
        }

    # =========================================================================
    # 4. 跨库一键轧差核对
    # =========================================================================

    def reconcile(self, req: Dict[str, Any]) -> Dict[str, Any]:
        job_id = str(req.get("job_id") or "").strip()
        src_conn_id = str(req.get("src_conn_id") or "").strip()
        tgt_conn_id = str(req.get("tgt_conn_id") or "").strip()
        variables = dict(req.get("variables") or {})
        tables = list(req.get("tables") or [])

        if job_id and not tables:
            with self.ctx.store.module_db(scope="private") as conn:
                row = conn.execute("SELECT * FROM plg_data_migrator_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not row:
                raise ValueError(f"未找到任务 {job_id}")
            cfg = json.loads(row["config_json"] or "{}")
            plan = self.preflight(cfg)
            src_conn_id = str(cfg.get("src_conn_id") or "")
            tgt_conn_id = str(cfg.get("tgt_conn_id") or "")
            variables = dict(cfg.get("variables") or {})
            for t in plan["tables"]:
                col_map = {c["source_column"]: c["target_column"] for c in t["column_mappings"] if c.get("keep", True)}
                sum_pairs = [
                    {"source_column": sc, "target_column": col_map.get(sc, sc)}
                    for sc in t.get("reconcile_columns") or []
                    if sc in col_map
                ]
                tables.append(
                    {
                        "src_schema": t["src_schema"],
                        "src_table": t["src_table"],
                        "tgt_schema": t["tgt_schema"],
                        "tgt_table": t["tgt_table"],
                        "where_sql": t.get("where_sql") or "",
                        "sum_columns": sum_pairs,
                    }
                )

        if not src_conn_id or not tgt_conn_id or not tables:
            raise ValueError("轧差核对需要源连接、目标连接及至少一张表定义")

        t0 = time.perf_counter()
        results = []
        all_ok = True
        for t in tables:
            r = reconcile_table_pair(
                self.ctx,
                src_conn_id=src_conn_id,
                src_schema=str(t.get("src_schema") or ""),
                src_table=str(t.get("src_table") or ""),
                tgt_conn_id=tgt_conn_id,
                tgt_schema=str(t.get("tgt_schema") or ""),
                tgt_table=str(t.get("tgt_table") or t.get("src_table") or ""),
                sum_columns=t.get("sum_columns") or [],
                src_where=str(t.get("where_sql") or ""),
                tgt_where=str(t.get("tgt_where_sql") or t.get("where_sql") or ""),
                variables=variables,
            )
            if not r["matched"]:
                all_ok = False
            results.append(r)

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        reconcile_obj = {
            "ok": True,
            "matched": all_ok,
            "elapsed_ms": elapsed_ms,
            "tables": results,
            "checked_at": _now_str(),
        }
        if job_id:
            with self.ctx.store.module_db(scope="private") as conn:
                conn.execute(
                    "UPDATE plg_data_migrator_jobs SET reconcile_json = ? WHERE job_id = ?",
                    (json.dumps(reconcile_obj, ensure_ascii=False), job_id),
                )
            attach_reconcile_to_receipt(self.ctx.store, job_id, reconcile_obj)

        src_p = self.ctx.connection_hub.get_profile(src_conn_id)
        tgt_p = self.ctx.connection_hub.get_profile(tgt_conn_id)
        record_receipt(
            self.ctx.store,
            action_type="reconcile",
            status="matched" if all_ok else "diff",
            job_id=job_id,
            engine_used="reconciler",
            source_label=getattr(src_p, "name", src_conn_id) if src_p else src_conn_id,
            target_label=getattr(tgt_p, "name", tgt_conn_id) if tgt_p else tgt_conn_id,
            elapsed_ms=elapsed_ms,
            summary={"table_count": len(results), "matched": all_ok},
            reconcile=reconcile_obj,
        )
        return reconcile_obj

    # =========================================================================
    # 5. 可复用迁移方案集、轻定时与无密码 CLI 导出
    # =========================================================================

    def list_plans(self) -> List[Dict[str, Any]]:
        with self.ctx.store.module_db(scope="workspace") as conn:
            plans = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM plg_data_migrator_plans ORDER BY updated_at DESC"
                ).fetchall()
            ]
            tables_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM plg_data_migrator_plan_tables ORDER BY plan_id, seq_no"
                ).fetchall()
            ]
            sched_rows = {
                str(r["plan_id"]): dict(r)
                for r in conn.execute("SELECT * FROM plg_data_migrator_schedules").fetchall()
            }

        by_plan: Dict[str, List[Dict[str, Any]]] = {}
        for tr in tables_rows:
            pid = str(tr["plan_id"])
            by_plan.setdefault(pid, []).append(
                {
                    "item_id": tr["item_id"],
                    "src_schema": tr["src_schema"],
                    "src_table": tr["src_table"],
                    "tgt_schema": tr["tgt_schema"],
                    "tgt_table": tr["tgt_table"],
                    "write_mode": tr["write_mode"],
                    "where_sql": tr["where_sql"],
                    "delete_where_sql": tr["delete_where_sql"],
                    "shard_strategy": tr["shard_strategy"],
                    "shard_column": tr["shard_column"],
                    "shard_count": int(tr.get("shard_count") or 0),
                    "custom_predicates": json.loads(tr.get("custom_predicates_json") or "[]"),
                    "key_columns": json.loads(tr.get("key_columns_json") or "[]"),
                    "column_mappings": json.loads(tr.get("column_mappings_json") or "[]"),
                    "derived_columns": json.loads(tr.get("derived_columns_json") or "[]"),
                    "reconcile_columns": json.loads(tr.get("reconcile_columns_json") or "[]"),
                    "auto_create_target": bool(tr.get("auto_create_target", 1)),
                }
            )

        out: List[Dict[str, Any]] = []
        for p in plans:
            pid = str(p["plan_id"])
            sc = sched_rows.get(pid)
            sched_obj = None
            if sc:
                sched_obj = {
                    "schedule_id": sc["schedule_id"],
                    "cron_expr": sc["cron_expr"],
                    "enabled": bool(sc.get("enabled")),
                    "skip_if_running": bool(sc.get("skip_if_running", 1)),
                    "variables": json.loads(sc.get("variables_json") or "{}"),
                    "last_run_at": sc.get("last_run_at", ""),
                    "last_status": sc.get("last_status", ""),
                    "next_run_at": sc.get("next_run_at", ""),
                }
            out.append(
                {
                    "plan_id": pid,
                    "name": p["name"],
                    "description": p.get("description", ""),
                    "job_mode": p.get("job_mode", "db2db"),
                    "src_conn_id": p.get("src_conn_id", ""),
                    "tgt_conn_id": p.get("tgt_conn_id", ""),
                    "archive_path": p.get("archive_path", ""),
                    "archive_compression": p.get("archive_compression", "gzip"),
                    "write_mode": p.get("write_mode", "append"),
                    "perf_preset": p.get("perf_preset", "balanced"),
                    "variables": json.loads(p.get("variables_json") or "{}"),
                    "advanced": json.loads(p.get("advanced_json") or "{}"),
                    "tables": by_plan.get(pid, []),
                    "schedule": sched_obj,
                    "created_at": p.get("created_at", ""),
                    "updated_at": p.get("updated_at", ""),
                }
            )
        return out

    def get_plan(self, plan_id: str) -> Dict[str, Any]:
        for p in self.list_plans():
            if p["plan_id"] == plan_id:
                return p
        raise ValueError(f"未找到迁移方案: {plan_id}")

    def save_plan(self, req: Dict[str, Any]) -> Dict[str, Any]:
        plan_id = str(req.get("plan_id") or "").strip() or f"PLN-{uuid.uuid4().hex[:8].upper()}"
        now_s = _now_str()
        tables = list(req.get("tables") or [])
        with self.ctx.store.module_db(scope="workspace") as conn:
            existing = conn.execute(
                "SELECT created_at FROM plg_data_migrator_plans WHERE plan_id = ?", (plan_id,)
            ).fetchone()
            created_at = str(existing["created_at"]) if existing else now_s
            conn.execute(
                """
                INSERT INTO plg_data_migrator_plans (
                    plan_id, name, description, job_mode, src_conn_id, tgt_conn_id,
                    archive_path, archive_compression, write_mode, perf_preset,
                    variables_json, advanced_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(plan_id) DO UPDATE SET
                    name = excluded.name,
                    description = excluded.description,
                    job_mode = excluded.job_mode,
                    src_conn_id = excluded.src_conn_id,
                    tgt_conn_id = excluded.tgt_conn_id,
                    archive_path = excluded.archive_path,
                    archive_compression = excluded.archive_compression,
                    write_mode = excluded.write_mode,
                    perf_preset = excluded.perf_preset,
                    variables_json = excluded.variables_json,
                    advanced_json = excluded.advanced_json,
                    updated_at = excluded.updated_at
                """,
                (
                    plan_id,
                    str(req.get("name") or "").strip(),
                    str(req.get("description") or "").strip(),
                    str(req.get("job_mode") or "db2db"),
                    str(req.get("src_conn_id") or ""),
                    str(req.get("tgt_conn_id") or ""),
                    str(req.get("archive_path") or ""),
                    str(req.get("archive_compression") or "gzip"),
                    str(req.get("write_mode") or "append"),
                    str(req.get("perf_preset") or "balanced"),
                    json.dumps(req.get("variables") or {}, ensure_ascii=False),
                    json.dumps(req.get("advanced") or {}, ensure_ascii=False),
                    created_at,
                    now_s,
                ),
            )
            conn.execute("DELETE FROM plg_data_migrator_plan_tables WHERE plan_id = ?", (plan_id,))
            for seq, t in enumerate(tables):
                item_id = f"{plan_id}_T{seq:03d}"
                conn.execute(
                    """
                    INSERT INTO plg_data_migrator_plan_tables (
                        item_id, plan_id, seq_no, src_schema, src_table, tgt_schema, tgt_table,
                        write_mode, where_sql, delete_where_sql, shard_strategy, shard_column,
                        shard_count, custom_predicates_json, key_columns_json,
                        column_mappings_json, derived_columns_json, reconcile_columns_json, auto_create_target
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item_id,
                        plan_id,
                        seq,
                        str(t.get("src_schema") or ""),
                        str(t.get("src_table") or ""),
                        str(t.get("tgt_schema") or ""),
                        str(t.get("tgt_table") or t.get("src_table") or ""),
                        str(t.get("write_mode") or ""),
                        str(t.get("where_sql") or ""),
                        str(t.get("delete_where_sql") or ""),
                        str(t.get("shard_strategy") or "auto"),
                        str(t.get("shard_column") or ""),
                        int(t.get("shard_count") or 0),
                        json.dumps(t.get("custom_predicates") or [], ensure_ascii=False),
                        json.dumps(t.get("key_columns") or [], ensure_ascii=False),
                        json.dumps(t.get("column_mappings") or [], ensure_ascii=False),
                        json.dumps(t.get("derived_columns") or [], ensure_ascii=False),
                        json.dumps(t.get("reconcile_columns") or [], ensure_ascii=False),
                        1 if t.get("auto_create_target", True) else 0,
                    ),
                )
        self.ctx.store.save_meta("data_migrator_last_plan_id", plan_id)
        return self.get_plan(plan_id)

    def delete_plan(self, plan_id: str) -> bool:
        with self.ctx.store.module_db(scope="workspace") as conn:
            conn.execute("DELETE FROM plg_data_migrator_plan_tables WHERE plan_id = ?", (plan_id,))
            conn.execute("DELETE FROM plg_data_migrator_schedules WHERE plan_id = ?", (plan_id,))
            cur = conn.execute("DELETE FROM plg_data_migrator_plans WHERE plan_id = ?", (plan_id,))
            return bool(cur.rowcount)

    def run_plan(self, plan_id: str, *, variables: Optional[Dict[str, Any]] = None, run_sync: bool = False) -> Dict[str, Any]:
        plan = self.get_plan(plan_id)
        merged_vars = dict(plan.get("variables") or {})
        merged_vars.update(variables or {})
        req = {
            "plan_id": plan_id,
            "title": plan["name"],
            "job_mode": plan["job_mode"],
            "src_conn_id": plan["src_conn_id"],
            "tgt_conn_id": plan["tgt_conn_id"],
            "archive_path": plan["archive_path"],
            "archive_compression": plan["archive_compression"],
            "write_mode": plan["write_mode"],
            "perf_preset": plan["perf_preset"],
            "variables": merged_vars,
            "advanced": plan.get("advanced") or {},
            "tables": plan["tables"],
            "run_sync": run_sync,
        }
        return self.start_job(req)

    def export_plan_cli(self, plan_id: str) -> Dict[str, Any]:
        plan = self.get_plan(plan_id)
        return export_plan_cli_bundle(self.ctx, plan)

    def update_schedule(self, plan_id: str, req: Dict[str, Any]) -> Dict[str, Any]:
        self.get_plan(plan_id)
        return upsert_plan_schedule(
            self.ctx.store,
            plan_id=plan_id,
            cron_expr=str(req.get("cron_expr") or "30 2 * * *"),
            enabled=bool(req.get("enabled", False)),
            skip_if_running=bool(req.get("skip_if_running", True)),
            variables=dict(req.get("variables") or {}),
        )
