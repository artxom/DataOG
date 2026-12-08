/**
 * DataOG 通用高性能数据网格组件 (DataGrid)
 * 支持：无障碍滚动容器、粘性表头、列点击排序、行勾选、单击/双击回调与自定义安全节点渲染
 */

import { clearEl, el } from "../core/dom.js";

export class DataGrid {
  /**
   * @param {{
   *   ariaLabel?: string,
   *   columns: Array<{
   *     key: string,
   *     label: string,
   *     sortable?: boolean,
   *     defaultSortAsc?: boolean,
   *     sortValue?: (row: any) => any,
   *     sortCompare?: (a: any, b: any, dir: number) => number,
   *     render?: (row: any, idx: number) => Node | string
   *   }>,
   *   rows?: any[],
   *   rowKey?: string | ((row: any, idx: number) => string),
   *   rowClassName?: (row: any, idx: number) => string,
   *   selectable?: boolean,
   *   isRowSelectable?: (row: any, idx: number) => boolean,
   *   selectedKeys?: Set<string>,
   *   initialSortKey?: string,
   *   initialSortAsc?: boolean,
   *   onSortChange?: (sortKey: string, sortAsc: boolean) => void,
   *   emptyText?: string,
   *   maxHeight?: string,
   *   onRowClick?: (row: any, idx: number) => void,
   *   onRowDblClick?: (row: any, idx: number) => void,
   *   onSelectionChange?: (selectedSet: Set<string>) => void,
   * }} options
   */
  constructor(options) {
    this.ariaLabel = options.ariaLabel || "数据结果表格";
    this.columns = options.columns || [];
    this.rows = options.rows || [];
    this.rowKey = options.rowKey || "id";
    this.rowClassName = options.rowClassName || null;
    this.selectable = Boolean(options.selectable);
    this.isRowSelectable = typeof options.isRowSelectable === "function" ? options.isRowSelectable : null;
    this.selectedKeys = options.selectedKeys || new Set();
    this.emptyText = options.emptyText || "暂无数据记录";
    this.maxHeight = options.maxHeight || "";
    this.onRowClick = options.onRowClick || null;
    this.onRowDblClick = options.onRowDblClick || null;
    this.onSelectionChange = options.onSelectionChange || null;
    this.onSortChange = options.onSortChange || null;

    this.sortKey = options.initialSortKey || "";
    this.sortAsc = options.initialSortAsc !== false;
    this._masterCb = null;
    this._rowDomMap = new Map();
    this._renderedKeys = [];
    this._selectableKeys = [];

    this.root = el("div", {
      className: "table-wrapper",
      tabindex: "0",
      role: "region",
      "aria-label": this.ariaLabel,
      style: this.maxHeight ? { maxHeight: this.maxHeight } : {},
    });
    this.render();
  }

  _getKey(row, idx) {
    if (typeof this.rowKey === "function") return String(this.rowKey(row, idx));
    return String(row?.[this.rowKey] ?? idx);
  }

  setData(rows, columns = null) {
    if (columns) this.columns = columns;
    this.rows = rows || [];
    this.render();
  }

  _getSortedRows() {
    if (!this.sortKey) return this.rows;
    const key = this.sortKey;
    const dir = this.sortAsc ? 1 : -1;
    const col = this.columns.find((c) => c.key === key) || null;
    if (typeof col?.sortCompare === "function") {
      return [...this.rows].sort((a, b) => col.sortCompare(a, b, dir));
    }
    const getVal = typeof col?.sortValue === "function" ? col.sortValue : (r) => r?.[key];
    const isEmpty = (v) =>
      v === null || v === undefined || (typeof v === "string" && v.trim() === "");
    return [...this.rows].sort((a, b) => {
      const va = getVal(a);
      const vb = getVal(b);
      const ea = isEmpty(va);
      const eb = isEmpty(vb);
      if (ea && eb) return 0;
      if (ea) return 1;
      if (eb) return -1;
      if (
        typeof va === "number" &&
        typeof vb === "number" &&
        Number.isFinite(va) &&
        Number.isFinite(vb)
      ) {
        return (va - vb) * dir;
      }
      return String(va).localeCompare(String(vb), "zh-CN", { numeric: true }) * dir;
    });
  }

  _syncSelectionDom() {
    let selectedCount = 0;
    const selectableSet = new Set(this._selectableKeys);
    for (const [rk, entry] of this._rowDomMap.entries()) {
      const canSelect = !this.isRowSelectable || selectableSet.has(rk);
      const checked = canSelect && this.selectedKeys.has(rk);
      if (checked) selectedCount += 1;
      if (entry.cb && entry.cb.checked !== checked) {
        entry.cb.checked = checked;
      }
      if (entry.tr) {
        entry.tr.classList.toggle("is-selected", checked);
      }
    }
    if (this._masterCb) {
      const total = this._selectableKeys.length;
      this._masterCb.disabled = total === 0;
      this._masterCb.checked = total > 0 && selectedCount === total;
      this._masterCb.indeterminate = selectedCount > 0 && selectedCount < total;
    }
  }

  render() {
    this._masterCb = null;
    this._rowDomMap = new Map();
    this._renderedKeys = [];
    this._selectableKeys = [];

    if (!this.columns.length || !this.rows.length) {
      clearEl(this.root, el("div", { className: "grid-empty", text: this.emptyText }));
      return;
    }

    const sortedRows = this._getSortedRows();
    const rowKeys = sortedRows.map((r, i) => this._getKey(r, i));
    const rowSelectableFlags = sortedRows.map((r, i) =>
      this.isRowSelectable ? Boolean(this.isRowSelectable(r, i)) : true
    );
    this._renderedKeys = rowKeys;
    this._selectableKeys = rowKeys.filter((_, i) => rowSelectableFlags[i]);
    const headerCells = [];

    if (this.selectable) {
      const selectableTotal = this._selectableKeys.length;
      const selectedCount = this._selectableKeys.filter((k) => this.selectedKeys.has(k)).length;
      const allSelected = selectableTotal > 0 && selectedCount === selectableTotal;
      const partialSelected = selectedCount > 0 && selectedCount < selectableTotal;
      const masterCb = el("input", {
        type: "checkbox",
        checked: allSelected,
        indeterminate: partialSelected,
        disabled: selectableTotal === 0,
        "aria-label": "全选当前可选行",
        onChange: (e) => {
          const checked = e.target.checked;
          for (const k of this._selectableKeys) {
            if (checked) this.selectedKeys.add(k);
            else this.selectedKeys.delete(k);
          }
          this._syncSelectionDom();
          this.onSelectionChange?.(this.selectedKeys);
        },
      });
      this._masterCb = masterCb;
      headerCells.push(el("th", { style: { width: "34px" } }, masterCb));
    }

    for (const col of this.columns) {
      const sortable = col.sortable !== false;
      const isActiveSort = this.sortKey === col.key;
      const indicator = isActiveSort ? (this.sortAsc ? " ▲" : " ▼") : "";
      const th = el("th", {
        className: sortable ? "is-sortable" : "",
        "aria-sort": sortable
          ? isActiveSort
            ? this.sortAsc
              ? "ascending"
              : "descending"
            : "none"
          : undefined,
        text: `${col.label}${indicator}`,
        onClick: sortable
          ? () => {
              if (this.sortKey === col.key) {
                this.sortAsc = !this.sortAsc;
              } else {
                this.sortKey = col.key;
                this.sortAsc =
                  col.defaultSortAsc !== undefined ? Boolean(col.defaultSortAsc) : true;
              }
              this.onSortChange?.(this.sortKey, this.sortAsc);
              this.render();
            }
          : undefined,
      });
      headerCells.push(th);
    }

    const tbody = el("tbody", {});
    const frag =
      typeof document.createDocumentFragment === "function"
        ? document.createDocumentFragment()
        : null;

    sortedRows.forEach((row, idx) => {
      const rk = rowKeys[idx];
      const canSelect = rowSelectableFlags[idx];
      const isSel = canSelect && this.selectedKeys.has(rk);
      const cells = [];
      let rowCb = null;

      if (this.selectable) {
        rowCb = el("input", {
          type: "checkbox",
          checked: isSel,
          disabled: !canSelect,
          "aria-disabled": !canSelect ? "true" : undefined,
          "aria-label": canSelect ? `选择第 ${idx + 1} 行` : `第 ${idx + 1} 行不可选择`,
          onClick: (e) => e.stopPropagation(),
          onChange: (e) => {
            if (!canSelect) return;
            if (e.target.checked) this.selectedKeys.add(rk);
            else this.selectedKeys.delete(rk);
            this._syncSelectionDom();
            this.onSelectionChange?.(this.selectedKeys);
          },
        });
        cells.push(el("td", {}, rowCb));
      }

      for (const col of this.columns) {
        let content;
        if (typeof col.render === "function") {
          content = col.render(row, idx);
        } else {
          const rawVal = row?.[col.key];
          content = rawVal === null || rawVal === undefined ? "NULL" : String(rawVal);
        }
        cells.push(
          el(
            "td",
            {
              title: typeof content === "string" ? content : undefined,
            },
            content instanceof Node ? content : String(content)
          )
        );
      }

      const extraRowCls =
        typeof this.rowClassName === "function" ? String(this.rowClassName(row, idx) || "").trim() : "";
      const rowClass = [isSel ? "is-selected" : "", extraRowCls].filter(Boolean).join(" ");
      const tr = el(
        "tr",
        {
          className: rowClass,
          dataset: { rowKey: rk },
          onClick: () => this.onRowClick?.(row, idx),
          onDblclick: () => this.onRowDblClick?.(row, idx),
        },
        cells
      );
      this._rowDomMap.set(rk, { tr, cb: rowCb });
      if (frag) frag.appendChild(tr);
      else tbody.appendChild(tr);
    });

    if (frag) tbody.appendChild(frag);

    const table = el(
      "table",
      { className: "data-grid-table" },
      el("thead", {}, el("tr", {}, headerCells)),
      tbody
    );
    clearEl(this.root, table);
  }

  destroy() {
    this._masterCb = null;
    this._rowDomMap.clear();
    this._renderedKeys = [];
    this.rows = [];
    clearEl(this.root);
  }
}
