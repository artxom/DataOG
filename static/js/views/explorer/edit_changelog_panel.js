/**
 * Data.O.G 数据探查在线编辑变更日志与一键在线回滚面板 (EditChangelogPanel)
 *
 * 能力：
 * - 按「仅当前表 / 当前连接 / 全部连接」筛选 Layer 2 本地私有审计日志；
 * - 展示每次提交/回滚批次的增删改统计、定位键策略、前后值 Diff 对比明细；
 * - 支持复制/下载逆向回滚 SQL、填入 SQL 编辑器，以及触发 4 位验证码保护的「一键在线回滚」。
 */

import { explorerApi } from "../../api/explorer_api.js";
import { badge, clearEl, copyText, downloadBlob, el, svgIcon } from "../../core/dom.js";
import { Toast } from "../../ui/toast.js";
import { openRollbackConfirmModal } from "./data_editor_modals.js";

function _fmtVal(v) {
  if (v === null || v === undefined) return "NULL";
  if (v === "") return "(空串)";
  const s = String(v);
  return s.length > 80 ? `${s.slice(0, 80)}…` : s;
}

export class EditChangelogPanel {
  /**
   * @param {{
   *   onSendSqlToEditor?: (sqlText: string) => void,
   *   onRolledBack?: (batch: any) => void,
   *   runTracked?: (title: string, fn: Function, opts?: any) => Promise<any>,
   * }} callbacks
   */
  constructor(callbacks = {}) {
    this.callbacks = callbacks;
    this.scope = "table"; // "table" | "connection" | "all"
    this.connectionId = "";
    this.schemaName = "";
    this.tableName = "";
    this.batches = [];
    this.loading = false;
    this.expandedBatchIds = new Set();
    this.batchDetails = new Map();

    this.root = el("div", { className: "de-log-panel" });
  }

  setContext({ connectionId = "", schemaName = "", tableName = "" } = {}) {
    this.connectionId = connectionId || "";
    this.schemaName = schemaName || "";
    this.tableName = tableName || "";
    if (!this.tableName && this.scope === "table") {
      this.scope = this.connectionId ? "connection" : "all";
    }
  }

  async refresh() {
    this.loading = true;
    this.render();
    try {
      const query = { limit: 100 };
      if (this.scope === "table" && this.connectionId && this.tableName) {
        query.connectionId = this.connectionId;
        query.schemaName = this.schemaName;
        query.tableName = this.tableName;
      } else if (this.scope === "connection" && this.connectionId) {
        query.connectionId = this.connectionId;
      }
      const res = await explorerApi.listEditLogs(query);
      this.batches = res.batches || [];
    } catch (err) {
      Toast.error(err.message || "加载数据变更日志失败");
    } finally {
      this.loading = false;
      this.render();
    }
  }

  async _toggleExpand(batchId) {
    if (this.expandedBatchIds.has(batchId)) {
      this.expandedBatchIds.delete(batchId);
      this.render();
      return;
    }
    this.expandedBatchIds.add(batchId);
    if (!this.batchDetails.has(batchId)) {
      try {
        const res = await explorerApi.getEditLogDetail(batchId);
        if (res.batch) {
          this.batchDetails.set(batchId, res.batch);
        }
      } catch (err) {
        Toast.error(err.message || "加载批次明细失败");
      }
    }
    this.render();
  }

  _handleRollbackClick(batch) {
    openRollbackConfirmModal({
      batch,
      onConfirmRollback: async ({ challengeId, verificationCode, note }) => {
        const execFn = ({ taskId, signal } = {}) =>
          explorerApi.rollbackEditBatch(
            batch.batch_id,
            {
              challenge_id: challengeId,
              verification_code: verificationCode,
              note,
            },
            { taskId, signal }
          );

        const res = this.callbacks.runTracked
          ? await this.callbacks.runTracked(
              `一键回滚批次 ${batch.batch_id}`,
              async ({ taskId, signal }) => execFn({ taskId, signal }),
              { prefix: "rbk" }
            )
          : await execFn({});

        Toast.success(res.message || "数据回滚成功");
        this.batchDetails.delete(batch.batch_id);
        await this.refresh();
        this.callbacks.onRolledBack?.(batch);
      },
    });
  }

  _renderItemDiffCard(item) {
    const op = String(item.op_type || "").toUpperCase();
    const opBadge =
      op === "INSERT"
        ? badge("+ INSERT", "success")
        : op === "DELETE"
        ? badge("− DELETE", "danger")
        : badge("~ UPDATE", "warn");

    const before = item.before_row || {};
    const after = item.after_row || {};
    const changed = item.changed_columns || [];
    const diffPills = [];

    if (op === "UPDATE") {
      const cols = changed.length ? changed : Object.keys(after);
      cols.forEach((col) => {
        diffPills.push(
          el(
            "div",
            { className: "de-diff-row" },
            el("span", { className: "de-diff-col mono", text: col }),
            el("span", { className: "de-diff-old mono", text: _fmtVal(before[col]) }),
            el("span", { className: "de-diff-arrow", text: "→" }),
            el("span", { className: "de-diff-new mono", text: _fmtVal(after[col]) })
          )
        );
      });
    } else if (op === "INSERT") {
      Object.entries(after).forEach(([col, val]) => {
        diffPills.push(
          el(
            "div",
            { className: "de-diff-row" },
            el("span", { className: "de-diff-col mono", text: col }),
            el("span", { className: "de-diff-new mono", text: _fmtVal(val) })
          )
        );
      });
    } else if (op === "DELETE") {
      Object.entries(before).forEach(([col, val]) => {
        diffPills.push(
          el(
            "div",
            { className: "de-diff-row" },
            el("span", { className: "de-diff-col mono", text: col }),
            el("span", { className: "de-diff-old mono", text: _fmtVal(val) })
          )
        );
      });
    }

    return el(
      "div",
      { className: `de-log-item-card is-${op.toLowerCase()}` },
      el(
        "div",
        { className: "de-log-item-head" },
        opBadge,
        el("span", { className: "mono muted", style: { fontSize: "11px" }, text: `#${Number(item.item_index || 0) + 1}` }),
        item.locator_tier ? badge(item.locator_tier, "neutral") : null
      ),
      el("div", { className: "de-diff-grid" }, ...diffPills)
    );
  }

  _renderBatchCard(batch) {
    const isExpanded = this.expandedBatchIds.has(batch.batch_id);
    const detail = this.batchDetails.get(batch.batch_id) || batch;
    const isRollbackRecord = batch.batch_kind === "ROLLBACK";
    const isRolledBack = batch.status === "ROLLED_BACK";
    const targetLabel = `${batch.schema_name ? `${batch.schema_name}.` : ""}${batch.table_name}`;

    const statusBadge = isRollbackRecord
      ? badge("回滚记录", "info")
      : isRolledBack
      ? badge("已回滚", "neutral")
      : badge("已生效", "success");

    const opCounters = [];
    if (batch.insert_count > 0) opCounters.push(badge(`+${batch.insert_count} 新增`, "success"));
    if (batch.update_count > 0) opCounters.push(badge(`~${batch.update_count} 修改`, "warn"));
    if (batch.delete_count > 0) opCounters.push(badge(`-${batch.delete_count} 删除`, "danger"));

    const header = el(
      "div",
      { className: "de-log-card-head" },
      el(
        "div",
        { className: "de-log-card-title" },
        statusBadge,
        el("span", { className: "mono", style: { fontWeight: "600" }, text: targetLabel }),
        badge(`${batch.connection_name || batch.connection_id} · ${batch.db_type}`, "neutral"),
        ...opCounters
      ),
      el(
        "div",
        { className: "de-log-card-meta" },
        el("span", { className: "mono muted", style: { fontSize: "11px" }, text: `${batch.created_at} · ${batch.elapsed_ms} ms` }),
        el("button", {
          type: "button",
          className: "btn btn-xs btn-ghost",
          text: isExpanded ? "收起明细" : "查看明细 / SQL",
          onClick: () => this._toggleExpand(batch.batch_id),
        }),
        batch.rollback_sql_text
          ? el(
              "button",
              {
                type: "button",
                className: "btn btn-xs btn-ghost",
                title: "复制本批次完整逆向回滚 SQL",
                onClick: async () => {
                  const ok = await copyText(batch.rollback_sql_text);
                  if (ok) Toast.success("已复制回滚 SQL");
                },
              },
              svgIcon("copy", 12),
              " 复制回滚 SQL"
            )
          : null,
        batch.rollback_sql_text
          ? el(
              "button",
              {
                type: "button",
                className: "btn btn-xs btn-ghost",
                title: "下载 .sql 回滚脚本文件",
                onClick: () => {
                  const content = `-- Data.O.G 回滚脚本\n-- 原批次: ${batch.batch_id} (${batch.created_at})\n-- 目标表: ${targetLabel}\n\n${batch.rollback_sql_text}\n`;
                  downloadBlob(new Blob([content], { type: "text/sql;charset=utf-8" }), `rollback_${batch.table_name}_${batch.batch_id}.sql`);
                  Toast.success("已导出回滚脚本 .sql");
                },
              },
              svgIcon("download", 12)
            )
          : null,
        !isRollbackRecord && !isRolledBack
          ? el(
              "button",
              {
                type: "button",
                className: "mac-btn mac-btn-sm de-btn-soft-danger",
                onClick: () => this._handleRollbackClick(batch),
              },
              svgIcon("refresh", 12),
              " 一键回滚"
            )
          : null
      )
    );

    const subInfo = [];
    if (batch.note) {
      subInfo.push(el("span", { className: "de-log-note", text: `备注：${batch.note}` }));
    }
    if (isRolledBack && batch.rolled_back_at) {
      subInfo.push(
        el("span", {
          className: "muted",
          style: { fontSize: "11.5px" },
          text: `已于 ${batch.rolled_back_at} 回滚（回滚批次 ${batch.rolled_back_by_batch_id}）`,
        })
      );
    }
    if (isRollbackRecord && batch.rollback_of_batch_id) {
      subInfo.push(
        el("span", {
          className: "muted",
          style: { fontSize: "11.5px" },
          text: `对应原变更批次：${batch.rollback_of_batch_id}`,
        })
      );
    }

    let detailBody = null;
    if (isExpanded) {
      const items = detail.items || [];
      detailBody = el(
        "div",
        { className: "de-log-card-body" },
        items.length
          ? el("div", { className: "de-log-items-list" }, ...items.map((it) => this._renderItemDiffCard(it)))
          : el("div", { className: "muted", style: { fontSize: "12px" }, text: "正在加载明细..." }),
        el(
          "div",
          { className: "de-log-sql-grid" },
          el(
            "div",
            { className: "de-sql-preview-box" },
            el(
              "div",
              { className: "de-sql-preview-head" },
              el("span", { style: { fontWeight: "600", fontSize: "11.5px" }, text: "正向执行 SQL" }),
              el("button", {
                type: "button",
                className: "btn btn-xs btn-ghost",
                text: "填入编辑器",
                onClick: () => this.callbacks.onSendSqlToEditor?.(detail.forward_sql_text || ""),
              })
            ),
            el("pre", { className: "de-sql-pre mono", text: detail.forward_sql_text || "-- 无" })
          ),
          el(
            "div",
            { className: "de-sql-preview-box" },
            el(
              "div",
              { className: "de-sql-preview-head" },
              el("span", { style: { fontWeight: "600", fontSize: "11.5px" }, text: "逆向回滚 SQL (LIFO)" }),
              el("button", {
                type: "button",
                className: "btn btn-xs btn-ghost",
                text: "填入编辑器",
                onClick: () => this.callbacks.onSendSqlToEditor?.(detail.rollback_sql_text || ""),
              })
            ),
            el("pre", { className: "de-sql-pre mono", text: detail.rollback_sql_text || "-- 无" })
          )
        )
      );
    }

    return el(
      "article",
      { className: `de-log-card ${isRolledBack ? "is-rolled-back" : ""} ${isRollbackRecord ? "is-rollback-entry" : ""}`.trim() },
      header,
      subInfo.length ? el("div", { className: "de-log-subinfo" }, ...subInfo) : null,
      detailBody
    );
  }

  render() {
    const scopeSeg = el(
      "div",
      { className: "seg-group", role: "tablist", "aria-label": "变更日志筛选范围" },
      el("button", {
        type: "button",
        className: `seg-btn ${this.scope === "table" ? "is-active" : ""}`.trim(),
        disabled: !this.tableName,
        text: this.tableName ? `当前表 (${this.tableName})` : "当前表",
        onClick: () => {
          this.scope = "table";
          this.refresh();
        },
      }),
      el("button", {
        type: "button",
        className: `seg-btn ${this.scope === "connection" ? "is-active" : ""}`.trim(),
        disabled: !this.connectionId,
        text: "当前连接",
        onClick: () => {
          this.scope = "connection";
          this.refresh();
        },
      }),
      el("button", {
        type: "button",
        className: `seg-btn ${this.scope === "all" ? "is-active" : ""}`.trim(),
        text: "全部连接",
        onClick: () => {
          this.scope = "all";
          this.refresh();
        },
      })
    );

    const toolbar = el(
      "div",
      { className: "de-log-toolbar" },
      scopeSeg,
      el("span", {
        className: "muted",
        style: { fontSize: "11.5px", marginLeft: "6px" },
        text: "仅留存于本机私有安全库，绝不随团队工作区导出",
      }),
      el(
        "button",
        {
          type: "button",
          className: "mac-btn mac-btn-sm",
          style: { marginLeft: "auto" },
          disabled: this.loading,
          onClick: () => this.refresh(),
        },
        svgIcon("refresh", 13),
        this.loading ? " 刷新中..." : " 刷新日志"
      )
    );

    const listArea = el(
      "div",
      { className: "de-log-list" },
      this.batches.length
        ? this.batches.map((b) => this._renderBatchCard(b))
        : el("div", {
            className: "grid-empty",
            text: this.loading ? "正在读取本地私有变更日志..." : "暂无数据在线修改记录",
          })
    );

    clearEl(this.root, toolbar, listArea);
  }
}
