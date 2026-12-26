/**
 * Data.O.G 半透明毛玻璃快捷键浮动速查面板 (shortcut_hud.js)
 *
 * 设计理念（Apple HIG）：
 * - 按 F1 / ⌘/ / ? 弹出居中悬浮半透明毛玻璃面板（z-index: 98），背后工作画布隐约可见；
 * - 顶部高亮展示「当前页面」上下文快捷键，其余按「通用操作 / 窗口与导航 / 工作台效率 / 目录树效率」分栏排布；
 * - 支持实时搜索过滤、自适应 Mac (⌘ ⌥ ⇧ ↵) / Windows (Ctrl Alt Shift Enter) 玻璃键帽与点击直接执行；
 * - 自注册到 `shortcutHub.registerOverlay` (priority: 90)，完整支持 F1 / ⌘/ / Esc / 遮罩点击关闭；
 * - 位于 static/js/ui/，零业务视图耦合，零 innerHTML，兼容 Node.js MockNode 环境。
 */

import { getDesktopApp } from "../core/app_registry.js";
import { clearEl, el, registerIconPath, svgIcon } from "../core/dom.js";
import { IS_MAC, formatShortcutKeys, shortcutHub } from "../core/shortcut_hub.js";
import { store } from "../core/state.js";

registerIconPath(
  "keyboard",
  "M3 7a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7zm4 3h.01M10 10h.01M14 10h.01M17 10h.01M7 13h.01M10 13h.01M14 13h.01M17 13h.01M8 16h8"
);

function renderKeyCaps(keys = [], altKeys = []) {
  const nodes = [];
  const appendCapGroup = (arr) => {
    for (const k of arr) {
      nodes.push(el("kbd", { className: "shortcut-kbd", text: String(k) }));
    }
  };
  appendCapGroup(keys);
  if (Array.isArray(altKeys) && altKeys.length > 0) {
    for (const alt of altKeys) {
      if (!Array.isArray(alt) || !alt.length) continue;
      nodes.push(el("span", { className: "shortcut-kbd-sep", text: "/" }));
      appendCapGroup(alt);
    }
  }
  return el("span", { className: "shortcut-hud-keys" }, ...nodes);
}

export class ShortcutHUD {
  constructor() {
    this._open = false;
    this._query = "";
    this._backdropEl = null;
    this._panelEl = null;
    this._scopePillEl = null;
    this._searchInput = null;
    this._bodyEl = null;
    this._footerEl = null;
    this._prevFocus = null;
    this._cachedGroups = [];

    this._unregisterOverlay = shortcutHub.registerOverlay({
      id: "shortcut-hud",
      priority: 90,
      isOpen: () => this.isOpen(),
      close: () => this.close(),
    });
  }

  isOpen() {
    return Boolean(this._open);
  }

  _ensureMounted() {
    if (this._backdropEl) return true;
    if (typeof document === "undefined" || !document.body) return false;

    this._scopePillEl = el("span", {
      className: "shortcut-hud-scope-pill",
      text: "桌面",
    });

    this._searchInput = el("input", {
      type: "search",
      className: "shortcut-hud-search",
      placeholder: "搜索快捷键或操作...",
      autocomplete: "off",
      spellcheck: "false",
      "aria-label": "过滤快捷键",
      onInput: (e) => {
        this._query = String(e.target?.value || "").trim().toLowerCase();
        this._renderGroups();
      },
    });

    const closeBtn = el(
      "button",
      {
        type: "button",
        className: "shortcut-hud-close-hint",
        title: "关闭快捷键速查 (Esc / F1)",
        "aria-label": "关闭快捷键速查",
        onClick: () => this.close(),
      },
      el("kbd", { className: "shortcut-kbd", text: "Esc" }),
      el("span", { text: "关闭" })
    );

    const header = el(
      "header",
      { className: "shortcut-hud-header" },
      el(
        "div",
        { className: "shortcut-hud-title-wrap" },
        svgIcon("keyboard", 16),
        el("h2", { className: "shortcut-hud-title", text: "快捷键速查" }),
        this._scopePillEl
      ),
      this._searchInput,
      closeBtn
    );

    this._bodyEl = el("div", { className: "shortcut-hud-body" });
    this._footerEl = el("footer", { className: "shortcut-hud-footer" });

    this._panelEl = el(
      "section",
      {
        className: "shortcut-hud-panel",
        role: "dialog",
        "aria-modal": "false",
        "aria-label": "快捷键速查面板",
        onClick: (e) => e.stopPropagation?.(),
      },
      header,
      this._bodyEl,
      this._footerEl
    );

    this._backdropEl = el(
      "div",
      {
        className: "shortcut-hud-backdrop",
        hidden: true,
        onClick: (e) => {
          if (e.target === this._backdropEl) {
            this.close();
          }
        },
      },
      this._panelEl
    );

    document.body.appendChild(this._backdropEl);
    return true;
  }

  _renderGroups() {
    if (!this._bodyEl || !this._footerEl) return;
    const kw = this._query;

    const filteredGroups = [];
    let totalShown = 0;

    for (const grp of this._cachedGroups) {
      const groupMatch = kw && grp.title.toLowerCase().includes(kw);
      const items = (grp.items || []).filter((item) => {
        if (!kw || groupMatch) return true;
        const hay = `${item.label} ${item.combo || ""} ${(item.keys || []).join(" ")}`.toLowerCase();
        return hay.includes(kw);
      });
      if (!items.length) continue;
      totalShown += items.length;
      filteredGroups.push({ ...grp, items });
    }

    if (!filteredGroups.length) {
      clearEl(
        this._bodyEl,
        el("div", {
          className: "shortcut-hud-empty",
          text: kw ? `未找到匹配「${this._searchInput?.value || kw}」的快捷键` : "暂无可用快捷键",
        })
      );
    } else {
      const groupNodes = filteredGroups.map((grp) => {
        const rowNodes = grp.items.map((item) => {
          if (item.actionable) {
            return el(
              "button",
              {
                type: "button",
                className: "shortcut-hud-row is-actionable",
                title: `点击立即执行：${item.label}`,
                onClick: () => {
                  this.close();
                  shortcutHub.triggerAction(item.id);
                },
              },
              el("span", { className: "shortcut-hud-label", text: item.label }),
              renderKeyCaps(item.keys, item.altKeys)
            );
          }
          return el(
            "div",
            { className: "shortcut-hud-row" },
            el("span", { className: "shortcut-hud-label", text: item.label }),
            renderKeyCaps(item.keys, item.altKeys)
          );
        });

        return el(
          "section",
          {
            className: `shortcut-hud-group ${grp.isContext ? "is-highlight" : ""}`.trim(),
          },
          el("h3", { className: "shortcut-hud-group-title", text: grp.title }),
          ...rowNodes
        );
      });
      clearEl(this._bodyEl, ...groupNodes);
    }

    const platformTag = IS_MAC ? "macOS 键位" : "Windows / Linux 键位";
    const toggleKeys = formatShortcutKeys("Mod+/").join(" ");
    clearEl(
      this._footerEl,
      el("span", { text: `${platformTag} · 共 ${totalShown} 项 · 点击高亮条目可直接触发` }),
      el("span", { text: `F1 · ${toggleKeys} · Esc 关闭` })
    );
  }

  open() {
    if (!this._ensureMounted()) return;
    if (typeof document !== "undefined") {
      this._prevFocus = document.activeElement || null;
    }

    const activeAppId = store.state.activeApp || null;
    const appTitle = activeAppId
      ? getDesktopApp(activeAppId)?.title || activeAppId
      : "桌面";

    if (this._scopePillEl) {
      this._scopePillEl.textContent = appTitle;
    }

    this._query = "";
    if (this._searchInput) {
      this._searchInput.value = "";
    }
    this._cachedGroups = shortcutHub.getEffectiveShortcuts(activeAppId);
    this._renderGroups();

    this._open = true;
    this._backdropEl.hidden = false;
    this._backdropEl.classList.add("is-open");

    const focusSearch = () => {
      if (this._open) {
        this._searchInput?.focus?.();
      }
    };
    if (typeof requestAnimationFrame === "function") {
      requestAnimationFrame(focusSearch);
    } else {
      focusSearch();
    }
  }

  close() {
    if (!this._open && (!this._backdropEl || this._backdropEl.hidden)) return;
    this._open = false;
    if (this._backdropEl) {
      this._backdropEl.classList.remove("is-open");
      this._backdropEl.hidden = true;
    }
    if (this._prevFocus && this._prevFocus.isConnected) {
      try {
        this._prevFocus.focus?.();
      } catch (_e) {
        // ignore
      }
    }
    this._prevFocus = null;
  }

  toggle() {
    if (this.isOpen()) {
      this.close();
    } else {
      this.open();
    }
  }

  destroy() {
    this.close();
    this._unregisterOverlay?.();
    this._backdropEl?.remove?.();
    this._backdropEl = null;
    this._panelEl = null;
  }
}

export const shortcutHud = new ShortcutHUD();
