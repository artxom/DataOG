/**
 * Data.O.G 智能数据助手右侧按需滑出检视抽屉 (drawer_pane.js)
 *
 * 包含两个标签页：
 * 1. `tables`: 焦点表与库表结构速览（快速勾选 `@焦点表`、查看字段类型/注释/PK/分布键/DDL）
 * 2. `knowledge`: 参考知识库检视与快速上传（支持从对话引用角标一键定位原文、方言检索、上传文档）
 */

import { knowledgeApi, platformApi } from "../../core/platform_api.js";
import { badge, clearEl, el, pickLocalFile, svgIcon } from "../../core/dom.js";
import { store } from "../../core/state.js";
import {
  isMultiTablePasteText,
  matchPastedTables,
  parseTablePasteList,
} from "../../core/table_paste_parser.js";
import { undoHub } from "../../core/undo_hub.js";
import { Toast } from "../../ui/toast.js";

export class AssistantInspectorDrawer {
  constructor({
    onToggleFocusTable = null,
    onBatchSetFocusTables = null,
    onOpenSettingsKnowledge = null,
    onInsertTablePrompt = null,
  } = {}) {
    this.onToggleFocusTable = onToggleFocusTable;
    this.onBatchSetFocusTables = onBatchSetFocusTables;
    this.onOpenSettingsKnowledge = onOpenSettingsKnowledge;
    this.onInsertTablePrompt = onInsertTablePrompt;

    this.activeTab = "tables"; // tables | knowledge
    this.connectionId = "";
    this.dialect = "DWS";
    this.focusTables = [];
    this.tableKeyword = "";
    this.pasteSummary = null; // { matchedCount, newlyCheckedCount, unmatchedCount, unmatchedList, matchedKeys }
    this.selectedTableDetail = null;
    this.loadingTable = false;

    this.kbQuery = "";
    this.kbHits = [];
    this.activeSectionData = null;
    this.activeChunkId = "";
    this.loadingKb = false;

    this.tableSearchInput = el("input", {
      className: "mac-input mac-input-sm",
      type: "search",
      dataset: { escClear: "1" },
      style: { flex: "1" },
      placeholder: "搜索或粘贴多行表名...",
      onInput: (e) => {
        this.tableKeyword = e.target.value;
        this._renderTablesListOnly();
      },
      onPaste: (e) => this._handleTablePaste(e),
    });
    this.tablePasteBarSlot = el("div");
    this.tableListSlot = el("div", { className: "ai-asst-drawer-list" });

    this.kbSearchInput = el("input", {
      className: "mac-input mac-input-sm",
      type: "search",
      dataset: { escClear: "1" },
      style: { flex: "1" },
      placeholder: "检索参考资料...",
      onInput: (e) => {
        this.kbQuery = e.target.value;
      },
      onKeydown: (e) => {
        if (e.key === "Enter") this.searchKb();
      },
    });

    this.root = el("aside", { className: "ai-asst-drawer" });
  }

  setScope({ connectionId, dialect, focusTables } = {}) {
    if (connectionId !== undefined) {
      if (connectionId !== this.connectionId) {
        this.selectedTableDetail = null;
        this.pasteSummary = null;
      }
      this.connectionId = connectionId;
    }
    if (dialect !== undefined) this.dialect = dialect || "DWS";
    if (Array.isArray(focusTables)) this.focusTables = [...focusTables];
    this.render();
  }

  focusSearch() {
    if (this.activeTab === "tables" && this.connectionId && this.tableSearchInput?.focus) {
      this.tableSearchInput.focus();
      this.tableSearchInput.select?.();
      return true;
    }
    if (this.activeTab === "knowledge" && this.kbSearchInput?.focus) {
      this.kbSearchInput.focus();
      this.kbSearchInput.select?.();
      return true;
    }
    return false;
  }

  clearDetail() {
    if (this.selectedTableDetail) {
      this.selectedTableDetail = null;
      this.render();
      return true;
    }
    if (this.activeSectionData) {
      this.activeSectionData = null;
      this.render();
      return true;
    }
    return false;
  }

  clearPasteSummary() {
    if (!this.pasteSummary) return false;
    this.pasteSummary = null;
    this._renderPasteBar();
    this._renderTablesListOnly();
    return true;
  }

  _handleTablePaste(e) {
    const rawText = e?.clipboardData?.getData?.("text/plain") || "";
    if (!isMultiTablePasteText(rawText)) return;
    e.preventDefault?.();
    this.applyTablePasteText(rawText);
  }

  applyTablePasteText(rawText) {
    if (!this.connectionId) return;
    const tree = store.state.catalogTrees?.[this.connectionId] || {};
    const tables = tree.tables || [];
    const conn = (store.state.connections || []).find((c) => c.connection_id === this.connectionId);
    const ignoredSchemas = conn?.ignored_schemas || tree.ignored_schemas || [];

    const parsed = parseTablePasteList(rawText);
    const entries = parsed?.entries || [];
    if (!entries.length) return;

    const res = matchPastedTables(entries, tables, { ignoredSchemas });
    const matchedFqs = [];
    const seenFq = new Set();
    const collectMatch = (schema, table, key) => {
      const fq = key || (schema ? `${schema}.${table}` : table);
      const low = String(fq || "").toLowerCase();
      if (!low || seenFq.has(low)) return;
      seenFq.add(low);
      matchedFqs.push(fq);
    };

    for (const m of res?.matched || []) {
      collectMatch(m.schema, m.table, m.key);
    }
    for (const amb of res?.ambiguous || []) {
      for (const m of amb.matches || []) {
        collectMatch(m.schema, m.table, m.key);
      }
    }

    const unmatchedRaw = res?.unmatched || [];
    const unmatchedList = unmatchedRaw.map((u) =>
      u.reason === "in_ignored_schema" ? `${u.raw} (已忽略 Schema)` : u.raw
    );

    if (!matchedFqs.length) {
      this.pasteSummary = {
        matchedCount: 0,
        newlyCheckedCount: 0,
        unmatchedCount: unmatchedRaw.length,
        unmatchedList,
        matchedKeys: new Set(),
      };
      this.render();
      Toast.warn(`粘贴的 ${entries.length} 张表均未命中当前库表`);
      return;
    }

    const prevFocus = [...this.focusTables];
    const prevSet = new Set(prevFocus.map((x) => x.toLowerCase()));
    const newlyAdded = matchedFqs.filter((fq) => !prevSet.has(fq.toLowerCase()));
    const nextFocus = [...prevFocus, ...newlyAdded];

    this.tableKeyword = "";
    this.tableSearchInput.value = "";
    this.pasteSummary = {
      matchedCount: matchedFqs.length,
      newlyCheckedCount: newlyAdded.length,
      unmatchedCount: unmatchedRaw.length,
      unmatchedList,
      matchedKeys: seenFq,
    };

    const applyList = (list) => {
      if (typeof this.onBatchSetFocusTables === "function") {
        this.onBatchSetFocusTables([...list], { silentUndo: true });
      } else {
        this.focusTables = [...list];
        this.render();
      }
    };

    if (typeof this.onBatchSetFocusTables === "function") {
      this.onBatchSetFocusTables(nextFocus, { silentUndo: true });
    } else {
      this.focusTables = nextFocus;
      for (const fq of newlyAdded) {
        this.onToggleFocusTable?.(fq);
      }
      this.render();
    }

    if (newlyAdded.length > 0) {
      const details = newlyAdded.slice(0, 20).map((fq) => ({
        label: fq,
        before: "未勾选",
        after: "@焦点表",
        tone: "accent",
      }));
      if (newlyAdded.length > 20) {
        details.push(`… 另有 ${newlyAdded.length - 20} 张表`);
      }
      undoHub.push({
        scopeAppId: "ai_assistant",
        scopeLabel: "智能助手",
        title: `批量粘贴勾选 ${newlyAdded.length} 张焦点表`,
        summary: `已选焦点表 ${prevFocus.length} → ${nextFocus.length} 张`,
        details,
        undo: async () => {
          this.pasteSummary = null;
          applyList(prevFocus);
        },
        redo: async () => {
          this.pasteSummary = {
            matchedCount: matchedFqs.length,
            newlyCheckedCount: newlyAdded.length,
            unmatchedCount: unmatchedRaw.length,
            unmatchedList,
            matchedKeys: new Set(seenFq),
          };
          applyList(nextFocus);
        },
      });
    }

    Toast.success(
      unmatchedRaw.length
        ? `已勾选 ${matchedFqs.length} 张焦点表（新增 ${newlyAdded.length}，未命中 ${unmatchedRaw.length}）`
        : newlyAdded.length > 0
        ? `已批量勾选 ${newlyAdded.length} 张焦点表`
        : `粘贴的 ${matchedFqs.length} 张表均已勾选`
    );
  }

  _renderPasteBar() {
    if (!this.pasteSummary) {
      clearEl(this.tablePasteBarSlot);
      return;
    }
    const { matchedCount, newlyCheckedCount, unmatchedCount, unmatchedList = [] } = this.pasteSummary;
    const hitText =
      matchedCount > 0
        ? newlyCheckedCount > 0
          ? `命中 ${matchedCount} · +${newlyCheckedCount}`
          : `命中 ${matchedCount} 张`
        : "未命中";

    clearEl(
      this.tablePasteBarSlot,
      el(
        "div",
        { className: "tree-paste-bar" },
        el(
          "div",
          { className: "tree-paste-summary" },
          el("span", {
            className: `tree-paste-chip ${matchedCount > 0 ? "is-active" : "is-warn"}`,
            text: hitText,
          }),
          unmatchedCount > 0
            ? el("span", {
                className: "tree-paste-chip is-warn",
                title: unmatchedList.slice(0, 15).join("\n"),
                text: `未命中 ${unmatchedCount}`,
              })
            : null
        ),
        el(
          "div",
          { className: "tree-paste-actions" },
          el("button", {
            type: "button",
            className: "tree-paste-clear",
            text: "清除",
            onClick: () => this.clearPasteSummary(),
          })
        )
      )
    );
  }

  _renderTablesListOnly() {
    const tree = store.state.catalogTrees?.[this.connectionId] || {};
    const tables = tree.tables || [];
    const kw = this.tableKeyword.trim().toLowerCase();
    let filtered = kw
      ? tables.filter((t) => `${t.schema_name}.${t.table_name} ${t.table_comment || ""}`.toLowerCase().includes(kw))
      : tables;

    const focusSet = new Set(this.focusTables.map((x) => x.toLowerCase()));
    const hitSet = this.pasteSummary?.matchedKeys || null;
    if (hitSet && hitSet.size > 0 && !kw) {
      const hits = [];
      const rest = [];
      for (const t of filtered) {
        const fq = t.schema_name ? `${t.schema_name}.${t.table_name}` : t.table_name;
        if (hitSet.has(fq.toLowerCase()) || hitSet.has(String(t.table_name || "").toLowerCase())) {
          hits.push(t);
        } else {
          rest.push(t);
        }
      }
      filtered = [...hits, ...rest];
    }

    const sliceLimit = hitSet && hitSet.size > 80 ? Math.min(filtered.length, hitSet.size + 20) : 80;
    clearEl(
      this.tableListSlot,
      ...filtered.slice(0, sliceLimit).map((t) => {
        const fq = t.schema_name ? `${t.schema_name}.${t.table_name}` : t.table_name;
        const lowFq = fq.toLowerCase();
        const checked = focusSet.has(lowFq) || focusSet.has(String(t.table_name || "").toLowerCase());
        const isHit = Boolean(hitSet && (hitSet.has(lowFq) || hitSet.has(String(t.table_name || "").toLowerCase())));
        return el(
          "div",
          { className: `ai-asst-drawer-item ${checked ? "is-focused" : ""} ${isHit ? "is-paste-hit" : ""}`.trim() },
          el("input", {
            type: "checkbox",
            checked,
            title: "设为 @焦点表 注入上下文",
            onChange: () => this.onToggleFocusTable?.(fq),
          }),
          el(
            "button",
            {
              type: "button",
              className: "ai-asst-drawer-item-btn",
              onClick: () => this.inspectTable(t.schema_name, t.table_name),
            },
            el("span", { className: "mono", style: { fontSize: "12px" }, text: fq }),
            t.table_comment
              ? el("span", { className: "muted", style: { fontSize: "11px" }, text: t.table_comment })
              : null
          )
        );
      })
    );
  }

  async openCitation(chunkId) {
    if (!chunkId) return;
    this.activeTab = "knowledge";
    this.activeChunkId = chunkId;
    this.loadingKb = true;
    this.render();
    try {
      const res = await knowledgeApi.getChunkSection(chunkId, 1);
      this.activeSectionData = res;
    } catch (err) {
      Toast.error(err.message || "读取知识库原文失败");
    } finally {
      this.loadingKb = false;
      this.render();
    }
  }

  async inspectTable(schemaName, tableName) {
    if (!this.connectionId || !tableName) return;
    this.loadingTable = true;
    this.render();
    try {
      const res = await platformApi.getTableDetail(this.connectionId, schemaName || "", tableName, false);
      this.selectedTableDetail = res.table || res;
    } catch (err) {
      Toast.error(err.message || "加载表结构失败");
    } finally {
      this.loadingTable = false;
      this.render();
    }
  }

  async searchKb() {
    if (!this.kbQuery.trim()) return;
    this.loadingKb = true;
    this.render();
    try {
      const res = await knowledgeApi.search({
        query: this.kbQuery.trim(),
        dialect: this.dialect,
        top_k: 6,
        include_builtin: true,
        use_embeddings: true,
      });
      this.kbHits = res.hits || [];
      this.activeSectionData = null;
    } catch (err) {
      Toast.error(err.message || "知识库检索失败");
    } finally {
      this.loadingKb = false;
      this.render();
    }
  }

  async quickUploadDoc() {
    const file = await pickLocalFile(".md,.txt,.sql,.html,.htm,.json,.csv,.docx,.xlsx");
    if (!file) return;
    this.loadingKb = true;
    this.render();
    try {
      const res = await knowledgeApi.uploadDocument(file, {
        dialect: this.dialect || "GENERIC",
      });
      Toast.success(res.message || "参考资料已入库");
      if (this.kbQuery.trim()) {
        await this.searchKb();
      }
    } catch (err) {
      Toast.error(err.message || "上传失败");
    } finally {
      this.loadingKb = false;
      this.render();
    }
  }

  _renderTablesTab() {
    if (!this.connectionId) {
      return el(
        "div",
        { className: "ai-asst-drawer-empty" },
        el("p", { text: "当前处于「离线纯方言模式」，未连接具体数据库。" }),
        el("p", { className: "muted", text: "可在顶栏选择已配置连接以浏览库表与勾选焦点表，或切至「参考知识库」标签查阅方言资料。" })
      );
    }

    const tree = store.state.catalogTrees?.[this.connectionId] || {};
    const tables = tree.tables || [];

    this.tableSearchInput.placeholder = `搜索或粘贴多行表名 (${tables.length} 个对象)...`;
    this.tableSearchInput.value = this.tableKeyword;

    const searchRow = el(
      "div",
      { style: { display: "flex", gap: "6px" } },
      this.tableSearchInput,
      el(
        "button",
        {
          type: "button",
          className: "mac-btn mac-btn-sm",
          title: "刷新库表目录",
          onClick: async () => {
            try {
              const res = await platformApi.refreshMetadataTree(this.connectionId);
              if (res && (res.tree || res.schemas || res.tables)) {
                store.updateCatalogTree(this.connectionId, res.tree || res);
              }
              Toast.success(res.message || "库表目录已刷新");
              this.render();
            } catch (err) {
              Toast.error(err.message);
            }
          },
        },
        svgIcon("refresh", 12)
      )
    );

    this._renderPasteBar();
    this._renderTablesListOnly();

    let detailEl = null;
    if (this.loadingTable) {
      detailEl = el("div", { className: "muted", style: { fontSize: "12px", padding: "8px" }, text: "正在探查字段结构..." });
    } else if (this.selectedTableDetail) {
      const m = this.selectedTableDetail;
      const cols = m.columns || [];
      detailEl = el(
        "div",
        { className: "ai-asst-table-detail" },
        el(
          "div",
          { style: { display: "flex", alignItems: "center", justifyContent: "space-between", gap: "6px" } },
          el("strong", { className: "mono", style: { fontSize: "12px" }, text: `${m.schema_name}.${m.table_name}` }),
          el(
            "button",
            {
              type: "button",
              className: "btn btn-xs",
              text: "引用提问",
              onClick: () => this.onInsertTablePrompt?.(`${m.schema_name}.${m.table_name}`),
            }
          )
        ),
        m.distribute_clause
          ? el("div", { className: "muted mono", style: { fontSize: "11px" }, text: m.distribute_clause })
          : null,
        el(
          "div",
          { className: "ai-asst-table-cols" },
          cols.slice(0, 60).map((c) =>
            el(
              "div",
              { className: "ai-asst-col-row" },
              el("span", { className: "mono", style: { fontWeight: c.is_primary_key ? "700" : "500" }, text: c.column_name }),
              el("span", { className: "muted mono", text: c.data_type }),
              c.column_comment ? el("span", { className: "muted", text: c.column_comment }) : null
            )
          )
        )
      );
    }

    return el(
      "div",
      {
        style: { display: "flex", flexDirection: "column", gap: "10px", height: "100%", minHeight: "0" },
        onPaste: (e) => {
          if (e.target !== this.tableSearchInput) {
            this._handleTablePaste(e);
          }
        },
      },
      searchRow,
      this.tablePasteBarSlot,
      this.tableListSlot,
      detailEl
    );
  }

  _renderKnowledgeTab() {
    this.kbSearchInput.placeholder = `按 ${this.dialect} 检索参考资料...`;
    this.kbSearchInput.value = this.kbQuery;
    const controls = el(
      "div",
      { style: { display: "flex", flexDirection: "column", gap: "8px" } },
      el(
        "div",
        { style: { display: "flex", gap: "6px" } },
        this.kbSearchInput,
        el("button", { type: "button", className: "mac-btn mac-btn-sm mac-btn-primary", text: "检索", onClick: () => this.searchKb() })
      ),
      el(
        "div",
        { style: { display: "flex", alignItems: "center", justifyContent: "space-between", gap: "6px" } },
        el(
          "button",
          { type: "button", className: "mac-btn mac-btn-sm", onClick: () => this.quickUploadDoc() },
          svgIcon("upload", 12),
          `上传 ${this.dialect} 资料`
        ),
        el("button", {
          type: "button",
          className: "btn btn-xs",
          text: "管理全部文档",
          onClick: () => this.onOpenSettingsKnowledge?.(),
        })
      )
    );

    let bodyEl;
    if (this.loadingKb) {
      bodyEl = el("div", { className: "muted", style: { fontSize: "12px", padding: "12px" }, text: "检索知识库中..." });
    } else if (this.activeSectionData) {
      const doc = this.activeSectionData.document || {};
      const secs = this.activeSectionData.sections || [];
      bodyEl = el(
        "div",
        { className: "ai-asst-kb-viewer" },
        el(
          "div",
          { style: { display: "flex", alignItems: "center", justifyContent: "space-between", gap: "6px", marginBottom: "8px" } },
          el("strong", { style: { fontSize: "12.5px" }, text: `《${doc.title || "参考资料"}》` }),
          badge(doc.dialect || this.dialect, "info")
        ),
        secs.map((s) =>
          el(
            "div",
            {
              className: `ai-asst-kb-chunk ${s.chunk_id === this.activeChunkId ? "is-highlighted" : ""}`,
            },
            el("div", { style: { fontSize: "11.5px", fontWeight: "600", marginBottom: "4px" }, text: s.heading_path || "正文" }),
            el("pre", { className: "mono", style: { margin: 0, whiteSpace: "pre-wrap", fontSize: "11.5px", lineHeight: "1.5" }, text: s.content })
          )
        )
      );
    } else if (this.kbHits.length) {
      bodyEl = el(
        "div",
        { className: "ai-asst-kb-viewer" },
        this.kbHits.map((h) =>
          el(
            "button",
            {
              type: "button",
              className: "ai-asst-kb-hit-card",
              onClick: () => this.openCitation(h.chunk_id),
            },
            el(
              "div",
              { style: { display: "flex", alignItems: "center", gap: "6px", flexWrap: "wrap" } },
              badge(h.dialect, "info"),
              el("strong", { style: { fontSize: "12px" }, text: h.doc_title }),
              badge(h.is_builtin ? "速查卡" : "私有资料", h.is_builtin ? "neutral" : "success")
            ),
            el("div", { className: "muted", style: { fontSize: "11px", marginTop: "2px" }, text: h.heading_path }),
            el("div", { style: { fontSize: "11.5px", marginTop: "4px", lineHeight: "1.45" }, text: h.snippet })
          )
        )
      );
    } else {
      bodyEl = el(
        "div",
        { className: "ai-asst-drawer-empty" },
        el("p", { text: "点击对话回复中的「知识引用角标」，或输入关键词搜索当前方言参考资料。" })
      );
    }

    return el(
      "div",
      { style: { display: "flex", flexDirection: "column", gap: "10px", height: "100%", minHeight: "0" } },
      controls,
      bodyEl
    );
  }

  render() {
    const tabs = el(
      "div",
      { className: "ai-asst-drawer-tabs" },
      [
        { id: "tables", label: "库表速览" },
        { id: "knowledge", label: "参考知识库" },
      ].map((t) =>
        el("button", {
          type: "button",
          className: `seg-btn ${this.activeTab === t.id ? "is-active" : ""}`,
          text: t.label,
          onClick: () => {
            this.activeTab = t.id;
            this.render();
          },
        })
      )
    );

    const body = this.activeTab === "tables" ? this._renderTablesTab() : this._renderKnowledgeTab();
    clearEl(this.root, tabs, el("div", { className: "ai-asst-drawer-body" }, body));
  }
}
