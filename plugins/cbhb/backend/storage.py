"""插件双库隔离持久化层 (storage.py)."""

from __future__ import annotations

import datetime
import json
import uuid
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .constants import DEFAULT_VOCAB, GOVERNANCE_FIELDS, normalize_vocab_value

TBL_TABLE_CONFIGS = "plg_cbhb_table_configs"
TBL_COLUMN_OVERRIDES = "plg_cbhb_column_overrides"
TBL_RELATIONS = "plg_cbhb_relations"
TBL_SCHEMA_SETTINGS = "plg_cbhb_schema_settings"
TBL_VOCAB = "plg_cbhb_vocab"
TBL_LOCAL_PREFS = "plg_cbhb_local_prefs"

WORKSPACE_TABLES: Tuple[str, ...] = (
    TBL_TABLE_CONFIGS,
    TBL_COLUMN_OVERRIDES,
    TBL_RELATIONS,
    TBL_SCHEMA_SETTINGS,
    TBL_VOCAB,
)
PRIVATE_TABLES: Tuple[str, ...] = (TBL_LOCAL_PREFS,)

META_KEY_LAST_CONN = "cbhb_last_conn_id"
META_KEY_LAST_SCHEMA = "cbhb_last_schema"
META_KEY_LAST_TEMPLATE = "cbhb_last_template_profile"


def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _norm_key(val: str) -> str:
    return str(val or "").strip().lower()


def _parse_json_list(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x or "").strip()]
    if not raw:
        return []
    try:
        parsed = json.loads(str(raw))
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x or "").strip()]
    except Exception:
        pass
    return []


def _dedup_str_list(items: Iterable[str]) -> List[str]:
    out: List[str] = []
    seen = set()
    for item in items:
        s = str(item or "").strip()
        if not s:
            continue
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


class CbhbStorage:
    """管理 cbhb 插件在 workspace 与 private SQLite 中的持久化状态."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self.ensure_schema(store)

    @staticmethod
    def ensure_schema(store: Any) -> None:
        store.register_table_schema(
            TBL_TABLE_CONFIGS,
            f"""
            CREATE TABLE IF NOT EXISTS {TBL_TABLE_CONFIGS} (
                connection_id TEXT NOT NULL,
                schema_name TEXT NOT NULL,
                table_name TEXT NOT NULL,
                table_cn_name TEXT NOT NULL DEFAULT '',
                table_definition TEXT NOT NULL DEFAULT '',
                asset_catalog TEXT NOT NULL DEFAULT '',
                model_designer TEXT NOT NULL DEFAULT '',
                storage_mode TEXT NOT NULL DEFAULT '',
                retention_period TEXT NOT NULL DEFAULT '',
                cleanup_method TEXT NOT NULL DEFAULT '',
                table_type TEXT NOT NULL DEFAULT '',
                master_replica_flag TEXT NOT NULL DEFAULT '',
                replica_source_system TEXT NOT NULL DEFAULT '',
                replica_source_table TEXT NOT NULL DEFAULT '',
                is_trade_log TEXT NOT NULL DEFAULT '',
                retention_policy TEXT NOT NULL DEFAULT '',
                trade_log_note TEXT NOT NULL DEFAULT '',
                logical_pk_json TEXT NOT NULL DEFAULT '[]',
                business_pk_json TEXT NOT NULL DEFAULT '[]',
                config_source TEXT NOT NULL DEFAULT 'MANUAL',
                updated_at TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (connection_id, schema_name, table_name)
            );
            """,
            [
                ("table_cn_name", "TEXT NOT NULL DEFAULT ''"),
                ("table_definition", "TEXT NOT NULL DEFAULT ''"),
                ("asset_catalog", "TEXT NOT NULL DEFAULT ''"),
                ("model_designer", "TEXT NOT NULL DEFAULT ''"),
                ("storage_mode", "TEXT NOT NULL DEFAULT ''"),
                ("retention_period", "TEXT NOT NULL DEFAULT ''"),
                ("cleanup_method", "TEXT NOT NULL DEFAULT ''"),
                ("table_type", "TEXT NOT NULL DEFAULT ''"),
                ("master_replica_flag", "TEXT NOT NULL DEFAULT ''"),
                ("replica_source_system", "TEXT NOT NULL DEFAULT ''"),
                ("replica_source_table", "TEXT NOT NULL DEFAULT ''"),
                ("is_trade_log", "TEXT NOT NULL DEFAULT ''"),
                ("retention_policy", "TEXT NOT NULL DEFAULT ''"),
                ("trade_log_note", "TEXT NOT NULL DEFAULT ''"),
                ("logical_pk_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("business_pk_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("config_source", "TEXT NOT NULL DEFAULT 'MANUAL'"),
                ("updated_at", "TEXT NOT NULL DEFAULT ''"),
            ],
            scope="workspace",
        )
        store.register_table_schema(
            TBL_COLUMN_OVERRIDES,
            f"""
            CREATE TABLE IF NOT EXISTS {TBL_COLUMN_OVERRIDES} (
                connection_id TEXT NOT NULL,
                schema_name TEXT NOT NULL,
                table_name TEXT NOT NULL,
                column_name TEXT NOT NULL,
                col_cn_name TEXT NOT NULL DEFAULT '',
                col_en_name TEXT NOT NULL DEFAULT '',
                col_definition TEXT NOT NULL DEFAULT '',
                security_level TEXT NOT NULL DEFAULT '',
                code_ref_type TEXT NOT NULL DEFAULT '',
                is_not_null_override TEXT NOT NULL DEFAULT '',
                is_unique_override TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (connection_id, schema_name, table_name, column_name)
            );
            """,
            [
                ("col_cn_name", "TEXT NOT NULL DEFAULT ''"),
                ("col_en_name", "TEXT NOT NULL DEFAULT ''"),
                ("col_definition", "TEXT NOT NULL DEFAULT ''"),
                ("security_level", "TEXT NOT NULL DEFAULT ''"),
                ("code_ref_type", "TEXT NOT NULL DEFAULT ''"),
                ("is_not_null_override", "TEXT NOT NULL DEFAULT ''"),
                ("is_unique_override", "TEXT NOT NULL DEFAULT ''"),
                ("updated_at", "TEXT NOT NULL DEFAULT ''"),
            ],
            scope="workspace",
        )
        store.register_table_schema(
            TBL_RELATIONS,
            f"""
            CREATE TABLE IF NOT EXISTS {TBL_RELATIONS} (
                relation_id TEXT PRIMARY KEY,
                connection_id TEXT NOT NULL,
                schema_name TEXT NOT NULL,
                relation_name TEXT NOT NULL DEFAULT '',
                relation_definition TEXT NOT NULL DEFAULT '',
                relation_desc TEXT NOT NULL DEFAULT '',
                assoc_type TEXT NOT NULL DEFAULT 'NonIdentifying',
                parent_schema TEXT NOT NULL DEFAULT '',
                parent_table TEXT NOT NULL DEFAULT '',
                parent_key TEXT NOT NULL DEFAULT '',
                parent_key_type TEXT NOT NULL DEFAULT 'PrimaryKey',
                parent_key_members TEXT NOT NULL DEFAULT '',
                child_schema TEXT NOT NULL DEFAULT '',
                child_table TEXT NOT NULL DEFAULT '',
                child_key_name TEXT NOT NULL DEFAULT '',
                child_key_members TEXT NOT NULL DEFAULT '',
                cardinality TEXT NOT NULL DEFAULT '1:N',
                uml_relation_type TEXT NOT NULL DEFAULT '',
                relation_type TEXT NOT NULL DEFAULT 'NonIdentifying',
                sub_type TEXT NOT NULL DEFAULT '',
                source_type TEXT NOT NULL DEFAULT 'MANUAL',
                updated_at TEXT NOT NULL DEFAULT ''
            );
            """,
            [
                ("relation_name", "TEXT NOT NULL DEFAULT ''"),
                ("relation_definition", "TEXT NOT NULL DEFAULT ''"),
                ("relation_desc", "TEXT NOT NULL DEFAULT ''"),
                ("assoc_type", "TEXT NOT NULL DEFAULT 'NonIdentifying'"),
                ("parent_schema", "TEXT NOT NULL DEFAULT ''"),
                ("parent_table", "TEXT NOT NULL DEFAULT ''"),
                ("parent_key", "TEXT NOT NULL DEFAULT ''"),
                ("parent_key_type", "TEXT NOT NULL DEFAULT 'PrimaryKey'"),
                ("parent_key_members", "TEXT NOT NULL DEFAULT ''"),
                ("child_schema", "TEXT NOT NULL DEFAULT ''"),
                ("child_table", "TEXT NOT NULL DEFAULT ''"),
                ("child_key_name", "TEXT NOT NULL DEFAULT ''"),
                ("child_key_members", "TEXT NOT NULL DEFAULT ''"),
                ("cardinality", "TEXT NOT NULL DEFAULT '1:N'"),
                ("uml_relation_type", "TEXT NOT NULL DEFAULT ''"),
                ("relation_type", "TEXT NOT NULL DEFAULT 'NonIdentifying'"),
                ("sub_type", "TEXT NOT NULL DEFAULT ''"),
                ("source_type", "TEXT NOT NULL DEFAULT 'MANUAL'"),
                ("updated_at", "TEXT NOT NULL DEFAULT ''"),
            ],
            scope="workspace",
        )
        store.register_table_schema(
            TBL_SCHEMA_SETTINGS,
            f"""
            CREATE TABLE IF NOT EXISTS {TBL_SCHEMA_SETTINGS} (
                connection_id TEXT NOT NULL,
                schema_name TEXT NOT NULL,
                template_profile TEXT NOT NULL DEFAULT 'AUTO',
                default_designer TEXT NOT NULL DEFAULT '',
                default_storage_mode TEXT NOT NULL DEFAULT 'A1',
                default_security_level TEXT NOT NULL DEFAULT '4',
                export_scope TEXT NOT NULL DEFAULT 'ALL',
                include_views INTEGER NOT NULL DEFAULT 0,
                include_non_pk_indexes INTEGER NOT NULL DEFAULT 0,
                fill_extended_std_cols INTEGER NOT NULL DEFAULT 0,
                selected_tables_json TEXT NOT NULL DEFAULT '[]',
                updated_at TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (connection_id, schema_name)
            );
            """,
            [
                ("template_profile", "TEXT NOT NULL DEFAULT 'AUTO'"),
                ("default_designer", "TEXT NOT NULL DEFAULT ''"),
                ("default_storage_mode", "TEXT NOT NULL DEFAULT 'A1'"),
                ("default_security_level", "TEXT NOT NULL DEFAULT '4'"),
                ("export_scope", "TEXT NOT NULL DEFAULT 'ALL'"),
                ("include_views", "INTEGER NOT NULL DEFAULT 0"),
                ("include_non_pk_indexes", "INTEGER NOT NULL DEFAULT 0"),
                ("fill_extended_std_cols", "INTEGER NOT NULL DEFAULT 0"),
                ("selected_tables_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("updated_at", "TEXT NOT NULL DEFAULT ''"),
            ],
            scope="workspace",
        )
        store.register_table_schema(
            TBL_VOCAB,
            f"""
            CREATE TABLE IF NOT EXISTS {TBL_VOCAB} (
                vocab_key TEXT PRIMARY KEY,
                items_json TEXT NOT NULL DEFAULT '[]',
                updated_at TEXT NOT NULL DEFAULT ''
            );
            """,
            [
                ("items_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("updated_at", "TEXT NOT NULL DEFAULT ''"),
            ],
            scope="workspace",
        )
        store.register_table_schema(
            TBL_LOCAL_PREFS,
            f"""
            CREATE TABLE IF NOT EXISTS {TBL_LOCAL_PREFS} (
                pref_key TEXT PRIMARY KEY,
                pref_val TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            );
            """,
            [
                ("pref_val", "TEXT NOT NULL DEFAULT ''"),
                ("updated_at", "TEXT NOT NULL DEFAULT ''"),
            ],
            scope="private",
        )

    # ------------------------------------------------------------------
    # Vocabulary
    # ------------------------------------------------------------------
    def get_vocab(self) -> Dict[str, List[str]]:
        out: Dict[str, List[str]] = {k: list(v) for k, v in DEFAULT_VOCAB.items()}
        with self.store.module_db(scope="workspace") as conn:
            rows = conn.execute(f"SELECT vocab_key, items_json FROM {TBL_VOCAB}").fetchall()
            for r in rows:
                k = str(r["vocab_key"] or "").strip()
                if not k:
                    continue
                items = _parse_json_list(r["items_json"])
                out[k] = _dedup_str_list(items)
        return out

    def save_vocab(self, vocab: Dict[str, List[str]]) -> Dict[str, List[str]]:
        now = _now_str()
        with self.store.module_db(scope="workspace") as conn:
            for k, items in vocab.items():
                key = str(k or "").strip()
                if not key:
                    continue
                cleaned = _dedup_str_list(normalize_vocab_value(key, x) for x in (items or []))
                conn.execute(
                    f"""
                    INSERT INTO {TBL_VOCAB} (vocab_key, items_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(vocab_key) DO UPDATE SET
                        items_json = excluded.items_json,
                        updated_at = excluded.updated_at
                    """,
                    (key, json.dumps(cleaned, ensure_ascii=False), now),
                )
        return self.get_vocab()

    def merge_vocab_values(self, additions: Dict[str, Iterable[str]]) -> Dict[str, int]:
        current = self.get_vocab()
        added_counts: Dict[str, int] = {}
        changed: Dict[str, List[str]] = {}
        for k, vals in additions.items():
            if k not in current:
                continue
            existing = list(current[k])
            existing_set = set(existing)
            added = 0
            for raw in vals or ():
                norm = normalize_vocab_value(k, raw)
                if norm and norm not in existing_set:
                    existing.append(norm)
                    existing_set.add(norm)
                    added += 1
            if added > 0:
                changed[k] = existing
                added_counts[k] = added
        if changed:
            self.save_vocab(changed)
        return added_counts

    def reset_vocab(self) -> Dict[str, List[str]]:
        with self.store.module_db(scope="workspace") as conn:
            conn.execute(f"DELETE FROM {TBL_VOCAB}")
        return self.get_vocab()

    # ------------------------------------------------------------------
    # Schema settings
    # ------------------------------------------------------------------
    def get_schema_settings(self, connection_id: str, schema_name: str) -> Dict[str, Any]:
        sch = _norm_key(schema_name)
        default_obj: Dict[str, Any] = {
            "connection_id": connection_id,
            "schema_name": schema_name,
            "template_profile": "AUTO",
            "default_designer": "",
            "default_storage_mode": "A1",
            "default_security_level": "4",
            "export_scope": "ALL",
            "include_views": False,
            "include_non_pk_indexes": False,
            "fill_extended_std_cols": False,
            "selected_tables": [],
            "updated_at": "",
        }
        with self.store.module_db(scope="workspace") as conn:
            row = conn.execute(
                f"SELECT * FROM {TBL_SCHEMA_SETTINGS} WHERE connection_id = ? AND schema_name = ?",
                (connection_id, sch),
            ).fetchone()
            if not row:
                return default_obj
            d = dict(row)
            return {
                "connection_id": connection_id,
                "schema_name": schema_name,
                "template_profile": str(d.get("template_profile") or "AUTO").upper(),
                "default_designer": str(d.get("default_designer") or ""),
                "default_storage_mode": str(d.get("default_storage_mode") or "A1"),
                "default_security_level": str(d.get("default_security_level") or "4"),
                "export_scope": str(d.get("export_scope") or "ALL").upper(),
                "include_views": bool(d.get("include_views")),
                "include_non_pk_indexes": bool(d.get("include_non_pk_indexes")),
                "fill_extended_std_cols": bool(d.get("fill_extended_std_cols")),
                "selected_tables": _parse_json_list(d.get("selected_tables_json")),
                "updated_at": str(d.get("updated_at") or ""),
            }

    def save_schema_settings(
        self, connection_id: str, schema_name: str, payload: Dict[str, Any]
    ) -> Dict[str, Any]:
        cur = self.get_schema_settings(connection_id, schema_name)
        merged = dict(cur)
        for key in (
            "template_profile",
            "default_designer",
            "default_storage_mode",
            "default_security_level",
            "export_scope",
            "include_views",
            "include_non_pk_indexes",
            "fill_extended_std_cols",
            "selected_tables",
        ):
            if key in payload and payload[key] is not None:
                merged[key] = payload[key]
        now = _now_str()
        sch = _norm_key(schema_name)
        with self.store.module_db(scope="workspace") as conn:
            conn.execute(
                f"""
                INSERT INTO {TBL_SCHEMA_SETTINGS} (
                    connection_id, schema_name, template_profile, default_designer,
                    default_storage_mode, default_security_level, export_scope,
                    include_views, include_non_pk_indexes, fill_extended_std_cols,
                    selected_tables_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(connection_id, schema_name) DO UPDATE SET
                    template_profile = excluded.template_profile,
                    default_designer = excluded.default_designer,
                    default_storage_mode = excluded.default_storage_mode,
                    default_security_level = excluded.default_security_level,
                    export_scope = excluded.export_scope,
                    include_views = excluded.include_views,
                    include_non_pk_indexes = excluded.include_non_pk_indexes,
                    fill_extended_std_cols = excluded.fill_extended_std_cols,
                    selected_tables_json = excluded.selected_tables_json,
                    updated_at = excluded.updated_at
                """,
                (
                    connection_id,
                    sch,
                    str(merged["template_profile"] or "AUTO").upper(),
                    str(merged["default_designer"] or "").strip(),
                    str(merged["default_storage_mode"] or "A1").strip(),
                    str(merged["default_security_level"] or "4").strip(),
                    str(merged["export_scope"] or "ALL").upper(),
                    1 if merged["include_views"] else 0,
                    1 if merged["include_non_pk_indexes"] else 0,
                    1 if merged["fill_extended_std_cols"] else 0,
                    json.dumps(_dedup_str_list(merged["selected_tables"]), ensure_ascii=False),
                    now,
                ),
            )
        return self.get_schema_settings(connection_id, schema_name)

    # ------------------------------------------------------------------
    # Table configs
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_table_config(row: Any) -> Dict[str, Any]:
        d = dict(row)
        out = {
            "connection_id": d["connection_id"],
            "schema_name": d["schema_name"],
            "table_name": d["table_name"],
            "logical_pk": _parse_json_list(d.get("logical_pk_json")),
            "business_pk": _parse_json_list(d.get("business_pk_json")),
            "config_source": str(d.get("config_source") or "MANUAL"),
            "updated_at": str(d.get("updated_at") or ""),
        }
        for f in GOVERNANCE_FIELDS:
            out[f] = str(d.get(f) or "")
        return out

    def get_table_configs_for_schema(
        self, connection_id: str, schema_name: str
    ) -> Dict[str, Dict[str, Any]]:
        sch = _norm_key(schema_name)
        res: Dict[str, Dict[str, Any]] = {}
        with self.store.module_db(scope="workspace") as conn:
            rows = conn.execute(
                f"SELECT * FROM {TBL_TABLE_CONFIGS} WHERE connection_id = ? AND schema_name = ?",
                (connection_id, sch),
            ).fetchall()
            for r in rows:
                cfg = self._row_to_table_config(r)
                res[_norm_key(cfg["table_name"])] = cfg
        return res

    def get_table_config(
        self, connection_id: str, schema_name: str, table_name: str
    ) -> Optional[Dict[str, Any]]:
        sch = _norm_key(schema_name)
        tbl = _norm_key(table_name)
        with self.store.module_db(scope="workspace") as conn:
            row = conn.execute(
                f"SELECT * FROM {TBL_TABLE_CONFIGS} WHERE connection_id = ? AND schema_name = ? AND table_name = ?",
                (connection_id, sch, tbl),
            ).fetchone()
            return self._row_to_table_config(row) if row else None

    def upsert_table_config(
        self,
        connection_id: str,
        schema_name: str,
        table_name: str,
        updates: Dict[str, Any],
        *,
        mode: str = "overwrite",
        config_source: str = "MANUAL",
    ) -> Dict[str, Any]:
        """写入单张表的治理配置；mode='fill_empty' 时仅补齐空缺项，保护已有值."""
        sch = _norm_key(schema_name)
        tbl = _norm_key(table_name)
        existing = self.get_table_config(connection_id, sch, tbl) or {
            f: "" for f in GOVERNANCE_FIELDS
        }
        if "logical_pk" not in existing:
            existing["logical_pk"] = []
        if "business_pk" not in existing:
            existing["business_pk"] = []

        merged = dict(existing)
        for f in GOVERNANCE_FIELDS:
            if f not in updates or updates[f] is None:
                continue
            new_val = normalize_vocab_value(f, str(updates[f]).strip())
            if mode == "fill_empty":
                if not str(merged.get(f) or "").strip() and new_val:
                    merged[f] = new_val
            else:
                merged[f] = new_val

        for pk_field in ("logical_pk", "business_pk"):
            if pk_field in updates and updates[pk_field] is not None:
                new_cols = _dedup_str_list(updates[pk_field])
                if mode == "fill_empty":
                    if not merged.get(pk_field) and new_cols:
                        merged[pk_field] = new_cols
                else:
                    merged[pk_field] = new_cols

        now = _now_str()
        src = str(config_source or merged.get("config_source") or "MANUAL").upper()
        with self.store.module_db(scope="workspace") as conn:
            conn.execute(
                f"""
                INSERT INTO {TBL_TABLE_CONFIGS} (
                    connection_id, schema_name, table_name,
                    table_cn_name, table_definition, asset_catalog, model_designer,
                    storage_mode, retention_period, cleanup_method, table_type,
                    master_replica_flag, replica_source_system, replica_source_table,
                    is_trade_log, retention_policy, trade_log_note,
                    logical_pk_json, business_pk_json, config_source, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(connection_id, schema_name, table_name) DO UPDATE SET
                    table_cn_name = excluded.table_cn_name,
                    table_definition = excluded.table_definition,
                    asset_catalog = excluded.asset_catalog,
                    model_designer = excluded.model_designer,
                    storage_mode = excluded.storage_mode,
                    retention_period = excluded.retention_period,
                    cleanup_method = excluded.cleanup_method,
                    table_type = excluded.table_type,
                    master_replica_flag = excluded.master_replica_flag,
                    replica_source_system = excluded.replica_source_system,
                    replica_source_table = excluded.replica_source_table,
                    is_trade_log = excluded.is_trade_log,
                    retention_policy = excluded.retention_policy,
                    trade_log_note = excluded.trade_log_note,
                    logical_pk_json = excluded.logical_pk_json,
                    business_pk_json = excluded.business_pk_json,
                    config_source = excluded.config_source,
                    updated_at = excluded.updated_at
                """,
                (
                    connection_id,
                    sch,
                    tbl,
                    merged.get("table_cn_name", ""),
                    merged.get("table_definition", ""),
                    merged.get("asset_catalog", ""),
                    merged.get("model_designer", ""),
                    merged.get("storage_mode", ""),
                    merged.get("retention_period", ""),
                    merged.get("cleanup_method", ""),
                    merged.get("table_type", ""),
                    merged.get("master_replica_flag", ""),
                    merged.get("replica_source_system", ""),
                    merged.get("replica_source_table", ""),
                    merged.get("is_trade_log", ""),
                    merged.get("retention_policy", ""),
                    merged.get("trade_log_note", ""),
                    json.dumps(merged.get("logical_pk", []), ensure_ascii=False),
                    json.dumps(merged.get("business_pk", []), ensure_ascii=False),
                    src,
                    now,
                ),
            )
        return self.get_table_config(connection_id, sch, tbl) or merged

    def bulk_upsert_table_configs(
        self,
        connection_id: str,
        schema_name: str,
        items: List[Tuple[str, Dict[str, Any]]],
        *,
        mode: str = "overwrite",
        config_source: str = "MANUAL",
    ) -> int:
        """在单个 SQLite 事务内批量保存多张表的治理配置，供手动保存/自动保存与批量更新高速复用."""
        if not items:
            return 0
        sch = _norm_key(schema_name)
        eff_mode = "fill_empty" if str(mode or "").lower() == "fill_empty" else "overwrite"
        now = _now_str()
        src = str(config_source or "MANUAL").upper()

        with self.store.module_db(scope="workspace") as conn:
            existing_rows = conn.execute(
                f"SELECT * FROM {TBL_TABLE_CONFIGS} WHERE connection_id = ? AND schema_name = ?",
                (connection_id, sch),
            ).fetchall()
            existing_map: Dict[str, Dict[str, Any]] = {}
            for r in existing_rows:
                cfg = self._row_to_table_config(r)
                existing_map[_norm_key(cfg["table_name"])] = cfg

            params_batch: List[Tuple[Any, ...]] = []
            for raw_tname, updates in items:
                tbl = _norm_key(raw_tname)
                if not tbl or not isinstance(updates, dict) or not updates:
                    continue
                cur = existing_map.get(tbl)
                if cur is None:
                    merged: Dict[str, Any] = {f: "" for f in GOVERNANCE_FIELDS}
                    merged["logical_pk"] = []
                    merged["business_pk"] = []
                else:
                    merged = dict(cur)
                    merged["logical_pk"] = list(cur.get("logical_pk") or [])
                    merged["business_pk"] = list(cur.get("business_pk") or [])

                for f in GOVERNANCE_FIELDS:
                    if f not in updates or updates[f] is None:
                        continue
                    new_val = normalize_vocab_value(f, str(updates[f]).strip())
                    if eff_mode == "fill_empty":
                        if not str(merged.get(f) or "").strip() and new_val:
                            merged[f] = new_val
                    else:
                        merged[f] = new_val

                for pk_field in ("logical_pk", "business_pk"):
                    if pk_field in updates and updates[pk_field] is not None:
                        new_cols = _dedup_str_list(updates[pk_field])
                        if eff_mode == "fill_empty":
                            if not merged.get(pk_field) and new_cols:
                                merged[pk_field] = new_cols
                        else:
                            merged[pk_field] = new_cols

                existing_map[tbl] = merged
                params_batch.append(
                    (
                        connection_id,
                        sch,
                        tbl,
                        merged.get("table_cn_name", ""),
                        merged.get("table_definition", ""),
                        merged.get("asset_catalog", ""),
                        merged.get("model_designer", ""),
                        merged.get("storage_mode", ""),
                        merged.get("retention_period", ""),
                        merged.get("cleanup_method", ""),
                        merged.get("table_type", ""),
                        merged.get("master_replica_flag", ""),
                        merged.get("replica_source_system", ""),
                        merged.get("replica_source_table", ""),
                        merged.get("is_trade_log", ""),
                        merged.get("retention_policy", ""),
                        merged.get("trade_log_note", ""),
                        json.dumps(merged.get("logical_pk", []), ensure_ascii=False),
                        json.dumps(merged.get("business_pk", []), ensure_ascii=False),
                        src,
                        now,
                    )
                )

            if not params_batch:
                return 0

            conn.executemany(
                f"""
                INSERT INTO {TBL_TABLE_CONFIGS} (
                    connection_id, schema_name, table_name,
                    table_cn_name, table_definition, asset_catalog, model_designer,
                    storage_mode, retention_period, cleanup_method, table_type,
                    master_replica_flag, replica_source_system, replica_source_table,
                    is_trade_log, retention_policy, trade_log_note,
                    logical_pk_json, business_pk_json, config_source, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(connection_id, schema_name, table_name) DO UPDATE SET
                    table_cn_name = excluded.table_cn_name,
                    table_definition = excluded.table_definition,
                    asset_catalog = excluded.asset_catalog,
                    model_designer = excluded.model_designer,
                    storage_mode = excluded.storage_mode,
                    retention_period = excluded.retention_period,
                    cleanup_method = excluded.cleanup_method,
                    table_type = excluded.table_type,
                    master_replica_flag = excluded.master_replica_flag,
                    replica_source_system = excluded.replica_source_system,
                    replica_source_table = excluded.replica_source_table,
                    is_trade_log = excluded.is_trade_log,
                    retention_policy = excluded.retention_policy,
                    trade_log_note = excluded.trade_log_note,
                    logical_pk_json = excluded.logical_pk_json,
                    business_pk_json = excluded.business_pk_json,
                    config_source = excluded.config_source,
                    updated_at = excluded.updated_at
                """,
                params_batch,
            )
            return len(params_batch)

    # ------------------------------------------------------------------
    # Column overrides
    # ------------------------------------------------------------------
    def get_column_overrides_for_schema(
        self, connection_id: str, schema_name: str
    ) -> Dict[str, Dict[str, Dict[str, Any]]]:
        sch = _norm_key(schema_name)
        out: Dict[str, Dict[str, Dict[str, Any]]] = {}
        with self.store.module_db(scope="workspace") as conn:
            rows = conn.execute(
                f"SELECT * FROM {TBL_COLUMN_OVERRIDES} WHERE connection_id = ? AND schema_name = ?",
                (connection_id, sch),
            ).fetchall()
            for r in rows:
                d = dict(r)
                tkey = _norm_key(d["table_name"])
                ckey = _norm_key(d["column_name"])
                out.setdefault(tkey, {})[ckey] = d
        return out

    def get_column_overrides_for_table(
        self, connection_id: str, schema_name: str, table_name: str
    ) -> Dict[str, Dict[str, Any]]:
        sch = _norm_key(schema_name)
        tbl = _norm_key(table_name)
        out: Dict[str, Dict[str, Any]] = {}
        with self.store.module_db(scope="workspace") as conn:
            rows = conn.execute(
                f"SELECT * FROM {TBL_COLUMN_OVERRIDES} WHERE connection_id = ? AND schema_name = ? AND table_name = ?",
                (connection_id, sch, tbl),
            ).fetchall()
            for r in rows:
                d = dict(r)
                out[_norm_key(d["column_name"])] = d
        return out

    def save_column_overrides(
        self,
        connection_id: str,
        schema_name: str,
        table_name: str,
        overrides: List[Dict[str, Any]],
        *,
        mode: str = "overwrite",
    ) -> int:
        sch = _norm_key(schema_name)
        tbl = _norm_key(table_name)
        existing_map = self.get_column_overrides_for_table(connection_id, sch, tbl)
        now = _now_str()
        saved = 0
        with self.store.module_db(scope="workspace") as conn:
            for item in overrides or []:
                col = _norm_key(item.get("column_name", ""))
                if not col:
                    continue
                cur = existing_map.get(col, {})
                fields = (
                    "col_cn_name",
                    "col_en_name",
                    "col_definition",
                    "security_level",
                    "code_ref_type",
                    "is_not_null_override",
                    "is_unique_override",
                )
                merged: Dict[str, str] = {}
                for f in fields:
                    old_v = str(cur.get(f) or "")
                    if f in item and item[f] is not None:
                        new_v = str(item[f]).strip()
                        if mode == "fill_empty":
                            merged[f] = old_v if old_v else new_v
                        else:
                            merged[f] = new_v
                    else:
                        merged[f] = old_v
                if not any(merged.values()):
                    conn.execute(
                        f"DELETE FROM {TBL_COLUMN_OVERRIDES} WHERE connection_id = ? AND schema_name = ? AND table_name = ? AND column_name = ?",
                        (connection_id, sch, tbl, col),
                    )
                    continue
                conn.execute(
                    f"""
                    INSERT INTO {TBL_COLUMN_OVERRIDES} (
                        connection_id, schema_name, table_name, column_name,
                        col_cn_name, col_en_name, col_definition, security_level,
                        code_ref_type, is_not_null_override, is_unique_override, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(connection_id, schema_name, table_name, column_name) DO UPDATE SET
                        col_cn_name = excluded.col_cn_name,
                        col_en_name = excluded.col_en_name,
                        col_definition = excluded.col_definition,
                        security_level = excluded.security_level,
                        code_ref_type = excluded.code_ref_type,
                        is_not_null_override = excluded.is_not_null_override,
                        is_unique_override = excluded.is_unique_override,
                        updated_at = excluded.updated_at
                    """,
                    (
                        connection_id,
                        sch,
                        tbl,
                        col,
                        merged["col_cn_name"],
                        merged["col_en_name"],
                        merged["col_definition"],
                        merged["security_level"],
                        merged["code_ref_type"],
                        merged["is_not_null_override"],
                        merged["is_unique_override"],
                        now,
                    ),
                )
                saved += 1
        return saved

    # ------------------------------------------------------------------
    # Foreign key relations (physical + manual + imported; never AI)
    # ------------------------------------------------------------------
    def list_relations(self, connection_id: str, schema_name: str) -> List[Dict[str, Any]]:
        sch = _norm_key(schema_name)
        with self.store.module_db(scope="workspace") as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM {TBL_RELATIONS}
                WHERE connection_id = ? AND schema_name = ?
                ORDER BY source_type ASC, child_table ASC, relation_name ASC
                """,
                (connection_id, sch),
            ).fetchall()
            return [dict(r) for r in rows]

    def upsert_relation(
        self,
        connection_id: str,
        schema_name: str,
        payload: Dict[str, Any],
        *,
        relation_id: str = "",
    ) -> Dict[str, Any]:
        sch = _norm_key(schema_name)
        rid = str(relation_id or payload.get("relation_id") or f"REL-{uuid.uuid4().hex[:10]}").strip()
        parent_schema = str(payload.get("parent_schema") or schema_name).strip()
        parent_table = str(payload.get("parent_table") or "").strip()
        child_schema = str(payload.get("child_schema") or schema_name).strip()
        child_table = str(payload.get("child_table") or "").strip()
        parent_members = ",".join(
            [c.strip() for c in str(payload.get("parent_key_members") or "").split(",") if c.strip()]
        )
        child_members = ",".join(
            [c.strip() for c in str(payload.get("child_key_members") or "").split(",") if c.strip()]
        )
        if not parent_table or not child_table or not parent_members or not child_members:
            raise ValueError("父表、子表、父键成员与子键成员均不能为空")
        rel_name = str(payload.get("relation_name") or "").strip() or f"fk_{child_table}_{parent_table}"
        assoc_type = str(payload.get("assoc_type") or "NonIdentifying").strip() or "NonIdentifying"
        rel_type = str(payload.get("relation_type") or assoc_type).strip() or assoc_type
        now = _now_str()
        with self.store.module_db(scope="workspace") as conn:
            conn.execute(
                f"""
                INSERT INTO {TBL_RELATIONS} (
                    relation_id, connection_id, schema_name,
                    relation_name, relation_definition, relation_desc, assoc_type,
                    parent_schema, parent_table, parent_key, parent_key_type, parent_key_members,
                    child_schema, child_table, child_key_name, child_key_members,
                    cardinality, uml_relation_type, relation_type, sub_type, source_type, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(relation_id) DO UPDATE SET
                    relation_name = excluded.relation_name,
                    relation_definition = excluded.relation_definition,
                    relation_desc = excluded.relation_desc,
                    assoc_type = excluded.assoc_type,
                    parent_schema = excluded.parent_schema,
                    parent_table = excluded.parent_table,
                    parent_key = excluded.parent_key,
                    parent_key_type = excluded.parent_key_type,
                    parent_key_members = excluded.parent_key_members,
                    child_schema = excluded.child_schema,
                    child_table = excluded.child_table,
                    child_key_name = excluded.child_key_name,
                    child_key_members = excluded.child_key_members,
                    cardinality = excluded.cardinality,
                    uml_relation_type = excluded.uml_relation_type,
                    relation_type = excluded.relation_type,
                    sub_type = excluded.sub_type,
                    source_type = excluded.source_type,
                    updated_at = excluded.updated_at
                """,
                (
                    rid,
                    connection_id,
                    sch,
                    rel_name,
                    str(payload.get("relation_definition") or "").strip(),
                    str(payload.get("relation_desc") or "").strip(),
                    assoc_type,
                    parent_schema,
                    parent_table,
                    str(payload.get("parent_key") or f"{parent_table}_pkey").strip(),
                    str(payload.get("parent_key_type") or "PrimaryKey").strip(),
                    parent_members,
                    child_schema,
                    child_table,
                    str(payload.get("child_key_name") or rel_name).strip(),
                    child_members,
                    str(payload.get("cardinality") or "1:N").strip(),
                    str(payload.get("uml_relation_type") or "").strip(),
                    rel_type,
                    str(payload.get("sub_type") or "").strip(),
                    str(payload.get("source_type") or "MANUAL").strip().upper(),
                    now,
                ),
            )
            row = conn.execute(
                f"SELECT * FROM {TBL_RELATIONS} WHERE relation_id = ?", (rid,)
            ).fetchone()
            return dict(row)

    def sync_physical_relations(
        self, connection_id: str, schema_name: str, physical_rels: List[Dict[str, Any]]
    ) -> int:
        """同步库内物理外键（替换该 Schema 下旧的 PHYSICAL 记录，保留 MANUAL 与 IMPORTED 记录）."""
        sch = _norm_key(schema_name)
        with self.store.module_db(scope="workspace") as conn:
            conn.execute(
                f"DELETE FROM {TBL_RELATIONS} WHERE connection_id = ? AND schema_name = ? AND source_type = 'PHYSICAL'",
                (connection_id, sch),
            )
        count = 0
        for rel in physical_rels or []:
            item = dict(rel)
            item["source_type"] = "PHYSICAL"
            sig = f"PHY-{connection_id[:8]}-{sch}-{item.get('child_table')}-{item.get('relation_name')}"
            self.upsert_relation(connection_id, schema_name, item, relation_id=sig[:64])
            count += 1
        return count

    def delete_relation(self, relation_id: str) -> bool:
        with self.store.module_db(scope="workspace") as conn:
            cur = conn.execute(
                f"DELETE FROM {TBL_RELATIONS} WHERE relation_id = ?", (relation_id,)
            )
            return bool(cur.rowcount)

    # ------------------------------------------------------------------
    # Private prefs
    # ------------------------------------------------------------------
    def get_local_prefs(self) -> Dict[str, str]:
        with self.store.module_db(scope="private") as conn:
            rows = conn.execute(f"SELECT pref_key, pref_val FROM {TBL_LOCAL_PREFS}").fetchall()
            return {str(r["pref_key"]): str(r["pref_val"]) for r in rows}

    def save_local_pref(self, key: str, value: str) -> None:
        now = _now_str()
        with self.store.module_db(scope="private") as conn:
            conn.execute(
                f"""
                INSERT INTO {TBL_LOCAL_PREFS} (pref_key, pref_val, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(pref_key) DO UPDATE SET
                    pref_val = excluded.pref_val,
                    updated_at = excluded.updated_at
                """,
                (str(key).strip(), str(value), now),
            )
