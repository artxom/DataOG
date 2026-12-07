/**
 * Tab 2: 单表字段、数标来源、物理/逻辑主键与业务主键配置面板 (columns_panel.js)
 */

import { badge, clearEl, el } from "/js/core/dom.js";
import { Toast } from "/js/ui/toast.js";
import { cbhbApi } from "../api.js";

export class ColumnsPanel {
  constructor({ getWorkspace, onReloadWorkspace }) {
    this.getWorkspace = getWorkspace;
    this.onReloadWorkspace = onReloadWorkspace;
    this.root = el("div", { className: "cbhb-panel" });

    this.activeTable = "";
    this._lastScrollTable = "";
    this._tableWrapEl = null;
    this.detail = null;
    this.loading = false;
    this.saving = false;

    this.draftLogicalPk = new Set();
    this.draftBusinessPk = new Set();
    this.draftOverrides = new Map(); // colName -> { col_cn_name, col_definition, security_level }
    this.draftGov = {};
  }

  destroy() {}

  mount(container, tableName = "") {
    clearEl(container, this.root);
    const ws = this.getWorkspace();
    const target = tableName || this.activeTable || ws?.tables?.[0]?.table_name || "";
    if (target) {
      this.loadTable(target);
    } else {
      this.render();
    }
  }

  async loadTable(tableName, forceRefresh = false, { preserveScroll = false } = {}) {
    const ws = this.getWorkspace();
    if (!ws || !tableName) {
      this.detail = null;
      this.render();
      return;
    }
    const savedScroll =
      preserveScroll && this.activeTable === tableName && this._tableWrapEl
        ? this._tableWrapEl.scrollTop
        : 0;
    this.activeTable = tableName;
    if (!preserveScroll) {
      this.loading = true;
      this.render();
    }
    try {
      const res = await cbhbApi.tableDetail(ws.connection_id, ws.schema_name, tableName, forceRefresh);
      this.detail = res;
      this.draftLogicalPk = new Set(res.logical_pk || []);
      this.draftBusinessPk = new Set(res.business_pk || []);
      this.draftOverrides = new Map();
      for (const c of res.columns || []) {
        this.draftOverrides.set(c.column_name, {
          column_name: c.column_name,
          col_cn_name: c.override?.col_cn_name || "",
          col_definition: c.override?.col_definition || "",
          security_level: c.override?.security_level || "",
        });
      }
      this.draftGov = {
        table_cn_name: res.config?.table_cn_name || res.table_comment || "",
        table_definition: res.config?.table_definition || "",
        asset_catalog: res.config?.asset_catalog || "",
        model_designer: res.config?.model_designer || "",
        storage_mode: res.config?.storage_mode || "",
        retention_period: res.config?.retention_period || "",
        cleanup_method: res.config?.cleanup_method || "",
        table_type: res.config?.table_type || "",
        master_replica_flag: res.config?.master_replica_flag || "",
        replica_source_system: res.config?.replica_source_system || "",
        replica_source_table: res.config?.replica_source_table || "",
        is_trade_log: res.config?.is_trade_log || "否",
        retention_policy: res.config?.retention_policy || "",
      };
    } catch (err) {
      Toast.error(err.message || "加载表字段详情失败");
    } finally {
      this.loading = false;
      this.render({ preserveScrollTop: savedScroll });
    }
  }

  async _handleSave() {
    const ws = this.getWorkspace();
    if (!ws || !this.detail) return;
    const prevScroll = this._tableWrapEl ? this._tableWrapEl.scrollTop : 0;
    this.saving = true;
    this.render({ preserveScrollTop: prevScroll });
    try {
      const overrides = [];
      for (const item of this.draftOverrides.values()) {
        if (item.col_cn_name || item.col_definition || item.security_level) {
          overrides.push(item);
        }
      }
      await cbhbApi.saveTableConfig({
        connection_id: ws.connection_id,
        schema_name: ws.schema_name,
        table_name: this.detail.table_name,
        ...this.draftGov,
        logical_pk: Array.from(this.draftLogicalPk),
        business_pk: Array.from(this.draftBusinessPk),
        column_overrides: overrides,
      });
      Toast.success(`已保存表 ${this.detail.table_name} 的主键与字段配置`);
      await this.onReloadWorkspace({ silent: true, skipRemount: true });
      await this.loadTable(this.detail.table_name, false, { preserveScroll: true });
    } catch (err) {
      Toast.error(err.message || "保存表配置失败");
    } finally {
      this.saving = false;
      this.render();
    }
  }

  render({ preserveScrollTop = null } = {}) {
    const prevScroll =
      preserveScrollTop !== null
        ? preserveScrollTop
        : this._lastScrollTable === this.activeTable && this._tableWrapEl
        ? this._tableWrapEl.scrollTop
        : 0;
    this._lastScrollTable = this.activeTable;

    const ws = this.getWorkspace();
    if (!ws) {
      clearEl(this.root, el("div", { className: "cbhb-empty", text: "请先在左侧选择 Schema。" }));
      return;
    }
    const tables = ws.tables || [];
    const tableSelect = el(
      "select",
      {
        className: "mac-input mac-input-sm",
        style: { minWidth: "280px" },
        onChange: (e) => this.loadTable(e.target.value),
      },
      tables.length
        ? tables.map((t) =>
            el("option", {
              value: t.table_name,
              selected: t.table_name === this.activeTable,
              text: `${t.table_name}${t.table_comment ? ` (${t.table_comment})` : ""}`,
            })
          )
        : [el("option", { value: "", text: "当前 Schema 无表" })]
    );

    const topBar = el(
      "div",
      { className: "cbhb-toolbar-row" },
      el("span", { className: "muted", text: "当前表:" }),
      tableSelect,
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm mac-btn-ghost",
        disabled: this.loading || !this.activeTable,
        text: "刷新该表结构",
        onClick: () => this.loadTable(this.activeTable, true),
      }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm mac-btn-primary",
        disabled: this.saving || !this.detail,
        text: this.saving ? "保存中..." : "保存当前表配置",
        onClick: () => this._handleSave(),
      })
    );

    if (this.loading) {
      clearEl(this.root, topBar, el("div", { className: "cbhb-empty", text: "正在加载表字段与数标绑定详情..." }));
      return;
    }
    if (!this.detail) {
      clearEl(this.root, topBar, el("div", { className: "cbhb-empty", text: "请选择一张表查看字段、落标与主键配置。" }));
      return;
    }

    const d = this.detail;
    const hasPhysPk = (d.physical_pk || []).length > 0;
    const pkSummary = el(
      "div",
      { className: "cbhb-sub-bar" },
      hasPhysPk
        ? badge(`物理主键: ${d.physical_pk.join(", ")}`, "ok")
        : badge(
            this.draftLogicalPk.size
              ? `逻辑主键: ${Array.from(this.draftLogicalPk).join(", ")}`
              : "无物理主键（可在下表勾选逻辑主键）",
            this.draftLogicalPk.size ? "info" : "warn"
          ),
      badge(
        this.draftBusinessPk.size
          ? `业务主键: ${Array.from(this.draftBusinessPk).join(", ")}`
          : "未设业务主键",
        this.draftBusinessPk.size ? "ok" : "muted"
      ),
      el("button", {
        type: "button",
        className: "btn btn-xs btn-ghost",
        text: "业务主键同步自当前主键",
        onClick: () => {
          const src = hasPhysPk ? d.physical_pk : Array.from(this.draftLogicalPk);
          this.draftBusinessPk = new Set(src);
          this.render();
        },
      })
    );

    const cols = d.columns || [];
    const tbody = el(
      "tbody",
      {},
      cols.length
        ? cols.map((c) => {
            const ov = this.draftOverrides.get(c.column_name) || {
              column_name: c.column_name,
              col_cn_name: "",
              col_definition: "",
              security_level: "",
            };
            const originBadge =
              c.bind_origin === "MODULE2"
                ? badge("模块2", "ok")
                : c.bind_origin === "MODULE3"
                ? badge("模块3兜底", "info")
                : badge("未落标", "muted");

            const pkCell = hasPhysPk
              ? el("span", { title: "来自库内真实物理主键约束" }, c.is_physical_pk ? badge("物理PK", "ok") : el("span", { className: "muted", text: "-" }))
              : el("input", {
                  type: "checkbox",
                  checked: this.draftLogicalPk.has(c.column_name),
                  title: "勾选作为逻辑主键（将写入主键与索引 Sheet）",
                  onChange: (e) => {
                    if (e.target.checked) this.draftLogicalPk.add(c.column_name);
                    else this.draftLogicalPk.delete(c.column_name);
                    this.render();
                  },
                });

            return el(
              "tr",
              {},
              el("td", { className: "mono", text: c.column_name }),
              el("td", { className: "mono muted", text: c.data_type || "-" }),
              el("td", { className: "cbhb-col-center" }, pkCell),
              el(
                "td",
                { className: "cbhb-col-center" },
                el("input", {
                  type: "checkbox",
                  checked: this.draftBusinessPk.has(c.column_name),
                  title: "勾选作为业务主键",
                  onChange: (e) => {
                    if (e.target.checked) this.draftBusinessPk.add(c.column_name);
                    else this.draftBusinessPk.delete(c.column_name);
                    this.render();
                  },
                })
              ),
              el(
                "td",
                { className: "cbhb-col-center" },
                c.is_fk ? badge("FK", "info") : el("span", { className: "muted", text: "-" })
              ),
              el(
                "td",
                {},
                el("div", { className: "cbhb-tag-row" }, originBadge, c.std_code ? el("span", { className: "mono", text: c.std_code }) : null)
              ),
              el(
                "td",
                {},
                el("input", {
                  className: "mac-input mac-input-sm",
                  placeholder: c.col_cn_name || "默认取库注释/数标",
                  value: ov.col_cn_name,
                  onInput: (e) => {
                    ov.col_cn_name = e.target.value;
                    this.draftOverrides.set(c.column_name, ov);
                  },
                })
              ),
              el(
                "td",
                {},
                el("input", {
                  className: "mac-input mac-input-sm",
                  placeholder: c.col_definition || "默认取数标定义/注释",
                  value: ov.col_definition,
                  onInput: (e) => {
                    ov.col_definition = e.target.value;
                    this.draftOverrides.set(c.column_name, ov);
                  },
                })
              ),
              el(
                "td",
                { style: { width: "78px" } },
                el("input", {
                  className: "mac-input mac-input-sm",
                  placeholder: c.security_level || "4",
                  value: ov.security_level,
                  onInput: (e) => {
                    ov.security_level = e.target.value;
                    this.draftOverrides.set(c.column_name, ov);
                  },
                })
              )
            );
          })
        : [
            el(
              "tr",
              {},
              el("td", { colSpan: "9", className: "cbhb-empty-cell", text: "该表暂无缓存字段，请点击上方「刷新该表结构」。" })
            ),
          ]
    );

    const tableWrap = el(
      "div",
      { className: "cbhb-table-wrap" },
      el(
        "table",
        { className: "cbhb-table" },
        el(
          "thead",
          {},
          el(
            "tr",
            {},
            el("th", { text: "字段名" }),
            el("th", { text: "物理类型" }),
            el("th", { text: hasPhysPk ? "物理主键" : "逻辑主键" }),
            el("th", { text: "业务主键" }),
            el("th", { text: "外键" }),
            el("th", { text: "绑定数据标准" }),
            el("th", { text: "字段中文名覆写" }),
            el("th", { text: "定义覆写" }),
            el("th", { text: "安全等级" })
          )
        ),
        tbody
      )
    );

    this._tableWrapEl = tableWrap;
    clearEl(this.root, topBar, pkSummary, tableWrap);
    if (prevScroll > 0) {
      tableWrap.scrollTop = prevScroll;
    }
  }
}
