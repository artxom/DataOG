/**
 * 表结构提取与跨库同步面板 (views/ddl_sync_panel.js)
 * 严格遵循 Apple HIG 4 步聚焦切换卡片流：
 *   1. 选定范围（同步方式 + 视觉化 来源→目标 流向卡片 + 对象范围；快照仓/模板/策略收纳至按需 Modal）
 *   2. 核对结构（3 格 KPI + 精简逐表核对清单 + 预览 DDL 弹窗 + 按需 AI 风险评估）
 *   3. 同步进度（苹果风 144px SVG 环形总进度 + 脉冲当前表 + 阶段胶囊轨道 + 逐表队列 + 安静中止）
 *   4. 完成回执（复用共享 Apple Pay 风格回执单 + 快照下载/一键还原 + SQL 存证 + 失败重试）
 */

import { badge, clearEl, copyText, el, pickLocalFile, svgIcon } from "/js/core/dom.js";
import { isAbortError } from "/js/core/http.js";
import { tasksApi } from "/js/core/platform_api.js";
import { Modal } from "/js/ui/modal.js";
import { SqlCodeBox } from "/js/ui/sql_code_box.js";
import { createTaskId } from "/js/ui/task_activity_bar.js";
import { Toast } from "/js/ui/toast.js";
import { toolkitApi } from "../api.js";
import {
  buildReceiptCard,
  confirmAndTerminateLockConflict,
  formatDurationCompact,
  openBackupCleanupModal,
} from "./receipt_card.js";

const SVG_NS = "http://www.w3.org/2000/svg";
const TOOL_ID = "ddl_extract_restore";
const CONCURRENCY_PRESETS = [1, 2, 4, 8];
const DEFAULT_CONCURRENCY = 4;
const MIN_CONCURRENCY = 1;
const MAX_CONCURRENCY = 16;
const MAX_WORKER_CHIPS = 6;
const INCEPTOR_DB_TYPES = new Set([
  "INCEPTOR",
  "ARGODB",
  "TRANSWARP_INCEPTOR",
  "TDH",
  "HOLODESK",
  "HIVE",
]);
const POLL_BACKOFF_DELAYS_MS = [400, 1000, 2000, 4000, 5000];

function isInceptorConnection(conn) {
  if (!conn) return false;
  const db = String(conn.db_type || "").trim().toUpperCase().replace(/[-\s]+/g, "_");
  const did = String(conn.dialect?.dialect_id || "").trim().toUpperCase();
  return INCEPTOR_DB_TYPES.has(db) || INCEPTOR_DB_TYPES.has(did);
}

function normalizeConcurrency(raw, fallback = DEFAULT_CONCURRENCY) {
  const n = Number(raw);
  if (!Number.isFinite(n)) return fallback;
  return Math.max(MIN_CONCURRENCY, Math.min(MAX_CONCURRENCY, Math.round(n)));
}

function shortTableName(fq) {
  const raw = String(fq || "").trim();
  if (!raw) return "";
  const dot = raw.lastIndexOf(".");
  return dot >= 0 && dot < raw.length - 1 ? raw.slice(dot + 1) : raw;
}

function describeConcurrencyMeta(effective, { requested = null, note = "" } = {}) {
  const eff = normalizeConcurrency(effective, 1);
  const req = requested !== null && requested !== undefined ? normalizeConcurrency(requested, eff) : eff;
  const cleanNote = String(note || "").trim();
  const downgraded = Boolean(cleanNote) && eff < req;
  const text = eff > 1 ? `${eff} 线程并行` : cleanNote ? "1 线程 ⓘ" : "单线程";
  const title = cleanNote || (eff > 1 ? `并行执行（${eff} 线程）` : "单线程顺序执行");
  const badgeClass = cleanNote
    ? "tk-conc-meta-badge is-warning tabular-nums"
    : eff <= 1
    ? "tk-conc-meta-badge is-neutral tabular-nums"
    : "tk-conc-meta-badge tabular-nums";
  return { eff, req, text, title, note: cleanNote, downgraded, badgeClass };
}

function setNodeVisible(node, visible) {
  if (!node) return;
  const show = Boolean(visible);
  node.hidden = !show;
  const nextDisplay = show ? "" : "none";
  if (node.style.display !== nextDisplay) node.style.display = nextDisplay;
}

function svgEl(tag, attrs = {}, ...children) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v !== undefined && v !== null) node.setAttribute(k, String(v));
  }
  for (const ch of children) {
    if (ch instanceof Node) node.appendChild(ch);
  }
  return node;
}

function syncSelectTitle(sel) {
  if (!sel) return;
  const opt = sel.options?.[sel.selectedIndex];
  sel.title = opt ? opt.text : "";
}

function formatConnOptionLabel(c) {
  const dbTag = String(c?.db_type || "").trim();
  const name = String(c?.name || "").trim();
  const hasTag = dbTag && name.toLowerCase().includes(dbTag.toLowerCase());
  return hasTag || !dbTag ? name : `${name} (${dbTag})`;
}

function defaultDdlOptions() {
  return {
    existing_table_policy: "backup_rebuild", // backup_rebuild | skip_existing | rebuild_no_data
    on_restore_error: "rollback", // rollback | keep_backup
    lock_timeout_sec: 5,
    timeout_sec: 0, // 0 = auto (DWS: max(60, lock_timeout_sec*6), Inceptor: 600)
    concurrency: DEFAULT_CONCURRENCY,
    target_schema_override: "",
    include_indexes: true,
    include_comments: true,
    include_foreign_keys: true,
    include_partitions: true,
    exclude_backup_tables: true,
    escape_underscore_in_patterns: true,
    continue_on_error: true,
    save_snapshot: true,
    snapshot_name: "",
  };
}

function actionVisualMeta(action) {
  const a = String(action || "").toUpperCase();
  if (a === "CREATE_NEW") return { label: "全新创建", cls: "is-success" };
  if (a === "BACKUP_REBUILD") return { label: "备份回插", cls: "is-warning" };
  if (a === "BACKUP_REBUILD_NO_DATA") return { label: "备份空建", cls: "is-warning" };
  if (a === "SKIP_EXISTING") return { label: "已存在跳过", cls: "is-neutral" };
  if (a === "EXTRACT") return { label: "提取导出", cls: "is-primary" };
  return { label: "阻断", cls: "is-error" };
}

export class DdlSyncPanel {
  constructor({
    getConnections,
    getActiveConnectionId,
    getTreeFocusTables = null,
    onSelectConnection,
    onSyncTreeSelection,
    getPresets,
    onPresetsChanged,
    getSnapshots,
    onSnapshotsChanged,
    onRunCompleted,
    onCleanupBackupsCompleted = null,
    onOpenAuditDetail,
    onStepChanged = null,
    activityBar = null,
  }) {
    this.getConnections = getConnections;
    this.getActiveConnectionId = getActiveConnectionId;
    this.getTreeFocusTables = getTreeFocusTables;
    this.onSelectConnection = onSelectConnection;
    this.onSyncTreeSelection = onSyncTreeSelection;
    this.getPresets = getPresets;
    this.onPresetsChanged = onPresetsChanged;
    this.getSnapshots = getSnapshots;
    this.onSnapshotsChanged = onSnapshotsChanged;
    this.onRunCompleted = onRunCompleted;
    this.onCleanupBackupsCompleted = onCleanupBackupsCompleted;
    this.onOpenAuditDetail = onOpenAuditDetail;
    this.onStepChanged = onStepChanged;
    this.activityBar = activityBar;

    this.root = el("div", { className: "tk-canvas-scroll" });
    this.step = 1; // 1: scope | 2: review | 3: progress | 4: receipt
    this._renderedStep = 0;
    this._step3Refs = null;

    this.form = {
      mode: "direct_sync", // direct_sync | extract_only | restore_snapshot
      sourceConnectionId: "",
      targetConnectionId: "",
      snapshotId: "",
      selectedTables: [],
      tablePatterns: "",
      parentRunId: "",
      options: defaultDdlOptions(),
    };

    this.planResult = null;
    this.selectedPlanKeys = new Set();
    this.execResult = null;
    this.busyPlan = false;
    this.busyExec = false;

    this.liveProgress = null;
    this._activeTaskId = "";
    this.activeRunId = "";
    this._execContext = null;
    this._activeAbortCtrl = null;
    this._teardownAbortedTaskId = "";
    this._onPageHide = () => {
      this._abortActiveExecutionOnTeardown();
    };
    this._pollTimer = null;
    this._pollInFlight = false;
    this._pollFailCount = 0;
    this._elapsedTimer = null;
    this._aiDiagCache = new Map();
    this._aiPlanCache = new WeakMap();
    this._userTouchedOptions = new Set();
    this._lastDefaultedTargetKey = "";
  }

  _attachPageHideGuard() {
    if (typeof window !== "undefined") {
      window.addEventListener("pagehide", this._onPageHide);
    }
  }

  _detachPageHideGuard() {
    if (typeof window !== "undefined") {
      window.removeEventListener("pagehide", this._onPageHide);
    }
  }

  _abortActiveExecutionOnTeardown() {
    if (this.busyExec && this._activeTaskId) {
      const taskId = this._activeTaskId;
      if (this._teardownAbortedTaskId !== taskId) {
        this._teardownAbortedTaskId = taskId;
        toolkitApi.abortTask(taskId, { keepalive: true });
        Promise.resolve(tasksApi.cancel(taskId)).catch(() => {});
      }
    }
    this._activeAbortCtrl?.abort();
  }

  destroy() {
    this._stopProgressPolling();
    this._detachPageHideGuard();
    this._abortActiveExecutionOnTeardown();
  }

  _setStep(nextStep) {
    if (this.step !== nextStep) {
      this.step = nextStep;
      this.onStepChanged?.(nextStep);
    }
  }

  _stopProgressPolling() {
    clearTimeout(this._pollTimer);
    clearInterval(this._elapsedTimer);
    this._pollTimer = null;
    this._elapsedTimer = null;
    this._pollInFlight = false;
  }

  _isInceptorConn(conn) {
    return isInceptorConnection(conn);
  }

  _effectiveDialectConn() {
    return this.form.mode === "extract_only" ? this._activeConnection() : this._targetConnection();
  }

  _applyDialectSmartDefaults() {
    const effConn = this._effectiveDialectConn();
    if (!effConn) return;
    const isInc = this._isInceptorConn(effConn);
    if (!this._userTouchedOptions.has("concurrency")) {
      this.form.options.concurrency = isInc ? 2 : DEFAULT_CONCURRENCY;
    }
    if (!this._userTouchedOptions.has("timeout_sec")) {
      this.form.options.timeout_sec = isInc ? 600 : 0;
    }
    this._lastDefaultedTargetKey = `${this.form.mode}:${effConn.connection_id}`;
  }

  _syncPlanBtnDom() {
    const btn = this.root.querySelector("#tkDdlPlanBtn");
    if (!btn) return;
    btn.disabled = !this._canPlan();
    btn.textContent = this.busyPlan
      ? this.form.mode === "extract_only"
        ? "读取中…"
        : "核对中…"
      : this.form.mode === "extract_only"
      ? "提取预检 →"
      : "核对结构 →";
  }

  _activeConnection() {
    const conns = this.getConnections() || [];
    if (
      !this.form.sourceConnectionId ||
      !conns.some((c) => c.connection_id === this.form.sourceConnectionId)
    ) {
      const activeId = this.getActiveConnectionId();
      const fallback = conns.some((c) => c.connection_id === activeId)
        ? activeId
        : conns[0]?.connection_id || "";
      this.form.sourceConnectionId = fallback;
      if (fallback && !this.form.selectedTables.length && this.getTreeFocusTables) {
        const treeTables = this.getTreeFocusTables(fallback) || [];
        if (treeTables.length) this.form.selectedTables = [...treeTables];
      }
    }
    return conns.find((c) => c.connection_id === this.form.sourceConnectionId) || null;
  }

  _targetConnection() {
    const conns = this.getConnections() || [];
    if (
      !this.form.targetConnectionId ||
      !conns.some((c) => c.connection_id === this.form.targetConnectionId)
    ) {
      const srcId = this.form.sourceConnectionId || this.getActiveConnectionId();
      const alt = conns.find((c) => c.connection_id !== srcId);
      this.form.targetConnectionId = alt ? alt.connection_id : srcId || conns[0]?.connection_id || "";
    }
    return conns.find((c) => c.connection_id === this.form.targetConnectionId) || null;
  }

  setSourceConnection(connId, { treeTables = null, syncHost = true } = {}) {
    if (this.busyExec || !connId) return;
    const conns = this.getConnections() || [];
    if (!conns.some((c) => c.connection_id === connId)) return;
    const prevSrc = this.form.sourceConnectionId;
    this.form.sourceConnectionId = connId;
    if (this.form.mode === "direct_sync") {
      if (this.form.targetConnectionId === connId && prevSrc && prevSrc !== connId) {
        this.form.targetConnectionId = prevSrc;
      } else if (
        !this.form.targetConnectionId ||
        !conns.some((c) => c.connection_id === this.form.targetConnectionId)
      ) {
        const alt = conns.find((c) => c.connection_id !== connId);
        this.form.targetConnectionId = alt ? alt.connection_id : connId;
      }
    }
    this.form.selectedTables = Array.isArray(treeTables)
      ? [...treeTables]
      : this.getTreeFocusTables
      ? [...(this.getTreeFocusTables(connId) || [])]
      : [];
    this.planResult = null;
    this.selectedPlanKeys.clear();
    this._applyDialectSmartDefaults();
    if (this.step === 2) this._setStep(1);
    if (syncHost) {
      this.onSelectConnection(connId, { syncTablesFromTree: false, fromDdlPanel: true });
    }
    this.render();
  }

  setTargetConnection(connId) {
    if (this.busyExec || !connId) return;
    const conns = this.getConnections() || [];
    if (!conns.some((c) => c.connection_id === connId)) return;
    const prevTgt = this.form.targetConnectionId;
    this.form.targetConnectionId = connId;
    if (
      this.form.mode === "direct_sync" &&
      this.form.sourceConnectionId === connId &&
      prevTgt &&
      prevTgt !== connId &&
      conns.some((c) => c.connection_id === prevTgt)
    ) {
      this.form.sourceConnectionId = prevTgt;
      this.form.selectedTables = this.getTreeFocusTables ? [...(this.getTreeFocusTables(prevTgt) || [])] : [];
      this.onSelectConnection(prevTgt, { syncTablesFromTree: false, fromDdlPanel: true });
    }
    this.planResult = null;
    this.selectedPlanKeys.clear();
    this._applyDialectSmartDefaults();
    if (this.step === 2) this._setStep(1);
    this.render();
  }

  swapSourceAndTarget({ rerunPlan = false } = {}) {
    if (this.busyExec || this.busyPlan || this.form.mode !== "direct_sync") return;
    const srcId = this._activeConnection()?.connection_id || "";
    const tgtId = this._targetConnection()?.connection_id || "";
    if (!srcId || !tgtId || srcId === tgtId) return;
    this.form.sourceConnectionId = tgtId;
    this.form.targetConnectionId = srcId;
    if (!rerunPlan && this.getTreeFocusTables) {
      this.form.selectedTables = [...(this.getTreeFocusTables(tgtId) || [])];
    }
    this.planResult = null;
    this.selectedPlanKeys.clear();
    this._applyDialectSmartDefaults();
    this._setStep(1);
    this.onSelectConnection(tgtId, { syncTablesFromTree: false, fromDdlPanel: true });
    this.render();
    if (rerunPlan) {
      this.handlePlan();
    }
  }

  getDisplayedConnectionId() {
    if (this.form.mode === "restore_snapshot") {
      return this._targetConnection()?.connection_id || this.getActiveConnectionId();
    }
    return this._activeConnection()?.connection_id || this.getActiveConnectionId();
  }

  _selectedSnapshot() {
    const snaps = this.getSnapshots?.() || [];
    if (!this.form.snapshotId && snaps.length) {
      this.form.snapshotId = snaps[0].snapshot_id;
    }
    return snaps.find((s) => s.snapshot_id === this.form.snapshotId) || null;
  }

  _hasCustomStrategy() {
    const isInc = this._isInceptorConn(this._effectiveDialectConn());
    const def = {
      ...defaultDdlOptions(),
      timeout_sec: isInc ? 600 : 0,
    };
    const cur = this.form.options;
    const keys = isInc
      ? [
          "on_restore_error",
          "timeout_sec",
          "target_schema_override",
          "include_partitions",
          "exclude_backup_tables",
          "continue_on_error",
        ]
      : [
          "on_restore_error",
          "lock_timeout_sec",
          "timeout_sec",
          "target_schema_override",
          "include_indexes",
          "include_comments",
          "include_foreign_keys",
          "include_partitions",
          "exclude_backup_tables",
          "continue_on_error",
        ];
    return keys.some((k) => cur[k] !== def[k]);
  }

  handleConnectionChanged(connId, treeTables = [], { fromSidebarBrowse = false } = {}) {
    if (this.busyExec) return;
    if (this.form.mode === "restore_snapshot") {
      if (connId) this.form.targetConnectionId = connId;
      this.planResult = null;
      this.selectedPlanKeys.clear();
      this._applyDialectSmartDefaults();
      if (this.step === 2) this._setStep(1);
      this.render();
      return;
    }
    // 跨库直连模式下，在左侧目录树点击/展开目标库仅用于查看表结构，不静默劫持来源数据源
    if (fromSidebarBrowse && this.form.mode === "direct_sync") {
      const conns = this.getConnections() || [];
      if (this.form.sourceConnectionId && conns.some((c) => c.connection_id === this.form.sourceConnectionId)) {
        return;
      }
    }
    if (connId) {
      this.setSourceConnection(connId, { treeTables, syncHost: false });
    }
  }

  setSelectedTablesFromTree(tables) {
    this.handleTreeFocusChanged(this._activeConnection()?.connection_id || "", tables);
  }

  handleTreeFocusChanged(connId, tables = []) {
    if (this.busyExec || this.form.mode === "restore_snapshot") return;
    const nextTables = Array.isArray(tables) ? [...tables] : [];
    const curSrc = this._activeConnection()?.connection_id || "";
    if (!connId || connId === curSrc) {
      this.form.selectedTables = nextTables;
      if (this.step === 2) {
        this.planResult = null;
        this.selectedPlanKeys.clear();
        this._setStep(1);
      }
      this.render();
      return;
    }
    // 用户主动在另一连接勾选表时，将来源切至该库，并在与目标冲突时自动对调目标库，避免退化为同库自同步
    if (nextTables.length > 0) {
      const prevTgt = this.form.targetConnectionId;
      this.setSourceConnection(connId, { treeTables: nextTables, syncHost: false });
      if (this.form.mode === "direct_sync" && prevTgt === connId && curSrc && curSrc !== connId) {
        const newSrcName = this._activeConnection()?.name || connId;
        const newTgtName = this._targetConnection()?.name || curSrc;
        Toast.info(`已将来源切至「${newSrcName}」，目标自动对调为「${newTgtName}」`);
      }
    }
  }

  applyPrefillFromRun(run, { retryFailedOnly = false, failedTables = [], parentRunId = "" } = {}) {
    if (!run || this.busyExec) return;
    const p = run.params || {};
    const opts = run.options || {};
    const mode = p.mode || "direct_sync";
    this.form.mode = mode;
    if (p.source_connection_id) {
      this.form.sourceConnectionId = p.source_connection_id;
      if (p.source_connection_id !== this.getActiveConnectionId()) {
        this.onSelectConnection(p.source_connection_id, { syncTablesFromTree: false, fromDdlPanel: true });
      }
    }
    if (p.target_connection_id) {
      this.form.targetConnectionId = p.target_connection_id;
    }
    if (p.snapshot_id) {
      this.form.snapshotId = p.snapshot_id;
    }
    if (retryFailedOnly && failedTables.length) {
      this.form.selectedTables = [...failedTables];
      this.form.tablePatterns = "";
      this.form.parentRunId = parentRunId || run.run_id || "";
    } else {
      this.form.selectedTables = Array.isArray(p.selected_tables) ? [...p.selected_tables] : [];
      this.form.tablePatterns = String(p.table_patterns || "");
      this.form.parentRunId = "";
    }
    this.form.options = {
      ...defaultDdlOptions(),
      ...opts,
      concurrency: normalizeConcurrency(opts.concurrency, DEFAULT_CONCURRENCY),
      timeout_sec: Math.max(0, Math.min(3600, Math.round(Number(opts.timeout_sec || 0)))),
    };
    if ("concurrency" in opts) this._userTouchedOptions.add("concurrency");
    if ("timeout_sec" in opts) this._userTouchedOptions.add("timeout_sec");
    if (p.source_connection_id && mode !== "restore_snapshot") {
      this.onSyncTreeSelection(p.source_connection_id, this.form.selectedTables);
    }
    this.planResult = null;
    this.selectedPlanKeys.clear();
    this._setStep(1);
    this.render();
    Toast.info(retryFailedOnly ? `已回填 ${failedTables.length} 张失败表` : "已回填历史同步参数");
  }

  openRestoreWithSnapshot(snapshotId) {
    if (!snapshotId || this.busyExec) return;
    this.form.mode = "restore_snapshot";
    this.form.snapshotId = snapshotId;
    this.form.tablePatterns = "";
    this.planResult = null;
    this.selectedPlanKeys.clear();
    this._setStep(1);
    this.render();
    Toast.info("已选中快照，选择目标库后点击核对结构");
  }

  _buildPayload({ fromSelectedPlan = false, confirmRestore = false } = {}) {
    const mode = this.form.mode;
    const planSrc = fromSelectedPlan ? this.planResult?.source_connection_id || "" : "";
    const planTgt = fromSelectedPlan ? this.planResult?.target_connection_id || "" : "";
    const srcConnId =
      mode === "restore_snapshot" ? "" : planSrc || this._activeConnection()?.connection_id || "";
    const tgtConnId =
      mode === "extract_only" ? "" : planTgt || this._targetConnection()?.connection_id || "";

    // 快照还原模式界面不展示左侧树勾选表，严禁静默携带历史 selectedTables 导致快照表被误滤
    let selTables = mode === "restore_snapshot" ? [] : [...this.form.selectedTables];
    let pat = String(this.form.tablePatterns || "").trim();

    if (fromSelectedPlan && this.planResult?.tables) {
      const picked = this.planResult.tables.filter(
        (t) => t.status !== "BLOCKED" && this.selectedPlanKeys.has(t.fq_name)
      );
      selTables = picked.map((t) => t.fq_name);
      pat = "";
    }

    return {
      mode,
      source_connection_id: srcConnId || "",
      target_connection_id: tgtConnId || "",
      snapshot_id: mode === "restore_snapshot" ? this.form.snapshotId || "" : "",
      selected_tables: selTables,
      table_patterns: pat,
      inline_items: [],
      confirm_restore: Boolean(confirmRestore),
      parent_run_id: this.form.parentRunId || "",
      options: {
        ...this.form.options,
        concurrency: normalizeConcurrency(this.form.options.concurrency),
        timeout_sec: Math.max(0, Math.min(3600, Math.round(Number(this.form.options.timeout_sec || 0)))),
      },
    };
  }

  // ==================== 核心动作：预检 / 执行 / 停止 ====================

  async handlePlan() {
    if (this.busyPlan || this.busyExec) return;
    const mode = this.form.mode;
    const srcConn = this._activeConnection();
    const tgtConn = this._targetConnection();

    if (mode !== "restore_snapshot") {
      if (!srcConn) {
        Toast.warn("请先选择来源数据源");
        return;
      }
      if (!this.form.selectedTables.length && !this.form.tablePatterns.trim()) {
        Toast.warn("请在左侧勾选表，或输入匹配规则（如 rdam.fact_% 或 all）");
        return;
      }
    } else if (!this.form.snapshotId) {
      Toast.warn("请先选择或导入一个 DDL 快照");
      return;
    }

    if (mode !== "extract_only" && !tgtConn) {
      Toast.warn("请先选择目标数据源");
      return;
    }

    this.busyPlan = true;
    this._syncPlanBtnDom();
    try {
      const payload = this._buildPayload();
      const title = mode === "extract_only" ? "读取表结构" : "读取并核对表结构";
      const res = this.activityBar
        ? await this.activityBar.track(
            title,
            (taskOpts) => toolkitApi.planDdlSync(payload, taskOpts),
            { prefix: "ddl_plan" }
          )
        : await toolkitApi.planDdlSync(payload, { taskId: createTaskId("ddl_plan") });
      this.planResult = res;
      this.selectedPlanKeys = new Set(
        (res.tables || [])
          .filter((t) => t.status !== "BLOCKED" && t.action !== "SKIP_EXISTING")
          .map((t) => t.fq_name)
      );
      this._setStep(2);
      const cnt = Number(res.summary?.total || 0);
      if (cnt > 0) {
        const createCnt = Number(res.summary?.create_new || 0);
        const rebuildCnt = Number(res.summary?.backup_rebuild || 0);
        const detail =
          mode === "extract_only"
            ? `预检完成，命中 ${cnt} 张表`
            : `预检完成：全新创建 ${createCnt} 表 / 备份重建 ${rebuildCnt} 表`;
        Toast.success(detail);
      } else {
        const srcName = res.source_connection_name || srcConn?.name || "来源库";
        Toast.warn(
          mode === "restore_snapshot"
            ? "快照中未匹配到符合条件的物理表"
            : `在来源库「${srcName}」中未找到符合条件的物理表`
        );
      }
    } catch (err) {
      if (!isAbortError(err)) {
        Toast.error(err.message || "结构预检失败");
      }
    } finally {
      this.busyPlan = false;
      if (this.step === 2) {
        this.render();
      } else {
        this._syncPlanBtnDom();
      }
    }
  }

  async handleExecute({ skipConfirm = false } = {}) {
    if (this.busyExec || this.busyPlan) return;
    const mode = this.form.mode;
    const isExtract = mode === "extract_only";
    const pickedTables = (this.planResult?.tables || []).filter(
      (t) => t.status !== "BLOCKED" && this.selectedPlanKeys.has(t.fq_name)
    );
    if (!pickedTables.length) {
      Toast.warn("请至少勾选一张可执行表");
      return;
    }

    const isInceptorTarget = !isExtract && this._isInceptorConn(this._targetConnection());
    if (!isExtract && !skipConfirm) {
      const rebuildCnt = pickedTables.filter((t) => t.target_exists).length;
      const createCnt = pickedTables.length - rebuildCnt;
      const tgtName = this._targetConnection()?.name || this.form.targetConnectionId;
      const policyNote =
        this.form.options.existing_table_policy === "rebuild_no_data"
          ? "老表备份为 _bak_ 并仅重建空表"
          : this.form.options.on_restore_error === "rollback"
          ? isInceptorTarget
            ? "老表备份为 _bak_ 并自动回插（异常自动还原原表）"
            : "老表备份为 _bak_ 并自动回插（异常整表回滚）"
          : "老表备份为 _bak_ 并自动回插（异常保留备份表）";

      const confirmed = await Modal.confirm({
        title: "确认执行结构同步",
        message: `将在目标库「${tgtName}」处理 ${pickedTables.length} 张表（全新创建 ${createCnt} 表 / 备份重建 ${rebuildCnt} 表，${policyNote}），全程写入不可变审计账本。`,
        confirmText: `确认同步 (${pickedTables.length} 表)`,
        cancelText: "取消",
        danger: rebuildCnt > 0,
      });
      if (!confirmed) return;
    }

    const taskId = createTaskId("ddl_exec");
    this._activeTaskId = taskId;
    this.activeRunId = "";
    this._activeAbortCtrl = new AbortController();
    this._teardownAbortedTaskId = "";
    this._execContext = {
      taskId,
      mode,
      isExtract,
      isInceptor: isInceptorTarget,
    };
    this.busyExec = true;
    this._attachPageHideGuard();

    let lockConflictErr = null;
    let asyncStarted = false;
    let settledInHelper = false;
    try {
      const reqConc = normalizeConcurrency(this.form.options.concurrency);
      const planMatchesConc =
        this.planResult?.requested_concurrency === undefined ||
        Number(this.planResult.requested_concurrency) === reqConc;
      const planEffRaw = planMatchesConc ? this.planResult?.effective_concurrency : null;
      const initConc = normalizeConcurrency(
        planEffRaw !== undefined && planEffRaw !== null
          ? Math.min(Number(planEffRaw), Math.max(1, pickedTables.length))
          : Math.min(reqConc, Math.max(1, pickedTables.length)),
        1
      );
      const initConcNote = planMatchesConc ? String(this.planResult?.concurrency_note || "").trim() : "";

      const phases = isExtract
        ? ["提取结构", "保存快照"]
        : isInceptorTarget
        ? ["备份原表", "重建结构", "回插数据"]
        : ["备份原表", "重建结构", "回插数据", "延迟外键"];
      this.liveProgress = {
        task_id: taskId,
        run_id: "",
        mode,
        status: "RUNNING",
        percent: 6,
        total_steps: pickedTables.length,
        done_steps: 0,
        requested_concurrency: reqConc,
        concurrency: initConc,
        concurrency_note: initConcNote,
        active_workers: 0,
        active_tables: [],
        active_table: pickedTables[0]?.target_fq_name || pickedTables[0]?.fq_name || "",
        active_stage: phases[0],
        phases,
        active_phase_idx: 0,
        fk_total: 0,
        fk_succeeded: 0,
        fk_failed: 0,
        tables: pickedTables.map((t) => ({
          fq_name: t.target_fq_name || t.fq_name,
          status: "PENDING",
          stage: "",
          action_kind: "",
          backup_name: "",
          restored_rows: 0,
          duration_ms: 0,
          message: "",
        })),
        started_at_ms: Date.now(),
        elapsed_ms: 0,
        cancelling: false,
        is_inceptor: isInceptorTarget,
        poll_net_status: "",
      };

      this._setStep(3);
      this.render();

      const payload = this._buildPayload({ fromSelectedPlan: true, confirmRestore: !isExtract });
      const res = await toolkitApi.executeDdlSync(payload, {
        taskId,
        signal: this._activeAbortCtrl.signal,
        asyncMode: true,
      });

      if (res && res.accepted) {
        const effTaskId = String(res.task_id || taskId).trim() || taskId;
        this._activeTaskId = effTaskId;
        this.activeRunId = String(res.run_id || "").trim();
        if (this.liveProgress) {
          this.liveProgress.task_id = effTaskId;
          this.liveProgress.run_id = this.activeRunId;
        }
        if (this._execContext) {
          this._execContext.taskId = effTaskId;
        }
        asyncStarted = true;
        this._startProgressPolling(effTaskId);
        return;
      }

      // 兼容旧版同步返回完整结果
      settledInHelper = true;
      await this._handleExecutionSettled(res, "", taskId);
      return;
    } catch (err) {
      this._stopProgressPolling();
      if (isAbortError(err)) {
        Toast.info("已中止结构同步");
        this._setStep(2);
        this.onRunCompleted?.();
      } else if (err?.data?.code === "TABLE_LOCK_CONFLICT") {
        lockConflictErr = err;
        this._setStep(this.planResult ? 2 : 1);
      } else if (err?.data?.run_id) {
        settledInHelper = true;
        await this._handleExecutionSettled(err.data, err.message || "同步失败，已记录审计回执", taskId);
        return;
      } else {
        Toast.error(err.message || "结构同步失败");
        this._setStep(this.planResult ? 2 : 1);
      }
    } finally {
      if (!asyncStarted && !settledInHelper) {
        this._stopProgressPolling();
        this._detachPageHideGuard();
        this.busyExec = false;
        this._activeTaskId = "";
        this.activeRunId = "";
        this._activeAbortCtrl = null;
        this._teardownAbortedTaskId = "";
        this._execContext = null;
        this.render();
      }
    }

    if (lockConflictErr) {
      const recovered = await confirmAndTerminateLockConflict(lockConflictErr);
      if (recovered) {
        return this.handleExecute({ skipConfirm: true });
      }
    }
  }

  async _handleExecutionSettled(res, errMsg = "", taskId = "") {
    if (taskId && this._activeTaskId && this._activeTaskId !== taskId) return;
    this._stopProgressPolling();
    this._detachPageHideGuard();
    const execCtx = this._execContext || {};
    const isExtract = Boolean(execCtx.isExtract ?? this.form.mode === "extract_only");
    const fallbackRunId = String(res?.run_id || this.activeRunId || this.liveProgress?.run_id || "").trim();

    this.busyExec = false;
    this._activeTaskId = "";
    this.activeRunId = "";
    this._activeAbortCtrl = null;
    this._teardownAbortedTaskId = "";
    this._execContext = null;

    let finalRes = res;
    if (!finalRes && fallbackRunId) {
      try {
        const detail = await toolkitApi.getAuditRun(fallbackRunId);
        if (detail?.run) {
          const run = detail.run;
          const snap = run.plan_snapshot || {};
          finalRes = {
            ok: run.status !== "FAILED",
            tool_id: TOOL_ID,
            mode: snap.mode || execCtx.mode || this.form.mode,
            run_id: run.run_id,
            status: run.status,
            error: run.error_message || errMsg || "",
            report_text: run.report_text || "",
            audit_digest: run.audit_digest || "",
            digest_valid: detail.digest_valid,
            snapshot_id: snap.snapshot_id || "",
            snapshot_name: snap.snapshot_name || "",
            summary: {
              matched_tables: Number(run.matched_tables || 0),
              succeeded_tables: Number(run.succeeded_tables || 0),
              failed_tables: Number(run.failed_tables || 0),
              skipped_tables: Number(run.skipped_tables || 0),
              created_count: Number(snap.created_count || 0),
              rebuilt_count: Number(snap.rebuilt_count || 0),
              total_inserted_rows: Number(run.total_inserted_rows || snap.restored_rows || 0),
              duration_ms: Number(run.duration_ms || 0),
            },
            tables: [],
          };
        }
      } catch (_auditErr) {
        // ignore fallback lookup error
      }
    }

    if (finalRes && (finalRes.run_id || finalRes.status || finalRes.summary)) {
      this.execResult = { ...finalRes, tool_id: TOOL_ID };
      this._setStep(4);
      this.onRunCompleted?.(this.execResult);
      if (isExtract && finalRes.snapshot_id) {
        this.onSnapshotsChanged?.();
      }
      if (finalRes.status === "SUCCESS") {
        Toast.success(isExtract ? "表结构快照已提取" : "表结构同步已完成");
      } else if (finalRes.status === "PARTIAL") {
        Toast.warn(finalRes.warning || finalRes.message || "部分完成，请查看回执");
      } else if (finalRes.status === "CANCELLED") {
        Toast.info("同步已中止并生成审计回执");
      } else {
        Toast.error(errMsg || finalRes.error || finalRes.message || "结构同步存在异常");
      }
    } else {
      Toast.error(errMsg || "结构同步失败");
      this._setStep(this.planResult ? 2 : 1);
    }
    this.render();
  }

  _startProgressPolling(taskId) {
    this._stopProgressPolling();
    this._pollFailCount = 0;

    const scheduleNext = (delayMs) => {
      if (!this.busyExec || this._activeTaskId !== taskId) return;
      this._pollTimer = setTimeout(poll, delayMs);
    };

    const poll = async () => {
      if (!this.busyExec || this._activeTaskId !== taskId || this._pollInFlight) return;
      this._pollInFlight = true;
      let settled = false;
      let nextDelay = POLL_BACKOFF_DELAYS_MS[0];
      try {
        const res = await toolkitApi.getDdlSyncProgress(taskId, this.activeRunId);
        this._pollFailCount = 0;
        if (res?.found && res.progress && this.liveProgress && this._activeTaskId === taskId) {
          const prevPct = Number(this.liveProgress.percent || 0);
          const nextPctRaw = res.progress.percent;
          const nextStatus = String(res.progress.status || this.liveProgress.status || "RUNNING").toUpperCase();
          const effPct =
            nextPctRaw !== undefined && nextPctRaw !== null && Number.isFinite(Number(nextPctRaw))
              ? nextStatus === "RUNNING"
                ? Math.max(prevPct, Number(nextPctRaw))
                : Number(nextPctRaw)
              : prevPct;
          if (res.progress.run_id && !this.activeRunId) {
            this.activeRunId = String(res.progress.run_id);
          }
          const incomingPhases =
            this.liveProgress.is_inceptor && Array.isArray(res.progress.phases)
              ? res.progress.phases.filter((ph) => ph !== "延迟外键")
              : res.progress.phases;
          this.liveProgress = {
            ...this.liveProgress,
            ...res.progress,
            phases: incomingPhases || this.liveProgress.phases,
            percent: effPct,
            started_at_ms: this.liveProgress.started_at_ms,
            elapsed_ms: Math.max(0, Date.now() - this.liveProgress.started_at_ms),
            cancelling: this.liveProgress.cancelling,
            is_inceptor: this.liveProgress.is_inceptor,
            poll_net_status: "",
          };
          this._patchStep3Progress();
        } else if (this.liveProgress && this.liveProgress.poll_net_status) {
          this.liveProgress.poll_net_status = "";
          this._patchStep3Progress();
        }
        if (res?.done && this._activeTaskId === taskId) {
          settled = true;
          this._handleExecutionSettled(res.result || null, res.error || "", taskId);
          return;
        }
      } catch (_err) {
        this._pollFailCount += 1;
        const idx = Math.min(this._pollFailCount, POLL_BACKOFF_DELAYS_MS.length - 1);
        nextDelay = POLL_BACKOFF_DELAYS_MS[idx];
        if (this.liveProgress && this._activeTaskId === taskId) {
          this.liveProgress.poll_net_status = "连接波动，重连探询中…";
          this.liveProgress.elapsed_ms = Math.max(0, Date.now() - this.liveProgress.started_at_ms);
          this._patchStep3Progress();
        }
      } finally {
        this._pollInFlight = false;
        if (!settled) {
          scheduleNext(nextDelay);
        }
      }
    };

    scheduleNext(360);
    this._elapsedTimer = setInterval(() => {
      if (this.step === 3 && this.liveProgress) {
        this.liveProgress.elapsed_ms = Math.max(0, Date.now() - this.liveProgress.started_at_ms);
        const metaEl = this._step3Refs?.metaEl || this.root.querySelector("#tkDdlProgressMetaLine");
        if (metaEl) metaEl.textContent = this._formatProgressMeta(this.liveProgress);
      }
    }, 450);
  }

  _formatProgressMeta(p) {
    const elapsedSec = Math.max(0.1, Number(p.elapsed_ms || 0) / 1000);
    const done = Number(p.done_steps || 0);
    const total = Math.max(1, Number(p.total_steps || 1));
    let etaTxt = "";
    if (done > 0 && done < total) {
      const remMs = ((elapsedSec * 1000) / done) * (total - done);
      etaTxt = ` · 预计剩余 ${formatDurationCompact(remMs)}`;
    }
    const netTxt = p.poll_net_status ? ` · ${p.poll_net_status}` : "";
    return `已耗时 ${formatDurationCompact(elapsedSec * 1000)}${etaTxt}${netTxt}`;
  }

  async _handleCancelExec() {
    if (!this.busyExec || !this._activeTaskId) return;
    const taskId = this._activeTaskId;
    const isInc = Boolean(this.liveProgress?.is_inceptor);
    if (this.liveProgress) {
      this.liveProgress.cancelling = true;
      this._patchStep3Progress();
    }
    const [cancelRes, abortRes] = await Promise.allSettled([
      tasksApi.cancel(taskId),
      toolkitApi.abortTask(taskId),
    ]);
    if (cancelRes.status === "fulfilled" || abortRes.status === "fulfilled") {
      Toast.info(isInc ? "正在安全中止当前同步任务…" : "正在安全中止并回滚当前未提交表…");
    } else {
      this._activeAbortCtrl?.abort();
    }
  }

  // ==================== 按需 Apple Sheet 弹窗 ====================

  async _handleImportFile() {
    try {
      const picked = await pickLocalFile({ accept: ".json,.csv,.sql,.txt" });
      if (!picked) return;
      const content = await picked.text();
      if (!content.trim()) {
        Toast.warn("所选文件内容为空");
        return;
      }
      const res = await toolkitApi.importDdlSnapshot({
        filename: picked.name || "",
        content,
        default_schema:
          this.form.options.target_schema_override || this._targetConnection()?.default_schema || "public",
      });
      const snap = res.snapshot;
      if (snap?.snapshot_id) {
        this.form.snapshotId = snap.snapshot_id;
        await this.onSnapshotsChanged?.();
        Toast.success(`已导入 ${snap.table_count} 张表 (${String(res.format || "").toUpperCase()})`);
        this.render();
      }
    } catch (err) {
      Toast.error(err.message || "导入 DDL 文件失败");
    }
  }

  _openPasteImportModal() {
    const nameInput = el("input", {
      className: "mac-input",
      placeholder: "快照名称（可选）",
    });
    const textArea = el("textarea", {
      className: "mac-input tk-textarea mono",
      rows: 8,
      placeholder: "粘贴建表 .sql、rdam.ddl_sync_meta CSV 或 JSON 快照内容…",
    });

    Modal.open({
      title: "粘贴导入 DDL",
      width: "min(560px, 94vw)",
      body: el(
        "div",
        { className: "tk-sheet-stack" },
        el(
          "div",
          { className: "tk-inset-group" },
          el(
            "div",
            { className: "tk-inset-row tk-sheet-row" },
            el("span", { className: "tk-sheet-row-label", text: "快照名称" }),
            nameInput
          )
        ),
        textArea
      ),
      footer: [
        el("button", {
          type: "button",
          className: "mac-btn",
          text: "取消",
          onClick: () => Modal.close("cancel"),
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: "解析并存档",
          onClick: async () => {
            const content = textArea.value.trim();
            if (!content) {
              Toast.warn("请粘贴 DDL 内容");
              return;
            }
            try {
              const res = await toolkitApi.importDdlSnapshot({
                name: nameInput.value.trim(),
                content,
                default_schema:
                  this.form.options.target_schema_override || this._targetConnection()?.default_schema || "public",
              });
              if (res.snapshot?.snapshot_id) {
                this.form.snapshotId = res.snapshot.snapshot_id;
                await this.onSnapshotsChanged?.();
                Toast.success(`已导入 ${res.snapshot.table_count} 张表`);
                Modal.close("done");
                this.render();
              }
            } catch (err) {
              Toast.error(err.message || "解析导入失败");
            }
          },
        }),
      ],
    });
  }

  _openSnapshotsModal() {
    const bodyEl = el("div", { className: "tk-sheet-stack" });

    const renderList = () => {
      const snaps = this.getSnapshots?.() || [];
      const rows = snaps.length
        ? snaps.map((s) =>
            el(
              "div",
              { className: "tk-inset-row tk-receipt-row" },
              el(
                "div",
                { className: "tk-receipt-row-meta" },
                el(
                  "div",
                  { className: "tk-row" },
                  el("span", { className: "tk-receipt-tbl", text: s.name }),
                  el("span", { className: "tk-pill is-neutral tabular-nums", text: `${s.table_count} 表` })
                ),
                el("div", {
                  className: "tk-receipt-sub",
                  text: `${s.source_env_label || s.source_db_type || "快照"} · ${s.updated_at || s.created_at}`,
                })
              ),
              el(
                "div",
                { className: "tk-row" },
                el("button", {
                  type: "button",
                  className: "mac-btn btn-xs",
                  text: ".sql",
                  onClick: () => toolkitApi.exportDdlSnapshot(s.snapshot_id, "sql"),
                }),
                el("button", {
                  type: "button",
                  className: "mac-btn btn-xs",
                  text: ".csv",
                  onClick: () => toolkitApi.exportDdlSnapshot(s.snapshot_id, "csv"),
                }),
                el("button", {
                  type: "button",
                  className: "mac-btn btn-xs mac-btn-primary",
                  text: "去还原",
                  onClick: () => {
                    Modal.close("restore");
                    this.openRestoreWithSnapshot(s.snapshot_id);
                  },
                }),
                el("button", {
                  type: "button",
                  className: "mac-btn btn-xs",
                  text: "删除",
                  onClick: async () => {
                    try {
                      await toolkitApi.deleteDdlSnapshot(s.snapshot_id);
                      if (this.form.snapshotId === s.snapshot_id) this.form.snapshotId = "";
                      await this.onSnapshotsChanged?.();
                      renderList();
                      this.render();
                      Toast.success("已删除快照");
                    } catch (err) {
                      Toast.error(err.message || "删除快照失败");
                    }
                  },
                })
              )
            )
          )
        : [
            el(
              "div",
              { className: "tk-inset-row tk-receipt-empty" },
              el("span", { className: "tk-muted-line", text: "暂无工作区 DDL 快照，可点击「提取快照」或导入文件创建" })
            ),
          ];

      clearEl(bodyEl, el("div", { className: "tk-inset-group" }, rows));
    };

    renderList();

    Modal.open({
      title: "工作区 DDL 快照仓",
      width: "min(620px, 94vw)",
      body: bodyEl,
      footer: [
        el("button", {
          type: "button",
          className: "mac-btn",
          text: "导入文件…",
          onClick: async () => {
            await this._handleImportFile();
            renderList();
          },
        }),
        el("button", {
          type: "button",
          className: "mac-btn",
          text: "粘贴导入",
          onClick: () => {
            Modal.close("paste");
            this._openPasteImportModal();
          },
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: "关闭",
          onClick: () => Modal.close("close"),
        }),
      ],
    });
  }

  _openStrategyModal() {
    const opts = this.form.options;
    const isInceptorTgt = this._isInceptorConn(this._effectiveDialectConn());

    const mkSelect = (label, ariaLabel, key, items) => {
      const sel = el(
        "select",
        {
          className: "mac-input tk-sheet-select",
          "aria-label": ariaLabel,
          onChange: (e) => {
            syncSelectTitle(e.target);
            opts[key] = e.target.value;
            this.render();
          },
        },
        items.map(([v, t]) => el("option", { value: v, selected: opts[key] === v, text: t }))
      );
      syncSelectTitle(sel);
      return el(
        "div",
        { className: "tk-inset-row tk-sheet-row" },
        el("span", { className: "tk-sheet-row-label", text: label }),
        sel
      );
    };

    const mkSwitch = (label, key) =>
      el(
        "label",
        { className: "tk-inset-row tk-sheet-row" },
        el("span", { className: "tk-sheet-row-label", text: label }),
        el("input", {
          type: "checkbox",
          checked: Boolean(opts[key]),
          onChange: (e) => {
            opts[key] = Boolean(e.target.checked);
            this.render();
          },
        })
      );

    const lockInput = el("input", {
      type: "number",
      min: "1",
      max: "300",
      className: "mac-input tk-sheet-num tabular-nums",
      value: String(opts.lock_timeout_sec || 5),
      onBlur: (e) => {
        opts.lock_timeout_sec = Math.max(1, Math.min(300, Math.round(Number(e.target.value) || 5)));
        e.target.value = String(opts.lock_timeout_sec);
        this.render();
      },
    });

    const timeoutInput = el("input", {
      type: "number",
      min: "0",
      max: "3600",
      className: "mac-input tk-sheet-num tabular-nums",
      "aria-label": "执行超时 (秒)",
      placeholder: isInceptorTgt ? "600" : "0 (自动)",
      value: String(Math.max(0, Math.min(3600, Math.round(Number(opts.timeout_sec || 0))))),
      onInput: (e) => {
        const n = Number(e.target.value);
        if (Number.isFinite(n) && n >= 0) {
          opts.timeout_sec = Math.min(3600, Math.round(n));
          this._userTouchedOptions.add("timeout_sec");
        }
      },
      onBlur: (e) => {
        const fallback = isInceptorTgt ? 600 : 0;
        const raw = String(e.target.value ?? "").trim();
        const clamped =
          raw === ""
            ? fallback
            : Math.max(0, Math.min(3600, Math.round(Number(raw) || 0)));
        opts.timeout_sec = clamped;
        this._userTouchedOptions.add("timeout_sec");
        e.target.value = String(clamped);
        this.render();
      },
    });

    const syncConcurrencyInput = (raw, clampInput = false) => {
      const parsed = Number(String(raw ?? "").trim());
      if (!clampInput && (!String(raw ?? "").trim() || !Number.isFinite(parsed))) return;
      if (!clampInput && (parsed < MIN_CONCURRENCY || parsed > MAX_CONCURRENCY)) return;
      const next = normalizeConcurrency(parsed, isInceptorTgt ? 2 : DEFAULT_CONCURRENCY);
      opts.concurrency = next;
      this._userTouchedOptions.add("concurrency");
      if (clampInput) concurrencyInput.value = String(next);
      this.render();
    };

    const concurrencyInput = el("input", {
      type: "number",
      min: String(MIN_CONCURRENCY),
      max: String(MAX_CONCURRENCY),
      step: "1",
      className: "mac-input tk-sheet-num tabular-nums",
      "aria-label": "并发线程数",
      value: String(normalizeConcurrency(opts.concurrency)),
      onInput: (e) => syncConcurrencyInput(e.target.value, false),
      onChange: (e) => syncConcurrencyInput(e.target.value, true),
      onBlur: (e) => syncConcurrencyInput(e.target.value, true),
    });

    const schemaMapInput = el("input", {
      className: "mac-input tk-sheet-select mono",
      placeholder: "留空保持源 Schema",
      value: opts.target_schema_override || "",
      onInput: (e) => {
        opts.target_schema_override = e.target.value.trim();
      },
      onBlur: () => this.render(),
    });

    const coreGroup = el(
      "div",
      { className: "tk-inset-group" },
      mkSelect("已有表处理", "已有表冲突处理策略", "existing_table_policy", [
        ["backup_rebuild", "备份原表并自动回插（推荐）"],
        ["skip_existing", "目标已存在则跳过"],
        ["rebuild_no_data", "备份原表但仅建空结构"],
      ]),
      mkSelect(
        "回插异常处理",
        "数据回插失败处理策略",
        "on_restore_error",
        isInceptorTgt
          ? [
              ["rollback", "失败自动重命名还原原表（推荐）"],
              ["keep_backup", "保留新建表与 _bak_ 备份表"],
            ]
          : [
              ["rollback", "整表原子回滚，原表零损（推荐）"],
              ["keep_backup", "保留新建表与 _bak_ 备份表"],
            ]
      ),
      el(
        "div",
        { className: "tk-inset-row tk-sheet-row" },
        el("span", { className: "tk-sheet-row-label", text: "并发线程数" }),
        concurrencyInput
      ),
      isInceptorTgt
        ? el(
            "div",
            { className: "tk-inset-row tk-sheet-row" },
            el("span", { className: "tk-sheet-row-label", text: "执行超时 (秒)" }),
            timeoutInput
          )
        : el(
            "div",
            { className: "tk-inset-row tk-sheet-row" },
            el("span", { className: "tk-sheet-row-label", text: "锁等待超时 (秒)" }),
            lockInput
          ),
      el(
        "div",
        { className: "tk-inset-row tk-sheet-row" },
        el("span", { className: "tk-sheet-row-label", text: "目标 Schema 映射" }),
        schemaMapInput
      )
    );

    const objGroup = el(
      "div",
      { className: "tk-inset-group" },
      !isInceptorTgt ? mkSwitch("同步二级索引", "include_indexes") : null,
      !isInceptorTgt ? mkSwitch("同步表与列注释", "include_comments") : null,
      !isInceptorTgt ? mkSwitch("Pass 2 延迟应用外键约束", "include_foreign_keys") : null,
      mkSwitch(isInceptorTgt ? "保留分区定义" : "同步 PG 10+ 声明式子分区树", "include_partitions"),
      mkSwitch("通配扫描自动排除 *_bak_* / 临时表", "exclude_backup_tables"),
      mkSwitch("单表失败后继续同步其余表", "continue_on_error")
    );

    Modal.open({
      title: "同步高级策略",
      width: "min(520px, 92vw)",
      body: el("div", { className: "tk-sheet-stack" }, coreGroup, objGroup),
      footer: [
        el("button", {
          type: "button",
          className: "mac-btn",
          text: "恢复默认",
          onClick: () => {
            this._userTouchedOptions.clear();
            this.form.options = defaultDdlOptions();
            this._applyDialectSmartDefaults();
            Modal.close("reset");
            this.render();
            Toast.info("已恢复默认同步策略");
          },
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: "完成",
          onClick: () => {
            syncConcurrencyInput(concurrencyInput.value, true);
            Modal.close("done");
          },
        }),
      ],
    });
  }

  _openPresetsModal() {
    const bodyEl = el("div", { className: "tk-sheet-stack" });
    const nameInput = el("input", { className: "mac-input", placeholder: "输入模板名称（如 DWS→PG 核心表）" });

    const renderBody = () => {
      const all = (this.getPresets?.() || []).filter((p) => p.tool_id === TOOL_ID);
      const rows = all.length
        ? all.map((p) =>
            el(
              "div",
              { className: "tk-inset-row tk-receipt-row" },
              el(
                "div",
                { className: "tk-receipt-row-meta" },
                el("div", { className: "tk-receipt-tbl", text: p.name }),
                el("div", { className: "tk-receipt-sub", text: p.updated_at || p.created_at || "" })
              ),
              el(
                "div",
                { className: "tk-row" },
                el("button", {
                  type: "button",
                  className: "mac-btn btn-xs mac-btn-primary",
                  text: "应用",
                  onClick: () => {
                    const cfg = p.config || {};
                    if (cfg.mode) this.form.mode = cfg.mode;
                    if (cfg.sourceConnectionId || p.connection_id) {
                      this.form.sourceConnectionId = cfg.sourceConnectionId || p.connection_id;
                    }
                    if (cfg.targetConnectionId) this.form.targetConnectionId = cfg.targetConnectionId;
                    if (Array.isArray(cfg.selectedTables)) this.form.selectedTables = [...cfg.selectedTables];
                    if (typeof cfg.tablePatterns === "string") this.form.tablePatterns = cfg.tablePatterns;
                    if (cfg.options) {
                      this.form.options = {
                        ...defaultDdlOptions(),
                        ...cfg.options,
                        concurrency: normalizeConcurrency(cfg.options.concurrency, DEFAULT_CONCURRENCY),
                        timeout_sec: Math.max(0, Math.min(3600, Math.round(Number(cfg.options.timeout_sec || 0)))),
                      };
                      if ("concurrency" in cfg.options) this._userTouchedOptions.add("concurrency");
                      if ("timeout_sec" in cfg.options) this._userTouchedOptions.add("timeout_sec");
                    }
                    if (this.form.sourceConnectionId && this.form.sourceConnectionId !== this.getActiveConnectionId()) {
                      this.onSelectConnection(this.form.sourceConnectionId, {
                        syncTablesFromTree: false,
                        fromDdlPanel: true,
                      });
                    }
                    if (this.form.sourceConnectionId && this.form.mode !== "restore_snapshot") {
                      this.onSyncTreeSelection(this.form.sourceConnectionId, this.form.selectedTables);
                    }
                    Modal.close("apply");
                    this.render();
                    Toast.success(`已应用模板「${p.name}」`);
                  },
                }),
                el("button", {
                  type: "button",
                  className: "mac-btn btn-xs",
                  text: "删除",
                  onClick: async () => {
                    await toolkitApi.deletePreset(p.preset_id);
                    await this.onPresetsChanged?.();
                    renderBody();
                  },
                })
              )
            )
          )
        : [
            el(
              "div",
              { className: "tk-inset-row tk-receipt-empty" },
              el("span", { className: "tk-muted-line", text: "暂无保存的同步参数模板" })
            ),
          ];

      clearEl(
        bodyEl,
        el(
          "div",
          { className: "tk-row" },
          nameInput,
          el("button", {
            type: "button",
            className: "mac-btn mac-btn-primary",
            text: "存为模板",
            onClick: async () => {
              const nm = nameInput.value.trim();
              if (!nm) {
                Toast.warn("请输入模板名称");
                return;
              }
              try {
                await toolkitApi.savePreset({
                  tool_id: TOOL_ID,
                  name: nm,
                  connection_id: this._activeConnection()?.connection_id || this.getActiveConnectionId(),
                  config: {
                    mode: this.form.mode,
                    sourceConnectionId: this._activeConnection()?.connection_id || "",
                    targetConnectionId: this.form.targetConnectionId,
                    selectedTables: [...this.form.selectedTables],
                    tablePatterns: this.form.tablePatterns,
                    options: {
                      ...this.form.options,
                      concurrency: normalizeConcurrency(this.form.options.concurrency),
                    },
                  },
                });
                nameInput.value = "";
                await this.onPresetsChanged?.();
                renderBody();
                Toast.success("已保存工作区模板");
              } catch (err) {
                Toast.error(err.message || "保存模板失败");
              }
            },
          })
        ),
        el("div", { className: "tk-inset-group" }, rows)
      );
    };

    renderBody();
    Modal.open({
      title: "结构同步参数模板",
      width: "min(520px, 92vw)",
      body: bodyEl,
      footer: [
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: "关闭",
          onClick: () => Modal.close("close"),
        }),
      ],
    });
  }

  _openDdlPreviewModal(tbl) {
    let viewTab = "sanitized"; // sanitized | raw
    const bodyEl = el("div", { className: "tk-sheet-stack" });

    const renderContent = () => {
      const showingSanitized = viewTab === "sanitized" && this.planResult?.mode !== "extract_only";
      const sqlVal = showingSanitized ? tbl.sanitized_ddl || tbl.raw_ddl || "" : tbl.raw_ddl || "";
      const sqlBox = new SqlCodeBox({
        title: `${tbl.target_fq_name || tbl.fq_name} · ${showingSanitized ? "目标执行 DDL" : "源库原始 DDL"}`,
        filename: `${tbl.table_name || "table"}.sql`,
        downloadLabel: ".sql",
        readOnly: true,
        placeholder: "只读 DDL 结构预览",
        minHeight: "260px",
        value: sqlVal || "-- 无 DDL 内容",
      });

      const seg =
        this.planResult?.mode !== "extract_only"
          ? el(
              "div",
              { className: "tk-row-between" },
              el(
                "div",
                { className: "tk-header-seg", role: "tablist" },
                [
                  ["sanitized", "清洗后目标 DDL"],
                  ["raw", "源库原始 DDL"],
                ].map(([id, label]) =>
                  el("button", {
                    type: "button",
                    role: "tab",
                    "aria-selected": viewTab === id ? "true" : "false",
                    className: `tk-header-seg-btn ${viewTab === id ? "is-active" : ""}`.trim(),
                    text: label,
                    onClick: () => {
                      viewTab = id;
                      renderContent();
                    },
                  })
                )
              ),
              el("span", {
                className: "tk-muted-line",
                text: `${tbl.col_count || 0} 列 · ${tbl.storage_type || "-"} · ${tbl.part_type || "-"}`,
              })
            )
          : null;

      const transRow =
        tbl.transformations?.length
          ? el(
              "div",
              { className: "tk-row" },
              tbl.transformations.map((tr) => el("span", { className: "tk-pill is-primary", text: tr }))
            )
          : null;

      const warnEls = (tbl.warnings || []).map((w) =>
        el("div", { className: "tk-inline-alert is-warning", text: w })
      );

      clearEl(bodyEl, seg, transRow, ...warnEls, sqlBox.root);
    };

    renderContent();

    Modal.open({
      title: `DDL 预览 · ${tbl.target_fq_name || tbl.fq_name}`,
      width: "min(700px, 94vw)",
      body: bodyEl,
      footer: [
        el("button", {
          type: "button",
          className: "mac-btn",
          text: "复制 SQL",
          onClick: async () => {
            const val = viewTab === "sanitized" ? tbl.sanitized_ddl || tbl.raw_ddl : tbl.raw_ddl;
            await copyText(val || "");
            Toast.success("已复制 DDL");
          },
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: "关闭",
          onClick: () => Modal.close("close"),
        }),
      ],
    });
  }

  async _openAiPlanModal() {
    if (!this.planResult) return;
    const bodyEl = el("div", { className: "tk-sheet-stack" });
    const renderRes = (res) => {
      clearEl(
        bodyEl,
        el(
          "div",
          { className: "tk-row" },
          svgIcon("sparkles", 14),
          badge(res.source === "llm" ? `AI · ${res.model}` : "规则评估", "warn")
        ),
        el("pre", { className: "tk-pre-box", text: res.analysis || "暂无额外风险提示" })
      );
    };

    const cached = this._aiPlanCache.get(this.planResult);
    if (cached) {
      renderRes(cached);
    } else {
      clearEl(bodyEl, el("div", { className: "tk-muted-line", text: "正在评估同步风险与方言兼容性…" }));
    }

    Modal.open({
      title: "AI 同步风险评估",
      width: "min(540px, 92vw)",
      body: bodyEl,
      footer: [
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: "关闭",
          onClick: () => Modal.close("close"),
        }),
      ],
    });

    if (cached) return;
    try {
      const res = await toolkitApi.aiAnalyzePlan(this.planResult);
      this._aiPlanCache.set(this.planResult, res);
      renderRes(res);
    } catch (err) {
      clearEl(bodyEl, el("div", { className: "tk-inline-alert is-error", text: err.message || "评估失败" }));
    }
  }

  // ==================== 顶部静谧 4 步指示器 ====================

  _renderStepper() {
    const steps = [
      [1, "选定范围"],
      [2, "核对结构"],
      [3, "同步进度"],
      [4, "完成回执"],
    ];
    const children = [];
    steps.forEach(([num, label], idx) => {
      const isActive = this.step === num;
      const isDone = this.step > num;
      const clickable = !this.busyExec && ((num === 1 && this.step !== 1) || (num === 2 && Boolean(this.planResult)));
      children.push(
        el(
          "button",
          {
            type: "button",
            className: `tk-step-item ${isActive ? "is-active" : ""} ${isDone ? "is-done" : ""} ${
              clickable ? "is-clickable" : ""
            }`.trim(),
            disabled: !clickable,
            onClick: () => {
              if (!clickable) return;
              this._setStep(num);
              this.render();
            },
          },
          el("span", { className: "tk-step-num tabular-nums", text: isDone ? "✓" : String(num) }),
          el("span", { text: label })
        )
      );
      if (idx < steps.length - 1) {
        children.push(el("span", { className: "tk-step-line" }));
      }
    });
    return el("nav", { className: "tk-stepper", "aria-label": "表结构同步步骤" }, children);
  }

  // ==================== 第 1 步：选定范围 ====================

  _renderStep1(animate = false) {
    const conns = this.getConnections() || [];
    const srcConn = this._activeConnection();
    const tgtConn = this._targetConnection();
    const snaps = this.getSnapshots?.() || [];
    const activeSnap = this._selectedSnapshot();
    const mode = this.form.mode;
    const opts = this.form.options;

    const mkModeCard = (val, glyph, title, sub) => {
      const active = mode === val;
      return el(
        "button",
        {
          type: "button",
          className: `tk-mode-card ${active ? "is-active" : ""}`.trim(),
          onClick: () => {
            if (this.form.mode !== val) {
              this.form.mode = val;
              this.planResult = null;
              this.selectedPlanKeys.clear();
              this._applyDialectSmartDefaults();
              this.render();
            }
          },
        },
        el("span", { className: "tk-mode-glyph", text: glyph }),
        el(
          "div",
          { className: "tk-mode-meta" },
          el("div", { className: "tk-mode-title", text: title }),
          el("div", { className: "tk-mode-sub", text: sub })
        )
      );
    };

    // 来源卡片
    let leftFlowBox;
    if (mode === "restore_snapshot") {
      const snapSel = el(
        "select",
        {
          className: "mac-input",
          "aria-label": "选择待还原 DDL 快照",
          onChange: (e) => {
            syncSelectTitle(e.target);
            this.form.snapshotId = e.target.value;
            this.render();
          },
        },
        snaps.length
          ? snaps.map((s) =>
              el("option", {
                value: s.snapshot_id,
                selected: s.snapshot_id === this.form.snapshotId,
                text: `${s.name} (${s.table_count} 表)`,
              })
            )
          : el("option", { value: "", text: "暂无快照，请先导入或提取" })
      );
      syncSelectTitle(snapSel);
      leftFlowBox = el(
        "div",
        { className: "tk-date-box" },
        el(
          "div",
          { className: "tk-row-between" },
          el("span", { className: "tk-date-box-label", text: "来源快照" }),
          el("button", {
            type: "button",
            className: "tk-quick-btn",
            text: "导入文件…",
            onClick: () => this._handleImportFile(),
          })
        ),
        snapSel
      );
    } else {
      const srcSel = el(
        "select",
        {
          className: "mac-input",
          "aria-label": "选择来源数据源",
          onChange: (e) => {
            syncSelectTitle(e.target);
            this.setSourceConnection(e.target.value);
          },
        },
        conns.length
          ? conns.map((c) =>
              el("option", {
                value: c.connection_id,
                selected: c.connection_id === srcConn?.connection_id,
                text: formatConnOptionLabel(c),
              })
            )
          : el("option", { value: "", text: "暂无数据源" })
      );
      syncSelectTitle(srcSel);
      leftFlowBox = el(
        "div",
        { className: "tk-date-box" },
        el("span", { className: "tk-date-box-label", text: "来源数据源" }),
        srcSel
      );
    }

    // 目标卡片
    let rightFlowBox;
    if (mode === "extract_only") {
      const snapNameInput = el("input", {
        className: "mac-input",
        placeholder: "默认按数据源与时间命名",
        value: opts.snapshot_name || "",
        onInput: (e) => {
          opts.snapshot_name = e.target.value;
        },
      });
      rightFlowBox = el(
        "div",
        { className: "tk-date-box" },
        el("span", { className: "tk-date-box-label", text: "输出工作区快照" }),
        snapNameInput
      );
    } else {
      const tgtSel = el(
        "select",
        {
          className: "mac-input",
          "aria-label": "选择目标数据源",
          onChange: (e) => {
            syncSelectTitle(e.target);
            this.setTargetConnection(e.target.value);
          },
        },
        conns.length
          ? conns.map((c) =>
              el("option", {
                value: c.connection_id,
                selected: c.connection_id === tgtConn?.connection_id,
                text: formatConnOptionLabel(c),
              })
            )
          : el("option", { value: "", text: "暂无数据源" })
      );
      syncSelectTitle(tgtSel);
      rightFlowBox = el(
        "div",
        { className: "tk-date-box" },
        el(
          "div",
          { className: "tk-row-between" },
          el("span", { className: "tk-date-box-label", text: "目标数据源" }),
          opts.target_schema_override
            ? el("span", { className: "tk-pill is-primary mono", text: `→ ${opts.target_schema_override}` })
            : null
        ),
        tgtSel
      );
    }

    const dirBadgeText =
      mode === "extract_only"
        ? "离线快照"
        : `${srcConn?.db_type || activeSnap?.source_db_type || "DDL"} → ${tgtConn?.db_type || "-"}`;

    const canSwap =
      mode === "direct_sync" &&
      Boolean(srcConn?.connection_id) &&
      Boolean(tgtConn?.connection_id) &&
      srcConn.connection_id !== tgtConn.connection_id;

    const flowRow = el(
      "div",
      { className: "tk-inset-row" },
      el("div", { className: "tk-field-label", text: "同步流向" }),
      el(
        "div",
        { className: "tk-sync-flow" },
        leftFlowBox,
        el(
          "div",
          { className: "tk-date-arrow-col" },
          canSwap
            ? el("button", {
                type: "button",
                className: "tk-swap-btn",
                title: "对调来源与目标数据源",
                "aria-label": "对调来源与目标数据源",
                text: "⇄",
                onClick: () => this.swapSourceAndTarget(),
              })
            : el("span", { className: "tk-arrow-glyph", text: "→" }),
          el("span", { className: "tk-pill is-neutral", text: dirBadgeText })
        ),
        rightFlowBox
      )
    );

    // 对象范围
    const patternInput = el("input", {
      id: "tkDdlPatternInput",
      className: "tk-ghost-input mono",
      placeholder:
        mode === "restore_snapshot"
          ? "可选过滤表名（留空还原快照全部表）"
          : this.form.selectedTables.length
          ? "继续追加通配规则…"
          : "左侧勾选来源表，或输入 表名 / rdam.fact_% / all",
      value: this.form.tablePatterns,
      onInput: (e) => {
        this.form.tablePatterns = e.target.value;
        const btn = this.root.querySelector("#tkDdlPlanBtn");
        if (btn) btn.disabled = !this._canPlan();
      },
    });

    const tableChips =
      mode !== "restore_snapshot"
        ? this.form.selectedTables.map((fq) =>
            el(
              "span",
              { className: "tk-table-chip mono" },
              el("span", { text: fq }),
              el("button", {
                type: "button",
                className: "tk-chip-x",
                "aria-label": `移除 ${fq}`,
                text: "×",
                onClick: () => {
                  this.form.selectedTables = this.form.selectedTables.filter((x) => x !== fq);
                  const cid = this._activeConnection()?.connection_id || "";
                  if (cid) this.onSyncTreeSelection(cid, this.form.selectedTables);
                  this.render();
                },
              })
            )
          )
        : [];

    const scopeRow = el(
      "div",
      { className: "tk-inset-row" },
      el(
        "div",
        { className: "tk-row-between" },
        el(
          "div",
          { className: "tk-row" },
          el("span", {
            className: "tk-field-label",
            text:
              mode === "restore_snapshot"
                ? "快照表过滤"
                : mode === "extract_only"
                ? "提取表范围"
                : "来源表范围",
          }),
          mode !== "restore_snapshot" && srcConn
            ? el("span", { className: "tk-muted-line", text: `来自 ${srcConn.name}` })
            : null
        ),
        mode !== "restore_snapshot" && (this.form.selectedTables.length > 0 || this.form.tablePatterns.trim())
          ? el("button", {
              type: "button",
              className: "tk-quick-btn",
              text: "清空",
              onClick: () => {
                this.form.selectedTables = [];
                this.form.tablePatterns = "";
                const cid = this._activeConnection()?.connection_id || "";
                if (cid) this.onSyncTreeSelection(cid, []);
                this.render();
              },
            })
          : activeSnap && mode === "restore_snapshot"
          ? el("span", { className: "tk-muted-line tabular-nums", text: `快照共 ${activeSnap.table_count} 张表` })
          : null
      ),
      el("div", { className: "tk-chip-flow" }, ...tableChips, patternInput)
    );

    // 已有表冲突策略快捷胶囊（非仅提取模式）
    const conflictRow =
      mode !== "extract_only"
        ? el(
            "div",
            { className: "tk-inset-row tk-row-between" },
            el("span", { className: "tk-field-label", text: "已有表处理" }),
            el(
              "div",
              { className: "tk-row" },
              [
                ["backup_rebuild", "备份回插"],
                ["skip_existing", "跳过已有"],
                ["rebuild_no_data", "仅建空表"],
              ].map(([val, label]) =>
                el("button", {
                  type: "button",
                  className: `tk-quick-btn ${opts.existing_table_policy === val ? "is-active" : ""}`.trim(),
                  text: label,
                  onClick: () => {
                    opts.existing_table_policy = val;
                    this.render();
                  },
                })
              )
            )
          )
        : null;

    // 并发线程快捷胶囊（全 3 种模式通用，支持策略弹窗设置的 1..16 自定义值）
    const curConc = normalizeConcurrency(opts.concurrency);
    const concOptions = CONCURRENCY_PRESETS.includes(curConc)
      ? CONCURRENCY_PRESETS
      : [...CONCURRENCY_PRESETS, curConc];
    const concurrencyRow = el(
      "div",
      { className: "tk-inset-row tk-row-between" },
      el("span", { className: "tk-field-label", text: "并发线程" }),
      el(
        "div",
        { className: "tk-conc-group", role: "group", "aria-label": "并发线程数" },
        concOptions.map((n) =>
          el("button", {
            type: "button",
            className: `tk-conc-pill tabular-nums ${curConc === n ? "is-active" : ""}`.trim(),
            "aria-pressed": curConc === n ? "true" : "false",
            title: n === 1 ? "单线程顺序执行" : `${n} 线程并行`,
            text: String(n),
            onClick: () => {
              this._userTouchedOptions.add("concurrency");
              if (opts.concurrency !== n) {
                opts.concurrency = n;
                this.render();
              }
            },
          })
        )
      )
    );

    const isInceptorTgt = ["INCEPTOR", "ARGODB", "TRANSWARP_INCEPTOR", "TDH", "HOLODESK", "HIVE"].includes(
      String(tgtConn?.db_type || "").trim().toUpperCase()
    );
    const footMeta =
      mode === "extract_only"
        ? "导出工作区快照 · 兼容 ddl_sync_meta CSV"
        : isInceptorTgt
        ? "目标缺表自动新建 · 已有表安全备份重建"
        : `目标缺表自动新建 · ${opts.lock_timeout_sec}s 锁超时 · 延迟外键`;

    return el(
      "section",
      { className: `tk-apple-card ${animate ? "tk-stage-enter" : ""}`.trim() },
      el(
        "div",
        { className: "tk-card-header" },
        el("h2", { className: "tk-stage-title", text: "表结构同步" }),
        el(
          "div",
          { className: "tk-row" },
          el("button", {
            type: "button",
            className: "mac-btn btn-xs",
            text: `快照仓 (${snaps.length})`,
            onClick: () => this._openSnapshotsModal(),
          }),
          el("button", {
            type: "button",
            className: "mac-btn btn-xs",
            text: "备份表",
            title: "扫描并一键清理目标库历史 *_bak_ 备份表",
            onClick: () => {
              const targetCid =
                mode === "extract_only"
                  ? srcConn?.connection_id || ""
                  : tgtConn?.connection_id || srcConn?.connection_id || "";
              openBackupCleanupModal({
                connectionId: targetCid,
                connections: conns,
                onCleaned: (res) => this.onCleanupBackupsCompleted?.(res),
              });
            },
          }),
          el("button", {
            type: "button",
            className: "mac-btn btn-xs",
            text: "模板",
            onClick: () => this._openPresetsModal(),
          }),
          el(
            "button",
            {
              type: "button",
              className: "mac-btn btn-xs",
              onClick: () => this._openStrategyModal(),
            },
            this._hasCustomStrategy() ? el("span", { className: "tk-accent-dot" }) : null,
            el("span", { text: "策略" })
          )
        )
      ),
      el(
        "div",
        { className: "tk-mode-grid-3" },
        mkModeCard("direct_sync", "⇄", "跨库直连", "源库实时同步目标库"),
        mkModeCard("extract_only", "↓", "提取快照", "导出快照 / SQL / CSV"),
        mkModeCard("restore_snapshot", "↑", "快照还原", "从快照或文件建表")
      ),
      el("div", { className: "tk-inset-group" }, flowRow, scopeRow, conflictRow, concurrencyRow),
      el(
        "div",
        { className: "tk-card-footer" },
        el("span", { className: "tk-muted-line", text: footMeta }),
        el("button", {
          id: "tkDdlPlanBtn",
          type: "button",
          className: "mac-btn mac-btn-primary tk-cta-primary",
          disabled: !this._canPlan(),
          text: this.busyPlan
            ? mode === "extract_only"
              ? "读取中…"
              : "核对中…"
            : mode === "extract_only"
            ? "提取预检 →"
            : "核对结构 →",
          onClick: () => this.handlePlan(),
        })
      )
    );
  }

  _canPlan() {
    if (this.busyPlan || this.busyExec) return false;
    const mode = this.form.mode;
    if (mode === "extract_only") {
      return Boolean(this._activeConnection()) && (this.form.selectedTables.length > 0 || Boolean(this.form.tablePatterns.trim()));
    }
    if (mode === "restore_snapshot") {
      return Boolean(this.form.snapshotId) && Boolean(this._targetConnection());
    }
    return (
      Boolean(this._activeConnection()) &&
      Boolean(this._targetConnection()) &&
      (this.form.selectedTables.length > 0 || Boolean(this.form.tablePatterns.trim()))
    );
  }

  // ==================== 第 2 步：核对结构 ====================

  _renderStep2(animate = false) {
    const plan = this.planResult;
    if (!plan) return this._renderStep1(animate);

    const isExtract = plan.mode === "extract_only";
    const summary = plan.summary || {};
    const tables = plan.tables || [];
    const pickedCnt = tables.filter((t) => t.status !== "BLOCKED" && this.selectedPlanKeys.has(t.fq_name)).length;

    const isInceptorPlan = ["INCEPTOR", "ARGODB", "TRANSWARP_INCEPTOR", "TDH", "HOLODESK", "HIVE"].includes(
      String(plan.target_db_type || "").trim().toUpperCase()
    );
    const kpis = isExtract
      ? [
          ["命中表数", `${summary.executable || 0} / ${summary.total || 0}`],
          ["分区 / 外键", `${summary.partitioned_count || 0} 分区 · ${summary.fk_count || 0} 外键`],
          ["源库环境", plan.source_db_type || "-"],
        ]
      : [
          [
            "待同步表",
            `${pickedCnt} / ${summary.total || 0}`,
            `新 ${summary.create_new || 0} · 建 ${summary.backup_rebuild || 0}`,
          ],
          isInceptorPlan
            ? ["分区表", `${summary.partitioned_count || 0} 表`, "保留原分区定义"]
            : ["延迟外键", `${summary.fk_count || 0} 条`, "Pass 2 应用"],
          isInceptorPlan
            ? ["方言适配", `${summary.transformed_count || 0} 表清洗`, "目标缺表自动新建"]
            : ["方言适配", `${summary.transformed_count || 0} 表清洗`, `${this.form.options.lock_timeout_sec}s 锁超时`],
        ];

    const listRows = tables.length
      ? tables.map((t) => {
          const isBlocked = t.status === "BLOCKED";
          const checked = !isBlocked && this.selectedPlanKeys.has(t.fq_name);
          const act = actionVisualMeta(t.action);
          const firstTransform = t.transformations?.length ? t.transformations[0] : null;
          const createHint =
            t.action === "CREATE_NEW"
              ? t.target_schema_exists === false && firstTransform && firstTransform.includes("Schema")
                ? null
                : t.target_schema_exists === false
                ? "目标库自动建 Schema 并新建表"
                : "目标库无此表，将新建"
              : null;
          const subParts = [
            `${t.col_count || 0} 列`,
            t.storage_type || null,
            createHint,
            firstTransform,
            t.warnings?.length ? t.warnings[0] : null,
            t.blockers?.length ? t.blockers[0] : null,
          ].filter(Boolean);

          return el(
            "div",
            {
              className: `tk-inset-row tk-check-row ${isBlocked ? "is-blocked" : ""}`.trim(),
              onClick: (e) => {
                if (isBlocked || e.target.closest("button") || e.target.tagName === "INPUT") return;
                if (this.selectedPlanKeys.has(t.fq_name)) this.selectedPlanKeys.delete(t.fq_name);
                else this.selectedPlanKeys.add(t.fq_name);
                this.render();
              },
            },
            el(
              "div",
              { className: "tk-check-left" },
              el("input", {
                type: "checkbox",
                checked,
                disabled: isBlocked,
                "aria-label": `选择 ${t.fq_name}`,
                onChange: (e) => {
                  if (e.target.checked) this.selectedPlanKeys.add(t.fq_name);
                  else this.selectedPlanKeys.delete(t.fq_name);
                  this.render();
                },
              }),
              el(
                "div",
                { className: "tk-check-meta" },
                el(
                  "div",
                  { className: "tk-check-title-line" },
                  el("span", { className: "tk-check-name mono", text: t.target_fq_name || t.fq_name }),
                  el("span", { className: `tk-pill ${act.cls}`, text: act.label }),
                  t.fk_count > 0 ? el("span", { className: "tk-pill is-neutral", text: `外键 ${t.fk_count}` }) : null
                ),
                el("div", { className: "tk-check-sub", text: subParts.join(" · ") })
              )
            ),
            el(
              "div",
              { className: "tk-check-right" },
              !isBlocked
                ? el("button", {
                    type: "button",
                    className: "mac-btn btn-xs",
                    text: "预览 DDL",
                    onClick: () => this._openDdlPreviewModal(t),
                  })
                : null
            )
          );
        })
      : [
          el(
            "div",
            { className: "tk-inset-row tk-receipt-empty tk-empty-stack" },
            el("span", {
              className: "tk-muted-line",
              text:
                plan.mode === "restore_snapshot"
                  ? "快照中未命中符合过滤条件的物理表，请返回调整过滤规则"
                  : `来源库「${plan.source_connection_name || "来源库"}」未命中物理表，请返回检查来源库或表范围`,
            }),
            plan.mode === "direct_sync" &&
              plan.source_connection_id &&
              plan.target_connection_id &&
              plan.source_connection_id !== plan.target_connection_id &&
              (plan.reversed_hits || []).length > 0
              ? el("button", {
                  type: "button",
                  className: "mac-btn btn-xs mac-btn-primary",
                  text: "⇄ 对调来源与目标并重试",
                  onClick: () => this.swapSourceAndTarget({ rerunPlan: true }),
                })
              : null
          ),
        ];

    const reqConc = normalizeConcurrency(
      plan.requested_concurrency ?? this.form.options.concurrency,
      DEFAULT_CONCURRENCY
    );
    const effConc = normalizeConcurrency(
      plan.effective_concurrency ?? Math.min(reqConc, Math.max(1, tables.length || 1)),
      1
    );
    const concMeta = describeConcurrencyMeta(effConc, {
      requested: reqConc,
      note: plan.concurrency_note || "",
    });
    const concBadge = el("span", {
      className: concMeta.badgeClass,
      title: concMeta.title,
      text: concMeta.text,
    });

    return el(
      "section",
      { className: `tk-apple-card ${animate ? "tk-stage-enter" : ""}`.trim() },
      el(
        "div",
        { className: "tk-card-header" },
        el(
          "div",
          { className: "tk-row" },
          el("button", {
            type: "button",
            className: "mac-btn btn-xs",
            text: "← 修改",
            onClick: () => {
              this._setStep(1);
              this.render();
            },
          }),
          el("h2", { className: "tk-stage-title", text: isExtract ? "核对提取清单" : "核对同步清单" })
        ),
        el(
          "div",
          { className: "tk-row" },
          plan.dialect_direction ? el("span", { className: "tk-pill is-primary", text: plan.dialect_direction }) : null,
          concBadge,
          el("button", {
            type: "button",
            className: "mac-btn btn-xs",
            text: "✦ AI 评估",
            onClick: () => this._openAiPlanModal(),
          })
        )
      ),
      el(
        "div",
        { className: "tk-kpi-3" },
        kpis.map(([label, val, sub]) =>
          el(
            "div",
            { className: "tk-kpi-tile" },
            el("div", { className: "tk-kpi-label", text: label }),
            el("div", { className: "tk-kpi-val tabular-nums", text: val }),
            sub ? el("div", { className: "tk-kpi-sub", text: sub }) : null
          )
        )
      ),
      ...(plan.warnings || []).slice(0, 2).map((w) => el("div", { className: "tk-inline-alert is-warning", text: w })),
      el("div", { className: "tk-inset-group" }, listRows),
      el(
        "div",
        { className: "tk-card-footer" },
        el(
          "div",
          { className: "tk-row" },
          el("button", {
            type: "button",
            className: "mac-btn btn-xs",
            text: "全选可执行",
            onClick: () => {
              this.selectedPlanKeys = new Set(tables.filter((t) => t.status !== "BLOCKED").map((t) => t.fq_name));
              this.render();
            },
          }),
          el("span", { className: "tk-muted-line tabular-nums", text: `已选 ${pickedCnt} 表` })
        ),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary tk-cta-primary",
          disabled: pickedCnt === 0 || this.busyExec,
          text: isExtract ? `保存快照并导出 (${pickedCnt} 表)` : `开始同步 (${pickedCnt} 表)`,
          onClick: () => this.handleExecute(),
        })
      )
    );
  }

  // ==================== 第 3 步：同步进度（苹果风 SVG 环形总进度，零闪烁原地更新） ====================

  _buildStep3QueueRow(t) {
    const iconEl = el("span", { className: "tk-queue-icon", text: "○" });
    const nameEl = el("span", {
      className: "mono tk-queue-row-name",
      title: t.fq_name || "",
      text: t.fq_name || "",
    });
    const stageEl = el("span", {
      className: "tk-pill is-primary",
      hidden: true,
      style: { display: "none" },
      text: "",
    });
    const msgEl = el("span", {
      className: "tk-muted-line tabular-nums tk-queue-row-msg",
      text: "等待中",
    });
    const rowEl = el(
      "div",
      { className: "tk-inset-row tk-queue-row" },
      el("div", { className: "tk-queue-row-main" }, iconEl, nameEl),
      stageEl,
      msgEl
    );
    return { fqName: t.fq_name || "", rowEl, iconEl, nameEl, stageEl, msgEl };
  }

  _applyStep3QueueRow(ref, t) {
    const st = String(t.status || "PENDING").toUpperCase();
    const iconSpec =
      st === "SUCCESS"
        ? ["✓", "is-success"]
        : st === "FAILED"
        ? ["×", "is-error"]
        : st === "PARTIAL" || st === "SKIPPED"
        ? ["!", "is-warning"]
        : st === "CANCELLED"
        ? ["–", "is-warning"]
        : st === "RUNNING"
        ? ["●", "is-primary tk-pulse-soft"]
        : ["○", ""];
    const nextIconClass = `tk-queue-icon ${iconSpec[1]}`.trim();
    if (ref.iconEl.className !== nextIconClass) ref.iconEl.className = nextIconClass;
    if (ref.iconEl.textContent !== iconSpec[0]) ref.iconEl.textContent = iconSpec[0];

    const stageTxt = st === "RUNNING" ? String(t.stage || "").trim() : "";
    const showStage = Boolean(stageTxt);
    setNodeVisible(ref.stageEl, showStage);
    if (showStage && ref.stageEl.textContent !== stageTxt) ref.stageEl.textContent = stageTxt;

    const rawMsg = String(t.message || "").trim();
    let nextMsg = "";
    if (st === "RUNNING") {
      nextMsg = rawMsg && rawMsg !== stageTxt ? rawMsg : showStage ? "" : "执行中";
    } else if (rawMsg) {
      nextMsg = rawMsg;
    } else if (st === "PENDING") {
      nextMsg = "等待中";
    } else if (st === "CANCELLED") {
      nextMsg = "已中止";
    } else if (st === "SKIPPED") {
      nextMsg = "已跳过";
    } else {
      nextMsg = st;
    }
    const showMsg = Boolean(nextMsg);
    setNodeVisible(ref.msgEl, showMsg);
    if (showMsg) {
      if (ref.msgEl.textContent !== nextMsg) ref.msgEl.textContent = nextMsg;
      if (ref.msgEl.title !== nextMsg) ref.msgEl.title = nextMsg;
    }
  }

  _clearStep3WorkerChips(refs) {
    setNodeVisible(refs.workerBadgesEl, false);
    if (refs.workerFqSig || refs.workerChipRefs.length) {
      refs.workerFqSig = "";
      refs.workerChipRefs = [];
      clearEl(refs.workerBadgesEl);
    }
  }

  _patchStep3WorkerChips(refs, activeTables, tableByFq) {
    const visibleFqs = activeTables.slice(0, MAX_WORKER_CHIPS);
    const overflowCnt = Math.max(0, activeTables.length - visibleFqs.length);

    // 仅当活跃表集合内部存在同名冲突时展示 schema 前缀，保持胶囊极简可读
    const shortCounts = new Map();
    for (const fq of visibleFqs) {
      const sh = shortTableName(fq).toLowerCase();
      shortCounts.set(sh, (shortCounts.get(sh) || 0) + 1);
    }

    const entries = visibleFqs.map((fq) => {
      const row = tableByFq.get(fq);
      const stage = String(row?.stage || "").trim();
      const sh = shortTableName(fq);
      const label = (shortCounts.get(sh.toLowerCase()) || 0) > 1 ? fq : sh || fq;
      return { fq, label, stage };
    });

    const fqSig = `${entries.map((e) => e.fq).join("\n")}#${overflowCnt}`;
    if (refs.workerFqSig !== fqSig) {
      refs.workerFqSig = fqSig;
      refs.workerChipRefs = entries.map((e) => {
        const nameEl = el("span", { className: "tk-worker-chip-name mono", text: e.label });
        const stageEl = el("span", {
          className: "tk-worker-chip-tag",
          style: { display: e.stage ? "" : "none" },
          hidden: !e.stage,
          text: e.stage ? `· ${e.stage}` : "",
        });
        const chipEl = el(
          "span",
          {
            className: "tk-worker-chip",
            title: e.stage ? `${e.fq} · ${e.stage}` : e.fq,
          },
          el("span", { className: "tk-dot is-primary tk-pulse-soft" }),
          nameEl,
          stageEl
        );
        return { fq: e.fq, chipEl, nameEl, stageEl };
      });
      const overflowEl =
        overflowCnt > 0
          ? el("span", {
              className: "tk-worker-chip is-more tabular-nums",
              title: `其余 ${overflowCnt} 张表并行处理中`,
              text: `+${overflowCnt}`,
            })
          : null;
      clearEl(
        refs.workerBadgesEl,
        ...refs.workerChipRefs.map((c) => c.chipEl),
        overflowEl
      );
      return;
    }

    // 活跃表未变时仅原地更新各胶囊的 stage 文本，保持脉冲圆点动画零重置
    entries.forEach((e, idx) => {
      const cRef = refs.workerChipRefs[idx];
      if (!cRef) return;
      const nextStageTxt = e.stage ? `· ${e.stage}` : "";
      setNodeVisible(cRef.stageEl, Boolean(e.stage));
      if (e.stage && cRef.stageEl.textContent !== nextStageTxt) {
        cRef.stageEl.textContent = nextStageTxt;
      }
      const nextTitle = e.stage ? `${e.fq} · ${e.stage}` : e.fq;
      if (cRef.chipEl.title !== nextTitle) cRef.chipEl.title = nextTitle;
    });
  }

  _patchStep3Progress() {
    const refs = this._step3Refs;
    if (!refs || !refs.section?.isConnected) return;
    const p = this.liveProgress || {
      percent: 8,
      done_steps: 0,
      total_steps: 1,
      requested_concurrency: normalizeConcurrency(this.form.options.concurrency),
      concurrency: 1,
      concurrency_note: "",
      active_workers: 0,
      active_tables: [],
      active_table: "",
      active_stage: "准备中",
      phases: ["备份原表", "重建结构", "回插数据", "延迟外键"],
      active_phase_idx: 0,
      tables: [],
      elapsed_ms: 0,
      cancelling: false,
    };

    const pct = Math.max(0, Math.min(100, Number(p.percent || 0)));
    const offset = refs.circ * (1 - pct / 100);
    refs.ringFg.setAttribute("stroke-dashoffset", offset.toFixed(2));
    refs.ringFg.setAttribute("class", `tk-ring-fg ${pct >= 100 ? "is-success" : ""}`.trim());

    const pctTxt = `${pct}%`;
    if (refs.pctEl.textContent !== pctTxt) refs.pctEl.textContent = pctTxt;
    const stepsTxt = `${p.done_steps || 0} / ${p.total_steps || 1} 表`;
    if (refs.stepsEl.textContent !== stepsTxt) refs.stepsEl.textContent = stepsTxt;

    const tables = Array.isArray(p.tables) ? p.tables : [];
    const tableByFq = new Map();
    for (const t of tables) {
      if (t?.fq_name) tableByFq.set(t.fq_name, t);
    }

    let activeTables = Array.isArray(p.active_tables)
      ? p.active_tables.filter((fq) => typeof fq === "string" && fq.trim())
      : [];
    if (!activeTables.length) {
      activeTables = tables
        .filter((t) => String(t?.status || "").toUpperCase() === "RUNNING" && t.fq_name)
        .map((t) => t.fq_name);
    }

    const isPass2 = String(p.active_stage || "").trim() === "延迟外键";
    const isMultiActive = !p.cancelling && !isPass2 && activeTables.length > 1;

    if (p.cancelling) {
      const cancelMsg = p.is_inceptor ? "正在安全中止当前同步任务…" : "正在安全中止并回滚…";
      if (refs.nowTableEl.className !== "tk-progress-now-label") {
        refs.nowTableEl.className = "tk-progress-now-label";
      }
      if (refs.nowTableEl.textContent !== cancelMsg) refs.nowTableEl.textContent = cancelMsg;
      if (refs.nowTableEl.title !== cancelMsg) refs.nowTableEl.title = cancelMsg;
      setNodeVisible(refs.nowStageEl, true);
      if (refs.nowStageEl.textContent !== "中止中") refs.nowStageEl.textContent = "中止中";
      this._clearStep3WorkerChips(refs);
    } else if (isMultiActive) {
      const multiTxt = `并行处理 ${activeTables.length} 张表`;
      if (refs.nowTableEl.className !== "tk-progress-now-label tabular-nums") {
        refs.nowTableEl.className = "tk-progress-now-label tabular-nums";
      }
      if (refs.nowTableEl.textContent !== multiTxt) refs.nowTableEl.textContent = multiTxt;
      if (refs.nowTableEl.title !== multiTxt) refs.nowTableEl.title = multiTxt;
      setNodeVisible(refs.nowStageEl, false);
      setNodeVisible(refs.workerBadgesEl, true);
      this._patchStep3WorkerChips(refs, activeTables, tableByFq);
    } else {
      const singleFq = !isPass2 && activeTables.length === 1 ? activeTables[0] : p.active_table || "正在同步…";
      const singleRow = !isPass2 && activeTables.length === 1 ? tableByFq.get(singleFq) : null;
      const singleStage = isPass2 ? p.active_stage || "" : singleRow?.stage || p.active_stage || "";
      const nextNowCls = isPass2 ? "tk-progress-now-label tabular-nums" : "mono tk-progress-now-label";
      if (refs.nowTableEl.className !== nextNowCls) refs.nowTableEl.className = nextNowCls;
      if (refs.nowTableEl.textContent !== singleFq) refs.nowTableEl.textContent = singleFq;
      if (refs.nowTableEl.title !== singleFq) refs.nowTableEl.title = singleFq;
      setNodeVisible(refs.nowStageEl, Boolean(singleStage));
      if (singleStage && refs.nowStageEl.textContent !== singleStage) {
        refs.nowStageEl.textContent = singleStage;
      }
      this._clearStep3WorkerChips(refs);
    }

    const effConc = normalizeConcurrency(p.concurrency ?? this.form.options.concurrency, 1);
    const reqConc = normalizeConcurrency(p.requested_concurrency ?? this.form.options.concurrency, effConc);
    const concMeta = describeConcurrencyMeta(effConc, {
      requested: reqConc,
      note: p.concurrency_note || "",
    });
    if (refs.concBadgeEl.className !== concMeta.badgeClass) {
      refs.concBadgeEl.className = concMeta.badgeClass;
    }
    if (refs.concBadgeEl.textContent !== concMeta.text) refs.concBadgeEl.textContent = concMeta.text;
    if (refs.concBadgeEl.title !== concMeta.title) refs.concBadgeEl.title = concMeta.title;

    const metaTxt = this._formatProgressMeta(p);
    if (refs.metaEl.textContent !== metaTxt) refs.metaEl.textContent = metaTxt;

    // 阶段胶囊：同构原地切换 className，保持 CSS 过渡顺滑
    const phases = Array.isArray(p.phases) ? p.phases : [];
    const phaseKey = phases.join("|");
    if (refs.phaseKey !== phaseKey) {
      refs.phaseKey = phaseKey;
      refs.phasePillEls = phases.map((ph) => el("span", { className: "tk-day-pill", text: ph }));
      clearEl(refs.phaseTrackEl, refs.phasePillEls);
    }
    const activePhaseIdx = Number(p.active_phase_idx || 0);
    refs.phasePillEls.forEach((pillEl, idx) => {
      const cls =
        idx < activePhaseIdx ? "is-done" : idx === activePhaseIdx ? "is-current" : "";
      const nextCls = `tk-day-pill ${cls}`.trim();
      if (pillEl.className !== nextCls) pillEl.className = nextCls;
    });

    // 逐表队列：原地更新状态图标与各表独立阶段，绝不销毁滚动容器或重播入场动效
    setNodeVisible(refs.queueGroupEl, tables.length > 0);
    const tblKey = tables.map((t) => t.fq_name || "").join("\n");
    if (refs.tableListKey !== tblKey) {
      const prevScroll = refs.queueGroupEl.scrollTop;
      refs.tableListKey = tblKey;
      refs.queueRows = tables.map((t) => this._buildStep3QueueRow(t));
      clearEl(
        refs.queueGroupEl,
        refs.queueRows.map((r) => r.rowEl)
      );
      refs.queueGroupEl.scrollTop = prevScroll;
    }
    let firstRunningIdx = -1;
    tables.forEach((t, idx) => {
      const rowRef = refs.queueRows[idx];
      if (rowRef) this._applyStep3QueueRow(rowRef, t);
      if (firstRunningIdx < 0 && String(t.status || "").toUpperCase() === "RUNNING") {
        firstRunningIdx = idx;
      }
    });
    if (firstRunningIdx >= 0 && firstRunningIdx !== refs.lastRunningIdx) {
      refs.lastRunningIdx = firstRunningIdx;
      const activeRow = refs.queueRows[firstRunningIdx]?.rowEl;
      if (activeRow && refs.queueGroupEl.scrollHeight > refs.queueGroupEl.clientHeight) {
        const rowTop = activeRow.offsetTop;
        const rowBottom = rowTop + activeRow.offsetHeight;
        const viewTop = refs.queueGroupEl.scrollTop;
        const viewBottom = viewTop + refs.queueGroupEl.clientHeight;
        if (rowTop < viewTop) {
          refs.queueGroupEl.scrollTop = rowTop;
        } else if (rowBottom > viewBottom) {
          refs.queueGroupEl.scrollTop = rowBottom - refs.queueGroupEl.clientHeight;
        }
      }
    }

    refs.cancelBtn.disabled = Boolean(p.cancelling);
    const cancelTxt = p.cancelling ? "正在中止…" : "停止同步";
    if (refs.cancelBtn.textContent !== cancelTxt) refs.cancelBtn.textContent = cancelTxt;
  }

  _renderStep3(animate = false) {
    const radius = 58;
    const circ = 2 * Math.PI * radius;

    const ringFg = svgEl("circle", {
      class: "tk-ring-fg",
      cx: "72",
      cy: "72",
      r: String(radius),
      "stroke-dasharray": circ.toFixed(2),
      "stroke-dashoffset": circ.toFixed(2),
    });
    const ringSvg = svgEl(
      "svg",
      { class: "tk-ring-svg", viewBox: "0 0 144 144", "aria-hidden": "true" },
      svgEl("circle", { class: "tk-ring-bg", cx: "72", cy: "72", r: String(radius) }),
      ringFg
    );

    const pctEl = el("div", { className: "tk-ring-pct tabular-nums", text: "0%" });
    const stepsEl = el("div", { className: "tk-ring-steps tabular-nums", text: "0 / 1 表" });
    const nowTableEl = el("span", { className: "mono tk-progress-now-label", text: "正在同步…" });
    const nowStageEl = el("span", {
      className: "tk-pill is-primary",
      hidden: true,
      style: { display: "none" },
      text: "",
    });
    const workerBadgesEl = el("div", {
      className: "tk-worker-badges",
      hidden: true,
      style: { display: "none" },
    });
    const concBadgeEl = el("span", { className: "tk-conc-meta-badge tabular-nums", text: "" });
    const metaEl = el("div", {
      id: "tkDdlProgressMetaLine",
      className: "tk-muted-line tabular-nums tk-progress-meta",
      text: "",
    });
    const phaseTrackEl = el("div", { className: "tk-day-track" });
    const queueGroupEl = el("div", { className: "tk-inset-group tk-progress-queue" });
    const cancelBtn = el("button", {
      type: "button",
      className: "mac-btn",
      text: "停止同步",
      onClick: () => this._handleCancelExec(),
    });

    const section = el(
      "section",
      { className: `tk-apple-card ${animate ? "tk-stage-enter" : ""}`.trim() },
      el(
        "div",
        { className: "tk-progress-hero" },
        el(
          "div",
          { className: "tk-ring-wrap" },
          ringSvg,
          el("div", { className: "tk-ring-center" }, pctEl, stepsEl)
        ),
        el(
          "div",
          { className: "tk-progress-now" },
          el("span", { className: "tk-dot is-primary tk-pulse-soft" }),
          nowTableEl,
          nowStageEl
        ),
        workerBadgesEl,
        el("div", { className: "tk-progress-meta-row" }, concBadgeEl, metaEl),
        phaseTrackEl
      ),
      queueGroupEl,
      el("div", { className: "tk-progress-foot" }, cancelBtn)
    );

    this._step3Refs = {
      section,
      circ,
      ringFg,
      pctEl,
      stepsEl,
      nowTableEl,
      nowStageEl,
      workerBadgesEl,
      workerFqSig: "",
      workerChipRefs: [],
      concBadgeEl,
      metaEl,
      phaseTrackEl,
      phaseKey: "",
      phasePillEls: [],
      queueGroupEl,
      tableListKey: "",
      queueRows: [],
      lastRunningIdx: -1,
      cancelBtn,
    };

    return section;
  }

  // ==================== 第 4 步：完成回执（复用共享 Apple Pay 回执单） ====================

  _renderStep4(animate = false) {
    if (!this.execResult) return this._renderStep1(animate);
    return buildReceiptCard({
      receipt: this.execResult,
      mode: "stage",
      animate,
      aiDiagCache: this._aiDiagCache,
      onRetryFailed: (failedTables, runId) => {
        this.form.selectedTables = [...failedTables];
        this.form.tablePatterns = "";
        this.form.parentRunId = runId;
        this.planResult = null;
        this._setStep(1);
        this.render();
        this.handlePlan();
      },
      onNewJob: () => {
        this.planResult = null;
        this.execResult = null;
        this._setStep(1);
        this.render();
      },
      onOpenHistory: (runId) => this.onOpenAuditDetail?.(runId),
      onRestoreSnapshot: (snapshotId) => this.openRestoreWithSnapshot(snapshotId),
      onCleanupBackups: ({ runId, connectionId }) => {
        openBackupCleanupModal({
          connectionId: connectionId || this._targetConnection()?.connection_id || "",
          runId,
          connections: this.getConnections() || [],
          onCleaned: (res) => {
            if (this.execResult) {
              if (!(this.execResult._cleanedBackupFqs instanceof Set)) {
                this.execResult._cleanedBackupFqs = new Set();
              }
              for (const fq of [...(res.dropped_fqs || []), ...(res.already_gone_fqs || [])]) {
                const low = String(fq || "").toLowerCase();
                if (low) {
                  this.execResult._cleanedBackupFqs.add(low);
                  if (low.includes(".")) this.execResult._cleanedBackupFqs.add(low.split(".", 2)[1]);
                }
              }
              this.render();
            }
            this.onCleanupBackupsCompleted?.(res);
          },
        });
      },
    });
  }

  render() {
    if (!this.busyExec && this.step === 1) {
      const effConn = this._effectiveDialectConn();
      const targetKey = `${this.form.mode}:${effConn?.connection_id || ""}`;
      if (effConn && targetKey !== this._lastDefaultedTargetKey) {
        this._applyDialectSmartDefaults();
      }
    }

    const stepChanged = this._renderedStep !== this.step;
    if (this.step === 3 && !stepChanged && this._step3Refs?.section?.isConnected) {
      this._patchStep3Progress();
      return;
    }

    const prevTop = stepChanged ? 0 : this.root.scrollTop;
    if (this.step !== 3) {
      this._step3Refs = null;
    }

    let bodyCard;
    if (this.step === 2) bodyCard = this._renderStep2(stepChanged);
    else if (this.step === 3) bodyCard = this._renderStep3(stepChanged);
    else if (this.step === 4) bodyCard = this._renderStep4(stepChanged);
    else bodyCard = this._renderStep1(stepChanged);

    clearEl(
      this.root,
      el("div", { className: "tk-center-stage" }, this._renderStepper(), bodyCard)
    );
    this._renderedStep = this.step;
    if (this.step === 3) {
      this._patchStep3Progress();
    }
    this.root.scrollTop = prevTop;
  }
}
