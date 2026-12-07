/**
 * 渤海银行元数据登记模板导出插件主视图 (view.js)
 * 遵循 macOS HIG 规范与 Data.O.G 4.0 底座契约：
 * - 左侧栏复用 SidebarResizer + DatabaseTree（接入忽略/忽略其他/管理已忽略 Schema）
 * - 右侧四标签 Schema 工作台（表目录与治理 | 字段与主业务主键 | 外键关系 | 词表与导出设置）
 */

import { badge, clearEl, el } from "/js/core/dom.js";
import { isAbortError } from "/js/core/http.js";
import { platformApi } from "/js/core/platform_api.js";
import { store } from "/js/core/state.js";
import { DatabaseTree, openIgnoredSchemasModal } from "/js/ui/database_tree.js";
import { SidebarResizer } from "/js/ui/sidebar_resizer.js";
import { TaskActivityBar } from "/js/ui/task_activity_bar.js";
import { Toast } from "/js/ui/toast.js";
import { cbhbApi } from "./api.js";
import { CatalogPanel } from "./views/catalog_panel.js";
import { ColumnsPanel } from "./views/columns_panel.js";
import {
  openAiInferModal,
  openExportPreflightModal,
  openHistoryImportModal,
} from "./views/modals.js";
import { RelationsPanel } from "./views/relations_panel.js";
import { SettingsPanel } from "./views/settings_panel.js";

export class PluginView {
  constructor() {
    this.root = el("div", { className: "cbhb-root mac-split-view" });
    this.refreshHeader = null;
    this.activeTab = "catalog"; // catalog | columns | relations | settings

    this.connections = [];
    this.llmModels = [];
    this.selectedConnId = "";
    this.selectedSchema = "";
    this.workspace = null;
    this.selectedTables = new Set();
    this.syncing = false;

    this.treeHost = el("div", { className: "cbhb-tree-section" });
    this.sidebarEl = el("aside", { className: "mac-sidebar mac-sidebar-wide cbhb-sidebar" }, this.treeHost);

    this.sidebarResizer = new SidebarResizer({
      storageKey: "dataog_cbhb_sidebar_width",
      rootEl: this.root,
      sidebarEl: this.sidebarEl,
      defaultWidth: 264,
      minWidth: 200,
      maxWidth: 460,
      ariaLabel: "调整数据源目录栏宽度",
    });

    this.activityBar = new TaskActivityBar({ graceMs: 120, compact: false, autoHideDelayMs: 1400 });
    this.activityWrap = el("div", { className: "cbhb-activity-wrap" }, this.activityBar.el);
    this.commandBarEl = el("div", { className: "cbhb-command-bar" });
    this.panelHost = el("div", { className: "cbhb-panel-host" });
    this.mainEl = el("main", { className: "cbhb-main" }, this.activityWrap, this.commandBarEl, this.panelHost);

    clearEl(this.root, this.sidebarEl, this.sidebarResizer.el, this.mainEl);

    this.databaseTree = new DatabaseTree(this.treeHost, {
      selectionMode: "single",
      onActiveConnectionChange: (connId) => {
        if (connId && connId !== this.selectedConnId) {
          this._selectConnectionAndDefaultSchema(connId);
        }
      },
      onSelectSchema: ({ connectionId, schemaName }) => {
        if (connectionId && schemaName) {
          this._loadSchemaWorkspace(connectionId, schemaName);
        }
      },
      onPreviewTable: ({ connectionId, schemaName, tableName }) => {
        if (!connectionId || !schemaName || !tableName) return;
        const needSwitch = connectionId !== this.selectedConnId || schemaName !== this.selectedSchema;
        if (needSwitch) {
          this._loadSchemaWorkspace(connectionId, schemaName).then(() => {
            this._openTableColumns(tableName);
          });
        } else {
          this._openTableColumns(tableName);
        }
      },
      onIgnoreSchema: ({ connectionId, schemaName }) =>
        this._handleIgnoreSchemas(connectionId, [schemaName]),
      onIgnoreOtherSchemas: ({ connectionId, keepSchemaName, otherSchemas }) =>
        this._handleIgnoreSchemas(connectionId, otherSchemas || [], { keepSchemaName }),
      onManageIgnoredSchemas: ({ connectionId }) =>
        openIgnoredSchemasModal({
          connectionId,
          onChanged: () => this.databaseTree.renderTreeBody(),
        }),
    });

    this.catalogPanel = new CatalogPanel({
      getWorkspace: () => this.workspace,
      getSelectedTables: () => this.selectedTables,
      setSelectedTables: (nextSet) => {
        this.selectedTables = nextSet;
      },
      onOpenTableColumns: (tableName) => this._openTableColumns(tableName),
      onOpenAiInfer: (tables) => this._openAiModal(tables),
      onReloadWorkspace: (opts) => this._reloadCurrentWorkspace(opts),
      onSummaryChanged: () => {
        this._renderCommandBar();
        this.refreshHeader?.();
      },
    });

    this.columnsPanel = new ColumnsPanel({
      getWorkspace: () => this.workspace,
      onReloadWorkspace: (opts) => this._reloadCurrentWorkspace(opts),
    });

    this.relationsPanel = new RelationsPanel({
      getWorkspace: () => this.workspace,
      onReloadWorkspace: (opts) => this._reloadCurrentWorkspace(opts),
    });

    this.settingsPanel = new SettingsPanel({
      getWorkspace: () => this.workspace,
      onReloadWorkspace: (opts) => this._reloadCurrentWorkspace(opts),
      onOpenDdmImport: () => this._openImportModal(),
    });

    this._unsubStore = store.subscribe((_state, reason) => {
      if (reason === "connections" || reason === "bootstrap") {
        this.connections = store.state.connections || this.connections;
        this.databaseTree.renderTreeBody();
        this.refreshHeader?.();
      }
    });
  }

  destroy() {
    this._unsubStore?.();
    this.sidebarResizer?.destroy?.();
    this.databaseTree?.destroy?.();
    this.activityBar?.destroy?.();
    this.catalogPanel?.destroy?.();
    this.columnsPanel?.destroy?.();
    this.relationsPanel?.destroy?.();
    this.settingsPanel?.destroy?.();
  }

  getHeaderParts() {
    const sum = this.workspace?.summary;
    const label = this.selectedSchema
      ? `${this.selectedSchema} · ${sum?.total_tables ?? 0} 表 · 完整 ${sum?.gov_complete_tables ?? 0}`
      : "渤海银行行内平台对接";
    store.setAppSummary("cbhb", label);

    const tabs = [
      ["catalog", `表目录与治理 (${sum?.total_tables ?? 0})`],
      ["columns", "字段与主业务主键"],
      ["relations", `外键关系 (${sum?.relation_count ?? 0})`],
      ["settings", "词表与导出设置"],
    ];

    const seg = el(
      "div",
      { className: "cbhb-header-seg", role: "tablist", "aria-label": "渤海模板工作台切换" },
      tabs.map(([id, text]) =>
        el("button", {
          type: "button",
          role: "tab",
          "aria-selected": this.activeTab === id ? "true" : "false",
          className: `cbhb-header-seg-btn ${this.activeTab === id ? "is-active" : ""}`.trim(),
          text,
          onClick: () => this._switchTab(id),
        })
      )
    );

    const profileTag = this.workspace?.resolved_template_profile
      ? badge(`${this.workspace.resolved_template_profile} 模板`, "info")
      : badge("PG / DWS", "info");

    return {
      center: seg,
      right: profileTag,
    };
  }

  async mount(container, _context = null, refreshHeader = null) {
    this.refreshHeader = refreshHeader;
    clearEl(container, this.root);
    this.databaseTree.renderTreeBody();
    await this._bootstrap();
  }

  async _bootstrap() {
    try {
      const ov = await cbhbApi.overview();
      this.connections = ov.connections || store.state.connections || [];
      this.llmModels = ov.llm_models || store.state.llmModels || [];
      const initConn =
        (ov.last_conn_id && this.connections.some((c) => c.connection_id === ov.last_conn_id)
          ? ov.last_conn_id
          : this.connections[0]?.connection_id) || "";
      if (initConn) {
        await this._selectConnectionAndDefaultSchema(initConn, ov.last_schema || "");
      } else {
        this._renderCommandBar();
        this._mountActivePanel();
      }
      this.refreshHeader?.();
    } catch (err) {
      Toast.error(err.message || "初始化渤海模板插件失败");
    }
  }

  async _selectConnectionAndDefaultSchema(connectionId, preferredSchema = "") {
    this.selectedConnId = connectionId;
    const conn = this.connections.find((c) => c.connection_id === connectionId);
    const tree = store.state.catalogTrees?.[connectionId];
    const schemas = (tree?.schemas || []).map((s) => s.schema_name).filter(Boolean);
    const ignored = new Set((conn?.ignored_schemas || []).map((x) => String(x).toLowerCase()));
    const visibleSchemas = schemas.filter((s) => !ignored.has(String(s).toLowerCase()));

    let targetSchema = "";
    if (preferredSchema && visibleSchemas.includes(preferredSchema)) {
      targetSchema = preferredSchema;
    } else if (conn?.default_schema && visibleSchemas.includes(conn.default_schema)) {
      targetSchema = conn.default_schema;
    } else if (visibleSchemas.length) {
      targetSchema = visibleSchemas[0];
    } else {
      targetSchema = preferredSchema || conn?.default_schema || (conn?.db_type === "SQLITE" ? "main" : "public");
    }

    if (targetSchema) {
      await this._loadSchemaWorkspace(connectionId, targetSchema);
    }
  }

  async _flushCatalogIfDirty() {
    if (this.catalogPanel?.hasUnsavedChanges?.()) {
      await this.catalogPanel.saveDirtyChanges({ silent: true });
    }
  }

  async _loadSchemaWorkspace(connectionId, schemaName, { silent = false, skipRemount = false } = {}) {
    if (
      this.workspace &&
      (this.workspace.connection_id !== connectionId || this.workspace.schema_name !== schemaName)
    ) {
      await this._flushCatalogIfDirty();
    }
    this.selectedConnId = connectionId;
    this.selectedSchema = schemaName;
    try {
      const ws = await cbhbApi.schemaWorkspace(connectionId, schemaName);
      this.workspace = ws;
      const validNames = new Set((ws.tables || []).map((t) => t.table_name));
      this.selectedTables = new Set(Array.from(this.selectedTables).filter((n) => validNames.has(n)));
      this.catalogPanel.resetForWorkspace(ws);
      this._renderCommandBar();
      if (!skipRemount) {
        this._mountActivePanel();
      }
      this.refreshHeader?.();
    } catch (err) {
      if (!silent) Toast.error(err.message || "加载 Schema 工作区失败");
    }
  }

  async _reloadCurrentWorkspace(opts = {}) {
    if (!this.selectedConnId || !this.selectedSchema) return;
    await this._loadSchemaWorkspace(this.selectedConnId, this.selectedSchema, opts);
  }

  _switchTab(tabId) {
    this.activeTab = tabId;
    this._mountActivePanel();
    this.refreshHeader?.();
  }

  async _openTableColumns(tableName) {
    await this._flushCatalogIfDirty();
    this.activeTab = "columns";
    this.columnsPanel.mount(this.panelHost, tableName);
    this.refreshHeader?.();
  }

  _mountActivePanel() {
    if (this.activeTab === "catalog") {
      this.catalogPanel.mount(this.panelHost);
    } else if (this.activeTab === "columns") {
      this.columnsPanel.mount(this.panelHost);
    } else if (this.activeTab === "relations") {
      this.relationsPanel.mount(this.panelHost);
    } else if (this.activeTab === "settings") {
      this.settingsPanel.mount(this.panelHost);
    }
  }

  async _handleIgnoreSchemas(connectionId, schemasToIgnore, { keepSchemaName = "" } = {}) {
    const cid = String(connectionId || "").trim();
    if (!cid) return;
    const conn = (store.state.connections || []).find((c) => c.connection_id === cid);
    const cur = Array.isArray(conn?.ignored_schemas) ? [...conn.ignored_schemas] : [];
    const merged = new Set(cur.map((x) => String(x).trim()));
    for (const s of schemasToIgnore || []) {
      const cleaned = String(s || "").trim();
      if (cleaned) merged.add(cleaned);
    }
    try {
      const res = await platformApi.updateConnectionIgnoredSchemas(cid, Array.from(merged));
      if (Array.isArray(res.connections)) {
        store.updateConnections(res.connections, res.catalog_tree || null, cid);
      } else if (res.catalog_tree) {
        store.updateCatalogTree(cid, res.catalog_tree);
      }
      this.databaseTree.renderTreeBody();
      Toast.success(keepSchemaName ? `已仅保留 Schema「${keepSchemaName}」` : "已更新忽略 Schema 清单");
    } catch (err) {
      Toast.error(err.message || "更新忽略 Schema 失败");
    }
  }

  async _handleSyncSchema() {
    if (!this.workspace || this.syncing) return;
    await this._flushCatalogIfDirty();
    this.syncing = true;
    this._renderCommandBar();
    try {
      const res = await this.activityBar.track(
        "同步库表元数据与约束",
        ({ taskId, signal }) =>
          cbhbApi.syncSchema(
            {
              connection_id: this.workspace.connection_id,
              schema_name: this.workspace.schema_name,
              force_refresh: false,
              include_views: Boolean(this.workspace.schema_settings?.include_views),
            },
            { taskId, signal }
          ),
        { prefix: "cbhb_sync", cancellable: true }
      );
      Toast.success(res.message || "库表元数据与物理约束同步完成");
      if (res.warning) Toast.warn(res.warning);
      await this._reloadCurrentWorkspace();
    } catch (err) {
      if (!isAbortError(err)) {
        Toast.error(err.message || "同步元数据失败");
      }
    } finally {
      this.syncing = false;
      this._renderCommandBar();
    }
  }

  async _openAiModal(tables = []) {
    if (!this.workspace) return;
    await this._flushCatalogIfDirty();
    openAiInferModal({
      workspace: this.workspace,
      llmModels: this.llmModels,
      initialTables: tables,
      activityBar: this.activityBar,
      onAdopted: () => this._reloadCurrentWorkspace(),
    });
  }

  async _openImportModal() {
    if (!this.workspace) return;
    await this._flushCatalogIfDirty();
    openHistoryImportModal({
      workspace: this.workspace,
      onImported: () => this._reloadCurrentWorkspace(),
    });
  }

  async _openExportModal() {
    if (!this.workspace) return;
    await this._flushCatalogIfDirty();
    openExportPreflightModal({
      workspace: this.workspace,
      selectedTables: Array.from(this.selectedTables),
      activityBar: this.activityBar,
      onJumpToFix: () => {
        this.activeTab = "catalog";
        this.catalogPanel.setStatusFilter("INCOMPLETE");
        this._mountActivePanel();
        this.refreshHeader?.();
      },
    });
  }

  _renderCommandBar() {
    const ws = this.workspace;
    if (!ws) {
      clearEl(
        this.commandBarEl,
        el("div", { className: "muted", text: "请在左侧目录树点击任意数据源下的 Schema 开始配置与导出。" })
      );
      return;
    }

    const sum = ws.summary || {};
    const leftInfo = el(
      "div",
      { className: "cbhb-cmd-left" },
      el("strong", { className: "cbhb-cmd-title mono", text: `${ws.connection_name} / ${ws.schema_name}` }),
      el(
        "div",
        { className: "cbhb-cmd-badges" },
        badge(`表 ${sum.total_tables ?? 0}`, "info"),
        badge(`已缓存 ${sum.cached_tables ?? 0}`, sum.uncached_tables ? "warn" : "ok"),
        badge(`已落标表 ${sum.bound_tables ?? 0}`, sum.bound_tables ? "ok" : "muted"),
        badge(`治理完整 ${sum.gov_complete_tables ?? 0}/${sum.total_tables ?? 0}`, sum.gov_complete_tables === sum.total_tables ? "ok" : "warn"),
        badge(`PK ${sum.with_pk_tables ?? 0} · 业PK ${sum.with_bpk_tables ?? 0}`, "info")
      )
    );

    const rightBtns = el(
      "div",
      { className: "cbhb-cmd-actions" },
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm mac-btn-ghost",
        disabled: this.syncing,
        text: this.syncing ? "同步中..." : "刷新元数据",
        onClick: () => this._handleSyncSchema(),
      }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm",
        title: "上传现有 DDM Excel (Model_4_PG / Model_4_DWS)，覆盖更新或补齐当前 Schema 配置",
        text: "上传现有 DDM",
        onClick: () => this._openImportModal(),
      }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm mac-btn-ghost",
        text: "AI 批量推断",
        onClick: () => this._openAiModal(Array.from(this.selectedTables)),
      }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm mac-btn-primary",
        text: `导出 ${ws.resolved_template_profile} 模板 Excel`,
        onClick: () => this._openExportModal(),
      })
    );

    clearEl(this.commandBarEl, leftInfo, rightBtns);
  }
}
