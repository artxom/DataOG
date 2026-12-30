//! MySQL / OceanBase / TiDB / Doris / StarRocks streaming reader, multi-row batched writer,
//! and native HTTP/1.1 Stream Load writer (with BE 301/302/307 redirect support).

use crate::masking::{for_each_pg_csv_row, write_pg_csv_row};
use crate::protocol::{CancelCoordinator, EndpointConfig};
use base64::engine::general_purpose::STANDARD as B64;
use base64::Engine;
use mysql::prelude::*;
use mysql::{Conn, OptsBuilder, Value};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

pub fn quote_mysql_ident(ident: &str) -> String {
    format!("`{}`", ident.trim().replace('`', "``"))
}

pub fn qualify_mysql_table(schema_name: &str, table_name: &str) -> String {
    let s = schema_name.trim();
    if s.is_empty() {
        quote_mysql_ident(table_name)
    } else {
        format!("{}.{}", quote_mysql_ident(s), quote_mysql_ident(table_name))
    }
}

pub fn open_mysql_conn(ep: &EndpointConfig, readonly: bool) -> Result<Conn, String> {
    let host = ep.host.trim();
    if host.is_empty() || ep.user.trim().is_empty() {
        return Err("MySQL 家族连接参数不完整 (host/user)".to_string());
    }
    let port = if ep.port > 0 { ep.port } else { 3306 };
    let db_name = if !ep.dbname.trim().is_empty() {
        Some(ep.dbname.trim())
    } else if !ep.default_schema.trim().is_empty() {
        Some(ep.default_schema.trim())
    } else {
        None
    };

    let mut builder = OptsBuilder::new()
        .ip_or_hostname(Some(host))
        .tcp_port(port)
        .user(Some(ep.user.trim()))
        .pass(Some(ep.password.as_str()))
        .tcp_nodelay(true)
        .tcp_connect_timeout(Some(Duration::from_secs(15)))
        .read_timeout(Some(Duration::from_secs(300)))
        .write_timeout(Some(Duration::from_secs(300)));
    if let Some(db) = db_name {
        builder = builder.db_name(Some(db));
    }
    let mut conn = Conn::new(builder).map_err(|e| format!("连接 MySQL ({}:{}) 失败: {}", host, port, e))?;
    let _ = conn.query_drop("SET NAMES utf8mb4");
    if readonly {
        let dt = ep.db_type.trim().to_uppercase();
        if dt != "DORIS" && dt != "STARROCKS" {
            let _ = conn.query_drop("SET SESSION TRANSACTION READ ONLY");
        }
    }
    Ok(conn)
}

pub fn register_mysql_cancel(conn: &Conn, ep: &EndpointConfig, cancel: &CancelCoordinator) -> u64 {
    let conn_id = conn.connection_id();
    let ep_clone = ep.clone();
    cancel.register_hook(Box::new(move || {
        if conn_id > 0 {
            if let Ok(mut kill_conn) = open_mysql_conn(&ep_clone, false) {
                let _ = kill_conn.query_drop(format!("KILL QUERY {}", conn_id));
            }
        }
    }))
}

#[allow(clippy::too_many_arguments)]
pub fn prepare_mysql_target_table(
    conn: &mut Conn,
    schema_name: &str,
    table_name: &str,
    create_ddl: &str,
    write_mode: &str,
    delete_where_sql: &str,
    auto_create: bool,
    is_resume: bool,
    truncate_method: &str,
    allow_empty_delete: bool,
) -> Result<Vec<String>, String> {
    let mut proofs = Vec::new();
    let fq = qualify_mysql_table(schema_name, table_name);
    let mode = write_mode.trim().to_lowercase();

    if !is_resume && mode == "recreate" {
        let drop_sql = format!("DROP TABLE IF EXISTS {}", fq);
        conn.query_drop(&drop_sql)
            .map_err(|e| format!("DROP TABLE 失败: {}", e))?;
        proofs.push(drop_sql);
        if !create_ddl.trim().is_empty() {
            conn.query_drop(create_ddl)
                .map_err(|e| format!("建表失败: {}", e))?;
            proofs.push(create_ddl.to_string());
        }
    } else if auto_create && !create_ddl.trim().is_empty() {
        match conn.query_drop(create_ddl) {
            Ok(_) => proofs.push(create_ddl.to_string()),
            Err(e) => {
                if !e.to_string().to_lowercase().contains("already exists") {
                    return Err(format!("自动建表失败: {}", e));
                }
            }
        }
    }

    if !is_resume {
        if mode == "truncate" {
            let sql = if truncate_method.trim().eq_ignore_ascii_case("delete") {
                format!("DELETE FROM {}", fq)
            } else {
                format!("TRUNCATE TABLE {}", fq)
            };
            conn.query_drop(&sql)
                .map_err(|e| format!("清表失败: {}", e))?;
            proofs.push(sql);
        } else if mode == "delete_insert" {
            let clean_where = delete_where_sql.trim();
            if clean_where.is_empty() && !allow_empty_delete {
                return Err("「按条件先删后写」必须设置目标删除条件；如需清空整表请改用「清表重灌」".to_string());
            }
            let sql = if clean_where.is_empty() {
                format!("DELETE FROM {}", fq)
            } else {
                format!("DELETE FROM {} WHERE {}", fq, clean_where)
            };
            conn.query_drop(&sql)
                .map_err(|e| format!("条件删除失败: {}", e))?;
            proofs.push(sql);
        }
    }
    Ok(proofs)
}

#[allow(clippy::too_many_arguments)]
pub fn merge_mysql_staging_to_target(
    conn: &mut Conn,
    schema_name: &str,
    staging_table: &str,
    target_table: &str,
    target_cols: &[String],
    key_cols: &[String],
    conflict_mode: &str,
    has_physical_unique_key: Option<bool>,
) -> Result<String, String> {
    let fq_stg = qualify_mysql_table(schema_name, staging_table);
    let fq_tgt = qualify_mysql_table(schema_name, target_table);
    let tgt_lookup: std::collections::HashMap<String, String> = target_cols
        .iter()
        .map(|c| (c.trim().to_lowercase(), c.clone()))
        .collect();
    let mut keys: Vec<String> = Vec::new();
    let mut key_lowers: std::collections::HashSet<String> = std::collections::HashSet::new();
    for k in key_cols {
        let kl = k.trim().to_lowercase();
        if let Some(real_c) = tgt_lookup.get(&kl) {
            if key_lowers.insert(kl) {
                keys.push(real_c.clone());
            }
        }
    }
    if keys.is_empty() {
        return Err("主键合并模式必须至少指定 1 个主键列".to_string());
    }
    let is_skip = conflict_mode.trim().eq_ignore_ascii_case("skip");
    let non_keys: Vec<String> = target_cols
        .iter()
        .filter(|c| !key_lowers.contains(&c.trim().to_lowercase()))
        .cloned()
        .collect();
    let cols_csv = target_cols
        .iter()
        .map(|c| quote_mysql_ident(c))
        .collect::<Vec<_>>()
        .join(", ");

    let stmts: Vec<String> = if has_physical_unique_key == Some(true) {
        if !is_skip && !non_keys.is_empty() {
            let updates = non_keys
                .iter()
                .map(|c| format!("{} = VALUES({})", quote_mysql_ident(c), quote_mysql_ident(c)))
                .collect::<Vec<_>>()
                .join(", ");
            vec![format!(
                "INSERT INTO {} ({}) SELECT {} FROM {} ON DUPLICATE KEY UPDATE {}",
                fq_tgt, cols_csv, cols_csv, fq_stg, updates
            )]
        } else {
            vec![format!(
                "INSERT IGNORE INTO {} ({}) SELECT {} FROM {}",
                fq_tgt, cols_csv, cols_csv, fq_stg
            )]
        }
    } else {
        let on_clause = keys
            .iter()
            .map(|k| format!("t.{} = s.{}", quote_mysql_ident(k), quote_mysql_ident(k)))
            .collect::<Vec<_>>()
            .join(" AND ");
        let s_cols_csv = target_cols
            .iter()
            .map(|c| format!("s.{}", quote_mysql_ident(c)))
            .collect::<Vec<_>>()
            .join(", ");
        let first_key = quote_mysql_ident(&keys[0]);
        let mut out = Vec::new();
        if !is_skip && !non_keys.is_empty() {
            let set_clause = non_keys
                .iter()
                .map(|c| format!("t.{} = s.{}", quote_mysql_ident(c), quote_mysql_ident(c)))
                .collect::<Vec<_>>()
                .join(", ");
            out.push(format!(
                "UPDATE {} t INNER JOIN {} s ON ({}) SET {}",
                fq_tgt, fq_stg, on_clause, set_clause
            ));
        }
        out.push(format!(
            "INSERT INTO {} ({}) SELECT {} FROM {} s LEFT JOIN {} t ON ({}) WHERE t.{} IS NULL",
            fq_tgt, cols_csv, s_cols_csv, fq_stg, fq_tgt, on_clause, first_key
        ));
        out
    };

    let tx_started = stmts.len() > 1 && conn.query_drop("START TRANSACTION").is_ok();
    for st in &stmts {
        if let Err(e) = conn.query_drop(st) {
            if tx_started {
                let _ = conn.query_drop("ROLLBACK");
            }
            return Err(format!("MySQL 临时表合并失败: {}", e));
        }
    }
    if tx_started {
        conn.query_drop("COMMIT").map_err(|e| {
            let _ = conn.query_drop("ROLLBACK");
            format!("提交 MySQL 合并事务失败: {}", e)
        })?;
    }
    Ok(stmts.join(";\n"))
}

pub fn drop_mysql_table_if_exists(conn: &mut Conn, schema_name: &str, table_name: &str) {
    let fq = qualify_mysql_table(schema_name, table_name);
    let _ = conn.query_drop(format!("DROP TABLE IF EXISTS {}", fq));
}

fn mysql_val_to_opt_string(v: &Value) -> Option<String> {
    match v {
        Value::NULL => None,
        Value::Bytes(b) => Some(String::from_utf8_lossy(b).to_string()),
        Value::Int(i) => Some(i.to_string()),
        Value::UInt(u) => Some(u.to_string()),
        Value::Float(f) => Some(f.to_string()),
        Value::Double(d) => Some(d.to_string()),
        Value::Date(y, m, d, h, mi, s, us) => {
            if *h == 0 && *mi == 0 && *s == 0 && *us == 0 {
                Some(format!("{:04}-{:02}-{:02}", y, m, d))
            } else if *us == 0 {
                Some(format!("{:04}-{:02}-{:02} {:02}:{:02}:{:02}", y, m, d, h, mi, s))
            } else {
                Some(format!(
                    "{:04}-{:02}-{:02} {:02}:{:02}:{:02}.{:06}",
                    y, m, d, h, mi, s, us
                ))
            }
        }
        Value::Time(neg, days, h, m, s, us) => {
            let total_h = (*days as u64) * 24 + (*h as u64);
            let sign = if *neg { "-" } else { "" };
            if *us == 0 {
                Some(format!("{}{:02}:{:02}:{:02}", sign, total_h, m, s))
            } else {
                Some(format!("{}{:02}:{:02}:{:02}.{:06}", sign, total_h, m, s, us))
            }
        }
    }
}

/// Stream MySQL SELECT query into PG-CSV byte chunks (`NULL '\N'`).
pub fn stream_mysql_to_csv<F>(
    conn: &mut Conn,
    select_sql: &str,
    target_chunk_bytes: usize,
    cancel: &CancelCoordinator,
    on_chunk: F,
) -> Result<(), String>
where
    F: FnMut(Vec<u8>, u64) -> Result<(), String>,
{
    stream_mysql_to_csv_with_headers(conn, select_sql, target_chunk_bytes, cancel, |_| {}, on_chunk)
}

/// Stream MySQL SELECT query into PG-CSV byte chunks (`NULL '\N'`), also exposing discovered column names.
pub fn stream_mysql_to_csv_with_headers<H, F>(
    conn: &mut Conn,
    select_sql: &str,
    target_chunk_bytes: usize,
    cancel: &CancelCoordinator,
    mut on_headers: H,
    mut on_chunk: F,
) -> Result<(), String>
where
    H: FnMut(Vec<String>),
    F: FnMut(Vec<u8>, u64) -> Result<(), String>,
{
    let result = conn
        .query_iter(select_sql)
        .map_err(|e| format!("MySQL 查询执行失败: {}", e))?;

    let cols: Vec<String> = result
        .columns()
        .as_ref()
        .iter()
        .map(|c| c.name_str().into_owned())
        .collect();
    if !cols.is_empty() {
        on_headers(cols);
    }

    let cap = target_chunk_bytes.max(64 * 1024);
    let mut chunk_buf = Vec::with_capacity(cap + 8192);
    let mut chunk_rows = 0u64;
    let mut cells: Vec<Option<String>> = Vec::new();

    for row_res in result {
        if cancel.is_aborted() {
            return Err("任务已强行中止".to_string());
        }
        let row = row_res.map_err(|e| format!("MySQL 读取行失败: {}", e))?;
        cells.clear();
        for idx in 0..row.len() {
            let val = row.as_ref(idx).and_then(mysql_val_to_opt_string);
            cells.push(val);
        }
        write_pg_csv_row(&mut chunk_buf, &cells);
        chunk_rows += 1;

        if chunk_buf.len() >= cap {
            let out = std::mem::replace(&mut chunk_buf, Vec::with_capacity(cap + 8192));
            let n = chunk_rows;
            chunk_rows = 0;
            on_chunk(out, n)?;
        }
    }
    if !chunk_buf.is_empty() {
        on_chunk(chunk_buf, chunk_rows)?;
    }
    Ok(())
}

fn escape_mysql_literal(s: &str, out: &mut String) {
    out.push('\'');
    for ch in s.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '\'' => out.push_str("\\'"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\0' => {}
            _ => out.push(ch),
        }
    }
    out.push('\'');
}

/// Write a PG-CSV chunk into MySQL using packet-aware multi-row INSERT batches.
pub fn write_csv_chunk_to_mysql(
    conn: &mut Conn,
    schema_name: &str,
    table_name: &str,
    target_cols: &[String],
    csv_chunk: &[u8],
) -> Result<u64, String> {
    if csv_chunk.is_empty() {
        return Ok(0);
    }
    let fq = qualify_mysql_table(schema_name, table_name);
    let cols_sql = target_cols
        .iter()
        .map(|c| quote_mysql_ident(c))
        .collect::<Vec<_>>()
        .join(", ");
    let prefix = format!("INSERT INTO {} ({}) VALUES ", fq, cols_sql);

    let max_sql_bytes: usize = 2 * 1024 * 1024;
    let mut sql_buf = String::with_capacity(max_sql_bytes + 4096);
    sql_buf.push_str(&prefix);
    let mut in_stmt_rows = 0u64;
    let mut total_written = 0u64;

    for_each_pg_csv_row(csv_chunk, |row| {
        if in_stmt_rows > 0 {
            sql_buf.push(',');
        }
        sql_buf.push('(');
        for i in 0..target_cols.len() {
            if i > 0 {
                sql_buf.push(',');
            }
            match row.get(i).and_then(|c| c.as_deref()) {
                None => sql_buf.push_str("NULL"),
                Some(f) => escape_mysql_literal(f, &mut sql_buf),
            }
        }
        sql_buf.push(')');
        in_stmt_rows += 1;

        if sql_buf.len() >= max_sql_bytes || in_stmt_rows >= 2000 {
            conn.query_drop(&sql_buf)
                .map_err(|e| format!("MySQL 批量写入失败: {}", e))?;
            total_written += in_stmt_rows;
            sql_buf.clear();
            sql_buf.push_str(&prefix);
            in_stmt_rows = 0;
        }
        Ok(())
    })?;

    if in_stmt_rows > 0 {
        conn.query_drop(&sql_buf)
            .map_err(|e| format!("MySQL 批量写入失败: {}", e))?;
        total_written += in_stmt_rows;
    }
    Ok(total_written)
}

/// Write a PG-CSV chunk to Apache Doris / StarRocks via native HTTP/1.1 Stream Load (with BE redirect).
pub fn stream_load_doris_csv(
    ep: &EndpointConfig,
    schema_name: &str,
    table_name: &str,
    target_cols: &[String],
    csv_chunk: &[u8],
) -> Result<u64, String> {
    if csv_chunk.is_empty() {
        return Ok(0);
    }
    // Re-encode PG-CSV into Doris `\x1f`-delimited lines with `\N` NULL sentinel.
    let mut body = Vec::with_capacity(csv_chunk.len());
    let mut row_count = 0u64;
    for_each_pg_csv_row(csv_chunk, |row| {
        for i in 0..target_cols.len() {
            if i > 0 {
                body.push(0x1F);
            }
            match row.get(i).and_then(|c| c.as_deref()) {
                None => body.extend_from_slice(br"\N"),
                Some(f) => body.extend_from_slice(f.replace('\n', " ").replace('\r', "").as_bytes()),
            }
        }
        body.push(b'\n');
        row_count += 1;
        Ok(())
    })?;
    if row_count == 0 {
        return Ok(0);
    }

    let db = if !schema_name.trim().is_empty() {
        schema_name.trim()
    } else {
        ep.dbname.trim()
    };
    let http_port = ep
        .extra_props
        .get("http_port")
        .or_else(|| ep.extra_props.get("fe_http_port"))
        .and_then(|v| v.as_u64())
        .unwrap_or(8030) as u16;
    let user = if ep.user.trim().is_empty() { "root" } else { ep.user.trim() };
    let auth_b64 = B64.encode(format!("{}:{}", user, ep.password));
    let ts_nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let label = format!("dog_rs_{:x}", ts_nanos & 0xFFFF_FFFF_FFFF);
    let cols_hdr = target_cols.join(",");
    let initial_path = format!("/api/{}/{}/_stream_load", db, table_name.trim());

    let (status, resp_headers, resp_body) = http_put_once(
        ep.host.trim(),
        http_port,
        &initial_path,
        &auth_b64,
        &label,
        &cols_hdr,
        &body,
    )?;

    let final_body = if status == 301 || status == 302 || status == 307 {
        let loc = resp_headers
            .iter()
            .find(|(k, _)| k.eq_ignore_ascii_case("location"))
            .map(|(_, v)| v.as_str())
            .ok_or_else(|| "Doris Stream Load 重定向缺少 Location 头".to_string())?;
        let stripped = loc
            .strip_prefix("http://")
            .ok_or_else(|| format!("不支持的重定向协议: {}", loc))?;
        let (hp, rest_path) = stripped
            .split_once('/')
            .ok_or_else(|| format!("无效重定向地址: {}", loc))?;
        let (be_host, be_port) = if let Some((h, p)) = hp.split_once(':') {
            (h, p.parse::<u16>().unwrap_or(8040))
        } else {
            (hp, 8040)
        };
        let (_, _, b) = http_put_once(
            be_host,
            be_port,
            &format!("/{}", rest_path),
            &auth_b64,
            &label,
            &cols_hdr,
            &body,
        )?;
        b
    } else {
        resp_body
    };

    let parsed: serde_json::Value =
        serde_json::from_str(&final_body).unwrap_or_else(|_| serde_json::json!({}));
    let st = parsed
        .get("Status")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_lowercase();
    if st != "success" && st != "publish timeout" {
        let msg = parsed
            .get("Message")
            .and_then(|v| v.as_str())
            .unwrap_or(&final_body);
        return Err(format!("Doris Stream Load 失败: {}", msg));
    }
    Ok(row_count)
}

type StreamLoadHttpResponse = (u16, Vec<(String, String)>, String);

fn http_put_once(
    host: &str,
    port: u16,
    path: &str,
    auth_b64: &str,
    label: &str,
    cols_hdr: &str,
    body: &[u8],
) -> Result<StreamLoadHttpResponse, String> {
    let addr = format!("{}:{}", host, port);
    let sock_addr = addr
        .to_socket_addrs()
        .map_err(|e| format!("解析 Stream Load 地址 {} 失败: {}", addr, e))?
        .next()
        .ok_or_else(|| format!("无法解析 {}", addr))?;
    let mut stream = TcpStream::connect_timeout(&sock_addr, Duration::from_secs(15))
        .map_err(|e| format!("连接 Stream Load ({}) 失败: {}", addr, e))?;
    let _ = stream.set_read_timeout(Some(Duration::from_secs(180)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(180)));

    let req_hdr = format!(
        "PUT {} HTTP/1.1\r\n\
         Host: {}:{}\r\n\
         Authorization: Basic {}\r\n\
         label: {}\r\n\
         column_separator: \x1f\r\n\
         columns: {}\r\n\
         format: csv\r\n\
         Content-Length: {}\r\n\
         Connection: close\r\n\r\n",
        path,
        host,
        port,
        auth_b64,
        label,
        cols_hdr,
        body.len()
    );
    stream
        .write_all(req_hdr.as_bytes())
        .and_then(|_| stream.write_all(body))
        .and_then(|_| stream.flush())
        .map_err(|e| format!("发送 Stream Load 请求失败: {}", e))?;

    let mut reader = BufReader::new(stream);
    let mut status_line = String::new();
    reader
        .read_line(&mut status_line)
        .map_err(|e| format!("读取 HTTP 状态行失败: {}", e))?;
    let status_code = status_line
        .split_whitespace()
        .nth(1)
        .and_then(|s| s.parse::<u16>().ok())
        .unwrap_or(500);

    let mut headers = Vec::new();
    loop {
        let mut line = String::new();
        let n = reader
            .read_line(&mut line)
            .map_err(|e| format!("读取 HTTP 响应头失败: {}", e))?;
        if n == 0 || line == "\r\n" || line == "\n" {
            break;
        }
        if let Some((k, v)) = line.split_once(':') {
            headers.push((k.trim().to_string(), v.trim().to_string()));
        }
    }
    let mut resp_body = String::new();
    let _ = reader.read_to_string(&mut resp_body);
    Ok((status_code, headers, resp_body))
}
