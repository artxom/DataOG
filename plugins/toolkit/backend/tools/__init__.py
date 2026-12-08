"""便利工具箱子工具注册中心出口 (tools/__init__.py)."""

from __future__ import annotations

from .base import ROADMAP_TOOLS, BaseTool, PlannedToolStub, ToolCategory, ToolDescriptor, ToolRegistry
from .copy_date import CopyDateTool
from .ddl_sync import DdlSyncTool
from .kill_lock import KillLockTool

_REGISTRY = ToolRegistry()
_REGISTRY.register(CopyDateTool())
_REGISTRY.register(KillLockTool())
_REGISTRY.register(DdlSyncTool())
for _roadmap_desc in ROADMAP_TOOLS:
    _REGISTRY.register(PlannedToolStub(_roadmap_desc))


def get_tool_registry() -> ToolRegistry:
    return _REGISTRY


__all__ = [
    "BaseTool",
    "CopyDateTool",
    "DdlSyncTool",
    "KillLockTool",
    "PlannedToolStub",
    "ROADMAP_TOOLS",
    "ToolCategory",
    "ToolDescriptor",
    "ToolRegistry",
    "get_tool_registry",
]
