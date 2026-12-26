"""Data.O.G v5.5.0 全局快捷键中枢、撤销确认、毛玻璃右键菜单与 Excel 批量粘贴端到端测试套件.

覆盖范围：
1. UndoManager / undoHub（压栈、mergeKey 合并、作用域隔离、确认弹窗 DOM 审查、取消不回滚、确认执行与重做、失败回滚）
2. ShortcutHub（Mac/Win 键帽格式化、isEditableTarget 原生撤销保护、F1/Mod+/? 速查面板、Mod+S 保存与弹窗保存、
   Mod+Z/Mod+Shift+Z/Ctrl+Y、完整 macOS Esc 优先级级联、Mod+B、Alt+1..9、Alt+M/R/Shift+F、Mod+Shift+D、Mod+Enter）
3. ShortcutHUD（开关、实时检索过滤、当前页面高亮分组、点击可执行条目触发、点击遮罩关闭）
4. ContextMenu（开关、视口边缘防裁切、.is-context-target 锚点高亮、键盘导航、priority=100 叠加层联动）
5. TablePasteParser（Excel 单列/双列/三列序号与中文备注、schema.table/三段式/引号/方括号、中英文分隔符、表头跳过、
   大小写不敏感去重、精确/裸表名/跨模式同名/已忽略 Schema/比对表对匹配）
6. DatabaseTree & ObjectPicker（五类节点右键菜单 + getContextMenuItems 契约、multi 模式 >300 表上限绕过批量勾选、
   single 模式多表 OR 筛选与 .tree-paste-bar、忽略/忽略其他/恢复/全选/仅选/批量粘贴撤销与重做、ObjectPicker 忽略过滤）
7. 全应用集成联调、零 XSS/隔离静态防线、CSS 契约核查与 Plugin SDK DTS/CONTRACT 自动派生
"""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import sys
import unittest
import zipfile
from pathlib import Path

from core.platform.plugin_sdk_exporter import export_plugin_sdk_zip_bytes


REPO_ROOT = Path(__file__).resolve().parent.parent


# 共用轻量化 Node.js DOM 模拟脚手架（支持事件捕获/冒泡、classList、dataset、dialog[open]、querySelector 等）
_SHARED_NODE_DOM_HARNESS = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

export const ROOT = process.argv[1];
export const imp = (rel) => import(pathToFileURL(path.join(ROOT, rel)).href);

export function assert(cond, msg) {
  if (!cond) throw new Error("ASSERT_FAILED: " + (msg || "condition is false"));
}

export function assertEq(actual, expected, msg) {
  if (actual !== expected) {
    throw new Error(
      `ASSERT_EQ_FAILED (${msg || ""}): expected=${JSON.stringify(expected)} actual=${JSON.stringify(actual)}`
    );
  }
}

function splitClasses(s) {
  return String(s || "").split(/\s+/).filter(Boolean);
}

function camelToKebab(k) {
  return String(k).replace(/([A-Z])/g, "-$1").toLowerCase();
}

function kebabToCamel(k) {
  return String(k).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
}

export class MockNode {
  constructor(tag = "div") {
    this.tagName = String(tag || "div").toUpperCase();
    this.nodeName = this.tagName;
    this.children = [];
    this.parentNode = null;
    this.attributes = new Map();
    this.listeners = new Map(); // type -> Array<{ fn, capture }>
    this.style = {};
    this.className = "";
    this.id = "";
    this.value = "";
    this.type = "";
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.indeterminate = false;
    this.selected = false;
    this.open = false;
    this.returnValue = "";
    this.scrollTop = 0;
    this.scrollLeft = 0;
    this._textContent = "";
    this._rect = { left: 0, top: 0, width: 220, height: 180, right: 220, bottom: 180 };
    this._focused = false;

    const self = this;
    this.dataset = new Proxy(
      {},
      {
        get(_t, prop) {
          if (typeof prop !== "string") return undefined;
          const attr = `data-${camelToKebab(prop)}`;
          return self.attributes.has(attr) ? self.attributes.get(attr) : undefined;
        },
        set(_t, prop, val) {
          if (typeof prop === "string") {
            self.attributes.set(`data-${camelToKebab(prop)}`, String(val));
          }
          return true;
        },
        deleteProperty(_t, prop) {
          if (typeof prop === "string") {
            self.attributes.delete(`data-${camelToKebab(prop)}`);
          }
          return true;
        },
      }
    );

    this.classList = {
      add(...cs) {
        const set = new Set(splitClasses(self.className));
        for (const c of cs) {
          if (c) set.add(String(c));
        }
        self.className = Array.from(set).join(" ");
      },
      remove(...cs) {
        const drop = new Set(cs.map(String));
        self.className = splitClasses(self.className)
          .filter((x) => !drop.has(x))
          .join(" ");
      },
      toggle(c, force) {
        const has = splitClasses(self.className).includes(c);
        const on = force === undefined ? !has : Boolean(force);
        if (on) this.add(c);
        else this.remove(c);
        return on;
      },
      contains(c) {
        return splitClasses(self.className).includes(c);
      },
    };
  }

  get isConnected() {
    let cur = this;
    while (cur) {
      if (cur === globalThis.document?.body || cur === globalThis.document?.documentElement) return true;
      cur = cur.parentNode;
    }
    return false;
  }

  get textContent() {
    if (this.children.length === 0) return this._textContent;
    return this._textContent + this.children.map((c) => c.textContent || "").join("");
  }

  set textContent(v) {
    this._textContent = v === null || v === undefined ? "" : String(v);
    this.children = [];
  }

  appendChild(child) {
    if (!child) return child;
    if (child.tagName === "#DOCUMENT-FRAGMENT") {
      const kids = [...child.children];
      child.children = [];
      for (const k of kids) this.appendChild(k);
      return child;
    }
    if (child.parentNode && child.parentNode !== this) {
      child.parentNode.removeChild(child);
    }
    child.parentNode = this;
    this.children.push(child);
    return child;
  }

  removeChild(child) {
    const idx = this.children.indexOf(child);
    if (idx >= 0) {
      this.children.splice(idx, 1);
      child.parentNode = null;
    }
    return child;
  }

  remove() {
    if (this.parentNode) this.parentNode.removeChild(this);
  }

  replaceChildren(...nodes) {
    for (const c of this.children) c.parentNode = null;
    this.children = [];
    this._textContent = "";
    for (const n of nodes) {
      if (!n) continue;
      if (typeof n === "string") {
        this.appendChild(Object.assign(new MockNode("#text"), { _textContent: n }));
      } else {
        this.appendChild(n);
      }
    }
  }

  setAttribute(k, v) {
    const key = String(k);
    const val = String(v);
    this.attributes.set(key, val);
    if (key === "id") this.id = val;
    if (key === "class") this.className = val;
    if (key === "type") this.type = val;
    if (key === "value") this.value = val;
    if (key === "hidden") this.hidden = true;
    if (key === "open") this.open = true;
    if (key === "disabled") this.disabled = true;
  }

  getAttribute(k) {
    const key = String(k);
    if (key === "id" && this.id) return this.id;
    if (key === "type" && this.type) return this.type;
    if (key === "open" && this.open) return "";
    if (key === "hidden" && this.hidden) return "";
    return this.attributes.has(key) ? this.attributes.get(key) : null;
  }

  removeAttribute(k) {
    const key = String(k);
    this.attributes.delete(key);
    if (key === "hidden") this.hidden = false;
    if (key === "open") this.open = false;
    if (key === "disabled") this.disabled = false;
  }

  contains(other) {
    let cur = other;
    while (cur) {
      if (cur === this) return true;
      cur = cur.parentNode;
    }
    return false;
  }

  addEventListener(type, fn, opts) {
    const capture = typeof opts === "boolean" ? opts : Boolean(opts?.capture);
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push({ fn, capture });
  }

  removeEventListener(type, fn, opts) {
    const capture = typeof opts === "boolean" ? opts : Boolean(opts?.capture);
    const arr = this.listeners.get(type);
    if (!arr) return;
    const idx = arr.findIndex((x) => x.fn === fn && x.capture === capture);
    if (idx >= 0) arr.splice(idx, 1);
  }

  dispatchEvent(ev) {
    const event = ev || { type: "" };
    try { if (!event.target) event.target = this; } catch (_e) {}
    try { event.currentTarget = this; } catch (_e) {}
    if (typeof event.preventDefault !== "function") {
      event.defaultPrevented = false;
      event.preventDefault = () => { event.defaultPrevented = true; };
    }
    if (typeof event.stopPropagation !== "function") {
      event._stopped = false;
      event.stopPropagation = () => { event._stopped = true; };
    }
    if (typeof event.stopImmediatePropagation !== "function") {
      event._stoppedImm = false;
      event.stopImmediatePropagation = () => {
        event._stopped = true;
        event._stoppedImm = true;
      };
    }

    const pathNodes = [];
    let cur = this;
    while (cur) {
      pathNodes.push(cur);
      cur = cur.parentNode;
    }
    if (globalThis.document && !pathNodes.includes(globalThis.document)) {
      pathNodes.push(globalThis.document);
    }
    if (globalThis.window && !pathNodes.includes(globalThis.window)) {
      pathNodes.push(globalThis.window);
    }

    // 1. Capture phase: window -> document -> ... -> parent
    for (let i = pathNodes.length - 1; i >= 1; i -= 1) {
      const node = pathNodes[i];
      const list = [...(node.listeners?.get?.(event.type) || [])].filter((x) => x.capture);
      for (const rec of list) {
        try { event.currentTarget = node; } catch (_e) {}
        rec.fn(event);
        if (event._stoppedImm) return !event.defaultPrevented;
      }
      if (event._stopped) return !event.defaultPrevented;
    }

    // 2. Target phase
    const targetList = [...(this.listeners.get(event.type) || [])];
    for (const rec of targetList) {
      try { event.currentTarget = this; } catch (_e) {}
      rec.fn(event);
      if (event._stoppedImm) return !event.defaultPrevented;
    }
    if (event._stopped) return !event.defaultPrevented;

    // 3. Bubble phase
    if (event.bubbles !== false) {
      for (let i = 1; i < pathNodes.length; i += 1) {
        const node = pathNodes[i];
        const list = [...(node.listeners?.get?.(event.type) || [])].filter((x) => !x.capture);
        for (const rec of list) {
          try { event.currentTarget = node; } catch (_e) {}
          rec.fn(event);
          if (event._stoppedImm) return !event.defaultPrevented;
        }
        if (event._stopped) return !event.defaultPrevented;
      }
    }
    return !event.defaultPrevented;
  }

  click() {
    if (this.disabled) return;
    this.dispatchEvent({ type: "click", target: this, bubbles: true });
  }

  focus() {
    this._focused = true;
    if (globalThis.document) globalThis.document.activeElement = this;
  }

  blur() {
    this._focused = false;
    if (globalThis.document?.activeElement === this) {
      globalThis.document.activeElement = globalThis.document.body;
    }
  }

  select() {}
  scrollIntoView() {}
  getBoundingClientRect() { return { ...this._rect }; }

  showModal() {
    this.open = true;
    this.setAttribute("open", "");
  }

  close(ret = "") {
    const wasOpen = this.open;
    this.returnValue = ret;
    this.open = false;
    this.removeAttribute("open");
    if (wasOpen) {
      this.dispatchEvent({ type: "close", target: this, bubbles: false });
    }
  }

  matches(selector) {
    const parts = String(selector || "").split(",").map((s) => s.trim()).filter(Boolean);
    return parts.some((sel) => matchComplexSelector(this, sel));
  }

  closest(selector) {
    let cur = this;
    while (cur) {
      if (cur.matches?.(selector)) return cur;
      cur = cur.parentNode;
    }
    return null;
  }

  querySelectorAll(selector) {
    const out = [];
    const walk = (node) => {
      for (const ch of node.children || []) {
        if (ch.matches?.(selector)) out.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return out;
  }

  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
}

function matchSimpleSelector(node, sel) {
  if (!node || !node.tagName || node.tagName.startsWith("#")) return false;
  let rem = sel.trim();
  if (!rem) return false;
  const tagMatch = rem.match(/^([a-zA-Z0-9_-]+)/);
  if (tagMatch) {
    if (node.tagName !== tagMatch[1].toUpperCase()) return false;
    rem = rem.slice(tagMatch[1].length);
  }
  while (rem.length > 0) {
    if (rem[0] === "#") {
      const m = rem.match(/^#([a-zA-Z0-9_-]+)/);
      if (!m || node.id !== m[1]) return false;
      rem = rem.slice(m[0].length);
    } else if (rem[0] === ".") {
      const m = rem.match(/^\.([a-zA-Z0-9_-]+)/);
      if (!m || !node.classList.contains(m[1])) return false;
      rem = rem.slice(m[0].length);
    } else if (rem[0] === "[") {
      const m = rem.match(/^\[([a-zA-Z0-9_-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]*)))?\]/);
      if (!m) return false;
      const attrName = m[1];
      const expected = m[2] ?? m[3] ?? m[4];
      const actual = node.getAttribute(attrName);
      if (attrName === "open") {
        if (!node.open) return false;
      } else if (attrName === "hidden") {
        if (!node.hidden && actual === null) return false;
      } else if (expected === undefined) {
        if (actual === null) return false;
      } else if (actual !== expected) {
        return false;
      }
      rem = rem.slice(m[0].length);
    } else {
      return false;
    }
  }
  return true;
}

function matchComplexSelector(node, selector) {
  const tokens = selector.trim().split(/\s+/).filter(Boolean);
  if (!tokens.length) return false;
  if (!matchSimpleSelector(node, tokens[tokens.length - 1])) return false;
  let cur = node.parentNode;
  for (let i = tokens.length - 2; i >= 0; i -= 1) {
    let found = false;
    while (cur) {
      if (matchSimpleSelector(cur, tokens[i])) {
        found = true;
        cur = cur.parentNode;
        break;
      }
      cur = cur.parentNode;
    }
    if (!found) return false;
  }
  return true;
}

export function setupDomEnv({ platform = "MacIntel", innerWidth = 1280, innerHeight = 800 } = {}) {
  const storageMap = new Map();
  const docEl = new MockNode("html");
  const head = new MockNode("head");
  const body = new MockNode("body");
  docEl.appendChild(head);
  docEl.appendChild(body);

  // Global modal & toast container matching static/index.html
  const modal = new MockNode("dialog");
  modal.setAttribute("id", "global-modal");
  const modalTitle = new MockNode("h3");
  modalTitle.setAttribute("id", "global-modal-title");
  const modalBody = new MockNode("div");
  modalBody.setAttribute("id", "global-modal-body");
  const modalFooter = new MockNode("div");
  modalFooter.setAttribute("id", "global-modal-footer");
  const modalClose = new MockNode("button");
  modalClose.setAttribute("id", "global-modal-close");
  modal.appendChild(modalTitle);
  modal.appendChild(modalBody);
  modal.appendChild(modalFooter);
  modal.appendChild(modalClose);
  body.appendChild(modal);

  const toastContainer = new MockNode("div");
  toastContainer.setAttribute("id", "toast-root");
  body.appendChild(toastContainer);

  const docListeners = new Map();
  const winListeners = new Map();
  const copiedTexts = [];

  const documentObj = {
    documentElement: docEl,
    head,
    body,
    activeElement: body,
    listeners: docListeners,
    createElement: (tag) => new MockNode(tag),
    createElementNS: (_ns, tag) => new MockNode(tag),
    createTextNode: (t) => Object.assign(new MockNode("#text"), { _textContent: String(t) }),
    createDocumentFragment: () => new MockNode("#document-fragment"),
    getElementById: (id) => docEl.querySelector(`#${id}`),
    querySelector: (sel) => docEl.querySelector(sel),
    querySelectorAll: (sel) => docEl.querySelectorAll(sel),
    addEventListener(type, fn, opts) {
      const capture = typeof opts === "boolean" ? opts : Boolean(opts?.capture);
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push({ fn, capture });
    },
    removeEventListener(type, fn, opts) {
      const capture = typeof opts === "boolean" ? opts : Boolean(opts?.capture);
      const arr = docListeners.get(type);
      if (!arr) return;
      const idx = arr.findIndex((x) => x.fn === fn && x.capture === capture);
      if (idx >= 0) arr.splice(idx, 1);
    },
    dispatchEvent(ev) {
      return body.dispatchEvent(ev);
    },
  };

  const windowObj = {
    document: documentObj,
    innerWidth,
    innerHeight,
    listeners: winListeners,
    addEventListener(type, fn, opts) {
      const capture = typeof opts === "boolean" ? opts : Boolean(opts?.capture);
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push({ fn, capture });
    },
    removeEventListener(type, fn, opts) {
      const capture = typeof opts === "boolean" ? opts : Boolean(opts?.capture);
      const arr = winListeners.get(type);
      if (!arr) return;
      const idx = arr.findIndex((x) => x.fn === fn && x.capture === capture);
      if (idx >= 0) arr.splice(idx, 1);
    },
    dispatchEvent(ev) {
      const target = ev.target && ev.target !== windowObj ? ev.target : body;
      return target.dispatchEvent(ev);
    },
    URL: {
      createObjectURL: () => "blob:mock",
      revokeObjectURL: () => {},
    },
  };

  globalThis.Node = MockNode;
  globalThis.HTMLElement = MockNode;
  globalThis.HTMLDialogElement = MockNode;
  globalThis.document = documentObj;
  globalThis.window = windowObj;
  globalThis.localStorage = {
    getItem: (k) => (storageMap.has(String(k)) ? storageMap.get(String(k)) : null),
    setItem: (k, v) => storageMap.set(String(k), String(v)),
    removeItem: (k) => storageMap.delete(String(k)),
    clear: () => storageMap.clear(),
  };
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: {
      platform,
      userAgent: platform.includes("Mac") ? "Mozilla/5.0 (Macintosh)" : "Mozilla/5.0 (Windows NT 10.0)",
      clipboard: {
        writeText: async (t) => { copiedTexts.push(String(t)); },
        readText: async () => "",
      },
    },
  });
  globalThis.requestAnimationFrame = (fn) => { fn(); return 1; };

  function makeKeyEvent(opts = {}) {
    const ev = {
      type: "keydown",
      key: opts.key || "",
      code: opts.code || "",
      metaKey: Boolean(opts.metaKey),
      ctrlKey: Boolean(opts.ctrlKey),
      altKey: Boolean(opts.altKey),
      shiftKey: Boolean(opts.shiftKey),
      isComposing: Boolean(opts.isComposing),
      keyCode: opts.keyCode || 0,
      target: opts.target || documentObj.activeElement || body,
      bubbles: true,
      defaultPrevented: false,
      _stopped: false,
      _stoppedImm: false,
      preventDefault() { this.defaultPrevented = true; },
      stopPropagation() { this._stopped = true; },
      stopImmediatePropagation() { this._stopped = true; this._stoppedImm = true; },
    };
    return ev;
  }

  function fireKey(opts = {}) {
    const ev = makeKeyEvent(opts);
    const target = ev.target || body;
    target.dispatchEvent(ev);
    return ev;
  }

  function getToasts() {
    return toastContainer.children.map((n) => n.textContent);
  }

  function clearToasts() {
    toastContainer.replaceChildren();
  }

  return {
    documentObj,
    windowObj,
    body,
    modal,
    modalTitle,
    modalBody,
    modalFooter,
    toastContainer,
    copiedTexts,
    storageMap,
    makeKeyEvent,
    fireKey,
    getToasts,
    clearToasts,
  };
}
"""


def _run_node_test(test_body: str, marker: str, timeout: int = 30) -> str:
    """运行基于 ES Modules + MockNode 的 Node.js 行为验证脚本并校验成功标记."""
    if not shutil.which("node"):
        raise unittest.SkipTest("Node.js 未安装，跳过前端运行时测试")
    script = _SHARED_NODE_DOM_HARNESS + "\n" + test_body + "\nprocess.exit(0);\n"
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script, str(REPO_ROOT)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )
    if proc.returncode != 0 or marker not in proc.stdout:
        raise AssertionError(
            f"Node.js 测试失败 (rc={proc.returncode}, marker={marker}):\n"
            f"--- STDOUT ---\n{proc.stdout}\n--- STDERR ---\n{proc.stderr}"
        )
    return proc.stdout


class TestShortcutsAndTreeUX(unittest.TestCase):
    """覆盖全局快捷键、撤销确认、毛玻璃右键菜单、Excel 批量粘贴与全视图接入的端到端测试."""

    def test_01_undo_manager_push_merge_modal_confirm_cancel_redo_and_errors(self) -> None:
        """1. UndoManager / undoHub: push、mergeKey 合并、作用域隔离、确认弹窗 DOM、取消/确认、redo 与错误保护."""
        body = r"""
const env = setupDomEnv({ platform: "MacIntel" });
const { UndoManager } = await imp("static/js/core/undo_hub.js");

const mgr = new UndoManager();
const events = [];
const unsub = mgr.subscribe((ev) => events.push(ev.reason));

// 1. 空栈撤销提示
env.clearToasts();
const emptyRes = await mgr.requestUndo("explorer");
assertEq(emptyRes, false, "empty undo returns false");
assert(env.getToasts().some((t) => t.includes("当前没有可撤销的操作")), "empty toast shown");

// 2. 作用域隔离与 mergeKey 合并（保留最早 before/undo，更新最新 after/redo）
let val = "v0";
mgr.push({
  scopeAppId: "explorer",
  scopeLabel: "数据探查",
  title: "编辑单元格",
  details: [{ label: "行 #1 · 列 amt", before: "v0", after: "v1", tone: "accent" }],
  mergeKey: "cell:1:amt",
  mergeWindowMs: 5000,
  undo: async () => { val = "v0"; },
  redo: async () => { val = "v1"; },
});
val = "v1";

mgr.push({
  scopeAppId: "explorer",
  scopeLabel: "数据探查",
  title: "编辑单元格",
  details: [{ label: "行 #1 · 列 amt", before: "v1", after: "v2", tone: "accent" }],
  mergeKey: "cell:1:amt",
  mergeWindowMs: 5000,
  undo: async () => { val = "v1"; },
  redo: async () => { val = "v2"; },
});
val = "v2";

assertEq(mgr.getHistory("explorer").length, 1, "mergeKey merged into 1 entry");
assertEq(mgr.peek("explorer").details[0].before, "v0", "merged preserves earliest before");
assertEq(mgr.peek("explorer").details[0].after, "v2", "merged keeps latest after");
assertEq(mgr.peek("standard"), null, "other scope isolated from explorer");

// 全局记录（scopeAppId=null）对任意应用可见
let globalFlag = "after";
mgr.push({
  scopeAppId: null,
  scopeLabel: "全局",
  title: "全局操作",
  details: ["全局项"],
  undo: async () => { globalFlag = "before"; },
});
assertEq(mgr.peek("standard").title, "全局操作", "null scope visible to standard");

// 3. requestUndo 确认弹窗 DOM 检查：取消不执行 undo 且保留栈
const cancelPromise = mgr.requestUndo("explorer");
assert(env.modal.open, "undo confirm modal opened");
assertEq(env.modalTitle.textContent, "确认撤销操作", "modal title");
assert(env.modalBody.querySelector(".undo-confirm-scope")?.textContent === "全局", "scope pill rendered");
const cancelBtn = env.modalFooter.querySelectorAll("button").find((b) => b.textContent.includes("取消"));
assert(cancelBtn, "cancel button exists");
cancelBtn.click();
const cancelOk = await cancelPromise;
assertEq(cancelOk, false, "cancel returns false");
assertEq(globalFlag, "after", "state untouched on cancel");
assertEq(mgr.peek("explorer").title, "全局操作", "entry still on stack after cancel");

// 4. 确认撤销全局项，再确认撤销 explorer 合并项并检查 before/after DOM 芯片
const confirmGlobal = mgr.requestUndo("standard");
env.modalFooter.querySelectorAll("button").find((b) => b.textContent.includes("确认撤销")).click();
assertEq(await confirmGlobal, true, "confirm global undo succeeded");
assertEq(globalFlag, "before", "global undo executed");

env.clearToasts();
const confirmExplorer = mgr.requestUndo("explorer");
assert(env.modal.open, "explorer modal opened");
assertEq(env.modalBody.querySelector(".undo-confirm-scope")?.textContent, "数据探查", "explorer scope pill");
assertEq(env.modalBody.querySelector(".undo-confirm-title")?.textContent, "编辑单元格", "undo title");
assertEq(env.modalBody.querySelector(".undo-confirm-item-label")?.textContent, "行 #1 · 列 amt", "detail label");
assertEq(env.modalBody.querySelector(".undo-confirm-before")?.textContent, "v0", "before chip");
assertEq(env.modalBody.querySelector(".undo-confirm-after")?.textContent, "v2", "after chip");
const okBtn = env.modalFooter.querySelectorAll("button").find((b) => b.textContent.includes("确认撤销"));
okBtn.click();
assertEq(await confirmExplorer, true, "confirm explorer undo returns true");
assertEq(val, "v0", "earliest undo restored v0");
assert(env.getToasts().some((t) => t.includes("已撤销：编辑单元格")), "undo success toast");
assert(mgr.peekRedo("explorer"), "pushed to redo stack");

// 5. requestRedo 重做并压回撤销栈
env.clearToasts();
assertEq(await mgr.requestRedo("explorer"), true, "redo returned true");
assertEq(val, "v2", "latest redo restored v2");
assert(env.getToasts().some((t) => t.includes("已重做：编辑单元格")), "redo success toast");
assertEq(mgr.peekRedo("explorer"), null, "redo stack empty after redo");
assert(mgr.peek("explorer"), "back on undo stack");

// 6. undo 执行抛错时保留在撤销栈顶部
mgr.push({
  scopeAppId: "settings",
  scopeLabel: "系统配置",
  title: "失败测试",
  details: ["项1"],
  undo: async () => { throw new Error("network timeout"); },
});
env.clearToasts();
const errPromise = mgr.requestUndo("settings");
env.modalFooter.querySelectorAll("button").find((b) => b.textContent.includes("确认撤销")).click();
assertEq(await errPromise, false, "failed undo returns false");
assert(mgr.peek("settings")?.title === "失败测试", "failed undo stays on stack");
assert(env.getToasts().some((t) => t.includes("撤销失败：network timeout")), "error toast shown");

// 7. clearScope & clearAll
mgr.clearScope("explorer");
assertEq(mgr.peek("explorer"), null, "explorer cleared");
assert(mgr.peek("settings"), "settings preserved after clearScope(explorer)");
mgr.clearAll();
assertEq(mgr.getHistory("*").length, 0, "clearAll emptied stack");
unsub();
assert(events.includes("merge") && events.includes("undo") && events.includes("redo"), "subscribers notified");
console.log("UNDO_TESTS_OK");
"""
        _run_node_test(body, "UNDO_TESTS_OK")

    def test_02_shortcut_hub_bindings_editable_protection_and_esc_cascade(self) -> None:
        """2. ShortcutHub: Mac/Win 键帽、输入保护、Mod+S/Z/B/Enter、Alt 导航与完整 10 层 Esc 级联."""
        body = r"""
const env = setupDomEnv({ platform: "MacIntel" });
const { ShortcutHub, formatShortcutKeys, isEditableTarget } = await imp("static/js/core/shortcut_hub.js");
const { undoHub } = await imp("static/js/core/undo_hub.js");

// 1. Mac vs Win 键帽格式化
assertEq(formatShortcutKeys("Mod+Shift+Z", true).join(" "), "⌘ ⇧ Z", "Mac keycaps");
assertEq(formatShortcutKeys("Mod+Shift+Z", false).join(" "), "Ctrl Shift Z", "Win keycaps");
assertEq(formatShortcutKeys("Alt+Enter", true).join(" "), "⌥ ↵", "Mac Alt+Enter");
assertEq(formatShortcutKeys("Alt+Enter", false).join(" "), "Alt Enter", "Win Alt+Enter");

// 2. isEditableTarget 区分文本输入框与非文本控件
const textIn = new MockNode("input"); textIn.type = "text";
const searchIn = new MockNode("input"); searchIn.type = "search";
const chkIn = new MockNode("input"); chkIn.type = "checkbox";
const area = new MockNode("textarea");
const btn = new MockNode("button");
const ce = new MockNode("div"); ce.setAttribute("contenteditable", "true");
assertEq(isEditableTarget(textIn), true, "text input editable");
assertEq(isEditableTarget(searchIn), true, "search input editable");
assertEq(isEditableTarget(area), true, "textarea editable");
assertEq(isEditableTarget(ce), true, "contenteditable editable");
assertEq(isEditableTarget(chkIn), false, "checkbox not editable");
assertEq(isEditableTarget(btn), false, "button not editable");

// 3. 挂载 Mac Hub 并测试全套绑定与 Esc 10 级级联
const state = {
  authorized: true,
  activeApp: "explorer",
  maximized: true,
  minimized: [],
  openedApps: [],
  hudOpen: false,
  ctxOpen: false,
  sysMenuOpen: false,
  spotlightCount: 0,
  sidebarToggles: 0,
  themeCycles: 0,
  saveCalls: 0,
  runCalls: 0,
  refreshCalls: 0,
  searchCalls: 0,
  escStepsLeft: 1,
  inlineEscCalled: 0,
};

const activeInst = {
  async onShortcutSave() {
    state.saveCalls += 1;
    return { saved: true, message: "自定义保存成功" };
  },
  onShortcutEscape() {
    if (env.documentObj.activeElement?.dataset?.inlineEditor === "1") {
      state.inlineEscCalled += 1;
      return true;
    }
    if (state.escStepsLeft > 0) {
      state.escStepsLeft -= 1;
      return true;
    }
    return false;
  },
  onShortcutRun() {
    state.runCalls += 1;
    return true;
  },
  onShortcutFocusSearch() {
    state.searchCalls += 1;
    return true;
  },
  onShortcutRefresh() {
    state.refreshCalls += 1;
    return true;
  },
  getShortcutHints() {
    return [{ combo: "Mod+Enter", label: "执行当前查询" }];
  },
};

const hub = new ShortcutHub({ isMac: true });
hub.attach({
  isAuthorized: () => state.authorized,
  getActiveAppId: () => state.activeApp,
  getActiveInstance: () => activeInst,
  getAppTitle: (id) => ({ explorer: "数据探查", standard: "数据标准" }[id] || id),
  getDesktopApps: () => [{ id: "explorer" }, { id: "standard" }, { id: "comparator" }],
  openApp: (id) => { state.openedApps.push(id); state.activeApp = id; },
  minimizeApp: (id) => { state.minimized.push(id); state.activeApp = null; },
  toggleMaximize: () => { state.maximized = !state.maximized; },
  isAppMaximized: () => state.maximized,
  isSystemMenuOpen: () => state.sysMenuOpen,
  closeSystemMenu: () => { state.sysMenuOpen = false; },
  toggleSpotlight: () => { state.spotlightCount += 1; },
  toggleShortcutHud: () => { state.hudOpen = !state.hudOpen; },
  isShortcutHudOpen: () => state.hudOpen,
  closeShortcutHud: () => { state.hudOpen = false; },
  toggleActiveSidebar: () => { state.sidebarToggles += 1; return true; },
  cycleTheme: () => { state.themeCycles += 1; },
});
hub.registerOverlay({ id: "context-menu", priority: 100, isOpen: () => state.ctxOpen, close: () => { state.ctxOpen = false; } });
hub.registerOverlay({ id: "shortcut-hud", priority: 90, isOpen: () => state.hudOpen, close: () => { state.hudOpen = false; } });

// F1 / Mod+/ / ? 开关 HUD（且打开 HUD 时自动关闭其他非 HUD 浮层如 context-menu）
state.ctxOpen = true;
const evF1 = env.fireKey({ key: "F1", code: "F1" });
assert(evF1.defaultPrevented, "F1 prevents default browser help");
assertEq(state.hudOpen, true, "F1 opened HUD");
assertEq(state.ctxOpen, false, "opening HUD closed open context menu");

env.fireKey({ key: "/", code: "Slash", metaKey: true });
assertEq(state.hudOpen, false, "Mod+/ closed HUD");

env.fireKey({ key: "?", code: "Slash", shiftKey: true });
assertEq(state.hudOpen, true, "? outside input opened HUD");
env.fireKey({ key: "F1", code: "F1" });
assertEq(state.hudOpen, false, "F1 toggled HUD closed");

// Mod+S 在输入框内同样阻断 Save HTML 并触发视图 onShortcutSave
env.body.appendChild(textIn);
textIn.focus();
env.clearToasts();
const evSave = env.fireKey({ key: "s", code: "KeyS", metaKey: true, target: textIn });
assert(evSave.defaultPrevented, "Mod+S prevented default");
await new Promise((r) => setTimeout(r, 10));
assertEq(state.saveCalls, 1, "onShortcutSave invoked");
assert(env.getToasts().some((t) => t.includes("自定义保存成功")), "save message toasted");

// Mod+S 在带 [data-shortcut-modal-save="1"] 的打开 dialog 中直接触发弹窗保存按钮
let modalSaveClicked = 0;
const modalSaveBtn = new MockNode("button");
modalSaveBtn.dataset.shortcutModalSave = "1";
modalSaveBtn.addEventListener("click", () => { modalSaveClicked += 1; });
env.modalFooter.appendChild(modalSaveBtn);
env.modal.showModal();
env.fireKey({ key: "s", code: "KeyS", metaKey: true, target: textIn });
await new Promise((r) => setTimeout(r, 10));
assertEq(modalSaveClicked, 1, "Mod+S clicked open modal shortcut save button");
assertEq(state.saveCalls, 1, "underlying view save not double-called while modal open");
env.modal.close("done");
modalSaveBtn.remove();

// Mod+Z 在可编辑文本框内绝不劫持浏览器原生撤销，在外部才唤起 undoHub
undoHub.clearAll();
let businessVal = "after";
undoHub.push({
  scopeAppId: "explorer",
  scopeLabel: "数据探查",
  title: "测试业务操作",
  details: [{ label: "字段 A", before: "before", after: "after" }],
  undo: async () => { businessVal = "before"; },
  redo: async () => { businessVal = "after"; },
});
const evUndoInText = env.fireKey({ key: "z", code: "KeyZ", metaKey: true, target: textIn });
assertEq(evUndoInText.defaultPrevented, false, "Mod+Z NOT intercepted inside text input");
assertEq(env.modal.open, false, "undo modal NOT opened inside text input");

textIn.blur();
const evUndoOut = env.fireKey({ key: "z", code: "KeyZ", metaKey: true, target: env.body });
assertEq(evUndoOut.defaultPrevented, true, "Mod+Z intercepted outside input");
assertEq(env.modal.open, true, "undo modal opened outside input");
env.modalFooter.querySelectorAll("button").find((b) => b.textContent.includes("确认撤销")).click();
await new Promise((r) => setTimeout(r, 10));
assertEq(businessVal, "before", "undo executed via Mod+Z");

// Mod+Shift+Z 重做
env.fireKey({ key: "z", code: "KeyZ", metaKey: true, shiftKey: true, target: env.body });
await new Promise((r) => setTimeout(r, 10));
assertEq(businessVal, "after", "redo executed via Mod+Shift+Z");

// Mod+B / Mod+K / Mod+Enter / / / Mod+F / Alt+2 (macOS Option e.code fallback) / Alt+R / Alt+Shift+F / Mod+Shift+D
env.fireKey({ key: "b", code: "KeyB", metaKey: true });
assertEq(state.sidebarToggles, 1, "Mod+B toggled sidebar");
env.fireKey({ key: "k", code: "KeyK", metaKey: true });
assertEq(state.spotlightCount, 1, "Mod+K toggled spotlight");
env.fireKey({ key: "Enter", code: "Enter", metaKey: true });
assertEq(state.runCalls, 1, "Mod+Enter invoked onShortcutRun");
env.fireKey({ key: "/", code: "Slash" });
env.fireKey({ key: "f", code: "KeyF", metaKey: true });
assertEq(state.searchCalls, 2, "/ and Mod+F focused search");
env.fireKey({ key: "r", code: "KeyR", altKey: true });
assertEq(state.refreshCalls, 1, "Alt+R refreshed view");
env.fireKey({ key: "d", code: "KeyD", metaKey: true, shiftKey: true });
assertEq(state.themeCycles, 1, "Mod+Shift+D cycled theme");
env.fireKey({ key: "™", code: "Digit2", altKey: true });
assertEq(state.activeApp, "standard", "Alt+2 switched Dock app via Digit2 fallback");
state.activeApp = "explorer";
env.fireKey({ key: "Ï", code: "KeyF", altKey: true, shiftKey: true });
assertEq(state.maximized, false, "Alt+Shift+F toggled maximize off");
state.maximized = true;

// 完整 10 层 Esc 优先级级联验证！
// L1: IME composing -> 放行
state.ctxOpen = true;
env.fireKey({ key: "Escape", isComposing: true });
assertEq(state.ctxOpen, true, "Esc ignored during IME composing");

// L2: ContextMenu (100) 优先于 ShortcutHUD (90)
state.hudOpen = true;
env.fireKey({ key: "Escape" });
assertEq(state.ctxOpen, false, "Esc closed ContextMenu first");
assertEq(state.hudOpen, true, "ShortcutHUD still open after first Esc");

// L3: ShortcutHUD (90)
env.fireKey({ key: "Escape" });
assertEq(state.hudOpen, false, "Esc closed ShortcutHUD second");

// L4: 原生 <dialog open> 放行，不触发底层 SystemMenu / 视图 / 最小化
state.sysMenuOpen = true;
env.modal.showModal();
const evDlgEsc = env.fireKey({ key: "Escape" });
assertEq(evDlgEsc.defaultPrevented, false, "Esc passes to open native dialog");
assertEq(state.sysMenuOpen, true, "SystemMenu untouched while dialog open");
env.modal.close("esc");

// L5: SystemMenu 打开 -> 仅收起 SystemMenu
env.fireKey({ key: "Escape" });
assertEq(state.sysMenuOpen, false, "Esc closed SystemMenu");
assertEq(state.escStepsLeft, 1, "view not stepped back while closing SystemMenu");

// L6: 行内编辑器 [data-inline-editor="1"] -> 先交由视图 onShortcutEscape
const inlineIn = new MockNode("input");
inlineIn.type = "text";
inlineIn.dataset.inlineEditor = "1";
env.body.appendChild(inlineIn);
inlineIn.focus();
env.fireKey({ key: "Escape", target: inlineIn });
assertEq(state.inlineEscCalled, 1, "Esc routed inline editor to onShortcutEscape");
inlineIn.blur();

// L7: 搜索框有内容先清空（触发 input 事件），不退层
let clearedByInputEvent = 0;
searchIn.value = "t_order";
searchIn.addEventListener("input", () => { clearedByInputEvent += 1; });
env.body.appendChild(searchIn);
searchIn.focus();
env.fireKey({ key: "Escape", target: searchIn });
assertEq(searchIn.value, "", "Esc cleared search input");
assertEq(clearedByInputEvent, 1, "clearing search dispatched input event");
assertEq(state.escStepsLeft, 1, "view not stepped back when clearing search");
searchIn.blur();

// L8: 普通输入框先失焦，不退层
textIn.focus();
env.fireKey({ key: "Escape", target: textIn });
assertEq(env.documentObj.activeElement, env.body, "Esc blurred generic text input");
assertEq(state.escStepsLeft, 1, "view not stepped back when blurring input");

// L9: 活动视图 onShortcutEscape 退一层
env.fireKey({ key: "Escape", target: env.body });
assertEq(state.escStepsLeft, 0, "Esc invoked view onShortcutEscape");
assertEq(state.maximized, true, "still maximized while view consumed Esc");

// L10a: 视图根层级 + 全屏最大化 -> 先退出全屏
env.fireKey({ key: "Escape", target: env.body });
assertEq(state.maximized, false, "Esc exited fullscreen maximize first");
assertEq(state.activeApp, "explorer", "not minimized yet");

// L10b: 非全屏根层级 -> 最小化至 Dock + Toast
env.clearToasts();
env.fireKey({ key: "Escape", target: env.body });
assertEq(state.activeApp, null, "Esc minimized app to Dock");
assertEq(state.minimized[0], "explorer", "minimizeApp called for explorer");
assert(env.getToasts().some((t) => t.includes("已缩略「数据探查」至 Dock")), "minimize toast shown");

// Alt+M 最小化
state.activeApp = "standard";
env.clearToasts();
env.fireKey({ key: "m", code: "KeyM", altKey: true });
assertEq(state.minimized[1], "standard", "Alt+M minimized standard");

// Win 平台 Ctrl+Y 重做校验
hub.detach();
const winHub = new ShortcutHub({ isMac: false });
let winRedoCount = 0;
undoHub.clearAll();
undoHub.push({
  scopeAppId: "standard",
  scopeLabel: "数据标准",
  title: "Win撤销测试",
  details: ["项1"],
  undo: async () => {},
  redo: async () => { winRedoCount += 1; },
});
await undoHub.requestUndo("standard", { skipConfirm: true });
winHub.attach({ isAuthorized: () => true, getActiveAppId: () => "standard" });
env.fireKey({ key: "y", code: "KeyY", ctrlKey: true, target: env.body });
await new Promise((r) => setTimeout(r, 10));
assertEq(winRedoCount, 1, "Win Ctrl+Y triggered redo");
winHub.detach();

console.log("SHORTCUT_HUB_TESTS_OK");
"""
        _run_node_test(body, "SHORTCUT_HUB_TESTS_OK")

    def test_03_shortcut_hud_and_context_menu_behaviors(self) -> None:
        """3 & 4. ShortcutHUD + ContextMenu: 实时过滤、上下文高亮、点击执行、视口防裁切、键盘导航与锚点高亮."""
        body = r"""
const env = setupDomEnv({ platform: "MacIntel", innerWidth: 1024, innerHeight: 700 });
const { shortcutHub } = await imp("static/js/core/shortcut_hub.js");
const { ShortcutHUD } = await imp("static/js/ui/shortcut_hud.js");
const { ContextMenu } = await imp("static/js/ui/context_menu.js");
const { store } = await imp("static/js/core/state.js");

let customRunCount = 0;
const activeInst = {
  getShortcutHints() {
    return [{ combo: "Mod+Enter", label: "执行本页核心操作" }];
  },
};

store.state.activeApp = "explorer";
shortcutHub.attach({
  isAuthorized: () => true,
  getActiveAppId: () => store.state.activeApp,
  getActiveInstance: () => activeInst,
  getAppTitle: (id) => (id === "explorer" ? "数据探查" : id),
});
const disposeCustom = shortcutHub.register({
  id: "test.explorer.custom",
  combo: "Mod+Shift+E",
  label: "导出当前结果集",
  category: "当前页面",
  scope: "explorer",
  handler: () => { customRunCount += 1; },
});

// --- ShortcutHUD ---
const hud = new ShortcutHUD();
assertEq(hud.isOpen(), false, "HUD initially closed");
hud.open();
assertEq(hud.isOpen(), true, "HUD opened");
assertEq(hud._scopePillEl.textContent, "数据探查", "HUD shows active app title pill");
const highlightGroup = hud._bodyEl.querySelector(".shortcut-hud-group.is-highlight");
assert(highlightGroup, "HUD renders highlight context group");
assert(highlightGroup.textContent.includes("执行本页核心操作"), "HUD includes view hints");
assert(highlightGroup.textContent.includes("导出当前结果集"), "HUD includes scoped binding");
assert(hud._footerEl.textContent.includes("F1 · ⌘ / · Esc 关闭"), "HUD footer avoids awkward double slash");
assert(!hud._footerEl.textContent.includes("/ /"), "HUD footer has no double slash");

// 实时过滤
hud._searchInput.value = "导出当前结果";
hud._searchInput.dispatchEvent({ type: "input", target: hud._searchInput, bubbles: true });
const actionRows = hud._bodyEl.querySelectorAll(".shortcut-hud-row.is-actionable");
assertEq(actionRows.length, 1, "filter narrowed to 1 actionable row");
actionRows[0].click();
assertEq(hud.isOpen(), false, "clicking actionable row closes HUD");
assertEq(customRunCount, 1, "clicking actionable row triggered handler");

// 过滤无结果展示空态 & 点击 backdrop 关闭
hud.open();
hud._searchInput.value = "zzzz_not_found_xyz";
hud._searchInput.dispatchEvent({ type: "input", target: hud._searchInput, bubbles: true });
assert(hud._bodyEl.querySelector(".shortcut-hud-empty"), "empty state rendered on no match");
hud._backdropEl.click();
assertEq(hud.isOpen(), false, "clicking backdrop closes HUD");

// --- ContextMenu ---
const cm = new ContextMenu({ overlayId: "test-ctx-menu", registerOverlay: true });
const anchor = env.documentObj.createElement("div");
anchor.className = "tree-node-row";
env.body.appendChild(anchor);

const clicked = [];
let closeCallbackCount = 0;
const opened = cm.open({
  x: 990,
  y: 660,
  title: "dwd.t_orders",
  anchorEl: anchor,
  onClose: () => { closeCallbackCount += 1; },
  items: [
    { label: "预览数据", icon: "table", onClick: () => clicked.push("preview") },
    { label: "禁用项", icon: "stop", disabled: true, onClick: () => clicked.push("disabled") },
    { type: "divider" },
    { label: "复制表名", icon: "copy", shortcut: "⌘C", onClick: () => clicked.push("copy") },
  ],
});
assertEq(opened, true, "contextMenu opened");
assertEq(cm.isOpen(), true, "isOpen true");
assert(anchor.classList.contains("is-context-target"), "anchorEl marked with is-context-target");

// 视口边缘防裁切（menuW=220, menuH=180, viewport=1024x700, margin=10）
const menuEl = cm.getElement();
const leftPx = parseInt(menuEl.style.left, 10);
const topPx = parseInt(menuEl.style.top, 10);
assert(leftPx + 220 <= 1024 - 10, `left clamped (${leftPx})`);
assert(topPx + 180 <= 700 - 10, `top clamped (${topPx})`);

// 键盘导航：ArrowDown -> 第0项，再 ArrowDown -> 跳过 disabled 到第1可用项，Enter 触发
env.fireKey({ key: "ArrowDown" });
assert(cm._itemEntries[0].el.classList.contains("is-active"), "first item active");
env.fireKey({ key: "ArrowDown" });
assert(cm._itemEntries[1].el.classList.contains("is-active"), "skipped disabled item to second actionable");
env.fireKey({ key: "Enter" });
assertEq(cm.isOpen(), false, "Enter closed menu");
assertEq(clicked.join(","), "copy", "Enter invoked active item");
assert(!anchor.classList.contains("is-context-target"), "is-context-target removed on close");
assertEq(closeCallbackCount, 1, "onClose fired once");

// 优先级联动：同时打开 HUD (90) 与 ContextMenu (100)，Esc 先关 ContextMenu 再关 HUD
hud.open();
cm.open({ x: 50, y: 50, items: [{ label: "操作A", onClick: () => {} }] });
assert(hud.isOpen() && cm.isOpen(), "both HUD and ContextMenu open");
env.fireKey({ key: "Escape" });
assertEq(cm.isOpen(), false, "first Esc closed ContextMenu (priority 100)");
assertEq(hud.isOpen(), true, "HUD (priority 90) stayed open");
env.fireKey({ key: "Escape" });
assertEq(hud.isOpen(), false, "second Esc closed HUD");

disposeCustom();
hud.destroy();
shortcutHub.detach();
console.log("HUD_AND_CONTEXT_MENU_OK");
"""
        _run_node_test(body, "HUD_AND_CONTEXT_MENU_OK")

    def test_04_table_paste_parser_formats_and_matching(self) -> None:
        """5. TablePasteParser: Excel 单/双/三列、引号/方括号、中英文分隔符、表头跳过、去重、同名与忽略 Schema 匹配."""
        body = r"""
const {
  isMultiTablePasteText,
  parseTablePasteList,
  matchPastedTables,
} = await imp("static/js/core/table_paste_parser.js");

// isMultiTablePasteText
assertEq(isMultiTablePasteText("t_orders"), false, "single word not multi-paste");
assertEq(isMultiTablePasteText("t_orders\n"), false, "single cell with trailing newline not multi-paste");
assertEq(isMultiTablePasteText("t_orders\nt_users"), true, "two lines is multi-paste");
assertEq(isMultiTablePasteText("dwd\tt_orders"), true, "TSV 2-col is multi-paste");
assertEq(isMultiTablePasteText("t_a, t_b"), true, "comma list is multi-paste");
assertEq(isMultiTablePasteText("t_a、t_b；t_c"), true, "CJK separators is multi-paste");

// parseTablePasteList: Excel 1-col + 表头 + 注释 + 去重
const p1 = parseTablePasteList(`表名
-- 注释行
t_orders
T_ORDERS
"dwd"."t_cust"
\`ods\`.\`t_pay\`
[dbo].[t_log]
prod.dws.t_fact_sale // 行尾注释
`);
assertEq(p1.skippedHeaders.length, 1, "skipped Chinese header");
assertEq(p1.entries.length, 5, "deduped 5 entries");
assertEq(p1.entries[0].table, "t_orders", "bare table");
assertEq(p1.entries[1].schema + "." + p1.entries[1].table, "dwd.t_cust", "double-quoted");
assertEq(p1.entries[2].schema + "." + p1.entries[2].table, "ods.t_pay", "backtick-quoted");
assertEq(p1.entries[3].schema + "." + p1.entries[3].table, "dbo.t_log", "bracket-quoted");
assertEq(p1.entries[4].schema + "." + p1.entries[4].table, "dws.t_fact_sale", "3-part catalog.schema.table");

// Excel 2-col (schema\ttable) & 3-col (序号 + schema + table / 表名 + 中文备注)
const p2 = parseTablePasteList(`序号\t模式\t表名\t中文注释
1\tdwd\tt_order_hdr\t订单主表
2\tdwd\tt_order_dtl\t订单明细
3\tt_acct_bal\t账户余额宽表
`);
assertEq(p2.skippedHeaders.length, 1, "skipped TSV multi-column header");
assertEq(p2.entries.length, 3, "parsed 3 rows");
assertEq(p2.entries[0].normalized, "dwd.t_order_hdr", "3-col with row index -> schema.table");
assertEq(p2.entries[2].schema, "", "table + CJK comment -> bare table");
assertEq(p2.entries[2].table, "t_acct_bal", "extracted table before CJK comment");

// 逗号 / 分号 / 中文顿号清单
const p3 = parseTablePasteList("table_name\nt_a, t_b；t_c、t_d; t_A");
assertEq(p3.skippedHeaders.length, 1, "skipped table_name header");
assertEq(p3.entries.length, 4, "4 unique entries from mixed delimiters");

// matchPastedTables: 精确 + 裸表名 + 跨模式同名 ambiguous + in_ignored_schema + not_found
const catalog = [
  { schema_name: "dwd", table_name: "t_orders" },
  { schema_name: "dwd", table_name: "t_common" },
  { schema_name: "ods", table_name: "t_common" },
  { schema_name: "tmp_old", table_name: "t_archived" },
  { schema_name: "dws", table_name: "t_kpi" },
];
const parsedForMatch = parseTablePasteList("dwd.t_orders\nt_kpi\nt_common\nt_archived\ntmp_old.t_archived\nt_ghost");
const m = matchPastedTables(parsedForMatch.entries, catalog, { ignoredSchemas: ["tmp_old"] });
assertEq(m.matched.length, 4, "matched exact + bare + 2 ambiguous hits");
assertEq(m.ambiguous.length, 1, "1 ambiguous bare table");
assertEq(m.ambiguous[0].table, "t_common", "ambiguous table name");
assertEq(m.ambiguous[0].matches.length, 2, "matched across dwd & ods");

const ignoredHits = m.unmatched.filter((u) => u.reason === "in_ignored_schema");
assertEq(ignoredHits.length, 2, "both bare and qualified ignored hits flagged");
assertEq(ignoredHits[0].ignoredSchema, "tmp_old", "reported ignoredSchema");
const missingHits = m.unmatched.filter((u) => u.reason === "not_found");
assertEq(missingHits.length, 1, "1 not_found");
assertEq(missingHits[0].raw, "t_ghost", "not_found raw preserved");

// 数据比对表对对象兼容
const pairs = [
  { key: "k1", src_schema: "ods", src_table: "src_ord", tgt_schema: "dwd", tgt_table: "dwd_ord" },
  { key: "k2", src_schema: "ods", src_table: "src_usr", tgt_schema: "dwd", tgt_table: "dwd_usr" },
];
const pm = matchPastedTables(parseTablePasteList("src_ord\ndwd.dwd_usr").entries, pairs);
assertEq(pm.matched.length, 2, "matched comparator pairs on both src and tgt sides");
assertEq(pm.matched.map((x) => x.key).sort().join(","), "k1,k2", "pair keys returned");

console.log("PASTE_PARSER_TESTS_OK");
"""
        _run_node_test(body, "PASTE_PARSER_TESTS_OK")

    def test_05_database_tree_and_object_picker_ux_and_undo(self) -> None:
        """6. DatabaseTree & ObjectPicker: 5 类节点右键菜单、>300 表上限绕过粘贴勾选、single 筛选、Undo/Redo 与忽略过滤."""
        body = r"""
const env = setupDomEnv({ platform: "MacIntel" });
const { store } = await imp("static/js/core/state.js");
const { platformApi } = await imp("static/js/core/platform_api.js");
const { undoHub } = await imp("static/js/core/undo_hub.js");
const { contextMenu } = await imp("static/js/ui/context_menu.js");
const { DatabaseTree, openIgnoredSchemasModal } = await imp("static/js/ui/database_tree.js");
const { ObjectPicker } = await imp("static/js/ui/object_picker.js");

undoHub.clearAll();

// 构造含 350 张表的 Schema（验证绕过 TREE_SCHEMA_INITIAL_LIMIT=300 上限）
const bigTables = [];
for (let i = 1; i <= 350; i += 1) {
  bigTables.push({ schema_name: "dwd", table_name: `t_item_${String(i).padStart(3, "0")}`, object_type: "TABLE" });
}
bigTables.push({ schema_name: "ods", table_name: "t_raw_log", object_type: "TABLE" });
bigTables.push({ schema_name: "tmp_ign", table_name: "t_hidden", object_type: "TABLE" });

const conn = {
  connection_id: "c1",
  name: "主数仓 DWS",
  db_type: "DWS",
  default_schema: "tmp_ign",
  ignored_schemas: ["tmp_ign"],
};
store.state.connections = [conn];
store.state.catalogTrees = {
  c1: {
    schemas: ["dwd", "ods", "tmp_ign"],
    tables: bigTables,
    ignored_schemas: ["tmp_ign"],
  },
};

// Mock platformApi 后端调用
platformApi.getMetadataTree = async () => store.state.catalogTrees.c1;
platformApi.refreshMetadataTree = async () => store.state.catalogTrees.c1;
platformApi.getTableDetail = async (_cid, _sch, tbl) => ({
  table: {
    exists: true,
    table_name: tbl,
    columns: [
      { column_name: "id", data_type: "BIGINT", is_primary_key: true },
      { column_name: "amt", data_type: "DECIMAL(18,2)" },
    ],
    distribute_keys: ["id"],
    partition_keys: [],
  },
});
platformApi.updateConnectionIgnoredSchemas = async (cid, nextList) => {
  conn.ignored_schemas = [...nextList];
  store.state.catalogTrees[cid].ignored_schemas = [...nextList];
  return {
    connections: [conn],
    catalog_tree: store.state.catalogTrees[cid],
    message: "已更新忽略清单",
  };
};

// 1. ObjectPicker 忽略过滤（不自动回填已忽略的 default_schema，且 datalist 排除 tmp_ign）
const picker = new ObjectPicker({ connectionId: "c1" });
assertEq(picker.schemaName, "", "ObjectPicker skipped ignored default_schema");
const schemaOptVals = picker.schemaDatalist.children.map((o) => o.value);
assert(!schemaOptVals.includes("tmp_ign"), "schemaDatalist excludes ignored schema");
assert(schemaOptVals.includes("dwd"), "schemaDatalist includes visible schema");
const tableOptVals = picker.tableDatalist.children.map((o) => o.value);
assert(!tableOptVals.includes("t_hidden"), "tableDatalist excludes ignored schema tables");

// 2. DatabaseTree multi 模式：>300 表上限绕过批量粘贴 + Undo/Redo + .tree-paste-bar
const mount = env.documentObj.createElement("div");
env.body.appendChild(mount);
const customMenuCtxs = [];
const focusEvents = [];
const tree = new DatabaseTree(mount, {
  selectionMode: "multi",
  scopeAppId: "explorer",
  scopeLabel: "数据探查",
  onFocusSelectionChange: (ev) => focusEvents.push(ev),
  getContextMenuItems: (ctx) => {
    customMenuCtxs.push(ctx.type);
    if (ctx.type === "table") {
      return [{ label: "自定义表动作", icon: "sparkles", onClick: () => {} }];
    }
    return [];
  },
});

// 粘贴 3 张表（包含第 345 张超限表 + 1 张已忽略 Schema 表 + 1 张不存在表）
const pasteRes = tree.applyBatchPasteText("表名\ndwd.t_item_001\ndwd.t_item_345\nt_hidden\nt_nonexistent");
assertEq(pasteRes.matched.length, 2, "matched 2 visible tables including #345");
assertEq(pasteRes.unmatched.length, 2, "2 unmatched (1 ignored + 1 not_found)");
assert(tree.getFocusTables("c1").includes("dwd.t_item_345"), "table #345 checked in focusTables");
assert(!tree.pasteBarEl.hidden, ".tree-paste-bar visible");
assert(tree.pasteBarEl.textContent.includes("已勾选 2 张表"), "paste bar shows summary");
assert(tree.pasteBarEl.textContent.includes("未命中 2"), "paste bar shows unmatched badge");
// 第 345 张表尽管超过 300 渲染上限，仍因 is-paste-hit 额外渲染并高亮
const hitRows = tree.treeBody.querySelectorAll(".tree-node-row.is-paste-hit");
assert(hitRows.some((r) => r.dataset.tableKey === "c1::dwd::t_item_345"), "table #345 rendered with .is-paste-hit bypassing 300 cap");

// Undo & Redo 批量粘贴勾选
assert(undoHub.peek("explorer")?.title?.includes("粘贴批量勾选"), "batch paste pushed undo");
assertEq(await undoHub.requestUndo("explorer", { skipConfirm: true }), true, "undo batch paste");
assertEq(tree.getFocusTables("c1").length, 0, "focusTables cleared after undo");
assertEq(await undoHub.requestRedo("explorer"), true, "redo batch paste");
assertEq(tree.getFocusTables("c1").length, 2, "focusTables restored after redo");

// 3. 右键上下文菜单覆盖全部 5 种节点（connection / schema / table / column / empty）
const allRows = tree.treeBody.querySelectorAll(".tree-node-row");
const connRow = allRows[0];
connRow.dispatchEvent({ type: "contextmenu", clientX: 40, clientY: 40, bubbles: true });
assert(contextMenu.isOpen(), "connection contextMenu opened");
contextMenu.close();

const schemaRow = tree.treeBody.querySelector('[data-schema-key="c1::ods"]');
schemaRow.dispatchEvent({ type: "contextmenu", clientX: 40, clientY: 60, bubbles: true });
assert(contextMenu.isOpen(), "schema contextMenu opened");
contextMenu.close();

const tblRow = tree.treeBody.querySelector('[data-table-key="c1::dwd::t_item_001"]');
tblRow.dispatchEvent({ type: "contextmenu", clientX: 40, clientY: 80, bubbles: true });
assert(contextMenu.isOpen(), "table contextMenu opened");
assert(contextMenu.getElement().textContent.includes("自定义表动作"), "getContextMenuItems merged into table menu");
contextMenu.close();

// 展开字段并右键字段行
await tree._toggleTableColumns("c1", "dwd", "t_item_001");
const colRow = tree.treeBody.querySelector(".tree-col-row");
assert(colRow, "column row rendered");
colRow.dispatchEvent({ type: "contextmenu", clientX: 40, clientY: 100, bubbles: true });
assert(contextMenu.isOpen(), "column contextMenu opened");
contextMenu.close();

// 右键空白区域
tree.treeBody.dispatchEvent({ type: "contextmenu", clientX: 20, clientY: 300, bubbles: true });
assert(contextMenu.isOpen(), "empty area contextMenu opened");
contextMenu.close();

assertEq(customMenuCtxs.join(","), "connection,schema,table,column,empty", "all 5 node types triggered getContextMenuItems");

// 4. Schema 全选 / 取消全选 / 忽略 / 忽略其他 / 恢复 全部支持 Undo/Redo
tree._toggleSchemaFocus("c1", "ods", [{ table_name: "t_raw_log" }], true);
assert(tree.getFocusTables("c1").includes("ods.t_raw_log"), "schema select-all checked ods table");
assertEq(await undoHub.requestUndo("explorer", { skipConfirm: true }), true, "undo schema select-all");
assert(!tree.getFocusTables("c1").includes("ods.t_raw_log"), "ods table unchecked after undo");

await tree._invokeIgnoreSchema(conn, "ods");
assert(conn.ignored_schemas.includes("ods"), "ods ignored");
assertEq(await undoHub.requestUndo("explorer", { skipConfirm: true }), true, "undo ignore schema");
assert(!conn.ignored_schemas.includes("ods"), "ods restored after undo");

await tree._invokeIgnoreOtherSchemas(conn, "dwd", ["ods"]);
assert(conn.ignored_schemas.includes("ods"), "ignore-others added ods");
assertEq(await undoHub.requestUndo("explorer", { skipConfirm: true }), true, "undo ignore-others");
assert(!conn.ignored_schemas.includes("ods"), "ods restored after undo ignore-others");

// openIgnoredSchemasModal 恢复已忽略 Schema 也压入 undoHub
openIgnoredSchemasModal({ connectionId: "c1", scopeAppId: "explorer", scopeLabel: "数据探查" });
const restoreAllBtn = env.modalFooter.querySelectorAll("button").find((b) => b.textContent.includes("全部恢复"));
restoreAllBtn.click();
await new Promise((r) => setTimeout(r, 15));
assertEq(conn.ignored_schemas.length, 0, "restore all cleared ignored_schemas");
env.modal.close("done");
assertEq(await undoHub.requestUndo("explorer", { skipConfirm: true }), true, "undo restore all");
assert(conn.ignored_schemas.includes("tmp_ign"), "tmp_ign re-ignored after undo");

// 5. single 模式多表 OR 粘贴筛选与 clearSearch
tree.setSelectionMode("single");
const singleRes = tree.applyBatchPasteText("dwd.t_item_001\nods.t_raw_log");
assertEq(singleRes.matched.length, 2, "single mode matched 2 tables across schemas");
assert(tree.pasteBarEl.textContent.includes("已匹配 2 / 2 张表"), "single mode paste bar summary");
const visibleTblRows = tree.treeBody.querySelectorAll("[data-table-key]");
assertEq(visibleTblRows.length, 2, "single mode OR-filtered tree to exact 2 tables");
assertEq(tree.clearSearch(), true, "clearSearch cleared paste filter");
assert(tree.pasteBarEl.hidden, "paste bar hidden after clearSearch");

tree.destroy();
console.log("DATABASE_TREE_AND_PICKER_OK");
"""
        _run_node_test(body, "DATABASE_TREE_AND_PICKER_OK")

    def test_06_cross_app_views_integration_seams_via_node(self) -> None:
        """7a. 跨应用视图联调验证：Explorer/DataEditorGrid、Standard、Polyglot、Comparator、AI Assistant、Settings 钩子与无缝协作."""
        body = r"""
const env = setupDomEnv({ platform: "MacIntel" });
const { store } = await imp("static/js/core/state.js");
const { shortcutHub } = await imp("static/js/core/shortcut_hub.js");
const { undoHub } = await imp("static/js/core/undo_hub.js");
const { platformApi } = await imp("static/js/core/platform_api.js");

undoHub.clearAll();

const conn = {
  connection_id: "c1",
  name: "测试库",
  db_type: "DWS",
  default_schema: "dwd",
  ignored_schemas: ["tmp_ign"],
};
store.state.connections = [conn];
store.state.catalogTrees = {
  c1: {
    schemas: ["dwd", "tmp_ign"],
    tables: [
      { schema_name: "dwd", table_name: "t_ord", object_type: "TABLE", table_comment: "订单" },
      { schema_name: "dwd", table_name: "t_usr", object_type: "TABLE", table_comment: "用户" },
      { schema_name: "tmp_ign", table_name: "t_old", object_type: "TABLE" },
    ],
    ignored_schemas: ["tmp_ign"],
  },
};
store.state.llmProviders = [];
store.state.llmModels = [];

// 1. SqlConsoleView + DataEditorGrid: inline-editor Mod+Enter 不被劫持为执行 SQL，Esc 取消行内编辑，草稿编辑支持 Undo/Redo
const { SqlConsoleView } = await imp("static/js/views/sql_console_view.js");
const expView = new SqlConsoleView();
const expMount = env.documentObj.createElement("div");
env.body.appendChild(expMount);
expView.mount(expMount);

let sqlRunCalls = 0;
expView.runSql = async () => { sqlRunCalls += 1; };

// 在 DataEditorGrid 激活行内编辑器时，onShortcutRun 必须同步返回 false 放行给单元格编辑器！
expView.editorGrid.setData(
  { columns: ["id", "note"], rows: [[1, "line1\nline2"]] },
  {
    editable: true,
    schema_name: "dwd",
    table_name: "t_ord",
    columns: [
      { source_column: "id", editable_update: false, editable_insert: true },
      { source_column: "note", editable_update: true, editable_insert: true },
    ],
    row_tokens: ["tok1"],
  }
);
expView.editorGrid.readOnlyLock = false;
expView.editorGrid._startEditingCell("orig:0", 1);
assertEq(expView.editorGrid.hasActiveInlineEditor(), true, "inline editor active");
assertEq(expView.onShortcutRun({ target: env.body }), false, "SqlConsoleView.onShortcutRun returns false while inline editor active");
assertEq(sqlRunCalls, 0, "SQL not executed while inline editor active");

// Esc 取消行内编辑
assertEq(expView.onShortcutEscape(), true, "SqlConsoleView.onShortcutEscape canceled inline editor");
assertEq(expView.editorGrid.hasActiveInlineEditor(), false, "inline editor closed by Esc");

// 单元格编辑压入 undoHub 并可撤销/重做
expView.editorGrid._setOrigCellValue(0, 1, "updated_note");
assertEq(expView.editorGrid.hasPendingChanges(), true, "grid dirty after cell edit");
assertEq(await undoHub.requestUndo("explorer", { skipConfirm: true }), true, "grid cell edit undone");
assertEq(expView.editorGrid.hasPendingChanges(), false, "grid clean after undo");
assertEq(await undoHub.requestRedo("explorer"), true, "grid cell edit redone");
assertEq(expView.editorGrid.hasPendingChanges(), true, "grid dirty again after redo");

// 非编辑态 Mod+Enter 正常执行 SQL（且不重复执行）
assertEq(expView.onShortcutRun({}), true, "SqlConsoleView.onShortcutRun runs SQL outside inline editor");
assertEq(sqlRunCalls, 1, "SQL executed once");
assert(expView.getShortcutHints().length >= 4, "SqlConsoleView exports hints");

// onRefreshTable 不再重复调用 platformApi.getTableDetail
let detailFetchCount = 0;
platformApi.getTableDetail = async () => {
  detailFetchCount += 1;
  return { table: { exists: true, columns: [] } };
};
await expView.dbTree._refreshTableStructure("c1", "dwd", "t_ord");
assertEq(detailFetchCount, 1, "refreshTableStructure calls getTableDetail exactly once (no duplicate call)");

// Explorer 顶栏折叠按钮与 Mod+B (onShortcutToggleSidebar) 双向单源同步
const expHeaderBtn = expView.getHeaderParts().center.querySelector('button[title="显示/隐藏数据库清单"]');
assert(expHeaderBtn, "Explorer header sidebar toggle button exists");
expHeaderBtn.click();
assertEq(expView.sidebarVisible, false, "header click hides Explorer sidebar");
assertEq(expView._sidebarResizerCtrl.isCollapsed(), true, "resizer synced collapsed=true");
assertEq(expView.onShortcutToggleSidebar(), true, "Mod+B onShortcutToggleSidebar handled");
assertEq(expView.sidebarVisible, true, "Mod+B reopened Explorer sidebar after header hide");
assertEq(expView._sidebarResizerCtrl.isCollapsed(), false, "resizer synced collapsed=false");

// Explorer Mod+Z 撤销忽略 Schema 后，ObjectPicker datalist 立即同步恢复
platformApi.updateConnectionIgnoredSchemas = async (cid, nextList) => {
  conn.ignored_schemas = [...nextList];
  store.state.catalogTrees[cid].ignored_schemas = [...nextList];
  return { connections: [conn], catalog_tree: store.state.catalogTrees[cid], message: "ok" };
};
await expView.dbTree._invokeIgnoreSchema(conn, "dwd");
assert(!expView.picker.schemaDatalist.children.map((o) => o.value).includes("dwd"), "picker excludes dwd after ignore");
assertEq(await undoHub.requestUndo("explorer", { skipConfirm: true }), true, "undo ignore dwd");
assert(expView.picker.schemaDatalist.children.map((o) => o.value).includes("dwd"), "picker datalist immediately synced dwd after Mod+Z undo");
expView.destroy();

// 2. StandardView（含 dict / migrator / codeAdjust 委派）与 PolyglotView
const { StandardView } = await imp("static/js/views/standard_view.js");
const { PolyglotView } = await imp("static/js/views/ddl_translator_view.js");

const stdView = new StandardView();
assert(typeof stdView.onShortcutSave === "function", "StandardView.onShortcutSave");
assert(typeof stdView.onShortcutEscape === "function", "StandardView.onShortcutEscape");
assert(typeof stdView.onShortcutRun === "function", "StandardView.onShortcutRun");
assert(typeof stdView.onShortcutFocusSearch === "function", "StandardView.onShortcutFocusSearch");
assert(typeof stdView.onShortcutRefresh === "function", "StandardView.onShortcutRefresh");
assert(stdView.getShortcutHints().length >= 3, "StandardView.getShortcutHints");

// StandardMigratorView getContextMenuItems 符合 #12 契约
const stdMenu = stdView.migratorPane._getTreeContextMenuItems({
  type: "table",
  connectionId: "c1",
  schemaName: "dwd",
  tableName: "t_ord",
});
assertEq(stdMenu.length, 5, "StandardMigratorView returns 5 table context menu items");
assertEq(stdView.migratorPane.onShortcutRun(), false, "StandardMigratorView.onShortcutRun returns false synchronously when idle");
stdView.destroy();

const polyView = new PolyglotView();
let translateCalls = 0;
polyView.runDialectTranslate = async () => { translateCalls += 1; };
polyView.mode = "dialect";
assertEq(polyView.onShortcutRun(), true, "PolyglotView.onShortcutRun returns true");
assertEq(translateCalls, 1, "PolyglotView ran translate once");
polyView.mappingExpanded = true;
assertEq(polyView.onShortcutEscape(), true, "PolyglotView Esc collapses mappingExpanded");
assertEq(polyView.mappingExpanded, false, "mappingExpanded collapsed");
assert(polyView.getShortcutHints().length >= 3, "PolyglotView hints");
polyView.destroy();

// 3. ComparatorView：批量粘贴多行表名 + 撤销 + 8 步 Esc 级联（绝不静默中止 running 核对）
const { ComparatorView } = await imp("static/js/apps/comparator/view.js");
const cmpView = new ComparatorView();
cmpView.linkPairs = [
  { std_table_key: "k1", source_schema: "dwd", source_table: "t_ord", target_schema: "dws", target_table: "t_ord_tgt" },
  { std_table_key: "k2", source_schema: "dwd", source_table: "t_usr", target_schema: "dws", target_table: "t_usr_tgt" },
];
cmpView.applyPairPasteText("t_ord\nt_usr_tgt");
assertEq(cmpView.batchMode, true, "Comparator auto-entered batchMode on >=2 paste hits");
assertEq(cmpView.batchSelected.size, 2, "Comparator batch-selected both pairs");
assertEq(await undoHub.requestUndo("comparator", { skipConfirm: true }), true, "Comparator paste selection undone");
assertEq(cmpView.batchSelected.size, 0, "Comparator batch selection reverted");
cmpView.mode = "reconcile";
cmpView.reconcilePane.stage = "running";
assertEq(cmpView.onShortcutEscape(), false, "Comparator Esc never cancels running reconcile");
cmpView.reconcilePane.stage = "receipt";
assertEq(cmpView.onShortcutEscape(), true, "Comparator Esc steps back from receipt to cfg");
assertEq(cmpView.reconcilePane.stage, "cfg", "reconcile stage returned to cfg");
cmpView.mode = "history";
assertEq(cmpView.onShortcutRun(), false, "Comparator.onShortcutRun returns false synchronously in history mode");
assert(cmpView.getShortcutHints().length >= 4, "Comparator hints");
cmpView.destroy();

// 4. AiAssistantView + AssistantInspectorDrawer：Excel 粘贴批量勾选焦点表 + 撤销 + 作用域快捷键清理
const { AiAssistantView } = await imp("static/js/apps/ai_assistant/view.js");
const aiView = new AiAssistantView();
aiView.connectionId = "c1";
aiView.drawer.setScope({ connectionId: "c1", focusTables: [] });
aiView.drawer.applyTablePasteText("dwd.t_ord\ndwd.t_usr\nt_old");
assertEq(aiView.focusTables.length, 2, "AI drawer checked 2 visible focus tables and skipped ignored");
assertEq(await undoHub.requestUndo("ai_assistant", { skipConfirm: true }), true, "AI paste focus tables undone");
assertEq(aiView.focusTables.length, 0, "AI focus tables reverted to empty");
assertEq(aiView.onShortcutRun(), false, "AiAssistantView.onShortcutRun returns false synchronously when draft empty");
aiView.drawerOpen = true;
assertEq(aiView.onShortcutEscape(), true, "AiAssistantView Esc closes drawer");
assertEq(aiView.drawerOpen, false, "drawer closed");

// AI Assistant 顶栏折叠按钮与 Mod+B (onShortcutToggleSidebar) 双向单源同步
const aiHeaderBtn = aiView.getHeaderParts().right.querySelector('button[title="展开/折叠会话列表"]');
assert(aiHeaderBtn, "AI Assistant header sidebar toggle button exists");
aiHeaderBtn.click();
assertEq(aiView.sidebarOpen, false, "header click collapses AI sidebar");
assertEq(aiView._sidebarResizerCtrl.isCollapsed(), true, "AI resizer synced collapsed=true");
assertEq(aiView.onShortcutToggleSidebar(), true, "Mod+B onShortcutToggleSidebar handled on AI Assistant");
assertEq(aiView.sidebarOpen, true, "Mod+B reopened AI sidebar after header collapse");
assertEq(aiView._sidebarResizerCtrl.isCollapsed(), false, "AI resizer synced collapsed=false");
assert(aiView.getShortcutHints().length >= 5, "AiAssistantView hints");
aiView.destroy();

// 5. SettingsView（含 Connections / VcsSync / Knowledge 委派与 Mod+S 单次 Toast 去重）
const { SettingsView } = await imp("static/js/views/settings_view.js");
const cfgView = new SettingsView();
cfgView.activeSection = "connections";
platformApi.saveConnection = async (p) => ({
  connections: [{ ...p, connection_id: "c2" }],
  connection: { ...p, connection_id: "c2" },
});
cfgView.connectionsPane.formState.name = "新库";
cfgView.connectionsPane.formState.host = "127.0.0.1";
env.clearToasts();
shortcutHub.attach({
  isAuthorized: () => true,
  getActiveAppId: () => "settings",
  getActiveInstance: () => cfgView,
});
await shortcutHub._handleSave({});
const saveToasts = env.getToasts().filter((t) => t.includes("连接已保存"));
assertEq(saveToasts.length, 1, "Mod+S in ConnectionsView shows Toast exactly once (no double toast)");
assert(cfgView.getShortcutHints().length >= 3, "SettingsView hints");
shortcutHub.detach();
cfgView.destroy();

console.log("CROSS_APP_INTEGRATION_OK");
"""
        _run_node_test(body, "CROSS_APP_INTEGRATION_OK")

    def test_07_static_guards_css_contract_and_sdk_exporter(self) -> None:
        """7b. 全量静态红线（零 XSS/阻塞弹窗/隔离/语法）、CSS 契约覆盖与 Plugin SDK 自动派生校验."""
        static_js_dir = REPO_ROOT / "static" / "js"
        js_files = sorted(static_js_dir.rglob("*.js"))
        self.assertGreater(len(js_files), 70)

        xss_sink_re = re.compile(r"\.\s*(innerHTML|outerHTML)\s*=|insertAdjacentHTML\s*\(|document\.write\s*\(")
        blocking_re = re.compile(r"(?<![.\w])(alert|confirm|prompt)\s*\(")

        for jf in js_files:
            txt = jf.read_text("utf-8")
            self.assertIsNone(
                xss_sink_re.search(txt),
                f"{jf.relative_to(REPO_ROOT)} 含禁止的 DOM XSS 注入点",
            )
            for idx, line in enumerate(txt.splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith("//") or stripped.startswith("*"):
                    continue
                if jf.name == "modal.js" and "confirm({" in stripped:
                    continue
                self.assertIsNone(
                    blocking_re.search(line),
                    f"{jf.relative_to(REPO_ROOT)}:{idx} 含禁止的阻塞弹窗调用: {stripped}",
                )

        # ui/*.js 严格零业务目录反向导入
        for ui_file in sorted((static_js_dir / "ui").glob("*.js")):
            txt = ui_file.read_text("utf-8")
            self.assertNotRegex(
                txt,
                r"""from\s+['"]\.\./(api|views|apps)/""",
                f"{ui_file.name} 违反公共 UI 零业务反向导入规范",
            )

        # main.js 零 ./views/* 静态导入
        main_txt = (static_js_dir / "main.js").read_text("utf-8")
        self.assertNotRegex(main_txt, r"""from\s+['"]\./views/""")

        # 关键新增 CSS 选择器在 workbench.css 中完整定义（含跨应用 paste-hit / context-target）
        wb_css = (REPO_ROOT / "static" / "css" / "workbench.css").read_text("utf-8")
        required_css_selectors = [
            ".mac-context-menu",
            ".mac-context-menu-item",
            ".mac-context-menu-divider",
            ".shortcut-hud-backdrop",
            ".shortcut-hud-panel",
            ".shortcut-hud-group.is-highlight",
            ".shortcut-hud-row.is-actionable",
            ".shortcut-kbd",
            ".undo-confirm-wrap",
            ".undo-confirm-list",
            ".undo-confirm-before",
            ".undo-confirm-after",
            ".tree-paste-bar",
            ".mac-sidebar > .tree-paste-bar",
            ".tree-paste-chip",
            ".tree-node-row.is-context-target",
            ".cmp-pair-item.is-context-target",
            ".tree-node-row.is-paste-hit",
            ".cmp-pair-item.is-paste-hit",
            ".ai-asst-drawer-item.is-paste-hit",
            ".mac-sidebar.is-collapsed",
            ".mac-split-resizer.is-collapsed",
            "#btn-menubar-shortcuts",
        ]
        for sel in required_css_selectors:
            self.assertIn(sel, wb_css, f"workbench.css 缺少关键选择器: {sel}")

        # Plugin SDK exporter 自动派生 frontend_api.d.ts 与 CONTRACT.md 涵盖所有新增底座模块
        zip_bytes, _fname, _meta = export_plugin_sdk_zip_bytes(
            plugin_id="sdk_verify_tool",
            name="契约验证工具",
            version="1.0.0",
            summary="Verify v5.5.0 SDK exports",
        )
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            dts_name = next(n for n in zf.namelist() if n.endswith("frontend_api.d.ts"))
            md_name = next(n for n in zf.namelist() if n.endswith("CONTRACT.md"))
            dts = zf.read(dts_name).decode("utf-8")
            md = zf.read(md_name).decode("utf-8")

        for sym in (
            "UndoManager",
            "undoHub",
            "IS_MAC",
            "formatShortcutKeys",
            "isEditableTarget",
            "ShortcutHub",
            "shortcutHub",
            "isMultiTablePasteText",
            "parseTablePasteList",
            "matchPastedTables",
            "ContextMenu",
            "contextMenu",
            "ShortcutHUD",
            "shortcutHud",
            "SidebarResizer",
            "DatabaseTree",
            "openIgnoredSchemasModal",
        ):
            self.assertIn(sym, dts, f"SDK frontend_api.d.ts 缺少导出声明: {sym}")

        for kw in (
            "undo_hub.js",
            "shortcut_hub.js",
            "table_paste_parser.js",
            "context_menu.js",
            "shortcut_hud.js",
            "onShortcutSave",
            "onShortcutEscape",
            "onShortcutRun",
            "getShortcutHints",
        ):
            self.assertIn(kw, md, f"SDK CONTRACT.md 缺少契约说明: {kw}")

    def test_08_platform_api_ignored_schemas_alias_and_tree_undo(self) -> None:
        """8. platformApi.updateIgnoredSchemas 向后兼容别名、tasksApi.get 与 DatabaseTree 忽略+撤销端到端回归."""
        body = r"""
const env = setupDomEnv({ platform: "MacIntel" });
const { platformApi, tasksApi } = await imp("static/js/core/platform_api.js");
const { store } = await imp("static/js/core/state.js");
const { undoHub } = await imp("static/js/core/undo_hub.js");
const { DatabaseTree } = await imp("static/js/ui/database_tree.js");

undoHub.clearAll();

// 1. 两个方法均存在，且支持解构调用，发出完全一致的 PUT /ignored-schemas 请求与载荷
assertEq(typeof platformApi.updateConnectionIgnoredSchemas, "function", "updateConnectionIgnoredSchemas exists");
assertEq(typeof platformApi.updateIgnoredSchemas, "function", "updateIgnoredSchemas backward-compat alias exists");

const calls = [];
const mockConn = {
  connection_id: "conn/1",
  name: "生产DWS",
  db_type: "DWS",
  default_schema: "dwd",
  ignored_schemas: [],
};

globalThis.fetch = async (url, opts = {}) => {
  const parsedBody = opts.body ? JSON.parse(opts.body) : null;
  calls.push({ url: String(url), method: String(opts.method || "GET"), body: parsedBody, cache: opts.cache || "" });
  if (String(url).includes("/ignored-schemas")) {
    const nextList = Array.isArray(parsedBody?.ignored_schemas) ? [...parsedBody.ignored_schemas] : [];
    mockConn.ignored_schemas = nextList;
    const treeSnap = {
      schemas: ["dwd", "ods", "stg"],
      tables: [
        { schema_name: "dwd", table_name: "t_ord", object_type: "TABLE" },
        { schema_name: "ods", table_name: "t_raw", object_type: "TABLE" },
        { schema_name: "stg", table_name: "t_tmp", object_type: "TABLE" },
      ],
      ignored_schemas: nextList,
    };
    const payload = { ok: true, connections: [mockConn], catalog_tree: treeSnap, message: "ok" };
    return {
      ok: true,
      status: 200,
      headers: { get: (k) => (String(k).toLowerCase() === "content-type" ? "application/json" : null) },
      json: async () => payload,
      text: async () => JSON.stringify(payload),
    };
  }
  const taskPayload = { ok: true, found: true, progress: { percent: 65, stage: "计算倾斜", detail: "3/4" } };
  return {
    ok: true,
    status: 200,
    headers: { get: (k) => (String(k).toLowerCase() === "content-type" ? "application/json" : null) },
    json: async () => taskPayload,
    text: async () => JSON.stringify(taskPayload),
  };
};

const { updateConnectionIgnoredSchemas, updateIgnoredSchemas } = platformApi;
await updateConnectionIgnoredSchemas("conn/1", ["ods", "stg"]);
await updateIgnoredSchemas("conn/1", ["ods", "stg"]);
await updateIgnoredSchemas("conn/1", null);
await tasksApi.get("prt_123");

assertEq(calls.length, 4, "4 fetch calls recorded");
assertEq(calls[0].url, "/api/platform/connections/conn%2F1/ignored-schemas", "canonical url");
assertEq(calls[1].url, calls[0].url, "alias url identical to canonical");
assertEq(calls[0].method, "PUT", "canonical method PUT");
assertEq(calls[1].method, "PUT", "alias method PUT");
assertEq(JSON.stringify(calls[1].body), JSON.stringify(calls[0].body), "alias payload identical to canonical");
assertEq(JSON.stringify(calls[2].body), JSON.stringify({ ignored_schemas: [] }), "non-array coerced to []");
assertEq(calls[3].url, "/api/platform/tasks/prt_123", "tasksApi.get hits /api/platform/tasks/<id>");
assertEq(calls[3].cache, "no-store", "tasksApi.get disables cache");

// 2. 端到端模拟旧版已安装 toolkit 插件回调（仍调用 platformApi.updateIgnoredSchemas）+ DatabaseTree + Ctrl/⌘+Z 撤销
mockConn.ignored_schemas = [];
store.state.activeApp = "toolkit";
store.state.connections = [mockConn];
store.state.catalogTrees = {
  "conn/1": {
    schemas: ["dwd", "ods", "stg"],
    tables: [
      { schema_name: "dwd", table_name: "t_ord", object_type: "TABLE" },
      { schema_name: "ods", table_name: "t_raw", object_type: "TABLE" },
      { schema_name: "stg", table_name: "t_tmp", object_type: "TABLE" },
    ],
    ignored_schemas: [],
  },
};

const hostLegacy = env.documentObj.createElement("div");
env.body.appendChild(hostLegacy);
const legacyTree = new DatabaseTree(hostLegacy, {
  selectionMode: "multi",
  scopeAppId: "toolkit",
  scopeLabel: "便利工具箱",
  onIgnoreSchema: async ({ connectionId, schemaName }) => {
    const conn = store.state.connections.find((c) => c.connection_id === connectionId);
    const merged = Array.from(new Set([...(conn?.ignored_schemas || []), schemaName]));
    await platformApi.updateIgnoredSchemas(connectionId, merged);
    if (conn) conn.ignored_schemas = merged;
    store.emit("connections");
  },
  onIgnoreOtherSchemas: async ({ connectionId, otherSchemas }) => {
    const conn = store.state.connections.find((c) => c.connection_id === connectionId);
    const merged = Array.from(new Set([...(conn?.ignored_schemas || []), ...(otherSchemas || [])]));
    await platformApi.updateIgnoredSchemas(connectionId, merged);
    if (conn) conn.ignored_schemas = merged;
    store.emit("connections");
  },
});

await legacyTree._invokeIgnoreSchema(mockConn, "ods");
assert(mockConn.ignored_schemas.includes("ods"), "legacy toolkit ignore via alias succeeded");
assertEq(await undoHub.requestUndo("toolkit", { skipConfirm: true }), true, "Mod+Z undo after legacy alias ignore");
assert(!mockConn.ignored_schemas.includes("ods"), "ods restored after Mod+Z undo");

await legacyTree._invokeIgnoreOtherSchemas(mockConn, "dwd", ["ods", "stg"]);
assert(mockConn.ignored_schemas.includes("ods") && mockConn.ignored_schemas.includes("stg"), "legacy ignore-others succeeded");
assertEq(await undoHub.requestUndo("toolkit", { skipConfirm: true }), true, "Mod+Z undo after legacy ignore-others");
assertEq(mockConn.ignored_schemas.length, 0, "all ignored schemas restored after undo");
legacyTree.destroy();

// 3. 默认标准路径（直接走 platformApi.updateConnectionIgnoredSchemas）+ Undo/Redo 端到端
const hostStd = env.documentObj.createElement("div");
env.body.appendChild(hostStd);
const stdTree = new DatabaseTree(hostStd, {
  selectionMode: "multi",
  scopeAppId: "explorer",
  scopeLabel: "数据探查",
});
await stdTree._invokeIgnoreSchema(mockConn, "stg");
assert(mockConn.ignored_schemas.includes("stg"), "standard DatabaseTree ignore succeeded");
assertEq(await undoHub.requestUndo("explorer", { skipConfirm: true }), true, "undo standard ignore");
assert(!mockConn.ignored_schemas.includes("stg"), "stg restored after standard undo");
assertEq(await undoHub.requestRedo("explorer"), true, "redo standard ignore");
assert(mockConn.ignored_schemas.includes("stg"), "stg re-ignored after standard redo");
stdTree.destroy();

console.log("IGNORED_SCHEMAS_ALIAS_OK");
"""
        _run_node_test(body, "IGNORED_SCHEMAS_ALIAS_OK")

    def test_09_static_audit_platform_api_calls_and_update_pack_entries(self) -> None:
        """9. 全量静态审计：确认 static/js 与 plugins/*/frontend 中所有 platformApi 等底座方法调用均真实存在，且增量更新包完整打包 v5.5.x 静态资产."""
        pa_text = (REPO_ROOT / "static" / "js" / "core" / "platform_api.js").read_text("utf-8")

        def _extract_exported_methods(obj_name: str) -> set[str]:
            m = re.search(rf"export const {obj_name}\s*=\s*\{{(.*?)\n\}};", pa_text, re.S)
            self.assertIsNotNone(m, f"platform_api.js 缺少导出对象 {obj_name}")
            return set(re.findall(r"^\s{2}([A-Za-z_]\w*)\s*:", m.group(1), re.M))

        api_objects = (
            "authApi",
            "tasksApi",
            "platformApi",
            "workspaceApi",
            "vcsApi",
            "standardsApi",
            "knowledgeApi",
            "diagnosticsApi",
        )
        exported_map = {obj: _extract_exported_methods(obj) for obj in api_objects}
        self.assertIn("updateConnectionIgnoredSchemas", exported_map["platformApi"])
        self.assertIn("updateIgnoredSchemas", exported_map["platformApi"])
        self.assertIn("get", exported_map["tasksApi"])

        scan_files: list[Path] = sorted((REPO_ROOT / "static" / "js").rglob("*.js"))
        for required_plugin in ("toolkit", "cbhb"):
            p_fe = REPO_ROOT / "plugins" / required_plugin / "frontend"
            self.assertTrue(p_fe.is_dir(), f"缺少官方插件前端目录: {p_fe}")
        plugins_root = REPO_ROOT / "plugins"
        if plugins_root.is_dir():
            for fe_dir in sorted(plugins_root.glob("*/frontend")):
                scan_files.extend(sorted(fe_dir.rglob("*.js")))

        undefined_calls: list[str] = []
        for jf in scan_files:
            txt = jf.read_text("utf-8")
            rel = jf.relative_to(REPO_ROOT).as_posix()
            for obj in api_objects:
                for m in re.finditer(rf"\b{obj}\.([A-Za-z_]\w*)\s*\(", txt):
                    method_name = m.group(1)
                    if method_name not in exported_map[obj]:
                        line_no = txt[: m.start()].count("\n") + 1
                        undefined_calls.append(f"{rel}:{line_no} -> {obj}.{method_name}()")

        self.assertEqual(
            undefined_calls,
            [],
            f"发现未定义的平台底座 API 调用:\n" + "\n".join(undefined_calls),
        )

        # toolkit 源码统一迁移至规范方法 updateConnectionIgnoredSchemas 并同步 store.updateConnections
        toolkit_view = (REPO_ROOT / "plugins" / "toolkit" / "frontend" / "view.js").read_text("utf-8")
        self.assertIn("platformApi.updateConnectionIgnoredSchemas(", toolkit_view)
        self.assertIn("store.updateConnections(", toolkit_view)
        self.assertNotIn("platformApi.updateIgnoredSchemas(", toolkit_view)

        # partition_inspector_pane 使用 tasksApi.get 轮询任务进度
        part_pane = (
            REPO_ROOT / "static" / "js" / "views" / "explorer" / "partition_inspector_pane.js"
        ).read_text("utf-8")
        self.assertIn("tasksApi.get(taskId)", part_pane)
        self.assertNotIn("platformApi.getTaskProgress(", part_pane)

        # build_update_pack 静态采集清单覆盖全部 v5.5.x 核心前端资产
        import build_update_pack

        static_entries = dict(build_update_pack._collect_static_entries(str(REPO_ROOT)))
        for req_rel in (
            "index.html",
            "css/workbench.css",
            "js/core/platform_api.js",
            "js/core/shortcut_hub.js",
            "js/core/undo_hub.js",
            "js/core/table_paste_parser.js",
            "js/ui/database_tree.js",
            "js/ui/context_menu.js",
            "js/ui/shortcut_hud.js",
        ):
            self.assertIn(req_rel, static_entries, f"增量更新包静态清单缺失: {req_rel}")


if __name__ == "__main__":
    unittest.main()
