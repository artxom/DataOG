/**
 * Data.O.G 全局快捷键调度中枢与 macOS 逐层返回引擎 (shortcut_hub.js)
 *
 * 核心职责：
 * 1. Capture 阶段统一拦截浏览器易冲突快捷键（F1 阻断浏览器帮助、Mod+S 阻断保存网页、Mod+/、Mod+K 等）；
 * 2. 原生文本输入保护：Mod+Z / Mod+Shift+Z / Ctrl+Y 在可编辑文本框内严格放行浏览器原生文本撤销；
 * 3. macOS 逐层 Esc 优先级级联：IME 防误触 → 浮层按优先级关闭 (ContextMenu 100 → ShortcutHUD 90) →
 *    原生 <dialog open> 自动关闭 → 左上角系统菜单 → 行内编辑/搜索框清空/视图 onShortcutEscape →
 *    全屏退出最大化 / 窗口缩略至 Dock；
 * 4. 统一提供视图鸭子类型钩子调度与面向 F1 速查面板的动态上下文分组输出。
 */

import { undoHub } from "./undo_hub.js";
import { Toast } from "../ui/toast.js";

export const IS_MAC = (() => {
  try {
    const nav = typeof navigator !== "undefined" ? navigator : null;
    const plat = String(nav?.userAgentData?.platform || nav?.platform || nav?.userAgent || "");
    return /mac|iphone|ipad|ipod/i.test(plat);
  } catch (_e) {
    return false;
  }
})();

const NON_TEXT_INPUT_TYPES = new Set([
  "checkbox",
  "radio",
  "button",
  "submit",
  "reset",
  "file",
  "image",
  "range",
  "color",
  "hidden",
]);

const CATEGORY_ORDER = [
  "当前页面",
  "通用操作",
  "窗口与导航",
  "工作台效率",
  "目录树效率",
];

function splitComboTokens(combo) {
  const raw = String(combo || "").trim();
  if (!raw) return [];
  if (raw === "+") return ["+"];
  const parts = [];
  let buf = "";
  for (let i = 0; i < raw.length; i += 1) {
    const ch = raw[i];
    if (ch === "+" && buf.length > 0) {
      parts.push(buf.trim());
      buf = "";
    } else {
      buf += ch;
    }
  }
  if (buf.trim()) {
    parts.push(buf.trim());
  }
  return parts.filter(Boolean);
}

function formatSingleToken(token, isMac) {
  const low = String(token || "").trim().toLowerCase();
  if (!low) return "";
  if (low === "mod") return isMac ? "⌘" : "Ctrl";
  if (low === "cmd" || low === "meta" || low === "command") return isMac ? "⌘" : "Meta";
  if (low === "ctrl" || low === "control") return isMac ? "⌃" : "Ctrl";
  if (low === "alt" || low === "option") return isMac ? "⌥" : "Alt";
  if (low === "shift") return isMac ? "⇧" : "Shift";
  if (low === "enter" || low === "return") return isMac ? "↵" : "Enter";
  if (low === "esc" || low === "escape") return "Esc";
  if (low === "backspace") return isMac ? "⌫" : "Backspace";
  if (low === "delete" || low === "del") return isMac ? "⌦" : "Del";
  if (low === "tab") return isMac ? "⇥" : "Tab";
  if (low === "space" || low === " ") return "Space";
  if (low === "arrowup" || low === "up") return "↑";
  if (low === "arrowdown" || low === "down") return "↓";
  if (low === "arrowleft" || low === "left") return "←";
  if (low === "arrowright" || low === "right") return "→";
  if (/^f([1-9]|1[0-2])$/.test(low)) return low.toUpperCase();
  if (low.length === 1 && /[a-z]/.test(low)) return low.toUpperCase();
  return String(token).trim();
}

/**
 * 将规范化快捷键组合（如 "Mod+Shift+Z"）格式化为平台自适应键帽数组
 * @param {string | string[]} combo
 * @param {boolean} [isMac]
 * @returns {string[]}
 */
export function formatShortcutKeys(combo, isMac = IS_MAC) {
  if (Array.isArray(combo)) {
    if (!combo.length) return [];
    const first = combo[0];
    if (typeof first === "string" && first.includes("+")) {
      return formatShortcutKeys(first, isMac);
    }
    return combo.map((tok) => formatSingleToken(tok, isMac)).filter(Boolean);
  }
  return splitComboTokens(combo)
    .map((tok) => formatSingleToken(tok, isMac))
    .filter(Boolean);
}

/**
 * 判断事件目标是否为可编辑文本输入区域（用于保护浏览器原生 Ctrl/⌘+Z 与单键输入）
 * @param {any} target
 * @returns {boolean}
 */
export function isEditableTarget(target) {
  if (!target || typeof target !== "object") return false;
  if (target.isContentEditable === true) return true;
  const ceAttr = target.getAttribute?.("contenteditable");
  if (ceAttr === "" || ceAttr === "true") return true;

  const tag = String(target.tagName || "").toUpperCase();
  if (tag === "TEXTAREA") return true;
  if (tag === "INPUT") {
    const inputType = String(target.type || target.getAttribute?.("type") || "text").toLowerCase();
    return !NON_TEXT_INPUT_TYPES.has(inputType);
  }

  const role = String(target.getAttribute?.("role") || "").toLowerCase();
  if (role === "textbox" || role === "searchbox" || role === "combobox") {
    return true;
  }

  const editableAncestor = target.closest?.('[contenteditable="true"], [contenteditable=""]');
  return Boolean(editableAncestor);
}

function parseCombo(combo) {
  const tokens = splitComboTokens(combo);
  if (!tokens.length) return null;
  const parsed = {
    mod: false,
    ctrl: false,
    meta: false,
    alt: false,
    shift: false,
    key: "",
  };
  for (const tok of tokens) {
    const low = tok.toLowerCase();
    if (low === "mod") parsed.mod = true;
    else if (low === "ctrl" || low === "control") parsed.ctrl = true;
    else if (low === "meta" || low === "cmd" || low === "command") parsed.meta = true;
    else if (low === "alt" || low === "option") parsed.alt = true;
    else if (low === "shift") parsed.shift = true;
    else parsed.key = low;
  }
  if (!parsed.key) return null;
  return parsed;
}

function matchesKeyToken(e, targetKey) {
  const evKey = String(e.key || "");
  const evKeyLow = evKey.toLowerCase();
  const evCode = String(e.code || "");

  if (targetKey === "esc" || targetKey === "escape") {
    return evKeyLow === "escape" || evKeyLow === "esc" || evCode === "Escape";
  }
  if (targetKey === "enter" || targetKey === "return") {
    return evKeyLow === "enter" || evCode === "Enter" || evCode === "NumpadEnter";
  }
  if (targetKey === "space") {
    return evKey === " " || evCode === "Space";
  }
  if (targetKey === "/") {
    return evKey === "/" || (evCode === "Slash" && !e.shiftKey);
  }
  if (targetKey === "?") {
    return evKey === "?" || (evCode === "Slash" && Boolean(e.shiftKey));
  }
  if (/^f([1-9]|1[0-2])$/.test(targetKey)) {
    return evKeyLow === targetKey || evCode.toLowerCase() === targetKey;
  }
  if (/^[0-9]$/.test(targetKey)) {
    return evKey === targetKey || evCode === `Digit${targetKey}`;
  }
  if (/^[a-z]$/.test(targetKey)) {
    return evKeyLow === targetKey || evCode === `Key${targetKey.toUpperCase()}`;
  }
  return evKeyLow === targetKey;
}

function matchesParsedCombo(e, parsed, isMac) {
  if (!parsed) return false;

  const expectMeta = parsed.meta || (parsed.mod && isMac);
  const expectCtrl = parsed.ctrl || (parsed.mod && !isMac);
  const expectAlt = parsed.alt;

  if (Boolean(e.metaKey) !== expectMeta) return false;
  if (Boolean(e.ctrlKey) !== expectCtrl) return false;
  if (Boolean(e.altKey) !== expectAlt) return false;

  // `?` 在绝大多数键盘布局中需要按住 Shift 键输入，不能强制要求 !e.shiftKey
  if (parsed.key !== "?") {
    if (Boolean(e.shiftKey) !== parsed.shift) return false;
  }

  return matchesKeyToken(e, parsed.key);
}

function isSearchLikeInput(target) {
  if (!target || typeof target !== "object") return false;
  const tag = String(target.tagName || "").toUpperCase();
  if (tag !== "INPUT") return false;
  const inputType = String(target.type || target.getAttribute?.("type") || "").toLowerCase();
  if (inputType === "search") return true;
  if (target.dataset?.escClear !== undefined) return true;
  return target.getAttribute?.("data-esc-clear") !== null && target.getAttribute?.("data-esc-clear") !== undefined;
}

function clearInputAndNotify(target) {
  if (!target) return;
  target.value = "";
  try {
    if (typeof Event === "function" && typeof target.dispatchEvent === "function") {
      target.dispatchEvent(new Event("input", { bubbles: true }));
    } else if (typeof target.dispatchEvent === "function") {
      target.dispatchEvent({ type: "input", target, bubbles: true });
    }
  } catch (_err) {
    // 忽略受限 MockNode 环境下的合成事件差异
  }
}

export class ShortcutHub {
  constructor({ isMac = IS_MAC } = {}) {
    this.isMac = Boolean(isMac);
    this._hostHooks = {};
    this._bindings = new Map();
    this._overlays = new Map();
    this._listeners = new Set();
    this._attached = false;
    this._defaultsRegistered = false;
    this._onKeydown = (e) => this._handleKeydown(e);
    this._ensureDefaultBindings();
  }

  subscribe(fn) {
    if (typeof fn !== "function") return () => {};
    this._listeners.add(fn);
    return () => {
      this._listeners.delete(fn);
    };
  }

  _emit(reason) {
    for (const fn of this._listeners) {
      try {
        fn(reason);
      } catch (_e) {
        // ignore
      }
    }
  }

  /**
   * 挂载到宿主窗口（由 main.js 调用）
   */
  attach(hostHooks = {}) {
    this._hostHooks = { ...(hostHooks || {}) };
    this._ensureDefaultBindings();
    if (!this._attached && typeof window !== "undefined" && typeof window.addEventListener === "function") {
      window.addEventListener("keydown", this._onKeydown, { capture: true });
      this._attached = true;
    }
    return this;
  }

  detach() {
    if (this._attached && typeof window !== "undefined" && typeof window.removeEventListener === "function") {
      window.removeEventListener("keydown", this._onKeydown, { capture: true });
      this._attached = false;
    }
  }

  /**
   * 注册浮层以接入 Esc 优先级级联（ContextMenu priority=100, ShortcutHUD priority=90）
   * @param {{ id: string, priority?: number, isOpen: () => boolean, close: () => void }} overlay
   */
  registerOverlay({ id, priority = 50, isOpen, close }) {
    const key = String(id || "").trim();
    if (!key || typeof isOpen !== "function" || typeof close !== "function") {
      return () => {};
    }
    const rec = {
      id: key,
      priority: Number(priority) || 0,
      isOpen,
      close,
    };
    this._overlays.set(key, rec);
    return () => {
      if (this._overlays.get(key) === rec) {
        this._overlays.delete(key);
      }
    };
  }

  _getTopOpenOverlay() {
    let best = null;
    for (const ov of this._overlays.values()) {
      let open = false;
      try {
        open = Boolean(ov.isOpen());
      } catch (_e) {
        open = false;
      }
      if (!open) continue;
      if (!best || ov.priority > best.priority) {
        best = ov;
      }
    }
    return best;
  }

  /**
   * 注册全局或应用级快捷键
   */
  register(spec) {
    if (!spec || !spec.id) return () => {};
    const id = String(spec.id).trim();
    const rawCombos = Array.isArray(spec.combo)
      ? spec.combo
      : spec.combo
      ? [spec.combo]
      : [];
    const parsedCombos = rawCombos.map(parseCombo).filter(Boolean);
    const entry = {
      id,
      combo: rawCombos[0] || "",
      combos: rawCombos,
      parsedCombos,
      altDisplayCombos: Array.isArray(spec.altDisplayCombos) ? spec.altDisplayCombos : [],
      label: String(spec.label || id).trim(),
      category: String(spec.category || "通用操作").trim(),
      scope: spec.scope ? String(spec.scope).trim().toLowerCase() : null,
      allowInInput: Boolean(spec.allowInInput),
      allowInDialog: Boolean(spec.allowInDialog),
      allowInOverlay: Boolean(spec.allowInOverlay),
      preventDefault: spec.preventDefault !== false,
      stopPropagation: Boolean(spec.stopPropagation),
      priority: Number(spec.priority) || 0,
      when: typeof spec.when === "function" ? spec.when : null,
      handler: typeof spec.handler === "function" ? spec.handler : null,
      hintOnly: Boolean(spec.hintOnly),
      actionableInHud: spec.actionableInHud !== false,
      hiddenInHud: Boolean(spec.hiddenInHud),
      displayKeys: Array.isArray(spec.displayKeys) ? spec.displayKeys : null,
      builtIn: Boolean(spec.builtIn),
    };
    this._bindings.set(id, entry);
    this._emit("register");
    return () => {
      if (this._bindings.get(id) === entry) {
        this._bindings.delete(id);
        this._emit("unregister");
      }
    };
  }

  unregister(id) {
    if (this._bindings.delete(String(id || "").trim())) {
      this._emit("unregister");
    }
  }

  clearScope(scopeAppId) {
    const norm = scopeAppId ? String(scopeAppId).trim().toLowerCase() : null;
    if (!norm) return;
    let removed = 0;
    for (const [id, entry] of this._bindings.entries()) {
      if (entry.scope === norm) {
        this._bindings.delete(id);
        removed += 1;
      }
    }
    if (removed > 0) {
      this._emit("clear_scope");
    }
  }

  clearAllScoped() {
    let removed = 0;
    for (const [id, entry] of this._bindings.entries()) {
      if (entry.scope !== null) {
        this._bindings.delete(id);
        removed += 1;
      }
    }
    if (removed > 0) {
      this._emit("clear_all_scoped");
    }
  }

  _isAuthorized() {
    if (typeof this._hostHooks.isAuthorized === "function") {
      try {
        return Boolean(this._hostHooks.isAuthorized());
      } catch (_e) {
        return false;
      }
    }
    return true;
  }

  _getActiveAppId() {
    try {
      const id = this._hostHooks.getActiveAppId?.();
      return id ? String(id).trim().toLowerCase() : null;
    } catch (_e) {
      return null;
    }
  }

  _getActiveInstance() {
    try {
      return this._hostHooks.getActiveInstance?.() || null;
    } catch (_e) {
      return null;
    }
  }

  _hasOpenNativeDialog() {
    try {
      return Boolean(
        typeof document !== "undefined" && document.querySelector?.("dialog[open]")
      );
    } catch (_e) {
      return false;
    }
  }

  _ensureDefaultBindings() {
    if (this._defaultsRegistered) return;
    this._defaultsRegistered = true;

    const toggleHud = () => {
      if (!this._isAuthorized()) return false;
      if (this._hasOpenNativeDialog()) return false;
      const opening = !this._hostHooks.isShortcutHudOpen?.();
      if (opening) {
        for (const ov of this._overlays.values()) {
          if (ov.id === "shortcut-hud") continue;
          try {
            if (ov.isOpen()) ov.close();
          } catch (_e) {
            // ignore
          }
        }
      }
      this._hostHooks.toggleShortcutHud?.();
      return true;
    };

    // 1. 通用操作
    this.register({
      id: "builtin.hud",
      combo: "F1",
      altDisplayCombos: ["Mod+/"],
      label: "打开 / 关闭快捷键速查面板",
      category: "通用操作",
      allowInInput: true,
      allowInDialog: true,
      allowInOverlay: true,
      preventDefault: true,
      stopPropagation: true,
      priority: 90,
      actionableInHud: false,
      builtIn: true,
      handler: () => toggleHud(),
    });

    this.register({
      id: "builtin.hud.slash",
      combo: "Mod+/",
      label: "打开 / 关闭快捷键速查面板",
      category: "通用操作",
      allowInInput: true,
      allowInOverlay: true,
      preventDefault: true,
      stopPropagation: true,
      priority: 90,
      hiddenInHud: true,
      builtIn: true,
      handler: () => toggleHud(),
    });

    this.register({
      id: "builtin.hud.question",
      combo: "?",
      label: "打开快捷键速查面板",
      category: "通用操作",
      allowInInput: false,
      preventDefault: true,
      stopPropagation: true,
      priority: 80,
      hiddenInHud: true,
      builtIn: true,
      handler: () => toggleHud(),
    });

    this.register({
      id: "builtin.save",
      combo: "Mod+S",
      label: "保存当前进度 / 提交草稿",
      category: "通用操作",
      allowInInput: true,
      allowInDialog: true,
      allowInOverlay: true,
      preventDefault: true,
      stopPropagation: true,
      priority: 85,
      builtIn: true,
      handler: (e) => this._handleSave(e),
    });

    this.register({
      id: "builtin.undo",
      combo: "Mod+Z",
      label: "撤销上一步操作（含确认）",
      category: "通用操作",
      allowInInput: false,
      preventDefault: true,
      stopPropagation: true,
      priority: 80,
      builtIn: true,
      handler: () => {
        if (!this._isAuthorized()) return false;
        return undoHub.requestUndo(this._getActiveAppId());
      },
    });

    this.register({
      id: "builtin.redo",
      combo: "Mod+Shift+Z",
      altDisplayCombos: this.isMac ? [] : ["Ctrl+Y"],
      label: "重做已撤销操作",
      category: "通用操作",
      allowInInput: false,
      preventDefault: true,
      stopPropagation: true,
      priority: 80,
      builtIn: true,
      handler: () => {
        if (!this._isAuthorized()) return false;
        return undoHub.requestRedo(this._getActiveAppId());
      },
    });

    this.register({
      id: "builtin.redo.win",
      combo: "Ctrl+Y",
      label: "重做已撤销操作",
      category: "通用操作",
      allowInInput: false,
      preventDefault: true,
      stopPropagation: true,
      priority: 80,
      hiddenInHud: true,
      builtIn: true,
      when: () => !this.isMac,
      handler: () => {
        if (!this._isAuthorized()) return false;
        return undoHub.requestRedo(this._getActiveAppId());
      },
    });

    this.register({
      id: "builtin.spotlight",
      combo: "Mod+K",
      label: "全局库表与字段检索 (Spotlight)",
      category: "通用操作",
      allowInInput: true,
      allowInDialog: true,
      allowInOverlay: true,
      preventDefault: true,
      stopPropagation: true,
      priority: 85,
      builtIn: true,
      handler: () => {
        if (!this._isAuthorized()) return false;
        const ov = this._getTopOpenOverlay();
        if (ov) {
          try {
            ov.close();
          } catch (_e) {
            // ignore
          }
        }
        if (typeof this._hostHooks.toggleSpotlight === "function") {
          this._hostHooks.toggleSpotlight();
        } else {
          this._hostHooks.openSpotlight?.();
        }
        return true;
      },
    });

    // 2. 窗口与导航
    this.register({
      id: "builtin.escape.hint",
      displayKeys: ["Esc"],
      label: "逐层返回 / 关闭浮层 / 缩略至 Dock",
      category: "窗口与导航",
      hintOnly: true,
      builtIn: true,
    });

    this.register({
      id: "builtin.sidebar",
      combo: "Mod+B",
      label: "折叠 / 展开左侧栏",
      category: "窗口与导航",
      allowInInput: true,
      preventDefault: true,
      stopPropagation: true,
      priority: 70,
      builtIn: true,
      handler: () => {
        if (!this._isAuthorized()) return false;
        const ok = this._hostHooks.toggleActiveSidebar?.();
        if (!ok && this._getActiveAppId()) {
          Toast.info("当前窗口无左侧栏", 1600);
        }
        return Boolean(ok);
      },
    });

    this.register({
      id: "builtin.dock.switch.hint",
      displayKeys: [this.isMac ? "⌥" : "Alt", "1..9"],
      label: "快速切换 / 打开 Dock 应用",
      category: "窗口与导航",
      hintOnly: true,
      builtIn: true,
    });

    for (let digit = 1; digit <= 9; digit += 1) {
      this.register({
        id: `builtin.dock.${digit}`,
        combo: `Alt+${digit}`,
        label: `切换到 Dock 第 ${digit} 个应用`,
        category: "窗口与导航",
        allowInInput: false,
        preventDefault: true,
        stopPropagation: true,
        priority: 60,
        hiddenInHud: true,
        builtIn: true,
        handler: () => {
          if (!this._isAuthorized()) return false;
          const apps = this._hostHooks.getDesktopApps?.() || [];
          const target = apps[digit - 1];
          if (!target?.id) return false;
          this._hostHooks.openApp?.(target.id);
          return true;
        },
      });
    }

    this.register({
      id: "builtin.minimize",
      combo: "Alt+M",
      label: "最小化当前窗口至 Dock",
      category: "窗口与导航",
      allowInInput: false,
      preventDefault: true,
      stopPropagation: true,
      priority: 65,
      builtIn: true,
      handler: () => {
        if (!this._isAuthorized()) return false;
        const activeId = this._getActiveAppId();
        if (!activeId) return false;
        this._hostHooks.minimizeApp?.(activeId);
        const title = this._hostHooks.getAppTitle?.(activeId) || activeId;
        Toast.info(`已缩略「${title}」至 Dock`, 2200);
        return true;
      },
    });

    this.register({
      id: "builtin.maximize",
      combo: "Alt+Shift+F",
      label: "切换当前窗口最大化 / 还原",
      category: "窗口与导航",
      allowInInput: false,
      preventDefault: true,
      stopPropagation: true,
      priority: 65,
      builtIn: true,
      handler: () => {
        if (!this._isAuthorized()) return false;
        const activeId = this._getActiveAppId();
        if (!activeId) return false;
        this._hostHooks.toggleMaximize?.(activeId);
        return true;
      },
    });

    this.register({
      id: "builtin.theme",
      combo: "Mod+Shift+D",
      label: "切换浅色 / 深色 / 自动外观",
      category: "窗口与导航",
      allowInInput: true,
      preventDefault: true,
      stopPropagation: true,
      priority: 65,
      builtIn: true,
      handler: () => {
        if (!this._isAuthorized()) return false;
        this._hostHooks.cycleTheme?.();
        return true;
      },
    });

    // 3. 工作台效率
    this.register({
      id: "builtin.run",
      combo: "Mod+Enter",
      label: "执行当前主操作（查询 / 分析 / 核对）",
      category: "工作台效率",
      allowInInput: true,
      preventDefault: false,
      priority: 75,
      builtIn: true,
      handler: (e) => {
        if (!this._isAuthorized()) return false;
        const inst = this._getActiveInstance();
        if (typeof inst?.onShortcutRun !== "function") return false;
        const res = inst.onShortcutRun(e);
        if (res === false) return false;
        e.preventDefault?.();
        e.stopPropagation?.();
        return true;
      },
    });

    this.register({
      id: "builtin.search",
      combo: "/",
      altDisplayCombos: ["Mod+F"],
      label: "聚焦页面 / 目录树搜索框",
      category: "工作台效率",
      allowInInput: false,
      preventDefault: false,
      priority: 70,
      builtIn: true,
      handler: (e) => {
        if (!this._isAuthorized()) return false;
        const inst = this._getActiveInstance();
        if (typeof inst?.onShortcutFocusSearch !== "function") return false;
        const handled = inst.onShortcutFocusSearch(e);
        if (!handled) return false;
        e.preventDefault?.();
        e.stopPropagation?.();
        return true;
      },
    });

    this.register({
      id: "builtin.search.modf",
      combo: "Mod+F",
      label: "聚焦页面 / 目录树搜索框",
      category: "工作台效率",
      allowInInput: true,
      preventDefault: false,
      priority: 70,
      hiddenInHud: true,
      builtIn: true,
      handler: (e) => {
        if (!this._isAuthorized()) return false;
        const inst = this._getActiveInstance();
        if (typeof inst?.onShortcutFocusSearch !== "function") return false;
        const handled = inst.onShortcutFocusSearch(e);
        if (!handled) return false;
        e.preventDefault?.();
        e.stopPropagation?.();
        return true;
      },
    });

    this.register({
      id: "builtin.refresh",
      combo: "Alt+R",
      label: "刷新当前视图 / 库表元数据",
      category: "工作台效率",
      allowInInput: false,
      preventDefault: false,
      priority: 65,
      builtIn: true,
      handler: (e) => {
        if (!this._isAuthorized()) return false;
        const inst = this._getActiveInstance();
        if (typeof inst?.onShortcutRefresh !== "function") return false;
        const handled = inst.onShortcutRefresh(e);
        if (handled === false) return false;
        e.preventDefault?.();
        e.stopPropagation?.();
        return true;
      },
    });

    // 4. 目录树效率（纯提示项，展示在 F1 浮层中）
    this.register({
      id: "hint.tree.contextmenu",
      displayKeys: ["右键"],
      label: "目录树数据源 / Schema / 表上下文菜单",
      category: "目录树效率",
      hintOnly: true,
      builtIn: true,
    });

    this.register({
      id: "hint.tree.paste",
      combo: "Mod+V",
      label: "左侧检索框粘贴 Excel 多行表名批量勾选",
      category: "目录树效率",
      hintOnly: true,
      builtIn: true,
    });
  }

  async _handleSave(e) {
    // 即使未登录或正打开弹窗/浮层，capture 阶段也已阻断浏览器 Save HTML
    if (!this._isAuthorized()) return false;
    if (this._getTopOpenOverlay()) return false;
    if (this._hasOpenNativeDialog()) {
      const modalSaveBtn =
        typeof document !== "undefined"
          ? document.querySelector?.('dialog[open] [data-shortcut-modal-save="1"]')
          : null;
      if (modalSaveBtn && !modalSaveBtn.disabled) {
        modalSaveBtn.click?.();
        return true;
      }
      return false;
    }

    const inst = this._getActiveInstance();
    if (typeof inst?.onShortcutSave === "function") {
      try {
        const res = await inst.onShortcutSave(e);
        if (res && typeof res === "object") {
          if (!res.toastShown) {
            if (res.message) {
              Toast.success(String(res.message), 2200);
            } else if (res.saved) {
              Toast.success("当前进度已保存", 2000);
            }
          }
          return true;
        }
        if (res === true) {
          return true;
        }
      } catch (err) {
        Toast.error(`保存失败：${err?.message || String(err)}`);
        return true;
      }
    }

    Toast.info("当前进度均已实时保存至本地工作区", 2200);
    return true;
  }

  _handleEscape(e) {
    // 1. IME 组词中直接放行
    if (e.isComposing || e.keyCode === 229) return;

    // 2. 浮层按优先级关闭（ContextMenu 100 → ShortcutHUD 90）
    const topOverlay = this._getTopOpenOverlay();
    if (topOverlay) {
      e.preventDefault?.();
      e.stopPropagation?.();
      try {
        topOverlay.close();
      } catch (_err) {
        // ignore
      }
      return;
    }

    // 3. 原生 <dialog open>：交给浏览器原生关闭，绝不触发底层的退层或最小化
    if (this._hasOpenNativeDialog()) {
      return;
    }

    // 4. 左上角系统下拉菜单打开时优先收起
    if (this._hostHooks.isSystemMenuOpen?.()) {
      e.preventDefault?.();
      e.stopPropagation?.();
      this._hostHooks.closeSystemMenu?.();
      return;
    }

    if (!this._isAuthorized()) return;

    const activeInst = this._getActiveInstance();
    const target =
      e.target && e.target !== globalThis.window && e.target !== globalThis.document
        ? e.target
        : (typeof document !== "undefined" ? document.activeElement : null);

    // 5a. 表格行内编辑器优先交由视图 onShortcutEscape 取消编辑
    const inInlineEditor = Boolean(
      target?.dataset?.inlineEditor === "1" ||
        target?.getAttribute?.("data-inline-editor") === "1" ||
        target?.closest?.("[data-inline-editor]")
    );
    if (inInlineEditor) {
      if (typeof activeInst?.onShortcutEscape === "function") {
        const handled = activeInst.onShortcutEscape(e);
        if (handled) {
          e.preventDefault?.();
          e.stopPropagation?.();
          return;
        }
      }
      target?.blur?.();
      e.preventDefault?.();
      return;
    }

    // 5b. 搜索输入框：有内容时先一键清空；已为空时尝试视图退层（如清除批量粘贴筛选），否则仅失焦不误缩略窗口
    if (isSearchLikeInput(target)) {
      if (String(target.value || "").length > 0) {
        clearInputAndNotify(target);
        e.preventDefault?.();
        e.stopPropagation?.();
        return;
      }
      if (typeof activeInst?.onShortcutEscape === "function") {
        const handled = activeInst.onShortcutEscape(e);
        if (handled) {
          e.preventDefault?.();
          e.stopPropagation?.();
          return;
        }
      }
      target?.blur?.();
      e.preventDefault?.();
      return;
    }

    // 5c. 其它普通文本输入/编辑器：先失焦退出输入态，下次 Esc 再退层或缩略
    if (isEditableTarget(target)) {
      target?.blur?.();
      e.preventDefault?.();
      return;
    }

    // 6. 活动视图逐层退回（关闭气泡/抽屉/子页签/向导回执）
    if (typeof activeInst?.onShortcutEscape === "function") {
      const handled = activeInst.onShortcutEscape(e);
      if (handled) {
        e.preventDefault?.();
        e.stopPropagation?.();
        return;
      }
    }

    // 7. 已在视图根层级：全屏最大化时先退出全屏，否则最小化缩略至 Dock
    const activeApp = this._getActiveAppId();
    if (!activeApp) return;
    e.preventDefault?.();
    e.stopPropagation?.();
    if (this._hostHooks.isAppMaximized?.(activeApp)) {
      this._hostHooks.toggleMaximize?.(activeApp);
    } else {
      this._hostHooks.minimizeApp?.(activeApp);
      const title = this._hostHooks.getAppTitle?.(activeApp) || activeApp;
      Toast.info(`已缩略「${title}」至 Dock`, 2200);
    }
  }

  _handleKeydown(e) {
    if (!e) return;
    if (e.isComposing || e.keyCode === 229) return;

    // Esc 独立走严格优先级级联
    if (matchesKeyToken(e, "escape") && !e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey) {
      this._handleEscape(e);
      return;
    }

    const activeApp = this._getActiveAppId();
    const target =
      e.target && e.target !== globalThis.window && e.target !== globalThis.document
        ? e.target
        : (typeof document !== "undefined" ? document.activeElement : null);
    const inEditable = isEditableTarget(target);
    const dialogOpen = this._hasOpenNativeDialog();
    const overlayOpen = Boolean(this._getTopOpenOverlay());

    const candidates = [];
    for (const entry of this._bindings.values()) {
      if (entry.hintOnly || !entry.handler || !entry.parsedCombos.length) continue;
      if (entry.scope && entry.scope !== activeApp) continue;
      if (!entry.parsedCombos.some((pc) => matchesParsedCombo(e, pc, this.isMac))) continue;
      candidates.push(entry);
    }

    if (!candidates.length) return;

    // 作用域绑定优先于全局绑定，其次按 priority 降序
    candidates.sort((a, b) => {
      const sa = a.scope ? 1 : 0;
      const sb = b.scope ? 1 : 0;
      if (sa !== sb) return sb - sa;
      return b.priority - a.priority;
    });

    for (const entry of candidates) {
      if (inEditable && !entry.allowInInput) continue;
      if (dialogOpen && !entry.allowInDialog) continue;
      if (overlayOpen && !entry.allowInOverlay) continue;
      if (entry.when) {
        let allowed = false;
        try {
          allowed = Boolean(entry.when(e));
        } catch (_err) {
          allowed = false;
        }
        if (!allowed) continue;
      }

      if (entry.preventDefault) {
        e.preventDefault?.();
      }
      if (entry.stopPropagation) {
        e.stopPropagation?.();
      }

      try {
        const res = entry.handler(e);
        // 条件消耗型快捷键（preventDefault: false，如 Mod+F / Mod+Enter / Alt+R）仅在返回非 false 时截断
        if (!entry.preventDefault && res === false) {
          continue;
        }
      } catch (err) {
        Toast.error(`快捷键执行失败：${err?.message || String(err)}`);
      }
      return;
    }
  }

  /**
   * 汇总面向 F1 速查面板的有效快捷键分组清单
   * @param {string | null} [scopeAppId]
   */
  getEffectiveShortcuts(scopeAppId = this._getActiveAppId()) {
    const normScope = scopeAppId ? String(scopeAppId).trim().toLowerCase() : null;
    const appTitle = normScope ? this._hostHooks.getAppTitle?.(normScope) || normScope : "";
    const activeInst =
      normScope && normScope === this._getActiveAppId()
        ? this._getActiveInstance()
        : null;

    const contextItems = [];
    const seenContext = new Set();

    // 1. 收集当前活动视图通过 getShortcutHints() 声明的上下文快捷键
    if (normScope && typeof activeInst?.getShortcutHints === "function") {
      try {
        const hints = activeInst.getShortcutHints() || [];
        for (let i = 0; i < hints.length; i += 1) {
          const h = hints[i];
          if (!h || !h.label) continue;
          const keys = Array.isArray(h.displayKeys) && h.displayKeys.length
            ? h.displayKeys.map(String)
            : formatShortcutKeys(h.combo || "", this.isMac);
          if (!keys.length) continue;
          const dedupKey = `${keys.join("+")}::${h.label}`;
          if (seenContext.has(dedupKey)) continue;
          seenContext.add(dedupKey);
          contextItems.push({
            id: h.id || `hint.${normScope}.${i}`,
            label: String(h.label),
            combo: Array.isArray(h.combo) ? h.combo[0] || "" : String(h.combo || ""),
            keys,
            altKeys: [],
            actionable: Boolean(h.id && this._bindings.has(h.id) && !this._bindings.get(h.id)?.hintOnly),
            hintOnly: true,
            scope: normScope,
          });
        }
      } catch (_err) {
        // 忽略个别视图 hints 构造异常
      }
    }

    // 2. 收集显式注册到当前 scopeAppId 的快捷键
    if (normScope) {
      for (const entry of this._bindings.values()) {
        if (entry.scope !== normScope || entry.hiddenInHud) continue;
        const keys = entry.displayKeys
          ? [...entry.displayKeys]
          : formatShortcutKeys(entry.combo, this.isMac);
        if (!keys.length) continue;
        const dedupKey = `${keys.join("+")}::${entry.label}`;
        if (seenContext.has(dedupKey)) continue;
        seenContext.add(dedupKey);
        contextItems.push({
          id: entry.id,
          label: entry.label,
          combo: entry.combo,
          keys,
          altKeys: (entry.altDisplayCombos || [])
            .map((c) => formatShortcutKeys(c, this.isMac))
            .filter((arr) => arr.length > 0),
          actionable: Boolean(!entry.hintOnly && entry.actionableInHud && entry.handler),
          hintOnly: entry.hintOnly,
          scope: normScope,
        });
      }
    }

    // 3. 收集全局快捷键并按分类归组
    const byCategory = new Map();
    for (const entry of this._bindings.values()) {
      if (entry.scope !== null || entry.hiddenInHud) continue;
      const keys = entry.displayKeys
        ? [...entry.displayKeys]
        : formatShortcutKeys(entry.combo, this.isMac);
      if (!keys.length) continue;
      const cat = entry.category || "通用操作";
      if (!byCategory.has(cat)) {
        byCategory.set(cat, []);
      }
      byCategory.get(cat).push({
        id: entry.id,
        label: entry.label,
        combo: entry.combo,
        keys,
        altKeys: (entry.altDisplayCombos || [])
          .map((c) => formatShortcutKeys(c, this.isMac))
          .filter((arr) => arr.length > 0),
        actionable: Boolean(!entry.hintOnly && entry.actionableInHud && entry.handler),
        hintOnly: entry.hintOnly,
        scope: null,
      });
    }

    const groups = [];
    if (contextItems.length > 0) {
      groups.push({
        id: "context",
        title: appTitle ? `当前页面 · ${appTitle}` : "当前页面",
        isContext: true,
        items: contextItems,
      });
    }

    const orderedCats = [
      ...CATEGORY_ORDER.filter((c) => byCategory.has(c)),
      ...[...byCategory.keys()].filter((c) => !CATEGORY_ORDER.includes(c)),
    ];

    for (const cat of orderedCats) {
      const items = byCategory.get(cat) || [];
      if (!items.length) continue;
      groups.push({
        id: `cat_${cat}`,
        title: cat,
        isContext: false,
        items,
      });
    }

    return groups;
  }

  /**
   * 编程式触发已注册快捷键动作（供 F1 速查面板点击执行）
   * @param {string} id
   */
  triggerAction(id) {
    const entry = this._bindings.get(String(id || "").trim());
    if (!entry || entry.hintOnly || typeof entry.handler !== "function") {
      return false;
    }
    const syntheticEvent = {
      type: "keydown",
      key: "",
      preventDefault() {},
      stopPropagation() {},
    };
    try {
      entry.handler(syntheticEvent);
      return true;
    } catch (err) {
      Toast.error(`执行快捷动作失败：${err?.message || String(err)}`);
      return false;
    }
  }
}

export const shortcutHub = new ShortcutHub();
