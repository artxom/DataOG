/**
 * Data.O.G 单库落标贯标 — 结构化变更日志、美观可编辑 Excel 导出、Checkpoint 与 LIFO 回滚工作台
 * 遵循 Apple HIG 极简行动线：全宽聚焦画布、唯一蓝色主操作（一键导出 Excel）、双视角分段切换、三行结构化 Diff、多选批量回滚与回执单。
 */

import { migratorApi } from "../../api/migrator_api.js";
import { badge, clearEl, el, statusDot, svgIcon } from "../../core/dom.js";
import { store } from "../../core/state.js";
import { DataGrid } from "../../ui/data_grid.js";
import { Modal } from "../../ui/modal.js";
import { Toast } from "../../ui/toast.js";
import {
  openCheckpointModal,
  openExportOptionsModal,
  openLogDetailModal,
  openRollbackFlowModal,
} from "./changelog_modals.js";

const RISK_SHORT_LABELS = {
  L1: "L1 改名",
  L2: "L2 转类型",
  L3: "L3 缩精度",
  L4: "L4 安全",
};

export function createRiskBadge(row) {
  const lvl = String(row?.risk_level || "L4").toUpperCase();
  const cls = `risk-badge risk-badge-${lvl.toLowerCase()}`;
  const label = row?.risk_short || RISK_SHORT_LABELS[lvl] || lvl;
  const factors = Array.isArray(row?.risk_factors) ? row.risk_factors.join("；") : "";
  const title = row?.risk_detail || factors || row?.risk_label || label;
  return el("span", { className: cls, title, text: label });
}

function buildDiffCell(r, isEffective) {
  const bName = String(isEffective ? r.original_col_name : r.before_col_name || "");
  const aName = String(isEffective ? r.current_col_name : r.after_col_name || "");
  const bType = String(isEffective ? r.original_col_type : r.before_col_type || "");
  const aType = String(isEffective ? r.current_col_type : r.after_col_type || "");
  const bCmt = String(isEffective ? r.original_col_comment : r.before_col_comment || "").trim();
  const aCmt = String(isEffective ? r.current_col_comment : r.after_col_comment || "").trim();

  const nameChanged =
    isEffective ? Boolean(r.name_changed) : bName.toLowerCase() !== aName.toLowerCase();
  const typeChanged =
    isEffective ? Boolean(r.type_changed) : bType.toLowerCase() !== aType.toLowerCase();
  const cmtChanged =
    isEffective ? Boolean(r.comment_changed) : Boolean(r.comment_changed) || bCmt !== aCmt;

  const nameLine = nameChanged
    ? el(
        "div",
        { className: "cl-diff-line mono is-name-changed" },
        el("span", { className: "cl-diff-old", text: bName || "-" }),
        el("span", { className: "cl-diff-arrow", text: "→" }),
        el("span", { className: "cl-diff-new", text: aName || "-" })
      )
    : el("div", { className: "cl-diff-line mono", style: { fontWeight: "600" }, text: aName || bName || "-" });

  const typeLine = typeChanged
    ? el(
        "div",
        { className: "cl-diff-line mono is-type-changed" },
        el("span", { className: "cl-diff-old", text: bType || "-" }),
        el("span", { className: "cl-diff-arrow", text: "→" }),
        el("span", { className: "cl-diff-new", text: aType || "-" })
      )
    : el("div", { className: "cl-diff-line mono is-muted", text: aType || bType || "-" });

  const cmtLine = cmtChanged
    ? el(
        "div",
        { className: "cl-diff-line cl-diff-comment" },
        el("span", { className: "cl-diff-cmt-tag", text: "注释" }),
        el("span", { className: "cl-diff-old", text: bCmt || "(空)" }),
        el("span", { className: "cl-diff-arrow", text: "→" }),
        el("span", { className: "cl-diff-new", text: aCmt || "(空)" })
      )
    : null;

  return el("div", { className: "cl-diff-cell" }, nameLine, typeLine, cmtLine);
}

export class ChangelogPanel {
  constructor(parentView) {
    this.view = parentView;
    this.state = null;
    this.loading = false;
    this.viewMode = "effective"; // effective | audit（默认停在有效变更）
    this.connectionId = "";
    this.sinceCheckpointId = null;
    this.riskFilter = "ALL";
    this.statusFilter = "ALL"; // audit 模式：ALL | APPLIED | ROLLED_BACK | ROLLBACK_EVENT
    this.keyword = "";
    this.limit = 200;
    this.selectedKeys = new Set();
    this._searchTimer = null;
    this._grid = null;
    this._batchBarMount = el("div", { className: "cl-batch-bar-host" });

    this.searchInput = el("input", {
      className: "mac-input mac-input-sm",
      type: "search",
      autocomplete: "off",
      autocorrect: "off",
      autocapitalize: "none",
      spellcheck: "false",
      placeholder: "筛选表名 / 字段 / 标准 / 备注...",
      style: { width: "210px" },
      onInput: (e) => {
        this.keyword = e.target.value;
        clearTimeout(this._searchTimer);
        this._searchTimer = setTimeout(() => {
          if (!this.view._destroyed) this.load({ silent: true });
        }, 180);
      },
    });
  }

  destroy() {
    clearTimeout(this._searchTimer);
  }

  async load({ silent = false } = {}) {
    if (this.loading) return;
    this.loading = true;
    try {
      const res = await migratorApi.getChangelog({
        connectionId: this.connectionId,
        sinceCheckpointId: this.sinceCheckpointId,
        riskLevel: this.riskFilter === "ALL" ? "" : this.riskFilter,
        status: this.viewMode === "audit" && this.statusFilter !== "ALL" ? this.statusFilter : "",
        keyword: this.keyword.trim(),
        limit: this.limit,
        offset: 0,
      });
      if (this.view._destroyed) return;
      this.state = res;
      this._pruneSelectedKeys();
      if (this.view.subMode === "changelog") {
        this.render();
        this.view.onStateUpdate?.();
      }
    } catch (err) {
      if (!silent) Toast.error(err.message);
    } finally {
      this.loading = false;
    }
  }

  _pruneSelectedKeys() {
    if (!this.selectedKeys.size) return;
    const valid = new Set();
    if (this.viewMode === "effective") {
      for (const r of this.state?.effective_changes || []) {
        valid.add(String(r.row_key));
      }
    } else {
      for (const r of this.state?.logs || []) {
        if (r.event_type === "MIGRATION" && r.status === "APPLIED") {
          valid.add(String(r.id));
        }
      }
    }
    for (const k of [...this.selectedKeys]) {
      if (!valid.has(k)) this.selectedKeys.delete(k);
    }
  }

  getSelectedChangeIds() {
    if (!this.selectedKeys.size) return [];
    const idSet = new Set();
    if (this.viewMode === "effective") {
      for (const r of this.state?.effective_changes || []) {
        if (this.selectedKeys.has(String(r.row_key))) {
          for (const cid of r.change_ids || []) {
            if (Number(cid) > 0) idSet.add(Number(cid));
          }
        }
      }
    } else {
      for (const r of this.state?.logs || []) {
        if (this.selectedKeys.has(String(r.id)) && r.event_type === "MIGRATION" && r.status === "APPLIED") {
          idSet.add(Number(r.id));
        }
      }
    }
    return [...idSet].sort((a, b) => b - a);
  }

  openCreateCheckpointModal(defaultConnId = "") {
    openCheckpointModal(this, null, defaultConnId);
  }

  openRollbackPreviewModal(opts = {}) {
    return openRollbackFlowModal(this, opts);
  }

  async runExportExcel(customParams = null) {
    let params = customParams;
    if (!params) {
      const selIds = this.getSelectedChangeIds();
      params = {
        connectionId: this.connectionId || "",
        sinceCheckpointId: this.sinceCheckpointId || null,
        changeIds: selIds.length > 0 ? selIds : null,
        scope:
          selIds.length > 0
            ? "all"
            : this.riskFilter !== "ALL" ||
              this.keyword.trim() ||
              (this.viewMode === "audit" && this.statusFilter !== "ALL")
            ? "filtered"
            : "all",
        riskLevel: this.riskFilter === "ALL" ? "" : this.riskFilter,
        status: this.viewMode === "audit" && this.statusFilter !== "ALL" ? this.statusFilter : "",
        keyword: this.keyword.trim(),
        includeCollabCols: true,
      };
    }
    await this.view._runExportReportTask(
      "导出落标变更清单 (.xlsx)",
      ({ taskId, signal }) => migratorApi.exportChangelogExcel({ ...params, taskId, signal }),
      { syncCatalog: false }
    );
  }

  renderHeaderActions() {
    const conns =
      this.state?.connections?.length
        ? this.state.connections
        : store.state.connections?.length
        ? store.state.connections
        : this.view.ws?.connections || [];

    const connSelect = el(
      "select",
      {
        className: "mac-input mac-input-sm",
        "aria-label": "按数据源筛选变更日志",
        style: { maxWidth: "180px" },
        onChange: (e) => {
          this.connectionId = e.target.value || "";
          this.sinceCheckpointId = null;
          this.selectedKeys.clear();
          this.limit = 200;
          this.load({ silent: false });
        },
      },
      [
        el("option", { value: "", selected: !this.connectionId, text: "全部数据源" }),
        ...conns.map((c) => {
          const o = el("option", {
            value: c.connection_id,
            text: `${c.name} · ${c.db_type}`,
          });
          if (c.connection_id === this.connectionId) o.selected = true;
          return o;
        }),
      ]
    );

    const selCount = this.selectedKeys.size;
    const exportLabel = selCount > 0 ? `导出所选 (${selCount})` : "导出 Excel";

    return el(
      "div",
      { style: { display: "inline-flex", alignItems: "center", gap: "6px" } },
      connSelect,
      el(
        "button",
        {
          type: "button",
          className: "mac-btn mac-btn-sm",
          title: "记录当前时刻的可回滚还原点",
          onClick: () => this.openCreateCheckpointModal(this.connectionId || ""),
        },
        svgIcon("plus", 13),
        el("span", { text: "还原点" })
      ),
      el(
        "button",
        {
          type: "button",
          className: "mac-btn mac-btn-sm",
          title: "刷新变更日志",
          "aria-label": "刷新变更日志",
          onClick: () => this.load(),
        },
        svgIcon("refresh", 13)
      ),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm",
        title: "跳转至「4. 贯标后代码调整」并自动带入当前数据源与还原点",
        text: "代码调整 →",
        onClick: async () => {
          await this.view.onGoCodeAdjust?.({
            tab: "sql",
            connectionId: this.connectionId || "",
            sinceCheckpointId: this.sinceCheckpointId ? String(this.sinceCheckpointId) : "",
          });
        },
      }),
      el(
        "button",
        {
          type: "button",
          className: "mac-btn mac-btn-sm mac-btn-primary",
          title: "一键导出美观可编辑的 5-Sheet 落标变更清单 (.xlsx)",
          onClick: () => this.runExportExcel(),
        },
        svgIcon("download", 13),
        el("span", { text: exportLabel })
      ),
      el(
        "button",
        {
          type: "button",
          className: "mac-btn mac-btn-sm",
          title: "自定义导出范围、工作表及导出 JSON 底座",
          "aria-label": "导出选项",
          onClick: () => openExportOptionsModal(this),
        },
        svgIcon("settings", 13)
      )
    );
  }

  _renderBatchBar() {
    const selIds = this.getSelectedChangeIds();
    const selRowCount = this.selectedKeys.size;
    if (selRowCount <= 0 || selIds.length <= 0) {
      clearEl(this._batchBarMount);
      this._batchBarMount.classList.remove("is-visible");
      return;
    }
    this._batchBarMount.classList.add("is-visible");
    clearEl(
      this._batchBarMount,
      el(
        "div",
        { className: "cl-batch-bar" },
        el("span", {
          className: "cl-batch-count",
          text:
            this.viewMode === "effective" && selIds.length !== selRowCount
              ? `已选 ${selRowCount} 项（含 ${selIds.length} 条记录）`
              : `已选 ${selRowCount} 项`,
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm mac-btn-danger",
          text: "批量回滚",
          onClick: () =>
            openRollbackFlowModal(this, {
              changeIds: selIds,
              titlePrefix: `批量撤销 ${selRowCount} 项变更`,
            }),
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm",
          text: "导出所选 Excel",
          onClick: () => this.runExportExcel(),
        }),
        el("button", {
          type: "button",
          className: "btn btn-xs btn-ghost",
          text: "取消",
          onClick: () => {
            this.selectedKeys.clear();
            this._grid?._syncSelectionDom?.();
            this._renderBatchBar();
            this.view.onStateUpdate?.();
          },
        })
      )
    );
  }

  _renderCheckpointStrip(checkpoints) {
    if (!checkpoints.length) {
      return el(
        "div",
        { className: "cl-cp-empty-bar" },
        svgIcon("bookmark", 13),
        el("span", { text: "暂无还原点 · 执行前自动打点，或点右上角「+ 还原点」记录安全基准" })
      );
    }

    return el(
      "div",
      { className: "checkpoint-strip-wrap" },
      el(
        "div",
        { className: "checkpoint-strip-head" },
        el(
          "div",
          { className: "checkpoint-strip-title" },
          svgIcon("bookmark", 13),
          el("span", { text: `还原点 (${checkpoints.length})` }),
          el("span", {
            style: { fontSize: "11px", fontWeight: "400", color: "var(--os-muted)" },
            text: "点击卡片可筛选此后变更",
          })
        )
      ),
      el(
        "div",
        { className: "checkpoint-strip" },
        checkpoints.map((cp) => {
          const sinceCnt = Number(cp.changes_since_count || 0);
          const isSelected = Number(this.sinceCheckpointId) === Number(cp.id);
          const rc = cp.risk_counts_since || {};
          const multiConn = !cp.connection_id && Number(cp.affected_connection_count || 0) > 1;
          const scopeText = cp.connection_name
            ? cp.connection_name
            : multiConn
            ? `全工作区 (跨 ${cp.affected_connection_count} 库)`
            : "全工作区";

          const riskDots = ["L1", "L2", "L3", "L4"]
            .filter((k) => Number(rc[k] || 0) > 0)
            .map((k) =>
              el(
                "span",
                { className: `cl-risk-mini is-${k.toLowerCase()}` },
                el("i", { className: "cl-risk-dot" }),
                el("span", { text: `${k}×${rc[k]}` })
              )
            );

          return el(
            "div",
            {
              className: `checkpoint-card is-clickable ${isSelected ? "is-selected" : ""}`,
              title: isSelected ? "点击取消按此还原点筛选" : "点击仅查看该还原点之后的变更",
              onClick: () => {
                this.sinceCheckpointId = isSelected ? null : cp.id;
                this.selectedKeys.clear();
                this.limit = 200;
                this.load({ silent: true });
              },
            },
            el(
              "div",
              { className: "checkpoint-card-top" },
              el("div", { className: "checkpoint-card-name", title: cp.name, text: cp.name }),
              badge(cp.auto_created ? "自动" : "手动", cp.auto_created ? "info" : "neutral")
            ),
            el(
              "div",
              { className: "checkpoint-card-meta" },
              el("span", {
                className: multiConn ? "cl-cp-scope-warn" : "",
                text: scopeText,
              }),
              el("span", { text: `· ${cp.created_at || "-"}` })
            ),
            riskDots.length > 0
              ? el("div", { className: "cl-risk-dots" }, riskDots)
              : null,
            el(
              "div",
              { className: "checkpoint-card-actions" },
              badge(
                sinceCnt > 0 ? `其后 ${sinceCnt} 条` : "已是当前点",
                sinceCnt > 0 ? "warn" : "success"
              ),
              el(
                "div",
                {
                  style: { display: "inline-flex", gap: "3px" },
                  onClick: (e) => e.stopPropagation(),
                },
                el("button", {
                  type: "button",
                  className: "btn btn-xs btn-ghost",
                  title: "一键导出该还原点之后的变更 Excel",
                  text: "导出",
                  onClick: () =>
                    this.runExportExcel({
                      connectionId: this.connectionId || cp.connection_id || "",
                      sinceCheckpointId: cp.id,
                      scope: "all",
                      includeCollabCols: true,
                    }),
                }),
                el("button", {
                  type: "button",
                  className: "btn btn-xs",
                  disabled: sinceCnt <= 0,
                  title: sinceCnt > 0 ? "逆序回滚至该还原点" : "暂无待回滚变更",
                  text: "回滚至此",
                  onClick: () =>
                    openRollbackFlowModal(this, {
                      checkpointId: cp.id,
                      titlePrefix: `回滚至还原点 · ${cp.name}`,
                    }),
                }),
                el("button", {
                  type: "button",
                  className: "btn btn-xs btn-ghost",
                  title: "编辑还原点名称与说明",
                  text: "改",
                  onClick: () => openCheckpointModal(this, cp),
                }),
                el("button", {
                  type: "button",
                  className: "btn btn-xs btn-ghost",
                  title: "删除还原点（不删除变更日志）",
                  text: "删",
                  onClick: async () => {
                    const ok = await Modal.confirm({
                      title: "删除还原点",
                      message: `确定删除还原点「${cp.name}」吗？（不会删除任何历史变更日志）`,
                      confirmText: "删除",
                      danger: true,
                    });
                    if (!ok) return;
                    try {
                      await migratorApi.deleteCheckpoint(cp.id);
                      if (Number(this.sinceCheckpointId) === Number(cp.id)) {
                        this.sinceCheckpointId = null;
                      }
                      Toast.success("还原点已删除");
                      await this.load({ silent: true });
                    } catch (err) {
                      Toast.error(err.message);
                    }
                  },
                })
              )
            )
          );
        })
      )
    );
  }

  render() {
    const data = this.state || {
      logs: [],
      effective_changes: [],
      checkpoints: [],
      summary: {},
      effective_summary: {},
      total: 0,
    };
    const summary = data.summary || {};
    const effSummary = data.effective_summary || {};
    const checkpoints = data.checkpoints || [];
    const logs = data.logs || [];
    const effectiveRows = data.effective_changes || [];
    const isEffective = this.viewMode === "effective";
    const riskCounts = isEffective
      ? effSummary.risk_counts || {}
      : summary.risk_counts || {};

    this.searchInput.value = this.keyword;

    // 左侧 Apple 分段切换：有效变更 | 完整流水
    const modeSeg = el(
      "div",
      { className: "cl-mode-seg", role: "tablist", "aria-label": "变更日志视角" },
      [
        { key: "effective", label: `有效变更 ${effSummary.total_effective ?? effectiveRows.length}` },
        { key: "audit", label: `完整流水 ${summary.total_events ?? logs.length}` },
      ].map((tab) =>
        el("button", {
          type: "button",
          role: "tab",
          className: `cl-mode-seg-btn ${this.viewMode === tab.key ? "is-active" : ""}`,
          "aria-selected": String(this.viewMode === tab.key),
          text: tab.label,
          onClick: () => {
            if (this.viewMode === tab.key) return;
            this.viewMode = tab.key;
            this.selectedKeys.clear();
            this.load({ silent: true });
          },
        })
      )
    );

    const statusSelect =
      !isEffective
        ? el(
            "select",
            {
              className: "mac-input mac-input-sm",
              "aria-label": "按状态筛选流水",
              style: { width: "118px" },
              onChange: (e) => {
                this.statusFilter = e.target.value || "ALL";
                this.selectedKeys.clear();
                this.load({ silent: true });
              },
            },
            [
              { key: "ALL", label: `全部状态 (${summary.total_events ?? 0})` },
              { key: "APPLIED", label: `生效中 (${summary.applied_count ?? 0})` },
              { key: "ROLLED_BACK", label: `已回滚 (${summary.rolled_back_count ?? 0})` },
              { key: "ROLLBACK_EVENT", label: `回滚审计 (${summary.rollback_event_count ?? 0})` },
            ].map((opt) => {
              const o = el("option", { value: opt.key, text: opt.label });
              if (opt.key === this.statusFilter) o.selected = true;
              return o;
            })
          )
        : null;

    const riskPills = [
      { key: "L1", label: `L1 改名 ${riskCounts.L1 ?? 0}` },
      { key: "L2", label: `L2 转类型 ${riskCounts.L2 ?? 0}` },
      { key: "L3", label: `L3 缩精度 ${riskCounts.L3 ?? 0}` },
      { key: "L4", label: `L4 安全 ${riskCounts.L4 ?? 0}` },
    ];

    const cpChip = data.active_checkpoint
      ? el(
          "span",
          { className: "cl-cp-chip" },
          el("span", { text: `自「${data.active_checkpoint.name}」以来` }),
          el("button", {
            type: "button",
            className: "cl-cp-chip-x",
            title: "取消还原点区间筛选",
            text: "×",
            onClick: () => {
              this.sinceCheckpointId = null;
              this.selectedKeys.clear();
              this.load({ silent: true });
            },
          })
        )
      : null;

    const subbar = el(
      "div",
      { className: "mac-subbar cl-subbar" },
      el(
        "div",
        { className: "cl-subbar-left" },
        modeSeg,
        statusSelect,
        el(
          "div",
          { className: "filter-pills" },
          riskPills.map((p) =>
            el(
              "button",
              {
                type: "button",
                className: `filter-pill cl-risk-pill ${this.riskFilter === p.key ? "is-active" : ""}`,
                onClick: () => {
                  this.riskFilter = this.riskFilter === p.key ? "ALL" : p.key;
                  this.load({ silent: true });
                },
              },
              el("i", { className: `cl-risk-dot is-${p.key.toLowerCase()}` }),
              el("span", { text: p.label })
            )
          )
        ),
        cpChip
      ),
      el("div", { className: "mac-subbar-group" }, el("search", {}, this.searchInput))
    );

    const cpStrip = this._renderCheckpointStrip(checkpoints);

    const grid = isEffective
      ? new DataGrid({
          ariaLabel: "有效净变更清单",
          rowKey: "row_key",
          rows: effectiveRows,
          selectable: true,
          isRowSelectable: () => true,
          selectedKeys: this.selectedKeys,
          onSelectionChange: () => {
            this._renderBatchBar();
            this.view.onStateUpdate?.();
          },
          onRowClick: (row) => openLogDetailModal(this, row, { createRiskBadge }),
          emptyText: "暂无生效的落标变更记录；完成贯标执行后，系统将自动折叠呈现净变更并支持一键导出美观 Excel。",
          rowClassName: (r) => `queue-row-risk-${String(r.risk_level || "l4").toLowerCase()}`,
          columns: [
            {
              key: "table_name",
              label: "库表 / 标准",
              render: (r) =>
                el(
                  "div",
                  { style: { display: "flex", flexDirection: "column", gap: "2px" } },
                  el("span", { className: "mono", style: { fontWeight: "600" }, text: `${r.schema_name}.${r.table_name}` }),
                  el("span", {
                    style: { fontSize: "10.5px", color: "var(--os-muted)" },
                    text: [
                      r.table_comment,
                      r.connection_name,
                      r.std_code ? `${r.std_code}${r.std_cn_name ? ` ${r.std_cn_name}` : ""}` : "",
                    ]
                      .filter(Boolean)
                      .join(" · "),
                  })
                ),
            },
            {
              key: "original_col_name",
              label: "字段变更（修改前 → 修改后）",
              render: (r) => buildDiffCell(r, true),
            },
            {
              key: "risk_rank",
              label: "危险等级",
              render: (r) =>
                el(
                  "div",
                  { style: { display: "flex", flexDirection: "column", gap: "3px", alignItems: "flex-start" } },
                  createRiskBadge(r),
                  r.change_summary
                    ? el("span", { style: { fontSize: "10.5px", color: "var(--os-muted)" }, text: r.change_summary })
                    : null
                ),
            },
            {
              key: "latest_change_at",
              label: "方式 / 时间",
              render: (r) =>
                el(
                  "div",
                  { style: { display: "flex", flexDirection: "column", gap: "2px" } },
                  badge(
                    r.change_count > 1
                      ? `累计 ${r.change_count} 次`
                      : r.strategy === "TABLE_REBUILD"
                      ? "保序重建"
                      : "原地 ALTER",
                    r.change_count > 1 || r.strategy === "TABLE_REBUILD" ? "warn" : "neutral"
                  ),
                  el("span", { style: { fontSize: "10.5px", color: "var(--os-muted)" }, text: r.latest_change_at || "-" })
                ),
            },
            {
              key: "note",
              label: "备注",
              render: (r) =>
                el("span", {
                  style: { fontSize: "11.5px", color: r.note ? "var(--os-text)" : "var(--os-muted)" },
                  title: r.note || "点击行可编辑业务备注",
                  text: r.note || "-",
                }),
            },
            {
              key: "actions",
              label: "操作",
              sortable: false,
              render: (r) =>
                el(
                  "div",
                  { style: { display: "flex", gap: "4px" } },
                  el("button", {
                    type: "button",
                    className: "btn btn-xs btn-ghost",
                    text: "详情",
                    onClick: (e) => {
                      e.stopPropagation();
                      openLogDetailModal(this, r, { createRiskBadge });
                    },
                  }),
                  el("button", {
                    type: "button",
                    className: "btn btn-xs",
                    text: "撤销",
                    onClick: (e) => {
                      e.stopPropagation();
                      openRollbackFlowModal(this, {
                        changeIds: r.change_ids,
                        titlePrefix: `撤销变更 · ${r.schema_name}.${r.table_name}`,
                      });
                    },
                  })
                ),
            },
          ],
        })
      : new DataGrid({
          ariaLabel: "落标完整审计流水",
          rowKey: "id",
          rows: logs,
          selectable: true,
          isRowSelectable: (r) => r.event_type === "MIGRATION" && r.status === "APPLIED",
          selectedKeys: this.selectedKeys,
          onSelectionChange: () => {
            this._renderBatchBar();
            this.view.onStateUpdate?.();
          },
          onRowClick: (row) => openLogDetailModal(this, row, { createRiskBadge }),
          emptyText: "暂无变更审计流水记录。",
          rowClassName: (r) =>
            r.event_type === "MIGRATION"
              ? `queue-row-risk-${String(r.risk_level || "l4").toLowerCase()} ${r.status === "ROLLED_BACK" ? "cl-row-rolled-back" : ""}`
              : "",
          columns: [
            { key: "id", label: "#", render: (r) => `#${r.id}` },
            {
              key: "created_at",
              label: "时间",
              render: (r) => el("span", { style: { fontSize: "11px", color: "var(--os-muted)" }, text: r.created_at || "-" }),
            },
            {
              key: "table_name",
              label: "库表 / 标准",
              render: (r) =>
                el(
                  "div",
                  { style: { display: "flex", flexDirection: "column", gap: "2px" } },
                  el("span", { className: "mono", text: `${r.schema_name}.${r.table_name}` }),
                  el("span", {
                    style: { fontSize: "10.5px", color: "var(--os-muted)" },
                    text: [r.table_comment, r.connection_name, r.std_code ? `标准:${r.std_code}` : ""]
                      .filter(Boolean)
                      .join(" · "),
                  })
                ),
            },
            {
              key: "before_col_name",
              label: "字段变更（修改前 → 修改后）",
              render: (r) => buildDiffCell(r, false),
            },
            {
              key: "risk_rank",
              label: "危险等级",
              render: (r) =>
                r.event_type === "ROLLBACK" ? badge("回滚审计", "info") : createRiskBadge(r),
            },
            {
              key: "status",
              label: "状态",
              render: (r) => {
                if (r.event_type === "ROLLBACK") return statusDot("已执行回滚", "info");
                if (r.status === "ROLLED_BACK") {
                  return el(
                    "span",
                    { title: r.rolled_back_at ? `已于 ${r.rolled_back_at} 回滚` : "已回滚" },
                    statusDot("已回滚", "muted")
                  );
                }
                return statusDot("生效中", "success");
              },
            },
            {
              key: "actions",
              label: "操作",
              sortable: false,
              render: (r) =>
                el(
                  "div",
                  { style: { display: "flex", gap: "4px" } },
                  el("button", {
                    type: "button",
                    className: "btn btn-xs btn-ghost",
                    text: "详情",
                    onClick: (e) => {
                      e.stopPropagation();
                      openLogDetailModal(this, r, { createRiskBadge });
                    },
                  }),
                  r.event_type === "MIGRATION" && r.status === "APPLIED"
                    ? el("button", {
                        type: "button",
                        className: "btn btn-xs",
                        text: "撤销",
                        onClick: (e) => {
                          e.stopPropagation();
                          openRollbackFlowModal(this, {
                            changeIds: [r.id],
                            titlePrefix: `撤销变更 #${r.id} · ${r.schema_name}.${r.table_name}`,
                          });
                        },
                      })
                    : null
                ),
            },
          ],
        });

    const totalLogs = Number(data.total || logs.length);
    const pagerBar =
      !isEffective && totalLogs > logs.length
        ? el(
            "div",
            { className: "cl-pagination-bar" },
            el("span", { text: `当前显示 1–${logs.length} / 共 ${totalLogs} 条` }),
            el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm",
              text: "加载更多 (+200)",
              onClick: () => {
                this.limit = Math.min(1000, this.limit + 200);
                this.load({ silent: true });
              },
            })
          )
        : null;

    this._renderBatchBar();
    clearEl(this.view.subbarMount, subbar);
    clearEl(this.view.gridMount, cpStrip, grid.root, pagerBar, this._batchBarMount);
    this._grid = grid;
  }
}
