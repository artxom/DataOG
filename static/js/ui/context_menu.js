/**
 * Data.O.G macOS 毛玻璃上下文右键菜单组件 (ContextMenu)
 *
 * 单例 Portal 挂载于 document.body（z-index: 95），自动适配视口边缘防裁切，
 * 支持键盘导航（ArrowUp / ArrowDown / Home / End / Enter / Esc）、
 * 锚点高亮（.is-context-target）以及与 ShortcutHub 叠加层优先级联动。
 */

import { clearEl, el, svgIcon } from "../core/dom.js";
import { shortcutHub } from "../core/shortcut_hub.js";

const VIEWPORT_MARGIN = 10;
const ICON_IDENT_RE = /^[A-Za-z][A-Za-z0-9_-]*$/;

function normalizeMenuItems(rawItems, title = "") {
  const out = [];
  const trimmedTitle = String(title || "").trim();
  if (trimmedTitle) {
    out.push({ type: "header", label: trimmedTitle });
  }

  for (const raw of rawItems || []) {
    if (!raw || typeof raw !== "object") continue;
    const type = raw.type || "item";
    if (type === "divider") {
      if (out.length === 0) continue;
      const prev = out[out.length - 1];
      if (prev.type === "divider" || prev.type === "header") continue;
      out.push({ type: "divider" });
      continue;
    }
    if (type === "header") {
      const label = String(raw.label || "").trim();
      if (!label) continue;
      out.push({ type: "header", label });
      continue;
    }
    const label = String(raw.label || "").trim();
    if (!label) continue;
    out.push({
      type: "item",
      label,
      icon: raw.icon ?? null,
      shortcut: raw.shortcut ? String(raw.shortcut) : "",
      tone: raw.tone || "default",
      disabled: Boolean(raw.disabled),
      checked: raw.checked,
      onClick: typeof raw.onClick === "function" ? raw.onClick : null,
    });
  }

  // 清除尾随分隔线与空分组头
  while (out.length > 0) {
    const last = out[out.length - 1];
    if (last.type === "divider") {
      out.pop();
    } else {
      break;
    }
  }

  const hasAnyItem = out.some((x) => x.type === "item");
  return hasAnyItem ? out : [];
}

function renderIconContent(icon) {
  if (!icon) return null;
  if (typeof Node !== "undefined" && icon instanceof Node) {
    return icon;
  }
  const str = String(icon).trim();
  if (!str) return null;
  if (ICON_IDENT_RE.test(str)) {
    return svgIcon(str, 14);
  }
  return str;
}

export class ContextMenu {
  constructor({ overlayId = "context-menu", registerOverlay = true } = {}) {
    this._overlayId = overlayId;
    this._open = false;
    this._menuEl = null;
    this._anchorEl = null;
    this._onClose = null;
    this._itemEntries = [];
    this._activeIndex = -1;
    this._boundListeners = false;

    this._handleOutsidePointer = (e) => {
      if (!this._open) return;
      const target = e?.target;
      if (this._menuEl && typeof this._menuEl.contains === "function" && target) {
        try {
          if (this._menuEl.contains(target)) return;
        } catch (_err) {
          // 忽略 MockNode contains 差异
        }
      }
      this.close();
    };

    this._handleScroll = (e) => {
      if (!this._open) return;
      const target = e?.target;
      if (
        this._menuEl &&
        target &&
        (target === this._menuEl ||
          (typeof this._menuEl.contains === "function" &&
            typeof Node !== "undefined" &&
            target instanceof Node &&
            this._menuEl.contains(target)))
      ) {
        return;
      }
      this.close();
    };

    this._handleWindowBlurOrResize = () => {
      if (this._open) this.close();
    };

    this._handleKeydown = (e) => {
      if (!this._open) return;
      const key = e?.key || "";
      if (key === "Escape") {
        e.preventDefault?.();
        e.stopPropagation?.();
        e.stopImmediatePropagation?.();
        this.close();
        return;
      }
      if (!this._itemEntries.length) return;

      if (key === "ArrowDown") {
        e.preventDefault?.();
        e.stopPropagation?.();
        this._moveActive(1);
      } else if (key === "ArrowUp") {
        e.preventDefault?.();
        e.stopPropagation?.();
        this._moveActive(-1);
      } else if (key === "Home") {
        e.preventDefault?.();
        e.stopPropagation?.();
        this._setActiveIndex(0);
      } else if (key === "End") {
        e.preventDefault?.();
        e.stopPropagation?.();
        this._setActiveIndex(this._itemEntries.length - 1);
      } else if (key === "Enter" || key === " ") {
        if (this._activeIndex >= 0 && this._activeIndex < this._itemEntries.length) {
          e.preventDefault?.();
          e.stopPropagation?.();
          this._activateEntry(this._itemEntries[this._activeIndex]);
        }
      }
    };

    if (registerOverlay) {
      try {
        shortcutHub?.registerOverlay?.({
          id: this._overlayId,
          priority: 100,
          isOpen: () => this.isOpen(),
          close: () => this.close(),
        });
      } catch (_err) {
        // 兼容未挂载 ShortcutHub 的独立单测环境
      }
    }
  }

  isOpen() {
    return this._open;
  }

  getElement() {
    return this._menuEl;
  }

  _ensureMenuEl() {
    if (this._menuEl || typeof document === "undefined") return this._menuEl;
    const node = el("div", {
      className: "mac-context-menu",
      role: "menu",
      tabindex: "-1",
      style: {
        position: "fixed",
        zIndex: "95",
      },
      onContextmenu: (e) => {
        e.preventDefault?.();
        e.stopPropagation?.();
      },
    });
    this._menuEl = node;
    return node;
  }

  _attachGlobalListeners() {
    if (this._boundListeners) return;
    this._boundListeners = true;
    if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
      document.addEventListener("pointerdown", this._handleOutsidePointer, true);
      document.addEventListener("mousedown", this._handleOutsidePointer, true);
      document.addEventListener("keydown", this._handleKeydown, true);
      document.addEventListener("scroll", this._handleScroll, true);
    }
    if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      window.addEventListener("blur", this._handleWindowBlurOrResize);
      window.addEventListener("resize", this._handleWindowBlurOrResize);
    }
  }

  _detachGlobalListeners() {
    if (!this._boundListeners) return;
    this._boundListeners = false;
    if (typeof document !== "undefined" && typeof document.removeEventListener === "function") {
      document.removeEventListener("pointerdown", this._handleOutsidePointer, true);
      document.removeEventListener("mousedown", this._handleOutsidePointer, true);
      document.removeEventListener("keydown", this._handleKeydown, true);
      document.removeEventListener("scroll", this._handleScroll, true);
    }
    if (typeof window !== "undefined" && typeof window.removeEventListener === "function") {
      window.removeEventListener("blur", this._handleWindowBlurOrResize);
      window.removeEventListener("resize", this._handleWindowBlurOrResize);
    }
  }

  _setActiveIndex(nextIdx) {
    const count = this._itemEntries.length;
    if (!count) {
      this._activeIndex = -1;
      return;
    }
    const clamped = Math.max(0, Math.min(count - 1, nextIdx));
    if (this._activeIndex >= 0 && this._activeIndex < count) {
      this._itemEntries[this._activeIndex].el.classList?.remove?.("is-active");
    }
    this._activeIndex = clamped;
    const activeEntry = this._itemEntries[clamped];
    activeEntry.el.classList?.add?.("is-active");
    activeEntry.el.scrollIntoView?.({ block: "nearest" });
  }

  _moveActive(delta) {
    const count = this._itemEntries.length;
    if (!count) return;
    if (this._activeIndex < 0) {
      this._setActiveIndex(delta > 0 ? 0 : count - 1);
      return;
    }
    const next = (this._activeIndex + delta + count) % count;
    this._setActiveIndex(next);
  }

  _activateEntry(entry) {
    if (!entry || entry.item.disabled) return;
    const handler = entry.item.onClick;
    this.close();
    if (typeof handler === "function") {
      try {
        const ret = handler();
        if (ret && typeof ret.catch === "function") {
          ret.catch(() => {});
        }
      } catch (_err) {
        // 调用方自行通过 Toast 报告错误，避免未捕获异常破坏 UI
      }
    }
  }

  _positionMenu(menuEl, x, y) {
    const vw =
      typeof window !== "undefined" && Number.isFinite(window.innerWidth) && window.innerWidth > 0
        ? window.innerWidth
        : 1280;
    const vh =
      typeof window !== "undefined" && Number.isFinite(window.innerHeight) && window.innerHeight > 0
        ? window.innerHeight
        : 800;

    const maxH = Math.max(120, vh - VIEWPORT_MARGIN * 2);
    menuEl.style.maxHeight = `${maxH}px`;
    menuEl.style.overflowY = "auto";
    menuEl.style.left = `${VIEWPORT_MARGIN}px`;
    menuEl.style.top = `${VIEWPORT_MARGIN}px`;

    const rect =
      typeof menuEl.getBoundingClientRect === "function"
        ? menuEl.getBoundingClientRect()
        : { width: 224, height: 180 };
    const menuW = rect.width > 0 ? rect.width : 224;
    const menuH = Math.min(rect.height > 0 ? rect.height : 180, maxH);

    let left = Number.isFinite(x) ? x : VIEWPORT_MARGIN;
    let top = Number.isFinite(y) ? y : VIEWPORT_MARGIN;

    if (left + menuW + VIEWPORT_MARGIN > vw) {
      left = Math.max(VIEWPORT_MARGIN, vw - menuW - VIEWPORT_MARGIN);
    }
    if (left < VIEWPORT_MARGIN) left = VIEWPORT_MARGIN;

    if (top + menuH + VIEWPORT_MARGIN > vh) {
      if (top - menuH >= VIEWPORT_MARGIN) {
        top = top - menuH;
      } else {
        top = Math.max(VIEWPORT_MARGIN, vh - menuH - VIEWPORT_MARGIN);
      }
    }
    if (top < VIEWPORT_MARGIN) top = VIEWPORT_MARGIN;

    menuEl.style.left = `${Math.round(left)}px`;
    menuEl.style.top = `${Math.round(top)}px`;
  }

  open({ x = 0, y = 0, title = "", items = [], anchorEl = null, onClose = null } = {}) {
    if (this._open) {
      this.close();
    }

    const normalized = normalizeMenuItems(items, title);
    if (!normalized.length) return false;

    const menuEl = this._ensureMenuEl();
    if (!menuEl) return false;

    this._open = true;
    this._anchorEl = anchorEl || null;
    this._onClose = typeof onClose === "function" ? onClose : null;
    this._itemEntries = [];
    this._activeIndex = -1;

    this._anchorEl?.classList?.add?.("is-context-target");

    const hasAnyCheck = normalized.some((x) => x.type === "item" && x.checked !== undefined);
    const nodes = [];

    for (const item of normalized) {
      if (item.type === "divider") {
        nodes.push(el("div", { className: "mac-context-menu-divider", role: "separator" }));
        continue;
      }
      if (item.type === "header") {
        nodes.push(
          el("div", {
            className: "mac-context-menu-header",
            text: item.label,
            title: item.label,
          })
        );
        continue;
      }

      const cls = ["mac-context-menu-item"];
      if (item.tone === "danger") cls.push("is-danger");
      if (item.tone === "accent") cls.push("is-accent");
      if (item.disabled) cls.push("is-disabled");

      const entryIdx = item.disabled ? -1 : this._itemEntries.length;
      const iconContent = renderIconContent(item.icon);
      const checkNode = hasAnyCheck
        ? el(
            "span",
            { className: "mac-context-menu-check", "aria-hidden": "true" },
            item.checked ? svgIcon("check", 12) : ""
          )
        : null;

      const btn = el(
        "button",
        {
          type: "button",
          role: "menuitem",
          className: cls.join(" "),
          disabled: item.disabled || undefined,
          "aria-disabled": item.disabled ? "true" : undefined,
          onMouseenter: () => {
            if (entryIdx >= 0) this._setActiveIndex(entryIdx);
          },
          onClick: (e) => {
            e.preventDefault?.();
            e.stopPropagation?.();
            if (item.disabled) return;
            this._activateEntry({ el: btn, item });
          },
        },
        checkNode,
        el("span", { className: "mac-context-menu-icon", "aria-hidden": "true" }, iconContent),
        el("span", { className: "mac-context-menu-label", text: item.label }),
        item.shortcut
          ? el("span", { className: "mac-context-menu-kbd", text: item.shortcut })
          : null
      );

      if (!item.disabled) {
        this._itemEntries.push({ el: btn, item });
      }
      nodes.push(btn);
    }

    clearEl(menuEl, nodes);

    if (typeof document !== "undefined" && document.body && typeof document.body.appendChild === "function") {
      if (menuEl.parentNode !== document.body) {
        document.body.appendChild(menuEl);
      }
    }

    menuEl.classList?.add?.("is-open");
    this._positionMenu(menuEl, x, y);
    this._attachGlobalListeners();
    return true;
  }

  close() {
    if (!this._open) return false;
    this._open = false;
    this._detachGlobalListeners();

    const anchor = this._anchorEl;
    this._anchorEl = null;
    anchor?.classList?.remove?.("is-context-target");

    if (this._menuEl) {
      this._menuEl.classList?.remove?.("is-open");
      if (typeof this._menuEl.remove === "function") {
        this._menuEl.remove();
      } else if (this._menuEl.parentNode && typeof this._menuEl.parentNode.removeChild === "function") {
        this._menuEl.parentNode.removeChild(this._menuEl);
      }
    }

    this._itemEntries = [];
    this._activeIndex = -1;

    const cb = this._onClose;
    this._onClose = null;
    if (typeof cb === "function") {
      try {
        cb();
      } catch (_err) {
        // 忽略关闭回调异常
      }
    }
    return true;
  }
}

export const contextMenu = new ContextMenu({ registerOverlay: true });
