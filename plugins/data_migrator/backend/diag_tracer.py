"""Data.O.G「数据迁移」插件底层诊断模式追踪器、性能瓶颈剖析与私有压缩轨迹存储 (diag_tracer.py).

核心设计：
1. 诊断模式关闭 (enabled=False) 时热路径零开销；开启 (enabled=True) 时统一采集 Rust Sidecar 与 Python 内置通道的底层执行明细：
   - 前置体检/元数据探测/分片规划耗时与 SQL；
   - 连接建连、握手协议/TLS/认证方式、连接池排队与令牌等待；
   - 目标建表/清理/临时表创建与合并/索引卸建与恢复耗时；
   - 源端查询启动 (TTFB/ExecuteStatement)、分页拉取 (FetchResults/COPY OUT/游标)、慢页与降级；
   - 背压等待、内存缓冲峰值、硬盘临时中转溢出与回读耗时；
   - 脱敏/列转换耗时；
   - 目标端批量写入、COPY IN 提交窗口、星环超向量 explode/UNION ALL 切换、批折半、同分区锁等待、Stargate 20014 补分区、锁冲突退避重试、Doris Stream Load 回退；
   - 周期性吞吐/并发/队列/内存/盘中转时间序列采样；
   - 全量分片画像 (成功 + 慢片 + 失败分片)。
2. 全部文本、SQL、元数据经过严格脱敏，绝不记录数据库密码、令牌或 Data.O.G Layer 2 私有物理目录。
3. 完整事件流以 Gzip 压缩 JSONL 存储在 Layer 2 私有表 `plg_data_migrator_diag_traces`（自动滚动清理），
   审计回执 `summary_json` 仅存轻量 `diagnostic_summary` 摘要，保证「历史回执」列表毫秒级加载。
"""

from __future__ import annotations

import datetime
import gzip
import json
import os
import platform
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .diagnostics import now_ts_str, sanitize_diagnostic_text, stage_label
from .planner import _detect_host_total_ram_mb
from .sidecar_bridge import get_setting, save_setting

SETTING_DIAG_ENABLED = "diagnostic_mode_enabled"
SETTING_DIAG_SLOW_MS = "diagnostic_slow_threshold_ms"
SETTING_DIAG_SAMPLE_MS = "diagnostic_sample_interval_ms"
SETTING_DIAG_CAPTURE_SQL = "diagnostic_capture_sql_preview"

DEFAULT_SLOW_THRESHOLD_MS = 1000
DEFAULT_SAMPLE_INTERVAL_MS = 1000
MAX_IN_MEMORY_EVENTS = 12_000
MAX_TELEMETRY_SAMPLES = 2_000
MAX_STORED_TRACES = 30
MAX_TOTAL_TRACE_BYTES = 64 * 1024 * 1024  # 64 MB compressed cap

_PLUGIN_VERSION_CACHE: Optional[str] = None


def _get_plugin_version() -> str:
    global _PLUGIN_VERSION_CACHE
    if _PLUGIN_VERSION_CACHE is not None:
        return _PLUGIN_VERSION_CACHE
    try:
        manifest_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "plugin.json",
        )
        with open(manifest_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        _PLUGIN_VERSION_CACHE = str(data.get("version") or "1.7.0")
    except Exception:
        _PLUGIN_VERSION_CACHE = "1.7.0"
    return _PLUGIN_VERSION_CACHE


def _now_ms_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def preview_sql_text(sql: Any, *, capture_sql: bool = True, secrets: Sequence[str] = ()) -> Tuple[str, int]:
    raw = str(sql or "").strip()
    if not raw:
        return "", 0
    clean = sanitize_diagnostic_text(raw, secrets=secrets)
    byte_len = len(clean.encode("utf-8"))
    if not capture_sql:
        return "", byte_len
    max_head = 1200
    max_tail = 280
    if len(clean) <= max_head + max_tail + 40:
        return clean, byte_len
    return f"{clean[:max_head]} ... /* truncated, total {byte_len} bytes */ ... {clean[-max_tail:]}", byte_len


def _parse_bool(raw: Any, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    s = str(raw).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return default


def _parse_int_clamped(raw: Any, default: int, lo: int, hi: int) -> int:
    try:
        val = int(raw)
    except Exception:
        return default
    return max(lo, min(hi, val))


def get_diag_storage_stats(store: Any) -> Dict[str, Any]:
    try:
        with store.module_db(scope="private") as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt,
                       COALESCE(SUM(raw_bytes), 0) AS raw_b,
                       COALESCE(SUM(compressed_bytes), 0) AS comp_b
                FROM plg_data_migrator_diag_traces
                """
            ).fetchone()
        if row:
            return {
                "trace_count": int(row["cnt"] or 0),
                "total_raw_bytes": int(row["raw_b"] or 0),
                "total_compressed_bytes": int(row["comp_b"] or 0),
            }
    except Exception:
        pass
    return {"trace_count": 0, "total_raw_bytes": 0, "total_compressed_bytes": 0}


def get_diagnostic_settings(store: Any) -> Dict[str, Any]:
    enabled = _parse_bool(get_setting(store, SETTING_DIAG_ENABLED, "0"), default=False)
    slow_ms = _parse_int_clamped(get_setting(store, SETTING_DIAG_SLOW_MS, str(DEFAULT_SLOW_THRESHOLD_MS)), DEFAULT_SLOW_THRESHOLD_MS, 50, 60_000)
    sample_ms = _parse_int_clamped(get_setting(store, SETTING_DIAG_SAMPLE_MS, str(DEFAULT_SAMPLE_INTERVAL_MS)), DEFAULT_SAMPLE_INTERVAL_MS, 250, 10_000)
    capture_sql = _parse_bool(get_setting(store, SETTING_DIAG_CAPTURE_SQL, "1"), default=True)
    storage = get_diag_storage_stats(store)
    return {
        "enabled": enabled,
        "slow_threshold_ms": slow_ms,
        "sample_interval_ms": sample_ms,
        "capture_sql_preview": capture_sql,
        **storage,
    }


def update_diagnostic_settings(
    store: Any,
    *,
    enabled: Optional[bool] = None,
    slow_threshold_ms: Optional[int] = None,
    sample_interval_ms: Optional[int] = None,
    capture_sql_preview: Optional[bool] = None,
) -> Dict[str, Any]:
    if enabled is not None:
        save_setting(store, SETTING_DIAG_ENABLED, "1" if enabled else "0")
    if slow_threshold_ms is not None:
        save_setting(store, SETTING_DIAG_SLOW_MS, str(_parse_int_clamped(slow_threshold_ms, DEFAULT_SLOW_THRESHOLD_MS, 50, 60_000)))
    if sample_interval_ms is not None:
        save_setting(store, SETTING_DIAG_SAMPLE_MS, str(_parse_int_clamped(sample_interval_ms, DEFAULT_SAMPLE_INTERVAL_MS, 250, 10_000)))
    if capture_sql_preview is not None:
        save_setting(store, SETTING_DIAG_CAPTURE_SQL, "1" if capture_sql_preview else "0")
    return get_diagnostic_settings(store)


def resolve_effective_diagnostic_config(store: Any, req: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """合并全局诊断模式开关与单次任务/方案覆盖配置。
    规则：
    - 若请求显式指定 `diagnostic_mode` (bool)，直接生效；
    - 否则只要全局「诊断模式」已开启或 `advanced.diagnostic_mode` 为真，均自动启用（确保用户开启诊断模式后点击续跑/重跑旧方案立即生效）。
    """
    g = get_diagnostic_settings(store)
    r = req if isinstance(req, dict) else {}
    adv = r.get("advanced") if isinstance(r.get("advanced"), dict) else {}

    if r.get("diagnostic_mode") is not None:
        enabled = bool(r.get("diagnostic_mode"))
    else:
        enabled = bool(g["enabled"]) or bool(adv.get("diagnostic_mode"))

    slow_ms = _parse_int_clamped(
        adv.get("diagnostic_slow_threshold_ms") if adv.get("diagnostic_slow_threshold_ms") is not None else g["slow_threshold_ms"],
        g["slow_threshold_ms"],
        50,
        60_000,
    )
    sample_ms = _parse_int_clamped(
        adv.get("diagnostic_sample_interval_ms") if adv.get("diagnostic_sample_interval_ms") is not None else g["sample_interval_ms"],
        g["sample_interval_ms"],
        250,
        10_000,
    )
    capture_sql = (
        bool(adv["diagnostic_capture_sql_preview"])
        if adv.get("diagnostic_capture_sql_preview") is not None
        else bool(g["capture_sql_preview"])
    )
    return {
        "enabled": enabled,
        "slow_threshold_ms": slow_ms,
        "sample_interval_ms": sample_ms,
        "capture_sql_preview": capture_sql,
    }


def collect_environment_snapshot(
    *,
    sidecar_status: Optional[Dict[str, Any]] = None,
    perf_cfg: Optional[Dict[str, Any]] = None,
    eff_table_conc: int = 1,
) -> Dict[str, Any]:
    sc = sidecar_status or {}
    return {
        "os": platform.system(),
        "os_release": platform.release()[:60],
        "arch": platform.machine(),
        "cpu_count": max(1, os.cpu_count() or 1),
        "host_ram_mb": _detect_host_total_ram_mb(),
        "python_version": platform.python_version(),
        "plugin_version": _get_plugin_version(),
        "sidecar_available": bool(sc.get("available")),
        "sidecar_version": str(sc.get("version") or ""),
        "sidecar_source": str(sc.get("source") or ""),
        "effective_table_concurrency": int(eff_table_conc or 1),
        "perf_config": dict(perf_cfg or {}),
    }


def _sanitize_meta(obj: Any, secrets: Sequence[str]) -> Any:
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, str):
        return sanitize_diagnostic_text(obj, secrets=secrets)[:600]
    if isinstance(obj, list):
        return [_sanitize_meta(x, secrets) for x in obj[:32]]
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in list(obj.items())[:32]:
            ks = str(k)
            if any(tok in ks.lower() for tok in ("password", "passwd", "secret", "token", "api_key")):
                out[ks] = "***"
            else:
                out[ks] = _sanitize_meta(v, secrets)
        return out
    return sanitize_diagnostic_text(str(obj), secrets=secrets)[:300]


class _OpBucket:
    __slots__ = ("stage", "op", "count", "total_ms", "max_ms", "slow_count", "error_count", "rows", "bytes", "samples_ms")

    def __init__(self, stage: str, op: str) -> None:
        self.stage = stage
        self.op = op
        self.count = 0
        self.total_ms = 0
        self.max_ms = 0
        self.slow_count = 0
        self.error_count = 0
        self.rows = 0
        self.bytes = 0
        self.samples_ms: List[int] = []

    def add(self, duration_ms: int, is_slow: bool, is_error: bool, rows: int, nbytes: int) -> None:
        d = max(0, int(duration_ms or 0))
        self.count += 1
        self.total_ms += d
        if d > self.max_ms:
            self.max_ms = d
        if is_slow:
            self.slow_count += 1
        if is_error:
            self.error_count += 1
        self.rows += max(0, int(rows or 0))
        self.bytes += max(0, int(nbytes or 0))
        if len(self.samples_ms) < 256:
            self.samples_ms.append(d)
        else:
            idx = self.count % 256
            if d > self.samples_ms[idx] or (self.count % 7 == 0):
                self.samples_ms[idx] = d

    def merge_rust(self, item: Dict[str, Any]) -> None:
        cnt = int(item.get("count") or 0)
        tot = int(item.get("total_ms") or 0)
        mx = int(item.get("max_ms") or 0)
        p95 = int(item.get("p95_ms") or 0)
        self.count += cnt
        self.total_ms += tot
        if mx > self.max_ms:
            self.max_ms = mx
        self.slow_count += int(item.get("slow_count") or 0)
        self.error_count += int(item.get("error_count") or 0)
        self.rows += int(item.get("rows") or 0)
        self.bytes += int(item.get("bytes") or 0)
        for v in (p95, mx):
            if v > 0 and len(self.samples_ms) < 256:
                self.samples_ms.append(v)

    def to_dict(self) -> Dict[str, Any]:
        s = sorted(self.samples_ms)
        p95 = s[min(len(s) - 1, int(round((len(s) - 1) * 0.95)))] if s else self.max_ms
        avg = round(self.total_ms / self.count, 1) if self.count > 0 else 0.0
        return {
            "stage": self.stage,
            "stage_label": stage_label(self.stage),
            "op": self.op,
            "count": self.count,
            "total_ms": self.total_ms,
            "avg_ms": avg,
            "p95_ms": p95,
            "max_ms": self.max_ms,
            "slow_count": self.slow_count,
            "error_count": self.error_count,
            "rows": self.rows,
            "bytes": self.bytes,
        }


class JobDiagnosticTracer:
    """单次迁移作业的线程安全底层诊断追踪与性能剖析引擎."""

    def __init__(
        self,
        job_id: str,
        *,
        enabled: bool = False,
        slow_threshold_ms: int = DEFAULT_SLOW_THRESHOLD_MS,
        sample_interval_ms: int = DEFAULT_SAMPLE_INTERVAL_MS,
        capture_sql: bool = True,
        secrets: Sequence[str] = (),
    ) -> None:
        self.job_id = str(job_id or "")
        self.enabled = bool(enabled)
        self.slow_threshold_ms = _parse_int_clamped(slow_threshold_ms, DEFAULT_SLOW_THRESHOLD_MS, 50, 60_000)
        self.sample_interval_ms = _parse_int_clamped(sample_interval_ms, DEFAULT_SAMPLE_INTERVAL_MS, 250, 10_000)
        self.capture_sql = bool(capture_sql)
        self._secrets: Tuple[str, ...] = tuple(str(s) for s in (secrets or ()) if len(str(s or "")) >= 3)
        self._lock = threading.Lock()
        self._started = time.perf_counter()
        self._seq = 0
        self._events: List[Dict[str, Any]] = []
        self._dropped_events = 0
        self._telemetry: List[Dict[str, Any]] = []
        self._shard_profiles: List[Dict[str, Any]] = []
        self._op_buckets: Dict[str, _OpBucket] = {}
        self._rust_op_merged_keys: set[str] = set()
        self._fast_sample_counts: Dict[str, int] = {}
        self._environment: Dict[str, Any] = {}
        self._peak_rss_mb = 0.0
        self._peak_buffer_mb = 0.0
        self._peak_spill_mb = 0.0
        self._peak_active_readers = 0
        self._peak_active_writers = 0
        self._peak_queue_depth = 0
        self._telemetry_seen = 0
        self._total_spilled_bytes = 0
        self._total_spill_chunks = 0
        self._slow_event_count = 0
        self._error_event_count = 0
        self._retry_count = 0
        self._fallback_count = 0

    def set_secrets(self, secrets: Sequence[str]) -> None:
        cleaned = tuple(str(s) for s in (secrets or ()) if len(str(s or "")) >= 3)
        with self._lock:
            self._secrets = cleaned

    def set_environment(self, env_dict: Dict[str, Any]) -> None:
        with self._lock:
            self._environment = _sanitize_meta(dict(env_dict or {}), self._secrets)

    def elapsed_ms(self) -> int:
        return int((time.perf_counter() - self._started) * 1000)

    def event_count(self) -> int:
        with self._lock:
            return len(self._events)

    def live_counters(self) -> Dict[str, int]:
        with self._lock:
            return {
                "events": len(self._events),
                "slow": self._slow_event_count,
                "errors": self._error_event_count,
                "retries": self._retry_count,
                "fallbacks": self._fallback_count,
            }

    def _is_retry_or_fallback(self, stage: str, op: str) -> Tuple[bool, bool]:
        op_l = op.lower()
        st_l = stage.lower()
        is_retry = "retry" in op_l
        is_fb = st_l == "fallback" or "fallback" in op_l or "downgrade" in op_l or "bisect" in op_l or "stargate_20014" in op_l
        return is_retry, is_fb

    def _push_event_locked(self, entry: Dict[str, Any], critical: bool) -> None:
        if len(self._events) >= MAX_IN_MEMORY_EVENTS:
            if not critical:
                self._dropped_events += 1
                return
            # Evict oldest non-critical DEBUG/INFO event to guarantee slow/warn/error/retry/fallback retention
            drop_idx = next(
                (
                    i
                    for i, e in enumerate(self._events)
                    if e.get("level") in ("DEBUG", "INFO")
                    and not e.get("slow")
                    and e.get("op") not in ("shard_done", "rust_job_config", "prepare_target", "staging_merge")
                ),
                None,
            )
            if drop_idx is not None:
                self._events.pop(drop_idx)
                self._dropped_events += 1
            else:
                self._dropped_events += 1
                return
        self._events.append(entry)

    def record_op(
        self,
        level: str,
        stage: str,
        op: str,
        message: str,
        *,
        source: str = "python",
        table_key: str = "",
        shard_label: str = "",
        duration_ms: int = 0,
        rows: int = 0,
        bytes_count: int = 0,
        sql: str = "",
        detail: str = "",
        sqlstate: str = "",
        meta: Optional[Dict[str, Any]] = None,
        sample_fast: bool = False,
        record_bucket: bool = True,
    ) -> None:
        if not self.enabled:
            return
        dur = max(0, int(duration_ms or 0))
        lv_in = str(level or "INFO").strip().upper()
        stg = str(stage or "unknown").strip().lower()
        op_s = str(op or "action").strip().lower()
        is_err = lv_in == "ERROR"
        is_warn = lv_in == "WARN"
        is_slow = dur >= self.slow_threshold_ms
        eff_level = "ERROR" if is_err else ("WARN" if (is_warn or is_slow) else lv_in)
        is_retry, is_fb = self._is_retry_or_fallback(stg, op_s)

        with self._lock:
            sec = self._secrets
            if record_bucket:
                bkey = f"{stg}:{op_s}"
                b = self._op_buckets.get(bkey)
                if b is None:
                    b = _OpBucket(stg, op_s)
                    self._op_buckets[bkey] = b
                b.add(dur, is_slow, is_err, rows, bytes_count)

            if is_slow:
                self._slow_event_count += 1
            if is_err:
                self._error_event_count += 1
            if is_retry:
                self._retry_count += 1
            if is_fb:
                self._fallback_count += 1

            critical = is_err or is_warn or is_slow or is_retry or is_fb or not sample_fast
            if sample_fast and not critical:
                skey = f"{source}:{stg}:{op_s}"
                cnt = self._fast_sample_counts.get(skey, 0) + 1
                self._fast_sample_counts[skey] = cnt
                if cnt > 15 and (cnt % 25 != 0):
                    return

            self._seq += 1
            sql_prev, sql_bytes = preview_sql_text(sql, capture_sql=self.capture_sql, secrets=sec)
            entry: Dict[str, Any] = {
                "seq": self._seq,
                "t_ms": self.elapsed_ms(),
                "ts": _now_ms_str(),
                "level": eff_level,
                "source": str(source or "python"),
                "stage": stg,
                "stage_label": stage_label(stg),
                "op": op_s,
                "table_key": str(table_key or ""),
                "shard_label": str(shard_label or ""),
                "duration_ms": dur,
                "slow": is_slow,
                "rows": max(0, int(rows or 0)),
                "bytes": max(0, int(bytes_count or 0)),
                "sql_bytes": sql_bytes,
                "message": sanitize_diagnostic_text(message, secrets=sec)[:1500],
            }
            if sql_prev:
                entry["sql"] = sql_prev
            if detail:
                entry["detail"] = sanitize_diagnostic_text(detail, secrets=sec)[:1200]
            if sqlstate:
                entry["sqlstate"] = str(sqlstate)
            if meta:
                entry["meta"] = _sanitize_meta(meta, sec)
            self._push_event_locked(entry, critical=critical)

    def ingest_rust_trace_event(self, evt: Dict[str, Any], *, table_key: str = "") -> None:
        if not self.enabled or not isinstance(evt, dict):
            return
        stg = str(evt.get("stage") or "sidecar").strip().lower()
        op_s = str(evt.get("op") or "action").strip().lower()
        dur = max(0, int(evt.get("duration_ms") or 0))
        is_slow = bool(evt.get("slow")) or dur >= self.slow_threshold_ms
        lv = str(evt.get("level") or "DEBUG").strip().upper()
        is_err = lv == "ERROR"
        is_warn = lv == "WARN"
        is_retry, is_fb = self._is_retry_or_fallback(stg, op_s)

        with self._lock:
            sec = self._secrets
            self._seq += 1
            if is_slow:
                self._slow_event_count += 1
            if is_err:
                self._error_event_count += 1
            if is_retry:
                self._retry_count += 1
            if is_fb:
                self._fallback_count += 1

            raw_sql = str(evt.get("sql") or "")
            clean_sql = sanitize_diagnostic_text(raw_sql, secrets=sec) if (raw_sql and self.capture_sql) else ""
            entry: Dict[str, Any] = {
                "seq": self._seq,
                "t_ms": self.elapsed_ms(),
                "ts": _now_ms_str(),
                "level": "ERROR" if is_err else ("WARN" if (is_warn or is_slow) else lv),
                "source": "rust",
                "stage": stg,
                "stage_label": stage_label(stg),
                "op": op_s,
                "table_key": str(evt.get("table_key") or table_key or ""),
                "shard_label": str(evt.get("shard_label") or ""),
                "duration_ms": dur,
                "slow": is_slow,
                "rows": max(0, int(evt.get("rows") or 0)),
                "bytes": max(0, int(evt.get("bytes") or 0)),
                "sql_bytes": max(0, int(evt.get("sql_bytes") or 0)),
                "message": sanitize_diagnostic_text(evt.get("message") or "", secrets=sec)[:1500],
            }
            if clean_sql:
                entry["sql"] = clean_sql
            if evt.get("meta") is not None:
                entry["meta"] = _sanitize_meta(evt.get("meta"), sec)
            critical = is_err or is_warn or is_slow or is_retry or is_fb or op_s in ("shard_done", "rust_job_config", "prepare_target", "staging_merge")
            self._push_event_locked(entry, critical=critical)

    def ingest_rust_telemetry_sample(self, evt: Dict[str, Any], *, table_key: str = "") -> None:
        if not self.enabled or not isinstance(evt, dict):
            return
        buf_mb = float(evt.get("buffer_mb") or 0.0)
        rss_mb = float(evt.get("rss_mb") or 0.0)
        spill_mb = float(evt.get("spill_mb") or 0.0)
        sample = {
            "t_ms": self.elapsed_ms(),
            "ts": now_ts_str(),
            "source": "rust",
            "table_key": str(evt.get("table_key") or table_key or ""),
            "phase": str(evt.get("phase") or ""),
            "rows_read": int(evt.get("rows_read") or 0),
            "rows_done": int(evt.get("rows_done") or 0),
            "bytes_read": int(evt.get("bytes_read") or 0),
            "bytes_done": int(evt.get("bytes_done") or 0),
            "mb_per_sec": round(float(evt.get("mb_per_sec") or 0.0), 3),
            "rows_per_sec": int(evt.get("rows_per_sec") or 0),
            "active_readers": int(evt.get("active_readers") or 0),
            "active_writers": int(evt.get("active_writers") or 0),
            "queue_depth": int(evt.get("queue_depth") or 0),
            "buffer_mb": round(buf_mb, 1),
            "rss_mb": round(rss_mb, 1),
            "spill_mb": round(spill_mb, 1),
        }
        with self._lock:
            self._peak_rss_mb = max(self._peak_rss_mb, rss_mb)
            self._peak_buffer_mb = max(self._peak_buffer_mb, buf_mb)
            self._peak_spill_mb = max(self._peak_spill_mb, spill_mb)
            self._append_telemetry_locked(sample)

    def record_python_telemetry_sample(self, snap: Dict[str, Any]) -> None:
        if not self.enabled or not isinstance(snap, dict):
            return
        buf_mb = float(snap.get("buffer_mb") or 0.0)
        rss_mb = float(snap.get("rss_mb") or snap.get("mem_mb") or 0.0)
        spill_mb = float(snap.get("spill_mb") or 0.0)
        sample = {
            "t_ms": int(snap.get("elapsed_ms") or self.elapsed_ms()),
            "ts": now_ts_str(),
            "source": "python",
            "table_key": str(snap.get("current_table") or ""),
            "phase": str(snap.get("phase") or ""),
            "rows_read": int(snap.get("rows_read") or 0),
            "rows_done": int(snap.get("rows_done") or 0),
            "bytes_read": int(snap.get("bytes_done") or 0),
            "bytes_done": int(snap.get("bytes_done") or 0),
            "mb_per_sec": round(float(snap.get("mb_per_sec") or 0.0), 3),
            "rows_per_sec": int(snap.get("rows_per_sec") or 0),
            "active_readers": int(snap.get("active_readers") or 0),
            "active_writers": int(snap.get("active_writers") or 0),
            "queue_depth": int(snap.get("queue_depth") or 0),
            "buffer_mb": round(buf_mb, 1),
            "rss_mb": round(rss_mb, 1),
            "spill_mb": round(spill_mb, 1),
        }
        with self._lock:
            self._peak_rss_mb = max(self._peak_rss_mb, rss_mb)
            self._peak_buffer_mb = max(self._peak_buffer_mb, buf_mb)
            self._peak_spill_mb = max(self._peak_spill_mb, spill_mb)
            self._append_telemetry_locked(sample)

    def _append_telemetry_locked(self, sample: Dict[str, Any]) -> None:
        self._telemetry_seen += 1
        self._peak_active_readers = max(self._peak_active_readers, int(sample.get("active_readers") or 0))
        self._peak_active_writers = max(self._peak_active_writers, int(sample.get("active_writers") or 0))
        self._peak_queue_depth = max(self._peak_queue_depth, int(sample.get("queue_depth") or 0))
        if len(self._telemetry) >= MAX_TELEMETRY_SAMPLES:
            # Downsample older half by 2x to keep full job time span covered
            half = len(self._telemetry) // 2
            self._telemetry = self._telemetry[:half:2] + self._telemetry[half:]
        self._telemetry.append(sample)

    def ingest_rust_diag_summary(self, sc_summary: Any, *, table_key: str = "") -> None:
        if not self.enabled or not isinstance(sc_summary, dict):
            return
        with self._lock:
            sec = self._secrets
            self._peak_rss_mb = max(self._peak_rss_mb, float(sc_summary.get("peak_rss_mb") or 0.0))
            self._peak_buffer_mb = max(self._peak_buffer_mb, float(sc_summary.get("peak_buffer_mb") or 0.0))
            self._peak_spill_mb = max(self._peak_spill_mb, float(sc_summary.get("peak_spill_mb") or 0.0))
            self._total_spilled_bytes += int(sc_summary.get("total_spilled_bytes") or 0)
            self._total_spill_chunks += int(sc_summary.get("total_spill_chunks") or 0)
            self._dropped_events += int(sc_summary.get("trace_dropped") or 0)

            for item in sc_summary.get("op_stats") or []:
                if not isinstance(item, dict):
                    continue
                stg = str(item.get("stage") or "sidecar").strip().lower()
                op_s = str(item.get("op") or "action").strip().lower()
                bkey = f"{stg}:{op_s}"
                b = self._op_buckets.get(bkey)
                if b is None:
                    b = _OpBucket(stg, op_s)
                    self._op_buckets[bkey] = b
                b.merge_rust(item)
                self._rust_op_merged_keys.add(bkey)

            for sp in sc_summary.get("shard_profiles") or []:
                if not isinstance(sp, dict):
                    continue
                clean_sp = dict(sp)
                clean_sp["table_key"] = str(clean_sp.get("table_key") or table_key or "")
                clean_sp["error_msg"] = sanitize_diagnostic_text(clean_sp.get("error_msg") or "", secrets=sec)[:1500]
                clean_sp["predicate_sql"] = sanitize_diagnostic_text(clean_sp.get("predicate_sql") or "", secrets=sec)[:800]
                if clean_sp.get("sql"):
                    clean_sp["sql"] = sanitize_diagnostic_text(clean_sp["sql"], secrets=sec)[:1600] if self.capture_sql else ""
                if len(self._shard_profiles) < 4096:
                    self._shard_profiles.append(clean_sp)

    def record_shard_profile(self, profile: Dict[str, Any]) -> None:
        if not self.enabled or not isinstance(profile, dict):
            return
        with self._lock:
            sec = self._secrets
            clean = dict(profile)
            clean["error_msg"] = sanitize_diagnostic_text(clean.get("error_msg") or "", secrets=sec)[:1500]
            clean["predicate_sql"] = sanitize_diagnostic_text(clean.get("predicate_sql") or "", secrets=sec)[:800]
            if clean.get("sql"):
                clean["sql"] = sanitize_diagnostic_text(clean["sql"], secrets=sec)[:1600] if self.capture_sql else ""
            self._total_spill_chunks += int(clean.get("spill_chunks") or 0)
            self._total_spilled_bytes += int(clean.get("spill_bytes") or 0)
            if len(self._shard_profiles) < 4096:
                self._shard_profiles.append(clean)

    def _compute_analysis_locked(self, total_elapsed_ms: int) -> Dict[str, Any]:
        wall_ms = max(1, int(total_elapsed_ms or self.elapsed_ms() or 1))
        merged_buckets: Dict[str, _OpBucket] = {}
        for k, b in self._op_buckets.items():
            cp = _OpBucket(b.stage, b.op)
            cp.count = b.count
            cp.total_ms = b.total_ms
            cp.max_ms = b.max_ms
            cp.slow_count = b.slow_count
            cp.error_count = b.error_count
            cp.rows = b.rows
            cp.bytes = b.bytes
            cp.samples_ms = list(b.samples_ms)
            merged_buckets[k] = cp
        # While a Rust sidecar job is still running (before final diag_summary merges),
        # synthesize live op stats from received rust trace events without mutating self._op_buckets.
        if not self._rust_op_merged_keys:
            for ev in self._events:
                if ev.get("source") != "rust":
                    continue
                stg = str(ev.get("stage") or "sidecar")
                op_s = str(ev.get("op") or "action")
                bk = f"{stg}:{op_s}"
                b = merged_buckets.get(bk)
                if b is None:
                    b = _OpBucket(stg, op_s)
                    merged_buckets[bk] = b
                b.add(
                    int(ev.get("duration_ms") or 0),
                    bool(ev.get("slow")),
                    str(ev.get("level") or "").upper() == "ERROR",
                    int(ev.get("rows") or 0),
                    int(ev.get("bytes") or 0),
                )
        op_stats = sorted(
            (b.to_dict() for b in merged_buckets.values()),
            key=lambda x: (-int(x.get("total_ms") or 0), -int(x.get("count") or 0)),
        )

        # Aggregate stage breakdown across op_stats (note: concurrent threads sum > wall time, show both cumulative ms & % share)
        stage_totals: Dict[str, Dict[str, Any]] = {}
        for st in op_stats:
            sg = str(st["stage"])
            cur = stage_totals.get(sg)
            if cur is None:
                cur = {
                    "stage": sg,
                    "stage_label": stage_label(sg),
                    "count": 0,
                    "total_ms": 0,
                    "max_ms": 0,
                    "slow_count": 0,
                    "error_count": 0,
                    "rows": 0,
                    "bytes": 0,
                }
                stage_totals[sg] = cur
            cur["count"] += int(st["count"])
            cur["total_ms"] += int(st["total_ms"])
            cur["max_ms"] = max(cur["max_ms"], int(st["max_ms"]))
            cur["slow_count"] += int(st["slow_count"])
            cur["error_count"] += int(st["error_count"])
            cur["rows"] += int(st["rows"])
            cur["bytes"] += int(st["bytes"])

        # Exclude coarse lifecycle wrapper ops (`shard_done`, `shard_failed`, `shard_start`) from cumulative stage percentage denominator
        active_ops = [o for o in op_stats if o["op"] not in ("shard_done", "shard_failed", "shard_start", "rust_job_config", "archive_shard_done", "restore_shard_done")]
        active_total_ms = sum(int(o["total_ms"]) for o in active_ops) or 1

        phase_ms: Dict[str, int] = {
            "preflight_ms": 0,
            "connect_ms": 0,
            "prepare_ms": 0,
            "index_ms": 0,
            "extract_ms": 0,
            "decode_ms": 0,
            "transform_ms": 0,
            "write_ms": 0,
            "commit_ms": 0,
            "backpressure_wait_ms": 0,
            "lock_wait_ms": 0,
            "spill_io_ms": 0,
            "merge_ms": 0,
        }
        for o in active_ops:
            sg = o["stage"]
            op_n = o["op"]
            tms = int(o["total_ms"])
            if sg == "preflight":
                phase_ms["preflight_ms"] += tms
            elif sg == "connect":
                phase_ms["connect_ms"] += tms
            elif sg == "prepare":
                phase_ms["prepare_ms"] += tms
            elif sg in ("index_drop", "index_restore"):
                phase_ms["index_ms"] += tms
            elif sg in ("extract", "archive_read"):
                phase_ms["extract_ms"] += tms
            elif sg == "transform":
                phase_ms["transform_ms"] += tms
            elif sg == "commit":
                phase_ms["commit_ms"] += tms
            elif sg == "backpressure":
                phase_ms["backpressure_wait_ms"] += tms
            elif sg == "spill":
                phase_ms["spill_io_ms"] += tms
            elif sg == "merge":
                phase_ms["merge_ms"] += tms
            elif "lock" in op_n:
                phase_ms["lock_wait_ms"] += tms
            elif sg in ("write", "copy_pipe", "archive_write"):
                phase_ms["write_ms"] += tms

        # Supplement from shard profiles if any low-level counters were accumulated atomically without per-batch events
        sh_read_ms = sum(int(s.get("read_ms") or 0) for s in self._shard_profiles)
        sh_decode_ms = sum(int(s.get("decode_ms") or 0) for s in self._shard_profiles)
        ev_decode_ms = sum(
            int((e.get("meta") or {}).get("decode_ms") or 0)
            for e in self._events
            if e.get("op") == "inceptor_fetch_page" and isinstance(e.get("meta"), dict)
        )
        sh_write_ms = sum(int(s.get("write_ms") or 0) for s in self._shard_profiles)
        sh_commit_ms = sum(int(s.get("commit_ms") or 0) for s in self._shard_profiles)
        sh_bp_ms = sum(int(s.get("backpressure_wait_ms") or 0) for s in self._shard_profiles)
        sh_lock_ms = sum(int(s.get("lock_wait_ms") or 0) for s in self._shard_profiles)
        sh_conn_ms = sum(int(s.get("connect_ms") or 0) + int(s.get("pool_wait_ms") or 0) for s in self._shard_profiles)
        sh_spill_ms = sum(int(s.get("spill_write_ms") or 0) + int(s.get("spill_read_ms") or 0) for s in self._shard_profiles)
        phase_ms["extract_ms"] = max(phase_ms["extract_ms"], sh_read_ms)
        phase_ms["decode_ms"] = max(phase_ms["decode_ms"], sh_decode_ms, ev_decode_ms)
        phase_ms["write_ms"] = max(phase_ms["write_ms"], sh_write_ms)
        phase_ms["commit_ms"] = max(phase_ms["commit_ms"], sh_commit_ms)
        phase_ms["backpressure_wait_ms"] = max(phase_ms["backpressure_wait_ms"], sh_bp_ms)
        phase_ms["lock_wait_ms"] = max(phase_ms["lock_wait_ms"], sh_lock_ms)
        phase_ms["connect_ms"] = max(phase_ms["connect_ms"], sh_conn_ms)
        phase_ms["spill_io_ms"] = max(phase_ms["spill_io_ms"], sh_spill_ms)

        phase_breakdown = sorted(
            [
                {
                    **v,
                    "pct_share": round((int(v["total_ms"]) / active_total_ms) * 100.0, 1) if v["stage"] != "finish" else 0.0,
                }
                for v in stage_totals.values()
                if v["stage"] != "finish"
            ],
            key=lambda x: -int(x["total_ms"]),
        )

        # Bottleneck findings (concurrency-normalized so N parallel writers' cumulative ms
        # never falsely trigger WRITER_BOUND when backpressure/spill/queue are all zero!)
        findings: List[Dict[str, Any]] = []
        cfg_r = 0
        cfg_w = 0
        for ev in self._events:
            if ev.get("op") == "rust_job_config" and isinstance(ev.get("meta"), dict):
                m = ev["meta"]
                cfg_r = max(cfg_r, int(m.get("eff_readers") or 0))
                p_sh = max(1, int(m.get("pending_shards") or 1))
                ew = int(m.get("eff_writers") or 0)
                fw = int(m.get("fanout_writers") or 0)
                if p_sh <= 1:
                    w_cand = fw or ew
                elif fw > 0 and ew > 0:
                    w_cand = min(ew, p_sh * fw)
                else:
                    w_cand = ew or fw
                cfg_w = max(cfg_w, w_cand)
        max_act_r = max(
            self._peak_active_readers,
            max((int(t.get("active_readers") or 0) for t in self._telemetry), default=0),
        )
        max_act_w = max(
            self._peak_active_writers,
            max((int(t.get("active_writers") or 0) for t in self._telemetry), default=0),
        )
        max_q_depth = max(
            self._peak_queue_depth,
            max((int(t.get("queue_depth") or 0) for t in self._telemetry), default=0),
        )
        if self._telemetry_seen >= 3 and max_act_r > 0:
            eff_r_conc = max_act_r
        else:
            eff_r_conc = max(1, max_act_r, cfg_r)
        if self._telemetry_seen >= 3 and max_act_w > 0:
            eff_w_conc = max_act_w
        else:
            eff_w_conc = max(1, max_act_w, cfg_w)

        raw_write_total = phase_ms["write_ms"] + phase_ms["commit_ms"]
        norm_extract_ms = phase_ms["extract_ms"] / eff_r_conc
        norm_decode_ms = phase_ms["decode_ms"] / eff_r_conc
        norm_write_ms = raw_write_total / eff_w_conc
        norm_io_sum = max(1.0, norm_extract_ms + norm_write_ms)
        norm_write_share = norm_write_ms / norm_io_sum
        norm_read_share = norm_extract_ms / norm_io_sum
        writer_busy_ratio = norm_write_ms / wall_ms
        has_bp = phase_ms["backpressure_wait_ms"] >= max(500, int(wall_ms * 0.10))
        has_spill = self._total_spill_chunks > 0
        has_queue_buildup = max_q_depth >= max(4, eff_w_conc)
        downstream_pressured = has_bp or has_spill or has_queue_buildup

        if self._fallback_count > 0:
            findings.append(
                {
                    "code": "FALLBACK_OR_DOWNGRADE",
                    "severity": "high",
                    "title": f"发生 {self._fallback_count} 次通道降级/策略回退",
                    "evidence": "任务执行期间触发了 Rust 握手降级、COPY 降级游标、Doris 回退、星环 explode 降级/批折半或 Stargate 20014 补分区。",
                    "suggestion": "优先排查下方「重试与降级事件」中的首条原始报错，解决后可显著恢复极速通道吞吐。",
                }
            )

        if self._error_event_count > 0 or self._retry_count > 0:
            findings.append(
                {
                    "code": "ERROR_OR_RETRY",
                    "severity": "high" if self._error_event_count > 0 else "medium",
                    "title": f"捕获 {self._error_event_count} 次底层报错 · {self._retry_count} 次自动重试",
                    "evidence": f"底层共触发 {self._retry_count} 次锁冲突/断流退避重试与 {self._error_event_count} 次异常事件。",
                    "suggestion": "结合「异常诊断」与「慢动作明细」中的 SQL 与错误码定位根因。",
                }
            )

        if phase_ms["lock_wait_ms"] >= 500:
            findings.append(
                {
                    "code": "LOCK_CONTENTION",
                    "severity": "high" if phase_ms["lock_wait_ms"] >= 3000 else "medium",
                    "title": f"目标库锁争用/热分区串行等待 ({phase_ms['lock_wait_ms']:,} ms)",
                    "evidence": f"累计同分区互斥锁或服务端锁退避等待 {phase_ms['lock_wait_ms']:,} ms。",
                    "suggestion": "若多路写入命中同一星环静态分区或目标表热点行，建议按分区键切片或适度降低单表写并发。",
                }
            )

        decode_wall_ratio = norm_decode_ms / wall_ms
        decode_extract_ratio = (phase_ms["decode_ms"] / phase_ms["extract_ms"]) if phase_ms["extract_ms"] > 0 else 0.0
        if phase_ms["decode_ms"] >= 2000 and norm_decode_ms >= 1000 and (
            decode_wall_ratio >= 0.25 or decode_extract_ratio >= 0.45
        ):
            dec_conc_note = (
                f"（{eff_r_conc} 路等效单路 {int(round(norm_decode_ms)):,} ms，占总耗时 {decode_wall_ratio * 100:.0f}%，"
                if eff_r_conc > 1
                else f"（占总耗时 {decode_wall_ratio * 100:.0f}%，"
            )
            findings.append(
                {
                    "code": "DECODE_CPU_BOUND",
                    "severity": "high" if decode_wall_ratio >= 0.40 else "medium",
                    "title": f"协议解码/反序列化 CPU 耗时偏高 ({phase_ms['decode_ms']:,} ms)",
                    "evidence": (
                        f"客户端协议解码累计 {phase_ms['decode_ms']:,} ms"
                        f"{dec_conc_note}"
                        f"占读取阶段 {decode_extract_ratio * 100:.0f}%）。"
                    ),
                    "suggestion": "建议确认源库 Thrift 协议是否协商至列存 HS2-V6+ (TRowSet.columns)，并按分区/分桶切片提高并行读流数。",
                }
            )

        is_writer_bound = (
            has_bp
            or has_spill
            or (
                norm_write_share >= 0.60
                and raw_write_total >= 1000
                and (eff_w_conc <= 1 or downstream_pressured or writer_busy_ratio >= 0.45)
            )
        )
        is_reader_bound = (
            not downstream_pressured
            and phase_ms["extract_ms"] >= 1000
            and norm_read_share >= 0.62
            and phase_ms["backpressure_wait_ms"] < max(200, int(wall_ms * 0.05))
        )

        if is_writer_bound:
            ev_parts = [
                f"写+提交累计 {raw_write_total:,} ms ({eff_w_conc} 路等效单路 {int(round(norm_write_ms)):,} ms，占等效读写 {norm_write_share * 100:.0f}%)"
            ]
            if phase_ms["backpressure_wait_ms"] > 0:
                ev_parts.append(f"源端反压等待 {phase_ms['backpressure_wait_ms']:,} ms")
            if self._total_spill_chunks > 0:
                ev_parts.append(f"硬盘中转溢出 {self._total_spill_chunks} 块 ({self._total_spilled_bytes / (1024 * 1024):.1f} MB)")
            if has_queue_buildup:
                ev_parts.append(f"峰值队列积压 {max_q_depth} 块")
            findings.append(
                {
                    "code": "WRITER_BOUND",
                    "severity": "high" if (phase_ms["backpressure_wait_ms"] >= 2000 or self._total_spill_chunks > 0) else "medium",
                    "title": "目标端写入为主要瓶颈 (Writer-Bound)",
                    "evidence": "；".join(ev_parts) + "。",
                    "suggestion": "建议确认是否开启「卸载二级索引」、适当增大提交窗口 (commit_bytes_mb) 或提升目标写入并发；若为星环表，请检查是否降级到了 UNION ALL 或单分区锁争用。",
                }
            )
        elif is_reader_bound:
            findings.append(
                {
                    "code": "READER_BOUND",
                    "severity": "medium",
                    "title": "源端查询/抽取为主要瓶颈 (Reader-Bound)",
                    "evidence": (
                        f"源端读取累计 {phase_ms['extract_ms']:,} ms ({eff_r_conc} 路等效单路 {int(round(norm_extract_ms)):,} ms，"
                        f"占等效读写 {norm_read_share * 100:.0f}%)，下游 {eff_w_conc} 路写入平均利用率 {writer_busy_ratio * 100:.0f}% 且反压/积压极低。"
                    ),
                    "suggestion": "建议在「映射与切片」中检查分片策略（避免单流全表扫描）、核对 WHERE 条件是否命中源表分区/分桶/索引，或提高读并发 (R)。",
                }
            )

        if phase_ms["connect_ms"] >= 1000 and (phase_ms["connect_ms"] / wall_ms) >= 0.20:
            findings.append(
                {
                    "code": "CONNECT_OR_POOL_WAIT",
                    "severity": "medium",
                    "title": f"建连握手或连接池排队耗时偏高 ({phase_ms['connect_ms']:,} ms)",
                    "evidence": f"累计建连与连接池排队 {phase_ms['connect_ms']:,} ms（作业总耗时 {wall_ms:,} ms）。",
                    "suggestion": "请核对网络 RTT、TLS/SASL 协商是否多次重试，或减少过碎的小分片数量以提升连接复用率。",
                }
            )

        if len(self._shard_profiles) >= 2:
            durs = sorted(int(s.get("elapsed_ms") or 0) for s in self._shard_profiles)
            med = max(1, durs[len(durs) // 2])
            mx = durs[-1]
            if mx >= 2000 and mx >= med * 3:
                slowest = max(self._shard_profiles, key=lambda s: int(s.get("elapsed_ms") or 0))
                findings.append(
                    {
                        "code": "SHARD_SKEW",
                        "severity": "medium",
                        "title": f"分片长尾倾斜：最慢分片耗时 {mx:,} ms (中位数 {med:,} ms 的 {mx / med:.1f}x)",
                        "evidence": f"最慢分片 [{slowest.get('table_key')} / {slowest.get('label')}] 写入 {int(slowest.get('rows_done') or 0):,} 行，耗时 {mx:,} ms。",
                        "suggestion": "建议改用更均匀的切片列（或物理分桶/自定义条件）消除单分片长尾拖慢整体完工时间。",
                    }
                )

        overhead_ms = phase_ms["preflight_ms"] + phase_ms["prepare_ms"] + phase_ms["merge_ms"] + phase_ms["index_ms"]
        if overhead_ms >= 2000 and (overhead_ms / wall_ms) >= 0.30:
            findings.append(
                {
                    "code": "OVERHEAD_HEAVY",
                    "severity": "info",
                    "title": f"前置体检/建表/合并/索引维护耗时占比高 ({overhead_ms:,} ms)",
                    "evidence": f"体检 {phase_ms['preflight_ms']:,} ms · 建表清理 {phase_ms['prepare_ms']:,} ms · 合并 {phase_ms['merge_ms']:,} ms · 索引 {phase_ms['index_ms']:,} ms。",
                    "suggestion": "小表或大元数据表可检查统计信息探测与合并 SQL 索引。",
                }
            )

        if not findings:
            findings.append(
                {
                    "code": "BALANCED",
                    "severity": "info",
                    "title": "未检出明显异常瓶颈，读写通道整体均衡",
                    "evidence": f"总耗时 {wall_ms:,} ms · 慢动作 {self._slow_event_count} 项 · 重试 {self._retry_count} 次 · 降级 {self._fallback_count} 次。",
                    "suggestion": "如需进一步提速，可导出完整诊断报告对比各分片读写耗时与内存缓冲利用率。",
                }
            )

        top_slow_shards = sorted(
            self._shard_profiles,
            key=lambda s: (-int(s.get("elapsed_ms") or 0), -int(s.get("rows_done") or 0)),
        )[:25]

        # Top slowest individual low-level actions (excluding outer shard_done wrapper so real root ops rise to the top)
        op_events = [
            e
            for e in self._events
            if int(e.get("duration_ms") or 0) > 0
            and e.get("op") not in ("shard_done", "shard_failed", "archive_shard_done", "restore_shard_done")
        ]
        top_slow_ops = sorted(
            op_events,
            key=lambda e: (-int(e.get("duration_ms") or 0), -int(e.get("rows") or 0)),
        )[:40]

        retry_fallback_events = [
            e
            for e in self._events
            if e.get("level") in ("WARN", "ERROR")
            or any(
                tok in str(e.get("op") or "").lower()
                for tok in ("retry", "fallback", "downgrade", "bisect", "stargate_20014", "set_rejected", "lag_throttle")
            )
        ][:120]

        return {
            "primary_bottleneck": findings[0]["title"] if findings else "",
            "primary_code": findings[0]["code"] if findings else "BALANCED",
            "findings": findings,
            "phase_ms": phase_ms,
            "phase_breakdown": phase_breakdown,
            "op_stats": op_stats,
            "top_slow_shards": top_slow_shards,
            "top_slow_ops": top_slow_ops,
            "retry_fallback_events": retry_fallback_events,
        }

    def build_compact_summary(self, total_elapsed_ms: int) -> Dict[str, Any]:
        """构建轻量诊断摘要（放入回执 summary_json，体积小、SHA-256 友好）."""
        with self._lock:
            if not self.enabled:
                return {"enabled": False}
            analysis = self._compute_analysis_locked(total_elapsed_ms)
            return {
                "enabled": True,
                "slow_threshold_ms": self.slow_threshold_ms,
                "sample_interval_ms": self.sample_interval_ms,
                "environment": dict(self._environment),
                "primary_bottleneck": analysis["primary_bottleneck"],
                "primary_code": analysis["primary_code"],
                "findings": analysis["findings"],
                "phase_ms": analysis["phase_ms"],
                "phase_breakdown": analysis["phase_breakdown"][:16],
                "op_stats": analysis["op_stats"][:30],
                "top_slow_shards": analysis["top_slow_shards"][:12],
                "top_slow_ops": analysis["top_slow_ops"][:15],
                "peaks": {
                    "rss_mb": round(self._peak_rss_mb, 1),
                    "buffer_mb": round(self._peak_buffer_mb, 1),
                    "spill_mb": round(self._peak_spill_mb, 1),
                    "total_spilled_bytes": self._total_spilled_bytes,
                    "total_spill_chunks": self._total_spill_chunks,
                },
                "counts": {
                    "trace_events": len(self._events),
                    "dropped_events": self._dropped_events,
                    "slow_events": self._slow_event_count,
                    "error_events": self._error_event_count,
                    "retries": self._retry_count,
                    "fallbacks": self._fallback_count,
                    "shard_profiles": len(self._shard_profiles),
                    "telemetry_samples": len(self._telemetry),
                },
                "has_full_trace": True,
            }

    def build_full_trace_bundle(self, total_elapsed_ms: int, *, max_events: int = 4000) -> Dict[str, Any]:
        """构建内存/API 可用的完整深度诊断剖析数据包."""
        with self._lock:
            analysis = self._compute_analysis_locked(total_elapsed_ms)
            events_out = self._events[:max_events] if len(self._events) <= max_events else (
                self._events[: max_events // 2] + self._events[-(max_events - max_events // 2) :]
            )
            return {
                "enabled": self.enabled,
                "slow_threshold_ms": self.slow_threshold_ms,
                "sample_interval_ms": self.sample_interval_ms,
                "environment": dict(self._environment),
                "primary_bottleneck": analysis["primary_bottleneck"],
                "primary_code": analysis["primary_code"],
                "findings": analysis["findings"],
                "phase_ms": analysis["phase_ms"],
                "phase_breakdown": analysis["phase_breakdown"],
                "op_stats": analysis["op_stats"],
                "top_slow_shards": analysis["top_slow_shards"],
                "top_slow_ops": analysis["top_slow_ops"],
                "retry_fallback_events": analysis["retry_fallback_events"],
                "shard_profiles": list(self._shard_profiles),
                "telemetry_series": list(self._telemetry),
                "trace_events": list(events_out),
                "peaks": {
                    "rss_mb": round(self._peak_rss_mb, 1),
                    "buffer_mb": round(self._peak_buffer_mb, 1),
                    "spill_mb": round(self._peak_spill_mb, 1),
                    "total_spilled_bytes": self._total_spilled_bytes,
                    "total_spill_chunks": self._total_spill_chunks,
                },
                "counts": {
                    "trace_events": len(self._events),
                    "dropped_events": self._dropped_events,
                    "slow_events": self._slow_event_count,
                    "error_events": self._error_event_count,
                    "retries": self._retry_count,
                    "fallbacks": self._fallback_count,
                    "shard_profiles": len(self._shard_profiles),
                    "telemetry_samples": len(self._telemetry),
                },
            }

    def render_jsonl(self, job_header: Dict[str, Any], total_elapsed_ms: int, *, scope: str = "all") -> str:
        """输出标准 JSONL 事件流（每行一条独立 JSON 记录，零截断，适合脚本或 AI 深度分析）."""
        only_slow_err = str(scope or "all").strip().lower() in ("slow_errors", "slow_and_errors", "issues")
        with self._lock:
            analysis = self._compute_analysis_locked(total_elapsed_ms)
            lines: List[str] = []
            lines.append(
                json.dumps(
                    {
                        "record_type": "header",
                        "schema_version": 1,
                        "job_id": self.job_id,
                        "diagnostic_mode": self.enabled,
                        "slow_threshold_ms": self.slow_threshold_ms,
                        "sample_interval_ms": self.sample_interval_ms,
                        "scope": "slow_errors" if only_slow_err else "all",
                        "environment": self._environment,
                        "job": job_header,
                    },
                    ensure_ascii=False,
                )
            )
            for sp in self._shard_profiles:
                if only_slow_err and sp.get("status") == "done" and int(sp.get("elapsed_ms") or 0) < self.slow_threshold_ms and int(sp.get("retries") or 0) == 0:
                    continue
                lines.append(json.dumps({"record_type": "shard_profile", **sp}, ensure_ascii=False))
            for ts in self._telemetry:
                lines.append(json.dumps({"record_type": "telemetry", **ts}, ensure_ascii=False))
            for ev in self._events:
                if only_slow_err:
                    lv = str(ev.get("level") or "").upper()
                    is_key = (
                        lv in ("ERROR", "WARN")
                        or bool(ev.get("slow"))
                        or ev.get("stage") == "fallback"
                        or any(tok in str(ev.get("op") or "") for tok in ("retry", "fallback", "downgrade", "bisect", "failed"))
                    )
                    if not is_key:
                        continue
                lines.append(json.dumps({"record_type": "trace", **ev}, ensure_ascii=False))
            lines.append(
                json.dumps(
                    {
                        "record_type": "summary",
                        "total_elapsed_ms": int(total_elapsed_ms or 0),
                        "primary_bottleneck": analysis["primary_bottleneck"],
                        "primary_code": analysis["primary_code"],
                        "findings": analysis["findings"],
                        "phase_ms": analysis["phase_ms"],
                        "phase_breakdown": analysis["phase_breakdown"],
                        "op_stats": analysis["op_stats"],
                        "peaks": {
                            "rss_mb": round(self._peak_rss_mb, 1),
                            "buffer_mb": round(self._peak_buffer_mb, 1),
                            "spill_mb": round(self._peak_spill_mb, 1),
                            "total_spilled_bytes": self._total_spilled_bytes,
                            "total_spill_chunks": self._total_spill_chunks,
                        },
                        "counts": {
                            "trace_events": len(self._events),
                            "dropped_events": self._dropped_events,
                            "slow_events": self._slow_event_count,
                            "error_events": self._error_event_count,
                            "retries": self._retry_count,
                            "fallbacks": self._fallback_count,
                            "shard_profiles": len(self._shard_profiles),
                            "telemetry_samples": len(self._telemetry),
                        },
                    },
                    ensure_ascii=False,
                )
            )
            return "\n".join(lines) + "\n"


def save_job_trace(
    store: Any,
    *,
    job_id: str,
    receipt_id: str,
    tracer: JobDiagnosticTracer,
    job_header: Dict[str, Any],
    total_elapsed_ms: int,
) -> Dict[str, Any]:
    """将完整诊断 JSONL 轨迹 Gzip 压缩落入 Layer 2 私有表，并自动滚动淘汰旧记录防膨胀."""
    if not tracer.enabled:
        return {"saved": False}
    raw_jsonl = tracer.render_jsonl(job_header, total_elapsed_ms, scope="all")
    raw_bytes = raw_jsonl.encode("utf-8")
    comp_bytes = gzip.compress(raw_bytes, compresslevel=6)
    summary = tracer.build_compact_summary(total_elapsed_ms)
    counts = summary.get("counts") or {}
    now_s = now_ts_str()

    with store.module_db(scope="private") as conn:
        conn.execute(
            """
            INSERT INTO plg_data_migrator_diag_traces (
                job_id, receipt_id, diagnostic_mode, slow_threshold_ms,
                event_count, slow_count, error_count, retry_count, fallback_count,
                raw_bytes, compressed_bytes, trace_summary_json, trace_gzip, created_at
            ) VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
                receipt_id = excluded.receipt_id,
                slow_threshold_ms = excluded.slow_threshold_ms,
                event_count = excluded.event_count,
                slow_count = excluded.slow_count,
                error_count = excluded.error_count,
                retry_count = excluded.retry_count,
                fallback_count = excluded.fallback_count,
                raw_bytes = excluded.raw_bytes,
                compressed_bytes = excluded.compressed_bytes,
                trace_summary_json = excluded.trace_summary_json,
                trace_gzip = excluded.trace_gzip,
                created_at = excluded.created_at
            """,
            (
                job_id,
                str(receipt_id or ""),
                int(tracer.slow_threshold_ms),
                int(counts.get("trace_events") or 0),
                int(counts.get("slow_events") or 0),
                int(counts.get("error_events") or 0),
                int(counts.get("retries") or 0),
                int(counts.get("fallbacks") or 0),
                len(raw_bytes),
                len(comp_bytes),
                json.dumps(summary, ensure_ascii=False),
                comp_bytes,
                now_s,
            ),
        )
        # Auto-prune oldest traces beyond count/size budget
        rows = conn.execute(
            "SELECT job_id, compressed_bytes FROM plg_data_migrator_diag_traces ORDER BY created_at DESC"
        ).fetchall()
        running_size = 0
        to_delete: List[str] = []
        for idx, r in enumerate(rows):
            running_size += int(r["compressed_bytes"] or 0)
            if idx >= MAX_STORED_TRACES or running_size > MAX_TOTAL_TRACE_BYTES:
                to_delete.append(str(r["job_id"]))
        for old_jid in to_delete:
            conn.execute("DELETE FROM plg_data_migrator_diag_traces WHERE job_id = ?", (old_jid,))

    return {
        "saved": True,
        "raw_bytes": len(raw_bytes),
        "compressed_bytes": len(comp_bytes),
        "event_count": int(counts.get("trace_events") or 0),
    }


def _parse_jsonl_to_bundle(raw_jsonl: str, *, max_events: int = 4000) -> Dict[str, Any]:
    header: Dict[str, Any] = {}
    summary_rec: Dict[str, Any] = {}
    shard_profiles: List[Dict[str, Any]] = []
    telemetry_series: List[Dict[str, Any]] = []
    all_events: List[Dict[str, Any]] = []

    for line in raw_jsonl.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        rtype = obj.get("record_type")
        if rtype == "header":
            header = obj
        elif rtype == "summary":
            summary_rec = obj
        elif rtype == "shard_profile":
            item = {k: v for k, v in obj.items() if k != "record_type"}
            shard_profiles.append(item)
        elif rtype == "telemetry":
            item = {k: v for k, v in obj.items() if k != "record_type"}
            telemetry_series.append(item)
        elif rtype == "trace":
            item = {k: v for k, v in obj.items() if k != "record_type"}
            all_events.append(item)

    top_slow_shards = sorted(
        shard_profiles,
        key=lambda s: (-int(s.get("elapsed_ms") or 0), -int(s.get("rows_done") or 0)),
    )[:25]
    op_events = [
        e
        for e in all_events
        if int(e.get("duration_ms") or 0) > 0
        and e.get("op") not in ("shard_done", "shard_failed", "archive_shard_done", "restore_shard_done")
    ]
    top_slow_ops = sorted(
        op_events,
        key=lambda e: (-int(e.get("duration_ms") or 0), -int(e.get("rows") or 0)),
    )[:40]
    retry_fallback_events = [
        e
        for e in all_events
        if e.get("level") in ("WARN", "ERROR")
        or any(
            tok in str(e.get("op") or "").lower()
            for tok in ("retry", "fallback", "downgrade", "bisect", "stargate_20014", "set_rejected", "lag_throttle")
        )
    ][:120]

    events_out = (
        all_events
        if len(all_events) <= max_events
        else (all_events[: max_events // 2] + all_events[-(max_events - max_events // 2) :])
    )

    return {
        "enabled": bool(header.get("diagnostic_mode", True)),
        "slow_threshold_ms": int(header.get("slow_threshold_ms") or DEFAULT_SLOW_THRESHOLD_MS),
        "sample_interval_ms": int(header.get("sample_interval_ms") or DEFAULT_SAMPLE_INTERVAL_MS),
        "environment": header.get("environment") or {},
        "primary_bottleneck": str(summary_rec.get("primary_bottleneck") or ""),
        "primary_code": str(summary_rec.get("primary_code") or ""),
        "findings": summary_rec.get("findings") or [],
        "phase_ms": summary_rec.get("phase_ms") or {},
        "phase_breakdown": summary_rec.get("phase_breakdown") or [],
        "op_stats": summary_rec.get("op_stats") or [],
        "top_slow_shards": top_slow_shards,
        "top_slow_ops": top_slow_ops,
        "retry_fallback_events": retry_fallback_events,
        "shard_profiles": shard_profiles,
        "telemetry_series": telemetry_series,
        "trace_events": events_out,
        "peaks": summary_rec.get("peaks") or {},
        "counts": summary_rec.get("counts") or {
            "trace_events": len(all_events),
            "shard_profiles": len(shard_profiles),
            "telemetry_samples": len(telemetry_series),
        },
    }


def load_job_trace(store: Any, job_or_receipt_id: str, *, max_events: int = 4000) -> Optional[Dict[str, Any]]:
    key = str(job_or_receipt_id or "").strip()
    if not key:
        return None
    with store.module_db(scope="private") as conn:
        row = conn.execute(
            """
            SELECT job_id, receipt_id, raw_bytes, compressed_bytes, trace_summary_json, trace_gzip
            FROM plg_data_migrator_diag_traces
            WHERE job_id = ? OR receipt_id = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (key, key),
        ).fetchone()
    if not row:
        return None
    gz_blob = row["trace_gzip"]
    if not gz_blob:
        try:
            return json.loads(row["trace_summary_json"] or "{}")
        except Exception:
            return None
    try:
        raw_txt = gzip.decompress(bytes(gz_blob)).decode("utf-8", errors="replace")
    except Exception:
        return None
    bundle = _parse_jsonl_to_bundle(raw_txt, max_events=max_events)
    bundle["raw_bytes"] = int(row["raw_bytes"] or len(raw_txt.encode("utf-8")))
    bundle["compressed_bytes"] = int(row["compressed_bytes"] or len(gz_blob))
    return bundle


def load_job_trace_jsonl_text(store: Any, job_or_receipt_id: str, *, scope: str = "all") -> Optional[str]:
    key = str(job_or_receipt_id or "").strip()
    if not key:
        return None
    with store.module_db(scope="private") as conn:
        row = conn.execute(
            """
            SELECT trace_gzip FROM plg_data_migrator_diag_traces
            WHERE job_id = ? OR receipt_id = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (key, key),
        ).fetchone()
    if not row or not row["trace_gzip"]:
        return None
    raw_txt = gzip.decompress(bytes(row["trace_gzip"])).decode("utf-8", errors="replace")
    only_slow_err = str(scope or "all").strip().lower() in ("slow_errors", "slow_and_errors", "issues")
    if not only_slow_err:
        return raw_txt
    # Filter JSONL stream to keep header, summary, telemetry, slow/failed shards, and slow/warn/error/retry/fallback trace events
    slow_ms = DEFAULT_SLOW_THRESHOLD_MS
    out_lines: List[str] = []
    for line in raw_txt.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        rt = obj.get("record_type")
        if rt == "header":
            slow_ms = int(obj.get("slow_threshold_ms") or DEFAULT_SLOW_THRESHOLD_MS)
            obj["scope"] = "slow_errors"
            out_lines.append(json.dumps(obj, ensure_ascii=False))
        elif rt in ("summary", "telemetry"):
            out_lines.append(s)
        elif rt == "shard_profile":
            if obj.get("status") != "done" or int(obj.get("elapsed_ms") or 0) >= slow_ms or int(obj.get("retries") or 0) > 0:
                out_lines.append(s)
        elif rt == "trace":
            lv = str(obj.get("level") or "").upper()
            op = str(obj.get("op") or "").lower()
            if (
                lv in ("ERROR", "WARN")
                or bool(obj.get("slow"))
                or int(obj.get("duration_ms") or 0) >= slow_ms
                or obj.get("stage") == "fallback"
                or any(tok in op for tok in ("retry", "fallback", "downgrade", "bisect", "failed"))
            ):
                out_lines.append(s)
    return "\n".join(out_lines) + "\n"


def purge_diag_traces(store: Any, *, keep_latest: int = 0) -> Dict[str, Any]:
    keep = max(0, int(keep_latest or 0))
    with store.module_db(scope="private") as conn:
        if keep == 0:
            cur = conn.execute("DELETE FROM plg_data_migrator_diag_traces")
            deleted = int(cur.rowcount or 0)
        else:
            rows = conn.execute(
                "SELECT job_id FROM plg_data_migrator_diag_traces ORDER BY created_at DESC"
            ).fetchall()
            to_del = [str(r["job_id"]) for r in rows[keep:]]
            deleted = 0
            for jid in to_del:
                cur = conn.execute("DELETE FROM plg_data_migrator_diag_traces WHERE job_id = ?", (jid,))
                deleted += int(cur.rowcount or 0)
    stats = get_diag_storage_stats(store)
    return {"deleted": deleted, **stats}


def render_fallback_jsonl_from_report(report: Dict[str, Any], *, scope: str = "all") -> str:
    """为未开启诊断模式或早期历史任务生成兼容的 JSONL 诊断流."""
    only_slow_err = str(scope or "all").strip().lower() in ("slow_errors", "slow_and_errors", "issues")
    summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
    lines: List[str] = [
        json.dumps(
            {
                "record_type": "header",
                "schema_version": 1,
                "job_id": str(report.get("job_id") or ""),
                "receipt_id": str(report.get("receipt_id") or ""),
                "diagnostic_mode": bool(summary.get("diagnostic_mode")),
                "scope": "slow_errors" if only_slow_err else "all",
                "job": {
                    "status": report.get("status", ""),
                    "engine_used": report.get("engine_used", ""),
                    "source_label": report.get("source_label", ""),
                    "target_label": report.get("target_label", ""),
                    "elapsed_ms": int(report.get("elapsed_ms") or 0),
                    "job_meta": summary.get("job_meta") or {},
                },
            },
            ensure_ascii=False,
        )
    ]
    for ed in summary.get("error_details") or []:
        if isinstance(ed, dict):
            lines.append(json.dumps({"record_type": "error_detail", **ed}, ensure_ascii=False))
    for sh in summary.get("failed_shards_detail") or []:
        if isinstance(sh, dict):
            lines.append(json.dumps({"record_type": "failed_shard", **sh}, ensure_ascii=False))
    for entry in summary.get("logs") or []:
        if not isinstance(entry, dict):
            continue
        lv = str(entry.get("level") or "INFO").upper()
        if only_slow_err and lv not in ("ERROR", "WARN"):
            continue
        lines.append(json.dumps({"record_type": "log", **entry}, ensure_ascii=False))
    lines.append(
        json.dumps(
            {
                "record_type": "summary",
                "total_elapsed_ms": int(report.get("elapsed_ms") or 0),
                "total_rows": int(summary.get("total_rows") or 0),
                "total_bytes": int(summary.get("total_bytes") or 0),
                "failed_shards": int(summary.get("failed_shards") or 0),
                "fallback_reasons": summary.get("fallback_reasons") or [],
            },
            ensure_ascii=False,
        )
    )
    return "\n".join(lines) + "\n"
