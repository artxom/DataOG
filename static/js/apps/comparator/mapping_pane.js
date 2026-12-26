/**
 * Data.O.G「数据比对」Tab 1：映射与结构 (mapping_pane.js)
 *
 * Apple HIG 一体化全左对齐结构对照表：
 *   表对摘要头 + 状态筛选胶囊 + 扩展列开关 (数据标准 / 加工逻辑)
 *   + 全左对齐专业 Diff 表（键 · 源字段/源类型/源注释 | 结构诊断 | 目标字段/目标类型/目标注释 · 操作）
 *   + 未映射半边行融入主表，空侧点击即可按相似度排序行内配对，亦支持相似度弹窗批量智能配对。
 */

import { badge, clearEl, el, svgIcon } from "../../core/dom.js";
import { store } from "../../core/state.js";
import { analyzeCrossColumnCompat } from "../../core/type_compat.js";
import { undoHub } from "../../core/undo_hub.js";
import { Toast } from "../../ui/toast.js";
import { comparatorApi } from "./api.js";
import { openColumnRuleModal, openOptionalStandardModal } from "./modals.js";
import { openSmartColumnMatchModal, openTablePairEditModal } from "./pair_modals.js";

const COL_SYNONYMS = {
  cust: "customer",
  acct: "account",
  acc: "account",
  nm: "name",
  no: "num",
  cd: "code",
  dt: "date",
  tm: "time",
  amt: "amount",
  bal: "balance",
  cert: "id",
  ovd: "overdue",
  crdt: "credit",
  lmt: "limit",
  txn: "tx",
  tel: "phone",
  mob: "phone",
  mobile: "phone",
};

function normalizeComm(text) {
  return String(text || "")
    .trim()
    .toLowerCase()
    .replace(/[\s_\-:：（）()\[\]【】,.，。/\\]+/g, "");
}

function quickColSimilarity(colA, colB) {
  const a = String(colA?.column_name || "").trim().toLowerCase();
  const b = String(colB?.column_name || "").trim().toLowerCase();
  if (!a || !b) return 0;
  if (a === b) return 100;

  const toks = (s) =>
    s
      .replace(/^(ods|dwd|dws|ads|dim|src|tgt|t|f|c)_/, "")
      .split(/[^a-z0-9\u4e00-\u9fff]+/)
      .filter(Boolean)
      .map((t) => COL_SYNONYMS[t] || t);
  const ta = toks(a);
  const tb = toks(b);
  const setB = new Set(tb);
  let hits = 0;
  for (const x of ta) {
    if (setB.has(x)) hits += 1;
    else if (x.length >= 3 && tb.some((y) => y.startsWith(x) || x.startsWith(y))) hits += 0.8;
  }
  const dice = (2 * hits) / Math.max(1, ta.length + tb.length);

  const ca = normalizeComm(colA?.column_comment);
  const cb = normalizeComm(colB?.column_comment);
  let commSim = 0;
  if (ca.length >= 2 && cb.length >= 2) {
    if (ca === cb) commSim = 1;
    else {
      const sb = new Set([...cb]);
      const inter = [...new Set([...ca])].filter((ch) => sb.has(ch)).length;
      commSim = (2 * inter) / Math.max(1, new Set([...ca]).size + sb.size);
    }
  }
  return Math.min(99, Math.round(Math.max(dice * 95, commSim * 90, (dice * 0.6 + commSim * 0.4) * 98)));
}

export class MappingStructurePane {
  constructor({
    onDirtyChange = null,
    onSaved = null,
    onGoReconcile = null,
    onGoLineage = null,
    onOpenAddPair = null,
    onOpenTemplateImport = null,
    onReloadCurrent = null,
    onSelectPair = null,
  } = {}) {
    this.onDirtyChange = onDirtyChange;
    this.onSaved = onSaved;
    this.onGoReconcile = onGoReconcile;
    this.onGoLineage = onGoLineage;
    this.onOpenAddPair = onOpenAddPair;
    this.onOpenTemplateImport = onOpenTemplateImport;
    this.onReloadCurrent = onReloadCurrent;
    this.onSelectPair = onSelectPair;

    this.overview = null;
    this.activeLink = null;
    this.activeTableKey = "";
    this.rows = [];
    this.unmatchedSrc = [];
    this.unmatchedTgt = [];
    this.filter = "ALL"; // ALL | MAPPED | ALERT | TYPE_CONV | ONLY_SRC | ONLY_TGT | MIGRATION
    this.keyword = "";
    this.showStandards = false;
    this.showTransform = false;
    this.inlinePair = null; // { side: "source" | "target", colName: string }
    this.inlineSearch = "";
    this.dirty = false;
    this.saving = false;
    this._saveEpoch = 0;

    this.root = el("div", { className: "cmp-wide" });

    // 持久字段搜索框，避免输入重绘丢失焦点
    this.colSearchInput = el("input", {
      className: "mac-input input-xs",
      style: { width: "188px" },
      type: "search",
      dataset: { escClear: "1" },
      placeholder: "搜字段名 / 类型 / 注释...",
      onInput: (e) => {
        this.keyword = e.target.value;
        this._renderTableBody();
      },
    });
    this.tableMount = el("div", { className: "cmp-card is-flush cmp-diff-card" });

    this._onDocClick = (e) => {
      if (!this.inlinePair) return;
      if (!e.target?.closest?.(".cmp-inline-pair-wrap")) {
        this.inlinePair = null;
        this._renderTableBody();
      }
    };
    if (typeof document !== "undefined") {
      document.addEventListener("click", this._onDocClick);
    }
  }

  destroy() {
    if (typeof document !== "undefined") {
      document.removeEventListener("click", this._onDocClick);
    }
  }

  closeInlinePair() {
    if (!this.inlinePair) return false;
    this.inlinePair = null;
    this._renderTableBody();
    return true;
  }

  focusSearch() {
    if (!this.overview?.active_comparison || !this.colSearchInput?.focus) return false;
    this.colSearchInput.focus();
    this.colSearchInput.select?.();
    return true;
  }

  _getTablePairSummary() {
    const comp = this.overview?.active_comparison;
    const tb = comp?.table_binding || {};
    const src = tb.source_table || comp?.source_panel?.table_name || "";
    const tgt = tb.target_table || comp?.target_panel?.table_name || "";
    if (src && tgt) return `${src} → ${tgt}`;
    return this.activeTableKey || "字段映射";
  }

  _snapshotState() {
    const clone = (val) => (val === undefined ? undefined : JSON.parse(JSON.stringify(val)));
    return {
      tableKey: this.activeTableKey || "",
      linkId: this.activeLink?.link_id || "",
      rows: clone(this.rows || []),
      unmatchedSrc: clone(this.unmatchedSrc || []),
      unmatchedTgt: clone(this.unmatchedTgt || []),
      dirty: Boolean(this.dirty),
    };
  }

  async _restoreSnapshot(snap, { resyncSaved = false } = {}) {
    if (!snap) return;
    if (snap.tableKey && this.activeTableKey && snap.tableKey !== this.activeTableKey && typeof this.onSelectPair === "function") {
      await this.onSelectPair(snap.tableKey);
    }
    const clone = (val) => (val === undefined ? undefined : JSON.parse(JSON.stringify(val)));
    this.rows = clone(snap.rows || []);
    this.unmatchedSrc = clone(snap.unmatchedSrc || []);
    this.unmatchedTgt = clone(snap.unmatchedTgt || []);
    this.inlinePair = null;
    this.dirty = Boolean(snap.dirty);
    this.onDirtyChange?.(this.dirty);
    this.render();
    if (resyncSaved) {
      await this.savePairings({ silent: true, fromUndo: true });
    }
  }

  _pushMappingUndo({ title, details, before, after }) {
    const pushEpoch = this._saveEpoch;
    const summary = this._getTablePairSummary();
    undoHub.push({
      scopeAppId: "comparator",
      scopeLabel: "数据比对",
      title,
      summary,
      details: Array.isArray(details) ? details : [],
      undo: async () => {
        const wasSavedSince = this._saveEpoch > pushEpoch;
        await this._restoreSnapshot(before, { resyncSaved: wasSavedSince });
      },
      redo: async () => {
        const wasSavedSince = this._saveEpoch > pushEpoch;
        await this._restoreSnapshot(after, { resyncSaved: wasSavedSince });
      },
    });
  }

  hydrate({ overview, activeLink, activeTableKey }) {
    this.overview = overview;
    this.activeLink = activeLink;
    this.activeTableKey = activeTableKey || overview?.active_table_key || "";
    this.dirty = false;
    this.inlinePair = null;
    this.inlineSearch = "";

    const comp = overview?.active_comparison;
    if (!comp) {
      this.rows = [];
      this.unmatchedSrc = [];
      this.unmatchedTgt = [];
      this.render();
      return;
    }

    const dualRows = Array.isArray(comp.dual_rows) ? comp.dual_rows : [];
    const mapped = [];
    const uSrc = [];
    const uTgt = [];

    for (const dr of dualRows) {
      if (dr.paired && dr.source_col && dr.target_col) {
        mapped.push({
          ...dr,
          is_key: Boolean(dr.is_key || dr.source_col?.is_key),
          ignore_in_data_diff: Boolean(dr.ignore_in_data_diff),
        });
      } else if (dr.source_col && !dr.target_col) {
        uSrc.push(dr.source_col);
      } else if (dr.target_col && !dr.source_col) {
        uTgt.push(dr.target_col);
      }
    }

    this.rows = mapped;
    this.unmatchedSrc = uSrc;
    this.unmatchedTgt = uTgt;
    this.render();
  }

  _markDirty() {
    this.dirty = true;
    this.onDirtyChange?.(true);
    this.render();
  }

  _recomputeCompat(row) {
    const comp = this.overview?.active_comparison;
    const srcDb = comp?.source_panel?.db_type || this.activeLink?.source_db_type || "";
    const tgtDb = comp?.target_panel?.db_type || this.activeLink?.target_db_type || "";
    row.cross_compat = analyzeCrossColumnCompat(
      row.source_col?.data_type || "",
      row.target_col?.data_type || "",
      srcDb,
      tgtDb
    );
  }

  _pairColumns(sc, tc, { lineageSource = "manual", confidence = 1.0, srcStdCode = "", tgtStdCode = "", isKey = false } = {}) {
    if (!sc || !tc) return;
    const row = {
      row_id: `pair_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
      paired: true,
      source_col: sc,
      target_col: tc,
      source_std_code: srcStdCode,
      target_std_code: tgtStdCode,
      source_std: null,
      target_std: null,
      target_compliance: null,
      target_needs_migration: false,
      source_schema_override: "",
      source_table_override: "",
      transform_expr: "",
      lineage_source: lineageSource,
      is_key: Boolean(isKey || sc.is_key || tc.is_key),
      ignore_in_data_diff: false,
      confidence,
    };
    this._recomputeCompat(row);
    this.rows.push(row);
    this.unmatchedSrc = this.unmatchedSrc.filter(
      (c) => String(c.column_name || "").toLowerCase() !== String(sc.column_name || "").toLowerCase()
    );
    this.unmatchedTgt = this.unmatchedTgt.filter(
      (c) => String(c.column_name || "").toLowerCase() !== String(tc.column_name || "").toLowerCase()
    );
  }

  openSmartColumnMatchDialog() {
    if (!this.unmatchedSrc.length || !this.unmatchedTgt.length) {
      Toast.info("当前没有可配对的未映射字段");
      return;
    }
    openSmartColumnMatchModal({
      sourceColumns: this.unmatchedSrc,
      targetColumns: this.unmatchedTgt,
      onConfirm: (picked) => {
        if (!picked?.length) return;
        const before = this._snapshotState();
        const srcMap = new Map(this.unmatchedSrc.map((c) => [String(c.column_name || "").toLowerCase(), c]));
        const tgtMap = new Map(this.unmatchedTgt.map((c) => [String(c.column_name || "").toLowerCase(), c]));
        const pairedList = [];
        for (const m of picked) {
          const sc = srcMap.get(String(m.source_col || "").toLowerCase());
          const tc = tgtMap.get(String(m.target_col || "").toLowerCase());
          if (!sc || !tc) continue;
          this._pairColumns(sc, tc, {
            lineageSource: m.lineage_source || "auto_name",
            confidence: m.confidence ?? 0.9,
            srcStdCode: m.source_std_code || "",
            tgtStdCode: m.target_std_code || "",
            isKey: Boolean(m.is_key),
          });
          pairedList.push({ src: sc.column_name, tgt: tc.column_name });
        }
        if (pairedList.length > 0) {
          this._markDirty();
          const after = this._snapshotState();
          const details = pairedList.slice(0, 25).map((p) => ({
            label: `${p.src} ↔ ${p.tgt}`,
            before: "未配对",
            after: "智能配对",
            tone: "accent",
          }));
          if (pairedList.length > 25) {
            details.push(`… 另有 ${pairedList.length - 25} 对字段`);
          }
          this._pushMappingUndo({
            title: `智能配对 ${pairedList.length} 对字段`,
            details,
            before,
            after,
          });
          Toast.success(`已确认配对 ${pairedList.length} 对字段，别忘了点击右上角「保存映射」`);
        }
      },
    });
  }

  async savePairings({ silent = false, fromUndo = false } = {}) {
    const comp = this.overview?.active_comparison;
    if (!comp || this.saving) return { saved: false };
    this.saving = true;
    try {
      const tb = comp.table_binding || {};
      const pairings = [
        ...this.rows.map((r) => ({
          source_col: r.source_col?.column_name || "",
          target_col: r.target_col?.column_name || "",
          source_std_code: r.source_std_code || "",
          target_std_code: r.target_std_code || "",
          source_schema_override: r.source_schema_override || "",
          source_table_override: r.source_table_override || "",
          transform_expr: r.transform_expr || "",
          lineage_source: r.lineage_source || "manual",
          is_key: Boolean(r.is_key),
          ignore_in_data_diff: Boolean(r.ignore_in_data_diff),
          col_whitelist: r.col_whitelist || {},
          confidence: r.confidence ?? 1.0,
          evidence_ref: r.evidence_ref || "",
        })),
        ...this.unmatchedSrc.map((c) => ({ source_col: c.column_name, target_col: "" })),
        ...this.unmatchedTgt.map((c) => ({ source_col: "", target_col: c.column_name })),
      ];

      const keyColumns = this.rows
        .filter((r) => r.is_key && r.source_col?.column_name)
        .map((r) => r.source_col.column_name);
      const res = await comparatorApi.savePairings({
        std_table_key: this.activeTableKey || tb.std_table_key || "",
        source_schema: tb.source_schema || comp.source_panel?.schema_name || "",
        source_table: tb.source_table || comp.source_panel?.table_name || "",
        target_schema: tb.target_schema || comp.target_panel?.schema_name || "",
        target_table: tb.target_table || comp.target_panel?.table_name || "",
        pairings,
        link_id: this.activeLink?.link_id || undefined,
        key_columns: keyColumns,
        sync_to_field_bindings: this.rows.some((r) => r.source_std_code || r.target_std_code),
      });
      if (!fromUndo) {
        this._saveEpoch += 1;
      }
      this.dirty = false;
      this.onDirtyChange?.(false);
      if (!silent) {
        Toast.success("映射关系已保存");
      }
      this.onSaved?.(res);
      return { saved: true, message: "映射关系已保存", toastShown: !silent };
    } catch (err) {
      Toast.error(err.message);
      return { saved: false };
    } finally {
      this.saving = false;
    }
  }

  render() {
    const comp = this.overview?.active_comparison;
    if (!comp) {
      clearEl(
        this.root,
        el(
          "div",
          { className: "cmp-card cmp-centered" },
          el(
            "div",
            { className: "cmp-empty-state" },
            svgIcon("swap", 32),
            el("h3", {
              style: { margin: "4px 0 0", fontSize: "16px", color: "var(--os-text)" },
              text: "当前库对尚无选中的映射表对",
            }),
            el("div", {
              style: { fontSize: "13px" },
              text: "可按表名相似度批量匹配表对、导入新版四级库环境 Excel 模板，或用存储过程解析血缘",
            }),
            el(
              "div",
              { style: { display: "flex", gap: "10px", marginTop: "12px", flexWrap: "wrap", justifyContent: "center" } },
              el("button", {
                type: "button",
                className: "mac-btn mac-btn-primary",
                text: "+ 智能匹配 / 添加表对",
                onClick: () => this.onOpenAddPair?.(),
              }),
              el("button", {
                type: "button",
                className: "mac-btn",
                text: "Excel 模板与导入",
                onClick: () => this.onOpenTemplateImport?.(),
              }),
              el("button", {
                type: "button",
                className: "mac-btn mac-btn-ghost",
                text: "存储过程血缘解析",
                onClick: () => this.onGoLineage?.(),
              })
            )
          )
        )
      );
      return;
    }

    const srcP = comp.source_panel || {};
    const tgtP = comp.target_panel || {};
    const tb = comp.table_binding || {};
    const extraSrcTables = Array.from(
      new Set(
        this.rows
          .map((r) =>
            r.source_table_override
              ? `${r.source_schema_override || srcP.schema_name}.${r.source_table_override}`
              : ""
          )
          .filter(Boolean)
      )
    );

    const keyCols = this.rows.filter((r) => r.is_key && r.source_col?.column_name).map((r) => r.source_col.column_name);
    const srcColTotal = (srcP.columns || []).length || this.rows.length + this.unmatchedSrc.length;
    const tgtColTotal = (tgtP.columns || []).length || this.rows.length + this.unmatchedTgt.length;

    // 1. 表对摘要头（干净左对齐 + 关键动作）
    const summaryBar = el(
      "div",
      { className: "cmp-pair-summary" },
      el(
        "div",
        { className: "cmp-pair-summary-endpoints" },
        el(
          "div",
          { className: "cmp-pair-ep" },
          el(
            "div",
            { className: "cmp-ep-kicker" },
            el("span", { text: "来源表" }),
            el("span", { text: srcP.connection_name || this.activeLink?.source_connection_name || "未连" }),
            el("span", { className: "cmp-tabular", text: `· ${srcColTotal} 列` }),
            extraSrcTables.length ? badge(`+${extraSrcTables.length} 多源`, "info") : null
          ),
          el(
            "div",
            { className: "cmp-pair-ep-title" },
            el("span", {
              className: "mono cmp-ep-table",
              title: `${tb.source_schema || srcP.schema_name || ""}.${tb.source_table || srcP.table_name || ""}`,
              text: `${tb.source_schema || srcP.schema_name || ""}.${tb.source_table || srcP.table_name || ""}`.replace(/^\./, ""),
            }),
            srcP.table_comment
              ? el("span", { className: "cmp-ep-comment", title: srcP.table_comment, text: srcP.table_comment })
              : null
          )
        ),
        el("span", { className: "cmp-pair-summary-arrow mono", text: "──▶" }),
        el(
          "div",
          { className: "cmp-pair-ep" },
          el(
            "div",
            { className: "cmp-ep-kicker" },
            el("span", { text: "目标表" }),
            el("span", { text: tgtP.connection_name || this.activeLink?.target_connection_name || "未连" }),
            el("span", { className: "cmp-tabular", text: `· ${tgtColTotal} 列` })
          ),
          el(
            "div",
            { className: "cmp-pair-ep-title" },
            el("span", {
              className: "mono cmp-ep-table",
              title: `${tb.target_schema || tgtP.schema_name || ""}.${tb.target_table || tgtP.table_name || ""}`,
              text: `${tb.target_schema || tgtP.schema_name || ""}.${tb.target_table || tgtP.table_name || ""}`.replace(/^\./, ""),
            }),
            tgtP.table_comment
              ? el("span", { className: "cmp-ep-comment", title: tgtP.table_comment, text: tgtP.table_comment })
              : null
          )
        )
      ),
      el(
        "div",
        { className: "cmp-pair-summary-actions" },
        el("span", {
          className: "cmp-key-pill mono",
          title: keyCols.length ? `数据核对主键：${keyCols.join(", ")}` : "点击表内行首钥匙图标设定主键",
          text: keyCols.length ? `主键: ${keyCols.join(", ")}` : "未设主键",
        }),
        this.unmatchedSrc.length > 0 && this.unmatchedTgt.length > 0
          ? el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm cmp-smart-match-btn",
              text: `智能配对字段 (${Math.min(this.unmatchedSrc.length, this.unmatchedTgt.length)})`,
              onClick: () => this.openSmartColumnMatchDialog(),
            })
          : null,
        tb.std_table_key
          ? el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm mac-btn-ghost",
              title: "编辑该表对的 Schema、表名或表级过滤条件",
              text: "编辑表对",
              onClick: () =>
                openTablePairEditModal({
                  tableBinding: tb,
                  onSaved: () => this.onReloadCurrent?.(),
                }),
            })
          : null,
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm mac-btn-primary",
          text: "去核对数据 →",
          onClick: () => this.onGoReconcile?.(),
        })
      )
    );

    // 2. 统计与状态筛选胶囊 + 扩展列开关
    const counts = {
      ALL: this.rows.length + this.unmatchedSrc.length + this.unmatchedTgt.length,
      MAPPED: this.rows.length,
      ALERT: 0,
      TYPE_CONV: 0,
      ONLY_SRC: this.unmatchedSrc.length,
      ONLY_TGT: this.unmatchedTgt.length,
      MIGRATION: 0,
      STD_BOUND: 0,
      HAS_TX: 0,
    };
    for (const r of this.rows) {
      const cc = r.cross_compat || {};
      if (cc.capacity_status === "INSUFFICIENT" || cc.capacity_status === "RISK") counts.ALERT += 1;
      if (cc.has_type_conversion) counts.TYPE_CONV += 1;
      if (r.target_needs_migration) counts.MIGRATION += 1;
      if (r.source_std_code || r.target_std_code) counts.STD_BOUND += 1;
      if (r.transform_expr) counts.HAS_TX += 1;
    }

    const filterOpts = [
      { id: "ALL", label: `全部 ${counts.ALL}` },
      { id: "MAPPED", label: `已映射 ${counts.MAPPED}` },
      ...(counts.ALERT > 0 ? [{ id: "ALERT", label: `结构告警 ${counts.ALERT}`, tone: "danger" }] : []),
      ...(counts.TYPE_CONV > 0 ? [{ id: "TYPE_CONV", label: `类型转换 ${counts.TYPE_CONV}`, tone: "info" }] : []),
      ...(counts.ONLY_SRC > 0 ? [{ id: "ONLY_SRC", label: `仅源表 ${counts.ONLY_SRC}`, tone: "warn" }] : []),
      ...(counts.ONLY_TGT > 0 ? [{ id: "ONLY_TGT", label: `仅目标 ${counts.ONLY_TGT}`, tone: "warn" }] : []),
      ...(counts.MIGRATION > 0 ? [{ id: "MIGRATION", label: `待贯标 ${counts.MIGRATION}`, tone: "warn" }] : []),
    ];

    if (!filterOpts.some((f) => f.id === this.filter)) {
      this.filter = "ALL";
    }

    this.colSearchInput.value = this.keyword;

    const filterRow = el(
      "div",
      { className: "cmp-filter-row" },
      el(
        "div",
        { className: "cmp-pills" },
        ...filterOpts.map((f) =>
          el("button", {
            type: "button",
            className: `cmp-pill-btn ${f.tone ? `is-tone-${f.tone}` : ""} ${this.filter === f.id ? "is-active" : ""}`,
            text: f.label,
            onClick: () => {
              this.filter = f.id;
              this.inlinePair = null;
              this.render();
            },
          })
        )
      ),
      el(
        "div",
        { className: "cmp-filter-right" },
        this.colSearchInput,
        el(
          "div",
          { className: "cmp-col-toggles" },
          el("span", { className: "cmp-group-sub", style: { marginTop: "0" }, text: "扩展列:" }),
          el(
            "label",
            { className: "cmp-col-toggle-lbl" },
            el("input", {
              type: "checkbox",
              checked: this.showStandards,
              onChange: (e) => {
                this.showStandards = e.target.checked;
                this._renderTableBody();
              },
            }),
            el("span", { text: counts.STD_BOUND > 0 ? `数据标准 (${counts.STD_BOUND})` : "数据标准" })
          ),
          el(
            "label",
            { className: "cmp-col-toggle-lbl" },
            el("input", {
              type: "checkbox",
              checked: this.showTransform,
              onChange: (e) => {
                this.showTransform = e.target.checked;
                this._renderTableBody();
              },
            }),
            el("span", { text: counts.HAS_TX > 0 ? `加工逻辑 (${counts.HAS_TX})` : "加工逻辑" })
          )
        )
      )
    );

    // 3. 渲染一体化 Diff 对照表
    this._renderTableBody();

    // 4. 底部安静次要联动入口
    const linkFooter = el(
      "div",
      { className: "cmp-diff-footer" },
      el("span", {
        className: "cmp-group-sub",
        style: { marginTop: "0" },
        text: "点击行首钥匙图标设定核对主键；未映射半边行可直接在空侧点击选择对应字段。",
      }),
      el(
        "div",
        { style: { display: "flex", gap: "8px", alignItems: "center" } },
        counts.MIGRATION > 0
          ? el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm",
              text: "推送待贯标 → 数据标准",
              onClick: async () => {
                try {
                  const res = await comparatorApi.pushToMigrator({ std_table_key: this.activeTableKey });
                  Toast.success(res.message || "已推送至数据标准贯标队列");
                  store.openApp("standard", { mode: "migrator", subMode: "queue" });
                } catch (err) {
                  Toast.error(err.message);
                }
              },
            })
          : null,
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm mac-btn-ghost",
          text: "送入多邻国 →",
          onClick: () =>
            store.openApp("polyglot", {
              mode: "dialect",
              connectionId: srcP.connection_id || "",
              schemaName: tb.source_schema || srcP.schema_name || "",
              tableName: tb.source_table || srcP.table_name || "",
            }),
        })
      )
    );

    clearEl(this.root, summaryBar, filterRow, this.tableMount, linkFooter);
  }

  _renderTableBody() {
    const comp = this.overview?.active_comparison;
    if (!comp) return;
    const srcP = comp.source_panel || {};
    const tgtP = comp.target_panel || {};
    const tb = comp.table_binding || {};

    const kwLow = this.keyword.trim().toLowerCase();
    const unified = [];

    for (const r of this.rows) {
      const cc = r.cross_compat || {};
      if (this.filter === "ALERT" && cc.capacity_status !== "INSUFFICIENT" && cc.capacity_status !== "RISK") continue;
      if (this.filter === "TYPE_CONV" && !cc.has_type_conversion) continue;
      if (this.filter === "MIGRATION" && !r.target_needs_migration) continue;
      if (this.filter === "ONLY_SRC" || this.filter === "ONLY_TGT") continue;
      if (kwLow) {
        const hay = [
          r.source_col?.column_name,
          r.source_col?.data_type,
          r.source_col?.column_comment,
          r.target_col?.column_name,
          r.target_col?.data_type,
          r.target_col?.column_comment,
          r.source_table_override,
          r.transform_expr,
          r.source_std_code,
          r.target_std_code,
          r.target_std?.cn_name,
        ]
          .join(" ")
          .toLowerCase();
        if (!hay.includes(kwLow)) continue;
      }
      unified.push({ kind: "mapped", data: r });
    }

    if (this.filter === "ALL" || this.filter === "ONLY_SRC") {
      for (const c of this.unmatchedSrc) {
        if (kwLow && !`${c.column_name} ${c.data_type} ${c.column_comment}`.toLowerCase().includes(kwLow)) continue;
        unified.push({ kind: "only_src", data: c });
      }
    }

    if (this.filter === "ALL" || this.filter === "ONLY_TGT") {
      for (const c of this.unmatchedTgt) {
        if (kwLow && !`${c.column_name} ${c.data_type} ${c.column_comment}`.toLowerCase().includes(kwLow)) continue;
        unified.push({ kind: "only_tgt", data: c });
      }
    }

    const srcRef = `${tb.source_schema || srcP.schema_name || ""}.${tb.source_table || srcP.table_name || ""}`.replace(/^\./, "");
    const tgtRef = `${tb.target_schema || tgtP.schema_name || ""}.${tb.target_table || tgtP.table_name || ""}`.replace(/^\./, "");
    const totalCols = 9 + (this.showStandards ? 1 : 0) + (this.showTransform ? 1 : 0);

    const thead = el(
      "thead",
      {},
      el(
        "tr",
        { className: "cmp-dt-group-head" },
        el("th", { rowspan: "2", className: "cmp-dt-key-col", title: "全量核对对齐键", text: "键" }),
        el(
          "th",
          { colspan: "3", className: "cmp-dt-seam-left" },
          el("span", { className: "cmp-dt-side-tag is-src", text: "来源表" }),
          el("span", { className: "mono cmp-dt-side-ref", text: srcRef })
        ),
        el("th", { rowspan: "2", className: "cmp-dt-diag-col cmp-dt-seam-left cmp-dt-seam-right", text: "结构诊断" }),
        el(
          "th",
          { colspan: "3" },
          el("span", { className: "cmp-dt-side-tag is-tgt", text: "目标表" }),
          el("span", { className: "mono cmp-dt-side-ref", text: tgtRef })
        ),
        this.showStandards ? el("th", { rowspan: "2", className: "cmp-dt-std-col cmp-dt-seam-left", text: "数据标准" }) : null,
        this.showTransform ? el("th", { rowspan: "2", className: "cmp-dt-tx-col cmp-dt-seam-left", text: "加工逻辑" }) : null,
        el("th", { rowspan: "2", className: "cmp-dt-act-col cmp-dt-seam-left", text: "操作" })
      ),
      el(
        "tr",
        { className: "cmp-dt-col-head" },
        el("th", { className: "cmp-dt-seam-left cmp-dt-name-col", text: "字段名" }),
        el("th", { className: "cmp-dt-type-col", text: "数据类型" }),
        el("th", { className: "cmp-dt-comm-col", text: "字段注释" }),
        el("th", { className: "cmp-dt-name-col", text: "字段名" }),
        el("th", { className: "cmp-dt-type-col", text: "数据类型" }),
        el("th", { className: "cmp-dt-comm-col", text: "字段注释" })
      )
    );

    const tbody = el(
      "tbody",
      {},
      ...(unified.length
        ? unified.map((u) => (u.kind === "mapped" ? this._renderMappedRow(u.data) : this._renderUnmatchedRow(u)))
        : [
            el(
              "tr",
              {},
              el("td", {
                colspan: String(totalCols),
                className: "cmp-empty-state",
                style: { padding: "36px 16px" },
                text: "当前筛选条件下暂无字段",
              })
            ),
          ])
    );

    clearEl(this.tableMount, el("div", { className: "cmp-diff-scroll" }, el("table", { className: "cmp-diff-table" }, thead, tbody)));
  }

  _renderMappedRow(row) {
    const sc = row.source_col || {};
    const tc = row.target_col || {};
    const cc = row.cross_compat || {};

    const isInsufficient = cc.applicable && cc.capacity_status === "INSUFFICIENT";
    const isRisk = cc.applicable && cc.capacity_status === "RISK";
    const isConv = cc.applicable && Boolean(cc.has_type_conversion);

    const sCommNorm = normalizeComm(sc.column_comment);
    const tCommNorm = normalizeComm(tc.column_comment);
    const commDiff = Boolean(sCommNorm && tCommNorm && sCommNorm !== tCommNorm);

    const diagTooltip = [cc.capacity_detail, cc.type_conv_detail].filter(Boolean).join(" · ");

    let diagNode = el("span", { className: "cmp-diag-clean", text: "✓ 一致" });
    let diagTdCls = "cmp-dt-diag-col cmp-dt-seam-left cmp-dt-seam-right";
    let srcTypeCls = "mono cmp-dt-type-cell";
    let tgtTypeCls = "mono cmp-dt-type-cell";

    if (isInsufficient) {
      diagNode = badge(cc.capacity_short || "截断风险", "danger");
      diagTdCls += " is-cell-danger";
      srcTypeCls += " is-cell-danger";
      tgtTypeCls += " is-cell-danger is-text-danger";
    } else if (isRisk) {
      diagNode = badge(cc.capacity_short || "精度风险", "warn");
      diagTdCls += " is-cell-warn";
      srcTypeCls += " is-cell-warn";
      tgtTypeCls += " is-cell-warn is-text-warn";
    } else if (isConv) {
      diagNode = badge(cc.type_conv_short || "类型转换", "info");
      tgtTypeCls += " is-cell-info";
    }

    const commTdCls = `cmp-dt-comm-cell${commDiff ? " is-cell-warn" : ""}`;
    const stdCode = row.target_std_code || row.source_std_code || "";
    const stdBrief = row.target_std || row.source_std || null;

    const stdTd = this.showStandards
      ? el(
          "td",
          { className: "cmp-dt-seam-left cmp-dt-std-cell" },
          el(
            "button",
            {
              type: "button",
              className: "cmp-std-pick-btn",
              title: "点击关联或修改数据标准",
              onClick: () =>
                openOptionalStandardModal({
                  currentCode: stdCode,
                  onPick: (code, pickedItem) => {
                    const nextCode = String(code || "");
                    if (nextCode === stdCode) return;
                    const before = this._snapshotState();
                    row.source_std_code = nextCode;
                    row.target_std_code = nextCode;
                    row.target_std = pickedItem
                      ? { std_code: pickedItem.std_code, cn_name: pickedItem.cn_name, resolved_type: pickedItem.data_format || "" }
                      : null;
                    this._markDirty();
                    const after = this._snapshotState();
                    this._pushMappingUndo({
                      title: nextCode ? "关联字段数据标准" : "移除字段数据标准",
                      details: [
                        {
                          label: `${sc.column_name || "—"} ↔ ${tc.column_name || "—"}`,
                          before: stdCode || "无",
                          after: nextCode || "无",
                          tone: "accent",
                        },
                      ],
                      before,
                      after,
                    });
                  },
                }),
            },
            stdCode
              ? el(
                  "div",
                  { style: { width: "100%" } },
                  el(
                    "div",
                    { style: { display: "flex", alignItems: "center", justifyContent: "space-between", gap: "6px" } },
                    el("span", { className: "mono", style: { fontWeight: "600", fontSize: "12px" }, text: stdCode }),
                    row.target_needs_migration ? badge("待贯标", "warn") : badge("已落标", "success")
                  ),
                  stdBrief
                    ? el("div", {
                        className: "cmp-dt-sub-line",
                        text: [stdBrief.cn_name, stdBrief.resolved_type].filter(Boolean).join(" · "),
                      })
                    : null
                )
              : el("span", { className: "cmp-dt-muted-link", text: "+ 关联数标" })
          )
        )
      : null;

    const txTd = this.showTransform
      ? el(
          "td",
          { className: "cmp-dt-seam-left mono cmp-dt-tx-cell", title: row.transform_expr || "点击右侧规则按钮编辑" },
          el("span", { text: row.transform_expr || "—" })
        )
      : null;

    return el(
      "tr",
      { className: `cmp-dt-row ${row.ignore_in_data_diff ? "is-ignored" : ""}` },
      el(
        "td",
        { className: "cmp-dt-key-col" },
        el(
          "button",
          {
            type: "button",
            className: `cmp-key-toggle ${row.is_key ? "is-key" : ""}`,
            title: row.is_key ? "取消核对对齐键" : "设为核对对齐键 (PK/业务键)",
            onClick: () => {
              const before = this._snapshotState();
              const prevKey = Boolean(row.is_key);
              row.is_key = !prevKey;
              this._markDirty();
              const after = this._snapshotState();
              this._pushMappingUndo({
                title: row.is_key ? "设为核对主键" : "取消核对主键",
                details: [
                  {
                    label: `${sc.column_name || "—"} ↔ ${tc.column_name || "—"}`,
                    before: prevKey ? "对齐键" : "普通列",
                    after: row.is_key ? "对齐键" : "普通列",
                    tone: "accent",
                  },
                ],
                before,
                after,
              });
            },
          },
          svgIcon("key", 13)
        )
      ),
      el(
        "td",
        { className: "cmp-dt-seam-left cmp-dt-name-cell" },
        el("div", { className: "mono cmp-dt-col-name", title: sc.column_name || "", text: sc.column_name || "—" }),
        row.source_table_override
          ? el("div", {
              className: "mono cmp-dt-multi-src",
              text: `来自 ${row.source_schema_override ? `${row.source_schema_override}.` : ""}${row.source_table_override}`,
            })
          : null
      ),
      el("td", { className: srcTypeCls, title: sc.data_type || "", text: sc.data_type || "—" }),
      el("td", { className: commTdCls, title: sc.column_comment || "", text: sc.column_comment || "—" }),
      el(
        "td",
        { className: diagTdCls, title: diagTooltip },
        el(
          "div",
          { className: "cmp-dt-diag-inner" },
          diagNode,
          row.ignore_in_data_diff ? el("span", { className: "cmp-dt-ignore-tag", text: "忽略核对" }) : null
        )
      ),
      el(
        "td",
        { className: "cmp-dt-name-cell" },
        el("div", { className: "mono cmp-dt-col-name", title: tc.column_name || "", text: tc.column_name || "—" })
      ),
      el("td", { className: tgtTypeCls, title: diagTooltip || tc.data_type || "", text: tc.data_type || "—" }),
      el("td", { className: commTdCls, title: tc.column_comment || "", text: tc.column_comment || "—" }),
      stdTd,
      txTd,
      el(
        "td",
        { className: "cmp-dt-seam-left cmp-dt-act-col" },
        el(
          "div",
          { className: "cmp-row-actions" },
          el(
            "button",
            {
              type: "button",
              className: "cmp-icon-btn",
              title: "编辑字段规则 / 加工逻辑 / 数据标准",
              onClick: () =>
                openColumnRuleModal({
                  row,
                  onSave: (upd) => {
                    const pairLabel = `${sc.column_name || "—"} ↔ ${tc.column_name || "—"}`;
                    const details = [];
                    if (Boolean(row.is_key) !== Boolean(upd.is_key)) {
                      details.push({
                        label: `${pairLabel} · 对齐键`,
                        before: row.is_key ? "对齐键" : "普通列",
                        after: upd.is_key ? "对齐键" : "普通列",
                        tone: "accent",
                      });
                    }
                    if (Boolean(row.ignore_in_data_diff) !== Boolean(upd.ignore_in_data_diff)) {
                      details.push({
                        label: `${pairLabel} · 核对策略`,
                        before: row.ignore_in_data_diff ? "忽略核对" : "参与核对",
                        after: upd.ignore_in_data_diff ? "忽略核对" : "参与核对",
                        tone: "warn",
                      });
                    }
                    if ((row.transform_expr || "") !== (upd.transform_expr || "")) {
                      details.push({
                        label: `${pairLabel} · 加工逻辑`,
                        before: row.transform_expr || "无",
                        after: upd.transform_expr || "无",
                        tone: "neutral",
                      });
                    }
                    const prevStd = row.target_std_code || row.source_std_code || "";
                    const nextStd = upd.target_std_code || upd.source_std_code || "";
                    if (prevStd !== nextStd) {
                      details.push({
                        label: `${pairLabel} · 数据标准`,
                        before: prevStd || "无",
                        after: nextStd || "无",
                        tone: "accent",
                      });
                    }
                    const prevOverride = [row.source_schema_override, row.source_table_override].filter(Boolean).join(".");
                    const nextOverride = [upd.source_schema_override, upd.source_table_override].filter(Boolean).join(".");
                    if (prevOverride !== nextOverride) {
                      details.push({
                        label: `${pairLabel} · 多源表`,
                        before: prevOverride || "主来源表",
                        after: nextOverride || "主来源表",
                        tone: "neutral",
                      });
                    }
                    if (!details.length) return;
                    const prevIgnore = Boolean(row.ignore_in_data_diff);
                    const prevKey = Boolean(row.is_key);
                    const before = this._snapshotState();
                    Object.assign(row, upd);
                    this._markDirty();
                    const after = this._snapshotState();
                    let title = "编辑字段映射规则";
                    if (details.length === 1 && prevIgnore !== Boolean(upd.ignore_in_data_diff)) {
                      title = upd.ignore_in_data_diff ? "忽略字段数据核对" : "恢复字段数据核对";
                    } else if (details.length === 1 && prevKey !== Boolean(upd.is_key)) {
                      title = upd.is_key ? "设为核对主键" : "取消核对主键";
                    }
                    this._pushMappingUndo({ title, details, before, after });
                  },
                }),
            },
            svgIcon("settings", 13)
          ),
          el(
            "button",
            {
              type: "button",
              className: "cmp-icon-btn",
              title: "解除配对",
              onClick: () => {
                const before = this._snapshotState();
                this.rows = this.rows.filter((x) => x !== row);
                if (row.source_col) this.unmatchedSrc.unshift(row.source_col);
                if (row.target_col) this.unmatchedTgt.unshift(row.target_col);
                this._markDirty();
                const after = this._snapshotState();
                this._pushMappingUndo({
                  title: "解除字段配对",
                  details: [
                    {
                      label: `${sc.column_name || "—"} ↔ ${tc.column_name || "—"}`,
                      before: "已配对",
                      after: "未配对",
                      tone: "warn",
                    },
                  ],
                  before,
                  after,
                });
              },
            },
            svgIcon("unlink", 13)
          )
        )
      )
    );
  }

  _renderUnmatchedRow(u) {
    const isSrc = u.kind === "only_src";
    const col = u.data;
    const side = isSrc ? "source" : "target";
    const oppList = isSrc ? this.unmatchedTgt : this.unmatchedSrc;
    const isPicking =
      this.inlinePair &&
      this.inlinePair.side === side &&
      String(this.inlinePair.colName || "").toLowerCase() === String(col.column_name || "").toLowerCase();

    const pickBtn = el("button", {
      type: "button",
      className: "cmp-inline-pick-btn",
      disabled: oppList.length === 0,
      text: oppList.length
        ? `+ 选择对应${isSrc ? "目标" : "来源"}字段 ▾`
        : `无剩余未配对${isSrc ? "目标" : "来源"}字段`,
      onClick: (e) => {
        e.stopPropagation();
        if (isPicking) {
          this.inlinePair = null;
        } else {
          this.inlinePair = { side, colName: col.column_name };
          this.inlineSearch = "";
        }
        this._renderTableBody();
      },
    });

    let popNode = null;
    if (isPicking && oppList.length) {
      const scored = oppList
        .map((cand) => ({
          cand,
          score: isSrc ? quickColSimilarity(col, cand) : quickColSimilarity(cand, col),
        }))
        .sort((a, b) => b.score - a.score || String(a.cand.column_name).localeCompare(String(b.cand.column_name)));

      const listMount = el("div", { className: "cmp-inline-pop-list" });
      const fillPop = (q) => {
        const ql = String(q || "").trim().toLowerCase();
        const filtered = scored.filter(
          (x) => !ql || `${x.cand.column_name} ${x.cand.data_type} ${x.cand.column_comment}`.toLowerCase().includes(ql)
        );
        if (!filtered.length) {
          clearEl(listMount, el("div", { className: "cmp-group-sub", style: { textAlign: "center", padding: "12px" }, text: "无匹配字段" }));
          return;
        }
        clearEl(
          listMount,
          ...filtered.map(({ cand, score }) =>
            el(
              "button",
              {
                type: "button",
                className: "cmp-inline-pop-item",
                onClick: (e) => {
                  e.stopPropagation();
                  const before = this._snapshotState();
                  this.inlinePair = null;
                  const srcCol = isSrc ? col : cand;
                  const tgtCol = isSrc ? cand : col;
                  this._pairColumns(srcCol, tgtCol, { lineageSource: "manual" });
                  this._markDirty();
                  const after = this._snapshotState();
                  this._pushMappingUndo({
                    title: "行内配对字段",
                    details: [
                      {
                        label: `${srcCol.column_name} ↔ ${tgtCol.column_name}`,
                        before: "未配对",
                        after: "手动配对",
                        tone: "accent",
                      },
                    ],
                    before,
                    after,
                  });
                  Toast.success(`已配对：${srcCol.column_name} ↔ ${tgtCol.column_name}`);
                },
              },
              el(
                "div",
                { style: { minWidth: "0", flex: "1" } },
                el("div", { className: "mono", style: { fontSize: "12px", fontWeight: "600" }, text: cand.column_name }),
                el("div", {
                  className: "cmp-dt-sub-line mono",
                  text: [cand.data_type, cand.column_comment].filter(Boolean).join(" · ") || "—",
                })
              ),
              badge(`${score}%`, score >= 70 ? "success" : score >= 50 ? "warn" : "neutral")
            )
          )
        );
      };

      const searchEl = el("input", {
        className: "mac-input input-xs",
        type: "search",
        placeholder: "按相似度排序，输入筛选...",
        value: this.inlineSearch,
        onClick: (e) => e.stopPropagation(),
        onInput: (e) => {
          this.inlineSearch = e.target.value;
          fillPop(this.inlineSearch);
        },
      });
      fillPop(this.inlineSearch);

      popNode = el(
        "div",
        {
          className: "cmp-inline-pop",
          onClick: (e) => e.stopPropagation(),
        },
        searchEl,
        listMount
      );
      setTimeout(() => searchEl.focus?.(), 0);
    }

    const slotCell = el(
      "td",
      { colspan: "3", className: isSrc ? "" : "cmp-dt-seam-left" },
      el("div", { className: "cmp-inline-pair-wrap" }, pickBtn, popNode)
    );

    const stdTd = this.showStandards ? el("td", { className: "cmp-dt-seam-left cmp-dt-muted-cell", text: "—" }) : null;
    const txTd = this.showTransform ? el("td", { className: "cmp-dt-seam-left cmp-dt-muted-cell", text: "—" }) : null;

    return el(
      "tr",
      { className: "cmp-dt-row is-unmatched" },
      el("td", { className: "cmp-dt-key-col cmp-dt-muted-cell", text: "—" }),
      isSrc
        ? [
            el("td", { className: "cmp-dt-seam-left cmp-dt-name-cell" }, el("div", { className: "mono cmp-dt-col-name", text: col.column_name || "—" })),
            el("td", { className: "mono cmp-dt-type-cell", text: col.data_type || "—" }),
            el("td", { className: "cmp-dt-comm-cell", title: col.column_comment || "", text: col.column_comment || "—" }),
            el("td", { className: "cmp-dt-diag-col cmp-dt-seam-left cmp-dt-seam-right" }, badge("仅源表", "warn")),
            slotCell,
          ]
        : [
            slotCell,
            el("td", { className: "cmp-dt-diag-col cmp-dt-seam-left cmp-dt-seam-right" }, badge("仅目标", "neutral")),
            el("td", { className: "cmp-dt-name-cell" }, el("div", { className: "mono cmp-dt-col-name", text: col.column_name || "—" })),
            el("td", { className: "mono cmp-dt-type-cell", text: col.data_type || "—" }),
            el("td", { className: "cmp-dt-comm-cell", title: col.column_comment || "", text: col.column_comment || "—" }),
          ],
      stdTd,
      txTd,
      el("td", { className: "cmp-dt-seam-left cmp-dt-act-col cmp-dt-muted-cell", text: "—" })
    );
  }
}
