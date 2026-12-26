/**
 * Data.O.G 紧凑型级联库表选择器 (ObjectPicker: Connection → Schema → Table/View)
 */

import { platformApi } from "../core/platform_api.js";
import { clearEl, el } from "../core/dom.js";
import { store } from "../core/state.js";
import { Toast } from "./toast.js";

export class ObjectPicker {
  constructor(opts = {}) {
    this.connectionId = opts.connectionId || "";
    this.schemaName = opts.schemaName || "";
    this.tableName = opts.tableName || "";
    this.onChange = opts.onChange || null;

    this.connSelect = el("select", {
      className: "mac-input mac-input-sm",
      "aria-label": "选择数据源",
      onChange: async () => {
        this.connectionId = this.connSelect.value;
        await this._ensureTreeLoaded(false);
        this.renderOptions();
        this._emitChange();
      },
    });

    this.schemaInput = el("input", {
      className: "mac-input mac-input-sm",
      placeholder: "Schema",
      style: { width: "105px" },
      value: this.schemaName,
      onInput: () => {
        this.schemaName = this.schemaInput.value.trim();
        this._renderTableDatalist();
        this._emitChange();
      },
    });

    this.tableInput = el("input", {
      className: "mac-input mac-input-sm",
      placeholder: "表名 / 视图名",
      style: { width: "155px" },
      value: this.tableName,
      onInput: () => {
        this.tableName = this.tableInput.value.trim();
        this._emitChange();
      },
    });

    const uid = Math.random().toString(36).slice(2, 8);
    this.schemaListId = `op-schemas-${uid}`;
    this.tableListId = `op-tables-${uid}`;
    this.schemaInput.setAttribute("list", this.schemaListId);
    this.tableInput.setAttribute("list", this.tableListId);

    this.schemaDatalist = el("datalist", { id: this.schemaListId });
    this.tableDatalist = el("datalist", { id: this.tableListId });

    this.refreshBtn = el("button", {
      type: "button",
      className: "mac-btn mac-btn-sm mac-btn-ghost",
      text: "↻",
      title: "刷新库表缓存",
      onClick: async () => {
        if (!this.connectionId) {
          Toast.warn("请先选择数据源");
          return;
        }
        try {
          this.refreshBtn.disabled = true;
          const res = await platformApi.refreshMetadata(this.connectionId, this.schemaName || null);
          store.updateCatalogTree(this.connectionId, res);
          this.renderOptions();
          Toast.success("已刷新库表");
        } catch (err) {
          Toast.error(err.message);
        } finally {
          this.refreshBtn.disabled = false;
        }
      },
    });

    this.root = el(
      "div",
      { className: "object-picker" },
      this.connSelect,
      this.schemaInput,
      this.tableInput,
      this.refreshBtn,
      this.schemaDatalist,
      this.tableDatalist
    );

    this.renderOptions();
  }

  async _ensureTreeLoaded(autoRefresh = false) {
    if (!this.connectionId) return;
    const cached = store.state.catalogTrees[this.connectionId];
    if (!cached || autoRefresh) {
      try {
        const res = await platformApi.getMetadataTree(this.connectionId, autoRefresh);
        store.updateCatalogTree(this.connectionId, res);
      } catch (_e) {
        // 离线静默保留手输能力
      }
    }
  }

  setValue({ connectionId, schemaName, tableName }) {
    if (connectionId !== undefined) this.connectionId = connectionId;
    if (schemaName !== undefined) {
      this.schemaName = schemaName;
      this.schemaInput.value = schemaName;
    }
    if (tableName !== undefined) {
      this.tableName = tableName;
      this.tableInput.value = tableName;
    }
    this.renderOptions();
  }

  getValue() {
    return {
      connectionId: this.connectionId,
      schemaName: this.schemaInput.value.trim(),
      tableName: this.tableInput.value.trim(),
    };
  }

  _emitChange() {
    this.onChange?.(this.getValue());
  }

  _getIgnoredSchemaSet() {
    const connObj = (store.state.connections || []).find(
      (x) => x.connection_id === this.connectionId
    );
    const tree = store.state.catalogTrees[this.connectionId] || {};
    const list = Array.isArray(connObj?.ignored_schemas)
      ? connObj.ignored_schemas
      : Array.isArray(tree.ignored_schemas)
      ? tree.ignored_schemas
      : [];
    return new Set(list.map((s) => String(s || "").trim().toLowerCase()).filter(Boolean));
  }

  renderOptions() {
    const conns = store.state.connections || [];
    if (!this.connectionId && conns.length > 0) {
      this.connectionId = conns[0].connection_id;
    }

    const opts = [el("option", { value: "", text: "选择连接" })];
    for (const c of conns) {
      const opt = el("option", {
        value: c.connection_id,
        text: `${c.name} · ${c.db_type}`,
      });
      if (c.connection_id === this.connectionId) opt.selected = true;
      opts.push(opt);
    }
    clearEl(this.connSelect, opts);

    const connObj = conns.find((x) => x.connection_id === this.connectionId);
    const ignoredSet = this._getIgnoredSchemaSet();
    if (
      !this.schemaName &&
      connObj &&
      connObj.default_schema &&
      !ignoredSet.has(String(connObj.default_schema).trim().toLowerCase())
    ) {
      this.schemaName = connObj.default_schema;
      this.schemaInput.value = this.schemaName;
    }

    const tree = store.state.catalogTrees[this.connectionId] || { schemas: [], tables: [] };
    const schemaOpts = (tree.schemas || [])
      .map((s) => (typeof s === "string" ? s : s.schema_name))
      .filter((name) => name && !ignoredSet.has(String(name).trim().toLowerCase()))
      .map((name) => el("option", { value: name }));
    clearEl(this.schemaDatalist, schemaOpts);
    this._renderTableDatalist();
  }

  _renderTableDatalist() {
    const ignoredSet = this._getIgnoredSchemaSet();
    const tree = store.state.catalogTrees[this.connectionId] || { tables: [] };
    const curSchema = (this.schemaName || "").trim().toLowerCase();
    const filtered = (tree.tables || []).filter((t) => {
      const schLow = String(t.schema_name || "").trim().toLowerCase();
      if (schLow && ignoredSet.has(schLow)) return false;
      return !curSchema || schLow === curSchema;
    });
    clearEl(
      this.tableDatalist,
      filtered.slice(0, 500).map((t) =>
        el("option", {
          value: t.table_name,
          label: `${t.schema_name}.${t.table_name}`,
        })
      )
    );
  }
}
