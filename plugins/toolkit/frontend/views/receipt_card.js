/**
 * Apple Pay 风格共享回执单与按需弹窗组件 (views/receipt_card.js)
 * 供「第 4 步：完成回执」与「执行回执（历史审计）」共同复用，保证视觉与交互完全统一。
 * 严格遵循零 innerHTML / 零原生阻塞弹窗。
 */

import { badge, clearEl, copyText, el, svgIcon } from "/js/core/dom.js";
import { Modal } from "/js/ui/modal.js";
import { SqlCodeBox } from "/js/ui/sql_code_box.js";
import { Toast } from "/js/ui/toast.js";
import { toolkitApi } from "../api.js";

export function formatCompactCount(val) {
  const n = Number(val || 0);
  if (!Number.isFinite(n)) return "0";
  if (Math.abs(n) >= 100000000) {
    return `${(n / 100000000).toFixed(2).replace(/\.?0+$/, "")} 亿`;
  }
  if (Math.abs(n) >= 10000) {
    return `${(n / 10000).toFixed(1).replace(/\.0$/, "")} 万`;
  }
  return n.toLocaleString("zh-CN");
}

export function formatDurationCompact(ms) {
  const sec = Number(ms || 0) / 1000;
  if (!Number.isFinite(sec) || sec <= 0) return "0.0s";
  if (sec < 60) return `${sec.toFixed(1)}s`;
  const m = Math.floor(sec / 60);
  const s = Math.round(sec % 60);
  return `${m}m ${s}s`;
}

export function statusVisualMeta(status, toolId = "") {
  const s = String(status || "").toUpperCase();
  const isGuard = toolId === "dws_session_guard";
  const isDdlSync = toolId === "ddl_extract_restore";
  if (s === "SUCCESS") {
    return {
      tone: "success",
      symbol: "✓",
      title: isGuard ? "目标表已清场释放" : isDdlSync ? "结构同步已完成" : "复制已完成",
      label: "成功",
    };
  }
  if (s === "TIMEOUT") {
    return { tone: "warning", symbol: "◷", title: "守护已超时", label: "已超时" };
  }
  if (s === "PARTIAL") {
    return {
      tone: "warning",
      symbol: "!",
      title: isGuard ? "部分进程未释放" : "部分完成",
      label: "部分完成",
    };
  }
  if (s === "CANCELLED") {
    return {
      tone: "warning",
      symbol: "■",
      title: isGuard ? "守护已手动停止" : isDdlSync ? "同步已中止" : "任务已中止",
      label: "已中止",
    };
  }
  if (s === "SKIPPED") {
    return { tone: "warning", symbol: "↷", title: "已跳过", label: "已跳过" };
  }
  if (s === "RUNNING") {
    return { tone: "primary", symbol: "◌", title: "执行中", label: "执行中" };
  }
  return {
    tone: "error",
    symbol: "×",
    title: isGuard ? "清场失败" : isDdlSync ? "同步失败" : "执行失败",
    label: "失败",
  };
}

export async function openAiDiagnoseModal(runId, cacheMap = null) {
  if (!runId) return;
  const bodyEl = el("div", { className: "tk-sheet-stack" });

  const renderDiag = (diag) => {
    clearEl(
      bodyEl,
      el(
        "div",
        { className: "tk-row" },
        svgIcon("sparkles", 14),
        badge(diag.source === "llm" ? `AI · ${diag.model}` : "规则归因", "warn")
      ),
      el("pre", { className: "tk-pre-box", text: diag.diagnosis || "暂无诊断建议" })
    );
  };

  const cached = cacheMap?.get(runId);
  if (cached) {
    renderDiag(cached);
  } else {
    clearEl(bodyEl, el("div", { className: "tk-muted-line", text: "正在分析异常原因与处理建议…" }));
  }

  Modal.open({
    title: `AI 失败归因 · ${runId}`,
    width: "min(560px, 92vw)",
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
    const diag = await toolkitApi.aiDiagnoseRun(runId);
    cacheMap?.set(runId, diag);
    renderDiag(diag);
  } catch (err) {
    clearEl(
      bodyEl,
      el("div", { className: "tk-inline-alert is-error", text: err.message || "AI 归因失败" })
    );
  }
}

export async function openStepSqlModal({ runId, tableFq = "", preloadedItems = null }) {
  if (!runId) return;
  const bodyEl = el("div", { className: "tk-sheet-stack" });
  clearEl(bodyEl, el("div", { className: "tk-muted-line", text: "正在读取不可变审计步骤…" }));

  Modal.open({
    title: tableFq ? `SQL 存证 · ${tableFq}` : `审计步骤 · ${runId}`,
    width: "min(680px, 94vw)",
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

  try {
    let items = preloadedItems;
    if (!Array.isArray(items)) {
      const detail = await toolkitApi.getAuditRun(runId);
      items = detail.items || [];
    }
    const filtered = tableFq
      ? items.filter((it) => {
          const fq = it.schema_name ? `${it.schema_name}.${it.table_name}` : it.table_name;
          return fq === tableFq || it.table_name === tableFq;
        })
      : items;
    const displayItems = filtered.length ? filtered : items;

    const sqlLines = displayItems
      .map((it) => {
        const head = `-- #${it.seq} [${it.action_type || it.phase}] ${it.target_date || "-"} · ${it.status}${
          it.affected_rows ? ` · ${it.affected_rows} 行` : ""
        }`;
        const body = it.executed_sql ? it.executed_sql : it.error_message ? `-- ${it.error_message}` : "-- (无 SQL)";
        return `${head}\n${body}`;
      })
      .join("\n\n");

    const sqlBox = new SqlCodeBox({
      title: `${runId}${tableFq ? ` · ${tableFq}` : ""} (${displayItems.length} 步)`,
      filename: `${runId}_audit.sql`,
      downloadLabel: ".sql",
      readOnly: true,
      placeholder: "步骤实际执行 SQL（只读审计留痕）",
      minHeight: "220px",
      value: sqlLines || "-- 暂无可执行 SQL 步骤",
    });

    const stepSummaryList = el(
      "div",
      { className: "tk-inset-group tk-step-compact-list" },
      displayItems.slice(0, 40).map((it) => {
        const tone = statusVisualMeta(it.status).tone;
        return el(
          "div",
          { className: "tk-inset-row tk-step-mini-row" },
          el(
            "div",
            { className: "tk-row" },
            el("span", { className: `tk-dot is-${tone}` }),
            el("span", { className: "mono tk-step-seq", text: `#${it.seq}` }),
            el("span", { className: "tk-step-act", text: it.action_type || it.phase }),
            it.target_date ? el("span", { className: "tk-muted-tag mono", text: it.target_date }) : null
          ),
          el(
            "span",
            {
              className: "tk-muted-line tk-step-detail tabular-nums",
              title: it.error_message || "",
              text: it.error_message
                ? it.error_message
                : `${it.affected_rows || 0} 行 · ${it.duration_ms || 0}ms`,
            }
          )
        );
      })
    );

    clearEl(bodyEl, sqlBox.root, stepSummaryList);
  } catch (err) {
    clearEl(
      bodyEl,
      el("div", { className: "tk-inline-alert is-error", text: err.message || "加载步骤存证失败" })
    );
  }
}

export function openRawReportModal(runId, reportText) {
  const reportBox = new SqlCodeBox({
    title: `经典文本回执 · ${runId}`,
    filename: `copy_date_${runId}.txt`,
    downloadLabel: ".txt",
    readOnly: true,
    placeholder: "经典文本执行报告（只读）",
    minHeight: "260px",
    value: reportText || "",
  });

  Modal.open({
    title: "文本执行报告",
    width: "min(640px, 94vw)",
    body: el("div", { className: "tk-sheet-stack" }, reportBox.root),
    footer: [
      el("button", {
        type: "button",
        className: "mac-btn",
        text: "复制全文",
        onClick: async () => {
          await copyText(reportText || "");
          Toast.success("已复制文本报告");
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

/**
 * 构建标准化 Apple Pay 风格回执单 DOM
 */
export function buildReceiptCard({
  receipt,
  mode = "stage", // "stage" | "history"
  preloadedItems = null,
  aiDiagCache = null,
  onRetryFailed = null,
  onNewJob = null,
  onRerun = null,
  onOpenHistory = null,
  onRestoreSnapshot = null,
}) {
  const runId = receipt.run_id || "";
  const toolId = String(receipt.tool_id || "copy_date");
  const isSessionGuard = toolId === "dws_session_guard";
  const isDdlSync = toolId === "ddl_extract_restore";
  const status = String(receipt.status || "FAILED").toUpperCase();
  const vis = statusVisualMeta(status, toolId);
  const summary = receipt.summary || {};

  const handleExport = async (fmt) => {
    try {
      await toolkitApi.exportAuditRun(runId, fmt);
      Toast.success(`已导出 .${fmt} 审计回执`);
    } catch (err) {
      Toast.error(err.message || "导出失败");
    }
  };

  const digest = String(receipt.audit_digest || "");
  const shortDigest = digest.length > 20 ? `${digest.slice(0, 14)}…${digest.slice(-6)}` : digest;

  let heroTitle = vis.title;
  let kpiItems = [];
  let ledgerRows = [];
  let failedTables = [];
  let footRightText = receipt.date_flow_label || "";

  if (isSessionGuard) {
    const sessions = receipt.sessions || [];
    const totalKilled = Number(summary.total_killed ?? summary.succeeded_tables ?? 0);
    const quietSec = Number(summary.quiet_sec ?? 0);
    const quietTarget = Number(summary.quiet_target_sec ?? 10);
    const pollRounds = Number(summary.poll_rounds ?? 1);
    const nodes = Array.isArray(summary.nodes) ? summary.nodes : [];
    const isSingle = receipt.mode === "single";

    if (status === "SUCCESS" && isSingle) {
      heroTitle = "精准查杀已完成";
    }
    const quietStatusTxt = isSingle
      ? "单次查杀"
      : status === "SUCCESS"
      ? `静默 ${quietSec}/${quietTarget}s`
      : status === "TIMEOUT"
      ? "超时退出"
      : status === "CANCELLED"
      ? "手动停止"
      : `静默 ${quietSec}/${quietTarget}s`;

    kpiItems = [
      ["累计终结", `${totalKilled} 进程`],
      ["清场状态", quietStatusTxt],
      ["巡检轮次", `${pollRounds} 轮`],
      ["涉及节点", nodes.length ? `${nodes.length} 节点` : "-"],
    ];
    footRightText = (receipt.target_tables || []).length
      ? `目标表：${(receipt.target_tables || []).slice(0, 3).join("、")}${
          (receipt.target_tables || []).length > 3 ? ` 等 ${receipt.target_tables.length} 表` : ""
        }`
      : "全库阻塞会话";

    ledgerRows = sessions.length
      ? sessions.map((s) => {
          const sv = statusVisualMeta(s.status, toolId);
          const nodePid = `${s.coorname || "local"} · PID ${s.pid}`;
          const subTxt = s.error
            ? s.error
            : `${s.usename || "-"}@${s.client_ip || "local"}${s.short_query ? ` · ${s.short_query}` : ""}`;
          return el(
            "div",
            { className: "tk-inset-row tk-receipt-row" },
            el(
              "div",
              { className: "tk-receipt-row-left" },
              el("span", { className: `tk-dot is-${sv.tone}` }),
              el(
                "div",
                { className: "tk-receipt-row-meta" },
                el("div", { className: "tk-receipt-tbl mono", text: nodePid }),
                el("div", { className: "tk-receipt-sub", text: subTxt })
              )
            ),
            el(
              "div",
              { className: "tk-receipt-row-right" },
              el("span", { className: "tk-muted-line tabular-nums", text: sv.label }),
              el("button", {
                type: "button",
                className: "mac-btn btn-xs",
                text: "SQL 存证",
                onClick: () => openStepSqlModal({ runId, tableFq: `${s.coorname || "local"}.PID:${s.pid}`, preloadedItems }),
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
              text: receipt.error || receipt.message || "本次守护期间未发现需终结的阻塞进程",
            })
          ),
        ];
  } else if (isDdlSync) {
    const tables = receipt.tables || [];
    const isExtract = receipt.mode === "extract_only";
    failedTables =
      receipt.failed_tables ||
      tables.filter((t) => String(t.status || "").toUpperCase() === "FAILED").map((t) => t.fq_name);

    const succCnt = Number(summary.succeeded_tables ?? tables.filter((t) => t.status === "SUCCESS").length);
    const totalTables = Number(summary.matched_tables ?? tables.length);
    if (status === "SUCCESS" && isExtract) {
      heroTitle = "DDL 快照已提取";
    } else if (status === "PARTIAL" && failedTables.length) {
      heroTitle = `部分完成（${failedTables.length} 表失败）`;
    }

    if (isExtract) {
      kpiItems = [
        ["导出表数", `${succCnt} / ${totalTables}`],
        ["分区 / 外键", `${summary.partitioned_count || 0} / ${summary.fk_total || 0}`],
        ["源库方言", summary.source_db_type || "-"],
        ["快照状态", receipt.snapshot_id ? "已存档" : "未存档"],
      ];
    } else {
      const createdCnt = Number(summary.created_count || 0);
      const rebuiltCnt = Number(summary.rebuilt_count || 0);
      const restoredRows = Number(summary.total_inserted_rows || summary.restored_rows || 0);
      const fkTotal = Number(summary.fk_total || 0);
      const fkSucc = Number(summary.fk_succeeded || 0);
      kpiItems = [
        ["成功表数", `${succCnt} / ${totalTables}`],
        ["新建 / 重建", `新 ${createdCnt} · 建 ${rebuiltCnt}`],
        ["回插行数", formatCompactCount(restoredRows)],
        ["延迟外键", fkTotal > 0 ? `${fkSucc} / ${fkTotal}` : "无外键"],
      ];
    }
    footRightText = receipt.dialect_direction || "";

    ledgerRows = tables.length
      ? tables.map((t) => {
          const tv = statusVisualMeta(t.status, toolId);
          const fq = t.fq_name || (t.schema_name ? `${t.schema_name}.${t.table_name}` : t.table_name || "-");
          const metricText = isExtract
            ? `${t.col_count || 0} 列`
            : Number(t.restored_rows || 0) > 0
            ? `+${formatCompactCount(t.restored_rows)} 行`
            : formatDurationCompact(t.duration_ms);
          return el(
            "div",
            { className: "tk-inset-row tk-receipt-row" },
            el(
              "div",
              { className: "tk-receipt-row-left" },
              el("span", { className: `tk-dot is-${tv.tone}` }),
              el(
                "div",
                { className: "tk-receipt-row-meta" },
                el("div", { className: "tk-receipt-tbl mono", text: fq }),
                el("div", { className: "tk-receipt-sub", text: t.message || tv.label })
              )
            ),
            el(
              "div",
              { className: "tk-receipt-row-right" },
              el("span", { className: "tk-muted-line tabular-nums", text: metricText }),
              el("button", {
                type: "button",
                className: "mac-btn btn-xs",
                text: "SQL 存证",
                onClick: () => openStepSqlModal({ runId, tableFq: fq, preloadedItems }),
              })
            )
          );
        })
      : [
          el(
            "div",
            { className: "tk-inset-row tk-receipt-empty" },
            el("span", { className: "tk-muted-line", text: receipt.error || receipt.message || "本次未处理任何物理表" })
          ),
        ];
  } else {
    const tables = receipt.tables || [];
    failedTables =
      receipt.failed_tables ||
      tables.filter((t) => String(t.status || "").toUpperCase() === "FAILED").map((t) => t.fq_name);

    const succCnt = Number(summary.succeeded_tables ?? tables.filter((t) => t.status === "SUCCESS").length);
    const totalTables = Number(summary.matched_tables ?? tables.length);
    const insRows = Number(summary.total_inserted_rows || 0);
    const delRows = Number(summary.total_deleted_rows || 0);
    const truncP = Number(summary.total_truncated_partitions || 0);
    const addP = Number(summary.total_added_partitions || 0);
    const splitP = Number(summary.total_split_partitions || 0);
    const partSum =
      truncP || addP || splitP
        ? `截 ${truncP} · 增 ${addP}${splitP ? ` · 裂 ${splitP}` : ""}`
        : delRows > 0
        ? `删 ${formatCompactCount(delRows)}`
        : "无清理";

    heroTitle =
      status === "PARTIAL"
        ? `部分完成（${failedTables.length} 表失败）`
        : status === "FAILED" && totalTables === 0 && receipt.error
        ? "执行失败"
        : vis.title;

    kpiItems = [
      ["成功表数", `${succCnt} / ${totalTables}`],
      ["目标天数", receipt.days_label || `${receipt.days_count || "-"} 天`],
      ["总写入行", formatCompactCount(insRows)],
      ["清理 / 分区", partSum],
    ];

    ledgerRows = tables.length
      ? tables.map((t) => {
          const tv = statusVisualMeta(t.status, toolId);
          const fq = t.fq_name || (t.schema_name ? `${t.schema_name}.${t.table_name}` : t.table_name || "-");
          const metricText =
            String(t.status || "").toUpperCase() === "SUCCESS"
              ? `+${formatCompactCount(t.inserted_rows || 0)} 行`
              : formatDurationCompact(t.duration_ms);
          return el(
            "div",
            { className: "tk-inset-row tk-receipt-row" },
            el(
              "div",
              { className: "tk-receipt-row-left" },
              el("span", { className: `tk-dot is-${tv.tone}` }),
              el(
                "div",
                { className: "tk-receipt-row-meta" },
                el("div", { className: "tk-receipt-tbl mono", text: fq }),
                el("div", { className: "tk-receipt-sub", text: t.message || tv.label })
              )
            ),
            el(
              "div",
              { className: "tk-receipt-row-right" },
              el("span", { className: "tk-muted-line tabular-nums", text: metricText }),
              el("button", {
                type: "button",
                className: "mac-btn btn-xs",
                text: "SQL 存证",
                onClick: () => openStepSqlModal({ runId, tableFq: fq, preloadedItems }),
              })
            )
          );
        })
      : [
          el(
            "div",
            { className: "tk-inset-row tk-receipt-empty" },
            el("span", { className: "tk-muted-line", text: receipt.error || receipt.warning || "本次未命中可写入物理表" })
          ),
        ];
  }

  const hasErrorOrWarn =
    status === "FAILED" || status === "PARTIAL" || status === "TIMEOUT" || Boolean(receipt.error);
  const hasLedgerRows = isSessionGuard ? (receipt.sessions || []).length > 0 : (receipt.tables || []).length > 0;

  return el(
    "section",
    { className: "tk-apple-card tk-stage-enter tk-receipt-card" },
    // Hero status block
    el(
      "div",
      { className: "tk-receipt-hero" },
      el("div", { className: `tk-hero-glyph is-${vis.tone} tk-check-pop`, text: vis.symbol }),
      el("h2", { className: "tk-hero-title", text: heroTitle }),
      el(
        "div",
        { className: "tk-hero-sub tabular-nums" },
        el("span", { className: "mono", text: runId || "-" }),
        receipt.connection_name ? el("span", { text: "·" }) : null,
        receipt.connection_name ? el("span", { text: receipt.connection_name }) : null,
        el("span", { text: "·" }),
        el("span", { text: `耗时 ${formatDurationCompact(summary.duration_ms)}` })
      )
    ),
    receipt.error
      ? el("div", { className: "tk-inline-alert is-error", text: receipt.error })
      : null,
    // 4 KPI tiles
    el(
      "div",
      { className: "tk-kpi-4" },
      kpiItems.map(([label, value]) =>
        el(
          "div",
          { className: "tk-kpi-tile" },
          el("div", { className: "tk-kpi-label", text: label }),
          el("div", { className: "tk-kpi-val tabular-nums", text: value })
        )
      )
    ),
    // Grouped inset per-table receipt list
    el("div", { className: "tk-inset-group" }, ledgerRows),
    // Audit digest footnote
    el(
      "div",
      { className: "tk-receipt-foot" },
      el(
        "span",
        { className: "tk-row" },
        el("span", { className: `tk-dot is-${receipt.digest_valid === false ? "error" : "success"}` }),
        el("span", { text: receipt.digest_valid === false ? "摘要校验异常" : "SHA-256 已存证" }),
        shortDigest ? el("span", { className: "mono tk-digest-short", title: digest, text: shortDigest }) : null
      ),
      footRightText
        ? el("span", { className: "tabular-nums tk-muted-line", text: footRightText })
        : null
    ),
    // Action bar
    el(
      "div",
      { className: "tk-receipt-actions" },
      el(
        "div",
        { className: "tk-row" },
        runId
          ? el("button", {
              type: "button",
              className: "mac-btn btn-xs",
              text: "导出 .xlsx",
              onClick: () => handleExport("xlsx"),
            })
          : null,
        runId
          ? el("button", {
              type: "button",
              className: "mac-btn btn-xs",
              text: "导出 .csv",
              onClick: () => handleExport("csv"),
            })
          : null,
        receipt.report_text
          ? el("button", {
              type: "button",
              className: "mac-btn btn-xs",
              text: "文本报告",
              onClick: () => openRawReportModal(runId, receipt.report_text),
            })
          : null,
        isDdlSync && receipt.snapshot_id
          ? el("button", {
              type: "button",
              className: "mac-btn btn-xs",
              text: "下载 .sql",
              onClick: () => toolkitApi.exportDdlSnapshot(receipt.snapshot_id, "sql"),
            })
          : null,
        isDdlSync && receipt.snapshot_id
          ? el("button", {
              type: "button",
              className: "mac-btn btn-xs",
              text: "下载 meta.csv",
              onClick: () => toolkitApi.exportDdlSnapshot(receipt.snapshot_id, "csv"),
            })
          : null,
        runId && !hasLedgerRows
          ? el("button", {
              type: "button",
              className: "mac-btn btn-xs",
              text: "SQL 存证",
              onClick: () => openStepSqlModal({ runId, preloadedItems }),
            })
          : null,
        runId && hasErrorOrWarn
          ? el("button", {
              type: "button",
              className: "mac-btn btn-xs",
              text: "✦ AI 诊断",
              onClick: () => openAiDiagnoseModal(runId, aiDiagCache),
            })
          : null,
        mode === "stage" && runId && onOpenHistory
          ? el("button", {
              type: "button",
              className: "mac-btn btn-xs",
              text: "审计账本",
              onClick: () => onOpenHistory(runId),
            })
          : null
      ),
      el(
        "div",
        { className: "tk-row" },
        failedTables.length && onRetryFailed
          ? el("button", {
              type: "button",
              className: "mac-btn mac-btn-primary",
              text: `重试失败表 (${failedTables.length})`,
              onClick: () => onRetryFailed(failedTables, runId),
            })
          : null,
        isDdlSync && receipt.snapshot_id && onRestoreSnapshot
          ? el("button", {
              type: "button",
              className: "mac-btn",
              text: "去还原此快照 →",
              onClick: () => onRestoreSnapshot(receipt.snapshot_id),
            })
          : null,
        mode === "stage" && onNewJob
          ? el("button", {
              type: "button",
              className: failedTables.length ? "mac-btn" : "mac-btn mac-btn-primary",
              text: isSessionGuard ? "再次清场" : "再来一笔",
              onClick: () => onNewJob(),
            })
          : null,
        mode === "history" && onRerun
          ? el("button", {
              type: "button",
              className: failedTables.length ? "mac-btn" : "mac-btn mac-btn-primary",
              text: "带参数复跑",
              onClick: () => onRerun(),
            })
          : null
      )
    )
  );
}
