"""目标表二级索引「合并留存防覆盖」备份、卸载与一键恢复守卫 (index_guard.py).

核心铁律：
- 备份采用“只增不减合并策略”：若目标表已存在未恢复的备份记录，再次探测到 0 索引（例如前一次卸完后中断重跑）时，
  绝不用空列表覆盖既有定义，确保原表二级索引永不丢失！
"""

from __future__ import annotations

import datetime
import json
import uuid
from typing import Any, Dict, List

from .audit import record_receipt
from .db_session import open_writable_conn
from .type_mapper import normalize_dialect, qualify_table, quote_ident


_INDEX_GUARD_SUPPORTED_DIALECTS = frozenset(
    {"SQLITE", "PGSQL", "DWS", "KINGBASE", "MYSQL", "OCEANBASE", "TIDB", "GBASE"}
)


def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def inspect_secondary_indexes(raw_conn: Any, db_type: str, schema_name: str, table_name: str) -> List[Dict[str, str]]:
    """探测目标表上的非主键二级索引定义（返回 name / create_sql / drop_sql）."""
    dt = normalize_dialect(db_type)
    if dt not in _INDEX_GUARD_SUPPORTED_DIALECTS or not hasattr(raw_conn, "cursor"):
        return []
    indexes: List[Dict[str, str]] = []
    cur = raw_conn.cursor()
    try:
        if dt == "SQLITE":
            cur.execute(
                """
                SELECT name, sql FROM sqlite_master
                WHERE type = 'index' AND tbl_name = ? AND sql IS NOT NULL AND name NOT LIKE 'sqlite_autoindex_%'
                ORDER BY name
                """,
                (table_name,),
            )
            for r in cur.fetchall():
                idx_name = str(r[0])
                create_sql = str(r[1] or "").strip()
                if create_sql:
                    indexes.append(
                        {
                            "name": idx_name,
                            "create_sql": create_sql,
                            "drop_sql": f"DROP INDEX IF EXISTS {quote_ident(idx_name, dt)}",
                        }
                    )
        elif dt in ("PGSQL", "DWS", "KINGBASE"):
            sc = schema_name or "public"
            cur.execute(
                """
                SELECT i.indexname, i.indexdef
                FROM pg_indexes i
                JOIN pg_class c ON c.relname = i.indexname
                JOIN pg_index ix ON ix.indexrelid = c.oid
                WHERE i.schemaname = %s AND i.tablename = %s AND NOT ix.indisprimary
                """,
                (sc, table_name),
            )
            for r in cur.fetchall():
                idx_name = str(r[0])
                create_sql = str(r[1] or "").strip()
                if create_sql:
                    indexes.append(
                        {
                            "name": idx_name,
                            "create_sql": create_sql,
                            "drop_sql": f"DROP INDEX IF EXISTS {quote_ident(sc, dt)}.{quote_ident(idx_name, dt)}",
                        }
                    )
        elif dt in ("MYSQL", "OCEANBASE", "TIDB", "GBASE"):
            sc = schema_name or ""
            cur.execute(
                """
                SELECT INDEX_NAME, NON_UNIQUE, GROUP_CONCAT(COLUMN_NAME ORDER BY SEQ_IN_INDEX SEPARATOR ',')
                FROM information_schema.STATISTICS
                WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND INDEX_NAME <> 'PRIMARY'
                GROUP BY INDEX_NAME, NON_UNIQUE
                """,
                (sc, table_name),
            )
            fq = qualify_table(sc, table_name, dt)
            for r in cur.fetchall():
                idx_name = str(r[0])
                uniq = "UNIQUE " if int(r[1] or 1) == 0 else ""
                cols = ", ".join(quote_ident(c.strip(), dt) for c in str(r[2] or "").split(",") if c.strip())
                if cols:
                    indexes.append(
                        {
                            "name": idx_name,
                            "create_sql": f"CREATE {uniq}INDEX {quote_ident(idx_name, dt)} ON {fq} ({cols})",
                            "drop_sql": f"DROP INDEX {quote_ident(idx_name, dt)} ON {fq}",
                        }
                    )
    except Exception:
        pass
    finally:
        cur.close()
    return indexes


def merge_and_save_index_backup(
    store: Any,
    *,
    connection_id: str,
    schema_name: str,
    table_name: str,
    job_id: str,
    discovered_indexes: List[Dict[str, str]],
) -> Dict[str, Any]:
    """铁律实现：只增不减合并留存索引备份，永不用空集合覆盖已有待恢复定义."""
    now = _now_str()
    with store.module_db(scope="private") as conn:
        row = conn.execute(
            """
            SELECT * FROM plg_data_migrator_index_backups
            WHERE connection_id = ? AND schema_name = ? AND table_name = ? AND status = 'pending_restore'
            ORDER BY created_at DESC LIMIT 1
            """,
            (connection_id, schema_name, table_name),
        ).fetchone()

        if row:
            existing = json.loads(row["indexes_json"] or "[]")
            merged_by_name = {str(x["name"]).lower(): x for x in existing if x.get("name")}
            for item in discovered_indexes:
                key = str(item.get("name") or "").lower()
                if key and key not in merged_by_name:
                    merged_by_name[key] = item
            merged = list(merged_by_name.values())
            conn.execute(
                """
                UPDATE plg_data_migrator_index_backups
                SET indexes_json = ?, job_id = ?, updated_at = ?
                WHERE backup_id = ?
                """,
                (json.dumps(merged, ensure_ascii=False), job_id or row["job_id"], now, row["backup_id"]),
            )
            return {
                "backup_id": row["backup_id"],
                "connection_id": connection_id,
                "schema_name": schema_name,
                "table_name": table_name,
                "indexes": merged,
                "merged_from_existing": True,
            }

        if not discovered_indexes:
            return {
                "backup_id": "",
                "connection_id": connection_id,
                "schema_name": schema_name,
                "table_name": table_name,
                "indexes": [],
                "merged_from_existing": False,
            }

        backup_id = f"IDX-{uuid.uuid4().hex[:10].upper()}"
        conn.execute(
            """
            INSERT INTO plg_data_migrator_index_backups (
                backup_id, connection_id, schema_name, table_name, job_id,
                indexes_json, status, created_at, updated_at, restored_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'pending_restore', ?, ?, '')
            """,
            (
                backup_id,
                connection_id,
                schema_name,
                table_name,
                job_id,
                json.dumps(discovered_indexes, ensure_ascii=False),
                now,
                now,
            ),
        )
        return {
            "backup_id": backup_id,
            "connection_id": connection_id,
            "schema_name": schema_name,
            "table_name": table_name,
            "indexes": list(discovered_indexes),
            "merged_from_existing": False,
        }


def backup_and_drop_secondary_indexes(
    ctx: Any,
    *,
    connection_id: str,
    schema_name: str,
    table_name: str,
    job_id: str,
) -> Dict[str, Any]:
    """导入前合并备份并临时卸载目标表二级索引."""
    prof = ctx.connection_hub.require_profile(connection_id)
    dt = normalize_dialect(getattr(prof, "db_type", ""))
    if dt not in _INDEX_GUARD_SUPPORTED_DIALECTS:
        return {
            "backup_id": "",
            "connection_id": connection_id,
            "schema_name": schema_name,
            "table_name": table_name,
            "indexes": [],
            "merged_from_existing": False,
            "dropped_now": [],
            "skipped": True,
            "skip_reason": f"{dt or '当前'} 方言无需/不支持二级索引临时卸载，已跳过",
        }
    dropped: List[str] = []
    with open_writable_conn(ctx, connection_id, timeout_sec=60) as raw_conn:
        if not hasattr(raw_conn, "cursor"):
            return {
                "backup_id": "",
                "connection_id": connection_id,
                "schema_name": schema_name,
                "table_name": table_name,
                "indexes": [],
                "merged_from_existing": False,
                "dropped_now": [],
                "skipped": True,
                "skip_reason": f"{dt} 连接驱动无标准 DB-API cursor，已跳过二级索引临时卸载",
            }
        discovered = inspect_secondary_indexes(raw_conn, dt, schema_name, table_name)
        backup = merge_and_save_index_backup(
            ctx.store,
            connection_id=connection_id,
            schema_name=schema_name,
            table_name=table_name,
            job_id=job_id,
            discovered_indexes=discovered,
        )
        if discovered:
            cur = raw_conn.cursor()
            try:
                for item in discovered:
                    if item.get("drop_sql"):
                        cur.execute(item["drop_sql"])
                        dropped.append(item["name"])
                if hasattr(raw_conn, "commit"):
                    raw_conn.commit()
            finally:
                cur.close()
    backup["dropped_now"] = dropped
    return backup


def restore_index_backup(ctx: Any, backup_id: str) -> Dict[str, Any]:
    """按备份 ID 重建全部二级索引并刷新表统计信息 (ANALYZE)，全部成功后才标记完结."""
    with ctx.store.module_db(scope="private") as conn:
        row = conn.execute(
            "SELECT * FROM plg_data_migrator_index_backups WHERE backup_id = ?",
            (backup_id,),
        ).fetchone()
    if not row:
        raise ValueError(f"未找到索引备份记录: {backup_id}")

    connection_id = str(row["connection_id"])
    schema_name = str(row["schema_name"] or "")
    table_name = str(row["table_name"])
    indexes = json.loads(row["indexes_json"] or "[]")
    prof = ctx.connection_hub.require_profile(connection_id)
    dt = normalize_dialect(getattr(prof, "db_type", ""))

    rebuilt: List[str] = []
    errors: List[str] = []
    with open_writable_conn(ctx, connection_id, timeout_sec=300) as raw_conn:
        cur = raw_conn.cursor()
        try:
            for item in indexes:
                sql = str(item.get("create_sql") or "").strip()
                if not sql:
                    continue
                try:
                    cur.execute(sql)
                    rebuilt.append(str(item.get("name") or ""))
                except Exception as exc:
                    if "already exists" in str(exc).lower():
                        rebuilt.append(str(item.get("name") or ""))
                    else:
                        errors.append(f"{item.get('name')}: {exc}")
            # 刷新表统计信息
            try:
                fq = qualify_table(schema_name, table_name, dt)
                if dt in ("SQLITE", "PGSQL", "DWS", "KINGBASE"):
                    cur.execute(f"ANALYZE {fq}")
                elif dt in ("MYSQL", "OCEANBASE", "TIDB"):
                    cur.execute(f"ANALYZE TABLE {fq}")
            except Exception:
                pass
            if hasattr(raw_conn, "commit"):
                raw_conn.commit()
        finally:
            cur.close()

    now = _now_str()
    if not errors:
        with ctx.store.module_db(scope="private") as conn:
            conn.execute(
                """
                UPDATE plg_data_migrator_index_backups
                SET status = 'restored', restored_at = ?, updated_at = ?
                WHERE backup_id = ?
                """,
                (now, now, backup_id),
            )

    result = {
        "backup_id": backup_id,
        "connection_id": connection_id,
        "table_key": f"{schema_name}.{table_name}" if schema_name else table_name,
        "rebuilt": rebuilt,
        "errors": errors,
        "ok": len(errors) == 0,
    }
    record_receipt(
        ctx.store,
        action_type="index_restore",
        status="ok" if not errors else "partial",
        job_id=str(row["job_id"] or ""),
        engine_used="index_guard",
        target_label=f"{getattr(prof, 'name', connection_id)} · {result['table_key']}",
        summary=result,
    )
    return result


def list_index_backups(store: Any, *, pending_only: bool = False) -> List[Dict[str, Any]]:
    with store.module_db(scope="private") as conn:
        if pending_only:
            rows = conn.execute(
                "SELECT * FROM plg_data_migrator_index_backups WHERE status = 'pending_restore' ORDER BY updated_at DESC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM plg_data_migrator_index_backups ORDER BY updated_at DESC LIMIT 80"
            ).fetchall()
    out: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        idxs = json.loads(d.get("indexes_json") or "[]")
        out.append(
            {
                "backup_id": d["backup_id"],
                "connection_id": d["connection_id"],
                "schema_name": d["schema_name"],
                "table_name": d["table_name"],
                "job_id": d["job_id"],
                "index_count": len(idxs),
                "indexes": idxs,
                "status": d["status"],
                "created_at": d["created_at"],
                "restored_at": d["restored_at"],
            }
        )
    return out
