/**
 * Data.O.G v5.0.0「数据比对」Tab 4：历史回执 (history_pane.js)
 * Apple Wallet 交易账单式历史记录列表，点选任意回执即可原样查阅 Apple Pay 风格详情单与重导报告。
 */

import { badge, clearEl, el, svgIcon } from "../../core/dom.js";
import { Modal } from "../../ui/modal.js";
import { Toast } from "../../ui/toast.js";
import { comparatorApi } from "./api.js";
import { renderReceiptCard } from "./reconcile_pane.js";

const STATUS_BADGE = {
  matched: { label: "全量一致", tone: "success" },
  diff: { label: "存在差异", tone: "warn" },
  failed: { label: "执行失败", tone: "danger" },
  cancelled: { label: "已停止", tone: "neutral" },
  running: { label: "核对中", tone: "info" },
};

export class HistoryWalletPane {
  constructor({ onReRunWithConfig = null } = {}) {
    this.onReRunWithConfig = onReRunWithConfig;
    this.activeLinkId = "";
    this.filterByLink = false;
    this.runs = [];
    this.selectedRun = null;
    this.loading = false;

    this.root = el("div", { className: "cmp-centered" });
  }

  async hydrate({ activeLinkId = "" } = {}) {
    this.activeLinkId = activeLinkId;
    await this.reload();
  }

  async reload() {
    this.loading = true;
    this.render();
    try {
      const res = await comparatorApi.listReconcileRuns({
        linkId: this.filterByLink ? this.activeLinkId : "",
        limit: 50,
      });
      this.runs = res.runs || [];
    } catch (err) {
      Toast.error(err.message);
      this.runs = [];
    } finally {
      this.loading = false;
      this.render();
    }
  }

  async openRunDetail(runId) {
    try {
      const res = await comparatorApi.getReconcileRun(runId);
      this.selectedRun = res.run || null;
      this.render();
    } catch (err) {
      Toast.error(err.message);
    }
  }

  render() {
    if (this.selectedRun) {
      clearEl(
        this.root,
        renderReceiptCard(this.selectedRun, {
          onBack: () => {
            this.selectedRun = null;
            this.render();
          },
          onRunAgain: () => {
            const copy = this.selectedRun;
            this.selectedRun = null;
            this.onReRunWithConfig?.(copy);
          },
        })
      );
      return;
    }

    const headBar = el(
      "div",
      { style: { display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "14px" } },
      el(
        "div",
        { className: "seg-group" },
        ...[
          { val: false, label: "全部链路" },
          { val: true, label: "仅当前链路" },
        ].map((opt) =>
          el("button", {
            type: "button",
            className: `seg-btn ${this.filterByLink === opt.val ? "is-active" : ""}`,
            text: opt.label,
            onClick: () => {
              this.filterByLink = opt.val;
              this.reload();
            },
          })
        )
      ),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm",
        text: "刷新记录",
        onClick: () => this.reload(),
      })
    );

    if (this.loading && !this.runs.length) {
      clearEl(this.root, headBar, el("div", { className: "cmp-card cmp-empty-state", text: "正在加载历史核对回执..." }));
      return;
    }

    if (!this.runs.length) {
      clearEl(
        this.root,
        headBar,
        el(
          "div",
          { className: "cmp-card" },
          el(
            "div",
            { className: "cmp-empty-state" },
            svgIcon("history", 30),
            el("h3", { style: { margin: "4px 0 0", fontSize: "15.5px", color: "var(--os-text)" }, text: "暂无数据核对历史回执" }),
            el("div", { style: { fontSize: "12.5px" }, text: "每次在「数据核对」完成的核对批次都会自动生成带 SHA-256 存证的回执单" })
          )
        )
      );
      return;
    }

    const listCard = el(
      "div",
      { className: "cmp-card is-flush" },
      ...this.runs.map((r) => {
        const sb = STATUS_BADGE[r.status] || { label: r.status, tone: "neutral" };
        const sec = (Number(r.elapsed_ms || 0) / 1000).toFixed(1);
        return el(
          "div",
          {
            className: "cmp-wallet-row",
            role: "button",
            tabindex: "0",
            onClick: () => this.openRunDetail(r.run_id),
            onKeydown: (e) => {
              if (e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                this.openRunDetail(r.run_id);
              }
            },
          },
          el(
            "div",
            { style: { minWidth: "0", flex: "1" } },
            el(
              "div",
              { style: { display: "flex", alignItems: "center", gap: "8px" } },
              el("span", { className: "mono", style: { fontWeight: "600", fontSize: "13px" }, text: r.batch_code || r.run_id }),
              el("span", { style: { fontSize: "12.5px", color: "var(--os-text-secondary)" }, text: r.link_name || "" })
            ),
            el("div", {
              className: "cmp-group-sub cmp-tabular",
              text: `${r.created_at || ""} · ${r.completed_tables || 0}/${r.total_tables || 0} 表 · 差异 ${Number(r.total_diff_rows || 0).toLocaleString()} 行 · 豁免 ${Number(r.total_exempt_cells || 0).toLocaleString()} · ${sec}s`,
            })
          ),
          el(
            "div",
            { style: { display: "flex", alignItems: "center", gap: "8px", flexShrink: "0" } },
            badge(sb.label, sb.tone),
            el(
              "button",
              {
                type: "button",
                className: "cmp-icon-btn",
                title: "删除此回执",
                onClick: async (e) => {
                  e.stopPropagation();
                  const ok = await Modal.confirm({
                    title: "删除历史回执",
                    message: `确定删除批次 ${r.batch_code} 的历史回执记录吗？`,
                    confirmText: "删除",
                    danger: true,
                  });
                  if (!ok) return;
                  await comparatorApi.deleteReconcileRun(r.run_id);
                  Toast.success("已删除历史回执");
                  this.reload();
                },
              },
              svgIcon("trash", 13)
            )
          )
        );
      })
    );

    clearEl(this.root, headBar, listCard);
  }
}
