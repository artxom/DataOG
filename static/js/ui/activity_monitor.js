/**
 * Data.O.G macOS 活动监视器浮动毛玻璃面板 (activity_monitor.js)
 *
 * 设计标准（Apple HIG 极简行动线）：
 * - 非阻塞毛玻璃系统工具浮层（z-index: 92），不最小化底层工作窗口，位于 <dialog> top-layer 之下以便 Modal.confirm 正常叠层；
 * - 注册到 shortcutHub.registerOverlay (priority: 85)，完整支持 Esc 逐层关闭与外部点击轻关闭；
 * - 单一顶栏分段控件（运行任务 | 系统资源 | 已打开应用）+ 条件单行版本同步守卫条；
 * - 100% 使用安全 DOM 工厂 (el / clearEl / createElementNS)，零 innerHTML，零阻塞弹窗，零 views/api/apps 反向依赖。
 */

import { activityHub, resolveSourceLabel } from "../core/activity_hub.js";
import { getDesktopApp } from "../core/app_registry.js";
import {
  badge,
  clearEl,
  el,
  formatBytes,
  renderAppSquircle,
  svgIcon,
} from "../core/dom.js";
import { shortcutHub } from "../core/shortcut_hub.js";
import { store } from "../core/state.js";
import { Modal } from "./modal.js";
import { Toast } from "./toast.js";

const SVG_NS = "http://www.w3.org/2000/svg";

const MODULE_TO_DESKTOP_APP = {
  standard_migrator: "standard",
  data_explorer: "explorer",
  cross_comparator: "comparator",
  ddl_translator: "polyglot",
};

export function resolveDesktopAppId(source) {
  const raw = String(source || "").trim();
  if (!raw) return "";
  return MODULE_TO_DESKTOP_APP[raw.toLowerCase()] || raw;
}

const LAYER_LABELS = {
  task: "任务",
  progress: "任务",
  lease: "插件",
  plugin: "插件",
  provider: "插件",
  sse: "流式",
  stream: "流式",
  http: "请求",
  db: "数据库",
  io: "数据库",
  llm: "模型",
  metadata: "元数据",
  child: "子进程",
  process: "子进程",
  sidecar: "子进程",
  thread: "后台线程",
  frontend: "前端",
};

function formatElapsed(sec) {
  const s = Math.max(0, Number(sec || 0));
  if (s < 60) {
    return s < 10 ? `${s.toFixed(1)}s` : `${Math.floor(s)}s`;
  }
  const mm = Math.floor(s / 60);
  const remS = Math.floor(s % 60);
  if (mm < 60) {
    return `${String(mm).padStart(2, "0")}:${String(remS).padStart(2, "0")}`;
  }
  const hh = Math.floor(mm / 60);
  const remM = mm % 60;
  return `${hh}h ${String(remM).padStart(2, "0")}m`;
}

function formatOpenDuration(openedAtMs) {
  const diffSec = Math.max(0, (Date.now() - Number(openedAtMs || Date.now())) / 1000);
  if (diffSec < 60) return "刚刚打开";
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) return `已打开 ${mins} 分钟`;
  const hrs = Math.floor(mins / 60);
  const remM = mins % 60;
  return remM > 0 ? `已打开 ${hrs} 小时 ${remM} 分` : `已打开 ${hrs} 小时`;
}

function formatMemBytes(bytes) {
  const n = Number(bytes || 0);
  if (!Number.isFinite(n) || n <= 0) return "0 MB";
  if (n >= 1024 * 1024 * 1024) {
    return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  }
  if (n >= 1024 * 1024) {
    return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  }
  return formatBytes(n);
}

function formatPct(val) {
  const n = Number(val);
  if (!Number.isFinite(n) || n < 0) return "0.0%";
  return `${n.toFixed(1)}%`;
}

function formatShortTime(tsStr) {
  const s = String(tsStr || "").trim();
  if (!s) return "";
  const tPart = s.includes("T") ? s.split("T").pop() : s.split(" ").pop();
  return String(tPart || s).slice(0, 8);
}

function layerLabelOf(layer, category = "") {
  const k = String(layer || "task").trim().toLowerCase();
  if (k === "io") {
    const cat = String(category || "").trim().toLowerCase();
    if (cat === "llm") return "模型";
    if (cat === "metadata") return "元数据";
    return "数据库";
  }
  return LAYER_LABELS[k] || "任务";
}

function childRoleMeta(child) {
  const role = String(child?.role || "").toLowerCase();
  if (role === "worker" || child?.blocking) {
    return { label: "工作进程 · 保护同步", tone: "info" };
  }
  if (role === "vcs") {
    return { label: "版本同步", tone: "neutral" };
  }
  if (role === "browser") {
    return { label: "浏览器", tone: "neutral" };
  }
  return { label: "系统", tone: "neutral" };
}

/**
 * 构建极简 SVG 折线趋势图（纯 createElementNS，零 innerHTML）
 */
function buildSparklineSvg(values = [], { maxVal = null, strokeVar = "var(--os-accent)", ariaLabel = "趋势" } = {}) {
  const width = 240;
  const height = 42;
  const padX = 4;
  const padY = 4;
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("class", "am-sparkline-svg");
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", ariaLabel);

  const nums = (Array.isArray(values) ? values : [])
    .map((v) => Number(v))
    .filter((v) => Number.isFinite(v) && v >= 0);

  if (nums.length < 2) {
    const line = document.createElementNS(SVG_NS, "line");
    line.setAttribute("x1", String(padX));
    line.setAttribute("y1", String(height - padY));
    line.setAttribute("x2", String(width - padX));
    line.setAttribute("y2", String(height - padY));
    line.setAttribute("stroke", strokeVar);
    line.setAttribute("stroke-opacity", "0.28");
    line.setAttribute("stroke-width", "1.4");
    line.setAttribute("stroke-dasharray", "3 3");
    svg.appendChild(line);
    return svg;
  }

  const peak = Math.max(
    maxVal !== null && Number.isFinite(Number(maxVal)) ? Number(maxVal) : 0,
    ...nums,
    1
  );
  const usableW = width - padX * 2;
  const stepX = usableW / Math.max(1, nums.length - 1);
  const usableH = height - padY * 2;
  const pts = nums.map((val, idx) => {
    const x = padX + idx * stepX;
    const y = height - padY - (Math.min(val, peak) / peak) * usableH;
    return [x, y];
  });

  const lineD = pts
    .map(([x, y], i) => `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`)
    .join(" ");
  const areaD = `${lineD} L${(width - padX).toFixed(1)},${height} L${padX.toFixed(1)},${height} Z`;

  const area = document.createElementNS(SVG_NS, "path");
  area.setAttribute("d", areaD);
  area.setAttribute("fill", strokeVar);
  area.setAttribute("fill-opacity", "0.12");
  svg.appendChild(area);

  const path = document.createElementNS(SVG_NS, "path");
  path.setAttribute("d", lineD);
  path.setAttribute("fill", "none");
  path.setAttribute("stroke", strokeVar);
  path.setAttribute("stroke-width", "1.75");
  path.setAttribute("stroke-linecap", "round");
  path.setAttribute("stroke-linejoin", "round");
  svg.appendChild(path);

  const [lastX, lastY] = pts[pts.length - 1];
  const dot = document.createElementNS(SVG_NS, "circle");
  dot.setAttribute("cx", lastX.toFixed(1));
  dot.setAttribute("cy", lastY.toFixed(1));
  dot.setAttribute("r", "2.6");
  dot.setAttribute("fill", strokeVar);
  svg.appendChild(dot);

  return svg;
}

/**
 * 统一处理 HTTP 409 ACTIVE_TASKS_RUNNING 的 Apple HIG 确认弹窗
 */
export async function confirmProceedWithActiveTasks(
  errOrPayload,
  {
    title = "存在运行中的任务",
    actionLabel = "强制继续",
    consequence = "强制执行可能会中断正在运行的任务并重置应用窗口。",
  } = {}
) {
  const payload = errOrPayload?.payload || errOrPayload?.data || errOrPayload || {};
  const tasks = Array.isArray(payload.active_tasks) ? payload.active_tasks : [];
  const count = Number(payload.blocking_count || tasks.length || 1);

  const taskRows = tasks.slice(0, 5).map((t) => {
    const src = t.source_label || resolveSourceLabel(t.source);
    return el(
      "div",
      { className: "am-confirm-task-row" },
      el("span", { className: "dot dot-info" }),
      el("span", { className: "am-confirm-task-title", text: t.title || t.stage || "运行中任务" }),
      badge(src, "neutral")
    );
  });

  const body = el(
    "div",
    { className: "am-confirm-body" },
    el("p", {
      className: "am-confirm-lead",
      text: `当前有 ${count} 个任务正在运行。${consequence}`,
    }),
    taskRows.length
      ? el(
          "div",
          { className: "am-confirm-list" },
          ...taskRows,
          tasks.length > 5
            ? el("div", {
                className: "am-confirm-more",
                text: `其余 ${tasks.length - 5} 项任务省略`,
              })
            : null
        )
      : null
  );

  return await Modal.confirm({
    title,
    message: body,
    confirmText: actionLabel,
    danger: true,
  });
}

export class ActivityMonitorController {
  constructor({
    onOpenSettingsSection = null,
    onOpenApp = null,
    onCloseApp = null,
  } = {}) {
    this._open = false;
    this._activeTab = "tasks"; // "tasks" | "resources" | "apps"
    this._showRecent = false;
    this._refreshing = false;
    this._cancellingIds = new Set();

    this._onOpenSettingsSection =
      onOpenSettingsSection || ((section) => store.openApp("settings", { section }));
    this._onOpenApp = onOpenApp || ((appId) => store.openApp(appId));
    this._onCloseApp = onCloseApp || ((appId) => store.closeApp(appId));

    this._backdropEl = null;
    this._panelEl = null;
    this._statusPillEl = null;
    this._tabGroupEl = null;
    this._refreshBtn = null;
    this._guardStripEl = null;
    this._bodyEl = null;
    this._prevFocus = null;

    this._unregisterOverlay = shortcutHub.registerOverlay({
      id: "activity-monitor",
      priority: 85,
      isOpen: () => this.isOpen(),
      close: () => this.close(),
    });

    this._unsubActivity = activityHub.onChange(() => {
      if (this._open) {
        this.render();
      }
    });
    this._unsubStore = store.subscribe((_st, reason) => {
      if (this._open && (reason === "window" || reason === "vcs_sync" || reason === "summary")) {
        this.render();
      }
    });
  }

  isOpen() {
    return Boolean(this._open);
  }

  setActiveTab(tabId) {
    if (!["tasks", "resources", "apps"].includes(tabId)) return;
    if (this._activeTab === tabId) return;
    this._activeTab = tabId;
    if (this._open) {
      this.render();
    }
  }

  _ensureMounted() {
    if (this._backdropEl) return true;
    if (typeof document === "undefined" || !document.body) return false;

    this._statusPillEl = el("span", {
      className: "am-header-pill is-idle",
      text: "空闲",
    });

    this._tabGroupEl = el("div", {
      className: "seg-group am-seg-group",
      role: "tablist",
      "aria-label": "活动监视器视图",
    });

    this._refreshBtn = el(
      "button",
      {
        type: "button",
        className: "mac-btn btn-xs am-icon-btn",
        title: "立即刷新采样",
        "aria-label": "立即刷新采样",
        onClick: () => this._handleManualRefresh(),
      },
      svgIcon("refresh", 13)
    );

    const closeBtn = el(
      "button",
      {
        type: "button",
        className: "mac-btn btn-xs mac-btn-ghost am-close-btn",
        title: "关闭活动监视器 (Esc)",
        "aria-label": "关闭活动监视器",
        onClick: () => this.close(),
      },
      el("span", { text: "关闭" })
    );

    const header = el(
      "header",
      { className: "am-header" },
      el(
        "div",
        { className: "am-header-left" },
        el("span", { className: "am-header-icon", "aria-hidden": "true" }, svgIcon("activity", 15)),
        el("h2", { className: "am-title", text: "活动监视器" }),
        this._statusPillEl
      ),
      this._tabGroupEl,
      el("div", { className: "am-header-right" }, this._refreshBtn, closeBtn)
    );

    this._guardStripEl = el("div", { className: "am-guard-strip", hidden: true });
    this._bodyEl = el("div", { className: "am-body" });

    this._panelEl = el(
      "section",
      {
        className: "am-panel",
        role: "dialog",
        "aria-modal": "false",
        "aria-label": "活动监视器",
        onClick: (e) => e.stopPropagation?.(),
      },
      header,
      this._guardStripEl,
      this._bodyEl
    );

    this._backdropEl = el(
      "div",
      {
        className: "am-backdrop",
        hidden: true,
        onClick: (e) => {
          if (e.target === this._backdropEl) {
            this.close();
          }
        },
      },
      this._panelEl
    );

    document.body.appendChild(this._backdropEl);
    return true;
  }

  async _handleManualRefresh() {
    if (this._refreshing) return;
    this._refreshing = true;
    if (this._refreshBtn) this._refreshBtn.disabled = true;
    try {
      await activityHub.refreshSnapshot(true);
    } finally {
      this._refreshing = false;
      if (this._refreshBtn) this._refreshBtn.disabled = false;
      if (this._open) this.render();
    }
  }

  open(tabId = "") {
    if (tabId && ["tasks", "resources", "apps"].includes(tabId)) {
      this._activeTab = tabId;
    }
    if (!this._ensureMounted()) return;
    if (typeof document !== "undefined") {
      this._prevFocus = document.activeElement || null;
    }
    this._open = true;
    this._backdropEl.hidden = false;
    this._backdropEl.classList.add("is-open");
    activityHub.setPanelOpen(true);
    this.render();
  }

  close() {
    if (!this._open && (!this._backdropEl || this._backdropEl.hidden)) return;
    this._open = false;
    activityHub.setPanelOpen(false);
    if (this._backdropEl) {
      this._backdropEl.classList.remove("is-open");
      this._backdropEl.hidden = true;
    }
    if (this._prevFocus && this._prevFocus.isConnected) {
      try {
        this._prevFocus.focus?.();
      } catch (_e) {
        // ignore
      }
    }
    this._prevFocus = null;
  }

  toggle(tabId = "") {
    if (this.isOpen()) {
      this.close();
    } else {
      this.open(tabId);
    }
  }

  _renderTabs(state) {
    if (!this._tabGroupEl) return;
    const taskCount = state.mergedItems.length;
    const appCount = this._resolveOpenApps(state).length;
    const tabs = [
      { id: "tasks", label: "运行任务", count: taskCount },
      { id: "resources", label: "系统资源", count: 0 },
      { id: "apps", label: "已打开应用", count: appCount },
    ];
    clearEl(
      this._tabGroupEl,
      ...tabs.map((tab) =>
        el(
          "button",
          {
            type: "button",
            role: "tab",
            "aria-selected": this._activeTab === tab.id ? "true" : "false",
            className: `seg-btn ${this._activeTab === tab.id ? "is-active" : ""}`.trim(),
            onClick: () => this.setActiveTab(tab.id),
          },
          el("span", { text: tab.label }),
          tab.count > 0
            ? el("span", { className: "am-tab-count mono", text: String(tab.count) })
            : null
        )
      )
    );
  }

  _renderHeaderPill(state) {
    if (!this._statusPillEl) return;
    if (state.blockingCount > 0) {
      this._statusPillEl.className = "am-header-pill is-active mono";
      this._statusPillEl.textContent = `${state.blockingCount} 运行中`;
    } else if (state.inCooldown) {
      this._statusPillEl.className = "am-header-pill is-cooldown mono";
      this._statusPillEl.textContent = `静默冷却 ${Math.ceil(state.cooldownRemainingSec || 1)}s`;
    } else {
      this._statusPillEl.className = "am-header-pill is-idle";
      this._statusPillEl.textContent = "空闲";
    }
  }

  _renderGuardStrip(state) {
    if (!this._guardStripEl) return;
    const pendingReload = state.pendingWorkspaceReload;
    const vcsGuard = state.vcsGuard || {};
    const storeVcs = store.state.vcsSync || {};
    const vcsEnabled = Boolean(vcsGuard.enabled ?? storeVcs.enabled);

    if (!pendingReload && !vcsEnabled) {
      this._guardStripEl.hidden = true;
      clearEl(this._guardStripEl);
      return;
    }

    this._guardStripEl.hidden = false;
    const deferred = Boolean(
      vcsGuard.deferred_due_to_activity || storeVcs.deferred_due_to_activity
    );
    const vcsBusy = Boolean(vcsGuard.busy || storeVcs.busy || storeVcs.startup_sync_pending);
    const blockingN = Number(
      vcsGuard.deferred_blocking_count ||
        storeVcs.deferred_blocking_count ||
        state.blockingCount ||
        0
    );

    let toneClass = "is-ready";
    let dotClass = "dot-success";
    let messageText = "版本自动同步 · 就绪";
    let actionBtn = el("button", {
      type: "button",
      className: "btn btn-xs btn-ghost",
      text: "同步设置",
      onClick: () => {
        this.close();
        this._onOpenSettingsSection("vcs_sync");
      },
    });

    if (pendingReload) {
      toneClass = "is-deferred";
      dotClass = "dot-warn";
      const revSuffix = pendingReload.shortRev ? ` (${pendingReload.shortRev})` : "";
      messageText = `团队工作区已更新${revSuffix} · 任务结束后自动刷新`;
      actionBtn = el("button", {
        type: "button",
        className: "btn btn-xs mac-btn-primary",
        text: "立即刷新",
        onClick: async () => {
          if (activityHub.hasBlockingActivity()) {
            const ok = await Modal.confirm({
              title: "立即刷新工作区",
              message: "当前仍有任务运行，立即刷新工作区会重置打开的应用窗口，是否继续？",
              confirmText: "立即刷新",
              danger: true,
            });
            if (!ok) return;
          }
          await activityHub.applyPendingWorkspaceReload();
        },
      });
    } else if (deferred) {
      toneClass = "is-deferred";
      dotClass = "dot-warn";
      messageText =
        blockingN > 0
          ? `版本自动同步已为 ${blockingN} 个任务安全延后`
          : "版本自动同步已安全延后 · 空闲后自动补同步";
      actionBtn = el("button", {
        type: "button",
        className: "btn btn-xs",
        text: "查看同步",
        onClick: () => {
          this.close();
          this._onOpenSettingsSection("vcs_sync");
        },
      });
    } else if (vcsBusy) {
      toneClass = "is-syncing";
      dotClass = "dot-info";
      messageText = vcsGuard.current_op ? `版本同步执行中 · ${vcsGuard.current_op}` : "版本同步执行中";
      actionBtn = el("button", {
        type: "button",
        className: "btn btn-xs",
        text: "查看同步",
        onClick: () => {
          this.close();
          this._onOpenSettingsSection("vcs_sync");
        },
      });
    }

    this._guardStripEl.className = `am-guard-strip ${toneClass}`;
    clearEl(
      this._guardStripEl,
      el(
        "div",
        { className: "am-guard-left" },
        el("span", { className: `dot ${dotClass} ${vcsBusy ? "am-dot-pulse" : ""}`.trim() }),
        el("span", { className: "am-guard-text", text: messageText })
      ),
      actionBtn
    );
  }

  async _handleCancelItem(item) {
    if (!item || this._cancellingIds.has(item.id)) return;
    const ok = await Modal.confirm({
      title: "终止运行任务",
      message: `确定终止「${item.title}」？正在进行的步骤将被中止。`,
      confirmText: "终止任务",
      danger: true,
    });
    if (!ok) return;

    this._cancellingIds.add(item.id);
    this.render();
    try {
      const res = await activityHub.cancelItem(item);
      Toast.info(res?.message || `已发送终止请求：${item.title}`);
    } catch (err) {
      Toast.error(err?.message || "终止任务失败");
    } finally {
      this._cancellingIds.delete(item.id);
      if (this._open) this.render();
    }
  }

  _renderTasksTab(state) {
    const items = state.mergedItems || [];
    const recentTasks = Array.isArray(state.snapshot?.recent_tasks)
      ? state.snapshot.recent_tasks
      : [];
    const vcsEnabled = Boolean(state.vcsGuard?.enabled ?? store.state.vcsSync?.enabled);

    const activeSection = items.length
      ? el(
          "div",
          { className: "am-inset-list", role: "list" },
          ...items.map((item) => {
            const targetAppId = resolveDesktopAppId(item.source);
            const hasApp = Boolean(targetAppId && getDesktopApp(targetAppId));
            const cancelling = this._cancellingIds.has(item.id);
            const hasPct =
              item.percent !== null &&
              item.percent !== undefined &&
              Number.isFinite(Number(item.percent));
            const clampedPct = hasPct ? Math.max(0, Math.min(100, Number(item.percent))) : 0;
            const subParts = [item.stage, item.detail].filter(
              (s, idx, arr) => Boolean(s) && arr.indexOf(s) === idx && s !== item.title
            );
            const subText = subParts.join(" · ");

            return el(
              "div",
              { className: "am-row", role: "listitem" },
              el("span", {
                className: `dot ${item.blocking ? "dot-info am-dot-pulse" : "dot-muted"}`,
              }),
              el(
                "div",
                { className: "am-row-main" },
                el(
                  "div",
                  { className: "am-row-top" },
                  el("span", { className: "am-row-title", title: item.title, text: item.title }),
                  badge(item.source_label || resolveSourceLabel(item.source), "neutral"),
                  badge(layerLabelOf(item.layer, item.category), "info"),
                  item.blocking ? el("span", { className: "am-guard-pill", text: "保护同步" }) : null
                ),
                subText
                  ? el("div", { className: "am-row-sub", title: subText, text: subText })
                  : null,
                hasPct
                  ? el(
                      "div",
                      { className: "am-progress-row" },
                      el(
                        "div",
                        {
                          className: "am-progress-track",
                          role: "progressbar",
                          "aria-valuemin": "0",
                          "aria-valuemax": "100",
                          "aria-valuenow": String(Math.round(clampedPct)),
                        },
                        el("div", {
                          className: "am-progress-fill",
                          style: { width: `${clampedPct.toFixed(1)}%` },
                        })
                      ),
                      el("span", {
                        className: "am-progress-pct mono",
                        text: `${Math.round(clampedPct)}%`,
                      })
                    )
                  : null
              ),
              el(
                "div",
                { className: "am-row-right" },
                el("span", {
                  className: "am-elapsed mono",
                  text: formatElapsed(item.elapsed_sec),
                }),
                hasApp
                  ? el("button", {
                      type: "button",
                      className: "btn btn-xs btn-ghost",
                      text: "定位",
                      onClick: () => {
                        this.close();
                        this._onOpenApp(targetAppId);
                      },
                    })
                  : null,
                item.cancellable
                  ? el("button", {
                      type: "button",
                      className: "btn btn-xs am-btn-stop",
                      disabled: cancelling,
                      text: cancelling ? "终止中" : "终止",
                      onClick: () => this._handleCancelItem(item),
                    })
                  : null
              )
            );
          })
        )
      : el(
          "div",
          { className: "am-empty" },
          el("div", { className: "am-empty-icon", "aria-hidden": "true" }, svgIcon("check", 20)),
          el("div", { className: "am-empty-title", text: "当前无运行任务" }),
          el("div", {
            className: "am-empty-sub",
            text: vcsEnabled ? "版本自动同步处于就绪状态" : "各工具引擎与插件当前均处于空闲状态",
          })
        );

    const recentSection = recentTasks.length
      ? el(
          "div",
          { className: "am-disclosure" },
          el(
            "button",
            {
              type: "button",
              className: "am-disclosure-btn",
              "aria-expanded": this._showRecent ? "true" : "false",
              onClick: () => {
                this._showRecent = !this._showRecent;
                this.render();
              },
            },
            el("span", {
              text: `最近完成 (${recentTasks.length})`,
            }),
            el("span", { className: "am-disclosure-caret", text: this._showRecent ? "▴" : "▾" })
          ),
          this._showRecent
            ? el(
                "div",
                { className: "am-inset-list am-recent-list" },
                ...recentTasks.slice(0, 12).map((rt) => {
                  const statusLow = String(rt.status || "completed").toLowerCase();
                  const dotCls =
                    statusLow === "failed" || statusLow === "error"
                      ? "dot-danger"
                      : statusLow === "cancelled" || statusLow === "canceled"
                      ? "dot-warn"
                      : "dot-success";
                  const statusText =
                    statusLow === "failed" || statusLow === "error"
                      ? "失败"
                      : statusLow === "cancelled" || statusLow === "canceled"
                      ? "已取消"
                      : "完成";
                  return el(
                    "div",
                    { className: "am-row am-row-compact" },
                    el("span", { className: `dot ${dotCls}` }),
                    el(
                      "div",
                      { className: "am-row-main" },
                      el(
                        "div",
                        { className: "am-row-top" },
                        el("span", { className: "am-row-title", text: rt.title || rt.id || "历史任务" }),
                        badge(rt.source_label || resolveSourceLabel(rt.source), "neutral"),
                        badge(statusText, dotCls === "dot-danger" ? "danger" : dotCls === "dot-warn" ? "warn" : "success")
                      )
                    ),
                    el(
                      "div",
                      { className: "am-row-right" },
                      rt.elapsed_sec !== undefined
                        ? el("span", { className: "am-elapsed mono", text: formatElapsed(rt.elapsed_sec) })
                        : null,
                      rt.finished_at
                        ? el("span", { className: "am-time mono", text: formatShortTime(rt.finished_at) })
                        : null
                    )
                  );
                })
              )
            : null
        )
      : null;

    return el("div", { className: "am-stack" }, activeSection, recentSection);
  }

  _renderResourcesTab(state) {
    const snap = state.snapshot;
    const res = snap?.resources || null;
    const proc = res?.process || {};
    const agg = res?.aggregate || {};
    const host = res?.host || {};
    const children = Array.isArray(res?.children) ? res.children : [];
    const history = Array.isArray(res?.history) ? res.history : [];
    const dbPool = snap?.db_pool || {};

    if (!res) {
      return el(
        "div",
        { className: "am-empty" },
        el("div", { className: "am-empty-icon", "aria-hidden": "true" }, svgIcon("activity", 20)),
        el("div", { className: "am-empty-title", text: "正在采集资源指标" }),
        el("div", { className: "am-empty-sub", text: "稍候片刻即可查看 CPU、内存与子进程实时占用" })
      );
    }

    const appCpu = agg.cpu_percent ?? proc.cpu_percent ?? 0;
    const appMemBytes = agg.footprint_bytes || agg.rss_bytes || proc.footprint_bytes || proc.rss_bytes || 0;
    const appRssBytes = agg.rss_bytes || proc.rss_bytes || 0;
    const osThreads = proc.os_threads ?? proc.python_threads ?? 0;
    const pyThreads = proc.python_threads ?? osThreads;
    const workerChildren = Number(
      agg.worker_child_count ?? children.filter((c) => c.blocking || c.role === "worker").length
    );
    const dbActive = Number(dbPool.active_sessions ?? dbPool.active_count ?? dbPool.in_use ?? 0);
    const dbWarm = Number(
      dbPool.active_pooled_connections ?? dbPool.warm_idle ?? dbPool.idle_count ?? dbPool.warm_connections ?? 0
    );

    const kpiGrid = el(
      "div",
      { className: "am-kpi-grid" },
      el(
        "div",
        { className: "am-kpi-card" },
        el("span", { className: "am-kpi-lbl", text: "应用 CPU" }),
        el("span", { className: "am-kpi-val mono", text: formatPct(appCpu) }),
        el("span", {
          className: "am-kpi-sub mono",
          text: `${res.cpu_count || 1} 核 · 主进程 ${formatPct(proc.cpu_percent ?? 0)}`,
        })
      ),
      el(
        "div",
        { className: "am-kpi-card" },
        el("span", { className: "am-kpi-lbl", text: "应用内存" }),
        el("span", { className: "am-kpi-val mono", text: formatMemBytes(appMemBytes) }),
        el("span", {
          className: "am-kpi-sub mono",
          text: `常驻 RSS ${formatMemBytes(appRssBytes)}`,
        })
      ),
      el(
        "div",
        { className: "am-kpi-card" },
        el("span", { className: "am-kpi-lbl", text: "活跃线程" }),
        el("span", { className: "am-kpi-val mono", text: String(osThreads) }),
        el("span", { className: "am-kpi-sub mono", text: `Python ${pyThreads}` })
      ),
      el(
        "div",
        { className: "am-kpi-card" },
        el("span", { className: "am-kpi-lbl", text: "子进程与连接" }),
        el("span", { className: "am-kpi-val mono", text: `${workerChildren} / ${dbActive}` }),
        el("span", {
          className: "am-kpi-sub mono",
          text: `工作进程 ${workerChildren} · 活跃连接 ${dbActive}`,
        })
      )
    );

    const cpuSeries = history.map((h) => Number(h?.app_cpu ?? 0));
    const memSeries = history.map((h) => Number(h?.app_rss_mb ?? 0));
    const latestMemMb = memSeries.length
      ? memSeries[memSeries.length - 1]
      : appRssBytes / (1024 * 1024);

    const sparkGrid = el(
      "div",
      { className: "am-spark-grid" },
      el(
        "div",
        { className: "am-spark-card" },
        el(
          "div",
          { className: "am-spark-head" },
          el("span", { className: "am-spark-lbl", text: "CPU 趋势" }),
          el("span", { className: "am-spark-val mono", text: formatPct(appCpu) })
        ),
        buildSparklineSvg(cpuSeries, {
          maxVal: 100,
          strokeVar: "var(--os-accent)",
          ariaLabel: "应用 CPU 占用趋势",
        })
      ),
      el(
        "div",
        { className: "am-spark-card" },
        el(
          "div",
          { className: "am-spark-head" },
          el("span", { className: "am-spark-lbl", text: "内存趋势" }),
          el("span", { className: "am-spark-val mono", text: `${Number(latestMemMb || 0).toFixed(1)} MB` })
        ),
        buildSparklineSvg(memSeries, {
          maxVal: null,
          strokeVar: "var(--status-success)",
          ariaLabel: "应用内存占用趋势",
        })
      )
    );

    const hostLine = el(
      "div",
      { className: "am-host-strip" },
      el("span", { className: "am-host-item mono", text: `本机 CPU ${formatPct(host.cpu_percent ?? 0)}` }),
      el("span", { className: "am-host-sep", text: "·" }),
      el("span", {
        className: "am-host-item mono",
        text: `本机内存 ${formatMemBytes(host.memory_used_bytes)} / ${formatMemBytes(host.memory_total_bytes)} (${formatPct(host.memory_percent ?? 0)})`,
      }),
      res.platform
        ? el("span", { className: "am-host-plat mono", text: String(res.platform) })
        : null
    );

    const childrenSection = el(
      "div",
      { className: "am-group" },
      el(
        "div",
        { className: "am-group-head" },
        el("span", { className: "am-group-title", text: "关联子进程" }),
        badge(`${children.length}`, "neutral")
      ),
      children.length
        ? el(
            "div",
            { className: "am-inset-list" },
            ...children.map((ch) => {
              const role = childRoleMeta(ch);
              return el(
                "div",
                { className: "am-row am-row-compact" },
                el("span", {
                  className: `dot ${ch.blocking ? "dot-info" : "dot-muted"}`,
                }),
                el(
                  "div",
                  { className: "am-row-main" },
                  el(
                    "div",
                    { className: "am-row-top" },
                    el("span", { className: "am-row-title mono", text: ch.name || `PID ${ch.pid}` }),
                    el("span", { className: "am-pid mono", text: `PID ${ch.pid}` }),
                    badge(role.label, role.tone)
                  )
                ),
                el(
                  "div",
                  { className: "am-row-right am-metrics-inline mono" },
                  el("span", { text: formatPct(ch.cpu_percent ?? 0) }),
                  el("span", { text: formatMemBytes(ch.rss_bytes ?? 0) }),
                  ch.os_threads !== undefined
                    ? el("span", { text: `${ch.os_threads} 线程` })
                    : null
                )
              );
            })
          )
        : el("div", { className: "am-inset-empty", text: "当前无关联子进程" })
    );

    const dbSection = el(
      "div",
      { className: "am-group" },
      el(
        "div",
        { className: "am-group-head" },
        el("span", { className: "am-group-title", text: "数据库连接池" }),
        el("button", {
          type: "button",
          className: "btn btn-xs btn-ghost",
          text: "打开性能诊断",
          onClick: () => {
            this.close();
            this._onOpenSettingsSection("diagnostics");
          },
        })
      ),
      el(
        "div",
        { className: "am-inset-list" },
        el(
          "div",
          { className: "am-row am-row-compact" },
          el("span", { className: `dot ${dbActive > 0 ? "dot-info" : "dot-success"}` }),
          el("div", { className: "am-row-main" }, el("span", { className: "am-row-title", text: "活跃占用会话" })),
          el("span", { className: "am-elapsed mono", text: `${dbActive} 个` })
        ),
        el(
          "div",
          { className: "am-row am-row-compact" },
          el("span", { className: "dot dot-muted" }),
          el("div", { className: "am-row-main" }, el("span", { className: "am-row-title", text: "温连接空闲" })),
          el("span", { className: "am-elapsed mono", text: `${dbWarm} 个` })
        )
      )
    );

    return el("div", { className: "am-stack" }, kpiGrid, sparkGrid, hostLine, childrenSection, dbSection);
  }

  _resolveOpenApps(state) {
    if (Array.isArray(state.openApps) && state.openApps.length) {
      return state.openApps;
    }
    const list = [];
    const activeId = store.state.activeApp;
    const minList = store.state.minimizedApps || [];
    const seen = new Set();
    if (activeId) {
      seen.add(activeId);
      list.push({
        app_id: activeId,
        title: getDesktopApp(activeId)?.title || activeId,
        summary: store.state.appSummaries?.[activeId] || "",
        focused: true,
        minimized: false,
        maximized: store.state.maximizedApps?.has(activeId) || false,
        opened_at: Date.now(),
      });
    }
    for (const id of minList) {
      if (!id || seen.has(id)) continue;
      seen.add(id);
      list.push({
        app_id: id,
        title: getDesktopApp(id)?.title || id,
        summary: store.state.appSummaries?.[id] || "",
        focused: false,
        minimized: true,
        maximized: store.state.maximizedApps?.has(id) || false,
        opened_at: Date.now(),
      });
    }
    return list;
  }

  _renderAppsTab(state) {
    const apps = this._resolveOpenApps(state);
    const activeItems = state.mergedItems || [];
    const taskCountByApp = new Map();
    for (const it of activeItems) {
      const k = resolveDesktopAppId(it.source).toLowerCase();
      if (!k) continue;
      taskCountByApp.set(k, (taskCountByApp.get(k) || 0) + 1);
    }

    if (!apps.length) {
      return el(
        "div",
        { className: "am-empty" },
        el("div", { className: "am-empty-icon", "aria-hidden": "true" }, svgIcon("layers", 20)),
        el("div", { className: "am-empty-title", text: "桌面无已打开应用" }),
        el("div", { className: "am-empty-sub", text: "从底部 Dock 打开工具后，可在此集中切换或关闭重置" })
      );
    }

    const appearance = store.state.appearance || {};
    return el(
      "div",
      { className: "am-inset-list", role: "list" },
      ...apps.map((app) => {
        const manifest = getDesktopApp(app.app_id);
        const taskCount = taskCountByApp.get(String(app.app_id).toLowerCase()) || 0;
        return el(
          "div",
          { className: "am-row", role: "listitem" },
          renderAppSquircle(app.app_id, appearance, "sm", manifest),
          el(
            "div",
            { className: "am-row-main" },
            el(
              "div",
              { className: "am-row-top" },
              el("span", { className: "am-row-title", text: app.title || manifest?.title || app.app_id }),
              badge(app.focused ? "当前焦点" : "最小化", app.focused ? "info" : "neutral"),
              taskCount > 0 ? badge(`${taskCount} 运行中`, "warn") : null
            ),
            el("div", {
              className: "am-row-sub",
              text: [app.summary, formatOpenDuration(app.opened_at)].filter(Boolean).join(" · "),
            })
          ),
          el(
            "div",
            { className: "am-row-right" },
            el("button", {
              type: "button",
              className: "btn btn-xs",
              text: "切换",
              onClick: () => {
                this.close();
                this._onOpenApp(app.app_id);
              },
            }),
            el("button", {
              type: "button",
              className: "btn btn-xs btn-ghost am-btn-stop",
              text: "关闭重置",
              onClick: async () => {
                if (taskCount > 0) {
                  const ok = await Modal.confirm({
                    title: `关闭「${app.title}」`,
                    message: `该应用当前有 ${taskCount} 个关联任务运行中，关闭将重置其界面现场，是否继续？`,
                    confirmText: "关闭重置",
                    danger: true,
                  });
                  if (!ok) return;
                }
                this._onCloseApp(app.app_id);
                this.render();
              },
            })
          )
        );
      })
    );
  }

  render() {
    if (!this._open || !this._bodyEl) return;
    const state = activityHub.getSummaryState();
    this._renderHeaderPill(state);
    this._renderTabs(state);
    this._renderGuardStrip(state);

    let contentNode = null;
    if (this._activeTab === "resources") {
      contentNode = this._renderResourcesTab(state);
    } else if (this._activeTab === "apps") {
      contentNode = this._renderAppsTab(state);
    } else {
      contentNode = this._renderTasksTab(state);
    }
    clearEl(this._bodyEl, contentNode);
  }

  destroy() {
    this.close();
    this._unregisterOverlay?.();
    this._unsubActivity?.();
    this._unsubStore?.();
    this._backdropEl?.remove?.();
    this._backdropEl = null;
    this._panelEl = null;
  }
}

export const activityMonitor = new ActivityMonitorController();
