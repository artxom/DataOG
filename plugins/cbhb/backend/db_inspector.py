"""数据库元数据、物理约束探测与模块2/3落标数据融合层 (db_inspector.py)."""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

_PG_FAMILY_DB_TYPES = frozenset(
    {"PGSQL", "POSTGRES", "POSTGRESQL", "KINGBASE", "OPENGAUSS", "GAUSSDB", "DWS"}
)
_PG_PART_TTL_SEC = 120.0
_PG_PART_CACHE: Dict[Tuple[str, str], Tuple[float, Set[str]]] = {}


def clear_pg_partition_cache() -> None:
    """清空 PG 分区子表内存缓存（供单测或强制刷新使用）."""
    _PG_PART_CACHE.clear()


def _norm(val: Any) -> str:
    return str(val or "").strip().lower()


def _parse_json_list(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x or "").strip()]
    if not raw:
        return []
    try:
        data = json.loads(str(raw))
        if isinstance(data, list):
            return [str(x).strip() for x in data if str(x or "").strip()]
    except Exception:
        pass
    return []


def _sqlite_table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def _get_connection_profile_dict(ctx: Any, connection_id: str) -> Dict[str, Any]:
    profiles = ctx.connection_hub.list_profiles() or []
    for p in profiles:
        if str(p.get("connection_id") or "") == connection_id:
            return dict(p)
    return {"connection_id": connection_id, "name": connection_id, "db_type": ""}


def _is_pg_family_profile(profile: Dict[str, Any]) -> bool:
    db_type = str(profile.get("db_type") or "").strip().upper()
    if db_type in _PG_FAMILY_DB_TYPES:
        return True
    if db_type == "JDBC":
        jdbc_url = str(profile.get("jdbc_url") or "").strip().lower()
        return any(k in jdbc_url for k in ("postgresql", "kingbase", "opengauss", "gaussdb"))
    return False


def _read_persisted_pg_children(ctx: Any, connection_id: str, schema_low: str) -> Set[str]:
    pref_key = f"pg_part_children::{connection_id}::{schema_low}"
    try:
        with ctx.store.module_db(scope="private") as conn:
            if not _sqlite_table_exists(conn, "plg_cbhb_local_prefs"):
                return set()
            row = conn.execute(
                "SELECT pref_val FROM plg_cbhb_local_prefs WHERE pref_key = ?",
                (pref_key,),
            ).fetchone()
            if row and row["pref_val"]:
                return {_norm(x) for x in _parse_json_list(row["pref_val"]) if _norm(x)}
    except Exception:
        pass
    return set()


def _write_persisted_pg_children(
    ctx: Any, connection_id: str, schema_low: str, children: Set[str]
) -> None:
    pref_key = f"pg_part_children::{connection_id}::{schema_low}"
    try:
        with ctx.store.module_db(scope="private") as conn:
            if not _sqlite_table_exists(conn, "plg_cbhb_local_prefs"):
                return
            conn.execute(
                """
                INSERT INTO plg_cbhb_local_prefs (pref_key, pref_val, updated_at)
                VALUES (?, ?, datetime('now', 'localtime'))
                ON CONFLICT(pref_key) DO UPDATE SET
                    pref_val = excluded.pref_val,
                    updated_at = excluded.updated_at
                """,
                (pref_key, json.dumps(sorted(children), ensure_ascii=False)),
            )
    except Exception:
        pass


def probe_pg_partition_children(
    ctx: Any,
    connection_id: str,
    schema_name: str,
    *,
    force_refresh: bool = False,
) -> Set[str]:
    """探测 PG 系数据库指定 Schema 下的分区子表（含声明式多级子分区与继承子表），保留分区主表."""
    profile = _get_connection_profile_dict(ctx, connection_id)
    if not _is_pg_family_profile(profile):
        return set()

    sch_low = _norm(schema_name)
    cache_key = (connection_id, sch_low)
    now = time.monotonic()
    if not force_refresh and cache_key in _PG_PART_CACHE:
        ts, cached_set = _PG_PART_CACHE[cache_key]
        if (now - ts) < _PG_PART_TTL_SEC:
            return set(cached_set)

    found_children: Optional[Set[str]] = None
    try:
        with ctx.connection_hub.readonly_session(connection_id, timeout_sec=5) as conn:
            cur = conn.cursor()
            has_relispartition = False
            try:
                cur.execute(
                    """
                    SELECT 1
                    FROM pg_catalog.pg_attribute a
                    JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'pg_catalog'
                      AND c.relname = 'pg_class'
                      AND a.attname = 'relispartition'
                      AND NOT a.attisdropped
                    LIMIT 1
                    """
                )
                has_relispartition = bool(cur.fetchone())
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                has_relispartition = False

            part_cond = (
                """(
                    COALESCE(c.relispartition, false)
                    OR EXISTS (
                        SELECT 1
                        FROM pg_catalog.pg_inherits inh
                        JOIN pg_catalog.pg_class p ON p.oid = inh.inhparent
                        WHERE inh.inhrelid = c.oid
                          AND p.relkind IN ('r', 'p', 'f')
                    )
                )"""
                if has_relispartition
                else """EXISTS (
                    SELECT 1
                    FROM pg_catalog.pg_inherits inh
                    JOIN pg_catalog.pg_class p ON p.oid = inh.inhparent
                    WHERE inh.inhrelid = c.oid
                      AND p.relkind IN ('r', 'p', 'f')
                )"""
            )
            cur.execute(
                f"""
                SELECT LOWER(n.nspname) AS sch_name, LOWER(c.relname) AS rel_name
                FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relkind IN ('r', 'p', 'f')
                  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
                  AND n.nspname NOT LIKE 'pg_toast%%'
                  AND n.nspname NOT LIKE 'pg_temp%%'
                  AND {part_cond}
                """
            )
            by_schema: Dict[str, Set[str]] = {}
            for row in cur.fetchall() or []:
                if not row or len(row) < 2 or not row[0] or not row[1]:
                    continue
                by_schema.setdefault(_norm(row[0]), set()).add(_norm(row[1]))

            found_children = set(by_schema.get(sch_low, set()))
            _PG_PART_CACHE[cache_key] = (now, set(found_children))
            _write_persisted_pg_children(ctx, connection_id, sch_low, found_children)
            for s_low, c_set in by_schema.items():
                if s_low != sch_low:
                    _PG_PART_CACHE[(connection_id, s_low)] = (now, set(c_set))
    except Exception:
        found_children = None

    if found_children is not None:
        return found_children

    persisted = _read_persisted_pg_children(ctx, connection_id, sch_low)
    if persisted:
        _PG_PART_CACHE[cache_key] = (now, set(persisted))
    return persisted


def _read_cached_meta_tables(
    ctx: Any, connection_id: str, schema_name: str
) -> Dict[str, Dict[str, Any]]:
    """直接读取底座工作区缓存表 meta_tables（兼容真实 DataOG 与无此表的 dev_host）."""
    sch = _norm(schema_name)
    out: Dict[str, Dict[str, Any]] = {}
    try:
        with ctx.store.module_db(scope="workspace") as conn:
            if not _sqlite_table_exists(conn, "meta_tables"):
                return out
            rows = conn.execute(
                """
                SELECT schema_name, table_name, object_type, table_comment,
                       primary_keys_json, unique_keys_json, columns_cached, row_count
                FROM meta_tables
                WHERE connection_id = ? AND LOWER(schema_name) = ?
                """,
                (connection_id, sch),
            ).fetchall()
            for r in rows:
                d = dict(r)
                out[_norm(d["table_name"])] = d
    except Exception:
        pass
    return out


def _read_cached_meta_columns(
    ctx: Any, connection_id: str, schema_name: str, table_names: Optional[Iterable[str]] = None
) -> Dict[str, List[Dict[str, Any]]]:
    """直接读取底座工作区缓存表 meta_columns（兼容离线回退）."""
    sch = _norm(schema_name)
    wanted = {_norm(t) for t in (table_names or ()) if _norm(t)}
    out: Dict[str, List[Dict[str, Any]]] = {}
    try:
        with ctx.store.module_db(scope="workspace") as conn:
            if not _sqlite_table_exists(conn, "meta_columns"):
                return out
            rows = conn.execute(
                """
                SELECT schema_name, table_name, ordinal_position, column_name,
                       data_type, normalized_type, is_not_null, column_default,
                       column_comment, is_primary_key, index_names_json
                FROM meta_columns
                WHERE connection_id = ? AND LOWER(schema_name) = ?
                ORDER BY table_name ASC, ordinal_position ASC
                """,
                (connection_id, sch),
            ).fetchall()
            for r in rows:
                d = dict(r)
                tkey = _norm(d["table_name"])
                if wanted and tkey not in wanted:
                    continue
                out.setdefault(tkey, []).append(d)
    except Exception:
        pass
    return out


def list_schema_objects(
    ctx: Any,
    connection_id: str,
    schema_name: str,
    *,
    include_views: bool = False,
    force_refresh_partitions: bool = False,
) -> List[Dict[str, Any]]:
    """列出选定数据源 + Schema 下的库表（可选含视图）及缓存状态（自动过滤 PG 分区子表）."""
    sch_low = _norm(schema_name)
    tree = ctx.metadata_hub.get_catalog_tree(connection_id, auto_refresh=False) or {}
    tables_raw = tree.get("tables") or []
    cached_tables = _read_cached_meta_tables(ctx, connection_id, schema_name)
    cached_cols = _read_cached_meta_columns(ctx, connection_id, schema_name)
    excluded_children = probe_pg_partition_children(
        ctx, connection_id, schema_name, force_refresh=force_refresh_partitions
    )

    results: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for item in tables_raw:
        if _norm(item.get("schema_name")) != sch_low:
            continue
        tname = str(item.get("table_name") or "").strip()
        if not tname:
            continue
        tkey = _norm(tname)
        if tkey in seen or tkey in excluded_children:
            continue
        if bool(item.get("is_partition_child")):
            continue
        raw_type = str(item.get("object_type") or "TABLE").strip().upper()
        if raw_type in ("PARTITION", "TABLE PARTITION", "INDEX PARTITION"):
            continue
        obj_type = "TABLE" if raw_type == "PARTITIONED TABLE" else raw_type
        if not include_views and obj_type != "TABLE":
            continue
        seen.add(tkey)
        cmeta = cached_tables.get(tkey) or {}
        cols_list = cached_cols.get(tkey) or []
        pks = _parse_json_list(cmeta.get("primary_keys_json"))
        uks = []
        if cmeta.get("unique_keys_json"):
            try:
                parsed_uk = json.loads(str(cmeta["unique_keys_json"]))
                if isinstance(parsed_uk, list):
                    uks = parsed_uk
            except Exception:
                pass
        results.append(
            {
                "schema_name": str(item.get("schema_name") or schema_name),
                "table_name": tname,
                "object_type": obj_type,
                "table_comment": str(item.get("table_comment") or cmeta.get("table_comment") or ""),
                "columns_cached": bool(cmeta.get("columns_cached")) or bool(cols_list),
                "cached_column_count": len(cols_list),
                "physical_pk": pks,
                "unique_keys": uks,
            }
        )

    # 若目录树为空但 meta_tables 中有缓存记录，补充进来
    if not results and cached_tables:
        for tkey, cmeta in sorted(cached_tables.items()):
            if tkey in excluded_children:
                continue
            raw_type = str(cmeta.get("object_type") or "TABLE").strip().upper()
            if raw_type in ("PARTITION", "TABLE PARTITION", "INDEX PARTITION"):
                continue
            obj_type = "TABLE" if raw_type == "PARTITIONED TABLE" else raw_type
            if not include_views and obj_type != "TABLE":
                continue
            cols_list = cached_cols.get(tkey) or []
            results.append(
                {
                    "schema_name": str(cmeta.get("schema_name") or schema_name),
                    "table_name": str(cmeta.get("table_name") or tkey),
                    "object_type": obj_type,
                    "table_comment": str(cmeta.get("table_comment") or ""),
                    "columns_cached": bool(cmeta.get("columns_cached")) or bool(cols_list),
                    "cached_column_count": len(cols_list),
                    "physical_pk": _parse_json_list(cmeta.get("primary_keys_json")),
                    "unique_keys": [],
                }
            )

    results.sort(key=lambda x: _norm(x["table_name"]))
    return results


def _table_meta_to_dict(meta: Any) -> Dict[str, Any]:
    if isinstance(meta, dict):
        return meta
    if hasattr(meta, "to_dict"):
        return meta.to_dict()
    cols = []
    for c in getattr(meta, "columns", []) or []:
        if isinstance(c, dict):
            cols.append(c)
        elif hasattr(c, "to_dict"):
            cols.append(c.to_dict())
        else:
            cols.append(
                {
                    "ordinal_position": getattr(c, "ordinal_position", 0),
                    "column_name": getattr(c, "column_name", ""),
                    "data_type": getattr(c, "data_type", ""),
                    "normalized_type": getattr(c, "normalized_type", ""),
                    "is_not_null": bool(getattr(c, "is_not_null", False)),
                    "column_default": getattr(c, "column_default", None),
                    "column_comment": getattr(c, "column_comment", ""),
                    "is_primary_key": bool(getattr(c, "is_primary_key", False)),
                    "index_names": list(getattr(c, "index_names", []) or []),
                }
            )
    return {
        "schema_name": getattr(meta, "schema_name", ""),
        "table_name": getattr(meta, "table_name", ""),
        "table_comment": getattr(meta, "table_comment", ""),
        "object_type": getattr(meta, "object_type", "TABLE"),
        "primary_keys": list(getattr(meta, "primary_keys", []) or []),
        "unique_keys": list(getattr(meta, "unique_keys", []) or []),
        "columns": cols,
    }


def load_tables_metadata(
    ctx: Any,
    connection_id: str,
    schema_name: str,
    table_names: List[str],
    *,
    force_refresh: bool = False,
    allow_live_fetch: bool = True,
    progress_cb: Optional[Callable[..., None]] = None,
) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    """加载多张表的字段与表级元数据；支持真实 DataOG 批量拉取、dev_host 逐表拉取与离线缓存回退."""
    warnings: List[str] = []
    result: Dict[str, Dict[str, Any]] = {}
    if not table_names:
        return result, warnings

    cached_tables = _read_cached_meta_tables(ctx, connection_id, schema_name)
    cached_cols = _read_cached_meta_columns(ctx, connection_id, schema_name, table_names)

    # 先填充已有缓存
    to_fetch: List[str] = []
    for tname in table_names:
        tkey = _norm(tname)
        cols = cached_cols.get(tkey) or []
        cmeta = cached_tables.get(tkey) or {}
        if cols and not force_refresh:
            pks = _parse_json_list(cmeta.get("primary_keys_json"))
            if not pks:
                pks = [str(c["column_name"]) for c in cols if c.get("is_primary_key")]
            result[tkey] = {
                "schema_name": str(cmeta.get("schema_name") or schema_name),
                "table_name": str(cmeta.get("table_name") or tname),
                "table_comment": str(cmeta.get("table_comment") or ""),
                "object_type": str(cmeta.get("object_type") or "TABLE"),
                "primary_keys": pks,
                "unique_keys": _parse_json_list(cmeta.get("unique_keys_json")),
                "columns": [
                    {
                        "ordinal_position": int(c.get("ordinal_position") or idx),
                        "column_name": str(c.get("column_name") or ""),
                        "data_type": str(c.get("data_type") or ""),
                        "normalized_type": str(c.get("normalized_type") or c.get("data_type") or ""),
                        "is_not_null": bool(c.get("is_not_null")),
                        "column_default": c.get("column_default"),
                        "column_comment": str(c.get("column_comment") or ""),
                        "is_primary_key": bool(c.get("is_primary_key")),
                        "index_names": _parse_json_list(c.get("index_names_json")),
                    }
                    for idx, c in enumerate(cols, 1)
                ],
                "from_cache": True,
            }
        else:
            to_fetch.append(tname)

    if to_fetch and allow_live_fetch:
        total_f = len(to_fetch)
        if progress_cb:
            progress_cb(20, "拉取库表元数据", f"正在加载 {total_f} 张表的字段结构...", 0, total_f)
        if hasattr(ctx.metadata_hub, "get_tables_metadata_batch"):
            try:
                targets = [(schema_name, t) for t in to_fetch]
                meta_map, warn_msg, _failed = ctx.metadata_hub.get_tables_metadata_batch(
                    connection_id,
                    targets,
                    force_refresh=force_refresh,
                    tolerate_errors=True,
                )
                if warn_msg:
                    warnings.append(str(warn_msg))
                for (_s, t_low), meta_obj in (meta_map or {}).items():
                    md = _table_meta_to_dict(meta_obj)
                    if md.get("columns"):
                        result[_norm(t_low)] = md
            except Exception as exc:
                warnings.append(f"批量拉取元数据失败，已回退本地缓存: {exc}")
        else:
            for idx, tname in enumerate(to_fetch, 1):
                try:
                    meta_obj = ctx.metadata_hub.get_table_metadata(
                        connection_id, schema_name, tname, force_refresh=force_refresh
                    )
                    md = _table_meta_to_dict(meta_obj)
                    result[_norm(tname)] = md
                except Exception as exc:
                    warnings.append(f"拉取表 {tname} 失败: {exc}")
                if progress_cb and (idx == total_f or idx % 5 == 0):
                    pct = 20 + int(45 * idx / max(1, total_f))
                    progress_cb(pct, "拉取库表元数据", f"已处理 {idx}/{total_f} 张表", idx, total_f)

    # 对于仍缺失字段的表（例如数据库离线），补齐空壳保证不崩溃
    for tname in table_names:
        tkey = _norm(tname)
        if tkey not in result:
            cmeta = cached_tables.get(tkey) or {}
            result[tkey] = {
                "schema_name": str(cmeta.get("schema_name") or schema_name),
                "table_name": str(cmeta.get("table_name") or tname),
                "table_comment": str(cmeta.get("table_comment") or ""),
                "object_type": str(cmeta.get("object_type") or "TABLE"),
                "primary_keys": _parse_json_list(cmeta.get("primary_keys_json")),
                "unique_keys": [],
                "columns": [],
                "uncached": True,
            }
    return result, warnings


def probe_physical_constraints(
    ctx: Any,
    connection_id: str,
    schema_name: str,
    table_names: List[str],
) -> Dict[str, Any]:
    """通过底座只读连接探测真实物理主键名称、唯一/普通索引及物理外键；离线或异常时优雅回退."""
    profile = _get_connection_profile_dict(ctx, connection_id)
    db_type = str(profile.get("db_type") or "").strip().upper()
    wanted = {_norm(t) for t in table_names if _norm(t)}
    out: Dict[str, Any] = {
        "pk_by_table": {},       # tkey -> {"name": str, "columns": [str]}
        "indexes_by_table": {},  # tkey -> [{"index_name", "index_type", "columns", "is_unique"}]
        "foreign_keys": [],      # [{"relation_name", "parent_schema", ...}]
        "warning": "",
    }
    if not wanted:
        return out

    try:
        with ctx.connection_hub.readonly_session(connection_id, timeout_sec=12) as conn:
            if db_type == "SQLITE":
                _probe_sqlite_constraints(conn, schema_name, wanted, out)
            elif db_type in ("PGSQL", "DWS", "KINGBASE", "OPENGAUSS", "GAUSSDB", "POSTGRES", "POSTGRESQL"):
                _probe_pg_constraints(conn, schema_name, wanted, out)
            elif db_type in ("MYSQL", "MARIADB", "TIDB", "OCEANBASE"):
                _probe_mysql_constraints(conn, schema_name, wanted, out)
    except Exception as exc:
        out["warning"] = f"物理约束只读探测已回退底座缓存: {exc}"
    return out


def _probe_sqlite_constraints(
    conn: Any, schema_name: str, wanted: Set[str], out: Dict[str, Any]
) -> None:
    cur = conn.cursor()
    tbl_rows = cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    for row in tbl_rows:
        tname = str(row[0])
        tkey = _norm(tname)
        if tkey not in wanted:
            continue
        safe_t = tname.replace('"', '""')
        # PK columns from PRAGMA table_info
        tinfo = cur.execute(f'PRAGMA table_info("{safe_t}")').fetchall()
        pk_pairs = sorted(
            [(int(r[5]), str(r[1])) for r in tinfo if r[5] and int(r[5]) > 0],
            key=lambda x: x[0],
        )
        if pk_pairs:
            pk_cols = [c for _, c in pk_pairs]
            out["pk_by_table"][tkey] = {"name": f"{tname}_pkey", "columns": pk_cols}

        # Indexes
        idx_list = cur.execute(f'PRAGMA index_list("{safe_t}")').fetchall()
        idx_entries: List[Dict[str, Any]] = []
        for idx_row in idx_list:
            idx_name = str(idx_row[1])
            is_uniq = bool(idx_row[2])
            origin = str(idx_row[3] if len(idx_row) > 3 else "")
            if origin == "pk":
                continue
            safe_i = idx_name.replace('"', '""')
            iinfo = cur.execute(f'PRAGMA index_info("{safe_i}")').fetchall()
            icols = [str(r[2]) for r in sorted(iinfo, key=lambda x: int(x[0])) if r[2]]
            if icols:
                idx_entries.append(
                    {
                        "index_name": idx_name,
                        "index_type": "UniqueKey" if is_uniq else "NonUniqueKey",
                        "columns": icols,
                        "is_unique": is_uniq,
                    }
                )
        if idx_entries:
            out["indexes_by_table"][tkey] = idx_entries

        # Foreign keys
        fks = cur.execute(f'PRAGMA foreign_key_list("{safe_t}")').fetchall()
        grouped: Dict[int, List[Any]] = {}
        for fk in fks:
            grouped.setdefault(int(fk[0]), []).append(fk)
        for fk_id, rows in grouped.items():
            rows.sort(key=lambda r: int(r[1]))
            parent_tbl = str(rows[0][2])
            child_cols = [str(r[3]) for r in rows]
            parent_cols = [str(r[4] or r[3]) for r in rows]
            rel_name = f"fk_{tname}_{parent_tbl}_{fk_id}"
            out["foreign_keys"].append(
                {
                    "relation_name": rel_name,
                    "parent_schema": schema_name,
                    "parent_table": parent_tbl,
                    "parent_key": f"{parent_tbl}_pkey",
                    "parent_key_type": "PrimaryKey",
                    "parent_key_members": ",".join(parent_cols),
                    "child_schema": schema_name,
                    "child_table": tname,
                    "child_key_name": rel_name,
                    "child_key_members": ",".join(child_cols),
                    "cardinality": "1:N",
                    "assoc_type": "NonIdentifying",
                    "relation_type": "NonIdentifying",
                    "source_type": "PHYSICAL",
                }
            )


def _probe_pg_constraints(
    conn: Any, schema_name: str, wanted: Set[str], out: Dict[str, Any]
) -> None:
    cur = conn.cursor()
    # 1. Primary keys (with exact constraint name & key order)
    try:
        cur.execute(
            """
            SELECT c.relname, con.conname, a.attname, array_position(con.conkey, a.attnum) AS pos
            FROM pg_catalog.pg_constraint con
            JOIN pg_catalog.pg_class c ON c.oid = con.conrelid
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_catalog.pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = ANY(con.conkey)
            WHERE LOWER(n.nspname) = LOWER(%s) AND con.contype = 'p'
              AND NOT EXISTS (
                  SELECT 1
                  FROM pg_catalog.pg_inherits inh
                  JOIN pg_catalog.pg_class p ON p.oid = inh.inhparent
                  WHERE inh.inhrelid = c.oid
                    AND p.relkind IN ('r', 'p', 'f')
              )
            ORDER BY c.relname, pos
            """,
            (schema_name,),
        )
        for relname, conname, attname, _pos in cur.fetchall():
            tkey = _norm(relname)
            if tkey not in wanted:
                continue
            entry = out["pk_by_table"].setdefault(tkey, {"name": str(conname), "columns": []})
            entry["columns"].append(str(attname))
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass

    # 2. Non-PK indexes
    try:
        cur.execute(
            """
            SELECT t.relname, ix_cls.relname, ix.indisunique, a.attname,
                   array_position(ix.indkey::smallint[], a.attnum) AS pos
            FROM pg_catalog.pg_index ix
            JOIN pg_catalog.pg_class t ON t.oid = ix.indrelid
            JOIN pg_catalog.pg_class ix_cls ON ix_cls.oid = ix.indexrelid
            JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace
            JOIN pg_catalog.pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY(ix.indkey::smallint[])
            WHERE LOWER(n.nspname) = LOWER(%s)
              AND NOT ix.indisprimary
              AND ix.indisvalid
              AND NOT EXISTS (
                  SELECT 1
                  FROM pg_catalog.pg_inherits inh
                  JOIN pg_catalog.pg_class p ON p.oid = inh.inhparent
                  WHERE inh.inhrelid = t.oid
                    AND p.relkind IN ('r', 'p', 'f')
              )
            ORDER BY t.relname, ix_cls.relname, pos
            """,
            (schema_name,),
        )
        idx_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for relname, iname, is_uniq, attname, _pos in cur.fetchall():
            tkey = _norm(relname)
            if tkey not in wanted:
                continue
            key = (tkey, str(iname))
            ent = idx_map.setdefault(
                key,
                {
                    "index_name": str(iname),
                    "index_type": "UniqueKey" if is_uniq else "NonUniqueKey",
                    "columns": [],
                    "is_unique": bool(is_uniq),
                },
            )
            ent["columns"].append(str(attname))
        for (tkey, _iname), ent in idx_map.items():
            out["indexes_by_table"].setdefault(tkey, []).append(ent)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass

    # 3. Physical foreign keys
    try:
        cur.execute(
            """
            SELECT con.conname,
                   pn.nspname AS parent_schema, pc.relname AS parent_table,
                   cn.nspname AS child_schema, cc.relname AS child_table,
                   pa.attname AS parent_col, ca.attname AS child_col,
                   ord.nr AS pos
            FROM pg_catalog.pg_constraint con
            JOIN pg_catalog.pg_class cc ON cc.oid = con.conrelid
            JOIN pg_catalog.pg_namespace cn ON cn.oid = cc.relnamespace
            JOIN pg_catalog.pg_class pc ON pc.oid = con.confrelid
            JOIN pg_catalog.pg_namespace pn ON pn.oid = pc.relnamespace
            JOIN LATERAL unnest(con.conkey, con.confkey) WITH ORDINALITY AS ord(c_att, p_att, nr) ON TRUE
            JOIN pg_catalog.pg_attribute ca ON ca.attrelid = con.conrelid AND ca.attnum = ord.c_att
            JOIN pg_catalog.pg_attribute pa ON pa.attrelid = con.confrelid AND pa.attnum = ord.p_att
            WHERE LOWER(cn.nspname) = LOWER(%s) AND con.contype = 'f'
              AND NOT EXISTS (
                  SELECT 1
                  FROM pg_catalog.pg_inherits inh
                  JOIN pg_catalog.pg_class p ON p.oid = inh.inhparent
                  WHERE inh.inhrelid = cc.oid
                    AND p.relkind IN ('r', 'p', 'f')
              )
            ORDER BY cc.relname, con.conname, ord.nr
            """,
            (schema_name,),
        )
        fk_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for conname, psch, ptbl, csch, ctbl, pcol, ccol, _pos in cur.fetchall():
            if _norm(ctbl) not in wanted and _norm(ptbl) not in wanted:
                continue
            key = (_norm(ctbl), str(conname))
            ent = fk_map.setdefault(
                key,
                {
                    "relation_name": str(conname),
                    "parent_schema": str(psch),
                    "parent_table": str(ptbl),
                    "parent_key": f"{ptbl}_pkey",
                    "parent_key_type": "PrimaryKey",
                    "parent_cols": [],
                    "child_schema": str(csch),
                    "child_table": str(ctbl),
                    "child_key_name": str(conname),
                    "child_cols": [],
                    "cardinality": "1:N",
                    "assoc_type": "NonIdentifying",
                    "relation_type": "NonIdentifying",
                    "source_type": "PHYSICAL",
                },
            )
            ent["parent_cols"].append(str(pcol))
            ent["child_cols"].append(str(ccol))
        for ent in fk_map.values():
            ent["parent_key_members"] = ",".join(ent.pop("parent_cols"))
            ent["child_key_members"] = ",".join(ent.pop("child_cols"))
            out["foreign_keys"].append(ent)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass


def _probe_mysql_constraints(
    conn: Any, schema_name: str, wanted: Set[str], out: Dict[str, Any]
) -> None:
    cur = conn.cursor()
    cur.execute(
        """
        SELECT TABLE_NAME, INDEX_NAME, NON_UNIQUE, COLUMN_NAME, SEQ_IN_INDEX
        FROM information_schema.STATISTICS
        WHERE LOWER(TABLE_SCHEMA) = LOWER(%s)
        ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX
        """,
        (schema_name,),
    )
    idx_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for tname, iname, non_uniq, col_name, _seq in cur.fetchall():
        tkey = _norm(tname)
        if tkey not in wanted:
            continue
        if str(iname).upper() == "PRIMARY":
            ent = out["pk_by_table"].setdefault(tkey, {"name": f"{tname}_pkey", "columns": []})
            ent["columns"].append(str(col_name))
        else:
            is_u = not bool(non_uniq)
            ent = idx_map.setdefault(
                (tkey, str(iname)),
                {
                    "index_name": str(iname),
                    "index_type": "UniqueKey" if is_u else "NonUniqueKey",
                    "columns": [],
                    "is_unique": is_u,
                },
            )
            ent["columns"].append(str(col_name))
    for (tkey, _), ent in idx_map.items():
        out["indexes_by_table"].setdefault(tkey, []).append(ent)

    cur.execute(
        """
        SELECT CONSTRAINT_NAME, TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME,
               REFERENCED_TABLE_SCHEMA, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME, ORDINAL_POSITION
        FROM information_schema.KEY_COLUMN_USAGE
        WHERE LOWER(TABLE_SCHEMA) = LOWER(%s)
          AND REFERENCED_TABLE_NAME IS NOT NULL
        ORDER BY TABLE_NAME, CONSTRAINT_NAME, ORDINAL_POSITION
        """,
        (schema_name,),
    )
    fk_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for cname, csch, ctbl, ccol, psch, ptbl, pcol, _pos in cur.fetchall():
        if _norm(ctbl) not in wanted and _norm(ptbl) not in wanted:
            continue
        ent = fk_map.setdefault(
            (_norm(ctbl), str(cname)),
            {
                "relation_name": str(cname),
                "parent_schema": str(psch or schema_name),
                "parent_table": str(ptbl),
                "parent_key": f"{ptbl}_pkey",
                "parent_key_type": "PrimaryKey",
                "parent_cols": [],
                "child_schema": str(csch or schema_name),
                "child_table": str(ctbl),
                "child_key_name": str(cname),
                "child_cols": [],
                "cardinality": "1:N",
                "assoc_type": "NonIdentifying",
                "relation_type": "NonIdentifying",
                "source_type": "PHYSICAL",
            },
        )
        ent["parent_cols"].append(str(pcol))
        ent["child_cols"].append(str(ccol))
    for ent in fk_map.values():
        ent["parent_key_members"] = ",".join(ent.pop("parent_cols"))
        ent["child_key_members"] = ",".join(ent.pop("child_cols"))
        out["foreign_keys"].append(ent)


def load_standard_bindings_for_schema(
    ctx: Any,
    connection_id: str,
    schema_name: str,
    table_names: List[str],
) -> Dict[str, Any]:
    """融合模块2（落标绑定优先）与模块3（跨环境对比兜底）的标准绑定及标准字典详情.

    返回:
      {
        "bindings": { table_lower: { col_lower: { "std_code", "bind_origin", "std_item", "cross_comment" } } },
        "table_comments_from_cross": { table_lower: str },
      }
    """
    sch_low = _norm(schema_name)
    wanted = {_norm(t) for t in table_names if _norm(t)}
    bindings: Dict[str, Dict[str, Dict[str, Any]]] = {}
    table_comments_from_cross: Dict[str, str] = {}
    all_std_codes: Set[str] = set()

    # 1. Module 2: field_standard_bindings (priority)
    if hasattr(ctx.standard_catalog, "get_tables_field_bindings_batch") and wanted:
        try:
            raw_map = ctx.standard_catalog.get_tables_field_bindings_batch(
                connection_id, [(schema_name, t) for t in table_names]
            )
            for (_s_low, t_low), col_map in (raw_map or {}).items():
                for c_low, rec in (col_map or {}).items():
                    code = str(rec.get("std_code") or "").strip()
                    if not code or code == "/":
                        continue
                    bindings.setdefault(_norm(t_low), {})[_norm(c_low)] = {
                        "std_code": code,
                        "bind_origin": "MODULE2",
                        "compliance_status": str(rec.get("compliance_status") or ""),
                        "cross_comment": "",
                    }
                    all_std_codes.add(code)
        except Exception:
            pass
    else:
        try:
            with ctx.store.module_db(scope="workspace") as conn:
                if _sqlite_table_exists(conn, "field_standard_bindings"):
                    rows = conn.execute(
                        """
                        SELECT schema_name, table_name, column_name, std_code, compliance_status
                        FROM field_standard_bindings
                        WHERE connection_id = ? AND LOWER(schema_name) = ?
                        """,
                        (connection_id, sch_low),
                    ).fetchall()
                    for r in rows:
                        t_low = _norm(r["table_name"])
                        if wanted and t_low not in wanted:
                            continue
                        code = str(r["std_code"] or "").strip()
                        if not code or code == "/":
                            continue
                        bindings.setdefault(t_low, {})[_norm(r["column_name"])] = {
                            "std_code": code,
                            "bind_origin": "MODULE2",
                            "compliance_status": str(r["compliance_status"] or ""),
                            "cross_comment": "",
                        }
                        all_std_codes.add(code)
        except Exception:
            pass

    # 2. Module 3: cross_table_bindings + cross_column_bindings (fallback)
    cross_tables: List[Dict[str, Any]] = []
    cross_cols_by_key: Dict[str, List[Dict[str, Any]]] = {}
    if hasattr(ctx.store, "list_cross_tables") and hasattr(ctx.store, "list_cross_columns"):
        try:
            cross_tables = list(ctx.store.list_cross_tables() or [])
            for col_r in ctx.store.list_cross_columns() or []:
                cross_cols_by_key.setdefault(str(col_r.get("std_table_key") or ""), []).append(col_r)
        except Exception:
            cross_tables = []
    else:
        try:
            with ctx.store.module_db(scope="workspace") as conn:
                if _sqlite_table_exists(conn, "cross_table_bindings") and _sqlite_table_exists(
                    conn, "cross_column_bindings"
                ):
                    cross_tables = [
                        dict(r) for r in conn.execute("SELECT * FROM cross_table_bindings").fetchall()
                    ]
                    for r in conn.execute("SELECT * FROM cross_column_bindings").fetchall():
                        d = dict(r)
                        cross_cols_by_key.setdefault(str(d.get("std_table_key") or ""), []).append(d)
        except Exception:
            pass

    if cross_tables:
        cross_src_conn = str(ctx.store.get_meta("cross_source_connection_id", "") or "").strip()
        cross_tgt_conn = str(ctx.store.get_meta("cross_target_connection_id", "") or "").strip()
        prefer_side = ""
        if cross_tgt_conn and cross_tgt_conn == connection_id:
            prefer_side = "target"
        elif cross_src_conn and cross_src_conn == connection_id:
            prefer_side = "source"

        for tb in cross_tables:
            tkey = str(tb.get("std_table_key") or "")
            sides: List[Tuple[str, str, str]] = []
            if prefer_side == "target":
                sides = [("target", _norm(tb.get("target_schema")), _norm(tb.get("target_table")))]
            elif prefer_side == "source":
                sides = [("source", _norm(tb.get("source_schema")), _norm(tb.get("source_table")))]
            else:
                sides = [
                    ("target", _norm(tb.get("target_schema")), _norm(tb.get("target_table"))),
                    ("source", _norm(tb.get("source_schema")), _norm(tb.get("source_table"))),
                ]
            matched_side = ""
            matched_tbl = ""
            for side_name, s_sch, s_tbl in sides:
                if not s_tbl:
                    continue
                if wanted and s_tbl not in wanted:
                    continue
                if s_sch and s_sch != sch_low:
                    continue
                matched_side = side_name
                matched_tbl = s_tbl
                break
            if not matched_tbl:
                continue

            if tb.get("std_table_comment"):
                table_comments_from_cross.setdefault(matched_tbl, str(tb["std_table_comment"]).strip())

            for cr in cross_cols_by_key.get(tkey, []):
                if matched_side == "source":
                    col_name = _norm(cr.get("bound_source_col") or cr.get("orig_col_name") or cr.get("std_col_name"))
                    std_code = str(cr.get("source_std_code") or cr.get("target_std_code") or "").strip()
                else:
                    col_name = _norm(cr.get("bound_target_col") or cr.get("std_col_name"))
                    std_code = str(cr.get("target_std_code") or cr.get("source_std_code") or "").strip()
                if not col_name or not std_code or std_code == "/":
                    continue
                t_binds = bindings.setdefault(matched_tbl, {})
                if col_name not in t_binds:
                    t_binds[col_name] = {
                        "std_code": std_code,
                        "bind_origin": "MODULE3",
                        "compliance_status": "",
                        "cross_comment": str(cr.get("std_col_comment") or cr.get("orig_col_comment") or "").strip(),
                    }
                    all_std_codes.add(std_code)

    # 3. Lookup standard_dictionary details
    std_items: Dict[str, Dict[str, Any]] = {}
    if all_std_codes:
        if hasattr(ctx.standard_catalog, "get_items_by_codes"):
            try:
                std_items = ctx.standard_catalog.get_items_by_codes(all_std_codes) or {}
            except Exception:
                std_items = {}
        if not std_items:
            try:
                with ctx.store.module_db(scope="workspace") as conn:
                    if _sqlite_table_exists(conn, "standard_dictionary"):
                        code_list = list(all_std_codes)
                        for i in range(0, len(code_list), 200):
                            chunk = code_list[i : i + 200]
                            placeholders = ",".join("?" for _ in chunk)
                            rows = conn.execute(
                                f"SELECT * FROM standard_dictionary WHERE std_code IN ({placeholders})",
                                chunk,
                            ).fetchall()
                            for r in rows:
                                d = dict(r)
                                std_items[str(d["std_code"])] = d
            except Exception:
                pass

    for t_binds in bindings.values():
        for rec in t_binds.values():
            rec["std_item"] = std_items.get(rec["std_code"]) or {}

    return {
        "bindings": bindings,
        "table_comments_from_cross": table_comments_from_cross,
    }
