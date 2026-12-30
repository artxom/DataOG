/**
 * Apple HIG 通用 CSV 交互组件与格式化工具 (views/csv_components.js)
 * - 100% 零 innerHTML，纯 /js/core/dom.js 节点构造
 * - SearchableTableCombobox：不丢焦点、按 Schema 分组、键盘上下回车导航、底部快捷新建表
 * - SearchableColumnCombobox：支持宽表快速搜索目标列、高亮 PK / * / 分区、弱化已映射列防重复
 */

import { clearEl, el } from "/js/core/dom.js";

const SVG_NS = "http://www.w3.org/2000/svg";

export function svgEl(tag, attrs = {}, children = []) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v !== undefined && v !== null) node.setAttribute(k, String(v));
  }
  for (const ch of children) {
    if (ch) node.appendChild(ch);
  }
  return node;
}

export function fmtRows(n) {
  const num = Number(n || 0);
  if (!Number.isFinite(num)) return "0";
  if (num >= 100000000) return `${(num / 100000000).toFixed(2)} 亿`;
  if (num >= 10000) return `${(num / 10000).toFixed(num >= 1000000 ? 0 : 1)} 万`;
  return num.toLocaleString();
}

export function fmtSpeed(mbPerSec) {
  const v = Number(mbPerSec || 0);
  if (!Number.isFinite(v) || v <= 0) return "0.0 MB/s";
  if (v < 0.1) return `${(v * 1024).toFixed(1)} KB/s`;
  if (v < 10) return `${v.toFixed(2)} MB/s`;
  return `${v.toFixed(1)} MB/s`;
}

export function fmtBytes(n) {
  const b = Number(n || 0);
  if (!Number.isFinite(b) || b <= 0) return "0 B";
  if (b >= 1024 * 1024 * 1024) return `${(b / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  if (b >= 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(1)} MB`;
  if (b >= 1024) return `${(b / 1024).toFixed(1)} KB`;
  return `${Math.round(b)} B`;
}

export function fmtDuration(ms) {
  const sec = Math.max(0, Math.floor(Number(ms || 0) / 1000));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  if (h > 0) {
    return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

export function stripCsvPrefix(name) {
  const s = String(name || "");
  return s.startsWith("csv.") ? s.slice(4) : s;
}

export function formatConnOptionLabel(c) {
  const name = String(c.name || c.connection_id || "");
  const dbType = String(c.db_type || "").trim();
  const hasType = dbType && name.toLowerCase().includes(dbType.toLowerCase());
  const base = hasType || !dbType ? name : `${name} (${dbType})`;
  return `${base} · ${c.env_tier || "未定级"}${c.write_locked ? " 🔒" : ""}`;
}

export function shortEngineLabel(raw) {
  const txt = String(raw || "");
  if (!txt) return "内置通道";
  if (txt.includes("降级")) return "内置降级";
  if (txt.includes("Tier 0") || txt.includes("库内直传")) return "库内直传";
  if (txt.includes("COPY TO STDOUT") || txt.includes("dws_zero_parse_copy_out")) return "DWS COPY OUT";
  if (txt.includes("dws_transcode_copy_out")) return "DWS 转码导出";
  if (txt.includes("inceptor_columnar_csv_export")) return "Inceptor 列式";
  if (txt.includes("Rust") && txt.includes("CSV") && txt.includes("COPY")) return "Rust CSV COPY";
  if (txt.includes("Rust") && txt.includes("CSV")) return "Rust CSV 极速";
  if (txt.includes("Rust") && txt.includes("COPY")) return "Rust COPY";
  if (txt.includes("Rust") && txt.includes("Inceptor")) return "Rust Inceptor";
  if (txt.includes("Rust") && txt.includes("Stream Load")) return "Rust Stream";
  if (txt.includes("Rust")) return "Rust 极速";
  if (txt.includes("CSV") && txt.includes("COPY")) return "CSV COPY";
  if (txt.includes("CSV")) return "CSV 极速";
  if (txt.includes("JDBC")) return "JDBC Batch";
  if (txt.includes("Stream Load")) return "Stream Load";
  if (txt.includes("归档")) return "原子归档";
  return txt.length > 12 ? "内置通道" : txt;
}

export function formatSpeedRouteLabel(route) {
  if (!route) return { label: "内置通道", tone: "info", zeroParse: false };
  const rm = String(route.route_mode || "").toLowerCase();
  const hw = String(route.highway || "");
  const isRust = String(route.engine || "").toLowerCase() === "rust_sidecar" || hw.includes("Rust");
  const zp = Boolean(route.zero_parse) || rm.includes("zero_parse");

  if (rm === "dws_zero_parse_copy_out") {
    return { label: "⚡ DWS 零解析 COPY TO STDOUT", tone: "ok", zeroParse: true };
  }
  if (rm === "dws_transcode_copy_out") {
    return { label: "⚡ DWS 多核转码 COPY OUT", tone: "info", zeroParse: false };
  }
  if (rm === "inceptor_columnar_csv_export") {
    return { label: "⚡ Inceptor 列式高速流", tone: "ok", zeroParse: false };
  }
  if (rm === "mysql_streaming_csv_export" || rm === "sqlite_streaming_csv_export") {
    return { label: "⚡ Rust 流式导出", tone: "ok", zeroParse: false };
  }
  if (rm === "builtin_copy_export") {
    return { label: "内置 COPY OUT", tone: "info", zeroParse: false };
  }
  if (rm === "builtin_streaming_csv_export") {
    return { label: "内置流式导出", tone: "info", zeroParse: false };
  }
  if (rm === "dws_zero_parse_copy_in" || (zp && hw.includes("COPY"))) {
    return { label: "⚡ DWS 零解析并行 COPY", tone: "ok", zeroParse: true };
  }
  if (rm === "dws_multicore_copy_in" || (isRust && hw.includes("COPY"))) {
    return { label: "⚡ DWS 多核解析 COPY", tone: "info", zeroParse: false };
  }
  if (rm.includes("inceptor") || (isRust && hw.includes("Inceptor"))) {
    return { label: "⚡ Inceptor 多核超向量", tone: "ok", zeroParse: false };
  }
  if (isRust && hw) {
    const clean = hw.replace(/^Tier\s*\d+\s*·\s*/i, "").trim();
    return { label: `⚡ ${clean}`, tone: zp ? "ok" : "info", zeroParse: zp };
  }
  if (hw) {
    const clean = hw.replace(/^Tier\s*\d+\s*·\s*/i, "").trim();
    return { label: clean, tone: hw.includes("降级") ? "uat" : "info", zeroParse: zp };
  }
  return { label: isRust ? "⚡ Rust 极速通道" : "内置高速通道", tone: isRust ? "ok" : "info", zeroParse: zp };
}

export function formatEncodingLabel(enc) {
  const e = String(enc || "utf-8-bom").toLowerCase();
  if (e === "utf-8-bom" || e === "utf-8-sig") return "UTF-8 BOM";
  if (e === "utf-8" || e === "utf8") return "UTF-8";
  if (e === "gb18030" || e === "gbk") return "GB18030";
  if (e === "utf-16le" || e === "utf16le") return "UTF-16LE";
  if (e === "latin1") return "Latin1";
  return e.toUpperCase();
}

export function formatDelimiterLabel(delim) {
  if (delim === "\t" || delim === "\\t") return "Tab";
  if (delim === "|") return "竖线 (|)";
  if (delim === ";") return "分号 (;)";
  if (delim === ":") return "冒号 (:)";
  if (delim === "\x01" || delim === "\\x01") return "Hive \\x01";
  if (delim === "," || !delim) return "逗号 (,)";
  return String(delim);
}

export function summarizeCsvExportTweaks(opts = {}) {
  const parts = [];
  if (opts.delimiter && opts.delimiter !== ",") {
    parts.push(`${formatDelimiterLabel(opts.delimiter)}分隔`);
  }
  if (opts.include_header === false) {
    parts.push("无表头");
  }
  if (opts.null_token) {
    parts.push(`NULL→${opts.null_token}`);
  }
  if (opts.quote_char && opts.quote_char !== '"') {
    parts.push(`引号 ${opts.quote_char}`);
  } else if (opts.quote_char === "") {
    parts.push("无引号");
  }
  if (String(opts.line_ending || "lf").toLowerCase() === "crlf") {
    parts.push("CRLF");
  }
  const sr = Number(opts.split_rows || 0);
  if (sr > 0) {
    parts.push(`每 ${fmtRows(sr)} 行分卷`);
  }
  if (opts.overwrite_policy === "overwrite") {
    parts.push("原子覆盖");
  }
  return parts;
}

export function suggestExportFilename(baseName, compression = "none") {
  const raw = String(baseName || "export").trim() || "export";
  let clean = raw.replace(/[\\/:*?"<>|]+/g, "_");
  const isGz = String(compression || "none").toLowerCase() === "gzip";
  if (isGz) {
    if (!clean.toLowerCase().endsWith(".csv.gz")) {
      clean = clean.replace(/\.csv$/i, "").replace(/\.gz$/i, "") + ".csv.gz";
    }
  } else {
    if (clean.toLowerCase().endsWith(".csv.gz")) {
      clean = clean.slice(0, -3);
    } else if (!clean.toLowerCase().endsWith(".csv")) {
      clean += ".csv";
    }
  }
  return clean;
}

export function makeFileDropIcon() {
  return svgEl(
    "svg",
    {
      width: "28",
      height: "28",
      viewBox: "0 0 24 24",
      fill: "none",
      stroke: "currentColor",
      "stroke-width": "1.6",
      "stroke-linecap": "round",
      "stroke-linejoin": "round",
      class: "dm-csv-drop-icon",
    },
    [
      svgEl("path", { d: "M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" }),
      svgEl("polyline", { points: "14 2 14 8 20 8" }),
      svgEl("path", { d: "M12 18v-6" }),
      svgEl("path", { d: "M9.5 14.5 12 12l2.5 2.5" }),
    ]
  );
}

export function makeFileBadgeIcon() {
  return svgEl(
    "svg",
    {
      width: "18",
      height: "18",
      viewBox: "0 0 24 24",
      fill: "none",
      stroke: "currentColor",
      "stroke-width": "1.8",
      "stroke-linecap": "round",
      "stroke-linejoin": "round",
    },
    [
      svgEl("path", { d: "M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" }),
      svgEl("polyline", { points: "14 2 14 8 20 8" }),
      svgEl("line", { x1: "8", y1: "13", x2: "16", y2: "13" }),
      svgEl("line", { x1: "8", y1: "17", x2: "13", y2: "17" }),
    ]
  );
}

/**
 * 统一的可搜索目标表 Combobox（不丢失焦点、按 Schema 分组、键盘导航、底部快捷新建表）
 */
export function createSearchableTableCombobox({
  schemas = [],
  tables = [],
  selectedSchema = "",
  selectedTable = "",
  loading = false,
  truncated = false,
  placeholder = "搜索或选择目标表...",
  onSchemaFilterChange = null,
  onRemoteSearch = null,
  onSelect = null,
  onQuickCreate = null,
}) {
  let open = false;
  let query = "";
  let activeSchema = selectedSchema || "";
  let activeIdx = 0;
  let debounceTimer = null;

  const wrap = el("div", { className: "dm-combobox" });
  const schemaPills = schemas.length > 1 ? ["", ...schemas] : schemas;

  const currentDisplay = selectedTable
    ? activeSchema && schemas.length > 1
      ? `${activeSchema}.${selectedTable}`
      : selectedTable
    : "";

  const input = el("input", {
    type: "text",
    className: "mac-input mono dm-combobox-input",
    placeholder,
    value: currentDisplay,
    role: "combobox",
    "aria-expanded": "false",
    "aria-autocomplete": "list",
  });

  const chevron = el("span", { className: "dm-combobox-chevron", text: "⌄" });
  const inputBox = el("div", { className: "dm-combobox-field" }, input, chevron);
  const popover = el("div", { className: "dm-combobox-popover", style: { display: "none" } });
  const schemaBar = el("div", { className: "dm-combobox-schemas" });
  const listHost = el("div", { className: "dm-combobox-list" });
  popover.append(schemaBar, listHost);
  wrap.append(inputBox, popover);

  let flatItems = [];

  const closePopover = (restoreValue = true) => {
    if (!open) return;
    open = false;
    popover.style.display = "none";
    input.setAttribute("aria-expanded", "false");
    if (restoreValue) {
      input.value = currentDisplay;
      query = "";
    }
    document.removeEventListener("mousedown", onOutsideClick, true);
  };

  const onOutsideClick = (e) => {
    if (!wrap.contains(e.target)) {
      closePopover(true);
    }
  };

  const renderSchemaBar = () => {
    clearEl(schemaBar);
    if (schemas.length <= 1) {
      schemaBar.style.display = "none";
      return;
    }
    schemaBar.style.display = "flex";
    for (const sch of schemaPills.slice(0, 12)) {
      const label = sch || "全部 Schema";
      schemaBar.appendChild(
        el("button", {
          type: "button",
          className: `dm-combobox-sch-pill ${activeSchema === sch ? "is-active" : ""}`.trim(),
          text: label,
          onMouseDown: (e) => {
            e.preventDefault();
            activeSchema = sch;
            activeIdx = 0;
            renderSchemaBar();
            renderList();
            onSchemaFilterChange?.(sch);
          },
        })
      );
    }
  };

  const renderList = () => {
    clearEl(listHost);
    flatItems = [];
    const q = query.trim().toLowerCase();

    const filtered = (tables || []).filter((t) => {
      if (activeSchema && String(t.schema_name || "").toLowerCase() !== activeSchema.toLowerCase()) {
        return false;
      }
      if (q) {
        const full = `${t.schema_name || ""}.${t.table_name || ""}`.toLowerCase();
        return full.includes(q);
      }
      return true;
    });

    if (loading && !filtered.length) {
      listHost.appendChild(el("div", { className: "dm-combobox-empty", text: "正在加载目标表目录..." }));
      return;
    }

    // Group by schema
    const groups = new Map();
    for (const t of filtered.slice(0, 120)) {
      const sch = String(t.schema_name || "main");
      if (!groups.has(sch)) groups.set(sch, []);
      groups.get(sch).push(t);
    }

    const showGroupHeaders = groups.size > 1 || (!activeSchema && schemas.length > 1);
    for (const [sch, items] of groups.entries()) {
      if (showGroupHeaders) {
        listHost.appendChild(el("div", { className: "dm-combobox-group mono", text: sch }));
      }
      for (const t of items) {
        const idx = flatItems.length;
        const isSelected =
          selectedTable &&
          String(t.table_name || "").toLowerCase() === selectedTable.toLowerCase() &&
          (!selectedSchema || String(t.schema_name || "").toLowerCase() === selectedSchema.toLowerCase());
        flatItems.push({ kind: "table", schema: sch, table: t.table_name });
        const opt = el(
          "button",
          {
            type: "button",
            className: `dm-combobox-opt ${idx === activeIdx ? "is-focused" : ""} ${isSelected ? "is-selected" : ""}`.trim(),
            onMouseDown: (e) => {
              e.preventDefault();
              closePopover(false);
              onSelect?.(sch, t.table_name);
            },
            onMouseEnter: () => {
              activeIdx = idx;
              syncFocusClass();
            },
          },
          el("span", { className: "mono dm-combobox-opt-name", text: t.table_name }),
          el(
            "span",
            { className: "dm-combobox-opt-meta" },
            !showGroupHeaders && sch ? el("span", { className: "mono dm-muted", text: sch }) : null,
            isSelected ? el("span", { className: "dm-combobox-check", text: "✓" }) : null
          )
        );
        listHost.appendChild(opt);
      }
    }

    const exactExists =
      q &&
      filtered.some((t) => String(t.table_name || "").toLowerCase() === q);

    if (!filtered.length && !q) {
      listHost.appendChild(el("div", { className: "dm-combobox-empty", text: "当前 Schema 暂无已有表" }));
    }

    if (q && !exactExists && onQuickCreate) {
      const createIdx = flatItems.length;
      const cleanNewName = query.trim().replace(/^.+\./, "");
      flatItems.push({ kind: "create", schema: activeSchema || schemas[0] || "", table: cleanNewName });
      listHost.appendChild(
        el(
          "button",
          {
            type: "button",
            className: `dm-combobox-opt dm-combobox-create ${createIdx === activeIdx ? "is-focused" : ""}`.trim(),
            onMouseDown: (e) => {
              e.preventDefault();
              closePopover(false);
              onQuickCreate(activeSchema || schemas[0] || "", cleanNewName);
            },
            onMouseEnter: () => {
              activeIdx = createIdx;
              syncFocusClass();
            },
          },
          el("span", { text: `＋ 新建表 "${cleanNewName}"` }),
          el("span", { className: "dm-tag dm-tag-info", text: "自动建表" })
        )
      );
    }
  };

  const syncFocusClass = () => {
    const btns = listHost.querySelectorAll(".dm-combobox-opt");
    btns.forEach((b, i) => b.classList.toggle("is-focused", i === activeIdx));
  };

  const openPopover = () => {
    if (open) return;
    open = true;
    activeIdx = 0;
    popover.style.display = "flex";
    input.setAttribute("aria-expanded", "true");
    renderSchemaBar();
    renderList();
    document.addEventListener("mousedown", onOutsideClick, true);
  };

  input.addEventListener("focus", () => {
    input.select();
    openPopover();
  });

  input.addEventListener("click", () => {
    openPopover();
  });

  input.addEventListener("input", (e) => {
    query = e.target.value;
    activeIdx = 0;
    if (!open) openPopover();
    else renderList();

    if (truncated && onRemoteSearch) {
      if (debounceTimer) clearTimeout(debounceTimer);
      debounceTimer = setTimeout(() => {
        debounceTimer = null;
        onRemoteSearch(activeSchema, query.trim(), (nextTables) => {
          if (Array.isArray(nextTables)) {
            tables = nextTables;
            if (open) renderList();
          }
        });
      }, 180);
    }
  });

  input.addEventListener("keydown", (e) => {
    if (!open && (e.key === "ArrowDown" || e.key === "Enter")) {
      openPopover();
      return;
    }
    if (!open) return;
    if (e.key === "Escape") {
      e.preventDefault();
      closePopover(true);
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      if (flatItems.length) {
        activeIdx = (activeIdx + 1) % flatItems.length;
        syncFocusClass();
      }
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      if (flatItems.length) {
        activeIdx = (activeIdx - 1 + flatItems.length) % flatItems.length;
        syncFocusClass();
      }
    } else if (e.key === "Enter") {
      e.preventDefault();
      const picked = flatItems[activeIdx];
      if (!picked) return;
      closePopover(false);
      if (picked.kind === "create") {
        onQuickCreate?.(picked.schema, picked.table);
      } else {
        onSelect?.(picked.schema, picked.table);
      }
    }
  });

  return wrap;
}

/**
 * 可搜索目标列选择器（支持 100+ 列宽表快速检索、显示类型与 PK / NOT NULL / 分区 徽章）
 */
export function createTargetColumnCombobox({
  targetColumns = [],
  partKeySet = new Set(),
  usedColumns = new Set(),
  currentValue = "",
  onChange = null,
}) {
  let open = false;
  let query = "";
  let activeIdx = 0;

  const curLow = String(currentValue || "").toLowerCase();
  const curMeta = targetColumns.find((tc) => String(tc.column_name || "").toLowerCase() === curLow) || null;
  const isPart = curLow && partKeySet.has(curLow);

  const wrap = el("div", { className: "dm-col-combo" });

  const triggerLeft = el("div", { className: "dm-col-combo-val" });
  if (currentValue) {
    triggerLeft.appendChild(el("span", { className: "mono dm-col-combo-name", text: currentValue }));
    if (curMeta?.data_type) {
      triggerLeft.appendChild(el("span", { className: "mono dm-col-type-chip", text: curMeta.data_type }));
    }
    if (isPart) {
      triggerLeft.appendChild(el("span", { className: "dm-col-flag is-part", text: "分区" }));
    } else if (curMeta?.is_primary_key) {
      triggerLeft.appendChild(el("span", { className: "dm-col-flag is-pk", text: "PK" }));
    } else if (curMeta?.is_not_null) {
      triggerLeft.appendChild(el("span", { className: "dm-col-flag is-req", text: "*" }));
    }
  } else {
    triggerLeft.appendChild(el("span", { className: "dm-muted", text: "— 忽略此列 —" }));
  }

  const trigger = el(
    "button",
    {
      type: "button",
      className: `dm-col-combo-trigger ${currentValue ? "" : "is-empty"}`.trim(),
      role: "combobox",
      "aria-expanded": "false",
      "aria-label": currentValue ? `目标列 ${currentValue}` : "选择目标列或忽略",
    },
    triggerLeft,
    el("span", { className: "dm-combobox-chevron", text: "⌄" })
  );

  const popover = el("div", { className: "dm-combobox-popover dm-col-combo-pop", style: { display: "none" } });
  const searchInp = el("input", {
    type: "text",
    className: "mac-input dm-col-combo-search",
    placeholder: "搜索目标列...",
  });
  const listHost = el("div", { className: "dm-combobox-list" });
  popover.append(searchInp, listHost);
  wrap.append(trigger, popover);

  let flatVals = [];

  const closePopover = () => {
    if (!open) return;
    open = false;
    popover.style.display = "none";
    trigger.setAttribute("aria-expanded", "false");
    document.removeEventListener("mousedown", onOutside, true);
  };

  const onOutside = (e) => {
    if (!wrap.contains(e.target)) closePopover();
  };

  const syncFocus = () => {
    const btns = listHost.querySelectorAll(".dm-combobox-opt");
    btns.forEach((b, i) => b.classList.toggle("is-focused", i === activeIdx));
  };

  const renderList = () => {
    clearEl(listHost);
    flatVals = [];
    const q = query.trim().toLowerCase();

    if (!q) {
      flatVals.push("");
      listHost.appendChild(
        el(
          "button",
          {
            type: "button",
            className: `dm-combobox-opt ${activeIdx === 0 ? "is-focused" : ""} ${!currentValue ? "is-selected" : ""}`.trim(),
            onMouseDown: (e) => {
              e.preventDefault();
              closePopover();
              onChange?.("");
            },
            onMouseEnter: () => {
              activeIdx = 0;
              syncFocus();
            },
          },
          el("span", { className: "dm-muted", text: "— 忽略此列 —" }),
          !currentValue ? el("span", { className: "dm-combobox-check", text: "✓" }) : null
        )
      );
    }

    const filtered = targetColumns.filter((tc) => {
      if (!q) return true;
      const hay = `${tc.column_name || ""} ${tc.data_type || ""}`.toLowerCase();
      return hay.includes(q);
    });

    for (const tc of filtered) {
      const cn = String(tc.column_name || "");
      const low = cn.toLowerCase();
      const idx = flatVals.length;
      const isSelected = curLow === low;
      const isUsedElsewhere = !isSelected && usedColumns.has(low);
      flatVals.push(cn);

      const flags = [];
      if (partKeySet.has(low)) flags.push(el("span", { className: "dm-col-flag is-part", text: "分区" }));
      else if (tc.is_primary_key) flags.push(el("span", { className: "dm-col-flag is-pk", text: "PK" }));
      else if (tc.is_not_null) flags.push(el("span", { className: "dm-col-flag is-req", text: "*" }));
      if (isUsedElsewhere) flags.push(el("span", { className: "dm-col-flag is-used", text: "已映" }));

      listHost.appendChild(
        el(
          "button",
          {
            type: "button",
            className: `dm-combobox-opt ${idx === activeIdx ? "is-focused" : ""} ${isSelected ? "is-selected" : ""} ${isUsedElsewhere ? "is-dim" : ""}`.trim(),
            onMouseDown: (e) => {
              e.preventDefault();
              closePopover();
              onChange?.(cn);
            },
            onMouseEnter: () => {
              activeIdx = idx;
              syncFocus();
            },
          },
          el(
            "span",
            { className: "dm-col-combo-opt-l" },
            el("span", { className: "mono dm-combobox-opt-name", text: cn }),
            ...flags
          ),
          el(
            "span",
            { className: "dm-combobox-opt-meta" },
            el("span", { className: "mono dm-muted", style: { fontSize: "11px" }, text: tc.data_type || "" }),
            isSelected ? el("span", { className: "dm-combobox-check", text: "✓" }) : null
          )
        )
      );
    }

    if (!flatVals.length) {
      listHost.appendChild(el("div", { className: "dm-combobox-empty", text: "无匹配目标列" }));
    }
  };

  trigger.addEventListener("click", () => {
    if (open) {
      closePopover();
      return;
    }
    open = true;
    query = "";
    searchInp.value = "";
    activeIdx = 0;
    popover.style.display = "flex";
    trigger.setAttribute("aria-expanded", "true");
    // 智能判定向上/向下展开，避免被容器底部裁切
    const rect = trigger.getBoundingClientRect();
    const spaceBelow = window.innerHeight - rect.bottom;
    popover.classList.toggle("is-above", spaceBelow < 240 && rect.top > 240);
    renderList();
    document.addEventListener("mousedown", onOutside, true);
    setTimeout(() => searchInp.focus(), 0);
  });

  searchInp.addEventListener("input", (e) => {
    query = e.target.value;
    activeIdx = 0;
    renderList();
  });

  searchInp.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      e.preventDefault();
      closePopover();
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      if (flatVals.length) {
        activeIdx = (activeIdx + 1) % flatVals.length;
        syncFocus();
      }
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      if (flatVals.length) {
        activeIdx = (activeIdx - 1 + flatVals.length) % flatVals.length;
        syncFocus();
      }
    } else if (e.key === "Enter") {
      e.preventDefault();
      if (activeIdx >= 0 && activeIdx < flatVals.length) {
        const picked = flatVals[activeIdx];
        closePopover();
        onChange?.(picked);
      }
    }
  });

  return wrap;
}
