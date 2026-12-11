/**
 * Data.O.G 独立桌面应用「数据比对」(ComparatorView)
 *
 * Apple HIG 极简四步主线：
 *   顶部跨 Tab 常驻醒目「库对横幅条」(源库 ──▶ 目标库 + 历史未归属收件箱入口)
 *   + 左侧可调宽「当前库对表清单」(按 Schema 分组 + 批量转移/删除)
 *   + 顶栏居中分段控件：
 *     1. 映射与结构 (mapping) -> 2. 血缘解析 (lineage) -> 3. 数据核对 (reconcile) -> 4. 历史回执 (history)
 */

import { badge, clearEl, el, svgIcon } from "../../core/dom.js";
import { store } from "../../core/state.js";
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

    // 侧栏常驻搜索框，避免输入时重绘丢焦点
    this.pairSearchInput = el("input", {
      className: "mac-input input-xs cmp-pair-search",
      type: "search",
      placeholder: "搜索表名 / Schema...",
      onInput: (e) => {
        this.pairKeyword = e.target.value;
        this._renderSidebarListAndFoot();
      },
    });
    this.sidebarTopBar = el("div", { className: "cmp-sidebar-top" });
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
    document.addEventListener("click", this._onDocClick);

    this._unsubStore = store.subscribe((state, reason) => {
      if ((reason === "connections" || reason === "bootstrap") && this.overview) {
        this.overview.connections = state.connections || [];
      }
    });
  }

  destroy() {
    this._destroyed = true;
    document.removeEventListener("click", this._onDocClick);
    this.resizer?.destroy();
    this.mappingPane?.destroy?.();
    this.reconcilePane?.destroy();
    this._unsubStore?.();
    this._unsubStore = null;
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

    clearEl(this.sidebarEl, this.sidebarTopBar, this.pairSearchInput, this.pairListWrap, this.sidebarFootWrap);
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
    this.overview = res;
    this.links = res.links || [];
    this.activeLink = res.active_link || this.links[0] || null;
    this.linkPairs = res.link_pairs || [];
    this.unassignedCount = Number(res.unassigned_count || 0);
    this.activeTableKey = res.active_table_key || "";
    this.dirty = false;
    // 清理已不存在的批量勾选项
    const validKeys = new Set(this.linkPairs.map((p) => p.std_table_key));
    for (const k of Array.from(this.batchSelected)) {
      if (!validKeys.has(k)) this.batchSelected.delete(k);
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
    openBatchMoveModal({
      tableKeys: keys,
      currentLinkId: this.activeLink?.link_id || "",
      links: this.links,
      connections: this.overview?.connections || store.state.connections || [],
      onMoved: async () => {
        this.batchSelected.clear();
        this.batchMode = false;
        await this.loadOverview({ linkId: this.activeLink?.link_id || "" });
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
              this.renderSidebar();
            },
          })
        : null
    );
    this.pairSearchInput.value = this.pairKeyword;
    this._renderSidebarListAndFoot();
  }

  _renderSidebarListAndFoot() {
    const kw = this.pairKeyword.trim().toLowerCase();
    const visiblePairs = this.linkPairs.filter((p) => {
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

              return el(
                "div",
                {
                  className: `cmp-pair-item ${isActive ? "is-active" : ""} ${isBatchChk ? "is-batch-checked" : ""}`,
                  role: "button",
                  tabindex: "0",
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
