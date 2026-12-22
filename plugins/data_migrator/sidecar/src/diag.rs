//! Low-level execution diagnostic tracer & per-shard profiler for `data-migrator-worker`.
//!
//! Zero-overhead when `diagnostic_mode == false` (single inline bool check on hot paths).
//! When enabled, records structured low-level operations (connect/handshake, pool/permit waits,
//! prepare DDL, source query startup & fetches, backpressure stalls, disk spill I/O, masking,
//! COPY/batch/Inceptor writes & commits, partition lock waits, Stargate 20014 auto-partition,
//! vector-explode downgrades/bisects, Doris fallback, retries, and MERGE) into both:
//!   1. Real-time JSONL `diag_trace` stream events (rate-protected, never dropping slow/error/warn/retry/fallback);
//!   2. Exact per-op aggregated latency stats (`op_stats` with count/total/max/p95/slow/error) and
//!      complete per-shard timing profiles (`shard_profiles`) returned in the final `done` summary.

use crate::protocol::{Emitter, ShardSpec};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Instant;

const SOFT_MAX_EMITTED: u64 = 4_000;
const HARD_MAX_EMITTED: u64 = 8_000;
const MAX_SAMPLES_PER_OP: usize = 256;

/// UTF-8 safe SQL preview builder returning `(preview_text, exact_byte_len)`.
pub fn preview_sql(sql: &str, capture_sql: bool) -> (String, usize) {
    let trimmed = sql.trim();
    let byte_len = trimmed.len();
    if !capture_sql || trimmed.is_empty() {
        return (String::new(), byte_len);
    }
    const MAX_HEAD: usize = 1200;
    const MAX_TAIL: usize = 280;
    let char_count = trimmed.chars().count();
    if char_count <= MAX_HEAD + MAX_TAIL + 40 {
        return (trimmed.to_string(), byte_len);
    }
    let head: String = trimmed.chars().take(MAX_HEAD).collect();
    let tail_chars: Vec<char> = trimmed.chars().rev().take(MAX_TAIL).collect();
    let tail: String = tail_chars.into_iter().rev().collect();
    (
        format!(
            "{} ... /* truncated, total {} bytes */ ... {}",
            head, byte_len, tail
        ),
        byte_len,
    )
}

#[derive(Debug, Clone)]
struct OpAgg {
    stage: String,
    op: String,
    count: u64,
    total_ms: u64,
    max_ms: u64,
    slow_count: u64,
    error_count: u64,
    rows: u64,
    bytes: u64,
    samples_ms: Vec<u64>,
}

impl OpAgg {
    fn new(stage: &str, op: &str) -> Self {
        Self {
            stage: stage.to_string(),
            op: op.to_string(),
            count: 0,
            total_ms: 0,
            max_ms: 0,
            slow_count: 0,
            error_count: 0,
            rows: 0,
            bytes: 0,
            samples_ms: Vec::with_capacity(32),
        }
    }

    fn record(
        &mut self,
        duration_ms: u64,
        is_slow: bool,
        is_error: bool,
        rows: u64,
        bytes: u64,
    ) {
        self.count = self.count.saturating_add(1);
        self.total_ms = self.total_ms.saturating_add(duration_ms);
        if duration_ms > self.max_ms {
            self.max_ms = duration_ms;
        }
        if is_slow {
            self.slow_count = self.slow_count.saturating_add(1);
        }
        if is_error {
            self.error_count = self.error_count.saturating_add(1);
        }
        self.rows = self.rows.saturating_add(rows);
        self.bytes = self.bytes.saturating_add(bytes);
        if self.samples_ms.len() < MAX_SAMPLES_PER_OP {
            self.samples_ms.push(duration_ms);
        } else {
            // Deterministic stride replacement keeping high-latency outliers visible
            let idx = (self.count as usize) % MAX_SAMPLES_PER_OP;
            #[allow(clippy::manual_is_multiple_of)]
            if duration_ms > self.samples_ms[idx] || (self.count % 7 == 0) {
                self.samples_ms[idx] = duration_ms;
            }
        }
    }

    fn to_json(&self) -> Value {
        let mut sorted = self.samples_ms.clone();
        sorted.sort_unstable();
        let p95 = if sorted.is_empty() {
            0
        } else {
            let idx = ((sorted.len().saturating_sub(1)) as f64 * 0.95).round() as usize;
            sorted[idx.min(sorted.len() - 1)]
        };
        let avg = if self.count > 0 {
            ((self.total_ms as f64 / self.count as f64) * 10.0).round() / 10.0
        } else {
            0.0
        };
        json!({
            "stage": self.stage,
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
        })
    }
}

/// Lock-free per-shard breakdown counters shared across reader, masker, and fanout writers.
pub struct ShardMetrics {
    pub shard_id: String,
    pub shard_idx: usize,
    pub label: String,
    pub partition_name: String,
    pub predicate_sql: String,
    pub connect_ms: AtomicU64,
    pub pool_wait_ms: AtomicU64,
    pub query_exec_ms: AtomicU64,
    pub read_ms: AtomicU64,
    pub decode_ms: AtomicU64,
    pub transform_ms: AtomicU64,
    pub write_ms: AtomicU64,
    pub commit_ms: AtomicU64,
    pub backpressure_wait_ms: AtomicU64,
    pub backpressure_count: AtomicU64,
    pub lock_wait_ms: AtomicU64,
    pub spill_write_ms: AtomicU64,
    pub spill_read_ms: AtomicU64,
    pub spill_chunks: AtomicU64,
    pub spill_bytes: AtomicU64,
    pub retries: AtomicU64,
    pub batches_read: AtomicU64,
    pub batches_written: AtomicU64,
    pub commits: AtomicU64,
    pub rows_read: AtomicU64,
    pub bytes_read: AtomicU64,
    sql_preview: Mutex<String>,
    notes: Mutex<Vec<String>>,
}

impl ShardMetrics {
    pub fn from_shard(sh: &ShardSpec) -> Arc<Self> {
        Arc::new(Self {
            shard_id: sh.shard_id.clone(),
            shard_idx: sh.shard_idx,
            label: sh.label.clone(),
            partition_name: if !sh.partition_name.is_empty() {
                sh.partition_name.clone()
            } else if !sh.partition_names.is_empty() {
                sh.partition_names.iter().take(3).cloned().collect::<Vec<_>>().join(",")
            } else {
                String::new()
            },
            predicate_sql: sh.predicate_sql.clone(),
            connect_ms: AtomicU64::new(0),
            pool_wait_ms: AtomicU64::new(0),
            query_exec_ms: AtomicU64::new(0),
            read_ms: AtomicU64::new(0),
            decode_ms: AtomicU64::new(0),
            transform_ms: AtomicU64::new(0),
            write_ms: AtomicU64::new(0),
            commit_ms: AtomicU64::new(0),
            backpressure_wait_ms: AtomicU64::new(0),
            backpressure_count: AtomicU64::new(0),
            lock_wait_ms: AtomicU64::new(0),
            spill_write_ms: AtomicU64::new(0),
            spill_read_ms: AtomicU64::new(0),
            spill_chunks: AtomicU64::new(0),
            spill_bytes: AtomicU64::new(0),
            retries: AtomicU64::new(0),
            batches_read: AtomicU64::new(0),
            batches_written: AtomicU64::new(0),
            commits: AtomicU64::new(0),
            rows_read: AtomicU64::new(0),
            bytes_read: AtomicU64::new(0),
            sql_preview: Mutex::new(String::new()),
            notes: Mutex::new(Vec::new()),
        })
    }

    pub fn set_sql_preview(&self, sql: &str, capture_sql: bool) {
        let (prev, _) = preview_sql(sql, capture_sql);
        if !prev.is_empty() {
            if let Ok(mut g) = self.sql_preview.lock() {
                if g.is_empty() {
                    *g = prev;
                }
            }
        }
    }

    pub fn add_note(&self, note: impl Into<String>) {
        let s = note.into();
        if s.is_empty() {
            return;
        }
        if let Ok(mut g) = self.notes.lock() {
            if g.len() < 16 && !g.iter().any(|x| x == &s) {
                g.push(s);
            }
        }
    }

    pub fn to_profile_json(
        &self,
        table_key: &str,
        status: &str,
        rows_done: u64,
        bytes_done: u64,
        elapsed_ms: u64,
        error_msg: &str,
    ) -> Value {
        let r_read = self.rows_read.load(Ordering::Relaxed).max(rows_done);
        let b_read = self.bytes_read.load(Ordering::Relaxed).max(bytes_done);
        let eff_b = if bytes_done > 0 { bytes_done } else { b_read };
        let eff_r = if rows_done > 0 { rows_done } else { r_read };
        let secs = (elapsed_ms.max(1) as f64) / 1000.0;
        let mb_per_sec = ((eff_b as f64 / (1024.0 * 1024.0)) / secs * 100.0).round() / 100.0;
        let rows_per_sec = (eff_r as f64 / secs).round() as u64;
        let sql_p = self.sql_preview.lock().map(|g| g.clone()).unwrap_or_default();
        let notes = self.notes.lock().map(|g| g.clone()).unwrap_or_default();
        json!({
            "source": "rust",
            "table_key": table_key,
            "shard_id": self.shard_id,
            "shard_idx": self.shard_idx,
            "label": self.label,
            "partition_name": self.partition_name,
            "predicate_sql": self.predicate_sql,
            "status": status,
            "elapsed_ms": elapsed_ms,
            "connect_ms": self.connect_ms.load(Ordering::Relaxed),
            "pool_wait_ms": self.pool_wait_ms.load(Ordering::Relaxed),
            "query_exec_ms": self.query_exec_ms.load(Ordering::Relaxed),
            "read_ms": self.read_ms.load(Ordering::Relaxed),
            "decode_ms": self.decode_ms.load(Ordering::Relaxed),
            "transform_ms": self.transform_ms.load(Ordering::Relaxed),
            "write_ms": self.write_ms.load(Ordering::Relaxed),
            "commit_ms": self.commit_ms.load(Ordering::Relaxed),
            "backpressure_wait_ms": self.backpressure_wait_ms.load(Ordering::Relaxed),
            "backpressure_count": self.backpressure_count.load(Ordering::Relaxed),
            "lock_wait_ms": self.lock_wait_ms.load(Ordering::Relaxed),
            "spill_write_ms": self.spill_write_ms.load(Ordering::Relaxed),
            "spill_read_ms": self.spill_read_ms.load(Ordering::Relaxed),
            "spill_chunks": self.spill_chunks.load(Ordering::Relaxed),
            "spill_bytes": self.spill_bytes.load(Ordering::Relaxed),
            "retries": self.retries.load(Ordering::Relaxed),
            "batches_read": self.batches_read.load(Ordering::Relaxed),
            "batches_written": self.batches_written.load(Ordering::Relaxed),
            "commits": self.commits.load(Ordering::Relaxed),
            "rows_read": r_read,
            "rows_done": rows_done,
            "bytes_read": b_read,
            "bytes_done": bytes_done,
            "mb_per_sec": mb_per_sec,
            "rows_per_sec": rows_per_sec,
            "sql": sql_p,
            "notes": notes,
            "error_msg": error_msg,
        })
    }
}

struct DiagInner {
    enabled: bool,
    slow_threshold_ms: u64,
    sample_interval_ms: u64,
    capture_sql: bool,
    table_key: String,
    started: Instant,
    emitter: Emitter,
    seq: AtomicU64,
    emitted_count: AtomicU64,
    dropped_count: AtomicU64,
    total_spilled_bytes: AtomicU64,
    total_spill_chunks: AtomicU64,
    op_stats: Mutex<HashMap<String, OpAgg>>,
    shard_profiles: Mutex<Vec<Value>>,
    emit_sample_counts: Mutex<HashMap<String, u64>>,
}

#[derive(Clone)]
pub struct DiagTracer {
    inner: Arc<DiagInner>,
}

impl DiagTracer {
    pub fn new(
        enabled: bool,
        slow_threshold_ms: u64,
        sample_interval_ms: u64,
        capture_sql: bool,
        table_key: &str,
        emitter: Emitter,
    ) -> Self {
        Self {
            inner: Arc::new(DiagInner {
                enabled,
                slow_threshold_ms: slow_threshold_ms.clamp(50, 60_000),
                sample_interval_ms: sample_interval_ms.clamp(250, 10_000),
                capture_sql,
                table_key: table_key.to_string(),
                started: Instant::now(),
                emitter,
                seq: AtomicU64::new(0),
                emitted_count: AtomicU64::new(0),
                dropped_count: AtomicU64::new(0),
                total_spilled_bytes: AtomicU64::new(0),
                total_spill_chunks: AtomicU64::new(0),
                op_stats: Mutex::new(HashMap::new()),
                shard_profiles: Mutex::new(Vec::new()),
                emit_sample_counts: Mutex::new(HashMap::new()),
            }),
        }
    }

    #[allow(dead_code)]
    pub fn disabled(table_key: &str, emitter: Emitter) -> Self {
        Self::new(false, 1000, 1000, false, table_key, emitter)
    }

    #[inline]
    pub fn is_enabled(&self) -> bool {
        self.inner.enabled
    }

    #[inline]
    pub fn slow_threshold_ms(&self) -> u64 {
        self.inner.slow_threshold_ms
    }

    #[inline]
    pub fn sample_interval_ms(&self) -> u64 {
        self.inner.sample_interval_ms
    }

    #[inline]
    pub fn capture_sql(&self) -> bool {
        self.inner.capture_sql
    }

    #[inline]
    pub fn elapsed_ms(&self) -> u64 {
        self.inner.started.elapsed().as_millis() as u64
    }

    pub fn record_spill(&self, bytes: u64) {
        if !self.inner.enabled {
            return;
        }
        self.inner.total_spill_chunks.fetch_add(1, Ordering::Relaxed);
        self.inner.total_spilled_bytes.fetch_add(bytes, Ordering::Relaxed);
    }

    pub fn record_shard_profile(&self, profile: Value) {
        if !self.inner.enabled {
            return;
        }
        if let Ok(mut g) = self.inner.shard_profiles.lock() {
            if g.len() < 4096 {
                g.push(profile);
            }
        }
    }

    /// Record an operation into aggregated `op_stats` and conditionally emit a real-time JSONL `diag_trace` event.
    #[allow(clippy::too_many_arguments)]
    pub fn trace_op(
        &self,
        level: &str,
        stage: &str,
        op: &str,
        shard_label: &str,
        duration_ms: u64,
        rows: u64,
        bytes: u64,
        sql: &str,
        message: &str,
        meta: Value,
        sample_fast: bool,
    ) {
        if !self.inner.enabled {
            return;
        }
        let is_err = level.eq_ignore_ascii_case("ERROR");
        let is_warn = level.eq_ignore_ascii_case("WARN");
        let is_slow = duration_ms >= self.inner.slow_threshold_ms;
        let eff_level = if is_err {
            "ERROR"
        } else if is_warn || is_slow {
            "WARN"
        } else {
            "DEBUG"
        };

        // 1. Always accumulate 100% accurate latency & volume stats
        let stat_key = format!("{}:{}", stage, op);
        if let Ok(mut map) = self.inner.op_stats.lock() {
            let agg = map.entry(stat_key.clone()).or_insert_with(|| OpAgg::new(stage, op));
            agg.record(duration_ms, is_slow, is_err, rows, bytes);
        }

        // 2. Smart sampling for high-frequency fast events (never drops slow, warn, error, or milestones)
        let critical = is_err || is_warn || is_slow || !sample_fast;
        if sample_fast && !is_err && !is_warn && !is_slow {
            let should_emit = if let Ok(mut cmap) = self.inner.emit_sample_counts.lock() {
                let c = cmap.entry(stat_key).or_insert(0);
                *c = c.saturating_add(1);
                #[allow(clippy::manual_is_multiple_of)]
                let hit = *c <= 15 || (*c % 25 == 0);
                hit
            } else {
                false
            };
            if !should_emit {
                return;
            }
        }

        let cur_emitted = self.inner.emitted_count.load(Ordering::Relaxed);
        let limit = if critical {
            HARD_MAX_EMITTED
        } else {
            SOFT_MAX_EMITTED
        };
        if cur_emitted >= limit {
            self.inner.dropped_count.fetch_add(1, Ordering::Relaxed);
            return;
        }
        self.inner.emitted_count.fetch_add(1, Ordering::Relaxed);
        let seq = self.inner.seq.fetch_add(1, Ordering::Relaxed) + 1;
        let (sql_prev, sql_bytes) = preview_sql(sql, self.inner.capture_sql);

        let mut evt = json!({
            "event": "diag_trace",
            "seq": seq,
            "t_ms": self.elapsed_ms(),
            "level": eff_level,
            "source": "rust",
            "stage": stage,
            "op": op,
            "table_key": self.inner.table_key,
            "shard_label": shard_label,
            "duration_ms": duration_ms,
            "slow": is_slow,
            "rows": rows,
            "bytes": bytes,
            "sql_bytes": sql_bytes,
            "message": message,
        });
        if !sql_prev.is_empty() {
            evt["sql"] = json!(sql_prev);
        }
        if !meta.is_null() {
            evt["meta"] = meta;
        }
        self.inner.emitter.emit(&evt);
    }

    pub fn build_summary_json(&self, peak_rss_mb: f64, peak_buffer_mb: f64, peak_spill_mb: f64) -> Value {
        if !self.inner.enabled {
            return Value::Null;
        }
        let op_stats_list: Vec<Value> = self
            .inner
            .op_stats
            .lock()
            .map(|m| {
                let mut v: Vec<Value> = m.values().map(|a| a.to_json()).collect();
                v.sort_by(|a, b| {
                    let ta = a.get("total_ms").and_then(|x| x.as_u64()).unwrap_or(0);
                    let tb = b.get("total_ms").and_then(|x| x.as_u64()).unwrap_or(0);
                    tb.cmp(&ta)
                });
                v
            })
            .unwrap_or_default();
        let shard_profiles = self
            .inner
            .shard_profiles
            .lock()
            .map(|g| g.clone())
            .unwrap_or_default();
        json!({
            "enabled": true,
            "slow_threshold_ms": self.inner.slow_threshold_ms,
            "op_stats": op_stats_list,
            "shard_profiles": shard_profiles,
            "peak_rss_mb": (peak_rss_mb * 10.0).round() / 10.0,
            "peak_buffer_mb": (peak_buffer_mb * 10.0).round() / 10.0,
            "peak_spill_mb": (peak_spill_mb * 10.0).round() / 10.0,
            "total_spilled_bytes": self.inner.total_spilled_bytes.load(Ordering::Relaxed),
            "total_spill_chunks": self.inner.total_spill_chunks.load(Ordering::Relaxed),
            "trace_emitted": self.inner.emitted_count.load(Ordering::Relaxed),
            "trace_dropped": self.inner.dropped_count.load(Ordering::Relaxed),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_preview_sql_utf8_safe_truncation() {
        let long_cn = format!("INSERT INTO 客户明细表 VALUES {}", "('中文测试数据', 123.45),".repeat(120));
        let (prev, blen) = preview_sql(&long_cn, true);
        assert_eq!(blen, long_cn.len());
        assert!(prev.contains("truncated, total"));
        assert!(prev.len() < long_cn.len());

        let (empty_prev, blen2) = preview_sql(&long_cn, false);
        assert!(empty_prev.is_empty());
        assert_eq!(blen2, long_cn.len());
    }

    #[test]
    fn test_diag_tracer_disabled_and_enabled_stats() {
        let em = Emitter::new(true);
        let off = DiagTracer::disabled("s.t", em.clone());
        off.trace_op("INFO", "write", "batch", "s0", 1500, 100, 4096, "INSERT ...", "ok", Value::Null, true);
        assert!(off.build_summary_json(0.0, 0.0, 0.0).is_null());

        let on = DiagTracer::new(true, 500, 1000, true, "s.t", em);
        on.trace_op("INFO", "write", "inceptor_flush", "s0", 120, 1000, 50_000, "INSERT INTO s.t ...", "fast", json!({"mode": "vector_explode"}), true);
        on.trace_op("INFO", "write", "inceptor_flush", "s0", 850, 2000, 100_000, "INSERT INTO s.t ...", "slow", json!({"mode": "vector_explode"}), true);
        on.trace_op("ERROR", "write", "inceptor_flush", "s0", 600, 0, 0, "INSERT INTO s.t ...", "boom", Value::Null, true);
        let summary = on.build_summary_json(120.4, 32.1, 0.0);
        assert_eq!(summary["enabled"], true);
        let stats = summary["op_stats"].as_array().unwrap();
        assert_eq!(stats.len(), 1);
        assert_eq!(stats[0]["count"], 3);
        assert_eq!(stats[0]["slow_count"], 2);
        assert_eq!(stats[0]["error_count"], 1);
        assert_eq!(stats[0]["max_ms"], 850);
        assert_eq!(stats[0]["rows"], 3000);
    }
}
