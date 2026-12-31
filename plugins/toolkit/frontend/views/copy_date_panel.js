/**
 * 批量日期数据复制面板 (views/copy_date_panel.js)
 * Apple HIG 4 步聚焦切换卡片流：
 *   1. 选定范围（目标表 + 日期字段 + 视觉化日期映射，AI/模板/策略收纳至按需弹窗）
 *   2. 核对清单（3 格 KPI + 精简预检勾选清单 + 返回修改）
 *   3. 执行进度（苹果风 SVG 环形总进度 + 脉冲当前项 + 按日胶囊轨道 + 逐表队列 + 静谧中止）
 *   4. 完成回执（Apple Pay 风格清晰回执单 + SQL 存证 + 导出 + 重试失败表）
 */

import { badge, clearEl, el, svgIcon } from "/js/core/dom.js";
import { isAbortError } from "/js/core/http.js";
import { tasksApi } from "/js/core/platform_api.js";
import { Modal } from "/js/ui/modal.js";
import { createTaskId } from "/js/ui/task_activity_bar.js";
import { Toast } from "/js/ui/toast.js";
import { toolkitApi } from "../api.js";
import {
  buildReceiptCard,
  confirmAndTerminateLockConflict,
  formatCompactCount,
  formatSamplingLabel,
  statusVisualMeta,
} from "./receipt_card.js";

const SVG_NS = "http://www.w3.org/2000/svg";
const DEFAULT_CONCURRENCY = 4;
const CONCURRENCY_PRESETS = [1, 2, 4, 8];
const SAMPLE_LIMIT_PRESETS = [
  [100, "100"],
  [1000, "1千"],
  [5000, "5千"],
  [10000, "1万"],
];
const SAMPLE_PERCENT_PRESETS = [1, 5, 10, 20, 50];
const MAX_SAMPLE_LIMIT = 100000000;
const VALID_SAMPLE_MODES = new Set(["all", "limit", "percent"]);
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

function normalizeVerifyRowcount(raw) {
  const val = String(raw || "auto").trim().toLowerCase();
  if (val === "never" || val === "off") return "off";
  if (val === "always") return "always";
  return "auto";
}

function normalizeConcurrency(raw, fallback = DEFAULT_CONCURRENCY) {
  const n = Math.round(Number(raw));
  if (!Number.isFinite(n) || n < 1) return fallback;
  return Math.max(1, Math.min(16, n));
}

function normalizeSampleMode(raw) {
  const v = String(raw || "all").trim().toLowerCase();
  return VALID_SAMPLE_MODES.has(v) ? v : "all";
}

function validateSamplingOptions(opts) {
  const mode = normalizeSampleMode(opts?.sample_mode);
  if (mode === "all") return { valid: true, mode, limit: 0, percent: 10, error: "" };
  const rawLim = opts?.sample_limit;
  const limEmpty = rawLim === "" || rawLim === null || rawLim === undefined;
  const limNum = limEmpty ? 0 : Number(rawLim);
  if (mode === "limit") {
    if (!Number.isFinite(limNum) || !Number.isInteger(limNum) || limNum < 1 || limNum > MAX_SAMPLE_LIMIT) {
      return { valid: false, mode, limit: 0, percent: 10, error: "请填写 1 ~ 1亿 之间的正整数行数上限" };
    }
    return { valid: true, mode, limit: limNum, percent: 100, error: "" };
  }
  const rawPct = opts?.sample_percent;
  const pctNum = rawPct === "" || rawPct === null || rawPct === undefined ? NaN : Number(rawPct);
  if (!Number.isFinite(pctNum) || pctNum < 0.01 || pctNum > 100) {
    return { valid: false, mode, limit: 0, percent: 10, error: "请填写 0.01 ~ 100 之间的抽样比例" };
  }
  if (!limEmpty && (!Number.isFinite(limNum) || !Number.isInteger(limNum) || limNum < 0 || limNum > MAX_SAMPLE_LIMIT)) {
    return { valid: false, mode, limit: 0, percent: pctNum, error: "封顶行数须为正整数或留空" };
  }
  return { valid: true, mode, limit: limEmpty ? 0 : Math.max(0, limNum), percent: Math.round(pctNum * 10000) / 10000, error: "" };
}

function shortTableName(fq) {
  const s = String(fq || "").trim();
  const dotIdx = s.lastIndexOf(".");
  return dotIdx >= 0 && dotIdx < s.length - 1 ? s.slice(dotIdx + 1) : s;
}

function compactDayLabel(raw) {
  const s = String(raw || "").trim();
  if (s.length >= 10 && /^\d{4}-\d{2}-\d{2}/.test(s)) return s.slice(5, 10);
  return s;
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

function defaultDateIso(offsetDays = 0) {
  const d = new Date();
  d.setDate(d.getDate() + offsetDays);
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function shiftIsoDate(isoStr, offsetDays) {
  const dt = parseIsoDayStrict(isoStr);
  if (!dt) return defaultDateIso(offsetDays);
  const next = new Date(dt.getTime() + offsetDays * 86400000);
  return next.toISOString().slice(0, 10);
}

function parseIsoDayStrict(raw) {
  const s = String(raw || "").trim();
  const m1 = s.match(/^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$/);
  const m2 = s.match(/^(\d{4})(\d{2})(\d{2})$/);
  const m = m1 || m2;
  if (!m) return null;
  const y = Number(m[1]);
  const mo = Number(m[2]);
  const d = Number(m[3]);
  const dt = new Date(Date.UTC(y, mo - 1, d));
  if (
    dt.getUTCFullYear() !== y ||
    dt.getUTCMonth() + 1 !== mo ||
    dt.getUTCDate() !== d
  ) {
    return null;
  }
  return dt;
}

function estimateTargetSummary(srcRaw, tgtRaw, maxDays = 90, skipSource = true) {
  const srcDt = parseIsoDayStrict(srcRaw);
  const cap = Math.max(1, Math.min(3660, Number(maxDays) || 90));
  const tokens = String(tgtRaw || "")
    .split(/[,，;\n]+/)
    .map((x) => x.trim())
    .filter(Boolean);
  if (!tokens.length) {
    return { valid: false, days: 0, effDays: 0, overlap: false, dateList: [], text: "待填日期" };
  }
  const daySet = new Set();
  for (const tok of tokens) {
    const parts = tok.split(/\s*(?:~|\.\.|至|到)\s*/);
    if (parts.length === 1) {
      const d = parseIsoDayStrict(parts[0]);
      if (!d) return { valid: false, days: 0, effDays: 0, overlap: false, dateList: [], text: "日期无效" };
      daySet.add(d.getTime());
    } else if (parts.length === 2) {
      let d1 = parseIsoDayStrict(parts[0]);
      let d2 = parseIsoDayStrict(parts[1]);
      if (!d1 || !d2) return { valid: false, days: 0, effDays: 0, overlap: false, dateList: [], text: "区间无效" };
      if (d1.getTime() > d2.getTime()) {
        const tmp = d1;
        d1 = d2;
        d2 = tmp;
      }
      const span = Math.round((d2.getTime() - d1.getTime()) / 86400000) + 1;
      if (span > cap) {
        return { valid: false, days: span, effDays: 0, overlap: false, dateList: [], text: `超上限 (${span}/${cap})` };
      }
      for (let i = 0; i < span; i += 1) {
        daySet.add(d1.getTime() + i * 86400000);
      }
    } else {
      return { valid: false, days: 0, effDays: 0, overlap: false, dateList: [], text: "语法无效" };
    }
  }
  if (daySet.size > cap) {
    return { valid: false, days: daySet.size, effDays: 0, overlap: false, dateList: [], text: `超上限 (${daySet.size}/${cap})` };
  }
  const sorted = Array.from(daySet)
    .sort((a, b) => a - b)
    .map((ms) => new Date(ms).toISOString().slice(0, 10));
  const srcIso = srcDt ? srcDt.toISOString().slice(0, 10) : "";
  const overlap = Boolean(srcIso && sorted.includes(srcIso));
  const effDays = overlap && skipSource ? sorted.filter((d) => d !== srcIso).length : sorted.length;
  const text = overlap && skipSource ? `净 ${effDays} 天 · 跳过源日` : `共 ${sorted.length} 天`;
  return { valid: true, days: sorted.length, effDays, overlap, dateList: sorted, text };
}

function defaultOptions() {
  return {
    concurrency: DEFAULT_CONCURRENCY,
    sample_mode: "all",
    sample_limit: 0,
    sample_percent: 10,
    date_format_override: "auto",
    skip_source_date: true,
    skip_empty_source: true,
    allow_partition_ops: true,
    split_partition_mode: "auto_maxvalue_and_gap",
    update_global_index: true,
    inceptor_write_mode: "auto",
    inceptor_txn_type: "",
    commit_mode: "auto",
    verify_rowcount: "auto",
    retry_transient: true,
    max_retries: 2,
    escape_underscore_in_patterns: true,
    max_days: 90,
    timeout_sec: 120,
    continue_on_error: true,
  };
}

export class CopyDatePanel {
  constructor({
    getConnections,
    getActiveConnectionId,
    onSelectConnection,
    onSyncTreeSelection,
    getPresets,
    onPresetsChanged,
    onRunCompleted,
    onOpenAuditDetail,
    onStepChanged = null,
    activityBar,
  }) {
    this.getConnections = getConnections;
    this.getActiveConnectionId = getActiveConnectionId;
    this.onSelectConnection = onSelectConnection;
    this.onSyncTreeSelection = onSyncTreeSelection;
    this.getPresets = getPresets;
    this.onPresetsChanged = onPresetsChanged;
    this.onRunCompleted = onRunCompleted;
    this.onOpenAuditDetail = onOpenAuditDetail;
    this.onStepChanged = onStepChanged;
    this.activityBar = activityBar;

    this.root = el("div", { className: "tk-canvas-scroll" });
    this.step = 1; // 1: scope | 2: preflight | 3: progress | 4: receipt
    this._renderedStep = 0;
    this._step3Refs = null;

    const defSrc = defaultDateIso(-1);
    const defTgt = defaultDateIso(0);
    this.form = {
      selectedTables: [],
      tablePatterns: "",
      dateColumn: "",
      sourceDate: defSrc,
      targetMode: "range", // "range" | "multi"
      targetStart: defTgt,
      targetEnd: defTgt,
      targetDateRaw: defTgt,
      options: defaultOptions(),
    };

    this.suggestedColumns = [];
    this.planResult = null;
    this.excludedInPlan = new Set();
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
    this._suggestTimer = null;
    this._suggestHost = null;
    this._aiDiagCache = new Map();
    this._userTouchedOptions = new Set();
    this._lastDefaultedConnId = "";
    this._lastSampleLimit = 1000;
    this._lastPercentCap = 0;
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
    clearTimeout(this._suggestTimer);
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

  _activeConnection() {
    const cid = this.getActiveConnectionId();
    return (this.getConnections() || []).find((c) => c.connection_id === cid) || null;
  }

  _isInceptorConn(conn) {
    return isInceptorConnection(conn);
  }

  _applyDialectSmartDefaults(conn) {
    if (!conn) return;
    const isInc = this._isInceptorConn(conn);
    if (!this._userTouchedOptions.has("concurrency")) {
      this.form.options.concurrency = isInc ? 2 : DEFAULT_CONCURRENCY;
    }
    if (!this._userTouchedOptions.has("timeout_sec")) {
      this.form.options.timeout_sec = isInc ? 600 : 120;
    }
  }

  _effectiveTargetDateExpr() {
    if (this.form.targetMode === "multi") {
      return String(this.form.targetDateRaw || "").trim();
    }
    const s = String(this.form.targetStart || "").trim();
    const e = String(this.form.targetEnd || "").trim();
    if (s && e && s !== e) return `${s} ~ ${e}`;
    return s || e;
  }

  _syncRangeFromRaw(rawExpr) {
    const raw = String(rawExpr || "").trim();
    this.form.targetDateRaw = raw;
    if (!raw) return;
    if (/[,，;\n]/.test(raw)) {
      this.form.targetMode = "multi";
      return;
    }
    const parts = raw.split(/\s*(?:~|\.\.|至|到)\s*/);
    if (parts.length === 1 && parseIsoDayStrict(parts[0])) {
      const iso = parseIsoDayStrict(parts[0]).toISOString().slice(0, 10);
      this.form.targetMode = "range";
      this.form.targetStart = iso;
      this.form.targetEnd = iso;
    } else if (parts.length === 2 && parseIsoDayStrict(parts[0]) && parseIsoDayStrict(parts[1])) {
      const i1 = parseIsoDayStrict(parts[0]).toISOString().slice(0, 10);
      const i2 = parseIsoDayStrict(parts[1]).toISOString().slice(0, 10);
      this.form.targetMode = "range";
      this.form.targetStart = i1 <= i2 ? i1 : i2;
      this.form.targetEnd = i1 <= i2 ? i2 : i1;
    } else {
      this.form.targetMode = "multi";
    }
  }

  _hasCustomStrategy() {
    const conn = this._activeConnection();
    const isInc = this._isInceptorConn(conn);
    const def = {
      ...defaultOptions(),
      timeout_sec: isInc ? 600 : 120,
    };
    const cur = this.form.options;
    return Object.keys(def).some((k) => {
      if (k === "concurrency" || k === "sample_mode" || k === "sample_limit" || k === "sample_percent") return false;
      if (isInc && (k === "split_partition_mode" || k === "update_global_index" || k === "commit_mode")) {
        return false;
      }
      if (!isInc && (k === "inceptor_write_mode" || k === "inceptor_txn_type")) {
        return false;
      }
      return cur[k] !== def[k];
    });
  }

  handleConnectionChanged(connId, treeTables = []) {
    if (this.busyExec) return;
    this.form.selectedTables = Array.isArray(treeTables) ? [...treeTables] : [];
    this.suggestedColumns = [];
    this.planResult = null;
    this.excludedInPlan.clear();
    const conn =
      (this.getConnections() || []).find((c) => c.connection_id === (connId || this.getActiveConnectionId())) || null;
    if (conn) {
      this._lastDefaultedConnId = conn.connection_id;
      this._applyDialectSmartDefaults(conn);
    }
    if (this.step === 2) this._setStep(1);
    this.render();
    this._scheduleSuggestColumns();
  }

  setSelectedTablesFromTree(tables) {
    if (this.busyExec) return;
    this.form.selectedTables = Array.isArray(tables) ? [...tables] : [];
    if (this.step === 2) {
      this.planResult = null;
      this.excludedInPlan.clear();
      this._setStep(1);
    }
    this.render();
    this._scheduleSuggestColumns();
  }

  applyPrefillFromRun(run, { retryFailedOnly = false, failedTables = [] } = {}) {
    if (!run || this.busyExec) return;
    const p = run.params || {};
    const connId = run.connection_id || this.getActiveConnectionId();
    if (connId && connId !== this.getActiveConnectionId()) {
      this.onSelectConnection(connId, { syncTablesFromTree: false });
    }
    if (retryFailedOnly && failedTables.length) {
      this.form.selectedTables = [...failedTables];
      this.form.tablePatterns = "";
    } else {
      this.form.selectedTables = Array.isArray(p.selected_tables) ? [...p.selected_tables] : [];
      this.form.tablePatterns = String(p.table_patterns || "");
    }
    this.form.dateColumn = String(p.date_column || this.form.dateColumn || "");
    if (p.source_date) {
      const sd = parseIsoDayStrict(p.source_date);
      this.form.sourceDate = sd ? sd.toISOString().slice(0, 10) : String(p.source_date);
    }
    if (p.target_date) {
      this._syncRangeFromRaw(p.target_date);
    }
    if (run.options && typeof run.options === "object") {
      this.form.options = { ...defaultOptions(), ...run.options };
      this.form.options.concurrency = normalizeConcurrency(this.form.options.concurrency, DEFAULT_CONCURRENCY);
      this.form.options.verify_rowcount = normalizeVerifyRowcount(this.form.options.verify_rowcount);
      this.form.options.sample_mode = normalizeSampleMode(this.form.options.sample_mode);
      if (this.form.options.sample_mode === "limit" && Number(this.form.options.sample_limit) >= 1) {
        this._lastSampleLimit = Math.round(Number(this.form.options.sample_limit));
      } else if (this.form.options.sample_mode === "percent") {
        this._lastPercentCap = Math.max(0, Math.round(Number(this.form.options.sample_limit) || 0));
      }
      for (const k of ["concurrency", "timeout_sec", "verify_rowcount", "retry_transient"]) {
        if (k in run.options) this._userTouchedOptions.add(k);
      }
    }
    if (connId) {
      this._lastDefaultedConnId = connId;
    }
    this.planResult = null;
    this.excludedInPlan.clear();
    this._setStep(1);
    if (connId) {
      this.onSyncTreeSelection(connId, this.form.selectedTables);
    }
    this.render();
    Toast.info(
      retryFailedOnly
        ? `已载入 ${failedTables.length} 张失败表参数`
        : `已载入批次 ${run.run_id} 参数`
    );
  }

  _scheduleSuggestColumns() {
    clearTimeout(this._suggestTimer);
    const connId = this.getActiveConnectionId();
    if (!connId || !this.form.selectedTables.length) {
      this.suggestedColumns = [];
      this._syncSuggestChipsDom();
      return;
    }
    this._suggestTimer = setTimeout(async () => {
      try {
        const res = await toolkitApi.suggestDateColumns(connId, this.form.selectedTables);
        this.suggestedColumns = (res.suggestions || [])
          .map((s) => ({
            name: String(s.column_name || s.name || "").trim(),
            raw_type: String(s.data_type || s.raw_type || "").trim(),
            is_partition_key: Boolean(s.is_partition_key),
          }))
          .filter((s) => Boolean(s.name));
        if (!this.form.dateColumn && this.suggestedColumns.length) {
          this.form.dateColumn = this.suggestedColumns[0].name;
          const colInput = this.root.querySelector("#tkDateColInput");
          if (colInput && document.activeElement !== colInput) {
            colInput.value = this.form.dateColumn;
          }
          this._syncStep1CtaDom();
        }
        this._syncSuggestChipsDom();
      } catch (_err) {
        // 离线或元数据未就绪时静默忽略
      }
    }, 220);
  }

  _syncSuggestChipsDom() {
    if (!this._suggestHost || !this._suggestHost.isConnected) return;
    const chips = this.suggestedColumns.slice(0, 4).map((s) => {
      const tipDetail = [s.raw_type || "", s.is_partition_key ? "分区键" : ""].filter(Boolean).join(" · ");
      return el("button", {
        type: "button",
        className: `tk-col-chip ${this.form.dateColumn === s.name ? "is-active" : ""}`.trim(),
        title: tipDetail ? `${s.name} (${tipDetail})` : s.name,
        text: s.name,
        onClick: () => {
          this.form.dateColumn = s.name;
          const colInput = this.root.querySelector("#tkDateColInput");
          if (colInput) colInput.value = s.name;
          this._syncSuggestChipsDom();
          this._syncStep1CtaDom();
        },
      });
    });
    clearEl(this._suggestHost, chips);
  }

  _syncStep1CtaDom() {
    const nextBtn = this.root.querySelector("#tkGoPreflightBtn");
    if (!nextBtn) return;
    const connId = this.getActiveConnectionId();
    const tgtExpr = this._effectiveTargetDateExpr();
    const sum = estimateTargetSummary(
      this.form.sourceDate,
      tgtExpr,
      this.form.options.max_days,
      this.form.options.skip_source_date
    );
    const sampleCheck = validateSamplingOptions(this.form.options);
    const hasTarget = this.form.selectedTables.length > 0 || Boolean(this.form.tablePatterns.trim());
    nextBtn.disabled =
      this.busyPlan ||
      !connId ||
      !hasTarget ||
      !this.form.dateColumn.trim() ||
      !parseIsoDayStrict(this.form.sourceDate) ||
      !sum.valid ||
      !sampleCheck.valid;
    nextBtn.textContent = this.busyPlan ? "预检中…" : "下一步：预检 →";
    const footEl = this.root.querySelector("#tkStep1DialectFoot");
    if (footEl) {
      footEl.textContent = this._formatStep1FooterText();
    }
  }

  _formatStep1FooterText() {
    const conn = this._activeConnection();
    const dialect = conn?.dialect || {};
    if (!conn) return "请先在右上角选择数据源";
    const defaultCommitMode = dialect.capabilities?.default_commit_mode || dialect.default_commit_mode;
    const isPerDayCommit =
      this._isInceptorConn(conn) ||
      (this.form.options.commit_mode === "auto" ? defaultCommitMode : this.form.options.commit_mode) === "per_day";
    const sampleLbl = formatSamplingLabel(this.form.options);
    return `${dialect.display_name || conn.db_type} · ${isPerDayCommit ? "按天提交" : "单表原子回滚"}${
      sampleLbl ? ` · ${sampleLbl}` : ""
    }`;
  }

  _buildPayload({ overrideTables = null, parentRunId = "" } = {}) {
    const connId = this.getActiveConnectionId();
    const hasOverride = Array.isArray(overrideTables);
    const sampleCheck = validateSamplingOptions(this.form.options);
    return {
      connection_id: connId,
      selected_tables: hasOverride ? [...overrideTables] : [...this.form.selectedTables],
      table_patterns: hasOverride ? "" : this.form.tablePatterns.trim(),
      date_column: this.form.dateColumn.trim(),
      source_date: this.form.sourceDate.trim(),
      target_date: this._effectiveTargetDateExpr(),
      exclude_tables: hasOverride ? [] : Array.from(this.excludedInPlan),
      parent_run_id: parentRunId,
      options: {
        ...this.form.options,
        concurrency: normalizeConcurrency(this.form.options.concurrency, DEFAULT_CONCURRENCY),
        verify_rowcount: normalizeVerifyRowcount(this.form.options.verify_rowcount),
        retry_transient: Boolean(this.form.options.retry_transient ?? true),
        max_retries: Math.max(0, Math.min(5, Math.round(Number(this.form.options.max_retries ?? 2) || 0))),
        sample_mode: sampleCheck.mode,
        sample_limit: sampleCheck.mode === "all" ? 0 : sampleCheck.limit,
        sample_percent: sampleCheck.mode === "percent" ? sampleCheck.percent : 10,
      },
    };
  }

  async handlePlan() {
    const connId = this.getActiveConnectionId();
    if (!connId) {
      Toast.warn("请先选择数据源");
      return;
    }
    if (!this.form.selectedTables.length && !this.form.tablePatterns.trim()) {
      Toast.warn("请先在左侧勾选表或输入通配规则");
      return;
    }
    if (!this.form.dateColumn.trim()) {
      Toast.warn("请填写日期字段");
      return;
    }
    const tgtExpr = this._effectiveTargetDateExpr();
    const sum = estimateTargetSummary(
      this.form.sourceDate,
      tgtExpr,
      this.form.options.max_days,
      this.form.options.skip_source_date
    );
    if (!sum.valid) {
      Toast.warn(`目标日期无效：${sum.text}`);
      return;
    }
    const sampleCheck = validateSamplingOptions(this.form.options);
    if (!sampleCheck.valid) {
      Toast.warn(sampleCheck.error || "抽样规则配置无效");
      return;
    }

    this.busyPlan = true;
    this._syncStep1CtaDom();
    try {
      const payload = this._buildPayload();
      const res = await this.activityBar.track(
        "预检评估",
        (taskOpts) => toolkitApi.planCopyDate(payload, taskOpts),
        { prefix: "copy_plan" }
      );
      this.planResult = res;
      this.excludedInPlan.clear();
      for (const row of res.tables || []) {
        if (row.status === "BLOCKED") {
          this.excludedInPlan.add(row.fq_name);
        }
      }
      this._setStep(2);
    } catch (err) {
      if (!isAbortError(err)) {
        Toast.error(err.message || "预检评估失败");
      }
    } finally {
      this.busyPlan = false;
      if (this.step === 2) {
        this.render();
      } else {
        this._syncStep1CtaDom();
      }
    }
  }

  async handleExecute({ overrideTables = null, parentRunId = "", skipConfirm = false } = {}) {
    if (this.busyExec || this.busyPlan) return;
    const connId = this.getActiveConnectionId();
    if (!connId) {
      Toast.warn("请先选择数据源");
      return;
    }
    const conn = (this.getConnections() || []).find((c) => c.connection_id === connId);
    const tgtExpr = this._effectiveTargetDateExpr();
    const sum = estimateTargetSummary(
      this.form.sourceDate,
      tgtExpr,
      this.form.options.max_days,
      this.form.options.skip_source_date
    );
    if (!sum.valid) {
      Toast.warn(`目标日期无效：${sum.text}`);
      return;
    }
    const sampleCheck = validateSamplingOptions(this.form.options);
    if (!sampleCheck.valid) {
      Toast.warn(sampleCheck.error || "抽样规则配置无效");
      return;
    }

    const planRows = this.planResult?.tables || [];
    const selectedPlanRows = Array.isArray(overrideTables)
      ? overrideTables.map((fq) => ({ fq_name: fq, status: "READY" }))
      : planRows.filter((t) => t.status !== "BLOCKED" && !this.excludedInPlan.has(t.fq_name));

    if (!selectedPlanRows.length && !Array.isArray(overrideTables)) {
      Toast.warn("请至少保留一张可执行表");
      return;
    }

    const tblCount = selectedPlanRows.length;
    const reqConc = normalizeConcurrency(this.form.options.concurrency, DEFAULT_CONCURRENCY);
    const isSqlite = String(conn?.db_type || "").toUpperCase() === "SQLITE";
    const initConc = isSqlite || tblCount <= 1 ? 1 : Math.min(reqConc, tblCount);
    const initNote =
      this.planResult?.concurrency_note ||
      (isSqlite && reqConc > 1 ? "SQLite 单文件写入仅支持单线程，已自动降级为 1 线程" : "");
    const sampleLabel = formatSamplingLabel(this.form.options);
    if (!skipConfirm) {
      const confirmed = await Modal.confirm({
        title: parentRunId ? "重试失败表" : "开始批量日期复制",
        message: `将在「${conn?.name || connId}」对 ${tblCount} 张表执行 ${this.form.sourceDate} → ${tgtExpr}（${sum.text}${
          sampleLabel ? ` · ${sampleLabel}` : ""
        }${initConc > 1 ? ` · ${initConc} 线程并行` : ""}），全程写入不可变审计回执。`,
        confirmText: "开始复制",
        cancelText: "取消",
        danger: true,
      });
      if (!confirmed) return;
    }

    const taskId = createTaskId("copy_exec");
    const isInceptor = this._isInceptorConn(conn);
    const supportsDmlRollback =
      !isInceptor && conn?.dialect?.capabilities?.supports_dml_rollback !== false;
    this._activeTaskId = taskId;
    this.activeRunId = "";
    this._activeAbortCtrl = new AbortController();
    this._teardownAbortedTaskId = "";
    this._execContext = {
      taskId,
      connName: conn?.name || connId,
      tgtExpr,
      daysCount: sum.days,
      isInceptor,
      supportsDmlRollback,
      overrideTables,
      parentRunId,
    };
    this.busyExec = true;
    this._attachPageHideGuard();

    let lockConflictErr = null;
    let asyncStarted = false;
    let settledInHelper = false;
    try {
      const fqNames = selectedPlanRows.map((r) => r.fq_name);
      const initialActiveCount = Math.max(1, Math.min(initConc, fqNames.length));
      this.liveProgress = {
        task_id: taskId,
        run_id: "",
        connection_name: conn?.name || connId,
        status: "RUNNING",
        percent: 6,
        total_steps: Math.max(1, fqNames.length * Math.max(1, sum.dateList.length)),
        done_steps: 0,
        days: sum.dateList,
        requested_concurrency: reqConc,
        concurrency: initConc,
        concurrency_note: initNote,
        active_workers: initialActiveCount,
        active_tables: fqNames.slice(0, initialActiveCount),
        active_table_idx: 0,
        active_table: fqNames[0] || "",
        active_day: sum.dateList[0] || "",
        active_day_idx: 0,
        active_stage: "准备写入会话",
        started_at_ms: Date.now(),
        elapsed_ms: 0,
        cancelling: false,
        is_inceptor: isInceptor,
        supports_dml_rollback: supportsDmlRollback,
        poll_net_status: "",
        tables: fqNames.map((fq, idx) => ({
          fq_name: fq,
          status: idx < initialActiveCount ? "RUNNING" : "PENDING",
          days_done: 0,
          total_days: sum.dateList.length,
          current_day: "",
          stage: idx < initialActiveCount ? "准备中" : "",
          inserted_rows: 0,
          duration_ms: 0,
        })),
      };

      this._setStep(3);
      this.render();

      const payload = this._buildPayload({ overrideTables, parentRunId });
      const res = await toolkitApi.executeCopyDate(payload, {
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
        Toast.info("已发送中止请求");
        this._setStep(1);
        this.onRunCompleted?.();
      } else if (err?.data?.code === "TABLE_LOCK_CONFLICT") {
        lockConflictErr = err;
        this._setStep(this.planResult ? 2 : 1);
      } else if (err?.data?.run_id) {
        settledInHelper = true;
        await this._handleExecutionSettled(err.data, err.message || "执行失败，已记录审计回执", taskId);
        return;
      } else {
        Toast.error(err.message || "执行失败");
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
        return this.handleExecute({ overrideTables, parentRunId, skipConfirm: true });
      }
    }
  }

  async _handleExecutionSettled(res, errMsg = "", taskId = "") {
    if (taskId && this._activeTaskId && this._activeTaskId !== taskId) return;
    this._stopProgressPolling();
    this._detachPageHideGuard();
    const execCtx = this._execContext || {};
    const fallbackRunId = String(res?.run_id || this.activeRunId || this.liveProgress?.run_id || "").trim();

    this.busyExec = false;
    this._activeTaskId = "";
    this.activeRunId = "";
    this._activeAbortCtrl = null;
    this._teardownAbortedTaskId = "";
    this._execContext = null;

    const connName = execCtx.connName || this.liveProgress?.connection_name || this.getActiveConnectionId();
    const tgtExpr = execCtx.tgtExpr || this._effectiveTargetDateExpr();
    const daysCount = Number(execCtx.daysCount || (this.liveProgress?.days || []).length || 0);

    let finalRes = res;
    if (!finalRes && fallbackRunId) {
      try {
        const detail = await toolkitApi.getAuditRun(fallbackRunId);
        if (detail?.run) {
          const run = detail.run;
          finalRes = {
            ok: run.status !== "FAILED",
            run_id: run.run_id,
            status: run.status,
            error: run.error_message || errMsg || "",
            report_text: run.report_text || "",
            audit_digest: run.audit_digest || "",
            digest_valid: detail.digest_valid,
            summary: {
              matched_tables: Number(run.matched_tables || 0),
              succeeded_tables: Number(run.succeeded_tables || 0),
              failed_tables: Number(run.failed_tables || 0),
              skipped_tables: Number(run.skipped_tables || 0),
              total_deleted_rows: Number(run.total_deleted_rows || 0),
              total_inserted_rows: Number(run.total_inserted_rows || 0),
              total_truncated_partitions: Number(run.total_truncated_partitions || 0),
              total_added_partitions: Number(run.total_added_partitions || 0),
              total_split_partitions: Number(run.total_split_partitions || 0),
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
      this.execResult = this._enrichExecResult(finalRes, connName, tgtExpr, daysCount);
      this._setStep(4);
      this.onRunCompleted?.(this.execResult);
      if (finalRes.status === "SUCCESS") {
        Toast.success("批量日期复制已完成");
      } else if (finalRes.status === "PARTIAL") {
        Toast.warn(finalRes.warning || "部分表执行失败，可一键重试");
      } else if (finalRes.status === "CANCELLED") {
        Toast.info("任务已中止");
      } else {
        Toast.error(errMsg || finalRes.error || finalRes.message || "执行失败");
      }
    } else {
      Toast.error(errMsg || "执行失败");
      this._setStep(this.planResult ? 2 : 1);
    }
    this.render();
  }

  _enrichExecResult(res, connName, tgtExpr, daysCount) {
    return {
      ...res,
      connection_name: connName,
      days_count: daysCount,
      days_label: `${daysCount} 天`,
      date_flow_label: `${this.form.sourceDate} → ${tgtExpr}`,
      options: res.options || { ...this.form.options },
    };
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
        const res = await toolkitApi.getCopyDateProgress(taskId, this.activeRunId);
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
          const prevDone = Number(this.liveProgress.done_steps || 0);
          const nextDoneRaw = res.progress.done_steps;
          const effDone =
            nextDoneRaw !== undefined && nextDoneRaw !== null && Number.isFinite(Number(nextDoneRaw))
              ? nextStatus === "RUNNING"
                ? Math.max(prevDone, Number(nextDoneRaw))
                : Number(nextDoneRaw)
              : prevDone;
          if (res.progress.run_id && !this.activeRunId) {
            this.activeRunId = String(res.progress.run_id);
          }
          this.liveProgress = {
            ...this.liveProgress,
            ...res.progress,
            percent: effPct,
            done_steps: effDone,
            started_at_ms: this.liveProgress.started_at_ms,
            elapsed_ms: Math.max(0, Date.now() - this.liveProgress.started_at_ms),
            cancelling: this.liveProgress.cancelling,
            is_inceptor: this.liveProgress.is_inceptor,
            supports_dml_rollback: this.liveProgress.supports_dml_rollback,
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
        this._syncElapsedTextDom();
      }
    }, 500);
  }

  _syncElapsedTextDom() {
    const elMeta = this._step3Refs?.metaEl || this.root.querySelector("#tkProgressMetaLine");
    if (!elMeta || !this.liveProgress) return;
    elMeta.textContent = this._formatProgressMetaLine(this.liveProgress);
  }

  _resolveActiveTables(p) {
    const tables = p?.tables || [];
    if (Array.isArray(p?.active_tables)) {
      return p.active_tables.filter(Boolean);
    }
    return tables
      .filter((t) => String(t.status || "").toUpperCase() === "RUNNING")
      .map((t) => t.fq_name)
      .filter(Boolean);
  }

  _formatProgressMetaLine(p) {
    const elapsedSec = Math.max(0.1, Number(p.elapsed_ms || 0) / 1000);
    const pct = Number(p.percent || 0);
    const etaStr =
      pct >= 12 && pct < 100
        ? ` · 预计剩余 ~${Math.max(1, Math.round((elapsedSec / pct) * (100 - pct)))}s`
        : "";
    const activeTables = this._resolveActiveTables(p);
    const stageRaw = String(p.active_stage || "").trim();
    const showStage =
      stageRaw &&
      stageRaw !== "按日复制" &&
      stageRaw !== "准备写入会话" &&
      stageRaw !== "初始化";
    const stageStr = showStage ? `${stageRaw} · ` : "";
    const dayStr = activeTables.length <= 1 && p.active_day ? `当前日期 ${p.active_day} · ` : "";
    const netStr = p.poll_net_status ? ` · ${p.poll_net_status}` : "";
    return `${stageStr}${dayStr}已耗时 ${elapsedSec.toFixed(1)}s${etaStr}${netStr}`;
  }

  async _handleCancelExecution() {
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
      Toast.info(isInc ? "正在安全中止当前任务…" : "正在安全中止并回滚当前表…");
    } else {
      this._activeAbortCtrl?.abort();
    }
  }

  // ==================== 按需 Apple Sheet 弹窗 ====================

  _openAiAssistModal() {
    const connId = this.getActiveConnectionId();
    const promptInput = el("textarea", {
      className: "mac-input tk-textarea",
      rows: "3",
      placeholder: "例如：把 rdam.fact_% 从昨天补数到 2026-12-01 ~ 2026-12-05，日期列 biz_dt",
    });
    const statusBox = el("div", { className: "tk-muted-line", text: "解析结果仅回填表单，不直接写库。" });
    let busy = false;

    const applyBtn = el("button", {
      type: "button",
      className: "mac-btn mac-btn-primary",
      text: "解析并回填",
      onClick: async () => {
        const text = promptInput.value.trim();
        if (!text || busy) {
          if (!text) Toast.warn("请输入自然语言需求");
          return;
        }
        busy = true;
        applyBtn.disabled = true;
        statusBox.textContent = "正在解析参数…";
        try {
          const res = await toolkitApi.aiAssistParams(text, connId);
          const s = res.suggestion || {};
          if (s.table_patterns) this.form.tablePatterns = s.table_patterns;
          if (s.date_column) this.form.dateColumn = s.date_column;
          if (s.source_date) {
            const sd = parseIsoDayStrict(s.source_date);
            this.form.sourceDate = sd ? sd.toISOString().slice(0, 10) : s.source_date;
          }
          if (s.target_date) this._syncRangeFromRaw(s.target_date);
          if (s.split_partition_mode) this.form.options.split_partition_mode = s.split_partition_mode;
          if (s.inceptor_write_mode) this.form.options.inceptor_write_mode = s.inceptor_write_mode;
          if (s.sample_mode && VALID_SAMPLE_MODES.has(String(s.sample_mode).toLowerCase())) {
            this.form.options.sample_mode = normalizeSampleMode(s.sample_mode);
            if (s.sample_limit !== undefined && s.sample_limit !== null) {
              const lim = Math.max(0, Math.round(Number(s.sample_limit) || 0));
              this.form.options.sample_limit = lim;
              if (this.form.options.sample_mode === "limit" && lim >= 1) this._lastSampleLimit = lim;
              if (this.form.options.sample_mode === "percent") this._lastPercentCap = lim;
            }
            if (s.sample_percent !== undefined && s.sample_percent !== null) {
              const pct = Number(s.sample_percent);
              if (Number.isFinite(pct) && pct >= 0.01 && pct <= 100) {
                this.form.options.sample_percent = pct;
              }
            }
          }
          Modal.close("apply");
          this.render();
          Toast.success(res.source === "llm" ? `已由 ${res.model} 回填参数` : "已由规则回填参数");
        } catch (err) {
          statusBox.textContent = err.message || "解析失败";
          Toast.error(err.message || "AI 填参失败");
        } finally {
          busy = false;
          applyBtn.disabled = false;
        }
      },
    });

    Modal.open({
      title: "✦ AI 自然语言填参",
      width: "min(500px, 92vw)",
      body: el("div", { className: "tk-sheet-stack" }, promptInput, statusBox),
      footer: [
        el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close("cancel") }),
        applyBtn,
      ],
    });
  }

  _openPresetsModal() {
    const bodyEl = el("div", { className: "tk-sheet-stack" });

    const renderBody = () => {
      const presets = (this.getPresets() || []).filter((p) => p.tool_id === "copy_date");
      const nameInput = el("input", {
        className: "mac-input",
        style: { flex: "1", minWidth: "160px" },
        placeholder: "新模板名称…",
      });

      const saveRow = el(
        "div",
        { className: "tk-row" },
        nameInput,
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: "保存当前参数",
          onClick: async () => {
            const name = nameInput.value.trim();
            if (!name) {
              Toast.warn("请输入模板名称");
              return;
            }
            try {
              await toolkitApi.savePreset({
                tool_id: "copy_date",
                name,
                connection_id: this.getActiveConnectionId(),
                config: {
                  selected_tables: this.form.selectedTables,
                  table_patterns: this.form.tablePatterns,
                  date_column: this.form.dateColumn,
                  source_date: this.form.sourceDate,
                  target_date: this._effectiveTargetDateExpr(),
                  options: {
                    ...this.form.options,
                    concurrency: normalizeConcurrency(this.form.options.concurrency, DEFAULT_CONCURRENCY),
                  },
                },
              });
              Toast.success(`已保存模板「${name}」`);
              await this.onPresetsChanged?.();
              renderBody();
            } catch (err) {
              Toast.error(err.message || "保存模板失败");
            }
          },
        })
      );

      const listEl = presets.length
        ? el(
            "div",
            { className: "tk-inset-group" },
            presets.map((p) => {
              const cfg = p.config || {};
              const sampleTag = formatSamplingLabel(cfg.options);
              const metaTxt = [
                `${(cfg.selected_tables || []).length} 表`,
                cfg.date_column || "",
                sampleTag,
              ]
                .filter(Boolean)
                .join(" · ");
              return el(
                "div",
                { className: "tk-inset-row tk-row-between" },
                el(
                  "div",
                  { className: "tk-receipt-row-meta" },
                  el("div", { className: "tk-receipt-tbl", text: p.name }),
                  el("div", { className: "tk-muted-line", text: metaTxt })
                ),
                el(
                  "div",
                  { className: "tk-row" },
                  el("button", {
                    type: "button",
                    className: "mac-btn btn-xs mac-btn-primary",
                    text: "应用",
                    onClick: () => {
                      if (p.connection_id && p.connection_id !== this.getActiveConnectionId()) {
                        this.onSelectConnection(p.connection_id, { syncTablesFromTree: false });
                      }
                      this.form.selectedTables = Array.isArray(cfg.selected_tables) ? [...cfg.selected_tables] : [];
                      this.form.tablePatterns = String(cfg.table_patterns || "");
                      this.form.dateColumn = String(cfg.date_column || "");
                      if (cfg.source_date) {
                        const sd = parseIsoDayStrict(cfg.source_date);
                        this.form.sourceDate = sd ? sd.toISOString().slice(0, 10) : String(cfg.source_date);
                      }
                      if (cfg.target_date) this._syncRangeFromRaw(cfg.target_date);
                      if (cfg.options) {
                        this.form.options = { ...defaultOptions(), ...cfg.options };
                        this.form.options.concurrency = normalizeConcurrency(
                          this.form.options.concurrency,
                          DEFAULT_CONCURRENCY
                        );
                        this.form.options.verify_rowcount = normalizeVerifyRowcount(
                          this.form.options.verify_rowcount
                        );
                        this.form.options.sample_mode = normalizeSampleMode(this.form.options.sample_mode);
                        if (this.form.options.sample_mode === "limit" && Number(this.form.options.sample_limit) >= 1) {
                          this._lastSampleLimit = Math.round(Number(this.form.options.sample_limit));
                        } else if (this.form.options.sample_mode === "percent") {
                          this._lastPercentCap = Math.max(0, Math.round(Number(this.form.options.sample_limit) || 0));
                        }
                        for (const k of ["concurrency", "timeout_sec", "verify_rowcount", "retry_transient"]) {
                          if (k in cfg.options) this._userTouchedOptions.add(k);
                        }
                      }
                      if (p.connection_id) {
                        this._lastDefaultedConnId = p.connection_id;
                        this.onSyncTreeSelection(p.connection_id, this.form.selectedTables);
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
                      try {
                        await toolkitApi.deletePreset(p.preset_id);
                        Toast.success("已删除模板");
                        await this.onPresetsChanged?.();
                        renderBody();
                      } catch (err) {
                        Toast.error(err.message || "删除失败");
                      }
                    },
                  })
                )
              );
            })
          )
        : el("div", { className: "tk-muted-line", text: "当前工作区暂无已保存模板。" });

      clearEl(bodyEl, saveRow, listEl);
    };

    renderBody();
    Modal.open({
      title: "工作区模板",
      width: "min(500px, 92vw)",
      body: bodyEl,
      footer: [
        el("button", { type: "button", className: "mac-btn mac-btn-primary", text: "完成", onClick: () => Modal.close("done") }),
      ],
    });
  }

  _openStrategyModal() {
    const opts = this.form.options;
    opts.verify_rowcount = normalizeVerifyRowcount(opts.verify_rowcount);
    const conn = this._activeConnection();
    const dialect = conn?.dialect || {};
    const isInceptor = this._isInceptorConn(conn);
    const defaultTimeoutSec = isInceptor ? 600 : 120;

    const mkSwitch = (label, key, trackTouched = false) =>
      el(
        "label",
        { className: "tk-inset-row tk-sheet-row", style: { cursor: "pointer" } },
        el("span", { className: "tk-sheet-row-label", text: label }),
        el("input", {
          type: "checkbox",
          checked: Boolean(opts[key]),
          onChange: (e) => {
            opts[key] = Boolean(e.target.checked);
            if (trackTouched) this._userTouchedOptions.add(key);
            this.render();
          },
        })
      );

    const mkSelect = (label, ariaLabel, key, choices, trackTouched = false) => {
      const sel = el(
        "select",
        {
          className: "mac-input tk-sheet-select",
          "aria-label": ariaLabel,
          onChange: (e) => {
            syncSelectTitle(e.target);
            opts[key] = e.target.value;
            if (trackTouched) this._userTouchedOptions.add(key);
            this.render();
          },
        },
        choices.map(([v, txt]) => el("option", { value: v, selected: opts[key] === v, text: txt }))
      );
      syncSelectTitle(sel);
      return el(
        "div",
        { className: "tk-inset-row tk-sheet-row" },
        el("span", { className: "tk-sheet-row-label", text: label }),
        sel
      );
    };

    const concurrencyInput = el("input", {
      type: "number",
      min: "1",
      max: "16",
      step: "1",
      className: "mac-input tk-sheet-num tabular-nums",
      "aria-label": "并发线程数",
      value: String(normalizeConcurrency(opts.concurrency, isInceptor ? 2 : DEFAULT_CONCURRENCY)),
      onInput: (e) => {
        const n = Number(e.target.value);
        if (Number.isFinite(n) && n >= 1) {
          opts.concurrency = Math.max(1, Math.min(16, Math.round(n)));
          this._userTouchedOptions.add("concurrency");
        }
      },
      onBlur: (e) => {
        const clamped = normalizeConcurrency(e.target.value, isInceptor ? 2 : DEFAULT_CONCURRENCY);
        opts.concurrency = clamped;
        this._userTouchedOptions.add("concurrency");
        e.target.value = String(clamped);
        this.render();
      },
    });

    const maxDaysInput = el("input", {
      type: "number",
      min: "1",
      max: "3660",
      className: "mac-input tk-sheet-num",
      value: String(opts.max_days),
      onInput: (e) => {
        const n = Number(e.target.value);
        if (Number.isFinite(n) && n >= 1) opts.max_days = Math.min(3660, Math.round(n));
      },
      onBlur: (e) => {
        const clamped = Math.max(1, Math.min(3660, Math.round(Number(e.target.value) || 90)));
        opts.max_days = clamped;
        e.target.value = String(clamped);
        this.render();
      },
    });

    const timeoutInput = el("input", {
      type: "number",
      min: "10",
      max: "3600",
      className: "mac-input tk-sheet-num",
      value: String(opts.timeout_sec),
      onInput: (e) => {
        const n = Number(e.target.value);
        if (Number.isFinite(n) && n >= 10) {
          opts.timeout_sec = Math.min(3600, Math.round(n));
          this._userTouchedOptions.add("timeout_sec");
        }
      },
      onBlur: (e) => {
        const clamped = Math.max(10, Math.min(3600, Math.round(Number(e.target.value) || defaultTimeoutSec)));
        opts.timeout_sec = clamped;
        this._userTouchedOptions.add("timeout_sec");
        e.target.value = String(clamped);
        this.render();
      },
    });

    const inceptorTxnInput = el("input", {
      className: "mac-input tk-sheet-select mono",
      placeholder: "如 inceptor / holodesk",
      value: opts.inceptor_txn_type,
      onInput: (e) => {
        opts.inceptor_txn_type = e.target.value.trim();
      },
    });

    const coreSwitches = el(
      "div",
      { className: "tk-inset-group" },
      mkSwitch("目标含来源日自动跳过", "skip_source_date"),
      mkSwitch("源日为空表自动跳过", "skip_empty_source"),
      mkSwitch("允许日分区截断 / 新建", "allow_partition_ops"),
      !isInceptor ? mkSwitch("DWS 自动更新全局索引 (GPI)", "update_global_index") : null,
      mkSwitch("瞬态异常重试", "retry_transient", true),
      mkSwitch("通配规则转义下划线 _", "escape_underscore_in_patterns"),
      mkSwitch(isInceptor ? "单表失败后继续其余表" : "单表失败回滚后继续其余表", "continue_on_error")
    );

    const dialectRules = el(
      "div",
      { className: "tk-inset-group" },
      mkSelect("日期格式", "日期格式策略", "date_format_override", [
        ["auto", "自动探测"],
        ["YYYYMMDD", "字符 YYYYMMDD"],
        ["YYYY-MM-DD", "字符 YYYY-MM-DD"],
        ["YYYY/MM/DD", "字符 YYYY/MM/DD"],
        ["INT_YYYYMMDD", "整数 YYYYMMDD"],
        ["DATE", "DATE 类型"],
        ["TIMESTAMP_RANGE", "TIMESTAMP / ORA DATE"],
      ]),
      !isInceptor
        ? mkSelect("DWS SPLIT 分区", "华为 DWS SPLIT 分区策略", "split_partition_mode", [
            ["auto_maxvalue_and_gap", "自动 (MAXVALUE / 空洞)"],
            ["maxvalue_only", "仅拆分 MAXVALUE"],
            ["always_split", "强拆所有包含分区"],
            ["disabled", "禁用 (降级 DELETE)"],
          ])
        : null,
      isInceptor
        ? mkSelect("星环 Inceptor 模式", "星环 Inceptor 写入模式", "inceptor_write_mode", [
            ["auto", "自动适配"],
            ["insert_overwrite", "优先 OVERWRITE"],
            ["acid_dml", "强制 ACID DML"],
          ])
        : null,
      isInceptor
        ? el(
            "div",
            { className: "tk-inset-row tk-sheet-row" },
            el("span", { className: "tk-sheet-row-label", text: "Inceptor transaction.type" }),
            inceptorTxnInput
          )
        : null,
      !isInceptor
        ? mkSelect("事务提交粒度", "事务提交粒度", "commit_mode", [
            ["auto", "按方言自动"],
            ["per_table", "单表原子回滚"],
            ["per_day", "按天提交"],
          ])
        : null,
      mkSelect(
        "写入后行数校验",
        "写入后行数校验策略",
        "verify_rowcount",
        [
          ["auto", "自动"],
          ["always", "强制 COUNT 核验"],
          ["off", "关闭 COUNT 核验"],
        ],
        true
      ),
      el(
        "div",
        { className: "tk-inset-row tk-sheet-row" },
        el("span", { className: "tk-sheet-row-label", text: "并发线程数" }),
        concurrencyInput
      ),
      el(
        "div",
        { className: "tk-inset-row tk-sheet-row" },
        el("span", { className: "tk-sheet-row-label", text: "最大覆盖天数" }),
        maxDaysInput
      ),
      el(
        "div",
        { className: "tk-inset-row tk-sheet-row" },
        el("span", { className: "tk-sheet-row-label", text: "超时时间 (秒)" }),
        timeoutInput
      )
    );

    const body = el(
      "div",
      { className: "tk-sheet-stack" },
      dialect.notes ? el("div", { className: "tk-muted-line", text: `${dialect.display_name || ""}：${dialect.notes}` }) : null,
      coreSwitches,
      dialectRules
    );

    Modal.open({
      title: "执行策略",
      width: "min(540px, 92vw)",
      body,
      footer: [
        el("button", {
          type: "button",
          className: "mac-btn",
          text: "恢复默认",
          onClick: () => {
            this._userTouchedOptions.clear();
            this.form.options = defaultOptions();
            this._applyDialectSmartDefaults(conn);
            Modal.close("reset");
            this.render();
            Toast.info("已恢复默认策略");
          },
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: "完成",
          onClick: () => {
            opts.concurrency = normalizeConcurrency(concurrencyInput.value, opts.concurrency);
            Modal.close("done");
            this.render();
          },
        }),
      ],
    });
  }

  async _openAiPlanModal() {
    if (!this.planResult) return;
    const bodyEl = el("div", { className: "tk-sheet-stack" }, el("div", { className: "tk-muted-line", text: "正在评估预检风险…" }));
    Modal.open({
      title: "✦ AI 预检风险解读",
      width: "min(540px, 92vw)",
      body: bodyEl,
      footer: [
        el("button", { type: "button", className: "mac-btn mac-btn-primary", text: "关闭", onClick: () => Modal.close("close") }),
      ],
    });
    try {
      const res = await toolkitApi.aiAnalyzePlan(this.planResult);
      clearEl(
        bodyEl,
        el("div", { className: "tk-row" }, svgIcon("sparkles", 14), badge(res.source === "llm" ? `AI · ${res.model}` : "规则解读", "info")),
        el("pre", { className: "tk-pre-box", text: res.analysis || "暂无建议" })
      );
    } catch (err) {
      clearEl(bodyEl, el("div", { className: "tk-inline-alert is-error", text: err.message || "AI 解读失败" }));
    }
  }

  // ==================== 顶部静谧 4 步指示器 ====================

  _renderStepper() {
    const steps = [
      [1, "选定范围"],
      [2, "核对清单"],
      [3, "执行进度"],
      [4, "完成回执"],
    ];
    const items = [];
    steps.forEach(([num, label], idx) => {
      if (idx > 0) items.push(el("span", { className: "tk-step-line" }));
      const isActive = this.step === num;
      const isDone = this.step > num;
      const canJump =
        !this.busyExec &&
        ((num === 1 && this.step !== 1) ||
          (num === 2 && this.planResult && this.step !== 2) ||
          (num === 4 && this.execResult && this.step !== 4));
      items.push(
        el(
          "button",
          {
            type: "button",
            className: `tk-step-item ${isActive ? "is-active" : ""} ${isDone ? "is-done" : ""} ${canJump ? "is-clickable" : ""}`.trim(),
            disabled: !canJump,
            onClick: () => {
              if (canJump) {
                this._setStep(num);
                this.render();
              }
            },
          },
          el("span", { className: "tk-step-num tabular-nums", text: isDone ? "✓" : String(num) }),
          el("span", { text: label })
        )
      );
    });
    return el("div", { className: "tk-stepper", "aria-label": "操作步骤" }, items);
  }

  // ==================== 第 1 步：选定范围 ====================

  _renderStep1(animate = false) {
    const conn = (this.getConnections() || []).find((c) => c.connection_id === this.getActiveConnectionId());
    const dialect = conn?.dialect || {};
    const tgtExpr = this._effectiveTargetDateExpr();
    const sum = estimateTargetSummary(
      this.form.sourceDate,
      tgtExpr,
      this.form.options.max_days,
      this.form.options.skip_source_date
    );
    const hasTarget = this.form.selectedTables.length > 0 || Boolean(this.form.tablePatterns.trim());
    const sampleCheck = validateSamplingOptions(this.form.options);
    const canNext =
      !this.busyPlan &&
      Boolean(conn) &&
      hasTarget &&
      Boolean(this.form.dateColumn.trim()) &&
      Boolean(parseIsoDayStrict(this.form.sourceDate)) &&
      sum.valid &&
      sampleCheck.valid;

    // 候选列容器（保留引用以便异步联想原地更新而不丢焦点）
    this._suggestHost = el("div", { className: "tk-row" });
    this._syncSuggestChipsDom();

    const patternInput = el("input", {
      className: "tk-ghost-input",
      placeholder: `+ 通配规则 (如 ${conn?.default_schema || "rdam"}.fact_%)`,
      value: this.form.tablePatterns,
      onInput: (e) => {
        this.form.tablePatterns = e.target.value;
        this._syncStep1CtaDom();
      },
    });

    const dateColInput = el("input", {
      id: "tkDateColInput",
      className: "mac-input mono tk-col-input",
      placeholder: "如 biz_dt",
      value: this.form.dateColumn,
      onInput: (e) => {
        this.form.dateColumn = e.target.value;
        this._syncStep1CtaDom();
      },
    });

    const srcDateInput = el("input", {
      type: "date",
      className: "tk-date-native tabular-nums",
      "aria-label": "来源基准日",
      value: parseIsoDayStrict(this.form.sourceDate)
        ? parseIsoDayStrict(this.form.sourceDate).toISOString().slice(0, 10)
        : "",
      onChange: (e) => {
        this.form.sourceDate = e.target.value;
        this.render();
      },
    });

    const targetBoxBody =
      this.form.targetMode === "multi"
        ? el("input", {
            className: "tk-date-native mono tabular-nums",
            "aria-label": "目标多日表达式",
            placeholder: "如 2026-12-01, 2026-12-05 ~ 2026-12-07",
            value: this.form.targetDateRaw,
            onInput: (e) => {
              this.form.targetDateRaw = e.target.value;
              const pill = this.root.querySelector("#tkDateCountPill");
              const nextSum = estimateTargetSummary(
                this.form.sourceDate,
                this.form.targetDateRaw,
                this.form.options.max_days,
                this.form.options.skip_source_date
              );
              if (pill) {
                pill.textContent = nextSum.text;
                pill.className = `tk-pill tabular-nums ${
                  !nextSum.valid ? "is-error" : nextSum.overlap ? "is-warning" : "is-primary"
                }`;
              }
              this._syncStep1CtaDom();
            },
          })
        : el(
            "div",
            { className: "tk-date-range-pair" },
            el("input", {
              type: "date",
              className: "tk-date-native tabular-nums",
              "aria-label": "目标开始日期",
              value: this.form.targetStart,
              onChange: (e) => {
                this.form.targetStart = e.target.value;
                if (!this.form.targetEnd || this.form.targetEnd < this.form.targetStart) {
                  this.form.targetEnd = this.form.targetStart;
                }
                this.form.targetDateRaw = this._effectiveTargetDateExpr();
                this.render();
              },
            }),
            el("span", { className: "tk-muted-line", text: "~" }),
            el("input", {
              type: "date",
              className: "tk-date-native tabular-nums",
              "aria-label": "目标结束日期",
              value: this.form.targetEnd,
              onChange: (e) => {
                this.form.targetEnd = e.target.value;
                this.form.targetDateRaw = this._effectiveTargetDateExpr();
                this.render();
              },
            })
          );

    const quickApplyRange = (daysSpan) => {
      const start = shiftIsoDate(this.form.sourceDate, 1);
      const end = shiftIsoDate(this.form.sourceDate, daysSpan);
      this.form.targetMode = "range";
      this.form.targetStart = start;
      this.form.targetEnd = end;
      this.form.targetDateRaw = this._effectiveTargetDateExpr();
      this.render();
    };

    const curConcurrency = normalizeConcurrency(this.form.options.concurrency, DEFAULT_CONCURRENCY);
    const hasCustomConc = !CONCURRENCY_PRESETS.includes(curConcurrency);
    const concPills = el(
      "div",
      { className: "tk-conc-group", role: "group", "aria-label": "并发线程数" },
      CONCURRENCY_PRESETS.map((n) =>
        el("button", {
          type: "button",
          className: `tk-conc-pill ${curConcurrency === n ? "is-active" : ""}`.trim(),
          "aria-pressed": curConcurrency === n ? "true" : "false",
          title: n === 1 ? "单线程串行" : `${n} 线程并行`,
          text: String(n),
          onClick: () => {
            this.form.options.concurrency = n;
            this._userTouchedOptions.add("concurrency");
            this.render();
          },
        })
      ),
      hasCustomConc
        ? el("button", {
            type: "button",
            className: "tk-conc-pill is-active",
            "aria-pressed": "true",
            title: `${curConcurrency} 线程并行（自定义，点击调整）`,
            text: String(curConcurrency),
            onClick: () => this._openStrategyModal(),
          })
        : null
    );

    const curSampleMode = normalizeSampleMode(this.form.options.sample_mode);
    const setSampleMode = (nextMode) => {
      if (curSampleMode === nextMode) return;
      if (curSampleMode === "limit" && Number(this.form.options.sample_limit) >= 1) {
        this._lastSampleLimit = Math.round(Number(this.form.options.sample_limit));
      } else if (curSampleMode === "percent") {
        this._lastPercentCap = Math.max(0, Math.round(Number(this.form.options.sample_limit) || 0));
      }
      this.form.options.sample_mode = nextMode;
      if (nextMode === "limit") {
        this.form.options.sample_limit = this._lastSampleLimit >= 1 ? this._lastSampleLimit : 1000;
      } else if (nextMode === "percent") {
        const p = Number(this.form.options.sample_percent);
        if (!Number.isFinite(p) || p < 0.01 || p > 100) this.form.options.sample_percent = 10;
        this.form.options.sample_limit = this._lastPercentCap > 0 ? this._lastPercentCap : 0;
      } else {
        this.form.options.sample_limit = 0;
      }
      this.render();
    };

    const sampleModePills = el(
      "div",
      { className: "tk-conc-group", role: "group", "aria-label": "复制数据量规则" },
      [
        ["all", "全量", "复制基准来源日全部数据"],
        ["limit", "限行数", "每表每天最多复制指定行数 (LIMIT)"],
        ["percent", "按比例", "每表每天按百分比随机抽样复制"],
      ].map(([modeVal, lbl, tip]) =>
        el("button", {
          type: "button",
          className: `tk-conc-pill ${curSampleMode === modeVal ? "is-active" : ""}`.trim(),
          "aria-pressed": curSampleMode === modeVal ? "true" : "false",
          title: tip,
          text: lbl,
          onClick: () => setSampleMode(modeVal),
        })
      )
    );

    let sampleSubRow = null;
    if (curSampleMode === "limit") {
      const curLim = Number(this.form.options.sample_limit || 0);
      const presetBtns = [];
      const syncLimitPresetBtns = (val) => {
        for (const { n, btn } of presetBtns) {
          btn.classList.toggle("is-active", Number(val) === n);
        }
      };
      const limitInput = el("input", {
        id: "tkSampleLimitInput",
        type: "number",
        min: "1",
        max: String(MAX_SAMPLE_LIMIT),
        step: "1",
        className: "mac-input tk-sample-num tabular-nums",
        "aria-label": "每表每天最多复制行数",
        placeholder: "1000",
        value: curLim > 0 ? String(curLim) : "",
        onInput: (e) => {
          const raw = e.target.value.trim();
          const n = raw === "" ? "" : Number(raw);
          this.form.options.sample_limit = n;
          if (Number.isInteger(n) && n >= 1) this._lastSampleLimit = n;
          syncLimitPresetBtns(n);
          this._syncStep1CtaDom();
        },
        onBlur: (e) => {
          const n = Math.round(Number(e.target.value));
          if (Number.isFinite(n) && n >= 1) {
            const clamped = Math.min(MAX_SAMPLE_LIMIT, n);
            this.form.options.sample_limit = clamped;
            this._lastSampleLimit = clamped;
            e.target.value = String(clamped);
            syncLimitPresetBtns(clamped);
            this._syncStep1CtaDom();
          }
        },
      });
      sampleSubRow = el(
        "div",
        { className: "tk-sample-subrow" },
        el(
          "div",
          { className: "tk-row" },
          SAMPLE_LIMIT_PRESETS.map(([n, lbl]) => {
            const btn = el("button", {
              type: "button",
              className: `tk-quick-btn tabular-nums ${curLim === n ? "is-active" : ""}`.trim(),
              text: lbl,
              onClick: () => {
                this.form.options.sample_limit = n;
                this._lastSampleLimit = n;
                limitInput.value = String(n);
                syncLimitPresetBtns(n);
                this._syncStep1CtaDom();
              },
            });
            presetBtns.push({ n, btn });
            return btn;
          })
        ),
        el(
          "div",
          { className: "tk-sample-input-wrap" },
          limitInput,
          el("span", { className: "tk-muted-line", text: "行/天" })
        )
      );
    } else if (curSampleMode === "percent") {
      const curPct = Number(this.form.options.sample_percent);
      const curCap = Number(this.form.options.sample_limit || 0);
      const pctPresetBtns = [];
      const syncPctPresetBtns = (val) => {
        for (const { p, btn } of pctPresetBtns) {
          btn.classList.toggle("is-active", Number(val) === p);
        }
      };
      const pctInput = el("input", {
        id: "tkSamplePercentInput",
        type: "number",
        min: "0.01",
        max: "100",
        step: "any",
        className: "mac-input tk-sample-pct tabular-nums",
        "aria-label": "抽样比例百分比",
        placeholder: "10",
        value: Number.isFinite(curPct) && curPct > 0 ? String(curPct) : "",
        onInput: (e) => {
          const raw = e.target.value.trim();
          const n = raw === "" ? "" : Number(raw);
          this.form.options.sample_percent = n;
          syncPctPresetBtns(n);
          this._syncStep1CtaDom();
        },
        onBlur: (e) => {
          const n = Number(e.target.value);
          if (Number.isFinite(n) && n >= 0.01) {
            const clamped = Math.round(Math.min(100, n) * 100) / 100;
            this.form.options.sample_percent = clamped;
            e.target.value = String(clamped);
            syncPctPresetBtns(clamped);
            this._syncStep1CtaDom();
          }
        },
      });
      const capInput = el("input", {
        id: "tkSampleCapInput",
        type: "number",
        min: "0",
        max: String(MAX_SAMPLE_LIMIT),
        step: "1",
        className: "mac-input tk-sample-num tabular-nums",
        "aria-label": "按比例抽样封顶行数",
        placeholder: "不限",
        value: curCap > 0 ? String(curCap) : "",
        onInput: (e) => {
          const raw = e.target.value.trim();
          const n = raw === "" ? 0 : Number(raw);
          this.form.options.sample_limit = n;
          if (Number.isInteger(n) && n >= 0) this._lastPercentCap = n;
          this._syncStep1CtaDom();
        },
        onBlur: (e) => {
          const raw = e.target.value.trim();
          if (!raw || Number(raw) <= 0) {
            this.form.options.sample_limit = 0;
            this._lastPercentCap = 0;
            e.target.value = "";
            this._syncStep1CtaDom();
            return;
          }
          const n = Math.round(Number(raw));
          if (Number.isFinite(n) && n >= 1) {
            const clamped = Math.min(MAX_SAMPLE_LIMIT, n);
            this.form.options.sample_limit = clamped;
            this._lastPercentCap = clamped;
            e.target.value = String(clamped);
            this._syncStep1CtaDom();
          }
        },
      });
      sampleSubRow = el(
        "div",
        { className: "tk-sample-subrow" },
        el(
          "div",
          { className: "tk-row" },
          SAMPLE_PERCENT_PRESETS.map((p) => {
            const btn = el("button", {
              type: "button",
              className: `tk-quick-btn tabular-nums ${curPct === p ? "is-active" : ""}`.trim(),
              text: `${p}%`,
              onClick: () => {
                this.form.options.sample_percent = p;
                pctInput.value = String(p);
                syncPctPresetBtns(p);
                this._syncStep1CtaDom();
              },
            });
            pctPresetBtns.push({ p, btn });
            return btn;
          })
        ),
        el(
          "div",
          { className: "tk-sample-input-wrap" },
          pctInput,
          el("span", { className: "tk-muted-line", text: "%" }),
          el("span", { className: "tk-muted-line tk-sample-sep", text: "· 封顶" }),
          capInput,
          el("span", { className: "tk-muted-line", text: "行/天" })
        )
      );
    }

    const customDot = this._hasCustomStrategy() ? el("span", { className: "tk-accent-dot" }) : null;
    const dialectFoot = this._formatStep1FooterText();

    return el(
      "section",
      { className: `tk-apple-card ${animate ? "tk-stage-enter" : ""}`.trim() },
      // 卡片顶栏：标题 + 安静的按需工具按钮
      el(
        "div",
        { className: "tk-card-header" },
        el("h2", { className: "tk-stage-title", text: "复制日期数据" }),
        el(
          "div",
          { className: "tk-row" },
          el("button", {
            type: "button",
            className: "mac-btn btn-xs",
            text: "✦ AI 填参",
            onClick: () => this._openAiAssistModal(),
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
            el("span", { text: "策略" }),
            customDot
          )
        )
      ),

      // Apple Grouped Inset Form
      el(
        "div",
        { className: "tk-inset-group" },
        // 行 1：目标表
        el(
          "div",
          { className: "tk-inset-row" },
          el(
            "div",
            { className: "tk-row-between" },
            el("span", { className: "tk-field-label", text: "目标表" }),
            el("span", {
              className: "tk-muted-line tabular-nums",
              text: this.form.selectedTables.length
                ? `已勾选 ${this.form.selectedTables.length} 张`
                : "在左侧目录树勾选",
            })
          ),
          el(
            "div",
            { className: "tk-chip-flow" },
            this.form.selectedTables.map((fq) =>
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
                    const cid = this.getActiveConnectionId();
                    if (cid) this.onSyncTreeSelection(cid, this.form.selectedTables);
                    this.render();
                  },
                })
              )
            ),
            patternInput
          )
        ),

        // 行 2：日期字段
        el(
          "div",
          { className: "tk-inset-row tk-row-between" },
          el("label", { className: "tk-field-label", for: "tkDateColInput", text: "日期字段" }),
          el("div", { className: "tk-row" }, this._suggestHost, dateColInput)
        ),

        // 行 3：视觉化日期流向（来源日 → 目标区间）
        el(
          "div",
          { className: "tk-inset-row" },
          el(
            "div",
            { className: "tk-row-between" },
            el("span", { className: "tk-field-label", text: "日期映射" }),
            el(
              "div",
              { className: "tk-row" },
              el("button", { type: "button", className: "tk-quick-btn", text: "次日", onClick: () => quickApplyRange(1) }),
              el("button", { type: "button", className: "tk-quick-btn", text: "连续 5 天", onClick: () => quickApplyRange(5) }),
              el("button", { type: "button", className: "tk-quick-btn", text: "连续 7 天", onClick: () => quickApplyRange(7) }),
              el("button", {
                type: "button",
                className: `tk-quick-btn ${this.form.targetMode === "multi" ? "is-active" : ""}`.trim(),
                text: this.form.targetMode === "multi" ? "切换区间" : "离散多日",
                onClick: () => {
                  if (this.form.targetMode === "range") {
                    this.form.targetDateRaw = this._effectiveTargetDateExpr();
                    this.form.targetMode = "multi";
                  } else {
                    this._syncRangeFromRaw(this.form.targetDateRaw);
                    this.form.targetMode = "range";
                  }
                  this.render();
                },
              })
            )
          ),
          el(
            "div",
            { className: "tk-date-flow" },
            el(
              "div",
              { className: "tk-date-box" },
              el("span", { className: "tk-date-box-label", text: "来源基准日" }),
              srcDateInput
            ),
            el(
              "div",
              { className: "tk-date-arrow-col" },
              el("span", { className: "tk-arrow-glyph", text: "→" }),
              el("span", {
                id: "tkDateCountPill",
                className: `tk-pill tabular-nums ${
                  !sum.valid ? "is-error" : sum.overlap ? "is-warning" : "is-primary"
                }`,
                text: sum.text,
              })
            ),
            el(
              "div",
              { className: "tk-date-box" },
              el("span", {
                className: "tk-date-box-label",
                text: this.form.targetMode === "multi" ? "目标日期表达式" : "目标区间",
              }),
              targetBoxBody
            )
          )
        ),

        // 行 4：复制数据量（全量 / 限行数 / 按比例抽样）
        el(
          "div",
          { className: "tk-inset-row" },
          el(
            "div",
            { className: "tk-row-between" },
            el("span", { className: "tk-field-label", text: "数据量" }),
            sampleModePills
          ),
          sampleSubRow
        ),

        // 行 5：并发线程
        el(
          "div",
          { className: "tk-inset-row tk-row-between" },
          el("span", { className: "tk-field-label", text: "并发线程" }),
          concPills
        )
      ),

      // 卡片底部：单一主操作按钮
      el(
        "div",
        { className: "tk-card-footer" },
        el("span", { id: "tkStep1DialectFoot", className: "tk-muted-line", text: dialectFoot }),
        el("button", {
          id: "tkGoPreflightBtn",
          type: "button",
          className: "mac-btn mac-btn-primary tk-cta-primary",
          disabled: !canNext,
          text: this.busyPlan ? "预检中…" : "下一步：预检 →",
          onClick: () => this.handlePlan(),
        })
      )
    );
  }

  // ==================== 第 2 步：核对清单 ====================

  _renderStep2(animate = false) {
    const pr = this.planResult;
    if (!pr) {
      this._setStep(1);
      return this._renderStep1(animate);
    }
    const tables = pr.tables || [];
    const selectedExec = tables.filter((t) => t.status !== "BLOCKED" && !this.excludedInPlan.has(t.fq_name));
    const daysCnt = Number(pr.total_days ?? (Array.isArray(pr.target_dates) ? pr.target_dates.length : 0));
    const rangeDisplay = String(pr.target_range_display || this._effectiveTargetDateExpr() || "");
    const samplingInfo = pr.sampling || { mode: normalizeSampleMode(this.form.options.sample_mode) };
    const sampleMode = normalizeSampleMode(samplingInfo.mode || this.form.options.sample_mode);
    const sampleBadgeText = formatSamplingLabel(samplingInfo.label ? samplingInfo : this.form.options);
    const isSampled = sampleMode !== "all" && Boolean(sampleBadgeText);
    const estRows = selectedExec.reduce((acc, t) => {
      const effD = Number(t.effective_target_days ?? daysCnt);
      const perDay = t.estimated_rows_per_day != null ? Number(t.estimated_rows_per_day) : Number(t.source_row_count || 0);
      return acc + Math.max(0, perDay) * Math.max(0, effD);
    }, 0);
    const estRowsLabel =
      estRows <= 0
        ? "0"
        : sampleMode === "percent"
        ? `≈ ${formatCompactCount(estRows)}`
        : sampleMode === "limit"
        ? `≤ ${formatCompactCount(estRows)}`
        : formatCompactCount(estRows);
    const unmatched = pr.unmatched_rules || [];
    const reqConc = normalizeConcurrency(pr.requested_concurrency ?? this.form.options.concurrency, DEFAULT_CONCURRENCY);
    const planEffConc =
      pr.effective_concurrency != null && Number.isFinite(Number(pr.effective_concurrency))
        ? normalizeConcurrency(pr.effective_concurrency, 1)
        : reqConc;
    const effConc = selectedExec.length > 0 ? Math.min(planEffConc, selectedExec.length) : planEffConc;
    const concNote = String(pr.concurrency_note || "").trim();
    const concBadge = concNote
      ? el("span", {
          className: "tk-conc-meta-badge is-warning",
          title: concNote,
          text: effConc > 1 ? `${effConc} 线程并行` : "1 线程 ⓘ",
        })
      : effConc > 1
      ? el("span", {
          className: "tk-conc-meta-badge",
          title:
            reqConc > effConc
              ? `已配置 ${reqConc} 线程，按 ${selectedExec.length} 张表并行 ${effConc} 线程`
              : `${effConc} 线程并行执行`,
          text: `${effConc} 线程并行`,
        })
      : el("span", {
          className: "tk-conc-meta-badge is-neutral",
          title: reqConc > 1 && selectedExec.length <= 1 ? "仅 1 张可执行表，单线程执行" : "单线程串行执行",
          text: "单线程",
        });

    const checkRows = tables.length
      ? tables.map((t) => {
          const isBlocked = t.status === "BLOCKED";
          const checked = !isBlocked && !this.excludedInPlan.has(t.fq_name);
          const tone =
            t.status === "READY" ? "success" : t.status === "BLOCKED" ? "error" : "warning";
          const label =
            t.status === "READY"
              ? "就绪"
              : t.status === "WARNING"
              ? "提醒"
              : t.status === "SKIP"
              ? "跳过"
              : "阻断";
          const extraNote = (t.blockers || [])[0] || (t.warnings || [])[0] || "";
          const stratTxt = String(t.strategy || t.strategy_summary || "");
          const colTypeTxt = String(t.date_column_type || t.date_col_type || "");
          const fmtTxt = String(t.detected_date_format || t.date_format || "");
          const isPartKey = Boolean(t.is_date_column_partition_key || t.date_col_is_partition_key);
          const metaBadgeTxt = [colTypeTxt, fmtTxt, isPartKey ? "分区键" : ""].filter(Boolean).join(" · ");
          const subLine = `${stratTxt}${extraNote ? (stratTxt ? ` · ${extraNote}` : extraNote) : ""}`;
          const rawSrcCount = t.source_row_count != null ? Number(t.source_row_count) : -1;
          const estPerDay =
            t.estimated_rows_per_day != null ? Number(t.estimated_rows_per_day) : rawSrcCount;
          const srcTxt =
            rawSrcCount >= 0
              ? isSampled
                ? `${sampleMode === "percent" && estPerDay > 0 ? "~" : ""}${formatCompactCount(estPerDay)}/天`
                : `${formatCompactCount(rawSrcCount)}/天`
              : "-";
          const srcTip =
            rawSrcCount >= 0 && isSampled
              ? `源日 ${formatCompactCount(rawSrcCount)} 行 → 预计复制 ${formatCompactCount(estPerDay)} 行/天（${sampleBadgeText}）`
              : "";

          return el(
            "label",
            { className: `tk-inset-row tk-check-row ${isBlocked ? "is-blocked" : ""}`.trim() },
            el(
              "div",
              { className: "tk-check-left" },
              el("input", {
                type: "checkbox",
                checked,
                disabled: isBlocked,
                onChange: (e) => {
                  if (e.target.checked) this.excludedInPlan.delete(t.fq_name);
                  else this.excludedInPlan.add(t.fq_name);
                  this.render();
                },
              }),
              el(
                "div",
                { className: "tk-check-meta" },
                el(
                  "div",
                  { className: "tk-check-title-line" },
                  el("span", { className: "tk-check-name mono", text: t.fq_name }),
                  metaBadgeTxt
                    ? el("span", { className: "tk-muted-tag mono", text: metaBadgeTxt })
                    : null
                ),
                subLine ? el("div", { className: "tk-check-sub", text: subLine }) : null
              )
            ),
            el(
              "div",
              { className: "tk-check-right" },
              el("span", { className: "tk-muted-line tabular-nums", title: srcTip, text: srcTxt }),
              el("span", { className: `tk-pill is-${tone}`, text: label })
            )
          );
        })
      : [
          el(
            "div",
            { className: "tk-inset-row tk-receipt-empty" },
            el("span", { className: "tk-muted-line", text: "未命中任何物理表，请返回检查表名或权限。" })
          ),
        ];

    return el(
      "section",
      { className: `tk-apple-card ${animate ? "tk-stage-enter" : ""}`.trim() },
      // 顶栏：返回修改 + 标题 + 日期摘要 + AI 风险按钮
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
          el("h2", { className: "tk-stage-title", text: "核对执行清单" })
        ),
        el(
          "div",
          { className: "tk-row" },
          el("span", {
            className: "tk-muted-line tabular-nums",
            text: `${pr.source_date} → ${rangeDisplay}`,
          }),
          isSampled
            ? el("span", {
                className: "tk-conc-meta-badge",
                title: `当前已启用减量抽样：${sampleBadgeText}`,
                text: sampleBadgeText,
              })
            : null,
          concBadge,
          el("button", {
            type: "button",
            className: "mac-btn btn-xs",
            text: "✦ AI 风险",
            onClick: () => this._openAiPlanModal(),
          })
        )
      ),

      // 3 格精简 KPI
      el(
        "div",
        { className: "tk-kpi-3" },
        el(
          "div",
          { className: "tk-kpi-tile is-left" },
          el("div", { className: "tk-kpi-label", text: "执行表数" }),
          el(
            "div",
            { className: "tk-kpi-val tabular-nums" },
            `${selectedExec.length} `,
            el("span", { className: "tk-kpi-sub", text: `/ ${tables.length}` })
          )
        ),
        el(
          "div",
          { className: "tk-kpi-tile is-left" },
          el("div", { className: "tk-kpi-label", text: "复制天数" }),
          el(
            "div",
            { className: "tk-kpi-val tabular-nums" },
            `${daysCnt} `,
            el("span", { className: "tk-kpi-sub", text: "天" })
          )
        ),
        el(
          "div",
          { className: "tk-kpi-tile is-left" },
          el("div", { className: "tk-kpi-label", text: "预计写入" }),
          el("div", { className: "tk-kpi-val tabular-nums", text: estRowsLabel })
        )
      ),

      unmatched.length
        ? el("div", {
            className: "tk-inline-alert is-warning",
            text: `未命中规则：${unmatched.join("、")}`,
          })
        : null,

      // Apple Inset Grouped 清单
      el("div", { className: "tk-inset-group" }, checkRows),

      // 底部主按钮
      el(
        "div",
        { className: "tk-card-footer" },
        el("span", {
          className: "tk-muted-line",
          text: `${pr.effective_commit_mode === "per_day" ? "按天提交" : "单表原子回滚"} · 自动生成不可变审计回执`,
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary tk-cta-primary",
          disabled: !selectedExec.length,
          text: `开始复制 (${selectedExec.length} 表 · ${daysCnt} 天)`,
          onClick: () => this.handleExecute(),
        })
      )
    );
  }

  // ==================== 第 3 步：苹果风格总体进度展示（零闪烁原地更新） ====================

  _buildStep3QueueRow(t) {
    const iconEl = el("span", { className: "tk-queue-icon", text: "·" });
    const nameEl = el("span", {
      className: "mono tk-queue-row-name tk-muted-line",
      title: t.fq_name || "",
      text: t.fq_name || "",
    });
    const rightEl = el("span", {
      className: "tk-muted-line tabular-nums tk-queue-row-msg",
      text: "等待中",
    });
    const rowEl = el(
      "div",
      { className: "tk-inset-row tk-queue-row" },
      el("div", { className: "tk-queue-row-main" }, iconEl, nameEl),
      rightEl
    );
    return { fqName: t.fq_name || "", status: "", rowEl, iconEl, nameEl, rightEl };
  }

  _applyStep3QueueRow(ref, t, totalDaysFallback) {
    const st = String(t.status || "PENDING").toUpperCase();
    let rightTxt;
    if (st === "SUCCESS") {
      rightTxt = `+${formatCompactCount(t.inserted_rows || 0)} 行`;
    } else if (st === "FAILED") {
      rightTxt =
        this.liveProgress?.is_inceptor || this.liveProgress?.supports_dml_rollback === false
          ? "执行失败"
          : "已回滚";
    } else if (st === "SKIPPED") {
      rightTxt = "已跳过";
    } else if (st === "CANCELLED") {
      rightTxt = "已中止";
    } else if (st === "RUNNING") {
      const daysPart = `${t.days_done || 0} / ${t.total_days || totalDaysFallback} 天`;
      const dayTag = compactDayLabel(t.current_day);
      const stageTag = String(t.stage || "").trim();
      const detailTag = dayTag || stageTag;
      rightTxt = detailTag ? `${detailTag} · ${daysPart}` : daysPart;
    } else {
      rightTxt = "等待中";
    }

    if (ref.status !== st) {
      ref.status = st;
      if (st === "SUCCESS") {
        ref.iconEl.className = "tk-queue-icon is-success";
        clearEl(ref.iconEl);
        ref.iconEl.textContent = "✓";
      } else if (st === "FAILED") {
        ref.iconEl.className = "tk-queue-icon is-error";
        clearEl(ref.iconEl);
        ref.iconEl.textContent = "!";
      } else if (st === "SKIPPED") {
        ref.iconEl.className = "tk-queue-icon is-warning";
        clearEl(ref.iconEl);
        ref.iconEl.textContent = "↷";
      } else if (st === "CANCELLED") {
        ref.iconEl.className = "tk-queue-icon is-warning";
        clearEl(ref.iconEl);
        ref.iconEl.textContent = "■";
      } else if (st === "RUNNING") {
        ref.iconEl.className = "tk-queue-icon is-primary";
        clearEl(ref.iconEl, el("span", { className: "tk-dot is-primary tk-pulse-soft" }));
      } else {
        ref.iconEl.className = "tk-queue-icon";
        clearEl(ref.iconEl);
        ref.iconEl.textContent = "·";
      }
      ref.nameEl.className = `mono tk-queue-row-name ${st === "PENDING" ? "tk-muted-line" : ""}`.trim();
    }

    if (ref.rightEl.textContent !== rightTxt) {
      ref.rightEl.textContent = rightTxt;
      ref.rightEl.title = rightTxt;
    }
  }

  _patchStep3Progress() {
    const refs = this._step3Refs;
    const p = this.liveProgress;
    if (!refs || !refs.section?.isConnected || !p) return;

    const pct = Math.max(0, Math.min(100, Number(p.percent || 0)));
    const dashOffset = refs.circ * (1 - pct / 100);
    refs.ringSvg.setAttribute("aria-label", `总体进度 ${pct}%`);
    refs.ringFg.setAttribute("stroke-dashoffset", dashOffset.toFixed(2));
    refs.ringFg.setAttribute("class", `tk-ring-fg ${pct >= 100 ? "is-success" : ""}`.trim());

    const pctTxt = `${pct}%`;
    if (refs.pctEl.textContent !== pctTxt) refs.pctEl.textContent = pctTxt;
    const stepsTxt = `${p.done_steps || 0} / ${p.total_steps || 1}`;
    if (refs.stepsEl.textContent !== stepsTxt) refs.stepsEl.textContent = stepsTxt;

    const tables = p.tables || [];
    const tableByFq = new Map();
    for (const t of tables) {
      if (t?.fq_name) tableByFq.set(t.fq_name, t);
    }
    const activeTables = this._resolveActiveTables(p);
    const isMultiActive = activeTables.length > 1;
    const singleFq = activeTables[0] || p.active_table || "";
    const activeTbl =
      (singleFq && tableByFq.get(singleFq)) ||
      tables[p.active_table_idx] ||
      tables[0] ||
      { fq_name: singleFq || "-", days_done: 0 };

    const isInceptor = Boolean(p.is_inceptor);
    const nowTxt = p.cancelling
      ? isInceptor
        ? "正在安全中止当前任务…"
        : "正在安全中止并回滚…"
      : isMultiActive
      ? `并行处理 ${activeTables.length} 张表`
      : `正在处理 ${singleFq || activeTbl.fq_name || p.connection_name}`;
    if (refs.nowTextEl.textContent !== nowTxt) refs.nowTextEl.textContent = nowTxt;
    if (refs.nowTextEl.title !== nowTxt) refs.nowTextEl.title = nowTxt;

    // 并发状态徽章
    const effConc = normalizeConcurrency(p.concurrency ?? (isMultiActive ? activeTables.length : 1), 1);
    const concNote = String(p.concurrency_note || "").trim();
    let concBadgeTxt;
    let concBadgeCls;
    let concBadgeTitle;
    if (concNote) {
      concBadgeTxt = effConc > 1 ? `${effConc} 线程并行` : "1 线程 ⓘ";
      concBadgeCls = "tk-conc-meta-badge is-warning";
      concBadgeTitle = concNote;
    } else if (effConc > 1) {
      concBadgeTxt = `${effConc} 线程并行`;
      concBadgeCls = "tk-conc-meta-badge";
      concBadgeTitle = `${effConc} 线程并行执行`;
    } else {
      concBadgeTxt = "单线程";
      concBadgeCls = "tk-conc-meta-badge is-neutral";
      concBadgeTitle = "单线程串行执行";
    }
    if (refs.concBadgeEl.textContent !== concBadgeTxt) refs.concBadgeEl.textContent = concBadgeTxt;
    if (refs.concBadgeEl.className !== concBadgeCls) refs.concBadgeEl.className = concBadgeCls;
    if (refs.concBadgeEl.title !== concBadgeTitle) refs.concBadgeEl.title = concBadgeTitle;

    const metaTxt = this._formatProgressMetaLine(p);
    if (refs.metaEl.textContent !== metaTxt) refs.metaEl.textContent = metaTxt;

    // 并行工作表胶囊条（仅在同时活跃表 > 1 时显示，最多 6 个 + +K 溢出；原地 patch 防止脉冲闪烁）
    refs.workerBadgesEl.hidden = !isMultiActive;
    if (isMultiActive) {
      const visibleActive = activeTables.slice(0, 6);
      const overflowCount = Math.max(0, activeTables.length - visibleActive.length);
      const shortCounts = new Map();
      for (const fq of visibleActive) {
        const sh = shortTableName(fq).toLowerCase();
        shortCounts.set(sh, (shortCounts.get(sh) || 0) + 1);
      }
      const chipSpecs = visibleActive.map((fq) => {
        const t = tableByFq.get(fq);
        const dayTag = compactDayLabel(t?.current_day);
        const stageTag = String(t?.stage || "").trim();
        const tag = dayTag || stageTag || (t?.total_days ? `${t.days_done || 0}/${t.total_days}天` : "");
        const tip = [fq, t?.current_day || "", stageTag].filter(Boolean).join(" · ");
        const sh = shortTableName(fq);
        const name = (shortCounts.get(sh.toLowerCase()) || 0) > 1 ? fq : sh;
        return { fq, name, tag, tip };
      });
      const workerFqSig = `${visibleActive.join("\n")}#${overflowCount}`;
      if (refs.workerFqSig !== workerFqSig) {
        refs.workerFqSig = workerFqSig;
        refs.workerChipRefs = chipSpecs.map((c) => {
          const nameEl = el("span", { className: "tk-worker-chip-name", text: c.name });
          const tagEl = el("span", {
            className: "tk-worker-chip-tag",
            hidden: !c.tag,
            text: c.tag,
          });
          const chipEl = el(
            "span",
            { className: "tk-worker-chip", title: c.tip },
            el("span", { className: "tk-dot is-primary tk-pulse-soft" }),
            nameEl,
            tagEl
          );
          return { chipEl, nameEl, tagEl };
        });
        const nodes = refs.workerChipRefs.map((r) => r.chipEl);
        if (overflowCount > 0) {
          nodes.push(
            el("span", {
              className: "tk-worker-chip is-more",
              title: activeTables.slice(6).join("\n"),
              text: `+${overflowCount}`,
            })
          );
        }
        clearEl(refs.workerBadgesEl, nodes);
      } else {
        chipSpecs.forEach((c, idx) => {
          const cRef = refs.workerChipRefs[idx];
          if (!cRef) return;
          if (cRef.chipEl.title !== c.tip) cRef.chipEl.title = c.tip;
          cRef.tagEl.hidden = !c.tag;
          if (cRef.tagEl.textContent !== c.tag) cRef.tagEl.textContent = c.tag;
        });
      }
    } else if (refs.workerFqSig !== "") {
      refs.workerFqSig = "";
      refs.workerChipRefs = [];
      clearEl(refs.workerBadgesEl);
    }

    const allDays = p.days || [];
    const visibleDays = allDays.slice(0, 12);
    const hiddenDaysCount = Math.max(0, allDays.length - visibleDays.length);
    const dayKey = `${visibleDays.join("|")}#${hiddenDaysCount}`;
    if (refs.dayKey !== dayKey) {
      refs.dayKey = dayKey;
      refs.dayPillEls = visibleDays.map((d) =>
        el("span", {
          className: "tk-day-pill tabular-nums",
          text: d.length >= 10 ? d.slice(5) : d,
        })
      );
      const extraPill =
        hiddenDaysCount > 0
          ? [el("span", { className: "tk-day-pill tabular-nums", text: `+${hiddenDaysCount} 天` })]
          : [];
      clearEl(refs.dayTrackEl, [...refs.dayPillEls, ...extraPill]);
    }
    refs.dayTrackEl.hidden = visibleDays.length === 0 || isMultiActive;
    if (!refs.dayTrackEl.hidden) {
      const activeDaysDone = Number(activeTbl.days_done || 0);
      const activeDayIdx = Number(p.active_day_idx || 0);
      const isTblRunning = String(activeTbl.status || "").toUpperCase() === "RUNNING";
      refs.dayPillEls.forEach((pillEl, idx) => {
        const done = idx < activeDaysDone;
        const current = idx === activeDayIdx && isTblRunning;
        const nextCls = `tk-day-pill tabular-nums ${done ? "is-done" : current ? "is-current" : ""}`.trim();
        if (pillEl.className !== nextCls) pillEl.className = nextCls;
      });
    }

    refs.queueGroupEl.hidden = tables.length === 0;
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
      if (rowRef) this._applyStep3QueueRow(rowRef, t, allDays.length);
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
        if (rowTop < viewTop) refs.queueGroupEl.scrollTop = rowTop;
        else if (rowBottom > viewBottom) refs.queueGroupEl.scrollTop = rowBottom - refs.queueGroupEl.clientHeight;
      }
    }

    refs.cancelBtn.disabled = Boolean(p.cancelling);
    const cancelTxt = p.cancelling
      ? "正在中止…"
      : isInceptor
      ? "中止当前任务"
      : effConc > 1
      ? "停止并回滚"
      : "停止并回滚当前表";
    if (refs.cancelBtn.textContent !== cancelTxt) refs.cancelBtn.textContent = cancelTxt;
  }

  _renderStep3(animate = false) {
    if (!this.liveProgress) {
      this._setStep(1);
      return this._renderStep1(animate);
    }

    const r = 58;
    const circ = 2 * Math.PI * r;
    const ringFg = svgEl("circle", {
      class: "tk-ring-fg",
      cx: "72",
      cy: "72",
      r: String(r),
      "stroke-dasharray": circ.toFixed(2),
      "stroke-dashoffset": circ.toFixed(2),
    });
    const ringSvg = svgEl(
      "svg",
      { class: "tk-ring-svg", viewBox: "0 0 144 144", "aria-label": "总体进度 0%" },
      svgEl("circle", { class: "tk-ring-bg", cx: "72", cy: "72", r: String(r) }),
      ringFg
    );

    const pctEl = el("span", { className: "tk-ring-pct tabular-nums", text: "0%" });
    const stepsEl = el("span", { className: "tk-ring-steps tabular-nums", text: "0 / 1" });
    const nowTextEl = el("span", { className: "tk-progress-now-label", text: "正在准备…" });
    const concBadgeEl = el("span", { className: "tk-conc-meta-badge is-neutral", text: "单线程" });
    const metaEl = el("div", {
      id: "tkProgressMetaLine",
      className: "tk-muted-line tabular-nums tk-progress-meta",
      text: "",
    });
    const workerBadgesEl = el("div", { className: "tk-worker-badges", hidden: true });
    const dayTrackEl = el("div", { className: "tk-day-track" });
    const queueGroupEl = el("div", { className: "tk-inset-group tk-progress-queue" });
    const cancelBtn = el("button", {
      type: "button",
      className: "mac-btn",
      text: this.liveProgress?.is_inceptor ? "中止当前任务" : "停止并回滚当前表",
      onClick: () => this._handleCancelExecution(),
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
          nowTextEl
        ),
        el("div", { className: "tk-progress-meta-row" }, concBadgeEl, metaEl),
        workerBadgesEl,
        dayTrackEl
      ),
      queueGroupEl,
      el("div", { className: "tk-progress-foot" }, cancelBtn)
    );

    this._step3Refs = {
      section,
      circ,
      ringSvg,
      ringFg,
      pctEl,
      stepsEl,
      nowTextEl,
      concBadgeEl,
      metaEl,
      workerBadgesEl,
      workerFqSig: "",
      workerChipRefs: [],
      dayTrackEl,
      dayKey: "",
      dayPillEls: [],
      queueGroupEl,
      tableListKey: "",
      queueRows: [],
      lastRunningIdx: -1,
      cancelBtn,
    };

    return section;
  }

  // ==================== 第 4 步：Apple Pay 风格清晰回执单 ====================

  _renderStep4(animate = false) {
    if (!this.execResult) {
      this._setStep(1);
      return this._renderStep1(animate);
    }
    return buildReceiptCard({
      receipt: this.execResult,
      mode: "stage",
      animate,
      aiDiagCache: this._aiDiagCache,
      onRetryFailed: (failedTables, parentRunId) =>
        this.handleExecute({ overrideTables: failedTables, parentRunId }),
      onNewJob: () => {
        this._setStep(1);
        this.render();
      },
      onOpenHistory: (runId) => this.onOpenAuditDetail?.(runId),
    });
  }

  render() {
    if (!this.busyExec && this.step === 1) {
      const conn = this._activeConnection();
      if (conn && conn.connection_id !== this._lastDefaultedConnId) {
        this._lastDefaultedConnId = conn.connection_id;
        this._applyDialectSmartDefaults(conn);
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

    let stageCard;
    if (this.step === 1) stageCard = this._renderStep1(stepChanged);
    else if (this.step === 2) stageCard = this._renderStep2(stepChanged);
    else if (this.step === 3) stageCard = this._renderStep3(stepChanged);
    else stageCard = this._renderStep4(stepChanged);

    clearEl(
      this.root,
      el("div", { className: "tk-center-stage" }, this._renderStepper(), stageCard)
    );
    this._renderedStep = this.step;
    if (this.step === 3) {
      this._patchStep3Progress();
    }
    this.root.scrollTop = prevTop;
  }
}
