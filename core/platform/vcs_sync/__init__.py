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
from core.platform.vcs_sync.hub import VcsSyncHub

__all__ = [
    "DEFAULT_AUTO_COMMIT_INTERVAL_MINUTES",
    "VALID_AUTH_MODES",
    "VALID_CONFLICT_STRATEGIES",
    "VALID_PROVIDERS",
    "VcsBackendError",
    "VcsPushConflictError",
    "VcsSyncHub",
    "detect_vcs_tools",
]
