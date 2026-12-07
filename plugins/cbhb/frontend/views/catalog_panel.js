/**
 * Tab 1: Schema 表目录与治理批量配置面板 (catalog_panel.js)
 * 性能优化与 Apple HIG 交互规范：
 * - 持久化 DOM 骨架 + 模板 select 克隆 + 分帧渲染，彻底消除切表/勾选/搜索/编辑卡顿；
 * - 零实时请求：行内编辑与勾选批量调整先暂存本地缓冲（0ms 响应，绝不丢滚动条），
 *   由「保存更改 (⌘S)」手动保存 + 每 60 秒自动保存统一单事务落库；
 * - 底部停靠式勾选操作条 + 聚焦式「批量调整治理属性」模态弹窗（支持 11 项治理属性 + 覆盖/仅补齐/清空）。
 */

import { badge, clearEl, el } from "/js/core/dom.js";
import { Modal } from "/js/ui/modal.js";
import { Toast } from "/js/ui/toast.js";
import { cbhbApi } from "../api.js";

const AUTO_SAVE_INTERVAL_MS = 60_000;
const FIRST_CHUNK_ROWS = 80;
const FRAME_CHUNK_ROWS = 80;
const CLEAR_SENTINEL = "__CLEAR__";

const CORE_REQUIRED_FIELDS = [
  "asset_catalog",
  "model_designer",
  "storage_mode",
  "retention_period",
  "cleanup_method",
  "table_type",
  "master_replica_flag",
  "is_trade_log",
  "retention_policy",
];

const GOV_FIELD_LABELS = {
  asset_catalog: "资产目录",
  table_type: "表类型",
  master_replica_flag: "主副本标识",
  replica_source_system: "副本来源系统",
  replica_source_table: "副本来源表",
  storage_mode: "存储方式",
  retention_period: "存储期限",
  cleanup_method: "清理方式",
  retention_policy: "保留策略",
  is_trade_log: "是否交易日志表",
  model_designer: "模型设计师",
};

const INLINE_FIELDS = [
  "asset_catalog",
  "table_type",
  "master_replica_flag",
  "storage_mode",
  "retention_period",
  "retention_policy",
];

const DEFAULT_STORAGE_MODE_DEFS = {
  A1: "全量切片",
  A2: "增量切片",
  A3: "全量拉链",
  A4: "增量拉链",
  A5: "主表装载",
};

function fmtStorageMode(code, defs = null) {
  const c = String(code || "").trim();
  if (!c) return "";
  const map = defs || DEFAULT_STORAGE_MODE_DEFS;
  return map[c] ? `${c} · ${map[c]}` : c;
}

function computeGovernanceViolation(cfg, defaultStorageMode = "A1") {
  const period = String(cfg?.retention_period || "").replace(/\s+/g, "");
  const policy = String(cfg?.retention_policy || "").trim();
  if (period !== "永久" && !policy.includes("永久")) return "";
  const effMode = String(cfg?.storage_mode || defaultStorageMode || "A1").trim();
  if (effMode !== "A5") {
    const label = fmtStorageMode(effMode) || "未设置";
    return `仅 A5（主表装载）可使用「永久」保存策略，当前存储方式为 ${label}`;
  }
  return "";
}

function buildSelectTemplate(options, placeholder, labelFn = null) {
  const opts = [
    el("option", { value: "", text: placeholder }),
    ...(options || []).map((v) => el("option", { value: v, text: labelFn ? labelFn(v) : v })),
  ];
  return el("select", { className: "mac-input mac-input-sm" }, opts);
}

function setSelectValue(selectEl, val, labelFn = null) {
  const v = String(val ?? "");
  if (v && !Array.from(selectEl.options).some((o) => o.value === v)) {
    selectEl.appendChild(el("option", { value: v, text: labelFn ? labelFn(v) : v }));
  }
  selectEl.value = v;
}

function computeMissingFields(cfg) {
  const missing = [];
  for (const f of CORE_REQUIRED_FIELDS) {
    if (!String(cfg?.[f] || "").trim()) missing.push(f);
  }
  if (cfg?.master_replica_flag === "副本" && !String(cfg?.replica_source_system || "").trim()) {
    missing.push("replica_source_system");
  }
  return missing;
}

function fmtTimeNow() {
  const d = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export class CatalogPanel {
  constructor({
    getWorkspace,
    getSelectedTables,
    setSelectedTables,
    onOpenTableColumns,
    onOpenAiInfer,
    onReloadWorkspace,
    onSummaryChanged = null,
  }) {
    this.getWorkspace = getWorkspace;
    this.getSelectedTables = getSelectedTables;
    this.setSelectedTables = setSelectedTables;
    this.onOpenTableColumns = onOpenTableColumns;
    this.onOpenAiInfer = onOpenAiInfer;
    this.onReloadWorkspace = onReloadWorkspace;
    this.onSummaryChanged = onSummaryChanged;

    this.root = el("div", { className: "cbhb-panel" });
    this.keyword = "";
    this.statusFilter = "ALL"; // ALL | INCOMPLETE | COMPLETE | BOUND | UNBOUND | NO_PK
    this.typeFilter = "";

    this._wsKey = "";
    this._mounted = false;
    this._renderSeq = 0;
    this._rafId = 0;
    this._searchTimer = null;
    this._autoSaveTimer = null;
    this._savePromise = null;
    this.saving = false;
    this.lastSavedText = "";
    this._lastClickedVisibleIdx = -1;

    // 脏数据跟踪：table_name -> Map<fieldKey, newVal>；baselineMap：table_name -> snapshot config
    this.dirtyTables = new Map();
    this._baselineMap = new Map();
    this._tableDataMap = new Map();
    this._rowMap = new Map(); // table_name -> { tr, chk, selects, statusCell, cnEl, data }
    this._visibleOrder = [];
    this._templates = {};

    this._buildShell();
    this._onKeyDown = (e) => {
      if ((e.metaKey || e.ctrlKey) && String(e.key || "").toLowerCase() === "s") {
        if (this._mounted && this.root.isConnected && this.dirtyTables.size > 0) {
          e.preventDefault();
          this.saveDirtyChanges({ silent: false, isAuto: false });
        }
      }
    };
  }

  _buildShell() {
    // 1. 持久化筛选 + 保存栏
    this.searchInput = el("input", {
      className: "mac-input mac-input-sm cbhb-search-input",
      type: "search",
      placeholder: "搜索表名、中文名或资产目录...",
      value: this.keyword,
      onInput: (e) => {
        this.keyword = e.target.value;
        if (this._searchTimer) clearTimeout(this._searchTimer);
        this._searchTimer = setTimeout(() => {
          this._searchTimer = null;
          this._applyFiltersDom();
        }, 80);
      },
    });

    this.statusSelect = el(
      "select",
      {
        className: "mac-input mac-input-sm",
        onChange: (e) => {
          this.statusFilter = e.target.value;
          this._applyFiltersDom();
        },
      },
      [
        ["ALL", "全部表"],
        ["INCOMPLETE", "仅看治理缺项"],
        ["COMPLETE", "仅看治理完整"],
        ["BOUND", "仅看已落标表"],
        ["UNBOUND", "仅看未落标表"],
        ["NO_PK", "仅看无主键表"],
      ].map(([v, label]) => el("option", { value: v, selected: this.statusFilter === v, text: label }))
    );

    this.typeFilterSelect = el("select", {
      className: "mac-input mac-input-sm",
      onChange: (e) => {
        this.typeFilter = e.target.value;
        this._applyFiltersDom();
      },
    });

    this.countHintEl = el("span", { className: "muted cbhb-count-hint", text: "" });
    this.saveBadgeEl = el("span", { className: "cbhb-save-hint muted", text: "每分钟自动保存" });
    this.discardBtn = el("button", {
      type: "button",
      className: "mac-btn mac-btn-sm mac-btn-ghost",
      text: "放弃修改",
      style: { display: "none" },
      onClick: () => this.discardDirtyChanges(),
    });
    this.saveBtn = el("button", {
      type: "button",
      className: "mac-btn mac-btn-sm mac-btn-primary",
      disabled: true,
      text: "保存更改",
      title: "手动保存当前未保存的修改（支持快捷键 ⌘S / Ctrl+S）",
      onClick: () => this.saveDirtyChanges({ silent: false, isAuto: false }),
    });

    this.toolbarEl = el(
      "div",
      { className: "cbhb-toolbar-row" },
      this.searchInput,
      this.statusSelect,
      this.typeFilterSelect,
      this.countHintEl,
      el(
        "div",
        { className: "cbhb-save-group" },
        this.saveBadgeEl,
        this.discardBtn,
        this.saveBtn
      )
    );

    // 2. 持久化表格主体（仅重建 tbody 行内容，容器不销毁）
    this.headCheck = el("input", {
      type: "checkbox",
      "aria-label": "全选当前显示的表",
      onChange: (e) => this._toggleSelectAllVisible(e.target.checked),
    });

    this.tbodyEl = el("tbody", {});
    this.tbodyEl.addEventListener("change", (e) => this._onTbodyChange(e));
    this.tbodyEl.addEventListener("click", (e) => this._onTbodyClick(e));

    this.tableWrapEl = el(
      "div",
      { className: "cbhb-table-wrap" },
      el(
        "table",
        { className: "cbhb-table" },
        el(
          "thead",
          {},
          el(
            "tr",
            {},
            el("th", { className: "cbhb-col-chk" }, this.headCheck),
            el("th", { text: "表名 / 中文名" }),
            el("th", { text: "资产目录" }),
            el("th", { text: "表类型" }),
            el("th", { text: "主副本" }),
            el("th", { text: "存储方式" }),
            el("th", { text: "存储期限" }),
            el("th", { text: "数据保留策略" }),
            el("th", { text: "主键 / 业务主键 / 落标" }),
            el("th", { text: "治理状态" }),
            el("th", { text: "操作" })
          )
        ),
        this.tbodyEl
      )
    );

    this.emptyHintEl = el("div", {
      className: "cbhb-empty",
      style: { display: "none" },
      text: "没有符合当前筛选条件的库表。",
    });

    // 3. 底部停靠式勾选批量调整栏（勾选 >= 1 张表时出现）
    this.selSummaryEl = el("strong", { className: "cbhb-sel-summary", text: "已选 0 张表" });
    this.selectionBarEl = el(
      "div",
      { className: "cbhb-selection-bar", style: { display: "none" } },
      el(
        "div",
        { className: "cbhb-sel-left" },
        this.selSummaryEl,
        el("button", {
          type: "button",
          className: "btn btn-xs btn-ghost",
          text: "全选当前筛选",
          onClick: () => this._toggleSelectAllVisible(true),
        }),
        el("button", {
          type: "button",
          className: "btn btn-xs btn-ghost",
          text: "反选",
          onClick: () => this._invertVisibleSelection(),
        }),
        el("button", {
          type: "button",
          className: "btn btn-xs btn-ghost",
          text: "清空勾选",
          onClick: () => this._clearAllSelection(),
        })
      ),
      el(
        "div",
        { className: "cbhb-sel-right" },
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm",
          text: "AI 批量推断",
          onClick: () => this.onOpenAiInfer(Array.from(this.getSelectedTables())),
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm mac-btn-primary",
          text: "批量调整治理属性",
          onClick: () => this._openBatchAdjustModal(),
        })
      )
    );

    clearEl(this.root, this.toolbarEl, this.tableWrapEl, this.emptyHintEl, this.selectionBarEl);
  }

  destroy() {
    this._mounted = false;
    if (this._rafId) {
      cancelAnimationFrame(this._rafId);
      this._rafId = 0;
    }
    if (this._searchTimer) {
      clearTimeout(this._searchTimer);
      this._searchTimer = null;
    }
    if (this._autoSaveTimer) {
      clearInterval(this._autoSaveTimer);
      this._autoSaveTimer = null;
    }
    globalThis.removeEventListener?.("keydown", this._onKeyDown);
  }

  hasUnsavedChanges() {
    return this.dirtyTables.size > 0;
  }

  setStatusFilter(nextFilter) {
    this.statusFilter = nextFilter || "ALL";
    if (this.statusSelect) {
      this.statusSelect.value = this.statusFilter;
    }
    if (this._rowMap.size > 0) {
      this._applyFiltersDom();
    }
  }

  resetForWorkspace(ws) {
    const nextKey = ws ? `${ws.connection_id}::${ws.schema_name}` : "";
    const sameSchema = nextKey && nextKey === this._wsKey;
    const prevScroll = sameSchema ? this.tableWrapEl.scrollTop : 0;

    this._wsKey = nextKey;
    this.dirtyTables.clear();
    this._baselineMap.clear();
    this._tableDataMap.clear();
    this._lastClickedVisibleIdx = -1;
    this.lastSavedText = "";

    if (ws) {
      for (const t of ws.tables || []) {
        this._tableDataMap.set(t.table_name, t);
        this._baselineMap.set(t.table_name, { ...(t.config || {}) });
      }
    }

    if (this._mounted && this.root.isConnected) {
      this._rebuildTableRows(ws, { preserveScrollTop: prevScroll });
      this._syncSaveUi();
      this._syncSelectionUi();
    }
  }

  mount(container) {
    clearEl(container, this.root);
    this._mounted = true;
    globalThis.removeEventListener?.("keydown", this._onKeyDown);
    globalThis.addEventListener?.("keydown", this._onKeyDown);

    if (!this._autoSaveTimer) {
      this._autoSaveTimer = setInterval(() => {
        if (this._mounted && this.dirtyTables.size > 0 && !this.saving) {
          this.saveDirtyChanges({ silent: true, isAuto: true });
        }
      }, AUTO_SAVE_INTERVAL_MS);
    }

    const ws = this.getWorkspace();
    if (!ws) {
      this._renderEmptyWorkspace();
      return;
    }
    if (this._rowMap.size === 0 || this._wsKey !== `${ws.connection_id}::${ws.schema_name}`) {
      this.resetForWorkspace(ws);
    } else {
      this._applyFiltersDom();
      this._syncSaveUi();
      this._syncSelectionUi();
    }
  }

  _renderEmptyWorkspace() {
    clearEl(this.tbodyEl);
    this._rowMap.clear();
    this.tableWrapEl.style.display = "none";
    this.selectionBarEl.style.display = "none";
    this.emptyHintEl.textContent = "请在左侧目录树选择一个数据源与 Schema。";
    this.emptyHintEl.style.display = "block";
    this.countHintEl.textContent = "";
  }

  _rebuildTemplates(ws) {
    const vocab = ws?.vocab || {};
    const defs = ws?.storage_mode_definitions || DEFAULT_STORAGE_MODE_DEFS;
    this._storageModeDefs = defs;
    this._templates = {
      asset_catalog: buildSelectTemplate(vocab.asset_catalog || [], "选择资产目录..."),
      table_type: buildSelectTemplate(vocab.table_type || [], "表类型..."),
      master_replica_flag: buildSelectTemplate(vocab.master_replica_flag || [], "主/副"),
      storage_mode: buildSelectTemplate(vocab.storage_mode || [], "存储方式...", (v) => fmtStorageMode(v, defs)),
      retention_period: buildSelectTemplate(vocab.retention_period || [], "存储期限..."),
      retention_policy: buildSelectTemplate(vocab.retention_policy || [], "保留策略..."),
    };
    this._templates.storage_mode.classList.add("cbhb-select-storage");
    this._templates.retention_period.classList.add("cbhb-select-period");

    const prevType = this.typeFilter;
    clearEl(
      this.typeFilterSelect,
      el("option", { value: "", selected: !prevType, text: "全部表类型" }),
      ...(vocab.table_type || []).map((v) =>
        el("option", { value: v, selected: v === prevType, text: v })
      )
    );
    const allOpt = this.statusSelect.querySelector('option[value="ALL"]');
    if (allOpt) {
      allOpt.textContent = `全部表 (${(ws?.tables || []).length})`;
    }
  }

  _buildRowEntry(t, selectedSet) {
    const cfg = t.config || {};
    const checked = selectedSet.has(t.table_name);
    const isDirty = this.dirtyTables.has(t.table_name);

    const chk = el("input", {
      type: "checkbox",
      className: "cbhb-row-chk",
      checked,
      "data-table": t.table_name,
    });

    const selects = {};
    for (const f of INLINE_FIELDS) {
      const sel = this._templates[f].cloneNode(true);
      sel.dataset.table = t.table_name;
      sel.dataset.field = f;
      setSelectValue(sel, cfg[f] || "", f === "storage_mode" ? (v) => fmtStorageMode(v, this._storageModeDefs) : null);
      selects[f] = sel;
    }

    const pkBadge =
      t.pk_source === "PHYSICAL"
        ? badge(`物理PK(${(t.effective_pk || []).length})`, "ok")
        : t.pk_source === "LOGICAL"
        ? badge(`逻辑PK(${(t.effective_pk || []).length})`, "info")
        : badge("无PK", "warn");
    const bpkBadge =
      (t.business_pk || []).length > 0
        ? badge(`业PK(${t.business_pk.length})`, "ok")
        : badge("未设业PK", "muted");
    const bindText =
      t.bound_col_count > 0
        ? `${t.bound_col_count}列${t.module3_bound_count > 0 ? " (含跨库)" : ""}`
        : "未落标";

    const statusCell = el("td", { className: "cbhb-col-status" });
    const cnEl = el("div", {
      className: "cbhb-tbl-cn muted",
      text: cfg.table_cn_name || t.table_comment || "（无中文名）",
    });

    const tr = el(
      "tr",
      {
        className: `${checked ? "is-selected" : ""} ${isDirty ? "is-dirty" : ""}`.trim(),
        "data-table": t.table_name,
      },
      el("td", { className: "cbhb-col-chk" }, chk),
      el(
        "td",
        {},
        el("div", { className: "cbhb-tbl-name mono", text: t.table_name }),
        cnEl
      ),
      el("td", {}, selects.asset_catalog),
      el("td", {}, selects.table_type),
      el("td", {}, selects.master_replica_flag),
      el("td", {}, selects.storage_mode),
      el("td", {}, selects.retention_period),
      el("td", {}, selects.retention_policy),
      el(
        "td",
        { className: "cbhb-col-tags" },
        el("div", { className: "cbhb-tag-row" }, pkBadge, bpkBadge),
        el(
          "div",
          { className: "cbhb-tag-row muted", style: { fontSize: "11px" } },
          el("span", { text: `落标: ${bindText}` }),
          t.fk_count > 0 ? el("span", { text: ` · FK:${t.fk_count}` }) : null
        )
      ),
      statusCell,
      el(
        "td",
        { className: "cbhb-col-ops" },
        el("button", {
          type: "button",
          className: "btn btn-xs btn-ghost",
          text: "字段/主键",
          onClick: () => this.onOpenTableColumns(t.table_name),
        })
      )
    );

    const entry = { tr, chk, selects, statusCell, cnEl, data: t };
    this._refreshRowStatusDom(entry);
    return entry;
  }

  _syncRowRetentionConstraint(entry) {
    const selPeriod = entry?.selects?.retention_period;
    if (!selPeriod) return;
    const ws = this.getWorkspace();
    const defaultMode = ws?.schema_settings?.default_storage_mode || "A1";
    const effMode = String(entry.data?.config?.storage_mode || defaultMode || "A1").trim();
    const allowPerm = effMode === "A5";
    for (const opt of selPeriod.options) {
      if (opt.value === "永久") {
        opt.disabled = !allowPerm;
        opt.textContent = allowPerm ? "永久" : "永久（仅A5）";
      }
    }
  }

  _refreshRowStatusDom(entry) {
    const t = entry.data;
    const ws = this.getWorkspace();
    const defaultMode = ws?.schema_settings?.default_storage_mode || "A1";
    const missing = computeMissingFields(t.config || {});
    const conflict = computeGovernanceViolation(t.config || {}, defaultMode);
    t.missing_gov_fields = missing;
    t.governance_issues = conflict ? [conflict] : [];
    t.is_gov_complete = missing.length === 0 && !conflict;

    this._syncRowRetentionConstraint(entry);

    const tipParts = [];
    if (missing.length) tipParts.push(`缺项：${missing.map((f) => GOV_FIELD_LABELS[f] || f).join("、")}`);
    if (conflict) tipParts.push(`规则冲突：${conflict}`);
    const tip = tipParts.length ? tipParts.join("；") : "核心治理属性完整";

    let statusBadge;
    if (t.is_gov_complete) {
      statusBadge = badge("完整", "ok");
    } else if (conflict && !missing.length) {
      statusBadge = badge("仅A5可用永久", "warn");
    } else if (conflict) {
      statusBadge = badge(`缺${missing.length}项·冲突`, "warn");
    } else {
      statusBadge = badge(`缺${missing.length}项`, "warn");
    }

    clearEl(
      entry.statusCell,
      el("span", { title: tip }, statusBadge)
    );
    entry.tr.classList.toggle("is-dirty", this.dirtyTables.has(t.table_name));
  }

  _rebuildTableRows(ws, { preserveScrollTop = 0 } = {}) {
    if (this._rafId) {
      cancelAnimationFrame(this._rafId);
      this._rafId = 0;
    }
    const seq = ++this._renderSeq;
    clearEl(this.tbodyEl);
    this._rowMap.clear();

    if (!ws) {
      this._renderEmptyWorkspace();
      return;
    }

    this._rebuildTemplates(ws);
    const tables = ws.tables || [];
    const selectedSet = this.getSelectedTables();

    if (!tables.length) {
      this.tableWrapEl.style.display = "none";
      this.emptyHintEl.textContent = "当前 Schema 暂无库表，请点击上方「刷新元数据」。";
      this.emptyHintEl.style.display = "block";
      this.countHintEl.textContent = "0 张";
      return;
    }

    this.tableWrapEl.style.display = "";
    this.emptyHintEl.style.display = "none";

    const appendChunk = (start, limit) => {
      const frag = document.createDocumentFragment();
      const end = Math.min(tables.length, start + limit);
      for (let i = start; i < end; i++) {
        const t = tables[i];
        const entry = this._buildRowEntry(t, selectedSet);
        entry.tr.hidden = !this._matchesFilter(t);
        this._rowMap.set(t.table_name, entry);
        frag.appendChild(entry.tr);
      }
      this.tbodyEl.appendChild(frag);
      return end;
    };

    let cursor = appendChunk(0, FIRST_CHUNK_ROWS);
    this._applyFiltersDom();
    if (preserveScrollTop > 0) {
      this.tableWrapEl.scrollTop = preserveScrollTop;
    }

    const pump = () => {
      if (seq !== this._renderSeq) return;
      if (cursor >= tables.length) {
        this._rafId = 0;
        this._applyFiltersDom();
        if (preserveScrollTop > 0 && this.tableWrapEl.scrollTop !== preserveScrollTop) {
          this.tableWrapEl.scrollTop = preserveScrollTop;
        }
        return;
      }
      cursor = appendChunk(cursor, FRAME_CHUNK_ROWS);
      this._applyFiltersDom();
      this._rafId = requestAnimationFrame(pump);
    };

    if (cursor < tables.length) {
      this._rafId = requestAnimationFrame(pump);
    }
  }

  _matchesFilter(t) {
    const kw = this.keyword.trim().toLowerCase();
    if (kw) {
      const hay = `${t.table_name} ${t.table_comment || ""} ${t.config?.table_cn_name || ""} ${t.config?.asset_catalog || ""}`.toLowerCase();
      if (!hay.includes(kw)) return false;
    }
    if (this.statusFilter === "INCOMPLETE" && t.is_gov_complete) return false;
    if (this.statusFilter === "COMPLETE" && !t.is_gov_complete) return false;
    if (this.statusFilter === "BOUND" && !(t.bound_col_count > 0)) return false;
    if (this.statusFilter === "UNBOUND" && t.bound_col_count > 0) return false;
    if (this.statusFilter === "NO_PK" && (t.effective_pk || []).length > 0) return false;
    if (this.typeFilter && (t.config?.table_type || "") !== this.typeFilter) return false;
    return true;
  }

  _applyFiltersDom() {
    const visible = [];
    for (const [tname, entry] of this._rowMap.entries()) {
      const show = this._matchesFilter(entry.data);
      entry.tr.hidden = !show;
      if (show) visible.push(tname);
    }
    this._visibleOrder = visible;

    const total = this._rowMap.size;
    if (total === 0) {
      this.emptyHintEl.style.display = "block";
      this.tableWrapEl.style.display = "none";
    } else if (visible.length === 0) {
      this.emptyHintEl.textContent = "没有符合当前筛选条件的库表。";
      this.emptyHintEl.style.display = "block";
      this.tableWrapEl.style.display = "none";
    } else {
      this.emptyHintEl.style.display = "none";
      this.tableWrapEl.style.display = "";
    }

    this._syncSelectionUi();
  }

  _onTbodyClick(e) {
    const chk = e.target?.closest?.("input.cbhb-row-chk");
    if (!chk) return;
    const tname = chk.dataset.table;
    if (!tname) return;

    const visIdx = this._visibleOrder.indexOf(tname);
    if (e.shiftKey && this._lastClickedVisibleIdx >= 0 && visIdx >= 0) {
      const lo = Math.min(this._lastClickedVisibleIdx, visIdx);
      const hi = Math.max(this._lastClickedVisibleIdx, visIdx);
      const next = new Set(this.getSelectedTables());
      const targetState = chk.checked;
      for (let i = lo; i <= hi; i++) {
        const name = this._visibleOrder[i];
        if (targetState) next.add(name);
        else next.delete(name);
        const ent = this._rowMap.get(name);
        if (ent) {
          ent.chk.checked = targetState;
          ent.tr.classList.toggle("is-selected", targetState);
        }
      }
      this.setSelectedTables(next);
      this._lastClickedVisibleIdx = visIdx;
      this._syncSelectionUi();
    } else if (visIdx >= 0) {
      this._lastClickedVisibleIdx = visIdx;
    }
  }

  _onTbodyChange(e) {
    const target = e.target;
    if (!target) return;

    if (target.classList?.contains("cbhb-row-chk")) {
      const tname = target.dataset.table;
      if (!tname) return;
      const next = new Set(this.getSelectedTables());
      if (target.checked) next.add(tname);
      else next.delete(tname);
      this.setSelectedTables(next);
      const ent = this._rowMap.get(tname);
      if (ent) ent.tr.classList.toggle("is-selected", target.checked);
      this._syncSelectionUi();
      return;
    }

    if (target.tagName === "SELECT" && target.dataset?.table && target.dataset?.field) {
      const tname = target.dataset.table;
      const field = target.dataset.field;
      const val = target.value;
      const tData = this._rowMap.get(tname)?.data || this._tableDataMap.get(tname);
      const ws = this.getWorkspace();
      const defaultMode = ws?.schema_settings?.default_storage_mode || "A1";

      if (field === "retention_period" && val === "永久") {
        const curMode = String(tData?.config?.storage_mode || defaultMode || "A1").trim();
        if (curMode !== "A5") {
          setSelectValue(target, tData?.config?.retention_period || "");
          Toast.warn("仅 A5（主表装载）可使用「永久」保存策略，请先将存储方式设为 A5");
          return;
        }
      }
      if (field === "storage_mode") {
        const effMode = String(val || defaultMode || "A1").trim();
        const curPeriod = String(tData?.config?.retention_period || "").replace(/\s+/g, "");
        if (effMode !== "A5" && curPeriod === "永久") {
          this._stageFieldChange(tname, "storage_mode", val);
          this._stageFieldChange(tname, "retention_period", "", { syncDomSelect: true });
          Toast.warn("仅 A5（主表装载）可使用「永久」保存策略，已清空该表存储期限，请重新选择");
          return;
        }
      }
      this._stageFieldChange(tname, field, val);
    }
  }

  _stageFieldChange(tableName, fieldKey, value, { syncDomSelect = false } = {}) {
    const entry = this._rowMap.get(tableName);
    const tData = entry?.data || this._tableDataMap.get(tableName);
    if (!tData) return;

    const cleanVal = String(value ?? "");
    tData.config = tData.config || {};
    tData.config[fieldKey] = cleanVal;

    const baseline = this._baselineMap.get(tableName) || {};
    const baseVal = String(baseline[fieldKey] ?? "");
    let dirtyFields = this.dirtyTables.get(tableName);

    if (cleanVal !== baseVal) {
      if (!dirtyFields) {
        dirtyFields = new Map();
        this.dirtyTables.set(tableName, dirtyFields);
      }
      dirtyFields.set(fieldKey, cleanVal);
    } else if (dirtyFields) {
      dirtyFields.delete(fieldKey);
      if (dirtyFields.size === 0) {
        this.dirtyTables.delete(tableName);
      }
    }

    if (entry) {
      if (syncDomSelect && entry.selects[fieldKey]) {
        setSelectValue(entry.selects[fieldKey], cleanVal);
      }
      if (fieldKey === "table_cn_name") {
        entry.cnEl.textContent = cleanVal || tData.table_comment || "（无中文名）";
      }
      this._refreshRowStatusDom(entry);
    }
    this._syncWorkspaceSummaryLocal();
    this._syncSaveUi();
    this.onSummaryChanged?.();
  }

  _syncWorkspaceSummaryLocal() {
    const ws = this.getWorkspace();
    if (!ws || !ws.summary) return;
    const defaultMode = ws.schema_settings?.default_storage_mode || "A1";
    let complete = 0;
    for (const t of ws.tables || []) {
      const missing = computeMissingFields(t.config || {});
      const conflict = computeGovernanceViolation(t.config || {}, defaultMode);
      t.missing_gov_fields = missing;
      t.governance_issues = conflict ? [conflict] : [];
      t.is_gov_complete = missing.length === 0 && !conflict;
      if (t.is_gov_complete) complete += 1;
    }
    ws.summary.gov_complete_tables = complete;
  }

  _syncSelectionUi() {
    const selectedSet = this.getSelectedTables();
    const visibleTotal = this._visibleOrder.length;
    let visibleSelected = 0;
    for (const name of this._visibleOrder) {
      if (selectedSet.has(name)) visibleSelected += 1;
    }

    this.headCheck.checked = visibleTotal > 0 && visibleSelected === visibleTotal;
    this.headCheck.indeterminate = visibleSelected > 0 && visibleSelected < visibleTotal;
    this.countHintEl.textContent = `显示 ${visibleTotal} 张 · 已勾选 ${selectedSet.size} 张`;

    if (selectedSet.size > 0) {
      this.selSummaryEl.textContent = `已勾选 ${selectedSet.size} 张表`;
      this.selectionBarEl.style.display = "flex";
    } else {
      this.selectionBarEl.style.display = "none";
    }
  }

  _syncSaveUi() {
    const dirtyCount = this.dirtyTables.size;
    if (this.saving) {
      this.saveBtn.disabled = true;
      this.saveBtn.textContent = "保存中...";
      this.discardBtn.style.display = "none";
      this.saveBadgeEl.className = "cbhb-save-hint muted";
      this.saveBadgeEl.textContent = "正在保存修改...";
      return;
    }
    if (dirtyCount > 0) {
      this.saveBtn.disabled = false;
      this.saveBtn.textContent = `保存更改 (${dirtyCount})`;
      this.discardBtn.style.display = "";
      this.saveBadgeEl.className = "badge badge-warn";
      this.saveBadgeEl.textContent = `未保存 ${dirtyCount} 张`;
    } else {
      this.saveBtn.disabled = true;
      this.saveBtn.textContent = "保存更改";
      this.discardBtn.style.display = "none";
      this.saveBadgeEl.className = "cbhb-save-hint muted";
      this.saveBadgeEl.textContent = this.lastSavedText || "每分钟自动保存";
    }
  }

  _toggleSelectAllVisible(checked) {
    const next = new Set(this.getSelectedTables());
    for (const name of this._visibleOrder) {
      if (checked) next.add(name);
      else next.delete(name);
      const ent = this._rowMap.get(name);
      if (ent) {
        ent.chk.checked = checked;
        ent.tr.classList.toggle("is-selected", checked);
      }
    }
    this.setSelectedTables(next);
    this._syncSelectionUi();
  }

  _invertVisibleSelection() {
    const next = new Set(this.getSelectedTables());
    for (const name of this._visibleOrder) {
      const checked = !next.has(name);
      if (checked) next.add(name);
      else next.delete(name);
      const ent = this._rowMap.get(name);
      if (ent) {
        ent.chk.checked = checked;
        ent.tr.classList.toggle("is-selected", checked);
      }
    }
    this.setSelectedTables(next);
    this._syncSelectionUi();
  }

  _clearAllSelection() {
    const next = new Set();
    for (const ent of this._rowMap.values()) {
      ent.chk.checked = false;
      ent.tr.classList.remove("is-selected");
    }
    this.setSelectedTables(next);
    this._syncSelectionUi();
  }

  discardDirtyChanges() {
    if (!this.dirtyTables.size || this.saving) return;
    for (const [tname, fieldMap] of this.dirtyTables.entries()) {
      const base = this._baselineMap.get(tname) || {};
      const tData = this._tableDataMap.get(tname);
      const entry = this._rowMap.get(tname);
      for (const f of fieldMap.keys()) {
        const orig = String(base[f] ?? "");
        if (tData?.config) tData.config[f] = orig;
        if (entry?.selects?.[f]) setSelectValue(entry.selects[f], orig);
      }
      if (entry) {
        this._refreshRowStatusDom(entry);
      }
    }
    this.dirtyTables.clear();
    this._syncWorkspaceSummaryLocal();
    this._syncSaveUi();
    this.onSummaryChanged?.();
    Toast.info("已放弃未保存的修改");
  }

  async saveDirtyChanges({ silent = false, isAuto = false } = {}) {
    if (this._savePromise) {
      return this._savePromise;
    }
    const ws = this.getWorkspace();
    if (!ws || this.dirtyTables.size === 0) return { ok: true, saved_count: 0 };

    const snapshot = [];
    for (const [tname, fieldMap] of this.dirtyTables.entries()) {
      const updates = {};
      for (const [k, v] of fieldMap.entries()) {
        updates[k] = v;
      }
      if (Object.keys(updates).length > 0) {
        snapshot.push({ table_name: tname, updates });
      }
    }
    if (!snapshot.length) return { ok: true, saved_count: 0 };

    this.saving = true;
    this._syncSaveUi();

    this._savePromise = (async () => {
      try {
        const res = await cbhbApi.bulkSaveTables({
          connection_id: ws.connection_id,
          schema_name: ws.schema_name,
          items: snapshot,
        });

        // 竞态安全：仅清理在请求期间未被用户再次修改的字段
        for (const item of snapshot) {
          const base = this._baselineMap.get(item.table_name) || {};
          const curDirty = this.dirtyTables.get(item.table_name);
          for (const [k, submittedVal] of Object.entries(item.updates)) {
            base[k] = submittedVal;
            if (curDirty && curDirty.get(k) === submittedVal) {
              curDirty.delete(k);
            }
          }
          this._baselineMap.set(item.table_name, base);
          if (curDirty && curDirty.size === 0) {
            this.dirtyTables.delete(item.table_name);
          }
          const entry = this._rowMap.get(item.table_name);
          if (entry) this._refreshRowStatusDom(entry);
        }

        const timeLabel = res.saved_at || fmtTimeNow();
        this.lastSavedText = isAuto ? `自动保存于 ${timeLabel}` : `已保存 ${timeLabel}`;
        if (!silent) {
          Toast.success(`已保存 ${res.saved_count ?? snapshot.length} 张表的治理配置`);
        }
        this.onSummaryChanged?.();
        return res;
      } catch (err) {
        Toast.error(err.message || "保存治理配置失败，未保存修改已保留");
        return null;
      } finally {
        this.saving = false;
        this._savePromise = null;
        this._syncSaveUi();
      }
    })();

    return this._savePromise;
  }

  _openBatchAdjustModal() {
    const ws = this.getWorkspace();
    if (!ws) return;
    const selected = Array.from(this.getSelectedTables());
    if (!selected.length) {
      Toast.warn("请先勾选需要批量调整的表");
      return;
    }

    const vocab = ws.vocab || {};
    const defs = ws.storage_mode_definitions || DEFAULT_STORAGE_MODE_DEFS;
    let mode = "overwrite"; // overwrite | fill_empty
    let clearReplicaOnMaster = true;
    let syncA5OnPermanent = true;
    const draft = {
      asset_catalog: "",
      table_type: "",
      master_replica_flag: "",
      replica_source_system: "",
      replica_source_table: "",
      storage_mode: "",
      retention_period: "",
      cleanup_method: "",
      retention_policy: "",
      is_trade_log: "",
      model_designer: "",
    };

    const body = el("div", { className: "cbhb-modal-body" });
    const countLabel = el("span", { className: "muted", style: { fontSize: "12px" } });
    const applyBtn = el("button", {
      type: "button",
      className: "mac-btn mac-btn-primary",
      disabled: true,
      text: `应用到已选 ${selected.length} 张表`,
    });

    const getEffectiveDraft = () => {
      const out = {};
      for (const [k, v] of Object.entries(draft)) {
        const s = String(v ?? "");
        if (!s) continue;
        out[k] = s === CLEAR_SENTINEL ? "" : s;
      }
      if (draft.master_replica_flag === "主本" && clearReplicaOnMaster) {
        if (!("replica_source_system" in out)) out.replica_source_system = "";
        if (!("replica_source_table" in out)) out.replica_source_table = "";
      }
      if (draft.retention_period === "永久" && syncA5OnPermanent) {
        out.storage_mode = "A5";
      }
      return out;
    };

    const syncFooter = () => {
      const cnt = Object.keys(getEffectiveDraft()).length;
      applyBtn.disabled = cnt === 0;
      countLabel.textContent =
        cnt > 0
          ? `已设置 ${cnt} 项属性 → 将应用于 ${selected.length} 张表（应用后点击保存或等待自动保存）`
          : "请至少调整 1 项治理属性（未改动的项将保持原值）";
    };

    const selectRefs = {};
    const syncBatchRetentionSelect = () => {
      const rpSel = selectRefs.retention_period;
      if (!rpSel) return;
      const sm = draft.storage_mode;
      const nonA5Selected = Boolean(sm && sm !== CLEAR_SENTINEL && sm !== "A5");
      for (const opt of rpSel.options) {
        if (opt.value === "永久") {
          opt.disabled = nonA5Selected;
          opt.textContent = nonA5Selected ? "永久（仅A5）" : "永久";
        }
      }
      if (nonA5Selected && draft.retention_period === "永久") {
        draft.retention_period = "";
        rpSel.value = "";
      }
    };

    const mkSelectField = (key, label, options, labelFn = null) => {
      const sel = el(
        "select",
        {
          className: "mac-input mac-input-sm",
          onChange: (e) => {
            draft[key] = e.target.value;
            if (key === "master_replica_flag") {
              replicaTipRow.style.display = draft.master_replica_flag === "主本" ? "flex" : "none";
            }
            if (key === "retention_period") {
              permA5TipRow.style.display = draft.retention_period === "永久" ? "flex" : "none";
            }
            if (key === "storage_mode") {
              syncBatchRetentionSelect();
            }
            syncFooter();
          },
        },
        el("option", { value: "", selected: true, text: "（保持不变）" }),
        ...(options || []).map((v) => el("option", { value: v, text: labelFn ? labelFn(v) : v })),
        el("option", { value: CLEAR_SENTINEL, text: "（清空该项）" })
      );
      selectRefs[key] = sel;
      return el(
        "label",
        { className: "cbhb-form-field" },
        el("span", { className: "cbhb-form-label", text: label }),
        sel
      );
    };

    const mkInputField = (key, label, placeholder) => {
      const inp = el("input", {
        className: "mac-input mac-input-sm",
        placeholder,
        value: "",
        onInput: (e) => {
          draft[key] = e.target.value.trim();
          syncFooter();
        },
      });
      return el(
        "label",
        { className: "cbhb-form-field" },
        el("span", { className: "cbhb-form-label", text: label }),
        inp
      );
    };

    const replicaTipRow = el(
      "label",
      { className: "cbhb-check-line", style: { display: "none" } },
      el("input", {
        type: "checkbox",
        checked: clearReplicaOnMaster,
        onChange: (e) => {
          clearReplicaOnMaster = e.target.checked;
          syncFooter();
        },
      }),
      el("span", { text: "设为「主本」时同步清空副本来源系统与来源表" })
    );

    const permA5TipRow = el(
      "label",
      { className: "cbhb-check-line", style: { display: "none" } },
      el("input", {
        type: "checkbox",
        checked: syncA5OnPermanent,
        onChange: (e) => {
          syncA5OnPermanent = e.target.checked;
          syncFooter();
        },
      }),
      el("span", { text: "设为「永久」时同步将数据存储方式设为 A5（主表装载）" })
    );

    const modeCards = el(
      "div",
      { className: "cbhb-mode-cards" },
      [
        ["overwrite", "覆盖已有值", "将所选属性统一覆盖到已勾选表（支持清空）"],
        ["fill_empty", "仅补齐空缺项", "仅填充当前尚未填写的空字段，保护已有值"],
      ].map(([val, title, desc]) => {
        const btn = el(
          "button",
          {
            type: "button",
            className: `cbhb-mode-card ${mode === val ? "is-selected" : ""}`.trim(),
            onClick: () => {
              mode = val;
              for (const child of modeCards.children) {
                child.classList.toggle("is-selected", child.dataset.mode === val);
              }
            },
          },
          el("div", { className: "cbhb-mode-card-title", text: title }),
          el("div", { className: "cbhb-mode-card-desc", text: desc })
        );
        btn.dataset.mode = val;
        return btn;
      })
    );

    body.appendChild(modeCards);
    body.appendChild(
      el(
        "div",
        { className: "cbhb-form-grid" },
        mkSelectField("asset_catalog", "资产目录", vocab.asset_catalog || []),
        mkSelectField("table_type", "表类型", vocab.table_type || []),
        mkSelectField("master_replica_flag", "主副本标识", vocab.master_replica_flag || []),
        mkSelectField("replica_source_system", "副本来源系统", vocab.replica_source_system || []),
        mkInputField("replica_source_table", "副本来源表", "保持不变（输入表名）"),
        mkSelectField("storage_mode", "数据存储方式", vocab.storage_mode || [], (v) => fmtStorageMode(v, defs)),
        mkSelectField("retention_period", "数据存储期限", vocab.retention_period || []),
        mkSelectField("cleanup_method", "数据清理方式", vocab.cleanup_method || []),
        mkSelectField("retention_policy", "数据保留策略", vocab.retention_policy || []),
        mkSelectField("is_trade_log", "是否交易日志表", vocab.is_trade_log || []),
        mkInputField("model_designer", "模型设计师", "保持不变（输入姓名）")
      )
    );
    body.appendChild(replicaTipRow);
    body.appendChild(permA5TipRow);
    body.appendChild(countLabel);

    applyBtn.addEventListener("click", () => {
      const updates = getEffectiveDraft();
      const keys = Object.keys(updates);
      if (!keys.length) return;

      const defaultMode = ws.schema_settings?.default_storage_mode || "A1";
      // 先预检是否存在会触发「非 A5 不可设永久」的冲突
      for (const tname of selected) {
        const tData = this._tableDataMap.get(tname);
        if (!tData) continue;
        const curCfg = tData.config || {};
        const nextMode =
          "storage_mode" in updates && !(mode === "fill_empty" && String(curCfg.storage_mode || "").trim())
            ? updates.storage_mode || defaultMode
            : curCfg.storage_mode || defaultMode;
        const nextPeriod =
          "retention_period" in updates && !(mode === "fill_empty" && String(curCfg.retention_period || "").trim())
            ? updates.retention_period
            : curCfg.retention_period || "";
        const nextPolicy =
          "retention_policy" in updates && !(mode === "fill_empty" && String(curCfg.retention_policy || "").trim())
            ? updates.retention_policy
            : curCfg.retention_policy || "";
        const willClearPeriod =
          "storage_mode" in updates &&
          nextMode !== "A5" &&
          !("retention_period" in updates) &&
          String(curCfg.retention_period || "").replace(/\s+/g, "") === "永久";
        if (!willClearPeriod && (nextPeriod === "永久" || String(nextPolicy).includes("永久")) && nextMode !== "A5") {
          Toast.error(`表 ${tname} 存储方式为 ${fmtStorageMode(nextMode, defs) || nextMode}，仅 A5（主表装载）可使用「永久」`);
          return;
        }
      }

      let appliedCells = 0;
      let clearedPermCount = 0;
      for (const tname of selected) {
        const tData = this._tableDataMap.get(tname);
        if (!tData) continue;
        tData.config = tData.config || {};
        for (const [k, nextVal] of Object.entries(updates)) {
          const curVal = String(tData.config[k] ?? "").trim();
          if (mode === "fill_empty" && curVal) continue;
          if (curVal !== nextVal || (nextVal === "" && curVal !== "")) {
            this._stageFieldChange(tname, k, nextVal, { syncDomSelect: true });
            appliedCells += 1;
          }
        }
        const effModeAfter = String(tData.config.storage_mode || defaultMode || "A1").trim();
        if (
          "storage_mode" in updates &&
          effModeAfter !== "A5" &&
          !("retention_period" in updates) &&
          String(tData.config.retention_period || "").replace(/\s+/g, "") === "永久"
        ) {
          this._stageFieldChange(tname, "retention_period", "", { syncDomSelect: true });
          clearedPermCount += 1;
          appliedCells += 1;
        }
      }
      Modal.close("applied");
      if (clearedPermCount > 0) {
        Toast.warn(`已批量调整 ${selected.length} 张表，并自动清空 ${clearedPermCount} 张非 A5 表的「永久」存储期限`);
      } else {
        Toast.success(
          appliedCells > 0
            ? `已批量调整 ${selected.length} 张表（请点击「保存更改」或等待自动保存）`
            : "所选表的目标属性均无需变更"
        );
      }
    });

    syncFooter();
    Modal.open({
      title: `批量调整治理属性（已勾选 ${selected.length} 张表）`,
      width: "min(780px, 94vw)",
      body,
      footer: [
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-ghost",
          text: "取消",
          onClick: () => Modal.close("cancel"),
        }),
        applyBtn,
      ],
    });
  }
}
