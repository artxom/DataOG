"""Data.O.G Wiki 离线 (file://) + 内嵌系统菜单 (http://) 双模式真实浏览器 E2E 验收与视觉巡检脚本."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

from playwright.sync_api import sync_playwright

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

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

        # 1. 首页总览与长版全景串讲剧院
        page.screenshot(path=str(OUT_DIR / "wiki_offline_overview_light.png"))
        hero_video = page.evaluate(
            """async () => {
                const v = document.querySelector("video.theatre-video, video");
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

        # 点击第 3 条同步文稿验证视频精准 Seek
        cue_btn = page.locator(".cue-row").nth(2)
        if cue_btn.count() > 0:
            cue_btn.scroll_into_view_if_needed()
            cue_btn.click()
            page.wait_for_timeout(450)
            seek_t = page.evaluate("document.querySelector('video.theatre-video')?.currentTime || 0")
            report["checks"]["overview_cue_seek_time"] = round(float(seek_t), 2)
            page.evaluate("document.querySelector('video.theatre-video')?.pause()")

        page.screenshot(path=str(OUT_DIR / "wiki_offline_overview_theatre.png"))

        imgs = page.evaluate(
            """() => Array.from(document.querySelectorAll("img:not([hidden])")).map(i => ({
                src: i.getAttribute("src"), complete: i.complete, w: i.naturalWidth, h: i.naturalHeight
            }))"""
        )
        broken_overview = [x for x in imgs if not x["complete"] or x["w"] <= 0]
        report["checks"]["overview_images_total"] = len(imgs)
        report["checks"]["overview_images_broken"] = broken_overview

        # 2. 进入核心操作页与官方插件页验收静音循环步骤微视频、灯箱播放与「播放本节串讲」跳转
        for ch_id in (
            "ch06-std-migrate",
            "ch08-cross-compare",
            "ch10-sql-editor",
            "ch13-ai-assistant",
            "ch14-plugin-toolkit",
            "ch15-plugin-data-migrator",
            "ch16-plugin-cbhb",
        ):
            page.evaluate(f"location.hash = '#{ch_id}'")
            page.wait_for_timeout(1100)

            clips_info = page.evaluate(
                """async () => {
                    const vids = Array.from(document.querySelectorAll("video.clip-video"));
                    const out = [];
                    for (const v of vids) {
                        if (v.readyState < 1) {
                            await new Promise((res) => {
                                v.addEventListener("loadedmetadata", res, { once: true });
                                setTimeout(res, 3500);
                            });
                        }
                        out.push({
                            src: v.getAttribute("src"),
                            readyState: v.readyState,
                            duration: Number((v.duration || 0).toFixed(2)),
                            w: v.videoWidth,
                            h: v.videoHeight,
                        });
                    }
                    return out;
                }"""
            )
            broken_clips = [c for c in clips_info if c["readyState"] < 1 or c["w"] <= 0]
            report["checks"][ch_id] = {
                "clips_total": len(clips_info),
                "clips_broken": broken_clips,
                "sample_duration": clips_info[0]["duration"] if clips_info else 0,
            }

            if ch_id in ("ch10-sql-editor", "ch14-plugin-toolkit", "ch15-plugin-data-migrator", "ch16-plugin-cbhb"):
                page.screenshot(path=str(OUT_DIR / f"wiki_offline_{ch_id}.png"))

            if ch_id == "ch08-cross-compare":
                page.screenshot(path=str(OUT_DIR / "wiki_offline_ch08_steps.png"))
                # 点击第 1 步「放大细看」验收微视频灯箱
                zoom_btn = page.locator(".clip-ctrl-btn.is-primary").first
                if zoom_btn.count() > 0:
                    zoom_btn.scroll_into_view_if_needed()
                    zoom_btn.click()
                    page.wait_for_timeout(600)
                    lb_vid = page.evaluate(
                        """() => {
                            const v = document.getElementById('lightbox-video');
                            return v ? { hidden: v.hidden, src: v.getAttribute('src'), readyState: v.readyState } : null;
                        }"""
                    )
                    report["checks"]["lightbox_video"] = lb_vid
                    page.screenshot(path=str(OUT_DIR / "wiki_offline_lightbox.png"))
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(300)

                # 点击顶部「播放本节串讲」验收应用串讲弹窗定位播放
                play_app_btn = page.locator(".chapter-video-banner button", has_text="播放本节串讲").first
                if play_app_btn.count() > 0:
                    play_app_btn.scroll_into_view_if_needed()
                    play_app_btn.click()
                    page.wait_for_timeout(650)
                    modal_open = page.evaluate("Boolean(document.getElementById('wiki-cinema-dialog')?.open)")
                    report["checks"]["chapter_to_app_video_modal"] = modal_open
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(300)

        # 3. 切换「视频影院」+ 深色模式验收 10 支串讲视频卡片与「官方插件」分组筛选
        cinema_btn = page.locator("#topbar-seg button", has_text="视频影院").first
        if cinema_btn.count() > 0:
            cinema_btn.click()
            page.wait_for_timeout(850)
        theme_btn = page.locator("#btn-theme").first
        if theme_btn.count() > 0:
            theme_btn.click()
            page.wait_for_timeout(450)
        page.screenshot(path=str(OUT_DIR / "wiki_offline_cinema_dark.png"))
        cinema_cards = page.locator("main .video-card img").count()
        broken_cinema = page.evaluate(
            """() => Array.from(document.querySelectorAll("main .video-card img")).filter(i => !i.complete || i.naturalWidth <= 0).map(i => i.getAttribute("src"))"""
        )
        report["checks"]["cinema_posters"] = cinema_cards
        report["checks"]["cinema_broken"] = broken_cinema
        plugin_filter = page.locator("main .filter-chip, main button", has_text="官方插件").first
        if plugin_filter.count() > 0:
            plugin_filter.click()
            page.wait_for_timeout(350)
            report["checks"]["cinema_plugin_filtered"] = page.locator("main .video-card").count()
            all_filter = page.locator("main .filter-chip, main button", has_text="全部").first
            if all_filter.count() > 0:
                all_filter.click()
                page.wait_for_timeout(200)

        # 切回浅色并验收 Spotlight ⌘K 搜索
        if theme_btn.count() > 0:
            theme_btn.click()
            page.wait_for_timeout(250)
        search_btn = page.locator("#btn-spotlight").first
        if search_btn.count() > 0:
            search_btn.click()
            page.wait_for_timeout(300)
            s_in = page.locator("#wiki-search-input").first
            if s_in.count() > 0:
                s_in.fill("国发银行")
                page.wait_for_timeout(350)
                hits = page.locator("#wiki-search-results button.search-hit").count()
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
