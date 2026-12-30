/**
 * CSV 高速导入 Apple HIG 视图渲染模块 (views/csv_import_ui.js)
 * - Step 1: File Hero Dropzone + Apple Sheet 解析设置 + 统一可搜索目标表 Combobox
 * - Step 2: Sticky 列映射驾驶舱（多文件 Tab、可点击极速通道胶囊、筛选胶囊+搜索、1键必填/分区修复、渐进脱敏、实时落地预览、紧凑执行底栏）
 * 100% 零 innerHTML，纯 /js/core/dom.js 安全构造。
 */

import { clearEl, el } from "/js/core/dom.js";
import { Toast } from "/js/ui/toast.js";
import { migratorApi } from "../api.js";
import {
  createSearchableTableCombobox,
  createTargetColumnCombobox,
  fmtBytes,
  fmtRows,
  formatConnOptionLabel,
  formatEncodingLabel,
  formatSpeedRouteLabel,
  makeFileBadgeIcon,
  makeFileDropIcon,
  stripCsvPrefix,
} from "./csv_components.js";
import {
  openCsvFormatSheet,
  openCsvMappedPreviewSheet,
  openMaskRulePickerSheet,
  openSpeedRouteSheet,
} from "./csv_sheets.js";
import { openCsvPreviewSheet, openMappingSheet } from "./sheets.js";
import { clearTableStrategyDraft, renderCompactPerfBar, renderStrategyHeroCard } from "./strategy_card.js";

/**
 * 为未映射的目标必填列查找最相近的未映射 CSV 列，提供一键匹配快捷按钮
 */
function findFuzzyCandidateCsvCol(reqColName, mappings) {
  const req = String(reqColName || "").toLowerCase().replace(/[^a-z0-9]/g, "");
  if (!req) return null;
  const reqTokens = String(reqColName || "")
    .toLowerCase()
    .split(/[^a-z0-9]+/)
    .filter((t) => t.length >= 2);
  let best = null;
  let bestScore = 0;

  for (const m of mappings || []) {
    const isMapped = m.keep !== false && String(m.target_column || "").trim();
    if (isMapped) continue;
    const srcRaw = String(m.source_column || "").toLowerCase();
    const src = srcRaw.replace(/[^a-z0-9]/g, "");
    if (!src) continue;
    let score = 0;
    if (src.includes(req) || req.includes(src)) {
      score += 4;
    }
    const srcTokens = srcRaw.split(/[^a-z0-9]+/).filter((t) => t.length >= 2);
    for (const rt of reqTokens) {
      for (const st of srcTokens) {
        if (rt === st) score += 3;
        else if (rt.startsWith(st) || st.startsWith(rt)) score += 1.5;
      }
    }
    if (score > bestScore && score >= 2.5) {
      bestScore = score;
      best = m;
    }
  }
  return best;
}

/**
 * 渲染 CSV 导入 Step 1 左右 A → B 卡片
 */
export function renderCsvImportStep1Cards(wiz, conns, tgtConn, tgtLocked) {
  if (wiz.tgtConnId && wiz.csvTargetCatalogConnId !== wiz.tgtConnId) {
    wiz._fetchCsvTargetCatalog(wiz.tgtConnId);
  }
  const item = wiz._ensureCsvItems();
  const info = item.csv_info;
  const isManagedToken = String(item.file_path || "").startsWith("@csv_upload:");

  // ---------- Card A: File Hero Dropzone ----------
  const cardA = el("div", { className: "dm-card dm-end-card dm-csv-dropzone" });
  if (wiz.csvDragOver) cardA.classList.add("is-dragover");

  cardA.addEventListener("dragover", (e) => {
    e.preventDefault();
    if (!wiz.csvDragOver) {
      wiz.csvDragOver = true;
      cardA.classList.add("is-dragover");
    }
  });
  cardA.addEventListener("dragleave", (e) => {
    if (!cardA.contains(e.relatedTarget)) {
      wiz.csvDragOver = false;
      cardA.classList.remove("is-dragover");
    }
  });
  cardA.addEventListener("drop", (e) => {
    e.preventDefault();
    wiz.csvDragOver = false;
    cardA.classList.remove("is-dragover");
    const dropped = e.dataTransfer?.files?.[0];
    if (dropped) {
      wiz._handleCsvUploadFile(item, dropped);
    }
  });

  const addBatchBtn =
    info || wiz.csvItems.length > 1
      ? el("button", {
          type: "button",
          className: "mac-btn",
          style: { padding: "2px 8px", fontSize: "11.5px" },
          text: "+ 添加文件",
          title: "添加更多 CSV 批量导入",
          onClick: () => {
            const nxt = wiz._newCsvItem();
            nxt.tgt_schema = item.tgt_schema || "";
            wiz.csvItems.push(nxt);
            wiz.csvActiveIdx = wiz.csvItems.length - 1;
            wiz.render();
          },
        })
      : null;

  cardA.appendChild(
    el(
      "div",
      { className: "dm-flex-between" },
      el("span", { className: "dm-muted", text: "来源文件" }),
      el(
        "div",
        { className: "dm-flex-row", style: { gap: "6px" } },
        info
          ? el("span", {
              className: isManagedToken ? "dm-tag dm-tag-info" : "dm-tag dm-tag-ok",
              text: isManagedToken ? "托管上传" : "⚡ 零拷贝直读",
            })
          : null,
        addBatchBtn
      )
    )
  );

  // 多文件批量切换胶囊
  if (wiz.csvItems.length > 1) {
    cardA.appendChild(
      el(
        "div",
        { className: "dm-chips" },
        wiz.csvItems.map((ci, idx) =>
          el(
            "span",
            {
              className: `dm-chip mono ${idx === wiz.csvActiveIdx ? "is-chip-active" : ""}`.trim(),
              style: { cursor: "pointer" },
              onClick: () => {
                wiz.csvActiveIdx = idx;
                wiz.render();
              },
            },
            el("span", { text: ci.display_name || `文件 ${idx + 1}` }),
            el("button", {
              type: "button",
              className: "dm-chip-x",
              text: "×",
              onClick: (e) => {
                e.stopPropagation();
                wiz.csvItems.splice(idx, 1);
                wiz.csvActiveIdx = Math.max(0, Math.min(wiz.csvActiveIdx, wiz.csvItems.length - 1));
                wiz.preflightData = null;
                wiz.render();
              },
            })
          )
        )
      )
    );
  }

  if (!info) {
    // 空态：居中呼吸感拖放区 + 单主按钮 + 轻量次要入口
    const pasteBar = item.pasteOpen
      ? el(
          "div",
          { className: "dm-flex-row", style: { width: "100%", marginTop: "6px", gap: "6px" } },
          el("input", {
            type: "text",
            className: "mac-input mono",
            placeholder: "粘贴本机 CSV / GZ / ZST 绝对路径",
            value: isManagedToken ? "" : item.file_path,
            style: { flex: "1", fontSize: "12px", padding: "5px 8px" },
            onInput: (e) => {
              item.file_path = e.target.value;
              item.csv_info = null;
              wiz.preflightData = null;
              wiz._syncStep1NextState?.();
            },
            onKeydown: (e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                wiz._inspectCsvItem(item);
              }
            },
          }),
          el("button", {
            type: "button",
            className: "mac-btn mac-btn-primary",
            disabled: wiz.csvBusy,
            style: { padding: "5px 12px", fontSize: "12px" },
            text: wiz.csvBusy ? "解析中..." : "解析",
            onClick: () => wiz._inspectCsvItem(item),
          })
        )
      : null;

    cardA.appendChild(
      el(
        "div",
        { className: "dm-csv-empty-drop" },
        makeFileDropIcon(),
        el("div", {
          className: "dm-title-sm",
          text: wiz.csvBusy
            ? wiz.csvUploadPct > 0
              ? `正在上传文件 (${wiz.csvUploadPct}%)…`
              : "正在读取并嗅探编码与列结构…"
            : "拖放 CSV / GZ / ZST 文件至此",
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          disabled: wiz.csvBusy,
          style: { padding: "6px 16px", fontSize: "12.5px" },
          text: wiz.csvBusy ? "处理中..." : "选择本地文件",
          title: "调用系统对话框零拷贝直读超大 CSV",
          onClick: () => wiz._handleCsvBrowse(item),
        }),
        el(
          "div",
          { className: "dm-csv-sub-links" },
          el("button", {
            type: "button",
            className: "dm-link-btn",
            disabled: wiz.csvBusy,
            text: "浏览上传 (≤2GB)",
            onClick: () => wiz._handleCsvUploadPick(item),
          }),
          el("span", { className: "dm-muted", text: "·" }),
          el("button", {
            type: "button",
            className: "dm-link-btn",
            disabled: wiz.csvBusy,
            text: item.pasteOpen ? "收起路径" : "粘贴路径",
            onClick: () => {
              item.pasteOpen = !item.pasteOpen;
              wiz.render();
            },
          })
        ),
        pasteBar
      )
    );
  } else {
    // 已加载态：简洁 File Hero 卡片 + 格式胶囊 + 样本预览 / 解析设置 Apple Sheet
    const detectedChips = [
      el("span", { className: "dm-tag dm-tag-muted mono", text: formatEncodingLabel(info.encoding || "utf-8") }),
      el("span", { className: "dm-tag dm-tag-muted", text: info.delimiter_label || info.delimiter || "逗号 (,)" }),
      el("span", { className: "dm-tag dm-tag-muted", text: info.has_header === false ? "无表头" : "含表头" }),
    ];
    if (info.compression && info.compression !== "none") {
      detectedChips.push(el("span", { className: "dm-tag dm-tag-ok mono", text: String(info.compression).toUpperCase() }));
    }

    cardA.appendChild(
      el(
        "div",
        { className: "dm-csv-hero-box" },
        el(
          "div",
          { className: "dm-flex-between", style: { alignItems: "flex-start" } },
          el(
            "div",
            { className: "dm-flex-row", style: { minWidth: "0", flex: "1", gap: "9px", flexWrap: "nowrap" } },
            el("div", { className: "dm-csv-file-badge" }, makeFileBadgeIcon()),
            el(
              "div",
              { style: { minWidth: "0", flex: "1" } },
              el("div", {
                className: "dm-csv-hero-name mono",
                title: item.display_name || info.display_name || "",
                text: item.display_name || info.display_name || "import.csv",
              }),
              el("div", {
                className: "dm-muted tnum",
                style: { marginTop: "2px" },
                text: `${fmtBytes(info.file_size_bytes)} · ${info.column_count} 列 · 约 ${fmtRows(info.estimated_rows)} 行`,
              })
            )
          ),
          el("button", {
            type: "button",
            className: "dm-link-btn",
            disabled: wiz.csvBusy,
            text: "更换",
            onClick: () => wiz._handleCsvBrowse(item),
          })
        ),
        el("div", { className: "dm-flex-row", style: { gap: "5px" } }, ...detectedChips)
      )
    );

    cardA.appendChild(
      el(
        "div",
        { className: "dm-flex-between" },
        el(
          "div",
          { className: "dm-flex-row", style: { gap: "6px" } },
          el("button", {
            type: "button",
            className: "mac-btn",
            style: { padding: "4px 11px", fontSize: "12px" },
            text: "样本预览",
            onClick: () => openCsvPreviewSheet({ csvInfo: info }),
          }),
          el("button", {
            type: "button",
            className: "mac-btn",
            style: { padding: "4px 11px", fontSize: "12px" },
            text: "解析设置",
            onClick: () =>
              openCsvFormatSheet({
                item,
                onApply: (nextOpts, nextInfo) => {
                  item.csv_options = { ...item.csv_options, ...nextOpts };
                  if (nextInfo) {
                    item.csv_info = nextInfo;
                    item.display_name = nextInfo.display_name || item.display_name;
                  }
                  wiz.tableOverrides.delete(`csv.${item.display_name}`);
                  wiz.preflightData = null;
                  wiz.render();
                  if (!nextInfo) wiz._inspectCsvItem(item, { silent: true });
                },
              }),
          })
        ),
        el("button", {
          type: "button",
          className: "dm-link-btn",
          disabled: wiz.csvBusy,
          text: "重选上传",
          onClick: () => wiz._handleCsvUploadPick(item),
        })
      )
    );
  }

  // ---------- Card B: Target Table Card (Unified Searchable Combobox) ----------
  const cardB = el("div", { className: "dm-card dm-end-card" });
  const tgtSel = el(
    "select",
    {
      className: "mac-input",
      style: { width: "100%", fontWeight: "600" },
      onChange: (e) => {
        wiz.tgtConnId = e.target.value;
        wiz.preflightData = null;
        for (const ci of wiz.csvItems) {
          ci.tgt_schema = "";
          if (ci.tgt_mode === "existing") ci.tgt_table = "";
        }
        wiz._fetchCsvTargetCatalog(wiz.tgtConnId);
        wiz.render();
      },
    },
    conns.map((c) =>
      el("option", {
        value: c.connection_id,
        selected: c.connection_id === wiz.tgtConnId,
        text: formatConnOptionLabel(c),
      })
    )
  );

  const cat = wiz.csvTargetCatalog;
  const schemas = cat?.schemas?.length ? [...cat.schemas] : [item.tgt_schema || tgtConn?.default_schema || "main"];
  if (item.tgt_schema && !schemas.includes(item.tgt_schema)) schemas.unshift(item.tgt_schema);

  const tgtModeSeg = el(
    "div",
    { className: "dm-seg" },
    [
      ["existing", "已有目标表"],
      ["new", "自动建表"],
    ].map(([mId, mLbl]) =>
      el("button", {
        type: "button",
        className: `dm-seg-btn ${item.tgt_mode === mId ? "is-active" : ""}`.trim(),
        text: mLbl,
        onClick: () => {
          const prevMode = item.tgt_mode;
          item.tgt_mode = mId;
          if (mId === "new" && item.csv_info?.suggested_table_name) {
            const isExistingCatTbl = (cat?.tables || []).some(
              (ct) => String(ct.table_name || "").toLowerCase() === String(item.tgt_table || "").toLowerCase()
            );
            if (!item.tgt_table || (prevMode === "existing" && isExistingCatTbl)) {
              item.tgt_table = item.csv_info.suggested_table_name;
            }
          }
          wiz.preflightData = null;
          wiz.render();
        },
      })
    )
  );

  let targetTableControl;
  if (item.tgt_mode === "existing") {
    targetTableControl = createSearchableTableCombobox({
      schemas,
      tables: cat?.tables || [],
      selectedSchema: item.tgt_schema,
      selectedTable: item.tgt_table,
      loading: !cat && Boolean(wiz.tgtConnId),
      truncated: Boolean(wiz.csvTargetCatalogEverTruncated || cat?.truncated),
      placeholder: "搜索或选择目标表...",
      onSchemaFilterChange: (sch) => {
        if (wiz.csvTargetCatalogEverTruncated || cat?.truncated) {
          wiz._fetchCsvTargetCatalog(wiz.tgtConnId, sch, "");
        }
      },
      onRemoteSearch: (sch, q, cb) => {
        if (!wiz.tgtConnId) return;
        migratorApi
          .getTargetCatalog(wiz.tgtConnId, { schemaName: sch || "", query: q || "", limit: 200 })
          .then((res) => {
            cb(res?.tables || []);
          })
          .catch(() => {});
      },
      onSelect: (sch, tbl) => {
        item.tgt_schema = sch || item.tgt_schema;
        item.tgt_table = tbl;
        wiz.tableOverrides.delete(`csv.${item.display_name}`);
        wiz.preflightData = null;
        wiz.render();
      },
      onQuickCreate: (sch, tbl) => {
        item.tgt_mode = "new";
        item.tgt_schema = sch || item.tgt_schema || tgtConn?.default_schema || "";
        item.tgt_table = tbl;
        wiz.preflightData = null;
        wiz.render();
      },
    });
  } else {
    targetTableControl = el(
      "div",
      { className: "dm-flex-row", style: { gap: "6px" } },
      el("input", {
        type: "text",
        className: "mac-input mono",
        placeholder: "Schema",
        value: item.tgt_schema || tgtConn?.default_schema || "",
        style: { width: "110px", padding: "5px 8px", fontSize: "12px" },
        onInput: (e) => {
          item.tgt_schema = e.target.value.trim();
          wiz._syncStep1NextState?.();
        },
      }),
      el("input", {
        type: "text",
        className: "mac-input mono",
        placeholder: "输入新建目标表名",
        value: item.tgt_table,
        style: { flex: "1", minWidth: "150px", padding: "5px 8px", fontSize: "12px" },
        onInput: (e) => {
          item.tgt_table = e.target.value.trim();
          wiz.preflightData = null;
          wiz._syncStep1NextState?.();
        },
      })
    );
  }

  cardB.append(
    el(
      "div",
      { className: "dm-flex-between" },
      el("span", { className: "dm-muted", text: "目标库与表" }),
      el("span", {
        className: tgtLocked ? "dm-tag dm-tag-prod" : "dm-tag dm-tag-ok",
        text: tgtLocked ? `${tgtConn?.env_tier || "未定级"} · 写入锁定` : `${tgtConn?.env_tier || "DEV"} · 允许写入`,
      })
    ),
    tgtSel,
    el("div", {
      className: "dm-muted mono",
      style: { marginTop: "-4px" },
      text: tgtConn ? `${tgtConn.db_type} · ${tgtConn.host || tgtConn.dbname || "本地"}` : "",
    }),
    el("div", { className: "dm-flex-between" }, tgtModeSeg),
    targetTableControl
  );

  if (tgtLocked && tgtConn) {
    cardB.appendChild(
      el(
        "div",
        { className: "dm-lock-banner" },
        el("span", { text: "目标库默认只读锁定，写入前请先解锁" }),
        el("button", {
          type: "button",
          className: "mac-btn",
          style: { padding: "3px 10px", fontSize: "12px" },
          text: "解锁写入",
          onClick: () => wiz.hooks.onOpenGuardSheet?.(tgtConn.connection_id),
        })
      )
    );
  }

  return { cardA, cardB };
}

/**
 * 渲染 CSV 导入 Step 2 完整驾驶舱 + 紧凑执行底栏（保证 1440x900 首屏可见主 CTA）
 */
export function renderCsvImportStep2(wiz, pf) {
  const tables = pf.tables || [];
  if (!tables.length) {
    wiz.goStep(1);
    return;
  }
  if (wiz.csvStep2ActiveIdx < 0 || wiz.csvStep2ActiveIdx >= tables.length) {
    wiz.csvStep2ActiveIdx = 0;
  }
  const activeTable = tables[wiz.csvStep2ActiveIdx];
  const mappings = Array.isArray(activeTable.column_mappings) ? activeTable.column_mappings : [];
  const derived = Array.isArray(activeTable.derived_columns) ? activeTable.derived_columns : [];
  const tgtCols = Array.isArray(activeTable.target_columns) ? activeTable.target_columns : [];
  const useTgtDrop = Boolean(activeTable.target_exists) && wiz.writeMode !== "recreate" && tgtCols.length > 0;
  const tgtColMap = new Map(tgtCols.map((tc) => [String(tc.column_name || "").toLowerCase(), tc]));
  const partKeySet = new Set((activeTable.target_partition_keys || []).map((k) => String(k || "").toLowerCase()));
  const maskRules = wiz.hooks.getMaskRules() || [];
  const maskLabelMap = new Map(maskRules.map((r) => [r.id, r.label]));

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
          text: "← 修改文件与目标",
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

  // Busy preflight bar if visible
  if (wiz.loadingPreflightVisible) {
    wiz._preflightElapsedEl = el("span", { className: "tnum", text: "正在重新体检映射..." });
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

  // Resumable checkpoint banner
  if (pf.resumable_job_id) {
    wiz.stage.appendChild(
      el(
        "div",
        { className: "dm-card dm-row", style: { padding: "10px 14px", background: "color-mix(in srgb, var(--os-accent) 7%, transparent)" } },
        el("span", { className: "dm-title-sm", text: `检测到未完成断点 (${pf.resumable_job_id})，可无损续跑` }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          disabled: wiz.resumingJob,
          style: { padding: "4px 12px", fontSize: "12px" },
          text: wiz.resumingJob ? "续跑中..." : "续跑断点",
          onClick: () => wiz._resumeJobById(pf.resumable_job_id),
        })
      )
    );
  }

  const syncOverrideAndRefresh = ({ silent = true, fullRender = true } = {}) => {
    const keptCnt = mappings.filter((m) => m.keep !== false && String(m.target_column || "").trim()).length;
    activeTable.kept_col_count = keptCnt;
    const prevOv = wiz.tableOverrides.get(activeTable.table_key) || {};
    wiz.tableOverrides.set(activeTable.table_key, {
      ...prevOv,
      tgt_schema: activeTable.tgt_schema,
      tgt_table: activeTable.tgt_table,
      auto_create_target: !activeTable.target_exists || wiz.writeMode === "recreate",
      mapping_source: activeTable.mapping_source || "manual",
      column_mappings: mappings.map((m) => ({ ...m })),
      derived_columns: derived.map((d) => ({ ...d })),
    });
    if (fullRender) wiz.render();
    if (silent) wiz.runPreflightAndProceed({ silentRefresh: true });
  };

  const runCsvRematch = async (mode) => {
    if (wiz.csvSmartMatching || !activeTable.target_exists) return;
    wiz.csvSmartMatching = true;
    wiz.render();
    try {
      const res = await migratorApi.smartMatchCsvColumns({
        file_path: activeTable.csv_path || "",
        csv_columns: activeTable.csv_info?.columns || [],
        csv_options: activeTable.csv_options || {},
        tgt_conn_id: wiz.tgtConnId,
        tgt_schema: activeTable.tgt_schema,
        tgt_table: activeTable.tgt_table,
        mode,
      });
      const prevBySrc = new Map(mappings.map((m) => [String(m.source_column || "").toLowerCase(), m]));
      const nextMaps = (res.column_mappings || []).map((m) => {
        const old = prevBySrc.get(String(m.source_column || "").toLowerCase());
        return { ...m, mask_rule: old?.mask_rule || m.mask_rule || "none" };
      });
      activeTable.column_mappings = nextMaps;
      activeTable.mapping_source = mode === "positional" ? "csv_positional" : "csv_smart";
      const prevOv = wiz.tableOverrides.get(activeTable.table_key) || {};
      wiz.tableOverrides.set(activeTable.table_key, {
        ...prevOv,
        mapping_source: activeTable.mapping_source,
        column_mappings: nextMaps,
        derived_columns: derived.map((d) => ({ ...d })),
      });
      Toast.success(
        `${mode === "positional" ? "按列序映射" : "智能配对"} ${res.matched_count}/${res.total_source_columns} 列`
      );
      wiz.csvSmartMatching = false;
      wiz.runPreflightAndProceed({ silentRefresh: true });
      wiz.render();
    } catch (err) {
      wiz.csvSmartMatching = false;
      Toast.error(err.message || "列配对失败");
      wiz.render();
    }
  };

  // ---------- Unified Sticky Mapping Cockpit Card ----------
  const cockpit = el("div", { className: "dm-card dm-cockpit-card" });

  // Multi-file horizontal tabs when batch importing >1 CSV
  if (tables.length > 1) {
    cockpit.appendChild(
      el(
        "div",
        { className: "dm-cockpit-tabs" },
        ...tables.map((tb, idx) => {
          const cleanName = stripCsvPrefix(tb.src_table || tb.table_key);
          const hasWarn = Number(tb.missing_required_count || 0) > 0 || Number(tb.confirm_count || 0) > 0;
          return el(
            "button",
            {
              type: "button",
              className: `dm-cockpit-tab ${idx === wiz.csvStep2ActiveIdx ? "is-active" : ""}`.trim(),
              onClick: () => {
                wiz.csvStep2ActiveIdx = idx;
                wiz.csvMapFilter = "all";
                wiz.csvMapSearch = "";
                wiz.render();
              },
            },
            el("span", { className: `dm-dot ${hasWarn ? "dm-dot-danger" : "dm-dot-ok"}` }),
            el("span", { className: "mono", text: cleanName })
          );
        })
      )
    );
  }

  // Cockpit Header (replaces old redundant summary card + eliminates 5-pill soup & csv. prefix!)
  const cleanSrcName = stripCsvPrefix(activeTable.src_table || activeTable.table_key);
  const tgtRef = activeTable.tgt_schema ? `${activeTable.tgt_schema}.${activeTable.tgt_table}` : activeTable.tgt_table;
  const routeInfo = formatSpeedRouteLabel(activeTable.highway);

  cockpit.appendChild(
    el(
      "div",
      { className: "dm-cockpit-hd" },
      el(
        "div",
        { className: "dm-flex-row", style: { minWidth: "0", gap: "8px" } },
        el("span", { className: "mono dm-title-sm", style: { fontSize: "13.5px" }, text: `${cleanSrcName} → ${tgtRef}` }),
        el("span", {
          className: activeTable.target_exists ? "dm-tag dm-tag-muted" : "dm-tag dm-tag-info",
          text: activeTable.target_exists ? "已有表" : "自动建表",
        }),
        el("span", {
          className: "dm-muted tnum",
          text: `约 ${fmtRows(activeTable.estimated_rows)} 行`,
        })
      ),
      el(
        "div",
        { className: "dm-flex-row", style: { gap: "6px" } },
        el("button", {
          type: "button",
          className: `dm-route-pill dm-tag dm-tag-${routeInfo.tone}`,
          title: "点击查看通道路由与零解析条件说明",
          text: routeInfo.label,
          onClick: () => openSpeedRouteSheet({ route: activeTable.highway, mode: "csv_import" }),
        }),
        el("button", {
          type: "button",
          className: "mac-btn",
          style: { padding: "3px 9px", fontSize: "12px" },
          text: "更多设置 ›",
          onClick: () =>
            openMappingSheet({
              tablePlan: activeTable,
              srcConnId: wiz.srcConnId,
              tgtConnId: wiz.tgtConnId,
              jobMode: "csv_import",
              maskRules,
              onSave: (ov) => {
                wiz.tableOverrides.set(activeTable.table_key, {
                  ...(wiz.tableOverrides.get(activeTable.table_key) || {}),
                  ...ov,
                });
                clearTableStrategyDraft(wiz, activeTable.table_key);
                wiz.runPreflightAndProceed();
              },
            }),
        })
      )
    )
  );

  // Compute counts for filter pills
  const isRowMapped = (col) => col.keep !== false && Boolean(String(col.target_column || "").trim() || !useTgtDrop);
  const isRowAttention = (col) => {
    if (!isRowMapped(col)) return false;
    return (
      Boolean(col.target_col_missing) ||
      col.diag_level === "manual_confirm" ||
      col.diag_level === "semantic_warn" ||
      col.diag_level === "precision_adjust"
    );
  };

  const missingReqs = Array.isArray(activeTable.missing_required_target_cols)
    ? activeTable.missing_required_target_cols
    : [];
  const uncoveredReqs = missingReqs.filter((req) => {
    const low = String(req.column_name || "").toLowerCase();
    return (
      !mappings.some((m) => m.keep !== false && String(m.target_column || "").toLowerCase() === low) &&
      !derived.some((d) => d.keep !== false && String(d.target_column || "").toLowerCase() === low)
    );
  });

  const mappedCount = mappings.filter(isRowMapped).length;
  const unmappedCount = mappings.length - mappedCount;
  const rowWarnCount = mappings.filter(isRowAttention).length;
  const totalAttentionCount = rowWarnCount + uncoveredReqs.length;

  const filterBar = el(
    "div",
    { className: "dm-filter-pills" },
    ...[
      ["all", `全部 (${mappings.length})`],
      ["mapped", `已映射 (${mappedCount})`],
      ["unmapped", `未映射 (${unmappedCount})`],
      ["attention", `需关注 (${totalAttentionCount})`, totalAttentionCount > 0],
    ].map(([fid, label, isAlert]) =>
      el("button", {
        type: "button",
        className: `dm-filter-pill ${wiz.csvMapFilter === fid ? "is-active" : ""} ${isAlert ? "is-alert" : ""}`.trim(),
        text: label,
        onClick: () => {
          wiz.csvMapFilter = fid;
          wiz.render();
        },
      })
    )
  );

  const rowsListHost = el("div", { className: "dm-cockpit-scroll" });

  const searchInp = el("input", {
    type: "search",
    className: "mac-input dm-cockpit-search",
    placeholder: "搜列...",
    value: wiz.csvMapSearch || "",
    onInput: (e) => {
      wiz.csvMapSearch = e.target.value;
      renderMappingRowsOnly();
    },
  });

  const actionGroup = el(
    "div",
    { className: "dm-flex-row", style: { gap: "5px" } },
    useTgtDrop
      ? el("button", {
          type: "button",
          className: "mac-btn",
          disabled: wiz.csvSmartMatching,
          style: { padding: "3px 9px", fontSize: "12px" },
          text: wiz.csvSmartMatching ? "配对中..." : "智能配对",
          onClick: () => runCsvRematch("smart"),
        })
      : null,
    useTgtDrop
      ? el("button", {
          type: "button",
          className: "mac-btn",
          disabled: wiz.csvSmartMatching,
          style: { padding: "3px 9px", fontSize: "12px" },
          text: "按列序",
          onClick: () => runCsvRematch("positional"),
        })
      : null,
    el("button", {
      type: "button",
      className: "mac-btn",
      style: { padding: "3px 9px", fontSize: "12px" },
      text: "映射预览",
      onClick: () =>
        openCsvMappedPreviewSheet({
          tablePlan: activeTable,
          tgtConnId: wiz.tgtConnId,
          writeMode: wiz.writeMode,
          variables: { ...wiz.extraVariables, biz_date: wiz.bizDate },
        }),
    }),
    el("button", {
      type: "button",
      className: `mac-btn ${wiz.csvInlineDerivedOpen ? "is-active-soft" : ""}`.trim(),
      style: { padding: "3px 9px", fontSize: "12px" },
      text: "+ 常量列",
      onClick: () => {
        wiz.csvInlineDerivedOpen = !wiz.csvInlineDerivedOpen;
        wiz.render();
      },
    })
  );

  cockpit.appendChild(
    el(
      "div",
      { className: "dm-cockpit-toolbar" },
      el("div", { className: "dm-flex-row", style: { gap: "6px" } }, filterBar, searchInp),
      actionGroup
    )
  );

  // 1-Click Missing Required / Partition Key Fix Banner
  if (uncoveredReqs.length > 0 && wiz.csvMapFilter !== "mapped") {
    const addReqDerived = (req) => {
      if (!derived.some((d) => String(d.target_column || "").toLowerCase() === String(req.column_name).toLowerCase())) {
        derived.push({
          expr: req.suggested_expr || "'${biz_date}'",
          target_column: req.column_name,
          target_type: req.data_type || "VARCHAR(64)",
          keep: true,
        });
      }
    };
    cockpit.appendChild(
      el(
        "div",
        { className: "dm-cockpit-fix-bar" },
        el(
          "div",
          { className: "dm-flex-between" },
          el("span", {
            className: "dm-title-sm",
            style: { color: "var(--status-danger)" },
            text: `目标表有 ${uncoveredReqs.length} 个必填 / 分区列未映射`,
          }),
          el("button", {
            type: "button",
            className: "mac-btn",
            style: { padding: "2px 10px", fontSize: "11.5px" },
            text: "全部补值",
            onClick: () => {
              for (const req of uncoveredReqs) addReqDerived(req);
              activeTable.derived_columns = derived;
              syncOverrideAndRefresh();
            },
          })
        ),
        el(
          "div",
          { className: "dm-chips" },
          uncoveredReqs.map((req) => {
            const candidate = useTgtDrop && !req.is_partition_key ? findFuzzyCandidateCsvCol(req.column_name, mappings) : null;
            return el(
              "span",
              { className: "dm-chip mono" },
              el("span", { text: `${req.column_name}${req.is_partition_key ? " [分区]" : ""}` }),
              candidate
                ? el("button", {
                    type: "button",
                    className: "mac-btn",
                    style: { padding: "1px 6px", fontSize: "11px", color: "var(--os-accent)" },
                    title: `将 CSV 列 ${candidate.source_column} 映射到 ${req.column_name}`,
                    text: `匹配 ${candidate.source_column}`,
                    onClick: () => {
                      candidate.target_column = req.column_name;
                      candidate.target_type = req.data_type || candidate.target_type || "";
                      candidate.keep = true;
                      candidate.match_reason = "推荐配对";
                      activeTable.mapping_source = "manual";
                      syncOverrideAndRefresh();
                    },
                  })
                : null,
              el("button", {
                type: "button",
                className: "mac-btn",
                style: { padding: "1px 6px", fontSize: "11px" },
                text: `+ ${req.suggested_expr || "'${biz_date}'"}`,
                onClick: () => {
                  addReqDerived(req);
                  activeTable.derived_columns = derived;
                  syncOverrideAndRefresh();
                },
              })
            );
          })
        )
      )
    );
  }

  // Render Mapping Rows (updates independently when typing in search input!)
  const renderMappingRowsOnly = () => {
    clearEl(rowsListHost);
    const q = String(wiz.csvMapSearch || "").trim().toLowerCase();
    const usedTargets = new Set(
      mappings
        .filter((m) => m.keep !== false && String(m.target_column || "").trim())
        .map((m) => String(m.target_column).trim().toLowerCase())
    );

    const visibleCols = mappings.filter((col) => {
      const mapped = isRowMapped(col);
      if (wiz.csvMapFilter === "mapped" && !mapped) return false;
      if (wiz.csvMapFilter === "unmapped" && mapped) return false;
      if (wiz.csvMapFilter === "attention" && !isRowAttention(col)) return false;
      if (q) {
        const hay = `${col.source_column || ""} ${col.target_column || ""} ${col.source_type || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    if (!visibleCols.length) {
      rowsListHost.appendChild(
        el("div", {
          className: "dm-muted",
          style: { textAlign: "center", padding: "24px 16px" },
          text:
            wiz.csvMapFilter === "attention" && uncoveredReqs.length > 0
              ? "其余已映射列均无类型告警，请补齐上方必填/分区列即可"
              : "当前筛选条件下无匹配列",
        })
      );
      return;
    }

    for (const col of visibleCols) {
      const mapped = isRowMapped(col);
      const sampleVal =
        Array.isArray(col.sample_values) && col.sample_values.length ? String(col.sample_values[0]) : "";

      const cb = el("input", {
        type: "checkbox",
        checked: mapped,
        onChange: (e) => {
          col.keep = e.target.checked;
          if (col.keep && !col.target_column && !useTgtDrop) {
            col.target_column = col.source_column;
          } else if (!col.keep && useTgtDrop) {
            col.target_column = "";
          }
          activeTable.mapping_source = "manual";
          syncOverrideAndRefresh();
        },
      });

      const srcCell = el(
        "div",
        { style: { minWidth: "0" } },
        el(
          "div",
          { className: "dm-flex-row", style: { gap: "5px", flexWrap: "nowrap" } },
          el("span", { className: "mono dm-title-sm dm-ellipsis", title: col.source_column || "", text: col.source_column || "" }),
          col.match_reason && mapped && !["精确同名", "同名推导", "手工选定"].includes(col.match_reason)
            ? el("span", { className: "dm-muted", style: { fontSize: "10.5px", flexShrink: "0" }, text: col.match_reason })
            : null
        ),
        el(
          "div",
          { className: "dm-flex-row", style: { gap: "5px", marginTop: "2px", flexWrap: "nowrap" } },
          el("span", { className: "mono dm-muted", style: { fontSize: "11px", flexShrink: "0" }, text: col.source_type || "TEXT" }),
          sampleVal
            ? el("span", {
                className: "dm-csv-sample-pill mono",
                title: sampleVal,
                text: sampleVal.length > 22 ? `${sampleVal.slice(0, 22)}…` : sampleVal,
              })
            : null
        )
      );

      let tgtControl;
      if (useTgtDrop) {
        tgtControl = createTargetColumnCombobox({
          targetColumns: tgtCols,
          partKeySet,
          usedColumns: usedTargets,
          currentValue: String(col.target_column || ""),
          onChange: (v) => {
            col.target_column = v;
            col.keep = Boolean(v);
            const hit = tgtColMap.get(String(v || "").toLowerCase());
            col.target_type = hit ? String(hit.data_type || "") : "";
            col.match_reason = v ? "手工选定" : "未映射";
            activeTable.mapping_source = "manual";
            syncOverrideAndRefresh();
          },
        });
      } else {
        tgtControl = el(
          "div",
          { className: "dm-flex-row", style: { gap: "6px", flexWrap: "nowrap", width: "100%" } },
          el("input", {
            type: "text",
            className: "mac-input mono",
            value: col.target_column || col.source_column || "",
            style: { flex: "1", minWidth: "100px", padding: "4px 7px", fontSize: "12px" },
            onChange: (e) => {
              col.target_column = e.target.value.trim();
              activeTable.mapping_source = "manual";
              syncOverrideAndRefresh({ fullRender: false });
            },
          }),
          el("input", {
            type: "text",
            className: "mac-input mono",
            value: col.target_type || col.source_type || "VARCHAR(255)",
            style: { width: "116px", padding: "4px 6px", fontSize: "11.5px" },
            onChange: (e) => {
              col.target_type = e.target.value.trim();
              syncOverrideAndRefresh({ fullRender: false });
            },
          })
        );
      }

      // Trailing slot: ONLY show actual issues + progressive-disclosure masking trigger
      const trailingNodes = [];
      if (mapped) {
        if (col.target_col_missing) {
          trailingNodes.push(el("span", { className: "dm-tag dm-tag-prod", title: col.diag_note || "", text: "缺列" }));
        } else if (col.diag_level === "manual_confirm") {
          trailingNodes.push(el("span", { className: "dm-tag dm-tag-prod", title: col.diag_note || "", text: "需确认" }));
        } else if (col.diag_level === "semantic_warn" || col.diag_level === "precision_adjust") {
          trailingNodes.push(el("span", { className: "dm-tag dm-tag-uat", title: col.diag_note || "", text: "提醒" }));
        }

        const ruleId = col.mask_rule || "none";
        if (ruleId && ruleId !== "none") {
          const rLabel = maskLabelMap.get(ruleId) || ruleId;
          trailingNodes.push(
            el(
              "span",
              { className: "dm-mask-active-pill" },
              el("button", {
                type: "button",
                className: "dm-mask-active-lbl",
                text: rLabel,
                title: "点击切换脱敏规则",
                onClick: () =>
                  openMaskRulePickerSheet({
                    colName: col.target_column || col.source_column,
                    currentRule: ruleId,
                    maskRules,
                    onSelect: (nextRule) => {
                      col.mask_rule = nextRule;
                      syncOverrideAndRefresh();
                    },
                  }),
              }),
              el("button", {
                type: "button",
                className: "dm-chip-x",
                text: "×",
                title: "清除脱敏",
                onClick: () => {
                  col.mask_rule = "none";
                  syncOverrideAndRefresh();
                },
              })
            )
          );
        } else {
          trailingNodes.push(
            el("button", {
              type: "button",
              className: "dm-mask-ghost-btn",
              text: "脱敏",
              title: "为该列配置写入脱敏规则",
              onClick: () =>
                openMaskRulePickerSheet({
                  colName: col.target_column || col.source_column,
                  currentRule: "none",
                  maskRules,
                  zeroParseNote: routeInfo.zeroParse
                    ? "提示：开启字段脱敏后，DWS 通道将自动切换为多核流式解析 COPY 以执行脱敏计算。"
                    : "",
                  onSelect: (nextRule) => {
                    col.mask_rule = nextRule;
                    syncOverrideAndRefresh();
                  },
                }),
            })
          );
        }
      }

      rowsListHost.appendChild(
        el(
          "div",
          { className: `dm-map-row ${mapped ? "" : "is-unkept"}`.trim() },
          cb,
          srcCell,
          el("span", { className: "dm-muted", style: { textAlign: "center" }, text: "→" }),
          tgtControl,
          el("div", { className: "dm-map-row-trail" }, ...trailingNodes)
        )
      );
    }
  };

  renderMappingRowsOnly();
  cockpit.appendChild(rowsListHost);

  // Derived / constant columns footer inside cockpit
  if (derived.length || wiz.csvInlineDerivedOpen) {
    const foot = el("div", { className: "dm-csv-map-foot" });
    if (derived.length) {
      foot.appendChild(
        el(
          "div",
          { className: "dm-chips" },
          derived.map((d, dIdx) =>
            el(
              "span",
              { className: "dm-chip mono" },
              el("span", { text: `${d.expr} → ${d.target_column}` }),
              el("button", {
                type: "button",
                className: "dm-chip-x",
                text: "×",
                onClick: () => {
                  derived.splice(dIdx, 1);
                  activeTable.derived_columns = derived;
                  syncOverrideAndRefresh();
                },
              })
            )
          )
        )
      );
    }
    if (wiz.csvInlineDerivedOpen) {
      const colInp = el("input", {
        type: "text",
        className: "mac-input mono",
        placeholder: "目标列名（如 dt）",
        style: { width: "148px", padding: "4px 8px", fontSize: "12px" },
      });
      const valInp = el("input", {
        type: "text",
        className: "mac-input mono",
        placeholder: "常量或变量，如 '${biz_date}'",
        value: "'${biz_date}'",
        style: { flex: "1", minWidth: "180px", padding: "4px 8px", fontSize: "12px" },
      });
      foot.appendChild(
        el(
          "div",
          { className: "dm-flex-row", style: { gap: "6px" } },
          colInp,
          valInp,
          el("button", {
            type: "button",
            className: "mac-btn mac-btn-primary",
            style: { padding: "4px 10px", fontSize: "12px" },
            text: "添加",
            onClick: () => {
              const tc = colInp.value.trim();
              const ex = valInp.value.trim();
              if (!tc || !ex) return Toast.error("请填写目标列名与常量值");
              derived.push({ expr: ex, target_column: tc, target_type: "VARCHAR(64)", keep: true });
              activeTable.derived_columns = derived;
              wiz.csvInlineDerivedOpen = false;
              syncOverrideAndRefresh();
            },
          })
        )
      );
    }
    cockpit.appendChild(foot);
  }

  wiz.stage.appendChild(cockpit);

  // ---------- Unified Strategy Hero Card + Compact Perf Bar ----------
  wiz.stage.appendChild(renderStrategyHeroCard(wiz, pf, { jobMode: "csv_import" }));
  wiz.stage.appendChild(renderCompactPerfBar(wiz, pf, { jobMode: "csv_import" }));

  // ---------- Bottom Primary CTA Row ----------
  const totalKept = tables.reduce(
    (acc, t) => acc + (t.column_mappings || []).filter((m) => m.keep !== false && String(m.target_column || "").trim()).length,
    0
  );
  const totalCols = tables.reduce((acc, t) => acc + (t.column_mappings || []).length, 0);
  const diagCfg = wiz.hooks.getDiagnostic?.();

  wiz.stage.appendChild(
    el(
      "div",
      { className: "dm-flex-between" },
      el(
        "div",
        { className: "dm-flex-row" },
        el("span", {
          className: "dm-muted tnum",
          text: `${tables.length} 文件 · ${totalKept}/${totalCols} 列 · 约 ${fmtRows(pf.total_estimated_rows)} 行`,
        }),
        diagCfg?.enabled
          ? el("button", {
              type: "button",
              className: "dm-tag dm-tag-uat tnum",
              style: { border: "none", cursor: "pointer" },
              text: `诊断已开 · ≥${diagCfg.slow_threshold_ms || 1000}ms`,
              onClick: () => wiz.hooks.onOpenDiagnosticSettings?.(),
            })
          : null
      ),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        disabled: wiz.startingJob || wiz.loadingPreflightVisible,
        text: wiz.startingJob
          ? "正在唤醒通道..."
          : wiz.loadingPreflightVisible
          ? "重新体检中..."
          : "开始极速导入",
        onClick: () => wiz._confirmAndStartJob(),
      })
    )
  );
}
