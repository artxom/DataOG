/**
 * CSV 导入/导出专属 Apple Sheets 模态弹窗集 (views/csv_sheets.js)
 * 严格使用 /js/core/dom.js (el / clearEl) 与 /js/ui/modal.js (Modal)，零 innerHTML。
 */

import { clearEl, el } from "/js/core/dom.js";
import { Modal } from "/js/ui/modal.js";
import { Toast } from "/js/ui/toast.js";
import { migratorApi } from "../api.js";
import {
  fmtBytes,
  fmtRows,
  formatDelimiterLabel,
  formatEncodingLabel,
  formatSpeedRouteLabel,
} from "./csv_components.js";

/**
 * CSV 导入解析设置 Apple Sheet（附实时 3 行迷你样本预览）
 */
export function openCsvFormatSheet({ item, onApply }) {
  if (!item) return;
  const draft = {
    encoding: item.csv_options?.encoding || "auto",
    delimiter: item.csv_options?.delimiter || "auto",
    quote_char: item.csv_options?.quote_char ?? '"',
    escape_char: item.csv_options?.escape_char || "",
    has_header: item.csv_options?.has_header ?? null,
    skip_rows: Number(item.csv_options?.skip_rows || 0),
    empty_as_null: item.csv_options?.empty_as_null !== false,
    trim_whitespace: Boolean(item.csv_options?.trim_whitespace),
    compression: item.csv_options?.compression || "auto",
  };

  let latestInfo = item.csv_info || null;
  let previewSeq = 0;
  let previewLoading = false;
  let previewErr = "";

  const previewHost = el("div", { className: "dm-mini-preview-host" });

  const renderMiniPreview = () => {
    clearEl(previewHost);
    if (previewLoading) {
      previewHost.appendChild(
        el("div", { className: "dm-muted", style: { padding: "14px", textAlign: "center" }, text: "正在实时重新解析样本..." })
      );
      return;
    }
    if (previewErr) {
      previewHost.appendChild(
        el("div", {
          className: "dm-muted",
          style: { padding: "12px", color: "var(--status-danger)" },
          text: `解析异常：${previewErr}`,
        })
      );
      return;
    }
    const cols = Array.isArray(latestInfo?.columns) ? latestInfo.columns : [];
    const rows = (Array.isArray(latestInfo?.sample_rows) ? latestInfo.sample_rows : []).slice(0, 3);
    if (!cols.length) {
      previewHost.appendChild(el("div", { className: "dm-muted", style: { padding: "12px" }, text: "暂无预览样本" }));
      return;
    }
    const thead = el(
      "thead",
      {},
      el(
        "tr",
        {},
        ...cols.slice(0, 10).map((c) => el("th", { className: "mono", text: c.column_name || "" }))
      )
    );
    const tbody = el(
      "tbody",
      {},
      ...rows.map((r) =>
        el(
          "tr",
          {},
          ...cols.slice(0, 10).map((_c, idx) => {
            const v = Array.isArray(r) ? r[idx] : null;
            if (v === null || v === undefined) {
              return el("td", { className: "mono dm-csv-null", text: "NULL" });
            }
            const s = String(v);
            return el("td", {
              className: "mono",
              title: s.length > 26 ? s : "",
              text: s.length > 26 ? `${s.slice(0, 26)}…` : s,
            });
          })
        )
      )
    );
    previewHost.appendChild(
      el(
        "div",
        { className: "dm-card dm-diag-table-wrap", style: { maxHeight: "150px", overflow: "auto" } },
        el("table", { className: "dm-diag-table" }, thead, tbody)
      )
    );
  };

  const refreshLivePreview = () => {
    const fpath = String(item.file_path || "").trim();
    if (!fpath) return;
    const seq = ++previewSeq;
    previewLoading = true;
    previewErr = "";
    renderMiniPreview();
    migratorApi
      .inspectCsv({
        file_path: fpath,
        encoding: draft.encoding,
        delimiter: draft.delimiter,
        quote_char: draft.quote_char,
        escape_char: draft.escape_char,
        has_header: draft.has_header,
        skip_rows: draft.skip_rows,
        empty_as_null: draft.empty_as_null,
        trim_whitespace: draft.trim_whitespace,
        compression: draft.compression,
      })
      .then((res) => {
        if (seq !== previewSeq) return;
        latestInfo = res.csv || res;
        previewLoading = false;
        renderMiniPreview();
      })
      .catch((err) => {
        if (seq !== previewSeq) return;
        previewLoading = false;
        previewErr = err.message || "解析失败";
        renderMiniPreview();
      });
  };

  const makeSelect = (options, current, onChange) =>
    el(
      "select",
      {
        className: "mac-input mono",
        style: { width: "160px", padding: "4px 8px", fontSize: "12px" },
        onChange: (e) => {
          onChange(e.target.value);
          refreshLivePreview();
        },
      },
      options.map(([v, l]) => el("option", { value: v, selected: String(current) === String(v), text: l }))
    );

  const makeSwitch = (initial, onChange) => {
    let val = Boolean(initial);
    const sw = el("button", {
      type: "button",
      className: `dm-switch ${val ? "is-on" : ""}`,
      onClick: () => {
        val = !val;
        sw.classList.toggle("is-on", val);
        onChange(val);
        refreshLivePreview();
      },
    });
    return sw;
  };

  const encSel = makeSelect(
    [
      ["auto", "自动识别"],
      ["utf-8", "UTF-8"],
      ["utf-8-sig", "UTF-8 BOM"],
      ["gb18030", "GB18030 / GBK"],
      ["utf-16le", "UTF-16LE"],
      ["latin1", "Latin1"],
    ],
    draft.encoding,
    (v) => {
      draft.encoding = v;
    }
  );

  const delimSel = makeSelect(
    [
      ["auto", "自动识别"],
      [",", "逗号 (,)"],
      ["\t", "制表符 (Tab)"],
      ["|", "竖线 (|)"],
      [";", "分号 (;)"],
      [":", "冒号 (:)"],
      ["\x01", "Hive \\x01"],
    ],
    draft.delimiter,
    (v) => {
      draft.delimiter = v;
    }
  );

  const quoteSel = makeSelect(
    [
      ['"', '双引号 (")'],
      ["'", "单引号 (')"],
      ["", "不解析引号"],
    ],
    draft.quote_char,
    (v) => {
      draft.quote_char = v;
    }
  );

  const escSel = makeSelect(
    [
      ["", "自动（同引号）"],
      ["\\", "反斜杠 (\\)"],
      ['"', '双引号 (")'],
    ],
    draft.escape_char,
    (v) => {
      draft.escape_char = v;
    }
  );

  const skipInp = el("input", {
    type: "number",
    min: "0",
    max: "1000",
    className: "mac-input mono tnum",
    value: String(draft.skip_rows),
    style: { width: "86px", padding: "4px 8px", fontSize: "12px", textAlign: "center" },
    onChange: (e) => {
      draft.skip_rows = Math.max(0, Number(e.target.value || 0));
      refreshLivePreview();
    },
  });

  const effectiveHeader =
    draft.has_header !== null && draft.has_header !== undefined
      ? Boolean(draft.has_header)
      : latestInfo?.has_header !== false;

  const settingsCard = el(
    "div",
    { className: "dm-card dm-list" },
    el("div", { className: "dm-row", style: { padding: "10px 14px" } }, el("span", { className: "dm-title-sm", text: "字符编码" }), encSel),
    el("div", { className: "dm-row", style: { padding: "10px 14px" } }, el("span", { className: "dm-title-sm", text: "列分隔符" }), delimSel),
    el("div", { className: "dm-row", style: { padding: "10px 14px" } }, el("span", { className: "dm-title-sm", text: "文本引号" }), quoteSel),
    el("div", { className: "dm-row", style: { padding: "10px 14px" } }, el("span", { className: "dm-title-sm", text: "转义字符" }), escSel),
    el(
      "div",
      { className: "dm-row", style: { padding: "10px 14px" } },
      el("span", { className: "dm-title-sm", text: "首行为列名" }),
      makeSwitch(effectiveHeader, (v) => {
        draft.has_header = v;
      })
    ),
    el("div", { className: "dm-row", style: { padding: "10px 14px" } }, el("span", { className: "dm-title-sm", text: "跳过前置行" }), skipInp),
    el(
      "div",
      { className: "dm-row", style: { padding: "10px 14px" } },
      el("span", { className: "dm-title-sm", text: "空字符串转 NULL" }),
      makeSwitch(draft.empty_as_null, (v) => {
        draft.empty_as_null = v;
      })
    ),
    el(
      "div",
      { className: "dm-row", style: { padding: "10px 14px" } },
      el("span", { className: "dm-title-sm", text: "去除首尾空格" }),
      makeSwitch(draft.trim_whitespace, (v) => {
        draft.trim_whitespace = v;
      })
    )
  );

  renderMiniPreview();

  Modal.open({
    title: `解析设置 · ${item.display_name || "CSV"}`,
    width: "min(620px, 94vw)",
    body: el(
      "div",
      { style: { display: "flex", flexDirection: "column", gap: "12px" } },
      settingsCard,
      el(
        "div",
        { style: { display: "flex", flexDirection: "column", gap: "6px" } },
        el(
          "div",
          { className: "dm-flex-between" },
          el("span", { className: "dm-title-sm", text: "实时样本预览（前 3 行）" }),
          el("span", { className: "dm-muted", text: "修改编码或分隔符后立即刷新" })
        ),
        previewHost
      )
    ),
    footer: [
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close("cancel") }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "应用设置",
        onClick: () => {
          onApply?.(draft, latestInfo);
          Modal.close("applied");
        },
      }),
    ],
  });
}

/**
 * 极速通道说明 Popover/Sheet（点击 Step 2 通道胶囊时按需展示）
 */
export function openSpeedRouteSheet({ route, mode = "csv_import" }) {
  const info = formatSpeedRouteLabel(route);
  const blockers = Array.isArray(route?.blockers) ? route.blockers.filter(Boolean) : [];
  const isRust = String(route?.engine || "").toLowerCase() === "rust_sidecar";

  const rows = [
    el(
      "div",
      { className: "dm-row" },
      el("span", { className: "dm-muted", text: "当前通道" }),
      el("span", { className: `dm-tag dm-tag-${info.tone}`, text: info.label })
    ),
    el(
      "div",
      { className: "dm-row" },
      el("span", { className: "dm-muted", text: "执行内核" }),
      el("span", { className: "dm-title-sm", text: isRust ? "Rust Sidecar 原生并发通道" : "内置 Python 流式通道" })
    ),
    el(
      "div",
      { className: "dm-row" },
      el("span", { className: "dm-muted", text: "零解析直通" }),
      el("span", {
        className: info.zeroParse ? "dm-tag dm-tag-ok" : "dm-tag dm-tag-muted",
        text: info.zeroParse ? "已开启（零内存拷贝）" : "未开启（多核流式处理）",
      })
    ),
  ];

  if (route?.reason) {
    rows.push(
      el(
        "div",
        { className: "dm-row", style: { flexDirection: "column", alignItems: "stretch", gap: "4px" } },
        el("span", { className: "dm-muted", text: "路由说明" }),
        el("div", { style: { fontSize: "12.5px", lineHeight: "1.5" }, text: route.reason })
      )
    );
  }

  const bodyNodes = [el("div", { className: "dm-card dm-list" }, ...rows)];

  if (blockers.length) {
    bodyNodes.push(
      el(
        "div",
        { className: "dm-warn-banner" },
        el("div", {
          className: "dm-title-sm",
          style: { color: "var(--status-warn)" },
          text: mode === "csv_export" ? "未走零解析直通的原因" : "未走零解析直灌的原因",
        }),
        el(
          "div",
          { className: "dm-chips" },
          ...blockers.map((b) => el("span", { className: "dm-chip", text: String(b) }))
        )
      )
    );
  }

  Modal.open({
    title: "传输通道与路由说明",
    width: "min(480px, 92vw)",
    body: el("div", { style: { display: "flex", flexDirection: "column", gap: "12px" } }, ...bodyNodes),
    footer: [
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "知道了",
        onClick: () => Modal.close("ok"),
      }),
    ],
  });
}

/**
 * 渐进披露：列脱敏规则选择器 Apple Sheet
 */
export function openMaskRulePickerSheet({ colName, currentRule = "none", maskRules = [], zeroParseNote = "", onSelect }) {
  const rules = maskRules.length
    ? maskRules
    : [
        { id: "none", label: "原样传输（不脱敏）" },
        { id: "phone_cn", label: "手机号脱敏" },
        { id: "id_card_cn", label: "身份证号脱敏" },
        { id: "bank_card", label: "银行卡号脱敏" },
        { id: "name_cn", label: "姓名脱敏" },
        { id: "email", label: "邮箱脱敏" },
        { id: "sha256", label: "SHA-256 哈希" },
      ];

  const list = el(
    "div",
    { className: "dm-card dm-list" },
    ...rules.map((r) => {
      const active = (currentRule || "none") === r.id;
      return el(
        "button",
        {
          type: "button",
          className: `dm-picker-row ${active ? "is-selected" : ""}`.trim(),
          onClick: () => {
            onSelect?.(r.id);
            Modal.close("picked");
          },
        },
        el(
          "div",
          { className: "dm-flex-row" },
          el("span", { className: "dm-title-sm", text: r.label }),
          r.example ? el("span", { className: "dm-muted mono", text: r.example }) : null
        ),
        active ? el("span", { className: "dm-combobox-check", text: "✓" }) : null
      );
    })
  );

  const nodes = [list];
  if (zeroParseNote) {
    nodes.push(el("div", { className: "dm-muted", style: { padding: "0 2px" }, text: zeroParseNote }));
  }

  Modal.open({
    title: `列脱敏规则 · ${colName}`,
    width: "min(420px, 90vw)",
    body: el("div", { style: { display: "flex", flexDirection: "column", gap: "10px" } }, ...nodes),
    footer: [
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close("cancel") }),
    ],
  });
}

/**
 * CSV 导入 Step 2 双 Tab 实时落地预览 Sheet（映射后落地预览 | 原始 CSV 样本）
 */
export function openCsvMappedPreviewSheet({ tablePlan, tgtConnId, writeMode, variables }) {
  let activeTab = "mapped"; // mapped | raw
  let loading = true;
  let errorMsg = "";
  let data = null;

  const seg = el("div", { className: "dm-seg" });
  const routeSlot = el("div", { className: "dm-flex-row" });
  const contentHost = el("div", { style: { display: "flex", flexDirection: "column", gap: "10px" } });

  const renderSeg = () => {
    clearEl(
      seg,
      ...[
        ["mapped", "映射后落地预览"],
        ["raw", "原始 CSV 样本"],
      ].map(([id, lbl]) =>
        el("button", {
          type: "button",
          className: `dm-seg-btn ${activeTab === id ? "is-active" : ""}`.trim(),
          text: lbl,
          onClick: () => {
            activeTab = id;
            renderSeg();
            renderBody();
          },
        })
      )
    );
  };

  const renderTable = (cols, rows, isMapped) => {
    if (!cols.length) {
      return el(
        "div",
        { className: "dm-card dm-card-pad dm-muted", style: { textAlign: "center" }, text: "当前无已映射列，请至少保留 1 列" }
      );
    }
    const thead = el(
      "thead",
      {},
      el(
        "tr",
        {},
        el("th", { className: "num", text: "#" }),
        ...cols.map((c) => {
          const name = isMapped ? c.name : c.column_name || c.name || "";
          const dtype = c.data_type || "";
          const tags = [];
          if (isMapped && c.derived) tags.push(el("span", { className: "dm-col-flag is-part", text: "常量" }));
          if (isMapped && c.masked) tags.push(el("span", { className: "dm-col-flag is-pk", text: "脱敏" }));
          if (isMapped && c.is_partition_key) tags.push(el("span", { className: "dm-col-flag is-part", text: "分区" }));
          return el(
            "th",
            {},
            el("div", { className: "dm-flex-row", style: { gap: "4px", flexWrap: "nowrap" } }, el("span", { className: "mono", style: { fontWeight: "600", color: "var(--os-text)" }, text: name }), ...tags),
            dtype ? el("div", { className: "mono", style: { fontSize: "10.5px", fontWeight: "400" }, text: dtype }) : null
          );
        })
      )
    );
    const tbody = el("tbody");
    if (!rows.length) {
      tbody.appendChild(
        el(
          "tr",
          {},
          el("td", {
            colSpan: String(cols.length + 1),
            className: "dm-muted",
            style: { textAlign: "center", padding: "24px" },
            text: "暂无样本数据行",
          })
        )
      );
    } else {
      rows.forEach((r, idx) => {
        const cells = [el("td", { className: "num dm-muted", text: String(idx + 1) })];
        for (let i = 0; i < cols.length; i += 1) {
          const v = Array.isArray(r) ? r[i] : null;
          if (v === null || v === undefined) {
            cells.push(el("td", { className: "mono dm-csv-null", text: "NULL" }));
          } else {
            const s = String(v);
            cells.push(
              el("td", {
                className: "mono",
                title: s.length > 44 ? s : "",
                text: s.length > 44 ? `${s.slice(0, 44)}…` : s,
              })
            );
          }
        }
        tbody.appendChild(el("tr", {}, ...cells));
      });
    }
    return el("div", { className: "dm-card dm-csv-preview-wrap" }, el("table", { className: "dm-diag-table" }, thead, tbody));
  };

  const renderBody = () => {
    clearEl(contentHost);
    clearEl(routeSlot);

    if (data?.route) {
      const rInfo = formatSpeedRouteLabel(data.route);
      routeSlot.appendChild(el("span", { className: `dm-tag dm-tag-${rInfo.tone}`, text: rInfo.label }));
    }

    if (loading) {
      contentHost.appendChild(
        el("div", { className: "dm-card dm-card-pad dm-muted", style: { textAlign: "center", padding: "28px" }, text: "正在计算映射、脱敏与常量落地预览..." })
      );
      return;
    }
    if (errorMsg) {
      contentHost.appendChild(
        el("div", { className: "dm-danger-banner" }, el("span", { style: { color: "var(--status-danger)" }, text: errorMsg }))
      );
      return;
    }

    if (activeTab === "mapped") {
      const warnings = Array.isArray(data?.warnings) ? data.warnings : [];
      if (warnings.length) {
        contentHost.appendChild(
          el(
            "div",
            { className: "dm-warn-banner" },
            ...warnings.map((w) => el("div", { style: { fontSize: "12px", color: "var(--status-warn)" }, text: `⚠ ${w}` }))
          )
        );
      }
      contentHost.appendChild(renderTable(data?.columns || [], data?.rows || [], true));
    } else {
      const rawCols = data?.raw_columns?.length ? data.raw_columns : tablePlan.csv_info?.columns || [];
      const rawRows = data?.raw_rows?.length ? data.raw_rows : tablePlan.csv_info?.sample_rows || [];
      contentHost.appendChild(renderTable(rawCols, rawRows, false));
    }
  };

  renderSeg();
  renderBody();

  migratorApi
    .previewMappedCsv({
      file_path: tablePlan.csv_path || "",
      csv_options: tablePlan.csv_options || {},
      tgt_conn_id: tgtConnId || "",
      tgt_schema: tablePlan.tgt_schema || "",
      tgt_table: tablePlan.tgt_table || "",
      write_mode: writeMode || "append",
      column_mappings: tablePlan.column_mappings || [],
      derived_columns: tablePlan.derived_columns || [],
      variables: variables || {},
      limit: 10,
    })
    .then((res) => {
      data = res;
      loading = false;
      renderBody();
    })
    .catch((err) => {
      loading = false;
      errorMsg = err.message || "生成映射落地预览失败";
      renderBody();
    });

  Modal.open({
    title: `落地结果预览 · ${tablePlan.tgt_table || tablePlan.src_table}`,
    width: "min(920px, 95vw)",
    body: el(
      "div",
      { style: { display: "flex", flexDirection: "column", gap: "12px" } },
      el("div", { className: "dm-flex-between" }, seg, routeSlot),
      contentHost
    ),
    footer: [
      el("button", { type: "button", className: "mac-btn mac-btn-primary", text: "关闭", onClick: () => Modal.close("ok") }),
    ],
  });
}

/**
 * CSV 导出「更多格式」Apple Sheet
 */
export function openCsvExportFormatSheet({ options, onApply }) {
  const draft = {
    encoding: options?.encoding || "utf-8-bom",
    delimiter: options?.delimiter || ",",
    include_header: options?.include_header !== false,
    null_token: options?.null_token ?? "",
    quote_char: options?.quote_char ?? '"',
    escape_char: options?.escape_char || "",
    line_ending: options?.line_ending || "lf",
    compression: options?.compression || "none",
    split_rows: Number(options?.split_rows || 0),
    overwrite_policy: options?.overwrite_policy || "rename",
  };

  const makeSelect = (items, current, onChange) =>
    el(
      "select",
      {
        className: "mac-input mono",
        style: { width: "178px", padding: "4px 8px", fontSize: "12px" },
        onChange: (e) => onChange(e.target.value),
      },
      items.map(([v, l]) => el("option", { value: v, selected: String(current) === String(v), text: l }))
    );

  const encSel = makeSelect(
    [
      ["utf-8-bom", "UTF-8 BOM (Excel 推荐)"],
      ["utf-8", "UTF-8 (标准)"],
      ["gb18030", "GB18030 / GBK"],
      ["utf-16le", "UTF-16LE"],
    ],
    draft.encoding,
    (v) => {
      draft.encoding = v;
    }
  );

  const delimSel = makeSelect(
    [
      [",", "逗号 (,)"],
      ["\t", "制表符 (Tab)"],
      ["|", "竖线 (|)"],
      [";", "分号 (;)"],
      [":", "冒号 (:)"],
      ["\x01", "Hive \\x01"],
    ],
    draft.delimiter,
    (v) => {
      draft.delimiter = v;
    }
  );

  const quoteSel = makeSelect(
    [
      ['"', '双引号 (")'],
      ["'", "单引号 (')"],
      ["", "不加引号"],
    ],
    draft.quote_char,
    (v) => {
      draft.quote_char = v;
    }
  );

  const nullInp = el("input", {
    type: "text",
    className: "mac-input mono",
    placeholder: "留空输出空串",
    value: draft.null_token,
    style: { width: "112px", padding: "4px 8px", fontSize: "12px" },
    onInput: (e) => {
      draft.null_token = e.target.value;
    },
  });

  const nullQuick = el(
    "div",
    { className: "dm-flex-row", style: { gap: "4px" } },
    ...[
      ["", "空串"],
      ["\\N", "\\N"],
      ["NULL", "NULL"],
    ].map(([tok, lbl]) =>
      el("button", {
        type: "button",
        className: "dm-key-pill",
        text: lbl,
        onClick: () => {
          draft.null_token = tok;
          nullInp.value = tok;
        },
      })
    )
  );

  const hdrSw = el("button", {
    type: "button",
    className: `dm-switch ${draft.include_header ? "is-on" : ""}`,
    onClick: () => {
      draft.include_header = !draft.include_header;
      hdrSw.classList.toggle("is-on", draft.include_header);
    },
  });

  const gzSw = el("button", {
    type: "button",
    className: `dm-switch ${draft.compression === "gzip" ? "is-on" : ""}`,
    onClick: () => {
      draft.compression = draft.compression === "gzip" ? "none" : "gzip";
      gzSw.classList.toggle("is-on", draft.compression === "gzip");
    },
  });

  const eolSeg = el("div", { className: "dm-seg" });
  const renderEol = () => {
    clearEl(
      eolSeg,
      ...[
        ["lf", "LF (\\n)"],
        ["crlf", "CRLF (\\r\\n)"],
      ].map(([id, lbl]) =>
        el("button", {
          type: "button",
          className: `dm-seg-btn ${draft.line_ending === id ? "is-active" : ""}`.trim(),
          text: lbl,
          onClick: () => {
            draft.line_ending = id;
            renderEol();
          },
        })
      )
    );
  };
  renderEol();

  const presetSplits = [0, 500000, 1000000];
  let splitMode = presetSplits.includes(draft.split_rows) ? String(draft.split_rows) : "custom";
  const splitSeg = el("div", { className: "dm-seg" });
  const splitCustomInp = el("input", {
    type: "number",
    min: "1000",
    step: "50000",
    className: "mac-input mono tnum",
    placeholder: "每卷行数",
    value: draft.split_rows > 0 ? String(draft.split_rows) : "200000",
    style: { width: "110px", padding: "4px 8px", fontSize: "12px", display: splitMode === "custom" ? "" : "none" },
    onInput: (e) => {
      draft.split_rows = Math.max(0, Number(e.target.value || 0));
    },
  });
  const renderSplit = () => {
    splitCustomInp.style.display = splitMode === "custom" ? "" : "none";
    clearEl(
      splitSeg,
      ...[
        ["0", "不拆分"],
        ["500000", "50 万行"],
        ["1000000", "100 万行"],
        ["custom", "自定义"],
      ].map(([id, lbl]) =>
        el("button", {
          type: "button",
          className: `dm-seg-btn ${splitMode === id ? "is-active" : ""}`.trim(),
          text: lbl,
          onClick: () => {
            splitMode = id;
            if (id === "custom") {
              draft.split_rows = Math.max(1000, Number(splitCustomInp.value || 200000));
            } else {
              draft.split_rows = Number(id);
            }
            renderSplit();
          },
        })
      )
    );
  };
  renderSplit();

  const owSeg = el("div", { className: "dm-seg" });
  const renderOw = () => {
    clearEl(
      owSeg,
      ...[
        ["rename", "自动重命名"],
        ["overwrite", "原子覆盖"],
      ].map(([id, lbl]) =>
        el("button", {
          type: "button",
          className: `dm-seg-btn ${draft.overwrite_policy === id ? "is-active" : ""}`.trim(),
          text: lbl,
          onClick: () => {
            draft.overwrite_policy = id;
            renderOw();
          },
        })
      )
    );
  };
  renderOw();

  const card = el(
    "div",
    { className: "dm-card dm-list" },
    el("div", { className: "dm-row", style: { padding: "10px 14px" } }, el("span", { className: "dm-title-sm", text: "字符编码" }), encSel),
    el("div", { className: "dm-row", style: { padding: "10px 14px" } }, el("span", { className: "dm-title-sm", text: "列分隔符" }), delimSel),
    el("div", { className: "dm-row", style: { padding: "10px 14px" } }, el("span", { className: "dm-title-sm", text: "首行输出列名" }), hdrSw),
    el(
      "div",
      { className: "dm-row", style: { padding: "10px 14px" } },
      el("span", { className: "dm-title-sm", text: "NULL 表示符" }),
      el("div", { className: "dm-flex-row", style: { gap: "6px" } }, nullQuick, nullInp)
    ),
    el("div", { className: "dm-row", style: { padding: "10px 14px" } }, el("span", { className: "dm-title-sm", text: "字段引号" }), quoteSel),
    el("div", { className: "dm-row", style: { padding: "10px 14px" } }, el("span", { className: "dm-title-sm", text: "换行符" }), eolSeg),
    el("div", { className: "dm-row", style: { padding: "10px 14px" } }, el("span", { className: "dm-title-sm", text: "Gzip 流式压缩 (.csv.gz)" }), gzSw),
    el(
      "div",
      { className: "dm-row", style: { padding: "10px 14px" } },
      el("span", { className: "dm-title-sm", text: "按行自动分卷" }),
      el("div", { className: "dm-flex-row", style: { gap: "6px" } }, splitSeg, splitCustomInp)
    ),
    el("div", { className: "dm-row", style: { padding: "10px 14px" } }, el("span", { className: "dm-title-sm", text: "同名文件策略" }), owSeg)
  );

  Modal.open({
    title: "CSV 导出格式设置",
    width: "min(580px, 94vw)",
    body: card,
    footer: [
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close("cancel") }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "应用格式",
        onClick: () => {
          onApply?.(draft);
          Modal.close("applied");
        },
      }),
    ],
  });
}

/**
 * CSV 导出样本预览 Sheet（支持静态结果或异步拉取）
 */
export function openCsvExportPreviewSheet({ title, initialTable = null, fetchPromise = null }) {
  let tableData = initialTable;
  let loading = Boolean(fetchPromise && !initialTable);
  let errMsg = "";

  const host = el("div", { style: { display: "flex", flexDirection: "column", gap: "12px" } });

  const render = () => {
    clearEl(host);
    if (loading) {
      host.appendChild(
        el("div", { className: "dm-card dm-card-pad dm-muted", style: { textAlign: "center", padding: "30px" }, text: "正在查询导出样本（最多 10 行）..." })
      );
      return;
    }
    if (errMsg) {
      host.appendChild(
        el("div", { className: "dm-danger-banner" }, el("span", { style: { color: "var(--status-danger)" }, text: errMsg }))
      );
      return;
    }
    if (!tableData) {
      host.appendChild(el("div", { className: "dm-card dm-card-pad dm-muted", text: "暂无预览数据" }));
      return;
    }

    const headers =
      Array.isArray(tableData.sample_headers) && tableData.sample_headers.length
        ? tableData.sample_headers
        : (tableData.columns || []).map((c) => c.column_name || "");
    const colMetaMap = new Map((tableData.columns || []).map((c) => [String(c.column_name || "").toLowerCase(), c]));
    const rows = Array.isArray(tableData.sample_rows) ? tableData.sample_rows : [];
    const rInfo = tableData.route ? formatSpeedRouteLabel(tableData.route) : null;

    host.appendChild(
      el(
        "div",
        { className: "dm-flex-between" },
        el(
          "div",
          { className: "dm-flex-row" },
          el("span", { className: "dm-tag dm-tag-info tnum", text: `${headers.length} 列` }),
          tableData.estimated_rows !== undefined && Number(tableData.estimated_rows) > 0
            ? el("span", { className: "dm-tag dm-tag-muted tnum", text: `约 ${fmtRows(tableData.estimated_rows)} 行` })
            : null,
          tableData.estimated_bytes > 0
            ? el("span", { className: "dm-tag dm-tag-muted tnum", text: `约 ${fmtBytes(tableData.estimated_bytes)}` })
            : null,
          rInfo ? el("span", { className: `dm-tag dm-tag-${rInfo.tone}`, text: rInfo.label }) : null
        ),
        el("span", { className: "dm-muted tnum", text: `前 ${rows.length} 行样本` })
      )
    );

    const thead = el(
      "thead",
      {},
      el(
        "tr",
        {},
        el("th", { className: "num", text: "#" }),
        ...headers.map((h) => {
          const meta = colMetaMap.get(String(h || "").toLowerCase());
          return el(
            "th",
            {},
            el("div", { className: "mono", style: { fontWeight: "600", color: "var(--os-text)" }, text: String(h || "") }),
            meta?.data_type ? el("div", { className: "mono", style: { fontSize: "10.5px", fontWeight: "400" }, text: meta.data_type }) : null
          );
        })
      )
    );
    const tbody = el("tbody");
    if (!rows.length) {
      tbody.appendChild(
        el(
          "tr",
          {},
          el("td", {
            colSpan: String(headers.length + 1),
            className: "dm-muted",
            style: { textAlign: "center", padding: "24px" },
            text: "当前条件下查询返回 0 行",
          })
        )
      );
    } else {
      rows.forEach((r, idx) => {
        const cells = [el("td", { className: "num dm-muted", text: String(idx + 1) })];
        for (let i = 0; i < headers.length; i += 1) {
          const v = Array.isArray(r) ? r[i] : null;
          if (v === null || v === undefined) {
            cells.push(el("td", { className: "mono dm-csv-null", text: "NULL" }));
          } else {
            const s = String(v);
            cells.push(
              el("td", {
                className: "mono",
                title: s.length > 44 ? s : "",
                text: s.length > 44 ? `${s.slice(0, 44)}…` : s,
              })
            );
          }
        }
        tbody.appendChild(el("tr", {}, ...cells));
      });
    }

    host.appendChild(
      el("div", { className: "dm-card dm-csv-preview-wrap" }, el("table", { className: "dm-diag-table" }, thead, tbody))
    );
  };

  render();

  if (fetchPromise) {
    fetchPromise
      .then((res) => {
        tableData = Array.isArray(res?.tables) ? res.tables[0] : res;
        loading = false;
        render();
      })
      .catch((err) => {
        loading = false;
        errMsg = err.message || "查询导出样本失败";
        render();
      });
  }

  Modal.open({
    title: `导出样本预览 · ${title || "CSV"}`,
    width: "min(900px, 95vw)",
    body: host,
    footer: [
      el("button", { type: "button", className: "mac-btn mac-btn-primary", text: "关闭", onClick: () => Modal.close("ok") }),
    ],
  });
}

/**
 * 快捷渲染 CSV 导出格式标签（用于回执和方案集）
 */
export function buildCsvFormatTags(meta = {}) {
  const tags = [];
  if (meta.encoding) {
    tags.push(el("span", { className: "dm-tag dm-tag-muted mono", text: formatEncodingLabel(meta.encoding) }));
  }
  if (meta.delimiter && meta.delimiter !== ",") {
    tags.push(el("span", { className: "dm-tag dm-tag-muted", text: formatDelimiterLabel(meta.delimiter) }));
  }
  if (String(meta.compression || "none").toLowerCase() === "gzip") {
    tags.push(el("span", { className: "dm-tag dm-tag-info mono", text: "GZIP" }));
  }
  return tags;
}

export function toastRevealResult(res) {
  if (res?.revealed) {
    Toast.success(`已在系统文件管理器中定位 ${res.file_name || "导出文件"}`);
  } else {
    Toast.info("当前环境不支持自动打开文件管理器");
  }
}
