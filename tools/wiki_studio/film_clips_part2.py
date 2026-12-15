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
    btn = vis.locator(".win-titlebar-center button", has_text=label).first
    btn.wait_for(state="visible", timeout=8000)
    cur.click(btn, pause_ms=wait_ms)
    # 防止首次挂载标准字典回调 refreshHeader() 在点击瞬间重绘顶栏导致切换落空
    if vis.locator(".win-titlebar-center button.is-active", has_text=label).count() == 0:
        btn = vis.locator(".win-titlebar-center button", has_text=label).first
        btn.click(timeout=5000)
        page.wait_for_timeout(wait_ms)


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
            StepClipSpec("ch05_step01_search", "按关键词检索 164 条标准字典", step1_search, post_hold=1.4),
            StepClipSpec("ch05_step02_edit_modal", "切换多方言物理格式并编辑条目", step2_edit_formats, post_hold=1.6),
            StepClipSpec("ch05_step03_import_wizard", "通过两步向导批量导入 Excel 字典", step3_import, post_hold=1.6),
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
            StepClipSpec("ch06_step01_compliance", "查看目标表字段落标差异与状态", step1_compliance, post_hold=1.6),
            StepClipSpec("ch06_step02_adaptation", "配置库级动态适配并实时试算", step2_adaptation, post_hold=1.6),
            StepClipSpec("ch06_step03_queue_verify", "在执行队列运行实时核验与风险分级", step3_queue, post_hold=1.6),
            StepClipSpec("ch06_step04_live_alter", "批量执行贷款合同表在线落标改造", step4_live_alter, post_hold=1.6),
            StepClipSpec("ch06_step05_table_rebuild", "改名冲突识别与保序重建执行", step5_rebuild, post_hold=1.6),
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
            StepClipSpec("ch07_step01_dual_view", "切换有效变更与完整流水双视图", step1_dual_view, post_hold=1.5),
            StepClipSpec("ch07_step02_checkpoint", "创建命名还原点留存验收基线", step2_checkpoint, post_hold=1.5),
            StepClipSpec("ch07_step03_export_excel", "导出 5 页签可编辑审计 Excel", step3_export_excel, post_hold=1.6),
            StepClipSpec("ch07_step04_rollback_preview", "预览逆向 SQL 清单并确认回滚", step4_rollback_preview, post_hold=1.6),
        ],
    )


def record_ch08_cross_compare_clips() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "comparator", 850)

    def step1_banner_inbox(page: Any, cur: CursorHelper) -> None:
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
                cur.click(auto_btn, 950)
            cur.close_modal_if_open(300)

    def step2_diff_smart_match(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        add_btn = vis.locator("button", has_text="添加表对").first
        if add_btn.count() > 0:
            cur.click(add_btn, 1000)
            cur.move_xy(740, 440, steps=14)
            cur.close_modal_if_open(300)
        pair_item = vis.locator(".mac-sidebar .cmp-pair-item", has_text="dwd_loan_receipt").first
        if pair_item.count() == 0:
            pair_item = vis.locator(".mac-sidebar .cmp-pair-item").first
        if pair_item.count() > 0:
            cur.click(pair_item, 850)
        std_chk = vis.locator(".cmp-col-toggle-lbl", has_text="数据标准").first
        if std_chk.count() > 0:
            cur.click(std_chk, 550)
            cur.click(std_chk, 350)
        cur.move_xy(760, 460, steps=16)

    def step3_lineage(page: Any, cur: CursorHelper) -> None:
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

    def step4_reconcile(page: Any, cur: CursorHelper) -> None:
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

    def step5_history(page: Any, cur: CursorHelper) -> None:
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
            StepClipSpec("ch08_step01_link_banner_inbox", "库对横幅条切换与历史未归属表对自动归组", step1_banner_inbox, post_hold=1.6),
            StepClipSpec("ch08_step02_diff_smart_match", "混合相似度匹配与全左对齐 Diff 结构诊断", step2_diff_smart_match, post_hold=1.6),
            StepClipSpec("ch08_step03_ai_lineage", "四级模板与存储过程 AI 血缘解析追问", step3_lineage, post_hold=1.6),
            StepClipSpec("ch08_step04_reconcile_run", "配置白名单执行只读全量核对并生成回执", step4_reconcile, post_hold=1.8),
            StepClipSpec("ch08_step05_history_wallet", "查看差异明细并复查历史核对回执", step5_history, post_hold=1.6),
        ],
    )


def record_ch09_code_adjust_clips() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "standard", 900)
        _switch_std_tab(page, cur, "3. 贯标后代码调整", 900)
        vis = _active_win(page)
        vis.locator('input[type="file"][accept*="sql"]').first.wait_for(state="attached", timeout=10000)

    def step1_sql_rewrite(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        file_in = vis.locator('input[type="file"][accept*="sql"]').first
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
            StepClipSpec("ch09_step01_sql_rewrite", "上传 SQL 脚本同步新列名与类型转换", step1_sql_rewrite, post_hold=1.6),
            StepClipSpec("ch09_step02_sql_diff", "逐行审查 Diff 差异与生效变更映射", step2_sql_diff, post_hold=1.6),
            StepClipSpec("ch09_step03_xml_jbo", "批量导入 JBO/MyBatis XML 精准改写", step3_xml_jbo, post_hold=1.6),
            StepClipSpec("ch09_step04_xml_mybatis", "多文件核对差异与 XML 结构体检", step4_xml_mybatis, post_hold=1.6),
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
