/**
 * Data.O.G 桌面级在线数据编辑网格组件 (DataEditorGrid)
 *
 * 特性：
 * - 顶部快速 WHERE / ORDER BY 筛选栏 + 服务端分页翻页条（表浏览模式）；
 * - 跨库/分布式四级智能行定位徽章（点击可手动指定虚拟唯一键）+ 只读防误触锁开关；
 * - DBeaver 风格双击原地编辑（清晰区分 NULL / 空串 / DEFAULT，支持 Tab/Shift+Tab/Enter/Esc/⌘S）；
 * - 修改单元格琥珀底色 + 角标 + 旧→新悬停对比、新增行翠绿状态条、待删行珊瑚红删除线、冲突行红框高亮；
 * - 底部毛玻璃悬浮变更暂存条（预览 SQL / 全部撤销 / 立即提交保存）。
 */

import { badge, clearEl, el, svgIcon } from "../../core/dom.js";
import { Toast } from "../../ui/toast.js";

function _valuesEqual(a, b) {
  if (a === b) return true;
  if (a === null || a === undefined || b === null || b === undefined) {
    return (a === null || a === undefined) && (b === null || b === undefined);
  }
  return String(a) === String(b) && typeof a === typeof b;
}

function _formatPreviewVal(v) {
  if (v === null || v === undefined) return "NULL";
  if (v === "") return "(空串)";
  const s = String(v);
  return s.length > 60 ? `${s.slice(0, 60)}…` : s;
}

function _locatorMeta(editContext) {
  if (!editContext || !editContext.editable) {
    return {
      cls: "is-readonly",
      icon: "lock",
      label: editContext?.readonly_reason || "只读结果集",
    };
  }
  const tier = String(editContext.locator_tier || "ALL_COLUMNS").toUpperCase();
  const cols = (editContext.locator_columns || []).join(", ");
  if (tier === "PRIMARY_KEY") {
    return { cls: "is-pk", icon: "key", label: `主键 PK: ${cols}` };
  }
  if (tier === "UNIQUE_KEY") {
    return { cls: "is-uk", icon: "key", label: `唯一键 UK: ${cols}` };
  }
  if (tier === "PHYSICAL_ROWID") {
    return {
      cls: "is-rowid",
      icon: "layers",
      label: editContext.locator_label || `物理行号: ${cols}`,
    };
  }
  if (tier === "CUSTOM_KEY") {
    return { cls: "is-custom", icon: "key", label: `虚拟唯一键: ${cols}` };
  }
  return {
    cls: "is-allcols",
    icon: "shield",
    label: editContext.locator_label || "全字段原值匹配",
  };
}

export class DataEditorGrid {
  /**
   * @param {{
   *   onApplyFilter?: (params: { whereClause: string, orderBy: string, page: number }) => void,
   *   onChangePage?: (nextPage: number) => void,
   *   onOpenVirtualKey?: () => void,
   *   onPreviewSql?: () => void,
   *   onCommit?: () => void,
   *   onDirtyChange?: (summary: { insertCount: number, updateRowCount: number, updateCellCount: number, deleteCount: number, totalOps: number }) => void,
   * }} callbacks
   */
  constructor(callbacks = {}) {
    this.callbacks = callbacks;
    this.result = null;
    this.editContext = null;

    // 交互与草稿状态
    this.readOnlyLock = false;
    this.whereInputValue = "";
    this.orderInputValue = "";
    this.modifiedCells = new Map(); // Map<rowIdx, Map<colIdx, { oldVal, newVal }>>
    this.deletedRows = new Set(); // Set<rowIdx>
    this.insertedRows = []; // Array<{ tempId, values: any[], explicitNullCols: Set<string> }>
    this._insSeq = 0;

    this.selectedRowRef = ""; // "orig:<idx>" | "ins:<tempId>"
    this.failedRowRef = "";
    this.editingCell = null; // { rowRef: string, colIdx: number }

    this.root = el("div", { className: "de-grid-shell" });
    this._onKeyDown = (e) => {
      if ((e.metaKey || e.ctrlKey) && String(e.key || "").toLowerCase() === "s") {
        if (this.hasPendingChanges()) {
          e.preventDefault();
          this.commitActiveInlineEditor();
          this.callbacks.onCommit?.();
        }
      }
    };
    this.root.addEventListener("keydown", this._onKeyDown);
  }

  destroy() {
    this.root.removeEventListener("keydown", this._onKeyDown);
    clearEl(this.root);
  }

  setData(result, editContext) {
    this.result = result || null;
    this.editContext = editContext || null;
    this.modifiedCells.clear();
    this.deletedRows.clear();
    this.insertedRows = [];
    this.selectedRowRef = "";
    this.failedRowRef = "";
    this.editingCell = null;

    const pag = editContext?.pagination;
    if (pag && pag.mode === "table_browse") {
      this.whereInputValue = String(pag.where_clause || "");
      this.orderInputValue = String(pag.order_by || "");
    } else {
      this.whereInputValue = "";
      this.orderInputValue = "";
    }
    this._notifyDirty();
    this.render();
  }

  setFailedRow(rowRef) {
    this.failedRowRef = String(rowRef || "");
    this.render();
  }

  isEditableNow() {
    return Boolean(this.editContext?.editable && !this.readOnlyLock);
  }

  getPendingSummary() {
    let updateCellCount = 0;
    let updateRowCount = 0;
    for (const [rowIdx, colMap] of this.modifiedCells.entries()) {
      if (this.deletedRows.has(rowIdx)) continue;
      if (colMap.size > 0) {
        updateRowCount += 1;
        updateCellCount += colMap.size;
      }
    }
    const insertCount = this.insertedRows.length;
    const deleteCount = this.deletedRows.size;
    return {
      insertCount,
      updateRowCount,
      updateCellCount,
      deleteCount,
      totalOps: insertCount + updateRowCount + deleteCount,
      hasInsertOrDelete: insertCount > 0 || deleteCount > 0,
    };
  }

  hasPendingChanges() {
    return this.getPendingSummary().totalOps > 0;
  }

  _notifyDirty() {
    this.callbacks.onDirtyChange?.(this.getPendingSummary());
  }

  _getColMeta(colIdx) {
    const list = this.editContext?.column_meta || [];
    return list[colIdx] || null;
  }

  _getColName(colIdx) {
    const c = (this.result?.columns || [])[colIdx];
    return typeof c === "string" ? c : c?.name || `col_${colIdx}`;
  }

  _getOrigCellVal(rowIdx, colIdx) {
    const row = (this.result?.rows || [])[rowIdx];
    return Array.isArray(row) ? row[colIdx] : row?.[this._getColName(colIdx)];
  }

  _getCurrentOrigCellVal(rowIdx, colIdx) {
    const mod = this.modifiedCells.get(rowIdx)?.get(colIdx);
    return mod ? mod.newVal : this._getOrigCellVal(rowIdx, colIdx);
  }

  _setOrigCellValue(rowIdx, colIdx, nextVal) {
    const oldVal = this._getOrigCellVal(rowIdx, colIdx);
    // 比较时若原值是数字而用户输入了相同数字的字符串，视作未改动避免误标脏
    const sameNumeric =
      typeof oldVal === "number" &&
      typeof nextVal === "string" &&
      nextVal.trim() !== "" &&
      Number(nextVal) === oldVal;
    const unchanged = _valuesEqual(oldVal, nextVal) || sameNumeric;

    let colMap = this.modifiedCells.get(rowIdx);
    if (unchanged) {
      if (colMap) {
        colMap.delete(colIdx);
        if (colMap.size === 0) this.modifiedCells.delete(rowIdx);
      }
    } else {
      if (!colMap) {
        colMap = new Map();
        this.modifiedCells.set(rowIdx, colMap);
      }
      colMap.set(colIdx, { oldVal, newVal: nextVal });
    }
    this.failedRowRef = "";
    this._notifyDirty();
  }

  _setInsertedCellValue(tempId, colIdx, nextVal, { explicitNull = false } = {}) {
    const item = this.insertedRows.find((r) => r.tempId === tempId);
    if (!item) return;
    item.values[colIdx] = nextVal;
    const cm = this._getColMeta(colIdx);
    const srcCol = cm?.source_column || this._getColName(colIdx);
    if (explicitNull) {
      item.explicitNullCols.add(srcCol);
    } else {
      item.explicitNullCols.delete(srcCol);
    }
    this.failedRowRef = "";
    this._notifyDirty();
  }

  addNewRow(cloneFromRef = "") {
    if (!this.isEditableNow()) {
      Toast.warn(this.readOnlyLock ? "请先解锁「只读保护锁」再新增行" : "当前查询结果不支持新增行");
      return;
    }
    this.commitActiveInlineEditor();
    const cols = this.result?.columns || [];
    const values = cols.map(() => null);
    const explicitNullCols = new Set();

    if (cloneFromRef.startsWith("orig:")) {
      const rIdx = Number(cloneFromRef.slice(5));
      if (Number.isInteger(rIdx) && rIdx >= 0 && rIdx < (this.result?.rows || []).length) {
        cols.forEach((_c, cIdx) => {
          const cm = this._getColMeta(cIdx);
          // 复制行时自动清空自增列与不可插入列，避免主键碰撞
          if (cm?.is_auto_increment || cm?.editable_insert === false) {
            values[cIdx] = null;
          } else {
            values[cIdx] = this._getCurrentOrigCellVal(rIdx, cIdx);
          }
        });
      }
    } else if (cloneFromRef.startsWith("ins:")) {
      const src = this.insertedRows.find((r) => r.tempId === cloneFromRef.slice(4));
      if (src) {
        cols.forEach((_c, cIdx) => {
          const cm = this._getColMeta(cIdx);
          values[cIdx] = cm?.is_auto_increment || cm?.editable_insert === false ? null : src.values[cIdx];
        });
      }
    }

    const tempId = `ins_${++this._insSeq}`;
    this.insertedRows.unshift({ tempId, values, explicitNullCols });
    this.selectedRowRef = `ins:${tempId}`;
    this.failedRowRef = "";

    // 自动聚焦第一个可编辑非自增列
    const firstEditCol = cols.findIndex((_c, cIdx) => {
      const cm = this._getColMeta(cIdx);
      return cm ? cm.editable_insert && !cm.is_auto_increment : true;
    });
    if (firstEditCol >= 0) {
      this.editingCell = { rowRef: `ins:${tempId}`, colIdx: firstEditCol };
    }
    this._notifyDirty();
    this.render();
  }

  toggleDeleteSelectedRow() {
    if (!this.isEditableNow()) {
      Toast.warn(this.readOnlyLock ? "请先解锁「只读保护锁」" : "当前结果不支持删除行");
      return;
    }
    if (!this.selectedRowRef) {
      Toast.warn("请先单击选中要删除的行");
      return;
    }
    this.commitActiveInlineEditor();
    if (this.selectedRowRef.startsWith("ins:")) {
      const tid = this.selectedRowRef.slice(4);
      this.insertedRows = this.insertedRows.filter((r) => r.tempId !== tid);
      this.selectedRowRef = "";
    } else if (this.selectedRowRef.startsWith("orig:")) {
      const rIdx = Number(this.selectedRowRef.slice(5));
      if (this.deletedRows.has(rIdx)) {
        this.deletedRows.delete(rIdx);
      } else {
        this.deletedRows.add(rIdx);
      }
    }
    this.failedRowRef = "";
    this._notifyDirty();
    this.render();
  }

  revertSelectedRow() {
    if (!this.selectedRowRef) return;
    this.commitActiveInlineEditor();
    if (this.selectedRowRef.startsWith("ins:")) {
      const tid = this.selectedRowRef.slice(4);
      this.insertedRows = this.insertedRows.filter((r) => r.tempId !== tid);
      this.selectedRowRef = "";
    } else if (this.selectedRowRef.startsWith("orig:")) {
      const rIdx = Number(this.selectedRowRef.slice(5));
      this.modifiedCells.delete(rIdx);
      this.deletedRows.delete(rIdx);
    }
    this.failedRowRef = "";
    this._notifyDirty();
    this.render();
  }

  discardAllChanges() {
    this.editingCell = null;
    this.modifiedCells.clear();
    this.deletedRows.clear();
    this.insertedRows = [];
    this.failedRowRef = "";
    this._notifyDirty();
    this.render();
  }

  /**
   * 将当前所有暂存的修改/新增/删除组装为提交给后端的 operations 数组
   */
  buildOperationsPayload() {
    this.commitActiveInlineEditor();
    const cols = this.result?.columns || [];
    const rows = this.result?.rows || [];
    const tokens = this.editContext?.row_tokens || [];
    const operations = [];

    // 1. UPDATE 操作（跳过已同时标记删除的行）
    for (const [rowIdx, colMap] of this.modifiedCells.entries()) {
      if (this.deletedRows.has(rowIdx) || colMap.size === 0) continue;
      const beforeRow = {};
      const afterRow = {};
      cols.forEach((_c, cIdx) => {
        const cm = this._getColMeta(cIdx);
        const srcCol = cm?.source_column;
        if (!srcCol) return;
        const origV = this._getOrigCellVal(rowIdx, cIdx);
        beforeRow[srcCol] = origV;
        afterRow[srcCol] = colMap.has(cIdx) ? colMap.get(cIdx).newVal : origV;
      });
      const changes = {};
      for (const [cIdx, diff] of colMap.entries()) {
        const cm = this._getColMeta(cIdx);
        if (cm?.source_column) {
          changes[cm.source_column] = diff.newVal;
        }
      }
      if (Object.keys(changes).length > 0) {
        operations.push({
          op_type: "UPDATE",
          row_ref: `orig:${rowIdx}`,
          before_row: beforeRow,
          after_row: afterRow,
          changes,
          row_token: tokens[rowIdx] || {},
        });
      }
    }

    // 2. DELETE 操作
    const sortedDeletes = [...this.deletedRows].sort((a, b) => a - b);
    for (const rowIdx of sortedDeletes) {
      if (rowIdx < 0 || rowIdx >= rows.length) continue;
      const beforeRow = {};
      cols.forEach((_c, cIdx) => {
        const cm = this._getColMeta(cIdx);
        if (cm?.source_column) {
          beforeRow[cm.source_column] = this._getOrigCellVal(rowIdx, cIdx);
        }
      });
      operations.push({
        op_type: "DELETE",
        row_ref: `orig:${rowIdx}`,
        before_row: beforeRow,
        after_row: {},
        changes: {},
        row_token: tokens[rowIdx] || {},
      });
    }

    // 3. INSERT 操作（按用户添加顺序，顶部新行逆序使先加的先插）
    const orderedInserts = [...this.insertedRows].reverse();
    for (const ins of orderedInserts) {
      const afterRow = {};
      cols.forEach((_c, cIdx) => {
        const cm = this._getColMeta(cIdx);
        if (cm?.source_column && cm.editable_insert !== false) {
          afterRow[cm.source_column] = ins.values[cIdx];
        }
      });
      operations.push({
        op_type: "INSERT",
        row_ref: `ins:${ins.tempId}`,
        before_row: {},
        after_row: afterRow,
        changes: {},
        row_token: {},
        explicit_null_columns: [...ins.explicitNullCols],
      });
    }

    return {
      connection_id: this.editContext?.connection_id || this.result?.connection_id || "",
      schema_name: this.editContext?.schema_name || "",
      table_name: this.editContext?.table_name || "",
      locator_tier: this.editContext?.locator_tier || "ALL_COLUMNS",
      locator_columns: this.editContext?.locator_columns || [],
      operations,
    };
  }

  commitActiveInlineEditor() {
    if (typeof this._activeCommitFn === "function") {
      const fn = this._activeCommitFn;
      this._activeCommitFn = null;
      fn();
    }
  }

  _startEditingCell(rowRef, colIdx) {
    if (!this.editContext?.editable) {
      Toast.warn(this.editContext?.readonly_reason || "当前结果集为只读模式，不可编辑");
      return;
    }
    if (this.readOnlyLock) {
      Toast.warn("当前已开启「只读保护锁」，点击工具栏解锁图标后即可双击编辑");
      return;
    }
    const isInserted = rowRef.startsWith("ins:");
    if (!isInserted) {
      const rIdx = Number(rowRef.slice(5));
      if (this.deletedRows.has(rIdx)) {
        Toast.warn("该行已标记待删除，请先取消删除标记再编辑");
        return;
      }
    }
    const cm = this._getColMeta(colIdx);
    if (cm) {
      if (isInserted && cm.editable_insert === false) {
        Toast.warn(cm.readonly_reason || "该列不支持编辑");
        return;
      }
      if (!isInserted && cm.editable_update === false) {
        Toast.warn(cm.readonly_reason || "该列不可直接修改");
        return;
      }
    }
    this.commitActiveInlineEditor();
    this.selectedRowRef = rowRef;
    this.editingCell = { rowRef, colIdx };
    this.render();
  }

  _moveEditorByTab(rowRef, colIdx, delta) {
    const cols = this.result?.columns || [];
    const isInserted = rowRef.startsWith("ins:");
    let next = colIdx + delta;
    while (next >= 0 && next < cols.length) {
      const cm = this._getColMeta(next);
      const canEdit = cm ? (isInserted ? cm.editable_insert !== false : cm.editable_update !== false) : true;
      if (canEdit) {
        this.editingCell = { rowRef, colIdx: next };
        this.render();
        return;
      }
      next += delta;
    }
    this.editingCell = null;
    this.render();
  }

  _renderInlineCellEditor(rowRef, colIdx, currentVal, isInserted) {
    const isMultiline = typeof currentVal === "string" && (currentVal.includes("\n") || currentVal.length > 80);
    let draftStr = currentVal === null || currentVal === undefined ? "" : String(currentVal);
    let isNullChoice = currentVal === null || currentVal === undefined;
    let committed = false;

    const finalize = (mode = "save") => {
      if (committed) return;
      committed = true;
      this._activeCommitFn = null;
      if (mode === "cancel") {
        this.editingCell = null;
        this.render();
        return;
      }
      const nextVal = isNullChoice ? null : draftStr;
      if (isInserted) {
        this._setInsertedCellValue(rowRef.slice(4), colIdx, nextVal, {
          explicitNull: isNullChoice,
        });
      } else {
        this._setOrigCellValue(Number(rowRef.slice(5)), colIdx, nextVal);
      }
    };
    this._activeCommitFn = () => finalize("save");

    const inputEl = el(isMultiline ? "textarea" : "input", {
      className: "de-cell-input mono",
      type: isMultiline ? undefined : "text",
      rows: isMultiline ? "3" : undefined,
      value: draftStr,
      placeholder: isNullChoice ? "NULL" : "",
      onInput: (e) => {
        draftStr = e.target.value;
        isNullChoice = false;
      },
      onKeydown: (e) => {
        if (e.key === "Escape") {
          e.preventDefault();
          e.stopPropagation();
          finalize("cancel");
        } else if (e.key === "Tab") {
          e.preventDefault();
          e.stopPropagation();
          finalize("save");
          this._moveEditorByTab(rowRef, colIdx, e.shiftKey ? -1 : 1);
        } else if (e.key === "Enter" && (!isMultiline || e.metaKey || e.ctrlKey)) {
          e.preventDefault();
          e.stopPropagation();
          finalize("save");
          this.editingCell = null;
          this.render();
        }
      },
      onBlur: (e) => {
        // 若焦点移动到本编辑器的 NULL / 还原微按钮上，不提前关闭
        const rel = e.relatedTarget;
        if (rel && rel.closest && rel.closest(".de-cell-editor")) return;
        finalize("save");
        this.editingCell = null;
        this.render();
      },
    });

    const nullBtn = el("button", {
      type: "button",
      className: `de-cell-micro-btn ${isNullChoice ? "is-active" : ""}`.trim(),
      title: "将此单元格置为 SQL NULL",
      text: "NULL",
      onMousedown: (e) => e.preventDefault(),
      onClick: (e) => {
        e.stopPropagation();
        isNullChoice = true;
        draftStr = "";
        finalize("save");
        this.editingCell = null;
        this.render();
      },
    });

    const revertBtn = !isInserted
      ? el("button", {
          type: "button",
          className: "de-cell-micro-btn",
          title: "恢复原始值",
          text: "↩",
          onMousedown: (e) => e.preventDefault(),
          onClick: (e) => {
            e.stopPropagation();
            committed = true;
            this._activeCommitFn = null;
            const rIdx = Number(rowRef.slice(5));
            const oldV = this._getOrigCellVal(rIdx, colIdx);
            this._setOrigCellValue(rIdx, colIdx, oldV);
            this.editingCell = null;
            this.render();
          },
        })
      : null;

    setTimeout(() => {
      try {
        inputEl.focus();
        if (!isMultiline && typeof inputEl.select === "function") {
          inputEl.select();
        }
      } catch (_e) {
        // 忽略 Node MockNode 环境
      }
    }, 0);

    return el(
      "div",
      {
        className: "de-cell-editor",
        onClick: (e) => e.stopPropagation(),
        onDblclick: (e) => e.stopPropagation(),
      },
      inputEl,
      el("div", { className: "de-cell-micro-actions" }, nullBtn, revertBtn)
    );
  }

  _buildFilterAndPaginationBar() {
    const pag = this.editContext?.pagination;
    if (!pag || pag.mode !== "table_browse") return null;

    const whereInput = el("input", {
      type: "text",
      className: "mac-input mac-input-sm mono de-filter-input",
      placeholder: "快速 WHERE 条件，如: status = 'ACTIVE' AND amount > 100（回车应用）",
      value: this.whereInputValue,
      onInput: (e) => {
        this.whereInputValue = e.target.value;
      },
      onKeydown: (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          this.callbacks.onApplyFilter?.({
            whereClause: this.whereInputValue.trim(),
            orderBy: this.orderInputValue.trim(),
            page: 1,
          });
        }
      },
    });

    const orderInput = el("input", {
      type: "text",
      className: "mac-input mac-input-sm mono de-order-input",
      placeholder: "ORDER BY（如 id DESC）",
      value: this.orderInputValue,
      onInput: (e) => {
        this.orderInputValue = e.target.value;
      },
      onKeydown: (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          this.callbacks.onApplyFilter?.({
            whereClause: this.whereInputValue.trim(),
            orderBy: this.orderInputValue.trim(),
            page: 1,
          });
        }
      },
    });

    const hasActiveFilter = Boolean(pag.where_clause || pag.order_by);
    const pageNum = Number(pag.page || 1);

    return el(
      "div",
      { className: "de-filter-bar" },
      el(
        "div",
        { className: "de-filter-inputs" },
        el("span", { className: "de-filter-prefix mono", text: "WHERE" }),
        whereInput,
        el("span", { className: "de-filter-prefix mono", text: "ORDER" }),
        orderInput,
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm mac-btn-primary",
          text: "筛选",
          onClick: () =>
            this.callbacks.onApplyFilter?.({
              whereClause: this.whereInputValue.trim(),
              orderBy: this.orderInputValue.trim(),
              page: 1,
            }),
        }),
        hasActiveFilter
          ? el("button", {
              type: "button",
              className: "mac-btn mac-btn-sm mac-btn-ghost",
              text: "清空",
              onClick: () => {
                this.whereInputValue = "";
                this.orderInputValue = "";
                this.callbacks.onApplyFilter?.({ whereClause: "", orderBy: "", page: 1 });
              },
            })
          : null
      ),
      el(
        "div",
        { className: "de-pager" },
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm",
          disabled: !pag.has_prev,
          text: "‹ 上一页",
          onClick: () => this.callbacks.onChangePage?.(Math.max(1, pageNum - 1)),
        }),
        el("span", { className: "de-pager-label mono", text: `第 ${pageNum} 页` }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm",
          disabled: !pag.has_more,
          text: "下一页 ›",
          onClick: () => this.callbacks.onChangePage?.(pageNum + 1),
        })
      )
    );
  }

  _buildEditorActionBar() {
    if (!this.result) return null;
    const loc = _locatorMeta(this.editContext);
    const canEdit = this.isEditableNow();
    const isTableEditable = Boolean(this.editContext?.editable);

    const locatorPill = el(
      "button",
      {
        type: "button",
        className: `de-locator-pill ${loc.cls}`,
        disabled: !isTableEditable,
        title: isTableEditable
          ? `${this.editContext?.locator_warning || loc.label}\n点击可手动指定或调整虚拟唯一键`
          : loc.label,
        onClick: () => {
          if (isTableEditable) this.callbacks.onOpenVirtualKey?.();
        },
      },
      svgIcon(loc.icon, 13),
      el("span", { text: loc.label }),
      isTableEditable ? el("span", { className: "de-locator-edit-hint", text: "调整" }) : null
    );

    const lockBtn = isTableEditable
      ? el(
          "button",
          {
            type: "button",
            className: `mac-btn mac-btn-sm ${this.readOnlyLock ? "de-lock-active" : "mac-btn-ghost"}`,
            title: this.readOnlyLock
              ? "当前处于只读防误触锁定态，点击解锁在线编辑"
              : "在线编辑已就绪（双击单元格直接改），点击开启只读保护锁",
            onClick: () => {
              this.commitActiveInlineEditor();
              this.readOnlyLock = !this.readOnlyLock;
              this.editingCell = null;
              this.render();
            },
          },
          svgIcon("lock", 13),
          this.readOnlyLock ? " 已锁只读" : " 编辑就绪"
        )
      : null;

    const selIsOrig = this.selectedRowRef.startsWith("orig:");
    const selIsIns = this.selectedRowRef.startsWith("ins:");
    const selOrigIdx = selIsOrig ? Number(this.selectedRowRef.slice(5)) : -1;
    const selIsDeleted = selIsOrig && this.deletedRows.has(selOrigIdx);
    const selHasDirty =
      selIsIns ||
      (selIsOrig && (this.deletedRows.has(selOrigIdx) || (this.modifiedCells.get(selOrigIdx)?.size || 0) > 0));

    const editBtns = isTableEditable
      ? el(
          "div",
          { className: "de-toolbar-actions" },
          el(
            "button",
            {
              type: "button",
              className: "mac-btn mac-btn-sm",
              disabled: !canEdit,
              title: "在表格顶部追加一条新记录 (INSERT)",
              onClick: () => this.addNewRow(""),
            },
            svgIcon("plus", 13),
            " 新增行"
          ),
          el(
            "button",
            {
              type: "button",
              className: "mac-btn mac-btn-sm",
              disabled: !canEdit || !this.selectedRowRef,
              title: "复制当前选中行的值创建新行（自动跳过自增主键）",
              onClick: () => this.addNewRow(this.selectedRowRef),
            },
            svgIcon("copy", 13),
            " 复制行"
          ),
          el(
            "button",
            {
              type: "button",
              className: `mac-btn mac-btn-sm ${selIsDeleted ? "" : "de-btn-soft-danger"}`,
              disabled: !canEdit || !this.selectedRowRef,
              title: selIsDeleted ? "取消选中行的删除标记" : "将当前选中行标记为待删除 (DELETE)",
              onClick: () => this.toggleDeleteSelectedRow(),
            },
            svgIcon("trash", 13),
            selIsIns ? " 移除新行" : selIsDeleted ? " 取消删除" : " 标记删除"
          ),
          selHasDirty
            ? el("button", {
                type: "button",
                className: "mac-btn mac-btn-sm mac-btn-ghost",
                text: "撤销此行",
                onClick: () => this.revertSelectedRow(),
              })
            : null
        )
      : null;

    return el(
      "div",
      { className: "de-action-bar" },
      el("div", { className: "de-action-left" }, locatorPill, lockBtn),
      editBtns
    );
  }

  _buildPendingFloatingBar() {
    const summary = this.getPendingSummary();
    if (summary.totalOps === 0) return null;

    const counters = [];
    if (summary.insertCount > 0) {
      counters.push(
        el(
          "span",
          { className: "de-pending-chip is-insert" },
          el("span", { className: "de-pending-dot" }),
          `+${summary.insertCount} 新增`
        )
      );
    }
    if (summary.updateRowCount > 0) {
      counters.push(
        el(
          "span",
          { className: "de-pending-chip is-update" },
          el("span", { className: "de-pending-dot" }),
          `~${summary.updateCellCount} 格 (${summary.updateRowCount} 行修改)`
        )
      );
    }
    if (summary.deleteCount > 0) {
      counters.push(
        el(
          "span",
          { className: "de-pending-chip is-delete" },
          el("span", { className: "de-pending-dot" }),
          `-${summary.deleteCount} 删除`
        )
      );
    }

    return el(
      "div",
      { className: "de-floating-bar", role: "region", "aria-label": "待提交数据变更" },
      el("div", { className: "de-floating-summary" }, ...counters),
      el(
        "div",
        { className: "de-floating-actions" },
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm",
          text: "预览 SQL",
          onClick: () => {
            this.commitActiveInlineEditor();
            this.callbacks.onPreviewSql?.();
          },
        }),
        el("button", {
          type: "button",
          className: "mac-btn mac-btn-sm mac-btn-ghost",
          text: "全部撤销",
          onClick: () => this.discardAllChanges(),
        }),
        el(
          "button",
          {
            type: "button",
            className: `mac-btn mac-btn-sm ${
              summary.deleteCount > 0 ? "btn-danger" : "mac-btn-primary"
            }`,
            title: summary.hasInsertOrDelete
              ? "含新增或删除，将弹出二次确认与 4 位验证码"
              : "纯修改将直接原子提交保存 (⌘S)",
            onClick: () => {
              this.commitActiveInlineEditor();
              this.callbacks.onCommit?.();
            },
          },
          summary.hasInsertOrDelete ? svgIcon("shield", 13) : svgIcon("check", 13),
          summary.hasInsertOrDelete ? " 提交确认 ⌘S" : " 保存提交 ⌘S"
        )
      )
    );
  }

  _buildTable() {
    const cols = this.result?.columns || [];
    const rows = this.result?.rows || [];
    if (!cols.length) {
      return el("div", {
        className: "grid-empty",
        text: this.result?.message || "语句执行完成，未返回结果集",
      });
    }

    const headerCells = [
      el("th", { className: "de-gutter-th", title: "行状态与序号", text: "#" }),
    ];

    cols.forEach((c, colIdx) => {
      const colName = typeof c === "string" ? c : c.name;
      const cm = this._getColMeta(colIdx);
      const badges = [];
      if (cm?.is_primary_key) badges.push(badge("PK", "info"));
      else if (cm?.is_unique_key) badges.push(badge("UK", "success"));
      if (cm?.is_distribute_key) badges.push(badge("分布键", "warn"));
      if (cm?.is_partition_key) badges.push(badge("分区", "neutral"));
      if (cm && cm.editable_update === false && !cm.is_distribute_key && this.editContext?.editable) {
        badges.push(badge("只读", "neutral"));
      }
      const thTitle = [
        colName,
        cm?.data_type ? `类型: ${cm.data_type}` : "",
        cm?.is_not_null ? "NOT NULL" : "可空",
        cm?.column_default ? `默认: ${cm.column_default}` : "",
        cm?.readonly_reason || "",
      ]
        .filter(Boolean)
        .join(" · ");

      headerCells.push(
        el(
          "th",
          { title: thTitle },
          el(
            "div",
            { className: "de-th-inner" },
            el("span", { className: "de-th-name", text: colName }),
            badges.length ? el("span", { className: "de-th-tags" }, ...badges) : null
          )
        )
      );
    });

    const tbody = el("tbody", {});

    // 1. 顶部渲染待新增的行（翠绿状态条）
    this.insertedRows.forEach((ins, insIdx) => {
      const rowRef = `ins:${ins.tempId}`;
      const isSelected = this.selectedRowRef === rowRef;
      const isFailed = this.failedRowRef === rowRef;
      const cells = [
        el(
          "td",
          { className: "de-gutter-td is-insert", title: `待新增行 #${insIdx + 1}` },
          el("span", { className: "de-row-mark mono", text: "+" })
        ),
      ];

      cols.forEach((_c, colIdx) => {
        const cm = this._getColMeta(colIdx);
        const val = ins.values[colIdx];
        const isEditing =
          this.editingCell &&
          this.editingCell.rowRef === rowRef &&
          this.editingCell.colIdx === colIdx;
        const srcCol = cm?.source_column || this._getColName(colIdx);
        const isExplicitNull = ins.explicitNullCols.has(srcCol);
        const isDefaultPlaceholder =
          val === null && !isExplicitNull && Boolean(cm?.has_default || cm?.is_auto_increment);
        const locked = cm && cm.editable_insert === false;

        let content;
        if (isEditing) {
          content = this._renderInlineCellEditor(rowRef, colIdx, val, true);
        } else if (isDefaultPlaceholder) {
          content = el("span", { className: "de-null-pill is-default mono", text: "DEFAULT" });
        } else if (val === null || val === undefined) {
          content = el("span", { className: "de-null-pill mono", text: "NULL" });
        } else if (val === "") {
          content = el("span", { className: "de-empty-pill", text: "(空串)" });
        } else {
          content = el("span", { className: "de-cell-text", text: String(val) });
        }

        cells.push(
          el(
            "td",
            {
              className: [
                "de-td",
                "is-inserted-cell",
                isEditing ? "is-editing" : "",
                locked ? "is-locked-cell" : "",
              ]
                .filter(Boolean)
                .join(" "),
              title: locked
                ? cm.readonly_reason
                : isDefaultPlaceholder
                ? "留空将自动使用数据库默认值/自增，双击可手动填写"
                : _formatPreviewVal(val),
              onDblclick: (e) => {
                e.stopPropagation();
                this._startEditingCell(rowRef, colIdx);
              },
            },
            content
          )
        );
      });

      tbody.appendChild(
        el(
          "tr",
          {
            className: [
              "de-row",
              "is-inserted",
              isSelected ? "is-selected" : "",
              isFailed ? "is-conflict" : "",
            ]
              .filter(Boolean)
              .join(" "),
            dataset: { rowRef },
            onClick: () => {
              if (this.selectedRowRef !== rowRef) {
                this.selectedRowRef = rowRef;
                this.render();
              }
            },
          },
          cells
        )
      );
    });

    // 2. 渲染原始查询行（支持修改高亮、待删除高亮、冲突高亮）
    if (rows.length === 0 && this.insertedRows.length === 0) {
      tbody.appendChild(
        el(
          "tr",
          {},
          el("td", {
            colspan: String(cols.length + 1),
            className: "grid-empty",
            style: { padding: "28px 14px", textAlign: "center" },
            text: this.editContext?.editable
              ? "当前条件下 0 行记录（可点击上方「+ 新增行」直接插入数据）"
              : "0 行记录",
          })
        )
      );
    }

    rows.forEach((_row, rowIdx) => {
      const rowRef = `orig:${rowIdx}`;
      const isDeleted = this.deletedRows.has(rowIdx);
      const rowMods = this.modifiedCells.get(rowIdx);
      const isModifiedRow = !isDeleted && Boolean(rowMods && rowMods.size > 0);
      const isSelected = this.selectedRowRef === rowRef;
      const isFailed = this.failedRowRef === rowRef;

      const gutterCls = isDeleted
        ? "de-gutter-td is-delete"
        : isModifiedRow
        ? "de-gutter-td is-modified"
        : "de-gutter-td";

      const cells = [
        el(
          "td",
          {
            className: gutterCls,
            title: isDeleted
              ? "已标记待删除（提交后将执行 DELETE）"
              : isModifiedRow
              ? `本行已修改 ${rowMods.size} 个单元格`
              : `第 ${rowIdx + 1} 行`,
          },
          el("span", {
            className: "de-row-mark mono",
            text: isDeleted ? "−" : isModifiedRow ? "~" : String(rowIdx + 1),
          })
        ),
      ];

      cols.forEach((_c, colIdx) => {
        const cm = this._getColMeta(colIdx);
        const modInfo = rowMods?.get(colIdx) || null;
        const val = modInfo ? modInfo.newVal : this._getOrigCellVal(rowIdx, colIdx);
        const isEditing =
          this.editingCell &&
          this.editingCell.rowRef === rowRef &&
          this.editingCell.colIdx === colIdx;
        const locked = Boolean(this.editContext?.editable && cm && cm.editable_update === false);

        let content;
        if (isEditing) {
          content = this._renderInlineCellEditor(rowRef, colIdx, val, false);
        } else if (val === null || val === undefined) {
          content = el("span", { className: "de-null-pill mono", text: "NULL" });
        } else if (val === "") {
          content = el("span", { className: "de-empty-pill", text: "(空串)" });
        } else {
          content = el("span", { className: "de-cell-text", text: String(val) });
        }

        const cellTooltip = modInfo
          ? `已修改 · 原值: ${_formatPreviewVal(modInfo.oldVal)}  →  新值: ${_formatPreviewVal(modInfo.newVal)}`
          : locked
          ? cm.readonly_reason
          : _formatPreviewVal(val);

        cells.push(
          el(
            "td",
            {
              className: [
                "de-td",
                modInfo && !isDeleted ? "is-modified-cell" : "",
                isEditing ? "is-editing" : "",
                locked ? "is-locked-cell" : "",
              ]
                .filter(Boolean)
                .join(" "),
              title: cellTooltip,
              onDblclick: (e) => {
                e.stopPropagation();
                this._startEditingCell(rowRef, colIdx);
              },
            },
            content
          )
        );
      });

      tbody.appendChild(
        el(
          "tr",
          {
            className: [
              "de-row",
              isDeleted ? "is-deleted" : "",
              isModifiedRow ? "is-modified" : "",
              isSelected ? "is-selected" : "",
              isFailed ? "is-conflict" : "",
            ]
              .filter(Boolean)
              .join(" "),
            dataset: { rowRef },
            onClick: () => {
              if (this.selectedRowRef !== rowRef) {
                this.selectedRowRef = rowRef;
                this.render();
              }
            },
          },
          cells
        )
      );
    });

    return el(
      "div",
      { className: "table-wrapper de-table-wrapper", tabindex: "0", role: "region", "aria-label": "可编辑查询结果网格" },
      el("table", { className: "data-grid-table de-data-table" }, el("thead", {}, el("tr", {}, headerCells)), tbody)
    );
  }

  render() {
    if (!this.result) {
      clearEl(
        this.root,
        el("div", {
          className: "grid-empty",
          text: "点击左侧表名预览并编辑数据，或输入单表 SELECT 按 ⌘+Enter 执行",
        })
      );
      return;
    }

    const filterBar = this._buildFilterAndPaginationBar();
    const actionBar = this._buildEditorActionBar();
    const tableRegion = this._buildTable();
    const floatingBar = this._buildPendingFloatingBar();

    clearEl(
      this.root,
      filterBar,
      actionBar,
      el("div", { className: "de-grid-stage" }, tableRegion, floatingBar)
    );
  }
}
