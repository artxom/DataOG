/**
 * 「新建迁移」渐进聚焦四步向导视图 (views/wizard_view.js)
 * 1. 选定对象 -> 2. 体检与映射 -> 3. 零闪烁实时 SSE 环形执行进度 -> 4. Apple Pay 完成回执与一键轧差
 *
 * 零卡顿/零假死工程铁律：
 * - 体检支持 AbortController 取消与实时耗时提示；第 2 步切换写入策略/性能预设 0ms 即时响应；
 * - 启动迁移采用后台异步引导，点击后 <30ms 切入执行页；
 * - 第 3 步采用原地 DOM 增量更新（永不重建按钮与 SVG），由 SSE 实时流 + 自动降级串行轮询 + 独立 250ms 本地时钟驱动。
 * 100% 零 innerHTML，所有 SVG 均通过 createElementNS 安全构造。
 */

import { clearEl, el } from "/js/core/dom.js";
import { Modal } from "/js/ui/modal.js";
import { Toast } from "/js/ui/toast.js";
import { isAbortError, migratorApi } from "../api.js";
import {
  openAdvancedSheet,
  openCompareImportSheet,
  openDiagnosticLogSheet,
  openMappingSheet,
  openSqlProofSheet,
  tierTagClass,
} from "./sheets.js";

const SVG_NS = "http://www.w3.org/2000/svg";

function svgEl(tag, attrs = {}, children = []) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v !== undefined && v !== null) node.setAttribute(k, String(v));
  }
  for (const ch of children) {
    if (ch) node.appendChild(ch);
  }
  return node;
}

function fmtRows(n) {
  const num = Number(n || 0);
  if (num >= 100000000) return `${(num / 100000000).toFixed(2)} 亿`;
  if (num >= 10000) return `${(num / 10000).toFixed(num >= 1000000 ? 0 : 1)} 万`;
  return num.toLocaleString();
}

function fmtSpeed(mbPerSec) {
  const v = Number(mbPerSec || 0);
  if (!Number.isFinite(v) || v <= 0) return "0.0 MB/s";
  if (v < 0.1) return `${(v * 1024).toFixed(1)} KB/s`;
  if (v < 10) return `${v.toFixed(2)} MB/s`;
  return `${v.toFixed(1)} MB/s`;
}

function shortEngineLabel(raw) {
  const txt = String(raw || "");
  if (!txt) return "内置通道";
  if (txt.includes("降级")) return "内置降级";
  if (txt.includes("Tier 0") || txt.includes("库内直传")) return "库内直传";
  if (txt.includes("Rust") && txt.includes("COPY")) return "Rust COPY";
  if (txt.includes("Rust") && txt.includes("Inceptor")) return "Rust Inceptor";
  if (txt.includes("Rust") && txt.includes("Stream Load")) return "Rust Stream";
  if (txt.includes("Rust")) return "Rust 极速";
  if (txt.includes("JDBC")) return "JDBC Batch";
  if (txt.includes("Stream Load")) return "Stream Load";
  if (txt.includes("归档")) return "原子归档";
  return txt.length > 10 ? "内置通道" : txt;
}

function formatConnOptionLabel(c) {
  const name = String(c.name || c.connection_id || "");
  const dbType = String(c.db_type || "").trim();
  const hasType = dbType && name.toLowerCase().includes(dbType.toLowerCase());
  const base = hasType || !dbType ? name : `${name} (${dbType})`;
  return `${base} · ${c.env_tier || "未定级"}${c.write_locked ? " 🔒" : ""}`;
}

function fmtDuration(ms) {
  const sec = Math.max(0, Math.floor(Number(ms || 0) / 1000));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  if (h > 0) {
    return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

export class WizardView {
  constructor(hooks) {
    this.hooks = hooks;
    this.root = el("div", { className: "dm-scroll" });
    this.stage = el("div", { className: "dm-stage" });
    this.root.appendChild(this.stage);

    this.step = 1; // 1 | 2 | 3 | 4
    this.jobMode = "db2db"; // db2db | export | restore
    this.srcConnId = "";
    this.tgtConnId = "";
    this.selectedTables = []; // [{ schema_name, table_name }]
    this.archivePath = "";
    this.archiveCompression = "zstd";
    this.archiveInfo = null;

    this.writeMode = "append";
    this.perfPreset = "balanced";
    this.bizDate = new Date().toISOString().slice(0, 10).replace(/-/g, "");
    this.extraVariables = {};
    this.advanced = {};
    this.comparePairCount = 0;
    this.editingPlanId = "";
    this.editingPlanName = "";
    this.editingPlanDesc = "";

    this.preflightData = null;
    this.tableOverrides = new Map(); // table_key -> override object
    this.loadingPreflight = false;
    this.loadingPreflightVisible = false;
    this._preflightAbort = null;
    this._preflightStartedAt = 0;
    this._preflightClockTimer = null;
    this._preflightElapsedEl = null;

    this.startingJob = false;
    this.stoppingMode = ""; // "" | "graceful" | "abort"
    this.resumingJob = false;
    this.inspectingArchive = false;

    this.activeJobId = "";
    this.jobSnap = null;
    this.streamStatus = "live"; // live | reconnecting | polling
    this._streamAbort = null;
    this._pollTimeout = null;
    this._clockTimer = null;
    this._elapsedAnchor = 0;
    this._streamGeneration = 0;
    this._pRefs = null; // Step 3 incremental DOM references
    this.reconciling = false;
  }

  destroy() {
    this._cancelPreflight();
    this._stopLiveStream();
  }

  _cancelPreflight() {
    if (this._preflightAbort) {
      try {
        this._preflightAbort.abort();
      } catch (_e) {
        // ignore
      }
      this._preflightAbort = null;
    }
    if (this._preflightClockTimer) {
      clearInterval(this._preflightClockTimer);
      this._preflightClockTimer = null;
    }
  }

  _stopLiveStream() {
    this._streamGeneration += 1;
    if (this._streamAbort) {
      try {
        this._streamAbort.abort();
      } catch (_e) {
        // ignore
      }
      this._streamAbort = null;
    }
    if (this._pollTimeout) {
      clearTimeout(this._pollTimeout);
      this._pollTimeout = null;
    }
    if (this._clockTimer) {
      clearInterval(this._clockTimer);
      this._clockTimer = null;
    }
  }

  syncOverview({ connections, lastSrcConnId, lastTgtConnId, sidecar, comparePairCount }) {
    const list = connections || [];
    if (typeof comparePairCount === "number") {
      this.comparePairCount = comparePairCount;
    }
    if (!this.srcConnId || !list.some((c) => c.connection_id === this.srcConnId)) {
      this.srcConnId =
        (lastSrcConnId && list.some((c) => c.connection_id === lastSrcConnId) ? lastSrcConnId : list[0]?.connection_id) ||
        "";
    }
    if (!this.tgtConnId || !list.some((c) => c.connection_id === this.tgtConnId)) {
      const other = list.find((c) => c.connection_id !== this.srcConnId);
      this.tgtConnId =
        (lastTgtConnId && list.some((c) => c.connection_id === lastTgtConnId)
          ? lastTgtConnId
          : other?.connection_id || list[0]?.connection_id) || "";
    }
    if (!this.archivePath && sidecar?.default_archive_dir) {
      this.archivePath = sidecar.default_archive_dir;
    }
    // 正在第 3 步运行态时不要粗暴重建整个阶段，以免打断流畅动画
    if (this.step !== 3) {
      this.render();
    }
  }

  setSourceConnection(connId, focusTables = null) {
    if (connId && connId !== this.srcConnId) {
      this.srcConnId = connId;
      this.tableOverrides.clear();
      this.preflightData = null;
    }
    if (Array.isArray(focusTables)) {
      this.setSelectedTablesFromTree(focusTables);
    } else if (this.step !== 3) {
      this.render();
    }
  }

  setSelectedTablesFromTree(focusTables) {
    const normalized = [];
    for (const item of focusTables || []) {
      if (typeof item === "string") {
        const parts = item.split(".");
        if (parts.length >= 2) {
          normalized.push({ schema_name: parts[0], table_name: parts.slice(1).join(".") });
        } else if (item.trim()) {
          normalized.push({ schema_name: "main", table_name: item.trim() });
        }
      } else if (item && item.table_name) {
        normalized.push({
          schema_name: item.schema_name || "main",
          table_name: item.table_name,
        });
      }
    }
    this.selectedTables = normalized;
    if (this.step !== 3) {
      this.render();
    }
  }

  goStep(n) {
    if (n !== 3) {
      this._stopLiveStream();
      this._pRefs = null;
      this.stoppingMode = "";
    }
    this.step = n;
    this.hooks.onStepChanged?.(n);
    this.render();
  }

  attachRunningJob(jobId, initialSnap = null) {
    this.activeJobId = jobId;
    this.stoppingMode = "";
    this.jobSnap = initialSnap || {
      job_id: jobId,
      status: "running",
      phase: "preparing",
      phase_detail: "正在初始化高速传输通道...",
      pct: 0,
      elapsed_ms: 0,
    };
    this._elapsedAnchor = performance.now() - Number(this.jobSnap.elapsed_ms || 0);
    this._pRefs = null;
    this.step = 3;
    this.hooks.onStepChanged?.(3);
    this.render();
    this._startLiveStream(jobId);
  }

  _getConn(id) {
    return (this.hooks.getConnections() || []).find((c) => c.connection_id === id) || null;
  }

  applyCompareImport(res) {
    if (!res || !Array.isArray(res.tables) || !res.tables.length) return;
    this.jobMode = "db2db";
    this.editingPlanId = "";
    this.editingPlanName = "";
    this.editingPlanDesc = "";
    if (res.src_conn_id) this.srcConnId = res.src_conn_id;
    if (res.tgt_conn_id) this.tgtConnId = res.tgt_conn_id;
    this.extraVariables = { ...(res.variables || {}) };
    if (res.variables?.biz_date) this.bizDate = String(res.variables.biz_date);

    this.tableOverrides.clear();
    const nextTables = [];
    for (const t of res.tables) {
      const sch = t.src_schema || "main";
      const tbl = t.src_table;
      if (!tbl) continue;
      nextTables.push({ schema_name: sch, table_name: tbl });
      this.tableOverrides.set(`${sch}.${tbl}`, {
        tgt_schema: t.tgt_schema || "",
        tgt_table: t.tgt_table || tbl,
        where_sql: t.where_sql || "",
        delete_where_sql: t.delete_where_sql || t.tgt_where_sql || "",
        tgt_where_sql: t.tgt_where_sql || t.delete_where_sql || "",
        key_columns: Array.isArray(t.key_columns) ? t.key_columns : [],
        column_mappings: Array.isArray(t.column_mappings) ? t.column_mappings : [],
        derived_columns: Array.isArray(t.derived_columns) ? t.derived_columns : [],
        mapping_source: t.mapping_source || (res.reversed ? "compare_reverse" : "compare"),
        compare_table_key: t.compare_table_key || "",
        compare_link_id: t.compare_link_id || "",
        compare_reversed: Boolean(t.compare_reversed || res.reversed),
      });
    }
    this.selectedTables = nextTables;
    this.preflightData = null;
    if (this.srcConnId) {
      this.hooks.onSyncTreeSelection?.(this.srcConnId, this.selectedTables, { switchConn: true });
    }
    Toast.success(
      `已从数据对比${res.reversed ? "反向" : ""}导入 ${nextTables.length} 对表${res.link_name ? ` (${res.link_name})` : ""}`
    );
    const tgtConn = this._getConn(this.tgtConnId);
    if (tgtConn && !tgtConn.write_locked && this.srcConnId && this.tgtConnId) {
      this.runPreflightAndProceed();
    } else {
      this.step = 1;
      this.hooks.onStepChanged?.(1);
      this.render();
    }
  }

  loadPlanForEdit(plan) {
    if (!plan) return;
    this.editingPlanId = String(plan.plan_id || "");
    this.editingPlanName = String(plan.name || "");
    this.editingPlanDesc = String(plan.description || "");
    this.jobMode = String(plan.job_mode || "db2db");
    this.srcConnId = String(plan.src_conn_id || this.srcConnId || "");
    this.tgtConnId = String(plan.tgt_conn_id || this.tgtConnId || "");
    this.archivePath = String(plan.archive_path || "");
    this.archiveCompression = String(plan.archive_compression || "gzip");
    this.writeMode = String(plan.write_mode || "append");
    this.perfPreset = String(plan.perf_preset || "balanced");
    this.advanced = { ...(plan.advanced || {}) };
    const vars = { ...(plan.variables || {}) };
    if (vars.biz_date) this.bizDate = String(vars.biz_date);
    this.extraVariables = vars;

    this.tableOverrides.clear();
    const nextTables = [];
    for (const t of plan.tables || []) {
      const sch = t.src_schema || "main";
      const tbl = t.src_table;
      if (!tbl) continue;
      nextTables.push({ schema_name: sch, table_name: tbl });
      this.tableOverrides.set(`${sch}.${tbl}`, {
        tgt_schema: t.tgt_schema || "",
        tgt_table: t.tgt_table || "",
        write_mode: t.write_mode && t.write_mode !== this.writeMode ? t.write_mode : "",
        where_sql: t.where_sql || "",
        delete_where_sql: t.delete_where_sql || t.tgt_where_sql || "",
        tgt_where_sql: t.tgt_where_sql || t.delete_where_sql || "",
        shard_strategy: t.shard_strategy || "auto",
        shard_column: t.shard_column || "",
        shard_count: Number(t.shard_count || 0),
        custom_predicates: Array.isArray(t.custom_predicates) ? t.custom_predicates : [],
        key_columns: Array.isArray(t.key_columns) ? t.key_columns : [],
        column_mappings: Array.isArray(t.column_mappings) ? t.column_mappings : [],
        derived_columns: Array.isArray(t.derived_columns) ? t.derived_columns : [],
        reconcile_columns: Array.isArray(t.reconcile_columns) ? t.reconcile_columns : [],
        auto_create_target: t.auto_create_target,
        mapping_source: t.mapping_source || "",
        compare_table_key: t.compare_table_key || "",
        compare_link_id: t.compare_link_id || "",
        compare_reversed: Boolean(t.compare_reversed),
      });
    }
    this.selectedTables = nextTables;
    this.preflightData = null;
    if (this.srcConnId) {
      this.hooks.onSyncTreeSelection?.(this.srcConnId, this.selectedTables, { switchConn: true });
    }
    this.runPreflightAndProceed();
  }

  _buildRequestPayload({ enrichFromPreflight = false } = {}) {
    const sameConn = this.jobMode === "db2db" && this.srcConnId && this.srcConnId === this.tgtConnId;
    const srcTables =
      this.jobMode === "restore" && this.archiveInfo?.tables?.length
        ? this.archiveInfo.tables.map((t) => ({ schema_name: t.schema_name || "main", table_name: t.table_name }))
        : this.selectedTables;
    const pfByKey = enrichFromPreflight
      ? new Map((this.preflightData?.tables || []).map((pt) => [pt.table_key, pt]))
      : new Map();

    const tables = srcTables.map((t) => {
      const key = `${t.schema_name || "main"}.${t.table_name}`;
      const ov = this.tableOverrides.get(key) || {};
      const pfT = pfByKey.get(key) || null;
      // 跨库模式下若用户尚未指定目标表名，留空交由后端静默检索数据对比映射
      const defaultTgt = sameConn ? `${t.table_name}_mig` : "";
      const effTgtSchema = ov.tgt_schema || pfT?.tgt_schema || "";
      const effTgtTable = ov.tgt_table || pfT?.tgt_table || defaultTgt;
      const effTgtWhere = ov.tgt_where_sql || ov.delete_where_sql || pfT?.tgt_where_sql || pfT?.delete_where_sql || "";
      return {
        src_schema: t.schema_name || "main",
        src_table: t.table_name,
        tgt_schema: effTgtSchema,
        tgt_table: effTgtTable,
        write_mode: ov.write_mode || this.writeMode,
        where_sql: ov.where_sql || pfT?.where_sql || "",
        delete_where_sql: ov.delete_where_sql || effTgtWhere,
        tgt_where_sql: effTgtWhere,
        shard_strategy: ov.shard_strategy || pfT?.shard_strategy || "auto",
        shard_column: ov.shard_column || pfT?.shard_column || "",
        shard_count: Number(ov.shard_count || pfT?.shard_count || 0),
        custom_predicates:
          Array.isArray(ov.custom_predicates) && ov.custom_predicates.length
            ? ov.custom_predicates
            : pfT?.custom_predicates || [],
        key_columns:
          Array.isArray(ov.key_columns) && ov.key_columns.length ? ov.key_columns : pfT?.key_columns || [],
        column_mappings:
          Array.isArray(ov.column_mappings) && ov.column_mappings.length
            ? ov.column_mappings
            : pfT?.column_mappings || [],
        derived_columns:
          Array.isArray(ov.derived_columns) && ov.derived_columns.length
            ? ov.derived_columns
            : pfT?.derived_columns || [],
        reconcile_columns:
          Array.isArray(ov.reconcile_columns) && ov.reconcile_columns.length
            ? ov.reconcile_columns
            : pfT?.reconcile_columns || [],
        auto_create_target:
          ov.auto_create_target !== undefined
            ? ov.auto_create_target
            : pfT
            ? Boolean(pfT.auto_create_target)
            : null,
        mapping_source: ov.mapping_source || pfT?.mapping_source || "",
        compare_table_key: ov.compare_table_key || pfT?.compare_table_key || "",
        compare_link_id: ov.compare_link_id || pfT?.compare_link_id || "",
        compare_reversed:
          ov.compare_reversed !== undefined ? Boolean(ov.compare_reversed) : Boolean(pfT?.compare_reversed),
      };
    });

    return {
      job_mode: this.jobMode,
      src_conn_id: this.jobMode === "restore" ? "" : this.srcConnId,
      tgt_conn_id: this.jobMode === "export" ? "" : this.tgtConnId,
      archive_path: this.archivePath.trim(),
      archive_compression: this.archiveCompression,
      write_mode: this.writeMode,
      perf_preset: this.perfPreset,
      variables: { ...this.extraVariables, biz_date: this.bizDate },
      advanced: this.advanced,
      tables,
    };
  }

  async runPreflightAndProceed({ silentRefresh = false } = {}) {
    if (this.jobMode === "export" && !this.archivePath.trim()) {
      Toast.error("请先填写本地归档输出目录路径 (.dogarc)");
      return;
    }
    if (this.jobMode === "restore" && !this.archivePath.trim()) {
      Toast.error("请先填写待还原的本地归档目录路径 (.dogarc)");
      return;
    }
    // 取消上一次仍在途的体检请求，绝不堆积卡死
    this._cancelPreflight();
    const ctrl = new AbortController();
    this._preflightAbort = ctrl;
    this.loadingPreflight = true;
    this.loadingPreflightVisible = !silentRefresh;
    this._preflightStartedAt = performance.now();

    if (!silentRefresh) {
      this.render();
      this._preflightClockTimer = setInterval(() => {
        if (this._preflightElapsedEl) {
          const sec = ((performance.now() - this._preflightStartedAt) / 1000).toFixed(1);
          this._preflightElapsedEl.textContent = `正在探测元数据与规划分片 · 已等待 ${sec}s`;
        }
      }, 200);
    }

    try {
      const payload = this._buildRequestPayload();
      const res = await migratorApi.preflight(payload, { signal: ctrl.signal });
      if (this._preflightAbort !== ctrl) return;
      this.preflightData = res;
      if (this.step === 1) {
        this.goStep(2);
      } else if (this.step === 2) {
        const activeEl = document.activeElement;
        const editingInput = Boolean(
          silentRefresh && activeEl && this.stage.contains(activeEl) && activeEl.tagName === "INPUT"
        );
        if (!editingInput) {
          this.render();
        }
      }
    } catch (err) {
      if (isAbortError(err)) return;
      if (!silentRefresh) {
        Toast.error(err.message || "迁移体检失败");
      }
    } finally {
      if (this._preflightAbort === ctrl) {
        this._preflightAbort = null;
        this.loadingPreflight = false;
        this.loadingPreflightVisible = false;
        if (this._preflightClockTimer) {
          clearInterval(this._preflightClockTimer);
          this._preflightClockTimer = null;
        }
        if ((this.step === 1 || this.step === 2) && !silentRefresh) {
          this.render();
        }
      }
    }
  }

  async _confirmAndStartJob() {
    if (this.startingJob) return;
    const tgt = this._getConn(this.tgtConnId);
    const destructive =
      this.jobMode !== "export" && ["truncate", "recreate", "delete_insert"].includes(this.writeMode);
    if (destructive) {
      const ok = await Modal.confirm({
        title: "确认写入变更",
        message: `目标数据源「${tgt?.name || this.tgtConnId}」将执行「${this.writeMode}」写入策略（含自动审计存证，断点续跑时自动禁清表）。确认开始？`,
        confirmText: "确认并开始",
        danger: tgt?.env_tier === "PROD" || this.writeMode === "recreate",
      });
      if (!ok) return;
    }

    this._cancelPreflight();
    this.startingJob = true;
    this.render();
    try {
      const payload = this._buildRequestPayload({ enrichFromPreflight: true });
      const res = await migratorApi.startJob(payload);
      const jobId = res.job_id || res.job?.job_id;
      this.startingJob = false;
      this.attachRunningJob(jobId, res.job);
    } catch (err) {
      this.startingJob = false;
      Toast.error(err.message || "启动迁移任务失败");
      this.hooks.onRefreshOverview?.();
      this.render();
    }
  }

  _handleLiveSnapshot(snap) {
    if (!snap) return;
    this.jobSnap = snap;
    if (typeof snap.elapsed_ms === "number" && snap.elapsed_ms >= 0) {
      this._elapsedAnchor = performance.now() - snap.elapsed_ms;
    }
    if (snap.status && snap.status !== "running") {
      this._stopLiveStream();
      this.hooks.onJobFinished?.();
      this.goStep(4);
      return;
    }
    if (this.step === 3) {
      this._patchStep3Dom();
    }
  }

  _startLiveStream(jobId) {
    this._stopLiveStream();
    const gen = this._streamGeneration;
    this.streamStatus = "live";

    // 1. 独立 250ms 流畅时钟：即使数据库处于大窗口 COMMIT 期，耗时永远实时跳动、永不假死！
    this._clockTimer = setInterval(() => {
      if (gen !== this._streamGeneration || this.step !== 3 || !this._pRefs) return;
      const liveMs = Math.max(0, performance.now() - this._elapsedAnchor);
      this._pRefs.elapsedVal.textContent = fmtDuration(liveMs);
    }, 250);

    // 2. 主通道：SSE 零延迟事件流 + 掉线自动指数退避重连 / 串行轮询兜底（永不静默死亡）
    let consecutiveErrs = 0;

    const scheduleFallbackPoll = (delayMs = 400) => {
      if (gen !== this._streamGeneration) return;
      this._pollTimeout = setTimeout(async () => {
        if (gen !== this._streamGeneration) return;
        this.streamStatus = "polling";
        if (this._pRefs) this._patchStreamIndicator();
        try {
          const res = await migratorApi.getJob(jobId, { trackInRing: false });
          if (gen !== this._streamGeneration) return;
          consecutiveErrs = 0;
          this._handleLiveSnapshot(res.job);
          if (res.job?.status === "running") {
            // 每隔几次轮询后尝试恢复 SSE 实时流
            if (Math.random() < 0.25) {
              runSseLoop();
            } else {
              scheduleFallbackPoll(450);
            }
          }
        } catch (_err) {
          if (gen !== this._streamGeneration) return;
          consecutiveErrs += 1;
          this.streamStatus = "reconnecting";
          if (this._pRefs) this._patchStreamIndicator();
          scheduleFallbackPoll(Math.min(3000, 500 * consecutiveErrs));
        }
      }, delayMs);
    };

    const runSseLoop = async () => {
      if (gen !== this._streamGeneration) return;
      const ctrl = new AbortController();
      this._streamAbort = ctrl;
      this.streamStatus = "live";
      if (this._pRefs) this._patchStreamIndicator();

      // 静默断流看门狗：后端每 250ms 推送一次遥测，若超过 6s 未收到任何事件则主动中断僵尸流并平滑切换轮询兜底
      let stalled = false;
      let stallTimer = null;
      const armStallWatchdog = () => {
        if (stallTimer) clearTimeout(stallTimer);
        stallTimer = setTimeout(() => {
          if (gen !== this._streamGeneration || this._streamAbort !== ctrl) return;
          stalled = true;
          try {
            ctrl.abort();
          } catch (_e) {
            // ignore
          }
        }, 6000);
      };
      armStallWatchdog();

      try {
        const res = await migratorApi.streamJobEvents(jobId, {
          signal: ctrl.signal,
          onEvent: (event, data) => {
            if (gen !== this._streamGeneration) return;
            armStallWatchdog();
            consecutiveErrs = 0;
            this.streamStatus = "live";
            if ((event === "progress" || event === "done") && data && typeof data === "object") {
              this._handleLiveSnapshot(data);
            }
          },
        });
        if (gen !== this._streamGeneration) return;
        if (res?.fallbackJson?.job) {
          this._handleLiveSnapshot(res.fallbackJson.job);
        } else if (res?.reachedTerminal && res?.status && res.status !== "running" && this.step === 3) {
          this._handleLiveSnapshot(res);
        }
        // 若流自然结束但尚未拿到终态，平滑转入一次兜底查询确认
        if (this.jobSnap?.status === "running") {
          scheduleFallbackPoll(300);
        }
      } catch (err) {
        if (gen !== this._streamGeneration || (isAbortError(err) && !stalled)) return;
        consecutiveErrs += 1;
        this.streamStatus = "reconnecting";
        if (this._pRefs) this._patchStreamIndicator();
        scheduleFallbackPoll(Math.min(2000, 350 * consecutiveErrs));
      } finally {
        if (stallTimer) {
          clearTimeout(stallTimer);
          stallTimer = null;
        }
      }
    };

    runSseLoop();
  }

  render() {
    this._pRefs = null;
    this._preflightElapsedEl = null;
    clearEl(this.stage);
    this.stage.appendChild(this._renderStepper());
    if (this.step === 1) this._renderStep1();
    else if (this.step === 2) this._renderStep2();
    else if (this.step === 3) this._mountStep3Dom();
    else this._renderStep4();
  }

  _renderStepper() {
    const steps = [
      [1, "选定对象"],
      [2, "体检与映射"],
      [3, "执行进度"],
      [4, "完成回执"],
    ];
    const bar = el("div", { className: "dm-stepper" });
    steps.forEach(([num, label], idx) => {
      const isCur = this.step === num;
      const isDone = this.step > num;
      const clickable = num <= 2 && this.step !== 3;
      const item = el(
        "button",
        {
          type: "button",
          className: `dm-step-item ${isCur ? "is-current" : ""} ${isDone ? "is-done" : ""} ${clickable ? "is-clickable" : ""}`.trim(),
          onClick: () => {
            if (!clickable) return;
            if (num === 2 && !this.preflightData) {
              this.runPreflightAndProceed();
              return;
            }
            this.goStep(num);
          },
        },
        el("span", { className: "dm-step-num tnum", text: isDone ? "✓" : String(num) }),
        el("span", { text: label })
      );
      bar.appendChild(item);
      if (idx < steps.length - 1) {
        bar.appendChild(el("span", { className: `dm-step-line ${isDone ? "is-done" : ""}`.trim() }));
      }
    });
    return bar;
  }

  // ---------- STEP 1: 选定对象 ----------
  _renderStep1() {
    const conns = this.hooks.getConnections() || [];
    const srcConn = this._getConn(this.srcConnId);
    const tgtConn = this._getConn(this.tgtConnId);
    const tgtLocked = this.jobMode !== "export" && Boolean(tgtConn?.write_locked);

    const modeSeg = el(
      "div",
      { className: "dm-seg" },
      [
        ["db2db", "库到库同步"],
        ["export", "导出本地归档"],
        ["restore", "归档还原"],
      ].map(([id, label]) =>
        el("button", {
          type: "button",
          className: `dm-seg-btn ${this.jobMode === id ? "is-active" : ""}`.trim(),
          text: label,
          onClick: () => {
            this.jobMode = id;
            this.preflightData = null;
            this.render();
          },
        })
      )
    );

    const countText =
      this.jobMode === "restore"
        ? this.archiveInfo
          ? `归档含 ${this.archiveInfo.tables?.length || 0} 张表`
          : "请加载 .dogarc 清单"
        : this.selectedTables.length
        ? `已选 ${this.selectedTables.length} 张来源表`
        : "在左侧目录树勾选来源表";

    const topRightBar = el("div", { className: "dm-flex-row" });
    if (this.jobMode === "db2db") {
      topRightBar.appendChild(
        el("button", {
          type: "button",
          className: "mac-btn",
          style: { padding: "5px 12px", fontSize: "12px" },
          text:
            this.comparePairCount > 0
              ? `从数据对比导入 (${this.comparePairCount})`
              : "从数据对比导入",
          onClick: () =>
            openCompareImportSheet({
              onImport: (res) => this.applyCompareImport(res),
            }),
        })
      );
    }
    topRightBar.appendChild(el("span", { className: "dm-tag dm-tag-info tnum", text: countText }));

    this.stage.appendChild(el("div", { className: "dm-flex-between" }, modeSeg, topRightBar));

    const cardA = el("div", { className: "dm-card dm-end-card" });
    if (this.jobMode === "restore") {
      const arcInp = el("input", {
        type: "text",
        className: "mac-input mono",
        placeholder: "输入 .dogarc 归档目录绝对路径",
        value: this.archivePath,
        style: { width: "100%" },
        onInput: (e) => {
          this.archivePath = e.target.value;
        },
      });
      const inspectBtn = el("button", {
        type: "button",
        className: "mac-btn",
        disabled: this.inspectingArchive,
        text: this.inspectingArchive ? "校验清单中..." : "解析归档清单",
        onClick: async () => {
          if (this.inspectingArchive) return;
          this.inspectingArchive = true;
          this.render();
          try {
            const res = await migratorApi.inspectArchive(this.archivePath.trim(), true);
            this.archiveInfo = res.archive;
            Toast.success(`清单校验通过，共 ${res.archive.tables?.length || 0} 张表`);
          } catch (err) {
            Toast.error(err.message || "归档解析失败");
          } finally {
            this.inspectingArchive = false;
            this.render();
          }
        },
      });
      cardA.append(
        el(
          "div",
          { className: "dm-flex-between" },
          el("span", { className: "dm-muted", text: "来源归档 (.dogarc)" }),
          el("span", {
            className: this.archiveInfo?.checksum_ok ? "dm-tag dm-tag-ok" : "dm-tag dm-tag-muted",
            text: this.archiveInfo ? "SHA-256 完整" : "待解析",
          })
        ),
        arcInp,
        el(
          "div",
          { className: "dm-flex-between" },
          el("span", {
            className: "dm-muted",
            text: this.archiveInfo
              ? `原库 ${this.archiveInfo.source_db_type} · ${this.archiveInfo.tables?.length || 0} 表`
              : "支持同构或异构目标库自动建表还原",
          }),
          inspectBtn
        )
      );
    } else {
      const chips = el("div", { className: "dm-chips" });
      if (!this.selectedTables.length) {
        chips.appendChild(el("span", { className: "dm-muted", text: "点击左侧树中表前的复选框快速添加" }));
      } else {
        for (const t of this.selectedTables) {
          const ov = this.tableOverrides.get(`${t.schema_name || "main"}.${t.table_name}`);
          const hasDiffTgt = ov?.tgt_table && ov.tgt_table.toLowerCase() !== t.table_name.toLowerCase();
          const chipLabel = hasDiffTgt ? `${t.table_name} → ${ov.tgt_table}` : t.table_name;
          chips.appendChild(
            el(
              "span",
              { className: "dm-chip mono" },
              ov?.compare_table_key
                ? el("span", {
                    className: `dm-dot ${ov.compare_reversed ? "dm-dot-info" : "dm-dot-ok"}`,
                    title: ov.compare_reversed ? "来自数据对比反向映射" : "来自数据对比映射",
                  })
                : null,
              el("span", { text: chipLabel }),
              el("button", {
                type: "button",
                className: "dm-chip-x",
                text: "×",
                onClick: () => {
                  this.tableOverrides.delete(`${t.schema_name || "main"}.${t.table_name}`);
                  this.selectedTables = this.selectedTables.filter(
                    (x) => !(x.schema_name === t.schema_name && x.table_name === t.table_name)
                  );
                  this.hooks.onSyncTreeSelection?.(this.srcConnId, this.selectedTables);
                  this.render();
                },
              })
            )
          );
        }
      }
      cardA.append(
        el(
          "div",
          { className: "dm-flex-between" },
          el("span", { className: "dm-muted", text: "来源端（只读拉取）" }),
          el("span", { className: tierTagClass(srcConn?.env_tier), text: srcConn?.env_tier || "UNCLASSIFIED" })
        ),
        el("div", { className: "dm-title-sm", style: { fontSize: "15px" }, text: srcConn?.name || "未选择数据源" }),
        el("div", {
          className: "dm-muted mono",
          text: srcConn ? `${srcConn.db_type} · ${srcConn.host || srcConn.dbname || "本地"}` : "",
        }),
        chips
      );
    }

    const cardB = el("div", { className: "dm-card dm-end-card" });
    if (this.jobMode === "export") {
      const dirInp = el("input", {
        type: "text",
        className: "mac-input mono",
        placeholder: "输入导出归档目录绝对路径，例如 /tmp/export_demo.dogarc",
        value: this.archivePath,
        style: { width: "100%" },
        onInput: (e) => {
          this.archivePath = e.target.value;
        },
      });
      const compSeg = el(
        "div",
        { className: "dm-seg" },
        [
          ["zstd", "Zstd 极速"],
          ["gzip", "Gzip 通用"],
          ["none", "无压缩"],
        ].map(([id, lbl]) =>
          el("button", {
            type: "button",
            className: `dm-seg-btn ${this.archiveCompression === id ? "is-active" : ""}`.trim(),
            text: lbl,
            onClick: () => {
              this.archiveCompression = id;
              this.render();
            },
          })
        )
      );
      cardB.append(
        el(
          "div",
          { className: "dm-flex-between" },
          el("span", { className: "dm-muted", text: "本地归档目录 (.dogarc)" }),
          el("span", { className: "dm-tag dm-tag-ok", text: "原子落盘" })
        ),
        dirInp,
        el("div", { className: "dm-flex-between" }, el("span", { className: "dm-muted", text: "压缩档位" }), compSeg)
      );
    } else {
      const tgtSel = el(
        "select",
        {
          className: "mac-input",
          style: { width: "100%", fontWeight: "600" },
          onChange: (e) => {
            this.tgtConnId = e.target.value;
            this.preflightData = null;
            this.render();
          },
        },
        conns.map((c) =>
          el("option", {
            value: c.connection_id,
            selected: c.connection_id === this.tgtConnId,
            text: formatConnOptionLabel(c),
          })
        )
      );
      cardB.append(
        el(
          "div",
          { className: "dm-flex-between" },
          el("span", { className: "dm-muted", text: "目标端" }),
          el("span", {
            className: tgtLocked ? "dm-tag dm-tag-prod" : "dm-tag dm-tag-ok",
            text: tgtLocked ? `${tgtConn?.env_tier || "未定级"} · 写入锁定` : `${tgtConn?.env_tier || "DEV"} · 允许写入`,
          })
        ),
        tgtSel,
        el("div", {
          className: "dm-muted mono",
          text: tgtConn ? `${tgtConn.db_type} · ${tgtConn.host || tgtConn.dbname || "本地"}` : "",
        })
      );
      if (tgtLocked && tgtConn) {
        cardB.appendChild(
          el(
            "div",
            { className: "dm-lock-banner" },
            el("span", { text: "目标库默认只读锁定，写入前请先确认环境解锁" }),
            el("button", {
              type: "button",
              className: "mac-btn",
              style: { padding: "3px 10px", fontSize: "12px" },
              text: "解锁写入",
              onClick: () => this.hooks.onOpenGuardSheet?.(tgtConn.connection_id),
            })
          )
        );
      }
    }

    this.stage.appendChild(
      el(
        "div",
        { className: "dm-pair-grid" },
        cardA,
        el("div", { className: "dm-pair-arrow" }, el("div", { className: "dm-arrow-circle", text: "→" })),
        cardB
      )
    );

    if (this.loadingPreflight) {
      this._preflightElapsedEl = el("span", {
        className: "tnum",
        text: "正在探测元数据与规划分片...",
      });
      this.stage.appendChild(
        el(
          "div",
          { className: "dm-busy-strip" },
          el("div", { className: "dm-flex-row" }, el("span", { className: "dm-dot dm-dot-info dm-pulse" }), this._preflightElapsedEl),
          el("button", {
            type: "button",
            className: "mac-btn",
            style: { padding: "3px 10px", fontSize: "12px" },
            text: "取消体检",
            onClick: () => {
              this._cancelPreflight();
              this.loadingPreflight = false;
              this.loadingPreflightVisible = false;
              this.render();
            },
          })
        )
      );
    }

    const canProceed =
      !this.loadingPreflight &&
      !tgtLocked &&
      ((this.jobMode === "restore" && Boolean(this.archivePath.trim())) || this.selectedTables.length > 0);

    this.stage.appendChild(
      el(
        "div",
        { className: "dm-flex-between" },
        el("span", {
          className: "dm-muted",
          text:
            this.jobMode === "db2db" && this.srcConnId && this.srcConnId === this.tgtConnId
              ? "同库复制将自动为目标表添加 _mig 后缀防覆盖"
              : "体检将自动推导跨库类型、零重叠分片与最优传输通道",
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          disabled: !canProceed,
          text: this.loadingPreflight ? "体检分析中..." : "体检并继续 →",
          onClick: () => this.runPreflightAndProceed(),
        })
      )
    );
  }

  // ---------- STEP 2: 体检与映射 ----------
  _renderStep2() {
    const pf = this.preflightData;
    if (!pf) {
      this.goStep(1);
      return;
    }
    const tables = pf.tables || [];

    this.stage.appendChild(
      el(
        "div",
        { className: "dm-flex-between" },
        el(
          "div",
          { className: "dm-flex-row" },
          el("button", {
            type: "button",
            className: "mac-btn",
            disabled: this.startingJob,
            text: "← 修改对象",
            onClick: () => this.goStep(1),
          }),
          this.editingPlanId
            ? el("span", { className: "dm-tag dm-tag-info", text: `编辑方案：${this.editingPlanName || this.editingPlanId}` })
            : null
        ),
        el(
          "div",
          { className: "dm-flex-row" },
          el("button", {
            type: "button",
            className: "mac-btn",
            disabled: this.startingJob || this.loadingPreflightVisible,
            text: "高级调优",
            onClick: () =>
              openAdvancedSheet({
                advanced: { ...pf.perf_config, ...this.advanced },
                onSave: (nextAdv) => {
                  this.advanced = nextAdv;
                  this.preflightData = {
                    ...pf,
                    perf_config: { ...pf.perf_config, ...nextAdv },
                  };
                  this.render();
                  this.runPreflightAndProceed({ silentRefresh: true });
                },
              }),
          }),
          el("button", {
            type: "button",
            className: "mac-btn",
            disabled: this.startingJob || this.loadingPreflightVisible,
            text: this.editingPlanId ? "更新方案" : "保存为方案",
            onClick: () => this._openSavePlanModal(),
          })
        )
      )
    );

    if (this.loadingPreflightVisible) {
      this._preflightElapsedEl = el("span", {
        className: "tnum",
        text: "正在重新体检映射与规划分片...",
      });
      this.stage.appendChild(
        el(
          "div",
          { className: "dm-busy-strip" },
          el("div", { className: "dm-flex-row" }, el("span", { className: "dm-dot dm-dot-info dm-pulse" }), this._preflightElapsedEl),
          el("button", {
            type: "button",
            className: "mac-btn",
            style: { padding: "3px 10px", fontSize: "12px" },
            text: "取消体检",
            onClick: () => {
              this._cancelPreflight();
              this.loadingPreflight = false;
              this.loadingPreflightVisible = false;
              this.render();
            },
          })
        )
      );
    }

    if (pf.resumable_job_id) {
      this.stage.appendChild(
        el(
          "div",
          { className: "dm-card dm-row", style: { background: "color-mix(in srgb, var(--os-accent) 7%, transparent)" } },
          el("span", {
            className: "dm-title-sm",
            text: `检测到同指纹未完成断点 (${pf.resumable_job_id})，可直接无损续跑且自动跳过清表`,
          }),
          el("button", {
            type: "button",
            className: "mac-btn mac-btn-primary",
            disabled: this.resumingJob,
            text: this.resumingJob ? "续跑启动中..." : "续跑上次断点",
            onClick: async () => {
              if (this.resumingJob) return;
              this.resumingJob = true;
              this.render();
              try {
                const res = await migratorApi.resumeJob(pf.resumable_job_id, "unfinished");
                this.resumingJob = false;
                this.attachRunningJob(res.job_id || res.job?.job_id, res.job);
              } catch (err) {
                this.resumingJob = false;
                Toast.error(err.message || "续跑失败");
                if (this.step !== 3) this.render();
              }
            },
          })
        )
      );
    }

    const listCard = el("div", { className: "dm-card dm-list" });
    for (const t of tables) {
      const diagTag =
        t.missing_required_count > 0
          ? el("span", { className: "dm-tag dm-tag-prod", text: `缺 ${t.missing_required_count} 必填列` })
          : t.confirm_count > 0
          ? el("span", { className: "dm-tag dm-tag-prod", text: `需确认 ${t.confirm_count} 列` })
          : t.warn_count > 0
          ? el("span", { className: "dm-tag dm-tag-uat", text: `提醒 ${t.warn_count} 列` })
          : el("span", { className: "dm-tag dm-tag-ok", text: "✓ 无损" });

      const rightParts = [];
      if (t.expr_count > 0) {
        rightParts.push(el("span", { className: "dm-tag dm-tag-info tnum", text: `表达式 ${t.expr_count}` }));
      }
      if (t.mask_count > 0) {
        rightParts.push(el("span", { className: "dm-tag dm-tag-info tnum", text: `脱敏 ${t.mask_count} 列` }));
      }
      rightParts.push(
        diagTag,
        el("button", {
          type: "button",
          className: "mac-btn",
          style: { padding: "4px 10px", fontSize: "12px" },
          text: "映射与切片 ›",
          onClick: () =>
            openMappingSheet({
              tablePlan: t,
              srcConnId: this.srcConnId,
              tgtConnId: this.tgtConnId,
              jobMode: this.jobMode,
              maskRules: this.hooks.getMaskRules(),
              onSave: (ov) => {
                this.tableOverrides.set(t.table_key, { ...(this.tableOverrides.get(t.table_key) || {}), ...ov });
                this.runPreflightAndProceed();
              },
            }),
        })
      );

      const showSchema =
        t.src_schema && t.tgt_schema && t.src_schema.toLowerCase() !== t.tgt_schema.toLowerCase();
      const pairTitle = showSchema
        ? `${t.src_schema}.${t.src_table} → ${t.tgt_schema}.${t.tgt_table}`
        : `${t.src_table} → ${t.tgt_table}`;

      const sourceBadge =
        t.mapping_source === "compare"
          ? el("span", { className: "dm-tag dm-tag-ok", text: "复用对比映射" })
          : t.mapping_source === "compare_reverse"
          ? el("span", { className: "dm-tag dm-tag-info", text: "对比反向映射" })
          : t.mapping_source === "target_smart"
          ? el("span", { className: "dm-tag dm-tag-info", text: "智能配对" })
          : null;

      const targetBadge =
        this.jobMode !== "export"
          ? el("span", {
              className: t.target_exists ? "dm-tag dm-tag-ok" : "dm-tag dm-tag-muted",
              text: t.target_exists ? "已有目标表" : "自动建表",
            })
          : null;

      listCard.appendChild(
        el(
          "div",
          { className: "dm-row" },
          el(
            "div",
            { style: { minWidth: "0", flex: "1" } },
            el(
              "div",
              { className: "dm-flex-row" },
              el("span", { className: "mono dm-title-sm", text: pairTitle }),
              el("span", {
                className: "dm-muted tnum",
                text: `${fmtRows(t.estimated_rows)} 行 · ${t.kept_col_count ?? (t.column_mappings || []).length}/${(t.column_mappings || []).length} 列`,
              })
            ),
            el(
              "div",
              { className: "dm-flex-row", style: { marginTop: "6px" } },
              sourceBadge,
              targetBadge,
              el("span", {
                className: t.highway?.engine === "rust_sidecar" ? "dm-tag dm-tag-ok" : "dm-tag dm-tag-info",
                text: t.highway?.highway || "内置通道",
              }),
              el("span", {
                className: (t.shards?.length || 0) > 1 ? "dm-tag dm-tag-info" : "dm-tag dm-tag-muted",
                text: t.shard_strategy_label || "单流",
              })
            )
          ),
          el("div", { className: "dm-flex-row" }, ...rightParts)
        )
      );
    }
    this.stage.appendChild(listCard);

    if (this.jobMode !== "export") {
      const writeModes = this.hooks.getWriteModes();
      const wmSeg = el(
        "div",
        { className: "dm-seg" },
        writeModes.map((m) =>
          el("button", {
            type: "button",
            className: `dm-seg-btn ${this.writeMode === m.id ? "is-active" : ""}`.trim(),
            text: m.label,
            onClick: () => {
              // 0ms 即时切换，同步刷新表级策略覆盖（防止编辑方案时旧表级 write_mode 锁死全局策略！）
              this.writeMode = m.id;
              for (const ov of this.tableOverrides.values()) {
                if (ov && ov.write_mode) ov.write_mode = "";
              }
              this.render();
            },
          })
        )
      );
      const wmCard = el(
        "div",
        { className: "dm-card dm-card-pad", style: { display: "flex", flexDirection: "column", gap: "10px" } },
        el("div", { className: "dm-flex-between" }, el("span", { className: "dm-muted", text: "目标写入策略" }), wmSeg)
      );
      if (this.writeMode === "delete_insert") {
        wmCard.appendChild(
          el(
            "div",
            { className: "dm-flex-between", style: { paddingTop: "8px", borderTop: "1px solid var(--os-border)" } },
            el("span", { className: "dm-muted mono", text: "业务日期变量 ${biz_date}" }),
            el("input", {
              type: "text",
              className: "mac-input mono tnum",
              value: this.bizDate,
              style: { width: "130px", textAlign: "center" },
              onInput: (e) => {
                this.bizDate = e.target.value;
              },
            })
          )
        );
      } else if (this.writeMode === "upsert") {
        wmCard.appendChild(
          el("div", {
            className: "dm-muted",
            text: "高速临时表批量灌入后执行服务端单句 MERGE / ON CONFLICT，绝不逐行 UPDATE。",
          })
        );
      }
      this.stage.appendChild(wmCard);
    }

    const presets = this.hooks.getPresets() || [];
    const pGrid = el(
      "div",
      { className: "dm-preset-grid" },
      presets.map((p) => {
        const selected = this.perfPreset === p.id;
        return el(
          "button",
          {
            type: "button",
            className: `dm-preset-card ${selected ? "is-selected" : ""}`.trim(),
            onClick: () => {
              // 0ms 即时切换预设并在后台静默重算分片（绝不冻结界面！）
              this.perfPreset = p.id;
              this.advanced = {};
              if (this.preflightData) {
                this.preflightData = { ...this.preflightData, perf_config: { ...this.preflightData.perf_config, ...p } };
              }
              this.render();
              this.runPreflightAndProceed({ silentRefresh: true });
            },
          },
          el(
            "div",
            { className: "dm-flex-between" },
            el("span", { className: "dm-title-sm", text: p.name }),
            el("span", { className: selected ? "dm-tag dm-tag-info" : "dm-tag dm-tag-muted", text: p.tag })
          ),
          el("div", {
            className: "tnum",
            style: { fontSize: "12px", fontWeight: "600" },
            text: `读 ${p.reader_concurrency} · 写 ${p.writer_concurrency} · ${p.table_concurrency || 1} 表并行 · ${p.memory_budget_mb} MB${p.disk_spill_enabled ? " + 盘中转" : ""}`,
          }),
          el("div", { className: "dm-muted", text: p.desc })
        );
      })
    );
    this.stage.appendChild(pGrid);

    const diagCfg = this.hooks.getDiagnostic?.();
    this.stage.appendChild(
      el(
        "div",
        { className: "dm-flex-between" },
        el(
          "div",
          { className: "dm-flex-row" },
          el("span", {
            className: "dm-muted tnum",
            text: `共 ${tables.length} 表 · ${pf.total_shards || 0} 分片 · 预估 ${fmtRows(pf.total_estimated_rows)} 行`,
          }),
          diagCfg?.enabled
            ? el("button", {
                type: "button",
                className: "dm-tag dm-tag-uat tnum",
                style: { border: "none", cursor: "pointer" },
                title: "底层诊断模式已开启，点击调整阈值",
                text: `诊断模式已开 · ≥${diagCfg.slow_threshold_ms || 1000}ms`,
                onClick: () => this.hooks.onOpenDiagnosticSettings?.(),
              })
            : null
        ),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          disabled: this.startingJob || this.loadingPreflightVisible,
          text: this.startingJob
            ? "正在唤醒通道..."
            : this.loadingPreflightVisible
            ? "重新体检中..."
            : this.jobMode === "export"
            ? "开始原子归档"
            : "开始迁移",
          onClick: () => this._confirmAndStartJob(),
        })
      )
    );
  }

  _openSavePlanModal() {
    const firstTbl = this.selectedTables[0]?.table_name || this.archiveInfo?.tables?.[0]?.table_name || "任务";
    const totalT = this.selectedTables.length || this.archiveInfo?.tables?.length || 1;
    const defaultPlanName =
      this.editingPlanName ||
      (this.jobMode === "export"
        ? `归档导出 · ${firstTbl}${totalT > 1 ? ` 等 ${totalT} 表` : ""}`
        : `异构同步 · ${firstTbl}${totalT > 1 ? ` 等 ${totalT} 表` : ""}`);
    const nameInp = el("input", {
      type: "text",
      className: "mac-input",
      style: { width: "100%" },
      value: defaultPlanName,
    });
    const descInp = el("input", {
      type: "text",
      className: "mac-input",
      style: { width: "100%" },
      value: this.editingPlanDesc || "",
      placeholder: "可选备注（如：每日 T-1 账务采集交换）",
    });

    Modal.open({
      title: this.editingPlanId ? "更新可复用同步方案" : "保存为可复用同步方案",
      width: "min(460px, 90vw)",
      body: el(
        "div",
        { style: { display: "flex", flexDirection: "column", gap: "10px" } },
        el("div", { className: "dm-title-sm", text: "方案名称" }),
        nameInp,
        el("div", { className: "dm-title-sm", text: "说明（可选）" }),
        descInp
      ),
      footer: [
        el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close("cancel") }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: this.editingPlanId ? "保存修改" : "保存方案",
          onClick: async (e) => {
            const btn = e.currentTarget;
            if (btn.disabled) return;
            const nm = nameInp.value.trim();
            if (!nm) return Toast.error("请输入方案名称");
            btn.disabled = true;
            btn.textContent = "保存中...";
            try {
              const basePayload = this._buildRequestPayload({ enrichFromPreflight: true });
              const payload = {
                ...basePayload,
                plan_id: this.editingPlanId || "",
                name: nm,
                description: descInp.value.trim(),
              };
              const saved = await migratorApi.savePlan(payload);
              if (saved?.item?.plan_id) {
                this.editingPlanId = saved.item.plan_id;
                this.editingPlanName = saved.item.name || nm;
                this.editingPlanDesc = saved.item.description || "";
              }
              Toast.success("已保存至「方案集」");
              this.hooks.onPlansChanged?.();
              Modal.close("saved");
            } catch (err) {
              Toast.error(err.message || "保存方案失败");
            } finally {
              btn.disabled = false;
              btn.textContent = "保存方案";
            }
          },
        }),
      ],
    });
  }

  // ---------- STEP 3: Zero-Flicker Incremental DOM Calm Progress ----------
  _mountStep3Dom() {
    const radius = 64;
    const circ = 2 * Math.PI * radius;

    const ringArc = svgEl("circle", {
      cx: "78",
      cy: "78",
      r: String(radius),
      fill: "none",
      stroke: "var(--os-accent)",
      "stroke-width": "9",
      "stroke-linecap": "round",
      "stroke-dasharray": circ.toFixed(1),
      "stroke-dashoffset": circ.toFixed(1),
      style: "transition: stroke-dashoffset 0.25s ease;",
    });
    const ringSvg = svgEl(
      "svg",
      { width: "156", height: "156", viewBox: "0 0 156 156", style: "transform: rotate(-90deg);" },
      [
        svgEl("circle", {
          cx: "78",
          cy: "78",
          r: String(radius),
          fill: "none",
          stroke: "var(--os-border)",
          "stroke-width": "9",
        }),
        ringArc,
      ]
    );

    const pctEl = el("div", { className: "dm-ring-pct tnum", text: "0%" });
    const shardSubEl = el("div", { className: "dm-ring-sub tnum", text: "0 / 1 分片" });
    const ringBox = el(
      "div",
      { className: "dm-ring-box" },
      ringSvg,
      el("div", { className: "dm-ring-overlay" }, pctEl, shardSubEl)
    );

    const tableEl = el("span", { className: "mono dm-title-sm", text: "准备通道中..." });
    const highwayTagEl = el("span", { className: "dm-tag dm-tag-info", text: "初始化" });
    const diagTagEl = el("span", {
      className: "dm-tag dm-tag-uat tnum",
      style: { display: "none" },
      text: "诊断采集中",
    });
    const streamDotEl = el("span", { className: "dm-dot dm-dot-ok dm-pulse" });
    const phaseDetailEl = el("span", { text: "正在建立高速通道..." });
    const phaseBanner = el("div", { className: "dm-phase-banner" }, streamDotEl, phaseDetailEl);

    // 4 格实时核心指标（原地文本增量更新，绝不闪烁！）
    const rowsVal = el("div", { className: "dm-live-val tnum", text: "0 行" });
    const rowsSub = el("div", { className: "dm-live-sub tnum", text: "已写入" });
    const speedVal = el("div", { className: "dm-live-val tnum", style: { color: "var(--os-accent)" }, text: "0.0 MB/s" });
    const speedSub = el("div", { className: "dm-live-sub tnum", text: "0 行/s" });
    const memVal = el("div", { className: "dm-live-val tnum", text: "0.0 MB" });
    const memSub = el("div", { className: "dm-live-sub tnum", text: "内存 / 配额" });
    const elapsedVal = el("div", { className: "dm-live-val tnum", text: "00:00" });
    const etaSub = el("div", { className: "dm-live-sub tnum", text: "已耗时" });

    const metricsGrid = el(
      "div",
      { className: "dm-live-metrics" },
      el("div", { className: "dm-live-tile" }, rowsVal, rowsSub),
      el("div", { className: "dm-live-tile" }, speedVal, speedSub),
      el("div", { className: "dm-live-tile" }, memVal, memSub),
      el("div", { className: "dm-live-tile" }, elapsedVal, etaSub)
    );

    const sw = 340;
    const sh = 40;
    const sparkPoly = svgEl("polyline", {
      fill: "none",
      stroke: "var(--os-accent)",
      "stroke-width": "2",
      "stroke-linecap": "round",
      "stroke-linejoin": "round",
      points: `0,${sh - 4} ${sw},${sh - 4}`,
    });
    const sparkAvgEl = el("div", {
      className: "tnum",
      style: { fontSize: "13px", fontWeight: "700", color: "var(--os-accent)" },
      text: "0.0 MB/s",
    });
    const sparkBox = el(
      "div",
      { className: "dm-spark-box" },
      el(
        "div",
        { style: { textAlign: "left", flexShrink: "0", minWidth: "92px" } },
        el("div", { className: "dm-muted", text: "实时速率曲线" }),
        sparkAvgEl
      ),
      svgEl("svg", { viewBox: `0 0 ${sw} ${sh}`, style: "flex:1; height:38px; overflow:visible;" }, [sparkPoly])
    );

    const pillTrack = el("div", { className: "dm-pill-track" });
    const queueCard = el("div", {
      className: "dm-card dm-list",
      style: { width: "100%", maxWidth: "520px", textAlign: "left" },
    });

    const pauseBtn = el("button", {
      type: "button",
      className: "mac-btn",
      disabled: Boolean(this.stoppingMode),
      text: this.stoppingMode === "graceful" ? "正在安全暂停..." : "安全暂停（保断点）",
      onClick: async () => {
        if (this.stoppingMode) return;
        this.stoppingMode = "graceful";
        pauseBtn.disabled = true;
        pauseBtn.textContent = "正在安全暂停...";
        try {
          const res = await migratorApi.stopJob(this.activeJobId, "graceful");
          Toast.info(res.message || "已请求安全暂停");
        } catch (err) {
          this.stoppingMode = "";
          pauseBtn.disabled = false;
          pauseBtn.textContent = "安全暂停（保断点）";
          Toast.error(err.message || "暂停请求失败");
        }
      },
    });

    const abortBtn = el("button", {
      type: "button",
      className: "mac-btn btn-danger",
      disabled: this.stoppingMode === "abort",
      text: this.stoppingMode === "abort" ? "正在强行中止..." : "强行中止（秒级撤查）",
      onClick: async () => {
        if (this.stoppingMode === "abort") return;
        this.stoppingMode = "abort";
        pauseBtn.disabled = true;
        abortBtn.disabled = true;
        abortBtn.textContent = "正在强行中止...";
        try {
          const res = await migratorApi.stopJob(this.activeJobId, "abort");
          Toast.info(res.message || "已发送秒级强停指令");
        } catch (err) {
          this.stoppingMode = "";
          pauseBtn.disabled = false;
          abortBtn.disabled = false;
          abortBtn.textContent = "强行中止（秒级撤查）";
          Toast.error(err.message || "强停失败");
        }
      },
    });

    const liveDiagBtn = el("button", {
      type: "button",
      className: "mac-btn",
      style: { display: "none" },
      text: "实时诊断",
      onClick: () => {
        if (!this.activeJobId) return;
        openDiagnosticLogSheet({
          jobId: this.activeJobId,
          initialReport: this.jobSnap,
          initialTab: "perf",
        });
      },
    });

    const stopBar = el(
      "div",
      { className: "dm-flex-row", style: { justifyContent: "center", paddingTop: "6px" } },
      liveDiagBtn,
      pauseBtn,
      abortBtn
    );

    this.stage.appendChild(
      el(
        "div",
        { className: "dm-card dm-progress-hero" },
        ringBox,
        el(
          "div",
          { style: { display: "flex", flexDirection: "column", alignItems: "center", gap: "8px", width: "100%" } },
          el(
            "div",
            { className: "dm-flex-row", style: { justifyContent: "center" } },
            tableEl,
            highwayTagEl,
            diagTagEl
          ),
          phaseBanner
        ),
        metricsGrid,
        sparkBox,
        pillTrack,
        queueCard,
        stopBar
      )
    );

    this._pRefs = {
      circ,
      sw,
      sh,
      ringArc,
      pctEl,
      shardSubEl,
      tableEl,
      highwayTagEl,
      diagTagEl,
      liveDiagBtn,
      streamDotEl,
      phaseDetailEl,
      rowsVal,
      rowsSub,
      speedVal,
      speedSub,
      memVal,
      memSub,
      elapsedVal,
      etaSub,
      sparkPoly,
      sparkAvgEl,
      pillTrack,
      queueCard,
      pauseBtn,
      abortBtn,
      pillKey: "",
      queueKey: "",
      queueRowRefs: [],
    };

    this._patchStep3Dom();
  }

  _patchStreamIndicator() {
    if (!this._pRefs) return;
    const dot = this._pRefs.streamDotEl;
    if (this.streamStatus === "reconnecting") {
      dot.className = "dm-dot dm-dot-warn dm-pulse";
    } else if (this.streamStatus === "polling") {
      dot.className = "dm-dot dm-dot-info dm-pulse";
    } else {
      dot.className = "dm-dot dm-dot-ok dm-pulse";
    }
  }

  _patchStep3Dom() {
    const r = this._pRefs;
    if (!r) return;
    const snap = this.jobSnap || {};
    const pct = Math.max(0, Math.min(100, Number(snap.pct || 0)));
    const dashOffset = r.circ * (1 - pct / 100);
    r.ringArc.setAttribute("stroke-dashoffset", dashOffset.toFixed(1));
    r.pctEl.textContent = `${pct}%`;
    r.shardSubEl.textContent = `${snap.done_shards || 0} / ${snap.total_shards || 1} 分片`;

    r.tableEl.textContent = snap.current_table || "准备通道中...";
    const hw = snap.active_highway || snap.engine_used || "初始化";
    r.highwayTagEl.textContent = hw;
    r.highwayTagEl.className = hw.includes("降级")
      ? "dm-tag dm-tag-uat"
      : hw.includes("Rust")
      ? "dm-tag dm-tag-ok"
      : "dm-tag dm-tag-info";

    const isDiag = Boolean(snap.diagnostic_mode);
    r.diagTagEl.style.display = isDiag ? "" : "none";
    r.liveDiagBtn.style.display = isDiag ? "" : "none";
    if (isDiag) {
      const evCnt = Number(snap.diag_event_count || 0);
      const slCnt = Number(snap.diag_slow_count || 0);
      r.diagTagEl.textContent = slCnt > 0 ? `诊断中 · ${evCnt} 条 (${slCnt} 慢)` : `诊断中 · ${evCnt} 条`;
    }

    this._patchStreamIndicator();
    const detail = snap.phase_detail || (this.streamStatus === "reconnecting" ? "正在自动重连遥测流..." : "高速传输中...");
    const rwInfo =
      Number(snap.active_readers || 0) > 0 || Number(snap.active_writers || 0) > 0
        ? ` · 活跃读 ${snap.active_readers || 0} / 写 ${snap.active_writers || 0}`
        : "";
    r.phaseDetailEl.textContent = `${detail}${rwInfo}`;

    // Metrics
    const rowsDone = Number(snap.rows_done || 0);
    const rowsRead = Number(snap.rows_read || 0);
    const estRows = Number(snap.total_estimated_rows || 0);
    const spillMb = Number(snap.spill_mb || 0);
    r.rowsVal.textContent = `${fmtRows(rowsDone)} 行`;
    if (rowsDone === 0 && rowsRead > 0) {
      r.rowsSub.textContent = `已读 ${fmtRows(rowsRead)} 行 · 写入中`;
    } else if (spillMb >= 1 && rowsRead > rowsDone + 1000) {
      r.rowsSub.textContent = `已读 ${fmtRows(rowsRead)} · 盘中转排空中`;
    } else if (rowsRead > rowsDone + 2000) {
      r.rowsSub.textContent = `已读 ${fmtRows(rowsRead)} · 缓存排空中`;
    } else {
      r.rowsSub.textContent = estRows > 0 ? `预估 ${fmtRows(estRows)} 行` : "已写入行数";
    }

    const liveMb = Number(snap.mb_per_sec || 0);
    const avgMb = Number(snap.avg_mb_per_sec || 0);
    const rps = Number(snap.rows_per_sec || 0);
    r.speedVal.textContent = fmtSpeed(liveMb);
    r.speedSub.textContent = rps > 0 ? `${fmtRows(rps)} 行/s` : `均速 ${fmtSpeed(avgMb)}`;
    r.sparkAvgEl.textContent = `${fmtSpeed(liveMb)} (均 ${fmtSpeed(avgMb)})`;

    const memMb = Number(snap.mem_mb || 0);
    const budgetMb = Number(snap.mem_budget_mb || 1024);
    r.memVal.textContent = `${memMb.toFixed(1)} MB`;
    const bufMb = Number(snap.buffer_mb || 0);
    if (spillMb >= 1) {
      const spillTxt = spillMb >= 1024 ? `${(spillMb / 1024).toFixed(1)} GB` : `${spillMb.toFixed(0)} MB`;
      r.memSub.textContent = `缓冲 ${bufMb.toFixed(0)}/${budgetMb} MB · 盘中转 ${spillTxt}`;
    } else {
      r.memSub.textContent = bufMb > 0.5 ? `缓冲 ${bufMb.toFixed(0)} / ${budgetMb} MB` : `上限 ${budgetMb} MB`;
    }

    const liveElapsed = Math.max(Number(snap.elapsed_ms || 0), performance.now() - this._elapsedAnchor);
    r.elapsedVal.textContent = fmtDuration(liveElapsed);
    if (snap.eta_ms && Number(snap.eta_ms) > 0) {
      r.etaSub.textContent = `剩余约 ${fmtDuration(snap.eta_ms)}`;
    } else {
      r.etaSub.textContent = "已耗时";
    }

    // Sparkline
    const pts = Array.isArray(snap.sparkline) && snap.sparkline.length ? snap.sparkline : [0, liveMb];
    const maxV = Math.max(...pts, 0.05) * 1.2;
    const polyPts = pts
      .map((v, i) => {
        const x = pts.length > 1 ? (i / (pts.length - 1)) * r.sw : r.sw;
        const y = r.sh - (Number(v || 0) / maxV) * (r.sh - 8) - 4;
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      })
      .join(" ");
    r.sparkPoly.setAttribute("points", polyPts);

    // Shard pills (only rebuild if count changes)
    const shards = (snap.shards || []).slice(0, 48);
    const pKey = String(shards.length);
    if (r.pillKey !== pKey) {
      r.pillKey = pKey;
      clearEl(r.pillTrack);
      for (const s of shards) {
        r.pillTrack.appendChild(
          el("span", {
            className: `dm-shard-pill ${s.status === "done" ? "is-done" : s.status === "running" ? "is-running" : s.status === "failed" ? "is-failed" : ""}`.trim(),
            title: `${s.table_key || ""} · ${s.label || ""} (${s.status})`,
          })
        );
      }
    } else {
      const nodes = r.pillTrack.children;
      for (let i = 0; i < shards.length && i < nodes.length; i += 1) {
        const s = shards[i];
        nodes[i].className = `dm-shard-pill ${s.status === "done" ? "is-done" : s.status === "running" ? "is-running" : s.status === "failed" ? "is-failed" : ""}`.trim();
        nodes[i].title = `${s.table_key || ""} · ${s.label || ""} (${s.status})`;
      }
    }

    // Table queue (in-place patch!)
    const tblStates = snap.table_states || [];
    const qKey = tblStates.map((t) => t.table_key).join("|");
    if (r.queueKey !== qKey) {
      r.queueKey = qKey;
      r.queueRowRefs = [];
      clearEl(r.queueCard);
      for (const ts of tblStates) {
        const iconSpan = el("span", { style: { fontWeight: "700", width: "14px", textAlign: "center" } });
        const nameSpan = el("span", { className: "mono", style: { fontSize: "12px", fontWeight: "500" }, text: ts.table_key });
        const countSpan = el("span", { className: "dm-muted tnum" });
        r.queueCard.appendChild(
          el("div", { className: "dm-row", style: { padding: "9px 14px" } }, el("div", { className: "dm-flex-row" }, iconSpan, nameSpan), countSpan)
        );
        r.queueRowRefs.push({ iconSpan, countSpan });
      }
    }
    for (let i = 0; i < tblStates.length && i < r.queueRowRefs.length; i += 1) {
      const ts = tblStates[i];
      const ref = r.queueRowRefs[i];
      ref.iconSpan.textContent = ts.status === "done" ? "✓" : ts.status === "running" ? "●" : ts.status === "failed" ? "✕" : "○";
      ref.iconSpan.className = ts.status === "running" ? "dm-pulse" : "";
      ref.iconSpan.style.color =
        ts.status === "done"
          ? "var(--status-success)"
          : ts.status === "running"
          ? "var(--os-accent)"
          : ts.status === "failed"
          ? "var(--status-danger)"
          : "var(--os-muted)";
      const tRows = Number(ts.rows_done || 0);
      ref.countSpan.textContent =
        ts.status === "done"
          ? `${fmtRows(tRows)} 行`
          : ts.status === "running"
          ? tRows > 0
            ? `${fmtRows(tRows)} 行 · 写入中`
            : "传输中..."
          : ts.status === "failed"
          ? "失败"
          : "排队中";
    }
  }

  // ---------- STEP 4: Apple Pay 完成回执与嵌入式一键轧差 ----------
  _renderStep4() {
    const snap = this.jobSnap;
    if (!snap) {
      this.goStep(1);
      return;
    }
    const isDone = snap.status === "done";
    const isPaused = snap.status === "paused";
    const statusCls = isDone ? "is-ok" : isPaused ? "is-warn" : "is-err";
    const statusGlyph = isDone ? "✓" : isPaused ? "❚❚" : "✕";
    const titleText = isDone
      ? snap.job_mode === "export"
        ? "本地归档已原子落盘"
        : "迁移已完成"
      : isPaused
      ? "已安全暂停（断点已留存）"
      : snap.status === "aborted"
      ? "任务已强行中止"
      : "迁移部分或全部失败";

    const card = el("div", { className: "dm-card dm-receipt-card" });

    card.appendChild(
      el(
        "div",
        { className: "dm-receipt-hero" },
        el("div", { className: `dm-status-circle ${statusCls}`, text: statusGlyph }),
        el("div", { style: { fontSize: "18px", fontWeight: "700" }, text: titleText }),
        el("div", {
          className: "dm-muted tnum",
          text: `${snap.job_id} · ${snap.src_label || ""} → ${snap.tgt_label || ""} · 耗时 ${fmtDuration(snap.elapsed_ms)}`,
        })
      )
    );

    const errDetails = Array.isArray(snap.error_details) ? snap.error_details : [];
    const hasFailure = Boolean(snap.error_msg) || errDetails.length > 0 || Number(snap.failed_shards || 0) > 0;
    const diagSummary = snap.diagnostic_summary || snap.receipt?.summary?.diagnostic_summary || null;
    const hasDiag = Boolean(snap.diagnostic_mode || diagSummary?.enabled);
    const openLogViewer = (focusTable = "", initialTab = "") =>
      openDiagnosticLogSheet({
        jobId: snap.job_id,
        receiptId: snap.receipt?.receipt_id || "",
        initialReport: snap,
        focusTable,
        initialTab,
      });

    if (hasDiag) {
      const dCounts = diagSummary?.counts || {};
      const slowCnt = Number(dCounts.slow_events || 0);
      const retryFb = Number(dCounts.retries || 0) + Number(dCounts.fallbacks || 0);
      const verdictTxt = diagSummary?.primary_bottleneck || "底层执行轨迹已采集，可导出供深入分析";
      card.appendChild(
        el(
          "div",
          { className: "dm-diag-summary-strip" },
          el(
            "div",
            { className: "dm-flex-row", style: { minWidth: "0", flex: "1" } },
            el("span", { className: "dm-tag dm-tag-uat", text: "诊断模式" }),
            el("span", { className: "dm-title-sm", text: verdictTxt }),
            el("span", {
              className: "dm-muted tnum",
              text: `${Number(dCounts.trace_events || 0)} 条轨迹 · ${slowCnt} 慢 · ${retryFb} 重试/降级`,
            })
          ),
          el(
            "div",
            { className: "dm-flex-row" },
            el("button", {
              type: "button",
              className: "mac-btn",
              style: { padding: "3px 10px", fontSize: "12px" },
              text: "性能剖析",
              onClick: () => openLogViewer("", "perf"),
            }),
            el("button", {
              type: "button",
              className: "mac-btn",
              style: { padding: "3px 10px", fontSize: "12px" },
              text: "导出慢/错 (.md)",
              onClick: async (e) => {
                const btn = e.currentTarget;
                if (btn.disabled) return;
                btn.disabled = true;
                btn.textContent = "导出中...";
                try {
                  if (snap.receipt?.receipt_id) {
                    await migratorApi.downloadReceipt(snap.receipt.receipt_id, "md", "slow_errors");
                  } else {
                    await migratorApi.downloadJobDiagnosticLog(snap.job_id, "md", "slow_errors");
                  }
                } catch (err) {
                  Toast.error(err.message || "导出诊断报告失败");
                } finally {
                  btn.disabled = false;
                  btn.textContent = "导出慢/错 (.md)";
                }
              },
            })
          )
        )
      );
    }

    if (hasFailure) {
      const firstEd = errDetails[0] || null;
      const errCount = Math.max(errDetails.length, Number(snap.failed_shards || 0), snap.error_msg ? 1 : 0);
      const previewText = firstEd?.message || snap.error_msg || "部分分片或对象执行失败";
      card.appendChild(
        el(
          "div",
          { className: "dm-error-summary-card" },
          el(
            "div",
            { className: "dm-flex-between" },
            el(
              "div",
              { className: "dm-flex-row" },
              el("span", { className: "dm-tag dm-tag-prod", text: firstEd?.category || "执行异常" }),
              firstEd?.stage_label ? el("span", { className: "dm-tag dm-tag-muted", text: firstEd.stage_label }) : null,
              firstEd?.sqlstate ? el("span", { className: "dm-tag dm-tag-uat mono", text: firstEd.sqlstate }) : null,
              el("span", { className: "dm-muted tnum", style: { fontSize: "11.5px" }, text: `共 ${errCount} 项异常` })
            ),
            el(
              "div",
              { className: "dm-flex-row" },
              el("button", {
                type: "button",
                className: "mac-btn",
                style: { padding: "3px 10px", fontSize: "12px" },
                text: "查看详细日志",
                onClick: () => openLogViewer(""),
              }),
              el("button", {
                type: "button",
                className: "mac-btn",
                style: { padding: "3px 10px", fontSize: "12px" },
                text: "导出 .log",
                onClick: async (e) => {
                  const btn = e.currentTarget;
                  if (btn.disabled) return;
                  btn.disabled = true;
                  btn.textContent = "导出中...";
                  try {
                    if (snap.receipt?.receipt_id) {
                      await migratorApi.downloadReceipt(snap.receipt.receipt_id, "log");
                    } else {
                      await migratorApi.downloadJobDiagnosticLog(snap.job_id, "log");
                    }
                  } catch (err) {
                    Toast.error(err.message || "导出详细日志失败");
                  } finally {
                    btn.disabled = false;
                    btn.textContent = "导出 .log";
                  }
                },
              })
            )
          ),
          el("div", { className: "dm-error-preview mono", text: previewText }),
          firstEd?.hint
            ? el("div", { className: "dm-muted", style: { fontSize: "12px" }, text: `建议：${firstEd.hint}` })
            : null
        )
      );
    }

    const kpiGrid = el(
      "div",
      { className: "dm-kpi-grid" },
      [
        ["完成分片", `${snap.done_shards || 0} / ${snap.total_shards || 0}`],
        ["写入行数", fmtRows(snap.rows_done)],
        ["平均吞吐", fmtSpeed(snap.avg_mb_per_sec)],
        ["执行引擎", snap.is_resume ? "断点续跑" : shortEngineLabel(snap.engine_used)],
      ].map(([lbl, val]) =>
        el(
          "div",
          { className: "dm-kpi-tile", title: snap.engine_used || "" },
          el("div", { className: "dm-kpi-val tnum", text: val }),
          el("div", { className: "dm-kpi-lbl", text: lbl })
        )
      )
    );
    card.appendChild(kpiGrid);

    if (isDone && snap.job_mode === "db2db") {
      const rec = snap.reconcile && snap.reconcile.tables ? snap.reconcile : null;
      const recCls = rec ? (rec.matched ? "dm-reconcile-box is-matched" : "dm-reconcile-box is-diff") : "dm-reconcile-box";
      const recBox = el("div", { className: recCls });

      if (!rec) {
        recBox.appendChild(
          el(
            "div",
            { className: "dm-flex-between" },
            el(
              "div",
              {},
              el("div", { className: "dm-title-sm", text: "跨库数据轧差验收" }),
              el("div", { className: "dm-muted", text: "并发比对源/目标总行数与关键金额列（Decimal 精确汇总）" })
            ),
            el("button", {
              type: "button",
              className: "mac-btn mac-btn-primary",
              disabled: this.reconciling,
              text: this.reconciling ? "并发核对中..." : "一键轧差核对",
              onClick: async () => {
                if (this.reconciling) return;
                this.reconciling = true;
                this.render();
                try {
                  const r = await migratorApi.reconcile({ job_id: snap.job_id });
                  this.jobSnap = { ...this.jobSnap, reconcile: r };
                  Toast.success(r.matched ? "轧差验收通过：行数与金额 0 差异" : "轧差发现差异，请核查明细");
                  this.hooks.onJobFinished?.();
                } catch (err) {
                  Toast.error(err.message || "轧差核对失败");
                } finally {
                  this.reconciling = false;
                  this.render();
                }
              },
            })
          )
        );
      } else {
        recBox.appendChild(
          el(
            "div",
            { className: "dm-flex-between" },
            el("span", {
              className: "dm-title-sm",
              text: rec.matched ? "✓ 轧差验收通过 · 行数与金额 100% 一致" : "⚠ 轧差存在差异 · 请逐项核查",
            }),
            el("span", { className: "dm-muted tnum", text: `并发耗时 ${rec.elapsed_ms || 0} ms` })
          )
        );
        for (const rt of rec.tables || []) {
          const sumTxt = (rt.columns || [])
            .map((c) => `SUM(${c.source_column})=${c.target_sum}(差 ${c.diff})`)
            .join(" · ");
          recBox.appendChild(
            el(
              "div",
              { className: "dm-flex-between", style: { fontSize: "12px" } },
              el("span", { className: "mono", text: `${rt.table_key} → ${rt.target_key}` }),
              el("span", {
                className: "mono tnum",
                text: `行数 ${rt.source_rows}/${rt.target_rows}(差 ${rt.row_diff})${sumTxt ? " · " + sumTxt : ""}`,
              })
            )
          );
        }
      }
      card.appendChild(recBox);
    }

    const tblList = el("div", { className: "dm-card dm-list" });
    for (const ts of snap.table_states || []) {
      const tErrs = Array.isArray(ts.errors) ? ts.errors : [];
      const tErrDetails = Array.isArray(ts.error_details) ? ts.error_details : [];
      const tFailed = ts.status === "failed" || tErrs.length > 0 || tErrDetails.length > 0;
      const metaNodes = [
        el(
          "div",
          { className: "dm-flex-row" },
          el("span", { className: "mono dm-title-sm", text: `${ts.table_key} → ${ts.tgt_key || ""}` }),
          el("span", {
            className: tFailed ? "dm-tag dm-tag-prod" : "dm-muted tnum",
            text: `${fmtRows(ts.rows_done)} 行 · ${ts.status}`,
          })
        ),
      ];
      if (tFailed) {
        const firstMsg = tErrDetails[0]?.message || tErrs[0] || "执行失败，请查看详细日志";
        metaNodes.push(
          el("div", {
            className: "dm-table-err-line mono",
            title: firstMsg,
            text: `${tErrDetails[0]?.stage_label ? `[${tErrDetails[0].stage_label}] ` : ""}${firstMsg}`,
          })
        );
      }
      if (ts.fallback_reason) {
        metaNodes.push(
          el("div", {
            className: "dm-muted mono",
            style: { fontSize: "11px", marginTop: "3px", color: "var(--status-warn, #b45309)" },
            text: `Rust 握手降级原因：${ts.fallback_reason}`,
          })
        );
      }
      const rowBtns = [];
      if (tFailed) {
        rowBtns.push(
          el("button", {
            type: "button",
            className: "mac-btn",
            style: { padding: "3px 10px", fontSize: "12px" },
            text: "失败详情",
            onClick: () => openLogViewer(ts.table_key),
          })
        );
      }
      rowBtns.push(
        el("button", {
          type: "button",
          className: "mac-btn",
          style: { padding: "3px 10px", fontSize: "12px" },
          text: "SQL 存证",
          onClick: () => openSqlProofSheet({ title: ts.table_key, sqls: ts.sql_proofs || [] }),
        })
      );
      tblList.appendChild(
        el(
          "div",
          { className: "dm-row", style: { padding: "10px 14px" } },
          el("div", { style: { minWidth: "0", flex: "1" } }, ...metaNodes),
          el("div", { className: "dm-flex-row" }, ...rowBtns)
        )
      );
    }
    card.appendChild(tblList);

    const sha = snap.receipt?.sha256_digest || "";
    const actions = el("div", { className: "dm-flex-row" });
    if (!isDone) {
      actions.appendChild(
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          disabled: this.resumingJob,
          text: this.resumingJob ? "续跑启动中..." : "续跑未完成分片（禁清表）",
          onClick: async () => {
            if (this.resumingJob) return;
            this.resumingJob = true;
            this.render();
            try {
              const res = await migratorApi.resumeJob(snap.job_id, "unfinished");
              this.resumingJob = false;
              this.attachRunningJob(res.job_id || res.job?.job_id, res.job);
            } catch (err) {
              this.resumingJob = false;
              Toast.error(err.message || "续跑失败");
              if (this.step !== 3) this.render();
            }
          },
        })
      );
    }
    actions.appendChild(
      el("button", {
        type: "button",
        className: "mac-btn",
        text: hasDiag ? "诊断剖析" : "详细日志",
        onClick: () => openLogViewer("", hasDiag && !hasFailure ? "perf" : ""),
      })
    );
    if (snap.receipt?.receipt_id || snap.job_id) {
      actions.appendChild(
        el("button", {
          type: "button",
          className: "mac-btn",
          text: hasDiag ? "导出 .md" : "导出详细日志",
          onClick: async (e) => {
            const btn = e.currentTarget;
            if (btn.disabled) return;
            const orig = btn.textContent;
            btn.disabled = true;
            btn.textContent = "导出中...";
            try {
              const fmt = hasDiag ? "md" : "log";
              if (snap.receipt?.receipt_id) {
                await migratorApi.downloadReceipt(snap.receipt.receipt_id, fmt);
              } else {
                await migratorApi.downloadJobDiagnosticLog(snap.job_id, fmt);
              }
            } catch (err) {
              Toast.error(err.message || "导出详细日志失败");
            } finally {
              btn.disabled = false;
              btn.textContent = orig;
            }
          },
        })
      );
      if (hasDiag) {
        actions.appendChild(
          el("button", {
            type: "button",
            className: "mac-btn",
            text: "导出 .jsonl",
            onClick: async (e) => {
              const btn = e.currentTarget;
              if (btn.disabled) return;
              btn.disabled = true;
              btn.textContent = "导出中...";
              try {
                if (snap.receipt?.receipt_id) {
                  await migratorApi.downloadReceipt(snap.receipt.receipt_id, "jsonl");
                } else {
                  await migratorApi.downloadJobDiagnosticLog(snap.job_id, "jsonl");
                }
              } catch (err) {
                Toast.error(err.message || "导出 JSONL 轨迹失败");
              } finally {
                btn.disabled = false;
                btn.textContent = "导出 .jsonl";
              }
            },
          })
        );
      }
    }
    if (snap.receipt?.receipt_id) {
      actions.appendChild(
        el("button", {
          type: "button",
          className: "mac-btn",
          text: "导出 HTML 凭证",
          onClick: async (e) => {
            const btn = e.currentTarget;
            if (btn.disabled) return;
            btn.disabled = true;
            btn.textContent = "导出中...";
            try {
              await migratorApi.downloadReceipt(snap.receipt.receipt_id, "html");
            } catch (err) {
              Toast.error(err.message || "导出验收凭证失败");
            } finally {
              btn.disabled = false;
              btn.textContent = "导出 HTML 凭证";
            }
          },
        })
      );
    }
    actions.appendChild(
      el("button", {
        type: "button",
        className: isDone ? "mac-btn mac-btn-primary" : "mac-btn",
        text: "再来一笔",
        onClick: () => {
          this.activeJobId = "";
          this.preflightData = null;
          this.goStep(1);
        },
      })
    );

    card.appendChild(
      el(
        "div",
        { className: "dm-flex-between", style: { paddingTop: "12px", borderTop: "1px solid var(--os-border)" } },
        el("span", {
          className: "mono dm-muted",
          text: sha ? `SHA-256 · ${sha.slice(0, 20)}…` : "本地私有审计已落盘",
        }),
        actions
      )
    );

    this.stage.appendChild(card);
  }
}
