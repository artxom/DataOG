"""DataOG 微内核依赖注入上下文 (PlatformContext)."""

from __future__ import annotations

import inspect
import os
import secrets
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, Request

from core.platform.activity_hub import ActivityHub
from core.platform.asset_store import AssetStore
from core.platform.connection_hub import ConnectionHub
from core.platform.diagnostics_hub import DiagnosticsHub, trace_span
from core.platform.driver_manager import DriverManager
from core.platform.import_progress import ImportProgressHub
from core.platform.knowledge_hub import KnowledgeHub
from core.platform.license_hub import LicenseHub
from core.platform.llm_hub import LLMHub
from core.platform.metadata_hub import MetadataHub
from core.platform.module_registry import ModuleRegistry
from core.platform.plugin_hub import PluginHub
from core.platform.query_engine import QueryEngine
from core.platform.standard_catalog import StandardCatalog
from core.platform.storage import PlatformStateStore
from core.platform.storage_paths import resolve_private_storage_layout
from core.platform.update_hub import UpdateHub
from core.platform.vcs_sync import VcsSyncHub
from core.platform.wiki_hub import WikiHub
from core.platform.workspace_hub import WorkspaceManager


class PlatformContext:
    """向全平台路由与独立业务模块统一注入公共底座能力."""

    def __init__(
        self,
        db_path: Optional[str] = None,
        drivers_dir: Optional[str] = None,
        assets_dir: Optional[str] = None,
        verifier_pubkey: Optional[bytes] = None,
        *,
        private_root: Optional[str] = None,
        workspace_db_path: Optional[str] = None,
        legacy_data_dir: Optional[str] = None,
        install_dir: Optional[str] = None,
        base_version: Optional[str] = None,
    ) -> None:
        if db_path is None:
            layout = resolve_private_storage_layout(
                private_root_override=private_root,
                create_dirs=True,
            )
            self.data_dir = layout.private_root
            eff_drivers_dir = drivers_dir or layout.drivers_dir
            eff_assets_dir = assets_dir or layout.assets_dir
            eff_workspaces_dir = layout.workspaces_dir
            eff_tmp_dir = layout.tmp_dir
            eff_updates_dir = layout.updates_dir
            eff_plugins_dir = layout.plugins_dir
            eff_vcs_dir = layout.vcs_dir
            eff_clock_anchor = layout.clock_anchor_path
            eff_ws_db = (
                os.path.abspath(workspace_db_path)
                if workspace_db_path
                else layout.default_workspace_path
            )
            os.makedirs(eff_drivers_dir, exist_ok=True)
            os.makedirs(eff_assets_dir, exist_ok=True)
            os.makedirs(eff_workspaces_dir, exist_ok=True)
            os.makedirs(eff_tmp_dir, exist_ok=True)

            self.store = PlatformStateStore(
                layout.private_db_path,
                workspace_db_path=eff_ws_db,
                clock_anchor_path=eff_clock_anchor,
            )
            # 生产启动或显式指定 legacy_data_dir 时，自动无损迁移旧版 <exe_dir>/data/
            eff_legacy_dir = (
                legacy_data_dir
                if legacy_data_dir is not None
                else (None if layout.is_env_overridden else layout.legacy_app_data_dir)
            )
            if eff_legacy_dir:
                self.store.migrate_legacy_install_dir(
                    eff_legacy_dir,
                    assets_dir=eff_assets_dir,
                    drivers_dir=eff_drivers_dir,
                    clock_anchor_path=eff_clock_anchor,
                )
        else:
            abs_db = os.path.abspath(db_path)
            self.data_dir = os.path.dirname(abs_db)
            os.makedirs(self.data_dir, exist_ok=True)
            eff_drivers_dir = drivers_dir or os.path.join(self.data_dir, "drivers")
            eff_assets_dir = assets_dir or os.path.join(self.data_dir, "assets")
            eff_workspaces_dir = os.path.join(self.data_dir, "workspaces")
            eff_tmp_dir = os.path.join(self.data_dir, "tmp")
            eff_updates_dir = os.path.join(self.data_dir, "rt_upd")
            eff_plugins_dir = os.path.join(self.data_dir, "rt_plg")
            eff_vcs_dir = os.path.join(self.data_dir, "rt_vcs")
            eff_clock_anchor = os.path.join(self.data_dir, ".chk", "m_anchor.bin")
            os.makedirs(eff_drivers_dir, exist_ok=True)
            os.makedirs(eff_assets_dir, exist_ok=True)
            os.makedirs(eff_workspaces_dir, exist_ok=True)
            os.makedirs(eff_tmp_dir, exist_ok=True)

            self.store = PlatformStateStore(
                abs_db,
                workspace_db_path=workspace_db_path,
                clock_anchor_path=eff_clock_anchor,
            )

        self.license_hub = LicenseHub(
            self.store,
            verifier_pubkey=verifier_pubkey,
            anchor_file=eff_clock_anchor,
        )
        self.driver_manager = DriverManager(self.store, drivers_dir=eff_drivers_dir)
        self.connection_hub = ConnectionHub(self.store, self.driver_manager)
        self.metadata_hub = MetadataHub(self.store, self.connection_hub)
        self.query_engine = QueryEngine(self.store, self.connection_hub)
        self.asset_store = AssetStore(self.store, assets_dir=eff_assets_dir)
        self.llm_hub = LLMHub(self.store)
        self.knowledge_hub = KnowledgeHub(self.store, self.llm_hub)
        self.standard_catalog = StandardCatalog(self.store)
        self.workspace_hub = WorkspaceManager(
            self.store,
            self.connection_hub,
            self.metadata_hub,
            workspaces_dir=eff_workspaces_dir,
            tmp_dir=eff_tmp_dir,
        )
        self.import_progress = ImportProgressHub()
        self.task_progress = self.import_progress
        self.activity_hub = ActivityHub(task_progress=self.task_progress)
        self.connection_hub.set_activity_hub(self.activity_hub)
        self.llm_hub.set_activity_hub(self.activity_hub)
        self.metadata_hub.set_activity_hub(self.activity_hub)
        self.activity_hub.set_db_stats_provider(self.connection_hub.get_pool_stats)
        self.module_registry = ModuleRegistry()
        self._registered_modules: List[Dict[str, str]] = []
        self.app_version = "5.5.1"
        self.boot_id = secrets.token_hex(8)
        self.update_hub = UpdateHub(
            updates_dir=eff_updates_dir,
            running_version=self.app_version,
            base_version=base_version,
            install_dir=install_dir,
            verifier_pubkey=verifier_pubkey,
        )
        self.plugin_hub = PluginHub(
            store=self.store,
            plugins_dir=eff_plugins_dir,
            platform_version=self.app_version,
            install_dir=install_dir,
            verifier_pubkey=verifier_pubkey,
        )
        self.activity_hub.set_plugin_hub(self.plugin_hub)
        vcs_kwargs: Dict[str, Any] = {
            "vcs_dir": eff_vcs_dir,
            "tmp_dir": eff_tmp_dir,
            "update_hub": self.update_hub,
            "plugin_hub": self.plugin_hub,
        }
        try:
            if "activity_hub" in inspect.signature(VcsSyncHub.__init__).parameters:
                vcs_kwargs["activity_hub"] = self.activity_hub
        except Exception:
            pass
        self.vcs_sync_hub = VcsSyncHub(
            self.store,
            self.workspace_hub,
            **vcs_kwargs,
        )
        vcs_guard_fn = getattr(self.vcs_sync_hub, "get_guard_summary", None)
        if callable(vcs_guard_fn):
            self.activity_hub.set_vcs_guard_provider(vcs_guard_fn)
        else:
            self.activity_hub.set_vcs_guard_provider(self.vcs_sync_hub.get_bootstrap_summary)
        self.wiki_hub = WikiHub(
            install_dir=install_dir,
            tmp_dir=eff_tmp_dir,
            app_version=self.app_version,
            store=self.store,
        )
        self.diagnostics_hub = DiagnosticsHub(self)

    def register_module_manifest(
        self,
        *,
        module_id: str,
        title: str,
        subtitle: str = "",
        api_prefix: str = "",
        desktop_app_id: str = "",
    ) -> None:
        if any(m["module_id"] == module_id for m in self._registered_modules):
            return
        entry: Dict[str, str] = {
            "module_id": module_id,
            "title": title,
            "subtitle": subtitle,
            "api_prefix": api_prefix,
        }
        if desktop_app_id:
            entry["desktop_app_id"] = desktop_app_id
        self._registered_modules.append(entry)

    def build_platform_bootstrap(self) -> Dict[str, Any]:
        with trace_span("bootstrap", "connections"):
            connections = self.connection_hub.list_profiles()
        trees_summary: Dict[str, Any] = {}
        with trace_span("bootstrap", "catalog_trees", {"connection_count": len(connections)}):
            for c in connections:
                cid = c["connection_id"]
                cat = self.metadata_hub.get_catalog_tree(cid, auto_refresh=False)
                trees_summary[cid] = {
                    "schema_count": len(cat["schemas"]),
                    "table_count": len(cat["tables"]),
                    "schemas": cat["schemas"],
                    "tables": cat["tables"],
                }
        with trace_span("bootstrap", "license"):
            license_info = self.license_hub.get_auth_status()
        with trace_span("bootstrap", "workspaces"):
            active_ws = self.workspace_hub.get_active_workspace_summary()
            workspaces = self.workspace_hub.list_workspaces()
        with trace_span("bootstrap", "appearance"):
            appearance = self.asset_store.get_public_appearance()
        with trace_span("bootstrap", "drivers"):
            drivers = [d.to_dict() for d in self.store.list_jdbc_drivers()]
            driver_templates = self.driver_manager.list_templates()
        with trace_span("bootstrap", "java_runtime"):
            java_runtime = self.driver_manager.get_java_runtime_status()
        with trace_span("bootstrap", "llm"):
            llm_providers = self.llm_hub.list_providers()
            llm_models = self.llm_hub.list_available_models()
        with trace_span("bootstrap", "knowledge"):
            knowledge_summary = self.knowledge_hub.get_summary()
        with trace_span("bootstrap", "standards"):
            standard_dict_summary = self.standard_catalog.get_summary()
        with trace_span("bootstrap", "logs"):
            logs = self.store.list_logs(limit=150)

        return {
            "app_name": "Data.O.G",
            "brand_name": "Data.O.G",
            "version": "5.5.1",
            "boot_id": self.boot_id,
            "platform_abi": "4.0",
            "about": {
                "author": "artxom",
                "phone": "131-6111-4561",
                "email": "artxom@outlook.com",
                "repo_url": "https://github.com/artxom/DataOG",
            },
            "update_summary": self.update_hub.get_bootstrap_summary(),
            "wiki_status": self.wiki_hub.get_bootstrap_summary(),
            "plugin_summary": self.plugin_hub.get_bootstrap_summary(),
            "plugins": self.plugin_hub.get_active_frontend_plugins(),
            "storage_mode": "SEPARATED" if self.store.is_split_storage else "COMPAT",
            "license": license_info,
            "active_workspace": active_ws,
            "workspaces": workspaces,
            "vcs_sync": self.vcs_sync_hub.get_bootstrap_summary(),
            "appearance": appearance,
            "connections": connections,
            "catalog_trees": trees_summary,
            "drivers": drivers,
            "driver_templates": driver_templates,
            "java_runtime": java_runtime,
            "llm_providers": llm_providers,
            "llm_models": llm_models,
            "knowledge_summary": knowledge_summary,
            "standard_dict_summary": standard_dict_summary,
            "modules": list(self._registered_modules),
            "logs": logs,
        }

    def close(self) -> None:
        """优雅释放后台任务、连接池与底层 SQLite 持久连接句柄."""
        try:
            self.vcs_sync_hub.close()
        except Exception:
            pass
        try:
            self.activity_hub.close()
        except Exception:
            pass
        try:
            run_hub = getattr(self, "_ai_assistant_run_hub", None)
            if run_hub is not None and hasattr(run_hub, "cancel_all"):
                run_hub.cancel_all()
        except Exception:
            pass
        try:
            rec_hub = getattr(self, "_cmp_reconcile_hub", None)
            if rec_hub is not None and hasattr(rec_hub, "cancel_all"):
                rec_hub.cancel_all()
        except Exception:
            pass
        try:
            self.connection_hub.close_warm_connections()
        except Exception:
            pass
        try:
            self.store.close()
        except Exception:
            pass


def get_platform_context(request: Request) -> PlatformContext:
    """FastAPI Depends 依赖注入入口（附带 Gate 2 独立授权能力令牌二次核验）."""
    ctx: Optional[PlatformContext] = getattr(request.app.state, "platform_ctx", None)
    if ctx is None:
        raise RuntimeError("PlatformContext 尚未绑定至 FastAPI 应用实例")
    with trace_span("license", "gate2_capability"):
        ok, auth_info = ctx.license_hub.verify_request_capability(request)
    if not ok:
        raise HTTPException(
            status_code=401,
            detail={
                "ok": False,
                "code": "LICENSE_REQUIRED",
                "license_status": auth_info.get("status", "UNACTIVATED"),
                "error": auth_info.get("status_message") or "系统尚未激活或授权已失效，请先输入有效激活码",
            },
        )
    return ctx
