/**
 * Data.O.G 数据探查 · 跨数据库分区表与数据倾斜可视化工作台 (PartitionInspectorPane)
 *
 * Apple HIG 极简行动线设计：
 * - 零文字墙、高留白、Inset Grouped List、tabular-nums 精确对齐、双色主题无缝自适应；
 * - 严格零 innerHTML / outerHTML / insertAdjacentHTML / 阻塞弹窗；
 * - 100% 只读探查通道 + 完整 SQL 存证 Sheet + 一键跳转分区裁剪预览 SQL。
 */

import { explorerApi } from "../../api/explorer_api.js";
import { isAbortError } from "../../core/http.js";
import { platformApi } from "../../core/platform_api.js";
import { badge, clearEl, copyText, el, statusDot, svgIcon } from "../../core/dom.js";
import { store } from "../../core/state.js";
import { Modal } from "../../ui/modal.js";
import { SqlCodeBox } from "../../ui/sql_code_box.js";
import { Toast } from "../../ui/toast.js";
import {
  formatCompactNumber,
  formatExactNumber,
  formatStorageBytes,
  healthToneClass,
  renderCalmProgressCard,
  renderColumnSkewChart,
  renderNodeDistributionChart,
  renderPartitionBarChart,
  renderSkewGaugePanel,
  statusColorVar,
} from "./partition_charts.js";

function makeTaskId(prefix = "prt") {
  return `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 7)}`;
}

export class PartitionInspectorPane {
  constructor({
    onSendSqlToEditor = null,
    onSelectTableTarget = null,
    onHeaderStateChange = null,
  } = {}) {
    this.onSendSqlToEditor = onSendSqlToEditor;
    this.onSelectTableTarget = onSelectTableTarget;
    this.onHeaderStateChange = onHeaderStateChange;

    this.connectionId = store.state.connections[0]?.connection_id || "";
    this.schemaName = "";
    this.tableName = "";

    this.status = "idle"; // "idle" | "loading" | "ready" | "error"
    this.errorMessage = "";
    this.report = null;

    this.subTab = "overview"; // "overview" | "list" | "definition"
    this.metricKey = "row_count"; // "row_count" | "size_bytes"
    this.sortBy = "ordinal"; // "ordinal" | "desc"
    this.maxBars = 36;
    this.selectedPartKey = "";
    this.listSearch = "";
    this.listStatusFilter = "all"; // "all" | "hotspot" | "elevated" | "normal" | "empty"

    // Schema 分区表快速扫描态
    this.scanLoading = false;
    this.scanResult = null;

    // 字段分布倾斜试算态
    this.profileColumn = "";
    this.profileWhere = "";
    this.profileTopN = 30;
    this.profileLoading = false;
    this.profileResult = null;
    this.profileError = "";

    // 进度态与取消控制
    this._abortCtrl = null;
    this._pollTimer = null;
    this._progressState = {
      title: "正在探查分区",
      stage: "建立只读会话",
      detail: "",
      percent: 15,
    };

    this.root = el("div", { className: "part-root" });
  }

  destroy() {
    this._cancelInFlight();
  }

  _cancelInFlight() {
    if (this._pollTimer) {
      clearInterval(this._pollTimer);
      this._pollTimer = null;
    }
    if (this._abortCtrl) {
      try {
        this._abortCtrl.abort();
      } catch (_e) {
        // 忽略中止异常
      }
      this._abortCtrl = null;
    }
  }

  syncContext({ connectionId, schemaName, tableName } = {}) {
    if (connectionId !== undefined) this.connectionId = connectionId;
    if (schemaName !== undefined) this.schemaName = schemaName;
    if (tableName !== undefined) this.tableName = tableName;
  }

  /**
   * 供父级窗口顶栏右侧渲染：精确统计 + SQL 存证 + 导出
   */
  buildHeaderRightControls() {
    const hasReport = Boolean(this.report && this.status === "ready");
    const isLoading = this.status === "loading";
    const isExact = Boolean(this.report?.mode === "exact" || this.report?.stats_source === "exact");
    const canExact = Boolean(hasReport && this.report?.supports_exact_mode);

    const children = [];

    if (hasReport) {
      children.push(
        el(
          "button",
          {
            type: "button",
            className: "mac-btn mac-btn-sm mac-btn-ghost",
            title: "返回分区表发现与扫描页",
            onClick: () => {
              this.status = "idle";
              this.render();
              this.onHeaderStateChange?.();
            },
          },
          svgIcon("search", 13),
          el("span", { text: "扫描表" })
        ),
        el(
          "button",
          {
            type: "button",
            className: "mac-btn mac-btn-sm mac-btn-ghost",
            title: "查看本次探查执行的全部只读 SQL 与耗时",
            onClick: () => this.openSqlAuditModal(),
          },
          svgIcon("terminal", 13),
          el("span", { text: "SQL 存证" })
        ),
        el(
          "button",
          {
            type: "button",
            className: "mac-btn mac-btn-sm mac-btn-ghost",
            title: "导出分区与倾斜明细为 CSV",
            onClick: () => this.exportPartitions("csv"),
          },
          svgIcon("download", 13),
          el("span", { text: "导出" })
        )
      );
    }

    if (canExact) {
      children.push(
        el("button", {
          type: "button",
          className: `mac-btn mac-btn-sm ${isExact ? "" : "mac-btn-primary"}`.trim(),
          disabled: isLoading,
          title: "执行只读聚合语句实时获取各分区精确行数",
          text: isExact ? "重新实测" : "精确统计",
          onClick: () =>
            this.inspectTable({
              connectionId: this.connectionId,
              schemaName: this.schemaName,
              tableName: this.tableName,
              mode: "exact",
            }),
        })
      );
    } else if (hasReport) {
      children.push(
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm",
          disabled: isLoading,
          text: "刷新",
          onClick: () =>
            this.inspectTable({
              connectionId: this.connectionId,
              schemaName: this.schemaName,
              tableName: this.tableName,
              mode: "fast",
            }),
        })
      );
    }

    return el(
      "div",
      { style: { display: "inline-flex", alignItems: "center", gap: "6px" } },
      children
    );
  }

  _startTaskPolling(taskId) {
    if (this._pollTimer) clearInterval(this._pollTimer);
    this._pollTimer = setInterval(async () => {
      if (this.status !== "loading") {
        clearInterval(this._pollTimer);
        this._pollTimer = null;
        return;
      }
      try {
        const snap = await platformApi.getTaskProgress(taskId);
        const p = snap?.progress;
        if (!p || this.status !== "loading") return;
        this._progressState = {
          ...this._progressState,
          percent: Math.max(this._progressState.percent, Number(p.percent || 18)),
          stage: p.stage || this._progressState.stage,
          detail: p.detail || this._progressState.detail,
        };
        this.render();
      } catch (_e) {
        // 静默忽略轮询瞬时波动
      }
    }, 360);
  }

  async inspectTable({ connectionId, schemaName = "", tableName = "", mode = "fast" } = {}) {
    const cid = String(connectionId || this.connectionId || "").trim();
    const sch = String(schemaName ?? this.schemaName ?? "").trim();
    const tbl = String(tableName || this.tableName || "").trim();
    if (!cid || !tbl) {
      Toast.warn("请先选择连接与表名");
      return;
    }

    this._cancelInFlight();
    const isSameTable =
      cid === this.connectionId &&
      sch.toLowerCase() === this.schemaName.toLowerCase() &&
      tbl.toLowerCase() === this.tableName.toLowerCase();

    this.connectionId = cid;
    this.schemaName = sch;
    this.tableName = tbl;
    if (!isSameTable) {
      this.selectedPartKey = "";
      this.listSearch = "";
      this.listStatusFilter = "all";
      this.profileResult = null;
      this.profileError = "";
      this.profileWhere = "";
      this.subTab = "overview";
    }

    const effMode = mode === "exact" ? "exact" : "fast";
    const taskId = makeTaskId(effMode === "exact" ? "pxt" : "prt");
    this._abortCtrl = new AbortController();
    this.status = "loading";
    this.errorMessage = "";
    this._progressState = {
      title: effMode === "exact" ? `精确统计 ${tbl}` : `探查分区 ${tbl}`,
      stage: "建立只读会话",
      detail: effMode === "exact" ? "正在安全执行有界精确行数统计..." : "正在读取系统目录与分布信息...",
      percent: 16,
    };
    this.render();
    this.onHeaderStateChange?.();
    this._startTaskPolling(taskId);

    try {
      const res = await explorerApi.inspectPartitions(
        {
          connection_id: cid,
          schema_name: sch,
          table_name: tbl,
          mode: effMode,
          timeout_sec: effMode === "exact" ? 45 : 15,
        },
        { taskId, signal: this._abortCtrl.signal }
      );
      const rep = res?.report || null;
      this.report = rep;
      this.status = "ready";
      this.schemaName = rep?.schema_name || sch;
      this.tableName = rep?.table_name || tbl;
      this.metricKey = rep?.summary?.primary_metric_key || "row_count";
      if (!isSameTable || !this.profileColumn) {
        this.profileColumn = rep?.suggested_profile_column || rep?.columns?.[0]?.column_name || "";
      }
      this.render();
      this.onHeaderStateChange?.();
    } catch (err) {
      if (isAbortError(err)) {
        this.status = this.report ? "ready" : "idle";
        this.render();
        this.onHeaderStateChange?.();
        return;
      }
      this.status = "error";
      this.errorMessage = err?.message || "分区探查失败";
      this.render();
      this.onHeaderStateChange?.();
      Toast.error(this.errorMessage);
    } finally {
      if (this._pollTimer) {
        clearInterval(this._pollTimer);
        this._pollTimer = null;
      }
      this._abortCtrl = null;
    }
  }

  async scanSchema({ connectionId = this.connectionId, schemaName = this.schemaName } = {}) {
    const cid = String(connectionId || "").trim();
    if (!cid) {
      Toast.warn("请先选择数据源连接");
      return;
    }
    this.connectionId = cid;
    this.scanLoading = true;
    this.render();
    try {
      const res = await explorerApi.scanSchemaPartitions({
        connection_id: cid,
        schema_name: String(schemaName || "").trim(),
        limit: 200,
      });
      this.scanResult = res;
      if (!res?.tables?.length) {
        Toast.info(res?.note || "当前 Schema 未发现原生分区表");
      }
    } catch (err) {
      if (!isAbortError(err)) {
        Toast.error(err?.message || "扫描分区表失败");
      }
    } finally {
      this.scanLoading = false;
      this.render();
    }
  }

  async runColumnProfile() {
    if (!this.report || !this.profileColumn) {
      Toast.warn("请先选择要分析的字段");
      return;
    }
    this.profileLoading = true;
    this.profileError = "";
    this.render();
    try {
      const res = await explorerApi.profileColumnDistribution({
        connection_id: this.report.connection_id,
        schema_name: this.report.schema_name,
        table_name: this.report.table_name,
        column_name: this.profileColumn,
        where_clause: this.profileWhere,
        top_n: this.profileTopN,
        timeout_sec: 30,
      });
      this.profileResult = res?.profile || null;
    } catch (err) {
      if (!isAbortError(err)) {
        this.profileError = err?.message || "字段分布分析失败";
        Toast.error(this.profileError);
      }
    } finally {
      this.profileLoading = false;
      this.render();
    }
  }

  async exportPartitions(fmt = "csv") {
    const parts = (this.report?.partitions || []).filter((p) => !p.is_intermediate);
    if (!parts.length) {
      Toast.warn("当前暂无分区明细可导出");
      return;
    }
    const cols = ["序号", "分区名", "子分区名", "分区边界", "行数", "存储容量(Bytes)", "占比(%)", "均值倍数", "倾斜状态", "表空间/位置"];
    const rows = parts.map((p) => [
      p.ordinal ?? "",
      p.partition_name ?? "",
      p.subpartition_name ?? "",
      p.boundary ?? "",
      p.row_count ?? 0,
      p.size_bytes ?? "",
      p.share_pct ?? 0,
      p.ratio_to_avg ?? 0,
      p.status_label ?? "",
      p.tablespace ?? "",
    ]);
    try {
      const title = `${this.report.table_name}_partitions`;
      await platformApi.exportQuery({ columns: cols, rows, format: fmt, title }, `${title}.${fmt}`);
      Toast.success(`已导出 ${title}.${fmt}`);
    } catch (err) {
      Toast.error(err?.message || "导出失败");
    }
  }

  openSqlAuditModal(extraAudit = null) {
    const items = extraAudit || this.report?.sql_audit || [];
    const list = el("div", { className: "part-audit-list" });
    if (!items.length) {
      list.appendChild(el("div", { className: "muted", text: "暂无 SQL 执行记录" }));
    } else {
      items.forEach((it, idx) => {
        const stTone = it.status === "ok" ? "success" : it.status === "fallback" ? "warn" : "danger";
        const stText = it.status === "ok" ? "成功" : it.status === "fallback" ? "自动回退" : "失败";
        list.appendChild(
          el(
            "div",
            { className: "part-audit-card" },
            el(
              "div",
              { className: "part-audit-head" },
              el("span", { className: "part-audit-step", text: `${idx + 1}. ${it.step || "查询"}` }),
              el(
                "div",
                { className: "part-audit-meta" },
                badge(stText, stTone),
                el("span", { className: "tnum muted", text: `${it.row_count ?? 0} 行 · ${it.elapsed_ms ?? 0} ms` }),
                el("button", {
                  type: "button",
                  className: "btn btn-xs btn-ghost",
                  text: "复制",
                  onClick: async () => {
                    await copyText(it.sql || "");
                    Toast.success("已复制 SQL");
                  },
                }),
                this.onSendSqlToEditor
                  ? el("button", {
                      type: "button",
                      className: "btn btn-xs btn-ghost",
                      text: "填入编辑器",
                      onClick: () => {
                        Modal.close("send");
                        this.onSendSqlToEditor?.(it.sql || "", { autoRun: false });
                      },
                    })
                  : null
              )
            ),
            el("pre", { className: "part-audit-sql mono", text: it.sql || "" }),
            it.params && it.params.length
              ? el("div", { className: "part-audit-params mono", text: `参数: ${JSON.stringify(it.params)}` })
              : null,
            it.note ? el("div", { className: "part-audit-note", text: it.note }) : null
          )
        );
      });
    }

    Modal.open({
      title: `只读探查 SQL 存证 (${items.length})`,
      width: "min(760px, 92vw)",
      body: list,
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

  _buildEmptyDiscoveryView() {
    const conns = store.state.connections || [];
    if (!this.connectionId && conns.length) {
      this.connectionId = conns[0].connection_id;
    }
    const conn = conns.find((c) => c.connection_id === this.connectionId) || null;
    if (!this.schemaName && conn?.default_schema) {
      this.schemaName = conn.default_schema;
    }
    const effSch = this.schemaName || conn?.default_schema || "";

    const connSelect = el(
      "select",
      {
        className: "mac-input mac-input-sm",
        "aria-label": "选择数据源连接",
        onChange: (e) => {
          this.connectionId = e.target.value;
          const nextC = conns.find((x) => x.connection_id === this.connectionId);
          this.schemaName = nextC?.default_schema || "";
          this.scanResult = null;
          this.onSelectTableTarget?.({
            connectionId: this.connectionId,
            schemaName: this.schemaName,
            tableName: "",
          });
          this.render();
        },
      },
      conns.length
        ? conns.map((c) => {
            const o = el("option", { value: c.connection_id, text: `${c.name} · ${c.db_type}` });
            if (c.connection_id === this.connectionId) o.selected = true;
            return o;
          })
        : [el("option", { value: "", text: "暂无已配置连接" })]
    );

    const schemaInput = el("input", {
      className: "mac-input mac-input-sm",
      placeholder: "Schema",
      style: { width: "128px" },
      value: effSch,
      onInput: (e) => {
        this.schemaName = e.target.value.trim();
      },
      onKeydown: (e) => {
        if (e.key === "Enter") {
          this.scanSchema({ connectionId: this.connectionId, schemaName: this.schemaName });
        }
      },
    });

    const scanListNodes = [];
    if (this.scanResult) {
      const tbls = this.scanResult.tables || [];
      if (tbls.length) {
        scanListNodes.push(
          el(
            "div",
            { className: "part-scan-head" },
            el("span", {
              className: "part-section-label",
              text: `${this.scanResult.schema_name || "当前库"} 分区表 (${tbls.length})`,
            }),
            el("span", { className: "muted tnum", text: `${this.scanResult.elapsed_ms ?? 0} ms` })
          ),
          el(
            "div",
            { className: "part-card part-inset-list part-scan-list" },
            ...tbls.map((t) =>
              el(
                "button",
                {
                  type: "button",
                  className: "part-inset-row part-scan-item",
                  onClick: () => {
                    this.onSelectTableTarget?.({
                      connectionId: this.connectionId,
                      schemaName: t.schema_name,
                      tableName: t.table_name,
                    });
                    this.inspectTable({
                      connectionId: this.connectionId,
                      schemaName: t.schema_name,
                      tableName: t.table_name,
                      mode: "fast",
                    });
                  },
                },
                el(
                  "div",
                  { className: "part-scan-left" },
                  el("span", { className: "mono part-scan-name", text: t.table_name }),
                  el("span", { className: "part-pill part-pill-xs is-info", text: t.partition_strategy || "PARTITION" })
                ),
                el(
                  "div",
                  { className: "part-scan-right" },
                  t.partition_count !== null && t.partition_count !== undefined
                    ? el("span", { className: "tnum", text: `${t.partition_count} 分区` })
                    : null,
                  t.est_rows !== null && t.est_rows !== undefined
                    ? el("span", { className: "tnum muted", text: `${formatCompactNumber(t.est_rows)} 行` })
                    : null,
                  el("span", { className: "part-chevron", text: "›" })
                )
              )
            )
          )
        );
      } else {
        scanListNodes.push(
          el("div", {
            className: "part-scan-empty-note",
            text: this.scanResult.note || "该 Schema 下暂未发现原生分区表，可直接从左侧点选任意表做字段倾斜分析。",
          })
        );
      }
    }

    return el(
      "div",
      { className: "part-stage-center" },
      el(
        "div",
        { className: "part-card part-landing-card" },
        el("div", { className: "part-landing-icon" }, svgIcon("layers", 26)),
        el("h2", { className: "part-landing-title", text: "分区与数据倾斜透视" }),
        el("p", {
          className: "part-landing-sub",
          text: "在左侧目录树点选任意表，或选择数据源扫描当前 Schema 分区表",
        }),
        el(
          "div",
          { className: "part-landing-actions part-landing-picker" },
          connSelect,
          schemaInput,
          el("button", {
            type: "button",
            className: "mac-btn mac-btn-sm mac-btn-primary",
            disabled: this.scanLoading || !this.connectionId,
            text: this.scanLoading ? "扫描中..." : "扫描分区表",
            onClick: () => this.scanSchema({ connectionId: this.connectionId, schemaName: this.schemaName || effSch }),
          })
        ),
        ...scanListNodes
      )
    );
  }

  _buildErrorView() {
    return el(
      "div",
      { className: "part-stage-center" },
      el(
        "div",
        { className: "part-card part-landing-card" },
        el("div", { className: "part-landing-icon is-danger" }, svgIcon("activity", 24)),
        el("h2", { className: "part-landing-title", text: "探查未能完成" }),
        el("p", { className: "part-landing-sub", text: this.errorMessage || "请检查数据源连接状态与权限" }),
        el(
          "div",
          { className: "part-landing-actions" },
          el("button", {
            type: "button",
            className: "mac-btn mac-btn-primary",
            text: "重试",
            onClick: () =>
              this.inspectTable({
                connectionId: this.connectionId,
                schemaName: this.schemaName,
                tableName: this.tableName,
                mode: "fast",
              }),
          }),
          el("button", {
            type: "button",
            className: "mac-btn",
            text: "返回发现页",
            onClick: () => {
              this.status = "idle";
              this.report = null;
              this.render();
              this.onHeaderStateChange?.();
            },
          })
        )
      )
    );
  }

  _buildHeroBar(rep) {
    const def = rep.definition || {};
    const sm = rep.summary || {};
    const fq = rep.schema_name ? `${rep.schema_name}.${rep.table_name}` : rep.table_name;
    const verSuffix = rep.engine_version ? ` ${rep.engine_version}` : "";
    const stratPillText = rep.is_partitioned
      ? `${def.partition_strategy || "PARTITION"} · ${sm.partition_count ?? 0} 分区`
      : "未分区表";
    const freshText =
      rep.stats_source === "exact"
        ? `精确统计 · ${rep.elapsed_ms ?? 0} ms`
        : `目录估算 · ${rep.elapsed_ms ?? 0} ms`;

    const tabs = [
      { id: "overview", label: "分布与倾斜" },
      { id: "list", label: `分区明细 (${sm.partition_count ?? 0})` },
      { id: "definition", label: "分区定义" },
    ];

    return el(
      "div",
      { className: "part-card part-hero-bar" },
      el(
        "div",
        { className: "part-hero-left" },
        el("div", { className: "part-hero-title mono", title: fq, text: fq }),
        el(
          "div",
          { className: "part-hero-pills" },
          el("span", { className: "part-pill is-muted", text: `${rep.engine_label || rep.db_type}${verSuffix}` }),
          el("span", {
            className: `part-pill ${rep.is_partitioned ? "is-info" : "is-muted"}`,
            text: stratPillText,
          }),
          def.distribute_clause
            ? el("span", { className: "part-pill is-muted mono", text: def.distribute_clause })
            : null,
          statusDot(freshText, rep.stats_source === "exact" ? "success" : "info")
        )
      ),
      el(
        "div",
        { className: "seg-group", role: "tablist", "aria-label": "分区透视子视图" },
        ...tabs.map((t) =>
          el("button", {
            type: "button",
            role: "tab",
            "aria-selected": String(this.subTab === t.id),
            className: `seg-btn ${this.subTab === t.id ? "is-active" : ""}`.trim(),
            text: t.label,
            onClick: () => {
              this.subTab = t.id;
              this.render();
            },
          })
        )
      )
    );
  }

  _buildKpiRow(rep) {
    const sm = rep.summary || {};
    const primarySkew = this._getActivePartitionSkew(rep);
    const nodeSkew = rep.skew?.by_nodes || null;

    // Tile 1: 分区总数
    const k1Val = rep.is_partitioned ? formatExactNumber(sm.partition_count) : "0";
    const k1Sub = rep.is_partitioned
      ? sm.subpartition_count > 0
        ? `含 ${sm.subpartition_count} 个子分区 · 空 ${sm.empty_partition_count}`
        : sm.empty_partition_count > 0
        ? `含 ${sm.empty_partition_count} 个空分区`
        : "全部非空活跃"
      : rep.definition?.storage_engine || "单表存储";

    // Tile 2: 数据规模
    const k2Val =
      sm.total_rows > 0 || rep.stats_source === "exact"
        ? `${formatCompactNumber(sm.total_rows)} 行`
        : sm.total_bytes
        ? formatStorageBytes(sm.total_bytes)
        : "待实测";
    const k2Sub =
      sm.total_bytes !== null && sm.total_bytes !== undefined
        ? `占用 ${formatStorageBytes(sm.total_bytes)}`
        : rep.stats_source === "exact"
        ? "实测精确行数"
        : "系统统计估算";

    // Tile 3: 分区倾斜度
    const k3Level = primarySkew?.health_level || "unavailable";
    const k3Val =
      primarySkew?.stats_reliable && primarySkew?.count >= 2 && primarySkew?.max_avg_ratio > 0
        ? `${Number(primarySkew.max_avg_ratio).toFixed(2)}×`
        : rep.is_partitioned
        ? primarySkew?.health_label || "待实测"
        : "未分区";
    const k3SubNode = rep.is_partitioned
      ? el(
          "span",
          { className: "part-kpi-sub-row" },
          el("span", { className: `part-dot ${healthToneClass(k3Level)}` }),
          el("span", {
            text:
              primarySkew?.stats_reliable && primarySkew?.count >= 2
                ? `${primarySkew.health_label} · Gini ${Number(primarySkew.gini || 0).toFixed(2)}`
                : "可点击「精确统计」实测",
          })
        )
      : el("span", { className: "part-kpi-sub", text: "可按下方字段试算倾斜" });

    // Tile 4: MPP 节点倾斜 OR 最大单分区集中度
    let k4Label = "最大单分区";
    let k4Val = "-";
    let k4Sub = "无集中度数据";
    let k4Tone = "is-muted";
    if (nodeSkew && nodeSkew.count >= 2 && nodeSkew.stats_reliable) {
      k4Label = `${rep.node_unit_label || "节点"}倾斜`;
      k4Val = `${Number(nodeSkew.node_skew_pct || 0).toFixed(1)}%`;
      k4Sub = `${nodeSkew.health_label} · ${nodeSkew.count} 个节点`;
      k4Tone = healthToneClass(nodeSkew.health_level);
    } else if (primarySkew && primarySkew.stats_reliable && primarySkew.top1_name) {
      k4Val = `${Number(primarySkew.top1_share_pct || 0).toFixed(1)}%`;
      k4Sub = primarySkew.top1_name;
      k4Tone = primarySkew.top1_share_pct >= 40 ? "is-danger" : primarySkew.top1_share_pct >= 25 ? "is-warn" : "is-ok";
    }

    return el(
      "div",
      { className: "part-kpi-grid" },
      el(
        "div",
        { className: "part-card part-kpi-card" },
        el("span", { className: "part-kpi-label", text: "分区数量" }),
        el("div", { className: "part-kpi-value tnum", text: k1Val }),
        el("span", { className: "part-kpi-sub", text: k1Sub })
      ),
      el(
        "div",
        { className: "part-card part-kpi-card" },
        el("span", { className: "part-kpi-label", text: "数据规模" }),
        el("div", { className: "part-kpi-value tnum", text: k2Val }),
        el("span", { className: "part-kpi-sub", text: k2Sub })
      ),
      el(
        "div",
        { className: "part-card part-kpi-card" },
        el("span", { className: "part-kpi-label", text: "分区峰值 / 均值" }),
        el("div", { className: "part-kpi-value tnum", text: k3Val }),
        k3SubNode
      ),
      el(
        "div",
        { className: "part-card part-kpi-card" },
        el("span", { className: "part-kpi-label", text: k4Label }),
        el("div", { className: "part-kpi-value tnum", text: k4Val }),
        el(
          "span",
          { className: "part-kpi-sub-row", title: k4Sub },
          el("span", { className: `part-dot ${k4Tone}` }),
          el("span", { className: "part-ellipsis", text: k4Sub })
        )
      )
    );
  }

  _getActivePartitionSkew(rep) {
    if (!rep?.skew) return null;
    if (this.metricKey === "size_bytes" && rep.summary?.has_size_stats) {
      return rep.skew.by_size || rep.skew.primary;
    }
    return rep.skew.by_rows || rep.skew.primary;
  }

  _buildInsightsStrip(rep) {
    const items = [...(rep.insights || [])];
    for (const w of rep.warnings || []) {
      if (items.length < 4) {
        items.push({ severity: "info", text: w });
      }
    }
    if (!items.length) return null;
    return el(
      "div",
      { className: "part-insights-row" },
      ...items.map((ins) => {
        const tone =
          ins.severity === "danger"
            ? "is-danger"
            : ins.severity === "warn"
            ? "is-warn"
            : ins.severity === "success"
            ? "is-ok"
            : "is-info";
        return el(
          "div",
          { className: `part-insight-chip ${tone}` },
          el("span", { className: `part-dot ${tone}` }),
          el("span", { text: ins.text }),
          ins.action === "run_exact" && rep.supports_exact_mode
            ? el("button", {
                type: "button",
                className: "part-insight-link",
                text: `${ins.action_label || "精确统计"} →`,
                onClick: () =>
                  this.inspectTable({
                    connectionId: rep.connection_id,
                    schemaName: rep.schema_name,
                    tableName: rep.table_name,
                    mode: "exact",
                  }),
              })
            : null
        );
      })
    );
  }

  _buildOverviewTab(rep) {
    const nodes = [];
    nodes.push(this._buildKpiRow(rep));

    const insStrip = this._buildInsightsStrip(rep);
    if (insStrip) nodes.push(insStrip);

    const leafParts = (rep.partitions || []).filter((p) => !p.is_intermediate);
    const activeSkew = this._getActivePartitionSkew(rep);

    // 1. 分区分布柱状图 + 倾斜诊断仪表盘（当存在分区时呈现）
    if (rep.is_partitioned && leafParts.length > 0) {
      const hasRows = Boolean(rep.summary?.has_row_stats);
      const hasSize = Boolean(rep.summary?.has_size_stats);
      if (this.metricKey === "size_bytes" && !hasSize) this.metricKey = "row_count";

      const selectedPart = leafParts.find((p) => {
        const k = p.subpartition_name ? `${p.partition_name}::${p.subpartition_name}` : String(p.partition_name || p.ordinal);
        return k === this.selectedPartKey;
      });

      const chartHeader = el(
        "div",
        { className: "part-card-head" },
        el(
          "div",
          { className: "part-card-title-wrap" },
          el("h3", { className: "part-card-title", text: "分区数据分布" }),
          el("span", {
            className: "muted tnum",
            text: `${leafParts.length} 个分区`,
          })
        ),
        el(
          "div",
          { className: "part-card-tools" },
          el(
            "div",
            { className: "seg-group part-seg-sm" },
            el("button", {
              type: "button",
              className: `seg-btn ${this.metricKey === "row_count" ? "is-active" : ""}`.trim(),
              disabled: !hasRows && hasSize,
              text: "行数",
              onClick: () => {
                this.metricKey = "row_count";
                this.render();
              },
            }),
            el("button", {
              type: "button",
              className: `seg-btn ${this.metricKey === "size_bytes" ? "is-active" : ""}`.trim(),
              disabled: !hasSize,
              title: hasSize ? "按物理占用容量对比" : "当前目录未提供分区容量字节数",
              text: "容量",
              onClick: () => {
                this.metricKey = "size_bytes";
                this.render();
              },
            })
          ),
          el(
            "div",
            { className: "seg-group part-seg-sm" },
            el("button", {
              type: "button",
              className: `seg-btn ${this.sortBy === "ordinal" ? "is-active" : ""}`.trim(),
              text: "定义序",
              onClick: () => {
                this.sortBy = "ordinal";
                this.render();
              },
            }),
            el("button", {
              type: "button",
              className: `seg-btn ${this.sortBy === "desc" ? "is-active" : ""}`.trim(),
              text: "按大小",
              onClick: () => {
                this.sortBy = "desc";
                this.render();
              },
            })
          )
        )
      );

      const barChartEl = renderPartitionBarChart({
        partitions: leafParts,
        skew: activeSkew,
        metricKey: this.metricKey,
        sortBy: this.sortBy,
        maxBars: this.maxBars,
        selectedKey: this.selectedPartKey,
        onSelect: (_part, key) => {
          this.selectedPartKey = this.selectedPartKey === key ? "" : key;
          this.render();
        },
      });

      const selectedStrip = selectedPart
        ? el(
            "div",
            { className: "part-selected-strip" },
            el(
              "div",
              { className: "part-selected-info" },
              el("span", {
                className: "mono part-selected-name",
                text: selectedPart.subpartition_name
                  ? `${selectedPart.partition_name} / ${selectedPart.subpartition_name}`
                  : selectedPart.partition_name,
              }),
              selectedPart.boundary && selectedPart.boundary !== "-"
                ? el("span", { className: "mono muted part-selected-bound", text: selectedPart.boundary })
                : null,
              el("span", {
                className: "tnum",
                text: `${formatExactNumber(selectedPart.row_count)} 行${
                  selectedPart.size_bytes !== null && selectedPart.size_bytes !== undefined
                    ? ` · ${formatStorageBytes(selectedPart.size_bytes)}`
                    : ""
                } · 占 ${Number(selectedPart.share_pct || 0).toFixed(2)}%`,
              })
            ),
            this.onSendSqlToEditor && selectedPart.preview_sql
              ? el("button", {
                  type: "button",
                  className: "mac-btn mac-btn-sm mac-btn-primary",
                  text: "预览此分区 →",
                  onClick: () => this.onSendSqlToEditor?.(selectedPart.preview_sql, { autoRun: true }),
                })
              : null
          )
        : null;

      const leftCard = el("div", { className: "part-card part-card-pad" }, chartHeader, barChartEl, selectedStrip);
      const rightCard = el(
        "div",
        { className: "part-card part-card-pad" },
        el(
          "div",
          { className: "part-card-head" },
          el("h3", { className: "part-card-title", text: "倾斜诊断" }),
          el("span", {
            className: `part-pill part-pill-xs ${healthToneClass(activeSkew?.health_level)}`,
            text: activeSkew?.health_label || "待实测",
          })
        ),
        renderSkewGaugePanel({ skew: activeSkew, isMpp: false })
      );

      nodes.push(el("div", { className: "part-visual-grid" }, leftCard, rightCard));
    }

    // 2. MPP 物理节点 / DN / BE 分布与倾斜卡片（DWS / Doris / StarRocks / TiDB / OceanBase）
    if (rep.nodes && rep.nodes.length > 0) {
      const nSkew = rep.skew?.by_nodes;
      nodes.push(
        el(
          "div",
          { className: "part-card part-card-pad" },
          el(
            "div",
            { className: "part-card-head" },
            el(
              "div",
              { className: "part-card-title-wrap" },
              el("h3", {
                className: "part-card-title",
                text: `${rep.node_unit_label || "物理节点"}分布与倾斜`,
              }),
              el("span", { className: "muted tnum", text: `${rep.nodes.length} 个节点` })
            ),
            el("span", {
              className: `part-pill ${healthToneClass(nSkew?.health_level)}`,
              text: nSkew?.stats_reliable
                ? `${nSkew.health_label} · 倾斜率 ${Number(nSkew.node_skew_pct || 0).toFixed(1)}%`
                : "已采集",
            })
          ),
          el(
            "div",
            { className: "part-visual-grid part-visual-grid-mpp" },
            renderNodeDistributionChart({ nodes: rep.nodes, nodeSkew: nSkew }),
            renderSkewGaugePanel({ skew: nSkew, isMpp: true })
          )
        )
      );
    }

    // 3. 按字段数据分布与倾斜试算卡片（适用于 SQLite、未分区表及评估候选分布键/分区键）
    nodes.push(this._buildColumnProfilerCard(rep));

    return el("div", { className: "part-flow" }, nodes);
  }

  _buildColumnProfilerCard(rep) {
    let cols = rep.columns || [];
    if (!cols.length) {
      const seen = new Set();
      const synth = [];
      for (const k of [
        ...(rep.definition?.distribute_keys || []),
        ...(rep.definition?.partition_keys || []),
      ]) {
        const clean = String(k || "").trim();
        if (clean && !seen.has(clean.toLowerCase())) {
          seen.add(clean.toLowerCase());
          synth.push({ column_name: clean, data_type: "键字段" });
        }
      }
      cols = synth;
    }
    if (!this.profileColumn && cols.length) {
      this.profileColumn = rep.suggested_profile_column || cols[0].column_name;
    }

    const colSelect = el(
      "select",
      {
        className: "mac-input mac-input-sm",
        "aria-label": "选择倾斜分析字段",
        onChange: (e) => {
          this.profileColumn = e.target.value;
        },
      },
      cols.length
        ? cols.map((c) => {
            const o = el("option", {
              value: c.column_name,
              text: `${c.column_name} (${c.data_type || ""})`,
            });
            if (c.column_name === this.profileColumn) o.selected = true;
            return o;
          })
        : [el("option", { value: "", text: "请手动输入或先刷新元数据" })]
    );

    const whereInput = el("input", {
      className: "mac-input mac-input-sm part-where-input",
      type: "text",
      placeholder: "可选 WHERE 过滤（如 biz_date >= '2026-01-01'）",
      value: this.profileWhere,
      onInput: (e) => {
        this.profileWhere = e.target.value;
      },
      onKeydown: (e) => {
        if (e.key === "Enter") this.runColumnProfile();
      },
    });

    const controls = el(
      "div",
      { className: "part-col-bar" },
      colSelect,
      whereInput,
      el("button", {
        type: "button",
        className: `mac-btn mac-btn-sm ${rep.is_partitioned ? "" : "mac-btn-primary"}`.trim(),
        disabled: this.profileLoading || !this.profileColumn,
        text: this.profileLoading ? "分析中..." : "分析分布",
        onClick: () => this.runColumnProfile(),
      }),
      this.profileResult?.sql_audit?.length
        ? el("button", {
            type: "button",
            className: "mac-btn mac-btn-sm mac-btn-ghost",
            text: "SQL",
            onClick: () => this.openSqlAuditModal(this.profileResult.sql_audit),
          })
        : null
    );

    return el(
      "div",
      { className: "part-card part-card-pad" },
      el(
        "div",
        { className: "part-card-head" },
        el(
          "div",
          { className: "part-card-title-wrap" },
          el("h3", { className: "part-card-title", text: "字段值分布与倾斜试算" }),
          el("span", {
            className: "muted",
            text: rep.is_partitioned ? "验证分布键 / 分区键均匀度" : "按字段实时可视化数据倾斜",
          })
        ),
        this.profileResult
          ? el("span", { className: "muted tnum", text: `${this.profileResult.elapsed_ms ?? 0} ms` })
          : null
      ),
      controls,
      this.profileError ? el("div", { className: "part-col-error", text: this.profileError }) : null,
      this.profileResult ? renderColumnSkewChart(this.profileResult) : null
    );
  }

  _buildListTab(rep) {
    const allParts = (rep.partitions || []).filter((p) => !p.is_intermediate);
    if (!allParts.length) {
      return el(
        "div",
        { className: "part-card part-card-pad" },
        el("div", { className: "part-chart-empty" }, el("span", { text: "当前表未定义原生分区" }))
      );
    }

    const filterBtns = [
      { id: "all", label: `全部 (${allParts.length})` },
      { id: "hotspot", label: "热点" },
      { id: "elevated", label: "偏高" },
      { id: "normal", label: "正常" },
      { id: "empty", label: "空分区" },
    ];

    const countSpan = el("span", {
      className: "muted tnum",
      style: { marginLeft: "auto" },
      text: "",
    });
    const tableWrap = el("div", { className: "part-table-wrap" });

    const renderTableRows = () => {
      const q = this.listSearch.trim().toLowerCase();
      const filtered = allParts.filter((p) => {
        if (this.listStatusFilter !== "all" && (p.status_tag || "normal") !== this.listStatusFilter) {
          return false;
        }
        if (!q) return true;
        const hay = `${p.partition_name || ""} ${p.subpartition_name || ""} ${p.boundary || ""} ${p.tablespace || ""}`.toLowerCase();
        return hay.includes(q);
      });
      countSpan.textContent = `显示 ${filtered.length} / ${allParts.length}`;

      const tbody = el(
        "tbody",
        {},
        filtered.length
          ? filtered.map((p) => {
              const share = Number(p.share_pct || 0);
              const barColor = statusColorVar(p.status_tag || "normal");
              const stTone =
                p.status_tag === "hotspot"
                  ? "is-danger"
                  : p.status_tag === "elevated"
                  ? "is-warn"
                  : p.status_tag === "empty"
                  ? "is-muted"
                  : p.status_tag === "normal"
                  ? "is-ok"
                  : "is-muted";

              return el(
                "tr",
                {},
                el("td", { className: "tnum muted", text: String(p.ordinal ?? "") }),
                el(
                  "td",
                  {},
                  el("span", { className: "mono part-cell-strong", text: p.partition_name || "-" }),
                  p.subpartition_name
                    ? el("div", { className: "mono muted part-cell-sub", text: `↳ ${p.subpartition_name}` })
                    : null
                ),
                el("td", { className: "mono part-cell-bound", title: p.boundary || "", text: p.boundary || "-" }),
                el("td", { className: "tnum part-align-right", text: formatExactNumber(p.row_count) }),
                el("td", { className: "tnum part-align-right", text: formatStorageBytes(p.size_bytes) }),
                el(
                  "td",
                  {},
                  el(
                    "div",
                    { className: "part-mini-share" },
                    el(
                      "div",
                      { className: "part-mini-track" },
                      el("span", {
                        className: "part-mini-fill",
                        style: { width: `${Math.min(100, Math.max(share > 0 ? 2 : 0, share))}%`, background: barColor },
                      })
                    ),
                    el("span", { className: "tnum", text: `${share.toFixed(1)}%` })
                  )
                ),
                el(
                  "td",
                  {},
                  el("span", { className: `part-pill part-pill-xs ${stTone}`, text: p.status_label || "-" })
                ),
                el("td", { className: "mono muted part-cell-ts", title: p.tablespace || "", text: p.tablespace || "-" }),
                el(
                  "td",
                  { className: "part-align-right" },
                  this.onSendSqlToEditor && p.preview_sql
                    ? el("button", {
                        type: "button",
                        className: "btn btn-xs btn-ghost",
                        text: "预览 →",
                        onClick: () => this.onSendSqlToEditor?.(p.preview_sql, { autoRun: true }),
                      })
                    : el("span", { className: "muted", text: "-" })
                )
              );
            })
          : [
              el(
                "tr",
                {},
                el("td", { colSpan: "9", className: "part-table-empty", text: "无匹配筛选条件的分区" })
              ),
            ]
      );

      clearEl(
        tableWrap,
        el(
          "table",
          { className: "part-table", "aria-label": "分区明细表" },
          el(
            "thead",
            {},
            el(
              "tr",
              {},
              el("th", { text: "#" }),
              el("th", { text: "分区名称" }),
              el("th", { text: "分区边界 / 条件" }),
              el("th", { className: "part-align-right", text: "行数" }),
              el("th", { className: "part-align-right", text: "容量" }),
              el("th", { text: "数据占比" }),
              el("th", { text: "状态" }),
              el("th", { text: "表空间 / 位置" }),
              el("th", { className: "part-align-right", text: "操作" })
            )
          ),
          tbody
        )
      );
    };

    const searchInput = el("input", {
      className: "mac-input mac-input-sm",
      type: "search",
      placeholder: "筛选分区名、边界值或表空间...",
      value: this.listSearch,
      style: { width: "240px" },
      onInput: (e) => {
        this.listSearch = e.target.value;
        renderTableRows();
      },
    });

    const filterGroup = el("div", { className: "seg-group part-seg-sm" });
    const renderFilterBtns = () => {
      clearEl(
        filterGroup,
        ...filterBtns.map((f) =>
          el("button", {
            type: "button",
            className: `seg-btn ${this.listStatusFilter === f.id ? "is-active" : ""}`.trim(),
            text: f.label,
            onClick: () => {
              this.listStatusFilter = f.id;
              renderFilterBtns();
              renderTableRows();
            },
          })
        )
      );
    };
    renderFilterBtns();
    renderTableRows();

    const toolbar = el("div", { className: "part-list-toolbar" }, searchInput, filterGroup, countSpan);
    return el("div", { className: "part-card part-card-pad" }, toolbar, tableWrap);
  }

  _buildDefinitionTab(rep) {
    const def = rep.definition || {};
    const colTypeMap = new Map(
      (rep.columns || []).map((c) => [String(c.column_name || "").toLowerCase(), c.data_type || ""])
    );

    const renderKeyPills = (keys) => {
      if (!keys || !keys.length) return el("span", { className: "muted", text: "未定义" });
      return el(
        "div",
        { className: "part-key-pills" },
        ...keys.map((k) => {
          const dt = colTypeMap.get(String(k).toLowerCase());
          return el(
            "span",
            { className: "part-pill is-info mono" },
            el("span", { text: k }),
            dt ? el("span", { className: "part-pill-type", text: dt }) : null
          );
        })
      );
    };

    const rows = [
      { k: "数据库引擎", v: `${rep.engine_label || rep.db_type}${rep.engine_version ? ` (${rep.engine_version})` : ""}` },
      { k: "分区策略", v: def.partition_strategy_label || "未分区" },
      { k: "分区键", node: renderKeyPills(def.partition_keys) },
    ];
    if (def.partition_expression && def.partition_expression !== (def.partition_keys || []).join(", ")) {
      rows.push({ k: "分区表达式", v: def.partition_expression, mono: true });
    }
    if (def.subpartition_strategy && def.subpartition_strategy !== "NONE") {
      rows.push({ k: "子分区策略", v: def.subpartition_strategy_label || def.subpartition_strategy });
      rows.push({ k: "子分区键", node: renderKeyPills(def.subpartition_keys) });
    }
    if (def.interval) {
      rows.push({ k: "自动间隔", v: def.interval, mono: true });
    }
    if (def.distribute_clause || (def.distribute_keys && def.distribute_keys.length)) {
      rows.push({
        k: "分布 / 分桶策略",
        v: def.distribute_clause || def.distribute_strategy || "-",
        mono: true,
      });
      if (def.distribute_keys && def.distribute_keys.length) {
        rows.push({ k: "分布 / 分桶键", node: renderKeyPills(def.distribute_keys) });
      }
    }
    if (def.storage_engine) {
      rows.push({ k: "存储引擎 / 形态", v: def.storage_engine });
    }
    if (def.node_group) {
      rows.push({ k: "节点组 (Node Group)", v: def.node_group, mono: true });
    }
    if (def.location) {
      rows.push({ k: "存储路径", v: def.location, mono: true });
    }
    const props = def.properties || {};
    const propPairs = Object.entries(props).filter(([, v]) => v !== "" && v !== null && v !== undefined);
    if (propPairs.length) {
      rows.push({
        k: "扩展存储参数",
        v: propPairs.map(([pk, pv]) => `${pk}=${pv}`).join(" · "),
        mono: true,
      });
    }

    const groupedCard = el(
      "div",
      { className: "part-card part-inset-list" },
      ...rows.map((r) =>
        el(
          "div",
          { className: "part-inset-row" },
          el("span", { className: "part-inset-key", text: r.k }),
          r.node
            ? r.node
            : el("span", {
                className: `part-inset-val ${r.mono ? "mono" : ""}`.trim(),
                text: String(r.v ?? "-"),
              })
        )
      )
    );

    const ddlBox = new SqlCodeBox({
      title: `${rep.schema_name ? `${rep.schema_name}.` : ""}${rep.table_name} 分区与建表定义`,
      value: rep.raw_ddl || "-- 暂无 DDL 定义",
      readOnly: true,
      frameless: true,
      minHeight: "260px",
      filename: `${rep.table_name || "table"}_partition_ddl.sql`,
    });

    const ddlCard = el(
      "div",
      { className: "part-card part-ddl-card" },
      el(
        "div",
        { className: "part-card-head part-ddl-head" },
        el("h3", { className: "part-card-title", text: "分区定义 DDL" }),
        this.onSendSqlToEditor && rep.raw_ddl
          ? el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm mac-btn-ghost",
              text: "送入 SQL 编辑器",
              onClick: () => this.onSendSqlToEditor?.(rep.raw_ddl, { autoRun: false }),
            })
          : null
      ),
      ddlBox.root
    );

    return el("div", { className: "part-flow" }, groupedCard, ddlCard);
  }

  render() {
    if (this.status === "loading") {
      clearEl(
        this.root,
        renderCalmProgressCard({
          title: this._progressState.title,
          stage: this._progressState.stage,
          detail: this._progressState.detail,
          percent: this._progressState.percent,
          onCancel: () => {
            this._cancelInFlight();
            this.status = this.report ? "ready" : "idle";
            this.render();
            this.onHeaderStateChange?.();
            Toast.info("已取消探查");
          },
        })
      );
      return;
    }

    if (this.status === "error") {
      clearEl(this.root, this._buildErrorView());
      return;
    }

    if (this.status !== "ready" || !this.report) {
      clearEl(this.root, this._buildEmptyDiscoveryView());
      return;
    }

    const rep = this.report;
    let bodyNode;
    if (this.subTab === "list") {
      bodyNode = this._buildListTab(rep);
    } else if (this.subTab === "definition") {
      bodyNode = this._buildDefinitionTab(rep);
    } else {
      bodyNode = this._buildOverviewTab(rep);
    }

    clearEl(
      this.root,
      el(
        "div",
        { className: "part-scroll" },
        el("div", { className: "part-stage" }, this._buildHeroBar(rep), bodyNode)
      )
    );
  }
}
