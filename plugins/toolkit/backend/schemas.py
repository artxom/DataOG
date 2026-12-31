"""便利工具箱请求体 Pydantic 强校验模型 (schemas.py)."""

from __future__ import annotations

from typing import Any, Dict, List, Literal

from pydantic import BaseModel, Field, model_validator

from .concurrency import DEFAULT_CONCURRENCY, MAX_CONCURRENCY, MIN_CONCURRENCY


class CopyDateOptionsPayload(BaseModel):
    date_format_override: Literal[
        "auto",
        "YYYYMMDD",
        "YYYY-MM-DD",
        "YYYY/MM/DD",
        "INT_YYYYMMDD",
        "DATE",
        "TIMESTAMP_RANGE",
    ] = Field(default="auto")
    skip_source_date: bool = Field(default=True)
    skip_empty_source: bool = Field(default=True)
    allow_partition_ops: bool = Field(default=True)
    split_partition_mode: Literal[
        "auto_maxvalue_and_gap",
        "maxvalue_only",
        "always_split",
        "disabled",
    ] = Field(default="auto_maxvalue_and_gap")
    update_global_index: bool = Field(default=True)
    inceptor_write_mode: Literal["auto", "insert_overwrite", "acid_dml"] = Field(default="auto")
    inceptor_txn_type: str = Field(default="", max_length=48)
    commit_mode: Literal["auto", "per_table", "per_day"] = Field(default="auto")
    verify_rowcount: Literal["auto", "always", "never", "off"] = Field(default="auto")
    escape_underscore_in_patterns: bool = Field(default=True)
    max_days: int = Field(default=90, ge=1, le=3660)
    timeout_sec: int = Field(default=120, ge=10, le=3600)
    continue_on_error: bool = Field(default=True)
    retry_transient: bool = Field(default=True)
    max_retries: int = Field(default=2, ge=0, le=5)
    concurrency: int = Field(default=DEFAULT_CONCURRENCY, ge=MIN_CONCURRENCY, le=MAX_CONCURRENCY)
    sample_mode: Literal["all", "limit", "percent"] = Field(default="all")
    sample_limit: int = Field(default=0, ge=0, le=100_000_000)
    sample_percent: float = Field(default=10.0, ge=0.0, le=100.0)

    @model_validator(mode="after")
    def _validate_sampling(self) -> "CopyDateOptionsPayload":
        if self.sample_mode == "limit" and self.sample_limit < 1:
            raise ValueError("限行数模式下 sample_limit 必须大于等于 1")
        if self.sample_mode == "percent" and (self.sample_percent < 0.01 or self.sample_percent > 100.0):
            raise ValueError("按比例抽样模式下 sample_percent 必须在 0.01 ~ 100 之间")
        return self


class CopyDateRequestPayload(BaseModel):
    connection_id: str = Field(..., min_length=1, max_length=128)
    selected_tables: List[str] = Field(default_factory=list)
    table_patterns: str = Field(default="", max_length=8000)
    exclude_tables: List[str] = Field(default_factory=list)
    date_column: str = Field(..., min_length=1, max_length=128)
    source_date: str = Field(..., min_length=8, max_length=32)
    target_date: str = Field(..., min_length=8, max_length=2000)
    parent_run_id: str = Field(default="", max_length=64)
    options: CopyDateOptionsPayload = Field(default_factory=CopyDateOptionsPayload)


class DateColumnSuggestPayload(BaseModel):
    connection_id: str = Field(..., min_length=1, max_length=128)
    tables: List[str] = Field(default_factory=list)


class PresetSavePayload(BaseModel):
    preset_id: str = Field(default="", max_length=64)
    tool_id: str = Field(default="copy_date", min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    connection_id: str = Field(default="", max_length=128)
    config: Dict[str, Any] = Field(default_factory=dict)


class AIParamAssistPayload(BaseModel):
    instruction: str = Field(..., min_length=1, max_length=2000)
    connection_id: str = Field(default="", max_length=128)


class AIPlanAnalyzePayload(BaseModel):
    plan_result: Dict[str, Any] = Field(default_factory=dict)


class AIRunDiagnosePayload(BaseModel):
    run_id: str = Field(..., min_length=1, max_length=64)


class KillLockOptionsPayload(BaseModel):
    mode: Literal["guard", "single"] = Field(default="guard")
    action_mode: Literal["terminate", "cancel"] = Field(default="terminate")
    quiet_seconds: int = Field(default=10, ge=3, le=120)
    max_timeout_sec: int = Field(default=300, ge=10, le=3600)
    poll_interval_sec: float = Field(default=1.0, ge=0.05, le=10.0)
    match_mode: Literal["word_boundary", "fuzzy_ilike"] = Field(default="word_boundary")
    include_idle: bool = Field(default=False)
    same_database_only: bool = Field(default=True)
    min_duration_sec: int = Field(default=0, ge=0, le=86400)
    exclude_users: List[str] = Field(default_factory=list)
    exclude_apps: List[str] = Field(default_factory=list)
    exclude_ips: List[str] = Field(default_factory=list)
    simulate_demo: bool = Field(default=False)


class KillLockSessionTargetPayload(BaseModel):
    coorname: str = Field(default="", max_length=64)
    pid: int = Field(default=0, ge=0)
    target_id: str = Field(default="", max_length=160)
    target_kind: str = Field(default="", max_length=32)
    usename: str = Field(default="", max_length=128)
    client_ip: str = Field(default="local", max_length=128)
    state: str = Field(default="", max_length=64)
    short_query: str = Field(default="", max_length=500)
    query: str = Field(default="", max_length=16000)


class KillLockRequestPayload(BaseModel):
    connection_id: str = Field(..., min_length=1, max_length=128)
    selected_tables: List[str] = Field(default_factory=list)
    table_patterns: str = Field(default="", max_length=4000)
    selected_sessions: List[KillLockSessionTargetPayload] = Field(default_factory=list)
    options: KillLockOptionsPayload = Field(default_factory=KillLockOptionsPayload)


class DdlSyncOptionsPayload(BaseModel):
    existing_table_policy: Literal["backup_rebuild", "skip_existing", "rebuild_no_data"] = Field(
        default="backup_rebuild"
    )
    on_restore_error: Literal["rollback", "keep_backup"] = Field(default="rollback")
    lock_timeout_sec: int = Field(default=5, ge=1, le=300)
    timeout_sec: int = Field(default=0, ge=0, le=3600)
    target_schema_override: str = Field(default="", max_length=128)
    include_indexes: bool = Field(default=True)
    include_comments: bool = Field(default=True)
    include_foreign_keys: bool = Field(default=True)
    include_partitions: bool = Field(default=True)
    exclude_backup_tables: bool = Field(default=True)
    escape_underscore_in_patterns: bool = Field(default=True)
    continue_on_error: bool = Field(default=True)
    save_snapshot: bool = Field(default=True)
    snapshot_name: str = Field(default="", max_length=160)
    concurrency: int = Field(default=DEFAULT_CONCURRENCY, ge=MIN_CONCURRENCY, le=MAX_CONCURRENCY)


class DdlSyncRequestPayload(BaseModel):
    mode: Literal["direct_sync", "extract_only", "restore_snapshot"] = Field(default="direct_sync")
    source_connection_id: str = Field(default="", max_length=128)
    target_connection_id: str = Field(default="", max_length=128)
    snapshot_id: str = Field(default="", max_length=64)
    snapshot_name: str = Field(default="", max_length=160)
    selected_tables: List[str] = Field(default_factory=list)
    table_patterns: str = Field(default="", max_length=8000)
    inline_items: List[Dict[str, Any]] = Field(default_factory=list)
    confirm_restore: bool = Field(default=False)
    parent_run_id: str = Field(default="", max_length=64)
    options: DdlSyncOptionsPayload = Field(default_factory=DdlSyncOptionsPayload)


class DdlSnapshotImportPayload(BaseModel):
    name: str = Field(default="", max_length=160)
    filename: str = Field(default="", max_length=256)
    content: str = Field(..., min_length=1)
    default_schema: str = Field(default="public", max_length=128)
    notes: str = Field(default="", max_length=500)


class DdlBackupListPayload(BaseModel):
    connection_id: str = Field(default="", max_length=128)
    run_id: str = Field(default="", max_length=64)
    schema_filter: str = Field(default="", max_length=128)


class DdlBackupTargetPayload(BaseModel):
    schema_name: str = Field(default="", max_length=128)
    table_name: str = Field(..., min_length=1, max_length=128)


class DdlBackupCleanupPayload(BaseModel):
    connection_id: str = Field(..., min_length=1, max_length=128)
    backup_tables: List[DdlBackupTargetPayload] = Field(..., min_length=1)
    source_run_id: str = Field(default="", max_length=64)
    lock_timeout_sec: int = Field(default=5, ge=1, le=300)
    cascade: bool = Field(default=False)
    continue_on_error: bool = Field(default=True)
    confirm_drop: bool = Field(default=False)
