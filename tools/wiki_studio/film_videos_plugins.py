"""3 支官方扩展插件场景化串讲视频录制脚本 (film_videos_plugins.py).

遵循 .agents/skills/wiki-editorial/SKILL.md 干练务实标准，覆盖全部三款官方插件：
1. vid-plugin-toolkit       : 便利工具箱 (v1.2.0) —— 批量日期复制、表锁清场、结构同步与审计账本
2. vid-plugin-data-migrator : 数据迁移 (v1.3.0) —— Rust Sidecar、环境写锁、异构同步、归档与轧差验收
3. vid-plugin-cbhb          : 渤海银行行内平台对接 (v1.0.4) —— Schema 融合治理、AI 批量推断与双模板导出
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, List

import psycopg2

from tools.wiki_studio.film_videos import (
    _active_win,
    _expand_tree_table,
    _open_dock,
    _record_walkthrough,
)
from tools.wiki_studio.media_engine import CursorHelper, SceneSpec

DWS_DSN = "host=127.0.0.1 port=15432 dbname=guofa_dws user=dws_admin password=DemoDws@2026"


def reset_plugin_demo_tables() -> None:
    """幂等重置插件演示使用的隔离目标表与日期数据，确保反复录制状态一致."""
    conn = psycopg2.connect(DWS_DSN)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("DROP SCHEMA IF EXISTS tmp_ddl_sync CASCADE;")
            cur.execute("CREATE SCHEMA tmp_ddl_sync;")
            cur.execute("DROP SCHEMA IF EXISTS tmp_wiki_mig CASCADE;")
            cur.execute("CREATE SCHEMA tmp_wiki_mig;")
            cur.execute("DROP SCHEMA IF EXISTS core_bank_ods CASCADE;")
            cur.execute("DROP TABLE IF EXISTS public.t_core_branch CASCADE;")
            cur.execute("DROP TABLE IF EXISTS public.t_core_customer CASCADE;")
            cur.execute("DROP TABLE IF EXISTS dwd_bank.t_core_branch CASCADE;")
            cur.execute("DROP TABLE IF EXISTS dwd_bank.t_core_customer CASCADE;")
            cur.execute("DELETE FROM dws_bank.dws_branch_deposit_loan_d WHERE stat_dt > DATE '2026-10-15';")
            cur.execute("DELETE FROM dws_bank.dws_overdue_five_class_d WHERE stat_dt > DATE '2026-10-15';")
    finally:
        conn.close()


def prepare_data_migrator_target_tables() -> None:
    """清理 MySQL 沙箱中的临时迁移落地表，确保 DWS -> MySQL 删表重建演示幂等."""
    cleanup_data_migrator_target_tables()


def cleanup_data_migrator_target_tables() -> None:
    """清理 MySQL 与 DWS 中的数据迁移录屏临时落地表，保持沙箱原始表清单纯净."""
    import subprocess

    try:
        subprocess.run(
            [
                "docker",
                "exec",
                "guofa-mysql",
                "mysql",
                "-ucore_reader",
                "-pDemoMysql@2026",
                "core_bank_ods",
                "-e",
                "DROP TABLE IF EXISTS dwd_loan_contract;",
            ],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass
    conn = psycopg2.connect(DWS_DSN)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("DROP TABLE IF EXISTS dwd_bank.t_core_branch CASCADE;")
            cur.execute("DROP TABLE IF EXISTS dwd_bank.t_core_customer CASCADE;")
    finally:
        conn.close()


def _switch_tk_tab(page: Any, cur: CursorHelper, label: str, wait_ms: int = 650) -> None:
    vis = _active_win(page)
    tab = vis.locator(".tk-header-seg-btn", has_text=label).first
    tab.wait_for(state="visible", timeout=8000)
    cur.click(tab, wait_ms)
    if vis.locator(".tk-header-seg-btn.is-active", has_text=label).count() == 0:
        tab = vis.locator(".tk-header-seg-btn", has_text=label).first
        tab.click(timeout=5000)
        page.wait_for_timeout(wait_ms)


class _DemoLockHolder:
    """在本地沙箱 DWS 启动一条真实短时只读锁会话，供「表锁清场」实景扫描与安全终止."""

    def __init__(self, table_fq: str = "dwd_bank.dwd_org_branch_info", hold_sec: float = 28.0) -> None:
        self.table_fq = table_fq
        self.hold_sec = hold_sec
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        def _worker() -> None:
            conn = None
            try:
                conn = psycopg2.connect(DWS_DSN)
                conn.autocommit = False
                with conn.cursor() as cur:
                    cur.execute("SET application_name = 'etl_batch_holder_demo';")
                    cur.execute(f"LOCK TABLE {self.table_fq} IN ACCESS SHARE MODE;")
                    cur.execute(f"SELECT COUNT(*) FROM {self.table_fq};")
                self._ready.set()
                deadline = time.monotonic() + self.hold_sec
                while not self._stop.is_set() and time.monotonic() < deadline:
                    time.sleep(0.2)
            except Exception:
                self._ready.set()
            finally:
                if conn is not None:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    try:
                        conn.close()
                    except Exception:
                        pass

        self._thread = threading.Thread(target=_worker, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5.0)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


# =========================================================================
# 8. 插件串讲 · 便利工具箱 (toolkit v1.2.0)
# =========================================================================
def film_vid_plugin_toolkit() -> Dict[str, Any]:
    reset_plugin_demo_tables()
    lock_holder = _DemoLockHolder("dwd_bank.dwd_org_branch_info", hold_sec=35.0)

    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "toolkit", 850)

    def s1_copy_date(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 勾选 dws_bank.dws_overdue_five_class_d（按 stat_dt 汇总且无单列主键冲突）
        _expand_tree_table(vis, cur, "华为", "dws_bank", "dws_overdue_five_class_d", mode="check", wait_ms=500)
        date_col_in = vis.locator("#tkDateColInput").first
        if date_col_in.count() > 0:
            cur.type_text(date_col_in, "stat_dt", delay_ms=55, pause_ms=250)
        date_inputs = vis.locator('input[type="date"]')
        if date_inputs.count() >= 3:
            date_inputs.nth(0).fill("2026-10-15")
            date_inputs.nth(0).dispatch_event("change")
            date_inputs.nth(1).fill("2026-10-16")
            date_inputs.nth(1).dispatch_event("change")
            date_inputs.nth(2).fill("2026-10-18")
            date_inputs.nth(2).dispatch_event("change")
            page.wait_for_timeout(350)
        plan_btn = vis.locator("#tkGoPreflightBtn").first
        if plan_btn.count() > 0 and plan_btn.is_enabled():
            cur.click(plan_btn, 1100)
            exec_btn = vis.locator("button.tk-cta-primary", has_text="开始复制").first
            if exec_btn.count() > 0 and exec_btn.is_enabled():
                cur.click(exec_btn, 600)
                confirm_b = page.locator("#global-modal[open] button", has_text="开始复制").first
                if confirm_b.count() > 0:
                    cur.click(confirm_b, 2600)
            page.wait_for_timeout(500)

    def s2_kill_lock(page: Any, cur: CursorHelper, _d: float) -> None:
        lock_holder.start()
        vis = _active_win(page)
        _switch_tk_tab(page, cur, "表锁清场", 700)
        tbl_in = vis.locator("#tkKillTableInput").first
        if tbl_in.count() > 0:
            cur.type_text(tbl_in, "dwd_bank.dwd_org_branch_info", delay_ms=35, pause_ms=250)
        single_btn = vis.locator("button", has_text="单次查杀").first
        if single_btn.count() > 0:
            cur.click(single_btn, 350)
        scan_btn = vis.locator("#tkKillScanBtn").first
        if scan_btn.count() > 0 and scan_btn.is_enabled():
            cur.click(scan_btn, 1200)
            exec_btn = vis.locator("#tkKillExecuteBtn").first
            if exec_btn.count() > 0 and exec_btn.is_enabled():
                cur.click(exec_btn, 650)
                confirm_b = page.locator("#global-modal[open] button.btn-danger, #global-modal[open] button.mac-btn-primary").last
                if confirm_b.count() > 0:
                    cur.click(confirm_b, 1800)
        lock_holder.stop()

    def s3_ddl_sync(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        _switch_tk_tab(page, cur, "结构同步", 700)
        # 配置目标 Schema 覆写为 tmp_ddl_sync，执行真实同步并展示备份表清理入口
        strat_btn = vis.locator("button", has_text="策略").first
        if strat_btn.count() > 0:
            cur.click(strat_btn, 500)
            sch_ov = page.locator('#global-modal[open] input[placeholder*="留空保持源 Schema"]').first
            if sch_ov.count() > 0:
                cur.type_text(sch_ov, "tmp_ddl_sync", delay_ms=40, pause_ms=200)
            ok_b = page.locator("#global-modal[open] button.mac-btn-primary").first
            if ok_b.count() > 0:
                cur.click(ok_b, 400)
        # 设为同连接源→目标以便在 DWS 沙箱内同步至 tmp_ddl_sync
        clear_b = vis.locator("button.tk-quick-btn", has_text="清空").first
        if clear_b.count() > 0:
            cur.click(clear_b, 240)
        tgt_sel = vis.locator('select[aria-label="选择目标数据源"]').first
        if tgt_sel.count() > 0:
            opts = tgt_sel.locator("option").all_text_contents()
            for idx, txt in enumerate(opts):
                if "华为" in txt or "DWS" in txt:
                    tgt_sel.select_option(index=idx)
                    page.wait_for_timeout(300)
                    break
        pat_in = vis.locator("#tkDdlPatternInput").first
        if pat_in.count() > 0:
            cur.type_text(pat_in, "dwd_bank.dwd_org_branch_info", delay_ms=35, pause_ms=250)
        plan_b = vis.locator("#tkDdlPlanBtn").first
        if plan_b.count() > 0 and plan_b.is_enabled():
            cur.click(plan_b, 1100)
            sync_b = vis.locator("button.tk-cta-primary", has_text="开始同步").first
            if sync_b.count() > 0 and sync_b.is_enabled():
                cur.click(sync_b, 600)
                confirm_b = page.locator("#global-modal[open] button.btn-danger, #global-modal[open] button.mac-btn-primary").last
                if confirm_b.count() > 0:
                    cur.click(confirm_b, 2000)

    def s4_audit_ledger(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        _switch_tk_tab(page, cur, "执行回执", 850)
        cur.move_xy(780, 440, steps=16)
        sql_btn = vis.locator("button", has_text="SQL 存证").first
        if sql_btn.count() > 0:
            cur.click(sql_btn, 900)
            cur.close_modal_if_open(300)

    try:
        return _record_walkthrough(
            video_id="vid-plugin-toolkit",
            badge="插件串讲 · 便利工具箱 v1.2.0",
            title="批量日期复制、表锁清场、结构同步与审计账本",
            subtitle="面向 DWS、PG 与星环的可审计数仓高频运维工具箱",
            setup_fn=setup,
            scenes=[
                SceneSpec(
                    "tk_copy_date",
                    "批量日期数据复制",
                    "便利工具箱聚焦数仓日常高频运维。批量日期复制采用四步卡片流：勾选汇总表并填写日期列 stat_dt，设定来源基准日与目标日期区间，预检自动核对分区结构与源日行数；确认执行后通过环形进度实时展示每步状态，并输出含行数校验与完整 SQL 存证的回执单。",
                    action=s1_copy_date,
                    extra_hold=0.7,
                ),
                SceneSpec(
                    "tk_kill_lock",
                    "表锁清场与会话守护",
                    "跑批或改表被阻塞时切至表锁清场。输入目标表名后选择单次查杀或持续守护模式，系统先扫描并列出全部持锁会话的客户端地址、耗时与执行语句，人工勾选确认后再安全终止目标会话，避免误杀无关业务连接。",
                    action=s2_kill_lock,
                    extra_hold=0.7,
                ),
                SceneSpec(
                    "tk_ddl_sync",
                    "表结构提取、跨库同步与备份清理",
                    "结构同步支持跨库直连同步、工作区 DDL 快照提取与快照恢复三种模式。策略弹窗可指定目标 Schema 覆写及已有表备份回插规则，预检逐表展示待执行的建表、索引与注释语句，同步完成后还支持在回执或工具栏一键清理历史备份表。",
                    action=s3_ddl_sync,
                    extra_hold=0.7,
                ),
                SceneSpec(
                    "tk_audit",
                    "不可篡改审计回执账本",
                    "全部运维动作自动沉淀至执行回执账本，每条记录附带 SHA-256 摘要校验。点击任意历史批次即可查看执行 KPI、逐表结果与 SQL 存证，支持导出归档或一键回填参数重新执行。",
                    action=s4_audit_ledger,
                    extra_hold=0.8,
                ),
            ],
        )
    finally:
        lock_holder.stop()


# =========================================================================
# 9. 插件串讲 · 数据迁移 (data_migrator v1.3.0)
# =========================================================================
def film_vid_plugin_data_migrator() -> Dict[str, Any]:
    reset_plugin_demo_tables()
    prepare_data_migrator_target_tables()

    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "data_migrator", 850)

    def s1_engine_and_guards(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 1. 查看 Rust 极速引擎与握手诊断
        eng_btn = vis.locator(".dm-pill-btn", has_text="Rust").first
        if eng_btn.count() == 0:
            eng_btn = vis.locator(".dm-pill-btn", has_text="内置通道").first
        if eng_btn.count() > 0:
            cur.click(eng_btn, 750)
            bench_b = page.locator("#global-modal[open] button", has_text="性能自检").first
            if bench_b.count() > 0 and bench_b.is_enabled():
                cur.click(bench_b, 900)
            probe_b = page.locator("#global-modal[open] button", has_text="握手诊断").first
            if probe_b.count() > 0 and probe_b.is_enabled():
                cur.click(probe_b, 1000)
            cur.close_modal_if_open(300)
        # 2. 配置环境分级与生产写锁：华为 DWS 生产数仓保持 PROD 锁定（只读拉取），MySQL 目标库设为 UAT 并解锁写入
        guard_btn = vis.locator(".dm-pill-btn", has_text="环境写锁").first
        if guard_btn.count() > 0:
            cur.click(guard_btn, 700)
            rows = page.locator("#global-modal[open] .dm-row")
            for i in range(rows.count()):
                r = rows.nth(i)
                txt = r.text_content() or ""
                if "华为" in txt or "DWS" in txt:
                    sel = r.locator("select").first
                    if sel.count() > 0:
                        sel.select_option("PROD")
                        page.wait_for_timeout(400)
                elif "MySQL" in txt:
                    sel = r.locator("select").first
                    if sel.count() > 0:
                        sel.select_option("UAT")
                        page.wait_for_timeout(450)
                    lock_b = r.locator("button", has_text="已锁定").first
                    if lock_b.count() > 0:
                        cur.click(lock_b, 550)
            done_b = page.locator("#global-modal[open] button", has_text="完成").first
            if done_b.count() > 0:
                cur.click(done_b, 350)
            else:
                cur.close_modal_if_open(300)

    def s2_select_and_preflight(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 勾选华为 DWS 生产数仓源表 dwd_bank.dwd_loan_contract（含 DECIMAL 贷款金额列，支持跨库轧差汇总校验）
        _expand_tree_table(vis, cur, "华为", "dwd_bank", "dwd_loan_contract", mode="check", wait_ms=500)
        # 目标连接确保选核心 MySQL (UAT · 可写入)
        sels = vis.locator(".dm-stage select")
        if sels.count() >= 1:
            tgt_sel = sels.last
            opts = tgt_sel.locator("option").all_text_contents()
            for idx, txt in enumerate(opts):
                if "MySQL" in txt or "MYSQL" in txt:
                    tgt_sel.select_option(index=idx)
                    page.wait_for_timeout(350)
                    break
        next_btn = vis.locator(".dm-stage button.mac-btn-primary", has_text="体检并继续").first
        if next_btn.count() > 0 and next_btn.is_enabled():
            cur.click(next_btn, 1500)
        # 打开首张表的「映射与切片 ›」展示跨库列映射、切片策略与流式脱敏算子
        map_btn = vis.locator(".dm-stage button", has_text="映射与切片").first
        if map_btn.count() > 0:
            cur.click(map_btn, 850)
            cur.move_xy(740, 440, steps=14)
            save_m = page.locator("#global-modal[open] button.mac-btn-primary").first
            if save_m.count() > 0:
                cur.click(save_m, 450)
            else:
                cur.close_modal_if_open(250)
        # 切换到「删表重建」写入策略，经 Rust Sidecar 自动在 MySQL 建表并流式写入
        wm_btn = vis.locator(".dm-stage button", has_text="删表重建").first
        if wm_btn.count() > 0:
            cur.click(wm_btn, 400)
        # 保存为团队可复用方案
        save_plan_b = vis.locator(".dm-stage button", has_text="保存为方案").first
        if save_plan_b.count() > 0:
            cur.click(save_plan_b, 550)
            p_in = page.locator("#global-modal[open] input").first
            if p_in.count() > 0:
                cur.type_text(p_in, "DWS至MySQL贷款合同日终同步", delay_ms=35, pause_ms=200)
            ok_p = page.locator("#global-modal[open] button.mac-btn-primary", has_text="保存方案").first
            if ok_p.count() > 0:
                cur.click(ok_p, 650)

    def s3_execute_and_reconcile(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        run_b = vis.locator(".dm-stage button.mac-btn-primary").last
        if run_b.count() > 0 and run_b.is_enabled():
            cur.click(run_b, 700)
            # 若弹出二次确认窗则点击确认
            conf_b = page.locator("#global-modal[open] button.btn-danger, #global-modal[open] button.mac-btn-primary").last
            if conf_b.count() > 0 and conf_b.is_visible():
                cur.click(conf_b, 700)
            try:
                page.wait_for_selector("button:has-text('一键轧差核对')", timeout=25000)
            except Exception:
                pass
            page.wait_for_timeout(550)
        rec_b = vis.locator(".dm-stage button.mac-btn-primary", has_text="一键轧差核对").first
        if rec_b.count() > 0 and rec_b.is_enabled():
            cur.click(rec_b, 1500)

    def s4_plans_and_history(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        plans_tab = vis.locator(".dm-seg-btn", has_text="方案集").first
        if plans_tab.count() > 0:
            cur.click(plans_tab, 750)
            cli_b = vis.locator("button", has_text="导出 CLI").first
            if cli_b.count() > 0:
                cur.click(cli_b, 950)
                cur.close_modal_if_open(300)
        hist_tab = vis.locator(".dm-seg-btn", has_text="历史回执").first
        if hist_tab.count() > 0:
            cur.click(hist_tab, 850)
            cur.move_xy(780, 440, steps=16)

    try:
        return _record_walkthrough(
            video_id="vid-plugin-data-migrator",
            badge="插件串讲 · 数据迁移 v1.3.0",
            title="Rust 极速异构迁移、环境写锁与轧差验收",
            subtitle="六大家族协议适配 · 多路并行管道 · .dogarc 原子归档 · 跨库轧差回执",
            setup_fn=setup,
            poster_scene_idx=2,
            scenes=[
                SceneSpec(
                    "dm_engine_guards",
                    "Rust Sidecar 与环境写锁",
                    "数据迁移插件覆盖华为 DWS、PG、MySQL、Doris、达梦与星环六大数据库家族。顶栏引擎胶囊可查看内置 Rust Sidecar 状态，直接运行性能自检与数据源握手诊断。环境写锁为每个连接划分生产、准生产与开发等级，锁定状态下的生产库仅允许只读拉取，底层拒绝一切写入与清表动作。",
                    action=s1_engine_and_guards,
                    extra_hold=0.7,
                ),
                SceneSpec(
                    "dm_wizard_preflight",
                    "四步向导、脱敏映射与写入语义",
                    "新建迁移支持库到库同步、本地 .dogarc 原子归档导出与归档还原。勾选华为 DWS 源表并指定目标 MySQL 后执行体检，系统自动规划多路分片与跨库类型映射。在映射与切片弹窗可配置目标表名、六类流式脱敏算子及写入策略，并一键保存为团队共享方案。",
                    action=s2_select_and_preflight,
                    extra_hold=0.7,
                ),
                SceneSpec(
                    "dm_live_reconcile",
                    "零闪烁实时进度与跨库轧差验收",
                    "启动迁移后切换至居中环形进度视图，SSE 遥测流原地刷新已写入行数、MB 每秒速率曲线、内存配额与预计剩余时间。传输结束即刻生成完成回执，点击一键轧差核对并发校验源库与目标库总行数及 Decimal 金额汇总，确认零差异交付。",
                    action=s3_execute_and_reconcile,
                    extra_hold=0.7,
                ),
                SceneSpec(
                    "dm_plans_history",
                    "方案集定时、CLI 导出与历史回执",
                    "已保存的方案集中于方案集页签，零密码随工作区流转，支持开启防并发重入的轻定时调度，或一键导出无明文密码的 Rust Sidecar 命令行清单部署至服务器无人值守运行。历史回执页沉淀全部迁移、轧差与拦截记录，附带 SHA-256 摘要校验与断点续跑入口。",
                    action=s4_plans_and_history,
                    extra_hold=0.8,
                ),
            ],
        )
    finally:
        cleanup_data_migrator_target_tables()


# =========================================================================
# 10. 插件串讲 · 渤海银行行内平台对接 (cbhb v1.0.4)
# =========================================================================
def film_vid_plugin_cbhb() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "cbhb", 900)

    def s1_catalog_gov(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        # 勾选前两张表演示底部批量治理操作条与行内编辑
        chks = vis.locator(".cbhb-table-wrap tbody input[type='checkbox']")
        for i in range(min(chks.count(), 2)):
            cur.click(chks.nth(i), 260)
        batch_b = vis.locator("button", has_text="批量调整治理属性").first
        if batch_b.count() > 0:
            cur.click(batch_b, 800)
            cur.move_xy(720, 440, steps=14)
            cur.close_modal_if_open(300)

    def s2_ai_infer(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        ai_b = vis.locator(".cbhb-cmd-actions button", has_text="AI 批量推断").first
        if ai_b.count() > 0:
            cur.click(ai_b, 700)
            run_b = page.locator("#global-modal[open] button.mac-btn-primary", has_text="开始生成预览").first
            if run_b.count() > 0 and run_b.is_enabled():
                cur.click(run_b, 1600)
                adopt_b = page.locator("#global-modal[open] button.mac-btn-primary", has_text="采纳").first
                if adopt_b.count() > 0 and adopt_b.is_enabled():
                    cur.click(adopt_b, 950)
                else:
                    cur.close_modal_if_open(300)

    def s3_columns_relations(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        col_tab = vis.locator(".cbhb-header-seg-btn", has_text="字段与主业务主键").first
        if col_tab.count() > 0:
            cur.click(col_tab, 750)
            cur.move_xy(760, 440, steps=16)
        rel_tab = vis.locator(".cbhb-header-seg-btn", has_text="外键关系").first
        if rel_tab.count() > 0:
            cur.click(rel_tab, 650)
        set_tab = vis.locator(".cbhb-header-seg-btn", has_text="词表与导出设置").first
        if set_tab.count() > 0:
            cur.click(set_tab, 750)
            cur.move_xy(760, 440, steps=14)

    def s4_export_and_ddm(page: Any, cur: CursorHelper, _d: float) -> None:
        vis = _active_win(page)
        cat_tab = vis.locator(".cbhb-header-seg-btn", has_text="表目录与治理").first
        if cat_tab.count() > 0:
            cur.click(cat_tab, 500)
        ddm_b = vis.locator(".cbhb-cmd-actions button", has_text="上传现有 DDM").first
        if ddm_b.count() > 0:
            cur.click(ddm_b, 750)
            cur.close_modal_if_open(300)
        exp_b = vis.locator(".cbhb-cmd-actions button.mac-btn-primary", has_text="导出").first
        if exp_b.count() > 0:
            cur.click(exp_b, 1100)
            cur.move_xy(720, 440, steps=14)
            cur.close_modal_if_open(300)

    return _record_walkthrough(
        video_id="vid-plugin-cbhb",
        badge="插件串讲 · 渤海银行行内平台对接 v1.0.4",
        title="Schema 融合治理、AI 批量推断与 PG/DWS 双模板导出",
        subtitle="自动复用落标与比对成果 · 词表硬约束校验 · 28/29 列精确导出",
        setup_fn=setup,
        scenes=[
            SceneSpec(
                "cbhb_catalog",
                "Schema 融合与批量治理配置",
                "渤海银行行内平台对接插件按 Schema 自动融合数据标准的落标绑定与物理元数据，顶栏徽标实时汇总表数量、已落标表、治理完整度与主键覆盖率。主表支持按治理缺项快速筛选、行内直接调整属性，勾选多表后可通过底部停靠条一次性批量设置十一项治理属性并按 Command S 落库。",
                action=s1_catalog_gov,
                extra_hold=0.7,
            ),
            SceneSpec(
                "cbhb_ai_infer",
                "AI 批量推断与前后对比采纳",
                "针对多张待填报业务表，点击 AI 批量推断复用平台大模型接口，严格限定从行内合规词表推选治理属性、逻辑主键与自然业务主键，并自动执行仅 A5 主表装载允许设为永久的硬约束。所有推断结果先展示前后对比清单，经人工勾选采纳后才写入工作区，绝不猜测外键。",
                action=s2_ai_infer,
                extra_hold=0.7,
            ),
            SceneSpec(
                "cbhb_cols_rels",
                "字段主键校准、外键与词表管理",
                "切至字段与主业务主键页签，可逐列查看自动融合的中文标准名、物理主键并独立标定逻辑主键与自然业务主键。外键关系页用于显式维护表间关联，词表与导出设置页支持按需维护候选下拉词表并切换 PG 二十九列或 DWS 二十八列模板规范。",
                action=s3_columns_relations,
                extra_hold=0.7,
            ),
            SceneSpec(
                "cbhb_export_ddm",
                "历史 DDM 回导与合规体检导出",
                "已有历史模板可通过上传现有 DDM 将既有填写成果覆盖或补齐回当前 Schema。点击导出模板 Excel 前，系统先运行导出体检汇总缺项与策略冲突，一键定位修复后即可精确生成符合行内平台格式要求的 PG 或 DWS 元数据登记工作簿。",
                action=s4_export_and_ddm,
                extra_hold=0.8,
            ),
        ],
    )
