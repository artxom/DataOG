"""DataOG 平台底座 Pydantic v2 请求与响应契约."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Union

from pydantic import BaseModel, Field


class AuthActivatePayload(BaseModel):
    login_mode: str = "activation_code"
    activation_code: str = ""
    username: str = ""
    password: str = ""


class SystemRestartPayload(BaseModel):
    reason: str = Field(default="", max_length=120)


class ConnectionPayload(BaseModel):
    connection_id: Optional[str] = None
    name: str = ""
    driver_track: str = "NATIVE"
    db_type: str = "DWS"
    host: str = ""
    port: Optional[int] = None
    dbname: str = ""
    default_schema: str = ""
    schema_name: str = ""
    user: str = ""
    password: Optional[str] = None
    clear_password: bool = False
    sslmode: str = "prefer"
    auth_mode: str = "LDAP"
    sqlite_path: str = ""
    jdbc_driver_id: str = ""
    jdbc_url: str = ""
    jdbc_driver_class: str = ""
    extra_props: Dict[str, Any] = Field(default_factory=dict)
    standard_format: Optional[str] = None
    ignored_schemas: Optional[Union[List[str], str]] = None
    adaptation_policy: Optional[Dict[str, Any]] = None
    auto_refresh_metadata: bool = False


class ConnectionStandardFormatPayload(BaseModel):
    standard_format: str = "AUTO"


class ConnectionIgnoredSchemasPayload(BaseModel):
    ignored_schemas: Union[List[str], str] = Field(default_factory=list)


class ConnectionAdaptationPolicyPayload(BaseModel):
    adaptation_policy: Dict[str, Any] = Field(default_factory=dict)


class AdaptationPolicyTemplatePayload(BaseModel):
    policy_id: Optional[str] = None
    name: str = Field(..., min_length=1, max_length=80)
    description: str = Field(default="", max_length=240)
    policy: Dict[str, Any] = Field(default_factory=dict)


class AdaptationPreviewPayload(BaseModel):
    connection_id: str = ""
    format_profile: str = "AUTO"
    db_type: str = "DWS"
    schema_name: str = ""
    table_name: str = ""
    policy: Dict[str, Any] = Field(default_factory=dict)
    limit: int = Field(default=20, ge=1, le=60)


class MetadataRefreshPayload(BaseModel):
    schema_name: Optional[str] = None


class QueryExecutePayload(BaseModel):
    connection_id: str
    sql: str
    limit: int = Field(default=500, ge=1, le=5000)
    timeout_sec: int = Field(default=30, ge=2, le=300)


class ReadOnlyQueryExecutePayload(BaseModel):
    connection_id: str
    sql: str
    limit: int = Field(default=100, ge=1, le=200)
    timeout_sec: int = Field(default=12, ge=2, le=25)


class QueryExportPayload(BaseModel):
    connection_id: Optional[str] = None
    sql: Optional[str] = None
    columns: List[str] = Field(default_factory=list)
    rows: List[List[Any]] = Field(default_factory=list)
    format: str = "csv"
    title: str = "查询结果"
    limit: int = Field(default=1000, ge=1, le=5000)


class AppearanceUpdatePayload(BaseModel):
    wallpaper_id: Optional[str] = None
    wallpaper_fit: Optional[str] = None


class AppearanceResetPayload(BaseModel):
    slot: str = "wallpaper"


class LLMProviderPayload(BaseModel):
    provider_id: Optional[str] = None
    name: Optional[str] = None
    provider_type: Optional[str] = None
    enabled: Optional[bool] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    clear_api_key: bool = False
    default_model: Optional[str] = None
    models: Optional[List[str]] = None
    is_default: Optional[bool] = None
    context_window: Optional[int] = Field(default=None, ge=0, le=10_000_000)
    model_tier: Optional[str] = None


class LLMProbeModelPayload(BaseModel):
    provider_id: Optional[str] = None
    model: Optional[str] = None
    default_model: Optional[str] = None
    force_refresh: bool = False
    name: Optional[str] = None
    provider_type: Optional[str] = None
    enabled: Optional[bool] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    models: Optional[List[str]] = None
    context_window: Optional[int] = Field(default=None, ge=0, le=10_000_000)
    model_tier: Optional[str] = None


class StandardDictItemPayload(BaseModel):
    std_code: str = Field(..., min_length=1, max_length=128)
    reg_category: str = ""
    cat_l1: str = ""
    cat_l2: str = ""
    cat_l3: str = ""
    cn_name: str = Field(..., min_length=1, max_length=256)
    cn_alias: str = ""
    en_name: str = ""
    en_abbr: str = Field(..., min_length=1, max_length=256)
    biz_definition: str = ""
    scope_desc: str = ""
    biz_rule: str = ""
    max_length: str = ""
    min_scale: str = ""
    ref_code_no: str = ""
    ref_code_name: str = ""
    ref_code_detail: str = ""
    security_level: str = ""
    ref_std_no: str = ""
    ref_std_name: str = ""
    domain_name: str = ""
    domain_code: str = ""
    data_category: str = ""
    data_format: str = ""
    value_range: str = ""
    source_system: str = ""
    ddm_catalog: str = ""
    is_standard_dict: str = "1"
    version_no: str = "1"
    remark: str = ""
    type_dws: str = ""
    type_dw_mart: str = ""
    type_mysql: str = ""
    type_oracle: str = ""
    type_dameng: str = ""
    type_goldendb: str = ""
    type_ob_oracle: str = ""
    type_ob_mysql: str = ""
    type_argodb: str = ""
    type_oceanbase: str = ""
    extra_attrs: Dict[str, Any] = Field(default_factory=dict)


class WorkspaceCreatePayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    description: str = Field(default="", max_length=240)
    clone_from_workspace_id: Optional[str] = None
    switch_immediately: bool = True
    force: bool = False
    force_when_busy: bool = False


class WorkspaceUpdatePayload(BaseModel):
    name: Optional[str] = Field(default=None, max_length=80)
    description: Optional[str] = Field(default=None, max_length=240)


class WorkspaceSwitchPayload(BaseModel):
    force: bool = False
    force_when_busy: bool = False


class WorkspaceMergeExecutePayload(BaseModel):
    merge_token: str = Field(..., min_length=24, max_length=64)
    selected_modules: List[str] = Field(default_factory=list)
    strategy: str = Field(default="supplement")
    force: bool = False
    force_when_busy: bool = False


class KnowledgeTextDocPayload(BaseModel):
    title: str = Field(..., min_length=1, max_length=160)
    content: str = Field(..., min_length=1)
    dialect: str = "GENERIC"
    tags: List[str] = Field(default_factory=list)


class KnowledgeDocUpdatePayload(BaseModel):
    title: Optional[str] = None
    dialect: Optional[str] = None
    tags: Optional[List[str]] = None
    enabled: Optional[bool] = None


class KnowledgeSearchPayload(BaseModel):
    query: str = ""
    dialect: str = ""
    top_k: int = Field(default=6, ge=1, le=20)
    include_builtin: bool = True
    use_embeddings: bool = True


class KnowledgeEmbeddingConfigPayload(BaseModel):
    enabled: bool = False
    provider_id: str = ""
    base_url: str = ""
    api_key: Optional[str] = None
    clear_api_key: bool = False
    model: str = ""


class DiagnosticsBenchmarkPayload(BaseModel):
    include_connections: bool = False
    include_llm: bool = False


class DiagnosticsExportPayload(BaseModel):
    client_snapshot: Optional[Dict[str, Any]] = None
    include_service_log: bool = True
    include_execution_logs: bool = True


class DiagnosticsConfigPayload(BaseModel):
    slow_threshold_ms: float = Field(default=300.0, ge=50.0, le=10000.0)


class PluginSdkExportPayload(BaseModel):
    plugin_id: str = Field(..., min_length=2, max_length=48)
    name: str = Field(..., min_length=1, max_length=40)
    summary: str = Field(default="", max_length=120)
    version: str = Field(default="1.0.0", max_length=32)
    author: str = Field(default="artxom", max_length=80)
    icon_preset: str = Field(default="cube", max_length=32)
    icon_gradient: str = Field(default="", max_length=120)
    order: int = Field(default=70, ge=1, le=999)
    reset_on_workspace_switch: bool = True
    include_workspace_table: bool = True
    workspace_table_name: str = Field(default="", max_length=64)
    include_private_table: bool = False
    private_table_name: str = Field(default="", max_length=64)
    goal_brief: str = Field(default="", max_length=2000)


class VcsSyncConfigPayload(BaseModel):
    enabled: Optional[bool] = None
    provider: Optional[str] = None
    repo_url: Optional[str] = None
    branch: Optional[str] = None
    remote_path: Optional[str] = None
    auth_mode: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    clear_password: bool = False
    ssh_key_path: Optional[str] = None
    author_name: Optional[str] = None
    author_email: Optional[str] = None
    auto_sync_enabled: Optional[bool] = None
    auto_commit_interval_minutes: Optional[int] = Field(default=None, ge=1, le=1440)
    auto_pull_on_startup: Optional[bool] = None
    include_metadata_cache: Optional[bool] = None
    conflict_strategy: Optional[str] = None
    ssl_verify: Optional[bool] = None
    cli_path: Optional[str] = None
    sync_immediately: bool = False
    force: bool = False
    force_when_busy: bool = False


class VcsSyncRequest(BaseModel):
    force: bool = False
    force_when_busy: bool = False


class VcsSyncTestPayload(BaseModel):
    provider: Optional[str] = None
    repo_url: Optional[str] = None
    branch: Optional[str] = None
    remote_path: Optional[str] = None
    auth_mode: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    clear_password: bool = False
    ssh_key_path: Optional[str] = None
    ssl_verify: Optional[bool] = None
    cli_path: Optional[str] = None


class VcsSyncCommitPayload(BaseModel):
    message: str = Field(default="", max_length=240)
    force: bool = True
    force_when_busy: bool = False


VcsCommitRequest = VcsSyncCommitPayload


class VcsSyncRollbackPayload(BaseModel):
    revision: str = Field(..., min_length=1, max_length=64)
    push_as_new_commit: bool = True
    message: str = Field(default="", max_length=240)
    force: bool = False
    force_when_busy: bool = False


VcsRollbackRequest = VcsSyncRollbackPayload


class VcsSyncDetectToolPayload(BaseModel):
    provider: str = Field(default="git", max_length=16)
    cli_path: str = Field(default="", max_length=512)


class VcsSyncDisconnectPayload(BaseModel):
    clear_credentials: bool = False
    clear_cache: bool = False


class VcsDistInstallItem(BaseModel):
    rel_path: str = Field(..., min_length=1, max_length=512)
    sha256: str = Field(default="", max_length=128)


class VcsDistInstallPayload(BaseModel):
    items: List[VcsDistInstallItem] = Field(..., min_length=1, max_length=20)


class VcsDistPrefItem(BaseModel):
    kind: str = Field(default="", max_length=32)
    target_id: str = Field(default="", max_length=128)
    version: str = Field(default="", max_length=64)
    title: str = Field(default="", max_length=120)
    scope: str = Field(default="", max_length=32)


class VcsDistPreferencePayload(BaseModel):
    action: str = Field(..., min_length=1, max_length=32)
    kind: str = Field(default="", max_length=32)
    target_id: str = Field(default="", max_length=128)
    version: str = Field(default="", max_length=64)
    title: str = Field(default="", max_length=120)
    items: Optional[List[VcsDistPrefItem]] = None


class WikiInstallPathPayload(BaseModel):
    zip_path: str = Field(..., min_length=1, max_length=1024)







