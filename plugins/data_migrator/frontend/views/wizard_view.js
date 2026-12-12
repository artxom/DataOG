/**
 * 「新建迁移」渐进聚焦四步向导视图 (views/wizard_view.js)
 * 1. 选定对象 -> 2. 体检与映射 -> 3. SVG 环形执行进度 -> 4. Apple Pay 完成回执与一键轧差
 * 100% 零 innerHTML，所有 SVG 均通过 createElementNS 安全构造。
 */

import { clearEl, el } from "/js/core/dom.js";
import { Modal } from "/js/ui/modal.js";
import { Toast } from "/js/ui/toast.js";
import { migratorApi } from "../api.js";
import {
  openAdvancedSheet,
  openMappingSheet,
  openSqlProofSheet,
  tierTagClass,
} from "./sheets.js";

const SVG_NS = "http://www.w3.org/2000/svg";

function svgEl(tag, attrs = {}, children = []) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v !== undefined && v !== null) node.setAttribute(k, String(v));
  }
  for (const ch of children) {
    if (ch) node.appendChild(ch);
  }
  return node;
}

function fmtRows(n) {
  const num = Number(n || 0);
  if (num >= 100000000) return `${(num / 100000000).toFixed(2)} 亿`;
  if (num >= 10000) return `${(num / 10000).toFixed(num >= 1000000 ? 0 : 1)} 万`;
  return num.toLocaleString();
}

function shortEngineLabel(raw) {
  const txt = String(raw || "");
  if (!txt) return "内置通道";
  if (txt.includes("Tier 0") || txt.includes("库内直传")) return "库内直传";
  if (txt.includes("Rust") && txt.includes("COPY")) return "Rust COPY";
  if (txt.includes("Rust") && txt.includes("Stream Load")) return "Rust Stream";
  if (txt.includes("Rust")) return "Rust 极速";
  if (txt.includes("JDBC")) return "JDBC Batch";
  if (txt.includes("Stream Load")) return "Stream Load";
  if (txt.includes("归档")) return "原子归档";
  return txt.length > 10 ? "内置通道" : txt;
}

function formatConnOptionLabel(c) {
  const name = String(c.name || c.connection_id || "");
  const dbType = String(c.db_type || "").trim();
  const hasType = dbType && name.toLowerCase().includes(dbType.toLowerCase());
  const base = hasType || !dbType ? name : `${name} (${dbType})`;
  return `${base} · ${c.env_tier || "未定级"}${c.write_locked ? " 🔒" : ""}`;
}

function fmtDuration(ms) {
  const sec = Math.max(0, Math.round(Number(ms || 0) / 1000));
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

export class WizardView {
  constructor(hooks) {
    this.hooks = hooks;
    this.root = el("div", { className: "dm-scroll" });
    this.stage = el("div", { className: "dm-stage" });
    this.root.appendChild(this.stage);

    this.step = 1; // 1 | 2 | 3 | 4
    this.jobMode = "db2db"; // db2db | export | restore
    this.srcConnId = "";
    this.tgtConnId = "";
    this.selectedTables = []; // [{ schema_name, table_name }]
    this.archivePath = "";
    this.archiveCompression = "gzip";
    this.archiveInfo = null;

    this.writeMode = "append";
    this.perfPreset = "balanced";
    this.bizDate = new Date().toISOString().slice(0, 10).replace(/-/g, "");
    this.advanced = {};

    this.preflightData = null;
    this.tableOverrides = new Map(); // table_key -> override object
    this.loadingPreflight = false;

    this.activeJobId = "";
    this.jobSnap = null;
    this.pollTimer = null;
    this.reconciling = false;
  }

  destroy() {
    this._stopPolling();
  }

  _stopPolling() {
    if (this.pollTimer) {
      clearInterval(this.pollTimer);
      this.pollTimer = null;
    }
  }

  syncOverview({ connections, lastSrcConnId, lastTgtConnId, sidecar }) {
    const list = connections || [];
    if (!this.srcConnId || !list.some((c) => c.connection_id === this.srcConnId)) {
      this.srcConnId =
        (lastSrcConnId && list.some((c) => c.connection_id === lastSrcConnId) ? lastSrcConnId : list[0]?.connection_id) ||
        "";
    }
    if (!this.tgtConnId || !list.some((c) => c.connection_id === this.tgtConnId)) {
      const other = list.find((c) => c.connection_id !== this.srcConnId);
      this.tgtConnId =
        (lastTgtConnId && list.some((c) => c.connection_id === lastTgtConnId)
          ? lastTgtConnId
          : other?.connection_id || list[0]?.connection_id) || "";
    }
    if (!this.archivePath && sidecar?.default_archive_dir) {
      this.archivePath = sidecar.default_archive_dir;
    }
    this.render();
  }

  setSourceConnection(connId, focusTables = null) {
    if (connId && connId !== this.srcConnId) {
      this.srcConnId = connId;
      this.tableOverrides.clear();
      this.preflightData = null;
    }
    if (Array.isArray(focusTables)) {
      this.setSelectedTablesFromTree(focusTables);
    } else {
      this.render();
    }
  }

  setSelectedTablesFromTree(focusTables) {
    const normalized = [];
    for (const item of focusTables || []) {
      if (typeof item === "string") {
        const parts = item.split(".");
        if (parts.length >= 2) {
          normalized.push({ schema_name: parts[0], table_name: parts.slice(1).join(".") });
        } else if (item.trim()) {
          normalized.push({ schema_name: "main", table_name: item.trim() });
        }
      } else if (item && item.table_name) {
        normalized.push({
          schema_name: item.schema_name || "main",
          table_name: item.table_name,
        });
      }
    }
    this.selectedTables = normalized;
    this.render();
  }

  goStep(n) {
    this.step = n;
    this.hooks.onStepChanged?.(n);
    this.render();
  }

  attachRunningJob(jobId, initialSnap = null) {
    this.activeJobId = jobId;
    this.jobSnap = initialSnap || { job_id: jobId, status: "running", pct: 0 };
    this.goStep(3);
    this._startPolling(jobId);
  }

  _getConn(id) {
    return (this.hooks.getConnections() || []).find((c) => c.connection_id === id) || null;
  }

  _buildRequestPayload() {
    const sameConn = this.jobMode === "db2db" && this.srcConnId && this.srcConnId === this.tgtConnId;
    const srcTables =
      this.jobMode === "restore" && this.archiveInfo?.tables?.length
        ? this.archiveInfo.tables.map((t) => ({ schema_name: t.schema_name || "main", table_name: t.table_name }))
        : this.selectedTables;

    const tables = srcTables.map((t) => {
      const key = `${t.schema_name || "main"}.${t.table_name}`;
      const ov = this.tableOverrides.get(key) || {};
      const defaultTgt = sameConn ? `${t.table_name}_mig` : t.table_name;
      return {
        src_schema: t.schema_name || "main",
        src_table: t.table_name,
        tgt_schema: ov.tgt_schema || "",
        tgt_table: ov.tgt_table || defaultTgt,
        write_mode: ov.write_mode || this.writeMode,
        where_sql: ov.where_sql || "",
        delete_where_sql: ov.delete_where_sql || ov.where_sql || "",
        column_mappings: ov.column_mappings || [],
        derived_columns: ov.derived_columns || [],
        auto_create_target: true,
      };
    });

    return {
      job_mode: this.jobMode,
      src_conn_id: this.jobMode === "restore" ? "" : this.srcConnId,
      tgt_conn_id: this.jobMode === "export" ? "" : this.tgtConnId,
      archive_path: this.archivePath.trim(),
      archive_compression: this.archiveCompression,
      write_mode: this.writeMode,
      perf_preset: this.perfPreset,
      variables: { biz_date: this.bizDate },
      advanced: this.advanced,
      tables,
    };
  }

  async runPreflightAndProceed() {
    if (this.loadingPreflight) return;
    if (this.jobMode === "export" && !this.archivePath.trim()) {
      Toast.error("请先填写本地归档输出目录路径 (.dogarc)");
      return;
    }
    if (this.jobMode === "restore" && !this.archivePath.trim()) {
      Toast.error("请先填写待还原的本地归档目录路径 (.dogarc)");
      return;
    }
    this.loadingPreflight = true;
    this.render();
    try {
      const payload = this._buildRequestPayload();
      const res = await migratorApi.preflight(payload);
      this.preflightData = res;
      this.goStep(2);
    } catch (err) {
      Toast.error(err.message || "迁移体检失败");
    } finally {
      this.loadingPreflight = false;
      this.render();
    }
  }

  async _confirmAndStartJob() {
    const tgt = this._getConn(this.tgtConnId);
    const destructive =
      this.jobMode !== "export" && ["truncate", "recreate", "delete_insert"].includes(this.writeMode);
    if (destructive) {
      const ok = await Modal.confirm({
        title: "确认写入变更",
        message: `目标数据源「${tgt?.name || this.tgtConnId}」将执行「${this.writeMode}」写入策略（含自动审计存证，断点续跑时自动禁清表）。确认开始？`,
        confirmText: "确认并开始",
        danger: tgt?.env_tier === "PROD" || this.writeMode === "recreate",
      });
      if (!ok) return;
    }
    try {
      const payload = this._buildRequestPayload();
      const res = await migratorApi.startJob(payload);
      const jobId = res.job_id || res.job?.job_id;
      this.attachRunningJob(jobId, res.job);
    } catch (err) {
      Toast.error(err.message || "启动迁移任务失败");
      this.hooks.onRefreshOverview?.();
    }
  }

  _startPolling(jobId) {
    this._stopPolling();
    const pollOnce = async () => {
      try {
        const res = await migratorApi.getJob(jobId);
        this.jobSnap = res.job;
        if (this.jobSnap && this.jobSnap.status !== "running") {
          this._stopPolling();
          this.hooks.onJobFinished?.();
          this.goStep(4);
          return;
        }
        this.render();
      } catch (_err) {
        this._stopPolling();
      }
    };
    pollOnce();
    this.pollTimer = setInterval(pollOnce, 450);
  }

  render() {
    clearEl(this.stage);
    this.stage.appendChild(this._renderStepper());
    if (this.step === 1) this._renderStep1();
    else if (this.step === 2) this._renderStep2();
    else if (this.step === 3) this._renderStep3();
    else this._renderStep4();
  }

  _renderStepper() {
    const steps = [
      [1, "选定对象"],
      [2, "体检与映射"],
      [3, "执行进度"],
      [4, "完成回执"],
    ];
    const bar = el("div", { className: "dm-stepper" });
    steps.forEach(([num, label], idx) => {
      const isCur = this.step === num;
      const isDone = this.step > num;
      const clickable = num <= 2 && this.step !== 3;
      const item = el(
        "button",
        {
          type: "button",
          className: `dm-step-item ${isCur ? "is-current" : ""} ${isDone ? "is-done" : ""} ${clickable ? "is-clickable" : ""}`.trim(),
          onClick: () => {
            if (!clickable) return;
            if (num === 2 && !this.preflightData) {
              this.runPreflightAndProceed();
              return;
            }
            this.goStep(num);
          },
        },
        el("span", { className: "dm-step-num tnum", text: isDone ? "✓" : String(num) }),
        el("span", { text: label })
      );
      bar.appendChild(item);
      if (idx < steps.length - 1) {
        bar.appendChild(el("span", { className: `dm-step-line ${isDone ? "is-done" : ""}`.trim() }));
      }
    });
    return bar;
  }

  // ---------- STEP 1: 选定对象 ----------
  _renderStep1() {
    const conns = this.hooks.getConnections() || [];
    const srcConn = this._getConn(this.srcConnId);
    const tgtConn = this._getConn(this.tgtConnId);
    const tgtLocked = this.jobMode !== "export" && Boolean(tgtConn?.write_locked);

    // 顶部作业模式分段 + 选中数量胶囊
    const modeSeg = el(
      "div",
      { className: "dm-seg" },
      [
        ["db2db", "库到库同步"],
        ["export", "导出本地归档"],
        ["restore", "归档还原"],
      ].map(([id, label]) =>
        el("button", {
          type: "button",
          className: `dm-seg-btn ${this.jobMode === id ? "is-active" : ""}`.trim(),
          text: label,
          onClick: () => {
            this.jobMode = id;
            this.preflightData = null;
            this.render();
          },
        })
      )
    );

    const countText =
      this.jobMode === "restore"
        ? this.archiveInfo
          ? `归档含 ${this.archiveInfo.tables?.length || 0} 张表`
          : "请加载 .dogarc 清单"
        : this.selectedTables.length
        ? `已选 ${this.selectedTables.length} 张来源表`
        : "在左侧目录树勾选来源表";

    this.stage.appendChild(
      el(
        "div",
        { className: "dm-flex-between" },
        modeSeg,
        el("span", { className: "dm-tag dm-tag-info tnum", text: countText })
      )
    );

    // 来源 A --> 目标 B 双卡片
    const cardA = el("div", { className: "dm-card dm-end-card" });
    if (this.jobMode === "restore") {
      const arcInp = el("input", {
        type: "text",
        className: "mac-input mono",
        placeholder: "输入 .dogarc 归档目录绝对路径",
        value: this.archivePath,
        style: { width: "100%" },
        onInput: (e) => {
          this.archivePath = e.target.value;
        },
      });
      const inspectBtn = el("button", {
        type: "button",
        className: "mac-btn",
        text: "解析归档清单",
        onClick: async () => {
          try {
            const res = await migratorApi.inspectArchive(this.archivePath.trim(), true);
            this.archiveInfo = res.archive;
            Toast.success(`清单校验通过，共 ${res.archive.tables?.length || 0} 张表`);
            this.render();
          } catch (err) {
            Toast.error(err.message || "归档解析失败");
          }
        },
      });
      cardA.append(
        el(
          "div",
          { className: "dm-flex-between" },
          el("span", { className: "dm-muted", text: "来源归档 (.dogarc)" }),
          el("span", {
            className: this.archiveInfo?.checksum_ok ? "dm-tag dm-tag-ok" : "dm-tag dm-tag-muted",
            text: this.archiveInfo ? "SHA-256 完整" : "待解析",
          })
        ),
        arcInp,
        el(
          "div",
          { className: "dm-flex-between" },
          el("span", {
            className: "dm-muted",
            text: this.archiveInfo
              ? `原库 ${this.archiveInfo.source_db_type} · ${this.archiveInfo.tables?.length || 0} 表`
              : "支持同构或异构目标库自动建表还原",
          }),
          inspectBtn
        )
      );
    } else {
      const chips = el("div", { className: "dm-chips" });
      if (!this.selectedTables.length) {
        chips.appendChild(el("span", { className: "dm-muted", text: "点击左侧树中表前的复选框快速添加" }));
      } else {
        for (const t of this.selectedTables) {
          chips.appendChild(
            el(
              "span",
              { className: "dm-chip mono" },
              el("span", { text: t.table_name }),
              el("button", {
                type: "button",
                className: "dm-chip-x",
                text: "×",
                onClick: () => {
                  this.selectedTables = this.selectedTables.filter(
                    (x) => !(x.schema_name === t.schema_name && x.table_name === t.table_name)
                  );
                  this.hooks.onSyncTreeSelection?.(this.srcConnId, this.selectedTables);
                  this.render();
                },
              })
            )
          );
        }
      }
      cardA.append(
        el(
          "div",
          { className: "dm-flex-between" },
          el("span", { className: "dm-muted", text: "来源端（只读拉取）" }),
          el("span", { className: tierTagClass(srcConn?.env_tier), text: srcConn?.env_tier || "UNCLASSIFIED" })
        ),
        el("div", { className: "dm-title-sm", style: { fontSize: "15px" }, text: srcConn?.name || "未选择数据源" }),
        el("div", {
          className: "dm-muted mono",
          text: srcConn ? `${srcConn.db_type} · ${srcConn.host || srcConn.dbname || "本地"}` : "",
        }),
        chips
      );
    }

    const cardB = el("div", { className: "dm-card dm-end-card" });
    if (this.jobMode === "export") {
      const dirInp = el("input", {
        type: "text",
        className: "mac-input mono",
        placeholder: "输入导出归档目录绝对路径，例如 /tmp/export_demo.dogarc",
        value: this.archivePath,
        style: { width: "100%" },
        onInput: (e) => {
          this.archivePath = e.target.value;
        },
      });
      const compSeg = el(
        "div",
        { className: "dm-seg" },
        [
          ["zstd", "Zstd 极速"],
          ["gzip", "Gzip 通用"],
          ["none", "无压缩"],
        ].map(([id, lbl]) =>
          el("button", {
            type: "button",
            className: `dm-seg-btn ${this.archiveCompression === id ? "is-active" : ""}`.trim(),
            text: lbl,
            onClick: () => {
              this.archiveCompression = id;
              this.render();
            },
          })
        )
      );
      cardB.append(
        el(
          "div",
          { className: "dm-flex-between" },
          el("span", { className: "dm-muted", text: "本地归档目录 (.dogarc)" }),
          el("span", { className: "dm-tag dm-tag-ok", text: "原子落盘" })
        ),
        dirInp,
        el("div", { className: "dm-flex-between" }, el("span", { className: "dm-muted", text: "压缩档位" }), compSeg)
      );
    } else {
      const tgtSel = el(
        "select",
        {
          className: "mac-input",
          style: { width: "100%", fontWeight: "600" },
          onChange: (e) => {
            this.tgtConnId = e.target.value;
            this.preflightData = null;
            this.render();
          },
        },
        conns.map((c) =>
          el("option", {
            value: c.connection_id,
            selected: c.connection_id === this.tgtConnId,
            text: formatConnOptionLabel(c),
          })
        )
      );
      cardB.append(
        el(
          "div",
          { className: "dm-flex-between" },
          el("span", { className: "dm-muted", text: "目标端" }),
          el("span", {
            className: tgtLocked ? "dm-tag dm-tag-prod" : "dm-tag dm-tag-ok",
            text: tgtLocked ? `${tgtConn?.env_tier || "未定级"} · 写入锁定` : `${tgtConn?.env_tier || "DEV"} · 允许写入`,
          })
        ),
        tgtSel,
        el("div", {
          className: "dm-muted mono",
          text: tgtConn ? `${tgtConn.db_type} · ${tgtConn.host || tgtConn.dbname || "本地"}` : "",
        })
      );
      if (tgtLocked && tgtConn) {
        cardB.appendChild(
          el(
            "div",
            { className: "dm-lock-banner" },
            el("span", { text: "目标库默认只读锁定，写入前请先确认环境解锁" }),
            el("button", {
              type: "button",
              className: "mac-btn",
              style: { padding: "3px 10px", fontSize: "12px" },
              text: "解锁写入",
              onClick: () => this.hooks.onOpenGuardSheet?.(tgtConn.connection_id),
            })
          )
        );
      }
    }

    this.stage.appendChild(
      el(
        "div",
        { className: "dm-pair-grid" },
        cardA,
        el("div", { className: "dm-pair-arrow" }, el("div", { className: "dm-arrow-circle", text: "→" })),
        cardB
      )
    );

    const canProceed =
      !this.loadingPreflight &&
      !tgtLocked &&
      ((this.jobMode === "restore" && Boolean(this.archivePath.trim())) || this.selectedTables.length > 0);

    this.stage.appendChild(
      el(
        "div",
        { className: "dm-flex-between" },
        el("span", {
          className: "dm-muted",
          text:
            this.jobMode === "db2db" && this.srcConnId && this.srcConnId === this.tgtConnId
              ? "同库复制将自动为目标表添加 _mig 后缀防覆盖"
              : "体检将自动推导跨库类型、零重叠分片与最优传输通道",
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          disabled: !canProceed,
          text: this.loadingPreflight ? "体检分析中..." : "体检并继续 →",
          onClick: () => this.runPreflightAndProceed(),
        })
      )
    );
  }

  // ---------- STEP 2: 体检与映射 ----------
  _renderStep2() {
    const pf = this.preflightData;
    if (!pf) {
      this.goStep(1);
      return;
    }
    const tables = pf.tables || [];

    // 顶部返回与次要动作
    this.stage.appendChild(
      el(
        "div",
        { className: "dm-flex-between" },
        el("button", {
          type: "button",
          className: "mac-btn",
          text: "← 修改对象",
          onClick: () => this.goStep(1),
        }),
        el(
          "div",
          { className: "dm-flex-row" },
          el("button", {
            type: "button",
            className: "mac-btn",
            text: "高级调优",
            onClick: () =>
              openAdvancedSheet({
                advanced: { ...pf.perf_config, ...this.advanced },
                onSave: (nextAdv) => {
                  this.advanced = nextAdv;
                  this.runPreflightAndProceed();
                },
              }),
          }),
          el("button", {
            type: "button",
            className: "mac-btn",
            text: "保存为方案",
            onClick: () => this._openSavePlanModal(),
          })
        )
      )
    );

    // 断点续跑温和提示（若检测到同指纹未完成历史作业）
    if (pf.resumable_job_id) {
      this.stage.appendChild(
        el(
          "div",
          { className: "dm-card dm-row", style: { background: "color-mix(in srgb, var(--os-accent) 7%, transparent)" } },
          el("span", {
            className: "dm-title-sm",
            text: `检测到同指纹未完成断点 (${pf.resumable_job_id})，可直接无损续跑且自动跳过清表`,
          }),
          el("button", {
            type: "button",
            className: "mac-btn mac-btn-primary",
            text: "续跑上次断点",
            onClick: async () => {
              try {
                const res = await migratorApi.resumeJob(pf.resumable_job_id, "unfinished");
                this.attachRunningJob(res.job_id || res.job?.job_id, res.job);
              } catch (err) {
                Toast.error(err.message || "续跑失败");
              }
            },
          })
        )
      );
    }

    // Apple Inset Grouped 表结构体检清单
    const listCard = el("div", { className: "dm-card dm-list" });
    for (const t of tables) {
      const diagTag =
        t.confirm_count > 0
          ? el("span", { className: "dm-tag dm-tag-prod", text: `需确认 ${t.confirm_count} 列` })
          : t.warn_count > 0
          ? el("span", { className: "dm-tag dm-tag-uat", text: `提醒 ${t.warn_count} 列` })
          : el("span", { className: "dm-tag dm-tag-ok", text: "✓ 无损" });

      const rightParts = [];
      if (t.mask_count > 0) {
        rightParts.push(el("span", { className: "dm-tag dm-tag-info tnum", text: `脱敏 ${t.mask_count} 列` }));
      }
      rightParts.push(
        diagTag,
        el("button", {
          type: "button",
          className: "mac-btn",
          style: { padding: "4px 10px", fontSize: "12px" },
          text: "映射与脱敏 ›",
          onClick: () =>
            openMappingSheet({
              tablePlan: t,
              maskRules: this.hooks.getMaskRules(),
              onSave: (ov) => {
                this.tableOverrides.set(t.table_key, { ...(this.tableOverrides.get(t.table_key) || {}), ...ov });
                this.runPreflightAndProceed();
              },
            }),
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
              el("span", { className: "mono dm-title-sm", text: `${t.src_table} → ${t.tgt_table}` }),
              el("span", { className: "dm-muted tnum", text: `${fmtRows(t.estimated_rows)} 行` })
            ),
            el(
              "div",
              { className: "dm-flex-row", style: { marginTop: "6px" } },
              el("span", { className: "dm-tag dm-tag-info", text: t.highway?.highway || "内置通道" }),
              el("span", { className: "dm-tag dm-tag-muted", text: t.shard_strategy_label || "单流" })
            )
          ),
          el("div", { className: "dm-flex-row" }, ...rightParts)
        )
      );
    }
    this.stage.appendChild(listCard);

    // 写入策略选择卡（导出归档除外）
    if (this.jobMode !== "export") {
      const writeModes = this.hooks.getWriteModes();
      const wmSeg = el(
        "div",
        { className: "dm-seg" },
        writeModes.map((m) =>
          el("button", {
            type: "button",
            className: `dm-seg-btn ${this.writeMode === m.id ? "is-active" : ""}`.trim(),
            text: m.label,
            onClick: () => {
              this.writeMode = m.id;
              this.runPreflightAndProceed();
            },
          })
        )
      );
      const wmCard = el(
        "div",
        { className: "dm-card dm-card-pad", style: { display: "flex", flexDirection: "column", gap: "10px" } },
        el("div", { className: "dm-flex-between" }, el("span", { className: "dm-muted", text: "目标写入策略" }), wmSeg)
      );
      if (this.writeMode === "delete_insert") {
        wmCard.appendChild(
          el(
            "div",
            { className: "dm-flex-between", style: { paddingTop: "8px", borderTop: "1px solid var(--os-border)" } },
            el("span", { className: "dm-muted mono", text: "业务日期变量 ${biz_date}" }),
            el("input", {
              type: "text",
              className: "mac-input mono tnum",
              value: this.bizDate,
              style: { width: "130px", textAlign: "center" },
              onInput: (e) => {
                this.bizDate = e.target.value;
              },
            })
          )
        );
      } else if (this.writeMode === "upsert") {
        wmCard.appendChild(
          el("div", {
            className: "dm-muted",
            text: "高速临时表批量灌入后执行服务端单句 MERGE / ON CONFLICT，绝不逐行 UPDATE。",
          })
        );
      }
      this.stage.appendChild(wmCard);
    }

    // 三档 Apple 性能预设
    const presets = this.hooks.getPresets() || [];
    const pGrid = el(
      "div",
      { className: "dm-preset-grid" },
      presets.map((p) => {
        const selected = this.perfPreset === p.id;
        return el(
          "button",
          {
            type: "button",
            className: `dm-preset-card ${selected ? "is-selected" : ""}`.trim(),
            onClick: () => {
              this.perfPreset = p.id;
              this.advanced = {};
              this.runPreflightAndProceed();
            },
          },
          el(
            "div",
            { className: "dm-flex-between" },
            el("span", { className: "dm-title-sm", text: p.name }),
            el("span", { className: selected ? "dm-tag dm-tag-info" : "dm-tag dm-tag-muted", text: p.tag })
          ),
          el("div", {
            className: "tnum",
            style: { fontSize: "12px", fontWeight: "600" },
            text: `读 ${p.reader_concurrency} · 写 ${p.writer_concurrency} · 内存 ${p.memory_budget_mb} MB`,
          }),
          el("div", { className: "dm-muted", text: p.desc })
        );
      })
    );
    this.stage.appendChild(pGrid);

    this.stage.appendChild(
      el(
        "div",
        { className: "dm-flex-between" },
        el("span", {
          className: "dm-muted tnum",
          text: `共 ${tables.length} 表 · ${pf.total_shards || 0} 分片 · 预估 ${fmtRows(pf.total_estimated_rows)} 行`,
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: this.jobMode === "export" ? "开始原子归档" : "开始迁移",
          onClick: () => this._confirmAndStartJob(),
        })
      )
    );
  }

  _openSavePlanModal() {
    const src = this._getConn(this.srcConnId);
    const tgt = this._getConn(this.tgtConnId);
    const firstTbl = this.selectedTables[0]?.table_name || this.archiveInfo?.tables?.[0]?.table_name || "任务";
    const totalT = this.selectedTables.length || this.archiveInfo?.tables?.length || 1;
    const defaultPlanName =
      this.jobMode === "export"
        ? `归档导出 · ${firstTbl}${totalT > 1 ? ` 等 ${totalT} 表` : ""}`
        : `数据迁移 · ${firstTbl}${totalT > 1 ? ` 等 ${totalT} 表` : ""}`;
    const nameInp = el("input", {
      type: "text",
      className: "mac-input",
      style: { width: "100%" },
      value: defaultPlanName,
    });
    const descInp = el("input", {
      type: "text",
      className: "mac-input",
      style: { width: "100%" },
      placeholder: "可选备注（如：每日 T-1 账务采集交换）",
    });

    Modal.open({
      title: "保存为可复用迁移方案",
      width: "min(460px, 90vw)",
      body: el(
        "div",
        { style: { display: "flex", flexDirection: "column", gap: "10px" } },
        el("div", { className: "dm-title-sm", text: "方案名称" }),
        nameInp,
        el("div", { className: "dm-title-sm", text: "说明（可选）" }),
        descInp
      ),
      footer: [
        el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close("cancel") }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: "保存方案",
          onClick: async () => {
            const nm = nameInp.value.trim();
            if (!nm) return Toast.error("请输入方案名称");
            try {
              const payload = { ...this._buildRequestPayload(), name: nm, description: descInp.value.trim() };
              await migratorApi.savePlan(payload);
              Toast.success("已保存至「方案集」");
              this.hooks.onPlansChanged?.();
              Modal.close("saved");
            } catch (err) {
              Toast.error(err.message || "保存方案失败");
            }
          },
        }),
      ],
    });
  }

  // ---------- STEP 3: Calm SVG Ring Progress ----------
  _renderStep3() {
    const snap = this.jobSnap || { pct: 0, done_shards: 0, total_shards: 1, rows_done: 0, mb_per_sec: 0, mem_mb: 0 };
    const pct = Math.max(0, Math.min(100, Number(snap.pct || 0)));
    const radius = 64;
    const circ = 2 * Math.PI * radius;
    const dashOffset = circ * (1 - pct / 100);

    const ringSvg = svgEl(
      "svg",
      { width: "156", height: "156", viewBox: "0 0 156 156", style: "transform: rotate(-90deg);" },
      [
        svgEl("circle", { cx: "78", cy: "78", r: String(radius), fill: "none", stroke: "var(--os-border)", "stroke-width": "9" }),
        svgEl("circle", {
          cx: "78",
          cy: "78",
          r: String(radius),
          fill: "none",
          stroke: "var(--os-accent)",
          "stroke-width": "9",
          "stroke-linecap": "round",
          "stroke-dasharray": circ.toFixed(1),
          "stroke-dashoffset": dashOffset.toFixed(1),
          style: "transition: stroke-dashoffset 0.3s ease;",
        }),
      ]
    );

    const ringBox = el(
      "div",
      { className: "dm-ring-box" },
      ringSvg,
      el(
        "div",
        { className: "dm-ring-overlay" },
        el("div", { className: "dm-ring-pct tnum", text: `${pct}%` }),
        el("div", {
          className: "dm-ring-sub tnum",
          text: `${snap.done_shards || 0} / ${snap.total_shards || 1} 分片`,
        })
      )
    );

    // 实时吞吐 SVG Sparkline
    const pts = Array.isArray(snap.sparkline) && snap.sparkline.length ? snap.sparkline : [0, snap.mb_per_sec || 0];
    const maxV = Math.max(...pts, 10) * 1.15;
    const sw = 320;
    const sh = 40;
    const polyPts = pts
      .map((v, i) => {
        const x = pts.length > 1 ? (i / (pts.length - 1)) * sw : sw;
        const y = sh - (Number(v || 0) / maxV) * (sh - 8) - 4;
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      })
      .join(" ");

    const sparkBox = el(
      "div",
      { className: "dm-spark-box" },
      el(
        "div",
        { style: { textAlign: "left", flexShrink: "0" } },
        el("div", { className: "dm-muted", text: "实时吞吐" }),
        el("div", {
          className: "tnum",
          style: { fontSize: "14px", fontWeight: "700", color: "var(--os-accent)" },
          text: `${Number(snap.mb_per_sec || 0).toFixed(1)} MB/s`,
        })
      ),
      svgEl(
        "svg",
        { viewBox: `0 0 ${sw} ${sh}`, style: "flex:1; height:38px; overflow:visible;" },
        [
          svgEl("polyline", {
            fill: "none",
            stroke: "var(--os-accent)",
            "stroke-width": "2",
            "stroke-linecap": "round",
            "stroke-linejoin": "round",
            points: polyPts,
          }),
        ]
      )
    );

    // 胶囊分片进度轨道
    const shards = snap.shards || [];
    const pillTrack = el(
      "div",
      { className: "dm-pill-track" },
      shards.slice(0, 48).map((s) =>
        el("span", {
          className: `dm-shard-pill ${s.status === "done" ? "is-done" : s.status === "running" ? "is-running" : s.status === "failed" ? "is-failed" : ""}`.trim(),
          title: `${s.table_key || ""} · ${s.label || ""} (${s.status})`,
        })
      )
    );

    // 紧凑逐表队列
    const tblStates = snap.table_states || [];
    const queueCard = el(
      "div",
      { className: "dm-card dm-list", style: { width: "100%", maxWidth: "500px", textAlign: "left" } },
      tblStates.map((ts) => {
        const iconText = ts.status === "done" ? "✓" : ts.status === "running" ? "●" : ts.status === "failed" ? "✕" : "○";
        const iconColor =
          ts.status === "done"
            ? "var(--status-success)"
            : ts.status === "running"
            ? "var(--os-accent)"
            : ts.status === "failed"
            ? "var(--status-danger)"
            : "var(--os-muted)";
        return el(
          "div",
          { className: "dm-row", style: { padding: "9px 14px" } },
          el(
            "div",
            { className: "dm-flex-row" },
            el("span", {
              className: ts.status === "running" ? "dm-pulse" : "",
              style: { color: iconColor, fontWeight: "700", width: "14px", textAlign: "center" },
              text: iconText,
            }),
            el("span", { className: "mono", style: { fontSize: "12px", fontWeight: "500" }, text: ts.table_key })
          ),
          el("span", {
            className: "dm-muted tnum",
            text: ts.status === "done" ? `${fmtRows(ts.rows_done)} 行` : ts.status === "running" ? "写入中..." : "排队中",
          })
        );
      })
    );

    // 底部安静双级停止控制
    const stopBar = el(
      "div",
      { className: "dm-flex-row", style: { justifyContent: "center", paddingTop: "6px" } },
      el("button", {
        type: "button",
        className: "mac-btn",
        text: "安全暂停（保断点）",
        onClick: async () => {
          try {
            const res = await migratorApi.stopJob(this.activeJobId, "graceful");
            Toast.info(res.message || "已请求安全暂停");
          } catch (err) {
            Toast.error(err.message || "暂停请求失败");
          }
        },
      }),
      el("button", {
        type: "button",
        className: "mac-btn btn-danger",
        text: "强行中止（秒级撤查）",
        onClick: async () => {
          try {
            const res = await migratorApi.stopJob(this.activeJobId, "abort");
            Toast.info(res.message || "已发送秒级强停指令");
          } catch (err) {
            Toast.error(err.message || "强停失败");
          }
        },
      })
    );

    this.stage.appendChild(
      el(
        "div",
        { className: "dm-card dm-progress-hero" },
        ringBox,
        el(
          "div",
          { style: { display: "flex", flexDirection: "column", alignItems: "center", gap: "6px" } },
          el(
            "div",
            { className: "dm-flex-row", style: { justifyContent: "center" } },
            el("span", { className: "dm-dot dm-dot-info dm-pulse" }),
            el("span", { className: "mono dm-title-sm", text: snap.current_table || "准备通道中..." }),
            el("span", { className: "dm-tag dm-tag-info", text: snap.active_highway || snap.engine_used || "内置通道" })
          ),
          el("div", {
            className: "dm-muted tnum",
            text: `已写入 ${fmtRows(snap.rows_done)} 行 · 内存 ${Number(snap.mem_mb || 0).toFixed(1)} MB · 已耗时 ${fmtDuration(snap.elapsed_ms)}`,
          })
        ),
        sparkBox,
        pillTrack,
        queueCard,
        stopBar
      )
    );
  }

  // ---------- STEP 4: Apple Pay 完成回执与嵌入式一键轧差 ----------
  _renderStep4() {
    const snap = this.jobSnap;
    if (!snap) {
      this.goStep(1);
      return;
    }
    const isDone = snap.status === "done";
    const isPaused = snap.status === "paused";
    const statusCls = isDone ? "is-ok" : isPaused ? "is-warn" : "is-err";
    const statusGlyph = isDone ? "✓" : isPaused ? "❚❚" : "✕";
    const titleText = isDone
      ? snap.job_mode === "export"
        ? "本地归档已原子落盘"
        : "迁移已完成"
      : isPaused
      ? "已安全暂停（断点已留存）"
      : snap.status === "aborted"
      ? "任务已强行中止"
      : "迁移部分或全部失败";

    const card = el("div", { className: "dm-card dm-receipt-card" });

    card.appendChild(
      el(
        "div",
        { className: "dm-receipt-hero" },
        el("div", { className: `dm-status-circle ${statusCls}`, text: statusGlyph }),
        el("div", { style: { fontSize: "18px", fontWeight: "700" }, text: titleText }),
        el("div", {
          className: "dm-muted tnum",
          text: `${snap.job_id} · ${snap.src_label || ""} → ${snap.tgt_label || ""} · 耗时 ${fmtDuration(snap.elapsed_ms)}`,
        })
      )
    );

    if (snap.error_msg) {
      card.appendChild(
        el("div", {
          className: "dm-lock-banner",
          text: `异常摘要：${snap.error_msg}`,
        })
      );
    }

    // 4 格精简 KPI 瓷砖
    const kpiGrid = el(
      "div",
      { className: "dm-kpi-grid" },
      [
        ["完成分片", `${snap.done_shards || 0} / ${snap.total_shards || 0}`],
        ["写入行数", fmtRows(snap.rows_done)],
        ["平均吞吐", `${Number(snap.avg_mb_per_sec || 0).toFixed(2)} MB/s`],
        ["执行引擎", snap.is_resume ? "断点续跑" : shortEngineLabel(snap.engine_used)],
      ].map(([lbl, val]) =>
        el(
          "div",
          { className: "dm-kpi-tile" },
          el("div", { className: "dm-kpi-val tnum", text: val }),
          el("div", { className: "dm-kpi-lbl", text: lbl })
        )
      )
    );
    card.appendChild(kpiGrid);

    // 嵌入式一键轧差验收（仅库到库完成态）
    if (isDone && snap.job_mode === "db2db") {
      const rec = snap.reconcile && snap.reconcile.tables ? snap.reconcile : null;
      const recCls = rec ? (rec.matched ? "dm-reconcile-box is-matched" : "dm-reconcile-box is-diff") : "dm-reconcile-box";
      const recBox = el("div", { className: recCls });

      if (!rec) {
        recBox.appendChild(
          el(
            "div",
            { className: "dm-flex-between" },
            el(
              "div",
              {},
              el("div", { className: "dm-title-sm", text: "跨库数据轧差验收" }),
              el("div", { className: "dm-muted", text: "并发比对源/目标总行数与关键金额列（Decimal 精确汇总）" })
            ),
            el("button", {
              type: "button",
              className: "mac-btn mac-btn-primary",
              disabled: this.reconciling,
              text: this.reconciling ? "并发核对中..." : "一键轧差核对",
              onClick: async () => {
                this.reconciling = true;
                this.render();
                try {
                  const r = await migratorApi.reconcile({ job_id: snap.job_id });
                  this.jobSnap = { ...this.jobSnap, reconcile: r };
                  Toast.success(r.matched ? "轧差验收通过：行数与金额 0 差异" : "轧差发现差异，请核查明细");
                  this.hooks.onJobFinished?.();
                } catch (err) {
                  Toast.error(err.message || "轧差核对失败");
                } finally {
                  this.reconciling = false;
                  this.render();
                }
              },
            })
          )
        );
      } else {
        recBox.appendChild(
          el(
            "div",
            { className: "dm-flex-between" },
            el("span", {
              className: "dm-title-sm",
              text: rec.matched ? "✓ 轧差验收通过 · 行数与金额 100% 一致" : "⚠ 轧差存在差异 · 请逐项核查",
            }),
            el("span", { className: "dm-muted tnum", text: `并发耗时 ${rec.elapsed_ms || 0} ms` })
          )
        );
        for (const rt of rec.tables || []) {
          const sumTxt = (rt.columns || [])
            .map((c) => `SUM(${c.source_column})=${c.target_sum}(差 ${c.diff})`)
            .join(" · ");
          recBox.appendChild(
            el(
              "div",
              { className: "dm-flex-between", style: { fontSize: "12px" } },
              el("span", { className: "mono", text: `${rt.table_key} → ${rt.target_key}` }),
              el("span", {
                className: "mono tnum",
                text: `行数 ${rt.source_rows}/${rt.target_rows}(差 ${rt.row_diff})${sumTxt ? " · " + sumTxt : ""}`,
              })
            )
          );
        }
      }
      card.appendChild(recBox);
    }

    // 逐表回执列表
    const tblList = el("div", { className: "dm-card dm-list" });
    for (const ts of snap.table_states || []) {
      tblList.appendChild(
        el(
          "div",
          { className: "dm-row", style: { padding: "10px 14px" } },
          el(
            "div",
            {},
            el("span", { className: "mono dm-title-sm", text: `${ts.table_key} → ${ts.tgt_key || ""}` }),
            el("span", {
              className: "dm-muted tnum",
              style: { marginLeft: "10px" },
              text: `${fmtRows(ts.rows_done)} 行 · ${ts.status}`,
            })
          ),
          el("button", {
            type: "button",
            className: "mac-btn",
            style: { padding: "3px 10px", fontSize: "12px" },
            text: "SQL 存证",
            onClick: () => openSqlProofSheet({ title: ts.table_key, sqls: ts.sql_proofs || [] }),
          })
        )
      );
    }
    card.appendChild(tblList);

    // 完整性脚标与收尾动作
    const sha = snap.receipt?.sha256_digest || "";
    const actions = el("div", { className: "dm-flex-row" });
    if (!isDone) {
      actions.appendChild(
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          text: "续跑未完成分片（禁清表）",
          onClick: async () => {
            try {
              const res = await migratorApi.resumeJob(snap.job_id, "unfinished");
              this.attachRunningJob(res.job_id || res.job?.job_id, res.job);
            } catch (err) {
              Toast.error(err.message || "续跑失败");
            }
          },
        })
      );
    }
    if (snap.receipt?.receipt_id) {
      actions.appendChild(
        el("button", {
          type: "button",
          className: "mac-btn",
          text: "导出验收凭证",
          onClick: () => migratorApi.downloadReceipt(snap.receipt.receipt_id, "html"),
        })
      );
    }
    actions.appendChild(
      el("button", {
        type: "button",
        className: isDone ? "mac-btn mac-btn-primary" : "mac-btn",
        text: "再来一笔",
        onClick: () => {
          this.preflightData = null;
          this.goStep(1);
        },
      })
    );

    card.appendChild(
      el(
        "div",
        { className: "dm-flex-between", style: { paddingTop: "12px", borderTop: "1px solid var(--os-border)" } },
        el("span", {
          className: "mono dm-muted",
          text: sha ? `SHA-256 · ${sha.slice(0, 20)}…` : "本地私有审计已落盘",
        }),
        actions
      )
    );

    this.stage.appendChild(card);
  }
}
