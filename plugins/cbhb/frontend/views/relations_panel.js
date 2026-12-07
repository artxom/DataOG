/**
 * Tab 3: 外键关系面板（库内物理外键自动读取 + 人工维护，不含 AI 猜测） (relations_panel.js)
 */

import { badge, clearEl, el } from "/js/core/dom.js";
import { Modal } from "/js/ui/modal.js";
import { Toast } from "/js/ui/toast.js";
import { cbhbApi } from "../api.js";

export class RelationsPanel {
  constructor({ getWorkspace, onReloadWorkspace }) {
    this.getWorkspace = getWorkspace;
    this.onReloadWorkspace = onReloadWorkspace;
    this.root = el("div", { className: "cbhb-panel" });
    this.keyword = "";
    this._tableWrapEl = null;
    this._lastSchemaKey = "";
  }

  destroy() {}

  mount(container) {
    clearEl(container, this.root);
    this.render();
  }

  _openRelationModal(existing = null) {
    const ws = this.getWorkspace();
    if (!ws) return;
    const vocab = ws.vocab || {};
    const tables = (ws.tables || []).map((t) => t.table_name);

    const draft = {
      relation_name: existing?.relation_name || "",
      parent_schema: existing?.parent_schema || ws.schema_name,
      parent_table: existing?.parent_table || tables[0] || "",
      parent_key: existing?.parent_key || "",
      parent_key_type: existing?.parent_key_type || "PrimaryKey",
      parent_key_members: existing?.parent_key_members || "",
      child_schema: existing?.child_schema || ws.schema_name,
      child_table: existing?.child_table || tables[0] || "",
      child_key_name: existing?.child_key_name || "",
      child_key_members: existing?.child_key_members || "",
      cardinality: existing?.cardinality || "1:N",
      assoc_type: existing?.assoc_type || "NonIdentifying",
      relation_type: existing?.relation_type || "NonIdentifying",
      relation_definition: existing?.relation_definition || "",
      relation_desc: existing?.relation_desc || "",
    };

    const mkTableInput = (val, onChange) => {
      const listId = `cbhb-tbl-list-${Math.random().toString(36).slice(2, 8)}`;
      const datalist = el(
        "datalist",
        { id: listId },
        tables.map((t) => el("option", { value: t }))
      );
      const input = el("input", {
        className: "mac-input mac-input-sm",
        list: listId,
        value: val,
        placeholder: "输入或选择表名",
        onInput: (e) => onChange(e.target.value),
      });
      return el("div", {}, input, datalist);
    };

    const fieldRow = (label, node) =>
      el("label", { className: "cbhb-form-field" }, el("span", { className: "cbhb-form-label", text: label }), node);

    const body = el(
      "div",
      { className: "cbhb-form-grid" },
      fieldRow(
        "父表名 (被引用表)",
        mkTableInput(draft.parent_table, (v) => {
          draft.parent_table = v.trim();
        })
      ),
      fieldRow(
        "父键成员 (逗号分隔列名)",
        el("input", {
          className: "mac-input mac-input-sm mono",
          placeholder: "如: cust_no",
          value: draft.parent_key_members,
          onInput: (e) => {
            draft.parent_key_members = e.target.value;
          },
        })
      ),
      fieldRow(
        "子表名 (外键所在表)",
        mkTableInput(draft.child_table, (v) => {
          draft.child_table = v.trim();
        })
      ),
      fieldRow(
        "子键成员 (逗号分隔列名)",
        el("input", {
          className: "mac-input mac-input-sm mono",
          placeholder: "如: cust_no",
          value: draft.child_key_members,
          onInput: (e) => {
            draft.child_key_members = e.target.value;
          },
        })
      ),
      fieldRow(
        "关系名称",
        el("input", {
          className: "mac-input mac-input-sm mono",
          placeholder: "留空自动生成 fk_子表_父表",
          value: draft.relation_name,
          onInput: (e) => {
            draft.relation_name = e.target.value;
          },
        })
      ),
      fieldRow(
        "关系基数",
        el(
          "select",
          {
            className: "mac-input mac-input-sm",
            onChange: (e) => {
              draft.cardinality = e.target.value;
            },
          },
          (vocab.cardinality || ["1:N", "1:1", "N:1", "M:N"]).map((c) =>
            el("option", { value: c, selected: draft.cardinality === c, text: c })
          )
        )
      ),
      fieldRow(
        "关联类型",
        el(
          "select",
          {
            className: "mac-input mac-input-sm",
            onChange: (e) => {
              draft.assoc_type = e.target.value;
              draft.relation_type = e.target.value;
            },
          },
          (vocab.assoc_type || ["NonIdentifying", "Identifying"]).map((a) =>
            el("option", { value: a, selected: draft.assoc_type === a, text: a })
          )
        )
      ),
      fieldRow(
        "关系说明",
        el("input", {
          className: "mac-input mac-input-sm",
          placeholder: "可选业务说明",
          value: draft.relation_desc,
          onInput: (e) => {
            draft.relation_desc = e.target.value;
          },
        })
      )
    );

    const saveBtn = el("button", {
      type: "button",
      className: "mac-btn mac-btn-primary",
      text: existing ? "保存修改" : "添加外键关系",
      onClick: async () => {
        if (!draft.parent_table || !draft.child_table || !draft.parent_key_members.trim() || !draft.child_key_members.trim()) {
          Toast.warn("请完整填写父表、父键成员、子表与子键成员");
          return;
        }
        try {
          const payload = {
            connection_id: ws.connection_id,
            schema_name: ws.schema_name,
            ...draft,
          };
          if (existing?.relation_id) {
            await cbhbApi.updateRelation(existing.relation_id, payload);
            Toast.success("外键关系已更新");
          } else {
            await cbhbApi.createRelation(payload);
            Toast.success("已新增外键关系，并自动联动子表字段外键标记");
          }
          Modal.close("saved");
          await this.onReloadWorkspace();
        } catch (err) {
          Toast.error(err.message || "保存外键关系失败");
        }
      },
    });

    Modal.open({
      title: existing ? "编辑外键关系" : "新增人工外键关系",
      width: "min(620px, 92vw)",
      body,
      footer: [
        el("button", { type: "button", className: "mac-btn mac-btn-ghost", text: "取消", onClick: () => Modal.close("cancel") }),
        saveBtn,
      ],
    });
  }

  async _handleDelete(rel) {
    const ok = await Modal.confirm({
      title: "删除外键关系",
      message: `确定删除关系「${rel.relation_name}」（${rel.parent_table} -> ${rel.child_table}）吗？`,
      confirmText: "删除",
      danger: true,
    });
    if (!ok) return;
    try {
      await cbhbApi.deleteRelation(rel.relation_id);
      Toast.success("已删除外键关系");
      await this.onReloadWorkspace();
    } catch (err) {
      Toast.error(err.message || "删除外键关系失败");
    }
  }

  render() {
    const ws = this.getWorkspace();
    const schemaKey = ws ? `${ws.connection_id}::${ws.schema_name}` : "";
    const prevScroll =
      schemaKey && schemaKey === this._lastSchemaKey && this._tableWrapEl
        ? this._tableWrapEl.scrollTop
        : 0;
    this._lastSchemaKey = schemaKey;

    if (!ws) {
      clearEl(this.root, el("div", { className: "cbhb-empty", text: "请先在左侧选择 Schema。" }));
      return;
    }

    const kw = this.keyword.trim().toLowerCase();
    const list = (ws.relations || []).filter((r) => {
      if (!kw) return true;
      return `${r.relation_name} ${r.parent_table} ${r.child_table} ${r.parent_key_members} ${r.child_key_members}`.toLowerCase().includes(kw);
    });

    const topBar = el(
      "div",
      { className: "cbhb-toolbar-row" },
      el("input", {
        className: "mac-input mac-input-sm cbhb-search-input",
        type: "search",
        placeholder: "搜索关系名、父表或子表...",
        value: this.keyword,
        onInput: (e) => {
          this.keyword = e.target.value;
          this.render();
        },
      }),
      el("span", { className: "muted", text: `共 ${list.length} 条外键关系（来源：物理库探测 / DDM 导入 / 人工配置）` }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm mac-btn-primary",
        text: "+ 新增外键关系",
        onClick: () => this._openRelationModal(null),
      })
    );

    const tbody = el(
      "tbody",
      {},
      list.length
        ? list.map((r) => {
            const srcBadge =
              r.source_type === "PHYSICAL"
                ? badge("物理外键", "ok")
                : r.source_type === "IMPORTED"
                ? badge("DDM 导入", "info")
                : badge("人工配置", "warn");
            return el(
              "tr",
              {},
              el("td", {}, srcBadge),
              el("td", { className: "mono", text: r.relation_name }),
              el("td", { className: "mono", text: `${r.parent_table} (${r.parent_key_members})` }),
              el("td", { className: "mono", text: `${r.child_table} (${r.child_key_members})` }),
              el("td", { className: "cbhb-col-center", text: r.cardinality || "1:N" }),
              el("td", { text: r.assoc_type || "NonIdentifying" }),
              el(
                "td",
                { className: "cbhb-col-ops" },
                el("button", {
                  type: "button",
                  className: "btn btn-xs btn-ghost",
                  text: "编辑",
                  onClick: () => this._openRelationModal(r),
                }),
                el("button", {
                  type: "button",
                  className: "btn btn-xs btn-danger",
                  text: "删除",
                  onClick: () => this._handleDelete(r),
                })
              )
            );
          })
        : [
            el(
              "tr",
              {},
              el("td", { colSpan: "7", className: "cbhb-empty-cell", text: "当前 Schema 暂无外键关系。可点击「刷新库表元数据」读取物理外键，或点击右上角手动新增。" })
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
            el("th", { text: "来源" }),
            el("th", { text: "关系名称" }),
            el("th", { text: "父表 (父键成员)" }),
            el("th", { text: "子表 (子键成员)" }),
            el("th", { text: "基数" }),
            el("th", { text: "关联类型" }),
            el("th", { text: "操作" })
          )
        ),
        tbody
      )
    );

    this._tableWrapEl = tableWrap;
    clearEl(this.root, topBar, tableWrap);
    if (prevScroll > 0) {
      tableWrap.scrollTop = prevScroll;
    }
  }
}
