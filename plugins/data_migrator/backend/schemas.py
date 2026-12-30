"""Data.O.G 数据迁移插件 Pydantic 请求契约模型 (schemas.py)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class GuardUpdatePayload(BaseModel):
    env_tier: str = Field(..., min_length=1, max_length=24)
    write_locked: bool = True
    unlock_minutes: int = Field(default=30, ge=0, le=1440)
    note: str = Field(default="", max_length=200)


class SidecarSettingsPayload(BaseModel):
    sidecar_path: Optional[str] = None
    enabled: Optional[bool] = None
    mask_salt: Optional[str] = None
    default_archive_dir: Optional[str] = None


class DiagnosticSettingsPayload(BaseModel):
    enabled: Optional[bool] = None
    slow_threshold_ms: Optional[int] = Field(default=None, ge=50, le=60000)
    sample_interval_ms: Optional[int] = Field(default=None, ge=250, le=10000)
    capture_sql_preview: Optional[bool] = None


class SidecarProbeConnPayload(BaseModel):
    connection_id: str = Field(..., min_length=1, max_length=120)


class ColumnMappingItem(BaseModel):
    source_column: str
    source_type: str = ""
    target_column: str = ""
    target_type: str = ""
    is_not_null: bool = False
    is_primary_key: bool = False
    keep: bool = True
    mask_rule: str = "none"
    source_expr: str = ""
    transform_hint: str = ""
    compare_ignored: bool = False
    match_reason: str = ""
    coercion: str = ""


class DerivedColumnItem(BaseModel):
    expr: str
    target_column: str
    target_type: str = "VARCHAR(64)"
    keep: bool = True


class CsvInspectPayload(BaseModel):
    file_path: str = Field(..., min_length=1, max_length=2000)
    encoding: str = "auto"
    delimiter: str = "auto"
    quote_char: str = '"'
    escape_char: str = ""
    has_header: Optional[bool] = None
    skip_rows: int = Field(default=0, ge=0, le=10000)
    null_values: Optional[List[str]] = None
    empty_as_null: bool = True
    trim_whitespace: bool = False
    compression: str = "auto"


class CsvSmartMatchPayload(BaseModel):
    file_path: str = ""
    csv_columns: List[Dict[str, Any]] = Field(default_factory=list)
    csv_options: Dict[str, Any] = Field(default_factory=dict)
    tgt_conn_id: str = Field(..., min_length=1)
    tgt_schema: str = ""
    tgt_table: str = Field(..., min_length=1)
    mode: str = "smart"  # smart | positional


class CsvPreviewMappedPayload(BaseModel):
    file_path: str = Field(..., min_length=1, max_length=2000)
    csv_options: Dict[str, Any] = Field(default_factory=dict)
    tgt_conn_id: str = ""
    tgt_schema: str = ""
    tgt_table: str = ""
    write_mode: str = "append"
    column_mappings: List[Dict[str, Any]] = Field(default_factory=list)
    derived_columns: List[Dict[str, Any]] = Field(default_factory=list)
    variables: Dict[str, Any] = Field(default_factory=dict)
    limit: int = Field(default=10, ge=1, le=50)


class CsvExportPickOutputPayload(BaseModel):
    mode: str = "file"  # file | folder
    default_name: str = "export.csv"


class CsvExportRevealPayload(BaseModel):
    job_id: str = ""
    receipt_id: str = ""
    file_index: int = Field(default=0, ge=0, le=10000)


class CsvExportPreviewTableItem(BaseModel):
    src_schema: str = ""
    src_table: str = ""
    where_sql: str = ""
    row_limit: int = Field(default=0, ge=0, le=1000000000)
    output_filename: str = ""
    column_mappings: List[Dict[str, Any]] = Field(default_factory=list)


class CsvExportPreviewPayload(BaseModel):
    src_conn_id: str = Field(..., min_length=1)
    source_mode: str = "tables"  # tables | sql
    tables: List[CsvExportPreviewTableItem] = Field(default_factory=list)
    source_sql: str = ""
    variables: Dict[str, Any] = Field(default_factory=dict)
    csv_export_options: Dict[str, Any] = Field(default_factory=dict)
    sample_limit: int = Field(default=10, ge=1, le=50)


class TableSpecPayload(BaseModel):
    src_schema: str = ""
    src_table: str = ""
    tgt_schema: str = ""
    tgt_table: str = ""
    write_mode: str = ""
    where_sql: str = ""
    delete_where_sql: str = ""
    tgt_where_sql: str = ""
    shard_strategy: str = "auto"
    shard_column: str = ""
    shard_count: int = Field(default=0, ge=0, le=64)
    custom_predicates: List[str] = Field(default_factory=list)
    key_columns: List[str] = Field(default_factory=list)
    upsert_conflict_mode: str = ""
    column_mappings: List[ColumnMappingItem] = Field(default_factory=list)
    derived_columns: List[DerivedColumnItem] = Field(default_factory=list)
    reconcile_columns: List[str] = Field(default_factory=list)
    auto_create_target: Optional[bool] = None
    mapping_source: str = ""  # "" | compare | compare_reverse | target_smart | csv_smart | csv_positional | manual
    compare_table_key: str = ""
    compare_link_id: str = ""
    compare_reversed: bool = False
    csv_path: str = ""
    csv_options: Dict[str, Any] = Field(default_factory=dict)
    source_sql: str = ""
    row_limit: int = Field(default=0, ge=0, le=1000000000)
    output_filename: str = ""
    csv_export_options: Dict[str, Any] = Field(default_factory=dict)


class CompareImportPayload(BaseModel):
    link_id: str = ""
    table_keys: List[str] = Field(default_factory=list)
    reversed: bool = False


class SmartMatchPayload(BaseModel):
    src_conn_id: str = Field(..., min_length=1)
    src_schema: str = ""
    src_table: str = Field(..., min_length=1)
    tgt_conn_id: str = Field(..., min_length=1)
    tgt_schema: str = ""
    tgt_table: str = Field(..., min_length=1)


class PreflightPayload(BaseModel):
    job_mode: str = "db2db"  # db2db | csv_import | csv_export | export | restore
    src_conn_id: str = ""
    tgt_conn_id: str = ""
    archive_path: str = ""
    archive_compression: str = "gzip"
    write_mode: str = "append"
    perf_preset: str = "balanced"
    variables: Dict[str, Any] = Field(default_factory=dict)
    advanced: Dict[str, Any] = Field(default_factory=dict)
    csv_export_options: Dict[str, Any] = Field(default_factory=dict)
    source_mode: str = ""  # "" | tables | sql
    source_sql: str = ""
    tables: List[TableSpecPayload] = Field(default_factory=list)


class JobStartPayload(PreflightPayload):
    title: str = ""
    plan_id: str = ""
    run_sync: bool = False  # 测试或轻量任务可选择同步等待完成
    diagnostic_mode: Optional[bool] = None


class JobStopPayload(BaseModel):
    mode: str = "graceful"  # graceful | abort


class JobResumePayload(BaseModel):
    mode: str = "unfinished"  # unfinished | failed_only | fresh
    run_sync: bool = False
    diagnostic_mode: Optional[bool] = None


class ReconcilePayload(BaseModel):
    job_id: str = ""
    src_conn_id: str = ""
    tgt_conn_id: str = ""
    variables: Dict[str, Any] = Field(default_factory=dict)
    tables: List[Dict[str, Any]] = Field(default_factory=list)


class ArchiveInspectPayload(BaseModel):
    archive_path: str
    verify_checksums: bool = False


class PlanSavePayload(PreflightPayload):
    plan_id: str = ""
    name: str = Field(..., min_length=1, max_length=120)
    description: str = Field(default="", max_length=400)


class PlanRunPayload(BaseModel):
    variables: Dict[str, Any] = Field(default_factory=dict)
    run_sync: bool = False
    diagnostic_mode: Optional[bool] = None


class ScheduleUpdatePayload(BaseModel):
    cron_expr: str = Field(default="30 2 * * *", min_length=5, max_length=80)
    enabled: bool = False
    skip_if_running: bool = True
    variables: Dict[str, Any] = Field(default_factory=dict)
