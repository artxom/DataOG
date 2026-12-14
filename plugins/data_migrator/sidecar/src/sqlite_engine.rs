//! Bundled SQLite3 high-speed WAL reader & batched transactional writer (sqlite_engine.rs).

use crate::masking::{for_each_pg_csv_row, write_pg_csv_row};
use crate::protocol::{CancelCoordinator, EndpointConfig};
use rusqlite::{params_from_iter, types::ValueRef, Connection, OpenFlags};

pub fn quote_sqlite_ident(ident: &str) -> String {
    format!("\"{}\"", ident.trim().replace('"', "\"\""))
}

pub fn qualify_sqlite_table(schema_name: &str, table_name: &str) -> String {
    let s = schema_name.trim();
    if s.is_empty() || s.eq_ignore_ascii_case("main") {
        quote_sqlite_ident(table_name)
    } else {
        format!("{}.{}", quote_sqlite_ident(s), quote_sqlite_ident(table_name))
    }
}

pub fn open_sqlite_readonly(ep: &EndpointConfig) -> Result<Connection, String> {
    let path = if !ep.sqlite_path.trim().is_empty() {
        ep.sqlite_path.trim()
    } else {
        ep.dbname.trim()
    };
    if path.is_empty() {
        return Err("SQLite 源连接缺少 sqlite_path".to_string());
    }
    let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let conn = Connection::open_with_flags(path, flags)
        .map_err(|e| format!("打开只读 SQLite 失败 ({}): {}", path, e))?;
    let _ = conn.execute_batch("PRAGMA query_only = ON; PRAGMA busy_timeout = 30000; PRAGMA cache_size = -65536;");
    Ok(conn)
}

pub fn open_sqlite_writable(ep: &EndpointConfig) -> Result<Connection, String> {
    let path = if !ep.sqlite_path.trim().is_empty() {
        ep.sqlite_path.trim()
    } else {
        ep.dbname.trim()
    };
    if path.is_empty() {
        return Err("SQLite 目标连接缺少 sqlite_path".to_string());
    }
    let flags =
        OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_CREATE | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let conn = Connection::open_with_flags(path, flags)
        .map_err(|e| format!("打开可写 SQLite 失败 ({}): {}", path, e))?;
    let _ = conn.execute_batch(
        "PRAGMA journal_mode = WAL; PRAGMA synchronous = NORMAL; PRAGMA busy_timeout = 30000; PRAGMA cache_size = -65536;",
    );
    Ok(conn)
}

pub fn register_sqlite_cancel(conn: &Connection, cancel: &CancelCoordinator) -> u64 {
    let handle = conn.get_interrupt_handle();
    cancel.register_hook(Box::new(move || {
        handle.interrupt();
    }))
}

#[allow(clippy::too_many_arguments)]
pub fn prepare_sqlite_target_table(
    conn: &Connection,
    schema_name: &str,
    table_name: &str,
    create_ddl: &str,
    write_mode: &str,
    delete_where_sql: &str,
    auto_create: bool,
    is_resume: bool,
) -> Result<Vec<String>, String> {
    let mut proofs = Vec::new();
    let fq = qualify_sqlite_table(schema_name, table_name);
    let mode = write_mode.trim().to_lowercase();

    if !is_resume && mode == "recreate" {
        let drop_sql = format!("DROP TABLE IF EXISTS {}", fq);
        conn.execute(&drop_sql, [])
            .map_err(|e| format!("DROP TABLE 失败: {}", e))?;
        proofs.push(drop_sql);
        if !create_ddl.trim().is_empty() {
            conn.execute_batch(create_ddl)
                .map_err(|e| format!("建表失败: {}", e))?;
            proofs.push(create_ddl.to_string());
        }
    } else if auto_create && !create_ddl.trim().is_empty() {
        match conn.execute_batch(create_ddl) {
            Ok(_) => proofs.push(create_ddl.to_string()),
            Err(e) => {
                if !e.to_string().to_lowercase().contains("already exists") {
                    return Err(format!("自动建表失败: {}", e));
                }
            }
        }
    }

    // Iron law: NEVER TRUNCATE or DELETE on resume!
    if !is_resume {
        if mode == "truncate" {
            let del_sql = format!("DELETE FROM {}", fq);
            conn.execute(&del_sql, [])
                .map_err(|e| format!("清表失败: {}", e))?;
            proofs.push(del_sql);
        } else if mode == "delete_insert" {
            let del_sql = if delete_where_sql.trim().is_empty() {
                format!("DELETE FROM {}", fq)
            } else {
                format!("DELETE FROM {} WHERE {}", fq, delete_where_sql.trim())
            };
            conn.execute(&del_sql, [])
                .map_err(|e| format!("条件删除失败: {}", e))?;
            proofs.push(del_sql);
        }
    }
    Ok(proofs)
}

pub fn merge_sqlite_staging_to_target(
    conn: &Connection,
    schema_name: &str,
    staging_table: &str,
    target_table: &str,
    target_cols: &[String],
    key_cols: &[String],
) -> Result<String, String> {
    let fq_stg = qualify_sqlite_table(schema_name, staging_table);
    let fq_tgt = qualify_sqlite_table(schema_name, target_table);
    let keys: Vec<&String> = key_cols.iter().filter(|k| target_cols.contains(k)).collect();
    if keys.is_empty() {
        return Err("主键合并模式 (STAGE_UPSERT) 必须至少指定 1 个主键列".to_string());
    }
    let non_keys: Vec<&String> = target_cols.iter().filter(|c| !keys.contains(c)).collect();
    let cols_csv = target_cols
        .iter()
        .map(|c| quote_sqlite_ident(c))
        .collect::<Vec<_>>()
        .join(", ");
    let keys_csv = keys
        .iter()
        .map(|k| quote_sqlite_ident(k))
        .collect::<Vec<_>>()
        .join(", ");

    let sql = if !non_keys.is_empty() {
        let updates = non_keys
            .iter()
            .map(|c| format!("{} = excluded.{}", quote_sqlite_ident(c), quote_sqlite_ident(c)))
            .collect::<Vec<_>>()
            .join(", ");
        format!(
            "INSERT INTO {} ({}) SELECT {} FROM {} WHERE true ON CONFLICT ({}) DO UPDATE SET {}",
            fq_tgt, cols_csv, cols_csv, fq_stg, keys_csv, updates
        )
    } else {
        format!(
            "INSERT OR IGNORE INTO {} ({}) SELECT {} FROM {}",
            fq_tgt, cols_csv, cols_csv, fq_stg
        )
    };
    conn.execute(&sql, [])
        .map_err(|e| format!("SQLite 临时表合并失败: {}", e))?;
    Ok(sql)
}

pub fn drop_sqlite_table_if_exists(conn: &Connection, schema_name: &str, table_name: &str) {
    let fq = qualify_sqlite_table(schema_name, table_name);
    let _ = conn.execute(&format!("DROP TABLE IF EXISTS {}", fq), []);
}

/// Stream SQLite SELECT query into PG-compatible CSV byte chunks (`NULL '\N'`).
pub fn stream_sqlite_to_csv<F>(
    conn: &Connection,
    select_sql: &str,
    target_chunk_bytes: usize,
    cancel: &CancelCoordinator,
    mut on_chunk: F,
) -> Result<(), String>
where
    F: FnMut(Vec<u8>, u64) -> Result<(), String>,
{
    let mut stmt = conn
        .prepare(select_sql)
        .map_err(|e| format!("SQLite 查询准备失败: {}", e))?;
    let col_count = stmt.column_count();
    let mut rows_iter = stmt
        .query([])
        .map_err(|e| format!("SQLite 查询执行失败: {}", e))?;

    let cap = target_chunk_bytes.max(64 * 1024);
    let mut chunk_buf = Vec::with_capacity(cap + 4096);
    let mut chunk_rows = 0u64;
    let mut row_cells: Vec<Option<String>> = Vec::with_capacity(col_count);

    while let Some(row) = rows_iter
        .next()
        .map_err(|e| format!("SQLite 读取行失败: {}", e))?
    {
        if cancel.is_aborted() {
            return Err("任务已强行中止".to_string());
        }
        row_cells.clear();
        for i in 0..col_count {
            let val = match row.get_ref_unwrap(i) {
                ValueRef::Null => None,
                ValueRef::Integer(v) => Some(v.to_string()),
                ValueRef::Real(v) => {
                    // Preserve clean numeric formatting
                    Some(v.to_string())
                }
                ValueRef::Text(b) => Some(String::from_utf8_lossy(b).to_string()),
                ValueRef::Blob(b) => Some(String::from_utf8_lossy(b).to_string()),
            };
            row_cells.push(val);
        }
        write_pg_csv_row(&mut chunk_buf, &row_cells);
        chunk_rows += 1;

        if chunk_buf.len() >= cap {
            let out = std::mem::replace(&mut chunk_buf, Vec::with_capacity(cap + 4096));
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

/// Write a PG-CSV byte chunk (`NULL '\N'`) into a SQLite target table inside one atomic transaction.
pub fn write_csv_chunk_to_sqlite(
    conn: &mut Connection,
    schema_name: &str,
    table_name: &str,
    target_cols: &[String],
    csv_chunk: &[u8],
) -> Result<u64, String> {
    if csv_chunk.is_empty() {
        return Ok(0);
    }
    let fq = qualify_sqlite_table(schema_name, table_name);
    let cols_sql = target_cols
        .iter()
        .map(|c| quote_sqlite_ident(c))
        .collect::<Vec<_>>()
        .join(", ");
    let placeholders = vec!["?"; target_cols.len()].join(", ");
    let sql = format!("INSERT INTO {} ({}) VALUES ({})", fq, cols_sql, placeholders);

    let tx = conn
        .transaction()
        .map_err(|e| format!("开启 SQLite 事务失败: {}", e))?;
    let mut written = 0u64;
    {
        let mut stmt = tx
            .prepare_cached(&sql)
            .map_err(|e| format!("准备 SQLite INSERT 失败: {}", e))?;
        let mut params: Vec<Option<String>> = Vec::with_capacity(target_cols.len());
        for_each_pg_csv_row(csv_chunk, |row| {
            params.clear();
            for i in 0..target_cols.len() {
                params.push(row.get(i).cloned().flatten());
            }
            stmt.execute(params_from_iter(params.iter()))
                .map_err(|e| format!("SQLite 写入失败: {}", e))?;
            written += 1;
            Ok(())
        })?;
    }
    tx.commit()
        .map_err(|e| format!("提交 SQLite 事务失败: {}", e))?;
    Ok(written)
}
