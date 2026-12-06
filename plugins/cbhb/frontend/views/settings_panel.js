/**
 * Tab 4: Schema 默认值、导出开关与渤海治理词表维护面板 (settings_panel.js)
 */

import { clearEl, el } from "/js/core/dom.js";
import { Modal } from "/js/ui/modal.js";
import { Toast } from "/js/ui/toast.js";
import { cbhbApi } from "../api.js";

const VOCAB_ORDER = [
  ["asset_catalog", "资产目录（三级分类）"],
  ["table_type", "表类型"],
  ["retention_policy", "数据保留策略"],
  ["retention_period", "数据存储期限"],
  ["cleanup_method", "数据清理方式"],
  ["master_replica_flag", "主副本标识"],
  ["replica_source_system", "副本数据来源系统"],
  ["storage_mode", "数据存储方式"],
  ["is_trade_log", "是否交易日志表"],
];

export class SettingsPanel {
  constructor({ getWorkspace, onReloadWorkspace }) {
    this.getWorkspace = getWorkspace;
    this.onReloadWorkspace = onReloadWorkspace;
    this.root = el("div", { className: "cbhb-panel cbhb-settings-scroll" });
    this.savingSettings = false;
    this.savingVocab = false;
  }

  destroy() {}

  mount(container) {
    clearEl(container, this.root);
    this.render();
  }

  async _saveSettings(draft) {
    const ws = this.getWorkspace();
    if (!ws) return;
    this.savingSettings = true;
    this.render();
    try {
      await cbhbApi.saveSchemaSettings({
        connection_id: ws.connection_id,
        schema_name: ws.schema_name,
        ...draft,
      });
      Toast.success("Schema 导出与默认设置已保存");
      await this.onReloadWorkspace();
    } catch (err) {
      Toast.error(err.message || "保存设置失败");
    } finally {
      this.savingSettings = false;
      this.render();
    }
  }

  async _updateVocabKey(vocabKey, nextList) {
    const ws = this.getWorkspace();
    if (!ws) return;
    this.savingVocab = true;
    try {
      await cbhbApi.saveVocab({ [vocabKey]: nextList });
      Toast.success("词表已更新");
      await this.onReloadWorkspace({ silent: true });
      this.render();
    } catch (err) {
      Toast.error(err.message || "更新词表失败");
    } finally {
      this.savingVocab = false;
    }
  }

  async _resetVocab() {
    const ok = await Modal.confirm({
      title: "恢复默认词表",
      message: "确定将所有治理词表恢复为渤海银行样本初始词表吗？自定义新增项将被重置。",
      confirmText: "恢复默认",
      danger: true,
    });
    if (!ok) return;
    try {
      await cbhbApi.resetVocab();
      Toast.success("已恢复默认渤海银行治理词表");
      await this.onReloadWorkspace({ silent: true });
      this.render();
    } catch (err) {
      Toast.error(err.message || "重置词表失败");
    }
  }

  render() {
    const ws = this.getWorkspace();
    if (!ws) {
      clearEl(this.root, el("div", { className: "cbhb-empty", text: "请先在左侧选择 Schema。" }));
      return;
    }

    const s = ws.schema_settings || {};
    const draft = {
      template_profile: s.template_profile || "AUTO",
      default_designer: s.default_designer || "",
      default_storage_mode: s.default_storage_mode || "A1",
      default_security_level: s.default_security_level || "4",
      export_scope: s.export_scope || "ALL",
      include_views: Boolean(s.include_views),
      include_non_pk_indexes: Boolean(s.include_non_pk_indexes),
      fill_extended_std_cols: Boolean(s.fill_extended_std_cols),
    };

    const settingsCard = el(
      "section",
      { className: "mac-group-box cbhb-card" },
      el(
        "div",
        { className: "cbhb-card-head" },
        el("h3", { className: "mac-section-title", text: `1. Schema 级默认值与导出选项（${ws.schema_name}）` }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm mac-btn-primary",
          disabled: this.savingSettings,
          text: this.savingSettings ? "保存中..." : "保存设置",
          onClick: () => this._saveSettings(draft),
        })
      ),
      el(
        "div",
        { className: "cbhb-form-grid" },
        el(
          "label",
          { className: "cbhb-form-field" },
          el("span", { className: "cbhb-form-label", text: "导出模板格式" }),
          el(
            "select",
            {
              className: "mac-input mac-input-sm",
              onChange: (e) => {
                draft.template_profile = e.target.value;
              },
            },
            [
              ["AUTO", `自动匹配（当前解析为 ${ws.resolved_template_profile}）`],
              ["PG", "PG 版（所有字段 29 列 / 关系 17 列）"],
              ["DWS", "DWS 版（所有字段 28 列 / 关系 18 列）"],
            ].map(([v, label]) => el("option", { value: v, selected: draft.template_profile === v, text: label }))
          )
        ),
        el(
          "label",
          { className: "cbhb-form-field" },
          el("span", { className: "cbhb-form-label", text: "导出表范围" }),
          el(
            "select",
            {
              className: "mac-input mac-input-sm",
              onChange: (e) => {
                draft.export_scope = e.target.value;
              },
            },
            [
              ["ALL", "全量表（当前 Schema 下全部表）"],
              ["BOUND_ONLY", "仅已落标表（至少含 1 个绑定数标字段）"],
              ["SELECTED", "仅目录页已勾选表"],
            ].map(([v, label]) => el("option", { value: v, selected: draft.export_scope === v, text: label }))
          )
        ),
        el(
          "label",
          { className: "cbhb-form-field" },
          el("span", { className: "cbhb-form-label", text: "默认模型设计师" }),
          el("input", {
            className: "mac-input mac-input-sm",
            placeholder: "如: 张明（未单独配置的表自动回填）",
            value: draft.default_designer,
            onInput: (e) => {
              draft.default_designer = e.target.value;
            },
          })
        ),
        el(
          "label",
          { className: "cbhb-form-field" },
          el("span", { className: "cbhb-form-label", text: "默认数据存储方式" }),
          el("input", {
            className: "mac-input mac-input-sm",
            value: draft.default_storage_mode,
            onInput: (e) => {
              draft.default_storage_mode = e.target.value;
            },
          })
        ),
        el(
          "label",
          { className: "cbhb-form-field" },
          el("span", { className: "cbhb-form-label", text: "默认安全等级" }),
          el("input", {
            className: "mac-input mac-input-sm",
            value: draft.default_security_level,
            onInput: (e) => {
              draft.default_security_level = e.target.value;
            },
          })
        )
      ),
      el(
        "div",
        { className: "cbhb-switch-list" },
        el(
          "label",
          { className: "cbhb-check-line" },
          el("input", {
            type: "checkbox",
            checked: draft.include_views,
            onChange: (e) => {
              draft.include_views = e.target.checked;
            },
          }),
          el("span", { text: "导出范围包含视图 (VIEW / MATVIEW)" })
        ),
        el(
          "label",
          { className: "cbhb-check-line" },
          el("input", {
            type: "checkbox",
            checked: draft.include_non_pk_indexes,
            onChange: (e) => {
              draft.include_non_pk_indexes = e.target.checked;
            },
          }),
          el("span", { text: "「索引」Sheet 除主键外，一并导出库内真实唯一索引与普通索引" })
        ),
        el(
          "label",
          { className: "cbhb-check-line" },
          el("input", {
            type: "checkbox",
            checked: draft.fill_extended_std_cols,
            onChange: (e) => {
              draft.fill_extended_std_cols = e.target.checked;
            },
          }),
          el("span", { text: "「所有字段」启用数标扩展列填充（数据标准名 / 版本 / 枚举代码 / 主题 / 一二三级分类 / 数据格式）" })
        )
      )
    );

    const vocab = ws.vocab || {};
    const vocabCard = el(
      "section",
      { className: "mac-group-box cbhb-card" },
      el(
        "div",
        { className: "cbhb-card-head" },
        el("h3", { className: "mac-section-title", text: "2. 渤海银行治理属性词表（AI 推断严格限定从此处挑选）" }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm mac-btn-ghost",
          text: "恢复默认词表",
          onClick: () => this._resetVocab(),
        })
      ),
      el(
        "div",
        { className: "cbhb-vocab-list" },
        VOCAB_ORDER.map(([vkey, label]) => {
          const items = Array.isArray(vocab[vkey]) ? [...vocab[vkey]] : [];
          const addInput = el("input", {
            className: "mac-input mac-input-sm",
            placeholder: `新增 ${label} 词条...`,
          });
          const handleAdd = () => {
            const val = addInput.value.trim();
            if (!val) return;
            if (items.includes(val)) {
              Toast.warn("词条已存在");
              return;
            }
            addInput.value = "";
            this._updateVocabKey(vkey, [...items, val]);
          };
          return el(
            "div",
            { className: "cbhb-vocab-group" },
            el(
              "div",
              { className: "cbhb-vocab-head" },
              el("strong", { text: `${label} (${items.length})` }),
              el(
                "div",
                { className: "cbhb-vocab-add" },
                addInput,
                el("button", {
                  type: "button",
                  className: "mac-btn mac-btn-sm mac-btn-ghost",
                  text: "添加",
                  onClick: handleAdd,
                })
              )
            ),
            el(
              "div",
              { className: "cbhb-tag-wrap" },
              items.map((item) =>
                el(
                  "span",
                  { className: "cbhb-vocab-tag" },
                  el("span", { text: item }),
                  el("button", {
                    type: "button",
                    className: "cbhb-tag-del",
                    title: `删除「${item}」`,
                    text: "×",
                    onClick: () => this._updateVocabKey(vkey, items.filter((x) => x !== item)),
                  })
                )
              )
            )
          );
        })
      )
    );

    clearEl(this.root, settingsCard, vocabCard);
  }
}
