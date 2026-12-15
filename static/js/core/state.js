/**
 * Data.O.G 全局共享前端状态与 macOS 桌面窗口状态机 (WorkbenchStore)
 * 窗口控制三键语义：
 * - 关闭 (closeApp): 销毁该模块的运行时实例并重置状态，返回桌面
 * - 最小化 (minimizeApp): 保留模块实例与全部编辑状态，停靠至屏幕右下角最小化小抽屉
 * - 最大化 (toggleMaximize): 在常规留白窗口态与全屏工作态间切换
 */

import "../apps/index.js";
import {
  DESKTOP_APPS,
  getDefaultAppSummary,
  getDesktopApp,
  getDesktopApps,
  onDesktopAppsChanged,
  resolveAppRoute,
} from "./app_registry.js";

export { DESKTOP_APPS };

class WorkbenchStore {
  constructor() {
    const initialSummaries = {};
    for (const app of getDesktopApps()) {
      initialSummaries[app.id] = app.defaultSummary || app.title;
    }

    this.state = {
      brandName: "Data.O.G",
      version: "",
      bootId: "",
      about: {
        author: "artxom",
        phone: "131-6111-4561",
        email: "artxom@outlook.com",
        repo_url: "https://github.com/artxom/DataOG",
      },
      storageMode: "SEPARATED",
      license: null,
      activeWorkspace: null,
      workspaces: [],
      vcsSync: null,
      connections: [],
      catalogTrees: {},
      drivers: [],
      driverTemplates: [],
      javaRuntime: { available: false, message: "" },
      appearance: {
        wallpaper_id: "default",
        wallpaper_fit: "cover",
        custom_wallpaper_url: "",
        brand_icon_url: "",
        app_icons: {},
      },
      llmProviders: [],
      llmModels: [],
      standardDictSummary: { total_count: 0, filename: "未导入", imported_at: "" },
      platformAbi: "4.0",
      plugins: [],
      pluginSummary: null,
      updateSummary: null,
      wikiStatus: null,
      modules: [],
      logs: [],

      // 桌面窗口状态机（动态适配全部通过 app_registry 注册的 2.X / 3.0 应用）
      activeApp: null,
      minimizedApps: [], // 已最小化至 Dock 右侧收纳区的应用 ID 列表（严格保留内存状态）
      maximizedApps: new Set(),
      appSummaries: initialSummaries,
      moduleContext: null,
    };
    this.listeners = new Set();
    this.destroyHandlers = new Set();

    onDesktopAppsChanged((apps) => {
      for (const app of apps) {
        if (!this.state.appSummaries[app.id]) {
          this.state.appSummaries[app.id] = app.defaultSummary || app.title;
        }
      }
      this.emit("apps_changed");
    });
  }

  subscribe(fn) {
    this.listeners.add(fn);
    return () => this.listeners.delete(fn);
  }

  onAppDestroy(fn) {
    this.destroyHandlers.add(fn);
    return () => this.destroyHandlers.delete(fn);
  }

  emit(reason = "update") {
    for (const fn of this.listeners) {
      try {
        fn(this.state, reason);
      } catch (_err) {
        // 避免单个监听异常阻断状态广播
      }
    }
  }

  applyBootstrap(data) {
    this.state.brandName = data.brand_name || "Data.O.G";
    if (data.version) {
      this.state.version = String(data.version);
    }
    if (data.boot_id) {
      this.state.bootId = String(data.boot_id);
    }
    if (data.about && typeof data.about === "object") {
      this.state.about = { ...this.state.about, ...data.about };
    }
    if (data.storage_mode) {
      this.state.storageMode = data.storage_mode;
    }
    if (data.license) {
      this.state.license = data.license;
    }
    if (data.active_workspace) {
      this.state.activeWorkspace = data.active_workspace;
    }
    if (Array.isArray(data.workspaces)) {
      this.state.workspaces = data.workspaces;
    }
    if (data.vcs_sync && typeof data.vcs_sync === "object") {
      this.state.vcsSync = data.vcs_sync;
    }
    this.state.connections = data.connections || [];
    this.state.catalogTrees = data.catalog_trees || {};
    this.state.drivers = data.drivers || [];
    this.state.driverTemplates = data.driver_templates || [];
    const rawJre = data.java_runtime || {};
    const jreReady = Boolean(rawJre.jdbc_extension_ready ?? rawJre.available);
    this.state.javaRuntime = {
      ...rawJre,
      jdbc_extension_ready: jreReady,
      available: jreReady,
      note: rawJre.note || rawJre.message || "",
      message: rawJre.note || rawJre.message || "",
    };
    if (data.appearance) {
      this.state.appearance = data.appearance;
    }
    this.state.llmProviders = data.llm_providers || [];
    this.state.llmModels = data.llm_models || [];
    if (data.standard_dict_summary) {
      this.state.standardDictSummary = data.standard_dict_summary;
    }
    if (data.platform_abi) {
      this.state.platformAbi = String(data.platform_abi);
    }
    if (Array.isArray(data.plugins)) {
      this.state.plugins = data.plugins;
    }
    if (data.plugin_summary) {
      this.state.pluginSummary = data.plugin_summary;
    }
    if (data.update_summary) {
      this.state.updateSummary = data.update_summary;
    }
    if (data.wiki_status && typeof data.wiki_status === "object") {
      this.state.wikiStatus = data.wiki_status;
    }
    this.state.modules = data.modules || [];
    this.state.logs = data.logs || [];
    this.emit("bootstrap");
  }

  updateAppearance(appearance) {
    if (!appearance) return;
    this.state.appearance = appearance;
    this.emit("appearance");
  }

  updateLicense(license) {
    this.state.license = license || null;
    this.emit("license");
  }

  updateWorkspaces(activeWorkspace, workspaces, bootstrapData = null) {
    if (bootstrapData) {
      this.applyBootstrap(bootstrapData);
      this.emit("workspace_switched");
    } else {
      if (activeWorkspace) this.state.activeWorkspace = activeWorkspace;
      if (Array.isArray(workspaces)) this.state.workspaces = workspaces;
      this.emit("workspace_meta");
    }
  }

  updateVcsSync(vcsSyncSummary, { ackDesktopSync = false } = {}) {
    if (!vcsSyncSummary || typeof vcsSyncSummary !== "object") return;
    const prev = this.state.vcsSync || {};
    const watchedKeys = [
      "enabled",
      "provider",
      "status",
      "busy",
      "startup_sync_pending",
      "repo_url",
      "branch",
      "tracked_rel_path",
      "bound_workspace_id",
      "bound_workspace_name",
      "current_revision",
      "local_rollback_revision",
      "has_local_changes",
      "auto_sync_enabled",
      "auto_pull_on_startup",
      "auto_commit_interval_minutes",
      "last_sync_at",
      "last_commit_at",
      "last_pull_at",
      "last_error",
    ];
    const prevDistSig = JSON.stringify(prev.distribution?.pending_items || []);
    const nextDistSig = JSON.stringify(vcsSyncSummary.distribution?.pending_items || []);
    const changed =
      !this.state.vcsSync ||
      watchedKeys.some((k) => prev[k] !== vcsSyncSummary[k]) ||
      Number(prev.distribution?.pending_count || 0) !== Number(vcsSyncSummary.distribution?.pending_count || 0) ||
      prevDistSig !== nextDistSig;
    this.state.vcsSync = vcsSyncSummary;
    if (ackDesktopSync) {
      this.emit("vcs_sync_ack");
    }
    if (changed) {
      this.emit("vcs_sync");
    }
  }

  updateLlmState(providers, availableModels) {
    if (Array.isArray(providers)) {
      this.state.llmProviders = providers;
    }
    if (Array.isArray(availableModels)) {
      this.state.llmModels = availableModels;
    }
    this.emit("llm");
  }

  updateConnections(connections, singleCatalogTree = null, connId = "") {
    this.state.connections = connections || [];
    if (singleCatalogTree && connId) {
      this.state.catalogTrees[connId] = singleCatalogTree;
    }
    this.emit("connections");
  }

  updateCatalogTree(connId, tree) {
    if (!connId || !tree) return;
    this.state.catalogTrees[connId] = {
      schema_count: (tree.schemas || []).length,
      table_count: (tree.tables || []).length,
      schemas: tree.schemas || [],
      tables: tree.tables || [],
    };
    this.emit("catalog");
  }

  updateDrivers(drivers) {
    this.state.drivers = drivers || [];
    this.emit("drivers");
  }

  updateStandardDictSummary(summary) {
    if (!summary) return;
    this.state.standardDictSummary = summary;
    this.emit("standards");
  }

  updatePluginSummary(summary) {
    if (!summary || typeof summary !== "object") return;
    this.state.pluginSummary = summary;
    this.emit("plugin_summary");
  }

  updateUpdateSummary(summary) {
    if (!summary || typeof summary !== "object") return;
    this.state.updateSummary = summary;
    this.emit("update_summary");
  }

  updateWikiStatus(wikiStatus) {
    if (!wikiStatus || typeof wikiStatus !== "object") return;
    this.state.wikiStatus = wikiStatus;
    this.emit("wiki_status");
  }

  updateLogs(logs) {
    this.state.logs = logs || [];
    this.emit("logs");
  }

  _normalizeAppId(targetId) {
    return (
      resolveAppRoute(targetId)?.appId ||
      String(targetId || "").trim().toLowerCase()
    );
  }

  setAppSummary(appId, summaryText) {
    const normId = this._normalizeAppId(appId);
    if (!normId || !summaryText) return;
    if (this.state.appSummaries[normId] === summaryText) return;
    this.state.appSummaries[normId] = summaryText;
    this.emit("summary");
  }

  /**
   * 打开或恢复指定桌面应用模块
   */
  openApp(targetId, context = null) {
    const resolved = resolveAppRoute(targetId, context);
    if (!resolved) return;
    const { appId, context: mergedContext } = resolved;

    if (!this.state.appSummaries[appId]) {
      this.state.appSummaries[appId] = getDefaultAppSummary(appId);
    }

    // 若当前已有另一个活动窗口打开，自动将其最小化至右下角抽屉以保护现场状态
    const cur = this.state.activeApp;
    if (cur && cur !== appId && !this.state.minimizedApps.includes(cur)) {
      this.state.minimizedApps = [...this.state.minimizedApps, cur];
    }

    this.state.minimizedApps = this.state.minimizedApps.filter((id) => id !== appId);
    this.state.activeApp = appId;
    this.state.moduleContext = mergedContext;
    this.emit("window");
  }

  /**
   * 兼容公共组件 (DatabaseTree 等) 的跨模块路由调用
   */
  navigateTo(moduleId, context = null) {
    this.openApp(moduleId, context);
  }

  /**
   * 黄色最小化按钮 (−)：保留当前工作状态，缩略进 Dock 分隔线右侧收纳区并返回桌面
   */
  minimizeApp(appId = this.state.activeApp) {
    const normId = this._normalizeAppId(appId);
    if (!normId || !getDesktopApp(normId)) return;
    if (!this.state.minimizedApps.includes(normId)) {
      this.state.minimizedApps = [...this.state.minimizedApps, normId];
    }
    if (this.state.activeApp === normId) {
      this.state.activeApp = null;
    }
    this.emit("window");
  }

  pruneMinimizedApp(targetId) {
    const normId = this._normalizeAppId(targetId);
    if (!normId || !this.state.minimizedApps.includes(normId)) return;
    this.state.minimizedApps = this.state.minimizedApps.filter((id) => id !== normId);
    this.emit("dock");
  }

  /**
   * 点击左上角 Data.O.G 显示桌面（若有打开窗口则挂起进 Dock 右侧收纳区）
   */
  showDesktop() {
    if (this.state.activeApp) {
      this.minimizeApp(this.state.activeApp);
    } else {
      this.emit("window");
    }
  }

  /**
   * 红色关闭按钮 (✕)：回到桌面并彻底销毁重置当前工具的运行时状态
   */
  closeApp(appId = this.state.activeApp) {
    const normId = this._normalizeAppId(appId);
    if (!normId) return;
    this.state.minimizedApps = this.state.minimizedApps.filter((id) => id !== normId);
    this.state.maximizedApps.delete(normId);
    if (this.state.activeApp === normId) {
      this.state.activeApp = null;
    }
    for (const fn of this.destroyHandlers) {
      try {
        fn(normId);
      } catch (_e) {
        // ignore
      }
    }
    this.emit("window");
  }

  /**
   * 绿色最大化按钮 (+)：切换窗口常规留白态 / 沉浸铺满态
   */
  toggleMaximize(appId = this.state.activeApp) {
    const normId = this._normalizeAppId(appId);
    if (!normId) return;
    if (this.state.maximizedApps.has(normId)) {
      this.state.maximizedApps.delete(normId);
    } else {
      this.state.maximizedApps.add(normId);
    }
    this.emit("window");
  }

  consumeModuleContext() {
    const ctx = this.state.moduleContext;
    this.state.moduleContext = null;
    return ctx;
  }
}

export const store = new WorkbenchStore();
