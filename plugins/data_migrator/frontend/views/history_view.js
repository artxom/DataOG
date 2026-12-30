/**
 * 「历史回执」视图：Apple Wallet 交易账单式不可篡改审计回执、断点续跑与遗留索引一键恢复 (views/history_view.js)
 */

import { clearEl, el } from "/js/core/dom.js";
import { Toast } from "/js/ui/toast.js";
import { migratorApi } from "../api.js";
import { fmtBytes, fmtDuration, shortEngineLabel, stripCsvPrefix } from "./csv_components.js";
import { buildCsvFormatTags, toastRevealResult } from "./csv_sheets.js";
import { openDiagnosticLogSheet, openSqlProofSheet } from "./sheets.js";

function shortHistoryEngineLabel(raw) {
  const txt = String(raw || "");
  if (!txt) return "-";
  if (txt === "reconciler") return "并发轧差";
  if (txt === "guard") return "安全护栏";
  if (txt === "index_guard") return "索引守卫";
  return shortEngineLabel(txt);
}

const ACTION_LABELS = {
  migration: "库到库迁移",
  csv_import: "CSV 极速导入",
  csv_export: "CSV 极速导出",
  archive_export: "本地归档导出",
  archive_restore: "归档还原",
  reconcile: "跨库轧差验收",
  index_restore: "二级索引恢复",
  write_blocked: "拦截越权写入",
  guard_change: "环境写锁变更",
};

export class HistoryView {
  constructor(hooks) {
    this.hooks = hooks;
    this.root = el("div", { className: "dm-scroll" });
    this.stage = el("div", { className: "dm-stage dm-stage-wide" });
    this.root.appendChild(this.stage);

    this.receipts = [];
    this.pendingIndexes = [];
    this.selectedId = "";
  }

  async load() {
    try {
      const res = await migratorApi.listReceipts(80);
      this.receipts = res.items || [];
      this.pendingIndexes = res.pending_indexes || [];
      if (!this.selectedId && this.receipts.length) {
        this.selectedId = this.receipts[0].receipt_id;
      }
      this.render();
    } catch (err) {
      Toast.error(err.message || "加载历史回执失败");
    }
  }

  render() {
    clearEl(this.stage);

    // 遗留未恢复二级索引醒目一键恢复栏
    if (this.pendingIndexes.length) {
      const banner = el("div", { className: "dm-card dm-list" });
      for (const bk of this.pendingIndexes) {
        banner.appendChild(
          el(
            "div",
            { className: "dm-row", style: { background: "color-mix(in srgb, var(--status-warn) 10%, transparent)" } },
            el(
              "div",
              {},
              el("div", {
                className: "dm-title-sm",
                text: `存在待补建二级索引：${bk.schema_name ? bk.schema_name + "." : ""}${bk.table_name} (${bk.index_count} 项)`,
              }),
              el("div", { className: "dm-muted", text: `备份编号 ${bk.backup_id} · 采用合并防覆盖留存` })
            ),
            el("button", {
              type: "button",
              className: "mac-btn mac-btn-primary",
              text: "一键恢复索引",
              onClick: async (e) => {
                const btn = e.currentTarget;
                if (btn.disabled) return;
                btn.disabled = true;
                btn.textContent = "恢复中...";
                try {
                  const res = await migratorApi.restoreIndexBackup(bk.backup_id);
                  Toast.success(res.result?.ok ? "已成功恢复全部索引并刷新统计信息" : "部分索引恢复异常，请查审计明细");
                  await this.load();
                  this.hooks.onRefreshOverview?.();
                } catch (err) {
                  Toast.error(err.message || "恢复索引失败");
                } finally {
                  btn.disabled = false;
                  btn.textContent = "一键恢复索引";
                }
              },
            })
          )
        );
      }
      this.stage.appendChild(banner);
    }

    if (!this.receipts.length) {
      this.stage.appendChild(
        el(
          "div",
          { className: "dm-card dm-card-pad", style: { textAlign: "center", padding: "40px 20px" } },
          el("div", { className: "dm-title-sm", text: "暂无执行回执与审计记录" }),
          el("div", {
            className: "dm-muted",
            style: { marginTop: "6px" },
            text: "所有迁移作业、轧差核对、索引恢复及越权写拦截均会自动生成带 SHA-256 存证的不可篡改回执。",
          })
        )
      );
      return;
    }

    const cur = this.receipts.find((r) => r.receipt_id === this.selectedId) || this.receipts[0];
    this.selectedId = cur.receipt_id;

    // 左侧 Wallet 交易账单列表
    const leftList = el("div", { className: "dm-card dm-list" });
    for (const r of this.receipts) {
      const dotCls =
        r.status === "done" || r.status === "ok" || r.status === "matched"
          ? "dm-dot-ok"
          : r.status === "paused" || r.status === "partial"
          ? "dm-dot-warn"
          : "dm-dot-danger";
      const isDiagItem = Boolean(r.summary?.diagnostic_mode || r.summary?.diagnostic_summary?.enabled);
      leftList.appendChild(
        el(
          "button",
          {
            type: "button",
            className: `dm-wallet-item ${r.receipt_id === cur.receipt_id ? "is-selected" : ""}`.trim(),
            onClick: () => {
              this.selectedId = r.receipt_id;
              this.render();
            },
          },
          el(
            "div",
            { className: "dm-flex-between" },
            el("span", { className: "dm-title-sm", text: ACTION_LABELS[r.action_type] || r.action_type }),
            el(
              "div",
              { className: "dm-flex-row", style: { gap: "5px" } },
              isDiagItem ? el("span", { className: "dm-tag dm-tag-uat", style: { padding: "1px 6px", fontSize: "10px" }, text: "诊断" }) : null,
              el("span", { className: `dm-dot ${dotCls}` })
            )
          ),
          el("div", {
            className: "dm-muted",
            style: { overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" },
            text: r.target_label || r.source_label || r.receipt_id,
          }),
          el("div", { className: "dm-muted tnum", text: r.created_at })
        )
      );
    }

    // 右侧回执单详情
    const detail = el("div", { className: "dm-card dm-card-pad", style: { display: "flex", flexDirection: "column", gap: "14px" } });
    const summary = cur.summary || {};
    const statusOk = ["done", "ok", "matched"].includes(cur.status);
    const canResume = Boolean(cur.job_id) && ["paused", "aborted", "failed", "partial"].includes(cur.status);

    detail.appendChild(
      el(
        "div",
        { className: "dm-flex-between" },
        el(
          "div",
          {},
          el("div", { style: { fontSize: "16px", fontWeight: "700" }, text: ACTION_LABELS[cur.action_type] || cur.action_type }),
          el("div", {
            className: "dm-muted tnum",
            text: `${cur.receipt_id} · ${cur.source_label || "-"} → ${cur.target_label || "-"} · ${cur.created_at}`,
          })
        ),
        el("span", {
          className: statusOk ? "dm-tag dm-tag-ok" : cur.status === "blocked" ? "dm-tag dm-tag-prod" : "dm-tag dm-tag-uat",
          text: `${cur.status}${cur.digest_valid ? " · 验签有效" : " · 摘要异常"}`,
        })
      )
    );

    const isCsvExport = cur.action_type === "csv_export";
    const exportedFiles = Array.isArray(summary.exported_files) ? summary.exported_files : [];
    const totalExportBytes = exportedFiles.reduce((acc, f) => acc + Number(f.bytes || 0), 0) || Number(summary.bytes_done || 0);
    const kpiItems = isCsvExport
      ? [
          ["执行引擎", shortHistoryEngineLabel(cur.engine_used)],
          ["导出行数", summary.total_rows !== undefined ? Number(summary.total_rows).toLocaleString() : "-"],
          ["输出体积 / 耗时", `${fmtBytes(totalExportBytes)} · ${fmtDuration(cur.elapsed_ms)}`],
        ]
      : [
          ["执行引擎", shortHistoryEngineLabel(cur.engine_used)],
          [
            cur.action_type === "csv_import" ? "导入行数" : "写入行数",
            summary.total_rows !== undefined ? Number(summary.total_rows).toLocaleString() : "-",
          ],
          ["总耗时", cur.elapsed_ms >= 1000 ? fmtDuration(cur.elapsed_ms) : `${cur.elapsed_ms || 0} ms`],
        ];

    detail.appendChild(
      el(
        "div",
        { className: "dm-kpi-grid", style: { gridTemplateColumns: "repeat(3, minmax(0, 1fr))" } },
        kpiItems.map(([k, v]) =>
          el("div", { className: "dm-kpi-tile", title: cur.engine_used || "" }, el("div", { className: "dm-kpi-val tnum", text: v }), el("div", { className: "dm-kpi-lbl", text: k }))
        )
      )
    );

    const errDetails = Array.isArray(summary.error_details) ? summary.error_details : [];
    const rawErrors = Array.isArray(summary.errors) ? summary.errors : [];
    const hasFailure =
      Boolean(summary.reason) ||
      errDetails.length > 0 ||
      rawErrors.length > 0 ||
      ["failed", "partial", "aborted", "blocked"].includes(cur.status);

    const openCurDiag = (focusTable = "", initialTab = "") =>
      openDiagnosticLogSheet({
        jobId: cur.job_id || "",
        receiptId: cur.receipt_id,
        initialReport: cur,
        focusTable,
        initialTab,
      });

    const diagSummary = summary.diagnostic_summary || null;
    const hasDiag = Boolean(summary.diagnostic_mode || diagSummary?.enabled);
    if (hasDiag) {
      const dCounts = diagSummary?.counts || {};
      const slowCnt = Number(dCounts.slow_events || 0);
      const retryFb = Number(dCounts.retries || 0) + Number(dCounts.fallbacks || 0);
      detail.appendChild(
        el(
          "div",
          { className: "dm-diag-summary-strip" },
          el(
            "div",
            { className: "dm-flex-row", style: { minWidth: "0", flex: "1" } },
            el("span", { className: "dm-tag dm-tag-uat", text: "诊断模式" }),
            el("span", { className: "dm-title-sm", text: diagSummary?.primary_bottleneck || "底层轨迹已留存" }),
            el("span", {
              className: "dm-muted tnum",
              text: `${Number(dCounts.trace_events || 0)} 条轨迹 · ${slowCnt} 慢 · ${retryFb} 重试/降级`,
            })
          ),
          el(
            "div",
            { className: "dm-flex-row" },
            el("button", {
              type: "button",
              className: "mac-btn",
              style: { padding: "3px 10px", fontSize: "12px" },
              text: "性能剖析",
              onClick: () => openCurDiag("", "perf"),
            }),
            el("button", {
              type: "button",
              className: "mac-btn",
              style: { padding: "3px 10px", fontSize: "12px" },
              text: "导出慢/错 (.md)",
              onClick: async (e) => {
                const btn = e.currentTarget;
                if (btn.disabled) return;
                btn.disabled = true;
                btn.textContent = "导出中...";
                try {
                  await migratorApi.downloadReceipt(cur.receipt_id, "md", "slow_errors");
                } catch (err) {
                  Toast.error(err.message || "导出诊断报告失败");
                } finally {
                  btn.disabled = false;
                  btn.textContent = "导出慢/错 (.md)";
                }
              },
            })
          )
        )
      );
    }

    if (hasFailure) {
      const firstEd = errDetails[0] || null;
      const errCnt = Math.max(errDetails.length, rawErrors.length, Number(summary.failed_shards || 0), summary.reason ? 1 : 0);
      const previewTxt = firstEd?.message || rawErrors[0] || summary.reason || "作业执行失败，请查看详细日志";
      detail.appendChild(
        el(
          "div",
          { className: "dm-error-summary-card" },
          el(
            "div",
            { className: "dm-flex-between" },
            el(
              "div",
              { className: "dm-flex-row" },
              el("span", { className: "dm-tag dm-tag-prod", text: firstEd?.category || (cur.status === "blocked" ? "写锁拦截" : "执行异常") }),
              firstEd?.stage_label ? el("span", { className: "dm-tag dm-tag-muted", text: firstEd.stage_label }) : null,
              firstEd?.sqlstate ? el("span", { className: "dm-tag dm-tag-uat mono", text: firstEd.sqlstate }) : null,
              el("span", { className: "dm-muted tnum", style: { fontSize: "11.5px" }, text: `共 ${errCnt} 项异常` })
            ),
            el(
              "div",
              { className: "dm-flex-row" },
              el("button", {
                type: "button",
                className: "mac-btn",
                style: { padding: "3px 10px", fontSize: "12px" },
                text: "查看详细日志",
                onClick: () => openCurDiag(""),
              }),
              el("button", {
                type: "button",
                className: "mac-btn",
                style: { padding: "3px 10px", fontSize: "12px" },
                text: "导出 .log",
                onClick: async (e) => {
                  const btn = e.currentTarget;
                  if (btn.disabled) return;
                  btn.disabled = true;
                  btn.textContent = "导出中...";
                  try {
                    await migratorApi.downloadReceipt(cur.receipt_id, "log");
                  } catch (err) {
                    Toast.error(err.message || "导出详细日志失败");
                  } finally {
                    btn.disabled = false;
                    btn.textContent = "导出 .log";
                  }
                },
              })
            )
          ),
          el("div", { className: "dm-error-preview mono", text: previewTxt }),
          firstEd?.hint ? el("div", { className: "dm-muted", style: { fontSize: "12px" }, text: `建议：${firstEd.hint}` }) : null
        )
      );
    }

    if (isCsvExport && exportedFiles.length) {
      const fCard = el("div", { className: "dm-card dm-list" });
      exportedFiles.forEach((f, idx) => {
        const fBtns = [];
        if (f.downloadable && cur.job_id) {
          fBtns.push(
            el("button", {
              type: "button",
              className: "mac-btn",
              style: { padding: "2px 9px", fontSize: "11.5px" },
              text: "下载",
              onClick: async (e) => {
                const btn = e.currentTarget;
                if (btn.disabled) return;
                btn.disabled = true;
                btn.textContent = "下载中...";
                try {
                  await migratorApi.downloadCsvExport(cur.job_id, {
                    part: exportedFiles.length > 1 ? idx : null,
                    fallbackName: f.file_name || "export.csv",
                  });
                } catch (err) {
                  Toast.error(err.message || "下载导出文件失败");
                } finally {
                  btn.disabled = false;
                  btn.textContent = "下载";
                }
              },
            })
          );
        }
        if (f.revealable) {
          fBtns.push(
            el("button", {
              type: "button",
              className: "mac-btn",
              style: { padding: "2px 9px", fontSize: "11.5px" },
              text: "定位",
              onClick: async () => {
                try {
                  const res = await migratorApi.revealCsvExportOutput({
                    job_id: cur.job_id || "",
                    receipt_id: cur.receipt_id || "",
                    file_index: idx,
                  });
                  toastRevealResult(res);
                } catch (err) {
                  Toast.error(err.message || "打开所在目录失败");
                }
              },
            })
          );
        }
        fCard.appendChild(
          el(
            "div",
            { className: "dm-row dm-export-file-row", style: { padding: "9px 12px" } },
            el(
              "div",
              { style: { minWidth: "0", flex: "1" } },
              el(
                "div",
                { className: "dm-flex-row", style: { gap: "6px" } },
                el("span", { className: "mono dm-title-sm", text: f.file_name || `part_${idx + 1}.csv` }),
                ...buildCsvFormatTags(f)
              ),
              el("div", {
                className: "dm-muted mono tnum",
                style: { marginTop: "3px", fontSize: "11.5px" },
                text: `${Number(f.rows || 0).toLocaleString()} 行 · ${fmtBytes(f.bytes)}${f.sha256 ? ` · SHA-256 ${String(f.sha256).slice(0, 12)}` : ""}`,
              }),
              f.display_path
                ? el("div", {
                    className: "dm-muted mono",
                    style: { marginTop: "2px", fontSize: "11px", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" },
                    title: f.display_path,
                    text: f.display_path,
                  })
                : null
            ),
            fBtns.length ? el("div", { className: "dm-flex-row" }, ...fBtns) : null
          )
        );
      });
      detail.appendChild(fCard);
    } else if (Array.isArray(summary.tables) && summary.tables.length) {
      const tCard = el("div", { className: "dm-card dm-list" });
      for (const t of summary.tables) {
        const tErrs = Array.isArray(t.errors) ? t.errors : [];
        const tErrDetails = Array.isArray(t.error_details) ? t.error_details : [];
        const tFailed = t.status === "failed" || tErrs.length > 0 || tErrDetails.length > 0;
        const cleanSrcKey = stripCsvPrefix(t.table_key);
        const leftNodes = [
          el(
            "div",
            { className: "dm-flex-row" },
            el("span", { className: "mono dm-title-sm", text: t.tgt_key ? `${cleanSrcKey} → ${t.tgt_key}` : cleanSrcKey }),
            el("span", {
              className: tFailed ? "dm-tag dm-tag-prod" : "dm-muted tnum",
              text: `${Number(t.rows_done || 0).toLocaleString()} 行 · ${t.status || ""}`,
            })
          ),
        ];
        if (tFailed) {
          const msg = tErrDetails[0]?.message || tErrs[0] || "执行失败";
          leftNodes.push(
            el("div", {
              className: "dm-table-err-line mono",
              title: msg,
              text: `${tErrDetails[0]?.stage_label ? `[${tErrDetails[0].stage_label}] ` : ""}${msg}`,
            })
          );
        }
        if (t.fallback_reason) {
          leftNodes.push(
            el("div", {
              className: "dm-muted mono",
              style: { fontSize: "11px", marginTop: "3px", color: "var(--status-warn, #b45309)" },
              text: `Rust 握手降级：${t.fallback_reason}`,
            })
          );
        }
        const rBtns = [];
        if (tFailed) {
          rBtns.push(
            el("button", {
              type: "button",
              className: "mac-btn",
              style: { padding: "2px 9px", fontSize: "11.5px" },
              text: "失败详情",
              onClick: () => openCurDiag(t.table_key),
            })
          );
        }
        if (Array.isArray(t.sql_proofs) && t.sql_proofs.length) {
          rBtns.push(
            el("button", {
              type: "button",
              className: "mac-btn",
              style: { padding: "2px 9px", fontSize: "11.5px" },
              text: "SQL 存证",
              onClick: () => openSqlProofSheet({ title: t.table_key, sqls: t.sql_proofs }),
            })
          );
        }
        tCard.appendChild(
          el(
            "div",
            { className: "dm-row", style: { padding: "9px 12px" } },
            el("div", { style: { minWidth: "0", flex: "1" } }, ...leftNodes),
            rBtns.length ? el("div", { className: "dm-flex-row" }, ...rBtns) : null
          )
        );
      }
      detail.appendChild(tCard);
    }

    if (cur.reconcile && Array.isArray(cur.reconcile.tables) && cur.reconcile.tables.length) {
      const rBox = el("div", {
        className: cur.reconcile.matched ? "dm-reconcile-box is-matched" : "dm-reconcile-box is-diff",
      });
      rBox.appendChild(
        el("div", {
          className: "dm-title-sm",
          text: cur.reconcile.matched ? "✓ 跨库轧差验收一致" : "⚠ 跨库轧差存在差异",
        })
      );
      for (const rt of cur.reconcile.tables) {
        rBox.appendChild(
          el("div", {
            className: "mono tnum",
            style: { fontSize: "12px" },
            text: `${rt.table_key}: 源 ${rt.source_rows} / 目标 ${rt.target_rows} (差 ${rt.row_diff})`,
          })
        );
      }
      detail.appendChild(rBox);
    }

    const footActs = el("div", { className: "dm-flex-row" });
    const hasDownloadableExport = isCsvExport && cur.job_id && exportedFiles.some((f) => f.downloadable);
    const hasRevealableExport = isCsvExport && exportedFiles.some((f) => f.revealable);
    if (hasDownloadableExport) {
      const dlLabel = exportedFiles.length > 1 ? "打包下载 (.zip)" : "下载 CSV";
      footActs.appendChild(
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: dlLabel,
          onClick: async (e) => {
            const btn = e.currentTarget;
            if (btn.disabled) return;
            btn.disabled = true;
            btn.textContent = "下载中...";
            try {
              await migratorApi.downloadCsvExport(cur.job_id, {
                fallbackName: exportedFiles.length > 1 ? `${cur.job_id}.zip` : exportedFiles[0]?.file_name || "export.csv",
              });
            } catch (err) {
              Toast.error(err.message || "下载导出文件失败");
            } finally {
              btn.disabled = false;
              btn.textContent = dlLabel;
            }
          },
        })
      );
    } else if (hasRevealableExport) {
      footActs.appendChild(
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: "打开所在目录",
          onClick: async () => {
            try {
              const res = await migratorApi.revealCsvExportOutput({
                job_id: cur.job_id || "",
                receipt_id: cur.receipt_id || "",
                file_index: 0,
              });
              toastRevealResult(res);
            } catch (err) {
              Toast.error(err.message || "打开所在目录失败");
            }
          },
        })
      );
    }
    if (canResume) {
      footActs.appendChild(
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: "续跑未完成分片",
          onClick: async (e) => {
            const btn = e.currentTarget;
            if (btn.disabled) return;
            btn.disabled = true;
            btn.textContent = "续跑启动中...";
            try {
              const res = await migratorApi.resumeJob(cur.job_id, "unfinished");
              this.hooks.onAttachJob?.(res.job_id || res.job?.job_id, res.job);
            } catch (err) {
              Toast.error(err.message || "续跑失败");
            } finally {
              btn.disabled = false;
              btn.textContent = "续跑未完成分片";
            }
          },
        })
      );
    }
    const extraFootBtns = [
      el("button", {
        type: "button",
        className: "mac-btn",
        text: hasDiag ? "诊断剖析" : "详细日志",
        onClick: () => openCurDiag("", hasDiag && !hasFailure ? "perf" : ""),
      }),
      el("button", {
        type: "button",
        className: "mac-btn",
        text: "导出 .md",
        onClick: async (e) => {
          const btn = e.currentTarget;
          if (btn.disabled) return;
          btn.disabled = true;
          btn.textContent = "导出中...";
          try {
            await migratorApi.downloadReceipt(cur.receipt_id, "md");
          } catch (err) {
            Toast.error(err.message || "导出 Markdown 诊断失败");
          } finally {
            btn.disabled = false;
            btn.textContent = "导出 .md";
          }
        },
      }),
      hasDiag
        ? el("button", {
            type: "button",
            className: "mac-btn",
            text: "导出 .jsonl",
            onClick: async (e) => {
              const btn = e.currentTarget;
              if (btn.disabled) return;
              btn.disabled = true;
              btn.textContent = "导出中...";
              try {
                await migratorApi.downloadReceipt(cur.receipt_id, "jsonl");
              } catch (err) {
                Toast.error(err.message || "导出 JSONL 轨迹失败");
              } finally {
                btn.disabled = false;
                btn.textContent = "导出 .jsonl";
              }
            },
          })
        : null,
      el("button", {
        type: "button",
        className: "mac-btn",
        text: "导出 .log",
        onClick: async (e) => {
          const btn = e.currentTarget;
          if (btn.disabled) return;
          btn.disabled = true;
          btn.textContent = "导出中...";
          try {
            await migratorApi.downloadReceipt(cur.receipt_id, "log");
          } catch (err) {
            Toast.error(err.message || "导出详细日志失败");
          } finally {
            btn.disabled = false;
            btn.textContent = "导出 .log";
          }
        },
      }),
      el("button", {
        type: "button",
        className: "mac-btn",
        text: "导出 HTML 凭证",
        onClick: async (e) => {
          const btn = e.currentTarget;
          if (btn.disabled) return;
          btn.disabled = true;
          btn.textContent = "导出中...";
          try {
            await migratorApi.downloadReceipt(cur.receipt_id, "html");
          } catch (err) {
            Toast.error(err.message || "导出 HTML 凭证失败");
          } finally {
            btn.disabled = false;
            btn.textContent = "导出 HTML 凭证";
          }
        },
      }),
    ].filter(Boolean);
    footActs.append(...extraFootBtns);

    detail.appendChild(
      el(
        "div",
        { className: "dm-flex-between", style: { paddingTop: "10px", borderTop: "1px solid var(--os-border)" } },
        el("span", { className: "mono dm-muted", text: `SHA-256 · ${(cur.sha256_digest || "").slice(0, 22)}…` }),
        footActs
      )
    );

    this.stage.appendChild(el("div", { className: "dm-wallet-grid" }, leftList, detail));
  }
}
