/**
 * Data.O.G 库级动态落标适配策略配置与实时试算弹窗 (Apple HIG Two-Pane Sheet)
 *
 * 严格零 XSS（全部通过 dom.js 安全节点工厂构建）与零顶层浏览器全局依赖（兼容无头 Node 单测）。
 */

import { badge, clearEl, el, statusDot } from "../../core/dom.js";
import { standardsApi } from "../../core/platform_api.js";
import { Modal } from "../../ui/modal.js";
import { Toast } from "../../ui/toast.js";

const SCALE_APPLY_OPTIONS = [
  { value: "VARCHAR", label: "VARCHAR" },
  { value: "VARCHAR2", label: "VARCHAR2" },
  { value: "CHARACTER VARYING", label: "CHARACTER VARYING" },
  { value: "CHAR", label: "CHAR" },
  { value: "NVARCHAR", label: "NVARCHAR" },
  { value: "NVARCHAR2", label: "NVARCHAR2" },
];

const QUICK_MAPPINGS = [
  {
    label: "VARCHAR→NVARCHAR2(原长)",
    item: {
      from_types: ["VARCHAR", "VARCHAR2", "CHARACTER VARYING"],
      to_type: "NVARCHAR2",
      preserve_args: true,
      note: "按原长度转为字符语义 NVARCHAR2",
    },
  },
  {
    label: "DATETIME→TIMESTAMP(0)",
    item: {
      from_types: ["DATETIME"],
      to_type: "TIMESTAMP(0)",
      preserve_args: false,
      note: "DATETIME 转 TIMESTAMP(0)",
    },
  },
  {
    label: "TINYINT→SMALLINT",
    item: {
      from_types: ["TINYINT"],
      to_type: "SMALLINT",
      preserve_args: false,
      note: "TINYINT 转 SMALLINT",
    },
  },
  {
    label: "CHAR→VARCHAR",
    item: {
      from_types: ["CHAR", "CHARACTER", "BPCHAR"],
      to_type: "VARCHAR",
      preserve_args: true,
      note: "定长 CHAR 转 VARCHAR",
    },
  },
];

const QUICK_RULES = [
  {
    label: "+ CHAR(1) 原长",
    rule: {
      id: "",
      name: "单字符/标志位保持原长",
      enabled: true,
      match: {
        base_types: ["CHAR", "VARCHAR", "VARCHAR2"],
        min_len: null,
        max_len: 1,
        data_categories: [],
        domain_keywords: [],
        name_keywords: [],
      },
      action: {
        mode: "keep_raw",
        to_type: "",
        multiplier: 1.0,
        fixed_length: null,
        max_length: null,
        overflow_type: "",
      },
    },
  },
  {
    label: "+ 编码/指示器类不扩容",
    rule: {
      id: "",
      name: "编码/指示器类纯 ASCII 不扩容",
      enabled: true,
      match: {
        base_types: ["VARCHAR", "VARCHAR2", "CHAR"],
        min_len: null,
        max_len: null,
        data_categories: ["编码类", "指示器类", "代码类"],
        domain_keywords: [],
        name_keywords: [],
      },
      action: {
        mode: "keep_raw",
        to_type: "",
        multiplier: 1.0,
        fixed_length: null,
        max_length: null,
        overflow_type: "",
      },
    },
  },
  {
    label: "+ 自定义例外",
    rule: {
      id: "",
      name: "自定义条件例外",
      enabled: true,
      match: {
        base_types: ["VARCHAR", "VARCHAR2"],
        min_len: null,
        max_len: null,
        data_categories: [],
        domain_keywords: [],
        name_keywords: [],
      },
      action: {
        mode: "scale_and_rewrite",
        to_type: "NVARCHAR2",
        multiplier: 1.0,
        fixed_length: null,
        max_length: null,
        overflow_type: "",
      },
    },
  },
];

const COMP_TONE_MAP = {
  COMPLIANT: "success",
  PARTIAL_COMPLIANT: "warn",
  COMMENT_ONLY: "info",
  NON_COMPLIANT: "danger",
  STD_MISSING: "warn",
  UNBOUND: "muted",
};

function deepClone(obj) {
  return JSON.parse(JSON.stringify(obj ?? {}));
}

function splitTokens(txt, { upper = false } = {}) {
  return String(txt || "")
    .split(/[,，;；\r\n]+/)
    .map((s) => (upper ? s.trim().toUpperCase() : s.trim()))
    .filter(Boolean);
}

function defaultPolicyDraft() {
  return {
    enabled: false,
    preset_id: "passthrough",
    name: "原样直通（官方标准）",
    anti_shrink: false,
    strict_national_char: false,
    string_scaling: {
      enabled: false,
      multiplier: 1.0,
      apply_to: ["VARCHAR", "VARCHAR2", "CHARACTER VARYING"],
      skip_explicit_byte_unit: true,
      min_length: 2,
      max_length: 4000,
      overflow_type: "TEXT",
    },
    type_mappings: [],
    conditional_rules: [],
  };
}

function normalizeDraft(raw) {
  const base = defaultPolicyDraft();
  if (!raw || typeof raw !== "object") return base;
  const sc = raw.string_scaling && typeof raw.string_scaling === "object" ? raw.string_scaling : {};
  return {
    enabled: Boolean(raw.enabled),
    preset_id: String(raw.preset_id || (raw.enabled ? "custom" : "passthrough")),
    name: String(raw.name || (raw.enabled ? "自定义适配策略" : "原样直通（官方标准）")),
    anti_shrink: Boolean(raw.anti_shrink),
    strict_national_char: Boolean(raw.strict_national_char),
    string_scaling: {
      enabled: Boolean(sc.enabled),
      multiplier: Number(sc.multiplier) > 0 ? Number(sc.multiplier) : 1.0,
      apply_to:
        Array.isArray(sc.apply_to) && sc.apply_to.length
          ? [...sc.apply_to]
          : ["VARCHAR", "VARCHAR2", "CHARACTER VARYING"],
      skip_explicit_byte_unit: sc.skip_explicit_byte_unit !== false,
      min_length: Number.isFinite(Number(sc.min_length)) ? Number(sc.min_length) : 2,
      max_length: Number.isFinite(Number(sc.max_length)) ? Number(sc.max_length) : 4000,
      overflow_type: String(sc.overflow_type || "TEXT").toUpperCase() || "TEXT",
    },
    type_mappings: Array.isArray(raw.type_mappings) ? deepClone(raw.type_mappings) : [],
    conditional_rules: Array.isArray(raw.conditional_rules) ? deepClone(raw.conditional_rules) : [],
  };
}

function hasNationalTarget(draft) {
  const isNc = (t) => /^(?:NVARCHAR2?|NCHAR|NATIONAL\s+CHAR)/i.test(String(t || "").trim());
  if ((draft.type_mappings || []).some((m) => isNc(m?.to_type))) return true;
  if (
    (draft.conditional_rules || []).some(
      (r) => r?.enabled !== false && r?.action?.mode === "scale_and_rewrite" && isNc(r?.action?.to_type)
    )
  ) {
    return true;
  }
  return false;
}

function buildSwitchRow({ label, hint = "", checked = false, disabled = false, onChange }) {
  const input = el("input", {
    type: "checkbox",
    role: "switch",
    className: "mac-switch-input",
    checked: Boolean(checked),
    disabled: Boolean(disabled),
    onChange: (e) => onChange?.(Boolean(e.target.checked)),
  });
  return el(
    "label",
    { className: "adapt-switch-row", title: hint || label },
    el(
      "span",
      { className: "adapt-switch-label-wrap" },
      el("span", { className: "adapt-switch-label", text: label }),
      hint ? el("span", { className: "adapt-switch-hint", text: hint }) : null
    ),
    el(
      "span",
      { className: "mac-switch", "aria-hidden": "true" },
      input,
      el("span", { className: "mac-switch-track" }, el("span", { className: "mac-switch-thumb" }))
    )
  );
}

/**
 * 打开库级动态落标适配策略配置与实时试算弹窗.
 */
export async function openAdaptationPolicyModal({
  connection = null,
  formatProfile = "AUTO",
  schemaName = "",
  tableName = "",
  policies = [],
  onSave = null,
  onPoliciesChanged = null,
} = {}) {
  if (!connection?.connection_id) {
    Toast.warn("请先选择一个数据源连接");
    return;
  }

  let policyList = Array.isArray(policies) && policies.length ? deepClone(policies) : [];
  if (!policyList.length) {
    try {
      const res = await standardsApi.listAdaptationPolicies();
      policyList = Array.isArray(res.policies) ? res.policies : [];
    } catch (_e) {
      policyList = [];
    }
  }

  let draft = normalizeDraft(connection.adaptation_policy);
  let saving = false;
  let previewSeq = 0;
  let previewTimer = null;
  let previewData = null;
  let previewLoading = false;
  let previewError = "";
  let tplSaveName = "";
  let tplSaveMode = false;

  const configMount = el("div", { className: "adapt-pane-config" });
  const previewMount = el("div", { className: "adapt-pane-preview" });
  const saveBtn = el("button", {
    type: "button",
    className: "mac-btn mac-btn-primary",
    text: "保存并应用",
  });

  const markCustom = () => {
    const builtinIds = new Set(["passthrough", "utf8_byte_3x", "utf8mb4_byte_4x", "dws_nvarchar2"]);
    if (builtinIds.has(draft.preset_id)) {
      draft.preset_id = draft.enabled ? "custom" : "passthrough";
      if (draft.enabled && (!draft.name || draft.name.includes("原样直通"))) {
        draft.name = "自定义适配策略";
      }
    }
  };

  const schedulePreview = (immediate = false) => {
    clearTimeout(previewTimer);
    const run = async () => {
      const seq = ++previewSeq;
      previewLoading = true;
      previewError = "";
      renderPreview();
      try {
        const res = await standardsApi.previewAdaptationPolicy({
          connection_id: connection.connection_id,
          format_profile: formatProfile || connection.standard_format || "AUTO",
          db_type: connection.db_type || "DWS",
          schema_name: schemaName || "",
          table_name: tableName || "",
          policy: draft,
          limit: 24,
        });
        if (seq !== previewSeq) return;
        previewData = res;
        previewLoading = false;
        renderPreview();
      } catch (err) {
        if (seq !== previewSeq) return;
        previewLoading = false;
        previewError = err?.message || "试算预览失败";
        renderPreview();
      }
    };
    if (immediate) {
      run();
    } else {
      previewTimer = setTimeout(run, 180);
    }
  };

  const applyPreset = (presetObj) => {
    if (!presetObj?.policy) return;
    draft = normalizeDraft(presetObj.policy);
    draft.preset_id = presetObj.policy_id || draft.preset_id;
    draft.name = presetObj.name || draft.name;
    renderConfig();
    schedulePreview(true);
  };

  const renderPreview = () => {
    const srcLabel = previewData?.source_label || (tableName ? `当前表 ${schemaName}.${tableName}` : "标准字典样例");
    const totalN = Number(previewData?.total_samples || 0);
    const changedN = Number(previewData?.changed_count || 0);
    const rows = Array.isArray(previewData?.rows) ? previewData.rows : [];

    const head = el(
      "div",
      { className: "adapt-preview-head" },
      el(
        "div",
        { style: { display: "flex", alignItems: "center", gap: "6px", flexWrap: "wrap" } },
        el("strong", { style: { fontSize: "12.5px" }, text: "实时试算预览" }),
        badge(srcLabel, "info")
      ),
      el(
        "div",
        { style: { display: "flex", alignItems: "center", gap: "6px" } },
        previewLoading
          ? badge("试算中…", "neutral")
          : badge(`${changedN} / ${totalN} 项生效`, changedN > 0 ? "success" : "neutral")
      )
    );

    let bodyNode;
    if (previewError) {
      bodyNode = el("div", { className: "adapt-preview-empty", text: previewError });
    } else if (!rows.length) {
      bodyNode = el("div", {
        className: "adapt-preview-empty",
        text: previewLoading ? "正在实时试算…" : "暂无可试算样例",
      });
    } else {
      bodyNode = el(
        "div",
        { className: "adapt-preview-list" },
        rows.map((r) => {
          const isTableRow = Boolean(r.actual_type);
          const compTone = COMP_TONE_MAP[r.compliance_status] || "muted";
          return el(
            "div",
            { className: `adapt-preview-row ${r.changed ? "is-changed" : ""}` },
            el(
              "div",
              { className: "adapt-preview-col-meta" },
              el(
                "div",
                { className: "adapt-preview-col-name" },
                el("span", { className: "mono", style: { fontWeight: "600" }, text: r.column_name || r.en_abbr || r.std_code }),
                r.data_category ? badge(r.data_category, "neutral") : null
              ),
              el("div", {
                className: "adapt-preview-col-sub",
                text: `${r.cn_name || ""}${r.domain_name ? ` · ${r.domain_name}` : ""}`,
              })
            ),
            el(
              "div",
              { className: "adapt-preview-type-flow" },
              el("span", { className: "mono adapt-type-raw", text: r.raw_target_type || "-" }),
              el("span", { className: "adapt-type-arrow", text: "→" }),
              el("span", {
                className: `mono adapt-type-adapted ${r.changed ? "is-accent" : ""}`,
                text: r.adapted_target_type || "-",
              }),
              r.reason ? badge(r.reason, r.changed ? "info" : "neutral") : null
            ),
            isTableRow
              ? el(
                  "div",
                  { className: "adapt-preview-actual" },
                  el("span", { className: "mono", style: { color: "var(--os-muted)" }, text: `实库 ${r.actual_type}` }),
                  r.compliance_status ? statusDot(r.compliance_label || r.compliance_status, compTone) : null,
                  r.anti_shrink_pass ? badge("防缩水", "warn") : null
                )
              : null
          );
        })
      );
    }

    clearEl(previewMount, head, bodyNode);
  };

  const renderConfig = () => {
    const builtins = policyList.filter((p) => p.is_builtin);
    const customs = policyList.filter((p) => !p.is_builtin);
    const activeCustom = customs.find((p) => p.policy_id === draft.preset_id) || null;
    const autoNc = hasNationalTarget(draft);

    // 1. 预设与自定义模板卡片
    const presetChips = el(
      "div",
      { className: "adapt-chip-row" },
      builtins.map((p) =>
        el("button", {
          type: "button",
          className: `adapt-chip ${draft.preset_id === p.policy_id ? "is-active" : ""}`,
          title: p.description || p.name,
          text: p.short_label || p.name,
          onClick: () => applyPreset(p),
        })
      )
    );

    const customRow = el(
      "div",
      { className: "adapt-tpl-bar" },
      customs.length
        ? el(
            "select",
            {
              className: "mac-input mac-input-sm",
              "aria-label": "已保存自定义模板",
              style: { flex: "1", minWidth: "140px" },
              onChange: (e) => {
                const picked = customs.find((c) => c.policy_id === e.target.value);
                if (picked) applyPreset(picked);
              },
            },
            el("option", { value: "", text: `自定义模板 (${customs.length})` }),
            ...customs.map((c) => {
              const o = el("option", { value: c.policy_id, text: c.name });
              if (draft.preset_id === c.policy_id) o.selected = true;
              return o;
            })
          )
        : el("span", { style: { fontSize: "11px", color: "var(--os-muted)", flex: "1" }, text: "可将当前规则存为团队共享模板" }),
      el("button", {
        type: "button",
        className: "btn btn-xs",
        text: tplSaveMode ? "收起" : "存为模板",
        onClick: () => {
          tplSaveMode = !tplSaveMode;
          tplSaveName = activeCustom?.name || (draft.enabled ? draft.name : "");
          renderConfig();
        },
      }),
      activeCustom
        ? el("button", {
            type: "button",
            className: "btn btn-xs btn-ghost",
            style: { color: "var(--os-danger)" },
            text: "删除模板",
            onClick: async () => {
              try {
                const res = await standardsApi.deleteAdaptationPolicy(activeCustom.policy_id);
                policyList = Array.isArray(res.policies) ? res.policies : policyList;
                draft.preset_id = draft.enabled ? "custom" : "passthrough";
                onPoliciesChanged?.(policyList);
                Toast.success("已删除自定义策略模板");
                renderConfig();
              } catch (err) {
                Toast.error(err.message);
              }
            },
          })
        : null
    );

    const saveTplInline = tplSaveMode
      ? el(
          "div",
          { className: "adapt-inline-form" },
          el("input", {
            className: "mac-input mac-input-sm",
            placeholder: "模板名称（如 DWS 客户库 NVARCHAR2 规则）",
            value: tplSaveName,
            style: { flex: "1" },
            onInput: (e) => {
              tplSaveName = e.target.value;
            },
          }),
          el("button", {
            type: "button",
            className: "btn btn-xs mac-btn-primary",
            text: "保存模板",
            onClick: async () => {
              const nm = tplSaveName.trim();
              if (!nm) {
                Toast.warn("请填写模板名称");
                return;
              }
              try {
                const res = await standardsApi.saveAdaptationPolicy({
                  policy_id: activeCustom ? activeCustom.policy_id : null,
                  name: nm,
                  description: `${connection.db_type || "DB"} 动态落标策略`,
                  policy: { ...draft, name: nm },
                });
                policyList = Array.isArray(res.policies) ? res.policies : policyList;
                if (res.policy?.policy_id) {
                  draft.preset_id = res.policy.policy_id;
                  draft.name = res.policy.name || nm;
                }
                tplSaveMode = false;
                onPoliciesChanged?.(policyList);
                Toast.success(`模板「${nm}」已保存（随工作区共享）`);
                renderConfig();
              } catch (err) {
                Toast.error(err.message);
              }
            },
          })
        )
      : null;

    const presetCard = el(
      "div",
      { className: "adapt-card" },
      el("div", { className: "adapt-card-title", text: "策略预设与模板" }),
      presetChips,
      customRow,
      saveTplInline
    );

    // 2. 核心开关卡片
    const toggleCard = el(
      "div",
      { className: "adapt-card" },
      el("div", { className: "adapt-card-title", text: "核心策略" }),
      buildSwitchRow({
        label: "启用动态落标适配",
        hint: "关闭时按所选官方格式列原样核验与贯标",
        checked: draft.enabled,
        onChange: (v) => {
          draft.enabled = v;
          if (!v) draft.preset_id = "passthrough";
          else markCustom();
          renderConfig();
          schedulePreview(true);
        },
      }),
      buildSwitchRow({
        label: "防缩水保护",
        hint: "实库更宽（含无界 TEXT/CLOB）判「部分落标」，入队保留原长不缩窄",
        checked: draft.anti_shrink,
        disabled: !draft.enabled,
        onChange: (v) => {
          draft.anti_shrink = v;
          markCustom();
          renderConfig();
          schedulePreview();
        },
      }),
      buildSwitchRow({
        label: "严格区分 NVARCHAR / VARCHAR",
        hint: autoNc ? "已因 NVARCHAR2 改写规则自动生效" : "开启后 VARCHAR(30) 与 NVARCHAR2(30) 视为不同类型",
        checked: Boolean(draft.strict_national_char || autoNc),
        disabled: !draft.enabled || autoNc,
        onChange: (v) => {
          draft.strict_national_char = v;
          markCustom();
          renderConfig();
          schedulePreview();
        },
      })
    );

    // 3. 基础类型改写卡片（含 VARCHAR -> NVARCHAR2 原长）
    const mappingRows = (draft.type_mappings || []).map((mp, idx) =>
      el(
        "div",
        { className: "adapt-mapping-row" },
        el("input", {
          className: "mac-input input-xs mono",
          style: { flex: "1.2", minWidth: "90px" },
          placeholder: "原类型如 VARCHAR,VARCHAR2",
          disabled: !draft.enabled,
          value: (mp.from_types || []).join(", "),
          onInput: (e) => {
            mp.from_types = splitTokens(e.target.value, { upper: true });
            markCustom();
            schedulePreview();
          },
        }),
        el("span", { className: "adapt-type-arrow", text: "→" }),
        el("input", {
          className: "mac-input input-xs mono",
          style: { flex: "0.9", minWidth: "84px" },
          placeholder: "目标如 NVARCHAR2",
          disabled: !draft.enabled,
          value: mp.to_type || "",
          onInput: (e) => {
            mp.to_type = e.target.value.trim().toUpperCase();
            markCustom();
            schedulePreview();
          },
        }),
        el(
          "label",
          { className: "adapt-mini-check", title: "勾选后保留原括号长度，如 VARCHAR(30) → NVARCHAR2(30)" },
          el("input", {
            type: "checkbox",
            disabled: !draft.enabled,
            checked: mp.preserve_args !== false,
            onChange: (e) => {
              mp.preserve_args = Boolean(e.target.checked);
              markCustom();
              schedulePreview();
            },
          }),
          el("span", { text: "保原长" })
        ),
        el("button", {
          type: "button",
          className: "btn btn-xs btn-ghost",
          disabled: !draft.enabled,
          text: "×",
          title: "删除该映射",
          onClick: () => {
            draft.type_mappings.splice(idx, 1);
            markCustom();
            renderConfig();
            schedulePreview();
          },
        })
      )
    );

    const mappingCard = el(
      "div",
      { className: `adapt-card ${!draft.enabled ? "is-disabled" : ""}` },
      el("div", { className: "adapt-card-title", text: "跨方言基础类型改写" }),
      mappingRows.length
        ? el("div", { className: "adapt-stack" }, mappingRows)
        : el("div", { className: "adapt-empty-hint", text: "暂无基础类型改写，可点下方快捷添加" }),
      el(
        "div",
        { className: "adapt-chip-row", style: { marginTop: "6px" } },
        QUICK_MAPPINGS.map((qm) =>
          el("button", {
            type: "button",
            className: "adapt-chip adapt-chip-sm",
            disabled: !draft.enabled,
            text: `+ ${qm.label}`,
            onClick: () => {
              draft.type_mappings.push(deepClone(qm.item));
              markCustom();
              renderConfig();
              schedulePreview(true);
            },
          })
        ),
        el("button", {
          type: "button",
          className: "adapt-chip adapt-chip-sm",
          disabled: !draft.enabled,
          text: "+ 自定义",
          onClick: () => {
            draft.type_mappings.push({
              from_types: ["VARCHAR"],
              to_type: "NVARCHAR2",
              preserve_args: true,
              note: "",
            });
            markCustom();
            renderConfig();
            schedulePreview();
          },
        })
      )
    );

    // 4. 字符类长度倍率与上限封顶
    const sc = draft.string_scaling;
    const applySet = new Set((sc.apply_to || []).map((x) => String(x).toUpperCase()));
    const scalingCard = el(
      "div",
      { className: `adapt-card ${!draft.enabled ? "is-disabled" : ""}` },
      el("div", { className: "adapt-card-title", text: "字符长度倍率与封顶" }),
      buildSwitchRow({
        label: "启用字符长度倍率扩容",
        hint: "按 ceil(原长度 × 倍率) 计算，不启用时仅保留上限溢出保护",
        checked: Boolean(sc.enabled),
        disabled: !draft.enabled,
        onChange: (v) => {
          sc.enabled = v;
          if (v && Number(sc.multiplier) === 1) sc.multiplier = 3;
          markCustom();
          renderConfig();
          schedulePreview(true);
        },
      }),
      el(
        "div",
        { className: "adapt-grid-2" },
        el(
          "div",
          { className: "adapt-field" },
          el("span", { className: "adapt-field-label", text: "长度倍率" }),
          el(
            "div",
            { style: { display: "flex", alignItems: "center", gap: "4px", flexWrap: "wrap" } },
            [1, 1.5, 2, 3, 4].map((m) =>
              el("button", {
                type: "button",
                className: `adapt-chip adapt-chip-xs ${Math.abs(Number(sc.multiplier) - m) < 1e-6 ? "is-active" : ""}`,
                disabled: !draft.enabled || !sc.enabled,
                text: `×${m}`,
                onClick: () => {
                  sc.multiplier = m;
                  markCustom();
                  renderConfig();
                  schedulePreview(true);
                },
              })
            ),
            el("input", {
              className: "mac-input input-xs mono",
              type: "number",
              min: "0.1",
              max: "20",
              step: "0.5",
              disabled: !draft.enabled || !sc.enabled,
              value: String(sc.multiplier ?? 1),
              style: { width: "62px" },
              onInput: (e) => {
                const v = Number(e.target.value);
                if (Number.isFinite(v) && v > 0) {
                  sc.multiplier = v;
                  markCustom();
                  schedulePreview();
                }
              },
            })
          )
        ),
        el(
          "div",
          { className: "adapt-field" },
          el("span", { className: "adapt-field-label", text: "最小生效长度" }),
          el("input", {
            className: "mac-input input-xs mono",
            type: "number",
            min: "0",
            max: "10000",
            disabled: !draft.enabled || !sc.enabled,
            value: String(sc.min_length ?? 2),
            style: { width: "90px" },
            onInput: (e) => {
              sc.min_length = Math.max(0, Number(e.target.value) || 0);
              markCustom();
              schedulePreview();
            },
          })
        ),
        el(
          "div",
          { className: "adapt-field" },
          el("span", { className: "adapt-field-label", text: "上限阈值（0 不限）" }),
          el("input", {
            className: "mac-input input-xs mono",
            type: "number",
            min: "0",
            max: "1000000",
            disabled: !draft.enabled,
            value: String(sc.max_length ?? 4000),
            style: { width: "100px" },
            onInput: (e) => {
              sc.max_length = Math.max(0, Number(e.target.value) || 0);
              markCustom();
              schedulePreview();
            },
          })
        ),
        el(
          "div",
          { className: "adapt-field" },
          el("span", { className: "adapt-field-label", text: "超限转换" }),
          el(
            "select",
            {
              className: "mac-input input-xs",
              disabled: !draft.enabled,
              onChange: (e) => {
                sc.overflow_type = e.target.value || "TEXT";
                markCustom();
                schedulePreview(true);
              },
            },
            [
              { value: "TEXT", label: "升级为 TEXT" },
              { value: "CLOB", label: "升级为 CLOB" },
              { value: "STRING", label: "升级为 STRING" },
              { value: "CLAMP", label: "封顶截断至上限" },
            ].map((o) => {
              const opt = el("option", { value: o.value, text: o.label });
              if (String(sc.overflow_type || "TEXT").toUpperCase() === o.value) opt.selected = true;
              return opt;
            })
          )
        )
      ),
      sc.enabled
        ? el(
            "div",
            { className: "adapt-field", style: { marginTop: "6px" } },
            el("span", { className: "adapt-field-label", text: "参与倍率放大的原类型" }),
            el(
              "div",
              { className: "adapt-chip-row" },
              SCALE_APPLY_OPTIONS.map((opt) => {
                const on = applySet.has(opt.value);
                return el("button", {
                  type: "button",
                  className: `adapt-chip adapt-chip-xs ${on ? "is-active" : ""}`,
                  disabled: !draft.enabled,
                  text: opt.label,
                  onClick: () => {
                    if (on) applySet.delete(opt.value);
                    else applySet.add(opt.value);
                    sc.apply_to = [...applySet];
                    markCustom();
                    renderConfig();
                    schedulePreview(true);
                  },
                });
              })
            )
          )
        : null
    );

    // 5. 条件细分例外卡片
    const ruleCards = (draft.conditional_rules || []).map((rule, idx) => {
      const m = rule.match || (rule.match = {});
      const a = rule.action || (rule.action = { mode: "keep_raw" });
      return el(
        "div",
        { className: "adapt-rule-card" },
        el(
          "div",
          { className: "adapt-rule-head" },
          el("input", {
            type: "checkbox",
            disabled: !draft.enabled,
            checked: rule.enabled !== false,
            onChange: (e) => {
              rule.enabled = Boolean(e.target.checked);
              markCustom();
              schedulePreview();
            },
          }),
          el("input", {
            className: "mac-input input-xs",
            style: { flex: "1", fontWeight: "600" },
            disabled: !draft.enabled,
            value: rule.name || "",
            placeholder: "规则名称",
            onInput: (e) => {
              rule.name = e.target.value;
              markCustom();
            },
          }),
          el("button", {
            type: "button",
            className: "btn btn-xs btn-ghost",
            disabled: !draft.enabled || idx === 0,
            text: "↑",
            title: "上移优先级",
            onClick: () => {
              const tmp = draft.conditional_rules[idx - 1];
              draft.conditional_rules[idx - 1] = rule;
              draft.conditional_rules[idx] = tmp;
              markCustom();
              renderConfig();
              schedulePreview();
            },
          }),
          el("button", {
            type: "button",
            className: "btn btn-xs btn-ghost",
            disabled: !draft.enabled,
            text: "×",
            title: "删除规则",
            onClick: () => {
              draft.conditional_rules.splice(idx, 1);
              markCustom();
              renderConfig();
              schedulePreview();
            },
          })
        ),
        el(
          "div",
          { className: "adapt-rule-grid" },
          el("input", {
            className: "mac-input input-xs mono",
            disabled: !draft.enabled,
            placeholder: "原类型（如 VARCHAR,CHAR）",
            value: (m.base_types || []).join(","),
            onInput: (e) => {
              m.base_types = splitTokens(e.target.value, { upper: true });
              markCustom();
              schedulePreview();
            },
          }),
          el("input", {
            className: "mac-input input-xs mono",
            type: "number",
            min: "0",
            disabled: !draft.enabled,
            placeholder: "原长度 ≤（选填）",
            value: m.max_len ?? "",
            onInput: (e) => {
              const v = e.target.value.trim();
              m.max_len = v === "" ? null : Math.max(0, Number(v) || 0);
              markCustom();
              schedulePreview();
            },
          }),
          el("input", {
            className: "mac-input input-xs",
            disabled: !draft.enabled,
            placeholder: "数据类别（如 编码类,指示器类）",
            value: (m.data_categories || []).join(","),
            onInput: (e) => {
              m.data_categories = splitTokens(e.target.value);
              markCustom();
              schedulePreview();
            },
          }),
          el("input", {
            className: "mac-input input-xs",
            disabled: !draft.enabled,
            placeholder: "名称/引用域关键字（选填）",
            value: (m.name_keywords || []).join(","),
            onInput: (e) => {
              m.name_keywords = splitTokens(e.target.value);
              markCustom();
              schedulePreview();
            },
          })
        ),
        el(
          "div",
          { className: "adapt-rule-action-row" },
          el("span", { style: { fontSize: "11px", color: "var(--os-muted)" }, text: "命中后" }),
          el(
            "select",
            {
              className: "mac-input input-xs",
              disabled: !draft.enabled,
              onChange: (e) => {
                a.mode = e.target.value;
                markCustom();
                renderConfig();
                schedulePreview(true);
              },
            },
            [
              { value: "keep_raw", label: "保持官方原类型" },
              { value: "scale_and_rewrite", label: "自定义改写/倍率" },
            ].map((o) => {
              const opt = el("option", { value: o.value, text: o.label });
              if ((a.mode || "keep_raw") === o.value) opt.selected = true;
              return opt;
            })
          ),
          a.mode === "scale_and_rewrite"
            ? el("input", {
                className: "mac-input input-xs mono",
                style: { width: "112px" },
                disabled: !draft.enabled,
                placeholder: "目标类型(可选)",
                value: a.to_type || "",
                onInput: (e) => {
                  a.to_type = e.target.value.trim().toUpperCase();
                  markCustom();
                  schedulePreview();
                },
              })
            : null,
          a.mode === "scale_and_rewrite"
            ? el("input", {
                className: "mac-input input-xs mono",
                type: "number",
                min: "0.1",
                max: "20",
                step: "0.5",
                style: { width: "68px" },
                disabled: !draft.enabled,
                placeholder: "倍率",
                value: String(a.multiplier ?? 1),
                onInput: (e) => {
                  const v = Number(e.target.value);
                  if (Number.isFinite(v) && v > 0) {
                    a.multiplier = v;
                    markCustom();
                    schedulePreview();
                  }
                },
              })
            : null
        )
      );
    });

    const rulesCard = el(
      "div",
      { className: `adapt-card ${!draft.enabled ? "is-disabled" : ""}` },
      el("div", { className: "adapt-card-title", text: "条件细分例外（自上而下命中首条）" }),
      ruleCards.length
        ? el("div", { className: "adapt-stack" }, ruleCards)
        : el("div", { className: "adapt-empty-hint", text: "暂无条件例外，所有字段均走上方通用基线" }),
      el(
        "div",
        { className: "adapt-chip-row", style: { marginTop: "6px" } },
        QUICK_RULES.map((qr) =>
          el("button", {
            type: "button",
            className: "adapt-chip adapt-chip-sm",
            disabled: !draft.enabled,
            text: qr.label,
            onClick: () => {
              const nr = deepClone(qr.rule);
              nr.id = `rule_${Date.now()}_${draft.conditional_rules.length + 1}`;
              draft.conditional_rules.push(nr);
              markCustom();
              renderConfig();
              schedulePreview(true);
            },
          })
        )
      )
    );

    clearEl(configMount, presetCard, toggleCard, mappingCard, scalingCard, rulesCard);
  };

  saveBtn.addEventListener("click", async () => {
    if (saving) return;
    saving = true;
    saveBtn.disabled = true;
    saveBtn.textContent = "保存中…";
    try {
      await onSave?.(deepClone(draft));
      clearTimeout(previewTimer);
      Modal.close("saved");
    } catch (err) {
      Toast.error(err?.message || "保存失败");
      saving = false;
      saveBtn.disabled = false;
      saveBtn.textContent = "保存并应用";
    }
  });

  const body = el("div", { className: "adapt-modal-layout" }, configMount, previewMount);
  const footer = [
    el("button", {
      type: "button",
      className: "mac-btn btn-ghost",
      style: { marginRight: "auto" },
      text: "恢复原样",
      onClick: () => {
        draft = defaultPolicyDraft();
        renderConfig();
        schedulePreview(true);
      },
    }),
    el("button", {
      type: "button",
      className: "mac-btn",
      text: "取消",
      onClick: () => {
        clearTimeout(previewTimer);
        Modal.close();
      },
    }),
    saveBtn,
  ];

  renderConfig();
  renderPreview();
  schedulePreview(true);

  Modal.open({
    title: `动态落标适配 · ${connection.name || connection.connection_id} (${connection.db_type || "DB"})`,
    width: "min(1040px, 94vw)",
    body,
    footer,
  });
}
