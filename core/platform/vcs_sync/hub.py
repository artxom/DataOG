"""Data.O.G Git / SVN 团队工作区自动发现、15 分钟自动保存提交与版本回退调度中枢 (VcsSyncHub)."""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import update_bootstrap

from core.platform.storage import PlatformStateStore
from core.platform.storage_paths import (
    _apply_hidden_dir_attrs,
    clear_readonly_attr,
    redact_private_storage_paths,
    same_filesystem_path,
)
from core.platform.vcs_sync.distribution import (
    DIST_CATALOG_FILENAME,
    DIST_DIR_NAME,
    MAX_DIST_PACKAGE_BYTES,
    canonical_dist_rel_path,
    default_dist_preferences,
    inspect_distribution_package_bytes,
    is_valid_dist_rel_path,
    make_version_dismiss_key,
    normalize_dist_preferences,
    scan_worktree_distribution,
    write_catalog_json,
)
from core.platform.vcs_sync.backends import (
    DEFAULT_AUTO_COMMIT_INTERVAL_MINUTES,
    MAX_AUTO_COMMIT_INTERVAL_MINUTES,
    MIN_AUTO_COMMIT_INTERVAL_MINUTES,
    GitBackend,
    SvnBackend,
    VcsBackendBase,
    VcsBackendError,
    VcsFileCandidate,
    VcsPushConflictError,
    _is_explicit_workspace_file,
    _redact_secrets_and_paths,
    _rmtree_force,
    _validate_single_line_text,
    detect_vcs_tools,
    format_short_revision,
    manifest_rel_path_for,
    normalize_auth_mode,
    normalize_conflict_strategy,
    normalize_provider,
    repo_credential_origin,
    validate_branch,
    validate_remote_path,
    validate_repo_url,
    validate_revision,
)
from core.platform.vcs_sync.sharded_bundle import (
    SHARDED_MANIFEST_EXT,
    BundleDiffResult,
    derive_svn_branch_name,
    diff_and_apply_bundle_to_worktree,
    export_sqlite_conn_to_shards,
    load_sharded_bundle_from_directory,
    reconstruct_workspace_bytes_from_shards,
    resolve_branch_bundle_layout,
)
from core.platform.workspace_hub import (
    ALL_MERGE_MODULES,
    DEFAULT_WORKSPACE_ID,
    WORKSPACE_FORMAT_VERSION,
    WorkspaceManager,
    _checkpoint_sqlite_quietly,
    _open_readonly_sqlite,
)

_META_CONFIG_KEY = "vcs_sync_config"
_META_STATE_KEY = "vcs_sync_state"
_META_EVENTS_KEY = "vcs_sync_events"
_META_DIST_PREFS_KEY = "vcs_dist_preferences"
_META_DIST_CACHE_KEY = "vcs_dist_scan_cache"
_META_DIST_SUMMARY_KEY = "vcs_dist_summary"
_MAX_RECENT_EVENTS = 25


def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _default_config() -> Dict[str, Any]:
    return {
        "enabled": False,
        "provider": "git",
        "repo_url": "",
        "branch": "",
        "remote_path": "",
        "auth_mode": "none",
        "username": "",
        "password": "",
        "ssh_key_path": "",
        "author_name": "",
        "author_email": "",
        "auto_sync_enabled": True,
        "auto_commit_interval_minutes": DEFAULT_AUTO_COMMIT_INTERVAL_MINUTES,
        "auto_pull_on_startup": True,
        "include_metadata_cache": True,
        "conflict_strategy": "merge_newer",
        "ssl_verify": True,
        "cli_path": "",
    }


def _default_state() -> Dict[str, Any]:
    return {
        "bound_workspace_id": "",
        "bound_workspace_name": "",
        "tracked_rel_path": "",
        "effective_branch": "",
        "bundle_name": "",
        "bundle_dir": "",
        "last_diff_summary": {},
        "last_synced_revision": "",
        "last_synced_digest": "",
        "last_remote_revision": "",
        "local_rollback_revision": "",
        "last_sync_at": "",
        "last_commit_at": "",
        "last_pull_at": "",
        "last_action": "",
        "last_message": "",
        "last_error": "",
        "discovered_workspaces": [],
        "force_commit_seq": 0,
    }


def _default_progress_steps() -> List[Dict[str, str]]:
    return [
        {"id": "remote", "label": "连接远端", "status": "pending"},
        {"id": "shard", "label": "比对分片", "status": "pending"},
        {"id": "merge", "label": "增量合并", "status": "pending"},
        {"id": "commit", "label": "提交变动", "status": "pending"},
        {"id": "finish", "label": "完成同步", "status": "pending"},
    ]


def _idle_progress() -> Dict[str, Any]:
    return {
        "active": False,
        "op": "",
        "title": "",
        "stage": "idle",
        "percent": 0,
        "detail": "",
        "bundle_dir": "",
        "elapsed_ms": 0,
        "steps": _default_progress_steps(),
        "diff_summary": None,
    }


def _format_transfer_bytes(num_bytes: int) -> str:
    val = max(0, int(num_bytes or 0))
    if val < 1024:
        return f"{val} B"
    if val < 1024 * 1024:
        return f"{val / 1024:.1f} KB"
    return f"{val / (1024 * 1024):.2f} MB"


def _derive_new_remote_rel_path(remote_path: str, workspace_name: str) -> str:
    """当远端仓库尚无 .dataog.db 时，生成跨平台安全的初始工作区路径（规避旧版 Windows SVN 编码问题）."""
    clean_remote = validate_remote_path(remote_path)
    if _is_explicit_workspace_file(clean_remote):
        return clean_remote

    ascii_slug = re.sub(r"[^A-Za-z0-9._-]+", "_", (workspace_name or "").strip()).strip("._-")
    fname = f"{ascii_slug[:48]}.dataog.db" if len(ascii_slug) >= 2 else "workspace.dataog.db"
    if clean_remote:
        return f"{clean_remote}/{fname}"
    return fname


def _format_stats_brief(stats: Dict[str, Any]) -> str:
    if not isinstance(stats, dict):
        return ""
    parts: List[str] = []
    if stats.get("standards_count"):
        parts.append(f"标准 {stats['standards_count']}")
    if stats.get("field_bindings_count"):
        parts.append(f"绑标 {stats['field_bindings_count']}")
    if stats.get("cross_tables_count"):
        parts.append(f"表对 {stats['cross_tables_count']}")
    if stats.get("migration_items_count"):
        parts.append(f"贯标 {stats['migration_items_count']}")
    if stats.get("migration_change_logs_count"):
        parts.append(f"变更日志 {stats['migration_change_logs_count']}")
    if stats.get("connections_count"):
        parts.append(f"连接 {stats['connections_count']}")
    return " · ".join(parts)


class ActiveTasksBlockingError(RuntimeError):
    """当前存在运行中的任务，为保护工作现场而拦截手动同步/提交/回退操作."""

    def __init__(
        self,
        message: str = "",
        *,
        blocking_count: int = 0,
        active_tasks: Optional[Sequence[Dict[str, Any]]] = None,
        reason: str = "",
    ) -> None:
        self.blocking_count = max(0, int(blocking_count or 0))
        self.active_tasks = [dict(it) for it in (active_tasks or ()) if isinstance(it, dict)]
        self.reason = str(reason or "").strip()
        if not message:
            count_txt = self.blocking_count or len(self.active_tasks) or 1
            reason_suffix = f"（{self.reason}）" if self.reason else ""
            message = (
                f"当前有 {count_txt} 项运行中任务{reason_suffix}，"
                f"为避免打断任务现场已暂停本次操作；如需继续请确认强制执行。"
            )
        self.message = str(message)
        super().__init__(self.message)


class VcsSyncHub:
    """管理 Git / SVN 配置、工作区自动发现、15 分钟定时自动保存、强制提交与版本回退."""

    def __init__(
        self,
        store: PlatformStateStore,
        workspace_hub: WorkspaceManager,
        *,
        vcs_dir: str,
        tmp_dir: str,
        auto_start: bool = True,
        update_hub: Optional[Any] = None,
        plugin_hub: Optional[Any] = None,
        activity_hub: Optional[Any] = None,
    ) -> None:
        self.store = store
        self.workspace_hub = workspace_hub
        self.update_hub = update_hub
        self.plugin_hub = plugin_hub
        self.activity_hub = activity_hub
        self.vcs_dir = os.path.realpath(os.path.abspath(vcs_dir))
        self.tmp_dir = os.path.realpath(os.path.abspath(tmp_dir))

        self._sync_lock = threading.RLock()
        self._state_lock = threading.Lock()
        self._busy = False
        self._current_op = ""
        self._progress: Dict[str, Any] = _idle_progress()
        self._progress_started_mono: float = 0.0
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        self._startup_sync_pending = False
        self._next_auto_sync_mono: Optional[float] = None
        self._next_auto_sync_wall: str = ""
        self._deferred_auto_sync: bool = False
        self._deferred_since: Optional[str] = None
        self._deferred_trigger: Optional[str] = None
        self._deferred_reason: str = ""
        self._deferred_blocking_count: int = 0
        self._deferred_tasks: List[Dict[str, Any]] = []
        self._last_has_local_changes: bool = False
        # 测试钩子：允许单元测试覆写秒级周期以极速验证自动保存调度
        self._interval_seconds_override: Optional[float] = None
        self._poll_sleep_sec: float = 2.0

        self._attach_activity_idle_listener(self.activity_hub)

        cfg = self._load_config()
        if auto_start and cfg.get("enabled") and cfg.get("repo_url"):
            self._startup_sync_pending = bool(cfg.get("auto_pull_on_startup", True))
            self._ensure_worker_started()

    def set_activity_hub(self, activity_hub: Optional[Any]) -> None:
        """延迟绑定或替换 ActivityHub（供上下文装配与单元测试使用）."""
        prev = self.activity_hub
        if prev is not None and prev is not activity_hub:
            self._detach_activity_idle_listener(prev)
        self.activity_hub = activity_hub
        self._attach_activity_idle_listener(activity_hub)

    def _attach_activity_idle_listener(self, activity_hub: Optional[Any]) -> None:
        if activity_hub is None:
            return
        add_fn = getattr(activity_hub, "add_idle_listener", None)
        if callable(add_fn):
            try:
                add_fn(self._on_activity_idle)
            except Exception:
                pass

    def _detach_activity_idle_listener(self, activity_hub: Optional[Any]) -> None:
        if activity_hub is None:
            return
        rem_fn = getattr(activity_hub, "remove_idle_listener", None)
        if callable(rem_fn):
            try:
                rem_fn(self._on_activity_idle)
            except Exception:
                pass

    def _activity_category_scope(self, category: str = "vcs_sync"):
        hub = self.activity_hub
        if hub is not None:
            fn = getattr(hub, "category_scope", None)
            if callable(fn):
                return fn(category)
        return contextlib.nullcontext()

    def _query_blocking_activity(self, *, include_cooldown: bool) -> Dict[str, Any]:
        """按 duck-typed 协议查询运行中任务守护摘要（永不将 vcs_sync 自身视为阻塞）."""
        empty: Dict[str, Any] = {
            "busy": False,
            "in_cooldown": False,
            "cooldown_remaining_sec": 0.0,
            "blocking_count": 0,
            "reason": "",
            "items": [],
        }
        hub = self.activity_hub
        if hub is None:
            return empty
        has_fn = getattr(hub, "has_blocking_activity", None)
        get_sum = getattr(hub, "get_blocking_summary", None)
        try:
            if callable(has_fn):
                is_busy = bool(
                    has_fn(
                        exclude_categories={"vcs_sync"},
                        include_cooldown=include_cooldown,
                    )
                )
                if not is_busy:
                    return empty
                if callable(get_sum):
                    raw = get_sum(
                        exclude_categories={"vcs_sync"},
                        include_cooldown=include_cooldown,
                    )
                    if isinstance(raw, dict):
                        items = [dict(it) for it in (raw.get("items") or []) if isinstance(it, dict)]
                        cnt = int(raw.get("blocking_count") or len(items) or 0)
                        in_cd = bool(raw.get("in_cooldown"))
                        return {
                            "busy": True,
                            "in_cooldown": in_cd,
                            "cooldown_remaining_sec": float(raw.get("cooldown_remaining_sec") or 0.0),
                            "blocking_count": cnt,
                            "reason": str(
                                raw.get("reason")
                                or ("任务刚结束，等待空闲稳定" if in_cd else "检测到运行中任务")
                            ),
                            "items": items,
                        }
                return {
                    "busy": True,
                    "in_cooldown": False,
                    "cooldown_remaining_sec": 0.0,
                    "blocking_count": 1,
                    "reason": "检测到运行中任务",
                    "items": [],
                }
            if callable(get_sum):
                raw = get_sum(
                    exclude_categories={"vcs_sync"},
                    include_cooldown=include_cooldown,
                )
                if isinstance(raw, dict):
                    items = [dict(it) for it in (raw.get("items") or []) if isinstance(it, dict)]
                    cnt = int(raw.get("blocking_count") or len(items) or 0)
                    in_cd = bool(raw.get("in_cooldown"))
                    busy = bool(raw.get("busy")) or cnt > 0 or (include_cooldown and in_cd)
                    if not busy:
                        return empty
                    return {
                        "busy": True,
                        "in_cooldown": in_cd,
                        "cooldown_remaining_sec": float(raw.get("cooldown_remaining_sec") or 0.0),
                        "blocking_count": cnt,
                        "reason": str(
                            raw.get("reason")
                            or ("任务刚结束，等待空闲稳定" if in_cd else "检测到运行中任务")
                        ),
                        "items": items,
                    }
        except Exception:
            return empty
        return empty

    def _get_blocking_for_auto(self) -> Dict[str, Any]:
        return self._query_blocking_activity(include_cooldown=True)

    def _get_blocking_for_manual(self) -> Dict[str, Any]:
        return self._query_blocking_activity(include_cooldown=False)

    def _guard_manual_action(self, *, force: bool = False) -> None:
        if force:
            return
        blocking = self._get_blocking_for_manual()
        if blocking["busy"]:
            raise ActiveTasksBlockingError(
                blocking_count=blocking["blocking_count"],
                active_tasks=blocking["items"],
                reason=blocking["reason"],
            )

    def _record_deferred_locked(
        self,
        *,
        trigger: str,
        blocking_info: Dict[str, Any],
    ) -> Dict[str, Any]:
        items = [dict(it) for it in (blocking_info.get("items") or [])[:5] if isinstance(it, dict)]
        cnt = int(blocking_info.get("blocking_count") or len(items) or 0)
        in_cd = bool(blocking_info.get("in_cooldown"))
        reason = str(blocking_info.get("reason") or "").strip()
        if not reason:
            if items:
                titles = [
                    str(it.get("title") or it.get("source_label") or it.get("source") or "运行任务")
                    for it in items[:2]
                ]
                reason = "、".join(titles)
            elif in_cd:
                reason = "任务刚结束，等待空闲稳定"
            else:
                reason = "检测到运行中任务"

        if not self._deferred_auto_sync:
            self._deferred_since = _now_str()
        self._deferred_auto_sync = True
        norm_trig = "startup" if trigger == "startup" else "auto"
        if self._deferred_trigger != "startup" or norm_trig == "startup":
            self._deferred_trigger = norm_trig
        self._deferred_reason = reason
        self._deferred_blocking_count = cnt
        self._deferred_tasks = items
        return {
            "deferred_due_to_activity": True,
            "deferred_since": self._deferred_since,
            "deferred_trigger": self._deferred_trigger,
            "deferred_reason": self._deferred_reason,
            "deferred_blocking_count": self._deferred_blocking_count,
            "deferred_tasks": [dict(it) for it in self._deferred_tasks],
        }

    def _record_deferred(self, *, trigger: str, blocking_info: Dict[str, Any]) -> Dict[str, Any]:
        with self._state_lock:
            return self._record_deferred_locked(trigger=trigger, blocking_info=blocking_info)

    def _clear_deferred_locked(self) -> None:
        self._deferred_auto_sync = False
        self._deferred_since = None
        self._deferred_trigger = None
        self._deferred_reason = ""
        self._deferred_blocking_count = 0
        self._deferred_tasks = []

    def _clear_deferred(self) -> None:
        with self._state_lock:
            self._clear_deferred_locked()

    def _deferred_snapshot_locked(self, cfg: Dict[str, Any], local_rb_rev: str) -> Dict[str, Any]:
        active = bool(self._deferred_auto_sync) and bool(cfg.get("enabled")) and not local_rb_rev
        return {
            "deferred_due_to_activity": active,
            "deferred_since": self._deferred_since if active else None,
            "deferred_trigger": self._deferred_trigger if active else None,
            "deferred_reason": self._deferred_reason if active else "",
            "deferred_blocking_count": int(self._deferred_blocking_count) if active else 0,
            "deferred_tasks": [dict(it) for it in self._deferred_tasks] if active else [],
        }

    def _on_activity_idle(self) -> None:
        """ActivityHub 广播全部任务空闲且冷却完毕：立即唤醒调度线程补跑被延后的同步."""
        should_wake = False
        with self._state_lock:
            if self._worker_thread is not None and (
                self._deferred_auto_sync or self._startup_sync_pending
            ):
                should_wake = True
        if should_wake and not self._stop_event.is_set():
            self._wake_event.set()

    def _make_deferred_sync_result(
        self,
        *,
        trigger: str,
        blocking: Dict[str, Any],
        st: Dict[str, Any],
        provider: str,
    ) -> Dict[str, Any]:
        snap = self._record_deferred(trigger=trigger, blocking_info=blocking)
        cnt = int(snap["deferred_blocking_count"] or 0)
        reason = str(snap["deferred_reason"] or "")
        if cnt > 0:
            msg = (
                f"检测到 {cnt} 项运行中任务（{reason}），已延后自动同步，空闲后自动补同步"
                if reason
                else f"检测到 {cnt} 项运行中任务，已延后自动同步，空闲后自动补同步"
            )
        else:
            msg = (
                f"自动同步已安全延后（{reason}），空闲后自动补同步"
                if reason
                else "自动同步已安全延后，空闲后自动补同步"
            )
        cur_rev = str(st.get("last_synced_revision") or "")
        return {
            "ok": True,
            "action": "deferred_busy",
            "deferred": True,
            "changed": False,
            "workspace_changed": False,
            "pushed": False,
            "revision": cur_rev,
            "short_revision": format_short_revision(cur_rev, provider),
            "tracked_rel_path": str(st.get("tracked_rel_path") or ""),
            "blocking_count": cnt,
            "active_tasks": list(snap["deferred_tasks"]),
            "reason": reason,
            "message": msg,
        }

    def _check_auto_defer_gate(
        self,
        *,
        trigger: str,
        force_commit: bool,
        st: Dict[str, Any],
        provider: str,
    ) -> Optional[Dict[str, Any]]:
        if trigger not in ("auto", "startup") or force_commit:
            return None
        blocking = self._get_blocking_for_auto()
        if not blocking["busy"]:
            return None
        return self._make_deferred_sync_result(
            trigger=trigger,
            blocking=blocking,
            st=st,
            provider=provider,
        )

    def get_guard_summary(self) -> Dict[str, Any]:
        """供 ActivityHub 与前端活动监视器读取的轻量零网络 VCS 自动同步守护摘要."""
        cfg = self._load_config()
        st = self._load_state()
        local_rb_rev = str(st.get("local_rollback_revision") or "").strip()
        with self._state_lock:
            busy = self._busy
            cur_op = self._current_op
            deferred_snap = self._deferred_snapshot_locked(cfg, local_rb_rev)
            next_wall = (
                self._next_auto_sync_wall
                if cfg.get("enabled") and cfg.get("auto_sync_enabled") and not local_rb_rev
                else ""
            )
        return {
            "enabled": bool(cfg.get("enabled") and cfg.get("repo_url")),
            "auto_sync_enabled": bool(cfg.get("auto_sync_enabled", True)),
            "busy": bool(busy),
            "current_op": str(cur_op or ""),
            **deferred_snap,
            "next_auto_sync_at": next_wall,
            "last_synced_revision": str(st.get("last_synced_revision") or ""),
        }

    # =========================================================================
    # 配置与状态持久化（严格归属 Layer 2 私有库 app_meta，绝不进入 .dataog.db）
    # =========================================================================

    def _load_config(self) -> Dict[str, Any]:
        raw = self.store.get_meta(_META_CONFIG_KEY, None)
        cfg = _default_config()
        if isinstance(raw, dict):
            cfg.update(raw)
        try:
            interval = int(cfg.get("auto_commit_interval_minutes") or DEFAULT_AUTO_COMMIT_INTERVAL_MINUTES)
        except (TypeError, ValueError):
            interval = DEFAULT_AUTO_COMMIT_INTERVAL_MINUTES
        cfg["auto_commit_interval_minutes"] = max(
            MIN_AUTO_COMMIT_INTERVAL_MINUTES,
            min(MAX_AUTO_COMMIT_INTERVAL_MINUTES, interval),
        )
        return cfg

    def _save_config_raw(self, cfg: Dict[str, Any]) -> None:
        self.store.save_meta(_META_CONFIG_KEY, cfg)

    def _load_state(self) -> Dict[str, Any]:
        raw = self.store.get_meta(_META_STATE_KEY, None)
        st = _default_state()
        if isinstance(raw, dict):
            st.update(raw)
        return st

    def _save_state_raw(self, st: Dict[str, Any]) -> None:
        self.store.save_meta(_META_STATE_KEY, st)

    def _append_event(
        self,
        *,
        action: str,
        status: str,
        message: str,
        revision: str = "",
        provider: str = "git",
    ) -> None:
        raw = self.store.get_meta(_META_EVENTS_KEY, [])
        events = list(raw) if isinstance(raw, list) else []
        events.insert(
            0,
            {
                "ts": _now_str(),
                "action": action,
                "status": status,
                "revision": revision,
                "short_revision": format_short_revision(revision, provider) if revision else "",
                "message": self._redact(message),
            },
        )
        self.store.save_meta(_META_EVENTS_KEY, events[:_MAX_RECENT_EVENTS])

    def _load_events(self) -> List[Dict[str, Any]]:
        raw = self.store.get_meta(_META_EVENTS_KEY, [])
        return list(raw) if isinstance(raw, list) else []

    def _redact(self, text: str, extra_secrets: Tuple[str, ...] = ()) -> str:
        cfg = self._load_config()
        secrets = [str(cfg.get("password") or ""), *(str(s or "") for s in extra_secrets)]
        msg = _redact_secrets_and_paths(
            str(text or ""),
            secrets=secrets,
            extra_paths=(self.vcs_dir, self.tmp_dir),
        )
        return redact_private_storage_paths(msg, store=self.store, extra_paths=(self.vcs_dir, self.tmp_dir))

    @staticmethod
    def _public_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
        has_pwd = bool(cfg.get("password"))
        return {
            "enabled": bool(cfg.get("enabled")),
            "provider": str(cfg.get("provider") or "git"),
            "repo_url": str(cfg.get("repo_url") or ""),
            "branch": str(cfg.get("branch") or ""),
            "remote_path": str(cfg.get("remote_path") or ""),
            "auth_mode": str(cfg.get("auth_mode") or "none"),
            "username": str(cfg.get("username") or ""),
            "has_password": has_pwd,
            "password_masked": "******" if has_pwd else "",
            "ssh_key_path": str(cfg.get("ssh_key_path") or ""),
            "author_name": str(cfg.get("author_name") or ""),
            "author_email": str(cfg.get("author_email") or ""),
            "auto_sync_enabled": bool(cfg.get("auto_sync_enabled", True)),
            "auto_commit_interval_minutes": int(
                cfg.get("auto_commit_interval_minutes") or DEFAULT_AUTO_COMMIT_INTERVAL_MINUTES
            ),
            "auto_pull_on_startup": bool(cfg.get("auto_pull_on_startup", True)),
            "include_metadata_cache": bool(cfg.get("include_metadata_cache", True)),
            "conflict_strategy": str(cfg.get("conflict_strategy") or "merge_newer"),
            "ssl_verify": bool(cfg.get("ssl_verify", True)),
            "cli_path": str(cfg.get("cli_path") or ""),
        }

    def _worktree_dir_for(self, provider: str, repo_url: str) -> str:
        digest = hashlib.sha256(f"{provider}:{repo_url}".encode("utf-8")).hexdigest()[:10]
        return os.path.join(self.vcs_dir, f"wc_{digest}")

    def _build_backend(self, cfg: Dict[str, Any]) -> VcsBackendBase:
        provider = normalize_provider(str(cfg.get("provider") or "git"))
        repo_url = validate_repo_url(str(cfg.get("repo_url") or ""), provider)
        wt_dir = self._worktree_dir_for(provider, repo_url)
        pid_hooks = None
        if self.activity_hub is not None:
            reg_fn = getattr(self.activity_hub, "register_vcs_pid", None)
            unreg_fn = getattr(self.activity_hub, "unregister_pid", None)
            if callable(reg_fn) or callable(unreg_fn):
                pid_hooks = (reg_fn, unreg_fn)
        common_kwargs = dict(
            repo_url=repo_url,
            worktree_dir=wt_dir,
            branch=str(cfg.get("branch") or ""),
            remote_path=str(cfg.get("remote_path") or ""),
            auth_mode=str(cfg.get("auth_mode") or "none"),
            username=str(cfg.get("username") or ""),
            password=str(cfg.get("password") or ""),
            ssh_key_path=str(cfg.get("ssh_key_path") or ""),
            ssl_verify=bool(cfg.get("ssl_verify", True)),
            cli_path=str(cfg.get("cli_path") or ""),
            extra_redact_paths=(self.vcs_dir, self.tmp_dir),
            pid_hooks=pid_hooks,
        )
        return GitBackend(**common_kwargs) if provider == "git" else SvnBackend(**common_kwargs)

    def _merge_config_payload(self, payload: Dict[str, Any], *, require_repo: bool = True) -> Dict[str, Any]:
        cur = self._load_config()
        merged = dict(cur)

        provider = normalize_provider(
            payload["provider"] if payload.get("provider") is not None else cur.get("provider", "git")
        )
        merged["provider"] = provider

        if payload.get("enabled") is not None:
            merged["enabled"] = bool(payload["enabled"])

        raw_repo = payload["repo_url"] if payload.get("repo_url") is not None else cur.get("repo_url", "")
        raw_repo = str(raw_repo or "").strip()
        if raw_repo:
            merged["repo_url"] = validate_repo_url(raw_repo, provider)
        elif require_repo and merged["enabled"]:
            raise ValueError("启用版本同步前请填写有效的 Git 或 SVN 仓库地址")
        else:
            merged["repo_url"] = ""

        raw_br = payload["branch"] if payload.get("branch") is not None else cur.get("branch", "")
        merged["branch"] = validate_branch(str(raw_br or ""))

        raw_rpath = (
            payload["remote_path"] if payload.get("remote_path") is not None else cur.get("remote_path", "")
        )
        merged["remote_path"] = validate_remote_path(str(raw_rpath or ""))

        raw_auth = payload["auth_mode"] if payload.get("auth_mode") is not None else cur.get("auth_mode", "none")
        merged["auth_mode"] = normalize_auth_mode(str(raw_auth or "none"), provider)

        if payload.get("username") is not None:
            merged["username"] = _validate_single_line_text(
                str(payload["username"] or "").strip()[:128], "用户名"
            )
        if payload.get("clear_password"):
            merged["password"] = ""
        elif payload.get("password") is not None and str(payload["password"]) != "":
            merged["password"] = _validate_single_line_text(str(payload["password"]), "密码")
        else:
            # 严防跨主机、跨协议或切换 Git/SVN 时将旧仓库已保存密码误发至新服务器
            cur_origin = repo_credential_origin(str(cur.get("provider") or "git"), str(cur.get("repo_url") or ""))
            new_origin = repo_credential_origin(provider, str(merged.get("repo_url") or ""))
            if not cur_origin or cur_origin != new_origin:
                merged["password"] = ""

        if payload.get("ssh_key_path") is not None:
            merged["ssh_key_path"] = _validate_single_line_text(
                str(payload["ssh_key_path"] or "").strip()[:512], "SSH 私钥路径"
            )
        if provider == "svn":
            merged["ssh_key_path"] = ""

        if payload.get("author_name") is not None:
            merged["author_name"] = _validate_single_line_text(
                str(payload["author_name"] or "").strip()[:80], "提交署名"
            )
        if payload.get("author_email") is not None:
            merged["author_email"] = _validate_single_line_text(
                str(payload["author_email"] or "").strip()[:120], "提交邮箱"
            )

        if payload.get("auto_sync_enabled") is not None:
            merged["auto_sync_enabled"] = bool(payload["auto_sync_enabled"])

        if payload.get("auto_commit_interval_minutes") is not None:
            val = int(payload["auto_commit_interval_minutes"])
            if val < MIN_AUTO_COMMIT_INTERVAL_MINUTES or val > MAX_AUTO_COMMIT_INTERVAL_MINUTES:
                raise ValueError(
                    f"自动保存间隔必须在 {MIN_AUTO_COMMIT_INTERVAL_MINUTES} 至 {MAX_AUTO_COMMIT_INTERVAL_MINUTES} 分钟之间"
                )
            merged["auto_commit_interval_minutes"] = val

        if payload.get("auto_pull_on_startup") is not None:
            merged["auto_pull_on_startup"] = bool(payload["auto_pull_on_startup"])
        if payload.get("include_metadata_cache") is not None:
            merged["include_metadata_cache"] = bool(payload["include_metadata_cache"])
        if payload.get("conflict_strategy") is not None:
            merged["conflict_strategy"] = normalize_conflict_strategy(str(payload["conflict_strategy"]))
        if payload.get("ssl_verify") is not None:
            merged["ssl_verify"] = bool(payload["ssl_verify"])
        if payload.get("cli_path") is not None:
            cli_clean = str(payload["cli_path"] or "").strip()
            if len(cli_clean) >= 2 and cli_clean[0] == cli_clean[-1] and cli_clean[0] in ('"', "'"):
                cli_clean = cli_clean[1:-1].strip()
            cli_clean = cli_clean[:512]
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in cli_clean):
                raise ValueError("命令行工具路径包含非法字符")
            merged["cli_path"] = cli_clean

        return merged

    # =========================================================================
    # 15 分钟自动保存后台调度器
    # =========================================================================

    def _effective_interval_seconds(self, cfg: Dict[str, Any]) -> float:
        if self._interval_seconds_override is not None and self._interval_seconds_override > 0:
            return float(self._interval_seconds_override)
        mins = int(cfg.get("auto_commit_interval_minutes") or DEFAULT_AUTO_COMMIT_INTERVAL_MINUTES)
        return float(max(MIN_AUTO_COMMIT_INTERVAL_MINUTES, mins) * 60)

    def _schedule_next_auto_sync(self, cfg: Optional[Dict[str, Any]] = None) -> None:
        eff_cfg = cfg if cfg is not None else self._load_config()
        with self._state_lock:
            if not eff_cfg.get("enabled") or not eff_cfg.get("auto_sync_enabled") or not eff_cfg.get("repo_url"):
                self._next_auto_sync_mono = None
                self._next_auto_sync_wall = ""
                return
            sec = self._effective_interval_seconds(eff_cfg)
            self._next_auto_sync_mono = time.monotonic() + sec
            next_dt = datetime.datetime.now() + datetime.timedelta(seconds=sec)
            self._next_auto_sync_wall = next_dt.strftime("%Y-%m-%d %H:%M:%S")

    def _ensure_worker_started(self) -> None:
        with self._state_lock:
            if self._stop_event.is_set():
                return
            if self._worker_thread is not None and self._worker_thread.is_alive():
                self._wake_event.set()
                return
            self._schedule_next_auto_sync_locked(self._load_config())
            t = threading.Thread(
                target=self._scheduler_loop,
                name="DataOG-VcsAutoSync",
                daemon=True,
            )
            self._worker_thread = t
            t.start()

    def _schedule_next_auto_sync_locked(self, cfg: Dict[str, Any]) -> None:
        if not cfg.get("enabled") or not cfg.get("auto_sync_enabled") or not cfg.get("repo_url"):
            self._next_auto_sync_mono = None
            self._next_auto_sync_wall = ""
            return
        sec = self._effective_interval_seconds(cfg)
        self._next_auto_sync_mono = time.monotonic() + sec
        next_dt = datetime.datetime.now() + datetime.timedelta(seconds=sec)
        self._next_auto_sync_wall = next_dt.strftime("%Y-%m-%d %H:%M:%S")

    def _scheduler_loop(self) -> None:
        cur_thread = threading.current_thread()
        try:
            while not self._stop_event.is_set():
                try:
                    cfg = self._load_config()
                    if not cfg.get("enabled") or not cfg.get("repo_url"):
                        with self._state_lock:
                            # 在锁内二次核对，彻底杜绝停用->立即重新启用时旧线程退出导致调度丢失的竞态
                            cfg_recheck = self._load_config()
                            if not cfg_recheck.get("enabled") or not cfg_recheck.get("repo_url"):
                                self._startup_sync_pending = False
                                self._clear_deferred_locked()
                                self._next_auto_sync_mono = None
                                self._next_auto_sync_wall = ""
                                if self._worker_thread is cur_thread:
                                    self._worker_thread = None
                                return
                            cfg = cfg_recheck

                    st = self._load_state()
                    local_rb_rev = str(st.get("local_rollback_revision") or "").strip()

                    # 本地回退审阅态优先级最高：严格暂停一切后台自动同步与延迟补同步
                    if local_rb_rev:
                        with self._state_lock:
                            self._clear_deferred_locked()
                            self._startup_sync_pending = False
                        self._wake_event.wait(timeout=self._poll_sleep_sec)
                        self._wake_event.clear()
                        continue

                    run_startup = False
                    with self._state_lock:
                        if self._startup_sync_pending:
                            run_startup = True

                    if run_startup:
                        blocking = self._get_blocking_for_auto()
                        if blocking["busy"]:
                            # 保留 _startup_sync_pending，待全部任务空闲+冷却结束由 _on_activity_idle 立即唤醒补跑
                            self._record_deferred(trigger="startup", blocking_info=blocking)
                            self._wake_event.wait(timeout=self._poll_sleep_sec)
                            self._wake_event.clear()
                            continue

                        deferred_mid_sync = False
                        try:
                            res = self.sync_now(trigger="startup")
                            deferred_mid_sync = bool(isinstance(res, dict) and res.get("deferred"))
                        except Exception:
                            pass
                        if deferred_mid_sync:
                            self._wake_event.wait(timeout=self._poll_sleep_sec)
                            self._wake_event.clear()
                            continue
                        with self._state_lock:
                            self._startup_sync_pending = False
                            self._clear_deferred_locked()
                        self._schedule_next_auto_sync()
                        continue

                    if not cfg.get("auto_sync_enabled"):
                        with self._state_lock:
                            self._next_auto_sync_mono = None
                            self._next_auto_sync_wall = ""
                            self._clear_deferred_locked()
                        self._wake_event.wait(timeout=self._poll_sleep_sec)
                        self._wake_event.clear()
                        continue

                    with self._state_lock:
                        deferred_pending = bool(self._deferred_auto_sync)
                        deferred_trig = self._deferred_trigger or "auto"
                        target_mono = self._next_auto_sync_mono
                        if target_mono is None and not deferred_pending:
                            self._schedule_next_auto_sync_locked(cfg)
                            target_mono = self._next_auto_sync_mono

                    now_mono = time.monotonic()
                    due_now = deferred_pending or (target_mono is not None and now_mono >= target_mono)
                    if due_now:
                        trig = deferred_trig if deferred_pending else "auto"
                        blocking = self._get_blocking_for_auto()
                        if blocking["busy"]:
                            # 绝不将 _next_auto_sync_mono 推迟 15 分钟：标记延后，空闲后即刻补同步
                            self._record_deferred(trigger=trig, blocking_info=blocking)
                            self._wake_event.wait(timeout=self._poll_sleep_sec)
                            self._wake_event.clear()
                            continue

                        deferred_mid_sync = False
                        try:
                            res = self.sync_now(trigger=trig)
                            deferred_mid_sync = bool(isinstance(res, dict) and res.get("deferred"))
                        except Exception:
                            pass
                        if deferred_mid_sync:
                            self._wake_event.wait(timeout=self._poll_sleep_sec)
                            self._wake_event.clear()
                            continue
                        with self._state_lock:
                            self._clear_deferred_locked()
                        self._schedule_next_auto_sync()
                        continue

                    wait_s = min(
                        self._poll_sleep_sec,
                        max(0.05, float((target_mono or (now_mono + self._poll_sleep_sec)) - now_mono)),
                    )
                    self._wake_event.wait(timeout=wait_s)
                    self._wake_event.clear()
                except Exception:
                    self._stop_event.wait(timeout=min(5.0, self._poll_sleep_sec))
        finally:
            with self._state_lock:
                if self._worker_thread is cur_thread:
                    self._worker_thread = None

    def close(self) -> None:
        """应用退出时优雅停止后台定时同步线程."""
        self._detach_activity_idle_listener(self.activity_hub)
        self._stop_event.set()
        self._wake_event.set()
        t = self._worker_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=3.0)

    # =========================================================================
    # 状态查询与 Bootstrap 轻量摘要（严禁阻塞或发起网络请求）
    # =========================================================================

    def _resolve_target_workspace_id(self, st: Dict[str, Any]) -> Tuple[str, str]:
        bound_id = str(st.get("bound_workspace_id") or "").strip()
        if bound_id:
            rec = self.store.get_workspace_record(bound_id)
            if rec:
                return rec["workspace_id"], rec["name"]
        active = self.workspace_hub.get_active_workspace_summary()
        return str(active.get("workspace_id") or DEFAULT_WORKSPACE_ID), str(active.get("name") or "默认工作区")

    def _compute_has_local_changes(self, cfg: Dict[str, Any], st: Dict[str, Any]) -> bool:
        if not cfg.get("enabled") or not cfg.get("repo_url"):
            with self._state_lock:
                self._last_has_local_changes = False
            return False
        last_digest = str(st.get("last_synced_digest") or "").strip()
        if not last_digest:
            dirty = not self.workspace_hub.is_workspace_effectively_empty()
            with self._state_lock:
                self._last_has_local_changes = dirty
            return dirty
        ws_id, _ = self._resolve_target_workspace_id(st)
        try:
            cur_digest = self.workspace_hub.compute_workspace_content_digest(
                ws_id,
                include_metadata_cache=bool(cfg.get("include_metadata_cache", True)),
            )
            dirty = cur_digest != last_digest
            with self._state_lock:
                self._last_has_local_changes = dirty
            return dirty
        except Exception:
            return False

    def get_bootstrap_summary(self) -> Dict[str, Any]:
        """供 /api/platform/bootstrap 返回的极速零网络摘要."""
        cfg = self._load_config()
        st = self._load_state()
        provider = str(cfg.get("provider") or "git")
        local_rb_rev = str(st.get("local_rollback_revision") or "").strip()
        with self._state_lock:
            busy = self._busy
            cur_op = self._current_op
            startup_pending = self._startup_sync_pending
            next_mono = self._next_auto_sync_mono
            next_wall = self._next_auto_sync_wall
            cached_dirty = self._last_has_local_changes
            deferred_snap = self._deferred_snapshot_locked(cfg, local_rb_rev)

        if cfg.get("enabled"):
            if self._get_blocking_for_manual()["busy"]:
                has_dirty = cached_dirty
            else:
                has_dirty = self._compute_has_local_changes(cfg, st)
        else:
            has_dirty = False
        if not cfg.get("enabled"):
            status_code = "disabled"
        elif busy:
            status_code = "syncing"
        elif st.get("last_error"):
            status_code = "error"
        elif has_dirty or local_rb_rev:
            status_code = "dirty"
        elif st.get("last_synced_revision"):
            status_code = "synced"
        else:
            status_code = "idle"

        ws_id, ws_name = self._resolve_target_workspace_id(st)
        next_in = (
            max(0, int(round(next_mono - time.monotonic())))
            if next_mono is not None and cfg.get("enabled") and cfg.get("auto_sync_enabled") and not local_rb_rev
            else None
        )
        cur_rev = str(st.get("last_synced_revision") or "")
        return {
            "enabled": bool(cfg.get("enabled")),
            "provider": provider,
            "status": status_code,
            "busy": busy,
            "startup_sync_pending": startup_pending,
            "current_op": cur_op,
            "repo_url": str(cfg.get("repo_url") or ""),
            "branch": str(st.get("effective_branch") or cfg.get("branch") or ""),
            "bundle_name": str(st.get("bundle_name") or ""),
            "bundle_dir": str(st.get("bundle_dir") or ""),
            "tracked_rel_path": str(st.get("tracked_rel_path") or ""),
            "bound_workspace_id": ws_id,
            "bound_workspace_name": ws_name,
            "current_revision": cur_rev,
            "current_short_revision": format_short_revision(cur_rev, provider),
            "local_rollback_revision": local_rb_rev,
            "local_rollback_short_revision": format_short_revision(local_rb_rev, provider) if local_rb_rev else "",
            "has_local_changes": has_dirty or bool(local_rb_rev),
            "auto_sync_enabled": bool(cfg.get("auto_sync_enabled", True)),
            "auto_pull_on_startup": bool(cfg.get("auto_pull_on_startup", True)),
            "auto_commit_interval_minutes": int(
                cfg.get("auto_commit_interval_minutes") or DEFAULT_AUTO_COMMIT_INTERVAL_MINUTES
            ),
            "last_sync_at": str(st.get("last_sync_at") or ""),
            "last_commit_at": str(st.get("last_commit_at") or ""),
            "last_pull_at": str(st.get("last_pull_at") or ""),
            "last_diff_summary": dict(st.get("last_diff_summary") or {}) if isinstance(st.get("last_diff_summary"), dict) else {},
            "next_auto_sync_at": (
                next_wall
                if cfg.get("enabled") and cfg.get("auto_sync_enabled") and not local_rb_rev
                else ""
            ),
            "next_auto_sync_in_sec": next_in,
            "last_error": str(st.get("last_error") or ""),
            **deferred_snap,
            "distribution": self._get_fast_distribution_summary(cfg),
        }

    def get_progress(self) -> Dict[str, Any]:
        """获取当前同步 / 提交 / 回退任务的实时进度快照（零写盘、零网络耗时）."""
        with self._state_lock:
            snap = dict(self._progress)
            snap["steps"] = [dict(s) for s in (self._progress.get("steps") or _default_progress_steps())]
            if isinstance(self._progress.get("diff_summary"), dict):
                snap["diff_summary"] = dict(self._progress["diff_summary"])
            if snap.get("active") and self._progress_started_mono > 0:
                snap["elapsed_ms"] = max(0, int((time.monotonic() - self._progress_started_mono) * 1000))
            return snap

    def _begin_progress(self, op: str, title: str, *, bundle_dir: str = "") -> None:
        steps = _default_progress_steps()
        steps[0]["status"] = "active"
        with self._state_lock:
            self._progress_started_mono = time.monotonic()
            self._progress = {
                "active": True,
                "op": op,
                "title": title,
                "stage": "remote",
                "percent": 8,
                "detail": "正在连接远端仓库...",
                "bundle_dir": bundle_dir,
                "elapsed_ms": 0,
                "steps": steps,
                "diff_summary": None,
            }

    def _update_progress(
        self,
        *,
        stage: Optional[str] = None,
        percent: Optional[int] = None,
        detail: Optional[str] = None,
        step_states: Optional[Dict[str, str]] = None,
        diff_summary: Optional[Dict[str, Any]] = None,
        bundle_dir: Optional[str] = None,
    ) -> None:
        with self._state_lock:
            if stage is not None:
                self._progress["stage"] = stage
            if percent is not None:
                self._progress["percent"] = max(0, min(100, int(percent)))
            if detail is not None:
                self._progress["detail"] = self._redact(detail)
            if bundle_dir is not None:
                self._progress["bundle_dir"] = bundle_dir
            if diff_summary is not None:
                self._progress["diff_summary"] = dict(diff_summary)
            if step_states:
                for step in self._progress.get("steps") or []:
                    if step["id"] in step_states:
                        step["status"] = step_states[step["id"]]
            if self._progress_started_mono > 0:
                self._progress["elapsed_ms"] = max(0, int((time.monotonic() - self._progress_started_mono) * 1000))

    def _finish_progress(self, *, ok: bool = True, detail: str = "") -> None:
        with self._state_lock:
            elapsed = (
                max(0, int((time.monotonic() - self._progress_started_mono) * 1000))
                if self._progress_started_mono > 0
                else 0
            )
            steps = self._progress.get("steps") or _default_progress_steps()
            if ok:
                for step in steps:
                    step["status"] = "done"
                self._progress["stage"] = "finish"
                self._progress["percent"] = 100
            else:
                self._progress["stage"] = "error"
            self._progress["active"] = False
            self._progress["elapsed_ms"] = elapsed
            if detail:
                self._progress["detail"] = self._redact(detail)

    def _reset_progress_idle(self) -> None:
        with self._state_lock:
            self._progress = _idle_progress()
            self._progress_started_mono = 0.0

    def get_status(self, *, include_dirty_check: bool = True) -> Dict[str, Any]:
        cfg = self._load_config()
        st = self._load_state()
        provider = str(cfg.get("provider") or "git")
        tools = detect_vcs_tools(
            custom_git=str(cfg.get("cli_path") or "") if provider == "git" else "",
            custom_svn=str(cfg.get("cli_path") or "") if provider == "svn" else "",
        )
        local_rb_rev = str(st.get("local_rollback_revision") or "").strip()
        with self._state_lock:
            busy = self._busy
            cur_op = self._current_op
            startup_pending = self._startup_sync_pending
            next_mono = self._next_auto_sync_mono
            next_wall = self._next_auto_sync_wall
            cached_dirty = self._last_has_local_changes
            deferred_snap = self._deferred_snapshot_locked(cfg, local_rb_rev)

        dirty_check_skipped_busy = False
        if include_dirty_check and cfg.get("enabled"):
            if self._get_blocking_for_manual()["busy"]:
                has_dirty = cached_dirty
                dirty_check_skipped_busy = True
            else:
                has_dirty = self._compute_has_local_changes(cfg, st)
        else:
            has_dirty = False
        if local_rb_rev:
            has_dirty = True
        ws_id, ws_name = self._resolve_target_workspace_id(st)
        active_ws = self.workspace_hub.get_active_workspace_summary()
        active_id = str(active_ws.get("workspace_id") or DEFAULT_WORKSPACE_ID)

        if not cfg.get("enabled"):
            status_code = "disabled"
        elif busy:
            status_code = "syncing"
        elif st.get("last_error"):
            status_code = "error"
        elif has_dirty or local_rb_rev:
            status_code = "dirty"
        elif st.get("last_synced_revision"):
            status_code = "synced"
        else:
            status_code = "idle"

        next_in = (
            max(0, int(round(next_mono - time.monotonic())))
            if next_mono is not None and cfg.get("enabled") and cfg.get("auto_sync_enabled") and not local_rb_rev
            else None
        )
        cur_rev = str(st.get("last_synced_revision") or "")
        rem_rev = str(st.get("last_remote_revision") or cur_rev)

        return {
            "config": self._public_config(cfg),
            "state": {
                "status": status_code,
                "busy": busy,
                "startup_sync_pending": startup_pending,
                "current_op": cur_op,
                "bound_workspace_id": ws_id,
                "bound_workspace_name": ws_name,
                "active_workspace_id": active_id,
                "active_matches_bound": (ws_id == active_id),
                "tracked_rel_path": str(st.get("tracked_rel_path") or ""),
                "effective_branch": str(st.get("effective_branch") or cfg.get("branch") or ""),
                "bundle_name": str(st.get("bundle_name") or ""),
                "bundle_dir": str(st.get("bundle_dir") or ""),
                "last_diff_summary": dict(st.get("last_diff_summary") or {}) if isinstance(st.get("last_diff_summary"), dict) else {},
                "current_revision": cur_rev,
                "current_short_revision": format_short_revision(cur_rev, provider),
                "remote_revision": rem_rev,
                "remote_short_revision": format_short_revision(rem_rev, provider),
                "local_rollback_revision": local_rb_rev,
                "local_rollback_short_revision": (
                    format_short_revision(local_rb_rev, provider) if local_rb_rev else ""
                ),
                "has_local_changes": has_dirty,
                "dirty_check_skipped_busy": dirty_check_skipped_busy,
                "last_sync_at": str(st.get("last_sync_at") or ""),
                "last_commit_at": str(st.get("last_commit_at") or ""),
                "last_pull_at": str(st.get("last_pull_at") or ""),
                "last_action": str(st.get("last_action") or ""),
                "last_message": str(st.get("last_message") or ""),
                "last_error": str(st.get("last_error") or ""),
                "next_auto_sync_at": (
                    next_wall
                    if cfg.get("enabled") and cfg.get("auto_sync_enabled") and not local_rb_rev
                    else ""
                ),
                "next_auto_sync_in_sec": next_in,
                "discovered_workspaces": list(st.get("discovered_workspaces") or []),
                **deferred_snap,
                "distribution": self._get_fast_distribution_summary(cfg),
            },
            "dirty_check_skipped_busy": dirty_check_skipped_busy,
            "tools": tools,
            "recent_events": self._load_events(),
        }

    # =========================================================================
    # 配置保存、连通性检测与断连清理
    # =========================================================================

    def detect_tool(self, *, provider: str = "git", cli_path: str = "") -> Dict[str, Any]:
        """即时探测指定 Git / SVN 命令行工具路径（兼容可执行文件与 bin 目录）."""
        prov = normalize_provider(provider)
        cli_clean = str(cli_path or "").strip()
        if len(cli_clean) >= 2 and cli_clean[0] == cli_clean[-1] and cli_clean[0] in ('"', "'"):
            cli_clean = cli_clean[1:-1].strip()
        cli_clean = cli_clean[:512]
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in cli_clean):
            raise ValueError("命令行工具路径包含非法字符")
        tools = detect_vcs_tools(
            custom_git=cli_clean if prov == "git" else "",
            custom_svn=cli_clean if prov == "svn" else "",
            force_refresh=True,
        )
        for info in tools.values():
            if isinstance(info, dict) and info.get("message"):
                info["message"] = self._redact(str(info["message"]))
        return {
            "ok": True,
            "provider": prov,
            "tool": tools.get(prov) or {"available": False, "version": "", "message": "未检测到工具"},
            "tools": tools,
        }

    def test_connection(self, draft_payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        merged = self._merge_config_payload(draft_payload or {}, require_repo=True)
        if not merged.get("repo_url"):
            raise ValueError("请先填写 Git 或 SVN 仓库地址")
        with self._activity_category_scope("vcs_sync"):
            backend = self._build_backend(merged)
            res = backend.test_connection()
            res["tools"] = detect_vcs_tools(
                custom_git=str(merged.get("cli_path") or "") if merged["provider"] == "git" else "",
                custom_svn=str(merged.get("cli_path") or "") if merged["provider"] == "svn" else "",
                force_refresh=True,
            )
        return res

    def save_config(
        self,
        payload: Dict[str, Any],
        *,
        sync_immediately: bool = False,
        force: bool = False,
    ) -> Dict[str, Any]:
        with self._sync_lock:
            prev_cfg = self._load_config()
            prev_st = self._load_state()
            eff_enabled = (
                bool(prev_cfg.get("enabled"))
                if payload.get("enabled") is None
                else bool(payload.get("enabled"))
            )
            new_cfg = self._merge_config_payload(payload, require_repo=eff_enabled)

            same_repo_endpoint = (
                prev_cfg.get("provider") == new_cfg.get("provider")
                and prev_cfg.get("repo_url") == new_cfg.get("repo_url")
            )
            # 对比生效分支：兼容 Git 与 SVN（SVN 留空自动由仓库地址推导分支名，避免测试自动回填误判切换）
            prev_svn_def = (
                derive_svn_branch_name(str(prev_cfg.get("repo_url") or ""))
                if prev_cfg.get("provider") == "svn"
                else ""
            )
            new_svn_def = (
                derive_svn_branch_name(str(new_cfg.get("repo_url") or ""))
                if new_cfg.get("provider") == "svn"
                else ""
            )
            prev_eff_branch = str(prev_cfg.get("branch") or prev_st.get("effective_branch") or prev_svn_def or "")
            new_eff_branch = str(
                new_cfg.get("branch")
                or (prev_st.get("effective_branch") if same_repo_endpoint else "")
                or new_svn_def
                or ""
            )
            branch_changed = prev_eff_branch != new_eff_branch

            # 对比生效路径：在同一仓库/分支下固定当前已追踪文件（"" -> tracked_rel_path）或切回自动发现，不重置绑定工作区
            prev_rpath = str(prev_cfg.get("remote_path") or "")
            new_rpath = str(new_cfg.get("remote_path") or "")
            prev_tracked = str(prev_st.get("tracked_rel_path") or "")
            if prev_rpath == new_rpath:
                path_changed = False
            elif same_repo_endpoint and prev_tracked and (
                (not prev_rpath and new_rpath == prev_tracked)
                or (prev_rpath == prev_tracked and not new_rpath)
            ):
                path_changed = False
            else:
                path_changed = True

            repo_changed = (not same_repo_endpoint) or branch_changed or path_changed
            self._save_config_raw(new_cfg)

            if repo_changed:
                st = _default_state()
                self._save_state_raw(st)
            else:
                st = dict(prev_st)
                st["last_error"] = ""
                self._save_state_raw(st)

            if new_cfg.get("enabled") and new_cfg.get("repo_url"):
                if sync_immediately:
                    with self._state_lock:
                        self._startup_sync_pending = False
                if not new_cfg.get("auto_sync_enabled"):
                    self._clear_deferred()
                self._schedule_next_auto_sync(new_cfg)
            else:
                with self._state_lock:
                    self._startup_sync_pending = False
                    self._clear_deferred_locked()
                    self._next_auto_sync_mono = None
                    self._next_auto_sync_wall = ""
                self._wake_event.set()

            self.store.add_log(
                "INFO",
                "版本同步",
                f"已保存 {new_cfg['provider'].upper()} 版本同步配置"
                + (
                    f"（每 {new_cfg['auto_commit_interval_minutes']} 分钟自动保存）"
                    if new_cfg.get("enabled") and new_cfg.get("auto_sync_enabled")
                    else "（未启用自动同步）"
                ),
            )

            sync_result = None
            try:
                if sync_immediately and new_cfg.get("enabled") and new_cfg.get("repo_url"):
                    blocking = self._get_blocking_for_manual() if not force else {"busy": False}
                    if blocking["busy"]:
                        prov = str(new_cfg.get("provider") or "git")
                        if new_cfg.get("auto_sync_enabled"):
                            sync_result = self._make_deferred_sync_result(
                                trigger="auto",
                                blocking=blocking,
                                st=st,
                                provider=prov,
                            )
                            sync_result["message"] = (
                                f"版本同步配置已保存；检测到 {sync_result['blocking_count']} 项运行中任务，"
                                f"已延后立即同步并在任务空闲后自动执行"
                            )
                        else:
                            items = [dict(it) for it in (blocking.get("items") or [])[:5] if isinstance(it, dict)]
                            cnt = int(blocking.get("blocking_count") or len(items) or 1)
                            sync_result = {
                                "ok": True,
                                "action": "deferred_busy",
                                "deferred": True,
                                "changed": False,
                                "workspace_changed": False,
                                "pushed": False,
                                "blocking_count": cnt,
                                "active_tasks": items,
                                "reason": str(blocking.get("reason") or ""),
                                "message": (
                                    f"版本同步配置已保存；当前有 {cnt} 项运行中任务，"
                                    f"本次立即同步已跳过，请待任务完成后手动同步"
                                ),
                            }
                    else:
                        sync_result = self.sync_now(trigger="config_save", force=True)
            finally:
                if new_cfg.get("enabled") and new_cfg.get("repo_url"):
                    self._ensure_worker_started()
                    self._wake_event.set()

        return {
            "status": self.get_status(),
            "sync_result": sync_result,
        }

    def disconnect(self, *, clear_credentials: bool = False, clear_cache: bool = False) -> Dict[str, Any]:
        with self._sync_lock:
            cfg = self._load_config()
            cfg["enabled"] = False
            if clear_credentials:
                cfg["username"] = ""
                cfg["password"] = ""
                cfg["ssh_key_path"] = ""
            self._save_config_raw(cfg)
            st = self._load_state()
            st["last_error"] = ""
            st["last_message"] = "已停用版本同步"
            if clear_cache:
                st = _default_state()
                _rmtree_force(self.vcs_dir)
                os.makedirs(self.vcs_dir, exist_ok=True)
                _apply_hidden_dir_attrs(self.vcs_dir)
                self.store.save_meta(_META_DIST_CACHE_KEY, {})
                self.store.save_meta(_META_DIST_SUMMARY_KEY, {})
            self._save_state_raw(st)
            with self._state_lock:
                self._startup_sync_pending = False
                self._clear_deferred_locked()
                self._last_has_local_changes = False
                self._next_auto_sync_mono = None
                self._next_auto_sync_wall = ""
            self._wake_event.set()
            self._append_event(
                action="disconnect",
                status="ok",
                message="已停用版本同步",
                provider=str(cfg.get("provider") or "git"),
            )
            self.store.add_log("INFO", "版本同步", "已停用 Git / SVN 自动版本同步")
        return self.get_status()

    # =========================================================================
    # 核心同步流：自动发现最新工作区 / 拉取 / 冲突安全合并 / 导出零密钥提交推送
    # =========================================================================

    def _write_workspace_and_manifest_to_worktree(
        self,
        backend: VcsBackendBase,
        *,
        workspace_id: str,
        tracked_rel_path: str,
        include_metadata_cache: bool,
        content_digest: str,
        force_seq: int = 0,
        commit_note: str = "",
        rolled_back_to: str = "",
    ) -> Tuple[List[str], Dict[str, Any]]:
        """将活动/绑定工作区导出为零密钥 .dataog.db 与人类可读 .manifest.json 写入工作副本."""
        raw_bytes, _dl_name = self.workspace_hub.export_workspace_bytes(
            workspace_id,
            include_metadata_cache=include_metadata_cache,
        )
        rec = self.store.get_workspace_record(workspace_id)
        ws_summary = self.workspace_hub.get_active_workspace_summary()
        for item in self.workspace_hub.list_workspaces():
            if item.get("workspace_id") == workspace_id:
                ws_summary = item
                break

        clean_rel = validate_remote_path(tracked_rel_path)
        db_abs = os.path.join(backend.worktree_dir, *clean_rel.split("/"))
        os.makedirs(os.path.dirname(db_abs), exist_ok=True)
        with open(db_abs, "wb") as fh:
            fh.write(raw_bytes)

        manifest_rel = manifest_rel_path_for(clean_rel)
        manifest_abs = os.path.join(backend.worktree_dir, *manifest_rel.split("/"))
        manifest_obj: Dict[str, Any] = {
            "schema": "dataog-vcs-manifest/v1",
            "workspace_format_version": WORKSPACE_FORMAT_VERSION,
            "workspace_name": (rec["name"] if rec else ws_summary.get("name")) or "默认工作区",
            "workspace_description": (rec.get("description") if rec else ws_summary.get("description")) or "",
            "workspace_file": os.path.basename(clean_rel),
            "include_metadata_cache": bool(include_metadata_cache),
            "content_digest": content_digest,
            "size_bytes": len(raw_bytes),
            "stats": ws_summary.get("stats") or {},
            "committed_at": _now_iso(),
            "force_commit_seq": int(force_seq),
        }
        clean_note = (commit_note or "").replace("\x00", "").strip()
        if clean_note:
            manifest_obj["note"] = clean_note[:240]
        if rolled_back_to:
            manifest_obj["rolled_back_to"] = rolled_back_to

        with open(manifest_abs, "w", encoding="utf-8") as fh:
            json.dump(manifest_obj, fh, ensure_ascii=False, indent=2)
            fh.write("\n")

        return [clean_rel, manifest_rel], manifest_obj

    def _write_sharded_bundle_to_worktree(
        self,
        backend: VcsBackendBase,
        *,
        workspace_id: str,
        bundle_name: str,
        bundle_dir: str,
        branch_name: str,
        include_metadata_cache: bool,
        content_digest: str,
        force_seq: int = 0,
        commit_note: str = "",
        rolled_back_to: str = "",
        force_commit: bool = False,
    ) -> Tuple[BundleDiffResult, Dict[str, Any]]:
        """将活动/绑定工作区拆分为分支同名目录多小文件，仅写入发生新增/修改/删除的分片."""
        self.workspace_hub.ensure_default_workspace()
        rec = self.store.get_workspace_record(workspace_id)
        if not rec:
            raise LookupError("未找到要导出的工作区")
        src_path = self.workspace_hub._get_workspace_file_path_for_record(rec)
        if same_filesystem_path(src_path, self.store.workspace_db_path):
            self.store.checkpoint_workspace()
        else:
            _checkpoint_sqlite_quietly(src_path)

        ws_summary = self.workspace_hub.get_active_workspace_summary()
        for item in self.workspace_hub.list_workspaces():
            if item.get("workspace_id") == workspace_id:
                ws_summary = item
                break
        ws_name = str((rec["name"] if rec else ws_summary.get("name")) or "默认工作区")
        ws_desc = str((rec.get("description") if rec else ws_summary.get("description")) or "")
        stats = ws_summary.get("stats") or {}

        with contextlib.closing(_open_readonly_sqlite(src_path)) as sconn:
            all_files, manifest_obj = export_sqlite_conn_to_shards(
                sconn,
                bundle_name=bundle_name,
                branch_name=branch_name,
                include_metadata_cache=include_metadata_cache,
                workspace_name=ws_name,
                workspace_description=ws_desc,
                content_digest=content_digest,
                stats=stats,
                committed_at=_now_iso(),
                force_seq=force_seq,
                commit_note=commit_note,
                rolled_back_to=rolled_back_to,
                extra_workspace_tables=self.store.get_registered_plugin_workspace_specs(),
                extra_meta_keys=list(self.store.get_workspace_meta_keys()),
                extra_private_tables=list(self.store.get_private_table_names()),
                progress_cb=lambda msg, pct: self._update_progress(
                    stage="shard",
                    percent=pct,
                    detail=msg,
                    bundle_dir=bundle_dir,
                    step_states={"remote": "done", "shard": "active"},
                ),
            )

        manifest_filename = f"{bundle_name}{SHARDED_MANIFEST_EXT}"
        manifest_abs = os.path.join(backend.worktree_dir, *bundle_dir.split("/"), manifest_filename)
        if not force_commit and os.path.isfile(manifest_abs):
            try:
                with open(manifest_abs, "rb") as fh:
                    old_manifest_raw = fh.read()
                old_manifest = json.loads(old_manifest_raw.decode("utf-8"))
                if (
                    isinstance(old_manifest, dict)
                    and old_manifest.get("shards") == manifest_obj.get("shards")
                    and bool(old_manifest.get("include_metadata_cache")) == bool(include_metadata_cache)
                    and str(old_manifest.get("content_digest") or "") == str(content_digest or "")
                    and str(old_manifest.get("branch_name") or "") == str(branch_name or "")
                    and str(old_manifest.get("workspace_name") or "") == ws_name
                    and str(old_manifest.get("workspace_description") or "") == ws_desc
                ):
                    all_files[manifest_filename] = old_manifest_raw
            except Exception:
                pass

        diff = diff_and_apply_bundle_to_worktree(
            backend.worktree_dir,
            bundle_dir,
            all_files,
            write_changes=True,
        )
        # 防御性校验：任何在磁盘内容一致但尚未纳入 Git/SVN 版本控制的分片，严禁归入 unchanged，强制提升为 added 一并提交
        untracked_rels = backend.list_untracked_rel_paths(bundle_dir)
        if untracked_rels and diff.unchanged:
            still_unchanged: List[str] = []
            for repo_rel in diff.unchanged:
                if repo_rel in untracked_rels:
                    diff.added.append(repo_rel)
                    full_p = os.path.join(backend.worktree_dir, *repo_rel.split("/"))
                    try:
                        diff.transfer_bytes += os.path.getsize(full_p)
                    except OSError:
                        pass
                else:
                    still_unchanged.append(repo_rel)
            diff.unchanged = still_unchanged
        self._update_progress(
            stage="shard",
            percent=48,
            detail=(
                f"分片比对完成：变动 {len(diff.changed_files) + len(diff.deleted)} / {diff.total_files} 个文件"
                f"（传输 {_format_transfer_bytes(diff.transfer_bytes)}）"
            ),
            bundle_dir=bundle_dir,
            diff_summary=diff.to_summary_dict(),
            step_states={"remote": "done", "shard": "done"},
        )
        return diff, manifest_obj

    def _build_commit_message(
        self,
        *,
        trigger: str,
        workspace_name: str,
        stats: Dict[str, Any],
        custom_message: str = "",
        merged: bool = False,
        branch_name: str = "",
        diff_summary: Optional[Dict[str, Any]] = None,
    ) -> str:
        clean_custom = (custom_message or "").replace("\x00", "").strip()
        if clean_custom:
            return clean_custom[:240]
        prefix = (
            "[Data.O.G Merge]"
            if merged
            else ("[Data.O.G Manual]" if trigger == "manual_commit" else "[Data.O.G Auto]")
        )
        target_label = f"分支「{branch_name}」" if branch_name else f"工作区「{workspace_name}」"
        brief = _format_stats_brief(stats)
        if diff_summary and diff_summary.get("total_files"):
            chg = int(diff_summary.get("changed_count") or 0)
            tot = int(diff_summary.get("total_files") or 0)
            shard_part = f"变动 {chg}/{tot} 分片 · {_format_transfer_bytes(int(diff_summary.get('transfer_bytes') or 0))}"
            inner = f"{shard_part} · {brief}" if brief else shard_part
            return f"{prefix} 同步{target_label} ({inner})"[:240]
        if brief:
            return f"{prefix} 保存{target_label} ({brief})"[:240]
        return f"{prefix} 保存{target_label}"[:240]

    def _set_busy(self, busy: bool, op: str = "") -> None:
        with self._state_lock:
            self._busy = busy
            self._current_op = op if busy else ""

    def sync_now(self, *, trigger: str = "manual", force: bool = False) -> Dict[str, Any]:
        """立即执行一次完整同步：自动发现远端最新工作区 -> 拉取/合并/提交推送."""
        return self._perform_sync(
            trigger=trigger,
            commit_message="",
            force_commit=False,
            force_when_busy=bool(force),
        )

    def force_commit(
        self,
        *,
        message: str = "",
        force: bool = True,
        force_when_busy: bool = False,
    ) -> Dict[str, Any]:
        """手动强制提交：立即导出并提交推送至 Git / SVN，同时重置 15 分钟自动保存倒计时."""
        return self._perform_sync(
            trigger="manual_commit",
            commit_message=(message or "").strip(),
            force_commit=bool(force),
            force_when_busy=bool(force_when_busy),
        )

    def _perform_sync(
        self,
        *,
        trigger: str,
        commit_message: str = "",
        force_commit: bool = False,
        force_when_busy: bool = False,
    ) -> Dict[str, Any]:
        is_manual_trigger = trigger in ("manual", "manual_commit", "config_save")
        if is_manual_trigger:
            self._guard_manual_action(force=force_when_busy)

        with self._activity_category_scope("vcs_sync"), self._sync_lock:
            cfg = self._load_config()
            if not cfg.get("enabled") or not cfg.get("repo_url"):
                raise ValueError("尚未启用 Git / SVN 版本同步，请先完成仓库配置")

            if is_manual_trigger:
                self._guard_manual_action(force=force_when_busy)

            provider = str(cfg.get("provider") or "git")
            op_label = "正在强制提交..." if force_commit else "正在同步工作区..."
            prog_title = (
                "正在强制提交分支分片..."
                if force_commit
                else ("正在定时自动保存..." if trigger == "auto" else "正在同步分支工作区...")
            )
            self._set_busy(True, op_label)
            self._begin_progress("force_commit" if force_commit else trigger, prog_title)
            try:
                res = self._perform_sync_with_retry(
                    cfg=cfg,
                    trigger=trigger,
                    commit_message=commit_message,
                    force_commit=force_commit,
                    retries_left=1,
                )
                is_deferred = bool(isinstance(res, dict) and res.get("deferred"))
                if is_deferred:
                    self._reset_progress_idle()
                else:
                    if not (isinstance(res, dict) and res.get("action") == "paused_local_rollback"):
                        self._clear_deferred()
                    self._schedule_next_auto_sync(cfg)
                    self._finish_progress(ok=True, detail=str(res.get("message") or "同步完成"))
                    with self._state_lock:
                        self._last_has_local_changes = bool(
                            isinstance(res, dict) and res.get("action") == "paused_local_rollback"
                        )
                return res
            except ActiveTasksBlockingError:
                self._reset_progress_idle()
                raise
            except Exception as exc:
                safe_err = self._redact(str(exc or "同步失败"))
                self._finish_progress(ok=False, detail=safe_err)
                st = self._load_state()
                st["last_error"] = safe_err
                st["last_sync_at"] = _now_str()
                st["last_action"] = "error"
                st["last_message"] = safe_err
                self._save_state_raw(st)
                self._append_event(
                    action=trigger,
                    status="error",
                    message=safe_err,
                    provider=provider,
                )
                self.store.add_log("ERROR", "版本同步", f"[{provider.upper()}] {safe_err}")
                raise VcsBackendError(safe_err) from exc
            finally:
                self._set_busy(False, "")

    def _validate_discovered_candidates(
        self,
        backend: VcsBackendBase,
        candidates: List[VcsFileCandidate],
        *,
        include_meta: bool,
    ) -> Tuple[List[Tuple[VcsFileCandidate, bytes, Dict[str, Any]]], List[Tuple[str, str]]]:
        """逐一校验发现的分片清单 (*.dataog.json) 或遗留 .dataog.db 可读性，自动跳过损坏文件并保留脱敏根因."""
        valid: List[Tuple[VcsFileCandidate, bytes, Dict[str, Any]]] = []
        skipped: List[Tuple[str, str]] = []
        extra_ws_tables = self.store.get_registered_plugin_workspace_specs()
        extra_meta_keys = list(self.store.get_workspace_meta_keys())
        extra_private_tables = list(self.store.get_private_table_names())
        for cand in candidates:
            cand_abs = os.path.join(backend.worktree_dir, *cand.rel_path.split("/"))
            if not os.path.isfile(cand_abs):
                continue
            try:
                if cand.bundle_format == "sharded":
                    bundle_abs = (
                        os.path.join(backend.worktree_dir, *cand.bundle_dir.split("/"))
                        if cand.bundle_dir
                        else backend.worktree_dir
                    )
                    files_map, manifest = load_sharded_bundle_from_directory(bundle_abs, cand.file_name)
                    raw_bytes = reconstruct_workspace_bytes_from_shards(
                        files_map,
                        manifest,
                        tmp_dir=self.tmp_dir,
                        extra_workspace_tables=extra_ws_tables,
                        extra_meta_keys=extra_meta_keys,
                        extra_private_tables=extra_private_tables,
                    )
                    insp = self.workspace_hub.inspect_workspace_bytes(
                        filename=f"{cand.bundle_name or 'workspace'}.dataog.db",
                        raw_bytes=raw_bytes,
                        include_metadata_cache=include_meta,
                    )
                else:
                    with open(cand_abs, "rb") as fh:
                        raw_bytes = fh.read()
                    insp = self.workspace_hub.inspect_workspace_bytes(
                        filename=cand.file_name,
                        raw_bytes=raw_bytes,
                        include_metadata_cache=include_meta,
                    )
                valid.append((cand, raw_bytes, insp))
            except Exception as exc:
                reason = self._redact(str(exc or "格式无效"))
                skipped.append((cand.rel_path, reason))
        return valid, skipped

    def _perform_sync_with_retry(
        self,
        *,
        cfg: Dict[str, Any],
        trigger: str,
        commit_message: str,
        force_commit: bool,
        retries_left: int,
    ) -> Dict[str, Any]:
        provider = str(cfg.get("provider") or "git")
        include_meta = bool(cfg.get("include_metadata_cache", True))
        conflict_strategy = str(cfg.get("conflict_strategy") or "merge_newer")
        author_name = str(cfg.get("author_name") or cfg.get("username") or "Data.O.G")
        author_email = str(cfg.get("author_email") or "dataog@local")

        st = self._load_state()
        local_rb_rev = str(st.get("local_rollback_revision") or "").strip()

        # 若当前处于「仅本地版本回退」审阅态：后台定时/启动自动同步严禁静默覆盖远端或冲掉本地回退现场
        if local_rb_rev and not force_commit and trigger in ("auto", "startup"):
            self._clear_deferred()
            short_rb = format_short_revision(local_rb_rev, provider)
            msg = f"本地已回退至 {short_rb}，已暂停自动同步（请确认后点击「立即强制提交」或「立即同步」）"
            st["last_message"] = msg
            st["last_error"] = ""
            self._save_state_raw(st)
            return {
                "action": "paused_local_rollback",
                "changed": False,
                "workspace_changed": False,
                "pushed": False,
                "revision": str(st.get("last_synced_revision") or local_rb_rev),
                "short_revision": short_rb,
                "tracked_rel_path": str(st.get("tracked_rel_path") or ""),
                "message": msg,
            }

        # Phase 1 入口硬门禁（auto / startup）：若存在运行中任务或处于空闲冷却期，立刻优雅延后，零错误污染
        deferred_entry = self._check_auto_defer_gate(
            trigger=trigger,
            force_commit=force_commit,
            st=st,
            provider=provider,
        )
        if deferred_entry is not None:
            return deferred_entry

        self._update_progress(
            stage="remote",
            percent=14,
            detail="正在更新远端分支工作副本...",
            step_states={"remote": "active"},
        )
        backend = self._build_backend(cfg)
        wt_info = backend.ensure_synced_worktree()
        try:
            self._scan_distribution_internal(cfg, worktree_dir=backend.worktree_dir, persist_cache=True)
        except Exception:
            pass
        eff_branch = str(
            wt_info.get("branch")
            or cfg.get("branch")
            or (derive_svn_branch_name(str(cfg.get("repo_url") or "")) if provider == "svn" else "main")
        )
        pinned_legacy_file = _is_explicit_workspace_file(str(cfg.get("remote_path") or ""))
        if not pinned_legacy_file:
            bundle_name, bundle_dir, canonical_manifest_rel = resolve_branch_bundle_layout(
                provider=provider,
                repo_url=str(cfg.get("repo_url") or ""),
                effective_branch=eff_branch,
                remote_path=str(cfg.get("remote_path") or ""),
            )
        else:
            bundle_name, bundle_dir, canonical_manifest_rel = "", "", ""

        self._update_progress(
            stage="remote",
            percent=22,
            detail=f"正在扫描分支「{eff_branch}」工作区快照...",
            bundle_dir=bundle_dir,
            step_states={"remote": "done", "shard": "active"},
        )
        raw_candidates = backend.discover_workspaces()
        valid_entries, skipped_corrupt = self._validate_discovered_candidates(
            backend, raw_candidates, include_meta=include_meta
        )
        if raw_candidates and not valid_entries and not force_commit:
            detail_parts = [f"{rel}: {reason}" for rel, reason in skipped_corrupt[:3] if reason]
            detail_suffix = (
                f"（已跳过 {len(skipped_corrupt)} 个文件；{'; '.join(detail_parts)}）"
                if detail_parts
                else f"（已跳过 {len(skipped_corrupt)} 个文件）"
            )
            raise ValueError(
                f"仓库中发现的工作区文件均已损坏或非有效 Data.O.G 格式{detail_suffix}。"
                f"若因上次提交分片不完整导致，请上传者在本地执行「立即强制提交」自动修复"
            )
        candidates = [entry[0] for entry in valid_entries]
        entry_by_path: Dict[str, Tuple[VcsFileCandidate, bytes, Dict[str, Any]]] = {
            entry[0].rel_path: entry for entry in valid_entries
        }
        discovered_public = [c.to_public_dict() for c in candidates[:20]]
        latest_cand: Optional[VcsFileCandidate] = candidates[0] if candidates else None

        st["discovered_workspaces"] = discovered_public
        st["effective_branch"] = eff_branch
        if not pinned_legacy_file:
            st["bundle_name"] = bundle_name
            st["bundle_dir"] = bundle_dir
        remote_head = str(wt_info.get("remote_revision") or "")
        st["last_remote_revision"] = remote_head

        prev_bound_id = str(st.get("bound_workspace_id") or "").strip()
        prev_bound_exists = bool(prev_bound_id and self.store.get_workspace_record(prev_bound_id))
        prev_rev = str(st.get("last_synced_revision") or "").strip()
        prev_digest = str(st.get("last_synced_digest") or "").strip()
        prev_tracked = str(st.get("tracked_rel_path") or "").strip()
        is_initial_sync = (not prev_rev) or (not prev_bound_exists)

        # 1. 首次与仓库建联：优先匹配同分支分片清单，否则回退仓库最新有效工作区；若远端为空则按分支名分片初始化推送
        if is_initial_sync:
            init_cand = (
                next((c for c in candidates if c.rel_path == canonical_manifest_rel), None)
                if not pinned_legacy_file
                else latest_cand
            ) or latest_cand
            if init_cand is not None:
                # Phase 2 落盘前竞态复核：若远端拉取期间用户启动了新任务，在替换/新建工作区前干净中止并延后
                deferred_pre_init_pull = self._check_auto_defer_gate(
                    trigger=trigger,
                    force_commit=force_commit,
                    st=st,
                    provider=provider,
                )
                if deferred_pre_init_pull is not None:
                    return deferred_pre_init_pull
                _, latest_bytes, latest_insp = entry_by_path[init_cand.rel_path]
                self._update_progress(
                    stage="merge",
                    percent=65,
                    detail=f"已发现工作区「{init_cand.workspace_name or init_cand.file_name}」，正在装载至本地...",
                    step_states={"remote": "done", "shard": "done", "merge": "active"},
                )
                return self._apply_initial_pull(
                    backend=backend,
                    cfg=cfg,
                    st=st,
                    cand=init_cand,
                    remote_bytes=latest_bytes,
                    insp=latest_insp,
                    remote_head=remote_head,
                    trigger=trigger,
                )

            # Phase 2 落盘/导出前竞态复核
            deferred_pre_init_push = self._check_auto_defer_gate(
                trigger=trigger,
                force_commit=force_commit,
                st=st,
                provider=provider,
            )
            if deferred_pre_init_push is not None:
                return deferred_pre_init_push

            # 远端仓库尚无任何工作区：按分支名拆分多小文件初始化推送至仓库
            active_ws = self.workspace_hub.get_active_workspace_summary()
            ws_id = str(active_ws.get("workspace_id") or DEFAULT_WORKSPACE_ID)
            ws_name = str(active_ws.get("name") or "默认工作区")
            cur_digest = self.workspace_hub.compute_workspace_content_digest(
                ws_id, include_metadata_cache=include_meta
            )
            force_seq = int(st.get("force_commit_seq") or 0) + (1 if force_commit else 0)

            diff_summary: Optional[Dict[str, Any]] = None
            if pinned_legacy_file:
                tracked_rel = _derive_new_remote_rel_path(str(cfg.get("remote_path") or ""), ws_name)
                rel_paths, manifest_obj = self._write_workspace_and_manifest_to_worktree(
                    backend,
                    workspace_id=ws_id,
                    tracked_rel_path=tracked_rel,
                    include_metadata_cache=include_meta,
                    content_digest=cur_digest,
                    force_seq=force_seq,
                    commit_note=commit_message,
                )
                del_paths: List[str] = []
            else:
                tracked_rel = canonical_manifest_rel
                diff_res, manifest_obj = self._write_sharded_bundle_to_worktree(
                    backend,
                    workspace_id=ws_id,
                    bundle_name=bundle_name,
                    bundle_dir=bundle_dir,
                    branch_name=eff_branch,
                    include_metadata_cache=include_meta,
                    content_digest=cur_digest,
                    force_seq=force_seq,
                    commit_note=commit_message,
                    force_commit=True,
                )
                rel_paths = diff_res.changed_files
                del_paths = diff_res.deleted
                diff_summary = diff_res.to_summary_dict()

            msg = self._build_commit_message(
                trigger="manual_commit" if force_commit else trigger,
                workspace_name=ws_name,
                stats=manifest_obj.get("stats") or {},
                custom_message=commit_message
                or (
                    f"[Data.O.G Init] 初始化分支「{eff_branch}」工作区"
                    if not pinned_legacy_file
                    else f"[Data.O.G Init] 初始化工作区「{ws_name}」"
                ),
                branch_name="" if pinned_legacy_file else eff_branch,
                diff_summary=diff_summary,
            )
            self._update_progress(
                stage="commit",
                percent=78,
                detail=f"正在向 {provider.upper()} 提交初始化 {len(rel_paths)} 个文件...",
                step_states={"remote": "done", "shard": "done", "merge": "done", "commit": "active"},
            )
            try:
                commit_res = backend.commit_and_push(
                    rel_paths,
                    msg,
                    deleted_paths=del_paths,
                    author_name=author_name,
                    author_email=author_email,
                )
            except VcsPushConflictError:
                if retries_left > 0:
                    return self._perform_sync_with_retry(
                        cfg=cfg,
                        trigger=trigger,
                        commit_message=commit_message,
                        force_commit=force_commit,
                        retries_left=retries_left - 1,
                    )
                raise

            now = _now_str()
            new_rev = str(commit_res.get("revision") or backend.get_head_revision())
            short_r = format_short_revision(new_rev, provider)
            shard_note = (
                f"（{diff_summary['changed_count']} 个分片 · {_format_transfer_bytes(diff_summary['transfer_bytes'])}）"
                if diff_summary
                else ""
            )
            init_summary = f"已初始化推送至 {tracked_rel} ({short_r}){shard_note}"
            st.update(
                {
                    "bound_workspace_id": ws_id,
                    "bound_workspace_name": ws_name,
                    "tracked_rel_path": tracked_rel,
                    "bundle_name": bundle_name,
                    "bundle_dir": bundle_dir,
                    "last_diff_summary": diff_summary or {},
                    "last_synced_revision": new_rev,
                    "last_remote_revision": new_rev,
                    "local_rollback_revision": "",
                    "last_synced_digest": cur_digest,
                    "last_sync_at": now,
                    "last_commit_at": now,
                    "last_action": "initialized",
                    "last_message": init_summary,
                    "last_error": "",
                    "force_commit_seq": force_seq,
                    "discovered_workspaces": [c.to_public_dict() for c in backend.discover_workspaces()[:20]],
                }
            )
            self._save_state_raw(st)
            self._append_event(
                action="init_commit",
                status="ok",
                revision=new_rev,
                message=init_summary,
                provider=provider,
            )
            self.store.add_log("INFO", "版本同步", f"[{provider.upper()}] {init_summary}")
            return {
                "action": "initialized",
                "changed": True,
                "workspace_changed": False,
                "pushed": True,
                "revision": new_rev,
                "short_revision": short_r,
                "tracked_rel_path": tracked_rel,
                "diff_summary": diff_summary,
                "message": init_summary,
                "receipt": {
                    **commit_res,
                    "workspace_name": ws_name,
                    "tracked_rel_path": tracked_rel,
                    "diff_summary": diff_summary,
                    "stats": manifest_obj.get("stats") or {},
                },
            }

        # 2. 已建联后的常规同步 / 自动保存 / 强制提交
        ws_id = prev_bound_id
        ws_rec = self.store.get_workspace_record(ws_id)
        ws_name = str(ws_rec["name"] if ws_rec else (st.get("bound_workspace_name") or "默认工作区"))
        active_id_before = str(
            self.store.get_meta("active_workspace_id", DEFAULT_WORKSPACE_ID) or DEFAULT_WORKSPACE_ID
        )

        # 若非显式锁定旧 .dataog.db 文件，优先严格对齐当前分支同名分片清单
        selected_cand: Optional[VcsFileCandidate] = None
        if pinned_legacy_file:
            selected_cand = latest_cand
        else:
            exact_cand = next((c for c in candidates if c.rel_path == canonical_manifest_rel), None)
            if exact_cand is not None:
                selected_cand = exact_cand
            elif prev_tracked:
                selected_cand = next((c for c in candidates if c.rel_path == prev_tracked), None)

        tracked_rel = (
            selected_cand.rel_path
            if selected_cand is not None
            else (
                _derive_new_remote_rel_path(str(cfg.get("remote_path") or ""), ws_name)
                if pinned_legacy_file
                else canonical_manifest_rel
            )
        )

        # Phase 2 竞态复核（拉取网络耗时后、触碰 SQLite store._lock 计算全库摘要前）
        deferred_pre_digest = self._check_auto_defer_gate(
            trigger=trigger,
            force_commit=force_commit,
            st=st,
            provider=provider,
        )
        if deferred_pre_digest is not None:
            return deferred_pre_digest

        local_digest = self.workspace_hub.compute_workspace_content_digest(
            ws_id, include_metadata_cache=include_meta
        )
        local_dirty = (local_digest != prev_digest) if prev_digest else True

        remote_bytes: Optional[bytes] = None
        remote_insp: Optional[Dict[str, Any]] = None
        remote_rev = ""
        remote_changed = False
        remote_missing = False
        if selected_cand is not None:
            remote_rev = str(selected_cand.commit_revision or remote_head)
            _, remote_bytes, remote_insp = entry_by_path[selected_cand.rel_path]
            if remote_rev != prev_rev or selected_cand.rel_path != prev_tracked:
                remote_changed = True
                # 若远端内容摘要已与本地一致（如仅侧车元信息更新），则不视为内容冲突
                if (
                    remote_insp
                    and remote_insp.get("content_digest") == local_digest
                    and not local_dirty
                    and not local_rb_rev
                ):
                    remote_changed = False
                    if remote_rev:
                        st["last_synced_revision"] = remote_rev
                        st["last_synced_digest"] = local_digest
        else:
            # 远端被外部删除了工作区文件或首次切换到该分支目录：需要发布本地工作区，绝不能误判为 noop
            remote_missing = True

        # 若用户处于「仅本地回退」审阅态且手动点击「立即同步」：拉取远端最新版本以恢复正常同步态
        resume_pull_from_local_rollback = bool(local_rb_rev and not force_commit and remote_bytes)

        # Case A: 远端无变化 & 远端文件存在 & 本地无变化 & 非强制提交 & 非本地回退恢复 -> 零噪声跳过
        if (
            not remote_changed
            and not remote_missing
            and not local_dirty
            and not force_commit
            and not resume_pull_from_local_rollback
        ):
            now = _now_str()
            st.update(
                {
                    "bound_workspace_id": ws_id,
                    "bound_workspace_name": ws_name,
                    "tracked_rel_path": tracked_rel,
                    "local_rollback_revision": "",
                    "last_sync_at": now,
                    "last_action": "noop",
                    "last_message": "工作区已是最新，无待提交更改",
                    "last_error": "",
                }
            )
            self._save_state_raw(st)
            return {
                "action": "noop",
                "changed": False,
                "workspace_changed": False,
                "pushed": False,
                "revision": str(st.get("last_synced_revision") or remote_rev),
                "short_revision": format_short_revision(
                    str(st.get("last_synced_revision") or remote_rev), provider
                ),
                "tracked_rel_path": tracked_rel,
                "message": st["last_message"],
            }

        # Case B: 远端更新 & 本地无未提交改动（或策略 remote_wins / 手动恢复本地回退，且非强制提交）-> 快速拉取覆盖
        if remote_bytes and (
            resume_pull_from_local_rollback
            or (
                remote_changed
                and (
                    (not local_dirty and not force_commit)
                    or (conflict_strategy == "remote_wins" and not force_commit)
                )
            )
        ):
            # Phase 2 落盘前竞态硬门禁：替换本地 SQLite 工作区并关闭温连接前二次复核，严防拉取期间新起任务被打断
            deferred_pre_replace = self._check_auto_defer_gate(
                trigger=trigger,
                force_commit=force_commit,
                st=st,
                provider=provider,
            )
            if deferred_pre_replace is not None:
                return deferred_pre_replace

            self._update_progress(
                stage="merge",
                percent=65,
                detail=f"正在应用远端分支最新快照 ({format_short_revision(remote_rev, provider)})...",
                step_states={"remote": "done", "shard": "done", "merge": "active"},
            )
            # 后台定时自动同步时，若用户正手动切换在其他本地工作区作业，仅静默更新绑定工作区，绝不强行切走用户界面
            should_switch = (trigger != "auto") or (active_id_before == ws_id)
            rep_res = self.workspace_hub.replace_workspace_from_bytes(
                ws_id,
                filename=f"{bundle_name or 'workspace'}.dataog.db" if selected_cand and selected_cand.bundle_format == "sharded" else os.path.basename(tracked_rel),
                raw_bytes=remote_bytes,
                update_meta=True,
                switch_immediately=should_switch,
                log_action="版本同步",
            )
            new_ws = rep_res.get("workspace") or {}
            new_ws_name = str(new_ws.get("name") or ws_name)
            new_digest = self.workspace_hub.compute_workspace_content_digest(
                ws_id, include_metadata_cache=include_meta
            )
            now = _now_str()
            short_r = format_short_revision(remote_rev, provider)
            msg = f"已从 {provider.upper()} 拉取最新工作区（{tracked_rel} · {short_r}）"
            st.update(
                {
                    "bound_workspace_id": ws_id,
                    "bound_workspace_name": new_ws_name,
                    "tracked_rel_path": tracked_rel,
                    "last_synced_revision": remote_rev,
                    "last_remote_revision": remote_rev,
                    "local_rollback_revision": "",
                    "last_synced_digest": new_digest,
                    "last_sync_at": now,
                    "last_pull_at": now,
                    "last_action": "pulled",
                    "last_message": msg,
                    "last_error": "",
                }
            )
            self._save_state_raw(st)
            self._append_event(
                action="pull",
                status="ok",
                revision=remote_rev,
                message=msg,
                provider=provider,
            )
            return {
                "action": "pulled",
                "changed": True,
                "workspace_changed": should_switch,
                "pushed": False,
                "revision": remote_rev,
                "short_revision": short_r,
                "tracked_rel_path": tracked_rel,
                "message": msg,
            }

        # Case C / D: 本地有改动、远端文件缺失或手动强制提交（若远端也同步前进，先做表级智能合并避免冲突）
        merged_from_remote = False
        merge_summary: Optional[Dict[str, Any]] = None
        if remote_changed and remote_bytes and conflict_strategy == "merge_newer" and not local_rb_rev:
            # Phase 2 合并前竞态硬门禁：严防 switch_workspace / execute_merge 持锁或切库打断并发任务
            deferred_pre_merge = self._check_auto_defer_gate(
                trigger=trigger,
                force_commit=force_commit,
                st=st,
                provider=provider,
            )
            if deferred_pre_merge is not None:
                return deferred_pre_merge

            self._update_progress(
                stage="merge",
                percent=55,
                detail="检测到远端同步前进，正在执行表级智能合并...",
                step_states={"remote": "done", "shard": "done", "merge": "active"},
            )
            switched_temp = False
            if active_id_before != ws_id:
                self.workspace_hub.switch_workspace(ws_id)
                switched_temp = (trigger == "auto")
            try:
                merge_res = self.workspace_hub.merge_workspace_from_bytes(
                    filename=f"{bundle_name or 'workspace'}.dataog.db" if selected_cand and selected_cand.bundle_format == "sharded" else os.path.basename(tracked_rel),
                    raw_bytes=remote_bytes,
                    strategy="newer",
                    selected_modules=ALL_MERGE_MODULES,
                )
                merged_from_remote = True
                merge_summary = merge_res.get("summary") or {}
                local_digest = self.workspace_hub.compute_workspace_content_digest(
                    ws_id, include_metadata_cache=include_meta
                )
            finally:
                if switched_temp:
                    try:
                        self.workspace_hub.switch_workspace(active_id_before)
                    except Exception:
                        pass

        # 若仅本地改动待提交且未发生远端合并，写分片/WAL checkpoint 前同样复核一次竞态门禁
        if not merged_from_remote:
            deferred_pre_export = self._check_auto_defer_gate(
                trigger=trigger,
                force_commit=force_commit,
                st=st,
                provider=provider,
            )
            if deferred_pre_export is not None:
                return deferred_pre_export

        force_seq = int(st.get("force_commit_seq") or 0) + (1 if force_commit else 0)
        diff_summary: Optional[Dict[str, Any]] = None
        if pinned_legacy_file:
            target_tracked_rel = tracked_rel
            rel_paths, manifest_obj = self._write_workspace_and_manifest_to_worktree(
                backend,
                workspace_id=ws_id,
                tracked_rel_path=target_tracked_rel,
                include_metadata_cache=include_meta,
                content_digest=local_digest,
                force_seq=force_seq,
                commit_note=commit_message,
                rolled_back_to=local_rb_rev if force_commit and local_rb_rev else "",
            )
            del_paths = []
        else:
            target_tracked_rel = canonical_manifest_rel
            diff_res, manifest_obj = self._write_sharded_bundle_to_worktree(
                backend,
                workspace_id=ws_id,
                bundle_name=bundle_name,
                bundle_dir=bundle_dir,
                branch_name=eff_branch,
                include_metadata_cache=include_meta,
                content_digest=local_digest,
                force_seq=force_seq,
                commit_note=commit_message,
                rolled_back_to=local_rb_rev if force_commit and local_rb_rev else "",
                force_commit=force_commit,
            )
            rel_paths = diff_res.changed_files
            del_paths = diff_res.deleted
            diff_summary = diff_res.to_summary_dict()

            if not rel_paths and not del_paths and not force_commit:
                now = _now_str()
                st.update(
                    {
                        "bound_workspace_id": ws_id,
                        "bound_workspace_name": ws_name,
                        "tracked_rel_path": target_tracked_rel,
                        "bundle_name": bundle_name,
                        "bundle_dir": bundle_dir,
                        "last_diff_summary": diff_summary,
                        "last_synced_digest": local_digest,
                        "last_sync_at": now,
                        "last_action": "noop",
                        "last_message": "工作区分片无实质变化，已跳过提交",
                        "last_error": "",
                    }
                )
                self._save_state_raw(st)
                return {
                    "action": "noop",
                    "changed": False,
                    "workspace_changed": False,
                    "pushed": False,
                    "revision": str(st.get("last_synced_revision") or remote_rev),
                    "short_revision": format_short_revision(
                        str(st.get("last_synced_revision") or remote_rev), provider
                    ),
                    "tracked_rel_path": target_tracked_rel,
                    "diff_summary": diff_summary,
                    "message": st["last_message"],
                }

        ws_name = str(manifest_obj.get("workspace_name") or ws_name)
        eff_msg = self._build_commit_message(
            trigger=trigger,
            workspace_name=ws_name,
            stats=manifest_obj.get("stats") or {},
            custom_message=commit_message,
            merged=merged_from_remote,
            branch_name="" if pinned_legacy_file else eff_branch,
            diff_summary=diff_summary,
        )

        total_tx = len(rel_paths) + len(del_paths)
        tx_bytes_str = _format_transfer_bytes(int(diff_summary["transfer_bytes"])) if diff_summary else ""
        self._update_progress(
            stage="commit",
            percent=78,
            detail=(
                f"正在推送 {total_tx} 个变动分片至 {provider.upper()}（{tx_bytes_str}）..."
                if diff_summary
                else f"正在推送至 {provider.upper()}..."
            ),
            step_states={"remote": "done", "shard": "done", "merge": "done", "commit": "active"},
        )

        try:
            commit_res = backend.commit_and_push(
                rel_paths,
                eff_msg,
                deleted_paths=del_paths,
                author_name=author_name,
                author_email=author_email,
            )
        except VcsPushConflictError:
            if retries_left > 0:
                return self._perform_sync_with_retry(
                    cfg=cfg,
                    trigger=trigger,
                    commit_message=commit_message,
                    force_commit=force_commit,
                    retries_left=retries_left - 1,
                )
            raise

        now = _now_str()
        new_rev = str(commit_res.get("revision") or backend.get_head_revision())
        short_r = format_short_revision(new_rev, provider)
        shard_suffix = (
            f" · 仅提交 {diff_summary['changed_count']}/{diff_summary['total_files']} 分片"
            f" ({_format_transfer_bytes(diff_summary['transfer_bytes'])})"
            if diff_summary
            else ""
        )
        action_name = (
            "merged_and_committed"
            if merged_from_remote
            else ("force_committed" if force_commit else ("restored_remote" if remote_missing else "auto_committed"))
        )
        summary_msg = (
            f"已合并远端更新并提交至 {provider.upper()}（{short_r}{shard_suffix}）"
            if merged_from_remote
            else (
                f"已强制提交至 {provider.upper()}（{short_r}{shard_suffix}）"
                if force_commit
                else (
                    f"远端文件缺失，已重新提交至 {provider.upper()}（{short_r}{shard_suffix}）"
                    if remote_missing
                    else f"已自动保存并提交至 {provider.upper()}（{short_r}{shard_suffix}）"
                )
            )
        )
        st.update(
            {
                "bound_workspace_id": ws_id,
                "bound_workspace_name": ws_name,
                "tracked_rel_path": target_tracked_rel,
                "bundle_name": bundle_name,
                "bundle_dir": bundle_dir,
                "last_diff_summary": diff_summary or {},
                "last_synced_revision": new_rev,
                "last_remote_revision": new_rev,
                "local_rollback_revision": "",
                "last_synced_digest": local_digest,
                "last_sync_at": now,
                "last_commit_at": now,
                "last_pull_at": now if merged_from_remote else st.get("last_pull_at", ""),
                "last_action": action_name,
                "last_message": summary_msg,
                "last_error": "",
                "force_commit_seq": force_seq,
                "discovered_workspaces": [c.to_public_dict() for c in backend.discover_workspaces()[:20]],
            }
        )
        self._save_state_raw(st)
        self._append_event(
            action=action_name,
            status="ok",
            revision=new_rev,
            message=summary_msg,
            provider=provider,
        )
        self.store.add_log("INFO", "版本同步", f"[{provider.upper()}] {summary_msg} · {eff_msg}")
        return {
            "action": action_name,
            "changed": True,
            "workspace_changed": merged_from_remote and (trigger != "auto" or active_id_before == ws_id),
            "pushed": bool(commit_res.get("committed")),
            "revision": new_rev,
            "short_revision": short_r,
            "tracked_rel_path": target_tracked_rel,
            "diff_summary": diff_summary,
            "merge_summary": merge_summary,
            "message": summary_msg,
            "receipt": {
                **commit_res,
                "workspace_name": ws_name,
                "tracked_rel_path": target_tracked_rel,
                "diff_summary": diff_summary,
                "stats": manifest_obj.get("stats") or {},
            },
        }

    def _apply_initial_pull(
        self,
        *,
        backend: VcsBackendBase,
        cfg: Dict[str, Any],
        st: Dict[str, Any],
        cand: VcsFileCandidate,
        remote_bytes: bytes,
        insp: Dict[str, Any],
        remote_head: str,
        trigger: str,
    ) -> Dict[str, Any]:
        provider = str(cfg.get("provider") or "git")
        include_meta = bool(cfg.get("include_metadata_cache", True))
        active_ws = self.workspace_hub.get_active_workspace_summary()
        active_id = str(active_ws.get("workspace_id") or DEFAULT_WORKSPACE_ID)
        active_empty = self.workspace_hub.is_workspace_effectively_empty(active_id)
        local_digest = self.workspace_hub.compute_workspace_content_digest(
            active_id, include_metadata_cache=include_meta
        )

        workspace_changed = True
        if active_empty:
            rep = self.workspace_hub.replace_workspace_from_bytes(
                active_id,
                filename=f"{cand.bundle_name or 'workspace'}.dataog.db" if cand.bundle_format == "sharded" else cand.file_name,
                raw_bytes=remote_bytes,
                update_meta=True,
                switch_immediately=True,
                log_action="版本同步",
            )
            ws_obj = rep.get("workspace") or active_ws
            bound_id = str(ws_obj.get("workspace_id") or active_id)
            bound_name = str(ws_obj.get("name") or insp.get("workspace_name") or "默认工作区")
        elif local_digest == insp.get("content_digest"):
            bound_id = active_id
            bound_name = str(active_ws.get("name") or "默认工作区")
            workspace_changed = False
        else:
            # 本机已有非空且不同的工作区：导入为独立新工作区并切换，确保绝不误覆盖本机原有进度
            imp = self.workspace_hub.import_workspace_as_new(
                filename=f"{cand.bundle_name or 'workspace'}.dataog.db" if cand.bundle_format == "sharded" else cand.file_name,
                raw_bytes=remote_bytes,
                name=insp.get("workspace_name") or cand.workspace_name or "",
                description=insp.get("workspace_description") or cand.workspace_description or "",
                switch_immediately=True,
            )
            ws_obj = imp.get("workspace") or {}
            bound_id = str(ws_obj.get("workspace_id") or active_id)
            bound_name = str(ws_obj.get("name") or "同步工作区")

        synced_rev = str(cand.commit_revision or remote_head)
        synced_digest = self.workspace_hub.compute_workspace_content_digest(
            bound_id, include_metadata_cache=include_meta
        )
        now = _now_str()
        short_r = format_short_revision(synced_rev, provider)
        msg = f"已自动发现并加载最新工作区「{bound_name}」（{cand.rel_path} · {short_r}）"
        st.update(
            {
                "bound_workspace_id": bound_id,
                "bound_workspace_name": bound_name,
                "tracked_rel_path": cand.rel_path,
                "bundle_name": cand.bundle_name or st.get("bundle_name") or "",
                "bundle_dir": cand.bundle_dir or st.get("bundle_dir") or "",
                "last_synced_revision": synced_rev,
                "last_remote_revision": synced_rev,
                "local_rollback_revision": "",
                "last_synced_digest": synced_digest,
                "last_sync_at": now,
                "last_pull_at": now,
                "last_action": "pulled",
                "last_message": msg,
                "last_error": "",
            }
        )
        self._save_state_raw(st)
        self._append_event(
            action="discover_pull" if trigger != "startup" else "startup_pull",
            status="ok",
            revision=synced_rev,
            message=msg,
            provider=provider,
        )
        self.store.add_log("INFO", "版本同步", f"[{provider.upper()}] {msg}")
        return {
            "action": "pulled",
            "changed": True,
            "workspace_changed": workspace_changed,
            "pushed": False,
            "revision": synced_rev,
            "short_revision": short_r,
            "tracked_rel_path": cand.rel_path,
            "bound_workspace_id": bound_id,
            "bound_workspace_name": bound_name,
            "message": msg,
        }

    # =========================================================================
    # 版本历史浏览与手动版本回退
    # =========================================================================

    def list_history(self, *, limit: int = 30, refresh: bool = True) -> Dict[str, Any]:
        with self._activity_category_scope("vcs_sync"), self._sync_lock:
            cfg = self._load_config()
            if not cfg.get("repo_url"):
                return {
                    "revisions": [],
                    "current_revision": "",
                    "local_rollback_revision": "",
                    "local_rollback_short_revision": "",
                    "tracked_rel_path": "",
                    "provider": str(cfg.get("provider") or "git"),
                }
            provider = str(cfg.get("provider") or "git")
            st = self._load_state()
            backend = self._build_backend(cfg)

            if refresh or not os.path.isdir(backend.worktree_dir):
                wt_info = backend.ensure_synced_worktree()
                if wt_info.get("branch"):
                    st["effective_branch"] = str(wt_info["branch"])
                st["last_remote_revision"] = str(wt_info.get("remote_revision") or "")
                cands = backend.discover_workspaces()
                st["discovered_workspaces"] = [c.to_public_dict() for c in cands[:20]]
                if not st.get("tracked_rel_path") and cands:
                    st["tracked_rel_path"] = cands[0].rel_path
                self._save_state_raw(st)

            tracked_rel = str(st.get("tracked_rel_path") or "").strip()
            if not tracked_rel:
                cands = backend.discover_workspaces()
                if cands:
                    tracked_rel = cands[0].rel_path

            local_rb_rev = str(st.get("local_rollback_revision") or "").strip()
            synced_rev = str(st.get("last_synced_revision") or "").strip()
            effective_cur_rev = local_rb_rev or synced_rev
            raw_revs = backend.list_history(tracked_rel, limit=limit) if tracked_rel else []
            items: List[Dict[str, Any]] = []
            for r in raw_revs:
                r.is_current = bool(
                    effective_cur_rev
                    and (
                        r.revision == effective_cur_rev
                        or (
                            provider == "git"
                            and (
                                r.revision.startswith(effective_cur_rev)
                                or effective_cur_rev.startswith(r.revision)
                            )
                        )
                    )
                )
                items.append(r.to_dict())

            return {
                "provider": provider,
                "tracked_rel_path": tracked_rel,
                "current_revision": effective_cur_rev,
                "current_short_revision": format_short_revision(effective_cur_rev, provider),
                "local_rollback_revision": local_rb_rev,
                "local_rollback_short_revision": (
                    format_short_revision(local_rb_rev, provider) if local_rb_rev else ""
                ),
                "revisions": items,
            }

    def rollback_to_revision(
        self,
        revision: str,
        *,
        push_as_new_commit: bool = True,
        message: str = "",
        force: bool = False,
    ) -> Dict[str, Any]:
        """手动版本回退：精准提取指定历史版本工作区并恢复，支持自动提交推送为新版本以同步团队."""
        self._guard_manual_action(force=force)
        with self._activity_category_scope("vcs_sync"), self._sync_lock:
            cfg = self._load_config()
            if not cfg.get("enabled") or not cfg.get("repo_url"):
                raise ValueError("尚未启用 Git / SVN 版本同步，无法执行版本回退")
            self._guard_manual_action(force=force)

            provider = str(cfg.get("provider") or "git")
            clean_rev = validate_revision(revision, provider)
            short_target = format_short_revision(clean_rev, provider)
            include_meta = bool(cfg.get("include_metadata_cache", True))
            author_name = str(cfg.get("author_name") or cfg.get("username") or "Data.O.G")
            author_email = str(cfg.get("author_email") or "dataog@local")

            self._set_busy(True, f"正在回退至 {short_target}...")
            self._begin_progress("rollback", f"正在回退至版本 {short_target}...")
            local_replaced = False
            try:
                backend = self._build_backend(cfg)
                wt_info = backend.ensure_synced_worktree()
                st = self._load_state()
                eff_branch = str(
                    wt_info.get("branch")
                    or st.get("effective_branch")
                    or cfg.get("branch")
                    or (derive_svn_branch_name(str(cfg.get("repo_url") or "")) if provider == "svn" else "main")
                )
                pinned_legacy_file = _is_explicit_workspace_file(str(cfg.get("remote_path") or ""))
                tracked_rel = str(st.get("tracked_rel_path") or "").strip()
                if not tracked_rel:
                    cands = backend.discover_workspaces()
                    if not cands:
                        raise LookupError("仓库中未找到可回退的工作区文件")
                    tracked_rel = cands[0].rel_path

                self._update_progress(
                    stage="remote",
                    percent=28,
                    detail=f"正在读取历史快照 {short_target}...",
                    step_states={"remote": "done", "shard": "active"},
                )
                if tracked_rel.lower().endswith(SHARDED_MANIFEST_EXT):
                    files_map, _hist_manifest = backend.read_sharded_bundle_at_revision(tracked_rel, clean_rev)
                    hist_bytes = reconstruct_workspace_bytes_from_shards(
                        files_map,
                        _hist_manifest,
                        tmp_dir=self.tmp_dir,
                        extra_workspace_tables=self.store.get_registered_plugin_workspace_specs(),
                        extra_meta_keys=list(self.store.get_workspace_meta_keys()),
                        extra_private_tables=list(self.store.get_private_table_names()),
                    )
                    inspect_fname = f"{st.get('bundle_name') or 'workspace'}.dataog.db"
                else:
                    hist_bytes = backend.read_file_at_revision(tracked_rel, clean_rev)
                    inspect_fname = os.path.basename(tracked_rel)
                if not hist_bytes:
                    raise ValueError(f"历史版本 {short_target} 中未读取到有效工作区文件")

                # 校验历史文件合法性（同时确认零损坏）
                self.workspace_hub.inspect_workspace_bytes(
                    filename=inspect_fname,
                    raw_bytes=hist_bytes,
                    include_metadata_cache=include_meta,
                )

                self._update_progress(
                    stage="merge",
                    percent=52,
                    detail=f"正在恢复历史工作区至本地...",
                    step_states={"remote": "done", "shard": "done", "merge": "active"},
                )
                ws_id, ws_name = self._resolve_target_workspace_id(st)
                rep_res = self.workspace_hub.replace_workspace_from_bytes(
                    ws_id,
                    filename=inspect_fname,
                    raw_bytes=hist_bytes,
                    update_meta=True,
                    switch_immediately=True,
                    log_action="版本回退",
                )
                local_replaced = True
                new_ws = rep_res.get("workspace") or {}
                eff_ws_name = str(new_ws.get("name") or ws_name)
                restored_digest = self.workspace_hub.compute_workspace_content_digest(
                    ws_id, include_metadata_cache=include_meta
                )

                now = _now_str()
                new_head_rev = clean_rev
                pushed = False
                diff_summary: Optional[Dict[str, Any]] = None
                receipt: Dict[str, Any] = {
                    "target_revision": clean_rev,
                    "target_short_revision": short_target,
                    "workspace_name": eff_ws_name,
                    "tracked_rel_path": tracked_rel,
                    "push_as_new_commit": bool(push_as_new_commit),
                }

                if push_as_new_commit:
                    force_seq = int(st.get("force_commit_seq") or 0) + 1
                    commit_msg = (
                        (message or "").replace("\x00", "").strip()[:240]
                        or f"[Data.O.G Rollback] 回退分支「{eff_branch}」至版本 {short_target}"
                    )
                    commit_res: Dict[str, Any] = {}
                    manifest_obj: Dict[str, Any] = {}
                    if not pinned_legacy_file:
                        bundle_name, bundle_dir, tracked_rel = resolve_branch_bundle_layout(
                            provider=provider,
                            repo_url=str(cfg.get("repo_url") or ""),
                            effective_branch=eff_branch,
                            remote_path=str(cfg.get("remote_path") or ""),
                        )
                    else:
                        bundle_name = str(st.get("bundle_name") or "")
                        bundle_dir = str(st.get("bundle_dir") or "")

                    # 若提交回退时远端恰好出现并发推送，自动拉取最新基准并重新提交目标回退快照（最多重试 2 次）
                    for attempt in range(3):
                        if attempt > 0:
                            backend.ensure_synced_worktree()
                        if pinned_legacy_file:
                            rel_paths, manifest_obj = self._write_workspace_and_manifest_to_worktree(
                                backend,
                                workspace_id=ws_id,
                                tracked_rel_path=tracked_rel,
                                include_metadata_cache=include_meta,
                                content_digest=restored_digest,
                                force_seq=force_seq,
                                commit_note=commit_msg,
                                rolled_back_to=clean_rev,
                            )
                            del_paths: List[str] = []
                        else:
                            diff_res, manifest_obj = self._write_sharded_bundle_to_worktree(
                                backend,
                                workspace_id=ws_id,
                                bundle_name=bundle_name,
                                bundle_dir=bundle_dir,
                                branch_name=eff_branch,
                                include_metadata_cache=include_meta,
                                content_digest=restored_digest,
                                force_seq=force_seq,
                                commit_note=commit_msg,
                                rolled_back_to=clean_rev,
                                force_commit=True,
                            )
                            rel_paths = diff_res.changed_files
                            del_paths = diff_res.deleted
                            diff_summary = diff_res.to_summary_dict()

                        self._update_progress(
                            stage="commit",
                            percent=82,
                            detail=f"正在向 {provider.upper()} 提交回退快照...",
                            step_states={"remote": "done", "shard": "done", "merge": "done", "commit": "active"},
                        )
                        try:
                            commit_res = backend.commit_and_push(
                                rel_paths,
                                commit_msg,
                                deleted_paths=del_paths,
                                author_name=author_name,
                                author_email=author_email,
                            )
                            break
                        except VcsPushConflictError:
                            if attempt >= 2:
                                raise
                    new_head_rev = str(commit_res.get("revision") or backend.get_head_revision())
                    pushed = bool(commit_res.get("committed"))
                    st["last_synced_revision"] = new_head_rev
                    st["last_remote_revision"] = new_head_rev
                    st["local_rollback_revision"] = ""
                    st["last_synced_digest"] = restored_digest
                    st["last_commit_at"] = now
                    st["force_commit_seq"] = force_seq
                    st["bundle_name"] = bundle_name
                    st["bundle_dir"] = bundle_dir
                    if diff_summary:
                        st["last_diff_summary"] = diff_summary
                    receipt.update(
                        {
                            "revision": new_head_rev,
                            "short_revision": format_short_revision(new_head_rev, provider),
                            "message": commit_msg,
                            "committed_at": now,
                            "diff_summary": diff_summary,
                            "stats": manifest_obj.get("stats") or {},
                        }
                    )
                    summary_msg = (
                        f"已回退至 {short_target} 并提交为新版本 {format_short_revision(new_head_rev, provider)}"
                    )
                else:
                    # 仅回退本地工作区：记录本地回退锚点并暂停后台自动同步，防止 15 分钟后误覆盖远端或冲掉本地审阅现场
                    st["local_rollback_revision"] = clean_rev
                    receipt.update(
                        {
                            "revision": clean_rev,
                            "short_revision": short_target,
                            "message": f"仅本地恢复至版本 {short_target}（已暂停自动同步，未推送至远端）",
                            "committed_at": now,
                            "stats": new_ws.get("stats") or {},
                        }
                    )
                    summary_msg = f"已将本地工作区回退至版本 {short_target}（已暂停自动同步，确认后可强制提交）"

                st.update(
                    {
                        "bound_workspace_id": ws_id,
                        "bound_workspace_name": eff_ws_name,
                        "tracked_rel_path": tracked_rel,
                        "last_sync_at": now,
                        "last_action": "rollback",
                        "last_message": summary_msg,
                        "last_error": "",
                    }
                )
                self._save_state_raw(st)
                self._clear_deferred()
                with self._state_lock:
                    self._last_has_local_changes = not bool(push_as_new_commit)
                self._schedule_next_auto_sync(cfg)
                self._append_event(
                    action="rollback",
                    status="ok",
                    revision=new_head_rev,
                    message=summary_msg,
                    provider=provider,
                )
                self.store.add_log("INFO", "版本回退", f"[{provider.upper()}] {summary_msg}")
                self._finish_progress(ok=True, detail=summary_msg)
                return {
                    "action": "rollback",
                    "workspace_changed": True,
                    "pushed": pushed,
                    "target_revision": clean_rev,
                    "target_short_revision": short_target,
                    "revision": new_head_rev,
                    "short_revision": format_short_revision(new_head_rev, provider),
                    "diff_summary": diff_summary,
                    "receipt": receipt,
                    "message": summary_msg,
                }
            except ActiveTasksBlockingError:
                self._reset_progress_idle()
                raise
            except Exception as exc:
                safe_err = self._redact(str(exc or "版本回退失败"))
                self._finish_progress(ok=False, detail=safe_err)
                st = self._load_state()
                if local_replaced and push_as_new_commit:
                    # 本地已完成回退但推送失败：挂起自动同步避免下次定时同步冲掉已回退的本地工作区
                    st["local_rollback_revision"] = clean_rev
                st["last_error"] = safe_err
                st["last_action"] = "rollback_error"
                st["last_message"] = safe_err
                self._save_state_raw(st)
                self._append_event(
                    action="rollback",
                    status="error",
                    message=safe_err,
                    provider=provider,
                )
                self.store.add_log("ERROR", "版本回退", f"[{provider.upper()}] {safe_err}")
                raise VcsBackendError(safe_err) from exc
            finally:
                self._set_busy(False, "")

    # =========================================================================
    # 团队软件更新与插件分发中枢 (_dataog_dist/ 双轨扫描、推送、安装、忽略与下架)
    # =========================================================================

    def _empty_dist_summary(self) -> Dict[str, Any]:
        return {
            "pending_count": 0,
            "pending_updates": 0,
            "pending_plugins": 0,
            "ignored_count": 0,
            "installed_count": 0,
            "incompatible_count": 0,
            "total_count": 0,
            "invalid_count": 0,
            "last_checked_at": "",
            "pending_items": [],
        }

    def _load_dist_preferences(self) -> Dict[str, Any]:
        return normalize_dist_preferences(self.store.get_meta(_META_DIST_PREFS_KEY, None))

    def _save_dist_preferences(self, prefs: Dict[str, Any]) -> None:
        self.store.save_meta(_META_DIST_PREFS_KEY, normalize_dist_preferences(prefs))

    def _get_verifier_pubkey(self) -> Optional[bytes]:
        if self.update_hub is not None and getattr(self.update_hub, "verifier_pubkey", None) is not None:
            return getattr(self.update_hub, "verifier_pubkey")
        if self.plugin_hub is not None and getattr(self.plugin_hub, "verifier_pubkey", None) is not None:
            return getattr(self.plugin_hub, "verifier_pubkey")
        return None

    def _get_runtime_versions(self) -> Tuple[str, str]:
        base_ver = str(getattr(self.update_hub, "base_version", "") or "5.5.1")
        running_ver = str(
            getattr(self.update_hub, "running_version", "")
            or getattr(self.plugin_hub, "platform_version", "")
            or base_ver
        )
        return base_ver, running_ver

    def _scan_distribution_internal(
        self,
        cfg: Dict[str, Any],
        *,
        worktree_dir: str = "",
        persist_cache: bool = False,
    ) -> Dict[str, Any]:
        enabled = bool(cfg.get("enabled") and cfg.get("repo_url"))
        provider = str(cfg.get("provider") or "git")
        eff_wt = worktree_dir
        if not eff_wt and enabled:
            try:
                eff_wt = self._worktree_dir_for(provider, str(cfg.get("repo_url") or ""))
            except Exception:
                eff_wt = ""
        old_cache = self.store.get_meta(_META_DIST_CACHE_KEY, {})
        if not isinstance(old_cache, dict):
            old_cache = {}
        prefs = self._load_dist_preferences()

        payload, new_cache = scan_worktree_distribution(
            worktree_dir=eff_wt if enabled else "",
            remote_path=str(cfg.get("remote_path") or ""),
            update_hub=self.update_hub,
            plugin_hub=self.plugin_hub,
            scan_cache=old_cache,
            preferences=prefs,
            repo_enabled=enabled,
            provider=provider,
        )
        # 严格脱敏任何失败原因字段
        for inv in payload.get("invalid_items") or []:
            if isinstance(inv, dict) and inv.get("reason"):
                inv["reason"] = self._redact(str(inv["reason"]))
        if persist_cache or new_cache != old_cache:
            try:
                self.store.save_meta(_META_DIST_CACHE_KEY, new_cache)
                self.store.save_meta(_META_DIST_SUMMARY_KEY, payload.get("summary") or self._empty_dist_summary())
            except Exception:
                pass
        return payload

    def _get_fast_distribution_summary(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        if not cfg.get("enabled") or not cfg.get("repo_url"):
            return self._empty_dist_summary()
        if self.update_hub is None and self.plugin_hub is None:
            return self._empty_dist_summary()
        try:
            payload = self._scan_distribution_internal(cfg, persist_cache=False)
            return dict(payload.get("summary") or self._empty_dist_summary())
        except Exception:
            cached = self.store.get_meta(_META_DIST_SUMMARY_KEY, None)
            return dict(cached) if isinstance(cached, dict) else self._empty_dist_summary()

    def get_distribution(self, *, refresh: bool = False) -> Dict[str, Any]:
        """获取团队分发清单（refresh=True 时先拉取远端 SVN/Git 最新提交再扫描）."""
        cfg = self._load_config()
        if refresh and cfg.get("enabled") and cfg.get("repo_url"):
            with self._activity_category_scope("vcs_sync"), self._sync_lock:
                cfg = self._load_config()
                if cfg.get("enabled") and cfg.get("repo_url"):
                    backend = self._build_backend(cfg)
                    wt_info = backend.ensure_synced_worktree()
                    st = self._load_state()
                    if wt_info.get("remote_revision"):
                        st["last_remote_revision"] = str(wt_info["remote_revision"])
                        self._save_state_raw(st)
                    return self._scan_distribution_internal(
                        cfg,
                        worktree_dir=backend.worktree_dir,
                        persist_cache=True,
                    )
        return self._scan_distribution_internal(cfg, persist_cache=False)

    @staticmethod
    def _same_update_major_series(item_a: Dict[str, Any], item_b: Dict[str, Any]) -> bool:
        try:
            return update_bootstrap.format_series(str(item_a.get("version") or "")) == update_bootstrap.format_series(
                str(item_b.get("version") or "")
            )
        except ValueError:
            return str(item_a.get("series") or "") == str(item_b.get("series") or "")

    def inspect_distribution_upload(self, raw_bytes: bytes, filename: str = "") -> Dict[str, Any]:
        """验签并预检待推送至团队仓库的更新包或插件包，返回是否会替换现有同大版本系列/同插件包."""
        base_ver, running_ver = self._get_runtime_versions()
        info = inspect_distribution_package_bytes(
            raw_bytes,
            filename,
            base_version=base_ver,
            running_version=running_ver,
            verifier_pubkey=self._get_verifier_pubkey(),
        )
        cfg = self._load_config()
        existing_matches: List[Dict[str, Any]] = []
        if cfg.get("enabled") and cfg.get("repo_url"):
            try:
                cur_dist = self._scan_distribution_internal(cfg, persist_cache=False)
                for item in cur_dist.get("all_items") or []:
                    if item["kind"] != info["kind"]:
                        continue
                    same_group = (
                        self._same_update_major_series(item, info)
                        if info["kind"] == "update"
                        else item.get("target_id") == info.get("target_id")
                    )
                    if same_group:
                        existing_matches.append(
                            {
                                "rel_path": item["rel_path"],
                                "version": item["version"],
                                "name": item["name"],
                                "size_bytes": item["size_bytes"],
                            }
                        )
            except Exception:
                pass
        return {
            "ok": True,
            **info,
            "existing_matches": existing_matches,
        }

    def publish_distribution_package(
        self,
        raw_bytes: bytes,
        filename: str = "",
        *,
        note: str = "",
        replace_existing: bool = True,
        commit_message: str = "",
    ) -> Dict[str, Any]:
        """验签后将增量更新包或应用插件推送至 SVN/Git 团队分发目录 `_dataog_dist/`."""
        with self._activity_category_scope("vcs_sync"), self._sync_lock:
            cfg = self._load_config()
            if not cfg.get("enabled") or not cfg.get("repo_url"):
                raise ValueError("尚未启用 Git / SVN 版本同步，请先在「同步与配置」中绑定仓库")

            provider = str(cfg.get("provider") or "git")
            author_name = str(cfg.get("author_name") or cfg.get("username") or "Data.O.G")
            author_email = str(cfg.get("author_email") or "dataog@local")
            base_ver, running_ver = self._get_runtime_versions()
            info = inspect_distribution_package_bytes(
                raw_bytes,
                filename,
                base_version=base_ver,
                running_version=running_ver,
                verifier_pubkey=self._get_verifier_pubkey(),
            )

            kind = str(info["kind"])
            target_id = str(info["target_id"])
            version = str(info["version"])
            target_rel = canonical_dist_rel_path(kind, target_id, version, filename)
            clean_note = (note or "").replace("\x00", "").strip()[:240]
            eff_msg = (
                (commit_message or "").replace("\x00", "").strip()[:240]
                or (
                    f"[Data.O.G Dist] 推送系统增量更新 v{version}"
                    if kind == "update"
                    else f"[Data.O.G Dist] 推送应用插件「{info['name']}」v{version}"
                )
            )

            self._set_busy(True, f"正在推送 {info['name']} 至 {provider.upper()}...")
            try:
                backend = self._build_backend(cfg)
                commit_res: Dict[str, Any] = {}
                replaced_paths: List[str] = []
                for attempt in range(3):
                    backend.ensure_synced_worktree()
                    replaced_paths = []
                    if replace_existing:
                        pre_dist = self._scan_distribution_internal(
                            cfg,
                            worktree_dir=backend.worktree_dir,
                            persist_cache=False,
                        )
                        for item in pre_dist.get("all_items") or []:
                            if item["kind"] != kind or item["rel_path"] == target_rel:
                                continue
                            # 仅替换默认根 _dataog_dist 内的同大版本系列/同插件旧包
                            if not str(item["rel_path"]).startswith(f"{DIST_DIR_NAME}/"):
                                continue
                            same_group = (
                                self._same_update_major_series(item, info)
                                if kind == "update"
                                else item.get("target_id") == target_id
                            )
                            if same_group:
                                replaced_paths.append(item["rel_path"])

                    target_abs = os.path.join(backend.worktree_dir, *target_rel.split("/"))
                    os.makedirs(os.path.dirname(target_abs), exist_ok=True)
                    clear_readonly_attr(target_abs)
                    with open(target_abs, "wb") as fh:
                        fh.write(raw_bytes)

                    catalog_entry = {
                        "kind": kind,
                        "target_id": target_id,
                        "plugin_id": info.get("plugin_id") or "",
                        "name": info["name"],
                        "version": version,
                        "series": info.get("series") or "",
                        "min_base_version": info.get("min_base_version") or "",
                        "min_platform_version": info.get("min_platform_version") or "",
                        "max_platform_version": info.get("max_platform_version") or "",
                        "sha256": info["sha256"],
                        "size_bytes": len(raw_bytes),
                        "release_note": clean_note or info.get("notes") or info.get("summary") or "",
                        "published_by": author_name,
                        "published_at": _now_str(),
                    }
                    catalog_rel = write_catalog_json(
                        backend.worktree_dir,
                        upsert_entries={target_rel: catalog_entry},
                        remove_rel_paths=replaced_paths,
                    )
                    try:
                        commit_res = backend.commit_and_push(
                            [target_rel, catalog_rel],
                            eff_msg,
                            deleted_paths=replaced_paths,
                            author_name=author_name,
                            author_email=author_email,
                        )
                        break
                    except VcsPushConflictError:
                        if attempt >= 2:
                            raise

                new_rev = str(commit_res.get("revision") or backend.get_head_revision())
                short_r = format_short_revision(new_rev, provider)
                dist_payload = self._scan_distribution_internal(
                    cfg,
                    worktree_dir=backend.worktree_dir,
                    persist_cache=True,
                )
                label = f"系统更新 v{version}" if kind == "update" else f"应用插件「{info['name']}」v{version}"
                rep_note = f"（替换 {len(replaced_paths)} 个旧包）" if replaced_paths else ""
                summary_msg = f"已推送{label}至 {provider.upper()} 团队分发目录 ({short_r}){rep_note}"
                self._append_event(
                    action="dist_publish",
                    status="ok",
                    revision=new_rev,
                    message=summary_msg,
                    provider=provider,
                )
                self.store.add_log("INFO", "团队分发", f"[{provider.upper()}] {summary_msg}")
                return {
                    "ok": True,
                    "published": {
                        **info,
                        "rel_path": target_rel,
                        "release_note": clean_note or info.get("notes") or info.get("summary") or "",
                    },
                    "replaced_paths": replaced_paths,
                    "revision": new_rev,
                    "short_revision": short_r,
                    "message": summary_msg,
                    "distribution": dist_payload,
                }
            except Exception as exc:
                safe_err = self._redact(str(exc or "推送团队分发包失败"))
                self._append_event(
                    action="dist_publish",
                    status="error",
                    message=safe_err,
                    provider=provider,
                )
                self.store.add_log("ERROR", "团队分发", f"[{provider.upper()}] {safe_err}")
                raise VcsBackendError(safe_err) from exc
            finally:
                self._set_busy(False, "")

    def remove_distribution_item(
        self,
        rel_path: str,
        *,
        commit_message: str = "",
    ) -> Dict[str, Any]:
        """从 SVN / Git 仓库 `_dataog_dist/` 下架并删除指定分发包."""
        ok_rel, clean_rel = is_valid_dist_rel_path(rel_path, allow_catalog=False)
        if not ok_rel or not clean_rel:
            raise ValueError("仅允许移除 _dataog_dist/ 目录内的分发包文件")

        with self._activity_category_scope("vcs_sync"), self._sync_lock:
            cfg = self._load_config()
            if not cfg.get("enabled") or not cfg.get("repo_url"):
                raise ValueError("尚未启用 Git / SVN 版本同步")

            provider = str(cfg.get("provider") or "git")
            author_name = str(cfg.get("author_name") or cfg.get("username") or "Data.O.G")
            author_email = str(cfg.get("author_email") or "dataog@local")
            fname = os.path.basename(clean_rel)
            eff_msg = (
                (commit_message or "").replace("\x00", "").strip()[:240]
                or f"[Data.O.G Dist] 下架分发包 {fname}"
            )

            self._set_busy(True, f"正在移除 {fname}...")
            try:
                backend = self._build_backend(cfg)
                commit_res: Dict[str, Any] = {}
                for attempt in range(3):
                    backend.ensure_synced_worktree()
                    real_wt = os.path.realpath(backend.worktree_dir)
                    target_abs = os.path.realpath(os.path.join(real_wt, *clean_rel.split("/")))
                    if not os.path.normcase(target_abs).startswith(
                        os.path.normcase(real_wt) + os.path.normcase(os.sep)
                    ):
                        raise ValueError("分发包路径越界")
                    if not os.path.isfile(target_abs):
                        raise LookupError(f"仓库中未找到分发包: {fname}")

                    parts = clean_rel.split("/")
                    dist_idx = parts.index(DIST_DIR_NAME)
                    dist_root_rel = "/".join(parts[: dist_idx + 1])
                    cat_abs = os.path.join(backend.worktree_dir, *dist_root_rel.split("/"), DIST_CATALOG_FILENAME)
                    rel_to_commit: List[str] = []
                    if os.path.isfile(cat_abs):
                        cat_rel = write_catalog_json(
                            backend.worktree_dir,
                            remove_rel_paths=[clean_rel],
                            dist_rel_root=dist_root_rel,
                        )
                        rel_to_commit.append(cat_rel)

                    try:
                        commit_res = backend.commit_and_push(
                            rel_to_commit,
                            eff_msg,
                            deleted_paths=[clean_rel],
                            author_name=author_name,
                            author_email=author_email,
                        )
                        break
                    except VcsPushConflictError:
                        if attempt >= 2:
                            raise

                new_rev = str(commit_res.get("revision") or backend.get_head_revision())
                short_r = format_short_revision(new_rev, provider)
                dist_payload = self._scan_distribution_internal(
                    cfg,
                    worktree_dir=backend.worktree_dir,
                    persist_cache=True,
                )
                summary_msg = f"已从 {provider.upper()} 仓库下架分发包 {fname} ({short_r})"
                self._append_event(
                    action="dist_remove",
                    status="ok",
                    revision=new_rev,
                    message=summary_msg,
                    provider=provider,
                )
                self.store.add_log("INFO", "团队分发", f"[{provider.upper()}] {summary_msg}")
                return {
                    "ok": True,
                    "removed_rel_path": clean_rel,
                    "revision": new_rev,
                    "short_revision": short_r,
                    "message": summary_msg,
                    "distribution": dist_payload,
                }
            except LookupError:
                raise
            except Exception as exc:
                safe_err = self._redact(str(exc or "下架分发包失败"))
                self._append_event(
                    action="dist_remove",
                    status="error",
                    message=safe_err,
                    provider=provider,
                )
                self.store.add_log("ERROR", "团队分发", f"[{provider.upper()}] {safe_err}")
                raise VcsBackendError(safe_err) from exc
            finally:
                self._set_busy(False, "")

    def install_distribution_items(self, items: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        """从已同步的本地 SVN / Git 工作副本安全验签并安装选定的团队更新包/插件包."""
        if not items:
            raise ValueError("请至少选择一项要安装的更新或插件")
        if len(items) > 20:
            raise ValueError("单次最多批量安装 20 个分发包")

        with self._activity_category_scope("vcs_sync"), self._sync_lock:
            cfg = self._load_config()
            if not cfg.get("enabled") or not cfg.get("repo_url"):
                raise ValueError("尚未启用 Git / SVN 版本同步")

            provider = str(cfg.get("provider") or "git")
            backend = self._build_backend(cfg)
            if not os.path.isdir(backend.worktree_dir):
                backend.ensure_synced_worktree()

            real_wt = os.path.realpath(backend.worktree_dir)
            norm_wt = os.path.normcase(real_wt)
            norm_sep = os.path.normcase(os.sep)
            base_ver, running_ver = self._get_runtime_versions()
            verifier_pk = self._get_verifier_pubkey()

            prefs = self._load_dist_preferences()
            prefs_changed = False
            results: List[Dict[str, Any]] = []
            any_restart_required = False
            installed_count = 0
            failed_count = 0

            for req in items:
                raw_rel = str((req or {}).get("rel_path") or "").strip()
                exp_sha = str((req or {}).get("sha256") or "").strip().lower()
                ok_rel, clean_rel = is_valid_dist_rel_path(raw_rel, allow_catalog=False)
                if not ok_rel or not clean_rel:
                    failed_count += 1
                    results.append(
                        {
                            "ok": False,
                            "rel_path": raw_rel,
                            "error": "非法的分发包相对路径",
                        }
                    )
                    continue

                full_abs = os.path.realpath(os.path.join(real_wt, *clean_rel.split("/")))
                if not os.path.normcase(full_abs).startswith(norm_wt + norm_sep) or not os.path.isfile(full_abs):
                    failed_count += 1
                    results.append(
                        {
                            "ok": False,
                            "rel_path": clean_rel,
                            "error": "本地同步工作副本中未找到该分发包，请先重新同步",
                        }
                    )
                    continue

                try:
                    fsize = os.path.getsize(full_abs)
                    if fsize <= 0 or fsize > MAX_DIST_PACKAGE_BYTES:
                        raise ValueError("分发包体积不合法或超出安全上限")
                    with open(full_abs, "rb") as fh:
                        raw_bytes = fh.read(MAX_DIST_PACKAGE_BYTES + 1)
                    info = inspect_distribution_package_bytes(
                        raw_bytes,
                        os.path.basename(clean_rel),
                        base_version=base_ver,
                        running_version=running_ver,
                        verifier_pubkey=verifier_pk,
                    )
                    if exp_sha and exp_sha not in (
                        str(info.get("sha256") or "").lower(),
                        str(info.get("file_sha256") or "").lower(),
                    ):
                        raise ValueError("分发包内容已发生变化，请刷新列表后重试")

                    kind = str(info["kind"])
                    ver = str(info["version"])
                    target_id = str(info["target_id"])
                    fname = os.path.basename(clean_rel)

                    if kind == "update":
                        if self.update_hub is None:
                            raise RuntimeError("系统增量更新服务未就绪")
                        inst_res = self.update_hub.install_update_bytes(
                            raw_bytes,
                            fname,
                            source="vcs_dist",
                        )
                    else:
                        if self.plugin_hub is None:
                            raise RuntimeError("应用插件服务未就绪")
                        inst_res = self.plugin_hub.install_plugin_bytes(
                            raw_bytes,
                            fname,
                            source="vcs_dist",
                        )

                    req_restart = bool(inst_res.get("restart_required"))
                    any_restart_required = any_restart_required or req_restart
                    installed_count += 1

                    # 用户主动安装后，自动清理该项曾经的静默规则
                    vkey = make_version_dismiss_key(kind, target_id, ver)
                    if vkey in prefs["dismissed_versions"]:
                        prefs["dismissed_versions"].pop(vkey, None)
                        prefs_changed = True
                    if kind == "plugin" and target_id in prefs["muted_plugins"]:
                        prefs["muted_plugins"].pop(target_id, None)
                        prefs_changed = True

                    results.append(
                        {
                            "ok": True,
                            "kind": kind,
                            "target_id": target_id,
                            "name": info["name"],
                            "version": ver,
                            "rel_path": clean_rel,
                            "restart_required": req_restart,
                            "message": str(inst_res.get("message") or f"{info['name']} 安装就绪"),
                        }
                    )
                    self.store.add_log(
                        "INFO",
                        "团队分发",
                        f"[{provider.upper()}] 已安装团队推送的{'增量更新' if kind == 'update' else '应用插件'} {info['name']} (v{ver})",
                    )
                except Exception as exc:
                    failed_count += 1
                    safe_err = self._redact(str(exc or "安装失败"))
                    results.append(
                        {
                            "ok": False,
                            "rel_path": clean_rel,
                            "error": safe_err,
                        }
                    )
                    self.store.add_log("ERROR", "团队分发", f"[{provider.upper()}] 安装 {os.path.basename(clean_rel)} 失败: {safe_err}")

            if prefs_changed:
                self._save_dist_preferences(prefs)

            dist_payload = self._scan_distribution_internal(
                cfg,
                worktree_dir=backend.worktree_dir,
                persist_cache=True,
            )
            if installed_count and not failed_count:
                msg = (
                    f"已成功安装 {installed_count} 项团队分发内容，重启 Data.O.G 后生效。"
                    if any_restart_required
                    else f"已成功处理 {installed_count} 项团队分发内容。"
                )
            elif installed_count and failed_count:
                msg = f"已完成 {installed_count} 项安装，{failed_count} 项失败（请查看详情）。"
            else:
                first_err = next((r.get("error") for r in results if not r.get("ok")), "安装失败")
                msg = str(first_err or "安装失败")

            return {
                "ok": installed_count > 0,
                "installed_count": installed_count,
                "failed_count": failed_count,
                "restart_required": any_restart_required,
                "results": results,
                "message": msg,
                "distribution": dist_payload,
                "update_summary": self.update_hub.get_bootstrap_summary() if self.update_hub else None,
                "plugin_summary": self.plugin_hub.get_bootstrap_summary() if self.plugin_hub else None,
            }

    def update_distribution_preference(
        self,
        *,
        action: str,
        kind: str = "",
        target_id: str = "",
        version: str = "",
        title: str = "",
        items: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """更新本机私有分发静默偏好（不再提示此版本 / 不再提示此插件 / 恢复提示 / 清空全部忽略）."""
        act = str(action or "").strip().lower()
        if act not in ("dismiss_version", "mute_plugin", "dismiss_batch", "restore", "clear_all"):
            raise ValueError(f"不支持的分发偏好操作: {action!r}")

        with self._sync_lock:
            prefs = self._load_dist_preferences()
            now_s = _now_str()

            def _apply_one(one_act: str, k: str, tid: str, ver: str, lbl: str) -> None:
                norm_k = str(k or "").strip().lower()
                norm_tid = str(tid or ("dataog" if norm_k == "update" else "")).strip().lower()
                if one_act == "dismiss_version":
                    key = make_version_dismiss_key(norm_k, norm_tid, ver)
                    prefs["dismissed_versions"][key] = {
                        "kind": norm_k,
                        "target_id": norm_tid,
                        "version": update_bootstrap.normalize_semver(ver),
                        "title": (lbl or f"{norm_tid} v{ver}").strip()[:120],
                        "dismissed_at": now_s,
                    }
                elif one_act == "mute_plugin":
                    if not norm_tid:
                        raise ValueError("缺少插件标识")
                    prefs["muted_plugins"][norm_tid] = {
                        "plugin_id": norm_tid,
                        "name": (lbl or norm_tid).strip()[:120],
                        "muted_at": now_s,
                    }
                elif one_act == "restore":
                    if ver:
                        try:
                            key = make_version_dismiss_key(norm_k, norm_tid, ver)
                            prefs["dismissed_versions"].pop(key, None)
                        except ValueError:
                            pass
                    if norm_k == "plugin" and norm_tid:
                        prefs["muted_plugins"].pop(norm_tid, None)
                        if not ver:
                            for dk in [
                                x for x in prefs["dismissed_versions"].keys() if x.startswith(f"plugin:{norm_tid}:")
                            ]:
                                prefs["dismissed_versions"].pop(dk, None)
                    elif norm_k == "update" and not ver:
                        for dk in [
                            x for x in prefs["dismissed_versions"].keys() if x.startswith("update:")
                        ]:
                            prefs["dismissed_versions"].pop(dk, None)

            if act == "clear_all":
                prefs = default_dist_preferences()
                msg = "已恢复所有团队分发提醒"
            elif act == "dismiss_batch":
                batch = list(items or ())
                if not batch:
                    raise ValueError("缺少要忽略的分发项")
                for entry in batch:
                    ek = str((entry or {}).get("kind") or "").strip().lower()
                    etid = str((entry or {}).get("target_id") or "").strip()
                    ever = str((entry or {}).get("version") or "").strip()
                    elbl = str((entry or {}).get("title") or "").strip()
                    escope = str((entry or {}).get("scope") or "").strip().lower()
                    if ek == "plugin" and escope == "plugin":
                        _apply_one("mute_plugin", ek, etid, ever, elbl)
                    else:
                        _apply_one("dismiss_version", ek, etid, ever, elbl)
                msg = f"已设置不再提示选定的 {len(batch)} 项内容"
            else:
                _apply_one(act, kind, target_id, version, title)
                msg = (
                    "已恢复提醒"
                    if act == "restore"
                    else ("已设置不再提示此插件" if act == "mute_plugin" else "已设置不再提示此版本")
                )

            self._save_dist_preferences(prefs)
            cfg = self._load_config()
            dist_payload = self._scan_distribution_internal(cfg, persist_cache=True)
            return {
                "ok": True,
                "message": msg,
                "distribution": dist_payload,
            }
