/**
 * Data.O.G 独立桌面应用「数据比对」(ComparatorView)
 *
 * Apple HIG 极简四步主线：
 *   顶部跨 Tab 常驻醒目「库对横幅条」(源库 ──▶ 目标库 + 历史未归属收件箱入口)
 *   + 左侧可调宽「当前库对表清单」(按 Schema 分组 + 批量转移/删除)
 *   + 顶栏居中分段控件：
 *     1. 映射与结构 (mapping) -> 2. 血缘解析 (lineage) -> 3. 数据核对 (reconcile) -> 4. 历史回执 (history)
 */

import { badge, clearEl, copyText, el, svgIcon } from "../../core/dom.js";
import { store } from "../../core/state.js";
import {
  isMultiTablePasteText,
  matchPastedTables,
  parseTablePasteList,
} from "../../core/table_paste_parser.js";
import { undoHub } from "../../core/undo_hub.js";
import { contextMenu } from "../../ui/context_menu.js";
import { Modal } from "../../ui/modal.js";
import { SidebarResizer } from "../../ui/sidebar_resizer.js";
import { Toast } from "../../ui/toast.js";
import { comparatorApi } from "./api.js";
import { HistoryWalletPane } from "./history_pane.js";
import { LineageStudioPane } from "./lineage_pane.js";
import { MappingStructurePane } from "./mapping_pane.js";
import { openLinkEditorModal, openStructureExportModal } from "./modals.js";
import {
  openAddPairSimilarityModal,
  openBatchMoveModal,
  openLegacyInboxModal,
  openTemplateImportModal,
} from "./pair_modals.js";
import { ReconcilePane } from "./reconcile_pane.js";

const TAB_DEFS = [
  { id: "mapping", label: "映射与结构" },
  { id: "lineage", label: "血缘解析" },
  { id: "reconcile", label: "数据核对" },
  { id: "history", label: "历史回执" },
];

export class ComparatorView {
  constructor() {
    this.mode = "mapping"; // mapping | lineage | reconcile | history
    this.refreshHeader = null;
    this.overview = null;
    this.links = [];
    this.activeLink = null;
    this.linkPairs = [];
    this.unassignedCount = 0;
    this.activeTableKey = "";
    this.pairKeyword = "";
    this.pasteFilterKeys = null; // Set<std_table_key> | null
    this.pasteSummary = null; // { matchedCount, unmatchedCount, unmatchedList, mode }
    this.linkPickerOpen = false;
    this.batchMode = false;
    this.batchSelected = new Set();
    this.loading = false;
    this.dirty = false;
    this._destroyed = false;

    this.root = el("div", { className: "cmp-root" });
    this.bannerEl = el("div", { className: "cmp-env-banner" });
    this.sidebarEl = el("aside", { className: "mac-sidebar cmp-sidebar" });
    this.mainEl = el("section", { className: "cmp-main" });
    this.splitEl = el("div", { className: "mac-split-view cmp-split" });
    this.resizer = new SidebarResizer({
      storageKey: "dataog.sidebar.comparator",
      rootEl: this.splitEl,
      sidebarEl: this.sidebarEl,
      defaultWidth: 274,
      minWidth: 220,
      maxWidth: 440,
      ariaLabel: "调整比对侧栏宽度",
    });

    // 侧栏常驻搜索框，支持单行搜索与 Excel 多行表名批量粘贴
    this.pairSearchInput = el("input", {
      className: "mac-input input-xs cmp-pair-search",
      type: "search",
      dataset: { escClear: "1" },
      placeholder: "搜索或粘贴多行表名...",
      onInput: (e) => {
        this.pairKeyword = e.target.value;
        if (this.pairKeyword.trim() && (this.pasteFilterKeys || this.pasteSummary)) {
          this.pasteFilterKeys = null;
          this.pasteSummary = null;
          this._renderPasteBar();
        }
        this._renderSidebarListAndFoot();
      },
      onPaste: (e) => this._handleSidebarPaste(e),
    });
    this.sidebarTopBar = el("div", { className: "cmp-sidebar-top" });
    this.pasteBarWrap = el("div");
    this.pairListWrap = el("div", { className: "cmp-pair-list" });
    this.sidebarFootWrap = el("div", { className: "cmp-sidebar-foot" });

    this.mappingPane = new MappingStructurePane({
      onDirtyChange: (d) => {
        this.dirty = Boolean(d);
        this.refreshHeader?.();
      },
      onSaved: (res) => {
        this._applyOverview(res);
      },
      onGoReconcile: () => this.switchMode("reconcile"),
      onGoLineage: () => this.switchMode("lineage"),
      onOpenAddPair: () => this.openAddPairDialog(),
      onOpenTemplateImport: () => this.openTemplateImportDialog(),
      onSelectPair: (key) => this.selectPair(key),
      onReloadCurrent: () =>
        this.loadOverview({
          tableKey: this.activeTableKey,
          linkId: this.activeLink?.link_id || "",
          forceRefresh: true,
        }),
    });

    this.lineagePane = new LineageStudioPane({
      onCommitted: async ({ tableKey = "", linkId = "" } = {}) => {
        if (tableKey) this.activeTableKey = tableKey;
        await this.loadOverview({
          tableKey: this.activeTableKey,
          linkId: linkId || this.activeLink?.link_id || "",
        });
        this.switchMode("mapping");
      },
    });

    this.reconcilePane = new ReconcilePane({
      onRunFinished: async () => {
        if (this.activeLink?.link_id) {
          try {
            const pr = await comparatorApi.listLinkPairs(this.activeLink.link_id);
            this.linkPairs = pr.pairs || this.linkPairs;
            this.renderSidebar();
          } catch (_e) {
            // ignore
          }
        }
      },
    });

    this.historyPane = new HistoryWalletPane({
      onReRunWithConfig: (run) => {
        this.reconcilePane.applyConfigFromRun(run);
        this.switchMode("reconcile");
      },
    });

    this._onDocClick = (e) => {
      if (this._destroyed || !this.linkPickerOpen) return;
      if (this.bannerEl && !this.bannerEl.contains(e.target)) {
        this.linkPickerOpen = false;
        this.renderBanner();
      }
    };
    if (typeof document !== "undefined") {
      document.addEventListener("click", this._onDocClick);
    }

    this._unsubStore = store.subscribe((state, reason) => {
      if ((reason === "connections" || reason === "bootstrap") && this.overview) {
        this.overview.connections = state.connections || [];
      }
    });
  }

  destroy() {
    this._destroyed = true;
    if (typeof document !== "undefined") {
      document.removeEventListener("click", this._onDocClick);
    }
    this.resizer?.destroy();
    this.mappingPane?.destroy?.();
    this.reconcilePane?.destroy();
    this._unsubStore?.();
    this._unsubStore = null;
  }

  async onShortcutSave() {
    if (this.mode === "mapping") {
      if (!this.overview?.active_comparison) {
        return { saved: true, message: "当前无可保存的字段映射" };
      }
      return await this.mappingPane.savePairings();
    }
    if (this.mode === "lineage") {
      if (this.lineagePane.subMode === "excel" && this.lineagePane.excelPreview) {
        await this.lineagePane._commitExcelUpload();
        return { saved: true, message: "已提交 Excel 映射导入" };
      }
      if (this.lineagePane.subMode === "code_ai" && this.lineagePane.activeSession) {
        await this.lineagePane._commitSession();
        return { saved: true, message: "已提交血缘解析映射" };
      }
      return { saved: true, message: "血缘解析工作台已就绪" };
    }
    return { saved: true, message: "数据比对进度已实时保存" };
  }

  onShortcutEscape() {
    // 1) 关闭库对切换浮层
    if (this.linkPickerOpen) {
      this.linkPickerOpen = false;
      this.renderBanner();
      return true;
    }
    // 2) 关闭映射页行内配对浮层
    if (this.mode === "mapping" && this.mappingPane.closeInlinePair()) {
      return true;
    }
    // 3) 清除侧栏批量粘贴筛选条
    if (this._clearPasteFilter()) {
      return true;
    }
    // 4) 退出侧栏批量选择模式
    if (this.batchMode) {
      this.batchMode = false;
      this.batchSelected.clear();
      this.renderSidebar();
      return true;
    }
    // 5) 历史回执页：从回执详情返回列表
    if (this.mode === "history" && this.historyPane.selectedRun) {
      this.historyPane.selectedRun = null;
      this.historyPane.render();
      return true;
    }
    // 6) 数据核对页：从回执返回配置卡（绝不静默中止 running 中的核对任务）
    if (this.mode === "reconcile" && this.reconcilePane.stage === "receipt") {
      this.reconcilePane.stage = "cfg";
      this.reconcilePane.render();
      this.refreshHeader?.();
      return true;
    }
    // 7) 血缘解析页：从活跃解析会话返回新建卡
    if (this.mode === "lineage" && this.lineagePane.activeSession) {
      this.lineagePane.activeSession = null;
      this.lineagePane.render();
      return true;
    }
    // 8) 根层级：交还桌面壳退出最大化或最小化至 Dock
    return false;
  }

  async onShortcutRun() {
    if (this.mode === "reconcile" && this.reconcilePane.stage === "cfg") {
      await this.reconcilePane.startReconcile();
      return true;
    }
    if (this.mode === "mapping") {
      if (this.dirty) {
        await this.mappingPane.savePairings();
        return true;
      }
      if (this.mappingPane.unmatchedSrc.length > 0 && this.mappingPane.unmatchedTgt.length > 0) {
        this.mappingPane.openSmartColumnMatchDialog();
        return true;
      }
    }
    return false;
  }

  onShortcutFocusSearch() {
    if (this.mode === "mapping" && this.mappingPane.focusSearch()) {
      return true;
    }
    if (this.pairSearchInput?.focus) {
      this.pairSearchInput.focus();
      this.pairSearchInput.select?.();
      return true;
    }
    return false;
  }

  async onShortcutRefresh() {
    if (this.mode === "history") {
      await this.historyPane.reload();
      return true;
    }
    if (this.mode === "lineage") {
      await this.lineagePane.refreshSessions();
      this.lineagePane.render();
      return true;
    }
    await this.loadOverview({
      tableKey: this.activeTableKey,
      linkId: this.activeLink?.link_id || "",
      forceRefresh: this.mode === "mapping",
    });
    return true;
  }

  getShortcutHints() {
    return [
      { combo: "Mod+S", label: "保存字段映射 / 提交血缘" },
      { combo: "Mod+Enter", label: "开始核对 / 智能配对字段" },
      { combo: "Mod+F", label: "聚焦字段或表对搜索" },
      { combo: "Mod+Z", label: "撤销映射修改或批量操作" },
      { combo: "Alt+R", label: "刷新表结构与表对清单" },
      { combo: "Escape", label: "关闭浮层 / 退出批量 / 返回列表" },
    ];
  }

  _clearPasteFilter() {
    if (!this.pasteFilterKeys && !this.pasteSummary) return false;
    this.pasteFilterKeys = null;
    this.pasteSummary = null;
    this._renderPasteBar();
    this._renderSidebarListAndFoot();
    return true;
  }

  _handleSidebarPaste(e) {
    const rawText = e?.clipboardData?.getData?.("text/plain") || "";
    if (!isMultiTablePasteText(rawText)) return;
    e.preventDefault?.();
    this.applyPairPasteText(rawText);
  }

  applyPairPasteText(rawText) {
    const parsed = parseTablePasteList(rawText);
    const entries = parsed?.entries || [];
    if (!entries.length) return;

    const candidates = [];
    const seenCandKeys = new Set();
    const keyToPairs = new Map();
    const registerCandidate = (schema, table, pair) => {
      const s = String(schema || "").trim();
      const t = String(table || "").trim();
      if (!t) return;
      const fqKey = s ? `${s}.${t}`.toLowerCase() : t.toLowerCase();
      if (!keyToPairs.has(fqKey)) keyToPairs.set(fqKey, new Set());
      keyToPairs.get(fqKey).add(pair);
      if (!seenCandKeys.has(fqKey)) {
        seenCandKeys.add(fqKey);
        candidates.push({ schema_name: s, table_name: t, _pair: pair });
      }
    };

    for (const p of this.linkPairs || []) {
      registerCandidate(p.source_schema, p.source_table, p);
      registerCandidate(p.target_schema, p.target_table, p);
    }

    const res = matchPastedTables(entries, candidates);
    const matchedPairsMap = new Map();
    const collectByKey = (schema, table, key, item) => {
      if (item?._pair?.std_table_key) {
        matchedPairsMap.set(item._pair.std_table_key, item._pair);
      }
      const lookupKey = String(key || (schema ? `${schema}.${table}` : table) || "").toLowerCase();
      const pairSet = keyToPairs.get(lookupKey);
      if (pairSet) {
        for (const p of pairSet) {
          matchedPairsMap.set(p.std_table_key, p);
        }
      }
    };

    for (const m of res?.matched || []) {
      collectByKey(m.schema, m.table, m.key, m.item);
    }
    for (const amb of res?.ambiguous || []) {
      for (const m of amb.matches || []) {
        collectByKey(m.schema, m.table, m.key, null);
      }
    }

    const unmatchedList = (res?.unmatched || []).map((u) => u.raw).filter(Boolean);
    if (matchedPairsMap.size === 0) {
      this.pasteFilterKeys = null;
      this.pasteSummary = {
        matchedCount: 0,
        unmatchedCount: unmatchedList.length,
        unmatchedList,
        mode: this.batchMode ? "batch" : "filter",
      };
      this._renderPasteBar();
      Toast.warn(`粘贴的 ${entries.length} 张表均未在当前库对中匹配到`);
      return;
    }

    this.pairKeyword = "";
    this.pairSearchInput.value = "";
    const shouldBatch = this.batchMode || matchedPairsMap.size >= 2;

    if (shouldBatch) {
      const prevBatchMode = this.batchMode;
      const prevSelected = new Set(this.batchSelected);
      this.batchMode = true;
      for (const key of matchedPairsMap.keys()) {
        this.batchSelected.add(key);
      }
      const nextSelected = new Set(this.batchSelected);
      const matchedKeys = new Set(matchedPairsMap.keys());
      this.pasteFilterKeys = matchedKeys;
      this.pasteSummary = {
        matchedCount: matchedPairsMap.size,
        unmatchedCount: unmatchedList.length,
        unmatchedList,
        mode: "batch",
      };

      const changed =
        prevBatchMode !== this.batchMode ||
        prevSelected.size !== nextSelected.size ||
        Array.from(nextSelected).some((k) => !prevSelected.has(k));
      if (changed) {
        const matchedEntries = Array.from(matchedPairsMap.entries());
        const details = matchedEntries.slice(0, 20).map(([k, p]) => ({
          label: `${p.source_table} → ${p.target_table}`,
          before: prevSelected.has(k) ? "已勾选" : "未勾选",
          after: "已勾选",
          tone: "accent",
        }));
        if (matchedEntries.length > 20) {
          details.push(`… 另有 ${matchedEntries.length - 20} 对表`);
        }
        undoHub.push({
          scopeAppId: "comparator",
          scopeLabel: "数据比对",
          title: `批量粘贴勾选 ${matchedPairsMap.size} 对表`,
          summary: `原已选 ${prevSelected.size} 对 → 现已选 ${nextSelected.size} 对`,
          details,
          undo: async () => {
            this.batchMode = prevBatchMode;
            this.batchSelected = new Set(prevSelected);
            this.pasteFilterKeys = null;
            this.pasteSummary = null;
            this.renderSidebar();
          },
          redo: async () => {
            this.batchMode = true;
            this.batchSelected = new Set(nextSelected);
            this.pasteFilterKeys = new Set(matchedKeys);
            this.pasteSummary = {
              matchedCount: matchedKeys.size,
              unmatchedCount: unmatchedList.length,
              unmatchedList,
              mode: "batch",
            };
            this.renderSidebar();
          },
        });
      }

      this.renderSidebar();
      Toast.success(
        unmatchedList.length
          ? `已批量选中 ${matchedPairsMap.size} 对表（${unmatchedList.length} 项未命中）`
          : `已批量选中 ${matchedPairsMap.size} 对表`
      );
      return;
    }

    // 仅命中 1 对且未处于批量模式：清爽筛选展示
    this.pasteFilterKeys = new Set(matchedPairsMap.keys());
    this.pasteSummary = {
      matchedCount: matchedPairsMap.size,
      unmatchedCount: unmatchedList.length,
      unmatchedList,
      mode: "filter",
    };
    this._renderPasteBar();
    this._renderSidebarListAndFoot();
    Toast.success(
      unmatchedList.length
        ? `已筛选 ${matchedPairsMap.size} 对表（${unmatchedList.length} 项未命中）`
        : "已定位匹配表对"
    );
  }

  _renderPasteBar() {
    if (!this.pasteSummary) {
      clearEl(this.pasteBarWrap);
      return;
    }
    const { matchedCount, unmatchedCount, unmatchedList = [], mode } = this.pasteSummary;
    const summaryText =
      matchedCount > 0
        ? mode === "batch"
          ? `已选 ${matchedCount} 对`
          : `筛选 ${matchedCount} 对`
        : "无匹配表对";

    clearEl(
      this.pasteBarWrap,
      el(
        "div",
        { className: "tree-paste-bar" },
        el(
          "div",
          { className: "tree-paste-summary" },
          el("span", {
            className: `tree-paste-chip ${matchedCount > 0 ? "is-active" : "is-warn"}`,
            text: summaryText,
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
            onClick: () => this._clearPasteFilter(),
          })
        )
      )
    );
  }

  async _confirmDeleteSinglePair(p) {
    const confirmed = await Modal.confirm({
      title: "删除映射表对",
      message: `确定移除表对「${p.source_table} → ${p.target_table}」吗？`,
      confirmText: "删除",
      danger: true,
    });
    if (!confirmed) return;
    await comparatorApi.deletePair(p.std_table_key);
    Toast.success("已删除表对");
    await this.loadOverview({ linkId: this.activeLink?.link_id || "" });
  }

  _openPairContextMenu(e, p, anchorEl) {
    const srcRef = `${p.source_schema ? `${p.source_schema}.` : ""}${p.source_table || ""}`;
    const tgtRef = `${p.target_schema ? `${p.target_schema}.` : ""}${p.target_table || ""}`;
    const isBatchChecked = this.batchMode && this.batchSelected.has(p.std_table_key);

    contextMenu.open({
      x: e.clientX,
      y: e.clientY,
      title: `${p.source_table} → ${p.target_table}`,
      anchorEl,
      items: [
        {
          label: "打开字段映射",
          icon: "columns",
          onClick: async () => {
            await this.selectPair(p.std_table_key);
            if (this.mode !== "mapping") {
              await this.switchMode("mapping");
            }
          },
        },
        {
          label: "去核对数据",
          icon: "activity",
          onClick: async () => {
            await this.selectPair(p.std_table_key);
            await this.switchMode("reconcile");
          },
        },
        {
          label: "切换批量选择",
          icon: "check",
          checked: isBatchChecked,
          onClick: () => {
            if (!this.batchMode) {
              this.batchMode = true;
              this.batchSelected.add(p.std_table_key);
            } else if (this.batchSelected.has(p.std_table_key)) {
              this.batchSelected.delete(p.std_table_key);
            } else {
              this.batchSelected.add(p.std_table_key);
            }
            this.renderSidebar();
          },
        },
        { type: "divider" },
        {
          label: "复制源表名",
          icon: "copy",
          onClick: async () => {
            await copyText(srcRef);
            Toast.success(`已复制：${srcRef}`);
          },
        },
        {
          label: "复制目标表名",
          icon: "copy",
          onClick: async () => {
            await copyText(tgtRef);
            Toast.success(`已复制：${tgtRef}`);
          },
        },
        {
          label: "导出对标模板",
          icon: "download",
          onClick: () =>
            comparatorApi.downloadPairingTemplate({
              tableKey: p.std_table_key,
              linkId: this.activeLink?.link_id || "",
            }),
        },
        { type: "divider" },
        {
          label: "删除表对",
          icon: "trash",
          tone: "danger",
          onClick: () => this._confirmDeleteSinglePair(p),
        },
      ],
    });
  }

  getHeaderParts() {
    const modeLabel = TAB_DEFS.find((t) => t.id === this.mode)?.label || "数据比对";
    const lk = this.activeLink;
    const summaryLabel =
      lk?.source_connection_name && lk?.target_connection_name
        ? `${lk.source_connection_name} → ${lk.target_connection_name}`
        : lk?.name || "数据比对";
    store.setAppSummary("comparator", `${summaryLabel} · ${modeLabel}`);

    const center = el(
      "div",
      { className: "seg-group" },
      TAB_DEFS.map((t) =>
        el("button", {
          type: "button",
          className: `seg-btn ${this.mode === t.id ? "is-active" : ""}`,
          text: t.label,
          onClick: () => this.switchMode(t.id),
        })
      )
    );

    const rightBtns = [];
    if (this.mode === "mapping") {
      rightBtns.push(
        el(
          "button",
          {
            type: "button",
            className: "mac-btn mac-btn-sm",
            title: "强制重新从数据源读取表结构",
            onClick: () =>
              this.loadOverview({
                tableKey: this.activeTableKey,
                linkId: this.activeLink?.link_id || "",
                forceRefresh: true,
              }),
          },
          svgIcon("refresh", 13),
          el("span", { text: "刷新" })
        ),
        el(
          "button",
          {
            type: "button",
            className: "mac-btn mac-btn-sm",
            onClick: () => openStructureExportModal(),
          },
          svgIcon("download", 13),
          el("span", { text: "导出结构" })
        ),
        el("button", {
          type: "button",
          className: `mac-btn mac-btn-sm ${this.dirty ? "mac-btn-primary" : ""}`,
          text: this.dirty ? "保存映射 *" : "保存映射",
          onClick: () => this.mappingPane.savePairings(),
        })
      );
    } else if (this.mode === "reconcile" && this.reconcilePane.stage === "cfg") {
      rightBtns.push(
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm mac-btn-primary",
          text: "开始核对",
          onClick: () => this.reconcilePane.startReconcile(),
        })
      );
    }

    return {
      center,
      right: el("div", { style: { display: "flex", alignItems: "center", gap: "6px" } }, ...rightBtns),
    };
  }

  async mount(container, context = null, refreshHeader = null) {
    this.refreshHeader = refreshHeader;
    if (context?.mode && TAB_DEFS.some((t) => t.id === context.mode)) {
      this.mode = context.mode;
    }
    if (context?.tableKey) {
      this.activeTableKey = context.tableKey;
    }

    clearEl(
      this.sidebarEl,
      this.sidebarTopBar,
      this.pairSearchInput,
      this.pasteBarWrap,
      this.pairListWrap,
      this.sidebarFootWrap
    );
    clearEl(this.splitEl, this.sidebarEl, this.resizer.el, this.mainEl);
    clearEl(this.root, this.bannerEl, this.splitEl);
    clearEl(container, this.root);
    this.resizer.attach(this.sidebarEl);

    this.renderBanner();
    this.renderSidebar();
    this.renderMain();
    this.refreshHeader?.();

    await this.loadOverview({
      tableKey: this.activeTableKey,
      linkId: context?.linkId || "",
    });
  }

  async switchMode(nextMode) {
    if (!TAB_DEFS.some((t) => t.id === nextMode)) return;
    this.mode = nextMode;
    this.linkPickerOpen = false;
    this.renderBanner();
    this.renderMain();
    this.refreshHeader?.();
    if (nextMode === "lineage") {
      await this.lineagePane.hydrate({
        activeLink: this.activeLink,
        activeTableKey: this.activeTableKey,
      });
    } else if (nextMode === "reconcile") {
      this.reconcilePane.hydrate({
        activeLink: this.activeLink,
        linkPairs: this.linkPairs,
        activeTableKey: this.activeTableKey,
        activeComparison: this.overview?.active_comparison,
        presets: this.overview?.whitelist_presets || [],
      });
    } else if (nextMode === "history") {
      await this.historyPane.hydrate({ activeLinkId: this.activeLink?.link_id || "" });
    }
  }

  async loadOverview({ tableKey = "", linkId = "", forceRefresh = false } = {}) {
    this.loading = true;
    try {
      const res = await comparatorApi.getOverview({
        tableKey,
        linkId,
        forceRefresh,
      });
      if (this._destroyed) return;
      this._applyOverview(res);
    } catch (err) {
      Toast.error(err.message);
    } finally {
      this.loading = false;
    }
  }

  _applyOverview(res) {
    if (!res) return;
    const prevLinkId = this.activeLink?.link_id || "";
    this.overview = res;
    this.links = res.links || [];
    this.activeLink = res.active_link || this.links[0] || null;
    this.linkPairs = res.link_pairs || [];
    this.unassignedCount = Number(res.unassigned_count || 0);
    this.activeTableKey = res.active_table_key || "";
    this.dirty = false;
    if (prevLinkId && this.activeLink?.link_id && prevLinkId !== this.activeLink.link_id) {
      this.pasteFilterKeys = null;
      this.pasteSummary = null;
    }
    // 清理已不存在的批量勾选项与粘贴筛选键
    const validKeys = new Set(this.linkPairs.map((p) => p.std_table_key));
    for (const k of Array.from(this.batchSelected)) {
      if (!validKeys.has(k)) this.batchSelected.delete(k);
    }
    if (this.pasteFilterKeys) {
      for (const k of Array.from(this.pasteFilterKeys)) {
        if (!validKeys.has(k)) this.pasteFilterKeys.delete(k);
      }
      if (this.pasteFilterKeys.size === 0) {
        this.pasteFilterKeys = null;
        this.pasteSummary = null;
      }
    }

    this.mappingPane.hydrate({
      overview: this.overview,
      activeLink: this.activeLink,
      activeTableKey: this.activeTableKey,
    });
    this.reconcilePane.hydrate({
      activeLink: this.activeLink,
      linkPairs: this.linkPairs,
      activeTableKey: this.activeTableKey,
      activeComparison: this.overview?.active_comparison,
      presets: this.overview?.whitelist_presets || [],
    });

    this.renderBanner();
    this.renderSidebar();
    this.renderMain();
    this.refreshHeader?.();
  }

  async selectPair(tableKey) {
    if (!tableKey) return;
    this.activeTableKey = tableKey;
    this._renderSidebarListAndFoot();
    try {
      const res = await comparatorApi.comparePair({
        tableKey,
        sourceConnectionId: this.activeLink?.source_connection_id || "",
        targetConnectionId: this.activeLink?.target_connection_id || "",
      });
      if (this._destroyed) return;
      if (this.overview) {
        this.overview.active_table_key = res.active_table_key || tableKey;
        this.overview.active_comparison = res.active_comparison;
      }
      this.dirty = false;
      this.mappingPane.hydrate({
        overview: this.overview,
        activeLink: this.activeLink,
        activeTableKey: this.activeTableKey,
      });
      this.reconcilePane.hydrate({
        activeLink: this.activeLink,
        linkPairs: this.linkPairs,
        activeTableKey: this.activeTableKey,
        activeComparison: this.overview?.active_comparison,
        presets: this.overview?.whitelist_presets || [],
      });
      this.refreshHeader?.();
    } catch (err) {
      Toast.error(err.message);
    }
  }

  openLinkDialog(linkToEdit = null) {
    this.linkPickerOpen = false;
    this.renderBanner();
    openLinkEditorModal({
      link: linkToEdit,
      connections: this.overview?.connections || store.state.connections || [],
      presets: this.overview?.whitelist_presets || [],
      canDelete: this.links.length > 1,
      onSaved: async (saved) => {
        await this.loadOverview({ linkId: saved?.link_id || "" });
      },
      onDeleted: async (res) => {
        await this.loadOverview({ linkId: res?.active_link_id || "" });
      },
    });
  }

  openAddPairDialog() {
    if (!this.activeLink) return;
    openAddPairSimilarityModal({
      link: this.activeLink,
      sourceTables: this.overview?.source_connection?.tables || [],
      targetTables: this.overview?.target_connection?.tables || [],
      onAdded: async (res) => {
        const firstKey = (res.table_keys || [])[0] || this.activeTableKey;
        await this.loadOverview({ tableKey: firstKey, linkId: this.activeLink.link_id });
      },
    });
  }

  openLegacyInboxDialog() {
    this.linkPickerOpen = false;
    this.renderBanner();
    openLegacyInboxModal({
      links: this.links,
      connections: this.overview?.connections || store.state.connections || [],
      onChanged: async (focusLinkId = "") => {
        await this.loadOverview({ linkId: focusLinkId || this.activeLink?.link_id || "" });
      },
    });
  }

  openTemplateImportDialog() {
    openTemplateImportModal({
      activeLink: this.activeLink,
      activeTableKey: this.activeTableKey,
      onImported: async (res) => {
        this._applyOverview(res);
      },
    });
  }

  openBatchMoveDialog() {
    const keys = Array.from(this.batchSelected);
    if (!keys.length) return;
    const prevLinkId = this.activeLink?.link_id || "";
    const prevLinkName =
      this.activeLink?.name ||
      `${this.activeLink?.source_connection_name || "源库"} → ${this.activeLink?.target_connection_name || "目标库"}`;
    const movedLabels = keys.map((k) => {
      const found = this.linkPairs.find((p) => p.std_table_key === k);
      return found ? `${found.source_table} → ${found.target_table}` : k;
    });

    openBatchMoveModal({
      tableKeys: keys,
      currentLinkId: prevLinkId,
      links: this.links,
      connections: this.overview?.connections || store.state.connections || [],
      onMoved: async (res) => {
        const targetLinkId = res?.target_link_id || "__unassigned__";
        const targetLink = this.links.find((l) => l.link_id === targetLinkId);
        const targetLinkName =
          targetLinkId === "__unassigned__"
            ? "历史未归属收件箱"
            : targetLink?.name ||
              (targetLink
                ? `${targetLink.source_connection_name || ""} → ${targetLink.target_connection_name || ""}`
                : targetLinkId);
        if (prevLinkId) {
          const details = movedLabels.slice(0, 20).map((label) => ({
            label,
            before: prevLinkName,
            after: targetLinkName,
            tone: "accent",
          }));
          if (movedLabels.length > 20) {
            details.push(`… 另有 ${movedLabels.length - 20} 对表`);
          }
          undoHub.push({
            scopeAppId: "comparator",
            scopeLabel: "数据比对",
            title: `批量转移 ${keys.length} 对表`,
            summary: `${prevLinkName} → ${targetLinkName}`,
            details,
            undo: async () => {
              await comparatorApi.batchMovePairs({
                table_keys: keys,
                target_link_id: prevLinkId,
              });
              await this.loadOverview({ linkId: prevLinkId });
            },
            redo: async () => {
              await comparatorApi.batchMovePairs({
                table_keys: keys,
                target_link_id: targetLinkId,
              });
              await this.loadOverview({ linkId: prevLinkId });
            },
          });
        }
        this.batchSelected.clear();
        this.batchMode = false;
        this.pasteFilterKeys = null;
        this.pasteSummary = null;
        await this.loadOverview({ linkId: prevLinkId });
      },
    });
  }

  renderBanner() {
    const lk = this.activeLink;
    const isSame = lk?.link_mode === "same_db";
    const srcName = lk?.source_connection_name || "未绑定来源库";
    const tgtName = lk?.target_connection_name || "未绑定目标库";
    const srcDb = lk?.source_db_type || "未连";
    const tgtDb = lk?.target_db_type || "未连";

    const switcherBtn = el(
      "button",
      {
        type: "button",
        className: `cmp-env-pill ${this.linkPickerOpen ? "is-open" : ""}`,
        title: "点击切换比对库对",
        onClick: (e) => {
          e.stopPropagation();
          this.linkPickerOpen = !this.linkPickerOpen;
          this.renderBanner();
        },
      },
      el(
        "span",
        { className: "cmp-env-node" },
        badge(srcDb, lk?.source_connection_id ? "info" : "neutral"),
        el("span", { className: "cmp-env-dbname", text: srcName })
      ),
      el(
        "span",
        { className: "cmp-env-arrow" },
        el("span", { className: "cmp-env-mode-tag", text: isSame ? "同库" : "跨库" }),
        el("span", { className: "mono", text: "──▶" })
      ),
      el(
        "span",
        { className: "cmp-env-node" },
        badge(tgtDb, lk?.target_connection_id ? "success" : "neutral"),
        el("span", { className: "cmp-env-dbname", text: tgtName })
      ),
      svgIcon("chevronDown", 13)
    );

    let popover = null;
    if (this.linkPickerOpen) {
      popover = el(
        "div",
        {
          className: "cmp-link-popover",
          onClick: (e) => e.stopPropagation(),
        },
        el(
          "div",
          { className: "cmp-link-pop-head" },
          el("span", { text: `切换比对库对 (${this.links.length})` }),
          el("span", { className: "cmp-group-sub", style: { marginTop: "0" }, text: "点击即切换工作台上下文" })
        ),
        el(
          "div",
          { className: "cmp-link-pop-list" },
          ...this.links.map((item) => {
            const isAct = item.link_id === lk?.link_id;
            const itemSrc = item.source_connection_name || "未选源库";
            const itemTgt = item.target_connection_name || "未选目标库";
            return el(
              "button",
              {
                type: "button",
                className: `cmp-link-pop-item ${isAct ? "is-active" : ""}`,
                onClick: async () => {
                  this.linkPickerOpen = false;
                  this.batchSelected.clear();
                  await comparatorApi.activateLink(item.link_id);
                  await this.loadOverview({ linkId: item.link_id });
                },
              },
              el(
                "div",
                { style: { minWidth: "0", flex: "1" } },
                el("div", {
                  className: "cmp-link-pop-title",
                  text: `${itemSrc} → ${itemTgt}`,
                }),
                el("div", {
                  className: "cmp-group-sub mono",
                  text: [
                    `${item.source_db_type || "未连"} → ${item.target_db_type || "未连"}`,
                    item.link_mode === "same_db" ? "同库上下游" : "跨库比对",
                    item.name && item.name !== `${itemSrc} → ${itemTgt}` ? item.name : "",
                  ]
                    .filter(Boolean)
                    .join(" · "),
                })
              ),
              badge(`${item.pair_count || 0} 对`, isAct ? "info" : "neutral")
            );
          })
        ),
        el(
          "div",
          { className: "cmp-link-pop-foot" },
          el("button", {
            type: "button",
            className: "mac-btn mac-btn-sm mac-btn-ghost",
            text: "+ 新建库对",
            onClick: () => this.openLinkDialog(null),
          }),
          this.unassignedCount > 0
            ? el("button", {
                type: "button",
                className: "mac-btn mac-btn-sm cmp-inbox-btn",
                text: `管理 ${this.unassignedCount} 条历史未归属表对`,
                onClick: () => this.openLegacyInboxDialog(),
              })
            : null
        )
      );
    }

    const leftCluster = el(
      "div",
      { className: "cmp-banner-left" },
      el("span", { className: "cmp-banner-kicker", text: "当前库对" }),
      el("div", { className: "cmp-env-switcher-wrap" }, switcherBtn, popover),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm mac-btn-ghost",
        text: "+ 新建库对",
        onClick: () => this.openLinkDialog(null),
      }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm mac-btn-ghost",
        title: "修改当前库对的数据源、名称或默认过滤条件",
        text: "编辑库对",
        onClick: () => this.openLinkDialog(lk),
      })
    );

    const rightCluster = el(
      "div",
      { className: "cmp-banner-right" },
      el("span", { className: "cmp-group-sub cmp-tabular", style: { marginTop: "0" }, text: `${this.linkPairs.length} 对表` }),
      this.unassignedCount > 0
        ? el(
            "button",
            {
              type: "button",
              className: "cmp-inbox-btn",
              title: "查看并归组旧版本遗留或未指定库对的历史映射表对",
              onClick: () => this.openLegacyInboxDialog(),
            },
            el("span", { text: "历史未归属表对" }),
            el("span", { className: "cmp-inbox-count cmp-tabular", text: String(this.unassignedCount) }),
            el("span", { text: "→ 去归组" })
          )
        : null,
      el(
        "button",
        {
          type: "button",
          className: "mac-btn mac-btn-sm",
          title: "下载新版四级库环境模板或导入 Excel 映射",
          onClick: () => this.openTemplateImportDialog(),
        },
        svgIcon("upload", 12),
        el("span", { text: "模板与导入" })
      )
    );

    clearEl(this.bannerEl, leftCluster, rightCluster);
  }

  renderSidebar() {
    clearEl(
      this.sidebarTopBar,
      el("span", { className: "cmp-sidebar-title cmp-tabular", text: `当前库对表清单 (${this.linkPairs.length})` }),
      this.linkPairs.length > 0
        ? el("button", {
            type: "button",
            className: `cmp-batch-toggle ${this.batchMode ? "is-active" : ""}`,
            text: this.batchMode ? "完成管理" : "批量转移",
            onClick: () => {
              this.batchMode = !this.batchMode;
              this.batchSelected.clear();
              if (!this.batchMode) {
                this.pasteFilterKeys = null;
                this.pasteSummary = null;
              }
              this.renderSidebar();
            },
          })
        : null
    );
    this.pairSearchInput.value = this.pairKeyword;
    this._renderPasteBar();
    this._renderSidebarListAndFoot();
  }

  _renderSidebarListAndFoot() {
    const kw = this.pairKeyword.trim().toLowerCase();
    const visiblePairs = this.linkPairs.filter((p) => {
      if (this.pasteFilterKeys && !this.pasteFilterKeys.has(p.std_table_key)) {
        return false;
      }
      if (!kw) return true;
      return `${p.source_schema}.${p.source_table} ${p.target_schema}.${p.target_table} ${p.std_table_key}`
        .toLowerCase()
        .includes(kw);
    });

    // 按 来源Schema → 目标Schema 分组展示
    const groups = new Map();
    for (const p of visiblePairs) {
      const gk = `${p.source_schema || "default"} → ${p.target_schema || "default"}`;
      if (!groups.has(gk)) groups.set(gk, []);
      groups.get(gk).push(p);
    }

    const listNodes = [];
    if (!visiblePairs.length) {
      listNodes.push(
        el("div", {
          className: "cmp-group-sub",
          style: { textAlign: "center", padding: "28px 10px" },
          text: this.linkPairs.length ? "无匹配表对" : "当前库对暂无表对，点击下方添加",
        })
      );
    } else {
      for (const [gk, items] of groups.entries()) {
        listNodes.push(
          el(
            "div",
            { className: "cmp-schema-group" },
            el(
              "div",
              { className: "cmp-schema-group-head mono" },
              el("span", { text: gk }),
              el("span", { className: "cmp-tabular", text: String(items.length) })
            ),
            ...items.map((p) => {
              const isActive = p.std_table_key === this.activeTableKey;
              const isBatchChk = this.batchSelected.has(p.std_table_key);
              const rec = p.last_reconcile;
              let statusNode = badge(`${p.paired_count || p.column_count || 0} 列`, "neutral");
              if (rec?.status === "matched") statusNode = badge("数据一致", "success");
              else if (rec?.status === "diff") statusNode = badge("存在差异", "warn");
              else if (p.is_multi_source) statusNode = badge("N:1 多源", "info");

              const sameTbl =
                String(p.source_table || "").toLowerCase() === String(p.target_table || "").toLowerCase();

              const isPasteHit = Boolean(this.pasteFilterKeys?.has(p.std_table_key));
              return el(
                "div",
                {
                  className: `cmp-pair-item ${isActive ? "is-active" : ""} ${isBatchChk ? "is-batch-checked" : ""} ${isPasteHit ? "is-paste-hit" : ""}`.trim(),
                  role: "button",
                  tabindex: "0",
                  onContextmenu: (e) => {
                    e.preventDefault();
                    e.stopPropagation();
                    this._openPairContextMenu(e, p, e.currentTarget);
                  },
                  onClick: () => {
                    if (this.batchMode) {
                      if (this.batchSelected.has(p.std_table_key)) this.batchSelected.delete(p.std_table_key);
                      else this.batchSelected.add(p.std_table_key);
                      this._renderSidebarListAndFoot();
                    } else {
                      this.selectPair(p.std_table_key);
                    }
                  },
                  onKeydown: (e) => {
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      if (this.batchMode) {
                        if (this.batchSelected.has(p.std_table_key)) this.batchSelected.delete(p.std_table_key);
                        else this.batchSelected.add(p.std_table_key);
                        this._renderSidebarListAndFoot();
                      } else {
                        this.selectPair(p.std_table_key);
                      }
                    }
                  },
                },
                el(
                  "div",
                  { className: "cmp-pair-title-row" },
                  this.batchMode
                    ? el("input", {
                        type: "checkbox",
                        checked: isBatchChk,
                        onClick: (e) => e.stopPropagation(),
                        onChange: (e) => {
                          if (e.target.checked) this.batchSelected.add(p.std_table_key);
                          else this.batchSelected.delete(p.std_table_key);
                          this._renderSidebarListAndFoot();
                        },
                      })
                    : null,
                  el("span", {
                    className: "cmp-pair-name",
                    title: `${p.source_schema}.${p.source_table} → ${p.target_schema}.${p.target_table}`,
                    text: sameTbl ? p.target_table : p.source_table,
                  }),
                  !this.batchMode
                    ? el(
                        "button",
                        {
                          type: "button",
                          className: "cmp-icon-btn cmp-pair-del-btn",
                          style: { width: "22px", height: "22px" },
                          title: "删除该映射表对",
                          onClick: async (e) => {
                            e.stopPropagation();
                            await this._confirmDeleteSinglePair(p);
                          },
                        },
                        svgIcon("trash", 11)
                      )
                    : null
                ),
                !sameTbl
                  ? el("div", {
                      className: "cmp-pair-target-sub mono",
                      title: `${p.target_schema}.${p.target_table}`,
                      text: `↳ ${p.target_table}`,
                    })
                  : null,
                el(
                  "div",
                  { className: "cmp-pair-sub" },
                  el("span", { text: p.key_col_count ? `主键 ${p.key_col_count}` : "未设主键" }),
                  statusNode
                )
              );
            })
          )
        );
      }
    }

    clearEl(this.pairListWrap, ...listNodes);

    if (this.batchMode) {
      clearEl(
        this.sidebarFootWrap,
        el(
          "div",
          { style: { width: "100%", display: "flex", flexDirection: "column", gap: "6px" } },
          el(
            "div",
            { style: { display: "flex", justifyContent: "space-between", alignItems: "center", fontSize: "11.5px", color: "var(--os-text-secondary)" } },
            el("span", { className: "cmp-tabular", text: `已选 ${this.batchSelected.size} 对` }),
            el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm mac-btn-ghost",
              style: { padding: "2px 6px", color: "var(--os-accent)" },
              text: this.batchSelected.size === visiblePairs.length && visiblePairs.length ? "取消全选" : "全选",
              onClick: () => {
                if (this.batchSelected.size === visiblePairs.length) {
                  this.batchSelected.clear();
                } else {
                  visiblePairs.forEach((p) => this.batchSelected.add(p.std_table_key));
                }
                this._renderSidebarListAndFoot();
              },
            })
          ),
          el(
            "div",
            { style: { display: "flex", gap: "6px" } },
            el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm mac-btn-primary",
              style: { flex: "1" },
              disabled: this.batchSelected.size === 0,
              text: "转移至其他库对",
              onClick: () => this.openBatchMoveDialog(),
            }),
            el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm mac-btn-danger",
              disabled: this.batchSelected.size === 0,
              text: "删除",
              onClick: async () => {
                const keys = Array.from(this.batchSelected);
                const confirmed = await Modal.confirm({
                  title: "批量删除表对",
                  message: `确定永久删除已勾选的 ${keys.length} 对映射表及其字段配置吗？`,
                  confirmText: "确认删除",
                  danger: true,
                });
                if (!confirmed) return;
                await comparatorApi.batchDeletePairs(keys);
                this.batchSelected.clear();
                this.batchMode = false;
                Toast.success(`已删除 ${keys.length} 对映射表`);
                await this.loadOverview({ linkId: this.activeLink?.link_id || "" });
              },
            })
          )
        )
      );
    } else {
      clearEl(
        this.sidebarFootWrap,
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm mac-btn-primary",
          style: { flex: "1" },
          text: "+ 添加表对 / 智能匹配",
          onClick: () => this.openAddPairDialog(),
        })
      );
    }
  }

  renderMain() {
    let target = this.mappingPane.root;
    if (this.mode === "lineage") target = this.lineagePane.root;
    else if (this.mode === "reconcile") target = this.reconcilePane.root;
    else if (this.mode === "history") target = this.historyPane.root;

    if (this.mainEl.children.length !== 1 || this.mainEl.children[0] !== target) {
      clearEl(this.mainEl, target);
    }
  }
}
