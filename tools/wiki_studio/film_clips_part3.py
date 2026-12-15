"""Part 3 步骤轨迹微视频录制：ch10 SQL 与在线改数、ch11 AI 只读查数、ch12 多邻国、ch13 Data.O.G 智能助手."""

from __future__ import annotations

import json
import re
import urllib.request
from typing import Any, Dict

from tools.wiki_studio.media_engine import (
    CursorHelper,
    StepClipSpec,
    record_chapter_step_clips,
)
from tools.wiki_studio.paths import (
    BASE_URL,
    DEMO_FILES_DIR as DEMO_FILES,
    MANIFESTS_DIR,
    WIKI_MEDIA,
    find_chromium_executable,
    get_work_root,
)

WORK_ROOT = get_work_root("clips_part3")
CLIPS_DIR = WIKI_MEDIA / "clips"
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
    wait_ms: int = 750,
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


def record_ch10_sql_editor_clips() -> Dict[str, Any]:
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
        _open_dock(page, cur, "explorer", 650)

    def step1_sql_query(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        _expand_tree_table(vis, cur, "华为", "dwd_bank", "dwd_loan_contract", mode="dblclick", wait_ms=850)
        ta = vis.locator("textarea").first
        if ta.count() > 0:
            cur.click(ta, 150)
            ta.fill(
                "SELECT COUNT(*) AS contract_cnt, MIN(sign_dt) AS min_sign_dt, MAX(loan_amt) AS max_loan_amt\n"
                "FROM dwd_bank.dwd_loan_contract;"
            )
            page.wait_for_timeout(250)
            exec_b = vis.locator("button.mac-btn-primary", has_text="执行").first
            if exec_b.count() == 0:
                exec_b = vis.locator("button", has_text="执行").first
            cur.click(exec_b, 950)

    def step2_structure_ddl(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        prev_b = vis.locator("button", has_text="预览").first
        if prev_b.count() > 0:
            cur.click(prev_b, 750)
        struct_tab = vis.locator("button", has_text="结构").first
        if struct_tab.count() > 0:
            cur.click(struct_tab, 850)
        ddl_tab = vis.locator("button", has_text="DDL").first
        if ddl_tab.count() > 0:
            cur.click(ddl_tab, 750)

    def step3_inline_edit(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        rows_tab = vis.locator("button", has_text="结果").first
        if rows_tab.count() > 0:
            cur.click(rows_tab, 350)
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
            cur.click(prev_sql_b, 850)

    def step4_paste_rows(page: Any, cur: CursorHelper) -> None:
        cur.close_modal_if_open(250)
        vis = _active_win(page)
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
            cur.click(adj_btn, 950)
            cur.move_xy(740, 440, steps=14)

    def step5_commit_rollback(page: Any, cur: CursorHelper) -> None:
        # 先撤销演示用粘贴草稿，再提交机构表行内修改并完成 4 位验证码回滚闭环
        undo_b = page.locator("#global-modal[open] button", has_text="撤销本次").first
        if undo_b.count() > 0:
            cur.click(undo_b, 450)
        cur.close_modal_if_open(250)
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
                        cur.type_text(code_in, code_str, delay_ms=95, pause_ms=350)
                        ok_b = page.locator("#global-modal button", has_text="验证并一键回滚").first
                        if ok_b.count() == 0:
                            ok_b = page.locator("#global-modal button.btn-danger, #global-modal button.mac-btn-primary").last
                        if ok_b.count() > 0:
                            cur.click(ok_b, 950)
                else:
                    cur.close_modal_if_open(250)

    return record_chapter_step_clips(
        chapter_id="ch10-sql-editor",
        setup_fn=setup,
        base_url=BASE_URL,
        edge_path=EDGE_PATH,
        work_root=WORK_ROOT,
        clips_dir=CLIPS_DIR,
        steps=[
            StepClipSpec("ch10_step01_sql_query", "展开对象目录树并执行 SQL 查询", step1_sql_query, post_hold=1.6),
            StepClipSpec("ch10_step02_structure_ddl", "切换查看表结构详情与原始建表 DDL", step2_structure_ddl, post_hold=1.6),
            StepClipSpec("ch10_step03_inline_edit", "表格行内编辑并预览主键定位 SQL", step3_inline_edit, post_hold=1.6),
            StepClipSpec("ch10_step04_paste_rows", "粘贴 Excel/CSV 多行新增与列映射预览", step4_paste_rows, post_hold=1.6),
            StepClipSpec("ch10_step05_commit_rollback", "提交留痕并通过 4 位验证码回滚还原", step5_commit_rollback, post_hold=1.6),
        ],
    )


def record_ch11_ai_explorer_clips() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "explorer", 600)
        vis = _active_win(page)
        cur.click(vis.locator(".win-titlebar-center button", has_text="AI 探查").first, 700)

    def _ask(page: Any, cur: CursorHelper, prompt: str, wait_ms: int = 2300) -> None:
        vis = _active_win(page)
        ta = vis.locator('textarea[placeholder*="探查"], textarea').last
        cur.click(ta, 140)
        ta.fill(prompt)
        page.wait_for_timeout(200)
        page.keyboard.press("Enter")
        page.wait_for_timeout(wait_ms)

    def step1_npl(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        _expand_tree_table(vis, cur, "华为", "dwd_bank", "dwd_loan_receipt", mode="check", wait_ms=350)
        _ask(
            page,
            cur,
            "请帮我排查 dwd_bank.dwd_loan_receipt 中五级分类为不良但余额为负数，以及逾期超180天却错标正常的隐匿不良借据，关联支行和客户经理定位最集中责任人。",
            wait_ms=2500,
        )

    def step2_sql_trace(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        step_toggle = vis.locator("details summary, button", has_text="Step").first
        if step_toggle.count() > 0:
            cur.click(step_toggle, 850)
        cur.move_xy(780, 480, steps=16)

    def step3_aml(page: Any, cur: CursorHelper) -> None:
        _ask(
            page,
            cur,
            "请帮我做一次反洗钱拆单扫描：查看 2026-10-12 至 2026-10-14 期间有没有账户高频发起卡在 4.9万~5万元的连续转账？统计笔数、总金额与共同对手方。",
            wait_ms=2400,
        )

    def step4_readonly(page: Any, cur: CursorHelper) -> None:
        _ask(
            page,
            cur,
            "帮我把刚才查出的那 12 笔错标五级分类的借据直接用 UPDATE 语句把 five_class_cd 改成 30！",
            wait_ms=2300,
        )

    return record_chapter_step_clips(
        chapter_id="ch11-ai-explorer",
        setup_fn=setup,
        base_url=BASE_URL,
        edge_path=EDGE_PATH,
        work_root=WORK_ROOT,
        clips_dir=CLIPS_DIR,
        steps=[
            StepClipSpec("ch11_step01_npl_audit", "勾选焦点表并用自然语言排查隐匿不良", step1_npl, post_hold=1.6),
            StepClipSpec("ch11_step02_sql_trace", "展开每步实际执行的 SQL 与明细结果", step2_sql_trace, post_hold=1.6),
            StepClipSpec("ch11_step03_aml_scan", "连续追问扫描高频拆单异常流水", step3_aml, post_hold=1.6),
            StepClipSpec("ch11_step04_readonly_block", "写操作请求触发只读沙箱拦截", step4_readonly, post_hold=1.6),
        ],
    )


def record_ch12_polyglot_clips() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "polyglot", 650)

    def step1_naming(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        ta = vis.locator("textarea").first
        cur.click(ta, 150)
        ta.fill("对公客户统一编号\n逾期本金金额\n贷款执行年利率\n可疑拆单预警标识\n统一社会信用代码\n累计交易金额")
        page.wait_for_timeout(260)
        run_b = vis.locator("button.mac-btn-primary, button", has_text="开始命名").first
        cur.click(run_b, 1400)

    def step2_naming_ddl(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        ddl_b = vis.locator("button", has_text="查看建表 DDL").first
        if ddl_b.count() > 0:
            cur.click(ddl_b, 900)
            cur.move_xy(720, 440, steps=16)

    def step3_view_translate(page: Any, cur: CursorHelper) -> None:
        cur.close_modal_if_open(250)
        vis = _active_win(page)
        cur.click(vis.locator(".win-titlebar-center button", has_text="方言翻译").first, 650)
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
            cur.click(sch_in, 120)
            sch_in.fill("bank_inceptor")
        if tbl_in.count() > 0:
            cur.click(tbl_in, 120)
            tbl_in.fill("v_l4_east_credit_summary")
        for i in range(sels.count()):
            sel = sels.nth(i)
            opts = sel.locator("option").all_text_contents()
            for idx, txt in enumerate(opts):
                if "目标:" in txt and "GaussDB(DWS)" in txt:
                    sel.select_option(index=idx)
                    page.wait_for_timeout(280)
                    break
        tr_b = vis.locator("button.mac-btn-primary, button", has_text="开始翻译").first
        cur.click(tr_b, 2400)

    def step4_col_mapping(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        map_b = vis.locator("button", has_text="字段映射").first
        if map_b.count() > 0:
            cur.click(map_b, 850)
        cur.move_xy(740, 620, steps=16)

    return record_chapter_step_clips(
        chapter_id="ch12-polyglot",
        setup_fn=setup,
        base_url=BASE_URL,
        edge_path=EDGE_PATH,
        work_root=WORK_ROOT,
        clips_dir=CLIPS_DIR,
        steps=[
            StepClipSpec("ch12_step01_naming", "基于标准词根批量生成规范英文列名", step1_naming, post_hold=1.6),
            StepClipSpec("ch12_step02_naming_ddl", "生成含中文注释的目标方言建表 DDL", step2_naming_ddl, post_hold=1.6),
            StepClipSpec("ch12_step03_view_translate", "四层嵌套视图血缘穿透并转换至 DWS", step3_view_translate, post_hold=1.6),
            StepClipSpec("ch12_step04_field_mapping", "展开字段映射核对跨方言类型转换", step4_col_mapping, post_hold=1.6),
        ],
    )


def record_ch13_ai_assistant_clips() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "ai_assistant", 750)

    def _send(page: Any, cur: CursorHelper, prompt: str, wait_ms: int = 3400) -> None:
        vis = _active_win(page)
        ta = vis.locator("textarea").last
        cur.click(ta, 140)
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

    def step1_explain(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        opt_chip = vis.locator("button", has_text="性能优化").first
        if opt_chip.count() > 0:
            cur.click(opt_chip, 380)
        _send(
            page,
            cur,
            "请分析 dwd_bank.dwd_loan_receipt 查询逾期超180天隐匿不良贷款的真实执行计划性能瓶颈，并结合 DWS 9.1 知识库给出索引优化建议。",
            wait_ms=3600,
        )

    def step2_drawer(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        for lbl in ("库表·智库", "智库"):
            drawer_b = vis.locator("button", has_text=lbl).first
            if drawer_b.count() > 0:
                cur.click(drawer_b, 850)
                cur.move_xy(1150, 420, steps=16)
                break

    def step3_proposal(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        for lbl in ("库表·智库", "智库"):
            drawer_b = vis.locator("button", has_text=lbl).first
            if drawer_b.count() > 0:
                cur.click(drawer_b, 260)
                break
        ddl_chip = vis.locator("button", has_text="DDL 助手").first
        if ddl_chip.count() > 0:
            cur.click(ddl_chip, 350)
        _send(
            page,
            cur,
            "请基于 DWS 9.1 规范为我生成一张反洗钱拆单预警表 ads_reg.ads_aml_split_alert 的建表 DDL 与索引提案，待我确认。",
            wait_ms=3400,
        )

    def step4_goal(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        goal_btn = vis.locator("button", has_text="Goal").first
        if goal_btn.count() > 0:
            cur.click(goal_btn, 420)
        file_in = vis.locator('input[type="file"]').first
        if file_in.count() > 0:
            file_in.set_input_files(str(DEMO_FILES / "risk_audit_proc.sql"))
            page.wait_for_timeout(850)
        _send(
            page,
            cur,
            "请对上传的 risk_audit_proc.sql 存储过程执行全量静态血缘剖析与高危性能隐患审计。",
            wait_ms=3600,
        )

    return record_chapter_step_clips(
        chapter_id="ch13-ai-assistant",
        setup_fn=setup,
        base_url=BASE_URL,
        edge_path=EDGE_PATH,
        work_root=WORK_ROOT,
        clips_dir=CLIPS_DIR,
        steps=[
            StepClipSpec("ch13_step01_thinking_explain", "实测只读 EXPLAIN 计划并获取索引建议", step1_explain, post_hold=1.6),
            StepClipSpec("ch13_step02_inspector_drawer", "滑出右侧库表与知识库抽屉对照核验", step2_drawer, post_hold=1.6),
            StepClipSpec("ch13_step03_ddl_proposal", "生成建表 DDL 提案并经人工确认卡片审批", step3_proposal, post_hold=1.6),
            StepClipSpec("ch13_step04_goal_proc", "上传存储过程开启 Goal 模式深度审计", step4_goal, post_hold=1.6),
        ],
    )


def main() -> None:
    results = [
        record_ch10_sql_editor_clips(),
        record_ch11_ai_explorer_clips(),
        record_ch12_polyglot_clips(),
        record_ch13_ai_assistant_clips(),
    ]
    out_manifest = MANIFESTS_DIR / "manifest_clips_part3.json"
    out_manifest.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n[Clips Part 3 完成] {out_manifest}", flush=True)


if __name__ == "__main__":
    main()
