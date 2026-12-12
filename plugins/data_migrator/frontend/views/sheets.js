/**
 * Apple Sheets 按需模态弹窗集 (views/sheets.js)
 * 严格使用 /js/core/dom.js (el / clearEl) 与 /js/ui/modal.js (Modal)，零 innerHTML。
 */

import { clearEl, copyText, el } from "/js/core/dom.js";
import { Modal } from "/js/ui/modal.js";
import { Toast } from "/js/ui/toast.js";
import { migratorApi } from "../api.js";

const TIER_OPTIONS = [
  { id: "UNCLASSIFIED", label: "未定级" },
  { id: "PROD", label: "生产 (PROD)" },
  { id: "UAT", label: "准生产 (UAT)" },
  { id: "DEV", label: "开发 (DEV)" },
];

export function tierTagClass(tier) {
  const t = String(tier || "UNCLASSIFIED").toUpperCase();
  if (t === "PROD") return "dm-tag dm-tag-prod";
  if (t === "UAT") return "dm-tag dm-tag-uat";
  if (t === "DEV") return "dm-tag dm-tag-dev";
  return "dm-tag dm-tag-muted";
}

export function openGuardSheet({ connections, focusConnId = "", onUpdated }) {
  let list = (connections || []).map((c) => ({ ...c }));
  const container = el("div", { className: "dm-card dm-list" });

  const render = () => {
    clearEl(container);
    if (!list.length) {
      container.appendChild(
        el("div", { className: "dm-row dm-muted", text: "暂无数据源连接，请先在系统配置中添加数据源。" })
      );
      return;
    }
    for (const c of list) {
      const isFocused = focusConnId && c.connection_id === focusConnId;
      const tierSelect = el(
        "select",
        {
          className: "mac-input",
          style: { width: "126px", padding: "4px 8px", fontSize: "12px" },
          onChange: async (e) => {
            const nextTier = e.target.value;
            const nextLocked = nextTier === "PROD" || nextTier === "UNCLASSIFIED" ? true : c.write_locked;
            try {
              const res = await migratorApi.updateGuard(c.connection_id, {
                env_tier: nextTier,
                write_locked: nextLocked,
                unlock_minutes: 30,
              });
              list = res.items || list;
              onUpdated?.(list);
              render();
              Toast.success(`已更新 [${c.name}] 环境等级为 ${nextTier}`);
            } catch (err) {
              Toast.error(err.message || "更新环境分级失败");
            }
          },
        },
        TIER_OPTIONS.map((opt) =>
          el("option", { value: opt.id, selected: (c.env_tier || "UNCLASSIFIED") === opt.id, text: opt.label })
        )
      );

      const lockBtn = el("button", {
        type: "button",
        className: c.write_locked ? "mac-btn btn-danger" : "mac-btn",
        style: { padding: "4px 10px", fontSize: "12px" },
        text: c.write_locked ? "🔒 已锁定（点击解锁）" : "🔓 允许写入（点击锁定）",
        onClick: async () => {
          const nextLocked = !c.write_locked;
          const nextTier = !nextLocked && c.env_tier === "UNCLASSIFIED" ? "DEV" : c.env_tier || "DEV";
          try {
            const res = await migratorApi.updateGuard(c.connection_id, {
              env_tier: nextTier,
              write_locked: nextLocked,
              unlock_minutes: nextTier === "PROD" ? 30 : 0,
            });
            list = res.items || list;
            onUpdated?.(list);
            render();
            Toast.success(
              nextLocked
                ? `已锁定 [${c.name}] 写入权限`
                : nextTier === "PROD"
                ? `已临时解锁生产库 [${c.name}]（30 分钟后自动回锁）`
                : `已解锁 [${c.name}] 写入权限`
            );
          } catch (err) {
            Toast.error(err.message || "切换写锁失败");
          }
        },
      });

      const subParts = [c.db_type, c.host ? `${c.host}:${c.port}/${c.dbname}` : c.dbname || "本地"].filter(Boolean);
      if (!c.write_locked && c.unlock_until_at) {
        subParts.push(`自动回锁：${c.unlock_until_at}`);
      }

      container.appendChild(
        el(
          "div",
          {
            className: "dm-row",
            style: isFocused
              ? { background: "color-mix(in srgb, var(--status-danger) 7%, transparent)" }
              : undefined,
          },
          el(
            "div",
            { style: { minWidth: "0", flex: "1" } },
            el(
              "div",
              { className: "dm-flex-row" },
              el("span", { className: "dm-title-sm", text: c.name || c.connection_id }),
              el("span", { className: tierTagClass(c.env_tier), text: c.env_tier || "UNCLASSIFIED" })
            ),
            el("div", { className: "dm-muted mono", style: { marginTop: "3px" }, text: subParts.join(" · ") })
          ),
          el("div", { className: "dm-flex-row" }, tierSelect, lockBtn)
        )
      );
    }
  };

  render();
  Modal.open({
    title: "环境分级与生产写锁",
    width: "min(660px, 92vw)",
    body: el(
      "div",
      { style: { display: "flex", flexDirection: "column", gap: "12px" } },
      el("div", {
        className: "dm-muted",
        text: "处于锁定状态的连接仅允许作为源库只读拉取，底层拒绝一切目标写入、清表与删表动作并记入审计账本。",
      }),
      container
    ),
    footer: [
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "完成",
        onClick: () => Modal.close("done"),
      }),
    ],
  });
}

export function openSidecarSheet({ sidecar, onUpdated }) {
  let cur = { ...(sidecar || {}) };
  const pathInput = el("input", {
    type: "text",
    className: "mac-input mono",
    placeholder: "可选：本机 data-migrator-worker 可执行文件绝对路径",
    value: cur.configured_path || "",
    style: { width: "100%" },
  });
  const archiveInput = el("input", {
    type: "text",
    className: "mac-input mono",
    placeholder: "可选：默认本地归档输出目录",
    value: cur.default_archive_dir || "",
    style: { width: "100%" },
  });
  let enabled = cur.enabled !== false;
  const sw = el("button", {
    type: "button",
    className: `dm-switch ${enabled ? "is-on" : ""}`,
    onClick: () => {
      enabled = !enabled;
      sw.classList.toggle("is-on", enabled);
    },
  });
  const statusLine = el("div", {
    className: "dm-muted",
    text: cur.note || "内置纯 Python 协议引擎已就绪",
  });

  const body = el(
    "div",
    { style: { display: "flex", flexDirection: "column", gap: "14px" } },
    el(
      "div",
      { className: "dm-card dm-list" },
      el(
        "div",
        { className: "dm-row" },
        el(
          "div",
          {},
          el("div", { className: "dm-title-sm", text: "优先路由至 Rust Sidecar 极速引擎" }),
          el("div", {
            className: "dm-muted",
            text: "仅覆盖 PG/DWS/MySQL/Doris/SQLite 与 .dogarc；DM8/Oracle/DB2/Inceptor 自动走内置通道",
          })
        ),
        sw
      ),
      el(
        "div",
        { className: "dm-row", style: { flexDirection: "column", alignItems: "stretch" } },
        el("div", { className: "dm-title-sm", text: "Rust Sidecar 可执行文件路径" }),
        pathInput,
        statusLine
      ),
      el(
        "div",
        { className: "dm-row", style: { flexDirection: "column", alignItems: "stretch" } },
        el("div", { className: "dm-title-sm", text: "默认归档输出目录 (.dogarc)" }),
        archiveInput
      )
    )
  );

  Modal.open({
    title: "执行引擎与 Rust Sidecar",
    width: "min(580px, 92vw)",
    body,
    footer: [
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close("cancel") }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "保存并探测",
        onClick: async () => {
          try {
            const res = await migratorApi.updateSidecar({
              sidecar_path: pathInput.value.trim(),
              enabled,
              default_archive_dir: archiveInput.value.trim(),
            });
            onUpdated?.(res.sidecar);
            Toast.success(res.sidecar?.available ? "Rust Sidecar 已连接就绪" : "引擎配置已保存");
            Modal.close("saved");
          } catch (err) {
            Toast.error(err.message || "保存失败");
          }
        },
      }),
    ],
  });
}

export function openMappingSheet({ tablePlan, maskRules, onSave }) {
  const mappings = (tablePlan.column_mappings || []).map((c) => ({ ...c }));
  const derived = (tablePlan.derived_columns || []).map((d) => ({ ...d }));
  const tgtTableInput = el("input", {
    type: "text",
    className: "mac-input mono",
    value: tablePlan.tgt_table || tablePlan.src_table || "",
    style: { width: "220px" },
  });
  const whereInput = el("input", {
    type: "text",
    className: "mac-input mono",
    placeholder: "可选过滤条件，如 biz_date = '${biz_date}'",
    value: tablePlan.where_sql || "",
    style: { flex: "1", minWidth: "220px" },
  });

  const listEl = el("div", { className: "dm-card dm-list" });
  const derivedListEl = el("div", { className: "dm-chips" });

  const renderCols = () => {
    clearEl(listEl);
    for (const col of mappings) {
      const cb = el("input", {
        type: "checkbox",
        checked: col.keep !== false,
        onChange: (e) => {
          col.keep = e.target.checked;
        },
      });
      const tgtNameInp = el("input", {
        type: "text",
        className: "mac-input mono",
        value: col.target_column || col.source_column,
        style: { width: "130px", padding: "3px 7px", fontSize: "12px" },
        onInput: (e) => {
          col.target_column = e.target.value;
        },
      });
      const tgtTypeInp = el("input", {
        type: "text",
        className: "mac-input mono",
        value: col.target_type || col.source_type,
        style: { width: "128px", padding: "3px 7px", fontSize: "12px" },
        onInput: (e) => {
          col.target_type = e.target.value;
        },
      });
      const maskSel = el(
        "select",
        {
          className: "mac-input",
          style: { width: "148px", padding: "3px 7px", fontSize: "12px" },
          onChange: (e) => {
            col.mask_rule = e.target.value;
          },
        },
        (maskRules || []).map((r) =>
          el("option", { value: r.id, selected: (col.mask_rule || "none") === r.id, text: r.label })
        )
      );

      let diagTag = el("span", { className: "dm-tag dm-tag-ok", text: "无损" });
      if (col.is_financial_decimal) {
        diagTag = el("span", { className: "dm-tag dm-tag-info", title: col.diag_note || "", text: "高精度锁" });
      } else if (col.diag_level === "manual_confirm") {
        diagTag = el("span", { className: "dm-tag dm-tag-prod", title: col.diag_note || "", text: "需确认" });
      } else if (col.diag_level === "semantic_warn" || col.diag_level === "precision_adjust") {
        diagTag = el("span", { className: "dm-tag dm-tag-uat", title: col.diag_note || "", text: "提醒" });
      }

      listEl.appendChild(
        el(
          "div",
          { className: "dm-row", style: { padding: "9px 12px" } },
          el(
            "div",
            { className: "dm-flex-row", style: { minWidth: "170px", flex: "1" } },
            cb,
            el(
              "div",
              {},
              el("div", { className: "mono dm-title-sm", text: col.source_column }),
              el("div", { className: "mono dm-muted", text: col.source_type })
            )
          ),
          el("div", { className: "dm-flex-row" }, diagTag, tgtNameInp, tgtTypeInp, maskSel)
        )
      );
    }
  };

  const renderDerived = () => {
    clearEl(derivedListEl);
    for (let i = 0; i < derived.length; i += 1) {
      const d = derived[i];
      derivedListEl.appendChild(
        el(
          "span",
          { className: "dm-chip mono" },
          el("span", { text: `${d.expr} AS ${d.target_column}` }),
          el("button", {
            type: "button",
            className: "dm-chip-x",
            text: "×",
            onClick: () => {
              derived.splice(i, 1);
              renderDerived();
            },
          })
        )
      );
    }
  };

  renderCols();
  renderDerived();

  const body = el(
    "div",
    { style: { display: "flex", flexDirection: "column", gap: "12px" } },
    el(
      "div",
      { className: "dm-flex-row" },
      el("span", { className: "dm-muted", text: "目标表名" }),
      tgtTableInput,
      el("span", { className: "dm-muted", text: "过滤条件" }),
      whereInput
    ),
    listEl,
    el(
      "div",
      { className: "dm-flex-between" },
      derivedListEl,
      el("button", {
        type: "button",
        className: "mac-btn",
        text: "+ 派生批次列 (${biz_date})",
        onClick: () => {
          if (!derived.some((d) => d.target_column === "etl_batch_dt")) {
            derived.push({ expr: "'${biz_date}'", target_column: "etl_batch_dt", target_type: "CHAR(8)", keep: true });
            renderDerived();
          }
        },
      })
    )
  );

  Modal.open({
    title: `字段映射与流式脱敏 · ${tablePlan.src_table}`,
    width: "min(760px, 94vw)",
    body,
    footer: [
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close("cancel") }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "应用修改",
        onClick: () => {
          onSave?.({
            tgt_table: tgtTableInput.value.trim() || tablePlan.src_table,
            where_sql: whereInput.value.trim(),
            column_mappings: mappings,
            derived_columns: derived,
          });
          Modal.close("saved");
        },
      }),
    ],
  });
}

export function openAdvancedSheet({ advanced, onSave }) {
  const cur = {
    reader_concurrency: advanced?.reader_concurrency ?? 4,
    writer_concurrency: advanced?.writer_concurrency ?? 8,
    batch_size: advanced?.batch_size ?? 5000,
    memory_budget_mb: advanced?.memory_budget_mb ?? 1024,
    drop_indexes: advanced?.drop_indexes !== false,
    null_fallback_shard: advanced?.null_fallback_shard !== false,
    lag_limit_ms: advanced?.lag_limit_ms ?? 3000,
  };

  const makeNumRow = (label, key, min, max, step = 1, unit = "") => {
    const valLbl = el("span", { className: "tnum dm-title-sm", text: `${cur[key]}${unit}` });
    const inp = el("input", {
      type: "range",
      min: String(min),
      max: String(max),
      step: String(step),
      value: String(cur[key]),
      onInput: (e) => {
        cur[key] = Number(e.target.value);
        valLbl.textContent = `${cur[key]}${unit}`;
      },
    });
    return el("div", { className: "dm-row" }, el("span", { className: "dm-title-sm", text: label }), el("div", { className: "dm-flex-row" }, inp, valLbl));
  };

  const makeToggleRow = (label, key) => {
    const sw = el("button", {
      type: "button",
      className: `dm-switch ${cur[key] ? "is-on" : ""}`,
      onClick: () => {
        cur[key] = !cur[key];
        sw.classList.toggle("is-on", cur[key]);
      },
    });
    return el("div", { className: "dm-row" }, el("span", { className: "dm-title-sm", text: label }), sw);
  };

  const card = el(
    "div",
    { className: "dm-card dm-list" },
    makeNumRow("源端读取并发 (R)", "reader_concurrency", 1, 16, 1, " 路"),
    makeNumRow("目标写入并发 (W)", "writer_concurrency", 1, 24, 1, " 路"),
    makeNumRow("单批读写行数", "batch_size", 500, 20000, 500, " 行"),
    makeNumRow("本机内存配额上限", "memory_budget_mb", 128, 4096, 128, " MB"),
    makeToggleRow("导入前合并备份并临时卸载二级索引", "drop_indexes"),
    makeToggleRow("默认开启空值兜底分片 (IS NULL 防漏数)", "null_fallback_shard")
  );

  Modal.open({
    title: "高级调优与护栏参数",
    width: "min(540px, 92vw)",
    body: card,
    footer: [
      el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close("cancel") }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "应用参数",
        onClick: () => {
          onSave?.(cur);
          Modal.close("saved");
        },
      }),
    ],
  });
}

export function openSqlProofSheet({ title, sqls }) {
  const txt = (sqls && sqls.length ? sqls : ["-- 暂无记录 SQL"]).join("\n\n");
  Modal.open({
    title: `SQL 与执行存证 · ${title}`,
    width: "min(680px, 92vw)",
    body: el("pre", { className: "dm-code-block", text: txt }),
    footer: [
      el("button", {
        type: "button",
        className: "mac-btn",
        text: "复制 SQL",
        onClick: () => {
          copyText(txt);
          Toast.success("已复制 SQL 存证");
        },
      }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "关闭",
        onClick: () => Modal.close("done"),
      }),
    ],
  });
}

export function openCliExportSheet({ bundle }) {
  const manifestText = JSON.stringify(bundle.manifest || {}, null, 2);
  const body = el(
    "div",
    { style: { display: "flex", flexDirection: "column", gap: "12px" } },
    el("div", {
      className: "dm-muted",
      text: "该清单已物理剔除全部数据库密码，运行期由环境变量注入凭据，可直接部署至 Windows 任务计划 / Linux Cron / 海豚调度。",
    }),
    el("div", { className: "dm-title-sm", text: "macOS / Linux 命令" }),
    el("pre", { className: "dm-code-block", text: bundle.unix_command || "" }),
    el("div", { className: "dm-title-sm", text: "Windows PowerShell 命令" }),
    el("pre", { className: "dm-code-block", text: bundle.windows_command || "" }),
    el("div", { className: "dm-title-sm", text: `零密码任务清单 (${bundle.filename || "plan.json"})` }),
    el("pre", { className: "dm-code-block", style: { maxHeight: "200px" }, text: manifestText })
  );

  Modal.open({
    title: `导出 Sidecar 无界面 CLI · ${bundle.manifest?.name || ""}`,
    width: "min(680px, 92vw)",
    body,
    footer: [
      el("button", {
        type: "button",
        className: "mac-btn",
        text: "复制清单 JSON",
        onClick: () => {
          copyText(manifestText);
          Toast.success("已复制无密码清单 JSON");
        },
      }),
      el("button", {
        type: "button",
        className: "mac-btn mac-btn-primary",
        text: "完成",
        onClick: () => Modal.close("done"),
      }),
    ],
  });
}
