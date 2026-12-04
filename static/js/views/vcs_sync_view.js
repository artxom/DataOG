/**
 * Data.O.G 系统配置子面板：Git / SVN 工作区自动版本同步 (VcsSyncView)
 *
 * 设计规范（Apple HIG 极简行动线）：
 * 1. 零文字墙：短标签自解释 + 视觉化「本地工作区 ⇄ 远端仓库」桥接卡片 + tabular-nums 指标；
 * 2. 渐进披露：主画布仅保留 80% 高频选项，高级选项默认折叠，强制提交与版本回退通过 <dialog> 弹窗确认；
 * 3. 安全红线：100% 使用安全 DOM 工厂 (el / clearEl)，零原始 HTML 注入，零阻塞弹窗，零私有路径泄露。
 */

import { vcsApi, workspaceApi } from "../core/platform_api.js";
import {
  badge,
  clearEl,
  el,
  formatBytes,
  statusDot,
  svgIcon,
} from "../core/dom.js";
import { store } from "../core/state.js";
import { Modal } from "../ui/modal.js";
import { Toast } from "../ui/toast.js";

const INTERVAL_PRESETS = [5, 15, 30, 60];

const STATUS_META = {
  disabled: { label: "未启用", tone: "neutral", dot: "muted" },
  idle: { label: "待同步", tone: "info", dot: "info" },
  syncing: { label: "同步中", tone: "info", dot: "info" },
  synced: { label: "已同步", tone: "success", dot: "success" },
  dirty: { label: "待提交", tone: "warn", dot: "warn" },
  error: { label: "异常", tone: "danger", dot: "danger" },
};

const CONFLICT_OPTIONS = [
  { value: "merge_newer", label: "智能合并（推荐）" },
  { value: "remote_wins", label: "以远端为准" },
  { value: "local_wins", label: "以本地为准" },
];

function formatCountdown(sec) {
  if (sec === null || sec === undefined || Number.isNaN(Number(sec))) return "—";
  const s = Math.max(0, Math.floor(Number(sec)));
  const mm = Math.floor(s / 60);
  const ss = s % 60;
  if (mm >= 60) {
    const hh = Math.floor(mm / 60);
    const remM = mm % 60;
    return `${hh}h ${String(remM).padStart(2, "0")}m`;
  }
  return `${String(mm).padStart(2, "0")}:${String(ss).padStart(2, "0")}`;
}

function compactRepoLabel(url) {
  const raw = String(url || "").trim();
  if (!raw) return "未配置仓库";
  const noProto = raw.replace(/^[a-zA-Z+]+:\/\//, "").replace(/\.git$/i, "");
  if (noProto.length <= 42) return noProto;
  const parts = noProto.split("/").filter(Boolean);
  if (parts.length >= 2) {
    return `${parts[0]}/…/${parts[parts.length - 1]}`;
  }
  return `…${noProto.slice(-38)}`;
}

function shortTimeText(tsStr) {
  const s = String(tsStr || "").trim();
  if (!s) return "—";
  return s.length >= 16 ? s.slice(5, 16) : s;
}

export class VcsSyncView {
  constructor({ onChange = null } = {}) {
    this.onChange = onChange;
    this.activeTab = "overview"; // "overview" | "history"
    this.loading = false;
    this.historyLoading = false;
    this.busyAction = "";
    this.showAdvanced = false;
    this.showEvents = false;
    this.lastTestResult = null;
    this._testFeedbackEl = null;
    this.toolCheckFeedback = null;
    this._toolFeedbackEl = null;
    this._localTools = null;
    this.statusData = null;
    this.historyData = null;
    this.draft = this._defaultDraft();
    this._draftDirty = false;
    this._countdownSec = null;
    this._countdownEl = null;
    this._ticker = null;
    this._zeroRefreshTimer = null;
    this._focusoutTimer = null;
    this._destroyed = false;
    this._deactivated = false;
    this._silentRefreshing = false;
    this._pushingToStore = false;
    this._pointerDownInside = false;
    this._pendingRenderAfterEdit = false;
    this._zeroPollAttempts = 0;
    this._busyPollAttempts = 0;
    this._errorPollAttempts = 0;

    this.root = el("div", { className: "vcs-root" });
    this._onRootPointerDown = () => {
      this._pointerDownInside = true;
    };
    this._onWindowPointerUp = () => {
      if (!this._pointerDownInside) return;
      this._pointerDownInside = false;
      if (!this._destroyed && !this._deactivated && this._pendingRenderAfterEdit) {
        this._scheduleDeferredRender();
      }
    };
    this._onRootFocusOut = () => {
      if (this._destroyed || this._deactivated || !this._pendingRenderAfterEdit) return;
      if (this._pointerDownInside) return;
      this._scheduleDeferredRender();
    };
    this.root.addEventListener("pointerdown", this._onRootPointerDown);
    this.root.addEventListener("mousedown", this._onRootPointerDown);
    this.root.addEventListener("focusout", this._onRootFocusOut);
    if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      window.addEventListener("pointerup", this._onWindowPointerUp);
      window.addEventListener("mouseup", this._onWindowPointerUp);
      window.addEventListener("pointercancel", this._onWindowPointerUp);
      window.addEventListener("blur", this._onWindowPointerUp);
    }
  }

  _scheduleDeferredRender() {
    if (this._destroyed || this._deactivated || !this._pendingRenderAfterEdit) return;
    if (this._focusoutTimer) {
      clearTimeout(this._focusoutTimer);
      this._focusoutTimer = null;
    }
    if (typeof setTimeout !== "function") return;
    this._focusoutTimer = setTimeout(() => {
      this._focusoutTimer = null;
      if (this._destroyed || this._deactivated || !this._pendingRenderAfterEdit) return;
      if (this._pointerDownInside || this.busyAction || this._isEditingInside()) return;
      this._pendingRenderAfterEdit = false;
      this.render();
      this.onChange?.();
    }, 0);
    this._focusoutTimer?.unref?.();
  }

  _defaultDraft() {
    return {
      enabled: false,
      provider: "git",
      repo_url: "",
      branch: "",
      remote_path: "",
      auth_mode: "none",
      username: "",
      password: "",
      has_password: false,
      password_masked: "",
      clear_password: false,
      ssh_key_path: "",
      author_name: "",
      author_email: "",
      auto_sync_enabled: true,
      auto_commit_interval_minutes: 15,
      auto_pull_on_startup: true,
      include_metadata_cache: true,
      conflict_strategy: "merge_newer",
      ssl_verify: true,
      cli_path: "",
    };
  }

  deactivate() {
    this._deactivated = true;
    this._stopCountdownTicker();
    if (this._focusoutTimer) {
      clearTimeout(this._focusoutTimer);
      this._focusoutTimer = null;
    }
    this._pointerDownInside = false;
    this._pendingRenderAfterEdit = false;
  }

  destroy() {
    this._destroyed = true;
    this.deactivate();
    this.root?.removeEventListener?.("pointerdown", this._onRootPointerDown);
    this.root?.removeEventListener?.("mousedown", this._onRootPointerDown);
    this.root?.removeEventListener?.("focusout", this._onRootFocusOut);
    if (typeof window !== "undefined" && typeof window.removeEventListener === "function") {
      window.removeEventListener("pointerup", this._onWindowPointerUp);
      window.removeEventListener("mouseup", this._onWindowPointerUp);
      window.removeEventListener("pointercancel", this._onWindowPointerUp);
      window.removeEventListener("blur", this._onWindowPointerUp);
    }
  }

  _isEditingInside() {
    const active = typeof document !== "undefined" ? document.activeElement : null;
    return (
      Boolean(active) &&
      typeof this.root?.contains === "function" &&
      this.root.contains(active) &&
      ["INPUT", "TEXTAREA", "SELECT"].includes(String(active.tagName || "").toUpperCase())
    );
  }

  _formatCountdownSubtext(st, cfg) {
    const localRbShort = st?.local_rollback_short_revision || st?.local_rollback_revision || "";
    if (localRbShort) return "本地回退已暂停";
    if (st?.busy || st?.startup_sync_pending) return st?.current_op || "同步中...";
    if (cfg?.auto_sync_enabled && this._countdownSec !== null && this._countdownSec !== undefined) {
      return this._countdownSec > 0 ? `${formatCountdown(this._countdownSec)} 后` : "即将同步...";
    }
    return cfg?.auto_sync_enabled ? "调度就绪" : "仅手动提交";
  }

  _scheduleFollowupRefresh(delayMs = 2000) {
    if (this._destroyed || this._deactivated || typeof setTimeout !== "function") return;
    if (this._zeroRefreshTimer) {
      clearTimeout(this._zeroRefreshTimer);
      this._zeroRefreshTimer = null;
    }
    this._zeroRefreshTimer = setTimeout(() => {
      this._zeroRefreshTimer = null;
      if (this._destroyed || this._deactivated) return;
      if (this.loading || this.busyAction || this._silentRefreshing) {
        this._scheduleFollowupRefresh(2000);
        return;
      }
      this.refreshFromServer({ forceDraft: false, silent: true });
    }, delayMs);
    this._zeroRefreshTimer?.unref?.();
  }

  _startCountdownTicker() {
    this._stopCountdownTicker();
    if (this._destroyed || this._deactivated || typeof setInterval !== "function") return;
    if (this._countdownSec !== null && this._countdownSec !== undefined && this._countdownSec <= 0) {
      if (this._countdownEl) {
        this._countdownEl.textContent = this._formatCountdownSubtext(
          this.statusData?.state,
          this.statusData?.config || this.draft
        );
      }
      this._scheduleFollowupRefresh(2000);
      return;
    }
    this._ticker = setInterval(() => {
      if (this._destroyed) {
        this._stopCountdownTicker();
        return;
      }
      if (this._countdownSec === null || this._countdownSec === undefined) return;
      if (this._countdownSec > 0) {
        this._countdownSec -= 1;
        if (this._countdownEl) {
          this._countdownEl.textContent =
            this._countdownSec > 0 ? `${formatCountdown(this._countdownSec)} 后` : "即将同步...";
        }
        if (this._countdownSec === 0) {
          clearInterval(this._ticker);
          this._ticker = null;
          this._scheduleFollowupRefresh(2000);
        }
      }
    }, 1000);
    this._ticker?.unref?.();
  }

  _stopCountdownTicker() {
    if (this._ticker) {
      clearInterval(this._ticker);
      this._ticker = null;
    }
    if (this._zeroRefreshTimer) {
      clearTimeout(this._zeroRefreshTimer);
      this._zeroRefreshTimer = null;
    }
  }

  _syncDraftFromStatus(data, { force = false } = {}) {
    const cfg = data?.config;
    if (!cfg) return;
    if (this._draftDirty && !force) return;
    this.draft = {
      enabled: Boolean(cfg.enabled),
      provider: cfg.provider || "git",
      repo_url: cfg.repo_url || "",
      branch: cfg.branch || "",
      remote_path: cfg.remote_path || "",
      auth_mode: cfg.auth_mode || "none",
      username: cfg.username || "",
      password: "",
      has_password: Boolean(cfg.has_password),
      password_masked: cfg.password_masked || "",
      clear_password: false,
      ssh_key_path: cfg.ssh_key_path || "",
      author_name: cfg.author_name || "",
      author_email: cfg.author_email || "",
      auto_sync_enabled: cfg.auto_sync_enabled !== false,
      auto_commit_interval_minutes: Number(cfg.auto_commit_interval_minutes || 15),
      auto_pull_on_startup: cfg.auto_pull_on_startup !== false,
      include_metadata_cache: cfg.include_metadata_cache !== false,
      conflict_strategy: cfg.conflict_strategy || "merge_newer",
      ssl_verify: cfg.ssl_verify !== false,
      cli_path: cfg.cli_path || "",
    };
    this._draftDirty = false;
  }

  _pushSummaryToStore(data, { ackDesktopSync = false } = {}) {
    if (!data?.config || !data?.state) return;
    const cfg = data.config;
    const st = data.state;
    this._pushingToStore = true;
    try {
      store.updateVcsSync(
        {
          enabled: Boolean(cfg.enabled),
          provider: cfg.provider || "git",
          status: st.status || "disabled",
          busy: Boolean(st.busy),
          startup_sync_pending: Boolean(st.startup_sync_pending),
          repo_url: cfg.repo_url || "",
          branch: st.effective_branch || cfg.branch || "",
          tracked_rel_path: st.tracked_rel_path || "",
          bound_workspace_id: st.bound_workspace_id || "",
          bound_workspace_name: st.bound_workspace_name || "",
          current_revision: st.current_revision || "",
          current_short_revision: st.current_short_revision || "",
          local_rollback_revision: st.local_rollback_revision || "",
          local_rollback_short_revision: st.local_rollback_short_revision || "",
          has_local_changes: Boolean(st.has_local_changes),
          auto_sync_enabled: Boolean(cfg.auto_sync_enabled),
          auto_pull_on_startup: cfg.auto_pull_on_startup !== false,
          auto_commit_interval_minutes: Number(cfg.auto_commit_interval_minutes || 15),
          last_sync_at: st.last_sync_at || "",
          last_commit_at: st.last_commit_at || "",
          last_pull_at: st.last_pull_at || "",
          next_auto_sync_at: st.next_auto_sync_at || "",
          next_auto_sync_in_sec: st.next_auto_sync_in_sec ?? null,
          last_error: st.last_error || "",
        },
        { ackDesktopSync }
      );
    } finally {
      this._pushingToStore = false;
    }
  }

  onExternalStatusUpdate(summary) {
    if (
      !summary ||
      this._pushingToStore ||
      this._destroyed ||
      this._deactivated ||
      this.loading ||
      this.busyAction ||
      this._silentRefreshing
    ) {
      return;
    }
    const cur = this.statusData?.state;
    const curCfg = this.statusData?.config;
    const differs =
      !cur ||
      !curCfg ||
      Boolean(curCfg.enabled) !== Boolean(summary.enabled) ||
      cur.status !== summary.status ||
      Boolean(cur.busy) !== Boolean(summary.busy) ||
      Boolean(cur.startup_sync_pending) !== Boolean(summary.startup_sync_pending) ||
      (cur.current_revision || "") !== (summary.current_revision || "") ||
      (cur.last_sync_at || "") !== (summary.last_sync_at || "") ||
      Boolean(cur.has_local_changes) !== Boolean(summary.has_local_changes) ||
      (cur.local_rollback_revision || "") !== (summary.local_rollback_revision || "") ||
      (cur.last_error || "") !== (summary.last_error || "");
    if (differs) {
      this.refreshFromServer({ forceDraft: false, silent: true });
    }
  }

  _applyStatusResponse(res, { forceDraft = false, ackDesktopSync = false } = {}) {
    if (!res) return;
    if (res.config && res.state) {
      this.statusData = {
        config: res.config,
        state: res.state,
        tools: res.tools || this.statusData?.tools || {},
        recent_events: Array.isArray(res.recent_events) ? res.recent_events : [],
      };
      this._syncDraftFromStatus(this.statusData, { force: forceDraft });
      this._countdownSec = res.state.next_auto_sync_in_sec ?? null;
      const hasAutoCountdown =
        this._countdownSec !== null &&
        res.config.enabled &&
        res.config.auto_sync_enabled &&
        !res.state.local_rollback_revision;
      const isServerBusy = Boolean(res.state.busy || res.state.startup_sync_pending);

      if (this._deactivated) {
        this._stopCountdownTicker();
      } else if (res.config.enabled && isServerBusy) {
        this._stopCountdownTicker();
        this._zeroPollAttempts = 0;
        this._busyPollAttempts += 1;
        if (this._busyPollAttempts <= 120) {
          this._scheduleFollowupRefresh(this._busyPollAttempts <= 15 ? 2000 : 5000);
        }
      } else if (hasAutoCountdown && this._countdownSec > 0) {
        this._zeroPollAttempts = 0;
        this._busyPollAttempts = 0;
        this._startCountdownTicker();
      } else if (hasAutoCountdown && this._countdownSec === 0) {
        this._stopCountdownTicker();
        this._busyPollAttempts = 0;
        if (this._zeroPollAttempts < 6) {
          this._zeroPollAttempts += 1;
          this._scheduleFollowupRefresh(this._zeroPollAttempts <= 2 ? 2000 : 3000);
        }
      } else {
        this._zeroPollAttempts = 0;
        this._busyPollAttempts = 0;
        this._stopCountdownTicker();
      }

      if (this._countdownEl) {
        this._countdownEl.textContent = this._formatCountdownSubtext(res.state, res.config);
      }
      this._pushSummaryToStore(this.statusData, {
        ackDesktopSync: Boolean(ackDesktopSync && !res.bootstrap),
      });
    }
    if (res.bootstrap) {
      store.updateWorkspaces(
        res.bootstrap.active_workspace,
        res.bootstrap.workspaces,
        res.bootstrap
      );
    }
  }

  async refreshFromServer({ forceDraft = false, silent = false } = {}) {
    if (this._destroyed) return;
    if (silent) {
      if (this._deactivated || this.loading || this._silentRefreshing) return;
      this._silentRefreshing = true;
    } else {
      this._deactivated = false;
      if (this.loading) return;
      this.loading = true;
      this.render();
    }
    let succeeded = false;
    try {
      const res = await vcsApi.status(true);
      if (this._destroyed || (silent && this._deactivated)) return;
      this._errorPollAttempts = 0;
      this._applyStatusResponse(res, { forceDraft });
      succeeded = true;
    } catch (err) {
      if (!silent) {
        Toast.error(err.message || "读取版本同步状态失败");
      } else if (!this._destroyed && !this._deactivated) {
        const waitingRecovery =
          (this._countdownSec !== null && this._countdownSec !== undefined && this._countdownSec <= 0) ||
          Boolean(this.statusData?.state?.busy || this.statusData?.state?.startup_sync_pending);
        if (waitingRecovery && this._errorPollAttempts < 5) {
          this._errorPollAttempts += 1;
          this._scheduleFollowupRefresh(3000);
        }
      }
    } finally {
      if (silent) {
        this._silentRefreshing = false;
      } else {
        this.loading = false;
      }
      if (this._destroyed || (silent && this._deactivated)) return;
      if (silent && !succeeded) return;
      if (silent && (this._isEditingInside() || this._pointerDownInside)) {
        this._pendingRenderAfterEdit = true;
        if (this._countdownEl && this.statusData) {
          this._countdownEl.textContent = this._formatCountdownSubtext(
            this.statusData.state,
            this.statusData.config
          );
        }
      } else {
        this._pendingRenderAfterEdit = false;
        this.render();
        this.onChange?.();
      }
    }
  }

  async refreshHistory(refresh = true) {
    if (this.historyLoading) return;
    this.historyLoading = true;
    this.render();
    try {
      const res = await vcsApi.history({ limit: 30, refresh });
      this.historyData = res;
    } catch (err) {
      Toast.error(err.message || "获取版本历史失败");
    } finally {
      this.historyLoading = false;
      this.render();
    }
  }

  _buildConfigPayload({ enabledOverride = null, syncImmediately = false } = {}) {
    const d = this.draft;
    const rawInt = Number(d.auto_commit_interval_minutes);
    const intervalMins =
      Number.isFinite(rawInt) && rawInt >= 1 && rawInt <= 1440 ? Math.floor(rawInt) : 15;
    const payload = {
      enabled: enabledOverride !== null ? Boolean(enabledOverride) : Boolean(d.enabled),
      provider: d.provider || "git",
      repo_url: String(d.repo_url || "").trim(),
      branch: d.provider === "git" ? String(d.branch || "").trim() : "",
      remote_path: String(d.remote_path || "").trim(),
      auth_mode: d.auth_mode || "none",
      username: String(d.username || "").trim(),
      clear_password: Boolean(d.clear_password),
      ssh_key_path: d.provider === "git" ? String(d.ssh_key_path || "").trim() : "",
      author_name: String(d.author_name || "").trim(),
      author_email: String(d.author_email || "").trim(),
      auto_sync_enabled: Boolean(d.auto_sync_enabled),
      auto_commit_interval_minutes: intervalMins,
      auto_pull_on_startup: Boolean(d.auto_pull_on_startup),
      include_metadata_cache: Boolean(d.include_metadata_cache),
      conflict_strategy: d.conflict_strategy || "merge_newer",
      ssl_verify: Boolean(d.ssl_verify),
      cli_path: String(d.cli_path || "").trim(),
      sync_immediately: Boolean(syncImmediately),
    };
    if (d.password) {
      payload.password = d.password;
    }
    return payload;
  }

  async handleTestConnection() {
    if (this.busyAction) return;
    const repo = String(this.draft.repo_url || "").trim();
    if (!repo) {
      Toast.warn("请先填写仓库地址");
      return;
    }
    this.busyAction = "test";
    this.lastTestResult = null;
    this.render();
    try {
      const payload = this._buildConfigPayload();
      const res = await vcsApi.testConnection({
        provider: payload.provider,
        repo_url: payload.repo_url,
        branch: payload.branch,
        remote_path: payload.remote_path,
        auth_mode: payload.auth_mode,
        username: payload.username,
        password: payload.password,
        clear_password: payload.clear_password,
        ssh_key_path: payload.ssh_key_path,
        ssl_verify: payload.ssl_verify,
        cli_path: payload.cli_path,
      });
      this.lastTestResult = { ok: true, ...res };
      if (res.tools && typeof res.tools === "object") {
        if (this.statusData) {
          this.statusData.tools = { ...(this.statusData.tools || {}), ...res.tools };
        }
        const t = res.tools[payload.provider];
        if (t?.available) {
          this.toolCheckFeedback = null;
        }
      }
      if (res.provider === "git" && !this.draft.branch && res.default_branch) {
        this.draft.branch = res.default_branch;
      }
      Toast.success(res.message || "仓库连通正常");
    } catch (err) {
      this.lastTestResult = { ok: false, message: err.message || "连通检测失败" };
      Toast.error(err.message || "连通检测失败");
    } finally {
      this.busyAction = "";
      this.render();
    }
  }

  async handleDetectTool() {
    if (this.busyAction) return;
    const provider = this.draft.provider || "git";
    const provLabel = provider.toUpperCase();
    this.busyAction = "detect_tool";
    this.toolCheckFeedback = null;
    this.render();
    try {
      const res = await vcsApi.detectTool({
        provider,
        cli_path: String(this.draft.cli_path || "").trim(),
      });
      if (res?.tools && typeof res.tools === "object") {
        this._localTools = { ...(this._localTools || {}), ...res.tools };
        if (this.statusData) {
          this.statusData.tools = { ...(this.statusData.tools || {}), ...res.tools };
        }
      }
      const tool = res?.tool || res?.tools?.[provider] || {};
      const ok = Boolean(tool.available);
      const msg = ok
        ? `${provLabel} 已就绪${tool.version ? ` (${tool.version})` : ""}`
        : tool.message || `未检测到 ${provLabel} 命令行工具`;
      this.toolCheckFeedback = { ok, message: msg };
      if (ok) {
        Toast.success(msg);
      } else {
        Toast.warn(msg);
      }
    } catch (err) {
      const msg = err.message || `检测 ${provLabel} 路径失败`;
      this.toolCheckFeedback = { ok: false, message: msg };
      Toast.error(msg);
    } finally {
      this.busyAction = "";
      this.render();
    }
  }

  _clearStaleToolFeedback() {
    this.toolCheckFeedback = null;
    if (this._toolFeedbackEl) {
      if (typeof this._toolFeedbackEl.remove === "function") {
        this._toolFeedbackEl.remove();
      } else if (this._toolFeedbackEl.parentNode?.removeChild) {
        this._toolFeedbackEl.parentNode.removeChild(this._toolFeedbackEl);
      } else {
        this._toolFeedbackEl.hidden = true;
      }
      this._toolFeedbackEl = null;
    }
  }

  _clearStaleTestFeedback() {
    this.lastTestResult = null;
    if (this._testFeedbackEl) {
      if (typeof this._testFeedbackEl.remove === "function") {
        this._testFeedbackEl.remove();
      } else if (this._testFeedbackEl.parentNode?.removeChild) {
        this._testFeedbackEl.parentNode.removeChild(this._testFeedbackEl);
      } else {
        this._testFeedbackEl.hidden = true;
      }
      this._testFeedbackEl = null;
    }
  }

  async handleSaveAndSync({ syncImmediately = true, enable = true } = {}) {
    if (this.busyAction) return;
    const repo = String(this.draft.repo_url || "").trim();
    if (enable && !repo) {
      Toast.warn("请填写 Git 或 SVN 仓库地址");
      return;
    }
    this.busyAction = syncImmediately ? "save_sync" : "save";
    this.lastTestResult = null;
    this.render();
    try {
      const payload = this._buildConfigPayload({
        enabledOverride: enable,
        syncImmediately,
      });
      const res = await vcsApi.saveConfig(payload);
      this.lastTestResult = null;
      this._applyStatusResponse(res, { forceDraft: true, ackDesktopSync: true });
      Toast.success(res.message || "版本同步已启用");
      this.onChange?.();
    } catch (err) {
      this.lastTestResult = null;
      Toast.error(err.message || "保存配置失败");
      await this.refreshFromServer({ forceDraft: false });
    } finally {
      this.busyAction = "";
      this.render();
    }
  }

  async handleSyncNow() {
    if (this.busyAction) return;
    this.busyAction = "sync";
    this.render();
    try {
      const res = await vcsApi.syncNow();
      this._applyStatusResponse(res, { forceDraft: false, ackDesktopSync: true });
      Toast.success(res.message || "同步完成");
      this.onChange?.();
    } catch (err) {
      Toast.error(err.message || "同步失败");
      await this.refreshFromServer();
    } finally {
      this.busyAction = "";
      this.render();
    }
  }

  openForceCommitModal() {
    if (this.busyAction) return;
    const st = this.statusData?.state || {};
    const cfg = this.statusData?.config || this.draft;
    const provLabel = (cfg.provider || "git").toUpperCase();
    let note = "";

    const msgInput = el("input", {
      className: "mac-input",
      placeholder: "可选：填写本次提交说明（留空自动生成）",
      maxlength: "240",
      onInput: (e) => {
        note = e.target.value;
      },
    });

    const body = el(
      "div",
      { className: "vcs-modal-stack" },
      el(
        "div",
        { className: "vcs-modal-summary" },
        el(
          "div",
          { className: "vcs-modal-row" },
          el("span", { className: "vcs-modal-lbl", text: "工作区" }),
          el("strong", { text: st.bound_workspace_name || store.state.activeWorkspace?.name || "默认工作区" })
        ),
        el(
          "div",
          { className: "vcs-modal-row" },
          el("span", { className: "vcs-modal-lbl", text: "目标仓库" }),
          el("span", { className: "mono", text: `${provLabel} · ${compactRepoLabel(cfg.repo_url)}` })
        ),
        st.tracked_rel_path
          ? el(
              "div",
              { className: "vcs-modal-row" },
              el("span", { className: "vcs-modal-lbl", text: "同步文件" }),
              el("span", { className: "mono", text: st.tracked_rel_path })
            )
          : null
      ),
      el(
        "div",
        { className: "form-field" },
        el("label", { className: "form-label", text: "提交说明" }),
        msgInput
      )
    );

    const cancelBtn = el("button", {
      type: "button",
      className: "mac-btn",
      text: "取消",
      onClick: () => Modal.close("cancel"),
    });
    const submitBtn = el("button", {
      type: "button",
      className: "mac-btn mac-btn-primary",
      text: "强制提交",
      onClick: async () => {
        submitBtn.disabled = true;
        submitBtn.textContent = "提交中...";
        Modal.setCloseLocked(true);
        try {
          const res = await vcsApi.forceCommit({ message: note.trim(), force: true });
          this._applyStatusResponse(res, { forceDraft: false, ackDesktopSync: true });
          Modal.setCloseLocked(false);
          Modal.close("done");
          Toast.success(res.message || "已强制提交至远端仓库");
          if (this.activeTab === "history") {
            this.refreshHistory(false);
          }
          this.render();
          this.onChange?.();
        } catch (err) {
          Modal.setCloseLocked(false);
          submitBtn.disabled = false;
          submitBtn.textContent = "强制提交";
          Toast.error(err.message || "强制提交失败");
        }
      },
    });

    Modal.open({
      title: "手动强制提交",
      width: "min(460px, 92vw)",
      body,
      footer: [cancelBtn, submitBtn],
    });
    setTimeout(() => msgInput.focus(), 40);
  }

  openRollbackModal(rev) {
    if (this.busyAction || !rev?.revision) return;
    let pushAsNew = true;
    let note = "";

    const noteInput = el("input", {
      className: "mac-input",
      placeholder: `可选：回退备注（默认记录回退至 ${rev.short_revision || rev.revision}）`,
      maxlength: "240",
      onInput: (e) => {
        note = e.target.value;
      },
    });

    const body = el(
      "div",
      { className: "vcs-modal-stack" },
      el(
        "div",
        { className: "vcs-modal-summary" },
        el(
          "div",
          { className: "vcs-modal-row" },
          el("span", { className: "vcs-modal-lbl", text: "目标版本" }),
          badge(rev.short_revision || rev.revision, "info")
        ),
        el(
          "div",
          { className: "vcs-modal-row" },
          el("span", { className: "vcs-modal-lbl", text: "提交时间" }),
          el("span", { className: "mono", text: rev.committed_at || "—" })
        ),
        el(
          "div",
          { className: "vcs-modal-row" },
          el("span", { className: "vcs-modal-lbl", text: "提交说明" }),
          el("span", { text: rev.message || "无说明" })
        )
      ),
      el(
        "label",
        { className: "vcs-check-row" },
        el("input", {
          type: "checkbox",
          checked: true,
          onChange: (e) => {
            pushAsNew = e.target.checked;
          },
        }),
        el(
          "div",
          {},
          el("div", { style: { fontWeight: "600", fontSize: "12.5px" }, text: "回退后提交为新版本" }),
          el("div", {
            style: { fontSize: "11px", color: "var(--os-muted)" },
            text: "推荐开启：保留完整历史并自动同步至其他客户端",
          })
        )
      ),
      el(
        "div",
        { className: "form-field" },
        el("label", { className: "form-label", text: "回退备注" }),
        noteInput
      )
    );

    const cancelBtn = el("button", {
      type: "button",
      className: "mac-btn",
      text: "取消",
      onClick: () => Modal.close("cancel"),
    });
    const confirmBtn = el("button", {
      type: "button",
      className: "mac-btn mac-btn-primary",
      text: "确认回退",
      onClick: async () => {
        confirmBtn.disabled = true;
        confirmBtn.textContent = "回退中...";
        Modal.setCloseLocked(true);
        try {
          const res = await vcsApi.rollback({
            revision: rev.revision,
            push_as_new_commit: pushAsNew,
            message: note.trim(),
          });
          this._applyStatusResponse(res, { forceDraft: false });
          Modal.setCloseLocked(false);
          Modal.close("done");
          Toast.success(res.message || "版本回退完成");
          this.refreshHistory(false);
          this.render();
          this.onChange?.();
        } catch (err) {
          Modal.setCloseLocked(false);
          confirmBtn.disabled = false;
          confirmBtn.textContent = "确认回退";
          Toast.error(err.message || "版本回退失败");
        }
      },
    });

    Modal.open({
      title: `回退至版本 ${rev.short_revision || rev.revision}`,
      width: "min(460px, 92vw)",
      body,
      footer: [cancelBtn, confirmBtn],
    });
  }

  async handleDisconnect() {
    if (this.busyAction) return;
    const cfg = this.statusData?.config || this.draft;
    const intervalMin = Number(cfg.auto_commit_interval_minutes || 15);
    const ok = await Modal.confirm({
      title: "停用版本同步",
      message: cfg.auto_sync_enabled
        ? `停用后将暂停每 ${intervalMin} 分钟自动保存，本地工作区数据与凭据均不受影响。`
        : "停用后将停止版本同步，本地工作区数据与凭据均不受影响。",
      confirmText: "停用",
    });
    if (!ok) return;
    this.busyAction = "disconnect";
    this.render();
    try {
      const res = await vcsApi.disconnect({ clear_credentials: false, clear_cache: false });
      this.lastTestResult = null;
      this._applyStatusResponse(res, { forceDraft: true, ackDesktopSync: true });
      Toast.success("已停用版本同步");
      this.onChange?.();
    } catch (err) {
      Toast.error(err.message || "停用失败");
    } finally {
      this.busyAction = "";
      this.render();
    }
  }

  _renderTopBar(st, cfg) {
    const meta = STATUS_META[st.status] || STATUS_META.disabled;
    const busy = Boolean(this.busyAction) || Boolean(st.busy);

    const switcher = el(
      "div",
      { className: "seg-group" },
      [
        { id: "overview", label: "同步与配置" },
        { id: "history", label: "版本历史" },
      ].map((tab) =>
        el("button", {
          type: "button",
          className: `seg-btn ${this.activeTab === tab.id ? "is-active" : ""}`,
          text: tab.label,
          onClick: () => {
            this.activeTab = tab.id;
            if (tab.id === "history" && cfg.repo_url) {
              this.refreshHistory(true);
            }
            this.render();
          },
        })
      )
    );

    return el(
      "div",
      { className: "vcs-topbar" },
      switcher,
      el(
        "div",
        { className: "vcs-topbar-right" },
        statusDot(meta.label, meta.dot),
        el("button", {
          type: "button",
          className: "btn btn-xs",
          disabled: this.loading || busy,
          text: this.loading ? "刷新中..." : "刷新",
          onClick: () => {
            if (this.activeTab === "history") {
              this.refreshHistory(true);
            } else {
              this.refreshFromServer();
            }
          },
        })
      )
    );
  }

  _renderHeroCard(st, cfg) {
    const busy = Boolean(this.busyAction) || Boolean(st.busy);
    const meta = STATUS_META[st.status] || STATUS_META.disabled;
    const provLabel = (cfg.provider || "git").toUpperCase();
    const intervalMin = Number(cfg.auto_commit_interval_minutes || 15);

    const localRbShort = st.local_rollback_short_revision || st.local_rollback_revision || "";
    this._countdownEl = el("span", {
      className: "vcs-kpi-sub mono",
      text: this._formatCountdownSubtext(st, cfg),
    });

    const bridge = el(
      "div",
      { className: "vcs-bridge" },
      el(
        "div",
        { className: "vcs-bridge-node" },
        el("div", { className: "vcs-bridge-eyebrow", text: "本地工作区" }),
        el(
          "div",
          { className: "vcs-bridge-title" },
          svgIcon("layers", 15),
          el("span", { text: st.bound_workspace_name || store.state.activeWorkspace?.name || "默认工作区" })
        ),
        !st.active_matches_bound && st.bound_workspace_id
          ? el("button", {
              type: "button",
              className: "btn btn-xs",
              style: { marginTop: "4px" },
              text: "切回同步工作区",
              onClick: async () => {
                try {
                  const res = await workspaceApi.switchTo(st.bound_workspace_id);
                  store.updateWorkspaces(res.active_workspace, res.workspaces, res.bootstrap);
                  Toast.success(res.message || "已切换");
                  this.refreshFromServer();
                } catch (err) {
                  Toast.error(err.message);
                }
              },
            })
          : el("div", {
              className: "vcs-bridge-sub mono",
              text: st.has_local_changes ? "有未提交更改" : "与远端一致",
            })
      ),
      el(
        "div",
        { className: "vcs-bridge-mid" },
        el("span", { className: "vcs-bridge-icon" }, svgIcon("swap", 15)),
        badge(provLabel, "info")
      ),
      el(
        "div",
        { className: "vcs-bridge-node" },
        el("div", { className: "vcs-bridge-eyebrow", text: `${provLabel} 远端仓库` }),
        el(
          "div",
          { className: "vcs-bridge-title mono", title: cfg.repo_url || "" },
          svgIcon("gitBranch", 15),
          el("span", { text: compactRepoLabel(cfg.repo_url) })
        ),
        (() => {
          const remoteSub = [
            cfg.provider === "git" && (st.effective_branch || cfg.branch)
              ? st.effective_branch || cfg.branch
              : "",
            st.tracked_rel_path || "自动发现最新工作区",
          ]
            .filter(Boolean)
            .join(" · ");
          return el("div", {
            className: "vcs-bridge-sub mono",
            title: remoteSub,
            text: remoteSub,
          });
        })()
      )
    );

    const kpis = el(
      "div",
      { className: "vcs-kpi-grid" },
      el(
        "div",
        { className: "vcs-kpi-tile" },
        el("div", { className: "vcs-kpi-lbl", text: "同步状态" }),
        el("div", { className: "vcs-kpi-val" }, badge(meta.label, meta.tone)),
        el("div", {
          className: "vcs-kpi-sub",
          title: st.last_message || "就绪",
          text: st.last_message || "就绪",
        })
      ),
      el(
        "div",
        { className: "vcs-kpi-tile" },
        el("div", { className: "vcs-kpi-lbl", text: "当前版本" }),
        el("div", { className: "vcs-kpi-val mono", text: st.current_short_revision || "—" }),
        el("div", { className: "vcs-kpi-sub mono", text: st.last_sync_at ? `同步 ${shortTimeText(st.last_sync_at)}` : "尚未同步" })
      ),
      el(
        "div",
        { className: "vcs-kpi-tile" },
        el("div", { className: "vcs-kpi-lbl", text: "自动保存" }),
        el("div", { className: "vcs-kpi-val mono", text: cfg.auto_sync_enabled ? `每 ${intervalMin} 分` : "已关闭" }),
        this._countdownEl
      ),
      el(
        "div",
        { className: "vcs-kpi-tile" },
        el("div", { className: "vcs-kpi-lbl", text: "最近提交" }),
        el("div", { className: "vcs-kpi-val mono", text: shortTimeText(st.last_commit_at) }),
        el("div", { className: "vcs-kpi-sub", text: st.last_pull_at ? `拉取 ${shortTimeText(st.last_pull_at)}` : "零密钥同步" })
      )
    );

    const localRbPill = localRbShort
      ? el(
          "div",
          { className: "vcs-warn-pill" },
          el("span", { text: `本地已回退至 ${localRbShort}（已暂停自动同步，防止覆盖）` }),
          el(
            "div",
            { style: { display: "flex", gap: "6px" } },
            el("button", {
              type: "button",
              className: "btn btn-xs mac-btn-primary",
              disabled: busy,
              text: "提交此回退版本",
              onClick: () => this.openForceCommitModal(),
            }),
            el("button", {
              type: "button",
              className: "btn btn-xs",
              disabled: busy,
              text: "拉取远端最新",
              onClick: () => this.handleSyncNow(),
            })
          )
        )
      : null;

    const errPill = st.last_error
      ? el(
          "div",
          { className: "vcs-error-pill" },
          el("span", { text: st.last_error })
        )
      : null;

    const actions = el(
      "div",
      { className: "vcs-action-bar" },
      el(
        "button",
        {
          type: "button",
          className: "mac-btn mac-btn-primary",
          disabled: busy,
          onClick: () => this.openForceCommitModal(),
        },
        svgIcon("upload", 14),
        el("span", { text: this.busyAction === "commit" ? "提交中..." : "立即强制提交" })
      ),
      el(
        "button",
        {
          type: "button",
          className: "mac-btn",
          disabled: busy,
          onClick: () => this.handleSyncNow(),
        },
        svgIcon("refresh", 14),
        el("span", { text: this.busyAction === "sync" ? "同步中..." : "立即同步" })
      ),
      el(
        "button",
        {
          type: "button",
          className: "mac-btn",
          disabled: busy,
          onClick: () => {
            this.activeTab = "history";
            this.refreshHistory(true);
            this.render();
          },
        },
        svgIcon("history", 14),
        el("span", { text: "版本回退" })
      ),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-ghost",
        style: { marginLeft: "auto" },
        disabled: busy,
        text: "停用",
        onClick: () => this.handleDisconnect(),
      })
    );

    return el("div", { className: "mac-group-box vcs-hero-card" }, bridge, kpis, localRbPill, errPill, actions);
  }

  _renderConfigCard(st, tools) {
    const d = this.draft;
    const busy = Boolean(this.busyAction);
    const gitReady = Boolean(tools?.git?.available);
    const svnReady = Boolean(tools?.svn?.available);
    const curTool = d.provider === "svn" ? tools?.svn : tools?.git;

    const providerSeg = el(
      "div",
      { className: "seg-group" },
      [
        { id: "git", label: "Git", ready: gitReady },
        { id: "svn", label: "SVN", ready: svnReady },
      ].map((opt) =>
        el(
          "button",
          {
            type: "button",
            className: `seg-btn ${d.provider === opt.id ? "is-active" : ""}`,
            onClick: () => {
              d.provider = opt.id;
              if (opt.id === "svn" && d.auth_mode === "ssh") {
                d.auth_mode = "none";
              }
              const savedCfg = this.statusData?.config;
              const matchesSavedProvider = Boolean(savedCfg && (savedCfg.provider || "git") === opt.id);
              d.has_password = Boolean(matchesSavedProvider && savedCfg.has_password && !d.clear_password);
              d.password_masked = d.has_password ? savedCfg.password_masked || "******" : "";
              this._draftDirty = true;
              this.lastTestResult = null;
              this.toolCheckFeedback = null;
              this.render();
            },
          },
          el("span", { text: opt.label })
        )
      )
    );

    const authOptions =
      d.provider === "git"
        ? [
            { id: "none", label: "系统默认" },
            { id: "password", label: "账号密码 / Token" },
            { id: "ssh", label: "SSH 密钥" },
          ]
        : [
            { id: "none", label: "系统默认" },
            { id: "password", label: "账号密码" },
          ];

    const authSeg = el(
      "div",
      { className: "seg-group" },
      authOptions.map((opt) =>
        el("button", {
          type: "button",
          className: `seg-btn ${d.auth_mode === opt.id ? "is-active" : ""}`,
          text: opt.label,
          onClick: () => {
            d.auth_mode = opt.id;
            this._draftDirty = true;
            this.lastTestResult = null;
            this.render();
          },
        })
      )
    );

    const authFields =
      d.auth_mode === "password"
        ? el(
            "div",
            { className: "form-grid vcs-sub-grid" },
            el(
              "div",
              { className: "form-field" },
              el("label", { className: "form-label", text: "用户名" }),
              el("input", {
                className: "mac-input",
                value: d.username,
                placeholder: d.provider === "git" ? "账号 / git / oauth2" : "SVN 用户名",
                onInput: (e) => {
                  d.username = e.target.value;
                  this._draftDirty = true;
                  this._clearStaleTestFeedback();
                },
              })
            ),
            el(
              "div",
              { className: "form-field" },
              el(
                "div",
                { className: "vcs-label-row" },
                el("label", { className: "form-label", text: d.provider === "git" ? "密码 / Access Token" : "密码" }),
                d.has_password
                  ? el("button", {
                      type: "button",
                      className: "btn btn-xs btn-ghost",
                      text: "清空",
                      onClick: () => {
                        d.password = "";
                        d.has_password = false;
                        d.clear_password = true;
                        this._draftDirty = true;
                        this.lastTestResult = null;
                        this.render();
                      },
                    })
                  : null
              ),
              el("input", {
                className: "mac-input mono",
                type: "password",
                autocomplete: "new-password",
                value: d.password,
                placeholder: d.has_password ? `已保存 (${d.password_masked})，留空不变` : "仅保存在本机私有保险箱",
                onInput: (e) => {
                  d.password = e.target.value;
                  d.clear_password = false;
                  this._draftDirty = true;
                  this._clearStaleTestFeedback();
                },
              })
            )
          )
        : d.auth_mode === "ssh" && d.provider === "git"
        ? el(
            "div",
            { className: "form-field vcs-sub-grid" },
            el("label", { className: "form-label", text: "SSH 私钥路径（可选，留空用系统默认）" }),
            el("input", {
              className: "mac-input mono",
              value: d.ssh_key_path,
              placeholder: "~/.ssh/id_ed25519",
              onInput: (e) => {
                d.ssh_key_path = e.target.value;
                this._draftDirty = true;
                this._clearStaleTestFeedback();
              },
            })
          )
        : null;

    const presetPillItems = d.auto_sync_enabled
      ? INTERVAL_PRESETS.map((m) => ({
          minutes: m,
          btn: el("button", {
            type: "button",
            className: `filter-pill mono ${Number(d.auto_commit_interval_minutes) === m ? "is-active" : ""}`.trim(),
            text: `${m} 分`,
            onClick: () => {
              d.auto_commit_interval_minutes = m;
              this._draftDirty = true;
              this.render();
            },
          }),
        }))
      : [];

    const syncPresetPillHighlight = (curVal) => {
      for (const { minutes, btn } of presetPillItems) {
        btn.className = `filter-pill mono ${curVal === minutes ? "is-active" : ""}`.trim();
      }
    };

    const intervalPills = el(
      "div",
      { className: "vcs-interval-row" },
      el(
        "label",
        { className: "vcs-toggle-inline" },
        el("input", {
          type: "checkbox",
          checked: Boolean(d.auto_sync_enabled),
          onChange: (e) => {
            d.auto_sync_enabled = e.target.checked;
            this._draftDirty = true;
            this.render();
          },
        }),
        el("span", { text: "定时自动保存" })
      ),
      d.auto_sync_enabled
        ? el(
            "div",
            { className: "vcs-pill-group" },
            ...presetPillItems.map((item) => item.btn),
            el("input", {
              className: "mac-input mac-input-sm mono vcs-interval-input",
              type: "number",
              min: "1",
              max: "1440",
              value: String(d.auto_commit_interval_minutes || 15),
              "aria-label": "自定义分钟",
              onInput: (e) => {
                const rawStr = String(e.target.value ?? "").trim();
                const v = rawStr === "" ? NaN : Number(rawStr);
                if (Number.isFinite(v) && v >= 1) {
                  const clamped = Math.min(1440, Math.floor(v));
                  d.auto_commit_interval_minutes = clamped;
                  this._draftDirty = true;
                  syncPresetPillHighlight(clamped);
                } else {
                  syncPresetPillHighlight(null);
                }
              },
            }),
            el("span", { className: "muted", style: { fontSize: "11.5px" }, text: "分钟" })
          )
        : null
    );

    const advancedPanel = this.showAdvanced
      ? el(
          "div",
          { className: "vcs-advanced-box" },
          el(
            "div",
            { className: "vcs-advanced-checks" },
            el(
              "label",
              { className: "vcs-toggle-inline" },
              el("input", {
                type: "checkbox",
                checked: Boolean(d.auto_pull_on_startup),
                onChange: (e) => {
                  d.auto_pull_on_startup = e.target.checked;
                  this._draftDirty = true;
                },
              }),
              el("span", { text: "启动自动寻找并拉取最新工作区" })
            ),
            el(
              "label",
              { className: "vcs-toggle-inline" },
              el("input", {
                type: "checkbox",
                checked: Boolean(d.include_metadata_cache),
                onChange: (e) => {
                  d.include_metadata_cache = e.target.checked;
                  this._draftDirty = true;
                },
              }),
              el("span", { text: "同步库表元数据缓存" })
            ),
            el(
              "label",
              { className: "vcs-toggle-inline" },
              el("input", {
                type: "checkbox",
                checked: Boolean(d.ssl_verify),
                onChange: (e) => {
                  d.ssl_verify = e.target.checked;
                  this._draftDirty = true;
                  this._clearStaleTestFeedback();
                },
              }),
              el("span", { text: "校验 SSL 证书" })
            )
          ),
          el(
            "div",
            { className: "form-grid", style: { marginTop: "10px" } },
            el(
              "div",
              { className: "form-field" },
              el("label", { className: "form-label", text: "并发冲突策略" }),
              el(
                "select",
                {
                  className: "mac-input",
                  "aria-label": "并发冲突策略",
                  onChange: (e) => {
                    d.conflict_strategy = e.target.value;
                    this._draftDirty = true;
                  },
                },
                CONFLICT_OPTIONS.map((opt) => {
                  const o = el("option", { value: opt.value, text: opt.label });
                  if (d.conflict_strategy === opt.value) o.selected = true;
                  return o;
                })
              )
            ),
            el(
              "div",
              { className: "form-field" },
              el("label", {
                className: "form-label",
                text: `${d.provider.toUpperCase()} 命令路径（可执行文件或 bin 目录）`,
              }),
              el(
                "div",
                { style: { display: "flex", alignItems: "center", gap: "6px" } },
                el("input", {
                  className: "mac-input mono",
                  style: { flex: "1", minWidth: "0" },
                  value: d.cli_path,
                  placeholder:
                    d.provider === "svn"
                      ? "如 C:\\Program Files\\TortoiseSVN\\bin\\svn.exe 或 bin 目录"
                      : "如 C:\\Program Files\\Git\\cmd\\git.exe 或 bin 目录",
                  onInput: (e) => {
                    d.cli_path = e.target.value;
                    this._draftDirty = true;
                    this._clearStaleToolFeedback();
                    this._clearStaleTestFeedback();
                  },
                }),
                el("button", {
                  type: "button",
                  className: "btn btn-xs",
                  disabled: busy,
                  text: this.busyAction === "detect_tool" ? "检测中..." : "检测",
                  onClick: () => this.handleDetectTool(),
                })
              ),
              (() => {
                const fb = this.toolCheckFeedback
                  ? el("div", {
                      style: {
                        marginTop: "5px",
                        fontSize: "11.5px",
                        lineHeight: "1.45",
                        color: this.toolCheckFeedback.ok ? "var(--status-success)" : "var(--status-warn)",
                      },
                      text: this.toolCheckFeedback.message,
                    })
                  : null;
                this._toolFeedbackEl = fb;
                return fb;
              })()
            ),
            d.provider === "git"
              ? el(
                  "div",
                  { className: "form-field" },
                  el("label", { className: "form-label", text: "提交署名（可选）" }),
                  el("input", {
                    className: "mac-input",
                    value: d.author_name,
                    placeholder: "默认 Data.O.G",
                    onInput: (e) => {
                      d.author_name = e.target.value;
                      this._draftDirty = true;
                    },
                  })
                )
              : null,
            d.provider === "git"
              ? el(
                  "div",
                  { className: "form-field" },
                  el("label", { className: "form-label", text: "提交邮箱（可选）" }),
                  el("input", {
                    className: "mac-input mono",
                    value: d.author_email,
                    placeholder: "dataog@local",
                    onInput: (e) => {
                      d.author_email = e.target.value;
                      this._draftDirty = true;
                    },
                  })
                )
              : null
          )
        )
      : null;

    const testFeedback = this.lastTestResult
      ? el(
          "div",
          { className: `vcs-inline-feedback ${this.lastTestResult.ok ? "is-ok" : "is-err"}` },
          statusDot(this.lastTestResult.message || (this.lastTestResult.ok ? "连通正常" : "连接失败"), this.lastTestResult.ok ? "success" : "danger")
        )
      : null;
    this._testFeedbackEl = testFeedback;

    const discovered = Array.isArray(st.discovered_workspaces) ? st.discovered_workspaces : [];
    const discoveredSection =
      discovered.length > 1
        ? el(
            "div",
            { className: "vcs-discovered-box" },
            el("div", { className: "form-label", text: `仓库已发现的工作区（${discovered.length}，自动选用最新）` }),
            ...discovered.slice(0, 6).map((c, idx) =>
              el(
                "div",
                { className: "vcs-discovered-row" },
                el(
                  "div",
                  { style: { minWidth: "0", flex: "1" } },
                  el(
                    "div",
                    { style: { display: "flex", alignItems: "center", gap: "6px" } },
                    el("span", { className: "mono", style: { fontSize: "12px", fontWeight: "600" }, text: c.rel_path }),
                    idx === 0 ? badge("最新", "success") : null,
                    c.commit_short_revision ? badge(c.commit_short_revision, "neutral") : null
                  ),
                  el("div", {
                    className: "mono",
                    style: { fontSize: "11px", color: "var(--os-muted)" },
                    text: [c.workspace_name, c.committed_at, c.size_bytes ? formatBytes(c.size_bytes) : ""].filter(Boolean).join(" · "),
                  })
                ),
                el("button", {
                  type: "button",
                  className: "btn btn-xs",
                  text: d.remote_path === c.rel_path ? "已固定" : "固定此文件",
                  disabled: d.remote_path === c.rel_path,
                  onClick: () => {
                    d.remote_path = c.rel_path;
                    this._draftDirty = true;
                    this.render();
                  },
                })
              )
            )
          )
        : null;

    return el(
      "div",
      { className: "mac-group-box vcs-config-card" },
      el(
        "div",
        { className: "mac-section-header" },
        el("h3", { className: "mac-section-title", text: "仓库与自动保存配置" }),
        el(
          "div",
          { style: { display: "flex", alignItems: "center", gap: "8px" } },
          curTool
            ? el(
                "span",
                { title: curTool.message || "" },
                statusDot(
                  curTool.available ? `${d.provider.toUpperCase()} 已就绪` : `${d.provider.toUpperCase()} 未安装`,
                  curTool.available ? "success" : "warn"
                )
              )
            : null,
          providerSeg
        )
      ),
      el(
        "div",
        { className: "form-grid" },
        el(
          "div",
          { className: "form-field span-2" },
          el("label", { className: "form-label", text: "仓库地址" }),
          el("input", {
            className: "mac-input mono",
            value: d.repo_url,
            placeholder:
              d.provider === "git"
                ? "https://git.company.com/team/dataog-workspace.git"
                : "https://svn.company.com/svn/dataog/workspaces",
            onInput: (e) => {
              d.repo_url = e.target.value;
              this._draftDirty = true;
              this._clearStaleTestFeedback();
            },
          })
        ),
        d.provider === "git"
          ? el(
              "div",
              { className: "form-field" },
              el("label", { className: "form-label", text: "分支" }),
              el("input", {
                className: "mac-input mono",
                value: d.branch,
                placeholder: "留空自动检测默认分支",
                onInput: (e) => {
                  d.branch = e.target.value;
                  this._draftDirty = true;
                  this._clearStaleTestFeedback();
                },
              })
            )
          : null,
        el(
          "div",
          { className: `form-field ${d.provider === "svn" ? "span-2" : ""}`.trim() },
          el("label", { className: "form-label", text: "工作区路径（目录或 .dataog.db）" }),
          el("input", {
            className: "mac-input mono",
            value: d.remote_path,
            placeholder: "留空自动寻找仓库内最新工作区",
            onInput: (e) => {
              d.remote_path = e.target.value;
              this._draftDirty = true;
            },
          })
        ),
        el(
          "div",
          { className: "form-field span-2" },
          el(
            "div",
            { className: "vcs-label-row" },
            el("label", { className: "form-label", text: "认证方式" }),
            authSeg
          ),
          authFields
        )
      ),
      el("div", { className: "vcs-divider" }),
      intervalPills,
      el(
        "div",
        { className: "vcs-advanced-toggle-row" },
        el(
          "button",
          {
            type: "button",
            className: `btn btn-xs btn-ghost vcs-advanced-toggle-btn ${this.showAdvanced ? "is-open" : ""}`.trim(),
            "aria-expanded": this.showAdvanced ? "true" : "false",
            onClick: () => {
              this.showAdvanced = !this.showAdvanced;
              this.render();
            },
          },
          el("span", { className: "vcs-disclosure-chev", "aria-hidden": "true" }, svgIcon("chevronDown", 12)),
          el("span", { text: this.showAdvanced ? "收起高级选项" : "高级选项" })
        )
      ),
      advancedPanel,
      discoveredSection,
      testFeedback,
      el(
        "div",
        { className: "vcs-footer-bar" },
        el("button", {
          type: "button",
          className: "mac-btn",
          disabled: busy,
          text: this.busyAction === "test" ? "检测中..." : "测试连接",
          onClick: () => this.handleTestConnection(),
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          disabled: busy,
          text: this.busyAction === "save_sync" ? "正在同步..." : "保存并同步",
          onClick: () => this.handleSaveAndSync({ syncImmediately: true, enable: true }),
        })
      )
    );
  }

  _renderHistoryTab(st, cfg) {
    const busy = Boolean(this.busyAction);
    const revs = Array.isArray(this.historyData?.revisions) ? this.historyData.revisions : [];
    const trackedPath = this.historyData?.tracked_rel_path || st.tracked_rel_path || "";
    const events = Array.isArray(this.statusData?.recent_events) ? this.statusData.recent_events : [];

    const header = el(
      "div",
      { className: "mac-section-header" },
      el(
        "div",
        { style: { display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" } },
        el("h3", { className: "mac-section-title", text: "版本记录与回退" }),
        trackedPath ? badge(trackedPath, "neutral") : null
      ),
      el(
        "div",
        { style: { display: "flex", gap: "6px" } },
        cfg.enabled
          ? el("button", {
              type: "button",
              className: "btn btn-xs mac-btn-primary",
              disabled: busy,
              text: "立即提交",
              onClick: () => this.openForceCommitModal(),
            })
          : null,
        el("button", {
          type: "button",
          className: "btn btn-xs",
          disabled: this.historyLoading || busy || !cfg.repo_url,
          text: this.historyLoading ? "拉取中..." : "刷新历史",
          onClick: () => this.refreshHistory(true),
        })
      )
    );

    let listBody;
    if (!cfg.repo_url) {
      listBody = el("div", { className: "grid-empty", text: "请先在「同步与配置」中绑定 Git 或 SVN 仓库" });
    } else if (this.historyLoading && !revs.length) {
      listBody = el("div", { className: "grid-empty", text: "正在读取版本历史..." });
    } else if (!revs.length) {
      listBody = el("div", { className: "grid-empty", text: "暂无版本记录，点击「立即提交」生成首个版本" });
    } else {
      const isLocalRb = Boolean(this.historyData?.local_rollback_revision || st.local_rollback_revision);
      listBody = el(
        "div",
        { className: "vcs-history-list" },
        ...revs.map((r) => {
          const canRestoreCurrent = Boolean(r.is_current && st.has_local_changes && !isLocalRb);
          const rbDisabled = busy || !cfg.enabled || (Boolean(r.is_current) && !canRestoreCurrent);
          const rbLabel = r.is_current
            ? canRestoreCurrent
              ? "恢复此版本"
              : isLocalRb
              ? "本地当前"
              : "当前"
            : "回退至此版本";
          return el(
            "div",
            { className: `vcs-history-row ${r.is_current ? "is-current" : ""}` },
            el(
              "div",
              { className: "vcs-history-main" },
              el(
                "div",
                { className: "vcs-history-top" },
                badge(r.short_revision || r.revision, r.is_current ? (isLocalRb ? "warn" : "success") : "info"),
                r.is_current ? badge(isLocalRb ? "本地回退版" : "当前版本", isLocalRb ? "warn" : "success") : null,
                el("span", { className: "vcs-history-msg", text: r.message || "工作区提交" })
              ),
              el("div", {
                className: "vcs-history-sub mono",
                text: [r.author || "—", r.committed_at || "—"].join(" · "),
              })
            ),
            el("button", {
              type: "button",
              className: "btn btn-xs",
              disabled: rbDisabled,
              text: rbLabel,
              onClick: () => this.openRollbackModal(r),
            })
          );
        })
      );
    }

    const historyBox = el("div", { className: "mac-group-box vcs-history-card" }, header, listBody);

    const eventsBox = events.length
      ? el(
          "div",
          { className: "mac-group-box vcs-events-card" },
          el(
            "div",
            { className: "mac-section-header" },
            el("h3", { className: "mac-section-title", text: `近期同步记录 (${events.length})` }),
            el("button", {
              type: "button",
              className: "btn btn-xs btn-ghost",
              text: this.showEvents ? "收起" : "展开",
              onClick: () => {
                this.showEvents = !this.showEvents;
                this.render();
              },
            })
          ),
          this.showEvents
            ? el(
                "div",
                { className: "vcs-events-list" },
                ...events.slice(0, 12).map((ev) =>
                  el(
                    "div",
                    { className: "vcs-event-row" },
                    el("span", { className: `dot ${ev.status === "error" ? "dot-danger" : "dot-success"}` }),
                    el("span", { className: "mono muted", style: { fontSize: "11px", flexShrink: "0" }, text: shortTimeText(ev.ts) }),
                    ev.short_revision ? badge(ev.short_revision, "neutral") : null,
                    el("span", { className: "vcs-event-msg", text: ev.message || ev.action })
                  )
                )
              )
            : null
        )
      : null;

    return el("div", { className: "mac-section", style: { gap: "14px" } }, historyBox, eventsBox);
  }

  render() {
    this._pendingRenderAfterEdit = false;
    const cfg = this.statusData?.config || this.draft;
    const st = this.statusData?.state || {
      status: cfg.enabled ? "idle" : "disabled",
      busy: false,
      bound_workspace_id: store.state.activeWorkspace?.workspace_id || "",
      bound_workspace_name: store.state.activeWorkspace?.name || "默认工作区",
      active_matches_bound: true,
      tracked_rel_path: "",
      effective_branch: cfg.branch || "",
      current_revision: "",
      current_short_revision: "",
      has_local_changes: false,
      last_sync_at: "",
      last_commit_at: "",
      last_pull_at: "",
      last_message: "",
      last_error: "",
      discovered_workspaces: [],
    };
    const tools = this.statusData?.tools || this._localTools || {};

    const topBar = this._renderTopBar(st, cfg);

    let body;
    if (this.activeTab === "history") {
      body = this._renderHistoryTab(st, cfg);
    } else {
      body = el(
        "div",
        { className: "mac-section", style: { gap: "14px" } },
        cfg.enabled && cfg.repo_url ? this._renderHeroCard(st, cfg) : null,
        this._renderConfigCard(st, tools)
      );
    }

    clearEl(this.root, topBar, body);
  }
}
