/**
 * 执行回执 / 审计日志中心 (views/audit_panel.js)
 * Apple Wallet 交易账单式设计：单行筛选 → 精简批次清单 → 同款 Apple Pay 清晰回执单
 */

import { clearEl, el } from "/js/core/dom.js";
import { Modal } from "/js/ui/modal.js";
import { Toast } from "/js/ui/toast.js";
import { toolkitApi } from "../api.js";
import {
  buildReceiptCard,
  formatCompactCount,
  openBackupCleanupModal,
  statusVisualMeta,
} from "./receipt_card.js";

function syncSelectTitle(sel) {
  if (!sel) return;
  const opt = sel.options?.[sel.selectedIndex];
  sel.title = opt ? opt.text : "";
}

function countDaysFromTargetExpr(raw) {
  const tokens = String(raw || "")
    .split(/[,，;\n]+/)
    .map((x) => x.trim())
    .filter(Boolean);
  if (!tokens.length) return 0;
  const parseDay = (s) => {
    const m = String(s || "").trim().match(/^(\d{4})[-/.]?(\d{2})[-/.]?(\d{2})$/);
    if (!m) return null;
    const d = Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
    return Number.isNaN(d) ? null : d;
  };
  const set = new Set();
  for (const tok of tokens) {
    const parts = tok.split(/\s*(?:~|\.\.|至|到)\s*/);
    if (parts.length === 1) {
      const d = parseDay(parts[0]);
      if (d !== null) set.add(d);
    } else if (parts.length === 2) {
      let a = parseDay(parts[0]);
      let b = parseDay(parts[1]);
      if (a !== null && b !== null) {
        if (a > b) [a, b] = [b, a];
        const span = Math.min(3660, Math.round((b - a) / 86400000) + 1);
        for (let i = 0; i < span; i += 1) set.add(a + i * 86400000);
      }
    }
  }
  return set.size;
}

function summarizeTablesFromItems(items = []) {
  const byTbl = new Map();
  for (const it of items) {
    const fq = it.schema_name ? `${it.schema_name}.${it.table_name}` : it.table_name || "";
    if (!fq) continue;
    if (it.phase === "TABLE_SUMMARY") {
      byTbl.set(fq, {
        fq_name: fq,
        status: it.status || "SUCCESS",
        inserted_rows: Number(it.affected_rows || 0),
        duration_ms: Number(it.duration_ms || 0),
        message: it.error_message || statusVisualMeta(it.status).label,
      });
    } else if (!byTbl.has(fq)) {
      byTbl.set(fq, {
        fq_name: fq,
        status: it.status || "SUCCESS",
        inserted_rows: Number(it.affected_rows || 0),
        duration_ms: Number(it.duration_ms || 0),
        message: it.error_message || it.action_type || "",
      });
    }
  }
  return Array.from(byTbl.values());
}

export class AuditPanel {
  constructor({ getConnections, onRerunFromAudit, onTotalChanged = null, onCleanupBackupsCompleted = null }) {
    this.getConnections = getConnections;
    this.onRerunFromAudit = onRerunFromAudit;
    this.onTotalChanged = onTotalChanged;
    this.onCleanupBackupsCompleted = onCleanupBackupsCompleted;

    this.root = el("div", { className: "tk-canvas-scroll" });
    this.filters = {
      toolId: "",
      status: "",
      connectionId: "",
      keyword: "",
      page: 1,
      pageSize: 20,
    };
    this.runs = [];
    this.total = 0;
    this.selectedDetail = null;
    this.aiDiagCache = new Map();
    this.loading = false;
    this.snapshotOpen = false;
    this._lastAnimatedRunId = "";
    this._cleanedBackupsByRun = new Map();
    this._kwTimer = null;
  }

  destroy() {
    clearTimeout(this._kwTimer);
  }

  async loadRuns({ openRunId = "" } = {}) {
    this.loading = true;
    this.render();
    try {
      const res = await toolkitApi.listAuditRuns({
        toolId: this.filters.toolId,
        status: this.filters.status,
        connectionId: this.filters.connectionId,
        keyword: this.filters.keyword,
        page: this.filters.page,
        pageSize: this.filters.pageSize,
      });
      this.runs = res.items || [];
      this.total = Number(res.total || 0);
      if (!this.filters.toolId && !this.filters.status && !this.filters.connectionId && !this.filters.keyword) {
        this.onTotalChanged?.(this.total);
      }
      if (openRunId) {
        await this.loadRunDetail(openRunId);
        return;
      }
      if (this.selectedDetail) {
        const curId = this.selectedDetail.run?.run_id;
        if (curId && !this.runs.some((r) => r.run_id === curId)) {
          this.selectedDetail = null;
        }
      }
      if (!this.selectedDetail && this.runs.length) {
        await this.loadRunDetail(this.runs[0].run_id);
        return;
      }
    } catch (err) {
      Toast.error(err.message || "加载执行回执失败");
    } finally {
      this.loading = false;
      this.render();
    }
  }

  async loadRunDetail(runId) {
    if (!runId) return;
    try {
      this.selectedDetail = await toolkitApi.getAuditRun(runId);
      this.render();
    } catch (err) {
      Toast.error(err.message || "加载回执详情失败");
    }
  }

  _buildNormalizedReceipt(detail) {
    const run = detail.run || {};
    const items = detail.items || [];
    const params = run.params || {};
    const snap = run.plan_snapshot || {};
    const toolId = String(run.tool_id || "copy_date");

    if (toolId === "dws_session_guard") {
      const sessions = items.map((it) => {
        const rawTbl = String(it.table_name || "").trim();
        const incMatch = rawTbl.match(/^(TXN|QUERY|LOCK):(.+)$/i);
        const targetKind = incMatch ? incMatch[1].toLowerCase() : "";
        const targetId = incMatch ? String(incMatch[2] || "").trim() : "";
        const pidVal = incMatch
          ? /^\d+$/.test(targetId)
            ? Number(targetId)
            : 0
          : rawTbl.replace(/^PID:/i, "") || it.seq;
        const userIp = String(it.target_date || "-@local");
        const [usename, clientIp] = userIp.includes("@") ? userIp.split("@", 2) : [userIp, "local"];
        const sqlLines = String(it.executed_sql || "").split("\n");
        const metaLine = sqlLines.find((l) => l.startsWith("-- ")) || "";
        const sqlPreviewMatch = metaLine.match(/sql=(.*)$/);
        return {
          coorname: it.schema_name || (incMatch ? "Inceptor-HS2" : "local"),
          pid: pidVal,
          target_kind: targetKind,
          target_id: targetId,
          usename: usename || "-",
          client_ip: clientIp || "local",
          status: it.status || "SUCCESS",
          short_query: sqlPreviewMatch ? sqlPreviewMatch[1] : "",
          error: it.error_message || "",
        };
      });
      const nodes = Array.isArray(snap.nodes)
        ? snap.nodes
        : Array.from(new Set(sessions.map((s) => s.coorname).filter(Boolean)));
      return {
        tool_id: toolId,
        run_id: run.run_id,
        status: run.status,
        mode: snap.mode || params.mode || "guard",
        connection_name: run.connection_name || run.connection_id || "",
        audit_digest: run.audit_digest || "",
        digest_valid: detail.digest_valid,
        error: run.error_message || "",
        message: snap.conclusion || "",
        report_text: run.report_text || "",
        target_tables: snap.target_tables || params.target_tables || params.selected_tables || [],
        summary: {
          total_killed: Number(snap.total_killed ?? run.succeeded_tables ?? 0),
          total_gone: Number(snap.total_gone ?? run.skipped_tables ?? 0),
          total_failed: Number(snap.total_failed ?? run.failed_tables ?? 0),
          quiet_sec: Number(snap.quiet_sec ?? 0),
          quiet_target_sec: Number(snap.quiet_target_sec ?? run.options?.quiet_seconds ?? 10),
          poll_rounds: Number(snap.poll_rounds ?? 1),
          nodes,
          duration_ms: Number(run.duration_ms || 0),
        },
        sessions,
      };
    }

    if (toolId === "ddl_extract_restore") {
      const tables = summarizeTablesFromItems(items.filter((it) => it.phase === "TABLE_SUMMARY"));
      const failedTables = tables
        .filter((t) => String(t.status || "").toUpperCase() === "FAILED")
        .map((t) => t.fq_name);
      const connLabel =
        snap.source_connection_name && snap.target_connection_name
          ? `${snap.source_connection_name} → ${snap.target_connection_name}`
          : run.connection_name || run.connection_id || "";
      const targetConnId =
        run.target_connection_id || snap.target_connection_id || params.target_connection_id || run.connection_id || "";
      return {
        tool_id: toolId,
        run_id: run.run_id,
        status: run.status,
        mode: snap.mode || params.mode || "direct_sync",
        snapshot_id: snap.snapshot_id || "",
        snapshot_name: snap.snapshot_name || "",
        target_connection_id: targetConnId,
        connection_name: connLabel,
        dialect_direction: snap.dialect_direction || "",
        audit_digest: run.audit_digest || "",
        digest_valid: detail.digest_valid,
        error: run.error_message || "",
        report_text: run.report_text || "",
        backup_tables: Array.isArray(snap.backup_tables) ? snap.backup_tables : [],
        _cleanedBackupFqs: this._cleanedBackupsByRun.get(run.run_id) || new Set(),
        summary: {
          matched_tables: Number(run.matched_tables || tables.length),
          succeeded_tables: Number(run.succeeded_tables || 0),
          failed_tables: Number(run.failed_tables || 0),
          skipped_tables: Number(run.skipped_tables || 0),
          created_count: Number(snap.created_count || 0),
          rebuilt_count: Number(snap.rebuilt_count || 0),
          backed_up_count: Number(snap.backed_up_count || 0),
          dropped_count: Number(snap.dropped_count ?? run.succeeded_tables ?? 0),
          already_gone_count: Number(snap.already_gone_count ?? run.skipped_tables ?? 0),
          restored_tables_count: Number(snap.restored_tables_count || 0),
          total_inserted_rows: Number(run.total_inserted_rows || snap.restored_rows || 0),
          fk_total: Number(snap.fk_total || 0),
          fk_succeeded: Number(snap.fk_succeeded || 0),
          fk_failed: Number(snap.fk_failed || 0),
          partitioned_count: Number(snap.partitioned_count || 0),
          source_db_type: run.db_type || "",
          duration_ms: Number(run.duration_ms || 0),
        },
        tables: tables.map((t) => ({ ...t, restored_rows: t.inserted_rows, col_count: t.inserted_rows })),
        failed_tables: failedTables,
      };
    }

    const tables = summarizeTablesFromItems(items);
    const failedTables = tables
      .filter((t) => String(t.status || "").toUpperCase() === "FAILED")
      .map((t) => t.fq_name);
    const dateFlow =
      params.source_date && params.target_date
        ? `${params.source_date} → ${params.target_date}`
        : "";
    const daysCnt = countDaysFromTargetExpr(params.target_date);
    return {
      tool_id: toolId,
      run_id: run.run_id,
      status: run.status,
      connection_name: run.connection_name || run.connection_id || "",
      audit_digest: run.audit_digest || "",
      digest_valid: detail.digest_valid,
      error: run.error_message || "",
      report_text: run.report_text || "",
      date_flow_label: dateFlow,
      days_label: daysCnt > 0 ? `${daysCnt} 天` : "-",
      options: run.options || {},
      summary: {
        matched_tables: Number(run.matched_tables || tables.length),
        succeeded_tables: Number(run.succeeded_tables || 0),
        failed_tables: Number(run.failed_tables || 0),
        skipped_tables: Number(run.skipped_tables || 0),
        total_inserted_rows: Number(run.total_inserted_rows || 0),
        total_deleted_rows: Number(run.total_deleted_rows || 0),
        total_truncated_partitions: Number(run.total_truncated_partitions || 0),
        total_added_partitions: Number(run.total_added_partitions || 0),
        total_split_partitions: Number(run.total_split_partitions || 0),
        duration_ms: Number(run.duration_ms || 0),
        sampling: snap.sampling || null,
      },
      tables,
      failed_tables: failedTables,
    };
  }

  _renderFilterBar() {
    const conns = this.getConnections() || [];
    const toolSelect = el(
      "select",
      {
        className: "mac-input tk-inline-select",
        "aria-label": "按工具筛选回执",
        onChange: (e) => {
          syncSelectTitle(e.target);
          this.filters.toolId = e.target.value;
          this.filters.page = 1;
          this.loadRuns();
        },
      },
      [
        ["", "全部工具"],
        ["copy_date", "日期复制"],
        ["dws_session_guard", "表锁清场"],
        ["ddl_extract_restore", "结构同步"],
      ].map(([v, label]) => el("option", { value: v, selected: this.filters.toolId === v, text: label }))
    );
    syncSelectTitle(toolSelect);

    const statusSelect = el(
      "select",
      {
        className: "mac-input tk-inline-select",
        "aria-label": "按状态筛选回执",
        onChange: (e) => {
          syncSelectTitle(e.target);
          this.filters.status = e.target.value;
          this.filters.page = 1;
          this.loadRuns();
        },
      },
      [
        ["", "全部状态"],
        ["RUNNING", "执行中"],
        ["SUCCESS", "成功"],
        ["PARTIAL", "部分完成"],
        ["TIMEOUT", "已超时"],
        ["FAILED", "失败"],
        ["CANCELLED", "已中止"],
        ["INTERRUPTED", "异常中断"],
      ].map(([v, label]) => el("option", { value: v, selected: this.filters.status === v, text: label }))
    );
    syncSelectTitle(statusSelect);

    const connSelect = el(
      "select",
      {
        className: "mac-input tk-inline-select",
        "aria-label": "按数据源筛选回执",
        onChange: (e) => {
          syncSelectTitle(e.target);
          this.filters.connectionId = e.target.value;
          this.filters.page = 1;
          this.loadRuns();
        },
      },
      el("option", { value: "", text: "全部数据源" }),
      conns.map((c) =>
        el("option", {
          value: c.connection_id,
          selected: this.filters.connectionId === c.connection_id,
          text: `${c.name} (${c.db_type})`,
        })
      )
    );
    syncSelectTitle(connSelect);

    const kwInput = el("input", {
      className: "mac-input tk-search-input",
      placeholder: "搜索批次号或表名…",
      value: this.filters.keyword,
      onInput: (e) => {
        this.filters.keyword = e.target.value;
        this.filters.page = 1;
        clearTimeout(this._kwTimer);
        this._kwTimer = setTimeout(() => this.loadRuns(), 300);
      },
    });

    return el(
      "div",
      { className: "tk-filter-strip" },
      kwInput,
      toolSelect,
      statusSelect,
      connSelect,
      el("button", {
        type: "button",
        className: "mac-btn btn-xs",
        text: this.loading ? "刷新中…" : "刷新",
        disabled: this.loading,
        onClick: () => this.loadRuns(),
      })
    );
  }

  _renderWalletList() {
    const totalPages = Math.max(1, Math.ceil(this.total / this.filters.pageSize));
    const curPage = Math.min(this.filters.page, totalPages);
    const activeRunId = this.selectedDetail?.run?.run_id || "";

    const rows = this.runs.length
      ? this.runs.map((r) => {
          const isGuard = r.tool_id === "dws_session_guard";
          const isDdlSync = r.tool_id === "ddl_extract_restore";
          const vis = statusVisualMeta(r.status, r.tool_id);
          const params = r.params || {};
          const snap = r.plan_snapshot || {};
          const isCleanup = isDdlSync && (snap.mode === "cleanup_backups" || params.mode === "cleanup_backups");
          const rangeTxt = isGuard
            ? (params.target_tables || []).slice(0, 2).join("、") || "全库阻塞会话"
            : isCleanup
            ? snap.dialect_direction || "清理备份表"
            : isDdlSync
            ? snap.dialect_direction || (params.mode === "extract_only" ? "提取快照" : "跨库同步")
            : params.source_date && params.target_date
            ? `${params.source_date} → ${params.target_date}`
            : r.db_type || "";
          const metricTxt = isGuard
            ? `终结 ${Number(r.succeeded_tables || 0)} 进程`
            : isCleanup
            ? `清理 ${Number(r.succeeded_tables || 0)} 表`
            : isDdlSync
            ? `${Number(r.succeeded_tables || 0)} 表${Number(r.total_inserted_rows || 0) > 0 ? ` · ${formatCompactCount(r.total_inserted_rows)} 行` : ""}`
            : `${formatCompactCount(r.total_inserted_rows || 0)} 行`;
          const toolLabel = isGuard ? "表锁清场" : isCleanup ? "清理备份" : isDdlSync ? "结构同步" : "日期复制";
          const isSelected = r.run_id === activeRunId;
          return el(
            "button",
            {
              type: "button",
              className: `tk-inset-row tk-wallet-row ${isSelected ? "is-selected" : ""}`.trim(),
              onClick: () => this.loadRunDetail(r.run_id),
            },
            el(
              "div",
              { className: "tk-receipt-row-left" },
              el("span", { className: `tk-dot is-${vis.tone}` }),
              el(
                "div",
                { className: "tk-receipt-row-meta" },
                el(
                  "div",
                  { className: "tk-row" },
                  el("span", { className: "tk-receipt-tbl mono", text: r.run_id }),
                  el("span", { className: "tk-pill is-neutral", text: toolLabel })
                ),
                el("div", {
                  className: "tk-receipt-sub",
                  text: `${r.connection_name || r.db_type || "-"}${rangeTxt ? ` · ${rangeTxt}` : ""}`,
                })
              )
            ),
            el(
              "div",
              { className: "tk-wallet-right tabular-nums" },
              el("div", {
                className: "tk-wallet-rows",
                text: metricTxt,
              }),
              el("div", { className: "tk-muted-line", text: r.started_at || "" })
            )
          );
        })
      : [
          el(
            "div",
            { className: "tk-inset-row tk-receipt-empty" },
            el("span", { className: "tk-muted-line", text: this.loading ? "正在加载回执…" : "暂无执行回执" })
          ),
        ];

    return el(
      "div",
      { className: "tk-sheet-stack" },
      el("div", { className: "tk-inset-group" }, rows),
      totalPages > 1
        ? el(
            "div",
            { className: "tk-pagination" },
            el("span", {
              className: "tabular-nums",
              text: `第 ${curPage} / ${totalPages} 页 · 共 ${this.total} 笔`,
            }),
            el(
              "div",
              { className: "tk-row" },
              el("button", {
                type: "button",
                className: "mac-btn btn-xs",
                text: "上一页",
                disabled: curPage <= 1 || this.loading,
                onClick: () => {
                  this.filters.page = Math.max(1, curPage - 1);
                  this.loadRuns();
                },
              }),
              el("button", {
                type: "button",
                className: "mac-btn btn-xs",
                text: "下一页",
                disabled: curPage >= totalPages || this.loading,
                onClick: () => {
                  this.filters.page = Math.min(totalPages, curPage + 1);
                  this.loadRuns();
                },
              })
            )
          )
        : null
    );
  }

  async _handleTerminateRun(runId) {
    if (!runId) return;
    const confirmed = await Modal.confirm({
      title: "中止执行中任务",
      message: `确认中止批次 ${runId} 并释放相关表锁？`,
      confirmText: "确认中止",
      cancelText: "取消",
      danger: true,
    });
    if (!confirmed) return;
    try {
      const res = await toolkitApi.terminateAuditRun(runId);
      const nextStatus = String(res?.status || "").toUpperCase();
      if (nextStatus === "INTERRUPTED") {
        Toast.success("已自动收敛为中断状态");
      } else {
        Toast.success("任务已中止并释放表锁");
      }
      await this.loadRuns({ openRunId: runId });
    } catch (err) {
      Toast.error(err.message || "中止任务失败");
    }
  }

  _renderSelectedDetail() {
    if (!this.selectedDetail?.run) return null;
    const run = this.selectedDetail.run;
    const items = this.selectedDetail.items || [];
    const normalized = this._buildNormalizedReceipt(this.selectedDetail);

    const shouldAnimate = Boolean(run.run_id && run.run_id !== this._lastAnimatedRunId);
    if (run.run_id) this._lastAnimatedRunId = run.run_id;

    const card = buildReceiptCard({
      receipt: normalized,
      mode: "history",
      animate: shouldAnimate,
      preloadedItems: items,
      aiDiagCache: this.aiDiagCache,
      onTerminateRun: (runId) => this._handleTerminateRun(runId),
      onRetryFailed: (failedTables, runId) =>
        this.onRerunFromAudit?.(run, { retryFailedOnly: true, failedTables, parentRunId: runId }),
      onRerun:
        normalized.mode === "cleanup_backups"
          ? null
          : () => this.onRerunFromAudit?.(run, { retryFailedOnly: false }),
      onCleanupBackups: ({ runId, connectionId }) => {
        openBackupCleanupModal({
          connectionId: connectionId || normalized.target_connection_id || "",
          runId,
          connections: this.getConnections() || [],
          onCleaned: (res) => {
            const set = this._cleanedBackupsByRun.get(run.run_id) || new Set();
            for (const fq of [...(res.dropped_fqs || []), ...(res.already_gone_fqs || [])]) {
              const low = String(fq || "").toLowerCase();
              if (low) {
                set.add(low);
                if (low.includes(".")) set.add(low.split(".", 2)[1]);
              }
            }
            this._cleanedBackupsByRun.set(run.run_id, set);
            this.render();
            this.onCleanupBackupsCompleted?.(res);
          },
        });
      },
    });

    const snapshotDetails = el(
      "details",
      {
        className: "tk-details-quiet",
        open: this.snapshotOpen,
        onToggle: (e) => {
          this.snapshotOpen = Boolean(e.target.open);
        },
      },
      el("summary", { text: "存证与环境快照" }),
      el(
        "div",
        { className: "tk-details-body" },
        el("div", { className: "tk-muted-line mono", text: `目标：${run.connection_target_snapshot || "-"}` }),
        el("div", {
          className: "tk-muted-line mono",
          text: `摘要：${run.audit_digest || "-"}`,
        }),
        el(
          "div",
          { className: "tk-row" },
          el("button", {
            type: "button",
            className: "mac-btn btn-xs",
            text: "导出 .json",
            onClick: () => toolkitApi.exportAuditRun(run.run_id, "json"),
          }),
          el("button", {
            type: "button",
            className: "mac-btn btn-xs",
            text: "导出 .txt",
            onClick: () => toolkitApi.exportAuditRun(run.run_id, "txt"),
          })
        )
      )
    );

    return el("div", { className: "tk-sheet-stack" }, card, snapshotDetails);
  }

  render() {
    const prevTop = this.root.scrollTop;
    const headerBar = el(
      "div",
      { className: "tk-stage-bar" },
      el("h2", { className: "tk-stage-title", text: "历史执行回执" }),
      el("span", { className: "tk-muted-line tabular-nums", text: `共 ${this.total} 笔` })
    );

    clearEl(
      this.root,
      el(
        "div",
        { className: "tk-center-stage" },
        headerBar,
        this._renderFilterBar(),
        this._renderWalletList(),
        this._renderSelectedDetail()
      )
    );
    this.root.scrollTop = prevTop;
  }
}
