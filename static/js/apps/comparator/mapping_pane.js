/**
 * Data.O.G v5.0.0「数据比对」Tab 1：映射与结构 (mapping_pane.js)
 * Apple HIG 极简直连映射矩阵：
 *   来源字段 (含主键切换与 N:1 多源标记) ──▶ 结构与映射诊断中枢 (容量/类型 + 可选数标) ──▶ 目标字段
 * 未匹配字段按需展开配对抽屉，支持智能自动配对与点选直连，零强制数标束缚。
 */

import { badge, clearEl, el, svgIcon } from "../../core/dom.js";
import { store } from "../../core/state.js";
import { analyzeCrossColumnCompat } from "../../core/type_compat.js";
import { Toast } from "../../ui/toast.js";
import { comparatorApi } from "./api.js";
import { openColumnRuleModal, openOptionalStandardModal } from "./modals.js";

const ORIGIN_LABELS = {
  manual: "直连",
  auto_name: "同名",
  auto_comment: "同注",
  standard: "数标",
  excel: "Excel",
  code_ai: "AI血缘",
  goal_ai: "Goal",
};

export class MappingStructurePane {
  constructor({ onDirtyChange = null, onSaved = null, onGoReconcile = null, onGoLineage = null, onOpenAddPair = null } = {}) {
    this.onDirtyChange = onDirtyChange;
    this.onSaved = onSaved;
    this.onGoReconcile = onGoReconcile;
    this.onGoLineage = onGoLineage;
    this.onOpenAddPair = onOpenAddPair;

    this.overview = null;
    this.activeLink = null;
    this.activeTableKey = "";
    this.rows = []; // editable mapped rows
    this.unmatchedSrc = [];
    this.unmatchedTgt = [];
    this.filter = "ALL"; // ALL | INSUFFICIENT | RISK | TYPE_CONV | MIGRATION
    this.keyword = "";
    this.showStandards = false;
    this.drawerOpen = false;
    this.selectedSrcCand = null;
    this.selectedTgtCand = null;
    this.dirty = false;
    this.saving = false;

    this.root = el("div", { className: "cmp-wide" });
  }

  hydrate({ overview, activeLink, activeTableKey }) {
    this.overview = overview;
    this.activeLink = activeLink;
    this.activeTableKey = activeTableKey || overview?.active_table_key || "";
    this.dirty = false;
    this.selectedSrcCand = null;
    this.selectedTgtCand = null;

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
    let anyStd = false;

    for (const dr of dualRows) {
      if (dr.source_std_code || dr.target_std_code) anyStd = true;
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
    // 仅在工作区存在数标绑定时自动开启轻标签显示，无数标时零干扰
    this.showStandards = anyStd;
    this.drawerOpen = mapped.length === 0 && (uSrc.length > 0 || uTgt.length > 0);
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

  async runSmartAutoPair() {
    if (!this.unmatchedSrc.length || !this.unmatchedTgt.length) {
      Toast.info("当前没有待配对的未匹配字段");
      return;
    }
    try {
      const res = await comparatorApi.autoMatchColumns({
        source_columns: this.unmatchedSrc,
        target_columns: this.unmatchedTgt,
        existing_pairs: [],
      });
      const matched = res.pairings || [];
      if (!matched.length) {
        Toast.info("未发现新的同名或同注释可配对字段，可在下方展开栏点选直连");
        this.drawerOpen = true;
        this.render();
        return;
      }
      const srcMap = new Map(this.unmatchedSrc.map((c) => [c.column_name.toLowerCase(), c]));
      const tgtMap = new Map(this.unmatchedTgt.map((c) => [c.column_name.toLowerCase(), c]));
      const usedS = new Set();
      const usedT = new Set();
      for (const m of matched) {
        const sc = srcMap.get(String(m.source_col || "").toLowerCase());
        const tc = tgtMap.get(String(m.target_col || "").toLowerCase());
        if (!sc || !tc) continue;
        usedS.add(sc.column_name.toLowerCase());
        usedT.add(tc.column_name.toLowerCase());
        const row = {
          row_id: `auto_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
          paired: true,
          source_col: sc,
          target_col: tc,
          source_std_code: m.source_std_code || "",
          target_std_code: m.target_std_code || "",
          source_schema_override: "",
          source_table_override: "",
          transform_expr: "",
          lineage_source: m.lineage_source || "auto_name",
          is_key: Boolean(m.is_key),
          ignore_in_data_diff: false,
          confidence: m.confidence || 0.9,
        };
        this._recomputeCompat(row);
        this.rows.push(row);
      }
      this.unmatchedSrc = this.unmatchedSrc.filter((c) => !usedS.has(c.column_name.toLowerCase()));
      this.unmatchedTgt = this.unmatchedTgt.filter((c) => !usedT.has(c.column_name.toLowerCase()));
      Toast.success(`已智能配对 ${usedS.size} 对字段`);
      this._markDirty();
    } catch (err) {
      Toast.error(err.message);
    }
  }

  _tryPairSelectedCandidates() {
    if (!this.selectedSrcCand || !this.selectedTgtCand) return;
    const sc = this.selectedSrcCand;
    const tc = this.selectedTgtCand;
    const row = {
      row_id: `man_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
      paired: true,
      source_col: sc,
      target_col: tc,
      source_std_code: "",
      target_std_code: "",
      source_schema_override: "",
      source_table_override: "",
      transform_expr: "",
      lineage_source: "manual",
      is_key: Boolean(sc.is_key || tc.is_key),
      ignore_in_data_diff: false,
      confidence: 1.0,
    };
    this._recomputeCompat(row);
    this.rows.push(row);
    this.unmatchedSrc = this.unmatchedSrc.filter((c) => c.column_name !== sc.column_name);
    this.unmatchedTgt = this.unmatchedTgt.filter((c) => c.column_name !== tc.column_name);
    this.selectedSrcCand = null;
    this.selectedTgtCand = null;
    this._markDirty();
  }

  async savePairings() {
    const comp = this.overview?.active_comparison;
    if (!comp || this.saving) return;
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

      const keyColumns = this.rows.filter((r) => r.is_key && r.source_col?.column_name).map((r) => r.source_col.column_name);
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
      this.dirty = false;
      this.onDirtyChange?.(false);
      Toast.success("映射关系已保存");
      this.onSaved?.(res);
    } catch (err) {
      Toast.error(err.message);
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
            el("h3", { style: { margin: "4px 0 0", fontSize: "16px", color: "var(--os-text)" }, text: "选择或创建一对映射表" }),
            el("div", { style: { fontSize: "13px" }, text: "支持无数据标准直连配对、Excel 批量导入或上传存储过程由 AI 解析血缘" }),
            el(
              "div",
              { style: { display: "flex", gap: "10px", marginTop: "10px" } },
              el("button", {
                type: "button",
                className: "mac-btn mac-btn-primary",
                text: "+ 添加映射表对",
                onClick: () => this.onOpenAddPair?.(),
              }),
              el("button", {
                type: "button",
                className: "mac-btn",
                text: "从 Excel / 存储过程导入",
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
    const isSameDb = this.activeLink?.link_mode === "same_db";
    const extraSrcTables = Array.from(
      new Set(
        this.rows
          .map((r) => (r.source_table_override ? `${r.source_schema_override || srcP.schema_name}.${r.source_table_override}` : ""))
          .filter(Boolean)
      )
    );

    // 1. 端点视觉卡片
    const endpointStrip = el(
      "div",
      { className: "cmp-endpoint-strip" },
      el(
        "div",
        { className: "cmp-ep-side" },
        el(
          "div",
          { className: "cmp-ep-kicker" },
          el("span", { text: "来源表" }),
          badge(srcP.db_type || "未连", srcP.configured ? "info" : "neutral"),
          extraSrcTables.length ? badge(`+${extraSrcTables.length} 多源表`, "info") : null
        ),
        el("div", { className: "cmp-ep-table", text: `${tb.source_schema || srcP.schema_name || ""}.${tb.source_table || srcP.table_name || ""}`.replace(/^\./, "") }),
        el("div", { className: "cmp-group-sub", text: `${srcP.connection_name || "未绑定连接"} · ${(srcP.columns || []).length} 列` })
      ),
      el(
        "div",
        { className: "cmp-ep-bridge" },
        badge(isSameDb ? "同库上下游" : "跨库映射", isSameDb ? "info" : "neutral"),
        el("div", { className: "cmp-ep-arrow", text: "───▶" }),
        el("div", { className: "cmp-group-sub cmp-tabular", text: `${this.rows.length} 对已映射` })
      ),
      el(
        "div",
        { className: "cmp-ep-side is-right" },
        el(
          "div",
          { className: "cmp-ep-kicker" },
          badge(tgtP.db_type || "未连", tgtP.configured ? "info" : "neutral"),
          el("span", { text: "目标表" })
        ),
        el("div", { className: "cmp-ep-table", text: `${tb.target_schema || tgtP.schema_name || ""}.${tb.target_table || tgtP.table_name || ""}`.replace(/^\./, "") }),
        el("div", { className: "cmp-group-sub", text: `${tgtP.connection_name || "未绑定连接"} · ${(tgtP.columns || []).length} 列` })
      )
    );

    // 2. 筛选胶囊与操作栏
    const counts = { ALL: this.rows.length, INSUFFICIENT: 0, RISK: 0, TYPE_CONV: 0, MIGRATION: 0 };
    for (const r of this.rows) {
      const cc = r.cross_compat || {};
      if (cc.capacity_status === "INSUFFICIENT") counts.INSUFFICIENT++;
      if (cc.capacity_status === "RISK") counts.RISK++;
      if (cc.has_type_conversion) counts.TYPE_CONV++;
      if (r.target_needs_migration) counts.MIGRATION++;
    }

    const filterOpts = [
      { id: "ALL", label: `全部 (${counts.ALL})` },
      ...(counts.INSUFFICIENT > 0 ? [{ id: "INSUFFICIENT", label: `容量不足 (${counts.INSUFFICIENT})` }] : []),
      ...(counts.RISK > 0 ? [{ id: "RISK", label: `精度风险 (${counts.RISK})` }] : []),
      ...(counts.TYPE_CONV > 0 ? [{ id: "TYPE_CONV", label: `类型转换 (${counts.TYPE_CONV})` }] : []),
      ...(counts.MIGRATION > 0 ? [{ id: "MIGRATION", label: `待贯标 (${counts.MIGRATION})` }] : []),
    ];

    const filterRow = el(
      "div",
      { className: "cmp-filter-row" },
      el(
        "div",
        { className: "cmp-pills" },
        ...filterOpts.map((f) =>
          el("button", {
            type: "button",
            className: `cmp-pill-btn ${this.filter === f.id ? "is-active" : ""}`,
            text: f.label,
            onClick: () => {
              this.filter = f.id;
              this.render();
            },
          })
        )
      ),
      el(
        "div",
        { style: { display: "flex", alignItems: "center", gap: "8px" } },
        el("input", {
          className: "mac-input input-xs",
          style: { width: "170px" },
          type: "search",
          placeholder: "筛选字段名 / 注释...",
          value: this.keyword,
          onInput: (e) => {
            this.keyword = e.target.value;
            this.render();
          },
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm",
          text: this.showStandards ? "隐藏数标" : "显示数标",
          onClick: () => {
            this.showStandards = !this.showStandards;
            this.render();
          },
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm mac-btn-primary",
          text: "去核对数据 →",
          onClick: () => this.onGoReconcile?.(),
        })
      )
    );

    // 3. 按需展开的未配对字段抽屉
    let unmatchedBlock = null;
    if (this.unmatchedSrc.length > 0 || this.unmatchedTgt.length > 0) {
      unmatchedBlock = el(
        "div",
        { className: "cmp-unmatched-bar", style: { flexDirection: "column", alignItems: "stretch" } },
        el(
          "div",
          { style: { display: "flex", alignItems: "center", justifyContent: "space-between", gap: "10px", flexWrap: "wrap" } },
          el(
            "div",
            { style: { display: "flex", alignItems: "center", gap: "8px", fontSize: "12.5px" } },
            badge(`未配对：源 ${this.unmatchedSrc.length} / 目 ${this.unmatchedTgt.length}`, "warn"),
            this.drawerOpen
              ? el("span", { style: { fontSize: "12px", color: "var(--os-text-secondary)" }, text: "点击左列与右列字段即可建立直连映射" })
              : null
          ),
          el(
            "div",
            { style: { display: "flex", gap: "8px" } },
            el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm",
              text: "智能自动配对",
              onClick: () => this.runSmartAutoPair(),
            }),
            el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm",
              text: this.drawerOpen ? "收起配对栏" : "手动配对",
              onClick: () => {
                this.drawerOpen = !this.drawerOpen;
                this.render();
              },
            })
          )
        ),
        this.drawerOpen
          ? el(
              "div",
              { className: "cmp-unmatched-grid" },
              el(
                "div",
                { className: "cmp-cand-box" },
                el("div", { className: "cmp-group-sub", style: { padding: "0 4px 4px", fontWeight: "600" }, text: `来源未配对 (${this.unmatchedSrc.length})` }),
                ...this.unmatchedSrc.map((c) =>
                  el(
                    "button",
                    {
                      type: "button",
                      className: `cmp-cand-chip ${this.selectedSrcCand?.column_name === c.column_name ? "is-selected" : ""}`,
                      onClick: () => {
                        this.selectedSrcCand = this.selectedSrcCand?.column_name === c.column_name ? null : c;
                        this._tryPairSelectedCandidates();
                        this.render();
                      },
                    },
                    el("span", { className: "mono", style: { fontSize: "12px", fontWeight: "600" }, text: c.column_name }),
                    el("span", { className: "mono", style: { fontSize: "11px", color: "var(--os-muted)" }, text: c.data_type || "" })
                  )
                )
              ),
              el(
                "div",
                { className: "cmp-cand-box" },
                el("div", { className: "cmp-group-sub", style: { padding: "0 4px 4px", fontWeight: "600" }, text: `目标未配对 (${this.unmatchedTgt.length})` }),
                ...this.unmatchedTgt.map((c) =>
                  el(
                    "button",
                    {
                      type: "button",
                      className: `cmp-cand-chip ${this.selectedTgtCand?.column_name === c.column_name ? "is-selected" : ""}`,
                      onClick: () => {
                        this.selectedTgtCand = this.selectedTgtCand?.column_name === c.column_name ? null : c;
                        this._tryPairSelectedCandidates();
                        this.render();
                      },
                    },
                    el("span", { className: "mono", style: { fontSize: "12px", fontWeight: "600" }, text: c.column_name }),
                    el("span", { className: "mono", style: { fontSize: "11px", color: "var(--os-muted)" }, text: c.data_type || "" })
                  )
                )
              )
            )
          : null
      );
    }

    // 4. 直连映射与结构诊断矩阵
    const kwLow = this.keyword.trim().toLowerCase();
    const visibleRows = this.rows.filter((r) => {
      const cc = r.cross_compat || {};
      if (this.filter === "INSUFFICIENT" && cc.capacity_status !== "INSUFFICIENT") return false;
      if (this.filter === "RISK" && cc.capacity_status !== "RISK") return false;
      if (this.filter === "TYPE_CONV" && !cc.has_type_conversion) return false;
      if (this.filter === "MIGRATION" && !r.target_needs_migration) return false;
      if (kwLow) {
        const hay = [
          r.source_col?.column_name,
          r.source_col?.column_comment,
          r.target_col?.column_name,
          r.target_col?.column_comment,
          r.source_table_override,
          r.transform_expr,
          r.source_std_code,
          r.target_std_code,
        ]
          .join(" ")
          .toLowerCase();
        if (!hay.includes(kwLow)) return false;
      }
      return true;
    });

    const matrixCard = el(
      "div",
      { className: "cmp-card is-flush" },
      el(
        "div",
        { className: "cmp-matrix-head" },
        el("div", { title: "全量核对对齐键", text: "键" }),
        el("div", { text: "来源字段" }),
        el("div", { style: { textAlign: "center" }, text: "结构兼容与映射诊断" }),
        el("div", { style: { textAlign: "right" }, text: "目标字段" }),
        el("div", { style: { textAlign: "right" }, text: "操作" })
      ),
      ...(visibleRows.length
        ? visibleRows.map((row) => this._renderMatrixRow(row))
        : [el("div", { className: "cmp-empty-state", style: { padding: "32px" }, text: "暂无匹配的字段映射行" })])
    );

    // 5. 底部安静次要联动入口（推贯标 / 送多邻国）
    const linkFooter = el(
      "div",
      { style: { display: "flex", justifyContent: "space-between", alignItems: "center", gap: "10px", marginTop: "6px" } },
      el("span", {
        className: "cmp-group-sub",
        text: counts.MIGRATION > 0 ? `检测到 ${counts.MIGRATION} 列存在待贯标差异` : "点击行首钥匙图标可设定全量数据核对主键",
      }),
      el(
        "div",
        { style: { display: "flex", gap: "8px" } },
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

    clearEl(this.root, endpointStrip, filterRow, unmatchedBlock, matrixCard, linkFooter);
  }

  _renderMatrixRow(row) {
    const sc = row.source_col || {};
    const tc = row.target_col || {};
    const cc = row.cross_compat || {};

    let diagBadge = badge("结构兼容", "success");
    if (cc.applicable) {
      if (cc.capacity_status === "INSUFFICIENT") {
        diagBadge = badge(cc.capacity_short || cc.capacity_label || "容量不足", "danger");
      } else if (cc.capacity_status === "RISK") {
        diagBadge = badge(cc.capacity_short || cc.capacity_label || "精度风险", "warn");
      } else if (cc.has_type_conversion) {
        diagBadge = badge(cc.type_conv_short || cc.type_conv_label || "类型转换", "info");
      } else {
        diagBadge = badge("类型兼容", "success");
      }
    }
    const diagTooltip = [cc.capacity_detail, cc.type_conv_detail].filter(Boolean).join(" · ");

    const originText = ORIGIN_LABELS[row.lineage_source] || "直连";
    const stdCode = row.target_std_code || row.source_std_code || "";

    return el(
      "div",
      { className: `cmp-matrix-row ${row.ignore_in_data_diff ? "is-ignored" : ""}` },
      el(
        "button",
        {
          type: "button",
          className: `cmp-key-toggle ${row.is_key ? "is-key" : ""}`,
          title: row.is_key ? "取消核对对齐键" : "设为核对对齐键 (PK/业务键)",
          onClick: () => {
            row.is_key = !row.is_key;
            this._markDirty();
          },
        },
        svgIcon("key", 13)
      ),
      el(
        "div",
        { className: "cmp-col-cell" },
        el(
          "div",
          { className: "cmp-col-name" },
          el("span", { text: sc.column_name || "—" }),
          row.source_table_override
            ? badge(`${row.source_schema_override ? row.source_schema_override + "." : ""}${row.source_table_override}`, "info")
            : null
        ),
        el("div", {
          className: "cmp-col-meta",
          title: `${sc.data_type || ""} ${sc.column_comment || ""}`,
          text: [sc.data_type || "未知类型", sc.column_comment || ""].filter(Boolean).join(" · "),
        })
      ),
      el(
        "div",
        { className: "cmp-diag-hub", title: diagTooltip },
        diagBadge,
        el(
          "div",
          { className: "cmp-diag-sub" },
          cc.applicable && (cc.capacity_status === "INSUFFICIENT" || cc.capacity_status === "RISK") && cc.has_type_conversion
            ? badge(cc.type_conv_short || "类型转换", "info")
            : null,
          badge(originText, "neutral"),
          row.ignore_in_data_diff ? badge("已忽略核对", "neutral") : null,
          row.transform_expr ? badge(row.transform_expr.slice(0, 18), "info") : null,
          this.showStandards
            ? el("button", {
                type: "button",
                className: `badge ${stdCode ? "badge-info" : "badge-neutral"}`,
                style: { border: "0", cursor: "pointer" },
                title: "点击关联或修改可选数据标准",
                text: stdCode ? `标 ${stdCode}` : "+ 关联数标",
                onClick: () =>
                  openOptionalStandardModal({
                    currentCode: stdCode,
                    onPick: (code) => {
                      row.source_std_code = code;
                      row.target_std_code = code;
                      this._markDirty();
                    },
                  }),
              })
            : null
        )
      ),
      el(
        "div",
        { className: "cmp-col-cell is-right" },
        el("div", { className: "cmp-col-name", text: tc.column_name || "—" }),
        el("div", {
          className: "cmp-col-meta",
          title: `${tc.data_type || ""} ${tc.column_comment || ""}`,
          text: [tc.data_type || "未知类型", tc.column_comment || ""].filter(Boolean).join(" · "),
        })
      ),
      el(
        "div",
        { className: "cmp-row-actions" },
        el(
          "button",
          {
            type: "button",
            className: "cmp-icon-btn",
            title: "字段规则与加工逻辑",
            onClick: () =>
              openColumnRuleModal({
                row,
                onSave: (upd) => {
                  Object.assign(row, upd);
                  this._markDirty();
                },
              }),
          },
          svgIcon("settings", 14)
        ),
        el(
          "button",
          {
            type: "button",
            className: "cmp-icon-btn",
            title: "解除配对",
            onClick: () => {
              this.rows = this.rows.filter((x) => x !== row);
              if (row.source_col) this.unmatchedSrc.push(row.source_col);
              if (row.target_col) this.unmatchedTgt.push(row.target_col);
              this.drawerOpen = true;
              this._markDirty();
            },
          },
          svgIcon("unlink", 14)
        )
      )
    );
  }
}
