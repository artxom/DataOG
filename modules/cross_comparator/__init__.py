"""数据比对中心模块 (Data.O.G v5.0 独立桌面应用 comparator)."""

from core.platform.module_registry import ModuleSpec
from modules.cross_comparator.router import router
from modules.cross_comparator.service import CrossComparatorService
from modules.cross_comparator.storage_mixin import ensure_comparator_v5_schema


def _init_module(ctx) -> None:
    ensure_comparator_v5_schema(ctx.store)


MODULE_SPEC = ModuleSpec(
    module_id="cross_comparator",
    title="数据比对",
    subtitle="跨库/同库链路映射 · 结构兼容性诊断 · 全量数据一致性核对 · 代码血缘解析",
    api_prefix="/api/modules/cross_comparator",
    router=router,
    desktop_app_id="comparator",
    workspace_tables=("cross_table_bindings", "cross_column_bindings", "cmp_links"),
    private_tables=("cmp_reconcile_runs", "cmp_reconcile_items", "cmp_lineage_sessions"),
    workspace_meta_keys=(
        "cross_standard_filename",
        "cross_standard_imported_at",
        "cross_source_connection_id",
        "cross_target_connection_id",
        "cmp_active_link_id",
    ),
    init_hook=_init_module,
    order=20,
)

__all__ = ["CrossComparatorService", "MODULE_SPEC", "router"]
