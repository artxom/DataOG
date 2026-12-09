"""Part 2 实景录制：数据标准四步闭环旗舰工作流 (ch05 标准字典、ch06 落标与保序贯标、ch07 变更日志与回滚、ch08 五虚拟列跨环境比对与150表压测、ch09 贯标后 SQL 与 XML 自动调整)."""

from __future__ import annotations

import json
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
WORK_ROOT = get_work_root("renders_part2")
EDGE_PATH = find_chromium_executable()


def _active_win(page: Any) -> Any:
    return page.locator("#window-host > *:not([hidden])").first


def _open_dock(page: Any, cur: CursorHelper, app_id: str, wait_ms: int = 550) -> None:
    cur.click(page.locator(f'#os-dock button[data-app-id="{app_id}"]'), pause_ms=wait_ms)


def _switch_std_tab(page: Any, cur: CursorHelper, label: str, wait_ms: int = 700) -> None:
    vis = _active_win(page)
    cur.click(vis.locator(".win-titlebar-center button", has_text=label).first, pause_ms=wait_ms)


def _hold_to_pace(t_scene_start: float, target_sec: float, page: Any) -> None:
    rem = target_sec - (time.monotonic() - t_scene_start)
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

    synth_scenes = synthesize_scenes(scenes, str(work_dir / "audio"))
    print(f"  配音合成完成: {len(synth_scenes)} 个分镜, 纯语音 {sum(s.duration for s in synth_scenes):.1f}s", flush=True)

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
        page.set_default_timeout(15000)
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


def film_ch05_std_dict() -> Dict[str, Any]:
    shots = WIKI_MEDIA / "screenshots"

    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "standard", 650)
        _switch_std_tab(page, cur, "1. 标准字典", 700)

    def s1(page: Any, cur: CursorHelper, _d: float) -> None:
        cur.screenshot_webp(str(shots / "ch05_std_dict_overview.webp"))
        vis = _active_win(page)
        inp = vis.locator('input[type="search"], input[placeholder*="搜索"], input[placeholder*="检索"]').first
        if inp.count() > 0:
            cur.click(inp, 200)
            inp.fill("贷款")
            page.wait_for_timeout(650)
            cur.screenshot_webp(str(shots / "ch05_std_dict_search.webp"))
            page.wait_for_timeout(700)
            inp.fill("")
            page.wait_for_timeout(400)

    def s2(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 切换多库物理格式展示下拉框
        sels = vis.locator("select")
        for i in range(sels.count()):
            sel = sels.nth(i)
            opts = sel.locator("option").all_text_contents()
            if any("DWS" in o or "Argo" in o or "MySQL" in o for o in opts):
                cur.move_to(sel, steps=14)
                sel.select_option(index=min(2, len(opts) - 1))
                page.wait_for_timeout(600)
                sel.select_option(index=0)
                break
        # 点击第一条标准的「编辑」查看 46 列与 AN-AS 六列物理格式
        edit_b = vis.locator("button", has_text="编辑").first
        if edit_b.count() > 0:
            cur.click(edit_b, 650)
            cur.screenshot_webp(str(shots / "ch05_std_dict_edit_modal.webp"))
            page.wait_for_timeout(900)
            cur.close_modal_if_open(350)

    def s3(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        imp_b = vis.locator("button", has_text="导入标准字典").first
        if imp_b.count() > 0:
            cur.click(imp_b, 650)
            cur.screenshot_webp(str(shots / "ch05_std_dict_import_wizard.webp"))
            page.wait_for_timeout(900)
            cur.close_modal_if_open(350)

    return _record_chapter(
        chapter_id="ch05-std-dict",
        chapter_badge="第 05 章 · 数据标准 Step 1",
        chapter_title="全行数据标准字典中枢",
        chapter_subtitle="164 条金融数据标准 · 46 列多库物理格式 · 10 种数据库即切 · 公式与 #N/A 智能导入",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "dict_search",
                "164 条金融标准实时检索",
                "进入数据标准第一步：标准字典。这里以数据项编号为主键，统一托管了启明商业银行一百六十四条金融数据标准，涵盖客户、账户、信贷与反洗钱八大主题域，支持毫秒级全文检索。",
                action=s1,
            ),
            SceneSpec(
                "multi_dialect_formats",
                "46 列多库物理格式与 AN–AS 对齐",
                "同一条数据标准可同时定义华为 DWS、星环 ArgoDB、MySQL、Oracle 与达梦等十种物理格式。点击编辑可精细维护 AN 至 AS 六列数仓物理定义，全平台后续模块零延迟共享。",
                action=s2,
            ),
            SceneSpec(
                "two_step_import",
                "两步模板导入与公式智能清洗",
                "批量维护字典采用先下模板、再上传解析的两步向导，内置双阶段实时进度条，自动计算跨表 VLOOKUP 公式最终值，并将异常 #N/A 标记优雅置空。",
                action=s3,
            ),
        ],
    )


def film_ch06_std_migrate() -> Dict[str, Any]:
    shots = WIKI_MEDIA / "screenshots"

    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "standard", 600)
        _switch_std_tab(page, cur, "2. 落标绑定与贯标", 900)

    def s1(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 始终点左侧文字区 (offset_x=22) 避开右侧悬停「忽略」按钮，展开 dwd_bank 并选中 dwd_cust_base_info
        sidebar = vis.locator(".mac-sidebar").first
        sch_title = sidebar.locator(".tree-node-title", has_text="dwd_bank").first
        if sch_title.count() > 0:
            cur.click(sch_title, 550, offset_x=22)
        cust_node = sidebar.locator(".tree-node-title", has_text="dwd_cust_base_info").first
        if cust_node.count() > 0:
            cur.click(cust_node, 950, offset_x=22)
        cur.screenshot_webp(str(shots / "ch06_migrator_compliance.webp"))

    def s2(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 展开右上角「对标设置」抽屉，并打开「动态适配」弹窗演示实时试算
        drawer_btn = vis.locator("button", has_text="对标设置").first
        if drawer_btn.count() > 0:
            cur.click(drawer_btn, 600)
            cur.screenshot_webp(str(shots / "ch06_migrator_drawer.webp"))
            adapt_btn = vis.locator("button", has_text="配置").first
            if adapt_btn.count() == 0:
                adapt_btn = vis.locator("button", has_text="动态适配").first
            if adapt_btn.count() == 0:
                adapt_btn = vis.locator("button", has_text="适配").first
            if adapt_btn.count() > 0:
                cur.click(adapt_btn, 750)
                # 在适配弹窗切换预设，展示原长转 NVARCHAR2 或 1:3 扩容实时双栏试算
                nv_preset = page.locator("#global-modal button", has_text="NVARCHAR2").first
                if nv_preset.count() > 0:
                    cur.click(nv_preset, 700)
                cur.screenshot_webp(str(shots / "ch06_adaptation_preview.webp"))
                page.wait_for_timeout(800)
                cur.close_modal_if_open(350)
            # 收起抽屉保持画布舒展
            cur.click(drawer_btn, 350)

    def s3(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 打开库级离线报告导出弹窗预览 Schema 筛选与表级范围收敛
        exp_b = vis.locator("button", has_text="导出报告").first
        if exp_b.count() > 0:
            cur.click(exp_b, 650)
            cur.screenshot_webp(str(shots / "ch06_offline_report_modal.webp"))
            page.wait_for_timeout(700)
            cur.close_modal_if_open(350)
        # 切换至「贯标改造执行队列」并点击「实时核验」点亮全部 11 条 L1/L2/L4 与保序重建状态
        q_tab = vis.locator("button", has_text="贯标改造执行队列").first
        if q_tab.count() > 0:
            cur.click(q_tab, 750)
        verify_b = vis.locator("button", has_text="实时核验").first
        if verify_b.count() > 0:
            cur.click(verify_b, 1400)
        cur.screenshot_webp(str(shots / "ch06_migration_queue.webp"))

    def s4(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 勾选 dwd_loan_contract 的待改行并真实执行 DIRECT_ALTER！
        # 先预览一条 SQL 详情
        sql_btn = vis.locator("table button", has_text="SQL").first
        if sql_btn.count() > 0:
            cur.click(sql_btn, 650)
            cur.screenshot_webp(str(shots / "ch06_alter_sql_preview.webp"))
            cur.close_modal_if_open(350)

        # 勾选属于 dwd_loan_contract 的待改规则并点击执行（走真实 PG16 改表 + 自动生成变更日志！）
        rows = vis.locator("tbody tr")
        checked = 0
        for i in range(rows.count()):
            r = rows.nth(i)
            txt = r.text_content() or ""
            if "dwd_loan_contract" in txt:
                chk = r.locator('input[type="checkbox"]').first
                if chk.count() > 0 and not chk.is_checked():
                    cur.click(chk, 140)
                    checked += 1
        exec_btn = vis.locator("button", has_text="执行 (").first
        if checked > 0 and exec_btn.count() > 0:
            cur.click(exec_btn, 750)
            # 确认执行弹窗（勾选执行前自动创建 Checkpoint！）
            confirm_b = page.locator("#global-modal[open] button.mac-btn-primary, #global-modal[open] button", has_text="确认").first
            if confirm_b.count() > 0:
                cur.screenshot_webp(str(shots / "ch06_exec_confirm_risk.webp"))
                cur.click(confirm_b, 2600)
                cur.close_modal_if_open(300)

    def s5(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 展示 dwd_acct_swap_demo 的「保序重建」策略预览并真实执行保序重建！
        rows = vis.locator("tbody tr")
        target_row = None
        for i in range(rows.count()):
            r = rows.nth(i)
            txt = r.text_content() or ""
            if "dwd_acct_swap_demo" in txt:
                target_row = r
                break
        if target_row is not None:
            sql_b = target_row.locator("button", has_text="SQL").first
            if sql_b.count() > 0:
                cur.click(sql_b, 750)
                rb_prev = page.locator("#global-modal[open] button", has_text="保序重建").first
                if rb_prev.count() > 0:
                    cur.click(rb_prev, 850)
                cur.screenshot_webp(str(shots / "ch06_table_rebuild_sql.webp"))
                exec_rb = page.locator("#global-modal[open] button", has_text="执行保序重建").first
                if exec_rb.count() > 0:
                    cur.click(exec_rb, 2600)
                    cur.close_modal_if_open(350)
                else:
                    cur.close_modal_if_open(350)

    return _record_chapter(
        chapter_id="ch06-std-migrate",
        chapter_badge="第 06 章 · 数据标准 Step 2",
        chapter_title="单库落标核验、动态适配与保序贯标",
        chapter_subtitle="三维落标分级核验 · 库级动态适配试算 · 原地 ALTER · DWS 物理列保序原子重建",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "compliance_check",
                "左侧目录树与三维落标核验",
                "第二步聚焦单库落标绑定与贯标。左侧四级目录树实时展示全库达标徽标；点选客户基础表，字段名、归一化类型与中文注释三维差异同屏清晰呈现。",
                action=s1,
            ),
            SceneSpec(
                "drawer_adaptation",
                "对标设置抽屉与动态适配策略试算",
                "展开右上角对标设置抽屉，可按库切换标准格式与统计口径双开关，更能配置库级动态适配策略。在官方字典保持原样的前提下，实时试算字符三倍扩容或原长直转 NVARCHAR2 效果。",
                action=s2,
            ),
            SceneSpec(
                "report_and_queue",
                "库级离线报告与全局持久化队列",
                "支持按 Schema 范围导出断网可交互的库级 HTML 与单页 Excel 报告。切至贯标改造执行队列，系统已自动按 L1 改名至 L4 安全四级危险标色排程。",
                action=s3,
            ),
            SceneSpec(
                "live_alter",
                "真实执行原地 ALTER 贯标",
                "勾选贷款合同表的四条待改规则并点击执行，在执行前汇总确认并自动创建还原点。系统在真实华为 DWS 活库事务中完成改名与类型转换，自动核验达标并三秒绿光渐隐退场。",
                action=s4,
            ),
            SceneSpec(
                "live_rebuild",
                "链式占名冲突与 DWS 物理列保序重建",
                "遇到字段互换占名或分布列改类型时，引擎自动切换保序重建策略。预览按原始物理列序生成影子表的完整事务 SQL，一键原子迁移数据，确保行数零丢失、下游查询零错位。",
                action=s5,
            ),
        ],
    )


def film_ch07_changelog_rollback() -> Dict[str, Any]:
    shots = WIKI_MEDIA / "screenshots"

    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "standard", 600)
        _switch_std_tab(page, cur, "2. 落标绑定与贯标", 800)
        vis = _active_win(page)
        cl_tab = vis.locator("button", has_text="变更日志").first
        if cl_tab.count() > 0:
            cur.click(cl_tab, 850)

    def s1(page: Any, cur: CursorHelper, _d: float) -> None:
        cur.screenshot_webp(str(shots / "ch07_changelog_effective.webp"))
        vis = _active_win(page)
        # 切换「完整流水」再切回「有效变更」
        audit_b = vis.locator("button", has_text="完整流水").first
        if audit_b.count() > 0:
            cur.click(audit_b, 850)
            cur.screenshot_webp(str(shots / "ch07_changelog_audit.webp"))
        eff_b = vis.locator("button", has_text="有效变更").first
        if eff_b.count() > 0:
            cur.click(eff_b, 650)

    def s2(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 创建手工 Checkpoint 还原点
        cp_b = vis.locator("button", has_text="还原点").first
        if cp_b.count() > 0:
            cur.click(cp_b, 650)
            name_in = page.locator("#global-modal input[type='text'], #global-modal input").first
            if name_in.count() > 0:
                name_in.fill("启明信贷贯标验收基线 v1")
            cur.screenshot_webp(str(shots / "ch07_checkpoint_modal.webp"))
            ok_b = page.locator("#global-modal button.mac-btn-primary").first
            if ok_b.count() > 0:
                cur.click(ok_b, 750)
            else:
                page.keyboard.press("Escape")

    def s3(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 点击唯一蓝色主按钮展示 5-Sheet 美观可编辑 Excel 导出（或更多导出选项）
        more_b = vis.locator("button", has_text="导出选项").first
        if more_b.count() == 0:
            more_b = vis.locator("button", has_text="更多导出").first
        if more_b.count() > 0:
            cur.click(more_b, 650)
            cur.screenshot_webp(str(shots / "ch07_excel_export_options.webp"))
            page.wait_for_timeout(800)
            cur.close_modal_if_open(350)
        else:
            exp_b = vis.locator("button.mac-btn-primary", has_text="导出").first
            if exp_b.count() > 0:
                cur.move_to(exp_b, steps=16)
            cur.screenshot_webp(str(shots / "ch07_excel_export_options.webp"))

    def s4(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 点开第一条变更的回滚弹窗预览 Apple HIG 分步回滚核对清单（不真回滚，保留现场给 Step 4 代码调整用！）
        rb_b = vis.locator("tbody button", has_text="回滚").first
        if rb_b.count() > 0:
            cur.click(rb_b, 800)
            cur.screenshot_webp(str(shots / "ch07_rollback_preview.webp"))
            page.wait_for_timeout(1200)
            cur.close_modal_if_open(350)

    return _record_chapter(
        chapter_id="ch07-changelog-rollback",
        chapter_badge="第 07 章 · 贯标审计与回滚",
        chapter_title="变更风险分级、5-Sheet 审计 Excel 与 Checkpoint 回滚",
        chapter_subtitle="有效变更净折叠 × 完整流水双视角 · 三行含注释 Diff · 5-Sheet 协作 Excel · LIFO 安全回滚",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "dual_views",
                "有效变更与完整流水双视角",
                "所有线上贯标动作均自动落盘至团队共享工作区变更日志。全宽 Apple 风格工作台默认呈现折叠后的有效净变更，每行三段式展示字段名、类型与中文注释差异，并可随时切至完整流水审计。",
                action=s1,
            ),
            SceneSpec(
                "checkpoint",
                "Checkpoint 还原点安全打点",
                "每轮大批量变更前后，都可打下命名 Checkpoint 还原点。所有变更日志与还原点均支持随工作区合并同事进度及 Git 同步，团队协作链路清晰可溯。",
                action=s2,
            ),
            SceneSpec(
                "five_sheet_excel",
                "一键导出 5-Sheet 美观可编辑 Excel",
                "右上角主操作一键导出五页签动态公式审计工作簿：首页变更总览自带按表超链接，有效变更清单零合并单元格并预留人工复核下拉列，编辑后还可无损回导复放。",
                action=s3,
            ),
            SceneSpec(
                "rollback_flow",
                "传递闭包冲突校验与一键回滚预览",
                "点击任意记录或还原点发起回滚，系统自动按传递闭包分析依赖顺序、预览逆向 DDL 或备份表切回方案，执行后生成 Apple Pay 风格清晰回执单，彻底兜底生产变更风险。",
                action=s4,
            ),
        ],
    )


def film_ch08_cross_compare() -> Dict[str, Any]:
    shots = WIKI_MEDIA / "screenshots"

    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "standard", 600)
        _switch_std_tab(page, cur, "3. 跨环境比对", 950)

    def s1(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 通过左上角 .cross-pair-picker 选择 dwd_cust_base_info 展示 UNIFIED / SPLIT_DIFF / SPLIT_PARTIAL + 位长不足
        picker = vis.locator(".cross-pair-picker button").first
        if picker.count() > 0:
            cur.click(picker, 550)
            s_in = vis.locator(".cross-pair-popover input:visible").first
            if s_in.count() > 0:
                s_in.fill("dwd_cust_base_info")
                page.wait_for_timeout(450)
            item = vis.locator(".cross-pair-option:visible", has_text="dwd_cust_base_info").first
            if item.count() > 0:
                cur.click(item, 900)
            else:
                page.keyboard.press("Escape")
        cur.screenshot_webp(str(shots / "ch08_cross_five_columns.webp"))

    def s2(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 切换至 dwd_loan_receipt 展示「精度不足 4→2」与「转: 浮点→定点」兼容诊断胶囊，并点选状态筛选胶囊
        picker = vis.locator(".cross-pair-picker button").first
        if picker.count() > 0:
            cur.click(picker, 500)
            s_in = vis.locator(".cross-pair-popover input:visible").first
            if s_in.count() > 0:
                s_in.fill("dwd_loan_receipt")
                page.wait_for_timeout(450)
            item = vis.locator(".cross-pair-option:visible", has_text="dwd_loan_receipt").first
            if item.count() > 0:
                cur.click(item, 900)
            else:
                page.keyboard.press("Escape")
        compat_pill = vis.locator("button", has_text="位长/精度不足").first
        if compat_pill.count() > 0:
            cur.click(compat_pill, 650)
            cur.screenshot_webp(str(shots / "ch08_cross_compat_alerts.webp"))
            all_pill = vis.locator("button", has_text="全部").first
            if all_pill.count() > 0:
                cur.click(all_pill, 450)
        else:
            cur.screenshot_webp(str(shots / "ch08_cross_compat_alerts.webp"))

    def s3(page: Any, cur: CursorHelper, _d: float) -> None:
        # 热切换至「启明银行 · 全行150表信创中台工作区」展示百表压测级秒切与搜索！
        cur.click(page.locator("#btn-menubar-workspace"), 700)
        vis = _active_win(page)
        sw_btn = vis.locator("xpath=//div[.//text()[contains(., '150表')]]/following-sibling::div//button[contains(., '切换')]").first
        if sw_btn.count() == 0:
            sw_btn = vis.locator("button.mac-btn-primary", has_text="切换").last
        if sw_btn.count() > 0:
            cur.click(sw_btn, 1300)
        _open_dock(page, cur, "standard", 700)
        _switch_std_tab(page, cur, "3. 跨环境比对", 1100)
        vis2 = _active_win(page)
        picker2 = vis2.locator(".cross-pair-picker button").first
        if picker2.count() > 0:
            cur.click(picker2, 650)
            cur.screenshot_webp(str(shots / "ch08_cross_150tables_picker.webp"))
            page.wait_for_timeout(750)
            page.keyboard.press("Escape")

    def s4(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        exp_b = vis.locator("button", has_text="导出报告").first
        if exp_b.count() > 0:
            cur.click(exp_b, 700)
            cur.screenshot_webp(str(shots / "ch08_cross_export_report.webp"))
            page.wait_for_timeout(900)
            cur.close_modal_if_open(350)
        # 切回「启明银行 · 活库实战演练工作区」供后续章节继续使用！
        cur.click(page.locator("#btn-menubar-workspace"), 650)
        vis_ws = _active_win(page)
        live_sw = vis_ws.locator("xpath=//div[.//text()[contains(., '活库')]]/following-sibling::div//button[contains(., '切换')]").first
        if live_sw.count() > 0:
            cur.click(live_sw, 950)

    return _record_chapter(
        chapter_id="ch08-cross-compare",
        chapter_badge="第 08 章 · 数据标准 Step 3",
        chapter_title="星环 vs 华为 DWS 五虚拟列跨环境比对",
        chapter_subtitle="五虚拟列防重叠工作台 · 异标双胶囊与位长精度包络告警 · 150 表百表大中台热切换",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "five_columns",
                "五虚拟列防重叠图形化看板",
                "跨环境比对采用 macOS 五虚拟列防重叠布局，将星环与华为 DWS 两侧字段拉入同一画布。统一单卡代表同标一致，异标双胶囊瞬间暴露证件号码错绑统一社会信用代码的隐蔽隐患。",
                action=s1,
            ),
            SceneSpec(
                "compat_alerts",
                "位长不足、精度不足与类型转换诊断",
                "切换至借据明细表，目标字段胶囊自动标注位长不足、小数精度缩窄以及浮点转定点等跨库风险，点击顶部分段胶囊即可一键聚焦高危字段，彻底杜绝迁库截断。",
                action=s2,
            ),
            SceneSpec(
                "hot_switch_150",
                "一键热切换 150 表信创中台压测工作区",
                "点击顶栏工作区胶囊，热切换至包含一百五十六张星环表与一百六十二张 DWS 表、近六千个字段的百表级信创中台工作区，左上角映射选择器依旧支持表名与字段名毫秒秒搜。",
                action=s3,
            ),
            SceneSpec(
                "cross_report",
                "24 列库级离线交互报告导出",
                "支持按 Schema 筛选一键导出二十四列单页 Excel 与离线交互网页报告，既含全量已映射表对诊断，也贴心列出同名推荐未配对清单，断网发给开发团队即可逐项整改。",
                action=s4,
            ),
        ],
    )


def film_ch09_code_adjust() -> Dict[str, Any]:
    shots = WIKI_MEDIA / "screenshots"

    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "standard", 600)
        _switch_std_tab(page, cur, "4. 贯标后代码调整", 850)

    def s1(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 上传 batch_loan_etl.sql（使用刚才 Ch06 真实改表生成的变更台账！）
        file_in = vis.locator('input[type="file"][accept*="sql"], input[type="file"]').nth(1)
        if file_in.count() == 0:
            file_in = vis.locator('input[type="file"]').last
        file_in.set_input_files(str(DEMO_FILES / "batch_loan_etl.sql"))
        page.wait_for_timeout(650)
        run_b = vis.locator("button", has_text="开始分析与改写").first
        cur.click(run_b, 1400)
        cur.screenshot_webp(str(shots / "ch09_sql_rewrite_diff.webp"))

    def s2(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 滚动展示 Diff 逐条勾选与类型转换补丁
        diff_area = vis.locator(".diff-container, .sql-diff-view, pre").first
        if diff_area.count() > 0:
            cur.move_to(diff_area, steps=16)
            page.mouse.wheel(0, 260)
            page.wait_for_timeout(650)
        # 查看「生效变更映射」弹窗展示上游变更台账自动消费
        map_b = vis.locator("button", has_text="查看生效变更映射").first
        if map_b.count() > 0:
            cur.click(map_b, 650)
            cur.screenshot_webp(str(shots / "ch09_sql_mappings_modal.webp"))
            page.wait_for_timeout(700)
            cur.close_modal_if_open(350)

    def s3(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 切至「XML 映射/脚本改写」双子工作台！
        xml_tab = vis.locator("button", has_text="XML 映射/脚本改写").first
        cur.click(xml_tab, 750)
        xml_in = vis.locator('input[type="file"][accept*="xml"]').first
        if xml_in.count() == 0:
            xml_in = vis.locator('input[type="file"]').last
        xml_in.set_input_files([str(DEMO_FILES / "jbo_loan_contract.xml"), str(DEMO_FILES / "LoanContractMapper.xml")])
        page.wait_for_timeout(700)
        run_b = vis.locator("button", has_text="开始分析与改写").first
        cur.click(run_b, 1500)
        cur.screenshot_webp(str(shots / "ch09_xml_jbo_diff.webp"))

    def s4(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 切换到第二个 XML 标签页 LoanContractMapper（.sql-rewrite-file-tab 是 div 而非 button）
        mybatis_tab = vis.locator(".sql-rewrite-file-tab", has_text="LoanContractMapper").first
        if mybatis_tab.count() > 0:
            cur.click(mybatis_tab, 750)
            cur.screenshot_webp(str(shots / "ch09_xml_mybatis_diff.webp"))
        # 切回 JBO 并展示「结构体检与风险预警」面板
        jbo_tab = vis.locator(".sql-rewrite-file-tab", has_text="jbo_loan").first
        if jbo_tab.count() > 0:
            cur.click(jbo_tab, 450)
        health_tab = vis.locator("button", has_text="结构体检").first
        if health_tab.count() > 0:
            cur.click(health_tab, 650)
            cur.screenshot_webp(str(shots / "ch09_xml_health_audit.webp"))

    return _record_chapter(
        chapter_id="ch09-code-adjust",
        chapter_badge="第 09 章 · 数据标准 Step 4",
        chapter_title="贯标后 SQL 与 XML 代码自动调整",
        chapter_subtitle="消费真实变更台账 · ANSI 标准类型转换改写 · JBO/MyBatis Exact-Span 零损改写 · Myers Diff",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "sql_rewrite",
                "SQL 脚本确定性改名与 ANSI 类型转换",
                "库表贯标完成后，第四步自动承接共享工作区变更台账。上传启明银行信贷日终 ETL 脚本，零 Token 确定性引擎精准改写全部 CTE、联表条件与字面量日期强转。",
                action=s1,
            ),
            SceneSpec(
                "sql_diff_audit",
                "Myers Diff 逐条勾选与变更底座溯源",
                "每一处代码改写都在交互式 Diff 面板清晰标绿标红，支持人工逐条勾选采纳。点开生效变更映射，可随时核对上游表字段的改名与类型变更净清单。",
                action=s2,
            ),
            SceneSpec(
                "xml_jbo",
                "Amarsoft JBO XML 零损 Exact-Span 改写",
                "一键切换至 XML 映射改写子工作台，同时导入 JBO 实体与 MyBatis 配置文件。Exact-Span 引擎百分百保留原始换行、缩进与注释，连 JBO 内嵌 SQL 与主键属性一并精准同步。",
                action=s3,
            ),
            SceneSpec(
                "xml_mybatis_health",
                "MyBatis 桥接改写与八类结构体检",
                "切到 MyBatis Mapper，ResultMap 字段与动态 SQL 片段协同更新；配合八类结构体检与良构实时校验，最终可一键打包导出全套审计包交付投产。",
                action=s4,
            ),
        ],
    )


def main() -> None:
    results = [
        film_ch05_std_dict(),
        film_ch06_std_migrate(),
        film_ch07_changelog_rollback(),
        film_ch08_cross_compare(),
        film_ch09_code_adjust(),
    ]
    out_manifest = MANIFESTS_DIR / "manifest_part2.json"
    out_manifest.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[Part 2 全部完成] 清单已写入: {out_manifest}", flush=True)


if __name__ == "__main__":
    main()
