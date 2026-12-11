/**
 * Data.O.G v5.0.0「数据比对」Tab 2：血缘解析 (lineage_pane.js)
 * 阶段一：Excel 映射导入（支持 N:1 多源表、对齐键与导入前实时预览）
 * 阶段二：存储过程 / SQL 代码上传 → 静态预解析 + AI 大模型穿透血缘并主动追问缺失上游表
 */

import { badge, clearEl, el, svgIcon } from "../../core/dom.js";
import { Modal } from "../../ui/modal.js";
import { Toast } from "../../ui/toast.js";
import { comparatorApi } from "./api.js";
import { fetchAvailableLlmOptions, openSupplyScriptModal } from "./modals.js";

const DIALECT_OPTIONS = [
  { id: "DWS", label: "DWS / openGauss / PostgreSQL (PL/pgSQL)" },
  { id: "ORACLE", label: "Oracle / 达梦 DM8 (PL/SQL)" },
  { id: "INCEPTOR", label: "星环 Inceptor / Hive / Spark SQL" },
  { id: "MYSQL", label: "MySQL / OceanBase / Doris / StarRocks" },
];

export class LineageStudioPane {
  constructor({ onCommitted = null } = {}) {
    this.onCommitted = onCommitted;
    this.subMode = "excel"; // excel | code_ai
    this.activeLink = null;
    this.activeTableKey = "";

    // Stage 1: Excel 状态
    this.excelFile = null;
    this.excelPreview = null;
    this.excelEnvMap = {};
    this.excelBusy = false;

    // Stage 2: 代码血缘 AI 会话状态
    this.sessions = [];
    this.activeSession = null;
    this.llmOptions = [];
    this.llmLoaded = false;
    this.aiDraft = {
      target_schema: "",
      target_table: "",
      stop_boundary: "",
      dialect: "DWS",
      provider_id: "",
      model: "",
      user_note: "",
      scripts: [], // [{ filename, content }]
    };
    this.aiBusy = false;
    this.aiBusyText = "";
    this.followupText = "";

    this.root = el("div", { className: "cmp-centered" });
  }

  async hydrate({ activeLink, activeTableKey }) {
    this.activeLink = activeLink;
    this.activeTableKey = activeTableKey || "";
    if (activeLink?.target_db_type && !this.activeSession) {
      this.aiDraft.dialect = activeLink.target_db_type;
    }
    if (!this.llmLoaded) {
      this.llmLoaded = true;
      this.llmOptions = await fetchAvailableLlmOptions();
      if (this.llmOptions.length && !this.aiDraft.provider_id) {
        this.aiDraft.provider_id = this.llmOptions[0].provider_id;
        this.aiDraft.model = this.llmOptions[0].model;
      }
    }
    await this.refreshSessions();
    this.render();
  }

  async refreshSessions() {
    try {
      const res = await comparatorApi.listLineageSessions({
        linkId: this.activeLink?.link_id || "",
        limit: 20,
      });
      this.sessions = res.sessions || [];
    } catch (_e) {
      this.sessions = [];
    }
  }

  async _handleExcelSelected(file, resetEnvMap = true) {
    if (!file) return;
    this.excelFile = file;
    if (resetEnvMap) this.excelEnvMap = {};
    this.excelBusy = true;
    this.render();
    try {
      const res = await comparatorApi.previewPairingsExcel(
        file,
        this.activeLink?.link_id || "",
        this.excelEnvMap
      );
      this.excelPreview = res;
    } catch (err) {
      this.excelPreview = null;
      Toast.error(err.message);
    } finally {
      this.excelBusy = false;
      this.render();
    }
  }

  async _commitExcelUpload() {
    if (!this.excelFile || this.excelBusy) return;
    if ((this.excelPreview?.unresolved_envs || []).some((n) => !this.excelEnvMap[n])) {
      Toast.error("请先为所有未识别的库环境名称选择本地数据源连接");
      return;
    }
    this.excelBusy = true;
    this.render();
    try {
      const res = await comparatorApi.uploadPairingsExcel(this.excelFile, {
        linkId: this.activeLink?.link_id || "",
        envMap: this.excelEnvMap,
      });
      Toast.success(res.message || "Excel 映射已导入");
      this.excelFile = null;
      this.excelPreview = null;
      this.excelEnvMap = {};
      this.onCommitted?.({
        tableKey: res.active_table_key || "",
        linkId: res.active_link?.link_id || "",
        reload: true,
      });
    } catch (err) {
      Toast.error(err.message);
    } finally {
      this.excelBusy = false;
      this.render();
    }
  }

  async _startAiAnalysis() {
    if (!this.aiDraft.scripts.length) {
      Toast.error("请先上传或粘贴至少一份存储过程 / SQL 脚本");
      return;
    }
    this.aiBusy = true;
    this.aiBusyText = "正在进行静态结构提取与大模型血缘穿透...";
    this.render();
    try {
      const res = await comparatorApi.createLineageSession({
        link_id: this.activeLink?.link_id || undefined,
        dialect: this.aiDraft.dialect,
        target_schema: this.aiDraft.target_schema,
        target_table: this.aiDraft.target_table,
        stop_boundary: this.aiDraft.stop_boundary,
        provider_id: this.aiDraft.provider_id,
        model: this.aiDraft.model,
        user_note: this.aiDraft.user_note,
        scripts: this.aiDraft.scripts,
      });
      this.activeSession = res.session || null;
      this.aiDraft.scripts = [];
      this.aiDraft.user_note = "";
      await this.refreshSessions();
      Toast.success("首轮代码血缘解析完成");
    } catch (err) {
      Toast.error(err.message);
    } finally {
      this.aiBusy = false;
      this.aiBusyText = "";
      this.render();
    }
  }

  async _supplyScriptForTable(payload) {
    if (!this.activeSession?.session_id) return;
    this.aiBusy = true;
    this.aiBusyText = `正在拼接上游 ${payload.for_table} 的存储过程血缘...`;
    this.render();
    try {
      const res = await comparatorApi.supplyLineageScript(this.activeSession.session_id, payload);
      this.activeSession = res.session || this.activeSession;
      await this.refreshSessions();
      Toast.success("已完成上游血缘穿透拼接");
    } catch (err) {
      Toast.error(err.message);
    } finally {
      this.aiBusy = false;
      this.aiBusyText = "";
      this.render();
    }
  }

  async _markTerminal(tableRef) {
    if (!this.activeSession?.session_id) return;
    try {
      const res = await comparatorApi.markLineageTerminal(this.activeSession.session_id, tableRef);
      this.activeSession = res.session || this.activeSession;
      await this.refreshSessions();
      Toast.success(`已确认 ${tableRef} 为终态上游表`);
      this.render();
    } catch (err) {
      Toast.error(err.message);
    }
  }

  async _sendFollowup() {
    const msg = this.followupText.trim();
    if (!msg || !this.activeSession?.session_id || this.aiBusy) return;
    this.aiBusy = true;
    this.aiBusyText = "正在按你的说明修正字段血缘...";
    this.render();
    try {
      const res = await comparatorApi.followupLineage(this.activeSession.session_id, {
        message: msg,
        stop_boundary: this.activeSession.stop_boundary,
      });
      this.activeSession = res.session || this.activeSession;
      this.followupText = "";
      await this.refreshSessions();
      Toast.success("字段血缘已更新");
    } catch (err) {
      Toast.error(err.message);
    } finally {
      this.aiBusy = false;
      this.aiBusyText = "";
      this.render();
    }
  }

  async _commitSession() {
    if (!this.activeSession?.session_id) return;
    try {
      const res = await comparatorApi.commitLineageSession(this.activeSession.session_id, {
        link_id: this.activeLink?.link_id || undefined,
        target_schema: this.activeSession.target_schema,
        target_table: this.activeSession.target_table,
        mappings: this.activeSession.resolved_mappings,
      });
      Toast.success(res.message || "血缘映射已写入当前链路");
      this.onCommitted?.({ tableKey: res.table_key || "", reload: true });
    } catch (err) {
      Toast.error(err.message);
    }
  }

  render() {
    const subSeg = el(
      "div",
      { style: { display: "flex", justifyContent: "center", marginBottom: "18px" } },
      el(
        "div",
        { className: "seg-group" },
        ...[
          { id: "excel", label: "Excel 映射导入" },
          { id: "code_ai", label: "存储过程 AI 血缘解析" },
        ].map((t) =>
          el("button", {
            type: "button",
            className: `seg-btn ${this.subMode === t.id ? "is-active" : ""}`,
            text: t.label,
            onClick: () => {
              this.subMode = t.id;
              this.render();
            },
          })
        )
      )
    );

    const content = this.subMode === "excel" ? this._renderExcelStage() : this._renderCodeAiStage();
    clearEl(this.root, subSeg, content);
  }

  _renderExcelStage() {
    const fileInput = el("input", {
      type: "file",
      accept: ".xlsx,.xlsm",
      hidden: true,
      onChange: (e) => {
        const f = e.target.files?.[0];
        if (f) this._handleExcelSelected(f);
      },
    });

    const dropzone = el(
      "div",
      {
        className: "cmp-dropzone",
        onClick: () => fileInput.click(),
        onDragover: (e) => {
          e.preventDefault();
          dropzone.classList.add("is-dragover");
        },
        onDragleave: () => dropzone.classList.remove("is-dragover"),
        onDrop: (e) => {
          e.preventDefault();
          dropzone.classList.remove("is-dragover");
          const f = e.dataTransfer?.files?.[0];
          if (f) this._handleExcelSelected(f);
        },
      },
      svgIcon("upload", 28),
      el("div", {
        style: { fontSize: "14px", fontWeight: "600", color: "var(--os-text)" },
        text: this.excelBusy
          ? "正在解析 Excel 工作簿..."
          : this.excelFile
          ? `已选择：${this.excelFile.name}`
          : "拖入或点击上传映射表 (.xlsx)",
      }),
      el("div", {
        style: { fontSize: "12px", color: "var(--os-text-secondary)" },
        text: "支持新版四级库环境模板（单表可混写多组库对自动归组）、N:1 多源汇聚与老模板向下兼容",
      }),
      fileInput
    );

    const tplBar = el(
      "div",
      { style: { display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "14px", gap: "8px", flexWrap: "wrap" } },
      el("div", { className: "cmp-section-title", style: { margin: "0" }, text: `Excel 四级映射模板与导入 · 当前库对：${this.activeLink?.name || "未选库对"}` }),
      el(
        "div",
        { style: { display: "flex", gap: "8px", flexWrap: "wrap" } },
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm",
          text: "下载新版四级模板",
          onClick: () => comparatorApi.downloadPairingTemplate({ linkId: this.activeLink?.link_id || "" }),
        }),
        this.activeTableKey
          ? el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm",
              text: "导出当前表模板",
              onClick: () => comparatorApi.downloadPairingTemplate({ tableKey: this.activeTableKey, linkId: this.activeLink?.link_id || "" }),
            })
          : null,
        this.activeLink?.link_id
          ? el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm",
              text: "导出当前库对全量",
              onClick: () => comparatorApi.downloadPairingTemplate({ linkId: this.activeLink.link_id, exportLinkAll: true }),
            })
          : null
      )
    );

    let previewCard = null;
    if (this.excelPreview) {
      const pv = this.excelPreview;
      const envGroups = pv.env_groups || [];
      const unresolved = pv.unresolved_envs || [];
      const availConns = pv.available_connections || [];

      const unresCard = unresolved.length
        ? el(
            "div",
            { className: "cmp-card", style: { borderColor: "var(--status-warn)" } },
            el("div", { className: "cmp-section-title" }, el("span", { text: "发现未匹配的库环境名称，请指定本地连接" }), badge(`${unresolved.length} 项待映射`, "warn")),
            ...unresolved.map((envName) =>
              el(
                "div",
                { className: "cmp-group-row" },
                el("span", { className: "mono", style: { fontWeight: "600" }, text: envName }),
                el(
                  "select",
                  {
                    className: "mac-input input-xs",
                    style: { width: "260px" },
                    onChange: (e) => {
                      this.excelEnvMap[envName] = e.target.value;
                      this._handleExcelSelected(this.excelFile, false);
                    },
                  },
                  el("option", { value: "", text: "请选择本地数据源连接...", selected: !this.excelEnvMap[envName] }),
                  ...availConns.map((c) =>
                    el("option", {
                      value: c.connection_id,
                      text: `${c.name} (${c.db_type})`,
                      selected: this.excelEnvMap[envName] === c.connection_id,
                    })
                  )
                )
              )
            )
          )
        : null;

      previewCard = el(
        "div",
        {},
        unresCard,
        el(
          "div",
          { className: "cmp-card" },
          el(
            "div",
            { className: "cmp-section-title" },
            el("span", { text: `解析预览 · ${envGroups.length || 1} 组库对 / ${pv.table_count} 张目标表 / ${pv.row_count} 条字段映射` }),
            el(
              "div",
              { style: { display: "flex", gap: "8px" } },
              el("button", {
                type: "button",
                className: "mac-btn mac-btn-sm",
                text: "重新选择",
                onClick: () => {
                  this.excelFile = null;
                  this.excelPreview = null;
                  this.excelEnvMap = {};
                  this.render();
                },
              }),
              el("button", {
                type: "button",
                className: "mac-btn mac-btn-sm mac-btn-primary",
                disabled: this.excelBusy || unresolved.some((u) => !this.excelEnvMap[u]),
                text: this.excelBusy ? "正在写入..." : "确认按库对归组导入",
                onClick: () => this._commitExcelUpload(),
              })
            )
          ),
          ...(envGroups.length
            ? envGroups.map((eg) =>
                el(
                  "div",
                  { style: { padding: "10px 0", borderBottom: "1px solid var(--os-border)" } },
                  el(
                    "div",
                    { style: { display: "flex", justifyContent: "space-between", alignItems: "center", gap: "8px", marginBottom: "6px", flexWrap: "wrap" } },
                    el("strong", { style: { fontSize: "13px" }, text: eg.group_key }),
                    el(
                      "div",
                      { style: { display: "flex", gap: "6px" } },
                      badge(`${eg.table_count} 表 / ${eg.row_count} 列`, "neutral"),
                      eg.unresolved_envs?.length
                        ? badge("待映射库环境", "warn")
                        : eg.will_create_link
                        ? badge("将自动新建库对", "info")
                        : badge(`归入：${eg.matched_link_name || "当前库对"}`, "success")
                    )
                  ),
                  ...(eg.tables || []).map((t) =>
                    el(
                      "div",
                      { className: "cmp-group-row", style: { padding: "6px 0" } },
                      el(
                        "div",
                        {},
                        el("div", {
                          className: "mono",
                          style: { fontWeight: "600", fontSize: "12.5px" },
                          text: `${t.source_schema}.${t.source_table}  →  ${t.target_schema}.${t.target_table}`,
                        }),
                        el("div", {
                          className: "cmp-group-sub",
                          text: `${t.column_count} 列映射${t.key_columns?.length ? ` · 主键: ${t.key_columns.join(", ")}` : ""}${t.filter_sql ? ` · 条件: ${t.filter_sql}` : ""}`,
                        })
                      ),
                      el(
                        "div",
                        { style: { display: "flex", gap: "6px" } },
                        t.is_multi_source ? badge(`N:1 (${t.source_tables.length} 源表)`, "info") : badge("1:1", "neutral"),
                        t.target_found_in_cache === true
                          ? badge("目标表已命中缓存", "success")
                          : t.target_found_in_cache === false
                          ? badge("缓存未见目标表", "warn")
                          : null
                      )
                    )
                  )
                )
              )
            : [])
        )
      );
    }

    return el("div", {}, el("div", { className: "cmp-card" }, tplBar, dropzone), previewCard);
  }

  _renderCodeAiStage() {
    // 顶部会话切换栏
    const sessionBar = el(
      "div",
      { style: { display: "flex", justifyContent: "space-between", alignItems: "center", gap: "10px", marginBottom: "14px" } },
      el(
        "div",
        { style: { display: "flex", alignItems: "center", gap: "8px", flex: "1", minWidth: "0" } },
        el(
          "select",
          {
            className: "mac-input",
            style: { maxWidth: "340px" },
            onChange: async (e) => {
              const sid = e.target.value;
              if (!sid) {
                this.activeSession = null;
                this.render();
                return;
              }
              try {
                const res = await comparatorApi.getLineageSession(sid);
                this.activeSession = res.session || null;
                this.render();
              } catch (err) {
                Toast.error(err.message);
              }
            },
          },
          el("option", { value: "", text: "+ 新建代码血缘解析", selected: !this.activeSession }),
          ...this.sessions.map((s) =>
            el("option", {
              value: s.session_id,
              text: `${s.title || s.target_table || s.session_id} (${s.status === "converged" ? "已收敛" : s.status === "committed" ? "已写入" : "待补充上游"})`,
              selected: this.activeSession?.session_id === s.session_id,
            })
          )
        ),
        this.activeSession
          ? el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm mac-btn-ghost",
              text: "删除会话",
              onClick: async () => {
                const ok = await Modal.confirm({
                  title: "删除血缘会话",
                  message: "确定删除当前代码血缘解析会话记录吗？",
                  confirmText: "删除",
                  danger: true,
                });
                if (!ok) return;
                await comparatorApi.deleteLineageSession(this.activeSession.session_id);
                this.activeSession = null;
                await this.refreshSessions();
                this.render();
              },
            })
          : null
      ),
      this.activeSession
        ? el("button", {
            type: "button",
            className: "mac-btn mac-btn-sm",
            text: "+ 新建解析",
            onClick: () => {
              this.activeSession = null;
              this.render();
            },
          })
        : null
    );

    if (this.aiBusy) {
      return el(
        "div",
        {},
        sessionBar,
        el(
          "div",
          { className: "cmp-card" },
          el(
            "div",
            { className: "cmp-progress-hero" },
            el("div", { className: "cmp-pulse-focus" }, el("span", { className: "cmp-pulse-dot" }), el("span", { text: this.aiBusyText || "AI 正在解析存储过程血缘..." })),
            el("div", { className: "cmp-group-sub", text: "正在穿透临时表、追踪上游加工链路并核验字段映射" })
          )
        )
      );
    }

    // 状态 A：新建解析上传卡
    if (!this.activeSession) {
      const fileInput = el("input", {
        type: "file",
        multiple: true,
        accept: ".sql,.prc,.pck,.pls,.txt,.hql,.bteq",
        hidden: true,
        onChange: async (e) => {
          const files = Array.from(e.target.files || []);
          for (const f of files) {
            const text = await f.text();
            if (text.trim()) {
              this.aiDraft.scripts.push({ filename: f.name, content: text });
            }
          }
          this.render();
        },
      });

      const pasteBtn = el("button", {
        type: "button",
        className: "mac-btn mac-btn-sm",
        text: "直接粘贴代码",
        onClick: () => {
          let fname = `proc_${this.aiDraft.scripts.length + 1}.sql`;
          let code = "";
          const ta = el("textarea", {
            className: "mac-input mono",
            rows: "12",
            style: { width: "100%", fontSize: "12px" },
            placeholder: "粘贴完整存储过程或 INSERT / MERGE SQL...",
            onInput: (e) => {
              code = e.target.value;
            },
          });
          Modal.open({
            title: "粘贴存储过程 / SQL 代码",
            body: el(
              "div",
              { style: { display: "flex", flexDirection: "column", gap: "10px" } },
              el("input", {
                className: "mac-input mono",
                value: fname,
                placeholder: "脚本文件名",
                onInput: (e) => {
                  fname = e.target.value.trim() || fname;
                },
              }),
              ta
            ),
            footer: [
              el("button", { type: "button", className: "mac-btn", text: "取消", onClick: () => Modal.close() }),
              el("button", {
                type: "button",
                className: "mac-btn mac-btn-primary",
                text: "加入脚本列表",
                onClick: () => {
                  if (!code.trim()) return;
                  this.aiDraft.scripts.push({ filename: fname, content: code });
                  Modal.close();
                  this.render();
                },
              }),
            ],
            width: "660px",
          });
        },
      });

      const modelSelect = el(
        "select",
        {
          className: "mac-input",
          style: { width: "260px" },
          onChange: (e) => {
            const opt = this.llmOptions[Number(e.target.value)];
            if (opt) {
              this.aiDraft.provider_id = opt.provider_id;
              this.aiDraft.model = opt.model;
            }
          },
        },
        ...(this.llmOptions.length
          ? this.llmOptions.map((o, idx) =>
              el("option", {
                value: String(idx),
                text: o.label,
                selected: o.provider_id === this.aiDraft.provider_id && o.model === this.aiDraft.model,
              })
            )
          : [el("option", { value: "", text: "请先在「系统配置 → AI 模型」配置模型" })])
      );

      const dialectSelect = el(
        "select",
        {
          className: "mac-input",
          style: { width: "260px" },
          onChange: (e) => {
            this.aiDraft.dialect = e.target.value;
          },
        },
        ...DIALECT_OPTIONS.map((d) =>
          el("option", { value: d.id, text: d.label, selected: d.id === this.aiDraft.dialect })
        )
      );

      return el(
        "div",
        {},
        sessionBar,
        el(
          "div",
          { className: "cmp-card" },
          el(
            "div",
            { className: "cmp-group-row" },
            el("div", {}, el("div", { className: "cmp-group-lbl", text: "目标表 (选填)" }), el("div", { className: "cmp-group-sub", text: "留空将从存储过程自动识别" })),
            el("input", {
              className: "mac-input mono",
              style: { width: "260px" },
              placeholder: "如：ads.ads_cust_loan_rpt",
              value: this.aiDraft.target_table ? `${this.aiDraft.target_schema}.${this.aiDraft.target_table}`.replace(/^\./, "") : "",
              onInput: (e) => {
                const v = e.target.value.trim();
                if (v.includes(".")) {
                  const [s, t] = v.split(".", 2);
                  this.aiDraft.target_schema = s;
                  this.aiDraft.target_table = t;
                } else {
                  this.aiDraft.target_table = v;
                }
              },
            })
          ),
          el(
            "div",
            { className: "cmp-group-row" },
            el("div", {}, el("div", { className: "cmp-group-lbl", text: "预期穿透终点层 (选填)" }), el("div", { className: "cmp-group-sub", text: "命中该层/前缀的表将不再继续追问" })),
            el("input", {
              className: "mac-input mono",
              style: { width: "260px" },
              placeholder: "如：ods 或 ods_core",
              value: this.aiDraft.stop_boundary,
              onInput: (e) => {
                this.aiDraft.stop_boundary = e.target.value;
              },
            })
          ),
          el(
            "div",
            { className: "cmp-group-row" },
            el("div", { className: "cmp-group-lbl", text: "代码方言" }),
            dialectSelect
          ),
          el(
            "div",
            { className: "cmp-group-row" },
            el("div", { className: "cmp-group-lbl", text: "解析大模型" }),
            modelSelect
          ),
          el(
            "div",
            { style: { marginTop: "14px" } },
            el(
              "div",
              { className: "cmp-dropzone", onClick: () => fileInput.click() },
              svgIcon("upload", 24),
              el("div", { style: { fontSize: "13.5px", fontWeight: "600" }, text: "上传存储过程 / SQL 脚本（支持多文件）" }),
              el("div", { style: { fontSize: "12px", color: "var(--os-text-secondary)" }, text: "支持 .sql / .prc / .hql / .txt，自动穿透内部临时表并识别缺失上游" }),
              fileInput
            ),
            el(
              "div",
              { style: { display: "flex", justifyContent: "space-between", alignItems: "center", marginTop: "10px", gap: "8px", flexWrap: "wrap" } },
              el(
                "div",
                { className: "cmp-pills" },
                ...this.aiDraft.scripts.map((sc, idx) =>
                  el(
                    "span",
                    { className: "cmp-chip is-active" },
                    el("span", { text: `${sc.filename} (${sc.content.split("\n").length}行)` }),
                    el("button", {
                      type: "button",
                      style: { border: "0", background: "transparent", cursor: "pointer", color: "inherit", padding: "0 2px" },
                      text: "×",
                      onClick: () => {
                        this.aiDraft.scripts.splice(idx, 1);
                        this.render();
                      },
                    })
                  )
                )
              ),
              el(
                "div",
                { style: { display: "flex", gap: "8px" } },
                pasteBtn,
                el("button", {
                  type: "button",
                  className: "mac-btn mac-btn-primary",
                  disabled: !this.aiDraft.scripts.length,
                  text: "开始血缘解析",
                  onClick: () => this._startAiAnalysis(),
                })
              )
            )
          )
        )
      );
    }

    // 状态 B：多轮收敛工作台（缺失上游追问卡 + 已收敛字段映射预览 + 一键落盘）
    const s = this.activeSession;
    const pending = Array.isArray(s.pending_requests) ? s.pending_requests : [];
    const mappings = Array.isArray(s.resolved_mappings) ? s.resolved_mappings : [];
    const scripts = Array.isArray(s.scripts) ? s.scripts : [];
    const lastAssist = [...(s.chat_history || [])].reverse().find((m) => m.role === "assistant");

    const headCard = el(
      "div",
      { className: "cmp-card" },
      el(
        "div",
        { style: { display: "flex", justifyContent: "space-between", alignItems: "center", gap: "10px", marginBottom: "10px" } },
        el(
          "div",
          {},
          el("div", { className: "mono", style: { fontSize: "15px", fontWeight: "700" }, text: `${s.target_schema ? s.target_schema + "." : ""}${s.target_table || "未识别目标表"}` }),
          el("div", { className: "cmp-group-sub", text: lastAssist?.text || `已解析 ${mappings.length} 条字段血缘` })
        ),
        badge(
          pending.length ? `待补充 ${pending.length} 张上游` : s.status === "committed" ? "已写入映射" : "血缘已收敛",
          pending.length ? "warn" : "success"
        )
      ),
      el(
        "div",
        { className: "cmp-pills" },
        el("span", { className: "cmp-group-sub", text: "已上传脚本：" }),
        ...scripts.map((sc) => badge(sc.filename, "neutral")),
        ...(s.terminal_tables || []).map((t) => badge(`终点: ${t}`, "info"))
      )
    );

    // 待补充上游表追问卡片队列
    let pendingCard = null;
    if (pending.length) {
      pendingCard = el(
        "div",
        { className: "cmp-card" },
        el("div", { className: "cmp-section-title" }, el("span", { text: "AI 追问：待补充上游加工存储过程" }), badge(`${pending.length} 项`, "warn")),
        ...pending.map((req) =>
          el(
            "div",
            { className: "cmp-req-card" },
            el(
              "div",
              { style: { minWidth: "0" } },
              el("div", { className: "mono", style: { fontWeight: "700", fontSize: "13.5px" }, text: req.table_ref }),
              el("div", { style: { fontSize: "12.5px", marginTop: "3px" }, text: req.question }),
              req.affected_target_cols?.length
                ? el("div", { className: "cmp-group-sub mono", text: `影响字段：${req.affected_target_cols.join(", ")}` })
                : null
            ),
            el(
              "div",
              { style: { display: "flex", gap: "8px", flexShrink: "0" } },
              el("button", {
                type: "button",
                className: "mac-btn mac-btn-sm mac-btn-primary",
                text: "补充存储过程",
                onClick: () =>
                  openSupplyScriptModal({
                    tableRef: req.table_ref,
                    onSubmit: (pl) => this._supplyScriptForTable(pl),
                  }),
              }),
              el("button", {
                type: "button",
                className: "mac-btn mac-btn-sm",
                text: "以此为终点",
                onClick: () => this._markTerminal(req.table_ref),
              })
            )
          )
        )
      );
    }

    // 自然语言纠偏补充条
    const followupBar = el(
      "div",
      { className: "cmp-card", style: { padding: "12px 14px" } },
      el(
        "div",
        { style: { display: "flex", gap: "8px", alignItems: "center" } },
        el("input", {
          className: "mac-input",
          style: { flex: "1" },
          placeholder: "可补充说明或纠偏（如：dim_org 不再上追；loan_bal 改取 ods_loan.prin_amt）...",
          value: this.followupText,
          onInput: (e) => {
            this.followupText = e.target.value;
          },
          onKeydown: (e) => {
            if (e.key === "Enter" && !e.isComposing) this._sendFollowup();
          },
        }),
        el("button", {
          type: "button",
          className: "mac-btn",
          text: "发送纠偏",
          onClick: () => this._sendFollowup(),
        })
      )
    );

    // 已解析字段血缘预览表
    const mappingsCard = el(
      "div",
      { className: "cmp-card is-flush" },
      el(
        "div",
        { style: { padding: "14px 18px", display: "flex", justifyContent: "space-between", alignItems: "center", borderBottom: "1px solid var(--os-border)" } },
        el("strong", { style: { fontSize: "13px" }, text: `字段级血缘映射 (${mappings.length})` }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-primary",
          disabled: !mappings.length,
          text: "写入映射并查看结构 →",
          onClick: () => this._commitSession(),
        })
      ),
      el(
        "div",
        { style: { maxHeight: "340px", overflow: "auto" } },
        mappings.length
          ? el(
              "table",
              { className: "cmp-diff-table" },
              el(
                "thead",
                {},
                el(
                  "tr",
                  {},
                  el("th", { text: "上游源表.字段" }),
                  el("th", { text: "目标字段" }),
                  el("th", { text: "加工规则 / 中间链路" }),
                  el("th", { text: "元数据核验" }),
                  el("th", { style: { width: "44px" }, text: "" })
                )
              ),
              el(
                "tbody",
                {},
                ...mappings.map((m, idx) =>
                  el(
                    "tr",
                    {},
                    el("td", {
                      className: "mono",
                      text: `${m.source_schema ? m.source_schema + "." : ""}${m.source_table}.${m.source_col}`,
                    }),
                    el("td", { className: "mono", style: { fontWeight: "600" }, text: m.target_col }),
                    el(
                      "td",
                      {},
                      el("div", { style: { fontSize: "12px" }, text: m.transform_expr || "直取" }),
                      m.intermediate_path || m.evidence_ref
                        ? el("div", {
                            className: "cmp-group-sub mono",
                            text: [m.intermediate_path, m.evidence_ref].filter(Boolean).join(" · "),
                          })
                        : null
                    ),
                    el(
                      "td",
                      {},
                      m.cross_compat?.capacity_status === "INSUFFICIENT"
                        ? badge("容量不足", "danger")
                        : m.source_exists === true && m.target_exists === true
                        ? badge("双端已命中", "success")
                        : m.source_exists === false || m.target_exists === false
                        ? badge("缓存未见", "warn")
                        : badge(`${Math.round((m.confidence || 0.9) * 100)}%`, "neutral")
                    ),
                    el(
                      "td",
                      {},
                      el(
                        "button",
                        {
                          type: "button",
                          className: "cmp-icon-btn",
                          title: "移除此行",
                          onClick: () => {
                            s.resolved_mappings.splice(idx, 1);
                            this.render();
                          },
                        },
                        svgIcon("trash", 13)
                      )
                    )
                  )
                )
              )
            )
          : el("div", { className: "cmp-empty-state", text: "暂无解析出的字段映射" })
      )
    );

    return el("div", {}, sessionBar, headCard, pendingCard, followupBar, mappingsCard);
  }
}
