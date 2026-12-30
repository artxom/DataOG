/**
 * Apple HIG 目标写入策略视觉中枢与精简性能栏 (views/strategy_card.js)
 * - renderStrategyHeroCard: Step 2 视觉焦点卡片（5 策略切换 + 实时浅/深色自适应动画 WebP 舞台 + 渐进式可视化筛选/删除规则/业务合并键配置）
 * - renderCompactPerfBar: 全局统一单行精简性能档位条（温和 | 均衡 | 极速 + 参数摘要 + 高级调优 Sheet 入口）
 * 100% 零 innerHTML，纯 /js/core/dom.js 安全构造。
 */

import { clearEl, el } from "/js/core/dom.js";
import { Toast } from "/js/ui/toast.js";
import { stripCsvPrefix } from "./csv_components.js";
import { openAdvancedSheet, openDdlPreviewSheet } from "./sheets.js";

const DEFAULT_WRITE_MODES = [
  { id: "append", label: "追加写入", summary: "保留目标原有行，仅追加本次抽取数据" },
  { id: "truncate", label: "清表重灌", summary: "保留表结构并清空数据后重新写入" },
  { id: "delete_insert", label: "按条件先删后写", summary: "先按目标条件删除旧切片，再写入新数据" },
  { id: "recreate", label: "删表重建", summary: "删除并重建目标表结构后写入数据" },
  { id: "upsert", label: "主键合并", summary: "按业务合并键更新命中行、插入新增行" },
];

const STRATEGY_SUMMARY_FALLBACK = Object.fromEntries(DEFAULT_WRITE_MODES.map((m) => [m.id, m.summary]));

const PRESET_SHORT_LABELS = {
  gentle: "温和",
  balanced: "均衡",
  turbo: "极速",
};

const OPERATORS = ["=", ">=", "<=", ">", "<", "BETWEEN", "IN", "IS NOT NULL"];

const DATE_COL_EXACT = new Set([
  "dw_snsh_dt",
  "biz_date",
  "biz_dt",
  "etl_dt",
  "etl_date",
  "data_date",
  "data_dt",
  "stat_date",
  "stat_dt",
  "tx_date",
  "tx_dt",
  "acct_date",
  "acct_dt",
  "dt",
  "pt",
  "ds",
  "create_time",
  "update_time",
  "created_at",
  "updated_at",
]);

const DATE_COL_REGEX =
  /^(.*_)?(snsh_dt|biz_dt|biz_date|etl_dt|etl_date|data_dt|data_date|stat_dt|stat_date|tx_dt|tx_date|acct_dt|acct_date|busi_dt|busi_date|part_dt|load_dt|batch_dt|dt|pt|create_time|update_time|created_at|updated_at)$/i;

// ---------------------------------------------------------------------------
// 1. 浅/深色主题自动探测与动画 WebP 实时同步（无内存泄漏）
// ---------------------------------------------------------------------------
const _themeImgs = new Set();
let _themeWatcherReady = false;

export function detectColorTheme() {
  if (typeof document !== "undefined") {
    const meta = document.querySelector('meta[name="color-scheme"]');
    const content = String(meta?.getAttribute("content") || "")
      .trim()
      .toLowerCase();
    if (content === "dark") return "dark";
    if (content === "light") return "light";
    const docTheme = String(document.documentElement?.dataset?.theme || document.body?.dataset?.theme || "")
      .trim()
      .toLowerCase();
    if (docTheme === "dark") return "dark";
    if (docTheme === "light") return "light";
    if (document.documentElement?.classList?.contains("dark") || document.body?.classList?.contains("dark")) {
      return "dark";
    }
  }
  if (typeof window !== "undefined" && typeof window.matchMedia === "function") {
    if (window.matchMedia("(prefers-color-scheme: dark)").matches) return "dark";
  }
  return "light";
}

function _strategyWebpUrl(mode, theme) {
  const safeMode = STRATEGY_SUMMARY_FALLBACK[mode] ? mode : "append";
  const safeTheme = theme === "dark" ? "dark" : "light";
  return `/plugins/data_migrator/assets/strategies/${safeMode}_${safeTheme}.webp`;
}

function _syncAllThemeImgs() {
  const theme = detectColorTheme();
  for (const entry of Array.from(_themeImgs)) {
    if (!entry.img || !entry.img.isConnected) {
      _themeImgs.delete(entry);
      continue;
    }
    const nextSrc = _strategyWebpUrl(entry.mode, theme);
    if (entry.img.getAttribute("src") !== nextSrc) {
      entry.img.setAttribute("src", nextSrc);
    }
  }
}

function _ensureThemeWatcher() {
  if (_themeWatcherReady || typeof window === "undefined") return;
  _themeWatcherReady = true;
  if (typeof window.matchMedia === "function") {
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    if (typeof mq.addEventListener === "function") {
      mq.addEventListener("change", _syncAllThemeImgs);
    } else if (typeof mq.addListener === "function") {
      mq.addListener(_syncAllThemeImgs);
    }
  }
  if (typeof MutationObserver === "function" && typeof document !== "undefined") {
    const obs = new MutationObserver(_syncAllThemeImgs);
    const meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) obs.observe(meta, { attributes: true, attributeFilter: ["content"] });
    if (document.documentElement) {
      obs.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme", "class"] });
    }
    if (document.body) {
      obs.observe(document.body, { attributes: true, attributeFilter: ["data-theme", "class"] });
    }
  }
}

// ---------------------------------------------------------------------------
// 2. 日期快捷、列类型分析、SQL 规则生成与安全反解析
// ---------------------------------------------------------------------------
function formatLocalDate(offsetDays = 0, dashed = false) {
  const d = new Date();
  if (offsetDays) d.setDate(d.getDate() + offsetDays);
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return dashed ? `${y}-${m}-${day}` : `${y}${m}${day}`;
}

function isNumericDataType(typeStr) {
  const t = String(typeStr || "")
    .trim()
    .toLowerCase();
  if (!t || /char|text|str|clob|date|time|uuid|json/.test(t)) return false;
  return /^(tinyint|smallint|mediumint|int|integer|bigint|int2|int4|int8|float|double|real|decimal|numeric|number|dec|fixed|money|serial|bigserial|unsigned)\b/.test(
    t
  );
}

function isNativeDateType(typeStr) {
  const t = String(typeStr || "")
    .trim()
    .toLowerCase();
  return /^(date|datetime|timestamp|timestamptz|smalldatetime)\b/.test(t);
}

function isRecommendedDateCol(colName, dataType, partKeySet) {
  const low = String(colName || "")
    .trim()
    .toLowerCase();
  if (!low) return false;
  if (partKeySet && partKeySet.has(low)) return true;
  if (DATE_COL_EXACT.has(low)) return true;
  if (DATE_COL_REGEX.test(low)) return true;
  if (isNativeDateType(dataType)) return true;
  return false;
}

function formatSqlLiteral(rawVal, colMeta) {
  const v = String(rawVal ?? "").trim();
  if (!v) return "";
  if (v.length >= 2 && v.startsWith("'") && v.endsWith("'")) {
    return v;
  }
  const numeric = Boolean(colMeta?.isNumeric);
  if (numeric) {
    if (/^-?\d+(\.\d+)?$/.test(v) || /^\$\{[A-Za-z0-9_]+\}$/.test(v)) {
      return v;
    }
  }
  return `'${v.replace(/'/g, "''")}'`;
}

function stripOuterQuotes(token) {
  const s = String(token || "").trim();
  if (s.length >= 2 && s.startsWith("'") && s.endsWith("'")) {
    return s.slice(1, -1).replace(/''/g, "'");
  }
  return s;
}

function buildSqlFromRules(rules, colMapByLower) {
  const parts = [];
  for (const r of rules || []) {
    const col = String(r.col || "").trim();
    const op = String(r.op || "=").toUpperCase();
    if (!col) continue;
    const meta = colMapByLower.get(col.toLowerCase()) || null;
    if (op === "IS NOT NULL") {
      parts.push(`${col} IS NOT NULL`);
      continue;
    }
    if (op === "BETWEEN") {
      const a = formatSqlLiteral(r.val, meta);
      const b = formatSqlLiteral(r.val2, meta);
      if (a && b) parts.push(`${col} BETWEEN ${a} AND ${b}`);
      continue;
    }
    if (op === "IN") {
      const rawItems = String(r.val || "")
        .split(/[,，]/)
        .map((s) => s.trim())
        .filter(Boolean);
      if (!rawItems.length) continue;
      const formatted = rawItems.map((it) => formatSqlLiteral(it, meta));
      parts.push(`${col} IN (${formatted.join(", ")})`);
      continue;
    }
    const lit = formatSqlLiteral(r.val, meta);
    if (lit) {
      parts.push(`${col} ${op} ${lit}`);
    }
  }
  return parts.join(" AND ");
}

function splitTopLevelAndClauses(sql) {
  const clauses = [];
  let inQuote = false;
  let parenDepth = 0;
  let betweenPending = false;
  let start = 0;
  const s = String(sql || "");
  const len = s.length;

  for (let i = 0; i < len; i += 1) {
    const ch = s[i];
    if (ch === "'") {
      if (inQuote && s[i + 1] === "'") {
        i += 1;
        continue;
      }
      inQuote = !inQuote;
      continue;
    }
    if (inQuote) continue;
    if (ch === "(") {
      parenDepth += 1;
      continue;
    }
    if (ch === ")") {
      parenDepth = Math.max(0, parenDepth - 1);
      continue;
    }
    if (parenDepth !== 0) continue;

    // 检查关键词边界
    const prevOk = i === 0 || !/[A-Za-z0-9_$]/.test(s[i - 1]);
    if (!prevOk) continue;

    const rest = s.slice(i);
    if (/^BETWEEN(?![A-Za-z0-9_$])/i.test(rest)) {
      betweenPending = true;
      i += 6;
      continue;
    }
    if (/^OR(?![A-Za-z0-9_$])/i.test(rest)) {
      return null; // 顶层 OR 无法用纯 AND 规则表示，自动落入 SQL 模式
    }
    if (/^AND(?![A-Za-z0-9_$])/i.test(rest)) {
      if (betweenPending) {
        betweenPending = false;
        i += 2;
        continue;
      }
      clauses.push(s.slice(start, i).trim());
      i += 2;
      start = i + 1;
    }
  }
  if (inQuote || parenDepth !== 0) return null;
  const tail = s.slice(start).trim();
  if (tail) clauses.push(tail);
  return clauses;
}

function parseSimpleWhereToRules(sql, validColByLower) {
  const clean = String(sql || "").trim();
  if (!clean) return { parseable: true, rules: [] };
  if (/;|(\bSELECT\b|\bEXISTS\b|\bCASE\b|\bLIKE\b)/i.test(clean)) {
    return { parseable: false, rules: [] };
  }
  const clauses = splitTopLevelAndClauses(clean);
  if (!clauses || !clauses.length) return { parseable: false, rules: [] };

  const parsed = [];
  for (const clause of clauses) {
    const cleanIdent = (raw) => String(raw || "").trim().replace(/^["`]|["`]$/g, "");
    const resolveCol = (raw) => {
      const id = cleanIdent(raw);
      if (!validColByLower || validColByLower.size === 0) return id;
      const hit = validColByLower.get(id.toLowerCase());
      return hit ? hit.name : null;
    };

    let m = clause.match(/^([A-Za-z_"`][A-Za-z0-9_$"`]*)\s+IS\s+NOT\s+NULL$/i);
    if (m) {
      const col = resolveCol(m[1]);
      if (!col) return { parseable: false, rules: [] };
      parsed.push({ col, op: "IS NOT NULL", val: "", val2: "" });
      continue;
    }

    m = clause.match(
      /^([A-Za-z_"`][A-Za-z0-9_$"`]*)\s+BETWEEN\s+('(?:''|[^'])*'|-?\d+(?:\.\d+)?|\$\{[A-Za-z0-9_]+\})\s+AND\s+('(?:''|[^'])*'|-?\d+(?:\.\d+)?|\$\{[A-Za-z0-9_]+\})$/i
    );
    if (m) {
      const col = resolveCol(m[1]);
      if (!col) return { parseable: false, rules: [] };
      parsed.push({
        col,
        op: "BETWEEN",
        val: stripOuterQuotes(m[2]),
        val2: stripOuterQuotes(m[3]),
      });
      continue;
    }

    m = clause.match(/^([A-Za-z_"`][A-Za-z0-9_$"`]*)\s+IN\s*\(([^()]+)\)$/i);
    if (m) {
      const col = resolveCol(m[1]);
      if (!col) return { parseable: false, rules: [] };
      const items = [];
      const raw = m[2];
      let cur = "";
      let inQ = false;
      for (let i = 0; i < raw.length; i += 1) {
        const ch = raw[i];
        if (ch === "'") {
          if (inQ && raw[i + 1] === "'") {
            cur += "''";
            i += 1;
            continue;
          }
          inQ = !inQ;
          cur += ch;
        } else if (ch === "," && !inQ) {
          if (cur.trim()) items.push(stripOuterQuotes(cur));
          cur = "";
        } else {
          cur += ch;
        }
      }
      if (cur.trim()) items.push(stripOuterQuotes(cur));
      if (!items.length) return { parseable: false, rules: [] };
      parsed.push({ col, op: "IN", val: items.join(", "), val2: "" });
      continue;
    }

    m = clause.match(
      /^([A-Za-z_"`][A-Za-z0-9_$"`]*)\s*(=|>=|<=|>|<)\s*('(?:''|[^'])*'|-?\d+(?:\.\d+)?|\$\{[A-Za-z0-9_]+\})$/
    );
    if (m) {
      const col = resolveCol(m[1]);
      if (!col) return { parseable: false, rules: [] };
      parsed.push({
        col,
        op: m[2],
        val: stripOuterQuotes(m[3]),
        val2: "",
      });
      continue;
    }

    return { parseable: false, rules: [] };
  }
  return { parseable: true, rules: parsed };
}

/**
 * 在前端即时按 column_mappings 将源端 WHERE 中的列名翻译为目标列名（与后端 translate_filter_columns 对齐）
 */
export function translateWhereForTable(whereSql, tablePlan) {
  const raw = String(whereSql || "").trim();
  if (!raw || !tablePlan) return raw;
  const srcToTgt = new Map();
  for (const m of tablePlan.column_mappings || []) {
    if (m.keep === false) continue;
    const sc = String(m.source_column || "").trim();
    const tc = String(m.target_column || "").trim();
    if (sc && tc && sc.toLowerCase() !== tc.toLowerCase()) {
      srcToTgt.set(sc.toLowerCase(), tc);
    }
  }
  if (!srcToTgt.size) return raw;

  let out = "";
  let i = 0;
  const len = raw.length;
  while (i < len) {
    const ch = raw[i];
    if (ch === "'") {
      let j = i + 1;
      while (j < len) {
        if (raw[j] === "'") {
          if (raw[j + 1] === "'") {
            j += 2;
            continue;
          }
          j += 1;
          break;
        }
        j += 1;
      }
      out += raw.slice(i, j);
      i = j;
      continue;
    }
    if (/[A-Za-z_]/.test(ch)) {
      let j = i + 1;
      while (j < len && /[A-Za-z0-9_$]/.test(raw[j])) j += 1;
      const ident = raw.slice(i, j);
      const prevCh = i > 0 ? raw[i - 1] : "";
      const nextCh = j < len ? raw[j] : "";
      if (prevCh !== "{" && nextCh !== "(" && srcToTgt.has(ident.toLowerCase())) {
        out += srcToTgt.get(ident.toLowerCase());
      } else {
        out += ident;
      }
      i = j;
      continue;
    }
    out += ch;
    i += 1;
  }
  return out;
}

// ---------------------------------------------------------------------------
// 3. 共享状态访问器（WizardView 与 StrategyHeroCard 同一真相来源）
// ---------------------------------------------------------------------------
function ensureStrategyUiState(wiz) {
  if (!wiz._strategyUi) {
    wiz._strategyUi = {
      scopeKey: "__batch__",
      ruleModes: new Map(), // `${scope}:${kind}` -> "visual" | "sql"
      ruleDrafts: new Map(), // `${scope}:${kind}` -> Array<{ col, op, val, val2 }>
      ruleExpanded: new Set(), // `${scope}:src`
      delFollowSource: new Map(), // table_key | "__batch__" -> boolean
      batchSqlDrafts: new Map(), // "src" | "del" -> string
      batchKeyDraft: [], // string[]
      keySearch: new Map(), // scope -> string
      keyPickerOpen: new Map(), // scope -> boolean
      refreshTimer: null,
    };
  }
  return wiz._strategyUi;
}

export function resetStrategyUiState(wiz) {
  if (!wiz) return;
  if (wiz._strategyUi?.refreshTimer) {
    clearTimeout(wiz._strategyUi.refreshTimer);
  }
  wiz._strategyUi = null;
}

export function clearTableStrategyDraft(wiz, tableKey) {
  const ui = wiz?._strategyUi;
  if (!ui || !tableKey) return;
  ui.ruleModes.delete(`${tableKey}:src`);
  ui.ruleModes.delete(`${tableKey}:del`);
  ui.ruleDrafts.delete(`${tableKey}:src`);
  ui.ruleDrafts.delete(`${tableKey}:del`);
  ui.delFollowSource.delete(tableKey);
}

function scheduleSilentPreflight(wiz, delayMs = 360) {
  const ui = ensureStrategyUiState(wiz);
  if (ui.refreshTimer) clearTimeout(ui.refreshTimer);
  ui.refreshTimer = setTimeout(() => {
    ui.refreshTimer = null;
    if (wiz.step === 2) {
      wiz.runPreflightAndProceed({ silentRefresh: true });
    }
  }, delayMs);
}

export function getEffectiveTableWhere(wiz, t) {
  const ov = wiz.tableOverrides.get(t.table_key);
  if (ov && ov.where_sql !== undefined) return String(ov.where_sql || "").trim();
  return String(t.where_sql || "").trim();
}

export function getEffectiveTableDeleteWhere(wiz, t, { jobMode = "db2db" } = {}) {
  const ov = wiz.tableOverrides.get(t.table_key);
  const ui = ensureStrategyUiState(wiz);
  const follow = jobMode !== "csv_import" && ui.delFollowSource.get(t.table_key) !== false;
  const explicit =
    ov && (ov.delete_where_sql !== undefined || ov.tgt_where_sql !== undefined)
      ? String(ov.delete_where_sql ?? ov.tgt_where_sql ?? "").trim()
      : "";
  if (explicit) return explicit;
  if (follow) {
    const srcW = getEffectiveTableWhere(wiz, t);
    if (srcW) return translateWhereForTable(srcW, t);
    // 如果用户明确清空了源条件，不再回落旧的 pf 缓存
    if (ov && ov.where_sql !== undefined) return "";
  }
  if (ov && (ov.delete_where_sql !== undefined || ov.tgt_where_sql !== undefined)) {
    return "";
  }
  return String(t.delete_where_sql || t.tgt_where_sql || "").trim();
}

export function getEffectiveTableKeys(wiz, t) {
  const ov = wiz.tableOverrides.get(t.table_key);
  if (ov && Array.isArray(ov.key_columns)) return ov.key_columns.filter(Boolean);
  return Array.isArray(t.key_columns) ? t.key_columns.filter(Boolean) : [];
}

function getEffectiveConflictMode(wiz, t) {
  const ov = wiz.tableOverrides.get(t.table_key);
  return String(ov?.upsert_conflict_mode || wiz.advanced?.upsert_conflict_mode || t.upsert_conflict_mode || "update")
    .trim()
    .toLowerCase() === "skip"
    ? "skip"
    : "update";
}

function getEffectiveAutoCreate(wiz, t) {
  const ov = wiz.tableOverrides.get(t.table_key);
  if (ov && ov.auto_create_target !== undefined) return Boolean(ov.auto_create_target);
  if (t.target_exists) return true;
  return t.auto_create_target !== false;
}

function getSourceColumnsForTable(t) {
  const partSet = new Set(
    [...(t.src_partition_keys || []), ...(t.target_partition_keys || [])].map((k) => String(k || "").toLowerCase())
  );
  const cols = [];
  const seen = new Set();
  for (const m of t.column_mappings || []) {
    const name = String(m.source_column || "").trim();
    if (!name || seen.has(name.toLowerCase())) continue;
    seen.add(name.toLowerCase());
    const dt = String(m.source_type || "");
    cols.push({
      name,
      data_type: dt,
      isNumeric: isNumericDataType(dt),
      isNativeDate: isNativeDateType(dt),
      isPartition: partSet.has(name.toLowerCase()),
      isRecommended: isRecommendedDateCol(name, dt, partSet),
    });
  }
  return sortColumnsWithRecommended(cols);
}

function getTargetColumnsForTable(t, { includeUnmappedTarget = false } = {}) {
  const partSet = new Set((t.target_partition_keys || []).map((k) => String(k || "").toLowerCase()));
  const pkSet = new Set((t.target_primary_keys || []).map((k) => String(k || "").toLowerCase()));
  const ukSet = new Set();
  for (const uk of t.target_unique_keys || []) {
    if (Array.isArray(uk)) {
      for (const c of uk) ukSet.add(String(c || "").toLowerCase());
    }
  }
  const tgtMetaByLower = new Map(
    (t.target_columns || []).map((tc) => [String(tc.column_name || "").toLowerCase(), tc])
  );

  const cols = [];
  const seen = new Set();
  const pushCol = (name, fallbackType) => {
    const clean = String(name || "").trim();
    if (!clean || seen.has(clean.toLowerCase())) return;
    seen.add(clean.toLowerCase());
    const meta = tgtMetaByLower.get(clean.toLowerCase());
    const dt = String(meta?.data_type || fallbackType || "");
    const low = clean.toLowerCase();
    cols.push({
      name: meta?.column_name || clean,
      data_type: dt,
      isNumeric: isNumericDataType(dt),
      isNativeDate: isNativeDateType(dt),
      isPk: pkSet.has(low),
      isUk: ukSet.has(low),
      isPartition: partSet.has(low),
      isRecommended: isRecommendedDateCol(clean, dt, partSet),
    });
  };

  for (const m of t.column_mappings || []) {
    if (m.keep === false) continue;
    const tc = String(m.target_column || "").trim();
    if (tc) pushCol(tc, m.target_type || m.source_type);
  }
  for (const d of t.derived_columns || []) {
    if (d.keep === false) continue;
    const tc = String(d.target_column || "").trim();
    if (tc) pushCol(tc, d.target_type);
  }
  if (includeUnmappedTarget && Array.isArray(t.target_columns)) {
    for (const tc of t.target_columns) {
      pushCol(tc.column_name, tc.data_type);
    }
  }
  return sortColumnsWithRecommended(cols);
}

function sortColumnsWithRecommended(cols) {
  return [...cols].sort((a, b) => {
    const aRec = a.isRecommended ? 1 : 0;
    const bRec = b.isRecommended ? 1 : 0;
    if (aRec !== bRec) return bRec - aRec;
    if (a.isPartition !== b.isPartition) return a.isPartition ? -1 : 1;
    return 0; // 保持表原列序
  });
}

function buildCommonColumns(tables, getterFn) {
  const agg = new Map(); // lower -> { name, data_type, count, tableKeys, isNumeric, isNativeDate, isRecommended, isPk }
  for (const t of tables) {
    const cols = getterFn(t);
    for (const c of cols) {
      const low = c.name.toLowerCase();
      let entry = agg.get(low);
      if (!entry) {
        entry = {
          name: c.name,
          data_type: c.data_type,
          count: 0,
          tableKeys: new Set(),
          isNumeric: c.isNumeric,
          isNativeDate: c.isNativeDate,
          isRecommended: c.isRecommended,
          isPartition: c.isPartition,
          isPk: Boolean(c.isPk),
        };
        agg.set(low, entry);
      }
      if (!entry.tableKeys.has(t.table_key)) {
        entry.tableKeys.add(t.table_key);
        entry.count += 1;
      }
      if (c.isRecommended) entry.isRecommended = true;
      if (c.isPartition) entry.isPartition = true;
      if (c.isPk) entry.isPk = true;
    }
  }
  return Array.from(agg.values()).sort((a, b) => {
    if (a.isRecommended !== b.isRecommended) return a.isRecommended ? -1 : 1;
    if (a.count !== b.count) return b.count - a.count;
    return a.name.localeCompare(b.name);
  });
}

function matchesPhysicalConstraint(keys, tablePlan) {
  const clean = (keys || []).map((k) => String(k || "").trim().toLowerCase()).filter(Boolean);
  if (!clean.length) return false;
  const keySet = new Set(clean);
  const sameSet = (arr) => {
    const s = new Set((arr || []).map((x) => String(x || "").trim().toLowerCase()).filter(Boolean));
    if (!s.size || s.size !== keySet.size) return false;
    for (const v of keySet) if (!s.has(v)) return false;
    return true;
  };
  if (tablePlan.target_exists) {
    if (sameSet(tablePlan.target_primary_keys)) return true;
    for (const uk of tablePlan.target_unique_keys || []) {
      if (Array.isArray(uk) && sameSet(uk)) return true;
    }
    return false;
  }
  // 新建表：若开启自动建表且当前键与预检主键一致则遵循物理主键
  if (tablePlan.physical_key_matched && sameSet(tablePlan.key_columns)) return true;
  return Boolean(tablePlan.auto_create_target !== false && String(tablePlan.create_ddl || "").toUpperCase().includes("PRIMARY KEY"));
}

function anyBizDateReferenced(wiz, tables) {
  for (const t of tables || []) {
    if (getEffectiveTableWhere(wiz, t).includes("${biz_date}")) return true;
    if (getEffectiveTableDeleteWhere(wiz, t, { jobMode: wiz.jobMode }).includes("${biz_date}")) return true;
    if ((t.derived_columns || []).some((d) => String(d.expr || "").includes("${biz_date}"))) return true;
  }
  return false;
}

function getTableDisplayName(t, jobMode) {
  if (jobMode === "csv_import") {
    return stripCsvPrefix(t.src_table || t.table_key) || t.tgt_table || t.table_key;
  }
  return t.src_table || t.tgt_table || t.table_key;
}

function updateTableOverride(wiz, t, patch, { refresh = true, render = false } = {}) {
  const prev = wiz.tableOverrides.get(t.table_key) || {};
  wiz.tableOverrides.set(t.table_key, { ...prev, ...patch });
  if (patch.where_sql !== undefined) t.where_sql = patch.where_sql;
  if (patch.delete_where_sql !== undefined) t.delete_where_sql = patch.delete_where_sql;
  if (patch.tgt_where_sql !== undefined) t.tgt_where_sql = patch.tgt_where_sql;
  if (patch.key_columns !== undefined) t.key_columns = [...patch.key_columns];
  if (patch.upsert_conflict_mode !== undefined) t.upsert_conflict_mode = patch.upsert_conflict_mode;
  if (patch.auto_create_target !== undefined) t.auto_create_target = patch.auto_create_target;
  if (render) wiz.render();
  if (refresh) scheduleSilentPreflight(wiz);
}

// ---------------------------------------------------------------------------
// 4. 可视化筛选 / 删除规则构建器（支持单表实时同步 & 多表批量套用）
// ---------------------------------------------------------------------------
function renderRuleBuilder({
  wiz,
  ui,
  scopeKey,
  kind, // "src" | "del"
  title,
  columns, // sorted array of column descriptors
  totalTablesCount,
  isBatch,
  currentSql,
  compactWhenEmpty = false,
  emptyGuardrailText = "",
  emptyWarnHintText = "",
  onCommitSingle, // (nextSql, { immediateRefresh, fullRender }) => void
  onApplyBatch, // ({ mode, rules, sql }) => void
}) {
  const stateKey = `${scopeKey}:${kind}`;
  const colMapByLower = new Map(columns.map((c) => [c.name.toLowerCase(), c]));
  const hasSql = Boolean(String(currentSql || "").trim());

  // 紧凑折叠态（用于 truncate / recreate 空抽取规则）
  if (compactWhenEmpty && !hasSql && !ui.ruleExpanded.has(stateKey)) {
    return el(
      "div",
      { className: "dm-row dm-strategy-row" },
      el(
        "div",
        { className: "dm-flex-row", style: { gap: "8px" } },
        el("span", { className: "dm-title-sm", text: title }),
        el("span", { className: "dm-muted", text: "默认全量" })
      ),
      el("button", {
        type: "button",
        className: "mac-btn",
        style: { padding: "3px 10px", fontSize: "12px" },
        text: "+ 添加规则",
        onClick: () => {
          ui.ruleExpanded.add(stateKey);
          ui.ruleModes.set(stateKey, "visual");
          const firstCol = columns[0]?.name || "";
          ui.ruleDrafts.set(stateKey, [{ col: firstCol, op: "=", val: "", val2: "" }]);
          wiz.render();
        },
      })
    );
  }

  // 解析当前 SQL 与模式选择
  const parsed = parseSimpleWhereToRules(currentSql, colMapByLower);
  let mode = ui.ruleModes.get(stateKey);
  if (!mode) {
    mode = !hasSql || parsed.parseable ? "visual" : "sql";
    ui.ruleModes.set(stateKey, mode);
  } else if (!isBatch && hasSql && !parsed.parseable && mode === "visual") {
    mode = "sql";
    ui.ruleModes.set(stateKey, "sql");
  }

  let rules = ui.ruleDrafts.get(stateKey);
  if (!rules) {
    if (parsed.parseable && parsed.rules.length) {
      rules = parsed.rules.map((r) => ({ ...r }));
    } else {
      rules = [{ col: columns[0]?.name || "", op: "=", val: "", val2: "" }];
    }
    ui.ruleDrafts.set(stateKey, rules);
  } else if (!isBatch && !rules.some((r) => r._editing)) {
    const draftSql = buildSqlFromRules(rules, colMapByLower);
    if (hasSql && parsed.parseable && parsed.rules.length && draftSql !== String(currentSql || "").trim()) {
      rules = parsed.rules.map((r) => ({ ...r }));
      ui.ruleDrafts.set(stateKey, rules);
    } else if (!hasSql && draftSql) {
      rules = [{ col: columns[0]?.name || "", op: "=", val: "", val2: "" }];
      ui.ruleDrafts.set(stateKey, rules);
    }
  }

  const wrap = el("div", { className: "dm-row dm-strategy-row dm-strategy-row-col" });

  // Header: title + quiet 可视化 | SQL toggle
  const modeToggle = el(
    "div",
    { className: "dm-seg dm-seg-mini" },
    [
      ["visual", "可视化"],
      ["sql", "SQL"],
    ].map(([mId, mLbl]) =>
      el("button", {
        type: "button",
        className: `dm-seg-btn ${mode === mId ? "is-active" : ""}`.trim(),
        text: mLbl,
        onClick: () => {
          if (mode === mId) return;
          if (mId === "visual") {
            const sqlNow = isBatch ? ui.batchSqlDrafts.get(kind) || "" : currentSql;
            const check = parseSimpleWhereToRules(sqlNow, colMapByLower);
            if (!check.parseable) {
              Toast.info("当前复杂 SQL 含括号/OR 或函数，保留 SQL 模式编辑");
              return;
            }
            ui.ruleDrafts.set(
              stateKey,
              check.rules.length
                ? check.rules.map((r) => ({ ...r }))
                : [{ col: columns[0]?.name || "", op: "=", val: "", val2: "" }]
            );
          } else {
            const gen = buildSqlFromRules(rules, colMapByLower);
            if (isBatch) ui.batchSqlDrafts.set(kind, gen);
          }
          ui.ruleModes.set(stateKey, mId);
          wiz.render();
        },
      })
    )
  );

  const headRight = el("div", { className: "dm-flex-row", style: { gap: "6px" } });
  if (compactWhenEmpty && !hasSql) {
    headRight.appendChild(
      el("button", {
        type: "button",
        className: "dm-link-btn",
        text: "收起",
        onClick: () => {
          ui.ruleExpanded.delete(stateKey);
          ui.ruleDrafts.delete(stateKey);
          wiz.render();
        },
      })
    );
  }
  headRight.appendChild(modeToggle);

  wrap.appendChild(
    el(
      "div",
      { className: "dm-flex-between", style: { width: "100%" } },
      el("span", { className: "dm-title-sm", text: title }),
      headRight
    )
  );

  const previewNode = el("div", { className: "dm-rule-preview-bar" });
  const guardrailNode = el("div", { className: "dm-strategy-guard-slot" });

  const renderPreviewAndGuards = (sqlText) => {
    clearEl(previewNode);
    clearEl(guardrailNode);
    const trimmed = String(sqlText || "").trim();
    if (trimmed) {
      previewNode.style.display = "flex";
      previewNode.append(
        el("code", { className: "dm-rule-preview mono", title: trimmed, text: trimmed }),
        el("button", {
          type: "button",
          className: "dm-link-btn",
          text: "清除",
          onClick: () => {
            ui.ruleDrafts.set(stateKey, [{ col: columns[0]?.name || "", op: "=", val: "", val2: "" }]);
            if (isBatch) {
              ui.batchSqlDrafts.set(kind, "");
              onApplyBatch?.({ mode, rules: [], sql: "", clearAll: true });
            } else {
              onCommitSingle?.("", { immediateRefresh: true, fullRender: true });
            }
          },
        })
      );
    } else {
      previewNode.style.display = "none";
      if (emptyGuardrailText) {
        guardrailNode.appendChild(
          el("span", { className: "dm-tag dm-tag-prod", text: emptyGuardrailText })
        );
      } else if (emptyWarnHintText) {
        guardrailNode.appendChild(
          el("span", { className: "dm-tag dm-tag-uat", text: emptyWarnHintText })
        );
      }
    }
  };

  if (mode === "visual") {
    const rowsHost = el("div", { className: "dm-rule-rows" });
    let lastFocusedIdx = Math.max(0, rules.length - 1);

    const commitVisual = ({ immediateRefresh = false, fullRender = false } = {}) => {
      const genSql = buildSqlFromRules(rules, colMapByLower);
      renderPreviewAndGuards(genSql);
      if (!isBatch) {
        onCommitSingle?.(genSql, { immediateRefresh, fullRender });
      }
    };

    const buildColSelect = (rule, rowIdx) => {
      const recCols = columns.filter((c) => c.isRecommended);
      const otherCols = columns.filter((c) => !c.isRecommended);
      const optLabel = (c) => (isBatch ? `${c.name} (${c.count}/${totalTablesCount} 表)` : c.name);
      const makeOption = (c) =>
        el("option", {
          value: c.name,
          selected: c.name.toLowerCase() === String(rule.col || "").toLowerCase(),
          text: optLabel(c),
        });

      const children = [];
      if (!columns.length) {
        children.push(el("option", { value: "", text: "无可用字段" }));
      } else {
        if (recCols.length) {
          children.push(el("optgroup", { label: "推荐日期 / 分区列" }, ...recCols.map(makeOption)));
        }
        if (otherCols.length) {
          children.push(
            el("optgroup", { label: isBatch ? "公共字段" : "全部字段" }, ...otherCols.map(makeOption))
          );
        }
      }

      return el(
        "select",
        {
          className: "mac-input mono dm-rule-col-sel",
          onFocus: () => {
            lastFocusedIdx = rowIdx;
          },
          onChange: (e) => {
            rule.col = e.target.value;
            rule._editing = true;
            commitVisual({ immediateRefresh: true, fullRender: false });
          },
        },
        children
      );
    };

    const renderVisualRows = () => {
      clearEl(rowsHost);
      rules.forEach((rule, idx) => {
        const row = el("div", { className: "dm-rule-row" });
        if (idx > 0) {
          row.appendChild(el("span", { className: "dm-rule-and-badge", text: "且" }));
        }
        row.appendChild(buildColSelect(rule, idx));

        const opSel = el(
          "select",
          {
            className: "mac-input mono dm-rule-op-sel",
            onFocus: () => {
              lastFocusedIdx = idx;
            },
            onChange: (e) => {
              rule.op = e.target.value;
              rule._editing = true;
              renderVisualRows();
              commitVisual({ immediateRefresh: true, fullRender: false });
            },
          },
          OPERATORS.map((op) => el("option", { value: op, selected: (rule.op || "=") === op, text: op }))
        );
        row.appendChild(opSel);

        const opNow = String(rule.op || "=").toUpperCase();
        if (opNow === "BETWEEN") {
          row.append(
            el("input", {
              type: "text",
              className: "mac-input mono dm-rule-val-inp",
              placeholder: "起始值，如 20261201",
              value: rule.val || "",
              onFocus: () => {
                lastFocusedIdx = idx;
              },
              onInput: (e) => {
                rule.val = e.target.value;
                rule._editing = true;
                commitVisual({ immediateRefresh: false, fullRender: false });
              },
              onBlur: () => {
                rule._editing = false;
                commitVisual({ immediateRefresh: true, fullRender: false });
              },
            }),
            el("span", { className: "dm-muted", text: "~" }),
            el("input", {
              type: "text",
              className: "mac-input mono dm-rule-val-inp",
              placeholder: "结束值，如 ${biz_date}",
              value: rule.val2 || "",
              onFocus: () => {
                lastFocusedIdx = idx;
              },
              onInput: (e) => {
                rule.val2 = e.target.value;
                rule._editing = true;
                commitVisual({ immediateRefresh: false, fullRender: false });
              },
              onBlur: () => {
                rule._editing = false;
                commitVisual({ immediateRefresh: true, fullRender: false });
              },
            })
          );
        } else if (opNow === "IN") {
          row.appendChild(
            el("input", {
              type: "text",
              className: "mac-input mono dm-rule-val-inp",
              placeholder: "逗号分隔多值，如 20261228, 20261229",
              value: rule.val || "",
              onFocus: () => {
                lastFocusedIdx = idx;
              },
              onInput: (e) => {
                rule.val = e.target.value;
                rule._editing = true;
                commitVisual({ immediateRefresh: false, fullRender: false });
              },
              onBlur: () => {
                rule._editing = false;
                commitVisual({ immediateRefresh: true, fullRender: false });
              },
            })
          );
        } else if (opNow !== "IS NOT NULL") {
          row.appendChild(
            el("input", {
              type: "text",
              className: "mac-input mono dm-rule-val-inp",
              placeholder: "值或 ${biz_date}",
              value: rule.val || "",
              onFocus: () => {
                lastFocusedIdx = idx;
              },
              onInput: (e) => {
                rule.val = e.target.value;
                rule._editing = true;
                commitVisual({ immediateRefresh: false, fullRender: false });
              },
              onBlur: () => {
                rule._editing = false;
                commitVisual({ immediateRefresh: true, fullRender: false });
              },
            })
          );
        }

        if (rules.length > 1) {
          row.appendChild(
            el("button", {
              type: "button",
              className: "dm-rule-del-btn",
              title: "移除条件",
              text: "×",
              onClick: () => {
                rules.splice(idx, 1);
                renderVisualRows();
                commitVisual({ immediateRefresh: true, fullRender: false });
              },
            })
          );
        }
        rowsHost.appendChild(row);
      });
    };

    renderVisualRows();
    wrap.appendChild(rowsHost);

    // Quick-insert micro-pills + "+ 且" + (batch mode) "应用到匹配表"
    const insertToken = (kindToken) => {
      const targetIdx = Math.min(lastFocusedIdx, Math.max(0, rules.length - 1));
      const r = rules[targetIdx];
      if (!r) return;
      const meta = colMapByLower.get(String(r.col || "").toLowerCase());
      const dashed = Boolean(meta?.isNativeDate);
      const valStr =
        kindToken === "biz_date"
          ? "${biz_date}"
          : kindToken === "today"
          ? formatLocalDate(0, dashed)
          : formatLocalDate(-1, dashed);
      const opNow = String(r.op || "=").toUpperCase();
      if (opNow === "IS NOT NULL") r.op = "=";
      if (opNow === "BETWEEN" && String(r.val || "").trim() && !String(r.val2 || "").trim()) {
        r.val2 = valStr;
      } else if (opNow === "IN" && String(r.val || "").trim()) {
        r.val = `${r.val}, ${valStr}`;
      } else {
        r.val = valStr;
      }
      r._editing = false;
      renderVisualRows();
      commitVisual({ immediateRefresh: true, fullRender: !isBatch });
    };

    const actionBar = el(
      "div",
      { className: "dm-flex-between", style: { width: "100%", gap: "8px" } },
      el(
        "div",
        { className: "dm-flex-row", style: { gap: "5px" } },
        el("button", {
          type: "button",
          className: "dm-key-pill",
          text: "+ 且",
          onClick: () => {
            rules.push({ col: columns[0]?.name || "", op: "=", val: "", val2: "" });
            lastFocusedIdx = rules.length - 1;
            renderVisualRows();
          },
        }),
        el("button", {
          type: "button",
          className: "dm-key-pill",
          text: "${biz_date}",
          onClick: () => insertToken("biz_date"),
        }),
        el("button", {
          type: "button",
          className: "dm-key-pill",
          text: "今日",
          onClick: () => insertToken("today"),
        }),
        el("button", {
          type: "button",
          className: "dm-key-pill",
          text: "昨日",
          onClick: () => insertToken("yesterday"),
        })
      ),
      isBatch
        ? el("button", {
            type: "button",
            className: "mac-btn mac-btn-primary",
            style: { padding: "4px 11px", fontSize: "12px" },
            text: "应用到匹配表",
            onClick: () => {
              const genSql = buildSqlFromRules(rules, colMapByLower);
              if (!genSql) {
                Toast.info("请先填写完整的条件值");
                return;
              }
              onApplyBatch?.({ mode: "visual", rules: rules.map((r) => ({ ...r })), sql: genSql });
            },
          })
        : null
    );
    wrap.appendChild(actionBar);
    renderPreviewAndGuards(buildSqlFromRules(rules, colMapByLower));
    wrap.append(previewNode, guardrailNode);
  } else {
    // SQL mode
    const initSql = isBatch ? ui.batchSqlDrafts.get(kind) || "" : String(currentSql || "");
    const sqlInp = el("input", {
      type: "text",
      className: "mac-input mono",
      placeholder: "输入 SQL 过滤表达式，如 (status = 1 OR flag = 'A') AND dt >= '${biz_date}'",
      value: initSql,
      style: { flex: "1", minWidth: "200px", fontSize: "12px", padding: "5px 9px" },
      onInput: (e) => {
        const val = e.target.value;
        if (isBatch) {
          ui.batchSqlDrafts.set(kind, val);
          renderPreviewAndGuards(val);
        } else {
          renderPreviewAndGuards(val);
          onCommitSingle?.(val, { immediateRefresh: false, fullRender: false });
        }
      },
      onBlur: (e) => {
        if (!isBatch) {
          onCommitSingle?.(e.target.value.trim(), { immediateRefresh: true, fullRender: false });
        }
      },
    });

    wrap.appendChild(
      el(
        "div",
        { className: "dm-flex-row", style: { width: "100%", gap: "6px" } },
        sqlInp,
        el("button", {
          type: "button",
          className: "dm-key-pill",
          text: "+ ${biz_date}",
          onClick: () => {
            const cur = sqlInp.value.trim();
            const firstRec = columns[0]?.name || "dt";
            const next = cur ? `${cur} AND ${firstRec} = '${"${biz_date}"}'` : `${firstRec} = '${"${biz_date}"}'`;
            sqlInp.value = next;
            if (isBatch) {
              ui.batchSqlDrafts.set(kind, next);
              renderPreviewAndGuards(next);
            } else {
              renderPreviewAndGuards(next);
              onCommitSingle?.(next, { immediateRefresh: true, fullRender: true });
            }
          },
        }),
        isBatch
          ? el("button", {
              type: "button",
              className: "mac-btn mac-btn-primary",
              style: { padding: "4px 11px", fontSize: "12px" },
              text: "应用到全部表",
              onClick: () => {
                const val = sqlInp.value.trim();
                onApplyBatch?.({ mode: "sql", rules: [], sql: val });
              },
            })
          : null
      )
    );
    renderPreviewAndGuards(initSql);
    wrap.append(previewNode, guardrailNode);
  }

  return wrap;
}

// ---------------------------------------------------------------------------
// 5. 主键 / 逻辑业务合并键选择器（覆盖全部映射目标列，永不截断至 12！）
// ---------------------------------------------------------------------------
function renderMergeKeySection({ wiz, ui, tables, activeTable, isBatch, jobMode }) {
  const scopeKey = isBatch ? "__batch__" : activeTable.table_key;
  const wrap = el("div", { className: "dm-row dm-strategy-row dm-strategy-row-col" });

  if (isBatch) {
    const commonCols = buildCommonColumns(tables, (t) => getTargetColumnsForTable(t));
    const missingTables = tables.filter((t) => getEffectiveTableKeys(wiz, t).length === 0);
    const statusPill = missingTables.length
      ? el("span", { className: "dm-tag dm-tag-prod tnum", text: `${missingTables.length} 张表未设合并键` })
      : el("span", { className: "dm-tag dm-tag-ok", text: "全部表已设合并键" });

    wrap.appendChild(
      el(
        "div",
        { className: "dm-flex-between", style: { width: "100%" } },
        el("span", { className: "dm-title-sm", text: "合并依据键（批量匹配）" }),
        statusPill
      )
    );

    const draft = Array.isArray(ui.batchKeyDraft) ? ui.batchKeyDraft : [];
    const draftLower = new Set(draft.map((k) => k.toLowerCase()));
    const searchVal = String(ui.keySearch.get(scopeKey) || "");
    const listHost = el("div", { className: "dm-key-picker-list" });
    const chipsHost = el("div", { className: "dm-chips" });

    const renderBatchChips = () => {
      clearEl(chipsHost);
      if (!draft.length) {
        chipsHost.appendChild(el("span", { className: "dm-muted", text: "从下方勾选公共列后一键应用到匹配表" }));
        return;
      }
      for (const k of draft) {
        chipsHost.appendChild(
          el(
            "span",
            { className: "dm-chip mono is-chip-active" },
            el("span", { text: k }),
            el("button", {
              type: "button",
              className: "dm-chip-x",
              text: "×",
              onClick: () => {
                const idx = draft.indexOf(k);
                if (idx >= 0) draft.splice(idx, 1);
                draftLower.delete(k.toLowerCase());
                renderBatchChips();
                renderBatchOptions();
              },
            })
          )
        );
      }
    };

    const renderBatchOptions = () => {
      clearEl(listHost);
      const q = String(ui.keySearch.get(scopeKey) || "")
        .trim()
        .toLowerCase();
      const visible = commonCols.filter((c) => !q || c.name.toLowerCase().includes(q));
      if (!visible.length) {
        listHost.appendChild(el("div", { className: "dm-combobox-empty", text: "无匹配公共列" }));
        return;
      }
      for (const c of visible) {
        const active = draftLower.has(c.name.toLowerCase());
        listHost.appendChild(
          el(
            "button",
            {
              type: "button",
              className: `dm-key-opt ${active ? "is-selected" : ""}`.trim(),
              onClick: () => {
                if (active) {
                  const idx = draft.findIndex((x) => x.toLowerCase() === c.name.toLowerCase());
                  if (idx >= 0) draft.splice(idx, 1);
                  draftLower.delete(c.name.toLowerCase());
                } else {
                  draft.push(c.name);
                  draftLower.add(c.name.toLowerCase());
                }
                renderBatchChips();
                renderBatchOptions();
              },
            },
            el(
              "span",
              { className: "dm-flex-row", style: { gap: "5px", minWidth: "0" } },
              el("span", { className: "mono dm-ellipsis", text: c.name }),
              c.isPk ? el("span", { className: "dm-col-flag is-pk", text: "PK" }) : null
            ),
            el(
              "span",
              { className: "dm-flex-row", style: { gap: "6px", flexShrink: "0" } },
              el("span", { className: "dm-muted tnum", style: { fontSize: "11px" }, text: `${c.count}/${tables.length} 表` }),
              active ? el("span", { className: "dm-combobox-check", text: "✓" }) : null
            )
          )
        );
      }
    };

    renderBatchChips();
    renderBatchOptions();

    wrap.append(
      chipsHost,
      el(
        "div",
        { className: "dm-key-picker" },
        el(
          "div",
          { className: "dm-flex-row", style: { width: "100%", gap: "6px" } },
          el("input", {
            type: "search",
            className: "mac-input dm-key-search",
            placeholder: `搜索公共合并列（共 ${commonCols.length} 列）...`,
            value: searchVal,
            onInput: (e) => {
              ui.keySearch.set(scopeKey, e.target.value);
              renderBatchOptions();
            },
          }),
          el("button", {
            type: "button",
            className: "mac-btn mac-btn-primary",
            style: { padding: "4px 11px", fontSize: "12px", flexShrink: "0" },
            text: "应用到匹配表",
            onClick: () => {
              if (!draft.length) {
                Toast.info("请先至少选择 1 个合并列");
                return;
              }
              let applied = 0;
              for (const t of tables) {
                const tCols = getTargetColumnsForTable(t);
                const tColMap = new Map(tCols.map((c) => [c.name.toLowerCase(), c.name]));
                const resolved = draft.map((k) => tColMap.get(k.toLowerCase())).filter(Boolean);
                if (resolved.length === draft.length) {
                  updateTableOverride(wiz, t, { key_columns: resolved }, { refresh: false, render: false });
                  applied += 1;
                }
              }
              const skipped = tables.length - applied;
              if (applied === 0) {
                Toast.error("没有目标表同时包含所选合并列");
              } else if (skipped === 0) {
                Toast.success(`已应用到 ${applied}/${tables.length} 张表`);
              } else {
                Toast.success(`已应用到 ${applied}/${tables.length} 张表（${skipped} 张不含该列）`);
              }
              wiz.render();
              scheduleSilentPreflight(wiz, 120);
            },
          })
        ),
        listHost
      )
    );

    if (missingTables.length) {
      wrap.appendChild(
        el(
          "div",
          { className: "dm-flex-row", style: { gap: "6px", width: "100%" } },
          el("span", { className: "dm-muted", text: "仍缺合并键：" }),
          ...missingTables.map((mt) =>
            el("button", {
              type: "button",
              className: "dm-key-pill is-warn",
              text: `${getTableDisplayName(mt, jobMode)} ›`,
              onClick: () => {
                ui.scopeKey = mt.table_key;
                wiz.render();
              },
            })
          )
        )
      );
    }
    return wrap;
  }

  // 单表模式：完整目标列可搜索合并键选择器（不截断！）
  const tgtCols = getTargetColumnsForTable(activeTable);
  const selectedKeys = getEffectiveTableKeys(wiz, activeTable);
  const selectedLower = new Set(selectedKeys.map((k) => k.toLowerCase()));
  const pkLowerSet = new Set((activeTable.target_primary_keys || []).map((k) => String(k || "").toLowerCase()));
  const isPhysical = matchesPhysicalConstraint(selectedKeys, activeTable);

  const modeBadge = !selectedKeys.length
    ? el("span", { className: "dm-tag dm-tag-prod", text: "必选：请至少选 1 个合并列" })
    : isPhysical
    ? el("span", { className: "dm-tag dm-tag-ok", text: "物理主键" })
    : el("span", { className: "dm-tag dm-tag-info", text: "逻辑业务键（事务兼容）" });

  wrap.appendChild(
    el(
      "div",
      { className: "dm-flex-between", style: { width: "100%" } },
      el("span", { className: "dm-title-sm", text: "合并依据键" }),
      modeBadge
    )
  );

  const toggleKey = (colName) => {
    const low = colName.toLowerCase();
    const next = selectedLower.has(low)
      ? selectedKeys.filter((k) => k.toLowerCase() !== low)
      : [...selectedKeys, colName];
    updateTableOverride(wiz, activeTable, { key_columns: next }, { refresh: true, render: true });
  };

  // 已选合并键 Chips + 搜索展开按钮
  const chipsRow = el("div", { className: "dm-chips", style: { width: "100%" } });
  if (!selectedKeys.length) {
    chipsRow.appendChild(el("span", { className: "dm-muted", text: "尚未选择合并键，请从下方搜索并点选业务主键列" }));
  } else {
    for (const k of selectedKeys) {
      chipsRow.appendChild(
        el(
          "span",
          { className: "dm-chip mono is-chip-active" },
          pkLowerSet.has(k.toLowerCase()) ? el("span", { className: "dm-col-flag is-pk", text: "PK" }) : null,
          el("span", { text: k }),
          el("button", {
            type: "button",
            className: "dm-chip-x",
            title: "移除合并列",
            text: "×",
            onClick: () => toggleKey(k),
          })
        )
      );
    }
  }
  wrap.appendChild(chipsRow);

  // 搜索全部目标列选择器（支持宽表零截断检索）
  const pickerOpen = ui.keyPickerOpen.get(scopeKey) ?? selectedKeys.length === 0;
  const searchVal = String(ui.keySearch.get(scopeKey) || "");
  const listHost = el("div", { className: "dm-key-picker-list" });
  listHost.style.display = pickerOpen ? "flex" : "none";

  const renderSingleOptions = () => {
    clearEl(listHost);
    const q = String(ui.keySearch.get(scopeKey) || "")
      .trim()
      .toLowerCase();
    // 排序：物理 PK -> 已选 -> 其余，覆盖全部 tgtCols 绝不截断
    const ordered = [...tgtCols].sort((a, b) => {
      const sa = (a.isPk ? 4 : 0) + (a.isUk ? 2 : 0) + (selectedLower.has(a.name.toLowerCase()) ? 1 : 0);
      const sb = (b.isPk ? 4 : 0) + (b.isUk ? 2 : 0) + (selectedLower.has(b.name.toLowerCase()) ? 1 : 0);
      return sb - sa;
    });
    const visible = ordered.filter(
      (c) => !q || c.name.toLowerCase().includes(q) || String(c.data_type || "").toLowerCase().includes(q)
    );
    if (!visible.length) {
      listHost.appendChild(el("div", { className: "dm-combobox-empty", text: "无匹配目标列" }));
      return;
    }
    for (const c of visible) {
      const active = selectedLower.has(c.name.toLowerCase());
      listHost.appendChild(
        el(
          "button",
          {
            type: "button",
            className: `dm-key-opt ${active ? "is-selected" : ""}`.trim(),
            onClick: () => {
              ui.keyPickerOpen.set(scopeKey, true);
              toggleKey(c.name);
            },
          },
          el(
            "span",
            { className: "dm-flex-row", style: { gap: "5px", minWidth: "0" } },
            el("span", { className: "mono dm-ellipsis", text: c.name }),
            c.isPk ? el("span", { className: "dm-col-flag is-pk", text: "PK" }) : null,
            !c.isPk && c.isUk ? el("span", { className: "dm-col-flag is-part", text: "UK" }) : null
          ),
          el(
            "span",
            { className: "dm-flex-row", style: { gap: "6px", flexShrink: "0" } },
            c.data_type ? el("span", { className: "mono dm-col-type-chip", text: c.data_type }) : null,
            active ? el("span", { className: "dm-combobox-check", text: "✓" }) : null
          )
        )
      );
    }
  };
  renderSingleOptions();

  const toggleBtn = el("button", {
    type: "button",
    className: "mac-btn",
    style: { padding: "4px 10px", fontSize: "12px", flexShrink: "0" },
    text: pickerOpen ? "收起列清单" : `选择列 (${tgtCols.length})`,
    onClick: () => {
      const nextOpen = !pickerOpen;
      ui.keyPickerOpen.set(scopeKey, nextOpen);
      wiz.render();
    },
  });

  wrap.appendChild(
    el(
      "div",
      { className: "dm-key-picker" },
      el(
        "div",
        { className: "dm-flex-row", style: { width: "100%", gap: "6px" } },
        el("input", {
          type: "search",
          className: "mac-input dm-key-search",
          placeholder: `搜索全部 ${tgtCols.length} 个映射目标列...`,
          value: searchVal,
          onFocus: () => {
            if (!ui.keyPickerOpen.get(scopeKey)) {
              ui.keyPickerOpen.set(scopeKey, true);
              listHost.style.display = "flex";
              toggleBtn.textContent = "收起列清单";
            }
          },
          onInput: (e) => {
            ui.keySearch.set(scopeKey, e.target.value);
            ui.keyPickerOpen.set(scopeKey, true);
            listHost.style.display = "flex";
            toggleBtn.textContent = "收起列清单";
            renderSingleOptions();
          },
        }),
        toggleBtn
      ),
      listHost
    )
  );

  return wrap;
}

// ---------------------------------------------------------------------------
// 6. 公共导出 1：目标写入策略视觉主卡片 (renderStrategyHeroCard)
// ---------------------------------------------------------------------------
export function renderStrategyHeroCard(wiz, pf, { jobMode = "db2db" } = {}) {
  const tables = Array.isArray(pf?.tables) ? pf.tables : [];
  const ui = ensureStrategyUiState(wiz);
  const rawModes = wiz.hooks.getWriteModes?.();
  const writeModes = Array.isArray(rawModes) && rawModes.length ? rawModes : DEFAULT_WRITE_MODES;
  const activeModeMeta = writeModes.find((m) => m.id === wiz.writeMode) || DEFAULT_WRITE_MODES[0];
  const summaryText = activeModeMeta.summary || STRATEGY_SUMMARY_FALLBACK[wiz.writeMode] || "";

  // 校正当前 scopeKey（单表隐藏切换栏，多表若原选表已不在列表则回退 __batch__）
  const isMulti = tables.length > 1;
  if (!isMulti) {
    ui.scopeKey = tables[0]?.table_key || "__batch__";
  } else if (ui.scopeKey !== "__batch__" && !tables.some((t) => t.table_key === ui.scopeKey)) {
    ui.scopeKey = "__batch__";
  }
  const isBatch = isMulti && ui.scopeKey === "__batch__";
  const activeTable = isBatch ? tables[0] : tables.find((t) => t.table_key === ui.scopeKey) || tables[0] || null;

  const card = el("div", { className: "dm-card dm-strategy-hero" });

  // ----- A. Top Header: Title + 1-line summary + 5-way Apple Segmented Control -----
  const seg = el(
    "div",
    { className: "dm-seg dm-strategy-seg" },
    writeModes.map((m) =>
      el("button", {
        type: "button",
        className: `dm-seg-btn ${wiz.writeMode === m.id ? "is-active" : ""}`.trim(),
        text: m.label,
        onClick: () => {
          if (wiz.writeMode === m.id) return;
          const prevMode = wiz.writeMode;
          wiz.writeMode = m.id;
          for (const ov of wiz.tableOverrides.values()) {
            if (ov && ov.write_mode) ov.write_mode = "";
          }
          wiz.render();
          if (
            prevMode === "recreate" ||
            m.id === "recreate" ||
            m.id === "upsert" ||
            m.id === "delete_insert"
          ) {
            wiz.runPreflightAndProceed({ silentRefresh: true });
          }
        },
      })
    )
  );

  card.appendChild(
    el(
      "div",
      { className: "dm-strategy-head" },
      el(
        "div",
        { className: "dm-strategy-head-copy" },
        el("div", { className: "dm-strategy-title", text: "目标写入策略" }),
        el("div", { className: "dm-strategy-summary", text: summaryText })
      ),
      seg
    )
  );

  // ----- B. Center Visual Hero Stage (Animated WebP, Auto Light/Dark Theme) -----
  _ensureThemeWatcher();
  const theme = detectColorTheme();
  const animImg = el("img", {
    className: "dm-strategy-anim",
    src: _strategyWebpUrl(wiz.writeMode, theme),
    alt: activeModeMeta.label || wiz.writeMode,
    decoding: "async",
  });
  animImg.addEventListener("error", () => {
    animImg.style.opacity = "0";
  });
  animImg.addEventListener("load", () => {
    animImg.style.opacity = "1";
  });
  _themeImgs.add({ img: animImg, mode: wiz.writeMode });

  card.appendChild(el("div", { className: "dm-strategy-stage" }, animImg));

  // ----- C. Bottom Inset Grouped Configuration Panel -----
  if (!activeTable) return card;
  const cfgPanel = el("div", { className: "dm-strategy-config" });

  // Multi-table Scope Switcher (ONLY when tables.length > 1)
  if (isMulti) {
    const scopeBar = el("div", { className: "dm-scope-bar" });
    scopeBar.appendChild(
      el("button", {
        type: "button",
        className: `dm-scope-pill ${isBatch ? "is-active" : ""}`.trim(),
        text: "批量统一",
        onClick: () => {
          ui.scopeKey = "__batch__";
          wiz.render();
        },
      })
    );
    for (const t of tables) {
      const missingKey = wiz.writeMode === "upsert" && getEffectiveTableKeys(wiz, t).length === 0;
      const missingDel =
        wiz.writeMode === "delete_insert" && !getEffectiveTableDeleteWhere(wiz, t, { jobMode });
      const hasRule = Boolean(
        getEffectiveTableWhere(wiz, t) ||
          (wiz.writeMode === "delete_insert" && getEffectiveTableDeleteWhere(wiz, t, { jobMode }))
      );
      const dotCls = missingKey || missingDel ? "dm-dot dm-dot-danger" : hasRule ? "dm-dot dm-dot-info" : "";
      scopeBar.appendChild(
        el(
          "button",
          {
            type: "button",
            className: `dm-scope-pill mono ${ui.scopeKey === t.table_key ? "is-active" : ""}`.trim(),
            title: t.table_key,
            onClick: () => {
              ui.scopeKey = t.table_key;
              wiz.render();
            },
          },
          dotCls ? el("span", { className: dotCls }) : null,
          el("span", { text: getTableDisplayName(t, jobMode) })
        )
      );
    }
    cfgPanel.appendChild(scopeBar);
  }

  // Shared helper: apply batch source filter rule
  const applyBatchSourceRule = ({ mode, rules, sql, clearAll }) => {
    if (clearAll) {
      for (const t of tables) {
        updateTableOverride(wiz, t, { where_sql: "" }, { refresh: false, render: false });
        ui.ruleDrafts.delete(`${t.table_key}:src`);
      }
      Toast.success(`已清除 ${tables.length} 张表的源表抽取规则`);
      wiz.render();
      scheduleSilentPreflight(wiz, 120);
      return;
    }
    if (mode === "sql") {
      for (const t of tables) {
        updateTableOverride(wiz, t, { where_sql: sql }, { refresh: false, render: false });
        ui.ruleModes.set(`${t.table_key}:src`, "sql");
        ui.ruleDrafts.delete(`${t.table_key}:src`);
      }
      Toast.success(`已应用到 ${tables.length}/${tables.length} 张表`);
      wiz.render();
      scheduleSilentPreflight(wiz, 120);
      return;
    }
    let applied = 0;
    const reqCols = rules.map((r) => String(r.col || "").trim()).filter(Boolean);
    for (const t of tables) {
      const tCols = getSourceColumnsForTable(t);
      const tMap = new Map(tCols.map((c) => [c.name.toLowerCase(), c]));
      if (reqCols.length && reqCols.every((rc) => tMap.has(rc.toLowerCase()))) {
        const mappedRules = rules.map((r) => ({ ...r, col: tMap.get(r.col.toLowerCase())?.name || r.col }));
        const tSql = buildSqlFromRules(mappedRules, tMap);
        updateTableOverride(wiz, t, { where_sql: tSql }, { refresh: false, render: false });
        ui.ruleModes.set(`${t.table_key}:src`, "visual");
        ui.ruleDrafts.set(`${t.table_key}:src`, mappedRules);
        applied += 1;
      }
    }
    const skipped = tables.length - applied;
    if (applied === 0) {
      Toast.error("没有源表包含所选过滤字段");
    } else if (skipped === 0) {
      Toast.success(`已应用到 ${applied}/${tables.length} 张表`);
    } else {
      Toast.success(`已应用到 ${applied}/${tables.length} 张表（${skipped} 张不含该列）`);
    }
    wiz.render();
    scheduleSilentPreflight(wiz, 120);
  };

  // Shared helper: apply batch target delete rule
  const applyBatchDeleteRule = ({ mode, rules, sql, clearAll }) => {
    if (clearAll) {
      for (const t of tables) {
        updateTableOverride(wiz, t, { delete_where_sql: "", tgt_where_sql: "" }, { refresh: false, render: false });
        ui.ruleDrafts.delete(`${t.table_key}:del`);
      }
      Toast.success(`已清除 ${tables.length} 张表的目标删除条件`);
      wiz.render();
      scheduleSilentPreflight(wiz, 120);
      return;
    }
    if (mode === "sql") {
      for (const t of tables) {
        ui.delFollowSource.set(t.table_key, false);
        updateTableOverride(wiz, t, { delete_where_sql: sql, tgt_where_sql: sql }, { refresh: false, render: false });
        ui.ruleModes.set(`${t.table_key}:del`, "sql");
        ui.ruleDrafts.delete(`${t.table_key}:del`);
      }
      Toast.success(`已应用到 ${tables.length}/${tables.length} 张表`);
      wiz.render();
      scheduleSilentPreflight(wiz, 120);
      return;
    }
    let applied = 0;
    const reqCols = rules.map((r) => String(r.col || "").trim()).filter(Boolean);
    for (const t of tables) {
      const tCols = getTargetColumnsForTable(t, { includeUnmappedTarget: true });
      const tMap = new Map(tCols.map((c) => [c.name.toLowerCase(), c]));
      if (reqCols.length && reqCols.every((rc) => tMap.has(rc.toLowerCase()))) {
        const mappedRules = rules.map((r) => ({ ...r, col: tMap.get(r.col.toLowerCase())?.name || r.col }));
        const tSql = buildSqlFromRules(mappedRules, tMap);
        ui.delFollowSource.set(t.table_key, false);
        updateTableOverride(wiz, t, { delete_where_sql: tSql, tgt_where_sql: tSql }, { refresh: false, render: false });
        ui.ruleModes.set(`${t.table_key}:del`, "visual");
        ui.ruleDrafts.set(`${t.table_key}:del`, mappedRules);
        applied += 1;
      }
    }
    const skipped = tables.length - applied;
    if (applied === 0) {
      Toast.error("没有目标表包含所选删除条件列");
    } else if (skipped === 0) {
      Toast.success(`已应用到 ${applied}/${tables.length} 张表`);
    } else {
      Toast.success(`已应用到 ${applied}/${tables.length} 张表（${skipped} 张不含该列）`);
    }
    wiz.render();
    scheduleSilentPreflight(wiz, 120);
  };

  // Live hook for delete_insert followSource preview updates while typing in source rule builder
  let onSourceSqlLiveChanged = null;

  // Helper: render source filter builder (skipped for csv_import)
  const appendSourceFilterRow = ({ compactWhenEmpty = false, warnWhenAppendEmpty = false } = {}) => {
    if (jobMode === "csv_import") return;
    const srcCols = isBatch ? buildCommonColumns(tables, getSourceColumnsForTable) : getSourceColumnsForTable(activeTable);
    const curSql = isBatch ? "" : getEffectiveTableWhere(wiz, activeTable);

    let warnHint = "";
    if (warnWhenAppendEmpty) {
      const hasUnfilteredExisting = isBatch
        ? tables.some((t) => t.target_exists && !getEffectiveTableWhere(wiz, t))
        : Boolean(activeTable.target_exists && !curSql);
      if (hasUnfilteredExisting) {
        warnHint = "未设抽取规则，将全量追加到目标表";
      }
    }

    cfgPanel.appendChild(
      renderRuleBuilder({
        wiz,
        ui,
        scopeKey: isBatch ? "__batch__" : activeTable.table_key,
        kind: "src",
        title: "源表抽取规则",
        columns: srcCols,
        totalTablesCount: tables.length,
        isBatch,
        currentSql: curSql,
        compactWhenEmpty,
        emptyWarnHintText: warnHint,
        onCommitSingle: (nextSql, { immediateRefresh, fullRender }) => {
          const patch = { where_sql: nextSql };
          // 若在 delete_insert 且随源联动，清空显式 delete_where_sql 以便自动跟随翻译
          if (ui.delFollowSource.get(activeTable.table_key) !== false) {
            patch.delete_where_sql = "";
            patch.tgt_where_sql = "";
          }
          updateTableOverride(wiz, activeTable, patch, { refresh: immediateRefresh, render: fullRender });
          if (!fullRender && onSourceSqlLiveChanged) {
            onSourceSqlLiveChanged();
          }
        },
        onApplyBatch: applyBatchSourceRule,
      })
    );
  };

  // Helper: render Auto-Create Target toggle row (append & truncate)
  const appendAutoCreateRow = () => {
    const isOn = isBatch
      ? tables.every((t) => getEffectiveAutoCreate(wiz, t))
      : getEffectiveAutoCreate(wiz, activeTable);
    const sw = el("button", {
      type: "button",
      className: `dm-switch ${isOn ? "is-on" : ""}`.trim(),
      "aria-label": "目标不存在时自动建表",
      onClick: () => {
        const nextVal = !isOn;
        if (isBatch) {
          for (const t of tables) {
            updateTableOverride(wiz, t, { auto_create_target: nextVal }, { refresh: false, render: false });
          }
          wiz.render();
          scheduleSilentPreflight(wiz, 120);
        } else {
          updateTableOverride(wiz, activeTable, { auto_create_target: nextVal }, { refresh: true, render: true });
        }
      },
    });
    cfgPanel.appendChild(
      el(
        "div",
        { className: "dm-row dm-strategy-row" },
        el("span", { className: "dm-title-sm", text: "目标不存在时自动建表" }),
        sw
      )
    );
  };

  // ---------- 按 5 种写入策略装配精准极简配置 ----------
  if (wiz.writeMode === "append") {
    appendSourceFilterRow({ compactWhenEmpty: false, warnWhenAppendEmpty: true });
    appendAutoCreateRow();
  } else if (wiz.writeMode === "truncate") {
    appendSourceFilterRow({ compactWhenEmpty: true });
    appendAutoCreateRow();
  } else if (wiz.writeMode === "delete_insert") {
    appendSourceFilterRow({ compactWhenEmpty: false });

    // 目标删除条件 (delete_where_sql)
    if (jobMode === "csv_import") {
      const tgtCols = isBatch
        ? buildCommonColumns(tables, (t) => getTargetColumnsForTable(t, { includeUnmappedTarget: true }))
        : getTargetColumnsForTable(activeTable, { includeUnmappedTarget: true });
      const curDel = isBatch ? "" : getEffectiveTableDeleteWhere(wiz, activeTable, { jobMode });
      const anyEmpty = isBatch ? tables.some((t) => !getEffectiveTableDeleteWhere(wiz, t, { jobMode })) : !curDel;
      cfgPanel.appendChild(
        renderRuleBuilder({
          wiz,
          ui,
          scopeKey: isBatch ? "__batch__" : activeTable.table_key,
          kind: "del",
          title: "目标删除条件",
          columns: tgtCols,
          totalTablesCount: tables.length,
          isBatch,
          currentSql: curDel,
          emptyGuardrailText: anyEmpty ? "请设置目标删除条件（禁止空删全表）" : "",
          onCommitSingle: (nextSql, { immediateRefresh, fullRender }) => {
            updateTableOverride(
              wiz,
              activeTable,
              { delete_where_sql: nextSql, tgt_where_sql: nextSql },
              { refresh: immediateRefresh, render: fullRender }
            );
          },
          onApplyBatch: applyBatchDeleteRule,
        })
      );
    } else {
      // db2db / restore: 随源规则联动开关 + 自定义目标规则构建器
      const followKey = isBatch ? "__batch__" : activeTable.table_key;
      if (!ui.delFollowSource.has(followKey)) {
        if (isBatch) {
          ui.delFollowSource.set(followKey, true);
        } else {
          const srcW = getEffectiveTableWhere(wiz, activeTable);
          const translated = translateWhereForTable(srcW, activeTable);
          const explicitDel = String(
            wiz.tableOverrides.get(activeTable.table_key)?.delete_where_sql ??
              activeTable.delete_where_sql ??
              activeTable.tgt_where_sql ??
              ""
          ).trim();
          const isLinked = !explicitDel || (Boolean(srcW) && explicitDel === translated);
          ui.delFollowSource.set(followKey, isLinked);
        }
      }
      const followOn = ui.delFollowSource.get(followKey) !== false;

      const followSw = el("button", {
        type: "button",
        className: `dm-switch ${followOn ? "is-on" : ""}`.trim(),
        "aria-label": "随源规则联动",
        onClick: () => {
          const nextFollow = !followOn;
          ui.delFollowSource.set(followKey, nextFollow);
          if (isBatch) {
            for (const t of tables) {
              ui.delFollowSource.set(t.table_key, nextFollow);
              if (nextFollow) {
                updateTableOverride(wiz, t, { delete_where_sql: "", tgt_where_sql: "" }, { refresh: false, render: false });
              }
            }
            wiz.render();
            scheduleSilentPreflight(wiz, 120);
          } else {
            if (nextFollow) {
              updateTableOverride(
                wiz,
                activeTable,
                { delete_where_sql: "", tgt_where_sql: "" },
                { refresh: true, render: true }
              );
            } else {
              const seed = getEffectiveTableDeleteWhere(wiz, activeTable, { jobMode });
              ui.ruleDrafts.delete(`${activeTable.table_key}:del`);
              updateTableOverride(
                wiz,
                activeTable,
                { delete_where_sql: seed, tgt_where_sql: seed },
                { refresh: false, render: true }
              );
            }
          }
        },
      });

      const delHeaderRow = el(
        "div",
        { className: "dm-row dm-strategy-row dm-strategy-row-col" },
        el(
          "div",
          { className: "dm-flex-between", style: { width: "100%" } },
          el("span", { className: "dm-title-sm", text: "目标删除条件" }),
          el(
            "div",
            { className: "dm-flex-row", style: { gap: "8px" } },
            el("span", { className: "dm-muted", text: "随源规则联动（自动翻译目标列名）" }),
            followSw
          )
        )
      );

      if (followOn) {
        const liveDelPreviewSlot = el("div", { className: "dm-strategy-guard-slot" });
        const paintLinkedPreview = () => {
          clearEl(liveDelPreviewSlot);
          if (isBatch) {
            const missingCnt = tables.filter((t) => !getEffectiveTableDeleteWhere(wiz, t, { jobMode })).length;
            liveDelPreviewSlot.appendChild(
              missingCnt > 0
                ? el("span", {
                    className: "dm-tag dm-tag-prod",
                    text: `请设置目标删除条件（禁止空删全表 · ${missingCnt}/${tables.length} 表为空）`,
                  })
                : el("span", {
                    className: "dm-tag dm-tag-ok",
                    text: `已随源表规则自动翻译至全部 ${tables.length} 张目标表`,
                  })
            );
          } else {
            const effDel = getEffectiveTableDeleteWhere(wiz, activeTable, { jobMode });
            liveDelPreviewSlot.appendChild(
              effDel
                ? el("code", { className: "dm-rule-preview mono", text: `DELETE WHERE ${effDel}` })
                : el("span", { className: "dm-tag dm-tag-prod", text: "请设置目标删除条件（禁止空删全表）" })
            );
          }
        };
        paintLinkedPreview();
        onSourceSqlLiveChanged = paintLinkedPreview;
        delHeaderRow.appendChild(liveDelPreviewSlot);
        cfgPanel.appendChild(delHeaderRow);
      } else {
        cfgPanel.appendChild(delHeaderRow);
        const tgtCols = isBatch
          ? buildCommonColumns(tables, (t) => getTargetColumnsForTable(t, { includeUnmappedTarget: true }))
          : getTargetColumnsForTable(activeTable, { includeUnmappedTarget: true });
        const curDel = isBatch ? "" : getEffectiveTableDeleteWhere(wiz, activeTable, { jobMode });
        const anyEmpty = isBatch ? tables.some((t) => !getEffectiveTableDeleteWhere(wiz, t, { jobMode })) : !curDel;
        cfgPanel.appendChild(
          renderRuleBuilder({
            wiz,
            ui,
            scopeKey: followKey,
            kind: "del",
            title: "自定义目标删除规则",
            columns: tgtCols,
            totalTablesCount: tables.length,
            isBatch,
            currentSql: curDel,
            emptyGuardrailText: anyEmpty ? "请设置目标删除条件（禁止空删全表）" : "",
            onCommitSingle: (nextSql, { immediateRefresh, fullRender }) => {
              updateTableOverride(
                wiz,
                activeTable,
                { delete_where_sql: nextSql, tgt_where_sql: nextSql },
                { refresh: immediateRefresh, render: fullRender }
              );
            },
            onApplyBatch: applyBatchDeleteRule,
          })
        );
      }
    }
  } else if (wiz.writeMode === "recreate") {
    appendSourceFilterRow({ compactWhenEmpty: true });
    const hasActiveDdl = Boolean(String(activeTable?.create_ddl || "").trim());
    cfgPanel.appendChild(
      el(
        "div",
        { className: "dm-row dm-strategy-row" },
        el(
          "div",
          { className: "dm-flex-row", style: { gap: "8px" } },
          el("span", { className: "dm-title-sm", text: "建表 DDL" }),
          el("span", {
            className: "dm-muted tnum",
            text: isBatch ? `共 ${tables.length} 张目标表` : hasActiveDdl ? "已自动生成目标方言 DDL" : "准备中",
          })
        ),
        el("button", {
          type: "button",
          className: "mac-btn",
          style: { padding: "4px 11px", fontSize: "12px" },
          text: "预览建表 DDL ›",
          onClick: () => openDdlPreviewSheet({ tables: isBatch ? tables : [activeTable] }),
        })
      )
    );
  } else if (wiz.writeMode === "upsert") {
    // 1. 业务合并键选择器
    cfgPanel.appendChild(renderMergeKeySection({ wiz, ui, tables, activeTable, isBatch, jobMode }));

    // 2. 键命中时冲突策略（覆盖更新 | 仅插新增）
    const curConflict = isBatch
      ? String(wiz.advanced?.upsert_conflict_mode || getEffectiveConflictMode(wiz, activeTable))
      : getEffectiveConflictMode(wiz, activeTable);

    const conflictSeg = el(
      "div",
      { className: "dm-seg" },
      [
        ["update", "覆盖更新"],
        ["skip", "仅插新增"],
      ].map(([cid, clbl]) =>
        el("button", {
          type: "button",
          className: `dm-seg-btn ${curConflict === cid ? "is-active" : ""}`.trim(),
          text: clbl,
          onClick: () => {
            if (isBatch) {
              wiz.advanced = { ...(wiz.advanced || {}), upsert_conflict_mode: cid };
              for (const t of tables) {
                updateTableOverride(wiz, t, { upsert_conflict_mode: cid }, { refresh: false, render: false });
              }
              wiz.render();
              scheduleSilentPreflight(wiz, 150);
            } else {
              updateTableOverride(wiz, activeTable, { upsert_conflict_mode: cid }, { refresh: true, render: true });
            }
          },
        })
      )
    );
    cfgPanel.appendChild(
      el(
        "div",
        { className: "dm-row dm-strategy-row" },
        el("span", { className: "dm-title-sm", text: "键命中时" }),
        conflictSeg
      )
    );

    // 3. 可选源表增量抽取规则（csv_import 自动隐藏）
    appendSourceFilterRow({ compactWhenEmpty: false });
  }

  // 全局日期变量 ${biz_date}：在 delete_insert 模式，或任意筛选/删除/派生列引用了 ${biz_date} 时出现
  if (wiz.writeMode === "delete_insert" || anyBizDateReferenced(wiz, tables)) {
    const bizInp = el("input", {
      type: "text",
      className: "mac-input mono tnum",
      value: wiz.bizDate,
      style: { width: "118px", padding: "4px 8px", fontSize: "12px", textAlign: "center" },
      onInput: (e) => {
        wiz.bizDate = e.target.value;
      },
    });
    cfgPanel.appendChild(
      el(
        "div",
        { className: "dm-row dm-strategy-row" },
        el("span", { className: "dm-title-sm mono", text: "日期变量 ${biz_date}" }),
        el(
          "div",
          { className: "dm-flex-row", style: { gap: "6px" } },
          bizInp,
          el("button", {
            type: "button",
            className: "dm-key-pill",
            text: "今日",
            onClick: () => {
              wiz.bizDate = formatLocalDate(0, false);
              bizInp.value = wiz.bizDate;
            },
          }),
          el("button", {
            type: "button",
            className: "dm-key-pill",
            text: "昨日",
            onClick: () => {
              wiz.bizDate = formatLocalDate(-1, false);
              bizInp.value = wiz.bizDate;
            },
          })
        )
      )
    );
  }

  card.appendChild(cfgPanel);
  return card;
}

// ---------------------------------------------------------------------------
// 7. 公共导出 2：单行极简性能档位条 (renderCompactPerfBar)
// ---------------------------------------------------------------------------
function formatMemoryCompact(mbVal) {
  const mb = Number(mbVal || 1024);
  if (mb >= 1024 && mb % 1024 === 0) return `${mb / 1024} GB`;
  if (mb >= 1024) return `${(mb / 1024).toFixed(1)} GB`;
  return `${mb} MB`;
}

export function renderCompactPerfBar(wiz, pf, { jobMode = "db2db" } = {}) {
  const presets = wiz.hooks.getPresets?.() || [];
  const curPreset = presets.find((p) => p.id === wiz.perfPreset) || presets[1] || presets[0] || {};
  const effConf = { ...curPreset, ...(pf?.perf_config || {}), ...(wiz.advanced || {}) };

  const perfSeg = el(
    "div",
    { className: "dm-seg" },
    presets.map((p) =>
      el("button", {
        type: "button",
        className: `dm-seg-btn ${wiz.perfPreset === p.id ? "is-active" : ""}`.trim(),
        text: p.short_name || PRESET_SHORT_LABELS[p.id] || p.name,
        onClick: () => {
          wiz.perfPreset = p.id;
          // 保留非性能策略级高级开关（清表方式、删表重建继承主键、批量合并冲突模式）
          const preserved = {};
          for (const k of ["truncate_method", "recreate_inherit_keys", "upsert_conflict_mode"]) {
            if (wiz.advanced && wiz.advanced[k] !== undefined) preserved[k] = wiz.advanced[k];
          }
          wiz.advanced = preserved;
          if (wiz.preflightData) {
            wiz.preflightData = {
              ...wiz.preflightData,
              perf_config: { ...wiz.preflightData.perf_config, ...p, ...preserved },
            };
          }
          wiz.render();
          wiz.runPreflightAndProceed({ silentRefresh: true });
        },
      })
    )
  );

  const rConc = Number(effConf.reader_concurrency || 4);
  const wConc = Number(effConf.writer_concurrency || 8);
  const memText = formatMemoryCompact(effConf.memory_budget_mb || 1024);
  let specText = `${rConc} 读 · ${wConc} 写 · ${memText}`;
  if (jobMode === "csv_import") {
    specText = `${wConc} 路写 · ${memText}`;
  } else if (jobMode === "export" || jobMode === "csv_export") {
    specText = `${rConc} 路读 · ${memText}`;
  }
  if (effConf.disk_spill_enabled && jobMode !== "csv_export") {
    specText += " · 盘中转";
  }

  return el(
    "div",
    { className: "dm-card dm-perf-bar" },
    el("span", { className: "dm-title-sm", text: "性能档位" }),
    el(
      "div",
      { className: "dm-perf-bar-right" },
      perfSeg,
      el("span", { className: "dm-perf-spec tnum", text: specText }),
      el("button", {
        type: "button",
        className: "mac-btn",
        style: { padding: "4px 10px", fontSize: "12px" },
        text: "高级调优 ›",
        onClick: () =>
          openAdvancedSheet({
            advanced: { ...(pf?.perf_config || {}), ...(wiz.advanced || {}) },
            jobMode,
            onSave: (nextAdv) => {
              wiz.advanced = nextAdv;
              if (wiz.preflightData) {
                wiz.preflightData = {
                  ...wiz.preflightData,
                  perf_config: { ...(wiz.preflightData.perf_config || {}), ...nextAdv },
                };
              }
              wiz.render();
              wiz.runPreflightAndProceed({ silentRefresh: true });
            },
          }),
      })
    )
  );
}
