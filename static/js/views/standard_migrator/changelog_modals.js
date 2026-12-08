/**
 * Data.O.G 单库落标贯标 — 变更日志与回滚弹窗组件集
 * 严格遵循 Apple HIG 极简行动线：
 * 1. openExportOptionsModal: Apple Sheet 自定义导出选项 + JSON 底座入口
 * 2. openCheckpointModal: 统一创建 / 编辑 Checkpoint 还原点
 * 3. openLogDetailModal: 结构化前后对比、关联回滚、业务备注编辑与折叠 SQL
 * 4. openRollbackFlowModal: 三态聚焦回滚弹窗（核对清单含冲突一键消解 -> 平静进度 -> Apple Pay 回执单与断点续滚）
 */

import { migratorApi } from "../../api/migrator_api.js";
import { badge, clearEl, el, statusDot, svgIcon } from "../../core/dom.js";
import { isAbortError } from "../../core/http.js";
import { store } from "../../core/state.js";
import { Modal } from "../../ui/modal.js";
import { SqlCodeBox } from "../../ui/sql_code_box.js";
import { Toast } from "../../ui/toast.js";

const SVG_NS = "http://www.w3.org/2000/svg";

const SHEET_OPTIONS = [
  { key: "overview", label: "变更总览（KPI 仪表盘 + 按表汇总）" },
  { key: "effective", label: "有效变更清单（主编辑页 · 净变更）" },
  { key: "audit", label: "变更日志台账（全量不可变流水）" },
  { key: "ddl", label: "DDL与回滚脚本（SQL 独立留档）" },
  { key: "checkpoints", label: "Checkpoint快照（还原点台账）" },
];

function strategyLabel(strategy) {
  const s = String(strategy || "").toUpperCase();
  if (s === "TABLE_REBUILD") return "保序重建";
  if (s === "BACKUP_SWAP") return "备份切回";
  if (s === "REVERSE_ALTER") return "逆向 DDL";
  return "原地 ALTER";
}

function formatDurationMs(ms) {
  const n = Number(ms || 0);
  if (!Number.isFinite(n) || n <= 0) return "< 0.1s";
  if (n < 1000) return `${Math.round(n)}ms`;
  return `${(n / 1000).toFixed(1)}s`;
}

function buildProgressRingSvg() {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("class", "cl-progress-ring");
  svg.setAttribute("viewBox", "0 0 88 88");
  svg.setAttribute("width", "88");
  svg.setAttribute("height", "88");
  svg.setAttribute("aria-hidden", "true");

  const track = document.createElementNS(SVG_NS, "circle");
  track.setAttribute("class", "cl-progress-ring-track");
  track.setAttribute("cx", "44");
  track.setAttribute("cy", "44");
  track.setAttribute("r", "36");

  const arc = document.createElementNS(SVG_NS, "circle");
  arc.setAttribute("class", "cl-progress-ring-arc");
  arc.setAttribute("cx", "44");
  arc.setAttribute("cy", "44");
  arc.setAttribute("r", "36");

  svg.appendChild(track);
  svg.appendChild(arc);
  return svg;
}

async function copyTextSafe(text, okMsg = "已复制到剪贴板") {
  const val = String(text || "");
  if (!val.trim()) {
    Toast.info("暂无可复制内容");
    return;
  }
  try {
    await navigator.clipboard.writeText(val);
    Toast.success(okMsg);
  } catch (_e) {
    Toast.warn("剪贴板不可用，请展开 SQL 手动复制");
  }
}

export function openExportOptionsModal(panel) {
  const selectedIds = panel.getSelectedChangeIds();
  const checkpoints = panel.state?.checkpoints || [];
  let scopeMode = selectedIds.length > 0 ? "selected" : "filtered"; // filtered | applied | selected | checkpoint | all
  let selectedCpId = panel.sinceCheckpointId ? String(panel.sinceCheckpointId) : checkpoints[0] ? String(checkpoints[0].id) : "";
  const chosenSheets = new Set(["overview", "effective", "audit", "ddl", "checkpoints"]);
  let includeCollabCols = true;

  const cpSelect = el(
    "select",
    {
      className: "mac-input mac-input-sm",
      style: { width: "100%", marginTop: "6px" },
      onChange: (e) => {
        selectedCpId = e.target.value;
      },
    },
    checkpoints.length
      ? checkpoints.map((cp) => {
          const o = el("option", {
            value: String(cp.id),
            text: `${cp.name}（其后 ${cp.changes_since_count || 0} 条）`,
          });
          if (String(cp.id) === selectedCpId) o.selected = true;
          return o;
        })
      : [el("option", { value: "", text: "暂无 Checkpoint 还原点" })]
  );

  const cpWrap = el("div", {}, cpSelect);
  const sheetInputs = new Map();

  const syncVisibility = () => {
    cpWrap.style.display = scopeMode === "checkpoint" ? "block" : "none";
  };

  const scopeOptions = [
    { key: "filtered", label: "当前筛选" },
    { key: "applied", label: "仅生效净变更" },
    { key: "selected", label: `已勾选 (${selectedIds.length})`, disabled: selectedIds.length === 0 },
    { key: "checkpoint", label: "指定还原点之后", disabled: checkpoints.length === 0 },
    { key: "all", label: "全部历史" },
  ];

  const scopeSegMount = el("div", { className: "cl-sheet-seg-row" });
  const renderScopeSeg = () => {
    clearEl(
      scopeSegMount,
      scopeOptions.map((opt) =>
        el("button", {
          type: "button",
          className: `cl-choice-pill ${scopeMode === opt.key ? "is-active" : ""}`,
          disabled: Boolean(opt.disabled),
          text: opt.label,
          onClick: () => {
            if (opt.disabled) return;
            scopeMode = opt.key;
            renderScopeSeg();
            syncVisibility();
          },
        })
      )
    );
  };
  renderScopeSeg();
  syncVisibility();

  const applySheetPreset = (keys) => {
    chosenSheets.clear();
    keys.forEach((k) => chosenSheets.add(k));
    for (const [k, cb] of sheetInputs.entries()) {
      cb.checked = chosenSheets.has(k);
    }
  };

  const sheetRows = SHEET_OPTIONS.map((item) => {
    const cb = el("input", {
      type: "checkbox",
      checked: chosenSheets.has(item.key),
      onChange: (e) => {
        if (e.target.checked) chosenSheets.add(item.key);
        else chosenSheets.delete(item.key);
      },
    });
    sheetInputs.set(item.key, cb);
    return el(
      "label",
      { className: "cl-grouped-check-row" },
      cb,
      el("span", { text: item.label })
    );
  });

  const collabCb = el("input", {
    type: "checkbox",
    checked: includeCollabCols,
    onChange: (e) => {
      includeCollabCols = Boolean(e.target.checked);
    },
  });

  const body = el(
    "div",
    { className: "cl-export-sheet-body" },
    el(
      "div",
      { className: "cl-sheet-section" },
      el("div", { className: "cl-sheet-label", text: "导出范围" }),
      scopeSegMount,
      cpWrap
    ),
    el(
      "div",
      { className: "cl-sheet-section" },
      el(
        "div",
        { className: "cl-sheet-label-row" },
        el("span", { className: "cl-sheet-label", text: "包含工作表" }),
        el(
          "div",
          { style: { display: "inline-flex", gap: "6px" } },
          el("button", {
            type: "button",
            className: "btn btn-xs btn-ghost",
            text: "完整 5 页",
            onClick: () => applySheetPreset(["overview", "effective", "audit", "ddl", "checkpoints"]),
          }),
          el("button", {
            type: "button",
            className: "btn btn-xs btn-ghost",
            text: "仅纯编辑清单",
            onClick: () => applySheetPreset(["effective"]),
          })
        )
      ),
      el("div", { className: "cl-grouped-list" }, sheetRows)
    ),
    el(
      "div",
      { className: "cl-sheet-section" },
      el(
        "label",
        { className: "cl-grouped-check-row cl-grouped-single" },
        collabCb,
        el("span", { text: "包含人工协作编辑区（影响系统 / 处理状态下拉 / 负责人 / 人工备注）" })
      )
    )
  );

  const exportBtn = el("button", {
    type: "button",
    className: "mac-btn mac-btn-primary",
    text: "导出 Excel",
    onClick: async () => {
      if (chosenSheets.size === 0) {
        Toast.warn("请至少勾选 1 个要导出的工作表");
        return;
      }
      const params = {
        connectionId: panel.connectionId || "",
        sheets: [...chosenSheets],
        includeCollabCols,
      };
      if (scopeMode === "selected") {
        params.changeIds = selectedIds;
        params.scope = "all";
      } else if (scopeMode === "checkpoint") {
        if (!selectedCpId) {
          Toast.warn("请选择基准 Checkpoint 还原点");
          return;
        }
        params.sinceCheckpointId = Number(selectedCpId);
        params.scope = "all";
      } else if (scopeMode === "applied") {
        params.scope = "applied";
        if (panel.sinceCheckpointId) params.sinceCheckpointId = panel.sinceCheckpointId;
      } else if (scopeMode === "filtered") {
        params.scope = "filtered";
        if (panel.sinceCheckpointId) params.sinceCheckpointId = panel.sinceCheckpointId;
        if (panel.riskFilter !== "ALL") params.riskLevel = panel.riskFilter;
        if (panel.viewMode === "audit" && panel.statusFilter !== "ALL") {
          params.status = panel.statusFilter;
        }
        if (panel.keyword.trim()) params.keyword = panel.keyword.trim();
      } else {
        params.scope = "all";
      }
      Modal.close("export");
      await panel.runExportExcel(params);
    },
  });

  const jsonBtn = el("button", {
    type: "button",
    className: "mac-btn btn-ghost",
    style: { marginRight: "auto" },
    title: "导出标准结构化 JSON 底座（供外部导入或第 4 步 SQL/XML 改写）",
    text: "导出 JSON 底座 (.json)",
    onClick: async () => {
      Modal.close("export_json");
      await panel.view._runExportReportTask(
        "导出落标变更 JSON 底座",
        ({ taskId, signal }) =>
          migratorApi.exportChangelogJson({
            connectionId: panel.connectionId || "",
            onlyApplied: true,
            taskId,
            signal,
          }),
        { syncCatalog: false }
      );
    },
  });

  Modal.open({
    title: "导出选项",
    width: "min(520px, 92vw)",
    body,
    footer: [
      jsonBtn,
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close() }),
      exportBtn,
    ],
  });
}

export function openCheckpointModal(panel, existingCp = null, defaultConnId = "") {
  const isEdit = Boolean(existingCp && existingCp.id);
  const connId = isEdit
    ? existingCp.connection_id || ""
    : defaultConnId || panel.connectionId || panel.view.activeConnId || panel.view.ws?.active_connection_id || "";
  const conn = panel.view._findConnection?.(connId);

  const nameInput = el("input", {
    className: "mac-input",
    placeholder: "例如：核心客户表贯标前还原点",
    value: isEdit
      ? existingCp.name || ""
      : `还原点 ${new Date().toLocaleString("zh-CN", { hour12: false }).replace(/\//g, "-")}`,
  });
  const descInput = el("input", {
    className: "mac-input",
    placeholder: "可选：记录打点原因或上线批次",
    value: isEdit ? existingCp.description || "" : "",
  });

  const body = el(
    "div",
    { className: "form-grid" },
    el(
      "div",
      { className: "form-field span-2" },
      el("label", { className: "form-label", text: "还原点名称 *" }),
      nameInput
    ),
    el(
      "div",
      { className: "form-field span-2" },
      el("label", { className: "form-label", text: "说明" }),
      descInput
    ),
    el(
      "div",
      { className: "form-field span-2", style: { fontSize: "11.5px", color: "var(--os-muted)" } },
      `作用范围：${conn ? `${conn.name} (${conn.db_type})` : existingCp?.connection_name || "全工作区（全部数据源）"}`
    )
  );

  const saveBtn = el("button", {
    type: "button",
    className: "mac-btn mac-btn-primary",
    text: isEdit ? "保存修改" : "创建还原点",
    onClick: async () => {
      const name = nameInput.value.trim();
      if (!name) {
        Toast.warn("请输入还原点名称");
        nameInput.focus();
        return;
      }
      try {
        saveBtn.disabled = true;
        const res = isEdit
          ? await migratorApi.updateCheckpoint(existingCp.id, {
              name,
              description: descInput.value.trim(),
            })
          : await migratorApi.createCheckpoint({
              name,
              description: descInput.value.trim(),
              connection_id: connId,
            });
        Modal.close("saved");
        Toast.success(res.message || (isEdit ? "还原点已更新" : "还原点创建成功"));
        await panel.load({ silent: true });
      } catch (err) {
        Toast.error(err.message);
      } finally {
        saveBtn.disabled = false;
      }
    },
  });

  Modal.open({
    title: isEdit ? "编辑还原点" : "新建还原点",
    width: "min(460px, 90vw)",
    body,
    footer: [
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close() }),
      saveBtn,
    ],
  });
}

export async function openLogDetailModal(panel, row, { createRiskBadge }) {
  const isEffective = Boolean(row?.row_key);
  const targetLogId = Number(isEffective ? row.latest_log_id : row?.id) || 0;
  let detailRow = row;
  let rolledBackChildren = [];
  let rollbackAuditEvent = null;

  if (targetLogId > 0) {
    try {
      const res = await migratorApi.getChangelogDetail(targetLogId);
      if (res?.log) {
        detailRow = isEffective
          ? {
              ...res.log,
              before_col_name: row.original_col_name,
              before_col_type: row.original_col_type,
              before_col_comment: row.original_col_comment,
              after_col_name: row.current_col_name,
              after_col_type: row.current_col_type,
              after_col_comment: row.current_col_comment,
              name_changed: row.name_changed,
              type_changed: row.type_changed,
              comment_changed: row.comment_changed,
              risk_level: row.risk_level,
              risk_short: row.risk_short,
              risk_label: row.risk_label,
              risk_factors: row.risk_factors,
              forward_sql: row.forward_sql || res.log.forward_sql,
              rollback_sql: row.rollback_sql || res.log.rollback_sql,
              change_ids: row.change_ids,
              change_count: row.change_count,
            }
          : res.log;
        rolledBackChildren = res.rolled_back_children || [];
        rollbackAuditEvent = res.rollback_audit_event || null;
      }
    } catch (_e) {
      // 回退使用行内已有数据
    }
  }

  const isRbEvent = String(detailRow.event_type || "").toUpperCase() === "ROLLBACK";
  const isRolledBack = !isRbEvent && String(detailRow.status || "").toUpperCase() === "ROLLED_BACK";

  const makeCompareRow = (label, beforeVal, afterVal, changed, mono = false) => {
    const bTxt = String(beforeVal || "").trim() || "(空)";
    const aTxt = String(afterVal || "").trim() || "(空)";
    return el(
      "div",
      { className: `cl-detail-diff-row ${changed ? "is-changed" : ""}` },
      el("span", { className: "cl-detail-diff-label", text: label }),
      el("span", { className: `cl-detail-diff-val ${mono ? "mono" : ""}`, text: bTxt }),
      el("span", { className: "cl-diff-arrow", text: "→" }),
      el("span", { className: `cl-detail-diff-val ${mono ? "mono" : ""} ${changed ? "is-after" : ""}`, text: aTxt })
    );
  };

  const noteArea = el("textarea", {
    className: "mac-input",
    rows: "2",
    placeholder: "记录业务背景、影响系统或人工说明（保存后自动同步至导出 Excel 的「人工备注」列）",
    value: detailRow.note || "",
    style: { width: "100%", resize: "vertical", minHeight: "56px" },
  });

  const saveNoteBtn = el("button", {
    type: "button",
    className: "mac-btn mac-btn-sm",
    text: "保存备注",
    onClick: async () => {
      if (!targetLogId) return;
      try {
        saveNoteBtn.disabled = true;
        await migratorApi.updateChangelogNote(targetLogId, noteArea.value);
        Toast.success("业务备注已保存");
        await panel.load({ silent: true });
      } catch (err) {
        Toast.error(err.message);
      } finally {
        saveNoteBtn.disabled = false;
      }
    },
  });

  const fwdBox = new SqlCodeBox({
    title: "正向落标 SQL",
    value: detailRow.forward_sql || "-- 无正向 SQL 记录",
    readOnly: true,
    minHeight: "120px",
    filename: `forward_${detailRow.schema_name}_${detailRow.table_name}_${targetLogId}.sql`,
  });
  const rbBox = new SqlCodeBox({
    title: "逆向回滚 SQL",
    value: detailRow.rollback_sql || "-- 无逆向回滚 SQL 记录",
    readOnly: true,
    minHeight: "120px",
    filename: `rollback_${detailRow.schema_name}_${detailRow.table_name}_${targetLogId}.sql`,
  });

  const sqlDetails = el(
    "details",
    { className: "cl-details-sql" },
    el("summary", { text: "查看正向 / 逆向 SQL 存证" }),
    el("div", { style: { display: "flex", flexDirection: "column", gap: "8px", marginTop: "8px" } }, fwdBox.root, rbBox.root)
  );

  const metaItems = [
    ["数据源", detailRow.connection_name || detailRow.connection_id || "-"],
    ["库表", `${detailRow.schema_name}.${detailRow.table_name}${detailRow.table_comment ? `（${detailRow.table_comment}）` : ""}`],
    ["数据标准", detailRow.std_code ? `${detailRow.std_code}${detailRow.std_cn_name ? ` · ${detailRow.std_cn_name}` : ""}` : "-"],
    ["执行方式", isEffective && detailRow.change_count > 1 ? `多次累计 (${detailRow.change_count} 次 · #${(detailRow.change_ids || []).join(", #")})` : strategyLabel(detailRow.strategy)],
    ["批次号", detailRow.batch_id || "-"],
    ["备份表", detailRow.backup_table_name || "-"],
    ["时间", detailRow.created_at || "-"],
  ];

  const body = el(
    "div",
    { className: "cl-detail-body" },
    el(
      "div",
      { style: { display: "flex", gap: "6px", flexWrap: "wrap", alignItems: "center" } },
      isRbEvent ? badge("回滚审计", "info") : createRiskBadge(detailRow),
      isRbEvent
        ? statusDot("已执行回滚", "info")
        : isRolledBack
        ? statusDot(`已于 ${detailRow.rolled_back_at || ""} 回滚`, "muted")
        : statusDot("生效中", "success"),
      rollbackAuditEvent ? badge(`回滚审计 #${rollbackAuditEvent.id}`, "neutral") : null
    ),
    el(
      "div",
      { className: "cl-detail-diff-card" },
      makeCompareRow("字段名", detailRow.before_col_name, detailRow.after_col_name, Boolean(detailRow.name_changed), true),
      makeCompareRow("字段类型", detailRow.before_col_type, detailRow.after_col_type, Boolean(detailRow.type_changed), true),
      makeCompareRow("字段注释", detailRow.before_col_comment, detailRow.after_col_comment, Boolean(detailRow.comment_changed), false)
    ),
    el(
      "div",
      { className: "cl-detail-meta-grid" },
      metaItems.map(([k, v]) =>
        el(
          "div",
          { className: "cl-detail-meta-item" },
          el("span", { className: "cl-detail-meta-k", text: k }),
          el("span", { className: "cl-detail-meta-v", text: v, title: v })
        )
      )
    ),
    Array.isArray(detailRow.risk_factors) && detailRow.risk_factors.length > 0
      ? el(
          "div",
          { className: "cl-detail-factors" },
          detailRow.risk_factors.map((f) => el("div", { text: `· ${f}` }))
        )
      : null,
    rolledBackChildren.length > 0
      ? el(
          "div",
          { className: "cl-sheet-section" },
          el("div", { className: "cl-sheet-label", text: `本次回滚已还原 (${rolledBackChildren.length} 项)` }),
          el(
            "div",
            { className: "cl-grouped-list" },
            rolledBackChildren.map((ch) =>
              el(
                "div",
                { className: "cl-grouped-row" },
                el("span", { className: "mono", text: `#${ch.id} ${ch.schema_name}.${ch.table_name}` }),
                el("span", { className: "mono", style: { color: "var(--os-muted)" }, text: `${ch.after_col_name} → ${ch.before_col_name}` })
              )
            )
          )
        )
      : null,
    targetLogId > 0
      ? el(
          "div",
          { className: "cl-sheet-section" },
          el(
            "div",
            { className: "cl-sheet-label-row" },
            el("span", { className: "cl-sheet-label", text: "业务备注" }),
            saveNoteBtn
          ),
          noteArea
        )
      : null,
    sqlDetails
  );

  const footer = [el("button", { type: "button", className: "mac-btn", text: "关闭", onClick: () => Modal.close() })];
  if (!isRbEvent && !isRolledBack) {
    footer.push(
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-danger",
        text: "撤销此变更",
        onClick: () => {
          Modal.close("rollback");
          const ids = isEffective ? row.change_ids : [row.id];
          openRollbackFlowModal(panel, {
            changeIds: ids,
            titlePrefix: `撤销变更 · ${detailRow.schema_name}.${detailRow.table_name}`,
          });
        },
      })
    );
  }

  Modal.open({
    title: isEffective
      ? `净变更详情 · ${detailRow.schema_name}.${detailRow.table_name}`
      : `变更日志 #${detailRow.id}`,
    width: "min(720px, 92vw)",
    body,
    footer,
  });
}

export async function openRollbackFlowModal(
  panel,
  { checkpointId = null, changeIds = null, titlePrefix = "回滚核对", preferBackup = true } = {}
) {
  let activeCheckpointId = checkpointId;
  let activeChangeIds = Array.isArray(changeIds) ? [...changeIds] : null;
  let activePreferBackup = Boolean(preferBackup);
  let activeIncludeBlocking = false;

  const loadPreview = () =>
    migratorApi.previewRollback({
      checkpoint_id: activeCheckpointId,
      change_ids: activeChangeIds,
      prefer_backup_table: activePreferBackup,
      include_blocking: activeIncludeBlocking,
    });

  let preview;
  try {
    preview = await loadPreview();
  } catch (err) {
    Toast.error(err.message);
    return;
  }

  const bodyMount = el("div", { className: "cl-rb-modal-root" });
  const footerMount = el("div", { className: "cl-rb-footer-proxy" });
  let elapsedTimer = null;

  const setFooterButtons = (buttons) => {
    const dlgFooter = document.getElementById("global-modal-footer");
    if (dlgFooter) {
      clearEl(dlgFooter, buttons);
    } else {
      clearEl(footerMount, buttons);
    }
  };

  const renderVerifyStep = (pv) => {
    const hasConflict = Boolean(pv.has_conflict);
    const conflicts = pv.conflicts || [];
    const blockingIds = pv.blocking_change_ids || [];
    const suggestedIds = pv.suggested_change_ids || [];
    const steps = pv.steps || [];
    const warnings = pv.warnings || [];
    const affectedConns = pv.affected_connections || [];
    const canExec = !hasConflict && steps.length > 0 && Boolean(pv.can_execute_all_online);

    const bakSwitch = el("input", {
      type: "checkbox",
      checked: activePreferBackup,
      onChange: async (e) => {
        activePreferBackup = Boolean(e.target.checked);
        try {
          preview = await loadPreview();
          renderVerifyStep(preview);
        } catch (err) {
          Toast.error(err.message);
        }
      },
    });

    const sqlLines = String(pv.combined_rollback_sql || "").split("\n").filter(Boolean).length;
    const sqlBox = new SqlCodeBox({
      title: "LIFO 逆序回滚 SQL",
      value: pv.combined_rollback_sql || "-- 暂无可执行的回滚 SQL",
      readOnly: true,
      minHeight: "180px",
      filename: activeCheckpointId ? `rollback_checkpoint_${activeCheckpointId}.sql` : "rollback_changes.sql",
    });

    const conflictBlock = hasConflict
      ? el(
          "div",
          { className: "cl-conflict-card" },
          el(
            "div",
            { className: "cl-conflict-head" },
            el("strong", { text: `发现 ${blockingIds.length || conflicts.length} 条前置阻塞变更` }),
            el("span", { style: { fontSize: "11px", color: "var(--os-muted)" }, text: "需按逆序先撤销较新变更" })
          ),
          el(
            "div",
            { className: "cl-grouped-list" },
            conflicts.slice(0, 12).map((c) =>
              el(
                "div",
                { className: "cl-grouped-row" },
                el("span", { className: "mono", text: `#${c.blocking_id} ${c.table}` }),
                el("span", { className: "mono", style: { color: "var(--os-muted)" }, text: c.blocking_col })
              )
            ),
            conflicts.length > 12
              ? el("div", { className: "cl-grouped-row", style: { color: "var(--os-muted)" }, text: `另有 ${conflicts.length - 12} 条依赖冲突...` })
              : null
          ),
          suggestedIds.length > 0
            ? el("button", {
                type: "button",
                className: "mac-btn mac-btn-sm mac-btn-primary",
                style: { alignSelf: "flex-start" },
                text: `纳入这 ${blockingIds.length || conflicts.length} 条前置变更一并逆序回滚`,
                onClick: async () => {
                  activeChangeIds = suggestedIds;
                  activeIncludeBlocking = true;
                  try {
                    preview = await loadPreview();
                    renderVerifyStep(preview);
                  } catch (err) {
                    Toast.error(err.message);
                  }
                },
              })
            : null
        )
      : null;

    clearEl(
      bodyMount,
      el(
        "div",
        { className: "cl-rb-summary-strip" },
        badge(
          pv.mode === "CHECKPOINT"
            ? `还原点 · ${pv.checkpoint?.name || "#" + activeCheckpointId}`
            : `批量撤销 (${pv.target_change_count || 0} 条)`,
          "info"
        ),
        badge(`${steps.length} 步逆序执行`, "neutral"),
        affectedConns.length > 1
          ? badge(`跨 ${affectedConns.length} 个数据源: ${affectedConns.map((c) => c.connection_name).join("、")}`, "warn")
          : affectedConns.length === 1
          ? badge(affectedConns[0].connection_name, "neutral")
          : null,
        pv.can_execute_all_online
          ? badge("支持在线回滚", "success")
          : badge("含离线连接，请复制 SQL 手工回滚", "warn")
      ),
      conflictBlock,
      warnings.length > 0
        ? el(
            "div",
            { className: "cl-warn-banner" },
            warnings.map((w) => el("div", { text: `提示：${w}` }))
          )
        : null,
      el(
        "label",
        { className: "cl-grouped-check-row cl-grouped-single" },
        bakSwitch,
        el("span", { text: "优先使用 _bak_ 备份表无损原子切回" })
      ),
      steps.length > 0
        ? el(
            "div",
            { className: "rollback-step-list" },
            steps.map((s) =>
              el(
                "div",
                { className: "rollback-step-item" },
                el(
                  "div",
                  { style: { display: "flex", alignItems: "center", justifyContent: "space-between", gap: "8px" } },
                  el("strong", { text: `Step ${s.step_index}. ${s.summary_text}` }),
                  el(
                    "div",
                    { style: { display: "inline-flex", gap: "4px", flexShrink: "0" } },
                    badge(s.mode_label, s.mode === "BACKUP_SWAP" ? "success" : "info"),
                    s.backup_table_name && s.backup_status === "EXISTS"
                      ? badge("备份表就绪", "success")
                      : s.backup_table_name && s.backup_status === "MISSING"
                      ? badge("备份表缺失(已降级)", "warn")
                      : null
                  )
                ),
                ...(s.warnings || []).map((sw) =>
                  el("div", { style: { fontSize: "11px", color: "var(--status-warn)" }, text: sw })
                )
              )
            )
          )
        : el("div", { className: "grid-empty", style: { padding: "20px" }, text: "当前范围内暂无可回滚的生效变更" }),
      steps.length > 0
        ? el(
            "details",
            { className: "cl-details-sql" },
            el("summary", { text: `查看 / 复制回滚 SQL（${sqlLines} 行）` }),
            el("div", { style: { marginTop: "8px" } }, sqlBox.root)
          )
        : null
    );

    const execBtn = el("button", {
      type: "button",
      className: "mac-btn mac-btn-danger",
      disabled: !canExec,
      text: steps.length ? `确认回滚（${steps.length} 步）` : "无可回滚变更",
      onClick: () => runRollbackExecution(pv),
    });

    setFooterButtons([
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close() }),
      execBtn,
    ]);
  };

  const renderProgressStep = (pv) => {
    Modal.setCloseLocked(true);
    const total = (pv.steps || []).length;
    const elapsedEl = el("span", { className: "mono", text: "0.0s" });
    const startedAt = Date.now();
    clearInterval(elapsedTimer);
    elapsedTimer = setInterval(() => {
      elapsedEl.textContent = `${((Date.now() - startedAt) / 1000).toFixed(1)}s`;
    }, 200);

    clearEl(
      bodyMount,
      el(
        "div",
        { className: "cl-modal-progress" },
        el(
          "div",
          { className: "cl-progress-ring-wrap" },
          buildProgressRingSvg(),
          el("div", { className: "cl-progress-ring-label", text: `${total} 步` })
        ),
        el(
          "div",
          { className: "cl-progress-focus" },
          el("span", { className: "cl-pulse-dot" }),
          el("span", { text: "正在按 LIFO 逆序执行物理回滚并同步绑标状态..." })
        ),
        el(
          "div",
          { className: "cl-progress-meta" },
          el("span", { text: "已耗时 " }),
          elapsedEl,
          el("span", { text: " · 执行期间请勿关闭窗口" })
        )
      )
    );
    setFooterButtons([
      el("button", { type: "button", className: "mac-btn", disabled: true, text: "正在执行回滚..." }),
    ]);
  };

  const renderReceiptStep = (res) => {
    clearInterval(elapsedTimer);
    elapsedTimer = null;
    Modal.setCloseLocked(false);

    const ok = Boolean(res.ok);
    const partial = Boolean(res.partial_rolled_back);
    const stepResults = res.step_results || [];
    const remainingIds = res.remaining_change_ids || [];
    const remainingSteps = Math.max(0, Number(res.total_steps || 0) - Number(res.completed_steps || 0));

    const tone = ok ? "success" : partial ? "warn" : "danger";
    const headline = ok ? "回滚已完成" : partial ? "断点已保护 · 部分回滚" : "回滚未能完成";
    const iconGlyph = ok ? "✓" : partial ? "!" : "✕";

    const kpis = [
      { label: "已完成步数", value: `${res.completed_steps || 0} / ${res.total_steps || 0}` },
      { label: "已恢复字段", value: String(res.rolled_back_change_count || 0) },
      { label: "剩余步数", value: String(remainingSteps) },
      { label: "涉及表数", value: String(res.affected_table_count || 0) },
    ];

    const stepListEl = el(
      "div",
      { className: "cl-receipt-steps" },
      stepResults.map((sr) => {
        const st = String(sr.status || "").toUpperCase();
        const dotCls = st === "COMPLETED" ? "is-ok" : st === "FAILED" ? "is-fail" : "is-pending";
        const sym = st === "COMPLETED" ? "✓" : st === "FAILED" ? "✕" : "○";
        const sqlToggleWrap = el("div", { style: { display: "none", marginTop: "6px" } });
        let sqlMounted = false;
        const sqlBtn = sr.executed_sql
          ? el("button", {
              type: "button",
              className: "btn btn-xs btn-ghost",
              text: "SQL",
              onClick: () => {
                const show = sqlToggleWrap.style.display === "none";
                sqlToggleWrap.style.display = show ? "block" : "none";
                if (show && !sqlMounted) {
                  sqlMounted = true;
                  const box = new SqlCodeBox({
                    title: `Step ${sr.step_index} SQL`,
                    value: sr.executed_sql,
                    readOnly: true,
                    minHeight: "90px",
                  });
                  clearEl(sqlToggleWrap, box.root);
                }
              },
            })
          : null;

        return el(
          "div",
          { className: "cl-receipt-step-row" },
          el(
            "div",
            { className: "cl-receipt-step-main" },
            el("span", { className: `cl-receipt-step-icon ${dotCls}`, text: sym }),
            el(
              "div",
              { className: "cl-receipt-step-info" },
              el("div", { className: "cl-receipt-step-title", text: `Step ${sr.step_index} · ${sr.summary_text}` }),
              sr.error
                ? el("div", { className: "cl-receipt-step-err", text: sr.error })
                : el("div", {
                    className: "cl-receipt-step-sub",
                    text: [
                      sr.mode_label || strategyLabel(sr.mode_used),
                      sr.degraded_from_backup ? "（备份表缺失已自动降级）" : "",
                      sr.duration_ms ? formatDurationMs(sr.duration_ms) : st === "PENDING" ? "断点保留" : "",
                    ]
                      .filter(Boolean)
                      .join(" · "),
                  })
            ),
            sqlBtn
          ),
          sqlToggleWrap
        );
      })
    );

    clearEl(
      bodyMount,
      el(
        "div",
        { className: "cl-receipt-card" },
        el(
          "div",
          { className: "cl-receipt-header" },
          el("div", { className: `cl-receipt-badge is-${tone}`, text: iconGlyph }),
          el("h3", { className: "cl-receipt-title", text: headline }),
          el("div", {
            className: "cl-receipt-meta mono",
            text: [
              res.rollback_batch_id ? `批次 ${res.rollback_batch_id}` : "",
              `耗时 ${formatDurationMs(res.duration_ms)}`,
            ]
              .filter(Boolean)
              .join(" · "),
          })
        ),
        el(
          "div",
          { className: "cl-receipt-kpis" },
          kpis.map((k) =>
            el(
              "div",
              { className: "cl-receipt-kpi" },
              el("div", { className: "cl-receipt-kpi-val mono", text: k.value }),
              el("div", { className: "cl-receipt-kpi-lbl", text: k.label })
            )
          )
        ),
        stepResults.length > 0 ? stepListEl : null
      )
    );

    const footerBtns = [];
    if (res.remaining_rollback_sql) {
      footerBtns.push(
        el("button", {
          type: "button",
          className: "mac-btn",
          style: { marginRight: "auto" },
          text: "复制剩余 SQL",
          onClick: () => copyTextSafe(res.remaining_rollback_sql, "已复制剩余步骤回滚 SQL"),
        })
      );
    }
    if (remainingIds.length > 0) {
      footerBtns.push(
        el("button", {
          type: "button",
          className: "mac-btn",
          text: "完成",
          onClick: () => Modal.close("partial"),
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: `继续从断点回滚剩余 ${remainingSteps} 步`,
          onClick: async () => {
            if (!activeCheckpointId) {
              activeChangeIds = remainingIds;
            }
            activeIncludeBlocking = false;
            try {
              preview = await loadPreview();
              renderVerifyStep(preview);
            } catch (err) {
              Toast.error(err.message);
            }
          },
        })
      );
    } else {
      footerBtns.push(
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: "完成",
          onClick: () => Modal.close("done"),
        })
      );
    }
    setFooterButtons(footerBtns);
  };

  const runRollbackExecution = async (pv) => {
    renderProgressStep(pv);
    try {
      const res = await panel.view._runTracked(
        activeCheckpointId ? `一键回滚 Checkpoint #${activeCheckpointId}` : "执行落标变更回滚",
        ({ taskId, signal }) =>
          migratorApi.executeRollback(
            {
              checkpoint_id: activeCheckpointId,
              change_ids: activeChangeIds,
              prefer_backup_table: activePreferBackup,
              include_blocking: activeIncludeBlocking,
            },
            { taskId, signal }
          )
      );
      if (panel.view._destroyed) return;
      if (res.workspace_state) {
        panel.view.ws = res.workspace_state;
        if (res.workspace_state.logs) store.updateLogs(res.workspace_state.logs);
      }
      if (res.table_stats_by_conn && panel.view.activeConnId && res.table_stats_by_conn[panel.view.activeConnId]) {
        panel.view.tableStats = res.table_stats_by_conn[panel.view.activeConnId];
        panel.view.tree?.renderTreeBody?.();
      }
      panel.view._bindingsDirtyAfterMigration = true;
      panel.selectedKeys.clear();
      renderReceiptStep(res);
      // 后台按当前筛选条件静默刷新列表，不覆盖用户筛选、不闪烁
      await panel.load({ silent: true });
      panel.view.onStateUpdate?.();
    } catch (err) {
      clearInterval(elapsedTimer);
      elapsedTimer = null;
      Modal.setCloseLocked(false);
      if (isAbortError(err)) {
        Modal.close("aborted");
        return;
      }
      Toast.error(err.message);
      renderVerifyStep(pv);
    }
  };

  Modal.open({
    title: titlePrefix,
    width: "min(760px, 94vw)",
    body: bodyMount,
    footer: [footerMount],
    onClose: () => {
      clearInterval(elapsedTimer);
      elapsedTimer = null;
      Modal.setCloseLocked(false);
    },
  });
  renderVerifyStep(preview);
}
