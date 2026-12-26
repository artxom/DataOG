/**
 * Data.O.G 统一左侧边栏拖拽调宽控制器 (SidebarResizer)
 *
 * 供所有 `.mac-split-view` 左侧栏（数据落标、数据探查、系统配置、AI 助手及未来 3.0/4.0 模块）统一复用：
 * - 左右拖拽无缝调整左侧栏宽度并持久化至 localStorage；
 * - 双击分隔条恢复默认宽度；
 * - 完整键盘无障碍支持（ArrowLeft / ArrowRight ±16px，Home 缩至最窄，Enter / 0 恢复默认）；
 * - 拖拽期间动态限制最大宽度不超过容器 55%，防止右侧主工作台被挤压塌陷；
 * - 仅依赖 `core/dom.js`，符合公共 UI 组件零业务耦合规范。
 */

import { el } from "../core/dom.js";

export const DEFAULT_SIDEBAR_WIDTH = 248;
export const DEFAULT_SIDEBAR_MIN = 180;
export const DEFAULT_SIDEBAR_MAX = 560;

export class SidebarResizer {
  /**
   * @param {{
   *   storageKey: string,
   *   rootEl: HTMLElement,
   *   sidebarEl?: HTMLElement | null,
   *   defaultWidth?: number,
   *   minWidth?: number,
   *   maxWidth?: number,
   *   ariaLabel?: string,
   *   onWidthChange?: (widthPx: number) => void,
   * }} options
   */
  constructor({
    storageKey,
    rootEl,
    sidebarEl = null,
    defaultWidth = DEFAULT_SIDEBAR_WIDTH,
    minWidth = DEFAULT_SIDEBAR_MIN,
    maxWidth = DEFAULT_SIDEBAR_MAX,
    ariaLabel = "调整左侧栏宽度",
    onWidthChange = null,
    onCollapseChange = null,
  }) {
    this.storageKey = String(storageKey || "").trim();
    this.rootEl = rootEl || null;
    this.sidebarEl = sidebarEl || null;
    this.defaultWidth = Math.max(120, Math.round(Number(defaultWidth) || DEFAULT_SIDEBAR_WIDTH));
    this.minWidth = Math.max(120, Math.round(Number(minWidth) || DEFAULT_SIDEBAR_MIN));
    this.maxWidth = Math.max(this.minWidth, Math.round(Number(maxWidth) || DEFAULT_SIDEBAR_MAX));
    this.onWidthChange = typeof onWidthChange === "function" ? onWidthChange : null;
    this.onCollapseChange = typeof onCollapseChange === "function" ? onCollapseChange : null;

    this._cleanup = null;
    this.width = this._loadInitialWidth();
    this.collapsed = this._loadInitialCollapsed();

    this.el = el("div", {
      className: `mac-split-resizer${this.collapsed ? " is-collapsed" : ""}`,
      role: "separator",
      "aria-orientation": "vertical",
      "aria-label": ariaLabel,
      "aria-valuemin": String(this.minWidth),
      "aria-valuemax": String(this.maxWidth),
      "aria-valuenow": this.collapsed ? "0" : String(this.width),
      "aria-expanded": this.collapsed ? "false" : "true",
      tabindex: "0",
      title: this.collapsed
        ? "点击展开左侧栏"
        : "左右拖拽调整侧栏宽度（双击恢复默认宽度）",
      onPointerdown: (e) => this._startResize(e),
      onDblclick: (e) => {
        e.preventDefault?.();
        if (this.collapsed) {
          this.setCollapsed(false, { persist: true });
          return;
        }
        this.applyWidth(this.defaultWidth, { persist: true });
      },
      onKeydown: (e) => this._handleKeydown(e),
    });

    this.el._sidebarResizer = this;
    if (this.rootEl) {
      this.rootEl._sidebarResizer = this;
    }

    if (this.sidebarEl) {
      this.attach(this.sidebarEl);
    }
  }

  _collapsedStorageKey() {
    return this.storageKey ? `${this.storageKey}:collapsed` : "";
  }

  _loadInitialCollapsed() {
    const key = this._collapsedStorageKey();
    if (!key) return false;
    try {
      const saved = globalThis.localStorage?.getItem?.(key);
      return saved === "1" || saved === "true";
    } catch (_e) {
      return false;
    }
  }

  isCollapsed() {
    return Boolean(this.collapsed);
  }

  setCollapsed(collapsed, { persist = true } = {}) {
    const next = Boolean(collapsed);
    if (next) {
      this.stopResize();
    }
    this.collapsed = next;
    this.sidebarEl?.classList?.toggle?.("is-collapsed", next);
    this.el?.classList?.toggle?.("is-collapsed", next);
    if (this.sidebarEl && !next) {
      this.sidebarEl.style.width = `${this.width}px`;
    }
    this.el.setAttribute("aria-valuenow", next ? "0" : String(this.width));
    this.el.setAttribute("aria-expanded", next ? "false" : "true");
    this.el.setAttribute(
      "title",
      next ? "点击展开左侧栏" : "左右拖拽调整侧栏宽度（双击恢复默认宽度）"
    );

    const key = this._collapsedStorageKey();
    if (persist && key) {
      try {
        globalThis.localStorage?.setItem?.(key, next ? "1" : "0");
      } catch (_e) {
        // 忽略受限存储访问异常
      }
    }
    this.onCollapseChange?.(next);
    return next;
  }

  toggleCollapse() {
    return this.setCollapsed(!this.collapsed, { persist: true });
  }

  _loadInitialWidth() {
    let initWidth = this.defaultWidth;
    if (this.storageKey) {
      try {
        const saved = globalThis.localStorage?.getItem?.(this.storageKey);
        if (saved !== null && saved !== undefined && saved !== "") {
          const parsed = Math.round(Number(saved) || this.defaultWidth);
          initWidth = Math.max(this.minWidth, Math.min(this.maxWidth, parsed));
        }
      } catch (_e) {
        // 忽略受限存储访问异常
      }
    }
    return initWidth;
  }

  /**
   * 绑定或重绑左侧栏 DOM 节点（支持每次 render 重建侧栏元素的视图）
   * @param {HTMLElement | null} sidebarEl
   */
  attach(sidebarEl) {
    this.sidebarEl = sidebarEl || null;
    if (this.sidebarEl) {
      this.sidebarEl._sidebarResizer = this;
      this.sidebarEl.classList?.add?.("is-resizable");
      this.sidebarEl.classList?.toggle?.("is-collapsed", this.collapsed);
      this.sidebarEl.style.width = `${this.width}px`;
    }
    this.el?.classList?.toggle?.("is-collapsed", this.collapsed);
    this.el.setAttribute("aria-valuenow", this.collapsed ? "0" : String(this.width));
    this.el.setAttribute("aria-expanded", this.collapsed ? "false" : "true");
    return this.sidebarEl;
  }

  applyWidth(widthPx, { persist = false, maxWidth = this.maxWidth } = {}) {
    const effMax = Math.max(this.minWidth, Math.round(Number(maxWidth) || this.maxWidth));
    const clamped = Math.max(
      this.minWidth,
      Math.min(effMax, Math.round(Number(widthPx) || this.defaultWidth))
    );
    this.width = clamped;
    if (this.sidebarEl) {
      this.sidebarEl.style.width = `${clamped}px`;
    }
    this.el.setAttribute("aria-valuenow", String(clamped));
    if (persist && this.storageKey) {
      try {
        globalThis.localStorage?.setItem?.(this.storageKey, String(clamped));
      } catch (_e) {
        // 忽略受限存储访问异常
      }
    }
    this.onWidthChange?.(clamped);
    return clamped;
  }

  stopResize() {
    if (typeof this._cleanup === "function") {
      this._cleanup();
      this._cleanup = null;
    }
  }

  _startResize(e) {
    if (e.button !== undefined && e.button !== 0) return;
    e.preventDefault?.();
    if (this.collapsed) {
      this.setCollapsed(false, { persist: true });
      return;
    }
    this.stopResize();

    const startX = Number(e.clientX ?? 0);
    const rectW = this.sidebarEl?.getBoundingClientRect?.().width;
    const startWidth = Number.isFinite(rectW) && rectW > 0 ? rectW : this.width;
    const rootW =
      this.rootEl?.getBoundingClientRect?.().width || globalThis.window?.innerWidth || 1200;
    const dynamicMax = Math.max(
      Math.min(320, this.maxWidth),
      Math.min(this.maxWidth, Math.floor(rootW * 0.55))
    );
    const pointerId = e.pointerId;

    this.el.classList.add("is-resizing");
    this.rootEl?.classList?.add?.("is-col-resizing");
    globalThis.document?.body?.classList?.add?.("is-col-resizing");
    if (pointerId !== undefined && typeof this.el.setPointerCapture === "function") {
      try {
        this.el.setPointerCapture(pointerId);
      } catch (_e) {
        // 忽略合成测试环境不支持 pointer capture
      }
    }

    const onMove = (ev) => {
      const dx = Number(ev.clientX ?? 0) - startX;
      this.applyWidth(startWidth + dx, { persist: false, maxWidth: dynamicMax });
    };

    const finish = () => {
      this.stopResize();
      this.applyWidth(this.width, { persist: true, maxWidth: dynamicMax });
    };

    const win = globalThis.window || globalThis;
    win.addEventListener?.("pointermove", onMove);
    win.addEventListener?.("pointerup", finish);
    win.addEventListener?.("pointercancel", finish);

    this._cleanup = () => {
      win.removeEventListener?.("pointermove", onMove);
      win.removeEventListener?.("pointerup", finish);
      win.removeEventListener?.("pointercancel", finish);
      this.el.classList.remove("is-resizing");
      this.rootEl?.classList?.remove?.("is-col-resizing");
      globalThis.document?.body?.classList?.remove?.("is-col-resizing");
      if (pointerId !== undefined && typeof this.el.releasePointerCapture === "function") {
        try {
          this.el.releasePointerCapture(pointerId);
        } catch (_e) {
          // 忽略释放异常
        }
      }
    };
  }

  _handleKeydown(e) {
    if (this.collapsed) {
      if (e.key === "Enter" || e.key === " " || e.key === "ArrowRight") {
        e.preventDefault?.();
        this.setCollapsed(false, { persist: true });
      }
      return;
    }
    if (e.key === "ArrowLeft") {
      e.preventDefault?.();
      this.applyWidth(this.width - 16, { persist: true });
    } else if (e.key === "ArrowRight") {
      e.preventDefault?.();
      this.applyWidth(this.width + 16, { persist: true });
    } else if (e.key === "Home") {
      e.preventDefault?.();
      this.applyWidth(this.minWidth, { persist: true });
    } else if (e.key === "Enter" || e.key === "0") {
      e.preventDefault?.();
      this.applyWidth(this.defaultWidth, { persist: true });
    }
  }

  destroy() {
    this.stopResize();
    if (this.rootEl?._sidebarResizer === this) {
      delete this.rootEl._sidebarResizer;
    }
    if (this.sidebarEl?._sidebarResizer === this) {
      delete this.sidebarEl._sidebarResizer;
    }
    if (this.el?._sidebarResizer === this) {
      delete this.el._sidebarResizer;
    }
    this.sidebarEl = null;
    this.rootEl = null;
    this.onWidthChange = null;
    this.onCollapseChange = null;
  }
}
