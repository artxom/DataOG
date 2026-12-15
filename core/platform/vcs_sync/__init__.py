"""Data.O.G Git / SVN 团队工作区自动版本同步引擎 (core/platform/vcs_sync)."""

from core.platform.vcs_sync.backends import (
    DEFAULT_AUTO_COMMIT_INTERVAL_MINUTES,
    VALID_AUTH_MODES,
    VALID_CONFLICT_STRATEGIES,
    VALID_PROVIDERS,
    VcsBackendError,
    VcsPushConflictError,
    detect_vcs_tools,
)
from core.platform.vcs_sync.distribution import (
    DIST_CATALOG_FILENAME,
    DIST_CATALOG_SCHEMA,
    DIST_DIR_NAME,
    MAX_DIST_PACKAGE_BYTES,
    canonical_dist_rel_path,
    inspect_distribution_package_bytes,
    is_valid_dist_rel_path,
    scan_worktree_distribution,
)
from core.platform.vcs_sync.hub import VcsSyncHub
from core.platform.vcs_sync.sharded_bundle import (
    SHARDED_BUNDLE_SCHEMA,
    SHARDED_MANIFEST_EXT,
    BundleDiffResult,
    derive_svn_branch_name,
    diff_and_apply_bundle_to_worktree,
    export_sqlite_conn_to_shards,
    load_sharded_bundle_from_directory,
    reconstruct_workspace_bytes_from_shards,
    resolve_branch_bundle_layout,
    sanitize_branch_bundle_name,
)

__all__ = [
    "DEFAULT_AUTO_COMMIT_INTERVAL_MINUTES",
    "DIST_CATALOG_FILENAME",
    "DIST_CATALOG_SCHEMA",
    "DIST_DIR_NAME",
    "MAX_DIST_PACKAGE_BYTES",
    "SHARDED_BUNDLE_SCHEMA",
    "SHARDED_MANIFEST_EXT",
    "VALID_AUTH_MODES",
    "VALID_CONFLICT_STRATEGIES",
    "VALID_PROVIDERS",
    "BundleDiffResult",
    "VcsBackendError",
    "VcsPushConflictError",
    "VcsSyncHub",
    "canonical_dist_rel_path",
    "derive_svn_branch_name",
    "detect_vcs_tools",
    "diff_and_apply_bundle_to_worktree",
    "export_sqlite_conn_to_shards",
    "inspect_distribution_package_bytes",
    "is_valid_dist_rel_path",
    "load_sharded_bundle_from_directory",
    "reconstruct_workspace_bytes_from_shards",
    "resolve_branch_bundle_layout",
    "sanitize_branch_bundle_name",
    "scan_worktree_distribution",
]
