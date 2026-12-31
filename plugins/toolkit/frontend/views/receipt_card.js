/**
 * Apple Pay 风格共享回执单与按需弹窗组件 (views/receipt_card.js)
 * 供「第 4 步：完成回执」与「执行回执（历史审计）」共同复用，保证视觉与交互完全统一。
 * 严格遵循零 innerHTML / 零原生阻塞弹窗。
 */

import { badge, clearEl, copyText, el, formatBytes, svgIcon } from "/js/core/dom.js";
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

export function formatSamplingLabel(src) {
  if (!src || typeof src !== "object") return "";
  if (typeof src.label === "string" && src.label.trim()) return src.label.trim();
  const mode = String(src.sample_mode ?? src.mode ?? "all").trim().toLowerCase();
  const limitN = Math.round(Number(src.sample_limit ?? src.limit ?? 0));
  const pctNum = Number(src.sample_percent ?? src.percent ?? 10);
  if (mode === "limit" && Number.isFinite(limitN) && limitN >= 1) {
    return `限 ${limitN.toLocaleString("zh-CN")} 行/天`;
  }
  if (mode === "percent" && Number.isFinite(pctNum) && pctNum >= 0.01 && pctNum <= 100) {
    const pctStr = pctNum.toFixed(2).replace(/\.?0+$/, "");
    if (Number.isFinite(limitN) && limitN >= 1) {
      return `抽样 ${pctStr}% · 封顶 ${limitN.toLocaleString("zh-CN")} 行/天`;
    }
    return `抽样 ${pctStr}%`;
  }
  return "";
}

export function formatDurationCompact(ms) {
  const sec = Number(ms || 0) / 1000;
  if (!Number.isFinite(sec) || sec <= 0) return "0.0s";
  if (sec < 60) return `${sec.toFixed(1)}s`;
  const m = Math.floor(sec / 60);
  const s = Math.round(sec % 60);
  return `${m}m ${s}s`;
}

const BACKUP_NAME_IN_MSG_RE = /备份为\s*\[([^\]]+)\]/;
const BACKUP_TABLE_RE = /_bak_\d{8}_\d{6}(?:_\d+)?$/i;

function syncSelectTitle(sel) {
  if (!sel) return;
  const opt = sel.options?.[sel.selectedIndex];
  sel.title = opt ? opt.text : "";
}

/**
 * 从结构同步回执中提取本次产生的安全备份表清单（兼容 v1.1.0/v1.1.1 历史回执）
 */
export function extractReceiptBackupTables(receipt) {
  if (!receipt || receipt.tool_id !== "ddl_extract_restore") return [];
  if (receipt.mode === "extract_only" || receipt.mode === "cleanup_backups") return [];
  const out = [];
  const seen = new Set();

  const pushItem = (schemaName, tableName, originFq = "") => {
    const sch = String(schemaName || "").trim();
    const tbl = String(tableName || "").trim();
    if (!tbl || !BACKUP_TABLE_RE.test(tbl)) return;
    const fq = sch ? `${sch}.${tbl}` : tbl;
    const key = fq.toLowerCase();
    if (seen.has(key)) return;
    seen.add(key);
    out.push({ schema_name: sch, table_name: tbl, fq_name: fq, origin_fq_name: originFq });
  };

  for (const bt of receipt.backup_tables || []) {
    if (bt && typeof bt === "object") {
      pushItem(bt.schema_name, bt.table_name, bt.origin_fq_name || "");
    }
  }
  if (out.length) return out;

  for (const t of receipt.tables || []) {
    if (!t || typeof t !== "object") continue;
    const sch = t.schema_name || (String(t.fq_name || "").includes(".") ? String(t.fq_name).split(".", 2)[0] : "");
    if (t.backup_name) {
      pushItem(sch, t.backup_name, t.fq_name || "");
    } else if (t.message) {
      const m = String(t.message).match(BACKUP_NAME_IN_MSG_RE);
      if (m && m[1]) pushItem(sch, m[1], t.fq_name || "");
    }
  }
  return out;
}

/**
 * Apple Sheet 风格一键清理备份表弹窗（支持「指定回执批次」与「目标库全局扫描」双模式）
 */
export function openBackupCleanupModal({
  connectionId = "",
  runId = "",
  connections = [],
  onCleaned = null,
} = {}) {
  const isRunScoped = Boolean(String(runId || "").trim());
  const connList = Array.isArray(connections) ? connections : [];
  let activeConnId = String(connectionId || connList[0]?.connection_id || "").trim();
  let loading = true;
  let cleaning = false;
  let errorMsg = "";
  let listData = null;
  let selectedKeys = new Set();
  let cascade = false;

  const bodyEl = el("div", { className: "tk-sheet-stack" });
  const cancelBtn = el("button", {
    type: "button",
    className: "mac-btn",
    text: "关闭",
    onClick: () => Modal.close("cancel"),
  });
  const confirmBtn = el("button", {
    type: "button",
    className: "mac-btn tk-btn-danger",
    disabled: true,
    text: "确认清理",
    onClick: () => runCleanup(),
  });

  const itemKey = (it) => `${String(it.schema_name || "").toLowerCase()}.${String(it.table_name || "").toLowerCase()}`;

  const getExistingItems = () => (listData?.items || []).filter((it) => it.exists !== false);

  const getSelectedItems = () => getExistingItems().filter((it) => selectedKeys.has(itemKey(it)));

  const syncFooter = () => {
    const selCount = getSelectedItems().length;
    cancelBtn.disabled = cleaning;
    confirmBtn.disabled = loading || cleaning || selCount === 0;
    confirmBtn.textContent = cleaning
      ? "正在清理…"
      : selCount > 0
      ? `确认清理 (${selCount} 张)`
      : "确认清理";
  };

  const renderBody = () => {
    const nodes = [];

    // 全局模式允许顶部切换目标数据源并重新扫描
    if (!isRunScoped) {
      const connSel = el(
        "select",
        {
          className: "mac-input tk-sheet-select",
          "aria-label": "选择待扫描备份表的数据源",
          disabled: loading || cleaning,
          onChange: (e) => {
            syncSelectTitle(e.target);
            activeConnId = e.target.value;
            loadBackups();
          },
        },
        connList.length
          ? connList.map((c) =>
              el("option", {
                value: c.connection_id,
                selected: c.connection_id === activeConnId,
                text: `${c.name} (${c.db_type})`,
              })
            )
          : el("option", { value: "", text: "暂无数据源" })
      );
      syncSelectTitle(connSel);
      nodes.push(
        el(
          "div",
          { className: "tk-row-between" },
          el("div", { className: "tk-row" }, el("span", { className: "tk-field-label", text: "目标库" }), connSel),
          el("button", {
            type: "button",
            className: "mac-btn btn-xs",
            disabled: loading || cleaning || !activeConnId,
            text: loading ? "扫描中…" : "重新扫描",
            onClick: () => loadBackups(),
          })
        )
      );
    }

    if (loading) {
      nodes.push(
        el(
          "div",
          { className: "tk-inset-group" },
          el(
            "div",
            { className: "tk-inset-row tk-receipt-empty" },
            el("span", { className: "tk-muted-line", text: "正在实时校验目标库备份表状态…" })
          )
        )
      );
      clearEl(bodyEl, nodes);
      syncFooter();
      return;
    }

    if (errorMsg) {
      nodes.push(el("div", { className: "tk-inline-alert is-error", text: errorMsg }));
      clearEl(bodyEl, nodes);
      syncFooter();
      return;
    }

    const items = listData?.items || [];
    const existingItems = getExistingItems();
    const selItems = getSelectedItems();
    const totalBytes = Number(listData?.summary?.total_size_bytes || 0);
    const sizeNote = totalBytes > 0 ? ` · 约 ${formatBytes(totalBytes)}` : "";

    // 精简统计 + 全选/清空胶囊
    nodes.push(
      el(
        "div",
        { className: "tk-row-between" },
        el("span", {
          className: "tk-muted-line tabular-nums",
          text: existingItems.length
            ? `${listData?.connection_name || ""} · 待清理 ${existingItems.length} 张${sizeNote}`
            : `${listData?.connection_name || ""} · 暂无待清理备份表`,
        }),
        existingItems.length > 0
          ? el(
              "div",
              { className: "tk-row" },
              el("button", {
                type: "button",
                className: "tk-quick-btn",
                disabled: cleaning,
                text: selItems.length === existingItems.length ? "全不选" : "全选",
                onClick: () => {
                  if (selItems.length === existingItems.length) {
                    selectedKeys.clear();
                  } else {
                    selectedKeys = new Set(existingItems.map(itemKey));
                  }
                  renderBody();
                },
              })
            )
          : null
      )
    );

    if (items.length === 0) {
      nodes.push(
        el(
          "div",
          { className: "tk-inset-group" },
          el(
            "div",
            { className: "tk-inset-row tk-receipt-empty" },
            el("span", {
              className: "tk-muted-line",
              text: isRunScoped ? "本批次未产生需要清理的备份表" : "当前目标库下未检测到遗留的 *_bak_YYYYMMDD_HHMMSS 备份表",
            })
          )
        )
      );
    } else {
      const listRows = items.map((it) => {
        const key = itemKey(it);
        const exists = it.exists !== false;
        const checked = exists && selectedKeys.has(key);
        const metaParts = [
          it.origin_fq_name ? `原表 ${it.origin_fq_name}` : null,
          it.backup_time || null,
          exists && Number(it.row_count_est || 0) > 0 ? `${formatCompactCount(it.row_count_est)} 行` : exists ? "0 行" : null,
          exists && Number(it.size_bytes || 0) > 0 ? formatBytes(it.size_bytes) : null,
          it.is_partitioned ? "分区表" : null,
        ].filter(Boolean);

        return el(
          "label",
          {
            className: `tk-inset-row tk-check-row ${!exists ? "is-blocked" : ""}`.trim(),
          },
          el(
            "div",
            { className: "tk-check-left" },
            el("input", {
              type: "checkbox",
              checked,
              disabled: !exists || cleaning,
              "aria-label": `选择备份表 ${it.fq_name}`,
              onChange: (e) => {
                if (e.target.checked) selectedKeys.add(key);
                else selectedKeys.delete(key);
                renderBody();
              },
            }),
            el(
              "div",
              { className: "tk-check-meta" },
              el("div", { className: "tk-check-name mono", text: it.fq_name }),
              metaParts.length ? el("div", { className: "tk-check-sub", text: metaParts.join(" · ") }) : null
            )
          ),
          el(
            "div",
            { className: "tk-check-right" },
            el("span", {
              className: `tk-pill ${exists ? "is-warning" : "is-success"}`,
              text: exists ? "存留" : "已清理",
            })
          )
        );
      });
      nodes.push(el("div", { className: "tk-inset-group tk-backup-list" }, listRows));
    }

    // PG/DWS 可选 CASCADE 开关（默认关闭，遵守 RESTRICT 最小权限）
    if (listData?.supports_cascade && existingItems.length > 0) {
      nodes.push(
        el(
          "div",
          { className: "tk-inset-group" },
          el(
            "label",
            { className: "tk-inset-row tk-sheet-row", style: { cursor: "pointer" } },
            el("span", { className: "tk-sheet-row-label", text: "存在外键依赖时允许级联清理 (CASCADE)" }),
            el("input", {
              type: "checkbox",
              checked: cascade,
              disabled: cleaning,
              onChange: (e) => {
                cascade = Boolean(e.target.checked);
                renderBody();
              },
            })
          )
        )
      );
    }

    // 按需折叠 SQL 预览
    if (selItems.length > 0) {
      const sqlLines = selItems
        .map((it) => {
          const base = String(it.drop_sql || "").replace(/;\s*$/, "");
          if (!base) return "";
          return `${base}${cascade && listData?.supports_cascade ? " CASCADE" : ""};`;
        })
        .filter(Boolean)
        .join("\n");
      nodes.push(
        el(
          "details",
          { className: "tk-details-quiet" },
          el("summary", { text: `预览清理 SQL (${selItems.length} 条)` }),
          el(
            "div",
            { className: "tk-details-body" },
            el("pre", { className: "tk-pre-box mono tk-backup-sql-pre", text: sqlLines })
          )
        )
      );
    }

    clearEl(bodyEl, nodes);
    syncFooter();
  };

  const loadBackups = async () => {
    if (!activeConnId && !isRunScoped) {
      loading = false;
      errorMsg = "请先选择一个目标数据源";
      renderBody();
      return;
    }
    loading = true;
    errorMsg = "";
    renderBody();
    try {
      const res = await toolkitApi.listDdlBackups({
        connection_id: activeConnId,
        run_id: isRunScoped ? runId : "",
      });
      listData = res;
      if (res.connection_id) activeConnId = res.connection_id;
      selectedKeys = new Set((res.items || []).filter((it) => it.exists !== false).map(itemKey));
    } catch (err) {
      errorMsg = err.message || "扫描备份表失败";
      listData = null;
      selectedKeys.clear();
    } finally {
      loading = false;
      renderBody();
    }
  };

  const executeCleanupPayload = async (picked) => {
    const res = await toolkitApi.cleanupDdlBackups({
      connection_id: activeConnId,
      backup_tables: picked.map((it) => ({
        schema_name: it.schema_name || "",
        table_name: it.table_name,
      })),
      source_run_id: isRunScoped ? runId : "",
      cascade: Boolean(cascade && listData?.supports_cascade),
      confirm_drop: true,
    });
    Modal.close("cleaned");
    if (res.status === "SUCCESS") {
      Toast.success(res.message || `已清理 ${picked.length} 张备份表`);
    } else if (res.status === "SKIPPED") {
      Toast.info(res.message || "所选备份表已不存在");
    } else if (res.status === "PARTIAL") {
      Toast.warn(res.message || "部分备份表清理失败，请查看审计回执");
    } else {
      Toast.error(res.message || "备份表清理失败");
    }
    onCleaned?.(res);
  };

  const runCleanup = async () => {
    const picked = getSelectedItems();
    if (!picked.length || cleaning || !activeConnId) return;
    cleaning = true;
    syncFooter();
    try {
      await executeCleanupPayload(picked);
    } catch (err) {
      if (err?.data?.code === "TABLE_LOCK_CONFLICT") {
        cleaning = false;
        const recovered = await confirmAndTerminateLockConflict(err);
        if (recovered) {
          try {
            await executeCleanupPayload(picked);
          } catch (retryErr) {
            Toast.error(retryErr.message || "清理备份表失败");
          }
        }
        return;
      }
      Toast.error(err.message || "清理备份表失败");
      cleaning = false;
      renderBody();
    }
  };

  Modal.open({
    title: isRunScoped ? "清理本批次备份表" : "清理历史备份表",
    width: "min(620px, 94vw)",
    body: bodyEl,
    footer: [cancelBtn, confirmBtn],
  });

  loadBackups();
}

/**
 * 处理 409 TABLE_LOCK_CONFLICT：展示占用表与执行中批次，支持一键中止旧任务并继续
 * @returns {Promise<boolean>} true 表示已中止冲突任务，调用方应以 skipConfirm: true 继续执行
 */
export async function confirmAndTerminateLockConflict(err) {
  const data = err?.data || {};
  const lockedMap = data.locked_tables && typeof data.locked_tables === "object" ? data.locked_tables : {};
  const lockedTables = Object.keys(lockedMap);
  const conflictRunIds = Array.from(
    new Set(
      [
        ...(Array.isArray(data.conflict_run_ids) ? data.conflict_run_ids : []),
        ...Object.values(lockedMap),
      ]
        .map((x) => String(x || "").trim())
        .filter(Boolean)
    )
  );
  if (!conflictRunIds.length) {
    Toast.error(err?.message || "目标表正被其他任务占用，请稍后重试");
    return false;
  }

  const tblPreview = lockedTables.length
    ? lockedTables.length > 3
      ? `${lockedTables.slice(0, 3).join("、")} 等 ${lockedTables.length} 张表`
      : lockedTables.join("、")
    : "目标表";
  const runPreview = conflictRunIds.join("、");

  const confirmed = await Modal.confirm({
    title: "目标表正被占用",
    message: `${tblPreview} 正被执行中批次 ${runPreview} 占用，是否中止旧任务并继续？`,
    confirmText: "中止旧任务并继续",
    cancelText: "取消",
    danger: true,
  });
  if (!confirmed) return false;

  try {
    await Promise.all(conflictRunIds.map((rid) => toolkitApi.terminateAuditRun(rid)));
    Toast.info("已中止占用任务，正在继续执行…");
    return true;
  } catch (termErr) {
    Toast.error(termErr?.message || "中止占用任务失败");
    return false;
  }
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
  if (s === "INTERRUPTED") {
    return {
      tone: "warning",
      symbol: "!",
      title: isGuard ? "守护已中断" : isDdlSync ? "同步已中断" : "任务已中断",
      label: "异常中断",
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
  animate = true,
  preloadedItems = null,
  aiDiagCache = null,
  onRetryFailed = null,
  onNewJob = null,
  onRerun = null,
  onOpenHistory = null,
  onRestoreSnapshot = null,
  onCleanupBackups = null,
  onTerminateRun = null,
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
      : status === "INTERRUPTED"
      ? "异常中断"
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
          const tKind = String(s.target_kind || "").trim().toLowerCase();
          const kindLabel =
            tKind === "txn" ? "事务" : tKind === "query" ? "查询" : tKind === "lock" ? "表锁" : "";
          const isInceptorTarget = Boolean(kindLabel);
          const tId = String(s.target_id || "").trim() || "-";
          const nodePid = isInceptorTarget
            ? `${s.coorname || "Inceptor-HS2"} · ${kindLabel} ${tId}`
            : `${s.coorname || "local"} · PID ${s.pid}`;
          const sqlTargetFq = isInceptorTarget
            ? `${s.coorname || "Inceptor-HS2"}.${tKind.toUpperCase()}:${tId}`
            : `${s.coorname || "local"}.PID:${s.pid}`;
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
                onClick: () => openStepSqlModal({ runId, tableFq: sqlTargetFq, preloadedItems }),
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
    const isCleanup = receipt.mode === "cleanup_backups";
    failedTables =
      receipt.failed_tables ||
      tables.filter((t) => String(t.status || "").toUpperCase() === "FAILED").map((t) => t.fq_name);

    const succCnt = Number(summary.succeeded_tables ?? tables.filter((t) => t.status === "SUCCESS").length);
    const totalTables = Number(summary.matched_tables ?? tables.length);
    if (isCleanup) {
      if (status === "SUCCESS") heroTitle = "备份表已清理";
      else if (status === "SKIPPED") heroTitle = "备份表均已不存在";
      else if (status === "PARTIAL") heroTitle = `部分清理（${failedTables.length} 表失败）`;
      else if (status === "INTERRUPTED") heroTitle = "清理已中断";
      else if (status === "CANCELLED") heroTitle = "清理已中止";
      else if (status === "RUNNING") heroTitle = "正在清理备份表";
      else heroTitle = "备份表清理失败";
    } else if (status === "SUCCESS" && isExtract) {
      heroTitle = "DDL 快照已提取";
    } else if (status === "PARTIAL" && failedTables.length) {
      heroTitle = `部分完成（${failedTables.length} 表失败）`;
    }

    if (isCleanup) {
      const droppedCnt = Number(summary.dropped_count ?? succCnt);
      const goneCnt = Number(summary.already_gone_count ?? summary.skipped_tables ?? 0);
      const failCnt = Number(summary.failed_tables ?? failedTables.length);
      kpiItems = [
        ["已清理表数", `${droppedCnt} / ${totalTables}`],
        ["已不存在", `${goneCnt} 表`],
        ["失败表数", `${failCnt} 表`],
        ["执行耗时", formatDurationCompact(summary.duration_ms)],
      ];
    } else if (isExtract) {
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
          const metricText = isCleanup
            ? formatDurationCompact(t.duration_ms)
            : isExtract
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
    status === "FAILED" ||
    status === "PARTIAL" ||
    status === "TIMEOUT" ||
    status === "INTERRUPTED" ||
    Boolean(receipt.error);
  const hasLedgerRows = isSessionGuard ? (receipt.sessions || []).length > 0 : (receipt.tables || []).length > 0;
  const receiptBackups = isDdlSync ? extractReceiptBackupTables(receipt) : [];
  const cleanedSet = receipt._cleanedBackupFqs instanceof Set ? receipt._cleanedBackupFqs : new Set();
  const remainingBackups = receiptBackups.filter(
    (b) => !cleanedSet.has(b.fq_name.toLowerCase()) && !cleanedSet.has(b.table_name.toLowerCase())
  );

  let terminating = false;
  const terminateBtn =
    status === "RUNNING" && typeof onTerminateRun === "function" && runId
      ? el("button", {
          type: "button",
          className: "mac-btn tk-btn-danger",
          text: "中止任务",
          onClick: async (e) => {
            if (terminating) return;
            const btn = e.currentTarget;
            terminating = true;
            if (btn) {
              btn.disabled = true;
              btn.textContent = "中止中…";
            }
            try {
              await onTerminateRun(runId);
            } finally {
              terminating = false;
              if (btn && btn.isConnected) {
                btn.disabled = false;
                btn.textContent = "中止任务";
              }
            }
          },
        })
      : null;

  const isParallelTool =
    toolId === "copy_date" || (toolId === "ddl_extract_restore" && receipt.mode !== "cleanup_backups");
  const rawEffConc =
    summary.effective_concurrency ??
    receipt.effective_concurrency ??
    receipt.options?.concurrency ??
    receipt.run?.options?.concurrency;
  const effConcNum = Math.round(Number(rawEffConc));
  const parallelMetaText =
    isParallelTool && Number.isFinite(effConcNum) && effConcNum > 1
      ? `${effConcNum} 线程并行`
      : "";
  const samplingMetaText =
    toolId === "copy_date"
      ? formatSamplingLabel(summary.sampling || receipt.sampling || receipt.options || receipt.run?.options)
      : "";

  return el(
    "section",
    { className: `tk-apple-card ${animate ? "tk-stage-enter " : ""}tk-receipt-card`.trim() },
    // Hero status block
    el(
      "div",
      { className: "tk-receipt-hero" },
      el("div", {
        className: `tk-hero-glyph is-${vis.tone} ${animate ? "tk-check-pop" : ""}`.trim(),
        text: vis.symbol,
      }),
      el("h2", { className: "tk-hero-title", text: heroTitle }),
      el(
        "div",
        { className: "tk-hero-sub tabular-nums" },
        el("span", { className: "mono", text: runId || "-" }),
        receipt.connection_name ? el("span", { text: "·" }) : null,
        receipt.connection_name ? el("span", { text: receipt.connection_name }) : null,
        samplingMetaText ? el("span", { text: "·" }) : null,
        samplingMetaText
          ? el("span", {
              className: "tk-receipt-conc-meta",
              text: samplingMetaText,
            })
          : null,
        parallelMetaText ? el("span", { text: "·" }) : null,
        parallelMetaText
          ? el("span", {
              className: "tk-receipt-conc-meta",
              title: String(summary.concurrency_note || ""),
              text: parallelMetaText,
            })
          : null,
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
        el("span", {
          className: `tk-dot is-${
            status === "RUNNING" && !digest
              ? "primary"
              : receipt.digest_valid === false
              ? "error"
              : "success"
          }`,
        }),
        el("span", {
          text:
            status === "RUNNING" && !digest
              ? "执行中 · 待封存存证"
              : receipt.digest_valid === false
              ? "摘要校验异常"
              : "SHA-256 已存证",
        }),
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
        terminateBtn,
        failedTables.length && onRetryFailed
          ? el("button", {
              type: "button",
              className: "mac-btn mac-btn-primary",
              text: `重试失败表 (${failedTables.length})`,
              onClick: () => onRetryFailed(failedTables, runId),
            })
          : null,
        isDdlSync && receiptBackups.length > 0 && onCleanupBackups
          ? remainingBackups.length > 0
            ? el("button", {
                type: "button",
                className: "mac-btn tk-btn-danger-soft",
                text: `清理备份表 (${remainingBackups.length})`,
                onClick: () =>
                  onCleanupBackups({
                    runId,
                    connectionId: receipt.target_connection_id || "",
                    backupTables: remainingBackups,
                  }),
              })
            : el("span", { className: "tk-pill is-success", text: "✓ 备份已清理" })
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
              className: failedTables.length || terminateBtn ? "mac-btn" : "mac-btn mac-btn-primary",
              text: isSessionGuard ? "再次清场" : "再来一笔",
              onClick: () => onNewJob(),
            })
          : null,
        mode === "history" && onRerun
          ? el("button", {
              type: "button",
              className: failedTables.length || terminateBtn ? "mac-btn" : "mac-btn mac-btn-primary",
              text: "带参数复跑",
              onClick: () => onRerun(),
            })
          : null
      )
    )
  );
}
