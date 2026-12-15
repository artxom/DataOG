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
            r_vid = client.get("/wiki/media/videos/vid-overview.mp4", headers={"Range": "bytes=0-1023"})
            self.assertIn(r_vid.status_code, (200, 206))
            self.assertIn("video/mp4", (r_vid.headers.get("content-type") or "").lower())
            if r_vid.status_code == 206:
                self.assertEqual(len(r_vid.content), 1024)

    def test_wiki_zero_xss_and_media_asset_completeness(self) -> None:
        """校验 wiki/ 全量 HTML/JS 零 XSS 注入点、零内联脚本、零阻塞弹窗，且 10 支串讲视频与 66 段步骤微视频真实齐备."""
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
if (!data || !Array.isArray(data.chapters) || data.chapters.length < 16) {
  throw new Error("Expected at least 16 wiki chapters, got " + (data?.chapters?.length || 0));
}
if (!data.overviewVideo || !data.overviewVideo.src) {
  throw new Error("Missing overviewVideo");
}
if (!Array.isArray(data.videos) || data.videos.length < 10) {
  throw new Error("Expected at least 10 walkthrough videos, got " + (data?.videos?.length || 0));
}
const missing = [];
const checkFile = (rel) => {
  if (!rel) return;
  const full = path.join(wikiDir, rel);
  if (!fs.existsSync(full) || fs.statSync(full).size < 1024) missing.push(rel);
};
let cueCount = 0;
for (const v of data.videos) {
  if (!v.src) missing.push("video:" + v.id);
  else {
    checkFile(v.src);
    checkFile(v.poster);
    cueCount += (v.cues || []).length;
    if (!(v.cues || []).length) missing.push("cues:" + v.id);
  }
}
let clipCount = 0;
for (const ch of data.chapters) {
  for (const st of ch.steps || []) {
    if (st.clip && st.clip.src) {
      clipCount += 1;
      checkFile(st.clip.src);
      checkFile(st.clip.poster);
    } else {
      missing.push("clip:" + ch.id + ":" + st.title);
    }
  }
}
if (missing.length) throw new Error("Missing or empty wiki assets: " + missing.join(", "));
console.log(JSON.stringify({ videos: data.videos.length, chapters: data.chapters.length, clips: clipCount, cues: cueCount }));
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
            self.assertEqual(stats["videos"], 10)
            self.assertGreaterEqual(stats["chapters"], 16)
            self.assertEqual(stats["clips"], 66)
            self.assertGreaterEqual(stats["cues"], 180)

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

    def test_wiki_dynamic_dropin_fusion_and_fallback_guide_page(self) -> None:
        """验证精简仅程序版缺省访问 /wiki/ 展示零脚本融合引导页，放入 wiki/ 后同一运行实例零重启即刻激活且阻断目录穿越."""
        old_env = os.environ.get("DATAOG_WIKI_DIR")
        try:
            with tempfile.TemporaryDirectory(prefix="dataog_wiki_dropin_") as tmp:
                priv_dir = os.path.join(tmp, "vault")
                os.environ["DATAOG_WIKI_DIR"] = "__DISABLED__"
                app = create_app(private_root=priv_dir)
                client = TestClient(app)

                # 1. /wiki 重定向至 /wiki/index.html
                r_redir = client.get("/wiki")
                self.assertEqual(r_redir.status_code, 307)
                self.assertEqual(r_redir.headers.get("location"), "/wiki/index.html")

                # 2. 精简版未放入 wiki/ 时，/wiki/index.html 呈现 Apple HIG 零脚本引导页
                r_guide = client.get("/wiki/index.html")
                self.assertEqual(r_guide.status_code, 200)
                self.assertIn("DataOG-Wiki-Offline-v", r_guide.text)
                self.assertIn("重新检测手册", r_guide.text)
                self.assertNotIn("<script", r_guide.text.lower())
                self.assertEqual(r_guide.headers.get("x-content-type-options"), "nosniff")
                self.assertIn("script-src 'self'", r_guide.headers.get("content-security-policy") or "")

                # 3. 缺省态请求子资源返回 404 JSON
                r_missing = client.get("/wiki/media/videos/vid-overview.mp4")
                self.assertEqual(r_missing.status_code, 404)

                # 4. 模拟运行期直接解压放入 wiki/（不重建 app 实例，零重启秒融合！）
                dropped_wiki = os.path.join(tmp, "wiki")
                os.makedirs(dropped_wiki, exist_ok=True)
                with open(os.path.join(dropped_wiki, "index.html"), "w", encoding="utf-8") as fh:
                    fh.write("<!doctype html><html><body>HOT_FUSED_WIKI_OK</body></html>")
                os.environ["DATAOG_WIKI_DIR"] = dropped_wiki

                r_live = client.get("/wiki/index.html")
                self.assertEqual(r_live.status_code, 200)
                self.assertIn("HOT_FUSED_WIKI_OK", r_live.text)

                # 5. 目录穿越防护
                r_trav = client.get("/wiki/..%2F..%2Fapp.py")
                self.assertEqual(r_trav.status_code, 404)
        finally:
            if old_env is None:
                os.environ.pop("DATAOG_WIKI_DIR", None)
            else:
                os.environ["DATAOG_WIKI_DIR"] = old_env

    def test_wiki_offline_zip_inno_setup_zero_admin_and_ci_artifacts(self) -> None:
        """验证独立离线可融合 Wiki 压缩包、Inno Setup 免权限安装包脚本 (UTF-8 BOM + PrivilegesRequired=lowest) 及四产物 CI 编排."""
        import zipfile

        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with tempfile.TemporaryDirectory(prefix="dataog_wiki_zip_") as td:
            out_zip = os.path.join(td, "DataOG-Wiki-Offline-v4.9.1.zip")
            meta = build_exe.build_wiki_offline_zip(project_root, out_zip, version="4.9.1")
            self.assertTrue(os.path.isfile(out_zip))
            self.assertGreaterEqual(meta["file_count"], 80)

            with zipfile.ZipFile(out_zip, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("如何打开与融合至DataOG.txt", names)
                self.assertIn("wiki/index.html", names)
                self.assertIn("wiki/assets/js/wiki_data.js", names)
                self.assertIn("wiki/media/videos/vid-overview.mp4", names)
                # MP4 / WebP 采用 ZIP_STORED 秒级免二次重压，HTML 采用 ZIP_DEFLATED
                self.assertEqual(
                    zf.getinfo("wiki/media/videos/vid-overview.mp4").compress_type,
                    zipfile.ZIP_STORED,
                )
                self.assertEqual(
                    zf.getinfo("wiki/index.html").compress_type,
                    zipfile.ZIP_DEFLATED,
                )
                # 解压至模拟安装目录后 wiki/index.html 自动与 DataOG.exe 同级融合
                sim_app = os.path.join(td, "DataOG")
                os.makedirs(sim_app, exist_ok=True)
                zf.extract("wiki/index.html", sim_app)
                self.assertTrue(os.path.isfile(os.path.join(sim_app, "wiki", "index.html")))

        # 校验 Windows 免权限 Inno Setup 脚本
        iss_path = os.path.join(project_root, "installer", "DataOG.iss")
        self.assertTrue(os.path.isfile(iss_path))
        with open(iss_path, "rb") as fh:
            iss_raw = fh.read()
        self.assertTrue(iss_raw.startswith(b"\xef\xbb\xbf"), "installer/DataOG.iss 必须带 UTF-8 BOM 以防英文 CI 乱码")
        iss_txt = iss_raw.decode("utf-8-sig")
        self.assertIn("PrivilegesRequired=lowest", iss_txt)
        self.assertIn(r"DefaultDirName={localappdata}\Programs\DataOG", iss_txt)
        self.assertNotIn("PrivilegesRequired=admin", iss_txt)
        self.assertNotIn("{autopf}", iss_txt)

        # 校验 CI 编排产出全部四类发行物
        ci_path = os.path.join(project_root, ".github", "workflows", "ci.yml")
        with open(ci_path, encoding="utf-8") as fh:
            ci_txt = fh.read()
        for token in ("SETUP_EXE_PATH", "ZIP_PATH", "WIKI_ZIP_PATH", "UPDATE_ZIP_PATH", "build_windows_setup_installer"):
            self.assertIn(token, ci_txt)

    def test_wiki_studio_stale_chapter_detection_and_asset_audit(self) -> None:
        """验证 tools/wiki_studio/ 代码变更→受影响章节精准感知、零依赖全资产核验及零个人路径污染."""
        from tools.wiki_studio import cli as ws_cli

        # 1. 仅改动文档/单测/构建脚本时，不误报章节过时
        clean_rep = ws_cli.compute_stale_report(
            changed_files=["README.md", "CHANGELOG.md", "tests/test_core.py", "build_exe.py", "installer/DataOG.iss"],
            use_changelog=False,
        )
        self.assertFalse(clean_rep["needs_rerecord"])
        self.assertEqual(clean_rep["stale_chapters"], [])
        self.assertEqual(clean_rep["stale_videos"], [])

        # 2. 改动 XML 改写与数据探查编辑弹窗时，精准命中 ch09/ch10 与对应应用串讲视频
        stale_rep = ws_cli.compute_stale_report(
            changed_files=[
                "modules/standard_migrator/xml_rewriter.py",
                "static/js/views/explorer/data_editor_modals.js",
            ],
            use_changelog=False,
        )
        self.assertTrue(stale_rep["needs_rerecord"])
        stale_ids = [x["id"] for x in stale_rep["stale_chapters"]]
        self.assertEqual(stale_ids, ["ch09-code-adjust", "ch10-sql-editor"])
        self.assertEqual(len(stale_rep["fresh_chapters"]), 14)
        stale_vids = [x["id"] for x in stale_rep["stale_videos"]]
        self.assertIn("vid-standard", stale_vids)
        self.assertIn("vid-explorer", stale_vids)
        self.assertIn("vid-overview", stale_vids)

        # 2b. 改动官方扩展插件源码时，精准命中对应插件章节与插件串讲视频
        plg_rep = ws_cli.compute_stale_report(
            changed_files=[
                "plugins/toolkit/backend/service.py",
                "plugins/data_migrator/frontend/view.js",
            ],
            use_changelog=False,
        )
        self.assertTrue(plg_rep["needs_rerecord"])
        self.assertEqual(
            [x["id"] for x in plg_rep["stale_chapters"]],
            ["ch14-plugin-toolkit", "ch15-plugin-data-migrator"],
        )
        plg_vids = [x["id"] for x in plg_rep["stale_videos"]]
        self.assertIn("vid-plugin-toolkit", plg_vids)
        self.assertIn("vid-plugin-data-migrator", plg_vids)
        self.assertIn("vid-overview", plg_vids)

        # 3. 基于近期 CHANGELOG 新增版本条目的智能判定测试（5.0.0 -> 5.1.0）
        fake_cl = (
            "# Changelog\n\n"
            "## [5.1.0] - 2026-12-20\n"
            "### Added\n"
            "- **数据比对新增白名单模板与一致性核对导出增强**：支持自定义白名单复用。\n\n"
            "## [5.0.0] - 2026-12-09\n"
            "### Added\n"
            "- 既有版本基线。\n"
        )
        cl_rep = ws_cli.compute_stale_report(
            since_version="5.0.0",
            changed_files=[],
            changelog_text=fake_cl,
            use_changelog=True,
        )
        self.assertTrue(cl_rep["needs_rerecord"])
        self.assertEqual(cl_rep["changelog_versions"], ["5.1.0"])
        self.assertEqual([x["id"] for x in cl_rep["stale_chapters"]], ["ch08-cross-compare"])
        self.assertEqual([x["id"] for x in cl_rep["stale_videos"]], ["vid-comparator"])

        # 4. 零依赖校验 wiki/ 全量媒体资产零缺失、零孤立、零 XSS、零制作提示词与旧银行名
        audit = ws_cli.verify_wiki_assets()
        self.assertTrue(audit["ok"], f"wiki 资产自检失败: {audit}")
        self.assertEqual(audit["missing"], [])
        self.assertEqual(audit["orphans"], [])
        self.assertEqual(audit["videos_count"], 10)
        self.assertEqual(audit["clips_count"], 66)
        self.assertEqual(audit["referenced_media"], 152)

        # 4. 校验 tools/wiki_studio/ 严禁硬编码个人目录路径
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        studio_root = os.path.join(project_root, "tools", "wiki_studio")
        for r, _, fs in os.walk(studio_root):
            for fname in fs:
                if fname.endswith((".py", ".json", ".md")):
                    with open(os.path.join(r, fname), encoding="utf-8") as fh:
                        content = fh.read()
                    self.assertNotIn("/Users/artxom", content, f"{fname} 泄露个人路径")
                    self.assertNotIn(".gemini/antigravity", content, f"{fname} 泄露临时工作路径")

    def test_wiki_studio_polyphone_pronunciation_engine_and_cli_audit(self) -> None:
        """验证汉语多音字双轨纠偏引擎（字幕零泄露、Edge单音同音字、Azure原生SSML phoneme、安全词保护与CLI审计）."""
        from tools.wiki_studio import cli as ws_cli
        from tools.wiki_studio.pronunciation import (
            audit_texts,
            extract_film_video_narrations,
            get_default_engine,
            prepare_azure_ssml,
            prepare_edge_tts_text,
            strip_pronunciation_markup,
        )

        eng = get_default_engine()

        # 1. 高频银行/数仓多音字精确纠偏，同时保护执行/运行/数据/查数据/调整/重要不被误改
        sample = (
            "在全行与农商行推广标准后，执行队列支持单行与多行修改、行内编辑与行存建表，"
            "确保1500行记录一行不丢且零缺行；无需来回重填密码，支持去重与多重校验、"
            "一键重载、接口回调及位长校验；日常查数与查数据并行运行，重点调整长度参数。"
        )
        res = eng.process(sample)
        self.assertEqual(res.subtitle, sample)
        self.assertEqual(res.uncovered_risks, [])
        for expected in (
            "全航",
            "农商航",
            "单航",
            "多航",
            "航内编辑",
            "航存",
            "1500航",
            "一航不丢",
            "缺航",
            "崇填",
            "去崇",
            "多崇叫验",
            "崇宰",
            "回掉",
            "位常叫验",
            "日常查述",
        ):
            self.assertIn(expected, res.edge_text)
        # 安全词绝不误伤
        for protected in ("执行队列", "查数据", "并行运行", "重点调整长度参数"):
            self.assertIn(protected, res.edge_text)

        # 2. 内联显式注音 {原词|pinyin} 与 {原词=口播}：字幕干净剥离、Edge 转单音字、Azure 出原生 <phoneme>
        inline_raw = "向资深{同行|tong2 hang2}演示{重跑=崇跑}与<{校|jiao4}验>流程。"
        self.assertEqual(strip_pronunciation_markup(inline_raw), "向资深同行演示重跑与<校验>流程。")
        edge_out = prepare_edge_tts_text(inline_raw)
        self.assertIn("同航", edge_out)
        self.assertIn("崇跑", edge_out)
        self.assertIn("叫验", edge_out)
        self.assertNotIn("{", edge_out)

        ssml_out = prepare_azure_ssml(inline_raw, voice="zh-CN-YunjianNeural")
        self.assertIn("xml:lang='zh-CN'", ssml_out)
        self.assertIn('<phoneme alphabet="sapi" ph="tong 2 hang 2">同行</phoneme>', ssml_out)
        self.assertIn('<sub alias="崇跑">重跑</sub>', ssml_out)
        self.assertIn('&lt;<phoneme alphabet="sapi" ph="jiao 4">校</phoneme>验&gt;', ssml_out)

        # 3. 未覆盖的高危多音字必须被风险扫描器精准拦截
        risk_rep = audit_texts([("risk_case", "需要手动设置行宽并补校口径。")])
        self.assertFalse(risk_rep["ok"])
        risk_chars = [r["char"] for r in risk_rep["items"][0]["uncovered_risks"]]
        self.assertIn("行", risk_chars)
        self.assertIn("校", risk_chars)

        # 4. 零依赖审计现行 film_videos.py 全量解说词且 --strict 退出码为 0
        import contextlib
        import io

        narrs = extract_film_video_narrations()
        self.assertGreaterEqual(len(narrs), 50)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ws_cli.main(["audit-pronunciation", "--strict", "--json"])
        self.assertEqual(rc, 0)
        cli_rep = json.loads(buf.getvalue())
        self.assertTrue(cli_rep["ok"])
        self.assertGreaterEqual(cli_rep["total_fixes"], 20)
        self.assertEqual(cli_rep["total_uncovered_risks"], 0)

    def test_wiki_zip_install_from_path_upload_layouts_security_and_frontend_entries(self) -> None:
        """端到端验证通过本地路径/上传导入 Wiki 压缩包、三类目录布局自动归一、安全防线、零重启融合及左上角菜单/设置前端交互."""
        import zipfile

        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        old_env = os.environ.get("DATAOG_WIKI_DIR")
        os.environ.pop("DATAOG_WIKI_DIR", None)

        def _make_wiki_zip(out_zip: str, *, prefix: str, version: str, marker: str, extras: dict | None = None) -> str:
            with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(
                    f"{prefix}index.html",
                    f'<!doctype html><html><head><meta name="dataog-wiki-version" content="{version}" /></head>'
                    f"<body>{marker}</body></html>",
                )
                zf.writestr(f"{prefix}assets/js/wiki_app.js", f"// {marker}\n")
                zf.writestr(f"{prefix}assets/js/wiki_data.js", f"window.DATAOG_WIKI_DATA = {{version: '{version}'}};\n")
                zf.writestr(f"{prefix}assets/css/wiki.css", "body { margin: 0; }\n")
                zf.writestr(f"{prefix}media/videos/vid-overview.mp4", b"0" * 2048)
                zf.writestr(f"{prefix}media/clips/ch01_step01.mp4", b"1" * 1536)
                if extras:
                    for rel_k, val in extras.items():
                        zf.writestr(rel_k, val)
            return out_zip

        try:
            with tempfile.TemporaryDirectory(prefix="dataog_wiki_inst_") as tmp:
                priv_root = os.path.join(tmp, "vault_secret_xyz")
                app_dir = os.path.join(tmp, "DataOG_App")
                os.makedirs(app_dir, exist_ok=True)
                app = create_app(private_root=priv_root, install_dir=app_dir)
                ctx = app.state.platform_ctx
                try:
                    # 1. 未激活态调用写接口被 Gate 1/2 严格拦截 401
                    unauth = TestClient(app, auto_activate=False)
                    self.assertEqual(unauth.get("/api/platform/wiki/status").status_code, 401)
                    self.assertEqual(
                        unauth.post("/api/platform/wiki/install-path", json={"zip_path": "/tmp/a.zip"}).status_code,
                        401,
                    )

                    # 2. 已激活态初始未安装，/wiki/index.html 返回零脚本引导页（提示新入口）
                    client = TestClient(app, auto_activate=True)
                    r_st0 = client.get("/api/platform/wiki/status")
                    self.assertEqual(r_st0.status_code, 200)
                    self.assertFalse(r_st0.json()["wiki"]["installed"])

                    r_boot0 = client.get("/api/platform/bootstrap")
                    self.assertEqual(r_boot0.status_code, 200)
                    self.assertFalse(r_boot0.json()["wiki_status"]["installed"])

                    r_guide = client.get("/wiki/index.html")
                    self.assertEqual(r_guide.status_code, 200)
                    self.assertIn("指定 Wiki 压缩包", r_guide.text)
                    self.assertNotIn("<script", r_guide.text.lower())

                    # 3. 布局一：官方 DataOG-Wiki-Offline-v5.1.2.zip（顶层含说明 txt + wiki/ 目录），并验证带引号路径清洗
                    zip_std = _make_wiki_zip(
                        os.path.join(tmp, "DataOG-Wiki-Offline-v5.1.2.zip"),
                        prefix="wiki/",
                        version="5.1.2",
                        marker="WIKI_STD_LAYOUT_OK",
                        extras={"如何打开与融合至DataOG.txt": "readme"},
                    )
                    r_inst1 = client.post(
                        "/api/platform/wiki/install-path",
                        json={"zip_path": f'  "{zip_std}"  '},
                    )
                    self.assertEqual(r_inst1.status_code, 200, r_inst1.text)
                    body1 = r_inst1.json()
                    self.assertTrue(body1["ok"])
                    self.assertTrue(body1["wiki"]["installed"])
                    self.assertEqual(body1["wiki"]["version"], "5.1.2")
                    self.assertEqual(body1["wiki"]["video_count"], 1)
                    self.assertEqual(body1["wiki"]["clip_count"], 1)
                    self.assertNotIn("vault_secret_xyz", r_inst1.text)
                    self.assertTrue(os.path.isfile(os.path.join(app_dir, "wiki", "index.html")))
                    self.assertFalse(os.path.exists(os.path.join(app_dir, "wiki", "wiki")))
                    self.assertFalse(os.path.exists(os.path.join(app_dir, "wiki", "如何打开与融合至DataOG.txt")))

                    # 零重启即刻通过 /wiki/index.html 生效
                    r_live1 = client.get("/wiki/index.html")
                    self.assertEqual(r_live1.status_code, 200)
                    self.assertIn("WIKI_STD_LAYOUT_OK", r_live1.text)

                    # 4. 布局二：嵌套外包目录 + __MACOSX 垃圾目录，通过上传接口替换更新
                    zip_nested = _make_wiki_zip(
                        os.path.join(tmp, "nested_wiki.zip"),
                        prefix="DataOG-Wiki-Offline-v5.1.2/wiki/",
                        version="5.1.2",
                        marker="WIKI_NESTED_UPLOAD_OK",
                        extras={"__MACOSX/wiki/._index.html": b"junk", "DataOG-Wiki-Offline-v5.1.2/.DS_Store": b"junk"},
                    )
                    with open(zip_nested, "rb") as fh:
                        r_up = client.post(
                            "/api/platform/wiki/upload",
                            files={"file": ("nested_wiki.zip", fh.read(), "application/zip")},
                        )
                    self.assertEqual(r_up.status_code, 200, r_up.text)
                    self.assertEqual(r_up.json()["source_mode"], "upload")
                    r_live2 = client.get("/wiki/index.html")
                    self.assertIn("WIKI_NESTED_UPLOAD_OK", r_live2.text)

                    # 5. 布局三：扁平根目录（index.html 直接位于 zip 顶层）
                    zip_flat = _make_wiki_zip(
                        os.path.join(tmp, "flat_wiki.zip"),
                        prefix="",
                        version="5.1.2",
                        marker="WIKI_FLAT_LAYOUT_OK",
                        extras={"如何打开与融合至DataOG.txt": "readme"},
                    )
                    r_inst3 = client.post("/api/platform/wiki/install-path", json={"zip_path": zip_flat})
                    self.assertEqual(r_inst3.status_code, 200, r_inst3.text)
                    self.assertIn("WIKI_FLAT_LAYOUT_OK", client.get("/wiki/index.html").text)
                    self.assertFalse(os.path.exists(os.path.join(app_dir, "wiki", "如何打开与融合至DataOG.txt")))

                    # 6. 安全守卫：Zip-Slip / 可执行文件扩展名 / 非法包 / 路径错误均拒绝且完好保留既有 wiki/
                    zip_slip = os.path.join(tmp, "evil_slip.zip")
                    with zipfile.ZipFile(zip_slip, "w") as zf:
                        zf.writestr("../escape.txt", "boom")
                        zf.writestr("wiki/index.html", "<html>Data.O.G</html>")
                    self.assertEqual(
                        client.post("/api/platform/wiki/install-path", json={"zip_path": zip_slip}).status_code,
                        400,
                    )

                    zip_exe = _make_wiki_zip(
                        os.path.join(tmp, "evil_exe.zip"),
                        prefix="wiki/",
                        version="5.1.2",
                        marker="BAD",
                        extras={"wiki/evil.exe": b"MZ"},
                    )
                    self.assertEqual(
                        client.post("/api/platform/wiki/install-path", json={"zip_path": zip_exe}).status_code,
                        400,
                    )

                    zip_unrelated = os.path.join(tmp, "unrelated.zip")
                    with zipfile.ZipFile(zip_unrelated, "w") as zf:
                        zf.writestr("notes.txt", "not a wiki")
                    self.assertEqual(
                        client.post("/api/platform/wiki/install-path", json={"zip_path": zip_unrelated}).status_code,
                        400,
                    )

                    self.assertEqual(
                        client.post("/api/platform/wiki/install-path", json={"zip_path": os.path.join(tmp, "no_such.zip")}).status_code,
                        400,
                    )
                    self.assertEqual(
                        client.post("/api/platform/wiki/install-path", json={"zip_path": app_dir}).status_code,
                        400,
                    )
                    # 既有已安装手册不受任何非法包影响
                    self.assertIn("WIKI_FLAT_LAYOUT_OK", client.get("/wiki/index.html").text)
                finally:
                    ctx.close()
        finally:
            if old_env is None:
                os.environ.pop("DATAOG_WIKI_DIR", None)
            else:
                os.environ["DATAOG_WIKI_DIR"] = old_env

        # 7. Node.js 验证左上角系统菜单「指定 Wiki 压缩包…」与「系统配置 → 版本与升级」Wiki 卡片端到端调用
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
    this.value = "";
    this.hidden = false;
    this.disabled = false;
    this.open = false;
    const self = this;
    this.classList = {
      add(...cs) { self.className = [...new Set([...(self.className||"").split(/\s+/).filter(Boolean), ...cs])].join(" "); },
      remove(...cs) { const s = new Set(cs); self.className = (self.className||"").split(/\s+/).filter(x => x && !s.has(x)).join(" "); },
      contains(c) { return (self.className||"").split(/\s+/).includes(c); },
    };
  }
  appendChild(c) { if (c) this.children.push(c); return c; }
  append(...ns) { for (const n of ns) if (n) this.children.push(n); }
  replaceChildren(...ns) { this.children = ns.filter(Boolean); }
  setAttribute(k, v) { this.attributes.set(k, String(v)); }
  getAttribute(k) { return this.attributes.get(k) ?? null; }
  addEventListener(e, fn) { (this.listeners.get(e) || this.listeners.set(e, []).get(e)).push(fn); }
  removeEventListener() {}
  contains() { return false; }
  showModal() { this.open = true; }
  close(v) { this.open = false; this.returnValue = v || ""; }
}

function collectText(node) {
  let out = node?.textContent || "";
  for (const c of node?.children || []) out += " " + collectText(c);
  return out;
}

function findNode(node, pred) {
  if (!node) return null;
  if (pred(node)) return node;
  for (const c of node.children || []) {
    const hit = findNode(c, pred);
    if (hit) return hit;
  }
  return null;
}

const byId = new Map([
  ["global-modal", new MockNode("dialog")],
  ["global-modal-title", new MockNode("h3")],
  ["global-modal-body", new MockNode("div")],
  ["global-modal-footer", new MockNode("div")],
  ["global-modal-close", new MockNode("button")],
  ["toast-container", new MockNode("div")],
]);

const fetchCalls = [];
globalThis.Node = MockNode;
globalThis.HTMLDialogElement = function () {};
globalThis.HTMLDialogElement.prototype = { closedBy: "any" };
globalThis.window = {
  open() { return { focus() {} }; },
  addEventListener() {},
  removeEventListener() {},
};
globalThis.document = {
  createElement: (tag) => new MockNode(tag),
  createElementNS: (_ns, tag) => new MockNode(tag),
  createTextNode: (t) => Object.assign(new MockNode("#text"), { textContent: String(t) }),
  getElementById: (id) => byId.get(id) || null,
  querySelector: () => null,
  addEventListener() {},
  removeEventListener() {},
};
globalThis.fetch = async (url, init = {}) => {
  fetchCalls.push({ url: String(url), method: init.method || "GET", body: init.body || null });
  if (String(url).includes("/api/platform/wiki/install-path")) {
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      async json() {
        return {
          ok: true,
          message: "离线功能演示手册已解压至程序目录/wiki",
          extracted_files: 157,
          extracted_mb: 75.2,
          wiki: { installed: true, version: "5.1.2", file_count: 157, video_count: 10, clip_count: 66, total_mb: 75.2, target_label: "程序目录/wiki" },
        };
      },
    };
  }
  return {
    ok: true,
    status: 200,
    headers: { get: () => "application/json" },
    async json() {
      return {
        ok: true,
        wiki: { installed: false, version: "", file_count: 0, video_count: 0, clip_count: 0, total_mb: 0, target_label: "程序目录/wiki" },
      };
    },
  };
};

const root = process.argv[1];
const { store } = await import(pathToFileURL(path.join(root, "static/js/core/state.js")).href);
const { SystemMenuController } = await import(pathToFileURL(path.join(root, "static/js/ui/system_menu.js")).href);
const { UpdatesView } = await import(pathToFileURL(path.join(root, "static/js/views/updates_view.js")).href);

store.updateWikiStatus({ installed: false, version: "" });
const btn = new MockNode("button");
const menu = new MockNode("div");
const ctrl = new SystemMenuController({ buttonEl: btn, menuEl: menu, isAuthorizedFn: () => true });

// 1. 左上角系统菜单同时含「功能演示手册」与「指定 Wiki 压缩包…」
const zipItem = menu.children.find((c) => collectText(c).includes("指定 Wiki 压缩包"));
if (!zipItem) throw new Error("System menu missing 指定 Wiki 压缩包 item");
for (const fn of zipItem.listeners.get("click") || []) fn();
if (!byId.get("global-modal").open) throw new Error("Expected Wiki zip modal to open");
const pathInput = findNode(byId.get("global-modal-body"), (n) => n.tagName === "INPUT");
if (!pathInput) throw new Error("Missing path input in Wiki zip dialog");
for (const fn of pathInput.listeners.get("input") || []) fn({ target: { value: "D:\\Downloads\\DataOG-Wiki-Offline-v5.1.2.zip" } });
const submitBtn = findNode(byId.get("global-modal-footer"), (n) => n.tagName === "BUTTON" && collectText(n).includes("解压至程序目录"));
if (!submitBtn) throw new Error("Missing submit button in Wiki zip dialog");
for (const fn of submitBtn.listeners.get("click") || []) await fn();
if (!store.state.wikiStatus?.installed) throw new Error("Expected store.state.wikiStatus.installed === true");
if (!collectText(byId.get("global-modal-body")).includes("离线手册已解压就绪")) {
  throw new Error("Expected crisp receipt inside Wiki dialog");
}
ctrl.destroy();

// 2. 设置 → 版本与升级 视图包含「离线功能演示手册 (Wiki)」卡片且支持输入路径解压
const uv = new UpdatesView();
uv.render();
const uvText = collectText(uv.root);
if (!uvText.includes("离线功能演示手册 (Wiki)") || !uvText.includes("解压安装") || !uvText.includes("浏览 .zip 文件")) {
  throw new Error("UpdatesView missing Wiki zip installer controls");
}
uv.wikiZipPath = "/tmp/DataOG-Wiki-Offline-v5.1.2.zip";
await uv.installWikiByPath();
const installCalls = fetchCalls.filter((c) => c.url.includes("/api/platform/wiki/install-path"));
if (installCalls.length < 2) {
  throw new Error("Expected both system menu and settings to call /api/platform/wiki/install-path");
}
console.log("WIKI_ZIP_FRONTEND_OK");
"""
            proc = subprocess.run(
                ["node", "--input-type=module", "-e", node_script, project_root],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, f"STDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
            self.assertIn("WIKI_ZIP_FRONTEND_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
