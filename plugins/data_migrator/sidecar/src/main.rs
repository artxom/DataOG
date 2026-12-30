//! Data.O.G `data_migrator` Rust Sidecar & Standalone Zero-Password CLI Worker (`data-migrator-worker`).
//!
//! Subcommands:
//!   --version            Print version banner
//!   --capabilities       Print JSON capabilities, CPU cores, and supported dialects
//!   selftest             Run fast in-memory CSV/masking/Zstd/IPC self-benchmark (<100ms)
//!   serve-ipc            Plugin-hosted IPC mode: reads one JobEnvelope JSON line on stdin,
//!                        streams 200ms JSONL telemetry on stdout, listens for pause/abort on stdin
//!   run --plan <file>    Standalone headless CLI mode reading zero-password plan manifest JSON
//!                        and injecting credentials via DATAOG_SRC_* / DATAOG_TGT_* env vars

mod archive;
mod csv_export;
mod csv_import;
mod diag;
mod inceptor_wire;
mod masking;
mod mysql_wire;
mod pg_wire;
mod pipeline;
mod protocol;
mod sm3;
mod sqlite_engine;
mod telemetry;

use crate::inceptor_wire::InceptorConn;
use crate::masking::{mask_id_or_bank_card, mask_name, mask_phone, CsvChunkSplitter};
use crate::mysql_wire::open_mysql_conn;
use crate::pg_wire::PgConn;
use crate::pipeline::execute_job_envelope;
use crate::protocol::{
    CancelCoordinator, ColumnMappingSpec, CsvColumnSpec, CsvExportSpec, CsvSourceSpec, Emitter,
    EndpointConfig, JobEnvelope, PerfConfig, ShardSpec, PROTOCOL_VERSION, SIDECAR_VERSION,
};
use crate::sqlite_engine::open_sqlite_readonly;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::env;
use std::fs;
use std::io::{self, BufRead, BufReader, Write};
use std::process;
use std::time::Instant;

fn main() {
    let args: Vec<String> = env::args().collect();
    if args.len() < 2 {
        print_usage();
        process::exit(2);
    }

    match args[1].as_str() {
        "--version" | "-V" | "version" => {
            println!(
                "data-migrator-worker {} (protocol={}, arch={}-{})",
                SIDECAR_VERSION,
                PROTOCOL_VERSION,
                env::consts::OS,
                env::consts::ARCH
            );
        }
        "--capabilities" | "capabilities" => {
            let cpus = std::thread::available_parallelism()
                .map(|n| n.get())
                .unwrap_or(4);
            let payload = json!({
                "version": SIDECAR_VERSION,
                "protocol_version": PROTOCOL_VERSION,
                "os": env::consts::OS,
                "arch": env::consts::ARCH,
                "cpu_cores": cpus,
                "supported_dialects": [
                    "DWS", "PGSQL", "KINGBASE", "INCEPTOR",
                    "MYSQL", "OCEANBASE", "TIDB", "GBASE",
                    "DORIS", "STARROCKS", "SQLITE"
                ],
                "compressions": ["zstd", "gzip", "none"],
                "features": [
                    "pg_dws_zero_parse_copy_pipe",
                    "pg_dws_persistent_multi_mb_copy_commit",
                    "pg_dws_dual_stack_tls_native_rustls",
                    "pg_dws_scram_plus_md5_opengauss_sha256_sm3_auth",
                    "pg_dws_out_of_band_cancel_request",
                    "pg_dws_multi_cn_round_robin_and_partition_groups",
                    "inceptor_thrift_paginated_streaming",
                    "inceptor_zero_ast_columnar_fetch",
                    "inceptor_zero_ast_legacy_rows_fetch",
                    "inceptor_vector_explode_bulk",
                    "inceptor_hyper_vector_sparse_8mb",
                    "inceptor_v12_staggered_partition_guard",
                    "inceptor_v16_parallel_pool",
                    "inceptor_warm_session_pool",
                    "inceptor_tablesample_bucket_parallel",
                    "hybrid_ram_disk_spill",
                    "zero_duplicate_transient_shard_retry",
                    "multicore_streaming_masking",
                    "doris_http_stream_load",
                    "dogarc_multithread_zstd_atomic",
                    "sqlite_wal_bundled",
                    "connection_handshake_probe",
                    "diagnostic_trace_v1",
                    "csv_zero_parse_dws_copy",
                    "csv_multicore_transcode_import",
                    "csv_zero_parse_dws_copy_out",
                    "csv_multicore_transcode_export"
                ]
            });
            println!("{}", payload);
        }
        "selftest" => {
            run_selftest();
        }
        "probe-conn" => {
            run_probe_conn();
        }
        "serve-ipc" => {
            if let Err(e) = run_serve_ipc() {
                eprintln!("{}", e);
                process::exit(1);
            }
        }
        "run" => {
            if let Err(e) = run_headless_cli(&args[2..]) {
                eprintln!("[ERROR] {}", e);
                process::exit(1);
            }
        }
        _ => {
            print_usage();
            process::exit(2);
        }
    }
}

fn print_usage() {
    eprintln!(
        "data-migrator-worker {}\n\
         Usage:\n  \
           data-migrator-worker --version\n  \
           data-migrator-worker --capabilities\n  \
           data-migrator-worker selftest\n  \
           data-migrator-worker probe-conn\n  \
           data-migrator-worker serve-ipc\n  \
           data-migrator-worker run --plan <plan.json> [--var k=v ...]",
        SIDECAR_VERSION
    );
}

fn run_selftest() {
    let t0 = Instant::now();
    // 1. Masking parity sanity
    assert_eq!(mask_phone("13812348899"), "138****8899");
    assert_eq!(mask_id_or_bank_card("110101199001011234"), "110101********1234");
    assert_eq!(mask_name("张三"), "张*");

    // 2. High-speed quote-aware CSV splitter throughput benchmark (~4 MB synthetic payload)
    let sample_row = b"100001,\"ACME Bank, Inc.\",\"line1\nline2\",12800.50,CNY,2026-12-12 10:00:00\n";
    let repeat_n = 60_000usize;
    let mut payload = Vec::with_capacity(sample_row.len() * repeat_n);
    for _ in 0..repeat_n {
        payload.extend_from_slice(sample_row);
    }
    let split_t0 = Instant::now();
    let mut splitter = CsvChunkSplitter::new(512 * 1024);
    let mut rows_counted = 0u64;
    let mut chunks_out = 0u64;
    let _ = splitter.push(&payload, |_c, r| {
        rows_counted += r;
        chunks_out += 1;
        Ok(())
    });
    let _ = splitter.finish(|_c, r| {
        rows_counted += r;
        chunks_out += 1;
        Ok(())
    });
    let split_sec = split_t0.elapsed().as_secs_f64().max(0.0001);
    let scan_mb_s = (payload.len() as f64 / (1024.0 * 1024.0)) / split_sec;

    // 3. Zstd compression sanity
    let compressed = zstd::bulk::compress(&payload[..65536], 3).unwrap_or_default();
    let ratio = if !compressed.is_empty() {
        (65536.0 / compressed.len() as f64 * 10.0).round() / 10.0
    } else {
        0.0
    };

    let elapsed_ms = t0.elapsed().as_millis() as u64;
    let res = json!({
        "ok": rows_counted == repeat_n as u64 && !compressed.is_empty(),
        "version": SIDECAR_VERSION,
        "rows_verified": rows_counted,
        "chunks_split": chunks_out,
        "csv_scan_mb_per_sec": (scan_mb_s * 10.0).round() / 10.0,
        "zstd_ratio": ratio,
        "rss_mb": (telemetry::current_process_rss_mb() * 10.0).round() / 10.0,
        "elapsed_ms": elapsed_ms,
    });
    println!("{}", res);
}

fn run_probe_conn() {
    let t0 = Instant::now();
    let stdin = io::stdin();
    let mut reader = BufReader::new(stdin);
    let mut line = String::new();
    let read_res = reader.read_line(&mut line);
    let ep: EndpointConfig = match read_res {
        Ok(n) if n > 0 && !line.trim().is_empty() => match serde_json::from_str(line.trim()) {
            Ok(v) => v,
            Err(e) => {
                println!(
                    "{}",
                    json!({
                        "ok": false,
                        "error": format!("解析 EndpointConfig JSON 失败: {}", e),
                        "elapsed_ms": t0.elapsed().as_millis() as u64,
                    })
                );
                return;
            }
        },
        _ => {
            println!(
                "{}",
                json!({
                    "ok": false,
                    "error": "stdin 未收到有效的 EndpointConfig JSON",
                    "elapsed_ms": t0.elapsed().as_millis() as u64,
                })
            );
            return;
        }
    };

    let dt = ep.db_type.trim().to_uppercase();
    let outcome = if dt.contains("DWS") || dt.contains("GAUSS") || dt == "PGSQL" || dt.contains("POSTGRES") || dt.contains("OPENGAUSS") || dt.contains("KINGBASE") {
        match PgConn::connect(&ep, 12, true) {
            Ok(mut conn) => {
                let ver = conn
                    .exec_simple("SELECT VERSION()")
                    .ok()
                    .and_then(|rows| rows.into_iter().next())
                    .and_then(|row| row.into_iter().next())
                    .flatten()
                    .map(|s| s.lines().next().unwrap_or("").chars().take(120).collect::<String>())
                    .unwrap_or_default();
                json!({
                    "ok": true,
                    "dialect": conn.dialect,
                    "transport": conn.transport_used,
                    "auth_mechanism": conn.auth_used,
                    "protocol_version": conn.protocol_used,
                    "server_version": ver,
                    "elapsed_ms": t0.elapsed().as_millis() as u64,
                })
            }
            Err(e) => json!({
                "ok": false,
                "dialect": dt,
                "error": e,
                "elapsed_ms": t0.elapsed().as_millis() as u64,
            }),
        }
    } else if dt == "INCEPTOR" || dt.contains("ARGODB") || dt == "HIVE" {
        match InceptorConn::connect(&ep, 12) {
            Ok(mut conn) => {
                let ver = conn.query_sample_version();
                json!({
                    "ok": true,
                    "dialect": "INCEPTOR",
                    "transport": conn.transport_used,
                    "auth_mechanism": conn.auth_used,
                    "protocol_version": conn.protocol_used,
                    "server_version": ver,
                    "elapsed_ms": t0.elapsed().as_millis() as u64,
                })
            }
            Err(e) => json!({
                "ok": false,
                "dialect": "INCEPTOR",
                "error": e,
                "elapsed_ms": t0.elapsed().as_millis() as u64,
            }),
        }
    } else if matches!(dt.as_str(), "MYSQL" | "MARIADB" | "OCEANBASE" | "TIDB" | "GBASE" | "DORIS" | "STARROCKS") {
        match open_mysql_conn(&ep, true) {
            Ok(mut conn) => {
                let ver: String = mysql::prelude::Queryable::query_first::<String, _>(&mut conn, "SELECT VERSION()")
                    .ok()
                    .flatten()
                    .unwrap_or_default();
                json!({
                    "ok": true,
                    "dialect": dt,
                    "transport": "mysql-wire",
                    "auth_mechanism": "mysql-native",
                    "protocol_version": "mysql",
                    "server_version": ver,
                    "elapsed_ms": t0.elapsed().as_millis() as u64,
                })
            }
            Err(e) => json!({
                "ok": false,
                "dialect": dt,
                "error": e,
                "elapsed_ms": t0.elapsed().as_millis() as u64,
            }),
        }
    } else if dt == "SQLITE" {
        match open_sqlite_readonly(&ep) {
            Ok(conn) => {
                let ver: String = conn
                    .query_row("SELECT sqlite_version()", [], |r| r.get(0))
                    .unwrap_or_default();
                json!({
                    "ok": true,
                    "dialect": "SQLITE",
                    "transport": "local-file",
                    "auth_mechanism": "none",
                    "protocol_version": "sqlite3",
                    "server_version": format!("SQLite {}", ver),
                    "elapsed_ms": t0.elapsed().as_millis() as u64,
                })
            }
            Err(e) => json!({
                "ok": false,
                "dialect": "SQLITE",
                "error": e,
                "elapsed_ms": t0.elapsed().as_millis() as u64,
            }),
        }
    } else {
        json!({
            "ok": false,
            "dialect": dt,
            "error": format!("Rust Sidecar 暂不支持方言: {}", dt),
            "elapsed_ms": t0.elapsed().as_millis() as u64,
        })
    };
    println!("{}", outcome);
}

fn run_serve_ipc() -> Result<(), String> {
    let stdin = io::stdin();
    let mut reader = BufReader::new(stdin);
    let mut first_line = String::new();
    let n = reader
        .read_line(&mut first_line)
        .map_err(|e| format!("读取 stdin JobEnvelope 失败: {}", e))?;
    if n == 0 || first_line.trim().is_empty() {
        return Err("stdin 未收到有效的 JobEnvelope JSON".to_string());
    }
    let envelope: JobEnvelope = serde_json::from_str(first_line.trim())
        .map_err(|e| format!("解析 JobEnvelope JSON 失败: {}", e))?;

    let emitter = Emitter::new(false);
    let cancel = CancelCoordinator::new();
    cancel.spawn_stdin_watcher(reader);

    let done_evt = execute_job_envelope(&envelope, &emitter, &cancel);
    emitter.emit(&done_evt);
    emitter.flush();

    let ok = done_evt.get("ok").and_then(|v| v.as_bool()).unwrap_or(false);
    if !ok && !cancel.is_aborted() {
        eprintln!("迁移作业存在失败分片");
        let _ = io::stderr().flush();
        process::exit(1);
    }
    let _ = io::stderr().flush();
    // Explicit immediate exit prevents detached stdin watcher thread from delaying Windows process teardown.
    process::exit(0);
}

fn render_vars(raw: &str, vars: &HashMap<String, String>) -> String {
    let mut out = raw.to_string();
    for (k, v) in vars {
        let tok = format!("${{{}}}", k);
        out = out.replace(&tok, &v.replace('\'', "''"));
    }
    out
}

fn run_headless_cli(args: &[String]) -> Result<(), String> {
    let mut plan_file = String::new();
    let mut cli_vars: HashMap<String, String> = HashMap::new();
    let mut cli_diag = false;
    let mut cli_slow_ms: Option<u64> = None;
    let mut i = 0usize;
    while i < args.len() {
        match args[i].as_str() {
            "--plan" | "-p" if i + 1 < args.len() => {
                plan_file = args[i + 1].clone();
                i += 2;
            }
            "--var" if i + 1 < args.len() => {
                if let Some((k, v)) = args[i + 1].split_once('=') {
                    cli_vars.insert(k.trim().to_string(), v.trim().to_string());
                }
                i += 2;
            }
            "--diagnostic" | "--diag" => {
                cli_diag = true;
                i += 1;
            }
            "--slow-ms" if i + 1 < args.len() => {
                if let Ok(v) = args[i + 1].parse::<u64>() {
                    cli_slow_ms = Some(v.clamp(50, 60_000));
                }
                i += 2;
            }
            _ => {
                i += 1;
            }
        }
    }
    if plan_file.is_empty() {
        return Err("必须通过 --plan <file.plan.json> 指定迁移清单".to_string());
    }
    let content = fs::read_to_string(&plan_file)
        .map_err(|e| format!("读取方案清单失败 ({}): {}", plan_file, e))?;
    let manifest: Value =
        serde_json::from_str(&content).map_err(|e| format!("解析方案清单 JSON 失败: {}", e))?;

    let mut vars: HashMap<String, String> = HashMap::new();
    if let Some(obj) = manifest.get("variables").and_then(|v| v.as_object()) {
        for (k, v) in obj {
            vars.insert(k.clone(), v.as_str().unwrap_or("").to_string());
        }
    }
    vars.extend(cli_vars);

    let parse_ep = |key: &str| -> Option<EndpointConfig> {
        let obj = manifest.get(key)?.as_object()?;
        if obj.is_empty() {
            return None;
        }
        let default_u = if key == "target" { "DATAOG_TGT_USER" } else { "DATAOG_SRC_USER" };
        let default_p = if key == "target" { "DATAOG_TGT_PASSWORD" } else { "DATAOG_SRC_PASSWORD" };
        let user_env = obj
            .get("user_env")
            .and_then(|v| v.as_str())
            .unwrap_or(default_u);
        let pass_env = obj
            .get("password_env")
            .and_then(|v| v.as_str())
            .unwrap_or(default_p);
        Some(EndpointConfig {
            db_type: obj
                .get("db_type")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            host: obj
                .get("host")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            port: obj.get("port").and_then(|v| v.as_u64()).unwrap_or(0) as u16,
            dbname: obj
                .get("dbname")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            default_schema: obj
                .get("default_schema")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            user: env::var(user_env).unwrap_or_default(),
            password: env::var(pass_env).unwrap_or_default(),
            sslmode: obj
                .get("sslmode")
                .and_then(|v| v.as_str())
                .unwrap_or("prefer")
                .to_string(),
            auth_mode: obj
                .get("auth_mode")
                .and_then(|v| v.as_str())
                .unwrap_or("LDAP")
                .to_string(),
            sqlite_path: obj
                .get("sqlite_path")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            extra_props: HashMap::new(),
        })
    };

    let src_ep = parse_ep("source");
    let tgt_ep = parse_ep("target");
    let job_mode = manifest
        .get("job_mode")
        .and_then(|v| v.as_str())
        .unwrap_or("db2db")
        .to_string();
    let default_write_mode = manifest
        .get("write_mode")
        .and_then(|v| v.as_str())
        .unwrap_or("append")
        .to_string();
    let archive_path = manifest
        .get("archive_path")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let archive_comp = manifest
        .get("archive_compression")
        .and_then(|v| v.as_str())
        .unwrap_or("zstd")
        .to_string();
    let mut perf_cfg = match manifest
        .get("perf_preset")
        .and_then(|v| v.as_str())
        .unwrap_or("balanced")
        .trim()
        .to_lowercase()
        .as_str()
    {
        "gentle" => PerfConfig {
            reader_concurrency: 2,
            writer_concurrency: 4,
            batch_size: 10_000,
            memory_budget_mb: 256,
            chunk_bytes_mb: 4,
            commit_bytes_mb: 32,
            disk_spill_enabled: false,
            disk_spill_limit_gb: 32,
            lag_limit_ms: 2000,
            shard_sleep_ms: 50,
        },
        "turbo" => PerfConfig {
            reader_concurrency: 8,
            writer_concurrency: 16,
            batch_size: 50_000,
            memory_budget_mb: 4096,
            chunk_bytes_mb: 16,
            commit_bytes_mb: 128,
            disk_spill_enabled: true,
            disk_spill_limit_gb: 64,
            lag_limit_ms: 0,
            shard_sleep_ms: 0,
        },
        _ => PerfConfig::default(),
    };
    if let Some(adv) = manifest.get("advanced").and_then(|v| v.as_object()) {
        if let Some(v) = adv.get("reader_concurrency").and_then(|x| x.as_u64()) {
            perf_cfg.reader_concurrency = (v as usize).clamp(1, 32);
        }
        if let Some(v) = adv.get("writer_concurrency").and_then(|x| x.as_u64()) {
            perf_cfg.writer_concurrency = (v as usize).clamp(1, 32);
        }
        if let Some(v) = adv.get("batch_size").and_then(|x| x.as_u64()) {
            perf_cfg.batch_size = (v as usize).clamp(500, 100_000);
        }
        if let Some(v) = adv.get("memory_budget_mb").and_then(|x| x.as_u64()) {
            perf_cfg.memory_budget_mb = (v as usize).clamp(64, 16384);
        }
        if let Some(v) = adv.get("chunk_bytes_mb").and_then(|x| x.as_u64()) {
            perf_cfg.chunk_bytes_mb = (v as usize).clamp(1, 64);
        }
        if let Some(v) = adv.get("commit_bytes_mb").and_then(|x| x.as_u64()) {
            perf_cfg.commit_bytes_mb = (v as usize).clamp(8, 256);
        }
        if let Some(v) = adv.get("disk_spill_enabled").and_then(|x| x.as_bool()) {
            perf_cfg.disk_spill_enabled = v;
        }
        if let Some(v) = adv.get("disk_spill_limit_gb").and_then(|x| x.as_u64()) {
            perf_cfg.disk_spill_limit_gb = (v as usize).clamp(1, 512);
        }
        if let Some(v) = adv.get("lag_limit_ms").and_then(|x| x.as_u64()) {
            perf_cfg.lag_limit_ms = v;
        }
        if let Some(v) = adv.get("shard_sleep_ms").and_then(|x| x.as_u64()) {
            perf_cfg.shard_sleep_ms = v;
        }
    }

    let diag_mode = cli_diag
        || manifest
            .get("advanced")
            .and_then(|v| v.get("diagnostic_mode"))
            .and_then(|x| x.as_bool())
            .unwrap_or(false);
    let diag_slow_ms = cli_slow_ms.unwrap_or_else(|| {
        manifest
            .get("advanced")
            .and_then(|v| v.get("diagnostic_slow_threshold_ms"))
            .and_then(|x| x.as_u64())
            .unwrap_or(1000)
            .clamp(50, 60_000)
    });

    let adv_truncate_method = manifest
        .get("advanced")
        .and_then(|v| v.get("truncate_method"))
        .and_then(|x| x.as_str())
        .unwrap_or("truncate")
        .to_string();
    let adv_allow_empty_delete = manifest
        .get("advanced")
        .and_then(|v| v.get("allow_empty_delete"))
        .and_then(|x| x.as_bool())
        .unwrap_or(false);
    let adv_conflict_mode = manifest
        .get("advanced")
        .and_then(|v| v.get("upsert_conflict_mode"))
        .and_then(|x| x.as_str())
        .unwrap_or("update")
        .to_string();

    let tables = manifest
        .get("tables")
        .and_then(|v| v.as_array())
        .ok_or_else(|| "方案清单缺少 tables 数组".to_string())?;

    let emitter = Emitter::new(false);
    let cancel = CancelCoordinator::new();

    for (idx, tbl) in tables.iter().enumerate() {
        let src_schema = tbl
            .get("src_schema")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        let src_table = tbl
            .get("src_table")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        let tgt_schema = tbl
            .get("tgt_schema")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .unwrap_or(&src_schema)
            .to_string();
        let tgt_table = tbl
            .get("tgt_table")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .unwrap_or(&src_table)
            .to_string();
        let write_mode = tbl
            .get("write_mode")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .unwrap_or(&default_write_mode)
            .to_string();
        let where_sql = render_vars(
            tbl.get("where_sql").and_then(|v| v.as_str()).unwrap_or(""),
            &vars,
        );
        let del_where = render_vars(
            tbl.get("delete_where_sql")
                .and_then(|v| v.as_str())
                .unwrap_or(&where_sql),
            &vars,
        );

        let mappings: Vec<ColumnMappingSpec> = tbl
            .get("column_mappings")
            .and_then(|v| serde_json::from_value(v.clone()).ok())
            .unwrap_or_default();
        let src_dt = src_ep
            .as_ref()
            .map(|e| e.db_type.to_uppercase())
            .unwrap_or_default();
        let is_mysql_src = matches!(
            src_dt.as_str(),
            "MYSQL" | "OCEANBASE" | "TIDB" | "GBASE" | "DORIS" | "STARROCKS" | "INCEPTOR"
        );
        let mut select_exprs = Vec::new();
        let mut target_cols = Vec::new();
        for c in &mappings {
            if !c.keep || c.source_column.trim().is_empty() {
                continue;
            }
            let sc = c.source_column.trim();
            let tc = if c.target_column.trim().is_empty() {
                sc
            } else {
                c.target_column.trim()
            };
            if is_mysql_src {
                select_exprs.push(format!("`{}`", sc.replace('`', "``")));
            } else {
                select_exprs.push(format!("\"{}\"", sc.replace('"', "\"\"")));
            }
            target_cols.push(tc.to_string());
        }
        if let Some(dcols) = tbl.get("derived_columns").and_then(|v| v.as_array()) {
            for dc in dcols {
                if !dc.get("keep").and_then(|v| v.as_bool()).unwrap_or(true) {
                    continue;
                }
                let expr = render_vars(dc.get("expr").and_then(|v| v.as_str()).unwrap_or("").trim(), &vars);
                let tc = dc.get("target_column").and_then(|v| v.as_str()).unwrap_or("").trim();
                if !expr.is_empty() && !tc.is_empty() {
                    if is_mysql_src {
                        select_exprs.push(format!("({}) AS `{}`", expr, tc.replace('`', "``")));
                    } else {
                        select_exprs.push(format!("({}) AS \"{}\"", expr, tc.replace('"', "\"\"")));
                    }
                    target_cols.push(tc.to_string());
                }
            }
        }
        if select_exprs.is_empty() {
            if let Some(explicit_exprs) = tbl
                .get("select_exprs")
                .and_then(|v| serde_json::from_value::<Vec<String>>(v.clone()).ok())
            {
                select_exprs = explicit_exprs
                    .into_iter()
                    .map(|s| render_vars(&s, &vars))
                    .collect();
            }
            if target_cols.is_empty() {
                if let Some(explicit_tcols) = tbl
                    .get("target_cols")
                    .and_then(|v| serde_json::from_value::<Vec<String>>(v.clone()).ok())
                {
                    target_cols = explicit_tcols;
                }
            }
        }
        let csv_export: Option<CsvExportSpec> = if job_mode == "csv_export" {
            let mut spec: CsvExportSpec = tbl
                .get("csv_export")
                .or_else(|| manifest.get("csv_export"))
                .and_then(|v| serde_json::from_value(v.clone()).ok())
                .unwrap_or_default();
            if !spec.source_sql.trim().is_empty() {
                spec.source_sql = render_vars(&spec.source_sql, &vars);
            }
            if !spec.output_path.trim().is_empty() {
                spec.output_path = render_vars(&spec.output_path, &vars);
            }
            if spec.headers.is_empty() && !target_cols.is_empty() {
                spec.headers = target_cols.clone();
            }
            Some(spec)
        } else {
            None
        };
        let has_custom_export_sql = csv_export
            .as_ref()
            .map(|s| !s.source_sql.trim().is_empty())
            .unwrap_or(false);
        if select_exprs.is_empty() && !has_custom_export_sql && job_mode != "csv_export" {
            return Err(format!(
                "表 {}.{} 清单缺少 column_mappings，请先在插件第 2 步完成体检后保存方案",
                src_schema, src_table
            ));
        }

        let custom_preds: Vec<String> = tbl
            .get("custom_predicates")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .filter_map(|x| x.as_str())
                    .map(|s| render_vars(s, &vars).trim().to_string())
                    .filter(|s| !s.is_empty())
                    .collect()
            })
            .unwrap_or_default();
        let explicit_shards: Vec<ShardSpec> = tbl
            .get("shards")
            .and_then(|v| serde_json::from_value(v.clone()).ok())
            .unwrap_or_default();
        let cli_shards: Vec<ShardSpec> = if !explicit_shards.is_empty() {
            explicit_shards
        } else if !custom_preds.is_empty() {
            custom_preds
                .into_iter()
                .enumerate()
                .map(|(sidx, pred)| {
                    let combined = if where_sql.trim().is_empty() {
                        pred
                    } else {
                        format!("({}) AND ({})", where_sql.trim(), pred)
                    };
                    ShardSpec {
                        shard_id: format!("cli_shard_{}_{}", idx, sidx),
                        shard_idx: sidx,
                        label: format!("CLI 自定义分片 #{}", sidx + 1),
                        predicate_sql: combined,
                        partition_name: String::new(),
                        partition_names: Vec::new(),
                        table_sample_sql: String::new(),
                        status: "pending".to_string(),
                        strategy: "custom".to_string(),
                        archive_shard: None,
                    }
                })
                .collect()
        } else {
            vec![ShardSpec {
                shard_id: format!("cli_shard_{}", idx),
                shard_idx: 0,
                label: "CLI 顺序流".to_string(),
                predicate_sql: where_sql,
                partition_name: String::new(),
                partition_names: Vec::new(),
                table_sample_sql: String::new(),
                status: "pending".to_string(),
                strategy: "single_stream_fanout".to_string(),
                archive_shard: None,
            }]
        };

        let csv_source: Option<CsvSourceSpec> = if job_mode == "csv_import" {
            let csv_opts = tbl.get("csv_options").and_then(|v| v.as_object());
            let fpath = tbl
                .get("csv_path")
                .and_then(|v| v.as_str())
                .filter(|s| !s.trim().is_empty())
                .or_else(|| {
                    csv_opts
                        .and_then(|o| o.get("file_path"))
                        .and_then(|v| v.as_str())
                })
                .unwrap_or("")
                .to_string();
            let mut projs: Vec<CsvColumnSpec> = Vec::new();
            for (mi, c) in mappings.iter().enumerate() {
                if !c.keep || c.source_column.trim().is_empty() {
                    continue;
                }
                let tc = if c.target_column.trim().is_empty() {
                    c.source_column.trim()
                } else {
                    c.target_column.trim()
                };
                projs.push(CsvColumnSpec {
                    csv_index: Some(mi),
                    target_column: tc.to_string(),
                    constant_value: None,
                    constant_is_null: false,
                });
            }
            if let Some(dcols) = tbl.get("derived_columns").and_then(|v| v.as_array()) {
                for dc in dcols {
                    if !dc.get("keep").and_then(|v| v.as_bool()).unwrap_or(true) {
                        continue;
                    }
                    let expr = render_vars(
                        dc.get("expr").and_then(|v| v.as_str()).unwrap_or("").trim(),
                        &vars,
                    );
                    let tc = dc
                        .get("target_column")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .trim();
                    if !tc.is_empty() {
                        let trimmed = expr.trim();
                        let is_null = trimmed.is_empty() || trimmed.eq_ignore_ascii_case("NULL");
                        let cval = if is_null {
                            None
                        } else if trimmed.len() >= 2 && trimmed.starts_with('\'') && trimmed.ends_with('\'') {
                            Some(trimmed[1..trimmed.len() - 1].replace("''", "'"))
                        } else {
                            Some(trimmed.to_string())
                        };
                        projs.push(CsvColumnSpec {
                            csv_index: None,
                            target_column: tc.to_string(),
                            constant_value: cval,
                            constant_is_null: is_null,
                        });
                    }
                }
            }
            Some(CsvSourceSpec {
                file_path: fpath,
                compression: csv_opts
                    .and_then(|o| o.get("compression"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("auto")
                    .to_string(),
                encoding: csv_opts
                    .and_then(|o| o.get("encoding"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("utf-8")
                    .to_string(),
                delimiter: csv_opts
                    .and_then(|o| o.get("delimiter"))
                    .and_then(|v| v.as_str())
                    .unwrap_or(",")
                    .to_string(),
                quote_char: csv_opts
                    .and_then(|o| o.get("quote_char"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("\"")
                    .to_string(),
                escape_char: csv_opts
                    .and_then(|o| o.get("escape_char"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string(),
                has_header: csv_opts
                    .and_then(|o| o.get("has_header"))
                    .and_then(|v| v.as_bool())
                    .unwrap_or(true),
                skip_rows: csv_opts
                    .and_then(|o| o.get("skip_rows"))
                    .and_then(|v| v.as_u64())
                    .unwrap_or(0) as usize,
                null_values: csv_opts
                    .and_then(|o| o.get("null_values"))
                    .and_then(|v| serde_json::from_value(v.clone()).ok())
                    .unwrap_or_default(),
                empty_as_null: csv_opts
                    .and_then(|o| o.get("empty_as_null"))
                    .and_then(|v| v.as_bool())
                    .unwrap_or(true),
                trim_whitespace: csv_opts
                    .and_then(|o| o.get("trim_whitespace"))
                    .and_then(|v| v.as_bool())
                    .unwrap_or(false),
                source_col_count: mappings.len(),
                projections: projs,
                file_size_bytes: 0,
                multiline_quoted: false,
                zero_parse_eligible: false,
            })
        } else {
            None
        };

        let env_job = JobEnvelope {
            protocol_version: 1,
            job_id: format!("CLI-T{}", idx + 1),
            job_mode: job_mode.clone(),
            table_key: format!("{}.{}", src_schema, src_table),
            table_slug: format!("{}_{}", src_schema, src_table),
            source: src_ep.clone(),
            target: tgt_ep.clone(),
            src_schema,
            src_table,
            tgt_schema,
            tgt_table,
            select_exprs,
            target_cols,
            target_partition_keys: tbl
                .get("target_partition_keys")
                .and_then(|v| serde_json::from_value(v.clone()).ok())
                .unwrap_or_default(),
            target_table_columns: tbl
                .get("target_table_columns")
                .and_then(|v| serde_json::from_value(v.clone()).ok())
                .unwrap_or_default(),
            column_mappings: mappings,
            csv_source,
            csv_export,
            mask_salt: env::var("DATAOG_MASK_SALT").unwrap_or_else(|_| "dataog-migrator".to_string()),
            write_mode,
            upsert_conflict_mode: tbl
                .get("upsert_conflict_mode")
                .and_then(|v| v.as_str())
                .filter(|s| !s.trim().is_empty())
                .unwrap_or(&adv_conflict_mode)
                .to_string(),
            has_physical_unique_key: tbl
                .get("has_physical_unique_key")
                .and_then(|v| v.as_bool())
                .or_else(|| tbl.get("physical_key_matched").and_then(|v| v.as_bool())),
            truncate_method: adv_truncate_method.clone(),
            allow_empty_delete: adv_allow_empty_delete,
            create_ddl: tbl
                .get("create_ddl")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            delete_where_sql: del_where,
            key_columns: tbl
                .get("key_columns")
                .and_then(|v| serde_json::from_value(v.clone()).ok())
                .unwrap_or_default(),
            auto_create_target: tbl
                .get("auto_create_target")
                .and_then(|v| v.as_bool())
                .unwrap_or(true),
            is_resume: false,
            shards: cli_shards,
            perf: perf_cfg.clone(),
            archive_path: archive_path.clone(),
            archive_compression: archive_comp.clone(),
            diagnostic_mode: diag_mode,
            diagnostic_slow_threshold_ms: diag_slow_ms,
            diagnostic_sample_interval_ms: 1000,
            diagnostic_capture_sql: true,
        };

        let done = execute_job_envelope(&env_job, &emitter, &cancel);
        emitter.emit(&done);
        if !done.get("ok").and_then(|v| v.as_bool()).unwrap_or(false) {
            return Err(format!("表 {} 执行失败: {}", env_job.table_key, done));
        }
    }
    Ok(())
}
