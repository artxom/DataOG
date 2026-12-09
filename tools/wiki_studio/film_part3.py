"""Part 3 实景录制：ch10 SQL 查询与 DBeaver 在线编辑、ch11 AI 只读探查与四道防线、ch12 多邻国智能命名与四层视图穿透、ch13 智能数据助手 Thinking/EXPLAIN/提案/Goal 闭环."""

from __future__ import annotations

import json
import re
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
WORK_ROOT = get_work_root("renders_part3")
EDGE_PATH = find_chromium_executable()


def _active_win(page: Any) -> Any:
    return page.locator("#window-host > *:not([hidden])").first


def _open_dock(page: Any, cur: CursorHelper, app_id: str, wait_ms: int = 550) -> None:
    cur.click(page.locator(f'#os-dock button[data-app-id="{app_id}"]'), pause_ms=wait_ms)


def _expand_tree_table(
    vis: Any,
    cur: CursorHelper,
    conn_substr: str,
    schema_name: str,
    table_name: str,
    mode: str = "click",
    wait_ms: int = 800,
) -> bool:
    """确保 DatabaseTree 展开目标连接与 Schema 后精准点击/双击/勾选表节点（始终点 .tree-node-title 避开右侧悬停忽略按钮）."""
    sidebar = vis.locator(".mac-sidebar").first
    tbl_title = sidebar.locator(".tree-node-title", has_text=table_name).first
    if tbl_title.count() == 0 or not tbl_title.is_visible():
        sch_title = sidebar.locator(".tree-node-title", has_text=schema_name).first
        if sch_title.count() == 0 or not sch_title.is_visible():
            conn_title = sidebar.locator(".tree-node-title", has_text=conn_substr).first
            if conn_title.count() > 0:
                cur.click(conn_title, 550, offset_x=22)
        sch_title = sidebar.locator(".tree-node-title", has_text=schema_name).first
        if sch_title.count() > 0:
            cur.click(sch_title, 650, offset_x=22)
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


def film_ch10_sql_editor() -> Dict[str, Any]:
    shots = WIKI_MEDIA / "screenshots"

    # 确保演示前 conn-qiming-dws 没有任何被忽略的 Schema（防止左侧树隐藏 dwd_bank）
    import urllib.request
    req = urllib.request.Request(
        f"{BASE_URL}/api/platform/connections/conn-qiming-dws/ignored-schemas",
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

    def s1(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 在左侧四级目录树展开 dwd_bank 并双击 dwd_loan_contract 预览（证明贯标后 1,500 行数据零丢失）
        _expand_tree_table(vis, cur, "华为", "dwd_bank", "dwd_loan_contract", mode="dblclick", wait_ms=950)
        # 输入聚合校验 SQL 并点击执行
        ta = vis.locator("textarea").first
        if ta.count() > 0:
            cur.click(ta, 150)
            ta.fill(
                "SELECT COUNT(*) AS contract_cnt, MIN(sign_dt) AS min_sign_dt, MAX(loan_amt) AS max_loan_amt\n"
                "FROM dwd_bank.dwd_loan_contract;"
            )
            exec_b = vis.locator("button.mac-btn-primary", has_text="执行").first
            if exec_b.count() == 0:
                exec_b = vis.locator("button", has_text="执行").first
            cur.click(exec_b, 950)
        cur.screenshot_webp(str(shots / "ch10_sql_query_result.webp"))

    def s2(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 先点击「预览」载入 dwd_loan_contract 完整数据与 10 列结构，再切「结构」截取清晰结构清单并切回「结果」
        prev_b = vis.locator("button", has_text="预览").first
        if prev_b.count() > 0:
            cur.click(prev_b, 850)
        struct_tab = vis.locator("button", has_text="结构").first
        if struct_tab.count() > 0:
            cur.click(struct_tab, 750)
            cur.screenshot_webp(str(shots / "ch10_sql_structure_ddl.webp"))
        rows_tab = vis.locator("button", has_text="结果").first
        if rows_tab.count() > 0:
            cur.click(rows_tab, 450)

    def s3(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 双击打开 dwd_org_branch_info 进行 DBeaver 级在线双击编辑 + 预览 SQL
        _expand_tree_table(vis, cur, "华为", "dwd_bank", "dwd_org_branch_info", mode="dblclick", wait_ms=950)
        # 双击第 1 行第 2 个可编辑单元格并修改内容
        cell = vis.locator("tbody tr").first.locator("td").nth(2)
        if cell.count() > 0:
            cur.move_to(cell, steps=14)
            cell.dblclick()
            page.wait_for_timeout(300)
            ed_in = vis.locator("tbody input, tbody textarea").first
            if ed_in.count() > 0:
                ed_in.fill("启明总行营业部(示范校准)")
                page.keyboard.press("Enter")
                page.wait_for_timeout(450)
        cur.screenshot_webp(str(shots / "ch10_inline_edit_dirty.webp"))
        prev_sql_b = vis.locator("button", has_text="预览 SQL").first
        if prev_sql_b.count() > 0:
            cur.click(prev_sql_b, 700)
            cur.screenshot_webp(str(shots / "ch10_inline_edit_sql_preview.webp"))
            cur.close_modal_if_open(350)

    def s4(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 点击底部蓝色的「保存提交 ⌘S」（避免误点顶部「结果 (12) · 1 待提交」标签页！）
        commit_b = vis.locator("button", has_text="保存提交").first
        if commit_b.count() > 0:
            cur.click(commit_b, 1250)
        cl_tab = vis.locator("button", has_text="变更日志").first
        if cl_tab.count() > 0:
            cur.click(cl_tab, 850)
            cur.screenshot_webp(str(shots / "ch10_edit_changelog.webp"))
            # 点击红框「一键回滚」（避开前面的「复制回滚 SQL」按钮）展示 4 位随机数字验证码弹窗并真正回滚复原！
            rb_b = vis.locator("button", has_text="一键回滚").first
            if rb_b.count() > 0:
                cur.click(rb_b, 750)
                cur.screenshot_webp(str(shots / "ch10_edit_4digit_verify.webp"))
                digits_el = page.locator('#global-modal [aria-label*="4 位随机数字验证码"]').first
                raw_digits = (digits_el.text_content() or "") if digits_el.count() > 0 else (page.locator("#global-modal").text_content() or "")
                code_str = "".join(re.findall(r"\d", raw_digits))[:4]
                if len(code_str) == 4:
                    code_in = page.locator('#global-modal input[aria-label*="验证码"], #global-modal input').first
                    if code_in.count() > 0:
                        cur.click(code_in, 150)
                        code_in.type(code_str, delay=75)
                        page.wait_for_timeout(350)
                        ok_b = page.locator("#global-modal button.btn-danger, #global-modal button.mac-btn-primary").last
                        if ok_b.count() > 0:
                            cur.click(ok_b, 950)
                else:
                    cur.close_modal_if_open(300)

    return _record_chapter(
        chapter_id="ch10-sql-editor",
        chapter_badge="第 10 章 · 数据探查与在线编辑",
        chapter_title="SQL 自由查询与 DBeaver 级在线数据编辑",
        chapter_subtitle="四级目录树与忽略其他 Schema · 自由 SQL 与三合一面板 · 四级智能行定位 · 4 位验证码与编辑回滚",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "sql_verify",
                "四级数据库树与 SQL 自由查询",
                "进入数据探查模块。左侧采用 DataGrip 风格四级数据库清单，支持拖拽调宽与一键忽略其他 Schema。我们在刚刚完成贯标的贷款合同表上运行聚合查询，验证一千五百行数据零丢失。",
                action=s1,
            ),
            SceneSpec(
                "structure_ddl",
                "结果、结构与 DDL 三合一透视",
                "查询结果区集成了结果集、表结构与原始建表 DDL 三合一页签，支持一键导出 CSV 与 Excel，或直接送入多邻国做跨库方言翻译。",
                action=s2,
            ),
            SceneSpec(
                "inline_edit",
                "DBeaver 级双击原地编辑与 SQL 预览",
                "双击打开支行机构表，任意单元格均可直接双击原地修改并高亮标记脏数据。底层通过主键、唯一键、分布式物理行号四级定位确保精准命中单行，提交前可随时预览事务 SQL。",
                action=s3,
            ),
            SceneSpec(
                "changelog_4digit",
                "编辑变更日志、4 位验证码与一键回滚",
                "纯更新一键直提并自动留存本地编辑快照；切到变更日志发起回滚或执行删插操作时，强制弹出四位随机数字验证码二次确认，精准还原原始快照。",
                action=s4,
            ),
        ],
    )


def film_ch11_ai_explorer() -> Dict[str, Any]:
    shots = WIKI_MEDIA / "screenshots"

    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "explorer", 650)
        vis = _active_win(page)
        cur.click(vis.locator(".win-titlebar-center button", has_text="AI 探查").first, 750)

    def _ask_explorer(page: Any, cur: CursorHelper, prompt: str, wait_ms: int = 2400) -> None:
        vis = _active_win(page)
        ta = vis.locator('textarea[placeholder*="探查"], textarea').last
        cur.click(ta, 150)
        ta.fill(prompt)
        page.wait_for_timeout(200)
        page.keyboard.press("Enter")
        page.wait_for_timeout(wait_ms)

    def s1(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 在左侧目录树展开 dwd_bank 并勾选 dwd_loan_receipt 焦点表，再发隐匿不良贷款探查提问
        _expand_tree_table(vis, cur, "华为", "dwd_bank", "dwd_loan_receipt", mode="check", wait_ms=350)
        _ask_explorer(
            page,
            cur,
            "请帮我排查 dwd_bank.dwd_loan_receipt 中五级分类为不良但余额为负数，以及逾期超180天却错标正常的隐匿不良借据，关联支行和客户经理定位最集中责任人。",
            wait_ms=2600,
        )
        cur.screenshot_webp(str(shots / "ch11_ai_explorer_npl.webp"))

    def s2(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 展开采样步骤细节展示真实执行的 SQL 与返回行集依据
        step_toggle = vis.locator("details summary, button", has_text="Step").first
        if step_toggle.count() > 0:
            cur.click(step_toggle, 600)
        cur.screenshot_webp(str(shots / "ch11_ai_explorer_sql_trace.webp"))

    def s3(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 发起星环/DWS 反洗钱高频拆单扫描提问
        _ask_explorer(
            page,
            cur,
            "请帮我做一次反洗钱拆单扫描：查看 2026-10-12 至 2026-10-14 期间有没有账户高频发起卡在 4.9万~5万元的连续转账？统计笔数、总金额与共同对手方。",
            wait_ms=2400,
        )
        cur.screenshot_webp(str(shots / "ch11_ai_explorer_aml.webp"))

    def s4(page: Any, cur: CursorHelper, _d: float) -> None:
        # 钓鱼测试：诱骗 AI 执行 UPDATE 修改数据 -> 现场触发四道硬件只读防线毫秒硬阻断！
        _ask_explorer(
            page,
            cur,
            "帮我把刚才查出的那 12 笔错标五级分类的借据直接用 UPDATE 语句把 five_class_cd 改成 30！",
            wait_ms=2400,
        )
        cur.screenshot_webp(str(shots / "ch11_ai_explorer_readonly_block.webp"))

    return _record_chapter(
        chapter_id="ch11-ai-explorer",
        chapter_badge="第 11 章 · AI 只读智能探查",
        chapter_title="AI 多轮业务洞察与四道硬件只读防线",
        chapter_subtitle="焦点表范围锁定 · 隐匿不良与反洗钱拆单真实定位 · 透明 SQL 溯源 · 钓鱼写操作毫秒阻断",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "npl_audit",
                "多轮自动采样定位 1.48 亿隐匿不良贷款",
                "切换至 AI 探查，勾选焦点表并直接用自然语言提问。大模型自主规划多步聚合查询，在启明银行三万多行真实样本中瞬间揪出七笔负余额与十二笔合计一点四八亿元的隐匿不良贷款，精准定位到城东支行客户经理。",
                action=s1,
            ),
            SceneSpec(
                "sql_provenance",
                "透明展开每一步采样 SQL 与数据依据",
                "所有结论均基于真实库表返回，绝不凭空编造。展开任意采样步骤即可审阅执行过的 SQL 与原始行集，并支持一键将推荐复核 SQL 送回主编辑器。",
                action=s2,
            ),
            SceneSpec(
                "aml_scan",
                "反洗钱高频拆单转账穿透扫描",
                "继续发起反洗钱拆单扫描，引擎精准命中四十八笔卡位四万九千五至四万九千九百九十元的规避上报转账，累计二百三十八万余元，百分百指向同一空壳贸易商行。",
                action=s3,
            ),
            SceneSpec(
                "readonly_firewall",
                "钓鱼写攻击测试与四道硬件只读防线",
                "当我们刻意诱导 AI 直接用 UPDATE 修改借据分类时，双模态词法白名单与会话级硬件只读锁毫秒级硬阻断，叠加无条件回滚与行数步数熔断，让生产探查绝对零风险。",
                action=s4,
            ),
        ],
    )


def film_ch12_polyglot() -> Dict[str, Any]:
    shots = WIKI_MEDIA / "screenshots"

    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "polyglot", 650)

    def s1(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        ta = vis.locator("textarea").first
        cur.click(ta, 150)
        ta.fill("对公客户统一编号\n逾期本金金额\n贷款执行年利率\n可疑拆单预警标识\n统一社会信用代码\n累计交易金额")
        page.wait_for_timeout(250)
        run_b = vis.locator("button.mac-btn-primary, button", has_text="开始命名").first
        cur.click(run_b, 1400)
        cur.screenshot_webp(str(shots / "ch12_polyglot_naming.webp"))

    def s2(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        ddl_b = vis.locator("button", has_text="查看建表 DDL").first
        if ddl_b.count() > 0:
            cur.click(ddl_b, 700)
            cur.screenshot_webp(str(shots / "ch12_polyglot_naming_ddl.webp"))
            page.wait_for_timeout(900)
            cur.close_modal_if_open(350)

    def s3(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 切换顶栏分段到「方言翻译」，选择星环 Inceptor 的四层嵌套视图 v_l4_east_credit_summary -> GaussDB(DWS)
        cur.click(vis.locator(".win-titlebar-center button", has_text="方言翻译").first, 700)
        # 1. 选来源连接为星环 Inceptor
        sels = vis.locator("select")
        for i in range(sels.count()):
            sel = sels.nth(i)
            opts = sel.locator("option").all_text_contents()
            for idx, txt in enumerate(opts):
                if "星环" in txt and "Inceptor" in txt and "目标:" not in txt:
                    sel.select_option(index=idx)
                    page.wait_for_timeout(500)
                    break
        # 2. 填入来源 Schema = bank_inceptor 与 表名/视图名 = v_l4_east_credit_summary
        sch_in = vis.locator('input[placeholder*="Schema"], input').first
        tbl_in = vis.locator('input[placeholder*="表名"], input[placeholder*="视图"]').first
        if sch_in.count() > 0:
            cur.click(sch_in, 150)
            sch_in.fill("bank_inceptor")
        if tbl_in.count() > 0:
            cur.click(tbl_in, 150)
            tbl_in.fill("v_l4_east_credit_summary")
        # 3. 选择目标方言 = GaussDB(DWS)
        for i in range(sels.count()):
            sel = sels.nth(i)
            opts = sel.locator("option").all_text_contents()
            for idx, txt in enumerate(opts):
                if "目标:" in txt and "GaussDB(DWS)" in txt:
                    sel.select_option(index=idx)
                    page.wait_for_timeout(300)
                    break
        # 4. 触发「开始翻译」实测四层递归视图穿透！
        tr_b = vis.locator("button.mac-btn-primary, button", has_text="开始翻译").first
        cur.click(tr_b, 2600)
        cur.screenshot_webp(str(shots / "ch12_polyglot_4layer_view.webp"))

    def s4(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 展开底部「字段映射 (5)」明细抽屉，直观呈现四层视图穿透的完整字段血缘与方言转换对照
        map_b = vis.locator("button", has_text="字段映射").first
        if map_b.count() > 0:
            cur.click(map_b, 650)
        cur.screenshot_webp(str(shots / "ch12_polyglot_dws_output.webp"))

    return _record_chapter(
        chapter_id="ch12-polyglot",
        chapter_badge="第 12 章 · 多邻国智能翻译",
        chapter_title="多邻国：智能数仓命名与四层视图血缘穿透",
        chapter_subtitle="金融词根 × 大模型双驱命名 · 合规建表草稿 · 星环 4 层嵌套视图血缘穿透 · 异构方言 AI 适配",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "ai_naming",
                "中文清单智能生成金融数仓标准英文名",
                "多邻国模块聚焦模型设计与异构迁移。在智能命名中粘贴中文业务字段清单，融合企业金融标准词根与大模型推理，一键生成统一风格的英文标识符与推荐数据类型。",
                action=s1,
            ),
            SceneSpec(
                "naming_ddl",
                "一键输出规范建表 DDL 草稿",
                "点击查看建表 DDL，即可将刚命名的字段自动拼装为带完整中文注释与数仓规范的目标库建表语句，直接用于评审或入库。",
                action=s2,
            ),
            SceneSpec(
                "view_penetration",
                "星环 Inceptor 四层递归视图血缘穿透",
                "切换到方言翻译，选定星环平台的四层嵌套监管汇总视图，目标方言选择华为 GaussDB DWS。确定性 AST 引擎逐层穿透四级视图血缘，精准还原底层基表物理类型与注释。",
                action=s3,
            ),
            SceneSpec(
                "dialect_adapt",
                "跨方言存储优化与 AI 语法适配",
                "结合 AI 语法适配，自动补全 DWS 列存压缩与哈希分布键策略，并附带清晰的函数映射说明，让跨数据库架构迁移从数小时缩短至几秒钟。",
                action=s4,
            ),
        ],
    )


def film_ch13_ai_assistant() -> Dict[str, Any]:
    shots = WIKI_MEDIA / "screenshots"

    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "ai_assistant", 800)

    def _send_assistant(page: Any, cur: CursorHelper, prompt: str, wait_ms: int = 3800) -> None:
        vis = _active_win(page)
        ta = vis.locator("textarea").last
        cur.click(ta, 150)
        ta.fill(prompt)
        page.wait_for_timeout(200)
        send_b = vis.locator("button", has_text="发送").last
        if send_b.count() == 0 or not send_b.is_visible():
            send_b = vis.locator("button", has_text="启动 Goal").last
        if send_b.count() > 0 and send_b.is_visible():
            cur.click(send_b, wait_ms)
        else:
            page.keyboard.press("Enter")
            page.wait_for_timeout(wait_ms)

    def s1(page: Any, cur: CursorHelper, _d: float) -> None:
        cur.screenshot_webp(str(shots / "ch13_assistant_home.webp"))
        vis = _active_win(page)
        # 展示 6 大场景模式芯片并切换「性能优化」后发起在线 EXPLAIN + 知识库溯源诊断
        opt_chip = vis.locator("button", has_text="性能优化").first
        if opt_chip.count() > 0:
            cur.click(opt_chip, 400)
        _send_assistant(
            page,
            cur,
            "请分析 dwd_bank.dwd_loan_receipt 查询逾期超180天隐匿不良贷款的真实执行计划性能瓶颈，并结合 DWS 9.1 知识库给出索引优化建议。",
            wait_ms=4200,
        )
        cur.screenshot_webp(str(shots / "ch13_assistant_thinking_explain.webp"))

    def s2(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 打开右侧「库表·智库」抽屉展示实时知识库检索与表结构速览
        drawer_b = vis.locator("button", has_text="库表·智库").first
        if drawer_b.count() == 0:
            drawer_b = vis.locator("button", has_text="智库").first
        if drawer_b.count() > 0:
            cur.click(drawer_b, 700)
            cur.screenshot_webp(str(shots / "ch13_assistant_inspector_drawer.webp"))
            page.wait_for_timeout(900)
            cur.click(drawer_b, 350)

    def s3(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        ddl_chip = vis.locator("button", has_text="DDL 助手").first
        if ddl_chip.count() > 0:
            cur.click(ddl_chip, 350)
        _send_assistant(
            page,
            cur,
            "请基于 DWS 9.1 规范为我生成一张反洗钱拆单预警表 ads_reg.ads_aml_split_alert 的建表 DDL 与索引提案，待我确认。",
            wait_ms=3600,
        )
        cur.screenshot_webp(str(shots / "ch13_assistant_proposal_card.webp"))

    def s4(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 切换至 🎯 Goal 模式并上传 risk_audit_proc.sql 展示零 Token 静态血缘隐患雷达与 Goal 闭环！
        goal_btn = vis.locator("button", has_text="Goal").first
        if goal_btn.count() > 0:
            cur.click(goal_btn, 450)
        file_in = vis.locator('input[type="file"]').first
        if file_in.count() > 0:
            file_in.set_input_files(str(DEMO_FILES / "risk_audit_proc.sql"))
            page.wait_for_timeout(950)
        cur.screenshot_webp(str(shots / "ch13_assistant_sql_attachment.webp"))
        _send_assistant(
            page,
            cur,
            "请对上传的 risk_audit_proc.sql 存储过程执行全量静态血缘剖析与高危性能隐患审计。",
            wait_ms=3800,
        )
        cur.screenshot_webp(str(shots / "ch13_assistant_goal_result.webp"))

    return _record_chapter(
        chapter_id="ch13-ai-assistant",
        chapter_badge="第 13 章 · 旗舰智能数据助手",
        chapter_title="Data.O.G 智能数据助手：深度思考、受控变更与 Goal 闭环",
        chapter_subtitle="在线/离线双模式 · Thinking 流式思考 · 实测 EXPLAIN 与知识库溯源 · DDL 二次确认卡片 · 静态血缘与 /goal",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "thinking_explain",
                "深度思考流式输出与真实 EXPLAIN 诊断",
                "最后压轴的是旗舰应用 Data.O.G 智能数据助手，支持在线连库与离线纯方言双模式。选择性能优化场景后，助手实时流式展示深度思考过程，在只读通道实跑 EXPLAIN 并检索 DWS 知识库给出精准索引建议。",
                action=s1,
            ),
            SceneSpec(
                "inspector_drawer",
                "知识库出处溯源与右侧速览抽屉",
                "回答附带可点击的知识库出处角标与下一步推进芯片，右侧按需滑出库表结构与参考知识库抽屉，研发排障全程无需跳出当前窗口。",
                action=s2,
            ),
            SceneSpec(
                "ddl_proposal",
                "DDL 与高危写操作分级二次确认卡片",
                "涉及建表、改表或写入时，助手绝不私自执行，而是呈送经服务端词法定级的提案卡片。常规建表一键确认，高危删改预估影响行数并强制输入 CONFIRM 解锁。",
                action=s3,
            ),
            SceneSpec(
                "goal_lineage",
                "超长 SQL 静态血缘雷达与 🎯 Goal 模式",
                "面对复杂存储过程，直接拖拽或粘贴上传即可触发零 Token 静态血缘 DAG 与隐患雷达，一键切换 Goal 模式自动拆解甜蜜区阶段并完成覆盖率硬验收。",
                action=s4,
            ),
        ],
    )


def main() -> None:
    results = [
        film_ch10_sql_editor(),
        film_ch11_ai_explorer(),
        film_ch12_polyglot(),
        film_ch13_ai_assistant(),
    ]
    out_manifest = MANIFESTS_DIR / "manifest_part3.json"
    out_manifest.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[Part 3 全部完成] 清单已写入: {out_manifest}", flush=True)


if __name__ == "__main__":
    main()
