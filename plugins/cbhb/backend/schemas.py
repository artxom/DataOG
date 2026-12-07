"""插件 FastAPI 请求体 Pydantic 模型 (schemas.py)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class SchemaSyncPayload(BaseModel):
    connection_id: str = Field(..., min_length=1)
    schema_name: str = Field(..., min_length=1)
    table_names: List[str] = Field(default_factory=list)
    force_refresh: bool = False
    include_views: bool = False


class ColumnOverrideItem(BaseModel):
    column_name: str = Field(..., min_length=1)
    col_cn_name: Optional[str] = None
    col_en_name: Optional[str] = None
    col_definition: Optional[str] = None
    security_level: Optional[str] = None
    code_ref_type: Optional[str] = None
    is_not_null_override: Optional[str] = None
    is_unique_override: Optional[str] = None


class TableConfigSavePayload(BaseModel):
    connection_id: str = Field(..., min_length=1)
    schema_name: str = Field(..., min_length=1)
    table_name: str = Field(..., min_length=1)
    table_cn_name: Optional[str] = None
    table_definition: Optional[str] = None
    asset_catalog: Optional[str] = None
    model_designer: Optional[str] = None
    storage_mode: Optional[str] = None
    retention_period: Optional[str] = None
    cleanup_method: Optional[str] = None
    table_type: Optional[str] = None
    master_replica_flag: Optional[str] = None
    replica_source_system: Optional[str] = None
    replica_source_table: Optional[str] = None
    is_trade_log: Optional[str] = None
    retention_policy: Optional[str] = None
    trade_log_note: Optional[str] = None
    logical_pk: Optional[List[str]] = None
    business_pk: Optional[List[str]] = None
    column_overrides: Optional[List[ColumnOverrideItem]] = None


class BatchTableUpdatePayload(BaseModel):
    connection_id: str = Field(..., min_length=1)
    schema_name: str = Field(..., min_length=1)
    table_names: List[str] = Field(..., min_length=1)
    updates: Dict[str, Any] = Field(default_factory=dict)
    mode: str = Field(default="overwrite")  # overwrite | fill_empty


class BulkTableSaveItem(BaseModel):
    table_name: str = Field(..., min_length=1)
    updates: Dict[str, Any] = Field(default_factory=dict)


class BulkTableSavePayload(BaseModel):
    connection_id: str = Field(..., min_length=1)
    schema_name: str = Field(..., min_length=1)
    items: List[BulkTableSaveItem] = Field(..., min_length=1)


class AiInferPreviewPayload(BaseModel):
    connection_id: str = Field(..., min_length=1)
    schema_name: str = Field(..., min_length=1)
    table_names: List[str] = Field(..., min_length=1)
    targets: List[str] = Field(default_factory=lambda: ["governance", "logical_pk", "business_pk"])
    provider_id: str = Field(default="")
    model: str = Field(default="")
    batch_size: int = Field(default=12, ge=1, le=30)


class AiAdoptItem(BaseModel):
    table_name: str = Field(..., min_length=1)
    suggested: Dict[str, Any] = Field(default_factory=dict)


class AiAdoptPayload(BaseModel):
    connection_id: str = Field(..., min_length=1)
    schema_name: str = Field(..., min_length=1)
    items: List[AiAdoptItem] = Field(..., min_length=1)
    mode: str = Field(default="fill_empty")  # fill_empty | overwrite


class RelationUpsertPayload(BaseModel):
    connection_id: str = Field(..., min_length=1)
    schema_name: str = Field(..., min_length=1)
    relation_name: str = Field(default="")
    relation_definition: str = Field(default="")
    relation_desc: str = Field(default="")
    assoc_type: str = Field(default="NonIdentifying")
    parent_schema: str = Field(default="")
    parent_table: str = Field(..., min_length=1)
    parent_key: str = Field(default="")
    parent_key_type: str = Field(default="PrimaryKey")
    parent_key_members: str = Field(..., min_length=1)
    child_schema: str = Field(default="")
    child_table: str = Field(..., min_length=1)
    child_key_name: str = Field(default="")
    child_key_members: str = Field(..., min_length=1)
    cardinality: str = Field(default="1:N")
    uml_relation_type: str = Field(default="")
    relation_type: str = Field(default="NonIdentifying")
    sub_type: str = Field(default="")


class SchemaSettingsPayload(BaseModel):
    connection_id: str = Field(..., min_length=1)
    schema_name: str = Field(..., min_length=1)
    template_profile: Optional[str] = None
    default_designer: Optional[str] = None
    default_storage_mode: Optional[str] = None
    default_security_level: Optional[str] = None
    export_scope: Optional[str] = None
    include_views: Optional[bool] = None
    include_non_pk_indexes: Optional[bool] = None
    fill_extended_std_cols: Optional[bool] = None
    selected_tables: Optional[List[str]] = None


class VocabUpdatePayload(BaseModel):
    vocab: Dict[str, List[str]] = Field(default_factory=dict)


class ExportPreflightPayload(BaseModel):
    connection_id: str = Field(..., min_length=1)
    schema_name: str = Field(..., min_length=1)
    template_profile: Optional[str] = None
    export_scope: Optional[str] = None
    include_views: Optional[bool] = None
    selected_tables: Optional[List[str]] = None
    auto_fetch_uncached: bool = True


class ExportExcelPayload(BaseModel):
    connection_id: str = Field(..., min_length=1)
    schema_name: str = Field(..., min_length=1)
    template_profile: Optional[str] = None
    export_scope: Optional[str] = None
    include_views: Optional[bool] = None
    include_non_pk_indexes: Optional[bool] = None
    fill_extended_std_cols: Optional[bool] = None
    selected_tables: Optional[List[str]] = None
    auto_fetch_uncached: bool = True
