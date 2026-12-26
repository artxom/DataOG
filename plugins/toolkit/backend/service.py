"""便利工具箱核心业务编排服务 (service.py)."""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.platform.context import PlatformContext

from .ai_assistant import ToolkitAIAssistant
from .audit import AUDIT_ITEMS_TABLE, AUDIT_RUNS_TABLE, AuditService
from .db_session import TABLE_LOCK_REGISTRY
from .ddl_snapshots import DDL_SNAPSHOTS_TABLE, DdlSnapshotService, parse_imported_bundle
from .dialects import describe_connection_dialect
from .dialects.base import clean_column_name_input, extract_string_type_length
from .dialects.inceptor import parse_inceptor_create_table_ddl
from .presets import PRESETS_TABLE, PresetService
from .run_lifecycle import (
    ACTIVE_RUN_REGISTRY,
    reconcile_stale_running_runs,
    terminate_or_reclaim_run,
)
from .tools import get_tool_registry
from .tools.copy_date import LIVE_PROGRESS_STORE
from .tools.ddl_sync import DDL_SYNC_PROGRESS_STORE
from .tools.kill_lock import KILL_LOCK_PROGRESS_STORE

META_KEY_LAST_TOOL = "toolkit_last_tool_id"
META_KEY_LAST_CONN = "toolkit_last_connection_id"

_DATE_COL_NAME_HINT_RE = re.compile(
    r"(?:^|_)(?:dt|date|day|ymd|rq|pt|p_dt|pt_dt|part_dt|partdate|biz_dt|bizdate|etl_dt|etldate|"
    r"stat_dt|statdate|data_dt|datadate|tx_dt|txdate|tx_time|tr_dt|trdate|trade_dt|settle_dt|"
    r"load_dt|loaddate|batch_dt|work_dt|proc_dt|rpt_dt|snap_dt|snsh_dt|dw_snsh_dt|asof_dt|"
    r"open_date|create_time|create_dt|update_time|update_dt|modify_dt|busi_date|busidate|"
    r"acct_date|acctdate|ods_date|odsdate|occur_dt|post_dt|trans_dt|eff_dt|exp_dt|"
    r"sjrq|jyrq|tjrq|cjrq|khrq|ywrq|qsrq|gzrq|jzrq)(?:$|_)",
    re.IGNORECASE,
)


class ToolkitService:
    """统一编排工具注册表、方言能力展示、不可变审计账本、工作区模板与轻量 AI 辅助."""

    def __init__(self, ctx: PlatformContext) -> None:
        self.ctx = ctx
        self.audit = AuditService(ctx.store)
        self.presets = PresetService(ctx.store)
        self.ddl_snapshots = DdlSnapshotService(ctx.store)
        self.ai = ToolkitAIAssistant(ctx)
        self.registry = get_tool_registry()

    @staticmethod
    def ensure_schema(store: Any) -> None:
        AuditService.ensure_schema(store)
        PresetService.ensure_schema(store)
        DdlSnapshotService.ensure_schema(store)

    @staticmethod
    def on_startup(ctx: Any) -> None:
        ToolkitService.ensure_schema(ctx.store)
        reconcile_stale_running_runs(ctx.store, task_progress=getattr(ctx, "task_progress", None))

    def get_overview(self) -> Dict[str, Any]:
        task_progress = getattr(self.ctx, "task_progress", None)
        reconcile_stale_running_runs(self.ctx.store, task_progress=task_progress)

        conns_raw = self.ctx.connection_hub.list_profiles() or []
        enriched_conns: List[Dict[str, Any]] = []
        for c in conns_raw:
            item = dict(c)
            item["dialect"] = describe_connection_dialect(item)
            enriched_conns.append(item)

        recent_runs = self.audit.list_runs(page=1, page_size=12)
        for item in recent_runs.get("items") or []:
            item["is_live"] = ACTIVE_RUN_REGISTRY.is_run_alive(
                str(item.get("run_id") or ""), task_progress=task_progress
            )
        presets = self.presets.list_presets()
        ddl_snapshots = self.ddl_snapshots.list_snapshots(limit=50)
        llm_models = []
        try:
            llm_models = self.ctx.llm_hub.list_available_models() or []
        except Exception:
            llm_models = []

        return {
            "ok": True,
            "plugin_id": "toolkit",
            "tables": {
                "workspace": [PRESETS_TABLE, DDL_SNAPSHOTS_TABLE],
                "private": [AUDIT_RUNS_TABLE, AUDIT_ITEMS_TABLE],
            },
            "last_tool_id": self.ctx.store.get_meta(META_KEY_LAST_TOOL, "copy_date") or "copy_date",
            "last_connection_id": self.ctx.store.get_meta(META_KEY_LAST_CONN, "") or "",
            "tools": self.registry.list_descriptors(include_planned=True),
            "connections": enriched_conns,
            "recent_runs": recent_runs["items"],
            "total_runs": recent_runs["total"],
            "presets": presets,
            "ddl_snapshots": ddl_snapshots,
            "active_locks": TABLE_LOCK_REGISTRY.snapshot(),
            "active_runs": ACTIVE_RUN_REGISTRY.snapshot(task_progress=task_progress),
            "ai_ready": len(llm_models) > 0,
            "ai_models": llm_models[:8],
        }

    def list_tools(self) -> List[Dict[str, Any]]:
        return self.registry.list_descriptors(include_planned=True)

    def suggest_date_columns(self, connection_id: str, tables: List[str]) -> Dict[str, Any]:
        """根据已勾选表的元数据自动联想候选日期列（优先识别分区键及 DATE/VARCHAR/INT 日期列，按命中表数和置信度排序）."""
        scored: Dict[str, Dict[str, Any]] = {}
        prof = self.ctx.connection_hub.require_profile(connection_id)
        def_schema = str(getattr(prof, "default_schema", "") or "")

        for raw_fq in (tables or [])[:15]:
            fq = str(raw_fq or "").strip()
            if not fq:
                continue
            if "." in fq:
                sch, tbl = fq.split(".", 1)
            else:
                sch, tbl = def_schema, fq
            try:
                tmeta = self.ctx.metadata_hub.get_table_metadata(connection_id, sch, tbl)
            except Exception:
                continue
            if not tmeta:
                continue

            cols = tmeta.get("columns", []) if isinstance(tmeta, dict) else (getattr(tmeta, "columns", None) or [])
            raw_pkeys = (
                tmeta.get("partition_keys", [])
                if isinstance(tmeta, dict)
                else (getattr(tmeta, "partition_keys", None) or [])
            )
            raw_ddl = str(
                (tmeta.get("raw_ddl") if isinstance(tmeta, dict) else getattr(tmeta, "raw_ddl", "")) or ""
            ).strip()

            part_key_set: set[str] = set()
            part_key_names: List[str] = []
            part_type_hints: Dict[str, str] = {}
            for pk in raw_pkeys or ():
                pkn = clean_column_name_input(pk)
                if pkn and pkn.lower() not in part_key_set:
                    part_key_set.add(pkn.lower())
                    part_key_names.append(pkn)

            if raw_ddl:
                ddl_parsed = parse_inceptor_create_table_ddl(raw_ddl)
                for pm in ddl_parsed.get("partition_cols") or ():
                    pkn = clean_column_name_input(pm.name)
                    if not pkn:
                        continue
                    if pkn.lower() not in part_key_set:
                        part_key_set.add(pkn.lower())
                        part_key_names.append(pkn)
                    if pm.raw_type:
                        part_type_hints.setdefault(pkn.lower(), pm.raw_type)

            # 合并普通列与分区键（兼容 metadata_hub 仅缓存普通列而分区键挂在 partition_keys/raw_ddl 的场景）
            cand_cols: Dict[str, Tuple[str, str, bool]] = {}
            for c in cols:
                cname = clean_column_name_input(
                    c.get("column_name") if isinstance(c, dict) else getattr(c, "column_name", "") or ""
                )
                ctype = str(c.get("data_type") if isinstance(c, dict) else getattr(c, "data_type", "") or "").strip()
                if not cname:
                    continue
                kl = cname.lower()
                is_pk = kl in part_key_set or bool(
                    c.get("is_partition_key") if isinstance(c, dict) else getattr(c, "is_partition_key", False)
                )
                if is_pk:
                    part_key_set.add(kl)
                cand_cols[kl] = (cname, ctype or part_type_hints.get(kl, ""), is_pk)

            for pkn in part_key_names:
                kl = pkn.lower()
                if kl not in cand_cols:
                    cand_cols[kl] = (pkn, part_type_hints.get(kl, ""), True)

            for kl, (cname, ctype, is_pk) in cand_cols.items():
                low_t = ctype.lower()
                score = 0
                if is_pk:
                    score += 6
                if "date" in low_t or "time" in low_t:
                    score += 4
                if _DATE_COL_NAME_HINT_RE.search(cname):
                    score += 5
                str_len = extract_string_type_length(ctype)
                if str_len in (8, 10):
                    score += 2
                if is_pk and (
                    not low_t
                    or any(tok in low_t for tok in ("varchar", "char", "string", "int", "date", "time"))
                ):
                    score += 2
                if score <= 0:
                    continue
                cur = scored.get(kl) or {
                    "column_name": cname,
                    "data_type": ctype,
                    "table_hits": 0,
                    "score": 0,
                    "is_partition_key": False,
                }
                cur["table_hits"] += 1
                cur["score"] += score
                if is_pk:
                    cur["is_partition_key"] = True
                if not cur["data_type"] and ctype:
                    cur["data_type"] = ctype
                scored[kl] = cur

        ranked = sorted(scored.values(), key=lambda x: (-x["table_hits"], -x["score"], x["column_name"].lower()))
        return {"ok": True, "suggestions": ranked[:12]}

    def plan_copy_date(
        self,
        params: Dict[str, Any],
        *,
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        conn_id = str(params.get("connection_id") or "").strip()
        if conn_id:
            try:
                self.ctx.store.save_meta(META_KEY_LAST_CONN, conn_id)
                self.ctx.store.save_meta(META_KEY_LAST_TOOL, "copy_date")
            except Exception:
                pass
        tool = self.registry.get("copy_date")
        return tool.plan(self.ctx, params, progress_cb=progress_cb, cancel_check=cancel_check)

    def execute_copy_date(
        self,
        params: Dict[str, Any],
        *,
        task_id: str = "",
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        conn_id = str(params.get("connection_id") or "").strip()
        if conn_id:
            try:
                self.ctx.store.save_meta(META_KEY_LAST_CONN, conn_id)
                self.ctx.store.save_meta(META_KEY_LAST_TOOL, "copy_date")
            except Exception:
                pass
        tool = self.registry.get("copy_date")
        return tool.execute(
            self.ctx, params, task_id=task_id, progress_cb=progress_cb, cancel_check=cancel_check
        )

    @staticmethod
    def get_copy_date_progress(task_id: str) -> Dict[str, Any]:
        snap = LIVE_PROGRESS_STORE.get(str(task_id or "").strip())
        if not snap:
            return {"ok": True, "found": False, "progress": None}
        return {"ok": True, "found": True, "progress": snap}

    def scan_kill_lock(
        self,
        params: Dict[str, Any],
        *,
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        conn_id = str(params.get("connection_id") or "").strip()
        if conn_id:
            try:
                self.ctx.store.save_meta(META_KEY_LAST_CONN, conn_id)
                self.ctx.store.save_meta(META_KEY_LAST_TOOL, "dws_session_guard")
            except Exception:
                pass
        tool = self.registry.get("dws_session_guard")
        return tool.plan(self.ctx, params, progress_cb=progress_cb, cancel_check=cancel_check)

    def execute_kill_lock(
        self,
        params: Dict[str, Any],
        *,
        task_id: str = "",
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        conn_id = str(params.get("connection_id") or "").strip()
        if conn_id:
            try:
                self.ctx.store.save_meta(META_KEY_LAST_CONN, conn_id)
                self.ctx.store.save_meta(META_KEY_LAST_TOOL, "dws_session_guard")
            except Exception:
                pass
        tool = self.registry.get("dws_session_guard")
        return tool.execute(
            self.ctx, params, task_id=task_id, progress_cb=progress_cb, cancel_check=cancel_check
        )

    @staticmethod
    def get_kill_lock_progress(task_id: str) -> Dict[str, Any]:
        snap = KILL_LOCK_PROGRESS_STORE.get(str(task_id or "").strip())
        if not snap:
            return {"ok": True, "found": False, "progress": None}
        return {"ok": True, "found": True, "progress": snap}

    def plan_ddl_sync(
        self,
        params: Dict[str, Any],
        *,
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        conn_id = str(params.get("source_connection_id") or params.get("target_connection_id") or "").strip()
        if conn_id:
            try:
                self.ctx.store.save_meta(META_KEY_LAST_CONN, conn_id)
                self.ctx.store.save_meta(META_KEY_LAST_TOOL, "ddl_extract_restore")
            except Exception:
                pass
        tool = self.registry.get("ddl_extract_restore")
        return tool.plan(self.ctx, params, progress_cb=progress_cb, cancel_check=cancel_check)

    def execute_ddl_sync(
        self,
        params: Dict[str, Any],
        *,
        task_id: str = "",
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        conn_id = str(params.get("source_connection_id") or params.get("target_connection_id") or "").strip()
        if conn_id:
            try:
                self.ctx.store.save_meta(META_KEY_LAST_CONN, conn_id)
                self.ctx.store.save_meta(META_KEY_LAST_TOOL, "ddl_extract_restore")
            except Exception:
                pass
        tool = self.registry.get("ddl_extract_restore")
        return tool.execute(
            self.ctx, params, task_id=task_id, progress_cb=progress_cb, cancel_check=cancel_check
        )

    @staticmethod
    def get_ddl_sync_progress(task_id: str) -> Dict[str, Any]:
        snap = DDL_SYNC_PROGRESS_STORE.get(str(task_id or "").strip())
        if not snap:
            return {"ok": True, "found": False, "progress": None}
        return {"ok": True, "found": True, "progress": snap}

    def list_ddl_backups(
        self,
        *,
        connection_id: str = "",
        run_id: str = "",
        schema_filter: str = "",
    ) -> Dict[str, Any]:
        tool = self.registry.get("ddl_extract_restore")
        return tool.list_backups(
            self.ctx,
            connection_id=connection_id,
            run_id=run_id,
            schema_filter=schema_filter,
        )

    def cleanup_ddl_backups(
        self,
        params: Dict[str, Any],
        *,
        task_id: str = "",
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        tool = self.registry.get("ddl_extract_restore")
        return tool.cleanup_backups(
            self.ctx,
            params,
            task_id=task_id,
            progress_cb=progress_cb,
            cancel_check=cancel_check,
        )

    def list_ddl_snapshots(self, limit: int = 50) -> List[Dict[str, Any]]:
        return self.ddl_snapshots.list_snapshots(limit=limit)

    def get_ddl_snapshot(self, snapshot_id: str) -> Dict[str, Any]:
        return self.ddl_snapshots.get_snapshot(snapshot_id)

    def import_ddl_snapshot(
        self,
        *,
        content: str,
        filename: str = "",
        name: str = "",
        default_schema: str = "public",
        notes: str = "",
    ) -> Dict[str, Any]:
        parsed = parse_imported_bundle(content, filename=filename, default_schema=default_schema)
        snap_name = (
            str(name or "").strip()
            or parsed.get("name")
            or (re.sub(r"\.(?:json|csv|sql)$", "", str(filename or "").strip(), flags=re.IGNORECASE) if filename else "")
            or f"导入快照_{len(parsed['items'])}表"
        )
        saved = self.ddl_snapshots.save_snapshot(
            name=snap_name,
            items=parsed["items"],
            source_db_type=parsed.get("source_db_type") or "",
            source_env_label=parsed.get("source_env_label") or f"{parsed['format'].upper()} 导入",
            notes=notes or f"由 {filename or parsed['format']} 导入",
        )
        return {"ok": True, "format": parsed["format"], "snapshot": saved}

    def delete_ddl_snapshot(self, snapshot_id: str) -> bool:
        return self.ddl_snapshots.delete_snapshot(snapshot_id)

    def export_ddl_snapshot(self, snapshot_id: str, fmt: str = "sql") -> Tuple[bytes, str, str]:
        return self.ddl_snapshots.export_snapshot(snapshot_id, fmt=fmt)

    def list_audit_runs(
        self,
        *,
        tool_id: str = "",
        connection_id: str = "",
        status: str = "",
        keyword: str = "",
        page: int = 1,
        page_size: int = 30,
    ) -> Dict[str, Any]:
        task_progress = getattr(self.ctx, "task_progress", None)
        reconcile_stale_running_runs(self.ctx.store, task_progress=task_progress)
        res = self.audit.list_runs(
            tool_id=tool_id,
            connection_id=connection_id,
            status=status,
            keyword=keyword,
            page=page,
            page_size=page_size,
        )
        for item in res.get("items") or []:
            item["is_live"] = ACTIVE_RUN_REGISTRY.is_run_alive(
                str(item.get("run_id") or ""), task_progress=task_progress
            )
        return {"ok": True, **res}

    def get_audit_run(self, run_id: str) -> Dict[str, Any]:
        task_progress = getattr(self.ctx, "task_progress", None)
        reconcile_stale_running_runs(self.ctx.store, task_progress=task_progress)
        detail = self.audit.get_run_detail(run_id, include_items=True)
        run_obj = detail.get("run")
        if isinstance(run_obj, dict):
            run_obj["is_live"] = ACTIVE_RUN_REGISTRY.is_run_alive(
                str(run_obj.get("run_id") or run_id), task_progress=task_progress
            )
        return {"ok": True, **detail}

    def terminate_audit_run(self, run_id: str) -> Dict[str, Any]:
        clean_id = str(run_id or "").strip()
        if not clean_id:
            raise ValueError("缺少有效的审计批次号 run_id")
        return terminate_or_reclaim_run(
            self.ctx.store,
            clean_id,
            task_progress=getattr(self.ctx, "task_progress", None),
            reason="用户手动中止任务",
        )

    def abort_task(self, task_id: str) -> Dict[str, Any]:
        clean_id = str(task_id or "").strip()
        if not clean_id:
            raise ValueError("缺少有效的任务标识 task_id")
        task_progress = getattr(self.ctx, "task_progress", None)
        if task_progress is not None:
            try:
                task_progress.cancel(clean_id)
            except Exception:
                pass
        return terminate_or_reclaim_run(
            self.ctx.store,
            clean_id,
            task_progress=task_progress,
            reason="前端中止或页面退出触发任务终止",
        )

    def export_audit_run(self, run_id: str, fmt: str = "xlsx") -> Tuple[bytes, str, str]:
        return self.audit.export_run(run_id, fmt=fmt)

    def list_presets(self, tool_id: str = "") -> List[Dict[str, Any]]:
        return self.presets.list_presets(tool_id=tool_id)

    def save_preset(
        self,
        *,
        tool_id: str,
        name: str,
        config: Dict[str, Any],
        description: str = "",
        connection_id: str = "",
        preset_id: str = "",
    ) -> Dict[str, Any]:
        return self.presets.save_preset(
            tool_id=tool_id,
            name=name,
            config=config,
            description=description,
            connection_id=connection_id,
            preset_id=preset_id,
        )

    def delete_preset(self, preset_id: str) -> bool:
        return self.presets.delete_preset(preset_id)

    def ai_assist_params(self, instruction: str, connection_id: str = "") -> Dict[str, Any]:
        catalog_tables: List[str] = []
        if connection_id:
            try:
                tree = self.ctx.metadata_hub.get_catalog_tree(connection_id)
                for t in (tree.get("tables") or [])[:50]:
                    s = t.get("schema_name") or ""
                    n = t.get("table_name") or ""
                    if n:
                        catalog_tables.append(f"{s}.{n}" if s else n)
            except Exception:
                pass
        return self.ai.assist_copy_date_params(
            instruction=instruction,
            connection_id=connection_id,
            catalog_tables=catalog_tables,
        )

    def ai_analyze_plan(self, plan_result: Dict[str, Any]) -> Dict[str, Any]:
        return self.ai.analyze_plan(plan_result)

    def ai_diagnose_run(self, run_id: str) -> Dict[str, Any]:
        detail = self.audit.get_run_detail(run_id, include_items=True)
        return self.ai.diagnose_failed_run(detail)
