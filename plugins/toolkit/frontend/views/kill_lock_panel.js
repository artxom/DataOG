/**
 * 表锁清场与会话守护面板 (views/kill_lock_panel.js)
 * 严格遵循 Apple HIG 4 步聚焦切换卡片流：
 *   1. 选定目标（目标表 + 持续守护/单次查杀模式 + 快捷静默/超时胶囊；策略/模板收纳至按需 Modal）
 *   2. 核对会话（3 格 KPI + 精简持锁/活跃会话清单 + SQL 详情弹窗）
 *   3. 守护清场（苹果风双态 SVG 静默倒计时圆环 + 静默胶囊轨道 + 实时击杀流水 + 静谧停止守护）
 *   4. 完成回执（复用共享 Apple Pay 风格回执单 + SQL 存证 + 导出 + AI 诊断）
 */

import { clearEl, copyText, el } from "/js/core/dom.js";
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
} from "./receipt_card.js";

const SVG_NS = "http://www.w3.org/2000/svg";
const TOOL_ID = "dws_session_guard";
const INCEPTOR_DB_TYPES = new Set([
  "INCEPTOR",
  "ARGODB",
  "TRANSWARP_INCEPTOR",
  "TDH",
  "HOLODESK",
  "HIVE",
]);

function isInceptorConnection(conn) {
  if (!conn) return false;
  const db = String(conn.db_type || "").trim().toUpperCase().replace(/[-\s]+/g, "_");
  const did = String(conn.dialect?.dialect_id || "").trim().toUpperCase();
  const mode = String(conn.dialect?.capabilities?.session_kill_mode || "").trim().toLowerCase();
  return INCEPTOR_DB_TYPES.has(db) || INCEPTOR_DB_TYPES.has(did) || mode === "inceptor_lock_txn";
}

const INCEPTOR_TARGET_KINDS = new Set(["txn", "query", "lock"]);

function isInceptorTargetKind(kind) {
  return INCEPTOR_TARGET_KINDS.has(String(kind || "").trim().toLowerCase());
}

function inceptorKindMeta(kind, isWaitingOrHolding = false) {
  const k = String(kind || "").trim().toLowerCase();
  if (k === "txn") return { label: "事务", tone: "warning" };
  if (k === "query") return { label: "查询", tone: "primary" };
  if (k === "lock") return { label: "表锁", tone: isWaitingOrHolding ? "error" : "neutral" };
  return null;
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

function defaultKillOptions() {
  return {
    mode: "guard", // guard | single
    action_mode: "terminate", // terminate | cancel
    quiet_seconds: 10,
    max_timeout_sec: 300,
    poll_interval_sec: 1.0,
    match_mode: "word_boundary", // word_boundary | fuzzy_ilike
    include_idle: false,
    same_database_only: true,
    min_duration_sec: 0,
    exclude_users: [],
    exclude_apps: [],
    exclude_ips: [],
    simulate_demo: false,
  };
}

function splitCsvTokens(raw) {
  return String(raw || "")
    .split(/[,，;\n]+/)
    .map((x) => x.trim())
    .filter(Boolean);
}

function formatSecLabel(sec) {
  const n = Math.max(0, Math.round(Number(sec || 0)));
  if (n < 60) return `${n}s`;
  const m = Math.floor(n / 60);
  const s = n % 60;
  return s ? `${m}m ${s}s` : `${m}m`;
}

export class KillLockPanel {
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
    activityBar = null,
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
    this.step = 1; // 1: target | 2: review | 3: guard | 4: receipt
    this._renderedStep = 0;
    this._step3Refs = null;

    this.form = {
      selectedTables: [],
      tablePatterns: "",
      options: defaultKillOptions(),
    };

    this.scanResult = null;
    this.selectedSessionKeys = new Set();
    this.execResult = null;
    this.busyScan = false;
    this.busyExec = false;

    this.liveProgress = null;
    this._activeTaskId = "";
    this._activeAbortCtrl = null;
    this._teardownAbortedTaskId = "";
    this._onPageHide = () => {
      this._abortActiveExecutionOnTeardown();
    };
    this._pollTimer = null;
    this._pollInFlight = false;
    this._elapsedTimer = null;
    this._aiDiagCache = new Map();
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
    clearInterval(this._pollTimer);
    clearInterval(this._elapsedTimer);
    this._pollTimer = null;
    this._elapsedTimer = null;
    this._pollInFlight = false;
  }

  _syncScanBtnsDom() {
    const conn = this._activeConnection();
    const isSqlite = this._isSqliteConn(conn);
    const isInceptor = this._isInceptorConn(conn);
    const isGuard = this.form.options.mode === "guard";
    const hasTables = this.form.selectedTables.length > 0 || Boolean(this.form.tablePatterns.trim());
    const canScan =
      Boolean(conn) &&
      !this.busyScan &&
      (!isGuard || hasTables) &&
      (!isSqlite || this.form.options.simulate_demo);
    const scanBtn = this.root.querySelector("#tkKillScanBtn");
    if (scanBtn) {
      scanBtn.disabled = !canScan;
      scanBtn.textContent = this.busyScan
        ? "扫描中…"
        : isInceptor
        ? "扫描锁与事务 →"
        : "扫描持锁会话 →";
    }
    const rescanBtn = this.root.querySelector("#tkKillRescanBtn");
    if (rescanBtn) {
      rescanBtn.disabled = this.busyScan;
      rescanBtn.textContent = this.busyScan ? "扫描中…" : "重新扫描";
    }
  }

  _activeConnection() {
    const cid = this.getActiveConnectionId();
    return (this.getConnections() || []).find((c) => c.connection_id === cid) || null;
  }

  _isSqliteConn(conn) {
    return String(conn?.db_type || conn?.dialect?.dialect_id || "").toUpperCase() === "SQLITE";
  }

  _isInceptorConn(conn) {
    return isInceptorConnection(conn);
  }

  _isInceptorMode(res = null) {
    const r = res || this.scanResult;
    if (r?.session_kill_mode === "inceptor_lock_txn") return true;
    if (r?.dialect?.session_kill_mode === "inceptor_lock_txn") return true;
    return this._isInceptorConn(this._activeConnection());
  }

  _hasCustomStrategy() {
    const def = defaultKillOptions();
    const cur = this.form.options;
    const keys = [
      "action_mode",
      "match_mode",
      "include_idle",
      "same_database_only",
      "min_duration_sec",
      "poll_interval_sec",
    ];
    if (keys.some((k) => cur[k] !== def[k])) return true;
    return (
      (cur.exclude_users || []).length > 0 ||
      (cur.exclude_apps || []).length > 0 ||
      (cur.exclude_ips || []).length > 0
    );
  }

  handleConnectionChanged(_connId, treeTables = []) {
    if (this.busyExec) return;
    this.form.selectedTables = Array.isArray(treeTables) ? [...treeTables] : [];
    const conn = this._activeConnection();
    if (!this._isSqliteConn(conn)) {
      this.form.options.simulate_demo = false;
    }
    this.scanResult = null;
    this.selectedSessionKeys.clear();
    if (this.step === 2) this._setStep(1);
    this.render();
  }

  setSelectedTablesFromTree(tables) {
    if (this.busyExec) return;
    this.form.selectedTables = Array.isArray(tables) ? [...tables] : [];
    if (this.step === 2) {
      this.scanResult = null;
      this.selectedSessionKeys.clear();
      this._setStep(1);
    }
    this.render();
  }

  applyPrefillFromRun(run) {
    if (!run || this.busyExec) return;
    const p = run.params || {};
    const opts = run.options || {};
    const connId = run.connection_id || this.getActiveConnectionId();
    if (connId && connId !== this.getActiveConnectionId()) {
      this.onSelectConnection(connId, { syncTablesFromTree: false });
    }
    this.form.selectedTables = Array.isArray(p.selected_tables) ? [...p.selected_tables] : [];
    this.form.tablePatterns = String(p.table_patterns || "");
    this.form.options = { ...defaultKillOptions(), ...opts };
    if (connId) this.onSyncTreeSelection(connId, this.form.selectedTables);
    this.scanResult = null;
    this.selectedSessionKeys.clear();
    this._setStep(1);
    this.render();
    Toast.info("已回填历史清场参数");
  }

  _buildPayload({ includeSelectedSessions = false } = {}) {
    const conn = this._activeConnection();
    const isSqlite = this._isSqliteConn(conn);
    const opts = {
      ...this.form.options,
      simulate_demo: isSqlite ? Boolean(this.form.options.simulate_demo) : false,
    };
    const payload = {
      connection_id: this.getActiveConnectionId(),
      selected_tables: [...this.form.selectedTables],
      table_patterns: String(this.form.tablePatterns || "").trim(),
      selected_sessions: [],
      options: opts,
    };
    if (includeSelectedSessions && this.scanResult?.sessions) {
      payload.selected_sessions = this.scanResult.sessions
        .filter((s) => this.selectedSessionKeys.has(s.session_key) && s.can_terminate !== false)
        .map((s) => ({
          coorname: String(s.coorname || s.node_name || ""),
          pid: Math.max(0, Math.round(Number(s.pid || 0))),
          target_id: String(s.target_id || ""),
          target_kind: String(s.target_kind || ""),
          usename: String(s.usename || s.username || ""),
          client_ip: String(s.client_ip || s.client_addr || "local"),
          state: String(s.state || ""),
          short_query: String(s.short_query || ""),
          query: String(s.query || s.query_text || ""),
        }));
    }
    return payload;
  }

  // ==================== 核心动作：扫描 / 执行 / 停止 ====================

  async handleScan() {
    if (this.busyScan || this.busyExec) return;
    const connId = this.getActiveConnectionId();
    if (!connId) {
      Toast.warn("请先选择数据源");
      return;
    }
    const hasTables = this.form.selectedTables.length > 0 || Boolean(this.form.tablePatterns.trim());
    if (this.form.options.mode === "guard" && !hasTables) {
      Toast.warn("持续守护模式请至少选择或填写一张目标表");
      return;
    }

    this.busyScan = true;
    this._syncScanBtnsDom();
    let updatedScan = false;
    try {
      const payload = this._buildPayload();
      const res = this.activityBar
        ? await this.activityBar.track(
            "扫描持锁会话",
            (taskOpts) => toolkitApi.scanKillLock(payload, taskOpts),
            { prefix: "kill_scan" }
          )
        : await toolkitApi.scanKillLock(payload, { taskId: createTaskId("kill_scan") });
      if (res.supported === false) {
        Toast.warn(res.message || "当前数据源不支持集群会话扫描");
        return;
      }
      this.scanResult = res;
      this.selectedSessionKeys = new Set(
        (res.sessions || []).filter((s) => s.can_terminate !== false).map((s) => s.session_key)
      );
      updatedScan = true;
      this._setStep(2);
      const cnt = Number(res.summary?.matched || 0);
      const isInc = this._isInceptorMode(res);
      Toast.success(
        isInc
          ? cnt > 0
            ? `扫描完成，命中 ${cnt} 条锁与事务`
            : "扫描完成，当前无阻塞锁与事务"
          : cnt > 0
          ? `扫描完成，命中 ${cnt} 个会话`
          : "扫描完成，当前无阻塞会话"
      );
    } catch (err) {
      if (!isAbortError(err)) {
        Toast.error(err.message || "扫描持锁会话失败");
      }
    } finally {
      this.busyScan = false;
      if (updatedScan) {
        this.render();
      } else {
        this._syncScanBtnsDom();
      }
    }
  }

  async handleExecute({ skipConfirm = false } = {}) {
    if (this.busyExec || this.busyScan) return;
    const conn = this._activeConnection();
    const connId = this.getActiveConnectionId();
    if (!connId) {
      Toast.warn("请先选择数据源");
      return;
    }
    const mode = this.form.options.mode;
    const isSingle = mode === "single";
    const isInceptor = this._isInceptorMode();
    const selectedCnt = this.selectedSessionKeys.size;
    if (isSingle && selectedCnt === 0) {
      Toast.warn(isInceptor ? "请至少勾选一条可终止的事务或查询" : "请至少勾选一个待终结会话");
      return;
    }

    const actionWord = isInceptor
      ? "终止事务 / 查询"
      : this.form.options.action_mode === "cancel"
      ? "取消查询"
      : "强杀会话";
    const targets = this.scanResult?.target_tables || [];
    const targetDesc = targets.length ? targets.join("、") : isInceptor ? "已选事务 / 查询" : "已选会话";
    if (!skipConfirm) {
      const confirmMsg = isSingle
        ? `将在「${conn?.name || connId}」对 ${selectedCnt} 个已选${isInceptor ? "目标" : "会话"}执行${actionWord}，全程写入不可变审计账本。`
        : `将在「${conn?.name || connId}」对 ${targetDesc} 启动持续守护清场（${actionWord} · 静默 ${this.form.options.quiet_seconds}s 释放 · 超时 ${this.form.options.max_timeout_sec}s），全程写入不可变审计账本。`;

      const confirmed = await Modal.confirm({
        title: isSingle ? `确认${actionWord}` : "启动持续守护清场",
        message: confirmMsg,
        confirmText: isSingle ? `执行${actionWord}` : "启动守护",
        cancelText: "取消",
        danger: true,
      });
      if (!confirmed) return;
    }

    const taskId = createTaskId("kill_exec");
    this._activeTaskId = taskId;
    this._activeAbortCtrl = new AbortController();
    this._teardownAbortedTaskId = "";
    this.busyExec = true;
    this._attachPageHideGuard();

    let lockConflictErr = null;
    try {
      this.liveProgress = {
        task_id: taskId,
        connection_name: conn?.name || connId,
        mode,
        action_mode: this.form.options.action_mode,
        target_tables: targets,
        status: "RUNNING",
        phase: "SCANNING",
        quiet_sec: 0,
        quiet_target_sec: Number(this.form.options.quiet_seconds || 10),
        max_timeout_sec: Number(this.form.options.max_timeout_sec || 300),
        poll_round: 0,
        reset_count: 0,
        total_killed: 0,
        total_gone: 0,
        total_failed: 0,
        last_loop_killed: 0,
        last_loop_matched: 0,
        last_event: isSingle ? "正在下发精准查杀指令…" : "正在连接集群并开启守护巡检…",
        active_nodes: [],
        events: [],
        started_at_ms: Date.now(),
        elapsed_ms: 0,
        cancelling: false,
      };

      this._setStep(3);
      this.render();
      this._startProgressPolling(taskId);

      const payload = this._buildPayload({ includeSelectedSessions: isSingle });
      const res = await toolkitApi.executeKillLock(payload, {
        taskId,
        signal: this._activeAbortCtrl.signal,
      });
      this._stopProgressPolling();
      this.execResult = {
        ...res,
        tool_id: TOOL_ID,
        connection_name: conn?.name || connId,
      };
      this._setStep(4);
      this.onRunCompleted?.(this.execResult);
      if (res.status === "SUCCESS") {
        Toast.success(mode === "guard" ? "目标表已清场释放" : "精准查杀已完成");
      } else if (res.status === "TIMEOUT") {
        Toast.warn(res.warning || "守护已达超时上限退出");
      } else if (res.status === "CANCELLED") {
        Toast.info("已停止守护并生成审计回执");
      } else {
        Toast.error(res.error || res.message || "清场存在异常，请查看回执");
      }
    } catch (err) {
      this._stopProgressPolling();
      if (isAbortError(err)) {
        Toast.info("已中止清场请求");
        this._setStep(2);
        this.onRunCompleted?.();
      } else if (err?.data?.code === "TABLE_LOCK_CONFLICT") {
        lockConflictErr = err;
        this._setStep(this.scanResult ? 2 : 1);
      } else if (err?.data?.run_id) {
        this.execResult = {
          ...err.data,
          tool_id: TOOL_ID,
          connection_name: conn?.name || connId,
        };
        this._setStep(4);
        this.onRunCompleted?.(this.execResult);
        Toast.error(err.message || "清场失败，已记录审计回执");
      } else {
        Toast.error(err.message || "清场执行失败");
        this._setStep(this.scanResult ? 2 : 1);
      }
    } finally {
      this._stopProgressPolling();
      this._detachPageHideGuard();
      this.busyExec = false;
      this._activeTaskId = "";
      this._activeAbortCtrl = null;
      this._teardownAbortedTaskId = "";
      this.render();
    }

    if (lockConflictErr) {
      const recovered = await confirmAndTerminateLockConflict(lockConflictErr);
      if (recovered) {
        return this.handleExecute({ skipConfirm: true });
      }
    }
  }

  _startProgressPolling(taskId) {
    this._stopProgressPolling();
    const poll = async () => {
      if (!this.busyExec || this._activeTaskId !== taskId || this._pollInFlight) return;
      this._pollInFlight = true;
      try {
        const res = await toolkitApi.getKillLockProgress(taskId);
        if (res?.found && res.progress && this.liveProgress && this._activeTaskId === taskId) {
          this.liveProgress = {
            ...this.liveProgress,
            ...res.progress,
            started_at_ms: this.liveProgress.started_at_ms,
            elapsed_ms: Math.max(0, Date.now() - this.liveProgress.started_at_ms),
            cancelling: this.liveProgress.cancelling,
          };
          this._patchStep3Progress();
        }
      } catch (_err) {
        // 轮询瞬时异常静默跳过
      } finally {
        this._pollInFlight = false;
      }
    };
    this._pollTimer = setInterval(poll, 360);
    this._elapsedTimer = setInterval(() => {
      if (this.step === 3 && this.liveProgress) {
        this.liveProgress.elapsed_ms = Math.max(0, Date.now() - this.liveProgress.started_at_ms);
        const metaEl = this._step3Refs?.metaEl || this.root.querySelector("#tkKillProgressMetaLine");
        if (metaEl) metaEl.textContent = this._formatProgressMeta(this.liveProgress);
        if (this._step3Refs?.timeoutFillEl && this.liveProgress.mode === "guard") {
          const elapsedPct = Math.min(
            100,
            Math.round(
              (Number(this.liveProgress.elapsed_ms || 0) /
                1000 /
                Math.max(1, Number(this.liveProgress.max_timeout_sec || 300))) *
                100
            )
          );
          this._step3Refs.timeoutFillEl.style.width = `${elapsedPct}%`;
        }
      }
    }, 450);
  }

  _formatProgressMeta(p) {
    const elapsedSec = Math.max(0.1, Number(p.elapsed_ms || 0) / 1000);
    const maxSec = Number(p.max_timeout_sec || 300);
    const roundTxt = p.poll_round ? `第 ${p.poll_round} 轮巡检 · ` : "";
    const resetTxt = p.reset_count > 0 ? ` · 重置 ${p.reset_count} 次` : "";
    return `${roundTxt}已耗时 ${formatDurationCompact(elapsedSec * 1000)} / 上限 ${formatSecLabel(maxSec)}${resetTxt}`;
  }

  async _handleStopGuard() {
    if (!this.busyExec || !this._activeTaskId) return;
    const taskId = this._activeTaskId;
    if (this.liveProgress) {
      this.liveProgress.cancelling = true;
      this._patchStep3Progress();
    }
    const [cancelRes, abortRes] = await Promise.allSettled([
      tasksApi.cancel(taskId),
      toolkitApi.abortTask(taskId),
    ]);
    if (cancelRes.status === "fulfilled" || abortRes.status === "fulfilled") {
      Toast.info("正在安全停止守护并封存回执…");
    } else {
      this._activeAbortCtrl?.abort();
    }
  }

  // ==================== 按需 Apple Sheet 弹窗 ====================

  _openSessionDetailModal(sess) {
    const isIncKind = isInceptorTargetKind(sess.target_kind);
    const isInc = this._isInceptorMode() || isIncKind;
    const nodeName = sess.coorname || sess.node_name || (isInc ? "Inceptor-HS2" : "local");
    const targetId = isInc ? String(sess.target_id || sess.pid || "-") : String(sess.pid ?? "-");
    const kindInfo = isIncKind ? inceptorKindMeta(sess.target_kind) : null;
    const uname = sess.usename || sess.username || "-";
    const cip = sess.client_ip || sess.client_addr || "local";
    const lockModes = sess.lock_modes?.length ? sess.lock_modes : sess.lock_mode ? [sess.lock_mode] : [];
    const rawQuery = sess.query || sess.query_text || "";
    const canTerm = sess.can_terminate !== false;

    const sqlText = [
      isInc
        ? `-- 节点: ${nodeName} | 类型: ${kindInfo?.label || "-"} | 标识: ${targetId} | 用户: ${uname} | 客户端: ${cip}`
        : `-- 目标节点: ${nodeName} | PID: ${sess.pid} | 用户: ${uname} | IP: ${cip}`,
      `-- 状态: ${sess.state || "-"} | 耗时: ${sess.duration_sec || 0}s | 匹配方式: ${sess.match_source || "-"}`,
      lockModes.length ? `-- 持有/等待锁: ${lockModes.join(", ")}` : null,
      !canTerm ? "-- 权限/类型说明: 仅诊断记录（无关联可终止事务号或查询 ID，不执行 UNLOCK TABLE）" : null,
      "",
      isInc ? "-- [待下发终止 SQL]" : "-- [待下发查杀 SQL]",
      sess.preview_sql || (canTerm ? "-- (无)" : "-- (仅诊断，无自动终止语句)"),
      "",
      "-- [原会话查询 SQL]",
      rawQuery || "-- (空)",
    ]
      .filter((x) => x !== null)
      .join("\n");

    const box = new SqlCodeBox({
      title: isInc ? `${nodeName} · ${kindInfo?.label || "目标"} ${targetId}` : `${nodeName} · PID ${sess.pid}`,
      filename: isInc ? `inceptor_${targetId}.sql` : `session_${sess.pid}.sql`,
      downloadLabel: ".sql",
      readOnly: true,
      placeholder: "会话锁详情与待下发终止 SQL（只读）",
      minHeight: "230px",
      value: sqlText,
    });

    const footerBtns = [];
    if (sess.preview_sql) {
      footerBtns.push(
        el("button", {
          type: "button",
          className: "mac-btn",
          text: isInc ? "复制终止 SQL" : "复制查杀 SQL",
          onClick: async () => {
            await copyText(sess.preview_sql || "");
            Toast.success(isInc ? "已复制终止 SQL" : "已复制查杀 SQL");
          },
        })
      );
    }
    footerBtns.push(
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "关闭",
        onClick: () => Modal.close("close"),
      })
    );

    Modal.open({
      title: isInc ? `诊断详情 · ${kindInfo?.label || "目标"} ${targetId}` : `会话详情 · PID ${sess.pid}`,
      width: "min(640px, 94vw)",
      body: el("div", { className: "tk-sheet-stack" }, box.root),
      footer: footerBtns,
    });
  }

  _openPresetsModal() {
    const bodyEl = el("div", { className: "tk-sheet-stack" });

    const renderBody = () => {
      const presets = (this.getPresets() || []).filter((p) => p.tool_id === TOOL_ID);
      const nameInput = el("input", {
        className: "mac-input",
        style: { flex: "1", minWidth: "160px" },
        placeholder: "新清场模板名称…",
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
                tool_id: TOOL_ID,
                name,
                connection_id: this.getActiveConnectionId(),
                config: {
                  selected_tables: this.form.selectedTables,
                  table_patterns: this.form.tablePatterns,
                  options: this.form.options,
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
              const tbls = [...(cfg.selected_tables || []), ...splitCsvTokens(cfg.table_patterns)];
              const modeTxt = cfg.options?.mode === "single" ? "单次查杀" : `守护 ${cfg.options?.quiet_seconds || 10}s`;
              return el(
                "div",
                { className: "tk-inset-row tk-row-between" },
                el(
                  "div",
                  { className: "tk-receipt-row-meta" },
                  el("div", { className: "tk-receipt-tbl", text: p.name }),
                  el("div", { className: "tk-muted-line", text: `${tbls.length} 表 · ${modeTxt}` })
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
                      if (cfg.options) this.form.options = { ...defaultKillOptions(), ...cfg.options };
                      if (p.connection_id) this.onSyncTreeSelection(p.connection_id, this.form.selectedTables);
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
        : el("div", { className: "tk-muted-line", text: "当前工作区暂无已保存的表锁清场模板。" });

      clearEl(bodyEl, saveRow, listEl);
    };

    renderBody();
    Modal.open({
      title: "表锁清场模板",
      width: "min(500px, 92vw)",
      body: bodyEl,
      footer: [
        el("button", { type: "button", className: "mac-btn mac-btn-primary", text: "完成", onClick: () => Modal.close("done") }),
      ],
    });
  }

  _openStrategyModal() {
    const opts = this.form.options;
    const isInceptor = this._isInceptorConn(this._activeConnection());

    const mkSelect = (label, ariaLabel, key, choices) => {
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

    const mkSwitch = (label, key) =>
      el(
        "label",
        { className: "tk-inset-row tk-sheet-row", style: { cursor: "pointer" } },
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

    const mkCsvRow = (label, key, placeholder) =>
      el(
        "div",
        { className: "tk-inset-row tk-sheet-row" },
        el("span", { className: "tk-sheet-row-label", text: label }),
        el("input", {
          className: "mac-input tk-sheet-select mono",
          placeholder,
          value: (opts[key] || []).join(", "),
          onInput: (e) => {
            opts[key] = splitCsvTokens(e.target.value);
          },
          onBlur: () => this.render(),
        })
      );

    const minDurInput = el("input", {
      type: "number",
      min: "0",
      max: "86400",
      className: "mac-input tk-sheet-num",
      value: String(opts.min_duration_sec || 0),
      onBlur: (e) => {
        opts.min_duration_sec = Math.max(0, Math.min(86400, Math.round(Number(e.target.value) || 0)));
        e.target.value = String(opts.min_duration_sec);
        this.render();
      },
    });

    const coreGroup = el(
      "div",
      { className: "tk-inset-group" },
      !isInceptor
        ? mkSelect("查杀动作", "会话查杀动作类型", "action_mode", [
            ["terminate", "强杀会话 (pg_terminate_backend)"],
            ["cancel", "温和取消查询 (pg_cancel_backend)"],
          ])
        : null,
      mkSelect("SQL 匹配精度", "SQL 表名匹配精度", "match_mode", [
        ["word_boundary", "精准词边界匹配（推荐）"],
        ["fuzzy_ilike", "兼容原版模糊包含 (ILIKE)"],
      ]),
      !isInceptor ? mkSwitch("仅限当前数据库 (current_database)", "same_database_only") : null,
      !isInceptor ? mkSwitch("包含无锁空闲连接 (state = idle)", "include_idle") : null,
      el(
        "div",
        { className: "tk-inset-row tk-sheet-row" },
        el("span", { className: "tk-sheet-row-label", text: "全库扫描最小时长 (秒)" }),
        minDurInput
      )
    );

    const whitelistGroup = el(
      "div",
      { className: "tk-inset-group" },
      mkCsvRow("保护用户白名单", "exclude_users", isInceptor ? "如 hive, admin" : "如 rdsadmin, monitor"),
      !isInceptor ? mkCsvRow("保护应用名白名单", "exclude_apps", "如 Data.O.G, pg_dump") : null,
      mkCsvRow("保护客户端 IP", "exclude_ips", "如 10.20.0.1")
    );

    Modal.open({
      title: "清场高级策略",
      width: "min(520px, 92vw)",
      body: el("div", { className: "tk-sheet-stack" }, coreGroup, whitelistGroup),
      footer: [
        el("button", {
          type: "button",
          className: "mac-btn",
          text: "恢复默认",
          onClick: () => {
            const keepMode = opts.mode;
            const keepSim = opts.simulate_demo;
            this.form.options = { ...defaultKillOptions(), mode: keepMode, simulate_demo: keepSim };
            Modal.close("reset");
            this.render();
            Toast.info("已恢复默认清场策略");
          },
        }),
        el("button", { type: "button", className: "mac-btn mac-btn-primary", text: "完成", onClick: () => Modal.close("done") }),
      ],
    });
  }

  // ==================== 顶部静谧 4 步指示器 ====================

  _renderStepper() {
    const steps = [
      [1, "选定目标"],
      [2, "核对会话"],
      [3, "守护清场"],
      [4, "完成回执"],
    ];
    const children = [];
    steps.forEach(([num, label], idx) => {
      const isActive = this.step === num;
      const isDone = this.step > num;
      const clickable = !this.busyExec && ((num === 1 && this.step !== 1) || (num === 2 && Boolean(this.scanResult)));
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
    return el("nav", { className: "tk-stepper", "aria-label": "表锁清场步骤" }, children);
  }

  // ==================== 第 1 步：选定目标 ====================

  _renderStep1(animate = false) {
    const conn = this._activeConnection();
    const isSqlite = this._isSqliteConn(conn);
    const isInceptor = this._isInceptorConn(conn);
    const opts = this.form.options;
    const isGuard = opts.mode === "guard";
    const hasTables = this.form.selectedTables.length > 0 || Boolean(this.form.tablePatterns.trim());
    const canScan = Boolean(conn) && !this.busyScan && (!isGuard || hasTables) && (!isSqlite || opts.simulate_demo);

    const patternInput = el("input", {
      id: "tkKillTableInput",
      className: "tk-chip-inline-input mono",
      placeholder: isGuard
        ? this.form.selectedTables.length
          ? "继续追加表名…"
          : isInceptor
          ? "在左侧勾选，或输入表名（如 dw.fact_sales）"
          : "在左侧勾选，或输入表名（如 rdam.fact_sales）"
        : isInceptor
        ? "可选输入表名，留空扫描全库锁与事务…"
        : "可选输入表名，留空扫描全库阻塞会话…",
      value: this.form.tablePatterns,
      onInput: (e) => {
        this.form.tablePatterns = e.target.value;
        const btn = this.root.querySelector("#tkKillScanBtn");
        if (btn) {
          const okTbl = this.form.selectedTables.length > 0 || Boolean(this.form.tablePatterns.trim());
          btn.disabled = !(Boolean(conn) && !this.busyScan && (!isGuard || okTbl) && (!isSqlite || opts.simulate_demo));
        }
      },
    });

    const mkModeCard = (modeVal, glyph, title, sub) => {
      const active = opts.mode === modeVal;
      return el(
        "button",
        {
          type: "button",
          className: `tk-mode-card ${active ? "is-active" : ""}`.trim(),
          onClick: () => {
            if (opts.mode !== modeVal) {
              opts.mode = modeVal;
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

    const quietPills = [5, 10, 15, 30].map((sec) =>
      el("button", {
        type: "button",
        className: `tk-quick-btn tabular-nums ${opts.quiet_seconds === sec ? "is-active" : ""}`.trim(),
        text: `${sec}s`,
        onClick: () => {
          opts.quiet_seconds = sec;
          this.render();
        },
      })
    );

    const timeoutPills = [60, 300, 600].map((sec) =>
      el("button", {
        type: "button",
        className: `tk-quick-btn tabular-nums ${opts.max_timeout_sec === sec ? "is-active" : ""}`.trim(),
        text: formatSecLabel(sec),
        onClick: () => {
          opts.max_timeout_sec = sec;
          this.render();
        },
      })
    );

    const customDot = this._hasCustomStrategy() ? el("span", { className: "tk-accent-dot" }) : null;
    const actionFoot = opts.action_mode === "cancel" ? "温和取消查询" : "跨 CN 强杀会话";
    const dialectFoot = !conn
      ? "请先在右上角选择数据源"
      : isSqlite
      ? opts.simulate_demo
        ? "DWS 双 CN 仿真演练 · 不会影响真实库"
        : "SQLite 无集群会话 · 可开启上方仿真演练"
      : isInceptor
      ? `${conn.dialect?.display_name || conn.db_type} · 锁与事务诊断 · 终止事务 / 查询`
      : `${conn.dialect?.display_name || conn.db_type} · ${actionFoot}`;

    return el(
      "section",
      { className: `tk-apple-card ${animate ? "tk-stage-enter" : ""}`.trim() },
      el(
        "div",
        { className: "tk-card-header" },
        el("h2", { className: "tk-stage-title", text: isInceptor ? "锁与事务诊断" : "表锁清场" }),
        el(
          "div",
          { className: "tk-row" },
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
                : isGuard
                ? "在左侧目录树勾选"
                : "可留空扫全库",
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

        // 行 2：清场方式
        el(
          "div",
          { className: "tk-inset-row" },
          el("div", { className: "tk-field-label", text: isInceptor ? "处置方式" : "清场方式", style: { marginBottom: "8px" } }),
          el(
            "div",
            { className: "tk-mode-grid" },
            mkModeCard(
              "guard",
              "◉",
              "持续守护清场",
              isInceptor
                ? `循环清理事务与查询 · 静默 ${opts.quiet_seconds}s 释放`
                : `循环查杀 · 静默 ${opts.quiet_seconds}s 释放`
            ),
            mkModeCard(
              "single",
              "⚡",
              isInceptor ? "单次诊断与终止" : "单次精准查杀",
              isInceptor ? "查看锁记录 · 终止事务 / 查询" : "勾选指定会话 · 立即终结"
            )
          )
        ),

        // 行 3：静默与超时快捷胶囊（仅守护模式）
        isGuard
          ? el(
              "div",
              { className: "tk-inset-row tk-row-between" },
              el("span", { className: "tk-field-label", text: "静默释放判定" }),
              el("div", { className: "tk-row" }, quietPills)
            )
          : null,
        isGuard
          ? el(
              "div",
              { className: "tk-inset-row tk-row-between" },
              el("span", { className: "tk-field-label", text: "最大超时兜底" }),
              el("div", { className: "tk-row" }, timeoutPills)
            )
          : null,

        // 离线 SQLite 沙箱专用演练开关
        isSqlite
          ? el(
              "label",
              { className: "tk-inset-row tk-row-between", style: { cursor: "pointer" } },
              el(
                "div",
                { className: "tk-row" },
                el("span", { className: "tk-field-label", text: "DWS 双 CN 仿真演练" }),
                el("span", { className: "tk-pill is-primary", text: "离线体验" })
              ),
              el("input", {
                id: "tkKillSimToggle",
                type: "checkbox",
                checked: Boolean(opts.simulate_demo),
                onChange: (e) => {
                  opts.simulate_demo = Boolean(e.target.checked);
                  if (opts.simulate_demo && !this.form.selectedTables.length && !this.form.tablePatterns.trim()) {
                    this.form.tablePatterns = "rdam.fact_sales";
                  }
                  this.render();
                },
              })
            )
          : null
      ),

      el(
        "div",
        { className: "tk-card-footer" },
        el("span", { className: "tk-muted-line", text: dialectFoot }),
        el("button", {
          id: "tkKillScanBtn",
          type: "button",
          className: "mac-btn mac-btn-primary tk-cta-primary",
          disabled: !canScan,
          text: this.busyScan ? "扫描中…" : isInceptor ? "扫描锁与事务 →" : "扫描持锁会话 →",
          onClick: () => this.handleScan(),
        })
      )
    );
  }

  // ==================== 第 2 步：核对会话 ====================

  _renderStep2(animate = false) {
    const sr = this.scanResult;
    if (!sr) {
      this._setStep(1);
      return this._renderStep1(animate);
    }
    const sessions = sr.sessions || [];
    const sum = sr.summary || {};
    const isGuard = this.form.options.mode === "guard";
    const isInceptor = this._isInceptorMode(sr);
    const selectedCnt = sessions.filter(
      (s) => s.can_terminate !== false && this.selectedSessionKeys.has(s.session_key)
    ).length;
    const nodesCnt = (sum.nodes || []).length;

    const filterNoteParts = [];
    if (sum.ignored_self) filterNoteParts.push(`保护 ${sum.ignored_self} 个自身会话`);
    if (sum.ignored_whitelist) filterNoteParts.push(`保护 ${sum.ignored_whitelist} 个白名单`);
    if (sum.ignored_idle) filterNoteParts.push(`忽略 ${sum.ignored_idle} 个无锁空闲连接`);

    const rows = sessions.length
      ? sessions.map((s) => {
          const canTerminate = s.can_terminate !== false;
          const checked = canTerminate && this.selectedSessionKeys.has(s.session_key);
          const isLock = Boolean(s.is_holding_lock);
          const isIdleTx = String(s.state || "").toLowerCase().includes("in transaction");
          const targetKind = String(s.target_kind || "").trim().toLowerCase();
          const isIncKind = isInceptorTargetKind(targetKind);
          const targetId = String(s.target_id || "").trim();
          const kindMeta = isIncKind ? inceptorKindMeta(targetKind, isLock || Boolean(s.is_waiting_lock)) : null;

          const dotTone =
            isInceptor && kindMeta ? kindMeta.tone : isLock ? "error" : isIdleTx ? "warning" : "primary";
          const lockModeTxt = (s.lock_modes?.[0] || s.lock_mode || "真实持锁").replace(/Lock$/, "");
          const badgeText = isInceptor
            ? kindMeta
              ? kindMeta.label
              : lockModeTxt
            : isLock
            ? lockModeTxt
            : isIdleTx
            ? "事务未提交"
            : s.match_source === "SQL"
            ? "SQL 命中"
            : "活跃查询";
          const badgeTone = isInceptor
            ? kindMeta?.tone || (isLock ? "error" : "primary")
            : isLock
            ? "error"
            : isIdleTx
            ? "warning"
            : "primary";

          const nodeLabel = s.coorname || s.node_name || (isInceptor ? "Inceptor-HS2" : "local");
          const idDisplay = isInceptor && targetId ? targetId : String(s.pid ?? "-");
          const uname = s.usename || s.username || "-";
          const cip = s.client_ip || s.client_addr || "local";
          const queryPreview = s.short_query || s.query_text || s.query || "(无查询文本)";

          return el(
            "div",
            { className: `tk-inset-row tk-check-row ${!canTerminate ? "is-blocked" : ""}`.trim() },
            el(
              "div",
              { className: "tk-check-left" },
              !isGuard
                ? el("input", {
                    type: "checkbox",
                    checked,
                    disabled: !canTerminate,
                    "aria-label": `选择 ${nodeLabel} ${idDisplay}`,
                    onChange: (e) => {
                      if (!canTerminate) return;
                      if (e.target.checked) this.selectedSessionKeys.add(s.session_key);
                      else this.selectedSessionKeys.delete(s.session_key);
                      this.render();
                    },
                  })
                : el("span", { className: `tk-dot is-${dotTone}`, style: { marginTop: "5px" } }),
              el(
                "div",
                { className: "tk-check-meta" },
                el(
                  "div",
                  { className: "tk-check-title-line" },
                  el("span", {
                    className: "tk-check-name mono",
                    text: `${nodeLabel} · ${idDisplay}`,
                  }),
                  el("span", {
                    className: "tk-muted-tag",
                    text: `${uname} @ ${cip}${s.duration_sec ? ` · ${s.duration_sec}s` : ""}`,
                  })
                ),
                el("div", {
                  className: "tk-check-sub mono tk-session-sql",
                  title: s.query || s.query_text || "",
                  text: queryPreview,
                })
              )
            ),
            el(
              "div",
              { className: "tk-check-right" },
              el("span", { className: `tk-pill is-${badgeTone}`, text: badgeText }),
              !canTerminate ? el("span", { className: "tk-pill is-neutral", text: "仅诊断" }) : null,
              el("button", {
                type: "button",
                className: "mac-btn btn-xs",
                text: "详情",
                onClick: () => this._openSessionDetailModal(s),
              })
            )
          );
        })
      : [
          el(
            "div",
            { className: "tk-inset-row tk-receipt-empty" },
            el("span", {
              className: "tk-muted-line",
              text: isGuard
                ? `当前无阻塞${isInceptor ? "锁与事务" : "进程"}，启动后将连续静默守护 ${this.form.options.quiet_seconds} 秒确认无新阻塞。`
                : isInceptor
                ? "当前未检测到阻塞锁、事务或活跃查询。"
                : "当前未检测到阻塞或活跃目标会话。",
            })
          ),
        ];

    const primaryText = isGuard
      ? `启动守护清场 (${this.form.options.quiet_seconds}s) →`
      : isInceptor
      ? `终止已选 (${selectedCnt}) →`
      : `终结已选 (${selectedCnt}) →`;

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
          el("h2", { className: "tk-stage-title", text: isInceptor ? "核对锁与事务" : "核对持锁会话" })
        ),
        el(
          "div",
          { className: "tk-row" },
          sr.simulated ? el("span", { className: "tk-pill is-primary", text: "仿真数据" }) : null,
          el("button", {
            id: "tkKillRescanBtn",
            type: "button",
            className: "mac-btn btn-xs",
            disabled: this.busyScan,
            text: this.busyScan ? "扫描中…" : "重新扫描",
            onClick: () => this.handleScan(),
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
          el("div", { className: "tk-kpi-label", text: isInceptor ? "命中记录" : "命中进程" }),
          el("div", { className: "tk-kpi-val tabular-nums", text: `${sessions.length} ${isInceptor ? "条" : "个"}` })
        ),
        el(
          "div",
          { className: "tk-kpi-tile is-left" },
          el("div", { className: "tk-kpi-label", text: isInceptor ? "可终止目标" : "真实持锁" }),
          el("div", {
            className: "tk-kpi-val tabular-nums",
            text: isInceptor
              ? `${sessions.filter((s) => s.can_terminate !== false).length} 个`
              : `${sum.holding_lock || 0} 个`,
          })
        ),
        el(
          "div",
          { className: "tk-kpi-tile is-left" },
          el("div", { className: "tk-kpi-label", text: "涉及节点" }),
          el("div", { className: "tk-kpi-val tabular-nums", text: `${nodesCnt} 节点` })
        )
      ),

      ...(sr.warnings || []).map((w) => el("div", { className: "tk-inline-alert is-warning", text: w })),

      el("div", { className: "tk-inset-group" }, rows),

      filterNoteParts.length
        ? el("div", { className: "tk-muted-line", text: `安全过滤：${filterNoteParts.join(" · ")}` })
        : null,

      el(
        "div",
        { className: "tk-card-footer" },
        el("span", {
          className: "tk-muted-line",
          text: isInceptor
            ? "ABORT TRANSACTIONS / KILL QUERY · 不可变 SHA-256 存证"
            : `${this.form.options.action_mode === "cancel" ? "pg_cancel_backend" : "pg_terminate_backend"} · 不可变 SHA-256 存证`,
        }),
        el("button", {
          id: "tkKillExecuteBtn",
          type: "button",
          className: "mac-btn mac-btn-primary tk-cta-primary",
          disabled: !isGuard && selectedCnt === 0,
          text: primaryText,
          onClick: () => this.handleExecute(),
        })
      )
    );
  }

  // ==================== 第 3 步：苹果风格静默清场进度（零闪烁原地更新） ====================

  _patchStep3Progress() {
    const refs = this._step3Refs;
    const p = this.liveProgress;
    if (!refs || !refs.section?.isConnected || !p) return;

    const quietTarget = Math.max(1, Number(p.quiet_target_sec || 10));
    const quietSec = Math.max(0, Math.min(quietTarget, Number(p.quiet_sec || 0)));
    const isKilling = p.phase === "KILLING" || (p.last_loop_killed > 0 && quietSec === 0);
    const pct = p.mode === "guard" ? Math.round((quietSec / quietTarget) * 100) : 65;

    const dashOffset = refs.circ * (1 - pct / 100);
    const fgToneClass = isKilling ? "is-warning" : quietSec > 0 ? "is-success" : "";
    refs.ringSvg.setAttribute("aria-label", `静默进度 ${quietSec} / ${quietTarget} 秒`);
    refs.ringFg.setAttribute("stroke-dashoffset", dashOffset.toFixed(2));
    refs.ringFg.setAttribute("class", `tk-ring-fg ${fgToneClass}`.trim());

    const centerMain = p.mode === "guard" ? `${quietSec} / ${quietTarget}s` : `${p.total_killed || 0}`;
    const centerSub = p.cancelling
      ? "正在停止"
      : isKilling
      ? "补刀击杀中"
      : p.mode === "guard"
      ? "连续静默"
      : "已终结";
    if (refs.centerMainEl.textContent !== centerMain) refs.centerMainEl.textContent = centerMain;
    if (refs.centerSubEl.textContent !== centerSub) refs.centerSubEl.textContent = centerSub;

    const nextDotCls = `tk-dot is-${isKilling ? "warning" : "success"} tk-pulse-soft`;
    if (refs.nowDotEl.className !== nextDotCls) refs.nowDotEl.className = nextDotCls;
    const nowTxt = p.cancelling ? "正在安全停止守护并封存回执…" : p.last_event || "正在守护清场…";
    if (refs.nowTextEl.textContent !== nowTxt) refs.nowTextEl.textContent = nowTxt;
    if (refs.nowTextEl.title !== nowTxt) refs.nowTextEl.title = nowTxt;

    const metaTxt = this._formatProgressMeta(p);
    if (refs.metaEl.textContent !== metaTxt) refs.metaEl.textContent = metaTxt;

    const isGuard = p.mode === "guard";
    refs.timeoutBarEl.hidden = !isGuard;
    if (isGuard) {
      const elapsedPct = Math.min(
        100,
        Math.round((Number(p.elapsed_ms || 0) / 1000 / Math.max(1, Number(p.max_timeout_sec || 300))) * 100)
      );
      refs.timeoutFillEl.style.width = `${elapsedPct}%`;
    }

    const pillCount = isGuard ? Math.min(15, quietTarget) : 0;
    const quietKey = `${isGuard ? 1 : 0}:${quietTarget}:${pillCount}`;
    if (refs.quietKey !== quietKey) {
      refs.quietKey = quietKey;
      refs.quietPills = [];
      for (let i = 0; i < pillCount; i += 1) {
        const threshold = Math.ceil(((i + 1) * quietTarget) / pillCount);
        refs.quietPills.push({
          threshold,
          el: el("span", { className: "tk-day-pill tabular-nums", text: `${threshold}s` }),
        });
      }
      refs.quietTrackEl.hidden = pillCount === 0;
      clearEl(
        refs.quietTrackEl,
        refs.quietPills.map((item) => item.el)
      );
    }
    for (const item of refs.quietPills) {
      const done = quietSec >= item.threshold;
      const current = !done && quietSec === item.threshold - 1 && !isKilling;
      const nextCls = `tk-day-pill tabular-nums ${done ? "is-done" : current ? "is-current" : ""}`.trim();
      if (item.el.className !== nextCls) item.el.className = nextCls;
    }

    const k1 = `${p.total_killed || 0}`;
    const k2 = `${p.last_loop_matched || 0}`;
    const k3 = `${(p.total_gone || 0) + (p.total_failed || 0)}`;
    if (refs.kpiKilledEl.textContent !== k1) refs.kpiKilledEl.textContent = k1;
    if (refs.kpiMatchedEl.textContent !== k2) refs.kpiMatchedEl.textContent = k2;
    if (refs.kpiSkippedEl.textContent !== k3) refs.kpiSkippedEl.textContent = k3;

    const isIncMode = this._isInceptorMode();
    const events = (p.events || []).slice(0, 12);
    refs.eventListEl.hidden = events.length === 0;
    const evSig = events
      .map((ev) => {
        const evInc = isIncMode || isInceptorTargetKind(ev.target_kind);
        const keyId = evInc && ev.target_id ? ev.target_id : ev.pid ?? "";
        return `${ev.time || ""}|${ev.coorname || ""}|${keyId}|${ev.status || ""}`;
      })
      .join("\n");
    if (refs.eventSig !== evSig) {
      const prevScroll = refs.eventListEl.scrollTop;
      refs.eventSig = evSig;
      const eventRows = events.map((ev) => {
        const tone = ev.status === "SUCCESS" ? "success" : ev.status === "SKIPPED" ? "warning" : "error";
        const sym = ev.status === "SUCCESS" ? "✓" : ev.status === "SKIPPED" ? "↷" : "!";
        const label = ev.status === "SUCCESS" ? "已终结" : ev.status === "SKIPPED" ? "已退出" : "异常";
        const evInc = isIncMode || isInceptorTargetKind(ev.target_kind);
        const evId = evInc && ev.target_id ? String(ev.target_id) : String(ev.pid ?? "");
        const evNode = ev.coorname || (evInc ? "Inceptor-HS2" : "local");
        return el(
          "div",
          { className: "tk-inset-row tk-queue-row" },
          el(
            "div",
            { className: "tk-queue-row-main" },
            el("span", { className: `tk-queue-icon is-${tone}`, text: sym }),
            el("span", { className: "tk-muted-tag mono", text: ev.time || "" }),
            el("span", { className: "mono tk-queue-row-name", text: `${evNode} · ${evId}` }),
            el("span", { className: "tk-muted-line tk-queue-row-name", text: `${ev.usename || "-"}@${ev.client_ip || "local"}` })
          ),
          el("span", { className: `tk-pill is-${tone}`, text: label })
        );
      });
      clearEl(refs.eventListEl, eventRows);
      refs.eventListEl.scrollTop = prevScroll;
    }

    refs.stopBtn.disabled = Boolean(p.cancelling);
    const stopTxt = p.cancelling ? "正在停止…" : "停止守护";
    if (refs.stopBtn.textContent !== stopTxt) refs.stopBtn.textContent = stopTxt;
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
      { class: "tk-ring-svg", viewBox: "0 0 144 144", "aria-label": "静默进度" },
      svgEl("circle", { class: "tk-ring-bg", cx: "72", cy: "72", r: String(r) }),
      ringFg
    );

    const centerMainEl = el("span", { className: "tk-ring-pct tabular-nums", text: "0" });
    const centerSubEl = el("span", { className: "tk-ring-steps", text: "连续静默" });
    const nowDotEl = el("span", { className: "tk-dot is-success tk-pulse-soft" });
    const nowTextEl = el("span", { className: "tk-progress-now-label", text: "正在守护清场…" });
    const metaEl = el("div", {
      id: "tkKillProgressMetaLine",
      className: "tk-muted-line tabular-nums tk-progress-meta",
      text: "",
    });
    const timeoutFillEl = el("div", { className: "tk-timeout-fill", style: { width: "0%" } });
    const timeoutBarEl = el("div", { className: "tk-timeout-bar" }, timeoutFillEl);
    const quietTrackEl = el("div", { className: "tk-day-track" });
    const kpiKilledEl = el("div", { className: "tk-kpi-val tabular-nums", text: "0" });
    const kpiMatchedEl = el("div", { className: "tk-kpi-val tabular-nums", text: "0" });
    const kpiSkippedEl = el("div", { className: "tk-kpi-val tabular-nums", text: "0" });
    const eventListEl = el("div", { className: "tk-inset-group tk-live-event-list" });
    const stopBtn = el("button", {
      id: "tkKillStopBtn",
      type: "button",
      className: "mac-btn",
      text: "停止守护",
      onClick: () => this._handleStopGuard(),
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
          el("div", { className: "tk-ring-center" }, centerMainEl, centerSubEl)
        ),
        el("div", { className: "tk-progress-now" }, nowDotEl, nowTextEl),
        metaEl,
        timeoutBarEl,
        quietTrackEl
      ),
      el(
        "div",
        { className: "tk-kpi-3" },
        el("div", { className: "tk-kpi-tile" }, el("div", { className: "tk-kpi-label", text: "累计终结" }), kpiKilledEl),
        el("div", { className: "tk-kpi-tile" }, el("div", { className: "tk-kpi-label", text: "本轮命中" }), kpiMatchedEl),
        el("div", { className: "tk-kpi-tile" }, el("div", { className: "tk-kpi-label", text: "跳过 / 异常" }), kpiSkippedEl)
      ),
      eventListEl,
      el("div", { className: "tk-progress-foot" }, stopBtn)
    );

    this._step3Refs = {
      section,
      circ,
      ringSvg,
      ringFg,
      centerMainEl,
      centerSubEl,
      nowDotEl,
      nowTextEl,
      metaEl,
      timeoutBarEl,
      timeoutFillEl,
      quietTrackEl,
      quietKey: "",
      quietPills: [],
      kpiKilledEl,
      kpiMatchedEl,
      kpiSkippedEl,
      eventListEl,
      eventSig: "",
      stopBtn,
    };

    return section;
  }

  // ==================== 第 4 步：完成回执 ====================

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
      onNewJob: () => {
        this._setStep(1);
        this.render();
      },
      onOpenHistory: (runId) => this.onOpenAuditDetail?.(runId),
    });
  }

  render() {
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
