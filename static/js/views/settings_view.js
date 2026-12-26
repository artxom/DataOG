/**
 * Data.O.G 桌面模块 1：系统配置 (SettingsView)
 * 包含十大配置分区：
 * 1. 外观与图标 — 内置壁纸预设、上传本地桌面壁纸、上传 Data.O.G 软件主图标与模块图标（本地持久化）
 * 2. 工作区协作 — 团队共享工作区 (.dataog.db) 新建、切换、导出、导入与增量合并
 * 3. 版本同步 — Git / SVN 团队工作区自动发现、定时自动保存提交、强制提交与版本回退
 * 4. 数据库连接 — 全局共享数据源连接管理
 * 5. JDBC 驱动 — 上传与管理自定义 .jar 驱动包
 * 6. 参考知识库 — 本地离线参考文档与方言知识库管理
 * 7. AI 模型 — 多服务商接入（DeepSeek / Google Gemini / OpenAI 兼容网关）与能力探查
 * 8. 应用插件 — 4.0 外置 .dogapp 插件包管理与 SDK 导出
 * 9. 版本与升级 — 离线增量补丁包升级与回退管理
 * 10. 性能诊断 — 本地运行状态监控与脱敏诊断日志包导出
 */

import { platformApi } from "../core/platform_api.js";
import {
  badge,
  clearEl,
  el,
  pickLocalFile,
  renderAppSquircle,
  renderBrandMark,
} from "../core/dom.js";
import { DESKTOP_APPS, store } from "../core/state.js";
import { undoHub } from "../core/undo_hub.js";
import { Modal } from "../ui/modal.js";
import { SidebarResizer } from "../ui/sidebar_resizer.js";
import { Toast } from "../ui/toast.js";
import { ConnectionsView, renderDriversSection } from "./connections_view.js";
import { DiagnosticsView } from "./diagnostics_view.js";
import { KnowledgeSettingsView } from "./knowledge_view.js";
import { PluginsView } from "./plugins_view.js";
import { UpdatesView } from "./updates_view.js";
import { VcsSyncView } from "./vcs_sync_view.js";
import { WorkspaceView } from "./workspace_view.js";

const WALLPAPER_PRESETS = [
  { id: "default", label: "默认壁纸", bg: "var(--wp-default)" },
  { id: "sonoma", label: "Sonoma", bg: "var(--wp-sonoma)" },
  { id: "sequoia", label: "Sequoia", bg: "var(--wp-sequoia)" },
  { id: "aurora", label: "极光深海", bg: "var(--wp-aurora)" },
];

const SECTIONS = [
  { id: "appearance", label: "外观与图标" },
  { id: "workspaces", label: "工作区协作" },
  { id: "vcs_sync", label: "版本同步" },
  { id: "connections", label: "数据库连接" },
  { id: "drivers", label: "JDBC 驱动" },
  { id: "knowledge", label: "参考知识库" },
  { id: "llm", label: "AI 模型" },
  { id: "plugins", label: "应用插件" },
  { id: "updates", label: "版本与升级" },
  { id: "diagnostics", label: "性能诊断" },
];

export class SettingsView {
  constructor() {
    this.activeSection = "appearance";
    this.connectionsPane = new ConnectionsView({ onChange: () => this.render() });
    this.workspacePane = new WorkspaceView({ onChange: () => this.render() });
    this.vcsSyncPane = new VcsSyncView({ onChange: () => this._updateVcsSidebarBadgeOnly() });
    this.knowledgePane = new KnowledgeSettingsView({ onChange: () => this.render() });
    this.pluginsPane = new PluginsView({ onChange: () => this.render() });
    this.updatesPane = new UpdatesView({ onChange: () => this.render() });
    this.diagnosticsPane = new DiagnosticsView({ onChange: () => this.render() });
    this.selectedProviderId = "deepseek";
    this.llmDraft = null;
    this.newModelInputText = "";
    this.probingLlm = false;
    this.lastProbeResult = null;
    this.refreshHeader = null;

    this.root = el("div", { className: "mac-split-view" });
    this._sidebarResizerCtrl = new SidebarResizer({
      storageKey: "dataog:settings:sidebar_width",
      rootEl: this.root,
      defaultWidth: 210,
      minWidth: 168,
      maxWidth: 420,
    });
    this.sidebarResizer = this._sidebarResizerCtrl.el;
    this._unsub = store.subscribe((_state, reason) => {
      if (reason === "workspace_switched") {
        this.connectionsPane.resetToNew();
      }
      if (reason === "vcs_sync") {
        // 仅原地更新侧栏状态徽章并按需通知当前子面板，绝不重绘整棵配置树破坏其他分区的焦点或滚动位置
        this._updateVcsSidebarBadgeOnly();
        if (this.activeSection === "vcs_sync") {
          this.vcsSyncPane.onExternalStatusUpdate(_state.vcsSync);
        } else if (this.activeSection === "workspaces") {
          const active = typeof document !== "undefined" ? document.activeElement : null;
          const editingInside =
            Boolean(active) &&
            typeof this.root?.contains === "function" &&
            this.root.contains(active) &&
            ["INPUT", "TEXTAREA", "SELECT"].includes(String(active.tagName || "").toUpperCase());
          if (!editingInside) {
            this.workspacePane.render();
          }
        }
        return;
      }
      if (reason === "wiki_status") {
        if (this.activeSection === "updates") {
          this.updatesPane.syncWikiFromStore(_state.wikiStatus);
        }
        return;
      }
      if (["appearance", "apps_changed", "llm", "connections", "drivers", "workspace_switched", "workspace_meta", "bootstrap"].includes(reason)) {
        this.render();
      }
    });
  }

  _buildVcsSidebarBadge() {
    const vcs = store.state.vcsSync;
    if (!vcs?.enabled) return null;
    if (vcs.status === "error") return badge("异常", "danger");
    if (Number(vcs.distribution?.pending_count || 0) > 0) {
      return badge(`可更新 ${vcs.distribution.pending_count}`, "info");
    }
    if (vcs.local_rollback_revision) return badge("本地回退", "warn");
    if (vcs.has_local_changes) return badge("待提交", "warn");
    return badge((vcs.provider || "git").toUpperCase(), "success");
  }

  _updateVcsSidebarBadgeOnly() {
    if (!this._vcsBadgeSlot) return;
    clearEl(this._vcsBadgeSlot, this._buildVcsSidebarBadge());
  }

  destroy() {
    this._sidebarResizerCtrl?.destroy();
    this.vcsSyncPane?.destroy();
    this.knowledgePane?.destroy();
    this.pluginsPane?.destroy();
    this.updatesPane?.destroy();
    this.diagnosticsPane?.destroy();
    this._unsub?.();
  }

  _getActivePane() {
    switch (this.activeSection) {
      case "connections":
        return this.connectionsPane;
      case "workspaces":
      case "workspace":
        return this.workspacePane;
      case "vcs_sync":
        return this.vcsSyncPane;
      case "knowledge":
        return this.knowledgePane;
      case "plugins":
        return this.pluginsPane;
      case "updates":
        return this.updatesPane;
      case "diagnostics":
        return this.diagnosticsPane;
      default:
        return null;
    }
  }

  async onShortcutSave(e) {
    if (this.activeSection === "llm") {
      return await this._saveLlmProvider();
    }
    const pane = this._getActivePane();
    if (typeof pane?.onShortcutSave === "function") {
      return await pane.onShortcutSave(e);
    }
    return { saved: true, message: "系统配置已自动保存" };
  }

  onShortcutEscape(e) {
    const pane = this._getActivePane();
    if (typeof pane?.onShortcutEscape === "function") {
      return Boolean(pane.onShortcutEscape(e));
    }
    return false;
  }

  onShortcutFocusSearch(e) {
    const pane = this._getActivePane();
    if (typeof pane?.onShortcutFocusSearch === "function") {
      return Boolean(pane.onShortcutFocusSearch(e));
    }
    return false;
  }

  async onShortcutRefresh(e) {
    const pane = this._getActivePane();
    if (typeof pane?.onShortcutRefresh === "function") {
      return Boolean(await pane.onShortcutRefresh(e));
    }
    if (typeof pane?.refreshFromServer === "function") {
      await pane.refreshFromServer();
      return true;
    }
    if (this.activeSection === "llm") {
      const res = await platformApi.listLlmProviders();
      if (res?.providers) {
        store.updateLlmState(res.providers, res.available_models);
        this._syncLlmDraftFromStore();
      }
      this.render();
      return true;
    }
    if (this.activeSection === "drivers") {
      const res = await platformApi.listDrivers();
      if (res?.drivers) store.updateDrivers(res.drivers);
      this.render();
      return true;
    }
    if (this.activeSection === "appearance") {
      const res = await platformApi.getAppearance();
      if (res?.appearance) store.updateAppearance(res.appearance);
      this.render();
      return true;
    }
    return false;
  }

  getShortcutHints() {
    const pane = this._getActivePane();
    if (typeof pane?.getShortcutHints === "function") {
      return pane.getShortcutHints();
    }
    const saveLabels = {
      connections: "保存当前数据库连接",
      llm: "保存当前 AI 模型配置",
      vcs_sync: "保存版本同步草稿",
      knowledge: "保存 Embedding 配置",
    };
    const hints = [
      { combo: "Mod+S", label: saveLabels[this.activeSection] || "确认配置已保存" },
      { combo: "Mod+Z", label: "撤销外观 / 连接 / AI / 同步 / 智库变更" },
      { combo: "Alt+R", label: "刷新当前配置分区" },
    ];
    if (this.activeSection === "knowledge") {
      hints.push({ combo: "Mod+F", label: "聚焦知识文档筛选" });
    }
    hints.push({ combo: "Escape", label: "返回概览 / 收起折叠 / 最小化" });
    return hints;
  }

  _getWallpaperLabel(wpId) {
    if (wpId === "custom") return "本地图片";
    return WALLPAPER_PRESETS.find((p) => p.id === wpId)?.label || wpId || "默认壁纸";
  }

  async _updateAppearanceWithUndo(patch, title, detailItem) {
    const cur = store.state.appearance || {};
    const prevPatch = {};
    let changed = false;
    for (const [k, v] of Object.entries(patch || {})) {
      const prevVal = k === "wallpaper_id" ? cur.wallpaper_id || "default" : k === "wallpaper_fit" ? cur.wallpaper_fit || "cover" : cur[k];
      prevPatch[k] = prevVal;
      if (prevVal !== v) changed = true;
    }
    if (!changed) return;
    try {
      const res = await platformApi.updateAppearance(patch);
      store.updateAppearance(res.appearance);
      undoHub.push({
        scopeAppId: "settings",
        scopeLabel: "系统配置",
        title,
        summary: "外观与图标",
        details: detailItem ? [detailItem] : [],
        undo: async () => {
          const r = await platformApi.updateAppearance(prevPatch);
          store.updateAppearance(r.appearance);
        },
        redo: async () => {
          const r = await platformApi.updateAppearance(patch);
          store.updateAppearance(r.appearance);
        },
      });
    } catch (err) {
      Toast.error(err.message);
    }
  }

  _buildLlmPayload(extra = {}) {
    const d = this.llmDraft;
    if (!d) return { ...extra };
    const rawCw = String(d.context_window ?? "").trim();
    const cwNum = rawCw === "" ? 0 : Number(rawCw);
    return {
      provider_id: d.provider_id || undefined,
      name: String(d.name || "").trim(),
      provider_type: d.provider_type || "OPENAI_COMPATIBLE",
      enabled: Boolean(d.enabled),
      base_url: String(d.base_url || "").trim(),
      api_key: d.api_key || undefined,
      default_model: String(d.default_model || "").trim(),
      models: Array.isArray(d.models) ? d.models : [],
      is_default: Boolean(d.is_default),
      context_window: Number.isFinite(cwNum) && cwNum >= 0 ? Math.floor(cwNum) : 0,
      model_tier: d.model_tier || "",
      ...extra,
    };
  }

  _toNonSecretLlmPayload(p) {
    if (!p) return null;
    const rawCw = p.extra?.context_window ?? p.context_window ?? 0;
    const cwNum = Number(rawCw);
    return {
      provider_id: p.provider_id,
      name: p.name || "",
      provider_type: p.provider_type || "OPENAI_COMPATIBLE",
      enabled: Boolean(p.enabled),
      base_url: p.base_url || "",
      default_model: p.default_model || "",
      models: [...(p.models || [])],
      is_default: Boolean(p.is_default),
      context_window: Number.isFinite(cwNum) && cwNum >= 0 ? Math.floor(cwNum) : 0,
      model_tier: p.extra?.model_tier ?? p.model_tier ?? "",
    };
  }

  async _saveLlmProvider() {
    if (!this.llmDraft) {
      this._syncLlmDraftFromStore();
    }
    const d = this.llmDraft;
    if (!d) return { saved: false };
    try {
      const payload = this._buildLlmPayload();
      const prevProv = d.provider_id
        ? (store.state.llmProviders || []).find((p) => p.provider_id === d.provider_id)
        : null;
      const prevNonSecret = prevProv ? this._toNonSecretLlmPayload(prevProv) : null;

      const res = d.provider_id
        ? await platformApi.updateLlmProvider(d.provider_id, payload)
        : await platformApi.saveLlmProvider(payload);
      store.updateLlmState(res.providers, res.available_models);
      this._syncLlmDraftFromStore(res.provider.provider_id);

      if (prevNonSecret && res?.provider?.provider_id) {
        const nextNonSecret = this._toNonSecretLlmPayload(res.provider);
        const diffFields = [
          ["name", "服务商名称", (v) => v || "未命名"],
          ["enabled", "启用状态", (v) => (v ? "已启用" : "已停用")],
          ["is_default", "默认服务商", (v) => (v ? "是" : "否")],
          ["base_url", "API 地址", (v) => v || "空"],
          ["default_model", "默认模型", (v) => v || "未指定"],
          ["context_window", "上下文窗口", (v) => (Number(v) > 0 ? `${v}` : "自动")],
          ["model_tier", "推理档位", (v) => v || "自动"],
        ];
        const details = [];
        for (const [key, label, fmt] of diffFields) {
          if (String(prevNonSecret[key] ?? "") !== String(nextNonSecret[key] ?? "")) {
            details.push({
              label,
              before: fmt(prevNonSecret[key]),
              after: fmt(nextNonSecret[key]),
              tone: "accent",
            });
          }
        }
        if ((prevNonSecret.models || []).join(",") !== (nextNonSecret.models || []).join(",")) {
          details.push({
            label: "可用模型数",
            before: `${(prevNonSecret.models || []).length} 个`,
            after: `${(nextNonSecret.models || []).length} 个`,
            tone: "neutral",
          });
        }
        if (details.length > 0) {
          const provId = prevNonSecret.provider_id;
          undoHub.push({
            scopeAppId: "settings",
            scopeLabel: "系统配置",
            title: `修改 AI 服务商「${nextNonSecret.name || prevNonSecret.name}」`,
            summary: nextNonSecret.base_url || provId,
            details,
            undo: async () => {
              const r = await platformApi.updateLlmProvider(provId, prevNonSecret);
              store.updateLlmState(r.providers, r.available_models);
              this._syncLlmDraftFromStore(provId);
              this.render();
            },
            redo: async () => {
              const r = await platformApi.updateLlmProvider(provId, nextNonSecret);
              store.updateLlmState(r.providers, r.available_models);
              this._syncLlmDraftFromStore(provId);
              this.render();
            },
          });
        }
      }

      Toast.success("已保存");
      this.render();
      return { saved: true, message: "AI 模型配置已保存", toastShown: true };
    } catch (err) {
      Toast.error(err.message);
      return { saved: false };
    }
  }

  getHeaderParts() {
    const secTitle = SECTIONS.find((s) => s.id === this.activeSection)?.label || "系统配置";
    store.setAppSummary("settings", secTitle);
    return {
      center: el("span", { style: { fontSize: "12.5px", fontWeight: "600", color: "var(--os-text-secondary)" }, text: secTitle }),
      right: null,
    };
  }

  mount(container, context = null, refreshHeader = null) {
    this.refreshHeader = refreshHeader;
    if (context?.section && SECTIONS.some((s) => s.id === context.section)) {
      this.activeSection = context.section;
    }
    if (context?.createNew) {
      this.activeSection = "connections";
      this.connectionsPane.resetToNew();
    }
    clearEl(container, this.root);
    this._syncLlmDraftFromStore();
    if (this.activeSection !== "vcs_sync") {
      this.vcsSyncPane.deactivate();
    }
    if (this.activeSection === "workspaces") {
      this.workspacePane.refreshFromServer();
    } else if (this.activeSection === "vcs_sync") {
      if (context?.tab) {
        this.vcsSyncPane.setActiveTab(context.tab);
      }
      this.vcsSyncPane.refreshFromServer();
    } else if (this.activeSection === "knowledge") {
      this.knowledgePane.refreshFromServer();
    } else if (this.activeSection === "plugins") {
      this.pluginsPane.refreshFromServer();
    } else if (this.activeSection === "updates") {
      this.updatesPane.refreshFromServer();
    } else if (this.activeSection === "diagnostics") {
      this.diagnosticsPane.refreshFromServer();
    }
    this.render();
    this.refreshHeader?.();
  }

  _syncLlmDraftFromStore(forceId = "") {
    const providers = store.state.llmProviders || [];
    if (!providers.length) return;
    const targetId = forceId || this.selectedProviderId || providers[0].provider_id;
    const found = providers.find((p) => p.provider_id === targetId) || providers[0];
    this.selectedProviderId = found.provider_id;
    this.llmDraft = {
      provider_id: found.provider_id,
      name: found.name || "",
      provider_type: found.provider_type || "OPENAI_COMPATIBLE",
      enabled: Boolean(found.enabled),
      base_url: found.base_url || "",
      api_key: "",
      has_api_key: Boolean(found.has_api_key),
      api_key_masked: found.api_key_masked || "",
      default_model: found.default_model || "",
      models: [...(found.models || [])],
      is_default: Boolean(found.is_default),
      context_window: found.extra?.context_window ? String(found.extra.context_window) : "",
      model_tier: found.extra?.model_tier || "",
      model_probes: found.extra?.model_probes && typeof found.extra.model_probes === "object"
        ? { ...found.extra.model_probes }
        : {},
    };
  }

  async _uploadImageSlot(slot) {
    const file = await pickLocalFile("image/png,image/jpeg,image/webp,image/gif");
    if (!file) return;
    try {
      const res = await platformApi.uploadAppearanceAsset(file, slot);
      store.updateAppearance(res.appearance);
      Toast.success("已保存至本地");
    } catch (err) {
      Toast.error(err.message);
    }
  }

  async _resetSlot(slot) {
    try {
      const res = await platformApi.resetAppearance(slot);
      store.updateAppearance(res.appearance);
      Toast.success("已恢复默认");
    } catch (err) {
      Toast.error(err.message);
    }
  }

  _renderAppearanceSection() {
    const app = store.state.appearance || {};
    const wpId = app.wallpaper_id || "default";
    const wpFit = app.wallpaper_fit || "cover";
    const hasCustomWp = Boolean(app.custom_wallpaper_url);

    const swatches = WALLPAPER_PRESETS.map((p) =>
      el(
        "button",
        {
          type: "button",
          className: `wp-swatch ${wpId === p.id ? "is-active" : ""}`,
          style: { backgroundImage: p.bg },
          onClick: () =>
            this._updateAppearanceWithUndo({ wallpaper_id: p.id }, "切换桌面壁纸", {
              label: "桌面壁纸",
              before: this._getWallpaperLabel(wpId),
              after: p.label,
              tone: "accent",
            }),
        },
        el("span", { className: "wp-swatch-label", text: p.label })
      )
    );

    if (hasCustomWp) {
      swatches.push(
        el(
          "button",
          {
            type: "button",
            className: `wp-swatch ${wpId === "custom" ? "is-active" : ""}`,
            style: {
              backgroundImage: `url("${app.custom_wallpaper_url}")`,
              backgroundSize: "cover",
              backgroundPosition: "center",
            },
            onClick: () =>
              this._updateAppearanceWithUndo({ wallpaper_id: "custom" }, "切换桌面壁纸", {
                label: "桌面壁纸",
                before: this._getWallpaperLabel(wpId),
                after: "本地图片",
                tone: "accent",
              }),
          },
          el("span", { className: "wp-swatch-label", text: "本地图片" })
        )
      );
    }

    const fitGroup = el(
      "div",
      { className: "seg-group" },
      [
        { id: "cover", label: "铺满" },
        { id: "contain", label: "适应" },
      ].map((opt) =>
        el("button", {
          type: "button",
          className: `seg-btn ${wpFit === opt.id ? "is-active" : ""}`,
          text: opt.label,
          onClick: () =>
            this._updateAppearanceWithUndo({ wallpaper_fit: opt.id }, "调整壁纸适配模式", {
              label: "壁纸显示",
              before: wpFit === "contain" ? "适应" : "铺满",
              after: opt.label,
              tone: "accent",
            }),
        })
      )
    );

    const wpBox = el(
      "div",
      { className: "mac-group-box mac-section" },
      el(
        "div",
        { className: "mac-section-header" },
        el("h3", { className: "mac-section-title", text: "桌面壁纸" }),
        el(
          "div",
          { style: { display: "flex", alignItems: "center", gap: "8px" } },
          fitGroup,
          el("button", {
            type: "button",
            className: "mac-btn mac-btn-sm mac-btn-primary",
            text: "上传壁纸",
            onClick: () => this._uploadImageSlot("wallpaper"),
          }),
          hasCustomWp
            ? el("button", {
                type: "button",
                className: "mac-btn mac-btn-sm",
                text: "恢复默认",
                onClick: () => this._resetSlot("wallpaper"),
              })
            : null
        )
      ),
      el("div", { className: "wp-grid" }, swatches)
    );

    // 软件主图标 + 五大模块图标
    const brandCard = el(
      "div",
      { className: "icon-slot-card" },
      el(
        "div",
        { className: "icon-slot-info" },
        renderBrandMark(app, "md"),
        el(
          "div",
          {},
          el("div", { style: { fontWeight: "600", fontSize: "12.5px" }, text: "Data.O.G 主图标" }),
          el("div", { style: { fontSize: "11px", color: "var(--os-muted)" }, text: app.brand_icon_url ? "已自定义" : "默认图标" })
        )
      ),
      el(
        "div",
        { style: { display: "flex", gap: "5px" } },
        el("button", {
          type: "button",
          className: "btn btn-xs",
          text: "上传",
          onClick: () => this._uploadImageSlot("brand"),
        }),
        app.brand_icon_url
          ? el("button", {
              type: "button",
              className: "btn btn-xs btn-ghost",
              text: "重置",
              onClick: () => this._resetSlot("brand"),
            })
          : null
      )
    );

    const moduleCards = DESKTOP_APPS.map((m) => {
      const hasCustom = Boolean(app.app_icons?.[m.id]);
      return el(
        "div",
        { className: "icon-slot-card" },
        el(
          "div",
          { className: "icon-slot-info" },
          renderAppSquircle(m.id, app, "md", m),
          el(
            "div",
            {},
            el("div", { style: { fontWeight: "600", fontSize: "12.5px" }, text: m.title }),
            el("div", { style: { fontSize: "11px", color: "var(--os-muted)" }, text: hasCustom ? "已自定义" : "默认图标" })
          )
        ),
        el(
          "div",
          { style: { display: "flex", gap: "5px" } },
          el("button", {
            type: "button",
            className: "btn btn-xs",
            text: "上传",
            onClick: () => this._uploadImageSlot(`app:${m.id}`),
          }),
          hasCustom
            ? el("button", {
                type: "button",
                className: "btn btn-xs btn-ghost",
                text: "重置",
                onClick: () => this._resetSlot(`app:${m.id}`),
              })
            : null
        )
      );
    });

    const iconsBox = el(
      "div",
      { className: "mac-group-box mac-section" },
      el(
        "div",
        { className: "mac-section-header" },
        el("h3", { className: "mac-section-title", text: "软件与模块图标" }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm",
          text: "全部恢复默认",
          onClick: () => this._resetSlot("all_icons"),
        })
      ),
      el("div", { className: "icon-customizer-grid" }, brandCard, ...moduleCards)
    );

    return el("div", { className: "mac-section", style: { gap: "16px" } }, wpBox, iconsBox);
  }

  _renderLlmSection() {
    const providers = store.state.llmProviders || [];
    if (!this.llmDraft && providers.length) {
      this._syncLlmDraftFromStore();
    }
    if (!this.llmDraft) {
      this.llmDraft = {
        provider_id: "",
        name: "新服务商",
        provider_type: "OPENAI_COMPATIBLE",
        enabled: true,
        base_url: "https://api.openai.com/v1",
        api_key: "",
        has_api_key: false,
        api_key_masked: "",
        default_model: "",
        models: [],
        is_default: false,
        context_window: "",
        model_tier: "",
        model_probes: {},
      };
    }
    const d = this.llmDraft;
    const isBuiltin = ["deepseek", "gemini", "custom"].includes(d.provider_id);

    const providerList = el(
      "div",
      {
        style: {
          width: "190px",
          flexShrink: "0",
          display: "flex",
          flexDirection: "column",
          gap: "4px",
        },
      },
      ...providers.map((p) =>
        el(
          "button",
          {
            type: "button",
            className: `mac-nav-item ${p.provider_id === d.provider_id ? "is-active" : ""}`,
            onClick: () => {
              this._syncLlmDraftFromStore(p.provider_id);
              this.render();
            },
          },
          el(
            "span",
            { style: { display: "inline-flex", alignItems: "center", gap: "7px", overflow: "hidden" } },
            el("span", { className: `dot ${p.has_api_key && p.enabled ? "dot-success" : "dot-muted"}` }),
            el("span", { style: { overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }, text: p.name })
          ),
          p.is_default ? badge("默认", "info") : null
        )
      ),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm",
        style: { marginTop: "6px" },
        text: "+ 新增兼容端点",
        onClick: () => {
          this.selectedProviderId = "";
          this.llmDraft = {
            provider_id: "",
            name: "自定义端点",
            provider_type: "OPENAI_COMPATIBLE",
            enabled: true,
            base_url: "https://api.siliconflow.cn/v1",
            api_key: "",
            has_api_key: false,
            api_key_masked: "",
            default_model: "deepseek-ai/DeepSeek-V3",
            models: ["deepseek-ai/DeepSeek-V3"],
            is_default: false,
            context_window: "",
            model_tier: "",
            model_probes: {},
          };
          this.lastProbeResult = null;
          this.render();
        },
      })
    );

    const buildPayload = (extra = {}) => this._buildLlmPayload(extra);

    const modelChips = (d.models || []).map((m) =>
      el(
        "span",
        {
          className: `filter-pill ${d.default_model === m ? "is-active" : ""}`,
          title: "点击设为默认模型",
          onClick: () => {
            d.default_model = m;
            this.render();
          },
        },
        el("span", { className: "mono", text: m }),
        el("span", {
          text: "×",
          style: { marginLeft: "4px", opacity: "0.7" },
          title: "移除模型",
          onClick: (ev) => {
            ev.stopPropagation();
            d.models = d.models.filter((x) => x !== m);
            if (d.default_model === m) d.default_model = d.models[0] || "";
            this.render();
          },
        })
      )
    );

    const addModelInput = el("input", {
      className: "mac-input mac-input-sm mono",
      style: { width: "165px" },
      placeholder: "输入模型 ID 回车添加",
      value: this.newModelInputText,
      onInput: (e) => (this.newModelInputText = e.target.value),
      onKeydown: (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          const val = this.newModelInputText.trim();
          if (val && !d.models.includes(val)) {
            d.models.push(val);
            if (!d.default_model) d.default_model = val;
            this.newModelInputText = "";
            this.render();
          }
        }
      },
    });

    const detailBox = el(
      "div",
      { className: "mac-group-box mac-section", style: { flex: "1", minWidth: "0" } },
      el(
        "div",
        { className: "mac-section-header" },
        el(
          "div",
          { style: { display: "flex", alignItems: "center", gap: "10px", flexWrap: "wrap" } },
          el("input", {
            className: "mac-input",
            style: { width: "170px", fontWeight: "600" },
            value: d.name,
            readonly: isBuiltin,
            onInput: (e) => (d.name = e.target.value),
          }),
          el(
            "label",
            { style: { display: "inline-flex", alignItems: "center", gap: "5px", fontSize: "12px" } },
            el("input", {
              type: "checkbox",
              checked: Boolean(d.enabled),
              onChange: (e) => (d.enabled = e.target.checked),
            }),
            el("span", { text: "启用" })
          ),
          el(
            "label",
            { style: { display: "inline-flex", alignItems: "center", gap: "5px", fontSize: "12px" } },
            el("input", {
              type: "checkbox",
              checked: Boolean(d.is_default),
              onChange: (e) => (d.is_default = e.target.checked),
            }),
            el("span", { text: "默认服务商" })
          )
        ),
        !isBuiltin && d.provider_id
          ? el("button", {
              type: "button",
              className: "btn btn-xs btn-danger",
              text: "删除",
              onClick: async () => {
                const ok = await Modal.confirm({
                  title: "删除服务商",
                  message: `确定删除「${d.name}」吗？`,
                  confirmText: "删除",
                  danger: true,
                });
                if (!ok) return;
                try {
                  const res = await platformApi.deleteLlmProvider(d.provider_id);
                  store.updateLlmState(res.providers, res.available_models);
                  this._syncLlmDraftFromStore("deepseek");
                  Toast.success("已删除");
                  this.render();
                } catch (err) {
                  Toast.error(err.message);
                }
              },
            })
          : null
      ),
      el(
        "div",
        { className: "form-grid" },
        el(
          "div",
          { className: "form-field span-2" },
          el("label", { className: "form-label", text: "API 地址 (OpenAI 兼容 Base URL)" }),
          el("input", {
            className: "mac-input mono",
            value: d.base_url,
            placeholder: "https://api.deepseek.com",
            onInput: (e) => (d.base_url = e.target.value),
          })
        ),
        el(
          "div",
          { className: "form-field span-2" },
          el(
            "div",
            { style: { display: "flex", justifyContent: "space-between", alignItems: "center" } },
            el("label", { className: "form-label", text: "API Key" }),
            d.has_api_key
              ? el("button", {
                  type: "button",
                  className: "btn btn-xs btn-ghost",
                  text: "清空已存密钥",
                  onClick: async () => {
                    try {
                      const res = await platformApi.saveLlmProvider(buildPayload({ clear_api_key: true }));
                      store.updateLlmState(res.providers, res.available_models);
                      this._syncLlmDraftFromStore(res.provider.provider_id);
                      Toast.success("已清空密钥");
                      this.render();
                    } catch (err) {
                      Toast.error(err.message);
                    }
                  },
                })
              : null
          ),
          el("input", {
            className: "mac-input mono",
            type: "password",
            autocomplete: "new-password",
            value: d.api_key,
            placeholder: d.has_api_key ? `已保存 (${d.api_key_masked})，留空保持不变` : "sk-...",
            onInput: (e) => (d.api_key = e.target.value),
          })
        ),
        el(
          "div",
          { className: "form-field span-2" },
          el(
            "div",
            { style: { display: "flex", justifyContent: "space-between", alignItems: "center" } },
            el("label", { className: "form-label", text: "默认模型" }),
            el("button", {
              type: "button",
              className: "btn btn-xs",
              text: "拉取远端模型",
              onClick: async () => {
                try {
                  const res = await platformApi.fetchLlmModels(buildPayload());
                  d.models = res.models || d.models;
                  d.default_model = res.default_model || d.default_model;
                  store.updateLlmState(res.providers, res.available_models);
                  Toast.success(res.message || "模型列表已同步");
                  this.render();
                } catch (err) {
                  Toast.error(err.message);
                }
              },
            })
          ),
          el("input", {
            className: "mac-input mono",
            value: d.default_model,
            placeholder: "deepseek-chat / gemini-2.5-flash",
            onInput: (e) => (d.default_model = e.target.value),
          })
        ),
        el(
          "div",
          { className: "form-field" },
          el("label", { className: "form-label", text: "自定义上下文窗口 (Tokens，留空自动探查)" }),
          el("input", {
            className: "mac-input mono",
            type: "number",
            min: "0",
            step: "1024",
            value: d.context_window ?? "",
            placeholder: "留空自动探查（如 32768 / 128000）",
            onInput: (e) => (d.context_window = e.target.value),
          })
        ),
        el(
          "div",
          { className: "form-field" },
          el("label", { className: "form-label", text: "模型推理档位（控制有效长文甜蜜区）" }),
          el(
            "select",
            {
              className: "mac-input",
              "aria-label": "模型推理档位",
              onChange: (e) => {
                d.model_tier = e.target.value;
              },
            },
            [
              { v: "", label: "自动识别（推荐）" },
              { v: "flagship", label: "旗舰长文 (flagship · 高推理预算)" },
              { v: "standard", label: "标准均衡 (standard)" },
              { v: "lightweight", label: "轻量/极速 (lightweight · 强收敛防遗忘)" },
            ].map((item) => {
              const opt = el("option", { value: item.v, text: item.label });
              if ((d.model_tier || "") === item.v) opt.selected = true;
              return opt;
            })
          )
        )
      ),
      this._renderLlmProbeCard(d),
      el(
        "div",
        { className: "mac-section", style: { marginTop: "4px" } },
        el("label", { className: "form-label", text: "可用模型列表（点击设为默认）" }),
        el("div", { className: "filter-pills" }, ...modelChips, addModelInput)
      ),
      el(
        "div",
        { style: { display: "flex", justifyContent: "flex-end", gap: "8px", marginTop: "10px", flexWrap: "wrap" } },
        el("button", {
          type: "button",
          className: "mac-btn ai-llm-probe-btn",
          disabled: this.probingLlm,
          text: this.probingLlm ? "探查中..." : "探查能力与窗口",
          onClick: async () => {
            if (this.probingLlm) return;
            this.probingLlm = true;
            this.render();
            try {
              const res = await platformApi.probeLlmModel(
                buildPayload({ model: d.default_model.trim(), force_refresh: true })
              );
              this.lastProbeResult = res;
              if (res.providers && res.available_models) {
                store.updateLlmState(res.providers, res.available_models);
                // 仅同步最新探查缓存，严禁覆盖用户在表单中尚未保存的 api_key / base_url / model_tier 草稿
                if (d.provider_id && this.llmDraft && this.llmDraft.provider_id === d.provider_id) {
                  const matchedProv = res.providers.find((p) => p.provider_id === d.provider_id);
                  if (matchedProv?.extra?.model_probes && typeof matchedProv.extra.model_probes === "object") {
                    this.llmDraft.model_probes = { ...matchedProv.extra.model_probes };
                  }
                }
              }
              Toast.success(res.message || "模型能力探查完成");
            } catch (err) {
              Toast.error(err.message || "模型能力探查失败");
            } finally {
              this.probingLlm = false;
              this.render();
            }
          },
        }),
        el("button", {
          type: "button",
          className: "mac-btn",
          text: "连通检测",
          onClick: async () => {
            try {
              const res = await platformApi.testLlmProvider(buildPayload());
              Toast.success(res.message || "连通正常");
            } catch (err) {
              Toast.error(err.message);
            }
          },
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: "保存配置",
          onClick: () => this._saveLlmProvider(),
        })
      )
    );

    return el(
      "div",
      { style: { display: "flex", gap: "16px", alignItems: "flex-start" } },
      providerList,
      detailBox
    );
  }

  _renderLlmProbeCard(d) {
    const modelName = String(d?.default_model || "").trim();
    const cachedProbe = modelName && d?.model_probes ? d.model_probes[modelName] : null;
    const availModel = (store.state.llmModels || []).find(
      (m) => m.provider_id === d.provider_id && m.model === modelName
    );
    const liveCaps =
      this.lastProbeResult &&
      this.lastProbeResult.model === modelName &&
      (!d.provider_id || this.lastProbeResult.provider_id === d.provider_id)
        ? this.lastProbeResult.capabilities
        : null;
    const caps = liveCaps || availModel || null;
    if (!caps && !cachedProbe) return null;

    const fmtTok = (n) => {
      const v = Number(n || 0);
      if (v >= 1000000) return `${(v / 1000000).toFixed(v % 1000000 === 0 ? 0 : 1)}M`;
      if (v >= 1000) return `${Math.round(v / 1000)}K`;
      return String(Math.round(v));
    };
    const tierMap = {
      flagship: "旗舰",
      standard: "标准",
      lightweight: "轻量/极速",
    };
    const ctxWin = Number(caps?.context_window || cachedProbe?.context_window || 64000);
    const effBudget = Number(caps?.effective_reasoning_budget || caps?.attachment_budget || 0);
    const tier = String(caps?.model_tier || "standard");
    const ttftMs = Number(caps?.ttft_ms || cachedProbe?.ttft_ms || 0);
    const tokRatio = Number(caps?.token_ratio || cachedProbe?.token_ratio || 0);
    const source = String(caps?.source || caps?.probe_source || cachedProbe?.source || "heuristic");
    const probedAt = String(caps?.probed_at || cachedProbe?.probed_at || "");

    return el(
      "div",
      {
        className: "ai-llm-probe-readout",
        style: {
          marginTop: "6px",
          padding: "8px 10px",
          borderRadius: "8px",
          border: "1px solid var(--os-border)",
          background: "var(--os-subtle-bg)",
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          gap: "6px",
          fontSize: "11.5px",
        },
      },
      el("strong", { text: `模型能力档案 · ${modelName || "未指定"}` }),
      badge(`窗口 ${fmtTok(ctxWin)}`, "info"),
      effBudget > 0 ? badge(`甜蜜区 ${fmtTok(effBudget)}`, tier === "lightweight" ? "warn" : "success") : null,
      badge(`档位: ${tierMap[tier] || tier}`, tier === "lightweight" ? "warn" : "neutral"),
      ttftMs > 0 ? badge(`TTFT ${(ttftMs / 1000).toFixed(2)}s`, "neutral") : null,
      tokRatio > 0 && tokRatio !== 1.0 ? badge(`Token系数 ${tokRatio.toFixed(2)}x`, "neutral") : null,
      caps?.supports_thinking ? badge("支持深度思考", "info") : null,
      el("span", {
        className: "muted",
        style: { marginLeft: "auto", fontSize: "11px" },
        text: probedAt ? `来源: ${source} · ${probedAt}` : `来源: ${source}`,
      })
    );
  }

  render() {
    const sidebar = el(
      "aside",
      { className: "mac-sidebar" },
      SECTIONS.map((s) =>
        el(
          "button",
          {
            type: "button",
            className: `mac-nav-item ${this.activeSection === s.id ? "is-active" : ""}`,
            onClick: () => {
              const prevSection = this.activeSection;
              this.activeSection = s.id;
              if (prevSection === "vcs_sync" && s.id !== "vcs_sync") {
                this.vcsSyncPane.deactivate();
              }
              if (s.id === "workspaces") {
                this.workspacePane.refreshFromServer();
              } else if (s.id === "vcs_sync") {
                this.vcsSyncPane.refreshFromServer();
              } else if (s.id === "knowledge") {
                this.knowledgePane.refreshFromServer();
              } else if (s.id === "plugins") {
                this.pluginsPane.refreshFromServer();
              } else if (s.id === "updates") {
                this.updatesPane.refreshFromServer();
              } else if (s.id === "diagnostics") {
                this.diagnosticsPane.refreshFromServer();
              }
              this.render();
              this.refreshHeader?.();
            },
          },
          el("span", { text: s.label }),
          s.id === "connections" && store.state.connections.length
            ? badge(store.state.connections.length, "neutral")
            : s.id === "workspaces" && store.state.workspaces.length > 1
            ? badge(store.state.workspaces.length, "neutral")
            : s.id === "vcs_sync"
            ? (() => {
                const slot = el("span", { style: { display: "inline-flex", alignItems: "center" } }, this._buildVcsSidebarBadge());
                this._vcsBadgeSlot = slot;
                return slot;
              })()
            : s.id === "plugins" && (this.pluginsPane?.status?.quarantined_count || store.state.pluginSummary?.quarantined_count) > 0
            ? badge(this.pluginsPane?.status?.quarantined_count || store.state.pluginSummary?.quarantined_count, "danger")
            : s.id === "plugins" && (this.pluginsPane?.status?.restart_required || store.state.pluginSummary?.restart_required)
            ? badge("待重启", "warn")
            : s.id === "updates" && (this.updatesPane?.status?.restart_required || store.state.bootstrap?.update_summary?.restart_required)
            ? badge("待重启", "warn")
            : s.id === "updates" && this.updatesPane?.status?.install_dir_pending_count > 0
            ? badge(this.updatesPane.status.install_dir_pending_count, "info")
            : null
        )
      )
    );

    let paneBody;
    if (this.activeSection === "appearance") {
      paneBody = this._renderAppearanceSection();
    } else if (this.activeSection === "workspaces") {
      this.workspacePane.render();
      paneBody = this.workspacePane.root;
    } else if (this.activeSection === "vcs_sync") {
      this.vcsSyncPane.render();
      paneBody = this.vcsSyncPane.root;
    } else if (this.activeSection === "connections") {
      this.connectionsPane.render();
      paneBody = this.connectionsPane.root;
    } else if (this.activeSection === "drivers") {
      paneBody = renderDriversSection(() => this.render());
    } else if (this.activeSection === "knowledge") {
      this.knowledgePane.render();
      paneBody = this.knowledgePane.root;
    } else if (this.activeSection === "plugins") {
      this.pluginsPane.render();
      paneBody = this.pluginsPane.root;
    } else if (this.activeSection === "updates") {
      this.updatesPane.render();
      paneBody = this.updatesPane.root;
    } else if (this.activeSection === "diagnostics") {
      this.diagnosticsPane.render();
      paneBody = this.diagnosticsPane.root;
    } else {
      paneBody = this._renderLlmSection();
    }

    this._sidebarResizerCtrl.attach(sidebar);
    clearEl(
      this.root,
      sidebar,
      this.sidebarResizer,
      el("div", { className: "mac-pane mac-pane-padded" }, paneBody)
    );
  }
}
