"""Data.O.G Wiki 离线 (file://) + 内嵌系统菜单 (http://) 双模式真实浏览器 E2E 验收与视觉巡检脚本."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

from playwright.sync_api import sync_playwright

from tools.wiki_studio.paths import BASE_URL, REPO_ROOT, find_chromium_executable, get_work_root
OUT_DIR = get_work_root("wiki_audit_shots")
EDGE_PATH = find_chromium_executable()


def _attach_error_collectors(page: Any, errors: List[str]) -> None:
    page.on("pageerror", lambda exc: errors.append(f"PAGEERROR: {exc}"))
    page.on(
        "console",
        lambda msg: errors.append(f"CONSOLE[{msg.type}]: {msg.text}")
        if msg.type in ("error",)
        else None,
    )


def verify_offline() -> Dict[str, Any]:
    errors: List[str] = []
    file_url = (REPO_ROOT / "wiki" / "index.html").resolve().as_uri()
    report: Dict[str, Any] = {"url": file_url, "checks": {}}

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=EDGE_PATH, headless=True, args=["--no-sandbox"])
        ctx = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
        page = ctx.new_page()
        page.set_default_timeout(15000)
        _attach_error_collectors(page, errors)

        page.goto(file_url, wait_until="load")
        page.wait_for_timeout(1200)

        # 1. 首页总览与预告片视频
        page.screenshot(path=str(OUT_DIR / "wiki_offline_overview_light.png"))
        hero_video = page.evaluate(
            """async () => {
                const v = document.querySelector("video");
                if (!v) return null;
                if (v.readyState < 1) {
                    await new Promise((res) => {
                        v.addEventListener("loadedmetadata", res, { once: true });
                        setTimeout(res, 4000);
                    });
                }
                return { readyState: v.readyState, duration: v.duration, videoWidth: v.videoWidth, videoHeight: v.videoHeight };
            }"""
        )
        report["checks"]["overview_video"] = hero_video
        imgs = page.evaluate(
            """() => Array.from(document.querySelectorAll("img")).map(i => ({
                src: i.getAttribute("src"), complete: i.complete, w: i.naturalWidth, h: i.naturalHeight
            }))"""
        )
        broken_overview = [x for x in imgs if not x["complete"] or x["w"] <= 0]
        report["checks"]["overview_images_total"] = len(imgs)
        report["checks"]["overview_images_broken"] = broken_overview

        # 2. 进入 ch06 与 ch10 验证视频元数据、同步字幕跳转、截图完整性与 Lightbox
        for ch_id in ("ch06-std-migrate", "ch10-sql-editor", "ch13-ai-assistant"):
            page.evaluate(f"location.hash = '#chapter/{ch_id}'")
            page.wait_for_timeout(1000)

            vid_info = page.evaluate(
                """async () => {
                    const v = document.querySelector("video");
                    if (!v) return null;
                    if (v.readyState < 1) {
                        await new Promise((res) => {
                            v.addEventListener("loadedmetadata", res, { once: true });
                            setTimeout(res, 4000);
                        });
                    }
                    return { readyState: v.readyState, duration: v.duration, w: v.videoWidth, h: v.videoHeight };
                }"""
            )
            ch_imgs = page.evaluate(
                """() => Array.from(document.querySelectorAll("main img")).map(i => ({
                    src: i.getAttribute("src"), complete: i.complete, w: i.naturalWidth
                }))"""
            )
            broken = [x for x in ch_imgs if not x["complete"] or x["w"] <= 0]
            report["checks"][ch_id] = {
                "video": vid_info,
                "images": len(ch_imgs),
                "broken": broken,
            }

            if ch_id == "ch06-std-migrate":
                page.screenshot(path=str(OUT_DIR / "wiki_offline_ch06_theatre.png"))
                # 点击第 3 条同步字幕验证视频精准 Seek
                cue_btn = page.locator(".cue-row, .cue-item, .transcript-cue, [data-cue-start]").nth(2)
                if cue_btn.count() > 0:
                    cue_btn.click()
                    page.wait_for_timeout(450)
                    seek_t = page.evaluate("document.querySelector('video')?.currentTime || 0")
                    report["checks"]["cue_seek_time"] = round(float(seek_t), 2)
                # 滚动并打开 Lightbox
                first_shot = page.locator("main img").first
                if first_shot.count() > 0:
                    first_shot.scroll_into_view_if_needed()
                    page.wait_for_timeout(350)
                    page.screenshot(path=str(OUT_DIR / "wiki_offline_ch06_steps.png"))
                    first_shot.click()
                    page.wait_for_timeout(450)
                    page.screenshot(path=str(OUT_DIR / "wiki_offline_lightbox.png"))
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(250)

        # 3. 切换「视频影院」+ 深色模式验收
        cinema_btn = page.locator("button", has_text="视频影院").first
        if cinema_btn.count() > 0:
            cinema_btn.click()
            page.wait_for_timeout(800)
        theme_btn = page.locator('button[aria-label*="主题"], button[title*="主题"], #theme-toggle, .theme-btn').first
        if theme_btn.count() > 0:
            theme_btn.click()
            page.wait_for_timeout(400)
        page.screenshot(path=str(OUT_DIR / "wiki_offline_cinema_dark.png"))
        cinema_cards = page.locator("main img").count()
        broken_cinema = page.evaluate(
            """() => Array.from(document.querySelectorAll("main img")).filter(i => !i.complete || i.naturalWidth <= 0).map(i => i.getAttribute("src"))"""
        )
        report["checks"]["cinema_posters"] = cinema_cards
        report["checks"]["cinema_broken"] = broken_cinema

        # 切回浅色并验收 Spotlight ⌘K 搜索
        if theme_btn.count() > 0:
            theme_btn.click()
            page.wait_for_timeout(250)
        search_btn = page.locator('button:has-text("检索"), button:has-text("搜索"), #btn-search').first
        if search_btn.count() > 0:
            search_btn.click()
            page.wait_for_timeout(300)
            s_in = page.locator("dialog[open] input").first
            if s_in.count() > 0:
                s_in.fill("保序重建")
                page.wait_for_timeout(350)
                hits = page.locator("dialog[open] .search-result-btn, dialog[open] button.spotlight-result, dialog[open] .spotlight-results button").count()
                report["checks"]["spotlight_hits"] = hits
                page.screenshot(path=str(OUT_DIR / "wiki_offline_spotlight.png"))
                page.keyboard.press("Escape")

        browser.close()

    report["errors"] = errors
    return report


def verify_embedded(base_url: str) -> Dict[str, Any]:
    errors: List[str] = []
    wiki_errors: List[str] = []
    report: Dict[str, Any] = {"base_url": base_url, "checks": {}}

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=EDGE_PATH, headless=True, args=["--no-sandbox"])
        ctx = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
        page = ctx.new_page()
        page.set_default_timeout(15000)
        _attach_error_collectors(page, errors)

        page.goto(base_url, wait_until="networkidle")
        page.wait_for_timeout(700)

        # 点开左上角 Data.O.G 系统菜单
        sys_btn = page.locator("#btn-menubar-home").first
        sys_btn.click()
        page.wait_for_timeout(450)
        page.screenshot(path=str(OUT_DIR / "embedded_system_menu.png"))

        wiki_item = page.locator("#menubar-apple-menu button", has_text="功能演示手册").first
        report["checks"]["menu_item_visible"] = wiki_item.is_visible()

        with ctx.expect_page(timeout=10000) as popup_info:
            wiki_item.click()
        wiki_page = popup_info.value
        _attach_error_collectors(wiki_page, wiki_errors)
        wiki_page.wait_for_load_state("networkidle")
        wiki_page.wait_for_timeout(1000)

        report["checks"]["popup_url"] = wiki_page.url
        back_btn = wiki_page.locator("a, button", has_text="返回工作台").first
        report["checks"]["back_to_workbench_visible"] = back_btn.count() > 0 and back_btn.is_visible()

        vid_info = wiki_page.evaluate(
            """async () => {
                const v = document.querySelector("video");
                if (!v) return null;
                if (v.readyState < 1) {
                    await new Promise((res) => {
                        v.addEventListener("loadedmetadata", res, { once: true });
                        setTimeout(res, 4000);
                    });
                }
                return { readyState: v.readyState, duration: v.duration, w: v.videoWidth, h: v.videoHeight };
            }"""
        )
        report["checks"]["embedded_video"] = vid_info
        wiki_page.screenshot(path=str(OUT_DIR / "embedded_wiki_parallel_window.png"))

        browser.close()

    report["main_errors"] = errors
    report["wiki_errors"] = wiki_errors
    return report


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "both"
    out: Dict[str, Any] = {}
    if mode in ("offline", "both"):
        out["offline"] = verify_offline()
    if mode in ("embedded", "both"):
        out["embedded"] = verify_embedded(BASE_URL)
    print(json.dumps(out, ensure_ascii=False, indent=2))
