/**
 * Data.O.G v5.0.0「数据比对」渐进披露弹窗集合 (apps/comparator/modals.js)
 * 严格遵循安全 DOM 工厂与原生 <dialog> (Modal.open) 规范。
 */

import { badge, clearEl, copyText, el, svgIcon } from "../../core/dom.js";
import { platformApi, standardsApi } from "../../core/platform_api.js";
import { Modal } from "../../ui/modal.js";
import { Toast } from "../../ui/toast.js";
import { comparatorApi } from "./api.js";

const RULE_LABELS = {
  empty_vs_null: "空串 ↔ NULL",
  trim_whitespace: "去尾/前空格",
  numeric_scale: "数值精度/尾零",
  float_tolerance: "浮点容差",
  datetime_format: "日期时间对齐",
  boolean_equiv: "布尔等价",
  case_insensitive: "忽略大小写",
  custom_null_token: "自定义空值符号",
  custom_value_map: "自定义值映射",
};

const KIND_META = {
  value_diff: { label: "字段值差异", tone: "warn" },
  only_in_source: { label: "仅来源存在", tone: "danger" },
  only_in_target: { label: "仅目标存在", tone: "info" },
  dup_key_source: { label: "源主键重复", tone: "danger" },
  dup_key_target: { label: "目主键重复", tone: "danger" },
};

export function renderCellValueNode(val) {
  if (val === null || val === undefined) {
    return el("span", { className: "cmp-val-null", text: "NULL" });
  }
  if (val === "") {
    return el("span", { className: "cmp-val-empty", text: '"" (空串)' });
  }
  return el("span", { className: "mono", text: String(val) });
}

export function formatRuleLabel(code) {
  return RULE_LABELS[code] || code;
}

/**
 * 1. 新建 / 编辑比对链路弹窗
 */
export function openLinkEditorModal({
  link = null,
  connections = [],
  presets = [],
  onSaved = null,
  onDeleted = null,
  canDelete = false,
} = {}) {
  const isEdit = Boolean(link?.link_id);
  const draft = {
    name: link?.name || "",
    link_mode: link?.link_mode || "cross_db",
    source_connection_id: link?.source_connection_id || connections[0]?.connection_id || "",
    target_connection_id:
      link?.target_connection_id ||
      (connections.length > 1 ? connections[1].connection_id : connections[0]?.connection_id || ""),
    default_source_schema: link?.default_source_schema || "",
    default_target_schema: link?.default_target_schema || "",
    default_filter_sql: link?.default_filter_sql || "",
    whitelist: link?.whitelist || presets[0]?.config || {},
  };

  const nameInput = el("input", {
    className: "mac-input",
    placeholder: "如：Oracle 核心 → DWS 或 DWS 同库 ODS → DWD",
    value: draft.name,
    onInput: (e) => {
      draft.name = e.target.value;
    },
  });

  const srcSelect = el("select", { className: "mac-input" });
  const tgtSelect = el("select", { className: "mac-input" });
  const srcSchInput = el("input", {
    className: "mac-input mono",
    placeholder: "默认模式 (如 ods / public)",
    value: draft.default_source_schema,
    onInput: (e) => {
      draft.default_source_schema = e.target.value;
    },
  });
  const tgtSchInput = el("input", {
    className: "mac-input mono",
    placeholder: "默认模式 (如 dwd / public)",
    value: draft.default_target_schema,
    onInput: (e) => {
      draft.default_target_schema = e.target.value;
    },
  });
  const filterInput = el("input", {
    className: "mac-input mono",
    placeholder: "可选，如：etl_dt = '${biz_date}'",
    value: draft.default_filter_sql,
    onInput: (e) => {
      draft.default_filter_sql = e.target.value;
    },
  });
  const presetSelect = el("select", { className: "mac-input" });

  const fillConnSelect = (sel, selectedId) => {
    clearEl(
      sel,
      el("option", { value: "", text: "未绑定连接" }),
      ...connections.map((c) =>
        el("option", {
          value: c.connection_id,
          text: `${c.name} (${c.db_type})`,
          selected: c.connection_id === selectedId,
        })
      )
    );
    sel.value = selectedId || "";
  };

  fillConnSelect(srcSelect, draft.source_connection_id);
  fillConnSelect(tgtSelect, draft.target_connection_id);

  clearEl(
    presetSelect,
    ...presets.map((p) =>
      el("option", {
        value: p.id,
        text: `${p.label}`,
        selected: p.id === (draft.whitelist?.preset || "default_heterogeneous"),
      })
    )
  );
  presetSelect.addEventListener("change", () => {
    const found = presets.find((p) => p.id === presetSelect.value);
    if (found?.config) draft.whitelist = { ...found.config };
  });

  const tgtRowWrap = el("div", { className: "cmp-group-row" });

  const syncModeUI = () => {
    const isSame = draft.link_mode === "same_db";
    tgtSelect.disabled = isSame;
    if (isSame) {
      draft.target_connection_id = draft.source_connection_id;
      tgtSelect.value = draft.source_connection_id;
    }
    tgtRowWrap.style.opacity = isSame ? "0.6" : "1";
  };

  srcSelect.addEventListener("change", () => {
    draft.source_connection_id = srcSelect.value;
    const found = connections.find((c) => c.connection_id === srcSelect.value);
    if (found && !srcSchInput.value) {
      draft.default_source_schema = found.default_schema || "";
      srcSchInput.value = draft.default_source_schema;
    }
    if (draft.link_mode === "same_db") {
      draft.target_connection_id = srcSelect.value;
      tgtSelect.value = srcSelect.value;
    }
  });
  tgtSelect.addEventListener("change", () => {
    draft.target_connection_id = tgtSelect.value;
    const found = connections.find((c) => c.connection_id === tgtSelect.value);
    if (found && !tgtSchInput.value) {
      draft.default_target_schema = found.default_schema || "";
      tgtSchInput.value = draft.default_target_schema;
    }
  });

  const modeSeg = el("div", { className: "seg-group" });
  const renderModeSeg = () => {
    clearEl(
      modeSeg,
      ...[
        { id: "cross_db", label: "跨库比对 (A → B)" },
        { id: "same_db", label: "同库上下游 (跨 Schema)" },
      ].map((m) =>
        el("button", {
          type: "button",
          className: `seg-btn ${draft.link_mode === m.id ? "is-active" : ""}`,
          text: m.label,
          onClick: () => {
            draft.link_mode = m.id;
            renderModeSeg();
            syncModeUI();
          },
        })
      )
    );
  };
  renderModeSeg();
  syncModeUI();

  clearEl(
    tgtRowWrap,
    el("div", {}, el("div", { className: "cmp-group-lbl", text: "目标数据源" })),
    el("div", { style: { width: "320px" } }, tgtSelect)
  );

  const body = el(
    "div",
    { style: { display: "flex", flexDirection: "column", gap: "4px" } },
    el(
      "div",
      { className: "cmp-group-row" },
      el("div", { className: "cmp-group-lbl", text: "链路类型" }),
      modeSeg
    ),
    el(
      "div",
      { className: "cmp-group-row" },
      el("div", { className: "cmp-group-lbl", text: "链路名称" }),
      el("div", { style: { width: "320px" } }, nameInput)
    ),
    el(
      "div",
      { className: "cmp-group-row" },
      el("div", { className: "cmp-group-lbl", text: "来源数据源" }),
      el("div", { style: { width: "320px" } }, srcSelect)
    ),
    tgtRowWrap,
    el(
      "div",
      { className: "cmp-group-row" },
      el("div", { className: "cmp-group-lbl", text: "默认模式" }),
      el(
        "div",
        { style: { width: "320px", display: "grid", gridTemplateColumns: "1fr 1fr", gap: "8px" } },
        srcSchInput,
        tgtSchInput
      )
    ),
    el(
      "div",
      { className: "cmp-group-row" },
      el("div", { className: "cmp-group-lbl", text: "白名单预设" }),
      el("div", { style: { width: "320px" } }, presetSelect)
    ),
    el(
      "div",
      { className: "cmp-group-row" },
      el("div", { className: "cmp-group-lbl", text: "默认过滤条件" }),
      el("div", { style: { width: "320px" } }, filterInput)
    )
  );

  const footer = [];
  if (isEdit && canDelete) {
    footer.push(
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-danger",
        style: { marginRight: "auto" },
        text: "删除链路",
        onClick: async () => {
          const ok = await Modal.confirm({
            title: "删除比对库对",
            message: `确定删除库对「${link.name}」吗？其下映射表对将安全移入「历史未归属收件箱」等待重新归组。`,
            confirmText: "确认删除",
            danger: true,
          });
          if (!ok) return;
          try {
            const res = await comparatorApi.deleteLink(link.link_id, false);
            Modal.close();
            Toast.success("链路已删除");
            onDeleted?.(res);
          } catch (err) {
            Toast.error(err.message);
          }
        },
      })
    );
  }
  footer.push(
    el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close() }),
    el("button", {
      type: "button",
      className: "mac-btn mac-btn-primary",
      text: isEdit ? "保存链路" : "创建链路",
      onClick: async () => {
        try {
          const res = isEdit
            ? await comparatorApi.updateLink(link.link_id, draft)
            : await comparatorApi.createLink(draft);
          Modal.close();
          Toast.success(isEdit ? "链路配置已更新" : "新链路已创建");
          onSaved?.(res.link);
        } catch (err) {
          Toast.error(err.message);
        }
      },
    })
  );

  Modal.open({
    title: isEdit ? "编辑比对链路" : "新建比对链路",
    body,
    footer,
    width: "560px",
  });
}

/**
 * 2. 添加映射表对弹窗（手动选表 + 同名/去前缀批量推荐）
 */
export function openAddPairModal({
  link,
  sourceTables = [],
  targetTables = [],
  onAdded = null,
} = {}) {
  let tab = "manual"; // manual | suggest
  let srcSchema = link?.default_source_schema || "";
  let srcTable = "";
  let tgtSchema = link?.default_target_schema || "";
  let tgtTable = "";
  let srcKw = "";
  let tgtKw = "";
  let suggestions = [];
  let selectedSuggest = new Set();
  let loadingSuggest = false;

  const contentMount = el("div", { style: { minHeight: "280px" } });
  const segMount = el("div", { className: "seg-group", style: { marginBottom: "12px" } });
  const primaryBtn = el("button", {
    type: "button",
    className: "mac-btn mac-btn-primary",
    text: "添加表对",
  });

  const renderSeg = () => {
    clearEl(
      segMount,
      ...[
        { id: "manual", label: "手动选择表对" },
        { id: "suggest", label: "批量同名推荐" },
      ].map((t) =>
        el("button", {
          type: "button",
          className: `seg-btn ${tab === t.id ? "is-active" : ""}`,
          text: t.label,
          onClick: async () => {
            tab = t.id;
            renderSeg();
            if (tab === "suggest" && suggestions.length === 0 && !loadingSuggest) {
              loadingSuggest = true;
              renderContent();
              try {
                const res = await comparatorApi.suggestPairs(link.link_id, {
                  source_schema: srcSchema,
                  target_schema: tgtSchema,
                });
                suggestions = res.suggestions || [];
                selectedSuggest = new Set(
                  suggestions
                    .map((s, idx) => (!s.already_exists ? idx : -1))
                    .filter((i) => i >= 0)
                );
              } catch (err) {
                Toast.error(err.message);
              } finally {
                loadingSuggest = false;
              }
            }
            renderContent();
          },
        })
      )
    );
  };

  const renderContent = () => {
    if (tab === "manual") {
      primaryBtn.textContent = "添加表对";
      const filterList = (list, kw) => {
        const q = (kw || "").trim().toLowerCase();
        return list
          .filter((t) => {
            if (!q) return true;
            const full = `${t.schema_name || ""}.${t.table_name || ""} ${t.table_comment || ""}`.toLowerCase();
            return full.includes(q);
          })
          .slice(0, 60);
      };

      const sListMount = el("div", { className: "cmp-cand-box" });
      const tListMount = el("div", { className: "cmp-cand-box" });
      const sInput = el("input", {
        className: "mac-input mono",
        placeholder: "来源 schema.table",
        value: srcTable ? `${srcSchema}.${srcTable}`.replace(/^\./, "") : "",
        onInput: (e) => {
          const v = e.target.value.trim();
          if (v.includes(".")) {
            const [s, t] = v.split(".", 2);
            srcSchema = s;
            srcTable = t;
          } else {
            srcTable = v;
          }
        },
      });
      const tInput = el("input", {
        className: "mac-input mono",
        placeholder: "目标 schema.table",
        value: tgtTable ? `${tgtSchema}.${tgtTable}`.replace(/^\./, "") : "",
        onInput: (e) => {
          const v = e.target.value.trim();
          if (v.includes(".")) {
            const [s, t] = v.split(".", 2);
            tgtSchema = s;
            tgtTable = t;
          } else {
            tgtTable = v;
          }
        },
      });

      const fillSide = (mount, list, kw, side) => {
        const items = filterList(list, kw);
        if (!items.length) {
          clearEl(mount, el("div", { className: "cmp-group-sub", style: { padding: "12px", textAlign: "center" }, text: "无缓存表（可直接手动输入表名）" }));
          return;
        }
        clearEl(
          mount,
          ...items.map((item) => {
            const isSel =
              side === "source"
                ? item.table_name === srcTable && item.schema_name === srcSchema
                : item.table_name === tgtTable && item.schema_name === tgtSchema;
            return el(
              "button",
              {
                type: "button",
                className: `cmp-cand-chip ${isSel ? "is-selected" : ""}`,
                onClick: () => {
                  if (side === "source") {
                    srcSchema = item.schema_name || "";
                    srcTable = item.table_name || "";
                    sInput.value = `${srcSchema}.${srcTable}`.replace(/^\./, "");
                  } else {
                    tgtSchema = item.schema_name || "";
                    tgtTable = item.table_name || "";
                    tInput.value = `${tgtSchema}.${tgtTable}`.replace(/^\./, "");
                  }
                  fillSide(mount, list, kw, side);
                },
              },
              el("span", { className: "mono", style: { fontSize: "12px" }, text: `${item.schema_name}.${item.table_name}` }),
              el("span", { style: { fontSize: "11px", color: "var(--os-muted)" }, text: item.table_comment || "" })
            );
          })
        );
      };

      fillSide(sListMount, sourceTables, srcKw, "source");
      fillSide(tListMount, targetTables, tgtKw, "target");

      clearEl(
        contentMount,
        el(
          "div",
          { style: { display: "grid", gridTemplateColumns: "1fr 1fr", gap: "14px" } },
          el(
            "div",
            { style: { display: "flex", flexDirection: "column", gap: "8px" } },
            el("div", { className: "cmp-group-lbl", text: `来源表 · ${link?.source_connection_name || "未绑定"}` }),
            sInput,
            el("input", {
              className: "mac-input input-xs",
              type: "search",
              placeholder: "筛选来源库表...",
              value: srcKw,
              onInput: (e) => {
                srcKw = e.target.value;
                fillSide(sListMount, sourceTables, srcKw, "source");
              },
            }),
            sListMount
          ),
          el(
            "div",
            { style: { display: "flex", flexDirection: "column", gap: "8px" } },
            el("div", { className: "cmp-group-lbl", text: `目标表 · ${link?.target_connection_name || "未绑定"}` }),
            tInput,
            el("input", {
              className: "mac-input input-xs",
              type: "search",
              placeholder: "筛选目标库表...",
              value: tgtKw,
              onInput: (e) => {
                tgtKw = e.target.value;
                fillSide(tListMount, targetTables, tgtKw, "target");
              },
            }),
            tListMount
          )
        )
      );
    } else {
      primaryBtn.textContent = `批量添加 (${selectedSuggest.size})`;
      if (loadingSuggest) {
        clearEl(contentMount, el("div", { className: "cmp-empty-state", text: "正在扫描同名与去层前缀表对..." }));
        return;
      }
      if (!suggestions.length) {
        clearEl(contentMount, el("div", { className: "cmp-empty-state", text: "未发现可自动匹配的同名表对，请先刷新连接元数据缓存或手动添加" }));
        return;
      }
      const listEl = el(
        "div",
        { className: "cmp-batch-list", style: { maxHeight: "320px" } },
        ...suggestions.map((s, idx) =>
          el(
            "label",
            { className: "cmp-batch-row" },
            el(
              "div",
              { style: { display: "flex", alignItems: "center", gap: "8px" } },
              el("input", {
                type: "checkbox",
                checked: selectedSuggest.has(idx),
                onChange: (e) => {
                  if (e.target.checked) selectedSuggest.add(idx);
                  else selectedSuggest.delete(idx);
                  primaryBtn.textContent = `批量添加 (${selectedSuggest.size})`;
                },
              }),
              el("span", {
                className: "mono",
                text: `${s.source_schema}.${s.source_table}  →  ${s.target_schema}.${s.target_table}`,
              })
            ),
            el(
              "div",
              { style: { display: "flex", gap: "6px" } },
              badge(s.match_reason, "info"),
              s.already_exists ? badge("已存在", "neutral") : null
            )
          )
        )
      );
      clearEl(contentMount, listEl);
    }
  };

  primaryBtn.addEventListener("click", async () => {
    try {
      let pairs = [];
      if (tab === "manual") {
        if (!srcTable && !tgtTable) {
          Toast.error("请输入或选择来源表与目标表");
          return;
        }
        pairs = [
          {
            source_schema: srcSchema || link?.default_source_schema || "public",
            source_table: srcTable || tgtTable,
            target_schema: tgtSchema || link?.default_target_schema || "public",
            target_table: tgtTable || srcTable,
          },
        ];
      } else {
        pairs = Array.from(selectedSuggest).map((i) => suggestions[i]).filter(Boolean);
        if (!pairs.length) {
          Toast.error("请至少勾选一对推荐表");
          return;
        }
      }
      const res = await comparatorApi.batchCreatePairs(link.link_id, pairs);
      Modal.close();
      Toast.success(`已添加 ${res.created_count} 对映射表`);
      onAdded?.(res);
    } catch (err) {
      Toast.error(err.message);
    }
  });

  renderSeg();
  renderContent();

  Modal.open({
    title: "添加映射表对",
    body: el("div", {}, segMount, contentMount),
    footer: [
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close() }),
      primaryBtn,
    ],
    width: "700px",
  });
}

/**
 * 3. 分层异构差异白名单规则弹窗
 */
export function openWhitelistModal({
  config = {},
  presets = [],
  linkId = "",
  onApply = null,
} = {}) {
  const draft = {
    preset: config.preset || "default_heterogeneous",
    empty_string_as_null: config.empty_string_as_null !== false,
    trim_trailing_spaces: config.trim_trailing_spaces !== false,
    trim_leading_spaces: Boolean(config.trim_leading_spaces),
    normalize_numeric: config.normalize_numeric !== false,
    float_tolerance: Number(config.float_tolerance || 0),
    normalize_datetime: config.normalize_datetime !== false,
    datetime_date_only_when_midnight: config.datetime_date_only_when_midnight !== false,
    boolean_equiv: Boolean(config.boolean_equiv),
    case_insensitive: Boolean(config.case_insensitive),
    custom_null_tokens: [...(config.custom_null_tokens || [])],
    custom_value_maps: (config.custom_value_maps || []).map((m) => ({ ...m })),
    ignored_columns: [...(config.ignored_columns || [])],
  };

  let saveAsLinkDefault = false;
  const body = el("div", { style: { display: "flex", flexDirection: "column", gap: "12px" } });

  const renderBody = () => {
    const presetRow = el(
      "div",
      { className: "cmp-pills" },
      ...presets.map((p) =>
        el("button", {
          type: "button",
          className: `cmp-pill-btn ${draft.preset === p.id ? "is-active" : ""}`,
          text: p.label,
          title: p.desc,
          onClick: () => {
            Object.assign(draft, { ...p.config, preset: p.id });
            renderBody();
          },
        })
      )
    );

    const toggleRow = (label, sub, key) =>
      el(
        "label",
        { className: "cmp-group-row", style: { cursor: "pointer" } },
        el(
          "div",
          {},
          el("div", { className: "cmp-group-lbl", text: label }),
          sub ? el("div", { className: "cmp-group-sub", text: sub }) : null
        ),
        el("input", {
          type: "checkbox",
          checked: Boolean(draft[key]),
          onChange: (e) => {
            draft[key] = e.target.checked;
            draft.preset = "custom";
          },
        })
      );

    const tolInput = el("input", {
      className: "mac-input mono",
      style: { width: "120px" },
      type: "number",
      step: "0.000001",
      min: "0",
      value: String(draft.float_tolerance || 0),
      onInput: (e) => {
        draft.float_tolerance = Math.max(0, Number(e.target.value || 0));
      },
    });

    const nullTokensInput = el("input", {
      className: "mac-input mono",
      style: { width: "220px" },
      placeholder: "逗号分隔，如：\\N, NULL, -",
      value: (draft.custom_null_tokens || []).join(", "),
      onInput: (e) => {
        draft.custom_null_tokens = e.target.value
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean);
      },
    });

    const ignoredInput = el("input", {
      className: "mac-input mono",
      style: { width: "260px" },
      placeholder: "逗号分隔，如：etl_load_time, batch_id",
      value: (draft.ignored_columns || []).join(", "),
      onInput: (e) => {
        draft.ignored_columns = e.target.value
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean);
      },
    });

    clearEl(
      body,
      el("div", {}, el("div", { className: "cmp-group-sub", style: { marginBottom: "6px" }, text: "快捷预设" }), presetRow),
      el(
        "div",
        { className: "cmp-card", style: { marginBottom: "0", padding: "8px 16px" } },
        toggleRow("空字符串 ↔ NULL 等价", '装卸后 "" 变为 NULL 视作一致', "empty_string_as_null"),
        toggleRow("忽略字符尾部空格", "兼容 CHAR 定长补空格与 VARCHAR", "trim_trailing_spaces"),
        toggleRow("数值尾零与科学计数法等价", "如 10.00 ↔ 10、1E+2 ↔ 100", "normalize_numeric"),
        toggleRow("日期 / 时间戳格式对齐", "如 2026-01-01 00:00:00 ↔ 2026-01-01", "normalize_datetime"),
        toggleRow("布尔标识等价", "1/0 ↔ true/false ↔ Y/N", "boolean_equiv"),
        toggleRow("忽略字符串大小写", "仅在大小写不敏感场景开启", "case_insensitive"),
        el(
          "div",
          { className: "cmp-group-row" },
          el("div", {}, el("div", { className: "cmp-group-lbl", text: "浮点容差阈值" }), el("div", { className: "cmp-group-sub", text: "0 表示精确数值相等" })),
          tolInput
        ),
        el(
          "div",
          { className: "cmp-group-row" },
          el("div", {}, el("div", { className: "cmp-group-lbl", text: "视为空值的特殊符号" }), el("div", { className: "cmp-group-sub", text: "如 Hive/DataX 卸载的 \\N" })),
          nullTokensInput
        ),
        el(
          "div",
          { className: "cmp-group-row" },
          el("div", {}, el("div", { className: "cmp-group-lbl", text: "全局忽略核对列" }), el("div", { className: "cmp-group-sub", text: "跳过装载时间戳等审计字段" })),
          ignoredInput
        )
      ),
      linkId
        ? el(
            "label",
            { style: { display: "flex", alignItems: "center", gap: "8px", fontSize: "12.5px", color: "var(--os-text-secondary)", cursor: "pointer" } },
            el("input", {
              type: "checkbox",
              checked: saveAsLinkDefault,
              onChange: (e) => {
                saveAsLinkDefault = e.target.checked;
              },
            }),
            el("span", { text: "同时保存为当前链路的默认白名单" })
          )
        : null
    );
  };

  renderBody();

  Modal.open({
    title: "异构差异白名单规则",
    body,
    footer: [
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close() }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "应用规则",
        onClick: async () => {
          if (saveAsLinkDefault && linkId) {
            try {
              await comparatorApi.updateLink(linkId, { whitelist: draft });
              Toast.success("已更新为当前链路默认白名单");
            } catch (err) {
              Toast.error(err.message);
            }
          }
          Modal.close();
          onApply?.(draft);
        },
      }),
    ],
    width: "580px",
  });
}

/**
 * 4. 单列规则编辑弹窗（对齐键 / 加工逻辑 / 数据核对忽略 / 可选标准编号）
 */
export function openColumnRuleModal({ row, onSave = null } = {}) {
  const draft = {
    is_key: Boolean(row.is_key),
    ignore_in_data_diff: Boolean(row.ignore_in_data_diff),
    transform_expr: row.transform_expr || "",
    source_schema_override: row.source_schema_override || "",
    source_table_override: row.source_table_override || "",
    source_std_code: row.source_std_code || "",
    target_std_code: row.target_std_code || "",
  };

  const body = el(
    "div",
    { style: { display: "flex", flexDirection: "column", gap: "4px" } },
    el(
      "div",
      { className: "cmp-group-row" },
      el("div", { className: "cmp-group-lbl", text: "字段映射" }),
      el("span", {
        className: "mono",
        style: { fontWeight: "600" },
        text: `${row.source_col?.column_name || "—"}  →  ${row.target_col?.column_name || "—"}`,
      })
    ),
    el(
      "label",
      { className: "cmp-group-row", style: { cursor: "pointer" } },
      el("div", { className: "cmp-group-lbl", text: "作为全量核对对齐键 (PK/业务键)" }),
      el("input", {
        type: "checkbox",
        checked: draft.is_key,
        onChange: (e) => {
          draft.is_key = e.target.checked;
        },
      })
    ),
    el(
      "label",
      { className: "cmp-group-row", style: { cursor: "pointer" } },
      el("div", { className: "cmp-group-lbl", text: "全量数据核对时忽略此列" }),
      el("input", {
        type: "checkbox",
        checked: draft.ignore_in_data_diff,
        onChange: (e) => {
          draft.ignore_in_data_diff = e.target.checked;
        },
      })
    ),
    el(
      "div",
      { className: "cmp-group-row" },
      el("div", { className: "cmp-group-lbl", text: "加工逻辑 / 说明" }),
      el("input", {
        className: "mac-input mono",
        style: { width: "280px" },
        placeholder: "如：TRIM(cust_nm) / COALESCE(a, 0)",
        value: draft.transform_expr,
        onInput: (e) => {
          draft.transform_expr = e.target.value;
        },
      })
    ),
    el(
      "div",
      { className: "cmp-group-row" },
      el("div", {}, el("div", { className: "cmp-group-lbl", text: "多源来源表 (N:1 选填)" }), el("div", { className: "cmp-group-sub", text: "留空默认取主来源表" })),
      el(
        "div",
        { style: { width: "280px", display: "grid", gridTemplateColumns: "1fr 1fr", gap: "6px" } },
        el("input", {
          className: "mac-input mono",
          placeholder: "来源模式",
          value: draft.source_schema_override,
          onInput: (e) => {
            draft.source_schema_override = e.target.value.trim();
          },
        }),
        el("input", {
          className: "mac-input mono",
          placeholder: "来源表名",
          value: draft.source_table_override,
          onInput: (e) => {
            draft.source_table_override = e.target.value.trim();
          },
        })
      )
    ),
    el(
      "div",
      { className: "cmp-group-row" },
      el("div", {}, el("div", { className: "cmp-group-lbl", text: "可选数据标准编号" }), el("div", { className: "cmp-group-sub", text: "仅需数标核验时填写，可留空" })),
      el(
        "div",
        { style: { width: "280px", display: "grid", gridTemplateColumns: "1fr 1fr", gap: "6px" } },
        el("input", {
          className: "mac-input mono",
          placeholder: "来源标准号",
          value: draft.source_std_code,
          onInput: (e) => {
            draft.source_std_code = e.target.value.trim();
          },
        }),
        el("input", {
          className: "mac-input mono",
          placeholder: "目标标准号",
          value: draft.target_std_code,
          onInput: (e) => {
            draft.target_std_code = e.target.value.trim();
          },
        })
      )
    )
  );

  Modal.open({
    title: "字段映射规则",
    body,
    footer: [
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close() }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "确定",
        onClick: () => {
          Modal.close();
          onSave?.(draft);
        },
      }),
    ],
    width: "540px",
  });
}

/**
 * 5. 数据核对差异明细下钻弹窗
 */
export function openDiffDetailModal(item) {
  const samples = Array.isArray(item?.diff_samples) ? item.diff_samples : [];
  let kindFilter = "ALL";
  let kw = "";
  const listWrap = el("div", { style: { maxHeight: "420px", overflow: "auto", border: "1px solid var(--os-border)", borderRadius: "10px" } });
  const filterMount = el("div", { className: "cmp-pills" });

  const colDiffTop = (item?.col_stats || [])
    .filter((c) => Number(c.diff_count || 0) > 0)
    .sort((a, b) => (b.diff_count || 0) - (a.diff_count || 0))
    .slice(0, 6);

  const renderTable = () => {
    const q = kw.trim().toLowerCase();
    const flatRows = [];
    for (const sm of samples) {
      if (kindFilter !== "ALL" && sm.kind !== kindFilter) continue;
      const keyObj = sm.key && typeof sm.key === "object" ? sm.key : {};
      const keyEntries = Object.entries(keyObj);
      const keyStr = keyEntries.length
        ? keyEntries.map(([k, v]) => `${k}=${v === null || v === undefined ? "NULL" : v}`).join(", ")
        : "—";
      if (Array.isArray(sm.diffs) && sm.diffs.length) {
        for (const d of sm.diffs) {
          const lineTxt = `${keyStr} ${d.source_col} ${d.target_col} ${d.source_val} ${d.target_val}`.toLowerCase();
          if (q && !lineTxt.includes(q)) continue;
          flatRows.push({
            kind: sm.kind,
            keyStr,
            colLabel: d.source_col === d.target_col ? d.source_col : `${d.source_col} → ${d.target_col}`,
            srcVal: d.source_val,
            tgtVal: d.target_val,
          });
        }
      } else {
        const srcRowTxt = sm.source_row ? JSON.stringify(sm.source_row) : "";
        const tgtRowTxt = sm.target_row ? JSON.stringify(sm.target_row) : "";
        if (q && !`${keyStr} ${srcRowTxt} ${tgtRowTxt}`.toLowerCase().includes(q)) continue;
        flatRows.push({
          kind: sm.kind,
          keyStr,
          colLabel: "整行差异",
          srcVal: sm.source_row ? srcRowTxt.slice(0, 140) : null,
          tgtVal: sm.target_row ? tgtRowTxt.slice(0, 140) : null,
        });
      }
    }

    if (!flatRows.length) {
      clearEl(listWrap, el("div", { className: "cmp-empty-state", text: "当前筛选条件下暂无差异明细记录" }));
      return;
    }

    const tbody = el(
      "tbody",
      {},
      ...flatRows.slice(0, 500).map((r) => {
        const km = KIND_META[r.kind] || { label: r.kind, tone: "neutral" };
        return el(
          "tr",
          {},
          el("td", { style: { whiteSpace: "nowrap" } }, badge(km.label, km.tone)),
          el("td", { className: "mono", style: { minWidth: "136px", maxWidth: "220px", wordBreak: "break-word" }, text: r.keyStr }),
          el("td", { className: "mono", style: { whiteSpace: "nowrap" }, text: r.colLabel }),
          el("td", { style: { wordBreak: "break-all" } }, renderCellValueNode(r.srcVal)),
          el("td", { style: { wordBreak: "break-all" } }, renderCellValueNode(r.tgtVal))
        );
      })
    );
    clearEl(
      listWrap,
      el(
        "table",
        { className: "cmp-diff-table" },
        el(
          "thead",
          {},
          el(
            "tr",
            {},
            el("th", { text: "类型" }),
            el("th", { text: "对齐键值" }),
            el("th", { text: "字段" }),
            el("th", { text: "来源库原值" }),
            el("th", { text: "目标库原值" })
          )
        ),
        tbody
      )
    );
  };

  const renderFilters = () => {
    const opts = [
      { id: "ALL", label: `全部 (${samples.length})` },
      { id: "value_diff", label: `值差异 (${item.value_diff_rows || 0})` },
      { id: "only_in_source", label: `仅来源 (${item.only_in_source_count || 0})` },
      { id: "only_in_target", label: `仅目标 (${item.only_in_target_count || 0})` },
    ];
    clearEl(
      filterMount,
      ...opts.map((o) =>
        el("button", {
          type: "button",
          className: `cmp-pill-btn ${kindFilter === o.id ? "is-active" : ""}`,
          text: o.label,
          onClick: () => {
            kindFilter = o.id;
            renderFilters();
            renderTable();
          },
        })
      )
    );
  };

  renderFilters();
  renderTable();

  const body = el(
    "div",
    { style: { display: "flex", flexDirection: "column", gap: "12px" } },
    colDiffTop.length
      ? el(
          "div",
          { className: "cmp-pills" },
          el("span", { style: { fontSize: "12px", color: "var(--os-text-secondary)" }, text: "高频差异列：" }),
          ...colDiffTop.map((c) => badge(`${c.source_col}: ${c.diff_count}`, "warn"))
        )
      : null,
    el(
      "div",
      { style: { display: "flex", justifyContent: "space-between", alignItems: "center", gap: "10px", flexWrap: "wrap" } },
      filterMount,
      el("input", {
        className: "mac-input input-xs",
        style: { width: "200px" },
        type: "search",
        placeholder: "搜主键 / 字段 / 值...",
        onInput: (e) => {
          kw = e.target.value;
          renderTable();
        },
      })
    ),
    listWrap
  );

  Modal.open({
    title: `差异明细 · ${item.source_ref} → ${item.target_ref}`,
    body,
    footer: [el("button", { type: "button", className: "mac-btn mac-btn-primary", text: "关闭", onClick: () => Modal.close() })],
    width: "880px",
  });
}

/**
 * 6. 列级聚合指纹弹窗
 */
export function openColStatsModal(item) {
  const stats = Array.isArray(item?.col_stats) ? item.col_stats : [];
  const tbl = el(
    "table",
    { className: "cmp-diff-table" },
    el(
      "thead",
      {},
      el(
        "tr",
        {},
        el("th", { text: "字段映射" }),
        el("th", { text: "非空数 (源/目)" }),
        el("th", { text: "数值 SUM (源 / 目)" }),
        el("th", { text: "极值 MIN ~ MAX" }),
        el("th", { text: "逐行差异" }),
        el("th", { text: "白名单豁免" })
      )
    ),
    el(
      "tbody",
      {},
      ...stats.map((cs) =>
        el(
          "tr",
          {},
          el("td", {
            className: "mono",
            text: cs.source_col === cs.target_col ? cs.source_col : `${cs.source_col} → ${cs.target_col}`,
          }),
          el("td", {
            className: "mono cmp-tabular",
            text:
              cs.source_non_null !== null && cs.source_non_null !== undefined
                ? `${cs.source_non_null} / ${cs.target_non_null}`
                : "—",
          }),
          el("td", {
            className: "mono cmp-tabular",
            text: cs.is_numeric ? `${cs.source_sum ?? "—"} / ${cs.target_sum ?? "—"}` : "—",
          }),
          el("td", {
            className: "mono",
            style: { fontSize: "11px", color: "var(--os-text-secondary)" },
            text: cs.source_min !== null && cs.source_min !== undefined ? `${cs.source_min} ~ ${cs.source_max}` : "—",
          }),
          el("td", {}, badge(String(cs.diff_count || 0), cs.diff_count > 0 ? "warn" : "success")),
          el("td", {}, badge(String(cs.exempt_count || 0), cs.exempt_count > 0 ? "info" : "neutral"))
        )
      )
    )
  );
  Modal.open({
    title: `列级聚合指纹 · ${item.target_ref}`,
    body: el("div", { style: { maxHeight: "440px", overflow: "auto", border: "1px solid var(--os-border)", borderRadius: "10px" } }, tbl),
    footer: [el("button", { type: "button", className: "mac-btn mac-btn-primary", text: "关闭", onClick: () => Modal.close() })],
    width: "840px",
  });
}

/**
 * 7. SQL 存证弹窗
 */
export function openSqlEvidenceModal(item) {
  const ev = item?.sql_evidence || {};
  const entries = [
    ["来源库聚合初筛 SQL", ev.source_aggregate_sql],
    ["目标库聚合初筛 SQL", ev.target_aggregate_sql],
    ["来源库流式核对 SQL", ev.source_stream_sql],
    ["目标库流式核对 SQL", ev.target_stream_sql],
  ].filter(([, sql]) => Boolean(sql));

  const body = el(
    "div",
    { style: { display: "flex", flexDirection: "column", gap: "12px", maxHeight: "460px", overflow: "auto" } },
    ...(entries.length
      ? entries.map(([label, sql]) =>
          el(
            "div",
            { className: "cmp-card", style: { marginBottom: "0", padding: "12px 14px" } },
            el(
              "div",
              { style: { display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "6px" } },
              el("strong", { style: { fontSize: "12.5px" }, text: label }),
              el("button", {
                type: "button",
                className: "mac-btn mac-btn-sm",
                text: "复制 SQL",
                onClick: async () => {
                  await copyText(sql);
                  Toast.success("已复制只读 SQL 存证");
                },
              })
            ),
            el("pre", {
              className: "mono",
              style: {
                margin: "0",
                fontSize: "11.5px",
                whiteSpace: "pre-wrap",
                wordBreak: "break-all",
                color: "var(--os-text-secondary)",
                background: "var(--os-subtle-bg)",
                padding: "8px 10px",
                borderRadius: "8px",
              },
              text: sql,
            })
          )
        )
      : [el("div", { className: "cmp-empty-state", text: "暂无 SQL 存证记录" })])
  );

  Modal.open({
    title: `只读 SQL 存证 · ${item.target_ref}`,
    body,
    footer: [el("button", { type: "button", className: "mac-btn mac-btn-primary", text: "关闭", onClick: () => Modal.close() })],
    width: "760px",
  });
}

/**
 * 8. 结构比对报告导出弹窗
 */
export function openStructureExportModal() {
  let onlyBound = true;
  const body = el(
    "div",
    { style: { display: "flex", flexDirection: "column", gap: "10px" } },
    el(
      "label",
      { className: "cmp-group-row", style: { cursor: "pointer" } },
      el("div", { className: "cmp-group-lbl", text: "仅导出已保存映射表对" }),
      el("input", {
        type: "checkbox",
        checked: onlyBound,
        onChange: (e) => {
          onlyBound = e.target.checked;
        },
      })
    )
  );

  Modal.open({
    title: "导出结构比对报告",
    body,
    footer: [
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close() }),
      el("button", {
        type: "button",
        className: "mac-btn",
        text: "离线网页 (.html)",
        onClick: async () => {
          try {
            await comparatorApi.downloadStructureReportHtml({ onlyBoundTables: onlyBound });
            Modal.close();
            Toast.success("已导出结构比对离线报告 (.html)");
          } catch (err) {
            Toast.error(err.message);
          }
        },
      }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "Excel 报告 (.xlsx)",
        onClick: async () => {
          try {
            await comparatorApi.downloadStructureReportXlsx({ onlyBoundTables: onlyBound });
            Modal.close();
            Toast.success("已导出结构比对报告 (.xlsx)");
          } catch (err) {
            Toast.error(err.message);
          }
        },
      }),
    ],
    width: "460px",
  });
}

/**
 * 9. 阶段二：针对特定缺失上游表补充存储过程弹窗
 */
export function openSupplyScriptModal({ tableRef, onSubmit = null } = {}) {
  let filename = `${String(tableRef || "upstream").replace(/\./g, "_")}.sql`;
  let content = "";
  let userNote = "";

  const textArea = el("textarea", {
    className: "mac-input mono",
    rows: "12",
    style: { width: "100%", resize: "vertical", fontSize: "12px", lineHeight: "1.5" },
    placeholder: `请粘贴 ${tableRef} 的完整加工存储过程或 INSERT / MERGE SQL...`,
    onInput: (e) => {
      content = e.target.value;
    },
  });

  const fileInput = el("input", {
    type: "file",
    accept: ".sql,.prc,.pck,.pls,.txt,.hql,.bteq",
    hidden: true,
    onChange: async (e) => {
      const f = e.target.files?.[0];
      if (!f) return;
      filename = f.name;
      content = await f.text();
      textArea.value = content;
      fileLabel.textContent = `已加载：${f.name} (${content.split("\n").length} 行)`;
    },
  });
  const fileLabel = el("span", { style: { fontSize: "12px", color: "var(--os-text-secondary)" }, text: "支持直接上传 .sql / .prc / .hql 文件" });

  const body = el(
    "div",
    { style: { display: "flex", flexDirection: "column", gap: "10px" } },
    el(
      "div",
      { style: { display: "flex", alignItems: "center", justifyContent: "space-between", gap: "10px" } },
      fileLabel,
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm",
        text: "选择脚本文件…",
        onClick: () => fileInput.click(),
      })
    ),
    fileInput,
    textArea,
    el("input", {
      className: "mac-input",
      placeholder: "补充说明（选填，例如：仅关心核心金额字段）",
      onInput: (e) => {
        userNote = e.target.value;
      },
    })
  );

  Modal.open({
    title: `补充上游加工代码 · ${tableRef}`,
    body,
    footer: [
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close() }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "提交并穿透拼接",
        onClick: () => {
          if (!content.trim()) {
            Toast.error("请先选择或粘贴上游表的存储过程代码");
            return;
          }
          Modal.close();
          onSubmit?.({ filename, content, for_table: tableRef, user_note: userNote });
        },
      }),
    ],
    width: "680px",
  });
}

/**
 * 10. 可选：绑定/修改数据标准弹窗（仅用户按需触发）
 */
export function openOptionalStandardModal({ currentCode = "", onPick = null } = {}) {
  let kw = currentCode || "";
  const listMount = el("div", { className: "cmp-cand-box", style: { maxHeight: "260px" } });

  const doSearch = async () => {
    try {
      const res = await standardsApi.lookup(kw, 40);
      const items = res.items || [];
      if (!items.length) {
        clearEl(listMount, el("div", { className: "cmp-empty-state", style: { padding: "20px" }, text: "未检索到匹配的数据标准项" }));
        return;
      }
      clearEl(
        listMount,
        ...items.map((it) =>
          el(
            "button",
            {
              type: "button",
              className: `cmp-cand-chip ${it.std_code === currentCode ? "is-selected" : ""}`,
              onClick: () => {
                Modal.close();
                onPick?.(it.std_code, it);
              },
            },
            el(
              "div",
              {},
              el("div", { className: "mono", style: { fontWeight: "600", fontSize: "12px" }, text: `${it.std_code} · ${it.cn_name || ""}` }),
              el("div", { style: { fontSize: "11px", color: "var(--os-muted)" }, text: `${it.en_abbr || ""} ${it.data_format || ""}` })
            ),
            badge("选择", "info")
          )
        )
      );
    } catch (err) {
      clearEl(listMount, el("div", { className: "cmp-empty-state", text: err.message }));
    }
  };

  let timer = null;
  const searchInput = el("input", {
    className: "mac-input",
    type: "search",
    placeholder: "搜索标准编号 / 中文名 / 英文简称...",
    value: kw,
    onInput: (e) => {
      kw = e.target.value;
      clearTimeout(timer);
      timer = setTimeout(doSearch, 200);
    },
  });

  doSearch();

  Modal.open({
    title: "可选关联数据标准",
    body: el("div", { style: { display: "flex", flexDirection: "column", gap: "10px" } }, searchInput, listMount),
    footer: [
      currentCode
        ? el("button", {
            type: "button",
            className: "mac-btn",
            style: { marginRight: "auto" },
            text: "清除标准关联",
            onClick: () => {
              Modal.close();
              onPick?.("", null);
            },
          })
        : null,
      el("button", { type: "button", className: "mac-btn", text: "关闭", onClick: () => Modal.close() }),
    ].filter(Boolean),
    width: "540px",
  });
}

export async function fetchAvailableLlmOptions() {
  try {
    const res = await platformApi.listLlmProviders();
    const providers = (res.providers || []).filter((p) => p.enabled !== false);
    const out = [];
    for (const p of providers) {
      const models = Array.isArray(p.models) && p.models.length ? p.models : p.default_model ? [p.default_model] : [];
      for (const m of models) {
        out.push({
          provider_id: p.provider_id,
          provider_name: p.name || p.provider_id,
          model: m,
          label: `${p.name || p.provider_id} · ${m}`,
        });
      }
    }
    return out;
  } catch (_e) {
    return [];
  }
}
