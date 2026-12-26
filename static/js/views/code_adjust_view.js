/**
 * Data.O.G 数据标准第 4 步：贯标后代码调整 (CodeAdjustView)
 *
 * 全宽双子工作台（无左侧目录树挤压）：
 * - 页签 1：SQL 脚本改写 (SqlRewritePanel)
 * - 页签 2：XML 映射/脚本改写 (XmlRewritePanel)
 * 共享同一份变更底座、Checkpoint、离线 JSON 导入、引擎模式、AI 模型选择与任务进度条，切换零重复配置。
 */

import { migratorApi } from "../api/migrator_api.js";
import { clearEl, downloadBlob, el, svgIcon } from "../core/dom.js";
import { store } from "../core/state.js";
import { undoHub } from "../core/undo_hub.js";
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
    this._restoringUndo = false;
    this._panelUndoSnapshots = { sql: null, xml: null };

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

  _clonePanelPatchMap(panel) {
    const out = new Map();
    if (panel?.selectedPatchesByFile instanceof Map) {
      for (const [fname, set] of panel.selectedPatchesByFile.entries()) {
        out.set(fname, new Set(set || []));
      }
    }
    return out;
  }

  _capturePanelStateSnapshot(panel) {
    if (!panel) return null;
    const fileRes = panel._getActiveResultFile?.() || null;
    const activeFname = fileRes?.filename || "";
    const activePatchIds =
      activeFname && panel.selectedPatchesByFile instanceof Map
        ? new Set(panel.selectedPatchesByFile.get(activeFname) || [])
        : new Set();
    return {
      resultRef: panel.result || null,
      activeFname,
      activePatchIds,
      patchMap: this._clonePanelPatchMap(panel),
      activeScriptId: panel.activeScriptId || "",
      scripts: Array.isArray(panel.scripts)
        ? panel.scripts.map((s) => ({ id: s.id, filename: s.filename, content: String(s.content || "") }))
        : [],
    };
  }

  _observePanelUndoDelta(tabKey, panel) {
    const nextSnap = this._capturePanelStateSnapshot(panel);
    const prevSnap = this._panelUndoSnapshots[tabKey];
    this._panelUndoSnapshots[tabKey] = nextSnap;
    if (this._restoringUndo || !prevSnap || !nextSnap) return;

    const kindLabel = tabKey === "xml" ? "XML" : "SQL";

    // 1. 同一分析结果上的补丁勾选变更
    if (
      prevSnap.resultRef &&
      prevSnap.resultRef === nextSnap.resultRef &&
      prevSnap.activeFname &&
      prevSnap.activeFname === nextSnap.activeFname
    ) {
      const prevSet = prevSnap.activePatchIds;
      const nextSet = nextSnap.activePatchIds;
      const added = [...nextSet].filter((id) => !prevSet.has(id));
      const removed = [...prevSet].filter((id) => !nextSet.has(id));
      if (added.length > 0 || removed.length > 0) {
        const fileRes = panel._getActiveResultFile?.();
        const patchById = new Map((fileRes?.patches || []).map((p) => [p.patch_id, p]));
        const details = [];
        for (const pid of added.slice(0, 12)) {
          const p = patchById.get(pid);
          details.push({
            label: p ? `L${p.line} · ${p.kind || pid}` : String(pid),
            before: "未勾选",
            after: "已采纳",
            tone: "accent",
          });
        }
        for (const pid of removed.slice(0, 12)) {
          const p = patchById.get(pid);
          details.push({
            label: p ? `L${p.line} · ${p.kind || pid}` : String(pid),
            before: "已采纳",
            after: "取消勾选",
            tone: "warn",
          });
        }
        const extra = added.length + removed.length - details.length;
        if (extra > 0) details.push(`其余 ${extra} 处补丁勾选变化…`);

        const targetResultRef = prevSnap.resultRef;
        const targetFname = prevSnap.activeFname;
        const restorePrev = new Set(prevSet);
        const restoreNext = new Set(nextSet);

        undoHub.push({
          scopeAppId: "standard",
          scopeLabel: "数据标准",
          title: `调整 ${kindLabel} 补丁勾选 (${targetFname})`,
          summary: `已采纳 ${prevSet.size} 处 → ${nextSet.size} 处`,
          details,
          undo: async () => {
            if (panel.result !== targetResultRef) {
              Toast.warn("改写结果已更新，该补丁撤销项已失效");
              return;
            }
            this._restoringUndo = true;
            try {
              this.activeTab = tabKey;
              panel.selectedPatchesByFile.set(targetFname, new Set(restorePrev));
              this.render();
              this.onStateUpdate?.();
            } finally {
              this._restoringUndo = false;
            }
          },
          redo: async () => {
            if (panel.result !== targetResultRef) {
              Toast.warn("改写结果已更新，无法重做该补丁勾选");
              return;
            }
            this._restoringUndo = true;
            try {
              this.activeTab = tabKey;
              panel.selectedPatchesByFile.set(targetFname, new Set(restoreNext));
              this.render();
              this.onStateUpdate?.();
            } finally {
              this._restoringUndo = false;
            }
          },
        });
      }
      return;
    }

    // 2. 清空脚本内容或移除脚本文件
    const prevNonEmpty = prevSnap.scripts.filter((s) => s.content.trim().length > 0);
    const nextNonEmpty = nextSnap.scripts.filter((s) => s.content.trim().length > 0);
    const removedFiles = prevSnap.scripts.length > nextSnap.scripts.length;
    const clearedActive =
      !removedFiles &&
      prevNonEmpty.length > nextNonEmpty.length &&
      nextSnap.resultRef === null;

    if ((removedFiles || clearedActive) && prevNonEmpty.length > 0) {
      const prevScriptsClone = prevSnap.scripts.map((s) => ({ ...s }));
      const nextScriptsClone = nextSnap.scripts.map((s) => ({ ...s }));
      const prevActiveId = prevSnap.activeScriptId;
      const nextActiveId = nextSnap.activeScriptId;
      const prevResultRef = prevSnap.resultRef;
      const prevPatchMap = new Map([...prevSnap.patchMap.entries()].map(([k, v]) => [k, new Set(v)]));

      undoHub.push({
        scopeAppId: "standard",
        scopeLabel: "数据标准",
        title: removedFiles ? `移除 ${kindLabel} 脚本` : `清空 ${kindLabel} 脚本内容`,
        summary: `${prevNonEmpty.length} 份非空脚本 → ${nextNonEmpty.length} 份`,
        details: prevNonEmpty.slice(0, 8).map((s) => ({
          label: s.filename,
          before: `${s.content.split(/\r?\n/).length} 行`,
          after: nextSnap.scripts.find((n) => n.id === s.id)?.content?.trim() ? "保留" : "已清空/移除",
          tone: "warn",
        })),
        undo: async () => {
          this._restoringUndo = true;
          try {
            this.activeTab = tabKey;
            panel.scripts = prevScriptsClone.map((s) => ({ ...s }));
            panel.activeScriptId = prevActiveId;
            panel.result = prevResultRef;
            panel.selectedPatchesByFile = new Map(
              [...prevPatchMap.entries()].map(([k, v]) => [k, new Set(v)])
            );
            this.render();
            this.onStateUpdate?.();
          } finally {
            this._restoringUndo = false;
          }
        },
        redo: async () => {
          this._restoringUndo = true;
          try {
            this.activeTab = tabKey;
            panel.scripts = nextScriptsClone.map((s) => ({ ...s }));
            panel.activeScriptId = nextActiveId;
            panel.result = null;
            panel.selectedPatchesByFile = new Map();
            this.render();
            this.onStateUpdate?.();
          } finally {
            this._restoringUndo = false;
          }
        },
      });
    }
  }

  async onShortcutSave() {
    const panel = this.getActivePanel();
    if (panel?.hasResult?.()) {
      const files = panel.result?.files || [];
      if (files.length > 1 && typeof panel.exportZipBundle === "function") {
        await panel.exportZipBundle();
        return true;
      }
      const fileRes = panel._getActiveResultFile?.() || files[0];
      const live = fileRes ? panel._computeLiveOutput?.(fileRes) : null;
      const content = this.activeTab === "xml" ? live?.rewrittenXml : live?.rewrittenSql;
      if (typeof content === "string" && content.length > 0) {
        const ext = this.activeTab === "xml" ? ".xml" : ".sql";
        const baseName = fileRes?.filename || (this.activeTab === "xml" ? "mapping.xml" : "script.sql");
        const fname = baseName.startsWith("rewritten_") ? baseName : `rewritten_${baseName}`;
        const mime = ext === ".xml" ? "application/xml;charset=utf-8" : "text/plain;charset=utf-8";
        downloadBlob(new Blob([content], { type: mime }), fname);
        return { saved: true, message: `已导出 ${fname}` };
      }
    }
    return { saved: true, message: "代码改写工作台状态已就绪" };
  }

  async onShortcutRun() {
    const panel = this.getActivePanel();
    if (panel && !panel.analyzing && typeof panel.runAnalyze === "function") {
      await panel.runAnalyze();
      return true;
    }
    return false;
  }

  onShortcutEscape() {
    const panel = this.getActivePanel();
    if (panel?.hasResult?.() && panel.rightTab && panel.rightTab !== "diff") {
      panel.rightTab = "diff";
      this.render();
      return true;
    }
    return false;
  }

  async onShortcutRefresh() {
    await this.loadContext({ silent: false });
    Toast.info("已刷新生效字段变更底座");
    return true;
  }

  getShortcutHints() {
    return [
      { combo: "Mod+Enter", label: "开始分析与改写当前脚本", category: "当前页面" },
      { combo: "Mod+S", label: "导出改写后的脚本 (.sql / .xml / .zip)", category: "当前页面" },
      { combo: "Mod+Z", label: "撤销补丁勾选或清空脚本", category: "当前页面" },
      { combo: "Alt+R", label: "刷新生效变更底座", category: "当前页面" },
      { displayKeys: ["Esc"], label: "返回差异视图或最小化窗口", category: "当前页面" },
    ];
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
                const prevName = this.externalJsonName;
                const prevText = this.externalJsonText;
                this.externalJsonName = "";
                this.externalJsonText = "";
                if (prevName || prevText) {
                  undoHub.push({
                    scopeAppId: "standard",
                    scopeLabel: "数据标准",
                    title: "清除离线 JSON 变更底座",
                    summary: prevName || "离线台账",
                    details: [
                      {
                        label: "变更来源",
                        before: `离线 JSON (${prevName || "已加载"})`,
                        after: "当前工作区日志",
                        tone: "warn",
                      },
                    ],
                    undo: async () => {
                      this.externalJsonName = prevName;
                      this.externalJsonText = prevText;
                      this.render();
                      this.onStateUpdate?.();
                    },
                    redo: async () => {
                      this.externalJsonName = "";
                      this.externalJsonText = "";
                      this.render();
                      this.onStateUpdate?.();
                    },
                  });
                }
                this.render();
                this.onStateUpdate?.();
              },
            })
          : null
      ),
      el("div", { className: "mac-subbar-group" }, modeSelect, modelSelect)
    );
    clearEl(this.subbarMount, subbar);

    // 3. 挂载当前子工作台内容（SQL 或 XML）并追踪补丁勾选 / 清空脚本撤销点
    const activePanel = this.getActivePanel();
    this._observePanelUndoDelta(this.activeTab === "xml" ? "xml" : "sql", activePanel);
    clearEl(this.contentMount, activePanel.renderBody());
  }
}
