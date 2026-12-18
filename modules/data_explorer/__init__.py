"""Data.O.G 独立插件模块：AI 只读智能数据探查会话 (modules/data_explorer).

严格遵循插件隔离规范：仅依赖 `core.platform` 公共底座，与其他 `modules/*` 严格零互引。
"""

from core.platform.module_registry import ModuleSpec
from modules.data_explorer.data_editor_service import DataEditorService
from modules.data_explorer.partition_service import PartitionInspectorService
from modules.data_explorer.router import router
from modules.data_explorer.service import DataExplorerService


def _init_module(ctx) -> None:
    DataEditorService.ensure_schema(ctx.store)


MODULE_SPEC = ModuleSpec(
    module_id="data_explorer",
    title="数据探查与在线编辑",
    subtitle="在线数据编辑、跨库分区与数据倾斜透视、变更回滚日志与 AI 只读探查",
    api_prefix="/api/modules/data_explorer",
    router=router,
    desktop_app_id="explorer",
    private_tables=(
        "explorer_sessions",
        "explorer_messages",
        "explorer_edit_batches",
        "explorer_edit_items",
    ),
    init_hook=_init_module,
    order=40,
)

__all__ = [
    "DataEditorService",
    "DataExplorerService",
    "MODULE_SPEC",
    "PartitionInspectorService",
    "router",
]
