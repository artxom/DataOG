/**
 * Data.O.G 数据探查在线编辑：剪贴板表格解析与列映射引擎 (clipboard_table_parser.js)
 *
 * 零 DOM 强耦合纯逻辑模块（同时兼容浏览器与 Node.js 自动化测试）：
 * - 完整 RFC 4180 状态机解析 Excel/WPS/Google Sheets TSV 与逗号/分号 CSV（含 UTF-8 BOM、
 *   双引号转义 `""`、单元格内嵌换行、无引号中段 `"` 如 `15" Monitor` 与单列多行）；
 * - 可选 HTML `<table>` 剪贴板回退提取（基于惰性 DOMParser 安全解析）；
 * - 智能识别首行表头（同时匹配物理列名、展示列名与中文字段注释 `column_comment`）；
 * - 智能处理自增列/默认值列跳过、聚焦起始列偏移与 NULL / `\N` / DEFAULT / 空串区分。
 */

export const MAX_EDITOR_OPERATIONS = 2000;

function _stripBom(text) {
  const s = String(text ?? "");
  return s.charCodeAt(0) === 0xfeff ? s.slice(1) : s;
}

function _normalizeHeaderToken(raw) {
  return String(raw ?? "")
    .trim()
    .replace(/^["'`\[\]]+|["'`\[\]]+$/g, "")
    .trim()
    .toLowerCase();
}

/**
 * RFC 4180 状态机解析器：支持 `delimiter` 为 `"\t"` / `","` / `";"` 或 `null`（单列多行）
 * @param {string} rawText
 * @param {string | null} delimiter
 * @returns {{ rows: string[][], skippedBlankRows: number }}
 */
export function parseRfc4180(rawText, delimiter) {
  const s = _stripBom(rawText);
  if (!s) return { rows: [], skippedBlankRows: 0 };

  const rows = [];
  let row = [];
  let field = "";
  let inQuotes = false;
  let atFieldStart = true;

  for (let i = 0; i < s.length; i += 1) {
    const ch = s[i];
    if (inQuotes) {
      if (ch === '"') {
        if (s[i + 1] === '"') {
          field += '"';
          i += 1;
        } else {
          inQuotes = false;
        }
      } else if (ch === "\r") {
        if (s[i + 1] === "\n") i += 1;
        field += "\n";
      } else {
        field += ch;
      }
      continue;
    }

    if (atFieldStart && ch === '"') {
      inQuotes = true;
      atFieldStart = false;
    } else if (delimiter !== null && ch === delimiter) {
      row.push(field);
      field = "";
      atFieldStart = true;
    } else if (ch === "\r" || ch === "\n") {
      if (ch === "\r" && s[i + 1] === "\n") i += 1;
      row.push(field);
      rows.push(row);
      row = [];
      field = "";
      atFieldStart = true;
    } else {
      field += ch;
      atFieldStart = false;
    }
  }

  // 尾部没有以换行结尾时补入最后一行；若末尾本身就是换行符，则不产生幽灵空行
  if (row.length > 0 || field.length > 0 || !atFieldStart) {
    row.push(field);
    rows.push(row);
  }

  // 剔除末尾全部为空的尾行（例如 Excel 选中末尾多带了空白行或多余空行）
  while (rows.length > 0 && rows[rows.length - 1].every((cell) => cell === "")) {
    rows.pop();
  }

  // 剔除中间全空白分隔行并统计数量
  const cleaned = [];
  let skippedBlankRows = 0;
  for (const r of rows) {
    if (r.every((cell) => cell === "")) {
      skippedBlankRows += 1;
      continue;
    }
    cleaned.push(r);
  }

  return { rows: cleaned, skippedBlankRows };
}

/**
 * 在 `text/plain` 为空但存在 `text/html` 表格时，用惰性 DOMParser 安全提取二维文本
 * @param {string} htmlText
 * @returns {string[][] | null}
 */
export function extractRowsFromHtmlTable(htmlText) {
  const html = String(htmlText || "");
  if (!html || !/<table\b/i.test(html)) return null;
  if (typeof DOMParser !== "function") return null;
  try {
    const doc = new DOMParser().parseFromString(html, "text/html");
    const table = doc.querySelector("table");
    if (!table) return null;
    const trList = table.querySelectorAll("tr");
    const rows = [];
    for (const tr of trList) {
      const cellNodes = tr.querySelectorAll("th, td");
      if (!cellNodes.length) continue;
      const row = [];
      for (const td of cellNodes) {
        let txt = String(td.textContent ?? "").replace(/\r\n?/g, "\n");
        if (txt === "\u00a0") txt = "";
        row.push(txt);
      }
      if (!row.every((c) => c === "")) {
        rows.push(row);
      }
    }
    return rows.length > 0 ? rows : null;
  } catch (_err) {
    return null;
  }
}

function _sampleTextForDetect(rawText) {
  const s = _stripBom(rawText);
  if (s.length <= 32768) return s;
  // 在未闭合引号外截取前 60 行，避免超大粘贴检测耗时
  let inQuotes = false;
  let lines = 0;
  for (let i = 0; i < s.length; i += 1) {
    const ch = s[i];
    if (ch === '"') {
      if (inQuotes && s[i + 1] === '"') {
        i += 1;
      } else {
        inQuotes = !inQuotes;
      }
    } else if (!inQuotes && ch === "\n") {
      lines += 1;
      if (lines >= 60) return s.slice(0, i + 1);
    }
  }
  return s.slice(0, 32768);
}

function _scoreCandidate(rows) {
  if (!rows.length) {
    return { multiColRatio: 0, consistency: 0, modeCount: 0, maxCols: 0 };
  }
  const freq = new Map();
  let multiColRows = 0;
  let maxCols = 0;
  for (const r of rows) {
    const n = r.length;
    if (n > maxCols) maxCols = n;
    if (n > 1) {
      multiColRows += 1;
      freq.set(n, (freq.get(n) || 0) + 1);
    }
  }
  let modeCount = 0;
  let modeFreq = 0;
  for (const [colCnt, cnt] of freq.entries()) {
    if (cnt > modeFreq || (cnt === modeFreq && colCnt > modeCount)) {
      modeFreq = cnt;
      modeCount = colCnt;
    }
  }
  return {
    multiColRatio: multiColRows / rows.length,
    consistency: modeFreq / rows.length,
    modeCount,
    maxCols,
  };
}

/**
 * 自动探测 Excel TSV (`\t`) / CSV 逗号 (`,`) / CSV 分号 (`;`) / 单列多行 (`none`)
 * @param {string} rawText
 * @returns {"\t" | "," | ";" | "none"}
 */
export function detectDelimiter(rawText) {
  const sample = _sampleTextForDetect(rawText);
  if (!sample.trim()) return "none";

  // 1. 优先识别 Tab（Excel / WPS / Numbers / Google Sheets / DBeaver 标准剪贴板格式）
  const tabParsed = parseRfc4180(sample, "\t").rows;
  const tabStats = _scoreCandidate(tabParsed);
  if (
    tabStats.modeCount >= 2 &&
    (tabParsed.length === 1 || tabStats.consistency >= 0.5 || tabStats.multiColRatio >= 0.8)
  ) {
    return "\t";
  }

  // 2. 评估逗号与分号 CSV
  const commaParsed = parseRfc4180(sample, ",").rows;
  const semiParsed = parseRfc4180(sample, ";").rows;
  const commaStats = _scoreCandidate(commaParsed);
  const semiStats = _scoreCandidate(semiParsed);

  const isViable = (rows, st) => {
    if (st.modeCount < 2) return false;
    if (rows.length === 1) return st.maxCols >= 2;
    return st.consistency >= 0.5 || st.multiColRatio >= 0.7;
  };

  const cOk = isViable(commaParsed, commaStats);
  const sOk = isViable(semiParsed, semiStats);

  if (cOk && !sOk) return ",";
  if (sOk && !cOk) return ";";
  if (cOk && sOk) {
    const score = (st, bonus) =>
      st.consistency * 10 + st.multiColRatio * 4 + Math.min(st.modeCount, 24) * 0.25 + bonus;
    return score(commaStats, 0.05) >= score(semiStats, 0) ? "," : ";";
  }

  return "none";
}

export function formatDelimiterLabel(delimiter) {
  if (delimiter === "\t") return "TSV (Excel)";
  if (delimiter === ",") return "CSV (逗号)";
  if (delimiter === ";") return "CSV (分号)";
  return "单列多行";
}

/**
 * 解析剪贴板文本（自动/指定分隔符，支持 HTML `<table>` 回退）
 * @param {string} rawText
 * @param {{ delimiter?: "auto" | "\t" | "," | ";" | "none", htmlText?: string }} [options]
 */
export function parseClipboardTable(rawText, options = {}) {
  const delimiterOpt = options.delimiter || "auto";
  const htmlText = String(options.htmlText || "");
  const hasHtmlTable = /<table\b/i.test(htmlText);
  const stripped = _stripBom(rawText);

  if (!stripped || !stripped.replace(/[\r\n]/g, "").length) {
    if (hasHtmlTable) {
      const htmlRows = extractRowsFromHtmlTable(htmlText);
      if (htmlRows && htmlRows.length > 0) {
        const maxCols = htmlRows.reduce((m, r) => Math.max(m, r.length), 0);
        return {
          rows: htmlRows,
          delimiter: maxCols > 1 ? "\t" : "none",
          formatLabel: maxCols > 1 ? "表格 (HTML)" : "单列多行",
          maxCols,
          skippedBlankRows: 0,
          hasHtmlTable: true,
          fromHtmlTable: true,
        };
      }
    }
    return {
      rows: [],
      delimiter: "none",
      formatLabel: "空内容",
      maxCols: 0,
      skippedBlankRows: 0,
      hasHtmlTable,
      fromHtmlTable: false,
    };
  }

  const effDelim = delimiterOpt === "auto" ? detectDelimiter(stripped) : delimiterOpt;
  const { rows, skippedBlankRows } = parseRfc4180(stripped, effDelim === "none" ? null : effDelim);
  const maxCols = rows.reduce((m, r) => Math.max(m, r.length), 0);

  return {
    rows,
    delimiter: effDelim,
    formatLabel: formatDelimiterLabel(effDelim),
    maxCols,
    skippedBlankRows,
    hasHtmlTable,
    fromHtmlTable: false,
  };
}

/**
 * 将前端结果集列与 `editContext.column_meta` 规范化为统一的表列描述列表
 * @param {Array<any>} resultColumns
 * @param {Array<any>} columnMeta
 */
export function normalizeTableColumns(resultColumns = [], columnMeta = []) {
  return (resultColumns || []).map((c, idx) => {
    const cm = (columnMeta || [])[idx] || null;
    const visName = typeof c === "string" ? c : c?.name || `col_${idx}`;
    return {
      index: idx,
      name: visName,
      sourceColumn: cm?.source_column || visName,
      columnComment: String(cm?.column_comment || "").trim(),
      dataType: String(cm?.data_type || ""),
      isNotNull: Boolean(cm?.is_not_null),
      hasDefault: Boolean(cm?.has_default),
      isPrimaryKey: Boolean(cm?.is_primary_key),
      isUniqueKey: Boolean(cm?.is_unique_key),
      isAutoIncrement: Boolean(cm?.is_auto_increment),
      editableInsert: cm ? cm.editable_insert !== false : true,
      readonlyReason: String(cm?.readonly_reason || ""),
    };
  });
}

function _buildColumnNameLookup(tableColumns) {
  const exactMap = new Map();
  for (const col of tableColumns) {
    const srcKey = _normalizeHeaderToken(col.sourceColumn);
    const nameKey = _normalizeHeaderToken(col.name);
    if (srcKey && !exactMap.has(srcKey)) exactMap.set(srcKey, col.index);
    if (nameKey && !exactMap.has(nameKey)) exactMap.set(nameKey, col.index);
  }

  // 支持按字段中文注释匹配（仅当注释非空、唯一且不与字段名冲突时启用）
  const commentCounts = new Map();
  for (const col of tableColumns) {
    const ck = _normalizeHeaderToken(col.columnComment);
    if (ck) commentCounts.set(ck, (commentCounts.get(ck) || 0) + 1);
  }
  const commentMap = new Map();
  for (const col of tableColumns) {
    const ck = _normalizeHeaderToken(col.columnComment);
    if (ck && commentCounts.get(ck) === 1 && !exactMap.has(ck)) {
      commentMap.set(ck, col.index);
    }
  }

  return { exactMap, commentMap };
}

/**
 * 检测首行是否为表头（匹配字段名 / 别名 / 中文字段注释）
 * @param {string[][]} rows
 * @param {ReturnType<typeof normalizeTableColumns>} tableColumns
 */
export function detectHeaderRow(rows, tableColumns) {
  if (!Array.isArray(rows) || rows.length < 2 || !tableColumns.length) {
    return {
      isHeader: false,
      matchedCount: 0,
      headerMapping: [],
      unmatchedHeaders: [],
    };
  }

  const { exactMap, commentMap } = _buildColumnNameLookup(tableColumns);
  const firstRow = rows[0] || [];
  const usedTargets = new Set();
  const headerMapping = [];
  const unmatchedHeaders = [];
  let matchedCount = 0;
  let nonEmptyCount = 0;

  for (const rawCell of firstRow) {
    const norm = _normalizeHeaderToken(rawCell);
    if (!norm) {
      headerMapping.push(-1);
      continue;
    }
    nonEmptyCount += 1;
    let targetIdx = exactMap.has(norm) ? exactMap.get(norm) : commentMap.has(norm) ? commentMap.get(norm) : -1;
    if (targetIdx >= 0 && usedTargets.has(targetIdx)) {
      targetIdx = -1;
    }
    if (targetIdx >= 0) {
      usedTargets.add(targetIdx);
      matchedCount += 1;
      headerMapping.push(targetIdx);
    } else {
      headerMapping.push(-1);
      unmatchedHeaders.push(String(rawCell).trim());
    }
  }

  if (nonEmptyCount === 0) {
    return { isHeader: false, matchedCount: 0, headerMapping, unmatchedHeaders };
  }

  let isHeader = false;
  if (firstRow.length === 1) {
    const secondNorm = _normalizeHeaderToken(rows[1]?.[0]);
    const firstNorm = _normalizeHeaderToken(firstRow[0]);
    isHeader = matchedCount === 1 && secondNorm !== firstNorm;
  } else {
    isHeader = matchedCount >= 2 && matchedCount / nonEmptyCount >= 0.6;
  }

  return { isHeader, matchedCount, headerMapping, unmatchedHeaders };
}

/**
 * 综合表头检测、自增列智能跳过、聚焦起始列偏移与用户手工覆盖，计算最终列映射
 * @param {ReturnType<typeof parseClipboardTable>} parsed
 * @param {ReturnType<typeof normalizeTableColumns>} tableColumns
 * @param {{
 *   useHeader?: "auto" | boolean,
 *   skipAutoIncrement?: "auto" | boolean,
 *   startColIdx?: number,
 *   customMapping?: number[] | null,
 * }} [options]
 */
export function computeColumnMapping(parsed, tableColumns, options = {}) {
  const rows = parsed?.rows || [];
  const headerInfo = detectHeaderRow(rows, tableColumns);

  let hasHeader = false;
  if (options.useHeader === true) {
    hasHeader = rows.length >= 1;
  } else if (options.useHeader === false) {
    hasHeader = false;
  } else {
    hasHeader = headerInfo.isHeader;
  }

  const dataRows = hasHeader ? rows.slice(1) : rows;
  const colCount = Math.max(
    parsed?.maxCols || 0,
    hasHeader ? (rows[0]?.length || 0) : 0
  );
  const sourceHeaders = Array.from({ length: colCount }, (_, i) => {
    if (hasHeader) {
      const h = String(rows[0]?.[i] ?? "").trim();
      return h || `第 ${i + 1} 列`;
    }
    return `第 ${i + 1} 列`;
  });

  const insertableNonAuto = tableColumns.filter(
    (c) => c.editableInsert !== false && !c.isAutoIncrement
  );
  const rawStartCol = Math.max(
    0,
    Math.min(Number(options.startColIdx || 0), Math.max(0, tableColumns.length - 1))
  );
  // 若自动聚焦在非第 0 列（例如点击「+ 新增行」自动聚焦第 1 列），但用户粘贴了完整全列，则回退从第 0 列对齐
  let effectiveStartColIdx = rawStartCol;
  if (
    !hasHeader &&
    effectiveStartColIdx > 0 &&
    effectiveStartColIdx + colCount > tableColumns.length &&
    colCount <= tableColumns.length
  ) {
    effectiveStartColIdx = 0;
  }

  let skippedAutoIncrement = false;
  let skippedAutoCols = [];
  let colMapping = [];
  let unmatchedHeaders = [];
  let headerMappedByName = false;

  if (Array.isArray(options.customMapping) && options.customMapping.length === colCount) {
    skippedAutoIncrement = options.skipAutoIncrement === true;
    colMapping = options.customMapping.map((tIdx) => {
      const n = Number(tIdx);
      if (!Number.isInteger(n) || n < 0 || n >= tableColumns.length) return -1;
      return tableColumns[n].editableInsert === false ? -1 : n;
    });
  } else if (hasHeader && headerInfo.matchedCount > 0) {
    headerMappedByName = true;
    const rawHeaderMap = headerInfo.headerMapping;
    colMapping = Array.from({ length: colCount }, (_, i) => {
      const tIdx = i < rawHeaderMap.length ? rawHeaderMap[i] : -1;
      if (tIdx < 0 || tIdx >= tableColumns.length) return -1;
      return tableColumns[tIdx].editableInsert === false ? -1 : tIdx;
    });
    unmatchedHeaders = headerInfo.unmatchedHeaders;
  } else {
    // 位置顺序映射（含用户手动勾选「首行作表头」但表头名称未命中字段名时的回退）
    if (options.skipAutoIncrement === true) {
      skippedAutoIncrement = true;
    } else if (options.skipAutoIncrement === false) {
      skippedAutoIncrement = false;
    } else {
      skippedAutoIncrement =
        effectiveStartColIdx === 0 &&
        colCount > 0 &&
        colCount === insertableNonAuto.length &&
        insertableNonAuto.length < tableColumns.length;
    }

    if (skippedAutoIncrement) {
      const candidates = tableColumns.filter(
        (c) => c.index >= effectiveStartColIdx && c.editableInsert !== false && !c.isAutoIncrement
      );
      colMapping = Array.from({ length: colCount }, (_, i) =>
        i < candidates.length ? candidates[i].index : -1
      );
      skippedAutoCols = tableColumns
        .filter((c) => c.index >= effectiveStartColIdx && c.isAutoIncrement)
        .map((c) => c.name);
    } else {
      colMapping = Array.from({ length: colCount }, (_, i) => {
        const tIdx = effectiveStartColIdx + i;
        if (tIdx >= tableColumns.length) return -1;
        return tableColumns[tIdx].editableInsert === false ? -1 : tIdx;
      });
    }
  }

  let ignoredExtraCols = 0;
  if (!headerMappedByName) {
    for (let i = 0; i < colMapping.length; i += 1) {
      if (colMapping[i] === -1) ignoredExtraCols += 1;
    }
  } else {
    const headerLen = rows[0]?.length || 0;
    for (let i = headerLen; i < colMapping.length; i += 1) {
      if (colMapping[i] === -1) ignoredExtraCols += 1;
    }
  }

  return {
    hasHeader,
    headerAutoDetected: headerInfo.isHeader,
    headerMappedByName,
    skippedAutoIncrement,
    skippedAutoCols,
    dataRows,
    sourceHeaders,
    colMapping,
    ignoredExtraCols,
    unmatchedHeaders,
    effectiveStartColIdx,
  };
}

/**
 * 将解析出的二维数据按列映射转换为 `DataEditorGrid.insertedRows` 记录数组
 * @param {string[][]} dataRows
 * @param {number[]} colMapping
 * @param {ReturnType<typeof normalizeTableColumns>} tableColumns
 * @param {{ emptyAsNull?: boolean, parseNullTokens?: boolean }} [options]
 * @returns {Array<{ values: any[], explicitNullCols: Set<string> }>}
 */
export function buildInsertedRowRecords(dataRows, colMapping, tableColumns, options = {}) {
  const emptyAsNull = options.emptyAsNull !== false;
  const parseNullTokens = options.parseNullTokens !== false;

  return (dataRows || []).map((srcRow) => {
    const values = tableColumns.map(() => null);
    const explicitNullCols = new Set();

    for (let srcIdx = 0; srcIdx < colMapping.length; srcIdx += 1) {
      const targetIdx = colMapping[srcIdx];
      if (targetIdx < 0 || targetIdx >= tableColumns.length) continue;
      const col = tableColumns[targetIdx];
      if (col.editableInsert === false) continue;

      const raw = srcIdx < srcRow.length ? String(srcRow[srcIdx] ?? "") : "";
      const srcCol = col.sourceColumn || col.name;

      if (raw === "") {
        if (emptyAsNull || col.isAutoIncrement) {
          values[targetIdx] = null;
          explicitNullCols.delete(srcCol);
        } else {
          values[targetIdx] = "";
          explicitNullCols.delete(srcCol);
        }
      } else if (parseNullTokens && (raw === "NULL" || raw === "\\N")) {
        values[targetIdx] = null;
        explicitNullCols.add(srcCol);
      } else if (parseNullTokens && raw === "DEFAULT" && (col.hasDefault || col.isAutoIncrement)) {
        values[targetIdx] = null;
        explicitNullCols.delete(srcCol);
      } else {
        values[targetIdx] = raw;
        explicitNullCols.delete(srcCol);
      }
    }

    return { values, explicitNullCols };
  });
}

/**
 * 判定当前粘贴事件是否应被网格接管为「粘贴新增行」（严格避免误拦普通单元格文本/多行备注粘贴）
 * @param {{
 *   rawText: string,
 *   parsed: ReturnType<typeof parseClipboardTable>,
 *   inCellEditor: boolean,
 *   isMultilineEditor: boolean,
 *   inGrid: boolean,
 *   tableColumns: ReturnType<typeof normalizeTableColumns>,
 * }} params
 */
export function shouldInterceptPasteEvent({
  rawText = "",
  parsed,
  inCellEditor = false,
  isMultilineEditor = false,
  inGrid = false,
  tableColumns = [],
}) {
  if (!parsed || !parsed.rows || parsed.rows.length === 0) return false;
  const rowCount = parsed.rows.length;
  const maxCols = parsed.maxCols || 0;
  const delim = parsed.delimiter;
  const hasHtmlTable = Boolean(parsed.hasHtmlTable);

  if (inCellEditor) {
    if (rowCount >= 2) {
      if (!isMultilineEditor) {
        // 单行 <input> 无法承载换行符，多行剪贴板一定是批量行粘贴
        return true;
      }
      // 多行 <textarea> 单元格编辑器：仅当具备明显表格特征时才接管，普通多行段落放行
      if (delim === "\t" || hasHtmlTable) return true;
      if ((delim === "," || delim === ";") && maxCols >= 2) {
        const multiColRows = parsed.rows.filter((r) => r.length >= 2).length;
        return multiColRows >= 2;
      }
      return false;
    }
    // 单元格内单行粘贴：仅当来自 Excel/表格的 Tab 多列数据时接管；含逗号普通文本（如 "Beijing, China"）绝不误拦
    return rowCount === 1 && delim === "\t" && maxCols >= 2;
  }

  // 非单元格编辑态（焦点在网格或页面空白处）
  if (rowCount >= 2) return true;
  if (rowCount === 1) {
    if (delim === "\t" && maxCols >= 2) return true;
    if (hasHtmlTable && maxCols >= 2) return true;
    if ((delim === "," || delim === ";") && maxCols >= 2) {
      if (inGrid) return true;
      const insertableNonAutoCount = tableColumns.filter(
        (c) => c.editableInsert !== false && !c.isAutoIncrement
      ).length;
      return (
        maxCols === tableColumns.length ||
        (insertableNonAutoCount > 0 && maxCols === insertableNonAutoCount) ||
        String(rawText).includes('"')
      );
    }
  }
  return false;
}
