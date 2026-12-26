/**
 * Data.O.G 前端全局运行时活动感知与心跳中枢 (activity_hub.js)
 *
 * 职责：
 * 1. 自动汇聚本地在途 HTTP/SSE 请求、TaskActivityBar 受管任务与显式前端租约；
 * 2. 跟踪桌面已打开/最小化/焦点应用窗口（仅展示信息，绝不阻断版本自动同步）；
 * 3. 向后端 `/api/platform/activity/heartbeat` 静默上报活跃前端租约与窗口列表；
 * 4. 在后台任务运行期间缓存延后的工作区重载请求 (`pendingWorkspaceReload`)，待任务归零后平滑触发；
 * 5. 供菜单栏实时胶囊、活动监视器面板与外部 4.0 插件共同消费（自动派生至 frontend_api.d.ts）。
 */

import { registerHttpActivityHooks } from "./http.js";
import { activityApi } from "./platform_api.js";

const SUMMARY_POLL_MS = 4000;
const SNAPSHOT_POLL_MS = 2000;
const HEARTBEAT_INTERVAL_MS = 5000;
const HEARTBEAT_TTL_SEC = 15;
const SLOW_GET_THRESHOLD_MS = 500;

export const SOURCE_LABELS = {
  explorer: "数据探查",
  data_explorer: "数据探查",
  standard: "数据落标",
  standard_migrator: "数据落标",
  comparator: "多维比对",
  cross_comparator: "多维比对",
  polyglot: "方言转换",
  ddl_translator: "方言转换",
  ai_assistant: "AI 助手",
  data_migrator: "数据迁移",
  toolkit: "工具箱",
  cbhb: "定制工具",
  settings: "系统配置",
  platform: "平台底座",
};

function createClientTabId() {
  const rand = Math.random().toString(36).slice(2, 8);
  return `tab_${Date.now().toString(36)}_${rand}`;
}

function createLeaseId(prefix = "fe_lease") {
  const rand = Math.random().toString(36).slice(2, 8);
  return `${prefix}_${Date.now().toString(36)}_${rand}`;
}

export function resolveSourceLabel(source, fallback = "", getAppTitle = null) {
  const key = String(source || "").trim().toLowerCase();
  if (!key) return fallback || "平台底座";
  if (SOURCE_LABELS[key]) return SOURCE_LABELS[key];
  if (typeof getAppTitle === "function") {
    try {
      const title = getAppTitle(key);
      if (title && title !== "桌面") return title;
    } catch (_e) {
      // ignore
    }
  }
  return fallback || key;
}

function describeHttpActivity(req) {
  const path = String(req.url || "");
  if (req.kind === "sse_post" || req.kind === "sse_get") {
    if (path.includes("/chat")) return "AI 对话流式输出";
    if (path.includes("/reconcile")) return "数据对账实时推送";
    if (path.includes("/jobs/")) return "迁移作业实时事件";
    return "流式任务进行中";
  }
  if (req.kind === "xhr_upload" || req.kind === "fetch_upload") {
    return "文件上传处理中";
  }
  if (req.kind === "download") {
    return "文件导出下载中";
  }
  if (path.includes("/query/")) return "SQL 查询执行中";
  if (path.includes("/metadata/")) return "元数据采集刷新";
  if (path.includes("/llm/")) return "AI 模型调用中";
  if (path.includes("/standards/")) return "数据标准处理";
  if (path.includes("/workspaces/")) return "工作区变更操作";
  if (path.includes("/diagnostics/benchmark")) return "全栈基准测试";
  if (path.includes("/jobs/start")) return "启动数据作业";
  if (path.includes("/preflight")) return "执行前预检";
  if (path.includes("/execute")) return "任务执行中";
  const tail = path.split("/").filter(Boolean).slice(-2).join("/");
  return `${req.method} ${tail || "/api"}`;
}

function isDocumentHidden() {
  try {
    return Boolean(typeof document !== "undefined" && document.hidden);
  } catch (_e) {
    return false;
  }
}

export class ActivityHub {
  constructor() {
    this.clientId = createClientTabId();
    this._httpInFlight = new Map();
    this._taskBarRuns = new Map();
    this._leases = new Map();
    this._openApps = [];
    this._openAppsSig = "";
    this._pendingWorkspaceReload = null;
    this._backendSummary = null;
    this._backendSnapshot = null;
    this._authorized = false;
    this._panelOpen = false;
    this._wasBlocking = false;
    this._lastHeartbeatBusy = false;

    this._summaryTimer = null;
    this._snapshotTimer = null;
    this._heartbeatTimer = null;
    this._slowGetTimers = new Map();
    this._summaryInFlight = false;
    this._snapshotInFlight = false;
    this._heartbeatInFlight = false;
    this._heartbeatPending = false;

    this._hooks = {
      getActiveApp: null,
      getAppTitle: null,
      applyPendingWorkspaceReload: null,
    };

    this._listeners = new Set();
    this._idleListeners = new Set();
    this._attached = false;

    this._onVisibilityChange = () => {
      if (!this._authorized) return;
      if (!isDocumentHidden()) {
        this.refreshSummary();
        if (this._panelOpen) {
          this.refreshSnapshot(false);
        }
      }
      this._syncTimers();
    };
  }

  attach(hooks = {}) {
    this._hooks = { ...this._hooks, ...(hooks || {}) };
    registerHttpActivityHooks({
      onStart: (meta) => this._onHttpStart(meta),
      onEnd: (res) => this._onHttpEnd(res),
      getActiveApp: () => this._hooks.getActiveApp?.() || "",
    });
    if (!this._attached && typeof document !== "undefined" && typeof document.addEventListener === "function") {
      document.addEventListener("visibilitychange", this._onVisibilityChange);
      this._attached = true;
    }
    return this;
  }

  onChange(fn) {
    if (typeof fn !== "function") return () => {};
    this._listeners.add(fn);
    return () => this._listeners.delete(fn);
  }

  onIdle(fn) {
    if (typeof fn !== "function") return () => {};
    this._idleListeners.add(fn);
    return () => this._idleListeners.delete(fn);
  }

  _emit(reason = "update") {
    const state = this.getSummaryState();
    for (const fn of this._listeners) {
      try {
        fn(state, reason);
      } catch (_e) {
        // 忽略单个监听异常
      }
    }
  }

  _emitIdle() {
    for (const fn of this._idleListeners) {
      try {
        fn();
      } catch (_e) {
        // 忽略单个空闲回调异常
      }
    }
  }

  _isHttpEntryBlocking(entry, nowMs = Date.now()) {
    if (!entry) return false;
    if (entry.isStreaming || entry.isMutating) return true;
    return nowMs - entry.startedAt >= SLOW_GET_THRESHOLD_MS;
  }

  _onHttpStart(meta) {
    if (!meta?.reqId) return;
    const source = String(meta.sourceApp || "").trim().toLowerCase() || "platform";
    const entry = {
      reqId: meta.reqId,
      method: meta.method || "GET",
      url: meta.url || "",
      kind: meta.kind || "fetch",
      taskId: meta.taskId || "",
      source,
      sourceLabel: resolveSourceLabel(source, "", this._hooks.getAppTitle),
      title: describeHttpActivity(meta),
      isStreaming: Boolean(meta.isStreaming),
      isMutating: Boolean(meta.isMutating),
      startedAt: Number(meta.startedAt || Date.now()),
    };
    this._httpInFlight.set(entry.reqId, entry);

    if (!entry.isStreaming && !entry.isMutating && typeof setTimeout === "function") {
      const t = setTimeout(() => {
        this._slowGetTimers.delete(entry.reqId);
        if (this._httpInFlight.has(entry.reqId)) {
          this._handleLocalActivityChanged("http_slow");
        }
      }, SLOW_GET_THRESHOLD_MS + 20);
      t?.unref?.();
      this._slowGetTimers.set(entry.reqId, t);
    } else {
      this._handleLocalActivityChanged("http_start");
    }
  }

  _onHttpEnd(res) {
    if (!res?.reqId) return;
    const timer = this._slowGetTimers.get(res.reqId);
    if (timer) {
      clearTimeout(timer);
      this._slowGetTimers.delete(res.reqId);
    }
    const existed = this._httpInFlight.delete(res.reqId);
    if (existed) {
      this._handleLocalActivityChanged("http_end");
    }
  }

  registerTaskBarRun(info = {}) {
    const taskId = String(info.taskId || info.id || "").trim();
    if (!taskId) return "";
    const activeApp = String(info.source || this._hooks.getActiveApp?.() || "platform")
      .trim()
      .toLowerCase();
    this._taskBarRuns.set(taskId, {
      id: taskId,
      taskId,
      layer: "task",
      source: activeApp,
      sourceLabel: resolveSourceLabel(activeApp, info.sourceLabel || "", this._hooks.getAppTitle),
      title: String(info.title || "任务执行中"),
      stage: String(info.stage || info.title || "执行中"),
      detail: String(info.detail || info.summary || ""),
      percent: Number.isFinite(Number(info.percent)) ? Number(info.percent) : null,
      startedAt: Number(info.startedAt || Date.now()),
      blocking: info.blocking !== false,
      cancellable: Boolean(info.cancellable),
      onCancel: typeof info.onCancel === "function" ? info.onCancel : null,
    });
    this._handleLocalActivityChanged("taskbar_start");
    return taskId;
  }

  updateTaskBarRun(taskId, patch = {}) {
    const key = String(taskId || "").trim();
    const cur = this._taskBarRuns.get(key);
    if (!cur || !patch || typeof patch !== "object") return;
    if (patch.title !== undefined) cur.title = String(patch.title);
    if (patch.stage !== undefined) cur.stage = String(patch.stage);
    if (patch.detail !== undefined) cur.detail = String(patch.detail);
    if (patch.summary !== undefined && patch.detail === undefined) cur.detail = String(patch.summary);
    if (patch.percent !== undefined && Number.isFinite(Number(patch.percent))) {
      cur.percent = Number(patch.percent);
    }
    if (patch.cancellable !== undefined) cur.cancellable = Boolean(patch.cancellable);
    this._emit("taskbar_update");
  }

  unregisterTaskBarRun(taskId) {
    const key = String(taskId || "").trim();
    if (this._taskBarRuns.delete(key)) {
      this._handleLocalActivityChanged("taskbar_end");
    }
  }

  /**
   * 显式声明前端工作流租约（可供外部 4.0 插件调用，自动上报后端并阻止版本自动同步打断）
   */
  beginLease({
    id = "",
    source = "",
    sourceLabel = "",
    title = "前端任务执行中",
    stage = "",
    detail = "",
    percent = null,
    blocking = true,
    cancellable = false,
    onCancel = null,
  } = {}) {
    const leaseId = String(id || "").trim() || createLeaseId();
    const normSource = String(source || this._hooks.getActiveApp?.() || "platform")
      .trim()
      .toLowerCase();
    this._leases.set(leaseId, {
      id: leaseId,
      layer: "frontend",
      source: normSource,
      sourceLabel: resolveSourceLabel(normSource, sourceLabel, this._hooks.getAppTitle),
      title: String(title || "前端任务执行中"),
      stage: String(stage || ""),
      detail: String(detail || ""),
      percent: percent !== null && percent !== undefined && Number.isFinite(Number(percent))
        ? Number(percent)
        : null,
      startedAt: Date.now(),
      blocking: blocking !== false,
      cancellable: Boolean(cancellable || typeof onCancel === "function"),
      onCancel: typeof onCancel === "function" ? onCancel : null,
    });
    this._handleLocalActivityChanged("lease_start");
    return leaseId;
  }

  updateLease(leaseId, patch = {}) {
    const key = String(leaseId || "").trim();
    const cur = this._leases.get(key);
    if (!cur || !patch || typeof patch !== "object") return false;
    if (patch.title !== undefined) cur.title = String(patch.title);
    if (patch.stage !== undefined) cur.stage = String(patch.stage);
    if (patch.detail !== undefined) cur.detail = String(patch.detail);
    if (patch.percent !== undefined) {
      cur.percent =
        patch.percent !== null && Number.isFinite(Number(patch.percent))
          ? Number(patch.percent)
          : null;
    }
    if (patch.blocking !== undefined) cur.blocking = Boolean(patch.blocking);
    this._handleLocalActivityChanged("lease_update");
    return true;
  }

  endLease(leaseId) {
    const key = String(leaseId || "").trim();
    if (this._leases.delete(key)) {
      this._handleLocalActivityChanged("lease_end");
      return true;
    }
    return false;
  }

  /**
   * 同步当前桌面已打开/最小化/焦点应用窗口（仅展示与定位，不阻断自动同步）
   */
  syncOpenApps(apps = []) {
    const normalized = Array.isArray(apps)
      ? apps
          .filter((a) => a && a.app_id)
          .map((a) => ({
            app_id: String(a.app_id),
            title: String(a.title || a.app_id),
            summary: String(a.summary || ""),
            focused: Boolean(a.focused),
            minimized: Boolean(a.minimized),
            maximized: Boolean(a.maximized),
            opened_at: Number(a.opened_at || Date.now()),
          }))
      : [];
    const sig = JSON.stringify(
      normalized.map((a) => [a.app_id, a.summary, a.focused, a.minimized, a.maximized])
    );
    if (sig === this._openAppsSig) return;
    this._openApps = normalized;
    this._openAppsSig = sig;
    this._emit("open_apps");
    if (this._authorized) {
      this.sendHeartbeat();
    }
  }

  getOpenApps() {
    return this._openApps.map((a) => ({ ...a }));
  }

  setPendingWorkspaceReload(info) {
    if (!info || typeof info !== "object") return;
    this._pendingWorkspaceReload = {
      ...info,
      detectedAt: info.detectedAt || Date.now(),
    };
    this._emit("pending_reload");
  }

  getPendingWorkspaceReload() {
    return this._pendingWorkspaceReload ? { ...this._pendingWorkspaceReload } : null;
  }

  clearPendingWorkspaceReload() {
    if (!this._pendingWorkspaceReload) return;
    this._pendingWorkspaceReload = null;
    this._emit("pending_reload");
  }

  async applyPendingWorkspaceReload() {
    const pending = this._pendingWorkspaceReload;
    if (!pending) return false;
    if (typeof this._hooks.applyPendingWorkspaceReload === "function") {
      return Boolean(await this._hooks.applyPendingWorkspaceReload(pending));
    }
    this.clearPendingWorkspaceReload();
    return false;
  }

  _collectLocalBlockingLeases() {
    const now = Date.now();
    const out = [];
    const seenTaskIds = new Set();

    for (const run of this._taskBarRuns.values()) {
      if (!run.blocking) continue;
      seenTaskIds.add(run.taskId);
      out.push({
        id: run.taskId,
        source: run.source,
        source_label: run.sourceLabel,
        title: run.title,
        stage: run.stage,
        blocking: true,
        started_at: run.startedAt,
      });
    }

    for (const lease of this._leases.values()) {
      if (!lease.blocking) continue;
      out.push({
        id: lease.id,
        source: lease.source,
        source_label: lease.sourceLabel,
        title: lease.title,
        stage: lease.stage,
        blocking: true,
        started_at: lease.startedAt,
      });
    }

    for (const req of this._httpInFlight.values()) {
      if (!this._isHttpEntryBlocking(req, now)) continue;
      if (req.taskId && seenTaskIds.has(req.taskId)) continue;
      out.push({
        id: req.taskId || req.reqId,
        source: req.source,
        source_label: req.sourceLabel,
        title: req.title,
        stage: req.isStreaming ? "流式连接" : "请求处理中",
        blocking: true,
        started_at: req.startedAt,
      });
    }

    return out;
  }

  hasLocalBlockingActivity() {
    const now = Date.now();
    for (const run of this._taskBarRuns.values()) {
      if (run.blocking) return true;
    }
    for (const lease of this._leases.values()) {
      if (lease.blocking) return true;
    }
    for (const req of this._httpInFlight.values()) {
      if (this._isHttpEntryBlocking(req, now)) return true;
    }
    return false;
  }

  _countStaleOwnFrontendEchoes(tasks) {
    if (!Array.isArray(tasks) || !tasks.length) return 0;
    const selfFePrefix = `fe:${this.clientId}:`;
    let stale = 0;
    for (const raw of tasks) {
      if (!raw || !raw.id || raw.blocking === false) continue;
      const rawId = String(raw.id);
      const isOwnFrontendEcho =
        raw.layer === "frontend" &&
        (raw.metadata?.client_id === this.clientId || rawId.startsWith(selfFePrefix));
      if (!isOwnFrontendEcho) continue;
      const localId = String(
        raw.metadata?.local_id ||
          (rawId.startsWith(selfFePrefix) ? rawId.slice(selfFePrefix.length) : rawId)
      );
      if (
        !this._taskBarRuns.has(localId) &&
        !this._leases.has(localId) &&
        !this._httpInFlight.has(localId)
      ) {
        stale += 1;
      }
    }
    return stale;
  }

  _getEffectiveBackendBlockingCount() {
    const sum = this._backendSummary;
    if (!sum || typeof sum !== "object") return 0;
    const rawCount = Number(sum.blocking_count || 0);
    const staleOwn = this._countStaleOwnFrontendEchoes(sum.active_tasks);
    return Math.max(0, rawCount - staleOwn);
  }

  hasBackendBlockingActivity() {
    const sum = this._backendSummary;
    if (!sum || typeof sum !== "object") return false;
    const staleOwn = this._countStaleOwnFrontendEchoes(sum.active_tasks);
    const effCount = this._getEffectiveBackendBlockingCount();
    if (effCount > 0 || Boolean(sum.in_cooldown)) return true;
    return Boolean(sum.busy) && staleOwn === 0;
  }

  hasBlockingActivity() {
    return this.hasLocalBlockingActivity() || this.hasBackendBlockingActivity();
  }

  _checkBlockingTransition() {
    const nowBlocking = this.hasBlockingActivity();
    const becameIdle = this._wasBlocking && !nowBlocking;
    this._wasBlocking = nowBlocking;
    if (becameIdle) {
      this._emitIdle();
    }
    return nowBlocking;
  }

  _handleLocalActivityChanged(reason) {
    const localBusy = this.hasLocalBlockingActivity();
    const busyTransition = localBusy !== this._lastHeartbeatBusy;
    this._lastHeartbeatBusy = localBusy;
    this._checkBlockingTransition();
    this._emit(reason);
    if (this._authorized) {
      if (busyTransition || localBusy) {
        this.sendHeartbeat();
      }
      this._syncTimers();
    }
  }

  setAuthorized(authorized) {
    const next = Boolean(authorized);
    if (this._authorized === next) return;
    this._authorized = next;
    if (!next) {
      this._stopAllTimers();
      this._heartbeatPending = false;
      this._backendSummary = null;
      this._backendSnapshot = null;
      this._pendingWorkspaceReload = null;
      this._wasBlocking = this.hasLocalBlockingActivity();
      this._emit("auth");
      return;
    }
    this.refreshSummary();
    this.sendHeartbeat();
    this._syncTimers();
    this._emit("auth");
  }

  setPanelOpen(isOpen) {
    const next = Boolean(isOpen);
    if (this._panelOpen === next) return;
    this._panelOpen = next;
    if (next && this._authorized) {
      this.refreshSnapshot(false);
    }
    this._syncTimers();
  }

  _stopAllTimers() {
    if (this._summaryTimer) {
      clearInterval(this._summaryTimer);
      this._summaryTimer = null;
    }
    if (this._snapshotTimer) {
      clearInterval(this._snapshotTimer);
      this._snapshotTimer = null;
    }
    if (this._heartbeatTimer) {
      clearInterval(this._heartbeatTimer);
      this._heartbeatTimer = null;
    }
  }

  _syncTimers() {
    if (!this._authorized) {
      this._stopAllTimers();
      return;
    }

    const hidden = isDocumentHidden();

    if (!hidden && !this._summaryTimer && typeof setInterval === "function") {
      this._summaryTimer = setInterval(() => {
        if (!this._authorized || isDocumentHidden()) return;
        this.refreshSummary();
      }, SUMMARY_POLL_MS);
      this._summaryTimer?.unref?.();
    } else if (hidden && this._summaryTimer) {
      clearInterval(this._summaryTimer);
      this._summaryTimer = null;
    }

    if (this._panelOpen && !hidden && !this._snapshotTimer && typeof setInterval === "function") {
      this._snapshotTimer = setInterval(() => {
        if (!this._authorized || !this._panelOpen || isDocumentHidden()) return;
        this.refreshSnapshot(false);
      }, SNAPSHOT_POLL_MS);
      this._snapshotTimer?.unref?.();
    } else if ((!this._panelOpen || hidden) && this._snapshotTimer) {
      clearInterval(this._snapshotTimer);
      this._snapshotTimer = null;
    }

    const needHeartbeatLoop = this.hasLocalBlockingActivity();
    if (needHeartbeatLoop && !this._heartbeatTimer && typeof setInterval === "function") {
      this._heartbeatTimer = setInterval(() => {
        if (!this._authorized || !this.hasLocalBlockingActivity()) {
          this._syncTimers();
          return;
        }
        this.sendHeartbeat();
      }, HEARTBEAT_INTERVAL_MS);
      this._heartbeatTimer?.unref?.();
    } else if (!needHeartbeatLoop && this._heartbeatTimer) {
      clearInterval(this._heartbeatTimer);
      this._heartbeatTimer = null;
    }
  }

  _isValidBackendSummary(res) {
    return Boolean(
      res &&
        typeof res === "object" &&
        res.ok !== false &&
        (typeof res.blocking_count === "number" ||
          Array.isArray(res.active_tasks) ||
          "in_cooldown" in res ||
          "vcs_guard" in res)
    );
  }

  async sendHeartbeat() {
    if (!this._authorized) return null;
    if (this._heartbeatInFlight) {
      this._heartbeatPending = true;
      return null;
    }
    this._heartbeatInFlight = true;
    this._heartbeatPending = false;
    try {
      const payload = {
        client_id: this.clientId,
        active_leases: this._collectLocalBlockingLeases(),
        open_apps: this._openApps.map((a) => ({
          app_id: a.app_id,
          title: a.title,
          summary: a.summary,
          focused: a.focused,
          minimized: a.minimized,
          opened_at: a.opened_at,
        })),
        ttl_sec: HEARTBEAT_TTL_SEC,
      };
      const res = await activityApi.heartbeat(payload);
      if (this._isValidBackendSummary(res)) {
        this._backendSummary = res;
        this._checkBlockingTransition();
        this._emit("summary");
      }
      return res;
    } catch (_err) {
      // 后端尚未就绪 / 离线 / 401 时静默忽略，绝不弹出干扰提示
      return null;
    } finally {
      this._heartbeatInFlight = false;
      if (this._heartbeatPending && this._authorized) {
        this._heartbeatPending = false;
        this.sendHeartbeat();
      }
    }
  }

  async refreshSummary() {
    if (!this._authorized || this._summaryInFlight) return this._backendSummary;
    this._summaryInFlight = true;
    try {
      const res = await activityApi.summary();
      if (this._isValidBackendSummary(res)) {
        this._backendSummary = res;
        this._checkBlockingTransition();
        this._emit("summary");
      }
      return this._backendSummary;
    } catch (_err) {
      return null;
    } finally {
      this._summaryInFlight = false;
    }
  }

  async refreshSnapshot(force = false) {
    if (!this._authorized || this._snapshotInFlight) return this._backendSnapshot;
    this._snapshotInFlight = true;
    try {
      const res = await activityApi.snapshot(true, Boolean(force));
      if (this._isValidBackendSummary(res)) {
        this._backendSnapshot = res;
        // 同步更新轻量 summary，保持菜单栏与监视器面板一致
        this._backendSummary = {
          ...(this._backendSummary || {}),
          ok: true,
          busy: Boolean(res.busy),
          in_cooldown: Boolean(res.in_cooldown),
          cooldown_remaining_sec: Number(res.cooldown_remaining_sec || 0),
          blocking_count: Number(res.blocking_count ?? (res.active_tasks || []).filter((t) => t.blocking !== false).length),
          active_count: Number(res.active_count ?? (res.active_tasks || []).length),
          active_tasks: Array.isArray(res.active_tasks) ? res.active_tasks : [],
          items: Array.isArray(res.active_tasks) ? res.active_tasks : [],
          vcs_guard: res.vcs_guard || this._backendSummary?.vcs_guard || null,
          resources_brief: res.resources?.aggregate || this._backendSummary?.resources_brief || null,
        };
        this._checkBlockingTransition();
        this._emit("snapshot");
      }
      return this._backendSnapshot;
    } catch (_err) {
      return null;
    } finally {
      this._snapshotInFlight = false;
    }
  }

  getVcsGuardState() {
    return (
      this._backendSnapshot?.vcs_guard ||
      this._backendSummary?.vcs_guard ||
      null
    );
  }

  /**
   * 合并后端活动项与前端本地活动项（按 taskId / id 去重，优先保留进度和取消句柄更丰富的记录）
   */
  getMergedActiveItems() {
    const now = Date.now();
    const byId = new Map();
    const backendTasks = Array.isArray(this._backendSnapshot?.active_tasks)
      ? this._backendSnapshot.active_tasks
      : Array.isArray(this._backendSummary?.active_tasks)
      ? this._backendSummary.active_tasks
      : Array.isArray(this._backendSummary?.items)
      ? this._backendSummary.items
      : [];

    const selfFePrefix = `fe:${this.clientId}:`;
    for (const raw of backendTasks) {
      if (!raw || !raw.id) continue;
      const rawId = String(raw.id);
      const isOwnFrontendEcho =
        raw.layer === "frontend" &&
        (raw.metadata?.client_id === this.clientId || rawId.startsWith(selfFePrefix));
      const id = isOwnFrontendEcho
        ? String(
            raw.metadata?.local_id ||
              (rawId.startsWith(selfFePrefix) ? rawId.slice(selfFePrefix.length) : rawId)
          )
        : rawId;
      const localRun = this._taskBarRuns.get(id);
      const localLease = this._leases.get(id);
      // 若为本标签页心跳回显但本地已结束，避免在下次刷新前残留僵尸行
      if (isOwnFrontendEcho && !localRun && !localLease && !this._httpInFlight.has(id)) {
        continue;
      }
      if (byId.has(id) && isOwnFrontendEcho) {
        continue;
      }
      byId.set(id, {
        id,
        layer: String(
          localRun ? "task" : raw.layer || (localLease ? "frontend" : "task")
        ),
        source: String(raw.source || localRun?.source || localLease?.source || "platform"),
        source_label: String(
          raw.source_label ||
            resolveSourceLabel(raw.source || localRun?.source || localLease?.source, "", this._hooks.getAppTitle)
        ),
        title: String(localRun?.title || localLease?.title || raw.title || "运行中任务"),
        stage: String(localRun?.stage || localLease?.stage || raw.stage || ""),
        detail: String(localRun?.detail || localLease?.detail || raw.detail || raw.message || ""),
        percent:
          raw.percent !== null && raw.percent !== undefined && Number.isFinite(Number(raw.percent))
            ? Number(raw.percent)
            : localRun?.percent ?? localLease?.percent ?? null,
        elapsed_sec:
          localRun
            ? Math.max(0, (now - localRun.startedAt) / 1000)
            : localLease
            ? Math.max(0, (now - localLease.startedAt) / 1000)
            : raw.elapsed_sec !== null && raw.elapsed_sec !== undefined && Number.isFinite(Number(raw.elapsed_sec))
            ? Number(raw.elapsed_sec)
            : 0,
        blocking: raw.blocking !== false,
        cancellable: Boolean(raw.cancellable || localRun?.cancellable || localLease?.cancellable),
        category: String(raw.category || ""),
        backend: !isOwnFrontendEcho,
        localCancel: localRun?.onCancel || localLease?.onCancel || null,
      });
    }

    for (const run of this._taskBarRuns.values()) {
      if (byId.has(run.taskId)) continue;
      byId.set(run.taskId, {
        id: run.taskId,
        layer: "task",
        source: run.source,
        source_label: run.sourceLabel,
        title: run.title,
        stage: run.stage,
        detail: run.detail,
        percent: run.percent,
        elapsed_sec: Math.max(0, (now - run.startedAt) / 1000),
        blocking: run.blocking,
        cancellable: run.cancellable,
        category: "task",
        backend: false,
        localCancel: run.onCancel,
      });
    }

    for (const lease of this._leases.values()) {
      if (byId.has(lease.id)) continue;
      byId.set(lease.id, {
        id: lease.id,
        layer: "frontend",
        source: lease.source,
        source_label: lease.sourceLabel,
        title: lease.title,
        stage: lease.stage,
        detail: lease.detail,
        percent: lease.percent,
        elapsed_sec: Math.max(0, (now - lease.startedAt) / 1000),
        blocking: lease.blocking,
        cancellable: lease.cancellable,
        category: "frontend",
        backend: false,
        localCancel: lease.onCancel,
      });
    }

    for (const req of this._httpInFlight.values()) {
      if (!this._isHttpEntryBlocking(req, now)) continue;
      const dedupKey = req.taskId || req.reqId;
      if (byId.has(dedupKey)) continue;
      // 若后端已有同源的更具体任务或 HTTP 项，避免重复展示纯路径
      const hasBackendSameSource = [...byId.values()].some(
        (it) =>
          it.backend &&
          it.source === req.source &&
          (it.layer === "http" || it.layer === "sse" || it.layer === "stream" || it.layer === "task")
      );
      if (hasBackendSameSource && !req.isStreaming) continue;
      byId.set(dedupKey, {
        id: dedupKey,
        layer: req.isStreaming ? "sse" : "http",
        source: req.source,
        source_label: req.sourceLabel,
        title: req.title,
        stage: req.isStreaming ? "流式推送" : "请求处理中",
        detail: req.url,
        percent: null,
        elapsed_sec: Math.max(0, (now - req.startedAt) / 1000),
        blocking: true,
        cancellable: false,
        category: req.isStreaming ? "sse" : "http",
        backend: false,
        localCancel: null,
      });
    }

    return [...byId.values()].sort((a, b) => {
      if (a.blocking !== b.blocking) return a.blocking ? -1 : 1;
      return Number(b.elapsed_sec || 0) - Number(a.elapsed_sec || 0);
    });
  }

  getSummaryState() {
    const merged = this.getMergedActiveItems();
    const blockingMerged = merged.filter((x) => x.blocking !== false);
    const staleOwn = this._countStaleOwnFrontendEchoes(this._backendSummary?.active_tasks);
    const backendBlockingCount = this._getEffectiveBackendBlockingCount();
    const localBlockingCount = this._collectLocalBlockingLeases().length;
    const blockingCount = Math.max(blockingMerged.length, backendBlockingCount, localBlockingCount);
    const busy = this.hasBlockingActivity();
    const backendActiveCount = Math.max(0, Number(this._backendSummary?.active_count || 0) - staleOwn);
    return {
      busy,
      blockingCount,
      activeCount: Math.max(merged.length, backendActiveCount),
      localBlockingCount,
      backendBlockingCount,
      inCooldown: Boolean(this._backendSummary?.in_cooldown),
      cooldownRemainingSec: Number(this._backendSummary?.cooldown_remaining_sec || 0),
      vcsGuard: this.getVcsGuardState(),
      pendingWorkspaceReload: this.getPendingWorkspaceReload(),
      summary: this._backendSummary,
      snapshot: this._backendSnapshot,
      openApps: this.getOpenApps(),
      mergedItems: merged,
    };
  }

  async cancelItem(item) {
    if (!item) return { ok: false, message: "无效任务" };
    let localCancelled = false;
    if (typeof item.localCancel === "function") {
      try {
        await item.localCancel();
        localCancelled = true;
      } catch (_e) {
        // 忽略本地取消异常，继续尝试后端取消
      }
    }
    if (this._leases.has(item.id)) {
      this.endLease(item.id);
      localCancelled = true;
    }
    if (item.backend) {
      try {
        const res = await activityApi.cancelTask(item.id);
        await this.refreshSnapshot(false);
        return res || { ok: true };
      } catch (err) {
        if (localCancelled) {
          await this.refreshSnapshot(false);
          return { ok: true, message: "已停止本地任务" };
        }
        throw err;
      }
    }
    this._emit("cancel");
    return { ok: localCancelled, message: localCancelled ? "已发送终止请求" : "该任务不支持强制终止" };
  }

  destroy() {
    this._stopAllTimers();
    this._heartbeatPending = false;
    for (const timer of this._slowGetTimers.values()) {
      clearTimeout(timer);
    }
    this._slowGetTimers.clear();
    if (this._attached && typeof document !== "undefined" && typeof document.removeEventListener === "function") {
      document.removeEventListener("visibilitychange", this._onVisibilityChange);
      this._attached = false;
    }
    this._listeners.clear();
    this._idleListeners.clear();
  }
}

export const activityHub = new ActivityHub();
