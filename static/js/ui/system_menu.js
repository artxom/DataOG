/**
 * Data.O.G macOS 左上角苹果风系统下拉菜单控制器 (system_menu.js)
 *
 * 功能：
 * 1. 关于 Data.O.G（About Data.O.G）：展示品牌版本、ABI 与作者联系方式 (131-6111-4561 / artxom@outlook.com)；
 * 2. 开发新工具…：弹出参数化配置弹窗并触发浏览器下载开箱即用的 Antigravity Init .zip 工作区；
 * 3. 分隔线后提供「显示桌面」与「管理应用插件」。
 *
 * 架构红线：
 * - 位于 static/js/ui/，严禁依赖 views/、api/、apps/；
 * - 100% 使用安全 DOM 工厂 (el / clearEl)，零 innerHTML，零阻塞弹窗。
 */

import {
  badge,
  clearEl,
  copyText,
  el,
  pickLocalFile,
  renderBrandMark,
  statusDot,
  svgIcon,
} from "../core/dom.js";
import { platformApi } from "../core/platform_api.js";
import { store } from "../core/state.js";
import { Modal } from "./modal.js";
import { confirmAndRestartBackend, confirmAndShutdownBackend } from "./restart_manager.js";
import { Toast } from "./toast.js";

const FALLBACK_ICON_PRESETS = [
  {
    id: "cube",
    label: "积木方块",
    path: "M12 3l8 4.5v9L12 21l-8-4.5v-9L12 3zm0 2.3L6.2 8.5 12 11.7l5.8-3.2L12 5.3zm-6 5.2v5l5 2.8v-5l-5-2.8zm12 0l-5 2.8v5l5-2.8v-5z",
  },
  {
    id: "sparkles",
    label: "智能星标",
    path: "M12 3l1.8 4.6L18.5 9l-4.7 1.4L12 15l-1.8-4.6L5.5 9l4.7-1.4L12 3zm6.5 11l.9 2.1 2.1.9-2.1.9-.9 2.1-.9-2.1-2.1-.9 2.1-.9.9-2.1z",
  },
  {
    id: "shield",
    label: "安全护盾",
    path: "M12 3l7 3v5c0 5-3.5 8.5-7 10-3.5-1.5-7-5-7-10V6l7-3zm-2 9l2 2 4-4",
  },
  {
    id: "chart",
    label: "分析看板",
    path: "M4 19h16M7 16V9m5 7V5m5 11v-4",
  },
  {
    id: "database",
    label: "数据仓库",
    path: "M12 4c4.4 0 8 1.3 8 3s-3.6 3-8 3-8-1.3-8-3 3.6-3 8-3zm-8 5v5c0 1.7 3.6 3 8 3s8-1.3 8-3V9m-16 5v4c0 1.7 3.6 3 8 3s8-1.3 8-3v-4",
  },
  {
    id: "bolt",
    label: "极速引擎",
    path: "M13 2L4 14h7l-1 8 9-12h-7l1-8z",
  },
  {
    id: "code",
    label: "代码工程",
    path: "M8 7l-5 5 5 5M16 7l5 5-5 5M14 4l-4 16",
  },
  {
    id: "layers",
    label: "分层治理",
    path: "M12 2L2 7l10 5 10-5-10-5zM2 17l10 5 10-5M2 12l10 5 10-5",
  },
];

const FALLBACK_GRADIENT_PRESETS = [
  { id: "sky_indigo", label: "晴空靛蓝", value: "linear-gradient(145deg, #0ea5e9, #6366f1)" },
  { id: "emerald_teal", label: "翡翠青绿", value: "linear-gradient(145deg, #10b981, #0d9488)" },
  { id: "amber_orange", label: "琥珀暖橙", value: "linear-gradient(145deg, #f59e0b, #ea580c)" },
  { id: "rose_pink", label: "玫瑰洋红", value: "linear-gradient(145deg, #f43f5e, #db2777)" },
  { id: "violet_purple", label: "星云紫罗", value: "linear-gradient(145deg, #8b5cf6, #7c3aed)" },
  { id: "cobalt_blue", label: "深海钴蓝", value: "linear-gradient(145deg, #2563eb, #1d4ed8)" },
  { id: "slate_graphite", label: "石墨深灰", value: "linear-gradient(145deg, #475569, #1e293b)" },
  { id: "cyan_mint", label: "青翠薄荷", value: "linear-gradient(145deg, #06b6d4, #22c55e)" },
];

const DEFAULT_RESERVED_IDS = new Set([
  "standard_migrator",
  "cross_comparator",
  "ddl_translator",
  "data_explorer",
  "ai_assistant",
  "settings",
  "explorer",
  "standard",
  "comparator",
  "polyglot",
  "platform",
  "core",
  "modules",
  "plugins",
]);

const SAFE_PLUGIN_ID_RE = /^[a-z][a-z0-9_]{1,47}$/;
const SAFE_SEMVER_RE = /^\d+\.\d+\.\d+$/;
const SAFE_SQL_IDENT_RE = /^[a-zA-Z_][a-zA-Z0-9_]{0,63}$/;

function drawCustomSvg(pathD, size = 20) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("width", String(size));
  svg.setAttribute("height", String(size));
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.8");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");
  const p = document.createElementNS("http://www.w3.org/2000/svg", "path");
  p.setAttribute("d", String(pathD || ""));
  svg.appendChild(p);
  return svg;
}

export function openAboutDialog() {
  const metaVer =
    typeof document !== "undefined"
      ? document.querySelector?.('meta[name="dataog-ui-version"]')?.getAttribute?.("content")
      : "";
  const ver = String(store.state.version || metaVer || "5.5.1");
  const abi = String(store.state.platformAbi || "4.0");
  const about = store.state.about || {};
  const author = String(about.author || "artxom");
  const phone = String(about.phone || "131-6111-4561");
  const email = String(about.email || "artxom@outlook.com");
  const lic = store.state.license || {};
  const licSummary = lic.authorized
    ? `已激活 · 有效期至 ${lic.expires_date || "长期"}`
    : "未激活";

  const makeContactRow = (label, value, copyLabel) =>
    el(
      "div",
      { className: "about-dialog-row" },
      el("span", { className: "about-dialog-lbl", text: label }),
      el("span", { className: "about-dialog-val mono", text: value }),
      el(
        "button",
        {
          type: "button",
          className: "btn btn-xs",
          onClick: async () => {
            try {
              await copyText(value);
              Toast.success(`已复制${copyLabel}`);
            } catch (_err) {
              Toast.warn(`请手动复制: ${value}`);
            }
          },
        },
        svgIcon("copy", 12),
        el("span", { text: "复制" })
      )
    );

  const body = el(
    "div",
    { className: "about-dialog-body" },
    el(
      "div",
      { className: "about-dialog-hero" },
      renderBrandMark(store.state.appearance || {}, "lg"),
      el(
        "div",
        { className: "about-dialog-title-wrap" },
        el("div", { className: "about-dialog-name", text: "Data.O.G" }),
        el(
          "div",
          { className: "about-dialog-badges" },
          badge(`v${ver}`, "info"),
          badge(`插件契约 ABI v${abi}`, "neutral")
        ),
        el("div", {
          className: "muted",
          style: { fontSize: "12px" },
          text: "macOS 桌面级多功能数据工程与治理一体化系统",
        })
      )
    ),
    el(
      "div",
      { className: "about-dialog-info-card" },
      el(
        "div",
        { className: "about-dialog-row" },
        el("span", { className: "about-dialog-lbl", text: "作者" }),
        el("span", { className: "about-dialog-val", text: author })
      ),
      makeContactRow("联系电话", phone, "联系电话"),
      makeContactRow("电子邮箱", email, "邮箱地址"),
      el(
        "div",
        { className: "about-dialog-row" },
        el("span", { className: "about-dialog-lbl", text: "授权状态" }),
        el("span", { className: "about-dialog-val", text: licSummary })
      )
    ),
    el("div", {
      className: "muted",
      style: { fontSize: "11.5px", lineHeight: "1.5" },
      text: "Data.O.G 采用「无状态程序包 × 本地私有保险箱 × 团队共享工作区」三层分离架构，支持通过 Antigravity Init SDK 开发并无缝拼插独立工具插件。",
    })
  );

  const closeBtn = el("button", {
    type: "button",
    className: "mac-btn mac-btn-primary",
    autofocus: true,
    text: "关闭",
    onClick: () => Modal.close("ok"),
  });

  Modal.open({
    title: "关于 Data.O.G",
    body,
    footer: [closeBtn],
    width: "480px",
  });
}

function renderCreateSuccessReceipt(res) {
  const relPath = String(res?.workspace_rel_path || `plugins/${res?.plugin_id || ""}`);
  const cmds = res?.commands || {};
  const devMountCmd = String(cmds.dev_mount || `python3 app.py --dev-plugin ${relPath}`);
  const verifyCmd = String(cmds.verify || `python3 tools/ci_plugin_runner.py verify ${res?.plugin_id || ""}`);
  const releaseCmd = String(
    cmds.release_tag ||
      `git tag -a plugin/${res?.plugin_id || ""}/v${res?.version || "1.0.0"} -m "Release plugin ${res?.plugin_id || ""} v${res?.version || "1.0.0"}" && git push origin plugin/${res?.plugin_id || ""}/v${res?.version || "1.0.0"}`
  );

  const makeCopyBtn = (value, label, btnText = "复制") =>
    el(
      "button",
      {
        type: "button",
        className: "btn btn-xs",
        onClick: async () => {
          try {
            await copyText(value);
            Toast.success(`已复制${label}`);
          } catch (_err) {
            Toast.warn(`请手动复制: ${value}`);
          }
        },
      },
      svgIcon("copy", 12),
      el("span", { text: btnText })
    );

  const makeCmdRow = (title, cmdText, copyLabel) =>
    el(
      "div",
      { className: "sdk-receipt-cmd-row" },
      el(
        "div",
        { style: { minWidth: "0", display: "grid", gap: "3px" } },
        el("span", { className: "sdk-receipt-cmd-lbl", text: title }),
        el("code", { className: "sdk-receipt-cmd-code mono", text: cmdText })
      ),
      makeCopyBtn(cmdText, copyLabel)
    );

  const body = el(
    "div",
    { className: "sdk-receipt-body" },
    el(
      "div",
      { className: "sdk-receipt-hero" },
      el("div", { className: "sdk-receipt-icon", "aria-hidden": "true" }, svgIcon("check", 22)),
      el("div", { className: "sdk-receipt-title", text: "已创建插件工作区" }),
      el("div", {
        className: "sdk-receipt-sub mono",
        text: `${res?.name || res?.plugin_id} (${res?.plugin_id}) · v${res?.version || "1.0.0"} · ABI v${res?.platform_abi || "4.0"}`,
      })
    ),
    el(
      "div",
      { className: "sdk-receipt-card" },
      el(
        "div",
        { className: "sdk-receipt-path-row" },
        el(
          "div",
          { className: "sdk-receipt-path-main mono" },
          svgIcon("folder", 15),
          el("span", { text: relPath })
        ),
        makeCopyBtn(relPath, "工作区路径", "复制路径")
      ),
      el(
        "div",
        { className: "sdk-receipt-hint" },
        svgIcon("sparkles", 13),
        el("span", { text: "可直接用 Antigravity 打开该子目录进行隔离开发" })
      )
    ),
    el(
      "div",
      { className: "sdk-receipt-commands" },
      makeCmdRow("真实底座热挂载联调", devMountCmd, "热挂载命令"),
      makeCmdRow("零漂移校验与单测", verifyCmd, "校验命令"),
      makeCmdRow("推送标签独立发版", releaseCmd, "发版标签命令")
    )
  );

  const createAnotherBtn = el("button", {
    type: "button",
    className: "mac-btn",
    text: "继续创建另一个",
    onClick: () => openNewToolWizardDialog(),
  });
  const doneBtn = el("button", {
    type: "button",
    className: "mac-btn mac-btn-primary",
    autofocus: true,
    text: "完成",
    onClick: () => Modal.close("created"),
  });

  Modal.open({
    title: "插件工作区已就绪",
    body,
    footer: [createAnotherBtn, doneBtn],
    width: "600px",
  });
}

export async function openNewToolWizardDialog() {
  let meta = null;
  try {
    meta = await platformApi.getPluginSdkMeta();
  } catch (_err) {
    meta = null;
  }

  const canCreateInRepo = Boolean(meta?.can_create_in_repo);
  const existingRepoIds = new Set(
    Array.isArray(meta?.existing_repo_plugin_ids) ? meta.existing_repo_plugin_ids : []
  );

  const iconPresets =
    Array.isArray(meta?.icon_presets) && meta.icon_presets.length
      ? meta.icon_presets
      : FALLBACK_ICON_PRESETS;
  const gradientPresets =
    Array.isArray(meta?.gradient_presets) && meta.gradient_presets.length
      ? meta.gradient_presets
      : FALLBACK_GRADIENT_PRESETS;
  const reservedSet = new Set(
    Array.isArray(meta?.reserved_ids) && meta.reserved_ids.length
      ? meta.reserved_ids
      : DEFAULT_RESERVED_IDS
  );

  const draft = {
    name: "",
    plugin_id: "",
    summary: "",
    version: "1.0.0",
    author: String(meta?.default_author || store.state.about?.author || "artxom"),
    icon_preset: iconPresets[0].id,
    icon_gradient: gradientPresets[0].value,
    order: 70,
    reset_on_workspace_switch: true,
    include_workspace_table: true,
    workspace_table_name: "",
    include_private_table: false,
    private_table_name: "",
    goal_brief: "",
  };

  let submitting = false;

  const previewSquircle = el("span", {
    className: "squircle-icon",
    style: { background: draft.icon_gradient, width: "48px", height: "48px", borderRadius: "12px" },
  });
  const previewTitleEl = el("strong", { style: { fontSize: "13.5px" }, text: "我的新工具" });
  const previewMetaEl = el("div", {
    className: "mono muted",
    style: { fontSize: "11.5px" },
    text: canCreateInRepo
      ? "plugins/my_new_tool · /api/modules/my_new_tool"
      : "id: my_new_tool · /api/modules/my_new_tool",
  });
  const previewSummaryEl = el("div", {
    className: "muted",
    style: { fontSize: "11.5px" },
    text: "基于 Data.O.G 4.0 SDK 构建的独立可拼插应用",
  });
  const validationEl = el("div", { className: "sdk-wizard-error", hidden: true });

  const createWorkspaceBtn = canCreateInRepo
    ? el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "直接创建到 plugins/<plugin_id>/ 工作区",
      })
    : null;
  const exportZipBtn = el("button", {
    type: "button",
    className: canCreateInRepo ? "mac-btn" : "mac-btn mac-btn-primary",
    text: canCreateInRepo ? "导出为 ZIP 压缩包" : "生成并下载开发包 (.zip)",
  });
  const cancelBtn = el("button", {
    type: "button",
    className: "mac-btn",
    text: "取消",
    onClick: () => Modal.close("cancel"),
  });

  const buildPayload = () => ({
    plugin_id: draft.plugin_id.trim(),
    name: draft.name.trim(),
    summary: draft.summary.trim(),
    version: draft.version.trim(),
    author: draft.author.trim() || "artxom",
    icon_preset: draft.icon_preset,
    icon_gradient: draft.icon_gradient,
    order: draft.order,
    reset_on_workspace_switch: draft.reset_on_workspace_switch,
    include_workspace_table: draft.include_workspace_table,
    workspace_table_name: draft.workspace_table_name.trim(),
    include_private_table: draft.include_private_table,
    private_table_name: draft.private_table_name.trim(),
    goal_brief: draft.goal_brief.trim(),
  });

  const validateDraft = () => {
    const pid = draft.plugin_id.trim();
    const nm = draft.name.trim();
    if (!nm) return "请填写工具中文名称";
    if (!pid) return "请填写工具英文标识 (plugin_id)";
    if (!SAFE_PLUGIN_ID_RE.test(pid)) {
      return "工具标识需以小写字母开头，仅含小写字母、数字和下划线（2~48 位）";
    }
    if (reservedSet.has(pid)) {
      return `标识 "${pid}" 为系统保留名，请更换其他标识`;
    }
    if (!SAFE_SEMVER_RE.test(draft.version.trim())) {
      return "初始版本号必须为 X.Y.Z 格式（如 1.0.0）";
    }
    if (draft.include_workspace_table && draft.workspace_table_name.trim()) {
      const t = draft.workspace_table_name.trim();
      if (!SAFE_SQL_IDENT_RE.test(t) || t.toLowerCase().startsWith("sqlite_")) {
        return "工作区业务表名必须为合法 SQL 标识符";
      }
    }
    if (draft.include_private_table && draft.private_table_name.trim()) {
      const t = draft.private_table_name.trim();
      if (!SAFE_SQL_IDENT_RE.test(t) || t.toLowerCase().startsWith("sqlite_")) {
        return "本机私有表名必须为合法 SQL 标识符";
      }
    }
    return "";
  };

  const syncPreview = () => {
    const curIcon = iconPresets.find((i) => i.id === draft.icon_preset) || iconPresets[0];
    previewSquircle.style.background = draft.icon_gradient;
    clearEl(previewSquircle, drawCustomSvg(curIcon.path, 24));
    const rawPid = draft.plugin_id.trim();
    const showPid = rawPid || "my_new_tool";
    previewTitleEl.textContent = draft.name.trim() || "我的新工具";
    previewMetaEl.textContent = canCreateInRepo
      ? `plugins/${showPid} · /api/modules/${showPid} · v${draft.version.trim() || "1.0.0"}`
      : `id: ${showPid} · /api/modules/${showPid} · v${draft.version.trim() || "1.0.0"}`;
    previewSummaryEl.textContent =
      draft.summary.trim() || "基于 Data.O.G 4.0 SDK 构建的独立可拼插应用";

    const errMsg = validateDraft();
    const repoConflictMsg =
      !errMsg && canCreateInRepo && rawPid && existingRepoIds.has(rawPid)
        ? `工作区 plugins/${rawPid} 已存在，请更换 plugin_id 或改用导出 ZIP`
        : "";
    const displayErr = errMsg || repoConflictMsg;

    if (displayErr && (draft.name.trim() || rawPid)) {
      validationEl.hidden = false;
      validationEl.textContent = displayErr;
    } else {
      validationEl.hidden = true;
      validationEl.textContent = "";
    }

    if (createWorkspaceBtn) {
      if (!submitting) {
        createWorkspaceBtn.textContent = `直接创建到 plugins/${rawPid || "<plugin_id>"}/ 工作区`;
      }
      createWorkspaceBtn.disabled = submitting || Boolean(errMsg) || Boolean(repoConflictMsg);
    }
    exportZipBtn.disabled = submitting || Boolean(errMsg);
  };

  const nameInput = el("input", {
    className: "mac-input",
    placeholder: "例如：数据质量检核",
    maxlength: "40",
    onInput: (e) => {
      draft.name = e.target.value;
      syncPreview();
    },
  });
  const pidInput = el("input", {
    className: "mac-input mono",
    placeholder: "例如：data_quality（小写字母+下划线）",
    maxlength: "48",
    onInput: (e) => {
      draft.plugin_id = e.target.value.toLowerCase();
      e.target.value = draft.plugin_id;
      syncPreview();
    },
  });
  const summaryInput = el("input", {
    className: "mac-input",
    placeholder: "一句话介绍工具定位（展示在 Dock 与插件列表）",
    maxlength: "120",
    onInput: (e) => {
      draft.summary = e.target.value;
      syncPreview();
    },
  });
  const versionInput = el("input", {
    className: "mac-input mono",
    value: draft.version,
    placeholder: "1.0.0",
    maxlength: "32",
    onInput: (e) => {
      draft.version = e.target.value;
      syncPreview();
    },
  });
  const authorInput = el("input", {
    className: "mac-input",
    value: draft.author,
    maxlength: "80",
    onInput: (e) => {
      draft.author = e.target.value;
    },
  });
  const orderInput = el("input", {
    className: "mac-input mono",
    type: "number",
    min: "1",
    max: "999",
    value: String(draft.order),
    onInput: (e) => {
      const n = Number.parseInt(e.target.value, 10);
      draft.order = Number.isFinite(n) && n >= 1 && n <= 999 ? n : 70;
    },
  });

  const swatchButtons = [];
  const swatchRow = el(
    "div",
    { className: "sdk-swatch-row" },
    gradientPresets.map((g) => {
      const btn = el("button", {
        type: "button",
        className: `sdk-swatch-btn ${draft.icon_gradient === g.value ? "is-active" : ""}`,
        style: { background: g.value },
        title: g.label,
        "aria-label": g.label,
        onClick: () => {
          draft.icon_gradient = g.value;
          swatchButtons.forEach((b, idx) =>
            b.classList.toggle("is-active", gradientPresets[idx].value === g.value)
          );
          syncPreview();
        },
      });
      swatchButtons.push(btn);
      return btn;
    })
  );

  const iconButtons = [];
  const iconRow = el(
    "div",
    { className: "sdk-icon-row" },
    iconPresets.map((ic) => {
      const btn = el(
        "button",
        {
          type: "button",
          className: `sdk-icon-btn ${draft.icon_preset === ic.id ? "is-active" : ""}`,
          title: ic.label,
          "aria-label": ic.label,
          onClick: () => {
            draft.icon_preset = ic.id;
            iconButtons.forEach((b, idx) =>
              b.classList.toggle("is-active", iconPresets[idx].id === ic.id)
            );
            syncPreview();
          },
        },
        drawCustomSvg(ic.path, 16)
      );
      iconButtons.push(btn);
      return btn;
    })
  );

  const wsTableInput = el("input", {
    className: "mac-input mono",
    placeholder: "留空默认 plg_<plugin_id>_notes",
    maxlength: "64",
    onInput: (e) => {
      draft.workspace_table_name = e.target.value;
      syncPreview();
    },
  });
  const privTableInput = el("input", {
    className: "mac-input mono",
    placeholder: "留空默认 plg_<plugin_id>_local_prefs",
    maxlength: "64",
    disabled: true,
    onInput: (e) => {
      draft.private_table_name = e.target.value;
      syncPreview();
    },
  });

  const wsTableChk = el("input", {
    type: "checkbox",
    checked: draft.include_workspace_table,
    onChange: (e) => {
      draft.include_workspace_table = Boolean(e.target.checked);
      wsTableInput.disabled = !draft.include_workspace_table;
      syncPreview();
    },
  });
  const privTableChk = el("input", {
    type: "checkbox",
    checked: draft.include_private_table,
    onChange: (e) => {
      draft.include_private_table = Boolean(e.target.checked);
      privTableInput.disabled = !draft.include_private_table;
      syncPreview();
    },
  });
  const resetOnSwitchChk = el("input", {
    type: "checkbox",
    checked: draft.reset_on_workspace_switch,
    onChange: (e) => {
      draft.reset_on_workspace_switch = Boolean(e.target.checked);
    },
  });

  const goalInput = el("textarea", {
    className: "mac-input",
    rows: "3",
    maxlength: "2000",
    placeholder: "选填：写下你想让这个新工具解决的业务问题，会自动写入 AGENTS.md 与 README.md 让 Antigravity 开箱理解目标。",
    onInput: (e) => {
      draft.goal_brief = e.target.value;
    },
  });

  if (createWorkspaceBtn) {
    createWorkspaceBtn.addEventListener("click", async () => {
      if (submitting) return;
      const errMsg = validateDraft();
      const rawPid = draft.plugin_id.trim();
      if (errMsg) {
        validationEl.hidden = false;
        validationEl.textContent = errMsg;
        return;
      }
      if (existingRepoIds.has(rawPid)) {
        validationEl.hidden = false;
        validationEl.textContent = `工作区 plugins/${rawPid} 已存在，请更换 plugin_id 或改用导出 ZIP`;
        return;
      }
      submitting = true;
      createWorkspaceBtn.disabled = true;
      exportZipBtn.disabled = true;
      createWorkspaceBtn.textContent = "正在创建工作区...";
      try {
        const res = await platformApi.createPluginSdkWorkspace(buildPayload());
        existingRepoIds.add(res.plugin_id || rawPid);
        Toast.success(`已在 ${res.workspace_rel_path || `plugins/${rawPid}`} 创建插件工作区`);
        renderCreateSuccessReceipt(res);
      } catch (err) {
        validationEl.hidden = false;
        validationEl.textContent = err?.message || "创建插件工作区失败";
        Toast.error(err?.message || "创建插件工作区失败");
      } finally {
        submitting = false;
        syncPreview();
      }
    });
  }

  exportZipBtn.addEventListener("click", async () => {
    if (submitting) return;
    const errMsg = validateDraft();
    if (errMsg) {
      validationEl.hidden = false;
      validationEl.textContent = errMsg;
      return;
    }
    submitting = true;
    exportZipBtn.disabled = true;
    if (createWorkspaceBtn) createWorkspaceBtn.disabled = true;
    const prevZipLabel = exportZipBtn.textContent;
    exportZipBtn.textContent = "正在生成开发包...";
    try {
      const payload = buildPayload();
      await platformApi.exportPluginSdkZip(
        payload,
        `DataOG-Plugin-Init-${payload.plugin_id}-v${payload.version}.zip`
      );
      Modal.close("exported");
      Toast.success(`已导出 ${payload.plugin_id} 开发初始化包，解压后即可用 Antigravity 打开开发`);
    } catch (err) {
      validationEl.hidden = false;
      validationEl.textContent = err?.message || "导出开发包失败";
      Toast.error(err?.message || "导出开发包失败");
    } finally {
      submitting = false;
      exportZipBtn.textContent = prevZipLabel;
      syncPreview();
    }
  });

  const body = el(
    "div",
    { className: "sdk-wizard-body" },
    el(
      "div",
      { className: "sdk-wizard-preview" },
      previewSquircle,
      el(
        "div",
        { style: { minWidth: "0", display: "grid", gap: "2px" } },
        previewTitleEl,
        previewMetaEl,
        previewSummaryEl
      ),
      badge(`ABI v${store.state.platformAbi || "4.0"}`, "info")
    ),
    el(
      "div",
      { className: "sdk-wizard-grid" },
      el("label", { className: "sdk-field" }, el("span", { className: "sdk-field-lbl", text: "工具中文名称 *" }), nameInput),
      el("label", { className: "sdk-field" }, el("span", { className: "sdk-field-lbl", text: "工具英文标识 (plugin_id) *" }), pidInput),
      el("label", { className: "sdk-field sdk-field-span2" }, el("span", { className: "sdk-field-lbl", text: "功能简介" }), summaryInput),
      el("label", { className: "sdk-field" }, el("span", { className: "sdk-field-lbl", text: "初始版本" }), versionInput),
      el("label", { className: "sdk-field" }, el("span", { className: "sdk-field-lbl", text: "作者署名" }), authorInput),
      el("label", { className: "sdk-field" }, el("span", { className: "sdk-field-lbl", text: "Dock 排序权重 (1-999)" }), orderInput),
      el(
        "label",
        { className: "sdk-field sdk-check-inline" },
        resetOnSwitchChk,
        el("span", { text: "切换共享工作区时自动重置本工具状态" })
      )
    ),
    el(
      "div",
      { className: "sdk-wizard-appear" },
      el("div", { className: "sdk-field" }, el("span", { className: "sdk-field-lbl", text: "Dock 图标背景渐变" }), swatchRow),
      el("div", { className: "sdk-field" }, el("span", { className: "sdk-field-lbl", text: "矢量图标" }), iconRow)
    ),
    el(
      "div",
      { className: "sdk-wizard-storage" },
      el(
        "div",
        { className: "sdk-storage-row" },
        el("label", { className: "sdk-check-inline" }, wsTableChk, el("span", { text: "预置团队工作区业务表 (随 .dataog.db 共享)" })),
        wsTableInput
      ),
      el(
        "div",
        { className: "sdk-storage-row" },
        el("label", { className: "sdk-check-inline" }, privTableChk, el("span", { text: "预置本机私有表 (仅存本机保险箱)" })),
        privTableInput
      )
    ),
    el("label", { className: "sdk-field" }, el("span", { className: "sdk-field-lbl", text: "给 Antigravity 的需求简述（选填）" }), goalInput),
    validationEl,
    el(
      "div",
      { className: "sdk-wizard-tip" },
      svgIcon("sparkles", 14),
      el("span", {
        text: canCreateInRepo
          ? "将直接生成到 plugins/<plugin_id>/（.dataog_sdk/ 已自动忽略入库），用 Antigravity 打开该子目录即可隔离开发。"
          : "下载 .zip 解压后，直接用 Antigravity 打开解压目录即可离线开发、校验与预览。",
      })
    )
  );

  syncPreview();
  Modal.open({
    title: canCreateInRepo ? "开发新工具 — 创建插件工作区" : "开发新工具 — 导出插件开发包",
    body,
    footer: createWorkspaceBtn ? [cancelBtn, exportZipBtn, createWorkspaceBtn] : [cancelBtn, exportZipBtn],
    width: "640px",
  });
}

export function openWikiManual() {
  const url = "/wiki/index.html";
  if (typeof window === "undefined" || typeof window.open !== "function") {
    return false;
  }
  const win = window.open(url, "dataog_wiki_portal", "noopener");
  if (!win) {
    Toast.info("浏览器拦截了新窗口，正在当前页打开功能演示手册...");
    try {
      window.location.assign(url);
    } catch (_e) {
      // 忽略测试环境 location 不可写
    }
    return false;
  }
  try {
    win.focus();
  } catch (_e) {
    // 忽略跨窗焦点限制
  }
  return true;
}

function _formatWikiSummaryLine(st) {
  if (!st?.installed) return "尚未安装本地离线手册";
  const parts = [];
  if (st.version) parts.push(`v${st.version}`);
  if (st.file_count) parts.push(`${st.file_count} 文件`);
  if (st.video_count || st.clip_count) {
    parts.push(`${st.video_count || 0} 串讲 / ${st.clip_count || 0} 微视频`);
  }
  if (st.total_mb) parts.push(`${st.total_mb} MB`);
  return parts.join(" · ") || "已安装";
}

export function openWikiPackageDialog({
  onInstalled = null,
  showNotInstalledHint = false,
} = {}) {
  const state = {
    status: store.state.wikiStatus ? { ...store.state.wikiStatus } : null,
    zipPath: "",
    busy: false,
    busyText: "",
    error: "",
    receipt: null,
  };

  const body = el("div", { className: "wiki-pkg-body" });
  const footerWrap = el("div", { className: "wiki-pkg-footer-row" });

  const appVer = String(store.state.version || "5.5.1");
  const expectedPkg = `DataOG-Wiki-Offline-v${appVer}.zip`;

  const renderReceipt = () => {
    const rec = state.receipt;
    const st = rec?.wiki || state.status || {};
    const effVer = st.version || appVer;
    const vidText =
      st.video_count || st.clip_count
        ? `${st.video_count || 0} / ${st.clip_count || 0}`
        : "已就绪";

    clearEl(
      body,
      el(
        "div",
        { className: "sdk-receipt-hero" },
        el("div", { className: "sdk-receipt-icon", "aria-hidden": "true" }, svgIcon("check", 22)),
        el("div", { className: "sdk-receipt-title", text: "离线手册已解压就绪" }),
        el("div", {
          className: "sdk-receipt-sub mono",
          text: `v${effVer} · ${st.target_label || "程序目录/wiki"} · 零重启生效`,
        })
      ),
      el(
        "div",
        { className: "wiki-pkg-kpi-grid" },
        el(
          "div",
          { className: "wiki-pkg-kpi" },
          el("div", { className: "wiki-pkg-kpi-lbl", text: "解压文件" }),
          el("div", { className: "wiki-pkg-kpi-val mono", text: String(st.file_count || rec?.extracted_files || 0) })
        ),
        el(
          "div",
          { className: "wiki-pkg-kpi" },
          el("div", { className: "wiki-pkg-kpi-lbl", text: "串讲 / 微视频" }),
          el("div", { className: "wiki-pkg-kpi-val mono", text: vidText })
        ),
        el(
          "div",
          { className: "wiki-pkg-kpi" },
          el("div", { className: "wiki-pkg-kpi-lbl", text: "占用体积" }),
          el("div", { className: "wiki-pkg-kpi-val mono", text: `${st.total_mb ?? rec?.extracted_mb ?? 0} MB` })
        )
      )
    );

    clearEl(
      footerWrap,
      el("button", {
        type: "button",
        className: "mac-btn",
        text: "关闭",
        onClick: () => Modal.close("ok"),
      }),
      el(
        "button",
        {
          type: "button",
          className: "mac-btn mac-btn-primary",
          autofocus: true,
          onClick: () => {
            Modal.close("open_wiki");
            openWikiManual();
          },
        },
        svgIcon("book", 14),
        el("span", { text: "立即打开手册" })
      )
    );
  };

  const runInstallPath = async () => {
    if (state.busy) return;
    const raw = String(state.zipPath || "").trim();
    if (!raw) {
      state.error = "请先输入或粘贴离线手册 .zip 压缩包的本地路径";
      renderForm();
      return;
    }
    state.busy = true;
    state.busyText = "正在校验并解压至程序目录…";
    state.error = "";
    Modal.setCloseLocked(true);
    renderForm();
    try {
      const res = await platformApi.installWikiFromPath(raw);
      if (res?.wiki) {
        state.status = res.wiki;
        store.updateWikiStatus(res.wiki);
      }
      state.receipt = res;
      Toast.success(res?.message || "离线手册已解压至程序目录");
      onInstalled?.(res);
      renderReceipt();
    } catch (err) {
      state.error = err?.message || "离线手册压缩包解压失败";
      renderForm();
    } finally {
      state.busy = false;
      state.busyText = "";
      Modal.setCloseLocked(false);
    }
  };

  const runUploadFile = async () => {
    if (state.busy) return;
    const file = await pickLocalFile(".zip");
    if (!file) return;
    state.busy = true;
    state.busyText = `正在导入 ${file.name} 并解压…`;
    state.error = "";
    Modal.setCloseLocked(true);
    renderForm();
    try {
      const res = await platformApi.uploadWikiPackage(file);
      if (res?.wiki) {
        state.status = res.wiki;
        store.updateWikiStatus(res.wiki);
      }
      state.receipt = res;
      Toast.success(res?.message || "离线手册已解压至程序目录");
      onInstalled?.(res);
      renderReceipt();
    } catch (err) {
      state.error = err?.message || "上传并解压离线手册失败";
      renderForm();
    } finally {
      state.busy = false;
      state.busyText = "";
      Modal.setCloseLocked(false);
    }
  };

  const renderForm = () => {
    if (state.receipt) {
      renderReceipt();
      return;
    }
    const st = state.status;
    const installed = Boolean(st?.installed);

    const pathInput = el("input", {
      type: "text",
      className: "mac-input mono wiki-pkg-path-input",
      placeholder: `例如 D:\\Downloads\\${expectedPkg}`,
      value: state.zipPath,
      disabled: state.busy,
      onInput: (e) => {
        state.zipPath = e.target.value;
        if (state.error) {
          state.error = "";
          errSlot.hidden = true;
          errSlot.textContent = "";
        }
      },
      onKeyDown: (e) => {
        if (e.key === "Enter" && !state.busy) {
          e.preventDefault();
          runInstallPath();
        }
      },
    });

    const errSlot = el("div", {
      className: "wiki-pkg-error",
      hidden: !state.error,
      text: state.error || "",
    });

    const statusBar = el(
      "div",
      { className: "wiki-pkg-status-bar" },
      statusDot(
        installed ? `已安装 · ${_formatWikiSummaryLine(st)}` : "未安装本地离线手册",
        installed ? "success" : "warn"
      ),
      badge(st?.target_label || "程序目录/wiki", "neutral")
    );

    const hintBanner = showNotInstalledHint && !installed
      ? el("div", {
          className: "wiki-pkg-hint",
          text: `未检测到本地 wiki/ 目录。指定 ${expectedPkg} 后将自动安全解压至程序目录，零重启打开。`,
        })
      : null;

    const inputCard = el(
      "div",
      { className: "wiki-pkg-card" },
      el(
        "div",
        { className: "wiki-pkg-card-head" },
        el("span", { className: "sdk-field-lbl", text: "本地 .zip 包路径" }),
        el(
          "button",
          {
            type: "button",
            className: "btn btn-xs",
            disabled: state.busy,
            onClick: () => runUploadFile(),
          },
          svgIcon("upload", 12),
          el("span", { text: "选择本地 .zip" })
        )
      ),
      pathInput,
      el("div", {
        className: "wiki-pkg-sub",
        text: "自动识别包内 wiki/ 目录并安全替换解压，支持直接粘贴带引号的 Windows 路径。",
      }),
      errSlot
    );

    clearEl(body, statusBar, hintBanner, inputCard);

    const leftAction = installed
      ? el(
          "button",
          {
            type: "button",
            className: "mac-btn",
            disabled: state.busy,
            style: { marginRight: "auto" },
            onClick: () => {
              Modal.close("open_wiki");
              openWikiManual();
            },
          },
          svgIcon("book", 13),
          el("span", { text: "打开手册" })
        )
      : showNotInstalledHint
      ? el("button", {
          type: "button",
          className: "mac-btn",
          disabled: state.busy,
          style: { marginRight: "auto" },
          text: "打开引导页",
          onClick: () => {
            Modal.close("open_guide");
            openWikiManual();
          },
        })
      : null;

    clearEl(
      footerWrap,
      leftAction,
      el("button", {
        type: "button",
        className: "mac-btn",
        disabled: state.busy,
        text: "取消",
        onClick: () => Modal.close("cancel"),
      }),
      el(
        "button",
        {
          type: "button",
          className: "mac-btn mac-btn-primary",
          disabled: state.busy,
          onClick: () => runInstallPath(),
        },
        el("span", { text: state.busy ? state.busyText || "正在解压…" : "解压至程序目录" })
      )
    );
  };

  renderForm();
  Modal.open({
    title: "离线功能演示手册 (Wiki)",
    body,
    footer: [footerWrap],
    width: "560px",
  });

  // 静默拉取最新状态，确保展示实时文件数与版本
  if (typeof platformApi?.getWikiStatus === "function") {
    platformApi
      .getWikiStatus()
      .then((res) => {
        if (res?.wiki && !state.receipt) {
          state.status = res.wiki;
          store.updateWikiStatus(res.wiki);
          renderForm();
        }
      })
      .catch(() => {
        // 静默忽略未激活或离线态查询失败
      });
  }
}

export class SystemMenuController {
  constructor({
    buttonEl,
    menuEl,
    isAuthorizedFn = () => true,
    onOpenActivityMonitor = null,
  } = {}) {
    this.buttonEl = buttonEl;
    this.menuEl = menuEl;
    this.isAuthorizedFn = isAuthorizedFn;
    this.onOpenActivityMonitor = onOpenActivityMonitor;
    this.isOpen = false;

    this._onDocPointerDown = (e) => {
      if (!this.isOpen) return;
      const t = e.target;
      if (this.buttonEl?.contains?.(t) || this.menuEl?.contains?.(t)) return;
      this.close();
    };
    this._onKeyDown = (e) => {
      if (e.key === "Escape" && this.isOpen) {
        this.close();
      }
    };

    this._renderMenuItems();
    this.buttonEl?.addEventListener("click", (e) => {
      e.stopPropagation();
      this.toggle();
    });
    document.addEventListener("pointerdown", this._onDocPointerDown);
    document.addEventListener("keydown", this._onKeyDown);
  }

  destroy() {
    document.removeEventListener("pointerdown", this._onDocPointerDown);
    document.removeEventListener("keydown", this._onKeyDown);
  }

  _makeItem({ label, hint = "", icon = "", requiresAuth = false, onSelect }) {
    return el(
      "button",
      {
        type: "button",
        role: "menuitem",
        className: "menubar-dropdown-item",
        onClick: () => {
          this.close();
          if (requiresAuth && !this.isAuthorizedFn()) {
            Toast.info("请先完成激活授权后使用该功能");
            return;
          }
          onSelect?.();
        },
      },
      el(
        "span",
        { className: "menubar-dropdown-left" },
        icon ? svgIcon(icon, 13) : null,
        el("span", { text: label })
      ),
      hint ? el("span", { className: "menubar-dropdown-hint", text: hint }) : null
    );
  }

  _renderMenuItems() {
    if (!this.menuEl) return;
    const pendingRestart = Boolean(
      store.state.pluginSummary?.restart_required ||
        store.state.updateSummary?.restart_required
    );
    const wikiMissing = store.state.wikiStatus?.installed === false;
    clearEl(
      this.menuEl,
      this._makeItem({
        label: "关于 Data.O.G",
        hint: "About",
        icon: "shield",
        requiresAuth: false,
        onSelect: () => openAboutDialog(),
      }),
      this._makeItem({
        label: "功能演示手册",
        hint: wikiMissing ? "未安装" : "Wiki",
        icon: "book",
        requiresAuth: false,
        onSelect: () => {
          if (this.isAuthorizedFn() && store.state.wikiStatus?.installed === false) {
            openWikiPackageDialog({ showNotInstalledHint: true });
          } else {
            openWikiManual();
          }
        },
      }),
      this._makeItem({
        label: "指定 Wiki 压缩包…",
        hint: "Wiki .zip",
        icon: "upload",
        requiresAuth: true,
        onSelect: () => openWikiPackageDialog(),
      }),
      this._makeItem({
        label: "开发新工具…",
        hint: "Plugin SDK",
        icon: "sparkles",
        requiresAuth: true,
        onSelect: () => openNewToolWizardDialog(),
      }),
      el("div", { className: "menubar-dropdown-sep", role: "separator" }),
      this._makeItem({
        label: "显示桌面",
        icon: "layers",
        requiresAuth: true,
        onSelect: () => store.showDesktop(),
      }),
      this._makeItem({
        label: "活动监视器",
        hint: "Activity",
        icon: "activity",
        requiresAuth: true,
        onSelect: () => {
          if (typeof this.onOpenActivityMonitor === "function") {
            this.onOpenActivityMonitor();
          } else if (typeof window !== "undefined" && typeof window.dispatchEvent === "function") {
            window.dispatchEvent(new CustomEvent("dataog:open-activity-monitor"));
          }
        },
      }),
      this._makeItem({
        label: "管理应用插件",
        icon: "plug",
        requiresAuth: true,
        onSelect: () => store.openApp("settings", { section: "plugins" }),
      }),
      el("div", { className: "menubar-dropdown-sep", role: "separator" }),
      this._makeItem({
        label: "重启后台服务",
        hint: pendingRestart ? "待生效" : "Restart",
        icon: "refresh",
        requiresAuth: true,
        onSelect: () => confirmAndRestartBackend({ reason: "system_menu" }),
      }),
      this._makeItem({
        label: "退出 Data.O.G",
        hint: "Quit",
        icon: "lock",
        requiresAuth: true,
        onSelect: () => confirmAndShutdownBackend({ reason: "system_menu_quit" }),
      })
    );
  }

  open() {
    if (!this.menuEl || !this.buttonEl) return;
    this._renderMenuItems();
    this.isOpen = true;
    this.menuEl.hidden = false;
    this.buttonEl.classList.add("is-open");
    this.buttonEl.setAttribute("aria-expanded", "true");
  }

  close() {
    if (!this.menuEl || !this.buttonEl) return;
    this.isOpen = false;
    this.menuEl.hidden = true;
    this.buttonEl.classList.remove("is-open");
    this.buttonEl.setAttribute("aria-expanded", "false");
  }

  toggle() {
    if (this.isOpen) {
      this.close();
    } else {
      this.open();
    }
  }
}
