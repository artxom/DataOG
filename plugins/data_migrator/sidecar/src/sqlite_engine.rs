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
    _truncate_method: &str,
    allow_empty_delete: bool,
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
            let clean_where = delete_where_sql.trim();
            if clean_where.is_empty() && !allow_empty_delete {
                return Err("「按条件先删后写」必须设置目标删除条件；如需清空整表请改用「清表重灌」".to_string());
            }
            let del_sql = if clean_where.is_empty() {
                format!("DELETE FROM {}", fq)
            } else {
                format!("DELETE FROM {} WHERE {}", fq, clean_where)
            };
            conn.execute(&del_sql, [])
                .map_err(|e| format!("条件删除失败: {}", e))?;
            proofs.push(del_sql);
        }
    }
    Ok(proofs)
}

#[allow(clippy::too_many_arguments)]
pub fn merge_sqlite_staging_to_target(
    conn: &Connection,
    schema_name: &str,
    staging_table: &str,
    target_table: &str,
    target_cols: &[String],
    key_cols: &[String],
    conflict_mode: &str,
    has_physical_unique_key: Option<bool>,
) -> Result<String, String> {
    let fq_stg = qualify_sqlite_table(schema_name, staging_table);
    let fq_tgt = qualify_sqlite_table(schema_name, target_table);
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
        return Err("主键合并模式 (STAGE_UPSERT) 必须至少指定 1 个主键列".to_string());
    }
    let is_skip = conflict_mode.trim().eq_ignore_ascii_case("skip");
    let non_keys: Vec<String> = target_cols
        .iter()
        .filter(|c| !key_lowers.contains(&c.trim().to_lowercase()))
        .cloned()
        .collect();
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

    let exec_logical = || -> Result<String, String> {
        let tgt_ref = quote_sqlite_ident(target_table);
        let on_upd = keys
            .iter()
            .map(|k| format!("{}.{} = s.{}", tgt_ref, quote_sqlite_ident(k), quote_sqlite_ident(k)))
            .collect::<Vec<_>>()
            .join(" AND ");
        let on_ins = keys
            .iter()
            .map(|k| format!("t.{} = s.{}", quote_sqlite_ident(k), quote_sqlite_ident(k)))
            .collect::<Vec<_>>()
            .join(" AND ");
        let s_cols_csv = target_cols
            .iter()
            .map(|c| format!("s.{}", quote_sqlite_ident(c)))
            .collect::<Vec<_>>()
            .join(", ");
        let mut stmts: Vec<String> = Vec::new();
        if !is_skip && !non_keys.is_empty() {
            let set_clause = non_keys
                .iter()
                .map(|c| {
                    let qc = quote_sqlite_ident(c);
                    format!(
                        "{} = (SELECT s.{} FROM {} s WHERE {} ORDER BY s.rowid DESC LIMIT 1)",
                        qc, qc, fq_stg, on_upd
                    )
                })
                .collect::<Vec<_>>()
                .join(", ");
            stmts.push(format!(
                "UPDATE {} SET {} WHERE EXISTS (SELECT 1 FROM {} s WHERE {})",
                fq_tgt, set_clause, fq_stg, on_upd
            ));
        }
        stmts.push(format!(
            "INSERT INTO {} ({}) SELECT {} FROM {} s WHERE s.rowid IN (SELECT MAX(rowid) FROM {} GROUP BY {}) AND NOT EXISTS (SELECT 1 FROM {} t WHERE {})",
            fq_tgt, cols_csv, s_cols_csv, fq_stg, fq_stg, keys_csv, fq_tgt, on_ins
        ));
        conn.execute("BEGIN", [])
            .map_err(|e| format!("开启 SQLite 合并事务失败: {}", e))?;
        for st in &stmts {
            if let Err(e) = conn.execute(st, []) {
                let _ = conn.execute("ROLLBACK", []);
                return Err(format!("SQLite 逻辑键合并失败: {}", e));
            }
        }
        conn.execute("COMMIT", []).map_err(|e| {
            let _ = conn.execute("ROLLBACK", []);
            format!("提交 SQLite 合并事务失败: {}", e)
        })?;
        Ok(stmts.join(";\n"))
    };

    if has_physical_unique_key == Some(true) {
        let sql = if !is_skip && !non_keys.is_empty() {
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
                "INSERT INTO {} ({}) SELECT {} FROM {} WHERE true ON CONFLICT ({}) DO NOTHING",
                fq_tgt, cols_csv, cols_csv, fq_stg, keys_csv
            )
        };
        match conn.execute(&sql, []) {
            Ok(_) => return Ok(sql),
            Err(e) if e.to_string().to_lowercase().contains("on conflict clause does not match") => {
                return exec_logical();
            }
            Err(e) => return Err(format!("SQLite 临时表合并失败: {}", e)),
        }
    }

    exec_logical()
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
    on_chunk: F,
) -> Result<(), String>
where
    F: FnMut(Vec<u8>, u64) -> Result<(), String>,
{
    stream_sqlite_to_csv_with_headers(conn, select_sql, target_chunk_bytes, cancel, |_| {}, on_chunk)
}

/// Stream SQLite SELECT query into PG-compatible CSV byte chunks (`NULL '\N'`), also exposing discovered column names.
pub fn stream_sqlite_to_csv_with_headers<H, F>(
    conn: &Connection,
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
    let mut stmt = conn
        .prepare(select_sql)
        .map_err(|e| format!("SQLite 查询准备失败: {}", e))?;
    let col_count = stmt.column_count();
    let col_names: Vec<String> = stmt.column_names().into_iter().map(|s| s.to_string()).collect();
    if !col_names.is_empty() {
        on_headers(col_names);
    }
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_sqlite_logical_key_upsert_update_and_skip_without_physical_pk() {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(
            "CREATE TABLE tgt_no_pk (biz_id TEXT, val TEXT, extra_keep TEXT DEFAULT 'init');
             INSERT INTO tgt_no_pk VALUES ('B1', 'old1', 'keep1'), ('B2', 'old2', 'keep2');
             CREATE TABLE stg_1 (biz_id TEXT, val TEXT);
             INSERT INTO stg_1 VALUES ('B1', 'dup_old'), ('B1', 'new1'), ('B3', 'new3');",
        )
        .unwrap();

        let cols = vec!["biz_id".to_string(), "val".to_string()];
        let keys = vec!["BIZ_ID".to_string()];
        let sql = merge_sqlite_staging_to_target(
            &conn,
            "main",
            "stg_1",
            "tgt_no_pk",
            &cols,
            &keys,
            "update",
            Some(false),
        )
        .unwrap();
        assert!(sql.contains("UPDATE"));
        assert!(sql.contains("INSERT INTO"));

        let mut stmt = conn
            .prepare("SELECT biz_id, val, extra_keep FROM tgt_no_pk ORDER BY biz_id")
            .unwrap();
        let rows: Vec<(String, String, String)> = stmt
            .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))
            .unwrap()
            .map(|r| r.unwrap())
            .collect();
        assert_eq!(
            rows,
            vec![
                ("B1".to_string(), "new1".to_string(), "keep1".to_string()),
                ("B2".to_string(), "old2".to_string(), "keep2".to_string()),
                ("B3".to_string(), "new3".to_string(), "init".to_string()),
            ]
        );

        // Skip mode on same keyless table: B1 stays 'new1', B4 is inserted, even if has_physical_unique_key=Some(true) triggers fallback!
        conn.execute_batch(
            "DELETE FROM stg_1;
             INSERT INTO stg_1 VALUES ('B1', 'should_skip'), ('B4', 'added4');",
        )
        .unwrap();
        let sql_skip = merge_sqlite_staging_to_target(
            &conn,
            "main",
            "stg_1",
            "tgt_no_pk",
            &cols,
            &keys,
            "skip",
            Some(true),
        )
        .unwrap();
        assert!(!sql_skip.contains("UPDATE "));
        assert!(sql_skip.contains("NOT EXISTS"));

        let rows2: Vec<(String, String, String)> = stmt
            .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))
            .unwrap()
            .map(|r| r.unwrap())
            .collect();
        assert_eq!(
            rows2,
            vec![
                ("B1".to_string(), "new1".to_string(), "keep1".to_string()),
                ("B2".to_string(), "old2".to_string(), "keep2".to_string()),
                ("B3".to_string(), "new3".to_string(), "init".to_string()),
                ("B4".to_string(), "added4".to_string(), "init".to_string()),
            ]
        );
    }

    #[test]
    fn test_sqlite_delete_insert_empty_guardrail() {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch("CREATE TABLE t_guard (id INT); INSERT INTO t_guard VALUES (1);")
            .unwrap();
        let err = prepare_sqlite_target_table(
            &conn,
            "main",
            "t_guard",
            "",
            "delete_insert",
            "",
            false,
            false,
            "truncate",
            false,
        )
        .unwrap_err();
        assert!(err.contains("按条件先删后写"));
        let cnt: i64 = conn
            .query_row("SELECT COUNT(*) FROM t_guard", [], |r| r.get(0))
            .unwrap();
        assert_eq!(cnt, 1);
    }
}
