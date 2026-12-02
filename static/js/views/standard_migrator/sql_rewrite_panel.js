/**
 * Data.O.G 「4. 贯标后代码调整」— 基于字段变更历史的 SQL 脚本自动改写工作台 (SqlRewritePanel)
 *
 * 双引擎融合架构：
 * 1. 纯确定性词法/作用域改写底座（0 Token、100% 精准 Span 替换、保留注释/缩进/引号风格）；
 * 2. 可选轻量大模型手术刀增强（如 DeepSeek-v4-flash / gemini-flash），仅针对歧义列、L2 类型冲突与动态 SQL 微切片输出五道门禁核验补丁；
 * 3. 支持单文件粘贴与多文件批量上传、交互式逐条补丁勾选（实时重算 Diff 与最终 SQL）及 .sql / .zip 审计包一键导出。
 */

import { migratorApi } from "../../api/migrator_api.js";
import { badge, clearEl, copyText, el } from "../../core/dom.js";
import { isAbortError } from "../../core/http.js";
import { Modal } from "../../ui/modal.js";
import { SqlCodeBox } from "../../ui/sql_code_box.js";
import { Toast } from "../../ui/toast.js";
import { createRiskBadge } from "./changelog_panel.js";
import {
  applySelectedPatchesClient,
  applySelectedPatchesDetailed,
  computeLineDiffRows,
  decodeFileWithFallback,
  downloadTextFile,
  getMappingsListFromSource,
  renderDiffViewer,
} from "../code_adjust/rewrite_utils.js";

// 向后兼容重导出共享工具函数
export {
  applySelectedPatchesClient,
  applySelectedPatchesDetailed,
  computeLineDiffRows,
  decodeFileWithFallback,
};

const CONFIDENCE_META = {
  HIGH: { label: "高置信", tone: "success" },
  MEDIUM: { label: "中置信 · 待审", tone: "warn" },
  LOW: { label: "低置信 · 复核", tone: "danger" },
};

const PATCH_KIND_LABELS = {
  RENAME_QUALIFIED: "限定列改名",
  RENAME_UNQUALIFIED: "未限定列改名",
  RENAME_TARGET_COL: "目标列改名",
  RENAME_CTE_PROPAGATED: "CTE/子查询透传",
  RENAME_DDL_COL: "DDL 列名同步",
  DDL_TYPE_UPDATE: "DDL 类型同步",
  TYPE_LITERAL_REWRITE: "标准 SQL 字面量转换",
  TYPE_NULL_REWRITE: "标准 SQL 空值谓词改写",
  TYPE_COALESCE_REWRITE: "默认值参数类型对齐",
  TYPE_CAST_WRAP: "标准 SQL CAST 包裹",
  TYPE_CAST_SIMPLIFY: "显式强转简化/同步",
  TYPE_JOIN_CAST: "跨类型关联 CAST 对齐",
  TYPE_DEFAULT_REWRITE: "DDL DEFAULT 默认值同步",
  TYPE_VAR_REWRITE: "过程变量声明类型同步",
  COMMENT_UPDATE: "注释同步",
  ALIAS_PRESERVE: "保留旧列别名",
  TYPE_ADAPT: "AI 类型表达式修复",
  AMBIGUOUS_RENAME: "AI 歧义消歧改名",
  DYNAMIC_SQL: "AI 动态 SQL 改写",
  USING_REWRITE: "AI USING 转 ON",
  ALIAS_FIX: "AI 别名修正",
};

const ADVISORY_CATEGORY_LABELS = {
  AMBIGUOUS_COLUMN: "多表歧义列",
  AMBIGUOUS_TABLE: "多模式歧义表",
  TYPE_LITERAL_MISMATCH: "L2 字面量类型冲突",
  TYPE_FUNCTION_MISMATCH: "L2 函数类型不兼容",
  TYPE_COALESCE_MISMATCH: "L2 默认值类型冲突",
  TYPE_CAST_REVIEW: "L2 显式强转复核",
  TYPE_JOIN_MISMATCH: "L2 跨类型关联预警",
  PRECISION_SHRINK_WRITE: "L3 缩精度写入截断风险",
  USING_CLAUSE_CONFLICT: "JOIN USING 单侧改名冲突",
  DYNAMIC_SQL_HIT: "动态 SQL 字符串命中",
  SELECT_STAR_IMPACT: "SELECT * 输出结构变化",
  ALTER_TABLE_REVIEW: "ALTER TABLE 历史脚本复核",
};

export class SqlRewritePanel {
  constructor(parentView) {
    this.view = parentView;
    this.analyzing = false;

    // 独立降级态（当宿主未实现 getSharedRewriteState 时生效）
    this._localContext = null;
    this._localConnectionFilter = "";
    this._localCheckpointFilter = "";
    this._localExternalJsonName = "";
    this._localExternalJsonText = "";
    this._localMode = "deterministic";
    this._localSelectedModelValue = "";

    // SQL 专属改写策略
    this.defaultSchema = "";
    this.cteAliasPolicy = "propagate"; // propagate | preserve_alias
    this.rewriteDdlTypes = true;
    this.rewriteTypeExpressions = true;
    this.rewriteComments = false;
    this.autoApplyMedium = false;
    this.llmAudit = false;

    // 脚本工作集（支持多文件上传与粘贴编辑）
    this.scripts = [
      {
        id: "draft_1",
        filename: "etl_script.sql",
        content: "",
      },
    ];
    this.activeScriptId = "draft_1";

    // 分析结果与交互式补丁勾选状态
    this.result = null;
    this.selectedPatchesByFile = new Map(); // filename -> Set<patch_id>
    this.rightTab = "diff"; // diff | sql | patches | advisories

    // 隐藏文件选择器
    this.sqlFileInput = el("input", {
      type: "file",
      multiple: true,
      accept: ".sql,.ddl,.prc,.fnc,.vw,.hql,.txt,.plsql,.pck,.bdy",
      style: { display: "none" },
      onChange: (e) => {
        this._handleSqlFilesSelected(e.target.files);
        e.target.value = "";
      },
    });
  }

  destroy() {
    this.sqlFileInput?.remove?.();
  }

  hasResult() {
    return Boolean(this.result?.files?.length);
  }

  _hasSharedHost() {
    return typeof this.view?.getSharedRewriteState === "function";
  }

  get context() {
    return this._hasSharedHost() ? this.view.context : this._localContext;
  }
  set context(v) {
    if (this._hasSharedHost()) this.view.context = v;
    else this._localContext = v;
  }

  get externalJsonText() {
    return this._hasSharedHost() ? this.view.externalJsonText : this._localExternalJsonText;
  }
  set externalJsonText(v) {
    if (this._hasSharedHost()) this.view.externalJsonText = v;
    else this._localExternalJsonText = v;
  }

  get externalJsonName() {
    return this._hasSharedHost() ? this.view.externalJsonName : this._localExternalJsonName;
  }
  set externalJsonName(v) {
    if (this._hasSharedHost()) this.view.externalJsonName = v;
    else this._localExternalJsonName = v;
  }

  get mode() {
    return this._hasSharedHost() ? this.view.mode : this._localMode;
  }
  set mode(v) {
    if (this._hasSharedHost()) this.view.mode = v;
    else this._localMode = v;
  }

  _getShared() {
    if (this._hasSharedHost()) {
      return this.view.getSharedRewriteState();
    }
    return {
      connectionFilter: this._localConnectionFilter,
      checkpointFilter: this._localCheckpointFilter,
      externalJsonName: this._localExternalJsonName,
      externalJsonText: this._localExternalJsonText,
      mode: this._localMode,
      selectedModelValue: this._localSelectedModelValue,
      context: this._localContext,
    };
  }

  _triggerRender() {
    if (this._hasSharedHost()) {
      this.view.render();
    } else {
      this.render();
    }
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

  _computeLiveOutput(fileRes) {
    if (!fileRes) {
      return {
        rewrittenSql: "",
        diff: { rows: [], unifiedText: "", changedLines: 0 },
        appliedCount: 0,
        skippedPhase2Ids: new Set(),
        changed: false,
      };
    }
    const sel = this._getSelectedPatchSet(fileRes);
    const detailed = applySelectedPatchesDetailed(fileRes.original_sql, fileRes.patches, sel);
    const diff = computeLineDiffRows(fileRes.original_sql, detailed.sql, 2);
    return {
      rewrittenSql: detailed.sql,
      diff,
      appliedCount: detailed.appliedIds.size,
      skippedPhase2Ids: detailed.skippedPhase2Ids,
      changed: detailed.sql !== fileRes.original_sql,
    };
  }

  async _handleSqlFilesSelected(fileList) {
    const files = Array.from(fileList || []);
    if (!files.length) return;
    if (files.length > 50) {
      Toast.warn("单次最多载入 50 个 SQL 脚本文件");
      return;
    }
    const loaded = [];
    for (const f of files) {
      try {
        const text = await decodeFileWithFallback(f);
        loaded.push({
          id: `file_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`,
          filename: f.name || "script.sql",
          content: text,
        });
      } catch (_e) {
        Toast.warn(`读取文件 ${f.name} 失败`);
      }
    }
    if (!loaded.length) return;
    let firstTargetId = loaded[0].id;
    if (this.scripts.length === 1 && !this.scripts[0].content.trim() && this.scripts[0].id.startsWith("draft_")) {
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
    Toast.success(`已载入 ${loaded.length} 份 SQL 脚本`);
    this._triggerRender();
    this.view?.onStateUpdate?.();
  }

  _getActiveMappingsList() {
    const shared = this._getShared();
    return getMappingsListFromSource(shared.externalJsonText, shared.context);
  }

  _loadSampleSqlFromMappings() {
    const mappings = this._getActiveMappingsList();
    if (!mappings.length) {
      Toast.info("当前尚无生效变更记录，请先在贯标队列执行变更或导入 JSON 台账底座");
      return;
    }
    const first = mappings[0];
    const tblMappings = mappings.filter(
      (m) =>
        m.schema_name.toLowerCase() === first.schema_name.toLowerCase() &&
        m.table_name.toLowerCase() === first.table_name.toLowerCase()
    );
    const fqn = `${first.schema_name}.${first.table_name}`;
    const colSelects = tblMappings.slice(0, 4).map((m) => `    a.${m.original_col_name}`).join(",\n");
    const firstRename = tblMappings.find((m) => m.name_changed) || first;
    const firstType = tblMappings.find((m) => m.type_changed);
    const extraSelect = firstType
      ? `,\n    TRIM(a.${firstType.original_col_name}) AS formatted_${firstType.current_col_name},\n    COALESCE(a.${firstType.original_col_name}, '') AS safe_${firstType.current_col_name}`
      : "";
    const extraWhere = firstType ? `\n  AND a.${firstType.original_col_name} <> ''` : "";
    const sample = [
      `-- 示例脚本：基于工作区变更表 ${fqn} 自动生成`,
      `WITH base_cte AS (`,
      `  SELECT`,
      `${colSelects}${extraSelect}`,
      `  FROM ${fqn} a`,
      `  WHERE a.${firstRename.original_col_name} IS NOT NULL${extraWhere}`,
      `)`,
      `SELECT`,
      `  b.${firstRename.original_col_name},`,
      `  COUNT(*) AS cnt`,
      `FROM base_cte b`,
      `GROUP BY b.${firstRename.original_col_name};`,
    ].join("\n");

    const active = this._getActiveScript();
    if (active) {
      active.content = sample;
      this.result = null;
      this.selectedPatchesByFile.clear();
      this._triggerRender();
      Toast.info("已根据当前工作区变更记录生成示例 SQL，可直接点击「开始分析与改写」");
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
      Toast.warn("请先在左侧粘贴 SQL 脚本或上传 .sql 文件");
      return;
    }

    const shared = this._getShared();
    const { provider_id, model } = this._parseSelectedModel(shared.selectedModelValue);
    if (shared.mode === "hybrid" && !shared.context?.has_ready_llm) {
      Toast.info("当前未配置可用大模型，将自动以纯确定性规则引擎执行");
    }

    this.analyzing = true;
    this.view?.onStateUpdate?.();
    try {
      const cpId = shared.checkpointFilter ? Number(shared.checkpointFilter) : null;
      const payload = {
        scripts: nonEmpty.map((s) => ({ filename: s.filename, content: s.content })),
        connection_id: shared.connectionFilter,
        since_checkpoint_id: cpId,
        external_changelog_json: shared.externalJsonText || "",
        default_schema: this.defaultSchema.trim(),
        cte_alias_policy: this.cteAliasPolicy,
        rewrite_ddl_types: this.rewriteDdlTypes,
        rewrite_type_expressions: this.rewriteTypeExpressions,
        rewrite_comments: this.rewriteComments,
        auto_apply_medium: this.autoApplyMedium,
        mode: shared.mode,
        provider_id,
        model,
        llm_audit: this.llmAudit,
      };
      const res = await this.view._runTracked(
        shared.mode === "hybrid" ? "SQL 脚本混合智能改写" : "SQL 脚本确定性改写",
        ({ taskId, signal }) => migratorApi.analyzeSqlRewrite(payload, { taskId, signal })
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
      Toast.success(res.message || "SQL 脚本分析改写完成");
      this._triggerRender();
      this.view?.onStateUpdate?.();
    } catch (err) {
      if (isAbortError(err)) return;
      Toast.error(err.message);
    } finally {
      this.analyzing = false;
      this.view?.onStateUpdate?.();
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
        rewritten_sql: live.rewrittenSql,
        unified_diff: live.diff.unifiedText,
        changed: live.changed,
        applied_patch_count: live.appliedCount,
        advisory_count: (f.advisories || []).length,
      };
    });
    try {
      const fname = await this.view._runTracked(
        "打包导出改写 SQL 与审计报告 (.zip)",
        ({ taskId, signal }) => migratorApi.exportSqlRewriteZip(exportPayload, { taskId, signal }),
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
    const schemaInput = el("input", {
      className: "mac-input",
      placeholder: "例如：dwd（SQL 省略 Schema 前缀时的默认归属）",
      value: this.defaultSchema,
    });
    const policySelect = el(
      "select",
      { className: "mac-input" },
      [
        { value: "propagate", label: "向下游透传新列名（推荐：CTE/子查询引用同步改名）" },
        { value: "preserve_alias", label: "保留旧列别名（AS old_col，兼容未改造下游接口）" },
      ].map((opt) => {
        const o = el("option", { value: opt.value, text: opt.label });
        if (opt.value === this.cteAliasPolicy) o.selected = true;
        return o;
      })
    );
    const ddlCb = el("input", { type: "checkbox", checked: this.rewriteDdlTypes });
    const typeExprCb = el("input", { type: "checkbox", checked: this.rewriteTypeExpressions });
    const cmtCb = el("input", { type: "checkbox", checked: this.rewriteComments });
    const medCb = el("input", { type: "checkbox", checked: this.autoApplyMedium });
    const auditCb = el("input", { type: "checkbox", checked: this.llmAudit });

    const body = el(
      "div",
      { className: "form-grid" },
      el(
        "div",
        { className: "form-field span-2" },
        el("label", { className: "form-label", text: "默认 Schema（当 SQL 未写库模式前缀时优先匹配）" }),
        schemaInput
      ),
      el(
        "div",
        { className: "form-field span-2" },
        el("label", { className: "form-label", text: "CTE / 派生子查询别名策略" }),
        policySelect
      ),
      el(
        "div",
        { className: "form-field span-2", style: { display: "flex", flexDirection: "column", gap: "8px", marginTop: "4px" } },
        el(
          "label",
          { style: { display: "inline-flex", alignItems: "center", gap: "7px", fontSize: "12px", cursor: "pointer" } },
          ddlCb,
          el("span", { text: "同步更新 CREATE TABLE DDL 中的字段物理类型（如 varchar(32) → varchar(64)）" })
        ),
        el(
          "label",
          { style: { display: "inline-flex", alignItems: "center", gap: "7px", fontSize: "12px", cursor: "pointer" } },
          typeExprCb,
          el("span", {
            text: "按通用 ANSI 标准 SQL 自动改写类型转换表达式（CAST / 字面量 / IS NULL / COALESCE / INSERT VALUES / DEFAULT）",
          })
        ),
        el(
          "label",
          { style: { display: "inline-flex", alignItems: "center", gap: "7px", fontSize: "12px", cursor: "pointer" } },
          cmtCb,
          el("span", { text: "同步更新 COMMENT ON COLUMN 中的字段注释文本" })
        ),
        el(
          "label",
          { style: { display: "inline-flex", alignItems: "center", gap: "7px", fontSize: "12px", cursor: "pointer" } },
          medCb,
          el("span", { text: "默认勾选「中置信」多表未限定字段补丁（关闭则仅自动勾选高置信，最稳妥）" })
        ),
        el(
          "label",
          { style: { display: "inline-flex", alignItems: "center", gap: "7px", fontSize: "12px", cursor: "pointer" } },
          auditCb,
          el("span", { text: "混合模式下即使无预警也对改动切片执行一次 AI 复核（消耗少量 Token）" })
        )
      )
    );

    Modal.open({
      title: "SQL 脚本自动改写策略设置",
      body,
      footer: [
        el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close() }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: "保存策略",
          onClick: () => {
            this.defaultSchema = schemaInput.value.trim();
            this.cteAliasPolicy = policySelect.value;
            this.rewriteDdlTypes = Boolean(ddlCb.checked);
            this.rewriteTypeExpressions = Boolean(typeExprCb.checked);
            this.rewriteComments = Boolean(cmtCb.checked);
            this.autoApplyMedium = Boolean(medCb.checked);
            this.llmAudit = Boolean(auditCb.checked);
            Modal.close("saved");
            Toast.success("SQL 改写策略已更新");
            this._triggerRender();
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
      this.sqlFileInput,
      leftPane,
      rightPane
    );
  }

  render() {
    if (this.view?.contentMount) {
      clearEl(this.view.contentMount, this.renderBody());
    } else if (this.view?.gridMount) {
      clearEl(this.view.gridMount, this.renderBody());
    }
  }

  _renderLeftInputPane() {
    const active = this._getActiveScript();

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
              this._triggerRender();
            },
          },
          el("span", { className: "mono sql-rewrite-file-name", title: s.filename, text: s.filename }),
          patchCnt > 0 ? badge(`+${patchCnt}`, "success") : null,
          advCnt > 0 ? badge(`!${advCnt}`, "warn") : null,
          this.scripts.length > 1
            ? el("button", {
                type: "button",
                className: "sql-rewrite-file-close",
                title: "移除该脚本",
                text: "×",
                onClick: (e) => {
                  e.stopPropagation();
                  const removedRes = this._findResultFileForScript(s);
                  this.scripts = this.scripts.filter((x) => x.id !== s.id);
                  if (removedRes && this.result?.files) {
                    this.selectedPatchesByFile.delete(removedRes.filename);
                    this.result.files = this.result.files.filter((f) => f !== removedRes);
                    if (!this.result.files.length) {
                      this.result = null;
                    }
                  }
                  if (this.activeScriptId === s.id) {
                    this.activeScriptId = this.scripts[0]?.id || "";
                  }
                  this._triggerRender();
                  this.view?.onStateUpdate?.();
                },
              })
            : null
        );
      }),
      el("button", {
        type: "button",
        className: "btn btn-xs btn-ghost",
        title: "新建一个空白 SQL 脚本标签页",
        text: "+ 新建脚本",
        onClick: () => {
          const existing = new Set(this.scripts.map((x) => x.filename.toLowerCase()));
          let nextNum = this.scripts.length + 1;
          while (existing.has(`script_${nextNum}.sql`)) nextNum += 1;
          const id = `draft_${Date.now()}_${nextNum}`;
          this.scripts.push({ id, filename: `script_${nextNum}.sql`, content: "" });
          this.activeScriptId = id;
          this._triggerRender();
        },
      })
    );

    const lineCount = active && active.content ? active.content.split(/\r?\n/).length : 0;
    const activeRes = this._findResultFileForScript(active);
    const isStale = Boolean(active && activeRes && active.content !== activeRes.original_sql);
    const lineCountBadge = badge(`${lineCount} 行`, "neutral");
    const staleBadge = badge("已修改 · 请重新分析", "warn");
    staleBadge.hidden = !isStale;

    const textarea = el("textarea", {
      className: "sql-rewrite-editor mono",
      spellcheck: "false",
      autocomplete: "off",
      placeholder:
        "粘贴您的业务 SQL / 存储过程 / 建表 DDL，或拖拽多个 .sql 文件到此处...\n\n" +
        "确定性引擎将精准识别表别名、多层 CTE、子查询、INSERT/UPDATE/MERGE/CREATE TABLE，" +
        "绝不误伤注释与字符串字面量；如需处理 L2 类型表达式冲突或动态 SQL，可切换为「规则引擎 + AI 手术刀增强」。",
      value: active ? active.content : "",
      onInput: (e) => {
        if (active) {
          active.content = e.target.value;
          const cnt = active.content ? active.content.split(/\r?\n/).length : 0;
          lineCountBadge.textContent = `${cnt} 行`;
          if (activeRes) {
            staleBadge.hidden = active.content === activeRes.original_sql;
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
            this._handleSqlFilesSelected(e.dataTransfer.files);
          }
        },
      },
      el(
        "div",
        { className: "sql-rewrite-pane-head" },
        el(
          "div",
          { style: { display: "flex", alignItems: "center", gap: "6px" } },
          el("span", { style: { fontWeight: "600", fontSize: "12px" }, text: "原始 SQL 脚本" }),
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
            title: "根据当前工作区变更日志生成可立即测试的 SQL 示例",
            onClick: () => this._loadSampleSqlFromMappings(),
          }),
          el("button", {
            type: "button",
            className: "btn btn-xs",
            text: "上传 SQL",
            onClick: () => this.sqlFileInput.click(),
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
                this._triggerRender();
                this.view?.onStateUpdate?.();
              }
            },
          })
        )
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
            text: "基于字段变更历史的 SQL 脚本智能改写底座",
          }),
          el("div", {
            style: { fontSize: "12px", color: "var(--os-muted)", maxWidth: "460px", lineHeight: "1.6", textAlign: "center" },
            text: "在左侧上传或粘贴待改造的 SQL 脚本（支持多文件批量处理），点击右上角「开始分析与改写」。系统优先使用零幻觉确定性规则引擎完成 100% 精准 Span 替换，并可按需调用 DeepSeek-v4-flash 等轻量模型对 L2 类型表达式冲突与歧义微切片执行手术刀修复。",
          }),
          el(
            "div",
            { style: { display: "flex", gap: "8px", marginTop: "6px" } },
            el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm",
              text: "查看生效变更映射",
              onClick: () => this.view?.openMappingsModal?.(),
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

    const summaryBar = el(
      "div",
      { className: "sql-rewrite-pane-head" },
      el(
        "div",
        { style: { display: "flex", alignItems: "center", gap: "6px", flexWrap: "wrap" } },
        badge(`已采纳 ${live.appliedCount}/${patches.length} 处`, live.appliedCount > 0 ? "success" : "neutral"),
        detCount > 0 ? badge(`规则命中 ${detCount}`, "info") : null,
        llmCount > 0 ? badge(`AI 建议 ${llmCount}`, "warn") : null,
        advisories.length > 0 ? badge(`风险预警 ${advisories.length}`, "danger") : null,
        llmMeta.used
          ? badge(
              `${llmMeta.model} · ${llmMeta.hunks_sent} 切片 · ${llmMeta.total_tokens || 0} tok · ${((llmMeta.latency_ms || 0) / 1000).toFixed(1)}s`,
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
          text: "复制 SQL",
          onClick: async () => {
            const ok = await copyText(live.rewrittenSql);
            if (ok) Toast.success("已复制最终改写 SQL");
            else Toast.warn("复制失败，请切换至「最终改写 SQL」手动复制");
          },
        }),
        el("button", {
          type: "button",
          className: "btn btn-xs",
          text: "下载 .sql",
          onClick: () => {
            const stem = fileRes.filename.replace(/\.sql$/i, "");
            downloadTextFile(`${stem}_rewritten.sql`, live.rewrittenSql, "text/sql;charset=utf-8");
            Toast.success(`已下载 ${stem}_rewritten.sql`);
          },
        })
      )
    );

    const tabsBar = el(
      "div",
      { className: "sql-rewrite-result-tabs" },
      [
        { id: "diff", label: `交互式 Diff (${live.diff.changedLines})` },
        { id: "sql", label: "最终改写 SQL" },
        { id: "patches", label: `逐条审校 (${patches.length})` },
        { id: "advisories", label: `类型与风险预警 (${advisories.length})` },
      ].map((t) =>
        el("button", {
          type: "button",
          className: `filter-pill ${this.rightTab === t.id ? "is-active" : ""}`.trim(),
          text: t.label,
          onClick: () => {
            this.rightTab = t.id;
            this._triggerRender();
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
            text: `反幻觉门禁已拦截 ${llmMeta.rejected_patches} 条不合规范的 AI 候选补丁（${(llmMeta.rejected_reasons || []).slice(0, 2).join("；")}）`,
          })
        : null;

    let bodyNode = null;
    if (this.rightTab === "diff") {
      bodyNode = renderDiffViewer(
        live,
        "当前采纳的改写结果与原始 SQL 完全一致（无差异行）；若存在待审中置信或 AI 建议，可切至「逐条审校」或「类型与风险预警」查看。"
      );
    } else if (this.rightTab === "sql") {
      const sqlBox = new SqlCodeBox({
        title: `${fileRes.filename}（已采纳 ${live.appliedCount} 处改写）`,
        value: live.rewrittenSql,
        readOnly: true,
        minHeight: "340px",
        filename: `${fileRes.filename.replace(/\.sql$/i, "")}_rewritten.sql`,
        downloadLabel: ".sql",
        mimeType: "text/sql;charset=utf-8",
      });
      bodyNode = el("div", { className: "sql-rewrite-body-pad" }, sqlBox.root);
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
        text: "当前脚本未命中需要自动改写的字段。",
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
          this._triggerRender();
        },
      }),
      llmPatches.length > 0
        ? el("button", {
            type: "button",
            className: "btn btn-xs",
            text: `采纳全部 AI 建议 (+${llmPatches.length})`,
            onClick: () => {
              for (const p of llmPatches) sel.add(p.patch_id);
              this._triggerRender();
            },
          })
        : null,
      el("button", {
        type: "button",
        className: "btn btn-xs btn-ghost",
        text: "全选",
        onClick: () => {
          for (const p of patches) sel.add(p.patch_id);
          this._triggerRender();
        },
      }),
      el("button", {
        type: "button",
        className: "btn btn-xs btn-ghost",
        text: "清空",
        onClick: () => {
          sel.clear();
          this._triggerRender();
        },
      })
    );

    const listEl = el(
      "div",
      { className: "sql-rewrite-card-list" },
      patches.map((p) => {
        const checked = sel.has(p.patch_id);
        const conf = CONFIDENCE_META[p.confidence] || CONFIDENCE_META.MEDIUM;
        const kindLbl = PATCH_KIND_LABELS[p.kind] || p.kind;
        const cb = el("input", {
          type: "checkbox",
          checked,
          onChange: (e) => {
            if (e.target.checked) sel.add(p.patch_id);
            else sel.delete(p.patch_id);
            this._triggerRender();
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
              skippedP2.has(p.patch_id)
                ? badge("依赖的前置改名未勾选，暂未生效", "warn")
                : null
            )
          ),
          el(
            "div",
            { className: "sql-rewrite-patch-diff mono" },
            el("span", { className: "sql-snippet-del", text: p.original_text }),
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
        text: "未检测到 L2 类型冲突、L3 缩精度写入截断或歧义列风险，脚本状态良好。",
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
          const catLbl = ADVISORY_CATEGORY_LABELS[a.category] || a.category;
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
