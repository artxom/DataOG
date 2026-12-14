"""Data.O.G 4.0 数据迁移插件后端入口 (__init__.py)."""

from __future__ import annotations

from core.platform.module_registry import ModuleSpec

from .router import router
from .storage_schema import (
    PRIVATE_TABLES,
    WORKSPACE_META_KEYS,
    WORKSPACE_TABLES,
    ensure_migrator_schema,
)


def _init_plugin(ctx) -> None:
    ensure_migrator_schema(ctx.store, force=True)


MODULE_SPEC = ModuleSpec(
    module_id="data_migrator",
    title="数据迁移",
    subtitle="高性能异构数据库迁移、极速摆渡归档与轧差验收工作台",
    api_prefix="/api/modules/data_migrator",
    router=router,
    desktop_app_id="data_migrator",
    workspace_tables=WORKSPACE_TABLES,
    private_tables=PRIVATE_TABLES,
    workspace_meta_keys=WORKSPACE_META_KEYS,
    init_hook=_init_plugin,
    order=70,
)
