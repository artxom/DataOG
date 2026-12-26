/**
 * Data.O.G 桌面模块 2：数据探查与在线编辑 (SqlConsoleView)
 * 共享左侧 DataGrip 风格四级数据库清单 (DatabaseTree) + 双模工作区（SQL 查询与在线编辑 | AI 只读智能探查）
 */

import { explorerApi } from "../api/explorer_api.js";
import { isAbortError } from "../core/http.js";
import { platformApi } from "../core/platform_api.js";
import { badge, clearEl, el, statusDot, svgIcon } from "../core/dom.js";
import { store } from "../core/state.js";
import { undoHub } from "../core/undo_hub.js";
import { DataGrid } from "../ui/data_grid.js";

const SQL_DRAFT_STORAGE_KEY = "dataog:explorer:sql_draft";
import { DatabaseTree, openIgnoredSchemasModal } from "../ui/database_tree.js";
import { Modal } from "../ui/modal.js";
import { ObjectPicker } from "../ui/object_picker.js";
import { SidebarResizer } from "../ui/sidebar_resizer.js";
import { SqlCodeBox } from "../ui/sql_code_box.js";
import { TaskActivityBar } from "../ui/task_activity_bar.js";
import { Toast } from "../ui/toast.js";
import { DataEditorGrid } from "./explorer/data_editor_grid.js";
import {
  openInsertDeleteConfirmModal,
  openSqlPreviewModal,
  openVirtualKeyModal,
} from "./explorer/data_editor_modals.js";
import { EditChangelogPanel } from "./explorer/edit_changelog_panel.js";
import { PartitionInspectorPane } from "./explorer/partition_inspector_pane.js";
import { ExplorerAiPane } from "./explorer_ai_pane.js";

export class SqlConsoleView {
  constructor() {
    this.mode = "sql"; // "sql" | "partition" | "ai"
    this._aiInitialized = false;
    this.connectionId = store.state.connections[0]?.connection_id || "";
    this.schemaName = "";
    this.tableName = "";
    this.limit = 200;
    this.activeTab = "rows"; // rows | structure | ddl | changelog
    this.sidebarVisible = true;
    this.lastResult = null;
    this.lastEditContext = null;
    this.lastTableMeta = null;
    this.lastQueryMode = ""; // "browse" | "sql"
    this.lastExecutedSql = "";
    this.browseState = { whereClause: "", orderBy: "", page: 1 };
    this.customKeyColumns = [];
    this.pendingSummary = {
      insertCount: 0,
      updateRowCount: 0,
      updateCellCount: 0,
      deleteCount: 0,
      totalOps: 0,
      hasInsertOrDelete: false,
    };
    this.refreshHeader = null;
    this._ignoredSchemaSaving = false;
    this._lastBoxRunTs = 0;
    this._lastShortcutRunTs = 0;

    this.root = el("div", { className: "mac-split-view" });
    this.treeHost = el("aside", { className: "mac-sidebar mac-sidebar-wide is-resizable" });
    this._sidebarResizerCtrl = new SidebarResizer({
      storageKey: "dataog:explorer:sidebar_width",
      rootEl: this.root,
      sidebarEl: this.treeHost,
      defaultWidth: 248,
      minWidth: 180,
      maxWidth: 560,
      onCollapseChange: (collapsed) => {
        this.sidebarVisible = !collapsed;
        this.render();
        this.refreshHeader?.();
      },
    });
    this.sidebarVisible = !this._sidebarResizerCtrl.isCollapsed();
    this.sidebarResizer = this._sidebarResizerCtrl.el;

    this.dbTree = new DatabaseTree(this.treeHost, {
      selectionMode: "single",
      scopeAppId: "explorer",
      scopeLabel: "数据探查",
      getContextMenuItems: (ctx) => this._getTreeContextMenuItems(ctx),
      onRefreshTable: async (arg1, arg2, arg3) => {
        const connectionId = typeof arg1 === "object" && arg1 ? arg1.connectionId : arg1;
        const schemaName = typeof arg1 === "object" && arg1 ? arg1.schemaName : arg2;
        const tableName = typeof arg1 === "object" && arg1 ? arg1.tableName : arg3;
        if (!connectionId || !tableName) return;
        try {
          if (
            connectionId === this.connectionId &&
            String(schemaName || "").toLowerCase() === String(this.schemaName || "").toLowerCase() &&
            String(tableName || "").toLowerCase() === String(this.tableName || "").toLowerCase()
          ) {
            await this.previewSelectedTable({ resetFilter: false, skipGuard: false });
          }
        } catch (err) {
          Toast.error(err?.message || "刷新表预览失败");
        }
      },
      onPreviewTable: ({ connectionId, schemaName, tableName }) => {
        if (this.mode === "partition") {
          this._openTablePartitionView({ connectionId, schemaName, tableName });
          return;
        }
        this._openTablePreviewWithGuard({ connectionId, schemaName, tableName });
      },
      onSelectSchema: ({ connectionId, schemaName }) => {
        if (connectionId) this.connectionId = connectionId;
        if (schemaName) {
          this.schemaName = schemaName;
          this.picker.setValue({ connectionId: this.connectionId, schemaName });
          this.partitionPane?.syncContext({ connectionId: this.connectionId, schemaName });
          if (this.mode === "partition" && this.partitionPane?.status === "idle") {
            this.partitionPane.render();
          }
        }
      },
      onIgnoreSchema: async ({ connectionId, schemaName }) => {
        await this._ignoreSchema(connectionId || this.connectionId, schemaName);
      },
      onIgnoreOtherSchemas: async ({ connectionId, keepSchemaName, otherSchemas }) => {
        await this._ignoreOtherSchemas(
          connectionId || this.connectionId,
          keepSchemaName,
          otherSchemas
        );
      },
      onManageIgnoredSchemas: ({ connectionId }) => {
        openIgnoredSchemasModal({
          connectionId: connectionId || this.connectionId,
          scopeAppId: "explorer",
          scopeLabel: "数据探查",
          onChanged: () => this.picker.renderOptions(),
        });
      },
      onFocusSelectionChange: ({ connectionId, schemaName, focusTables }) => {
        this.connectionId = connectionId;
        if (schemaName) this.schemaName = schemaName;
        this.aiPane.syncScope({
          connectionId,
          schemaName: this.schemaName,
          focusTables,
        });
      },
      onActiveConnectionChange: (connId) => {
        const nextConn = (store.state.connections || []).find((c) => c.connection_id === connId);
        const nextDefSchema = nextConn?.default_schema || "";
        this.connectionId = connId;
        this.schemaName = nextDefSchema;
        this.picker.setValue({ connectionId: connId, schemaName: nextDefSchema });
        this.changelogPanel.setContext({
          connectionId: connId,
          schemaName: this.schemaName,
          tableName: this.tableName,
        });
        this.partitionPane?.syncContext({ connectionId: connId, schemaName: nextDefSchema });
        if (this.mode === "partition" && this.partitionPane?.status === "idle") {
          this.partitionPane.render();
        }
        if (this.mode === "ai") {
          this.aiPane.syncScope({
            connectionId: connId,
            schemaName: "",
            focusTables: this.dbTree.getFocusTables(connId),
            reloadSessions: true,
          });
        }
      },
    });

    this.partitionPane = new PartitionInspectorPane({
      onSendSqlToEditor: (sqlText, { autoRun = false } = {}) => {
        if (!sqlText) return;
        this.sqlBox.setValue(sqlText, `${this.tableName || "partition"}_preview.sql`);
        this.switchMode("sql");
        if (autoRun) {
          this.runSql(sqlText);
        } else {
          Toast.success("SQL 已填入主编辑器");
        }
      },
      onSelectTableTarget: ({ connectionId, schemaName, tableName }) => {
        if (connectionId) this.connectionId = connectionId;
        if (schemaName !== undefined) this.schemaName = schemaName;
        if (tableName !== undefined) this.tableName = tableName;
        this.picker.setValue({
          connectionId: this.connectionId,
          schemaName: this.schemaName,
          tableName: this.tableName,
        });
      },
      onHeaderStateChange: () => {
        this.refreshHeader?.();
      },
    });

    this.aiPane = new ExplorerAiPane({
      onSendSqlToEditor: (sqlText) => {
        this.sqlBox.setValue(sqlText, "ai_probe.sql");
        this.switchMode("sql");
        Toast.success("探查 SQL 已填入主编辑器");
      },
      onSyncFocusToTree: ({ connectionId, focusTables }) => {
        if (connectionId) {
          this.connectionId = connectionId;
          this.dbTree.setActiveConnection(connectionId, { expand: true });
          this.dbTree.setFocusTables(connectionId, focusTables || []);
        }
      },
      onClearTreeFocus: () => {
        this.dbTree.clearFocusTables(this.connectionId);
      },
      onHeaderStateChange: () => {
        this.refreshHeader?.();
      },
    });

    this.sqlBox = new SqlCodeBox({
      title: "SQL",
      value: this._loadSqlDraft() || "SELECT 1;",
      frameless: true,
      minHeight: "120px",
      filename: "query.sql",
      onRun: (sql) => {
        if (this._lastShortcutRunTs && Date.now() - this._lastShortcutRunTs < 120) return;
        this._lastBoxRunTs = Date.now();
        this.runSql(sql);
      },
    });

    this.picker = new ObjectPicker({
      connectionId: this.connectionId,
      onChange: ({ connectionId, schemaName, tableName }) => {
        this.connectionId = connectionId;
        this.schemaName = schemaName;
        this.tableName = tableName;
        this.partitionPane?.syncContext({ connectionId, schemaName, tableName });
      },
    });

    this.activityBar = new TaskActivityBar();
    this.activityBar.el.style.margin = "6px 10px";
    this.activityBar.el.style.flexShrink = "0";

    this.editorGrid = new DataEditorGrid({
      isActive: () =>
        store.state.activeApp === "explorer" &&
        this.mode === "sql" &&
        this.activeTab === "rows",
      onApplyFilter: ({ whereClause, orderBy, page }) => {
        this._applyBrowseFilter({ whereClause, orderBy, page });
      },
      onChangePage: (nextPage) => {
        this._applyBrowseFilter({
          whereClause: this.browseState.whereClause,
          orderBy: this.browseState.orderBy,
          page: nextPage,
        });
      },
      onOpenVirtualKey: () => this._handleOpenVirtualKey(),
      onPreviewSql: () => this._handlePreviewSql(),
      onCommit: () => this._handleCommitEdits(),
      onDirtyChange: (summary) => {
        const prevTotal = this.pendingSummary.totalOps;
        this.pendingSummary = summary;
        if (prevTotal !== summary.totalOps) {
          this._syncTabLabels();
          this.refreshHeader?.();
        }
      },
    });

    this.changelogPanel = new EditChangelogPanel({
      onSendSqlToEditor: (sqlText) => {
        if (!sqlText) return;
        this.sqlBox.setValue(sqlText, "rollback.sql");
        Toast.success("SQL 已填入主编辑器");
      },
      onRolledBack: (batch) => {
        if (
          batch &&
          batch.connection_id === this.connectionId &&
          String(batch.table_name || "").toLowerCase() === String(this.tableName || "").toLowerCase()
        ) {
          this._reloadCurrentResult({ skipGuard: true });
        }
      },
      runTracked: (title, fn, opts) => this.activityBar.track(title, fn, opts),
    });

    this._rowsTabBtn = null;
    this.rightPane = el("div", { className: "mac-pane", style: { overflow: "hidden" } });
    this._unsubStore = store.subscribe((_state, reason) => {
      if (["bootstrap", "connections", "catalog"].includes(reason)) {
        this.picker?.renderOptions?.();
      }
    });
  }

  destroy() {
    this._unsubStore?.();
    this._unsubStore = null;
    this._sidebarResizerCtrl?.destroy();
    this.activityBar?.destroy();
    this.editorGrid?.destroy();
    this.partitionPane?.destroy();
    this.dbTree.destroy();
    this.aiPane.destroy();
  }

  _loadSqlDraft() {
    try {
      return globalThis.localStorage?.getItem?.(SQL_DRAFT_STORAGE_KEY) || "";
    } catch (_e) {
      return "";
    }
  }

  _saveSqlDraft(sqlText) {
    try {
      globalThis.localStorage?.setItem?.(SQL_DRAFT_STORAGE_KEY, String(sqlText ?? ""));
    } catch (_e) {
      // 忽略无 localStorage 或受限环境
    }
  }

  _getTreeContextMenuItems(ctx) {
    const nodeType = String(ctx?.type || ctx?.kind || "").toLowerCase();
    const connectionId =
      ctx?.connectionId || ctx?.connId || ctx?.conn?.connection_id || this.connectionId || "";
    const schemaName = ctx?.schemaName ?? ctx?.schema ?? ctx?.table?.schema_name ?? "";
    const tableName =
      ctx?.tableName ||
      (typeof ctx?.table === "string" ? ctx.table : ctx?.table?.table_name || ctx?.table?.name) ||
      "";

    if (nodeType === "table" && tableName) {
      const qualified = schemaName ? `${schemaName}.${tableName}` : tableName;
      return [
        {
          label: "预览前 100 行数据",
          icon: "table",
          onClick: async () => {
            if (this.mode !== "sql") {
              this.mode = "sql";
              this.dbTree.setSelectionMode("single");
            }
            await this._openTablePreviewWithGuard({
              connectionId,
              schemaName,
              tableName,
              pageSize: 100,
            });
          },
        },
        {
          label: "打开分区透视",
          icon: "layers",
          onClick: async () => {
            await this.switchMode("partition");
            await this._openTablePartitionView({ connectionId, schemaName, tableName });
          },
        },
        {
          label: "加入 AI 探查焦点表",
          icon: "sparkles",
          onClick: async () => {
            if (connectionId) {
              this.dbTree.addFocusTable(connectionId, schemaName, tableName);
            }
            await this.switchMode("ai");
            Toast.success(`已将 ${qualified} 加入 AI 探查焦点表`);
          },
        },
        {
          label: "生成 SELECT * LIMIT 100 到编辑器",
          icon: "terminal",
          onClick: async () => {
            const sql = `SELECT *\nFROM ${qualified}\nLIMIT 100;`;
            const prevSql = this.sqlBox.getValue();
            this.connectionId = connectionId;
            this.schemaName = schemaName;
            this.tableName = tableName;
            this.picker.setValue({ connectionId, schemaName, tableName });
            this.sqlBox.setValue(sql, `${tableName}.sql`);
            if (this.mode !== "sql") {
              await this.switchMode("sql");
            }
            if (prevSql && prevSql.trim() && prevSql.trim() !== sql.trim()) {
              undoHub.push({
                scopeAppId: "explorer",
                scopeLabel: "数据探查",
                title: `生成查询 SQL (${tableName})`,
                summary: qualified,
                details: [
                  {
                    label: "SQL 编辑器",
                    before: prevSql.trim().slice(0, 60),
                    after: `SELECT * FROM ${qualified} LIMIT 100;`,
                    tone: "accent",
                  },
                ],
                undo: async () => {
                  this.sqlBox.setValue(prevSql);
                },
                redo: async () => {
                  this.sqlBox.setValue(sql, `${tableName}.sql`);
                },
              });
            }
            this.sqlBox.textarea?.focus?.();
            Toast.success(`已生成 ${qualified} 查询语句到编辑器`);
          },
        },
        {
          label: "送入多邻国翻译",
          icon: "translate",
          onClick: () => {
            store.openApp("polyglot", {
              mode: "dialect",
              connectionId,
              schemaName,
              tableName,
            });
          },
        },
      ];
    }

    if (nodeType === "schema" && schemaName) {
      return [
        {
          label: "扫描本 Schema 分区表",
          icon: "layers",
          onClick: async () => {
            this.connectionId = connectionId;
            this.schemaName = schemaName;
            await this.switchMode("partition");
            await this.partitionPane?.scanSchema?.({ connectionId, schemaName });
          },
        },
      ];
    }

    return [];
  }

  async onShortcutSave() {
    if (this.mode === "sql" && this.activeTab === "rows" && this.editorGrid?.hasPendingChanges?.()) {
      this.editorGrid.commitActiveInlineEditor();
      await this._handleCommitEdits();
      return true;
    }
    this._saveSqlDraft(this.sqlBox?.getValue?.() || "");
    return { saved: true, message: "已保存 SQL 探查草稿" };
  }

  onShortcutEscape() {
    if (this.mode === "sql" && this.editorGrid?.hasActiveInlineEditor?.()) {
      this.editorGrid.cancelActiveInlineEditor({ render: true });
      return true;
    }
    if (this.dbTree?.clearSearch?.()) {
      return true;
    }
    if (this.mode === "sql" && this.activeTab !== "rows") {
      this.activeTab = "rows";
      this.render();
      return true;
    }
    if (
      this.mode === "partition" &&
      (this.partitionPane?.status === "ready" || this.partitionPane?.status === "error")
    ) {
      this.partitionPane.status = "idle";
      this.partitionPane.render();
      this.refreshHeader?.();
      return true;
    }
    return false;
  }

  onShortcutRun(e) {
    if (this.mode === "sql") {
      if (
        this.editorGrid?.hasActiveInlineEditor?.() ||
        e?.target?.dataset?.inlineEditor === "1" ||
        e?.target?.getAttribute?.("data-inline-editor") === "1" ||
        e?.target?.closest?.("[data-inline-editor]")
      ) {
        return false;
      }
      if (e?.defaultPrevented) return true;
      if (this._lastBoxRunTs && Date.now() - this._lastBoxRunTs < 120) return true;
      this._lastShortcutRunTs = Date.now();
      void this.runSql(this.sqlBox.getValue());
      return true;
    }
    if (this.mode === "partition" && this.connectionId) {
      if (this.tableName) {
        void this._openTablePartitionView({
          connectionId: this.connectionId,
          schemaName: this.schemaName,
          tableName: this.tableName,
        });
      } else {
        void this.partitionPane?.scanSchema?.({
          connectionId: this.connectionId,
          schemaName: this.schemaName,
        });
      }
      return true;
    }
    return false;
  }

  _setSidebarVisible(visible) {
    const nextVisible = Boolean(visible);
    this.sidebarVisible = nextVisible;
    if (this._sidebarResizerCtrl) {
      this._sidebarResizerCtrl.setCollapsed(!nextVisible, { persist: true });
    } else {
      this.render();
      this.refreshHeader?.();
    }
  }

  onShortcutToggleSidebar() {
    const currentlyVisible = Boolean(
      this.sidebarVisible && !this._sidebarResizerCtrl?.isCollapsed?.()
    );
    this._setSidebarVisible(!currentlyVisible);
    return true;
  }

  onShortcutFocusSearch() {
    if (!this.sidebarVisible || this._sidebarResizerCtrl?.isCollapsed?.()) {
      this._setSidebarVisible(true);
    }
    this.dbTree?.focusSearch?.();
    return true;
  }

  async onShortcutRefresh() {
    if (this.mode === "sql") {
      if (this.activeTab === "changelog") {
        await this.changelogPanel?.refresh?.();
        return true;
      }
      if (this.lastQueryMode === "browse" && this.connectionId && this.tableName) {
        await this.previewSelectedTable({ resetFilter: false });
        return true;
      }
      if (this.lastQueryMode === "sql" && this.lastExecutedSql) {
        await this.runSql(this.lastExecutedSql);
        return true;
      }
      if (this.connectionId && this.tableName) {
        await this.previewSelectedTable({ resetFilter: false });
        return true;
      }
      if (this.connectionId) {
        try {
          const res = await platformApi.refreshMetadata(this.connectionId);
          if (res?.catalog_tree) store.updateCatalogTree(this.connectionId, res.catalog_tree);
          else if (res?.tables) store.updateCatalogTree(this.connectionId, res);
          Toast.success("已刷新当前数据源元数据");
        } catch (err) {
          Toast.error(err?.message || "刷新元数据失败");
        }
        return true;
      }
      return false;
    }
    if (this.mode === "partition") {
      if (this.partitionPane?.status === "ready" && this.connectionId && this.tableName) {
        await this._openTablePartitionView({
          connectionId: this.connectionId,
          schemaName: this.schemaName,
          tableName: this.tableName,
          mode: this.partitionPane.report?.mode || "fast",
        });
        return true;
      }
      if (this.connectionId) {
        await this.partitionPane?.scanSchema?.({
          connectionId: this.connectionId,
          schemaName: this.schemaName,
        });
        return true;
      }
      return false;
    }
    if (this.mode === "ai" && this.connectionId) {
      await this.aiPane?.loadSessions?.(this.connectionId);
      Toast.info("已刷新 AI 探查会话");
      return true;
    }
    return false;
  }

  getShortcutHints() {
    return [
      { combo: "Mod+Enter", label: "执行 SQL", category: "当前页面" },
      { combo: "Mod+S", label: "提交编辑 / 保存 SQL 草稿", category: "当前页面" },
      { combo: "Mod+Z", label: "撤销单元格编辑 / 目录树操作", category: "当前页面" },
      { combo: "Alt+R", label: "刷新当前视图", category: "当前页面" },
      { combo: "Mod+F", label: "聚焦左侧库表搜索（支持粘贴多表）", category: "当前页面" },
      { displayKeys: ["Esc"], label: "取消单元格编辑 / 清空搜索 / 返回结果页", category: "当前页面" },
    ];
  }

  _getIgnoredSchemas(connId = this.connectionId) {
    const conn = (store.state.connections || []).find((c) => c.connection_id === connId);
    return Array.isArray(conn?.ignored_schemas) ? [...conn.ignored_schemas] : [];
  }

  async _saveIgnoredSchemas(connId, nextSchemas, { feedback = "" } = {}) {
    const cid = connId || this.connectionId;
    if (!cid || this._ignoredSchemaSaving) return;
    const dedup = [];
    const seen = new Set();
    for (const raw of nextSchemas || []) {
      const cleaned = String(raw || "").trim().replace(/^["'`]+|["'`]+$/g, "");
      if (!cleaned) continue;
      const low = cleaned.toLowerCase();
      if (!seen.has(low)) {
        seen.add(low);
        dedup.push(cleaned);
      }
    }
    this._ignoredSchemaSaving = true;
    try {
      const res = await platformApi.updateConnectionIgnoredSchemas(cid, dedup);
      if (Array.isArray(res.connections)) {
        store.updateConnections(res.connections, res.catalog_tree || null, cid);
      } else if (res.catalog_tree) {
        store.updateCatalogTree(cid, res.catalog_tree);
      }
      const ignoredSet = new Set(dedup.map((s) => s.toLowerCase()));
      if (
        cid === this.connectionId &&
        this.schemaName &&
        ignoredSet.has(String(this.schemaName).trim().toLowerCase())
      ) {
        this.schemaName = "";
        this.tableName = "";
        this.picker.setValue({ connectionId: cid, schemaName: "", tableName: "" });
      }
      this.picker.renderOptions();
      Toast.success(feedback || res.message || "忽略 Schema 清单已保存");
    } catch (err) {
      Toast.error(err.message || "更新忽略 Schema 失败");
    } finally {
      this._ignoredSchemaSaving = false;
    }
  }

  async _ignoreSchema(connId, rawSchemaInput) {
    const cid = connId || this.connectionId;
    if (!cid) return;
    const existing = this._getIgnoredSchemas(cid);
    const incoming = Array.isArray(rawSchemaInput) ? rawSchemaInput : [rawSchemaInput];
    const existingLow = new Set(existing.map((s) => String(s || "").trim().toLowerCase()));
    const cleanNew = [];
    for (const raw of incoming) {
      const cleaned = String(raw || "").trim().replace(/^["'`]+|["'`]+$/g, "");
      if (!cleaned) continue;
      const low = cleaned.toLowerCase();
      if (!existingLow.has(low)) {
        existingLow.add(low);
        cleanNew.push(cleaned);
      }
    }
    if (!cleanNew.length) {
      Toast.info("该 Schema 已在忽略清单中");
      return;
    }
    await this._saveIgnoredSchemas(cid, [...existing, ...cleanNew], {
      feedback: `已忽略 Schema「${cleanNew.join("、")}」（随工作区保存，可点击「管理」恢复）`,
    });
  }

  async _ignoreOtherSchemas(connId, keepSchemaName, otherSchemas = []) {
    const cid = connId || this.connectionId;
    const keepClean = String(keepSchemaName || "").trim();
    const keepLow = keepClean.toLowerCase();
    if (!cid || !keepLow) return;

    const existing = this._getIgnoredSchemas(cid);
    const seen = new Set();
    const nextList = [];
    for (const s of existing) {
      const cleaned = String(s || "").trim();
      const low = cleaned.toLowerCase();
      if (!cleaned || low === keepLow || seen.has(low)) continue;
      seen.add(low);
      nextList.push(cleaned);
    }

    let addedCount = 0;
    for (const raw of otherSchemas || []) {
      const cleaned = String(raw || "").trim();
      const low = cleaned.toLowerCase();
      if (!cleaned || low === keepLow || seen.has(low)) continue;
      seen.add(low);
      nextList.push(cleaned);
      addedCount += 1;
    }

    if (addedCount === 0) {
      Toast.info(`当前已仅保留 Schema「${keepClean}」`);
      return;
    }
    await this._saveIgnoredSchemas(cid, nextList, {
      feedback: `已仅保留 Schema「${keepClean}」，忽略其余 ${addedCount} 个 Schema（可点击「管理」恢复）`,
    });
  }

  async _confirmDiscardUnsavedEdits(actionLabel = "切换当前视图") {
    if (!this.editorGrid.hasPendingChanges()) return true;
    const s = this.editorGrid.getPendingSummary();
    return Modal.confirm({
      title: "存在未提交的数据修改",
      message: `当前有 ${s.totalOps} 条行变更草稿（+${s.insertCount} 新增 / ~${s.updateRowCount} 修改 / -${s.deleteCount} 删除）尚未保存。继续${actionLabel}将丢弃这些未提交的改动，确定继续吗？`,
      confirmText: "丢弃并继续",
      danger: true,
    });
  }

  async _openTablePreviewWithGuard({ connectionId, schemaName, tableName, pageSize = null }) {
    const ok = await this._confirmDiscardUnsavedEdits("打开新表预览");
    if (!ok) return;
    this.connectionId = connectionId;
    this.schemaName = schemaName;
    this.tableName = tableName;
    this.customKeyColumns = [];
    this.browseState = { whereClause: "", orderBy: "", page: 1 };
    this.picker.setValue({ connectionId, schemaName, tableName });
    await this.previewSelectedTable({ resetFilter: true, skipGuard: true, pageSize });
  }

  async _openTablePartitionView({ connectionId, schemaName, tableName, mode = "fast" }) {
    this.connectionId = connectionId || this.connectionId;
    this.schemaName = schemaName ?? this.schemaName;
    this.tableName = tableName || this.tableName;
    this.picker.setValue({
      connectionId: this.connectionId,
      schemaName: this.schemaName,
      tableName: this.tableName,
    });
    this.partitionPane.syncContext({
      connectionId: this.connectionId,
      schemaName: this.schemaName,
      tableName: this.tableName,
    });
    await this.partitionPane.inspectTable({
      connectionId: this.connectionId,
      schemaName: this.schemaName,
      tableName: this.tableName,
      mode,
    });
  }

  async switchMode(nextMode) {
    const target = nextMode === "ai" ? "ai" : nextMode === "partition" ? "partition" : "sql";
    this.mode = target;
    this.dbTree.setSelectionMode(target === "ai" ? "multi" : "single");

    if (target === "ai") {
      if (!this.connectionId && store.state.connections.length > 0) {
        this.connectionId = store.state.connections[0].connection_id;
      }
      await this.dbTree.setActiveConnection(this.connectionId, { expand: true });
      const needLoad = !this._aiInitialized || this.aiPane.connectionId !== this.connectionId;
      this._aiInitialized = true;
      await this.aiPane.syncScope({
        connectionId: this.connectionId,
        schemaName: this.schemaName,
        focusTables: this.dbTree.getFocusTables(this.connectionId),
        reloadSessions: needLoad,
      });
    } else if (target === "partition") {
      if (!this.connectionId && store.state.connections.length > 0) {
        this.connectionId = store.state.connections[0].connection_id;
      }
      this.partitionPane.syncContext({
        connectionId: this.connectionId,
        schemaName: this.schemaName,
        tableName: this.tableName,
      });
    }

    this.render();
    this.refreshHeader?.();
  }

  getHeaderParts() {
    this.picker.renderOptions();
    const dirtySuffix =
      this.pendingSummary.totalOps > 0 ? ` · ${this.pendingSummary.totalOps} 未保存` : "";
    const summaryText =
      this.mode === "ai"
        ? "AI 探查"
        : this.mode === "partition"
        ? this.tableName
          ? `分区 · ${this.tableName}`
          : "分区透视"
        : this.tableName
        ? `${this.tableName}${dirtySuffix}`
        : `SQL 查询${dirtySuffix}`;
    store.setAppSummary("explorer", summaryText);

    const modeSeg = el(
      "div",
      { className: "seg-group", role: "tablist", "aria-label": "数据探查工作模式" },
      el("button", {
        type: "button",
        role: "tab",
        "aria-selected": String(this.mode === "sql"),
        className: `seg-btn ${this.mode === "sql" ? "is-active" : ""}`.trim(),
        text: "SQL 查询",
        onClick: () => this.switchMode("sql"),
      }),
      el("button", {
        type: "button",
        role: "tab",
        "aria-selected": String(this.mode === "partition"),
        className: `seg-btn ${this.mode === "partition" ? "is-active" : ""}`.trim(),
        text: "分区透视",
        onClick: () => {
          const prevMode = this.mode;
          this.switchMode("partition");
          if (
            prevMode !== "partition" &&
            this.connectionId &&
            this.tableName &&
            (!this.partitionPane.report ||
              this.partitionPane.report.table_name !== this.tableName ||
              this.partitionPane.report.connection_id !== this.connectionId)
          ) {
            this._openTablePartitionView({
              connectionId: this.connectionId,
              schemaName: this.schemaName,
              tableName: this.tableName,
            });
          }
        },
      }),
      el("button", {
        type: "button",
        role: "tab",
        "aria-selected": String(this.mode === "ai"),
        className: `seg-btn ${this.mode === "ai" ? "is-active" : ""}`.trim(),
        text: "AI 探查",
        onClick: () => this.switchMode("ai"),
      })
    );

    const centerChildren = [
      el(
        "button",
        {
          type: "button",
          className: `mac-btn mac-btn-sm mac-btn-ghost ${this.sidebarVisible ? "is-active" : ""}`.trim(),
          "aria-pressed": String(Boolean(this.sidebarVisible)),
          title: "显示/隐藏数据库清单",
          onClick: () => {
            this.onShortcutToggleSidebar();
          },
        },
        svgIcon("sidebar", 14)
      ),
      modeSeg,
    ];

    if (this.mode === "sql") {
      centerChildren.push(
        this.picker.root,
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm",
          text: "预览",
          onClick: () => this.previewSelectedTable({ resetFilter: true }),
        })
      );
    }

    const center = el(
      "div",
      {
        style: {
          display: "inline-flex",
          alignItems: "center",
          gap: "6px",
          flexWrap: this.mode === "sql" ? "wrap" : "nowrap",
        },
      },
      centerChildren
    );

    if (this.mode === "ai") {
      return { center, right: this.aiPane.buildHeaderRightControls() };
    }
    if (this.mode === "partition") {
      return { center, right: this.partitionPane.buildHeaderRightControls() };
    }

    const limitSelect = el(
      "select",
      {
        className: "mac-input mac-input-sm",
        "aria-label": "每页/最大行数",
        onChange: (e) => {
          this.limit = Number(e.target.value) || 200;
          if (this.lastQueryMode === "browse" && this.connectionId && this.tableName) {
            this._applyBrowseFilter({
              whereClause: this.browseState.whereClause,
              orderBy: this.browseState.orderBy,
              page: 1,
            });
          }
        },
      },
      [50, 100, 200, 500, 1000, 2000].map((n) => {
        const o = el("option", { value: String(n), text: `${n} 行/页` });
        if (this.limit === n) o.selected = true;
        return o;
      })
    );

    const right = el(
      "div",
      { style: { display: "inline-flex", alignItems: "center", gap: "6px" } },
      limitSelect,
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm",
        text: "CSV",
        onClick: () => this.exportResult("csv"),
      }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm",
        text: "Excel",
        onClick: () => this.exportResult("xlsx"),
      }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm mac-btn-primary",
        text: "执行",
        onClick: () => this.runSql(this.sqlBox.getValue()),
      })
    );

    return { center, right };
  }

  async mount(container, context = null, refreshHeader = null) {
    this.refreshHeader = refreshHeader;
    clearEl(container, this.root);

    if (!this.connectionId && store.state.connections.length > 0) {
      this.connectionId = store.state.connections[0].connection_id;
    }
    if (context?.connectionId) this.connectionId = context.connectionId;
    if (context?.schemaName !== undefined) this.schemaName = context.schemaName;
    if (context?.tableName !== undefined) this.tableName = context.tableName;

    this.picker.setValue({
      connectionId: this.connectionId,
      schemaName: this.schemaName,
      tableName: this.tableName,
    });
    this.changelogPanel.setContext({
      connectionId: this.connectionId,
      schemaName: this.schemaName,
      tableName: this.tableName,
    });

    if (context?.mode === "ai") {
      if (this.connectionId && this.tableName) {
        this.dbTree.addFocusTable(this.connectionId, this.schemaName, this.tableName);
      }
      await this.switchMode("ai");
      return;
    }

    if (context?.mode === "partition") {
      await this.switchMode("partition");
      if (this.connectionId && this.tableName) {
        await this._openTablePartitionView({
          connectionId: this.connectionId,
          schemaName: this.schemaName,
          tableName: this.tableName,
        });
      }
      return;
    }

    if (context?.action === "preview_table") {
      this.mode = "sql";
      this.dbTree.setSelectionMode("single");
    }

    this.render();
    this.refreshHeader?.();

    if (context?.action === "preview_table" && this.connectionId && this.tableName) {
      await this.previewSelectedTable({ resetFilter: true, skipGuard: true });
    }
  }

  async _applyBrowseFilter({ whereClause, orderBy, page }) {
    const ok = await this._confirmDiscardUnsavedEdits("筛选或翻页");
    if (!ok) return;
    this.browseState = {
      whereClause: String(whereClause || ""),
      orderBy: String(orderBy || ""),
      page: Math.max(1, Number(page || 1)),
    };
    await this.previewSelectedTable({ resetFilter: false, skipGuard: true });
  }

  async previewSelectedTable({ resetFilter = false, skipGuard = false, pageSize = null } = {}) {
    const { connectionId, schemaName, tableName } = this.picker.getValue();
    if (!connectionId || !tableName) {
      Toast.warn("请选择连接与表名");
      return;
    }
    if (!skipGuard) {
      const ok = await this._confirmDiscardUnsavedEdits("重新加载表预览");
      if (!ok) return;
    }

    const tableChanged =
      connectionId !== this.connectionId ||
      schemaName !== this.schemaName ||
      tableName !== this.tableName;
    if (resetFilter || tableChanged) {
      this.browseState = { whereClause: "", orderBy: "", page: 1 };
      if (tableChanged) this.customKeyColumns = [];
    }

    this.connectionId = connectionId;
    this.schemaName = schemaName;
    this.tableName = tableName;
    const targetLabel = `${schemaName ? `${schemaName}.` : ""}${tableName}`;

    try {
      const res = await this.activityBar.track(
        `加载表 ${targetLabel}`,
        async ({ taskId, signal }) => {
          const out = await explorerApi.browseTable(
            {
              connection_id: connectionId,
              schema_name: schemaName,
              table_name: tableName,
              where_clause: this.browseState.whereClause,
              order_by: this.browseState.orderBy,
              page: this.browseState.page,
              page_size: Math.min(pageSize || this.limit, 2000),
              custom_key_columns: this.customKeyColumns,
            },
            { taskId, signal }
          );
          return {
            ...out,
            message: out?.result?.message || `已加载 ${targetLabel}`,
          };
        },
        { prefix: "prv" }
      );
      this.lastResult = res.result;
      this.lastEditContext = res.edit_context || null;
      this.lastTableMeta = res.table_meta || null;
      this.lastQueryMode = "browse";
      this.activeTab = "rows";

      const shownSql = this.lastResult?.sql || "";
      if (shownSql) {
        this.sqlBox.setValue(shownSql, targetLabel);
        this.lastExecutedSql = shownSql;
      }

      this.changelogPanel.setContext({
        connectionId: this.connectionId,
        schemaName: this.lastEditContext?.schema_name || this.schemaName,
        tableName: this.lastEditContext?.table_name || this.tableName,
      });
      this.editorGrid.setData(this.lastResult, this.lastEditContext);
      this.render();
      this.refreshHeader?.();
    } catch (err) {
      if (isAbortError(err)) return;
      Toast.error(err.message);
    }
  }

  async runSql(sqlText, { skipGuard = false } = {}) {
    const { connectionId } = this.picker.getValue();
    const effConnId = connectionId || this.connectionId;
    if (!effConnId) {
      Toast.warn("请先选择连接");
      return;
    }
    if (!sqlText || !sqlText.trim()) {
      Toast.warn("请输入 SQL");
      return;
    }
    if (!skipGuard) {
      const ok = await this._confirmDiscardUnsavedEdits("执行新的 SQL 查询");
      if (!ok) return;
    }

    this.connectionId = effConnId;
    try {
      const res = await this.activityBar.track(
        "执行 SQL 查询",
        async ({ taskId, signal }) => {
          const out = await explorerApi.queryEditableSql(
            {
              connection_id: effConnId,
              sql: sqlText,
              limit: Number(this.limit) || 200,
              timeout_sec: 30,
              custom_key_columns: this.customKeyColumns,
            },
            { taskId, signal }
          );
          return {
            ...out,
            message: out?.result?.message || `查询完成 (${out?.result?.row_count ?? 0} 行)`,
          };
        },
        { prefix: "qry" }
      );
      this.lastResult = res.result;
      this.lastEditContext = res.edit_context || null;
      if (res.table_meta) {
        this.lastTableMeta = res.table_meta;
        this.schemaName = res.table_meta.schema_name || this.schemaName;
        this.tableName = res.table_meta.table_name || this.tableName;
        this.picker.setValue({
          connectionId: this.connectionId,
          schemaName: this.schemaName,
          tableName: this.tableName,
        });
      }
      this.lastQueryMode = "sql";
      this.lastExecutedSql = sqlText;
      this.activeTab = "rows";

      this.changelogPanel.setContext({
        connectionId: this.connectionId,
        schemaName: this.lastEditContext?.schema_name || this.schemaName,
        tableName: this.lastEditContext?.table_name || this.tableName,
      });
      this.editorGrid.setData(this.lastResult, this.lastEditContext);
      this.render();
      this.refreshHeader?.();
    } catch (err) {
      if (isAbortError(err)) return;
      Toast.error(err.message);
    }
  }

  async _reloadCurrentResult({ skipGuard = true } = {}) {
    if (this.lastQueryMode === "browse" && this.connectionId && this.tableName) {
      await this.previewSelectedTable({ resetFilter: false, skipGuard });
    } else if (this.lastQueryMode === "sql" && this.lastExecutedSql) {
      await this.runSql(this.lastExecutedSql, { skipGuard });
    }
  }

  async _handleOpenVirtualKey() {
    if (!this.lastEditContext?.editable) return;
    openVirtualKeyModal({
      editContext: this.lastEditContext,
      currentCustomKeys: this.customKeyColumns,
      onApply: async (pickedCols) => {
        const ok = await this._confirmDiscardUnsavedEdits("切换行定位键策略");
        if (!ok) return;
        this.customKeyColumns = pickedCols || [];
        await this._reloadCurrentResult({ skipGuard: true });
        Toast.success(
          this.customKeyColumns.length
            ? `已启用虚拟唯一键 (${this.customKeyColumns.join(", ")})`
            : "已恢复自动四级行定位探测"
        );
      },
    });
  }

  async _handlePreviewSql() {
    const payload = this.editorGrid.buildOperationsPayload();
    if (!payload.operations.length) {
      Toast.warn("当前没有待提交的数据修改");
      return;
    }
    try {
      const res = await explorerApi.previewEdits(payload);
      if (res.preview) {
        openSqlPreviewModal(res.preview);
      }
    } catch (err) {
      Toast.error(err.message || "生成 SQL 预览失败");
    }
  }

  async _executeCommitRequest(commitPayload) {
    try {
      const res = await this.activityBar.track(
        `提交数据修改 (${commitPayload.operations.length} 条)`,
        async ({ taskId, signal }) =>
          explorerApi.commitEdits(commitPayload, { taskId, signal }),
        { prefix: "cmt" }
      );
      Toast.success(res.message || "数据修改已原子提交保存");
      this.editorGrid.discardAllChanges();
      await this._reloadCurrentResult({ skipGuard: true });
      if (this.activeTab === "changelog") {
        await this.changelogPanel.refresh();
      }
      return true;
    } catch (err) {
      if (isAbortError(err)) return false;
      if (err?.data?.error_code === "ROW_MATCH_CONFLICT" && err.data.failed_row_ref) {
        this.editorGrid.setFailedRow(err.data.failed_row_ref);
      }
      if (err?.data?.error_code !== "INVALID_VERIFICATION_CODE") {
        Toast.error(err.message || "提交失败，事务已回滚");
      }
      throw err;
    }
  }

  async _handleCommitEdits() {
    const payload = this.editorGrid.buildOperationsPayload();
    if (!payload.operations.length) {
      Toast.warn("当前没有任何待提交的数据修改");
      return;
    }

    const hasInsertOrDelete = payload.operations.some(
      (op) => op.op_type === "INSERT" || op.op_type === "DELETE"
    );

    // 纯 UPDATE：点击保存直接原子提交（省一步，同时自动写本地回滚日志）
    if (!hasInsertOrDelete) {
      try {
        await this._executeCommitRequest({
          ...payload,
          challenge_id: "",
          verification_code: "",
          note: "",
        });
      } catch (_err) {
        // 错误已通过 Toast 与冲突行高亮呈现
      }
      return;
    }

    // 包含 INSERT 或 DELETE：弹出二次确认窗 + 后端签发 4 位随机数字验证码
    try {
      const res = await explorerApi.previewEdits(payload);
      openInsertDeleteConfirmModal({
        preview: res.preview,
        connectionId: payload.connection_id,
        schemaName: payload.schema_name,
        tableName: payload.table_name,
        onConfirmCommit: async ({ challengeId, verificationCode, note }) =>
          this._executeCommitRequest({
            ...payload,
            challenge_id: challengeId,
            verification_code: verificationCode,
            note,
          }),
      });
    } catch (err) {
      Toast.error(err.message || "生成二次确认预览失败");
    }
  }

  async exportResult(fmt) {
    if (!this.lastResult || !(this.lastResult.columns || []).length) {
      Toast.warn("暂无结果可导出");
      return;
    }
    try {
      const colNames = this.lastResult.columns.map((c) => (typeof c === "string" ? c : c.name));
      const title = this.tableName || "query_result";
      await platformApi.exportQuery(
        {
          columns: colNames,
          rows: this.lastResult.rows || [],
          format: fmt,
          title,
        },
        `${title}.${fmt}`
      );
      Toast.success(`已导出 .${fmt}`);
    } catch (err) {
      Toast.error(err.message);
    }
  }

  _formatRowsTabLabel() {
    const base = this.lastResult ? `结果 (${this.lastResult.row_count})` : "结果";
    return this.pendingSummary.totalOps > 0 ? `${base} · ${this.pendingSummary.totalOps} 待提交` : base;
  }

  _syncTabLabels() {
    if (this._rowsTabBtn) {
      this._rowsTabBtn.textContent = this._formatRowsTabLabel();
    }
  }

  render() {
    if (this.mode === "ai") {
      this.aiPane.render();
      clearEl(this.rightPane, this.aiPane.root);
      clearEl(
        this.root,
        this.sidebarVisible ? this.treeHost : null,
        this.sidebarVisible ? this.sidebarResizer : null,
        this.rightPane
      );
      return;
    }

    if (this.mode === "partition") {
      this.partitionPane.render();
      clearEl(this.rightPane, this.partitionPane.root);
      clearEl(
        this.root,
        this.sidebarVisible ? this.treeHost : null,
        this.sidebarVisible ? this.sidebarResizer : null,
        this.rightPane
      );
      return;
    }

    const tabDefs = [
      { id: "rows", label: this._formatRowsTabLabel() },
      {
        id: "structure",
        label: this.lastTableMeta
          ? `结构 (${(this.lastTableMeta.columns || []).length})`
          : "结构",
      },
      { id: "ddl", label: "DDL" },
      { id: "changelog", label: "变更日志" },
    ];

    this._rowsTabBtn = null;
    const tabsBar = el(
      "div",
      { className: "content-tablist", role: "tablist", "aria-label": "查询结果视图" },
      ...tabDefs.map((t) => {
        const btn = el("button", {
          type: "button",
          role: "tab",
          className: "content-tab",
          "aria-selected": String(this.activeTab === t.id),
          text: t.label,
          onClick: () => {
            this.activeTab = t.id;
            if (t.id === "changelog") {
              this.changelogPanel.setContext({
                connectionId: this.connectionId,
                schemaName: this.lastEditContext?.schema_name || this.schemaName,
                tableName: this.lastEditContext?.table_name || this.tableName,
              });
              this.changelogPanel.refresh();
            }
            this.render();
          },
        });
        if (t.id === "rows") this._rowsTabBtn = btn;
        return btn;
      }),
      el(
        "div",
        { style: { marginLeft: "auto", display: "inline-flex", alignItems: "center", gap: "8px" } },
        this.lastResult
          ? statusDot(
              `${this.lastResult.elapsed_ms ?? 0} ms${
                this.lastResult.truncated ? " · 有更多页" : ""
              }`,
              this.lastResult.truncated ? "warn" : "success"
            )
          : null,
        this.tableName
          ? el("button", {
              type: "button",
              className: "btn btn-xs btn-ghost",
              text: "分区透视 →",
              onClick: async () => {
                await this.switchMode("partition");
                await this._openTablePartitionView({
                  connectionId: this.connectionId,
                  schemaName: this.schemaName,
                  tableName: this.tableName,
                });
              },
            })
          : null,
        this.tableName
          ? el("button", {
              type: "button",
              className: "btn btn-xs btn-ghost",
              text: "AI 探查此表 →",
              onClick: () => {
                this.dbTree.addFocusTable(
                  this.connectionId,
                  this.schemaName,
                  this.tableName
                );
                this.switchMode("ai");
              },
            })
          : null,
        this.tableName
          ? el("button", {
              type: "button",
              className: "btn btn-xs btn-ghost",
              text: "送入多邻国 →",
              onClick: () =>
                store.openApp("polyglot", {
                  mode: "dialect",
                  connectionId: this.connectionId,
                  schemaName: this.schemaName,
                  tableName: this.tableName,
                }),
            })
          : null
      )
    );

    let tabPanelBody;
    if (this.activeTab === "rows") {
      this.editorGrid.render();
      tabPanelBody = this.editorGrid.root;
    } else if (this.activeTab === "structure") {
      const colsMeta = this.lastTableMeta?.columns || [];
      const distSet = new Set(
        (this.lastTableMeta?.distribute_keys || []).map((k) => String(k).toLowerCase())
      );
      const partSet = new Set(
        (this.lastTableMeta?.partition_keys || []).map((k) => String(k).toLowerCase())
      );
      const ukSet = new Set(
        (this.lastTableMeta?.unique_keys || []).flat().map((k) => String(k).toLowerCase())
      );
      tabPanelBody = new DataGrid({
        ariaLabel: "表结构",
        columns: [
          { key: "ordinal_position", label: "#" },
          {
            key: "column_name",
            label: "字段",
            render: (r) =>
              el("span", { className: "mono", style: { fontWeight: "600" }, text: r.column_name }),
          },
          {
            key: "data_type",
            label: "类型",
            render: (r) => el("span", { className: "mono", text: r.data_type }),
          },
          { key: "not_null", label: "非空", render: (r) => (r.is_not_null || r.not_null ? "是" : "-") },
          {
            key: "keys",
            label: "键属性",
            render: (r) => {
              const tags = [];
              const low = String(r.column_name || "").toLowerCase();
              if (r.is_primary_key) tags.push(badge("PK", "info"));
              if (ukSet.has(low)) tags.push(badge("UK", "success"));
              if (r.is_distribute_key || distSet.has(low)) tags.push(badge("分布键", "warn"));
              if (r.is_partition_key || partSet.has(low)) tags.push(badge("分区键", "success"));
              return tags.length ? el("div", { style: { display: "flex", gap: "4px", flexWrap: "wrap" } }, tags) : "-";
            },
          },
          { key: "column_comment", label: "注释", render: (r) => r.column_comment || "-" },
        ],
        rows: colsMeta,
        rowKey: "column_name",
        emptyText: "请先选择一张表点击「预览」",
      }).root;
    } else if (this.activeTab === "ddl") {
      const ddlText =
        this.lastTableMeta?.raw_ddl ||
        this.lastTableMeta?.view_definition ||
        "-- 选择表后点击「预览」查看原始定义";
      tabPanelBody = new SqlCodeBox({
        title: this.lastTableMeta
          ? `${this.lastTableMeta.schema_name}.${this.lastTableMeta.table_name}`
          : "DDL",
        value: ddlText,
        readOnly: true,
        frameless: true,
        minHeight: "340px",
        filename: `${this.tableName || "table"}_ddl.sql`,
      }).root;
    } else {
      this.changelogPanel.render();
      tabPanelBody = this.changelogPanel.root;
    }

    clearEl(
      this.rightPane,
      this.sqlBox.root,
      this.activityBar.el,
      tabsBar,
      el(
        "div",
        { role: "tabpanel", style: { flex: "1", minHeight: "0", display: "flex", flexDirection: "column" } },
        tabPanelBody
      )
    );

    clearEl(
      this.root,
      this.sidebarVisible ? this.treeHost : null,
      this.sidebarVisible ? this.sidebarResizer : null,
      this.rightPane
    );
  }
}
