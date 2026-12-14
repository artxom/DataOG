/**
 * Data.O.G 数据探查在线编辑：批量粘贴 Excel / CSV 新增行弹窗 (paste_rows_modal.js)
 *
 * 遵循 Apple HIG 极简行动线规范：
 * - 顶部紧凑粘贴区 + 一行选项胶囊（分隔符 / 首行表头 / 空值策略 / 跳过自增列）
 * - 实时可视化列映射与前 8 行预览表（表头内嵌目标字段下拉映射，一眼核对 NULL / DEFAULT）
 * - 兼任「粘贴新增行」与直接 ⌘V 后的「调整粘贴映射 / 撤销本次粘贴」
 */

import { badge, clearEl, el, svgIcon } from "../../core/dom.js";
import { Modal } from "../../ui/modal.js";
import {
  MAX_EDITOR_OPERATIONS,
  buildInsertedRowRecords,
  computeColumnMapping,
  parseClipboardTable,
} from "./clipboard_table_parser.js";

const PREVIEW_ROW_LIMIT = 8;

function _formatCellPreviewText(v) {
  const s = String(v ?? "");
  return s.length > 48 ? `${s.slice(0, 48)}…` : s;
}

/**
 * 打开「粘贴新增行 / 调整粘贴映射」模态弹窗
 * @param {{
 *   tableColumns: ReturnType<typeof import("./clipboard_table_parser.js").normalizeTableColumns>,
 *   existingPendingOps: number,
 *   adjustBatch?: {
 *     rawText: string,
 *     htmlText?: string,
 *     tempIds: string[],
 *     options?: {
 *       delimiter?: string,
 *       useHeader?: boolean,
 *       skipAutoIncrement?: boolean,
 *       startColIdx?: number,
 *       emptyAsNull?: boolean,
 *       parseNullTokens?: boolean,
 *       customMapping?: number[] | null,
 *     },
 *   } | null,
 *   onApply: (params: {
 *     rawText: string,
 *     htmlText: string,
 *     delimiter: string,
 *     useHeader: boolean,
 *     skipAutoIncrement: boolean,
 *     startColIdx: number,
 *     emptyAsNull: boolean,
 *     parseNullTokens: boolean,
 *     customMapping: number[],
 *     replaceBatchTempIds: string[] | null,
 *   }) => void,
 *   onUndoBatch?: (tempIds: string[]) => void,
 * }} config
 */
export function openPasteRowsModal({
  tableColumns = [],
  existingPendingOps = 0,
  adjustBatch = null,
  onApply,
  onUndoBatch,
}) {
  const isAdjust = Boolean(adjustBatch && Array.isArray(adjustBatch.tempIds) && adjustBatch.tempIds.length > 0);
  const replaceCount = isAdjust ? adjustBatch.tempIds.length : 0;
  const hasAutoIncCols = tableColumns.some((c) => c.isAutoIncrement);

  let rawText = isAdjust ? String(adjustBatch.rawText || "") : "";
  let htmlText = isAdjust ? String(adjustBatch.htmlText || "") : "";
  let delimiterOpt = isAdjust && adjustBatch.options?.delimiter ? adjustBatch.options.delimiter : "auto";
  let useHeaderOpt = isAdjust && typeof adjustBatch.options?.useHeader === "boolean"
    ? adjustBatch.options.useHeader
    : "auto";
  let skipAutoOpt = isAdjust && typeof adjustBatch.options?.skipAutoIncrement === "boolean"
    ? adjustBatch.options.skipAutoIncrement
    : "auto";
  let startColIdx = isAdjust ? Number(adjustBatch.options?.startColIdx || 0) : 0;
  let emptyAsNull = isAdjust && typeof adjustBatch.options?.emptyAsNull === "boolean"
    ? adjustBatch.options.emptyAsNull
    : true;
  let parseNullTokens = isAdjust && typeof adjustBatch.options?.parseNullTokens === "boolean"
    ? adjustBatch.options.parseNullTokens
    : true;
  let customMapping =
    isAdjust && Array.isArray(adjustBatch.options?.customMapping)
      ? [...adjustBatch.options.customMapping]
      : null;

  const statusPill = el("span", { className: "de-paste-status mono", text: "等待粘贴" });
  const clearBtn = el("button", {
    type: "button",
    className: "btn btn-xs btn-ghost",
    text: "清空",
    hidden: !rawText,
    onClick: () => {
      rawText = "";
      htmlText = "";
      textarea.value = "";
      customMapping = null;
      useHeaderOpt = "auto";
      skipAutoOpt = "auto";
      startColIdx = 0;
      delimiterOpt = "auto";
      delimSelect.value = "auto";
      refreshPreview();
      textarea.focus();
    },
  });

  const textarea = el("textarea", {
    className: "mac-input mono de-paste-textarea",
    rows: "4",
    spellcheck: "false",
    placeholder: "按 ⌘V / Ctrl+V 粘贴 Excel、WPS 或 CSV 多行数据（支持带表头、引号与内嵌换行）...",
    value: rawText,
    onPaste: (e) => {
      const cd = e?.clipboardData;
      if (!cd) return;
      const plain = cd.getData("text/plain") || "";
      const html = cd.getData("text/html") || "";
      htmlText = html;
      // 若 text/plain 为空而仅有 HTML 表格，直接接管提取
      if (!plain && html && /<table\b/i.test(html)) {
        e.preventDefault();
        rawText = "";
        customMapping = null;
        useHeaderOpt = "auto";
        skipAutoOpt = "auto";
        startColIdx = 0;
        refreshPreview();
      } else {
        // 新粘贴内容时重置手工列映射以便重新智能匹配
        customMapping = null;
        useHeaderOpt = "auto";
        skipAutoOpt = "auto";
        startColIdx = 0;
      }
    },
    onInput: (e) => {
      rawText = e.target.value;
      if (!rawText) htmlText = "";
      customMapping = null;
      refreshPreview();
    },
    onKeydown: (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key === "Enter" && latestState?.canSubmit) {
        e.preventDefault();
        submitBtn.click();
      }
    },
  });

  const delimSelect = el(
    "select",
    {
      className: "mac-input mac-input-sm de-paste-select",
      "aria-label": "列分隔符",
      onChange: (e) => {
        delimiterOpt = e.target.value;
        customMapping = null;
        refreshPreview();
      },
    },
    ...[
      { v: "auto", t: "分隔符: 自动" },
      { v: "\t", t: "Tab (Excel)" },
      { v: ",", t: "逗号 (,)" },
      { v: ";", t: "分号 (;)" },
      { v: "none", t: "单列整行" },
    ].map((opt) => {
      const o = el("option", { value: opt.v, text: opt.t });
      if (opt.v === delimiterOpt) o.selected = true;
      return o;
    })
  );

  const headerCb = el("input", {
    type: "checkbox",
    checked: useHeaderOpt === true,
    onChange: (e) => {
      useHeaderOpt = e.target.checked;
      customMapping = null;
      refreshPreview();
    },
  });

  const emptyNullCb = el("input", {
    type: "checkbox",
    checked: emptyAsNull,
    onChange: (e) => {
      emptyAsNull = e.target.checked;
      refreshPreview();
    },
  });

  const nullTokenCb = el("input", {
    type: "checkbox",
    checked: parseNullTokens,
    onChange: (e) => {
      parseNullTokens = e.target.checked;
      refreshPreview();
    },
  });

  const skipAutoCb = el("input", {
    type: "checkbox",
    checked: skipAutoOpt === true,
    onChange: (e) => {
      skipAutoOpt = e.target.checked;
      customMapping = null;
      refreshPreview();
    },
  });

  const skipAutoLabel = el(
    "label",
    { className: "de-paste-check", hidden: !hasAutoIncCols },
    skipAutoCb,
    el("span", { text: "跳过自增列" })
  );

  const optionsBar = el(
    "div",
    { className: "de-paste-options" },
    delimSelect,
    el("label", { className: "de-paste-check" }, headerCb, el("span", { text: "首行作表头" })),
    el("label", { className: "de-paste-check" }, emptyNullCb, el("span", { text: "空值作 NULL/DEFAULT" })),
    el("label", { className: "de-paste-check" }, nullTokenCb, el("span", { text: "识别 NULL/\\N" })),
    skipAutoLabel
  );

  const warningBox = el("div", { className: "de-confirm-warnings", hidden: true });
  const previewHost = el("div", { className: "de-paste-preview-host" });

  const cancelBtn = el("button", {
    type: "button",
    className: "mac-btn",
    text: "取消",
    onClick: () => Modal.close("cancel"),
  });

  const submitBtn = el("button", {
    type: "button",
    className: "mac-btn mac-btn-primary",
    disabled: true,
    text: isAdjust ? "更新行" : "插入行",
    onClick: () => {
      if (!latestState || !latestState.canSubmit) return;
      const snap = latestState;
      Modal.close("apply");
      onApply?.({
        rawText,
        htmlText,
        delimiter: delimiterOpt,
        useHeader: snap.mapping.hasHeader,
        skipAutoIncrement: snap.mapping.skippedAutoIncrement,
        startColIdx: snap.mapping.effectiveStartColIdx,
        emptyAsNull,
        parseNullTokens,
        customMapping: [...snap.mapping.colMapping],
        replaceBatchTempIds: isAdjust ? [...adjustBatch.tempIds] : null,
      });
    },
  });

  const undoBtn = isAdjust
    ? el(
        "button",
        {
          type: "button",
          className: "mac-btn mac-btn-ghost de-btn-soft-danger",
          style: { marginRight: "auto" },
          onClick: () => {
            Modal.close("undo");
            onUndoBatch?.([...adjustBatch.tempIds]);
          },
        },
        svgIcon("trash", 13),
        ` 撤销本次 ${replaceCount} 行`
      )
    : null;

  let latestState = null;

  function refreshPreview() {
    clearBtn.hidden = !rawText && !htmlText;
    const parsed = parseClipboardTable(rawText, { delimiter: delimiterOpt, htmlText });
    const mapping = computeColumnMapping(parsed, tableColumns, {
      useHeader: useHeaderOpt,
      skipAutoIncrement: skipAutoOpt,
      startColIdx,
      customMapping,
    });

    headerCb.checked = mapping.hasHeader;
    skipAutoCb.checked = mapping.skippedAutoIncrement;
    skipAutoLabel.hidden = !hasAutoIncCols || mapping.headerMappedByName;

    const rowCount = mapping.dataRows.length;
    const colCount = mapping.colMapping.length;
    const activeMappedCols = mapping.colMapping.filter((i) => i >= 0);

    // 检测重复目标列映射
    const seenTargets = new Set();
    const dupTargets = new Set();
    for (const tIdx of activeMappedCols) {
      if (seenTargets.has(tIdx)) dupTargets.add(tIdx);
      else seenTargets.add(tIdx);
    }

    const projectedOps = Math.max(0, existingPendingOps - replaceCount) + rowCount;
    const warnings = [];
    if (dupTargets.size > 0) {
      const names = [...dupTargets].map((idx) => tableColumns[idx]?.name || `#${idx}`).join("、");
      warnings.push(`存在多个粘贴列映射到同一目标字段 (${names})，请调整下拉选择。`);
    }
    if (rowCount > 0 && activeMappedCols.length === 0) {
      warnings.push("当前所有粘贴列均未映射到可写目标字段，请在下方表头下拉中指定目标列。");
    }
    if (projectedOps > MAX_EDITOR_OPERATIONS) {
      warnings.push(
        `待提交操作总数将达到 ${projectedOps} 条，超出单次在线编辑上限 (${MAX_EDITOR_OPERATIONS} 条)，请分批粘贴提交。`
      );
    }
    if (mapping.ignoredExtraCols > 0) {
      warnings.push(`有 ${mapping.ignoredExtraCols} 列未映射到目标表字段，导入时将忽略。`);
    }

    if (warnings.length > 0) {
      clearEl(
        warningBox,
        ...warnings.map((w) => el("div", { text: `⚠ ${w}` }))
      );
      warningBox.hidden = false;
    } else {
      clearEl(warningBox);
      warningBox.hidden = true;
    }

    if (!parsed.rows.length) {
      statusPill.textContent = "等待粘贴";
      clearEl(
        previewHost,
        el("div", {
          className: "de-paste-empty",
          text: "粘贴后将自动识别 Excel / CSV 分隔符与表头，并在此预览写入效果",
        })
      );
      submitBtn.disabled = true;
      submitBtn.textContent = isAdjust ? "更新行" : "插入行";
      latestState = { parsed, mapping, canSubmit: false };
      return;
    }

    statusPill.textContent = `${parsed.formatLabel} · ${rowCount} 行 × ${colCount} 列${
      mapping.hasHeader ? " · 含表头" : ""
    }`;

    const previewSlice = mapping.dataRows.slice(0, PREVIEW_ROW_LIMIT);
    const previewRecords = buildInsertedRowRecords(previewSlice, mapping.colMapping, tableColumns, {
      emptyAsNull,
      parseNullTokens,
    });

    const thNodes = [
      el("th", { className: "de-gutter-th", text: "+" }),
      ...mapping.sourceHeaders.map((srcLabel, srcIdx) => {
        const mappedTarget = mapping.colMapping[srcIdx];
        const selectEl = el(
          "select",
          {
            className: `mac-input mac-input-sm de-paste-col-select ${
              mappedTarget < 0 ? "is-ignored" : dupTargets.has(mappedTarget) ? "is-dup" : ""
            }`.trim(),
            "aria-label": `${srcLabel} 目标列映射`,
            onChange: (e) => {
              const nextMap = [...mapping.colMapping];
              nextMap[srcIdx] = Number(e.target.value);
              customMapping = nextMap;
              refreshPreview();
            },
          },
          el("option", { value: "-1", text: "— 忽略此列 —", selected: mappedTarget < 0 }),
          ...tableColumns.map((col) => {
            const tags = [];
            if (col.isPrimaryKey) tags.push("PK");
            if (col.isAutoIncrement) tags.push("自增");
            if (col.editableInsert === false) tags.push("只读");
            const optText = tags.length ? `${col.name} (${tags.join("/")})` : col.name;
            return el("option", {
              value: String(col.index),
              text: optText,
              disabled: col.editableInsert === false,
              selected: mappedTarget === col.index,
            });
          })
        );

        return el(
          "th",
          { className: "de-paste-map-th" },
          el(
            "div",
            { className: "de-paste-th-src", title: srcLabel },
            el("span", { text: srcLabel }),
            mappedTarget >= 0 ? badge("→", "info") : badge("略", "neutral")
          ),
          selectEl
        );
      }),
    ];

    const trNodes = previewSlice.map((_rawRow, rIdx) => {
      const rec = previewRecords[rIdx];
      const tds = [
        el("td", { className: "de-gutter-td is-insert mono", text: String(rIdx + 1) }),
        ...mapping.colMapping.map((targetIdx, srcIdx) => {
          if (targetIdx < 0) {
            const rawVal = String(previewSlice[rIdx]?.[srcIdx] ?? "");
            return el(
              "td",
              { className: "de-paste-td is-ignored", title: rawVal },
              el("span", { text: _formatCellPreviewText(rawVal) || "—" })
            );
          }
          const col = tableColumns[targetIdx];
          const val = rec.values[targetIdx];
          const srcCol = col.sourceColumn || col.name;
          const isExplicitNull = rec.explicitNullCols.has(srcCol);
          const isDef = val === null && !isExplicitNull && (col.hasDefault || col.isAutoIncrement);

          let cellNode;
          if (isDef) {
            cellNode = el("span", { className: "de-null-pill is-default mono", text: "DEFAULT" });
          } else if (val === null || val === undefined) {
            cellNode = el("span", { className: "de-null-pill mono", text: "NULL" });
          } else if (val === "") {
            cellNode = el("span", { className: "de-empty-pill", text: "(空串)" });
          } else {
            cellNode = el("span", { className: "de-cell-text", text: _formatCellPreviewText(val) });
          }
          return el("td", { className: "de-paste-td", title: val === null ? "NULL" : String(val) }, cellNode);
        }),
      ];
      return el("tr", { className: "de-row is-inserted" }, tds);
    });

    const moreHint =
      rowCount > PREVIEW_ROW_LIMIT
        ? el("div", {
            className: "de-paste-more-hint mono",
            text: `仅预览前 ${PREVIEW_ROW_LIMIT} 行，其余 ${rowCount - PREVIEW_ROW_LIMIT} 行将一并作为新增行插入`,
          })
        : null;

    clearEl(
      previewHost,
      el(
        "div",
        { className: "table-wrapper de-paste-preview-table-wrap" },
        el(
          "table",
          { className: "data-grid-table de-paste-preview-table" },
          el("thead", {}, el("tr", {}, thNodes)),
          el("tbody", {}, trNodes)
        )
      ),
      moreHint
    );

    const canSubmit =
      rowCount > 0 &&
      activeMappedCols.length > 0 &&
      dupTargets.size === 0 &&
      projectedOps <= MAX_EDITOR_OPERATIONS;

    submitBtn.disabled = !canSubmit;
    submitBtn.textContent = isAdjust ? `更新这 ${rowCount} 行` : `插入 ${rowCount} 行`;
    latestState = { parsed, mapping, canSubmit };
  }

  const body = el(
    "div",
    { className: "de-modal-stack" },
    el(
      "div",
      { className: "de-paste-head" },
      el("span", { className: "de-field-label", text: "粘贴 Excel / CSV 数据" }),
      el("div", { className: "de-paste-head-right" }, statusPill, clearBtn)
    ),
    textarea,
    optionsBar,
    warningBox,
    previewHost
  );

  refreshPreview();

  Modal.open({
    title: isAdjust ? "调整粘贴列映射" : "粘贴新增多行",
    width: "min(840px, 94vw)",
    body,
    footer: [undoBtn, cancelBtn, submitBtn].filter(Boolean),
  });

  setTimeout(() => {
    try {
      textarea.focus();
    } catch (_e) {
      // 忽略 Node MockNode 环境
    }
  }, 30);
}
