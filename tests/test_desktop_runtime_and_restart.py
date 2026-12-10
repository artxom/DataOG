"""Data.O.G v4.8.1 桌面运行时集成、工作区全屏启动、首次快捷方式与后台安全重启回归测试."""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from app import APP_VERSION, create_app, resolve_static_dir
from core.platform.context import PlatformContext
from core.platform.desktop_runtime import (
    BROWSER_MIN_VERSION_NOTICE,
    BROWSER_RECOMMENDATION_NOTICE,
    DESKTOP_SHORTCUT_META_KEY,
    ServerRuntimeController,
    _clean_browser_window_title,
    _prepare_chromium_profile_placement,
    _prepare_firefox_profile,
    build_browser_launch_command,
    build_firefox_launch_command,
    build_restart_command,
    create_desktop_shortcut,
    ensure_first_launch_desktop_shortcut,
    is_browser_version_recommended,
    open_workbench_maximized,
    should_auto_hide_windows_console,
    should_skip_auto_shortcut,
    wait_for_port_available,
)
from core.platform.license_hub import (
    SCOPE_GLOBAL,
    ed25519_derive_pubkey,
    issue_activation_code_for_seed,
)
from core.platform.storage_paths import (
    redact_private_storage_paths,
    resolve_private_storage_layout,
)
from tests.test_modules_and_api import TestClient


def _activate_test_ctx(ctx: PlatformContext) -> None:
    seed = b"dataog-desktop-runtime-v481-0001"
    ctx.license_hub._bind_test_pubkey(ed25519_derive_pubkey(seed))
    code = issue_activation_code_for_seed(
        seed,
        scope=SCOPE_GLOBAL,
        duration_days=90,
        expiry_date=datetime.date.today() + datetime.timedelta(days=89),
    )
    ctx.license_hub.activate(code)


class TestDesktopRuntimeAndRestartV481(unittest.TestCase):
    def test_01_first_launch_desktop_shortcut_windows_macos_and_idempotency(self) -> None:
        """验证 Windows/macOS 首次启动自动创建桌面快捷方式、私有 app_meta 幂等记录与测试环境守卫."""
        # 默认在 unittest 环境中应自动跳过，避免污染真实桌面
        self.assertTrue(should_skip_auto_shortcut(force=False))
        self.assertFalse(should_skip_auto_shortcut(force=True))

        with tempfile.TemporaryDirectory() as tmp:
            desktop_win = os.path.join(tmp, "desktop_win")
            desktop_mac = os.path.join(tmp, "desktop_mac")
            os.makedirs(desktop_win, exist_ok=True)
            os.makedirs(desktop_mac, exist_ok=True)

            # 1. Windows 分支：通过环境变量传参给 PowerShell WScript.Shell 创建 Data.O.G.lnk
            captured_ps: dict = {}

            def _fake_ps_run(cmd, **kwargs):
                captured_ps["cmd"] = cmd
                captured_ps["env"] = kwargs.get("env") or {}
                lnk_path = captured_ps["env"].get("DATAOG_LNK_PATH", "")
                with open(lnk_path, "wb") as fh:
                    fh.write(b"FAKE_LNK_HEADER")
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            with (
                mock.patch(
                    "core.platform.desktop_runtime._find_windows_powershell",
                    return_value=r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
                ),
                mock.patch("core.platform.desktop_runtime.subprocess.run", side_effect=_fake_ps_run),
            ):
                win_res = create_desktop_shortcut(
                    desktop_dir=desktop_win,
                    os_name="nt",
                    platform_name="win32",
                    frozen=True,
                    executable=os.path.join(tmp, "DataOG.exe"),
                )
            self.assertTrue(win_res["ok"])
            self.assertTrue(win_res["created"])
            self.assertEqual(win_res["shortcut_name"], "Data.O.G.lnk")
            self.assertTrue(os.path.isfile(os.path.join(desktop_win, "Data.O.G.lnk")))
            self.assertIn("-NoProfile", captured_ps["cmd"])
            self.assertIn("WScript.Shell", captured_ps["cmd"][-1])
            self.assertTrue(captured_ps["env"]["DATAOG_LNK_TARGET"].endswith("DataOG.exe"))
            self.assertTrue(captured_ps["env"]["DATAOG_LNK_ICON"].endswith("DataOG.exe,0"))

            # 已存在快捷方式时不覆盖
            win_dup = create_desktop_shortcut(
                desktop_dir=desktop_win,
                os_name="nt",
                platform_name="win32",
                frozen=True,
                executable=os.path.join(tmp, "DataOG.exe"),
            )
            self.assertTrue(win_dup["ok"])
            self.assertFalse(win_dup["created"])
            self.assertTrue(win_dup["already_exists"])

            # 2. macOS 分支 + ensure_first_launch_desktop_shortcut 幂等状态写入私有 app_meta
            vault_dir = os.path.join(tmp, "vault")
            ctx = PlatformContext(private_root=vault_dir)
            try:
                first_res = ensure_first_launch_desktop_shortcut(
                    ctx.store,
                    app_version=APP_VERSION,
                    desktop_dir=desktop_mac,
                    force=True,
                    os_name="posix",
                    platform_name="darwin",
                    frozen=False,
                    executable="/usr/bin/python3",
                    project_root=tmp,
                )
                self.assertFalse(first_res["skipped"])
                self.assertTrue(first_res["created"])
                self.assertEqual(first_res["shortcut_name"], "Data.O.G.command")

                cmd_file = os.path.join(desktop_mac, "Data.O.G.command")
                self.assertTrue(os.path.isfile(cmd_file))
                mode = os.stat(cmd_file).st_mode
                self.assertTrue(bool(mode & stat.S_IXUSR))
                with open(cmd_file, encoding="utf-8") as fh:
                    content = fh.read()
                self.assertIn("#!/usr/bin/env bash", content)
                self.assertIn("app.py", content)

                meta = ctx.store.get_meta(DESKTOP_SHORTCUT_META_KEY)
                self.assertIsInstance(meta, dict)
                self.assertTrue(meta["attempted"])
                self.assertTrue(meta["created"])

                # 即使用户后续删除桌面快捷方式，再次启动也绝不重复创建
                os.remove(cmd_file)
                second_res = ensure_first_launch_desktop_shortcut(
                    ctx.store,
                    app_version=APP_VERSION,
                    desktop_dir=desktop_mac,
                    force=True,
                    os_name="posix",
                    platform_name="darwin",
                    frozen=False,
                    executable="/usr/bin/python3",
                    project_root=tmp,
                )
                self.assertTrue(second_res["skipped"])
                self.assertEqual(second_res["reason"], "already_initialized")
                self.assertFalse(os.path.exists(cmd_file))
            finally:
                ctx.close()

    def test_02_maximized_work_area_browser_launch_and_private_redaction(self) -> None:
        """验证现代 Chromium 原生独立应用优先、版本感知避开旧内核、Firefox 独立品牌化、回退逻辑与 rt_brw 路径脱敏."""
        with tempfile.TemporaryDirectory() as tmp:
            profile_dir = os.path.join(tmp, "rt_brw")

            # 1. 第一优先：同时检测到现代 Chromium 与 Firefox 时，优先以 Chromium --app= 原生独立应用窗口（自带 Data.O.G 图标）启动
            fake_proc = mock.MagicMock(pid=43210)
            with (
                mock.patch.dict(os.environ, {"DATAOG_BROWSER": ""}, clear=False),
                mock.patch(
                    "core.platform.desktop_runtime.find_chromium_app_browser",
                    return_value=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                ),
                mock.patch(
                    "core.platform.desktop_runtime.find_firefox_browser",
                    return_value=r"C:\Program Files\Mozilla Firefox\firefox.exe",
                ),
                mock.patch(
                    "core.platform.desktop_runtime.detect_browser_major_version",
                    side_effect=lambda p, **kw: 132 if "chrome" in str(p).lower() else 136,
                ),
                mock.patch(
                    "core.platform.desktop_runtime.get_screen_work_area",
                    return_value=(0, 0, 1920, 1040),
                ),
                mock.patch(
                    "core.platform.desktop_runtime.subprocess.Popen",
                    return_value=fake_proc,
                ) as m_ch_popen,
            ):
                ch_res = open_workbench_maximized("http://127.0.0.1:18080", profile_dir=profile_dir)
            self.assertEqual(ch_res["mode"], "chromium_app")
            self.assertTrue(ch_res["launched"])
            self.assertEqual(ch_res["browser_engine"], "chrome")
            self.assertEqual(ch_res["browser_version"], 132)
            self.assertFalse(ch_res["browser_outdated"])
            self.assertIn("--app=http://127.0.0.1:18080", m_ch_popen.call_args[0][0])

            # 2. 版本感知：若本机 Chromium 低于最低建议版本 (< 111) 而 Firefox 达标 (>= 121)，自动改用 Firefox 独立工作台窗口
            with (
                mock.patch.dict(os.environ, {"DATAOG_BROWSER": ""}, clear=False),
                mock.patch(
                    "core.platform.desktop_runtime.find_chromium_app_browser",
                    return_value=r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                ),
                mock.patch(
                    "core.platform.desktop_runtime.find_firefox_browser",
                    return_value=r"C:\Program Files\Mozilla Firefox\firefox.exe",
                ),
                mock.patch(
                    "core.platform.desktop_runtime.detect_browser_major_version",
                    side_effect=lambda p, **kw: 102 if "msedge" in str(p).lower() else 136,
                ),
                mock.patch(
                    "core.platform.desktop_runtime.get_screen_work_area",
                    return_value=(0, 0, 1920, 1040),
                ),
                mock.patch(
                    "core.platform.desktop_runtime.subprocess.Popen",
                    return_value=fake_proc,
                ) as m_popen,
            ):
                ff_res = open_workbench_maximized("http://127.0.0.1:18080", profile_dir=profile_dir)
            self.assertEqual(ff_res["mode"], "firefox_app")
            self.assertTrue(ff_res["launched"])
            self.assertEqual(ff_res["browser_engine"], "firefox")
            self.assertFalse(ff_res["browser_outdated"])
            ff_cmd = m_popen.call_args[0][0]
            self.assertEqual(ff_cmd[0], r"C:\Program Files\Mozilla Firefox\firefox.exe")
            self.assertIn("-no-remote", ff_cmd)
            self.assertIn("-profile", ff_cmd)
            self.assertIn("-new-window", ff_cmd)
            self.assertEqual(ff_cmd[-1], "http://127.0.0.1:18080")

            ff_prof = os.path.join(profile_dir, "firefox")
            self.assertTrue(os.path.isfile(os.path.join(ff_prof, "user.js")))
            self.assertTrue(os.path.isfile(os.path.join(ff_prof, "chrome", "userChrome.css")))
            self.assertTrue(os.path.isfile(os.path.join(ff_prof, "xulstore.json")))
            with open(os.path.join(ff_prof, "user.js"), encoding="utf-8") as fh:
                ujs = fh.read()
            self.assertIn('user_pref("taskbar.grouping.useprofile", true);', ujs)
            self.assertIn('user_pref("browser.startup.blankWindow", false);', ujs)
            self.assertIn('user_pref("sidebar.revamp", false);', ujs)
            with open(os.path.join(ff_prof, "chrome", "userChrome.css"), encoding="utf-8") as fh:
                uc_css = fh.read()
            self.assertIn("#navigator-toolbox", uc_css)
            self.assertIn("#sidebar-main", uc_css)
            self.assertIn("#nav-bar", uc_css)
            self.assertIn("#TabsToolbar", uc_css)

            # 剥离 Firefox 窗口标题后缀验证
            self.assertEqual(_clean_browser_window_title("Data.O.G — Mozilla Firefox"), "Data.O.G")
            self.assertEqual(_clean_browser_window_title("Mozilla Firefox"), "Data.O.G")
            self.assertIsNone(_clean_browser_window_title("Data.O.G"))
            self.assertTrue(is_browser_version_recommended("chrome", 111))
            self.assertFalse(is_browser_version_recommended("chrome", 110))
            self.assertTrue(is_browser_version_recommended("firefox", 121))
            self.assertFalse(is_browser_version_recommended("firefox", 115))

            # 验证 _prepare_firefox_profile 在 Windows (maximized) 与 macOS (visibleFrame normal) 的 xulstore 配置
            ff_win_prof = os.path.join(tmp, "ff_win")
            _prepare_firefox_profile(ff_win_prof, (0, 0, 1920, 1040), os_name="nt", platform_name="win32")
            with open(os.path.join(ff_win_prof, "xulstore.json"), encoding="utf-8") as fh:
                win_xul = json.load(fh)["chrome://browser/content/browser.xhtml"]["main-window"]
            self.assertEqual(win_xul["sizemode"], "maximized")

            ff_mac_prof = os.path.join(tmp, "ff_mac")
            _prepare_firefox_profile(ff_mac_prof, (0, 39, 1710, 998), os_name="posix", platform_name="darwin")
            with open(os.path.join(ff_mac_prof, "xulstore.json"), encoding="utf-8") as fh:
                mac_xul = json.load(fh)["chrome://browser/content/browser.xhtml"]["main-window"]
            self.assertEqual(mac_xul["sizemode"], "normal")
            self.assertEqual(mac_xul["screenY"], "39")
            self.assertEqual(mac_xul["width"], "1710")
            self.assertEqual(mac_xul["height"], "998")

            ff_built = build_firefox_launch_command(
                "http://127.0.0.1:18080",
                browser_exe="/Applications/Firefox.app/Contents/MacOS/firefox",
                profile_dir=ff_mac_prof,
            )
            self.assertEqual(
                ff_built,
                [
                    "/Applications/Firefox.app/Contents/MacOS/firefox",
                    "-no-remote",
                    "-profile",
                    ff_mac_prof,
                    "-new-window",
                    "http://127.0.0.1:18080",
                ],
            )

            # 2b. 未安装 Chromium 时平稳使用 Firefox 独立应用窗口
            with (
                mock.patch.dict(os.environ, {"DATAOG_BROWSER": ""}, clear=False),
                mock.patch("core.platform.desktop_runtime.find_chromium_app_browser", return_value=None),
                mock.patch(
                    "core.platform.desktop_runtime.find_firefox_browser",
                    return_value=r"C:\Program Files\Mozilla Firefox\firefox.exe",
                ),
                mock.patch("core.platform.desktop_runtime.detect_browser_major_version", return_value=None),
                mock.patch("core.platform.desktop_runtime.get_screen_work_area", return_value=(0, 0, 1920, 1040)),
                mock.patch("core.platform.desktop_runtime.subprocess.Popen", return_value=fake_proc),
            ):
                ff_only_res = open_workbench_maximized("http://127.0.0.1:18080", profile_dir=profile_dir)
            self.assertEqual(ff_only_res["mode"], "firefox_app")
            self.assertTrue(ff_only_res["launched"])

            # Windows Chromium 命令应含 --high-dpi-support=1 与 --start-maximized，且不传冲突的虚拟 --window-size
            win_cmd = build_browser_launch_command(
                "http://127.0.0.1:18080",
                browser_exe=r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                profile_dir=os.path.join(profile_dir, "chromium"),
                work_area=(0, 0, 1920, 1040),
                os_name="nt",
                platform_name="win32",
            )
            self.assertIn("--app=http://127.0.0.1:18080", win_cmd)
            self.assertIn("--high-dpi-support=1", win_cmd)
            self.assertIn("--start-maximized", win_cmd)
            self.assertFalse(any(a.startswith("--window-size=") for a in win_cmd))

            # macOS Chromium 命令包含精确 visibleFrame 坐标尺寸（保留顶部菜单栏与底部 Dock）
            mac_cmd = build_browser_launch_command(
                "http://127.0.0.1:18080",
                browser_exe="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                profile_dir=os.path.join(profile_dir, "chromium"),
                work_area=(0, 39, 1710, 998),
                os_name="posix",
                platform_name="darwin",
            )
            self.assertIn("--app=http://127.0.0.1:18080", mac_cmd)
            self.assertIn("--window-position=0,39", mac_cmd)
            self.assertIn("--window-size=1710,998", mac_cmd)
            self.assertNotIn("--start-maximized", mac_cmd)

            # 3. Chromium Profile Preferences 窗口位置预置（未锁定时更新，存在 SingletonLock 时跳过）
            ch_prof = os.path.join(profile_dir, "chromium")
            prefs_dir = os.path.join(ch_prof, "Default")
            os.makedirs(prefs_dir, exist_ok=True)
            prefs_path = os.path.join(prefs_dir, "Preferences")
            with open(prefs_path, "w", encoding="utf-8") as fh:
                json.dump({"browser": {"window_placement": {"maximized": False, "right": 800}}}, fh)

            _prepare_chromium_profile_placement(ch_prof, (0, 39, 1710, 998))
            with open(prefs_path, encoding="utf-8") as fh:
                updated = json.load(fh)
            wp = updated["browser"]["window_placement"]
            self.assertTrue(wp["maximized"])
            self.assertEqual(wp["right"], 1710)
            self.assertEqual(wp["bottom"], 1037)
            self.assertEqual(updated["profile"]["exit_type"], "Normal")

            lock_path = os.path.join(ch_prof, "SingletonLock")
            with open(lock_path, "w", encoding="utf-8") as fh:
                fh.write("locked")
            _prepare_chromium_profile_placement(ch_prof, (0, 0, 1280, 720))
            with open(prefs_path, encoding="utf-8") as fh:
                still_old = json.load(fh)
            self.assertEqual(still_old["browser"]["window_placement"]["right"], 1710)

            # 4. 既无 Firefox 也无 Chromium 时平滑回退 webbrowser.open
            with (
                mock.patch("core.platform.desktop_runtime.find_firefox_browser", return_value=None),
                mock.patch("core.platform.desktop_runtime.find_chromium_app_browser", return_value=None),
                mock.patch("core.platform.desktop_runtime.webbrowser.open") as m_open,
            ):
                fb_res = open_workbench_maximized("http://127.0.0.1:18080", profile_dir=profile_dir)
            self.assertEqual(fb_res["mode"], "webbrowser_fallback")
            self.assertTrue(fb_res["launched"])
            m_open.assert_called_once_with("http://127.0.0.1:18080")

            # 5. rt_brw 路径脱敏防线与 .os-dock 像素对齐清晰度守卫
            layout = resolve_private_storage_layout(private_root_override=tmp, create_dirs=False)
            self.assertTrue(layout.browser_profile_dir.endswith("rt_brw"))
            redacted = redact_private_storage_paths(f"failed reading {layout.browser_profile_dir}/firefox/user.js")
            self.assertNotIn("rt_brw", redacted)

            css_path = os.path.join(resolve_static_dir(), "css", "workbench.css")
            with open(css_path, encoding="utf-8") as fh:
                css_text = fh.read()
            dock_match = re.search(r"\.os-dock\s*\{([^}]+)\}", css_text)
            self.assertIsNotNone(dock_match)
            self.assertNotIn("translateX(-50%)", dock_match.group(1))

    def test_03_backend_restart_api_gate_controller_and_command_builder(self) -> None:
        """验证 /api/platform/system/restart 鉴权门禁、未托管 503、托管重启回调、boot_id 与重启命令拼装."""
        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(private_root=tmp)
            ctx: PlatformContext = app.state.platform_ctx
            client = TestClient(app, auto_activate=False)

            # 1. /auth/status 公开返回 boot_id 与 version
            st_res = client.get("/api/platform/auth/status")
            self.assertEqual(st_res.status_code, 200)
            st_body = st_res.json()
            self.assertEqual(st_body["boot_id"], ctx.boot_id)
            self.assertEqual(st_body["version"], APP_VERSION)

            # 2. 未授权调用 /system/restart 被 Gate 1 拦截返回 401
            unauth = client.post("/api/platform/system/restart", json={"reason": "test"})
            self.assertEqual(unauth.status_code, 401)

            # 3. 授权但未绑定 server_runtime 返回 503
            _activate_test_ctx(ctx)
            unmanaged = client.post("/api/platform/system/restart")
            self.assertEqual(unmanaged.status_code, 503)

            # 4. 绑定 ServerRuntimeController 后返回 200 并幂等触发回调
            triggered = threading.Event()
            call_count = {"n": 0}

            def _on_restart() -> None:
                call_count["n"] += 1
                triggered.set()

            ctrl = ServerRuntimeController(
                host="127.0.0.1",
                port=18080,
                dev_plugins=["plugins/demo"],
                on_restart_callback=_on_restart,
            )
            app.state.server_runtime = ctrl

            r1 = client.post("/api/platform/system/restart", json={"reason": "plugin_installed"})
            self.assertEqual(r1.status_code, 200)
            b1 = r1.json()
            self.assertTrue(b1["ok"])
            self.assertTrue(b1["restarting"])
            self.assertFalse(b1["already_restarting"])
            self.assertEqual(b1["boot_id"], ctx.boot_id)

            # 重复请求保持幂等
            r2 = client.post("/api/platform/system/restart")
            self.assertEqual(r2.status_code, 200)
            self.assertTrue(r2.json()["already_restarting"])

            self.assertTrue(triggered.wait(timeout=2.0))
            self.assertEqual(call_count["n"], 1)
            self.assertEqual(ctrl.restart_reason, "plugin_installed")

            # 4b. /system/shutdown 停止后台服务不触发重启
            shutdown_ev = threading.Event()
            ctrl_stop = ServerRuntimeController(
                host="127.0.0.1",
                port=18080,
                on_restart_callback=shutdown_ev.set,
            )
            app.state.server_runtime = ctrl_stop
            rs = client.post("/api/platform/system/shutdown", json={"reason": "system_menu_quit"})
            self.assertEqual(rs.status_code, 200)
            bs = rs.json()
            self.assertTrue(bs["ok"])
            self.assertTrue(bs["shutting_down"])
            self.assertFalse(bs["already_shutting_down"])
            self.assertTrue(shutdown_ev.wait(timeout=2.0))
            self.assertTrue(ctrl_stop.shutdown_requested)
            self.assertFalse(ctrl_stop.restart_requested)

            # 5. build_restart_command 源码态与冻结态均附带 --no-browser --restart-wait-port
            src_cmd = build_restart_command(
                port=18085,
                dev_plugins=["plugins/cbhb", "plugins/toolkit"],
                app_entry_script="/repo/app.py",
                frozen=False,
                executable="/usr/bin/python3",
            )
            self.assertIn("--port", src_cmd)
            self.assertIn("18085", src_cmd)
            self.assertIn("--no-browser", src_cmd)
            self.assertIn("--restart-wait-port", src_cmd)
            self.assertIn("--dev-plugin", src_cmd)
            self.assertIn("plugins/cbhb", src_cmd)

            frozen_cmd = build_restart_command(
                port=18080,
                dev_plugins=["plugins/cbhb"],
                frozen=True,
                executable=os.path.join(tmp, "DataOG.exe"),
            )
            self.assertEqual(
                frozen_cmd,
                [os.path.abspath(os.path.join(tmp, "DataOG.exe")), "--port", "18080", "--no-browser", "--restart-wait-port"],
            )

            # 6. wait_for_port_available 对空闲端口立即返回 True
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind(("127.0.0.1", 0))
                free_port = probe.getsockname()[1]
            self.assertTrue(wait_for_port_available("127.0.0.1", free_port, timeout_sec=1.0))

            ctx.close()

    def test_04_frontend_restart_menu_and_post_install_prompts_via_node(self) -> None:
        """静态零 XSS/分层防线 + Node.js 运行时验证开始菜单重启、插件安装后与更新包安装后立即弹出重启对话框."""
        static_dir = resolve_static_dir()
        for rel in (
            os.path.join("js", "ui", "restart_manager.js"),
            os.path.join("js", "ui", "system_menu.js"),
            os.path.join("js", "views", "plugins_view.js"),
            os.path.join("js", "views", "updates_view.js"),
        ):
            full = os.path.join(static_dir, rel)
            with open(full, encoding="utf-8") as fh:
                src = fh.read()
            self.assertIsNone(
                re.search(
                    r"\.\s*(?:innerHTML|outerHTML|insertAdjacentHTML)\b|\bwindow\.(?:alert|confirm|prompt)\s*\(",
                    src,
                ),
                f"{rel} 不得使用 innerHTML 或阻塞式弹窗",
            )
            if rel.startswith(os.path.join("js", "ui")):
                self.assertIsNone(
                    re.search(r"""from\s+["']\.\./(?:api|views|apps)/""", src),
                    f"公共组件 {rel} 不得反向依赖业务模块",
                )

        if getattr(sys, "frozen", False) or not shutil.which("node"):
            return

        project_root = os.path.dirname(static_dir)
        node_script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

class MockNode {
  constructor(tag, ns = null) {
    this.tagName = String(tag || "").toUpperCase();
    this.ns = ns;
    this.children = [];
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.listeners = {};
    this.className = "";
    this.value = "";
    this.hidden = false;
    this.disabled = false;
    this.textContent = "";
    this.returnValue = "";
    this.open = false;
    const cls = new Set();
    this.classList = {
      add: (...a) => a.forEach((x) => cls.add(x)),
      remove: (...a) => a.forEach((x) => cls.delete(x)),
      toggle: (x, f) => (f === undefined ? (cls.has(x) ? cls.delete(x) : cls.add(x)) : (f ? cls.add(x) : cls.delete(x))),
      contains: (x) => cls.has(x),
    };
  }
  set id(v) {
    this._id = String(v);
    if (this._id) byId.set(this._id, this);
  }
  get id() { return this._id || ""; }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === "id") this.id = v;
  }
  getAttribute(k) { return this.attributes[k] ?? null; }
  appendChild(c) { if (c) this.children.push(c); return c; }
  replaceChildren(...nodes) { this.children = []; for (const n of nodes) this.appendChild(n); }
  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
  removeEventListener(ev, fn) {
    if (!this.listeners[ev]) return;
    this.listeners[ev] = this.listeners[ev].filter((f) => f !== fn);
  }
  contains(node) {
    if (node === this) return true;
    return this.children.some((c) => typeof c?.contains === "function" && c.contains(node));
  }
  dispatch(ev, payload = {}) {
    const evt = { type: ev, target: payload.target || this, stopPropagation() {}, preventDefault() {}, ...payload };
    for (const fn of this.listeners[ev] || []) fn(evt);
  }
  click() { this.dispatch("click"); }
  showModal() { this.open = true; }
  close(val = "") {
    this.returnValue = val;
    this.open = false;
    this.dispatch("close");
  }
}

const byId = new Map();
const makeEl = (tag, ns = null) => new MockNode(tag, ns);
for (const id of [
  "global-modal", "global-modal-title", "global-modal-body", "global-modal-footer", "global-modal-close",
  "toast-root", "btn-menubar-home", "menubar-apple-menu",
]) {
  const n = makeEl(id === "global-modal" ? "dialog" : "div");
  n.id = id;
}

const reloadedUrls = [];
globalThis.HTMLDialogElement = function HTMLDialogElement() {};
globalThis.HTMLDialogElement.prototype.closedBy = "";
globalThis.Node = MockNode;
globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
globalThis.window = {
  location: {
    href: "http://127.0.0.1:18080/",
    replace(u) { reloadedUrls.push(String(u)); },
  },
  addEventListener() {},
  removeEventListener() {},
  dispatchEvent() {},
};
globalThis.document = {
  head: makeEl("head"),
  body: makeEl("body"),
  documentElement: makeEl("html"),
  getElementById: (id) => byId.get(id) || null,
  createElement: (tag) => makeEl(tag),
  createElementNS: (ns, tag) => makeEl(tag, ns),
  createTextNode: (txt) => ({ textContent: String(txt) }),
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener() {},
  removeEventListener() {},
};

let statusPollStep = 0;
const restartCalls = [];
const shutdownCalls = [];
globalThis.fetch = async (url, opts = {}) => {
  const u = String(url);
  if (u.endsWith("/api/platform/system/restart")) {
    restartCalls.push(JSON.parse(opts.body || "{}"));
    statusPollStep = 0;
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      async json() { return { ok: true, restarting: true, boot_id: "boot-old-1" }; },
    };
  }
  if (u.endsWith("/api/platform/system/shutdown")) {
    shutdownCalls.push(JSON.parse(opts.body || "{}"));
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      async json() { return { ok: true, shutting_down: true, boot_id: "boot-new-2" }; },
    };
  }
  if (u.endsWith("/api/platform/auth/status")) {
    statusPollStep += 1;
    if (statusPollStep === 1) {
      return {
        ok: true,
        status: 200,
        headers: { get: () => "application/json" },
        async json() { return { ok: true, boot_id: "boot-old-1" }; },
      };
    }
    if (statusPollStep === 2) {
      throw new Error("ECONNREFUSED");
    }
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      async json() { return { ok: true, boot_id: "boot-new-2" }; },
    };
  }
  throw new Error("Unexpected fetch: " + u);
};

function collectText(node, out = []) {
  if (!node) return out;
  if (typeof node.textContent === "string" && node.textContent) out.push(node.textContent);
  for (const c of node.children || []) collectText(c, out);
  return out;
}
function findAll(node, pred, out = []) {
  if (!node) return out;
  if (pred(node)) out.push(node);
  for (const c of node.children || []) findAll(c, pred, out);
  return out;
}

const root = process.argv[1];
const { store } = await import(pathToFileURL(path.join(root, "static/js/core/state.js")).href);
const { SystemMenuController } = await import(
  pathToFileURL(path.join(root, "static/js/ui/system_menu.js")).href
);
const { promptRestartAfterInstall, triggerBackendRestart } = await import(
  pathToFileURL(path.join(root, "static/js/ui/restart_manager.js")).href
);

store.applyBootstrap({
  version: "4.8.1",
  boot_id: "boot-old-1",
  plugin_summary: { restart_required: true },
  update_summary: { restart_required: false },
  workspaces: [],
  llm_providers: [],
  connections: [],
  logs: [],
});

// 1. 左上角系统菜单展示「重启后台服务」且在有待生效变更时提示「待生效」
const btn = byId.get("btn-menubar-home");
const menu = byId.get("menubar-apple-menu");
const ctrl = new SystemMenuController({ buttonEl: btn, menuEl: menu, isAuthorizedFn: () => true });
btn.click();
const menuItems = findAll(menu, (n) => n.attributes?.role === "menuitem");
const restartItem = menuItems.find((m) => collectText(m).join(" ").includes("重启后台服务"));
if (!restartItem) throw new Error("Missing 重启后台服务 menu item");
if (!collectText(restartItem).join(" ").includes("待生效")) {
  throw new Error("Expected 待生效 hint when restart_required=true");
}

// 2. 点击菜单项弹出确认框，点击「取消」不触发重启
restartItem.click();
const confirmTitle = byId.get("global-modal-title").textContent;
if (!confirmTitle.includes("重启后台服务")) {
  throw new Error("Expected restart confirm dialog, got: " + confirmTitle);
}
const cancelBtn = findAll(byId.get("global-modal-footer"), (n) => n.tagName === "BUTTON" && n.textContent === "取消")[0];
cancelBtn.click();
await new Promise((r) => setTimeout(r, 20));
if (restartCalls.length !== 0) throw new Error("Cancel should not trigger restart");

// 3. 测试 triggerBackendRestart 轮询旧 boot_id -> 断连 -> 新 boot_id 后自动无缓存重载
const res = await triggerBackendRestart({ reason: "system_menu", pollIntervalMs: 10, timeoutMs: 2000 });
if (!res.ok || res.bootId !== "boot-new-2") {
  throw new Error("Expected restart to detect boot-new-2, got: " + JSON.stringify(res));
}
if (restartCalls.length !== 1 || restartCalls[0].reason !== "system_menu") {
  throw new Error("Unexpected restart calls: " + JSON.stringify(restartCalls));
}
if (!reloadedUrls.length || !reloadedUrls[0].includes("_reload=")) {
  throw new Error("Expected hard reload with _reload param, got: " + JSON.stringify(reloadedUrls));
}

// 4. 验证安装插件包后的提示重启对话框（「稍后重启」返回 false）
const pluginPromptP = promptRestartAfterInstall({ kind: "plugin", itemLabel: "质检工具", version: "1.2.0" });
const plugBodyTxt = collectText(byId.get("global-modal-body")).join(" ");
if (!plugBodyTxt.includes("质检工具") || !plugBodyTxt.includes("v1.2.0")) {
  throw new Error("Plugin restart prompt missing label/version: " + plugBodyTxt);
}
const laterBtn = findAll(byId.get("global-modal-footer"), (n) => n.tagName === "BUTTON" && n.textContent === "稍后重启")[0];
laterBtn.click();
const plugPromptRes = await pluginPromptP;
if (plugPromptRes !== false) throw new Error("Expected false when clicking 稍后重启");

// 5. 验证安装更新包后的提示重启对话框（点击「立即重启后端」发起重启）
const updatePromptP = promptRestartAfterInstall({ kind: "update", itemLabel: "增量更新包", version: "4.8.1" });
const updTitle = byId.get("global-modal-title").textContent;
const updBodyTxt = collectText(byId.get("global-modal-body")).join(" ");
if (!updTitle.includes("更新包安装完成") || !updBodyTxt.includes("v4.8.1")) {
  throw new Error("Update restart prompt mismatch: " + updTitle + " / " + updBodyTxt);
}
const nowBtn = findAll(byId.get("global-modal-footer"), (n) => n.tagName === "BUTTON" && n.textContent === "立即重启后端")[0];
if (!nowBtn) throw new Error("Missing 立即重启后端 button");
nowBtn.click();
await new Promise((r) => setTimeout(r, 1500));
const updPromptRes = await updatePromptP;
if (updPromptRes !== true || restartCalls.length !== 2 || restartCalls[1].reason !== "update_installed") {
  throw new Error("Update immediate restart failed: " + JSON.stringify(restartCalls));
}

// 6. 验证「退出 Data.O.G」菜单项弹出确认框并触发 /api/platform/system/shutdown
btn.click();
const menuItems2 = findAll(menu, (n) => n.attributes?.role === "menuitem");
const quitItem = menuItems2.find((m) => collectText(m).join(" ").includes("退出 Data.O.G"));
if (!quitItem) throw new Error("Missing 退出 Data.O.G menu item");
quitItem.click();
const quitConfirmBtn = findAll(byId.get("global-modal-footer"), (n) => n.tagName === "BUTTON" && n.textContent === "安全退出")[0];
if (!quitConfirmBtn) throw new Error("Missing 安全退出 button");
quitConfirmBtn.click();
await new Promise((r) => setTimeout(r, 80));
if (shutdownCalls.length !== 1 || shutdownCalls[0].reason !== "system_menu_quit") {
  throw new Error("Unexpected shutdown calls: " + JSON.stringify(shutdownCalls));
}
const quitReceiptBody = collectText(byId.get("global-modal-body")).join(" ");
if (!quitReceiptBody.includes("已安全退出")) {
  throw new Error("Expected shutdown receipt modal, got: " + quitReceiptBody);
}

console.log("FRONTEND_RESTART_RUNTIME_OK");
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", node_script, project_root],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node 前端重启交互验证失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("FRONTEND_RESTART_RUNTIME_OK", proc.stdout)

    def test_05_browser_compat_prompts_original_wallpaper_and_installer_media(self) -> None:
        """验证浏览器建议与最低版本提示、原版高清壁纸、Web Manifest 与安装包壁纸/BGM 配置."""
        static_dir = resolve_static_dir()
        project_root = os.path.dirname(static_dir)

        # 1. 后端建议文案与最低版本常量
        self.assertEqual(
            BROWSER_RECOMMENDATION_NOTICE,
            "建议下载最新的 Chrome 或 FireFox 浏览器，使用旧版浏览器可能导致部分功能异常或 UI 界面错乱",
        )
        self.assertIn("Chrome 111+", BROWSER_MIN_VERSION_NOTICE)
        self.assertIn("FireFox 121+", BROWSER_MIN_VERSION_NOTICE)

        # 2. 原版默认桌面壁纸分辨率与体积核验（确保非低分辨率压缩图）
        wp_path = os.path.join(static_dir, "assets", "default_wallpaper.jpg")
        self.assertTrue(os.path.isfile(wp_path))
        with open(wp_path, "rb") as fh:
            wp_raw = fh.read()
        self.assertGreater(len(wp_raw), 2 * 1024 * 1024, "默认壁纸应保留原版高清大图而非压缩缩略图")
        self.assertTrue(wp_raw.startswith(b"\xff\xd8\xff"), "默认壁纸应为有效 JPEG 格式")
        # 解析 JPEG SOF0/SOF2 帧头校验真实宽高 >= 2400x1600
        i = 2
        wp_w = wp_h = 0
        while i + 9 < len(wp_raw):
            if wp_raw[i] != 0xFF:
                break
            marker = wp_raw[i + 1]
            if marker in (0xC0, 0xC1, 0xC2):
                wp_h = int.from_bytes(wp_raw[i + 5 : i + 7], "big")
                wp_w = int.from_bytes(wp_raw[i + 7 : i + 9], "big")
                break
            seg_len = int.from_bytes(wp_raw[i + 2 : i + 4], "big")
            i += 2 + seg_len
        self.assertGreaterEqual(wp_w, 2400, f"原版壁纸宽度异常偏小: {wp_w}x{wp_h}")
        self.assertGreaterEqual(wp_h, 1600, f"原版壁纸高度异常偏小: {wp_w}x{wp_h}")

        # 3. Web App Manifest 核验
        manifest_path = os.path.join(static_dir, "manifest.webmanifest")
        self.assertTrue(os.path.isfile(manifest_path))
        with open(manifest_path, encoding="utf-8") as fh:
            manifest = json.load(fh)
        self.assertEqual(manifest["name"], "Data.O.G")
        self.assertEqual(manifest["display"], "standalone")
        self.assertTrue(any(ic.get("src") == "/favicon.ico" for ic in manifest.get("icons") or []))

        # 4. 安装包脚本 (UTF-8 BOM + 纯中文 + 欢迎页与作者联系 + 免权限 + 全屏壁纸 + 低音量 BGM) 与音频/语言资产
        iss_path = os.path.join(project_root, "installer", "DataOG.iss")
        with open(iss_path, "rb") as fh:
            iss_raw = fh.read()
        self.assertTrue(iss_raw.startswith(b"\xef\xbb\xbf"))
        iss_txt = iss_raw.decode("utf-8-sig")
        for token in (
            "PrivilegesRequired=lowest",
            "DisableWelcomePage=no",
            "ShowLanguageDialog=no",
            'Name: "chinesesimplified"',
            "欢迎安装 Data.O.G",
            "artxom",
            "131-6111-4561",
            "artxom@outlook.com",
            "卸载 Data.O.G",
            "InitWelcomeCards",
            "InitFullscreenWallpaperBackdrop",
            "BackdropForm.Position := poDesigned",
            "setup_wallpaper.bmp",
            "mciSendStringW",
            "BGM_LOW_VOLUME",
            "setup_bgm.mp3",
            "MusicBtnClick",
            BROWSER_RECOMMENDATION_NOTICE,
            "Chrome 111+ / FireFox 121+",
        ):
            self.assertIn(token, iss_txt, f"installer/DataOG.iss 缺少关键项: {token}")
        self.assertNotIn('Name: "english"', iss_txt, "纯中文安装包不应混入英文回退语言定义")

        isl_path = os.path.join(project_root, "installer", "ChineseSimplified.isl")
        with open(isl_path, "rb") as fh:
            isl_raw = fh.read()
        self.assertTrue(isl_raw.startswith(b"\xef\xbb\xbf"), "ChineseSimplified.isl 必须带 UTF-8 BOM")
        self.assertIn("LanguageName=简体中文", isl_raw.decode("utf-8-sig"))

        bgm_path = os.path.join(project_root, "installer", "assets", "morning_mood_cc0.mp3")
        lic_path = os.path.join(project_root, "installer", "assets", "LICENSE_AUDIO.txt")
        self.assertTrue(os.path.isfile(bgm_path))
        self.assertTrue(os.path.isfile(lic_path))
        self.assertGreater(os.path.getsize(bgm_path), 500_000)

        import build_exe

        self.assertEqual(
            os.path.abspath(build_exe.resolve_installer_bgm_path(project_root)),
            os.path.abspath(bgm_path),
        )
        # 验证语言表过滤能按 Default.isl 自动剔除高版本扩展键并保持 UTF-8 BOM
        with tempfile.TemporaryDirectory() as tmp_isl:
            fake_iscc = os.path.join(tmp_isl, "ISCC.exe")
            open(fake_iscc, "wb").close()
            with open(os.path.join(tmp_isl, "Default.isl"), "w", encoding="utf-8") as fh:
                fh.write("[Messages]\nSetupAppTitle=Setup\nButtonNext=&Next >\n")
            staged_isl = build_exe.prepare_installer_language_file(fake_iscc, project_root, os.path.join(tmp_isl, "out"))
            with open(staged_isl, "rb") as fh:
                staged_raw = fh.read()
            self.assertTrue(staged_raw.startswith(b"\xef\xbb\xbf"))
            staged_txt = staged_raw.decode("utf-8-sig")
            self.assertIn("SetupAppTitle=", staged_txt)
            self.assertIn("ButtonNext=", staged_txt)
            self.assertNotIn("SetupWindowTitle=", staged_txt)

        # 验证 build_exe 使用 --noconsole 原生无黑框子系统，且 PowerShell DrawImage 使用匹配的 RectangleF 重载
        with open(os.path.join(project_root, "build_exe.py"), encoding="utf-8") as fh:
            build_src = fh.read()
        self.assertIn('"--noconsole"', build_src)
        self.assertIn("System.Drawing.RectangleF(0.0, 0.0", build_src)

        # 验证老底座控制台隐藏守卫（测试态/非 Windows 不误隐藏）
        self.assertFalse(should_auto_hide_windows_console(force=False, os_name="nt", frozen=True))
        self.assertTrue(should_auto_hide_windows_console(force=True, os_name="nt", frozen=True))
        self.assertFalse(should_auto_hide_windows_console(force=True, os_name="posix", frozen=True))

        # 5. 前端 browser_compat.js 零 XSS/零逆向依赖 + Node.js 逻辑回归
        bc_path = os.path.join(static_dir, "js", "ui", "browser_compat.js")
        with open(bc_path, encoding="utf-8") as fh:
            bc_src = fh.read()
        self.assertIsNone(
            re.search(
                r"\.\s*(?:innerHTML|outerHTML|insertAdjacentHTML)\b|\bwindow\.(?:alert|confirm|prompt)\s*\(",
                bc_src,
            )
        )
        self.assertIsNone(re.search(r"""from\s+["']\.\./(?:api|views|apps)/""", bc_src))

        if getattr(sys, "frozen", False) or not shutil.which("node"):
            return

        node_script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

class MockNode {
  constructor(tag, ns = null) {
    this.tagName = String(tag || "").toUpperCase();
    this.ns = ns;
    this.children = [];
    this.attributes = {};
    this.className = "";
    this.textContent = "";
    this.style = {};
    this.dataset = {};
  }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  appendChild(c) { if (c) this.children.push(c); return c; }
}
globalThis.Node = MockNode;
globalThis.document = {
  createElement: (tag) => new MockNode(tag),
  createElementNS: (ns, tag) => new MockNode(tag, ns),
  createTextNode: (txt) => ({ textContent: String(txt) }),
};
function collectText(node, out = []) {
  if (!node) return out;
  if (typeof node.textContent === "string" && node.textContent) out.push(node.textContent);
  for (const c of node.children || []) collectText(c, out);
  return out;
}

const root = process.argv[1];
const mod = await import(pathToFileURL(path.join(root, "static/js/ui/browser_compat.js")).href);

const okAll = () => true;
const cNew = mod.detectBrowserCompatibility("Mozilla/5.0 Chrome/131.0.0.0 Safari/537.36", okAll);
if (cNew.engine !== "chrome" || cNew.version !== 131 || cNew.outdated) throw new Error("Chrome 131 should be supported");

const cOld = mod.detectBrowserCompatibility("Mozilla/5.0 Chrome/109.0.0.0 Safari/537.36", okAll);
if (cOld.engine !== "chrome" || !cOld.outdated) throw new Error("Chrome 109 should be outdated");

const fNew = mod.detectBrowserCompatibility("Mozilla/5.0 Gecko/20100101 Firefox/128.0", okAll);
if (fNew.engine !== "firefox" || fNew.version !== 128 || fNew.outdated) throw new Error("Firefox 128 should be supported");

const fOld = mod.detectBrowserCompatibility("Mozilla/5.0 Gecko/20100101 Firefox/115.0", okAll);
if (fOld.engine !== "firefox" || !fOld.outdated) throw new Error("Firefox 115 should be outdated");

const eOld = mod.detectBrowserCompatibility("Mozilla/5.0 Chrome/108.0.0.0 Safari/537.36 Edg/108.0.0.0", okAll);
if (eOld.engine !== "edge" || !eOld.outdated) throw new Error("Edge 108 should be outdated");

const banner = mod.createBrowserAdviceBanner(fOld);
const txt = collectText(banner).join(" ");
if (!txt.includes(mod.BROWSER_ADVICE_TEXT) || !txt.includes("Chrome 111+") || !txt.includes("FireFox 121+")) {
  throw new Error("Banner missing advice or version text: " + txt);
}
if (!banner.className.includes("is-outdated")) throw new Error("Expected is-outdated class");

console.log("BROWSER_COMPAT_OK");
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", node_script, project_root],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, f"Node browser_compat 验证失败:\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("BROWSER_COMPAT_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
