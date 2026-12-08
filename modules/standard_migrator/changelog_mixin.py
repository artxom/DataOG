"""单库落标贯标模块 — 共享工作区变更日志、Checkpoint 还原点与物理回滚混入类."""

from __future__ import annotations

import datetime
import json
import re
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from core.dws_engine import DWSMigratorEngine
from core.platform.dialects import (
    analyze_item_changes,
    classify_migration_risk,
    clean_identifier_input,
    normalize_dws_type,
    policy_distinguishes_national_char,
)
from core.platform.import_progress import ProgressCallback, noop_progress
from modules.standard_migrator.changelog_excel import (
    ALL_SHEET_KEYS,
    build_changelog_workbook_bytes,
    strategy_cn,
)

MIGRATION_CHANGE_LOGS_DDL = """
CREATE TABLE IF NOT EXISTS migration_change_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    change_uid TEXT NOT NULL UNIQUE,
    batch_id TEXT NOT NULL DEFAULT '',
    execution_group_id TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL DEFAULT 'MIGRATION',
    status TEXT NOT NULL DEFAULT 'APPLIED',
    connection_id TEXT NOT NULL DEFAULT '',
    connection_name TEXT NOT NULL DEFAULT '',
    db_type TEXT NOT NULL DEFAULT '',
    schema_name TEXT NOT NULL DEFAULT 'public',
    table_name TEXT NOT NULL DEFAULT '',
    source_item_id INTEGER NOT NULL DEFAULT 0,
    ordinal_position INTEGER NOT NULL DEFAULT 0,
    std_code TEXT NOT NULL DEFAULT '',
    before_col_name TEXT NOT NULL DEFAULT '',
    before_col_type TEXT NOT NULL DEFAULT '',
    before_col_comment TEXT NOT NULL DEFAULT '',
    after_col_name TEXT NOT NULL DEFAULT '',
    after_col_type TEXT NOT NULL DEFAULT '',
    after_col_comment TEXT NOT NULL DEFAULT '',
    name_changed INTEGER NOT NULL DEFAULT 0,
    type_changed INTEGER NOT NULL DEFAULT 0,
    comment_changed INTEGER NOT NULL DEFAULT 0,
    risk_level TEXT NOT NULL DEFAULT 'L4',
    risk_rank INTEGER NOT NULL DEFAULT 4,
    risk_code TEXT NOT NULL DEFAULT 'SAFE_CHANGE',
    risk_label TEXT NOT NULL DEFAULT '',
    risk_factors_json TEXT NOT NULL DEFAULT '[]',
    is_lossy INTEGER NOT NULL DEFAULT 0,
    strategy TEXT NOT NULL DEFAULT 'DIRECT_ALTER',
    backup_table_name TEXT NOT NULL DEFAULT '',
    forward_sql TEXT NOT NULL DEFAULT '',
    rollback_sql TEXT NOT NULL DEFAULT '',
    rollback_of_change_id INTEGER NOT NULL DEFAULT 0,
    rolled_back_by_id INTEGER NOT NULL DEFAULT 0,
    rolled_back_at TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_mcl_conn_table
    ON migration_change_logs (connection_id, schema_name, table_name, id DESC);
CREATE INDEX IF NOT EXISTS idx_mcl_status
    ON migration_change_logs (event_type, status, id DESC);
CREATE INDEX IF NOT EXISTS idx_mcl_group
    ON migration_change_logs (execution_group_id);
"""

MIGRATION_CHANGE_LOGS_COLUMNS: List[Tuple[str, str]] = [
    ("change_uid", "TEXT NOT NULL DEFAULT ''"),
    ("batch_id", "TEXT NOT NULL DEFAULT ''"),
    ("execution_group_id", "TEXT NOT NULL DEFAULT ''"),
    ("event_type", "TEXT NOT NULL DEFAULT 'MIGRATION'"),
    ("status", "TEXT NOT NULL DEFAULT 'APPLIED'"),
    ("connection_id", "TEXT NOT NULL DEFAULT ''"),
    ("connection_name", "TEXT NOT NULL DEFAULT ''"),
    ("db_type", "TEXT NOT NULL DEFAULT ''"),
    ("schema_name", "TEXT NOT NULL DEFAULT 'public'"),
    ("table_name", "TEXT NOT NULL DEFAULT ''"),
    ("source_item_id", "INTEGER NOT NULL DEFAULT 0"),
    ("ordinal_position", "INTEGER NOT NULL DEFAULT 0"),
    ("std_code", "TEXT NOT NULL DEFAULT ''"),
    ("before_col_name", "TEXT NOT NULL DEFAULT ''"),
    ("before_col_type", "TEXT NOT NULL DEFAULT ''"),
    ("before_col_comment", "TEXT NOT NULL DEFAULT ''"),
    ("after_col_name", "TEXT NOT NULL DEFAULT ''"),
    ("after_col_type", "TEXT NOT NULL DEFAULT ''"),
    ("after_col_comment", "TEXT NOT NULL DEFAULT ''"),
    ("name_changed", "INTEGER NOT NULL DEFAULT 0"),
    ("type_changed", "INTEGER NOT NULL DEFAULT 0"),
    ("comment_changed", "INTEGER NOT NULL DEFAULT 0"),
    ("risk_level", "TEXT NOT NULL DEFAULT 'L4'"),
    ("risk_rank", "INTEGER NOT NULL DEFAULT 4"),
    ("risk_code", "TEXT NOT NULL DEFAULT 'SAFE_CHANGE'"),
    ("risk_label", "TEXT NOT NULL DEFAULT ''"),
    ("risk_factors_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("is_lossy", "INTEGER NOT NULL DEFAULT 0"),
    ("strategy", "TEXT NOT NULL DEFAULT 'DIRECT_ALTER'"),
    ("backup_table_name", "TEXT NOT NULL DEFAULT ''"),
    ("forward_sql", "TEXT NOT NULL DEFAULT ''"),
    ("rollback_sql", "TEXT NOT NULL DEFAULT ''"),
    ("rollback_of_change_id", "INTEGER NOT NULL DEFAULT 0"),
    ("rolled_back_by_id", "INTEGER NOT NULL DEFAULT 0"),
    ("rolled_back_at", "TEXT NOT NULL DEFAULT ''"),
    ("note", "TEXT NOT NULL DEFAULT ''"),
    ("created_at", "TEXT NOT NULL DEFAULT ''"),
]

MIGRATION_CHECKPOINTS_DDL = """
CREATE TABLE IF NOT EXISTS migration_checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    checkpoint_uid TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    connection_id TEXT NOT NULL DEFAULT '',
    connection_name TEXT NOT NULL DEFAULT '',
    anchor_log_id INTEGER NOT NULL DEFAULT 0,
    auto_created INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_mcp_conn
    ON migration_checkpoints (connection_id, id DESC);
"""

MIGRATION_CHECKPOINTS_COLUMNS: List[Tuple[str, str]] = [
    ("checkpoint_uid", "TEXT NOT NULL DEFAULT ''"),
    ("name", "TEXT NOT NULL DEFAULT ''"),
    ("description", "TEXT NOT NULL DEFAULT ''"),
    ("connection_id", "TEXT NOT NULL DEFAULT ''"),
    ("connection_name", "TEXT NOT NULL DEFAULT ''"),
    ("anchor_log_id", "INTEGER NOT NULL DEFAULT 0"),
    ("auto_created", "INTEGER NOT NULL DEFAULT 0"),
    ("created_at", "TEXT NOT NULL DEFAULT ''"),
]


def ensure_migrator_changelog_tables(store: Any) -> None:
    """幂等注册 Layer 3 共享工作区变更日志与 Checkpoint 表."""
    store.register_table_schema(
        "migration_change_logs",
        MIGRATION_CHANGE_LOGS_DDL,
        MIGRATION_CHANGE_LOGS_COLUMNS,
        scope="workspace",
    )
    store.register_table_schema(
        "migration_checkpoints",
        MIGRATION_CHECKPOINTS_DDL,
        MIGRATION_CHECKPOINTS_COLUMNS,
        scope="workspace",
    )


def _now_ts() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_risk_factors(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw if str(x)]
    txt = str(raw or "").strip()
    if not txt:
        return []
    try:
        parsed = json.loads(txt)
        if isinstance(parsed, list):
            return [str(x) for x in parsed if str(x)]
    except Exception:
        pass
    return []


def _format_log_row(row: Any) -> Dict[str, Any]:
    d = dict(row)
    d["id"] = int(d.get("id") or 0)
    d["source_item_id"] = int(d.get("source_item_id") or 0)
    d["ordinal_position"] = int(d.get("ordinal_position") or 0)
    d["name_changed"] = bool(d.get("name_changed"))
    d["type_changed"] = bool(d.get("type_changed"))
    d["comment_changed"] = bool(d.get("comment_changed"))
    d["risk_rank"] = int(d.get("risk_rank") or 4)
    d["is_lossy"] = bool(d.get("is_lossy"))
    d["rollback_of_change_id"] = int(d.get("rollback_of_change_id") or 0)
    d["rolled_back_by_id"] = int(d.get("rolled_back_by_id") or 0)
    d["risk_factors"] = _parse_risk_factors(d.get("risk_factors_json"))
    return d


class _StandardChangelogMixin:
    """变更日志持久化、Checkpoint 还原点与 LIFO 一键回滚编排."""

    _changelog_write_lock = threading.Lock()

    def _ensure_changelog_tables(self) -> None:
        ensure_migrator_changelog_tables(self.ctx.store)

    def _preload_std_code_map(
        self, conn_ids: Sequence[str]
    ) -> Dict[Tuple[str, str, str, str], str]:
        cids = [str(c or "").strip() for c in conn_ids if str(c or "").strip()]
        if not cids:
            return {}
        result: Dict[Tuple[str, str, str, str], str] = {}
        ph = ",".join("?" for _ in cids)
        with self.ctx.store.module_db(scope="workspace") as conn:
            rows = conn.execute(
                f"""
                SELECT connection_id, schema_name, table_name, column_name, std_code
                FROM field_standard_bindings
                WHERE connection_id IN ({ph}) AND TRIM(COALESCE(std_code, '')) != ''
                """,
                tuple(cids),
            ).fetchall()
        for r in rows:
            cid = str(r["connection_id"] or "").strip()
            sch = (clean_identifier_input(str(r["schema_name"] or "")) or "public").lower()
            tbl = (clean_identifier_input(str(r["table_name"] or "")) or "").lower()
            col = (clean_identifier_input(str(r["column_name"] or "")) or "").lower()
            code = str(r["std_code"] or "").strip()
            if cid and tbl and col and code:
                result[(cid, sch, tbl, col)] = code
        return result

    def _resolve_std_code_for_event(
        self,
        std_code_map: Optional[Dict[Tuple[str, str, str, str], str]],
        conn_id: str,
        schema_name: str,
        table_name: str,
        before_col: str,
        after_col: str,
    ) -> str:
        if not std_code_map or not conn_id:
            return ""
        sch = (clean_identifier_input(schema_name) or "public").lower()
        tbl = (clean_identifier_input(table_name) or "").lower()
        for cname in (before_col, after_col):
            col = (clean_identifier_input(cname) or "").lower()
            if col and (conn_id, sch, tbl, col) in std_code_map:
                return std_code_map[(conn_id, sch, tbl, col)]
        return ""

    def _record_committed_change(
        self,
        event: Dict[str, Any],
        *,
        batch_id: str = "",
        conn_id: str = "",
        conn_name: str = "",
        db_type: str = "DWS",
        std_code_map: Optional[Dict[Tuple[str, str, str, str], str]] = None,
    ) -> Dict[str, Any]:
        self._ensure_changelog_tables()
        sch = str(event.get("schema_name") or "public")
        tbl = str(event.get("table_name") or "")
        before_name = str(event.get("before_col_name") or "")
        before_type = str(event.get("before_col_type") or "")
        before_comment = str(event.get("before_col_comment") or "")
        after_name = str(event.get("after_col_name") or before_name)
        after_type = str(event.get("after_col_type") or before_type)
        after_comment = str(event.get("after_col_comment") or "")

        synthetic_item = {
            "schema_name": sch,
            "table_name": tbl,
            "old_col_name": before_name,
            "old_col_type": before_type,
            "old_col_comment": before_comment,
            "new_col_name": after_name,
            "new_col_type": after_type,
            "new_col_comment": after_comment,
            "strategy": str(event.get("strategy") or "DIRECT_ALTER"),
            "table_orientation": str(event.get("table_orientation") or ""),
            "is_distribute_key": bool(event.get("is_distribute_key")),
        }
        changes = analyze_item_changes(synthetic_item)
        risk = classify_migration_risk(synthetic_item, dialect=db_type or "DWS")
        # 若原注释非空且被清空，或注释不同但 analyze_item_changes 因 new_comment=="" 未标记
        comment_changed = bool(changes["comment_changed"]) or (before_comment != after_comment)

        eff_cid = str(event.get("connection_id") or conn_id or "").strip()
        eff_cname = str(event.get("connection_name") or conn_name or "").strip()
        if not eff_cname and eff_cid:
            prof = self.ctx.connection_hub.get_profile(eff_cid)
            if prof:
                eff_cname = prof.name
                db_type = prof.db_type or db_type
        std_code = str(event.get("std_code") or "").strip() or self._resolve_std_code_for_event(
            std_code_map, eff_cid, sch, tbl, before_name, after_name
        )
        now = _now_ts()
        change_uid = f"chg_{uuid.uuid4().hex[:14]}"
        factors_json = json.dumps(risk.get("risk_factors") or [], ensure_ascii=False)

        with self._changelog_write_lock, self.ctx.store.module_db(scope="workspace") as conn:
            cur = conn.execute(
                """
                INSERT INTO migration_change_logs (
                    change_uid, batch_id, execution_group_id, event_type, status,
                    connection_id, connection_name, db_type, schema_name, table_name,
                    source_item_id, ordinal_position, std_code,
                    before_col_name, before_col_type, before_col_comment,
                    after_col_name, after_col_type, after_col_comment,
                    name_changed, type_changed, comment_changed,
                    risk_level, risk_rank, risk_code, risk_label, risk_factors_json, is_lossy,
                    strategy, backup_table_name, forward_sql, rollback_sql,
                    rollback_of_change_id, rolled_back_by_id, rolled_back_at, note, created_at
                ) VALUES (
                    ?, ?, ?, 'MIGRATION', 'APPLIED',
                    ?, ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    0, 0, '', ?, ?
                )
                """,
                (
                    change_uid,
                    batch_id,
                    str(event.get("execution_group_id") or ""),
                    eff_cid,
                    eff_cname,
                    str(db_type or "DWS"),
                    sch,
                    tbl,
                    int(event.get("source_item_id") or 0),
                    int(event.get("ordinal_position") or 0),
                    std_code,
                    before_name,
                    before_type,
                    before_comment,
                    after_name,
                    after_type,
                    after_comment,
                    1 if changes["name_changed"] else 0,
                    1 if changes["type_changed"] else 0,
                    1 if comment_changed else 0,
                    str(risk["risk_level"]),
                    int(risk["risk_rank"]),
                    str(risk["risk_code"]),
                    str(risk["risk_label"]),
                    factors_json,
                    1 if risk["is_lossy"] else 0,
                    str(event.get("strategy") or "DIRECT_ALTER"),
                    str(event.get("backup_table_name") or ""),
                    str(event.get("forward_sql") or ""),
                    str(event.get("rollback_sql") or ""),
                    str(event.get("note") or ""),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM migration_change_logs WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
        return _format_log_row(row) if row else {"change_uid": change_uid}

    def _load_changelog_enrichment_maps(self) -> Dict[str, Any]:
        """一次性只读加载表中文名、标准名称、绑标补全与物理列序，零外连开销."""
        table_comments: Dict[Tuple[str, str, str], str] = {}
        std_cn_names: Dict[str, str] = {}
        col_bindings: Dict[Tuple[str, str, str, str], str] = {}
        col_ordinals: Dict[Tuple[str, str, str, str], int] = {}

        with self.ctx.store.module_db(scope="workspace") as conn:
            try:
                for r in conn.execute(
                    "SELECT connection_id, schema_name, table_name, table_comment FROM meta_tables"
                ).fetchall():
                    cmt = str(r["table_comment"] or "").strip()
                    if not cmt:
                        continue
                    key = (
                        str(r["connection_id"] or "").strip(),
                        (clean_identifier_input(r["schema_name"]) or "public").lower(),
                        (clean_identifier_input(r["table_name"]) or str(r["table_name"] or "")).lower(),
                    )
                    table_comments[key] = cmt
            except Exception:
                pass

            try:
                for r in conn.execute(
                    "SELECT std_code, cn_name FROM standard_dictionary"
                ).fetchall():
                    sc = str(r["std_code"] or "").strip().upper()
                    cn = str(r["cn_name"] or "").strip()
                    if sc and cn:
                        std_cn_names[sc] = cn
            except Exception:
                pass

            try:
                for r in conn.execute(
                    "SELECT connection_id, schema_name, table_name, column_name, std_code FROM field_standard_bindings"
                ).fetchall():
                    sc = str(r["std_code"] or "").strip()
                    if not sc:
                        continue
                    key = (
                        str(r["connection_id"] or "").strip(),
                        (clean_identifier_input(r["schema_name"]) or "public").lower(),
                        (clean_identifier_input(r["table_name"]) or str(r["table_name"] or "")).lower(),
                        (clean_identifier_input(r["column_name"]) or str(r["column_name"] or "")).lower(),
                    )
                    col_bindings[key] = sc
            except Exception:
                pass

            try:
                for r in conn.execute(
                    "SELECT connection_id, schema_name, table_name, column_name, ordinal_position FROM meta_columns"
                ).fetchall():
                    key = (
                        str(r["connection_id"] or "").strip(),
                        (clean_identifier_input(r["schema_name"]) or "public").lower(),
                        (clean_identifier_input(r["table_name"]) or str(r["table_name"] or "")).lower(),
                        (clean_identifier_input(r["column_name"]) or str(r["column_name"] or "")).lower(),
                    )
                    col_ordinals[key] = int(r["ordinal_position"] or 0)
            except Exception:
                pass

        return {
            "table_comments": table_comments,
            "std_cn_names": std_cn_names,
            "col_bindings": col_bindings,
            "col_ordinals": col_ordinals,
        }

    def _enrich_log_row(self, row: Dict[str, Any], enrich_maps: Dict[str, Any]) -> Dict[str, Any]:
        cid = str(row.get("connection_id") or "").strip()
        sch_low = (clean_identifier_input(row.get("schema_name") or "") or "public").lower()
        tbl_low = (clean_identifier_input(row.get("table_name") or "") or str(row.get("table_name") or "")).lower()
        col_low = (
            clean_identifier_input(row.get("after_col_name") or row.get("before_col_name") or "")
            or str(row.get("after_col_name") or row.get("before_col_name") or "")
        ).lower()
        std_code = str(row.get("std_code") or "").strip()
        if not std_code:
            std_code = enrich_maps["col_bindings"].get((cid, sch_low, tbl_low, col_low), "")
            if std_code:
                row["std_code"] = std_code
        row["table_comment"] = enrich_maps["table_comments"].get((cid, sch_low, tbl_low), "")
        row["std_cn_name"] = enrich_maps["std_cn_names"].get(std_code.upper(), "") if std_code else ""
        return row

    def _build_effective_change_rows(
        self,
        logs_asc: Sequence[Dict[str, Any]],
        enrich_maps: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        """将生效中的变更按列折叠为净变更清单（剔除净无变化项并重算净风险）."""
        profiles = self.ctx.connection_hub.list_profiles()
        dialect_by_cid = {
            str(p.get("connection_id") or ""): str(p.get("db_type") or "DWS")
            for p in profiles
        }
        pnc_by_cid = {
            str(p.get("connection_id") or ""): policy_distinguishes_national_char(
                p.get("adaptation_policy")
            )
            for p in profiles
        }

        table_chains: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
        for r in logs_asc:
            if r["event_type"] != "MIGRATION" or r["status"] != "APPLIED":
                continue
            cid = str(r.get("connection_id") or "").strip()
            sch = clean_identifier_input(r.get("schema_name") or "") or "public"
            tbl = clean_identifier_input(r.get("table_name") or "") or str(r.get("table_name") or "")
            tkey = (cid, sch.lower(), tbl.lower())
            chains = table_chains.setdefault(tkey, [])

            b_name = clean_identifier_input(r.get("before_col_name") or "") or str(r.get("before_col_name") or "")
            a_name = clean_identifier_input(r.get("after_col_name") or "") or str(r.get("after_col_name") or "")
            matched = None
            for item in chains:
                if item["current_col_name"].lower() == b_name.lower():
                    matched = item
                    break
            if matched is not None:
                matched["current_col_name"] = a_name
                matched["current_col_type"] = r["after_col_type"] or matched["current_col_type"]
                matched["current_col_comment"] = r["after_col_comment"]
                if r["std_code"]:
                    matched["std_code"] = r["std_code"]
                matched["change_ids"].append(int(r["id"]))
                matched["latest_log_id"] = int(r["id"])
                matched["latest_change_at"] = r["created_at"]
                matched["strategy"] = r["strategy"]
                if r.get("backup_table_name"):
                    matched["backup_table_name"] = r["backup_table_name"]
                if str(r.get("note") or "").strip():
                    matched["note"] = str(r["note"]).strip()
                if r.get("is_lossy"):
                    matched["had_lossy_step"] = True
                if r.get("forward_sql"):
                    matched["_fwd_sqls"].append(r["forward_sql"])
                if r.get("rollback_sql"):
                    matched["_rb_sqls"].append(r["rollback_sql"])
            else:
                chains.append(
                    {
                        "connection_id": cid,
                        "connection_name": r.get("connection_name") or cid,
                        "db_type": r.get("db_type") or dialect_by_cid.get(cid, "DWS"),
                        "schema_name": sch,
                        "table_name": tbl,
                        "ordinal_position": int(r.get("ordinal_position") or 0),
                        "original_col_name": b_name,
                        "original_col_type": r.get("before_col_type") or "",
                        "original_col_comment": r.get("before_col_comment") or "",
                        "current_col_name": a_name,
                        "current_col_type": r.get("after_col_type") or "",
                        "current_col_comment": r.get("after_col_comment") or "",
                        "std_code": str(r.get("std_code") or "").strip(),
                        "strategy": r.get("strategy") or "DIRECT_ALTER",
                        "backup_table_name": r.get("backup_table_name") or "",
                        "note": str(r.get("note") or "").strip(),
                        "had_lossy_step": bool(r.get("is_lossy")),
                        "change_ids": [int(r["id"])],
                        "latest_log_id": int(r["id"]),
                        "latest_change_at": r.get("created_at") or "",
                        "_fwd_sqls": [r["forward_sql"]] if r.get("forward_sql") else [],
                        "_rb_sqls": [r["rollback_sql"]] if r.get("rollback_sql") else [],
                    }
                )

        result: List[Dict[str, Any]] = []
        for (cid, sch_low, tbl_low), chains in table_chains.items():
            tbl_comment = enrich_maps["table_comments"].get((cid, sch_low, tbl_low), "")
            dialect = dialect_by_cid.get(cid, "DWS")
            pnc = pnc_by_cid.get(cid, False)
            for entry in chains:
                name_changed = (
                    entry["original_col_name"].lower() != entry["current_col_name"].lower()
                )
                type_changed = normalize_dws_type(
                    entry["original_col_type"]
                ) != normalize_dws_type(entry["current_col_type"])
                comment_changed = (
                    str(entry["original_col_comment"] or "").strip()
                    != str(entry["current_col_comment"] or "").strip()
                )
                # 若链式修改已相互抵消（回到与最初完全一致），则净变更清单自动剔除
                if not name_changed and not type_changed and not comment_changed:
                    continue

                cur_col_low = entry["current_col_name"].lower()
                std_code = entry["std_code"] or enrich_maps["col_bindings"].get(
                    (cid, sch_low, tbl_low, cur_col_low), ""
                )
                std_cn_name = (
                    enrich_maps["std_cn_names"].get(std_code.upper(), "") if std_code else ""
                )
                ord_pos = enrich_maps["col_ordinals"].get(
                    (cid, sch_low, tbl_low, cur_col_low),
                    int(entry.get("ordinal_position") or 0),
                )

                risk_info = classify_migration_risk(
                    {
                        "old_col_name": entry["original_col_name"],
                        "old_col_type": entry["original_col_type"],
                        "old_col_comment": entry["original_col_comment"],
                        "new_col_name": entry["current_col_name"],
                        "new_col_type": entry["current_col_type"],
                        "new_col_comment": entry["current_col_comment"],
                    },
                    dialect=entry.get("db_type") or dialect,
                    preserve_national_char=pnc,
                )
                risk_factors = list(risk_info.get("risk_factors") or [])
                if entry["had_lossy_step"] and not risk_info.get("is_lossy"):
                    risk_factors.append("历史变更链中曾包含有损收缩步骤，原始精度可能已受影响")

                summary_parts: List[str] = []
                if name_changed:
                    summary_parts.append("改名")
                if type_changed:
                    summary_parts.append("改类型")
                if comment_changed:
                    summary_parts.append("改注释" if summary_parts else "仅改注释")
                change_summary = " · ".join(summary_parts) or "属性调整"

                fwd_sqls = entry.pop("_fwd_sqls", [])
                rb_sqls = entry.pop("_rb_sqls", [])
                entry.update(
                    {
                        "row_key": f"{cid}::{sch_low}::{tbl_low}::{entry['original_col_name'].lower()}",
                        "table_comment": tbl_comment,
                        "std_code": std_code,
                        "std_cn_name": std_cn_name,
                        "ordinal_position": ord_pos,
                        "name_changed": name_changed,
                        "type_changed": type_changed,
                        "comment_changed": comment_changed,
                        "change_summary": change_summary,
                        "change_count": len(entry["change_ids"]),
                        "risk_level": risk_info["risk_level"],
                        "risk_rank": int(risk_info["risk_rank"]),
                        "risk_code": risk_info["risk_code"],
                        "risk_label": risk_info["risk_label"],
                        "risk_short": risk_info.get("risk_short") or risk_info["risk_label"],
                        "risk_factors": risk_factors,
                        "is_lossy": bool(risk_info["is_lossy"]),
                        "forward_sql": "\n".join(fwd_sqls),
                        "rollback_sql": "\n".join(reversed(rb_sqls)),
                        "status": "APPLIED",
                        "event_type": "MIGRATION",
                    }
                )
                result.append(entry)

        result.sort(
            key=lambda x: (
                str(x.get("connection_name") or x.get("connection_id") or "").lower(),
                str(x.get("schema_name") or "").lower(),
                str(x.get("table_name") or "").lower(),
                int(x.get("ordinal_position") or 999999),
                str(x.get("original_col_name") or "").lower(),
            )
        )
        return result

    def list_changelog_state(
        self,
        *,
        connection_id: str = "",
        since_checkpoint_id: Optional[int] = None,
        risk_level: str = "",
        status: str = "",
        keyword: str = "",
        limit: int = 200,
        offset: int = 0,
    ) -> Dict[str, Any]:
        self._ensure_changelog_tables()
        eff_cid = (connection_id or "").strip()
        eff_risk = (risk_level or "").strip().upper()
        eff_status = (status or "").strip().upper()
        kw = (keyword or "").strip().lower()
        eff_limit = max(1, min(1000, int(limit or 200)))
        eff_offset = max(0, int(offset or 0))
        enrich_maps = self._load_changelog_enrichment_maps()

        with self.ctx.store.module_db(scope="workspace") as conn:
            all_rows = [
                self._enrich_log_row(_format_log_row(r), enrich_maps)
                for r in conn.execute(
                    "SELECT * FROM migration_change_logs ORDER BY id DESC"
                ).fetchall()
            ]
            cp_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM migration_checkpoints ORDER BY id DESC"
                ).fetchall()
            ]

        active_checkpoint: Optional[Dict[str, Any]] = None
        anchor_filter_id = 0
        cp_filter_cid = ""
        if since_checkpoint_id is not None:
            hit_cp = next(
                (cp for cp in cp_rows if int(cp["id"]) == int(since_checkpoint_id)),
                None,
            )
            if hit_cp is None:
                raise ValueError(f"未找到 ID={since_checkpoint_id} 的 Checkpoint")
            anchor_filter_id = int(hit_cp.get("anchor_log_id") or 0)
            cp_filter_cid = str(hit_cp.get("connection_id") or "").strip()
            active_checkpoint = {
                "id": int(hit_cp["id"]),
                "name": hit_cp["name"],
                "connection_id": cp_filter_cid,
                "connection_name": hit_cp.get("connection_name") or "",
                "anchor_log_id": anchor_filter_id,
            }

        scoped_rows: List[Dict[str, Any]] = []
        for r in all_rows:
            if eff_cid and r["connection_id"] != eff_cid:
                continue
            if active_checkpoint is not None:
                if r["id"] <= anchor_filter_id:
                    continue
                if cp_filter_cid and r["connection_id"] != cp_filter_cid:
                    continue
            scoped_rows.append(r)

        applied_count = 0
        rolled_back_count = 0
        rollback_event_count = 0
        risk_counts = {"L1": 0, "L2": 0, "L3": 0, "L4": 0}
        all_risk_counts = {"L1": 0, "L2": 0, "L3": 0, "L4": 0}

        for r in scoped_rows:
            ev = str(r.get("event_type") or "").upper()
            st = str(r.get("status") or "").upper()
            rl = str(r.get("risk_level") or "L4").upper()
            if ev == "ROLLBACK":
                rollback_event_count += 1
                continue
            if rl in all_risk_counts:
                all_risk_counts[rl] += 1
            if st == "APPLIED":
                applied_count += 1
                if rl in risk_counts:
                    risk_counts[rl] += 1
            elif st == "ROLLED_BACK":
                rolled_back_count += 1

        filtered: List[Dict[str, Any]] = []
        for r in scoped_rows:
            if eff_risk and eff_risk != "ALL":
                if r["event_type"].upper() != "MIGRATION" or r["risk_level"].upper() != eff_risk:
                    continue
            if eff_status and eff_status != "ALL":
                if eff_status == "ROLLBACK_EVENT":
                    if r["event_type"].upper() != "ROLLBACK":
                        continue
                else:
                    if r["event_type"].upper() != "MIGRATION" or r["status"].upper() != eff_status:
                        continue
            if kw:
                haystack = " ".join(
                    [
                        r.get("schema_name", ""),
                        r.get("table_name", ""),
                        r.get("table_comment", ""),
                        r.get("before_col_name", ""),
                        r.get("after_col_name", ""),
                        r.get("before_col_type", ""),
                        r.get("after_col_type", ""),
                        r.get("before_col_comment", ""),
                        r.get("after_col_comment", ""),
                        r.get("std_code", ""),
                        r.get("std_cn_name", ""),
                        r.get("backup_table_name", ""),
                        r.get("note", ""),
                    ]
                ).lower()
                if kw not in haystack:
                    continue
            filtered.append(r)

        # 构建有效净变更列表（按当前数据源与 Checkpoint 作用域折叠）
        all_effective = self._build_effective_change_rows(list(reversed(scoped_rows)), enrich_maps)
        eff_risk_counts = {"L1": 0, "L2": 0, "L3": 0, "L4": 0}
        eff_tables: Set[Tuple[str, str, str]] = set()
        for er in all_effective:
            rl = str(er.get("risk_level") or "L4").upper()
            if rl in eff_risk_counts:
                eff_risk_counts[rl] += 1
            eff_tables.add((er["connection_id"], er["schema_name"].lower(), er["table_name"].lower()))

        filtered_effective: List[Dict[str, Any]] = []
        for er in all_effective:
            if eff_risk and eff_risk != "ALL" and er["risk_level"].upper() != eff_risk:
                continue
            if kw:
                haystack = " ".join(
                    [
                        er.get("connection_name", ""),
                        er.get("schema_name", ""),
                        er.get("table_name", ""),
                        er.get("table_comment", ""),
                        er.get("original_col_name", ""),
                        er.get("current_col_name", ""),
                        er.get("original_col_type", ""),
                        er.get("current_col_type", ""),
                        er.get("original_col_comment", ""),
                        er.get("current_col_comment", ""),
                        er.get("std_code", ""),
                        er.get("std_cn_name", ""),
                        er.get("note", ""),
                    ]
                ).lower()
                if kw not in haystack:
                    continue
            filtered_effective.append(er)

        checkpoints: List[Dict[str, Any]] = []
        for cp in cp_rows:
            cp_cid = str(cp.get("connection_id") or "").strip()
            if eff_cid and cp_cid and cp_cid != eff_cid:
                continue
            anchor_id = int(cp.get("anchor_log_id") or 0)
            since_applied = 0
            since_risks = {"L1": 0, "L2": 0, "L3": 0, "L4": 0}
            affected_conn_names: Dict[str, str] = {}
            for r in all_rows:
                if (
                    r["id"] > anchor_id
                    and r["event_type"] == "MIGRATION"
                    and r["status"] == "APPLIED"
                    and (not cp_cid or r["connection_id"] == cp_cid)
                ):
                    since_applied += 1
                    rl = r["risk_level"]
                    if rl in since_risks:
                        since_risks[rl] += 1
                    rcid = str(r.get("connection_id") or "")
                    if rcid:
                        affected_conn_names[rcid] = str(r.get("connection_name") or rcid)
            checkpoints.append(
                {
                    "id": int(cp["id"]),
                    "checkpoint_uid": cp["checkpoint_uid"],
                    "name": cp["name"],
                    "description": cp["description"],
                    "connection_id": cp_cid,
                    "connection_name": cp["connection_name"],
                    "anchor_log_id": anchor_id,
                    "auto_created": bool(cp["auto_created"]),
                    "created_at": cp["created_at"],
                    "changes_since_count": since_applied,
                    "risk_counts_since": since_risks,
                    "affected_connection_count": len(affected_conn_names),
                    "affected_connections": list(affected_conn_names.values()),
                }
            )

        page = filtered[eff_offset : eff_offset + eff_limit]
        return {
            "ok": True,
            "logs": page,
            "total": len(filtered),
            "effective_changes": filtered_effective,
            "effective_summary": {
                "total_effective": len(all_effective),
                "filtered_effective": len(filtered_effective),
                "table_count": len(eff_tables),
                "risk_counts": eff_risk_counts,
            },
            "active_checkpoint": active_checkpoint,
            "summary": {
                "total_events": len(scoped_rows),
                "applied_count": applied_count,
                "rolled_back_count": rolled_back_count,
                "rollback_event_count": rollback_event_count,
                "risk_counts": risk_counts,
                "all_risk_counts": all_risk_counts,
            },
            "checkpoints": checkpoints,
            "connections": self.ctx.connection_hub.list_profiles(),
        }

    def get_changelog_detail(self, log_id: int) -> Dict[str, Any]:
        """获取单条变更日志详情及其关联回滚审计/被回滚子项."""
        self._ensure_changelog_tables()
        enrich_maps = self._load_changelog_enrichment_maps()
        with self.ctx.store.module_db(scope="workspace") as conn:
            row = conn.execute(
                "SELECT * FROM migration_change_logs WHERE id = ?",
                (int(log_id),),
            ).fetchone()
            if not row:
                raise ValueError(f"未找到 ID={log_id} 的变更日志")
            detail = self._enrich_log_row(_format_log_row(row), enrich_maps)
            rolled_back_children: List[Dict[str, Any]] = []
            rollback_audit_event: Optional[Dict[str, Any]] = None
            if detail["event_type"] == "ROLLBACK":
                rolled_back_children = [
                    self._enrich_log_row(_format_log_row(r), enrich_maps)
                    for r in conn.execute(
                        "SELECT * FROM migration_change_logs WHERE rolled_back_by_id = ? ORDER BY id DESC",
                        (int(log_id),),
                    ).fetchall()
                ]
            elif int(detail.get("rolled_back_by_id") or 0) > 0:
                rb_row = conn.execute(
                    "SELECT * FROM migration_change_logs WHERE id = ?",
                    (int(detail["rolled_back_by_id"]),),
                ).fetchone()
                if rb_row:
                    rollback_audit_event = self._enrich_log_row(_format_log_row(rb_row), enrich_maps)
        return {
            "ok": True,
            "log": detail,
            "rolled_back_children": rolled_back_children,
            "rollback_audit_event": rollback_audit_event,
        }

    def update_changelog_note(self, log_id: int, note: str) -> Dict[str, Any]:
        """更新单条变更日志的业务备注（实时同步至列表与 Excel 人工备注列）."""
        self._ensure_changelog_tables()
        clean_note = str(note or "").strip()
        with self._changelog_write_lock, self.ctx.store.module_db(scope="workspace") as conn:
            row = conn.execute(
                "SELECT id FROM migration_change_logs WHERE id = ?",
                (int(log_id),),
            ).fetchone()
            if not row:
                raise ValueError(f"未找到 ID={log_id} 的变更日志")
            conn.execute(
                "UPDATE migration_change_logs SET note = ? WHERE id = ?",
                (clean_note, int(log_id)),
            )
            updated = conn.execute(
                "SELECT * FROM migration_change_logs WHERE id = ?",
                (int(log_id),),
            ).fetchone()
        enrich_maps = self._load_changelog_enrichment_maps()
        return {
            "ok": True,
            "log": self._enrich_log_row(_format_log_row(updated), enrich_maps),
            "message": "业务备注已保存",
        }

    def update_checkpoint(
        self,
        checkpoint_id: int,
        *,
        name: str,
        description: str = "",
    ) -> Dict[str, Any]:
        """编辑 Checkpoint 还原点名称与说明."""
        self._ensure_changelog_tables()
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("请输入 Checkpoint 名称")
        clean_desc = str(description or "").strip()
        with self._changelog_write_lock, self.ctx.store.module_db(scope="workspace") as conn:
            row = conn.execute(
                "SELECT id FROM migration_checkpoints WHERE id = ?",
                (int(checkpoint_id),),
            ).fetchone()
            if not row:
                raise ValueError(f"未找到 ID={checkpoint_id} 的 Checkpoint")
            conn.execute(
                "UPDATE migration_checkpoints SET name = ?, description = ? WHERE id = ?",
                (clean_name, clean_desc, int(checkpoint_id)),
            )
            cp = dict(
                conn.execute(
                    "SELECT * FROM migration_checkpoints WHERE id = ?",
                    (int(checkpoint_id),),
                ).fetchone()
            )
        cp["id"] = int(cp["id"])
        cp["anchor_log_id"] = int(cp["anchor_log_id"] or 0)
        cp["auto_created"] = bool(cp["auto_created"])
        return {
            "ok": True,
            "checkpoint": cp,
            "message": f"还原点 [{clean_name}] 已更新",
        }

    def create_checkpoint(
        self,
        name: str,
        *,
        description: str = "",
        connection_id: str = "",
        auto_created: bool = False,
    ) -> Dict[str, Any]:
        self._ensure_changelog_tables()
        clean_name = str(name or "").strip()
        if not clean_name:
            if auto_created:
                clean_name = f"批量执行前自动点 {datetime.datetime.now().strftime('%m-%d %H:%M:%S')}"
            else:
                raise ValueError("请输入 Checkpoint 名称")
        eff_cid = str(connection_id or "").strip()
        eff_cname = ""
        if eff_cid:
            prof = self.ctx.connection_hub.get_profile(eff_cid)
            if prof:
                eff_cname = prof.name
        now = _now_ts()
        cp_uid = f"cp_{uuid.uuid4().hex[:12]}"

        with self._changelog_write_lock, self.ctx.store.module_db(scope="workspace") as conn:
            max_row = conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS max_id FROM migration_change_logs"
            ).fetchone()
            anchor_id = int(max_row["max_id"] or 0) if max_row else 0
            cur = conn.execute(
                """
                INSERT INTO migration_checkpoints (
                    checkpoint_uid, name, description, connection_id, connection_name,
                    anchor_log_id, auto_created, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cp_uid,
                    clean_name,
                    str(description or "").strip(),
                    eff_cid,
                    eff_cname,
                    anchor_id,
                    1 if auto_created else 0,
                    now,
                ),
            )
            cp = dict(
                conn.execute(
                    "SELECT * FROM migration_checkpoints WHERE id = ?",
                    (cur.lastrowid,),
                ).fetchone()
            )
        cp["id"] = int(cp["id"])
        cp["anchor_log_id"] = int(cp["anchor_log_id"] or 0)
        cp["auto_created"] = bool(cp["auto_created"])
        cp["changes_since_count"] = 0
        cp["risk_counts_since"] = {"L1": 0, "L2": 0, "L3": 0, "L4": 0}
        return {
            "ok": True,
            "checkpoint": cp,
            "message": f"已创建还原点 [{clean_name}]（锚点日志 #{anchor_id}）",
        }

    def delete_checkpoint(self, checkpoint_id: int) -> Dict[str, Any]:
        self._ensure_changelog_tables()
        with self._changelog_write_lock, self.ctx.store.module_db(scope="workspace") as conn:
            row = conn.execute(
                "SELECT id, name FROM migration_checkpoints WHERE id = ?",
                (int(checkpoint_id),),
            ).fetchone()
            if not row:
                raise ValueError(f"未找到 ID={checkpoint_id} 的 Checkpoint")
            conn.execute(
                "DELETE FROM migration_checkpoints WHERE id = ?",
                (int(checkpoint_id),),
            )
        return {
            "ok": True,
            "deleted_id": int(checkpoint_id),
            "message": f"已删除 Checkpoint [{row['name']}]（历史变更日志已保留）",
        }

    def _select_rollback_targets(
        self,
        *,
        checkpoint_id: Optional[int] = None,
        change_ids: Optional[List[int]] = None,
        prefer_backup_table: bool = True,
        include_blocking: bool = False,
    ) -> Dict[str, Any]:
        self._ensure_changelog_tables()
        with self.ctx.store.module_db(scope="workspace") as conn:
            all_applied = [
                _format_log_row(r)
                for r in conn.execute(
                    """
                    SELECT * FROM migration_change_logs
                    WHERE event_type = 'MIGRATION' AND status = 'APPLIED'
                    ORDER BY id DESC
                    """
                ).fetchall()
            ]
            checkpoint_info: Optional[Dict[str, Any]] = None
            if checkpoint_id is not None:
                cp_row = conn.execute(
                    "SELECT * FROM migration_checkpoints WHERE id = ?",
                    (int(checkpoint_id),),
                ).fetchone()
                if not cp_row:
                    raise ValueError(f"未找到 ID={checkpoint_id} 的 Checkpoint")
                checkpoint_info = dict(cp_row)
                anchor_id = int(checkpoint_info["anchor_log_id"] or 0)
                cp_cid = str(checkpoint_info.get("connection_id") or "").strip()
                targets = [
                    r
                    for r in all_applied
                    if r["id"] > anchor_id and (not cp_cid or r["connection_id"] == cp_cid)
                ]
                return {
                    "mode": "CHECKPOINT",
                    "checkpoint": checkpoint_info,
                    "targets": targets,
                    "expanded_group_ids": [],
                    "has_conflict": False,
                    "conflict_message": "",
                    "conflicts": [],
                    "blocking_change_ids": [],
                    "suggested_change_ids": [int(t["id"]) for t in targets],
                }

            req_ids = [int(x) for x in (change_ids or []) if int(x) > 0]
            if not req_ids:
                raise ValueError("请指定要回滚的 Checkpoint 或变更日志 ID")
            req_set = set(req_ids)
            applied_by_id = {r["id"]: r for r in all_applied}
            missing_or_inactive = [cid for cid in req_ids if cid not in applied_by_id]
            if missing_or_inactive:
                raise ValueError(
                    f"以下变更记录不存在或已回滚，无法再次撤销: {missing_or_inactive}"
                )

            target_set: Set[int] = set(req_set)
            expanded_groups: List[str] = []
            if prefer_backup_table:
                group_ids = {
                    applied_by_id[cid]["execution_group_id"]
                    for cid in req_ids
                    if applied_by_id[cid]["strategy"] == "TABLE_REBUILD"
                    and applied_by_id[cid]["execution_group_id"]
                }
                if group_ids:
                    for r in all_applied:
                        if r["execution_group_id"] in group_ids and r["id"] not in target_set:
                            target_set.add(r["id"])
                            if r["execution_group_id"] not in expanded_groups:
                                expanded_groups.append(r["execution_group_id"])

            # 冲突检测（不动点传递闭包）：收集链式改名、备份表重建覆盖及同重建组的全部阻塞前置变更
            closure_set: Set[int] = set(target_set)
            blocking_set: Set[int] = set()
            conflicts: List[Dict[str, Any]] = []
            seen_conflict_pairs: Set[Tuple[int, int]] = set()

            def _row_cols(row: Dict[str, Any]) -> Set[str]:
                return {
                    c
                    for c in (
                        (clean_identifier_input(row["before_col_name"]) or "").lower(),
                        (clean_identifier_input(row["after_col_name"]) or "").lower(),
                    )
                    if c
                }

            changed = True
            while changed:
                changed = False
                current_nodes = [r for r in all_applied if r["id"] in closure_set]
                for t in current_nodes:
                    t_sch = (clean_identifier_input(t["schema_name"]) or "public").lower()
                    t_tbl = (clean_identifier_input(t["table_name"]) or "").lower()
                    t_cols = _row_cols(t)
                    is_bak_swap = bool(
                        prefer_backup_table
                        and t["strategy"] == "TABLE_REBUILD"
                        and t["backup_table_name"]
                    )
                    for newer in all_applied:
                        if newer["id"] <= t["id"] or newer["id"] in closure_set:
                            continue
                        if newer["connection_id"] != t["connection_id"]:
                            continue
                        n_sch = (clean_identifier_input(newer["schema_name"]) or "public").lower()
                        n_tbl = (clean_identifier_input(newer["table_name"]) or "").lower()
                        if n_sch != t_sch or n_tbl != t_tbl:
                            continue
                        n_cols = _row_cols(newer)
                        if is_bak_swap or (t_cols & n_cols):
                            pair = (t["id"], newer["id"])
                            if pair not in seen_conflict_pairs:
                                seen_conflict_pairs.add(pair)
                                conflicts.append(
                                    {
                                        "target_id": t["id"],
                                        "blocking_id": newer["id"],
                                        "table": f"{t['schema_name']}.{t['table_name']}",
                                        "target_col": f"{t['before_col_name']} → {t['after_col_name']}",
                                        "blocking_col": f"{newer['before_col_name']} → {newer['after_col_name']}",
                                        "reason": (
                                            f"表 {t['schema_name']}.{t['table_name']} 存在更新的生效变更 #{newer['id']}"
                                            f"（{newer['before_col_name']} → {newer['after_col_name']}），"
                                            + (
                                                "按备份表回滚会覆盖该后续变更"
                                                if is_bak_swap
                                                else "触及同一字段，须先撤销较新的变更或一并逆序回滚"
                                            )
                                        ),
                                    }
                                )
                            closure_set.add(newer["id"])
                            blocking_set.add(newer["id"])
                            changed = True
                            # 若被拉入的阻塞变更属于 TABLE_REBUILD，且开启备份表优先，连带纳入同重建组
                            if (
                                prefer_backup_table
                                and newer["strategy"] == "TABLE_REBUILD"
                                and newer["execution_group_id"]
                            ):
                                ngid = newer["execution_group_id"]
                                for grp_row in all_applied:
                                    if (
                                        grp_row["execution_group_id"] == ngid
                                        and grp_row["id"] not in closure_set
                                    ):
                                        closure_set.add(grp_row["id"])
                                        blocking_set.add(grp_row["id"])
                                        if ngid not in expanded_groups:
                                            expanded_groups.append(ngid)

            blocking_change_ids = sorted(blocking_set, reverse=True)
            suggested_change_ids = sorted(target_set | blocking_set, reverse=True)
            if include_blocking and blocking_set:
                target_set = target_set | blocking_set
                conflicts = []

            targets = [r for r in all_applied if r["id"] in target_set]
            conflict_msg = conflicts[0]["reason"] if conflicts else ""
            return {
                "mode": "CHANGES",
                "checkpoint": None,
                "targets": targets,
                "expanded_group_ids": expanded_groups,
                "has_conflict": bool(conflicts),
                "conflict_message": conflict_msg,
                "conflicts": conflicts,
                "blocking_change_ids": blocking_change_ids,
                "suggested_change_ids": suggested_change_ids,
            }

    def preview_rollback(
        self,
        *,
        checkpoint_id: Optional[int] = None,
        change_ids: Optional[List[int]] = None,
        prefer_backup_table: bool = True,
        include_blocking: bool = False,
    ) -> Dict[str, Any]:
        sel = self._select_rollback_targets(
            checkpoint_id=checkpoint_id,
            change_ids=change_ids,
            prefer_backup_table=prefer_backup_table,
            include_blocking=include_blocking,
        )
        targets: List[Dict[str, Any]] = sel["targets"]
        warnings: List[str] = []
        if sel["expanded_group_ids"]:
            warnings.append(
                "所选变更包含整表保序重建批次，使用备份表切回将联动回滚同重建批次的全部列。"
            )

        # 按 LIFO 顺序将同组 TABLE_REBUILD 折叠为表级回滚步骤
        grouped_steps: List[Dict[str, Any]] = []
        seen_groups: Dict[str, Dict[str, Any]] = {}
        for ch in targets:
            gid = ch["execution_group_id"] if ch["strategy"] == "TABLE_REBUILD" else ""
            if gid:
                if gid not in seen_groups:
                    step_obj = {
                        "step_index": len(grouped_steps) + 1,
                        "kind": "REBUILD_GROUP",
                        "execution_group_id": gid,
                        "connection_id": ch["connection_id"],
                        "connection_name": ch["connection_name"],
                        "db_type": ch["db_type"],
                        "schema_name": ch["schema_name"],
                        "table_name": ch["table_name"],
                        "backup_table_name": ch["backup_table_name"],
                        "changes": [ch],
                    }
                    seen_groups[gid] = step_obj
                    grouped_steps.append(step_obj)
                else:
                    seen_groups[gid]["changes"].append(ch)
            else:
                grouped_steps.append(
                    {
                        "step_index": len(grouped_steps) + 1,
                        "kind": "SINGLE_COLUMN",
                        "execution_group_id": "",
                        "connection_id": ch["connection_id"],
                        "connection_name": ch["connection_name"],
                        "db_type": ch["db_type"],
                        "schema_name": ch["schema_name"],
                        "table_name": ch["table_name"],
                        "backup_table_name": "",
                        "changes": [ch],
                    }
                )

        # 缓存已检查过的备份表存在性与连接引擎能力
        bak_exists_cache: Dict[Tuple[str, str, str], str] = {}
        engine_cache: Dict[str, Tuple[DWSMigratorEngine, Any, bool]] = {}
        for step in grouped_steps:
            cid = step["connection_id"]
            if cid not in engine_cache:
                eng, prof = self._get_engine_for_connection(cid)
                can_online = bool(
                    prof
                    and prof.db_type in ("DWS", "PGSQL", "KINGBASE")
                    and prof.host
                    and prof.driver_track == "NATIVE"
                )
                engine_cache[cid] = (eng, prof, can_online)
            eng, prof, can_online = engine_cache[cid]
            step["can_execute_online"] = can_online
            if not step["connection_name"] and prof:
                step["connection_name"] = prof.name

            bak_name = str(step.get("backup_table_name") or "").strip()
            step_warnings: List[str] = []
            if step["kind"] == "REBUILD_GROUP" and prefer_backup_table and bak_name:
                bkey = (cid, step["schema_name"].lower(), bak_name.lower())
                if bkey not in bak_exists_cache:
                    if can_online:
                        try:
                            exists = eng.check_table_exists(step["schema_name"], bak_name)
                            bak_exists_cache[bkey] = "EXISTS" if exists else "MISSING"
                        except Exception:
                            bak_exists_cache[bkey] = "UNKNOWN"
                    else:
                        bak_exists_cache[bkey] = "UNKNOWN"
                bak_status = bak_exists_cache[bkey]
            elif bak_name:
                bak_status = "SKIPPED"
            else:
                bak_status = "NONE"
            step["backup_status"] = bak_status

            if (
                step["kind"] == "REBUILD_GROUP"
                and prefer_backup_table
                and bak_name
                and bak_status in ("EXISTS", "UNKNOWN")
            ):
                step["mode"] = "BACKUP_SWAP"
                step["mode_label"] = "备份表无损切回"
                step["rollback_sql"] = DWSMigratorEngine.build_reverse_backup_swap_sql(
                    step["schema_name"], step["table_name"], bak_name
                )
                if bak_status == "UNKNOWN":
                    step_warnings.append(
                        f"未能在线核验备份表 {bak_name} 是否存在；执行时若缺失将自动降级为逐列逆向 DDL。"
                    )
            else:
                step["mode"] = "REVERSE_ALTER"
                step["mode_label"] = "逆向 ALTER DDL"
                if step["kind"] == "REBUILD_GROUP" and bak_name and bak_status == "MISSING":
                    step_warnings.append(
                        f"备份表 {bak_name} 在目标库中已不存在，已自动降级为逐列逆向 DDL。"
                    )
                elif step["kind"] == "REBUILD_GROUP" and not bak_name:
                    step_warnings.append(
                        "该次整表重建未保留备份表，将按逆序逐列执行原地逆向 DDL。"
                    )
                sql_parts = []
                for ch in step["changes"]:
                    sql_parts.append(
                        DWSMigratorEngine.build_reverse_direct_alter_sql(
                            ch["schema_name"],
                            ch["table_name"],
                            before_col_name=ch["before_col_name"],
                            before_col_type=ch["before_col_type"],
                            before_col_comment=ch["before_col_comment"],
                            after_col_name=ch["after_col_name"],
                            after_col_type=ch["after_col_type"],
                            after_col_comment=ch["after_col_comment"],
                            dialect=ch.get("db_type") or "DWS",
                        )
                    )
                step["rollback_sql"] = "\n".join(sql_parts)
                if any(ch["is_lossy"] for ch in step["changes"]):
                    step_warnings.append(
                        "含 L2 类型转换或 L3 精度/长度缩减：原地逆向 DDL 仅恢复字段类型与结构，无法还原已截断的旧精度数值。"
                    )

            step["warnings"] = step_warnings
            for w in step_warnings:
                if w not in warnings:
                    warnings.append(w)

            step["change_ids"] = [int(ch["id"]) for ch in step["changes"]]
            step["summary_text"] = (
                f"{step['schema_name']}.{step['table_name']} · "
                + (
                    f"备份表 {bak_name} 切回（{len(step['changes'])} 列）"
                    if step["mode"] == "BACKUP_SWAP"
                    else " / ".join(
                        f"{ch['after_col_name']} → {ch['before_col_name']}"
                        for ch in step["changes"]
                    )
                )
            )
            step["changes_preview"] = [
                {
                    "id": ch["id"],
                    "ordinal_position": ch["ordinal_position"],
                    "before_col_name": ch["before_col_name"],
                    "before_col_type": ch["before_col_type"],
                    "before_col_comment": ch["before_col_comment"],
                    "after_col_name": ch["after_col_name"],
                    "after_col_type": ch["after_col_type"],
                    "after_col_comment": ch["after_col_comment"],
                    "risk_level": ch["risk_level"],
                    "risk_label": ch["risk_label"],
                    "is_lossy": ch["is_lossy"],
                }
                for ch in step["changes"]
            ]
            # 保留紧凑输出，不冗余返回整份 changes ORM 字典
            step.pop("changes", None)

        combined_sql = "\n\n".join(
            f"-- Step {s['step_index']}: {s['summary_text']} [{s['mode_label']}]\n{s['rollback_sql']}"
            for s in grouped_steps
        )
        can_all_online = bool(grouped_steps) and all(
            s["can_execute_online"] for s in grouped_steps
        )
        affected_conn_map: Dict[str, Dict[str, str]] = {}
        for s in grouped_steps:
            scid = str(s.get("connection_id") or "")
            if scid and scid not in affected_conn_map:
                affected_conn_map[scid] = {
                    "connection_id": scid,
                    "connection_name": str(s.get("connection_name") or scid),
                    "db_type": str(s.get("db_type") or ""),
                }
        return {
            "ok": True,
            "mode": sel["mode"],
            "checkpoint": sel["checkpoint"],
            "prefer_backup_table": bool(prefer_backup_table),
            "has_conflict": sel["has_conflict"],
            "conflict_message": sel["conflict_message"],
            "conflicts": sel["conflicts"],
            "blocking_change_ids": sel.get("blocking_change_ids", []),
            "suggested_change_ids": sel.get("suggested_change_ids", []),
            "affected_connections": list(affected_conn_map.values()),
            "target_change_count": len(targets),
            "step_count": len(grouped_steps),
            "steps": grouped_steps,
            "warnings": warnings,
            "combined_rollback_sql": combined_sql,
            "can_execute_all_online": can_all_online,
        }

    def _post_rollback_sync(
        self,
        touched_steps: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """回滚提交成功后，按逆序还原字段标准绑定、刷新表元数据及核验队列状态."""
        touched_tables: Dict[Tuple[str, str, str], Dict[str, str]] = {}
        for item in touched_steps:
            cid = str(item["connection_id"] or "").strip()
            sch = clean_identifier_input(str(item["schema_name"] or "")) or "public"
            tbl = clean_identifier_input(str(item["table_name"] or ""))
            if not cid or not tbl:
                continue
            touched_tables[(cid, sch.lower(), tbl.lower())] = {
                "connection_id": cid,
                "schema_name": sch,
                "table_name": tbl,
            }
            renames = item.get("renames") or []
            if renames:
                try:
                    self.ctx.standard_catalog.migrate_renamed_column_bindings(
                        cid, sch, tbl, renames
                    )
                except Exception:
                    pass

        for tbl_info in touched_tables.values():
            try:
                self.get_table_compliance(
                    tbl_info["connection_id"],
                    tbl_info["schema_name"],
                    tbl_info["table_name"],
                    force_refresh=True,
                    include_table_stats=False,
                    purge_errors=False,
                )
            except Exception:
                pass

        try:
            self.sync_items(tolerate_conn_errors=True)
        except Exception:
            pass

        touched_cids = list({v["connection_id"] for v in touched_tables.values() if v["connection_id"]})
        table_stats_by_conn = {
            cid: self.ctx.standard_catalog.get_connection_binding_stats(cid)
            for cid in touched_cids
        }
        return {
            "table_stats_by_conn": table_stats_by_conn,
            "rolled_back_tables": list(touched_tables.values()),
        }

    def _mark_changes_rolled_back(
        self,
        *,
        step: Dict[str, Any],
        executed_sql: str,
        mode_used: str,
        checkpoint_id: Optional[int] = None,
        rollback_batch_id: str = "",
    ) -> int:
        change_ids = [int(x) for x in (step.get("change_ids") or []) if int(x) > 0]
        if not change_ids:
            return 0
        now = _now_ts()
        audit_uid = f"rb_{uuid.uuid4().hex[:14]}"
        first_ch = (step.get("changes_preview") or [{}])[0]
        cp_note = f"Checkpoint #{checkpoint_id} 回滚" if checkpoint_id else "单条/批量变更撤销"
        note = f"{cp_note} ({mode_used})，涉及 {len(change_ids)} 条变更"

        with self._changelog_write_lock, self.ctx.store.module_db(scope="workspace") as conn:
            cur = conn.execute(
                """
                INSERT INTO migration_change_logs (
                    change_uid, batch_id, execution_group_id, event_type, status,
                    connection_id, connection_name, db_type, schema_name, table_name,
                    source_item_id, ordinal_position, std_code,
                    before_col_name, before_col_type, before_col_comment,
                    after_col_name, after_col_type, after_col_comment,
                    name_changed, type_changed, comment_changed,
                    risk_level, risk_rank, risk_code, risk_label, risk_factors_json, is_lossy,
                    strategy, backup_table_name, forward_sql, rollback_sql,
                    rollback_of_change_id, rolled_back_by_id, rolled_back_at, note, created_at
                ) VALUES (
                    ?, ?, ?, 'ROLLBACK', 'APPLIED',
                    ?, ?, ?, ?, ?,
                    0, ?, '',
                    ?, ?, ?,
                    ?, ?, ?,
                    0, 0, 0,
                    'L4', 4, 'ROLLBACK', '回滚审计', '[]', 0,
                    ?, ?, '', ?,
                    ?, 0, '', ?, ?
                )
                """,
                (
                    audit_uid,
                    str(rollback_batch_id or ""),
                    str(step.get("execution_group_id") or ""),
                    str(step.get("connection_id") or ""),
                    str(step.get("connection_name") or ""),
                    str(step.get("db_type") or "DWS"),
                    str(step.get("schema_name") or "public"),
                    str(step.get("table_name") or ""),
                    int(first_ch.get("ordinal_position") or 0),
                    str(first_ch.get("after_col_name") or ""),
                    str(first_ch.get("after_col_type") or ""),
                    str(first_ch.get("after_col_comment") or ""),
                    str(first_ch.get("before_col_name") or ""),
                    str(first_ch.get("before_col_type") or ""),
                    str(first_ch.get("before_col_comment") or ""),
                    mode_used,
                    str(step.get("backup_table_name") or ""),
                    executed_sql,
                    int(change_ids[0]),
                    note,
                    now,
                ),
            )
            audit_id = int(cur.lastrowid or 0)
            ph = ",".join("?" for _ in change_ids)
            conn.execute(
                f"""
                UPDATE migration_change_logs
                SET status = 'ROLLED_BACK',
                    rolled_back_by_id = ?,
                    rolled_back_at = ?
                WHERE id IN ({ph}) AND status = 'APPLIED'
                """,
                (audit_id, now, *change_ids),
            )
            return audit_id

    def execute_rollback(
        self,
        *,
        checkpoint_id: Optional[int] = None,
        change_ids: Optional[List[int]] = None,
        prefer_backup_table: bool = True,
        include_blocking: bool = False,
        progress_cb: ProgressCallback = noop_progress,
    ) -> Dict[str, Any]:
        t_start = time.perf_counter()
        rollback_batch_id = f"rb_{uuid.uuid4().hex[:10]}"
        report = progress_cb or noop_progress
        report(12.0, "生成回滚执行计划", "正在核验回滚顺序、冲突与备份表状态...", 0, 1)
        plan = self.preview_rollback(
            checkpoint_id=checkpoint_id,
            change_ids=change_ids,
            prefer_backup_table=prefer_backup_table,
            include_blocking=include_blocking,
        )
        if plan["has_conflict"]:
            raise ValueError(plan["conflict_message"] or "存在较新的依赖变更冲突，请先处理后再回滚")
        steps: List[Dict[str, Any]] = plan["steps"]
        if not steps:
            raise ValueError("当前范围内没有可回滚的生效变更记录")

        for s in steps:
            if not s["can_execute_online"]:
                cname = s.get("connection_name") or s.get("connection_id") or "未知连接"
                raise ValueError(
                    f"数据源 [{cname}]（{s.get('db_type') or 'DB'}）暂不支持在线直连自动回滚，请复制预览回滚 SQL 手工执行"
                )

        total_steps = len(steps)
        completed_steps = 0
        rolled_back_change_count = 0
        touched_steps: List[Dict[str, Any]] = []
        step_results: List[Dict[str, Any]] = []
        failed_step_info: Optional[Dict[str, Any]] = None
        err_message = ""
        failed_idx = -1

        for idx, step in enumerate(steps, start=1):
            step_t0 = time.perf_counter()
            pct = 18.0 + 68.0 * ((idx - 1) / max(1, total_steps))
            report(
                pct,
                "按逆序执行物理回滚",
                f"[{idx}/{total_steps}] 正在回滚 {step['summary_text']}...",
                idx - 1,
                total_steps,
            )
            eng, _prof = self._get_engine_for_connection(step["connection_id"])
            mode_planned = step["mode"]
            mode_used = mode_planned
            try:
                bak_name = str(step.get("backup_table_name") or "").strip()
                if mode_used == "BACKUP_SWAP" and bak_name:
                    if not eng.check_table_exists(step["schema_name"], bak_name):
                        mode_used = "REVERSE_ALTER"

                if mode_used == "BACKUP_SWAP":
                    rb_res = eng.execute_rollback_from_backup_table(
                        schema_name=step["schema_name"],
                        table_name=step["table_name"],
                        backup_table_name=bak_name,
                    )
                    exec_sql = str(rb_res.get("executed_sql") or step["rollback_sql"])
                else:
                    exec_sql_parts: List[str] = []
                    for ch in step.get("changes_preview") or []:
                        rb_res = eng.execute_rollback_direct_alter(
                            schema_name=step["schema_name"],
                            table_name=step["table_name"],
                            before_col_name=ch["before_col_name"],
                            before_col_type=ch["before_col_type"],
                            before_col_comment=ch["before_col_comment"],
                            after_col_name=ch["after_col_name"],
                            after_col_type=ch["after_col_type"],
                            after_col_comment=ch["after_col_comment"],
                            expected_ordinal=int(ch.get("ordinal_position") or 0),
                        )
                        exec_sql_parts.append(str(rb_res.get("executed_sql") or ""))
                    exec_sql = "\n".join(p for p in exec_sql_parts if p)

                self._mark_changes_rolled_back(
                    step=step,
                    executed_sql=exec_sql,
                    mode_used=mode_used,
                    checkpoint_id=checkpoint_id,
                    rollback_batch_id=rollback_batch_id,
                )
                self.ctx.store.add_log(
                    "SUCCESS",
                    f"{step['schema_name']}.{step['table_name']} (回滚)",
                    f"已完成回滚步骤 [{step['summary_text']}] ({mode_used})",
                    exec_sql,
                )
                renames = [
                    (ch["after_col_name"], ch["before_col_name"])
                    for ch in (step.get("changes_preview") or [])
                    if clean_identifier_input(ch["after_col_name"]).lower()
                    != clean_identifier_input(ch["before_col_name"]).lower()
                ]
                touched_steps.append(
                    {
                        "connection_id": step["connection_id"],
                        "schema_name": step["schema_name"],
                        "table_name": step["table_name"],
                        "renames": renames,
                    }
                )
                step_dur_ms = int((time.perf_counter() - step_t0) * 1000)
                step_results.append(
                    {
                        "step_index": idx,
                        "status": "COMPLETED",
                        "connection_id": step["connection_id"],
                        "connection_name": step.get("connection_name") or step["connection_id"],
                        "schema_name": step["schema_name"],
                        "table_name": step["table_name"],
                        "summary_text": step["summary_text"],
                        "mode_planned": mode_planned,
                        "mode_used": mode_used,
                        "mode_label": strategy_cn(mode_used),
                        "degraded_from_backup": mode_planned == "BACKUP_SWAP" and mode_used != "BACKUP_SWAP",
                        "change_ids": list(step.get("change_ids") or []),
                        "change_count": len(step.get("change_ids") or []),
                        "executed_sql": exec_sql,
                        "duration_ms": step_dur_ms,
                        "error": "",
                    }
                )
                completed_steps += 1
                rolled_back_change_count += len(step.get("change_ids") or [])
            except Exception as exc:
                err_message = str(exc).strip() or "回滚执行失败"
                step_dur_ms = int((time.perf_counter() - step_t0) * 1000)
                failed_idx = idx
                failed_step_info = {
                    "step_index": idx,
                    "summary_text": step["summary_text"],
                    "schema_name": step["schema_name"],
                    "table_name": step["table_name"],
                    "error": err_message,
                }
                step_results.append(
                    {
                        "step_index": idx,
                        "status": "FAILED",
                        "connection_id": step["connection_id"],
                        "connection_name": step.get("connection_name") or step["connection_id"],
                        "schema_name": step["schema_name"],
                        "table_name": step["table_name"],
                        "summary_text": step["summary_text"],
                        "mode_planned": mode_planned,
                        "mode_used": mode_used,
                        "mode_label": strategy_cn(mode_used),
                        "degraded_from_backup": mode_planned == "BACKUP_SWAP" and mode_used != "BACKUP_SWAP",
                        "change_ids": list(step.get("change_ids") or []),
                        "change_count": len(step.get("change_ids") or []),
                        "executed_sql": step.get("rollback_sql", ""),
                        "duration_ms": step_dur_ms,
                        "error": err_message,
                    }
                )
                self.ctx.store.add_log(
                    "ERROR",
                    f"{step['schema_name']}.{step['table_name']} (回滚断点)",
                    f"第 {idx}/{total_steps} 步回滚中断（已保留断点，前面 {completed_steps} 步已生效）：{err_message}",
                    step.get("rollback_sql", ""),
                )
                break

        # 记录剩余未执行的断点步骤
        remaining_change_ids: List[int] = []
        remaining_sql_parts: List[str] = []
        if failed_idx > 0:
            for rem_idx in range(failed_idx, total_steps + 1):
                rem_step = steps[rem_idx - 1]
                for rcid in rem_step.get("change_ids") or []:
                    if int(rcid) not in remaining_change_ids:
                        remaining_change_ids.append(int(rcid))
                remaining_sql_parts.append(
                    f"-- Step {rem_idx}: {rem_step['summary_text']} [{rem_step['mode_label']}]\n{rem_step.get('rollback_sql', '')}"
                )
                if rem_idx > failed_idx:
                    step_results.append(
                        {
                            "step_index": rem_idx,
                            "status": "PENDING",
                            "connection_id": rem_step["connection_id"],
                            "connection_name": rem_step.get("connection_name") or rem_step["connection_id"],
                            "schema_name": rem_step["schema_name"],
                            "table_name": rem_step["table_name"],
                            "summary_text": rem_step["summary_text"],
                            "mode_planned": rem_step["mode"],
                            "mode_used": rem_step["mode"],
                            "mode_label": strategy_cn(rem_step["mode"]),
                            "degraded_from_backup": False,
                            "change_ids": list(rem_step.get("change_ids") or []),
                            "change_count": len(rem_step.get("change_ids") or []),
                            "executed_sql": rem_step.get("rollback_sql", ""),
                            "duration_ms": 0,
                            "error": "",
                        }
                    )

        remaining_rollback_sql = "\n\n".join(remaining_sql_parts)
        affected_tables = {
            (s["connection_id"], s["schema_name"].lower(), s["table_name"].lower())
            for s in steps
        }

        sync_meta: Dict[str, Any] = {"table_stats_by_conn": {}, "rolled_back_tables": []}
        if touched_steps:
            report(
                90.0,
                "还原字段绑标与刷新队列",
                "正在逆向还原已回滚表的字段标准绑定并刷新队列核验状态...",
                completed_steps,
                total_steps,
            )
            sync_meta = self._post_rollback_sync(touched_steps)

        ws_state = self.get_workspace_state()
        self._attach_post_migration_sync_state(ws_state, sync_meta)
        changelog_state = self.list_changelog_state()
        duration_ms = int((time.perf_counter() - t_start) * 1000)

        if failed_step_info is not None:
            warn_msg = (
                f"回滚在第 {failed_step_info['step_index']}/{total_steps} 步遇到异常已停止（保留断点）："
                f"{err_message}；此前已完成 {completed_steps} 步（共 {rolled_back_change_count} 条变更已回滚），修复问题后可继续回滚剩余项。"
            )
            return {
                "ok": False,
                "partial_rolled_back": completed_steps > 0,
                "rollback_batch_id": rollback_batch_id,
                "duration_ms": duration_ms,
                "completed_steps": completed_steps,
                "total_steps": total_steps,
                "affected_table_count": len(affected_tables),
                "rolled_back_change_count": rolled_back_change_count,
                "step_results": step_results,
                "remaining_change_ids": remaining_change_ids,
                "remaining_rollback_sql": remaining_rollback_sql,
                "failed_step": failed_step_info,
                "error": err_message,
                "warning": warn_msg,
                "workspace_state": ws_state,
                "changelog_state": changelog_state,
                "table_stats_by_conn": sync_meta.get("table_stats_by_conn", {}),
            }

        ok_msg = f"回滚完成：共逆序执行 {completed_steps} 步，已恢复 {rolled_back_change_count} 条落标变更并同步还原字段绑标与队列状态。"
        report(98.5, "回滚与状态同步完成", ok_msg, total_steps, total_steps)
        return {
            "ok": True,
            "partial_rolled_back": False,
            "rollback_batch_id": rollback_batch_id,
            "duration_ms": duration_ms,
            "completed_steps": completed_steps,
            "total_steps": total_steps,
            "affected_table_count": len(affected_tables),
            "rolled_back_change_count": rolled_back_change_count,
            "step_results": step_results,
            "remaining_change_ids": [],
            "remaining_rollback_sql": "",
            "message": ok_msg,
            "workspace_state": ws_state,
            "changelog_state": changelog_state,
            "table_stats_by_conn": sync_meta.get("table_stats_by_conn", {}),
        }

    def _compute_effective_column_mappings(
        self, logs_asc: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """按表折叠生效中的变更链（A→B→C 归并为一个净映射 A→C），供下期 SQL 智能改写底座消费."""
        table_chains: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
        for r in logs_asc:
            if r["event_type"] != "MIGRATION" or r["status"] != "APPLIED":
                continue
            cid = r["connection_id"]
            sch = clean_identifier_input(r["schema_name"]) or "public"
            tbl = clean_identifier_input(r["table_name"])
            tkey = (cid, sch.lower(), tbl.lower())
            chains = table_chains.setdefault(tkey, [])

            b_name = clean_identifier_input(r["before_col_name"]) or r["before_col_name"]
            a_name = clean_identifier_input(r["after_col_name"]) or r["after_col_name"]
            matched = None
            for item in chains:
                if item["current_col_name"].lower() == b_name.lower():
                    matched = item
                    break
            if matched is not None:
                matched["current_col_name"] = a_name
                matched["current_col_type"] = r["after_col_type"] or matched["current_col_type"]
                matched["current_col_comment"] = r["after_col_comment"]
                if r["std_code"]:
                    matched["std_code"] = r["std_code"]
                matched["change_ids"].append(r["id"])
                matched["latest_change_at"] = r["created_at"]
                if r["risk_rank"] < matched["highest_risk_rank"]:
                    matched["highest_risk_rank"] = r["risk_rank"]
                    matched["highest_risk_level"] = r["risk_level"]
            else:
                chains.append(
                    {
                        "connection_id": cid,
                        "connection_name": r["connection_name"],
                        "db_type": r["db_type"],
                        "schema_name": sch,
                        "table_name": tbl,
                        "original_col_name": b_name,
                        "original_col_type": r["before_col_type"],
                        "original_col_comment": r["before_col_comment"],
                        "current_col_name": a_name,
                        "current_col_type": r["after_col_type"],
                        "current_col_comment": r["after_col_comment"],
                        "std_code": r["std_code"],
                        "highest_risk_level": r["risk_level"],
                        "highest_risk_rank": r["risk_rank"],
                        "change_ids": [r["id"]],
                        "latest_change_at": r["created_at"],
                    }
                )

        result: List[Dict[str, Any]] = []
        for chains in table_chains.values():
            for entry in chains:
                entry["name_changed"] = (
                    entry["original_col_name"].lower() != entry["current_col_name"].lower()
                )
                entry["type_changed"] = normalize_dws_type(
                    entry["original_col_type"]
                ) != normalize_dws_type(entry["current_col_type"])
                entry["comment_changed"] = (
                    entry["original_col_comment"] != entry["current_col_comment"]
                )
                result.append(entry)
        return result

    def export_changelog_json_bytes(
        self,
        *,
        connection_id: str = "",
        only_applied: bool = True,
    ) -> bytes:
        """导出供下期 SQL 智能改写引擎及外部系统使用的标准结构化变更台账 JSON."""
        self._ensure_changelog_tables()
        eff_cid = (connection_id or "").strip()
        with self.ctx.store.module_db(scope="workspace") as conn:
            logs_asc = [
                _format_log_row(r)
                for r in conn.execute(
                    "SELECT * FROM migration_change_logs ORDER BY id ASC"
                ).fetchall()
            ]
            checkpoints = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM migration_checkpoints ORDER BY id ASC"
                ).fetchall()
            ]

        if eff_cid:
            logs_asc = [r for r in logs_asc if r["connection_id"] == eff_cid]
            checkpoints = [
                cp
                for cp in checkpoints
                if not str(cp.get("connection_id") or "").strip()
                or cp["connection_id"] == eff_cid
            ]

        effective_mappings = self._compute_effective_column_mappings(logs_asc)
        exported_changes = (
            [
                r
                for r in logs_asc
                if r["event_type"] == "MIGRATION" and r["status"] == "APPLIED"
            ]
            if only_applied
            else logs_asc
        )
        payload = {
            "schema_version": "1.0",
            "exported_at": _now_ts(),
            "connection_filter": eff_cid,
            "only_applied": bool(only_applied),
            "checkpoints": checkpoints,
            "effective_column_mappings": effective_mappings,
            "changes": exported_changes,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")

    def build_changelog_excel_filename(
        self,
        *,
        connection_id: str = "",
        since_checkpoint_id: Optional[int] = None,
        change_ids: Optional[List[int]] = None,
    ) -> str:
        """生成语义化导出文件名：DataOG_落标变更清单_<数据源或全工作区>[_自<还原点>]_<YYYYMMDD>.xlsx."""
        def _safe(raw: str, max_len: int = 28) -> str:
            cleaned = re.sub(r'[\\/:*?"<>|\r\n\s]+', "_", str(raw or "")).strip("._")
            return cleaned[:max_len]

        eff_cid = (connection_id or "").strip()
        conn_part = "全工作区"
        if eff_cid:
            prof = self.ctx.connection_hub.get_profile(eff_cid)
            conn_part = _safe(prof.name if prof else eff_cid) or "指定数据源"

        cp_part = ""
        if since_checkpoint_id is not None:
            try:
                with self.ctx.store.module_db(scope="workspace") as conn:
                    row = conn.execute(
                        "SELECT name FROM migration_checkpoints WHERE id = ?",
                        (int(since_checkpoint_id),),
                    ).fetchone()
                if row and row["name"]:
                    cp_part = f"_自{_safe(row['name'], 24)}"
                else:
                    cp_part = f"_自CP{int(since_checkpoint_id)}"
            except Exception:
                cp_part = f"_自CP{int(since_checkpoint_id)}"
        elif change_ids:
            cp_part = f"_已选{len(change_ids)}项"

        today = datetime.datetime.now().strftime("%Y%m%d")
        return f"DataOG_落标变更清单_{conn_part}{cp_part}_{today}.xlsx"

    def export_changelog_excel_bytes(
        self,
        *,
        connection_id: str = "",
        since_checkpoint_id: Optional[int] = None,
        change_ids: Optional[List[int]] = None,
        scope: str = "all",
        risk_level: str = "",
        status: str = "",
        keyword: str = "",
        sheets: str = "",
        include_collab_cols: bool = True,
        progress_cb: ProgressCallback = noop_progress,
    ) -> bytes:
        """导出美观、可编辑的 5-Sheet 落标变更日志工作簿 (.xlsx)."""
        report = progress_cb or noop_progress
        report(15.0, "读取变更台账与元数据", "正在汇总变更日志、还原点、表中文名与标准名称...", 0, 1)
        self._ensure_changelog_tables()
        eff_cid = (connection_id or "").strip()
        eff_scope = (scope or "all").strip().lower()
        eff_risk = (risk_level or "").strip().upper()
        eff_status = (status or "").strip().upper()
        kw = (keyword or "").strip().lower()
        req_id_set = {int(x) for x in (change_ids or []) if int(x) > 0}
        enrich_maps = self._load_changelog_enrichment_maps()

        with self.ctx.store.module_db(scope="workspace") as conn:
            all_logs_desc = [
                self._enrich_log_row(_format_log_row(r), enrich_maps)
                for r in conn.execute(
                    "SELECT * FROM migration_change_logs ORDER BY id DESC"
                ).fetchall()
            ]
            cps_raw = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM migration_checkpoints ORDER BY id DESC"
                ).fetchall()
            ]

        cp_label = "全部历史"
        anchor_id = 0
        cp_cid = ""
        if since_checkpoint_id is not None:
            hit_cp = next(
                (cp for cp in cps_raw if int(cp["id"]) == int(since_checkpoint_id)),
                None,
            )
            if hit_cp is None:
                raise ValueError(f"未找到 ID={since_checkpoint_id} 的 Checkpoint")
            anchor_id = int(hit_cp.get("anchor_log_id") or 0)
            cp_cid = str(hit_cp.get("connection_id") or "").strip()
            cp_label = str(hit_cp.get("name") or f"Checkpoint #{since_checkpoint_id}")

        # 过滤审计日志集
        scoped_logs: List[Dict[str, Any]] = []
        for r in all_logs_desc:
            if eff_cid and r["connection_id"] != eff_cid:
                continue
            if since_checkpoint_id is not None:
                if r["id"] <= anchor_id:
                    continue
                if cp_cid and r["connection_id"] != cp_cid:
                    continue
            if req_id_set and int(r["id"]) not in req_id_set:
                continue
            if eff_scope == "applied":
                if r["event_type"] != "MIGRATION" or r["status"] != "APPLIED":
                    continue
            if eff_risk and eff_risk != "ALL":
                if r["event_type"] != "MIGRATION" or r["risk_level"].upper() != eff_risk:
                    continue
            if eff_status and eff_status != "ALL":
                if eff_status == "ROLLBACK_EVENT":
                    if r["event_type"] != "ROLLBACK":
                        continue
                else:
                    if r["event_type"] != "MIGRATION" or r["status"] != eff_status:
                        continue
            if kw:
                haystack = " ".join(
                    [
                        r.get("schema_name", ""),
                        r.get("table_name", ""),
                        r.get("table_comment", ""),
                        r.get("before_col_name", ""),
                        r.get("after_col_name", ""),
                        r.get("before_col_type", ""),
                        r.get("after_col_type", ""),
                        r.get("before_col_comment", ""),
                        r.get("after_col_comment", ""),
                        r.get("std_code", ""),
                        r.get("std_cn_name", ""),
                        r.get("backup_table_name", ""),
                        r.get("note", ""),
                    ]
                ).lower()
                if kw not in haystack:
                    continue
            scoped_logs.append(r)

        report(50.0, "折叠净变更与构建汇总", "正在折叠生效变更链、计算净风险与按表汇总...", 0, 1)
        effective_rows = self._build_effective_change_rows(
            list(reversed(scoped_logs)), enrich_maps
        )

        # 构建带状态与风险构成的 Checkpoint 快照列表
        checkpoints_desc: List[Dict[str, Any]] = []
        for cp in cps_raw:
            c_cid = str(cp.get("connection_id") or "").strip()
            if eff_cid and c_cid and c_cid != eff_cid:
                continue
            c_anchor = int(cp.get("anchor_log_id") or 0)
            since_applied = 0
            since_risks = {"L1": 0, "L2": 0, "L3": 0, "L4": 0}
            for r in all_logs_desc:
                if (
                    r["id"] > c_anchor
                    and r["event_type"] == "MIGRATION"
                    and r["status"] == "APPLIED"
                    and (not c_cid or r["connection_id"] == c_cid)
                ):
                    since_applied += 1
                    rl = r["risk_level"]
                    if rl in since_risks:
                        since_risks[rl] += 1
            cp_out = dict(cp)
            cp_out["id"] = int(cp["id"])
            cp_out["anchor_log_id"] = c_anchor
            cp_out["auto_created"] = bool(cp["auto_created"])
            cp_out["changes_since_count"] = since_applied
            cp_out["risk_counts_since"] = since_risks
            checkpoints_desc.append(cp_out)

        conn_label = "全部数据源"
        if eff_cid:
            prof = self.ctx.connection_hub.get_profile(eff_cid)
            conn_label = f"{prof.name} ({prof.db_type})" if prof else eff_cid

        scope_labels = {
            "all": "全部历史记录",
            "applied": "仅生效净变更",
            "filtered": "当前筛选范围",
        }
        scope_label = (
            f"已勾选 {len(req_id_set)} 条记录"
            if req_id_set
            else scope_labels.get(eff_scope, "全部历史记录")
        )
        ws_name = "默认工作区"
        try:
            active_ws = self.ctx.workspace_manager.get_active_workspace()
            if active_ws and active_ws.get("name"):
                ws_name = str(active_ws["name"])
        except Exception:
            pass

        sheet_keys = (
            [s.strip().lower() for s in str(sheets or "").split(",") if s.strip()]
            if str(sheets or "").strip()
            else list(ALL_SHEET_KEYS)
        )

        report(78.0, "渲染美观 Excel 工作簿", "正在应用分组表头、差异高亮、下拉校验与打印排版...", 0, 1)
        raw = build_changelog_workbook_bytes(
            effective_rows=effective_rows,
            log_rows_desc=scoped_logs,
            checkpoints_desc=checkpoints_desc,
            meta={
                "workspace_name": ws_name,
                "connection_label": conn_label,
                "checkpoint_label": cp_label,
                "scope_label": scope_label,
                "exported_at": _now_ts(),
            },
            include_sheets=sheet_keys,
            include_collab_cols=bool(include_collab_cols),
        )
        report(98.0, "导出完成", f"已生成落标变更清单 ({len(effective_rows)} 条净变更 / {len(scoped_logs)} 条日志)", 1, 1)
        return raw
