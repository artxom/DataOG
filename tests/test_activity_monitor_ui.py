"""Data.O.G macOS 活动监视器、前端活动感知中枢与延后工作区重载守卫测试."""

from __future__ import annotations

import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import unittest
import zipfile

import build_update_pack
from core.platform.plugin_sdk_exporter import export_plugin_sdk_zip_bytes

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_node_script(script_body: str, expected_marker: str) -> str:
    if not shutil.which("node"):
        raise unittest.SkipTest("Node.js unavailable")
    prelude = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

const ROOT = process.argv[1];
const imp = (rel) => import(pathToFileURL(path.join(ROOT, rel)).href);

function assert(cond, msg) {
  if (!cond) throw new Error(`Assertion failed: ${msg || "unknown"}`);
}

function assertEq(actual, expected, msg) {
  if (actual !== expected) {
    throw new Error(`Assertion failed (${msg || "eq"}): expected=${JSON.stringify(expected)}, actual=${JSON.stringify(actual)}`);
  }
}

class MockNode {
  constructor(tag) {
    this.tagName = String(tag || "div").toUpperCase();
    this.children = [];
    this.attributes = new Map();
    this.listeners = new Map();
    this.style = {};
    this.dataset = {};
    this.className = "";
    this._text = "";
    this.value = "";
    this.hidden = false;
    this.disabled = false;
    this.open = false;
    this.returnValue = "";
    this.parentNode = null;
    this.isConnected = true;
    this.id = "";
    const self = this;
    this.classList = {
      add(...cs) {
        self.className = [...new Set([...(self.className || "").split(/\s+/).filter(Boolean), ...cs])].join(" ");
      },
      remove(...cs) {
        const s = new Set(cs);
        self.className = (self.className || "").split(/\s+/).filter((x) => x && !s.has(x)).join(" ");
      },
      toggle(c, f) {
        const has = (self.className || "").split(/\s+/).includes(c);
        const on = f === undefined ? !has : Boolean(f);
        if (on) this.add(c);
        else this.remove(c);
      },
      contains(c) {
        return (self.className || "").split(/\s+/).includes(c);
      },
    };
  }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this._text + this.children.map((c) => c.textContent || "").join("");
  }
  set textContent(v) {
    this._text = String(v ?? "");
    this.children = [];
  }
  get firstChild() {
    return this.children[0] || null;
  }
  appendChild(c) {
    if (c) {
      c.parentNode = this;
      this.children.push(c);
    }
    return c;
  }
  replaceChildren(...ns) {
    this.children = [];
    for (const n of ns) {
      if (n) {
        n.parentNode = this;
        this.children.push(n);
      }
    }
  }
  setAttribute(k, v) {
    this.attributes.set(k, String(v));
    if (k === "id") this.id = String(v);
    if (k === "class") this.className = String(v);
  }
  getAttribute(k) {
    if (k === "id" && this.id) return this.id;
    return this.attributes.get(k) ?? null;
  }
  addEventListener(e, fn) {
    if (!this.listeners.has(e)) this.listeners.set(e, []);
    this.listeners.get(e).push(fn);
  }
  removeEventListener(e, fn) {
    const arr = this.listeners.get(e);
    if (!arr) return;
    this.listeners.set(e, arr.filter((x) => x !== fn));
  }
  dispatchEvent(ev) {
    const list = [...(this.listeners.get(ev.type) || [])];
    for (const fn of list) fn(ev);
  }
  click() {
    this.dispatchEvent({ type: "click", target: this, preventDefault() {}, stopPropagation() {} });
  }
  contains(node) {
    if (this === node) return true;
    return this.children.some((c) => c.contains?.(node));
  }
  querySelector(sel) {
    return this.querySelectorAll(sel)[0] || null;
  }
  querySelectorAll(sel) {
    const out = [];
    const matchOne = (node, s) => {
      if (s.startsWith(".")) return node.classList.contains(s.slice(1));
      if (s.startsWith("#")) return node.id === s.slice(1);
      if (s === "dialog[open]") return node.tagName === "DIALOG" && Boolean(node.open);
      return node.tagName.toLowerCase() === s.toLowerCase();
    };
    const walk = (n) => {
      for (const ch of n.children || []) {
        if (matchOne(ch, sel)) out.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
  closest() { return null; }
  focus() { globalThis.document.activeElement = this; }
  blur() { if (globalThis.document.activeElement === this) globalThis.document.activeElement = null; }
  select() {}
  showModal() { this.open = true; }
  close(val = "") {
    this.returnValue = String(val ?? "");
    this.open = false;
    this.dispatchEvent({ type: "close", target: this });
  }
  remove() {
    if (this.parentNode) {
      this.parentNode.children = this.parentNode.children.filter((x) => x !== this);
      this.parentNode = null;
    }
  }
  getBoundingClientRect() {
    return { top: 20, left: 20, right: 600, bottom: 400, width: 580, height: 380 };
  }
}

function collectAllText(node) {
  if (!node) return "";
  let out = node._text || "";
  for (const ch of node.children || []) {
    out += " " + collectAllText(ch);
  }
  return out;
}

function findNode(root, pred) {
  if (!root) return null;
  if (pred(root)) return root;
  for (const ch of root.children || []) {
    const hit = findNode(ch, pred);
    if (hit) return hit;
  }
  return null;
}

function setupEnv({ platform = "MacIntel", includeActivityEls = true } = {}) {
  const byId = new Map();
  const ids = [
    "os-root", "os-dock", "dock-hover-zone", "window-host", "os-login-gate",
    "menubar-theme-label", "menubar-clock", "dynamic-favicon", "menubar-brand-icon",
    "menubar-active-app", "btn-menubar-workspace", "menubar-workspace-label",
    "btn-menubar-license", "menubar-license-dot", "menubar-license-label",
    "menubar-ai-dot", "menubar-ai-label", "menubar-log-badge", "btn-menubar-home",
    "menubar-apple-menu", "btn-menubar-reload", "btn-menubar-shortcuts",
    "btn-menubar-search", "btn-menubar-logs", "toast-root",
    "global-modal", "global-modal-title", "global-modal-body", "global-modal-footer", "global-modal-close",
    "logs-modal", "drawer-log-list", "btn-open-activity-monitor", "btn-open-diagnostics",
  ];
  if (includeActivityEls) {
    ids.push("btn-menubar-activity", "menubar-icon-activity", "menubar-activity-dot", "menubar-activity-label");
  }
  const body = new MockNode("body");
  for (const id of ids) {
    const tag = id.includes("modal") ? "dialog" : id.startsWith("btn-") ? "button" : "div";
    const n = new MockNode(tag);
    n.id = id;
    byId.set(id, n);
    if (tag === "dialog") body.appendChild(n);
  }
  const head = new MockNode("head");
  const colorMeta = new MockNode("meta");
  colorMeta.setAttribute("name", "color-scheme");
  colorMeta.setAttribute("content", "light dark");
  head.appendChild(colorMeta);

  const winListeners = new Map();
  const docListeners = new Map();

  globalThis.Node = MockNode;
  globalThis.HTMLDialogElement = function HTMLDialogElement() {};
  globalThis.HTMLDialogElement.prototype = { closedBy: "any" };
  globalThis.CustomEvent = class CustomEvent {
    constructor(type, init = {}) {
      this.type = type;
      this.detail = init?.detail;
    }
  };
  globalThis.localStorage = { getItem: () => null, setItem() {} };
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { platform, userAgent: platform },
  });
  globalThis.window = {
    location: { href: "http://127.0.0.1:18080/", replace() {}, assign() {} },
    history: { replaceState() {} },
    innerWidth: 1440,
    innerHeight: 900,
    open() { return { focus() {} }; },
    addEventListener(type, fn) {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const arr = winListeners.get(type);
      if (arr) winListeners.set(type, arr.filter((x) => x !== fn));
    },
    dispatchEvent(ev) {
      for (const fn of [...(winListeners.get(ev.type) || [])]) fn(ev);
    },
  };
  globalThis.document = {
    head,
    body,
    hidden: false,
    activeElement: null,
    createElement: (tag) => new MockNode(tag),
    createElementNS: (_ns, tag) => new MockNode(tag),
    createTextNode: (t) => Object.assign(new MockNode("#text"), { _text: String(t) }),
    getElementById: (id) => byId.get(id) || null,
    querySelector: (sel) => {
      if (sel.includes("color-scheme")) return colorMeta;
      return body.querySelector(sel);
    },
    querySelectorAll: (sel) => body.querySelectorAll(sel),
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const arr = docListeners.get(type);
      if (arr) docListeners.set(type, arr.filter((x) => x !== fn));
    },
  };
  return { byId, body, head, winListeners, docListeners };
}
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", prelude + "\n" + script_body, str(REPO_ROOT)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    if proc.returncode != 0 or expected_marker not in proc.stdout:
        raise AssertionError(
            f"Node test failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc.stdout


class TestActivityMonitorFrontend(unittest.TestCase):
    def test_01_static_security_decoupling_api_and_packaging_audit(self) -> None:
        """1. 静态安全、层级隔离、平台 API 导出、CSS 契约、增量更新包与 SDK 派生全检."""
        owned_js = [
            REPO_ROOT / "static" / "js" / "core" / "activity_hub.js",
            REPO_ROOT / "static" / "js" / "core" / "http.js",
            REPO_ROOT / "static" / "js" / "core" / "platform_api.js",
            REPO_ROOT / "static" / "js" / "ui" / "activity_monitor.js",
            REPO_ROOT / "static" / "js" / "ui" / "task_activity_bar.js",
            REPO_ROOT / "static" / "js" / "ui" / "system_menu.js",
            REPO_ROOT / "static" / "js" / "ui" / "vcs_dist_prompt.js",
            REPO_ROOT / "static" / "js" / "views" / "vcs_sync_view.js",
            REPO_ROOT / "static" / "js" / "main.js",
        ]
        xss_re = re.compile(r"\b(innerHTML|outerHTML|insertAdjacentHTML|document\.write)\b|\beval\s*\(|\bnew\s+Function\b")
        blocking_re = re.compile(r"(?<![.\w])(alert|confirm|prompt)\s*\(")

        for jf in owned_js:
            self.assertTrue(jf.is_file(), f"缺少文件: {jf}")
            src = jf.read_text("utf-8")
            for idx, line in enumerate(src.splitlines(), 1):
                st = line.strip()
                if st.startswith("//") or st.startswith("*") or st.startswith("/*"):
                    continue
                self.assertIsNone(xss_re.search(line), f"{jf.name}:{idx} 命中禁止 DOM XSS / eval: {st}")
                self.assertIsNone(blocking_re.search(line), f"{jf.name}:{idx} 命中禁止阻塞弹窗: {st}")

        # static/js/ui/* 严禁反向依赖 api/views/apps
        for ui_file in sorted((REPO_ROOT / "static" / "js" / "ui").glob("*.js")):
            txt = ui_file.read_text("utf-8")
            self.assertNotRegex(
                txt,
                r"""from\s+['"]\.\./(api|views|apps)/""",
                f"{ui_file.name} 违反公共 UI 零业务反向导入规范",
            )

        # main.js 严禁静态导入 ./views/*
        main_txt = (REPO_ROOT / "static" / "js" / "main.js").read_text("utf-8")
        self.assertNotRegex(main_txt, r"""from\s+['"]\./views/""")

        # index.html 零内联脚本 & 挂载活动监视器入口与样式
        index_html = (REPO_ROOT / "static" / "index.html").read_text("utf-8")
        for body in re.findall(r"<script\b[^>]*>(.*?)</script>", index_html, flags=re.S | re.I):
            self.assertEqual(body.strip(), "", "index.html 严禁内联脚本")
        self.assertIn('/css/activity_monitor.css', index_html)
        self.assertIn('id="btn-menubar-activity"', index_html)
        self.assertIn('id="btn-open-activity-monitor"', index_html)

        # platform_api.js 导出完整 activityApi 与向后兼容的 vcsApi/workspaceApi
        pa_text = (REPO_ROOT / "static" / "js" / "core" / "platform_api.js").read_text("utf-8")
        m_act = re.search(r"export const activityApi\s*=\s*\{(.*?)\n\};", pa_text, re.S)
        self.assertIsNotNone(m_act, "platform_api.js 缺少 export const activityApi")
        act_methods = set(re.findall(r"^\s{2}([A-Za-z_]\w*)\s*:", m_act.group(1), re.M))
        self.assertTrue(
            {"summary", "snapshot", "heartbeat", "acquireLease", "renewLease", "releaseLease", "cancelTask"}.issubset(act_methods),
            f"activityApi 缺失方法: {act_methods}",
        )

        # activity_monitor.css 覆盖关键选择器与双色主题
        am_css = (REPO_ROOT / "static" / "css" / "activity_monitor.css").read_text("utf-8")
        for sel in (
            "#btn-menubar-activity",
            ".am-backdrop",
            ".am-panel",
            ".am-guard-strip",
            ".am-inset-list",
            ".am-kpi-grid",
            ".am-sparkline-svg",
            ".vcs-deferred-pill",
            'meta[name="color-scheme"][content="dark"]',
            'meta[name="color-scheme"][content="light"]',
        ):
            self.assertIn(sel, am_css, f"activity_monitor.css 缺少选择器: {sel}")

        # 增量更新包与 Plugin SDK 自动派生涵盖新增资产与导出符号
        static_entries = dict(build_update_pack._collect_static_entries(str(REPO_ROOT)))
        for req_rel in (
            "css/activity_monitor.css",
            "js/core/activity_hub.js",
            "js/ui/activity_monitor.js",
        ):
            self.assertIn(req_rel, static_entries, f"增量更新包缺失: {req_rel}")

        zip_bytes, _fname, _meta = export_plugin_sdk_zip_bytes(
            plugin_id="sdk_am_check",
            name="活动监视契约校验",
            version="1.0.0",
            summary="Verify activity exports",
        )
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            dts_name = next(n for n in zf.namelist() if n.endswith("frontend_api.d.ts"))
            dts = zf.read(dts_name).decode("utf-8")
        for sym in (
            "registerHttpActivityHooks",
            "activityApi",
            "ActivityHub",
            "activityHub",
            "ActivityMonitorController",
            "activityMonitor",
            "confirmProceedWithActiveTasks",
        ):
            self.assertIn(sym, dts, f"SDK frontend_api.d.ts 缺少导出: {sym}")

    def test_02_http_hooks_activity_hub_taskbar_and_dist_guard_via_node(self) -> None:
        """2. Node.js 实测: http.js X-DataOG-App / 409 payload、activityHub 租约/心跳/空闲回调、TaskActivityBar 自动上报、分发弹窗守卫及 6 桌面应用不变量."""
        body = r"""
setupEnv();
const { DESKTOP_APPS, store } = await imp("static/js/core/state.js");
assertEq(DESKTOP_APPS.length, 6, "DESKTOP_APPS count must stay 6");

const { requestJson } = await imp("static/js/core/http.js");
const { activityHub } = await imp("static/js/core/activity_hub.js");
const { TaskActivityBar } = await imp("static/js/ui/task_activity_bar.js");
const { maybeAutoPromptVcsDistribution } = await imp("static/js/ui/vcs_dist_prompt.js");

const seenFetches = [];
let nextResponseFactory = null;
globalThis.fetch = async (url, opts = {}) => {
  const rec = {
    url: String(url),
    method: String(opts.method || "GET"),
    headers: { ...(opts.headers || {}) },
    body: opts.body ? JSON.parse(opts.body) : null,
  };
  seenFetches.push(rec);
  if (typeof nextResponseFactory === "function") {
    const custom = nextResponseFactory(rec);
    if (custom) return custom;
  }
  if (rec.url.includes("/api/platform/activity/heartbeat")) {
    const busy = (rec.body?.active_leases || []).length > 0;
    const payload = {
      ok: true,
      busy,
      blocking_count: (rec.body?.active_leases || []).length,
      in_cooldown: false,
      cooldown_remaining_sec: 0,
      active_tasks: [],
    };
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      json: async () => payload,
      text: async () => JSON.stringify(payload),
    };
  }
  if (rec.url.includes("/api/platform/activity/summary")) {
    const payload = {
      ok: true,
      busy: false,
      blocking_count: 0,
      in_cooldown: false,
      cooldown_remaining_sec: 0,
      active_tasks: [],
    };
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      json: async () => payload,
      text: async () => JSON.stringify(payload),
    };
  }
  return {
    ok: true,
    status: 200,
    headers: { get: () => "application/json" },
    json: async () => ({ ok: true }),
    text: async () => '{"ok":true}',
  };
};

let currentActiveApp = "explorer";
activityHub.attach({
  getActiveApp: () => currentActiveApp,
  getAppTitle: (id) => (id === "explorer" ? "数据探查" : id),
});
activityHub.setAuthorized(true);
await new Promise((r) => setTimeout(r, 20));

// 1. open_apps 仅用于展示，绝不触发 hasBlockingActivity()
activityHub.syncOpenApps([
  { app_id: "explorer", title: "数据探查", summary: "SQL", focused: true, minimized: false, opened_at: Date.now() },
]);
assertEq(activityHub.hasBlockingActivity(), false, "open apps must never block auto-sync");

// 2. X-DataOG-App 自动注入 + 409 ACTIVE_TASKS_RUNNING 错误附加 code & payload
nextResponseFactory = (rec) => {
  if (rec.url === "/api/platform/vcs/sync") {
    const p409 = {
      ok: false,
      code: "ACTIVE_TASKS_RUNNING",
      detail: "有任务运行中",
      blocking_count: 2,
      active_tasks: [{ id: "t1", source: "data_migrator", title: "全量迁移" }],
    };
    return {
      ok: false,
      status: 409,
      headers: { get: () => "application/json" },
      json: async () => p409,
      text: async () => JSON.stringify(p409),
    };
  }
  return null;
};
let caught409 = null;
try {
  await requestJson("/api/platform/vcs/sync", { method: "POST" });
} catch (err) {
  caught409 = err;
}
assert(caught409 && caught409.status === 409, "409 status propagated");
assertEq(caught409.code, "ACTIVE_TASKS_RUNNING", "409 code propagated");
assertEq(caught409.payload?.blocking_count, 2, "409 payload propagated");
const syncCall = seenFetches.find((f) => f.url === "/api/platform/vcs/sync");
assertEq(syncCall.headers["X-DataOG-App"], "explorer", "X-DataOG-App auto injected");
nextResponseFactory = null;

// 3. 显式 lease + onIdle 转换 + 团队分发自动提醒被任务守卫拦截
let idleHits = 0;
activityHub.onIdle(() => { idleHits += 1; });

const lid = activityHub.beginLease({
  source: "toolkit",
  title: "批量复制日期分区",
  stage: "执行中 1/5",
});
assertEq(activityHub.hasBlockingActivity(), true, "lease makes activityHub blocking");
const blockedDist = maybeAutoPromptVcsDistribution({
  enabled: true,
  provider: "svn",
  distribution: {
    pending_count: 1,
    pending_items: [{ item_key: "upd:1", kind: "update", rel_path: "_dataog_dist/u.zip", version: "5.6.0", name: "Data.O.G" }],
  },
});
assertEq(blockedDist, false, "distribution auto-prompt must defer while blocking task active");

await new Promise((r) => setTimeout(r, 20));
const hbWithLease = seenFetches.find(
  (f) => f.url.includes("/api/platform/activity/heartbeat") && (f.body?.active_leases || []).some((x) => x.id === lid)
);
assert(Boolean(hbWithLease), "heartbeat sent active_leases including frontend lease");
assertEq(hbWithLease.body.open_apps.length, 1, "heartbeat includes open_apps");

activityHub.endLease(lid);
await new Promise((r) => setTimeout(r, 20));
assertEq(activityHub.hasBlockingActivity(), false, "ending lease returns to idle");
assert(idleHits >= 1, "onIdle fired on true->false transition");

// 4. TaskActivityBar.track 自动上报并在结束后注销
const bar = new TaskActivityBar({ graceMs: 0, autoHideDelayMs: 10 });
let seenBusyInsideTrack = false;
await bar.track("刷新元数据", async () => {
  seenBusyInsideTrack = activityHub.hasBlockingActivity();
  return { ok: true };
});
assertEq(seenBusyInsideTrack, true, "TaskActivityBar.track registers blocking run");
assertEq(activityHub.hasBlockingActivity(), false, "TaskActivityBar.track unregisters on finish");
bar.destroy();
activityHub.destroy();

console.log("ACTIVITY_HUB_OK");
"""
        _run_node_script(body, "ACTIVITY_HUB_OK")

    def test_03_activity_monitor_ui_tabs_guard_system_menu_and_esc_via_node(self) -> None:
        """3. Node.js 实测: ActivityMonitorController 三页签渲染、SVG 趋势图、同步守卫条、终止确认、Esc 级联与系统菜单入口."""
        body = r"""
const env = setupEnv();
const { store } = await imp("static/js/core/state.js");
const { shortcutHub } = await imp("static/js/core/shortcut_hub.js");
const { activityHub } = await imp("static/js/core/activity_hub.js");
const { ActivityMonitorController } = await imp("static/js/ui/activity_monitor.js");
const { SystemMenuController } = await imp("static/js/ui/system_menu.js");

const cancelledIds = [];
globalThis.fetch = async (url, opts = {}) => {
  const u = String(url);
  if (u.includes("/api/platform/activity/snapshot")) {
    const snap = {
      ok: true,
      busy: true,
      blocking_count: 2,
      active_count: 2,
      in_cooldown: false,
      cooldown_remaining_sec: 0,
      active_tasks: [
        {
          id: "mig_job_1",
          layer: "task",
          source: "explorer",
          source_label: "数据探查",
          title: "扫描分区倾斜统计",
          stage: "计算 3/5",
          detail: "dwd.t_orders",
          percent: 62,
          elapsed_sec: 14.3,
          blocking: true,
          cancellable: true,
          category: "task",
        },
        {
          id: "proc_sidecar_99",
          layer: "process",
          source: "data_migrator",
          source_label: "数据迁移",
          title: "data-migrator-worker",
          stage: "写入目标表",
          percent: null,
          elapsed_sec: 88,
          blocking: true,
          cancellable: false,
          category: "process",
        },
      ],
      recent_tasks: [
        {
          id: "tsk_done_1",
          layer: "task",
          source: "standard",
          source_label: "数据落标",
          title: "生成落标建议",
          status: "completed",
          elapsed_sec: 3.4,
          finished_at: "2026-12-26T16:10:00",
        },
      ],
      vcs_guard: {
        enabled: true,
        auto_sync_enabled: true,
        busy: false,
        deferred_due_to_activity: true,
        deferred_blocking_count: 2,
      },
      db_pool: {
        active_sessions: 3,
        active_pooled_connections: 4,
      },
      resources: {
        sampled_at: "2026-12-26T16:12:00",
        platform: "darwin",
        cpu_count: 10,
        process: {
          pid: 1234,
          cpu_percent: 12.5,
          rss_bytes: 128 * 1024 * 1024,
          footprint_bytes: 112 * 1024 * 1024,
          os_threads: 18,
          python_threads: 9,
        },
        aggregate: {
          cpu_percent: 26.8,
          rss_bytes: 256 * 1024 * 1024,
          footprint_bytes: 220 * 1024 * 1024,
          worker_child_count: 1,
          total_child_count: 2,
        },
        children: [
          { pid: 2222, name: "data-migrator-worker", cpu_percent: 14.3, rss_bytes: 128 * 1024 * 1024, os_threads: 8, role: "worker", blocking: true },
          { pid: 3333, name: "chrome", cpu_percent: 0.4, rss_bytes: 40 * 1024 * 1024, os_threads: 4, role: "browser", blocking: false },
        ],
        host: {
          cpu_percent: 34.2,
          memory_total_bytes: 32 * 1024 * 1024 * 1024,
          memory_used_bytes: 18 * 1024 * 1024 * 1024,
          memory_percent: 56.3,
        },
        history: [
          { ts: 1, app_cpu: 5.0, app_rss_mb: 180, host_cpu: 20 },
          { ts: 2, app_cpu: 18.0, app_rss_mb: 210, host_cpu: 28 },
          { ts: 3, app_cpu: 26.8, app_rss_mb: 256, host_cpu: 34 },
        ],
      },
    };
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      json: async () => snap,
      text: async () => JSON.stringify(snap),
    };
  }
  if (u.includes("/api/platform/activity/tasks/") && u.endsWith("/cancel")) {
    cancelledIds.push(u);
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      json: async () => ({ ok: true, message: "已终止" }),
      text: async () => '{"ok":true}',
    };
  }
  return {
    ok: true,
    status: 200,
    headers: { get: () => "application/json" },
    json: async () => ({ ok: true, busy: true, blocking_count: 2, active_tasks: [] }),
    text: async () => '{"ok":true}',
  };
};

let minimizedCalled = false;
shortcutHub.attach({
  isAuthorized: () => true,
  getActiveAppId: () => "explorer",
  minimizeApp: () => { minimizedCalled = true; },
  isAppMaximized: () => false,
});

activityHub.setAuthorized(true);
activityHub.syncOpenApps([
  { app_id: "explorer", title: "数据探查", summary: "SQL 查询", focused: true, minimized: false, opened_at: Date.now() - 120000 },
  { app_id: "settings", title: "系统配置", summary: "版本同步", focused: false, minimized: true, opened_at: Date.now() - 300000 },
]);

const openedApps = [];
const monitor = new ActivityMonitorController({
  onOpenApp: (id) => openedApps.push(id),
});
monitor.open("tasks");
await new Promise((r) => setTimeout(r, 30));

// 1. Tab 1 运行任务 + 同步延后守卫条 + 折叠最近完成 + 终止确认
const tasksText = collectAllText(monitor._panelEl);
assert(tasksText.includes("版本自动同步已为 2 个任务安全延后"), "deferred guard strip shown");
assert(tasksText.includes("扫描分区倾斜统计"), "active task title shown");
assert(tasksText.includes("保护同步"), "blocking pill shown");
assert(tasksText.includes("最近完成 (1)"), "recent disclosure count shown");
assert(!tasksText.includes("生成落标建议"), "recent tasks collapsed by default");

const recentBtn = findNode(monitor._panelEl, (n) => n.tagName === "BUTTON" && collectAllText(n).includes("最近完成"));
recentBtn.click();
assert(collectAllText(monitor._panelEl).includes("生成落标建议"), "recent task expands on click");

// 触发终止任务 -> 弹出 Modal.confirm -> 点击确认 -> 发出 cancel 请求
const stopBtn = findNode(monitor._panelEl, (n) => n.tagName === "BUTTON" && collectAllText(n).trim() === "终止");
assert(Boolean(stopBtn), "stop button present for cancellable task");
stopBtn.click();
const modalFooter = env.byId.get("global-modal-footer");
const confirmStopBtn = findNode(modalFooter, (n) => n.tagName === "BUTTON" && collectAllText(n).includes("终止任务"));
assert(Boolean(confirmStopBtn), "Modal.confirm rendered for stop action");
confirmStopBtn.click();
await new Promise((r) => setTimeout(r, 20));
assertEq(cancelledIds.length, 1, "cancel endpoint invoked after confirmation");

// 2. Tab 2 系统资源 + 双趋势 SVG + 子进程 + 连接池
monitor.setActiveTab("resources");
const resText = collectAllText(monitor._panelEl);
assert(resText.includes("26.8%"), "aggregate CPU rendered");
assert(resText.includes("工作进程 · 保护同步"), "worker child role rendered");
assert(resText.includes("3 个") && resText.includes("4 个"), "db_pool active_sessions and active_pooled_connections rendered");
const svgs = monitor._bodyEl.querySelectorAll("svg");
assert(svgs.length >= 2, "dual SVG sparklines rendered via createElementNS");

// 3. Tab 3 已打开应用
monitor.setActiveTab("apps");
const appsText = collectAllText(monitor._panelEl);
assert(appsText.includes("数据探查") && appsText.includes("当前焦点"), "focused app rendered");
assert(appsText.includes("系统配置") && appsText.includes("最小化"), "minimized app rendered");

// 4. Esc 关闭活动监视器，不误触发底层窗口最小化
assertEq(monitor.isOpen(), true, "monitor open before Esc");
window.dispatchEvent({ type: "keydown", key: "Escape", preventDefault() {}, stopPropagation() {} });
assertEq(monitor.isOpen(), false, "Esc closes ActivityMonitor via shortcutHub priority 85");
assertEq(minimizedCalled, false, "Esc did not minimize underlying app");

// 5. SystemMenuController 含「活动监视器」且保留既有条目
let sysOpenedMonitor = false;
const sysBtn = new MockNode("button");
const sysMenu = new MockNode("div");
const sysCtrl = new SystemMenuController({
  buttonEl: sysBtn,
  menuEl: sysMenu,
  isAuthorizedFn: () => true,
  onOpenActivityMonitor: () => { sysOpenedMonitor = true; },
});
const sysText = collectAllText(sysMenu);
assert(sysText.includes("活动监视器"), "system menu includes Activity Monitor");
assert(sysText.includes("功能演示手册") && sysText.includes("指定 Wiki 压缩包"), "existing system menu items preserved");
const amMenuItem = findNode(sysMenu, (n) => n.tagName === "BUTTON" && collectAllText(n).includes("活动监视器"));
amMenuItem.click();
assertEq(sysOpenedMonitor, true, "clicking system menu item invokes onOpenActivityMonitor");

sysCtrl.destroy();
monitor.destroy();
shortcutHub.detach();
activityHub.destroy();
console.log("ACTIVITY_MONITOR_UI_OK");
"""
        _run_node_script(body, "ACTIVITY_MONITOR_UI_OK")

    def test_04_main_deferred_workspace_reload_and_vcs_409_confirm_via_node(self) -> None:
        """4. Node.js 实测: main.js 后台任务运行期间跳过脏检测并延后工作区重载，空闲后自动补刷新；VcsSyncView 409 确认后带 force=true 重试."""
        body = r"""
const env = setupEnv();
const origSetTimeout = globalThis.setTimeout;
const origSetInterval = globalThis.setInterval;
globalThis.setInterval = (fn, ms, ...args) => {
  const id = origSetInterval(fn, ms, ...args);
  id.unref?.();
  return id;
};
globalThis.setTimeout = (fn, ms, ...args) => {
  const numMs = Number(ms || 0);
  if (numMs === 2000 || numMs === 30000) {
    const id = origSetTimeout(fn, numMs === 2000 ? 20 : 60000, ...args);
    id.unref?.();
    return id;
  }
  const id = origSetTimeout(fn, numMs, ...args);
  id.unref?.();
  return id;
};

let bootstrapCalls = 0;
let vcsStatusUrls = [];
let manualSyncBodies = [];
let manualCommitBodies = [];
let manualRollbackBodies = [];
let pullRevReady = false;
const waitMs = (ms) => new Promise((r) => origSetTimeout(r, ms));

const makeBoot = (wsName, rev) => ({
  ok: true,
  brand_name: "Data.O.G",
  version: "5.5.1",
  storage_mode: "SEPARATED",
  connections: [],
  catalog_trees: {},
  drivers: [],
  driver_templates: [],
  llm_providers: [],
  llm_models: [],
  logs: [],
  plugins: [],
  modules: [],
  workspaces: [{ workspace_id: "ws-1", name: wsName, is_active: true }],
  active_workspace: { workspace_id: "ws-1", name: wsName, is_active: true },
  vcs_sync: {
    enabled: true,
    provider: "git",
    status: "synced",
    busy: false,
    startup_sync_pending: false,
    auto_pull_on_startup: true,
    current_revision: rev,
    current_short_revision: rev.slice(0, 7),
    last_pull_at: "2026-12-26 10:00:00",
  },
});

globalThis.fetch = async (url, opts = {}) => {
  const u = String(url);
  const bodyObj = opts.body ? JSON.parse(opts.body) : null;
  if (u.startsWith("/api/platform/auth/status")) {
    return {
      ok: true, status: 200, headers: { get: () => "application/json" },
      json: async () => ({ ok: true, authorized: true, license: { authorized: true, days_remaining: 60 } }),
    };
  }
  if (u.startsWith("/api/platform/bootstrap")) {
    bootstrapCalls += 1;
    const payload = bootstrapCalls === 1 ? makeBoot("初始工作区", "aaaa1111") : makeBoot("远端新工作区", "bbbb2222");
    return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => payload };
  }
  if (u.startsWith("/api/platform/vcs/status")) {
    vcsStatusUrls.push(u);
    const payload = {
      ok: true,
      config: {
        enabled: true,
        provider: "git",
        repo_url: "https://git.corp.local/team/dw.git",
        auto_sync_enabled: true,
        auto_pull_on_startup: true,
        auto_commit_interval_minutes: 15,
      },
      state: {
        status: "synced",
        busy: false,
        startup_sync_pending: false,
        active_matches_bound: true,
        current_revision: pullRevReady ? "bbbb2222" : "aaaa1111",
        current_short_revision: pullRevReady ? "bbbb222" : "aaaa111",
        last_action: pullRevReady ? "pulled" : "noop",
        last_pull_at: pullRevReady ? "2026-12-26 10:05:00" : "2026-12-26 10:00:00",
        deferred_due_to_activity: true,
        deferred_blocking_count: 1,
      },
    };
    return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => payload };
  }
  if (u === "/api/platform/vcs/sync") {
    manualSyncBodies.push(bodyObj);
    if (!bodyObj?.force) {
      const p409 = {
        ok: false,
        code: "ACTIVE_TASKS_RUNNING",
        detail: "存在 1 个运行中的任务",
        blocking_count: 1,
        active_tasks: [{ id: "mig1", source: "data_migrator", source_label: "数据迁移", title: "大表迁移任务" }],
      };
      return { ok: false, status: 409, headers: { get: () => "application/json" }, json: async () => p409 };
    }
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      json: async () => ({
        ok: true,
        message: "强制同步完成",
        config: { enabled: true, provider: "git", repo_url: "https://git.corp.local/team/dw.git", auto_sync_enabled: true },
        state: { status: "synced", busy: false, current_revision: "cccc3333", current_short_revision: "cccc333" },
      }),
    };
  }
  if (u === "/api/platform/vcs/commit") {
    manualCommitBodies.push(bodyObj);
    if (!bodyObj?.force_when_busy) {
      const p409 = {
        ok: false,
        code: "ACTIVE_TASKS_RUNNING",
        detail: "存在 1 个运行中的任务",
        blocking_count: 1,
        active_tasks: [{ id: "mig1", source: "data_migrator", source_label: "数据迁移", title: "大表迁移任务" }],
      };
      return { ok: false, status: 409, headers: { get: () => "application/json" }, json: async () => p409 };
    }
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      json: async () => ({
        ok: true,
        message: "强制提交完成",
        config: { enabled: true, provider: "git", repo_url: "https://git.corp.local/team/dw.git", auto_sync_enabled: true },
        state: { status: "synced", busy: false, current_revision: "dddd4444", current_short_revision: "dddd444" },
      }),
    };
  }
  if (u === "/api/platform/vcs/rollback") {
    manualRollbackBodies.push(bodyObj);
    if (!bodyObj?.force) {
      const p409 = {
        ok: false,
        code: "ACTIVE_TASKS_RUNNING",
        detail: "存在 1 个运行中的任务",
        blocking_count: 1,
        active_tasks: [{ id: "mig1", source: "data_migrator", source_label: "数据迁移", title: "大表迁移任务" }],
      };
      return { ok: false, status: 409, headers: { get: () => "application/json" }, json: async () => p409 };
    }
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      json: async () => ({
        ok: true,
        message: "版本回退完成",
        config: { enabled: true, provider: "git", repo_url: "https://git.corp.local/team/dw.git", auto_sync_enabled: true },
        state: { status: "synced", busy: false, current_revision: "eeee5555", current_short_revision: "eeee555" },
      }),
    };
  }
  if (u.startsWith("/api/platform/activity/")) {
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      json: async () => ({ ok: true, busy: false, blocking_count: 0, in_cooldown: false, active_tasks: [] }),
    };
  }
  return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => ({ ok: true }) };
};

const { activityHub } = await imp("static/js/core/activity_hub.js");
const { store } = await imp("static/js/core/state.js");
const { registerDesktopApp } = await imp("static/js/core/app_registry.js");

let testAppDestroyed = 0;
registerDesktopApp({
  id: "busy_app_test",
  title: "长任务应用",
  resetOnWorkspaceSwitch: true,
  order: 99,
  loader: async () => ({
    mount(c) { c.replaceChildren(new MockNode("div")); },
    destroy() { testAppDestroyed += 1; },
    getHeaderParts() { return { center: null, right: null }; },
  }),
});

// 先激活一个运行中的本地任务租约，并让远端已产出新版本
pullRevReady = true;
const leaseId = activityHub.beginLease({ source: "busy_app_test", title: "批量导入中" });

await imp("static/js/main.js");
store.openApp("busy_app_test");
await waitMs(80);

// 校验：任务运行期间 poll 传入 include_dirty_check=false，且绝不触发 bootstrap / 销毁运行中窗口！
assert(vcsStatusUrls.some((u) => u.includes("include_dirty_check=false")), `expected include_dirty_check=false, got ${JSON.stringify(vcsStatusUrls)}`);
assertEq(bootstrapCalls, 1, "must NOT re-bootstrap while blocking task is active");
assertEq(testAppDestroyed, 0, "must NOT destroy active app window while task is active");
assert(Boolean(activityHub.getPendingWorkspaceReload()), "pendingWorkspaceReload stashed");
const actBtn = env.byId.get("btn-menubar-activity");
assert(actBtn.classList.contains("is-deferred"), "menubar activity pill reflects deferred reload");

// 任务结束后，onIdle 自动触发延后的工作区刷新
activityHub.endLease(leaseId);
await waitMs(60);
assertEq(bootstrapCalls, 2, "deferred workspace reload applied automatically on idle");
assertEq(store.state.activeWorkspace.name, "远端新工作区", "workspace updated after idle");
assertEq(activityHub.getPendingWorkspaceReload(), null, "pendingWorkspaceReload cleared");

// 验证 VcsSyncView 延后胶囊展示与手动同步 / 提交 / 回退 409 确认重试
const { VcsSyncView } = await imp("static/js/views/vcs_sync_view.js");
const vcsView = new VcsSyncView();
vcsView.statusData = {
  config: { enabled: true, provider: "git", repo_url: "https://git.corp.local/team/dw.git", auto_sync_enabled: true },
  state: { status: "synced", busy: false, deferred_due_to_activity: true, deferred_blocking_count: 1 },
};
vcsView.render();
assert(collectAllText(vcsView.root).includes("已为 1 个运行任务安全延后"), "VcsSyncView renders deferred badge");

const syncPromise = vcsView.handleSyncNow();
await waitMs(25);
const modalFooter = env.byId.get("global-modal-footer");
const forceBtn = findNode(modalFooter, (n) => n.tagName === "BUTTON" && collectAllText(n).includes("仍要同步"));
assert(Boolean(forceBtn), "409 conflict opens Modal.confirm with 仍要同步 button");
forceBtn.click();
await syncPromise;
assertEq(manualSyncBodies.length, 2, "manual sync retried after 409 confirm");
assertEq(manualSyncBodies[0], null, "first manual sync omitted force");
assertEq(manualSyncBodies[1]?.force, true, "confirmed retry sent force=true");

// 手动强制提交：首次 force=true (无 force_when_busy) -> 409 -> 确认后 force_when_busy=true
vcsView.openForceCommitModal();
const commitSubmitBtn = findNode(modalFooter, (n) => n.tagName === "BUTTON" && collectAllText(n).includes("强制提交"));
assert(Boolean(commitSubmitBtn), "commit modal submit button present");
commitSubmitBtn.click();
await waitMs(25);
const forceCommitBtn = findNode(modalFooter, (n) => n.tagName === "BUTTON" && collectAllText(n).includes("仍要提交"));
assert(Boolean(forceCommitBtn), "commit 409 opens confirmation dialog");
forceCommitBtn.click();
await waitMs(35);
assertEq(manualCommitBodies.length, 2, "commit retried after 409 confirm");
assertEq(manualCommitBodies[0]?.force, true, "first commit keeps force=true");
assert(!manualCommitBodies[0]?.force_when_busy, "first commit omits force_when_busy");
assertEq(manualCommitBodies[1]?.force_when_busy, true, "confirmed retry sends force_when_busy=true");

// 手动回退：首次无 force -> 409 -> 确认后 force=true
vcsView.openRollbackModal({ revision: "aaaa1111", short_revision: "aaaa111", committed_at: "2026-12-26", message: "init" });
const rbSubmitBtn = findNode(modalFooter, (n) => n.tagName === "BUTTON" && collectAllText(n).includes("确认回退"));
assert(Boolean(rbSubmitBtn), "rollback modal confirm button present");
rbSubmitBtn.click();
await waitMs(25);
const forceRbBtn = findNode(modalFooter, (n) => n.tagName === "BUTTON" && collectAllText(n).includes("仍要回退"));
assert(Boolean(forceRbBtn), "rollback 409 opens confirmation dialog");
forceRbBtn.click();
await waitMs(35);
assertEq(manualRollbackBodies.length, 2, "rollback retried after 409 confirm");
assert(!manualRollbackBodies[0]?.force, "first rollback omits force");
assertEq(manualRollbackBodies[1]?.force, true, "confirmed retry sends force=true");

vcsView.destroy();
activityHub.destroy();
console.log("DEFERRED_RELOAD_AND_409_OK");
"""
        _run_node_script(body, "DEFERRED_RELOAD_AND_409_OK")


if __name__ == "__main__":
    unittest.main()
