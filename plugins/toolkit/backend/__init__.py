"""Data.O.G 4.0 插件后端入口 (__init__.py)."""

from __future__ import annotations

from core.platform.module_registry import ModuleSpec

from .audit import AUDIT_ITEMS_TABLE, AUDIT_RUNS_TABLE
from .ddl_snapshots import DDL_SNAPSHOTS_TABLE
from .presets import PRESETS_TABLE
from .router import router
from .service import META_KEY_LAST_CONN, META_KEY_LAST_TOOL, ToolkitService


def _init_plugin(ctx) -> None:
    ToolkitService.on_startup(ctx)


MODULE_SPEC = ModuleSpec(
    module_id="toolkit",
    title="便利工具箱",
    subtitle="面向 PostgreSQL / 华为 DWS / 星环 Inceptor(ORC ACID & ArgoDB) 的可审计数仓运维工具箱",
    api_prefix="/api/modules/toolkit",
    router=router,
    desktop_app_id="toolkit",
    workspace_tables=(PRESETS_TABLE, DDL_SNAPSHOTS_TABLE),
    private_tables=(AUDIT_RUNS_TABLE, AUDIT_ITEMS_TABLE),
    workspace_meta_keys=(META_KEY_LAST_TOOL, META_KEY_LAST_CONN),
    init_hook=_init_plugin,
    order=70,
)
