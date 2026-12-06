/**
 * 插件核心工作流弹窗集合 (modals.js):
 * 1. AI 批量推断配置 -> 前后对比预览 -> 勾选采纳弹窗
 * 2. 历史模板 Excel 回导弹窗
 * 3. 导出前自动补拉体检摘要与确认导出弹窗
 */

import { badge, clearEl, el } from "/js/core/dom.js";
import { Modal } from "/js/ui/modal.js";
import { createTaskId } from "/js/ui/task_activity_bar.js";
import { Toast } from "/js/ui/toast.js";
import { cbhbApi } from "../api.js";

const FIELD_LABELS = {
  asset_catalog: "资产目录",
  table_type: "表类型",
  master_replica_flag: "主副本",
  replica_source_system: "副本来源",
  storage_mode: "存储方式",
  retention_period: "存储期限",
  cleanup_method: "清理方式",
  retention_policy: "保留策略",
  is_trade_log: "交易日志表",
  logical_pk: "逻辑主键",
  business_pk: "业务主键",
};

function fmtVal(val) {
  if (Array.isArray(val)) return val.length ? val.join(", ") : "（空）";
  const s = String(val ?? "").trim();
  return s || "（空）";
}

/**
 * 1. AI 批量推断（先预览对比，用户勾选采纳后才写库）
 */
export function openAiInferModal({
  workspace,
  llmModels = [],
  initialTables = [],
  activityBar = null,
  onAdopted = null,
}) {
  if (!workspace) return;
  const allTables = (workspace.tables || []).map((t) => t.table_name);
  const incompleteTables = (workspace.tables || []).filter((t) => !t.is_gov_complete).map((t) => t.table_name);

  let scopeMode = initialTables.length ? "SELECTED" : incompleteTables.length ? "INCOMPLETE" : "ALL";
  const targets = new Set(["governance", "logical_pk", "business_pk"]);
  const enabledModels = (llmModels || []).filter((m) => m.enabled !== false);
  let selectedProviderId = enabledModels[0]?.provider_id || "";
  let selectedModel = enabledModels[0]?.model || enabledModels[0]?.id || "";
  let running = false;
  let previewData = null;
  let adoptMode = "fill_empty";
  const checkedTables = new Set();

  const body = el("div", { className: "cbhb-modal-body" });
  const footerWrap = el("div", { className: "cbhb-modal-footer-inline" });

  const resolveTargetTables = () => {
    if (scopeMode === "SELECTED" && initialTables.length) return initialTables;
    if (scopeMode === "INCOMPLETE") return incompleteTables;
    return allTables;
  };

  const renderContent = () => {
    clearEl(body);
    clearEl(footerWrap);

    if (!previewData) {
      const targetList = resolveTargetTables();
      const modelSelect = el(
        "select",
        {
          className: "mac-input mac-input-sm",
          onChange: (e) => {
            const idx = Number(e.target.value);
            const item = enabledModels[idx];
            if (item) {
              selectedProviderId = item.provider_id || "";
              selectedModel = item.model || item.id || "";
            }
          },
        },
        enabledModels.length
          ? enabledModels.map((m, idx) =>
              el("option", {
                value: String(idx),
                selected: idx === 0,
                text: `${m.provider_name || m.provider_id || "AI"} / ${m.model || m.id || ""}`,
              })
            )
          : [el("option", { value: "", text: "使用底座默认 AI 模型（请确保已在设置页配置 API Key）" })]
      );

      body.appendChild(
        el(
          "div",
          { className: "cbhb-form-grid" },
          el(
            "label",
            { className: "cbhb-form-field" },
            el("span", { className: "cbhb-form-label", text: "AI 模型（复用底座配置与 API Key）" }),
            modelSelect
          ),
          el(
            "label",
            { className: "cbhb-form-field" },
            el("span", { className: "cbhb-form-label", text: "待推断表范围" }),
            el(
              "select",
              {
                className: "mac-input mac-input-sm",
                onChange: (e) => {
                  scopeMode = e.target.value;
                  renderContent();
                },
              },
              [
                initialTables.length ? ["SELECTED", `当前已勾选表 (${initialTables.length} 张)`] : null,
                ["INCOMPLETE", `治理属性存在缺项的表 (${incompleteTables.length} 张)`],
                ["ALL", `当前 Schema 全部表 (${allTables.length} 张)`],
              ]
                .filter(Boolean)
                .map(([v, label]) => el("option", { value: v, selected: scopeMode === v, text: label }))
            )
          )
        )
      );

      body.appendChild(
        el(
          "div",
          { className: "cbhb-switch-list" },
          el("div", { className: "cbhb-form-label", text: "推断内容（严格限定从当前渤海词表挑选；不猜测外键）" }),
          [
            ["governance", "目录表级治理属性（资产目录、表类型、主副本、副本来源、存储期限、清理方式、保留策略）"],
            ["logical_pk", "逻辑主键（仅针对无物理主键的表自动推断）"],
            ["business_pk", "业务主键（代理键表自动区分技术流水号与自然业务主键）"],
          ].map(([key, label]) =>
            el(
              "label",
              { className: "cbhb-check-line" },
              el("input", {
                type: "checkbox",
                checked: targets.has(key),
                onChange: (e) => {
                  if (e.target.checked) targets.add(key);
                  else targets.delete(key);
                },
              }),
              el("span", { text: label })
            )
          )
        )
      );

      body.appendChild(
        el("div", {
          className: "muted",
          style: { fontSize: "12px", marginTop: "6px" },
          text: `本次将对 ${targetList.length} 张表生成 AI 推断预览。推断结果不会直接写入数据库，需由你在下一步勾选采纳后才生效。`,
        })
      );

      footerWrap.appendChild(
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-ghost",
          disabled: running,
          text: "取消",
          onClick: () => Modal.close("cancel"),
        })
      );
      footerWrap.appendChild(
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          disabled: running || targetList.length === 0,
          text: running ? "AI 推断中..." : `开始生成预览 (${targetList.length} 张表)`,
          onClick: async () => {
            if (!targets.size) {
              Toast.warn("请至少勾选一项推断内容");
              return;
            }
            running = true;
            renderContent();
            const taskId = createTaskId("cbhb_ai");
            activityBar?.track?.(taskId, "AI 批量推断元数据（预览）");
            try {
              const res = await cbhbApi.aiInferPreview(
                {
                  connection_id: workspace.connection_id,
                  schema_name: workspace.schema_name,
                  table_names: targetList,
                  targets: Array.from(targets),
                  provider_id: selectedProviderId,
                  model: selectedModel,
                  batch_size: 12,
                },
                { taskId }
              );
              previewData = res;
              checkedTables.clear();
              for (const p of res.proposals || []) {
                if ((p.changed_fields || []).length > 0) {
                  checkedTables.add(p.table_name);
                }
              }
            } catch (err) {
              Toast.error(err.message || "AI 推断失败");
            } finally {
              running = false;
              renderContent();
            }
          },
        })
      );
      return;
    }

    // Step 2: 前后对比预览表
    const proposals = previewData.proposals || [];
    const ctrlBar = el(
      "div",
      { className: "cbhb-toolbar-row" },
      badge(`生成 ${proposals.length} 张表提案`, "info"),
      el(
        "select",
        {
          className: "mac-input mac-input-sm",
          onChange: (e) => {
            adoptMode = e.target.value;
          },
        },
        el("option", { value: "fill_empty", selected: adoptMode === "fill_empty", text: "采纳模式：仅补齐空缺项（保护人工/历史值）" }),
        el("option", { value: "overwrite", selected: adoptMode === "overwrite", text: "采纳模式：覆盖已填项" })
      ),
      el("button", {
        type: "button",
        className: "btn btn-xs btn-ghost",
        text: "全选",
        onClick: () => {
          for (const p of proposals) checkedTables.add(p.table_name);
          renderContent();
        },
      }),
      el("button", {
        type: "button",
        className: "btn btn-xs btn-ghost",
        text: "仅选有空缺补齐项",
        onClick: () => {
          checkedTables.clear();
          for (const p of proposals) {
            if ((p.empty_fill_fields || []).length > 0) checkedTables.add(p.table_name);
          }
          renderContent();
        },
      }),
      el("button", {
        type: "button",
        className: "btn btn-xs btn-ghost",
        text: "清空勾选",
        onClick: () => {
          checkedTables.clear();
          renderContent();
        },
      })
    );
    body.appendChild(ctrlBar);

    const tbody = el(
      "tbody",
      {},
      proposals.length
        ? proposals.map((p) => {
            const isChecked = checkedTables.has(p.table_name);
            const diffNodes = [];
            for (const [k, sval] of Object.entries(p.suggested || {})) {
              const cval = (p.current || {})[k];
              const isChanged = (p.changed_fields || []).includes(k);
              diffNodes.push(
                el(
                  "div",
                  { className: `cbhb-diff-line ${isChanged ? "is-changed" : ""}`.trim() },
                  el("span", { className: "cbhb-diff-key", text: `${FIELD_LABELS[k] || k}: ` }),
                  el("span", { className: "muted", text: fmtVal(cval) }),
                  el("span", { text: " → " }),
                  el("strong", { text: fmtVal(sval) })
                )
              );
            }
            return el(
              "tr",
              {},
              el(
                "td",
                { className: "cbhb-col-chk" },
                el("input", {
                  type: "checkbox",
                  checked: isChecked,
                  onChange: (e) => {
                    if (e.target.checked) checkedTables.add(p.table_name);
                    else checkedTables.delete(p.table_name);
                    renderContent();
                  },
                })
              ),
              el(
                "td",
                {},
                el("div", { className: "mono", text: p.table_name }),
                el("div", { className: "muted", style: { fontSize: "11px" }, text: p.table_comment || "" })
              ),
              el("td", {}, diffNodes.length ? diffNodes : el("span", { className: "muted", text: "无建议变更" })),
              el(
                "td",
                {},
                el("div", { style: { fontSize: "12px" }, text: p.reason || "-" }),
                (p.warnings || []).length
                  ? el("div", { className: "cbhb-warn-text", text: p.warnings.join("；") })
                  : null
              )
            );
          })
        : [el("tr", {}, el("td", { colSpan: "4", className: "cbhb-empty-cell", text: "未生成有效推断提案。" }))]
    );

    body.appendChild(
      el(
        "div",
        { className: "cbhb-table-wrap", style: { maxHeight: "52vh" } },
        el(
          "table",
          { className: "cbhb-table" },
          el(
            "thead",
            {},
            el(
              "tr",
              {},
              el("th", { className: "cbhb-col-chk", text: "采纳" }),
              el("th", { text: "表名" }),
              el("th", { text: "前后对比（当前值 → AI 建议值）" }),
              el("th", { text: "推断依据 / 提示" })
            )
          ),
          tbody
        )
      )
    );

    footerWrap.appendChild(
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-ghost",
        text: "返回重选",
        onClick: () => {
          previewData = null;
          renderContent();
        },
      })
    );
    footerWrap.appendChild(
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        disabled: checkedTables.size === 0 || running,
        text: `确认采纳并保存 (${checkedTables.size} 张表)`,
        onClick: async () => {
          const items = proposals
            .filter((p) => checkedTables.has(p.table_name))
            .map((p) => ({ table_name: p.table_name, suggested: p.suggested || {} }));
          if (!items.length) return;
          running = true;
          renderContent();
          try {
            const res = await cbhbApi.aiAdopt({
              connection_id: workspace.connection_id,
              schema_name: workspace.schema_name,
              items,
              mode: adoptMode,
            });
            Toast.success(res.message || `已采纳 ${res.adopted_count} 张表`);
            Modal.close("adopted");
            await onAdopted?.();
          } catch (err) {
            Toast.error(err.message || "采纳保存失败");
          } finally {
            running = false;
            renderContent();
          }
        },
      })
    );
  };

  renderContent();
  Modal.open({
    title: "AI 批量推断元数据（先预览对比，勾选后再落库）",
    width: "min(960px, 95vw)",
    body,
    footer: [footerWrap],
  });
}

/**
 * 2. 历史模板 Excel 回导弹窗
 */
export function openHistoryImportModal({ workspace, onImported = null }) {
  if (!workspace) return;
  let chosenFile = null;
  let mergeMode = "fill_empty";
  let uploading = false;
  let resultBox = el("div");

  const fileInput = el("input", {
    type: "file",
    accept: ".xlsx,.xls",
    className: "mac-input mac-input-sm",
    onChange: (e) => {
      chosenFile = e.target.files?.[0] || null;
      syncBtn();
    },
  });

  const submitBtn = el("button", {
    type: "button",
    className: "mac-btn mac-btn-primary",
    disabled: true,
    text: "开始回导",
    onClick: async () => {
      if (!chosenFile || uploading) return;
      uploading = true;
      syncBtn();
      try {
        const res = await cbhbApi.importHistory(chosenFile, {
          connectionId: workspace.connection_id,
          schemaName: workspace.schema_name,
          mergeMode,
          progressId: createTaskId("cbhb_imp"),
        });
        Toast.success(res.message || "历史模板回导成功");
        clearEl(
          resultBox,
          el(
            "div",
            { className: "cbhb-preflight-ok" },
            el("strong", { text: `回导完成：${res.filename}` }),
            el("div", {
              text: `回填表配置 ${res.imported_tables} 张 · 外键关系 ${res.imported_relations} 条 · 字段覆写 ${res.column_overrides_saved} 条`,
            })
          )
        );
        await onImported?.();
      } catch (err) {
        Toast.error(err.message || "回导历史模板失败");
      } finally {
        uploading = false;
        syncBtn();
      }
    },
  });

  const syncBtn = () => {
    submitBtn.disabled = !chosenFile || uploading;
    submitBtn.textContent = uploading ? "解析回填中..." : "开始回导";
  };

  const body = el(
    "div",
    { className: "cbhb-modal-body" },
    el("div", {
      className: "muted",
      style: { fontSize: "12.5px", lineHeight: "1.5" },
      text: "上传已填写的历史 Model_4_PG.xlsx 或 Model_4_DWS.xlsx，系统将自动提取「目录」治理属性、「所有字段/索引」主键与业务主键、「关系」外键以及新出现的资产目录词条，回填至当前 Schema 工作区。",
    }),
    el(
      "div",
      { className: "cbhb-form-grid" },
      el("label", { className: "cbhb-form-field" }, el("span", { className: "cbhb-form-label", text: "选择历史模板文件 (.xlsx)" }), fileInput),
      el(
        "label",
        { className: "cbhb-form-field" },
        el("span", { className: "cbhb-form-label", text: "合并策略" }),
        el(
          "select",
          {
            className: "mac-input mac-input-sm",
            onChange: (e) => {
              mergeMode = e.target.value;
            },
          },
          el("option", { value: "fill_empty", selected: true, text: "仅补齐空缺项（保护已手动修改项）" }),
          el("option", { value: "overwrite", text: "覆盖当前 Schema 已有配置" })
        )
      )
    ),
    resultBox
  );

  Modal.open({
    title: `历史模板回导（${workspace.schema_name}）`,
    width: "min(620px, 92vw)",
    body,
    footer: [
      el("button", { type: "button", className: "mac-btn mac-btn-ghost", text: "关闭", onClick: () => Modal.close("close") }),
      submitBtn,
    ],
  });
}

/**
 * 3. 导出前自动补拉体检摘要与确认导出弹窗
 */
export function openExportPreflightModal({
  workspace,
  selectedTables = [],
  activityBar = null,
  onJumpToFix = null,
}) {
  if (!workspace) return;
  const s = workspace.schema_settings || {};
  let templateProfile = s.template_profile || "AUTO";
  let exportScope = s.export_scope || "ALL";
  let includeViews = Boolean(s.include_views);
  let includeNonPk = Boolean(s.include_non_pk_indexes);
  let fillExtStd = Boolean(s.fill_extended_std_cols);
  let loading = true;
  let exporting = false;
  let report = null;

  const body = el("div", { className: "cbhb-modal-body" });
  const footerWrap = el("div", { className: "cbhb-modal-footer-inline" });

  const buildPayload = () => ({
    connection_id: workspace.connection_id,
    schema_name: workspace.schema_name,
    template_profile: templateProfile,
    export_scope: exportScope,
    include_views: includeViews,
    include_non_pk_indexes: includeNonPk,
    fill_extended_std_cols: fillExtStd,
    selected_tables: selectedTables,
    auto_fetch_uncached: true,
  });

  const runPreflight = async () => {
    loading = true;
    render();
    const taskId = createTaskId("cbhb_chk");
    activityBar?.track?.(taskId, "导出前补拉元数据与体检");
    try {
      report = await cbhbApi.exportPreflight(buildPayload(), { taskId });
    } catch (err) {
      Toast.error(err.message || "导出前体检失败");
      report = null;
    } finally {
      loading = false;
      render();
    }
  };

  const runExport = async () => {
    exporting = true;
    render();
    const taskId = createTaskId("cbhb_exp");
    activityBar?.track?.(taskId, "生成渤海银行元数据模板 Excel");
    try {
      const eff = report?.resolved_template_profile || workspace.resolved_template_profile || "PG";
      const fname = await cbhbApi.exportExcel(buildPayload(), {
        taskId,
        fallbackName: `Model_4_${eff}_${workspace.schema_name}.xlsx`,
      });
      Toast.success(`已导出模板文件：${fname}`);
      Modal.close("exported");
    } catch (err) {
      Toast.error(err.message || "导出模板失败");
    } finally {
      exporting = false;
      render();
    }
  };

  const render = () => {
    clearEl(body);
    clearEl(footerWrap);

    const optRow = el(
      "div",
      { className: "cbhb-toolbar-row" },
      el(
        "select",
        {
          className: "mac-input mac-input-sm",
          onChange: (e) => {
            templateProfile = e.target.value;
            runPreflight();
          },
        },
        [
          ["AUTO", `自动匹配 (${workspace.resolved_template_profile})`],
          ["PG", "PG 版 (29列/17列)"],
          ["DWS", "DWS 版 (28列/18列)"],
        ].map(([v, label]) => el("option", { value: v, selected: templateProfile === v, text: label }))
      ),
      el(
        "select",
        {
          className: "mac-input mac-input-sm",
          onChange: (e) => {
            exportScope = e.target.value;
            runPreflight();
          },
        },
        [
          ["ALL", "全量表"],
          ["BOUND_ONLY", "仅已落标表"],
          ["SELECTED", `已勾选表 (${selectedTables.length})`],
        ].map(([v, label]) => el("option", { value: v, selected: exportScope === v, text: label }))
      ),
      el(
        "label",
        { className: "cbhb-check-line" },
        el("input", {
          type: "checkbox",
          checked: includeNonPk,
          onChange: (e) => {
            includeNonPk = e.target.checked;
          },
        }),
        el("span", { text: "含普通/唯一索引" })
      ),
      el(
        "label",
        { className: "cbhb-check-line" },
        el("input", {
          type: "checkbox",
          checked: fillExtStd,
          onChange: (e) => {
            fillExtStd = e.target.checked;
          },
        }),
        el("span", { text: "填数标扩展列" })
      )
    );
    body.appendChild(optRow);

    if (loading) {
      body.appendChild(el("div", { className: "cbhb-empty", text: "正在自动检测并补拉未缓存库表元数据，生成导出体检摘要..." }));
    } else if (report) {
      const st = report.stats || {};
      const metricCards = el(
        "div",
        { className: "cbhb-metrics-grid" },
        [
          ["待导出表数", st.export_table_count, "info"],
          ["字段总数", st.total_column_count, "info"],
          ["已落标字段", st.bound_column_count, "ok"],
          ["未落标字段", st.unbound_column_count, st.unbound_column_count ? "warn" : "ok"],
          ["缺资产目录", st.missing_asset_catalog_count, st.missing_asset_catalog_count ? "warn" : "ok"],
          ["缺保留策略", st.missing_retention_policy_count, st.missing_retention_policy_count ? "warn" : "ok"],
          ["无主键表", st.missing_pk_count, st.missing_pk_count ? "warn" : "ok"],
          ["外键关系数", st.relation_count, "info"],
        ].map(([label, val, tone]) =>
          el(
            "div",
            { className: `cbhb-metric-card tone-${tone}` },
            el("div", { className: "cbhb-metric-val", text: String(val ?? 0) }),
            el("div", { className: "cbhb-metric-label", text: label })
          )
        )
      );
      body.appendChild(metricCards);

      if (report.warning) {
        body.appendChild(el("div", { className: "cbhb-warn-banner", text: `提示：${report.warning}` }));
      }

      const issues = report.issue_tables || [];
      if (issues.length) {
        body.appendChild(
          el(
            "div",
            { className: "cbhb-table-wrap", style: { maxHeight: "34vh" } },
            el(
              "table",
              { className: "cbhb-table" },
              el(
                "thead",
                {},
                el("tr", {}, el("th", { text: `存在缺项的表（共 ${report.total_issue_tables} 张，默认允许放行导出）` }), el("th", { text: "缺项明细" }))
              ),
              el(
                "tbody",
                {},
                issues.map((it) =>
                  el(
                    "tr",
                    {},
                    el("td", { className: "mono", text: `${it.table_name}${it.table_comment ? ` (${it.table_comment})` : ""}` }),
                    el("td", {}, (it.issues || []).map((tag) => badge(tag, "warn")))
                  )
                )
              )
            )
          )
        );
      } else {
        body.appendChild(el("div", { className: "cbhb-preflight-ok", text: "全部待导出表的核心治理属性与主键均已完整！" }));
      }
    }

    footerWrap.appendChild(
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-ghost",
        text: "返回补齐",
        onClick: () => {
          Modal.close("fix");
          onJumpToFix?.();
        },
      })
    );
    footerWrap.appendChild(
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        disabled: loading || exporting || !report || (report.stats?.export_table_count || 0) === 0,
        text: exporting ? "正在生成 Excel..." : `确认导出 ${report?.resolved_template_profile || ""} 模板 Excel`,
        onClick: () => runExport(),
      })
    );
  };

  Modal.open({
    title: `导出前体检摘要（${workspace.schema_name}）`,
    width: "min(820px, 94vw)",
    body,
    footer: [footerWrap],
  });
  runPreflight();
}
