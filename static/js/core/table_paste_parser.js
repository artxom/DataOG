/**
 * Data.O.G 多行 / Excel 表名粘贴解析与匹配引擎 (table_paste_parser.js)
 *
 * 零 DOM 依赖纯函数模块，供 DatabaseTree、数据比对侧栏、智能助手表选单与外置插件共享。
 * 支持：
 * - Excel 单列表名、两列 schema\ttable、多列（自动跳过序号/中文备注列）
 * - schema.table、三段式 catalog.schema.table
 * - 反引号 / 双引号 / 方括号标识符（"dwd"."tbl"、`db`.`tbl`、[dbo].[tbl]）
 * - 逗号 / 分号 / 顿号 / 中文逗号分隔清单
 * - 自动过滤空行、-- / # / // 注释与常见 Excel 表头行，按大小写不敏感去重
 * - 忽略 Schema 感知匹配（精确识别 in_ignored_schema 与同名多模式 ambiguous）
 */

const EXACT_HEADER_KEYWORDS = new Set([
  "table_name",
  "tablename",
  "table",
  "tables",
  "tbl_name",
  "tbl",
  "object_name",
  "obj_name",
  "entity_name",
  "schema_table",
  "full_table_name",
  "qualified_name",
  "schema",
  "schema_name",
  "schemaname",
  "db_name",
  "database",
  "database_name",
  "owner",
  "表名",
  "英文表名",
  "物理表名",
  "表名称",
  "表英文名",
  "模型表名",
  "数据表",
  "数据表名",
  "对象名",
  "对象名称",
  "目标表",
  "源表",
  "来源表",
  "全表名",
  "库表名",
  "表标识",
  "模式",
  "模式名",
  "库名",
  "数据库",
  "数据库名",
]);

const AUX_HEADER_KEYWORDS = new Set([
  ...EXACT_HEADER_KEYWORDS,
  "no",
  "no.",
  "num",
  "index",
  "idx",
  "seq",
  "id",
  "#",
  "name",
  "type",
  "object_type",
  "comment",
  "table_comment",
  "desc",
  "description",
  "remark",
  "remarks",
  "note",
  "notes",
  "cn_name",
  "table_cn_name",
  "序号",
  "编号",
  "名称",
  "类型",
  "对象类型",
  "中文名",
  "中文表名",
  "表中文名",
  "表注释",
  "中文注释",
  "中文说明",
  "注释",
  "说明",
  "备注",
  "描述",
]);

const INLINE_SEP_RE = /[,，;；、]/;
const INLINE_SPLIT_RE = /[,，;；、]+/;
const PURE_INT_RE = /^\d+$/;
const CLEAN_SQL_IDENT_RE = /^[A-Za-z_][A-Za-z0-9_$#]*$/;
const HAS_CJK_RE = /[\u4e00-\u9fff]/;

function stripIdentifierQuotes(raw) {
  let s = String(raw ?? "").trim();
  if (!s) return "";
  // 剥离成对双引号、反引号、单引号或方括号
  while (s.length >= 2) {
    const first = s[0];
    const last = s[s.length - 1];
    if (
      (first === '"' && last === '"') ||
      (first === "`" && last === "`") ||
      (first === "'" && last === "'") ||
      (first === "[" && last === "]")
    ) {
      s = s.slice(1, -1).trim();
    } else {
      break;
    }
  }
  return s;
}

function stripInlineComment(line) {
  let inQuote = "";
  let inBracket = false;
  for (let i = 0; i < line.length; i += 1) {
    const ch = line[i];
    if (inQuote) {
      if (ch === inQuote) inQuote = "";
      continue;
    }
    if (inBracket) {
      if (ch === "]") inBracket = false;
      continue;
    }
    if (ch === '"' || ch === "`" || ch === "'") {
      inQuote = ch;
      continue;
    }
    if (ch === "[") {
      inBracket = true;
      continue;
    }
    if (ch === "-" && line[i + 1] === "-") {
      return line.slice(0, i).trim();
    }
    if (ch === "/" && line[i + 1] === "/") {
      return line.slice(0, i).trim();
    }
    if (ch === "#" && (i === 0 || /\s/.test(line[i - 1]))) {
      return line.slice(0, i).trim();
    }
  }
  return line.trim();
}

function splitQualifiedParts(token) {
  const parts = [];
  let buf = "";
  let inQuote = "";
  let inBracket = false;
  for (let i = 0; i < token.length; i += 1) {
    const ch = token[i];
    if (inQuote) {
      buf += ch;
      if (ch === inQuote) inQuote = "";
      continue;
    }
    if (inBracket) {
      buf += ch;
      if (ch === "]") inBracket = false;
      continue;
    }
    if (ch === '"' || ch === "`" || ch === "'") {
      inQuote = ch;
      buf += ch;
      continue;
    }
    if (ch === "[") {
      inBracket = true;
      buf += ch;
      continue;
    }
    if (ch === ".") {
      parts.push(stripIdentifierQuotes(buf));
      buf = "";
      continue;
    }
    buf += ch;
  }
  parts.push(stripIdentifierQuotes(buf));
  return parts.map((p) => p.trim()).filter(Boolean);
}

function isHeaderToken(token, strict = false) {
  const cleaned = stripIdentifierQuotes(token).trim().toLowerCase();
  if (!cleaned) return false;
  if (EXACT_HEADER_KEYWORDS.has(cleaned)) return true;
  if (!strict && AUX_HEADER_KEYWORDS.has(cleaned)) return true;
  return false;
}

function looksLikeSqlIdent(raw) {
  const cleaned = stripIdentifierQuotes(raw);
  if (!cleaned) return false;
  if (/\s/.test(cleaned) || HAS_CJK_RE.test(cleaned)) return false;
  return CLEAN_SQL_IDENT_RE.test(cleaned);
}

function parseSingleToken(rawToken) {
  const trimmed = String(rawToken ?? "")
    .trim()
    .replace(/[;；,，、]+$/, "")
    .trim();
  if (!trimmed) return null;
  const parts = splitQualifiedParts(trimmed);
  if (parts.length === 0) return null;
  if (parts.length === 1) {
    const table = parts[0];
    if (!table) return null;
    return {
      raw: trimmed,
      schema: "",
      table,
      normalized: table.toLowerCase(),
    };
  }
  // 支持 schema.table 及三段式 catalog.schema.table（取末尾两段）
  const schema = parts[parts.length - 2];
  const table = parts[parts.length - 1];
  if (!table) return null;
  return {
    raw: trimmed,
    schema,
    table,
    normalized: schema ? `${schema.toLowerCase()}.${table.toLowerCase()}` : table.toLowerCase(),
  };
}

/**
 * 判断粘贴文本是否为多表 / Excel 表格清单（单表搜索词返回 false，避免打断常规检索）
 * @param {string} rawText
 * @returns {boolean}
 */
export function isMultiTablePasteText(rawText) {
  if (typeof rawText !== "string") return false;
  const trimmed = rawText.trim();
  if (!trimmed) return false;

  // 1. 多行文本（已剥离首尾空白，故仅当存在真正多行时命中；Excel 复制单单元格自带尾部换行不会误触发）
  if (/[\r\n]/.test(trimmed)) {
    return true;
  }

  // 2. 制表符分隔（如 Excel 两列 schema\ttable 或表名+备注）
  if (trimmed.includes("\t")) {
    const cells = trimmed
      .split("\t")
      .map((c) => c.trim())
      .filter(Boolean);
    if (cells.length >= 2) return true;
  }

  // 3. 逗号 / 分号 / 顿号 / 中文逗号分隔且不少于 2 个非空项
  if (INLINE_SEP_RE.test(trimmed)) {
    const tokens = trimmed
      .split(INLINE_SPLIT_RE)
      .map((t) => stripIdentifierQuotes(t))
      .filter(Boolean);
    if (tokens.length >= 2) return true;
  }

  return false;
}

/**
 * 解析粘贴的表名清单（支持 Excel 单列/两列/多列、schema.table、引号包裹、逗号分号与自动跳表头）
 * @param {string} rawText
 * @returns {{ rawCount: number, entries: Array<{ raw: string, schema: string, table: string, normalized: string }>, skippedHeaders: string[] }}
 */
export function parseTablePasteList(rawText) {
  const entries = [];
  const skippedHeaders = [];
  const seen = new Set();
  let rawCount = 0;

  if (typeof rawText !== "string" || !rawText.trim()) {
    return { rawCount: 0, entries, skippedHeaders };
  }

  const lines = rawText.replace(/\r\n/g, "\n").replace(/\r/g, "\n").split("\n");
  let firstDataLineSeen = false;

  const pushEntry = (entry) => {
    if (!entry || !entry.table) return;
    rawCount += 1;
    if (seen.has(entry.normalized)) return;
    seen.add(entry.normalized);
    entries.push(entry);
  };

  for (const rawLine of lines) {
    const cleanedLine = stripInlineComment(rawLine);
    if (!cleanedLine) continue;

    const isFirstRow = !firstDataLineSeen;
    firstDataLineSeen = true;

    // 制表符行（Excel 多列复制）
    if (cleanedLine.includes("\t")) {
      const cells = cleanedLine
        .split("\t")
        .map((c) => c.trim())
        .filter((c) => c.length > 0);
      if (!cells.length) continue;

      // 首行表头识别：所有非空列均为表头词，或前两列命中核心表头词
      if (isFirstRow) {
        const allAuxHeaders = cells.every((c) => isHeaderToken(c, false));
        const hasExactHeader = cells.some((c) => isHeaderToken(c, true));
        if (allAuxHeaders && hasExactHeader) {
          skippedHeaders.push(cleanedLine);
          continue;
        }
      }

      // 剥离前导纯数字序号列（如 `1\tdwd\tt_orders`）
      let effectiveCells = cells;
      if (effectiveCells.length >= 2 && PURE_INT_RE.test(stripIdentifierQuotes(effectiveCells[0]))) {
        effectiveCells = effectiveCells.slice(1);
      }

      if (effectiveCells.length === 1) {
        const single = effectiveCells[0];
        if (isFirstRow && isHeaderToken(single, true)) {
          skippedHeaders.push(single);
          continue;
        }
        pushEntry(parseSingleToken(single));
        continue;
      }

      const c0 = effectiveCells[0];
      const c1 = effectiveCells[1];
      const c0Parts = splitQualifiedParts(c0);

      // 首列已是 schema.table 时，其余列视作备注/附加列
      if (c0Parts.length >= 2) {
        pushEntry(parseSingleToken(c0));
        continue;
      }

      // 若次列含空白或中文而首列是规范 SQL 标识符，则视作「表名 + 中文备注」
      const c1Clean = stripIdentifierQuotes(c1);
      if (looksLikeSqlIdent(c0) && (/\s/.test(c1Clean) || HAS_CJK_RE.test(c1Clean))) {
        pushEntry(parseSingleToken(c0));
        continue;
      }

      // 标准两列 schema\ttable
      const schema = stripIdentifierQuotes(c0);
      const table = stripIdentifierQuotes(c1);
      if (schema && table) {
        pushEntry({
          raw: `${schema}.${table}`,
          schema,
          table,
          normalized: `${schema.toLowerCase()}.${table.toLowerCase()}`,
        });
      } else if (schema || table) {
        pushEntry(parseSingleToken(schema || table));
      }
      continue;
    }

    // 非 TSV 行：支持单行内逗号/分号/顿号分隔
    const tokens = INLINE_SEP_RE.test(cleanedLine)
      ? cleanedLine
          .split(INLINE_SPLIT_RE)
          .map((t) => t.trim())
          .filter(Boolean)
      : [cleanedLine];

    for (let idx = 0; idx < tokens.length; idx += 1) {
      const tok = tokens[idx];
      if (isFirstRow && idx === 0 && isHeaderToken(tok, true)) {
        skippedHeaders.push(tok);
        continue;
      }
      const parsed = parseSingleToken(tok);
      if (parsed) {
        pushEntry(parsed);
      }
    }
  }

  return { rawCount, entries, skippedHeaders };
}

function defaultExtractRecords(item, { getSchema, getTable, getKey } = {}) {
  if (!item || typeof item !== "object") return [];

  if (typeof getSchema === "function" || typeof getTable === "function") {
    const schema = String(
      typeof getSchema === "function"
        ? getSchema(item) ?? ""
        : item.schema_name ?? item.schema ?? item.table_schema ?? ""
    ).trim();
    const table = String(
      typeof getTable === "function"
        ? getTable(item) ?? ""
        : item.table_name ?? item.name ?? item.table ?? ""
    ).trim();
    if (!table) return [];
    const key =
      typeof getKey === "function"
        ? String(getKey(item, schema, table) ?? "")
        : String(item.key || (schema ? `${schema}.${table}` : table));
    return [{ schema, table, key: key || (schema ? `${schema}.${table}` : table), item }];
  }

  // 兼容数据比对表对对象 { key, src_schema, src_table, tgt_schema, tgt_table }
  const hasPairFields =
    "src_table" in item ||
    "tgt_table" in item ||
    "source_table" in item ||
    "target_table" in item;
  if (hasPairFields) {
    const out = [];
    const baseKey =
      typeof getKey === "function"
        ? String(getKey(item, "", "") ?? "")
        : String(item.key || item.table_key || "");
    const srcSchema = String(item.src_schema ?? item.source_schema ?? "").trim();
    const srcTable = String(item.src_table ?? item.source_table ?? "").trim();
    const tgtSchema = String(item.tgt_schema ?? item.target_schema ?? "").trim();
    const tgtTable = String(item.tgt_table ?? item.target_table ?? "").trim();
    if (srcTable) {
      out.push({
        schema: srcSchema,
        table: srcTable,
        key: baseKey || (srcSchema ? `${srcSchema}.${srcTable}` : srcTable),
        item,
      });
    }
    if (tgtTable) {
      const sameAsSrc =
        srcTable &&
        srcSchema.toLowerCase() === tgtSchema.toLowerCase() &&
        srcTable.toLowerCase() === tgtTable.toLowerCase();
      if (!sameAsSrc) {
        out.push({
          schema: tgtSchema,
          table: tgtTable,
          key: baseKey || (tgtSchema ? `${tgtSchema}.${tgtTable}` : tgtTable),
          item,
        });
      }
    }
    return out;
  }

  // 标准目录树对象 { schema_name, table_name } 或 { schema, name }
  const schema = String(item.schema_name ?? item.schema ?? item.table_schema ?? "").trim();
  const table = String(item.table_name ?? item.name ?? item.table ?? "").trim();
  if (!table) return [];
  const key =
    typeof getKey === "function"
      ? String(getKey(item, schema, table) ?? "")
      : String(item.key || (schema ? `${schema}.${table}` : table));
  return [{ schema, table, key: key || (schema ? `${schema}.${table}` : table), item }];
}

function normalizeEntryInput(entry) {
  if (!entry) return null;
  if (typeof entry === "string") {
    return parseSingleToken(entry);
  }
  const schema = String(entry.schema || "").trim();
  const table = String(entry.table || "").trim();
  if (!table) return null;
  return {
    raw: String(entry.raw || (schema ? `${schema}.${table}` : table)),
    schema,
    table,
    normalized: String(
      entry.normalized || (schema ? `${schema.toLowerCase()}.${table.toLowerCase()}` : table.toLowerCase())
    ),
  };
}

/**
 * 将解析后的粘贴清单与全量候选表集合进行精确匹配
 * @param {Array} entries
 * @param {Array} allTables
 * @param {object} [options]
 * @returns {{ matched: Array, unmatched: Array, ambiguous: Array }}
 */
export function matchPastedTables(entries, allTables, options = {}) {
  const {
    ignoredSchemas = [],
    getSchema = null,
    getTable = null,
    getKey = null,
    extractors = null,
  } = options || {};

  const ignoredSet = new Set();
  const ignoredOriginalByLow = new Map();
  for (const s of ignoredSchemas || []) {
    const clean = String(s || "").trim();
    const low = clean.toLowerCase();
    if (low) {
      ignoredSet.add(low);
      if (!ignoredOriginalByLow.has(low)) ignoredOriginalByLow.set(low, clean);
    }
  }

  const extractorOpts =
    extractors && typeof extractors === "object" && !Array.isArray(extractors)
      ? {
          getSchema: getSchema || extractors.getSchema,
          getTable: getTable || extractors.getTable,
          getKey: getKey || extractors.getKey,
        }
      : { getSchema, getTable, getKey };

  const customExtractorFns = Array.isArray(extractors)
    ? extractors.filter((fn) => typeof fn === "function")
    : null;

  const byFull = new Map();
  const byTable = new Map();
  const ignoredByFull = new Map();
  const ignoredByTable = new Map();

  const indexPush = (map, key, rec) => {
    let arr = map.get(key);
    if (!arr) {
      arr = [];
      map.set(key, arr);
    }
    arr.push(rec);
  };

  for (const item of allTables || []) {
    let recs = [];
    if (customExtractorFns && customExtractorFns.length > 0) {
      for (const fn of customExtractorFns) {
        const res = fn(item);
        if (!res) continue;
        const list = Array.isArray(res) ? res : [res];
        for (const r of list) {
          if (!r || !r.table) continue;
          const s = String(r.schema || "").trim();
          const t = String(r.table || "").trim();
          const k = String(r.key || (s ? `${s}.${t}` : t));
          recs.push({ schema: s, table: t, key: k, item });
        }
      }
    } else {
      recs = defaultExtractRecords(item, extractorOpts);
    }

    for (const rec of recs) {
      const sLow = rec.schema.toLowerCase();
      const tLow = rec.table.toLowerCase();
      if (!tLow) continue;
      const isIgnored = Boolean(sLow && ignoredSet.has(sLow));
      if (isIgnored) {
        indexPush(ignoredByFull, `${sLow}.${tLow}`, rec);
        indexPush(ignoredByTable, tLow, rec);
      } else {
        if (sLow) indexPush(byFull, `${sLow}.${tLow}`, rec);
        indexPush(byTable, tLow, rec);
      }
    }
  }

  const matched = [];
  const matchedKeySeen = new Set();
  const unmatched = [];
  const ambiguous = [];

  const dedupeRecordsByKey = (recs) => {
    const out = [];
    const localSeen = new Set();
    for (const r of recs || []) {
      const kLow = String(r.key || "").toLowerCase();
      if (localSeen.has(kLow)) continue;
      localSeen.add(kLow);
      out.push(r);
    }
    return out;
  };

  const pushMatched = (rec, entry, extra = {}) => {
    const kLow = String(rec.key || "").toLowerCase();
    if (matchedKeySeen.has(kLow)) return;
    matchedKeySeen.add(kLow);
    matched.push({
      schema: rec.schema,
      table: rec.table,
      key: rec.key,
      entry,
      item: rec.item,
      ...extra,
    });
  };

  for (const rawEntry of entries || []) {
    const entry = normalizeEntryInput(rawEntry);
    if (!entry) continue;

    const sLow = entry.schema.toLowerCase();
    const tLow = entry.table.toLowerCase();

    if (sLow) {
      if (ignoredSet.has(sLow)) {
        unmatched.push({
          raw: entry.raw,
          schema: entry.schema,
          table: entry.table,
          reason: "in_ignored_schema",
          ignoredSchema: ignoredOriginalByLow.get(sLow) || entry.schema,
        });
        continue;
      }

      const fullHits = dedupeRecordsByKey(byFull.get(`${sLow}.${tLow}`));
      if (fullHits.length > 0) {
        for (const rec of fullHits) {
          pushMatched(rec, entry);
        }
        continue;
      }

      const ignoredFullHits = dedupeRecordsByKey(ignoredByFull.get(`${sLow}.${tLow}`));
      if (ignoredFullHits.length > 0) {
        unmatched.push({
          raw: entry.raw,
          schema: entry.schema,
          table: entry.table,
          reason: "in_ignored_schema",
          ignoredSchema: ignoredFullHits[0].schema,
        });
        continue;
      }

      unmatched.push({
        raw: entry.raw,
        schema: entry.schema,
        table: entry.table,
        reason: "not_found",
      });
      continue;
    }

    // 仅指定表名（无 Schema）
    const tableHits = dedupeRecordsByKey(byTable.get(tLow));
    if (tableHits.length === 1) {
      pushMatched(tableHits[0], entry);
      continue;
    }
    if (tableHits.length > 1) {
      ambiguous.push({
        raw: entry.raw,
        table: entry.table,
        matches: tableHits.map((r) => ({
          schema: r.schema,
          table: r.table,
          key: r.key,
        })),
      });
      for (const rec of tableHits) {
        pushMatched(rec, entry, { ambiguous: true });
      }
      continue;
    }

    const ignoredHits = dedupeRecordsByKey(ignoredByTable.get(tLow));
    if (ignoredHits.length > 0) {
      unmatched.push({
        raw: entry.raw,
        schema: "",
        table: entry.table,
        reason: "in_ignored_schema",
        ignoredSchema: ignoredHits[0].schema,
      });
      continue;
    }

    unmatched.push({
      raw: entry.raw,
      schema: "",
      table: entry.table,
      reason: "not_found",
    });
  }

  return { matched, unmatched, ambiguous };
}
