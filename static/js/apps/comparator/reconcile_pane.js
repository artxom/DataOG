/**
 * Data.O.G v5.0.0「数据比对」Tab 3：全量数据核对 (reconcile_pane.js)
 * 严格遵循 Apple HIG 三态聚焦流：
 *   1. 配置卡 (居中高留白卡片 + 唯一主 CTA)
 *   2. 执行态 (SVG 环形总进度 + 脉冲焦点 + 多表胶囊轨道 + 停止控制)
 *   3. 结果态 (Apple Pay 风格回执单 + 4 KPI 瓷砖 + 差异明细/列级指纹/SQL存证弹窗 + SHA-256 脚标)
 */

import { badge, clearEl, el, svgIcon } from "../../core/dom.js";
import { Toast } from "../../ui/toast.js";
import { comparatorApi } from "./api.js";
import {
  formatRuleLabel,
  openColStatsModal,
  openDiffDetailModal,
  openSqlEvidenceModal,
  openWhitelistModal,
} from "./modals.js";

const STATUS_META = {
  matched: { title: "全量核对完全一致", glyph: "✓", cls: "is-matched", tone: "success", label: "全量一致" },
  diff: { title: "核对完成，发现数据差异", glyph: "!", cls: "is-diff", tone: "warn", label: "存在差异" },
  failed: { title: "核对执行出现异常", glyph: "×", cls: "is-failed", tone: "danger", label: "执行失败" },
  cancelled: { title: "核对已手动停止", glyph: "■", cls: "is-cancelled", tone: "neutral", label: "已停止" },
  running: { title: "正在核对中", glyph: "…", cls: "is-cancelled", tone: "info", label: "核对中" },
};

const ENGINE_LABELS = {
  auto: "自适应双引擎",
  aggregate_only: "仅聚合快检",
  streaming: "全量流式逐行",
  bucketed: "主键分桶下钻",
};

/**
 * 共享 Apple Pay 风格回执单渲染器（供 Tab 3 结果态 与 Tab 4 历史回执统一复用）
 */
export function renderReceiptCard(
  run,
  { onRetryFailed = null, onRunAgain = null, onBack = null } = {}
) {
  const st = String(run?.status || "matched");
  const sm = STATUS_META[st] || STATUS_META.diff;
  const items = Array.isArray(run?.items) ? run.items : [];
  const matchRate = run?.summary?.match_rate_pct ?? (st === "matched" ? 100 : 0);
  const elapsedSec = (Number(run?.elapsed_ms || 0) / 1000).toFixed(2);
  const failedOrDiffKeys = items
    .filter((i) => i.status === "diff" || i.status === "failed")
    .map((i) => i.std_table_key);

  let headline = sm.title;
  if (st === "diff" && Number(run?.total_diff_rows || 0) > 0) {
    headline = `完成核对，发现 ${Number(run.total_diff_rows).toLocaleString()} 行差异`;
  } else if (st === "matched") {
    headline = `全部 ${run.passed_tables || items.length} 张表全量核对一致`;
  }

  // 汇总白名单豁免原因
  const exemptMap = {};
  for (const it of items) {
    for (const [k, v] of Object.entries(it.exempt_by_rule || {})) {
      exemptMap[k] = (exemptMap[k] || 0) + Number(v || 0);
    }
  }
  const exemptEntries = Object.entries(exemptMap).filter(([, v]) => v > 0);

  return el(
    "div",
    { className: "cmp-card" },
    onBack
      ? el(
          "div",
          { style: { marginBottom: "8px" } },
          el("button", { type: "button", className: "mac-btn mac-btn-sm mac-btn-ghost", text: "← 返回列表", onClick: onBack })
        )
      : null,
    el(
      "div",
      { className: "cmp-receipt-hero" },
      el("div", { className: `cmp-receipt-glyph ${sm.cls}`, text: sm.glyph }),
      el("h3", { style: { margin: "4px 0 0", fontSize: "18px", fontWeight: "700" }, text: headline }),
      el("div", {
        className: "cmp-group-sub cmp-tabular",
        text: `批次 ${run.batch_code || run.run_id} · ${run.link_name || "数据比对"} · ${ENGINE_LABELS[run.engine_mode] || run.engine_mode} · 耗时 ${elapsedSec}s`,
      })
    ),
    el(
      "div",
      { className: "cmp-kpi-grid" },
      el(
        "div",
        { className: "cmp-kpi-tile" },
        el("div", { className: "cmp-kpi-val", text: `${run.completed_tables || 0}/${run.total_tables || 0}` }),
        el("div", { className: "cmp-kpi-lbl", text: "核对表数" })
      ),
      el(
        "div",
        { className: "cmp-kpi-tile" },
        el("div", {
          className: "cmp-kpi-val",
          style: { color: st === "matched" ? "var(--status-success)" : st === "diff" ? "var(--status-warn)" : "var(--status-danger)" },
          text: `${matchRate}%`,
        }),
        el("div", { className: "cmp-kpi-lbl", text: "全量一致率" })
      ),
      el(
        "div",
        { className: "cmp-kpi-tile" },
        el("div", { className: "cmp-kpi-val", text: Number(run.total_diff_rows || 0).toLocaleString() }),
        el("div", { className: "cmp-kpi-lbl", text: "差异总行数" })
      ),
      el(
        "div",
        { className: "cmp-kpi-tile" },
        el("div", { className: "cmp-kpi-val", style: { color: "var(--os-accent)" }, text: Number(run.total_exempt_cells || 0).toLocaleString() }),
        el("div", { className: "cmp-kpi-lbl", text: "白名单豁免" })
      )
    ),
    exemptEntries.length
      ? el(
          "div",
          { className: "cmp-pills", style: { marginBottom: "14px", justifyContent: "center" } },
          el("span", { className: "cmp-group-sub", text: "已豁免：" }),
          ...exemptEntries.map(([rule, cnt]) => badge(`${formatRuleLabel(rule)} × ${cnt.toLocaleString()}`, "info"))
        )
      : null,
    el(
      "div",
      {},
      ...items.map((it) => {
        const im = STATUS_META[it.status] || STATUS_META.diff;
        const summaryLine =
          it.status === "failed"
            ? it.error_message || "执行失败"
            : `源 ${Number(it.row_count_source || 0).toLocaleString()} 行 · 目 ${Number(it.row_count_target || 0).toLocaleString()} 行 · 缺 ${it.only_in_source_count || 0} · 多 ${it.only_in_target_count || 0} · 值差 ${it.value_diff_rows || 0} · 豁免 ${it.exempt_cell_count || 0}`;
        return el(
          "div",
          { className: "cmp-group-row" },
          el(
            "div",
            { style: { minWidth: "0", flex: "1" } },
            el(
              "div",
              { style: { display: "flex", alignItems: "center", gap: "8px" } },
              el("span", { className: "mono", style: { fontWeight: "600", fontSize: "13px" }, text: `${it.source_ref} → ${it.target_ref}` }),
              badge(im.label, im.tone)
            ),
            el("div", { className: "cmp-group-sub cmp-tabular", text: summaryLine })
          ),
          el(
            "div",
            { style: { display: "flex", gap: "6px", flexShrink: "0" } },
            (it.diff_samples || []).length > 0
              ? el("button", {
                  type: "button",
                  className: "mac-btn mac-btn-sm",
                  text: "差异明细",
                  onClick: () => openDiffDetailModal(it),
                })
              : null,
            (it.col_stats || []).length > 0
              ? el("button", {
                  type: "button",
                  className: "mac-btn mac-btn-sm mac-btn-ghost",
                  text: "列级指纹",
                  onClick: () => openColStatsModal(it),
                })
              : null,
            el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm mac-btn-ghost",
              text: "SQL 存证",
              onClick: () => openSqlEvidenceModal(it),
            })
          )
        );
      })
    ),
    el(
      "div",
      { className: "cmp-receipt-foot" },
      el("span", {
        className: "cmp-sha-tag",
        title: run.sha256_digest || "",
        text: run.sha256_digest ? `SHA-256: ${run.sha256_digest.slice(0, 16)}…` : "本地只读核对存证",
      }),
      el(
        "div",
        { style: { display: "flex", gap: "8px", flexWrap: "wrap" } },
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm",
          text: "导出 Excel 明细",
          onClick: () => comparatorApi.downloadReconcileXlsx(run.run_id, run.batch_code),
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm",
          text: "导出离线 HTML",
          onClick: () => comparatorApi.downloadReconcileHtml(run.run_id, run.batch_code),
        }),
        failedOrDiffKeys.length && onRetryFailed
          ? el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm",
              text: `仅重试异常项 (${failedOrDiffKeys.length})`,
              onClick: () => onRetryFailed(failedOrDiffKeys),
            })
          : null,
        onRunAgain
          ? el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm mac-btn-primary",
              text: "调整条件再核对",
              onClick: onRunAgain,
            })
          : null
      )
    )
  );
}

export class ReconcilePane {
  constructor({ onRunFinished = null } = {}) {
    this.onRunFinished = onRunFinished;
    this.stage = "cfg"; // cfg | running | receipt
    this.activeLink = null;
    this.linkPairs = [];
    this.activeTableKey = "";
    this.activeComparison = null;
    this.presets = [];

    // 配置状态
    this.scopeMode = "single"; // single | batch
    this.selectedBatchKeys = new Set();
    this.keyColumns = [];
    this.filterSql = "";
    this.splitFilters = false;
    this.sourceFilterSql = "";
    this.targetFilterSql = "";
    this.params = {};
    this.whitelist = {};
    this.engineMode = "auto";
    this.showAdvanced = false;
    this.streamingThreshold = 500000;
    this.diffSampleLimit = 1000;
    this.timeoutSec = 120;

    // 执行态状态
    this.activeRun = null;
    this.progressPct = 0;
    this.progressStage = "";
    this.progressTable = "";
    this.progressDetail = "";
    this.runStartedAt = 0;
    this._streamAbort = null;
    this._tickTimer = null;

    this.root = el("div", { className: "cmp-centered" });
  }

  destroy() {
    this._stopStream();
  }

  _stopStream() {
    this._streamAbort?.abort();
    this._streamAbort = null;
    clearInterval(this._tickTimer);
    this._tickTimer = null;
  }

  hydrate({ activeLink, linkPairs, activeTableKey, activeComparison, presets }) {
    this.activeLink = activeLink;
    this.linkPairs = Array.isArray(linkPairs) ? linkPairs : [];
    this.activeTableKey = activeTableKey || "";
    this.activeComparison = activeComparison || null;
    this.presets = Array.isArray(presets) ? presets : [];

    if (activeLink?.whitelist) {
      this.whitelist = { ...activeLink.whitelist };
    }
    const tb = activeComparison?.table_binding || {};
    if (!this.filterSql) {
      this.filterSql = tb.filter_sql || activeLink?.default_filter_sql || "";
    }
    if (tb.source_filter_sql || tb.target_filter_sql) {
      this.splitFilters = true;
      this.sourceFilterSql = tb.source_filter_sql || "";
      this.targetFilterSql = tb.target_filter_sql || "";
    }
    // 自动填充对齐键
    const dual = activeComparison?.dual_rows || [];
    const savedKeys = dual.filter((r) => r.paired && r.is_key && r.source_col?.column_name).map((r) => r.source_col.column_name);
    const metaPks = (activeComparison?.source_panel?.columns || [])
      .filter((c) => c.is_key)
      .map((c) => c.column_name);
    this.keyColumns = savedKeys.length ? savedKeys : metaPks.slice(0, 3);

    if (this.selectedBatchKeys.size === 0 && this.linkPairs.length) {
      for (const p of this.linkPairs) this.selectedBatchKeys.add(p.std_table_key);
    }
    if (this.stage === "cfg") {
      this.render();
    }
  }

  applyConfigFromRun(run) {
    if (!run) return;
    this.stage = "cfg";
    this.engineMode = run.engine_mode || "auto";
    this.filterSql = run.filter_sql || "";
    this.sourceFilterSql = run.source_filter_sql || "";
    this.targetFilterSql = run.target_filter_sql || "";
    this.splitFilters = Boolean(this.sourceFilterSql || this.targetFilterSql);
    this.params = { ...(run.params || {}) };
    this.whitelist = { ...(run.whitelist || this.whitelist) };
    const keys = (run.items || []).map((i) => i.std_table_key).filter(Boolean);
    if (keys.length > 1) {
      this.scopeMode = "batch";
      this.selectedBatchKeys = new Set(keys);
    } else if (keys.length === 1) {
      this.scopeMode = "single";
      this.activeTableKey = keys[0];
    }
    this.render();
  }

  _extractParamNames() {
    const texts = [this.filterSql, this.sourceFilterSql, this.targetFilterSql];
    const seen = new Set();
    const out = [];
    const re = /\$\{([A-Za-z_][A-Za-z0-9_]{0,47})\}/g;
    for (const t of texts) {
      let m;
      while ((m = re.exec(String(t || ""))) !== null) {
        if (!seen.has(m[1])) {
          seen.add(m[1]);
          out.push(m[1]);
        }
      }
    }
    return out;
  }

  async startReconcile(overrideKeys = null) {
    const keys = Array.isArray(overrideKeys)
      ? overrideKeys
      : this.scopeMode === "batch"
      ? Array.from(this.selectedBatchKeys)
      : this.activeTableKey
      ? [this.activeTableKey]
      : [];

    if (!keys.length) {
      Toast.error("请先选择至少一对要核对的映射表");
      return;
    }

    const neededParams = this._extractParamNames();
    for (const p of neededParams) {
      if (!String(this.params[p] || "").trim()) {
        Toast.error(`请填写过滤条件参数 \${${p}}`);
        return;
      }
    }

    this._stopStream();
    try {
      const payload = {
        link_id: this.activeLink?.link_id || undefined,
        table_keys: keys,
        engine_mode: this.engineMode,
        filter_sql: this.splitFilters ? "" : this.filterSql,
        source_filter_sql: this.splitFilters ? this.sourceFilterSql : "",
        target_filter_sql: this.splitFilters ? this.targetFilterSql : "",
        params: this.params,
        whitelist: this.whitelist,
        key_columns: keys.length === 1 ? this.keyColumns : null,
        streaming_threshold: this.streamingThreshold,
        diff_sample_limit: this.diffSampleLimit,
        timeout_sec: this.timeoutSec,
      };
      const res = await comparatorApi.startReconcileRun(payload);
      this.activeRun = res.run;
      this.stage = "running";
      this.progressPct = 4;
      this.progressStage = "正在启动只读核对会话...";
      this.progressTable = "";
      this.progressDetail = "";
      this.runStartedAt = Date.now();
      this.render();
      this._subscribeRun(res.run_id || res.run?.run_id);
    } catch (err) {
      Toast.error(err.message);
    }
  }

  async _subscribeRun(runId) {
    if (!runId) return;
    this._streamAbort = new AbortController();
    this._tickTimer = setInterval(() => {
      if (this.stage === "running") this.render();
    }, 1000);

    try {
      await comparatorApi.streamReconcileRun(runId, {
        signal: this._streamAbort.signal,
        onEvent: (_eventName, parsed) => {
          const ev = parsed && typeof parsed === "object" ? parsed : _eventName && typeof _eventName === "object" ? _eventName : null;
          if (!ev) return;
          if (ev.type === "snapshot" && ev.run) {
            this.activeRun = ev.run;
            this.progressPct = Number(ev.run.progress_pct || this.progressPct);
            if (ev.run.status !== "running") {
              this._finishRunView(ev.run);
              return;
            }
          } else if (ev.type === "run_progress") {
            this.progressPct = Number(ev.progress_pct ?? this.progressPct);
            this.progressStage = ev.stage || this.progressStage;
            this.progressTable = ev.table || this.progressTable;
            this.progressDetail = ev.detail || "";
          } else if (ev.type === "item_updated" && this.activeRun?.items) {
            const idx = this.activeRun.items.findIndex((i) => i.std_table_key === ev.std_table_key);
            if (idx >= 0) {
              this.activeRun.items[idx] = { ...this.activeRun.items[idx], ...ev };
            }
          } else if (ev.type === "run_completed" || ev.type === "run_cancelled" || ev.type === "run_failed") {
            if (ev.run) {
              this._finishRunView(ev.run);
            } else {
              comparatorApi.getReconcileRun(runId).then((r) => this._finishRunView(r.run)).catch(() => {});
            }
            return;
          }
          this.render();
        },
      });
      // 若 SSE 流正常关闭但尚未切换到回执态，主动拉一次最新结果收口
      if (this.stage === "running" && runId) {
        const latest = await comparatorApi.getReconcileRun(runId);
        if (latest?.run && latest.run.status !== "running") {
          this._finishRunView(latest.run);
        }
      }
    } catch (_err) {
      // 忽略手动 abort，其他情况拉一次最新快照兜底
      if (this.stage === "running" && runId) {
        try {
          const latest = await comparatorApi.getReconcileRun(runId);
          if (latest?.run && latest.run.status !== "running") {
            this._finishRunView(latest.run);
          }
        } catch (_e2) {
          // ignore
        }
      }
    }
  }

  _finishRunView(run) {
    this._stopStream();
    this.activeRun = run;
    this.stage = "receipt";
    this.render();
    this.onRunFinished?.(run);
  }

  render() {
    if (this.stage === "running") {
      clearEl(this.root, this._renderProgressView());
      return;
    }
    if (this.stage === "receipt" && this.activeRun) {
      clearEl(
        this.root,
        renderReceiptCard(this.activeRun, {
          onRetryFailed: (keys) => this.startReconcile(keys),
          onRunAgain: () => {
            this.stage = "cfg";
            this.render();
          },
        })
      );
      return;
    }
    clearEl(this.root, this._renderConfigCard());
  }

  _renderConfigCard() {
    if (!this.linkPairs.length && !this.activeTableKey) {
      return el(
        "div",
        { className: "cmp-card" },
        el(
          "div",
          { className: "cmp-empty-state" },
          svgIcon("shield", 30),
          el("h3", { style: { margin: "4px 0 0", fontSize: "16px", color: "var(--os-text)" }, text: "暂无可核对的表对" }),
          el("div", { style: { fontSize: "13px" }, text: "请先在左侧添加映射表对或通过血缘解析导入表映射" })
        )
      );
    }

    const scopeSeg = el(
      "div",
      { className: "seg-group" },
      ...[
        { id: "single", label: "当前表对" },
        { id: "batch", label: `批量多表 (${this.linkPairs.length})` },
      ].map((m) =>
        el("button", {
          type: "button",
          className: `seg-btn ${this.scopeMode === m.id ? "is-active" : ""}`,
          text: m.label,
          onClick: () => {
            this.scopeMode = m.id;
            this.render();
          },
        })
      )
    );

    const pairedCols = (this.activeComparison?.dual_rows || [])
      .filter((r) => r.paired && r.source_col?.column_name)
      .map((r) => r.source_col.column_name);

    const activeWlPills = [];
    if (this.whitelist.empty_string_as_null !== false) activeWlPills.push("空串 ↔ NULL");
    if (this.whitelist.trim_trailing_spaces !== false) activeWlPills.push("去尾空格");
    if (this.whitelist.normalize_numeric !== false) activeWlPills.push("数值尾零");
    if (this.whitelist.normalize_datetime !== false) activeWlPills.push("日期对齐");
    if (this.whitelist.boolean_equiv) activeWlPills.push("布尔等价");
    if (this.whitelist.case_insensitive) activeWlPills.push("忽略大小写");
    if ((this.whitelist.ignored_columns || []).length) {
      activeWlPills.push(`忽略 ${this.whitelist.ignored_columns.length} 列`);
    }
    if (!activeWlPills.length) activeWlPills.push("严格逐字符一致");

    const paramNames = this._extractParamNames();

    const tb = this.activeComparison?.table_binding || {};
    const singlePairLabel = tb.source_table
      ? `${tb.source_schema}.${tb.source_table}  →  ${tb.target_schema}.${tb.target_table}`
      : this.activeTableKey || "未选表对";

    return el(
      "div",
      { className: "cmp-card" },
      el(
        "div",
        { className: "cmp-group-row" },
        el("div", { className: "cmp-group-lbl", text: "核对范围" }),
        scopeSeg
      ),
      this.scopeMode === "single"
        ? el(
            "div",
            { className: "cmp-group-row" },
            el("div", { className: "cmp-group-lbl", text: "目标表对" }),
            el("span", { className: "mono", style: { fontWeight: "600", fontSize: "13px" }, text: singlePairLabel })
          )
        : el(
            "div",
            { style: { padding: "10px 0", borderBottom: "1px solid var(--os-border)" } },
            el(
              "div",
              { style: { display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "8px" } },
              el("span", { className: "cmp-group-sub", text: `已勾选 ${this.selectedBatchKeys.size} / ${this.linkPairs.length} 张表` }),
              el(
                "div",
                { style: { display: "flex", gap: "6px" } },
                el("button", {
                  type: "button",
                  className: "mac-btn mac-btn-sm mac-btn-ghost",
                  text: "全选",
                  onClick: () => {
                    this.linkPairs.forEach((p) => this.selectedBatchKeys.add(p.std_table_key));
                    this.render();
                  },
                }),
                el("button", {
                  type: "button",
                  className: "mac-btn mac-btn-sm mac-btn-ghost",
                  text: "清空",
                  onClick: () => {
                    this.selectedBatchKeys.clear();
                    this.render();
                  },
                })
              )
            ),
            el(
              "div",
              { className: "cmp-batch-list" },
              ...this.linkPairs.map((p) =>
                el(
                  "label",
                  { className: "cmp-batch-row" },
                  el(
                    "div",
                    { style: { display: "flex", alignItems: "center", gap: "8px" } },
                    el("input", {
                      type: "checkbox",
                      checked: this.selectedBatchKeys.has(p.std_table_key),
                      onChange: (e) => {
                        if (e.target.checked) this.selectedBatchKeys.add(p.std_table_key);
                        else this.selectedBatchKeys.delete(p.std_table_key);
                        this.render();
                      },
                    }),
                    el("span", { className: "mono", text: `${p.source_table} → ${p.target_table}` })
                  ),
                  badge(p.key_col_count > 0 ? `${p.key_col_count} 键` : "无主键", p.key_col_count > 0 ? "info" : "neutral")
                )
              )
            )
          ),
      this.scopeMode === "single"
        ? el(
            "div",
            { className: "cmp-group-row", style: { alignItems: "flex-start" } },
            el("div", {}, el("div", { className: "cmp-group-lbl", text: "对齐主键" }), el("div", { className: "cmp-group-sub", text: "留空自动走全列多重集比对" })),
            el(
              "div",
              { className: "cmp-key-chips", style: { maxWidth: "460px", justifyContent: "flex-end" } },
              ...(pairedCols.slice(0, 18).map((cn) => {
                const active = this.keyColumns.includes(cn);
                return el("button", {
                  type: "button",
                  className: `cmp-chip ${active ? "is-active" : ""}`,
                  text: cn,
                  onClick: () => {
                    if (active) this.keyColumns = this.keyColumns.filter((x) => x !== cn);
                    else this.keyColumns = [...this.keyColumns, cn];
                    this.render();
                  },
                });
              }))
            )
          )
        : null,
      el(
        "div",
        { className: "cmp-group-row", style: { alignItems: "flex-start" } },
        el(
          "div",
          {},
          el("div", { className: "cmp-group-lbl", text: "过滤条件 (WHERE)" }),
          el("button", {
            type: "button",
            className: "mac-btn mac-btn-sm mac-btn-ghost",
            style: { padding: "2px 0", marginTop: "2px", fontSize: "11.5px" },
            text: this.splitFilters ? "切回统一条件" : "分别设置 A / B 条件",
            onClick: () => {
              this.splitFilters = !this.splitFilters;
              if (this.splitFilters && !this.sourceFilterSql && this.filterSql) {
                this.sourceFilterSql = this.filterSql;
                this.targetFilterSql = this.filterSql;
              }
              this.render();
            },
          })
        ),
        this.splitFilters
          ? el(
              "div",
              { style: { width: "440px", display: "flex", flexDirection: "column", gap: "8px" } },
              el("input", {
                className: "mac-input mono",
                placeholder: "来源库 A WHERE 条件 (如 DATA_DT = DATE '2026-12-09')",
                value: this.sourceFilterSql,
                onInput: (e) => {
                  this.sourceFilterSql = e.target.value;
                },
                onBlur: () => this.render(),
              }),
              el("input", {
                className: "mac-input mono",
                placeholder: "目标库 B WHERE 条件 (如 etl_dt = '2026-12-09')",
                value: this.targetFilterSql,
                onInput: (e) => {
                  this.targetFilterSql = e.target.value;
                },
                onBlur: () => this.render(),
              })
            )
          : el("input", {
              className: "mac-input mono",
              style: { width: "440px" },
              placeholder: "可选，如：etl_dt = '${biz_date}'（自动映射 A/B 字段名）",
              value: this.filterSql,
              onInput: (e) => {
                this.filterSql = e.target.value;
              },
              onBlur: () => this.render(),
            })
      ),
      paramNames.length
        ? el(
            "div",
            { className: "cmp-group-row" },
            el("div", { className: "cmp-group-lbl", text: "条件参数值" }),
            el(
              "div",
              { style: { display: "flex", gap: "8px", flexWrap: "wrap", justifyContent: "flex-end", alignItems: "center" } },
              ...paramNames.map((pn) =>
                el(
                  "div",
                  { style: { display: "inline-flex", alignItems: "center", gap: "6px" } },
                  el("span", { className: "mono cmp-group-sub", text: `\${${pn}} =` }),
                  el("input", {
                    className: "mac-input mono",
                    style: { width: "160px" },
                    dataset: { paramKey: pn },
                    placeholder: "输入参数值",
                    value: this.params[pn] || "",
                    onInput: (e) => {
                      this.params[pn] = e.target.value;
                    },
                  })
                )
              )
            )
          )
        : null,
      el(
        "div",
        { className: "cmp-group-row" },
        el("div", { className: "cmp-group-lbl", text: "差异白名单" }),
        el(
          "div",
          { style: { display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap", justifyContent: "flex-end" } },
          ...activeWlPills.map((lbl) => badge(lbl, "info")),
          el("button", {
            type: "button",
            className: "mac-btn mac-btn-sm",
            text: "规则配置…",
            onClick: () =>
              openWhitelistModal({
                config: this.whitelist,
                presets: this.presets,
                linkId: this.activeLink?.link_id || "",
                onApply: (wl) => {
                  this.whitelist = wl;
                  this.render();
                },
              }),
          })
        )
      ),
      el(
        "div",
        { className: "cmp-group-row" },
        el("div", { className: "cmp-group-lbl", text: "比对引擎" }),
        el(
          "div",
          { className: "seg-group" },
          ...Object.entries(ENGINE_LABELS).map(([id, label]) =>
            el("button", {
              type: "button",
              className: `seg-btn ${this.engineMode === id ? "is-active" : ""}`,
              text: label,
              onClick: () => {
                this.engineMode = id;
                this.render();
              },
            })
          )
        )
      ),
      this.showAdvanced
        ? el(
            "div",
            { className: "cmp-group-row" },
            el("div", { className: "cmp-group-sub", text: "流式切换阈值 / 差异样本上限 / 超时(s)" }),
            el(
              "div",
              { style: { display: "flex", gap: "8px" } },
              el("input", {
                className: "mac-input mono input-xs",
                style: { width: "110px" },
                type: "number",
                value: String(this.streamingThreshold),
                title: "超过此行数自动切换主键分桶下钻",
                onInput: (e) => {
                  this.streamingThreshold = Math.max(100, Number(e.target.value || 500000));
                },
              }),
              el("input", {
                className: "mac-input mono input-xs",
                style: { width: "90px" },
                type: "number",
                value: String(this.diffSampleLimit),
                title: "每表最多留存差异明细样本数",
                onInput: (e) => {
                  this.diffSampleLimit = Math.max(10, Math.min(10000, Number(e.target.value || 1000)));
                },
              }),
              el("input", {
                className: "mac-input mono input-xs",
                style: { width: "80px" },
                type: "number",
                value: String(this.timeoutSec),
                title: "单条只读 SQL 超时秒数",
                onInput: (e) => {
                  this.timeoutSec = Math.max(10, Math.min(600, Number(e.target.value || 120)));
                },
              })
            )
          )
        : null,
      el(
        "div",
        { style: { display: "flex", justifyContent: "space-between", alignItems: "center", marginTop: "18px" } },
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm mac-btn-ghost",
          text: this.showAdvanced ? "收起高级参数" : "高级参数…",
          onClick: () => {
            this.showAdvanced = !this.showAdvanced;
            this.render();
          },
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          style: { padding: "8px 24px", fontWeight: "600" },
          text: "开始核对",
          onClick: () => this.startReconcile(),
        })
      )
    );
  }

  _renderProgressView() {
    const SVG_NS = "http://www.w3.org/2000/svg";
    const r = 52;
    const circ = 2 * Math.PI * r;
    const pct = Math.max(0, Math.min(100, Math.round(this.progressPct || 0)));
    const offset = circ * (1 - pct / 100);

    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("class", "cmp-ring-svg");
    svg.setAttribute("viewBox", "0 0 124 124");

    const track = document.createElementNS(SVG_NS, "circle");
    track.setAttribute("class", "cmp-ring-track");
    track.setAttribute("cx", "62");
    track.setAttribute("cy", "62");
    track.setAttribute("r", String(r));
    svg.appendChild(track);

    const fill = document.createElementNS(SVG_NS, "circle");
    fill.setAttribute("class", "cmp-ring-fill");
    fill.setAttribute("cx", "62");
    fill.setAttribute("cy", "62");
    fill.setAttribute("r", String(r));
    fill.setAttribute("stroke-dasharray", circ.toFixed(1));
    fill.setAttribute("stroke-dashoffset", offset.toFixed(1));
    fill.setAttribute("transform", "rotate(-90 62 62)");
    svg.appendChild(fill);

    const pctTxt = document.createElementNS(SVG_NS, "text");
    pctTxt.setAttribute("class", "cmp-ring-pct");
    pctTxt.setAttribute("x", "62");
    pctTxt.setAttribute("y", "64");
    pctTxt.setAttribute("text-anchor", "middle");
    pctTxt.textContent = `${pct}%`;
    svg.appendChild(pctTxt);

    const items = this.activeRun?.items || [];
    const doneCount = items.filter((i) => !["pending", "running"].includes(i.status)).length;
    const subTxt = document.createElementNS(SVG_NS, "text");
    subTxt.setAttribute("class", "cmp-ring-sub");
    subTxt.setAttribute("x", "62");
    subTxt.setAttribute("y", "82");
    subTxt.setAttribute("text-anchor", "middle");
    subTxt.textContent = `${doneCount} / ${items.length || 1} 表`;
    svg.appendChild(subTxt);

    const elapsedSec = Math.max(0, Math.floor((Date.now() - this.runStartedAt) / 1000));
    const etaSec = pct >= 8 && pct < 99 ? Math.max(1, Math.round((elapsedSec * (100 - pct)) / pct)) : null;

    return el(
      "div",
      { className: "cmp-card" },
      el(
        "div",
        { className: "cmp-progress-hero" },
        svg,
        el(
          "div",
          { className: "cmp-pulse-focus" },
          el("span", { className: "cmp-pulse-dot" }),
          el("span", { text: this.progressTable ? `${this.progressStage} · ${this.progressTable}` : this.progressStage || "正在执行只读核对..." })
        ),
        el("div", {
          className: "cmp-group-sub cmp-tabular",
          text: [
            this.progressDetail,
            `已耗时 ${elapsedSec}s`,
            etaSec !== null ? `预计剩余 ${etaSec}s` : null,
          ]
            .filter(Boolean)
            .join(" · "),
        }),
        items.length > 1
          ? el(
              "div",
              { className: "cmp-pill-track" },
              ...items.map((it) =>
                el("span", {
                  className: `cmp-track-pill is-${it.status || "pending"}`,
                  title: `${it.target_ref} (${it.status})`,
                })
              )
            )
          : null,
        el(
          "div",
          { style: { width: "100%", maxWidth: "560px", marginTop: "6px" } },
          ...items.slice(0, 8).map((it) => {
            const sm = STATUS_META[it.status] || { label: "等待中", tone: "neutral" };
            return el(
              "div",
              { className: "cmp-group-row", style: { padding: "8px 0" } },
              el("span", { className: "mono", style: { fontSize: "12.5px" }, text: `${it.source_ref} → ${it.target_ref}` }),
              badge(sm.label, sm.tone)
            );
          })
        ),
        el("button", {
          type: "button",
          className: "mac-btn",
          style: { marginTop: "10px" },
          text: "停止核对",
          onClick: async () => {
            if (!this.activeRun?.run_id) return;
            try {
              await comparatorApi.cancelReconcileRun(this.activeRun.run_id);
              Toast.info("已发送停止指令");
            } catch (err) {
              Toast.error(err.message);
            }
          },
        })
      )
    );
  }
}
