"""AI 只读智能数据探查模块 Pydantic 契约定义 (modules/data_explorer/schemas.py)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class CreateExplorerSessionPayload(BaseModel):
    connection_id: str = Field(..., min_length=1, max_length=128)
    schema_name: str = Field(default="", max_length=128)
    focus_tables: List[str] = Field(default_factory=list, max_length=24)
    title: str = Field(default="", max_length=120)
    provider_id: str = Field(default="", max_length=64)
    model: str = Field(default="", max_length=128)


class UpdateExplorerSessionPayload(BaseModel):
    title: Optional[str] = Field(default=None, max_length=120)
    schema_name: Optional[str] = Field(default=None, max_length=128)
    focus_tables: Optional[List[str]] = Field(default=None, max_length=24)


class AskExplorerPayload(BaseModel):
    session_id: str = Field(default="", max_length=64)
    connection_id: str = Field(..., min_length=1, max_length=128)
    schema_name: str = Field(default="", max_length=128)
    focus_tables: List[str] = Field(default_factory=list, max_length=24)
    prompt: str = Field(..., min_length=1, max_length=4000)
    goal_type: str = Field(default="general", max_length=32)
    provider_id: str = Field(default="", max_length=64)
    model: str = Field(default="", max_length=128)
    max_steps: int = Field(default=5, ge=1, le=8)
    sample_limit: int = Field(default=100, ge=10, le=200)


class BrowseTablePayload(BaseModel):
    connection_id: str = Field(..., min_length=1, max_length=128)
    schema_name: str = Field(default="", max_length=128)
    table_name: str = Field(..., min_length=1, max_length=256)
    where_clause: str = Field(default="", max_length=2000)
    order_by: str = Field(default="", max_length=1000)
    page: int = Field(default=1, ge=1, le=100000)
    page_size: int = Field(default=200, ge=1, le=2000)
    custom_key_columns: List[str] = Field(default_factory=list, max_length=32)


class EditableSqlQueryPayload(BaseModel):
    connection_id: str = Field(..., min_length=1, max_length=128)
    sql: str = Field(..., min_length=1, max_length=50000)
    limit: int = Field(default=200, ge=1, le=5000)
    timeout_sec: int = Field(default=30, ge=2, le=300)
    custom_key_columns: List[str] = Field(default_factory=list, max_length=32)


class DataEditOperationPayload(BaseModel):
    op_type: str = Field(..., min_length=1, max_length=16)  # UPDATE | INSERT | DELETE
    row_ref: str = Field(default="", max_length=128)
    before_row: Dict[str, Any] = Field(default_factory=dict)
    after_row: Dict[str, Any] = Field(default_factory=dict)
    changes: Dict[str, Any] = Field(default_factory=dict)
    row_token: Dict[str, Any] = Field(default_factory=dict)
    omit_default_columns: List[str] = Field(default_factory=list, max_length=256)
    explicit_null_columns: List[str] = Field(default_factory=list, max_length=256)


class PreviewDataEditsPayload(BaseModel):
    connection_id: str = Field(..., min_length=1, max_length=128)
    schema_name: str = Field(default="", max_length=128)
    table_name: str = Field(..., min_length=1, max_length=256)
    locator_tier: str = Field(default="ALL_COLUMNS", max_length=32)
    locator_columns: List[str] = Field(default_factory=list, max_length=128)
    operations: List[DataEditOperationPayload] = Field(..., min_length=1, max_length=2000)


class IssueVerifyCodePayload(BaseModel):
    action_kind: str = Field(default="commit", max_length=32)  # commit | rollback
    connection_id: str = Field(default="", max_length=128)
    schema_name: str = Field(default="", max_length=128)
    table_name: str = Field(default="", max_length=256)
    batch_id: str = Field(default="", max_length=64)


class CommitDataEditsPayload(BaseModel):
    connection_id: str = Field(..., min_length=1, max_length=128)
    schema_name: str = Field(default="", max_length=128)
    table_name: str = Field(..., min_length=1, max_length=256)
    locator_tier: str = Field(default="ALL_COLUMNS", max_length=32)
    locator_columns: List[str] = Field(default_factory=list, max_length=128)
    operations: List[DataEditOperationPayload] = Field(..., min_length=1, max_length=2000)
    challenge_id: str = Field(default="", max_length=64)
    verification_code: str = Field(default="", max_length=16)
    note: str = Field(default="", max_length=300)


class RollbackEditBatchPayload(BaseModel):
    challenge_id: str = Field(..., min_length=1, max_length=64)
    verification_code: str = Field(..., min_length=1, max_length=16)
    note: str = Field(default="", max_length=300)


class InspectPartitionPayload(BaseModel):
    connection_id: str = Field(..., min_length=1, max_length=128)
    schema_name: str = Field(default="", max_length=128)
    table_name: str = Field(..., min_length=1, max_length=256)
    mode: str = Field(default="fast", max_length=16)  # fast | exact
    timeout_sec: int = Field(default=15, ge=5, le=120)
    exact_max_partitions: int = Field(default=120, ge=10, le=400)


class ProfileColumnDistributionPayload(BaseModel):
    connection_id: str = Field(..., min_length=1, max_length=128)
    schema_name: str = Field(default="", max_length=128)
    table_name: str = Field(..., min_length=1, max_length=256)
    column_name: str = Field(..., min_length=1, max_length=256)
    where_clause: str = Field(default="", max_length=2000)
    top_n: int = Field(default=30, ge=5, le=200)
    timeout_sec: int = Field(default=15, ge=5, le=120)


class ScanSchemaPartitionsPayload(BaseModel):
    connection_id: str = Field(..., min_length=1, max_length=128)
    schema_name: str = Field(default="", max_length=128)
    limit: int = Field(default=200, ge=10, le=500)
