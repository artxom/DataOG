/**
 * 「方案集」视图：可复用单表/多表迁移方案、轻定时 Cron 开关、一键带参运行与 Sidecar CLI 导出 (views/plans_view.js)
 */

import { clearEl, el } from "/js/core/dom.js";
import { Modal } from "/js/ui/modal.js";
import { Toast } from "/js/ui/toast.js";
import { migratorApi } from "../api.js";
import { formatEncodingLabel } from "./csv_components.js";
import { openCliExportSheet } from "./sheets.js";

export class PlansView {
  constructor(hooks) {
    this.hooks = hooks;
    this.root = el("div", { className: "dm-scroll" });
    this.stage = el("div", { className: "dm-stage" });
    this.root.appendChild(this.stage);
    this.plans = [];
  }

  async load() {
    try {
      const res = await migratorApi.listPlans();
      this.plans = res.items || [];
      this.render();
    } catch (err) {
      Toast.error(err.message || "加载方案集失败");
    }
  }

  _connName(id) {
    const c = (this.hooks.getConnections() || []).find((x) => x.connection_id === id);
    return c ? c.name : id || "本地归档";
  }

  _openScheduleModal(plan) {
    const cur = plan.schedule || { cron_expr: "30 2 * * *", enabled: false, skip_if_running: true };
    const cronInp = el("input", {
      type: "text",
      className: "mac-input mono",
      value: cur.cron_expr || "30 2 * * *",
      style: { width: "100%" },
    });
    let enabled = Boolean(cur.enabled);
    let skipRunning = cur.skip_if_running !== false;

    const swEn = el("button", {
      type: "button",
      className: `dm-switch ${enabled ? "is-on" : ""}`,
      onClick: () => {
        enabled = !enabled;
        swEn.classList.toggle("is-on", enabled);
      },
    });
    const swSkip = el("button", {
      type: "button",
      className: `dm-switch ${skipRunning ? "is-on" : ""}`,
      onClick: () => {
        skipRunning = !skipRunning;
        swSkip.classList.toggle("is-on", skipRunning);
      },
    });

    Modal.open({
      title: `轻定时调度 · ${plan.name}`,
      width: "min(480px, 92vw)",
      body: el(
        "div",
        { style: { display: "flex", flexDirection: "column", gap: "12px" } },
        el("div", {
          className: "dm-muted",
          text: "Data.O.G 运行期间按 5 段 Cron 自动触发；若需服务器 7×24 脱离桌面运行，请使用「导出 CLI」。",
        }),
        el(
          "div",
          { className: "dm-card dm-list" },
          el("div", { className: "dm-row" }, el("span", { className: "dm-title-sm", text: "启用本地定时" }), swEn),
          el("div", { className: "dm-row" }, el("span", { className: "dm-title-sm", text: "防并发重入（上次未完则跳过）" }), swSkip),
          el(
            "div",
            { className: "dm-row", style: { flexDirection: "column", alignItems: "stretch" } },
            el("span", { className: "dm-title-sm", text: "Cron 表达式（分 时 日 月 周）" }),
            cronInp
          )
        )
      ),
      footer: [
        el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close("cancel") }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: "保存定时",
          onClick: async (e) => {
            const btn = e.currentTarget;
            if (btn.disabled) return;
            btn.disabled = true;
            btn.textContent = "保存中...";
            try {
              await migratorApi.updateSchedule(plan.plan_id, {
                cron_expr: cronInp.value.trim(),
                enabled,
                skip_if_running: skipRunning,
                variables: plan.variables || {},
              });
              Toast.success("定时配置已更新");
              Modal.close("saved");
              await this.load();
            } catch (err) {
              Toast.error(err.message || "保存定时失败");
            } finally {
              btn.disabled = false;
              btn.textContent = "保存定时";
            }
          },
        }),
      ],
    });
  }

  render() {
    clearEl(this.stage);

    this.stage.appendChild(
      el(
        "div",
        { className: "dm-flex-between" },
        el(
          "div",
          {},
          el("div", { style: { fontSize: "16px", fontWeight: "700" }, text: "可复用迁移方案集" }),
          el("div", {
            className: "dm-muted",
            text: "随团队工作区 .dataog.db 安全流转（零密码），支持一键运行、本地轻定时与无界面 Sidecar CLI 导出",
          })
        ),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: "+ 新建方案",
          onClick: () => this.hooks.onGoNewWizard?.(),
        })
      )
    );

    if (!this.plans.length) {
      this.stage.appendChild(
        el(
          "div",
          { className: "dm-card dm-card-pad", style: { textAlign: "center", padding: "36px 20px" } },
          el("div", { className: "dm-title-sm", text: "暂无已保存的迁移方案" }),
          el("div", {
            className: "dm-muted",
            style: { marginTop: "6px" },
            text: "在「新建迁移」第 2 步完成体检后点击「保存为方案」，即可在此反复一键执行或导出命令行调度。",
          })
        )
      );
      return;
    }

    const listCard = el("div", { className: "dm-card dm-list" });
    for (const plan of this.plans) {
      const sched = plan.schedule;
      const sw = el("button", {
        type: "button",
        className: `dm-switch ${sched?.enabled ? "is-on" : ""}`,
        title: "快速开关轻定时",
        onClick: async (e) => {
          const btn = e.currentTarget;
          if (btn.disabled) return;
          btn.disabled = true;
          try {
            await migratorApi.updateSchedule(plan.plan_id, {
              cron_expr: sched?.cron_expr || "30 2 * * *",
              enabled: !sched?.enabled,
              skip_if_running: true,
              variables: plan.variables || {},
            });
            Toast.success(!sched?.enabled ? "已开启本地轻定时" : "已关闭本地轻定时");
            await this.load();
          } catch (err) {
            Toast.error(err.message || "切换定时失败");
          } finally {
            btn.disabled = false;
          }
        },
      });

      const srcDisplay =
        plan.job_mode === "csv_import"
          ? "本地 CSV"
          : plan.job_mode === "restore"
          ? "本地归档"
          : this._connName(plan.src_conn_id);
      const expOpts = plan.csv_export_options || plan.advanced?.csv_export_options || {};
      const tgtDisplay =
        plan.job_mode === "export"
          ? `.dogarc (${plan.archive_compression})`
          : plan.job_mode === "csv_export"
          ? `CSV (${formatEncodingLabel(expOpts.encoding || "utf-8-bom")}${expOpts.compression === "gzip" ? "·GZ" : ""})`
          : this._connName(plan.tgt_conn_id);
      const modeDetail =
        plan.job_mode === "csv_export"
          ? expOpts.output_mode === "local"
            ? "保存到本机"
            : "浏览器下载"
          : plan.write_mode;
      const subText = `${srcDisplay} → ${tgtDisplay} · ${modeDetail} · ${
        sched?.enabled ? `下次 ${sched.next_run_at || sched.cron_expr}` : "手动触发"
      }`;

      const hasCompareTables = (plan.tables || []).some((t) => Boolean(t.compare_table_key));
      const actionBtns = [
        sw,
        el("button", {
          type: "button",
          className: "mac-btn",
          style: { padding: "4px 10px", fontSize: "12px" },
          text: "编辑",
          onClick: () => this.hooks.onEditPlan?.(plan),
        }),
      ];
      if (plan.job_mode === "db2db") {
        actionBtns.push(
          el("button", {
            type: "button",
            className: "mac-btn",
            style: { padding: "4px 10px", fontSize: "12px" },
            title: "从工作区「数据对比」拉取最新表/列映射快照（保留已配脱敏与源端表达式）",
            text: "刷新映射",
            onClick: async (e) => {
              const btn = e.currentTarget;
              if (btn.disabled) return;
              btn.disabled = true;
              btn.textContent = "刷新中...";
              try {
                const res = await migratorApi.refreshPlanCompare(plan.plan_id);
                if (res.refreshed_count > 0) {
                  Toast.success(`已从数据对比刷新 ${res.refreshed_count}/${res.total_tables} 张表映射`);
                } else {
                  Toast.info("当前方案中未命中可刷新的数据对比表对");
                }
                await this.load();
              } catch (err) {
                Toast.error(err.message || "刷新对比映射失败");
              } finally {
                btn.disabled = false;
                btn.textContent = "刷新映射";
              }
            },
          })
        );
      }
      actionBtns.push(
        el("button", {
          type: "button",
          className: "mac-btn",
          style: { padding: "4px 10px", fontSize: "12px" },
          text: "定时",
          onClick: () => this._openScheduleModal(plan),
        }),
        el("button", {
          type: "button",
          className: "mac-btn",
          style: { padding: "4px 10px", fontSize: "12px" },
          text: "导出 CLI",
          onClick: async (e) => {
            const btn = e.currentTarget;
            if (btn.disabled) return;
            btn.disabled = true;
            btn.textContent = "导出中...";
            try {
              const res = await migratorApi.exportPlanCli(plan.plan_id);
              openCliExportSheet({ bundle: res.bundle });
            } catch (err) {
              Toast.error(err.message || "导出 CLI 失败");
            } finally {
              btn.disabled = false;
              btn.textContent = "导出 CLI";
            }
          },
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          style: { padding: "4px 12px", fontSize: "12px" },
          text: "一键运行",
          onClick: async (e) => {
            const btn = e.currentTarget;
            if (btn.disabled) return;
            btn.disabled = true;
            btn.textContent = "启动中...";
            try {
              const res = await migratorApi.runPlan(plan.plan_id, plan.variables || {});
              this.hooks.onAttachJob?.(res.job_id || res.job?.job_id, res.job);
            } catch (err) {
              Toast.error(err.message || "运行方案失败");
            } finally {
              btn.disabled = false;
              btn.textContent = "一键运行";
            }
          },
        }),
        el("button", {
          type: "button",
          className: "mac-btn",
          style: { padding: "4px 8px", fontSize: "12px" },
          title: "删除方案",
          text: "删除",
          onClick: async (e) => {
            const btn = e.currentTarget;
            if (btn.disabled) return;
            const ok = await Modal.confirm({
              title: "删除方案",
              message: `确定删除迁移方案「${plan.name}」吗？`,
              confirmText: "删除",
              danger: true,
            });
            if (!ok) return;
            btn.disabled = true;
            btn.textContent = "删除中...";
            try {
              await migratorApi.deletePlan(plan.plan_id);
              Toast.success("方案已删除");
              await this.load();
            } catch (err) {
              Toast.error(err.message || "删除方案失败");
            } finally {
              btn.disabled = false;
              btn.textContent = "删除";
            }
          },
        })
      );

      listCard.appendChild(
        el(
          "div",
          { className: "dm-row" },
          el(
            "div",
            { style: { minWidth: "0", flex: "1" } },
            el(
              "div",
              { className: "dm-flex-row" },
              el("span", { className: "dm-title-sm", text: plan.name }),
              plan.job_mode === "csv_import" ? el("span", { className: "dm-tag dm-tag-info", text: "CSV 导入" }) : null,
              plan.job_mode === "csv_export" ? el("span", { className: "dm-tag dm-tag-ok", text: "CSV 导出" }) : null,
              el("span", {
                className: "dm-tag dm-tag-muted tnum",
                text:
                  plan.job_mode === "csv_export" && (plan.tables || []).some((t) => t.source_sql)
                    ? "自定义 SQL"
                    : `${plan.tables?.length || 0} 表`,
              }),
              hasCompareTables ? el("span", { className: "dm-tag dm-tag-ok", text: "对比映射" }) : null
            ),
            el("div", { className: "dm-muted", style: { marginTop: "4px" }, text: subText })
          ),
          el("div", { className: "dm-flex-row" }, ...actionBtns)
        )
      );
    }

    this.stage.appendChild(listCard);
  }
}
