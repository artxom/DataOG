"""Part 2 步骤轨迹微视频录制：ch05 标准字典、ch06 落标与贯标、ch07 变更与回滚、ch08 独立数据比对、ch09 SQL/XML 改写."""

from __future__ import annotations

import json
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

WORK_ROOT = get_work_root("clips_part2")
CLIPS_DIR = WIKI_MEDIA / "clips"
EDGE_PATH = find_chromium_executable()


def _active_win(page: Any) -> Any:
    return page.locator("#window-host > *:not([hidden])").first


def _open_dock(page: Any, cur: CursorHelper, app_id: str, wait_ms: int = 550) -> None:
    cur.click(page.locator(f'#os-dock button[data-app-id="{app_id}"]'), pause_ms=wait_ms)


def _switch_std_tab(page: Any, cur: CursorHelper, label: str, wait_ms: int = 650) -> None:
    vis = _active_win(page)
    cur.click(vis.locator(".win-titlebar-center button", has_text=label).first, pause_ms=wait_ms)


def record_ch05_std_dict_clips() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "standard", 600)
        _switch_std_tab(page, cur, "1. 标准字典", 650)

    def step1_search(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        inp = vis.locator('input[type="search"], input[placeholder*="搜索"], input[placeholder*="检索"]').first
        if inp.count() > 0:
            cur.type_text(inp, "贷款", delay_ms=110, pause_ms=900)
            inp.fill("")
            page.wait_for_timeout(350)

    def step2_edit_formats(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        sels = vis.locator("select")
        for i in range(sels.count()):
            sel = sels.nth(i)
            opts = sel.locator("option").all_text_contents()
            if any("DWS" in o or "Argo" in o or "MySQL" in o for o in opts):
                cur.move_to(sel, steps=14)
                sel.select_option(index=min(2, len(opts) - 1))
                page.wait_for_timeout(550)
                sel.select_option(index=0)
                break
        edit_b = vis.locator("button", has_text="编辑").first
        if edit_b.count() > 0:
            cur.click(edit_b, 800)

    def step3_import(page: Any, cur: CursorHelper) -> None:
        cur.close_modal_if_open(250)
        vis = _active_win(page)
        imp_b = vis.locator("button", has_text="导入标准字典").first
        if imp_b.count() > 0:
            cur.click(imp_b, 850)

    return record_chapter_step_clips(
        chapter_id="ch05-std-dict",
        setup_fn=setup,
        base_url=BASE_URL,
        edge_path=EDGE_PATH,
        work_root=WORK_ROOT,
        clips_dir=CLIPS_DIR,
        steps=[
            StepClipSpec("ch05_step01_search", "按关键字秒搜国发银行 164 条标准", step1_search, post_hold=1.4),
            StepClipSpec("ch05_step02_edit_modal", "切换不同数据库格式并打开详情编辑", step2_edit_formats, post_hold=1.6),
            StepClipSpec("ch05_step03_import_wizard", "打开两步模板向导批量导入 Excel 字典", step3_import, post_hold=1.6),
        ],
    )


def record_ch06_std_migrate_clips() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "standard", 600)
        _switch_std_tab(page, cur, "2. 落标绑定与贯标", 850)

    def step1_compliance(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        sidebar = vis.locator(".mac-sidebar").first
        sch_title = sidebar.locator(".tree-node-title", has_text="dwd_bank").first
        if sch_title.count() > 0:
            cur.click(sch_title, 500, offset_x=22)
        cust_node = sidebar.locator(".tree-node-title", has_text="dwd_cust_base_info").first
        if cust_node.count() > 0:
            cur.click(cust_node, 900, offset_x=22)
        cur.move_xy(760, 420, steps=16)

    def step2_adaptation(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        drawer_btn = vis.locator("button", has_text="对标设置").first
        if drawer_btn.count() > 0:
            cur.click(drawer_btn, 550)
            for lbl in ("配置", "动态适配", "适配"):
                adapt_btn = vis.locator("button", has_text=lbl).first
                if adapt_btn.count() > 0:
                    cur.click(adapt_btn, 750)
                    nv_preset = page.locator("#global-modal button", has_text="NVARCHAR2").first
                    if nv_preset.count() > 0:
                        cur.click(nv_preset, 700)
                    break

    def step3_queue(page: Any, cur: CursorHelper) -> None:
        cur.close_modal_if_open(250)
        vis = _active_win(page)
        drawer_btn = vis.locator("button", has_text="对标设置").first
        if drawer_btn.count() > 0:
            cur.click(drawer_btn, 250)
        q_tab = vis.locator("button", has_text="贯标改造执行队列").first
        if q_tab.count() > 0:
            cur.click(q_tab, 700)
        verify_b = vis.locator("button", has_text="实时核验").first
        if verify_b.count() > 0:
            cur.click(verify_b, 1300)

    def step4_live_alter(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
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
            cur.click(exec_btn, 850)
            confirm_b = page.locator("#global-modal[open] button.mac-btn-primary, #global-modal[open] button", has_text="确认").first
            if confirm_b.count() > 0:
                cur.click(confirm_b, 2400)
                cur.close_modal_if_open(250)

    def step5_rebuild(page: Any, cur: CursorHelper) -> None:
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
                        cur.click(rb_prev, 850)
                    exec_rb = page.locator("#global-modal[open] button", has_text="执行保序重建").first
                    if exec_rb.count() > 0:
                        cur.click(exec_rb, 2400)
                    cur.close_modal_if_open(250)
                break

    return record_chapter_step_clips(
        chapter_id="ch06-std-migrate",
        setup_fn=setup,
        base_url=BASE_URL,
        edge_path=EDGE_PATH,
        work_root=WORK_ROOT,
        clips_dir=CLIPS_DIR,
        steps=[
            StepClipSpec("ch06_step01_compliance", "点选左侧表查看字段差异与达标状态", step1_compliance, post_hold=1.6),
            StepClipSpec("ch06_step02_adaptation", "打开对标设置并实时试算字符扩容适配", step2_adaptation, post_hold=1.6),
            StepClipSpec("ch06_step03_queue_verify", "切到执行队列并实时核验所有待改项", step3_queue, post_hold=1.6),
            StepClipSpec("ch06_step04_live_alter", "勾选合同表待改项并安全执行在线改表", step4_live_alter, post_hold=1.6),
            StepClipSpec("ch06_step05_table_rebuild", "遇到字段互换冲突时一键保序重建表", step5_rebuild, post_hold=1.6),
        ],
    )


def record_ch07_changelog_rollback_clips() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "standard", 600)
        _switch_std_tab(page, cur, "2. 落标绑定与贯标", 800)
        vis = _active_win(page)
        cl_tab = vis.locator("button", has_text="变更日志").first
        if cl_tab.count() > 0:
            cur.click(cl_tab, 800)

    def step1_dual_view(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        audit_b = vis.locator("button", has_text="完整流水").first
        if audit_b.count() > 0:
            cur.click(audit_b, 850)
        eff_b = vis.locator("button", has_text="有效变更").first
        if eff_b.count() > 0:
            cur.click(eff_b, 700)

    def step2_checkpoint(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        cp_b = vis.locator("button", has_text="还原点").first
        if cp_b.count() > 0:
            cur.click(cp_b, 600)
            name_in = page.locator("#global-modal input[type='text'], #global-modal input").first
            if name_in.count() > 0:
                cur.type_text(name_in, "国发信贷贯标验收基线 v1", delay_ms=45, pause_ms=400)
            ok_b = page.locator("#global-modal button.mac-btn-primary").first
            if ok_b.count() > 0:
                cur.click(ok_b, 800)

    def step3_export_excel(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        for lbl in ("导出选项", "更多导出"):
            more_b = vis.locator("button", has_text=lbl).first
            if more_b.count() > 0:
                cur.click(more_b, 850)
                return
        exp_b = vis.locator("button.mac-btn-primary", has_text="导出").first
        if exp_b.count() > 0:
            cur.move_to(exp_b, steps=16)

    def step4_rollback_preview(page: Any, cur: CursorHelper) -> None:
        cur.close_modal_if_open(250)
        vis = _active_win(page)
        rb_b = vis.locator("tbody button", has_text="回滚").first
        if rb_b.count() > 0:
            cur.click(rb_b, 950)
            cur.move_xy(720, 480, steps=16)

    return record_chapter_step_clips(
        chapter_id="ch07-changelog-rollback",
        setup_fn=setup,
        base_url=BASE_URL,
        edge_path=EDGE_PATH,
        work_root=WORK_ROOT,
        clips_dir=CLIPS_DIR,
        steps=[
            StepClipSpec("ch07_step01_dual_view", "在有效净变更与完整流水之间自由切换", step1_dual_view, post_hold=1.5),
            StepClipSpec("ch07_step02_checkpoint", "随时打一个命名的还原点方便回退", step2_checkpoint, post_hold=1.5),
            StepClipSpec("ch07_step03_export_excel", "打开导出选项生成多页签审计 Excel", step3_export_excel, post_hold=1.6),
            StepClipSpec("ch07_step04_rollback_preview", "点击回滚预览逆向 SQL 核对清单", step4_rollback_preview, post_hold=1.6),
        ],
    )


def record_ch08_cross_compare_clips() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "comparator", 850)

    def step1_mapping(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        pair_item = vis.locator(".mac-sidebar .cmp-pair-item", has_text="dwd_loan_receipt").first
        if pair_item.count() == 0:
            pair_item = vis.locator(".mac-sidebar .cmp-pair-item").first
        if pair_item.count() > 0:
            cur.click(pair_item, 850)
        cur.move_xy(780, 380, steps=16)
        cur.move_xy(780, 520, steps=16)

    def step2_lineage(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        lin_tab = vis.locator(".win-titlebar-center .seg-btn", has_text="血缘解析").first
        cur.click(lin_tab, 550)
        ai_sub = vis.locator(".seg-btn", has_text="存储过程 AI 血缘解析").first
        if ai_sub.count() > 0:
            cur.click(ai_sub, 450)
        file_in = vis.locator('input[type="file"]').first
        if file_in.count() > 0:
            file_in.set_input_files(str(DEMO_FILES / "risk_audit_proc.sql"))
            page.wait_for_timeout(450)
        run_btn = vis.locator("button.mac-btn-primary", has_text="开始血缘解析").first
        if run_btn.count() > 0:
            cur.click(run_btn, 1200)
            try:
                page.wait_for_selector(".cmp-req-card", timeout=8000)
            except Exception:
                pass
            page.wait_for_timeout(450)

    def step3_reconcile(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        cust_pair = vis.locator(".mac-sidebar .cmp-pair-item", has_text="dwd_cust_base_info").first
        if cust_pair.count() > 0:
            cur.click(cust_pair, 600)
        rec_tab = vis.locator(".win-titlebar-center .seg-btn", has_text="数据核对").first
        cur.click(rec_tab, 650)
        start_btn = vis.locator(".cmp-card button.mac-btn-primary", has_text="开始核对").first
        if start_btn.count() > 0:
            cur.click(start_btn, 600)
            try:
                page.wait_for_selector(".cmp-receipt-hero", timeout=15000)
            except Exception:
                pass
            page.wait_for_timeout(450)

    def step4_history(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        diff_btn = vis.locator("button", has_text="差异明细").first
        if diff_btn.count() > 0:
            cur.click(diff_btn, 950)
            page.keyboard.press("Escape")
            page.wait_for_timeout(350)
        hist_tab = vis.locator(".win-titlebar-center .seg-btn", has_text="历史回执").first
        if hist_tab.count() > 0:
            cur.click(hist_tab, 750)
            first_row = vis.locator(".cmp-history-item, .cmp-wallet-row").first
            if first_row.count() > 0:
                cur.click(first_row, 650)

    return record_chapter_step_clips(
        chapter_id="ch08-cross-compare",
        setup_fn=setup,
        base_url=BASE_URL,
        edge_path=EDGE_PATH,
        work_root=WORK_ROOT,
        clips_dir=CLIPS_DIR,
        steps=[
            StepClipSpec("ch08_step01_structure_diag", "选中表对直接诊断字段长度与精度风险", step1_mapping, post_hold=1.6),
            StepClipSpec("ch08_step02_ai_lineage", "上传存储过程让 AI 自动梳理血缘并追问上游", step2_lineage, post_hold=1.6),
            StepClipSpec("ch08_step03_reconcile_run", "发起星环与华为 DWS 全量核对并生成回执单", step3_reconcile, post_hold=1.8),
            StepClipSpec("ch08_step04_history_wallet", "查看差异明细并浏览账单式历史核对记录", step4_history, post_hold=1.6),
        ],
    )


def record_ch09_code_adjust_clips() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "standard", 600)
        _switch_std_tab(page, cur, "3. 贯标后代码调整", 800)

    def step1_sql_rewrite(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        file_in = vis.locator('input[type="file"][accept*="sql"], input[type="file"]').nth(1)
        if file_in.count() == 0:
            file_in = vis.locator('input[type="file"]').last
        file_in.set_input_files(str(DEMO_FILES / "batch_loan_etl.sql"))
        page.wait_for_timeout(550)
        run_b = vis.locator("button", has_text="开始分析与改写").first
        cur.click(run_b, 1300)

    def step2_sql_diff(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        diff_area = vis.locator(".diff-container, .sql-diff-view, pre").first
        if diff_area.count() > 0:
            cur.move_to(diff_area, steps=16)
            page.mouse.wheel(0, 260)
            page.wait_for_timeout(600)
        map_b = vis.locator("button", has_text="查看生效变更映射").first
        if map_b.count() > 0:
            cur.click(map_b, 850)

    def step3_xml_jbo(page: Any, cur: CursorHelper) -> None:
        cur.close_modal_if_open(250)
        vis = _active_win(page)
        xml_tab = vis.locator("button", has_text="XML 映射/脚本改写").first
        cur.click(xml_tab, 650)
        xml_in = vis.locator('input[type="file"][accept*="xml"]').first
        if xml_in.count() == 0:
            xml_in = vis.locator('input[type="file"]').last
        xml_in.set_input_files([str(DEMO_FILES / "jbo_loan_contract.xml"), str(DEMO_FILES / "LoanContractMapper.xml")])
        page.wait_for_timeout(650)
        run_b = vis.locator("button", has_text="开始分析与改写").first
        cur.click(run_b, 1400)

    def step4_xml_mybatis(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        mybatis_tab = vis.locator(".sql-rewrite-file-tab", has_text="LoanContractMapper").first
        if mybatis_tab.count() > 0:
            cur.click(mybatis_tab, 850)
        health_tab = vis.locator("button", has_text="结构体检").first
        if health_tab.count() > 0:
            cur.click(health_tab, 750)

    return record_chapter_step_clips(
        chapter_id="ch09-code-adjust",
        setup_fn=setup,
        base_url=BASE_URL,
        edge_path=EDGE_PATH,
        work_root=WORK_ROOT,
        clips_dir=CLIPS_DIR,
        steps=[
            StepClipSpec("ch09_step01_sql_rewrite", "上传旧 SQL 脚本自动同步新字段名与类型", step1_sql_rewrite, post_hold=1.6),
            StepClipSpec("ch09_step02_sql_diff", "逐条核对改写前后差异与变更清单", step2_sql_diff, post_hold=1.6),
            StepClipSpec("ch09_step03_xml_jbo", "批量导入 JBO/MyBatis XML 自动同步改写", step3_xml_jbo, post_hold=1.6),
            StepClipSpec("ch09_step04_xml_mybatis", "切到 MyBatis 核对差异并查看结构体检", step4_xml_mybatis, post_hold=1.6),
        ],
    )


def main() -> None:
    results = [
        record_ch05_std_dict_clips(),
        record_ch06_std_migrate_clips(),
        record_ch07_changelog_rollback_clips(),
        record_ch08_cross_compare_clips(),
        record_ch09_code_adjust_clips(),
    ]
    out_manifest = MANIFESTS_DIR / "manifest_clips_part2.json"
    out_manifest.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n[Clips Part 2 完成] {out_manifest}", flush=True)


if __name__ == "__main__":
    main()
