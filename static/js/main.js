/**
 * Data.O.G — macOS 桌面级一体化数据工程工作台主入口 (main.js)
 * 架构职责：
 * 1. 顶部 28px 毛玻璃菜单栏（品牌归位、当前活动应用、AI 状态胶囊、⌘K Spotlight、执行日志、深浅色切换、实时时钟）
 * 2. 个性化壁纸与超椭圆桌面图标渲染（支持本地自定义图片持久化覆盖）
 * 3. macOS 红黄绿三键窗口管理器：
 *    - 红色关闭 (✕): 销毁并重置当前模块运行时状态，返回纯净桌面
 *    - 黄色最小化 (−): 保留完整 DOM 与编辑状态，缩略停靠至右下角毛玻璃小抽屉，点击即刻恢复现场
 *    - 绿色最大化 (+): 在留白桌面窗口与全屏沉浸画布间平滑切换
 */

import { activityHub } from "./core/activity_hub.js";
import { authApi, diagnosticsApi, platformApi, vcsApi, workspaceApi } from "./core/platform_api.js";
import { perfMonitor } from "./core/perf_monitor.js";
import {
  getDefaultAppSummary,
  getDesktopApp,
  getDesktopApps,
  loadAppInstance,
  loadExternalPluginApps,
} from "./core/app_registry.js";
import {
  badge,
  clearEl,
  el,
  registerIconPath,
  renderAppSquircle,
  renderBrandMark,
  svgIcon,
} from "./core/dom.js";
import { IS_MAC, shortcutHub } from "./core/shortcut_hub.js";
import { store } from "./core/state.js";
import { undoHub } from "./core/undo_hub.js";
import { activityMonitor, confirmProceedWithActiveTasks } from "./ui/activity_monitor.js";
import { AuthGateController } from "./ui/auth_gate.js";
import {
  BROWSER_FULL_NOTICE,
  detectBrowserCompatibility,
} from "./ui/browser_compat.js";
import { bindDialogLightDismissFallback } from "./ui/modal.js";
import { shortcutHud } from "./ui/shortcut_hud.js";
import { SystemMenuController } from "./ui/system_menu.js";
import { Toast } from "./ui/toast.js";
import {
  clearDistributionSessionSnooze,
  maybeAutoPromptVcsDistribution,
  openVcsDistributionPromptModal,
} from "./ui/vcs_dist_prompt.js";

const THEME_MODES = [
  { value: "light dark", label: "自动" },
  { value: "light", label: "浅色" },
  { value: "dark", label: "深色" },
];

const THEME_STORAGE_KEY = "dataog_color_scheme";
const VCS_WATCH_NORMAL_MS = 30000;
const VCS_WATCH_CATCHUP_MS = 2000;
const VCS_STARTUP_CATCHUP_MAX_POLLS = 2;
const VCS_BUSY_CATCHUP_MAX_POLLS = 30;
const VCS_BOOTSTRAP_RETRY_MAX = 5;

const appWindows = new Map();
let activeWindowDom = null;
let activeWindowAppId = null;
let windowMountSeq = 0;
let isAuthorized = false;
let authGateController = null;
let systemMenuController = null;
let vcsWatchTimer = null;
let vcsWatchMode = "";
let vcsPollInFlight = false;
let vcsCatchupRemaining = 0;
let vcsBusyPollCount = 0;
let vcsBootstrapRetryCount = 0;
let vcsLastKnownPullAt = "";
let vcsLastKnownRev = "";
let vcsDeferredToastRev = "";

function getAppTitle(appId) {
  return getDesktopApp(appId)?.title || "桌面";
}

function collectOpenAppSnapshots() {
  const apps = [];
  const seen = new Set();
  const activeId = store.state.activeApp || activeWindowAppId || null;
  const minimizedList = store.state.minimizedApps || [];

  const pushApp = (appId, focused, minimized) => {
    if (!appId || seen.has(appId)) return;
    seen.add(appId);
    const session = appWindows.get(appId);
    apps.push({
      app_id: appId,
      title: getAppTitle(appId),
      summary: store.state.appSummaries?.[appId] || getDefaultAppSummary(appId) || "",
      focused: Boolean(focused),
      minimized: Boolean(minimized),
      maximized: Boolean(store.state.maximizedApps?.has(appId)),
      opened_at: Number(session?.openedAt || Date.now()),
    });
  };

  if (activeId) {
    pushApp(activeId, true, false);
  }
  for (const minId of minimizedList) {
    pushApp(minId, false, true);
  }
  for (const [id] of appWindows.entries()) {
    pushApp(id, id === activeId, id !== activeId);
  }
  return apps;
}

function syncOpenAppsToActivityHub() {
  activityHub.syncOpenApps(collectOpenAppSnapshots());
}

function syncActivityMenubarPill() {
  const btn = document.getElementById("btn-menubar-activity");
  const dot = document.getElementById("menubar-activity-dot");
  const label = document.getElementById("menubar-activity-label");
  if (!btn) return;

  if (!isAuthorized) {
    btn.hidden = true;
    btn.classList.remove("is-active", "is-deferred");
    return;
  }

  btn.hidden = false;
  const actState = activityHub.getSummaryState();
  const vcsGuard = actState.vcsGuard || {};
  const storeVcs = store.state.vcsSync || {};
  const pendingReload = actState.pendingWorkspaceReload;
  const isDeferred = Boolean(
    pendingReload || vcsGuard.deferred_due_to_activity || storeVcs.deferred_due_to_activity
  );
  const count = Number(actState.blockingCount || 0);
  const shortcutHint = IS_MAC ? "⌥⇧A" : "Alt+Shift+A";

  btn.classList.remove("is-active", "is-deferred");
  if (isDeferred) {
    btn.classList.add("is-deferred");
    if (dot) {
      dot.hidden = false;
      dot.className = "menubar-activity-dot dot dot-warn";
    }
    if (label) {
      label.hidden = false;
      label.textContent = count > 0 ? `${count} · 同步延后` : "同步延后";
    }
    btn.title = pendingReload
      ? `团队工作区已更新，将在当前任务完成后自动刷新 (${shortcutHint})`
      : `版本自动同步已为运行中任务安全延后 (${shortcutHint})`;
  } else if (count > 0) {
    btn.classList.add("is-active");
    if (dot) {
      dot.hidden = false;
      dot.className = "menubar-activity-dot dot dot-info am-dot-pulse";
    }
    if (label) {
      label.hidden = false;
      label.textContent = `${count} 运行中`;
    }
    const topTitles = (actState.mergedItems || [])
      .filter((x) => x.blocking !== false)
      .slice(0, 2)
      .map((x) => x.title)
      .join(" / ");
    btn.title = topTitles
      ? `活动监视器 · ${count} 个任务运行中：${topTitles} (${shortcutHint})`
      : `活动监视器 · ${count} 个任务运行中 (${shortcutHint})`;
  } else {
    if (dot) {
      dot.hidden = true;
      dot.className = "menubar-activity-dot dot dot-muted";
    }
    if (label) {
      label.hidden = true;
      label.textContent = "";
    }
    btn.title = `活动监视器 · 空闲 (${shortcutHint})`;
  }
}

/* =========================================================================
   1. 深浅色主题模式（遵循 Modern Web Guidance: 同步 <meta name="color-scheme">）
   ========================================================================= */

function applyColorScheme(schemeValue) {
  const valid = THEME_MODES.find((m) => m.value === schemeValue) || THEME_MODES[0];
  const meta = document.querySelector('meta[name="color-scheme"]');
  if (meta) {
    meta.setAttribute("content", valid.value);
  }
  const labelEl = document.getElementById("menubar-theme-label");
  if (labelEl) {
    labelEl.textContent = valid.label;
  }
  try {
    localStorage.setItem(THEME_STORAGE_KEY, valid.value);
  } catch (_e) {
    // 忽略隐私模式存储异常
  }
  return valid;
}

function cycleColorScheme() {
  const meta = document.querySelector('meta[name="color-scheme"]');
  const cur = meta?.getAttribute("content") || "light dark";
  const idx = THEME_MODES.findIndex((m) => m.value === cur);
  const next = THEME_MODES[(idx + 1) % THEME_MODES.length];
  return applyColorScheme(next.value);
}

function initThemeToggle() {
  let saved = "light dark";
  try {
    saved = localStorage.getItem(THEME_STORAGE_KEY) || "light dark";
  } catch (_e) {
    saved = "light dark";
  }
  applyColorScheme(saved);

  document.getElementById("btn-toggle-theme")?.addEventListener("click", () => {
    cycleColorScheme();
  });
}

/* =========================================================================
   2. 顶部菜单栏、时钟与桌面外观（壁纸 + 自定义图标）
   ========================================================================= */

function startMenubarClock() {
  const clockEl = document.getElementById("menubar-clock");
  if (!clockEl) return;
  const weekdays = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];
  const tick = () => {
    const now = new Date();
    const hh = String(now.getHours()).padStart(2, "0");
    const mm = String(now.getMinutes()).padStart(2, "0");
    clockEl.textContent = `${weekdays[now.getDay()]} ${hh}:${mm}`;
  };
  tick();
  setInterval(tick, 15000);
}

function syncDesktopAppearance() {
  const app = store.state.appearance || {};
  const osRoot = document.getElementById("os-root");
  if (osRoot) {
    const wpId = app.wallpaper_id || "default";
    osRoot.dataset.wallpaper = wpId;
    if (wpId === "custom" && app.custom_wallpaper_url) {
      osRoot.style.backgroundImage = `url("${app.custom_wallpaper_url}")`;
      osRoot.style.backgroundSize = app.wallpaper_fit === "contain" ? "contain" : "cover";
      osRoot.classList.add("has-photo-wallpaper");
    } else if (wpId === "default") {
      osRoot.style.backgroundImage = "";
      osRoot.style.backgroundSize = app.wallpaper_fit === "contain" ? "contain" : "cover";
      osRoot.classList.add("has-photo-wallpaper");
    } else {
      osRoot.style.backgroundImage = "";
      osRoot.style.backgroundSize = "";
      osRoot.classList.remove("has-photo-wallpaper");
    }
  }

  const faviconEl = document.getElementById("dynamic-favicon");
  if (faviconEl) {
    faviconEl.setAttribute("href", app.brand_icon_url || "/favicon.ico");
  }

  const menuBrandIcon = document.getElementById("menubar-brand-icon");
  if (menuBrandIcon) {
    clearEl(menuBrandIcon, renderBrandMark(app, "sm"));
  }

  renderMacDock();
}

function syncDockVisibility() {
  const dockEl = document.getElementById("os-dock");
  const hoverZone = document.getElementById("dock-hover-zone");
  if (!dockEl) return;

  const activeId = store.state.activeApp;
  const isFullMax = Boolean(activeId && store.state.maximizedApps.has(activeId));
  dockEl.classList.toggle("is-autohide", isFullMax);
  if (hoverZone) {
    hoverZone.classList.toggle("is-active", isFullMax);
  }
  if (!isFullMax) {
    dockEl.classList.remove("is-peek");
  }
}

function initDockAutoHideHover() {
  const dockEl = document.getElementById("os-dock");
  const hoverZone = document.getElementById("dock-hover-zone");
  if (!dockEl || !hoverZone) return;

  let hideTimer = null;
  const showPeek = () => {
    clearTimeout(hideTimer);
    if (dockEl.classList.contains("is-autohide")) {
      dockEl.classList.add("is-peek");
    }
  };
  const scheduleHide = () => {
    clearTimeout(hideTimer);
    hideTimer = setTimeout(() => {
      dockEl.classList.remove("is-peek");
    }, 220);
  };

  hoverZone.addEventListener("mouseenter", showPeek);
  hoverZone.addEventListener("mouseleave", scheduleHide);
  dockEl.addEventListener("mouseenter", showPeek);
  dockEl.addEventListener("mouseleave", scheduleHide);
}

function renderMacDock() {
  const dockEl = document.getElementById("os-dock");
  if (!dockEl) return;

  const appearance = store.state.appearance || {};
  const activeId = store.state.activeApp;
  const minimizedList = store.state.minimizedApps || [];
  const minimizedSet = new Set(minimizedList);

  const appNodes = getDesktopApps().map((appItem) => {
    const isActive = activeId === appItem.id;
    const isRunning =
      isActive ||
      minimizedSet.has(appItem.id) ||
      appWindows.has(appItem.id);

    return el(
      "button",
      {
        type: "button",
        className: `dock-item ${isActive ? "is-active" : ""}`.trim(),
        dataset: { appId: appItem.id },
        "aria-label": appItem.title,
        onClick: () => store.openApp(appItem.id),
      },
      el("span", { className: "dock-tooltip", text: appItem.title }),
      el("span", { className: "dock-icon-box" }, renderAppSquircle(appItem.id, appearance, "lg", appItem)),
      el("span", {
        className: `dock-dot ${isRunning ? "is-visible" : ""} ${isActive ? "is-focused" : ""}`.trim(),
        title: isRunning ? "运行中" : "",
      })
    );
  });

  const visibleMinimized = minimizedList.filter((appId) => Boolean(getDesktopApp(appId)));
  const minimizedNodes = [];
  if (visibleMinimized.length > 0) {
    minimizedNodes.push(el("span", { className: "dock-separator", role: "separator" }));
    for (const appId of visibleMinimized) {
      const appManifest = getDesktopApp(appId);
      const sub = store.state.appSummaries[appId] || getDefaultAppSummary(appId) || "";
      const tip = sub ? `${getAppTitle(appId)} · ${sub}` : getAppTitle(appId);
      minimizedNodes.push(
        el(
          "button",
          {
            type: "button",
            className: "dock-item dock-minimized-item",
            dataset: { drawerApp: appId },
            title: `点击恢复「${getAppTitle(appId)}」工作现场`,
            "aria-label": `恢复最小化窗口 ${getAppTitle(appId)}`,
            onClick: () => store.openApp(appId),
          },
          el("span", { className: "dock-tooltip", text: tip }),
          el(
            "span",
            { className: "dock-minimized-tile" },
            el("span", { className: "dock-mini-win-chrome" }, el("span"), el("span"), el("span")),
            el("span", { className: "dock-mini-app-badge" }, renderAppSquircle(appId, appearance, "sm", appManifest))
          ),
          el("span", { className: "dock-dot is-visible" })
        )
      );
    }
  }

  dockEl.classList.toggle("is-compact", appNodes.length + visibleMinimized.length >= 11);
  clearEl(dockEl, ...appNodes, ...minimizedNodes);
  syncDockVisibility();
}

function syncMenubarIndicators() {
  const activeTitleEl = document.getElementById("menubar-active-app");
  if (activeTitleEl) {
    if (!isAuthorized) {
      activeTitleEl.textContent = "登录授权";
    } else {
      activeTitleEl.textContent = store.state.activeApp
        ? getAppTitle(store.state.activeApp)
        : "桌面";
    }
  }

  const activeWs = store.state.activeWorkspace;
  const vcs = store.state.vcsSync;
  const distBtn = document.getElementById("btn-menubar-dist");
  const distDot = document.getElementById("menubar-dist-dot");
  const distLabel = document.getElementById("menubar-dist-label");
  const distSummary = vcs?.distribution;
  const distPending = Number(distSummary?.pending_count || 0);
  if (distBtn && distDot && distLabel) {
    if (isAuthorized && vcs?.enabled && distPending > 0) {
      const updCnt = Number(distSummary?.pending_updates || 0);
      const plgCnt = Number(distSummary?.pending_plugins || 0);
      distBtn.hidden = false;
      distDot.className = updCnt > 0 ? "dot dot-info" : "dot dot-success";
      if (updCnt > 0 && plgCnt > 0) {
        distLabel.textContent = `团队更新 (${distPending})`;
      } else if (updCnt > 0) {
        distLabel.textContent = "新版本可用";
      } else {
        distLabel.textContent = `新插件 (${plgCnt})`;
      }
      distBtn.title = `来自 ${(vcs.provider || "svn").toUpperCase()} 仓库：${distPending} 项兼容更新或插件可安装`;
    } else {
      distBtn.hidden = true;
    }
  }

  const wsBtn = document.getElementById("btn-menubar-workspace");
  const wsLabel = document.getElementById("menubar-workspace-label");
  if (wsBtn && wsLabel) {
    if (isAuthorized && activeWs) {
      const wsName = activeWs.name || "默认工作区";
      wsBtn.hidden = false;
      wsLabel.textContent = wsName;
      const vcsNote = vcs?.enabled
        ? ` · ${(vcs.provider || "git").toUpperCase()} ${vcs.current_short_revision || (vcs.has_local_changes ? "待提交" : "已启用")}`
        : "";
      wsBtn.title = `当前工作区：${wsName}${vcsNote}（点击切换、导出或合并）`;
    } else {
      wsBtn.hidden = true;
    }
  }

  const licBtn = document.getElementById("btn-menubar-license");
  const licDot = document.getElementById("menubar-license-dot");
  const licLabel = document.getElementById("menubar-license-label");
  const lic = store.state.license;
  if (licBtn && licDot && licLabel) {
    if (isAuthorized && lic && lic.authorized) {
      licBtn.hidden = false;
      const days = Number(lic.days_remaining ?? 0);
      licDot.className = `dot ${days <= 7 ? "dot-warn" : "dot-success"}`;
      licLabel.textContent = lic.expires_date ? `授权至 ${lic.expires_date}` : "已授权";
    } else {
      licBtn.hidden = true;
    }
  }

  const aiDot = document.getElementById("menubar-ai-dot");
  const aiLabel = document.getElementById("menubar-ai-label");
  const readyModels = (store.state.llmModels || []).filter((m) => m.ready || m.has_api_key);
  if (aiDot && aiLabel) {
    if (readyModels.length > 0) {
      const def = readyModels.find((m) => m.is_default) || readyModels[0];
      aiDot.className = "dot dot-success";
      aiLabel.textContent = def.model;
    } else {
      aiDot.className = "dot dot-muted";
      aiLabel.textContent = "AI 未配密钥";
    }
  }

  const logBadge = document.getElementById("menubar-log-badge");
  if (logBadge) {
    const errCount = (store.state.logs || []).filter((l) => l.level === "ERROR").length;
    if (errCount > 0) {
      logBadge.hidden = false;
      logBadge.textContent = String(errCount);
    } else {
      logBadge.hidden = true;
    }
  }

  const ver = String(store.state.version || "").trim();
  if (ver) {
    const homeBtn = document.getElementById("btn-menubar-home");
    if (homeBtn) homeBtn.title = `Data.O.G 系统菜单 (v${ver})`;
    const reloadBtn = document.getElementById("btn-menubar-reload");
    if (reloadBtn) reloadBtn.title = `当前版本 v${ver} · 点击一键无缓存重载最新界面`;
  }
  syncActivityMenubarPill();
}

/* =========================================================================
   3. macOS 应用窗口宿主（持久化窗口会话与全插件原生 Dock 最小化）
   ========================================================================= */

function captureScrollSnapshots(rootEl) {
  const snapshots = [];
  if (!rootEl) return snapshots;
  const stack = [rootEl];
  while (stack.length > 0) {
    const node = stack.pop();
    if (!node) continue;
    const top = Number(node.scrollTop || 0);
    const left = Number(node.scrollLeft || 0);
    if (top !== 0 || left !== 0) {
      snapshots.push({ node, top, left });
    }
    const children = node.children;
    if (children && typeof children[Symbol.iterator] === "function") {
      for (const child of children) {
        if (child) stack.push(child);
      }
    }
  }
  return snapshots;
}

function restoreScrollSnapshots(snapshots = []) {
  if (!Array.isArray(snapshots) || !snapshots.length) return;
  const apply = () => {
    for (const item of snapshots) {
      if (!item?.node) continue;
      item.node.scrollTop = item.top;
      item.node.scrollLeft = item.left;
    }
  };
  apply();
  if (typeof requestAnimationFrame === "function") {
    requestAnimationFrame(apply);
  }
}

function safeInvokePluginHook(inst, hookName) {
  try {
    if (typeof inst?.[hookName] === "function") {
      inst[hookName]();
    }
  } catch (_err) {
    // 忽略可选生命周期钩子异常
  }
}

function createWindowSession(appId, inst, isMax) {
  const centerSlot = el("div", { className: "win-titlebar-center" });
  const rightSlot = el("div", { className: "win-titlebar-right" });

  const refreshHeader = () => {
    if (appWindows.get(appId)?.inst !== inst) return;
    let parts = { center: null, right: null };
    try {
      parts = inst?.getHeaderParts ? inst.getHeaderParts() : { center: null, right: null };
    } catch (_err) {
      parts = { center: null, right: null };
    }
    clearEl(centerSlot, parts?.center || null);
    clearEl(rightSlot, parts?.right || null);
  };

  try {
    inst.refreshHeader = refreshHeader;
  } catch (_err) {
    // 忽略冻结实例不可写属性
  }

  const trafficLights = el(
    "div",
    { className: "traffic-lights", role: "group", "aria-label": "窗口控制" },
    el("button", {
      type: "button",
      className: "tl-btn tl-close",
      title: "关闭并重置当前工具状态",
      "aria-label": "关闭并重置状态",
      text: "✕",
      onClick: (e) => {
        e.stopPropagation();
        store.closeApp(appId);
      },
    }),
    el("button", {
      type: "button",
      className: "tl-btn tl-min",
      title: "最小化至 Dock 右侧（保留当前工作状态）",
      "aria-label": "最小化至 Dock 右侧",
      text: "−",
      onClick: (e) => {
        e.stopPropagation();
        store.minimizeApp(appId);
      },
    }),
    el("button", {
      type: "button",
      className: "tl-btn tl-max",
      title: "最大化 / 还原窗口",
      "aria-label": "最大化或还原窗口",
      text: "+",
      onClick: (e) => {
        e.stopPropagation();
        store.toggleMaximize(appId);
      },
    })
  );

  const titlebar = el(
    "header",
    {
      className: "win-titlebar",
      onDblclick: (e) => {
        if (e.target.closest("button, select, input, label")) return;
        store.toggleMaximize(appId);
      },
    },
    el(
      "div",
      { className: "win-titlebar-left" },
      trafficLights,
      el("span", { className: "win-app-title", text: getAppTitle(appId) })
    ),
    centerSlot,
    rightSlot
  );

  const winBody = el("div", { className: "win-body" });
  const winEl = el(
    "article",
    {
      className: `app-window ${isMax ? "maximized" : "normal"}`,
      dataset: { windowApp: appId },
    },
    titlebar,
    winBody
  );

  return {
    appId,
    inst,
    winEl,
    winBody,
    centerSlot,
    rightSlot,
    refreshHeader,
    openedAt: Date.now(),
    mountedOnce: false,
    mountingPromise: null,
    scrollSnapshots: [],
    destroyed: false,
  };
}

function destroyAppSession(appId) {
  const session = appWindows.get(appId);
  if (!session) return;
  appWindows.delete(appId);
  session.destroyed = true;
  try {
    session.inst?.destroy?.();
  } catch (_err) {
    // 忽略模块销毁异常
  }
  if (activeWindowDom === session.winEl || activeWindowAppId === appId) {
    activeWindowDom = null;
    activeWindowAppId = null;
  }
}

function detachActiveWindow(hostEl) {
  if (activeWindowAppId) {
    const prevSession = appWindows.get(activeWindowAppId);
    if (prevSession) {
      prevSession.scrollSnapshots = captureScrollSnapshots(prevSession.winBody);
      if ((store.state.minimizedApps || []).includes(activeWindowAppId)) {
        safeInvokePluginHook(prevSession.inst, "onMinimize");
      }
    }
  }
  if (hostEl) {
    clearEl(hostEl);
  }
  activeWindowDom = null;
  activeWindowAppId = null;
}

async function syncWindowHost() {
  const hostEl = document.getElementById("window-host");
  if (!hostEl) return;

  const appId = store.state.activeApp;
  if (!appId) {
    windowMountSeq += 1;
    // 从宿主摘除窗口 DOM 但保留 appWindows 中的完整 winBody/container 与内存状态，实现任意插件无损最小化
    detachActiveWindow(hostEl);
    hostEl.hidden = true;
    return;
  }

  hostEl.hidden = false;
  const isMax = store.state.maximizedApps.has(appId);
  const ctx = store.consumeModuleContext();

  // 若当前已是同一窗口挂载态且仅切换最大化/还原（无新上下文），仅原地切换 CSS 类以触发平滑过渡动画
  if (activeWindowDom && activeWindowAppId === appId && !ctx && hostEl.contains(activeWindowDom)) {
    activeWindowDom.className = `app-window ${isMax ? "maximized" : "normal"}`;
    return;
  }

  if (activeWindowAppId && activeWindowAppId !== appId) {
    detachActiveWindow(hostEl);
  }

  const reqSeq = ++windowMountSeq;
  let session = appWindows.get(appId);
  const isFreshInstance = !session;
  if (!session) {
    let loadedInst = null;
    try {
      loadedInst = await loadAppInstance(appId);
    } catch (err) {
      Toast.error(`加载模块「${getAppTitle(appId)}」失败: ${err.message}`);
      if (reqSeq === windowMountSeq && store.state.activeApp === appId) {
        store.closeApp(appId);
      }
      return;
    }
    // 防止用户快速切换 Dock / 关闭 / 锁定时异步懒加载竞态污染缓存或覆盖新窗口
    if (reqSeq !== windowMountSeq || store.state.activeApp !== appId) {
      try {
        loadedInst?.destroy?.();
      } catch (_e) {
        // ignore
      }
      if (!appWindows.has(appId) && (store.state.minimizedApps || []).includes(appId)) {
        store.pruneMinimizedApp(appId);
      }
      return;
    }
    session = createWindowSession(appId, loadedInst, isMax);
    appWindows.set(appId, session);
  }

  session.winEl.className = `app-window ${isMax ? "maximized" : "normal"}`;
  activeWindowDom = session.winEl;
  activeWindowAppId = appId;
  clearEl(hostEl, session.winEl);

  if (isFreshInstance || (!session.mountedOnce && !session.mountingPromise) || ctx) {
    const mountPromise = Promise.resolve().then(() =>
      session.inst.mount(session.winBody, ctx, session.refreshHeader)
    );
    session.mountingPromise = mountPromise;
    try {
      await mountPromise;
      if (session.mountingPromise === mountPromise) {
        session.mountingPromise = null;
      }
      if (appWindows.get(appId) !== session || session.destroyed) {
        return;
      }
      session.mountedOnce = true;
      if (session.centerSlot.children.length === 0 && session.rightSlot.children.length === 0) {
        session.refreshHeader();
      }
    } catch (err) {
      if (session.mountingPromise === mountPromise) {
        session.mountingPromise = null;
      }
      Toast.error(`初始化模块「${getAppTitle(appId)}」失败: ${err.message}`);
      if (!session.mountedOnce) {
        destroyAppSession(appId);
        if (reqSeq === windowMountSeq && store.state.activeApp === appId) {
          store.closeApp(appId);
        } else {
          store.pruneMinimizedApp(appId);
        }
      }
      return;
    }
  } else if (session.mountingPromise) {
    if (session.scrollSnapshots.length) {
      restoreScrollSnapshots(session.scrollSnapshots);
      session.scrollSnapshots = [];
    }
    session.refreshHeader();
    try {
      await session.mountingPromise;
    } catch (_err) {
      // 初始挂载路径已统一处理错误与清理
    }
  } else {
    // 从 Dock 右侧恢复：原封不动挂回持久化的 session.winEl / session.winBody，兼容未暴露 inst.root 的任意插件
    if (session.winBody.children.length === 0 && session.inst?.root instanceof Node) {
      clearEl(session.winBody, session.inst.root);
    }
    try {
      session.inst.refreshHeader = session.refreshHeader;
    } catch (_err) {
      // ignore
    }
    session.refreshHeader();
    if (session.scrollSnapshots.length) {
      restoreScrollSnapshots(session.scrollSnapshots);
      session.scrollSnapshots = [];
    }
    safeInvokePluginHook(session.inst, "onRestore");
  }
}

/* =========================================================================
   4. Spotlight 全局元数据秒级检索 (⌘K) & 运行日志弹窗
   ========================================================================= */

function initSpotlightDialog() {
  const dialog = document.getElementById("spotlight-modal");
  const input = document.getElementById("spotlight-input");
  const resultsEl = document.getElementById("spotlight-results");
  const closeBtn = document.getElementById("spotlight-close");
  if (!dialog || !input || !resultsEl) {
    return {
      openSpotlight: () => {},
      closeSpotlight: () => {},
      toggleSpotlight: () => {},
    };
  }

  bindDialogLightDismissFallback(dialog);
  closeBtn?.addEventListener("click", () => dialog.close("cancel"));

  let timer = null;

  const renderResults = (tables = [], columns = []) => {
    const rows = [];
    for (const t of tables) {
      rows.push(
        el(
          "button",
          {
            type: "button",
            className: "spotlight-item",
            onClick: () => {
              dialog.close("pick");
              store.openApp("explorer", {
                action: "preview_table",
                connectionId: t.connection_id,
                schemaName: t.schema_name,
                tableName: t.table_name,
              });
            },
          },
          el(
            "div",
            { style: { display: "flex", alignItems: "center", gap: "8px", minWidth: "0" } },
            svgIcon(t.object_type === "VIEW" ? "view" : "table", 15),
            el(
              "div",
              { style: { overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" } },
              el("span", { className: "mono", style: { fontWeight: "600" }, text: `${t.schema_name}.${t.table_name}` }),
              t.table_comment
                ? el("span", { style: { marginLeft: "8px", color: "var(--os-muted)", fontSize: "11.5px" }, text: t.table_comment })
                : null
            )
          ),
          badge(t.object_type || "TABLE", "neutral")
        )
      );
    }

    for (const c of columns) {
      rows.push(
        el(
          "button",
          {
            type: "button",
            className: "spotlight-item",
            onClick: () => {
              dialog.close("pick");
              store.openApp("explorer", {
                action: "preview_table",
                connectionId: c.connection_id,
                schemaName: c.schema_name,
                tableName: c.table_name,
              });
            },
          },
          el(
            "div",
            { style: { display: "flex", alignItems: "center", gap: "8px", minWidth: "0" } },
            badge("列", "info"),
            el(
              "div",
              { style: { overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" } },
              el("span", {
                className: "mono",
                style: { fontWeight: "600" },
                text: `${c.schema_name}.${c.table_name}.${c.column_name}`,
              }),
              c.column_comment
                ? el("span", { style: { marginLeft: "8px", color: "var(--os-muted)", fontSize: "11.5px" }, text: c.column_comment })
                : null
            )
          ),
          el("span", { className: "mono", style: { fontSize: "11px", color: "var(--os-muted)" }, text: c.data_type || "" })
        )
      );
    }

    if (!rows.length) {
      clearEl(resultsEl, el("div", { className: "grid-empty", style: { padding: "24px" }, text: "无匹配的缓存库表或字段" }));
    } else {
      clearEl(resultsEl, rows);
    }
  };

  const triggerSearch = async () => {
    const kw = input.value.trim();
    try {
      const res = await platformApi.searchMetadata(kw, "", 50);
      const hits = Array.isArray(res.hits) ? res.hits : [];
      const tables = Array.isArray(res.tables)
        ? res.tables
        : hits
            .filter((h) => h.hit_kind !== "COLUMN")
            .map((h) => ({ ...h, table_comment: h.table_comment || h.comment || "" }));
      const columns = Array.isArray(res.columns)
        ? res.columns
        : hits
            .filter((h) => h.hit_kind === "COLUMN")
            .map((h) => ({ ...h, column_comment: h.column_comment || h.comment || "" }));
      renderResults(tables, columns);
    } catch (err) {
      clearEl(resultsEl, el("div", { className: "grid-empty", text: err.message }));
    }
  };

  const openSpotlight = () => {
    if (!isAuthorized) return;
    if (!dialog.open) {
      dialog.returnValue = "";
      dialog.showModal();
    }
    input.focus();
    input.select();
    triggerSearch();
  };

  const closeSpotlight = () => {
    if (dialog.open) {
      dialog.close("toggle");
    }
  };

  const toggleSpotlight = () => {
    if (!isAuthorized) return;
    if (dialog.open) {
      closeSpotlight();
    } else {
      openSpotlight();
    }
  };

  input.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(triggerSearch, 150);
  });

  document.getElementById("btn-menubar-search")?.addEventListener("click", openSpotlight);

  return { openSpotlight, closeSpotlight, toggleSpotlight };
}

function initLogsDialog() {
  const dialog = document.getElementById("logs-modal");
  const listEl = document.getElementById("drawer-log-list");
  const filterSelect = document.getElementById("log-level-filter");
  const activityBtn = document.getElementById("btn-open-activity-monitor");
  const diagBtn = document.getElementById("btn-open-diagnostics");
  const exportDiagBtn = document.getElementById("btn-export-diagnostics");
  const refreshBtn = document.getElementById("btn-refresh-logs");
  const clearBtn = document.getElementById("btn-clear-logs");
  const closeBtn = document.getElementById("logs-modal-close");
  if (!dialog || !listEl) return;

  bindDialogLightDismissFallback(dialog);
  closeBtn?.addEventListener("click", () => dialog.close("cancel"));
  activityBtn?.addEventListener("click", () => {
    if (dialog.open) dialog.close("activity");
    if (isAuthorized) {
      activityMonitor.open("tasks");
    }
  });
  diagBtn?.addEventListener("click", () => {
    if (dialog.open) dialog.close("diagnostics");
    if (isAuthorized) {
      store.openApp("settings", { section: "diagnostics" });
    }
  });
  exportDiagBtn?.addEventListener("click", async () => {
    if (!isAuthorized) return;
    exportDiagBtn.disabled = true;
    try {
      const clientSnapshot = perfMonitor.collectClientSnapshot();
      const fname = await diagnosticsApi.exportBundle({
        client_snapshot: clientSnapshot,
        include_service_log: true,
        include_execution_logs: true,
      });
      Toast.success(`已导出脱敏诊断日志包：${fname}`);
    } catch (err) {
      Toast.error(err.message || "导出诊断日志包失败");
    } finally {
      exportDiagBtn.disabled = false;
    }
  });

  const renderLogItems = () => {
    const lvl = filterSelect?.value || "ALL";
    const logs = (store.state.logs || []).filter((item) => lvl === "ALL" || item.level === lvl);
    if (!logs.length) {
      clearEl(listEl, el("div", { className: "grid-empty", text: "暂无执行日志" }));
      return;
    }
    const entries = logs.map((item) => {
      const tone =
        item.level === "ERROR" ? "danger" : item.level === "WARN" ? "warn" : "info";
      return el(
        "div",
        { className: "log-entry" },
        el(
          "div",
          { className: "log-entry-head" },
          badge(item.level || "INFO", tone),
          el("strong", { text: item.category || "系统" }),
          el("span", { style: { color: "var(--os-muted)", marginLeft: "auto" }, text: item.created_at || "" })
        ),
        el("div", { text: item.message || "" }),
        item.sql_text
          ? el("pre", {
              style: {
                margin: "2px 0 0 0",
                padding: "6px 8px",
                borderRadius: "5px",
                background: "var(--os-win-bg)",
                border: "1px solid var(--os-border)",
                whiteSpace: "pre-wrap",
                wordBreak: "break-all",
                color: "var(--os-text-secondary)",
              },
              text: item.sql_text,
            })
          : null
      );
    });
    clearEl(listEl, entries);
  };

  const fetchLatestLogs = async () => {
    try {
      const res = await platformApi.getLogs(150);
      store.updateLogs(res.logs || []);
      renderLogItems();
    } catch (err) {
      Toast.error(err.message);
    }
  };

  filterSelect?.addEventListener("change", renderLogItems);
  refreshBtn?.addEventListener("click", fetchLatestLogs);
  clearBtn?.addEventListener("click", async () => {
    try {
      await platformApi.clearLogs();
      store.updateLogs([]);
      renderLogItems();
      Toast.success("日志已清空");
    } catch (err) {
      Toast.error(err.message);
    }
  });

  document.getElementById("btn-menubar-logs")?.addEventListener("click", async () => {
    if (!isAuthorized) return;
    if (!dialog.open) {
      dialog.returnValue = "";
      dialog.showModal();
    }
    await fetchLatestLogs();
  });
}

async function hardReloadWorkbench(triggerBtn = null) {
  if (triggerBtn) {
    triggerBtn.disabled = true;
  }
  try {
    if (typeof window !== "undefined" && "caches" in window && window.caches?.keys) {
      const cacheKeys = await window.caches.keys();
      await Promise.all(cacheKeys.map((key) => window.caches.delete(key)));
    }
  } catch (_err) {
    // 忽略部分浏览器或非安全上下文下的 Cache Storage 限制
  }
  const url = new URL(window.location.href);
  url.searchParams.set("_reload", String(Date.now()));
  window.location.replace(url.toString());
}

function toggleActiveSidebar() {
  const appId = store.state.activeApp || activeWindowAppId;
  if (!appId) return false;
  const session = appWindows.get(appId);
  if (!session) return false;

  if (typeof session.inst?.onShortcutToggleSidebar === "function") {
    const handled = session.inst.onShortcutToggleSidebar();
    if (handled) return true;
  }

  const winBody = session.winBody;
  if (!winBody) return false;

  const findResizer = () => {
    if (winBody._sidebarResizer) return winBody._sidebarResizer;
    const resizers = winBody.querySelectorAll?.(".mac-split-resizer") || [];
    let fallback = null;
    for (const node of resizers) {
      const inst = node?._sidebarResizer;
      if (!inst) continue;
      if (!fallback) fallback = inst;
      if (!node.closest?.("[hidden]")) return inst;
    }
    if (fallback) return fallback;

    const splits = winBody.querySelectorAll?.(".mac-split-view") || [];
    for (const node of splits) {
      const inst = node?._sidebarResizer;
      if (!inst) continue;
      if (!node.closest?.("[hidden]")) return inst;
      if (!fallback) fallback = inst;
    }
    return fallback;
  };

  const resizer = findResizer();
  if (resizer && typeof resizer.toggleCollapse === "function") {
    resizer.toggleCollapse();
    return true;
  }
  return false;
}

/* =========================================================================
   5. 启动引导 (bootstrapWorkbench)
   ========================================================================= */

export async function bootstrapWorkbench() {
  try {
    if (typeof window !== "undefined" && window.location?.href) {
      const cleanUrl = new URL(window.location.href);
      if (cleanUrl.searchParams.has("_reload")) {
        cleanUrl.searchParams.delete("_reload");
        const nextHref = cleanUrl.search
          ? `${cleanUrl.pathname}${cleanUrl.search}${cleanUrl.hash}`
          : `${cleanUrl.pathname}${cleanUrl.hash}`;
        window.history?.replaceState?.(null, "", nextHref);
      }
    }
  } catch (_err) {
    // 忽略受限历史 API 异常
  }

  // 注册键盘图标并静态挂载菜单栏小图标
  registerIconPath(
    "keyboard",
    "M3 7a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7zm4 3h.01M10 10h.01M14 10h.01M17 10h.01M7 13h.01M10 13h.01M14 13h.01M17 13h.01M8 16h8"
  );
  const wsIconSlot = document.getElementById("menubar-icon-workspace");
  if (wsIconSlot) clearEl(wsIconSlot, svgIcon("layers", 12));
  const searchIconSlot = document.getElementById("menubar-icon-search");
  if (searchIconSlot) clearEl(searchIconSlot, svgIcon("search", 13));
  const shortcutsIconSlot = document.getElementById("menubar-icon-shortcuts");
  if (shortcutsIconSlot) clearEl(shortcutsIconSlot, svgIcon("keyboard", 13));
  const activityIconSlot = document.getElementById("menubar-icon-activity");
  if (activityIconSlot) clearEl(activityIconSlot, svgIcon("activity", 13));
  const logsIconSlot = document.getElementById("menubar-icon-logs");
  if (logsIconSlot) clearEl(logsIconSlot, svgIcon("logs", 13));
  const reloadIconSlot = document.getElementById("menubar-icon-reload");
  if (reloadIconSlot) clearEl(reloadIconSlot, svgIcon("refresh", 13));

  const searchBtn = document.getElementById("btn-menubar-search");
  if (searchBtn) {
    searchBtn.title = IS_MAC ? "全局检索元数据 (⌘K)" : "全局检索元数据 (Ctrl+K)";
    const kbdEl = searchBtn.querySelector?.(".menubar-kbd");
    if (kbdEl) kbdEl.textContent = IS_MAC ? "⌘K" : "Ctrl K";
  }

  const shortcutsBtn = document.getElementById("btn-menubar-shortcuts");
  if (shortcutsBtn) {
    shortcutsBtn.title = IS_MAC ? "快捷键速查 (F1 / ⌘/)" : "快捷键速查 (F1 / Ctrl+/)";
    shortcutsBtn.addEventListener("click", () => {
      if (!isAuthorized) return;
      shortcutHud.toggle();
    });
  }

  const activityBtn = document.getElementById("btn-menubar-activity");
  activityBtn?.addEventListener("click", () => {
    if (!isAuthorized) return;
    activityMonitor.toggle();
  });

  const reloadBtn = document.getElementById("btn-menubar-reload");
  reloadBtn?.addEventListener("click", () => {
    hardReloadWorkbench(reloadBtn);
  });

  initThemeToggle();
  startMenubarClock();
  const spotlightCtrl = initSpotlightDialog();
  initLogsDialog();
  initDockAutoHideHover();

  const dockEl = document.getElementById("os-dock");
  const winHostEl = document.getElementById("window-host");
  const loginGateEl = document.getElementById("os-login-gate");

  const stopVcsWatcher = () => {
    if (vcsWatchTimer) {
      clearTimeout(vcsWatchTimer);
      vcsWatchTimer = null;
    }
    vcsWatchMode = "";
    vcsCatchupRemaining = 0;
    vcsBusyPollCount = 0;
    vcsBootstrapRetryCount = 0;
  };

  const scheduleVcsWatch = (delayMs, mode = "normal") => {
    if (vcsWatchTimer) {
      clearTimeout(vcsWatchTimer);
      vcsWatchTimer = null;
    }
    if (!isAuthorized || !store.state.vcsSync?.enabled) {
      vcsWatchMode = "";
      return;
    }
    vcsWatchMode = mode;
    vcsWatchTimer = setTimeout(runVcsWatchPoll, delayMs);
    vcsWatchTimer?.unref?.();
  };

  let deferredReloadInFlight = false;
  const applyDeferredWorkspaceReload = async (pending = null) => {
    const info = pending || activityHub.getPendingWorkspaceReload();
    if (!info || !isAuthorized || deferredReloadInFlight) return false;
    deferredReloadInFlight = true;
    try {
      const freshBoot = await platformApi.bootstrap();
      activityHub.clearPendingWorkspaceReload();
      vcsBootstrapRetryCount = 0;
      vcsCatchupRemaining = 0;
      vcsDeferredToastRev = "";
      if (info.nextPull) vcsLastKnownPullAt = String(info.nextPull);
      if (info.nextRev) vcsLastKnownRev = String(info.nextRev);
      if (info.activeMatchesBound === false) {
        store.applyBootstrap(freshBoot);
      } else {
        store.updateWorkspaces(
          freshBoot.active_workspace,
          freshBoot.workspaces,
          freshBoot
        );
      }
      const shortTag = info.shortRev || (info.nextRev ? String(info.nextRev).slice(0, 7) : "");
      Toast.info(
        shortTag
          ? `已自动同步团队最新工作区 (${shortTag})`
          : "已自动同步团队最新工作区"
      );
      return true;
    } catch (_err) {
      return false;
    } finally {
      deferredReloadInFlight = false;
    }
  };

  activityHub.attach({
    getActiveApp: () => store.state.activeApp || activeWindowAppId || "",
    getAppTitle: (appId) => getAppTitle(appId),
    applyPendingWorkspaceReload: (pending) => applyDeferredWorkspaceReload(pending),
  });
  activityHub.onChange(() => {
    syncActivityMenubarPill();
  });
  activityHub.onIdle(() => {
    if (!isAuthorized) return;
    const pending = activityHub.getPendingWorkspaceReload();
    if (pending) {
      applyDeferredWorkspaceReload(pending);
    }
    if (store.state.vcsSync?.enabled) {
      maybeAutoPromptVcsDistribution(store.state.vcsSync);
    }
  });

  const runVcsWatchPoll = async () => {
    vcsWatchTimer = null;
    vcsWatchMode = "";
    if (!isAuthorized || !store.state.vcsSync?.enabled) {
      stopVcsWatcher();
      return;
    }
    if (vcsPollInFlight) {
      scheduleVcsWatch(VCS_WATCH_CATCHUP_MS, "catchup");
      return;
    }
    vcsPollInFlight = true;
    let nextDelay = VCS_WATCH_NORMAL_MS;
    let nextMode = "normal";
    let needsBootstrapRetry = false;
    try {
      const includeDirtyCheck = !activityHub.hasBlockingActivity();
      const res = await vcsApi.status(includeDirtyCheck);
      const st = res?.state;
      const cfg = res?.config;
      if (st && cfg) {
        const prevRev = vcsLastKnownRev;
        const prevPull = vcsLastKnownPullAt;
        const nextPull = String(st.last_pull_at || "");
        const nextRev = String(st.current_revision || "");
        store.updateVcsSync({
          enabled: Boolean(cfg.enabled),
          provider: cfg.provider || "git",
          status: st.status || "idle",
          busy: Boolean(st.busy),
          startup_sync_pending: Boolean(st.startup_sync_pending),
          repo_url: cfg.repo_url || "",
          branch: st.effective_branch || cfg.branch || "",
          tracked_rel_path: st.tracked_rel_path || "",
          bound_workspace_id: st.bound_workspace_id || "",
          bound_workspace_name: st.bound_workspace_name || "",
          current_revision: nextRev,
          current_short_revision: st.current_short_revision || "",
          local_rollback_revision: st.local_rollback_revision || "",
          local_rollback_short_revision: st.local_rollback_short_revision || "",
          has_local_changes: Boolean(st.has_local_changes),
          auto_sync_enabled: Boolean(cfg.auto_sync_enabled),
          auto_pull_on_startup: cfg.auto_pull_on_startup !== false,
          auto_commit_interval_minutes: Number(cfg.auto_commit_interval_minutes || 15),
          last_sync_at: st.last_sync_at || "",
          last_commit_at: st.last_commit_at || "",
          last_pull_at: nextPull,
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
        });
        syncActivityMenubarPill();
        const pullTimestampAdvanced = Boolean(nextPull && nextPull !== prevPull);
        const pulledNewRev =
          Boolean(nextPull && nextRev && (nextRev !== prevRev || pullTimestampAdvanced)) &&
          (st.last_action === "pulled" || st.last_action === "merged_and_committed" || pullTimestampAdvanced);
        if (pulledNewRev) {
          if (activityHub.hasBlockingActivity()) {
            const shortRev = st.current_short_revision || nextRev.slice(0, 7);
            activityHub.setPendingWorkspaceReload({
              nextPull,
              nextRev,
              shortRev,
              activeMatchesBound: st.active_matches_bound,
            });
            if (vcsDeferredToastRev !== `${nextRev}@${nextPull}`) {
              vcsDeferredToastRev = `${nextRev}@${nextPull}`;
              Toast.info(`团队工作区已更新 (${shortRev})，将在当前任务完成后自动刷新`);
            }
          } else {
            needsBootstrapRetry = true;
            const freshBoot = await platformApi.bootstrap();
            needsBootstrapRetry = false;
            vcsBootstrapRetryCount = 0;
            vcsCatchupRemaining = 0;
            vcsLastKnownPullAt = nextPull;
            vcsLastKnownRev = nextRev;
            activityHub.clearPendingWorkspaceReload();
            if (st.active_matches_bound === false) {
              store.applyBootstrap(freshBoot);
            } else {
              store.updateWorkspaces(
                freshBoot.active_workspace,
                freshBoot.workspaces,
                freshBoot
              );
            }
            Toast.info(`已自动同步团队最新工作区 (${st.current_short_revision || nextRev.slice(0, 7)})`);
          }
        } else {
          vcsBootstrapRetryCount = 0;
          vcsLastKnownPullAt = nextPull;
          vcsLastKnownRev = nextRev;
        }

        if (st.busy || st.startup_sync_pending) {
          vcsBusyPollCount += 1;
          if (vcsBusyPollCount <= VCS_BUSY_CATCHUP_MAX_POLLS) {
            nextMode = "catchup";
            nextDelay = VCS_WATCH_CATCHUP_MS;
          }
        } else {
          vcsBusyPollCount = 0;
          if (vcsCatchupRemaining > 0) {
            vcsCatchupRemaining -= 1;
            if (vcsCatchupRemaining > 0) {
              nextMode = "catchup";
              nextDelay = VCS_WATCH_CATCHUP_MS;
            }
          }
        }
      }
    } catch (_e) {
      // 忽略静默轮询异常；若刚拉取新版本但刷新桌面 bootstrap 瞬时失败，保留短周期重试避免丢失桌面同步
      if (needsBootstrapRetry && vcsBootstrapRetryCount < VCS_BOOTSTRAP_RETRY_MAX) {
        vcsBootstrapRetryCount += 1;
        nextMode = "catchup";
        nextDelay = VCS_WATCH_CATCHUP_MS;
      } else if (vcsCatchupRemaining > 0) {
        vcsCatchupRemaining -= 1;
        if (vcsCatchupRemaining > 0) {
          nextMode = "catchup";
          nextDelay = VCS_WATCH_CATCHUP_MS;
        }
      }
    } finally {
      vcsPollInFlight = false;
      if (isAuthorized && store.state.vcsSync?.enabled) {
        scheduleVcsWatch(nextDelay, nextMode);
      }
    }
  };

  const syncVcsWatcher = ({ startup = false, fromBootstrap = false } = {}) => {
    const vcs = store.state.vcsSync;
    if (!isAuthorized || !vcs?.enabled) {
      stopVcsWatcher();
      return;
    }
    if (fromBootstrap || startup) {
      vcsLastKnownRev = String(vcs.current_revision || "");
      vcsLastKnownPullAt = String(vcs.last_pull_at || "");
    }
    if (startup && vcs.auto_pull_on_startup !== false) {
      vcsCatchupRemaining = VCS_STARTUP_CATCHUP_MAX_POLLS;
    }
    if (vcsPollInFlight) return;
    const needsCatchup = Boolean(vcs.busy || vcs.startup_sync_pending || vcsCatchupRemaining > 0);
    if (needsCatchup) {
      if (!vcsWatchTimer || vcsWatchMode !== "catchup") {
        scheduleVcsWatch(VCS_WATCH_CATCHUP_MS, "catchup");
      }
    } else if (!vcsWatchTimer) {
      scheduleVcsWatch(VCS_WATCH_NORMAL_MS, "normal");
    }
  };

  const enterLoginGate = async (statusPayload = null) => {
    isAuthorized = false;
    stopVcsWatcher();
    activityMonitor.close();
    activityHub.setAuthorized(false);
    systemMenuController?.close();
    shortcutHud.close();
    windowMountSeq += 1;
    detachActiveWindow(winHostEl);
    store.state.activeApp = null;
    if (winHostEl) {
      winHostEl.hidden = true;
    }
    if (dockEl) dockEl.hidden = true;

    let status = statusPayload;
    if (!status) {
      try {
        status = await authApi.status();
      } catch (_e) {
        status = { authorized: false, status: "UNACTIVATED", status_message: "请完成离线激活码验证" };
      }
    }
    if (status?.appearance) {
      store.updateAppearance(status.appearance);
    }
    store.updateLicense(status);
    syncMenubarIndicators();
    authGateController?.render(status);
  };

  const enterAuthorizedDesktop = async (licInfo = null) => {
    isAuthorized = true;
    authGateController?.hide();
    if (dockEl) dockEl.hidden = false;
    if (licInfo) {
      store.updateLicense(licInfo);
    }
    const boot = await platformApi.bootstrap();
    vcsLastKnownRev = String(boot?.vcs_sync?.current_revision || "");
    vcsLastKnownPullAt = String(boot?.vcs_sync?.last_pull_at || "");
    store.applyBootstrap(boot);
    const plugRes = await loadExternalPluginApps(boot.plugins || []);
    if (plugRes.failed?.length) {
      Toast.warn(`部分外置插件前端加载失败 (${plugRes.failed.map((f) => f.plugin_id).join(", ")})`);
    }
    syncMenubarIndicators();
    activityHub.setAuthorized(true);
    syncOpenAppsToActivityHub();
    syncVcsWatcher({ startup: true });
    maybeAutoPromptVcsDistribution(store.state.vcsSync);
    if (!window.__dataogBrowserNoticeShown) {
      window.__dataogBrowserNoticeShown = true;
      const browserCompat = detectBrowserCompatibility();
      if (browserCompat.outdated) {
        const verTag = browserCompat.version ? ` ${browserCompat.version}` : "";
        Toast.warn(
          `当前 ${browserCompat.label}${verTag} 版本偏低：${BROWSER_FULL_NOTICE}`,
          12000
        );
      } else {
        Toast.info(BROWSER_FULL_NOTICE, 7000);
      }
    }
  };

  authGateController = new AuthGateController({
    mountEl: loginGateEl,
    onAuthenticated: async (lic) => {
      await enterAuthorizedDesktop(lic);
    },
    onLocked: async (lic) => {
      await enterLoginGate(lic);
    },
  });

  window.addEventListener("dataog:auth-required", () => {
    if (isAuthorized) {
      enterLoginGate();
    }
  });

  systemMenuController = new SystemMenuController({
    buttonEl: document.getElementById("btn-menubar-home"),
    menuEl: document.getElementById("menubar-apple-menu"),
    isAuthorizedFn: () => isAuthorized,
    onOpenActivityMonitor: () => activityMonitor.open("tasks"),
  });

  window.addEventListener("dataog:open-activity-monitor", () => {
    if (isAuthorized) {
      activityMonitor.open("tasks");
    }
  });

  window.addEventListener("dataog:switch-workspace", async (ev) => {
    const targetWsId = String(ev?.detail?.workspaceId || "").trim();
    if (!isAuthorized || !targetWsId) return;
    const trySwitch = async (force = false) => {
      try {
        const res = await workspaceApi.switchTo(targetWsId, force);
        store.updateWorkspaces(res.active_workspace, res.workspaces, res.bootstrap);
        Toast.success(res.message || "已切换工作区");
      } catch (err) {
        if (!force && (err?.status === 409 || err?.code === "ACTIVE_TASKS_RUNNING")) {
          const confirmed = await confirmProceedWithActiveTasks(err, {
            title: "切换团队共享工作区",
            actionLabel: "仍要切换",
            consequence: "切换工作区将重置已打开的应用窗口并可能中断运行中的任务。",
          });
          if (confirmed) {
            await trySwitch(true);
          }
          return;
        }
        Toast.error(err?.message || "切换工作区失败");
      }
    };
    await trySwitch(false);
  });

  shortcutHub.register({
    id: "builtin.activity_monitor",
    combo: "Alt+Shift+A",
    label: "打开 / 关闭活动监视器",
    category: "窗口与导航",
    allowInInput: true,
    allowInOverlay: true,
    preventDefault: true,
    stopPropagation: true,
    priority: 72,
    builtIn: true,
    handler: () => {
      if (!isAuthorized) return false;
      activityMonitor.toggle();
      return true;
    },
  });

  shortcutHub.attach({
    isAuthorized: () => isAuthorized,
    getActiveAppId: () => store.state.activeApp || activeWindowAppId || null,
    getActiveInstance: () => {
      const id = store.state.activeApp || activeWindowAppId;
      return id ? appWindows.get(id)?.inst || null : null;
    },
    getAppTitle: (appId) => getAppTitle(appId),
    getDesktopApps: () => getDesktopApps(),
    openApp: (appId) => store.openApp(appId),
    minimizeApp: (appId) => store.minimizeApp(appId),
    toggleMaximize: (appId) => store.toggleMaximize(appId),
    isAppMaximized: (appId) => Boolean(appId && store.state.maximizedApps.has(appId)),
    isSystemMenuOpen: () => Boolean(systemMenuController?.isOpen),
    closeSystemMenu: () => systemMenuController?.close?.(),
    openSpotlight: () => spotlightCtrl?.openSpotlight?.(),
    toggleSpotlight: () => spotlightCtrl?.toggleSpotlight?.(),
    toggleShortcutHud: () => shortcutHud.toggle(),
    isShortcutHudOpen: () => shortcutHud.isOpen(),
    closeShortcutHud: () => shortcutHud.close(),
    toggleActiveSidebar: () => toggleActiveSidebar(),
    cycleTheme: () => {
      const next = cycleColorScheme();
      Toast.info(`外观模式：${next.label}`, 1800);
      return next;
    },
  });
  document.getElementById("btn-menubar-dist")?.addEventListener("click", () => {
    if (!isAuthorized) return;
    const vcs = store.state.vcsSync;
    const items = vcs?.distribution?.pending_items || [];
    if (items.length > 0) {
      clearDistributionSessionSnooze();
      openVcsDistributionPromptModal({
        items,
        provider: vcs.provider || "svn",
        autoTriggered: false,
      });
    } else {
      store.openApp("settings", { section: "vcs_sync", tab: "distribution" });
    }
  });
  document.getElementById("btn-menubar-workspace")?.addEventListener("click", () => {
    if (!isAuthorized) return;
    store.openApp("settings", { section: "workspaces" });
  });
  document.getElementById("btn-menubar-ai")?.addEventListener("click", () => {
    if (!isAuthorized) return;
    store.openApp("settings", { section: "llm" });
  });
  document.getElementById("btn-menubar-license")?.addEventListener("click", () => {
    if (!isAuthorized) return;
    authGateController?.openLicenseDetailModal();
  });

  // 红色关闭按钮 (✕) 销毁回调：清理对应模块会话、作用域快捷键与撤销栈并重置摘要
  store.onAppDestroy((appId) => {
    destroyAppSession(appId);
    shortcutHub.clearScope(appId);
    undoHub.clearScope(appId);
    const defSummary = getDefaultAppSummary(appId);
    if (defSummary) {
      store.state.appSummaries[appId] = defSummary;
    }
    syncOpenAppsToActivityHub();
  });

  store.subscribe((_state, reason) => {
    if (reason === "bootstrap" || reason === "appearance" || reason === "apps_changed") {
      syncDesktopAppearance();
    }
    if (reason === "window") {
      syncWindowHost();
      renderMacDock();
      syncMenubarIndicators();
      syncOpenAppsToActivityHub();
    } else if (reason === "summary" || reason === "dock") {
      renderMacDock();
      syncOpenAppsToActivityHub();
    } else if (reason === "workspace_switched") {
      // 切换或合并工作区后，销毁所有声明为工作区态的已缓存模块实例，并清空撤销栈与作用域快捷键
      shortcutHud.close();
      shortcutHub.clearAllScoped();
      undoHub.clearAll();
      const keptAppIds = new Set();
      for (const appManifest of getDesktopApps()) {
        if (!appManifest.resetOnWorkspaceSwitch) {
          keptAppIds.add(appManifest.id);
          continue;
        }
        const staleId = appManifest.id;
        destroyAppSession(staleId);
        shortcutHub.clearScope(staleId);
        undoHub.clearScope(staleId);
        const defSummary = getDefaultAppSummary(staleId);
        if (defSummary) {
          store.state.appSummaries[staleId] = defSummary;
        }
        store.state.maximizedApps.delete(staleId);
      }
      store.state.minimizedApps = (store.state.minimizedApps || []).filter((id) =>
        keptAppIds.has(id)
      );
      if (store.state.activeApp && !keptAppIds.has(store.state.activeApp)) {
        windowMountSeq += 1;
        activeWindowDom = null;
        activeWindowAppId = null;
        syncWindowHost();
      }
      renderMacDock();
      syncMenubarIndicators();
      syncOpenAppsToActivityHub();
    } else if (reason === "vcs_sync_ack") {
      const vcs = store.state.vcsSync;
      if (vcs) {
        vcsLastKnownRev = String(vcs.current_revision || "");
        vcsLastKnownPullAt = String(vcs.last_pull_at || "");
      }
    } else if (reason === "workspace_meta" || reason === "vcs_sync" || reason === "llm" || reason === "logs" || reason === "bootstrap" || reason === "license") {
      syncMenubarIndicators();
      if (reason === "bootstrap") {
        syncVcsWatcher({ fromBootstrap: true });
      } else if (reason === "vcs_sync") {
        syncVcsWatcher();
        maybeAutoPromptVcsDistribution(store.state.vcsSync);
      }
    }
  });

  // 初次渲染背景，随后探测离线授权状态：未激活则先拦截至登录门禁页（内含浏览器建议卡片），已激活直接进入桌面并弹出轻提示
  syncDesktopAppearance();
  syncMenubarIndicators();

  try {
    const authRes = await authApi.status();
    if (authRes.appearance) {
      store.updateAppearance(authRes.appearance);
    }
    if (authRes.authorized) {
      await enterAuthorizedDesktop(authRes.license || authRes);
    } else {
      await enterLoginGate(authRes.license || authRes);
    }
  } catch (err) {
    Toast.error(`初始化失败: ${err.message}`);
    await enterLoginGate();
  }
}

bootstrapWorkbench();
