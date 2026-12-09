"""数据比对 v5.0.0 — 链路管理、表对扩展、智能自动配对、核对回执与血缘会话存储混入类.

严格遵循 Data.O.G 三层分离存储规范：
- `cmp_links` 注册至 `scope="workspace"`，随 `.dataog.db` 工作区导出/导入/合并与 Git/SVN 自动分片同步；
- `cmp_reconcile_runs`、`cmp_reconcile_items`、`cmp_lineage_sessions` 注册至 `scope="private"`，保留于本地私有库；
- 自动将旧工作区中 `link_id = ''` 的历史 `cross_table_bindings` 无损关联至默认链路，零破坏旧数据。
"""

from __future__ import annotations

import datetime
import json
import re
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

from core.platform.dialects import clean_identifier_input
from modules.cross_comparator.whitelist import WhitelistConfig, parse_json_safe


CMP_LINKS_DDL = """
CREATE TABLE IF NOT EXISTS cmp_links (
    link_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    link_mode TEXT NOT NULL DEFAULT 'cross_db',
    source_connection_id TEXT NOT NULL DEFAULT '',
    target_connection_id TEXT NOT NULL DEFAULT '',
    default_source_schema TEXT NOT NULL DEFAULT '',
    default_target_schema TEXT NOT NULL DEFAULT '',
    whitelist_json TEXT NOT NULL DEFAULT '{}',
    default_filter_sql TEXT NOT NULL DEFAULT '',
    default_params_json TEXT NOT NULL DEFAULT '{}',
    notes TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

CMP_RECONCILE_RUNS_DDL = """
CREATE TABLE IF NOT EXISTS cmp_reconcile_runs (
    run_id TEXT PRIMARY KEY,
    batch_code TEXT NOT NULL,
    link_id TEXT NOT NULL DEFAULT '',
    link_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    engine_mode TEXT NOT NULL DEFAULT 'auto',
    params_json TEXT NOT NULL DEFAULT '{}',
    whitelist_json TEXT NOT NULL DEFAULT '{}',
    filter_sql TEXT NOT NULL DEFAULT '',
    source_filter_sql TEXT NOT NULL DEFAULT '',
    target_filter_sql TEXT NOT NULL DEFAULT '',
    total_tables INTEGER NOT NULL DEFAULT 0,
    completed_tables INTEGER NOT NULL DEFAULT 0,
    passed_tables INTEGER NOT NULL DEFAULT 0,
    diff_tables INTEGER NOT NULL DEFAULT 0,
    failed_tables INTEGER NOT NULL DEFAULT 0,
    total_rows_source INTEGER NOT NULL DEFAULT 0,
    total_rows_target INTEGER NOT NULL DEFAULT 0,
    total_diff_rows INTEGER NOT NULL DEFAULT 0,
    total_exempt_cells INTEGER NOT NULL DEFAULT 0,
    progress_pct REAL NOT NULL DEFAULT 0.0,
    current_stage TEXT NOT NULL DEFAULT '',
    current_table TEXT NOT NULL DEFAULT '',
    elapsed_ms REAL NOT NULL DEFAULT 0.0,
    sha256_digest TEXT NOT NULL DEFAULT '',
    summary_json TEXT NOT NULL DEFAULT '{}',
    error_message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_cmp_reconcile_runs_created
    ON cmp_reconcile_runs (created_at DESC);
"""

CMP_RECONCILE_ITEMS_DDL = """
CREATE TABLE IF NOT EXISTS cmp_reconcile_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    std_table_key TEXT NOT NULL,
    source_ref TEXT NOT NULL DEFAULT '',
    target_ref TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    engine_used TEXT NOT NULL DEFAULT '',
    key_columns_json TEXT NOT NULL DEFAULT '[]',
    row_count_source INTEGER NOT NULL DEFAULT 0,
    row_count_target INTEGER NOT NULL DEFAULT 0,
    matched_rows INTEGER NOT NULL DEFAULT 0,
    only_in_source_count INTEGER NOT NULL DEFAULT 0,
    only_in_target_count INTEGER NOT NULL DEFAULT 0,
    value_diff_rows INTEGER NOT NULL DEFAULT 0,
    dup_key_source INTEGER NOT NULL DEFAULT 0,
    dup_key_target INTEGER NOT NULL DEFAULT 0,
    exempt_cell_count INTEGER NOT NULL DEFAULT 0,
    exempt_by_rule_json TEXT NOT NULL DEFAULT '{}',
    col_stats_json TEXT NOT NULL DEFAULT '[]',
    diff_samples_json TEXT NOT NULL DEFAULT '[]',
    bucket_summary_json TEXT NOT NULL DEFAULT '{}',
    sql_evidence_json TEXT NOT NULL DEFAULT '{}',
    error_message TEXT NOT NULL DEFAULT '',
    elapsed_ms REAL NOT NULL DEFAULT 0.0,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cmp_reconcile_items_run
    ON cmp_reconcile_items (run_id, id);
"""

CMP_LINEAGE_SESSIONS_DDL = """
CREATE TABLE IF NOT EXISTS cmp_lineage_sessions (
    session_id TEXT PRIMARY KEY,
    link_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    dialect TEXT NOT NULL DEFAULT 'DWS',
    target_schema TEXT NOT NULL DEFAULT '',
    target_table TEXT NOT NULL DEFAULT '',
    stop_boundary TEXT NOT NULL DEFAULT '',
    provider_id TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft',
    scripts_json TEXT NOT NULL DEFAULT '[]',
    graph_json TEXT NOT NULL DEFAULT '{}',
    pending_requests_json TEXT NOT NULL DEFAULT '[]',
    resolved_mappings_json TEXT NOT NULL DEFAULT '[]',
    terminal_tables_json TEXT NOT NULL DEFAULT '[]',
    chat_history_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cmp_lineage_sessions_updated
    ON cmp_lineage_sessions (updated_at DESC);
"""


def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ensure_comparator_v5_schema(store: Any) -> None:
    """向 PlatformStateStore 幂等注册数据比对 v5.0 私有表（cmp_links 已纳入核心工作区表白名单）."""
    with store.module_db(scope="workspace") as conn:
        conn.executescript(CMP_LINKS_DDL)
    store.register_table_schema(
        "cmp_reconcile_runs",
        CMP_RECONCILE_RUNS_DDL,
        expected_columns=[
            ("source_filter_sql", "TEXT NOT NULL DEFAULT ''"),
            ("target_filter_sql", "TEXT NOT NULL DEFAULT ''"),
            ("completed_tables", "INTEGER NOT NULL DEFAULT 0"),
            ("progress_pct", "REAL NOT NULL DEFAULT 0.0"),
            ("current_stage", "TEXT NOT NULL DEFAULT ''"),
            ("current_table", "TEXT NOT NULL DEFAULT ''"),
            ("sha256_digest", "TEXT NOT NULL DEFAULT ''"),
        ],
        scope="private",
    )
    store.register_table_schema(
        "cmp_reconcile_items",
        CMP_RECONCILE_ITEMS_DDL,
        expected_columns=[
            ("exempt_by_rule_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("bucket_summary_json", "TEXT NOT NULL DEFAULT '{}'"),
        ],
        scope="private",
    )
    store.register_table_schema(
        "cmp_lineage_sessions",
        CMP_LINEAGE_SESSIONS_DDL,
        expected_columns=[
            ("terminal_tables_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("dialect", "TEXT NOT NULL DEFAULT 'DWS'"),
        ],
        scope="private",
    )


def _normalize_ident_for_fuzzy(name: str) -> str:
    """用于智能自动配对的归一化名：去下划线/引号/常见层前缀."""
    s = clean_identifier_input(name or "").lower()
    s = re.sub(r"^(?:ods|dwd|dws|ads|dim|tmp|stg|src|tgt|t|f)_", "", s)
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", s)


def _normalize_comment(text: str) -> str:
    s = str(text or "").strip().lower()
    s = re.sub(r"[\s_\-:：（）()\[\]【】,.，。/\\]+", "", s)
    return s


class _ComparatorV5StorageMixin:
    """链路、表对管理、智能配对与历史回执/血缘会话仓储能力."""

    DEFAULT_LINK_ID = "link_default"

    def _ensure_v5_tables(self) -> None:
        ensure_comparator_v5_schema(self.ctx.store)

    def ensure_default_link(self) -> Dict[str, Any]:
        """保证工作区至少存在一条默认链路，并自动吸纳旧版无 link_id 的历史映射表对."""
        self._ensure_v5_tables()
        src_cid = str(self.ctx.store.get_meta("cross_source_connection_id", "") or "")
        tgt_cid = str(self.ctx.store.get_meta("cross_target_connection_id", "") or "")
        src_prof = self.ctx.connection_hub.get_profile(src_cid) if src_cid else None
        tgt_prof = self.ctx.connection_hub.get_profile(tgt_cid) if tgt_cid else None

        with self.ctx.store.module_db(scope="workspace") as conn:
            rows = conn.execute(
                "SELECT * FROM cmp_links ORDER BY sort_order ASC, created_at ASC"
            ).fetchall()
            if not rows:
                now = _now_str()
                if src_prof and tgt_prof:
                    link_mode = "same_db" if src_prof.connection_id == tgt_prof.connection_id else "cross_db"
                    default_name = (
                        f"{src_prof.name} (同库比对)"
                        if link_mode == "same_db"
                        else f"{src_prof.name} → {tgt_prof.name}"
                    )
                else:
                    link_mode = "cross_db"
                    default_name = "默认比对链路"
                conn.execute(
                    """
                    INSERT INTO cmp_links (
                        link_id, name, link_mode,
                        source_connection_id, target_connection_id,
                        default_source_schema, default_target_schema,
                        whitelist_json, default_filter_sql, default_params_json,
                        notes, sort_order, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        self.DEFAULT_LINK_ID,
                        default_name,
                        link_mode,
                        src_prof.connection_id if src_prof else "",
                        tgt_prof.connection_id if tgt_prof else "",
                        src_prof.effective_default_schema() if src_prof else "",
                        tgt_prof.effective_default_schema() if tgt_prof else "",
                        json.dumps(WhitelistConfig().to_dict(), ensure_ascii=False),
                        "",
                        "{}",
                        "",
                        0,
                        now,
                        now,
                    ),
                )
                first_link_id = self.DEFAULT_LINK_ID
            else:
                first_link_id = str(rows[0]["link_id"])
                # 若默认链路连接尚未填但旧全局 meta 已设置，做一次平滑同步
                first = dict(rows[0])
                if first_link_id == self.DEFAULT_LINK_ID:
                    upd_src = first.get("source_connection_id") or (src_prof.connection_id if src_prof else "")
                    upd_tgt = first.get("target_connection_id") or (tgt_prof.connection_id if tgt_prof else "")
                    if upd_src != first.get("source_connection_id") or upd_tgt != first.get("target_connection_id"):
                        upd_mode = "same_db" if (upd_src and upd_src == upd_tgt) else "cross_db"
                        conn.execute(
                            """
                            UPDATE cmp_links
                            SET source_connection_id = ?, target_connection_id = ?, link_mode = ?, updated_at = ?
                            WHERE link_id = ?
                            """,
                            (upd_src, upd_tgt, upd_mode, _now_str(), first_link_id),
                        )

            # 无损将历史未归属链路的表对挂入首条链路
            conn.execute(
                "UPDATE cross_table_bindings SET link_id = ? WHERE TRIM(COALESCE(link_id, '')) = ''",
                (first_link_id,),
            )
            row = conn.execute("SELECT * FROM cmp_links WHERE link_id = ?", (first_link_id,)).fetchone()
            return self._hydrate_link_row(dict(row)) if row else {}

    def _hydrate_link_row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        src_cid = str(row.get("source_connection_id") or "")
        tgt_cid = str(row.get("target_connection_id") or "")
        src_prof = self.ctx.connection_hub.get_profile(src_cid) if src_cid else None
        tgt_prof = self.ctx.connection_hub.get_profile(tgt_cid) if tgt_cid else None
        wl = WhitelistConfig.from_dict(parse_json_safe(row.get("whitelist_json"), {})).to_dict()
        params = parse_json_safe(row.get("default_params_json"), {})
        if not isinstance(params, dict):
            params = {}
        eff_mode = str(row.get("link_mode") or "cross_db")
        if src_cid and tgt_cid and src_cid == tgt_cid:
            eff_mode = "same_db"
        return {
            "link_id": str(row.get("link_id") or ""),
            "name": str(row.get("name") or "未命名链路"),
            "link_mode": eff_mode,
            "source_connection_id": src_cid,
            "target_connection_id": tgt_cid,
            "source_connection_name": src_prof.name if src_prof else "",
            "target_connection_name": tgt_prof.name if tgt_prof else "",
            "source_db_type": src_prof.db_type if src_prof else "",
            "target_db_type": tgt_prof.db_type if tgt_prof else "",
            "default_source_schema": str(
                row.get("default_source_schema") or (src_prof.effective_default_schema() if src_prof else "")
            ),
            "default_target_schema": str(
                row.get("default_target_schema") or (tgt_prof.effective_default_schema() if tgt_prof else "")
            ),
            "whitelist": wl,
            "default_filter_sql": str(row.get("default_filter_sql") or ""),
            "default_params": params,
            "notes": str(row.get("notes") or ""),
            "sort_order": int(row.get("sort_order") or 0),
            "created_at": str(row.get("created_at") or ""),
            "updated_at": str(row.get("updated_at") or ""),
        }

    def list_links(self) -> List[Dict[str, Any]]:
        self.ensure_default_link()
        with self.ctx.store.module_db(scope="workspace") as conn:
            links = [
                self._hydrate_link_row(dict(r))
                for r in conn.execute(
                    "SELECT * FROM cmp_links ORDER BY sort_order ASC, created_at ASC"
                ).fetchall()
            ]
            counts_by_link: Dict[str, int] = {}
            for r in conn.execute(
                "SELECT link_id, COUNT(*) AS cnt FROM cross_table_bindings GROUP BY link_id"
            ).fetchall():
                counts_by_link[str(r["link_id"] or "")] = int(r["cnt"] or 0)
        for lk in links:
            lk["pair_count"] = counts_by_link.get(lk["link_id"], 0)
        return links

    def get_link(self, link_id: str) -> Optional[Dict[str, Any]]:
        self.ensure_default_link()
        lid = (link_id or "").strip()
        if not lid:
            return None
        with self.ctx.store.module_db(scope="workspace") as conn:
            row = conn.execute("SELECT * FROM cmp_links WHERE link_id = ?", (lid,)).fetchone()
            if not row:
                return None
            out = self._hydrate_link_row(dict(row))
            cnt = conn.execute(
                "SELECT COUNT(*) FROM cross_table_bindings WHERE link_id = ?", (lid,)
            ).fetchone()
            out["pair_count"] = int(cnt[0] if cnt else 0)
            return out

    def resolve_active_link(self, link_id: Optional[str] = None) -> Dict[str, Any]:
        """解析当前激活链路（优先入参，其次最近使用 meta，最后默认首条链路）."""
        self.ensure_default_link()
        req_id = (link_id or "").strip()
        if req_id:
            found = self.get_link(req_id)
            if found:
                return found
        saved_id = str(self.ctx.store.get_meta("cmp_active_link_id", "") or "").strip()
        if saved_id:
            found = self.get_link(saved_id)
            if found:
                return found
        links = self.list_links()
        return links[0] if links else self.ensure_default_link()

    def create_link(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.ensure_default_link()
        name = str(payload.get("name") or "").strip()
        src_cid = str(payload.get("source_connection_id") or "").strip()
        tgt_cid = str(payload.get("target_connection_id") or "").strip()
        link_mode = str(payload.get("link_mode") or "").strip().lower()
        if link_mode == "same_db" and src_cid and not tgt_cid:
            tgt_cid = src_cid
        if link_mode not in ("cross_db", "same_db"):
            link_mode = "same_db" if (src_cid and src_cid == tgt_cid) else "cross_db"
        if link_mode == "same_db" and src_cid:
            tgt_cid = src_cid

        src_prof = self.ctx.connection_hub.get_profile(src_cid) if src_cid else None
        tgt_prof = self.ctx.connection_hub.get_profile(tgt_cid) if tgt_cid else None
        if not name:
            if link_mode == "same_db" and src_prof:
                s_sch = str(payload.get("default_source_schema") or "").strip()
                t_sch = str(payload.get("default_target_schema") or "").strip()
                if s_sch and t_sch and s_sch != t_sch:
                    name = f"{src_prof.name} · {s_sch} → {t_sch}"
                else:
                    name = f"{src_prof.name} (同库比对)"
            elif src_prof and tgt_prof:
                name = f"{src_prof.name} → {tgt_prof.name}"
            else:
                name = "新建比对链路"

        wl = WhitelistConfig.from_dict(payload.get("whitelist")).to_dict()
        params = payload.get("default_params") if isinstance(payload.get("default_params"), dict) else {}
        lid = f"link_{uuid.uuid4().hex[:10]}"
        now = _now_str()
        with self.ctx.store.module_db(scope="workspace") as conn:
            max_ord = conn.execute("SELECT COALESCE(MAX(sort_order), 0) FROM cmp_links").fetchone()[0]
            conn.execute(
                """
                INSERT INTO cmp_links (
                    link_id, name, link_mode,
                    source_connection_id, target_connection_id,
                    default_source_schema, default_target_schema,
                    whitelist_json, default_filter_sql, default_params_json,
                    notes, sort_order, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lid,
                    name[:80],
                    link_mode,
                    src_cid,
                    tgt_cid,
                    str(payload.get("default_source_schema") or (src_prof.effective_default_schema() if src_prof else "")).strip(),
                    str(payload.get("default_target_schema") or (tgt_prof.effective_default_schema() if tgt_prof else "")).strip(),
                    json.dumps(wl, ensure_ascii=False),
                    str(payload.get("default_filter_sql") or "").strip(),
                    json.dumps(params, ensure_ascii=False),
                    str(payload.get("notes") or "").strip()[:500],
                    int(max_ord or 0) + 1,
                    now,
                    now,
                ),
            )
        self.activate_link(lid)
        return self.get_link(lid) or {}

    def update_link(self, link_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        existing = self.get_link(link_id)
        if not existing:
            raise KeyError(f"未找到指定的比对链路: {link_id}")
        src_cid = str(
            payload["source_connection_id"]
            if "source_connection_id" in payload
            else existing["source_connection_id"]
        ).strip()
        tgt_cid = str(
            payload["target_connection_id"]
            if "target_connection_id" in payload
            else existing["target_connection_id"]
        ).strip()
        link_mode = str(payload.get("link_mode") or existing["link_mode"]).strip().lower()
        if link_mode not in ("cross_db", "same_db"):
            link_mode = "same_db" if (src_cid and src_cid == tgt_cid) else "cross_db"
        if link_mode == "same_db" and src_cid:
            tgt_cid = src_cid
        name = str(payload.get("name") or existing["name"]).strip()[:80]
        def_s_sch = str(
            payload["default_source_schema"]
            if "default_source_schema" in payload
            else existing["default_source_schema"]
        ).strip()
        def_t_sch = str(
            payload["default_target_schema"]
            if "default_target_schema" in payload
            else existing["default_target_schema"]
        ).strip()
        wl = (
            WhitelistConfig.from_dict(payload["whitelist"]).to_dict()
            if "whitelist" in payload and isinstance(payload["whitelist"], dict)
            else existing["whitelist"]
        )
        def_filter = str(
            payload["default_filter_sql"]
            if "default_filter_sql" in payload
            else existing["default_filter_sql"]
        ).strip()
        def_params = (
            dict(payload["default_params"])
            if "default_params" in payload and isinstance(payload["default_params"], dict)
            else existing["default_params"]
        )
        notes = str(payload["notes"] if "notes" in payload else existing["notes"]).strip()[:500]
        now = _now_str()
        with self.ctx.store.module_db(scope="workspace") as conn:
            conn.execute(
                """
                UPDATE cmp_links
                SET name = ?, link_mode = ?,
                    source_connection_id = ?, target_connection_id = ?,
                    default_source_schema = ?, default_target_schema = ?,
                    whitelist_json = ?, default_filter_sql = ?, default_params_json = ?,
                    notes = ?, updated_at = ?
                WHERE link_id = ?
                """,
                (
                    name,
                    link_mode,
                    src_cid,
                    tgt_cid,
                    def_s_sch,
                    def_t_sch,
                    json.dumps(wl, ensure_ascii=False),
                    def_filter,
                    json.dumps(def_params, ensure_ascii=False),
                    notes,
                    now,
                    link_id,
                ),
            )
        if str(self.ctx.store.get_meta("cmp_active_link_id", "") or "") == link_id:
            self.ctx.store.save_meta("cross_source_connection_id", src_cid)
            self.ctx.store.save_meta("cross_target_connection_id", tgt_cid)
        return self.get_link(link_id) or {}

    def activate_link(self, link_id: str) -> Dict[str, Any]:
        lk = self.get_link(link_id)
        if not lk:
            raise KeyError(f"未找到指定的比对链路: {link_id}")
        self.ctx.store.save_meta("cmp_active_link_id", lk["link_id"])
        self.ctx.store.save_meta("cross_source_connection_id", lk["source_connection_id"])
        self.ctx.store.save_meta("cross_target_connection_id", lk["target_connection_id"])
        return lk

    def delete_link(self, link_id: str, *, delete_pairs: bool = False) -> Dict[str, Any]:
        links = self.list_links()
        if len(links) <= 1:
            raise ValueError("工作区至少需保留一条比对链路，无法删除最后一条链路")
        target = next((x for x in links if x["link_id"] == link_id), None)
        if not target:
            raise KeyError(f"未找到指定的比对链路: {link_id}")
        fallback = next(x for x in links if x["link_id"] != link_id)
        with self.ctx.store.module_db(scope="workspace") as conn:
            if delete_pairs:
                keys = [
                    str(r["std_table_key"])
                    for r in conn.execute(
                        "SELECT std_table_key FROM cross_table_bindings WHERE link_id = ?", (link_id,)
                    ).fetchall()
                ]
                for k in keys:
                    conn.execute("DELETE FROM cross_column_bindings WHERE std_table_key = ?", (k,))
                conn.execute("DELETE FROM cross_table_bindings WHERE link_id = ?", (link_id,))
            else:
                conn.execute(
                    "UPDATE cross_table_bindings SET link_id = ? WHERE link_id = ?",
                    (fallback["link_id"], link_id),
                )
            conn.execute("DELETE FROM cmp_links WHERE link_id = ?", (link_id,))
        if str(self.ctx.store.get_meta("cmp_active_link_id", "") or "") == link_id:
            self.activate_link(fallback["link_id"])
        return {"ok": True, "deleted_link_id": link_id, "active_link_id": fallback["link_id"]}

    def list_link_pairs(self, link_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """列出指定链路（或全部）映射表对，并附带主键数、多源表标记及最近核对状态."""
        self.ensure_default_link()
        lid = (link_id or "").strip()
        all_tables = self.ctx.store.list_cross_tables()
        if lid:
            filtered = [t for t in all_tables if str(t.get("link_id") or "") == lid]
        else:
            filtered = list(all_tables)

        # 读取每个表对的多源表与主键列统计
        extra_by_key: Dict[str, Dict[str, Any]] = {}
        with self.ctx.store.module_db(scope="workspace") as conn:
            for r in conn.execute(
                """
                SELECT
                    std_table_key,
                    SUM(CASE WHEN TRIM(COALESCE(bound_source_col, '')) != '' AND TRIM(COALESCE(bound_target_col, '')) != '' THEN 1 ELSE 0 END) AS paired_count,
                    SUM(CASE WHEN COALESCE(is_key, 0) = 1 THEN 1 ELSE 0 END) AS key_col_count,
                    COUNT(DISTINCT NULLIF(TRIM(COALESCE(source_table_override, '')), '')) AS extra_source_tables
                FROM cross_column_bindings
                GROUP BY std_table_key
                """
            ).fetchall():
                extra_by_key[str(r["std_table_key"] or "").lower()] = {
                    "paired_count": int(r["paired_count"] or 0),
                    "key_col_count": int(r["key_col_count"] or 0),
                    "extra_source_tables": int(r["extra_source_tables"] or 0),
                }

        # 读取最近一次核对状态（从 private 库）
        latest_rec_by_key: Dict[str, Dict[str, Any]] = {}
        try:
            with self.ctx.store.module_db(scope="private") as pconn:
                for r in pconn.execute(
                    """
                    SELECT std_table_key, status, row_count_source, row_count_target,
                           only_in_source_count, only_in_target_count, value_diff_rows,
                           exempt_cell_count, updated_at, run_id
                    FROM cmp_reconcile_items
                    ORDER BY id DESC
                    LIMIT 500
                    """
                ).fetchall():
                    tk = str(r["std_table_key"] or "").lower()
                    if tk and tk not in latest_rec_by_key:
                        latest_rec_by_key[tk] = dict(r)
        except Exception:
            pass

        enriched: List[Dict[str, Any]] = []
        for t in filtered:
            tk = str(t.get("std_table_key") or "").lower()
            ext = extra_by_key.get(tk, {})
            key_cols = parse_json_safe(t.get("key_columns_json"), [])
            if not isinstance(key_cols, list):
                key_cols = []
            rec = latest_rec_by_key.get(tk)
            enriched.append(
                {
                    **t,
                    "paired_count": ext.get("paired_count", 0),
                    "key_columns": key_cols,
                    "key_col_count": max(len(key_cols), ext.get("key_col_count", 0)),
                    "is_multi_source": ext.get("extra_source_tables", 0) > 1,
                    "extra_source_tables": ext.get("extra_source_tables", 0),
                    "last_reconcile": rec,
                }
            )
        return enriched

    def delete_table_pair(self, std_table_key: str) -> Dict[str, Any]:
        t_key = clean_identifier_input(std_table_key or "").lower()
        if not t_key:
            raise ValueError("缺少要删除的表对标识")
        with self.ctx.store.module_db(scope="workspace") as conn:
            conn.execute("DELETE FROM cross_column_bindings WHERE std_table_key = ?", (t_key,))
            cur = conn.execute("DELETE FROM cross_table_bindings WHERE std_table_key = ?", (t_key,))
        return {"ok": True, "deleted_key": t_key, "deleted_count": int(cur.rowcount or 0)}

    def update_table_pair_config(self, std_table_key: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        t_key = clean_identifier_input(std_table_key or "").lower()
        existing = self.ctx.store.get_cross_table_binding(t_key)
        if not existing:
            raise KeyError(f"未找到指定的映射表对: {std_table_key}")
        key_cols = payload.get("key_columns")
        key_json = json.dumps([str(k).strip() for k in key_cols if str(k).strip()], ensure_ascii=False) if isinstance(key_cols, list) else None
        wl_ovr = payload.get("whitelist_override")
        wl_json = json.dumps(wl_ovr, ensure_ascii=False) if isinstance(wl_ovr, dict) else ("" if wl_ovr == "" else None)
        updated = self.ctx.store.upsert_cross_table_binding(
            t_key,
            std_schema_name=existing.get("std_schema_name") or "public",
            source_schema=str(payload.get("source_schema") or existing.get("source_schema") or ""),
            source_table=str(payload.get("source_table") or existing.get("source_table") or ""),
            target_schema=str(payload.get("target_schema") or existing.get("target_schema") or ""),
            target_table=str(payload.get("target_table") or existing.get("target_table") or ""),
            link_id=str(payload["link_id"]) if "link_id" in payload else None,
            key_columns_json=key_json,
            filter_sql=str(payload["filter_sql"]) if "filter_sql" in payload else None,
            source_filter_sql=str(payload["source_filter_sql"]) if "source_filter_sql" in payload else None,
            target_filter_sql=str(payload["target_filter_sql"]) if "target_filter_sql" in payload else None,
            whitelist_override_json=wl_json,
            notes=str(payload["notes"]) if "notes" in payload else None,
        )
        return {"ok": True, "table_binding": updated}

    def suggest_same_name_pairs(
        self,
        link_id: str,
        *,
        source_schema: str = "",
        target_schema: str = "",
        limit: int = 200,
    ) -> Dict[str, Any]:
        """按表名完全一致或去层前缀同名，批量推荐链路内的源→目标表对."""
        lk = self.resolve_active_link(link_id)
        src_cid = lk.get("source_connection_id") or ""
        tgt_cid = lk.get("target_connection_id") or ""
        if not src_cid or not tgt_cid:
            raise ValueError("当前链路尚未同时配置来源库与目标库连接")
        src_cat = self.ctx.metadata_hub.get_catalog_tree(src_cid, auto_refresh=False)
        tgt_cat = self.ctx.metadata_hub.get_catalog_tree(tgt_cid, auto_refresh=False)

        s_filter = clean_identifier_input(source_schema).lower()
        t_filter = clean_identifier_input(target_schema).lower()

        src_tbls = [
            t
            for t in (src_cat.get("tables") or [])
            if not s_filter or clean_identifier_input(str(t.get("schema_name") or "")).lower() == s_filter
        ]
        tgt_tbls = [
            t
            for t in (tgt_cat.get("tables") or [])
            if not t_filter or clean_identifier_input(str(t.get("schema_name") or "")).lower() == t_filter
        ]

        existing_pairs: Set[Tuple[str, str, str, str]] = set()
        for ep in self.list_link_pairs(lk["link_id"]):
            existing_pairs.add(
                (
                    clean_identifier_input(ep.get("source_schema") or "").lower(),
                    clean_identifier_input(ep.get("source_table") or "").lower(),
                    clean_identifier_input(ep.get("target_schema") or "").lower(),
                    clean_identifier_input(ep.get("target_table") or "").lower(),
                )
            )

        tgt_exact: Dict[str, List[Dict[str, Any]]] = {}
        tgt_fuzzy: Dict[str, List[Dict[str, Any]]] = {}
        for t in tgt_tbls:
            tn = clean_identifier_input(str(t.get("table_name") or "")).lower()
            if not tn:
                continue
            tgt_exact.setdefault(tn, []).append(t)
            fk = _normalize_ident_for_fuzzy(tn)
            if fk:
                tgt_fuzzy.setdefault(fk, []).append(t)

        suggestions: List[Dict[str, Any]] = []
        used_tgt: Set[Tuple[str, str]] = set()
        for s in src_tbls:
            s_sch = str(s.get("schema_name") or "")
            s_tbl = str(s.get("table_name") or "")
            sn = clean_identifier_input(s_tbl).lower()
            if not sn:
                continue
            matched_t = None
            reason = ""
            # 1) 精确同名
            for cand in tgt_exact.get(sn, []):
                cs = str(cand.get("schema_name") or "")
                ct = str(cand.get("table_name") or "")
                if src_cid == tgt_cid and cs.lower() == s_sch.lower() and ct.lower() == s_tbl.lower():
                    continue
                if (cs.lower(), ct.lower()) not in used_tgt:
                    matched_t = cand
                    reason = "同名精确匹配"
                    break
            # 2) 去层前缀同名（如 ods_cust -> dwd_cust）
            if matched_t is None:
                fk = _normalize_ident_for_fuzzy(sn)
                for cand in tgt_fuzzy.get(fk, []):
                    cs = str(cand.get("schema_name") or "")
                    ct = str(cand.get("table_name") or "")
                    if src_cid == tgt_cid and cs.lower() == s_sch.lower() and ct.lower() == s_tbl.lower():
                        continue
                    if (cs.lower(), ct.lower()) not in used_tgt:
                        matched_t = cand
                        reason = "去层前缀匹配"
                        break
            if matched_t is None:
                continue
            t_sch = str(matched_t.get("schema_name") or "")
            t_tbl = str(matched_t.get("table_name") or "")
            used_tgt.add((t_sch.lower(), t_tbl.lower()))
            already = (
                clean_identifier_input(s_sch).lower(),
                sn,
                clean_identifier_input(t_sch).lower(),
                clean_identifier_input(t_tbl).lower(),
            ) in existing_pairs
            suggestions.append(
                {
                    "source_schema": s_sch,
                    "source_table": s_tbl,
                    "source_comment": str(s.get("table_comment") or ""),
                    "target_schema": t_sch,
                    "target_table": t_tbl,
                    "target_comment": str(matched_t.get("table_comment") or ""),
                    "match_reason": reason,
                    "already_exists": already,
                }
            )
            if len(suggestions) >= max(1, min(500, int(limit or 200))):
                break
        return {"ok": True, "link_id": lk["link_id"], "count": len(suggestions), "suggestions": suggestions}

    def make_unique_table_key(
        self,
        link_id: str,
        target_schema: str,
        target_table: str,
        source_schema: str = "",
        source_table: str = "",
    ) -> str:
        """为新表对生成不冲突的唯一 std_table_key（兼容老单键习惯并支持多链路同表名共存）."""
        base_tbl = clean_identifier_input(target_table or source_table).lower() or "pair"
        t_sch = clean_identifier_input(target_schema).lower()
        s_sch = clean_identifier_input(source_schema).lower()
        s_tbl = clean_identifier_input(source_table).lower()

        candidates = [
            f"{t_sch}.{base_tbl}" if t_sch else base_tbl,
            base_tbl,
            f"{link_id}:{t_sch}.{base_tbl}" if t_sch else f"{link_id}:{base_tbl}",
            f"{link_id}:{s_sch}.{s_tbl}->{t_sch}.{base_tbl}",
        ]
        for cand in candidates:
            existing = self.ctx.store.get_cross_table_binding(cand)
            if not existing:
                return cand
            if (
                str(existing.get("link_id") or "") == str(link_id or "")
                and clean_identifier_input(existing.get("source_schema") or "").lower() == s_sch
                and clean_identifier_input(existing.get("source_table") or "").lower() == s_tbl
                and clean_identifier_input(existing.get("target_schema") or "").lower() == t_sch
                and clean_identifier_input(existing.get("target_table") or "").lower() == base_tbl
            ):
                return cand
        return f"{link_id}:{base_tbl}_{uuid.uuid4().hex[:6]}"

    def batch_create_table_pairs(self, link_id: str, pairs: List[Dict[str, Any]]) -> Dict[str, Any]:
        lk = self.resolve_active_link(link_id)
        created_keys: List[str] = []
        for p in pairs or []:
            s_sch = clean_identifier_input(str(p.get("source_schema") or lk.get("default_source_schema") or "public"))
            s_tbl = clean_identifier_input(str(p.get("source_table") or ""))
            t_sch = clean_identifier_input(str(p.get("target_schema") or lk.get("default_target_schema") or "public"))
            t_tbl = clean_identifier_input(str(p.get("target_table") or ""))
            if not s_tbl and not t_tbl:
                continue
            key = self.make_unique_table_key(lk["link_id"], t_sch, t_tbl or s_tbl, s_sch, s_tbl or t_tbl)
            self.ctx.store.upsert_cross_table_binding(
                key,
                std_schema_name=t_sch or s_sch or "public",
                source_schema=s_sch or "public",
                source_table=s_tbl or t_tbl,
                target_schema=t_sch or "public",
                target_table=t_tbl or s_tbl,
                link_id=lk["link_id"],
                source_connection_id=lk.get("source_connection_id") or "",
                target_connection_id=lk.get("target_connection_id") or "",
                lineage_mode=str(p.get("lineage_mode") or "manual"),
            )
            created_keys.append(key)
        return {
            "ok": True,
            "link_id": lk["link_id"],
            "created_count": len(created_keys),
            "table_keys": created_keys,
            "tables": self.list_link_pairs(lk["link_id"]),
        }

    def smart_auto_pair_columns(
        self,
        source_columns: List[Dict[str, Any]],
        target_columns: List[Dict[str, Any]],
        *,
        existing_pairs: Optional[List[Dict[str, Any]]] = None,
        src_std_map: Optional[Dict[str, str]] = None,
        tgt_std_map: Optional[Dict[str, str]] = None,
    ) -> List[Dict[str, Any]]:
        """智能无标准直连自动配对：按 1.同数据标准 -> 2.精确同名 -> 3.去下划线/前缀模糊同名 -> 4.中文注释一致 逐级匹配."""
        used_src: Set[str] = set()
        used_tgt: Set[str] = set()
        out: List[Dict[str, Any]] = []
        for ep in existing_pairs or []:
            sc = clean_identifier_input(str(ep.get("source_col") or "")).lower()
            tc = clean_identifier_input(str(ep.get("target_col") or "")).lower()
            if sc and tc:
                used_src.add(sc)
                used_tgt.add(tc)
                out.append(dict(ep))

        rem_src = [
            c for c in source_columns
            if clean_identifier_input(str(c.get("column_name") or "")).lower() not in used_src
        ]
        rem_tgt = [
            c for c in target_columns
            if clean_identifier_input(str(c.get("column_name") or "")).lower() not in used_tgt
        ]

        src_std = src_std_map or {}
        tgt_std = tgt_std_map or {}

        def _try_match(src_list, tgt_list, key_fn, origin_label, conf):
            nonlocal rem_src, rem_tgt
            tgt_by_k: Dict[str, List[Dict[str, Any]]] = {}
            for tc in tgt_list:
                k = key_fn(tc, "target")
                if k:
                    tgt_by_k.setdefault(k, []).append(tc)
            next_src = []
            matched_t_names: Set[str] = set()
            for sc in src_list:
                k = key_fn(sc, "source")
                cands = [
                    tc for tc in tgt_by_k.get(k, [])
                    if clean_identifier_input(str(tc.get("column_name") or "")).lower() not in matched_t_names
                ] if k else []
                if len(cands) == 1:
                    tc = cands[0]
                    s_name = clean_identifier_input(str(sc.get("column_name") or ""))
                    t_name = clean_identifier_input(str(tc.get("column_name") or ""))
                    matched_t_names.add(t_name.lower())
                    out.append(
                        {
                            "source_col": s_name,
                            "target_col": t_name,
                            "source_std_code": src_std.get(s_name.lower(), ""),
                            "target_std_code": tgt_std.get(t_name.lower(), ""),
                            "lineage_source": origin_label,
                            "confidence": conf,
                            "is_key": bool(sc.get("is_key") or tc.get("is_key")),
                        }
                    )
                else:
                    next_src.append(sc)
            rem_src = next_src
            rem_tgt = [
                tc for tc in tgt_list
                if clean_identifier_input(str(tc.get("column_name") or "")).lower() not in matched_t_names
            ]

        # 1. 相同非空数据标准编号
        _try_match(
            rem_src,
            rem_tgt,
            lambda c, side: (src_std if side == "source" else tgt_std).get(
                clean_identifier_input(str(c.get("column_name") or "")).lower(), ""
            ),
            "standard",
            1.0,
        )
        # 2. 精确同名（忽略大小写）
        _try_match(
            rem_src,
            rem_tgt,
            lambda c, _side: clean_identifier_input(str(c.get("column_name") or "")).lower(),
            "auto_name",
            1.0,
        )
        # 3. 去层前缀/下划线模糊同名
        _try_match(
            rem_src,
            rem_tgt,
            lambda c, _side: _normalize_ident_for_fuzzy(str(c.get("column_name") or "")),
            "auto_name",
            0.9,
        )
        # 4. 字段中文注释精确一致（长度 >= 2）
        _try_match(
            rem_src,
            rem_tgt,
            lambda c, _side: (
                nc if len(nc := _normalize_comment(str(c.get("column_comment") or ""))) >= 2 else ""
            ),
            "auto_comment",
            0.85,
        )
        return out

    # -------------------------------------------------------------------------
    # Reconcile Runs & Items Repository (Private DB)
    # -------------------------------------------------------------------------

    def list_reconcile_runs(self, *, link_id: str = "", limit: int = 50) -> List[Dict[str, Any]]:
        self._ensure_v5_tables()
        cap = max(1, min(200, int(limit or 50)))
        with self.ctx.store.module_db(scope="private") as conn:
            if link_id:
                rows = conn.execute(
                    "SELECT * FROM cmp_reconcile_runs WHERE link_id = ? ORDER BY created_at DESC LIMIT ?",
                    (link_id.strip(), cap),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM cmp_reconcile_runs ORDER BY created_at DESC LIMIT ?",
                    (cap,),
                ).fetchall()
            return [self._hydrate_run_row(dict(r)) for r in rows]

    def get_reconcile_run(self, run_id: str, *, include_items: bool = True) -> Optional[Dict[str, Any]]:
        self._ensure_v5_tables()
        with self.ctx.store.module_db(scope="private") as conn:
            row = conn.execute("SELECT * FROM cmp_reconcile_runs WHERE run_id = ?", (run_id,)).fetchone()
            if not row:
                return None
            out = self._hydrate_run_row(dict(row))
            if include_items:
                items = conn.execute(
                    "SELECT * FROM cmp_reconcile_items WHERE run_id = ? ORDER BY id ASC",
                    (run_id,),
                ).fetchall()
                out["items"] = [self._hydrate_item_row(dict(it)) for it in items]
            return out

    def delete_reconcile_run(self, run_id: str) -> Dict[str, Any]:
        self._ensure_v5_tables()
        with self.ctx.store.module_db(scope="private") as conn:
            conn.execute("DELETE FROM cmp_reconcile_items WHERE run_id = ?", (run_id,))
            cur = conn.execute("DELETE FROM cmp_reconcile_runs WHERE run_id = ?", (run_id,))
        return {"ok": True, "deleted_run_id": run_id, "deleted": int(cur.rowcount or 0)}

    @staticmethod
    def _hydrate_run_row(row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            **row,
            "params": parse_json_safe(row.get("params_json"), {}),
            "whitelist": parse_json_safe(row.get("whitelist_json"), {}),
            "summary": parse_json_safe(row.get("summary_json"), {}),
        }

    @staticmethod
    def _hydrate_item_row(row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            **row,
            "key_columns": parse_json_safe(row.get("key_columns_json"), []),
            "exempt_by_rule": parse_json_safe(row.get("exempt_by_rule_json"), {}),
            "col_stats": parse_json_safe(row.get("col_stats_json"), []),
            "diff_samples": parse_json_safe(row.get("diff_samples_json"), []),
            "bucket_summary": parse_json_safe(row.get("bucket_summary_json"), {}),
            "sql_evidence": parse_json_safe(row.get("sql_evidence_json"), {}),
        }

    # -------------------------------------------------------------------------
    # Lineage Sessions Repository (Private DB)
    # -------------------------------------------------------------------------

    def list_lineage_sessions(self, *, link_id: str = "", limit: int = 30) -> List[Dict[str, Any]]:
        self._ensure_v5_tables()
        cap = max(1, min(100, int(limit or 30)))
        with self.ctx.store.module_db(scope="private") as conn:
            if link_id:
                rows = conn.execute(
                    "SELECT * FROM cmp_lineage_sessions WHERE link_id = ? ORDER BY updated_at DESC LIMIT ?",
                    (link_id.strip(), cap),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM cmp_lineage_sessions ORDER BY updated_at DESC LIMIT ?",
                    (cap,),
                ).fetchall()
            return [self._hydrate_lineage_session(dict(r), include_script_text=False) for r in rows]

    def get_lineage_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        self._ensure_v5_tables()
        with self.ctx.store.module_db(scope="private") as conn:
            row = conn.execute(
                "SELECT * FROM cmp_lineage_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            return self._hydrate_lineage_session(dict(row), include_script_text=True) if row else None

    def delete_lineage_session(self, session_id: str) -> Dict[str, Any]:
        self._ensure_v5_tables()
        with self.ctx.store.module_db(scope="private") as conn:
            cur = conn.execute("DELETE FROM cmp_lineage_sessions WHERE session_id = ?", (session_id,))
        return {"ok": True, "deleted_session_id": session_id, "deleted": int(cur.rowcount or 0)}

    @staticmethod
    def _hydrate_lineage_session(row: Dict[str, Any], *, include_script_text: bool = True) -> Dict[str, Any]:
        scripts = parse_json_safe(row.get("scripts_json"), [])
        if not include_script_text and isinstance(scripts, list):
            scripts = [
                {k: v for k, v in s.items() if k != "content"}
                for s in scripts
                if isinstance(s, dict)
            ]
        return {
            "session_id": str(row.get("session_id") or ""),
            "link_id": str(row.get("link_id") or ""),
            "title": str(row.get("title") or ""),
            "dialect": str(row.get("dialect") or "DWS"),
            "target_schema": str(row.get("target_schema") or ""),
            "target_table": str(row.get("target_table") or ""),
            "stop_boundary": str(row.get("stop_boundary") or ""),
            "provider_id": str(row.get("provider_id") or ""),
            "model": str(row.get("model") or ""),
            "status": str(row.get("status") or "draft"),
            "scripts": scripts if isinstance(scripts, list) else [],
            "graph": parse_json_safe(row.get("graph_json"), {}),
            "pending_requests": parse_json_safe(row.get("pending_requests_json"), []),
            "resolved_mappings": parse_json_safe(row.get("resolved_mappings_json"), []),
            "terminal_tables": parse_json_safe(row.get("terminal_tables_json"), []),
            "chat_history": parse_json_safe(row.get("chat_history_json"), []),
            "created_at": str(row.get("created_at") or ""),
            "updated_at": str(row.get("updated_at") or ""),
        }
