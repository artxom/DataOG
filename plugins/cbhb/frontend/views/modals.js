/**
 * 插件核心工作流弹窗集合 (modals.js):
 * 1. AI 批量推断配置 -> 前后对比预览 -> 勾选采纳弹窗
 * 2. 历史模板 Excel 回导弹窗
 * 3. 导出前自动补拉体检摘要与确认导出弹窗
 */

import { badge, clearEl, el, formatBytes } from "/js/core/dom.js";
import { isAbortError } from "/js/core/http.js";
import { Modal } from "/js/ui/modal.js";
import { createTaskId } from "/js/ui/task_activity_bar.js";
import { Toast } from "/js/ui/toast.js";
import { cbhbApi } from "../api.js";

const FIELD_LABELS = {
  table_cn_name: "表中文名",
  table_definition: "表定义",
  asset_catalog: "资产目录",
  model_designer: "模型设计师",
  table_type: "表类型",
  master_replica_flag: "主副本",
  replica_source_system: "副本来源",
  replica_source_table: "副本来源表",
  storage_mode: "存储方式",
  retention_period: "存储期限",
  cleanup_method: "清理方式",
  retention_policy: "保留策略",
  is_trade_log: "交易日志表",
  trade_log_note: "交易日志备注",
  logical_pk: "逻辑主键",
  business_pk: "业务主键",
};

async function runWithActivity(activityBar, title, asyncFn, prefix = "cbhb") {
  if (activityBar && typeof activityBar.track === "function") {
    return activityBar.track(title, asyncFn, { prefix, cancellable: true });
  }
  const controller = new AbortController();
  return asyncFn({ taskId: createTaskId(prefix), signal: controller.signal });
}

const DEFAULT_STORAGE_MODE_DEFS = {
  A1: "全量切片",
  A2: "增量切片",
  A3: "全量拉链",
  A4: "增量拉链",
  A5: "主表装载",
};

function fmtVal(val, fieldKey = "", storageDefs = null) {
  if (Array.isArray(val)) return val.length ? val.join(", ") : "（空）";
  const s = String(val ?? "").trim();
  if (!s) return "（空）";
  if (fieldKey === "storage_mode") {
    const defs = storageDefs || DEFAULT_STORAGE_MODE_DEFS;
    return defs[s] ? `${s} (${defs[s]})` : s;
  }
  return s;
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
            try {
              const res = await runWithActivity(
                activityBar,
                "AI 批量推断元数据（预览）",
                ({ taskId, signal }) =>
                  cbhbApi.aiInferPreview(
                    {
                      connection_id: workspace.connection_id,
                      schema_name: workspace.schema_name,
                      table_names: targetList,
                      targets: Array.from(targets),
                      provider_id: selectedProviderId,
                      model: selectedModel,
                      batch_size: 12,
                    },
                    { taskId, signal }
                  ),
                "cbhb_ai"
              );
              previewData = res;
              checkedTables.clear();
              for (const p of res.proposals || []) {
                if ((p.changed_fields || []).length > 0) {
                  checkedTables.add(p.table_name);
                }
              }
            } catch (err) {
              if (!isAbortError(err)) {
                Toast.error(err.message || "AI 推断失败");
              }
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
                  el("span", { className: "muted", text: fmtVal(cval, k, workspace.storage_mode_definitions) }),
                  el("span", { text: " → " }),
                  el("strong", { text: fmtVal(sval, k, workspace.storage_mode_definitions) })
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
 * 2. 上传现有 DDM 模板覆盖更新弹窗（三步式 Apple HIG 流程）
 */
export function openHistoryImportModal({ workspace, onImported = null }) {
  if (!workspace) return;
  const schemaHasTables = Array.isArray(workspace.tables) && workspace.tables.length > 0;

  let step = "select"; // select | preview | receipt
  let chosenFile = null;
  let mergeMode = "overwrite"; // overwrite | fill_empty
  let matchScope = schemaHasTables ? "matched_only" : "all";
  let sourceSchema = "";
  let syncColumnOverrides = true;
  let syncRelationsAndVocab = true;
  let tableFilter = "changed"; // changed | all
  let busy = false;
  let dragOver = false;
  let previewData = null;
  let receiptData = null;
  const checkedTables = new Set();

  const body = el("div", { className: "cbhb-modal-body" });
  const footerWrap = el("div", { className: "cbhb-modal-footer-inline" });

  const hiddenFileInput = el("input", {
    type: "file",
    accept: ".xlsx,.xls",
    style: { display: "none" },
    onChange: (e) => {
      const f = e.target.files?.[0] || null;
      if (f) {
        chosenFile = f;
        previewData = null;
        receiptData = null;
        render();
      }
      e.target.value = "";
    },
  });

  const runPreview = async ({ resetChecked = true } = {}) => {
    if (!chosenFile || busy) return;
    busy = true;
    render();
    try {
      const res = await cbhbApi.previewDdmImport(chosenFile, {
        connectionId: workspace.connection_id,
        schemaName: workspace.schema_name,
        mergeMode,
        sourceSchema,
        matchScope,
        syncColumnOverrides,
        syncRelations: syncRelationsAndVocab,
      });
      previewData = res;
      step = "preview";
      if (resetChecked) {
        checkedTables.clear();
        for (const t of res.tables || []) {
          if ((t.changed_fields || []).length > 0 || (t.column_override_count || 0) > 0) {
            checkedTables.add(t.table_name);
          }
        }
        const hasAnyChanged = checkedTables.size > 0;
        tableFilter = hasAnyChanged ? "changed" : "all";
      }
    } catch (err) {
      Toast.error(err.message || "解析现有 DDM 失败");
    } finally {
      busy = false;
      render();
    }
  };

  const runCommit = async () => {
    if (!chosenFile || busy) return;
    busy = true;
    render();
    try {
      const res = await cbhbApi.importHistory(chosenFile, {
        connectionId: workspace.connection_id,
        schemaName: workspace.schema_name,
        mergeMode,
        sourceSchema,
        matchScope,
        selectedTables: Array.from(checkedTables),
        syncColumnOverrides,
        syncRelations: syncRelationsAndVocab,
        syncVocab: syncRelationsAndVocab,
        progressId: createTaskId("cbhb_ddm"),
      });
      receiptData = res;
      step = "receipt";
      Toast.success(res.message || "DDM 配置已更新");
      await onImported?.();
    } catch (err) {
      Toast.error(err.message || "导入现有 DDM 失败");
    } finally {
      busy = false;
      render();
    }
  };

  const renderStepper = () => {
    const order = [
      ["select", "1. 选择 DDM"],
      ["preview", "2. 核对覆盖"],
      ["receipt", "3. 完成回执"],
    ];
    const curIdx = order.findIndex(([k]) => k === step);
    const nodes = [];
    order.forEach(([k, label], idx) => {
      const cls =
        idx < curIdx ? "cbhb-step-item is-done" : idx === curIdx ? "cbhb-step-item is-active" : "cbhb-step-item";
      nodes.push(el("span", { className: cls, text: idx < curIdx ? `✓ ${label.slice(3)}` : label }));
      if (idx < order.length - 1) {
        nodes.push(el("span", { className: "cbhb-step-sep", text: "→" }));
      }
    });
    return el("div", { className: "cbhb-stepper" }, nodes);
  };

  const render = () => {
    clearEl(body);
    clearEl(footerWrap);
    body.appendChild(hiddenFileInput);
    body.appendChild(renderStepper());

    if (step === "select") {
      const dropzone = el(
        "div",
        {
          className: `cbhb-dropzone ${dragOver ? "is-dragover" : ""} ${chosenFile ? "has-file" : ""}`.trim(),
          role: "button",
          tabindex: "0",
          onClick: () => {
            if (!busy) hiddenFileInput.click();
          },
          onKeydown: (e) => {
            if ((e.key === "Enter" || e.key === " ") && !busy) {
              e.preventDefault();
              hiddenFileInput.click();
            }
          },
          onDragover: (e) => {
            e.preventDefault();
            if (!dragOver) {
              dragOver = true;
              dropzone.classList.add("is-dragover");
            }
          },
          onDragleave: () => {
            dragOver = false;
            dropzone.classList.remove("is-dragover");
          },
          onDrop: (e) => {
            e.preventDefault();
            dragOver = false;
            dropzone.classList.remove("is-dragover");
            const f = e.dataTransfer?.files?.[0] || null;
            if (f) {
              chosenFile = f;
              previewData = null;
              render();
            }
          },
        },
        chosenFile
          ? [
              el("div", { className: "cbhb-dropzone-title", text: chosenFile.name }),
              el("div", {
                className: "cbhb-dropzone-sub",
                text: `${formatBytes(chosenFile.size || 0)} · 点击或拖入新文件可更换`,
              }),
            ]
          : [
              el("div", { className: "cbhb-dropzone-title", text: "拖入或点击选择现有 DDM 文件 (.xlsx)" }),
              el("div", {
                className: "cbhb-dropzone-sub",
                text: "支持渤海银行 DDM 导出的 PG / DWS 模板（如 Model_4_PG.xlsx、Model_4_DWS.xlsx）",
              }),
            ]
      );
      body.appendChild(dropzone);

      const modeCards = el(
        "div",
        { className: "cbhb-mode-cards" },
        [
          [
            "overwrite",
            "覆盖更新当前配置",
            "以现有 DDM 为准，覆盖当前 Schema 的表治理属性、主键/业务主键与字段覆写",
          ],
          [
            "fill_empty",
            "仅补齐空缺项",
            "保留已手动配置项，仅使用 DDM 填充尚未填写的空缺属性",
          ],
        ].map(([val, title, desc]) =>
          el(
            "button",
            {
              type: "button",
              className: `cbhb-mode-card ${mergeMode === val ? "is-selected" : ""}`.trim(),
              onClick: () => {
                mergeMode = val;
                render();
              },
            },
            el("div", { className: "cbhb-mode-card-title", text: title }),
            el("div", { className: "cbhb-mode-card-desc", text: desc })
          )
        )
      );
      body.appendChild(modeCards);

      const optGroup = el(
        "div",
        { className: "cbhb-inset-group" },
        el(
          "label",
          { className: "cbhb-check-line" },
          el("input", {
            type: "checkbox",
            checked: matchScope === "matched_only",
            disabled: !schemaHasTables,
            onChange: (e) => {
              matchScope = e.target.checked ? "matched_only" : "all";
            },
          }),
          el("span", {
            text: schemaHasTables
              ? `仅更新当前 Schema 已存在的表（共 ${workspace.tables.length} 张）`
              : "当前 Schema 暂无已加载表，将导入 DDM 中全部表",
          })
        ),
        el(
          "label",
          { className: "cbhb-check-line" },
          el("input", {
            type: "checkbox",
            checked: syncColumnOverrides,
            onChange: (e) => {
              syncColumnOverrides = e.target.checked;
            },
          }),
          el("span", { text: "同步字段覆写（字段中文名 / 英文名 / 定义 / 安全等级）" })
        ),
        el(
          "label",
          { className: "cbhb-check-line" },
          el("input", {
            type: "checkbox",
            checked: syncRelationsAndVocab,
            onChange: (e) => {
              syncRelationsAndVocab = e.target.checked;
            },
          }),
          el("span", { text: "同步外键关系并自动补充新治理词条" })
        )
      );
      body.appendChild(optGroup);

      footerWrap.appendChild(
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-ghost",
          disabled: busy,
          text: "取消",
          onClick: () => Modal.close("cancel"),
        })
      );
      footerWrap.appendChild(
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          disabled: !chosenFile || busy,
          text: busy ? "解析中..." : "解析并预览变更",
          onClick: () => runPreview({ resetChecked: true }),
        })
      );
      return;
    }

    if (step === "preview" && previewData) {
      const sum = previewData.summary || {};
      const tables = previewData.tables || [];
      const changedTables = tables.filter(
        (t) => (t.changed_fields || []).length > 0 || (t.column_override_count || 0) > 0
      );
      const visibleTables = tableFilter === "changed" ? changedTables : tables;

      body.appendChild(
        el(
          "div",
          { className: "cbhb-receipt-kpis" },
          [
            ["识别格式", sum.detected_profile === "UNKNOWN" ? "通用" : sum.detected_profile, "info"],
            ["命中当前表", `${sum.matched_tables ?? 0} / ${sum.total_ddm_tables ?? 0}`, sum.matched_tables ? "ok" : "warn"],
            ["预计更新表", String(sum.will_update_tables ?? 0), "info"],
            [
              "字段/外键/词条",
              `${sum.total_column_overrides ?? 0} / ${sum.relation_count ?? 0} / ${sum.vocab_new_count ?? 0}`,
              "info",
            ],
          ].map(([label, val, tone]) =>
            el(
              "div",
              { className: `cbhb-metric-card tone-${tone}` },
              el("div", { className: "cbhb-metric-val", text: val }),
              el("div", { className: "cbhb-metric-label", text: label })
            )
          )
        )
      );

      const detectedSchemas = sum.detected_schemas || [];
      const ctrlBar = el(
        "div",
        { className: "cbhb-toolbar-row" },
        el(
          "select",
          {
            className: "mac-input mac-input-sm",
            disabled: busy,
            onChange: (e) => {
              mergeMode = e.target.value;
              runPreview({ resetChecked: true });
            },
          },
          el("option", { value: "overwrite", selected: mergeMode === "overwrite", text: "策略：覆盖更新当前配置" }),
          el("option", { value: "fill_empty", selected: mergeMode === "fill_empty", text: "策略：仅补齐空缺项" })
        ),
        detectedSchemas.length > 1
          ? el(
              "select",
              {
                className: "mac-input mac-input-sm",
                disabled: busy,
                onChange: (e) => {
                  sourceSchema = e.target.value;
                  runPreview({ resetChecked: true });
                },
              },
              [
                el("option", { value: "", selected: !sourceSchema, text: "DDM 全部 Schema" }),
                ...detectedSchemas.map((s) =>
                  el("option", { value: s, selected: sourceSchema === s, text: `Schema: ${s}` })
                ),
              ]
            )
          : null,
        schemaHasTables
          ? el(
              "select",
              {
                className: "mac-input mac-input-sm",
                disabled: busy,
                onChange: (e) => {
                  matchScope = e.target.value;
                  runPreview({ resetChecked: true });
                },
              },
              el("option", { value: "matched_only", selected: matchScope === "matched_only", text: "仅匹配当前库表" }),
              el("option", { value: "all", selected: matchScope === "all", text: "包含 DDM 全部表" })
            )
          : null,
        el(
          "select",
          {
            className: "mac-input mac-input-sm",
            onChange: (e) => {
              tableFilter = e.target.value;
              render();
            },
          },
          el("option", { value: "changed", selected: tableFilter === "changed", text: `仅看有变更 (${changedTables.length})` }),
          el("option", { value: "all", selected: tableFilter === "all", text: `查看全部 (${tables.length})` })
        ),
        el("button", {
          type: "button",
          className: "btn btn-xs btn-ghost",
          text: "全选当前",
          onClick: () => {
            for (const t of visibleTables) checkedTables.add(t.table_name);
            render();
          },
        }),
        el("button", {
          type: "button",
          className: "btn btn-xs btn-ghost",
          text: "清空",
          onClick: () => {
            checkedTables.clear();
            render();
          },
        })
      );
      body.appendChild(ctrlBar);

      if (matchScope === "matched_only" && (sum.matched_tables || 0) === 0 && (sum.total_ddm_tables || 0) > 0) {
        body.appendChild(
          el(
            "div",
            { className: "cbhb-warn-banner", style: { display: "flex", alignItems: "center", justifyContent: "space-between", gap: "8px" } },
            el("span", {
              text: `DDM 中共解析到 ${sum.total_ddm_tables} 张表，但与当前 Schema 表名未命中。`,
            }),
            el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm",
              text: "切换为显示 DDM 全部表",
              onClick: () => {
                matchScope = "all";
                runPreview({ resetChecked: true });
              },
            })
          )
        );
      }

      const tbody = el(
        "tbody",
        {},
        visibleTables.length
          ? visibleTables.slice(0, 300).map((t) => {
              const isChecked = checkedTables.has(t.table_name);
              const diffEntries = Object.entries(t.diffs || {});
              const diffNodes = diffEntries.slice(0, 6).map(([k, pair]) =>
                el(
                  "div",
                  { className: "cbhb-diff-line is-changed" },
                  el("span", { className: "cbhb-diff-key", text: `${FIELD_LABELS[k] || k}: ` }),
                  el("span", { className: "muted", text: fmtVal(pair?.before, k, workspace.storage_mode_definitions) }),
                  el("span", { text: " → " }),
                  el("strong", { text: fmtVal(pair?.after, k, workspace.storage_mode_definitions) })
                )
              );
              if (diffEntries.length > 6) {
                diffNodes.push(
                  el("div", { className: "muted", style: { fontSize: "11px" }, text: `另有 ${diffEntries.length - 6} 项变更` })
                );
              }
              if ((t.column_override_count || 0) > 0) {
                diffNodes.push(
                  el("div", { style: { marginTop: "2px" } }, badge(`字段覆写 ${t.column_override_count} 列`, "info"))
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
                      if (e.target.checked) checkedTables.add(t.table_name);
                      else checkedTables.delete(t.table_name);
                      render();
                    },
                  })
                ),
                el(
                  "td",
                  {},
                  el(
                    "div",
                    { className: "cbhb-tag-row" },
                    el("span", { className: "mono", style: { fontWeight: "600" }, text: t.table_name }),
                    t.matched_in_schema ? badge("已命中", "ok") : badge("未在当前库", "muted")
                  ),
                  t.table_cn_name
                    ? el("div", { className: "muted", style: { fontSize: "11px" }, text: t.table_cn_name })
                    : null
                ),
                el(
                  "td",
                  {},
                  diffNodes.length ? diffNodes : el("span", { className: "muted", text: "与当前配置一致（无变更）" })
                )
              );
            })
          : [
              el(
                "tr",
                {},
                el("td", {
                  colSpan: "3",
                  className: "cbhb-empty-cell",
                  text: "当前筛选范围内没有需要更新的表。",
                })
              ),
            ]
      );

      body.appendChild(
        el(
          "div",
          { className: "cbhb-table-wrap", style: { maxHeight: "42vh" } },
          el(
            "table",
            { className: "cbhb-table" },
            el(
              "thead",
              {},
              el(
                "tr",
                {},
                el("th", { className: "cbhb-col-chk", text: "更新" }),
                el("th", { text: "表名" }),
                el("th", { text: "前后对比（当前值 → DDM 值）" })
              )
            ),
            tbody
          )
        )
      );

      const canCommit =
        !busy &&
        (checkedTables.size > 0 ||
          (syncRelationsAndVocab && ((sum.relation_count || 0) > 0 || (sum.vocab_new_count || 0) > 0)));
      const actionText = mergeMode === "overwrite" ? "确认覆盖更新" : "确认补齐空缺";

      footerWrap.appendChild(
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-ghost",
          disabled: busy,
          text: "← 重选文件",
          onClick: () => {
            step = "select";
            render();
          },
        })
      );
      footerWrap.appendChild(
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          disabled: !canCommit,
          text: busy ? "更新中..." : `${actionText} (${checkedTables.size} 张表)`,
          onClick: () => runCommit(),
        })
      );
      return;
    }

    // Step 3: 完成回执
    const r = receiptData || {};
    const modeLabel = r.merge_mode === "overwrite" ? "覆盖更新" : "仅补齐空缺";
    body.appendChild(
      el(
        "div",
        { className: "cbhb-receipt" },
        el("div", { className: "cbhb-receipt-icon", text: "✓" }),
        el("div", {
          className: "cbhb-receipt-title",
          text: r.merge_mode === "overwrite" ? "DDM 配置覆盖更新完成" : "DDM 配置补齐完成",
        }),
        el("div", {
          className: "cbhb-receipt-meta",
          text: `${r.filename || chosenFile?.name || ""} · ${workspace.schema_name} · ${modeLabel}`,
        }),
        el(
          "div",
          { className: "cbhb-receipt-kpis" },
          [
            ["更新表数", r.imported_tables ?? 0, "ok"],
            ["字段覆写", r.column_overrides_saved ?? 0, "info"],
            ["外键关系", r.imported_relations ?? 0, "info"],
            ["新增词条", r.vocab_added_count ?? 0, "info"],
          ].map(([label, val, tone]) =>
            el(
              "div",
              { className: `cbhb-metric-card tone-${tone}` },
              el("div", { className: "cbhb-metric-val", text: String(val) }),
              el("div", { className: "cbhb-metric-label", text: label })
            )
          )
        )
      )
    );

    footerWrap.appendChild(
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-ghost",
        text: "继续上传其他 DDM",
        onClick: () => {
          chosenFile = null;
          previewData = null;
          receiptData = null;
          checkedTables.clear();
          step = "select";
          render();
        },
      })
    );
    footerWrap.appendChild(
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "完成",
        onClick: () => Modal.close("imported"),
      })
    );
  };

  render();
  Modal.open({
    title: `上传现有 DDM 覆盖更新（${workspace.schema_name}）`,
    width: "min(860px, 94vw)",
    body,
    footer: [footerWrap],
  });
}

export const openDdmImportModal = openHistoryImportModal;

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
    try {
      report = await runWithActivity(
        activityBar,
        "导出前补拉元数据与体检",
        ({ taskId, signal }) => cbhbApi.exportPreflight(buildPayload(), { taskId, signal }),
        "cbhb_chk"
      );
    } catch (err) {
      if (!isAbortError(err)) {
        Toast.error(err.message || "导出前体检失败");
      }
      report = null;
    } finally {
      loading = false;
      render();
    }
  };

  const runExport = async () => {
    exporting = true;
    render();
    try {
      const eff = report?.resolved_template_profile || workspace.resolved_template_profile || "PG";
      const fallbackName = `Model_4_${eff}_${workspace.schema_name}.xlsx`;
      const fname = await runWithActivity(
        activityBar,
        "生成渤海银行元数据模板 Excel",
        ({ taskId, signal }) => cbhbApi.exportExcel(buildPayload(), { taskId, signal, fallbackName }),
        "cbhb_exp"
      );
      Toast.success(`已导出模板文件：${fname}`);
      Modal.close("exported");
    } catch (err) {
      if (!isAbortError(err)) {
        Toast.error(err.message || "导出模板失败");
      }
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
          ["存储期限冲突", st.storage_retention_conflict_count, st.storage_retention_conflict_count ? "warn" : "ok"],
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

      if (st.storage_retention_conflict_count > 0) {
        body.appendChild(
          el("div", {
            className: "cbhb-warn-banner",
            text: `规则提醒：有 ${st.storage_retention_conflict_count} 张表的存储方式非 A5（主表装载），但存储期限或保留策略使用了「永久」，建议返回表目录调整为 A5 或改为有限期限。`,
          })
        );
      }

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
