"""Part 4 步骤轨迹微视频录制：ch14 便利工具箱、ch15 数据迁移、ch16 渤海银行行内平台对接."""

from __future__ import annotations

import json
from typing import Any, Dict

from tools.wiki_studio.film_clips_part3 import _active_win, _expand_tree_table, _open_dock
from tools.wiki_studio.film_videos_plugins import (
    _DemoLockHolder,
    _switch_tk_tab,
    cleanup_data_migrator_target_tables,
    prepare_data_migrator_target_tables,
    reset_plugin_demo_tables,
)
from tools.wiki_studio.media_engine import (
    CursorHelper,
    StepClipSpec,
    record_chapter_step_clips,
)
from tools.wiki_studio.paths import (
    BASE_URL,
    MANIFESTS_DIR,
    WIKI_MEDIA,
    find_chromium_executable,
    get_work_root,
)

WORK_ROOT = get_work_root("clips_part4")
CLIPS_DIR = WIKI_MEDIA / "clips"
EDGE_PATH = find_chromium_executable()


def record_ch14_plugin_toolkit_clips() -> Dict[str, Any]:
    reset_plugin_demo_tables()
    lock_holder = _DemoLockHolder("dwd_bank.dwd_org_branch_info", hold_sec=35.0)

    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "toolkit", 850)

    def step1_copy_date(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        _expand_tree_table(vis, cur, "华为", "dws_bank", "dws_overdue_five_class_d", mode="check", wait_ms=450)
        date_col_in = vis.locator("#tkDateColInput").first
        if date_col_in.count() > 0:
            cur.type_text(date_col_in, "stat_dt", delay_ms=55, pause_ms=220)
        date_inputs = vis.locator('input[type="date"]')
        if date_inputs.count() >= 3:
            date_inputs.nth(0).fill("2026-10-15")
            date_inputs.nth(0).dispatch_event("change")
            date_inputs.nth(1).fill("2026-10-16")
            date_inputs.nth(1).dispatch_event("change")
            date_inputs.nth(2).fill("2026-10-18")
            date_inputs.nth(2).dispatch_event("change")
            page.wait_for_timeout(300)
        plan_btn = vis.locator("#tkGoPreflightBtn").first
        if plan_btn.count() > 0 and plan_btn.is_enabled():
            cur.click(plan_btn, 1000)
            exec_btn = vis.locator("button.tk-cta-primary", has_text="开始复制").first
            if exec_btn.count() > 0 and exec_btn.is_enabled():
                cur.click(exec_btn, 550)
                confirm_b = page.locator("#global-modal[open] button", has_text="开始复制").first
                if confirm_b.count() > 0:
                    cur.click(confirm_b, 2400)

    def step2_kill_lock(page: Any, cur: CursorHelper) -> None:
        lock_holder.start()
        vis = _active_win(page)
        _switch_tk_tab(page, cur, "表锁清场", 700)
        tbl_in = vis.locator("#tkKillTableInput").first
        if tbl_in.count() > 0:
            cur.type_text(tbl_in, "dwd_bank.dwd_org_branch_info", delay_ms=35, pause_ms=220)
        single_btn = vis.locator("button", has_text="单次查杀").first
        if single_btn.count() > 0:
            cur.click(single_btn, 300)
        scan_btn = vis.locator("#tkKillScanBtn").first
        if scan_btn.count() > 0 and scan_btn.is_enabled():
            cur.click(scan_btn, 1100)
            exec_btn = vis.locator("#tkKillExecuteBtn").first
            if exec_btn.count() > 0 and exec_btn.is_enabled():
                cur.click(exec_btn, 600)
                confirm_b = page.locator("#global-modal[open] button.btn-danger, #global-modal[open] button.mac-btn-primary").last
                if confirm_b.count() > 0:
                    cur.click(confirm_b, 1700)
        lock_holder.stop()

    def step3_ddl_sync(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        _switch_tk_tab(page, cur, "结构同步", 700)
        strat_btn = vis.locator("button", has_text="策略").first
        if strat_btn.count() > 0:
            cur.click(strat_btn, 480)
            sch_ov = page.locator('#global-modal[open] input[placeholder*="留空保持源 Schema"]').first
            if sch_ov.count() > 0:
                cur.type_text(sch_ov, "tmp_ddl_sync", delay_ms=40, pause_ms=200)
            ok_b = page.locator("#global-modal[open] button.mac-btn-primary").first
            if ok_b.count() > 0:
                cur.click(ok_b, 380)
        clear_b = vis.locator("button.tk-quick-btn", has_text="清空").first
        if clear_b.count() > 0:
            cur.click(clear_b, 220)
        tgt_sel = vis.locator('select[aria-label="选择目标数据源"]').first
        if tgt_sel.count() > 0:
            opts = tgt_sel.locator("option").all_text_contents()
            for idx, txt in enumerate(opts):
                if "华为" in txt or "DWS" in txt:
                    tgt_sel.select_option(index=idx)
                    page.wait_for_timeout(280)
                    break
        pat_in = vis.locator("#tkDdlPatternInput").first
        if pat_in.count() > 0:
            cur.type_text(pat_in, "dwd_bank.dwd_org_branch_info", delay_ms=35, pause_ms=220)
        plan_b = vis.locator("#tkDdlPlanBtn").first
        if plan_b.count() > 0 and plan_b.is_enabled():
            cur.click(plan_b, 1000)
            sync_b = vis.locator("button.tk-cta-primary", has_text="开始同步").first
            if sync_b.count() > 0 and sync_b.is_enabled():
                cur.click(sync_b, 550)
                confirm_b = page.locator("#global-modal[open] button.btn-danger, #global-modal[open] button.mac-btn-primary").last
                if confirm_b.count() > 0:
                    cur.click(confirm_b, 1900)

    def step4_audit_ledger(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        _switch_tk_tab(page, cur, "执行回执", 800)
        sql_btn = vis.locator("button", has_text="SQL 存证").first
        if sql_btn.count() > 0:
            cur.click(sql_btn, 850)

    try:
        return record_chapter_step_clips(
            chapter_id="ch14-plugin-toolkit",
            setup_fn=setup,
            base_url=BASE_URL,
            edge_path=EDGE_PATH,
            work_root=WORK_ROOT,
            clips_dir=CLIPS_DIR,
            steps=[
                StepClipSpec("ch14_step01_copy_date", "批量日期数据复制：预检、环形进度与回执", step1_copy_date, post_hold=1.6),
                StepClipSpec("ch14_step02_kill_lock", "表锁清场：扫描持锁会话并安全终止", step2_kill_lock, post_hold=1.6),
                StepClipSpec("ch14_step03_ddl_sync", "表结构同步：跨库建表、快照与备份清理", step3_ddl_sync, post_hold=1.6),
                StepClipSpec("ch14_step04_audit_ledger", "审计回执账本与 SQL 存证复核", step4_audit_ledger, post_hold=1.6),
            ],
        )
    finally:
        lock_holder.stop()


def record_ch15_plugin_data_migrator_clips() -> Dict[str, Any]:
    reset_plugin_demo_tables()
    prepare_data_migrator_target_tables()

    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "data_migrator", 850)

    def step1_engine_guards(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        eng_btn = vis.locator(".dm-pill-btn", has_text="Rust").first
        if eng_btn.count() == 0:
            eng_btn = vis.locator(".dm-pill-btn", has_text="内置通道").first
        if eng_btn.count() > 0:
            cur.click(eng_btn, 700)
            probe_b = page.locator("#global-modal[open] button", has_text="握手诊断").first
            if probe_b.count() > 0 and probe_b.is_enabled():
                cur.click(probe_b, 950)
            cur.close_modal_if_open(250)
        guard_btn = vis.locator(".dm-pill-btn", has_text="环境写锁").first
        if guard_btn.count() > 0:
            cur.click(guard_btn, 650)
            rows = page.locator("#global-modal[open] .dm-row")
            for i in range(rows.count()):
                r = rows.nth(i)
                txt = r.text_content() or ""
                if "华为" in txt or "DWS" in txt:
                    sel = r.locator("select").first
                    if sel.count() > 0:
                        sel.select_option("PROD")
                        page.wait_for_timeout(350)
                elif "MySQL" in txt:
                    sel = r.locator("select").first
                    if sel.count() > 0:
                        sel.select_option("UAT")
                        page.wait_for_timeout(400)
                    lock_b = r.locator("button", has_text="已锁定").first
                    if lock_b.count() > 0:
                        cur.click(lock_b, 500)
            done_b = page.locator("#global-modal[open] button", has_text="完成").first
            if done_b.count() > 0:
                cur.click(done_b, 350)
            else:
                cur.close_modal_if_open(250)

    def step2_wizard_preflight(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        _expand_tree_table(vis, cur, "华为", "dwd_bank", "dwd_loan_contract", mode="check", wait_ms=480)
        sels = vis.locator(".dm-stage select")
        if sels.count() >= 1:
            tgt_sel = sels.last
            opts = tgt_sel.locator("option").all_text_contents()
            for idx, txt in enumerate(opts):
                if "MySQL" in txt or "MYSQL" in txt:
                    tgt_sel.select_option(index=idx)
                    page.wait_for_timeout(320)
                    break
        next_btn = vis.locator(".dm-stage button.mac-btn-primary", has_text="体检并继续").first
        if next_btn.count() > 0 and next_btn.is_enabled():
            cur.click(next_btn, 1400)
        map_btn = vis.locator(".dm-stage button", has_text="映射与切片").first
        if map_btn.count() > 0:
            cur.click(map_btn, 800)
            cur.move_xy(740, 440, steps=14)
            save_m = page.locator("#global-modal[open] button.mac-btn-primary").first
            if save_m.count() > 0:
                cur.click(save_m, 420)
            else:
                cur.close_modal_if_open(220)
        wm_btn = vis.locator(".dm-stage button", has_text="删表重建").first
        if wm_btn.count() > 0:
            cur.click(wm_btn, 380)
        save_plan_b = vis.locator(".dm-stage button", has_text="保存为方案").first
        if save_plan_b.count() > 0:
            cur.click(save_plan_b, 500)
            p_in = page.locator("#global-modal[open] input").first
            if p_in.count() > 0:
                cur.type_text(p_in, "DWS至MySQL贷款合同日终同步", delay_ms=32, pause_ms=180)
            ok_p = page.locator("#global-modal[open] button.mac-btn-primary", has_text="保存方案").first
            if ok_p.count() > 0:
                cur.click(ok_p, 600)

    def step3_live_transfer(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        run_b = vis.locator(".dm-stage button.mac-btn-primary").last
        if run_b.count() > 0 and run_b.is_enabled():
            cur.click(run_b, 650)
            conf_b = page.locator("#global-modal[open] button.btn-danger, #global-modal[open] button.mac-btn-primary").last
            if conf_b.count() > 0 and conf_b.is_visible():
                cur.click(conf_b, 650)
            try:
                page.wait_for_selector("button:has-text('一键轧差核对')", timeout=25000)
            except Exception:
                pass
            page.wait_for_timeout(500)
        rec_b = vis.locator(".dm-stage button.mac-btn-primary", has_text="一键轧差核对").first
        if rec_b.count() > 0 and rec_b.is_enabled():
            cur.click(rec_b, 1400)

    def step4_plans_history(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        plans_tab = vis.locator(".dm-seg-btn", has_text="方案集").first
        if plans_tab.count() > 0:
            cur.click(plans_tab, 700)
            cli_b = vis.locator("button", has_text="导出 CLI").first
            if cli_b.count() > 0:
                cur.click(cli_b, 900)
                cur.close_modal_if_open(280)
        hist_tab = vis.locator(".dm-seg-btn", has_text="历史回执").first
        if hist_tab.count() > 0:
            cur.click(hist_tab, 800)

    try:
        return record_chapter_step_clips(
            chapter_id="ch15-plugin-data-migrator",
            setup_fn=setup,
            base_url=BASE_URL,
            edge_path=EDGE_PATH,
            work_root=WORK_ROOT,
            clips_dir=CLIPS_DIR,
            steps=[
                StepClipSpec("ch15_step01_engine_guards", "Rust Sidecar 握手诊断与环境分级写锁", step1_engine_guards, post_hold=1.6),
                StepClipSpec("ch15_step02_wizard_preflight", "选定源表、体检预检、脱敏映射与方案保存", step2_wizard_preflight, post_hold=1.6),
                StepClipSpec("ch15_step03_live_transfer", "实时环形进度、完成回执与跨库轧差核对", step3_live_transfer, post_hold=1.7),
                StepClipSpec("ch15_step04_plans_history", "方案集轻定时、CLI 清单导出与历史回执", step4_plans_history, post_hold=1.6),
            ],
        )
    finally:
        cleanup_data_migrator_target_tables()


def record_ch16_plugin_cbhb_clips() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "cbhb", 900)

    def step1_catalog_gov(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        chks = vis.locator(".cbhb-table-wrap tbody input[type='checkbox']")
        for i in range(min(chks.count(), 2)):
            cur.click(chks.nth(i), 260)
        batch_b = vis.locator("button", has_text="批量调整治理属性").first
        if batch_b.count() > 0:
            cur.click(batch_b, 850)
            cur.move_xy(720, 440, steps=14)

    def step2_ai_infer(page: Any, cur: CursorHelper) -> None:
        cur.close_modal_if_open(250)
        vis = _active_win(page)
        ai_b = vis.locator(".cbhb-cmd-actions button", has_text="AI 批量推断").first
        if ai_b.count() > 0:
            cur.click(ai_b, 650)
            run_b = page.locator("#global-modal[open] button.mac-btn-primary", has_text="开始生成预览").first
            if run_b.count() > 0 and run_b.is_enabled():
                cur.click(run_b, 1500)
                adopt_b = page.locator("#global-modal[open] button.mac-btn-primary", has_text="采纳").first
                if adopt_b.count() > 0 and adopt_b.is_enabled():
                    cur.click(adopt_b, 900)

    def step3_cols_rels(page: Any, cur: CursorHelper) -> None:
        cur.close_modal_if_open(250)
        vis = _active_win(page)
        col_tab = vis.locator(".cbhb-header-seg-btn", has_text="字段与主业务主键").first
        if col_tab.count() > 0:
            cur.click(col_tab, 700)
        rel_tab = vis.locator(".cbhb-header-seg-btn", has_text="外键关系").first
        if rel_tab.count() > 0:
            cur.click(rel_tab, 650)
        set_tab = vis.locator(".cbhb-header-seg-btn", has_text="词表与导出设置").first
        if set_tab.count() > 0:
            cur.click(set_tab, 750)

    def step4_export_ddm(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        cat_tab = vis.locator(".cbhb-header-seg-btn", has_text="表目录与治理").first
        if cat_tab.count() > 0:
            cur.click(cat_tab, 500)
        ddm_b = vis.locator(".cbhb-cmd-actions button", has_text="上传现有 DDM").first
        if ddm_b.count() > 0:
            cur.click(ddm_b, 700)
            cur.close_modal_if_open(260)
        exp_b = vis.locator(".cbhb-cmd-actions button.mac-btn-primary", has_text="导出").first
        if exp_b.count() > 0:
            cur.click(exp_b, 1000)

    return record_chapter_step_clips(
        chapter_id="ch16-plugin-cbhb",
        setup_fn=setup,
        base_url=BASE_URL,
        edge_path=EDGE_PATH,
        work_root=WORK_ROOT,
        clips_dir=CLIPS_DIR,
        steps=[
            StepClipSpec("ch16_step01_catalog_gov", "Schema 融合落标成果与批量治理配置", step1_catalog_gov, post_hold=1.6),
            StepClipSpec("ch16_step02_ai_infer", "AI 批量推断治理属性与前后对比采纳", step2_ai_infer, post_hold=1.6),
            StepClipSpec("ch16_step03_columns_relations", "字段逻辑/业务主键校准与外键词表维护", step3_cols_rels, post_hold=1.6),
            StepClipSpec("ch16_step04_export_ddm", "历史 DDM 回导与 PG/DWS 双模板合规导出", step4_export_ddm, post_hold=1.6),
        ],
    )


def main() -> None:
    results = [
        record_ch14_plugin_toolkit_clips(),
        record_ch15_plugin_data_migrator_clips(),
        record_ch16_plugin_cbhb_clips(),
    ]
    out_manifest = MANIFESTS_DIR / "manifest_clips_part4.json"
    out_manifest.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n[Clips Part 4 完成] {out_manifest}", flush=True)


if __name__ == "__main__":
    main()
