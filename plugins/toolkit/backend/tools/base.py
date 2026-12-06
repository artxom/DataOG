"""可插拔工具箱契约 (BaseTool / ToolDescriptor / ToolRegistry) 与后续工具路线图定义 (tools/base.py)."""

from __future__ import annotations

import abc
import dataclasses
import enum
from typing import Any, Callable, Dict, List, Optional


class ToolCategory(str, enum.Enum):
    DATA_OPS = "data_ops"
    DDL_MIGRATION = "ddl_migration"
    CLUSTER_OPS = "cluster_ops"
    PHYSICAL_TUNING = "physical_tuning"


@dataclasses.dataclass(frozen=True)
class ToolDescriptor:
    """工具自描述契约（供前端工作台与未来扩展工具动态渲染）."""

    tool_id: str
    name: str
    category: ToolCategory
    version: str = "1.0.0"
    summary: str = ""
    status: str = "active"  # active | planned
    supported_dialects: tuple[str, ...] = ()
    requires_write_access: bool = True
    supports_plan: bool = True
    supports_cancel: bool = True
    supports_retry: bool = True
    supports_ai_assist: bool = True
    capabilities: tuple[str, ...] = ()
    roadmap_notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tool_id": self.tool_id,
            "name": self.name,
            "category": self.category.value,
            "version": self.version,
            "summary": self.summary,
            "status": self.status,
            "supported_dialects": list(self.supported_dialects),
            "requires_write_access": self.requires_write_access,
            "supports_plan": self.supports_plan,
            "supports_cancel": self.supports_cancel,
            "supports_retry": self.supports_retry,
            "supports_ai_assist": self.supports_ai_assist,
            "capabilities": list(self.capabilities),
            "roadmap_notes": self.roadmap_notes,
        }


class BaseTool(abc.ABC):
    """便利工具箱子工具统一抽象基类."""

    @property
    @abc.abstractmethod
    def descriptor(self) -> ToolDescriptor:
        raise NotImplementedError

    def plan(
        self,
        ctx: Any,
        params: Dict[str, Any],
        *,
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        raise NotImplementedError(f"工具 [{self.descriptor.tool_id}] 尚未实现预检评估")

    def execute(
        self,
        ctx: Any,
        params: Dict[str, Any],
        *,
        task_id: str = "",
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        raise NotImplementedError(f"工具 [{self.descriptor.tool_id}] 尚未实现执行引擎")


class PlannedToolStub(BaseTool):
    """路线图预留工具占位描述器（确保后续工具无缝接入同一注册表与审计体系）."""

    def __init__(self, desc: ToolDescriptor) -> None:
        self._desc = desc

    @property
    def descriptor(self) -> ToolDescriptor:
        return self._desc


class ToolRegistry:
    """子工具集中注册表."""

    def __init__(self) -> None:
        self._tools: Dict[str, BaseTool] = {}
        self._order: List[str] = []

    def register(self, tool: BaseTool) -> None:
        tid = tool.descriptor.tool_id
        if tid not in self._tools:
            self._order.append(tid)
        self._tools[tid] = tool

    def get(self, tool_id: str) -> BaseTool:
        tool = self._tools.get(tool_id)
        if tool is None:
            raise KeyError(f"未注册的工具 ID: {tool_id}")
        return tool

    def list_descriptors(self, *, include_planned: bool = True) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for tid in self._order:
            desc = self._tools[tid].descriptor
            if not include_planned and desc.status != "active":
                continue
            out.append(desc.to_dict())
        return out


# 预留的后续核心生产工具路线图契约（复用本工具箱的 DialectAdapter + DbSession + AuditService）
ROADMAP_TOOLS: tuple[ToolDescriptor, ...] = (
    ToolDescriptor(
        tool_id="ddl_extract_restore",
        name="建表语句结构化批量提取与跨库还原",
        category=ToolCategory.DDL_MIGRATION,
        version="0.1.0",
        summary="批量解析源库物理表建表 DDL（列、注释、主键、分布键、分区定义、存储参数），支持方言转换并在目标库可审计还原。",
        status="planned",
        supported_dialects=("DWS", "POSTGRESQL", "INCEPTOR", "ARGODB", "DM8", "KINGBASE_ORA", "OCEANBASE"),
        requires_write_access=True,
        supports_plan=True,
        supports_cancel=True,
        supports_retry=True,
        supports_ai_assist=True,
        capabilities=("dual_connection", "ddl_extract", "audit_ledger", "workspace_presets"),
        roadmap_notes="已预留 AuditService 双连接字段 (target_connection_id) 与 DialectAdapter.extract_table_ddl() 扩展接口",
    ),
    ToolDescriptor(
        tool_id="table_physical_tuning",
        name="表物理结构调优（分区 / 索引 / 聚簇 / 分布键）",
        category=ToolCategory.PHYSICAL_TUNING,
        version="0.1.0",
        summary="自动诊断数据倾斜、无效全局索引、分区粒度失衡与聚簇/分布键选型，结合轻量 AI 与规则给出可落地的调优方案与平滑重建执行。",
        status="planned",
        supported_dialects=("DWS", "POSTGRESQL", "INCEPTOR", "ARGODB"),
        requires_write_access=True,
        supports_plan=True,
        supports_cancel=True,
        supports_retry=True,
        supports_ai_assist=True,
        capabilities=("physical_tuning", "ddl_extract", "audit_ledger", "ai_advisor"),
        roadmap_notes="已预留 DialectAdapter.inspect_physical_design() 接口与预检-执行-审计闭环框架",
    ),
)
