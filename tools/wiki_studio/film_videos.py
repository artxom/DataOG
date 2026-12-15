"""7 支核心场景化串讲视频录制脚本 (film_videos.py).

遵循 .agents/skills/wiki-editorial/SKILL.md 干练务实标准，覆盖全部 6 大核心应用及 v5.1.x 新特性：
1. vid-overview     : 全景导览——国发银行数据治理全流程与官方插件体系
2. vid-settings     : 系统配置——离线授权、数据源连接、团队同步与运维工具
3. vid-standard     : 数据标准——标准字典、落标改造、变更回滚与代码改写
4. vid-comparator   : 数据比对——库对管理、相似度匹配、血缘解析与全量核对
5. vid-explorer     : 数据探查——SQL 查询、受控编辑、批量粘贴与 AI 只读探查
6. vid-polyglot     : 多邻国——智能命名与跨方言建表/视图转换
7. vid-ai-assistant : Data.O.G 智能助手——执行计划调优、DDL 审批提案与长脚本审计
"""

from __future__ import annotations

import json
import re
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
    poster_scene_idx: int = 0,
) -> Dict[str, Any]:
    work_dir = WORK_ROOT / video_id
    work_dir.mkdir(parents=True, exist_ok=True)
    print(f"\n[串讲视频] === {video_id}: {title} ===", flush=True)

    synth_scenes = synthesize_scenes(scenes, str(work_dir / "audio"))
    voice_total = sum(s.duration for s in synth_scenes)
    print(
        f"  配音合成完成: {len(synth_scenes)} 个段落, 预计总时长约 {voice_total + 1.5 + len(synth_scenes)*0.6:.1f}s",
        flush=True,
    )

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
        poster_scene_idx=poster_scene_idx,
    )
    print(
        f"  [完成] {out_mp4} | 时长 {meta['duration']:.1f}s | 体积 {meta['size_bytes']/1024/1024:.2f} MB",
        flush=True,
    )
    return {"video_id": video_id, **meta}


# =========================================================================
# 1. 全景导览串讲视频（涵盖六大核心应用 + 三款官方扩展插件）
# =========================================================================
def film_vid_overview() -> Dict[str, Any]:
    def s1_desktop(page: Any, cur: CursorHelper, _d: float) -> None:
        cur.move_xy(460, 860, steps=22)
        cur.move_xy(980, 860, steps=24)
        cur.click(page.locator("#btn-menubar-search"), 450)
        cur.type_text(page.locator("#spotlight-input"), "loan", delay_ms=80, pause_ms=900)
        cur.click(page.locator("#spotlight-close"), 300)

    def s2_connections(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_dock(page, cur, "settings", 600)
        _open_settings_section(page, cur, "数据库连接", 550)
        vis = _active_win(page)
        test_btns = vis.locator("button", has_text="测试")
        for i in range(min(test_btns.count(), 3)):
            cur.click(test_btns.nth(i), 580)

    def s3_std_dict_check(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_dock(page, cur, "standard", 650)
        _switch_std_tab(page, cur, "1. 标准字典", 650)
        vis = _active_win(page)
        inp = vis.locator('input[type="search"], input[placeholder*="搜索"], input[placeholder*="检索"]').first
        if inp.count() > 0:
            cur.type_text(inp, "贷款", delay_ms=85, pause_ms=650)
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
        cur.move_xy(760, 420, steps=16)
        _switch_std_tab(page, cur, "3. 贯标后代码调整", 750)
        cur.move_xy(720, 460, steps=16)

    def s5_comparator(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_dock(page, cur, "comparator", 850)
        vis = _active_win(page)
        pair_item = vis.locator(".mac-sidebar .cmp-pair-item", has_text="dwd_loan_receipt").first
        if pair_item.count() > 0:
            cur.click(pair_item, 750)
        lin_tab = vis.locator(".win-titlebar-center .seg-btn", has_text="血缘解析").first
        if lin_tab.count() > 0:
            cur.click(lin_tab, 600)
        rec_tab = vis.locator(".win-titlebar-center .seg-btn", has_text="数据核对").first
        if rec_tab.count() > 0:
            cur.click(rec_tab, 650)
            cur.move_xy(720, 460, steps=16)

    def s6_explorer(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_dock(page, cur, "explorer", 700)
        vis = _active_win(page)
        _expand_tree_table(vis, cur, "华为", "dwd_bank", "dwd_org_branch_info", mode="dblclick", wait_ms=850)
        paste_b = vis.locator("button", has_text="粘贴行").first
        if paste_b.count() > 0:
            cur.move_to(paste_b, steps=14)
        ai_tab = vis.locator(".win-titlebar-center button", has_text="AI 探查").first
        if ai_tab.count() > 0:
            cur.click(ai_tab, 750)
            cur.move_xy(740, 440, steps=14)

    def s7_polyglot_assistant(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_dock(page, cur, "polyglot", 650)
        vis = _active_win(page)
        cur.click(vis.locator(".win-titlebar-center button", has_text="方言翻译").first, 650)
        _open_dock(page, cur, "ai_assistant", 750)
        vis = _active_win(page)
        for lbl in ("性能优化", "DDL 助手"):
            b = vis.locator("button", has_text=lbl).first
            if b.count() > 0:
                cur.click(b, 500)

    def s8_plugins_showcase(page: Any, cur: CursorHelper, _d: float) -> None:
        for pid in ("toolkit", "data_migrator", "cbhb"):
            btn = page.locator(f'#os-dock button[data-app-id="{pid}"]')
            if btn.count() > 0:
                cur.click(btn, 850)
                cur.move_xy(740, 420, steps=14)

    def s9_team_sync(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_dock(page, cur, "settings", 600)
        _open_settings_section(page, cur, "工作区协作", 650)
        _open_settings_section(page, cur, "版本同步", 750)
        cur.move_xy(780, 420, steps=16)

    return _record_walkthrough(
        video_id="vid-overview",
        badge="全景导览 · 核心模块与扩展插件",
        title="国发银行数据治理全流程与官方插件体系",
        subtitle="一次配置数据源，贯通标准落标、跨库核对、受控探查、异构迁移与行内模板交付",
        scenes=[
            SceneSpec(
                "overview_desktop",
                "工作台布局与全局检索",
                "Data.O.G 将系统配置、数据标准、数据比对、数据探查、多邻国与智能助手整合在同一工作台，并支持按需挂载官方扩展插件。任意界面按 Command K，即可跨已连接的全部数据源检索表名、字段名与中文注释，直接跳转定位。",
                action=s1_desktop,
                extra_hold=0.65,
            ),
            SceneSpec(
                "overview_connections",
                "多引擎连接与凭据隔离",
                "本演示基于国发银行数仓迁移场景展开。在系统配置中接入华为 DWS、星环和 MySQL 三套库，常用引擎内置原生驱动，无需额外配置 Java。测试连通后全部模块与插件共享连接列表，账号密码仅保存在本机私有库，不随工作区外泄。",
                action=s2_connections,
                extra_hold=0.65,
            ),
            SceneSpec(
                "overview_standard_check",
                "标准字典与落标核验",
                "进入数据标准模块，导入国发银行一百六十四条金融数据标准，并按方言维护字段物理格式。切换至落标绑定与贯标，选中任意业务表，系统按标准核对字段名、类型长度与中文注释，并直观标出不达标项。",
                action=s3_std_dict_check,
                extra_hold=0.65,
            ),
            SceneSpec(
                "overview_standard_exec",
                "批量改造与代码同步改写",
                "确认改造范围后，在执行队列进行实时核验并批量执行改表，执行前自动创建还原点，支持按变更日志逆向回滚。表结构落地后进入贯标后代码调整，上传下游 SQL 与 JBO、MyBatis XML，系统依据变更账本自动替换旧字段并保留原格式。",
                action=s4_std_queue_and_code,
                extra_hold=0.65,
            ),
            SceneSpec(
                "overview_comparator",
                "跨库结构诊断与全量核对",
                "独立的数据比对应用无需前置数据标准，顶部库对横幅条支持快速切换比对链路并归组历史未归属表对。主表采用全左对齐 Diff 视图定位字段截断与精度缩水，配套存储过程 AI 血缘解析与只读全量核对回执。",
                action=s5_comparator,
                extra_hold=0.65,
            ),
            SceneSpec(
                "overview_explorer",
                "SQL 探查、批量粘贴与只读 AI",
                "日常查表与核数使用数据探查：除 SQL 执行、结构与 DDL 查看及双击行内编辑外，现已支持直接粘贴 Excel 或 CSV 多行数据新增并可视化调整列映射；切至 AI 探查可用自然语言多步查询异常，底层锁定只读会话阻断写操作。",
                action=s6_explorer,
                extra_hold=0.65,
            ),
            SceneSpec(
                "overview_polyglot_assistant",
                "多邻国转换与智能助手",
                "新建表与迁移多层嵌套视图交由多邻国完成智能命名与跨方言 DDL 转换。复杂慢查询调优、规范建表提案与长存储过程审计使用智能助手，系统结合只读 EXPLAIN 与本地知识库分析，涉及写库动作一律通过确认卡片经人工审批后执行。",
                action=s7_polyglot_assistant,
                extra_hold=0.65,
            ),
            SceneSpec(
                "overview_plugins",
                "三大官方扩展插件协同",
                "底部扩展区已集成三款官方插件：便利工具箱提供批量日期复制、表锁清场与跨库结构同步；数据迁移内置 Rust Sidecar 极速引擎，支持环境写锁、流式脱敏、本地归档与跨库轧差验收；渤海银行对接插件融合落标成果批量配置治理属性并导出 PG、DWS 双模板。",
                action=s8_plugins_showcase,
                extra_hold=0.7,
            ),
            SceneSpec(
                "overview_team_sync",
                "零密码工作区与 Git/SVN 同步",
                "团队协作阶段可通过工作区导出无密码文件进行增量合并，或接入 Git 与 SVN 仓库按表分片定时同步，并按提交历史回退工作区状态。后续可按需观看各应用与插件的专题串讲，或查阅分步操作指南。",
                action=s9_team_sync,
                extra_hold=0.85,
            ),
        ],
    )


# =========================================================================
# 2. 系统配置串讲（覆盖 ch01 – ch04，含 v5.0.1–v5.0.2 桌面运行与退服）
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
        cur.click(page.locator("#btn-menubar-home"), 550)
        cur.move_xy(80, 175, steps=14)
        cur.click(page.locator("#menubar-apple-menu button", has_text="关于 Data.O.G"), 650)
        cur.close_modal_if_open(300)

    def s2_conns(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_dock(page, cur, "settings", 600)
        _open_settings_section(page, cur, "数据库连接", 550)
        vis = _active_win(page)
        test_btns = vis.locator("button", has_text="测试")
        for i in range(min(test_btns.count(), 3)):
            cur.click(test_btns.nth(i), 620)
        edit_btn = vis.locator("button", has_text="编辑").first
        if edit_btn.count() > 0:
            cur.click(edit_btn, 650)

    def s3_jdbc_theme(page: Any, cur: CursorHelper, _d: float) -> None:
        _open_settings_section(page, cur, "JDBC 驱动", 600)
        cur.move_xy(800, 420, steps=16)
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
        _open_settings_section(page, cur, "应用插件", 600)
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
        title="离线授权、数据源连接、团队同步与运维工具",
        subtitle="一次配置全平台共享 · 凭据本机隔离 · 工作区零密码团队协同",
        poster_scene_idx=1,
        scenes=[
            SceneSpec(
                "settings_desktop",
                "离线激活与桌面操作",
                "Data.O.G 采用离线非对称授权机制，桌面端默认以无黑框后台与独立应用窗口启动，重复双击自动复用现有实例。窗口支持最小化收纳至底部右侧保留现场，Command K 可跨库检索对象，左上角菜单集中提供操作手册、开发新工具、重启后台服务与安全退出。",
                action=s1_desktop,
                extra_hold=0.65,
            ),
            SceneSpec(
                "settings_conns",
                "多引擎数据源连接与凭据隔离",
                "进入数据库连接页，配置华为 DWS、星环和 MySQL 三套库。主流引擎使用内置原生驱动直连，免配 Java 环境，点击测试即可验证连通延迟。编辑档案时，主机、端口与库名随工作区共享，账号密码仅存于本机私有库，导入他人工作区后按端点自动匹配。",
                action=s2_conns,
                extra_hold=0.65,
            ),
            SceneSpec(
                "settings_jdbc_theme",
                "自定义 JDBC 驱动与外观配置",
                "需要接入达梦、Oracle、DB2 或 GBase 时，在 JDBC 驱动页上传对应 jar 包并按模板填写连接参数，驱动采用按需懒加载，不影响原生通道性能。外观与图标页支持切换预设壁纸、上传自定义桌面背景与品牌图标。",
                action=s3_jdbc_theme,
                extra_hold=0.6,
            ),
            SceneSpec(
                "settings_workspaces",
                "团队工作区与版本同步",
                "不同项目或环境可建立独立工作区即时切换，互不干扰。点击导出工作区生成零密码 .dataog.db 文件交付协作成员；收到同事工作区后，通过合并同事进度三步向导选择模块范围、重映射数据源并指定冲突策略，完成增量无损合入。",
                action=s4_workspaces,
                extra_hold=0.65,
            ),
            SceneSpec(
                "settings_vcs",
                "Git 与 SVN 分片自动同步",
                "已有代码仓库的团队可在版本同步页接入 Git 或 SVN，系统将工作区按表拆分为多份小文件同步，Windows 安装包已内置精简版 SVN 命令行。开启十五分钟定时同步后多人并行维护不同表不易冲突，版本历史页支持浏览提交记录并按节点回退。",
                action=s5_vcs,
                extra_hold=0.65,
            ),
            SceneSpec(
                "settings_llm_kb",
                "AI 模型、知识库与平台运维",
                "在 AI 模型页接入内网或云端 OpenAI 兼容接口，通过连通检测与能力探查自动评估模型档位，API Key 严格留存本机私有库。参考知识库预装华为 DWS、星环与 PG 语法规范，支持离线检索与导入行内规范文档，供 AI 功能生成 SQL 时引用依据。",
                action=s6_llm_kb,
                extra_hold=0.65,
            ),
            SceneSpec(
                "settings_plugins_ops",
                "应用插件、增量升级与性能诊断",
                "应用插件页支持安装、启停与安全卸载独立插件包，单个插件异常不影响主工作台；左上角开发新工具可快速生成标准插件工程。版本与升级页支持导入约一兆的加密增量包离线升级并支持回退，性能诊断页可运行基准检测并导出脱敏诊断报告。",
                action=s7_plugins_ops,
                extra_hold=0.8,
            ),
        ],
    )


# =========================================================================
# 3. 数据标准串讲（覆盖 ch05、ch06、ch07、ch09）
# =========================================================================
def film_vid_standard() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "standard", 650)
        _switch_std_tab(page, cur, "1. 标准字典", 650)

    def s1_dict(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        inp = vis.locator('input[type="search"], input[placeholder*="搜索"], input[placeholder*="检索"]').first
        if inp.count() > 0:
            cur.type_text(inp, "贷款", delay_ms=95, pause_ms=650)
            inp.fill("")
        edit_b = vis.locator("button", has_text="编辑").first
        if edit_b.count() > 0:
            cur.click(edit_b, 700)
            page.wait_for_timeout(550)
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
            confirm_b = page.locator(
                "#global-modal[open] button.mac-btn-primary, #global-modal[open] button",
                has_text="确认",
            ).first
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
            page.wait_for_timeout(750)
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
        xml_in.set_input_files(
            [str(DEMO_FILES / "jbo_loan_contract.xml"), str(DEMO_FILES / "LoanContractMapper.xml")]
        )
        page.wait_for_timeout(650)
        run_b = vis.locator("button", has_text="开始分析与改写").first
        cur.click(run_b, 1400)
        mybatis_tab = vis.locator(".sql-rewrite-file-tab", has_text="LoanContractMapper").first
        if mybatis_tab.count() > 0:
            cur.click(mybatis_tab, 850)

    return _record_walkthrough(
        video_id="vid-standard",
        badge="应用串讲 · 数据标准",
        title="标准字典、落标改造、变更回滚与代码改写",
        subtitle="国发银行信贷合同表与账户表端到端贯标改造流程",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "std_dict",
                "标准字典导入与检索",
                "数据标准模块按标准字典、落标改造与代码调整三步展开。第一步维护全行标准字典：这里已导入一百六十四条金融数据标准，按编号统一管理华为 DWS、星环、MySQL 与 Oracle 等多方言物理格式；批量导入 Excel 时自动求值跨表公式并清洗异常占位符。",
                action=s1_dict,
                extra_hold=0.65,
            ),
            SceneSpec(
                "std_compliance",
                "落标核验与动态适配",
                "切至第二步落标绑定与贯标，在左侧目录树点选客户基础信息表，右侧按列对照当前物理结构与标准定义，清晰标出命名、长度与注释差异。遇到特定编码环境需要字符扩容或转 NVARCHAR2 时，可通过对标设置配置库级动态适配并实时试算，不修改原始标准字典。",
                action=s2_compliance,
                extra_hold=0.65,
            ),
            SceneSpec(
                "std_live_alter",
                "队列实时核验与在线改表",
                "将待改字段加入执行队列后，先执行实时核验拉取最新库表结构，并按风险级别分组展示待改项。勾选贷款合同表的四条规则发起执行，系统弹出变更汇总确认框并默认在执行前创建还原点，确认后在事务内完成改名、类型调整与注释补齐。",
                action=s3_live_alter,
                extra_hold=0.65,
            ),
            SceneSpec(
                "std_rebuild",
                "改名冲突识别与保序重建",
                "遇到字段链式改名或分布键变更等无法直接 ALTER 的场景，系统自动切换为保序重建策略。预览完整影子表 DDL，按原表物理列序建表、迁移数据并校验两百行记录完全一致后再切换表名，避免下游依赖列序的查询受影响。",
                action=s4_rebuild,
                extra_hold=0.65,
            ),
            SceneSpec(
                "std_changelog",
                "变更审计与还原点回滚",
                "每次改表动作自动写入变更日志，支持在合并净变化的有效变更与按时间线排列的完整流水之间切换。可随时创建命名还原点或导出五页签可编辑审计 Excel 提交评审；需撤回时点击回滚先预览逆向 SQL 清单，核对无误后再执行还原。",
                action=s5_changelog,
                extra_hold=0.65,
            ),
            SceneSpec(
                "std_sql_rewrite",
                "SQL 脚本自动改写",
                "表结构调整完成后切至第三步贯标后代码调整，系统自动关联第二步的变更账本。上传信贷日终 ETL 脚本并启动分析，本地确定性引擎按表别名与子查询作用域将旧字段替换为标准新名，并补齐日期字面量类型转换，改动项通过红绿 Diff 逐行复核。",
                action=s6_sql_rewrite,
                extra_hold=0.65,
            ),
            SceneSpec(
                "std_xml_rewrite",
                "JBO 与 MyBatis XML 精准改写",
                "切换至 XML 映射改写页签，批量上传 JBO 与 MyBatis 配置文件。系统仅精准替换命中字段与内嵌查询片段，完整保留原有缩进、换行、属性顺序与中文注释，切换文件标签核对结构体检报告无误后即可打包导出。",
                action=s7_xml_rewrite,
                extra_hold=0.8,
            ),
        ],
    )


# =========================================================================
# 4. 数据比对串讲（全面更新至 v5.1.0 全链路交互重构）
# =========================================================================
def film_vid_comparator() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "comparator", 850)

    def s1_banner_inbox_similarity(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        env_pill = vis.locator(".cmp-env-pill").first
        if env_pill.count() > 0:
            cur.click(env_pill, 650)
            cur.click(env_pill, 350)
        inbox_btn = vis.locator(".cmp-inbox-btn").first
        if inbox_btn.count() > 0:
            cur.click(inbox_btn, 900)
            auto_btn = page.locator("#global-modal[open] button", has_text="按推断自动归组").first
            if auto_btn.count() > 0:
                cur.click(auto_btn, 1000)
            cur.close_modal_if_open(300)
        add_btn = vis.locator("button", has_text="添加表对").first
        if add_btn.count() > 0:
            cur.click(add_btn, 1100)
            cur.move_xy(740, 460, steps=16)
            cur.close_modal_if_open(300)

    def s2_diff_structure(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        pair_item = vis.locator(".mac-sidebar .cmp-pair-item", has_text="dwd_loan_receipt").first
        if pair_item.count() > 0:
            cur.click(pair_item, 850)
        std_chk = vis.locator(".cmp-col-toggle-lbl", has_text="数据标准").first
        if std_chk.count() > 0:
            cur.click(std_chk, 600)
            cur.click(std_chk, 450)
        cur.move_xy(740, 420, steps=16)
        cur.move_xy(740, 560, steps=16)

    def s3_lineage(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        lin_tab = vis.locator(".win-titlebar-center .seg-btn", has_text="血缘解析").first
        cur.click(lin_tab, 600)
        cur.move_xy(720, 380, steps=14)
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

    def s4_reconcile_run(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        cust_pair = vis.locator(".mac-sidebar .cmp-pair-item", has_text="dwd_cust_base_info").first
        if cust_pair.count() > 0:
            cur.click(cust_pair, 650)
        rec_tab = vis.locator(".win-titlebar-center .seg-btn", has_text="数据核对").first
        cur.click(rec_tab, 700)
        cur.move_xy(720, 440, steps=14)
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
        title="库对管理、相似度匹配、血缘解析与全量核对",
        subtitle="免前置数标 · 全左对齐 Diff 诊断 · 只读全量一致性核对",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "cmp_banner_inbox",
                "库对横幅条与未归属收件箱",
                "数据比对顶部常驻库对横幅条，清晰展示当前来源库与目标库并支持一键切换。历史未归属表对统一收纳在右上角收件箱，系统扫描本地元数据缓存自动反查库归属并按推断批量归组；新增表对时支持混合相似度匹配，仅百分之百同名默认勾选，相似候选附带前三备选供人工确认。",
                action=s1_banner_inbox_similarity,
                extra_hold=0.7,
            ),
            SceneSpec(
                "cmp_structure",
                "全左对齐 Diff 结构诊断",
                "左侧栏按来源 Schema 至目标 Schema 分组展示表清单并支持批量转移。选中贷款借据表，主区以全左对齐 Diff 视图呈现源列、诊断结论与目标列，高亮标出长度不足与小数精度缩窄风险；未映射字段可直接行内搜索配对，数据标准与加工逻辑列按需开关展开。",
                action=s2_diff_structure,
                extra_hold=0.7,
            ),
            SceneSpec(
                "cmp_lineage",
                "四级模板与存储过程 AI 血缘",
                "切至血缘解析，阶段一支持新版四级库环境 Excel 映射模板，单份文件可混写多组库对并自动归组建链。阶段二支持上传老系统存储过程，AI 穿透中间临时表推导端到端字段映射，对缺失上游加工逻辑的表生成追问卡片，可补充脚本或标为起点后写入链路。",
                action=s3_lineage,
                extra_hold=0.7,
            ),
            SceneSpec(
                "cmp_reconcile_run",
                "差异白名单与只读全量核对",
                "进入数据核对并选中客户基础信息表，可配置过滤条件与参数变量，并勾选空串与 NULL 等价、去尾随空格、数值尾零归一等异构差异白名单。启动核对后后台在只读会话流式比对全量数据，完成后生成回执单展示核对行数、一致率与豁免统计。",
                action=s4_reconcile_run,
                extra_hold=0.7,
            ),
            SceneSpec(
                "cmp_history",
                "差异明细下钻与历史回执复核",
                "存在差异时点击差异明细即可逐行核对来源值与目标值，并导出五页签审计 Excel 或离线 HTML 报告用于项目验收。全部核对批次归档在历史回执列表，点选即可复查历史结论并按原配置重新执行复核。",
                action=s5_diff_history,
                extra_hold=0.8,
            ),
        ],
    )


# =========================================================================
# 5. 数据探查串讲（覆盖 ch10、ch11，含 v5.1.1 Excel/CSV 多行粘贴新增）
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
            cur.click(prev_b, 650)
        struct_tab = vis.locator("button", has_text="结构").first
        if struct_tab.count() > 0:
            cur.click(struct_tab, 650)
        rows_tab = vis.locator("button", has_text="结果").first
        if rows_tab.count() > 0:
            cur.click(rows_tab, 400)

    def s2_inline_and_paste(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        _expand_tree_table(vis, cur, "华为", "dwd_bank", "dwd_org_branch_info", mode="dblclick", wait_ms=850)
        # 1. 双击行内编辑
        cell = vis.locator("tbody tr").first.locator("td").nth(2)
        if cell.count() > 0:
            cur.move_to(cell, steps=14)
            cell.dblclick()
            page.wait_for_timeout(240)
            ed_in = vis.locator("tbody input, tbody textarea").first
            if ed_in.count() > 0:
                ed_in.fill("国发总行营业部(校准)")
                page.keyboard.press("Enter")
                page.wait_for_timeout(400)
        # 2. v5.1.1 从 Excel/CSV 批量粘贴新增行
        paste_btn = vis.locator("button", has_text="粘贴行").first
        if paste_btn.count() > 0:
            cur.click(paste_btn, 550)
            paste_ta = page.locator("#global-modal[open] textarea.de-paste-textarea").first
            if paste_ta.count() > 0:
                tsv_data = (
                    "branch_id\tbranch_name\tparent_branch_id\tbranch_lvl_cd\tregion_cd\tfin_license_no\tvalid_ind\n"
                    "BR901\t国发银行自贸区支行\tBR002\t4\t120116\tB0001S312000901\t1\n"
                    "BR902\t国发银行科创园支行\tBR002\t4\t120102\tB0001S312000902\t1"
                )
                paste_ta.fill(tsv_data)
                paste_ta.dispatch_event("input")
                page.wait_for_timeout(750)
                apply_b = page.locator("#global-modal[open] button.mac-btn-primary").first
                if apply_b.count() > 0 and apply_b.is_enabled():
                    cur.click(apply_b, 650)
            else:
                cur.close_modal_if_open(250)
        adj_btn = vis.locator("button", has_text="调整粘贴").first
        if adj_btn.count() > 0:
            cur.click(adj_btn, 750)
            undo_b = page.locator("#global-modal[open] button", has_text="撤销本次").first
            if undo_b.count() > 0:
                cur.click(undo_b, 450)
            else:
                cur.close_modal_if_open(250)
        prev_sql_b = vis.locator("button", has_text="预览 SQL").first
        if prev_sql_b.count() > 0:
            cur.click(prev_sql_b, 700)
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
                raw_digits = (
                    (digits_el.text_content() or "")
                    if digits_el.count() > 0
                    else (page.locator("#global-modal").text_content() or "")
                )
                code_str = "".join(re.findall(r"\d", raw_digits))[:4]
                if len(code_str) == 4:
                    code_in = page.locator(
                        '#global-modal input[placeholder*="4 位"], #global-modal input[maxlength="4"]'
                    ).first
                    if code_in.count() == 0:
                        code_in = page.locator("#global-modal input").last
                    if code_in.count() > 0:
                        cur.type_text(code_in, code_str, delay_ms=85, pause_ms=300)
                        ok_b = page.locator("#global-modal button", has_text="验证并一键回滚").first
                        if ok_b.count() == 0:
                            ok_b = page.locator(
                                "#global-modal button.btn-danger, #global-modal button.mac-btn-primary"
                            ).last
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
        title="SQL 查询、受控编辑、批量粘贴与 AI 只读探查",
        subtitle="多库查询与 DDL 查看 × 批量粘贴与验证码回滚 × 强制只读 AI 探查",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "exp_sql",
                "目录树检索与 SQL 查询",
                "数据探查左侧按连接、Schema 与表层级展示对象树，支持拖拽调宽与忽略临时 Schema。我们在贯标后的贷款合同表执行统计 SQL，核实一千五百行数据完整无损；下方页签可随时切换查看字段结构、原始建表 DDL 或导出 CSV、Excel。",
                action=s1_sql_structure,
                extra_hold=0.65,
            ),
            SceneSpec(
                "exp_inline_paste",
                "行内编辑与 Excel/CSV 多行粘贴",
                "打开支行机构表可直接双击单元格修改内容，修改项自动高亮待提交。批量补录数据时，可直接按 Command V 或点击粘贴行导入 Excel 与 CSV 多行文本，系统自动匹配英文列名与中文注释表头、跳过自增主键，通过调整粘贴可实时预览前八行或单批次撤销，单批上限提升至两千条。",
                action=s2_inline_and_paste,
                extra_hold=0.7,
            ),
            SceneSpec(
                "exp_rollback",
                "变更留痕与四位验证码回滚",
                "点击预览 SQL 核对基于主键生成的精确更新语句后执行保存提交，修改前的原始记录自动记入本地变更日志。需要撤回时点击一键回滚并输入弹窗中的四位随机数字验证码，即可将记录准确恢复原值。",
                action=s3_commit_rollback,
                extra_hold=0.65,
            ),
            SceneSpec(
                "exp_ai_npl",
                "AI 只读自然语言查数",
                "切换至 AI 探查并勾选目标表，直接用中文描述排查口径，例如筛选负余额借据与逾期超一百八十天但五级分类仍标为正常的记录。系统自动拆解多步查询定位出七笔负余额与十二笔合计一点四八亿元的异常借据，每一步实际执行的 SQL 与结果集均可展开复核。",
                action=s4_ai_npl,
                extra_hold=0.7,
            ),
            SceneSpec(
                "exp_ai_aml_readonly",
                "连续追问与只读防线拦截",
                "在同一会话中可继续追问排查连续卡在五万元阈值下的疑似拆单流水，快速定位四十八笔汇向同一对手方的异常记录。若要求执行 UPDATE 修改数据，底层词法白名单与只读事务会直接拦截请求，保障生产库零误写风险。",
                action=s5_ai_aml_readonly,
                extra_hold=0.8,
            ),
        ],
    )


# =========================================================================
# 6. 多邻国串讲（覆盖 ch12）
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
        cur.move_xy(740, 460, steps=16)

    def s2_ddl(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        ddl_b = vis.locator("button", has_text="查看建表 DDL").first
        if ddl_b.count() > 0:
            cur.click(ddl_b, 850)
            cur.move_xy(720, 440, steps=16)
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
        cur.move_xy(740, 560, steps=16)
        cur.move_xy(740, 680, steps=16)

    return _record_walkthrough(
        video_id="vid-polyglot",
        badge="应用串讲 · 多邻国",
        title="智能命名与跨方言建表/视图转换",
        subtitle="标准词根批量命名 × 四层嵌套视图血缘穿透转换",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "poly_naming",
                "标准词根智能命名",
                "新建模型表时，进入多邻国的智能命名页签，将业务需求中的中文字段清单逐行粘贴并点击开始命名。系统优先检索国发银行标准字典词根，再结合模型规则补齐未命中项，一次性输出风格统一的英文列名与推荐数据类型。",
                action=s1_naming,
                extra_hold=0.65,
            ),
            SceneSpec(
                "poly_ddl",
                "生成带注释的目标库建表 DDL",
                "核对英文列名与精度后点击查看建表 DDL，系统自动按选定的目标数据库方言拼装完整的 CREATE TABLE 与 COMMENT 语句，可直接复制用于模型评审或在数据探查中执行建表。",
                action=s2_ddl,
                extra_hold=0.65,
            ),
            SceneSpec(
                "poly_view_trans",
                "四层嵌套视图血缘穿透转换",
                "切换至方言翻译处理异构迁移。选定星环库中的四层嵌套监管汇总视图，并将目标方言设为华为 DWS，启动翻译后系统递归穿透四层视图直达底层基表，还原每一列的真实物理类型与中文注释。",
                action=s3_translate_setup,
                extra_hold=0.65,
            ),
            SceneSpec(
                "poly_mapping",
                "核对字段映射与 DWS 存储策略",
                "展开底部字段映射清单，可逐列核对星环原类型到华为 DWS 类型的对应关系。生成的建表语句已自动补齐列存压缩与哈希分布键定义，降低异构迁移过程中的精度丢失与语法返工风险。",
                action=s4_mapping,
                extra_hold=0.8,
            ),
        ],
    )


# =========================================================================
# 7. Data.O.G 智能助手串讲（覆盖 ch13）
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
        title="执行计划调优、DDL 审批提案与长脚本审计",
        subtitle="只读实测 EXPLAIN · 本地知识库引用 · 分级确认卡片把关写操作",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "ai_explain",
                "执行计划调优与知识库溯源",
                "Data.O.G 智能助手支持在线连库分析与离线语法问答。选择性能优化场景并提交慢查询问题后，助手展示推理过程，在只读会话实测 EXPLAIN 执行计划并检索本地华为 DWS 知识库，定位全表顺序扫描根因并给出覆盖组合索引建议。",
                action=s1_explain,
                extra_hold=0.65,
            ),
            SceneSpec(
                "ai_drawer",
                "右侧抽屉随时核验表结构与原文",
                "需要复核字段定义或知识库条款时，点击右上角滑出库表与智库抽屉即可直接对照当前连接的元数据与命中规范原文，无需切换窗口，查阅完毕随时收起。",
                action=s2_drawer,
                extra_hold=0.65,
            ),
            SceneSpec(
                "ai_proposal",
                "DDL 变更提案与人工分级审批",
                "切至 DDL 助手提出建表需求，助手结合标准字段与 DWS 规范生成建表与索引语句。涉及写库或结构变更时不会静默执行，而是输出带风险定级的确认卡片，普通建表需人工审阅点击确认，高危删除或变更需输入确认词后方可放行。",
                action=s3_proposal,
                extra_hold=0.65,
            ),
            SceneSpec(
                "ai_goal",
                "长存储过程静态分析与 Goal 审计",
                "审查长存储过程时可直接上传脚本文件，系统先在本地静态解析上下游表依赖并标出隐式强转与列序风险。开启 Goal 模式后，助手自动拆分多步审计检查点依次核验，输出完整的风险定位表与等价优化 SQL。",
                action=s4_goal,
                extra_hold=0.85,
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
    print(f"\n[全部 7 支核心串讲视频完成] {out_manifest}", flush=True)


if __name__ == "__main__":
    main()
