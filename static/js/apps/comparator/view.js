/**
 * Data.O.G v5.0.0 独立桌面应用「数据比对」(ComparatorView)
 *
 * Apple HIG 极简四步主线：
 *   左侧可调宽「链路 × 表对」目录 + 顶栏居中分段控件：
 *   1. 映射与结构 (mapping)  ->  2. 血缘解析 (lineage)  ->  3. 数据核对 (reconcile)  ->  4. 历史回执 (history)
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
import { openAddPairModal, openLinkEditorModal, openStructureExportModal } from "./modals.js";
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
    this.activeTableKey = "";
    this.pairKeyword = "";
    this.loading = false;
    this.dirty = false;
    this._destroyed = false;

    this.root = el("div", { className: "cmp-root" });
    this.sidebarEl = el("aside", { className: "mac-sidebar cmp-sidebar" });
    this.mainEl = el("section", { className: "cmp-main" });
    this.splitEl = el("div", { className: "mac-split-view cmp-split" });
    this.resizer = new SidebarResizer({
      storageKey: "dataog.sidebar.comparator",
      rootEl: this.splitEl,
      sidebarEl: this.sidebarEl,
      defaultWidth: 266,
      minWidth: 210,
      maxWidth: 440,
      ariaLabel: "调整比对侧栏宽度",
    });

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
    });

    this.lineagePane = new LineageStudioPane({
      onCommitted: async ({ tableKey = "" } = {}) => {
        if (tableKey) this.activeTableKey = tableKey;
        await this.loadOverview({ tableKey: this.activeTableKey, linkId: this.activeLink?.link_id || "" });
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

    this._unsubStore = store.subscribe((state, reason) => {
      if ((reason === "connections" || reason === "bootstrap") && this.overview) {
        this.overview.connections = state.connections || [];
      }
    });
  }

  destroy() {
    this._destroyed = true;
    this.resizer?.destroy();
    this.reconcilePane?.destroy();
    this._unsubStore?.();
    this._unsubStore = null;
  }

  getHeaderParts() {
    const modeLabel = TAB_DEFS.find((t) => t.id === this.mode)?.label || "数据比对";
    store.setAppSummary("comparator", `${this.activeLink?.name || "数据比对"} · ${modeLabel}`);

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
            onClick: () => this.loadOverview({ tableKey: this.activeTableKey, linkId: this.activeLink?.link_id || "", forceRefresh: true }),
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

    clearEl(this.splitEl, this.sidebarEl, this.resizer.el, this.mainEl);
    clearEl(this.root, this.splitEl);
    clearEl(container, this.root);
    this.resizer.attach(this.sidebarEl);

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
    this.activeTableKey = res.active_table_key || "";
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

    this.renderSidebar();
    this.renderMain();
    this.refreshHeader?.();
  }

  async selectPair(tableKey) {
    if (!tableKey) return;
    this.activeTableKey = tableKey;
    this.renderSidebar();
    try {
      const res = await comparatorApi.comparePair({ tableKey });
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
    openAddPairModal({
      link: this.activeLink,
      sourceTables: this.overview?.source_connection?.tables || [],
      targetTables: this.overview?.target_connection?.tables || [],
      onAdded: async (res) => {
        const firstKey = (res.table_keys || [])[0] || this.activeTableKey;
        await this.loadOverview({ tableKey: firstKey, linkId: this.activeLink.link_id });
      },
    });
  }

  renderSidebar() {
    const lk = this.activeLink;
    const isSame = lk?.link_mode === "same_db";
    const linkSelect = el(
      "select",
      {
        className: "mac-input cmp-link-select",
        "aria-label": "当前比对链路",
        onChange: async (e) => {
          const nextId = e.target.value;
          if (!nextId) return;
          await comparatorApi.activateLink(nextId);
          await this.loadOverview({ linkId: nextId });
        },
      },
      ...(this.links.length
        ? this.links.map((item) =>
            el("option", {
              value: item.link_id,
              text: item.name,
              selected: item.link_id === lk?.link_id,
            })
          )
        : [el("option", { value: "", text: "默认比对链路" })])
    );

    const linkBox = el(
      "div",
      { className: "cmp-link-box" },
      el(
        "div",
        { className: "cmp-link-top" },
        linkSelect,
        el(
          "button",
          {
            type: "button",
            className: "cmp-icon-btn",
            title: "编辑当前链路",
            onClick: () => this.openLinkDialog(lk),
          },
          svgIcon("settings", 14)
        )
      ),
      el(
        "div",
        { className: "cmp-link-meta" },
        badge(isSame ? "同库上下游" : "跨库比对", isSame ? "info" : "neutral"),
        el("span", { className: "cmp-tabular", text: `${this.linkPairs.length} 对表` })
      ),
      el("div", {
        className: "cmp-link-endpoints",
        title: `${lk?.source_connection_name || "未选源库"} → ${lk?.target_connection_name || "未选目标库"}`,
        text: `${lk?.source_connection_name || "未选源库"} → ${lk?.target_connection_name || "未选目标库"}`,
      })
    );

    const searchInput = el("input", {
      className: "mac-input input-xs cmp-pair-search",
      type: "search",
      placeholder: "筛选表对...",
      value: this.pairKeyword,
      onInput: (e) => {
        this.pairKeyword = e.target.value;
        this.renderSidebar();
      },
    });

    const kw = this.pairKeyword.trim().toLowerCase();
    const visiblePairs = this.linkPairs.filter((p) => {
      if (!kw) return true;
      return `${p.source_schema}.${p.source_table} ${p.target_schema}.${p.target_table} ${p.std_table_key}`
        .toLowerCase()
        .includes(kw);
    });

    const pairList = el(
      "div",
      { className: "cmp-pair-list" },
      ...(visiblePairs.length
        ? visiblePairs.map((p) => {
            const isActive = p.std_table_key === this.activeTableKey;
            const rec = p.last_reconcile;
            let statusNode = badge(`${p.paired_count || p.column_count || 0} 列`, "neutral");
            if (rec?.status === "matched") statusNode = badge("数据一致", "success");
            else if (rec?.status === "diff") statusNode = badge("存在差异", "warn");
            else if (p.is_multi_source) statusNode = badge("N:1 多源", "info");

            return el(
              "div",
              {
                className: `cmp-pair-item ${isActive ? "is-active" : ""}`,
                role: "button",
                tabindex: "0",
                onClick: () => this.selectPair(p.std_table_key),
                onKeydown: (e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    this.selectPair(p.std_table_key);
                  }
                },
              },
              el(
                "div",
                { className: "cmp-pair-title-row" },
                el("span", {
                  className: "cmp-pair-name",
                  title: `${p.source_schema}.${p.source_table} → ${p.target_schema}.${p.target_table}`,
                  text: p.source_table === p.target_table ? p.target_table : `${p.source_table} → ${p.target_table}`,
                }),
                el(
                  "button",
                  {
                    type: "button",
                    className: "cmp-icon-btn",
                    style: { width: "22px", height: "22px" },
                    title: "删除该映射表对",
                    onClick: async (e) => {
                      e.stopPropagation();
                      const ok = await Modal.confirm({
                        title: "删除映射表对",
                        message: `确定移除表对「${p.source_table} → ${p.target_table}」吗？`,
                        confirmText: "删除",
                        danger: true,
                      });
                      if (!ok) return;
                      await comparatorApi.deletePair(p.std_table_key);
                      Toast.success("已删除表对");
                      await this.loadOverview({ linkId: this.activeLink?.link_id || "" });
                    },
                  },
                  svgIcon("trash", 11)
                )
              ),
              el(
                "div",
                { className: "cmp-pair-sub" },
                el("span", { text: `${p.source_schema || ""} → ${p.target_schema || ""}` }),
                statusNode
              )
            );
          })
        : [
            el("div", {
              className: "cmp-group-sub",
              style: { textAlign: "center", padding: "24px 8px" },
              text: this.linkPairs.length ? "无匹配表对" : "暂无表对，点击下方添加",
            }),
          ])
    );

    const foot = el(
      "div",
      { className: "cmp-sidebar-foot" },
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm",
        style: { flex: "1" },
        text: "+ 添加表对",
        onClick: () => this.openAddPairDialog(),
      }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm",
        title: "新建跨库或同库比对链路",
        text: "+ 新链路",
        onClick: () => this.openLinkDialog(null),
      })
    );

    clearEl(this.sidebarEl, linkBox, searchInput, pairList, foot);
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
