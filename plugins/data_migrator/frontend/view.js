/**
 * Data.O.G「数据迁移」插件主视图 (view.js)
 * 严格遵循 Apple HIG 渐进聚焦动线与 Data.O.G 4.0 插件契约：
 * - 顶栏单一居中分段切换：新建迁移 | 方案集 | 历史回执
 * - 顶栏右侧安静胶囊：侧栏显隐 / 引擎状态 / 环境写锁
 * - 左侧栏复用 DatabaseTree + SidebarResizer，接入「忽略」「忽略其他」「管理已忽略 Schema」
 * - 第 1 步展示对象树，第 2–4 步及方案集/历史回执自动安静收起侧栏，保证大留白呼吸感
 */

import { clearEl, el } from "/js/core/dom.js";
import { platformApi } from "/js/core/platform_api.js";
import { store } from "/js/core/state.js";
import { DatabaseTree, openIgnoredSchemasModal } from "/js/ui/database_tree.js";
import { SidebarResizer } from "/js/ui/sidebar_resizer.js";
import { Toast } from "/js/ui/toast.js";
import { migratorApi } from "./api.js";
import { HistoryView } from "./views/history_view.js";
import { PlansView } from "./views/plans_view.js";
import { openDiagnosticSettingsSheet, openGuardSheet, openSidecarSheet } from "./views/sheets.js";
import { WizardView } from "./views/wizard_view.js";

export class PluginView {
  constructor() {
    this.root = el("div", { className: "dm-root mac-split-view" });
    this.refreshHeader = null;
    this.activeTab = "wizard"; // wizard | plans | history
    this.sidebarVisible = true;

    this.connections = [];
    this.sidecar = null;
    this.diagnostic = {
      enabled: false,
      slow_threshold_ms: 1000,
      sample_interval_ms: 1000,
      capture_sql_preview: true,
      trace_count: 0,
      total_compressed_bytes: 0,
    };
    this.presets = [];
    this.maskRules = [];
    this.writeModes = [];
    this.planCount = 0;
    this.receiptCount = 0;
    this.pendingIndexCount = 0;
    this.nativeDialogSupported = true;

    // 左侧目录栏 + SidebarResizer
    this.treeHost = el("div", { className: "dm-tree-wrap" });
    this.sidebarEl = el("aside", { className: "mac-sidebar mac-sidebar-wide dm-sidebar" }, this.treeHost);
    this.sidebarResizer = new SidebarResizer({
      storageKey: "dataog_data_migrator_sidebar_width",
      rootEl: this.root,
      sidebarEl: this.sidebarEl,
      defaultWidth: 264,
      minWidth: 200,
      maxWidth: 460,
      ariaLabel: "调整来源数据源目录栏宽度",
    });

    this.panelHost = el("div", { className: "dm-main" });
    clearEl(this.root, this.sidebarEl, this.sidebarResizer.el, this.panelHost);

    this.databaseTree = new DatabaseTree(this.treeHost, {
      selectionMode: "multi",
      onActiveConnectionChange: (connId) => {
        if (this._syncingTreeFromWizard) return;
        if (connId) {
          const focus = this.databaseTree.getFocusTables(connId) || [];
          this.wizardView.setSourceConnection(connId, focus);
        }
      },
      onFocusSelectionChange: ({ connectionId, focusTables }) => {
        if (this._syncingTreeFromWizard) return;
        this.wizardView.setSourceConnection(connectionId, focusTables || []);
        this.refreshHeader?.();
      },
      onIgnoreSchema: ({ connectionId, schemaName }) => this._handleIgnoreSchemas(connectionId, schemaName),
      onIgnoreOtherSchemas: ({ connectionId, keepSchemaName, otherSchemas }) =>
        this._handleIgnoreSchemas(connectionId, otherSchemas, { keepSchemaName }),
      onManageIgnoredSchemas: ({ connectionId }) =>
        openIgnoredSchemasModal({
          connectionId,
          onChanged: () => this.databaseTree.renderTreeBody(),
        }),
    });

    this.wizardView = new WizardView({
      getConnections: () => this.connections,
      getPresets: () => this.presets,
      getMaskRules: () => this.maskRules,
      getWriteModes: () => this.writeModes,
      getDiagnostic: () => this.diagnostic,
      onOpenDiagnosticSettings: () => this._openDiagnosticSettings(),
      onStepChanged: (step) => {
        this.sidebarVisible = this._shouldShowSidebar(step, this.wizardView.jobMode);
        this._applySidebarVisibility();
        this.refreshHeader?.();
      },
      onModeChanged: (mode) => {
        this.sidebarVisible = this._shouldShowSidebar(this.wizardView.step, mode);
        this._applySidebarVisibility();
        this.refreshHeader?.();
      },
      onCsvExportSourceModeChanged: () => {
        this.sidebarVisible = this._shouldShowSidebar(this.wizardView.step, this.wizardView.jobMode);
        this._applySidebarVisibility();
        this.refreshHeader?.();
      },
      onSyncTreeSelection: (connId, tables, opts = {}) => {
        if (connId) {
          this._syncingTreeFromWizard = true;
          try {
            if (opts.switchConn) this.databaseTree.setActiveConnection(connId);
            this.databaseTree.setFocusTables(connId, tables || []);
          } finally {
            this._syncingTreeFromWizard = false;
          }
        }
      },
      onOpenGuardSheet: (focusConnId) => this._openGuards(focusConnId),
      onRefreshOverview: () => this.loadOverview(),
      onPlansChanged: () => {
        this.loadOverview();
        this.plansView.load();
      },
      onJobFinished: () => {
        this.loadOverview();
        this.historyView.load();
      },
    });

    this.plansView = new PlansView({
      getConnections: () => this.connections,
      onGoNewWizard: () => {
        this.activeTab = "wizard";
        this.wizardView.editingPlanId = "";
        this.wizardView.editingPlanName = "";
        this.wizardView.editingPlanDesc = "";
        this.wizardView.goStep(1);
        this._mountActiveTab();
      },
      onEditPlan: (plan) => {
        this.activeTab = "wizard";
        this._mountActiveTab();
        this.wizardView.loadPlanForEdit(plan);
        this.refreshHeader?.();
      },
      onAttachJob: (jobId, snap) => {
        this.activeTab = "wizard";
        this._mountActiveTab();
        this.wizardView.attachRunningJob(jobId, snap);
      },
    });

    this.historyView = new HistoryView({
      onRefreshOverview: () => this.loadOverview(),
      onAttachJob: (jobId, snap) => {
        this.activeTab = "wizard";
        this._mountActiveTab();
        this.wizardView.attachRunningJob(jobId, snap);
      },
    });

    this._unsubStore = store.subscribe((_state, reason) => {
      if (reason === "connections" || reason === "bootstrap") {
        this.loadOverview();
      }
    });
  }

  destroy() {
    this._unsubStore?.();
    this.sidebarResizer?.destroy?.();
    this.databaseTree?.destroy?.();
    this.wizardView?.destroy?.();
  }

  async _handleIgnoreSchemas(connectionId, schemas, opts = {}) {
    const cid = String(connectionId || "").trim();
    if (!cid) return;
    const conn = (store.state.connections || []).find((c) => c.connection_id === cid);
    const cur = Array.isArray(conn?.ignored_schemas) ? [...conn.ignored_schemas] : [];
    const addList = Array.isArray(schemas) ? schemas : [schemas];
    const nextSet = new Set(cur.map((s) => String(s).toLowerCase()));
    const next = [...cur];
    for (const s of addList) {
      const clean = String(s || "").trim();
      if (clean && !nextSet.has(clean.toLowerCase())) {
        nextSet.add(clean.toLowerCase());
        next.push(clean);
      }
    }
    try {
      const res = await platformApi.updateConnectionIgnoredSchemas(cid, next);
      if (Array.isArray(res.connections)) {
        store.updateConnections(res.connections, res.catalog_tree || null, cid);
      } else if (res.catalog_tree) {
        store.updateCatalogTree(cid, res.catalog_tree);
      }
      this.databaseTree.renderTreeBody();
      Toast.success(opts.keepSchemaName ? `仅保留 Schema「${opts.keepSchemaName}」` : "已忽略指定 Schema");
    } catch (err) {
      Toast.error(err.message || "更新忽略 Schema 失败");
    }
  }

  _shouldShowSidebar(step, mode) {
    if (step !== 1) return false;
    if (mode === "csv_import" || mode === "restore") return false;
    if (mode === "csv_export" && this.wizardView?.csvExportSourceMode === "sql") return false;
    return true;
  }

  _applySidebarVisibility() {
    const show = this.activeTab === "wizard" && this.sidebarVisible;
    this.sidebarEl.classList.toggle("is-collapsed", !show);
    this.sidebarResizer?.el?.classList.toggle("dm-resizer-hidden", !show);
  }

  _openGuards(focusConnId = "") {
    openGuardSheet({
      connections: this.connections,
      focusConnId,
      onUpdated: (nextList) => {
        this.connections = nextList || this.connections;
        if (this.wizardView.step !== 3) this.wizardView.render();
        this.refreshHeader?.();
      },
    });
  }

  _openSidecar() {
    openSidecarSheet({
      sidecar: this.sidecar,
      connections: this.connections,
      onUpdated: (nextSidecar) => {
        this.sidecar = nextSidecar;
        if (this.wizardView.step !== 3) this.wizardView.render();
        this.refreshHeader?.();
      },
    });
  }

  _openDiagnosticSettings() {
    openDiagnosticSettingsSheet({
      diagnostic: this.diagnostic,
      onUpdated: (nextDiag) => {
        this.diagnostic = nextDiag || this.diagnostic;
        if (this.wizardView.step !== 3) this.wizardView.render();
        this.refreshHeader?.();
      },
    });
  }

  getHeaderParts() {
    const engineLabel = this.sidecar?.available ? "Rust 极速" : "内置通道";
    store.setAppSummary("data_migrator", `${engineLabel} · 方案 ${this.planCount} · 回执 ${this.receiptCount}`);

    const seg = el(
      "div",
      { className: "dm-seg", role: "tablist", "aria-label": "数据迁移视图切换" },
      [
        ["wizard", "新建迁移"],
        ["plans", this.planCount ? `方案集 (${this.planCount})` : "方案集"],
        ["history", this.receiptCount ? `历史回执 (${this.receiptCount})` : "历史回执"],
      ].map(([id, label]) =>
        el("button", {
          type: "button",
          role: "tab",
          "aria-selected": this.activeTab === id ? "true" : "false",
          className: `dm-seg-btn ${this.activeTab === id ? "is-active" : ""}`.trim(),
          text: label,
          onClick: () => {
            this.activeTab = id;
            if (id === "wizard") {
              this.sidebarVisible = this._shouldShowSidebar(this.wizardView.step, this.wizardView.jobMode);
            }
            this._mountActiveTab();
            if (id === "plans") this.plansView.load();
            if (id === "history") this.historyView.load();
            this.refreshHeader?.();
          },
        })
      )
    );

    const lockedCount = (this.connections || []).filter((c) => c.write_locked).length;
    const diagOn = Boolean(this.diagnostic?.enabled);
    const right = el(
      "div",
      { className: "dm-header-right" },
      el("button", {
        type: "button",
        className: `dm-pill-btn ${this.activeTab === "wizard" && this.sidebarVisible ? "is-active-soft" : ""}`.trim(),
        title: this.activeTab === "wizard" && this.sidebarVisible ? "收起来源对象树" : "展开来源对象树",
        text: "◧ 侧栏",
        onClick: () => {
          if (this.activeTab !== "wizard") {
            this.activeTab = "wizard";
            this.sidebarVisible = true;
            this._mountActiveTab();
          } else {
            this.sidebarVisible = !this.sidebarVisible;
            this._applySidebarVisibility();
          }
          this.refreshHeader?.();
        },
      }),
      el(
        "button",
        {
          type: "button",
          className: `dm-pill-btn ${diagOn ? "is-diag-on" : ""}`.trim(),
          title: diagOn
            ? `底层诊断模式已开启（慢动作阈值 ≥ ${this.diagnostic?.slow_threshold_ms || 1000} ms），点击配置`
            : "开启底层诊断模式以记录 Rust/Python 慢动作与报错明细",
          onClick: () => this._openDiagnosticSettings(),
        },
        el("span", { className: `dm-dot ${diagOn ? "dm-dot-warn dm-pulse" : "dm-dot-muted"}` }),
        el("span", { text: diagOn ? "诊断中" : "诊断" })
      ),
      el(
        "button",
        {
          type: "button",
          className: "dm-pill-btn",
          title: "查看执行引擎与 Rust Sidecar 状态",
          onClick: () => this._openSidecar(),
        },
        el("span", { className: `dm-dot ${this.sidecar?.available ? "dm-dot-ok" : "dm-dot-info"}` }),
        el("span", { text: engineLabel })
      ),
      el(
        "button",
        {
          type: "button",
          className: "dm-pill-btn",
          title: "管理数据源环境分级 (PROD/UAT/DEV) 与写入保护锁",
          onClick: () => this._openGuards(""),
        },
        el("span", {
          className: `dm-dot ${this.pendingIndexCount > 0 ? "dm-dot-warn" : lockedCount > 0 ? "dm-dot-danger" : "dm-dot-ok"}`,
        }),
        el("span", { text: lockedCount > 0 ? `写锁 (${lockedCount})` : "写锁" })
      )
    );

    return { center: seg, right };
  }

  _mountActiveTab() {
    this._applySidebarVisibility();
    if (this.activeTab === "plans") {
      clearEl(this.panelHost, this.plansView.root);
    } else if (this.activeTab === "history") {
      clearEl(this.panelHost, this.historyView.root);
    } else {
      clearEl(this.panelHost, this.wizardView.root);
    }
  }

  async mount(container, _context = null, refreshHeader = null) {
    this.refreshHeader = refreshHeader;
    clearEl(container, this.root);
    this._mountActiveTab();
    await this.loadOverview();
  }

  async loadOverview() {
    try {
      const res = await migratorApi.overview();
      this.connections = res.connections || [];
      this.sidecar = res.sidecar || null;
      if (res.diagnostic) {
        this.diagnostic = res.diagnostic;
      }
      this.presets = res.presets || [];
      this.maskRules = res.mask_rules || [];
      this.writeModes = res.write_modes || [];
      this.planCount = Number(res.plan_count || 0);
      this.receiptCount = Number(res.receipt_count || 0);
      this.pendingIndexCount = Number(res.pending_index_count || 0);
      if (typeof res.native_dialog_supported === "boolean") {
        this.nativeDialogSupported = res.native_dialog_supported;
      }

      this.wizardView.syncOverview({
        connections: this.connections,
        lastSrcConnId: res.last_src_conn_id,
        lastTgtConnId: res.last_tgt_conn_id,
        sidecar: this.sidecar,
        comparePairCount: Number(res.compare_pair_count || 0),
        nativeDialogSupported: this.nativeDialogSupported,
      });

      const activeSrc = this.wizardView.srcConnId || this.connections[0]?.connection_id || "";
      if (activeSrc) {
        this.databaseTree.setActiveConnection(activeSrc);
      }

      // 若后台已有运行中任务且当前处于空闲第 1 步，自动平滑接管实时进度流，永不丢失现场
      if (
        Array.isArray(res.active_jobs) &&
        res.active_jobs.length > 0 &&
        this.wizardView.step === 1 &&
        !this.wizardView.activeJobId
      ) {
        const running = res.active_jobs[0];
        if (running?.job_id) {
          this.wizardView.attachRunningJob(running.job_id, running);
        }
      }

      this.refreshHeader?.();
    } catch (err) {
      Toast.error(err.message || "加载数据迁移工作台失败");
    }
  }
}
