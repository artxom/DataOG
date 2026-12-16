/**
 * Data.O.G DataGrip / Finder 风格四级数据库目录树 (DatabaseTree)
 * 层级：已连接数据源 (Connection) → 模式 (Schema) → 表/视图 (Table/View) → 字段 (Column)
 * 支持双选单模式：
 * - single (SQL 查询模式)：点击表行预览数据，点击 ▸ 展开字段
 * - multi  (AI 探查模式)：直接在树内 Schema / 表节点勾选焦点表，点击 ▸ 仍可展开查看字段结构
 */

import { isAbortError } from "../core/http.js";
import { platformApi } from "../core/platform_api.js";
import { badge, clearEl, el, svgIcon } from "../core/dom.js";
import { store } from "../core/state.js";
import { Modal } from "./modal.js";
import { TaskActivityBar } from "./task_activity_bar.js";
import { Toast } from "./toast.js";

/**
 * 通用「已忽略 Schema 管理」模态框（供数据探查等无对标抽屉的模块直接复用）
 */
export function openIgnoredSchemasModal({ connectionId, onChanged = null } = {}) {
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

  const saveList = async (nextList, feedback) => {
    if (saving) return;
    saving = true;
    renderBody();
    try {
      const res = await platformApi.updateConnectionIgnoredSchemas(cid, nextList);
      if (Array.isArray(res.connections)) {
        store.updateConnections(res.connections, res.catalog_tree || null, cid);
      } else if (res.catalog_tree) {
        store.updateCatalogTree(cid, res.catalog_tree);
      }
      Toast.success(feedback || res.message || "忽略 Schema 清单已更新");
      onChanged?.({ connectionId: cid, ignoredSchemas: nextList });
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
              saveList(next, `已恢复 Schema「${s}」（若此前未采集，可点击 ↻ 刷新目录）`);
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
        onClick: () =>
          saveList([], "已恢复全部被忽略的 Schema（如需拉取最新库表可点击 ↻ 刷新）"),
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

const TREE_SCHEMA_INITIAL_LIMIT = 300;
const TREE_SCHEMA_LOAD_MORE_STEP = 500;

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
      renderTableBadge = null,
      renderConnectionBadge = null,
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
    this.renderTableBadge = renderTableBadge;
    this.renderConnectionBadge = renderConnectionBadge;
    this.selectionMode = selectionMode === "multi" ? "multi" : "single";

    this.filterText = "";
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
      placeholder: "筛选库表...",
      "aria-label": "筛选库表",
      style: { width: "100%" },
      onInput: () => {
        this.filterText = this.filterInput.value.trim().toLowerCase();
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

    this.treeBody = el("div", {
      className: "nav-tree-scroll",
      role: "tree",
      "aria-label": "数据库目录清单",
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

    clearEl(this.mountEl, header, this.activityBar.el, this.treeBody);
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
    this._unsub?.();
    this.activityBar?.destroy();
  }

  setSelectionMode(mode) {
    const next = mode === "multi" ? "multi" : "single";
    if (this.selectionMode === next) return;
    this.selectionMode = next;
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
    ev.stopPropagation();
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
    ev.stopPropagation();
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
      if (this._destroyed) return;
      Toast.success(res.message || `已刷新 Schema「${schemaName}」目录`);
    } catch (err) {
      if (isAbortError(err)) return;
      Toast.error(err.message);
    }
  }

  async _toggleTableColumns(connId, schemaName, tableName, ev) {
    ev.stopPropagation();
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

  _toggleSchemaFocus(connId, schemaName, schemaTables, shouldCheck) {
    const prevActive = this.activeConnectionId;
    this.activeConnectionId = connId;
    if (prevActive !== connId) {
      this.onActiveConnectionChange?.(connId);
    }
    const set = this._getConnFocusSet(connId);
    for (const tbl of schemaTables || []) {
      const fq = schemaName ? `${schemaName}.${tbl.table_name}` : tbl.table_name;
      if (shouldCheck) {
        set.add(fq);
      } else {
        set.delete(fq);
      }
    }
    this.renderTreeBody();
    this.onFocusSelectionChange?.({
      connectionId: connId,
      schemaName: schemaName || "",
      focusTables: Array.from(set),
    });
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

      const connRow = el(
        "div",
        {
          className: `tree-node-row ${isMulti && isActiveConn ? "is-conn-active" : ""}`.trim(),
          role: "treeitem",
          "aria-expanded": String(isExpanded),
          onClick: () => this._toggleConnection(conn),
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
        const ignoredSchemas = Array.isArray(conn.ignored_schemas)
          ? conn.ignored_schemas
          : Array.isArray(tree.ignored_schemas)
          ? tree.ignored_schemas
          : [];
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

        for (const [schemaName, schemaTables] of bySchema.entries()) {
          if (this.filterText && schemaTables.length === 0) continue;
          const skey = `${cid}::${schemaName}`;
          const otherSchemas = allVisibleSchemaNames.filter(
            (sn) => String(sn || "").trim().toLowerCase() !== String(schemaName || "").trim().toLowerCase()
          );
          const schemaExpanded =
            Boolean(this.filterText) ||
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

          const isSchemaSelected = !isMulti && this.selectedSchemaKey === skey;
          const schemaRow = el(
            "div",
            {
              className: `tree-node-row ${isSchemaSelected ? "is-schema-active" : ""}`.trim(),
              role: "treeitem",
              "aria-expanded": String(schemaExpanded),
              dataset: { schemaKey: skey },
              onClick: () => {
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
                      this.onIgnoreSchema({ connectionId: cid, schemaName });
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
                      if (typeof this.onIgnoreOtherSchemas === "function") {
                        this.onIgnoreOtherSchemas({
                          connectionId: cid,
                          keepSchemaName: schemaName,
                          otherSchemas,
                        });
                      } else if (typeof this.onIgnoreSchema === "function") {
                        this.onIgnoreSchema({
                          connectionId: cid,
                          schemaName: otherSchemas,
                          keepSchemaName: schemaName,
                          mode: "others",
                        });
                      }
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
            const visibleTables =
              Number.isFinite(visibleLimit) && schemaTables.length > visibleLimit
                ? schemaTables.slice(0, visibleLimit)
                : schemaTables;

            for (const tbl of visibleTables) {
              const tKey = `${cid}::${schemaName}::${tbl.table_name}`;
              const fqName = schemaName ? `${schemaName}.${tbl.table_name}` : tbl.table_name;
              const colsExpanded = this.expandedTables.has(tKey);
              const isView = (tbl.object_type || "TABLE") !== "TABLE";
              const isChecked = focusSet.has(fqName);
              const isRowSelected = isMulti
                ? isActiveConn && isChecked
                : this.selectedTableKey === tKey;

              const tblRow = el(
                "div",
                {
                  className: `tree-node-row ${isRowSelected ? "is-selected" : ""}`.trim(),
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
                const colChildren = cols.map((c) =>
                  el(
                    "div",
                    { className: "tree-col-row", title: c.column_comment || "" },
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
                  )
                );
                tableListNodes.push(el("div", { className: "tree-children" }, colChildren));
              }
            }

            if (schemaTables.length === 0 && !this.filterText) {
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
