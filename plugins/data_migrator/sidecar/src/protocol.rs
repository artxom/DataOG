//! JSONL IPC protocol definitions, thread-safe stdout emitter, and stdin cancel watcher.

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::io::{self, BufRead, Write};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

pub const SIDECAR_VERSION: &str = env!("CARGO_PKG_VERSION");
pub const PROTOCOL_VERSION: &str = "1.0";

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct EndpointConfig {
    #[serde(default)]
    pub db_type: String,
    #[serde(default)]
    pub host: String,
    #[serde(default)]
    pub port: u16,
    #[serde(default)]
    pub dbname: String,
    #[serde(default)]
    pub default_schema: String,
    #[serde(default)]
    pub user: String,
    #[serde(default)]
    pub password: String,
    #[serde(default = "default_sslmode")]
    pub sslmode: String,
    #[serde(default = "default_auth_mode")]
    pub auth_mode: String,
    #[serde(default)]
    pub sqlite_path: String,
    #[serde(default)]
    pub extra_props: HashMap<String, Value>,
}

fn default_sslmode() -> String {
    "prefer".to_string()
}

fn default_auth_mode() -> String {
    "LDAP".to_string()
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct TargetColumnSpec {
    #[serde(default)]
    pub column_name: String,
    #[serde(default)]
    pub data_type: String,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct ColumnMappingSpec {
    #[serde(default)]
    pub source_column: String,
    #[serde(default)]
    pub target_column: String,
    #[serde(default)]
    pub source_type: String,
    #[serde(default)]
    pub target_type: String,
    #[serde(default = "default_true")]
    pub keep: bool,
    #[serde(default = "default_none")]
    pub mask_rule: String,
}

fn default_true() -> bool {
    true
}

fn default_none() -> String {
    "none".to_string()
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct CsvColumnSpec {
    #[serde(default)]
    pub csv_index: Option<usize>,
    #[serde(default)]
    pub target_column: String,
    #[serde(default)]
    pub constant_value: Option<String>,
    #[serde(default)]
    pub constant_is_null: bool,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct CsvSourceSpec {
    #[serde(default)]
    pub file_path: String,
    #[serde(default = "default_csv_comp")]
    pub compression: String, // none | gzip | zstd
    #[serde(default = "default_csv_enc")]
    pub encoding: String, // utf-8 | utf-8-sig | gb18030 | gbk | utf-16le | utf-16be | latin1
    #[serde(default = "default_csv_delim")]
    pub delimiter: String,
    #[serde(default = "default_csv_quote")]
    pub quote_char: String,
    #[serde(default)]
    pub escape_char: String,
    #[serde(default = "default_true")]
    pub has_header: bool,
    #[serde(default)]
    pub skip_rows: usize,
    #[serde(default)]
    pub null_values: Vec<String>,
    #[serde(default = "default_true")]
    pub empty_as_null: bool,
    #[serde(default)]
    pub trim_whitespace: bool,
    #[serde(default)]
    pub source_col_count: usize,
    #[serde(default)]
    pub projections: Vec<CsvColumnSpec>,
    #[serde(default)]
    pub file_size_bytes: u64,
    #[serde(default)]
    pub multiline_quoted: bool,
    #[serde(default)]
    pub zero_parse_eligible: bool,
}

fn default_csv_comp() -> String {
    "none".to_string()
}

fn default_csv_enc() -> String {
    "utf-8".to_string()
}

fn default_csv_delim() -> String {
    ",".to_string()
}

fn default_csv_quote() -> String {
    "\"".to_string()
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct CsvExportSpec {
    #[serde(default)]
    pub output_path: String,
    #[serde(default)]
    pub source_sql: String,
    #[serde(default = "default_export_enc")]
    pub encoding: String, // utf-8-bom | utf-8 | gb18030 | gbk | utf-16le | utf-16be
    #[serde(default = "default_csv_delim")]
    pub delimiter: String,
    #[serde(default = "default_csv_quote")]
    pub quote_char: String,
    #[serde(default)]
    pub escape_char: String,
    #[serde(default = "default_true")]
    pub include_header: bool,
    #[serde(default)]
    pub headers: Vec<String>,
    #[serde(default)]
    pub null_token: String,
    #[serde(default = "default_line_ending")]
    pub line_ending: String, // lf | crlf
    #[serde(default = "default_csv_comp")]
    pub compression: String, // none | gzip | zstd
    #[serde(default)]
    pub split_rows: u64,
    #[serde(default = "default_overwrite_policy")]
    pub overwrite_policy: String, // overwrite | rename
    #[serde(default)]
    pub row_limit: u64,
    #[serde(default = "default_true")]
    pub allow_zero_parse: bool,
}

fn default_export_enc() -> String {
    "utf-8-bom".to_string()
}

fn default_line_ending() -> String {
    "lf".to_string()
}

fn default_overwrite_policy() -> String {
    "overwrite".to_string()
}

impl Default for CsvExportSpec {
    fn default() -> Self {
        Self {
            output_path: String::new(),
            source_sql: String::new(),
            encoding: default_export_enc(),
            delimiter: default_csv_delim(),
            quote_char: default_csv_quote(),
            escape_char: String::new(),
            include_header: true,
            headers: Vec::new(),
            null_token: String::new(),
            line_ending: default_line_ending(),
            compression: default_csv_comp(),
            split_rows: 0,
            overwrite_policy: default_overwrite_policy(),
            row_limit: 0,
            allow_zero_parse: true,
        }
    }
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct CsvExportFileSpec {
    pub part_idx: usize,
    pub file_path: String,
    pub file_name: String,
    pub rows: u64,
    pub bytes: u64,
    pub sha256: String,
    pub compression: String,
    pub encoding: String,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct ArchiveShardSpec {
    #[serde(default)]
    pub shard_idx: usize,
    #[serde(default)]
    pub file: String,
    #[serde(default)]
    pub compression: String,
    #[serde(default)]
    pub rows: u64,
    #[serde(default)]
    pub bytes: u64,
    #[serde(default)]
    pub sha256: String,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct ShardSpec {
    #[serde(default)]
    pub shard_id: String,
    #[serde(default)]
    pub shard_idx: usize,
    #[serde(default)]
    pub label: String,
    #[serde(default)]
    pub predicate_sql: String,
    #[serde(default)]
    pub partition_name: String,
    #[serde(default)]
    pub partition_names: Vec<String>,
    #[serde(default)]
    pub table_sample_sql: String,
    #[serde(default = "default_pending")]
    pub status: String,
    #[serde(default)]
    pub strategy: String,
    #[serde(default)]
    pub archive_shard: Option<ArchiveShardSpec>,
}

fn default_pending() -> String {
    "pending".to_string()
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct PerfConfig {
    #[serde(default = "default_readers")]
    pub reader_concurrency: usize,
    #[serde(default = "default_writers")]
    pub writer_concurrency: usize,
    #[serde(default = "default_batch")]
    pub batch_size: usize,
    #[serde(default = "default_mem_mb")]
    pub memory_budget_mb: usize,
    #[serde(default = "default_chunk_mb")]
    pub chunk_bytes_mb: usize,
    #[serde(default = "default_commit_mb")]
    pub commit_bytes_mb: usize,
    #[serde(default)]
    pub disk_spill_enabled: bool,
    #[serde(default = "default_spill_gb")]
    pub disk_spill_limit_gb: usize,
    #[serde(default)]
    pub lag_limit_ms: u64,
    #[serde(default)]
    pub shard_sleep_ms: u64,
}

fn default_readers() -> usize {
    4
}
fn default_writers() -> usize {
    8
}
fn default_batch() -> usize {
    20_000
}
fn default_mem_mb() -> usize {
    1024
}
fn default_chunk_mb() -> usize {
    8
}
fn default_commit_mb() -> usize {
    64
}
fn default_spill_gb() -> usize {
    64
}

impl Default for PerfConfig {
    fn default() -> Self {
        Self {
            reader_concurrency: default_readers(),
            writer_concurrency: default_writers(),
            batch_size: default_batch(),
            memory_budget_mb: default_mem_mb(),
            chunk_bytes_mb: default_chunk_mb(),
            commit_bytes_mb: default_commit_mb(),
            disk_spill_enabled: false,
            disk_spill_limit_gb: default_spill_gb(),
            lag_limit_ms: 0,
            shard_sleep_ms: 0,
        }
    }
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct JobEnvelope {
    #[serde(default = "default_proto_v")]
    pub protocol_version: u32,
    #[serde(default)]
    pub job_id: String,
    #[serde(default = "default_job_mode")]
    pub job_mode: String, // db2db | export | restore
    #[serde(default)]
    pub table_key: String,
    #[serde(default)]
    pub table_slug: String,
    #[serde(default)]
    pub source: Option<EndpointConfig>,
    #[serde(default)]
    pub target: Option<EndpointConfig>,
    #[serde(default)]
    pub src_schema: String,
    #[serde(default)]
    pub src_table: String,
    #[serde(default)]
    pub tgt_schema: String,
    #[serde(default)]
    pub tgt_table: String,
    #[serde(default)]
    pub select_exprs: Vec<String>,
    #[serde(default)]
    pub target_cols: Vec<String>,
    #[serde(default)]
    pub target_partition_keys: Vec<String>,
    #[serde(default)]
    pub target_table_columns: Vec<TargetColumnSpec>,
    #[serde(default)]
    pub column_mappings: Vec<ColumnMappingSpec>,
    #[serde(default)]
    pub csv_source: Option<CsvSourceSpec>,
    #[serde(default)]
    pub csv_export: Option<CsvExportSpec>,
    #[serde(default = "default_salt")]
    pub mask_salt: String,
    #[serde(default = "default_write_mode")]
    pub write_mode: String,
    #[serde(default = "default_conflict_mode")]
    pub upsert_conflict_mode: String, // "update" | "skip"
    #[serde(default)]
    pub has_physical_unique_key: Option<bool>,
    #[serde(default = "default_truncate_method")]
    pub truncate_method: String, // "truncate" | "delete"
    #[serde(default)]
    pub allow_empty_delete: bool,
    #[serde(default)]
    pub create_ddl: String,
    #[serde(default)]
    pub delete_where_sql: String,
    #[serde(default)]
    pub key_columns: Vec<String>,
    #[serde(default = "default_true")]
    pub auto_create_target: bool,
    #[serde(default)]
    pub is_resume: bool,
    #[serde(default)]
    pub shards: Vec<ShardSpec>,
    #[serde(default)]
    pub perf: PerfConfig,
    #[serde(default)]
    pub archive_path: String,
    #[serde(default = "default_comp")]
    pub archive_compression: String,
    #[serde(default)]
    pub diagnostic_mode: bool,
    #[serde(default = "default_diag_slow_ms")]
    pub diagnostic_slow_threshold_ms: u64,
    #[serde(default = "default_diag_sample_ms")]
    pub diagnostic_sample_interval_ms: u64,
    #[serde(default = "default_true")]
    pub diagnostic_capture_sql: bool,
}

fn default_proto_v() -> u32 {
    1
}
fn default_job_mode() -> String {
    "db2db".to_string()
}
fn default_salt() -> String {
    "dataog-migrator".to_string()
}
fn default_write_mode() -> String {
    "append".to_string()
}
fn default_conflict_mode() -> String {
    "update".to_string()
}
fn default_truncate_method() -> String {
    "truncate".to_string()
}
fn default_comp() -> String {
    "zstd".to_string()
}
fn default_diag_slow_ms() -> u64 {
    1000
}
fn default_diag_sample_ms() -> u64 {
    1000
}

#[derive(Debug, Clone, Deserialize)]
pub struct ControlCommand {
    pub cmd: String,
}

/// Thread-safe JSONL stdout emitter.
#[derive(Clone)]
pub struct Emitter {
    out: Arc<Mutex<io::BufWriter<io::Stdout>>>,
    quiet: bool,
}

impl Emitter {
    pub fn new(quiet: bool) -> Self {
        Self {
            out: Arc::new(Mutex::new(io::BufWriter::with_capacity(16 * 1024, io::stdout()))),
            quiet,
        }
    }

    pub fn emit(&self, val: &Value) {
        if self.quiet {
            return;
        }
        if let Ok(line) = serde_json::to_string(val) {
            if let Ok(mut w) = self.out.lock() {
                let _ = w.write_all(line.as_bytes());
                let _ = w.write_all(b"\n");
                let _ = w.flush();
            }
        }
    }

    pub fn flush(&self) {
        if self.quiet {
            return;
        }
        if let Ok(mut w) = self.out.lock() {
            let _ = w.flush();
        }
        let _ = io::stdout().flush();
    }

    pub fn emit_phase(&self, phase: &str, detail: &str) {
        self.emit(&json!({
            "event": "phase",
            "phase": phase,
            "detail": detail,
        }));
    }

    pub fn emit_shard_update(
        &self,
        shard: &ShardSpec,
        status: &str,
        rows_done: u64,
        bytes_done: u64,
        elapsed_ms: u64,
        error_msg: &str,
    ) {
        self.emit_shard_update_with_diag(shard, status, rows_done, bytes_done, elapsed_ms, error_msg, "", "");
    }

    #[allow(clippy::too_many_arguments)]
    pub fn emit_shard_update_with_diag(
        &self,
        shard: &ShardSpec,
        status: &str,
        rows_done: u64,
        bytes_done: u64,
        elapsed_ms: u64,
        error_msg: &str,
        stage: &str,
        sql: &str,
    ) {
        self.emit(&json!({
            "event": "shard_update",
            "shard_id": shard.shard_id,
            "shard_idx": shard.shard_idx,
            "label": shard.label,
            "status": status,
            "rows_done": rows_done,
            "bytes_done": bytes_done,
            "elapsed_ms": elapsed_ms,
            "error_msg": error_msg,
            "stage": stage,
            "sql": sql,
        }));
    }
}

/// Registered server-side cancel callback invoked immediately on force_abort.
pub type CancelHook = Box<dyn Fn() + Send + Sync>;

/// Two-tier cancellation coordinator shared across all reader/worker/writer threads.
#[derive(Clone)]
pub struct CancelCoordinator {
    pause: Arc<AtomicBool>,
    abort: Arc<AtomicBool>,
    hooks: Arc<Mutex<HashMap<u64, CancelHook>>>,
    next_id: Arc<std::sync::atomic::AtomicU64>,
}

impl CancelCoordinator {
    pub fn new() -> Self {
        Self {
            pause: Arc::new(AtomicBool::new(false)),
            abort: Arc::new(AtomicBool::new(false)),
            hooks: Arc::new(Mutex::new(HashMap::new())),
            next_id: Arc::new(std::sync::atomic::AtomicU64::new(1)),
        }
    }

    pub fn register_hook(&self, hook: CancelHook) -> u64 {
        let id = self.next_id.fetch_add(1, Ordering::Relaxed);
        let mut invoke_now: Option<CancelHook> = None;
        if let Ok(mut map) = self.hooks.lock() {
            if self.abort.load(Ordering::SeqCst) {
                invoke_now = Some(hook);
            } else {
                map.insert(id, hook);
            }
        }
        if let Some(cb) = invoke_now {
            std::thread::spawn(move || {
                cb();
            });
        }
        id
    }

    pub fn unregister_hook(&self, id: u64) {
        if let Ok(mut map) = self.hooks.lock() {
            map.remove(&id);
        }
    }

    pub fn request_pause(&self) {
        self.pause.store(true, Ordering::SeqCst);
    }

    pub fn request_abort(&self) {
        self.pause.store(true, Ordering::SeqCst);
        let callbacks: Vec<CancelHook> = if let Ok(mut map) = self.hooks.lock() {
            self.abort.store(true, Ordering::SeqCst);
            map.drain().map(|(_, cb)| cb).collect()
        } else {
            self.abort.store(true, Ordering::SeqCst);
            Vec::new()
        };
        // Execute server-side cancellations in parallel threads so a slow socket never blocks other cancellations.
        for cb in callbacks {
            std::thread::spawn(move || {
                cb();
            });
        }
    }

    #[inline]
    pub fn is_paused(&self) -> bool {
        self.pause.load(Ordering::Relaxed)
    }

    #[inline]
    pub fn is_aborted(&self) -> bool {
        self.abort.load(Ordering::Relaxed)
    }

    /// Spawn a background stdin watcher consuming subsequent JSONL control frames.
    pub fn spawn_stdin_watcher<R: BufRead + Send + 'static>(&self, mut reader: R) {
        let coord = self.clone();
        std::thread::spawn(move || {
            let mut line = String::new();
            loop {
                line.clear();
                match reader.read_line(&mut line) {
                    Ok(0) => break, // EOF
                    Ok(_) => {
                        let trimmed = line.trim();
                        if trimmed.is_empty() {
                            continue;
                        }
                        if let Ok(cmd) = serde_json::from_str::<ControlCommand>(trimmed) {
                            match cmd.cmd.to_lowercase().as_str() {
                                "abort" | "force_abort" => {
                                    coord.request_abort();
                                    break;
                                }
                                "graceful" | "graceful_pause" | "pause" => {
                                    coord.request_pause();
                                }
                                _ => {}
                            }
                        }
                    }
                    Err(_) => break,
                }
            }
        });
    }
}
