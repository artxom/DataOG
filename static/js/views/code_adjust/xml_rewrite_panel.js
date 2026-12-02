/**
 * Data.O.G 「4. 贯标后代码调整」— XML 映射/脚本智能改写与结构体检面板 (XmlRewritePanel)
 *
 * 支持：
 * 1. 多方言覆盖：Amarsoft JBO 实体映射 XML（含内嵌 SQL）、MyBatis Mapper XML（<resultMap> + SQL 桥接）、通用 XML 兜底；
 * 2. 可选「库表元数据漂移比对」开关：直接比对工作区 meta_columns 缓存同步 DBA 线下贯标漂移；
 * 3. 保守无扰动类型策略 + 重复节点仅提示不删 + 6 道反幻觉/安全 XML 门禁 + 0ms 交互式补丁勾选重算。
 */

import { migratorApi } from "../../api/migrator_api.js";
import { badge, copyText, el } from "../../core/dom.js";
import { isAbortError } from "../../core/http.js";
import { Modal } from "../../ui/modal.js";
import { SqlCodeBox } from "../../ui/sql_code_box.js";
import { Toast } from "../../ui/toast.js";
import { createRiskBadge } from "../standard_migrator/changelog_panel.js";
import {
  applySelectedPatchesDetailed,
  computeLineDiffRows,
  decodeFileWithFallback,
  downloadTextFile,
  renderDiffViewer,
} from "./rewrite_utils.js";

const CONFIDENCE_META = {
  HIGH: { label: "高置信", tone: "success" },
  MEDIUM: { label: "中置信 · 待审", tone: "warn" },
  LOW: { label: "低置信 · 复核", tone: "danger" },
};

const PROFILE_LABELS = {
  auto: "自动识别 (Auto)",
  jbo: "Amarsoft JBO",
  mybatis: "MyBatis Mapper",
  generic_xml: "通用 XML",
};

const XML_PATCH_KIND_LABELS = {
  XML_ATTR_RENAME: "JBO 字段改名",
  XML_KEY_ATTR_SYNC: "主键/摘要列同步",
  XML_TYPE_SPEC_SYNC: "原子类型/长度同步",
  XML_LABEL_SYNC: "中文 label 同步",
  XML_META_TYPE_SYNC: "元数据漂移类型同步",
  XML_META_LABEL_SYNC: "元数据漂移注释同步",
  XML_META_PK_SYNC: "元数据主键修复/对齐",
  XML_JBO_SQL_RENAME: "JBO 内嵌 SQL 改名",
  XML_JBO_SQL_TYPE_REWRITE: "JBO 内嵌 SQL 类型改写",
  XML_MYBATIS_COLUMN_RENAME: "resultMap 列改名",
  XML_MYBATIS_JDBCTYPE_SYNC: "resultMap jdbcType 同步",
  XML_MYBATIS_SQL_RENAME: "MyBatis SQL 改名",
  XML_MYBATIS_SQL_TYPE_REWRITE: "MyBatis SQL 类型改写",
  XML_GENERIC_COLUMN_RENAME: "映射列改名",
  XML_ENCODING_FIX: "XML 编码声明修正",
  STALE_KEY_REPAIR: "AI 陈旧主键修复",
  EXPR_OR_EMBEDDED_SQL: "AI 表达式/内嵌 SQL 修复",
  TYPE_STYLE_ADAPT: "AI 特殊类型风格适配",
  AMBIGUOUS_TABLE_DISAMBIG: "AI 多 Schema 消歧",
  FUZZY_COL_RENAME: "AI 模糊/失踪列改名",
  GENERIC_XML_REWRITE: "AI 通用 XML 局部改写",
};

const XML_ADVISORY_CATEGORY_LABELS = {
  XML_STALE_KEY_ATTR: "陈旧孤儿 keyAttributes",
  XML_DUPLICATE_CLASS: "同文件重复 <class>（仅提示不删）",
  XML_DUPLICATE_ATTR: "同类内重复 <attribute>（仅提示不删）",
  XML_EXPR_ATTR_NAME: "表达式形态列名",
  XML_ATTR_FORMAT_ANOMALY: "属性格式瑕疵",
  XML_ENCODING_MISMATCH: "XML 声明编码风险",
  XML_JAVA_REF_NOTICE: "Java / 显示模板联动排查提醒",
  XML_AMBIGUOUS_TABLE: "多模式歧义表",
  XML_CONFLICTING_RENAME: "多数据源冲突改名拦截",
  XML_FUZZY_COL_MATCH: "去下划线模糊候选列",
  XML_TYPE_STYLE_AMBIGUOUS: "特殊类型映射风格待确认",
  XML_META_TYPE_DRIFT: "元数据漂移类型待确认",
  XML_META_PK_DRIFT: "元数据主键不一致",
  XML_META_COL_MISSING: "库表元数据失踪列",
  XML_META_MULTI_CONN_CONFLICT: "多数据源元数据缓存冲突",
  XML_EMBEDDED_SQL_REVIEW: "内嵌 SQL 跨标签复核",
  XML_MYBATIS_DYNAMIC_SQL: "MyBatis 动态片段复核",
  XML_GENERIC_REWRITE_CANDIDATE: "通用 XML 子树 AI 改写候选",
};

export class XmlRewritePanel {
  constructor(parentView) {
    this.view = parentView;
    this.analyzing = false;

    // XML 专属改写策略
    this.profile = "auto"; // auto | jbo | mybatis | generic_xml
    this.defaultSchema = "";
    this.rewriteTypes = true;
    this.rewriteComments = false;
    this.syncWithMetadata = false; // 用户确认的可选「库表元数据漂移比对」开关
    this.autoApplyMedium = false;
    this.fixEncodingDeclaration = false;
    this.llmAudit = false;

    // XML 文件工作集
    this.scripts = [
      {
        id: "xml_draft_1",
        filename: "jbo_mapping.xml",
        content: "",
      },
    ];
    this.activeScriptId = "xml_draft_1";

    // 分析结果与交互式补丁勾选状态
    this.result = null;
    this.selectedPatchesByFile = new Map(); // filename -> Set<patch_id>
    this.rightTab = "diff"; // diff | xml | patches | advisories

    // 隐藏文件选择器
    this.xmlFileInput = el("input", {
      type: "file",
      multiple: true,
      accept: ".xml,.jbo,.hbm,.mapper,.txt,application/xml,text/xml",
      style: { display: "none" },
      onChange: (e) => {
        this._handleXmlFilesSelected(e.target.files);
        e.target.value = "";
      },
    });
  }

  destroy() {
    this.xmlFileInput?.remove?.();
  }

  hasResult() {
    return Boolean(this.result?.files?.length);
  }

  _getShared() {
    if (typeof this.view.getSharedRewriteState === "function") {
      return this.view.getSharedRewriteState();
    }
    return {
      connectionFilter: "",
      checkpointFilter: "",
      externalJsonName: "",
      externalJsonText: "",
      mode: "deterministic",
      selectedModelValue: "",
      context: null,
    };
  }

  _getActiveScript() {
    let found = this.scripts.find((s) => s.id === this.activeScriptId);
    if (!found && this.scripts.length > 0) {
      found = this.scripts[0];
      this.activeScriptId = found.id;
    }
    return found || null;
  }

  _findResultFileForScript(script) {
    if (!script || !this.result?.files?.length) return null;
    return (
      this.result.files.find(
        (f) => f.original_filename === script.filename || f.filename === script.filename
      ) || null
    );
  }

  _getActiveResultFile() {
    const active = this._getActiveScript();
    if (!active || !this.result?.files?.length) return null;
    return this._findResultFileForScript(active);
  }

  _getSelectedPatchSet(fileRes) {
    if (!fileRes) return new Set();
    let set = this.selectedPatchesByFile.get(fileRes.filename);
    if (!set) {
      set = new Set((fileRes.patches || []).filter((p) => p.selected).map((p) => p.patch_id));
      this.selectedPatchesByFile.set(fileRes.filename, set);
    }
    return set;
  }

  _evaluateLiveWellFormed(liveXml, fileRes) {
    const health = fileRes?.health_summary || {};
    const backendHasFlag = typeof health.well_formed === "boolean";
    const backendResult = backendHasFlag
      ? { ok: health.well_formed, error: health.well_formed_error || "", source: "expat" }
      : null;

    // When output equals backend-analyzed XML (or running headless without DOMParser), trust authoritative expat result
    if (liveXml === fileRes?.rewritten_xml || typeof DOMParser === "undefined") {
      return backendResult;
    }

    const src = String(liveXml || "");
    const clean = src.replace(/^\uFEFF/, "");
    if (!clean.trim()) {
      return { ok: false, error: "XML 内容为空", source: "domparser" };
    }
    if (/<!\s*ENTITY\b/i.test(clean) || /<!\s*DOCTYPE\b(?:"[^"]*"|'[^']*'|[^>"'])*\[/i.test(clean)) {
      return { ok: false, error: "禁止包含 <!ENTITY 或 DTD 内部子集（XXE 安全防线）", source: "domparser" };
    }

    try {
      const parser = new DOMParser();
      const doc = parser.parseFromString(clean, "application/xml");
      const errNode = doc.getElementsByTagName("parsererror")?.[0];
      if (!errNode) {
        return { ok: true, error: "", source: "domparser" };
      }

      // Strict multi-element fragment fallback (only when NO <?xml / <!DOCTYPE prolog)
      if (!/^\s*(?:<\?xml\b|<!\s*DOCTYPE\b)/i.test(clean)) {
        const fragDoc = parser.parseFromString(`<__dataog_frag__>${clean}</__dataog_frag__>`, "application/xml");
        const fragErr = fragDoc.getElementsByTagName("parsererror")?.[0];
        if (!fragErr && fragDoc.documentElement) {
          let elemCount = 0;
          let hasStrayText = false;
          for (const node of Array.from(fragDoc.documentElement.childNodes || [])) {
            if (node.nodeType === 1) {
              elemCount += 1;
            } else if ((node.nodeType === 3 || node.nodeType === 4) && String(node.nodeValue || "").trim()) {
              hasStrayText = true;
              break;
            }
          }
          if (!hasStrayText && elemCount >= 1) {
            return { ok: true, error: "", source: "domparser" };
          }
          if (hasStrayText) {
            return { ok: false, error: "多节点片段顶层存在非 XML 杂散文本", source: "domparser" };
          }
        }
      }
      const errMsg = String(errNode.textContent || "").trim().slice(0, 180) || "XML 语法解析失败";
      return { ok: false, error: errMsg, source: "domparser" };
    } catch (_e) {
      return backendResult;
    }
  }

  _computeLiveOutput(fileRes) {
    if (!fileRes) {
      return {
        rewrittenXml: "",
        diff: { rows: [], unifiedText: "", changedLines: 0 },
        appliedCount: 0,
        skippedPhase2Ids: new Set(),
        changed: false,
      };
    }
    const sel = this._getSelectedPatchSet(fileRes);
    const detailed = applySelectedPatchesDetailed(fileRes.original_xml, fileRes.patches, sel);
    const diff = computeLineDiffRows(fileRes.original_xml, detailed.text, 2);
    return {
      rewrittenXml: detailed.text,
      diff,
      appliedCount: detailed.appliedIds.size,
      skippedPhase2Ids: detailed.skippedPhase2Ids,
      changed: detailed.text !== fileRes.original_xml,
    };
  }

  async _handleXmlFilesSelected(fileList) {
    const files = Array.from(fileList || []);
    if (!files.length) return;
    if (files.length > 50) {
      Toast.warn("单次最多载入 50 个 XML 文件");
      return;
    }
    const loaded = [];
    for (const f of files) {
      try {
        const text = await decodeFileWithFallback(f);
        loaded.push({
          id: `xml_file_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`,
          filename: f.name || "mapping.xml",
          content: text,
        });
      } catch (_e) {
        Toast.warn(`读取文件 ${f.name} 失败`);
      }
    }
    if (!loaded.length) return;
    let firstTargetId = loaded[0].id;
    if (
      this.scripts.length === 1 &&
      !this.scripts[0].content.trim() &&
      this.scripts[0].id.startsWith("xml_draft_")
    ) {
      this.scripts = loaded;
      firstTargetId = loaded[0].id;
    } else {
      firstTargetId = "";
      for (const item of loaded) {
        const lowerName = item.filename.toLowerCase();
        const idx = this.scripts.findIndex((s) => s.filename.toLowerCase() === lowerName);
        if (idx >= 0) {
          this.scripts[idx].content = item.content;
          if (!firstTargetId) firstTargetId = this.scripts[idx].id;
        } else {
          this.scripts.push(item);
          if (!firstTargetId) firstTargetId = item.id;
        }
      }
    }
    this.activeScriptId = firstTargetId || this.scripts[0]?.id || "";
    this.result = null;
    this.selectedPatchesByFile.clear();
    Toast.success(`已载入 ${loaded.length} 份 XML 文件`);
    this.view.render();
    this.view.onStateUpdate?.();
  }

  _loadSampleJboXmlFromMappings() {
    const mappings =
      typeof this.view.getActiveMappingsList === "function"
        ? this.view.getActiveMappingsList()
        : [];
    if (!mappings.length) {
      Toast.info("当前尚无生效变更记录，请先执行贯标、导入 JSON 底座或开启「库表元数据漂移比对」");
      return;
    }
    const first = mappings[0];
    const tblMappings = mappings.filter(
      (m) =>
        String(m.schema_name || "").toLowerCase() === String(first.schema_name || "").toLowerCase() &&
        String(m.table_name || "").toLowerCase() === String(first.table_name || "").toLowerCase()
    );
    const escXmlAttr = (v) =>
      String(v ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
    const tblUpper = String(first.table_name || "T_DEMO").toUpperCase();
    const tblLower = tblUpper.toLowerCase();
    const firstKey = String(tblMappings[0]?.original_col_name || "ID").toUpperCase();
    const attrLines = tblMappings.slice(0, 8).map((m) => {
      const colName = String(m.original_col_name || "").toUpperCase();
      const label = escXmlAttr(m.original_col_comment || m.current_col_comment || colName);
      return `                <attribute name="${escXmlAttr(colName)}" label="${label}" type="STRING" length="32"/>`;
    });

    const sample = [
      `<?xml version="1.0" encoding="UTF-8"?>`,
      `<jbo>`,
      `    <package name="jbo.demo">`,
      `        <class name="${escXmlAttr(tblUpper)}" label="示例实体 ${escXmlAttr(tblUpper)}" keyAttributes="${escXmlAttr(firstKey)}" briefAttributes="">`,
      `            <manager>`,
      `                <managerProperties>`,
      `                    <property name="table" value="${escXmlAttr(tblLower)}"/>`,
      `                    <property name="createKey" value="true"/>`,
      `                </managerProperties>`,
      `            </manager>`,
      `            <attributes>`,
      ...attrLines,
      `            </attributes>`,
      `        </class>`,
      `    </package>`,
      `</jbo>`,
    ].join("\n");

    const active = this._getActiveScript();
    if (active) {
      active.content = sample;
      this.result = null;
      this.selectedPatchesByFile.clear();
      this.view.render();
      Toast.info("已根据当前工作区变更记录生成 JBO XML 示例，可直接点击「开始分析与改写」");
    }
  }

  _parseSelectedModel(val) {
    const s = String(val || "");
    if (!s.includes("::")) return { provider_id: "", model: "" };
    const idx = s.indexOf("::");
    return { provider_id: s.slice(0, idx), model: s.slice(idx + 2) };
  }

  async runAnalyze() {
    if (this.analyzing) return;
    const nonEmpty = this.scripts.filter((s) => String(s.content || "").trim().length > 0);
    if (!nonEmpty.length) {
      Toast.warn("请先在左侧粘贴 XML 内容或上传 .xml 文件");
      return;
    }

    const shared = this._getShared();
    const { provider_id, model } = this._parseSelectedModel(shared.selectedModelValue);
    if (shared.mode === "hybrid" && !shared.context?.has_ready_llm) {
      Toast.info("当前未配置可用大模型，将自动以纯确定性规则引擎执行");
    }

    this.analyzing = true;
    this.view.onStateUpdate?.();
    try {
      const cpId = shared.checkpointFilter ? Number(shared.checkpointFilter) : null;
      const payload = {
        scripts: nonEmpty.map((s) => ({ filename: s.filename, content: s.content })),
        connection_id: shared.connectionFilter,
        since_checkpoint_id: cpId,
        external_changelog_json: shared.externalJsonText || "",
        profile: this.profile,
        default_schema: this.defaultSchema.trim(),
        rewrite_types: this.rewriteTypes,
        rewrite_comments: this.rewriteComments,
        sync_with_metadata: this.syncWithMetadata,
        auto_apply_medium: this.autoApplyMedium,
        fix_encoding_declaration: this.fixEncodingDeclaration,
        mode: shared.mode,
        provider_id,
        model,
        llm_audit: this.llmAudit,
      };
      const res = await this.view._runTracked(
        shared.mode === "hybrid" ? "XML 映射混合智能改写" : "XML 映射确定性改写与体检",
        ({ taskId, signal }) => migratorApi.analyzeXmlRewrite(payload, { taskId, signal })
      );
      if (this.view._destroyed) return;
      this.result = res;
      this.selectedPatchesByFile.clear();
      for (const f of res.files || []) {
        const initSet = new Set(
          (f.patches || []).filter((p) => p.selected).map((p) => p.patch_id)
        );
        this.selectedPatchesByFile.set(f.filename, initSet);
      }
      if (
        res.aggregate?.deterministic_patches === 0 &&
        res.aggregate?.llm_patches === 0 &&
        res.aggregate?.advisory_count > 0
      ) {
        this.rightTab = "advisories";
      } else {
        this.rightTab = "diff";
      }
      Toast.success(res.message || "XML 分析改写完成");
      this.view.render();
      this.view.onStateUpdate?.();
    } catch (err) {
      if (isAbortError(err)) return;
      Toast.error(err.message);
    } finally {
      this.analyzing = false;
      this.view.onStateUpdate?.();
    }
  }

  async exportZipBundle() {
    const files = this.result?.files || [];
    if (!files.length) {
      Toast.warn("请先执行分析改写后再导出结果包");
      return;
    }
    const exportPayload = files.map((f) => {
      const live = this._computeLiveOutput(f);
      return {
        filename: f.filename,
        rewritten_xml: live.rewrittenXml,
        unified_diff: live.diff.unifiedText,
        profile: f.profile || "jbo",
        changed: live.changed,
        applied_patch_count: live.appliedCount,
        advisory_count: (f.advisories || []).length,
      };
    });
    try {
      const fname = await this.view._runTracked(
        "打包导出改写 XML 与审计报告 (.zip)",
        ({ taskId, signal }) => migratorApi.exportXmlRewriteZip(exportPayload, { taskId, signal }),
        { exclusive: false }
      );
      if (!this.view._destroyed) {
        Toast.success(`已导出：${fname}`);
      }
    } catch (err) {
      if (isAbortError(err)) return;
      Toast.error(err.message);
    }
  }

  openOptionsModal() {
    const shared = this._getShared();
    const metaTableCount = Number(shared.context?.summary?.metadata_cached_tables || 0);

    const profileSelect = el(
      "select",
      { className: "mac-input" },
      [
        { value: "auto", label: "自动识别 (Auto：JBO / MyBatis / 通用 XML)" },
        { value: "jbo", label: "Amarsoft JBO 实体映射 XML（含内嵌 SQL）" },
        { value: "mybatis", label: "MyBatis Mapper XML（<resultMap> + SQL 桥接）" },
        { value: "generic_xml", label: "通用 XML 配置（子树定位 + AI 手术刀兜底）" },
      ].map((opt) => {
        const o = el("option", { value: opt.value, text: opt.label });
        if (opt.value === this.profile) o.selected = true;
        return o;
      })
    );

    const schemaInput = el("input", {
      className: "mac-input",
      placeholder: "例如：dwd（XML 表名省略 Schema 前缀时的默认归属）",
      value: this.defaultSchema,
    });

    const typeCb = el("input", { type: "checkbox", checked: this.rewriteTypes });
    const metaCb = el("input", { type: "checkbox", checked: this.syncWithMetadata });
    const cmtCb = el("input", { type: "checkbox", checked: this.rewriteComments });
    const encCb = el("input", { type: "checkbox", checked: this.fixEncodingDeclaration });
    const medCb = el("input", { type: "checkbox", checked: this.autoApplyMedium });
    const auditCb = el("input", { type: "checkbox", checked: this.llmAudit });

    const body = el(
      "div",
      { className: "form-grid" },
      el(
        "div",
        { className: "form-field span-2" },
        el("label", { className: "form-label", text: "XML 方言 Profile" }),
        profileSelect
      ),
      el(
        "div",
        { className: "form-field span-2" },
        el("label", { className: "form-label", text: "默认 Schema（当 XML 表名未带 Schema 前缀时优先匹配）" }),
        schemaInput
      ),
      el(
        "div",
        { className: "form-field span-2", style: { display: "flex", flexDirection: "column", gap: "8px", marginTop: "4px" } },
        el(
          "label",
          { style: { display: "inline-flex", alignItems: "center", gap: "7px", fontSize: "12px", cursor: "pointer" } },
          typeCb,
          el("span", {
            text: "同步类型 / 长度 / 小数位（保守无扰动风格：DECIMAL 仅 S>0 或已有 scale 才输出，DATE 保留原长度风格）",
          })
        ),
        el(
          "label",
          { style: { display: "inline-flex", alignItems: "center", gap: "7px", fontSize: "12px", cursor: "pointer" } },
          metaCb,
          el("span", {
            text: `开启「库表元数据漂移比对」：直接比对工作区 meta_columns 缓存（当前 ${metaTableCount} 张缓存表）自动发现并同步 DBA 线下贯标的类型/长度/主键漂移`,
          })
        ),
        el(
          "label",
          { style: { display: "inline-flex", alignItems: "center", gap: "7px", fontSize: "12px", cursor: "pointer" } },
          cmtCb,
          el("span", { text: "同步更新 JBO <attribute label=\"...\"/> 中文注释（自动 XML 实体转义）" })
        ),
        el(
          "label",
          { style: { display: "inline-flex", alignItems: "center", gap: "7px", fontSize: "12px", cursor: "pointer" } },
          encCb,
          el("span", { text: "检测到非 UTF-8 声明（如 encoding=\"GBK\"）时自动生成改为 UTF-8 的补丁" })
        ),
        el(
          "label",
          { style: { display: "inline-flex", alignItems: "center", gap: "7px", fontSize: "12px", cursor: "pointer" } },
          medCb,
          el("span", { text: "默认勾选「中置信」补丁（如去下划线模糊候选列、非陈旧主键对齐）" })
        ),
        el(
          "label",
          { style: { display: "inline-flex", alignItems: "center", gap: "7px", fontSize: "12px", cursor: "pointer" } },
          auditCb,
          el("span", { text: "混合模式下即使无热点预警也对改动 <class> 执行一次 AI 复核" })
        )
      )
    );

    Modal.open({
      title: "XML 映射/脚本改写策略设置",
      body,
      footer: [
        el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close() }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: "保存策略",
          onClick: () => {
            this.profile = profileSelect.value;
            this.defaultSchema = schemaInput.value.trim();
            this.rewriteTypes = Boolean(typeCb.checked);
            this.syncWithMetadata = Boolean(metaCb.checked);
            this.rewriteComments = Boolean(cmtCb.checked);
            this.fixEncodingDeclaration = Boolean(encCb.checked);
            this.autoApplyMedium = Boolean(medCb.checked);
            this.llmAudit = Boolean(auditCb.checked);
            Modal.close("saved");
            Toast.success("XML 改写策略已更新");
            this.view.render();
          },
        }),
      ],
    });
  }

  renderBody() {
    const leftPane = this._renderLeftInputPane();
    const rightPane = this._renderRightResultPane();
    return el(
      "div",
      { className: "sql-rewrite-split" },
      this.xmlFileInput,
      leftPane,
      rightPane
    );
  }

  _renderLeftInputPane() {
    const active = this._getActiveScript();
    const shared = this._getShared();
    const metaTableCount = Number(shared.context?.summary?.metadata_cached_tables || 0);

    const profileQuickSelect = el(
      "select",
      {
        className: "mac-input mac-input-sm",
        "aria-label": "XML 方言 Profile",
        style: { maxWidth: "145px" },
        onChange: (e) => {
          this.profile = e.target.value;
          this.view.render();
        },
      },
      Object.entries(PROFILE_LABELS).map(([val, lbl]) => {
        const o = el("option", { value: val, text: lbl });
        if (val === this.profile) o.selected = true;
        return o;
      })
    );

    const metaDriftToggle = el(
      "label",
      {
        className: `xml-meta-toggle ${this.syncWithMetadata ? "is-active" : ""}`.trim(),
        title: `开启后将额外比对工作区 ${metaTableCount} 张已缓存表的列类型、长度与主键，自动发现 DBA 线下贯标漂移`,
      },
      el("input", {
        type: "checkbox",
        checked: this.syncWithMetadata,
        onChange: (e) => {
          this.syncWithMetadata = Boolean(e.target.checked);
          this.view.render();
        },
      }),
      el("span", { text: `元数据漂移比对${metaTableCount > 0 ? ` (${metaTableCount}表)` : ""}` })
    );

    const fileTabs = el(
      "div",
      { className: "sql-rewrite-file-tabs" },
      this.scripts.map((s) => {
        const fRes = this._findResultFileForScript(s);
        const isActive = active && s.id === active.id;
        const patchCnt = fRes ? (fRes.patches || []).length : 0;
        const advCnt = fRes ? (fRes.advisories || []).length : 0;
        return el(
          "div",
          {
            className: `sql-rewrite-file-tab ${isActive ? "is-active" : ""}`.trim(),
            onClick: () => {
              this.activeScriptId = s.id;
              this.view.render();
            },
          },
          el("span", { className: "mono sql-rewrite-file-name", title: s.filename, text: s.filename }),
          patchCnt > 0 ? badge(`+${patchCnt}`, "success") : null,
          advCnt > 0 ? badge(`!${advCnt}`, "warn") : null,
          this.scripts.length > 1
            ? el("button", {
                type: "button",
                className: "sql-rewrite-file-close",
                title: "移除该 XML 文件",
                text: "×",
                onClick: (e) => {
                  e.stopPropagation();
                  const removedRes = this._findResultFileForScript(s);
                  this.scripts = this.scripts.filter((x) => x.id !== s.id);
                  if (removedRes && this.result?.files) {
                    this.selectedPatchesByFile.delete(removedRes.filename);
                    this.result.files = this.result.files.filter((f) => f !== removedRes);
                    if (!this.result.files.length) this.result = null;
                  }
                  if (this.activeScriptId === s.id) {
                    this.activeScriptId = this.scripts[0]?.id || "";
                  }
                  this.view.render();
                  this.view.onStateUpdate?.();
                },
              })
            : null
        );
      }),
      el("button", {
        type: "button",
        className: "btn btn-xs btn-ghost",
        title: "新建一个空白 XML 标签页",
        text: "+ 新建 XML",
        onClick: () => {
          const existing = new Set(this.scripts.map((x) => x.filename.toLowerCase()));
          let nextNum = this.scripts.length + 1;
          while (existing.has(`mapping_${nextNum}.xml`)) nextNum += 1;
          const id = `xml_draft_${Date.now()}_${nextNum}`;
          this.scripts.push({ id, filename: `mapping_${nextNum}.xml`, content: "" });
          this.activeScriptId = id;
          this.view.render();
        },
      })
    );

    const lineCount = active && active.content ? active.content.split(/\r?\n/).length : 0;
    const activeRes = this._findResultFileForScript(active);
    const isStale = Boolean(active && activeRes && active.content !== activeRes.original_xml);
    const lineCountBadge = badge(`${lineCount} 行`, "neutral");
    const staleBadge = badge("已修改 · 请重新分析", "warn");
    staleBadge.hidden = !isStale;

    const textarea = el("textarea", {
      className: "sql-rewrite-editor mono",
      spellcheck: "false",
      autocomplete: "off",
      placeholder:
        "粘贴 Amarsoft JBO XML（支持整文件或单个 <class> 片段）、MyBatis Mapper XML 或通用 XML，或拖拽多个 .xml 文件到此处...\n\n" +
        "• 100% 保留原始 CRLF 换行、多行折行、Tab、注释与自闭合风格\n" +
        "• 自动同步字段改名、keyAttributes 主键、保守无扰动类型/长度、内嵌 SQL 桥接与结构体检\n" +
        "• 勾选「元数据漂移比对」可直接比对工作区库表缓存发现 DBA 线下贯标差异",
      value: active ? active.content : "",
      onInput: (e) => {
        if (active) {
          active.content = e.target.value;
          const cnt = active.content ? active.content.split(/\r?\n/).length : 0;
          lineCountBadge.textContent = `${cnt} 行`;
          if (activeRes) {
            staleBadge.hidden = active.content === activeRes.original_xml;
          }
        }
      },
    });

    const leftCard = el(
      "div",
      {
        className: "sql-rewrite-pane sql-rewrite-left",
        onDragover: (e) => {
          e.preventDefault();
          leftCard.classList.add("is-dragover");
        },
        onDragleave: () => leftCard.classList.remove("is-dragover"),
        onDrop: (e) => {
          e.preventDefault();
          leftCard.classList.remove("is-dragover");
          if (e.dataTransfer?.files?.length) {
            this._handleXmlFilesSelected(e.dataTransfer.files);
          }
        },
      },
      el(
        "div",
        { className: "sql-rewrite-pane-head" },
        el(
          "div",
          { style: { display: "flex", alignItems: "center", gap: "6px", flexWrap: "wrap" } },
          el("span", { style: { fontWeight: "600", fontSize: "12px" }, text: "原始 XML" }),
          lineCountBadge,
          staleBadge
        ),
        el(
          "div",
          { style: { display: "inline-flex", alignItems: "center", gap: "5px" } },
          el("button", {
            type: "button",
            className: "btn btn-xs btn-ghost",
            text: "生成示例",
            title: "根据当前工作区变更日志生成 JBO XML 示例",
            onClick: () => this._loadSampleJboXmlFromMappings(),
          }),
          el("button", {
            type: "button",
            className: "btn btn-xs",
            text: "上传 XML",
            onClick: () => this.xmlFileInput.click(),
          }),
          el("button", {
            type: "button",
            className: "btn btn-xs btn-ghost",
            text: "清空",
            onClick: () => {
              if (active) {
                active.content = "";
                this.result = null;
                this.selectedPatchesByFile.clear();
                this.view.render();
                this.view.onStateUpdate?.();
              }
            },
          })
        )
      ),
      el(
        "div",
        { className: "xml-profile-bar" },
        profileQuickSelect,
        metaDriftToggle
      ),
      fileTabs,
      textarea
    );

    return leftCard;
  }

  _renderRightResultPane() {
    const fileRes = this._getActiveResultFile();
    const shared = this._getShared();
    if (!fileRes) {
      return el(
        "div",
        { className: "sql-rewrite-pane sql-rewrite-right" },
        el(
          "div",
          { className: "sql-rewrite-empty" },
          el("div", {
            style: { fontWeight: "600", fontSize: "13.5px", color: "var(--os-text)" },
            text: "基于变更台账与元数据缓存的 XML 智能改写与结构体检",
          }),
          el("div", {
            style: { fontSize: "12px", color: "var(--os-muted)", maxWidth: "480px", lineHeight: "1.6", textAlign: "center" },
            text: "支持 Amarsoft JBO（含内嵌 SQL）、MyBatis Mapper（<resultMap> + SQL 桥接）与通用 XML。精确 Span 引擎 100% 保留原始 CRLF、注释与缩进，并自动检出陈旧孤儿 keyAttributes、重复节点、编码风险与元数据漂移；复杂语义热点按 <class> 级分批交由 AI 手术刀与 6 道门禁核验。",
          }),
          el(
            "div",
            { style: { display: "flex", gap: "8px", marginTop: "6px" } },
            el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm",
              text: "查看生效变更映射",
              onClick: () => this.view.openMappingsModal?.(),
            }),
            el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm mac-btn-primary",
              text: "开始分析与改写",
              onClick: () => this.runAnalyze(),
            })
          )
        )
      );
    }

    const live = this._computeLiveOutput(fileRes);
    const patches = fileRes.patches || [];
    const advisories = fileRes.advisories || [];
    const detCount = patches.filter((p) => p.source === "DETERMINISTIC").length;
    const llmCount = patches.filter((p) => p.source === "LLM").length;
    const llmMeta = fileRes.llm_meta || {};
    const health = fileRes.health_summary || {};
    const profLabel = PROFILE_LABELS[fileRes.profile] || fileRes.profile || "XML";
    let wellFormedBadge = null;
    const wfState = this._evaluateLiveWellFormed(live.rewrittenXml, fileRes);
    if (wfState && typeof wfState.ok === "boolean") {
      wellFormedBadge = badge(
        wfState.ok ? "XML 良构 ✓" : "XML 语法异常",
        wfState.ok ? "success" : "danger"
      );
      wellFormedBadge.title = wfState.ok
        ? wfState.source === "domparser"
          ? "当前勾选组合已通过实时 XML 良构校验（含防 XXE/内部 DTD 与片段杂散文本检查）"
          : "已通过标准 expat 安全 XML 良构校验（含防 XXE/内部 DTD 检查）"
        : `XML 良构校验未通过：${wfState.error || "存在未闭合标签、非法属性或禁用 DTD/ENTITY 声明"}`;
    }

    const summaryBar = el(
      "div",
      { className: "sql-rewrite-pane-head" },
      el(
        "div",
        { style: { display: "flex", alignItems: "center", gap: "6px", flexWrap: "wrap" } },
        badge(profLabel, "info"),
        wellFormedBadge,
        badge(`已采纳 ${live.appliedCount}/${patches.length} 处`, live.appliedCount > 0 ? "success" : "neutral"),
        detCount > 0 ? badge(`规则命中 ${detCount}`, "info") : null,
        llmCount > 0 ? badge(`AI 建议 ${llmCount}`, "warn") : null,
        advisories.length > 0 ? badge(`体检/预警 ${advisories.length}`, "danger") : null,
        health.stale_key_count > 0 ? badge(`陈旧主键 ${health.stale_key_count}`, "danger") : null,
        (health.duplicate_class_count || 0) + (health.duplicate_attr_count || 0) > 0
          ? badge(`重复定义 ${(health.duplicate_class_count || 0) + (health.duplicate_attr_count || 0)}`, "warn")
          : null,
        health.metadata_drift_count > 0 ? badge(`元数据漂移 ${health.metadata_drift_count}`, "info") : null,
        llmMeta.used
          ? badge(
              `${llmMeta.model} · ${llmMeta.batches_sent || 1}批/${llmMeta.hunks_sent}块 · ${llmMeta.total_tokens || 0} tok`,
              "neutral"
            )
          : null
      ),
      el(
        "div",
        { style: { display: "inline-flex", alignItems: "center", gap: "5px" } },
        el("button", {
          type: "button",
          className: "btn btn-xs",
          text: "复制 XML",
          onClick: async () => {
            const ok = await copyText(live.rewrittenXml);
            if (ok) Toast.success("已复制最终改写 XML");
            else Toast.warn("复制失败，请切换至「最终改写 XML」手动复制");
          },
        }),
        el("button", {
          type: "button",
          className: "btn btn-xs",
          text: "下载 .xml",
          onClick: () => {
            const stem = fileRes.filename.replace(/\.xml$/i, "");
            downloadTextFile(`${stem}_rewritten.xml`, live.rewrittenXml, "application/xml;charset=utf-8");
            Toast.success(`已下载 ${stem}_rewritten.xml`);
          },
        })
      )
    );

    const tabsBar = el(
      "div",
      { className: "sql-rewrite-result-tabs" },
      [
        { id: "diff", label: `交互式 Diff (${live.diff.changedLines})` },
        { id: "xml", label: "最终改写 XML" },
        { id: "patches", label: `逐条审校 (${patches.length})` },
        { id: "advisories", label: `结构体检与风险预警 (${advisories.length})` },
      ].map((t) =>
        el("button", {
          type: "button",
          className: `filter-pill ${this.rightTab === t.id ? "is-active" : ""}`.trim(),
          text: t.label,
          onClick: () => {
            this.rightTab = t.id;
            this.view.render();
          },
        })
      )
    );

    const llmBanner =
      llmMeta.skipped_reason && shared.mode === "hybrid"
        ? el("div", { className: "sql-rewrite-llm-banner", text: `AI 增强状态：${llmMeta.skipped_reason}` })
        : llmMeta.used && llmMeta.rejected_patches > 0
        ? el("div", {
            className: "sql-rewrite-llm-banner",
            text: `6 道反幻觉/安全 XML 门禁已单条拦截 ${llmMeta.rejected_patches} 条不合规范的 AI 候选补丁（${(llmMeta.rejected_reasons || []).slice(0, 2).join("；")}）`,
          })
        : null;

    let bodyNode = null;
    if (this.rightTab === "diff") {
      bodyNode = renderDiffViewer(
        live,
        "当前采纳的改写结果与原始 XML 完全一致（无差异行）；若存在待审中置信、AI 建议或结构体检项，可切至「逐条审校」或「结构体检与风险预警」查看。"
      );
    } else if (this.rightTab === "xml") {
      const xmlBox = new SqlCodeBox({
        title: `${fileRes.filename}（已采纳 ${live.appliedCount} 处改写）`,
        value: live.rewrittenXml,
        readOnly: true,
        minHeight: "340px",
        filename: `${fileRes.filename.replace(/\.xml$/i, "")}_rewritten.xml`,
        downloadLabel: ".xml",
        mimeType: "application/xml;charset=utf-8",
      });
      bodyNode = el("div", { className: "sql-rewrite-body-pad" }, xmlBox.root);
    } else if (this.rightTab === "patches") {
      bodyNode = this._renderPatchesReviewView(fileRes, live);
    } else {
      bodyNode = this._renderAdvisoriesView(fileRes);
    }

    return el(
      "div",
      { className: "sql-rewrite-pane sql-rewrite-right" },
      summaryBar,
      tabsBar,
      llmBanner,
      el("div", { className: "sql-rewrite-result-body" }, bodyNode)
    );
  }

  _renderPatchesReviewView(fileRes, live = null) {
    const patches = fileRes.patches || [];
    if (!patches.length) {
      return el("div", {
        className: "grid-empty",
        style: { padding: "36px 20px" },
        text: "当前 XML 未命中需要自动改写的节点；可切至「结构体检与风险预警」查看潜在陈旧主键/重复定义，或开启「元数据漂移比对」。",
      });
    }
    const sel = this._getSelectedPatchSet(fileRes);
    const skippedP2 = live?.skippedPhase2Ids || new Set();
    const llmPatches = patches.filter((p) => p.source === "LLM");

    const bulkBar = el(
      "div",
      { className: "sql-rewrite-bulk-bar" },
      el("button", {
        type: "button",
        className: "btn btn-xs",
        text: "仅选确定性高置信",
        onClick: () => {
          sel.clear();
          for (const p of patches) {
            if (p.source === "DETERMINISTIC" && p.confidence === "HIGH") sel.add(p.patch_id);
          }
          this.view.render();
        },
      }),
      llmPatches.length > 0
        ? el("button", {
            type: "button",
            className: "btn btn-xs",
            text: `采纳全部 AI 建议 (+${llmPatches.length})`,
            onClick: () => {
              for (const p of llmPatches) sel.add(p.patch_id);
              this.view.render();
            },
          })
        : null,
      el("button", {
        type: "button",
        className: "btn btn-xs btn-ghost",
        text: "全选",
        onClick: () => {
          for (const p of patches) sel.add(p.patch_id);
          this.view.render();
        },
      }),
      el("button", {
        type: "button",
        className: "btn btn-xs btn-ghost",
        text: "清空",
        onClick: () => {
          sel.clear();
          this.view.render();
        },
      })
    );

    const listEl = el(
      "div",
      { className: "sql-rewrite-card-list" },
      patches.map((p) => {
        const checked = sel.has(p.patch_id);
        const conf = CONFIDENCE_META[p.confidence] || CONFIDENCE_META.MEDIUM;
        const kindLbl = XML_PATCH_KIND_LABELS[p.kind] || p.kind;
        const cb = el("input", {
          type: "checkbox",
          checked,
          onChange: (e) => {
            if (e.target.checked) sel.add(p.patch_id);
            else sel.delete(p.patch_id);
            this.view.render();
          },
        });
        return el(
          "label",
          { className: `sql-rewrite-patch-card ${checked ? "is-checked" : ""}`.trim() },
          el(
            "div",
            { className: "sql-rewrite-patch-top" },
            el(
              "div",
              { style: { display: "inline-flex", alignItems: "center", gap: "6px", flexWrap: "wrap" } },
              cb,
              badge(`L${p.line}`, "neutral"),
              badge(p.source === "LLM" ? "AI 手术刀" : "确定性规则", p.source === "LLM" ? "warn" : "info"),
              badge(kindLbl, "neutral"),
              badge(conf.label, conf.tone),
              createRiskBadge({ risk_level: p.risk_level || "L1" }),
              skippedP2.has(p.patch_id) ? badge("依赖前置改名未勾选，暂未生效", "warn") : null
            )
          ),
          el(
            "div",
            { className: "sql-rewrite-patch-diff mono" },
            el("span", { className: "sql-snippet-del", text: p.original_text || "(插入)" }),
            el("span", { style: { color: "var(--os-muted)", margin: "0 6px" }, text: "→" }),
            el("span", { className: "sql-snippet-add", text: p.replacement_text })
          ),
          el("div", { className: "sql-rewrite-patch-reason", text: p.reason || "" })
        );
      })
    );

    return el("div", { className: "sql-rewrite-body-pad" }, bulkBar, listEl);
  }

  _renderAdvisoriesView(fileRes) {
    const advisories = fileRes.advisories || [];
    const llmNotes = fileRes.llm_meta?.notes || [];
    const shared = this._getShared();
    if (!advisories.length && !llmNotes.length) {
      return el("div", {
        className: "grid-empty",
        style: { padding: "36px 20px" },
        text: "未检测到陈旧主键、重复定义、格式瑕疵或映射风险，XML 结构健康良好。",
      });
    }

    return el(
      "div",
      { className: "sql-rewrite-body-pad" },
      el(
        "div",
        { className: "sql-rewrite-card-list" },
        advisories.map((a) => {
          const sevTone = a.severity === "ERROR" ? "danger" : a.severity === "WARN" ? "warn" : "info";
          const catLbl = XML_ADVISORY_CATEGORY_LABELS[a.category] || a.category;
          return el(
            "div",
            { className: `sql-rewrite-adv-card is-${String(a.severity || "warn").toLowerCase()}` },
            el(
              "div",
              { style: { display: "flex", alignItems: "center", gap: "6px", flexWrap: "wrap" } },
              badge(`L${a.line}`, "neutral"),
              badge(catLbl, sevTone),
              createRiskBadge({ risk_level: a.risk_level || "L2" }),
              a.needs_llm && shared.mode === "deterministic"
                ? badge("可启用 AI 手术刀辅助修复", "info")
                : null
            ),
            el("div", { style: { fontSize: "12px", color: "var(--os-text)" }, text: a.message }),
            a.line_context
              ? el("div", {
                  className: "mono sql-rewrite-line-ctx",
                  text: `L${a.line} | ${a.line_context.trim()}`,
                })
              : null
          );
        }),
        llmNotes.length
          ? el(
              "div",
              { className: "sql-rewrite-adv-card is-info" },
              el("div", { style: { fontWeight: "600", fontSize: "12px" }, text: "AI 复核补充说明" }),
              ...llmNotes.map((n) =>
                el("div", { style: { fontSize: "11.5px", color: "var(--os-text-secondary)" }, text: `• ${n}` })
              )
            )
          : null
      )
    );
  }
}
