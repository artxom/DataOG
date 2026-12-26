/**
 * Data.O.G DataGrip / Finder 风格四级数据库目录树 (DatabaseTree)
 * 层级：已连接数据源 (Connection) → 模式 (Schema) → 表/视图 (Table/View) → 字段 (Column)
 * 支持双选单模式：
 * - single (SQL 查询模式)：点击表行预览数据，点击 ▸ 展开字段；粘贴多行表名进入批量筛选模式
 * - multi  (AI 探查模式)：直接在树内 Schema / 表节点勾选焦点表，支持 Excel 多行粘贴批量勾选
 * 内置 macOS 右键上下文菜单 (ContextMenu) 与可撤销操作栈 (UndoHub) 联动。
 */

import { isAbortError } from "../core/http.js";
import { platformApi } from "../core/platform_api.js";
import { badge, clearEl, copyText, el, svgIcon } from "../core/dom.js";
import { DESKTOP_APPS, store } from "../core/state.js";
import {
  isMultiTablePasteText,
  matchPastedTables,
  parseTablePasteList,
} from "../core/table_paste_parser.js";
import { undoHub } from "../core/undo_hub.js";
import { contextMenu } from "./context_menu.js";
import { Modal } from "./modal.js";
import { TaskActivityBar } from "./task_activity_bar.js";
import { Toast } from "./toast.js";

const TREE_SCHEMA_INITIAL_LIMIT = 300;
const TREE_SCHEMA_LOAD_MORE_STEP = 500;
const UNDO_DETAIL_MAX_ITEMS = 25;

function resolveUndoScope(scopeAppId = null, scopeLabel = "") {
  const appId = scopeAppId || store.state.activeApp || null;
  let label = String(scopeLabel || "").trim();
  if (!label && appId) {
    const appMeta = (DESKTOP_APPS || []).find((a) => a.id === appId);
    if (appMeta?.title) label = appMeta.title;
  }
  return { scopeAppId: appId, scopeLabel: label || "目录树" };
}

function getConnectionIgnoredSchemas(connectionId) {
  const cid = String(connectionId || "").trim();
  if (!cid) return [];
  const conn = (store.state.connections || []).find((c) => c.connection_id === cid);
  const tree = store.state.catalogTrees?.[cid];
  const raw = Array.isArray(conn?.ignored_schemas)
    ? conn.ignored_schemas
    : Array.isArray(tree?.ignored_schemas)
    ? tree.ignored_schemas
    : [];
  return raw.map((s) => String(s || "").trim()).filter(Boolean);
}

function ignoredListSignature(list) {
  return Array.from(
    new Set((list || []).map((s) => String(s || "").trim().toLowerCase()).filter(Boolean))
  )
    .sort()
    .join("\u0001");
}

function buildIgnoredSchemasDiffDetails(prevList, nextList) {
  const prevLow = new Set((prevList || []).map((s) => String(s || "").trim().toLowerCase()));
  const nextLow = new Set((nextList || []).map((s) => String(s || "").trim().toLowerCase()));
  const details = [];
  const added = (nextList || []).filter((s) => !prevLow.has(String(s || "").trim().toLowerCase()));
  const removed = (prevList || []).filter((s) => !nextLow.has(String(s || "").trim().toLowerCase()));

  for (const s of added) {
    details.push({ label: s, before: "显示", after: "已忽略", tone: "warn" });
  }
  for (const s of removed) {
    details.push({ label: s, before: "已忽略", after: "显示", tone: "accent" });
  }
  if (details.length > UNDO_DETAIL_MAX_ITEMS) {
    const remain = details.length - UNDO_DETAIL_MAX_ITEMS;
    return [...details.slice(0, UNDO_DETAIL_MAX_ITEMS), `… 其余 ${remain} 个 Schema`];
  }
  return details;
}

async function persistIgnoredSchemas(connectionId, nextList, { onChanged = null } = {}) {
  const res = await platformApi.updateConnectionIgnoredSchemas(connectionId, nextList);
  if (Array.isArray(res?.connections)) {
    store.updateConnections(res.connections, res.catalog_tree || null, connectionId);
  } else if (res?.catalog_tree) {
    store.updateCatalogTree(connectionId, res.catalog_tree);
  }
  onChanged?.({ connectionId, ignoredSchemas: [...nextList] });
  return res;
}

function pushIgnoredSchemasUndo({
  connectionId,
  prevList,
  nextList,
  title,
  scopeAppId = null,
  scopeLabel = "",
  onChanged = null,
}) {
  if (ignoredListSignature(prevList) === ignoredListSignature(nextList)) return;
  const conn = (store.state.connections || []).find((c) => c.connection_id === connectionId);
  const scope = resolveUndoScope(scopeAppId, scopeLabel);
  const prevCopy = [...prevList];
  const nextCopy = [...nextList];
  const details = buildIgnoredSchemasDiffDetails(prevCopy, nextCopy);

  undoHub?.push?.({
    scopeAppId: scope.scopeAppId,
    scopeLabel: scope.scopeLabel,
    title,
    summary: `数据源：${conn?.name || connectionId}`,
    details,
    undo: async () => {
      await persistIgnoredSchemas(connectionId, prevCopy, { onChanged });
    },
    redo: async () => {
      await persistIgnoredSchemas(connectionId, nextCopy, { onChanged });
    },
  });
}

function isEditableElement(target) {
  if (!target || typeof target !== "object") return false;
  const tag = String(target.tagName || "").toUpperCase();
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (target.isContentEditable) return true;
  return false;
}

/**
 * 通用「已忽略 Schema 管理」模态框（供数据探查等无对标抽屉的模块直接复用）
 */
export function openIgnoredSchemasModal({
  connectionId,
  onChanged = null,
  scopeAppId = null,
  scopeLabel = "",
} = {}) {
  const cid = String(connectionId || "").trim();
  if (!cid) return;
  let saving = false;

  const listWrap = el("div", {
    style: { display: "flex", flexWrap: "wrap", gap: "6px", marginTop: "8px" },
  });
  const emptyHint = el("div", {
    className: "muted",
    style: { fontSize: "12px", padding: "10px 0" },
    text: "当前连接暂无已忽略的 Schema。",
  });
  const body = el("div", { style: { display: "flex", flexDirection: "column", gap: "8px" } });

  const getConn = () =>
    (store.state.connections || []).find((c) => c.connection_id === cid) || null;

  const saveList = async (nextList, feedback, undoTitle) => {
    if (saving) return;
    const prevList = getConnectionIgnoredSchemas(cid);
    saving = true;
    renderBody();
    try {
      const res = await persistIgnoredSchemas(cid, nextList, { onChanged });
      pushIgnoredSchemasUndo({
        connectionId: cid,
        prevList,
        nextList,
        title: undoTitle || "更新已忽略 Schema 清单",
        scopeAppId,
        scopeLabel,
        onChanged,
      });
      Toast.success(feedback || res?.message || "忽略 Schema 清单已更新");
    } catch (err) {
      Toast.error(err.message || "更新忽略 Schema 失败");
    } finally {
      saving = false;
      renderBody();
    }
  };

  const renderBody = () => {
    const conn = getConn();
    const list = Array.isArray(conn?.ignored_schemas) ? [...conn.ignored_schemas] : [];
    clearEl(listWrap);
    for (const s of list) {
      listWrap.appendChild(
        el(
          "span",
          {
            className: "badge badge-warn",
            style: { display: "inline-flex", alignItems: "center", gap: "4px", padding: "3px 7px" },
          },
          el("span", { className: "mono", text: s }),
          el("button", {
            type: "button",
            className: "btn btn-xs btn-ghost",
            style: { padding: "0 3px", height: "16px", minHeight: "16px" },
            disabled: saving,
            title: `恢复显示 Schema「${s}」`,
            text: "×",
            onClick: () => {
              const targetLow = String(s).trim().toLowerCase();
              const next = list.filter((x) => String(x).trim().toLowerCase() !== targetLow);
              saveList(
                next,
                `已恢复 Schema「${s}」（若此前未采集，可点击 ↻ 刷新目录）`,
                `恢复已忽略 Schema「${s}」`
              );
            },
          })
        )
      );
    }
    clearEl(
      body,
      el("div", {
        style: { fontSize: "12px", color: "var(--os-text-secondary)", lineHeight: "1.5" },
        text: `数据源「${conn?.name || cid}」的忽略 Schema 清单随当前工作区保存并导出。点击标签右侧 × 可恢复单个 Schema，或点击下方按钮一键全部恢复。`,
      }),
      list.length ? listWrap : emptyHint
    );
  };

  renderBody();
  Modal.open({
    title: "管理已忽略的 Schema",
    width: "min(480px, 90vw)",
    body,
    footer: [
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-ghost",
        text: "全部恢复",
        onClick: () => {
          const curCount = getConnectionIgnoredSchemas(cid).length;
          if (!curCount) return;
          saveList(
            [],
            "已恢复全部被忽略的 Schema（如需拉取最新库表可点击 ↻ 刷新）",
            `全部恢复已忽略 Schema（${curCount} 个）`
          );
        },
      }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "完成",
        onClick: () => Modal.close("done"),
      }),
    ],
  });
}

function makeAbortError() {
  const err = new Error("AbortError");
  err.name = "AbortError";
  return err;
}

export class DatabaseTree {
  constructor(
    mountEl,
    {
      onPreviewTable = null,
      onSelectSchema = null,
      onIgnoreSchema = null,
      onIgnoreOtherSchemas = null,
      onManageIgnoredSchemas = null,
      onFocusSelectionChange = null,
      onActiveConnectionChange = null,
      onRefreshConnection = null,
      onRefreshSchema = null,
      onRefreshTable = null,
      renderTableBadge = null,
      renderConnectionBadge = null,
      getContextMenuItems = null,
      scopeAppId = null,
      scopeLabel = "",
      selectionMode = "single",
    } = {}
  ) {
    this.mountEl = mountEl;
    this.onPreviewTable = onPreviewTable;
    this.onSelectSchema = onSelectSchema;
    this.onIgnoreSchema = onIgnoreSchema;
    this.onIgnoreOtherSchemas = onIgnoreOtherSchemas;
    this.onManageIgnoredSchemas = onManageIgnoredSchemas;
    this.onFocusSelectionChange = onFocusSelectionChange;
    this.onActiveConnectionChange = onActiveConnectionChange;
    this.onRefreshConnection = onRefreshConnection;
    this.onRefreshSchema = onRefreshSchema;
    this.onRefreshTable = onRefreshTable;
    this.renderTableBadge = renderTableBadge;
    this.renderConnectionBadge = renderConnectionBadge;
    this.getContextMenuItems = getContextMenuItems;
    this.scopeAppId = scopeAppId || null;
    this.scopeLabel = scopeLabel || "";
    this.selectionMode = selectionMode === "multi" ? "multi" : "single";

    this.filterText = "";
    this.pasteState = null;
    this.expandedConns = new Set();
    this.expandedSchemas = new Set();
    this.collapsedSchemas = new Set();
    this.expandedTables = new Set();
    this.schemaRenderLimits = new Map(); // skey -> visible limit (default 300)
    this._filterDebounceTimer = null;
    this.tableColumnsCache = new Map();
    this.selectedTableKey = "";
    this.selectedSchemaKey = "";
    this.activeConnectionId = store.state.connections[0]?.connection_id || "";
    this.focusTablesByConn = new Map(); // connId -> Set<"schema.table">

    this.filterInput = el("input", {
      className: "mac-input mac-input-sm",
      type: "search",
      autocomplete: "off",
      autocorrect: "off",
      autocapitalize: "none",
      spellcheck: "false",
      placeholder: "筛选或粘贴表名...",
      "aria-label": "筛选库表或粘贴多行表名",
      style: { width: "100%" },
      onPaste: (e) => {
        const raw = e?.clipboardData?.getData?.("text/plain") ?? "";
        if (!isMultiTablePasteText(raw)) return;
        e.preventDefault?.();
        e.stopPropagation?.();
        this.applyBatchPasteText(raw);
      },
      onInput: () => {
        this.filterText = this.filterInput.value.trim().toLowerCase();
        if (this.filterText && this.pasteState?.mode === "single") {
          this.pasteState = null;
          this._renderPasteBar();
        }
        if (this._filterDebounceTimer) {
          clearTimeout(this._filterDebounceTimer);
          this._filterDebounceTimer = null;
        }
        let totalCachedTables = 0;
        const trees = store.state.catalogTrees || {};
        for (const k of Object.keys(trees)) {
          totalCachedTables += (trees[k]?.tables || []).length;
        }
        if (totalCachedTables > 1000) {
          this._filterDebounceTimer = setTimeout(() => {
            this._filterDebounceTimer = null;
            if (!this._destroyed) this.renderTreeBody();
          }, 120);
        } else {
          this.renderTreeBody();
        }
      },
    });

    this.pasteBarEl = el("div", {
      className: "tree-paste-bar",
      hidden: true,
    });

    this.treeBody = el("div", {
      className: "nav-tree-scroll",
      role: "tree",
      "aria-label": "数据库目录清单",
      onContextmenu: (e) => this._openEmptyAreaContextMenu(e),
    });

    const header = el(
      "div",
      { className: "nav-header" },
      el(
        "div",
        { className: "nav-header-row" },
        el("span", { className: "nav-title", text: "数据源" }),
        el("button", {
          type: "button",
          className: "btn btn-xs btn-ghost",
          text: "+ 连接",
          onClick: () => store.openApp("settings", { section: "connections", createNew: true }),
        })
      ),
      el("search", {}, this.filterInput)
    );

    this.activityBar = new TaskActivityBar({ graceMs: 180, compact: true });
    this.activityBar.el.style.margin = "6px 8px 0";
    this.activityBar.el.style.flexShrink = "0";
    this._destroyed = false;

    this._handleContainerPaste = (e) => {
      if (this._destroyed || e?.defaultPrevented) return;
      if (e?.target === this.filterInput) return;
      if (isEditableElement(e?.target)) return;
      const raw = e?.clipboardData?.getData?.("text/plain") ?? "";
      if (!isMultiTablePasteText(raw)) return;
      e.preventDefault?.();
      e.stopPropagation?.();
      this.applyBatchPasteText(raw);
    };
    if (this.mountEl && typeof this.mountEl.addEventListener === "function") {
      this.mountEl.addEventListener("paste", this._handleContainerPaste);
    }

    clearEl(this.mountEl, header, this.pasteBarEl, this.activityBar.el, this.treeBody);
    this._unsub = store.subscribe((_state, reason) => {
      if (["bootstrap", "connections", "catalog"].includes(reason)) {
        if (!this.activeConnectionId && store.state.connections.length > 0) {
          this.activeConnectionId = store.state.connections[0].connection_id;
        }
        this.renderTreeBody();
      }
    });
    this.renderTreeBody();
  }

  destroy() {
    this._destroyed = true;
    if (this._filterDebounceTimer) {
      clearTimeout(this._filterDebounceTimer);
      this._filterDebounceTimer = null;
    }
    if (this.mountEl && typeof this.mountEl.removeEventListener === "function") {
      this.mountEl.removeEventListener("paste", this._handleContainerPaste);
    }
    if (contextMenu.isOpen()) {
      contextMenu.close();
    }
    this._unsub?.();
    this.activityBar?.destroy();
  }

  focusSearch() {
    if (!this.filterInput) return false;
    this.filterInput.focus?.();
    this.filterInput.select?.();
    return true;
  }

  clearSearch() {
    const hadText = Boolean(this.filterText || (this.filterInput && this.filterInput.value));
    const hadPaste = Boolean(this.pasteState);
    if (!hadText && !hadPaste) return false;
    if (this._filterDebounceTimer) {
      clearTimeout(this._filterDebounceTimer);
      this._filterDebounceTimer = null;
    }
    this.filterText = "";
    if (this.filterInput) {
      this.filterInput.value = "";
    }
    this.pasteState = null;
    this._renderPasteBar();
    this.renderTreeBody();
    return true;
  }

  setSelectionMode(mode) {
    const next = mode === "multi" ? "multi" : "single";
    if (this.selectionMode === next) return;
    this.selectionMode = next;
    if (this.pasteState) {
      this.pasteState = null;
      this._renderPasteBar();
    }
    this.renderTreeBody();
  }

  async setActiveConnection(connId, { expand = false } = {}) {
    if (!connId) return;
    this.activeConnectionId = connId;
    if (expand) {
      this.expandedConns.add(connId);
      await this._ensureConnCatalogLoaded(connId);
    }
    this.renderTreeBody();
  }

  _getConnFocusSet(connId) {
    if (!connId) return new Set();
    if (!this.focusTablesByConn.has(connId)) {
      this.focusTablesByConn.set(connId, new Set());
    }
    return this.focusTablesByConn.get(connId);
  }

  getFocusTables(connId = this.activeConnectionId) {
    return Array.from(this._getConnFocusSet(connId));
  }

  setFocusTables(connId, tables = []) {
    if (!connId) return;
    const set = new Set();
    for (const raw of tables || []) {
      const s = String(raw || "").trim();
      if (s) set.add(s);
    }
    this.focusTablesByConn.set(connId, set);
    this.renderTreeBody();
  }

  addFocusTable(connId, schemaName, tableName) {
    if (!connId || !tableName) return;
    this.activeConnectionId = connId;
    this.expandedConns.add(connId);
    if (schemaName) {
      const skey = `${connId}::${schemaName}`;
      this.collapsedSchemas.delete(skey);
      this.expandedSchemas.add(skey);
    }
    const fq = schemaName ? `${schemaName}.${tableName}` : tableName;
    const set = this._getConnFocusSet(connId);
    set.add(fq);
    this.renderTreeBody();
    this.onFocusSelectionChange?.({
      connectionId: connId,
      schemaName: schemaName || "",
      focusTables: Array.from(set),
    });
  }

  clearFocusTables(connId = this.activeConnectionId) {
    if (!connId) return;
    const set = this._getConnFocusSet(connId);
    set.clear();
    this.renderTreeBody();
    this.onFocusSelectionChange?.({
      connectionId: connId,
      schemaName: "",
      focusTables: [],
    });
  }

  _resolveScope() {
    return resolveUndoScope(this.scopeAppId, this.scopeLabel);
  }

  async _copyWithToast(text, label) {
    try {
      const ok = await copyText(text);
      if (ok) Toast.success(`已复制${label}`);
    } catch (err) {
      Toast.error(err?.message || "复制失败");
    }
  }

  _openManageIgnored(cid) {
    if (!cid) return;
    if (typeof this.onManageIgnoredSchemas === "function") {
      this.onManageIgnoredSchemas({ connectionId: cid });
      return;
    }
    openIgnoredSchemasModal({
      connectionId: cid,
      scopeAppId: this.scopeAppId,
      scopeLabel: this.scopeLabel,
    });
  }

  async _invokeIgnoreSchema(conn, schemaName) {
    const cid = conn?.connection_id;
    if (!cid || !schemaName) return;
    const prevList = getConnectionIgnoredSchemas(cid);
    const undoTitle = `忽略 Schema「${schemaName}」`;

    if (typeof this.onIgnoreSchema === "function") {
      await this.onIgnoreSchema({ connectionId: cid, schemaName });
      const afterList = getConnectionIgnoredSchemas(cid);
      pushIgnoredSchemasUndo({
        connectionId: cid,
        prevList,
        nextList: afterList,
        title: undoTitle,
        scopeAppId: this.scopeAppId,
        scopeLabel: this.scopeLabel,
      });
      return;
    }

    const low = String(schemaName).trim().toLowerCase();
    const exists = prevList.some((s) => s.toLowerCase() === low);
    if (exists) return;
    const nextList = [...prevList, schemaName];
    try {
      const res = await persistIgnoredSchemas(cid, nextList);
      pushIgnoredSchemasUndo({
        connectionId: cid,
        prevList,
        nextList,
        title: undoTitle,
        scopeAppId: this.scopeAppId,
        scopeLabel: this.scopeLabel,
      });
      Toast.success(res?.message || `已忽略 Schema「${schemaName}」`);
    } catch (err) {
      Toast.error(err?.message || "忽略 Schema 失败");
    }
  }

  async _invokeIgnoreOtherSchemas(conn, keepSchemaName, otherSchemas) {
    const cid = conn?.connection_id;
    const others = (otherSchemas || []).map((s) => String(s || "").trim()).filter(Boolean);
    if (!cid || !others.length) return;
    const prevList = getConnectionIgnoredSchemas(cid);
    const undoTitle = `仅保留「${keepSchemaName}」（忽略其余 ${others.length} 个 Schema）`;

    if (typeof this.onIgnoreOtherSchemas === "function") {
      await this.onIgnoreOtherSchemas({
        connectionId: cid,
        keepSchemaName,
        otherSchemas: others,
      });
      const afterList = getConnectionIgnoredSchemas(cid);
      pushIgnoredSchemasUndo({
        connectionId: cid,
        prevList,
        nextList: afterList,
        title: undoTitle,
        scopeAppId: this.scopeAppId,
        scopeLabel: this.scopeLabel,
      });
      return;
    }

    if (typeof this.onIgnoreSchema === "function") {
      await this.onIgnoreSchema({
        connectionId: cid,
        schemaName: others,
        keepSchemaName,
        mode: "others",
      });
      const afterList = getConnectionIgnoredSchemas(cid);
      pushIgnoredSchemasUndo({
        connectionId: cid,
        prevList,
        nextList: afterList,
        title: undoTitle,
        scopeAppId: this.scopeAppId,
        scopeLabel: this.scopeLabel,
      });
      return;
    }

    const seenLow = new Set(prevList.map((s) => s.toLowerCase()));
    const nextList = [...prevList];
    for (const s of others) {
      const low = s.toLowerCase();
      if (!seenLow.has(low)) {
        seenLow.add(low);
        nextList.push(s);
      }
    }
    try {
      const res = await persistIgnoredSchemas(cid, nextList);
      pushIgnoredSchemasUndo({
        connectionId: cid,
        prevList,
        nextList,
        title: undoTitle,
        scopeAppId: this.scopeAppId,
        scopeLabel: this.scopeLabel,
      });
      Toast.success(res?.message || `已仅保留 Schema「${keepSchemaName}」`);
    } catch (err) {
      Toast.error(err?.message || "忽略其他 Schema 失败");
    }
  }

  _mergeContextMenuItems(builtInItems, ctx) {
    const items = [...(builtInItems || [])];
    if (typeof this.getContextMenuItems === "function") {
      try {
        const custom = this.getContextMenuItems(ctx);
        if (Array.isArray(custom) && custom.length > 0) {
          items.push({ type: "divider" }, ...custom);
        }
      } catch (_err) {
        // 忽略调用方自定义菜单构造异常，确保基础右键菜单可用
      }
    }
    return items;
  }

  _openNodeContextMenu(e, { title = "", anchorEl = null, ctx, builtInItems }) {
    e?.preventDefault?.();
    e?.stopPropagation?.();
    const items = this._mergeContextMenuItems(builtInItems, ctx);
    contextMenu.open({
      x: e?.clientX ?? 0,
      y: e?.clientY ?? 0,
      title,
      items,
      anchorEl,
    });
  }

  _openEmptyAreaContextMenu(e) {
    if (e?.defaultPrevented) return;
    const conns = store.state.connections || [];
    const activeConn =
      conns.find((c) => c.connection_id === this.activeConnectionId) || conns[0] || null;
    const cid = activeConn?.connection_id || "";
    const ignoredSchemas = cid ? getConnectionIgnoredSchemas(cid) : [];
    const hasFilter = Boolean(
      this.filterText || (this.filterInput && this.filterInput.value) || this.pasteState
    );

    const ctx = {
      type: "empty",
      nodeType: "empty",
      connectionId: cid,
      connection: activeConn,
      conn: activeConn,
      selectionMode: this.selectionMode,
      tree: this,
    };

    const builtInItems = [
      {
        label: "刷新当前数据源",
        icon: "refresh",
        disabled: !activeConn,
        onClick: () => activeConn && this._refreshConnection(activeConn),
      },
      {
        label: this.selectionMode === "multi" ? "粘贴表名批量勾选…" : "粘贴表名批量筛选…",
        icon: "clipboard",
        disabled: !activeConn,
        onClick: () => activeConn && this._triggerPasteFromMenu(cid),
      },
      {
        label: "清空筛选",
        icon: "trash",
        disabled: !hasFilter,
        onClick: () => this.clearSearch(),
      },
      ignoredSchemas.length > 0
        ? {
            label: `恢复已忽略 Schema (${ignoredSchemas.length})`,
            icon: "history",
            onClick: () => this._openManageIgnored(cid),
          }
        : null,
    ];

    this._openNodeContextMenu(e, {
      title: activeConn ? activeConn.name : "目录树",
      anchorEl: null,
      ctx,
      builtInItems,
    });
  }

  async _triggerPasteFromMenu(connId = this.activeConnectionId) {
    const cid = connId || this.activeConnectionId || store.state.connections[0]?.connection_id || "";
    if (!cid) {
      Toast.warn("请先添加数据源");
      return;
    }
    if (
      typeof navigator !== "undefined" &&
      navigator.clipboard &&
      typeof navigator.clipboard.readText === "function"
    ) {
      try {
        const clipText = await navigator.clipboard.readText();
        const parsed = parseTablePasteList(clipText);
        if (parsed.entries.length > 0) {
          await this.applyBatchPasteText(clipText, { connectionId: cid });
          return;
        }
      } catch (_err) {
        // 浏览器拒绝剪贴板读取权限时降级弹出粘贴对话框
      }
    }
    this._openPasteInputModal(cid);
  }

  _openPasteInputModal(connId) {
    const isMulti = this.selectionMode === "multi";
    const textarea = el("textarea", {
      className: "mac-input mono",
      rows: "8",
      placeholder: "从 Excel 直接粘贴单列表名、两列 schema + table，或逗号分隔的表名清单…",
      style: { width: "100%", resize: "vertical", minHeight: "150px", lineHeight: "1.5" },
      onKeydown: (e) => {
        if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
          e.preventDefault?.();
          submitPaste();
        }
      },
    });

    const submitPaste = () => {
      const val = String(textarea.value || "").trim();
      if (!val) {
        Toast.warn("请先粘贴表名清单");
        return;
      }
      Modal.close("confirm");
      this.applyBatchPasteText(val, { connectionId: connId });
    };

    const body = el(
      "div",
      { style: { display: "flex", flexDirection: "column", gap: "8px" } },
      el("div", {
        style: { fontSize: "12px", color: "var(--os-text-secondary)" },
        text: "自动识别表头、去重并跨 Schema 匹配；支持 schema.table 与引号包裹。",
      }),
      textarea
    );

    Modal.open({
      title: isMulti ? "粘贴表名批量勾选" : "粘贴表名批量筛选",
      width: "min(480px, 92vw)",
      body,
      footer: [
        el("button", {
          type: "button",
          className: "mac-btn",
          text: "取消",
          onClick: () => Modal.close("cancel"),
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: isMulti ? "匹配并勾选" : "匹配并筛选",
          onClick: submitPaste,
        }),
      ],
    });
    if (typeof setTimeout === "function") {
      setTimeout(() => textarea.focus?.(), 20);
    }
  }

  applyBatchPasteText(rawText, opts = {}) {
    const conns = store.state.connections || [];
    const cid = opts.connectionId || this.activeConnectionId || conns[0]?.connection_id || "";
    if (!cid) {
      Toast.warn("请先添加并选择数据源");
      return { ok: false, matched: [], unmatched: [], ambiguous: [], skippedHeaders: [] };
    }
    const cached = store.state.catalogTrees?.[cid];
    if (!cached || !(cached.tables || []).length) {
      const conn = conns.find((c) => c.connection_id === cid);
      return this._ensureConnCatalogLoaded(cid, conn?.name).then(() =>
        this._applyBatchPasteSync(rawText, cid, opts)
      );
    }
    return this._applyBatchPasteSync(rawText, cid, opts);
  }

  _applyBatchPasteSync(rawText, cid, opts = {}) {
    const parsed = parseTablePasteList(rawText);
    if (!parsed.entries.length) {
      Toast.warn("未识别到有效表名");
      return {
        ok: false,
        matched: [],
        unmatched: [],
        ambiguous: [],
        skippedHeaders: parsed.skippedHeaders,
      };
    }

    const conn = (store.state.connections || []).find((c) => c.connection_id === cid) || null;
    const tree = store.state.catalogTrees?.[cid] || { schemas: [], tables: [] };
    const ignoredSchemas = getConnectionIgnoredSchemas(cid);

    const schemaKeyByLow = new Map();
    for (const s of tree.schemas || []) {
      const sn = String(typeof s === "string" ? s : s.schema_name || "").trim();
      const snLow = sn.toLowerCase();
      if (sn && !schemaKeyByLow.has(snLow)) {
        schemaKeyByLow.set(snLow, sn);
      }
    }

    const normalizedTables = (tree.tables || []).map((t) => {
      const rawSn = String(t.schema_name || conn?.default_schema || "default").trim();
      const snLow = rawSn.toLowerCase();
      const canonSchema = schemaKeyByLow.get(snLow) || rawSn;
      const fqName = canonSchema ? `${canonSchema}.${t.table_name}` : t.table_name;
      const tKey = `${cid}::${canonSchema}::${t.table_name}`;
      return {
        ...t,
        _canonSchema: canonSchema,
        _fqName: fqName,
        _tKey: tKey,
      };
    });

    const { matched, unmatched, ambiguous } = matchPastedTables(parsed.entries, normalizedTables, {
      ignoredSchemas,
      getSchema: (t) => t._canonSchema,
      getTable: (t) => t.table_name,
      getKey: (t) => t._tKey,
    });

    const prevActive = this.activeConnectionId;
    this.activeConnectionId = cid;
    if (prevActive !== cid) {
      this.onActiveConnectionChange?.(cid);
    }

    this.expandedConns.add(cid);
    const matchedKeySet = new Set();
    for (const m of matched) {
      matchedKeySet.add(m.key);
      if (m.schema) {
        const skey = `${cid}::${m.schema}`;
        this.collapsedSchemas.delete(skey);
        this.expandedSchemas.add(skey);
      }
    }

    this.filterText = "";
    if (this.filterInput) {
      this.filterInput.value = "";
    }

    const isMulti = this.selectionMode === "multi";
    const newlyAddedFqNames = [];

    if (isMulti) {
      const focusSet = this._getConnFocusSet(cid);
      const prevFocus = new Set(focusSet);
      for (const m of matched) {
        const fq = m.item?._fqName || (m.schema ? `${m.schema}.${m.table}` : m.table);
        if (!prevFocus.has(fq)) {
          newlyAddedFqNames.push(fq);
        }
        focusSet.add(fq);
      }
      const nextFocus = new Set(focusSet);

      this.pasteState = {
        connectionId: cid,
        mode: "multi",
        rawText: String(rawText || ""),
        totalEntries: parsed.entries.length,
        skippedHeaders: parsed.skippedHeaders,
        matched,
        matchedKeySet,
        newlyAddedFqNames,
        unmatched,
        ambiguous,
        onlyShowHits: false,
      };

      this._renderPasteBar();
      this.renderTreeBody();

      this.onFocusSelectionChange?.({
        connectionId: cid,
        schemaName: matched[0]?.schema || "",
        focusTables: Array.from(focusSet),
      });

      if (newlyAddedFqNames.length > 0 && !opts.skipUndo) {
        const { scopeAppId, scopeLabel } = this._resolveScope();
        const details = newlyAddedFqNames.slice(0, UNDO_DETAIL_MAX_ITEMS).map((fq) => ({
          label: fq,
          before: "未勾选",
          after: "已勾选",
          tone: "accent",
        }));
        if (newlyAddedFqNames.length > UNDO_DETAIL_MAX_ITEMS) {
          details.push(`… 其余 ${newlyAddedFqNames.length - UNDO_DETAIL_MAX_ITEMS} 张表`);
        }

        undoHub?.push?.({
          scopeAppId,
          scopeLabel,
          title: `粘贴批量勾选 ${newlyAddedFqNames.length} 张表`,
          summary: `数据源：${conn?.name || cid}`,
          details,
          undo: async () => {
            this.focusTablesByConn.set(cid, new Set(prevFocus));
            if (this.pasteState?.connectionId === cid) {
              this.pasteState = null;
              this._renderPasteBar();
            }
            this.renderTreeBody();
            this.onFocusSelectionChange?.({
              connectionId: cid,
              schemaName: "",
              focusTables: Array.from(prevFocus),
            });
          },
          redo: async () => {
            this.focusTablesByConn.set(cid, new Set(nextFocus));
            this.renderTreeBody();
            this.onFocusSelectionChange?.({
              connectionId: cid,
              schemaName: matched[0]?.schema || "",
              focusTables: Array.from(nextFocus),
            });
          },
        });
      }

      if (matched.length > 0 && unmatched.length === 0) {
        Toast.success(
          newlyAddedFqNames.length === matched.length
            ? `已批量勾选 ${matched.length} 张表`
            : `已匹配 ${matched.length} 张表（新增勾选 ${newlyAddedFqNames.length} 张）`
        );
      } else if (matched.length > 0) {
        Toast.warn(`已勾选 ${matched.length} 张表，${unmatched.length} 项未命中`);
      } else {
        Toast.warn(`粘贴的 ${parsed.entries.length} 项均未命中`);
      }
    } else {
      this.pasteState = {
        connectionId: cid,
        mode: "single",
        rawText: String(rawText || ""),
        totalEntries: parsed.entries.length,
        skippedHeaders: parsed.skippedHeaders,
        matched,
        matchedKeySet,
        newlyAddedFqNames: [],
        unmatched,
        ambiguous,
        onlyShowHits: true,
      };
      this._renderPasteBar();
      this.renderTreeBody();

      if (matched.length > 0 && unmatched.length === 0) {
        Toast.success(`已匹配 ${matched.length} / ${parsed.entries.length} 张表`);
      } else if (matched.length > 0) {
        Toast.warn(`已匹配 ${matched.length} / ${parsed.entries.length} 张表，${unmatched.length} 项未命中`);
      } else {
        Toast.warn(`粘贴的 ${parsed.entries.length} 项均未命中`);
      }
    }

    return {
      ok: matched.length > 0,
      matched,
      unmatched,
      ambiguous,
      newlyAdded: newlyAddedFqNames,
      skippedHeaders: parsed.skippedHeaders,
    };
  }

  _renderPasteBar() {
    if (!this.pasteBarEl) return;
    const ps = this.pasteState;
    if (!ps) {
      this.pasteBarEl.hidden = true;
      clearEl(this.pasteBarEl);
      return;
    }

    this.pasteBarEl.hidden = false;
    const isMulti = ps.mode === "multi";
    const summaryText = isMulti
      ? `已勾选 ${ps.matched.length} 张表`
      : `已匹配 ${ps.matched.length} / ${ps.totalEntries} 张表`;

    const actionNodes = [];

    if (isMulti) {
      actionNodes.push(
        el("button", {
          type: "button",
          className: `tree-paste-chip ${ps.onlyShowHits ? "is-active" : ""}`.trim(),
          text: "仅看本次粘贴",
          title: "切换仅显示本次粘贴命中的表",
          onClick: () => {
            if (!this.pasteState) return;
            this.pasteState.onlyShowHits = !this.pasteState.onlyShowHits;
            this._renderPasteBar();
            this.renderTreeBody();
          },
        })
      );
    }

    if (ps.unmatched.length > 0) {
      actionNodes.push(
        el("button", {
          type: "button",
          className: "tree-paste-chip is-warn",
          text: `未命中 ${ps.unmatched.length}`,
          title: "查看未命中清单与处理选项",
          onClick: () => this._openPasteDetailsModal(),
        })
      );
    } else if (ps.ambiguous.length > 0) {
      actionNodes.push(
        el("button", {
          type: "button",
          className: "tree-paste-chip",
          text: `同名 ${ps.ambiguous.length}`,
          title: "查看跨多 Schema 命中的同名表",
          onClick: () => this._openPasteDetailsModal(),
        })
      );
    }

    if (isMulti && ps.newlyAddedFqNames.length > 0) {
      actionNodes.push(
        el("button", {
          type: "button",
          className: "tree-paste-chip",
          text: "撤销",
          title: "撤销本次批量勾选",
          onClick: () => {
            const { scopeAppId } = this._resolveScope();
            undoHub?.requestUndo?.(scopeAppId);
          },
        })
      );
    }

    if (!isMulti && ps.matched.length > 0) {
      actionNodes.push(
        el("button", {
          type: "button",
          className: "tree-paste-chip",
          text: "复制命中表名",
          title: "复制全部命中的 schema.table 清单",
          onClick: () => {
            const text = ps.matched
              .map((m) => m.item?._fqName || (m.schema ? `${m.schema}.${m.table}` : m.table))
              .join("\n");
            this._copyWithToast(text, ` ${ps.matched.length} 个表名`);
          },
        })
      );
    }

    actionNodes.push(
      el("button", {
        type: "button",
        className: "tree-paste-clear",
        text: isMulti ? "×" : "× 清除",
        title: isMulti ? "关闭本次粘贴提示" : "清除粘贴筛选",
        "aria-label": isMulti ? "关闭本次粘贴提示" : "清除粘贴筛选",
        onClick: () => {
          this.pasteState = null;
          this._renderPasteBar();
          this.renderTreeBody();
        },
      })
    );

    clearEl(
      this.pasteBarEl,
      el("div", { className: "tree-paste-summary", text: summaryText }),
      el("div", { className: "tree-paste-actions" }, actionNodes)
    );
  }

  _openPasteDetailsModal() {
    const ps = this.pasteState;
    if (!ps) return;
    const cid = ps.connectionId;
    const unmatched = ps.unmatched || [];
    const ambiguous = ps.ambiguous || [];
    const ignoredToRestore = Array.from(
      new Set(
        unmatched
          .filter((u) => u.reason === "in_ignored_schema" && u.ignoredSchema)
          .map((u) => String(u.ignoredSchema).trim())
      )
    );

    const sections = [];

    if (unmatched.length > 0) {
      const list = el(
        "div",
        {
          style: {
            border: "1px solid var(--os-border)",
            borderRadius: "10px",
            maxHeight: "260px",
            overflowY: "auto",
            background: "var(--os-subtle-bg)",
          },
        },
        unmatched.map((item, idx) =>
          el(
            "div",
            {
              style: {
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: "8px",
                padding: "7px 10px",
                borderTop: idx > 0 ? "0.5px solid var(--os-border)" : "none",
              },
            },
            el("span", {
              className: "mono",
              style: { fontSize: "12px", wordBreak: "break-all" },
              text: item.raw,
            }),
            item.reason === "in_ignored_schema"
              ? badge(`已忽略: ${item.ignoredSchema}`, "warn")
              : badge("未找到", "neutral")
          )
        )
      );
      sections.push(
        el(
          "div",
          { style: { display: "flex", flexDirection: "column", gap: "6px" } },
          el("div", {
            style: { fontSize: "12px", color: "var(--os-text-secondary)" },
            text: `未命中 ${unmatched.length} 项${
              ignoredToRestore.length ? `（其中 ${ignoredToRestore.length} 个位于已忽略 Schema）` : ""
            }`,
          }),
          list
        )
      );
    }

    if (ambiguous.length > 0) {
      const ambList = el(
        "div",
        {
          style: {
            border: "1px solid var(--os-border)",
            borderRadius: "10px",
            maxHeight: "160px",
            overflowY: "auto",
            background: "var(--os-subtle-bg)",
          },
        },
        ambiguous.map((a, idx) =>
          el(
            "div",
            {
              style: {
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: "8px",
                padding: "7px 10px",
                borderTop: idx > 0 ? "0.5px solid var(--os-border)" : "none",
              },
            },
            el("span", { className: "mono", style: { fontSize: "12px" }, text: a.table }),
            el("span", {
              style: { fontSize: "11.5px", color: "var(--os-text-secondary)" },
              text: `命中 ${(a.matches || []).map((m) => m.schema).filter(Boolean).join("、")}`,
            })
          )
        )
      );
      sections.push(
        el(
          "div",
          { style: { display: "flex", flexDirection: "column", gap: "6px" } },
          el("div", {
            style: { fontSize: "12px", color: "var(--os-text-secondary)" },
            text: `同名跨 Schema 命中 ${ambiguous.length} 项（已全部纳入，可按 schema.table 精确粘贴）`,
          }),
          ambList
        )
      );
    }

    const footer = [];
    if (unmatched.length > 0) {
      footer.push(
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-ghost",
          text: "复制未命中清单",
          onClick: () =>
            this._copyWithToast(
              unmatched.map((u) => u.raw).join("\n"),
              ` ${unmatched.length} 项未命中清单`
            ),
        })
      );
    }
    if (ignoredToRestore.length > 0) {
      footer.push(
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: "恢复对应 Schema 并重新匹配",
          onClick: async () => {
            const rawText = ps.rawText;
            const prevList = getConnectionIgnoredSchemas(cid);
            const restoreLow = new Set(ignoredToRestore.map((s) => s.toLowerCase()));
            const nextList = prevList.filter((s) => !restoreLow.has(s.toLowerCase()));
            Modal.close("restore");
            try {
              await persistIgnoredSchemas(cid, nextList);
              pushIgnoredSchemasUndo({
                connectionId: cid,
                prevList,
                nextList,
                title: `恢复已忽略 Schema（${ignoredToRestore.join("、")}）`,
                scopeAppId: this.scopeAppId,
                scopeLabel: this.scopeLabel,
              });
              for (const sch of ignoredToRestore) {
                try {
                  const refreshed = await platformApi.refreshMetadataTree(cid, sch);
                  if (!this._destroyed && refreshed) {
                    store.updateCatalogTree(cid, refreshed);
                  }
                } catch (_err) {
                  // 单模式刷新失败不阻断重新匹配
                }
              }
              if (!this._destroyed) {
                await this.applyBatchPasteText(rawText, { connectionId: cid });
              }
            } catch (err) {
              Toast.error(err?.message || "恢复已忽略 Schema 失败");
            }
          },
        })
      );
    }
    footer.push(
      el("button", {
        type: "button",
        className: ignoredToRestore.length ? "mac-btn" : "mac-btn mac-btn-primary",
        text: "关闭",
        onClick: () => Modal.close("close"),
      })
    );

    Modal.open({
      title: unmatched.length > 0 ? "粘贴未命中明细" : "同名跨模式命中明细",
      width: "min(500px, 92vw)",
      body: el("div", { style: { display: "flex", flexDirection: "column", gap: "12px" } }, sections),
      footer,
    });
  }

  async _ensureConnCatalogLoaded(cid, connName = "") {
    const cached = store.state.catalogTrees[cid];
    if (!cached || !(cached.tables || []).length) {
      try {
        const res = await platformApi.getMetadataTree(cid, true);
        store.updateCatalogTree(cid, res);
      } catch (err) {
        if (connName) {
          Toast.warn(`${connName}: ${err.message}`);
        }
      }
    }
  }

  async _toggleConnection(conn) {
    const cid = conn.connection_id;
    const prevActive = this.activeConnectionId;
    this.activeConnectionId = cid;
    if (prevActive !== cid) {
      this.onActiveConnectionChange?.(cid);
    }
    if (this.expandedConns.has(cid)) {
      this.expandedConns.delete(cid);
      this.renderTreeBody();
      return;
    }
    this.expandedConns.add(cid);
    await this._ensureConnCatalogLoaded(cid, conn.name);
    this.renderTreeBody();
  }

  _invalidateConnectionColumnsCache(connId) {
    if (!connId || !this.tableColumnsCache) return;
    const prefix = `${connId}::`;
    for (const k of [...this.tableColumnsCache.keys()]) {
      if (k.startsWith(prefix)) {
        this.tableColumnsCache.delete(k);
      }
    }
  }

  async _refreshExpandedTablesForConnection(conn, catalogRes) {
    const cid = conn?.connection_id;
    if (!cid || !this.expandedTables?.size) return;
    const prefix = `${cid}::`;
    const expandedKeys = [...this.expandedTables].filter((k) => k.startsWith(prefix));
    if (!expandedKeys.length) return;

    let liveTablesSet = null;
    if (Array.isArray(catalogRes?.tables)) {
      const defSch = String(conn.default_schema || "default").toLowerCase();
      liveTablesSet = new Set(
        catalogRes.tables.map((t) => {
          const sn = String(t.schema_name || defSch).toLowerCase();
          const tn = String(t.table_name || "").toLowerCase();
          return `${sn}::${tn}`;
        })
      );
    }

    for (const key of expandedKeys) {
      const rest = key.slice(prefix.length);
      const sepIdx = rest.indexOf("::");
      if (sepIdx < 0) {
        this.expandedTables.delete(key);
        continue;
      }
      const schemaName = rest.slice(0, sepIdx);
      const tableName = rest.slice(sepIdx + 2);
      if (!tableName) {
        this.expandedTables.delete(key);
        continue;
      }
      if (liveTablesSet) {
        const liveKey = `${String(schemaName || conn.default_schema || "default").toLowerCase()}::${tableName.toLowerCase()}`;
        if (!liveTablesSet.has(liveKey)) {
          this.expandedTables.delete(key);
          continue;
        }
      }
      try {
        const detail = await platformApi.getTableDetail(cid, schemaName, tableName, true);
        if (this._destroyed) return;
        if (detail?.table?.exists === false) {
          this.expandedTables.delete(key);
          continue;
        }
        const distSet = new Set(
          (detail?.table?.distribute_keys || []).map((k) => String(k).toLowerCase())
        );
        const partSet = new Set(
          (detail?.table?.partition_keys || []).map((k) => String(k).toLowerCase())
        );
        const cols = (detail?.table?.columns || []).map((c) => ({
          ...c,
          is_distribute_key: distSet.has(String(c.column_name || "").toLowerCase()),
          is_partition_key: partSet.has(String(c.column_name || "").toLowerCase()),
        }));
        this.tableColumnsCache.set(key, cols);
      } catch (_err) {
        this.expandedTables.delete(key);
      }
    }
  }

  async _refreshConnection(conn, ev) {
    ev?.stopPropagation?.();
    const cid = conn.connection_id;
    try {
      const res = await this.activityBar.track(
        `刷新 ${conn.name} 目录`,
        async ({ taskId, signal }) => {
          const data = await platformApi.refreshMetadataTree(cid, null, {
            taskId,
            signal,
          });
          if (signal?.aborted) throw makeAbortError();
          return data;
        },
        { prefix: "tree_ref", cancellable: true, exclusive: false }
      );
      if (this._destroyed) return;
      this.expandedConns.add(cid);
      this._invalidateConnectionColumnsCache(cid);
      await this._refreshExpandedTablesForConnection(conn, res);
      if (this._destroyed) return;
      store.updateCatalogTree(cid, res);
      if (typeof this.onRefreshConnection === "function") {
        await this.onRefreshConnection({
          connectionId: cid,
          connection: conn,
          catalog: res,
        });
      }
      if (this._destroyed) return;
      Toast.success(res.message || "元数据已刷新");
    } catch (err) {
      if (isAbortError(err)) return;
      Toast.error(err.message);
    }
  }

  async _refreshSchema(conn, schemaName, ev) {
    ev?.stopPropagation?.();
    const cid = conn.connection_id;
    const skey = `${cid}::${schemaName}`;
    try {
      const res = await this.activityBar.track(
        `刷新 ${schemaName} 目录`,
        async ({ taskId, signal }) => {
          const data = await platformApi.refreshMetadataTree(cid, schemaName, {
            taskId,
            signal,
          });
          if (signal?.aborted) throw makeAbortError();
          return data;
        },
        { prefix: "tree_sch_ref", cancellable: true, exclusive: false }
      );
      if (this._destroyed) return;
      this.expandedConns.add(cid);
      this.collapsedSchemas.delete(skey);
      this.expandedSchemas.add(skey);
      this._invalidateConnectionColumnsCache(cid);
      await this._refreshExpandedTablesForConnection(conn, res);
      if (this._destroyed) return;
      store.updateCatalogTree(cid, res);
      if (typeof this.onRefreshConnection === "function") {
        await this.onRefreshConnection({
          connectionId: cid,
          connection: conn,
          schemaName,
          catalog: res,
        });
      }
      if (typeof this.onRefreshSchema === "function") {
        await this.onRefreshSchema(cid, schemaName);
      }
      if (this._destroyed) return;
      Toast.success(res.message || `已刷新 Schema「${schemaName}」目录`);
    } catch (err) {
      if (isAbortError(err)) return;
      Toast.error(err.message);
    }
  }

  async _refreshTableStructure(connId, schemaName, tableName) {
    const key = `${connId}::${schemaName}::${tableName}`;
    try {
      const res = await this.activityBar.track(
        `刷新 ${tableName} 表结构`,
        async ({ taskId, signal }) => {
          const data = await platformApi.getTableDetail(connId, schemaName, tableName, true, {
            taskId,
            signal,
          });
          if (signal?.aborted) throw makeAbortError();
          return data;
        },
        { prefix: "tree_tbl_ref", cancellable: true, exclusive: false }
      );
      if (this._destroyed) return;
      const distSet = new Set(
        (res.table?.distribute_keys || []).map((k) => String(k).toLowerCase())
      );
      const partSet = new Set(
        (res.table?.partition_keys || []).map((k) => String(k).toLowerCase())
      );
      const cols = (res.table?.columns || []).map((c) => ({
        ...c,
        is_distribute_key: distSet.has(String(c.column_name || "").toLowerCase()),
        is_partition_key: partSet.has(String(c.column_name || "").toLowerCase()),
      }));
      this.tableColumnsCache.set(key, cols);
      this.expandedTables.add(key);
      this.renderTreeBody();
      if (typeof this.onRefreshTable === "function") {
        await this.onRefreshTable(connId, schemaName, tableName);
      }
      if (!this._destroyed) {
        Toast.success(`已刷新「${tableName}」表结构（${cols.length} 列）`);
      }
    } catch (err) {
      if (isAbortError(err)) return;
      Toast.error(err.message || "刷新表结构失败");
    }
  }

  async _toggleTableColumns(connId, schemaName, tableName, ev) {
    ev?.stopPropagation?.();
    const key = `${connId}::${schemaName}::${tableName}`;
    if (this.expandedTables.has(key)) {
      this.expandedTables.delete(key);
      this.renderTreeBody();
      return;
    }
    this.expandedTables.add(key);
    if (!this.tableColumnsCache.has(key)) {
      try {
        const res = await this.activityBar.track(
          `读取 ${tableName} 列结构`,
          async ({ taskId, signal }) => {
            const data = await platformApi.getTableDetail(
              connId,
              schemaName,
              tableName,
              false,
              { taskId, signal }
            );
            if (signal?.aborted) throw makeAbortError();
            return data;
          },
          { prefix: "tree_col", cancellable: true, exclusive: false }
        );
        if (this._destroyed) return;
        const distSet = new Set(
          (res.table?.distribute_keys || []).map((k) => String(k).toLowerCase())
        );
        const partSet = new Set(
          (res.table?.partition_keys || []).map((k) => String(k).toLowerCase())
        );
        const cols = (res.table?.columns || []).map((c) => ({
          ...c,
          is_distribute_key: distSet.has(String(c.column_name || "").toLowerCase()),
          is_partition_key: partSet.has(String(c.column_name || "").toLowerCase()),
        }));
        this.tableColumnsCache.set(key, cols);
      } catch (err) {
        this.expandedTables.delete(key);
        if (!isAbortError(err)) {
          Toast.error(err.message);
        }
      }
    }
    if (!this._destroyed) {
      this.renderTreeBody();
    }
  }

  _toggleSingleTableFocus(connId, schemaName, tableName) {
    const prevActive = this.activeConnectionId;
    this.activeConnectionId = connId;
    if (prevActive !== connId) {
      this.onActiveConnectionChange?.(connId);
    }
    const set = this._getConnFocusSet(connId);
    const fq = schemaName ? `${schemaName}.${tableName}` : tableName;
    if (set.has(fq)) {
      set.delete(fq);
    } else {
      set.add(fq);
    }
    this.renderTreeBody();
    this.onFocusSelectionChange?.({
      connectionId: connId,
      schemaName: schemaName || "",
      focusTables: Array.from(set),
    });
  }

  _selectOnlyTableFocus(connId, schemaName, tableName) {
    const prevActive = this.activeConnectionId;
    this.activeConnectionId = connId;
    if (prevActive !== connId) {
      this.onActiveConnectionChange?.(connId);
    }
    const set = this._getConnFocusSet(connId);
    const prevFocus = new Set(set);
    const fq = schemaName ? `${schemaName}.${tableName}` : tableName;
    if (prevFocus.size === 1 && prevFocus.has(fq)) return;

    const nextFocus = new Set([fq]);
    this.focusTablesByConn.set(connId, new Set(nextFocus));
    this.renderTreeBody();
    this.onFocusSelectionChange?.({
      connectionId: connId,
      schemaName: schemaName || "",
      focusTables: [fq],
    });

    const conn = (store.state.connections || []).find((c) => c.connection_id === connId);
    const { scopeAppId, scopeLabel } = this._resolveScope();
    const removed = Array.from(prevFocus).filter((x) => x !== fq);
    const details = [
      { label: fq, before: prevFocus.has(fq) ? "已勾选" : "未勾选", after: "仅勾选", tone: "accent" },
      ...removed.slice(0, UNDO_DETAIL_MAX_ITEMS - 1).map((x) => ({
        label: x,
        before: "已勾选",
        after: "未勾选",
        tone: "warn",
      })),
    ];
    if (removed.length > UNDO_DETAIL_MAX_ITEMS - 1) {
      details.push(`… 其余 ${removed.length - (UNDO_DETAIL_MAX_ITEMS - 1)} 张表`);
    }

    undoHub?.push?.({
      scopeAppId,
      scopeLabel,
      title: `仅勾选「${tableName}」`,
      summary: `数据源：${conn?.name || connId}`,
      details,
      undo: async () => {
        this.focusTablesByConn.set(connId, new Set(prevFocus));
        this.renderTreeBody();
        this.onFocusSelectionChange?.({
          connectionId: connId,
          schemaName: "",
          focusTables: Array.from(prevFocus),
        });
      },
      redo: async () => {
        this.focusTablesByConn.set(connId, new Set(nextFocus));
        this.renderTreeBody();
        this.onFocusSelectionChange?.({
          connectionId: connId,
          schemaName: schemaName || "",
          focusTables: [fq],
        });
      },
    });
  }

  _toggleSchemaFocus(connId, schemaName, schemaTables, shouldCheck) {
    const prevActive = this.activeConnectionId;
    this.activeConnectionId = connId;
    if (prevActive !== connId) {
      this.onActiveConnectionChange?.(connId);
    }
    const set = this._getConnFocusSet(connId);
    const prevFocus = new Set(set);
    const changedFqNames = [];

    for (const tbl of schemaTables || []) {
      const fq = schemaName ? `${schemaName}.${tbl.table_name}` : tbl.table_name;
      if (shouldCheck) {
        if (!set.has(fq)) changedFqNames.push(fq);
        set.add(fq);
      } else {
        if (set.has(fq)) changedFqNames.push(fq);
        set.delete(fq);
      }
    }

    const nextFocus = new Set(set);
    this.renderTreeBody();
    this.onFocusSelectionChange?.({
      connectionId: connId,
      schemaName: schemaName || "",
      focusTables: Array.from(set),
    });

    if (changedFqNames.length > 0) {
      const conn = (store.state.connections || []).find((c) => c.connection_id === connId);
      const { scopeAppId, scopeLabel } = this._resolveScope();
      const details = changedFqNames.slice(0, UNDO_DETAIL_MAX_ITEMS).map((fq) => ({
        label: fq,
        before: shouldCheck ? "未勾选" : "已勾选",
        after: shouldCheck ? "已勾选" : "未勾选",
        tone: shouldCheck ? "accent" : "warn",
      }));
      if (changedFqNames.length > UNDO_DETAIL_MAX_ITEMS) {
        details.push(`… 其余 ${changedFqNames.length - UNDO_DETAIL_MAX_ITEMS} 张表`);
      }

      undoHub?.push?.({
        scopeAppId,
        scopeLabel,
        title: shouldCheck
          ? `全选「${schemaName}」（${changedFqNames.length} 张表）`
          : `取消全选「${schemaName}」（${changedFqNames.length} 张表）`,
        summary: `数据源：${conn?.name || connId}`,
        details,
        undo: async () => {
          this.focusTablesByConn.set(connId, new Set(prevFocus));
          this.renderTreeBody();
          this.onFocusSelectionChange?.({
            connectionId: connId,
            schemaName: schemaName || "",
            focusTables: Array.from(prevFocus),
          });
        },
        redo: async () => {
          this.focusTablesByConn.set(connId, new Set(nextFocus));
          this.renderTreeBody();
          this.onFocusSelectionChange?.({
            connectionId: connId,
            schemaName: schemaName || "",
            focusTables: Array.from(nextFocus),
          });
        },
      });
    }
  }

  _openTablePreview(connId, schemaName, tableName, objectType) {
    const key = `${connId}::${schemaName}::${tableName}`;
    this.activeConnectionId = connId;
    this.selectedTableKey = key;
    this.selectedSchemaKey = schemaName ? `${connId}::${schemaName}` : "";
    if (this.treeBody && typeof this.treeBody.querySelectorAll === "function") {
      const nodes = this.treeBody.querySelectorAll("[data-table-key]");
      let matched = false;
      for (const n of nodes) {
        const isSel = n.dataset?.tableKey === key;
        n.classList.toggle("is-selected", isSel);
        if (isSel) matched = true;
      }
      const schemaNodes = this.treeBody.querySelectorAll("[data-schema-key]");
      for (const sn of schemaNodes) {
        sn.classList.toggle("is-schema-active", sn.dataset?.schemaKey === this.selectedSchemaKey);
      }
      if (!matched) {
        this.renderTreeBody();
      }
    } else {
      this.renderTreeBody();
    }
    if (typeof this.onPreviewTable === "function") {
      this.onPreviewTable({
        connectionId: connId,
        schemaName,
        tableName,
        objectType: objectType || "TABLE",
      });
      return;
    }
    store.openApp("explorer", {
      action: "preview_table",
      connectionId: connId,
      schemaName,
      tableName,
      objectType: objectType || "TABLE",
    });
  }

  renderTreeBody() {
    const prevScrollTop = this.treeBody?.scrollTop || 0;
    const conns = store.state.connections || [];
    if (!conns.length) {
      clearEl(
        this.treeBody,
        el(
          "div",
          { className: "grid-empty", style: { padding: "24px 12px" } },
          el("div", { text: "暂无连接" }),
          el("button", {
            type: "button",
            className: "mac-btn mac-btn-sm",
            style: { marginTop: "8px" },
            text: "添加数据库",
            onClick: () => store.openApp("settings", { section: "connections", createNew: true }),
          })
        )
      );
      return;
    }

    if (conns.length === 1 && !this._autoOpenedFirst) {
      this._autoOpenedFirst = true;
      this.expandedConns.add(conns[0].connection_id);
      this._ensureConnCatalogLoaded(conns[0].connection_id);
    }

    const isMulti = this.selectionMode === "multi";

    const cards = conns.map((conn) => {
      const cid = conn.connection_id;
      const isExpanded = this.expandedConns.has(cid);
      const isActiveConn = this.activeConnectionId === cid;
      const focusSet = this._getConnFocusSet(cid);
      const tree = store.state.catalogTrees[cid] || { schemas: [], tables: [] };
      const ignoredSchemas = Array.isArray(conn.ignored_schemas)
        ? conn.ignored_schemas
        : Array.isArray(tree.ignored_schemas)
        ? tree.ignored_schemas
        : [];
      const activePaste =
        this.pasteState && this.pasteState.connectionId === cid ? this.pasteState : null;
      const pasteFilterActive = Boolean(
        activePaste && (activePaste.mode === "single" || activePaste.onlyShowHits)
      );

      const connRow = el(
        "div",
        {
          className: `tree-node-row ${isMulti && isActiveConn ? "is-conn-active" : ""}`.trim(),
          role: "treeitem",
          "aria-expanded": String(isExpanded),
          onClick: () => this._toggleConnection(conn),
          onContextmenu: (e) => {
            this._openNodeContextMenu(e, {
              title: conn.name,
              anchorEl: connRow,
              ctx: {
                type: "connection",
                nodeType: "connection",
                connectionId: cid,
                connection: conn,
                conn,
                ignoredSchemas,
                selectionMode: this.selectionMode,
                tree: this,
              },
              builtInItems: [
                {
                  label: "刷新全部元数据",
                  icon: "refresh",
                  onClick: () => this._refreshConnection(conn),
                },
                {
                  label: isExpanded ? "折叠连接" : "展开连接",
                  icon: "folder",
                  onClick: () => this._toggleConnection(conn),
                },
                {
                  label: isMulti ? "粘贴表名批量勾选…" : "粘贴表名批量筛选…",
                  icon: "clipboard",
                  onClick: () => this._triggerPasteFromMenu(cid),
                },
                {
                  label:
                    ignoredSchemas.length > 0
                      ? `管理已忽略 Schema (${ignoredSchemas.length})`
                      : "管理已忽略 Schema",
                  icon: "shield",
                  onClick: () => this._openManageIgnored(cid),
                },
                { type: "divider" },
                {
                  label: "复制连接名",
                  icon: "copy",
                  onClick: () => this._copyWithToast(conn.name, "连接名"),
                },
              ],
            });
          },
        },
        el("span", { text: isExpanded ? "▾" : "▸", style: { width: "10px", color: "var(--os-muted)" } }),
        el("span", { className: "dot dot-success" }),
        el("span", {
          className: "tree-node-title",
          style: { fontWeight: "600" },
          text: conn.name,
          title: `${conn.name} (${conn.db_type})`,
        }),
        isMulti && focusSet.size > 0
          ? badge(String(focusSet.size), "info")
          : typeof this.renderConnectionBadge === "function"
          ? this.renderConnectionBadge(conn)
          : el("span", { style: { fontSize: "10.5px", color: "var(--os-muted)" }, text: conn.db_type }),
        el("button", {
          type: "button",
          className: "btn btn-xs btn-ghost",
          text: "↻",
          title: "刷新元数据",
          onClick: (e) => this._refreshConnection(conn, e),
        })
      );

      const childrenNodes = [];
      if (isExpanded) {
        const ignoredSet = new Set(ignoredSchemas.map((s) => String(s || "").trim().toLowerCase()));

        const tables = tree.tables || [];
        const bySchema = new Map();
        const schemaKeyByLow = new Map();
        for (const s of tree.schemas || []) {
          const sn = String(typeof s === "string" ? s : s.schema_name || "").trim();
          const snLow = sn.toLowerCase();
          if (sn && !ignoredSet.has(snLow) && !schemaKeyByLow.has(snLow)) {
            schemaKeyByLow.set(snLow, sn);
            bySchema.set(sn, []);
          }
        }
        for (const t of tables) {
          const rawSn = String(t.schema_name || conn.default_schema || "default").trim();
          const snLow = rawSn.toLowerCase();
          if (!rawSn || ignoredSet.has(snLow)) continue;
          let sn = schemaKeyByLow.get(snLow);
          if (!sn) {
            sn = rawSn;
            schemaKeyByLow.set(snLow, sn);
            bySchema.set(sn, []);
          }
          const tKey = `${cid}::${sn}::${t.table_name}`;
          if (pasteFilterActive && !activePaste.matchedKeySet.has(tKey)) {
            continue;
          }
          if (
            !this.filterText ||
            snLow.includes(this.filterText) ||
            (t.table_name || "").toLowerCase().includes(this.filterText) ||
            (t.table_comment || "").toLowerCase().includes(this.filterText)
          ) {
            bySchema.get(sn).push(t);
          }
        }

        if (bySchema.size === 0) {
          childrenNodes.push(
            el("div", {
              style: { padding: "6px 12px", fontSize: "11.5px", color: "var(--os-muted)" },
              text:
                ignoredSchemas.length > 0
                  ? `暂无可见 Schema（已忽略 ${ignoredSchemas.length} 个）`
                  : "点击 ↻ 采集库表",
            })
          );
        }

        const allVisibleSchemaNames = Array.from(bySchema.keys());
        const hasIgnoreAction =
          typeof this.onIgnoreSchema === "function" ||
          typeof this.onIgnoreOtherSchemas === "function";

        let renderedSchemaCount = 0;

        for (const [schemaName, schemaTables] of bySchema.entries()) {
          if ((this.filterText || pasteFilterActive) && schemaTables.length === 0) continue;
          renderedSchemaCount += 1;
          const skey = `${cid}::${schemaName}`;
          const otherSchemas = allVisibleSchemaNames.filter(
            (sn) => String(sn || "").trim().toLowerCase() !== String(schemaName || "").trim().toLowerCase()
          );
          const schemaExpanded =
            Boolean(this.filterText) ||
            pasteFilterActive ||
            this.expandedSchemas.has(skey) ||
            (bySchema.size === 1 && !this.collapsedSchemas.has(skey));

          let checkedInSchema = 0;
          if (isMulti && schemaTables.length > 0) {
            for (const tbl of schemaTables) {
              const fq = schemaName ? `${schemaName}.${tbl.table_name}` : tbl.table_name;
              if (focusSet.has(fq)) checkedInSchema += 1;
            }
          }
          const allSchemaChecked = schemaTables.length > 0 && checkedInSchema === schemaTables.length;
          const someSchemaChecked = checkedInSchema > 0 && checkedInSchema < schemaTables.length;

          const toggleSchemaExpand = () => {
            this.activeConnectionId = cid;
            this.selectedSchemaKey = skey;
            if (schemaExpanded) {
              this.expandedSchemas.delete(skey);
              this.collapsedSchemas.add(skey);
            } else {
              this.collapsedSchemas.delete(skey);
              this.expandedSchemas.add(skey);
            }
            this.renderTreeBody();
            this.onSelectSchema?.({ connectionId: cid, schemaName });
          };

          const isSchemaSelected = !isMulti && this.selectedSchemaKey === skey;
          const schemaRow = el(
            "div",
            {
              className: `tree-node-row ${isSchemaSelected ? "is-schema-active" : ""}`.trim(),
              role: "treeitem",
              "aria-expanded": String(schemaExpanded),
              dataset: { schemaKey: skey },
              onClick: toggleSchemaExpand,
              onContextmenu: (e) => {
                this._openNodeContextMenu(e, {
                  title: schemaName,
                  anchorEl: schemaRow,
                  ctx: {
                    type: "schema",
                    nodeType: "schema",
                    connectionId: cid,
                    connection: conn,
                    conn,
                    schemaName,
                    tables: schemaTables,
                    otherSchemas,
                    ignoredSchemas,
                    selectionMode: this.selectionMode,
                    tree: this,
                  },
                  builtInItems: [
                    {
                      label: "刷新当前 Schema",
                      icon: "refresh",
                      onClick: () => this._refreshSchema(conn, schemaName),
                    },
                    {
                      label: schemaExpanded ? "折叠 Schema" : "展开 Schema",
                      icon: "folder",
                      onClick: toggleSchemaExpand,
                    },
                    isMulti && schemaTables.length > 0 && !allSchemaChecked
                      ? {
                          label: `全选本 Schema 下所有表 (${schemaTables.length})`,
                          icon: "check",
                          onClick: () => this._toggleSchemaFocus(cid, schemaName, schemaTables, true),
                        }
                      : null,
                    isMulti && checkedInSchema > 0
                      ? {
                          label: `取消全选本 Schema (${checkedInSchema})`,
                          icon: "unlink",
                          onClick: () => this._toggleSchemaFocus(cid, schemaName, schemaTables, false),
                        }
                      : null,
                    {
                      label: "复制 Schema 名",
                      icon: "copy",
                      onClick: () => this._copyWithToast(schemaName, " Schema 名"),
                    },
                    { type: "divider" },
                    {
                      label: "忽略此 Schema",
                      icon: "stop",
                      tone: "danger",
                      onClick: () => this._invokeIgnoreSchema(conn, schemaName),
                    },
                    {
                      label: "仅保留此 Schema（忽略其他）",
                      icon: "layers",
                      tone: "danger",
                      disabled: otherSchemas.length === 0,
                      onClick: () => this._invokeIgnoreOtherSchemas(conn, schemaName, otherSchemas),
                    },
                    ignoredSchemas.length > 0
                      ? {
                          label: `恢复已忽略 Schema (${ignoredSchemas.length})`,
                          icon: "history",
                          onClick: () => this._openManageIgnored(cid),
                        }
                      : null,
                  ],
                });
              },
            },
            el("span", {
              text: schemaExpanded ? "▾" : "▸",
              style: { width: "10px", color: "var(--os-muted)" },
            }),
            isMulti && schemaTables.length > 0
              ? el("input", {
                  type: "checkbox",
                  className: "tree-focus-check",
                  checked: allSchemaChecked,
                  indeterminate: someSchemaChecked,
                  "aria-label": `勾选 ${schemaName} 下全部表`,
                  title: "勾选/取消此 Schema 下所有表作为探查焦点",
                  onClick: (e) => e.stopPropagation(),
                  onChange: (e) =>
                    this._toggleSchemaFocus(cid, schemaName, schemaTables, e.target.checked),
                })
              : null,
            svgIcon("folder", 13),
            el("span", { className: "tree-node-title", text: schemaName }),
            el(
              "span",
              { className: "tree-schema-actions" },
              el("button", {
                type: "button",
                className: "tree-schema-ignore-btn btn btn-xs btn-ghost",
                dataset: { refreshSchema: schemaName, connectionId: cid },
                title: `仅刷新 Schema「${schemaName}」的库表清单`,
                "aria-label": `刷新 Schema ${schemaName}`,
                text: "↻",
                onClick: (e) => this._refreshSchema(conn, schemaName, e),
              }),
              hasIgnoreAction && typeof this.onIgnoreSchema === "function"
                ? el("button", {
                    type: "button",
                    className: "tree-schema-ignore-btn btn btn-xs btn-ghost",
                    dataset: { ignoreSchema: schemaName, connectionId: cid },
                    title: `忽略 Schema「${schemaName}」（从目录树与落标范围中隐藏，随工作区保存导出）`,
                    "aria-label": `忽略 Schema ${schemaName}`,
                    text: "忽略",
                    onClick: (e) => {
                      e.stopPropagation();
                      this._invokeIgnoreSchema(conn, schemaName);
                    },
                  })
                : null,
              hasIgnoreAction && otherSchemas.length > 0
                ? el("button", {
                    type: "button",
                    className:
                      "tree-schema-ignore-btn tree-schema-ignore-other-btn btn btn-xs btn-ghost",
                    dataset: { ignoreOtherSchema: schemaName, connectionId: cid },
                    title: `仅保留 Schema「${schemaName}」，忽略其余 ${otherSchemas.length} 个 Schema（随工作区保存导出）`,
                    "aria-label": `仅保留 Schema ${schemaName}，忽略其他 Schema`,
                    text: "忽略其他",
                    onClick: (e) => {
                      e.stopPropagation();
                      this._invokeIgnoreOtherSchemas(conn, schemaName, otherSchemas);
                    },
                  })
                : null
            ),
            el("span", {
              style: { fontSize: "10.5px", color: "var(--os-muted)", fontVariantNumeric: "tabular-nums" },
              text: String(schemaTables.length),
            })
          );

          const tableListNodes = [];
          if (schemaExpanded) {
            const visibleLimit = this.schemaRenderLimits.get(skey) || TREE_SCHEMA_INITIAL_LIMIT;
            let visibleTables;
            if (pasteFilterActive) {
              visibleTables = schemaTables;
            } else if (Number.isFinite(visibleLimit) && schemaTables.length > visibleLimit) {
              const head = schemaTables.slice(0, visibleLimit);
              if (activePaste && activePaste.matchedKeySet.size > 0) {
                const extraHits = schemaTables
                  .slice(visibleLimit)
                  .filter((t) => activePaste.matchedKeySet.has(`${cid}::${schemaName}::${t.table_name}`));
                visibleTables = extraHits.length ? [...head, ...extraHits] : head;
              } else {
                visibleTables = head;
              }
            } else {
              visibleTables = schemaTables;
            }

            for (const tbl of visibleTables) {
              const tKey = `${cid}::${schemaName}::${tbl.table_name}`;
              const fqName = schemaName ? `${schemaName}.${tbl.table_name}` : tbl.table_name;
              const colsExpanded = this.expandedTables.has(tKey);
              const isView = (tbl.object_type || "TABLE") !== "TABLE";
              const isChecked = focusSet.has(fqName);
              const isRowSelected = isMulti
                ? isActiveConn && isChecked
                : this.selectedTableKey === tKey;
              const isPasteHit = Boolean(activePaste && activePaste.matchedKeySet.has(tKey));

              const tblRow = el(
                "div",
                {
                  className: `tree-node-row ${isRowSelected ? "is-selected" : ""} ${
                    isPasteHit ? "is-paste-hit" : ""
                  }`.trim(),
                  role: "treeitem",
                  tabindex: "0",
                  "aria-expanded": String(colsExpanded),
                  dataset: { tableKey: tKey },
                  title: tbl.table_comment
                    ? `${tbl.table_name} — ${tbl.table_comment}`
                    : tbl.table_name,
                  onClick: (e) => {
                    e.stopPropagation();
                    if (isMulti) {
                      this._toggleSingleTableFocus(cid, schemaName, tbl.table_name);
                    } else {
                      this._openTablePreview(cid, schemaName, tbl.table_name, tbl.object_type);
                    }
                  },
                  onKeydown: (e) => {
                    if (e.key === "Enter" || (isMulti && e.key === " ")) {
                      e.preventDefault();
                      if (isMulti) {
                        this._toggleSingleTableFocus(cid, schemaName, tbl.table_name);
                      } else {
                        this._openTablePreview(cid, schemaName, tbl.table_name, tbl.object_type);
                      }
                    }
                  },
                  onContextmenu: (e) => {
                    const cachedCols = this.tableColumnsCache.get(tKey) || null;
                    this._openNodeContextMenu(e, {
                      title: fqName,
                      anchorEl: tblRow,
                      ctx: {
                        type: "table",
                        nodeType: "table",
                        connectionId: cid,
                        connection: conn,
                        conn,
                        schemaName,
                        tableName: tbl.table_name,
                        table: tbl,
                        objectType: tbl.object_type || "TABLE",
                        fqName,
                        columns: cachedCols,
                        selectionMode: this.selectionMode,
                        tree: this,
                      },
                      builtInItems: [
                        {
                          label: "打开 / 预览表",
                          icon: "view",
                          onClick: () =>
                            this._openTablePreview(cid, schemaName, tbl.table_name, tbl.object_type),
                        },
                        {
                          label: "刷新表结构",
                          icon: "refresh",
                          onClick: () => this._refreshTableStructure(cid, schemaName, tbl.table_name),
                        },
                        isMulti
                          ? {
                              label: isChecked ? "取消勾选此表" : "勾选此表",
                              icon: "check",
                              checked: isChecked,
                              onClick: () =>
                                this._toggleSingleTableFocus(cid, schemaName, tbl.table_name),
                            }
                          : null,
                        isMulti
                          ? {
                              label: "仅勾选此表",
                              icon: "bookmark",
                              onClick: () =>
                                this._selectOnlyTableFocus(cid, schemaName, tbl.table_name),
                            }
                          : null,
                        {
                          label: colsExpanded ? "折叠字段列表" : "展开字段列表",
                          icon: "columns",
                          onClick: () => this._toggleTableColumns(cid, schemaName, tbl.table_name),
                        },
                        { type: "divider" },
                        {
                          label: "复制表名",
                          icon: "copy",
                          onClick: () => this._copyWithToast(tbl.table_name, "表名"),
                        },
                        {
                          label: "复制全限定表名",
                          icon: "copy",
                          onClick: () => this._copyWithToast(fqName, "全限定表名"),
                        },
                        {
                          label: "复制 SELECT 示例",
                          icon: "terminal",
                          onClick: () =>
                            this._copyWithToast(
                              `SELECT * FROM ${fqName} LIMIT 100;`,
                              " SELECT 语句"
                            ),
                        },
                        cachedCols && cachedCols.length > 0
                          ? {
                              label: `复制字段清单 (${cachedCols.length})`,
                              icon: "clipboard",
                              onClick: () =>
                                this._copyWithToast(
                                  cachedCols.map((c) => c.column_name).join(", "),
                                  ` ${cachedCols.length} 个字段名`
                                ),
                            }
                          : null,
                      ],
                    });
                  },
                },
                el("span", {
                  text: colsExpanded ? "▾" : "▸",
                  style: { width: "10px", display: "inline-block", color: "var(--os-muted)" },
                  title: "展开字段",
                  onClick: (e) =>
                    this._toggleTableColumns(cid, schemaName, tbl.table_name, e),
                }),
                isMulti
                  ? el("input", {
                      type: "checkbox",
                      className: "tree-focus-check",
                      checked: isChecked,
                      "aria-label": `勾选焦点表 ${fqName}`,
                      onClick: (e) => e.stopPropagation(),
                      onChange: () =>
                        this._toggleSingleTableFocus(cid, schemaName, tbl.table_name),
                    })
                  : null,
                svgIcon(isView ? "view" : "table", 13),
                el("span", { className: "tree-node-title", text: tbl.table_name }),
                typeof this.renderTableBadge === "function"
                  ? this.renderTableBadge(cid, schemaName, tbl)
                  : null,
                isView ? badge("V", "warn") : null
              );
              tableListNodes.push(tblRow);

              if (colsExpanded) {
                const cols = this.tableColumnsCache.get(tKey) || [];
                const colChildren = cols.map((c) => {
                  const colRow = el(
                    "div",
                    {
                      className: "tree-col-row",
                      title: c.column_comment || "",
                      onContextmenu: (e) => {
                        this._openNodeContextMenu(e, {
                          title: `${tbl.table_name}.${c.column_name}`,
                          anchorEl: colRow,
                          ctx: {
                            type: "column",
                            nodeType: "column",
                            connectionId: cid,
                            connection: conn,
                            conn,
                            schemaName,
                            tableName: tbl.table_name,
                            table: tbl,
                            columnName: c.column_name,
                            column: c,
                            selectionMode: this.selectionMode,
                            tree: this,
                          },
                          builtInItems: [
                            {
                              label: "复制字段名",
                              icon: "copy",
                              onClick: () => this._copyWithToast(c.column_name, "字段名"),
                            },
                            {
                              label: `复制 ${tbl.table_name}.${c.column_name}`,
                              icon: "copy",
                              onClick: () =>
                                this._copyWithToast(
                                  `${tbl.table_name}.${c.column_name}`,
                                  "表名.字段名"
                                ),
                            },
                          ],
                        });
                      },
                    },
                    el(
                      "span",
                      {
                        style: {
                          overflow: "hidden",
                          textOverflow: "ellipsis",
                          whiteSpace: "nowrap",
                        },
                      },
                      c.column_name,
                      c.is_primary_key ? " · PK" : "",
                      c.is_distribute_key ? " · DK" : ""
                    ),
                    el("span", { className: "tree-col-type", text: c.data_type })
                  );
                  return colRow;
                });
                tableListNodes.push(el("div", { className: "tree-children" }, colChildren));
              }
            }

            if (schemaTables.length === 0 && !this.filterText && !pasteFilterActive) {
              tableListNodes.push(
                el(
                  "div",
                  {
                    className: "tree-load-more-row",
                    dataset: { emptySchema: skey },
                  },
                  el("span", {
                    className: "tree-load-more-text",
                    text: "暂无缓存库表",
                  }),
                  el("button", {
                    type: "button",
                    className: "btn btn-xs btn-ghost",
                    dataset: { action: "refresh_empty_schema", refreshSchemaKey: skey },
                    text: "↻ 刷新",
                    title: `立即扫描 Schema「${schemaName}」的库表清单`,
                    onClick: (e) => this._refreshSchema(conn, schemaName, e),
                  })
                )
              );
            }

            if (schemaTables.length > visibleTables.length) {
              const remain = schemaTables.length - visibleTables.length;
              const nextStep = Math.min(TREE_SCHEMA_LOAD_MORE_STEP, remain);
              tableListNodes.push(
                el(
                  "div",
                  {
                    className: "tree-load-more-row",
                    dataset: { loadMoreSchema: skey },
                    title: "上方搜索框支持秒搜该 Schema 内全部对象",
                  },
                  el("span", {
                    className: "tree-load-more-text",
                    text: `已显示 ${visibleTables.length} / ${schemaTables.length}`,
                  }),
                  el(
                    "span",
                    { className: "tree-load-more-actions" },
                    el("button", {
                      type: "button",
                      className: "btn btn-xs btn-ghost",
                      dataset: { action: "load_more_tables", schemaKey: skey },
                      text: `+${nextStep}`,
                      title: `再展开 ${nextStep} 张表`,
                      onClick: (e) => {
                        e.stopPropagation();
                        this.schemaRenderLimits.set(skey, visibleTables.length + TREE_SCHEMA_LOAD_MORE_STEP);
                        this.renderTreeBody();
                      },
                    }),
                    el("button", {
                      type: "button",
                      className: "btn btn-xs btn-ghost",
                      dataset: { action: "show_all_tables", schemaKey: skey },
                      text: "全部",
                      title: `展开该 Schema 全部 ${schemaTables.length} 张表`,
                      onClick: (e) => {
                        e.stopPropagation();
                        this.schemaRenderLimits.set(skey, Infinity);
                        this.renderTreeBody();
                      },
                    })
                  )
                )
              );
            }
          }

          childrenNodes.push(
            el(
              "div",
              { className: "tree-children" },
              schemaRow,
              schemaExpanded ? el("div", { className: "tree-children" }, tableListNodes) : null
            )
          );
        }

        if (pasteFilterActive && renderedSchemaCount === 0 && bySchema.size > 0) {
          childrenNodes.push(
            el("div", {
              style: { padding: "6px 12px", fontSize: "11.5px", color: "var(--os-muted)" },
              text: "本次粘贴清单未命中可见表",
            })
          );
        }

        if (ignoredSchemas.length > 0) {
          childrenNodes.push(
            el(
              "div",
              {
                className: "tree-ignored-hint",
                title: `已忽略 Schema：${ignoredSchemas.join("、")}`,
              },
              el("span", {
                className: "tree-ignored-hint-text",
                text: `已忽略 ${ignoredSchemas.length} 个 Schema`,
              }),
              typeof this.onManageIgnoredSchemas === "function"
                ? el("button", {
                    type: "button",
                    className: "btn btn-xs btn-ghost",
                    dataset: { action: "manage_ignored_schemas", connectionId: cid },
                    text: "管理",
                    onClick: (e) => {
                      e.stopPropagation();
                      this.onManageIgnoredSchemas({ connectionId: cid });
                    },
                  })
                : null
            )
          );
        }
      }

      return el("div", { className: "tree-conn-card" }, connRow, childrenNodes);
    });

    if (typeof document.createDocumentFragment === "function") {
      const frag = document.createDocumentFragment();
      for (const card of cards) frag.appendChild(card);
      clearEl(this.treeBody, frag);
    } else {
      clearEl(this.treeBody, cards);
    }
    if (this.treeBody) {
      this.treeBody.scrollTop = prevScrollTop;
    }
  }
}
