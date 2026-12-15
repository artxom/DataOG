"""Part 1 步骤轨迹微视频录制：ch01 激活与桌面、ch02 连接与外观、ch03 工作区与版本同步、ch04 大模型/知识库/插件/运维."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict

from tools.wiki_studio.media_engine import (
    CursorHelper,
    StepClipSpec,
    record_chapter_step_clips,
)
from tools.wiki_studio.paths import (
    BASE_URL,
    MANIFESTS_DIR,
    REPO_ROOT,
    WIKI_MEDIA,
    find_chromium_executable,
    get_work_root,
)

WORK_ROOT = get_work_root("clips_part1")
CLIPS_DIR = WIKI_MEDIA / "clips"
EDGE_PATH = find_chromium_executable()


def _active_win(page: Any) -> Any:
    return page.locator("#window-host > *:not([hidden])").first


def _open_dock(page: Any, cur: CursorHelper, app_id: str, wait_ms: int = 500) -> None:
    cur.click(page.locator(f'#os-dock button[data-app-id="{app_id}"]'), pause_ms=wait_ms)


def _open_settings_section(page: Any, cur: CursorHelper, label: str, wait_ms: int = 480) -> None:
    nav = _active_win(page).locator(".mac-sidebar button.mac-nav-item", has_text=label).first
    cur.click(nav, pause_ms=wait_ms)


def record_ch01_desktop_clips() -> Dict[str, Any]:
    def step1_license(page: Any, cur: CursorHelper) -> None:
        cur.click(page.locator("#btn-menubar-license"), 550)
        lock_btn = page.locator("#global-modal button", has_text="锁定").first
        if lock_btn.count() > 0:
            cur.click(lock_btn, 950)
            # 演示完锁定门禁后静默恢复激活态，确保后续步骤正常继续
            page.wait_for_timeout(500)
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
            page.wait_for_timeout(450)
        else:
            cur.close_modal_if_open(300)

    def step2_window_dock(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "standard", 550)
        vis = _active_win(page)
        cur.click(vis.locator(".tl-max"), 650)
        cur.click(vis.locator(".tl-max"), 500)
        cur.click(vis.locator(".tl-min"), 850)
        min_item = page.locator("#os-dock .dock-minimized-item, #os-dock button.is-minimized").first
        if min_item.count() > 0:
            cur.click(min_item, 550)
        else:
            _open_dock(page, cur, "standard", 550)

    def step3_spotlight(page: Any, cur: CursorHelper) -> None:
        cur.click(page.locator("#btn-menubar-search"), 450)
        inp = page.locator("#spotlight-input")
        cur.type_text(inp, "loan", delay_ms=90, pause_ms=950)
        first_hit = page.locator("#spotlight-results button, .spotlight-item").first
        if first_hit.count() > 0:
            cur.move_to(first_hit, steps=16)

    def step4_menu_and_theme(page: Any, cur: CursorHelper) -> None:
        close_sp = page.locator("#spotlight-close")
        if close_sp.count() > 0 and close_sp.is_visible():
            cur.click(close_sp, 250)
        cur.click(page.locator("#btn-menubar-logs"), 600)
        cur.click(page.locator("#logs-modal-close"), 350)
        cur.click(page.locator("#btn-toggle-theme"), 650)
        cur.click(page.locator("#btn-toggle-theme"), 450)
        cur.click(page.locator("#btn-menubar-home"), 600)
        cur.click(page.locator("#menubar-apple-menu button", has_text="关于 Data.O.G"), 750)

    return record_chapter_step_clips(
        chapter_id="ch01-desktop",
        base_url=BASE_URL,
        edge_path=EDGE_PATH,
        work_root=WORK_ROOT,
        clips_dir=CLIPS_DIR,
        steps=[
            StepClipSpec("ch01_step01_license", "查看离线授权有效期与手动锁屏", step1_license, post_hold=1.2),
            StepClipSpec("ch01_step02_window_dock", "全屏切换、最小化暂存与现场恢复", step2_window_dock, post_hold=1.4),
            StepClipSpec("ch01_step03_spotlight", "使用 ⌘K 跨库检索表名与字段", step3_spotlight, post_hold=1.4),
            StepClipSpec("ch01_step04_system_menu", "执行日志、深浅主题与系统菜单", step4_menu_and_theme, post_hold=1.6),
        ],
    )


def record_ch02_connections_clips() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "settings", 550)
        _open_settings_section(page, cur, "数据库连接", 500)

    def step1_test_conns(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        test_btns = vis.locator("button", has_text="测试")
        for i in range(min(test_btns.count(), 3)):
            cur.click(test_btns.nth(i), 650)

    def step2_edit_conn(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        edit_btn = vis.locator("button", has_text="编辑").first
        if edit_btn.count() > 0:
            cur.click(edit_btn, 750)
            cur.move_xy(780, 440, steps=16)

    def step3_jdbc(page: Any, cur: CursorHelper) -> None:
        _open_settings_section(page, cur, "JDBC 驱动", 600)
        cur.move_xy(820, 380, steps=18)
        cur.move_xy(820, 520, steps=16)

    def step4_appearance(page: Any, cur: CursorHelper) -> None:
        _open_settings_section(page, cur, "外观与图标", 550)
        vis = _active_win(page)
        sonoma = vis.locator("button", has_text="Sonoma").first
        if sonoma.count() > 0:
            cur.click(sonoma, 750)
            default_btn = vis.locator("button", has_text="默认壁纸").first
            if default_btn.count() > 0:
                cur.click(default_btn, 550)

    return record_chapter_step_clips(
        chapter_id="ch02-connections",
        setup_fn=setup,
        base_url=BASE_URL,
        edge_path=EDGE_PATH,
        work_root=WORK_ROOT,
        clips_dir=CLIPS_DIR,
        steps=[
            StepClipSpec("ch02_step01_test_conns", "连通检测三套国发银行数据源", step1_test_conns, post_hold=1.6),
            StepClipSpec("ch02_step02_edit_conn", "编辑连接拓扑与本机凭据隔离", step2_edit_conn, post_hold=1.6),
            StepClipSpec("ch02_step03_jdbc", "按需上传达梦/Oracle 自定义 JDBC 驱动", step3_jdbc, post_hold=1.4),
            StepClipSpec("ch02_step04_appearance", "切换壁纸预设与自定义工作台图标", step4_appearance, post_hold=1.5),
        ],
    )


def record_ch03_workspaces_clips() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "settings", 550)
        _open_settings_section(page, cur, "工作区协作", 550)

    def step1_board(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        cards = vis.locator(".ws-card, .mac-card, .mac-panel")
        if cards.count() > 0:
            cur.move_to(cards.first, steps=16)
        cur.move_xy(820, 380, steps=18)
        cur.move_xy(820, 520, steps=18)

    def step2_merge(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        merge_btn = vis.locator("button", has_text="合并同事进度").first
        if merge_btn.count() > 0:
            cur.click(merge_btn, 900)
            cur.move_xy(720, 460, steps=16)
            page.wait_for_timeout(600)

    def step3_vcs_sync(page: Any, cur: CursorHelper) -> None:
        cur.close_modal_if_open(300)
        _open_settings_section(page, cur, "版本同步", 700)
        cur.move_xy(780, 380, steps=16)
        cur.move_xy(780, 520, steps=16)

    def step4_vcs_history(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        hist_tab = vis.locator("button", has_text="版本历史").first
        if hist_tab.count() > 0:
            cur.click(hist_tab, 900)
            cur.move_xy(760, 420, steps=16)

    return record_chapter_step_clips(
        chapter_id="ch03-workspaces",
        setup_fn=setup,
        base_url=BASE_URL,
        edge_path=EDGE_PATH,
        work_root=WORK_ROOT,
        clips_dir=CLIPS_DIR,
        steps=[
            StepClipSpec("ch03_step01_workspaces", "多工作区热切换与零密码导出", step1_board, post_hold=1.5),
            StepClipSpec("ch03_step02_merge_wizard", "三步增量合并同事共享工作区", step2_merge, post_hold=1.6),
            StepClipSpec("ch03_step03_vcs_sync", "配置 Git/SVN 分片定时自动同步", step3_vcs_sync, post_hold=1.6),
            StepClipSpec("ch03_step04_vcs_history", "查看提交历史并按版本回退", step4_vcs_history, post_hold=1.6),
        ],
    )


def record_ch04_ai_kb_plugins_clips() -> Dict[str, Any]:
    def setup(page: Any, cur: CursorHelper) -> None:
        _open_dock(page, cur, "settings", 550)
        _open_settings_section(page, cur, "AI 模型", 550)

    def step1_llm(page: Any, cur: CursorHelper) -> None:
        vis = _active_win(page)
        test_b = vis.locator("button", has_text="连通检测").first
        if test_b.count() > 0:
            cur.click(test_b, 750)
        probe_b = vis.locator("button", has_text="探查").first
        if probe_b.count() > 0:
            cur.click(probe_b, 950)

    def step2_kb(page: Any, cur: CursorHelper) -> None:
        _open_settings_section(page, cur, "参考知识库", 600)
        vis = _active_win(page)
        search_in = vis.locator('input[type="search"], input[placeholder*="搜索"], input[placeholder*="检索"]').first
        if search_in.count() > 0:
            cur.type_text(search_in, "DISTRIBUTE BY HASH", delay_ms=42, pause_ms=250)
            page.keyboard.press("Enter")
            page.wait_for_timeout(750)

    def step3_plugins(page: Any, cur: CursorHelper) -> None:
        _open_settings_section(page, cur, "应用插件", 550)
        cur.click(page.locator("#btn-menubar-home"), 420)
        cur.click(page.locator("#menubar-apple-menu button", has_text="开发新工具"), 800)

    def step4_updates_diag(page: Any, cur: CursorHelper) -> None:
        cur.close_modal_if_open(250)
        _open_settings_section(page, cur, "版本与升级", 650)
        _open_settings_section(page, cur, "性能诊断", 600)
        vis = _active_win(page)
        for lbl in ("压测", "基准", "检测"):
            b = vis.locator("button", has_text=lbl).first
            if b.count() > 0:
                cur.click(b, 1400)
                break

    return record_chapter_step_clips(
        chapter_id="ch04-ai-kb-plugins",
        setup_fn=setup,
        base_url=BASE_URL,
        edge_path=EDGE_PATH,
        work_root=WORK_ROOT,
        clips_dir=CLIPS_DIR,
        steps=[
            StepClipSpec("ch04_step01_llm_probe", "配置大模型连通检测与能力探查", step1_llm, post_hold=1.6),
            StepClipSpec("ch04_step02_kb_search", "在离线参考知识库检索方言语法", step2_kb, post_hold=1.6),
            StepClipSpec("ch04_step03_plugins_sdk", "管理外置插件与创建新插件工程", step3_plugins, post_hold=1.6),
            StepClipSpec("ch04_step04_updates_diag", "离线增量升级与性能诊断体检", step4_updates_diag, post_hold=1.6),
        ],
    )


def main() -> None:
    results = [
        record_ch01_desktop_clips(),
        record_ch02_connections_clips(),
        record_ch03_workspaces_clips(),
        record_ch04_ai_kb_plugins_clips(),
    ]
    out_manifest = MANIFESTS_DIR / "manifest_clips_part1.json"
    out_manifest.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n[Clips Part 1 完成] {out_manifest}", flush=True)


if __name__ == "__main__":
    main()
