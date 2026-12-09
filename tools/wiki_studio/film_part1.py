"""Part 1 实景录制：ch00 全景导览、ch01 桌面与授权、ch02 连接驱动外观、ch03 工作区与版本同步、ch04 AI/知识库/插件/升级诊断."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

from playwright.sync_api import sync_playwright

STUDIO_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(STUDIO_DIR))

from tools.wiki_studio.media_engine import (  # noqa: E402
    CURSOR_INIT_JS,
    CursorHelper,
    SceneSpec,
    VIDEO_H,
    VIDEO_W,
    compose_final_video,
    synthesize_scenes,
)

from tools.wiki_studio.paths import BASE_URL, DEMO_FILES_DIR as DEMO_FILES, MANIFESTS_DIR, REPO_ROOT, WIKI_MEDIA, find_chromium_executable, get_work_root
WORK_ROOT = get_work_root("renders_part1")
EDGE_PATH = find_chromium_executable()


def _active_win(page: Any) -> Any:
    return page.locator("#window-host > *:not([hidden])").first


def _open_dock(page: Any, cur: CursorHelper, app_id: str, wait_ms: int = 550) -> None:
    btn = page.locator(f'#os-dock button[data-app-id="{app_id}"]')
    cur.click(btn, pause_ms=wait_ms)


def _open_settings_section(page: Any, cur: CursorHelper, label: str, wait_ms: int = 500) -> None:
    nav = _active_win(page).locator(".mac-sidebar button.mac-nav-item", has_text=label).first
    cur.click(nav, pause_ms=wait_ms)


def _hold_to_pace(t_scene_start: float, target_sec: float, page: Any) -> None:
    elapsed = time.monotonic() - t_scene_start
    rem = target_sec - elapsed
    if rem > 0.05:
        page.wait_for_timeout(int(rem * 1000))


def _record_chapter(
    *,
    chapter_id: str,
    chapter_badge: str,
    chapter_title: str,
    chapter_subtitle: str,
    scenes: List[SceneSpec],
    setup_fn: Any = None,
) -> Dict[str, Any]:
    work_dir = WORK_ROOT / chapter_id
    work_dir.mkdir(parents=True, exist_ok=True)
    print(f"\n[录制] === {chapter_id}: {chapter_title} ===", flush=True)

    # 1. 预合成所有场景磁性男声配音与精准时长
    synth_scenes = synthesize_scenes(scenes, str(work_dir / "audio"))
    print(f"  配音合成完成: {len(synth_scenes)} 个分镜, 预计纯语音 {sum(s.duration for s in synth_scenes):.1f}s", flush=True)

    raw_video_dir = work_dir / "raw_video"
    raw_video_dir.mkdir(parents=True, exist_ok=True)
    scene_starts: List[Any] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=EDGE_PATH,
            headless=True,
            args=["--no-sandbox", "--disable-gpu-sandbox"],
        )
        ctx = browser.new_context(
            viewport={"width": VIDEO_W, "height": VIDEO_H},
            device_scale_factor=2,
            record_video_dir=str(raw_video_dir),
            record_video_size={"width": VIDEO_W, "height": VIDEO_H},
        )
        ctx.add_init_script(CURSOR_INIT_JS)
        page = ctx.new_page()
        page.set_default_timeout(12000)
        video_t0 = time.monotonic()

        page.goto(BASE_URL, wait_until="networkidle")
        page.wait_for_timeout(700)
        cur = CursorHelper(page)
        cur.move_xy(720, 450, steps=2, step_ms=5)

        if setup_fn:
            setup_fn(page, cur)
            page.wait_for_timeout(300)

        trim_start_sec = max(0.0, time.monotonic() - video_t0)

        for syn in synth_scenes:
            t_sc = time.monotonic()
            t_rel = t_sc - video_t0 - trim_start_sec
            scene_starts.append((syn, max(0.0, t_rel)))
            print(f"  -> 拍摄分镜 [{syn.spec.scene_id}] (t={t_rel:.2f}s, voice={syn.duration:.2f}s)", flush=True)
            if syn.spec.action:
                syn.spec.action(page, cur, syn.duration)
            _hold_to_pace(t_sc, syn.duration + syn.spec.extra_hold, page)

        page.wait_for_timeout(500)
        raw_webm = page.video.path()
        ctx.close()
        browser.close()

    out_mp4 = str(WIKI_MEDIA / "videos" / f"{chapter_id}.mp4")
    poster_webp = str(WIKI_MEDIA / "posters" / f"{chapter_id}.webp")
    meta = compose_final_video(
        raw_webm=raw_webm,
        trim_start_sec=trim_start_sec,
        chapter_badge=chapter_badge,
        chapter_title=chapter_title,
        chapter_subtitle=chapter_subtitle,
        scene_starts=scene_starts,
        out_mp4=out_mp4,
        poster_webp=poster_webp,
        work_dir=str(work_dir / "master"),
    )
    print(
        f"  [完成] {out_mp4} | 时长 {meta['duration']:.1f}s | 体积 {meta['size_bytes']/1024/1024:.2f} MB",
        flush=True,
    )
    return {"chapter_id": chapter_id, **meta}


def film_ch00_overview() -> Dict[str, Any]:
    shots = WIKI_MEDIA / "screenshots"

    def s1(page: Any, cur: CursorHelper, _d: float) -> None:
        cur.screenshot_webp(str(shots / "ch00_desktop_hero.webp"))
        cur.move_xy(540, 860, steps=22)
        cur.move_xy(900, 860, steps=24)

    def s2(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_dock(page, cur, "standard", 650)
        vis = _active_win(page)
        cur.click(vis.locator(".win-titlebar-center button", has_text="2. 落标绑定与贯标"), 850)
        cust = vis.locator(".mac-sidebar", has_text="dwd_cust_base_info").locator("text=dwd_cust_base_info").first
        if cust.count() > 0:
            cur.click(cust, 800)
        cur.move_xy(720, 420, steps=16)

    def s3(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_dock(page, cur, "comparator", 950)
        vis = _active_win(page)
        cur.move_xy(720, 420, steps=14)
        rec_tab = vis.locator(".win-titlebar-center .seg-btn", has_text="数据核对").first
        if rec_tab.count() > 0:
            cur.click(rec_tab, 650)
            cur.move_xy(720, 460, steps=12)

    def s4(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_dock(page, cur, "explorer", 750)
        vis = _active_win(page)
        tbl = vis.locator(".mac-sidebar", has_text="dwd_loan_contract").locator("text=dwd_loan_contract").first
        if tbl.count() > 0:
            cur.move_to(tbl, steps=14)
            tbl.dblclick()
            page.wait_for_timeout(850)
        _open_dock(page, cur, "polyglot", 650)
        cur.move_xy(700, 420, steps=14)

    def s5(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_dock(page, cur, "ai_assistant", 750)
        cur.move_xy(720, 440, steps=18)
        _open_dock(page, cur, "settings", 650)
        _open_settings_section(page, cur, "版本同步", 600)

    return _record_chapter(
        chapter_id="ch00-overview",
        chapter_badge="Data.O.G v5.0.0 全景导览",
        chapter_title="企业级信创数仓治理一体化桌面",
        chapter_subtitle="六大核心应用坞 × 独立数据比对与全量核对 × 团队零密钥工作区",
        scenes=[
            SceneSpec(
                "hero",
                "macOS 桌面与六大应用坞",
                "欢迎来到 Data.O.G 5.0。这是一款以 macOS 桌面美学打造的离线数据工程与信创治理一体化平台，底部应用坞汇聚六大独立核心模块。",
                action=s1,
            ),
            SceneSpec(
                "standard_migrate",
                "数据标准与单库保序贯标",
                "在数据标准中枢，我们以启明商业银行一百六十四条金融标准为底座，自动核验华为 DWS 库表落标状态，并支持原地改表与保序原子重建。",
                action=s2,
            ),
            SceneSpec(
                "cross_compare",
                "独立「数据比对」与全量一致性核对",
                "全新独立的「数据比对」应用支持免数标直连映射、存储过程 AI 血缘追问与异构全量数据一致性核对，带白名单豁免与 Apple Pay 风格清晰回执单。",
                action=s3,
            ),
            SceneSpec(
                "explorer_polyglot",
                "数据探查在线编辑与多邻国翻译",
                "数据探查兼具 DBeaver 级在线编辑与四道硬件只读 AI 探查；多邻国支持中文智能命名与四层嵌套视图血缘穿透翻译。",
                action=s4,
            ),
            SceneSpec(
                "ai_and_vcs",
                "智能数据助手与 Git/SVN 团队同步",
                "旗舰智能数据助手融合深度思考流式输出与受控写确认门禁；配合三层分离工作区与 Git/SVN 分片同步，打造零密钥泄露的团队协作闭环。",
                action=s5,
            ),
        ],
    )


def film_ch01_desktop() -> Dict[str, Any]:
    shots = WIKI_MEDIA / "screenshots"

    def s1(page: Any, cur: CursorHelper, _d: float) -> None:
        # 展示离线授权门禁：先点击顶栏授权胶囊查看授权详情，再短暂演示锁定门禁页面后由后台安静恢复
        cur.click(page.locator("#btn-menubar-license"), 550)
        cur.screenshot_webp(str(shots / "ch01_license_dialog.webp"))
        # 锁定展示毛玻璃门禁（绝不输入明文激活码）
        lock_btn = page.locator("#global-modal button", has_text="锁定")
        if lock_btn.count() > 0:
            cur.click(lock_btn.first, 850)
            cur.screenshot_webp(str(shots / "ch01_login_gate.webp"))
            page.wait_for_timeout(1200)
            # 后台静默合法激活恢复现场（不暴露任何明文激活码）
            code = subprocess.check_output(
                [str(REPO_ROOT / "keygen" / "DataOG_Keygen"), "--global", "--days", "365", "--quiet"],
                text=True,
            ).strip()
            page.evaluate(
                """async (c) => {
                    await fetch('/api/platform/auth/activate', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({activation_code: c, login_mode: 'activation_code'})
                    });
                }""",
                code,
            )
            page.reload(wait_until="networkidle")
            page.wait_for_timeout(600)
        else:
            page.keyboard.press("Escape")

    def s2(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_dock(page, cur, "standard", 600)
        vis = _active_win(page)
        # 演示绿色最大化全屏（Dock 自动下沉）再还原
        cur.click(vis.locator(".tl-max"), 700)
        cur.click(vis.locator(".tl-max"), 550)
        # 演示黄色最小化收纳至 Dock 分隔线右侧 100% 保留现场
        cur.click(vis.locator(".tl-min"), 650)
        cur.screenshot_webp(str(shots / "ch01_dock_minimized.webp"))
        page.wait_for_timeout(600)
        # 从 Dock 右侧收纳区一键恢复
        min_item = page.locator("#os-dock .dock-minimized-item, #os-dock button.is-minimized").first
        if min_item.count() > 0:
            cur.click(min_item, 550)
        else:
            _open_dock(page, cur, "standard", 550)

    def s3(page: Any, cur: CursorHelper, _d: float) -> None:
        # ⌘K Spotlight 秒搜库表字段
        cur.click(page.locator("#btn-menubar-search"), 450)
        inp = page.locator("#spotlight-input")
        inp.fill("loan")
        page.wait_for_timeout(650)
        cur.screenshot_webp(str(shots / "ch01_spotlight_search.webp"))
        page.wait_for_timeout(900)
        cur.click(page.locator("#spotlight-close"), 350)

    def s4(page: Any, cur: CursorHelper, _d: float) -> None:
        # 顶部运行日志与深浅色主题切换
        cur.click(page.locator("#btn-menubar-logs"), 600)
        cur.screenshot_webp(str(shots / "ch01_logs_modal.webp"))
        page.wait_for_timeout(800)
        cur.click(page.locator("#logs-modal-close"), 350)
        cur.click(page.locator("#btn-toggle-theme"), 550)
        cur.click(page.locator("#btn-toggle-theme"), 450)

    def s5(page: Any, cur: CursorHelper, _d: float) -> None:
        # 左上角系统菜单：关于、开发新工具、重启后台服务
        cur.click(page.locator("#btn-menubar-home"), 550)
        cur.screenshot_webp(str(shots / "ch01_system_menu.webp"))
        page.wait_for_timeout(900)
        cur.click(page.locator("#menubar-apple-menu button", has_text="关于 Data.O.G"), 650)
        cur.screenshot_webp(str(shots / "ch01_about_dialog.webp"))
        page.wait_for_timeout(900)
        cur.close_modal_if_open(350)

    return _record_chapter(
        chapter_id="ch01-desktop",
        chapter_badge="第 01 章 · 桌面与安全授权",
        chapter_title="离线授权、macOS 桌面与全局效率工具",
        chapter_subtitle="Ed25519 非对称激活门禁 · 红黄绿窗口语义 · Spotlight 秒搜 · 左上角系统菜单",
        scenes=[
            SceneSpec(
                "license_gate",
                "离线非对称激活码门禁",
                "Data.O.G 默认开启基于非对称加密与原生护盾的离线激活门禁。未授权或手动锁定时全屏毛玻璃拦截，有效期内直通工作台，顶部胶囊随时核验到期日。",
                action=s1,
            ),
            SceneSpec(
                "window_lifecycle",
                "红黄绿窗口控制与无损最小化",
                "每个业务应用遵循 macOS 窗口语义：红键关闭销毁状态，绿键切换沉浸全屏，黄键将窗口无损收纳至底部 Dock 右侧，随时一键回到原工作现场。",
                action=s2,
            ),
            SceneSpec(
                "spotlight",
                "⌘K Spotlight 全库表秒级检索",
                "按下 Command K 或点击顶栏放大镜，即可毫秒级横跨全部数据源缓存检索表名、视图名、字段名与中文注释，一步直达目标对象。",
                action=s3,
            ),
            SceneSpec(
                "logs_and_theme",
                "执行审计日志与深浅主题切换",
                "顶栏右侧集成 SQL 执行审计日志与一键诊断导出，并支持浅色、深色与跟随系统三种外观模式即时切换。",
                action=s4,
            ),
            SceneSpec(
                "system_menu",
                "左上角苹果风系统菜单",
                "点击左上角 Data.O.G 系统菜单，可查看版本与授权详情、启动插件开发向导、管理应用插件，或一键安全重启后台服务自动无缓存重连。",
                action=s5,
            ),
        ],
    )


def film_ch02_connections() -> Dict[str, Any]:
    shots = WIKI_MEDIA / "screenshots"

    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "settings", 600)
        _open_settings_section(page, cur, "数据库连接", 550)

    def s1(page: Any, cur: CursorHelper, _d: float) -> None:
        cur.screenshot_webp(str(shots / "ch02_connections_list.webp"))
        vis = _active_win(page)
        test_btns = vis.locator("button", has_text="测试")
        cnt = min(test_btns.count(), 3)
        for i in range(cnt):
            cur.click(test_btns.nth(i), 800)
        cur.screenshot_webp(str(shots / "ch02_connections_tested.webp"))

    def s2(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        edit_btn = vis.locator("button", has_text="编辑").first
        if edit_btn.count() > 0:
            cur.click(edit_btn, 600)
            cur.screenshot_webp(str(shots / "ch02_connection_edit.webp"))
            page.wait_for_timeout(800)

    def s3(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_settings_section(page, cur, "JDBC 驱动", 600)
        cur.screenshot_webp(str(shots / "ch02_jdbc_drivers.webp"))
        cur.move_xy(780, 420, steps=18)

    def s4(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_settings_section(page, cur, "外观与图标", 600)
        cur.screenshot_webp(str(shots / "ch02_appearance.webp"))
        vis = _active_win(page)
        # 切换壁纸预设再切回默认壁纸，展示实时壁纸联动
        sonoma = vis.locator("button", has_text="Sonoma").first
        if sonoma.count() > 0:
            cur.click(sonoma, 650)
            default_btn = vis.locator("button", has_text="默认壁纸").first
            if default_btn.count() > 0:
                cur.click(default_btn, 450)

    return _record_chapter(
        chapter_id="ch02-connections",
        chapter_badge="第 02 章 · 数据源底座",
        chapter_title="多源数据库连接、JDBC 驱动与外观定制",
        chapter_subtitle="原生免 Java 双轨通道 · 端点指纹凭据隔离 · 自定义 JDBC 扩展 · 桌面外观与图标",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "test_three_engines",
                "三引擎活库连通秒测",
                "在系统配置的数据库连接分区，一次配置即可全平台共享。这里依次测试启明银行华为 DWS、星环 Inceptor 与核心 MySQL 三套活库，免 Java 原生通道全部毫秒连通。",
                action=s1,
            ),
            SceneSpec(
                "fingerprint_isolation",
                "拓扑共享与个人凭据隔离",
                "点击编辑可以看到，连接的主机端口与库拓扑随团队工作区共享，而个人账号密码严格保存在本机私有保险箱，跨工作区通过端点指纹自动安全匹配。",
                action=s2,
            ),
            SceneSpec(
                "jdbc_drivers",
                "自定义 JDBC 驱动按需懒加载",
                "遇到达梦、Oracle 或 DB2 等异构库，只需在 JDBC 驱动分区上传对应 jar 包。平台按需懒加载 JVM，无 Java 环境时绝不影响原生通道运行。",
                action=s3,
            ),
            SceneSpec(
                "appearance",
                "桌面壁纸与品牌图标定制",
                "外观与图标分区支持切换多款高质感壁纸预设，也可上传企业自定义桌面壁纸、品牌主 Logo 与各模块专属图标，所有个性化资产安全落盘本机。",
                action=s4,
            ),
        ],
    )


def film_ch03_workspaces() -> Dict[str, Any]:
    shots = WIKI_MEDIA / "screenshots"

    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "settings", 600)
        _open_settings_section(page, cur, "工作区协作", 600)

    def s1(page: Any, cur: CursorHelper, _d: float) -> None:
        cur.screenshot_webp(str(shots / "ch03_workspaces_board.webp"))
        cur.move_xy(780, 380, steps=18)

    def s2(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        merge_btn = vis.locator("button", has_text="合并同事进度").first
        if merge_btn.count() > 0:
            cur.click(merge_btn, 700)
            cur.screenshot_webp(str(shots / "ch03_merge_wizard.webp"))
            page.wait_for_timeout(900)
            cur.close_modal_if_open(350)

    def s3(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_settings_section(page, cur, "版本同步", 700)
        cur.screenshot_webp(str(shots / "ch03_vcs_sync_overview.webp"))
        cur.move_xy(780, 420, steps=18)

    def s4(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        hist_tab = vis.locator("button", has_text="版本历史").first
        if hist_tab.count() > 0:
            cur.click(hist_tab, 850)
            cur.screenshot_webp(str(shots / "ch03_vcs_history_rollback.webp"))
            page.wait_for_timeout(900)
            sync_tab = vis.locator("button", has_text="同步与配置").first
            if sync_tab.count() > 0:
                cur.click(sync_tab, 400)
        else:
            cur.screenshot_webp(str(shots / "ch03_vcs_history_rollback.webp"))

    return _record_chapter(
        chapter_id="ch03-workspaces",
        chapter_badge="第 03 章 · 团队协作与版本同步",
        chapter_title="三层存储、零密钥工作区与 Git/SVN 分片同步",
        chapter_subtitle="多工作区热切换 · 三步引导式增量合并 · 分支同名多小文件同步 · 定时保存与历史回退",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "workspace_board",
                "三层分离与多工作区管理",
                "Data.O.G 采用无状态程序包、本机私有保险箱与团队共享工作区三层分离架构。这里可随时新建、克隆、热切换工作区，并导出不含任何密码和密钥的 .dataog.db 文件。",
                action=s1,
            ),
            SceneSpec(
                "merge_wizard",
                "三步引导式合并同事进度",
                "拿到同事分享的工作区后，启动合并向导即可按模块勾选合并范围，自动按端点指纹对齐数据源，并提供仅补充、按最新保留与覆盖三种冲突策略。",
                action=s2,
            ),
            SceneSpec(
                "vcs_sharded",
                "Git/SVN 分支同名增量分片同步",
                "在版本同步中心，工作区会按业务域与库表拆分为确定性 JSON 小分片存入与分支同名的目录，每十五分钟自动增量提交，并内置精简版 SVN 命令行实现无感兜底。",
                action=s3,
            ),
            SceneSpec(
                "vcs_rollback",
                "并发智能合并与历史版本回退",
                "多人并发修改时自动执行表级智能合并，彻底告别二进制冲突。打开版本历史即可随时浏览提交记录，一键回退到任意基线快照。",
                action=s4,
            ),
        ],
    )


def film_ch04_ai_kb_plugins() -> Dict[str, Any]:
    shots = WIKI_MEDIA / "screenshots"

    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "settings", 600)
        _open_settings_section(page, cur, "AI 模型", 600)

    def s1(page: Any, cur: CursorHelper, _d: float) -> None:
        cur.screenshot_webp(str(shots / "ch04_ai_models.webp"))
        vis = _active_win(page)
        test_b = vis.locator("button", has_text="连通检测").first
        if test_b.count() > 0:
            cur.click(test_b, 750)
        probe_b = vis.locator("button", has_text="探查").first
        if probe_b.count() > 0:
            cur.click(probe_b, 950)
        cur.screenshot_webp(str(shots / "ch04_ai_model_probed.webp"))

    def s2(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_settings_section(page, cur, "参考知识库", 650)
        cur.screenshot_webp(str(shots / "ch04_knowledge_base.webp"))
        vis = _active_win(page)
        search_in = vis.locator('input[type="search"], input[placeholder*="搜索"], input[placeholder*="检索"]').first
        if search_in.count() > 0:
            cur.click(search_in, 200)
            search_in.fill("DISTRIBUTE BY HASH")
            page.keyboard.press("Enter")
            page.wait_for_timeout(650)

    def s3(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_settings_section(page, cur, "应用插件", 600)
        cur.screenshot_webp(str(shots / "ch04_plugins_center.webp"))
        # 从左上角菜单打开「开发新工具…」展示 4.0 Init SDK 向导
        cur.click(page.locator("#btn-menubar-home"), 400)
        cur.click(page.locator("#menubar-apple-menu button", has_text="开发新工具"), 650)
        cur.screenshot_webp(str(shots / "ch04_plugin_sdk_wizard.webp"))
        page.wait_for_timeout(900)
        cur.close_modal_if_open(350)

    def s4(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_settings_section(page, cur, "版本与升级", 600)
        cur.screenshot_webp(str(shots / "ch04_updates_dgp2.webp"))
        page.wait_for_timeout(900)
        _open_settings_section(page, cur, "性能诊断", 600)
        vis = _active_win(page)
        bench_b = vis.locator("button", has_text="压测").first
        if bench_b.count() == 0:
            bench_b = vis.locator("button", has_text="基准").first
        if bench_b.count() == 0:
            bench_b = vis.locator("button", has_text="检测").first
        if bench_b.count() > 0:
            cur.click(bench_b, 1400)
        cur.screenshot_webp(str(shots / "ch04_diagnostics_benchmark.webp"))

    return _record_chapter(
        chapter_id="ch04-ai-kb-plugins",
        chapter_badge="第 04 章 · 平台生态与运维",
        chapter_title="AI 模型探查、离线知识库、插件生态与系统运维",
        chapter_subtitle="OpenAI 兼容网关与四级探查 · FTS5 离线知识库 · 4.0 插件 SDK · DGP2 增量升级与性能诊断",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "llm_probe",
                "AI 模型接入与四级能力探查",
                "AI 模型分区原生内置 DeepSeek、Gemini 与自定义网关接入。除一键连通检测外，支持四级能力探查，自动识别旗舰、标准或轻量档位，为助手规划最优推理预算。",
                action=s1,
            ),
            SceneSpec(
                "knowledge_base",
                "零依赖 FTS5 离线参考知识库",
                "参考知识库内置主流数据库方言速查卡，并已导入 DWS 九点一、星环与 PostgreSQL 官方离线包。基于 FTS5 引擎实现断网毫秒级检索，精准喂给 AI 消除方言幻觉。",
                action=s2,
            ),
            SceneSpec(
                "plugins_sdk",
                "4.0 外置插件仓与一键开发新工具",
                "应用插件中心支持签名加密的 .dogapp 插件包即插即用与故障隔离。通过左上角开发新工具向导，输入名称与图标即可一键生成开箱即用的插件开发工作区。",
                action=s3,
            ),
            SceneSpec(
                "updates_diagnostics",
                "DGP2 加密增量升级与全栈性能诊断",
                "版本与升级支持不足一兆的加密混淆增量包，安全通过银行邮件网关；性能诊断则提供零写盘链路追踪与全栈压测，一键导出全量脱敏诊断报告。",
                action=s4,
            ),
        ],
    )


def main() -> None:
    results = [
        film_ch00_overview(),
        film_ch01_desktop(),
        film_ch02_connections(),
        film_ch03_workspaces(),
        film_ch04_ai_kb_plugins(),
    ]
    out_manifest = MANIFESTS_DIR / "manifest_part1.json"
    out_manifest.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[Part 1 全部完成] 清单已写入: {out_manifest}", flush=True)


if __name__ == "__main__":
    main()
