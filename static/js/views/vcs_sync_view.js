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
  pickLocalFile,
  statusDot,
  svgIcon,
} from "../core/dom.js";
import { store } from "../core/state.js";
import { undoHub } from "../core/undo_hub.js";
import { activityMonitor, confirmProceedWithActiveTasks } from "../ui/activity_monitor.js";
import { Modal } from "../ui/modal.js";
import {
  promptRestartAfterInstall,
  triggerBackendRestart,
} from "../ui/restart_manager.js";
import { Toast } from "../ui/toast.js";
import {
  clearDistributionSessionSnooze,
  openVcsDistributionPromptModal,
} from "../ui/vcs_dist_prompt.js";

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

function sanitizeBranchBundleName(branchName, fallback = "main") {
  const raw = String(branchName || "").trim();
  let cleaned = raw.replace(/[\\/:*?"<>|\s\x00-\x1f]+/g, "_");
  cleaned = cleaned.replace(/_+/g, "_").replace(/^[._-]+|[._-]+$/g, "");
  if (!cleaned || cleaned === "." || cleaned === ".." || cleaned === ".git" || cleaned === ".svn") {
    return fallback;
  }
  return cleaned.slice(0, 64);
}

function deriveSvnBranchName(repoUrl) {
  const raw = String(repoUrl || "").trim();
  if (!raw) return "trunk";
  let pathPart = raw;
  try {
    if (/^[a-zA-Z+]+:\/\//.test(raw)) {
      const u = new URL(raw);
      pathPart = u.pathname || raw;
    }
  } catch (_e) {
    // 忽略非标准 URL，回退按分隔符解析
  }
  const segs = pathPart
    .replace(/\\/g, "/")
    .split("/")
    .map((s) => {
      try {
        return decodeURIComponent(s).trim();
      } catch (_e) {
        return s.trim();
      }
    })
    .filter(Boolean);
  if (!segs.length) return "trunk";
  const low = segs.map((s) => s.toLowerCase());
  for (const marker of ["branches", "tags"]) {
    const idx = low.indexOf(marker);
    if (idx >= 0 && idx + 1 < segs.length) {
      return sanitizeBranchBundleName(segs[idx + 1], "trunk");
    }
  }
  return "trunk";
}

function computePreviewBundlePath(draft) {
  const prov = draft?.provider || "git";
  const rawRemote = String(draft?.remote_path || "").trim().replace(/\\/g, "/").replace(/^\/+|\/+$/g, "");
  const lowRemote = rawRemote.toLowerCase();
  if (lowRemote.endsWith(".dataog.db") || lowRemote.endsWith(".db")) {
    return { isLegacyPinned: true, path: rawRemote };
  }
  const fallback = prov === "svn" ? "trunk" : "main";
  const rawBranch = String(draft?.branch || "").trim() || (prov === "svn" ? deriveSvnBranchName(draft?.repo_url) : "main");
  const bundleName = sanitizeBranchBundleName(rawBranch, fallback);
  const cleanDir = lowRemote.endsWith(".dataog.json")
    ? rawRemote.split("/").slice(0, -1).join("/")
    : rawRemote;
  let bundleDir = bundleName;
  if (cleanDir) {
    const parts = cleanDir.split("/").filter(Boolean);
    if (parts.length && parts[parts.length - 1].toLowerCase() === bundleName.toLowerCase()) {
      bundleDir = parts.join("/");
    } else {
      bundleDir = [...parts, bundleName].join("/");
    }
  }
  return { isLegacyPinned: false, path: `${bundleDir}/${bundleName}.dataog.json` };
}

function createSvgRing(percent) {
  const svgNs = "http://www.w3.org/2000/svg";
  const r = 24;
  const circ = 2 * Math.PI * r;
  const pct = Math.max(0, Math.min(100, Number(percent || 0)));
  const offset = circ * (1 - pct / 100);

  const svg = document.createElementNS(svgNs, "svg");
  svg.setAttribute("class", "vcs-progress-svg");
  svg.setAttribute("width", "60");
  svg.setAttribute("height", "60");
  svg.setAttribute("viewBox", "0 0 60 60");
  svg.setAttribute("aria-hidden", "true");

  const track = document.createElementNS(svgNs, "circle");
  track.setAttribute("class", "vcs-progress-track");
  track.setAttribute("cx", "30");
  track.setAttribute("cy", "30");
  track.setAttribute("r", String(r));
  track.setAttribute("fill", "none");
  track.setAttribute("stroke-width", "4.5");

  const bar = document.createElementNS(svgNs, "circle");
  bar.setAttribute("class", "vcs-progress-arc");
  bar.setAttribute("cx", "30");
  bar.setAttribute("cy", "30");
  bar.setAttribute("r", String(r));
  bar.setAttribute("fill", "none");
  bar.setAttribute("stroke-width", "4.5");
  bar.setAttribute("stroke-linecap", "round");
  bar.setAttribute("stroke-dasharray", circ.toFixed(2));
  bar.setAttribute("stroke-dashoffset", offset.toFixed(2));

  svg.appendChild(track);
  svg.appendChild(bar);
  return svg;
}

export class VcsSyncView {
  constructor({ onChange = null } = {}) {
    this.onChange = onChange;
    this.activeTab = "overview"; // "overview" | "distribution" | "history"
    this.loading = false;
    this.historyLoading = false;
    this.distLoading = false;
    this.distData = null;
    this.distFilter = "all"; // "all" | "update" | "plugin"
    this.showIgnoredRules = false;
    this.busyAction = "";
    this.showAdvanced = false;
    this.showEvents = false;
    this.lastTestResult = null;
    this._testFeedbackEl = null;
    this.toolCheckFeedback = null;
    this._toolFeedbackEl = null;
    this._localTools = null;
    this.liveProgress = null;
    this._progressTimer = null;
    this._progressPollToken = 0;
    this._progressFetching = false;
    this._progressSlot = null;
    this._branchPreviewEl = null;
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

  setActiveTab(tabId) {
    const valid = ["overview", "distribution", "history"];
    if (!valid.includes(tabId)) return;
    this.activeTab = tabId;
    if (tabId === "distribution") {
      this.refreshDistribution(false);
    } else if (tabId === "history" && this.statusData?.config?.repo_url) {
      this.refreshHistory(true);
    }
    this.render();
  }

  _nonSecretConfigPayload(cfg) {
    if (!cfg) return null;
    const rawInt = Number(cfg.auto_commit_interval_minutes);
    const intervalMins =
      Number.isFinite(rawInt) && rawInt >= 1 && rawInt <= 1440 ? Math.floor(rawInt) : 15;
    return {
      enabled: Boolean(cfg.enabled),
      provider: cfg.provider || "git",
      repo_url: String(cfg.repo_url || "").trim(),
      branch: String(cfg.branch || "").trim(),
      remote_path: String(cfg.remote_path || "").trim(),
      auth_mode: cfg.auth_mode || "none",
      username: String(cfg.username || "").trim(),
      clear_password: false,
      ssh_key_path: (cfg.provider || "git") === "git" ? String(cfg.ssh_key_path || "").trim() : "",
      author_name: String(cfg.author_name || "").trim(),
      author_email: String(cfg.author_email || "").trim(),
      auto_sync_enabled: cfg.auto_sync_enabled !== false,
      auto_commit_interval_minutes: intervalMins,
      auto_pull_on_startup: cfg.auto_pull_on_startup !== false,
      include_metadata_cache: cfg.include_metadata_cache !== false,
      conflict_strategy: cfg.conflict_strategy || "merge_newer",
      ssl_verify: cfg.ssl_verify !== false,
      cli_path: String(cfg.cli_path || "").trim(),
      sync_immediately: false,
    };
  }

  async onShortcutSave() {
    const enableFlag =
      this.statusData?.config?.enabled !== undefined
        ? Boolean(this.statusData.config.enabled)
        : Boolean(this.draft.enabled);
    return await this.handleSaveAndSync({
      syncImmediately: false,
      enable: enableFlag,
    });
  }

  onShortcutEscape() {
    if (this.activeTab !== "overview") {
      this.setActiveTab("overview");
      return true;
    }
    return false;
  }

  async onShortcutRefresh() {
    const cfg = this.statusData?.config || this.draft;
    if (this.activeTab === "history") {
      await this.refreshHistory(true);
      return true;
    }
    if (this.activeTab === "distribution") {
      await this.refreshDistribution(Boolean(cfg.enabled && cfg.repo_url));
      return true;
    }
    await this.refreshFromServer();
    return true;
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
    this._stopProgressPoller();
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
    if (st?.deferred_due_to_activity) return "任务运行中 · 已延后";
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
          deferred_due_to_activity: Boolean(st.deferred_due_to_activity),
          deferred_since: st.deferred_since || "",
          deferred_trigger: st.deferred_trigger || "",
          deferred_reason: st.deferred_reason || "",
          deferred_blocking_count: Number(st.deferred_blocking_count || 0),
          deferred_tasks: Array.isArray(st.deferred_tasks) ? st.deferred_tasks : [],
          last_error: st.last_error || "",
          distribution: st.distribution || null,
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
      Boolean(cur.deferred_due_to_activity) !== Boolean(summary.deferred_due_to_activity) ||
      Number(cur.deferred_blocking_count || 0) !== Number(summary.deferred_blocking_count || 0) ||
      (cur.last_error || "") !== (summary.last_error || "") ||
      Number(cur.distribution?.pending_count || 0) !== Number(summary.distribution?.pending_count || 0);
    if (differs) {
      this.refreshFromServer({ forceDraft: false, silent: true });
      if (this.activeTab === "distribution") {
        this.refreshDistribution(false);
      }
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
        this._stopProgressPoller();
      } else if (res.config.enabled && isServerBusy) {
        this._stopCountdownTicker();
        if (!this._progressTimer) {
          this._startProgressPoller(res.state.current_op || "正在同步分支工作区...");
        }
        this._zeroPollAttempts = 0;
        this._busyPollAttempts += 1;
        if (this._busyPollAttempts <= 120) {
          this._scheduleFollowupRefresh(this._busyPollAttempts <= 15 ? 2000 : 5000);
        }
      } else {
        if (!isServerBusy && !this.busyAction && this._progressTimer) {
          this._stopProgressPoller();
        }
        if (hasAutoCountdown && this._countdownSec > 0) {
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
      if (!silent && this.activeTab === "distribution") {
        this.refreshDistribution(false);
      }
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

  _applyDistributionPayload(res) {
    if (res?.distribution && typeof res.distribution === "object") {
      this.distData = res.distribution;
      if (this.statusData?.state && res.distribution.summary) {
        this.statusData.state.distribution = res.distribution.summary;
      }
    }
    if (res?.vcs_sync && typeof res.vcs_sync === "object") {
      this._pushingToStore = true;
      try {
        store.updateVcsSync(res.vcs_sync);
      } finally {
        this._pushingToStore = false;
      }
    }
    if (res?.update_summary && typeof res.update_summary === "object") {
      store.updateUpdateSummary(res.update_summary);
    }
    if (res?.plugin_summary && typeof res.plugin_summary === "object") {
      store.updatePluginSummary(res.plugin_summary);
    }
  }

  async refreshDistribution(refreshRemote = false) {
    if (this.distLoading) return;
    this.distLoading = true;
    this.render();
    try {
      const res = refreshRemote
        ? await vcsApi.refreshDistribution()
        : await vcsApi.distribution({ refresh: false });
      this._applyDistributionPayload(res);
      if (refreshRemote) {
        clearDistributionSessionSnooze();
        Toast.success(res?.message || "已刷新团队分发清单");
      }
      this.onChange?.();
    } catch (err) {
      Toast.error(err?.message || "读取团队分发清单失败");
    } finally {
      this.distLoading = false;
      this.render();
    }
  }

  async handlePublishDistPackage() {
    if (this.busyAction) return;
    const cfg = this.statusData?.config || this.draft;
    if (!cfg.enabled || !cfg.repo_url) {
      Toast.warn("请先启用并绑定 Git / SVN 仓库");
      return;
    }
    const file = await pickLocalFile(".zip,.dgp,.dogapp,.dat");
    if (!file) return;

    this.busyAction = "dist_inspect";
    this.render();
    let preview = null;
    try {
      preview = await vcsApi.inspectDistribution(file);
    } catch (err) {
      Toast.error(err?.message || "分发包签名或格式校验失败");
      return;
    } finally {
      this.busyAction = "";
      this.render();
    }

    const provLabel = String(cfg.provider || "svn").toUpperCase();
    const isUpdate = preview.kind === "update";
    const matches = Array.isArray(preview.existing_matches) ? preview.existing_matches : [];
    let note = preview.notes || preview.summary || "";
    let replaceExisting = true;

    const noteInput = el("input", {
      className: "mac-input",
      value: note,
      placeholder: "可选：填写团队推送说明（成员端弹窗直接可见）",
      maxlength: "240",
      onInput: (e) => {
        note = e.target.value;
      },
    });

    const compatText = isUpdate
      ? `同大版本 ${preview.series ? `${preview.series}.x` : ""} 底座（最低 v${preview.min_base_version || ""}）`
      : preview.max_platform_version
      ? `Data.O.G v${preview.min_platform_version} ~ v${preview.max_platform_version} · ABI v${preview.api_version}`
      : `Data.O.G v${preview.min_platform_version}+ · ABI v${preview.api_version}`;

    const body = el(
      "div",
      { className: "vcs-modal-stack" },
      el(
        "div",
        { className: "vcs-modal-summary" },
        el(
          "div",
          { className: "vcs-modal-row" },
          el("span", { className: "vcs-modal-lbl", text: "分发内容" }),
          el("strong", { text: preview.name }),
          badge(isUpdate ? "系统增量更新" : "4.0 应用插件", isUpdate ? "info" : "success"),
          badge("Ed25519 已验签", "success")
        ),
        el(
          "div",
          { className: "vcs-modal-row" },
          el("span", { className: "vcs-modal-lbl", text: "适用范围" }),
          el("span", { className: "mono", text: compatText })
        ),
        el(
          "div",
          { className: "vcs-modal-row" },
          el("span", { className: "vcs-modal-lbl", text: "仓库路径" }),
          el("span", { className: "mono", text: preview.recommended_rel_path || "_dataog_dist/" })
        ),
        el(
          "div",
          { className: "vcs-modal-row" },
          el("span", { className: "vcs-modal-lbl", text: "包体大小" }),
          el("span", { className: "mono", text: formatBytes(preview.size_bytes || 0) })
        ),
        matches.length > 0
          ? el(
              "div",
              { className: "vcs-modal-row" },
              el("span", { className: "vcs-modal-lbl", text: "已有旧版" }),
              el("span", {
                className: "mono",
                text: matches.map((m) => `v${m.version}`).join(", "),
              })
            )
          : null
      ),
      el(
        "label",
        { className: "vcs-check-row" },
        el("input", {
          type: "checkbox",
          checked: true,
          onChange: (e) => {
            replaceExisting = Boolean(e.target.checked);
          },
        }),
        el(
          "div",
          {},
          el("div", {
            style: { fontWeight: "600", fontSize: "12.5px" },
            text: isUpdate ? "替换同大版本旧更新包" : "替换同插件旧版本包",
          }),
          el("div", {
            style: { fontSize: "11px", color: "var(--os-muted)" },
            text: "推荐开启：保持仓库精简，历史版本仍保留在提交记录中",
          })
        )
      ),
      el(
        "div",
        { className: "form-field" },
        el("label", { className: "form-label", text: "推送说明" }),
        noteInput
      )
    );

    const cancelBtn = el("button", {
      type: "button",
      className: "mac-btn",
      text: "取消",
      onClick: () => Modal.close("cancel"),
    });
    const pushBtn = el("button", {
      type: "button",
      className: "mac-btn mac-btn-primary",
      autofocus: true,
      text: `推送至 ${provLabel} 仓库`,
      onClick: async () => {
        pushBtn.disabled = true;
        pushBtn.textContent = "推送中...";
        Modal.setCloseLocked(true);
        try {
          const res = await vcsApi.publishDistribution(file, {
            note: note.trim(),
            replaceExisting,
          });
          this._applyDistributionPayload(res);
          Modal.setCloseLocked(false);
          Modal.close("done");
          Toast.success(res?.message || "已推送至团队仓库");
          this.render();
          this.onChange?.();
        } catch (err) {
          Modal.setCloseLocked(false);
          pushBtn.disabled = false;
          pushBtn.textContent = `推送至 ${provLabel} 仓库`;
          Toast.error(err?.message || "推送分发包失败");
        }
      },
    });

    Modal.open({
      title: `推送${isUpdate ? "增量更新" : "应用插件"}至团队仓库`,
      width: "min(520px, 92vw)",
      body,
      footer: [cancelBtn, pushBtn],
    });
    setTimeout(() => noteInput.focus(), 40);
  }

  async handleInstallSingleDistItem(item) {
    if (!item?.rel_path || this.busyAction) return;
    this.busyAction = `dist_install:${item.rel_path}`;
    this.render();
    let restartPromptInfo = null;
    try {
      const res = await vcsApi.installDistribution([
        { rel_path: item.rel_path, sha256: item.sha256 || "" },
      ]);
      this._applyDistributionPayload(res);
      Toast.success(res?.message || `${item.name} 安装就绪`);
      this.onChange?.();
      if (res?.restart_required) {
        restartPromptInfo = {
          kind: item.kind === "update" ? "update" : "plugin",
          itemLabel: item.name || "",
          version: item.version || "",
        };
      }
    } catch (err) {
      Toast.error(err?.message || "安装失败");
    } finally {
      this.busyAction = "";
      this.render();
    }
    if (restartPromptInfo) {
      await promptRestartAfterInstall(restartPromptInfo);
    }
  }

  async handleDismissDistItem(item) {
    if (!item || this.busyAction) return;
    this.busyAction = `dist_pref:${item.item_key}`;
    this.render();
    try {
      const isNewPlugin = item.kind === "plugin" && item.action_kind === "install";
      const res = await vcsApi.setDistributionPreference({
        action: isNewPlugin ? "mute_plugin" : "dismiss_version",
        kind: item.kind,
        target_id: item.plugin_id || item.target_id,
        version: item.version,
        title: item.name,
      });
      this._applyDistributionPayload(res);
      Toast.info(res?.message || "已设置不再提示");
      this.onChange?.();
    } catch (err) {
      Toast.error(err?.message || "保存忽略设置失败");
    } finally {
      this.busyAction = "";
      this.render();
    }
  }

  async handleRestoreDistRule(rule) {
    if (!rule || this.busyAction) return;
    this.busyAction = `dist_restore:${rule.key || rule.target_id}`;
    this.render();
    try {
      const res = await vcsApi.setDistributionPreference({
        action: "restore",
        kind: rule.kind,
        target_id: rule.target_id,
        version: rule.version || "",
      });
      this._applyDistributionPayload(res);
      Toast.success(res?.message || "已恢复提醒");
      this.onChange?.();
    } catch (err) {
      Toast.error(err?.message || "恢复提醒失败");
    } finally {
      this.busyAction = "";
      this.render();
    }
  }

  async handleClearAllIgnoredRules() {
    if (this.busyAction) return;
    this.busyAction = "dist_clear_prefs";
    this.render();
    try {
      const res = await vcsApi.setDistributionPreference({ action: "clear_all" });
      this._applyDistributionPayload(res);
      Toast.success(res?.message || "已恢复全部提醒");
      this.onChange?.();
    } catch (err) {
      Toast.error(err?.message || "恢复提醒失败");
    } finally {
      this.busyAction = "";
      this.render();
    }
  }

  async handleRemoveDistItem(item) {
    if (!item?.rel_path || this.busyAction) return;
    const cfg = this.statusData?.config || this.draft;
    const provLabel = String(cfg.provider || "svn").toUpperCase();
    const ok = await Modal.confirm({
      title: "从仓库下架分发包",
      message: `确定从 ${provLabel} 仓库移除「${item.name || item.file_name}」(${item.rel_path}) 吗？其他成员下次同步后将不再看到该分发包（历史提交仍可追溯）。`,
      confirmText: "确认下架",
      danger: true,
    });
    if (!ok) return;
    this.busyAction = `dist_remove:${item.rel_path}`;
    this.render();
    try {
      const res = await vcsApi.removeDistributionItem(item.rel_path);
      this._applyDistributionPayload(res);
      Toast.success(res?.message || "已从仓库下架");
      this.onChange?.();
    } catch (err) {
      Toast.error(err?.message || "下架失败");
    } finally {
      this.busyAction = "";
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
      branch: String(d.branch || "").trim(),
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

  _startProgressPoller(initialTitle = "正在同步分支工作区...") {
    this._stopProgressPoller();
    this._progressPollToken += 1;
    const token = this._progressPollToken;
    this._progressFetching = false;
    this.liveProgress = {
      active: true,
      title: initialTitle,
      stage: "remote",
      percent: 10,
      detail: "正在连接远端仓库...",
      bundle_dir: "",
      elapsed_ms: 0,
      steps: [
        { id: "remote", label: "连接远端", status: "active" },
        { id: "shard", label: "比对分片", status: "pending" },
        { id: "merge", label: "增量合并", status: "pending" },
        { id: "commit", label: "提交变动", status: "pending" },
        { id: "finish", label: "完成同步", status: "pending" },
      ],
      diff_summary: null,
    };
    this._updateProgressSlotOnly();
    if (typeof setInterval !== "function") return;
    this._progressTimer = setInterval(async () => {
      if (token !== this._progressPollToken || this._destroyed || this._deactivated) {
        this._stopProgressPoller();
        return;
      }
      if (this._progressFetching) return;
      this._progressFetching = true;
      try {
        const res = await vcsApi.progress();
        if (token !== this._progressPollToken || this._destroyed || this._deactivated) {
          return;
        }
        if (res && typeof res === "object") {
          if (res.active) {
            this.liveProgress = res;
            this._updateProgressSlotOnly();
          } else if (this.liveProgress?.active && res.stage === "finish") {
            this.liveProgress = { ...res, active: true };
            this._updateProgressSlotOnly();
          }
        }
      } catch (_e) {
        // 忽略瞬时进度轮询误差
      } finally {
        this._progressFetching = false;
      }
    }, 350);
    this._progressTimer?.unref?.();
  }

  _stopProgressPoller() {
    this._progressPollToken += 1;
    this._progressFetching = false;
    if (this._progressTimer) {
      clearInterval(this._progressTimer);
      this._progressTimer = null;
    }
    this.liveProgress = null;
    this._updateProgressSlotOnly();
  }

  _updateProgressSlotOnly() {
    if (!this._progressSlot) return;
    clearEl(
      this._progressSlot,
      this.liveProgress ? this._renderProgressCard(this.liveProgress) : null
    );
  }

  _updateBranchPreviewInPlace() {
    if (!this._branchPreviewEl) return;
    const prev = computePreviewBundlePath(this.draft);
    this._branchPreviewEl.textContent = prev.isLegacyPinned
      ? `兼容固定单文件模式：${prev.path}`
      : `在线同步目标：${prev.path}（按分支命名多小文件分片，仅上传变动部分）`;
  }

  _renderProgressCard(prog) {
    const pct = Math.max(0, Math.min(100, Number(prog?.percent || 0)));
    const elapsedSec = `${((Number(prog?.elapsed_ms || 0)) / 1000).toFixed(1)}s`;
    const diff = prog?.diff_summary;
    const steps = Array.isArray(prog?.steps) ? prog.steps : [];

    const ringWrap = el(
      "div",
      { className: "vcs-progress-ring" },
      createSvgRing(pct),
      el("span", { className: "vcs-progress-pct mono", text: `${Math.round(pct)}%` })
    );

    const diffPills =
      diff && Number(diff.total_files || 0) > 0
        ? el(
            "div",
            { className: "vcs-progress-pills" },
            badge(`变动 ${diff.changed_count}/${diff.total_files} 分片`, "info"),
            diff.unchanged_count > 0 ? badge(`跳过 ${diff.unchanged_count} 未改动`, "success") : null,
            badge(`传输 ${formatBytes(diff.transfer_bytes || 0)}`, "neutral")
          )
        : null;

    const stepsRow = steps.length
      ? el(
          "div",
          { className: "vcs-progress-steps" },
          ...steps.map((s) =>
            el(
              "span",
              { className: `vcs-step-chip ${s.status === "done" ? "is-done" : s.status === "active" ? "is-active" : ""}`.trim() },
              el("span", { className: "vcs-step-dot" }),
              el("span", { text: s.label })
            )
          )
        )
      : null;

    return el(
      "div",
      { className: "mac-group-box vcs-progress-card" },
      el(
        "div",
        { className: "vcs-progress-main" },
        ringWrap,
        el(
          "div",
          { className: "vcs-progress-meta" },
          el(
            "div",
            { className: "vcs-progress-head" },
            el(
              "div",
              { className: "vcs-progress-title" },
              el("span", { className: "vcs-pulse-dot" }),
              el("span", { text: prog?.title || "正在同步工作区..." })
            ),
            el("span", { className: "vcs-progress-elapsed mono", text: elapsedSec })
          ),
          el("div", { className: "vcs-progress-detail", text: prog?.detail || "处理中..." }),
          diffPills,
          stepsRow
        )
      )
    );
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
      if (!this.draft.branch && (res.default_branch || res.effective_branch)) {
        this.draft.branch = res.default_branch || res.effective_branch;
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
        ? `${provLabel} ${tool.bundled ? "内置已就绪" : "已就绪"}${tool.version ? ` (${tool.version})` : ""}`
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
    if (this.busyAction) return { saved: false };
    const repo = String(this.draft.repo_url || "").trim();
    if (enable && !repo) {
      Toast.warn("请填写 Git 或 SVN 仓库地址");
      return { saved: false };
    }
    const prevCfg = this.statusData?.config
      ? this._nonSecretConfigPayload(this.statusData.config)
      : null;

    this.busyAction = syncImmediately ? "save_sync" : "save";
    this.lastTestResult = null;
    this.render();
    if (syncImmediately && enable) {
      this._startProgressPoller("正在保存并同步分支分片...");
    }
    try {
      const payload = this._buildConfigPayload({
        enabledOverride: enable,
        syncImmediately,
      });
      const res = await vcsApi.saveConfig(payload);
      this.lastTestResult = null;
      this._applyStatusResponse(res, { forceDraft: true, ackDesktopSync: true });

      if (prevCfg) {
        const nextCfg = this._nonSecretConfigPayload(res?.config || payload);
        const diffFields = [
          ["enabled", "同步开关", (v) => (v ? "已启用" : "已停用")],
          ["provider", "仓库类型", (v) => String(v || "git").toUpperCase()],
          ["repo_url", "仓库地址", (v) => compactRepoLabel(v)],
          ["branch", "分支", (v) => v || "自动"],
          ["remote_path", "存放子目录", (v) => v || "仓库根"],
          ["auth_mode", "认证方式", (v) => v || "none"],
          ["username", "用户名", (v) => v || "空"],
          ["auto_sync_enabled", "定时自动保存", (v) => (v ? "开启" : "关闭")],
          ["auto_commit_interval_minutes", "自动保存间隔", (v) => `${v} 分钟`],
          ["conflict_strategy", "冲突策略", (v) => v || "merge_newer"],
          ["auto_pull_on_startup", "启动自动拉取", (v) => (v ? "开启" : "关闭")],
          ["include_metadata_cache", "同步元数据缓存", (v) => (v ? "开启" : "关闭")],
          ["ssl_verify", "SSL 校验", (v) => (v ? "开启" : "关闭")],
          ["cli_path", "命令路径", (v) => v || "自动探测"],
        ];
        const details = [];
        for (const [key, label, fmt] of diffFields) {
          if (String(prevCfg[key] ?? "") !== String(nextCfg[key] ?? "")) {
            details.push({
              label,
              before: fmt(prevCfg[key]),
              after: fmt(nextCfg[key]),
              tone: "accent",
            });
          }
        }
        if (details.length > 0) {
          undoHub.push({
            scopeAppId: "settings",
            scopeLabel: "系统配置",
            title: "保存版本同步配置",
            summary: `${String(nextCfg.provider || "git").toUpperCase()} · ${compactRepoLabel(nextCfg.repo_url)}`,
            details,
            undo: async () => {
              const r = await vcsApi.saveConfig({ ...prevCfg, sync_immediately: false });
              this._applyStatusResponse(r, { forceDraft: true, ackDesktopSync: true });
              this.render();
              this.onChange?.();
            },
            redo: async () => {
              const r = await vcsApi.saveConfig({ ...nextCfg, sync_immediately: false });
              this._applyStatusResponse(r, { forceDraft: true, ackDesktopSync: true });
              this.render();
              this.onChange?.();
            },
          });
        }
      }

      const okMsg = res.message || (syncImmediately ? "版本同步已启用" : "版本同步配置已保存");
      Toast.success(okMsg);
      this.onChange?.();
      return { saved: true, message: okMsg, toastShown: true };
    } catch (err) {
      this.lastTestResult = null;
      Toast.error(err.message || "保存配置失败");
      await this.refreshFromServer({ forceDraft: false });
      return { saved: false };
    } finally {
      this._stopProgressPoller();
      this.busyAction = "";
      this.render();
    }
  }

  _isActiveTaskConflict(err) {
    return Boolean(err && (err.status === 409 || err.code === "ACTIVE_TASKS_RUNNING"));
  }

  async handleSyncNow(force = false) {
    if (this.busyAction) return;
    this.busyAction = "sync";
    this.render();
    this._startProgressPoller("正在同步分支分片...");
    let retryForced = false;
    try {
      const res = await vcsApi.syncNow(Boolean(force));
      this._applyStatusResponse(res, { forceDraft: false, ackDesktopSync: true });
      Toast.success(res.message || "同步完成");
      this.onChange?.();
    } catch (err) {
      if (!force && this._isActiveTaskConflict(err)) {
        this._stopProgressPoller();
        const confirmed = await confirmProceedWithActiveTasks(err, {
          title: "存在运行中的任务",
          actionLabel: "仍要同步",
          consequence: "手动同步若拉取远端新版本，将会重置已打开的应用窗口。",
        });
        if (confirmed) {
          retryForced = true;
        }
      } else {
        Toast.error(err.message || "同步失败");
        await this.refreshFromServer();
      }
    } finally {
      this._stopProgressPoller();
      this.busyAction = "";
      this.render();
    }
    if (retryForced) {
      await this.handleSyncNow(true);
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
    const executeCommit = async (forceWhenBusy = false) => {
      this.busyAction = "commit";
      this._startProgressPoller("正在按变动分片强制提交...");
      let retryForced = false;
      try {
        const payload = forceWhenBusy
          ? { message: note.trim(), force: true, force_when_busy: true }
          : { message: note.trim(), force: true };
        const res = await vcsApi.forceCommit(payload);
        this._applyStatusResponse(res, { forceDraft: false, ackDesktopSync: true });
        Modal.setCloseLocked(false);
        Modal.close("done");
        Toast.success(res.message || "已强制提交至远端仓库");
        if (this.activeTab === "history") {
          this.refreshHistory(false);
        }
        this.render();
        this.onChange?.();
        return true;
      } catch (err) {
        Modal.setCloseLocked(false);
        this._stopProgressPoller();
        if (!forceWhenBusy && this._isActiveTaskConflict(err)) {
          const confirmed = await confirmProceedWithActiveTasks(err, {
            title: "存在运行中的任务",
            actionLabel: "仍要提交",
            consequence: "强制提交若同时合并远端改动，可能会中断运行中的任务并重置应用窗口。",
          });
          if (confirmed) {
            retryForced = true;
          }
        } else {
          submitBtn.disabled = false;
          submitBtn.textContent = "强制提交";
          Toast.error(err.message || "强制提交失败");
        }
      } finally {
        this._stopProgressPoller();
        this.busyAction = "";
        if (!retryForced) this.render();
      }
      if (retryForced) {
        return await executeCommit(true);
      }
      return false;
    };

    const submitBtn = el("button", {
      type: "button",
      className: "mac-btn mac-btn-primary",
      text: "强制提交",
      onClick: async () => {
        submitBtn.disabled = true;
        submitBtn.textContent = "提交中...";
        Modal.setCloseLocked(true);
        await executeCommit(false);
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
    const executeRollback = async (force = false) => {
      this.busyAction = "rollback";
      this._startProgressPoller(`正在回退至版本 ${rev.short_revision || rev.revision}...`);
      let retryForced = false;
      try {
        const res = await vcsApi.rollback(
          {
            revision: rev.revision,
            push_as_new_commit: pushAsNew,
            message: note.trim(),
          },
          force
        );
        this._applyStatusResponse(res, { forceDraft: false });
        Modal.setCloseLocked(false);
        Modal.close("done");
        Toast.success(res.message || "版本回退完成");
        this.refreshHistory(false);
        this.render();
        this.onChange?.();
        return true;
      } catch (err) {
        Modal.setCloseLocked(false);
        this._stopProgressPoller();
        if (!force && this._isActiveTaskConflict(err)) {
          const confirmed = await confirmProceedWithActiveTasks(err, {
            title: "存在运行中的任务",
            actionLabel: "仍要回退",
            consequence: "版本回退将替换本地工作区数据库并重置已打开的应用窗口。",
          });
          if (confirmed) {
            retryForced = true;
          }
        } else {
          confirmBtn.disabled = false;
          confirmBtn.textContent = "确认回退";
          Toast.error(err.message || "版本回退失败");
        }
      } finally {
        this._stopProgressPoller();
        this.busyAction = "";
        if (!retryForced) this.render();
      }
      if (retryForced) {
        return await executeRollback(true);
      }
      return false;
    };

    const confirmBtn = el("button", {
      type: "button",
      className: "mac-btn mac-btn-primary",
      text: "确认回退",
      onClick: async () => {
        confirmBtn.disabled = true;
        confirmBtn.textContent = "回退中...";
        Modal.setCloseLocked(true);
        await executeRollback(false);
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
    const pendingDistCount = Number(
      this.distData?.summary?.pending_count ?? st.distribution?.pending_count ?? 0
    );

    const switcher = el(
      "div",
      { className: "seg-group" },
      [
        { id: "overview", label: "同步与配置" },
        { id: "distribution", label: "团队分发", count: pendingDistCount },
        { id: "history", label: "版本历史" },
      ].map((tab) =>
        el(
          "button",
          {
            type: "button",
            className: `seg-btn ${this.activeTab === tab.id ? "is-active" : ""}`,
            onClick: () => {
              this.activeTab = tab.id;
              if (tab.id === "history" && cfg.repo_url) {
                this.refreshHistory(true);
              } else if (tab.id === "distribution") {
                this.refreshDistribution(false);
              }
              this.render();
            },
          },
          el("span", { text: tab.label }),
          tab.count > 0
            ? el("span", { className: "vcs-tab-count mono", text: String(tab.count) })
            : null
        )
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
          disabled: this.loading || this.distLoading || busy,
          text: this.loading || this.distLoading ? "刷新中..." : "刷新",
          onClick: () => {
            if (this.activeTab === "history") {
              this.refreshHistory(true);
            } else if (this.activeTab === "distribution") {
              this.refreshDistribution(Boolean(cfg.enabled && cfg.repo_url));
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
                const doSwitch = async (force = false) => {
                  try {
                    const res = await workspaceApi.switchTo(st.bound_workspace_id, force);
                    store.updateWorkspaces(res.active_workspace, res.workspaces, res.bootstrap);
                    Toast.success(res.message || "已切换");
                    this.refreshFromServer();
                  } catch (err) {
                    if (!force && this._isActiveTaskConflict(err)) {
                      const confirmed = await confirmProceedWithActiveTasks(err, {
                        title: "切换同步工作区",
                        actionLabel: "仍要切换",
                        consequence: "切换工作区将重置已打开的应用窗口并可能中断运行中的任务。",
                      });
                      if (confirmed) {
                        await doSwitch(true);
                      }
                      return;
                    }
                    Toast.error(err.message);
                  }
                };
                await doSwitch(false);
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
            st.effective_branch || cfg.branch ? st.effective_branch || cfg.branch : "",
            st.tracked_rel_path || "分支分片同步",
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

    const diffSummary = st.last_diff_summary;
    const commitSubText =
      diffSummary && Number(diffSummary.total_files || 0) > 0
        ? `仅传 ${diffSummary.changed_count}/${diffSummary.total_files} 分片 · ${formatBytes(diffSummary.transfer_bytes || 0)}`
        : st.last_pull_at
        ? `拉取 ${shortTimeText(st.last_pull_at)}`
        : "零密钥分片同步";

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
        el("div", { className: "vcs-kpi-sub mono", title: commitSubText, text: commitSubText })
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

    const distPending = Number(st.distribution?.pending_count || 0);
    const distBanner =
      distPending > 0
        ? el(
            "div",
            { className: "vcs-dist-banner" },
            el(
              "div",
              { style: { display: "flex", alignItems: "center", gap: "8px", minWidth: "0" } },
              svgIcon("download", 14),
              el("span", {
                text: `团队仓库发现 ${distPending} 项与当前版本兼容的新更新或插件`,
              })
            ),
            el(
              "div",
              { style: { display: "flex", gap: "6px", flexShrink: "0" } },
              el("button", {
                type: "button",
                className: "btn btn-xs mac-btn-primary",
                disabled: busy,
                text: "查看并安装",
                onClick: () => {
                  const items = st.distribution?.pending_items || [];
                  if (items.length) {
                    clearDistributionSessionSnooze();
                    openVcsDistributionPromptModal({
                      items,
                      provider: cfg.provider || "svn",
                      autoTriggered: false,
                      onAfterChange: () => this.refreshFromServer({ forceDraft: false, silent: true }),
                    });
                  } else {
                    this.setActiveTab("distribution");
                  }
                },
              }),
              el("button", {
                type: "button",
                className: "btn btn-xs",
                text: "管理分发",
                onClick: () => this.setActiveTab("distribution"),
              })
            )
          )
        : null;

    const deferredBlockingN = Number(st.deferred_blocking_count || 0);
    const deferredPill = st.deferred_due_to_activity
      ? el(
          "div",
          { className: "vcs-deferred-pill" },
          el(
            "div",
            { className: "vcs-deferred-pill-left" },
            el("span", { className: "dot dot-warn" }),
            el("span", {
              text:
                deferredBlockingN > 0
                  ? `已为 ${deferredBlockingN} 个运行任务安全延后 · 空闲后自动补同步`
                  : "已为运行中任务安全延后 · 空闲后自动补同步",
            })
          ),
          el("button", {
            type: "button",
            className: "btn btn-xs",
            text: "活动监视器",
            onClick: () => activityMonitor.open("tasks"),
          })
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
          onClick: () => this.setActiveTab("distribution"),
        },
        svgIcon("send", 14),
        el("span", { text: "团队分发" })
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

    return el(
      "div",
      { className: "mac-group-box vcs-hero-card" },
      bridge,
      kpis,
      deferredPill,
      distBanner,
      localRbPill,
      errPill,
      actions
    );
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
                      ? tools?.svn?.bundled
                        ? "留空自动使用程序内置 SVN（也可填写其他 svn.exe 或 bin 目录）"
                        : "留空自动探测本机或内置 SVN（也可填写 svn.exe 或 bin 目录）"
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

    const previewInfo = computePreviewBundlePath(d);
    this._branchPreviewEl = el("div", {
      className: "vcs-branch-preview mono",
      text: previewInfo.isLegacyPinned
        ? `兼容固定单文件模式：${previewInfo.path}`
        : `在线同步目标：${previewInfo.path}（按分支命名多小文件分片，仅上传变动部分）`,
    });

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
                  curTool.available
                    ? `${d.provider.toUpperCase()} ${curTool.bundled ? "内置已就绪" : "已就绪"}`
                    : `${d.provider.toUpperCase()} 未安装`,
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
                : "https://svn.company.com/svn/dataog/trunk",
            onInput: (e) => {
              d.repo_url = e.target.value;
              this._draftDirty = true;
              this._clearStaleTestFeedback();
              this._updateBranchPreviewInPlace();
            },
          })
        ),
        el(
          "div",
          { className: "form-field" },
          el("label", {
            className: "form-label",
            text: d.provider === "git" ? "分支（决定在线文件名）" : "分支名（决定在线文件名）",
          }),
          el("input", {
            className: "mac-input mono",
            value: d.branch,
            placeholder:
              d.provider === "git"
                ? "留空自动检测默认分支（如 main）"
                : "留空默认 trunk（或自动识别 branches/tags）",
            onInput: (e) => {
              d.branch = e.target.value;
              this._draftDirty = true;
              this._clearStaleTestFeedback();
              this._updateBranchPreviewInPlace();
            },
          })
        ),
        el(
          "div",
          { className: "form-field" },
          el("label", { className: "form-label", text: "存放子目录（可选）" }),
          el("input", {
            className: "mac-input mono",
            value: d.remote_path,
            placeholder: "留空默认置于仓库根/<分支名>/",
            onInput: (e) => {
              d.remote_path = e.target.value;
              this._draftDirty = true;
              this._updateBranchPreviewInPlace();
            },
          })
        ),
        el(
          "div",
          { className: "form-field span-2" },
          this._branchPreviewEl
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

  _renderDistributionTab(st, cfg) {
    const busy = Boolean(this.busyAction) || Boolean(st.busy);
    const provLabel = String(cfg.provider || "svn").toUpperCase();
    const enabled = Boolean(cfg.enabled && cfg.repo_url);
    const data = this.distData || {
      repo_enabled: enabled,
      provider: cfg.provider || "svn",
      dist_dir: "_dataog_dist",
      current_running_version: store.state.version || "",
      current_base_version: store.state.updateSummary?.base_version || store.state.version || "",
      current_series: store.state.updateSummary?.series || "",
      summary: st.distribution || { pending_count: 0, total_count: 0, ignored_count: 0 },
      pending_items: [],
      ignored_items: [],
      all_items: [],
      invalid_items: [],
      ignored_rules: [],
    };
    const summary = data.summary || {};
    const pendingItems = Array.isArray(data.pending_items) ? data.pending_items : [];
    const allItems = Array.isArray(data.all_items) ? data.all_items : [];
    const invalidItems = Array.isArray(data.invalid_items) ? data.invalid_items : [];
    const ignoredRules = Array.isArray(data.ignored_rules) ? data.ignored_rules : [];
    const needRestart = Boolean(data.update_restart_required || data.plugin_restart_required);

    if (!enabled) {
      return el(
        "div",
        { className: "mac-group-box vcs-dist-empty-card" },
        el("div", { className: "vcs-dist-empty-icon" }, svgIcon("send", 22)),
        el("div", { className: "vcs-dist-empty-title", text: "启用仓库同步后即可开启团队分发" }),
        el("div", {
          className: "vcs-dist-empty-sub",
          text: "绑定 SVN 或 Git 仓库后，可向同仓库成员一键推送同版本增量更新包与应用插件。",
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: "前往配置仓库",
          onClick: () => this.setActiveTab("overview"),
        })
      );
    }

    const kpiGrid = el(
      "div",
      { className: "vcs-dist-kpi-grid" },
      el(
        "div",
        { className: "vcs-kpi-tile" },
        el("div", { className: "vcs-kpi-lbl", text: "待本机安装" }),
        el("div", { className: "vcs-kpi-val mono", text: String(pendingItems.length) }),
        el("div", {
          className: "vcs-kpi-sub",
          text: pendingItems.length > 0 ? "已通过签名与兼容校验" : "当前已是最新",
        })
      ),
      el(
        "div",
        { className: "vcs-kpi-tile" },
        el("div", { className: "vcs-kpi-lbl", text: "仓库已发布" }),
        el("div", { className: "vcs-kpi-val mono", text: String(allItems.length) }),
        el("div", {
          className: "vcs-kpi-sub mono",
          text: `${data.dist_dir || "_dataog_dist"}/`,
        })
      ),
      el(
        "div",
        { className: "vcs-kpi-tile" },
        el("div", { className: "vcs-kpi-lbl", text: "当前底座系列" }),
        el("div", {
          className: "vcs-kpi-val mono",
          text: data.current_series
            ? `${data.current_series}.x`
            : `v${data.current_base_version || store.state.version || ""}`,
        }),
        el("div", {
          className: "vcs-kpi-sub mono",
          text: `运行 v${data.current_running_version || store.state.version || ""}`,
        })
      )
    );

    const actionRow = el(
      "div",
      { className: "vcs-action-bar" },
      el(
        "button",
        {
          type: "button",
          className: "mac-btn mac-btn-primary",
          disabled: busy,
          onClick: () => this.handlePublishDistPackage(),
        },
        svgIcon("upload", 14),
        el("span", {
          text: this.busyAction === "dist_inspect" ? "验签中..." : "推送更新 / 插件",
        })
      ),
      el(
        "button",
        {
          type: "button",
          className: "mac-btn",
          disabled: busy || this.distLoading,
          onClick: () => this.refreshDistribution(true),
        },
        svgIcon("refresh", 14),
        el("span", { text: this.distLoading ? "检查中..." : "检查远端更新" })
      ),
      pendingItems.length > 0
        ? el(
            "button",
            {
              type: "button",
              className: "mac-btn",
              disabled: busy,
              onClick: () => {
                clearDistributionSessionSnooze();
                openVcsDistributionPromptModal({
                  items: pendingItems,
                  provider: cfg.provider || "svn",
                  autoTriggered: false,
                  onAfterChange: () => this.refreshDistribution(false),
                });
              },
            },
            svgIcon("download", 14),
            el("span", {
              text: pendingItems.length > 1 ? `全部安装 (${pendingItems.length})` : "弹窗安装",
            })
          )
        : null,
      needRestart
        ? el(
            "button",
            {
              type: "button",
              className: "mac-btn",
              style: { marginLeft: "auto" },
              onClick: () => triggerBackendRestart({ reason: "vcs_dist_tab_restart" }),
            },
            svgIcon("refresh", 13),
            el("span", { text: "重启生效" })
          )
        : null
    );

    const heroCard = el("div", { className: "mac-group-box vcs-hero-card" }, kpiGrid, actionRow);

    const pendingCard =
      pendingItems.length > 0
        ? el(
            "div",
            { className: "mac-group-box vcs-history-card" },
            el(
              "div",
              { className: "mac-section-header" },
              el("h3", { className: "mac-section-title", text: `可安装的更新与插件 (${pendingItems.length})` }),
              badge("同版本兼容 · 已验签", "success")
            ),
            el(
              "div",
              { className: "vcs-history-list" },
              ...pendingItems.map((item) => {
                const isUpd = item.kind === "update";
                const isUpg = item.action_kind === "upgrade";
                const verLabel = item.current_version
                  ? `v${item.current_version} → v${item.version}`
                  : `v${item.version}`;
                const installingThis = this.busyAction === `dist_install:${item.rel_path}`;
                return el(
                  "div",
                  { className: "vcs-history-row vcs-dist-row" },
                  el(
                    "span",
                    {
                      className: `vcs-dist-type-icon ${isUpd ? "is-update" : "is-plugin"}`,
                      "aria-hidden": "true",
                    },
                    svgIcon(isUpd ? "download" : "plug", 15)
                  ),
                  el(
                    "div",
                    { className: "vcs-history-main" },
                    el(
                      "div",
                      { className: "vcs-history-top" },
                      el("strong", { className: "vcs-dist-name", text: item.name }),
                      badge(isUpd ? "系统更新" : isUpg ? "插件升级" : "新插件", isUpd ? "info" : isUpg ? "warn" : "success"),
                      badge(verLabel, "neutral")
                    ),
                    item.release_note || item.summary
                      ? el("div", {
                          className: "vcs-dist-note",
                          text: item.release_note || item.summary,
                        })
                      : null,
                    el("div", {
                      className: "vcs-history-sub mono",
                      text: [
                        formatBytes(item.size_bytes || 0),
                        item.published_by ? `推送 ${item.published_by}` : "",
                        item.published_at ? shortTimeText(item.published_at) : "",
                      ]
                        .filter(Boolean)
                        .join(" · "),
                    })
                  ),
                  el(
                    "div",
                    { className: "vcs-dist-row-actions" },
                    el("button", {
                      type: "button",
                      className: "btn btn-xs mac-btn-primary",
                      disabled: busy,
                      text: installingThis ? "安装中..." : isUpd ? "立即更新" : "立即安装",
                      onClick: () => this.handleInstallSingleDistItem(item),
                    }),
                    el("button", {
                      type: "button",
                      className: "btn btn-xs btn-ghost",
                      disabled: busy,
                      text: "不再提示",
                      onClick: () => this.handleDismissDistItem(item),
                    })
                  )
                );
              })
            )
          )
        : null;

    const filteredItems = allItems.filter((it) => this.distFilter === "all" || it.kind === this.distFilter);
    const filterSeg = el(
      "div",
      { className: "vcs-pill-group" },
      [
        { id: "all", label: `全部 (${allItems.length})` },
        { id: "update", label: `更新 (${allItems.filter((x) => x.kind === "update").length})` },
        { id: "plugin", label: `插件 (${allItems.filter((x) => x.kind === "plugin").length})` },
      ].map((f) =>
        el("button", {
          type: "button",
          className: `filter-pill ${this.distFilter === f.id ? "is-active" : ""}`.trim(),
          text: f.label,
          onClick: () => {
            this.distFilter = f.id;
            this.render();
          },
        })
      )
    );

    const stateBadgeFor = (item) => {
      if (item.install_state === "pending_restart") return badge("待重启生效", "warn");
      if (item.install_state === "up_to_date") return badge("已是最新", "success");
      if (item.install_state === "incompatible") return badge("跨版本不兼容", "neutral");
      if (item.install_state === "pending_uninstall") return badge("待卸载", "neutral");
      if (item.ignored) return badge(item.ignore_scope === "plugin" ? "已忽略此插件" : "已忽略此版本", "neutral");
      if (item.superseded) return badge("已有更高版", "neutral");
      return badge(item.kind === "update" ? "可更新" : item.action_kind === "upgrade" ? "可升级" : "可安装", "info");
    };

    const catalogList = filteredItems.length
      ? el(
          "div",
          { className: "vcs-history-list" },
          ...filteredItems.map((item) => {
            const isUpd = item.kind === "update";
            const canInstall = item.install_state === "available" && item.compatible;
            const installingThis = this.busyAction === `dist_install:${item.rel_path}`;
            return el(
              "div",
              { className: "vcs-history-row vcs-dist-row" },
              el(
                "span",
                {
                  className: `vcs-dist-type-icon ${isUpd ? "is-update" : "is-plugin"}`,
                  "aria-hidden": "true",
                },
                svgIcon(isUpd ? "download" : "plug", 14)
              ),
              el(
                "div",
                { className: "vcs-history-main" },
                el(
                  "div",
                  { className: "vcs-history-top" },
                  el("span", { className: "vcs-dist-name", text: item.name }),
                  badge(`v${item.version}`, "neutral"),
                  stateBadgeFor(item)
                ),
                el("div", {
                  className: "vcs-history-sub mono",
                  title: item.compatibility_message || item.rel_path,
                  text: [
                    item.rel_path,
                    formatBytes(item.size_bytes || 0),
                    item.install_state === "incompatible"
                      ? item.compatibility_message
                      : item.published_by
                      ? `推送 ${item.published_by}`
                      : item.source_channel === "manual_repo"
                      ? "手工放入仓库"
                      : "",
                  ]
                    .filter(Boolean)
                    .join(" · "),
                })
              ),
              el(
                "div",
                { className: "vcs-dist-row-actions" },
                item.ignored
                  ? el("button", {
                      type: "button",
                      className: "btn btn-xs",
                      disabled: busy,
                      text: "恢复提示",
                      onClick: () =>
                        this.handleRestoreDistRule({
                          kind: item.kind,
                          target_id: item.plugin_id || item.target_id,
                          version: item.ignore_scope === "plugin" ? "" : item.version,
                        }),
                    })
                  : null,
                canInstall
                  ? el("button", {
                      type: "button",
                      className: "btn btn-xs",
                      disabled: busy,
                      text: installingThis ? "安装中..." : isUpd ? "更新" : "安装",
                      onClick: () => this.handleInstallSingleDistItem(item),
                    })
                  : null,
                item.install_state === "pending_restart"
                  ? el("button", {
                      type: "button",
                      className: "btn btn-xs mac-btn-primary",
                      text: "重启",
                      onClick: () => triggerBackendRestart({ reason: "vcs_dist_item_restart" }),
                    })
                  : null,
                el("button", {
                  type: "button",
                  className: "btn btn-xs btn-ghost",
                  disabled: busy,
                  title: "从仓库下架此分发包",
                  text: "下架",
                  onClick: () => this.handleRemoveDistItem(item),
                })
              )
            );
          })
        )
      : el(
          "div",
          { className: "grid-empty", style: { padding: "24px 16px" } },
          el("div", {
            style: { marginBottom: "6px", fontWeight: "500" },
            text: this.distLoading ? "正在扫描仓库分发目录..." : "仓库中暂无已发布的更新包或插件包",
          }),
          el("div", {
            className: "mono muted",
            style: { fontSize: "11.5px" },
            text: `点击上方「推送更新 / 插件」，或直接通过 ${provLabel} 将签名包放入 _dataog_dist/updates/、_dataog_dist/plugins/`,
          })
        );

    const catalogCard = el(
      "div",
      { className: "mac-group-box vcs-history-card" },
      el(
        "div",
        { className: "mac-section-header" },
        el("h3", { className: "mac-section-title", text: `仓库分发清单 (${allItems.length})` }),
        filterSeg
      ),
      catalogList,
      el("div", {
        className: "vcs-dist-convention-foot mono",
        text: `双轨约定目录：_dataog_dist/updates/（增量包） · _dataog_dist/plugins/（应用插件），手工提交同样自动验签识别`,
      })
    );

    const invalidCard =
      invalidItems.length > 0
        ? el(
            "div",
            { className: "mac-group-box vcs-events-card" },
            el(
              "div",
              { className: "mac-section-header" },
              el("h3", { className: "mac-section-title", text: `未通过签名校验的文件 (${invalidItems.length})` }),
              badge("已自动拦截", "danger")
            ),
            el(
              "div",
              { className: "vcs-history-list" },
              ...invalidItems.map((inv) =>
                el(
                  "div",
                  { className: "vcs-history-row" },
                  el(
                    "div",
                    { className: "vcs-history-main" },
                    el("div", { className: "mono", style: { fontSize: "12px", fontWeight: "600" }, text: inv.rel_path }),
                    el("div", { className: "vcs-history-sub", text: inv.reason || "签名或格式无效" })
                  ),
                  el("button", {
                    type: "button",
                    className: "btn btn-xs btn-ghost",
                    disabled: busy,
                    text: "移除",
                    onClick: () => this.handleRemoveDistItem(inv),
                  })
                )
              )
            )
          )
        : null;

    const ignoredCard =
      ignoredRules.length > 0
        ? el(
            "div",
            { className: "mac-group-box vcs-events-card" },
            el(
              "div",
              { className: "mac-section-header" },
              el("h3", { className: "mac-section-title", text: `已设为不再提示 (${ignoredRules.length})` }),
              el(
                "div",
                { style: { display: "flex", gap: "6px" } },
                el("button", {
                  type: "button",
                  className: "btn btn-xs btn-ghost",
                  disabled: busy,
                  text: "全部恢复",
                  onClick: () => this.handleClearAllIgnoredRules(),
                }),
                el("button", {
                  type: "button",
                  className: "btn btn-xs btn-ghost",
                  text: this.showIgnoredRules ? "收起" : "展开",
                  onClick: () => {
                    this.showIgnoredRules = !this.showIgnoredRules;
                    this.render();
                  },
                })
              )
            ),
            this.showIgnoredRules
              ? el(
                  "div",
                  { className: "vcs-history-list" },
                  ...ignoredRules.map((rule) =>
                    el(
                      "div",
                      { className: "vcs-history-row" },
                      el(
                        "div",
                        { className: "vcs-history-main" },
                        el(
                          "div",
                          { className: "vcs-history-top" },
                          el("span", { style: { fontWeight: "500", fontSize: "12.5px" }, text: rule.title }),
                          badge(rule.scope === "plugin" ? "整插件静默" : `跳过 v${rule.version}`, "neutral")
                        ),
                        rule.dismissed_at
                          ? el("div", { className: "vcs-history-sub mono", text: `忽略于 ${rule.dismissed_at}` })
                          : null
                      ),
                      el("button", {
                        type: "button",
                        className: "btn btn-xs",
                        disabled: busy,
                        text: "恢复提示",
                        onClick: () => this.handleRestoreDistRule(rule),
                      })
                    )
                  )
                )
              : null
          )
        : null;

    return el(
      "div",
      { className: "mac-section", style: { gap: "14px" } },
      heroCard,
      pendingCard,
      catalogCard,
      invalidCard,
      ignoredCard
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
    this._progressSlot = el(
      "div",
      { className: "vcs-progress-slot" },
      this.liveProgress ? this._renderProgressCard(this.liveProgress) : null
    );

    let body;
    if (this.activeTab === "history") {
      body = el(
        "div",
        { className: "mac-section", style: { gap: "14px" } },
        this._progressSlot,
        this._renderHistoryTab(st, cfg)
      );
    } else if (this.activeTab === "distribution") {
      body = el(
        "div",
        { className: "mac-section", style: { gap: "14px" } },
        this._progressSlot,
        this._renderDistributionTab(st, cfg)
      );
    } else {
      body = el(
        "div",
        { className: "mac-section", style: { gap: "14px" } },
        this._progressSlot,
        cfg.enabled && cfg.repo_url ? this._renderHeroCard(st, cfg) : null,
        this._renderConfigCard(st, tools)
      );
    }

    clearEl(this.root, topBar, body);
  }
}
