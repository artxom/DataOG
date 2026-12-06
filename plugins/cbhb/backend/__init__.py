"""Data.O.G 4.0 插件后端入口 (__init__.py)."""

from __future__ import annotations

from core.platform.module_registry import ModuleSpec

from .router import router
from .service import CbhbExportService
from .storage import (
    META_KEY_LAST_CONN,
    META_KEY_LAST_SCHEMA,
    META_KEY_LAST_TEMPLATE,
    PRIVATE_TABLES,
    WORKSPACE_TABLES,
)


def _init_plugin(ctx) -> None:
    CbhbExportService.ensure_schema(ctx.store)


MODULE_SPEC = ModuleSpec(
    module_id="cbhb",
    title="渤海银行行内平台对接",
    subtitle="按 Schema 融合落标绑定与跨环境对比成果，支持批量治理配置、AI 推断预览采纳及 PG/DWS 双模板导出",
    api_prefix="/api/modules/cbhb",
    router=router,
    desktop_app_id="cbhb",
    workspace_tables=WORKSPACE_TABLES,
    private_tables=PRIVATE_TABLES,
    workspace_meta_keys=(
        META_KEY_LAST_CONN,
        META_KEY_LAST_SCHEMA,
        META_KEY_LAST_TEMPLATE,
    ),
    init_hook=_init_plugin,
    order=70,
)
