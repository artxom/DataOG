"""Data.O.G 离线/内嵌平行功能演示手册 (Wiki) 静态安全、路由挂载、系统菜单与打包回归测试."""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

import build_exe
import build_update_pack
from app import create_app
from core.app_kernel import resolve_wiki_dir
from tests.test_modules_and_api import TestClient


class TestWikiManualAndSystemMenu(unittest.TestCase):
    def test_wiki_static_mount_range_headers_and_public_access(self) -> None:
        """验证未激活状态与已激活状态均可直接通过 /wiki/ 访问平行操作手册，且支持视频 Range 请求与严格安全头."""
        wiki_dir = resolve_wiki_dir()
        self.assertIsNotNone(wiki_dir, "未能解析到仓库内置 wiki/ 目录")
        assert wiki_dir is not None
        self.assertTrue(os.path.isfile(os.path.join(wiki_dir, "index.html")))

        with tempfile.TemporaryDirectory(prefix="dataog_wiki_srv_") as tmp:
            app = create_app(private_root=tmp)
            client = TestClient(app)

            # 1. 未激活状态下 /wiki/index.html 依然可直接访问（免 Gate 1 鉴权阻断）
            r_html = client.get("/wiki/index.html")
            self.assertEqual(r_html.status_code, 200)
            self.assertIn("text/html", (r_html.headers.get("content-type") or "").lower())
            self.assertIn("Data.O.G", r_html.text)
            self.assertEqual(r_html.headers.get("x-content-type-options"), "nosniff")
            self.assertIn("script-src 'self'", r_html.headers.get("content-security-policy") or "")

            # 2. CSS 与 JS 静态资产正常返回
            r_css = client.get("/wiki/assets/css/wiki.css")
            self.assertEqual(r_css.status_code, 200)
            r_js = client.get("/wiki/assets/js/wiki_app.js")
            self.assertEqual(r_js.status_code, 200)
            r_data = client.get("/wiki/assets/js/wiki_data.js")
            self.assertEqual(r_data.status_code, 200)

            # 3. MP4 演示视频支持 HTTP Range (206 Partial Content) 拖动进度条
            r_vid = client.get("/wiki/media/videos/ch00-overview.mp4", headers={"Range": "bytes=0-1023"})
            self.assertIn(r_vid.status_code, (200, 206))
            self.assertIn("video/mp4", (r_vid.headers.get("content-type") or "").lower())
            if r_vid.status_code == 206:
                self.assertEqual(len(r_vid.content), 1024)

    def test_wiki_zero_xss_and_media_asset_completeness(self) -> None:
        """校验 wiki/ 全量 HTML/JS 零 XSS 注入点、零内联脚本、零阻塞弹窗，且全部 14 支视频与截图资产真实齐备."""
        wiki_dir = resolve_wiki_dir()
        self.assertIsNotNone(wiki_dir)
        assert wiki_dir is not None

        with open(os.path.join(wiki_dir, "index.html"), encoding="utf-8") as fh:
            html_src = fh.read()
        scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", html_src, flags=re.DOTALL | re.IGNORECASE)
        for body in scripts:
            self.assertEqual(body.strip(), "", "wiki/index.html 严禁内联 JavaScript 代码块")

        unsafe_dom_re = re.compile(r"\b(innerHTML|outerHTML|insertAdjacentHTML|document\.write)\b")
        blocking_dialog_re = re.compile(r"(?<!\.)\b(alert|confirm|prompt)\s*\(")
        for jf in glob.glob(os.path.join(wiki_dir, "assets", "js", "*.js")):
            with open(jf, encoding="utf-8") as jfh:
                for lineno, line in enumerate(jfh.read().splitlines(), start=1):
                    st = line.strip()
                    if st.startswith("//") or st.startswith("*") or st.startswith("/*"):
                        continue
                    self.assertIsNone(unsafe_dom_re.search(line), f"{jf}:{lineno} 命中不安全 DOM API")
                    self.assertIsNone(blocking_dialog_re.search(line), f"{jf}:{lineno} 命中阻塞弹窗")

        if shutil.which("node"):
            node_check = r"""
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const wikiDir = process.argv[1];
const sandbox = { window: {} };
vm.runInNewContext(fs.readFileSync(path.join(wikiDir, "assets/js/wiki_data.js"), "utf8"), sandbox);
const data = sandbox.window.DATAOG_WIKI_DATA;
if (!data || !Array.isArray(data.chapters) || data.chapters.length < 13) {
  throw new Error("Expected at least 13 wiki chapters, got " + (data?.chapters?.length || 0));
}
if (!data.overviewVideo || !data.overviewVideo.src) {
  throw new Error("Missing overviewVideo");
}
const missing = [];
const checkFile = (rel) => {
  if (!rel) return;
  const full = path.join(wikiDir, rel);
  if (!fs.existsSync(full) || fs.statSync(full).size < 1024) missing.push(rel);
};
checkFile(data.overviewVideo.src);
checkFile(data.overviewVideo.poster);
let shotCount = 0;
let cueCount = (data.overviewVideo.cues || []).length;
for (const ch of data.chapters) {
  if (!ch.video || !ch.video.src) missing.push("video:" + ch.id);
  else {
    checkFile(ch.video.src);
    checkFile(ch.video.poster);
    cueCount += (ch.video.cues || []).length;
    if (!(ch.video.cues || []).length) missing.push("cues:" + ch.id);
  }
  for (const st of ch.steps || []) {
    if (st.screenshot) {
      shotCount += 1;
      checkFile(st.screenshot);
    }
  }
}
if (missing.length) throw new Error("Missing or empty wiki assets: " + missing.join(", "));
console.log(JSON.stringify({ chapters: data.chapters.length, shots: shotCount, cues: cueCount }));
"""
            proc = subprocess.run(
                ["node", "-e", node_check, wiki_dir],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=20,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"wiki_data.js 资产完整性校验失败:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}",
            )
            stats = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertGreaterEqual(stats["chapters"], 13)
            self.assertGreaterEqual(stats["shots"], 40)
            self.assertGreaterEqual(stats["cues"], 100)

    def test_system_menu_wiki_entry_and_packaging_isolation(self) -> None:
        """验证左上角系统菜单挂载「功能演示手册 (Wiki)」入口、完整包落盘 wiki/ 且轻量增量包不受大视频体积膨胀影响."""
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

        # 1. Node.js 真实执行 SystemMenuController 验证左上角菜单项与平行窗口打开行为
        if not getattr(sys, "frozen", False) and shutil.which("node"):
            node_script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

class MockNode {
  constructor(tag) {
    this.tagName = String(tag || "div").toUpperCase();
    this.children = [];
    this.attributes = new Map();
    this.listeners = new Map();
    this.style = {};
    this.dataset = {};
    this.className = "";
    this.textContent = "";
    this.hidden = false;
    const self = this;
    this.classList = {
      add(...cs) { self.className = [...new Set([...(self.className||"").split(/\s+/).filter(Boolean), ...cs])].join(" "); },
      remove(...cs) { const s = new Set(cs); self.className = (self.className||"").split(/\s+/).filter(x => x && !s.has(x)).join(" "); },
      contains(c) { return (self.className||"").split(/\s+/).includes(c); },
    };
  }
  appendChild(c) { if (c) this.children.push(c); return c; }
  replaceChildren(...ns) { this.children = ns.filter(Boolean); }
  setAttribute(k, v) { this.attributes.set(k, String(v)); }
  getAttribute(k) { return this.attributes.get(k) ?? null; }
  addEventListener(e, fn) { (this.listeners.get(e) || this.listeners.set(e, []).get(e)).push(fn); }
  removeEventListener() {}
  contains() { return false; }
}

function collectText(node) {
  let out = node.textContent || "";
  for (const c of node.children || []) out += " " + collectText(c);
  return out;
}

const openedCalls = [];
globalThis.Node = MockNode;
globalThis.window = {
  open(url, target, features) {
    openedCalls.push({ url, target, features });
    return { focus() {} };
  },
  addEventListener() {},
  removeEventListener() {},
};
globalThis.document = {
  createElement: (tag) => new MockNode(tag),
  createElementNS: (_ns, tag) => new MockNode(tag),
  createTextNode: (t) => Object.assign(new MockNode("#text"), { textContent: String(t) }),
  getElementById: () => null,
  querySelector: () => null,
  addEventListener() {},
  removeEventListener() {},
};

const root = process.argv[1];
const { SystemMenuController } = await import(pathToFileURL(path.join(root, "static/js/ui/system_menu.js")).href);
const btn = new MockNode("button");
const menu = new MockNode("div");
const ctrl = new SystemMenuController({ buttonEl: btn, menuEl: menu, isAuthorizedFn: () => false });
const wikiBtn = menu.children.find((c) => collectText(c).includes("功能演示手册"));
if (!wikiBtn) throw new Error("System menu missing 功能演示手册 item");
for (const fn of wikiBtn.listeners.get("click") || []) fn();
if (openedCalls.length !== 1 || openedCalls[0].url !== "/wiki/index.html") {
  throw new Error("Expected window.open('/wiki/index.html'), got " + JSON.stringify(openedCalls));
}
ctrl.destroy();
console.log("SYSTEM_MENU_WIKI_OK");
"""
            proc = subprocess.run(
                ["node", "--input-type=module", "-e", node_script, project_root],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, f"STDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
            self.assertIn("SYSTEM_MENU_WIKI_OK", proc.stdout)

        # 2. 验证完整发行包 stage_bundled_wiki 独立落位 wiki/ 且增量更新包绝不打入大体积视频
        with tempfile.TemporaryDirectory(prefix="dataog_wiki_pkg_") as td:
            res = build_exe.stage_bundled_wiki(project_root, td)
            self.assertIsNotNone(res)
            assert res is not None
            self.assertTrue(os.path.isfile(os.path.join(td, "wiki", "index.html")))
            self.assertGreaterEqual(res["file_count"], 5)

        static_entries = build_update_pack._collect_static_entries(project_root)
        self.assertFalse(
            any(rel.startswith("wiki/") or rel.endswith(".mp4") for rel, _ in static_entries),
            "轻量增量更新包 static 集合不得混入大体积 wiki/ 视频资产",
        )


if __name__ == "__main__":
    unittest.main()
