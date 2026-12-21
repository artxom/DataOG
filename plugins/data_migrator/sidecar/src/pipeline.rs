//! Bounded byte-budget concurrent migration pipeline (db2db / export / restore)
//! with zero-parse PG/DWS COPY pipe, multi-core masking pool, persistent multi-MB COPY commits,
//! and atomic crash-safe shard checkpoints.

use crate::archive::{stream_archive_shard_to_pg_csv, AtomicArchiveShardWriter};
use crate::inceptor_wire::{
    drop_inceptor_table_if_exists, merge_inceptor_staging_to_target, prepare_inceptor_target_table,
    qualify_inceptor_table, quote_inceptor_ident, InceptorBufferedWriter, InceptorConn,
    InceptorConnPool, InceptorTableWriteState,
};
use crate::masking::{CsvChunkSplitter, RowMasker};
use crate::mysql_wire::{
    drop_mysql_table_if_exists, merge_mysql_staging_to_target, open_mysql_conn,
    prepare_mysql_target_table, qualify_mysql_table, register_mysql_cancel, stream_load_doris_csv,
    stream_mysql_to_csv, write_csv_chunk_to_mysql,
};
use crate::pg_wire::{
    merge_pg_staging_to_target, normalize_pg_dialect, prepare_pg_target_table, qualify_pg_table,
    quote_pg_ident, PgConn,
};
use crate::protocol::{
    ArchiveShardSpec, CancelCoordinator, Emitter, EndpointConfig, JobEnvelope, ShardSpec, TargetColumnSpec,
};
use crate::sqlite_engine::{
    drop_sqlite_table_if_exists, merge_sqlite_staging_to_target, open_sqlite_readonly,
    open_sqlite_writable, prepare_sqlite_target_table, qualify_sqlite_table, quote_sqlite_ident,
    register_sqlite_cancel, stream_sqlite_to_csv, write_csv_chunk_to_sqlite,
};
use crate::telemetry::Telemetry;
use crossbeam_channel::{bounded, Receiver, Sender};
use serde_json::{json, Value};
use std::fs;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// Ephemeral RAII local SSD spill arena for Turbo / high-skew decoupled streaming.
/// Lazily creates its isolated directory only when RAM cache (`memory_budget_mb`) is 100% saturated,
/// sweeps stale >12h orphaned directories on first spill, never exposes OS paths in diagnostics,
/// and unconditionally deletes all spill files on completion, error, or abort.
struct SpillArena {
    base_dir: PathBuf,
    created: AtomicBool,
    dir_lock: Mutex<()>,
    seq: AtomicU64,
}

impl SpillArena {
    fn new() -> Self {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let pid = std::process::id();
        let root = std::env::temp_dir().join("dataog_dm_spill");
        let base_dir = root.join(format!("run_{}_{:x}", pid, nanos));
        Self {
            base_dir,
            created: AtomicBool::new(false),
            dir_lock: Mutex::new(()),
            seq: AtomicU64::new(0),
        }
    }

    fn ensure_dir(&self) -> Result<(), String> {
        if self.created.load(Ordering::Acquire) {
            return Ok(());
        }
        let _g = self
            .dir_lock
            .lock()
            .map_err(|_| "初始化本地临时中转目录锁异常".to_string())?;
        if self.created.load(Ordering::Relaxed) {
            return Ok(());
        }
        if let Some(parent) = self.base_dir.parent() {
            // Best-effort sweep of stale >12h orphaned run directories from hard crashes
            if let Ok(entries) = fs::read_dir(parent) {
                let now = SystemTime::now();
                for ent in entries.flatten() {
                    if let Ok(meta) = ent.metadata() {
                        if meta.is_dir() {
                            if let Ok(mtime) = meta.modified() {
                                if now.duration_since(mtime).map(|d| d.as_secs() > 43_200).unwrap_or(false) {
                                    let _ = fs::remove_dir_all(ent.path());
                                }
                            }
                        }
                    }
                }
            }
        }
        fs::create_dir_all(&self.base_dir)
            .map_err(|_| "无法创建本机硬盘临时中转缓存目录（请检查磁盘剩余空间）".to_string())?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = fs::set_permissions(&self.base_dir, fs::Permissions::from_mode(0o700));
        }
        self.created.store(true, Ordering::Release);
        Ok(())
    }

    fn spill_chunk(&self, bytes: &[u8]) -> Result<PathBuf, String> {
        self.ensure_dir()?;
        let idx = self.seq.fetch_add(1, Ordering::Relaxed);
        let p = self.base_dir.join(format!("c_{:08x}.bin", idx));
        fs::write(&p, bytes)
            .map_err(|_| "写入本机硬盘临时中转块失败（请检查磁盘剩余空间）".to_string())?;
        Ok(p)
    }
}

impl Drop for SpillArena {
    fn drop(&mut self) {
        if self.created.load(Ordering::Relaxed) {
            let _ = fs::remove_dir_all(&self.base_dir);
        }
    }
}

/// Table-wide concurrency gate limiting active target DB writer connections when async shard
/// drain + disk spill queues multiple read-completed shards ahead of slow targets.
struct WriterPermitPool {
    max_permits: usize,
    active: Mutex<usize>,
    cv: Condvar,
    fatal_abort: Option<Arc<AtomicBool>>,
}

struct WriterPermit<'a> {
    pool: &'a WriterPermitPool,
}

impl<'a> Drop for WriterPermit<'a> {
    fn drop(&mut self) {
        if let Ok(mut g) = self.pool.active.lock() {
            *g = g.saturating_sub(1);
            self.pool.cv.notify_one();
        }
    }
}

impl WriterPermitPool {
    fn new(max_permits: usize, fatal_abort: Option<Arc<AtomicBool>>) -> Self {
        Self {
            max_permits: max_permits.max(1),
            active: Mutex::new(0),
            cv: Condvar::new(),
            fatal_abort,
        }
    }

    fn is_fatal(&self) -> bool {
        self.fatal_abort
            .as_ref()
            .map(|f| f.load(Ordering::SeqCst))
            .unwrap_or(false)
    }

    fn notify_all(&self) {
        self.cv.notify_all();
    }

    fn acquire<'a>(&'a self, cancel: &CancelCoordinator) -> Result<WriterPermit<'a>, String> {
        let mut g = self
            .active
            .lock()
            .map_err(|_| "写入并发门控状态异常".to_string())?;
        while *g >= self.max_permits {
            if cancel.is_aborted() {
                return Err("任务已强行中止".to_string());
            }
            if self.is_fatal() {
                return Err("__PEER_FATAL_ABORT__".to_string());
            }
            let (ng, _) = self
                .cv
                .wait_timeout(g, Duration::from_millis(40))
                .map_err(|_| "写入并发门控等待异常".to_string())?;
            g = ng;
        }
        if cancel.is_aborted() {
            return Err("任务已强行中止".to_string());
        }
        if self.is_fatal() {
            return Err("__PEER_FATAL_ABORT__".to_string());
        }
        *g += 1;
        Ok(WriterPermit { pool: self })
    }
}

enum ChunkStorage {
    Memory(Vec<u8>),
    Spilled(PathBuf),
}

struct RawChunk {
    storage: ChunkStorage,
    rows: u64,
    tracked_ram_bytes: usize,
    tracked_spill_bytes: usize,
    telemetry: Telemetry,
}

#[inline]
fn has_staging_admission_capacity(
    in_flight: u64,
    spilled: u64,
    need_bytes: u64,
    mem_budget_bytes: u64,
    spill_enabled: bool,
    spill_limit_bytes: u64,
) -> bool {
    if in_flight == 0 || in_flight.saturating_add(need_bytes) <= mem_budget_bytes {
        return true;
    }
    if spill_enabled {
        return (in_flight == 0 && spilled == 0)
            || spilled.saturating_add(need_bytes) <= spill_limit_bytes;
    }
    false
}

impl RawChunk {
    fn new(bytes: Vec<u8>, rows: u64, telemetry: &Telemetry) -> Self {
        let tracked_ram_bytes = bytes.len();
        telemetry.add_in_flight(tracked_ram_bytes as i64);
        Self {
            storage: ChunkStorage::Memory(bytes),
            rows,
            tracked_ram_bytes,
            tracked_spill_bytes: 0,
            telemetry: telemetry.clone(),
        }
    }

    fn new_staged(
        bytes: Vec<u8>,
        rows: u64,
        telemetry: &Telemetry,
        spill_arena: Option<&SpillArena>,
        mem_budget_bytes: u64,
        spill_limit_bytes: u64,
    ) -> Result<Self, String> {
        let blen = bytes.len();
        if let Some(arena) = spill_arena {
            let cur_ram = telemetry.in_flight();
            let cur_spill = telemetry.spilled();
            let over_ram = cur_ram > 0 && cur_ram.saturating_add(blen as u64) > mem_budget_bytes;
            let can_spill = (cur_ram == 0 && cur_spill == 0)
                || cur_spill.saturating_add(blen as u64) <= spill_limit_bytes;
            if blen > 0 && over_ram && can_spill {
                let path = arena.spill_chunk(&bytes)?;
                drop(bytes);
                telemetry.add_spilled(blen as i64);
                return Ok(Self {
                    storage: ChunkStorage::Spilled(path),
                    rows,
                    tracked_ram_bytes: 0,
                    tracked_spill_bytes: blen,
                    telemetry: telemetry.clone(),
                });
            }
        }
        Ok(Self::new(bytes, rows, telemetry))
    }

    fn materialize(&mut self) -> Result<&[u8], String> {
        if let ChunkStorage::Spilled(ref path) = self.storage {
            let data = fs::read(path).map_err(|_| "读取本机硬盘临时中转块失败".to_string())?;
            let _ = fs::remove_file(path);
            if self.tracked_spill_bytes > 0 {
                let sb = self.tracked_spill_bytes as i64;
                self.tracked_spill_bytes = 0;
                self.telemetry.add_spilled(-sb);
            }
            let rb = data.len();
            self.tracked_ram_bytes = rb;
            self.telemetry.add_in_flight(rb as i64);
            self.storage = ChunkStorage::Memory(data);
        }
        match &self.storage {
            ChunkStorage::Memory(b) => Ok(b.as_slice()),
            ChunkStorage::Spilled(_) => unreachable!(),
        }
    }

    fn take_materialized_vec(&mut self) -> Result<Vec<u8>, String> {
        let _ = self.materialize()?;
        match std::mem::replace(&mut self.storage, ChunkStorage::Memory(Vec::new())) {
            ChunkStorage::Memory(v) => Ok(v),
            ChunkStorage::Spilled(_) => unreachable!(),
        }
    }

    fn disarm_ram_tracking(&mut self) -> u64 {
        let held = self.tracked_ram_bytes as u64;
        self.tracked_ram_bytes = 0;
        held
    }

    fn release_in_flight(&mut self) {
        if self.tracked_ram_bytes > 0 {
            let n = self.tracked_ram_bytes as i64;
            self.tracked_ram_bytes = 0;
            self.telemetry.add_in_flight(-n);
        }
        if self.tracked_spill_bytes > 0 {
            let sb = self.tracked_spill_bytes as i64;
            self.tracked_spill_bytes = 0;
            self.telemetry.add_spilled(-sb);
        }
        if let ChunkStorage::Spilled(ref path) = self.storage {
            let _ = fs::remove_file(path);
            self.storage = ChunkStorage::Memory(Vec::new());
        }
    }
}

impl Drop for RawChunk {
    fn drop(&mut self) {
        self.release_in_flight();
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum DialectFamily {
    PgDws(String), // DWS | PGSQL | KINGBASE
    Mysql,         // MYSQL | OCEANBASE | TIDB | GBASE
    Doris,         // DORIS | STARROCKS
    Inceptor,      // INCEPTOR | ARGODB | HIVE
    Sqlite,
}

fn classify_dialect(raw: &str) -> Result<DialectFamily, String> {
    let u = raw.trim().to_uppercase();
    if u.contains("DWS") || u.contains("GAUSS") {
        Ok(DialectFamily::PgDws("DWS".to_string()))
    } else if u == "PGSQL" || u.contains("POSTGRES") || u.contains("OPENGAUSS") {
        Ok(DialectFamily::PgDws("PGSQL".to_string()))
    } else if u.contains("KINGBASE") {
        Ok(DialectFamily::PgDws("KINGBASE".to_string()))
    } else if u == "DORIS" || u == "STARROCKS" {
        Ok(DialectFamily::Doris)
    } else if u == "MYSQL" || u == "MARIADB" || u == "OCEANBASE" || u == "TIDB" || u == "GBASE" {
        Ok(DialectFamily::Mysql)
    } else if u == "INCEPTOR" || u.contains("ARGODB") || u == "HIVE" {
        Ok(DialectFamily::Inceptor)
    } else if u == "SQLITE" {
        Ok(DialectFamily::Sqlite)
    } else {
        Err(format!("Rust Sidecar 暂不支持方言: {}", raw))
    }
}

fn build_select_sql(
    family: &DialectFamily,
    schema_name: &str,
    table_name: &str,
    select_exprs: &[String],
    predicate_sql: &str,
    partition_name: &str,
    table_sample_sql: &str,
) -> String {
    let fq = match family {
        DialectFamily::PgDws(_) => qualify_pg_table(schema_name, table_name),
        DialectFamily::Mysql | DialectFamily::Doris => qualify_mysql_table(schema_name, table_name),
        DialectFamily::Inceptor => qualify_inceptor_table(schema_name, table_name),
        DialectFamily::Sqlite => qualify_sqlite_table(schema_name, table_name),
    };
    let part_clause = match family {
        DialectFamily::PgDws(_) if !partition_name.trim().is_empty() => {
            format!(" PARTITION ({})", quote_pg_ident(partition_name))
        }
        DialectFamily::Inceptor if !table_sample_sql.trim().is_empty() => {
            format!(" {}", table_sample_sql.trim())
        }
        _ => String::new(),
    };
    let cols = select_exprs.join(", ");
    let pred = predicate_sql.trim();
    if pred.is_empty() {
        format!("SELECT {} FROM {}{}", cols, fq, part_clause)
    } else {
        format!("SELECT {} FROM {}{} WHERE {}", cols, fq, part_clause, pred)
    }
}

fn resolve_shard_select_sqls(
    family: &DialectFamily,
    schema_name: &str,
    table_name: &str,
    select_exprs: &[String],
    sh: &ShardSpec,
) -> Vec<String> {
    if matches!(family, DialectFamily::PgDws(_)) && !sh.partition_names.is_empty() {
        let mut out = Vec::with_capacity(sh.partition_names.len());
        for p in &sh.partition_names {
            let clean = p.trim();
            if !clean.is_empty() {
                out.push(build_select_sql(
                    family,
                    schema_name,
                    table_name,
                    select_exprs,
                    &sh.predicate_sql,
                    clean,
                    "",
                ));
            }
        }
        if !out.is_empty() {
            return out;
        }
    }
    vec![build_select_sql(
        family,
        schema_name,
        table_name,
        select_exprs,
        &sh.predicate_sql,
        &sh.partition_name,
        &sh.table_sample_sql,
    )]
}

fn is_transient_stream_error(err: &str) -> bool {
    let low = err.to_lowercase();
    // Never retry auth/TLS/handshake errors (those should fail fast for immediate fallback).
    if low.contains("握手")
        || low.contains("认证")
        || low.contains("tls")
        || low.contains("ssl")
        || low.contains("pg_hba")
        || low.contains("28p01")
        || low.contains("28000")
    {
        return false;
    }
    low.contains("10060")
        || low.contains("timed out")
        || low.contains("timeout")
        || low.contains("copy to stdout 读取中断")
        || low.contains("fetchresults 流读取中断")
        || low.contains("connection reset")
        || low.contains("broken pipe")
}

fn make_staging_table_name() -> String {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    format!("_dog_stg_{:08x}", (nanos & 0xFFFF_FFFF) as u32)
}

fn make_staging_ddl(
    family: &DialectFamily,
    schema_name: &str,
    target_table: &str,
    staging_table: &str,
    create_ddl: &str,
    target_cols: &[String],
) -> String {
    let (fq_tgt, fq_stg) = match family {
        DialectFamily::PgDws(_) => (
            qualify_pg_table(schema_name, target_table),
            qualify_pg_table(schema_name, staging_table),
        ),
        DialectFamily::Mysql | DialectFamily::Doris => (
            qualify_mysql_table(schema_name, target_table),
            qualify_mysql_table(schema_name, staging_table),
        ),
        DialectFamily::Inceptor => (
            qualify_inceptor_table(schema_name, target_table),
            qualify_inceptor_table(schema_name, staging_table),
        ),
        DialectFamily::Sqlite => (
            qualify_sqlite_table(schema_name, target_table),
            qualify_sqlite_table(schema_name, staging_table),
        ),
    };
    let replaced = create_ddl.replacen(&fq_tgt, &fq_stg, 1);
    if !create_ddl.trim().is_empty() && replaced != create_ddl {
        return replaced;
    }
    if !create_ddl.trim().is_empty() {
        let unquoted_fq = if schema_name.trim().is_empty() {
            target_table.trim().to_string()
        } else {
            format!("{}.{}", schema_name.trim(), target_table.trim())
        };
        let replaced2 = create_ddl.replacen(&unquoted_fq, &fq_stg, 1);
        if replaced2 != create_ddl {
            return replaced2;
        }
    }
    let cols_ddl = target_cols
        .iter()
        .map(|c| match family {
            DialectFamily::PgDws(_) => format!("{} TEXT", quote_pg_ident(c)),
            DialectFamily::Mysql | DialectFamily::Doris => {
                format!("`{}` TEXT", c.trim().replace('`', "``"))
            }
            DialectFamily::Inceptor => format!("{} STRING", quote_inceptor_ident(c)),
            DialectFamily::Sqlite => format!("{} TEXT", quote_sqlite_ident(c)),
        })
        .collect::<Vec<_>>()
        .join(", ");
    format!("CREATE TABLE {} ({})", fq_stg, cols_ddl)
}

#[derive(Debug, Clone)]
struct StageError {
    stage: String,
    sql: String,
    message: String,
}

impl StageError {
    fn new(stage: &str, sql: impl Into<String>, message: impl Into<String>) -> Self {
        Self {
            stage: stage.to_string(),
            sql: sql.into(),
            message: message.into(),
        }
    }
}

type WriterErr = (Option<String>, String);

#[derive(Debug, Clone)]
struct ShardFailure {
    stage: String,
    sql: String,
    message: String,
    committed_rows: u64,
}

fn format_target_write_sql(
    family: &DialectFamily,
    schema_name: &str,
    table_name: &str,
    target_cols: &[String],
    target_partition_keys: &[String],
) -> String {
    match family {
        DialectFamily::PgDws(_) => {
            let fq = qualify_pg_table(schema_name, table_name);
            let cols = target_cols
                .iter()
                .map(|c| quote_pg_ident(c))
                .collect::<Vec<_>>()
                .join(", ");
            format!("COPY {} ({}) FROM STDIN WITH (FORMAT csv, NULL '\\N')", fq, cols)
        }
        DialectFamily::Inceptor => {
            let fq = qualify_inceptor_table(schema_name, table_name);
            let clean_pks: Vec<String> = target_partition_keys
                .iter()
                .map(|k| k.trim().trim_matches('`').trim_matches('"').to_string())
                .filter(|k| !k.is_empty())
                .collect();
            if clean_pks.is_empty() {
                format!("INSERT INTO TABLE {} SELECT ... FROM system.dual", fq)
            } else {
                let pspec = clean_pks
                    .iter()
                    .map(|k| format!("{} = ...", quote_inceptor_ident(k)))
                    .collect::<Vec<_>>()
                    .join(", ");
                format!(
                    "INSERT INTO TABLE {} PARTITION ({}) SELECT ... FROM system.dual",
                    fq, pspec
                )
            }
        }
        DialectFamily::Mysql => {
            let fq = qualify_mysql_table(schema_name, table_name);
            let cols = target_cols
                .iter()
                .map(|c| format!("`{}`", c.trim().replace('`', "``")))
                .collect::<Vec<_>>()
                .join(", ");
            format!("INSERT INTO {} ({}) VALUES (...)", fq, cols)
        }
        DialectFamily::Doris => {
            let fq = qualify_mysql_table(schema_name, table_name);
            let cols = target_cols
                .iter()
                .map(|c| format!("`{}`", c.trim().replace('`', "``")))
                .collect::<Vec<_>>()
                .join(", ");
            format!("STREAM LOAD {} ({})", fq, cols)
        }
        DialectFamily::Sqlite => {
            let fq = qualify_sqlite_table(schema_name, table_name);
            let cols = target_cols
                .iter()
                .map(|c| quote_sqlite_ident(c))
                .collect::<Vec<_>>()
                .join(", ");
            format!("INSERT INTO {} ({}) VALUES (...)", fq, cols)
        }
    }
}

fn infer_prepare_sql_hint(
    family: &DialectFamily,
    schema_name: &str,
    table_name: &str,
    create_ddl: &str,
    write_mode: &str,
    delete_where_sql: &str,
    is_resume: bool,
) -> String {
    let fq = match family {
        DialectFamily::PgDws(_) => qualify_pg_table(schema_name, table_name),
        DialectFamily::Mysql | DialectFamily::Doris => qualify_mysql_table(schema_name, table_name),
        DialectFamily::Inceptor => qualify_inceptor_table(schema_name, table_name),
        DialectFamily::Sqlite => qualify_sqlite_table(schema_name, table_name),
    };
    let mode = write_mode.trim().to_lowercase();
    if !is_resume && mode == "truncate" {
        return format!("TRUNCATE TABLE {}", fq);
    }
    if !is_resume && mode == "delete_insert" {
        return if delete_where_sql.trim().is_empty() {
            format!("DELETE FROM {}", fq)
        } else {
            format!("DELETE FROM {} WHERE {}", fq, delete_where_sql.trim())
        };
    }
    if !create_ddl.trim().is_empty() {
        return create_ddl.trim().to_string();
    }
    String::new()
}

pub fn execute_job_envelope(
    env: &JobEnvelope,
    emitter: &Emitter,
    cancel: &CancelCoordinator,
) -> Value {
    let telemetry = Telemetry::new();
    let ticker = telemetry.spawn_emitter(emitter.clone());

    let result = match env.job_mode.trim().to_lowercase().as_str() {
        "export" => run_export_job(env, emitter, cancel, &telemetry),
        "restore" => run_restore_job(env, emitter, cancel, &telemetry),
        _ => run_db2db_job(env, emitter, cancel, &telemetry),
    };

    telemetry.stop();
    let _ = ticker.join();

    match result {
        Ok(val) => val,
        Err(err) => json!({
            "event": "done",
            "ok": false,
            "rows_done": 0,
            "bytes_done": 0,
            "rows_read": telemetry.rows_read(),
            "bytes_read": telemetry.bytes_read(),
            "done_shards": 0,
            "failed_shards": 1,
            "sql_proofs": if err.sql.is_empty() { Vec::<String>::new() } else { vec![err.sql.clone()] },
            "errors": [err.message.clone()],
            "failed_stage": err.stage.clone(),
            "failed_sql": err.sql.clone(),
            "error_details": [{
                "stage": err.stage,
                "sql": err.sql,
                "message": err.message,
                "rows_done": 0,
                "elapsed_ms": telemetry.elapsed_ms(),
            }],
            "archive_shards": [],
            "elapsed_ms": telemetry.elapsed_ms(),
        }),
    }
}

fn prepare_target_and_staging(
    tgt_ep: &EndpointConfig,
    tgt_fam: &DialectFamily,
    env: &JobEnvelope,
    use_staging: bool,
    write_table: &str,
    cancel: &CancelCoordinator,
) -> Result<Vec<String>, StageError> {
    if cancel.is_aborted() {
        return Err(StageError::new("prepare", "", "任务已强行中止"));
    }
    let eff_mode = if use_staging {
        "append"
    } else {
        env.write_mode.as_str()
    };
    let prep_hint_sql = infer_prepare_sql_hint(
        tgt_fam,
        &env.tgt_schema,
        &env.tgt_table,
        &env.create_ddl,
        eff_mode,
        &env.delete_where_sql,
        env.is_resume,
    );
    let mut proofs = Vec::new();
    match tgt_fam {
        DialectFamily::PgDws(_) => {
            let mut conn = PgConn::connect(tgt_ep, 30, false)
                .map_err(|e| StageError::new("prepare", "", e))?;
            let hook_id = conn.register_cancel(cancel);
            let prep_res = (|| -> Result<(), StageError> {
                proofs.extend(
                    prepare_pg_target_table(
                        &mut conn,
                        &env.tgt_schema,
                        &env.tgt_table,
                        &env.create_ddl,
                        eff_mode,
                        &env.delete_where_sql,
                        env.auto_create_target,
                        env.is_resume,
                    )
                    .map_err(|e| StageError::new("prepare", prep_hint_sql.clone(), e))?,
                );
                if use_staging {
                    let stg_ddl = make_staging_ddl(
                        tgt_fam,
                        &env.tgt_schema,
                        &env.tgt_table,
                        write_table,
                        &env.create_ddl,
                        &env.target_cols,
                    );
                    let fq_stg = qualify_pg_table(&env.tgt_schema, write_table);
                    let _ = conn.exec_simple(&format!("DROP TABLE IF EXISTS {}", fq_stg));
                    conn.exec_simple(&stg_ddl)
                        .map_err(|e| StageError::new("prepare", stg_ddl.clone(), e))?;
                    proofs.push(format!("-- Rust 创建高速临时表 {}", write_table));
                }
                Ok(())
            })();
            cancel.unregister_hook(hook_id);
            prep_res?;
        }
        DialectFamily::Mysql | DialectFamily::Doris => {
            let mut conn = open_mysql_conn(tgt_ep, false)
                .map_err(|e| StageError::new("prepare", "", e))?;
            let hook_id = register_mysql_cancel(&conn, tgt_ep, cancel);
            let prep_res = (|| -> Result<(), StageError> {
                proofs.extend(
                    prepare_mysql_target_table(
                        &mut conn,
                        &env.tgt_schema,
                        &env.tgt_table,
                        &env.create_ddl,
                        eff_mode,
                        &env.delete_where_sql,
                        env.auto_create_target,
                        env.is_resume,
                    )
                    .map_err(|e| StageError::new("prepare", prep_hint_sql.clone(), e))?,
                );
                if use_staging {
                    let stg_ddl = make_staging_ddl(
                        tgt_fam,
                        &env.tgt_schema,
                        &env.tgt_table,
                        write_table,
                        &env.create_ddl,
                        &env.target_cols,
                    );
                    drop_mysql_table_if_exists(&mut conn, &env.tgt_schema, write_table);
                    mysql::prelude::Queryable::query_drop(&mut conn, &stg_ddl)
                        .map_err(|e| StageError::new("prepare", stg_ddl.clone(), format!("创建临时表失败: {}", e)))?;
                    proofs.push(format!("-- Rust 创建高速临时表 {}", write_table));
                }
                Ok(())
            })();
            cancel.unregister_hook(hook_id);
            prep_res?;
        }
        DialectFamily::Inceptor => {
            let mut conn = InceptorConn::connect(tgt_ep, 30)
                .map_err(|e| StageError::new("prepare", "", e))?;
            let hook_id = conn.register_cancel(cancel);
            let prep_res = (|| -> Result<(), StageError> {
                proofs.extend(
                    prepare_inceptor_target_table(
                        &mut conn,
                        &env.tgt_schema,
                        &env.tgt_table,
                        &env.create_ddl,
                        eff_mode,
                        &env.delete_where_sql,
                        env.auto_create_target,
                        env.is_resume,
                        &env.target_partition_keys,
                    )
                    .map_err(|e| StageError::new("prepare", prep_hint_sql.clone(), e))?,
                );
                if use_staging {
                    let stg_ddl = make_staging_ddl(
                        tgt_fam,
                        &env.tgt_schema,
                        &env.tgt_table,
                        write_table,
                        &env.create_ddl,
                        &env.target_cols,
                    );
                    drop_inceptor_table_if_exists(&mut conn, &env.tgt_schema, write_table);
                    conn.execute_statement_no_result(&stg_ddl)
                        .map_err(|e| StageError::new("prepare", stg_ddl.clone(), e))?;
                    proofs.push(format!("-- Rust 创建高速临时表 {}", write_table));
                }
                Ok(())
            })();
            cancel.unregister_hook(hook_id);
            prep_res?;
        }
        DialectFamily::Sqlite => {
            let conn = open_sqlite_writable(tgt_ep)
                .map_err(|e| StageError::new("prepare", "", e))?;
            let hook_id = register_sqlite_cancel(&conn, cancel);
            let prep_res = (|| -> Result<(), StageError> {
                proofs.extend(
                    prepare_sqlite_target_table(
                        &conn,
                        &env.tgt_schema,
                        &env.tgt_table,
                        &env.create_ddl,
                        eff_mode,
                        &env.delete_where_sql,
                        env.auto_create_target,
                        env.is_resume,
                    )
                    .map_err(|e| StageError::new("prepare", prep_hint_sql.clone(), e))?,
                );
                if use_staging {
                    let stg_ddl = make_staging_ddl(
                        tgt_fam,
                        &env.tgt_schema,
                        &env.tgt_table,
                        write_table,
                        &env.create_ddl,
                        &env.target_cols,
                    );
                    drop_sqlite_table_if_exists(&conn, &env.tgt_schema, write_table);
                    conn.execute_batch(&stg_ddl)
                        .map_err(|e| StageError::new("prepare", stg_ddl.clone(), format!("创建 SQLite 临时表失败: {}", e)))?;
                    proofs.push(format!("-- Rust 创建高速临时表 {}", write_table));
                }
                Ok(())
            })();
            cancel.unregister_hook(hook_id);
            prep_res?;
        }
    }
    Ok(proofs)
}

fn finalize_staging_merge(
    tgt_ep: &EndpointConfig,
    tgt_fam: &DialectFamily,
    env: &JobEnvelope,
    write_table: &str,
    do_merge: bool,
    cancel: &CancelCoordinator,
) -> Result<Option<String>, String> {
    let mut merge_sql = None;
    let merge_res: Result<(), String> = if do_merge {
        match tgt_fam {
            DialectFamily::PgDws(dialect) => {
                let mut conn = PgConn::connect(tgt_ep, 60, false)?;
                let hook_id = conn.register_cancel(cancel);
                let res = merge_pg_staging_to_target(
                    &mut conn,
                    dialect,
                    &env.tgt_schema,
                    write_table,
                    &env.tgt_table,
                    &env.target_cols,
                    &env.key_columns,
                );
                cancel.unregister_hook(hook_id);
                let sql = res?;
                merge_sql = Some(sql);
                Ok(())
            }
            DialectFamily::Mysql | DialectFamily::Doris => {
                let mut conn = open_mysql_conn(tgt_ep, false)?;
                let hook_id = register_mysql_cancel(&conn, tgt_ep, cancel);
                let res = merge_mysql_staging_to_target(
                    &mut conn,
                    &env.tgt_schema,
                    write_table,
                    &env.tgt_table,
                    &env.target_cols,
                    &env.key_columns,
                );
                cancel.unregister_hook(hook_id);
                let sql = res?;
                merge_sql = Some(sql);
                Ok(())
            }
            DialectFamily::Inceptor => {
                let mut conn = InceptorConn::connect(tgt_ep, 60)?;
                let hook_id = conn.register_cancel(cancel);
                let res = merge_inceptor_staging_to_target(
                    &mut conn,
                    &env.tgt_schema,
                    write_table,
                    &env.tgt_table,
                    &env.target_cols,
                    &env.key_columns,
                    &env.target_partition_keys,
                );
                cancel.unregister_hook(hook_id);
                let sql = res?;
                merge_sql = Some(sql);
                Ok(())
            }
            DialectFamily::Sqlite => {
                let conn = open_sqlite_writable(tgt_ep)?;
                let hook_id = register_sqlite_cancel(&conn, cancel);
                let res = merge_sqlite_staging_to_target(
                    &conn,
                    &env.tgt_schema,
                    write_table,
                    &env.tgt_table,
                    &env.target_cols,
                    &env.key_columns,
                );
                cancel.unregister_hook(hook_id);
                let sql = res?;
                merge_sql = Some(sql);
                Ok(())
            }
        }
    } else {
        Ok(())
    };

    // Always clean up staging table even if merge failed
    match tgt_fam {
        DialectFamily::PgDws(_) => {
            if let Ok(mut conn) = PgConn::connect(tgt_ep, 30, false) {
                let fq = qualify_pg_table(&env.tgt_schema, write_table);
                let _ = conn.exec_simple(&format!("DROP TABLE IF EXISTS {}", fq));
            }
        }
        DialectFamily::Mysql | DialectFamily::Doris => {
            if let Ok(mut conn) = open_mysql_conn(tgt_ep, false) {
                drop_mysql_table_if_exists(&mut conn, &env.tgt_schema, write_table);
            }
        }
        DialectFamily::Inceptor => {
            if let Ok(mut conn) = InceptorConn::connect(tgt_ep, 30) {
                drop_inceptor_table_if_exists(&mut conn, &env.tgt_schema, write_table);
            }
        }
        DialectFamily::Sqlite => {
            if let Ok(conn) = open_sqlite_writable(tgt_ep) {
                drop_sqlite_table_if_exists(&conn, &env.tgt_schema, write_table);
            }
        }
    }

    merge_res?;
    Ok(merge_sql)
}

type WriterJoinHandle = thread::JoinHandle<Result<(), WriterErr>>;

struct ShardDrainHandle {
    mask_handles: Vec<thread::JoinHandle<Result<(), String>>>,
    writer_handles: Vec<WriterJoinHandle>,
    shard_rows: Arc<AtomicU64>,
    shard_bytes: Arc<AtomicU64>,
    writer_failed: Arc<AtomicBool>,
    first_writer_err: Arc<Mutex<Option<WriterErr>>>,
    read_err: Option<(String, String)>,
    peer_aborted: Arc<AtomicBool>,
    fallback_write_sql: String,
    read_stage: String,
}

impl ShardDrainHandle {
    fn join_and_finalize(self) -> Result<(u64, u64), ShardFailure> {
        let mut mask_err: Option<String> = None;
        let mut writer_err: Option<(Option<String>, String)> = None;

        for mh in self.mask_handles {
            match mh.join() {
                Ok(Ok(())) => {}
                Ok(Err(e)) => {
                    if mask_err.is_none() {
                        mask_err = Some(e);
                    }
                }
                Err(_) => {
                    if mask_err.is_none() {
                        mask_err = Some("脱敏处理线程异常崩溃".to_string());
                    }
                }
            }
        }

        for wh in self.writer_handles {
            match wh.join() {
                Ok(Ok(())) => {}
                Ok(Err(e)) => {
                    if writer_err.is_none() {
                        writer_err = Some(e);
                    }
                }
                Err(_) => {
                    if writer_err.is_none() {
                        writer_err = Some((None, "目标写入线程异常崩溃".to_string()));
                    }
                }
            }
        }

        // Prefer root-cause target DB writer error over secondary reader channel-closed / abort message!
        let root_writer_err = self
            .first_writer_err
            .lock()
            .ok()
            .and_then(|g| g.clone())
            .or(writer_err);
        let committed_rows = self.shard_rows.load(Ordering::Relaxed);
        if !self.writer_failed.load(Ordering::SeqCst)
            && mask_err.is_none()
            && self.peer_aborted.load(Ordering::SeqCst)
        {
            if committed_rows == 0 {
                return Err(ShardFailure {
                    stage: "peer_abort".to_string(),
                    sql: String::new(),
                    message: String::new(),
                    committed_rows: 0,
                });
            }
            return Err(ShardFailure {
                stage: "write".to_string(),
                sql: self.fallback_write_sql,
                message: "其他并发分片写入异常触发联动中止，本分片未完整提交".to_string(),
                committed_rows,
            });
        }
        if self.writer_failed.load(Ordering::Relaxed) {
            if let Some((actual_sql, msg)) = root_writer_err {
                let eff_sql = actual_sql
                    .filter(|s| !s.trim().is_empty())
                    .unwrap_or(self.fallback_write_sql);
                return Err(ShardFailure {
                    stage: "write".to_string(),
                    sql: eff_sql,
                    message: msg,
                    committed_rows,
                });
            }
            if let Some(msg) = mask_err {
                return Err(ShardFailure {
                    stage: "transform".to_string(),
                    sql: String::new(),
                    message: msg,
                    committed_rows,
                });
            }
            if let Some((rsql, msg)) = self.read_err {
                return Err(ShardFailure {
                    stage: self.read_stage,
                    sql: rsql,
                    message: msg,
                    committed_rows,
                });
            }
        } else {
            if let Some((rsql, msg)) = self.read_err {
                return Err(ShardFailure {
                    stage: self.read_stage,
                    sql: rsql,
                    message: msg,
                    committed_rows,
                });
            }
            if let Some(msg) = mask_err {
                return Err(ShardFailure {
                    stage: "transform".to_string(),
                    sql: String::new(),
                    message: msg,
                    committed_rows,
                });
            }
            if let Some((actual_sql, msg)) = root_writer_err {
                let eff_sql = actual_sql
                    .filter(|s| !s.trim().is_empty())
                    .unwrap_or(self.fallback_write_sql);
                return Err(ShardFailure {
                    stage: "write".to_string(),
                    sql: eff_sql,
                    message: msg,
                    committed_rows,
                });
            }
        }
        Ok((committed_rows, self.shard_bytes.load(Ordering::Relaxed)))
    }
}

/// Core bounded byte-budget + optional SSD spill streaming pipeline for a single shard:
/// Reader -> Q1 -> (Optional C masking threads) -> Q2 -> W persistent parallel Writers.
/// Returns `(had_read_error, ShardDrainHandle)` so decoupled disk-spill runs can hand off
/// slow writer drains asynchronously while immediately continuing to read subsequent shards.
#[allow(clippy::too_many_arguments)]
fn start_and_read_shard_fanout<R>(
    tgt_ep: &EndpointConfig,
    tgt_fam: &DialectFamily,
    tgt_schema: &str,
    write_table: &str,
    target_cols: &[String],
    target_partition_keys: &[String],
    target_table_columns: &[TargetColumnSpec],
    inceptor_state: Option<&Arc<InceptorTableWriteState>>,
    inceptor_tgt_pool: Option<&Arc<InceptorConnPool>>,
    writer_permits: Option<&Arc<WriterPermitPool>>,
    spill_arena: Option<&Arc<SpillArena>>,
    table_fatal_abort: Option<&Arc<AtomicBool>>,
    masker: Option<RowMasker>,
    fanout_writers: usize,
    writer_slot_base: usize,
    chunk_bytes: usize,
    commit_bytes: usize,
    global_mem_budget_bytes: usize,
    spill_limit_bytes: u64,
    lag_limit_ms: u64,
    read_stage: &str,
    cancel: &CancelCoordinator,
    telemetry: &Telemetry,
    produce_chunks: R,
) -> (bool, ShardDrainHandle)
where
    R: FnOnce(
        &Sender<RawChunk>,
        &CancelCoordinator,
        &dyn Fn(usize) -> Result<(), String>,
    ) -> Result<(), (String, String)>,
{
    let effective_writers = match tgt_fam {
        DialectFamily::Sqlite => 1,
        DialectFamily::Inceptor => fanout_writers.clamp(1, 12),
        _ => fanout_writers.clamp(1, 32),
    };
    let mem_budget_u64 = global_mem_budget_bytes as u64;
    let q_cap = if spill_arena.is_some() {
        let eff_spill = spill_limit_bytes.min(32 * 1024 * 1024 * 1024) as usize;
        (global_mem_budget_bytes.saturating_add(eff_spill) / chunk_bytes.max(512 * 1024)).clamp(64, 32768)
    } else {
        (global_mem_budget_bytes / chunk_bytes.max(256 * 1024)).clamp(8, 4096)
    };
    let (q1_tx, q1_rx): (Sender<RawChunk>, Receiver<RawChunk>) = bounded(q_cap);

    let shard_rows = Arc::new(AtomicU64::new(0));
    let shard_bytes = Arc::new(AtomicU64::new(0));
    let writer_failed = Arc::new(AtomicBool::new(false));
    let reader_failed = Arc::new(AtomicBool::new(false));
    let peer_aborted = Arc::new(AtomicBool::new(false));
    let shard_src_cancel = CancelCoordinator::new();
    let lag_probe_supported = Arc::new(AtomicBool::new(lag_limit_ms > 0));

    let (write_rx, mask_handles): (Receiver<RawChunk>, Vec<thread::JoinHandle<Result<(), String>>>) =
        if let Some(m) = masker {
            let (q2_tx, q2_rx): (Sender<RawChunk>, Receiver<RawChunk>) = bounded(q_cap);
            let cpu_cnt = thread::available_parallelism()
                .map(|n| n.get())
                .unwrap_or(4);
            let mask_workers = cpu_cnt.clamp(2, 8);
            let mut handles = Vec::with_capacity(mask_workers);
            for _ in 0..mask_workers {
                let rx = q1_rx.clone();
                let tx = q2_tx.clone();
                let m_clone = m.clone();
                let c_clone = cancel.clone();
                let sc_clone = shard_src_cancel.clone();
                let t_clone = telemetry.clone();
                let wf_clone = writer_failed.clone();
                let rf_clone = reader_failed.clone();
                let tf_clone = table_fatal_abort.cloned();
                let pa_clone = peer_aborted.clone();
                let spill_m = spill_arena.cloned();
                handles.push(thread::spawn(move || -> Result<(), String> {
                    while let Ok(mut chunk) = rx.recv() {
                        if c_clone.is_aborted() {
                            return Err("任务已强行中止".to_string());
                        }
                        if wf_clone.load(Ordering::SeqCst) || rf_clone.load(Ordering::SeqCst) {
                            return Ok(());
                        }
                        if tf_clone.as_ref().map(|f| f.load(Ordering::SeqCst)).unwrap_or(false) {
                            pa_clone.store(true, Ordering::SeqCst);
                            sc_clone.request_abort();
                            return Ok(());
                        }
                        let raw_slice = match chunk.materialize() {
                            Ok(s) => s,
                            Err(e) => {
                                wf_clone.store(true, Ordering::SeqCst);
                                sc_clone.request_abort();
                                return Err(e);
                            }
                        };
                        let (new_bytes, rows) = match m_clone.transform_pg_csv_chunk(raw_slice) {
                            Ok(v) => v,
                            Err(e) => {
                                wf_clone.store(true, Ordering::SeqCst);
                                sc_clone.request_abort();
                                return Err(e);
                            }
                        };
                        chunk.release_in_flight();
                        drop(chunk);
                        let out_chunk = match RawChunk::new_staged(
                            new_bytes,
                            rows,
                            &t_clone,
                            spill_m.as_deref(),
                            mem_budget_u64,
                            spill_limit_bytes,
                        ) {
                            Ok(c) => c,
                            Err(e) => {
                                wf_clone.store(true, Ordering::SeqCst);
                                sc_clone.request_abort();
                                return Err(e);
                            }
                        };
                        if tx.send(out_chunk).is_err() {
                            break;
                        }
                    }
                    Ok(())
                }));
            }
            drop(q2_tx);
            (q2_rx, handles)
        } else {
            (q1_rx, Vec::new())
        };

    let mut writer_handles = Vec::with_capacity(effective_writers);
    let first_writer_err: Arc<Mutex<Option<WriterErr>>> = Arc::new(Mutex::new(None));

    for w_idx in 0..effective_writers {
        let rx = write_rx.clone();
        let ep = tgt_ep.clone();
        let fam = tgt_fam.clone();
        let schema = tgt_schema.to_string();
        let tbl = write_table.to_string();
        let cols = target_cols.to_vec();
        let part_keys = target_partition_keys.to_vec();
        let tbl_cols = target_table_columns.to_vec();
        let inc_state_w = inceptor_state.cloned();
        let inc_pool_w = inceptor_tgt_pool.cloned();
        let permits_w = writer_permits.cloned();
        let cancel_w = cancel.clone();
        let src_cancel_w = shard_src_cancel.clone();
        let tele_w = telemetry.clone();
        let s_rows = shard_rows.clone();
        let s_bytes = shard_bytes.clone();
        let w_failed = writer_failed.clone();
        let r_failed = reader_failed.clone();
        let p_aborted = peer_aborted.clone();
        let t_fatal_w = table_fatal_abort.cloned();
        let fw_err = first_writer_err.clone();
        let lag_ok = lag_probe_supported.clone();
        let w_slot = writer_slot_base.saturating_add(w_idx);

        writer_handles.push(thread::spawn(move || -> Result<(), (Option<String>, String)> {
            if t_fatal_w.as_ref().map(|f| f.load(Ordering::SeqCst)).unwrap_or(false) {
                p_aborted.store(true, Ordering::SeqCst);
                src_cancel_w.request_abort();
                return Ok(());
            }
            let res: Result<(), (Option<String>, String)> = match fam {
                DialectFamily::PgDws(_) => pg_persistent_copy_writer(
                    &ep,
                    &schema,
                    &tbl,
                    &cols,
                    commit_bytes,
                    lag_limit_ms,
                    w_slot,
                    permits_w.as_deref(),
                    &lag_ok,
                    &w_failed,
                    &r_failed,
                    &rx,
                    &cancel_w,
                    &tele_w,
                    &s_rows,
                    &s_bytes,
                )
                .map_err(|e| (None, e)),
                DialectFamily::Doris => doris_stream_load_writer(
                    &ep,
                    &schema,
                    &tbl,
                    &cols,
                    permits_w.as_deref(),
                    &w_failed,
                    &r_failed,
                    &rx,
                    &cancel_w,
                    &tele_w,
                    &s_rows,
                    &s_bytes,
                )
                .map_err(|e| (None, e)),
                DialectFamily::Mysql => mysql_batch_writer(
                    &ep,
                    &schema,
                    &tbl,
                    &cols,
                    permits_w.as_deref(),
                    &w_failed,
                    &r_failed,
                    &rx,
                    &cancel_w,
                    &tele_w,
                    &s_rows,
                    &s_bytes,
                )
                .map_err(|e| (None, e)),
                DialectFamily::Inceptor => inceptor_batch_writer(
                    &ep,
                    &schema,
                    &tbl,
                    &cols,
                    &part_keys,
                    &tbl_cols,
                    inc_state_w.as_ref(),
                    inc_pool_w.as_deref(),
                    w_slot,
                    &w_failed,
                    &r_failed,
                    t_fatal_w.as_deref(),
                    &p_aborted,
                    &rx,
                    &cancel_w,
                    &tele_w,
                    &s_rows,
                    &s_bytes,
                ),
                DialectFamily::Sqlite => sqlite_batch_writer(
                    &ep,
                    &schema,
                    &tbl,
                    &cols,
                    permits_w.as_deref(),
                    &w_failed,
                    &r_failed,
                    &rx,
                    &cancel_w,
                    &tele_w,
                    &s_rows,
                    &s_bytes,
                )
                .map_err(|e| (None, e)),
            };
            if let Err(ref e) = res {
                if e.1 == "__PEER_FATAL_ABORT__" {
                    p_aborted.store(true, Ordering::SeqCst);
                    src_cancel_w.request_abort();
                    return Ok(());
                }
                if let Ok(mut slot) = fw_err.lock() {
                    if slot.is_none() {
                        *slot = Some(e.clone());
                    }
                }
                w_failed.store(true, Ordering::SeqCst);
                if !cancel_w.is_aborted() {
                    if let Some(ref tf) = t_fatal_w {
                        tf.store(true, Ordering::SeqCst);
                    }
                    if let Some(ref pw) = permits_w {
                        pw.notify_all();
                    }
                    if let Some(ref ip) = inc_pool_w {
                        ip.notify_all();
                    }
                }
                src_cancel_w.request_abort();
            }
            res
        }));
    }
    drop(write_rx);

    let spill_enabled = spill_arena.is_some();
    let peer_aborted_bp = peer_aborted.clone();
    let backpressure_wait = |incoming_bytes: usize| -> Result<(), String> {
        if cancel.is_aborted() {
            return Err("任务已强行中止".to_string());
        }
        if writer_failed.load(Ordering::SeqCst) {
            return Err("目标写入通道发生异常，已中止读取".to_string());
        }
        if table_fatal_abort.map(|f| f.load(Ordering::SeqCst)).unwrap_or(false) {
            peer_aborted_bp.store(true, Ordering::SeqCst);
            return Err("目标写入通道发生异常，已中止读取".to_string());
        }
        let need = incoming_bytes as u64;
        loop {
            if cancel.is_aborted() {
                return Err("任务已强行中止".to_string());
            }
            if writer_failed.load(Ordering::SeqCst) {
                return Err("目标写入通道发生异常，已中止读取".to_string());
            }
            if table_fatal_abort.map(|f| f.load(Ordering::SeqCst)).unwrap_or(false) {
                peer_aborted_bp.store(true, Ordering::SeqCst);
                return Err("目标写入通道发生异常，已中止读取".to_string());
            }
            if has_staging_admission_capacity(
                telemetry.in_flight(),
                telemetry.spilled(),
                need,
                mem_budget_u64,
                spill_enabled,
                spill_limit_bytes,
            ) {
                break;
            }
            thread::sleep(Duration::from_millis(8));
        }
        telemetry.set_queue_depth(q1_tx.len());
        Ok(())
    };

    telemetry.inc_readers();
    let read_res = produce_chunks(&q1_tx, &shard_src_cancel, &backpressure_wait);
    telemetry.dec_readers();
    let had_read_err = read_res.is_err();
    if had_read_err {
        // Must signal reader failure BEFORE closing q1_tx so active PG/DWS COPY writers rollback instead of committing partial data!
        reader_failed.store(true, Ordering::SeqCst);
    }
    drop(q1_tx);

    let fallback_write_sql = format_target_write_sql(
        tgt_fam,
        tgt_schema,
        write_table,
        target_cols,
        target_partition_keys,
    );
    (
        had_read_err,
        ShardDrainHandle {
            mask_handles,
            writer_handles,
            shard_rows,
            shard_bytes,
            writer_failed,
            first_writer_err,
            read_err: read_res.err(),
            peer_aborted,
            fallback_write_sql,
            read_stage: read_stage.to_string(),
        },
    )
}

#[allow(clippy::too_many_arguments)]
fn run_chunk_fanout_to_target<R>(
    tgt_ep: &EndpointConfig,
    tgt_fam: &DialectFamily,
    tgt_schema: &str,
    write_table: &str,
    target_cols: &[String],
    target_partition_keys: &[String],
    target_table_columns: &[TargetColumnSpec],
    inceptor_state: Option<&Arc<InceptorTableWriteState>>,
    inceptor_tgt_pool: Option<&Arc<InceptorConnPool>>,
    writer_permits: Option<&Arc<WriterPermitPool>>,
    spill_arena: Option<&Arc<SpillArena>>,
    masker: Option<RowMasker>,
    fanout_writers: usize,
    writer_slot_base: usize,
    chunk_bytes: usize,
    commit_bytes: usize,
    global_mem_budget_bytes: usize,
    spill_limit_bytes: u64,
    lag_limit_ms: u64,
    read_stage: &str,
    cancel: &CancelCoordinator,
    telemetry: &Telemetry,
    produce_chunks: R,
) -> Result<(u64, u64), ShardFailure>
where
    R: FnOnce(
        &Sender<RawChunk>,
        &CancelCoordinator,
        &dyn Fn(usize) -> Result<(), String>,
    ) -> Result<(), (String, String)>,
{
    let (_had_err, handle) = start_and_read_shard_fanout(
        tgt_ep,
        tgt_fam,
        tgt_schema,
        write_table,
        target_cols,
        target_partition_keys,
        target_table_columns,
        inceptor_state,
        inceptor_tgt_pool,
        writer_permits,
        spill_arena,
        None,
        masker,
        fanout_writers,
        writer_slot_base,
        chunk_bytes,
        commit_bytes,
        global_mem_budget_bytes,
        spill_limit_bytes,
        lag_limit_ms,
        read_stage,
        cancel,
        telemetry,
        produce_chunks,
    );
    handle.join_and_finalize()
}

/// Persistent high-speed PostgreSQL / Huawei DWS COPY FROM STDIN writer.
/// Keeps a single COPY stream open across multiple chunks until `commit_bytes` (e.g. 64-128 MB)
/// so Huawei DWS column-store builds full 60,000+ row CUs with minimal 2PC GTM commits!
#[allow(clippy::too_many_arguments)]
fn pg_persistent_copy_writer(
    ep: &EndpointConfig,
    schema: &str,
    table: &str,
    target_cols: &[String],
    commit_bytes: usize,
    lag_limit_ms: u64,
    writer_slot: usize,
    permits: Option<&WriterPermitPool>,
    lag_supported: &AtomicBool,
    writer_failed: &AtomicBool,
    reader_failed: &AtomicBool,
    rx: &Receiver<RawChunk>,
    cancel: &CancelCoordinator,
    telemetry: &Telemetry,
    shard_rows: &AtomicU64,
    shard_bytes: &AtomicU64,
) -> Result<(), String> {
    // Wait for first chunk before even opening an extra writer connection (avoids idle connections on tiny tables)
    let first = match rx.recv() {
        Ok(c) => c,
        Err(_) => return Ok(()),
    };
    if cancel.is_aborted() {
        return Err("任务已强行中止".to_string());
    }
    if writer_failed.load(Ordering::SeqCst) || reader_failed.load(Ordering::SeqCst) {
        return Ok(());
    }
    let _permit = match permits {
        Some(p) => Some(p.acquire(cancel)?),
        None => None,
    };
    telemetry.inc_writers();
    let res = (|| -> Result<(), String> {
        let mut conn = PgConn::connect_with_slot(ep, 60, false, writer_slot)?;
        let hook_id = conn.register_cancel(cancel);
        let mut last_lag_check = Instant::now();
        let mut in_copy = false;
        let mut pending_bytes: usize = 0;
        let mut pending_rows: u64 = 0;

        let mut run_res: Result<(), String> = Ok(());
        for mut chunk in std::iter::once(first).chain(rx.iter()) {
            let row_cnt = chunk.rows;
            if cancel.is_aborted() {
                run_res = Err("任务已强行中止".to_string());
                break;
            }
            if writer_failed.load(Ordering::SeqCst) || reader_failed.load(Ordering::SeqCst) {
                break;
            }
            let raw_bytes = match chunk.materialize() {
                Ok(b) => b,
                Err(e) => {
                    run_res = Err(e);
                    break;
                }
            };
            let byte_len = raw_bytes.len();
            if !in_copy {
                // Optional throttled replication lag check ONLY between transactions (never inside COPY, max every 5s)
                if lag_limit_ms > 0
                    && lag_supported.load(Ordering::Relaxed)
                    && last_lag_check.elapsed() >= Duration::from_secs(5)
                {
                    last_lag_check = Instant::now();
                    match conn.probe_replication_lag_ms() {
                        Some(lag) if lag > lag_limit_ms => {
                            thread::sleep(Duration::from_millis(lag.min(2000)));
                        }
                        None => {
                            lag_supported.store(false, Ordering::Relaxed);
                        }
                        _ => {}
                    }
                }
                if let Err(e) = conn.begin_copy_in(schema, table, target_cols) {
                    run_res = Err(e);
                    break;
                }
                in_copy = true;
                pending_bytes = 0;
                pending_rows = 0;
            }

            if let Err(e) = conn.write_copy_in_bytes_with_progress(raw_bytes, |frame_len| {
                telemetry.add_written_bytes(frame_len as u64);
            }) {
                run_res = Err(e);
                break;
            }
            chunk.release_in_flight();
            telemetry.set_queue_depth(rx.len());
            telemetry.add_written_rows(row_cnt);
            pending_rows += row_cnt;
            pending_bytes += byte_len;

            if pending_bytes >= commit_bytes {
                if cancel.is_aborted() {
                    run_res = Err("任务已强行中止".to_string());
                    break;
                }
                if writer_failed.load(Ordering::SeqCst) || reader_failed.load(Ordering::SeqCst) {
                    break;
                }
                if let Err(e) = conn.finish_copy_in_commit() {
                    in_copy = false;
                    run_res = Err(e);
                    break;
                }
                shard_rows.fetch_add(pending_rows, Ordering::Relaxed);
                shard_bytes.fetch_add(pending_bytes as u64, Ordering::Relaxed);
                in_copy = false;
                pending_rows = 0;
                pending_bytes = 0;
            }
        }

        let aborted_or_failed = run_res.is_err()
            || cancel.is_aborted()
            || writer_failed.load(Ordering::SeqCst)
            || reader_failed.load(Ordering::SeqCst);

        if !aborted_or_failed && in_copy {
            match conn.finish_copy_in_commit() {
                Ok(_) => {
                    shard_rows.fetch_add(pending_rows, Ordering::Relaxed);
                    shard_bytes.fetch_add(pending_bytes as u64, Ordering::Relaxed);
                }
                Err(e) => {
                    run_res = Err(e);
                }
            }
            in_copy = false;
        }

        if aborted_or_failed && in_copy {
            let reason = if cancel.is_aborted() {
                "aborted by data-migrator-worker"
            } else if reader_failed.load(Ordering::SeqCst) {
                "source reader failed"
            } else {
                "writer failed"
            };
            conn.abort_copy_in(reason);
        }
        cancel.unregister_hook(hook_id);
        if run_res.is_ok() && cancel.is_aborted() {
            return Err("任务已强行中止".to_string());
        }
        run_res
    })();
    telemetry.dec_writers();
    res
}

#[allow(clippy::too_many_arguments)]
fn doris_stream_load_writer(
    ep: &EndpointConfig,
    schema: &str,
    table: &str,
    target_cols: &[String],
    permits: Option<&WriterPermitPool>,
    writer_failed: &AtomicBool,
    reader_failed: &AtomicBool,
    rx: &Receiver<RawChunk>,
    cancel: &CancelCoordinator,
    telemetry: &Telemetry,
    shard_rows: &AtomicU64,
    shard_bytes: &AtomicU64,
) -> Result<(), String> {
    let first = match rx.recv() {
        Ok(c) => c,
        Err(_) => return Ok(()),
    };
    if cancel.is_aborted() {
        return Err("任务已强行中止".to_string());
    }
    if writer_failed.load(Ordering::SeqCst) || reader_failed.load(Ordering::SeqCst) {
        return Ok(());
    }
    let _permit = match permits {
        Some(p) => Some(p.acquire(cancel)?),
        None => None,
    };
    telemetry.inc_writers();
    let res = (|| -> Result<(), String> {
        let mut fallback_mysql: Option<mysql::Conn> = None;
        let disable_sl = ep
            .extra_props
            .get("disable_stream_load")
            .and_then(|v| v.as_bool())
            .unwrap_or(false);

        for mut chunk in std::iter::once(first).chain(rx.iter()) {
            if cancel.is_aborted() {
                return Err("任务已强行中止".to_string());
            }
            if writer_failed.load(Ordering::SeqCst) || reader_failed.load(Ordering::SeqCst) {
                return Ok(());
            }
            let raw_bytes = chunk.materialize()?;
            let blen = raw_bytes.len();
            let written = if !disable_sl {
                match stream_load_doris_csv(ep, schema, table, target_cols, raw_bytes) {
                    Ok(n) => n,
                    Err(_) => {
                        if fallback_mysql.is_none() {
                            fallback_mysql = Some(open_mysql_conn(ep, false)?);
                        }
                        write_csv_chunk_to_mysql(
                            fallback_mysql.as_mut().unwrap(),
                            schema,
                            table,
                            target_cols,
                            raw_bytes,
                        )?
                    }
                }
            } else {
                if fallback_mysql.is_none() {
                    fallback_mysql = Some(open_mysql_conn(ep, false)?);
                }
                write_csv_chunk_to_mysql(
                    fallback_mysql.as_mut().unwrap(),
                    schema,
                    table,
                    target_cols,
                    raw_bytes,
                )?
            };
            chunk.release_in_flight();
            telemetry.set_queue_depth(rx.len());
            telemetry.add_written(written, blen as u64);
            shard_rows.fetch_add(written, Ordering::Relaxed);
            shard_bytes.fetch_add(blen as u64, Ordering::Relaxed);
        }
        Ok(())
    })();
    telemetry.dec_writers();
    res
}

#[allow(clippy::too_many_arguments)]
fn mysql_batch_writer(
    ep: &EndpointConfig,
    schema: &str,
    table: &str,
    target_cols: &[String],
    permits: Option<&WriterPermitPool>,
    writer_failed: &AtomicBool,
    reader_failed: &AtomicBool,
    rx: &Receiver<RawChunk>,
    cancel: &CancelCoordinator,
    telemetry: &Telemetry,
    shard_rows: &AtomicU64,
    shard_bytes: &AtomicU64,
) -> Result<(), String> {
    let first = match rx.recv() {
        Ok(c) => c,
        Err(_) => return Ok(()),
    };
    if cancel.is_aborted() {
        return Err("任务已强行中止".to_string());
    }
    if writer_failed.load(Ordering::SeqCst) || reader_failed.load(Ordering::SeqCst) {
        return Ok(());
    }
    let _permit = match permits {
        Some(p) => Some(p.acquire(cancel)?),
        None => None,
    };
    telemetry.inc_writers();
    let res = (|| -> Result<(), String> {
        let mut conn = open_mysql_conn(ep, false)?;
        let hook_id = register_mysql_cancel(&conn, ep, cancel);
        let loop_r = (|| -> Result<(), String> {
            for mut chunk in std::iter::once(first).chain(rx.iter()) {
                if cancel.is_aborted() {
                    return Err("任务已强行中止".to_string());
                }
                if writer_failed.load(Ordering::SeqCst) || reader_failed.load(Ordering::SeqCst) {
                    return Ok(());
                }
                let raw_bytes = chunk.materialize()?;
                let blen = raw_bytes.len();
                let written = write_csv_chunk_to_mysql(&mut conn, schema, table, target_cols, raw_bytes)?;
                chunk.release_in_flight();
                telemetry.set_queue_depth(rx.len());
                telemetry.add_written(written, blen as u64);
                shard_rows.fetch_add(written, Ordering::Relaxed);
                shard_bytes.fetch_add(blen as u64, Ordering::Relaxed);
            }
            Ok(())
        })();
        cancel.unregister_hook(hook_id);
        loop_r
    })();
    telemetry.dec_writers();
    res
}

#[allow(clippy::too_many_arguments)]
fn inceptor_batch_writer(
    ep: &EndpointConfig,
    schema: &str,
    table: &str,
    target_cols: &[String],
    target_partition_keys: &[String],
    target_table_columns: &[TargetColumnSpec],
    inceptor_state: Option<&Arc<InceptorTableWriteState>>,
    conn_pool: Option<&InceptorConnPool>,
    writer_slot: usize,
    writer_failed: &AtomicBool,
    reader_failed: &AtomicBool,
    table_fatal_abort: Option<&AtomicBool>,
    peer_aborted: &AtomicBool,
    rx: &Receiver<RawChunk>,
    cancel: &CancelCoordinator,
    telemetry: &Telemetry,
    shard_rows: &AtomicU64,
    shard_bytes: &AtomicU64,
) -> Result<(), (Option<String>, String)> {
    let first = match rx.recv() {
        Ok(c) => c,
        Err(_) => return Ok(()),
    };
    if cancel.is_aborted() {
        return Err((None, "任务已强行中止".to_string()));
    }
    if writer_failed.load(Ordering::SeqCst) || reader_failed.load(Ordering::SeqCst) {
        return Ok(());
    }
    if table_fatal_abort.map(|f| f.load(Ordering::SeqCst)).unwrap_or(false) {
        peer_aborted.store(true, Ordering::SeqCst);
        return Ok(());
    }

    let mut pooled = match conn_pool {
        Some(p) => Some(p.checkout(cancel).map_err(|e| (None, e))?),
        None => None,
    };
    if table_fatal_abort.map(|f| f.load(Ordering::SeqCst)).unwrap_or(false) {
        peer_aborted.store(true, Ordering::SeqCst);
        return Ok(());
    }
    let mut standalone = if pooled.is_none() {
        Some(InceptorConn::connect_with_slot(ep, 60, writer_slot).map_err(|e| (None, e))?)
    } else {
        None
    };

    telemetry.inc_writers();
    let res = {
        let conn: &mut InceptorConn = match (&mut pooled, &mut standalone) {
            (Some(p), _) => p.get_mut(),
            (_, Some(c)) => c,
            _ => unreachable!(),
        };
        let hook_id = conn.register_cancel(cancel);
        let total_pool_writers = conn_pool.map(|p| p.max_permits()).unwrap_or(6);
        let mut buffered = InceptorBufferedWriter::new_staggered(
            schema,
            table,
            target_cols,
            target_partition_keys,
            target_table_columns,
            inceptor_state.cloned(),
            64 * 1024 * 1024,
            writer_slot,
            total_pool_writers,
        )
        .map_err(|e| {
            cancel.unregister_hook(hook_id);
            telemetry.dec_writers();
            (None, e)
        })?;

        let inner_res = (|| -> Result<(), (Option<String>, String)> {
            for mut chunk in std::iter::once(first).chain(rx.iter()) {
                if cancel.is_aborted() {
                    return Err((None, "任务已强行中止".to_string()));
                }
                if writer_failed.load(Ordering::SeqCst) || reader_failed.load(Ordering::SeqCst) {
                    return Ok(());
                }
                // Materialize spilled chunk if needed, then transfer exact RAM byte tracking into buffered writer
                // so `in_flight` and `telemetry.add_written` tick smoothly after EVERY single committed SQL batch!
                let _ = chunk.materialize().map_err(|e| (None, e))?;
                let chunk_credit = chunk.disarm_ram_tracking();
                let raw_bytes = match &chunk.storage {
                    ChunkStorage::Memory(b) => b.as_slice(),
                    ChunkStorage::Spilled(_) => &[],
                };
                buffered
                    .push_csv_chunk(conn, raw_bytes, chunk_credit, Some(cancel), |written, released_b| {
                        if released_b > 0 {
                            telemetry.add_in_flight(-(released_b as i64));
                        }
                        if written > 0 || released_b > 0 {
                            telemetry.set_queue_depth(rx.len());
                            telemetry.add_written(written, released_b);
                            shard_rows.fetch_add(written, Ordering::Relaxed);
                            shard_bytes.fetch_add(released_b, Ordering::Relaxed);
                        }
                    })
                    .map_err(|(sql, msg)| (if sql.is_empty() { None } else { Some(sql) }, msg))?;
            }
            if cancel.is_aborted() {
                return Err((None, "任务已强行中止".to_string()));
            }
            if writer_failed.load(Ordering::SeqCst) || reader_failed.load(Ordering::SeqCst) {
                return Ok(());
            }
            buffered
                .finish(conn, Some(cancel), |written, released_b| {
                    if released_b > 0 {
                        telemetry.add_in_flight(-(released_b as i64));
                    }
                    if written > 0 || released_b > 0 {
                        telemetry.set_queue_depth(rx.len());
                        telemetry.add_written(written, released_b);
                        shard_rows.fetch_add(written, Ordering::Relaxed);
                        shard_bytes.fetch_add(released_b, Ordering::Relaxed);
                    }
                })
                .map_err(|(sql, msg)| (if sql.is_empty() { None } else { Some(sql) }, msg))
        })();

        let leftover = buffered.uncommitted_tracked_bytes();
        if leftover > 0 {
            telemetry.add_in_flight(-(leftover as i64));
        }
        cancel.unregister_hook(hook_id);
        inner_res
    };
    telemetry.dec_writers();
    if res.is_err() || cancel.is_aborted() {
        if let Some(ref mut p) = pooled {
            p.mark_poisoned();
        }
    }
    res
}

#[allow(clippy::too_many_arguments)]
fn sqlite_batch_writer(
    ep: &EndpointConfig,
    schema: &str,
    table: &str,
    target_cols: &[String],
    permits: Option<&WriterPermitPool>,
    writer_failed: &AtomicBool,
    reader_failed: &AtomicBool,
    rx: &Receiver<RawChunk>,
    cancel: &CancelCoordinator,
    telemetry: &Telemetry,
    shard_rows: &AtomicU64,
    shard_bytes: &AtomicU64,
) -> Result<(), String> {
    let first = match rx.recv() {
        Ok(c) => c,
        Err(_) => return Ok(()),
    };
    if cancel.is_aborted() {
        return Err("任务已强行中止".to_string());
    }
    if writer_failed.load(Ordering::SeqCst) || reader_failed.load(Ordering::SeqCst) {
        return Ok(());
    }
    let _permit = match permits {
        Some(p) => Some(p.acquire(cancel)?),
        None => None,
    };
    telemetry.inc_writers();
    let res = (|| -> Result<(), String> {
        let mut conn = open_sqlite_writable(ep)?;
        let hook_id = register_sqlite_cancel(&conn, cancel);
        let loop_r = (|| -> Result<(), String> {
            for mut chunk in std::iter::once(first).chain(rx.iter()) {
                if cancel.is_aborted() {
                    return Err("任务已强行中止".to_string());
                }
                if writer_failed.load(Ordering::SeqCst) || reader_failed.load(Ordering::SeqCst) {
                    return Ok(());
                }
                let raw_bytes = chunk.materialize()?;
                let blen = raw_bytes.len();
                let written = write_csv_chunk_to_sqlite(&mut conn, schema, table, target_cols, raw_bytes)?;
                chunk.release_in_flight();
                telemetry.set_queue_depth(rx.len());
                telemetry.add_written(written, blen as u64);
                shard_rows.fetch_add(written, Ordering::Relaxed);
                shard_bytes.fetch_add(blen as u64, Ordering::Relaxed);
            }
            Ok(())
        })();
        cancel.unregister_hook(hook_id);
        loop_r
    })();
    telemetry.dec_writers();
    res
}

#[allow(clippy::too_many_arguments)]
fn stream_source_shard(
    src_ep: &EndpointConfig,
    src_fam: &DialectFamily,
    inceptor_src_pool: Option<&InceptorConnPool>,
    spill_arena: Option<&SpillArena>,
    mem_budget_u64: u64,
    spill_limit_bytes: u64,
    select_sqls: &[String],
    batch_size: usize,
    chunk_bytes: usize,
    fanout_writers: usize,
    slot_idx: usize,
    cancel: &CancelCoordinator,
    shard_cancel: &CancelCoordinator,
    telemetry: &Telemetry,
    tx: &Sender<RawChunk>,
    backpressure_wait: &dyn Fn(usize) -> Result<(), String>,
) -> Result<(), (String, String)> {
    let first_sql = select_sqls.first().cloned().unwrap_or_default();
    match src_fam {
        DialectFamily::PgDws(_) => {
            let mut conn = PgConn::connect_with_slot(src_ep, 60, true, slot_idx)
                .map_err(|e| (first_sql.clone(), e))?;
            let hook_id = conn.register_cancel(cancel);
            let shard_hook_id = conn.register_cancel(shard_cancel);
            let warmup_bytes = (chunk_bytes / 8).clamp(256 * 1024, 1024 * 1024);
            let warmup_chunks = if fanout_writers > 1 {
                (fanout_writers * 2).min(32)
            } else {
                2
            };
            let mut splitter = CsvChunkSplitter::new_with_warmup(chunk_bytes, warmup_bytes, warmup_chunks);
            let mut stream_res: Result<(), (String, String)> = Ok(());
            let mut last_sql = first_sql;
            for sel_sql in select_sqls {
                last_sql = sel_sql.clone();
                if cancel.is_aborted() || shard_cancel.is_aborted() {
                    stream_res = Err((sel_sql.clone(), "任务已强行中止".to_string()));
                    break;
                }
                match conn.stream_copy_out_csv(sel_sql, cancel, |raw| {
                    telemetry.add_read_bytes(raw.len() as u64);
                    splitter.push(raw, |bytes, rows| {
                        telemetry.add_read_rows(rows);
                        backpressure_wait(bytes.len())?;
                        let chunk = RawChunk::new_staged(
                            bytes,
                            rows,
                            telemetry,
                            spill_arena,
                            mem_budget_u64,
                            spill_limit_bytes,
                        )?;
                        tx.send(chunk).map_err(|_| "目标写入通道已关闭".to_string())
                    })
                }) {
                    Ok(_) => {}
                    Err(e) => {
                        stream_res = Err((sel_sql.clone(), e));
                        break;
                    }
                }
            }
            let finish_res = if stream_res.is_ok() {
                splitter
                    .finish(|bytes, rows| {
                        telemetry.add_read_rows(rows);
                        backpressure_wait(bytes.len())?;
                        let chunk = RawChunk::new_staged(
                            bytes,
                            rows,
                            telemetry,
                            spill_arena,
                            mem_budget_u64,
                            spill_limit_bytes,
                        )?;
                        tx.send(chunk).map_err(|_| "目标写入通道已关闭".to_string())
                    })
                    .map_err(|e| (last_sql, e))
            } else {
                Ok(())
            };
            shard_cancel.unregister_hook(shard_hook_id);
            cancel.unregister_hook(hook_id);
            stream_res?;
            finish_res
        }
        DialectFamily::Mysql | DialectFamily::Doris => {
            let mut conn = open_mysql_conn(src_ep, true).map_err(|e| (first_sql.clone(), e))?;
            let hook_id = register_mysql_cancel(&conn, src_ep, cancel);
            let shard_hook_id = register_mysql_cancel(&conn, src_ep, shard_cancel);
            let mut res: Result<(), (String, String)> = Ok(());
            for sel_sql in select_sqls {
                res = stream_mysql_to_csv(&mut conn, sel_sql, chunk_bytes, cancel, |bytes, rows| {
                    telemetry.add_read(rows, bytes.len() as u64);
                    backpressure_wait(bytes.len())?;
                    let chunk = RawChunk::new_staged(
                        bytes,
                        rows,
                        telemetry,
                        spill_arena,
                        mem_budget_u64,
                        spill_limit_bytes,
                    )?;
                    tx.send(chunk).map_err(|_| "目标写入通道已关闭".to_string())
                })
                .map_err(|e| (sel_sql.clone(), e));
                if res.is_err() {
                    break;
                }
            }
            shard_cancel.unregister_hook(shard_hook_id);
            cancel.unregister_hook(hook_id);
            res
        }
        DialectFamily::Inceptor => {
            let mut pooled = match inceptor_src_pool {
                Some(p) => Some(p.checkout(cancel).map_err(|e| (first_sql.clone(), e))?),
                None => None,
            };
            let mut standalone = if pooled.is_none() {
                Some(InceptorConn::connect_with_slot(src_ep, 60, slot_idx).map_err(|e| (first_sql.clone(), e))?)
            } else {
                None
            };
            let res = {
                let conn: &mut InceptorConn = match (&mut pooled, &mut standalone) {
                    (Some(p), _) => p.get_mut(),
                    (_, Some(c)) => c,
                    _ => unreachable!(),
                };
                let hook_id = conn.register_cancel(cancel);
                let shard_hook_id = conn.register_cancel(shard_cancel);
                let mut r: Result<(), (String, String)> = Ok(());
                for sel_sql in select_sqls {
                    r = conn
                        .stream_query_to_csv(
                            sel_sql,
                            batch_size,
                            chunk_bytes,
                            fanout_writers,
                            cancel,
                            |bytes, rows| {
                                telemetry.add_read(rows, bytes.len() as u64);
                                backpressure_wait(bytes.len())?;
                                let chunk = RawChunk::new_staged(
                                    bytes,
                                    rows,
                                    telemetry,
                                    spill_arena,
                                    mem_budget_u64,
                                    spill_limit_bytes,
                                )?;
                                tx.send(chunk).map_err(|_| "目标写入通道已关闭".to_string())
                            },
                        )
                        .map_err(|e| (sel_sql.clone(), e));
                    if r.is_err() {
                        break;
                    }
                }
                shard_cancel.unregister_hook(shard_hook_id);
                cancel.unregister_hook(hook_id);
                r
            };
            if res.is_err() || cancel.is_aborted() || shard_cancel.is_aborted() {
                if let Some(ref mut p) = pooled {
                    p.mark_poisoned();
                }
            }
            res
        }
        DialectFamily::Sqlite => {
            let conn = open_sqlite_readonly(src_ep).map_err(|e| (first_sql.clone(), e))?;
            let hook_id = register_sqlite_cancel(&conn, cancel);
            let shard_hook_id = register_sqlite_cancel(&conn, shard_cancel);
            let mut res: Result<(), (String, String)> = Ok(());
            for sel_sql in select_sqls {
                res = stream_sqlite_to_csv(&conn, sel_sql, chunk_bytes, cancel, |bytes, rows| {
                    telemetry.add_read(rows, bytes.len() as u64);
                    backpressure_wait(bytes.len())?;
                    let chunk = RawChunk::new_staged(
                        bytes,
                        rows,
                        telemetry,
                        spill_arena,
                        mem_budget_u64,
                        spill_limit_bytes,
                    )?;
                    tx.send(chunk).map_err(|_| "目标写入通道已关闭".to_string())
                })
                .map_err(|e| (sel_sql.clone(), e));
                if res.is_err() {
                    break;
                }
            }
            shard_cancel.unregister_hook(shard_hook_id);
            cancel.unregister_hook(hook_id);
            res
        }
    }
}

fn run_db2db_job(
    env: &JobEnvelope,
    emitter: &Emitter,
    cancel: &CancelCoordinator,
    telemetry: &Telemetry,
) -> Result<Value, StageError> {
    let src_ep = env
        .source
        .as_ref()
        .ok_or_else(|| StageError::new("prepare", "", "db2db 任务缺少源端配置"))?;
    let tgt_ep = env
        .target
        .as_ref()
        .ok_or_else(|| StageError::new("prepare", "", "db2db 任务缺少目标端配置"))?;
    let src_fam = classify_dialect(&src_ep.db_type).map_err(|e| StageError::new("prepare", "", e))?;
    let tgt_fam = classify_dialect(&tgt_ep.db_type).map_err(|e| StageError::new("prepare", "", e))?;
    let masker = RowMasker::compile(&env.column_mappings, &env.mask_salt)
        .map_err(|e| StageError::new("transform", "", e))?;

    let mode = env.write_mode.trim().to_lowercase();
    let use_staging = mode == "upsert";
    let write_table = if use_staging {
        make_staging_table_name()
    } else {
        env.tgt_table.clone()
    };

    telemetry.set_phase("preparing", "正在准备目标表结构与写入通道...");
    emitter.emit_phase("preparing", "正在准备目标表结构与写入通道...");
    let sql_proofs = Arc::new(Mutex::new(prepare_target_and_staging(
        tgt_ep,
        &tgt_fam,
        env,
        use_staging,
        &write_table,
        cancel,
    )?));

    let pending: Vec<ShardSpec> = env
        .shards
        .iter()
        .filter(|s| s.status != "done")
        .cloned()
        .collect();

    let chunk_bytes = env.perf.chunk_bytes_mb.clamp(1, 64) * 1024 * 1024;
    let commit_bytes = env.perf.commit_bytes_mb.clamp(8, 256) * 1024 * 1024;
    let mem_budget_bytes = env.perf.memory_budget_mb.clamp(64, 32768) * 1024 * 1024;
    let spill_limit_bytes = (env.perf.disk_spill_limit_gb.clamp(1, 512) as u64) * 1024 * 1024 * 1024;
    let spill_arena: Option<Arc<SpillArena>> = if env.perf.disk_spill_enabled {
        Some(Arc::new(SpillArena::new()))
    } else {
        None
    };

    let eff_readers = env
        .perf
        .reader_concurrency
        .clamp(1, 32)
        .min(pending.len().max(1));
    let eff_writers = match tgt_fam {
        DialectFamily::Sqlite => 1,
        DialectFamily::Inceptor => env.perf.writer_concurrency.clamp(1, 12),
        _ => env.perf.writer_concurrency.clamp(1, 32),
    };
    let fanout_writers = if pending.len() <= 1 {
        eff_writers
    } else if matches!(tgt_fam, DialectFamily::Inceptor) && pending.len() > 2 {
        // Partitioned multi-shard writes to Inceptor perform best with 1 dedicated coalescing writer per active
        // partition shard (up to 6 concurrent warm sessions via InceptorConnPool) to eliminate intra-partition ZK lock clashes.
        1
    } else {
        (eff_writers / eff_readers).max(1)
    };

    let spill_suffix = if env.perf.disk_spill_enabled {
        " + 硬盘中转"
    } else {
        ""
    };
    let phase_label = match (&src_fam, &tgt_fam, masker.is_some()) {
        (DialectFamily::PgDws(_), DialectFamily::PgDws(_), false) => {
            format!(
                "Rust COPY 零解析直通中 (读 {} 路 · 写 {} 路 · 缓冲上限 {} MB{})",
                eff_readers,
                if pending.len() <= 1 {
                    fanout_writers
                } else {
                    eff_writers
                },
                env.perf.memory_budget_mb,
                spill_suffix
            )
        }
        (_, DialectFamily::Inceptor, _) => {
            format!(
                "Rust Inceptor 向量化批量灌入中 (读 {} 路 · 写 {} 路 · 缓冲 {} MB{})",
                eff_readers, eff_writers, env.perf.memory_budget_mb, spill_suffix
            )
        }
        (DialectFamily::Inceptor, _, _) => {
            format!(
                "Rust Inceptor 列式零拷贝抽取中 (读 {} 路 · 写 {} 路 · 缓冲 {} MB{})",
                eff_readers, eff_writers, env.perf.memory_budget_mb, spill_suffix
            )
        }
        _ => format!(
            "Rust 并发管道传输中 (读 {} 路 · 写 {} 路{})",
            eff_readers, eff_writers, spill_suffix
        ),
    };
    telemetry.set_phase("streaming", &phase_label);
    emitter.emit_phase("streaming", &phase_label);

    let total_rows = Arc::new(AtomicU64::new(0));
    let total_bytes = Arc::new(AtomicU64::new(0));
    let done_shards = Arc::new(AtomicU64::new(0));
    let failed_shards = Arc::new(AtomicU64::new(0));
    let errors: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
    let error_details: Arc<Mutex<Vec<Value>>> = Arc::new(Mutex::new(Vec::new()));
    let table_fatal_abort = Arc::new(AtomicBool::new(false));

    let inceptor_table_state: Option<Arc<InceptorTableWriteState>> =
        if matches!(tgt_fam, DialectFamily::Inceptor) {
            Some(Arc::new(InceptorTableWriteState::new()))
        } else {
            None
        };
    let inceptor_src_pool: Option<Arc<InceptorConnPool>> =
        if matches!(src_fam, DialectFamily::Inceptor) {
            Some(Arc::new(InceptorConnPool::new(
                src_ep.clone(),
                60,
                eff_readers.clamp(1, 16),
            )))
        } else {
            None
        };
    let inceptor_tgt_pool: Option<Arc<InceptorConnPool>> =
        if matches!(tgt_fam, DialectFamily::Inceptor) {
            Some(Arc::new(InceptorConnPool::new_with_abort(
                tgt_ep.clone(),
                60,
                eff_writers.clamp(1, 12),
                Some(table_fatal_abort.clone()),
            )))
        } else {
            None
        };
    let writer_permits: Option<Arc<WriterPermitPool>> =
        if matches!(tgt_fam, DialectFamily::Inceptor) {
            None
        } else {
            Some(Arc::new(WriterPermitPool::new(
                eff_writers,
                Some(table_fatal_abort.clone()),
            )))
        };

    // SQLite target must serialize shard writes (1 writer at a time)
    let shard_parallel = if matches!(tgt_fam, DialectFamily::Sqlite) {
        1
    } else {
        eff_readers
    };
    let async_drain_enabled = spill_arena.is_some() && !matches!(tgt_fam, DialectFamily::Sqlite);

    let record_shard_result = |sh: &ShardSpec,
                               elapsed: u64,
                               res: Result<(u64, u64), ShardFailure>,
                               cancel_ref: &CancelCoordinator,
                               emit_ref: &Emitter,
                               t_rows_ref: &AtomicU64,
                               t_bytes_ref: &AtomicU64,
                               d_shards_ref: &AtomicU64,
                               f_shards_ref: &AtomicU64,
                               errs_ref: &Mutex<Vec<String>>,
                               err_det_ref: &Mutex<Vec<Value>>,
                               fatal_ref: &AtomicBool|
     -> bool {
        match res {
            Ok((r, b)) => {
                t_rows_ref.fetch_add(r, Ordering::Relaxed);
                t_bytes_ref.fetch_add(b, Ordering::Relaxed);
                d_shards_ref.fetch_add(1, Ordering::Relaxed);
                emit_ref.emit_shard_update(sh, "done", r, b, elapsed, "");
                true
            }
            Err(sf) => {
                if cancel_ref.is_aborted() || (sf.stage == "peer_abort" && sf.committed_rows == 0) {
                    emit_ref.emit_shard_update(sh, "pending", 0, 0, elapsed, "");
                    return false;
                }
                if sf.stage == "write" || sf.stage == "transform" {
                    fatal_ref.store(true, Ordering::SeqCst);
                }
                f_shards_ref.fetch_add(1, Ordering::Relaxed);
                if let Ok(mut es) = errs_ref.lock() {
                    es.push(format!("{}: {}", sh.label, sf.message));
                }
                if let Ok(mut dets) = err_det_ref.lock() {
                    if dets.len() < 100 {
                        dets.push(json!({
                            "shard_id": sh.shard_id,
                            "shard_idx": sh.shard_idx,
                            "label": sh.label,
                            "partition_name": sh.partition_name,
                            "predicate_sql": sh.predicate_sql,
                            "stage": sf.stage,
                            "sql": sf.sql,
                            "message": sf.message,
                            "rows_done": sf.committed_rows,
                            "elapsed_ms": elapsed,
                        }));
                    }
                }
                emit_ref.emit_shard_update_with_diag(
                    sh,
                    "failed",
                    sf.committed_rows,
                    0,
                    elapsed,
                    &sf.message,
                    &sf.stage,
                    &sf.sql,
                );
                true
            }
        }
    };

    let (finisher_tx_opt, finisher_handles) = if async_drain_enabled {
        // Bound concurrent queued ShardDrainHandles so 1,000+ partition tables never spawn
        // thousands of idle writer/masker OS threads at once, while giving 12..32 shards of zero-stall lookahead.
        let drain_q_cap = (eff_readers.saturating_add(eff_writers.saturating_mul(2)))
            .clamp(12, 32)
            .min(pending.len().max(1));
        let (ftx, frx) = bounded::<(ShardSpec, Instant, ShardDrainHandle)>(drain_q_cap);
        let finisher_workers = eff_writers.clamp(2, 12).min(pending.len().max(1));
        let mut f_handles = Vec::with_capacity(finisher_workers);
        for _ in 0..finisher_workers {
            let frx_c = frx.clone();
            let cancel_f = cancel.clone();
            let emit_f = emitter.clone();
            let t_rows_f = total_rows.clone();
            let t_bytes_f = total_bytes.clone();
            let d_shards_f = done_shards.clone();
            let f_shards_f = failed_shards.clone();
            let errs_f = errors.clone();
            let err_det_f = error_details.clone();
            let fatal_f = table_fatal_abort.clone();
            f_handles.push(thread::spawn(move || {
                while let Ok((sh, t0, drain)) = frx_c.recv() {
                    let res = drain.join_and_finalize();
                    let elapsed = t0.elapsed().as_millis() as u64;
                    let _ = record_shard_result(
                        &sh,
                        elapsed,
                        res,
                        &cancel_f,
                        &emit_f,
                        &t_rows_f,
                        &t_bytes_f,
                        &d_shards_f,
                        &f_shards_f,
                        &errs_f,
                        &err_det_f,
                        &fatal_f,
                    );
                }
            }));
        }
        (Some(ftx), f_handles)
    } else {
        (None, Vec::new())
    };

    let (shard_tx, shard_rx) = bounded::<ShardSpec>(pending.len().max(1));
    for sh in pending {
        let _ = shard_tx.send(sh);
    }
    drop(shard_tx);

    let mut worker_handles = Vec::with_capacity(shard_parallel);
    for _ in 0..shard_parallel {
        let srx = shard_rx.clone();
        let ftx_c = finisher_tx_opt.clone();
        let src_ep_c = src_ep.clone();
        let tgt_ep_c = tgt_ep.clone();
        let src_fam_c = src_fam.clone();
        let tgt_fam_c = tgt_fam.clone();
        let src_schema = env.src_schema.clone();
        let src_table = env.src_table.clone();
        let tgt_schema = env.tgt_schema.clone();
        let write_tbl = write_table.clone();
        let select_exprs = env.select_exprs.clone();
        let target_cols = env.target_cols.clone();
        let target_part_keys = if use_staging {
            Vec::new()
        } else {
            env.target_partition_keys.clone()
        };
        let target_tbl_cols = if use_staging {
            Vec::new()
        } else {
            env.target_table_columns.clone()
        };
        let inc_state_c = inceptor_table_state.clone();
        let inc_src_pool_c = inceptor_src_pool.clone();
        let inc_tgt_pool_c = inceptor_tgt_pool.clone();
        let permits_c = writer_permits.clone();
        let spill_c = spill_arena.clone();
        let fatal_c = table_fatal_abort.clone();
        let masker_c = masker.clone();
        let cancel_c = cancel.clone();
        let tele_c = telemetry.clone();
        let emit_c = emitter.clone();
        let proofs_c = sql_proofs.clone();
        let t_rows = total_rows.clone();
        let t_bytes = total_bytes.clone();
        let d_shards = done_shards.clone();
        let f_shards = failed_shards.clone();
        let errs_c = errors.clone();
        let err_det_c = error_details.clone();
        let lag_limit = env.perf.lag_limit_ms;
        let sleep_ms = env.perf.shard_sleep_ms;
        let batch_size = env.perf.batch_size;

        worker_handles.push(thread::spawn(move || {
            while let Ok(sh) = srx.recv() {
                if cancel_c.is_paused()
                    || cancel_c.is_aborted()
                    || fatal_c.load(Ordering::SeqCst)
                {
                    break;
                }
                let t0 = Instant::now();
                let sel_sqls = resolve_shard_select_sqls(
                    &src_fam_c,
                    &src_schema,
                    &src_table,
                    &select_exprs,
                    &sh,
                );
                if let Ok(mut ps) = proofs_c.lock() {
                    for s in &sel_sqls {
                        if ps.len() >= 8 {
                            break;
                        }
                        ps.push(s.clone());
                    }
                }
                emit_c.emit_shard_update(&sh, "running", 0, 0, 0, "");

                let mut attempt = 0usize;
                let mut handed_off_async = false;
                let sync_res: Option<Result<(u64, u64), ShardFailure>> = loop {
                    let slot = sh.shard_idx.saturating_add(attempt);
                    let w_slot_base = sh.shard_idx.saturating_mul(fanout_writers.max(1)).saturating_add(attempt);
                    let (had_read_err, mut drain) = start_and_read_shard_fanout(
                        &tgt_ep_c,
                        &tgt_fam_c,
                        &tgt_schema,
                        &write_tbl,
                        &target_cols,
                        &target_part_keys,
                        &target_tbl_cols,
                        inc_state_c.as_ref(),
                        inc_tgt_pool_c.as_ref(),
                        permits_c.as_ref(),
                        spill_c.as_ref(),
                        Some(&fatal_c),
                        masker_c.clone(),
                        fanout_writers,
                        w_slot_base,
                        chunk_bytes,
                        commit_bytes,
                        mem_budget_bytes,
                        spill_limit_bytes,
                        lag_limit,
                        "extract",
                        &cancel_c,
                        &tele_c,
                        |tx, shard_cancel, bp| {
                            stream_source_shard(
                                &src_ep_c,
                                &src_fam_c,
                                inc_src_pool_c.as_deref(),
                                spill_c.as_deref(),
                                mem_budget_bytes as u64,
                                spill_limit_bytes,
                                &sel_sqls,
                                batch_size,
                                chunk_bytes,
                                fanout_writers,
                                slot,
                                &cancel_c,
                                shard_cancel,
                                &tele_c,
                                tx,
                                bp,
                            )
                        },
                    );

                    if !had_read_err {
                        if let Some(ref ftx) = ftx_c {
                            match ftx.send((sh.clone(), t0, drain)) {
                                Ok(()) => {
                                    handed_off_async = true;
                                    break None;
                                }
                                Err(err) => {
                                    drain = err.0 .2;
                                }
                            }
                        }
                    }

                    match drain.join_and_finalize() {
                        Ok(ok_v) => break Some(Ok(ok_v)),
                        Err(sf) => {
                            // Zero-duplicate automatic retry ONLY when 0 rows were committed to target DB!
                            if attempt == 0
                                && sf.committed_rows == 0
                                && !cancel_c.is_aborted()
                                && !cancel_c.is_paused()
                                && !fatal_c.load(Ordering::SeqCst)
                                && is_transient_stream_error(&sf.message)
                            {
                                attempt += 1;
                                for _ in 0..15 {
                                    if cancel_c.is_aborted() || cancel_c.is_paused() {
                                        break;
                                    }
                                    thread::sleep(Duration::from_millis(100));
                                }
                                if !cancel_c.is_aborted() && !cancel_c.is_paused() {
                                    continue;
                                }
                            }
                            break Some(Err(sf));
                        }
                    }
                };

                if !handed_off_async {
                    if let Some(res) = sync_res {
                        let elapsed = t0.elapsed().as_millis() as u64;
                        let keep_going = record_shard_result(
                            &sh,
                            elapsed,
                            res,
                            &cancel_c,
                            &emit_c,
                            &t_rows,
                            &t_bytes,
                            &d_shards,
                            &f_shards,
                            &errs_c,
                            &err_det_c,
                            &fatal_c,
                        );
                        if !keep_going {
                            break;
                        }
                    }
                }
                if sleep_ms > 0 && !cancel_c.is_aborted() {
                    thread::sleep(Duration::from_millis(sleep_ms));
                }
            }
        }));
    }

    drop(finisher_tx_opt);
    for h in worker_handles {
        let _ = h.join();
    }
    for fh in finisher_handles {
        let _ = fh.join();
    }

    if use_staging {
        let do_merge = failed_shards.load(Ordering::Relaxed) == 0
            && !cancel.is_aborted()
            && !cancel.is_paused();
        if do_merge {
            telemetry.set_phase("merging", "正在执行服务端集合级 MERGE 合并并清理临时表...");
            emitter.emit_phase("merging", "正在执行服务端集合级 MERGE 合并并清理临时表...");
        }
        match finalize_staging_merge(tgt_ep, &tgt_fam, env, &write_table, do_merge, cancel) {
            Ok(Some(msql)) => {
                if let Ok(mut ps) = sql_proofs.lock() {
                    ps.push(msql);
                }
            }
            Ok(None) => {}
            Err(e) => {
                failed_shards.fetch_add(1, Ordering::Relaxed);
                if let Ok(mut es) = errors.lock() {
                    es.push(e.clone());
                }
                if let Ok(mut dets) = error_details.lock() {
                    dets.push(json!({
                        "stage": "merge",
                        "sql": format!("MERGE INTO {}.{} USING {}", env.tgt_schema, env.tgt_table, write_table),
                        "message": e,
                        "rows_done": total_rows.load(Ordering::Relaxed),
                        "elapsed_ms": telemetry.elapsed_ms(),
                    }));
                }
            }
        }
    }

    let final_proofs = sql_proofs.lock().map(|g| g.clone()).unwrap_or_default();
    let final_errors = errors.lock().map(|g| g.clone()).unwrap_or_default();
    let final_err_details = error_details.lock().map(|g| g.clone()).unwrap_or_default();
    Ok(json!({
        "event": "done",
        "ok": final_errors.is_empty(),
        "rows_done": total_rows.load(Ordering::Relaxed),
        "bytes_done": total_bytes.load(Ordering::Relaxed),
        "rows_read": telemetry.rows_read(),
        "bytes_read": telemetry.bytes_read(),
        "done_shards": done_shards.load(Ordering::Relaxed),
        "failed_shards": failed_shards.load(Ordering::Relaxed),
        "sql_proofs": final_proofs,
        "errors": final_errors,
        "error_details": final_err_details,
        "archive_shards": [],
        "elapsed_ms": telemetry.elapsed_ms(),
    }))
}

fn run_export_job(
    env: &JobEnvelope,
    emitter: &Emitter,
    cancel: &CancelCoordinator,
    telemetry: &Telemetry,
) -> Result<Value, StageError> {
    let src_ep = env
        .source
        .as_ref()
        .ok_or_else(|| StageError::new("prepare", "", "export 任务缺少源端配置"))?;
    let src_fam = classify_dialect(&src_ep.db_type).map_err(|e| StageError::new("prepare", "", e))?;
    let masker = RowMasker::compile(&env.column_mappings, &env.mask_salt)
        .map_err(|e| StageError::new("transform", "", e))?;
    let chunk_bytes = env.perf.chunk_bytes_mb.clamp(1, 32) * 1024 * 1024;
    let pending: Vec<ShardSpec> = env
        .shards
        .iter()
        .filter(|s| s.status != "done")
        .cloned()
        .collect();

    let comp_label = env.archive_compression.to_uppercase();
    let phase_msg = format!("Rust {} 并发原子归档中...", comp_label);
    telemetry.set_phase("streaming", &phase_msg);
    emitter.emit_phase("streaming", &phase_msg);

    let eff_readers = env
        .perf
        .reader_concurrency
        .clamp(1, 16)
        .min(pending.len().max(1));
    let (shard_tx, shard_rx) = bounded::<ShardSpec>(pending.len().max(1));
    for sh in pending {
        let _ = shard_tx.send(sh);
    }
    drop(shard_tx);

    let exported_shards: Arc<Mutex<Vec<ArchiveShardSpec>>> = Arc::new(Mutex::new(Vec::new()));
    let sql_proofs: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
    let errors: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
    let error_details: Arc<Mutex<Vec<Value>>> = Arc::new(Mutex::new(Vec::new()));
    let total_rows = Arc::new(AtomicU64::new(0));
    let total_bytes = Arc::new(AtomicU64::new(0));
    let done_shards = Arc::new(AtomicU64::new(0));
    let failed_shards = Arc::new(AtomicU64::new(0));
    let mem_budget_u64 = (env.perf.memory_budget_mb.clamp(64, 32768) as u64) * 1024 * 1024;
    let export_src_pool: Option<Arc<InceptorConnPool>> =
        if matches!(src_fam, DialectFamily::Inceptor) {
            Some(Arc::new(InceptorConnPool::new(
                src_ep.clone(),
                60,
                eff_readers.clamp(1, 16),
            )))
        } else {
            None
        };

    let mut handles = Vec::with_capacity(eff_readers);
    for _ in 0..eff_readers {
        let srx = shard_rx.clone();
        let src_ep_c = src_ep.clone();
        let src_fam_c = src_fam.clone();
        let inc_src_pool_c = export_src_pool.clone();
        let src_schema = env.src_schema.clone();
        let src_table = env.src_table.clone();
        let select_exprs = env.select_exprs.clone();
        let target_cols = env.target_cols.clone();
        let arc_path = env.archive_path.clone();
        let arc_comp = env.archive_compression.clone();
        let slug = if env.table_slug.trim().is_empty() {
            "table".to_string()
        } else {
            env.table_slug.clone()
        };
        let masker_c = masker.clone();
        let cancel_c = cancel.clone();
        let tele_c = telemetry.clone();
        let emit_c = emitter.clone();
        let exp_c = exported_shards.clone();
        let proofs_c = sql_proofs.clone();
        let errs_c = errors.clone();
        let err_det_c = error_details.clone();
        let t_rows = total_rows.clone();
        let t_bytes = total_bytes.clone();
        let d_shards = done_shards.clone();
        let f_shards = failed_shards.clone();
        let batch_size = env.perf.batch_size;

        handles.push(thread::spawn(move || {
            while let Ok(sh) = srx.recv() {
                if cancel_c.is_paused() || cancel_c.is_aborted() {
                    break;
                }
                let t0 = Instant::now();
                let sel_sqls = resolve_shard_select_sqls(
                    &src_fam_c,
                    &src_schema,
                    &src_table,
                    &select_exprs,
                    &sh,
                );
                if let Ok(mut ps) = proofs_c.lock() {
                    for s in &sel_sqls {
                        if ps.len() >= 8 {
                            break;
                        }
                        ps.push(s.clone());
                    }
                }
                emit_c.emit_shard_update(&sh, "running", 0, 0, 0, "");

                let res = (|| -> Result<ArchiveShardSpec, StageError> {
                    let mut writer = AtomicArchiveShardWriter::create(
                        &arc_path,
                        &slug,
                        sh.shard_idx,
                        &target_cols,
                        &arc_comp,
                    )
                    .map_err(|e| StageError::new("archive_write", "", e))?;
                    let (q_tx, q_rx) = bounded::<RawChunk>(8);
                    let src_ep_r = src_ep_c.clone();
                    let src_fam_r = src_fam_c.clone();
                    let inc_pool_r = inc_src_pool_c.clone();
                    let cancel_r = cancel_c.clone();
                    let shard_cancel_r = CancelCoordinator::new();
                    let shard_cancel_w = shard_cancel_r.clone();
                    let tele_r = tele_c.clone();
                    let sel_r = sel_sqls.clone();
                    let slot_r = sh.shard_idx;
                    let reader_th = thread::spawn(move || {
                        tele_r.inc_readers();
                        let bp_export = |incoming_bytes: usize| -> Result<(), String> {
                            loop {
                                if cancel_r.is_aborted() {
                                    return Err("任务已强行中止".to_string());
                                }
                                if shard_cancel_r.is_aborted() {
                                    return Err("归档写入通道发生异常，已中止读取".to_string());
                                }
                                if has_staging_admission_capacity(
                                    tele_r.in_flight(),
                                    0,
                                    incoming_bytes as u64,
                                    mem_budget_u64,
                                    false,
                                    0,
                                ) {
                                    return Ok(());
                                }
                                thread::sleep(Duration::from_millis(8));
                            }
                        };
                        let r = stream_source_shard(
                            &src_ep_r,
                            &src_fam_r,
                            inc_pool_r.as_deref(),
                            None,
                            mem_budget_u64,
                            0,
                            &sel_r,
                            batch_size,
                            chunk_bytes,
                            1,
                            slot_r,
                            &cancel_r,
                            &shard_cancel_r,
                            &tele_r,
                            &q_tx,
                            &bp_export,
                        );
                        tele_r.dec_readers();
                        r
                    });

                    tele_c.inc_writers();
                    let mut write_err: Option<StageError> = None;
                    while let Ok(mut chunk) = q_rx.recv() {
                        if cancel_c.is_aborted() {
                            write_err = Some(StageError::new("archive_write", "", "任务已强行中止"));
                            break;
                        }
                        let (eff_bytes, eff_rows) = if let Some(ref m) = masker_c {
                            let raw_slice = match chunk.materialize() {
                                Ok(s) => s,
                                Err(e) => {
                                    write_err = Some(StageError::new("archive_write", "", e));
                                    shard_cancel_w.request_abort();
                                    break;
                                }
                            };
                            match m.transform_pg_csv_chunk(raw_slice) {
                                Ok(v) => v,
                                Err(e) => {
                                    write_err = Some(StageError::new("transform", "", e));
                                    shard_cancel_w.request_abort();
                                    break;
                                }
                            }
                        } else {
                            let rcnt = chunk.rows;
                            match chunk.take_materialized_vec() {
                                Ok(v) => (v, rcnt),
                                Err(e) => {
                                    write_err = Some(StageError::new("archive_write", "", e));
                                    shard_cancel_w.request_abort();
                                    break;
                                }
                            }
                        };
                        match writer.write_pg_csv_chunk(&eff_bytes, eff_rows) {
                            Ok(n) => {
                                chunk.release_in_flight();
                                tele_c.add_written(n, eff_bytes.len() as u64);
                            }
                            Err(e) => {
                                write_err = Some(StageError::new("archive_write", "", e));
                                shard_cancel_w.request_abort();
                                break;
                            }
                        }
                    }
                    tele_c.dec_writers();
                    drop(q_rx);
                    let read_res = reader_th.join().unwrap_or_else(|_| {
                        Err((
                            sel_sqls.first().cloned().unwrap_or_default(),
                            "读取线程崩溃".to_string(),
                        ))
                    });
                    if let Some(e) = write_err {
                        return Err(e);
                    }
                    read_res.map_err(|(rsql, msg)| StageError::new("extract", rsql, msg))?;
                    writer
                        .commit()
                        .map_err(|e| StageError::new("archive_write", "", e))
                })();

                let elapsed = t0.elapsed().as_millis() as u64;
                match res {
                    Ok(meta) => {
                        t_rows.fetch_add(meta.rows, Ordering::Relaxed);
                        t_bytes.fetch_add(meta.bytes, Ordering::Relaxed);
                        d_shards.fetch_add(1, Ordering::Relaxed);
                        emit_c.emit_shard_update(&sh, "done", meta.rows, meta.bytes, elapsed, "");
                        if let Ok(mut list) = exp_c.lock() {
                            list.push(meta);
                        }
                    }
                    Err(se) => {
                        if cancel_c.is_aborted() {
                            emit_c.emit_shard_update(&sh, "pending", 0, 0, elapsed, "");
                            break;
                        }
                        f_shards.fetch_add(1, Ordering::Relaxed);
                        if let Ok(mut es) = errs_c.lock() {
                            es.push(format!("{}: {}", sh.label, se.message));
                        }
                        if let Ok(mut dets) = err_det_c.lock() {
                            if dets.len() < 100 {
                                dets.push(json!({
                                    "shard_id": sh.shard_id,
                                    "shard_idx": sh.shard_idx,
                                    "label": sh.label,
                                    "partition_name": sh.partition_name,
                                    "predicate_sql": sh.predicate_sql,
                                    "stage": se.stage,
                                    "sql": se.sql,
                                    "message": se.message,
                                    "rows_done": 0,
                                    "elapsed_ms": elapsed,
                                }));
                            }
                        }
                        emit_c.emit_shard_update_with_diag(
                            &sh,
                            "failed",
                            0,
                            0,
                            elapsed,
                            &se.message,
                            &se.stage,
                            &se.sql,
                        );
                    }
                }
            }
        }));
    }

    for h in handles {
        let _ = h.join();
    }

    let mut arc_list = exported_shards.lock().map(|g| g.clone()).unwrap_or_default();
    arc_list.sort_by_key(|a| a.shard_idx);
    let final_proofs = sql_proofs.lock().map(|g| g.clone()).unwrap_or_default();
    let final_errors = errors.lock().map(|g| g.clone()).unwrap_or_default();
    let final_err_details = error_details.lock().map(|g| g.clone()).unwrap_or_default();

    Ok(json!({
        "event": "done",
        "ok": final_errors.is_empty(),
        "rows_done": total_rows.load(Ordering::Relaxed),
        "bytes_done": total_bytes.load(Ordering::Relaxed),
        "rows_read": telemetry.rows_read(),
        "bytes_read": telemetry.bytes_read(),
        "done_shards": done_shards.load(Ordering::Relaxed),
        "failed_shards": failed_shards.load(Ordering::Relaxed),
        "sql_proofs": final_proofs,
        "errors": final_errors,
        "error_details": final_err_details,
        "archive_shards": arc_list,
        "elapsed_ms": telemetry.elapsed_ms(),
    }))
}

fn run_restore_job(
    env: &JobEnvelope,
    emitter: &Emitter,
    cancel: &CancelCoordinator,
    telemetry: &Telemetry,
) -> Result<Value, StageError> {
    let tgt_ep = env
        .target
        .as_ref()
        .ok_or_else(|| StageError::new("prepare", "", "restore 任务缺少目标端配置"))?;
    let tgt_fam = classify_dialect(&tgt_ep.db_type).map_err(|e| StageError::new("prepare", "", e))?;
    let masker = RowMasker::compile(&env.column_mappings, &env.mask_salt)
        .map_err(|e| StageError::new("transform", "", e))?;

    let mode = env.write_mode.trim().to_lowercase();
    let use_staging = mode == "upsert";
    let write_table = if use_staging {
        make_staging_table_name()
    } else {
        env.tgt_table.clone()
    };

    telemetry.set_phase("preparing", "正在准备目标还原表...");
    emitter.emit_phase("preparing", "正在准备目标还原表...");
    let sql_proofs = Arc::new(Mutex::new(prepare_target_and_staging(
        tgt_ep,
        &tgt_fam,
        env,
        use_staging,
        &write_table,
        cancel,
    )?));

    let pending: Vec<ShardSpec> = env
        .shards
        .iter()
        .filter(|s| s.status != "done")
        .cloned()
        .collect();

    let chunk_bytes = env.perf.chunk_bytes_mb.clamp(1, 64) * 1024 * 1024;
    let commit_bytes = env.perf.commit_bytes_mb.clamp(8, 256) * 1024 * 1024;
    let mem_budget_bytes = env.perf.memory_budget_mb.clamp(64, 32768) * 1024 * 1024;
    let spill_limit_bytes = (env.perf.disk_spill_limit_gb.clamp(1, 512) as u64) * 1024 * 1024 * 1024;
    let restore_spill: Option<Arc<SpillArena>> = if env.perf.disk_spill_enabled {
        Some(Arc::new(SpillArena::new()))
    } else {
        None
    };
    let eff_writers = match tgt_fam {
        DialectFamily::Sqlite => 1,
        DialectFamily::Inceptor => env.perf.writer_concurrency.clamp(1, 12),
        _ => env.perf.writer_concurrency.clamp(1, 32),
    };
    let restore_parallel = if matches!(tgt_fam, DialectFamily::Sqlite) {
        1
    } else {
        env.perf
            .reader_concurrency
            .clamp(1, 12)
            .min(pending.len().max(1))
    };
    let restore_fanout = if pending.len() <= 1 {
        eff_writers
    } else if matches!(tgt_fam, DialectFamily::Inceptor) && pending.len() > 2 {
        1
    } else {
        (eff_writers / restore_parallel).max(1)
    };

    telemetry.set_phase("streaming", "Rust 归档并行直灌目标库中...");
    emitter.emit_phase("streaming", "Rust 归档并行直灌目标库中...");

    let total_rows = Arc::new(AtomicU64::new(0));
    let total_bytes = Arc::new(AtomicU64::new(0));
    let done_shards = Arc::new(AtomicU64::new(0));
    let failed_shards = Arc::new(AtomicU64::new(0));
    let errors: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
    let error_details: Arc<Mutex<Vec<Value>>> = Arc::new(Mutex::new(Vec::new()));
    let inceptor_restore_state: Option<Arc<InceptorTableWriteState>> =
        if matches!(tgt_fam, DialectFamily::Inceptor) {
            Some(Arc::new(InceptorTableWriteState::new()))
        } else {
            None
        };
    let inceptor_restore_pool: Option<Arc<InceptorConnPool>> =
        if matches!(tgt_fam, DialectFamily::Inceptor) {
            Some(Arc::new(InceptorConnPool::new(
                tgt_ep.clone(),
                60,
                eff_writers.clamp(1, 12),
            )))
        } else {
            None
        };

    let restore_source_cols: Vec<String> = env
        .column_mappings
        .iter()
        .filter(|c| c.keep && !c.source_column.trim().is_empty())
        .map(|c| c.source_column.trim().to_string())
        .collect();

    let (r_shard_tx, r_shard_rx) = bounded::<ShardSpec>(pending.len().max(1));
    for sh in pending {
        let _ = r_shard_tx.send(sh);
    }
    drop(r_shard_tx);

    let mut r_handles = Vec::with_capacity(restore_parallel);
    for _ in 0..restore_parallel {
        let srx = r_shard_rx.clone();
        let tgt_ep_c = tgt_ep.clone();
        let tgt_fam_c = tgt_fam.clone();
        let tgt_schema = env.tgt_schema.clone();
        let write_tbl = write_table.clone();
        let target_cols = env.target_cols.clone();
        let eff_part_keys = if use_staging {
            Vec::new()
        } else {
            env.target_partition_keys.clone()
        };
        let eff_tbl_cols = if use_staging {
            Vec::new()
        } else {
            env.target_table_columns.clone()
        };
        let arc_path = env.archive_path.clone();
        let src_cols = restore_source_cols.clone();
        let inc_state_c = inceptor_restore_state.clone();
        let inc_pool_c = inceptor_restore_pool.clone();
        let spill_c = restore_spill.clone();
        let masker_c = masker.clone();
        let lag_ms = env.perf.lag_limit_ms;
        let cancel_c = cancel.clone();
        let tele_c = telemetry.clone();
        let emit_c = emitter.clone();
        let t_rows = total_rows.clone();
        let t_bytes = total_bytes.clone();
        let d_shards = done_shards.clone();
        let f_shards = failed_shards.clone();
        let errs_c = errors.clone();
        let err_det_c = error_details.clone();

        r_handles.push(thread::spawn(move || {
            while let Ok(sh) = srx.recv() {
                if cancel_c.is_paused() || cancel_c.is_aborted() {
                    break;
                }
                let arc_sh = match sh.archive_shard.as_ref() {
                    Some(a) => a.clone(),
                    None => {
                        f_shards.fetch_add(1, Ordering::Relaxed);
                        if let Ok(mut es) = errs_c.lock() {
                            es.push(format!("{}: 缺少归档分片元数据", sh.label));
                        }
                        if let Ok(mut dets) = err_det_c.lock() {
                            dets.push(json!({
                                "shard_id": sh.shard_id,
                                "shard_idx": sh.shard_idx,
                                "label": sh.label,
                                "stage": "archive_read",
                                "sql": "",
                                "message": "缺少归档分片元数据",
                                "rows_done": 0,
                                "elapsed_ms": 0,
                            }));
                        }
                        continue;
                    }
                };
                let t0 = Instant::now();
                emit_c.emit_shard_update(&sh, "running", 0, 0, 0, "");

                let res = run_chunk_fanout_to_target(
                    &tgt_ep_c,
                    &tgt_fam_c,
                    &tgt_schema,
                    &write_tbl,
                    &target_cols,
                    &eff_part_keys,
                    &eff_tbl_cols,
                    inc_state_c.as_ref(),
                    inc_pool_c.as_ref(),
                    None,
                    spill_c.as_ref(),
                    masker_c.clone(),
                    restore_fanout,
                    sh.shard_idx.saturating_mul(restore_fanout.max(1)),
                    chunk_bytes,
                    commit_bytes,
                    mem_budget_bytes,
                    spill_limit_bytes,
                    lag_ms,
                    "archive_read",
                    &cancel_c,
                    &tele_c,
                    |tx, _shard_cancel, bp| {
                        stream_archive_shard_to_pg_csv(
                            &arc_path,
                            &arc_sh,
                            &src_cols,
                            chunk_bytes,
                            &cancel_c,
                            |bytes, rows| {
                                tele_c.add_read(rows, bytes.len() as u64);
                                bp(bytes.len())?;
                                let chunk = RawChunk::new_staged(
                                    bytes,
                                    rows,
                                    &tele_c,
                                    spill_c.as_deref(),
                                    mem_budget_bytes as u64,
                                    spill_limit_bytes,
                                )?;
                                tx.send(chunk).map_err(|_| "目标写入通道已关闭".to_string())
                            },
                        )
                        .map(|_| ())
                        .map_err(|e| (String::new(), e))
                    },
                );

                let elapsed = t0.elapsed().as_millis() as u64;
                match res {
                    Ok((r, b)) => {
                        t_rows.fetch_add(r, Ordering::Relaxed);
                        t_bytes.fetch_add(b, Ordering::Relaxed);
                        d_shards.fetch_add(1, Ordering::Relaxed);
                        emit_c.emit_shard_update(&sh, "done", r, b, elapsed, "");
                    }
                    Err(sf) => {
                        if cancel_c.is_aborted() {
                            emit_c.emit_shard_update(&sh, "pending", 0, 0, elapsed, "");
                            break;
                        }
                        f_shards.fetch_add(1, Ordering::Relaxed);
                        if let Ok(mut es) = errs_c.lock() {
                            es.push(format!("{}: {}", sh.label, sf.message));
                        }
                        if let Ok(mut dets) = err_det_c.lock() {
                            dets.push(json!({
                                "shard_id": sh.shard_id,
                                "shard_idx": sh.shard_idx,
                                "label": sh.label,
                                "stage": sf.stage,
                                "sql": sf.sql,
                                "message": sf.message,
                                "rows_done": sf.committed_rows,
                                "elapsed_ms": elapsed,
                            }));
                        }
                        emit_c.emit_shard_update_with_diag(
                            &sh,
                            "failed",
                            sf.committed_rows,
                            0,
                            elapsed,
                            &sf.message,
                            &sf.stage,
                            &sf.sql,
                        );
                    }
                }
            }
        }));
    }
    for rh in r_handles {
        let _ = rh.join();
    }

    if use_staging {
        let do_merge = failed_shards.load(Ordering::Relaxed) == 0
            && !cancel.is_aborted()
            && !cancel.is_paused();
        match finalize_staging_merge(tgt_ep, &tgt_fam, env, &write_table, do_merge, cancel) {
            Ok(Some(msql)) => {
                if let Ok(mut ps) = sql_proofs.lock() {
                    ps.push(msql);
                }
            }
            Ok(None) => {}
            Err(e) => {
                failed_shards.fetch_add(1, Ordering::Relaxed);
                if let Ok(mut es) = errors.lock() {
                    es.push(e.clone());
                }
                if let Ok(mut dets) = error_details.lock() {
                    dets.push(json!({
                        "stage": "merge",
                        "sql": format!("MERGE INTO {}.{} USING {}", env.tgt_schema, env.tgt_table, write_table),
                        "message": e,
                        "rows_done": total_rows.load(Ordering::Relaxed),
                        "elapsed_ms": telemetry.elapsed_ms(),
                    }));
                }
            }
        }
    }

    let final_proofs = sql_proofs.lock().map(|g| g.clone()).unwrap_or_default();
    let final_errors = errors.lock().map(|g| g.clone()).unwrap_or_default();
    let final_err_details = error_details.lock().map(|g| g.clone()).unwrap_or_default();
    Ok(json!({
        "event": "done",
        "ok": final_errors.is_empty(),
        "rows_done": total_rows.load(Ordering::Relaxed),
        "bytes_done": total_bytes.load(Ordering::Relaxed),
        "rows_read": telemetry.rows_read(),
        "bytes_read": telemetry.bytes_read(),
        "done_shards": done_shards.load(Ordering::Relaxed),
        "failed_shards": failed_shards.load(Ordering::Relaxed),
        "sql_proofs": final_proofs,
        "errors": final_errors,
        "error_details": final_err_details,
        "archive_shards": [],
        "elapsed_ms": telemetry.elapsed_ms(),
    }))
}

#[allow(dead_code)]
fn _keep_pg_norm(_s: &str) -> String {
    normalize_pg_dialect(_s)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_build_select_sql_with_dws_partition() {
        let fam = DialectFamily::PgDws("DWS".to_string());
        let cols = vec!["\"id\"".to_string(), "\"amt\"".to_string()];
        let s1 = build_select_sql(&fam, "dw", "fact_tx", &cols, "", "p_202612", "");
        assert_eq!(
            s1,
            "SELECT \"id\", \"amt\" FROM \"dw\".\"fact_tx\" PARTITION (\"p_202612\")"
        );
        let s2 = build_select_sql(&fam, "dw", "fact_tx", &cols, "amt > 0", "p_202612", "");
        assert_eq!(
            s2,
            "SELECT \"id\", \"amt\" FROM \"dw\".\"fact_tx\" PARTITION (\"p_202612\") WHERE amt > 0"
        );
        let s3 = build_select_sql(&fam, "dw", "fact_tx", &cols, "amt > 0", "", "");
        assert_eq!(
            s3,
            "SELECT \"id\", \"amt\" FROM \"dw\".\"fact_tx\" WHERE amt > 0"
        );

        // Inceptor TABLESAMPLE bucket sharding
        let inc_fam = DialectFamily::Inceptor;
        let inc_cols = vec!["`id`".to_string(), "`amt`".to_string()];
        let s_inc = build_select_sql(
            &inc_fam,
            "dw_bank",
            "fact_tx",
            &inc_cols,
            "dt = '20261214'",
            "",
            "TABLESAMPLE(BUCKET 2 OUT OF 8)",
        );
        assert_eq!(
            s_inc,
            "SELECT `id`, `amt` FROM `dw_bank`.`fact_tx` TABLESAMPLE(BUCKET 2 OUT OF 8) WHERE dt = '20261214'"
        );

        // DWS grouped multi-partition shard SQL expansion
        let sh = ShardSpec {
            shard_id: "g0".to_string(),
            shard_idx: 0,
            label: "分区组 #1".to_string(),
            predicate_sql: "amt > 0".to_string(),
            partition_name: String::new(),
            partition_names: vec!["p_01".to_string(), "p_02".to_string()],
            table_sample_sql: String::new(),
            status: "pending".to_string(),
            strategy: "partition".to_string(),
            archive_shard: None,
        };
        let sqls = resolve_shard_select_sqls(&fam, "dw", "fact_tx", &cols, &sh);
        assert_eq!(sqls.len(), 2);
        assert_eq!(
            sqls[0],
            "SELECT \"id\", \"amt\" FROM \"dw\".\"fact_tx\" PARTITION (\"p_01\") WHERE amt > 0"
        );
        assert_eq!(
            sqls[1],
            "SELECT \"id\", \"amt\" FROM \"dw\".\"fact_tx\" PARTITION (\"p_02\") WHERE amt > 0"
        );
    }

    #[test]
    fn test_raw_chunk_raii_releases_in_flight_on_drop_and_cancel_late_hook() {
        let tele = Telemetry::new();
        assert_eq!(tele.in_flight(), 0);
        {
            let mut c1 = RawChunk::new(vec![0u8; 4096], 10, &tele);
            let _c2 = RawChunk::new(vec![0u8; 2048], 5, &tele);
            assert_eq!(tele.in_flight(), 6144);
            c1.release_in_flight();
            assert_eq!(tele.in_flight(), 2048);
        }
        // Dropping both chunks must return in_flight to exactly 0 (no double-decrement, no leak).
        assert_eq!(tele.in_flight(), 0);

        let coord = CancelCoordinator::new();
        coord.request_abort();
        let fired = Arc::new(AtomicBool::new(false));
        let fired_c = fired.clone();
        coord.register_hook(Box::new(move || {
            fired_c.store(true, Ordering::SeqCst);
        }));
        for _ in 0..50 {
            if fired.load(Ordering::SeqCst) {
                break;
            }
            thread::sleep(Duration::from_millis(10));
        }
        assert!(fired.load(Ordering::SeqCst));
    }

    #[test]
    fn test_format_target_write_sql_and_prepare_hint_per_dialect() {
        let cols = vec!["id".to_string(), "dw_snsh_dt".to_string()];
        let inc_plain = format_target_write_sql(&DialectFamily::Inceptor, "dw_bank", "t_out", &cols, &[]);
        assert_eq!(inc_plain, "INSERT INTO TABLE `dw_bank`.`t_out` SELECT ... FROM system.dual");

        let inc_part = format_target_write_sql(
            &DialectFamily::Inceptor,
            "dw_bank",
            "t_out",
            &cols,
            &["dw_snsh_dt".to_string()],
        );
        assert_eq!(
            inc_part,
            "INSERT INTO TABLE `dw_bank`.`t_out` PARTITION (`dw_snsh_dt` = ...) SELECT ... FROM system.dual"
        );

        let pg_sql = format_target_write_sql(&DialectFamily::PgDws("DWS".to_string()), "dw", "t_out", &cols, &[]);
        assert!(pg_sql.starts_with("COPY \"dw\".\"t_out\" (\"id\", \"dw_snsh_dt\") FROM STDIN"));

        let del_hint = infer_prepare_sql_hint(
            &DialectFamily::Inceptor,
            "dw_bank",
            "t_out",
            "",
            "delete_insert",
            "dw_snsh_dt = '2026-07-31'",
            false,
        );
        assert_eq!(del_hint, "DELETE FROM `dw_bank`.`t_out` WHERE dw_snsh_dt = '2026-07-31'");
    }

    #[test]
    fn test_hybrid_ram_and_disk_spill_arena_raii_lifecycle() {
        let tele = Telemetry::new();
        let arena = SpillArena::new();
        let arena_dir = arena.base_dir.clone();
        // Lazy directory creation: while RAM budget (8192 B) has room, zero disk touch!
        let c1 = RawChunk::new_staged(vec![b'A'; 4096], 4, &tele, Some(&arena), 8192, 65536).unwrap();
        let c2 = RawChunk::new_staged(vec![b'B'; 4096], 4, &tele, Some(&arena), 8192, 65536).unwrap();
        assert_eq!(tele.in_flight(), 8192);
        assert_eq!(tele.spilled(), 0);
        assert!(!arena.created.load(Ordering::Relaxed));
        assert!(!arena_dir.exists());

        // Overflowing 8192 B RAM budget automatically spills c3 & c4 to local disk
        let mut c3 =
            RawChunk::new_staged(b"row_spilled_1\nrow_spilled_2\n".to_vec(), 2, &tele, Some(&arena), 8192, 65536)
                .unwrap();
        let c4 = RawChunk::new_staged(vec![b'Z'; 2048], 2, &tele, Some(&arena), 8192, 65536).unwrap();
        assert_eq!(tele.in_flight(), 8192);
        assert_eq!(tele.spilled(), 28 + 2048);
        assert!(arena.created.load(Ordering::Relaxed));
        assert!(arena_dir.exists());

        // Steady-state disk_spill_limit enforcement when in_flight <= mem_budget but in_flight + chunk > mem_budget:
        // e.g. in_flight = 7000 (<= 8192), incoming = 2048 (7000 + 2048 > 8192), spill_limit = 2076:
        assert!(
            !has_staging_admission_capacity(7000, 2076, 2048, 8192, true, 2076),
            "must block admission when incoming chunk overflows RAM AND disk spill limit is saturated"
        );
        assert!(
            has_staging_admission_capacity(7000, 28, 2048, 8192, true, 2076),
            "must admit when disk spill has room for incoming chunk"
        );
        assert!(
            has_staging_admission_capacity(6000, 2076, 2048, 8192, true, 2076),
            "must admit directly into RAM when RAM has room even if disk spill is saturated"
        );

        // Materializing c3 loads exact bytes back into RAM, deletes c3's file immediately, and shifts accounting
        let c3_path = match &c3.storage {
            ChunkStorage::Spilled(p) => p.clone(),
            _ => panic!("expected c3 to be spilled"),
        };
        assert!(c3_path.exists());
        let mat = c3.materialize().unwrap();
        assert_eq!(mat, b"row_spilled_1\nrow_spilled_2\n");
        assert!(!c3_path.exists(), "materialized spill file must be unlinked immediately");
        assert_eq!(tele.spilled(), 2048);
        assert_eq!(tele.in_flight(), 8192 + 28);
        c3.release_in_flight();
        assert_eq!(tele.in_flight(), 8192);

        // Dropping unmaterialized c4 & in-RAM c1/c2 returns both in_flight and spilled to 0, and dropping arena removes directory!
        drop(c1);
        drop(c2);
        drop(c3);
        drop(c4);
        assert_eq!(tele.in_flight(), 0);
        assert_eq!(tele.spilled(), 0);
        drop(arena);
        assert!(!arena_dir.exists(), "SpillArena Drop must remove run directory");
    }

    #[test]
    fn test_shard_drain_peer_abort_classification_zero_vs_partial_commit() {
        // 1) Peer-aborted shard with 0 committed rows -> stage="peer_abort" (marked pending, zero noise)
        let h_zero = ShardDrainHandle {
            mask_handles: Vec::new(),
            writer_handles: Vec::new(),
            shard_rows: Arc::new(AtomicU64::new(0)),
            shard_bytes: Arc::new(AtomicU64::new(0)),
            writer_failed: Arc::new(AtomicBool::new(false)),
            first_writer_err: Arc::new(Mutex::new(None)),
            read_err: Some(("SELECT 1".to_string(), "目标写入通道发生异常，已中止读取".to_string())),
            peer_aborted: Arc::new(AtomicBool::new(true)),
            fallback_write_sql: "INSERT INTO t VALUES (...)".to_string(),
            read_stage: "extract".to_string(),
        };
        let sf_zero = h_zero.join_and_finalize().unwrap_err();
        assert_eq!(sf_zero.stage, "peer_abort");
        assert_eq!(sf_zero.committed_rows, 0);

        // 2) Peer-aborted shard with >0 committed rows -> MUST fail (never falsely Ok / "done"!)
        let h_partial = ShardDrainHandle {
            mask_handles: Vec::new(),
            writer_handles: Vec::new(),
            shard_rows: Arc::new(AtomicU64::new(5000)),
            shard_bytes: Arc::new(AtomicU64::new(102400)),
            writer_failed: Arc::new(AtomicBool::new(false)),
            first_writer_err: Arc::new(Mutex::new(None)),
            read_err: None,
            peer_aborted: Arc::new(AtomicBool::new(true)),
            fallback_write_sql: "INSERT INTO t VALUES (...)".to_string(),
            read_stage: "extract".to_string(),
        };
        let sf_partial = h_partial.join_and_finalize().unwrap_err();
        assert_eq!(sf_partial.stage, "write");
        assert_eq!(sf_partial.committed_rows, 5000);

        // 3) Genuinely empty 0-row shard without peer_abort -> Ok((0, 0))
        let h_empty = ShardDrainHandle {
            mask_handles: Vec::new(),
            writer_handles: Vec::new(),
            shard_rows: Arc::new(AtomicU64::new(0)),
            shard_bytes: Arc::new(AtomicU64::new(0)),
            writer_failed: Arc::new(AtomicBool::new(false)),
            first_writer_err: Arc::new(Mutex::new(None)),
            read_err: None,
            peer_aborted: Arc::new(AtomicBool::new(false)),
            fallback_write_sql: "INSERT INTO t VALUES (...)".to_string(),
            read_stage: "extract".to_string(),
        };
        assert_eq!(h_empty.join_and_finalize().unwrap(), (0, 0));
    }
}
