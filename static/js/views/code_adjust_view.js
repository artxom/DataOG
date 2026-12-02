/**
 * Data.O.G 数据标准第 4 步：贯标后代码调整 (CodeAdjustView)
 *
 * 全宽双子工作台（无左侧目录树挤压）：
 * - 页签 1：SQL 脚本改写 (SqlRewritePanel)
 * - 页签 2：XML 映射/脚本改写 (XmlRewritePanel)
 * 共享同一份变更底座、Checkpoint、离线 JSON 导入、引擎模式、AI 模型选择与任务进度条，切换零重复配置。
 */

import { migratorApi } from "../api/migrator_api.js";
import { clearEl, el, svgIcon } from "../core/dom.js";
import { store } from "../core/state.js";
import { Modal } from "../ui/modal.js";
import { TaskActivityBar } from "../ui/task_activity_bar.js";
import { Toast } from "../ui/toast.js";
import { decodeFileWithFallback, getMappingsListFromSource } from "./code_adjust/rewrite_utils.js";
import { XmlRewritePanel } from "./code_adjust/xml_rewrite_panel.js";
import { createRiskBadge } from "./standard_migrator/changelog_panel.js";
import { SqlRewritePanel } from "./standard_migrator/sql_rewrite_panel.js";

function makeAbortError() {
  const err = new Error("AbortError");
  err.name = "AbortError";
  return err;
}

export class CodeAdjustView {
  constructor({ onStateUpdate = null } = {}) {
    this.onStateUpdate = onStateUpdate;
    this.activeTab = "sql"; // sql | xml
    this.loadedOnce = false;
    this.loadingContext = false;
    this._contextReqSeq = 0;
    this._destroyed = false;

    // SQL / XML 共享的映射来源与 AI 模型底座配置
    this.context = null;
    this.connectionFilter = "";
    this.checkpointFilter = "";
    this.externalJsonName = "";
    this.externalJsonText = "";
    this.mode = "deterministic"; // deterministic | hybrid
    this.selectedModelValue = ""; // `${provider_id}::${model}`

    this.sqlPanel = new SqlRewritePanel(this);
    this.xmlPanel = new XmlRewritePanel(this);

    this.jsonFileInput = el("input", {
      type: "file",
      accept: ".json,application/json",
      style: { display: "none" },
      onChange: (e) => {
        this._handleJsonFileSelected(e.target.files);
        e.target.value = "";
      },
    });

    this.root = el("section", {
      className: "mac-pane code-adjust-shell",
      style: { flex: "1", minHeight: "0", overflow: "hidden" },
    });
    this.tablistMount = el("div", {});
    this.subbarMount = el("div", {});
    this.activityBar = new TaskActivityBar();
    this.activityBar.el.style.margin = "8px 14px 0";
    this.activityBar.el.style.flexShrink = "0";
    this.contentMount = el("div", {
      style: { flex: "1", minHeight: "0", display: "flex", flexDirection: "column", overflow: "hidden" },
    });

    clearEl(
      this.root,
      this.jsonFileInput,
      this.tablistMount,
      this.subbarMount,
      this.activityBar.el,
      this.contentMount
    );
  }

  destroy() {
    this._destroyed = true;
    this.jsonFileInput?.remove?.();
    this.sqlPanel?.destroy?.();
    this.xmlPanel?.destroy?.();
    this.activityBar?.destroy?.();
  }

  getActivePanel() {
    return this.activeTab === "xml" ? this.xmlPanel : this.sqlPanel;
  }

  getSharedRewriteState() {
    return {
      connectionFilter: this.connectionFilter,
      checkpointFilter: this.checkpointFilter,
      externalJsonName: this.externalJsonName,
      externalJsonText: this.externalJsonText,
      mode: this.mode,
      selectedModelValue: this.selectedModelValue,
      context: this.context,
    };
  }

  getActiveMappingsList() {
    return getMappingsListFromSource(this.externalJsonText, this.context);
  }

  async _runTracked(title, fn, { cancellable = true, exclusive = true } = {}) {
    return this.activityBar.track(
      title,
      async ({ taskId, signal }) => {
        const res = await fn({ taskId, signal });
        if (signal?.aborted) throw makeAbortError();
        return res;
      },
      { prefix: "adj", cancellable, exclusive }
    );
  }

  async ensureLoaded(force = false) {
    if (this.loadedOnce && !force) return;
    await this.loadContext({ silent: true });
    this.loadedOnce = true;
  }

  async refreshOnActivate() {
    await this.loadContext({ silent: true });
    this.loadedOnce = true;
  }

  async loadContext({ silent = false } = {}) {
    const seq = ++this._contextReqSeq;
    this.loadingContext = true;
    try {
      const cpId = this.checkpointFilter ? Number(this.checkpointFilter) : null;
      const res = await migratorApi.getSqlRewriteContext({
        connectionId: this.connectionFilter,
        sinceCheckpointId: cpId,
      });
      if (this._destroyed || seq !== this._contextReqSeq) return;
      this.context = res;
      if (!this.selectedModelValue && res.recommended_model?.value) {
        this.selectedModelValue = res.recommended_model.value;
      }
      this.render();
      this.onStateUpdate?.();
    } catch (err) {
      if (!silent && !this._destroyed && seq === this._contextReqSeq) Toast.error(err.message);
    } finally {
      if (seq === this._contextReqSeq) {
        this.loadingContext = false;
      }
    }
  }

  async _handleJsonFileSelected(fileList) {
    const f = fileList?.[0];
    if (!f) return;
    try {
      const txt = await decodeFileWithFallback(f);
      const parsed = JSON.parse(txt);
      const count =
        (parsed.effective_column_mappings || []).length || (parsed.changes || []).length;
      if (!count) {
        Toast.warn("所选 JSON 文件中未检测到有效字段变更映射");
        return;
      }
      this.externalJsonName = f.name;
      this.externalJsonText = txt;
      Toast.success(`已加载离线变更台账 [${f.name}]（含 ${count} 条映射，SQL / XML 共享生效）`);
      this.render();
      this.onStateUpdate?.();
    } catch (err) {
      Toast.error(`解析 JSON 台账失败：${err.message}`);
    }
  }

  openMappingsModal() {
    const list = this.getActiveMappingsList();
    const rowsWrap = el(
      "div",
      { className: "sql-rewrite-mappings-list" },
      list.length
        ? list.map((m) =>
            el(
              "div",
              { className: "sql-rewrite-mapping-row" },
              el(
                "div",
                { style: { display: "flex", flexDirection: "column", gap: "2px", minWidth: "0" } },
                el("div", {
                  className: "mono",
                  style: { fontWeight: "600", fontSize: "12px" },
                  text: `${m.schema_name}.${m.table_name}: ${m.original_col_name} → ${m.current_col_name}`,
                }),
                el("div", {
                  className: "mono",
                  style: { fontSize: "11px", color: "var(--os-muted)" },
                  text: [
                    `${m.original_col_type || "?"} → ${m.current_col_type || "?"}`,
                    Array.isArray(m.historical_names) && m.historical_names.length > 1
                      ? `历史链: ${m.historical_names.join(" → ")} → ${m.current_col_name}`
                      : "",
                    m.std_code ? `标准: ${m.std_code}` : "",
                  ]
                    .filter(Boolean)
                    .join(" · "),
                })
              ),
              createRiskBadge({ risk_level: m.risk_level || m.highest_risk_level || "L4" })
            )
          )
        : el("div", {
            className: "grid-empty",
            style: { padding: "24px" },
            text: "当前筛选条件下暂无生效中的字段变更映射；请先在贯标队列执行变更，或点击「导入 JSON 底座」加载外部台账。",
          })
    );

    Modal.open({
      title: `当前生效字段净映射底座 (${list.length} 条 · SQL/XML 共享)`,
      body: el(
        "div",
        { style: { display: "flex", flexDirection: "column", gap: "8px" } },
        el("div", {
          style: { fontSize: "11.5px", color: "var(--os-muted)" },
          text: "系统已自动折叠链式变更（如 A→B→C 归并为 A→C 且兼容中间名 B），已回滚记录已自动剔除。",
        }),
        rowsWrap
      ),
      footer: [
        el("button", { type: "button", className: "mac-btn mac-btn-primary", text: "关闭", onClick: () => Modal.close() }),
      ],
    });
  }

  renderHeaderActions() {
    const activePanel = this.getActivePanel();
    const hasResult = Boolean(activePanel?.hasResult?.());
    const analyzing = Boolean(activePanel?.analyzing);
    return el(
      "div",
      { style: { display: "inline-flex", alignItems: "center", gap: "6px" } },
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm",
        text: "改写策略",
        onClick: () => activePanel?.openOptionsModal?.(),
      }),
      hasResult
        ? el("button", {
            type: "button",
            className: "mac-btn mac-btn-sm",
            text: "导出 .zip",
            onClick: () => activePanel?.exportZipBundle?.(),
          })
        : null,
      el(
        "button",
        {
          type: "button",
          className: "mac-btn mac-btn-sm mac-btn-primary",
          disabled: analyzing,
          onClick: () => activePanel?.runAnalyze?.(),
        },
        svgIcon("sparkles", 13),
        el("span", { text: analyzing ? "改写中..." : "开始分析与改写" })
      )
    );
  }

  render() {
    const ctx = this.context;
    const sum = ctx?.summary || { table_count: 0, mapping_count: 0, metadata_cached_tables: 0 };
    const conns = ctx?.connections || store.state.connections || [];
    const cps = ctx?.checkpoints || [];
    const llmModels = ctx?.llm_models || [];
    const readyModels = llmModels.filter((m) => m.ready);

    // 1. 子工作台页签栏（SQL 脚本改写 / XML 映射与脚本改写）
    const sqlCount = this.sqlPanel.scripts.filter((s) => String(s.content || "").trim()).length;
    const xmlCount = this.xmlPanel.scripts.filter((s) => String(s.content || "").trim()).length;
    const tablist = el(
      "div",
      { className: "content-tablist", role: "tablist", "aria-label": "贯标后代码调整子工作台" },
      [
        { id: "sql", label: sqlCount > 0 ? `SQL 脚本改写 (${sqlCount})` : "SQL 脚本改写" },
        { id: "xml", label: xmlCount > 0 ? `XML 映射/脚本改写 (${xmlCount})` : "XML 映射/脚本改写" },
      ].map((t) =>
        el("button", {
          type: "button",
          role: "tab",
          className: "content-tab",
          "aria-selected": String(this.activeTab === t.id),
          text: t.label,
          onClick: () => {
            if (this.activeTab === t.id) return;
            this.activeTab = t.id;
            this.render();
            this.onStateUpdate?.();
          },
        })
      )
    );
    clearEl(this.tablistMount, tablist);

    // 2. 共享 Subbar：数据源 + Checkpoint + 生效底座 + 离线 JSON 导入 + 引擎模式 + AI 模型
    const connSelect = el(
      "select",
      {
        className: "mac-input mac-input-sm",
        "aria-label": "变更来源数据源",
        disabled: Boolean(this.externalJsonText),
        style: { maxWidth: "155px" },
        onChange: (e) => {
          this.connectionFilter = e.target.value;
          this.checkpointFilter = "";
          this.loadContext();
        },
      },
      [
        el("option", { value: "", text: "全部数据源变更" }),
        ...conns.map((c) => {
          const o = el("option", { value: c.connection_id, text: `${c.name}` });
          if (c.connection_id === this.connectionFilter) o.selected = true;
          return o;
        }),
      ]
    );

    const cpSelect = el(
      "select",
      {
        className: "mac-input mac-input-sm",
        "aria-label": "变更起点 Checkpoint",
        disabled: Boolean(this.externalJsonText),
        style: { maxWidth: "165px" },
        onChange: (e) => {
          this.checkpointFilter = e.target.value;
          this.loadContext();
        },
      },
      [
        el("option", { value: "", text: "全部生效变更" }),
        ...cps.map((cp) => {
          const o = el("option", { value: String(cp.id), text: `自 ${cp.name} 起` });
          if (String(cp.id) === String(this.checkpointFilter)) o.selected = true;
          return o;
        }),
      ]
    );

    const activeMappingList = this.getActiveMappingsList();
    const mappingBtn = el("button", {
      type: "button",
      className: "btn btn-xs",
      title: "点击查看当前用于 SQL/XML 改写的所有生效字段净映射明细",
      text: this.externalJsonName
        ? `离线台账 · ${activeMappingList.length} 列映射`
        : `生效底座 · ${sum.table_count || 0} 表 / ${activeMappingList.length} 列映射`,
      onClick: () => this.openMappingsModal(),
    });

    const jsonImportBtn = el("button", {
      type: "button",
      className: "btn btn-xs",
      title: "可选：导入 DataOG_落标变更台账底座.json 进行离线或跨环境改写（SQL/XML 共享）",
      text: this.externalJsonName ? `JSON: ${this.externalJsonName}` : "导入 JSON 底座",
      onClick: () => this.jsonFileInput.click(),
    });

    const modeSelect = el(
      "select",
      {
        className: "mac-input mac-input-sm",
        "aria-label": "改写引擎模式",
        onChange: (e) => {
          this.mode = e.target.value;
          this.render();
        },
      },
      [
        { value: "deterministic", label: "确定性规则引擎 (0 Token)" },
        { value: "hybrid", label: "规则引擎 + AI 手术刀增强" },
      ].map((m) => {
        const o = el("option", { value: m.value, text: m.label });
        if (m.value === this.mode) o.selected = true;
        return o;
      })
    );

    const modelSelect =
      this.mode === "hybrid"
        ? el(
            "select",
            {
              className: "mac-input mac-input-sm",
              "aria-label": "选择 AI 辅助模型",
              style: { maxWidth: "220px" },
              onChange: (e) => {
                this.selectedModelValue = e.target.value;
              },
            },
            readyModels.length
              ? readyModels.map((m) => {
                  const tag = m.model_tier === "lightweight" ? "⚡轻量推荐" : m.provider_name;
                  const o = el("option", {
                    value: m.value,
                    text: `${m.model} (${tag})`,
                  });
                  if (m.value === this.selectedModelValue) o.selected = true;
                  return o;
                })
              : [el("option", { value: "", text: "未配置可用模型（将自动降级）" })]
          )
        : null;

    const subbar = el(
      "div",
      { className: "mac-subbar" },
      el(
        "div",
        { className: "mac-subbar-group" },
        connSelect,
        cpSelect,
        mappingBtn,
        jsonImportBtn,
        this.externalJsonName
          ? el("button", {
              type: "button",
              className: "btn btn-xs btn-ghost",
              title: "清除离线 JSON 台账，恢复读取当前工作区变更日志",
              text: "切回工作区日志",
              onClick: () => {
                this.externalJsonName = "";
                this.externalJsonText = "";
                this.render();
                this.onStateUpdate?.();
              },
            })
          : null
      ),
      el("div", { className: "mac-subbar-group" }, modeSelect, modelSelect)
    );
    clearEl(this.subbarMount, subbar);

    // 3. 挂载当前子工作台内容（SQL 或 XML）
    const activePanel = this.getActivePanel();
    clearEl(this.contentMount, activePanel.renderBody());
  }
}
