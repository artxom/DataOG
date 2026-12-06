/**
 * Tab 1: Schema 表目录与治理批量配置面板 (catalog_panel.js)
 */

import { badge, clearEl, el } from "/js/core/dom.js";
import { Toast } from "/js/ui/toast.js";
import { cbhbApi } from "../api.js";

function buildSelect(options, currentVal, placeholder, onChange) {
  const opts = [
    el("option", { value: "", selected: !currentVal, text: placeholder }),
    ...(options || []).map((v) =>
      el("option", { value: v, selected: v === currentVal, text: v })
    ),
  ];
  if (currentVal && !(options || []).includes(currentVal)) {
    opts.push(el("option", { value: currentVal, selected: true, text: currentVal }));
  }
  return el("select", { className: "mac-input mac-input-sm", onChange }, opts);
}

export class CatalogPanel {
  constructor({
    getWorkspace,
    getSelectedTables,
    setSelectedTables,
    onOpenTableColumns,
    onOpenAiInfer,
    onReloadWorkspace,
  }) {
    this.getWorkspace = getWorkspace;
    this.getSelectedTables = getSelectedTables;
    this.setSelectedTables = setSelectedTables;
    this.onOpenTableColumns = onOpenTableColumns;
    this.onOpenAiInfer = onOpenAiInfer;
    this.onReloadWorkspace = onReloadWorkspace;

    this.root = el("div", { className: "cbhb-panel" });
    this.keyword = "";
    this.statusFilter = "ALL"; // ALL | INCOMPLETE | COMPLETE | BOUND | UNBOUND | NO_PK
    this.typeFilter = "";
    this.batchDraft = {
      asset_catalog: "",
      table_type: "",
      master_replica_flag: "",
      replica_source_system: "",
      retention_period: "",
      cleanup_method: "",
      retention_policy: "",
      is_trade_log: "",
      model_designer: "",
    };
    this.batchMode = "overwrite";
    this.saving = false;
  }

  destroy() {}

  mount(container) {
    clearEl(container, this.root);
    this.render();
  }

  _getFilteredTables(ws) {
    const kw = this.keyword.trim().toLowerCase();
    return (ws.tables || []).filter((t) => {
      if (kw) {
        const hay = `${t.table_name} ${t.table_comment || ""} ${t.config?.table_cn_name || ""} ${t.config?.asset_catalog || ""}`.toLowerCase();
        if (!hay.includes(kw)) return false;
      }
      if (this.statusFilter === "INCOMPLETE" && t.is_gov_complete) return false;
      if (this.statusFilter === "COMPLETE" && !t.is_gov_complete) return false;
      if (this.statusFilter === "BOUND" && !(t.bound_col_count > 0)) return false;
      if (this.statusFilter === "UNBOUND" && t.bound_col_count > 0) return false;
      if (this.statusFilter === "NO_PK" && (t.effective_pk || []).length > 0) return false;
      if (this.typeFilter && (t.config?.table_type || "") !== this.typeFilter) return false;
      return true;
    });
  }

  async _applyBatchUpdate() {
    const ws = this.getWorkspace();
    if (!ws) return;
    const selected = Array.from(this.getSelectedTables());
    if (!selected.length) {
      Toast.warn("请先在下方勾选需要批量修改的表");
      return;
    }
    const updates = {};
    for (const [k, v] of Object.entries(this.batchDraft)) {
      if (String(v || "").trim()) {
        updates[k] = String(v).trim();
      }
    }
    if (!Object.keys(updates).length) {
      Toast.warn("请至少填写或选择一个要批量设置的治理属性");
      return;
    }
    this.saving = true;
    this.render();
    try {
      const res = await cbhbApi.batchUpdateTables({
        connection_id: ws.connection_id,
        schema_name: ws.schema_name,
        table_names: selected,
        updates,
        mode: this.batchMode,
      });
      Toast.success(`已批量更新 ${res.updated_count} 张表的治理配置`);
      await this.onReloadWorkspace();
    } catch (err) {
      Toast.error(err.message || "批量更新失败");
    } finally {
      this.saving = false;
      this.render();
    }
  }

  async _quickSaveTableField(tableName, fieldKey, value) {
    const ws = this.getWorkspace();
    if (!ws) return;
    try {
      await cbhbApi.saveTableConfig({
        connection_id: ws.connection_id,
        schema_name: ws.schema_name,
        table_name: tableName,
        [fieldKey]: value,
      });
      await this.onReloadWorkspace({ silent: true });
    } catch (err) {
      Toast.error(err.message || "保存表配置失败");
    }
  }

  render() {
    const ws = this.getWorkspace();
    if (!ws) {
      clearEl(
        this.root,
        el("div", { className: "cbhb-empty" }, el("div", { text: "请在左侧目录树选择一个数据源与 Schema。" }))
      );
      return;
    }

    const vocab = ws.vocab || {};
    const filtered = this._getFilteredTables(ws);
    const selectedSet = this.getSelectedTables();
    const visibleSelectedCount = filtered.filter((t) => selectedSet.has(t.table_name)).length;
    const allVisibleSelected = filtered.length > 0 && visibleSelectedCount === filtered.length;

    // 1. 筛选栏
    const filterBar = el(
      "div",
      { className: "cbhb-toolbar-row" },
      el("input", {
        className: "mac-input mac-input-sm cbhb-search-input",
        type: "search",
        placeholder: "搜索表名、中文名或资产目录...",
        value: this.keyword,
        onInput: (e) => {
          this.keyword = e.target.value;
          this.render();
        },
      }),
      el(
        "select",
        {
          className: "mac-input mac-input-sm",
          onChange: (e) => {
            this.statusFilter = e.target.value;
            this.render();
          },
        },
        [
          ["ALL", `全部表 (${(ws.tables || []).length})`],
          ["INCOMPLETE", "仅看治理缺项"],
          ["COMPLETE", "仅看治理完整"],
          ["BOUND", "仅看已落标表"],
          ["UNBOUND", "仅看未落标表"],
          ["NO_PK", "仅看无主键表"],
        ].map(([v, label]) => el("option", { value: v, selected: this.statusFilter === v, text: label }))
      ),
      buildSelect(vocab.table_type || [], this.typeFilter, "全部表类型", (e) => {
        this.typeFilter = e.target.value;
        this.render();
      }),
      el("span", { className: "muted cbhb-count-hint", text: `当前显示 ${filtered.length} 张 · 已勾选 ${selectedSet.size} 张` }),
      selectedSet.size > 0
        ? el("button", {
            type: "button",
            className: "mac-btn mac-btn-sm mac-btn-primary",
            text: `AI 批量推断已选 (${selectedSet.size})`,
            onClick: () => this.onOpenAiInfer(Array.from(selectedSet)),
          })
        : null
    );

    // 2. 多表批量编辑栏（勾选后高亮可用）
    const batchBar = el(
      "div",
      { className: `cbhb-batch-card ${selectedSet.size ? "is-active" : ""}`.trim() },
      el(
        "div",
        { className: "cbhb-batch-head" },
        el("strong", { text: `多表批量编辑 (${selectedSet.size} 张已选)` }),
        el(
          "div",
          { className: "cbhb-batch-actions" },
          el(
            "select",
            {
              className: "mac-input mac-input-sm",
              onChange: (e) => {
                this.batchMode = e.target.value;
              },
            },
            el("option", { value: "overwrite", selected: this.batchMode === "overwrite", text: "覆盖已有值" }),
            el("option", { value: "fill_empty", selected: this.batchMode === "fill_empty", text: "仅补齐空项" })
          ),
          el("button", {
            type: "button",
            className: "mac-btn mac-btn-sm mac-btn-primary",
            disabled: this.saving || selectedSet.size === 0,
            text: this.saving ? "保存中..." : "批量应用到已选表",
            onClick: () => this._applyBatchUpdate(),
          })
        )
      ),
      el(
        "div",
        { className: "cbhb-batch-grid" },
        buildSelect(vocab.asset_catalog || [], this.batchDraft.asset_catalog, "资产目录（不变）", (e) => {
          this.batchDraft.asset_catalog = e.target.value;
        }),
        buildSelect(vocab.table_type || [], this.batchDraft.table_type, "表类型（不变）", (e) => {
          this.batchDraft.table_type = e.target.value;
        }),
        buildSelect(vocab.master_replica_flag || [], this.batchDraft.master_replica_flag, "主副本（不变）", (e) => {
          this.batchDraft.master_replica_flag = e.target.value;
        }),
        buildSelect(vocab.replica_source_system || [], this.batchDraft.replica_source_system, "副本来源系统（不变）", (e) => {
          this.batchDraft.replica_source_system = e.target.value;
        }),
        buildSelect(vocab.retention_period || [], this.batchDraft.retention_period, "存储期限（不变）", (e) => {
          this.batchDraft.retention_period = e.target.value;
        }),
        buildSelect(vocab.cleanup_method || [], this.batchDraft.cleanup_method, "清理方式（不变）", (e) => {
          this.batchDraft.cleanup_method = e.target.value;
        }),
        buildSelect(vocab.retention_policy || [], this.batchDraft.retention_policy, "保留策略（不变）", (e) => {
          this.batchDraft.retention_policy = e.target.value;
        }),
        el("input", {
          className: "mac-input mac-input-sm",
          placeholder: "模型设计师（不变）",
          value: this.batchDraft.model_designer,
          onInput: (e) => {
            this.batchDraft.model_designer = e.target.value;
          },
        })
      )
    );

    // 3. 表清单网格
    const headCheck = el("input", {
      type: "checkbox",
      checked: allVisibleSelected,
      "aria-label": "全选当前列表",
      onChange: (e) => {
        const next = new Set(selectedSet);
        if (e.target.checked) {
          for (const t of filtered) next.add(t.table_name);
        } else {
          for (const t of filtered) next.delete(t.table_name);
        }
        this.setSelectedTables(next);
        this.render();
      },
    });

    const tbody = el(
      "tbody",
      {},
      filtered.length
        ? filtered.map((t) => {
            const checked = selectedSet.has(t.table_name);
            const cfg = t.config || {};
            const pkBadge =
              t.pk_source === "PHYSICAL"
                ? badge(`物理PK(${t.effective_pk.length})`, "ok")
                : t.pk_source === "LOGICAL"
                ? badge(`逻辑PK(${t.effective_pk.length})`, "info")
                : badge("无PK", "warn");
            const bpkBadge =
              (t.business_pk || []).length > 0
                ? badge(`业PK(${t.business_pk.length})`, "ok")
                : badge("未设业PK", "muted");
            const bindText =
              t.bound_col_count > 0
                ? `${t.bound_col_count}列${t.module3_bound_count > 0 ? " (含跨库)" : ""}`
                : "未落标";

            return el(
              "tr",
              { className: checked ? "is-selected" : "" },
              el(
                "td",
                { className: "cbhb-col-chk" },
                el("input", {
                  type: "checkbox",
                  checked,
                  onChange: (e) => {
                    const next = new Set(selectedSet);
                    if (e.target.checked) next.add(t.table_name);
                    else next.delete(t.table_name);
                    this.setSelectedTables(next);
                    this.render();
                  },
                })
              ),
              el(
                "td",
                {},
                el("div", { className: "cbhb-tbl-name mono", text: t.table_name }),
                el("div", { className: "cbhb-tbl-cn muted", text: cfg.table_cn_name || t.table_comment || "（无中文名）" })
              ),
              el(
                "td",
                {},
                buildSelect(vocab.asset_catalog || [], cfg.asset_catalog || "", "选择资产目录...", (e) =>
                  this._quickSaveTableField(t.table_name, "asset_catalog", e.target.value)
                )
              ),
              el(
                "td",
                {},
                buildSelect(vocab.table_type || [], cfg.table_type || "", "表类型...", (e) =>
                  this._quickSaveTableField(t.table_name, "table_type", e.target.value)
                )
              ),
              el(
                "td",
                {},
                buildSelect(vocab.master_replica_flag || [], cfg.master_replica_flag || "", "主/副", (e) =>
                  this._quickSaveTableField(t.table_name, "master_replica_flag", e.target.value)
                )
              ),
              el(
                "td",
                {},
                buildSelect(vocab.retention_policy || [], cfg.retention_policy || "", "保留策略...", (e) =>
                  this._quickSaveTableField(t.table_name, "retention_policy", e.target.value)
                )
              ),
              el(
                "td",
                { className: "cbhb-col-tags" },
                el("div", { className: "cbhb-tag-row" }, pkBadge, bpkBadge),
                el(
                  "div",
                  { className: "cbhb-tag-row muted", style: { fontSize: "11px" } },
                  el("span", { text: `落标: ${bindText}` }),
                  t.fk_count > 0 ? el("span", { text: ` · FK:${t.fk_count}` }) : null
                )
              ),
              el(
                "td",
                { className: "cbhb-col-status" },
                t.is_gov_complete
                  ? badge("完整", "ok")
                  : badge(`缺${(t.missing_gov_fields || []).length}项`, "warn")
              ),
              el(
                "td",
                { className: "cbhb-col-ops" },
                el("button", {
                  type: "button",
                  className: "btn btn-xs btn-ghost",
                  text: "字段/主键",
                  onClick: () => this.onOpenTableColumns(t.table_name),
                })
              )
            );
          })
        : [
            el(
              "tr",
              {},
              el("td", { colSpan: "9", className: "cbhb-empty-cell", text: "没有符合当前筛选条件的库表。" })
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
            el("th", { className: "cbhb-col-chk" }, headCheck),
            el("th", { text: "表名 / 中文名" }),
            el("th", { text: "资产目录" }),
            el("th", { text: "表类型" }),
            el("th", { text: "主副本" }),
            el("th", { text: "数据保留策略" }),
            el("th", { text: "主键 / 业务主键 / 落标" }),
            el("th", { text: "治理状态" }),
            el("th", { text: "操作" })
          )
        ),
        tbody
      )
    );

    clearEl(this.root, filterBar, batchBar, tableWrap);
  }
}
