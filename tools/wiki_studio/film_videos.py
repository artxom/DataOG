"""7 支场景化串讲视频录制脚本 (film_videos.py).

构成：
1. vid-overview     : 全景导览——国发银行一天的数据治理全流程（约 3–3.5 分钟）
2. vid-settings     : 系统配置——激活、连库、团队同步与平台工具（约 3–3.5 分钟）
3. vid-standard     : 数据标准——管字典、做贯标、查回滚与改代码（约 3–3.5 分钟）
4. vid-comparator   : 数据比对——结构核对、血缘梳理与全量对数（约 2–2.5 分钟）
5. vid-explorer     : 数据探查——查表写 SQL、直接改数与 AI 查数（约 2–2.5 分钟）
6. vid-polyglot     : 多邻国——中文起表名与跨库视图翻译（约 2 分钟）
7. vid-ai-assistant : Data.O.G 智能助手——问数、调优、方案把关与复杂任务（约 2–2.5 分钟）
"""

from __future__ import annotations

import json
import re
import subprocess
import time
import urllib.request
from typing import Any, Dict, List

from playwright.sync_api import sync_playwright

from tools.wiki_studio.media_engine import (
    CURSOR_INIT_JS,
    CursorHelper,
    SceneSpec,
    VIDEO_H,
    VIDEO_W,
    compose_final_video,
    synthesize_scenes,
)
from tools.wiki_studio.paths import (
    BASE_URL,
    DEMO_FILES_DIR as DEMO_FILES,
    MANIFESTS_DIR,
    REPO_ROOT,
    WIKI_MEDIA,
    find_chromium_executable,
    get_work_root,
)

WORK_ROOT = get_work_root("renders_videos")
EDGE_PATH = find_chromium_executable()


def _active_win(page: Any) -> Any:
    return page.locator("#window-host > *:not([hidden])").first


def _open_dock(page: Any, cur: CursorHelper, app_id: str, wait_ms: int = 550) -> None:
    cur.click(page.locator(f'#os-dock button[data-app-id="{app_id}"]'), pause_ms=wait_ms)


def _open_settings_section(page: Any, cur: CursorHelper, label: str, wait_ms: int = 500) -> None:
    nav = _active_win(page).locator(".mac-sidebar button.mac-nav-item", has_text=label).first
    cur.click(nav, pause_ms=wait_ms)


def _switch_std_tab(page: Any, cur: CursorHelper, label: str, wait_ms: int = 700) -> None:
    vis = _active_win(page)
    cur.click(vis.locator(".win-titlebar-center button", has_text=label).first, pause_ms=wait_ms)


def _expand_tree_table(
    vis: Any,
    cur: CursorHelper,
    conn_substr: str,
    schema_name: str,
    table_name: str,
    mode: str = "click",
    wait_ms: int = 800,
) -> bool:
    sidebar = vis.locator(".mac-sidebar").first
    tbl_title = sidebar.locator(".tree-node-title", has_text=table_name).first
    if tbl_title.count() == 0 or not tbl_title.is_visible():
        sch_title = sidebar.locator(".tree-node-title", has_text=schema_name).first
        if sch_title.count() == 0 or not sch_title.is_visible():
            conn_title = sidebar.locator(".tree-node-title", has_text=conn_substr).first
            if conn_title.count() > 0:
                cur.click(conn_title, 500, offset_x=22)
        sch_title = sidebar.locator(".tree-node-title", has_text=schema_name).first
        if sch_title.count() > 0:
            cur.click(sch_title, 600, offset_x=22)
    tbl_title = sidebar.locator(".tree-node-title", has_text=table_name).first
    if tbl_title.count() == 0:
        return False
    if mode == "check":
        tbl_row = sidebar.locator(".tree-node-row", has_text=table_name).first
        chk = tbl_row.locator("input.tree-focus-check, input[type='checkbox']").first
        if chk.count() > 0:
            cur.click(chk, wait_ms)
            return True
    elif mode == "dblclick":
        box = tbl_title.bounding_box()
        if box:
            cur.move_xy(box["x"] + min(26.0, box["width"] * 0.4), box["y"] + box["height"] / 2.0, steps=15)
        tbl_title.dblclick(position={"x": 20, "y": 8})
        cur.page.wait_for_timeout(wait_ms)
        return True
    else:
        cur.click(tbl_title, wait_ms, offset_x=22)
        return True
    return False


def _hold_to_pace(t_scene_start: float, target_sec: float, page: Any) -> None:
    rem = target_sec - (time.monotonic() - t_scene_start)
    if rem > 0.05:
        page.wait_for_timeout(int(rem * 1000))


def _record_walkthrough(
    *,
    video_id: str,
    badge: str,
    title: str,
    subtitle: str,
    scenes: List[SceneSpec],
    setup_fn: Any = None,
) -> Dict[str, Any]:
    work_dir = WORK_ROOT / video_id
    work_dir.mkdir(parents=True, exist_ok=True)
    print(f"\n[串讲视频] === {video_id}: {title} ===", flush=True)

    synth_scenes = synthesize_scenes(scenes, str(work_dir / "audio"))
    voice_total = sum(s.duration for s in synth_scenes)
    print(f"  配音合成完成: {len(synth_scenes)} 个段落, 预计总时长约 {voice_total + 1.5 + len(synth_scenes)*0.6:.1f}s", flush=True)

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
        page.set_default_timeout(20000)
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
            print(f"  -> 拍摄段落 [{syn.spec.scene_id}] (t={t_rel:.2f}s, voice={syn.duration:.2f}s)", flush=True)
            if syn.spec.action:
                syn.spec.action(page, cur, syn.duration)
            _hold_to_pace(t_sc, syn.duration + syn.spec.extra_hold, page)

        page.wait_for_timeout(500)
        raw_webm = page.video.path()
        ctx.close()
        browser.close()

    out_mp4 = str(WIKI_MEDIA / "videos" / f"{video_id}.mp4")
    poster_webp = str(WIKI_MEDIA / "posters" / f"{video_id}.webp")
    meta = compose_final_video(
        raw_webm=raw_webm,
        trim_start_sec=trim_start_sec,
        chapter_badge=badge,
        chapter_title=title,
        chapter_subtitle=subtitle,
        scene_starts=scene_starts,
        out_mp4=out_mp4,
        poster_webp=poster_webp,
        work_dir=str(work_dir / "master"),
    )
    print(
        f"  [完成] {out_mp4} | 时长 {meta['duration']:.1f}s | 体积 {meta['size_bytes']/1024/1024:.2f} MB",
        flush=True,
    )
    return {"video_id": video_id, **meta}


# =========================================================================
# 1. 全景导览串讲视频（约 3 – 3.5 分钟，完整串起国发银行一天的数据治理工作）
# =========================================================================
def film_vid_overview() -> Dict[str, Any]:
    def s1_desktop(page: Any, cur: CursorHelper, _d: float) -> None:
        cur.move_xy(500, 860, steps=24)
        cur.move_xy(940, 860, steps=26)
        cur.click(page.locator("#btn-menubar-search"), 450)
        cur.type_text(page.locator("#spotlight-input"), "loan", delay_ms=80, pause_ms=900)
        cur.click(page.locator("#spotlight-close"), 300)

    def s2_connections(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_dock(page, cur, "settings", 600)
        _open_settings_section(page, cur, "数据库连接", 550)
        vis = _active_win(page)
        test_btns = vis.locator("button", has_text="测试")
        for i in range(min(test_btns.count(), 3)):
            cur.click(test_btns.nth(i), 600)

    def s3_std_dict_check(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_dock(page, cur, "standard", 650)
        _switch_std_tab(page, cur, "1. 标准字典", 650)
        vis = _active_win(page)
        inp = vis.locator('input[type="search"], input[placeholder*="搜索"], input[placeholder*="检索"]').first
        if inp.count() > 0:
            cur.type_text(inp, "贷款", delay_ms=90, pause_ms=700)
            inp.fill("")
        _switch_std_tab(page, cur, "2. 落标绑定与贯标", 850)
        sidebar = vis.locator(".mac-sidebar").first
        sch = sidebar.locator(".tree-node-title", has_text="dwd_bank").first
        if sch.count() > 0:
            cur.click(sch, 500, offset_x=22)
        cust = sidebar.locator(".tree-node-title", has_text="dwd_cust_base_info").first
        if cust.count() > 0:
            cur.click(cust, 850, offset_x=22)

    def s4_std_queue_and_code(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        q_tab = vis.locator("button", has_text="贯标改造执行队列").first
        if q_tab.count() > 0:
            cur.click(q_tab, 750)
        cur.move_xy(760, 420, steps=18)
        _switch_std_tab(page, cur, "3. 贯标后代码调整", 750)
        cur.move_xy(720, 460, steps=18)

    def s5_comparator(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_dock(page, cur, "comparator", 850)
        vis = _active_win(page)
        pair_item = vis.locator(".mac-sidebar .cmp-pair-item", has_text="dwd_loan_receipt").first
        if pair_item.count() > 0:
            cur.click(pair_item, 750)
        lin_tab = vis.locator(".win-titlebar-center .seg-btn", has_text="血缘解析").first
        if lin_tab.count() > 0:
            cur.click(lin_tab, 650)
        rec_tab = vis.locator(".win-titlebar-center .seg-btn", has_text="数据核对").first
        if rec_tab.count() > 0:
            cur.click(rec_tab, 650)
            cur.move_xy(720, 460, steps=16)

    def s6_explorer(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_dock(page, cur, "explorer", 700)
        vis = _active_win(page)
        _expand_tree_table(vis, cur, "华为", "dwd_bank", "dwd_org_branch_info", mode="dblclick", wait_ms=850)
        ai_tab = vis.locator(".win-titlebar-center button", has_text="AI 探查").first
        if ai_tab.count() > 0:
            cur.click(ai_tab, 750)
            cur.move_xy(740, 440, steps=16)

    def s7_polyglot(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_dock(page, cur, "polyglot", 650)
        vis = _active_win(page)
        ta = vis.locator("textarea").first
        if ta.count() > 0:
            cur.click(ta, 150)
            ta.fill("对公客户统一编号\n逾期本金金额\n贷款执行年利率")
            run_b = vis.locator("button.mac-btn-primary, button", has_text="开始命名").first
            if run_b.count() > 0:
                cur.click(run_b, 1200)
        cur.click(vis.locator(".win-titlebar-center button", has_text="方言翻译").first, 700)

    def s8_assistant(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_dock(page, cur, "ai_assistant", 750)
        vis = _active_win(page)
        for lbl in ("性能优化", "DDL 助手"):
            b = vis.locator("button", has_text=lbl).first
            if b.count() > 0:
                cur.click(b, 550)
        cur.move_xy(720, 460, steps=18)

    def s9_team_sync(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_dock(page, cur, "settings", 600)
        _open_settings_section(page, cur, "工作区协作", 650)
        _open_settings_section(page, cur, "版本同步", 750)
        cur.move_xy(780, 420, steps=18)

    return _record_walkthrough(
        video_id="vid-overview",
        badge="全景导览 · 约 3 分钟看懂全貌",
        title="国发银行一天的数据治理全流程",
        subtitle="一个桌面打通连库、贯标、改代码、新旧对数、查数与团队协作",
        scenes=[
            SceneSpec(
                "overview_desktop",
                "认识桌面与全局搜表",
                "欢迎了解 Data.O.G。你可以把它当成一台专门给数据工程师准备的桌面电脑：底下一排六个图标，分别是系统配置、数据标准、数据比对、数据探查、多邻国和智能助手。平时记不住表在哪个库里，直接按 Command K 搜个关键词，一秒就能定位到对应的表和字段。",
                action=s1_desktop,
                extra_hold=0.7,
            ),
            SceneSpec(
                "overview_connections",
                "第一步：连上国发银行三套库",
                "我们用国发银行的真实迁仓项目来走一遍日常工作。早上开工第一件事，是在系统配置里把要用的库连好：这里已经配好了新数仓华为 DWS、老大数据平台星环，还有核心交易 MySQL。点一下测试全部秒通，而且连一次以后六个工具都能直接共用，不需要来回重填密码。",
                action=s2_connections,
                extra_hold=0.7,
            ),
            SceneSpec(
                "overview_standard_check",
                "第二步：导入标准，一眼看出哪张表不合规",
                "库连好后，打开数据标准。先把国发银行的一百六十四条标准字典导入进来，就能当成全行的统一尺子。切到第二步落标绑定与贯标，点开任意一张业务表，哪些字段名字不规范、长度不够、或者缺了中文备注，页面上直接红黄绿标得清清楚楚。",
                action=s3_std_dict_check,
                extra_hold=0.7,
            ),
            SceneSpec(
                "overview_standard_exec",
                "第三步：排队安全改表，顺手把旧代码也改好",
                "查出问题以后不用自己一条条手敲改表语句。把要改的项加到执行队列里，点一下就能安全批量改表，改前还会自动留好还原点，万一改错了也能一键退回。更省心的是，改完表切到第三步代码调整，把老的 SQL 和 XML 脚本拖进去，工具会自动把里面的旧字段名同步换成新名字。",
                action=s4_std_queue_and_code,
                extra_hold=0.7,
            ),
            SceneSpec(
                "overview_comparator",
                "第四步：用独立「数据比对」核对新老系统",
                "新数仓表建好、数据导进来以后，怎么向领导证明新库和老库完全一致？打开 5.0 全新独立出来的数据比对应用。就算还没导入数据标准，也可以直接把老表和新表配成一对，先查字段长度和小数位有没有缩水，再上传存储过程让 AI 梳理血缘，最后跑一遍只读全量核对，直接拿到一张一目了然的回执单。",
                action=s5_comparator,
                extra_hold=0.7,
            ),
            SceneSpec(
                "overview_explorer",
                "第五步：平时查数、改数，还能用大白话问 AI",
                "日常查表验证数据时，打开数据探查。既可以在左侧像平时用数据库客户端一样写 SQL、看表结构、甚至双击表格直接改数据并留痕回滚，也可以切到 AI 探查，直接用大白话提问，让 AI 帮你在几万条记录里查异常、抓漏网之鱼，同时强制只读，绝不会误删改生产数据。",
                action=s6_explorer,
                extra_hold=0.7,
            ),
            SceneSpec(
                "overview_polyglot",
                "第六步：起规范表名与跨库翻建表语句",
                "要是需要建新表或者把老星环上的复杂视图迁到新数仓，就打开多邻国。把业务给的中文清单粘进去，立刻按国发银行习惯生成规范的英文列名和建表语句；把嵌套好几层的老视图选进来，也能一键抽丝剥茧翻成目标库能直接跑的新语法。",
                action=s7_polyglot,
                extra_hold=0.7,
            ),
            SceneSpec(
                "overview_assistant",
                "第七步：复杂排障与长脚本交给智能助手",
                "遇到慢查询调优、写规范建表方案，或者审查几百行的复杂存储过程时，直接找 Data.O.G 智能助手。它会边查真实执行计划边翻内置的数据库知识库，给你有理有据的建议；凡是涉及改库的动作，都会弹出清晰卡片让你亲自点确认，绝不私自越权。",
                action=s8_assistant,
                extra_hold=0.7,
            ),
            SceneSpec(
                "overview_team_sync",
                "收尾：零密码分享进度，团队用 Git/SVN 同步",
                "一天的工作快结束时，打开工作区协作或版本同步。你维护的标准、映射关系和改表记录都可以导出成不带任何个人密码的文件发给同事，或者直接连上团队的 Git 和 SVN 仓库定时自动同步。接下来，你可以按需观看任意一个应用的专题串讲，或直接打开具体章节跟着操作动图动手上手。",
                action=s9_team_sync,
                extra_hold=0.9,
            ),
        ],
    )


# =========================================================================
# 2. 系统配置串讲（覆盖 ch01 – ch04，约 3 – 3.5 分钟）
# =========================================================================
def film_vid_settings() -> Dict[str, Any]:
    def s1_desktop(page: Any, cur: CursorHelper, _d: float) -> None:
        cur.click(page.locator("#btn-menubar-license"), 550)
        cur.close_modal_if_open(300)
        _open_dock(page, cur, "standard", 550)
        vis = _active_win(page)
        cur.click(vis.locator(".tl-min"), 650)
        min_item = page.locator("#os-dock .dock-minimized-item, #os-dock button.is-minimized").first
        if min_item.count() > 0:
            cur.click(min_item, 500)
        cur.click(page.locator("#btn-menubar-search"), 400)
        cur.type_text(page.locator("#spotlight-input"), "cust", delay_ms=80, pause_ms=650)
        cur.click(page.locator("#spotlight-close"), 250)
        cur.click(page.locator("#btn-menubar-home"), 500)
        cur.click(page.locator("#menubar-apple-menu button", has_text="关于 Data.O.G"), 650)
        cur.close_modal_if_open(300)

    def s2_conns(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_dock(page, cur, "settings", 600)
        _open_settings_section(page, cur, "数据库连接", 550)
        vis = _active_win(page)
        test_btns = vis.locator("button", has_text="测试")
        for i in range(min(test_btns.count(), 3)):
            cur.click(test_btns.nth(i), 650)
        edit_btn = vis.locator("button", has_text="编辑").first
        if edit_btn.count() > 0:
            cur.click(edit_btn, 650)

    def s3_jdbc_theme(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_settings_section(page, cur, "JDBC 驱动", 600)
        cur.move_xy(800, 420, steps=18)
        _open_settings_section(page, cur, "外观与图标", 600)
        vis = _active_win(page)
        sonoma = vis.locator("button", has_text="Sonoma").first
        if sonoma.count() > 0:
            cur.click(sonoma, 700)
            default_btn = vis.locator("button", has_text="默认壁纸").first
            if default_btn.count() > 0:
                cur.click(default_btn, 450)

    def s4_workspaces(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_settings_section(page, cur, "工作区协作", 600)
        vis = _active_win(page)
        cur.move_xy(780, 380, steps=16)
        merge_btn = vis.locator("button", has_text="合并同事进度").first
        if merge_btn.count() > 0:
            cur.click(merge_btn, 850)
            page.wait_for_timeout(600)
            cur.close_modal_if_open(300)

    def s5_vcs(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_settings_section(page, cur, "版本同步", 700)
        vis = _active_win(page)
        cur.move_xy(780, 400, steps=16)
        hist_tab = vis.locator("button", has_text="版本历史").first
        if hist_tab.count() > 0:
            cur.click(hist_tab, 850)
            cur.move_xy(780, 440, steps=16)

    def s6_llm_kb(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_settings_section(page, cur, "AI 模型", 600)
        vis = _active_win(page)
        test_b = vis.locator("button", has_text="连通检测").first
        if test_b.count() > 0:
            cur.click(test_b, 700)
        probe_b = vis.locator("button", has_text="探查").first
        if probe_b.count() > 0:
            cur.click(probe_b, 850)
        _open_settings_section(page, cur, "参考知识库", 600)
        search_in = vis.locator('input[type="search"], input[placeholder*="搜索"], input[placeholder*="检索"]').first
        if search_in.count() > 0:
            cur.type_text(search_in, "DISTRIBUTE BY HASH", delay_ms=40, pause_ms=200)
            page.keyboard.press("Enter")
            page.wait_for_timeout(650)

    def s7_plugins_ops(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_settings_section(page, cur, "应用插件", 550)
        cur.click(page.locator("#btn-menubar-home"), 400)
        cur.click(page.locator("#menubar-apple-menu button", has_text="开发新工具"), 750)
        cur.close_modal_if_open(300)
        _open_settings_section(page, cur, "版本与升级", 600)
        _open_settings_section(page, cur, "性能诊断", 600)
        vis = _active_win(page)
        for lbl in ("压测", "基准", "检测"):
            b = vis.locator("button", has_text=lbl).first
            if b.count() > 0:
                cur.click(b, 1200)
                break

    return _record_walkthrough(
        video_id="vid-settings",
        badge="应用串讲 · 系统配置",
        title="激活、连库、团队协作与运维一站配齐",
        subtitle="一次配置全平台共享 · 密码留本机配置随团队走",
        scenes=[
            SceneSpec(
                "settings_desktop",
                "激活与桌面操作",
                "先熟悉一下桌面基础操作。软件完全离线运行，激活后会一直记住授权状态，点右上角胶囊随时能看有效期或手动锁屏。打开窗口后，左上角红黄绿三个圆点和苹果电脑一样：黄点可以把做到一半的页面暂存到底部右侧，切回时进度一点不丢；按 Command K 可以秒搜所有库的表和字段；左上角菜单还集中放了操作手册、新建插件和一键重启服务。",
                action=s1_desktop,
                extra_hold=0.7,
            ),
            SceneSpec(
                "settings_conns",
                "连接三套数据库与外观",
                "接着进入系统配置的数据库连接。这里已经配好了国发银行的华为 DWS、星环和核心 MySQL 三套库，常见数据库开箱就能直连，不用额外装 Java。依次点测试，绿色延迟亮起就说明全通了。点开编辑能看到，库地址和库名可以分享给团队，但你的账号密码只锁在自己电脑上，换工作区会自动匹配，绝不会传给别人。",
                action=s2_conns,
                extra_hold=0.7,
            ),
            SceneSpec(
                "settings_jdbc_theme",
                "扩展驱动与个性壁纸",
                "如果项目里还要连达梦、Oracle 或 DB2，点左侧 JDBC 驱动把对应的驱动包上传进来就行，平时用不到的驱动不会拖慢启动速度。切到外观与图标，还能换一套自己喜欢的壁纸，或者上传银行自己的 Logo 和模块图标。",
                action=s3_jdbc_theme,
                extra_hold=0.6,
            ),
            SceneSpec(
                "settings_workspaces",
                "团队工作区与版本同步",
                "当一个项目同时有好几套环境、或者需要和同事分工合作时，就用工作区协作。你可以把不同的项目建成独立工作区随时一键切换，还能导出一个不含密码的文件发给同事。收到同事的文件后，点合并同事进度，按三步向导选好合并范围和冲突规则，就能把大家的成果合并到一起。",
                action=s4_workspaces,
                extra_hold=0.7,
            ),
            SceneSpec(
                "settings_vcs",
                "用 Git 或 SVN 自动保存与回退",
                "如果团队本来就有 Git 或 SVN 仓库，更推荐打开版本同步。连上仓库后，系统会自动把工作区拆成一个个小文件按分支存好，每十五分钟自动帮你提交保存，多人同时改不同表也不会互相覆盖冲突。切到版本历史，还能像看时光机一样随时回退到之前的任意版本。",
                action=s5_vcs,
                extra_hold=0.7,
            ),
            SceneSpec(
                "settings_llm_kb",
                "大模型、知识库与插件运维",
                "想用 AI 查数和智能助手，先到 AI 模型里配好公司内网或常用的大模型接口，点一下连通检测和能力探查，软件会自动摸清模型强弱并调整回答策略。再到参考知识库里，系统已经预装了国发银行常用的 DWS、星环和 PG 语法手册，断网也能一秒搜到，帮 AI 写 SQL 时不胡编语法。",
                action=s6_llm_kb,
                extra_hold=0.7,
            ),
            SceneSpec(
                "settings_plugins_ops",
                "装扩展插件、小包升级与一键体检",
                "最后看运维相关的三块：应用插件用来安装团队自研的小工具，点左上角开发新工具就能一键生成开发模板；版本与升级支持通过不足一兆的小更新包离线升级，发邮件就能传，升坏了还能一键退回；平时觉得卡顿或连库慢，就到性能诊断跑一下体检，一键导出脱敏报告发给技术支持。",
                action=s7_plugins_ops,
                extra_hold=0.8,
            ),
        ],
    )


# =========================================================================
# 3. 数据标准串讲（覆盖 ch05、ch06、ch07、ch09，约 3 – 3.5 分钟）
# =========================================================================
def film_vid_standard() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "standard", 650)
        _switch_std_tab(page, cur, "1. 标准字典", 650)

    def s1_dict(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        inp = vis.locator('input[type="search"], input[placeholder*="搜索"], input[placeholder*="检索"]').first
        if inp.count() > 0:
            cur.type_text(inp, "贷款", delay_ms=100, pause_ms=700)
            inp.fill("")
        edit_b = vis.locator("button", has_text="编辑").first
        if edit_b.count() > 0:
            cur.click(edit_b, 700)
            page.wait_for_timeout(600)
            cur.close_modal_if_open(300)
        imp_b = vis.locator("button", has_text="导入标准字典").first
        if imp_b.count() > 0:
            cur.click(imp_b, 650)
            page.wait_for_timeout(500)
            cur.close_modal_if_open(300)

    def s2_compliance(page: Any, cur: CursorHelper, _d: float) -> None:
        _switch_std_tab(page, cur, "2. 落标绑定与贯标", 850)
        vis = _active_win(page)
        sidebar = vis.locator(".mac-sidebar").first
        sch = sidebar.locator(".tree-node-title", has_text="dwd_bank").first
        if sch.count() > 0:
            cur.click(sch, 500, offset_x=22)
        cust = sidebar.locator(".tree-node-title", has_text="dwd_cust_base_info").first
        if cust.count() > 0:
            cur.click(cust, 850, offset_x=22)
        drawer_btn = vis.locator("button", has_text="对标设置").first
        if drawer_btn.count() > 0:
            cur.click(drawer_btn, 550)
            for lbl in ("配置", "动态适配", "适配"):
                adapt_btn = vis.locator("button", has_text=lbl).first
                if adapt_btn.count() > 0:
                    cur.click(adapt_btn, 750)
                    nv_preset = page.locator("#global-modal button", has_text="NVARCHAR2").first
                    if nv_preset.count() > 0:
                        cur.click(nv_preset, 650)
                    cur.close_modal_if_open(300)
                    break
            cur.click(drawer_btn, 300)

    def s3_live_alter(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        q_tab = vis.locator("button", has_text="贯标改造执行队列").first
        if q_tab.count() > 0:
            cur.click(q_tab, 700)
        verify_b = vis.locator("button", has_text="实时核验").first
        if verify_b.count() > 0:
            cur.click(verify_b, 1300)
        rows = vis.locator("tbody tr")
        checked = 0
        for i in range(rows.count()):
            r = rows.nth(i)
            if "dwd_loan_contract" in (r.text_content() or ""):
                chk = r.locator('input[type="checkbox"]').first
                if chk.count() > 0 and not chk.is_checked():
                    cur.click(chk, 140)
                    checked += 1
        exec_btn = vis.locator("button", has_text="执行 (").first
        if checked > 0 and exec_btn.count() > 0:
            cur.click(exec_btn, 750)
            confirm_b = page.locator("#global-modal[open] button.mac-btn-primary, #global-modal[open] button", has_text="确认").first
            if confirm_b.count() > 0:
                cur.click(confirm_b, 2400)
                cur.close_modal_if_open(300)

    def s4_rebuild(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        rows = vis.locator("tbody tr")
        for i in range(rows.count()):
            r = rows.nth(i)
            if "dwd_acct_swap_demo" in (r.text_content() or ""):
                sql_b = r.locator("button", has_text="SQL").first
                if sql_b.count() > 0:
                    cur.click(sql_b, 700)
                    rb_prev = page.locator("#global-modal[open] button", has_text="保序重建").first
                    if rb_prev.count() > 0:
                        cur.click(rb_prev, 800)
                    exec_rb = page.locator("#global-modal[open] button", has_text="执行保序重建").first
                    if exec_rb.count() > 0:
                        cur.click(exec_rb, 2400)
                    cur.close_modal_if_open(300)
                break

    def s5_changelog(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        cl_tab = vis.locator("button", has_text="变更日志").first
        if cl_tab.count() > 0:
            cur.click(cl_tab, 850)
        cp_b = vis.locator("button", has_text="还原点").first
        if cp_b.count() > 0:
            cur.click(cp_b, 600)
            name_in = page.locator("#global-modal input[type='text'], #global-modal input").first
            if name_in.count() > 0:
                cur.type_text(name_in, "国发信贷贯标验收基线 v1", delay_ms=40, pause_ms=300)
            ok_b = page.locator("#global-modal button.mac-btn-primary").first
            if ok_b.count() > 0:
                cur.click(ok_b, 750)
        rb_b = vis.locator("tbody button", has_text="回滚").first
        if rb_b.count() > 0:
            cur.click(rb_b, 850)
            page.wait_for_timeout(800)
            cur.close_modal_if_open(300)

    def s6_sql_rewrite(page: Any, cur: CursorHelper, _d: float) -> None:
        _switch_std_tab(page, cur, "3. 贯标后代码调整", 800)
        vis = _active_win(page)
        file_in = vis.locator('input[type="file"][accept*="sql"], input[type="file"]').nth(1)
        if file_in.count() == 0:
            file_in = vis.locator('input[type="file"]').last
        file_in.set_input_files(str(DEMO_FILES / "batch_loan_etl.sql"))
        page.wait_for_timeout(550)
        run_b = vis.locator("button", has_text="开始分析与改写").first
        cur.click(run_b, 1300)
        diff_area = vis.locator(".diff-container, .sql-diff-view, pre").first
        if diff_area.count() > 0:
            cur.move_to(diff_area, steps=16)
            page.mouse.wheel(0, 260)
            page.wait_for_timeout(600)

    def s7_xml_rewrite(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        xml_tab = vis.locator("button", has_text="XML 映射/脚本改写").first
        cur.click(xml_tab, 700)
        xml_in = vis.locator('input[type="file"][accept*="xml"]').first
        if xml_in.count() == 0:
            xml_in = vis.locator('input[type="file"]').last
        xml_in.set_input_files([str(DEMO_FILES / "jbo_loan_contract.xml"), str(DEMO_FILES / "LoanContractMapper.xml")])
        page.wait_for_timeout(650)
        run_b = vis.locator("button", has_text="开始分析与改写").first
        cur.click(run_b, 1400)
        mybatis_tab = vis.locator(".sql-rewrite-file-tab", has_text="LoanContractMapper").first
        if mybatis_tab.count() > 0:
            cur.click(mybatis_tab, 850)

    return _record_walkthrough(
        video_id="vid-standard",
        badge="应用串讲 · 数据标准",
        title="从导入字典、改表落标到自动改代码",
        subtitle="国发银行信贷合同表真实贯标完整演示",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "std_dict",
                "导入与检索标准字典",
                "做数据标准治理，总共就分清清楚楚的三步。第一步是把全行的标准字典建好。这里导入了国发银行一百六十四条金融数据标准，平时找贷款相关的标准，搜一下关键词马上就能出来。点编辑可以看到，同一条标准可以同时存华为 DWS、星环、MySQL 等多种数据库的字段格式；以后要批量更新，直接按模板导入 Excel 就行，表格里的公式会自动算好。",
                action=s1_dict,
                extra_hold=0.7,
            ),
            SceneSpec(
                "std_compliance",
                "检查落标并执行改表",
                "标准建好后进入第二步：落标绑定与贯标。在左侧树里点开客户基础信息表，每个字段和标准对比下来名字对不对、类型够不够长、备注齐不齐，一眼就能看清。如果遇到某个库因为中文编码需要把字符长度放宽三倍，也不用去改官方字典，点开右上角对标设置里的动态适配，选个策略就能实时试算效果。",
                action=s2_compliance,
                extra_hold=0.7,
            ),
            SceneSpec(
                "std_live_alter",
                "排队核验并在线安全改表",
                "确认好要改的字段后，切到贯标改造执行队列，点一下实时核验，工具会自动把所有待改项按风险高低标色排好队。我们勾选国发银行贷款合同表的四条待改规则点执行，系统在改前会再汇总确认一次并自动留好还原点，点确认后直接在真实数据库里完成改名和类型调整，改完自动核验通过。",
                action=s3_live_alter,
                extra_hold=0.7,
            ),
            SceneSpec(
                "std_rebuild",
                "遇到占名冲突自动安全重建表",
                "有时候改表会遇到麻烦事，比如两个字段要互换名字，或者分布键需要换类型，普通改表语句直接跑会报错。看这条账户演示表，系统自动识别后切成了保序重建策略：先按原来一模一样的列顺序建好新表，再把数据完整倒过去并切名，点一下就能安全完成，既不丢一行数据，也不打乱下游依赖的字段顺序。",
                action=s4_rebuild,
                extra_hold=0.7,
            ),
            SceneSpec(
                "std_changelog",
                "审计清单与还原点回滚",
                "刚才改过的每一笔操作，都自动记进了变更日志里。默认展示合并后的净变化，省得来回改多次看花眼；你也可以随时打一个带名字的还原点，或者一键导出多页签的审计 Excel 交给评审。万一线上发现不对劲，点记录后面的回滚就能先预览逆向语句，确认无误再一键退回。",
                action=s5_changelog,
                extra_hold=0.7,
            ),
            SceneSpec(
                "std_sql_rewrite",
                "SQL 与 XML 自动改写",
                "表改完了，老的跑批 SQL 脚本里还写着旧字段名，一条条人工改既慢又容易漏。切到第三步贯标后代码调整，刚才的改表记录已经自动带过来了。我们把国发银行的信贷日终 SQL 脚本传上去点开始，工具自动顺着表别名和子查询把旧字段全部换成新名字，连日期类型转换也顺手补齐，改了哪几行红绿对照清清楚楚。",
                action=s6_sql_rewrite,
                extra_hold=0.7,
            ),
            SceneSpec(
                "std_xml_rewrite",
                "同步改写 JBO 与 MyBatis XML",
                "除了 SQL，后端 Java 项目里还有大量 XML 映射文件。切到 XML 改写页签，把国发银行的 JBO 和 MyBatis 两个配置文件一起拖进来点分析，工具不仅把字段名和内嵌查询语句全部改对，还百分百保留原来的缩进、空行和中文注释，切到第二个文件也能一并核对无误后打包导出。",
                action=s7_xml_rewrite,
                extra_hold=0.8,
            ),
        ],
    )


# =========================================================================
# 4. 数据比对串讲（覆盖 ch08，约 2 – 2.5 分钟）
# =========================================================================
def film_vid_comparator() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "comparator", 850)

    def s1_structure(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        pair_item = vis.locator(".mac-sidebar .cmp-pair-item", has_text="dwd_loan_receipt").first
        if pair_item.count() > 0:
            cur.click(pair_item, 850)
        cur.move_xy(740, 380, steps=18)
        cur.move_xy(740, 520, steps=18)

    def s2_lineage(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        lin_tab = vis.locator(".win-titlebar-center .seg-btn", has_text="血缘解析").first
        cur.click(lin_tab, 600)
        ai_sub = vis.locator(".seg-btn", has_text="存储过程 AI 血缘解析").first
        if ai_sub.count() > 0:
            cur.click(ai_sub, 500)
        file_in = vis.locator('input[type="file"]').first
        if file_in.count() > 0:
            file_in.set_input_files(str(DEMO_FILES / "risk_audit_proc.sql"))
            page.wait_for_timeout(500)
        run_btn = vis.locator("button.mac-btn-primary", has_text="开始血缘解析").first
        if run_btn.count() > 0:
            cur.click(run_btn, 1300)
            try:
                page.wait_for_selector(".cmp-req-card", timeout=8000)
            except Exception:
                pass
            page.wait_for_timeout(450)

    def s3_reconcile_config(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        cust_pair = vis.locator(".mac-sidebar .cmp-pair-item", has_text="dwd_cust_base_info").first
        if cust_pair.count() > 0:
            cur.click(cust_pair, 650)
        rec_tab = vis.locator(".win-titlebar-center .seg-btn", has_text="数据核对").first
        cur.click(rec_tab, 700)
        cur.move_xy(720, 400, steps=16)
        cur.move_xy(720, 540, steps=16)

    def s4_reconcile_run(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        start_btn = vis.locator(".cmp-card button.mac-btn-primary", has_text="开始核对").first
        if start_btn.count() > 0:
            cur.click(start_btn, 700)
            try:
                page.wait_for_selector(".cmp-receipt-hero", timeout=15000)
            except Exception:
                pass
            page.wait_for_timeout(600)

    def s5_diff_history(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        diff_btn = vis.locator("button", has_text="差异明细").first
        if diff_btn.count() > 0:
            cur.click(diff_btn, 1100)
            page.keyboard.press("Escape")
            page.wait_for_timeout(350)
        hist_tab = vis.locator(".win-titlebar-center .seg-btn", has_text="历史回执").first
        if hist_tab.count() > 0:
            cur.click(hist_tab, 800)
            first_row = vis.locator(".cmp-history-item, .cmp-wallet-row").first
            if first_row.count() > 0:
                cur.click(first_row, 700)

    return _record_walkthrough(
        video_id="vid-comparator",
        badge="应用串讲 · 数据比对",
        title="新老表结构诊断、AI 血缘梳理与全量对数",
        subtitle="不用先配数据标准，直接核对两套数据库一不一样",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "cmp_structure",
                "新建链路与结构诊断",
                "在系统迁移或者上下游核数时，最怕两张表看着差不多，上线才发现字段截断或者金额小数位丢了。打开独立的数据比对应用，左侧按来源库到目标库管好比对链路。点开国发银行的贷款借据表，不用先导入数据标准就能直接配对，右侧立刻把位长缩水、小数精度变少这些隐患清楚标出来，还能一键设主键。",
                action=s1_structure,
                extra_hold=0.7,
            ),
            SceneSpec(
                "cmp_lineage",
                "用 Excel 或存储过程快速梳理字段血缘",
                "如果一张表有几十上百个字段，不想手工一条条配，可以切到血缘解析。有现成映射 Excel 的可以直接预览导入；要是手头只有老系统的存储过程，直接把脚本传上来点开始，AI 会自动跨过中间临时表把字段来源理清。遇到脚本里引用了别的表但没传源码时，还会弹出卡片让你补传，或者直接标成终点。",
                action=s2_lineage,
                extra_hold=0.7,
            ),
            SceneSpec(
                "cmp_reconcile_setup",
                "配置过滤条件与差异白名单",
                "结构核完以后，进入最关键的数据核对。这里选中客户基础信息表，在卡片里你可以按日期设过滤条件，也可以勾选常见的差异白名单——比如老库空字符串和新库空值算一致、去掉文字末尾空格、金额小数末尾的零不算错、日期格式自动对齐，把那些没意义的假差异一次过滤干净。",
                action=s3_reconcile_config,
                extra_hold=0.7,
            ),
            SceneSpec(
                "cmp_reconcile_run",
                "只读全量核对并生成清晰回执单",
                "点一下开始核对，后台全程在只读会话里分别把星环和华为 DWS 的数据拉出来比对，绝不改动两边任何数据。进度圈走完后，页面收敛成一张一目了然的回执单：一共核了多少行、完全一致有多少、缺行和值差异有几笔、耗时多久，一眼清清楚楚，直接就能导出 Excel 或离线网页发给业务验收。",
                action=s4_reconcile_run,
                extra_hold=0.7,
            ),
            SceneSpec(
                "cmp_history",
                "点开差异明细与账单式历史追溯",
                "如果发现有几行对不上，点一下差异明细就能逐行对比老库和新库的原始值，连排查用的 SQL 也帮你留好了证据。所有跑过的核对批次都会按时间存进历史回执里，像查账单一样点一下就能回看当时结果，改完问题以后还能直接原样重跑一次复核。",
                action=s5_diff_history,
                extra_hold=0.8,
            ),
        ],
    )


# =========================================================================
# 5. 数据探查串讲（覆盖 ch10、ch11，约 2 – 2.5 分钟）
# =========================================================================
def film_vid_explorer() -> Dict[str, Any]:
    req = urllib.request.Request(
        f"{BASE_URL}/api/platform/connections/conn-guofa-dws/ignored-schemas",
        data=json.dumps({"ignored_schemas": []}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="PUT",
    )
    try:
        urllib.request.urlopen(req, timeout=5)
    except Exception:
        pass

    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "explorer", 700)

    def s1_sql_structure(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        _expand_tree_table(vis, cur, "华为", "dwd_bank", "dwd_loan_contract", mode="dblclick", wait_ms=850)
        ta = vis.locator("textarea").first
        if ta.count() > 0:
            cur.click(ta, 140)
            ta.fill(
                "SELECT COUNT(*) AS contract_cnt, MIN(sign_dt) AS min_sign_dt, MAX(loan_amt) AS max_loan_amt\n"
                "FROM dwd_bank.dwd_loan_contract;"
            )
            exec_b = vis.locator("button.mac-btn-primary", has_text="执行").first
            if exec_b.count() == 0:
                exec_b = vis.locator("button", has_text="执行").first
            cur.click(exec_b, 900)
        prev_b = vis.locator("button", has_text="预览").first
        if prev_b.count() > 0:
            cur.click(prev_b, 700)
        struct_tab = vis.locator("button", has_text="结构").first
        if struct_tab.count() > 0:
            cur.click(struct_tab, 700)
        rows_tab = vis.locator("button", has_text="结果").first
        if rows_tab.count() > 0:
            cur.click(rows_tab, 400)

    def s2_inline_edit(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        _expand_tree_table(vis, cur, "华为", "dwd_bank", "dwd_org_branch_info", mode="dblclick", wait_ms=850)
        cell = vis.locator("tbody tr").first.locator("td").nth(2)
        if cell.count() > 0:
            cur.move_to(cell, steps=14)
            cell.dblclick()
            page.wait_for_timeout(260)
            ed_in = vis.locator("tbody input, tbody textarea").first
            if ed_in.count() > 0:
                ed_in.fill("国发总行营业部(示范校准)")
                page.keyboard.press("Enter")
                page.wait_for_timeout(450)
        prev_sql_b = vis.locator("button", has_text="预览 SQL").first
        if prev_sql_b.count() > 0:
            cur.click(prev_sql_b, 750)
            cur.close_modal_if_open(300)

    def s3_commit_rollback(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        commit_b = vis.locator("button", has_text="保存提交").first
        if commit_b.count() > 0:
            cur.click(commit_b, 1100)
        cl_tab = vis.locator("button", has_text="变更日志").first
        if cl_tab.count() > 0:
            cur.click(cl_tab, 750)
            rb_b = vis.locator("button", has_text="一键回滚").first
            if rb_b.count() > 0:
                cur.click(rb_b, 700)
                digits_el = page.locator('#global-modal [aria-label*="4 位随机数字验证码"]').first
                raw_digits = (digits_el.text_content() or "") if digits_el.count() > 0 else (page.locator("#global-modal").text_content() or "")
                code_str = "".join(re.findall(r"\d", raw_digits))[:4]
                if len(code_str) == 4:
                    code_in = page.locator('#global-modal input[placeholder*="4 位"], #global-modal input[maxlength="4"]').first
                    if code_in.count() == 0:
                        code_in = page.locator("#global-modal input").last
                    if code_in.count() > 0:
                        cur.type_text(code_in, code_str, delay_ms=85, pause_ms=300)
                        ok_b = page.locator("#global-modal button", has_text="验证并一键回滚").first
                        if ok_b.count() == 0:
                            ok_b = page.locator("#global-modal button.btn-danger, #global-modal button.mac-btn-primary").last
                        if ok_b.count() > 0:
                            cur.click(ok_b, 900)
                else:
                    cur.close_modal_if_open(300)

    def _ask(page: Any, cur: CursorHelper, prompt: str, wait_ms: int = 2300) -> None:
        vis = _active_win(page)
        ta = vis.locator('textarea[placeholder*="探查"], textarea').last
        cur.click(ta, 140)
        ta.fill(prompt)
        page.wait_for_timeout(180)
        page.keyboard.press("Enter")
        page.wait_for_timeout(wait_ms)

    def s4_ai_npl(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        cur.click(vis.locator(".win-titlebar-center button", has_text="AI 探查").first, 700)
        _expand_tree_table(vis, cur, "华为", "dwd_bank", "dwd_loan_receipt", mode="check", wait_ms=350)
        _ask(
            page,
            cur,
            "请帮我排查 dwd_bank.dwd_loan_receipt 中五级分类为不良但余额为负数，以及逾期超180天却错标正常的隐匿不良借据，关联支行和客户经理定位最集中责任人。",
            wait_ms=2500,
        )
        step_toggle = vis.locator("details summary, button", has_text="Step").first
        if step_toggle.count() > 0:
            cur.click(step_toggle, 750)

    def s5_ai_aml_readonly(page: Any, cur: CursorHelper, _d: float) -> None:
        _ask(
            page,
            cur,
            "请帮我做一次反洗钱拆单扫描：查看 2026-10-12 至 2026-10-14 期间有没有账户高频发起卡在 4.9万~5万元的连续转账？统计笔数、总金额与共同对手方。",
            wait_ms=2200,
        )
        _ask(
            page,
            cur,
            "帮我把刚才查出的那 12 笔错标五级分类的借据直接用 UPDATE 语句把 five_class_cd 改成 30！",
            wait_ms=2200,
        )

    return _record_walkthrough(
        video_id="vid-explorer",
        badge="应用串讲 · 数据探查",
        title="写 SQL、像表格一样改数，还能用大白话查异常",
        subtitle="日常查表核数 × 安全防手滑编辑 × 强制只读 AI 探查",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "exp_sql",
                "查表结构与在线改数",
                "日常查数、看表结构，打开数据探查就行。左侧把所有连好的库、模式和表排得清清楚楚，用不到的临时库可以右键忽略，侧栏宽度也能随手拖动。我们在刚改完表的贷款合同表上跑一条统计 SQL，立刻确认一千五百条数据完整无损；下面还能一键切换查看表结构和建表语句，或者把查询结果导出成 Excel。",
                action=s1_sql_structure,
                extra_hold=0.7,
            ),
            SceneSpec(
                "exp_inline_edit",
                "像改表格一样双击改数据并预览 SQL",
                "遇到测试库或码表要临时校准一条记录，不用专门手写更新语句。双击打开支行机构表，直接点中单元格改文字，改过的格子会立刻高亮提醒。提交之前点一下预览 SQL，确认只精准改到这一行，心里完全有底。",
                action=s2_inline_edit,
                extra_hold=0.7,
            ),
            SceneSpec(
                "exp_rollback",
                "自动记变更、输四位验证码一键还原",
                "点保存提交后，刚才改前的原值已经自动记在了变更日志里。要是发现改错了，切到变更日志点一键回滚，弹窗会给你四位随机数字验证码防止手滑误点，输对数字就能瞬间把表里的数据恢复原样。",
                action=s3_commit_rollback,
                extra_hold=0.7,
            ),
            SceneSpec(
                "exp_ai_npl",
                "AI 自然语言只读查数",
                "如果业务突然让你排查复杂异常，自己写多表关联太费时间，就切到 AI 探查。先在左边勾选要查的表，再用大白话发问，比如让它查借据表里有没有余额为负、或者逾期超过一百八十天却还标着正常的贷款。AI 会自己分步查库汇总，几秒就揪出七笔负余额和十二笔合计一点四八亿元的问题贷款，点开步骤还能看到它跑的每一条真实 SQL。",
                action=s4_ai_npl,
                extra_hold=0.7,
            ),
            SceneSpec(
                "exp_ai_aml_readonly",
                "反洗钱拆单扫描与严防 AI 误改库",
                "接着再让它扫一遍连续卡在五万元线下的疑似拆单转账，四十八笔可疑流水和背后同一个对手方马上浮出水面。最后我们故意试探它，让它直接用 UPDATE 把那十二笔错标记录改掉——系统立刻硬拦截，因为 AI 探查全程锁死只读权限，只准查、不准改，在生产环境用也能完全放心。",
                action=s5_ai_aml_readonly,
                extra_hold=0.8,
            ),
        ],
    )


# =========================================================================
# 6. 多邻国串讲（覆盖 ch12，约 2 分钟）
# =========================================================================
def film_vid_polyglot() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "polyglot", 650)

    def s1_naming(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        ta = vis.locator("textarea").first
        cur.click(ta, 150)
        ta.fill("对公客户统一编号\n逾期本金金额\n贷款执行年利率\n可疑拆单预警标识\n统一社会信用代码\n累计交易金额")
        page.wait_for_timeout(300)
        run_b = vis.locator("button.mac-btn-primary, button", has_text="开始命名").first
        cur.click(run_b, 1500)
        cur.move_xy(740, 460, steps=18)

    def s2_ddl(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        ddl_b = vis.locator("button", has_text="查看建表 DDL").first
        if ddl_b.count() > 0:
            cur.click(ddl_b, 850)
            cur.move_xy(720, 440, steps=18)
            page.wait_for_timeout(700)
            cur.close_modal_if_open(300)

    def s3_translate_setup(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        cur.click(vis.locator(".win-titlebar-center button", has_text="方言翻译").first, 700)
        sels = vis.locator("select")
        for i in range(sels.count()):
            sel = sels.nth(i)
            opts = sel.locator("option").all_text_contents()
            for idx, txt in enumerate(opts):
                if "星环" in txt and "Inceptor" in txt and "目标:" not in txt:
                    sel.select_option(index=idx)
                    page.wait_for_timeout(450)
                    break
        sch_in = vis.locator('input[placeholder*="Schema"], input').first
        tbl_in = vis.locator('input[placeholder*="表名"], input[placeholder*="视图"]').first
        if sch_in.count() > 0:
            cur.type_text(sch_in, "bank_inceptor", delay_ms=40, pause_ms=180)
        if tbl_in.count() > 0:
            cur.type_text(tbl_in, "v_l4_east_credit_summary", delay_ms=35, pause_ms=180)
        for i in range(sels.count()):
            sel = sels.nth(i)
            opts = sel.locator("option").all_text_contents()
            for idx, txt in enumerate(opts):
                if "目标:" in txt and "GaussDB(DWS)" in txt:
                    sel.select_option(index=idx)
                    page.wait_for_timeout(300)
                    break
        tr_b = vis.locator("button.mac-btn-primary, button", has_text="开始翻译").first
        cur.click(tr_b, 2600)

    def s4_mapping(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        map_b = vis.locator("button", has_text="字段映射").first
        if map_b.count() > 0:
            cur.click(map_b, 850)
        cur.move_xy(740, 560, steps=18)
        cur.move_xy(740, 680, steps=18)

    return _record_walkthrough(
        video_id="vid-polyglot",
        badge="应用串讲 · 多邻国",
        title="中文一键起规范英文名，跨库翻译复杂视图",
        subtitle="新表建模省心起名 × 老系统多层视图搬家利器",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "poly_naming",
                "智能起名与跨库视图翻译",
                "建新表最头疼的两件事，一是给一堆中文字段起统一好记的英文名，二是把老数据库的表和视图搬到新数据库里改语法。打开多邻国，先看智能命名：把业务需求文档里的中文名称一行一个粘进去，点开始命名，工具会优先对照国发银行已有的标准词根，再结合大模型补充，一次性给出规范的英文列名和建议数据类型。",
                action=s1_naming,
                extra_hold=0.7,
            ),
            SceneSpec(
                "poly_ddl",
                "直接拼出带中文注释的建表语句",
                "名字和类型确认满意后，点一下查看建表 DDL，系统立刻把所有字段、类型和中文注释拼成一份工整的目标库建表语句，复制下来就能直接拿去评审或者执行建表，再也不用自己对着 Excel 手拼逗号和括号。",
                action=s2_ddl,
                extra_hold=0.7,
            ),
            SceneSpec(
                "poly_view_trans",
                "一键翻译星环四层嵌套视图到华为 DWS",
                "再来看跨库搬家的重头戏：切到方言翻译。国发银行的老星环平台里有一张叠了四层的监管汇总视图，平时人工迁这种视图得一层层往下翻基表查字段类型，少说折腾半小时。这里选好来源库和视图名，目标选华为 DWS，点开始翻译，系统会自动顺着四层视图一直查到最底层的基表，把每一列的真实类型和注释全找齐。",
                action=s3_translate_setup,
                extra_hold=0.7,
            ),
            SceneSpec(
                "poly_mapping",
                "核对字段对照与自动补齐目标库优化语法",
                "翻译完成后展开底部的字段映射，能清楚看到每一列是怎么从星环类型转成华为 DWS 类型的。同时系统已经自动帮你补上了列存压缩和分布键等新库专属语法，把原本容易踩坑的跨库翻译变成了几秒钟的一键活。",
                action=s4_mapping,
                extra_hold=0.8,
            ),
        ],
    )


# =========================================================================
# 7. Data.O.G 智能助手串讲（覆盖 ch13，约 2 – 2.5 分钟）
# =========================================================================
def film_vid_ai_assistant() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "ai_assistant", 800)

    def _send(page: Any, cur: CursorHelper, prompt: str, wait_ms: int = 3600) -> None:
        vis = _active_win(page)
        ta = vis.locator("textarea").last
        cur.click(ta, 140)
        ta.fill(prompt)
        page.wait_for_timeout(180)
        send_b = vis.locator("button", has_text="发送").last
        if send_b.count() == 0 or not send_b.is_visible():
            send_b = vis.locator("button", has_text="启动 Goal").last
        if send_b.count() > 0 and send_b.is_visible():
            cur.click(send_b, wait_ms)
        else:
            page.keyboard.press("Enter")
            page.wait_for_timeout(wait_ms)

    def s1_explain(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        opt_chip = vis.locator("button", has_text="性能优化").first
        if opt_chip.count() > 0:
            cur.click(opt_chip, 400)
        _send(
            page,
            cur,
            "请分析 dwd_bank.dwd_loan_receipt 查询逾期超180天隐匿不良贷款的真实执行计划性能瓶颈，并结合 DWS 9.1 知识库给出索引优化建议。",
            wait_ms=4000,
        )

    def s2_drawer(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        for lbl in ("库表·智库", "智库"):
            drawer_b = vis.locator("button", has_text=lbl).first
            if drawer_b.count() > 0:
                cur.click(drawer_b, 800)
                cur.move_xy(1160, 420, steps=16)
                page.wait_for_timeout(700)
                cur.click(drawer_b, 350)
                break

    def s3_proposal(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        ddl_chip = vis.locator("button", has_text="DDL 助手").first
        if ddl_chip.count() > 0:
            cur.click(ddl_chip, 380)
        _send(
            page,
            cur,
            "请基于 DWS 9.1 规范为我生成一张反洗钱拆单预警表 ads_reg.ads_aml_split_alert 的建表 DDL 与索引提案，待我确认。",
            wait_ms=3600,
        )

    def s4_goal(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        goal_btn = vis.locator("button", has_text="Goal").first
        if goal_btn.count() > 0:
            cur.click(goal_btn, 450)
        file_in = vis.locator('input[type="file"]').first
        if file_in.count() > 0:
            file_in.set_input_files(str(DEMO_FILES / "risk_audit_proc.sql"))
            page.wait_for_timeout(900)
        _send(
            page,
            cur,
            "请对上传的 risk_audit_proc.sql 存储过程执行全量静态血缘剖析与高危性能隐患审计。",
            wait_ms=3800,
        )

    return _record_walkthrough(
        video_id="vid-ai-assistant",
        badge="应用串讲 · 智能助手",
        title="慢查询调优、建表审批与长脚本自动拆解",
        subtitle="像一位随叫随到的资深数仓同事，干活有据可查、改库绝不越权",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "ai_explain",
                "深度思考、方案把关与 Goal 任务",
                "最后来看 Data.O.G 智能助手。它既能连着真实数据库干活，也能断网纯聊语法问题。平时遇到跑得慢的查询，点一下性能优化场景发问，助手会先亮出思考过程，在只读模式下实跑一遍执行计划，同时去翻内置的华为 DWS 知识库，告诉你瓶颈卡在哪张表、该建什么索引，句句都有真实依据。",
                action=s1_explain,
                extra_hold=0.7,
            ),
            SceneSpec(
                "ai_drawer",
                "右侧随时对照表结构与知识库原文",
                "觉得助手引用的规范想亲自复核一下？点右上角滑出右侧抽屉，当前库的表字段、命中的知识库原文都在手边，不用切窗口到处翻文档，看完随手收起继续对话。",
                action=s2_drawer,
                extra_hold=0.7,
            ),
            SceneSpec(
                "ai_proposal",
                "让 AI 起草建表方案，人工卡片把关执行",
                "如果需要建一张新的反洗钱预警表，切到 DDL 助手提需求就行。助手会按国发银行标准字段和 DWS 规范写好建表语句，但绝不会自己偷偷往库里执行，而是推给你一张清晰的确认卡片：普通建表审完一键确认，真要涉及删改数据还会要求输入确认词，风险完全抓在人手里。",
                action=s3_proposal,
                extra_hold=0.7,
            ),
            SceneSpec(
                "ai_goal",
                "上传长存储过程，用 Goal 模式一口气查透",
                "碰到几百行、绕来绕去的风控存储过程，直接把脚本拖进对话框，助手立刻先画出表之间的上下游依赖和高危雷区。打开 Goal 模式后，它会自己把复杂审计拆成几个小步骤一步步做完，直到全部检查点验收通过才交卷，帮你省下大半天通读老代码的时间。",
                action=s4_goal,
                extra_hold=0.9,
            ),
        ],
    )


def main() -> None:
    results = [
        film_vid_overview(),
        film_vid_settings(),
        film_vid_standard(),
        film_vid_comparator(),
        film_vid_explorer(),
        film_vid_polyglot(),
        film_vid_ai_assistant(),
    ]
    out_manifest = MANIFESTS_DIR / "manifest_videos.json"
    out_manifest.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n[全部 7 支串讲视频完成] {out_manifest}", flush=True)


if __name__ == "__main__":
    main()
