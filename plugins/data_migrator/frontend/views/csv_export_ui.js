/**
 * CSV 极速导出 Apple HIG 视图渲染模块 (views/csv_export_ui.js)
 * - Step 1: 来源数据（按表导出复用左侧 DatabaseTree | 自定义只读 SELECT SQL） → 输出与格式（保存到本机 | 浏览器下载、编码/Gzip 胶囊、更多格式 Apple Sheet）
 * - Step 2: Sticky 列筛选与核对驾驶舱（多表 Tab、可点击极速通道胶囊、样本预览、WHERE + ${biz_date} + 行数上限、列勾选/排序/别名/渐进脱敏、紧凑执行底栏）
 * 100% 零 innerHTML，纯 /js/core/dom.js 安全构造。
 */

import { clearEl, el } from "/js/core/dom.js";
import { Toast } from "/js/ui/toast.js";
import { migratorApi } from "../api.js";
import {
  fmtBytes,
  fmtRows,
  formatEncodingLabel,
  formatSpeedRouteLabel,
  suggestExportFilename,
  summarizeCsvExportTweaks,
} from "./csv_components.js";
import {
  openCsvExportFormatSheet,
  openCsvExportPreviewSheet,
  openMaskRulePickerSheet,
  openSpeedRouteSheet,
} from "./csv_sheets.js";
import { renderCompactPerfBar } from "./strategy_card.js";

function formatReadOnlyConnLabel(c) {
  const name = String(c.name || c.connection_id || "");
  const dbType = String(c.db_type || "").trim();
  return dbType && !name.toLowerCase().includes(dbType.toLowerCase()) ? `${name} (${dbType})` : name;
}

/**
 * 渲染 CSV 导出 Step 1 左右 A → B 卡片
 */
export function renderCsvExportStep1Cards(wiz, conns, srcConn) {
  const opts = wiz.csvExportOptions;
  const isSqlMode = wiz.csvExportSourceMode === "sql";
  const isMultiTable = !isSqlMode && wiz.selectedTables.length > 1;

  // ---------- Card A: 来源数据（按表导出 | 自定义 SQL） ----------
  const cardA = el("div", { className: "dm-card dm-end-card" });

  const sourceSeg = el(
    "div",
    { className: "dm-seg" },
    [
      ["tables", "按表导出"],
      ["sql", "自定义 SQL"],
    ].map(([sid, slbl]) =>
      el("button", {
        type: "button",
        className: `dm-seg-btn ${wiz.csvExportSourceMode === sid ? "is-active" : ""}`.trim(),
        text: slbl,
        onClick: () => {
          if (wiz.csvExportSourceMode === sid) return;
          wiz.csvExportSourceMode = sid;
          wiz.csvExportOptions.output_filename = "";
          wiz.preflightData = null;
          wiz.hooks.onCsvExportSourceModeChanged?.(sid);
          wiz.render();
        },
      })
    )
  );

  cardA.appendChild(
    el(
      "div",
      { className: "dm-flex-between" },
      el("span", { className: "dm-muted", text: "来源数据" }),
      sourceSeg
    )
  );

  if (!isSqlMode) {
    const chips = el("div", { className: "dm-chips" });
    if (!wiz.selectedTables.length) {
      chips.appendChild(el("span", { className: "dm-muted", text: "在左侧目录树勾选要导出的表（支持多选）" }));
    } else {
      for (const t of wiz.selectedTables) {
        chips.appendChild(
          el(
            "span",
            { className: "dm-chip mono" },
            el("span", { text: t.table_name }),
            el("button", {
              type: "button",
              className: "dm-chip-x",
              text: "×",
              onClick: () => {
                wiz.tableOverrides.delete(`${t.schema_name || "main"}.${t.table_name}`);
                wiz.selectedTables = wiz.selectedTables.filter(
                  (x) => !(x.schema_name === t.schema_name && x.table_name === t.table_name)
                );
                wiz.hooks.onSyncTreeSelection?.(wiz.srcConnId, wiz.selectedTables);
                wiz.render();
              },
            })
          )
        );
      }
    }

    cardA.append(
      el(
        "div",
        { className: "dm-flex-between" },
        el("div", { className: "dm-title-sm", style: { fontSize: "15px" }, text: srcConn?.name || "未选择数据源" }),
        el("span", { className: "dm-tag dm-tag-ok", text: "只读拉取" })
      ),
      el("div", {
        className: "dm-muted mono",
        style: { marginTop: "-4px" },
        text: srcConn ? `${srcConn.db_type} · ${srcConn.host || srcConn.dbname || "本地"}` : "",
      }),
      chips
    );
  } else {
    // 自定义只读 SELECT SQL 模式
    const srcSel = el(
      "select",
      {
        className: "mac-input",
        style: { flex: "1", fontWeight: "600" },
        onChange: (e) => {
          wiz.srcConnId = e.target.value;
          wiz.csvExportSqlPreview = null;
          wiz.csvExportSqlError = "";
          wiz.preflightData = null;
          wiz.render();
        },
      },
      conns.map((c) =>
        el("option", {
          value: c.connection_id,
          selected: c.connection_id === wiz.srcConnId,
          text: formatReadOnlyConnLabel(c),
        })
      )
    );

    const probeBtn = el("button", {
      type: "button",
      className: "mac-btn",
      disabled: wiz.csvExportSqlBusy || !String(wiz.csvExportSql || "").trim() || !wiz.srcConnId,
      style: { padding: "4px 12px", fontSize: "12px" },
      text: wiz.csvExportSqlBusy ? "探查中..." : "验证并探查",
      onClick: () => wiz._probeCsvExportSql(),
    });

    const syncSqlBtns = () => {
      probeBtn.disabled = wiz.csvExportSqlBusy || !String(wiz.csvExportSql || "").trim() || !wiz.srcConnId;
      wiz._syncStep1NextState?.();
    };

    const sqlInput = el("textarea", {
      className: "mac-input mono dm-sql-editor",
      rows: "4",
      placeholder: "输入只读 SELECT 或 WITH ... SELECT 查询语句，支持 ${biz_date} 变量",
      value: wiz.csvExportSql || "",
      onInput: (e) => {
        wiz.csvExportSql = e.target.value;
        wiz.csvExportSqlError = "";
        wiz.preflightData = null;
        syncSqlBtns();
      },
    });

    const probeResultNode = wiz.csvExportSqlError
      ? el("div", { className: "dm-sql-err-line", text: wiz.csvExportSqlError })
      : wiz.csvExportSqlPreview
      ? el(
          "div",
          { className: "dm-flex-between", style: { gap: "6px" } },
          el("span", {
            className: "dm-tag dm-tag-ok tnum",
            text: `✓ ${(wiz.csvExportSqlPreview.columns || []).length} 列${
              wiz.csvExportSqlPreview.estimated_rows > 0
                ? ` · 约 ${fmtRows(wiz.csvExportSqlPreview.estimated_rows)} 行`
                : ""
            }`,
          }),
          el("button", {
            type: "button",
            className: "mac-btn",
            style: { padding: "2px 9px", fontSize: "11.5px" },
            text: "样本预览",
            onClick: () =>
              openCsvExportPreviewSheet({
                title: "自定义 SQL",
                initialTable: wiz.csvExportSqlPreview,
              }),
          })
        )
      : null;

    cardA.append(
      el("div", { className: "dm-flex-row", style: { gap: "6px" } }, srcSel, el("span", { className: "dm-tag dm-tag-ok", text: "只读" })),
      sqlInput,
      el(
        "div",
        { className: "dm-flex-between" },
        el("button", {
          type: "button",
          className: "dm-key-pill",
          text: "+ ${biz_date}",
          title: "在 SQL 末尾插入业务日期变量占位符",
          onClick: () => {
            const cur = wiz.csvExportSql || "";
            wiz.csvExportSql = cur ? `${cur} '${"${biz_date}"}'` : "SELECT * FROM table_name WHERE dt = '${biz_date}'";
            sqlInput.value = wiz.csvExportSql;
            sqlInput.focus();
            syncSqlBtns();
          },
        }),
        probeBtn
      )
    );
    if (probeResultNode) {
      cardA.appendChild(probeResultNode);
    }
  }

  // ---------- Card B: 输出位置与格式 ----------
  const cardB = el("div", { className: "dm-card dm-end-card" });

  const outSeg = el(
    "div",
    { className: "dm-seg" },
    [
      ["local", "保存到本机"],
      ["managed", "浏览器下载"],
    ].map(([oid, olbl]) =>
      el("button", {
        type: "button",
        className: `dm-seg-btn ${wiz.csvExportOutputMode === oid ? "is-active" : ""}`.trim(),
        text: olbl,
        onClick: () => {
          wiz.csvExportOutputMode = oid;
          wiz.preflightData = null;
          wiz.render();
        },
      })
    )
  );

  cardB.appendChild(
    el(
      "div",
      { className: "dm-flex-between" },
      el("span", { className: "dm-muted", text: "输出与格式" }),
      outSeg
    )
  );

  const firstTableName = isSqlMode
    ? "query_export"
    : wiz.selectedTables[0]?.table_name || "export";
  const defaultSingleFile = suggestExportFilename(
    opts.output_filename || `${firstTableName}_${wiz.bizDate}`,
    opts.compression
  );

  if (wiz.csvExportOutputMode === "local") {
    const pickMode = isMultiTable ? "folder" : "file";
    cardB.appendChild(
      el(
        "div",
        { className: "dm-flex-row", style: { gap: "6px" } },
        el("input", {
          type: "text",
          className: "mac-input mono",
          placeholder: isMultiTable ? "选择或输入本机输出目录路径" : "选择或输入本机 CSV 输出文件路径",
          value: opts.output_path || "",
          style: { flex: "1", minWidth: "150px", fontSize: "12px", padding: "5px 8px" },
          onInput: (e) => {
            opts.output_path = e.target.value;
            wiz.preflightData = null;
            wiz._syncStep1NextState?.();
          },
        }),
        el("button", {
          type: "button",
          className: "mac-btn",
          disabled: wiz.csvExportPickingOutput,
          style: { padding: "5px 11px", fontSize: "12px" },
          text: wiz.csvExportPickingOutput ? "打开中..." : isMultiTable ? "选目录" : "选位置",
          onClick: () => wiz._handlePickCsvExportOutput(pickMode, defaultSingleFile),
        })
      )
    );
    if (isMultiTable) {
      cardB.appendChild(
        el(
          "div",
          { className: "dm-flex-row", style: { gap: "6px" } },
          el("span", { className: "dm-muted", style: { fontSize: "11.5px", flexShrink: "0" }, text: "文件模板" }),
          el("input", {
            type: "text",
            className: "mac-input mono",
            value: opts.filename_template || "{table}.csv",
            placeholder: "{table}_{biz_date}.csv",
            style: { flex: "1", fontSize: "12px", padding: "4px 8px" },
            onInput: (e) => {
              opts.filename_template = e.target.value;
            },
          })
        )
      );
    }
  } else {
    // 浏览器下载模式
    const curName = isMultiTable
      ? opts.filename_template || "{table}.csv"
      : opts.output_filename || suggestExportFilename(firstTableName, opts.compression);
    cardB.appendChild(
      el(
        "div",
        { style: { display: "flex", flexDirection: "column", gap: "5px" } },
        el(
          "div",
          { className: "dm-flex-row", style: { gap: "6px" } },
          el("span", { className: "dm-muted", style: { fontSize: "11.5px", flexShrink: "0" }, text: isMultiTable ? "命名模板" : "输出文件名" }),
          el("input", {
            type: "text",
            className: "mac-input mono",
            value: curName,
            placeholder: isMultiTable ? "{table}.csv" : "export.csv",
            style: { flex: "1", fontSize: "12px", padding: "5px 8px" },
            onInput: (e) => {
              if (isMultiTable) opts.filename_template = e.target.value;
              else opts.output_filename = e.target.value;
            },
          })
        ),
        el("div", {
          className: "dm-muted",
          style: { fontSize: "11.5px" },
          text: isMultiTable || Number(opts.split_rows || 0) > 0
            ? "导出完成后自动打包 .zip 一键下载"
            : "导出完成后支持一键浏览器下载",
        })
      )
    );
  }

  // 1-Click Format Preset Pills + Quiet "更多格式 ›"
  const encPills = [
    ["utf-8-bom", "UTF-8 BOM (Excel)"],
    ["utf-8", "UTF-8"],
    ["gb18030", "GB18030"],
  ].map(([encId, encLbl]) =>
    el("button", {
      type: "button",
      className: `dm-format-pill ${opts.encoding === encId ? "is-active" : ""}`.trim(),
      text: encLbl,
      onClick: () => {
        opts.encoding = encId;
        wiz.preflightData = null;
        wiz.render();
      },
    })
  );

  const gzActive = opts.compression === "gzip";
  const gzPill = el("button", {
    type: "button",
    className: `dm-format-pill ${gzActive ? "is-active" : ""}`.trim(),
    text: "Gzip (.csv.gz)",
    onClick: () => {
      opts.compression = gzActive ? "none" : "gzip";
      if (opts.output_filename) {
        opts.output_filename = suggestExportFilename(opts.output_filename, opts.compression);
      }
      wiz.preflightData = null;
      wiz.render();
    },
  });

  const moreFmtBtn = el("button", {
    type: "button",
    className: "mac-btn",
    style: { padding: "3px 9px", fontSize: "11.5px" },
    text: "更多格式 ›",
    onClick: () =>
      openCsvExportFormatSheet({
        options: opts,
        onApply: (next) => {
          Object.assign(wiz.csvExportOptions, next);
          if (wiz.csvExportOptions.output_filename) {
            wiz.csvExportOptions.output_filename = suggestExportFilename(
              wiz.csvExportOptions.output_filename,
              wiz.csvExportOptions.compression
            );
          }
          wiz.preflightData = null;
          wiz.render();
        },
      }),
  });

  const tweaks = summarizeCsvExportTweaks(opts);
  cardB.appendChild(
    el(
      "div",
      { style: { display: "flex", flexDirection: "column", gap: "6px" } },
      el("div", { className: "dm-format-pills" }, ...encPills, gzPill, moreFmtBtn),
      tweaks.length
        ? el("div", { className: "dm-muted tnum", style: { fontSize: "11.5px" }, text: `已定制：${tweaks.join(" · ")}` })
        : null
    )
  );

  return { cardA, cardB };
}

/**
 * 渲染 CSV 导出 Step 2 列筛选与核对驾驶舱
 */
export function renderCsvExportStep2(wiz, pf) {
  const tables = pf.tables || [];
  if (!tables.length) {
    wiz.goStep(1);
    return;
  }
  if (wiz.csvExportActiveTabIdx < 0 || wiz.csvExportActiveTabIdx >= tables.length) {
    wiz.csvExportActiveTabIdx = 0;
  }
  const activeTable = tables[wiz.csvExportActiveTabIdx];
  const mappings = Array.isArray(activeTable.column_mappings) ? activeTable.column_mappings : [];
  const maskRules = wiz.hooks.getMaskRules() || [];
  const maskLabelMap = new Map(maskRules.map((r) => [r.id, r.label]));
  const isSqlTable = Boolean(activeTable.source_sql || wiz.csvExportSourceMode === "sql");
  const ov = wiz.tableOverrides.get(activeTable.table_key) || {};

  // Top nav bar
  wiz.stage.appendChild(
    el(
      "div",
      { className: "dm-flex-between" },
      el(
        "div",
        { className: "dm-flex-row" },
        el("button", {
          type: "button",
          className: "mac-btn",
          disabled: wiz.startingJob,
          text: "← 修改数据与输出",
          onClick: () => wiz.goStep(1),
        }),
        wiz.editingPlanId
          ? el("span", { className: "dm-tag dm-tag-info", text: `编辑方案：${wiz.editingPlanName || wiz.editingPlanId}` })
          : null
      ),
      el(
        "div",
        { className: "dm-flex-row" },
        el("button", {
          type: "button",
          className: "mac-btn",
          disabled: wiz.startingJob || wiz.loadingPreflightVisible,
          text: wiz.editingPlanId ? "更新方案" : "保存方案",
          onClick: () => wiz._openSavePlanModal(),
        })
      )
    )
  );

  if (wiz.loadingPreflightVisible) {
    wiz._preflightElapsedEl = el("span", { className: "tnum", text: "正在探查导出计划..." });
    wiz.stage.appendChild(
      el(
        "div",
        { className: "dm-busy-strip" },
        el("div", { className: "dm-flex-row" }, el("span", { className: "dm-dot dm-dot-info dm-pulse" }), wiz._preflightElapsedEl),
        el("button", {
          type: "button",
          className: "mac-btn",
          style: { padding: "3px 10px", fontSize: "12px" },
          text: "取消",
          onClick: () => {
            wiz._cancelPreflight();
            wiz.loadingPreflight = false;
            wiz.loadingPreflightVisible = false;
            wiz.render();
          },
        })
      )
    );
  }

  const syncTableOverride = ({ silent = true, fullRender = true } = {}) => {
    const cur = wiz.tableOverrides.get(activeTable.table_key) || {};
    wiz.tableOverrides.set(activeTable.table_key, {
      ...cur,
      where_sql: activeTable.where_sql || "",
      row_limit: Number(activeTable.row_limit || 0),
      source_sql: activeTable.source_sql || "",
      output_filename: activeTable.output_filename || "",
      column_mappings: mappings.map((m) => ({ ...m })),
    });
    if (fullRender) wiz.render();
    if (silent) wiz.runPreflightAndProceed({ silentRefresh: true });
  };

  // ---------- Sticky Export Cockpit ----------
  const cockpit = el("div", { className: "dm-card dm-cockpit-card" });

  if (tables.length > 1) {
    cockpit.appendChild(
      el(
        "div",
        { className: "dm-cockpit-tabs" },
        ...tables.map((tb, idx) =>
          el(
            "button",
            {
              type: "button",
              className: `dm-cockpit-tab ${idx === wiz.csvExportActiveTabIdx ? "is-active" : ""}`.trim(),
              onClick: () => {
                wiz.csvExportActiveTabIdx = idx;
                wiz.csvExportColSearch = "";
                wiz.render();
              },
            },
            el("span", { className: "dm-dot dm-dot-ok" }),
            el("span", { className: "mono", text: tb.src_table || tb.table_key })
          )
        )
      )
    );
  }

  const keptCount = mappings.filter((m) => m.keep !== false).length;
  const routeInfo = formatSpeedRouteLabel(activeTable.highway);
  const displaySrc = isSqlTable
    ? "自定义 SQL"
    : activeTable.src_schema
    ? `${activeTable.src_schema}.${activeTable.src_table}`
    : activeTable.src_table;
  const outFileLabel =
    activeTable.output_filename ||
    activeTable.tgt_table ||
    suggestExportFilename(activeTable.src_table || "export", wiz.csvExportOptions.compression);

  const estParts = [];
  if (Number(activeTable.estimated_rows || 0) > 0) estParts.push(`约 ${fmtRows(activeTable.estimated_rows)} 行`);
  if (Number(activeTable.estimated_bytes || 0) > 0) estParts.push(`约 ${fmtBytes(activeTable.estimated_bytes)}`);
  if (mappings.length) estParts.push(`${keptCount}/${mappings.length} 列`);

  cockpit.appendChild(
    el(
      "div",
      { className: "dm-cockpit-hd" },
      el(
        "div",
        { className: "dm-flex-row", style: { minWidth: "0", gap: "8px" } },
        el("span", { className: "mono dm-title-sm", style: { fontSize: "13.5px" }, text: `${displaySrc} → ${outFileLabel}` }),
        estParts.length
          ? el("span", { className: "dm-muted tnum", text: estParts.join(" · ") })
          : null
      ),
      el(
        "div",
        { className: "dm-flex-row", style: { gap: "6px" } },
        el("button", {
          type: "button",
          className: `dm-route-pill dm-tag dm-tag-${routeInfo.tone}`,
          title: "点击查看导出加速通道说明",
          text: routeInfo.label,
          onClick: () => openSpeedRouteSheet({ route: activeTable.highway, mode: "csv_export" }),
        }),
        el("button", {
          type: "button",
          className: "mac-btn",
          style: { padding: "3px 10px", fontSize: "12px" },
          text: "样本预览",
          onClick: () => {
            const req = isSqlTable
              ? {
                  src_conn_id: wiz.srcConnId,
                  source_mode: "sql",
                  source_sql: activeTable.source_sql || wiz.csvExportSql,
                  variables: { ...wiz.extraVariables, biz_date: wiz.bizDate },
                  csv_export_options: wiz.csvExportOptions,
                  sample_limit: 10,
                }
              : {
                  src_conn_id: wiz.srcConnId,
                  source_mode: "tables",
                  tables: [
                    {
                      src_schema: activeTable.src_schema || "",
                      src_table: activeTable.src_table,
                      where_sql: ov.where_sql ?? activeTable.where_sql ?? "",
                      row_limit: Number(ov.row_limit ?? activeTable.row_limit ?? 0),
                      column_mappings: mappings,
                    },
                  ],
                  variables: { ...wiz.extraVariables, biz_date: wiz.bizDate },
                  csv_export_options: wiz.csvExportOptions,
                  sample_limit: 10,
                };
            openCsvExportPreviewSheet({
              title: displaySrc,
              fetchPromise: migratorApi.previewCsvExport(req),
            });
          },
        })
      )
    )
  );

  // Filter & Row Limit Row (Table mode)
  if (!isSqlTable) {
    const whereVal = ov.where_sql !== undefined ? ov.where_sql : activeTable.where_sql || "";
    const limitVal = ov.row_limit !== undefined ? ov.row_limit : activeTable.row_limit || 0;
    const whereInp = el("input", {
      type: "text",
      className: "mac-input mono",
      placeholder: "可选 WHERE 过滤条件，如 dt = '${biz_date}'",
      value: whereVal,
      style: { flex: "1", minWidth: "200px", padding: "4px 8px", fontSize: "12px" },
      onInput: (e) => {
        activeTable.where_sql = e.target.value;
        syncTableOverride({ silent: false, fullRender: false });
      },
      onBlur: () => syncTableOverride({ silent: true, fullRender: true }),
    });
    const limitInp = el("input", {
      type: "number",
      min: "0",
      className: "mac-input mono tnum",
      placeholder: "不限",
      value: Number(limitVal) > 0 ? String(limitVal) : "",
      style: { width: "86px", padding: "4px 8px", fontSize: "12px", textAlign: "center" },
      onInput: (e) => {
        activeTable.row_limit = Math.max(0, Number(e.target.value || 0));
        syncTableOverride({ silent: false, fullRender: false });
      },
    });
    cockpit.appendChild(
      el(
        "div",
        { className: "dm-exp-filter-bar" },
        el("span", { className: "dm-muted", style: { flexShrink: "0" }, text: "WHERE" }),
        whereInp,
        el("button", {
          type: "button",
          className: "dm-key-pill",
          text: "+ ${biz_date}",
          onClick: () => {
            const cur = whereInp.value.trim();
            const next = cur ? `${cur} AND dt = '${"${biz_date}"}'` : "dt = '${biz_date}'";
            whereInp.value = next;
            activeTable.where_sql = next;
            syncTableOverride({ silent: true, fullRender: true });
          },
        }),
        el("span", { className: "dm-muted", style: { flexShrink: "0", marginLeft: "4px" }, text: "行数上限" }),
        limitInp
      )
    );
  } else {
    // 自定义 SQL 摘要条（展示 SQL 前两行 + 可选行数上限）
    const limitVal = ov.row_limit !== undefined ? ov.row_limit : activeTable.row_limit || 0;
    cockpit.appendChild(
      el(
        "div",
        { className: "dm-exp-filter-bar" },
        el("span", { className: "dm-tag dm-tag-info", text: "SQL" }),
        el("span", {
          className: "mono dm-muted dm-ellipsis",
          style: { flex: "1", fontSize: "11.5px" },
          title: activeTable.source_sql || wiz.csvExportSql,
          text: String(activeTable.source_sql || wiz.csvExportSql || "").replace(/\s+/g, " ").trim(),
        }),
        el("span", { className: "dm-muted", style: { flexShrink: "0" }, text: "行数上限" }),
        el("input", {
          type: "number",
          min: "0",
          className: "mac-input mono tnum",
          placeholder: "不限",
          value: Number(limitVal) > 0 ? String(limitVal) : "",
          style: { width: "86px", padding: "4px 8px", fontSize: "12px", textAlign: "center" },
          onInput: (e) => {
            activeTable.row_limit = Math.max(0, Number(e.target.value || 0));
            syncTableOverride({ silent: false, fullRender: false });
          },
        })
      )
    );
  }

  // Column Picker Toolbar + Scrollable List
  const rowsHost = el("div", { className: "dm-cockpit-scroll" });
  const allChecked = mappings.length > 0 && keptCount === mappings.length;

  const colSearchInp = el("input", {
    type: "search",
    className: "mac-input dm-cockpit-search",
    placeholder: "搜列...",
    value: wiz.csvExportColSearch || "",
    onInput: (e) => {
      wiz.csvExportColSearch = e.target.value;
      renderExportColsOnly();
    },
  });

  cockpit.appendChild(
    el(
      "div",
      { className: "dm-cockpit-toolbar" },
      el(
        "div",
        { className: "dm-flex-row", style: { gap: "8px" } },
        el("span", { className: "dm-title-sm", text: isSqlTable ? "查询结果列" : "列筛选与别名" }),
        el("span", { className: "dm-tag dm-tag-info tnum", text: `${keptCount} / ${mappings.length} 列` }),
        colSearchInp
      ),
      el(
        "div",
        { className: "dm-flex-row", style: { gap: "6px" } },
        mappings.length
          ? el("button", {
              type: "button",
              className: "mac-btn",
              style: { padding: "3px 9px", fontSize: "12px" },
              text: allChecked ? "取消全选" : "全选",
              onClick: () => {
                for (const m of mappings) m.keep = !allChecked;
                syncTableOverride({ silent: true, fullRender: true });
              },
            })
          : null
      )
    )
  );

  const renderExportColsOnly = () => {
    clearEl(rowsHost);
    const q = String(wiz.csvExportColSearch || "").trim().toLowerCase();
    const visible = mappings
      .map((col, idx) => ({ col, idx }))
      .filter(({ col }) => {
        if (!q) return true;
        const hay = `${col.source_column || ""} ${col.target_column || ""} ${col.source_type || ""}`.toLowerCase();
        return hay.includes(q);
      });

    if (!visible.length) {
      rowsHost.appendChild(
        el("div", {
          className: "dm-muted",
          style: { textAlign: "center", padding: "22px 16px" },
          text: mappings.length ? "无匹配字段" : "执行时将自动读取 SQL 结果集全部列",
        })
      );
      return;
    }

    for (const { col, idx } of visible) {
      const kept = col.keep !== false;
      const cb = el("input", {
        type: "checkbox",
        checked: kept,
        onChange: (e) => {
          col.keep = e.target.checked;
          syncTableOverride({ silent: true, fullRender: true });
        },
      });

      const reorderGroup = el(
        "div",
        { className: "dm-reorder-btns" },
        el("button", {
          type: "button",
          className: "dm-reorder-btn",
          disabled: idx === 0,
          title: "上移列序",
          text: "↑",
          onClick: () => {
            if (idx <= 0) return;
            const tmp = mappings[idx - 1];
            mappings[idx - 1] = mappings[idx];
            mappings[idx] = tmp;
            syncTableOverride({ silent: false, fullRender: true });
          },
        }),
        el("button", {
          type: "button",
          className: "dm-reorder-btn",
          disabled: idx === mappings.length - 1,
          title: "下移列序",
          text: "↓",
          onClick: () => {
            if (idx >= mappings.length - 1) return;
            const tmp = mappings[idx + 1];
            mappings[idx + 1] = mappings[idx];
            mappings[idx] = tmp;
            syncTableOverride({ silent: false, fullRender: true });
          },
        })
      );

      const srcCell = el(
        "div",
        { className: "dm-flex-row", style: { minWidth: "0", gap: "6px", flexWrap: "nowrap" } },
        el("span", { className: "mono dm-title-sm dm-ellipsis", title: col.source_column || "", text: col.source_column || "" }),
        col.source_type
          ? el("span", { className: "mono dm-col-type-chip", text: col.source_type })
          : null
      );

      const aliasInp = el("input", {
        type: "text",
        className: "mac-input mono",
        value: col.target_column || col.source_column || "",
        disabled: !kept,
        placeholder: col.source_column || "导出列名",
        style: { width: "100%", padding: "4px 8px", fontSize: "12px" },
        onChange: (e) => {
          col.target_column = e.target.value.trim() || col.source_column;
          syncTableOverride({ silent: false, fullRender: false });
        },
      });

      const trailNodes = [];
      if (kept) {
        const ruleId = col.mask_rule || "none";
        if (ruleId && ruleId !== "none") {
          const rLabel = maskLabelMap.get(ruleId) || ruleId;
          trailNodes.push(
            el(
              "span",
              { className: "dm-mask-active-pill" },
              el("button", {
                type: "button",
                className: "dm-mask-active-lbl",
                text: rLabel,
                onClick: () =>
                  openMaskRulePickerSheet({
                    colName: col.target_column || col.source_column,
                    currentRule: ruleId,
                    maskRules,
                    onSelect: (nextRule) => {
                      col.mask_rule = nextRule;
                      syncTableOverride({ silent: true, fullRender: true });
                    },
                  }),
              }),
              el("button", {
                type: "button",
                className: "dm-chip-x",
                text: "×",
                onClick: () => {
                  col.mask_rule = "none";
                  syncTableOverride({ silent: true, fullRender: true });
                },
              })
            )
          );
        } else {
          trailNodes.push(
            el("button", {
              type: "button",
              className: "dm-mask-ghost-btn",
              text: "脱敏",
              title: "导出时对该列实时脱敏",
              onClick: () =>
                openMaskRulePickerSheet({
                  colName: col.target_column || col.source_column,
                  currentRule: "none",
                  maskRules,
                  zeroParseNote: routeInfo.zeroParse
                    ? "提示：开启脱敏后，DWS 通道将自动切换为多核流式转码 COPY OUT 执行脱敏。"
                    : "",
                  onSelect: (nextRule) => {
                    col.mask_rule = nextRule;
                    syncTableOverride({ silent: true, fullRender: true });
                  },
                }),
            })
          );
        }
      }

      rowsHost.appendChild(
        el(
          "div",
          { className: `dm-exp-col-row ${kept ? "" : "is-unkept"}`.trim() },
          cb,
          reorderGroup,
          srcCell,
          el("span", { className: "dm-muted", style: { textAlign: "center" }, text: "→" }),
          aliasInp,
          el("div", { className: "dm-map-row-trail" }, ...trailNodes)
        )
      );
    }
  };

  renderExportColsOnly();
  cockpit.appendChild(rowsHost);
  wiz.stage.appendChild(cockpit);

  // ---------- Optional ${biz_date} Row + Shared Apple HIG Compact Perf Bar ----------
  const usesBizDate =
    String(wiz.csvExportOptions.filename_template || "").includes("${biz_date}") ||
    String(wiz.csvExportOptions.output_filename || "").includes("${biz_date}") ||
    String(wiz.csvExportSql || "").includes("${biz_date}") ||
    tables.some((t) => String(t.where_sql || "").includes("${biz_date}") || String(t.source_sql || "").includes("${biz_date}"));

  if (usesBizDate) {
    wiz.stage.appendChild(
      el(
        "div",
        { className: "dm-card dm-list dm-exec-compact-card" },
        el(
          "div",
          { className: "dm-row dm-exec-row" },
          el("span", { className: "dm-title-sm mono", text: "日期变量 ${biz_date}" }),
          el("input", {
            type: "text",
            className: "mac-input mono tnum",
            value: wiz.bizDate,
            style: { width: "120px", padding: "3px 8px", fontSize: "12px", textAlign: "center" },
            onInput: (e) => {
              wiz.bizDate = e.target.value;
            },
          })
        )
      )
    );
  }

  wiz.stage.appendChild(renderCompactPerfBar(wiz, pf, { jobMode: "csv_export" }));

  // ---------- Bottom Primary CTA ----------
  const fmtBadge = `${formatEncodingLabel(wiz.csvExportOptions.encoding)}${
    wiz.csvExportOptions.compression === "gzip" ? " · Gzip" : ""
  }${Number(wiz.csvExportOptions.split_rows || 0) > 0 ? ` · ${fmtRows(wiz.csvExportOptions.split_rows)}行/卷` : ""}`;
  const outHint = wiz.csvExportOutputMode === "local" ? "保存到本机" : "浏览器下载";
  const canStart =
    !wiz.startingJob &&
    !wiz.loadingPreflightVisible &&
    (isSqlTable || tables.every((t) => (t.column_mappings || []).some((m) => m.keep !== false)));

  wiz.stage.appendChild(
    el(
      "div",
      { className: "dm-flex-between" },
      el("span", {
        className: "dm-muted tnum",
        text: `${isSqlTable ? "自定义 SQL" : `${tables.length} 张表`} · ${fmtBadge} · ${outHint}`,
      }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        disabled: !canStart,
        text: wiz.startingJob
          ? "正在启动导出..."
          : wiz.loadingPreflightVisible
          ? "重新探查中..."
          : "开始极速导出",
        onClick: () => {
          if (!canStart) {
            Toast.error("请至少保留 1 个导出列");
            return;
          }
          wiz._confirmAndStartJob();
        },
      })
    )
  );
}
