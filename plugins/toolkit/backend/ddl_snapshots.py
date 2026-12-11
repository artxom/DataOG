"""工作区级 DDL 快照仓与多格式导入导出服务 (scope='workspace') (ddl_snapshots.py).

支持：
- 团队共享工作区持久化 (`plg_toolkit_ddl_snapshots`，零密码零密钥，随 `.dataog.db` 流转)；
- 多格式无损导出：`.sql` 完整脚本 / `.csv` (100% 兼容 `rdam.ddl_sync_meta` 表结构) / `.json` 结构化包；
- 多格式智能导入解析：自动识别 JSON 快照包、`rdam.ddl_sync_meta` CSV 与原始 `.sql` DDL 脚本。
"""

from __future__ import annotations

import csv
import datetime
import io
import json
import re
import sys
import uuid
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .ddl_sanitizer import (
    classify_ddl_statement,
    extract_ddl_column_names,
    extract_schema_from_set_search_path,
    extract_table_target_from_statement,
    split_sql_statements,
)

DDL_SNAPSHOTS_TABLE = "plg_toolkit_ddl_snapshots"
MAX_IMPORT_BYTES = 20 * 1024 * 1024  # 20 MB


def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _safe_filename(name: str, fallback: str = "ddl_snapshot") -> str:
    clean = re.sub(r"[^a-zA-Z0-9_\-\u4e00-\u9fff]+", "_", str(name or "").strip()).strip("_")
    return clean[:64] if clean else fallback


def normalize_ddl_item(raw: Dict[str, Any], *, default_schema: str = "public") -> Optional[Dict[str, Any]]:
    """规范化单表 DDL 记录字典."""
    if not isinstance(raw, dict):
        return None
    ddl_content = str(raw.get("ddl_content") or raw.get("ddl") or "").strip()
    schema_name = str(raw.get("schema_name") or raw.get("schema") or "").strip()
    table_name = str(raw.get("table_name") or raw.get("table") or "").strip()
    if (not table_name) and ddl_content:
        active_sch = schema_name or default_schema
        for st in split_sql_statements(ddl_content):
            st_kind = classify_ddl_statement(st)
            if st_kind == "SET_SEARCH_PATH":
                parsed_sp = extract_schema_from_set_search_path(st)
                if parsed_sp:
                    active_sch = parsed_sp
                continue
            if st_kind == "CREATE_TABLE":
                s_ext, t_ext = extract_table_target_from_statement(st, default_schema=active_sch)
                if t_ext:
                    schema_name = schema_name or s_ext
                    table_name = t_ext
                    break
    if not table_name or not ddl_content:
        return None
    if not schema_name:
        schema_name = default_schema

    col_count = raw.get("col_count")
    try:
        col_cnt_int = int(col_count) if col_count is not None and str(col_count).strip() != "" else len(extract_ddl_column_names(ddl_content))
    except Exception:
        col_cnt_int = len(extract_ddl_column_names(ddl_content))

    stmts = split_sql_statements(ddl_content)
    has_fk = bool(raw.get("has_fk")) or any(classify_ddl_statement(s) == "FOREIGN_KEY" for s in stmts)
    part_type = str(raw.get("part_type") or "").strip()
    is_partitioned = bool(raw.get("is_partitioned")) or ("分区" in part_type) or any(
        classify_ddl_statement(s) == "PARTITION_OF" for s in stmts
    )
    if not part_type:
        part_type = "分区表" if is_partitioned else "普通表"

    return {
        "schema_name": schema_name,
        "table_name": table_name,
        "col_count": max(0, col_cnt_int),
        "storage_type": str(raw.get("storage_type") or "行存(HEAP)").strip() or "行存(HEAP)",
        "dist_type": str(raw.get("dist_type") or "NONE").strip() or "NONE",
        "part_type": part_type,
        "ddl_content": ddl_content,
        "export_time": str(raw.get("export_time") or _now_str()).strip(),
        "has_fk": has_fk,
        "is_partitioned": is_partitioned,
    }


def parse_imported_bundle(
    raw_text: str,
    *,
    filename: str = "",
    default_schema: str = "public",
) -> Dict[str, Any]:
    """智能解析导入的 JSON 快照包 / rdam.ddl_sync_meta CSV / 原始 .sql 脚本."""
    text = str(raw_text or "")
    if not text.strip():
        raise ValueError("导入内容不能为空")
    if len(text.encode("utf-8")) > MAX_IMPORT_BYTES:
        raise ValueError("导入文件超过 20MB 安全上限，请拆分后分批导入")

    # 剥离 UTF-8 BOM
    clean_text = text.lstrip("\ufeff").strip()
    low_name = str(filename or "").strip().lower()

    # 1. 优先尝试 JSON
    if low_name.endswith(".json") or clean_text.startswith("{") or clean_text.startswith("["):
        try:
            obj = json.loads(clean_text)
            raw_list: Sequence[Any]
            source_db_type = ""
            source_env_label = ""
            snap_name = ""
            if isinstance(obj, dict):
                raw_list = obj.get("items") or obj.get("tables") or []
                source_db_type = str(obj.get("source_db_type") or obj.get("db_type") or "")
                source_env_label = str(obj.get("source_env_label") or obj.get("env_name") or "")
                snap_name = str(obj.get("name") or "")
            elif isinstance(obj, list):
                raw_list = obj
            else:
                raw_list = []

            items: List[Dict[str, Any]] = []
            for row in raw_list:
                norm = normalize_ddl_item(row, default_schema=default_schema)
                if norm:
                    items.append(norm)
            if items:
                return {
                    "format": "json",
                    "name": snap_name,
                    "source_db_type": source_db_type,
                    "source_env_label": source_env_label,
                    "items": items,
                }
        except json.JSONDecodeError:
            if low_name.endswith(".json"):
                raise ValueError("JSON 快照文件格式无效，请检查语法")

    # 2. 尝试 rdam.ddl_sync_meta CSV 格式
    first_line = clean_text.splitlines()[0].lower() if clean_text.splitlines() else ""
    looks_csv = low_name.endswith(".csv") or (
        "ddl_content" in first_line and ("table_name" in first_line or "schema_name" in first_line)
    )
    if looks_csv:
        try:
            csv.field_size_limit(min(sys.maxsize, MAX_IMPORT_BYTES))
        except Exception:
            pass
        reader = csv.DictReader(io.StringIO(clean_text))
        items = []
        for row in reader:
            if not row:
                continue
            low_row = {str(k or "").strip().lower(): v for k, v in row.items()}
            norm = normalize_ddl_item(low_row, default_schema=default_schema)
            if norm:
                items.append(norm)
        if items:
            return {
                "format": "csv",
                "name": "",
                "source_db_type": "",
                "source_env_label": "CSV 导入 (ddl_sync_meta)",
                "items": items,
            }
        if low_name.endswith(".csv"):
            raise ValueError("CSV 文件中未解析到有效的 schema_name / table_name / ddl_content 记录")

    # 3. 原始 SQL DDL 脚本：按表归组 CREATE TABLE / PARTITION OF / INDEX / COMMENT / FK
    stmts = split_sql_statements(clean_text)
    grouped: Dict[Tuple[str, str], List[str]] = {}
    order: List[Tuple[str, str]] = []
    part_to_parent: Dict[Tuple[str, str], Tuple[str, str]] = {}
    last_key: Optional[Tuple[str, str]] = None
    active_schema = str(default_schema or "").strip() or "public"

    for st in stmts:
        kind = classify_ddl_statement(st)
        if kind == "EMPTY":
            continue
        if kind == "SET_SEARCH_PATH":
            parsed_sp = extract_schema_from_set_search_path(st)
            if parsed_sp:
                active_schema = parsed_sp
            continue
        if kind == "PARTITION_OF":
            # 归并到其父分区表（如果父表已存在）
            m_par = re.search(
                r'\bPARTITION\s+OF\s+("(?:[^"]|"")+"|[a-zA-Z_][a-zA-Z0-9_$]*)(?:\s*\.\s*("(?:[^"]|"")+"|[a-zA-Z_][a-zA-Z0-9_$]*))?',
                st,
                re.IGNORECASE,
            )
            child_s, child_t = extract_table_target_from_statement(st, default_schema=active_schema)
            parent_key: Optional[Tuple[str, str]] = None
            if m_par:
                if m_par.group(2):
                    ps, pt = m_par.group(1).strip('"'), m_par.group(2).strip('"')
                else:
                    ps, pt = active_schema, m_par.group(1).strip('"')
                cand_pk = (ps.lower(), pt.lower())
                parent_key = part_to_parent.get(cand_pk, cand_pk)
            if parent_key and parent_key in grouped:
                grouped[parent_key].append(st)
                if child_t:
                    part_to_parent[(child_s.lower(), child_t.lower())] = parent_key
                continue

        sch, tbl = extract_table_target_from_statement(st, default_schema=active_schema)
        if tbl:
            key = (sch.lower(), tbl.lower())
            if key in part_to_parent and part_to_parent[key] in grouped:
                grouped[part_to_parent[key]].append(st)
                continue
            if key not in grouped:
                grouped[key] = []
                order.append((sch, tbl))
            grouped[key].append(st)
            if kind == "CREATE_TABLE":
                last_key = key
        elif last_key and last_key in grouped:
            grouped[last_key].append(st)

    items = []
    for sch, tbl in order:
        key = (sch.lower(), tbl.lower())
        tbl_stmts = grouped.get(key) or []
        if not tbl_stmts:
            continue
        combined_ddl = ";\n".join(tbl_stmts) + ";\n"
        norm = normalize_ddl_item(
            {
                "schema_name": sch,
                "table_name": tbl,
                "ddl_content": combined_ddl,
            },
            default_schema=default_schema,
        )
        if norm:
            items.append(norm)

    if not items:
        raise ValueError("未从导入内容中识别到有效的建表 DDL（支持 JSON / rdam.ddl_sync_meta CSV / .sql 脚本）")

    return {
        "format": "sql",
        "name": "",
        "source_db_type": "",
        "source_env_label": "SQL 脚本导入",
        "items": items,
    }


class DdlSnapshotService:
    """工作区级 DDL 快照持久化服务（零密钥、随 .dataog.db 共享）."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self.ensure_schema(store)

    @staticmethod
    def ensure_schema(store: Any) -> None:
        store.register_table_schema(
            DDL_SNAPSHOTS_TABLE,
            f"""
            CREATE TABLE IF NOT EXISTS {DDL_SNAPSHOTS_TABLE} (
                snapshot_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                source_connection_id TEXT NOT NULL DEFAULT '',
                source_connection_name TEXT NOT NULL DEFAULT '',
                source_db_type TEXT NOT NULL DEFAULT '',
                source_env_label TEXT NOT NULL DEFAULT '',
                table_count INTEGER NOT NULL DEFAULT 0,
                items_json TEXT NOT NULL DEFAULT '[]',
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_plg_toolkit_ddl_snaps_updated
                ON {DDL_SNAPSHOTS_TABLE}(updated_at DESC);
            """,
            [
                ("source_connection_id", "TEXT NOT NULL DEFAULT ''"),
                ("source_connection_name", "TEXT NOT NULL DEFAULT ''"),
                ("source_db_type", "TEXT NOT NULL DEFAULT ''"),
                ("source_env_label", "TEXT NOT NULL DEFAULT ''"),
                ("table_count", "INTEGER NOT NULL DEFAULT 0"),
                ("items_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("notes", "TEXT NOT NULL DEFAULT ''"),
                ("created_at", "TEXT NOT NULL DEFAULT ''"),
                ("updated_at", "TEXT NOT NULL DEFAULT ''"),
            ],
            scope="workspace",
        )

    @staticmethod
    def _hydrate_summary(row: Dict[str, Any], *, include_items: bool = False) -> Dict[str, Any]:
        out = {
            "snapshot_id": str(row.get("snapshot_id") or ""),
            "name": str(row.get("name") or ""),
            "source_connection_id": str(row.get("source_connection_id") or ""),
            "source_connection_name": str(row.get("source_connection_name") or ""),
            "source_db_type": str(row.get("source_db_type") or ""),
            "source_env_label": str(row.get("source_env_label") or ""),
            "table_count": int(row.get("table_count") or 0),
            "notes": str(row.get("notes") or ""),
            "created_at": str(row.get("created_at") or ""),
            "updated_at": str(row.get("updated_at") or ""),
        }
        try:
            items = json.loads(row.get("items_json") or "[]")
            if not isinstance(items, list):
                items = []
        except Exception:
            items = []
        out["table_preview"] = [
            f"{it.get('schema_name')}.{it.get('table_name')}" if it.get("schema_name") else str(it.get("table_name") or "")
            for it in items[:4]
        ]
        if include_items:
            out["items"] = items
        return out

    def list_snapshots(self, limit: int = 50) -> List[Dict[str, Any]]:
        cap = max(1, min(200, int(limit or 50)))
        with self.store.module_db(scope="workspace") as conn:
            rows = conn.execute(
                f"SELECT * FROM {DDL_SNAPSHOTS_TABLE} ORDER BY updated_at DESC, snapshot_id DESC LIMIT ?",
                (cap,),
            ).fetchall()
        return [self._hydrate_summary(dict(r), include_items=False) for r in rows]

    def get_snapshot(self, snapshot_id: str) -> Dict[str, Any]:
        sid = str(snapshot_id or "").strip()
        with self.store.module_db(scope="workspace") as conn:
            row = conn.execute(
                f"SELECT * FROM {DDL_SNAPSHOTS_TABLE} WHERE snapshot_id = ?",
                (sid,),
            ).fetchone()
        if not row:
            raise ValueError(f"DDL 快照不存在: {sid}")
        return self._hydrate_summary(dict(row), include_items=True)

    def save_snapshot(
        self,
        *,
        name: str,
        items: Sequence[Dict[str, Any]],
        source_connection_id: str = "",
        source_connection_name: str = "",
        source_db_type: str = "",
        source_env_label: str = "",
        notes: str = "",
        snapshot_id: str = "",
    ) -> Dict[str, Any]:
        clean_name = str(name or "").strip() or f"DDL快照_{datetime.datetime.now().strftime('%m%d_%H%M')}"
        norm_items: List[Dict[str, Any]] = []
        for it in items or ():
            norm = normalize_ddl_item(it)
            if norm:
                norm_items.append(norm)
        if not norm_items:
            raise ValueError("快照至少需要包含一张有效表的 DDL 定义")

        now = _now_str()
        sid = str(snapshot_id or "").strip() or f"SNP-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        items_json = json.dumps(norm_items, ensure_ascii=False)

        with self.store.module_db(scope="workspace") as conn:
            exists = conn.execute(
                f"SELECT created_at FROM {DDL_SNAPSHOTS_TABLE} WHERE snapshot_id = ?",
                (sid,),
            ).fetchone()
            if exists:
                conn.execute(
                    f"""
                    UPDATE {DDL_SNAPSHOTS_TABLE}
                    SET name = ?, source_connection_id = ?, source_connection_name = ?,
                        source_db_type = ?, source_env_label = ?, table_count = ?,
                        items_json = ?, notes = ?, updated_at = ?
                    WHERE snapshot_id = ?
                    """,
                    (
                        clean_name,
                        str(source_connection_id or ""),
                        str(source_connection_name or ""),
                        str(source_db_type or ""),
                        str(source_env_label or ""),
                        len(norm_items),
                        items_json,
                        str(notes or ""),
                        now,
                        sid,
                    ),
                )
            else:
                conn.execute(
                    f"""
                    INSERT INTO {DDL_SNAPSHOTS_TABLE} (
                        snapshot_id, name, source_connection_id, source_connection_name,
                        source_db_type, source_env_label, table_count, items_json,
                        notes, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sid,
                        clean_name,
                        str(source_connection_id or ""),
                        str(source_connection_name or ""),
                        str(source_db_type or ""),
                        str(source_env_label or ""),
                        len(norm_items),
                        items_json,
                        str(notes or ""),
                        now,
                        now,
                    ),
                )
        return self.get_snapshot(sid)

    def delete_snapshot(self, snapshot_id: str) -> bool:
        sid = str(snapshot_id or "").strip()
        with self.store.module_db(scope="workspace") as conn:
            cur = conn.execute(f"DELETE FROM {DDL_SNAPSHOTS_TABLE} WHERE snapshot_id = ?", (sid,))
            return int(cur.rowcount or 0) > 0

    def export_snapshot(self, snapshot_id: str, fmt: str = "sql") -> Tuple[bytes, str, str]:
        """导出快照为 .sql / .csv (rdam.ddl_sync_meta 兼容) / .json."""
        snap = self.get_snapshot(snapshot_id)
        items: List[Dict[str, Any]] = snap.get("items") or []
        norm_fmt = str(fmt or "sql").strip().lower()
        base = _safe_filename(snap.get("name") or snapshot_id, fallback=snapshot_id)

        if norm_fmt == "json":
            payload = {
                "format": "DataOG-DDL-Snapshot",
                "format_version": 1,
                "snapshot_id": snap["snapshot_id"],
                "name": snap["name"],
                "source_connection_name": snap["source_connection_name"],
                "source_db_type": snap["source_db_type"],
                "source_env_label": snap["source_env_label"],
                "exported_at": _now_str(),
                "table_count": len(items),
                "items": items,
            }
            return (
                json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
                f"{base}.json",
                "application/json; charset=utf-8",
            )

        if norm_fmt == "csv":
            # 100% 兼容 rdam.ddl_sync_meta 表结构，不破坏 -- 开头的 SQL 内容
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(
                [
                    "schema_name",
                    "table_name",
                    "col_count",
                    "storage_type",
                    "dist_type",
                    "part_type",
                    "ddl_content",
                    "export_time",
                ]
            )
            for it in items:
                writer.writerow(
                    [
                        it.get("schema_name", ""),
                        it.get("table_name", ""),
                        it.get("col_count", 0),
                        it.get("storage_type", ""),
                        it.get("dist_type", ""),
                        it.get("part_type", ""),
                        it.get("ddl_content", ""),
                        it.get("export_time", ""),
                    ]
                )
            return (
                buf.getvalue().encode("utf-8-sig"),
                f"{base}_ddl_sync_meta.csv",
                "text/csv; charset=utf-8",
            )

        if norm_fmt == "sql":
            lines: List[str] = [
                "-- =============================================================================",
                f"-- Data.O.G DDL Snapshot: {snap['name']} ({snap['snapshot_id']})",
                f"-- Source: {snap['source_connection_name'] or '-'} | Env: {snap['source_env_label'] or snap['source_db_type'] or '-'}",
                f"-- Tables: {len(items)} | Exported: {_now_str()}",
                "-- =============================================================================",
                "",
            ]
            for it in items:
                fq = f"{it['schema_name']}.{it['table_name']}" if it.get("schema_name") else it.get("table_name", "")
                lines.append(
                    f"-- >>> TABLE: {fq} | cols={it.get('col_count', 0)} | "
                    f"{it.get('storage_type', '-')} | {it.get('dist_type', '-')} | {it.get('part_type', '-')}"
                )
                ddl = str(it.get("ddl_content") or "").strip()
                if ddl and not ddl.endswith(";"):
                    ddl += ";"
                lines.append(ddl)
                lines.append("")
            return "\n".join(lines).encode("utf-8"), f"{base}.sql", "text/sql; charset=utf-8"

        raise ValueError(f"不支持的 DDL 快照导出格式: {fmt}（可选 sql / csv / json）")
