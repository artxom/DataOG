"""数据比对中心模块 (cross_comparator / comparator v5.0) 数据契约."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class BindRoleConnectionPayload(BaseModel):
    role: str  # source | target
    connection_id: str = ""
    active_table_key: str = ""
    auto_refresh: bool = False


class SaveCrossBindingsPayload(BaseModel):
    std_table_key: str = ""
    source_schema: str = ""
    source_table: str = ""
    target_schema: str = ""
    target_table: str = ""
    column_bindings: List[Dict[str, Any]] = Field(default_factory=list)
    force_refresh: bool = False


class SaveCrossPairingsPayload(BaseModel):
    std_table_key: str = ""
    source_schema: str = ""
    source_table: str = ""
    target_schema: str = ""
    target_table: str = ""
    format_profile: str = "AUTO"
    source_format_profile: str = "AUTO"
    target_format_profile: str = "AUTO"
    pairings: List[Dict[str, Any]] = Field(default_factory=list)
    force_refresh: bool = False
    sync_to_field_bindings: bool = True
    link_id: Optional[str] = None
    lineage_mode: Optional[str] = None
    key_columns: Optional[List[str]] = None
    filter_sql: Optional[str] = None
    source_filter_sql: Optional[str] = None
    target_filter_sql: Optional[str] = None


class PushToMigratorPayload(BaseModel):
    std_table_key: str = ""
    format_profile: str = "AUTO"
    source_format_profile: str = "AUTO"
    target_format_profile: str = "AUTO"


class PrefetchPairsPayload(BaseModel):
    max_pairs: int = Field(default=60, ge=1, le=200)


# =============================================================================
# v5.0.0 新增：比对链路 / 智能配对 / 全量数据核对 / 阶段二代码血缘解析
# =============================================================================


class CreateLinkPayload(BaseModel):
    name: str = ""
    link_mode: str = "cross_db"  # cross_db | same_db
    source_connection_id: str = ""
    target_connection_id: str = ""
    default_source_schema: str = ""
    default_target_schema: str = ""
    whitelist: Dict[str, Any] = Field(default_factory=dict)
    default_filter_sql: str = ""
    default_params: Dict[str, Any] = Field(default_factory=dict)
    notes: str = ""


class UpdateLinkPayload(BaseModel):
    name: Optional[str] = None
    link_mode: Optional[str] = None
    source_connection_id: Optional[str] = None
    target_connection_id: Optional[str] = None
    default_source_schema: Optional[str] = None
    default_target_schema: Optional[str] = None
    whitelist: Optional[Dict[str, Any]] = None
    default_filter_sql: Optional[str] = None
    default_params: Optional[Dict[str, Any]] = None
    notes: Optional[str] = None


class SuggestPairsPayload(BaseModel):
    source_schema: str = ""
    target_schema: str = ""
    min_similarity: int = Field(default=50, ge=0, le=100)
    limit: int = Field(default=200, ge=1, le=500)
    top_k: int = Field(default=3, ge=1, le=5)


class BatchCreatePairsPayload(BaseModel):
    pairs: List[Dict[str, Any]] = Field(default_factory=list)


class BatchMovePairsPayload(BaseModel):
    table_keys: List[str] = Field(default_factory=list)
    target_link_id: str = ""
    source_connection_id: str = ""
    target_connection_id: str = ""


class AutoAssignPairsPayload(BaseModel):
    table_keys: Optional[List[str]] = None


class BatchDeletePairsPayload(BaseModel):
    table_keys: List[str] = Field(default_factory=list)


class UpdateTablePairConfigPayload(BaseModel):
    source_schema: Optional[str] = None
    source_table: Optional[str] = None
    target_schema: Optional[str] = None
    target_table: Optional[str] = None
    link_id: Optional[str] = None
    key_columns: Optional[List[str]] = None
    filter_sql: Optional[str] = None
    source_filter_sql: Optional[str] = None
    target_filter_sql: Optional[str] = None
    whitelist_override: Optional[Any] = None
    notes: Optional[str] = None


class AutoMatchColumnsPayload(BaseModel):
    source_columns: List[Dict[str, Any]] = Field(default_factory=list)
    target_columns: List[Dict[str, Any]] = Field(default_factory=list)
    existing_pairs: List[Dict[str, Any]] = Field(default_factory=list)
    source_std_map: Dict[str, str] = Field(default_factory=dict)
    target_std_map: Dict[str, str] = Field(default_factory=dict)
    min_similarity: int = Field(default=50, ge=0, le=100)
    top_k: int = Field(default=3, ge=1, le=5)


class ExtractFilterParamsPayload(BaseModel):
    filters: List[str] = Field(default_factory=list)


class StartReconcileRunPayload(BaseModel):
    link_id: Optional[str] = None
    std_table_key: Optional[str] = None
    table_keys: List[str] = Field(default_factory=list)
    engine_mode: str = "auto"  # auto | aggregate_only | streaming | bucketed
    filter_sql: str = ""
    source_filter_sql: str = ""
    target_filter_sql: str = ""
    params: Dict[str, Any] = Field(default_factory=dict)
    whitelist: Dict[str, Any] = Field(default_factory=dict)
    key_columns: Optional[List[str]] = None
    key_columns_by_table: Dict[str, List[str]] = Field(default_factory=dict)
    streaming_threshold: int = Field(default=500000, ge=100, le=5000000)
    diff_sample_limit: int = Field(default=1000, ge=10, le=10000)
    timeout_sec: int = Field(default=120, ge=10, le=600)
    bucket_count: int = Field(default=32, ge=4, le=128)


class CreateLineageSessionPayload(BaseModel):
    link_id: Optional[str] = None
    title: str = ""
    dialect: str = ""
    target_schema: str = ""
    target_table: str = ""
    stop_boundary: str = ""
    provider_id: str = ""
    model: str = ""
    user_note: str = ""
    scripts: List[Dict[str, Any]] = Field(default_factory=list)


class SupplyUpstreamScriptPayload(BaseModel):
    filename: str = ""
    content: str = ""
    for_table: str = ""
    user_note: str = ""
    scripts: List[Dict[str, Any]] = Field(default_factory=list)


class MarkTerminalTablePayload(BaseModel):
    table_ref: str


class LineageFollowupPayload(BaseModel):
    message: str
    stop_boundary: Optional[str] = None


class CommitLineageSessionPayload(BaseModel):
    link_id: Optional[str] = None
    target_schema: str = ""
    target_table: str = ""
    primary_source_schema: str = ""
    primary_source_table: str = ""
    mappings: Optional[List[Dict[str, Any]]] = None
