"""渤海银行元数据模板导出核心业务服务层 (service.py)."""

from __future__ import annotations

import datetime
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from core.platform.context import PlatformContext

from .ai_infer import infer_tables_preview
from .constants import (
    CORE_REQUIRED_GOVERNANCE_FIELDS,
    GOVERNANCE_FIELDS,
    STORAGE_MODE_DEFINITIONS,
    VOCAB_LABELS,
    check_storage_retention_violation,
    format_column_data_type,
    normalize_vocab_value,
    resolve_template_profile,
)
from .db_inspector import (
    list_schema_objects,
    load_standard_bindings_for_schema,
    load_tables_metadata,
    probe_physical_constraints,
)
from .excel_io import build_cbhb_workbook_bytes, parse_history_template_excel
from .storage import (
    META_KEY_LAST_CONN,
    META_KEY_LAST_SCHEMA,
    META_KEY_LAST_TEMPLATE,
    CbhbStorage,
)


def _norm(val: Any) -> str:
    return str(val or "").strip().lower()


class CbhbExportService:
    """渤海银行元数据模板配置、AI 批量推断预览、历史回导与双模板导出服务."""

    def __init__(self, ctx: PlatformContext) -> None:
        self.ctx = ctx
        self.storage = CbhbStorage(ctx.store)

    @staticmethod
    def ensure_schema(store: Any) -> None:
        CbhbStorage.ensure_schema(store)

    def _get_connection_profile(self, connection_id: str) -> Dict[str, Any]:
        for p in self.ctx.connection_hub.list_profiles() or []:
            if str(p.get("connection_id") or "") == connection_id:
                return dict(p)
        return {"connection_id": connection_id, "name": connection_id, "db_type": ""}

    # ------------------------------------------------------------------
    # Overview
    # ------------------------------------------------------------------
    def get_overview(self) -> Dict[str, Any]:
        connections = self.ctx.connection_hub.list_profiles() or []
        llm_models: List[Dict[str, Any]] = []
        if hasattr(self.ctx, "llm_hub") and hasattr(self.ctx.llm_hub, "list_available_models"):
            try:
                llm_models = list(self.ctx.llm_hub.list_available_models() or [])
            except Exception:
                llm_models = []
        return {
            "ok": True,
            "plugin_id": "cbhb",
            "connections": connections,
            "llm_models": llm_models,
            "vocab": self.storage.get_vocab(),
            "vocab_labels": VOCAB_LABELS,
            "storage_mode_definitions": STORAGE_MODE_DEFINITIONS,
            "last_conn_id": str(self.ctx.store.get_meta(META_KEY_LAST_CONN, "") or ""),
            "last_schema": str(self.ctx.store.get_meta(META_KEY_LAST_SCHEMA, "") or ""),
            "last_template_profile": str(self.ctx.store.get_meta(META_KEY_LAST_TEMPLATE, "AUTO") or "AUTO"),
            "local_prefs": self.storage.get_local_prefs(),
        }

    # ------------------------------------------------------------------
    # Schema workspace view
    # ------------------------------------------------------------------
    def get_schema_workspace(
        self,
        connection_id: str,
        schema_name: str,
        *,
        include_views_override: Optional[bool] = None,
    ) -> Dict[str, Any]:
        profile = self._get_connection_profile(connection_id)
        settings = self.storage.get_schema_settings(connection_id, schema_name)
        include_views = (
            bool(include_views_override)
            if include_views_override is not None
            else bool(settings.get("include_views"))
        )
        self.ctx.store.save_meta(META_KEY_LAST_CONN, connection_id)
        self.ctx.store.save_meta(META_KEY_LAST_SCHEMA, schema_name)

        objects = list_schema_objects(
            self.ctx, connection_id, schema_name, include_views=include_views
        )
        table_names = [o["table_name"] for o in objects]
        configs_map = self.storage.get_table_configs_for_schema(connection_id, schema_name)
        bindings_info = load_standard_bindings_for_schema(
            self.ctx, connection_id, schema_name, table_names
        )
        bindings_map = bindings_info["bindings"]
        cross_table_comments = bindings_info["table_comments_from_cross"]
        relations = self.storage.list_relations(connection_id, schema_name)

        fk_count_by_table: Dict[str, int] = {}
        for rel in relations:
            ct = _norm(rel.get("child_table"))
            if ct:
                fk_count_by_table[ct] = fk_count_by_table.get(ct, 0) + 1

        default_designer = str(settings.get("default_designer") or "").strip()
        default_storage = str(settings.get("default_storage_mode") or "A1").strip() or "A1"

        rows: List[Dict[str, Any]] = []
        bound_tables = 0
        cached_tables = 0
        gov_complete_tables = 0
        with_pk_tables = 0
        with_bpk_tables = 0

        for obj in objects:
            tname = obj["table_name"]
            tkey = _norm(tname)
            cfg = configs_map.get(tkey) or {}
            t_binds = bindings_map.get(tkey) or {}
            m2_cnt = sum(1 for b in t_binds.values() if b.get("bind_origin") == "MODULE2")
            m3_cnt = sum(1 for b in t_binds.values() if b.get("bind_origin") == "MODULE3")
            bound_cnt = len(t_binds)
            if bound_cnt > 0:
                bound_tables += 1
            if obj.get("columns_cached"):
                cached_tables += 1

            phys_pk = list(obj.get("physical_pk") or [])
            logical_pk = list(cfg.get("logical_pk") or [])
            eff_pk = phys_pk if phys_pk else logical_pk
            pk_source = "PHYSICAL" if phys_pk else ("LOGICAL" if logical_pk else "NONE")
            eff_bpk = list(cfg.get("business_pk") or [])
            if eff_pk:
                with_pk_tables += 1
            if eff_bpk:
                with_bpk_tables += 1

            effective_gov = {
                "table_cn_name": str(cfg.get("table_cn_name") or obj.get("table_comment") or cross_table_comments.get(tkey) or ""),
                "table_definition": str(cfg.get("table_definition") or cfg.get("table_cn_name") or obj.get("table_comment") or ""),
                "asset_catalog": str(cfg.get("asset_catalog") or ""),
                "model_designer": str(cfg.get("model_designer") or default_designer),
                "storage_mode": str(cfg.get("storage_mode") or default_storage),
                "retention_period": str(cfg.get("retention_period") or ""),
                "cleanup_method": str(cfg.get("cleanup_method") or ""),
                "table_type": str(cfg.get("table_type") or ""),
                "master_replica_flag": str(cfg.get("master_replica_flag") or ""),
                "replica_source_system": str(cfg.get("replica_source_system") or ""),
                "replica_source_table": str(cfg.get("replica_source_table") or ""),
                "is_trade_log": str(cfg.get("is_trade_log") or "否"),
                "retention_policy": str(cfg.get("retention_policy") or ""),
                "trade_log_note": str(cfg.get("trade_log_note") or ""),
            }
            missing_gov = [
                f for f in CORE_REQUIRED_GOVERNANCE_FIELDS if not str(effective_gov.get(f) or "").strip()
            ]
            if effective_gov.get("master_replica_flag") == "副本" and not effective_gov.get("replica_source_system"):
                missing_gov.append("replica_source_system")
            rule_err = check_storage_retention_violation(
                effective_gov.get("storage_mode", ""),
                effective_gov.get("retention_period", ""),
                effective_gov.get("retention_policy", ""),
            )
            gov_issues = [rule_err] if rule_err else []
            is_complete = len(missing_gov) == 0 and len(gov_issues) == 0
            if is_complete:
                gov_complete_tables += 1

            rows.append(
                {
                    "schema_name": obj["schema_name"],
                    "table_name": tname,
                    "object_type": obj["object_type"],
                    "table_comment": obj["table_comment"],
                    "columns_cached": obj["columns_cached"],
                    "cached_column_count": obj["cached_column_count"],
                    "bound_col_count": bound_cnt,
                    "module2_bound_count": m2_cnt,
                    "module3_bound_count": m3_cnt,
                    "physical_pk": phys_pk,
                    "logical_pk": logical_pk,
                    "effective_pk": eff_pk,
                    "pk_source": pk_source,
                    "business_pk": eff_bpk,
                    "fk_count": fk_count_by_table.get(tkey, 0),
                    "config": effective_gov,
                    "config_source": str(cfg.get("config_source") or ""),
                    "missing_gov_fields": missing_gov,
                    "governance_issues": gov_issues,
                    "is_gov_complete": is_complete,
                    "updated_at": str(cfg.get("updated_at") or ""),
                }
            )

        resolved_profile = resolve_template_profile(
            settings.get("template_profile", "AUTO"), str(profile.get("db_type") or "")
        )
        return {
            "ok": True,
            "connection_id": connection_id,
            "connection_name": str(profile.get("name") or connection_id),
            "db_type": str(profile.get("db_type") or ""),
            "schema_name": schema_name,
            "resolved_template_profile": resolved_profile,
            "schema_settings": settings,
            "vocab": self.storage.get_vocab(),
            "storage_mode_definitions": STORAGE_MODE_DEFINITIONS,
            "relations": relations,
            "summary": {
                "total_tables": len(rows),
                "cached_tables": cached_tables,
                "uncached_tables": len(rows) - cached_tables,
                "bound_tables": bound_tables,
                "gov_complete_tables": gov_complete_tables,
                "with_pk_tables": with_pk_tables,
                "with_bpk_tables": with_bpk_tables,
                "relation_count": len(relations),
            },
            "tables": rows,
        }

    # ------------------------------------------------------------------
    # Sync metadata & physical constraints
    # ------------------------------------------------------------------
    def sync_schema_metadata(
        self,
        connection_id: str,
        schema_name: str,
        *,
        table_names: Optional[List[str]] = None,
        force_refresh: bool = False,
        include_views: bool = False,
        progress_cb: Optional[Callable[..., None]] = None,
    ) -> Dict[str, Any]:
        if progress_cb:
            progress_cb(5, "准备同步", f"正在读取 {schema_name} 目录清单...", 0, 1)
        if force_refresh and hasattr(self.ctx.metadata_hub, "refresh_catalog"):
            try:
                self.ctx.metadata_hub.refresh_catalog(connection_id, schema_name)
            except Exception:
                pass
        objects = list_schema_objects(
            self.ctx,
            connection_id,
            schema_name,
            include_views=include_views,
            force_refresh_partitions=True,
        )
        all_names = [o["table_name"] for o in objects]
        target_names = [t for t in (table_names or []) if t] or all_names

        meta_map, meta_warnings = load_tables_metadata(
            self.ctx,
            connection_id,
            schema_name,
            target_names,
            force_refresh=force_refresh,
            allow_live_fetch=True,
            progress_cb=progress_cb,
        )
        if progress_cb:
            progress_cb(75, "探测约束", "正在只读探测物理主键、索引与物理外键...", len(meta_map), len(target_names))
        constraints = probe_physical_constraints(
            self.ctx, connection_id, schema_name, target_names
        )
        synced_fks = 0
        if constraints.get("foreign_keys"):
            synced_fks = self.storage.sync_physical_relations(
                connection_id, schema_name, constraints["foreign_keys"]
            )
        warnings = list(meta_warnings)
        if constraints.get("warning"):
            warnings.append(constraints["warning"])

        cached_ok = sum(1 for m in meta_map.values() if m.get("columns"))
        if progress_cb:
            progress_cb(100, "同步完成", f"已同步 {cached_ok}/{len(target_names)} 张表", cached_ok, len(target_names))
        return {
            "ok": True,
            "total_tables": len(target_names),
            "synced_tables": cached_ok,
            "physical_pk_count": len(constraints.get("pk_by_table") or {}),
            "physical_fk_count": synced_fks,
            "warnings": warnings,
            "warning": "；".join(warnings[:3]),
            "message": f"同步完成：{cached_ok}/{len(target_names)} 张表，物理外键 {synced_fks} 条",
        }

    # ------------------------------------------------------------------
    # Single table detail & config CRUD
    # ------------------------------------------------------------------
    def get_table_detail(
        self,
        connection_id: str,
        schema_name: str,
        table_name: str,
        *,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        profile = self._get_connection_profile(connection_id)
        settings = self.storage.get_schema_settings(connection_id, schema_name)
        eff_profile = resolve_template_profile(
            settings.get("template_profile", "AUTO"), str(profile.get("db_type") or "")
        )
        meta_map, warnings = load_tables_metadata(
            self.ctx,
            connection_id,
            schema_name,
            [table_name],
            force_refresh=force_refresh,
            allow_live_fetch=True,
        )
        tkey = _norm(table_name)
        tmeta = meta_map.get(tkey) or {"table_name": table_name, "schema_name": schema_name, "columns": []}
        constraints = probe_physical_constraints(self.ctx, connection_id, schema_name, [table_name])
        if constraints.get("warning"):
            warnings.append(constraints["warning"])

        pk_info = (constraints.get("pk_by_table") or {}).get(tkey)
        phys_pk = list(pk_info["columns"]) if pk_info else list(tmeta.get("primary_keys") or [])
        if not phys_pk:
            phys_pk = [str(c["column_name"]) for c in (tmeta.get("columns") or []) if c.get("is_primary_key")]

        cfg = self.storage.get_table_config(connection_id, schema_name, table_name) or {}
        logical_pk = list(cfg.get("logical_pk") or [])
        eff_pk = phys_pk if phys_pk else logical_pk
        eff_pk_set = {_norm(c) for c in eff_pk}
        phys_pk_set = {_norm(c) for c in phys_pk}
        bpk_list = list(cfg.get("business_pk") or [])
        bpk_set = {_norm(c) for c in bpk_list}

        bindings_info = load_standard_bindings_for_schema(
            self.ctx, connection_id, schema_name, [table_name]
        )
        t_binds = (bindings_info.get("bindings") or {}).get(tkey) or {}
        overrides = self.storage.get_column_overrides_for_table(connection_id, schema_name, table_name)
        relations = self.storage.list_relations(connection_id, schema_name)
        fk_cols: Set[str] = set()
        table_rels: List[Dict[str, Any]] = []
        for rel in relations:
            if _norm(rel.get("child_table")) == tkey or _norm(rel.get("parent_table")) == tkey:
                table_rels.append(rel)
            if _norm(rel.get("child_table")) == tkey:
                for m in str(rel.get("child_key_members") or "").split(","):
                    if m.strip():
                        fk_cols.add(_norm(m))

        default_sec = str(settings.get("default_security_level") or "4")
        cols_out: List[Dict[str, Any]] = []
        for col in tmeta.get("columns") or []:
            cname = str(col.get("column_name") or "")
            clow = _norm(cname)
            bind = t_binds.get(clow) or {}
            std_item = bind.get("std_item") or {}
            ov = overrides.get(clow) or {}
            cols_out.append(
                {
                    "ordinal_position": col.get("ordinal_position", 0),
                    "column_name": cname,
                    "data_type": format_column_data_type(
                        col.get("data_type"),
                        col.get("normalized_type"),
                        template_profile=eff_profile,
                    ),
                    "raw_data_type": str(col.get("data_type") or ""),
                    "is_not_null": bool(col.get("is_not_null")),
                    "column_default": col.get("column_default"),
                    "column_comment": str(col.get("column_comment") or ""),
                    "std_code": str(bind.get("std_code") or ""),
                    "bind_origin": str(bind.get("bind_origin") or ""),
                    "std_cn_name": str(std_item.get("cn_name") or ""),
                    "std_biz_definition": str(std_item.get("biz_definition") or ""),
                    "std_security_level": str(std_item.get("security_level") or ""),
                    "col_cn_name": str(ov.get("col_cn_name") or col.get("column_comment") or bind.get("cross_comment") or std_item.get("cn_name") or ""),
                    "col_en_name": str(ov.get("col_en_name") or ""),
                    "col_definition": str(ov.get("col_definition") or std_item.get("biz_definition") or col.get("column_comment") or ""),
                    "security_level": str(ov.get("security_level") or std_item.get("security_level") or default_sec),
                    "code_ref_type": str(ov.get("code_ref_type") or "None"),
                    "override": ov,
                    "is_physical_pk": clow in phys_pk_set,
                    "is_effective_pk": clow in eff_pk_set,
                    "is_business_pk": clow in bpk_set,
                    "is_fk": clow in fk_cols,
                }
            )

        return {
            "ok": True,
            "connection_id": connection_id,
            "schema_name": schema_name,
            "table_name": tmeta.get("table_name") or table_name,
            "table_comment": str(tmeta.get("table_comment") or ""),
            "physical_pk": phys_pk,
            "logical_pk": logical_pk,
            "effective_pk": eff_pk,
            "business_pk": bpk_list,
            "extra_indexes": (constraints.get("indexes_by_table") or {}).get(tkey) or [],
            "config": cfg,
            "columns": cols_out,
            "relations": table_rels,
            "warnings": warnings,
        }

    @staticmethod
    def _validate_governance_update(
        table_name: str,
        existing_cfg: Dict[str, Any],
        updates: Dict[str, Any],
        default_storage: str,
        *,
        mode: str = "overwrite",
    ) -> None:
        eff_mode = "fill_empty" if str(mode or "").lower() == "fill_empty" else "overwrite"
        cur = existing_cfg or {}

        def _resolve_val(field: str) -> str:
            old_v = str(cur.get(field) or "").strip()
            if field in updates and updates[field] is not None:
                new_v = normalize_vocab_value(field, str(updates[field]).strip())
                if eff_mode == "fill_empty":
                    return old_v if old_v else new_v
                return new_v
            return old_v

        eff_storage = _resolve_val("storage_mode") or default_storage
        eff_period = _resolve_val("retention_period")
        eff_policy = _resolve_val("retention_policy")

        changed_relevant = any(
            (field in updates and updates[field] is not None)
            and (
                (not str(cur.get(field) or "").strip())
                if eff_mode == "fill_empty"
                else True
            )
            and normalize_vocab_value(field, str(updates[field]).strip()) != str(cur.get(field) or "").strip()
            for field in ("storage_mode", "retention_period", "retention_policy")
        )
        if not changed_relevant and cur:
            return
        err = check_storage_retention_violation(eff_storage, eff_period, eff_policy)
        if err:
            raise ValueError(f"表 {table_name}：{err}")

    def save_table_config(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        conn_id = payload["connection_id"]
        sch = payload["schema_name"]
        tbl = payload["table_name"]
        updates = {k: payload[k] for k in GOVERNANCE_FIELDS if k in payload and payload[k] is not None}
        if "logical_pk" in payload and payload["logical_pk"] is not None:
            updates["logical_pk"] = payload["logical_pk"]
        if "business_pk" in payload and payload["business_pk"] is not None:
            updates["business_pk"] = payload["business_pk"]
        settings = self.storage.get_schema_settings(conn_id, sch)
        default_storage = str(settings.get("default_storage_mode") or "A1").strip() or "A1"
        existing = self.storage.get_table_config(conn_id, sch, tbl) or {}
        self._validate_governance_update(tbl, existing, updates, default_storage, mode="overwrite")
        saved_cfg = self.storage.upsert_table_config(
            conn_id, sch, tbl, updates, mode="overwrite", config_source="MANUAL"
        )
        ov_count = 0
        if payload.get("column_overrides") is not None:
            ov_count = self.storage.save_column_overrides(
                conn_id, sch, tbl, payload["column_overrides"], mode="overwrite"
            )
        return {"ok": True, "config": saved_cfg, "column_overrides_saved": ov_count}

    def batch_update_tables(
        self,
        connection_id: str,
        schema_name: str,
        table_names: List[str],
        updates: Dict[str, Any],
        *,
        mode: str = "overwrite",
    ) -> Dict[str, Any]:
        allowed_updates = {
            k: v for k, v in (updates or {}).items() if k in GOVERNANCE_FIELDS and v is not None
        }
        if not allowed_updates:
            raise ValueError("请至少指定一个要批量修改的治理属性")
        eff_mode = "fill_empty" if str(mode).lower() == "fill_empty" else "overwrite"
        settings = self.storage.get_schema_settings(connection_id, schema_name)
        default_storage = str(settings.get("default_storage_mode") or "A1").strip() or "A1"
        existing_map = self.storage.get_table_configs_for_schema(connection_id, schema_name)
        pairs: List[Tuple[str, Dict[str, Any]]] = []
        for raw_tname in table_names:
            tname = str(raw_tname or "").strip()
            if not tname:
                continue
            self._validate_governance_update(
                tname,
                existing_map.get(_norm(tname)) or {},
                allowed_updates,
                default_storage,
                mode=eff_mode,
            )
            pairs.append((tname, allowed_updates))
        updated_count = self.storage.bulk_upsert_table_configs(
            connection_id,
            schema_name,
            pairs,
            mode=eff_mode,
            config_source="MANUAL",
        )
        return {"ok": True, "updated_count": updated_count, "mode": eff_mode}

    def bulk_save_tables(
        self,
        connection_id: str,
        schema_name: str,
        items: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """单事务保存多张表的治理属性修改（供表目录页手动保存与 60s 自动保存调用）."""
        settings = self.storage.get_schema_settings(connection_id, schema_name)
        default_storage = str(settings.get("default_storage_mode") or "A1").strip() or "A1"
        existing_map = self.storage.get_table_configs_for_schema(connection_id, schema_name)
        pairs: List[Tuple[str, Dict[str, Any]]] = []
        for item in items or []:
            tname = str(item.get("table_name") or "").strip()
            raw_updates = item.get("updates") or {}
            if not tname or not isinstance(raw_updates, dict):
                continue
            cleaned: Dict[str, Any] = {
                k: v for k, v in raw_updates.items() if k in GOVERNANCE_FIELDS and v is not None
            }
            for pk_f in ("logical_pk", "business_pk"):
                if pk_f in raw_updates and raw_updates[pk_f] is not None:
                    cleaned[pk_f] = raw_updates[pk_f]
            if cleaned:
                self._validate_governance_update(
                    tname,
                    existing_map.get(_norm(tname)) or {},
                    cleaned,
                    default_storage,
                    mode="overwrite",
                )
                pairs.append((tname, cleaned))
        saved_count = self.storage.bulk_upsert_table_configs(
            connection_id,
            schema_name,
            pairs,
            mode="overwrite",
            config_source="MANUAL",
        )
        saved_at = datetime.datetime.now().strftime("%H:%M:%S")
        return {
            "ok": True,
            "saved_count": saved_count,
            "saved_at": saved_at,
            "message": f"已保存 {saved_count} 张表的治理配置",
        }

    # ------------------------------------------------------------------
    # AI batch inference (preview ONLY, then explicit adopt)
    # ------------------------------------------------------------------
    def ai_infer_preview(
        self,
        connection_id: str,
        schema_name: str,
        table_names: List[str],
        *,
        targets: List[str],
        provider_id: str = "",
        model: str = "",
        batch_size: int = 12,
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        if provider_id:
            self.storage.save_local_pref("last_ai_provider_id", provider_id)
        if model:
            self.storage.save_local_pref("last_ai_model", model)

        vocab = self.storage.get_vocab()
        profile = self._get_connection_profile(connection_id)
        settings = self.storage.get_schema_settings(connection_id, schema_name)
        eff_profile = resolve_template_profile(
            settings.get("template_profile", "AUTO"), str(profile.get("db_type") or "")
        )
        configs_map = self.storage.get_table_configs_for_schema(connection_id, schema_name)
        meta_map, _w = load_tables_metadata(
            self.ctx, connection_id, schema_name, table_names, force_refresh=False, allow_live_fetch=True
        )
        constraints = probe_physical_constraints(self.ctx, connection_id, schema_name, table_names)
        bindings_info = load_standard_bindings_for_schema(
            self.ctx, connection_id, schema_name, table_names
        )
        bindings_map = bindings_info["bindings"]

        tables_payload: List[Dict[str, Any]] = []
        for tname in table_names:
            tkey = _norm(tname)
            tmeta = meta_map.get(tkey) or {"table_name": tname, "columns": []}
            pk_info = (constraints.get("pk_by_table") or {}).get(tkey)
            phys_pk = list(pk_info["columns"]) if pk_info else list(tmeta.get("primary_keys") or [])
            if not phys_pk:
                phys_pk = [str(c["column_name"]) for c in (tmeta.get("columns") or []) if c.get("is_primary_key")]
            phys_pk_set = {_norm(c) for c in phys_pk}
            t_binds = bindings_map.get(tkey) or {}
            cols_info = []
            for c in tmeta.get("columns") or []:
                cname = str(c.get("column_name") or "")
                b = t_binds.get(_norm(cname)) or {}
                cols_info.append(
                    {
                        "column_name": cname,
                        "data_type": format_column_data_type(
                            c.get("data_type"),
                            c.get("normalized_type"),
                            template_profile=eff_profile,
                        ),
                        "column_comment": str(c.get("column_comment") or ""),
                        "is_not_null": bool(c.get("is_not_null")),
                        "is_physical_pk": _norm(cname) in phys_pk_set,
                        "std_code": str(b.get("std_code") or ""),
                    }
                )
            tables_payload.append(
                {
                    "table_name": tmeta.get("table_name") or tname,
                    "table_comment": str(tmeta.get("table_comment") or (configs_map.get(tkey) or {}).get("table_cn_name") or ""),
                    "physical_pk": phys_pk,
                    "current_config": configs_map.get(tkey) or {},
                    "columns": cols_info,
                }
            )

        return infer_tables_preview(
            self.ctx,
            tables_payload=tables_payload,
            vocab=vocab,
            schema_settings=settings,
            targets=targets,
            provider_id=provider_id,
            model=model,
            batch_size=batch_size,
            progress_cb=progress_cb,
            cancel_check=cancel_check,
        )

    def ai_adopt(
        self,
        connection_id: str,
        schema_name: str,
        items: List[Dict[str, Any]],
        *,
        mode: str = "fill_empty",
    ) -> Dict[str, Any]:
        eff_mode = "overwrite" if str(mode).lower() == "overwrite" else "fill_empty"
        settings = self.storage.get_schema_settings(connection_id, schema_name)
        default_storage = str(settings.get("default_storage_mode") or "A1").strip() or "A1"
        existing_map = self.storage.get_table_configs_for_schema(connection_id, schema_name)
        adopted = 0
        for item in items or []:
            tname = str(item.get("table_name") or "").strip()
            suggested = dict(item.get("suggested") or {})
            if not tname or not isinstance(suggested, dict) or not suggested:
                continue
            cur = existing_map.get(_norm(tname)) or {}
            if eff_mode == "fill_empty":
                cur_mode = str(cur.get("storage_mode") or "").strip()
                if cur_mode and cur_mode != "A5" and str(suggested.get("retention_period") or "").strip() == "永久":
                    suggested.pop("retention_period", None)
            if not suggested:
                continue
            self._validate_governance_update(tname, cur, suggested, default_storage, mode=eff_mode)
            self.storage.upsert_table_config(
                connection_id,
                schema_name,
                tname,
                suggested,
                mode=eff_mode,
                config_source="AI",
            )
            adopted += 1
        return {
            "ok": True,
            "adopted_count": adopted,
            "mode": eff_mode,
            "message": f"已采纳并保存 {adopted} 张表的 AI 推断配置",
        }

    # ------------------------------------------------------------------
    # Existing DDM Excel preview & import (overwrite / fill_empty)
    # ------------------------------------------------------------------
    @staticmethod
    def _filter_ddm_tables(
        parsed: Dict[str, Any],
        *,
        source_schema: str = "",
        match_scope: str = "all",
        selected_tables: Optional[List[str]] = None,
        existing_table_keys: Optional[Set[str]] = None,
    ) -> Tuple[List[Tuple[str, Dict[str, Any]]], int]:
        """按 DDM Schema、当前 Schema 命中范围及勾选表集合过滤待处理表."""
        src_sch = _norm(source_schema)
        scope = "matched_only" if _norm(match_scope) == "matched_only" else "all"
        sel_set = {_norm(t) for t in (selected_tables or []) if _norm(t)} if selected_tables is not None else None
        exist_set = existing_table_keys or set()

        t_cfgs = parsed.get("table_configs") or {}
        kept: List[Tuple[str, Dict[str, Any]]] = []
        skipped = 0
        for tkey, cfg in t_cfgs.items():
            cfg_sch = _norm(cfg.get("schema_name"))
            if src_sch and cfg_sch and cfg_sch != src_sch:
                skipped += 1
                continue
            if src_sch and not cfg_sch and tkey not in exist_set:
                skipped += 1
                continue
            if scope == "matched_only" and exist_set and tkey not in exist_set:
                skipped += 1
                continue
            if sel_set is not None and tkey not in sel_set:
                skipped += 1
                continue
            kept.append((tkey, cfg))
        return kept, skipped

    @staticmethod
    def _compute_smart_column_overrides(
        parsed_details: List[Dict[str, Any]],
        db_cols_by_name: Dict[str, Dict[str, Any]],
        existing_overrides: Dict[str, Dict[str, Any]],
        default_sec: str,
        merge_mode: str,
    ) -> List[Dict[str, Any]]:
        """将 DDM 所有字段与库表注释/默认值/现有覆写比对，仅生成真实差异或需清理旧覆写的记录."""
        eff_mode = "overwrite" if _norm(merge_mode) == "overwrite" else "fill_empty"
        out: List[Dict[str, Any]] = []
        for det in parsed_details or []:
            cname = str(det.get("column_name") or "").strip()
            if not cname:
                continue
            ckey = _norm(cname)
            db_col = db_cols_by_name.get(ckey) or {}
            cur_ov = existing_overrides.get(ckey) or {}
            db_comment = str(db_col.get("column_comment") or "").strip()

            ddm_cn = str(det.get("col_cn_name") or "").strip()
            ddm_en = str(det.get("col_en_name") or "").strip()
            ddm_def = str(det.get("col_definition") or "").strip()
            ddm_sec = str(det.get("security_level") or "").strip()
            ddm_ref = str(det.get("code_ref_type") or "").strip()

            eff_cn = ddm_cn if (ddm_cn and (not db_col or ddm_cn != db_comment)) else ""
            eff_en = ddm_en if (ddm_en and ddm_en.lower() != ckey) else ""
            eff_def = (
                ddm_def
                if (ddm_def and ddm_def != ddm_cn and (not db_col or ddm_def != db_comment))
                else ""
            )
            eff_sec = ddm_sec if (ddm_sec and ddm_sec != default_sec) else ""
            eff_ref = ddm_ref if (ddm_ref and ddm_ref.lower() != "none") else ""

            candidate = {
                "column_name": cname,
                "col_cn_name": eff_cn,
                "col_en_name": eff_en,
                "col_definition": eff_def,
                "security_level": eff_sec,
                "code_ref_type": eff_ref,
            }
            if eff_mode == "fill_empty":
                # 仅当至少有一个空缺项可补齐时产出
                has_fill = any(
                    candidate[f] and not str(cur_ov.get(f) or "").strip()
                    for f in ("col_cn_name", "col_en_name", "col_definition", "security_level", "code_ref_type")
                )
                if has_fill:
                    out.append(candidate)
            else:
                has_any_new = any(
                    candidate[f]
                    for f in ("col_cn_name", "col_en_name", "col_definition", "security_level", "code_ref_type")
                )
                has_diff_from_cur = any(
                    candidate[f] != str(cur_ov.get(f) or "").strip()
                    for f in ("col_cn_name", "col_en_name", "col_definition", "security_level", "code_ref_type")
                )
                if has_diff_from_cur and (has_any_new or bool(cur_ov)):
                    out.append(candidate)
        return out

    def preview_ddm_import(
        self,
        connection_id: str,
        schema_name: str,
        filename: str,
        content: bytes,
        *,
        merge_mode: str = "overwrite",
        source_schema: str = "",
        match_scope: str = "matched_only",
        sync_column_overrides: bool = True,
        sync_relations: bool = True,
    ) -> Dict[str, Any]:
        """只读解析现有 DDM Excel 并与当前 Schema 配置对比，返回前后差异预览（绝不写库）."""
        parsed = parse_history_template_excel(content, filename)
        eff_mode = "overwrite" if _norm(merge_mode) == "overwrite" else "fill_empty"
        eff_scope = "matched_only" if _norm(match_scope) == "matched_only" else "all"

        settings = self.storage.get_schema_settings(connection_id, schema_name)
        default_sec = str(settings.get("default_security_level") or "4").strip() or "4"
        try:
            objects = list_schema_objects(
                self.ctx, connection_id, schema_name, include_views=bool(settings.get("include_views"))
            )
        except Exception:
            objects = []
        existing_table_keys = {_norm(o["table_name"]) for o in objects}
        existing_table_names = [o["table_name"] for o in objects]
        configs_map = self.storage.get_table_configs_for_schema(connection_id, schema_name)
        overrides_map = self.storage.get_column_overrides_for_schema(connection_id, schema_name)
        try:
            meta_map, _w = (
                load_tables_metadata(
                    self.ctx,
                    connection_id,
                    schema_name,
                    existing_table_names,
                    force_refresh=False,
                    allow_live_fetch=False,
                )
                if existing_table_names
                else ({}, [])
            )
        except Exception:
            meta_map = {}

        # 统计全量 DDM 命中情况（按 source_schema 过滤但不按 matched_only 过滤）
        schema_filtered, _ = self._filter_ddm_tables(
            parsed,
            source_schema=source_schema,
            match_scope="all",
            existing_table_keys=existing_table_keys,
        )
        total_ddm_tables = len(schema_filtered)
        matched_total = sum(1 for tk, _ in schema_filtered if tk in existing_table_keys)
        unmatched_total = total_ddm_tables - matched_total

        effective_entries, _ = self._filter_ddm_tables(
            parsed,
            source_schema=source_schema,
            match_scope=eff_scope if existing_table_keys else "all",
            existing_table_keys=existing_table_keys,
        )

        col_details_map = parsed.get("column_details") or {}
        table_previews: List[Dict[str, Any]] = []
        will_update_tables = 0
        total_col_overrides = 0

        for tkey, cfg in effective_entries:
            tname = str(cfg.get("table_name") or tkey).strip()
            cur_cfg = configs_map.get(tkey) or {}
            in_catalog = bool(cfg.get("in_catalog", True))
            diffs: Dict[str, Dict[str, Any]] = {}
            changed_fields: List[str] = []

            if in_catalog:
                for f in GOVERNANCE_FIELDS:
                    if f not in cfg or cfg[f] is None:
                        continue
                    old_val = str(cur_cfg.get(f) or "").strip()
                    new_val = normalize_vocab_value(f, str(cfg[f]).strip())
                    eff_after = (old_val or new_val) if eff_mode == "fill_empty" else new_val
                    if eff_after != old_val:
                        changed_fields.append(f)
                        diffs[f] = {"before": old_val, "after": eff_after}

            for pk_f in ("logical_pk", "business_pk"):
                if pk_f in cfg and cfg[pk_f]:
                    old_list = list(cur_cfg.get(pk_f) or [])
                    new_list = list(cfg.get(pk_f) or [])
                    eff_list = (old_list if old_list else new_list) if eff_mode == "fill_empty" else new_list
                    if eff_list != old_list:
                        changed_fields.append(pk_f)
                        diffs[pk_f] = {"before": old_list, "after": eff_list}

            col_ov_count = 0
            if sync_column_overrides and col_details_map.get(tkey):
                tmeta = meta_map.get(tkey) or {}
                db_cols = {_norm(c.get("column_name")): c for c in (tmeta.get("columns") or [])}
                smart_ovs = self._compute_smart_column_overrides(
                    col_details_map.get(tkey) or [],
                    db_cols,
                    overrides_map.get(tkey) or {},
                    default_sec,
                    eff_mode,
                )
                col_ov_count = len(smart_ovs)
                total_col_overrides += col_ov_count

            if changed_fields or col_ov_count > 0:
                will_update_tables += 1

            table_previews.append(
                {
                    "table_name": tname,
                    "ddm_schema": str(cfg.get("schema_name") or ""),
                    "table_cn_name": str(cfg.get("table_cn_name") or cur_cfg.get("table_cn_name") or ""),
                    "matched_in_schema": tkey in existing_table_keys,
                    "in_catalog": in_catalog,
                    "has_existing_config": bool(cur_cfg),
                    "changed_fields": changed_fields,
                    "diffs": diffs,
                    "column_override_count": col_ov_count,
                    "logical_pk": list(cfg.get("logical_pk") or []),
                    "business_pk": list(cfg.get("business_pk") or []),
                }
            )

        table_previews.sort(
            key=lambda x: (
                0 if (x["changed_fields"] or x["column_override_count"] > 0) else 1,
                0 if x["matched_in_schema"] else 1,
                x["table_name"].lower(),
            )
        )

        # 计算真正新增的治理词条（与当前词表差集）
        cur_vocab = self.storage.get_vocab()
        vocab_new_items: Dict[str, List[str]] = {}
        vocab_new_count = 0
        for vk, vals in (parsed.get("vocab_additions") or {}).items():
            if vk not in cur_vocab:
                continue
            cur_set = set(cur_vocab[vk])
            new_vals = [v for v in vals if v and v not in cur_set]
            if new_vals:
                vocab_new_items[vk] = new_vals
                vocab_new_count += len(new_vals)

        rels = list(parsed.get("relations") or []) if sync_relations else []
        return {
            "ok": True,
            "summary": {
                "filename": filename,
                "detected_profile": parsed.get("detected_profile", "UNKNOWN"),
                "detected_schemas": parsed.get("detected_schemas") or [],
                "merge_mode": eff_mode,
                "match_scope": eff_scope if existing_table_keys else "all",
                "source_schema": source_schema,
                "schema_has_tables": bool(existing_table_keys),
                "total_ddm_tables": total_ddm_tables,
                "matched_tables": matched_total,
                "unmatched_tables": unmatched_total,
                "will_update_tables": will_update_tables,
                "total_column_overrides": total_col_overrides,
                "relation_count": len(rels),
                "vocab_new_count": vocab_new_count,
            },
            "tables": table_previews,
            "relations_preview": rels[:50],
            "vocab_new_items": vocab_new_items,
        }

    def import_history_excel(
        self,
        connection_id: str,
        schema_name: str,
        filename: str,
        content: bytes,
        *,
        merge_mode: str = "fill_empty",
        source_schema: str = "",
        match_scope: str = "all",
        selected_tables: Optional[List[str]] = None,
        sync_column_overrides: bool = True,
        sync_relations: bool = True,
        sync_vocab: bool = True,
        progress_cb: Optional[Callable[..., None]] = None,
    ) -> Dict[str, Any]:
        if progress_cb:
            progress_cb(15, "解析 DDM 模板", f"正在读取 {filename}...", 0, 1)
        parsed = parse_history_template_excel(content, filename)
        eff_mode = "overwrite" if str(merge_mode).lower() == "overwrite" else "fill_empty"
        eff_scope = "matched_only" if _norm(match_scope) == "matched_only" else "all"

        settings = self.storage.get_schema_settings(connection_id, schema_name)
        default_sec = str(settings.get("default_security_level") or "4").strip() or "4"
        try:
            objects = list_schema_objects(
                self.ctx, connection_id, schema_name, include_views=bool(settings.get("include_views"))
            )
        except Exception:
            objects = []
        existing_table_keys = {_norm(o["table_name"]) for o in objects}
        existing_table_names = [o["table_name"] for o in objects]
        overrides_map = self.storage.get_column_overrides_for_schema(connection_id, schema_name)
        try:
            meta_map, _w = (
                load_tables_metadata(
                    self.ctx,
                    connection_id,
                    schema_name,
                    existing_table_names,
                    force_refresh=False,
                    allow_live_fetch=False,
                )
                if existing_table_names
                else ({}, [])
            )
        except Exception:
            meta_map = {}

        entries, skipped_tables = self._filter_ddm_tables(
            parsed,
            source_schema=source_schema,
            match_scope=eff_scope if existing_table_keys else "all",
            selected_tables=selected_tables,
            existing_table_keys=existing_table_keys,
        )
        kept_tkeys = {tk for tk, _ in entries}
        total_t = len(entries)
        imported_tables = 0
        matched_tables = 0
        for idx, (tkey, cfg) in enumerate(entries, 1):
            tname = str(cfg.get("table_name") or tkey).strip()
            self.storage.upsert_table_config(
                connection_id,
                schema_name,
                tname,
                cfg,
                mode=eff_mode,
                config_source="IMPORTED",
            )
            imported_tables += 1
            if tkey in existing_table_keys:
                matched_tables += 1
            if progress_cb and (idx == total_t or idx % 40 == 0):
                pct = 20 + int(55 * idx / max(1, total_t))
                progress_cb(pct, "更新表配置", f"已更新 {idx}/{total_t} 张表", idx, total_t)

        ov_saved = 0
        if sync_column_overrides:
            col_details_map = parsed.get("column_details") or {}
            if col_details_map:
                for tkey in kept_tkeys:
                    details = col_details_map.get(tkey)
                    if not details:
                        continue
                    tmeta = meta_map.get(tkey) or {}
                    db_cols = {_norm(c.get("column_name")): c for c in (tmeta.get("columns") or [])}
                    smart_ovs = self._compute_smart_column_overrides(
                        details,
                        db_cols,
                        overrides_map.get(tkey) or {},
                        default_sec,
                        eff_mode,
                    )
                    if smart_ovs:
                        ov_saved += self.storage.save_column_overrides(
                            connection_id, schema_name, tkey, smart_ovs, mode=eff_mode
                        )
            else:
                for tkey, ov_list in (parsed.get("column_overrides") or {}).items():
                    if kept_tkeys and tkey not in kept_tkeys:
                        continue
                    ov_saved += self.storage.save_column_overrides(
                        connection_id, schema_name, tkey, ov_list, mode=eff_mode
                    )

        rel_saved = 0
        if sync_relations:
            for rel in parsed.get("relations") or []:
                rel_copy = dict(rel)
                rel_copy["source_type"] = "IMPORTED"
                sig = f"IMP-{connection_id[:8]}-{_norm(schema_name)}-{_norm(rel_copy.get('child_table'))}-{rel_copy.get('relation_name')}"
                self.storage.upsert_relation(connection_id, schema_name, rel_copy, relation_id=sig[:64])
                rel_saved += 1

        vocab_added = (
            self.storage.merge_vocab_values(parsed.get("vocab_additions") or {})
            if sync_vocab
            else {}
        )
        vocab_added_count = sum(int(v or 0) for v in vocab_added.values())
        action_label = "覆盖更新" if eff_mode == "overwrite" else "补齐回导"
        if progress_cb:
            progress_cb(
                100,
                "导入完成",
                f"已{action_label} {imported_tables} 张表，字段覆写 {ov_saved} 条，外键 {rel_saved} 条",
                imported_tables,
                max(1, imported_tables),
            )
        return {
            "ok": True,
            "filename": filename,
            "detected_profile": parsed.get("detected_profile", "UNKNOWN"),
            "merge_mode": eff_mode,
            "match_scope": eff_scope if existing_table_keys else "all",
            "imported_tables": imported_tables,
            "matched_tables": matched_tables,
            "skipped_tables": skipped_tables,
            "column_overrides_saved": ov_saved,
            "imported_relations": rel_saved,
            "vocab_added": vocab_added,
            "vocab_added_count": vocab_added_count,
            "message": f"DDM 模板{action_label}成功：更新 {imported_tables} 张表、{ov_saved} 条字段覆写、{rel_saved} 条关系",
        }

    # ------------------------------------------------------------------
    # Export preflight & Excel builder
    # ------------------------------------------------------------------
    def _assemble_export_dataset(
        self,
        connection_id: str,
        schema_name: str,
        *,
        template_profile: Optional[str] = None,
        export_scope: Optional[str] = None,
        include_views: Optional[bool] = None,
        include_non_pk_indexes: Optional[bool] = None,
        fill_extended_std_cols: Optional[bool] = None,
        selected_tables: Optional[List[str]] = None,
        auto_fetch_uncached: bool = True,
        progress_cb: Optional[Callable[..., None]] = None,
    ) -> Dict[str, Any]:
        profile = self._get_connection_profile(connection_id)
        settings = dict(self.storage.get_schema_settings(connection_id, schema_name))
        if template_profile is not None:
            settings["template_profile"] = template_profile
        if export_scope is not None:
            settings["export_scope"] = str(export_scope).upper()
        if include_views is not None:
            settings["include_views"] = bool(include_views)
        if include_non_pk_indexes is not None:
            settings["include_non_pk_indexes"] = bool(include_non_pk_indexes)
        if fill_extended_std_cols is not None:
            settings["fill_extended_std_cols"] = bool(fill_extended_std_cols)
        if selected_tables is not None:
            settings["selected_tables"] = list(selected_tables)

        eff_profile = resolve_template_profile(
            settings.get("template_profile", "AUTO"), str(profile.get("db_type") or "")
        )
        eff_scope = str(settings.get("export_scope") or "ALL").upper()
        eff_views = bool(settings.get("include_views"))

        objects = list_schema_objects(
            self.ctx, connection_id, schema_name, include_views=eff_views
        )
        all_names = [o["table_name"] for o in objects]
        bindings_info = load_standard_bindings_for_schema(
            self.ctx, connection_id, schema_name, all_names
        )
        bindings_map = bindings_info["bindings"]
        cross_table_comments = bindings_info["table_comments_from_cross"]

        # 按导出范围筛选目标表
        sel_set = {_norm(t) for t in (settings.get("selected_tables") or []) if _norm(t)}
        chosen_objects: List[Dict[str, Any]] = []
        for obj in objects:
            tkey = _norm(obj["table_name"])
            if eff_scope == "BOUND_ONLY" and not bindings_map.get(tkey):
                continue
            if eff_scope == "SELECTED" and tkey not in sel_set:
                continue
            chosen_objects.append(obj)

        chosen_names = [o["table_name"] for o in chosen_objects]
        meta_map, meta_warnings = load_tables_metadata(
            self.ctx,
            connection_id,
            schema_name,
            chosen_names,
            force_refresh=False,
            allow_live_fetch=auto_fetch_uncached,
            progress_cb=progress_cb,
        )
        constraints = probe_physical_constraints(
            self.ctx, connection_id, schema_name, chosen_names
        )
        if constraints.get("foreign_keys"):
            self.storage.sync_physical_relations(
                connection_id, schema_name, constraints["foreign_keys"]
            )
        warnings = list(meta_warnings)
        if constraints.get("warning"):
            warnings.append(constraints["warning"])

        configs_map = self.storage.get_table_configs_for_schema(connection_id, schema_name)
        overrides_map = self.storage.get_column_overrides_for_schema(connection_id, schema_name)
        relations = self.storage.list_relations(connection_id, schema_name)

        table_records: List[Dict[str, Any]] = []
        for obj in chosen_objects:
            tname = obj["table_name"]
            tkey = _norm(tname)
            tmeta = meta_map.get(tkey) or {"table_name": tname, "schema_name": schema_name, "columns": []}
            cfg = configs_map.get(tkey) or {}
            pk_info = (constraints.get("pk_by_table") or {}).get(tkey)
            phys_pk = list(pk_info["columns"]) if pk_info else list(tmeta.get("primary_keys") or [])
            if not phys_pk:
                phys_pk = [str(c["column_name"]) for c in (tmeta.get("columns") or []) if c.get("is_primary_key")]
            logical_pk = list(cfg.get("logical_pk") or [])
            eff_pk = phys_pk if phys_pk else logical_pk
            eff_bpk = list(cfg.get("business_pk") or [])
            pk_index_name = pk_info["name"] if pk_info else f"{tname}_pkey"

            t_binds = bindings_map.get(tkey) or {}
            t_ovs = overrides_map.get(tkey) or {}
            cols_enriched: List[Dict[str, Any]] = []
            for c in tmeta.get("columns") or []:
                cname = str(c.get("column_name") or "")
                clow = _norm(cname)
                b = t_binds.get(clow) or {}
                cols_enriched.append(
                    {
                        **c,
                        "std_code": str(b.get("std_code") or ""),
                        "bind_origin": str(b.get("bind_origin") or ""),
                        "cross_comment": str(b.get("cross_comment") or ""),
                        "std_item": b.get("std_item") or {},
                        "override": t_ovs.get(clow) or {},
                    }
                )

            table_records.append(
                {
                    "schema_name": obj["schema_name"] or schema_name,
                    "table_name": tname,
                    "object_type": obj["object_type"],
                    "table_comment": str(tmeta.get("table_comment") or obj.get("table_comment") or cross_table_comments.get(tkey) or ""),
                    "config": cfg,
                    "physical_pk": phys_pk,
                    "logical_pk": logical_pk,
                    "effective_pk": eff_pk,
                    "effective_bpk": eff_bpk,
                    "pk_index_name": pk_index_name,
                    "unique_keys": tmeta.get("unique_keys") or obj.get("unique_keys") or [],
                    "extra_indexes": (constraints.get("indexes_by_table") or {}).get(tkey) or [],
                    "columns": cols_enriched,
                    "uncached": bool(tmeta.get("uncached")) or not cols_enriched,
                }
            )

        return {
            "resolved_template_profile": eff_profile,
            "schema_settings": settings,
            "table_records": table_records,
            "relations": relations,
            "warnings": warnings,
        }

    def export_preflight(
        self,
        connection_id: str,
        schema_name: str,
        *,
        template_profile: Optional[str] = None,
        export_scope: Optional[str] = None,
        include_views: Optional[bool] = None,
        selected_tables: Optional[List[str]] = None,
        auto_fetch_uncached: bool = True,
        progress_cb: Optional[Callable[..., None]] = None,
    ) -> Dict[str, Any]:
        ds = self._assemble_export_dataset(
            connection_id,
            schema_name,
            template_profile=template_profile,
            export_scope=export_scope,
            include_views=include_views,
            selected_tables=selected_tables,
            auto_fetch_uncached=auto_fetch_uncached,
            progress_cb=progress_cb,
        )
        records = ds["table_records"]
        settings = ds["schema_settings"]
        default_designer = str(settings.get("default_designer") or "").strip()

        total_cols = 0
        bound_cols = 0
        unbound_cols = 0
        uncached_tables = 0
        missing_asset = 0
        missing_retention = 0
        missing_designer = 0
        missing_pk = 0
        missing_bpk = 0
        storage_retention_conflict = 0
        issues: List[Dict[str, Any]] = []
        default_storage = str(settings.get("default_storage_mode") or "A1").strip() or "A1"

        for rec in records:
            cfg = rec.get("config") or {}
            cols = rec.get("columns") or []
            total_cols += len(cols)
            t_bound = sum(1 for c in cols if c.get("std_code"))
            bound_cols += t_bound
            unbound_cols += len(cols) - t_bound

            t_issues: List[str] = []
            if rec.get("uncached"):
                uncached_tables += 1
                t_issues.append("未缓存字段")
            if not str(cfg.get("asset_catalog") or "").strip():
                missing_asset += 1
                t_issues.append("缺资产目录")
            if not str(cfg.get("retention_policy") or "").strip():
                missing_retention += 1
                t_issues.append("缺保留策略")
            if not (str(cfg.get("model_designer") or "").strip() or default_designer):
                missing_designer += 1
                t_issues.append("缺模型设计师")
            if check_storage_retention_violation(
                str(cfg.get("storage_mode") or default_storage).strip(),
                str(cfg.get("retention_period") or "").strip(),
                str(cfg.get("retention_policy") or "").strip(),
            ):
                storage_retention_conflict += 1
                t_issues.append("非A5不可设永久")
            if not rec.get("effective_pk"):
                missing_pk += 1
                t_issues.append("无主键")
            if not rec.get("effective_bpk"):
                missing_bpk += 1
                t_issues.append("无业务主键")
            if t_issues:
                issues.append(
                    {
                        "table_name": rec["table_name"],
                        "table_comment": rec.get("table_comment") or "",
                        "issues": t_issues,
                    }
                )

        if progress_cb:
            progress_cb(100, "体检完成", f"共检视 {len(records)} 张表", len(records), max(1, len(records)))

        return {
            "ok": True,
            "connection_id": connection_id,
            "schema_name": schema_name,
            "resolved_template_profile": ds["resolved_template_profile"],
            "export_scope": settings.get("export_scope", "ALL"),
            "stats": {
                "export_table_count": len(records),
                "total_column_count": total_cols,
                "bound_column_count": bound_cols,
                "unbound_column_count": unbound_cols,
                "uncached_table_count": uncached_tables,
                "missing_asset_catalog_count": missing_asset,
                "missing_retention_policy_count": missing_retention,
                "missing_designer_count": missing_designer,
                "missing_pk_count": missing_pk,
                "missing_bpk_count": missing_bpk,
                "storage_retention_conflict_count": storage_retention_conflict,
                "relation_count": len(ds["relations"]),
            },
            "issue_tables": issues[:100],
            "total_issue_tables": len(issues),
            "warnings": ds["warnings"],
            "warning": "；".join(ds["warnings"][:3]),
            "message": f"导出体检完成：待导出 {len(records)} 张表 / {total_cols} 个字段",
        }

    def export_excel_bytes(
        self,
        connection_id: str,
        schema_name: str,
        *,
        template_profile: Optional[str] = None,
        export_scope: Optional[str] = None,
        include_views: Optional[bool] = None,
        include_non_pk_indexes: Optional[bool] = None,
        fill_extended_std_cols: Optional[bool] = None,
        selected_tables: Optional[List[str]] = None,
        auto_fetch_uncached: bool = True,
        progress_cb: Optional[Callable[..., None]] = None,
    ) -> Tuple[bytes, str, Dict[str, Any]]:
        ds = self._assemble_export_dataset(
            connection_id,
            schema_name,
            template_profile=template_profile,
            export_scope=export_scope,
            include_views=include_views,
            include_non_pk_indexes=include_non_pk_indexes,
            fill_extended_std_cols=fill_extended_std_cols,
            selected_tables=selected_tables,
            auto_fetch_uncached=auto_fetch_uncached,
            progress_cb=progress_cb,
        )
        eff_profile = ds["resolved_template_profile"]
        self.ctx.store.save_meta(META_KEY_LAST_TEMPLATE, eff_profile)

        if progress_cb:
            progress_cb(85, "生成 Excel 模板", f"正在写入 {eff_profile} 模板 5 个 Sheet...", 0, 1)

        content = build_cbhb_workbook_bytes(
            template_profile=eff_profile,
            schema_name=schema_name,
            table_records=ds["table_records"],
            relations=ds["relations"],
            schema_settings=ds["schema_settings"],
        )
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_sch = "".join(ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in schema_name) or "schema"
        filename = f"Model_4_{eff_profile}_{safe_sch}_{ts}.xlsx"
        stats = {
            "template_profile": eff_profile,
            "table_count": len(ds["table_records"]),
            "column_count": sum(len(r.get("columns") or []) for r in ds["table_records"]),
            "relation_count": len(ds["relations"]),
            "warnings": ds["warnings"],
        }
        if progress_cb:
            progress_cb(100, "导出完成", f"已生成 {filename}", stats["table_count"], max(1, stats["table_count"]))
        return content, filename, stats
