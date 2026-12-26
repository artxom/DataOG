/**
 * 便利工具箱主视图 (view.js)
 * 遵循 Apple HIG 规范与 Data.O.G 4.0 底座契约：
 * - 零 innerHTML / 零阻塞原生弹窗
 * - 顶栏单一分段切换器（日期复制 | 执行回执 | 更多工具）+ 右侧数据源快速切换
 * - 左侧栏复用 SidebarResizer + DatabaseTree（接入「忽略」「忽略其他」「管理已忽略 Schema」）
 */

import { clearEl, el } from "/js/core/dom.js";
import { platformApi } from "/js/core/platform_api.js";
import { store } from "/js/core/state.js";
import { DatabaseTree, openIgnoredSchemasModal } from "/js/ui/database_tree.js";
import { SidebarResizer } from "/js/ui/sidebar_resizer.js";
import { TaskActivityBar } from "/js/ui/task_activity_bar.js";
import { Toast } from "/js/ui/toast.js";
import { toolkitApi } from "./api.js";
import { AuditPanel } from "./views/audit_panel.js";
import { CopyDatePanel } from "./views/copy_date_panel.js";
import { DdlSyncPanel } from "./views/ddl_sync_panel.js";
import { KillLockPanel } from "./views/kill_lock_panel.js";
import { RoadmapPanel } from "./views/roadmap_panel.js";

function syncSelectTitle(sel) {
  if (!sel) return;
  const opt = sel.options?.[sel.selectedIndex];
  sel.title = opt ? opt.text : "";
}

export class PluginView {
  constructor() {
    this.root = el("div", { className: "tk-root mac-split-view" });
    this.refreshHeader = null;
    this.activeTab = "copy_date"; // copy_date | audit | roadmap

    this.tools = [];
    this.connections = [];
    this.presets = [];
    this.ddlSnapshots = [];
    this.totalRuns = 0;
    this.selectedConnId = "";

    this.treeHost = el("div", { className: "tk-tree-section" });
    this.sidebarEl = el("aside", { className: "mac-sidebar mac-sidebar-wide tk-sidebar" }, this.treeHost);

    this.sidebarResizer = new SidebarResizer({
      storageKey: "dataog_toolkit_sidebar_width",
      rootEl: this.root,
      sidebarEl: this.sidebarEl,
      defaultWidth: 256,
      minWidth: 200,
      maxWidth: 460,
      ariaLabel: "调整数据源目录栏宽度",
    });

    this.activityBar = new TaskActivityBar({ graceMs: 120, compact: false, autoHideDelayMs: 1400 });
    this.activityWrap = el("div", { className: "tk-activity-wrap" }, this.activityBar.el);
    this.panelHost = el("div", { className: "tk-panel-host" });
    this.mainEl = el("main", { className: "tk-main" }, this.activityWrap, this.panelHost);

    clearEl(this.root, this.sidebarEl, this.sidebarResizer.el, this.mainEl);

    this.databaseTree = new DatabaseTree(this.treeHost, {
      selectionMode: "multi",
      onActiveConnectionChange: (connId) => {
        if (connId && connId !== this.selectedConnId) {
          this.selectedConnId = connId;
          const nextTables = this.databaseTree.getFocusTables(connId) || [];
          this.copyDatePanel.handleConnectionChanged(connId, nextTables);
          this.killLockPanel.handleConnectionChanged(connId, nextTables);
          this.ddlSyncPanel.handleConnectionChanged(connId, nextTables, {
            fromSidebarBrowse: this.activeTab === "ddl_extract_restore",
          });
          this.refreshHeader?.();
        }
      },
      onFocusSelectionChange: ({ connectionId, focusTables }) => {
        if (connectionId && connectionId !== this.selectedConnId) {
          this.selectedConnId = connectionId;
          this.copyDatePanel.handleConnectionChanged(connectionId, focusTables || []);
          this.killLockPanel.handleConnectionChanged(connectionId, focusTables || []);
          this.ddlSyncPanel.handleTreeFocusChanged(connectionId, focusTables || []);
          this.refreshHeader?.();
        } else {
          this.copyDatePanel.setSelectedTablesFromTree(focusTables || []);
          this.killLockPanel.setSelectedTablesFromTree(focusTables || []);
          this.ddlSyncPanel.handleTreeFocusChanged(connectionId || this.selectedConnId, focusTables || []);
        }
      },
      onIgnoreSchema: ({ connectionId, schemaName }) => this._handleIgnoreSchemas(connectionId, schemaName),
      onIgnoreOtherSchemas: ({ connectionId, keepSchemaName, otherSchemas }) =>
        this._handleIgnoreSchemas(connectionId, otherSchemas, { keepSchemaName }),
      onManageIgnoredSchemas: ({ connectionId }) =>
        openIgnoredSchemasModal({
          connectionId,
          onChanged: () => this.databaseTree.renderTreeBody(),
        }),
    });

    this.copyDatePanel = new CopyDatePanel({
      getConnections: () => this.connections,
      getActiveConnectionId: () => this.selectedConnId,
      onSelectConnection: (connId, opts = {}) => this._setSelectedConnection(connId, opts),
      onSyncTreeSelection: (connId, tables) => {
        if (connId) this.databaseTree.setFocusTables(connId, tables || []);
      },
      getPresets: () => this.presets,
      onPresetsChanged: () => this._reloadPresets(),
      onRunCompleted: () => {
        this._refreshAuditCount();
      },
      onOpenAuditDetail: (runId) => {
        this.activeTab = "audit";
        this._mountActivePanel();
        this.auditPanel.loadRuns({ openRunId: runId });
        this.refreshHeader?.();
      },
      onStepChanged: (step) => {
        // 第 3 步采用专属苹果风环形进度卡片，隐藏顶栏重复进度条；进入第 2 步后收起冗余已完成浮条
        if (this.activeTab === "copy_date") {
          if (
            !this.activityBar.isRunning &&
            (step === 3 || (step === 2 && this.activityBar.el.classList.contains("is-done")))
          ) {
            this.activityBar.hide();
          }
          this.activityWrap.classList.toggle("is-hidden", step === 3);
        }
      },
      activityBar: this.activityBar,
    });

    this.killLockPanel = new KillLockPanel({
      getConnections: () => this.connections,
      getActiveConnectionId: () => this.selectedConnId,
      onSelectConnection: (connId, opts = {}) => this._setSelectedConnection(connId, opts),
      onSyncTreeSelection: (connId, tables) => {
        if (connId) this.databaseTree.setFocusTables(connId, tables || []);
      },
      getPresets: () => this.presets,
      onPresetsChanged: () => this._reloadPresets(),
      onRunCompleted: () => {
        this._refreshAuditCount();
      },
      onOpenAuditDetail: (runId) => {
        this.activeTab = "audit";
        this._mountActivePanel();
        this.auditPanel.loadRuns({ openRunId: runId });
        this.refreshHeader?.();
      },
      onStepChanged: (step) => {
        if (this.activeTab === "dws_session_guard") {
          if (
            !this.activityBar.isRunning &&
            (step === 3 || (step === 2 && this.activityBar.el.classList.contains("is-done")))
          ) {
            this.activityBar.hide();
          }
          this.activityWrap.classList.toggle("is-hidden", step === 3);
        }
      },
      activityBar: this.activityBar,
    });

    this.ddlSyncPanel = new DdlSyncPanel({
      getConnections: () => this.connections,
      getActiveConnectionId: () => this.selectedConnId,
      getTreeFocusTables: (connId) => (connId ? this.databaseTree.getFocusTables(connId) || [] : []),
      onSelectConnection: (connId, opts = {}) => this._setSelectedConnection(connId, opts),
      onSyncTreeSelection: (connId, tables) => {
        if (connId) this.databaseTree.setFocusTables(connId, tables || []);
      },
      getPresets: () => this.presets,
      onPresetsChanged: () => this._reloadPresets(),
      getSnapshots: () => this.ddlSnapshots,
      onSnapshotsChanged: () => this._reloadDdlSnapshots(),
      onRunCompleted: (res) => {
        this._refreshAuditCount();
        this._handleDdlSyncCompleted(res);
      },
      onCleanupBackupsCompleted: (res) => this._handleBackupsCleaned(res),
      onOpenAuditDetail: (runId) => {
        this.activeTab = "audit";
        this._mountActivePanel();
        this.auditPanel.loadRuns({ openRunId: runId });
        this.refreshHeader?.();
      },
      onStepChanged: (step) => {
        if (this.activeTab === "ddl_extract_restore") {
          if (
            !this.activityBar.isRunning &&
            (step === 3 || (step === 2 && this.activityBar.el.classList.contains("is-done")))
          ) {
            this.activityBar.hide();
          }
          this.activityWrap.classList.toggle("is-hidden", step === 3);
        }
      },
      activityBar: this.activityBar,
    });

    this.auditPanel = new AuditPanel({
      getConnections: () => this.connections,
      onCleanupBackupsCompleted: (res) => this._handleBackupsCleaned(res),
      onTotalChanged: (total) => {
        if (this.totalRuns !== total) {
          this.totalRuns = total;
          this.refreshHeader?.();
        }
      },
      onRerunFromAudit: (run, opts) => {
        if (run?.tool_id === "dws_session_guard") {
          this.activeTab = "dws_session_guard";
          this._mountActivePanel();
          this.killLockPanel.applyPrefillFromRun(run);
          this.refreshHeader?.();
          return;
        }
        if (run?.tool_id === "ddl_extract_restore") {
          this.activeTab = "ddl_extract_restore";
          this._mountActivePanel();
          this.ddlSyncPanel.applyPrefillFromRun(run, opts);
          this.refreshHeader?.();
          return;
        }
        this.activeTab = "copy_date";
        this._mountActivePanel();
        this.copyDatePanel.applyPrefillFromRun(run, opts);
        this.refreshHeader?.();
      },
    });

    this.roadmapPanel = new RoadmapPanel({
      getTools: () => this.tools,
      onOpenActiveTool: (toolId) => {
        if (toolId === "copy_date" || toolId === "dws_session_guard" || toolId === "ddl_extract_restore") {
          this.activeTab = toolId;
          this._mountActivePanel();
          this.refreshHeader?.();
        }
      },
    });

    this._unsubStore = store.subscribe((_state, reason) => {
      if (reason === "connections" || reason === "bootstrap") {
        this._syncConnectionsFromOverview();
      }
    });
  }

  destroy() {
    this._unsubStore?.();
    this.sidebarResizer?.destroy?.();
    this.databaseTree?.destroy?.();
    this.activityBar?.destroy?.();
    this.copyDatePanel?.destroy?.();
    this.killLockPanel?.destroy?.();
    this.ddlSyncPanel?.destroy?.();
    this.auditPanel?.destroy?.();
    this.roadmapPanel?.destroy?.();
  }

  getHeaderParts() {
    const activeConnId =
      this.activeTab === "ddl_extract_restore"
        ? this.ddlSyncPanel.getDisplayedConnectionId?.() || this.selectedConnId
        : this.selectedConnId;
    const conn = this.connections.find((c) => c.connection_id === activeConnId);
    store.setAppSummary("toolkit", `${conn ? conn.name : "便利工具箱"} · 回执 ${this.totalRuns}`);

    const tabs = [
      ["copy_date", "日期复制"],
      ["dws_session_guard", "表锁清场"],
      ["ddl_extract_restore", "结构同步"],
      ["audit", `执行回执 (${this.totalRuns})`],
      ["roadmap", "更多工具"],
    ];

    const seg = el(
      "div",
      { className: "tk-header-seg", role: "tablist", "aria-label": "便利工具箱视图切换" },
      tabs.map(([id, label]) =>
        el("button", {
          type: "button",
          role: "tab",
          "aria-selected": this.activeTab === id ? "true" : "false",
          className: `tk-header-seg-btn ${this.activeTab === id ? "is-active" : ""}`.trim(),
          text: label,
          onClick: () => this._switchTab(id),
        })
      )
    );

    const showHeaderConnSelect = this.activeTab !== "ddl_extract_restore";
    let connSelect = null;
    if (showHeaderConnSelect) {
      connSelect = el(
        "select",
        {
          className: "mac-input tk-header-conn-select",
          "aria-label": "切换数据源",
          onChange: (e) => {
            syncSelectTitle(e.target);
            this._setSelectedConnection(e.target.value, { syncTablesFromTree: true });
          },
        },
        this.connections.length
          ? this.connections.map((c) => {
              const dbTag = String(c.db_type || "").trim();
              const hasTag = dbTag && String(c.name || "").toLowerCase().includes(dbTag.toLowerCase());
              return el("option", {
                value: c.connection_id,
                selected: c.connection_id === activeConnId,
                text: hasTag || !dbTag ? c.name : `${c.name} (${dbTag})`,
              });
            })
          : el("option", { value: "", text: "暂无数据源" })
      );
      syncSelectTitle(connSelect);
    }

    return {
      center: seg,
      right: connSelect,
    };
  }

  async mount(container, _context = null, refreshHeader = null) {
    this.refreshHeader = refreshHeader;
    clearEl(container, this.root);
    this._mountActivePanel();
    await this.loadOverview();
  }

  async loadOverview() {
    try {
      const res = await toolkitApi.overview();
      this.tools = res.tools || [];
      this.connections = res.connections || [];
      this.presets = res.presets || [];
      this.ddlSnapshots = res.ddl_snapshots || [];
      this.totalRuns = Number(res.total_runs || 0);

      if (!this.selectedConnId) {
        const lastConn = res.last_connection_id || "";
        const validLast = this.connections.some((c) => c.connection_id === lastConn);
        this.selectedConnId = validLast ? lastConn : this.connections[0]?.connection_id || "";
      }
      if (this.selectedConnId) {
        this.databaseTree.setActiveConnection(this.selectedConnId);
      }

      this._mountActivePanel();
      this.refreshHeader?.();
    } catch (err) {
      Toast.error(err.message || "加载便利工具箱失败");
    }
  }

  async _syncConnectionsFromOverview() {
    try {
      const res = await toolkitApi.overview();
      this.connections = res.connections || [];
      if (this.selectedConnId && !this.connections.some((c) => c.connection_id === this.selectedConnId)) {
        this.selectedConnId = this.connections[0]?.connection_id || "";
        const nextTables = this.selectedConnId ? this.databaseTree.getFocusTables(this.selectedConnId) || [] : [];
        this.copyDatePanel.handleConnectionChanged(this.selectedConnId, nextTables);
        this.killLockPanel.handleConnectionChanged(this.selectedConnId, nextTables);
        this.ddlSyncPanel.handleConnectionChanged(this.selectedConnId, nextTables);
      }
      this.copyDatePanel.render();
      this.killLockPanel.render();
      this.ddlSyncPanel.render();
      this.refreshHeader?.();
    } catch (_err) {
      // ignore background refresh error
    }
  }

  async _reloadPresets() {
    try {
      const res = await toolkitApi.listPresets();
      this.presets = res.items || [];
      this.copyDatePanel.render();
      this.killLockPanel.render();
      this.ddlSyncPanel.render();
    } catch (err) {
      Toast.error(err.message || "刷新模板失败");
    }
  }

  async _reloadDdlSnapshots() {
    try {
      const res = await toolkitApi.listDdlSnapshots(50);
      this.ddlSnapshots = res.items || [];
      this.ddlSyncPanel.render();
    } catch (err) {
      Toast.error(err.message || "刷新快照列表失败");
    }
  }

  async _refreshAuditCount() {
    try {
      const res = await toolkitApi.listAuditRuns({ page: 1, pageSize: 1 });
      this.totalRuns = Number(res.total || 0);
      this.refreshHeader?.();
      if (this.activeTab === "audit") {
        this.auditPanel.loadRuns();
      }
    } catch (_err) {
      // ignore
    }
  }

  async _handleBackupsCleaned(res) {
    this._refreshAuditCount();
    const cid = String(res?.connection_id || "").trim();
    const dropped = [...(res?.dropped_fqs || []), ...(res?.already_gone_fqs || [])];
    if (!cid || !dropped.length) return;

    // 1. 立即乐观剔除目录树缓存中已清理的备份表（0ms 响应）
    const droppedSet = new Set();
    for (const fq of dropped) {
      const low = String(fq || "").trim().toLowerCase();
      if (!low) continue;
      droppedSet.add(low);
      if (low.includes(".")) droppedSet.add(low.split(".", 2)[1]);
    }
    const cachedTree = store.state.catalogTrees?.[cid];
    if (cachedTree && Array.isArray(cachedTree.tables)) {
      const nextTables = cachedTree.tables.filter((t) => {
        const sn = String(t.schema_name || "").trim().toLowerCase();
        const tn = String(t.table_name || "").trim().toLowerCase();
        const fq = sn ? `${sn}.${tn}` : tn;
        return !droppedSet.has(fq) && !droppedSet.has(tn);
      });
      if (nextTables.length !== cachedTree.tables.length) {
        store.updateCatalogTree(cid, { ...cachedTree, tables: nextTables });
        this.databaseTree.renderTreeBody();
      }
    }

    // 2. 静默后台同步最新元数据目录（优先 refreshMetadataTree，降级 getMetadataTree）
    try {
      let treeRes = null;
      try {
        treeRes = await platformApi.refreshMetadataTree(cid);
      } catch (_refreshErr) {
        treeRes = await platformApi.getMetadataTree(cid, true);
      }
      if (treeRes) {
        store.updateCatalogTree(cid, treeRes);
        this.databaseTree.renderTreeBody();
      }
    } catch (_err) {
      // 元数据后台刷新失败不影响清理结果
    }
  }

  async _handleDdlSyncCompleted(res) {
    const cid = String(res?.target_connection_id || "").trim();
    const created = Number(res?.summary?.created_count || 0);
    const rebuilt = Number(res?.summary?.rebuilt_count || 0);
    if (!cid || (created <= 0 && rebuilt <= 0)) return;
    try {
      let treeRes = null;
      try {
        treeRes = await platformApi.refreshMetadataTree(cid);
      } catch (_refreshErr) {
        treeRes = await platformApi.getMetadataTree(cid, true);
      }
      if (treeRes) {
        store.updateCatalogTree(cid, treeRes);
        this.databaseTree.renderTreeBody();
      }
    } catch (_err) {
      // 静默刷新目标库目录失败不影响同步回执
    }
  }

  _setSelectedConnection(connId, { syncTablesFromTree = false, fromDdlPanel = false } = {}) {
    if (!connId) return;
    const changed = connId !== this.selectedConnId;
    this.selectedConnId = connId;
    this.databaseTree.setActiveConnection(connId);
    if (syncTablesFromTree) {
      const nextTables = this.databaseTree.getFocusTables(connId) || [];
      if (changed) {
        this.copyDatePanel.handleConnectionChanged(connId, nextTables);
        this.killLockPanel.handleConnectionChanged(connId, nextTables);
      } else {
        this.copyDatePanel.render();
        this.killLockPanel.render();
      }
      if (!fromDdlPanel) {
        this.ddlSyncPanel.handleConnectionChanged(connId, nextTables, { fromSidebarBrowse: false });
      }
    } else {
      this.copyDatePanel.render();
      this.killLockPanel.render();
      if (!fromDdlPanel) {
        this.ddlSyncPanel.render();
      }
    }
    this.refreshHeader?.();
  }

  async _handleIgnoreSchemas(connectionId, schemaNames, { keepSchemaName = "" } = {}) {
    const list = Array.isArray(schemaNames) ? schemaNames : [schemaNames];
    const clean = list.map((s) => String(s || "").trim()).filter(Boolean);
    if (!connectionId || !clean.length) return;
    try {
      const conn = (store.state.connections || []).find((c) => c.connection_id === connectionId);
      const existing = Array.isArray(conn?.ignored_schemas) ? conn.ignored_schemas : [];
      const merged = Array.from(new Set([...existing, ...clean]));
      const res = await platformApi.updateConnectionIgnoredSchemas(connectionId, merged);
      if (Array.isArray(res?.connections)) {
        store.updateConnections(res.connections, res.catalog_tree || null, connectionId);
      } else {
        if (conn) conn.ignored_schemas = merged;
        if (res?.catalog_tree) store.updateCatalogTree(connectionId, res.catalog_tree);
        store.emit("connections");
      }

      const ignoredSet = new Set(clean.map((s) => s.toLowerCase()));
      const curFocus = this.databaseTree.getFocusTables(connectionId) || [];
      const prunedFocus = curFocus.filter((fq) => {
        const dotIdx = String(fq || "").indexOf(".");
        if (dotIdx <= 0) return true;
        return !ignoredSet.has(String(fq).slice(0, dotIdx).toLowerCase());
      });
      if (prunedFocus.length !== curFocus.length) {
        this.databaseTree.setFocusTables(connectionId, prunedFocus);
        if (connectionId === this.selectedConnId) {
          this.copyDatePanel.setSelectedTablesFromTree(prunedFocus);
          this.killLockPanel.setSelectedTablesFromTree(prunedFocus);
        }
        if (connectionId === this.ddlSyncPanel.form.sourceConnectionId) {
          this.ddlSyncPanel.handleTreeFocusChanged(connectionId, prunedFocus);
        }
      }

      this.databaseTree.renderTreeBody();
      Toast.success(keepSchemaName ? `仅保留 ${keepSchemaName}` : `已忽略 ${clean.join("、")}`);
    } catch (err) {
      Toast.error(err.message || "更新忽略 Schema 失败");
    }
  }

  _switchTab(tabId) {
    if (this.activeTab === tabId) return;
    this.activeTab = tabId;
    this._mountActivePanel();
    if (tabId === "audit") {
      this.auditPanel.loadRuns();
    }
    this.refreshHeader?.();
  }

  _mountActivePanel() {
    const usesTree =
      this.activeTab === "copy_date" ||
      this.activeTab === "dws_session_guard" ||
      this.activeTab === "ddl_extract_restore";
    this.sidebarEl.classList.toggle("is-dimmed", !usesTree);
    if (this.activeTab === "copy_date") {
      this.activityWrap.classList.toggle("is-hidden", this.copyDatePanel.step === 3);
      clearEl(this.panelHost, this.copyDatePanel.root);
      this.copyDatePanel.render();
    } else if (this.activeTab === "dws_session_guard") {
      this.activityWrap.classList.toggle("is-hidden", this.killLockPanel.step === 3);
      clearEl(this.panelHost, this.killLockPanel.root);
      this.killLockPanel.render();
    } else if (this.activeTab === "ddl_extract_restore") {
      this.activityWrap.classList.toggle("is-hidden", this.ddlSyncPanel.step === 3);
      clearEl(this.panelHost, this.ddlSyncPanel.root);
      this.ddlSyncPanel.render();
    } else if (this.activeTab === "audit") {
      this.activityWrap.classList.remove("is-hidden");
      clearEl(this.panelHost, this.auditPanel.root);
      this.auditPanel.render();
    } else {
      this.activityWrap.classList.remove("is-hidden");
      clearEl(this.panelHost, this.roadmapPanel.root);
      this.roadmapPanel.render();
    }
  }
}
