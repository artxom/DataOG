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
from .compare_bridge import (
    build_import_specs_from_compare,
    build_table_spec_from_compare_pair,
    find_matching_compare_pairs,
    list_compare_catalog,
    list_target_catalog,
    parse_inceptor_partition_info,
    smart_match_columns,
    translate_filter_columns,
    try_get_table_metadata,
)
from .csv_export import (
    analyze_csv_export_route,
    build_export_download_stream,
    build_suggested_export_filename,
    is_native_dialog_supported,
    normalize_export_options,
    pick_local_export_output,
    resolve_export_output_target,
    reveal_local_path_in_os,
    run_builtin_csv_export_table,
    sanitize_public_export_file,
    sidecar_supports_csv_export,
    validate_export_where_clause,
    validate_readonly_export_sql,
)
from .csv_import import (
    build_csv_projections,
    can_use_dws_zero_parse_csv,
    explain_dws_zero_parse_csv,
    inspect_csv_file,
    preview_csv_mapped_rows,
    resolve_csv_file_path,
    run_builtin_csv_import_table,
    sanitize_csv_source_label,
    smart_match_csv_columns,
)
from .db_session import get_endpoint_fingerprint, get_profile_summary, open_readonly_conn, open_writable_conn
from .diag_tracer import (
    JobDiagnosticTracer,
    collect_environment_snapshot,
    get_diagnostic_settings,
    load_job_trace,
    load_job_trace_jsonl_text,
    purge_diag_traces,
    render_fallback_jsonl_from_report,
    resolve_effective_diagnostic_config,
    save_job_trace,
    update_diagnostic_settings,
)
from .diagnostics import (
    build_error_detail_from_text,
    collect_unified_error_details,
    extract_exception_diagnostics,
    now_ts_str,
    sanitize_diagnostic_text,
    stage_label,
)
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
from .reconciler import reconcile_source_against_exported, reconcile_table_pair, reconcile_target_against_expected
from .scheduler import LOCAL_SCHEDULER, upsert_plan_schedule
from .sidecar_bridge import (
    SETTING_MASK_SALT,
    _is_under_private_dir,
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
    diagnose_existing_target_column,
    map_column_type,
    normalize_dialect,
    qualify_table,
    quote_ident,
    to_canonical_type,
    validate_no_financial_downgrade,
)


def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _safe_slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]+", "_", str(text or "table")).strip("_") or "table"


def _job_action_type(job_mode: str) -> str:
    m = str(job_mode or "db2db").strip().lower()
    if m == "db2db":
        return "migration"
    if m == "csv_import":
        return "csv_import"
    if m == "csv_export":
        return "csv_export"
    if m == "export":
        return "archive_export"
    if m == "restore":
        return "archive_restore"
    return m or "migration"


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
    "42000",
    "duplicate key",
    "violates",
    "does not exist",
    "syntax error",
    "parseexception",
    "semanticexception",
    "hiveaccesscontrolexception",
    "compile failed",
    "execution error",
    "星环 inceptor 执行异常",
    "permission denied for",
    "permission denied:",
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
        diagnostic_mode: bool = False,
        diagnostic_slow_threshold_ms: int = 1000,
        diag_tracer: Optional[JobDiagnosticTracer] = None,
    ) -> None:
        self.lock = threading.Lock()
        self.job_id = job_id
        self.job_mode = job_mode
        self.src_label = src_label
        self.tgt_label = tgt_label
        self.is_resume = bool(is_resume)
        self.diagnostic_mode = bool(diagnostic_mode)
        self.diagnostic_slow_threshold_ms = int(diagnostic_slow_threshold_ms or 1000)
        self.diag_tracer = diag_tracer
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
        self.spill_mb = 0.0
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
        self.logs: List[Dict[str, Any]] = []
        self.error_details: List[Dict[str, Any]] = []
        self.sidecar_stderr: List[str] = []
        self.files_written: int = 0
        self.exported_files: List[Dict[str, Any]] = []
        self.route_mode: str = ""
        self.csv_export_meta: Dict[str, Any] = {}
        self._secrets: tuple[str, ...] = ()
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
                    "spill_mb": 0.0,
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
                "spill_mb": 0.0,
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
        self.spill_mb = round(sum(float(s.get("spill_mb") or 0.0) for s in self._table_slots.values()), 1)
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
                    "spill_mb": 0.0,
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
            slot["spill_mb"] = 0.0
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

    def set_secrets(self, secrets: Sequence[str]) -> None:
        cleaned = tuple(str(s) for s in (secrets or ()) if len(str(s or "")) >= 3)
        with self.lock:
            self._secrets = cleaned

    def add_log(
        self,
        level: str,
        stage: str,
        message: str,
        *,
        table_key: str = "",
        shard_label: str = "",
        sql: str = "",
        detail: str = "",
        sqlstate: str = "",
        hint: str = "",
    ) -> None:
        lv = str(level or "INFO").strip().upper()
        stg = str(stage or "unknown").strip().lower()
        with self.lock:
            sec = self._secrets
            entry = {
                "ts": now_ts_str(),
                "level": lv,
                "stage": stg,
                "stage_label": stage_label(stg),
                "table_key": str(table_key or ""),
                "shard_label": str(shard_label or ""),
                "message": sanitize_diagnostic_text(message, secrets=sec)[:1500],
                "sql": sanitize_diagnostic_text(sql, secrets=sec)[:3000] if sql else "",
                "detail": sanitize_diagnostic_text(detail, secrets=sec)[:1500] if detail else "",
                "sqlstate": str(sqlstate or ""),
                "hint": str(hint or ""),
            }
            if len(self.logs) >= 400:
                # 优先裁剪早期普通 INFO，确保所有 WARN / ERROR 日志尽量完整保留
                drop_idx = next((i for i, item in enumerate(self.logs) if item.get("level") == "INFO"), None)
                if drop_idx is not None:
                    self.logs.pop(drop_idx)
                elif lv in ("ERROR", "WARN"):
                    self.logs.pop(0)
                else:
                    return
            self.logs.append(entry)

    def add_error_detail(self, ed: Dict[str, Any]) -> None:
        if not isinstance(ed, dict) or not str(ed.get("message") or "").strip():
            return
        sig = (
            str(ed.get("table_key") or "").lower(),
            str(ed.get("shard_label") or "").lower(),
            str(ed.get("stage") or "").lower(),
            str(ed.get("message") or "").strip(),
        )
        with self.lock:
            if len(self.error_details) >= 100:
                return
            for old in self.error_details:
                old_sig = (
                    str(old.get("table_key") or "").lower(),
                    str(old.get("shard_label") or "").lower(),
                    str(old.get("stage") or "").lower(),
                    str(old.get("message") or "").strip(),
                )
                if old_sig == sig:
                    return
            self.error_details.append(dict(ed))

    def add_sidecar_stderr(self, text: str) -> None:
        raw = str(text or "").strip()
        if not raw:
            return
        with self.lock:
            clean = sanitize_diagnostic_text(raw, secrets=self._secrets)[-3000:]
            if clean and clean not in self.sidecar_stderr and len(self.sidecar_stderr) < 20:
                self.sidecar_stderr.append(clean)

    @staticmethod
    def _sample_window(
        win: collections.deque,
        now: float,
        total_bytes: int,
        total_rows: int,
        *,
        active_io: bool = False,
    ) -> tuple[float, int]:
        win.append((now, total_bytes, total_rows))
        plateau_cap = 45.0 if active_io else 15.0
        while len(win) > 2:
            age = now - win[0][0]
            if age > 5.0:
                if win[1][1] == total_bytes and age <= plateau_cap:
                    break
                win.popleft()
                continue
            break
        old_ts, old_b, old_r = win[0]
        dt = now - old_ts
        if dt >= 0.15:
            db = max(0, total_bytes - old_b)
            dr = max(0, total_rows - old_r)
            return round((db / (1024 * 1024)) / dt, 4), int(round(dr / dt))
        return 0.0, 0

    def _record_window_locked(self, now: float, eff_bytes: int, eff_rows: int) -> None:
        has_active_io = (self.active_writers > 0) or (self.active_readers > 0) or (self.queue_depth > 0)
        w_mb, w_rps = self._sample_window(
            self._window,
            now,
            self.bytes_done,
            self.rows_done,
            active_io=has_active_io,
        )
        r_mb, r_rps = self._sample_window(
            self._read_window,
            now,
            self.bytes_read,
            self.rows_read,
            active_io=has_active_io,
        )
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

    def set_spill_progress(self, spill_bytes: int, *, t_idx: Optional[int] = None) -> None:
        sp_mb = round(max(0, int(spill_bytes or 0)) / (1024 * 1024), 1)
        with self.lock:
            if t_idx is not None:
                slot = self._ensure_slot_locked(t_idx)
                slot["spill_mb"] = sp_mb
                self.spill_mb = round(sum(float(s.get("spill_mb") or 0.0) for s in self._table_slots.values()), 1)
                return
            self.spill_mb = sp_mb

    def add_exported_file(self, pub_file: Dict[str, Any], *, t_idx: Optional[int] = None) -> None:
        with self.lock:
            key = (str(pub_file.get("table_key") or ""), int(pub_file.get("part_idx") or 0), str(pub_file.get("file_name") or ""))
            exists = any(
                (str(x.get("table_key") or ""), int(x.get("part_idx") or 0), str(x.get("file_name") or "")) == key
                for x in self.exported_files
            )
            if not exists:
                self.exported_files.append(dict(pub_file))
            self.files_written = max(self.files_written, len(self.exported_files))
            if t_idx is not None and 0 <= t_idx < len(self.table_states):
                cur_list = list(self.table_states[t_idx].get("exported_files") or [])
                if not any(
                    (str(x.get("table_key") or ""), int(x.get("part_idx") or 0), str(x.get("file_name") or "")) == key
                    for x in cur_list
                ):
                    cur_list.append(dict(pub_file))
                    self.table_states[t_idx]["exported_files"] = cur_list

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
            raw_r_done = evt.get("rows_done") if evt.get("rows_done") is not None else evt.get("rows_written")
            raw_b_done = evt.get("bytes_done") if evt.get("bytes_done") is not None else evt.get("bytes_written")
            t_rows = int(raw_r_done or 0)
            t_bytes = int(raw_b_done or 0)
            t_read_rows = int(evt.get("rows_read") or t_rows)
            t_read_bytes = int(evt.get("bytes_read") or t_bytes)
            slot["rows_done"] = t_rows
            slot["bytes_done"] = t_bytes
            slot["rows_read"] = max(t_read_rows, t_rows)
            slot["bytes_read"] = max(t_read_bytes, t_bytes)
            slot["buffer_mb"] = round(float(evt.get("buffer_mb") or 0.0), 1)
            slot["rss_mb"] = round(float(evt.get("rss_mb") or evt.get("mem_mb") or 0.0), 1)
            slot["spill_mb"] = round(float(evt.get("spill_mb") or 0.0), 1)
            slot["mb_per_sec"] = round(float(evt.get("mb_per_sec") or 0.0), 4)
            slot["rows_per_sec"] = int(evt.get("rows_per_sec") or 0)
            slot["active_readers"] = int(evt.get("active_readers") or 0)
            slot["active_writers"] = int(evt.get("active_writers") or 0)
            slot["queue_depth"] = int(evt.get("queue_depth") or 0)
            slot["sidecar_active"] = True
            if evt.get("files_written") is not None:
                self.files_written = max(self.files_written, int(evt.get("files_written") or 0))
            if evt.get("route_mode"):
                self.route_mode = str(evt["route_mode"])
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

            diag_counts = self.diag_tracer.live_counters() if (self.diag_tracer and self.diag_tracer.enabled) else {
                "events": 0,
                "slow": 0,
                "errors": 0,
                "retries": 0,
                "fallbacks": 0,
            }
            return {
                "job_id": self.job_id,
                "job_mode": self.job_mode,
                "src_label": self.src_label,
                "tgt_label": self.tgt_label,
                "is_resume": self.is_resume,
                "diagnostic_mode": self.diagnostic_mode,
                "diagnostic_slow_threshold_ms": self.diagnostic_slow_threshold_ms,
                "diag_event_count": diag_counts["events"],
                "diag_slow_count": diag_counts["slow"],
                "diag_error_count": diag_counts["errors"],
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
                "spill_mb": self.spill_mb,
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
                "error_details": [dict(e) for e in self.error_details],
                "logs": [dict(x) for x in self.logs],
                "sidecar_stderr": list(self.sidecar_stderr),
                "files_written": max(self.files_written, len(self.exported_files)),
                "exported_files": [dict(f) for f in self.exported_files],
                "route_mode": self.route_mode,
                "csv_export_meta": dict(self.csv_export_meta),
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

        compare_pair_count = 0
        try:
            compare_pair_count = int(list_compare_catalog(self.ctx).get("total_pairs") or 0)
        except Exception:
            compare_pair_count = 0

        return {
            "ok": True,
            "plugin_id": "data_migrator",
            "connections": connections,
            "sidecar": sidecar,
            "diagnostic": get_diagnostic_settings(self.ctx.store),
            "presets": list(PERF_PRESETS.values()),
            "mask_rules": [{"id": k, **v} for k, v in MASK_RULES.items()],
            "write_modes": [
                {"id": "append", "label": "追加写入", "summary": "保留目标原有行，仅追加本次抽取数据"},
                {"id": "truncate", "label": "清表重灌", "summary": "保留表结构并清空数据后重新写入"},
                {"id": "delete_insert", "label": "按条件先删后写", "summary": "先按目标条件删除旧切片，再写入新数据"},
                {"id": "recreate", "label": "删表重建", "summary": "删除并重建目标表结构后写入数据"},
                {"id": "upsert", "label": "主键合并", "summary": "按业务合并键更新命中行、插入新增行"},
            ],
            "last_src_conn_id": self.ctx.store.get_meta("data_migrator_last_src_conn_id", ""),
            "last_tgt_conn_id": self.ctx.store.get_meta("data_migrator_last_tgt_conn_id", ""),
            "plan_count": len(plans),
            "receipt_count": len(receipts),
            "pending_index_count": len(pending_indexes),
            "pending_indexes": pending_indexes,
            "active_jobs": active_jobs,
            "compare_pair_count": compare_pair_count,
            "native_dialog_supported": is_native_dialog_supported(),
        }

    def get_diagnostic_settings(self) -> Dict[str, Any]:
        return get_diagnostic_settings(self.ctx.store)

    def update_diagnostic_settings(
        self,
        *,
        enabled: Optional[bool] = None,
        slow_threshold_ms: Optional[int] = None,
        sample_interval_ms: Optional[int] = None,
        capture_sql_preview: Optional[bool] = None,
    ) -> Dict[str, Any]:
        return update_diagnostic_settings(
            self.ctx.store,
            enabled=enabled,
            slow_threshold_ms=slow_threshold_ms,
            sample_interval_ms=sample_interval_ms,
            capture_sql_preview=capture_sql_preview,
        )

    def purge_diagnostic_traces(self, *, keep_latest: int = 0) -> Dict[str, Any]:
        return purge_diag_traces(self.ctx.store, keep_latest=keep_latest)

    # =========================================================================
    # 1.5 数据对比共享映射桥接、目标表元数据探测与本地智能配对
    # =========================================================================

    def get_compare_catalog(self) -> Dict[str, Any]:
        return {"ok": True, **list_compare_catalog(self.ctx)}

    def import_compare_specs(
        self,
        *,
        link_id: str = "",
        table_keys: Optional[Sequence[str]] = None,
        reversed_direction: bool = False,
    ) -> Dict[str, Any]:
        return build_import_specs_from_compare(
            self.ctx,
            link_id=link_id,
            table_keys=table_keys,
            reversed_direction=reversed_direction,
        )

    def get_target_catalog(
        self,
        connection_id: str,
        *,
        schema_name: str = "",
        query: str = "",
        limit: int = 200,
    ) -> Dict[str, Any]:
        return list_target_catalog(
            self.ctx,
            connection_id,
            schema_name=schema_name,
            query=query,
            limit=limit,
        )

    def get_target_table_meta(
        self,
        connection_id: str,
        schema_name: str,
        table_name: str,
    ) -> Dict[str, Any]:
        meta = try_get_table_metadata(self.ctx, connection_id, schema_name, table_name)
        return {"ok": True, **meta}

    def smart_match_table_columns(
        self,
        *,
        src_conn_id: str,
        src_schema: str,
        src_table: str,
        tgt_conn_id: str,
        tgt_schema: str,
        tgt_table: str,
    ) -> Dict[str, Any]:
        src_prof = self.ctx.connection_hub.require_profile(src_conn_id)
        tgt_prof = self.ctx.connection_hub.require_profile(tgt_conn_id)
        src_dt = normalize_dialect(getattr(src_prof, "db_type", "SQLITE"))
        tgt_dt = normalize_dialect(getattr(tgt_prof, "db_type", "SQLITE"))
        eff_src_sch = src_schema or getattr(src_prof, "default_schema", "") or "main"
        eff_tgt_sch = tgt_schema or getattr(tgt_prof, "default_schema", "") or "main"

        src_meta = self._get_source_columns(
            job_mode="db2db",
            src_conn_id=src_conn_id,
            archive_manifest=None,
            src_schema=eff_src_sch,
            src_table=src_table,
        )
        tgt_meta = try_get_table_metadata(self.ctx, tgt_conn_id, eff_tgt_sch, tgt_table)
        if not tgt_meta.get("exists"):
            raise ValueError(f"目标库中未找到已存在表 `{eff_tgt_sch}.{tgt_table}`")

        matched = smart_match_columns(
            self.ctx,
            src_conn_id=src_conn_id,
            src_schema=eff_src_sch,
            src_table=src_table,
            src_columns=src_meta["columns"],
            tgt_conn_id=tgt_conn_id,
            tgt_schema=eff_tgt_sch,
            tgt_table=tgt_table,
            tgt_columns=tgt_meta["columns"],
        )
        for m in matched:
            if m.get("keep") and m.get("target_column"):
                diag = diagnose_existing_target_column(
                    m.get("source_type", ""),
                    m.get("target_type", ""),
                    src_dt,
                    tgt_dt,
                    src_col=m.get("source_column", ""),
                )
                m.update(
                    {
                        "diag_level": diag["diag_level"],
                        "diag_note": diag["diag_note"],
                        "is_financial_decimal": diag["is_financial_decimal"],
                        "suggested_expr": diag.get("suggested_expr", ""),
                        "coercion": diag.get("coercion", ""),
                    }
                )
        matched_cnt = sum(1 for m in matched if m.get("keep") and m.get("target_column"))
        return {
            "ok": True,
            "target_exists": True,
            "target_columns": tgt_meta["columns"],
            "target_primary_keys": tgt_meta["primary_keys"],
            "matched_count": matched_cnt,
            "total_source_columns": len(matched),
            "column_mappings": matched,
        }

    def smart_match_csv_table_columns(
        self,
        *,
        file_path: str = "",
        csv_columns: Optional[Sequence[Dict[str, Any]]] = None,
        csv_options: Optional[Dict[str, Any]] = None,
        tgt_conn_id: str,
        tgt_schema: str,
        tgt_table: str,
        mode: str = "smart",
    ) -> Dict[str, Any]:
        tgt_prof = self.ctx.connection_hub.require_profile(tgt_conn_id)
        tgt_dt = normalize_dialect(getattr(tgt_prof, "db_type", "SQLITE"))
        eff_tgt_sch = tgt_schema or getattr(tgt_prof, "default_schema", "") or "main"

        cols_in = list(csv_columns or [])
        if not cols_in and file_path:
            opts = dict(csv_options or {})
            info = inspect_csv_file(
                self.ctx.store,
                file_path,
                encoding=str(opts.get("encoding") or "auto"),
                delimiter=str(opts.get("delimiter") or "auto"),
                quote_char=str(opts.get("quote_char") if opts.get("quote_char") is not None else '"'),
                escape_char=str(opts.get("escape_char") or ""),
                has_header=opts.get("has_header"),
                skip_rows=int(opts.get("skip_rows") or 0),
                null_values=opts.get("null_values"),
                empty_as_null=bool(opts.get("empty_as_null", True)),
                trim_whitespace=bool(opts.get("trim_whitespace", False)),
                compression=str(opts.get("compression") or "auto"),
            )
            cols_in = list(info.get("columns") or [])
        if not cols_in:
            raise ValueError("缺少 CSV 列定义，请先解析 CSV 文件")

        tgt_meta = try_get_table_metadata(self.ctx, tgt_conn_id, eff_tgt_sch, tgt_table)
        if not tgt_meta.get("exists"):
            raise ValueError(f"目标库中未找到已存在表 `{eff_tgt_sch}.{tgt_table}`")

        sample_by_lower = {
            str(c.get("column_name") or "").lower(): list(c.get("sample_values") or [])
            for c in cols_in
        }
        matched = smart_match_csv_columns(cols_in, tgt_meta["columns"], mode=mode)
        for m in matched:
            m["sample_values"] = sample_by_lower.get(str(m.get("source_column") or "").lower(), [])
            if m.get("keep") and m.get("target_column"):
                diag = diagnose_existing_target_column(
                    m.get("source_type", ""),
                    m.get("target_type", ""),
                    "PGSQL",
                    tgt_dt,
                    src_col=m.get("source_column", ""),
                )
                m.update(
                    {
                        "diag_level": diag["diag_level"],
                        "diag_note": diag["diag_note"],
                        "is_financial_decimal": diag["is_financial_decimal"],
                        "suggested_expr": "",
                        "coercion": "",
                    }
                )
        matched_cnt = sum(1 for m in matched if m.get("keep") and m.get("target_column"))
        return {
            "ok": True,
            "target_exists": True,
            "target_columns": tgt_meta["columns"],
            "target_primary_keys": tgt_meta["primary_keys"],
            "target_partition_keys": tgt_meta.get("partition_keys") or [],
            "target_partition_mode": tgt_meta.get("partition_mode") or "none",
            "matched_count": matched_cnt,
            "total_source_columns": len(matched),
            "column_mappings": matched,
        }

    # =========================================================================
    # 1.6 CSV 导入映射预演 & CSV 极速导出探查/选址/定位/下载
    # =========================================================================

    @staticmethod
    def _json_safe_cell(val: Any) -> Any:
        if val is None or isinstance(val, (str, int, float, bool)):
            return val
        if isinstance(val, (bytes, bytearray, memoryview)):
            raw_b = bytes(val)
            try:
                return raw_b.decode("utf-8")
            except UnicodeDecodeError:
                return "\\x" + raw_b.hex()
        return str(val)

    def preview_csv_mapped(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """CSV 导入第 2 步实时映射落地预演：预览脱敏/常量列/变量替换后的最终落库行及精确通道路由."""
        file_path = str(req.get("file_path") or "").strip()
        if not file_path:
            raise ValueError("缺少 CSV 文件路径")
        csv_options = dict(req.get("csv_options") or {})
        col_maps = list(req.get("column_mappings") or [])
        derived_cols = list(req.get("derived_columns") or [])
        variables = dict(req.get("variables") or {})
        limit = max(1, min(50, int(req.get("limit") or 10)))
        tgt_conn_id = str(req.get("tgt_conn_id") or "").strip()
        tgt_schema = str(req.get("tgt_schema") or "").strip()
        tgt_table = str(req.get("tgt_table") or "").strip()
        write_mode = str(req.get("write_mode") or "append").strip().lower()
        mask_salt = get_setting(self.ctx.store, SETTING_MASK_SALT, "dataog-migrator")

        prev = preview_csv_mapped_rows(
            self.ctx.store,
            file_path=file_path,
            csv_options=csv_options,
            column_mappings=col_maps,
            derived_columns=derived_cols,
            variables=variables,
            mask_salt=mask_salt,
            limit=limit,
        )
        warnings = list(prev.get("warnings") or [])
        tgt_prof = self.ctx.connection_hub.get_profile(tgt_conn_id) if tgt_conn_id else None
        tgt_dt = normalize_dialect(getattr(tgt_prof, "db_type", "PGSQL")) if tgt_prof else "PGSQL"
        eff_tgt_sch = tgt_schema or (getattr(tgt_prof, "default_schema", "") if tgt_prof else "") or "main"

        if tgt_prof and tgt_table:
            tgt_meta = try_get_table_metadata(self.ctx, tgt_conn_id, eff_tgt_sch, tgt_table)
            if tgt_meta.get("exists") and write_mode != "recreate":
                tcols = list(tgt_meta.get("columns") or [])
                t_by_low = {str(tc.get("column_name") or "").lower(): tc for tc in tcols if tc.get("column_name")}
                part_set = {str(k).strip().lower() for k in (tgt_meta.get("partition_keys") or []) if str(k).strip()}
                pk_set = {str(k).strip().lower() for k in (tgt_meta.get("primary_keys") or []) if str(k).strip()}
                mapped_low = set()
                for cdesc in prev["columns"]:
                    cn_low = str(cdesc.get("name") or "").lower()
                    mapped_low.add(cn_low)
                    tc = t_by_low.get(cn_low)
                    if tc is not None:
                        cdesc["data_type"] = str(tc.get("data_type") or cdesc.get("data_type") or "TEXT")
                        cdesc["is_not_null"] = bool(tc.get("is_not_null"))
                        cdesc["is_primary_key"] = bool(tc.get("is_primary_key")) or (cn_low in pk_set)
                    cdesc["is_partition_key"] = cn_low in part_set
                for tc in tcols:
                    tcn = str(tc.get("column_name") or "").strip()
                    if not tcn or tcn.lower() in mapped_low:
                        continue
                    dflt = tc.get("column_default")
                    has_def = dflt is not None and str(dflt).strip() != ""
                    if tcn.lower() in part_set:
                        warnings.append(f"目标分区键 [{tcn}] 尚未映射或补齐常量值")
                    elif bool(tc.get("is_not_null")) and not has_def:
                        warnings.append(f"目标非空列 [{tcn}] 尚未映射且无默认值")

        zp_ok, zp_blockers = explain_dws_zero_parse_csv(
            tgt_db_type=tgt_dt,
            csv_info=prev["csv_info"],
            column_mappings=col_maps,
            projections=prev["projections"],
        )
        sidecar = probe_sidecar_status(self.ctx.store)
        route = select_adaptive_highway(
            job_mode="csv_import",
            src_profile=None,
            tgt_profile=tgt_prof,
            column_mappings=col_maps,
            rust_sidecar_ready=bool(sidecar.get("available")),
            csv_zero_parse=zp_ok,
            csv_zero_parse_blockers=zp_blockers,
        )
        return {
            "ok": True,
            "columns": prev["columns"],
            "rows": [[self._json_safe_cell(v) for v in r] for r in prev["rows"]],
            "raw_columns": prev["raw_columns"],
            "raw_rows": prev["raw_rows"],
            "row_count": prev["row_count"],
            "route": route,
            "warnings": warnings,
        }

    def pick_csv_export_output(self, *, mode: str = "file", default_name: str = "export.csv") -> Dict[str, Any]:
        return pick_local_export_output(mode=mode, default_name=default_name)

    def _probe_readonly_sql_sample(
        self,
        src_conn_id: str,
        src_dt: str,
        clean_sql: str,
        *,
        limit: int = 10,
    ) -> Tuple[List[Dict[str, Any]], List[List[Any]], bool]:
        """在物理只读会话中探查 SQL 列结构与前 N 行样本，返回 `(columns_meta, sample_rows, truncated)`."""
        cap = max(1, min(50, int(limit or 10)))
        fetch_cap = cap + 1
        if src_dt in ("ORACLE", "DM8"):
            wrapped_sql = f"SELECT * FROM ({clean_sql}) _dog_prev WHERE ROWNUM <= {fetch_cap}"
        elif src_dt == "DB2":
            wrapped_sql = f"SELECT * FROM ({clean_sql}) AS _dog_prev FETCH FIRST {fetch_cap} ROWS ONLY"
        else:
            wrapped_sql = f"SELECT * FROM ({clean_sql}) AS _dog_prev LIMIT {fetch_cap}"

        cols_meta: List[Dict[str, Any]] = []
        raw_rows: List[List[Any]] = []
        with open_readonly_conn(self.ctx, src_conn_id, timeout_sec=30) as rconn:
            if src_dt == "INCEPTOR" or not hasattr(rconn, "cursor"):
                if hasattr(rconn, "execute_query_with_meta"):
                    try:
                        c_info, rows_got, _ = rconn.execute_query_with_meta(wrapped_sql, max_rows=fetch_cap)
                    except Exception:
                        c_info, rows_got, _ = rconn.execute_query_with_meta(clean_sql, max_rows=fetch_cap)
                    for idx, ci in enumerate(c_info or []):
                        if isinstance(ci, dict):
                            cn = str(ci.get("name") or ci.get("column_name") or f"col_{idx + 1}")
                            ct = str(ci.get("data_type") or ci.get("type") or "STRING")
                        else:
                            cn = str(getattr(ci, "name", "") or f"col_{idx + 1}")
                            ct = str(getattr(ci, "data_type", "") or "STRING")
                        cols_meta.append(
                            {
                                "column_name": cn,
                                "data_type": ct,
                                "nullable": True,
                                "is_not_null": False,
                                "is_primary_key": False,
                                "column_comment": "",
                            }
                        )
                    raw_rows = [list(r) for r in (rows_got or [])]
                elif hasattr(rconn, "execute_query"):
                    try:
                        rows_got = rconn.execute_query(wrapped_sql, max_rows=fetch_cap) or []
                    except Exception:
                        rows_got = rconn.execute_query(clean_sql, max_rows=fetch_cap) or []
                    raw_rows = [list(r) for r in rows_got]
                    if raw_rows:
                        for idx in range(len(raw_rows[0])):
                            cols_meta.append(
                                {
                                    "column_name": f"col_{idx + 1}",
                                    "data_type": "STRING",
                                    "nullable": True,
                                    "is_not_null": False,
                                    "is_primary_key": False,
                                    "column_comment": "",
                                }
                            )
            else:
                cur = rconn.cursor()
                try:
                    try:
                        cur.execute(wrapped_sql)
                    except Exception:
                        try:
                            if hasattr(rconn, "rollback"):
                                rconn.rollback()
                        except Exception:
                            pass
                        cur.execute(clean_sql)
                    desc = cur.description or []
                    for idx, d in enumerate(desc):
                        cname = str(d[0] or f"col_{idx + 1}")
                        cols_meta.append(
                            {
                                "column_name": cname,
                                "data_type": "TEXT",
                                "nullable": True,
                                "is_not_null": False,
                                "is_primary_key": False,
                                "column_comment": "",
                            }
                        )
                    fetched = cur.fetchmany(fetch_cap) or []
                    raw_rows = [list(r) for r in fetched]
                finally:
                    cur.close()

        truncated = len(raw_rows) > cap
        return cols_meta, raw_rows[:cap], truncated

    def _estimate_export_table_rows(
        self,
        src_conn_id: str,
        src_dt: str,
        src_schema: str,
        src_table: str,
        where_sql: str,
    ) -> int:
        """轻量估算待导出表行数（SQLite/小表精确 COUNT，大库 PG/DWS 无 WHERE 时零扫表读 pg_class.reltuples）."""
        fq = qualify_table(src_schema, src_table, src_dt)
        try:
            with open_readonly_conn(self.ctx, src_conn_id, timeout_sec=10) as rconn:
                if not where_sql and src_dt in ("PGSQL", "DWS", "KINGBASE") and hasattr(rconn, "cursor"):
                    cur = rconn.cursor()
                    try:
                        cur.execute(
                            """
                            SELECT COALESCE(c.reltuples::bigint, 0)
                            FROM pg_class c
                            JOIN pg_namespace n ON n.oid = c.relnamespace
                            WHERE n.nspname = %s AND c.relname = %s
                            LIMIT 1
                            """,
                            (src_schema or "public", src_table),
                        )
                        row = cur.fetchone()
                        if row and int(row[0] or 0) > 0:
                            return int(row[0])
                    except Exception:
                        try:
                            if hasattr(rconn, "rollback"):
                                rconn.rollback()
                        except Exception:
                            pass
                    finally:
                        cur.close()
                if src_dt == "SQLITE" or where_sql:
                    w_clause = f" WHERE {where_sql}" if where_sql else ""
                    cnt_sql = f"SELECT COUNT(*) FROM {fq}{w_clause}"
                    if src_dt == "INCEPTOR" or not hasattr(rconn, "cursor"):
                        if hasattr(rconn, "execute_query"):
                            rows = rconn.execute_query(cnt_sql, max_rows=1) or []
                            if rows and rows[0]:
                                return max(0, int(rows[0][0] or 0))
                    else:
                        cur = rconn.cursor()
                        try:
                            if src_dt in ("PGSQL", "DWS", "KINGBASE"):
                                try:
                                    cur.execute("SET LOCAL statement_timeout = 3000")
                                except Exception:
                                    pass
                            cur.execute(cnt_sql)
                            row = cur.fetchone()
                            if row:
                                return max(0, int(row[0] or 0))
                        finally:
                            cur.close()
        except Exception:
            pass
        return 0

    def preview_csv_export(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """CSV 导出预览：校验只读 SQL / 表元数据，返回列结构、样本行、估算行数/体积、建议文件名与最优引擎路由."""
        src_conn_id = str(req.get("src_conn_id") or "").strip()
        if not src_conn_id:
            raise ValueError("请先选择导出源数据库连接")
        src_prof = self.ctx.connection_hub.require_profile(src_conn_id)
        src_dt = normalize_dialect(getattr(src_prof, "db_type", "SQLITE"))
        def_schema = str(getattr(src_prof, "default_schema", "") or ("main" if src_dt == "SQLITE" else "public"))
        variables = dict(req.get("variables") or {})
        exp_opts = normalize_export_options(req.get("csv_export_options") or {})
        sample_limit = max(1, min(50, int(req.get("sample_limit") or 10)))
        source_sql_top = str(req.get("source_sql") or "").strip()
        source_mode = str(req.get("source_mode") or ("sql" if source_sql_top else "tables")).strip().lower()
        sidecar = probe_sidecar_status(self.ctx.store)
        mask_salt = get_setting(self.ctx.store, SETTING_MASK_SALT, "dataog-migrator")

        results: List[Dict[str, Any]] = []

        if source_mode == "sql":
            clean_sql = validate_readonly_export_sql(source_sql_top, db_type=src_dt, variables=variables)
            cols_meta, sample_rows, truncated = self._probe_readonly_sql_sample(
                src_conn_id, src_dt, clean_sql, limit=sample_limit
            )
            raw_tables = list(req.get("tables") or [])
            user_maps = list(raw_tables[0].get("column_mappings") or []) if raw_tables else []
            out_fname = str(raw_tables[0].get("output_filename") or "").strip() if raw_tables else ""
            row_limit = int(raw_tables[0].get("row_limit") or 0) if raw_tables else 0

            eff_headers = [c["column_name"] for c in cols_meta]
            eff_sample = sample_rows
            if user_maps:
                idx_by_low = {c["column_name"].lower(): i for i, c in enumerate(cols_meta)}
                kept = [m for m in user_maps if m.get("keep", True) and str(m.get("source_column") or "").strip()]
                proj_idx = [idx_by_low.get(str(m.get("source_column") or "").lower()) for m in kept]
                eff_headers = [str(m.get("target_column") or m.get("source_column") or "") for m in kept]
                tf = compile_row_transformer(kept, salt=mask_salt, always_clean_nul=True)
                eff_sample = []
                for r in sample_rows:
                    pr = [r[pi] if (pi is not None and pi < len(r)) else None for pi in proj_idx]
                    eff_sample.append(tf(pr) if tf else pr)

            est_rows = len(sample_rows) if not truncated else 0
            if row_limit > 0 and est_rows > 0:
                est_rows = min(est_rows, row_limit)
            avg_row_b = (
                max(16, int(sum(sum(len(str(v or "")) + 2 for v in r) for r in eff_sample) / max(1, len(eff_sample))))
                if eff_sample
                else max(32, len(eff_headers) * 14)
            )
            est_bytes = est_rows * avg_row_b
            sug_name = out_fname or build_suggested_export_filename(
                "",
                "custom_sql",
                template=exp_opts["filename_template"] if exp_opts["filename_template"] != "{table}.csv" else "",
                compression=exp_opts["compression"],
                variables=variables,
                is_sql=True,
            )
            route = analyze_csv_export_route(
                src_profile=src_prof,
                export_opts=exp_opts,
                column_mappings=user_maps,
                sidecar_status=sidecar,
            )
            results.append(
                {
                    "table_key": "custom_sql",
                    "src_schema": "",
                    "src_table": "custom_sql",
                    "source_sql": source_sql_top,
                    "columns": cols_meta,
                    "sample_headers": eff_headers,
                    "sample_rows": [[self._json_safe_cell(v) for v in r] for r in eff_sample],
                    "estimated_rows": est_rows,
                    "estimated_bytes": est_bytes,
                    "suggested_filename": sug_name,
                    "route": route,
                }
            )
        else:
            raw_tables = list(req.get("tables") or [])
            if not raw_tables:
                raise ValueError("请至少选择 1 张待导出的表")
            tbl_name_counts: Dict[str, int] = {}
            for item in raw_tables:
                tn = str(item.get("src_table") or "").strip().lower()
                if tn:
                    tbl_name_counts[tn] = tbl_name_counts.get(tn, 0) + 1

            for item in raw_tables:
                sch = str(item.get("src_schema") or def_schema).strip()
                tbl = str(item.get("src_table") or "").strip()
                if not tbl:
                    raise ValueError("表名不能为空")
                where_raw = str(item.get("where_sql") or "").strip()
                rendered_where = validate_export_where_clause(where_raw, variables=variables)
                row_limit = max(0, int(item.get("row_limit") or 0))
                user_maps = list(item.get("column_mappings") or [])

                meta_info = self._get_source_columns(
                    job_mode="csv_export",
                    src_conn_id=src_conn_id,
                    archive_manifest=None,
                    src_schema=sch,
                    src_table=tbl,
                )
                src_cols = list(meta_info.get("columns") or [])
                cols_out = [
                    {
                        "column_name": str(c.get("column_name") or ""),
                        "data_type": str(c.get("data_type") or "TEXT"),
                        "nullable": not bool(c.get("is_not_null", False)),
                        "is_not_null": bool(c.get("is_not_null", False)),
                        "is_primary_key": bool(c.get("is_primary_key", False)),
                        "column_comment": str(c.get("column_comment") or ""),
                    }
                    for c in src_cols
                    if str(c.get("column_name") or "").strip()
                ]
                eff_maps = user_maps or [
                    {
                        "source_column": c["column_name"],
                        "target_column": c["column_name"],
                        "keep": True,
                        "mask_rule": "none",
                    }
                    for c in cols_out
                ]
                kept_maps = [m for m in eff_maps if m.get("keep", True) and str(m.get("source_column") or "").strip()]
                if not kept_maps:
                    kept_maps = [
                        {"source_column": c["column_name"], "target_column": c["column_name"], "keep": True, "mask_rule": "none"}
                        for c in cols_out
                    ]
                sel_exprs, eff_headers = build_select_expressions(
                    kept_maps,
                    [],
                    src_dt,
                    lambda expr: render_sql_variables(expr, variables),
                )
                src_adapter = get_protocol_adapter(src_dt)
                sample_sql = src_adapter.build_select_sql(sch, tbl, sel_exprs, rendered_where)
                eff_sample_cap = min(sample_limit, row_limit) if row_limit > 0 else sample_limit
                _, sample_rows, truncated = self._probe_readonly_sql_sample(
                    src_conn_id, src_dt, sample_sql, limit=eff_sample_cap
                )
                tf = compile_row_transformer(kept_maps, salt=mask_salt, always_clean_nul=True)
                if tf is not None:
                    sample_rows = [tf(r) for r in sample_rows]

                if not truncated:
                    est_rows = len(sample_rows)
                else:
                    est_rows = self._estimate_export_table_rows(src_conn_id, src_dt, sch, tbl, rendered_where)
                    if est_rows <= 0:
                        est_rows = len(sample_rows)
                if row_limit > 0:
                    est_rows = min(est_rows, row_limit)
                avg_row_b = (
                    max(16, int(sum(sum(len(str(v or "")) + 2 for v in r) for r in sample_rows) / max(1, len(sample_rows))))
                    if sample_rows
                    else max(32, len(eff_headers) * 14)
                )
                est_bytes = est_rows * avg_row_b
                multi_dup = tbl_name_counts.get(tbl.lower(), 0) > 1
                out_fname = str(item.get("output_filename") or "").strip()
                sug_name = out_fname or build_suggested_export_filename(
                    sch,
                    tbl,
                    template=exp_opts["filename_template"],
                    compression=exp_opts["compression"],
                    variables=variables,
                    multi_schema_dup=multi_dup,
                )
                route = analyze_csv_export_route(
                    src_profile=src_prof,
                    export_opts=exp_opts,
                    column_mappings=kept_maps,
                    sidecar_status=sidecar,
                )
                results.append(
                    {
                        "table_key": f"{sch}.{tbl}" if sch else tbl,
                        "src_schema": sch,
                        "src_table": tbl,
                        "source_sql": "",
                        "columns": cols_out,
                        "sample_headers": eff_headers,
                        "sample_rows": [[self._json_safe_cell(v) for v in r] for r in sample_rows],
                        "estimated_rows": est_rows,
                        "estimated_bytes": est_bytes,
                        "suggested_filename": sug_name,
                        "route": route,
                    }
                )

        resp: Dict[str, Any] = {
            "ok": True,
            "src_db_type": src_dt,
            "source_mode": source_mode,
            "sidecar_available": bool(sidecar.get("available")),
            "tables": results,
        }
        if len(results) == 1:
            r0 = results[0]
            resp.update(
                {
                    "columns": r0["columns"],
                    "sample_headers": r0["sample_headers"],
                    "sample_rows": r0["sample_rows"],
                    "estimated_rows": r0["estimated_rows"],
                    "estimated_bytes": r0["estimated_bytes"],
                    "suggested_filename": r0["suggested_filename"],
                    "route": r0["route"],
                }
            )
        return resp

    def _load_internal_export_files(self, *, job_id: str = "", receipt_id: str = "") -> Tuple[str, List[Dict[str, Any]]]:
        """仅限服务端内部使用：按 job_id 或 receipt_id 读取未脱敏的真实导出文件索引（严禁直接返回给客户端）."""
        jid = str(job_id or "").strip()
        if not jid and receipt_id:
            rcp = get_receipt(self.ctx.store, str(receipt_id).strip())
            if rcp:
                jid = str(rcp.get("job_id") or "").strip()
        if not jid:
            raise ValueError("缺少有效的 job_id 或 receipt_id")
        with self.ctx.store.module_db(scope="private") as conn:
            row = conn.execute(
                "SELECT job_id, export_files_internal_json FROM plg_data_migrator_jobs WHERE job_id = ?",
                (jid,),
            ).fetchone()
        if not row:
            # 容错：若传入的 job_id 实际是 receipt_id
            rcp = get_receipt(self.ctx.store, jid)
            if rcp and rcp.get("job_id"):
                jid = str(rcp["job_id"])
                with self.ctx.store.module_db(scope="private") as conn:
                    row = conn.execute(
                        "SELECT job_id, export_files_internal_json FROM plg_data_migrator_jobs WHERE job_id = ?",
                        (jid,),
                    ).fetchone()
        if not row:
            raise FileNotFoundError(f"未找到导出任务记录: {jid}")
        try:
            items = json.loads(row["export_files_internal_json"] or "[]")
        except Exception:
            items = []
        return str(row["job_id"]), [dict(x) for x in items if isinstance(x, dict)]

    def reveal_csv_export_output(self, *, job_id: str = "", receipt_id: str = "", file_index: int = 0) -> Dict[str, Any]:
        """在系统 Finder / 资源管理器中打开已记录的本地导出产物（严禁接收客户端任意路径）."""
        _, files = self._load_internal_export_files(job_id=job_id, receipt_id=receipt_id)
        if not files:
            raise ValueError("该任务暂无可定位的导出文件")
        idx = max(0, int(file_index or 0))
        if idx >= len(files):
            idx = 0
        target = files[idx]
        if str(target.get("output_mode") or "") != "local":
            raise PermissionError("浏览器下载模式的产物存放于托管区，请直接点击「下载 CSV」获取")
        return reveal_local_path_in_os(self.ctx.store, str(target.get("abs_path") or ""))

    def open_csv_export_download(
        self,
        job_or_receipt_id: str,
        *,
        part: Optional[int] = None,
    ) -> Tuple[Any, str, str, Dict[str, str]]:
        jid, files = self._load_internal_export_files(job_id=job_or_receipt_id)
        return build_export_download_stream(files, part=part, job_id=jid)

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
                        "partition_keys": list(tbl.get("partition_keys") or []),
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
        raw_part_keys = [str(k).strip() for k in (meta_dict.get("partition_keys") or []) if str(k).strip()]
        if not raw_part_keys and (meta_dict.get("raw_ddl") or meta_dict.get("partition_clause")):
            raw_part_keys, _ = parse_inceptor_partition_info(
                str(meta_dict.get("raw_ddl") or ""),
                raw_part_keys,
                partition_clause=str(meta_dict.get("partition_clause") or ""),
            )
        return {
            "columns": cols,
            "primary_keys": pks,
            "distribute_keys": list(meta_dict.get("distribute_keys") or []),
            "partition_keys": raw_part_keys,
            "archive_table_meta": None,
        }

    @staticmethod
    def _normalize_csv_export_tables(req: Dict[str, Any]) -> List[Dict[str, Any]]:
        raw_tables = [dict(t) for t in (req.get("tables") or []) if isinstance(t, dict)]
        top_sql = str(req.get("source_sql") or "").strip()
        src_mode = str(req.get("source_mode") or "").strip().lower()
        if top_sql:
            if not raw_tables:
                raw_tables = [{"src_schema": "", "src_table": "custom_sql", "source_sql": top_sql}]
            elif len(raw_tables) == 1 and not str(raw_tables[0].get("source_sql") or "").strip():
                if src_mode == "sql" or not str(raw_tables[0].get("src_table") or "").strip():
                    raw_tables[0]["source_sql"] = top_sql
                    if not str(raw_tables[0].get("src_table") or "").strip():
                        raw_tables[0]["src_table"] = "custom_sql"
        return raw_tables

    def _preflight_csv_export(
        self,
        req: Dict[str, Any],
        *,
        diag_tracer: Optional[JobDiagnosticTracer] = None,
    ) -> Dict[str, Any]:
        pf_t0 = time.perf_counter()
        src_conn_id = str(req.get("src_conn_id") or "").strip()
        if not src_conn_id:
            raise ValueError("CSV 导出模式必须选择源数据库连接")
        src_prof = self.ctx.connection_hub.require_profile(src_conn_id)
        src_db_type = normalize_dialect(getattr(src_prof, "db_type", "SQLITE"))
        def_schema = str(getattr(src_prof, "default_schema", "") or ("main" if src_db_type == "SQLITE" else "public"))
        perf_preset = str(req.get("perf_preset") or "balanced").strip().lower()
        variables = dict(req.get("variables") or {})
        advanced = dict(req.get("advanced") or {})
        base_exp_opts = normalize_export_options(
            req.get("csv_export_options") or advanced.get("csv_export_options") or {}
        )
        raw_tables = self._normalize_csv_export_tables(req)
        if not raw_tables:
            raise ValueError("请至少选择 1 张待导出的表或输入只读 SELECT SQL")

        sidecar = probe_sidecar_status(self.ctx.store)
        perf_cfg = resolve_perf_config(perf_preset, advanced)

        tbl_name_counts: Dict[str, int] = {}
        for sp in raw_tables:
            tn = str(sp.get("src_table") or "").strip().lower()
            if tn:
                tbl_name_counts[tn] = tbl_name_counts.get(tn, 0) + 1

        def _plan_export_item(spec: Dict[str, Any]) -> Dict[str, Any]:
            eff_exp_opts = normalize_export_options({**base_exp_opts, **dict(spec.get("csv_export_options") or {})})
            source_sql_raw = str(spec.get("source_sql") or "").strip()
            row_limit = max(0, int(spec.get("row_limit") or 0))
            user_maps = list(spec.get("column_mappings") or [])

            if source_sql_raw:
                clean_sql = validate_readonly_export_sql(source_sql_raw, db_type=src_db_type, variables=variables)
                src_schema = ""
                src_table = str(spec.get("src_table") or "custom_sql").strip() or "custom_sql"
                where_sql = ""
                src_cols: List[Dict[str, Any]] = []
                src_part_keys_exp: List[str] = []
                est_rows = 0
                if user_maps:
                    src_cols = [
                        {
                            "column_name": str(m.get("source_column") or ""),
                            "data_type": str(m.get("source_type") or "TEXT"),
                            "is_not_null": bool(m.get("is_not_null", False)),
                            "is_primary_key": bool(m.get("is_primary_key", False)),
                        }
                        for m in user_maps
                        if str(m.get("source_column") or "").strip()
                    ]
                else:
                    try:
                        probed_cols, probed_rows, truncated = self._probe_readonly_sql_sample(
                            src_conn_id, src_db_type, clean_sql, limit=10
                        )
                        src_cols = probed_cols
                        if not truncated:
                            est_rows = len(probed_rows)
                    except Exception:
                        src_cols = []
            else:
                src_schema = str(spec.get("src_schema") or def_schema).strip()
                src_table = str(spec.get("src_table") or "").strip()
                if not src_table:
                    raise ValueError("导出表名不能为空")
                where_sql = str(spec.get("where_sql") or "").strip()
                rendered_where = validate_export_where_clause(where_sql, variables=variables)
                meta_info = self._get_source_columns(
                    job_mode="csv_export",
                    src_conn_id=src_conn_id,
                    archive_manifest=None,
                    src_schema=src_schema,
                    src_table=src_table,
                )
                src_cols = list(meta_info.get("columns") or [])
                src_part_keys_exp = list(meta_info.get("partition_keys") or [])
                est_rows = self._estimate_export_table_rows(src_conn_id, src_db_type, src_schema, src_table, rendered_where)

            # 保留用户在第 2 步拖拽/上下调整后的列顺序、别名与脱敏规则
            src_col_by_low = {
                str(c.get("column_name") or "").lower(): c
                for c in src_cols
                if str(c.get("column_name") or "").strip()
            }
            mappings: List[Dict[str, Any]] = []
            seen_low: set[str] = set()
            mask_cnt = 0
            if user_maps:
                for um in user_maps:
                    sc = str(um.get("source_column") or "").strip()
                    if not sc:
                        continue
                    sc_low = sc.lower()
                    if sc_low in seen_low:
                        continue
                    seen_low.add(sc_low)
                    c_meta = src_col_by_low.get(sc_low) or {}
                    keep = bool(um.get("keep", True))
                    tc = str(um.get("target_column") or sc).strip() or sc
                    mrule = str(um.get("mask_rule") or "none").strip() or "none"
                    if keep and mrule != "none":
                        mask_cnt += 1
                    mappings.append(
                        {
                            "source_column": str(c_meta.get("column_name") or sc),
                            "source_type": str(c_meta.get("data_type") or um.get("source_type") or "TEXT"),
                            "source_comment": str(c_meta.get("column_comment") or ""),
                            "target_column": tc,
                            "target_type": str(c_meta.get("data_type") or "TEXT"),
                            "is_not_null": bool(c_meta.get("is_not_null", False)),
                            "is_primary_key": bool(c_meta.get("is_primary_key", False)),
                            "keep": keep,
                            "mask_rule": mrule,
                            "source_expr": "",
                            "transform_hint": "",
                            "compare_ignored": False,
                            "match_reason": "",
                            "diag_level": "lossless",
                            "diag_note": "",
                            "is_financial_decimal": False,
                        }
                    )
                for c in src_cols:
                    cname = str(c.get("column_name") or "").strip()
                    if not cname or cname.lower() in seen_low:
                        continue
                    seen_low.add(cname.lower())
                    mappings.append(
                        {
                            "source_column": cname,
                            "source_type": str(c.get("data_type") or "TEXT"),
                            "source_comment": str(c.get("column_comment") or ""),
                            "target_column": cname,
                            "target_type": str(c.get("data_type") or "TEXT"),
                            "is_not_null": bool(c.get("is_not_null", False)),
                            "is_primary_key": bool(c.get("is_primary_key", False)),
                            "keep": False,
                            "mask_rule": "none",
                            "source_expr": "",
                            "transform_hint": "",
                            "compare_ignored": False,
                            "match_reason": "",
                            "diag_level": "lossless",
                            "diag_note": "",
                            "is_financial_decimal": False,
                        }
                    )
            else:
                for c in src_cols:
                    cname = str(c.get("column_name") or "").strip()
                    if not cname:
                        continue
                    mappings.append(
                        {
                            "source_column": cname,
                            "source_type": str(c.get("data_type") or "TEXT"),
                            "source_comment": str(c.get("column_comment") or ""),
                            "target_column": cname,
                            "target_type": str(c.get("data_type") or "TEXT"),
                            "is_not_null": bool(c.get("is_not_null", False)),
                            "is_primary_key": bool(c.get("is_primary_key", False)),
                            "keep": True,
                            "mask_rule": "none",
                            "source_expr": "",
                            "transform_hint": "",
                            "compare_ignored": False,
                            "match_reason": "",
                            "diag_level": "lossless",
                            "diag_note": "",
                            "is_financial_decimal": False,
                        }
                    )

            highway = select_adaptive_highway(
                job_mode="csv_export",
                src_profile=src_prof,
                tgt_profile=None,
                column_mappings=mappings,
                rust_sidecar_ready=sidecar_supports_csv_export(sidecar),
                csv_export_options=eff_exp_opts,
                sidecar_status=sidecar,
            )

            # 分片规划：custom SQL / row_limit / SQLite / 非 Inceptor 单流；Inceptor 无 row_limit 时支持原生分片并发拉取
            if source_sql_raw:
                shard_plan = {
                    "strategy_used": "custom_sql_stream",
                    "strategy_label": "只读 SQL 单流导出",
                    "estimated_rows": min(est_rows, row_limit) if (row_limit > 0 and est_rows > 0) else est_rows,
                    "shards": [{"shard_idx": 0, "label": "自定义 SQL", "predicate_sql": ""}],
                }
            elif row_limit > 0 or src_db_type != "INCEPTOR":
                rend_w = render_sql_variables(where_sql, variables) if where_sql else ""
                shard_plan = {
                    "strategy_used": "csv_export_stream",
                    "strategy_label": "COPY TO STDOUT 直出" if src_db_type in ("DWS", "PGSQL", "KINGBASE") else "单流顺序导出",
                    "estimated_rows": min(est_rows, row_limit) if (row_limit > 0 and est_rows > 0) else est_rows,
                    "shards": [{"shard_idx": 0, "label": f"{src_schema}.{src_table}", "predicate_sql": rend_w}],
                }
            else:
                try:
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
                except Exception:
                    rend_w = render_sql_variables(where_sql, variables) if where_sql else ""
                    shard_plan = {
                        "strategy_used": "csv_export_stream",
                        "strategy_label": "Inceptor 列式流导出",
                        "estimated_rows": est_rows,
                        "shards": [{"shard_idx": 0, "label": f"{src_schema}.{src_table}", "predicate_sql": rend_w}],
                    }

            multi_dup = tbl_name_counts.get(src_table.lower(), 0) > 1
            raw_fname = str(spec.get("output_filename") or "").strip()
            out_fname = raw_fname or build_suggested_export_filename(
                src_schema,
                src_table,
                template=eff_exp_opts["filename_template"],
                compression=eff_exp_opts["compression"],
                variables=variables,
                is_sql=bool(source_sql_raw),
                multi_schema_dup=multi_dup,
            )
            kept_cnt = sum(1 for m in mappings if m.get("keep", True))
            final_est = int(shard_plan.get("estimated_rows") or est_rows or 0)
            if row_limit > 0 and final_est > 0:
                final_est = min(final_est, row_limit)
            tkey = "custom_sql" if source_sql_raw else (f"{src_schema}.{src_table}" if src_schema else src_table)

            return {
                "table_key": tkey,
                "src_db_type": src_db_type,
                "tgt_db_type": "CSV",
                "src_schema": src_schema,
                "src_table": src_table,
                "tgt_schema": "",
                "tgt_table": out_fname,
                "source_sql": source_sql_raw,
                "row_limit": row_limit,
                "output_filename": out_fname,
                "csv_export_options": {
                    **eff_exp_opts,
                    "output_path": "" if eff_exp_opts["output_mode"] == "managed" else eff_exp_opts["output_path"],
                },
                "target_exists": False,
                "target_columns": [],
                "target_write_columns": [],
                "target_primary_keys": [],
                "target_unique_keys": [],
                "target_partition_keys": [],
                "target_partition_mode": "none",
                "src_partition_keys": src_part_keys_exp,
                "upsert_conflict_mode": "update",
                "physical_key_matched": False,
                "logical_key_merge": False,
                "empty_delete_blocked": False,
                "empty_upsert_key_blocked": False,
                "missing_required_target_cols": [],
                "missing_required_count": 0,
                "skipped_multi_source_columns": [],
                "mapping_source": "csv_export",
                "compare_table_key": "",
                "compare_link_id": "",
                "compare_reversed": False,
                "compare_candidates": [],
                "write_mode": eff_exp_opts["overwrite_policy"],
                "where_sql": where_sql,
                "delete_where_sql": "",
                "tgt_where_sql": "",
                "shard_strategy": str(spec.get("shard_strategy") or "auto"),
                "shard_column": str(spec.get("shard_column") or ""),
                "shard_count": int(spec.get("shard_count") or 0),
                "custom_predicates": list(spec.get("custom_predicates") or []),
                "key_columns": [],
                "column_mappings": mappings,
                "derived_columns": [],
                "reconcile_columns": [],
                "auto_create_target": False,
                "create_ddl": "",
                "highway": highway,
                "shard_strategy_used": shard_plan["strategy_used"],
                "shard_strategy_label": shard_plan["strategy_label"],
                "shards": shard_plan["shards"],
                "estimated_rows": final_est,
                "estimated_bytes": final_est * max(24, kept_cnt * 14),
                "kept_col_count": kept_cnt,
                "warn_count": 0,
                "confirm_count": 0,
                "mask_count": mask_cnt,
                "expr_count": 0,
                "csv_path": "",
                "csv_options": {},
                "csv_info": None,
                "csv_zero_parse": bool(highway.get("zero_parse", False)),
            }

        if len(raw_tables) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(raw_tables))) as pool:
                planned_tables = list(pool.map(_plan_export_item, raw_tables))
        else:
            planned_tables = [_plan_export_item(raw_tables[0])]

        total_est_rows = sum(int(t.get("estimated_rows") or 0) for t in planned_tables)
        total_shards = sum(len(t.get("shards") or []) for t in planned_tables)
        if diag_tracer is not None and diag_tracer.enabled:
            diag_tracer.record_op(
                "INFO",
                "preflight",
                "preflight_total",
                f"CSV 导出体检完成：{len(planned_tables)} 项 · {total_shards} 片 · 预估 {total_est_rows:,} 行",
                duration_ms=int((time.perf_counter() - pf_t0) * 1000),
                rows=total_est_rows,
            )

        src_fp = get_endpoint_fingerprint(src_prof)
        fingerprint = compute_job_fingerprint(
            job_mode="csv_export",
            src_fp=src_fp,
            tgt_fp="",
            archive_path="",
            write_mode=base_exp_opts["overwrite_policy"],
            table_plans=planned_tables,
        )
        out_label = (
            "浏览器下载 (CSV)"
            if base_exp_opts["output_mode"] == "managed"
            else (os.path.basename(base_exp_opts["output_path"].rstrip("/\\")) or "本机目录")
        )
        safe_opts = {
            **base_exp_opts,
            "output_path": "" if base_exp_opts["output_mode"] == "managed" else base_exp_opts["output_path"],
        }
        return {
            "ok": True,
            "job_mode": "csv_export",
            "src_db_type": src_db_type,
            "tgt_db_type": "CSV",
            "source_summary": get_profile_summary(src_prof),
            "target_summary": {"name": out_label, "db_type": "CSV"},
            "target_guard": None,
            "perf_config": perf_cfg,
            "sidecar_available": sidecar_supports_csv_export(sidecar),
            "csv_export_options": safe_opts,
            "fingerprint": fingerprint,
            "resumable_job_id": "",
            "total_estimated_rows": total_est_rows,
            "total_shards": total_shards,
            "tables": planned_tables,
        }

    def preflight(self, req: Dict[str, Any], *, diag_tracer: Optional[JobDiagnosticTracer] = None) -> Dict[str, Any]:
        pf_t0 = time.perf_counter()
        job_mode = str(req.get("job_mode") or "db2db").strip().lower()
        if job_mode == "csv_export":
            return self._preflight_csv_export(req, diag_tracer=diag_tracer)
        src_conn_id = str(req.get("src_conn_id") or "").strip()
        tgt_conn_id = str(req.get("tgt_conn_id") or "").strip()
        archive_path = str(req.get("archive_path") or "").strip()
        archive_comp = str(req.get("archive_compression") or "gzip").strip().lower()
        write_mode = str(req.get("write_mode") or "append").strip().lower()
        perf_preset = str(req.get("perf_preset") or "balanced").strip().lower()
        variables = dict(req.get("variables") or {})
        advanced = dict(req.get("advanced") or {})
        raw_tables = list(req.get("tables") or [])

        src_prof = (
            self.ctx.connection_hub.require_profile(src_conn_id)
            if job_mode not in ("restore", "csv_import") and src_conn_id
            else None
        )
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
            raise ValueError(
                "请先选择至少 1 个待导入的本地 CSV 文件" if job_mode == "csv_import" else "请至少选择 1 张需要迁移或归档的表"
            )

        src_db_type = (
            "CSV"
            if job_mode == "csv_import"
            else (
                normalize_dialect(archive_info.get("source_db_type", "SQLITE"))
                if job_mode == "restore" and archive_info
                else normalize_dialect(getattr(src_prof, "db_type", "SQLITE"))
            )
        )
        tgt_db_type = (
            src_db_type
            if job_mode == "export"
            else normalize_dialect(getattr(tgt_prof, "db_type", "SQLITE"))
        )

        sidecar = probe_sidecar_status(self.ctx.store)
        perf_cfg = resolve_perf_config(perf_preset, advanced)
        tgt_guard = get_connection_guard(self.ctx.store, tgt_conn_id) if tgt_conn_id and job_mode != "export" else None
        recreate_inherit_keys = bool(advanced.get("recreate_inherit_keys", True))
        allow_empty_delete = bool(advanced.get("allow_empty_delete", False))

        def _suggest_required_default_expr(col_name: str, col_type: str) -> str:
            low = str(col_name or "").lower()
            if any(tok in low for tok in ("dt", "date", "batch", "biz_date", "etl_dt")):
                return "'${biz_date}'"
            canon = to_canonical_type(col_type)
            if canon["kind"] in ("int8", "int16", "int32", "int64", "decimal", "float64"):
                return "0"
            if canon["kind"] == "bool":
                return "FALSE"
            return "''"

        def _plan_one_table(spec: Dict[str, Any]) -> Dict[str, Any]:
            csv_info: Optional[Dict[str, Any]] = None
            raw_csv_opts = dict(spec.get("csv_options") or {})
            csv_path = str(spec.get("csv_path") or raw_csv_opts.get("file_path") or "").strip()
            if job_mode == "csv_import":
                if not csv_path:
                    raise ValueError("CSV 导入模式必须提供有效的本地 CSV 文件路径")
                csv_info = inspect_csv_file(
                    self.ctx.store,
                    csv_path,
                    encoding=str(raw_csv_opts.get("encoding") or "auto"),
                    delimiter=str(raw_csv_opts.get("delimiter") or "auto"),
                    quote_char=str(raw_csv_opts.get("quote_char") if raw_csv_opts.get("quote_char") is not None else '"'),
                    escape_char=str(raw_csv_opts.get("escape_char") or ""),
                    has_header=raw_csv_opts.get("has_header"),
                    skip_rows=int(raw_csv_opts.get("skip_rows") or 0),
                    null_values=raw_csv_opts.get("null_values"),
                    empty_as_null=bool(raw_csv_opts.get("empty_as_null", True)),
                    trim_whitespace=bool(raw_csv_opts.get("trim_whitespace", False)),
                    compression=str(raw_csv_opts.get("compression") or "auto"),
                )
                src_schema = "csv"
                src_table = str(csv_info.get("display_name") or spec.get("src_table") or "import.csv").strip()
            else:
                src_schema = str(spec.get("src_schema") or (getattr(src_prof, "default_schema", "") if src_prof else "") or "main").strip()
                src_table = str(spec.get("src_table") or "").strip()
            raw_tgt_schema = str(spec.get("tgt_schema") or "").strip()
            raw_tgt_table = str(spec.get("tgt_table") or "").strip()
            eff_write_mode = str(spec.get("write_mode") or write_mode).strip().lower()
            raw_mapping_source = str(spec.get("mapping_source") or "").strip().lower()
            compare_table_key = str(spec.get("compare_table_key") or "").strip()
            compare_link_id = str(spec.get("compare_link_id") or "").strip()
            compare_reversed = bool(spec.get("compare_reversed", False))
            user_col_maps = list(spec.get("column_mappings") or [])

            # 1) 静默检索「数据对比」映射候选，并在未手工锁定映射时自动套用
            compare_candidates: List[Dict[str, Any]] = []
            compare_loaded: Optional[Dict[str, Any]] = None
            skipped_multi_source: List[Dict[str, str]] = []
            if job_mode == "db2db":
                try:
                    compare_candidates = find_matching_compare_pairs(
                        self.ctx,
                        src_conn_id=src_conn_id,
                        tgt_conn_id=tgt_conn_id,
                        src_schema=src_schema,
                        src_table=src_table,
                    )
                except Exception:
                    compare_candidates = []

                if compare_table_key and not user_col_maps and raw_mapping_source != "manual":
                    compare_loaded = build_table_spec_from_compare_pair(
                        self.ctx,
                        compare_table_key,
                        reversed_direction=compare_reversed,
                        src_conn_id=src_conn_id,
                        tgt_conn_id=tgt_conn_id,
                    )
                elif (
                    not compare_table_key
                    and not user_col_maps
                    and raw_mapping_source not in ("manual", "target_smart")
                    and compare_candidates
                ):
                    top_cand = compare_candidates[0]
                    cand_tgt = str(
                        top_cand.get("source_table") if top_cand.get("reversed") else top_cand.get("target_table")
                    ).strip()
                    same_as_default_tgt = (
                        not raw_tgt_table
                        or (raw_tgt_table.lower() == src_table.lower() and src_conn_id != tgt_conn_id)
                        or (cand_tgt and raw_tgt_table.lower() == cand_tgt.lower())
                    )
                    if same_as_default_tgt:
                        compare_loaded = build_table_spec_from_compare_pair(
                            self.ctx,
                            str(top_cand.get("std_table_key") or ""),
                            reversed_direction=bool(top_cand.get("reversed")),
                            src_conn_id=src_conn_id,
                            tgt_conn_id=tgt_conn_id,
                        )

            compare_spec = compare_loaded["table_spec"] if compare_loaded else None
            if compare_spec:
                compare_table_key = str(compare_spec.get("compare_table_key") or compare_table_key)
                compare_link_id = str(compare_spec.get("compare_link_id") or compare_link_id)
                compare_reversed = bool(compare_spec.get("compare_reversed", compare_reversed))
                skipped_multi_source = list(compare_spec.get("skipped_multi_source_columns") or [])
                if not raw_mapping_source:
                    raw_mapping_source = str(compare_spec.get("mapping_source") or "compare")
            elif compare_table_key and job_mode == "db2db":
                # 即使请求已自带列映射（如从数据对比导入或编辑方案），仍轻量补齐多源副表跳过提示
                try:
                    aux_loaded = build_table_spec_from_compare_pair(
                        self.ctx,
                        compare_table_key,
                        reversed_direction=compare_reversed,
                        src_conn_id=src_conn_id,
                        tgt_conn_id=tgt_conn_id,
                    )
                    if aux_loaded:
                        skipped_multi_source = list(aux_loaded["table_spec"].get("skipped_multi_source_columns") or [])
                except Exception:
                    pass

            tgt_schema = (
                raw_tgt_schema
                or (str(compare_spec.get("tgt_schema") or "").strip() if compare_spec else "")
                or (getattr(tgt_prof, "default_schema", "") if tgt_prof else src_schema)
                or "main"
            ).strip()
            tgt_table = (
                (str(compare_spec.get("tgt_table") or "").strip() if (compare_spec and (not raw_tgt_table or raw_tgt_table.lower() == src_table.lower())) else raw_tgt_table)
                or (str(compare_spec.get("tgt_table") or "").strip() if compare_spec else "")
                or (str(csv_info.get("suggested_table_name") or "").strip() if csv_info else "")
                or src_table
            ).strip()

            where_sql = str(spec.get("where_sql") or (compare_spec.get("where_sql") if compare_spec else "") or "").strip()
            raw_tgt_where = str(
                spec.get("tgt_where_sql")
                or spec.get("delete_where_sql")
                or (compare_spec.get("tgt_where_sql") if compare_spec else "")
                or ""
            ).strip()

            # 2) 探测源表与目标表真实元数据
            meta_t0 = time.perf_counter()
            if job_mode == "csv_import" and csv_info is not None:
                meta_info = {
                    "columns": list(csv_info.get("columns") or []),
                    "primary_keys": [],
                    "distribute_keys": [],
                    "partition_keys": [],
                    "archive_table_meta": None,
                }
            else:
                meta_info = self._get_source_columns(
                    job_mode=job_mode,
                    src_conn_id=src_conn_id,
                    archive_manifest=archive_info,
                    src_schema=src_schema,
                    src_table=src_table,
                )
            src_cols = meta_info["columns"]

            tgt_meta: Dict[str, Any] = {
                "exists": False,
                "columns": [],
                "primary_keys": [],
                "unique_keys": [],
                "distribute_keys": [],
                "partition_keys": [],
                "partition_mode": "none",
                "raw_ddl": "",
            }
            if job_mode != "export" and tgt_conn_id and tgt_table:
                tgt_meta = try_get_table_metadata(self.ctx, tgt_conn_id, tgt_schema, tgt_table)
            if diag_tracer is not None and diag_tracer.enabled:
                diag_tracer.record_op(
                    "INFO",
                    "preflight",
                    "preflight_metadata",
                    f"元数据探查完成：源 {len(src_cols)} 列 / 目标存在={bool(tgt_meta.get('exists'))} ({len(tgt_meta.get('columns') or [])} 列)",
                    table_key=f"{src_schema}.{src_table}",
                    duration_ms=int((time.perf_counter() - meta_t0) * 1000),
                )

            target_exists = bool(tgt_meta.get("exists"))
            use_existing_target_schema = target_exists and eff_write_mode != "recreate"
            tgt_cols_meta = list(tgt_meta.get("columns") or [])
            tgt_part_mode = str(tgt_meta.get("partition_mode") or "none").strip().lower()
            tgt_single_part_keys = (
                [str(k).strip() for k in (tgt_meta.get("partition_keys") or []) if str(k).strip()]
                if (use_existing_target_schema and tgt_db_type == "INCEPTOR" and tgt_part_mode == "single_value")
                else []
            )
            tgt_required_part_set = (
                {str(k).strip().lower() for k in (tgt_meta.get("partition_keys") or []) if str(k).strip()}
                if (use_existing_target_schema and tgt_db_type == "INCEPTOR" and tgt_part_mode in ("single_value", "range"))
                else set()
            )
            tgt_col_by_lower = {
                str(tc.get("column_name") or "").strip().lower(): tc
                for tc in tgt_cols_meta
                if str(tc.get("column_name") or "").strip()
            }

            raw_auto_create = spec.get("auto_create_target")
            eff_auto_create = (not target_exists) if raw_auto_create is None else bool(raw_auto_create)
            if eff_write_mode == "recreate":
                eff_auto_create = True

            # 3) 确定列映射来源（用户显式 > 数据对比 > 已存在目标表本地智能配对 > 同名建表推导）
            eff_mapping_source = raw_mapping_source
            seed_col_maps = user_col_maps
            if not seed_col_maps and compare_spec and compare_spec.get("column_mappings"):
                seed_col_maps = list(compare_spec["column_mappings"])
                if not eff_mapping_source:
                    eff_mapping_source = "compare_reverse" if compare_reversed else "compare"
            elif not seed_col_maps and job_mode == "csv_import" and use_existing_target_schema:
                csv_match_mode = "positional" if raw_mapping_source == "csv_positional" else "smart"
                seed_col_maps = smart_match_csv_columns(src_cols, tgt_cols_meta, mode=csv_match_mode)
                if not eff_mapping_source:
                    eff_mapping_source = "csv_positional" if csv_match_mode == "positional" else "csv_smart"
            elif not seed_col_maps and use_existing_target_schema and src_conn_id and tgt_conn_id:
                seed_col_maps = smart_match_columns(
                    self.ctx,
                    src_conn_id=src_conn_id,
                    src_schema=src_schema,
                    src_table=src_table,
                    src_columns=src_cols,
                    tgt_conn_id=tgt_conn_id,
                    tgt_schema=tgt_schema,
                    tgt_table=tgt_table,
                    tgt_columns=tgt_cols_meta,
                )
                if not eff_mapping_source:
                    eff_mapping_source = "target_smart"
            elif not eff_mapping_source:
                eff_mapping_source = "auto_same_name"

            existing_map = {
                str(c.get("source_column") or "").lower(): c
                for c in seed_col_maps
                if c.get("source_column")
            }
            strict_subset = bool(existing_map) and (
                use_existing_target_schema
                or eff_mapping_source in ("compare", "compare_reverse", "target_smart", "csv_smart", "csv_positional")
            )

            mappings: List[Dict[str, Any]] = []
            warn_cnt = 0
            confirm_cnt = 0
            mask_cnt = 0
            expr_cnt = 0
            auto_reconcile_cols: List[str] = []

            for c in src_cols:
                cname = str(c.get("column_name") or "")
                ctype = str(c.get("data_type") or "TEXT")
                user_c = existing_map.get(cname.lower())

                if user_c is not None:
                    keep = bool(user_c.get("keep", True))
                    tgt_col_name = str(user_c.get("target_column") or ("" if not keep else cname)).strip()
                    mask_rule = str(user_c.get("mask_rule") or "none").strip()
                    source_expr = str(user_c.get("source_expr") or "").strip()
                    transform_hint = str(user_c.get("transform_hint") or "").strip()
                    compare_ignored = bool(user_c.get("compare_ignored", False))
                    match_reason = str(user_c.get("match_reason") or "").strip()
                elif strict_subset:
                    keep = False
                    tgt_col_name = ""
                    mask_rule = "none"
                    source_expr = ""
                    transform_hint = ""
                    compare_ignored = False
                    match_reason = "未配对"
                else:
                    keep = True
                    tgt_col_name = cname
                    mask_rule = "none"
                    source_expr = ""
                    transform_hint = ""
                    compare_ignored = False
                    match_reason = "同名推导"

                target_col_missing = False
                suggested_expr = ""
                coercion = ""

                if use_existing_target_schema:
                    t_meta = tgt_col_by_lower.get(tgt_col_name.lower()) if tgt_col_name else None
                    if t_meta is not None:
                        tgt_col_name = str(t_meta.get("column_name") or tgt_col_name)
                        tgt_col_type = str(t_meta.get("data_type") or "TEXT")
                        diag = diagnose_existing_target_column(
                            ctype,
                            tgt_col_type,
                            "PGSQL" if src_db_type == "CSV" else src_db_type,
                            tgt_db_type,
                            src_col=cname,
                        )
                        diag_level = diag["diag_level"]
                        diag_note = diag["diag_note"]
                        is_fin_dec = bool(diag["is_financial_decimal"])
                        suggested_expr = "" if job_mode == "csv_import" else str(diag.get("suggested_expr") or "")
                        coercion = "" if (source_expr or job_mode == "csv_import") else str(diag.get("coercion") or "")
                    elif keep and tgt_col_name:
                        target_col_missing = True
                        mapped_fb = map_column_type(ctype, src_db_type, tgt_db_type)
                        tgt_col_type = str(user_c.get("target_type") or mapped_fb["target_type"]) if user_c else mapped_fb["target_type"]
                        diag_level = "manual_confirm"
                        diag_note = f"已存在目标表缺少列 [{tgt_col_name}]，请重新绑定目标列或取消勾选"
                        is_fin_dec = bool(mapped_fb["is_financial_decimal"])
                    else:
                        tgt_col_type = ""
                        diag_level = "lossless"
                        diag_note = "未参与同步"
                        is_fin_dec = False
                else:
                    mapped = map_column_type(ctype, src_db_type, tgt_db_type)
                    tgt_col_type = (
                        str(user_c.get("target_type") or mapped["target_type"])
                        if user_c
                        else mapped["target_type"]
                    )
                    diag_level = mapped["diag_level"]
                    diag_note = mapped["diag_note"]
                    is_fin_dec = bool(mapped["is_financial_decimal"])
                    if keep:
                        validate_no_financial_downgrade(ctype, tgt_col_type)

                if keep:
                    if mask_rule != "none":
                        mask_cnt += 1
                    if source_expr:
                        expr_cnt += 1
                    if diag_level == "semantic_warn":
                        warn_cnt += 1
                    elif diag_level == "manual_confirm":
                        confirm_cnt += 1
                    if (
                        not target_col_missing
                        and not source_expr
                        and (
                            is_fin_dec
                            or any(tok in ctype.lower() for tok in ("amt", "decimal", "numeric", "real", "double", "float"))
                            or any(tok in cname.lower() for tok in ("amt", "amount", "bal", "balance", "limit"))
                        )
                    ):
                        auto_reconcile_cols.append(cname)

                mappings.append(
                    {
                        "source_column": cname,
                        "source_type": ctype,
                        "source_comment": str(c.get("column_comment") or ""),
                        "sample_values": list(c.get("sample_values") or []),
                        "target_column": tgt_col_name,
                        "target_type": tgt_col_type,
                        "is_not_null": bool(c.get("is_not_null")),
                        "is_primary_key": bool(c.get("is_primary_key")),
                        "keep": keep,
                        "mask_rule": mask_rule,
                        "source_expr": source_expr,
                        "transform_hint": transform_hint,
                        "suggested_expr": suggested_expr,
                        "coercion": coercion,
                        "compare_ignored": compare_ignored,
                        "match_reason": match_reason,
                        "target_col_missing": target_col_missing,
                        "diag_level": diag_level,
                        "diag_note": diag_note,
                        "is_financial_decimal": is_fin_dec,
                    }
                )

            derived_cols = list(spec.get("derived_columns") or [])
            src_to_tgt_kept = {
                m["source_column"].lower(): m["target_column"]
                for m in mappings
                if m.get("keep") and m.get("target_column")
            }
            kept_tgt_lookup = {
                m["target_column"].lower(): m["target_column"]
                for m in mappings
                if m.get("keep") and m.get("target_column")
            }
            for d in derived_cols:
                if d.get("keep", True) and str(d.get("target_column") or "").strip():
                    dtc = str(d["target_column"]).strip()
                    kept_tgt_lookup[dtc.lower()] = dtc

            # 4) 识别已存在目标表中未映射的 NOT NULL 无默认值列及星环单值/范围分区键（强护栏）
            missing_required_target_cols: List[Dict[str, Any]] = []
            if use_existing_target_schema:
                for tc in tgt_cols_meta:
                    tcn = str(tc.get("column_name") or "").strip()
                    if not tcn or tcn.lower() in kept_tgt_lookup:
                        continue
                    is_req_part = tcn.lower() in tgt_required_part_set
                    dflt = tc.get("column_default")
                    has_default = dflt is not None and str(dflt).strip() != ""
                    if is_req_part or (bool(tc.get("is_not_null")) and not has_default):
                        tct = str(tc.get("data_type") or "TEXT")
                        base_comm = str(tc.get("column_comment") or "").strip()
                        comm = (f"分区键（必填）· {base_comm}" if base_comm else "分区键（必填）") if is_req_part else base_comm
                        missing_required_target_cols.append(
                            {
                                "column_name": tcn,
                                "data_type": tct,
                                "is_primary_key": bool(tc.get("is_primary_key")),
                                "is_partition_key": is_req_part,
                                "column_comment": comm,
                                "suggested_expr": _suggest_required_default_expr(tcn, tct),
                            }
                        )
                if missing_required_target_cols:
                    confirm_cnt += len(missing_required_target_cols)

            # 5) 统一翻译合并主键 (key_columns) 至目标列名（修复异名列 STAGE_UPSERT）
            raw_key_candidates: List[str] = []
            if spec.get("key_columns"):
                raw_key_candidates = [str(k).strip() for k in spec["key_columns"] if str(k).strip()]
            elif compare_spec and compare_spec.get("key_columns"):
                raw_key_candidates = [str(k).strip() for k in compare_spec["key_columns"] if str(k).strip()]
            elif target_exists and tgt_meta.get("primary_keys"):
                raw_key_candidates = [str(k).strip() for k in tgt_meta["primary_keys"] if str(k).strip()]
            elif target_exists and tgt_meta.get("unique_keys"):
                first_uk = tgt_meta["unique_keys"][0]
                if isinstance(first_uk, (list, tuple)):
                    raw_key_candidates = [str(k).strip() for k in first_uk if str(k).strip()]
            else:
                raw_key_candidates = [str(k).strip() for k in meta_info["primary_keys"] if str(k).strip()]

            pks: List[str] = []
            seen_pk_lowers: set[str] = set()
            for rk in raw_key_candidates:
                rkl = rk.lower()
                resolved_k = kept_tgt_lookup.get(rkl) or src_to_tgt_kept.get(rkl) or ""
                if resolved_k and resolved_k.lower() not in seen_pk_lowers:
                    seen_pk_lowers.add(resolved_k.lower())
                    pks.append(resolved_k)

            # 同步标记目标主键状态便于前端展示
            for m in mappings:
                if m.get("keep") and m.get("target_column") and m["target_column"].lower() in seen_pk_lowers:
                    m["is_primary_key"] = True

            # 6) 双端过滤条件（源端抽取 where_sql / 目标端先删后写与轧差 delete_where_sql & tgt_where_sql）
            if raw_tgt_where:
                tgt_where_sql = raw_tgt_where
            elif where_sql:
                tgt_where_sql = translate_filter_columns(where_sql, src_to_tgt_kept)
            else:
                tgt_where_sql = ""
            delete_where_sql = str(spec.get("delete_where_sql") or tgt_where_sql or "").strip()

            # 7) 生成建表 / 临时表 DDL（已存在目标表使用真实目标列类型，保障 STAGE_UPSERT 临时表完全匹配）
            raw_conflict = str(
                spec.get("upsert_conflict_mode") or advanced.get("upsert_conflict_mode") or "update"
            ).strip().lower()
            upsert_conflict_mode = "skip" if raw_conflict == "skip" else "update"

            target_unique_keys: List[List[str]] = []
            for raw_uk in (tgt_meta.get("unique_keys") or []):
                if isinstance(raw_uk, (list, tuple)):
                    uk_cols = [str(c).strip() for c in raw_uk if str(c).strip()]
                    if uk_cols:
                        target_unique_keys.append(uk_cols)
                elif isinstance(raw_uk, str) and raw_uk.strip():
                    target_unique_keys.append([raw_uk.strip()])
                elif isinstance(raw_uk, dict):
                    uk_cols = [str(c).strip() for c in (raw_uk.get("columns") or []) if str(c).strip()]
                    if uk_cols:
                        target_unique_keys.append(uk_cols)

            ddl_cols = [
                {
                    **m,
                    "is_not_null": False if use_existing_target_schema else bool(m.get("is_not_null")),
                }
                for m in mappings
                if m.get("keep") and m.get("target_column") and not m.get("target_col_missing")
            ] + [
                {
                    "target_column": d.get("target_column"),
                    "target_type": d.get("target_type") or "VARCHAR(64)",
                    "keep": bool(d.get("keep", True)),
                    "is_not_null": False,
                }
                for d in derived_cols
                if d.get("keep", True) and d.get("target_column")
            ]
            translated_dist_keys = [
                src_to_tgt_kept.get(str(dk).lower(), kept_tgt_lookup.get(str(dk).lower(), ""))
                for dk in (tgt_meta.get("distribute_keys") if target_exists else meta_info["distribute_keys"])
            ]
            translated_dist_keys = [dk for dk in translated_dist_keys if dk]
            if use_existing_target_schema:
                ddl_pks: List[str] = []
                ddl_dist_keys = translated_dist_keys
            elif eff_write_mode == "recreate" and not recreate_inherit_keys:
                ddl_pks = []
                ddl_dist_keys = []
            else:
                ddl_pks = pks
                ddl_dist_keys = translated_dist_keys

            create_ddl = ""
            if ddl_cols:
                create_ddl = build_create_table_ddl(
                    tgt_schema,
                    tgt_table,
                    ddl_cols,
                    tgt_db_type,
                    primary_keys=ddl_pks,
                    distribute_keys=ddl_dist_keys,
                    enforce_financial_guard=(not use_existing_target_schema),
                )

            pk_set = {k.strip().lower() for k in pks if k.strip()}
            if not pk_set:
                physical_key_matched = False
            elif use_existing_target_schema:
                tgt_pk_set = {
                    str(k).strip().lower() for k in (tgt_meta.get("primary_keys") or []) if str(k).strip()
                }
                physical_key_matched = (pk_set == tgt_pk_set) or any(
                    pk_set == {c.lower() for c in uk} for uk in target_unique_keys
                )
            else:
                ddl_pk_set = {k.strip().lower() for k in ddl_pks if k.strip()}
                physical_key_matched = bool(
                    eff_auto_create and ddl_pk_set == pk_set and "PRIMARY KEY" in create_ddl.upper()
                )
            logical_key_merge = (not physical_key_matched) and bool(pks)
            rendered_del_where_pf = render_sql_variables(delete_where_sql, variables).strip()
            empty_delete_blocked = (
                eff_write_mode == "delete_insert" and not rendered_del_where_pf and not allow_empty_delete
            )
            empty_upsert_key_blocked = eff_write_mode == "upsert" and not pks

            target_write_columns = (
                [
                    {
                        "column_name": str(tc.get("column_name") or "").strip(),
                        "data_type": str(tc.get("data_type") or "").strip(),
                    }
                    for tc in tgt_cols_meta
                    if str(tc.get("column_name") or "").strip()
                ]
                if use_existing_target_schema
                else [
                    {
                        "column_name": str(dc.get("target_column") or "").strip(),
                        "data_type": str(dc.get("target_type") or "").strip(),
                    }
                    for dc in ddl_cols
                    if str(dc.get("target_column") or "").strip()
                ]
            )

            csv_zero_parse = False
            csv_zero_parse_blockers: List[str] = []
            csv_options_eff: Dict[str, Any] = {}
            if job_mode == "csv_import" and csv_info is not None:
                csv_projections, _ = build_csv_projections(src_cols, mappings, derived_cols, variables)
                csv_zero_parse, csv_zero_parse_blockers = explain_dws_zero_parse_csv(
                    tgt_db_type=tgt_db_type,
                    csv_info=csv_info,
                    column_mappings=mappings,
                    projections=csv_projections,
                )
                csv_options_eff = {
                    "file_path": csv_path,
                    "encoding": csv_info["encoding"],
                    "delimiter": csv_info["delimiter"],
                    "quote_char": csv_info["quote_char"],
                    "escape_char": csv_info["escape_char"],
                    "has_header": csv_info["has_header"],
                    "skip_rows": csv_info["skip_rows"],
                    "null_values": csv_info["null_values"],
                    "empty_as_null": csv_info["empty_as_null"],
                    "trim_whitespace": csv_info["trim_whitespace"],
                    "compression": csv_info["compression"],
                    "multiline_quoted": csv_info["multiline_quoted"],
                }

            highway = select_adaptive_highway(
                job_mode=job_mode,
                src_profile=src_prof,
                tgt_profile=tgt_prof,
                column_mappings=mappings,
                rust_sidecar_ready=bool(sidecar.get("available")),
                archive_compression=archive_comp,
                csv_zero_parse=csv_zero_parse,
                csv_zero_parse_blockers=csv_zero_parse_blockers,
            )

            if job_mode == "csv_import" and csv_info is not None:
                w_cnt = int(perf_cfg.get("writer_concurrency") or 8)
                if tgt_db_type == "SQLITE":
                    w_cnt = 1
                elif tgt_db_type == "INCEPTOR":
                    w_cnt = min(16, w_cnt)
                else:
                    w_cnt = min(16, w_cnt)
                shard_label_txt = (
                    f"零解析流式直灌 ({w_cnt} 路并发写)"
                    if csv_zero_parse and highway.get("engine") == "rust_sidecar"
                    else f"多核流式解析 ({w_cnt} 路并发写)"
                )
                shard_plan = {
                    "strategy_used": "csv_stream",
                    "strategy_label": shard_label_txt,
                    "estimated_rows": int(csv_info.get("estimated_rows") or 0),
                    "shards": [
                        {
                            "shard_idx": 0,
                            "label": str(csv_info.get("display_name") or src_table),
                            "predicate_sql": "",
                        }
                    ],
                }
            elif job_mode == "restore" and meta_info.get("archive_table_meta"):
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
                sh_plan_t0 = time.perf_counter()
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
                if diag_tracer is not None and diag_tracer.enabled:
                    diag_tracer.record_op(
                        "INFO",
                        "preflight",
                        "preflight_plan_shards",
                        f"分片规划完成：{shard_plan.get('strategy_label') or shard_plan.get('strategy_used')} ({len(shard_plan.get('shards') or [])} 片 · 预估 {int(shard_plan.get('estimated_rows') or 0):,} 行)",
                        table_key=f"{src_schema}.{src_table}",
                        duration_ms=int((time.perf_counter() - sh_plan_t0) * 1000),
                        rows=int(shard_plan.get("estimated_rows") or 0),
                        meta={
                            "strategy": shard_plan.get("strategy_used"),
                            "shard_count": len(shard_plan.get("shards") or []),
                            "highway": highway.get("highway"),
                        },
                    )

            reconcile_cols = list(spec.get("reconcile_columns") or auto_reconcile_cols[:4])
            est_rows = int(shard_plan.get("estimated_rows") or 0)
            kept_col_count = sum(1 for m in mappings if m.get("keep") and m.get("target_column"))

            return {
                "table_key": f"{src_schema}.{src_table}",
                "src_db_type": src_db_type,
                "tgt_db_type": tgt_db_type,
                "src_schema": src_schema,
                "src_table": src_table,
                "tgt_schema": tgt_schema,
                "tgt_table": tgt_table,
                "target_exists": target_exists,
                "target_columns": tgt_cols_meta,
                "target_write_columns": target_write_columns,
                "target_primary_keys": list(tgt_meta.get("primary_keys") or []),
                "target_unique_keys": target_unique_keys,
                "target_partition_keys": tgt_single_part_keys,
                "target_partition_mode": tgt_part_mode if use_existing_target_schema else "none",
                "src_partition_keys": list(meta_info.get("partition_keys") or []),
                "upsert_conflict_mode": upsert_conflict_mode,
                "physical_key_matched": physical_key_matched,
                "logical_key_merge": logical_key_merge,
                "empty_delete_blocked": empty_delete_blocked,
                "empty_upsert_key_blocked": empty_upsert_key_blocked,
                "missing_required_target_cols": missing_required_target_cols,
                "missing_required_count": len(missing_required_target_cols),
                "skipped_multi_source_columns": skipped_multi_source,
                "mapping_source": eff_mapping_source,
                "compare_table_key": compare_table_key,
                "compare_link_id": compare_link_id,
                "compare_reversed": compare_reversed,
                "compare_candidates": [
                    {
                        "std_table_key": c.get("std_table_key", ""),
                        "link_name": c.get("link_name", ""),
                        "source_schema": c.get("source_schema", ""),
                        "source_table": c.get("source_table", ""),
                        "target_schema": c.get("target_schema", ""),
                        "target_table": c.get("target_table", ""),
                        "paired_count": int(c.get("paired_count") or 0),
                        "reversed": bool(c.get("reversed", False)),
                    }
                    for c in compare_candidates[:8]
                ],
                "write_mode": eff_write_mode,
                "where_sql": where_sql,
                "delete_where_sql": delete_where_sql,
                "tgt_where_sql": tgt_where_sql,
                "shard_strategy": str(spec.get("shard_strategy") or "auto"),
                "shard_column": str(spec.get("shard_column") or ""),
                "shard_count": int(spec.get("shard_count") or 0),
                "custom_predicates": list(spec.get("custom_predicates") or []),
                "key_columns": pks,
                "column_mappings": mappings,
                "derived_columns": derived_cols,
                "reconcile_columns": reconcile_cols,
                "auto_create_target": eff_auto_create,
                "create_ddl": create_ddl,
                "highway": highway,
                "shard_strategy_used": shard_plan["strategy_used"],
                "shard_strategy_label": shard_plan["strategy_label"],
                "shards": shard_plan["shards"],
                "estimated_rows": est_rows,
                "kept_col_count": kept_col_count,
                "warn_count": warn_cnt,
                "confirm_count": confirm_cnt,
                "mask_count": mask_cnt,
                "expr_count": expr_cnt,
                "csv_path": csv_path if job_mode == "csv_import" else "",
                "csv_options": csv_options_eff if job_mode == "csv_import" else {},
                "csv_info": csv_info if job_mode == "csv_import" else None,
                "csv_zero_parse": csv_zero_parse if job_mode == "csv_import" else False,
            }

        if len(raw_tables) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(raw_tables))) as pool:
                planned_tables = list(pool.map(_plan_one_table, raw_tables))
        else:
            planned_tables = [_plan_one_table(raw_tables[0])]

        total_est_rows = sum(int(t.get("estimated_rows") or 0) for t in planned_tables)
        total_shards = sum(len(t.get("shards") or []) for t in planned_tables)
        if diag_tracer is not None and diag_tracer.enabled:
            diag_tracer.record_op(
                "INFO",
                "preflight",
                "preflight_total",
                f"前置体检总完成：{len(planned_tables)} 张表 · {total_shards} 片 · 预估 {total_est_rows:,} 行",
                duration_ms=int((time.perf_counter() - pf_t0) * 1000),
                rows=total_est_rows,
            )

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

        csv_source_name = (
            ", ".join(str(t.get("src_table") or "") for t in planned_tables[:3])
            + (f" 等 {len(planned_tables)} 文件" if len(planned_tables) > 3 else "")
        ) if job_mode == "csv_import" else archive_path

        return {
            "ok": True,
            "job_mode": job_mode,
            "src_db_type": src_db_type,
            "tgt_db_type": tgt_db_type,
            "source_summary": get_profile_summary(src_prof) if src_prof else {"name": csv_source_name, "db_type": src_db_type},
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
                    "tgt_key": f"{t['tgt_schema']}.{t['tgt_table']}" if t.get("tgt_schema") else str(t.get("tgt_table") or ""),
                    "status": "pending",
                    "rows_done": sum(int(s.get("rows_done") or 0) for s in t["shards"] if s.get("status") == "done"),
                    "highway": t["highway"]["highway"],
                    "shard_strategy": t["shard_strategy_label"],
                    "index_backup_id": "",
                    "sql_proofs": [],
                    "errors": [],
                    "error_details": [],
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
        perf_c = plan.get("perf_config") or {}
        live.add_log(
            "INFO",
            "preflight",
            (
                f"体检与分片规划完成：{len(tables)} 张表，共 {total_shards} 个分片"
                f"（{plan.get('src_db_type') or '-'} → {plan.get('tgt_db_type') or '-'}，"
                f"模式 {plan.get('job_mode') or 'db2db'}，写入策略 {req.get('write_mode') or 'append'}，"
                f"并发 读{perf_c.get('reader_concurrency', '-')}/写{perf_c.get('writer_concurrency', '-')}/表{perf_c.get('table_concurrency', '-')}，"
                f"引擎 {engine_used}）"
            ),
        )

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
        advanced = dict(req.get("advanced") or {})
        allow_empty_delete = bool(advanced.get("allow_empty_delete", False))
        raw_tables = self._normalize_csv_export_tables(req) if job_mode == "csv_export" else list(req.get("tables") or [])

        if job_mode == "export" and not archive_path:
            raise ValueError("导出本地归档模式必须指定归档目录路径")
        if job_mode != "restore" and not raw_tables:
            raise ValueError(
                "请先选择至少 1 个待导入的本地 CSV 文件"
                if job_mode == "csv_import"
                else ("请至少选择 1 张待导出表或填写只读 SELECT SQL" if job_mode == "csv_export" else "请至少选择 1 张需要迁移或归档的表")
            )

        # 「按条件先删后写」空删除条件强护栏：严禁无条件误删整表
        if job_mode not in ("export", "csv_export") and not is_resume and not allow_empty_delete:
            for t_item in raw_tables:
                eff_t_wm = str(t_item.get("write_mode") or write_mode).strip().lower()
                if eff_t_wm != "delete_insert":
                    continue
                raw_dw = str(
                    t_item.get("delete_where_sql") or t_item.get("tgt_where_sql") or t_item.get("where_sql") or ""
                ).strip()
                has_cmp_key = bool(str(t_item.get("compare_table_key") or "").strip())
                if not raw_dw and not has_cmp_key:
                    raise ValueError("「按条件先删后写」必须设置目标删除条件；如需清空整表请改用「清表重灌」")
                if raw_dw and not render_sql_variables(raw_dw, variables).strip():
                    raise ValueError("「按条件先删后写」必须设置目标删除条件；如需清空整表请改用「清表重灌」")

        src_prof = (
            self.ctx.connection_hub.require_profile(src_conn_id)
            if job_mode not in ("restore", "csv_import") and src_conn_id
            else None
        )
        tgt_prof = (
            self.ctx.connection_hub.require_profile(tgt_conn_id)
            if job_mode not in ("export", "csv_export") and tgt_conn_id
            else None
        )

        if src_prof is not None:
            src_label = str(getattr(src_prof, "name", "") or "")
        elif job_mode == "csv_import":
            csv_names = [
                sanitize_csv_source_label(
                    str(t.get("csv_path") or (t.get("csv_options") or {}).get("file_path") or t.get("src_table") or ""),
                    str(t.get("src_table") or ""),
                )
                for t in raw_tables[:3]
            ]
            csv_names = [n for n in csv_names if n]
            src_label = (
                ", ".join(csv_names) + (f" 等 {len(raw_tables)} 文件" if len(raw_tables) > 3 else "")
                if csv_names
                else "本地 CSV"
            )
        else:
            src_label = archive_path

        # 内核级写入安全护栏检查（纯 SQLite <5ms；导出源库为纯只读操作，无需目标写锁）
        tgt_guard = None
        if job_mode not in ("export", "csv_export"):
            target_objs = [
                f"{t.get('tgt_schema') or getattr(tgt_prof, 'default_schema', '') or 'main'}.{t.get('tgt_table') or t.get('src_table') or ''}"
                for t in raw_tables
            ] or [archive_path]
            tgt_guard = assert_write_allowed(
                self.ctx,
                tgt_conn_id,
                action=f"{job_mode}:{write_mode}",
                target_objects=target_objs,
                source_label=src_label,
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
        if job_mode == "csv_export":
            exp_opts_preview = normalize_export_options(
                req.get("csv_export_options") or (req.get("advanced") or {}).get("csv_export_options") or {}
            )
            tgt_label = (
                "浏览器下载 (CSV)"
                if exp_opts_preview["output_mode"] == "managed"
                else (os.path.basename(exp_opts_preview["output_path"].rstrip("/\\")) or "本机目录")
            )
        else:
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

        diag_cfg = resolve_effective_diagnostic_config(self.ctx.store, req)
        secret_vals = tuple(
            str(getattr(p, "password", "") or "")
            for p in (src_prof, tgt_prof)
            if p is not None and len(str(getattr(p, "password", "") or "")) >= 3
        )
        tracer = JobDiagnosticTracer(
            job_id,
            enabled=bool(diag_cfg["enabled"]),
            slow_threshold_ms=int(diag_cfg["slow_threshold_ms"]),
            sample_interval_ms=int(diag_cfg["sample_interval_ms"]),
            capture_sql=bool(diag_cfg["capture_sql_preview"]),
            secrets=secret_vals,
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
            diagnostic_mode=bool(diag_cfg["enabled"]),
            diagnostic_slow_threshold_ms=int(diag_cfg["slow_threshold_ms"]),
            diag_tracer=tracer,
        )
        live.set_secrets(secret_vals)
        if tracer.enabled:
            live.add_log(
                "INFO",
                "preflight",
                f"底层诊断模式已启用（慢动作阈值 ≥ {tracer.slow_threshold_ms} ms · 采样间隔 {tracer.sample_interval_ms} ms · SQL 预览={'开' if tracer.capture_sql else '关'}）",
            )
        live.table_states = [
            {
                "table_key": (
                    f"csv.{sanitize_csv_source_label(str(t.get('csv_path') or (t.get('csv_options') or {}).get('file_path') or t.get('src_table') or 'import.csv'), str(t.get('src_table') or ''))}"
                    if job_mode == "csv_import"
                    else (
                        "custom_sql"
                        if job_mode == "csv_export" and str(t.get("source_sql") or "").strip()
                        else f"{t.get('src_schema') or 'main'}.{t.get('src_table') or ''}"
                    )
                ),
                "tgt_key": (
                    f"{t.get('tgt_schema')}.{t.get('tgt_table') or t.get('src_table') or ''}"
                    if t.get("tgt_schema")
                    else str(t.get("output_filename") or t.get("tgt_table") or t.get("src_table") or "")
                ),
                "status": "pending",
                "rows_done": 0,
                "highway": "准备中...",
                "shard_strategy": "",
                "index_backup_id": "",
                "sql_proofs": [],
                "errors": [],
                "error_details": [],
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
            plan = self.preflight(req, diag_tracer=tracer)
            if not is_resume:
                for tp in plan.get("tables") or []:
                    if tp.get("empty_delete_blocked"):
                        with self.ctx.store.module_db(scope="private") as conn:
                            conn.execute(
                                "UPDATE plg_data_migrator_jobs SET status = 'failed', error_msg = ?, finished_at = ? WHERE job_id = ?",
                                ("「按条件先删后写」必须设置目标删除条件；如需清空整表请改用「清表重灌」", _now_str(), job_id),
                            )
                        with live.lock:
                            live.status = "failed"
                            live.phase = "failed"
                            live.error_msg = "「按条件先删后写」必须设置目标删除条件；如需清空整表请改用「清表重灌」"
                        raise ValueError("「按条件先删后写」必须设置目标删除条件；如需清空整表请改用「清表重灌」")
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
                plan = self.preflight(req, diag_tracer=tracer)
                if not is_resume:
                    for tp in plan.get("tables") or []:
                        if tp.get("empty_delete_blocked"):
                            raise ValueError("「按条件先删后写」必须设置目标删除条件；如需清空整表请改用「清表重灌」")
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
                ed = extract_exception_diagnostics(
                    exc,
                    stage="preflight",
                    secrets=secret_vals,
                )
                live.add_error_detail(ed)
                live.add_log(
                    "ERROR",
                    "preflight",
                    f"前置体检与分片规划失败: {ed['message']}",
                    detail=ed["db_detail"] or ed["cause"],
                    sqlstate=ed["sqlstate"],
                    hint=ed["hint"],
                )
                if tracer.enabled:
                    tracer.set_environment(
                        collect_environment_snapshot(
                            sidecar_status=probe_sidecar_status(self.ctx.store),
                            perf_cfg=perf_preview,
                            eff_table_conc=1,
                        )
                    )
                    tracer.record_op(
                        "ERROR",
                        "preflight",
                        "preflight_failed",
                        ed["message"],
                        detail=ed["db_detail"] or ed["cause"],
                        sqlstate=ed["sqlstate"],
                        sql=ed["sql"],
                    )
                snap = live.snapshot()
                finished_at = _now_str()
                pf_diag_summary = tracer.build_compact_summary(snap["elapsed_ms"]) if tracer.enabled else None
                preflight_summary: Dict[str, Any] = {
                    "job_meta": {
                        "job_mode": job_mode,
                        "write_mode": write_mode,
                        "perf_preset": perf_preset,
                        "diagnostic_mode": bool(tracer.enabled),
                        "src_db_type": (
                            "CSV"
                            if job_mode == "csv_import"
                            else (normalize_dialect(getattr(src_prof, "db_type", "")) if src_prof else "")
                        ),
                        "tgt_db_type": normalize_dialect(getattr(tgt_prof, "db_type", "")) if tgt_prof else "",
                        "started_at": now_s,
                        "finished_at": finished_at,
                    },
                    "diagnostic_mode": bool(tracer.enabled),
                    "total_tables": snap["total_tables"],
                    "done_tables": 0,
                    "total_shards": snap["total_shards"],
                    "done_shards": 0,
                    "failed_shards": 0,
                    "total_rows": 0,
                    "total_bytes": 0,
                    "avg_mb_per_sec": 0.0,
                    "is_resume": bool(is_resume),
                    "tables": snap["table_states"],
                    "errors": [ed["message"]],
                    "error_details": snap["error_details"],
                    "failed_shards_detail": [],
                    "fallback_reasons": [],
                    "logs": snap["logs"],
                    "sidecar_stderr": [],
                }
                if pf_diag_summary is not None:
                    preflight_summary["diagnostic_summary"] = pf_diag_summary
                # 先落盘 SQLite 终态与审计回执，再切换 live.status 防止 SSE 读到未提交的旧态或空回执！
                with self.ctx.store.module_db(scope="private") as conn:
                    conn.execute(
                        "UPDATE plg_data_migrator_jobs SET status = 'failed', summary_json = ?, error_msg = ?, elapsed_ms = ?, finished_at = ? WHERE job_id = ?",
                        (json.dumps(preflight_summary, ensure_ascii=False), ed["message"], snap["elapsed_ms"], finished_at, job_id),
                    )
                rcp = record_receipt(
                    self.ctx.store,
                    action_type=_job_action_type(job_mode),
                    status="failed",
                    job_id=job_id,
                    env_tier=env_tier,
                    engine_used="preparing",
                    source_label=src_label,
                    target_label=tgt_label,
                    elapsed_ms=snap["elapsed_ms"],
                    summary=preflight_summary,
                )
                if tracer.enabled:
                    try:
                        save_job_trace(
                            self.ctx.store,
                            job_id=job_id,
                            receipt_id=str(rcp.get("receipt_id") or ""),
                            tracer=tracer,
                            job_header={
                                "status": "failed",
                                "engine_used": "preparing",
                                "source_label": src_label,
                                "target_label": tgt_label,
                                "job_meta": preflight_summary["job_meta"],
                            },
                            total_elapsed_ms=snap["elapsed_ms"],
                        )
                    except Exception:
                        pass
                with live.lock:
                    live.status = "failed"
                    live.phase = "failed"
                    live.error_msg = ed["message"]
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
        job_adv = dict(req.get("advanced") or {})
        truncate_method = (
            "delete" if str(job_adv.get("truncate_method") or "truncate").strip().lower() == "delete" else "truncate"
        )
        allow_empty_delete = bool(job_adv.get("allow_empty_delete", False))
        mask_salt = get_setting(self.ctx.store, SETTING_MASK_SALT, "dataog-migrator")
        tables = plan["tables"]
        plan_id = str(req.get("plan_id") or "")

        src_adapter = get_protocol_adapter("SQLITE" if plan["src_db_type"] == "CSV" else plan["src_db_type"])
        tgt_adapter = get_protocol_adapter("SQLITE" if plan["tgt_db_type"] == "CSV" else plan["tgt_db_type"])
        archive_manifest_slots: Dict[int, Dict[str, Any]] = {}
        internal_export_files: List[Dict[str, Any]] = []
        used_export_names: set[str] = set()
        overall_errors: List[str] = []
        fallback_reasons: List[str] = []
        shard_db_lock = threading.Lock()
        job_meta_lock = threading.Lock()
        worker_started_at = _now_str()
        if job_mode == "csv_export":
            job_exp_opts = normalize_export_options(
                req.get("csv_export_options")
                or plan.get("csv_export_options")
                or (req.get("advanced") or {}).get("csv_export_options")
                or {}
            )
            with live.lock:
                live.csv_export_meta = {
                    "output_mode": job_exp_opts["output_mode"],
                    "encoding": job_exp_opts["encoding"],
                    "delimiter": job_exp_opts["delimiter"],
                    "compression": job_exp_opts["compression"],
                    "split_rows": job_exp_opts["split_rows"],
                    "include_header": job_exp_opts["include_header"],
                    "line_ending": job_exp_opts["line_ending"],
                    "overwrite_policy": job_exp_opts["overwrite_policy"],
                    "output_label": plan.get("target_summary", {}).get("name", ""),
                }
                if tables and tables[0].get("highway", {}).get("route_mode"):
                    live.route_mode = str(tables[0]["highway"]["route_mode"])
        worker_secrets = live._secrets
        if not worker_secrets:
            sec_list: List[str] = []
            for cid in (src_conn_id, tgt_conn_id):
                if cid:
                    try:
                        p = self.ctx.connection_hub.get_profile(cid)
                        pw = str(getattr(p, "password", "") or "") if p else ""
                        if len(pw) >= 3:
                            sec_list.append(pw)
                    except Exception:
                        pass
            if sec_list:
                worker_secrets = tuple(sec_list)
                live.set_secrets(worker_secrets)

        # 计算安全有效的多表并行度：单表、目标为 SQLite 或存在多张源表汇入同一目标表冲突时收敛为 1
        raw_table_conc = max(1, min(8, int(perf_cfg.get("table_concurrency") or 1)))
        tgt_keys_seen: set[tuple[str, str]] = set()
        has_tgt_collision = False
        if job_mode not in ("export", "csv_export"):
            for tp in tables:
                tk = (
                    str(tp.get("tgt_schema") or "").strip().lower(),
                    str(tp.get("tgt_table") or "").strip().lower(),
                )
                if tk in tgt_keys_seen:
                    has_tgt_collision = True
                    break
                tgt_keys_seen.add(tk)
        if (
            len(tables) <= 1
            or has_tgt_collision
            or (job_mode not in ("export", "csv_export") and plan.get("tgt_db_type") == "SQLITE")
            or (job_mode == "csv_export" and plan.get("src_db_type") == "SQLITE")
        ):
            eff_table_conc = 1
        else:
            eff_table_conc = min(raw_table_conc, len(tables))

        if eff_table_conc > 1:
            table_perf_cfg = dict(perf_cfg)
            table_perf_cfg["reader_concurrency"] = max(1, int(perf_cfg.get("reader_concurrency") or 4) // eff_table_conc)
            table_perf_cfg["writer_concurrency"] = max(1, int(perf_cfg.get("writer_concurrency") or 8) // eff_table_conc)
            table_perf_cfg["memory_budget_mb"] = max(128, int(perf_cfg.get("memory_budget_mb") or 1024) // eff_table_conc)
            table_perf_cfg["disk_spill_limit_gb"] = max(4, int(perf_cfg.get("disk_spill_limit_gb") or 64) // eff_table_conc)
        else:
            table_perf_cfg = dict(perf_cfg)

        tracer = live.diag_tracer if live.diag_tracer is not None else JobDiagnosticTracer(job_id, enabled=False)
        sample_stop_evt = threading.Event()
        sample_thread: Optional[threading.Thread] = None
        if tracer.enabled:
            tracer.set_secrets(worker_secrets)
            tracer.set_environment(
                collect_environment_snapshot(
                    sidecar_status=probe_sidecar_status(self.ctx.store),
                    perf_cfg=perf_cfg,
                    eff_table_conc=eff_table_conc,
                )
            )
            interval_sec = max(0.25, tracer.sample_interval_ms / 1000.0)

            def _py_telemetry_loop() -> None:
                while not sample_stop_evt.wait(interval_sec):
                    try:
                        with live.lock:
                            sc_recent = (time.perf_counter() - live._last_sidecar_ts) < max(0.8, interval_sec * 1.2)
                        if not sc_recent:
                            tracer.record_python_telemetry_sample(live.snapshot())
                    except Exception:
                        pass

            sample_thread = threading.Thread(target=_py_telemetry_loop, daemon=True, name=f"dm-diag-{job_id[:6]}")
            sample_thread.start()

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
            csv_export_payload: Optional[Dict[str, Any]] = None,
            csv_export_output_mode: str = "managed",
            csv_export_is_managed: bool = True,
        ) -> Dict[str, Any]:
            assert sidecar_bin is not None
            src_ep = (
                build_endpoint_credentials(self.ctx.connection_hub.require_profile(src_conn_id))
                if job_mode not in ("restore", "csv_import") and src_conn_id
                else None
            )
            tgt_ep = (
                build_endpoint_credentials(self.ctx.connection_hub.require_profile(tgt_conn_id))
                if job_mode not in ("export", "csv_export") and tgt_conn_id
                else None
            )

            eff_target_cols = list(target_cols)
            eff_col_maps = [
                c
                for c in (tplan["column_mappings"] or [])
                if c.get("keep", True)
                and str(c.get("source_column") or "").strip()
                and str(c.get("target_column") or "").strip()
            ]
            csv_source_payload: Optional[Dict[str, Any]] = None
            local_secrets = worker_secrets
            if job_mode == "csv_export" and csv_export_payload and csv_export_is_managed:
                out_p = str(csv_export_payload.get("output_path") or "")
                if out_p:
                    local_secrets = tuple(worker_secrets) + (out_p, os.path.dirname(out_p))
            if job_mode == "csv_import":
                csv_info = tplan.get("csv_info") or {}
                csv_opts = dict(tplan.get("csv_options") or {})
                csv_abs_path, _, csv_is_managed = resolve_csv_file_path(
                    self.ctx.store,
                    str(tplan.get("csv_path") or csv_opts.get("file_path") or ""),
                )
                if csv_is_managed and csv_abs_path:
                    local_secrets = tuple(worker_secrets) + (csv_abs_path, os.path.dirname(csv_abs_path))
                csv_cols = list(csv_info.get("columns") or [])
                csv_projs, csv_tgt_cols = build_csv_projections(
                    csv_cols,
                    tplan.get("column_mappings") or [],
                    tplan.get("derived_columns") or [],
                    variables,
                )
                idx_by_exact = {
                    str(c.get("column_name") or ""): int(c.get("index", i))
                    for i, c in enumerate(csv_cols)
                    if c.get("column_name")
                }
                idx_by_lower = {
                    str(c.get("column_name") or "").lower(): int(c.get("index", i))
                    for i, c in enumerate(csv_cols)
                    if c.get("column_name")
                }
                eff_col_maps = [
                    c
                    for c in (tplan.get("column_mappings") or [])
                    if c.get("keep", True)
                    and str(c.get("source_column") or "").strip()
                    and str(c.get("target_column") or "").strip()
                    and idx_by_exact.get(
                        str(c.get("source_column") or "").strip(),
                        idx_by_lower.get(str(c.get("source_column") or "").strip().lower()),
                    )
                    is not None
                ]
                eff_target_cols = csv_tgt_cols
                csv_source_payload = {
                    "file_path": csv_abs_path,
                    "compression": str(csv_opts.get("compression") or csv_info.get("compression") or "none"),
                    "encoding": str(csv_opts.get("encoding") or csv_info.get("encoding") or "utf-8"),
                    "delimiter": str(csv_opts.get("delimiter") or csv_info.get("delimiter") or ","),
                    "quote_char": str(
                        csv_opts.get("quote_char")
                        if csv_opts.get("quote_char") is not None
                        else csv_info.get("quote_char", '"')
                    ),
                    "escape_char": str(
                        csv_opts.get("escape_char")
                        if csv_opts.get("escape_char") is not None
                        else csv_info.get("escape_char", "")
                    ),
                    "has_header": bool(csv_opts.get("has_header", csv_info.get("has_header", True))),
                    "skip_rows": int(csv_opts.get("skip_rows", csv_info.get("skip_rows", 0)) or 0),
                    "null_values": list(
                        csv_opts.get("null_values")
                        if csv_opts.get("null_values") is not None
                        else (csv_info.get("null_values") or [])
                    ),
                    "empty_as_null": bool(csv_opts.get("empty_as_null", csv_info.get("empty_as_null", True))),
                    "trim_whitespace": bool(csv_opts.get("trim_whitespace", csv_info.get("trim_whitespace", False))),
                    "source_col_count": int(csv_info.get("column_count") or len(csv_cols)),
                    "projections": csv_projs,
                    "file_size_bytes": int(csv_info.get("file_size_bytes") or 0),
                    "multiline_quoted": bool(
                        csv_opts.get("multiline_quoted", csv_info.get("multiline_quoted", False))
                    ),
                    "zero_parse_eligible": bool(tplan.get("csv_zero_parse", False)),
                }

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
                "target_cols": eff_target_cols,
                "target_partition_keys": list(tplan.get("target_partition_keys") or []),
                "target_table_columns": list(tplan.get("target_write_columns") or []),
                "column_mappings": eff_col_maps,
                "csv_source": csv_source_payload,
                "csv_export": csv_export_payload,
                "mask_salt": mask_salt,
                "write_mode": tplan["write_mode"],
                "upsert_conflict_mode": str(tplan.get("upsert_conflict_mode") or "update"),
                "has_physical_unique_key": tplan.get("physical_key_matched"),
                "truncate_method": truncate_method,
                "allow_empty_delete": allow_empty_delete,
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
                    "disk_spill_enabled": bool(table_perf_cfg.get("disk_spill_enabled", False)),
                    "disk_spill_limit_gb": int(table_perf_cfg.get("disk_spill_limit_gb") or 64),
                },
                "archive_path": archive_path,
                "archive_compression": archive_comp,
                "diagnostic_mode": bool(tracer.enabled),
                "diagnostic_slow_threshold_ms": int(tracer.slow_threshold_ms),
                "diagnostic_sample_interval_ms": int(tracer.sample_interval_ms),
                "diagnostic_capture_sql": bool(tracer.capture_sql),
            }

            tgt_key = f"{tplan['tgt_schema']}.{tplan['tgt_table']}" if tplan.get("tgt_schema") else tplan["tgt_table"]
            sc_error_details: List[Dict[str, Any]] = []
            sc_exported_raw: List[Dict[str, Any]] = []
            shard_by_id = {str(s.get("shard_id") or ""): s for s in (tplan.get("shards") or [])}

            def _handle_evt(evt: Dict[str, Any]) -> None:
                kind = str(evt.get("event") or "")
                if kind == "phase":
                    live.set_phase(str(evt.get("phase") or ""), str(evt.get("detail") or ""))
                elif kind == "progress":
                    live.apply_sidecar_progress(evt, t_idx=t_idx)
                elif kind == "csv_export_file":
                    sc_exported_raw.append(dict(evt))
                    pub_f, _ = sanitize_public_export_file(
                        self.ctx.store,
                        evt,
                        table_key=tplan["table_key"],
                        output_mode=csv_export_output_mode,
                        part_idx=int(evt.get("part_idx") or len(sc_exported_raw)),
                        encoding=str(evt.get("encoding") or (csv_export_payload or {}).get("encoding") or "utf-8-bom"),
                        compression=str(evt.get("compression") or (csv_export_payload or {}).get("compression") or "none"),
                    )
                    live.add_exported_file(pub_f, t_idx=t_idx)
                elif kind == "diag_trace":
                    tracer.ingest_rust_trace_event(evt, table_key=tplan["table_key"])
                elif kind == "diag_telemetry":
                    tracer.ingest_rust_telemetry_sample(evt, table_key=tplan["table_key"])
                elif kind == "shard_update":
                    _on_shard_update(evt)
                    if str(evt.get("status") or "") == "failed" and str(evt.get("error_msg") or "").strip():
                        sh_ref = shard_by_id.get(str(evt.get("shard_id") or "")) or {}
                        evt_stage = str(evt.get("stage") or "").strip() or "sidecar"
                        evt_sql = str(evt.get("sql") or "").strip()
                        ed = build_error_detail_from_text(
                            str(evt.get("error_msg") or ""),
                            stage=evt_stage,
                            table_key=tplan["table_key"],
                            tgt_key=tgt_key,
                            shard_idx=sh_ref.get("shard_idx", evt.get("shard_idx")),
                            shard_label=str(sh_ref.get("label") or evt.get("label") or ""),
                            partition_name=str(sh_ref.get("partition_name") or ""),
                            predicate_sql=str(sh_ref.get("predicate_sql") or ""),
                            sql=evt_sql,
                            rows_done=int(evt.get("rows_done") or 0),
                            elapsed_ms=int(evt.get("elapsed_ms") or 0),
                            secrets=local_secrets,
                        )
                        sc_error_details.append(ed)
                        live.add_log(
                            "ERROR",
                            ed["stage"],
                            f"Rust 引擎分片执行失败: {ed['message']}",
                            table_key=tplan["table_key"],
                            shard_label=ed["shard_label"],
                            sql=ed["sql"],
                            sqlstate=ed["sqlstate"],
                            hint=ed["hint"],
                        )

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
                ed = extract_exception_diagnostics(
                    sc_exc,
                    stage="sidecar",
                    table_key=tplan["table_key"],
                    tgt_key=tgt_key,
                    secrets=local_secrets,
                )
                if tracer.enabled:
                    tracer.record_op(
                        "ERROR",
                        "sidecar",
                        "sidecar_ipc_exception",
                        ed["message"],
                        table_key=tplan["table_key"],
                        detail=ed["db_detail"] or ed["cause"],
                    )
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
                        "errors": [ed["message"]],
                        "error_details": [ed],
                        "archive_shards": [],
                    }
                raise
            if done.get("stderr_tail"):
                live.add_sidecar_stderr(str(done["stderr_tail"]))
                live.add_log(
                    "WARN",
                    "sidecar",
                    f"Rust Sidecar 标准错误输出: {str(done['stderr_tail'])[:500]}",
                    table_key=tplan["table_key"],
                )
                if tracer.enabled:
                    tracer.record_op(
                        "WARN",
                        "sidecar",
                        "sidecar_stderr",
                        str(done["stderr_tail"])[:500],
                        source="rust",
                        table_key=tplan["table_key"],
                    )
            if tracer.enabled and isinstance(done.get("diag_summary"), dict):
                tracer.ingest_rust_diag_summary(done["diag_summary"], table_key=tplan["table_key"])
            final_rows = int(done.get("rows_done") if done.get("rows_done") is not None else (done.get("rows_written") or 0))
            final_bytes = int(done.get("bytes_done") if done.get("bytes_done") is not None else (done.get("bytes_written") or 0))
            with live.lock:
                slot = live._ensure_slot_locked(t_idx)
                slot_read_rows = int(slot.get("rows_read") or 0)
                slot_read_bytes = int(slot.get("bytes_read") or 0)
            final_read_rows = max(int(done.get("rows_read") or 0), final_rows, slot_read_rows)
            final_read_bytes = max(int(done.get("bytes_read") or 0), final_bytes, slot_read_bytes)
            done_sql_proofs = list(done.get("sql_proofs") or [])
            done_errors = [sanitize_diagnostic_text(e, secrets=local_secrets) for e in (done.get("errors") or []) if str(e or "").strip()]

            def _is_sc_err_covered(msg_txt: str, sh_label: str = "") -> bool:
                norm_m = re.sub(r"\s+", " ", str(msg_txt or "").strip()).lower()
                if not norm_m:
                    return True
                for existing in sc_error_details:
                    em = re.sub(r"\s+", " ", str(existing.get("message") or "").strip()).lower()
                    if not em:
                        continue
                    elbl = str(existing.get("shard_label") or "").strip().lower()
                    if sh_label and elbl and sh_label.strip().lower() != elbl:
                        continue
                    if norm_m == em or em in norm_m or norm_m in em:
                        return True
                return False

            # 1) 优先采纳 Sidecar 精确回传的结构化 error_details（含 prepare/merge/分片真实 stage 与 sql）
            for raw_det in done.get("error_details") or []:
                if not isinstance(raw_det, dict):
                    continue
                dmsg = sanitize_diagnostic_text(raw_det.get("message") or "", secrets=local_secrets).strip()
                if not dmsg:
                    continue
                sh_ref = shard_by_id.get(str(raw_det.get("shard_id") or "")) or {}
                d_label = str(raw_det.get("label") or sh_ref.get("label") or "")
                if _is_sc_err_covered(dmsg, sh_label=d_label):
                    continue
                ed = build_error_detail_from_text(
                    dmsg,
                    stage=str(raw_det.get("stage") or "sidecar"),
                    table_key=tplan["table_key"],
                    tgt_key=tgt_key,
                    shard_idx=raw_det.get("shard_idx", sh_ref.get("shard_idx")),
                    shard_label=d_label,
                    partition_name=str(raw_det.get("partition_name") or sh_ref.get("partition_name") or ""),
                    predicate_sql=str(raw_det.get("predicate_sql") or sh_ref.get("predicate_sql") or ""),
                    sql=str(raw_det.get("sql") or ""),
                    rows_read=final_read_rows,
                    rows_done=int(raw_det.get("rows_done") if raw_det.get("rows_done") is not None else final_rows),
                    elapsed_ms=int(raw_det.get("elapsed_ms") or 0),
                    secrets=local_secrets,
                )
                sc_error_details.append(ed)

            # 2) 兼容旧版 Sidecar 未返回 error_details 的兜底（严禁把无关分片的 done_sql_proofs[-1] 错挂给其他错误！）
            explicit_failed_sql = str(done.get("failed_sql") or "").strip()
            explicit_failed_stage = str(done.get("failed_stage") or "").strip() or "sidecar"
            for raw_err in done_errors:
                if not _is_sc_err_covered(raw_err):
                    ed = build_error_detail_from_text(
                        raw_err,
                        stage=explicit_failed_stage,
                        table_key=tplan["table_key"],
                        tgt_key=tgt_key,
                        sql=explicit_failed_sql,
                        rows_read=final_read_rows,
                        rows_done=final_rows,
                        secrets=local_secrets,
                    )
                    sc_error_details.append(ed)
            live.finalize_table_slot(t_idx, final_rows, final_bytes)
            return {
                "rows_done": final_rows,
                "bytes_done": final_bytes,
                "rows_read": final_read_rows,
                "bytes_read": final_read_bytes,
                "done_shards": int(done.get("done_shards") or 0),
                "failed_shards": int(done.get("failed_shards") or 0),
                "sql_proofs": done_sql_proofs,
                "errors": done_errors,
                "error_details": sc_error_details,
                "archive_shards": list(done.get("archive_shards") or []),
                "exported_files": list(done.get("exported_files") or sc_exported_raw),
                "route_mode": str(done.get("route_mode") or ""),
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
            clean = re.sub(r"\s+", " ", sanitize_diagnostic_text(raw, secrets=worker_secrets)).strip()
            return clean[:1000]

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
                if tracer.enabled:
                    tracer.record_op(
                        "WARN",
                        "fallback",
                        "rust_handshake_fallback",
                        f"Rust 引擎握手降级至 {fallback_highway}",
                        table_key=tplan["table_key"],
                        detail=reason_txt,
                    )
                live.add_log(
                    "WARN",
                    "fallback",
                    f"Rust 引擎握手降级至 {fallback_highway}",
                    table_key=tplan["table_key"],
                    detail=reason_txt,
                )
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
                    live.table_states[t_idx]["error_details"] = []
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
            t_tgt_key = f"{tplan['tgt_schema']}.{tplan['tgt_table']}" if tplan.get("tgt_schema") else tplan["tgt_table"]
            try:
                _run_one_table_impl(t_idx, tplan, t_tgt_key)
            except Exception as unexpected_exc:
                ed = extract_exception_diagnostics(
                    unexpected_exc,
                    stage=str(getattr(unexpected_exc, "_dm_stage", "") or "unknown"),
                    table_key=tplan["table_key"],
                    tgt_key=t_tgt_key,
                    sql=str(getattr(unexpected_exc, "_dm_failed_sql", "") or ""),
                    secrets=worker_secrets,
                )
                live.add_error_detail(ed)
                live.add_log(
                    "ERROR",
                    ed["stage"],
                    f"表迁移发生未捕获异常: {ed['message']}",
                    table_key=tplan["table_key"],
                    sql=ed["sql"],
                    detail=ed["db_detail"] or ed["cause"],
                    sqlstate=ed["sqlstate"],
                    hint=ed["hint"],
                )
                with job_meta_lock:
                    overall_errors.append(f"{tplan['table_key']}: {ed['message']}")
                with live.lock:
                    live.table_states[t_idx]["status"] = "failed"
                    live.table_states[t_idx]["errors"] = list(live.table_states[t_idx].get("errors") or []) + [ed["message"]]
                    live.table_states[t_idx]["error_details"] = list(live.table_states[t_idx].get("error_details") or []) + [ed]
                live.refresh_current_table_label()

        def _run_one_table_impl(t_idx: int, tplan: Dict[str, Any], t_tgt_key: str) -> None:
            with live.lock:
                live.active_highway = tplan["highway"]["highway"]
                live.table_states[t_idx]["status"] = "running"
            live.refresh_current_table_label()
            live.add_log(
                "INFO",
                "prepare",
                f"开始处理 {tplan['table_key']} → {t_tgt_key}（通道 {tplan['highway']['highway']} · 切片 {tplan['shard_strategy_label']} · 共 {len(tplan['shards'])} 片 · 策略 {tplan['write_mode']}）",
                table_key=tplan["table_key"],
            )

            csv_projections: List[Dict[str, Any]] = []
            if job_mode == "csv_import":
                csv_info_tbl = tplan.get("csv_info") or {}
                csv_cols_tbl = list(csv_info_tbl.get("columns") or [])
                csv_projections, target_cols = build_csv_projections(
                    csv_cols_tbl,
                    tplan["column_mappings"],
                    tplan["derived_columns"],
                    variables,
                )
                select_exprs = []
                idx_by_exact = {
                    str(c.get("column_name") or ""): int(c.get("index", i))
                    for i, c in enumerate(csv_cols_tbl)
                    if c.get("column_name")
                }
                idx_by_lower = {
                    str(c.get("column_name") or "").lower(): int(c.get("index", i))
                    for i, c in enumerate(csv_cols_tbl)
                    if c.get("column_name")
                }
                kept_csv_maps = [
                    c
                    for c in (tplan["column_mappings"] or [])
                    if c.get("keep", True)
                    and str(c.get("source_column") or "").strip()
                    and str(c.get("target_column") or "").strip()
                    and idx_by_exact.get(
                        str(c.get("source_column") or "").strip(),
                        idx_by_lower.get(str(c.get("source_column") or "").strip().lower()),
                    )
                    is not None
                ]
                row_transformer = compile_row_transformer(
                    kept_csv_maps,
                    salt=mask_salt,
                    always_clean_nul=any(str(c.get("mask_rule") or "none") != "none" for c in kept_csv_maps),
                )
            elif job_mode == "csv_export" and str(tplan.get("source_sql") or "").strip():
                kept_sql_maps = [
                    c
                    for c in (tplan["column_mappings"] or [])
                    if c.get("keep", True) and str(c.get("source_column") or "").strip()
                ]
                if kept_sql_maps:
                    select_exprs, target_cols = build_select_expressions(
                        kept_sql_maps,
                        [],
                        plan["src_db_type"],
                        lambda expr: render_sql_variables(expr, variables),
                    )
                    row_transformer = compile_row_transformer(
                        kept_sql_maps,
                        salt=mask_salt,
                        always_clean_nul=any(str(c.get("mask_rule") or "none") != "none" for c in kept_sql_maps),
                    )
                else:
                    select_exprs = []
                    target_cols = []
                    row_transformer = None
            else:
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

            # --- 模式 A0：高速跨库 CSV 导出（DWS 零解析 COPY TO STDOUT / Inceptor 列式高速流 / 全库流式转码分卷） ---
            if job_mode == "csv_export":
                t0_exp = time.perf_counter()
                eff_exp_opts = normalize_export_options(
                    {
                        **dict(req.get("csv_export_options") or (req.get("advanced") or {}).get("csv_export_options") or {}),
                        **dict(tplan.get("csv_export_options") or {}),
                    }
                )
                raw_sql_in = str(tplan.get("source_sql") or "").strip()
                row_limit = max(0, int(tplan.get("row_limit") or 0))
                src_dt_e = str(plan.get("src_db_type") or "SQLITE")
                multi_dup_e = sum(
                    1
                    for tp in tables
                    if str(tp.get("src_table") or "").strip().lower() == str(tplan.get("src_table") or "").strip().lower()
                ) > 1
                with job_meta_lock:
                    abs_out_path, disp_fname, is_managed_out = resolve_export_output_target(
                        self.ctx.store,
                        job_id=job_id,
                        export_opts=eff_exp_opts,
                        schema_name=str(tplan.get("src_schema") or ""),
                        table_name=str(tplan.get("src_table") or ""),
                        output_filename=str(tplan.get("output_filename") or ""),
                        table_count=len(tables),
                        variables=variables,
                        is_sql=bool(raw_sql_in),
                        multi_schema_dup=multi_dup_e,
                        used_names=used_export_names,
                    )
                eff_out_mode = "managed" if is_managed_out else "local"
                eff_exp_secrets = (
                    tuple(worker_secrets) + (abs_out_path, os.path.dirname(abs_out_path))
                    if is_managed_out
                    else worker_secrets
                )

                # 构造自定义 SQL 投影（若用户裁剪或重排列则自动外层投影）
                eff_source_sql = ""
                if raw_sql_in:
                    clean_custom_sql = validate_readonly_export_sql(raw_sql_in, db_type=src_dt_e, variables=variables)
                    all_cols_meta = list(tplan.get("column_mappings") or [])
                    kept_cols_meta = [m for m in all_cols_meta if m.get("keep", True) and str(m.get("source_column") or "").strip()]
                    orig_names = [str(m.get("source_column") or "") for m in all_cols_meta]
                    kept_names = [str(m.get("source_column") or "") for m in kept_cols_meta]
                    if kept_cols_meta and kept_names != orig_names:
                        proj_sql = ", ".join(quote_ident(sc, src_dt_e) for sc in kept_names)
                        alias_sub = "_dog_q" if src_dt_e in ("ORACLE", "DM8") else "AS _dog_q"
                        eff_source_sql = f"SELECT {proj_sql} FROM ({clean_custom_sql}) {alias_sub}"
                    else:
                        eff_source_sql = clean_custom_sql

                eff_headers = list(target_cols)
                export_spec_payload = {
                    "output_path": abs_out_path,
                    "source_sql": eff_source_sql,
                    "encoding": eff_exp_opts["encoding"],
                    "delimiter": eff_exp_opts["delimiter"],
                    "quote_char": eff_exp_opts["quote_char"],
                    "escape_char": eff_exp_opts["escape_char"],
                    "include_header": eff_exp_opts["include_header"],
                    "headers": eff_headers,
                    "null_token": eff_exp_opts["null_token"],
                    "line_ending": eff_exp_opts["line_ending"],
                    "compression": eff_exp_opts["compression"],
                    "split_rows": eff_exp_opts["split_rows"],
                    "overwrite_policy": eff_exp_opts["overwrite_policy"],
                    "row_limit": row_limit,
                    "allow_zero_parse": eff_exp_opts["allow_zero_parse"],
                }

                exp_res: Dict[str, Any] = {}
                can_rust_export = use_rust and sidecar_supports_csv_export(probe_sidecar_status(self.ctx.store))
                if can_rust_export:
                    live.set_phase("streaming", f"Rust 极速导出 CSV · {tplan['table_key']} → {disp_fname}...")
                    exp_res = _run_table_via_rust_sidecar(
                        t_idx=t_idx,
                        tplan=tplan,
                        select_exprs=select_exprs,
                        target_cols=eff_headers,
                        rendered_del_where="",
                        csv_export_payload=export_spec_payload,
                        csv_export_output_mode=eff_out_mode,
                        csv_export_is_managed=is_managed_out,
                    )
                    if _should_fallback_to_builtin(exp_res):
                        fb_hw = (
                            f"Tier 2 · 内置 {src_dt_e} COPY TO STDOUT 导出 (Rust 握手降级)"
                            if src_dt_e in ("DWS", "PGSQL", "KINGBASE")
                            else f"Tier 3 · 内置流式 CSV 导出 ({src_dt_e} · Rust 握手降级)"
                        )
                        _reset_table_for_builtin_fallback(t_idx, tplan, fb_hw, exp_res.get("errors"))
                        can_rust_export = False
                        did_fallback = True

                if not can_rust_export:
                    if not did_fallback:
                        live.set_phase("streaming", f"{tplan['highway']['highway']} · {tplan['table_key']} → {disp_fname}")
                    sh0 = tplan["shards"][0] if tplan.get("shards") else None
                    if sh0:
                        _on_shard_update({**sh0, "status": "running", "rows_done": 0, "bytes_done": 0})
                    if eff_source_sql:
                        sel_sqls_exp = [eff_source_sql]
                    else:
                        sel_sqls_exp = []
                        for sh in tplan["shards"]:
                            p_names = [str(p).strip() for p in (sh.get("partition_names") or []) if str(p).strip()]
                            if p_names:
                                for pn in p_names:
                                    sel_sqls_exp.append(
                                        src_adapter.build_select_sql(
                                            tplan["src_schema"],
                                            tplan["src_table"],
                                            select_exprs,
                                            str(sh.get("predicate_sql") or ""),
                                            partition_name=pn,
                                            table_sample_sql=str(sh.get("table_sample_sql") or ""),
                                        )
                                    )
                            else:
                                sel_sqls_exp.append(
                                    src_adapter.build_select_sql(
                                        tplan["src_schema"],
                                        tplan["src_table"],
                                        select_exprs,
                                        str(sh.get("predicate_sql") or ""),
                                        partition_name=str(sh.get("partition_name") or ""),
                                        table_sample_sql=str(sh.get("table_sample_sql") or ""),
                                    )
                                )

                    def _on_builtin_file_committed(f_raw: Dict[str, Any]) -> None:
                        pub_f, _ = sanitize_public_export_file(
                            self.ctx.store,
                            f_raw,
                            table_key=tplan["table_key"],
                            output_mode=eff_out_mode,
                            part_idx=int(f_raw.get("part_idx") or 1),
                            encoding=eff_exp_opts["encoding"],
                            compression=eff_exp_opts["compression"],
                        )
                        live.add_exported_file(pub_f, t_idx=t_idx)

                    exp_res = run_builtin_csv_export_table(
                        self.ctx,
                        src_conn_id=src_conn_id,
                        src_adapter=src_adapter,
                        select_sqls=sel_sqls_exp,
                        headers=eff_headers,
                        column_mappings=tplan["column_mappings"],
                        output_path=abs_out_path,
                        export_opts=eff_exp_opts,
                        row_transformer=row_transformer,
                        perf_cfg=table_perf_cfg,
                        row_limit=row_limit,
                        cancel_token=live.cancel_token,
                        on_progress=lambda r, b, m, _ti=t_idx: live.add_progress(r, b, m, t_idx=_ti),
                        on_file_committed=_on_builtin_file_committed,
                        secrets=eff_exp_secrets,
                    )
                    exp_ms = int((time.perf_counter() - t0_exp) * 1000)
                    exp_errs_tmp = list(exp_res.get("errors") or [])
                    for idx_sh, sh in enumerate(tplan["shards"]):
                        _on_shard_update(
                            {
                                **sh,
                                "status": (
                                    "pending"
                                    if live.cancel_token.abort_requested
                                    else ("failed" if exp_errs_tmp else "done")
                                ),
                                "rows_done": int(exp_res.get("rows_done") or 0) if idx_sh == 0 else 0,
                                "bytes_done": int(exp_res.get("bytes_done") or 0) if idx_sh == 0 else 0,
                                "elapsed_ms": exp_ms if idx_sh == 0 else 0,
                                "error_msg": "" if live.cancel_token.abort_requested else (exp_errs_tmp[0] if exp_errs_tmp else ""),
                            }
                        )

                t_rows = int(exp_res.get("rows_done") or 0)
                t_bytes = int(exp_res.get("bytes_done") or 0)
                t_errors = [sanitize_diagnostic_text(e, secrets=eff_exp_secrets) for e in (exp_res.get("errors") or []) if str(e or "").strip()]
                t_error_details = list(exp_res.get("error_details") or [])
                t_sql_proofs = [sanitize_diagnostic_text(s, secrets=eff_exp_secrets) for s in (exp_res.get("sql_proofs") or [])]
                t_route_mode = str(exp_res.get("route_mode") or tplan["highway"].get("route_mode") or "")

                pub_files_for_tbl: List[Dict[str, Any]] = []
                for idx_f, raw_f in enumerate(exp_res.get("exported_files") or [], start=1):
                    pub_f, int_f = sanitize_public_export_file(
                        self.ctx.store,
                        raw_f,
                        table_key=tplan["table_key"],
                        output_mode=eff_out_mode,
                        part_idx=int(raw_f.get("part_idx") or idx_f),
                        encoding=str(raw_f.get("encoding") or eff_exp_opts["encoding"]),
                        compression=str(raw_f.get("compression") or eff_exp_opts["compression"]),
                    )
                    pub_files_for_tbl.append(pub_f)
                    live.add_exported_file(pub_f, t_idx=t_idx)
                    with job_meta_lock:
                        internal_export_files.append(int_f)

                if t_errors:
                    with job_meta_lock:
                        overall_errors.extend(
                            f"{tplan['table_key']} · {e}" if tplan["table_key"] not in str(e) else str(e) for e in t_errors
                        )
                    for ed in t_error_details:
                        live.add_error_detail(ed)

                live.finalize_table_slot(t_idx, t_rows, t_bytes)
                with live.lock:
                    if t_route_mode:
                        live.route_mode = t_route_mode
                    live.table_states[t_idx]["sql_proofs"] = t_sql_proofs
                    live.table_states[t_idx]["errors"] = t_errors
                    live.table_states[t_idx]["error_details"] = t_error_details
                    live.table_states[t_idx]["exported_files"] = pub_files_for_tbl
                    live.table_states[t_idx]["route_mode"] = t_route_mode
                    live.table_states[t_idx]["bytes_done"] = t_bytes
                    live.table_states[t_idx]["output_filename"] = disp_fname
                    if live.cancel_token.abort_requested:
                        live.table_states[t_idx]["status"] = "aborted"
                    elif t_errors:
                        live.table_states[t_idx]["status"] = "failed"
                    else:
                        live.table_states[t_idx]["status"] = "done"
                        live.done_tables += 1
                live.add_log(
                    "ERROR" if t_errors else "INFO",
                    "csv_export",
                    f"CSV 导出 {tplan['table_key']} → {disp_fname} {'失败' if t_errors else '完成'}（{t_rows:,} 行 · {t_bytes:,} B · {len(pub_files_for_tbl)} 文件"
                    + (f"，异常 {len(t_errors)} 项）" if t_errors else "）"),
                    table_key=tplan["table_key"],
                )
                live.refresh_current_table_label()
                return

            # --- 模式 A：导出本地 .dogarc 归档 ---
            if job_mode == "export":
                exported_shards: List[Dict[str, Any]] = []
                t_rows = 0
                t_bytes = 0
                t_errors: List[str] = []
                t_error_details: List[Dict[str, Any]] = []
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
                        t_error_details = list(rres.get("error_details") or [])
                        t_sql_proofs = rres["sql_proofs"]
                        if exported_shards and exported_shards[0].get("compression"):
                            eff_comp_used = str(exported_shards[0]["compression"])
                        if t_errors:
                            with job_meta_lock:
                                overall_errors.extend(t_errors)
                            for ed in t_error_details:
                                live.add_error_detail(ed)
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
                            sh_ms = int((time.perf_counter() - t0) * 1000)
                            if tracer.enabled:
                                tracer.record_op(
                                    "INFO",
                                    "archive_write",
                                    "archive_shard_done",
                                    f"归档分片完成：{int(sh_meta['rows']):,} 行 / {int(sh_meta['bytes']):,} B ({sh_ms} ms)",
                                    table_key=tplan["table_key"],
                                    shard_label=str(sh.get("label") or ""),
                                    duration_ms=sh_ms,
                                    rows=int(sh_meta["rows"]),
                                    bytes_count=int(sh_meta["bytes"]),
                                    sql=sel_sqls[0] if sel_sqls else "",
                                )
                                tracer.record_shard_profile(
                                    {
                                        "table_key": tplan["table_key"],
                                        "shard_idx": int(sh.get("shard_idx") or 0),
                                        "label": str(sh.get("label") or ""),
                                        "status": "done",
                                        "elapsed_ms": sh_ms,
                                        "rows_done": int(sh_meta["rows"]),
                                        "bytes_done": int(sh_meta["bytes"]),
                                        "write_ms": sh_ms,
                                        "sql": sel_sqls[0] if sel_sqls else "",
                                    }
                                )
                            _on_shard_update(
                                {
                                    **sh,
                                    "status": "done",
                                    "rows_done": sh_meta["rows"],
                                    "bytes_done": sh_meta["bytes"],
                                    "elapsed_ms": sh_ms,
                                }
                            )
                        except Exception as exc:
                            sh_ms = int((time.perf_counter() - t0) * 1000)
                            ed = extract_exception_diagnostics(
                                exc,
                                stage="archive_write",
                                table_key=tplan["table_key"],
                                tgt_key=archive_path,
                                shard_idx=sh.get("shard_idx"),
                                shard_label=str(sh.get("label") or ""),
                                partition_name=str(sh.get("partition_name") or ""),
                                predicate_sql=str(sh.get("predicate_sql") or ""),
                                sql=sel_sqls[0] if sel_sqls else "",
                                elapsed_ms=sh_ms,
                                secrets=worker_secrets,
                            )
                            if tracer.enabled:
                                tracer.record_op(
                                    "ERROR",
                                    "archive_write",
                                    "archive_shard_failed",
                                    ed["message"],
                                    table_key=tplan["table_key"],
                                    shard_label=str(sh.get("label") or ""),
                                    duration_ms=sh_ms,
                                    sql=ed["sql"],
                                    sqlstate=ed["sqlstate"],
                                )
                                tracer.record_shard_profile(
                                    {
                                        "table_key": tplan["table_key"],
                                        "shard_idx": int(sh.get("shard_idx") or 0),
                                        "label": str(sh.get("label") or ""),
                                        "status": "failed",
                                        "elapsed_ms": sh_ms,
                                        "error_msg": ed["message"],
                                        "sql": ed["sql"],
                                    }
                                )
                            t_errors.append(ed["message"])
                            t_error_details.append(ed)
                            live.add_error_detail(ed)
                            live.add_log(
                                "ERROR",
                                ed["stage"],
                                f"归档分片导出失败: {ed['message']}",
                                table_key=tplan["table_key"],
                                shard_label=ed["shard_label"],
                                sql=ed["sql"],
                                detail=ed["db_detail"] or ed["cause"],
                                sqlstate=ed["sqlstate"],
                                hint=ed["hint"],
                            )
                            with job_meta_lock:
                                overall_errors.append(f"{tplan['table_key']}: {ed['message']}")
                            _on_shard_update(
                                {
                                    **sh,
                                    "status": "pending" if live.cancel_token.abort_requested else "failed",
                                    "elapsed_ms": sh_ms,
                                    "error_msg": "" if live.cancel_token.abort_requested else ed["message"],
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
                    live.table_states[t_idx]["error_details"] = t_error_details
                    if not t_errors:
                        live.done_tables += 1
                live.add_log(
                    "ERROR" if t_errors else "INFO",
                    "archive_write",
                    f"归档表 {tplan['table_key']} {'失败' if t_errors else '完成'}（写入 {t_rows:,} 行"
                    + (f"，异常 {len(t_errors)} 项）" if t_errors else "）"),
                    table_key=tplan["table_key"],
                )
                live.refresh_current_table_label()
                return

            # --- 目标表索引合并备份与临时卸载（仅当开启卸索引加速） ---
            idx_backup_id = ""
            if perf_cfg.get("drop_indexes") and tplan["write_mode"] != "recreate":
                live.set_phase("indexing", f"正在备份并临时卸载 {tplan['tgt_table']} 二级索引...")
                idx_drop_t0 = time.perf_counter()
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
                    if tracer.enabled:
                        if bk.get("skipped"):
                            tracer.record_op(
                                "DEBUG",
                                "index_drop",
                                "drop_secondary_indexes",
                                str(bk.get("skip_reason") or "当前目标方言跳过二级索引卸载"),
                                table_key=tplan["table_key"],
                                duration_ms=int((time.perf_counter() - idx_drop_t0) * 1000),
                            )
                        else:
                            tracer.record_op(
                                "INFO",
                                "index_drop",
                                "drop_secondary_indexes",
                                f"二级索引卸载完成 (backup_id={idx_backup_id or 'none'})",
                                table_key=tplan["table_key"],
                                duration_ms=int((time.perf_counter() - idx_drop_t0) * 1000),
                            )
                    if idx_backup_id:
                        live.add_log(
                            "INFO",
                            "index_drop",
                            f"已备份并临时卸载目标表二级索引 (backup_id={idx_backup_id})",
                            table_key=tplan["table_key"],
                        )
                except Exception as idx_exc:
                    if tracer.enabled:
                        tracer.record_op(
                            "WARN",
                            "index_drop",
                            "drop_secondary_indexes",
                            f"临时卸载二级索引跳过: {sanitize_diagnostic_text(idx_exc, secrets=worker_secrets)}",
                            table_key=tplan["table_key"],
                            duration_ms=int((time.perf_counter() - idx_drop_t0) * 1000),
                        )
                    live.add_log(
                        "WARN",
                        "index_drop",
                        f"临时卸载二级索引跳过: {sanitize_diagnostic_text(idx_exc, secrets=worker_secrets)}",
                        table_key=tplan["table_key"],
                    )

            # --- 模式 B：.dogarc 本地归档还原至目标库 ---
            if job_mode == "restore":
                t_rows = 0
                t_bytes = 0
                t_errors = []
                t_error_details: List[Dict[str, Any]] = []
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
                        t_error_details = list(rres.get("error_details") or [])
                        sql_proofs = rres["sql_proofs"]
                        if t_errors:
                            with job_meta_lock:
                                overall_errors.extend(t_errors)
                            for ed in t_error_details:
                                live.add_error_detail(ed)
                if not use_rust:
                    if not did_fallback:
                        live.set_phase("streaming", f"内置归档批量还原 {tplan['tgt_table']}...")
                    tgt_prof = self.ctx.connection_hub.require_profile(tgt_conn_id)
                    restore_mode = str(tplan.get("write_mode") or "append").strip().lower()
                    restore_use_staging = restore_mode == "upsert"
                    restore_write_table = f"_dog_stg_{uuid.uuid4().hex[:8]}" if restore_use_staging else tplan["tgt_table"]
                    prep_ok = True
                    try:
                        with open_writable_conn(self.ctx, tgt_conn_id, timeout_sec=120) as tconn:
                            if tgt_adapter.dialect_name == "INCEPTOR":
                                sql_proofs.extend(
                                    tgt_adapter.prepare_target_table(
                                        tconn,
                                        schema_name=tplan["tgt_schema"],
                                        table_name=tplan["tgt_table"],
                                        create_ddl=tplan["create_ddl"],
                                        write_mode="append" if restore_use_staging else restore_mode,
                                        delete_where_sql=rendered_del_where,
                                        auto_create=bool(tplan.get("auto_create_target", True)),
                                        is_resume=is_resume,
                                        target_partition_keys=tplan.get("target_partition_keys") or [],
                                        truncate_method=truncate_method,
                                        allow_empty_delete=allow_empty_delete,
                                    )
                                )
                            else:
                                sql_proofs.extend(
                                    tgt_adapter.prepare_target_table(
                                        tconn,
                                        schema_name=tplan["tgt_schema"],
                                        table_name=tplan["tgt_table"],
                                        create_ddl=tplan["create_ddl"],
                                        write_mode="append" if restore_use_staging else restore_mode,
                                        delete_where_sql=rendered_del_where,
                                        auto_create=bool(tplan.get("auto_create_target", True)),
                                        is_resume=is_resume,
                                        truncate_method=truncate_method,
                                        allow_empty_delete=allow_empty_delete,
                                    )
                                )
                            if restore_use_staging:
                                fq_tgt_r = qualify_table(tplan["tgt_schema"], tplan["tgt_table"], tgt_adapter.dialect_name)
                                fq_stg_r = qualify_table(tplan["tgt_schema"], restore_write_table, tgt_adapter.dialect_name)
                                stg_ddl_r = (
                                    tplan["create_ddl"].replace(fq_tgt_r, fq_stg_r, 1)
                                    if (tplan.get("create_ddl") and fq_tgt_r in tplan["create_ddl"])
                                    else build_create_table_ddl(
                                        tplan["tgt_schema"],
                                        restore_write_table,
                                        [{"target_column": c, "target_type": "STRING" if tgt_adapter.dialect_name == "INCEPTOR" else "TEXT"} for c in target_cols],
                                        tgt_adapter.dialect_name,
                                    )
                                )
                                tgt_adapter.drop_table_if_exists(tconn, tplan["tgt_schema"], restore_write_table)
                                sql_proofs.extend(
                                    tgt_adapter.prepare_target_table(
                                        tconn,
                                        schema_name=tplan["tgt_schema"],
                                        table_name=restore_write_table,
                                        create_ddl=stg_ddl_r,
                                        write_mode="append",
                                        auto_create=True,
                                        is_resume=False,
                                    )
                                )
                    except Exception as prep_exc:
                        prep_ok = False
                        ed = extract_exception_diagnostics(
                            prep_exc,
                            stage="prepare",
                            table_key=tplan["table_key"],
                            tgt_key=t_tgt_key,
                            sql=str(getattr(prep_exc, "_dm_failed_sql", "") or tplan.get("create_ddl") or ""),
                            secrets=worker_secrets,
                        )
                        t_errors.append(f"[目标建表/清理] {ed['message']}")
                        t_error_details.append(ed)
                        live.add_error_detail(ed)
                        live.add_log(
                            "ERROR",
                            "prepare",
                            f"归档还原准备目标表失败: {ed['message']}",
                            table_key=tplan["table_key"],
                            sql=ed["sql"],
                            detail=ed["db_detail"] or ed["cause"],
                            sqlstate=ed["sqlstate"],
                            hint=ed["hint"],
                        )
                        with job_meta_lock:
                            overall_errors.append(f"{tplan['table_key']}: {ed['message']}")
                        if tplan["shards"]:
                            _on_shard_update({**tplan["shards"][0], "status": "failed", "error_msg": ed["message"]})

                    restore_inc_state: Any = None
                    if tgt_adapter.dialect_name == "INCEPTOR":
                        from .engines.inceptor import InceptorTableWriteState

                        restore_inc_state = InceptorTableWriteState()

                    for sh in (tplan["shards"] if prep_ok else []):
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
                                        if tgt_adapter.dialect_name == "INCEPTOR":
                                            written = tgt_adapter.write_batch(
                                                wconn,
                                                tplan["tgt_schema"],
                                                restore_write_table,
                                                eff_cols,
                                                out_b,
                                                profile=tgt_prof,
                                                target_partition_keys=[] if restore_use_staging else (tplan.get("target_partition_keys") or []),
                                                target_table_columns=[] if restore_use_staging else (tplan.get("target_write_columns") or []),
                                                table_state=restore_inc_state,
                                                cancel_token=live.cancel_token,
                                            )
                                        else:
                                            written = tgt_adapter.write_batch(
                                                wconn,
                                                tplan["tgt_schema"],
                                                restore_write_table,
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
                            sh_ms = int((time.perf_counter() - t0) * 1000)
                            if tracer.enabled:
                                tracer.record_op(
                                    "INFO",
                                    "archive_read",
                                    "restore_shard_done",
                                    f"归档还原分片完成：{sh_rows:,} 行 ({sh_ms} ms)",
                                    table_key=tplan["table_key"],
                                    shard_label=str(sh.get("label") or ""),
                                    duration_ms=sh_ms,
                                    rows=sh_rows,
                                    bytes_count=sh_rows * 48,
                                )
                                tracer.record_shard_profile(
                                    {
                                        "table_key": tplan["table_key"],
                                        "shard_idx": int(sh.get("shard_idx") or 0),
                                        "label": str(sh.get("label") or ""),
                                        "status": "done",
                                        "elapsed_ms": sh_ms,
                                        "rows_done": sh_rows,
                                        "bytes_done": sh_rows * 48,
                                        "write_ms": sh_ms,
                                    }
                                )
                            _on_shard_update(
                                {
                                    **sh,
                                    "status": "done",
                                    "rows_done": sh_rows,
                                    "bytes_done": sh_rows * 48,
                                    "elapsed_ms": sh_ms,
                                }
                            )
                        except Exception as exc:
                            sh_ms = int((time.perf_counter() - t0) * 1000)
                            ed = extract_exception_diagnostics(
                                exc,
                                stage=str(getattr(exc, "_dm_stage", "") or "archive_read"),
                                table_key=tplan["table_key"],
                                tgt_key=t_tgt_key,
                                shard_idx=sh.get("shard_idx"),
                                shard_label=str(sh.get("label") or ""),
                                sql=str(getattr(exc, "_dm_failed_sql", "") or ""),
                                rows_done=sh_rows,
                                elapsed_ms=sh_ms,
                                secrets=worker_secrets,
                            )
                            if tracer.enabled:
                                tracer.record_op(
                                    "ERROR",
                                    ed["stage"],
                                    "restore_shard_failed",
                                    ed["message"],
                                    table_key=tplan["table_key"],
                                    shard_label=str(sh.get("label") or ""),
                                    duration_ms=sh_ms,
                                    rows=sh_rows,
                                    sql=ed["sql"],
                                    sqlstate=ed["sqlstate"],
                                )
                                tracer.record_shard_profile(
                                    {
                                        "table_key": tplan["table_key"],
                                        "shard_idx": int(sh.get("shard_idx") or 0),
                                        "label": str(sh.get("label") or ""),
                                        "status": "failed",
                                        "elapsed_ms": sh_ms,
                                        "rows_done": sh_rows,
                                        "error_msg": ed["message"],
                                        "sql": ed["sql"],
                                    }
                                )
                            t_errors.append(ed["message"])
                            t_error_details.append(ed)
                            live.add_error_detail(ed)
                            live.add_log(
                                "ERROR",
                                ed["stage"],
                                f"归档分片还原失败: {ed['message']}",
                                table_key=tplan["table_key"],
                                shard_label=ed["shard_label"],
                                sql=ed["sql"],
                                detail=ed["db_detail"] or ed["cause"],
                                sqlstate=ed["sqlstate"],
                                hint=ed["hint"],
                            )
                            with job_meta_lock:
                                overall_errors.append(f"{tplan['table_key']}: {ed['message']}")
                            _on_shard_update(
                                {
                                    **sh,
                                    "status": "pending" if live.cancel_token.abort_requested else "failed",
                                    "elapsed_ms": sh_ms,
                                    "error_msg": "" if live.cancel_token.abort_requested else ed["message"],
                                }
                            )
                    if restore_use_staging and prep_ok:
                        try:
                            with open_writable_conn(self.ctx, tgt_conn_id, timeout_sec=300) as mconn:
                                if not t_errors and not live.cancel_token.abort_requested and not live.cancel_token.pause_requested:
                                    if tgt_adapter.dialect_name == "INCEPTOR":
                                        m_sql = tgt_adapter.merge_staging_to_target(
                                            mconn,
                                            schema_name=tplan["tgt_schema"],
                                            staging_table=restore_write_table,
                                            target_table=tplan["tgt_table"],
                                            target_cols=target_cols,
                                            key_cols=tplan["key_columns"],
                                            target_partition_keys=tplan.get("target_partition_keys") or [],
                                            conflict_mode=str(tplan.get("upsert_conflict_mode") or "update"),
                                            has_physical_unique_key=tplan.get("physical_key_matched"),
                                        )
                                    else:
                                        m_sql = tgt_adapter.merge_staging_to_target(
                                            mconn,
                                            schema_name=tplan["tgt_schema"],
                                            staging_table=restore_write_table,
                                            target_table=tplan["tgt_table"],
                                            target_cols=target_cols,
                                            key_cols=tplan["key_columns"],
                                            conflict_mode=str(tplan.get("upsert_conflict_mode") or "update"),
                                            has_physical_unique_key=tplan.get("physical_key_matched"),
                                        )
                                    sql_proofs.append(m_sql)
                        except Exception as m_exc:
                            ed = extract_exception_diagnostics(
                                m_exc,
                                stage="merge",
                                table_key=tplan["table_key"],
                                tgt_key=t_tgt_key,
                                sql=str(getattr(m_exc, "_dm_failed_sql", "") or ""),
                                rows_done=t_rows,
                                secrets=worker_secrets,
                            )
                            t_errors.append(f"[临时表合并] {ed['message']}")
                            t_error_details.append(ed)
                            live.add_error_detail(ed)
                            with job_meta_lock:
                                overall_errors.append(f"{tplan['table_key']}: {ed['message']}")
                        finally:
                            try:
                                with open_writable_conn(self.ctx, tgt_conn_id, timeout_sec=60) as dconn:
                                    tgt_adapter.drop_table_if_exists(dconn, tplan["tgt_schema"], restore_write_table)
                            except Exception:
                                pass
                if idx_backup_id and not t_errors and not live.cancel_token.pause_requested and not live.cancel_token.abort_requested:
                    live.set_phase("indexing", f"正在恢复 {tplan['tgt_table']} 二级索引...")
                    try:
                        restore_index_backup(self.ctx, idx_backup_id)
                        live.add_log("INFO", "index_restore", f"已恢复目标表二级索引 (backup_id={idx_backup_id})", table_key=tplan["table_key"])
                    except Exception as r_exc:
                        live.add_log("WARN", "index_restore", f"恢复二级索引异常: {sanitize_diagnostic_text(r_exc, secrets=worker_secrets)}", table_key=tplan["table_key"])
                live.finalize_table_slot(t_idx, t_rows, t_bytes)
                with live.lock:
                    live.table_states[t_idx]["sql_proofs"] = sql_proofs
                    live.table_states[t_idx]["errors"] = t_errors
                    live.table_states[t_idx]["error_details"] = t_error_details
                    live.table_states[t_idx]["status"] = "failed" if t_errors else "done"
                    if not t_errors:
                        live.done_tables += 1
                live.add_log(
                    "ERROR" if t_errors else "INFO",
                    "archive_read",
                    f"归档还原 {tplan['table_key']} → {t_tgt_key} {'失败' if t_errors else '完成'}（写入 {t_rows:,} 行"
                    + (f"，异常 {len(t_errors)} 项）" if t_errors else "）"),
                    table_key=tplan["table_key"],
                )
                live.refresh_current_table_label()
                return

            # --- 模式 B2 / C：高速 CSV 导入 或 库到库高速迁移（优先 Rust Sidecar，否则内置通道） ---
            res: Dict[str, Any] = {}
            if job_mode == "csv_import":
                sh0 = tplan["shards"][0] if tplan.get("shards") else None
                if is_resume and sh0 and sh0.get("status") == "done":
                    res = {
                        "rows_done": int(sh0.get("rows_done") or 0),
                        "bytes_done": int(sh0.get("bytes_done") or 0),
                        "sql_proofs": [],
                        "errors": [],
                        "error_details": [],
                    }
                else:
                    csv_opts_run = dict(tplan.get("csv_options") or {})
                    csv_info_run = tplan.get("csv_info") or {}
                    csv_abs_path, _, csv_is_managed = resolve_csv_file_path(
                        self.ctx.store,
                        str(tplan.get("csv_path") or csv_opts_run.get("file_path") or ""),
                    )
                    eff_csv_secrets = (
                        tuple(worker_secrets) + (csv_abs_path, os.path.dirname(csv_abs_path))
                        if (csv_is_managed and csv_abs_path)
                        else worker_secrets
                    )
                    if use_rust:
                        live.set_phase("streaming", f"Rust 极速导入 CSV · {tplan['src_table']} → {tplan['tgt_table']}...")
                        res = _run_table_via_rust_sidecar(
                            t_idx=t_idx,
                            tplan=tplan,
                            select_exprs=[],
                            target_cols=target_cols,
                            rendered_del_where=rendered_del_where,
                        )
                        if _should_fallback_to_builtin(res):
                            fb_hw = (
                                "Tier 2 · 内置并发 COPY CSV 导入 (Rust 握手降级)"
                                if plan["tgt_db_type"] in ("DWS", "PGSQL", "KINGBASE")
                                else f"Tier 3 · 内置多线程 CSV 导入 ({plan['tgt_db_type']} · Rust 握手降级)"
                            )
                            _reset_table_for_builtin_fallback(t_idx, tplan, fb_hw, res.get("errors"))
                            use_rust = False
                            did_fallback = True
                    if not use_rust:
                        if not did_fallback:
                            live.set_phase("streaming", f"{tplan['highway']['highway']} · {tplan['src_table']}")
                        t0_csv = time.perf_counter()
                        if sh0:
                            _on_shard_update({**sh0, "status": "running", "rows_done": 0, "bytes_done": 0})
                        csv_spec_run = {
                            "encoding": str(csv_opts_run.get("encoding") or csv_info_run.get("encoding") or "utf-8"),
                            "delimiter": str(csv_opts_run.get("delimiter") or csv_info_run.get("delimiter") or ","),
                            "quote_char": str(
                                csv_opts_run.get("quote_char")
                                if csv_opts_run.get("quote_char") is not None
                                else csv_info_run.get("quote_char", '"')
                            ),
                            "escape_char": str(
                                csv_opts_run.get("escape_char")
                                if csv_opts_run.get("escape_char") is not None
                                else csv_info_run.get("escape_char", "")
                            ),
                            "has_header": bool(csv_opts_run.get("has_header", csv_info_run.get("has_header", True))),
                            "skip_rows": int(csv_opts_run.get("skip_rows", csv_info_run.get("skip_rows", 0)) or 0),
                            "null_values": list(
                                csv_opts_run.get("null_values")
                                if csv_opts_run.get("null_values") is not None
                                else (csv_info_run.get("null_values") or [])
                            ),
                            "empty_as_null": bool(
                                csv_opts_run.get("empty_as_null", csv_info_run.get("empty_as_null", True))
                            ),
                            "trim_whitespace": bool(
                                csv_opts_run.get("trim_whitespace", csv_info_run.get("trim_whitespace", False))
                            ),
                            "compression": str(
                                csv_opts_run.get("compression") or csv_info_run.get("compression") or "none"
                            ),
                        }
                        res = run_builtin_csv_import_table(
                            self.ctx,
                            abs_path=csv_abs_path,
                            csv_spec=csv_spec_run,
                            projections=csv_projections,
                            tgt_conn_id=tgt_conn_id,
                            tgt_adapter=tgt_adapter,
                            tgt_schema=tplan["tgt_schema"],
                            tgt_table=tplan["tgt_table"],
                            target_cols=target_cols,
                            create_ddl=tplan["create_ddl"],
                            write_mode=tplan["write_mode"],
                            delete_where_sql=rendered_del_where,
                            key_cols=tplan["key_columns"],
                            perf_cfg=table_perf_cfg,
                            row_transformer=row_transformer,
                            cancel_token=live.cancel_token,
                            is_resume=is_resume,
                            auto_create=bool(tplan.get("auto_create_target", True)),
                            upsert_conflict_mode=str(tplan.get("upsert_conflict_mode") or "update"),
                            has_physical_unique_key=tplan.get("physical_key_matched"),
                            truncate_method=truncate_method,
                            allow_empty_delete=allow_empty_delete,
                            target_partition_keys=tplan.get("target_partition_keys") or [],
                            target_table_columns=tplan.get("target_write_columns") or [],
                            on_progress=lambda r, b, m, _ti=t_idx: live.add_progress(r, b, m, t_idx=_ti),
                            on_read_progress=lambda r, b, m, _ti=t_idx: live.add_read_progress(r, b, m, t_idx=_ti),
                            secrets=eff_csv_secrets,
                        )
                        csv_ms = int((time.perf_counter() - t0_csv) * 1000)
                        if sh0:
                            csv_errs = list(res.get("errors") or [])
                            _on_shard_update(
                                {
                                    **sh0,
                                    "status": (
                                        "pending"
                                        if live.cancel_token.abort_requested
                                        else ("failed" if csv_errs else "done")
                                    ),
                                    "rows_done": int(res.get("rows_done") or 0),
                                    "bytes_done": int(res.get("bytes_done") or 0),
                                    "elapsed_ms": csv_ms,
                                    "error_msg": "" if live.cancel_token.abort_requested else (csv_errs[0] if csv_errs else ""),
                                }
                            )
            else:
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
                        upsert_conflict_mode=str(tplan.get("upsert_conflict_mode") or "update"),
                        has_physical_unique_key=tplan.get("physical_key_matched"),
                        truncate_method=truncate_method,
                        allow_empty_delete=allow_empty_delete,
                        target_partition_keys=tplan.get("target_partition_keys") or [],
                        target_table_columns=tplan.get("target_write_columns") or [],
                        on_shard_update=_on_shard_update,
                        on_progress=lambda r, b, m, _ti=t_idx: live.add_progress(r, b, m, t_idx=_ti),
                        on_read_progress=lambda r, b, m, _ti=t_idx: live.add_read_progress(r, b, m, t_idx=_ti),
                        on_spill_progress=lambda sp, _ti=t_idx: live.set_spill_progress(sp, t_idx=_ti),
                        on_log_event=lambda ev: live.add_log(
                            str(ev.get("level") or "INFO"),
                            str(ev.get("stage") or "unknown"),
                            str(ev.get("message") or ""),
                            table_key=str(ev.get("table_key") or tplan["table_key"]),
                            shard_label=str(ev.get("shard_label") or ""),
                            sql=str(ev.get("sql") or ""),
                            detail=str(ev.get("detail") or ""),
                            sqlstate=str(ev.get("sqlstate") or ""),
                            hint=str(ev.get("hint") or ""),
                        ),
                        secrets=worker_secrets,
                        diag_tracer=tracer,
                    )

            if idx_backup_id and not res.get("errors") and not live.cancel_token.pause_requested and not live.cancel_token.abort_requested:
                live.set_phase("indexing", f"正在恢复 {tplan['tgt_table']} 二级索引...")
                idx_res_t0 = time.perf_counter()
                try:
                    restore_index_backup(self.ctx, idx_backup_id)
                    if tracer.enabled:
                        tracer.record_op(
                            "INFO",
                            "index_restore",
                            "restore_secondary_indexes",
                            f"已恢复目标表二级索引 (backup_id={idx_backup_id})",
                            table_key=tplan["table_key"],
                            duration_ms=int((time.perf_counter() - idx_res_t0) * 1000),
                        )
                    live.add_log("INFO", "index_restore", f"已恢复目标表二级索引 (backup_id={idx_backup_id})", table_key=tplan["table_key"])
                except Exception as r_exc:
                    if tracer.enabled:
                        tracer.record_op(
                            "WARN",
                            "index_restore",
                            "restore_secondary_indexes",
                            f"恢复二级索引异常: {sanitize_diagnostic_text(r_exc, secrets=worker_secrets)}",
                            table_key=tplan["table_key"],
                            duration_ms=int((time.perf_counter() - idx_res_t0) * 1000),
                        )
                    live.add_log("WARN", "index_restore", f"恢复二级索引异常: {sanitize_diagnostic_text(r_exc, secrets=worker_secrets)}", table_key=tplan["table_key"])

            res_errors = list(res.get("errors") or [])
            res_err_details = list(res.get("error_details") or [])
            if res_errors:
                with job_meta_lock:
                    overall_errors.extend(f"{tplan['table_key']} · {e}" if tplan["table_key"] not in str(e) else str(e) for e in res_errors)
                for ed in res_err_details:
                    live.add_error_detail(ed)

            committed_rows = int(res.get("rows_done") or 0)
            committed_bytes = int(res.get("bytes_done") or 0)
            # 按真实已提交行数/字节数校正单表槽位与任务总账，杜绝流式回滚后虚报写入行数写入 SQLite 与审计回执
            live.finalize_table_slot(t_idx, committed_rows, committed_bytes)
            with live.lock:
                live.table_states[t_idx]["sql_proofs"] = list(res.get("sql_proofs") or [])
                live.table_states[t_idx]["errors"] = res_errors
                live.table_states[t_idx]["error_details"] = res_err_details
                if live.cancel_token.abort_requested:
                    live.table_states[t_idx]["status"] = "aborted"
                elif live.cancel_token.pause_requested:
                    live.table_states[t_idx]["status"] = "paused"
                elif res_errors:
                    live.table_states[t_idx]["status"] = "failed"
                else:
                    live.table_states[t_idx]["status"] = "done"
                    live.done_tables += 1
            live.add_log(
                "ERROR" if res_errors else "INFO",
                "finish",
                f"表 {tplan['table_key']} → {t_tgt_key} {'执行失败' if res_errors else '同步完成'}（写入 {committed_rows:,} 行"
                + (f"，异常 {len(res_errors)} 项）" if res_errors else "）"),
                table_key=tplan["table_key"],
            )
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
                clean_first = sanitize_diagnostic_text(overall_errors[0], secrets=worker_secrets)
                if len(overall_errors) == 1:
                    final_err_msg = clean_first[:500]
                else:
                    final_err_msg = f"{clean_first[:360]}（共 {len(overall_errors)} 项异常，请查看详细日志）"
            else:
                final_status = "done"

        except Exception as exc:
            ed = extract_exception_diagnostics(exc, stage="unknown", secrets=worker_secrets)
            live.add_error_detail(ed)
            live.add_log(
                "ERROR",
                ed["stage"],
                f"迁移主调度器发生异常: {ed['message']}",
                detail=ed["db_detail"] or ed["cause"],
                sqlstate=ed["sqlstate"],
                hint=ed["hint"],
            )
            overall_errors.append(ed["message"])
            final_status = "aborted" if live.cancel_token.abort_requested else "failed"
            final_err_msg = ed["message"][:500]
        finally:
            sample_stop_evt.set()
            if sample_thread is not None:
                try:
                    sample_thread.join(timeout=1.0)
                except Exception:
                    pass
            if plan_id:
                LOCAL_SCHEDULER.release_plan_run(plan_id)

            finished_at = _now_str()
            live.add_log(
                "ERROR" if final_status in ("failed", "partial") else ("WARN" if final_status in ("aborted", "paused") else "INFO"),
                "finish",
                f"作业结束，最终状态={final_status}（表 {live.done_tables}/{live.total_tables} · 分片 {live.done_shards}/{live.total_shards} · 失败分片 {live.failed_shards} · 写入 {live.rows_done:,} 行）",
            )
            snap = live.snapshot()
            if tracer.enabled:
                tracer.record_python_telemetry_sample(snap)
            failed_shards_detail: List[Dict[str, Any]] = []
            try:
                with self.ctx.store.module_db(scope="private") as sconn:
                    frows = sconn.execute(
                        """
                        SELECT shard_id, table_key, shard_idx, shard_label, predicate_sql,
                               partition_name, status, rows_done, bytes_done, elapsed_ms, error_msg, updated_at
                        FROM plg_data_migrator_shards
                        WHERE job_id = ? AND status = 'failed'
                        ORDER BY table_key, shard_idx
                        """,
                        (job_id,),
                    ).fetchall()
                    for fr in frows:
                        fd = dict(fr)
                        fd["error_msg"] = sanitize_diagnostic_text(fd.get("error_msg") or "", secrets=worker_secrets)
                        failed_shards_detail.append(fd)
            except Exception:
                pass

            sanitized_overall = [
                sanitize_diagnostic_text(e, secrets=worker_secrets)[:1500]
                for e in overall_errors[:50]
                if str(e or "").strip()
            ]
            job_meta_obj = {
                "job_mode": job_mode,
                "write_mode": str(req.get("write_mode") or "append"),
                "perf_preset": str(req.get("perf_preset") or "balanced"),
                "diagnostic_mode": bool(tracer.enabled),
                "src_db_type": str(plan.get("src_db_type") or ""),
                "tgt_db_type": str(plan.get("tgt_db_type") or ""),
                "reader_concurrency": int(perf_cfg.get("reader_concurrency") or 1),
                "writer_concurrency": int(perf_cfg.get("writer_concurrency") or 1),
                "table_concurrency": int(eff_table_conc),
                "batch_size": int(perf_cfg.get("batch_size") or 5000),
                "started_at": worker_started_at,
                "finished_at": finished_at,
            }
            diag_compact = tracer.build_compact_summary(snap["elapsed_ms"]) if tracer.enabled else None
            summary_payload: Dict[str, Any] = {
                "job_meta": job_meta_obj,
                "diagnostic_mode": bool(tracer.enabled),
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
                "errors": sanitized_overall,
                "error_details": snap["error_details"],
                "failed_shards_detail": failed_shards_detail,
                "fallback_reasons": fallback_reasons[:50],
                "logs": snap["logs"],
                "sidecar_stderr": snap["sidecar_stderr"],
            }
            if job_mode == "csv_export":
                summary_payload["files_written"] = len(snap.get("exported_files") or [])
                summary_payload["exported_files"] = snap.get("exported_files") or []
                summary_payload["route_mode"] = str(snap.get("route_mode") or "")
                summary_payload["csv_export_meta"] = dict(snap.get("csv_export_meta") or {})
            if diag_compact is not None:
                summary_payload["diagnostic_summary"] = diag_compact
            # 原子化落盘顺序：必须先完成 SQLite 任务终态更新、SHA-256 审计回执与诊断轨迹落盘，再切换 live.status，
            # 彻底杜绝 SSE 消费者在竞态窗口读到 status=running 或 receipt=None 的问题！
            with self.ctx.store.module_db(scope="private") as conn:
                conn.execute(
                    """
                    UPDATE plg_data_migrator_jobs
                    SET status = ?, done_tables = ?, done_shards = ?, failed_shards = ?,
                        total_rows = ?, total_bytes = ?, avg_mb_per_sec = ?, elapsed_ms = ?,
                        summary_json = ?, export_files_internal_json = ?, error_msg = ?, finished_at = ?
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
                        json.dumps(internal_export_files, ensure_ascii=False),
                        final_err_msg,
                        finished_at,
                        job_id,
                    ),
                )

            action_type = _job_action_type(job_mode)
            rcp = record_receipt(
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
            if tracer.enabled:
                try:
                    save_job_trace(
                        self.ctx.store,
                        job_id=job_id,
                        receipt_id=str(rcp.get("receipt_id") or ""),
                        tracer=tracer,
                        job_header={
                            "receipt_id": str(rcp.get("receipt_id") or ""),
                            "status": final_status,
                            "engine_used": snap["engine_used"],
                            "source_label": plan["source_summary"].get("name", ""),
                            "target_label": plan["target_summary"].get("name", ""),
                            "total_rows": snap["rows_done"],
                            "total_bytes": snap["bytes_done"],
                            "avg_mb_per_sec": snap["avg_mb_per_sec"],
                            "failed_shards": snap["failed_shards"],
                            "job_meta": job_meta_obj,
                        },
                        total_elapsed_ms=snap["elapsed_ms"],
                    )
                except Exception:
                    pass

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

    def resume_job(
        self,
        job_id: str,
        *,
        mode: str = "unfinished",
        run_sync: bool = False,
        diagnostic_mode: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """断点续跑：自动复用原任务配置并在非 fresh 模式下严格跳过清表/删表重建."""
        with self.ctx.store.module_db(scope="private") as conn:
            row = conn.execute("SELECT * FROM plg_data_migrator_jobs WHERE job_id = ?", (job_id,)).fetchone()
        if not row:
            raise ValueError(f"未找到历史任务记录: {job_id}")
        orig_cfg = json.loads(row["config_json"] or "{}")
        orig_cfg["run_sync"] = run_sync
        if diagnostic_mode is not None:
            orig_cfg["diagnostic_mode"] = bool(diagnostic_mode)
        else:
            orig_cfg.pop("diagnostic_mode", None)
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
        failed_shards_detail = summary.get("failed_shards_detail") or [
            s for s in shards if s.get("status") == "failed"
        ]
        unified_errors = collect_unified_error_details(
            {**summary, "failed_shards_detail": failed_shards_detail},
            fallback_error_msg=str(d.get("error_msg") or ""),
        )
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
            "diagnostic_mode": bool(summary.get("diagnostic_mode") or (summary.get("job_meta") or {}).get("diagnostic_mode")),
            "diagnostic_summary": summary.get("diagnostic_summary"),
            "job_meta": summary.get("job_meta") or {},
            "table_states": summary.get("tables") or [],
            "shards": shards,
            "failed_shards_detail": failed_shards_detail,
            "error_details": unified_errors,
            "fallback_reasons": summary.get("fallback_reasons") or [],
            "logs": summary.get("logs") or [],
            "sidecar_stderr": summary.get("sidecar_stderr") or [],
            "reconcile": reconcile,
            "receipt": receipt,
            "files_written": int(summary.get("files_written") or len(summary.get("exported_files") or [])),
            "exported_files": summary.get("exported_files") or [],
            "route_mode": str(summary.get("route_mode") or ""),
            "csv_export_meta": summary.get("csv_export_meta") or {},
            "error_msg": d.get("error_msg", ""),
            "started_at": d.get("started_at", ""),
            "finished_at": d.get("finished_at", ""),
        }

    def enrich_receipt_diagnostics(
        self,
        rcp: Dict[str, Any],
        *,
        include_trace: bool = False,
        max_events: int = 4000,
    ) -> Dict[str, Any]:
        """在不改动原始防篡改记录的前提下，为历史或新回执补齐关联分片错误、统一结构化诊断字段及底层诊断轨迹."""
        out = dict(rcp)
        summary = dict(rcp.get("summary") or {})
        jid = str(rcp.get("job_id") or "").strip()
        if jid and not summary.get("failed_shards_detail"):
            try:
                with self.ctx.store.module_db(scope="private") as conn:
                    frows = conn.execute(
                        """
                        SELECT shard_id, table_key, shard_idx, shard_label, predicate_sql,
                               partition_name, status, rows_done, bytes_done, elapsed_ms, error_msg, updated_at
                        FROM plg_data_migrator_shards
                        WHERE job_id = ? AND status = 'failed'
                        ORDER BY table_key, shard_idx
                        """,
                        (jid,),
                    ).fetchall()
                    if frows:
                        summary["failed_shards_detail"] = [dict(r) for r in frows]
            except Exception:
                pass
        if not summary.get("error_details"):
            summary["error_details"] = collect_unified_error_details(summary)
        out["summary"] = summary
        if include_trace:
            trace_key = jid or str(rcp.get("receipt_id") or "").strip()
            trace_bundle = load_job_trace(self.ctx.store, trace_key, max_events=max_events)
            if trace_bundle is not None:
                out["diagnostic_trace"] = trace_bundle
        return out

    def get_diagnostic_report(
        self,
        job_or_receipt_id: str,
        *,
        include_trace: bool = True,
        max_events: int = 4000,
    ) -> Dict[str, Any]:
        """按 job_id 或 receipt_id 返回完整归一化诊断报告对象（支持运行中实时抓取与已完工回执，供弹窗与导出共用）."""
        key = str(job_or_receipt_id or "").strip()
        if not key:
            raise ValueError("缺少 job_id 或 receipt_id")
        with _LIVE_JOBS_LOCK:
            live = _LIVE_JOBS.get(key)
        if live is not None:
            snap = live.snapshot()
            if snap.get("status") == "running":
                live_summary: Dict[str, Any] = {
                    "job_meta": {
                        "job_mode": snap.get("job_mode", "db2db"),
                        "diagnostic_mode": bool(snap.get("diagnostic_mode")),
                    },
                    "diagnostic_mode": bool(snap.get("diagnostic_mode")),
                    "total_tables": snap.get("total_tables", 0),
                    "done_tables": snap.get("done_tables", 0),
                    "total_shards": snap.get("total_shards", 0),
                    "done_shards": snap.get("done_shards", 0),
                    "failed_shards": snap.get("failed_shards", 0),
                    "total_rows": snap.get("rows_done", 0),
                    "total_bytes": snap.get("bytes_done", 0),
                    "avg_mb_per_sec": snap.get("avg_mb_per_sec", 0.0),
                    "tables": snap.get("table_states") or [],
                    "errors": [snap["error_msg"]] if snap.get("error_msg") else [],
                    "error_details": snap.get("error_details") or [],
                    "failed_shards_detail": [s for s in (snap.get("shards") or []) if s.get("status") == "failed"],
                    "fallback_reasons": [],
                    "logs": snap.get("logs") or [],
                    "sidecar_stderr": snap.get("sidecar_stderr") or [],
                }
                out_live: Dict[str, Any] = {
                    "receipt_id": "",
                    "job_id": snap.get("job_id") or key,
                    "action_type": _job_action_type(str(snap.get("job_mode") or "db2db")),
                    "engine_used": snap.get("engine_used", ""),
                    "source_label": snap.get("src_label", ""),
                    "target_label": snap.get("tgt_label", ""),
                    "status": "running",
                    "elapsed_ms": snap.get("elapsed_ms", 0),
                    "summary": live_summary,
                    "reconcile": {},
                    "sha256_digest": "",
                    "digest_valid": False,
                    "created_at": "",
                }
                if include_trace and live.diag_tracer is not None and live.diag_tracer.enabled:
                    out_live["diagnostic_trace"] = live.diag_tracer.build_full_trace_bundle(
                        snap.get("elapsed_ms", 0),
                        max_events=max_events,
                    )
                    live_summary["diagnostic_summary"] = live.diag_tracer.build_compact_summary(snap.get("elapsed_ms", 0))
                return out_live

        rcp = get_receipt(self.ctx.store, key)
        if rcp is not None:
            return self.enrich_receipt_diagnostics(rcp, include_trace=include_trace, max_events=max_events)
        detail = self.get_job_detail(key)
        if isinstance(detail.get("receipt"), dict) and detail["receipt"].get("receipt_id"):
            return self.enrich_receipt_diagnostics(detail["receipt"], include_trace=include_trace, max_events=max_events)
        summary_obj = {
            "job_meta": detail.get("job_meta") or {
                "job_mode": detail.get("job_mode", "db2db"),
                "write_mode": detail.get("write_mode", "append"),
                "perf_preset": detail.get("perf_preset", "balanced"),
                "diagnostic_mode": bool(detail.get("diagnostic_mode")),
                "started_at": detail.get("started_at", ""),
                "finished_at": detail.get("finished_at", ""),
            },
            "diagnostic_mode": bool(detail.get("diagnostic_mode")),
            "diagnostic_summary": detail.get("diagnostic_summary"),
            "total_tables": detail.get("total_tables", 0),
            "done_tables": detail.get("done_tables", 0),
            "total_shards": detail.get("total_shards", 0),
            "done_shards": detail.get("done_shards", 0),
            "failed_shards": detail.get("failed_shards", 0),
            "total_rows": detail.get("rows_done", 0),
            "total_bytes": detail.get("bytes_done", 0),
            "avg_mb_per_sec": detail.get("avg_mb_per_sec", 0.0),
            "tables": detail.get("table_states") or [],
            "errors": [detail["error_msg"]] if detail.get("error_msg") else [],
            "error_details": detail.get("error_details") or [],
            "failed_shards_detail": detail.get("failed_shards_detail") or [
                s for s in (detail.get("shards") or []) if s.get("status") == "failed"
            ],
            "fallback_reasons": detail.get("fallback_reasons") or [],
            "logs": detail.get("logs") or [],
            "sidecar_stderr": detail.get("sidecar_stderr") or [],
        }
        if not summary_obj["error_details"]:
            summary_obj["error_details"] = collect_unified_error_details(
                summary_obj, fallback_error_msg=str(detail.get("error_msg") or "")
            )
        out_job: Dict[str, Any] = {
            "receipt_id": "",
            "job_id": detail.get("job_id") or key,
            "action_type": _job_action_type(str(detail.get("job_mode") or "db2db")),
            "engine_used": detail.get("engine_used", ""),
            "source_label": detail.get("src_label", ""),
            "target_label": detail.get("tgt_label", ""),
            "status": detail.get("status", ""),
            "elapsed_ms": detail.get("elapsed_ms", 0),
            "summary": summary_obj,
            "reconcile": detail.get("reconcile") or {},
            "sha256_digest": "",
            "digest_valid": False,
            "created_at": detail.get("finished_at") or detail.get("started_at") or "",
        }
        if include_trace:
            tb = load_job_trace(self.ctx.store, str(detail.get("job_id") or key), max_events=max_events)
            if tb is not None:
                out_job["diagnostic_trace"] = tb
        return out_job

    def export_diagnostic_jsonl(self, job_or_receipt_id: str, *, scope: str = "all") -> str:
        """导出零截断 JSONL 底层执行明细流（支持运行中任务、已存 Gzip 轨迹及普通任务兜底）."""
        key = str(job_or_receipt_id or "").strip()
        if not key:
            raise ValueError("缺少 job_id 或 receipt_id")
        with _LIVE_JOBS_LOCK:
            live = _LIVE_JOBS.get(key)
        if live is not None and live.diag_tracer is not None and live.diag_tracer.enabled:
            snap = live.snapshot()
            if snap.get("status") == "running":
                return live.diag_tracer.render_jsonl(
                    {
                        "status": "running",
                        "engine_used": snap.get("engine_used", ""),
                        "source_label": snap.get("src_label", ""),
                        "target_label": snap.get("tgt_label", ""),
                    },
                    snap.get("elapsed_ms", 0),
                    scope=scope,
                )
        stored = load_job_trace_jsonl_text(self.ctx.store, key, scope=scope)
        if stored is not None:
            return stored
        rcp = get_receipt(self.ctx.store, key)
        if rcp and rcp.get("job_id"):
            stored = load_job_trace_jsonl_text(self.ctx.store, str(rcp["job_id"]), scope=scope)
            if stored is not None:
                return stored
        report = self.get_diagnostic_report(key, include_trace=False)
        return render_fallback_jsonl_from_report(report, scope=scope)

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
            row_job_mode = str(row["job_mode"] or cfg.get("job_mode") or "db2db").strip().lower()
            if row_job_mode == "csv_export":
                src_conn_id_e = str(cfg.get("src_conn_id") or row["src_conn_id"] or "")
                if not src_conn_id_e:
                    raise ValueError("CSV 导出验收缺少源数据库连接")
                variables = dict(cfg.get("variables") or {})
                summary = json.loads(row["summary_json"] or "{}")
                t_states = list(summary.get("tables") or [])
                cfg_tables = self._normalize_csv_export_tables(cfg)
                src_prof_e = self.ctx.connection_hub.require_profile(src_conn_id_e)
                def_sch = str(getattr(src_prof_e, "default_schema", "") or "main")
                t0_exp_rec = time.perf_counter()
                results = []
                all_ok = True
                for idx_t, ts in enumerate(t_states):
                    t_cfg = cfg_tables[idx_t] if idx_t < len(cfg_tables) else {}
                    t_sql = str(t_cfg.get("source_sql") or "").strip()
                    t_key = str(ts.get("table_key") or "").strip()
                    if "." in t_key and not t_sql:
                        s_sch, s_tbl = t_key.split(".", 1)
                    else:
                        s_sch = str(t_cfg.get("src_schema") or def_sch)
                        s_tbl = str(t_cfg.get("src_table") or t_key)
                    r = reconcile_source_against_exported(
                        self.ctx,
                        src_conn_id=src_conn_id_e,
                        src_schema=s_sch,
                        src_table=s_tbl,
                        exported_rows=int(ts.get("rows_done") or 0),
                        src_where=str(t_cfg.get("where_sql") or ""),
                        source_sql=t_sql,
                        row_limit=int(t_cfg.get("row_limit") or 0),
                        variables=variables,
                    )
                    if not r["matched"]:
                        all_ok = False
                    results.append(r)
                elapsed_ms = int((time.perf_counter() - t0_exp_rec) * 1000)
                reconcile_obj = {
                    "ok": True,
                    "matched": all_ok,
                    "elapsed_ms": elapsed_ms,
                    "tables": results,
                    "checked_at": _now_str(),
                }
                with self.ctx.store.module_db(scope="private") as conn:
                    conn.execute(
                        "UPDATE plg_data_migrator_jobs SET reconcile_json = ? WHERE job_id = ?",
                        (json.dumps(reconcile_obj, ensure_ascii=False), job_id),
                    )
                attach_reconcile_to_receipt(self.ctx.store, job_id, reconcile_obj)
                record_receipt(
                    self.ctx.store,
                    action_type="reconcile",
                    status="matched" if all_ok else "diff",
                    job_id=job_id,
                    engine_used="reconciler",
                    source_label=getattr(src_prof_e, "name", src_conn_id_e),
                    target_label=str(row["tgt_label"] or "CSV 导出"),
                    elapsed_ms=elapsed_ms,
                    summary={"table_count": len(results), "matched": all_ok},
                    reconcile=reconcile_obj,
                )
                return reconcile_obj
            if row_job_mode == "csv_import":
                tgt_conn_id = str(cfg.get("tgt_conn_id") or row["tgt_conn_id"] or "")
                if not tgt_conn_id:
                    raise ValueError("CSV 导入验收缺少目标数据库连接")
                variables = dict(cfg.get("variables") or {})
                summary = json.loads(row["summary_json"] or "{}")
                t_states = list(summary.get("tables") or [])
                cfg_tables = list(cfg.get("tables") or [])
                tgt_prof = self.ctx.connection_hub.require_profile(tgt_conn_id)
                def_sch = str(getattr(tgt_prof, "default_schema", "") or "main")
                t0_csv_rec = time.perf_counter()
                results = []
                all_ok = True
                for idx_t, ts in enumerate(t_states):
                    t_cfg = cfg_tables[idx_t] if idx_t < len(cfg_tables) else {}
                    tgt_key = str(ts.get("tgt_key") or "").strip()
                    if "." in tgt_key:
                        t_sch, t_tbl = tgt_key.split(".", 1)
                    else:
                        t_sch = str(t_cfg.get("tgt_schema") or def_sch)
                        t_tbl = tgt_key or str(t_cfg.get("tgt_table") or "")
                    wm = str(t_cfg.get("write_mode") or cfg.get("write_mode") or "append").strip().lower()
                    tw = str(t_cfg.get("tgt_where_sql") or t_cfg.get("delete_where_sql") or "").strip()
                    r = reconcile_target_against_expected(
                        self.ctx,
                        source_key=str(ts.get("table_key") or f"csv.file_{idx_t + 1}"),
                        tgt_conn_id=tgt_conn_id,
                        tgt_schema=t_sch,
                        tgt_table=t_tbl,
                        expected_rows=int(ts.get("rows_done") or 0),
                        allow_preexisting_rows=(wm in ("append", "upsert")),
                        tgt_where=tw,
                        variables=variables,
                    )
                    if not r["matched"]:
                        all_ok = False
                    results.append(r)
                elapsed_ms = int((time.perf_counter() - t0_csv_rec) * 1000)
                reconcile_obj = {
                    "ok": True,
                    "matched": all_ok,
                    "elapsed_ms": elapsed_ms,
                    "tables": results,
                    "checked_at": _now_str(),
                }
                with self.ctx.store.module_db(scope="private") as conn:
                    conn.execute(
                        "UPDATE plg_data_migrator_jobs SET reconcile_json = ? WHERE job_id = ?",
                        (json.dumps(reconcile_obj, ensure_ascii=False), job_id),
                    )
                attach_reconcile_to_receipt(self.ctx.store, job_id, reconcile_obj)
                record_receipt(
                    self.ctx.store,
                    action_type="reconcile",
                    status="matched" if all_ok else "diff",
                    job_id=job_id,
                    engine_used="reconciler",
                    source_label=str(row["src_label"] or "本地 CSV"),
                    target_label=getattr(tgt_prof, "name", tgt_conn_id),
                    elapsed_ms=elapsed_ms,
                    summary={"table_count": len(results), "matched": all_ok},
                    reconcile=reconcile_obj,
                )
                return reconcile_obj
            plan = self.preflight(cfg)
            src_conn_id = str(cfg.get("src_conn_id") or "")
            tgt_conn_id = str(cfg.get("tgt_conn_id") or "")
            variables = dict(cfg.get("variables") or {})
            for t in plan["tables"]:
                col_map = {
                    c["source_column"]: c["target_column"]
                    for c in t["column_mappings"]
                    if c.get("keep", True) and c.get("target_column") and not c.get("target_col_missing")
                }
                col_map_ci = {k.lower(): (k, v) for k, v in col_map.items()}
                sum_pairs = []
                for sc in t.get("reconcile_columns") or []:
                    hit = col_map_ci.get(str(sc).lower())
                    if hit:
                        sum_pairs.append({"source_column": hit[0], "target_column": hit[1]})
                tables.append(
                    {
                        "src_schema": t["src_schema"],
                        "src_table": t["src_table"],
                        "tgt_schema": t["tgt_schema"],
                        "tgt_table": t["tgt_table"],
                        "where_sql": t.get("where_sql") or "",
                        "tgt_where_sql": t.get("tgt_where_sql") or t.get("delete_where_sql") or t.get("where_sql") or "",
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
            csv_opts_saved = json.loads(tr.get("csv_options_json") or "{}")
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
                    "tgt_where_sql": str(tr.get("tgt_where_sql") or ""),
                    "shard_strategy": tr["shard_strategy"],
                    "shard_column": tr["shard_column"],
                    "shard_count": int(tr.get("shard_count") or 0),
                    "custom_predicates": json.loads(tr.get("custom_predicates_json") or "[]"),
                    "key_columns": json.loads(tr.get("key_columns_json") or "[]"),
                    "upsert_conflict_mode": str(tr.get("upsert_conflict_mode") or "update").strip().lower(),
                    "column_mappings": json.loads(tr.get("column_mappings_json") or "[]"),
                    "derived_columns": json.loads(tr.get("derived_columns_json") or "[]"),
                    "reconcile_columns": json.loads(tr.get("reconcile_columns_json") or "[]"),
                    "auto_create_target": bool(tr.get("auto_create_target", 1)),
                    "mapping_source": str(tr.get("mapping_source") or ""),
                    "compare_table_key": str(tr.get("compare_table_key") or ""),
                    "compare_link_id": str(tr.get("compare_link_id") or ""),
                    "compare_reversed": bool(tr.get("compare_reversed", 0)),
                    "csv_path": str(csv_opts_saved.get("file_path") or ""),
                    "csv_options": csv_opts_saved,
                    "source_sql": str(csv_opts_saved.get("source_sql") or ""),
                    "row_limit": int(csv_opts_saved.get("row_limit") or 0),
                    "output_filename": str(csv_opts_saved.get("output_filename") or ""),
                    "csv_export_options": dict(csv_opts_saved.get("csv_export_options") or {}),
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
            adv_loaded = json.loads(p.get("advanced_json") or "{}")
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
                    "advanced": adv_loaded,
                    "csv_export_options": dict(adv_loaded.get("csv_export_options") or {}),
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
        tables = self._normalize_csv_export_tables(req) if str(req.get("job_mode") or "").lower() == "csv_export" else list(req.get("tables") or [])
        adv_to_save = dict(req.get("advanced") or {})
        raw_exp_opts = req.get("csv_export_options") or adv_to_save.get("csv_export_options")
        if isinstance(raw_exp_opts, dict) and raw_exp_opts:
            clean_exp_opts = dict(raw_exp_opts)
            op = str(clean_exp_opts.get("output_path") or "").strip()
            if op and _is_under_private_dir(self.ctx.store, op):
                clean_exp_opts["output_path"] = ""
                clean_exp_opts["output_mode"] = "managed"
            adv_to_save["csv_export_options"] = clean_exp_opts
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
                    json.dumps(adv_to_save, ensure_ascii=False),
                    created_at,
                    now_s,
                ),
            )
            conn.execute("DELETE FROM plg_data_migrator_plan_tables WHERE plan_id = ?", (plan_id,))
            for seq, t in enumerate(tables):
                item_id = f"{plan_id}_T{seq:03d}"
                raw_ac = t.get("auto_create_target")
                ac_int = 1 if (True if raw_ac is None else bool(raw_ac)) else 0
                csv_opts_to_save = dict(t.get("csv_options") or {})
                if t.get("csv_path") and not csv_opts_to_save.get("file_path"):
                    csv_opts_to_save["file_path"] = str(t.get("csv_path"))
                if t.get("source_sql"):
                    csv_opts_to_save["source_sql"] = str(t.get("source_sql"))
                if int(t.get("row_limit") or 0) > 0:
                    csv_opts_to_save["row_limit"] = int(t.get("row_limit") or 0)
                if t.get("output_filename"):
                    csv_opts_to_save["output_filename"] = str(t.get("output_filename"))
                if isinstance(t.get("csv_export_options"), dict) and t.get("csv_export_options"):
                    te_opts = dict(t["csv_export_options"])
                    top_p = str(te_opts.get("output_path") or "").strip()
                    if top_p and _is_under_private_dir(self.ctx.store, top_p):
                        te_opts["output_path"] = ""
                        te_opts["output_mode"] = "managed"
                    csv_opts_to_save["csv_export_options"] = te_opts
                raw_t_conflict = str(
                    t.get("upsert_conflict_mode") or adv_to_save.get("upsert_conflict_mode") or "update"
                ).strip().lower()
                t_conflict_mode = "skip" if raw_t_conflict == "skip" else "update"
                conn.execute(
                    """
                    INSERT INTO plg_data_migrator_plan_tables (
                        item_id, plan_id, seq_no, src_schema, src_table, tgt_schema, tgt_table,
                        write_mode, where_sql, delete_where_sql, tgt_where_sql, shard_strategy, shard_column,
                        shard_count, custom_predicates_json, key_columns_json, upsert_conflict_mode,
                        column_mappings_json, derived_columns_json, reconcile_columns_json, auto_create_target,
                        mapping_source, compare_table_key, compare_link_id, compare_reversed, csv_options_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        str(t.get("tgt_where_sql") or t.get("delete_where_sql") or ""),
                        str(t.get("shard_strategy") or "auto"),
                        str(t.get("shard_column") or ""),
                        int(t.get("shard_count") or 0),
                        json.dumps(t.get("custom_predicates") or [], ensure_ascii=False),
                        json.dumps(t.get("key_columns") or [], ensure_ascii=False),
                        t_conflict_mode,
                        json.dumps(t.get("column_mappings") or [], ensure_ascii=False),
                        json.dumps(t.get("derived_columns") or [], ensure_ascii=False),
                        json.dumps(t.get("reconcile_columns") or [], ensure_ascii=False),
                        ac_int,
                        str(t.get("mapping_source") or ""),
                        str(t.get("compare_table_key") or ""),
                        str(t.get("compare_link_id") or ""),
                        1 if t.get("compare_reversed") else 0,
                        json.dumps(csv_opts_to_save, ensure_ascii=False),
                    ),
                )
        self.ctx.store.save_meta("data_migrator_last_plan_id", plan_id)
        return self.get_plan(plan_id)

    def refresh_plan_from_compare(self, plan_id: str) -> Dict[str, Any]:
        """按需从「数据对比」最新映射刷新方案集快照（保留原脱敏规则、显式源端表达式与分片/写入配置）."""
        plan = self.get_plan(plan_id)
        if str(plan.get("job_mode") or "db2db") != "db2db":
            raise ValueError("仅「库到库同步」方案支持从数据对比刷新映射")

        updated_tables: List[Dict[str, Any]] = []
        refreshed_count = 0
        missing_keys: List[str] = []

        for t in plan.get("tables") or []:
            ck = str(t.get("compare_table_key") or "").strip()
            rev = bool(t.get("compare_reversed", False))
            if not ck:
                # 若方案未显式记录 compare_table_key，尝试静默按库对+源表匹配一次
                cands = find_matching_compare_pairs(
                    self.ctx,
                    src_conn_id=str(plan.get("src_conn_id") or ""),
                    tgt_conn_id=str(plan.get("tgt_conn_id") or ""),
                    src_schema=str(t.get("src_schema") or ""),
                    src_table=str(t.get("src_table") or ""),
                )
                if cands:
                    ck = str(cands[0].get("std_table_key") or "")
                    rev = bool(cands[0].get("reversed", False))
            if not ck:
                updated_tables.append(t)
                continue

            built = build_table_spec_from_compare_pair(
                self.ctx,
                ck,
                reversed_direction=rev,
                src_conn_id=str(plan.get("src_conn_id") or ""),
                tgt_conn_id=str(plan.get("tgt_conn_id") or ""),
            )
            if not built:
                missing_keys.append(ck)
                updated_tables.append(t)
                continue

            fresh = built["table_spec"]
            # 保留用户在原方案中手工配置的脱敏规则与源端显式转换表达式
            old_col_by_src = {
                str(c.get("source_column") or "").lower(): c
                for c in (t.get("column_mappings") or [])
                if c.get("source_column")
            }
            merged_cols = []
            for fc in fresh.get("column_mappings") or []:
                old_c = old_col_by_src.get(str(fc.get("source_column") or "").lower())
                if old_c:
                    fc = {
                        **fc,
                        "mask_rule": old_c.get("mask_rule") or fc.get("mask_rule", "none"),
                        "source_expr": old_c.get("source_expr") or fc.get("source_expr", ""),
                    }
                merged_cols.append(fc)

            updated_tables.append(
                {
                    **t,
                    "src_schema": fresh["src_schema"],
                    "src_table": fresh["src_table"],
                    "tgt_schema": fresh["tgt_schema"],
                    "tgt_table": fresh["tgt_table"],
                    "where_sql": fresh["where_sql"] or t.get("where_sql", ""),
                    "delete_where_sql": fresh["delete_where_sql"] or t.get("delete_where_sql", ""),
                    "tgt_where_sql": fresh["tgt_where_sql"] or t.get("tgt_where_sql", ""),
                    "key_columns": fresh["key_columns"] or t.get("key_columns", []),
                    "column_mappings": merged_cols,
                    "mapping_source": fresh["mapping_source"],
                    "compare_table_key": fresh["compare_table_key"],
                    "compare_link_id": fresh["compare_link_id"],
                    "compare_reversed": fresh["compare_reversed"],
                }
            )
            refreshed_count += 1

        saved = self.save_plan({**plan, "plan_id": plan_id, "tables": updated_tables})
        return {
            "ok": True,
            "plan": saved,
            "refreshed_count": refreshed_count,
            "total_tables": len(updated_tables),
            "missing_compare_keys": missing_keys,
        }

    def delete_plan(self, plan_id: str) -> bool:
        with self.ctx.store.module_db(scope="workspace") as conn:
            conn.execute("DELETE FROM plg_data_migrator_plan_tables WHERE plan_id = ?", (plan_id,))
            conn.execute("DELETE FROM plg_data_migrator_schedules WHERE plan_id = ?", (plan_id,))
            cur = conn.execute("DELETE FROM plg_data_migrator_plans WHERE plan_id = ?", (plan_id,))
            return bool(cur.rowcount)

    def run_plan(
        self,
        plan_id: str,
        *,
        variables: Optional[Dict[str, Any]] = None,
        run_sync: bool = False,
        diagnostic_mode: Optional[bool] = None,
    ) -> Dict[str, Any]:
        plan = self.get_plan(plan_id)
        merged_vars = dict(plan.get("variables") or {})
        merged_vars.update(variables or {})
        req: Dict[str, Any] = {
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
            "csv_export_options": plan.get("csv_export_options") or (plan.get("advanced") or {}).get("csv_export_options") or {},
            "tables": plan["tables"],
            "run_sync": run_sync,
        }
        if diagnostic_mode is not None:
            req["diagnostic_mode"] = bool(diagnostic_mode)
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
