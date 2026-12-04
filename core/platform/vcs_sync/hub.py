"""Data.O.G Git / SVN 团队工作区自动发现、15 分钟自动保存提交与版本回退调度中枢 (VcsSyncHub)."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from core.platform.storage import PlatformStateStore
from core.platform.storage_paths import _apply_hidden_dir_attrs, redact_private_storage_paths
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
from core.platform.workspace_hub import (
    ALL_MERGE_MODULES,
    DEFAULT_WORKSPACE_ID,
    WORKSPACE_FORMAT_VERSION,
    WorkspaceManager,
)

_META_CONFIG_KEY = "vcs_sync_config"
_META_STATE_KEY = "vcs_sync_state"
_META_EVENTS_KEY = "vcs_sync_events"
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
    if stats.get("connections_count"):
        parts.append(f"连接 {stats['connections_count']}")
    return " · ".join(parts)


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
    ) -> None:
        self.store = store
        self.workspace_hub = workspace_hub
        self.vcs_dir = os.path.realpath(os.path.abspath(vcs_dir))
        self.tmp_dir = os.path.realpath(os.path.abspath(tmp_dir))

        self._sync_lock = threading.RLock()
        self._state_lock = threading.Lock()
        self._busy = False
        self._current_op = ""
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        self._startup_sync_pending = False
        self._next_auto_sync_mono: Optional[float] = None
        self._next_auto_sync_wall: str = ""
        # 测试钩子：允许单元测试覆写秒级周期以极速验证自动保存调度
        self._interval_seconds_override: Optional[float] = None
        self._poll_sleep_sec: float = 2.0

        cfg = self._load_config()
        if auto_start and cfg.get("enabled") and cfg.get("repo_url"):
            self._startup_sync_pending = bool(cfg.get("auto_pull_on_startup", True))
            self._ensure_worker_started()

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

        if provider == "git":
            raw_br = payload["branch"] if payload.get("branch") is not None else cur.get("branch", "")
            merged["branch"] = validate_branch(str(raw_br or ""))
        else:
            merged["branch"] = ""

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
                                self._next_auto_sync_mono = None
                                self._next_auto_sync_wall = ""
                                if self._worker_thread is cur_thread:
                                    self._worker_thread = None
                                return
                            cfg = cfg_recheck

                    run_startup = False
                    with self._state_lock:
                        if self._startup_sync_pending:
                            run_startup = True

                    if run_startup:
                        try:
                            self.sync_now(trigger="startup")
                        except Exception:
                            pass
                        finally:
                            with self._state_lock:
                                self._startup_sync_pending = False
                        self._schedule_next_auto_sync()
                        continue

                    if not cfg.get("auto_sync_enabled"):
                        with self._state_lock:
                            self._next_auto_sync_mono = None
                            self._next_auto_sync_wall = ""
                        self._wake_event.wait(timeout=self._poll_sleep_sec)
                        self._wake_event.clear()
                        continue

                    with self._state_lock:
                        target_mono = self._next_auto_sync_mono
                        if target_mono is None:
                            self._schedule_next_auto_sync_locked(cfg)
                            target_mono = self._next_auto_sync_mono

                    now_mono = time.monotonic()
                    if target_mono is not None and now_mono >= target_mono:
                        try:
                            self.sync_now(trigger="auto")
                        except Exception:
                            pass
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
            return False
        last_digest = str(st.get("last_synced_digest") or "").strip()
        if not last_digest:
            return not self.workspace_hub.is_workspace_effectively_empty()
        ws_id, _ = self._resolve_target_workspace_id(st)
        try:
            cur_digest = self.workspace_hub.compute_workspace_content_digest(
                ws_id,
                include_metadata_cache=bool(cfg.get("include_metadata_cache", True)),
            )
            return cur_digest != last_digest
        except Exception:
            return False

    def get_bootstrap_summary(self) -> Dict[str, Any]:
        """供 /api/platform/bootstrap 返回的极速零网络摘要."""
        cfg = self._load_config()
        st = self._load_state()
        provider = str(cfg.get("provider") or "git")
        with self._state_lock:
            busy = self._busy
            cur_op = self._current_op
            startup_pending = self._startup_sync_pending
            next_mono = self._next_auto_sync_mono
            next_wall = self._next_auto_sync_wall

        has_dirty = self._compute_has_local_changes(cfg, st) if cfg.get("enabled") else False
        local_rb_rev = str(st.get("local_rollback_revision") or "").strip()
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
            "next_auto_sync_at": (
                next_wall
                if cfg.get("enabled") and cfg.get("auto_sync_enabled") and not local_rb_rev
                else ""
            ),
            "next_auto_sync_in_sec": next_in,
            "last_error": str(st.get("last_error") or ""),
        }

    def get_status(self, *, include_dirty_check: bool = True) -> Dict[str, Any]:
        cfg = self._load_config()
        st = self._load_state()
        provider = str(cfg.get("provider") or "git")
        tools = detect_vcs_tools(
            custom_git=str(cfg.get("cli_path") or "") if provider == "git" else "",
            custom_svn=str(cfg.get("cli_path") or "") if provider == "svn" else "",
        )
        with self._state_lock:
            busy = self._busy
            cur_op = self._current_op
            startup_pending = self._startup_sync_pending
            next_mono = self._next_auto_sync_mono
            next_wall = self._next_auto_sync_wall

        local_rb_rev = str(st.get("local_rollback_revision") or "").strip()
        has_dirty = (
            self._compute_has_local_changes(cfg, st)
            if (include_dirty_check and cfg.get("enabled"))
            else False
        )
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
                "current_revision": cur_rev,
                "current_short_revision": format_short_revision(cur_rev, provider),
                "remote_revision": rem_rev,
                "remote_short_revision": format_short_revision(rem_rev, provider),
                "local_rollback_revision": local_rb_rev,
                "local_rollback_short_revision": (
                    format_short_revision(local_rb_rev, provider) if local_rb_rev else ""
                ),
                "has_local_changes": has_dirty,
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
            },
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
            # 对比生效分支：避免「测试连接」自动补全默认分支（"" -> "main"）误判为切换仓库而清空同步状态
            prev_eff_branch = str(prev_cfg.get("branch") or prev_st.get("effective_branch") or "")
            new_eff_branch = str(new_cfg.get("branch") or (prev_st.get("effective_branch") if same_repo_endpoint else "") or "")
            branch_changed = (new_cfg.get("provider") == "git") and (prev_eff_branch != new_eff_branch)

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
                self._schedule_next_auto_sync(new_cfg)
            else:
                with self._state_lock:
                    self._startup_sync_pending = False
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
                    sync_result = self.sync_now(trigger="config_save")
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
            self._save_state_raw(st)
            with self._state_lock:
                self._startup_sync_pending = False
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

    def _build_commit_message(
        self,
        *,
        trigger: str,
        workspace_name: str,
        stats: Dict[str, Any],
        custom_message: str = "",
        merged: bool = False,
    ) -> str:
        clean_custom = (custom_message or "").replace("\x00", "").strip()
        if clean_custom:
            return clean_custom[:240]
        prefix = (
            "[Data.O.G Merge]"
            if merged
            else ("[Data.O.G Manual]" if trigger == "manual_commit" else "[Data.O.G Auto]")
        )
        brief = _format_stats_brief(stats)
        if brief:
            return f"{prefix} 保存工作区「{workspace_name}」({brief})"
        return f"{prefix} 保存工作区「{workspace_name}」"

    def _set_busy(self, busy: bool, op: str = "") -> None:
        with self._state_lock:
            self._busy = busy
            self._current_op = op if busy else ""

    def sync_now(self, *, trigger: str = "manual") -> Dict[str, Any]:
        """立即执行一次完整同步：自动发现远端最新工作区 -> 拉取/合并/提交推送."""
        return self._perform_sync(trigger=trigger, commit_message="", force_commit=False)

    def force_commit(self, *, message: str = "", force: bool = True) -> Dict[str, Any]:
        """手动强制提交：立即导出并提交推送至 Git / SVN，同时重置 15 分钟自动保存倒计时."""
        return self._perform_sync(
            trigger="manual_commit",
            commit_message=(message or "").strip(),
            force_commit=bool(force),
        )

    def _perform_sync(
        self,
        *,
        trigger: str,
        commit_message: str = "",
        force_commit: bool = False,
    ) -> Dict[str, Any]:
        with self._sync_lock:
            cfg = self._load_config()
            if not cfg.get("enabled") or not cfg.get("repo_url"):
                raise ValueError("尚未启用 Git / SVN 版本同步，请先完成仓库配置")

            provider = str(cfg.get("provider") or "git")
            op_label = "正在强制提交..." if force_commit else "正在同步工作区..."
            self._set_busy(True, op_label)
            try:
                res = self._perform_sync_with_retry(
                    cfg=cfg,
                    trigger=trigger,
                    commit_message=commit_message,
                    force_commit=force_commit,
                    retries_left=1,
                )
                self._schedule_next_auto_sync(cfg)
                return res
            except Exception as exc:
                safe_err = self._redact(str(exc or "同步失败"))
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
    ) -> Tuple[List[Tuple[VcsFileCandidate, bytes, Dict[str, Any]]], List[str]]:
        """逐一校验发现的 .dataog.db 文件可读性，自动跳过损坏或非 Data.O.G 工作区文件."""
        valid: List[Tuple[VcsFileCandidate, bytes, Dict[str, Any]]] = []
        skipped: List[str] = []
        for cand in candidates:
            cand_abs = os.path.join(backend.worktree_dir, *cand.rel_path.split("/"))
            if not os.path.isfile(cand_abs):
                continue
            try:
                with open(cand_abs, "rb") as fh:
                    raw_bytes = fh.read()
                insp = self.workspace_hub.inspect_workspace_bytes(
                    filename=cand.file_name,
                    raw_bytes=raw_bytes,
                    include_metadata_cache=include_meta,
                )
                valid.append((cand, raw_bytes, insp))
            except Exception:
                skipped.append(cand.rel_path)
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

        backend = self._build_backend(cfg)
        wt_info = backend.ensure_synced_worktree()
        raw_candidates = backend.discover_workspaces()
        valid_entries, skipped_corrupt = self._validate_discovered_candidates(
            backend, raw_candidates, include_meta=include_meta
        )
        if raw_candidates and not valid_entries:
            raise ValueError(
                f"仓库中发现的工作区文件均已损坏或非有效 Data.O.G 格式（已跳过 {len(skipped_corrupt)} 个文件）"
            )
        candidates = [entry[0] for entry in valid_entries]
        entry_by_path: Dict[str, Tuple[VcsFileCandidate, bytes, Dict[str, Any]]] = {
            entry[0].rel_path: entry for entry in valid_entries
        }
        discovered_public = [c.to_public_dict() for c in candidates[:20]]
        latest_cand: Optional[VcsFileCandidate] = candidates[0] if candidates else None

        st["discovered_workspaces"] = discovered_public
        if wt_info.get("branch"):
            st["effective_branch"] = str(wt_info["branch"])
        remote_head = str(wt_info.get("remote_revision") or "")
        st["last_remote_revision"] = remote_head

        prev_bound_id = str(st.get("bound_workspace_id") or "").strip()
        prev_bound_exists = bool(prev_bound_id and self.store.get_workspace_record(prev_bound_id))
        prev_rev = str(st.get("last_synced_revision") or "").strip()
        prev_digest = str(st.get("last_synced_digest") or "").strip()
        prev_tracked = str(st.get("tracked_rel_path") or "").strip()
        is_initial_sync = (not prev_rev) or (not prev_bound_exists)

        # 1. 首次与仓库建联：优先自动发现并拉取远端最新工作区；若远端为空则初始化推送当前工作区
        if is_initial_sync:
            if latest_cand is not None:
                _, latest_bytes, latest_insp = entry_by_path[latest_cand.rel_path]
                return self._apply_initial_pull(
                    backend=backend,
                    cfg=cfg,
                    st=st,
                    cand=latest_cand,
                    remote_bytes=latest_bytes,
                    insp=latest_insp,
                    remote_head=remote_head,
                    trigger=trigger,
                )

            # 远端仓库尚无任何 .dataog.db：将当前活动工作区作为初始版本推送至仓库
            active_ws = self.workspace_hub.get_active_workspace_summary()
            ws_id = str(active_ws.get("workspace_id") or DEFAULT_WORKSPACE_ID)
            ws_name = str(active_ws.get("name") or "默认工作区")
            tracked_rel = _derive_new_remote_rel_path(str(cfg.get("remote_path") or ""), ws_name)
            cur_digest = self.workspace_hub.compute_workspace_content_digest(
                ws_id, include_metadata_cache=include_meta
            )
            force_seq = int(st.get("force_commit_seq") or 0) + (1 if force_commit else 0)
            rel_paths, manifest_obj = self._write_workspace_and_manifest_to_worktree(
                backend,
                workspace_id=ws_id,
                tracked_rel_path=tracked_rel,
                include_metadata_cache=include_meta,
                content_digest=cur_digest,
                force_seq=force_seq,
                commit_note=commit_message,
            )
            msg = self._build_commit_message(
                trigger="manual_commit" if force_commit else trigger,
                workspace_name=ws_name,
                stats=manifest_obj.get("stats") or {},
                custom_message=commit_message or f"[Data.O.G Init] 初始化工作区「{ws_name}」",
            )
            try:
                commit_res = backend.commit_and_push(
                    rel_paths, msg, author_name=author_name, author_email=author_email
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
            st.update(
                {
                    "bound_workspace_id": ws_id,
                    "bound_workspace_name": ws_name,
                    "tracked_rel_path": tracked_rel,
                    "last_synced_revision": new_rev,
                    "last_remote_revision": new_rev,
                    "local_rollback_revision": "",
                    "last_synced_digest": cur_digest,
                    "last_sync_at": now,
                    "last_commit_at": now,
                    "last_action": "initialized",
                    "last_message": f"已初始化推送工作区至 {tracked_rel} ({format_short_revision(new_rev, provider)})",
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
                message=st["last_message"],
                provider=provider,
            )
            self.store.add_log("INFO", "版本同步", f"[{provider.upper()}] {st['last_message']}")
            return {
                "action": "initialized",
                "changed": True,
                "workspace_changed": False,
                "pushed": True,
                "revision": new_rev,
                "short_revision": format_short_revision(new_rev, provider),
                "tracked_rel_path": tracked_rel,
                "message": st["last_message"],
                "receipt": {
                    **commit_res,
                    "workspace_name": ws_name,
                    "tracked_rel_path": tracked_rel,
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

        # 若配置为目录自动发现模式，且远端出现了比当前追踪文件更新的工作区，自动切换追踪最新文件
        pinned_file = _is_explicit_workspace_file(str(cfg.get("remote_path") or ""))
        selected_cand: Optional[VcsFileCandidate] = None
        if pinned_file:
            selected_cand = latest_cand
        elif latest_cand is not None:
            if not prev_tracked:
                selected_cand = latest_cand
            else:
                same_cand = next((c for c in candidates if c.rel_path == prev_tracked), None)
                if same_cand is None:
                    selected_cand = latest_cand
                elif (
                    latest_cand.rel_path != prev_tracked
                    and latest_cand.commit_revision
                    and latest_cand.commit_revision != prev_rev
                    and (latest_cand.commit_order, latest_cand.commit_timestamp)
                    > (same_cand.commit_order, same_cand.commit_timestamp)
                ):
                    selected_cand = latest_cand
                else:
                    selected_cand = same_cand

        tracked_rel = (
            selected_cand.rel_path
            if selected_cand is not None
            else (prev_tracked or _derive_new_remote_rel_path(str(cfg.get("remote_path") or ""), ws_name))
        )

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
            # 远端被外部删除了工作区文件：需要重新发布本地工作区，绝不能误判为 noop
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
            # 后台定时自动同步时，若用户正手动切换在其他本地工作区作业，仅静默更新绑定工作区，绝不强行切走用户界面
            should_switch = (trigger != "auto") or (active_id_before == ws_id)
            rep_res = self.workspace_hub.replace_workspace_from_bytes(
                ws_id,
                filename=os.path.basename(tracked_rel),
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

        # Case C / D: 本地有改动、远端文件缺失或手动强制提交（若远端也同步前进，先做表级智能合并避免二进制冲突）
        merged_from_remote = False
        merge_summary: Optional[Dict[str, Any]] = None
        if remote_changed and remote_bytes and conflict_strategy == "merge_newer" and not local_rb_rev:
            # 确保绑定工作区处于活动态再执行增量合并；后台自动同步完成后若原为其他工作区则恢复原工作区
            switched_temp = False
            if active_id_before != ws_id:
                self.workspace_hub.switch_workspace(ws_id)
                switched_temp = (trigger == "auto")
            try:
                merge_res = self.workspace_hub.merge_workspace_from_bytes(
                    filename=os.path.basename(tracked_rel),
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

        force_seq = int(st.get("force_commit_seq") or 0) + (1 if force_commit else 0)
        rel_paths, manifest_obj = self._write_workspace_and_manifest_to_worktree(
            backend,
            workspace_id=ws_id,
            tracked_rel_path=tracked_rel,
            include_metadata_cache=include_meta,
            content_digest=local_digest,
            force_seq=force_seq,
            commit_note=commit_message,
            rolled_back_to=local_rb_rev if force_commit and local_rb_rev else "",
        )
        ws_name = str(manifest_obj.get("workspace_name") or ws_name)
        eff_msg = self._build_commit_message(
            trigger=trigger,
            workspace_name=ws_name,
            stats=manifest_obj.get("stats") or {},
            custom_message=commit_message,
            merged=merged_from_remote,
        )

        try:
            commit_res = backend.commit_and_push(
                rel_paths,
                eff_msg,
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
        action_name = (
            "merged_and_committed"
            if merged_from_remote
            else ("force_committed" if force_commit else ("restored_remote" if remote_missing else "auto_committed"))
        )
        summary_msg = (
            f"已合并远端更新并提交至 {provider.upper()}（{short_r}）"
            if merged_from_remote
            else (
                f"已强制提交工作区至 {provider.upper()}（{short_r}）"
                if force_commit
                else (
                    f"远端工作区缺失，已重新提交本地工作区至 {provider.upper()}（{short_r}）"
                    if remote_missing
                    else f"已自动保存并提交至 {provider.upper()}（{short_r}）"
                )
            )
        )
        st.update(
            {
                "bound_workspace_id": ws_id,
                "bound_workspace_name": ws_name,
                "tracked_rel_path": tracked_rel,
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
            "tracked_rel_path": tracked_rel,
            "merge_summary": merge_summary,
            "message": summary_msg,
            "receipt": {
                **commit_res,
                "workspace_name": ws_name,
                "tracked_rel_path": tracked_rel,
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
                filename=cand.file_name,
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
                filename=cand.file_name,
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
        with self._sync_lock:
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
    ) -> Dict[str, Any]:
        """手动版本回退：精准提取指定历史版本工作区并恢复，支持自动提交推送为新版本以同步团队."""
        with self._sync_lock:
            cfg = self._load_config()
            if not cfg.get("enabled") or not cfg.get("repo_url"):
                raise ValueError("尚未启用 Git / SVN 版本同步，无法执行版本回退")

            provider = str(cfg.get("provider") or "git")
            clean_rev = validate_revision(revision, provider)
            short_target = format_short_revision(clean_rev, provider)
            include_meta = bool(cfg.get("include_metadata_cache", True))
            author_name = str(cfg.get("author_name") or cfg.get("username") or "Data.O.G")
            author_email = str(cfg.get("author_email") or "dataog@local")

            self._set_busy(True, f"正在回退至 {short_target}...")
            local_replaced = False
            try:
                backend = self._build_backend(cfg)
                backend.ensure_synced_worktree()
                st = self._load_state()
                tracked_rel = str(st.get("tracked_rel_path") or "").strip()
                if not tracked_rel:
                    cands = backend.discover_workspaces()
                    if not cands:
                        raise LookupError("仓库中未找到可回退的工作区文件")
                    tracked_rel = cands[0].rel_path

                hist_bytes = backend.read_file_at_revision(tracked_rel, clean_rev)
                if not hist_bytes:
                    raise ValueError(f"历史版本 {short_target} 中未读取到有效工作区文件")

                # 校验历史文件合法性（同时确认零损坏）
                self.workspace_hub.inspect_workspace_bytes(
                    filename=os.path.basename(tracked_rel),
                    raw_bytes=hist_bytes,
                    include_metadata_cache=include_meta,
                )

                ws_id, ws_name = self._resolve_target_workspace_id(st)
                rep_res = self.workspace_hub.replace_workspace_from_bytes(
                    ws_id,
                    filename=os.path.basename(tracked_rel),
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
                        or f"[Data.O.G Rollback] 回退工作区「{eff_ws_name}」至版本 {short_target}"
                    )
                    commit_res: Dict[str, Any] = {}
                    manifest_obj: Dict[str, Any] = {}
                    # 若提交回退时远端恰好出现并发推送，自动拉取最新基准并重新提交目标回退快照（最多重试 2 次）
                    for attempt in range(3):
                        if attempt > 0:
                            backend.ensure_synced_worktree()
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
                        try:
                            commit_res = backend.commit_and_push(
                                rel_paths,
                                commit_msg,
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
                    receipt.update(
                        {
                            "revision": new_head_rev,
                            "short_revision": format_short_revision(new_head_rev, provider),
                            "message": commit_msg,
                            "committed_at": now,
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
                self._schedule_next_auto_sync(cfg)
                self._append_event(
                    action="rollback",
                    status="ok",
                    revision=new_head_rev,
                    message=summary_msg,
                    provider=provider,
                )
                self.store.add_log("INFO", "版本回退", f"[{provider.upper()}] {summary_msg}")
                return {
                    "action": "rollback",
                    "workspace_changed": True,
                    "pushed": pushed,
                    "target_revision": clean_rev,
                    "target_short_revision": short_target,
                    "revision": new_head_rev,
                    "short_revision": format_short_revision(new_head_rev, provider),
                    "receipt": receipt,
                    "message": summary_msg,
                }
            except Exception as exc:
                safe_err = self._redact(str(exc or "版本回退失败"))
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
