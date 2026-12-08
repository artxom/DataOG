"""Data.O.G 桌面运行时集成中枢 (desktop_runtime).

职责：
1. 首次打开自动创建桌面快捷方式（Windows `.lnk` / macOS `.command` / Linux `.desktop`），
   状态落盘于私有 `app_meta`（仅尝试一次，不覆盖已有快捷方式，不触碰测试/沙箱环境）；
2. 默认以工作区全屏独立应用窗口打开（Chromium `--app=` 铺满工作区，仅保留底部 Windows 任务栏或 macOS Dock 栏，无 Chromium 时平稳回退系统默认浏览器）；
3. 后台安全重启控制器 (`ServerRuntimeController`)、原端口等待释放与跨平台进程自重启（POSIX `os.execve` / Windows 控制台继承 `Popen`）。
"""

from __future__ import annotations

import ctypes
import datetime
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from core.platform.storage_paths import _apply_hidden_dir_attrs

DESKTOP_SHORTCUT_META_KEY = "desktop_shortcut_initialized_v1"
_CREATE_NO_WINDOW = 0x08000000
_SW_MAXIMIZE = 3
_STARTF_USESHOWWINDOW = 0x00000001
_SPI_GETWORKAREA = 0x0030
_CSIDL_DESKTOPDIRECTORY = 0x0010


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_project_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# =========================================================================
# 1. 首次启动自动创建桌面快捷方式
# =========================================================================


def should_skip_auto_shortcut(*, force: bool = False) -> bool:
    """判断当前运行环境是否应跳过自动创建桌面快捷方式."""
    if force:
        return False
    if "unittest" in sys.modules or "pytest" in sys.modules:
        return True
    if "--test" in sys.argv or "--smoke-test" in sys.argv:
        return True
    if bool((os.environ.get("DATAOG_HOME") or "").strip()):
        return True
    if (os.environ.get("DATAOG_SKIP_SHORTCUT") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    ):
        return True
    if (os.environ.get("DATAOG_RESTARTED") or "").strip() == "1":
        return True
    return False


def resolve_desktop_dir(
    *,
    os_name: Optional[str] = None,
    platform_name: Optional[str] = None,
) -> Optional[str]:
    """解析当前用户真实桌面目录（Windows 兼容 OneDrive / 重定向桌面）."""
    eff_os = os.name if os_name is None else os_name
    _ = platform_name

    if eff_os == "nt":
        try:
            buf = ctypes.create_unicode_buffer(260)
            shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]
            hr = shell32.SHGetFolderPathW(0, _CSIDL_DESKTOPDIRECTORY, 0, 0, buf)
            if hr == 0 and buf.value and os.path.isdir(buf.value):
                return os.path.abspath(buf.value)
        except Exception:
            pass

    fallback = os.path.join(os.path.expanduser("~"), "Desktop")
    if os.path.isdir(fallback):
        return os.path.abspath(fallback)
    return None


def resolve_launch_target(
    *,
    project_root: Optional[str] = None,
    frozen: Optional[bool] = None,
    executable: Optional[str] = None,
    os_name: Optional[str] = None,
) -> Dict[str, str]:
    """解析快捷方式指向的程序目标、参数、工作目录与图标位置."""
    eff_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
    eff_exe = os.path.abspath(executable or sys.executable)
    eff_os = os.name if os_name is None else os_name

    if eff_frozen:
        workdir = os.path.dirname(eff_exe)
        icon = f"{eff_exe},0" if eff_os == "nt" else ""
        return {
            "target": eff_exe,
            "args": "",
            "app_script": "",
            "workdir": workdir,
            "icon": icon,
        }

    proj_root = os.path.abspath(project_root or _default_project_root())
    app_py = os.path.join(proj_root, "app.py")
    ico_path = os.path.join(proj_root, "static", "dataog.ico")
    icon = f"{ico_path},0" if (eff_os == "nt" and os.path.isfile(ico_path)) else ""
    return {
        "target": eff_exe,
        "args": f'"{app_py}"',
        "app_script": app_py,
        "workdir": proj_root,
        "icon": icon,
    }


def _find_windows_powershell() -> Optional[str]:
    for cand in ("powershell", "powershell.exe"):
        found = shutil.which(cand)
        if found:
            return found
    sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
    default_ps = os.path.join(
        sys_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
    )
    if os.path.isfile(default_ps):
        return default_ps
    return shutil.which("pwsh")


def create_desktop_shortcut(
    *,
    desktop_dir: Optional[str] = None,
    project_root: Optional[str] = None,
    os_name: Optional[str] = None,
    platform_name: Optional[str] = None,
    frozen: Optional[bool] = None,
    executable: Optional[str] = None,
) -> Dict[str, Any]:
    """在当前操作系统桌面创建 Data.O.G 启动快捷方式（若已存在则不覆盖）."""
    eff_os = os.name if os_name is None else os_name
    eff_plat = sys.platform if platform_name is None else platform_name
    eff_desktop = (
        os.path.abspath(desktop_dir)
        if desktop_dir
        else resolve_desktop_dir(os_name=eff_os, platform_name=eff_plat)
    )
    if not eff_desktop or not os.path.isdir(eff_desktop):
        return {
            "ok": False,
            "created": False,
            "already_exists": False,
            "shortcut_name": "",
            "error": "未检测到可用的桌面目录",
        }

    launch = resolve_launch_target(
        project_root=project_root,
        frozen=frozen,
        executable=executable,
        os_name=eff_os,
    )

    if eff_os == "nt":
        shortcut_name = "Data.O.G.lnk"
        lnk_path = os.path.join(eff_desktop, shortcut_name)
        if os.path.exists(lnk_path):
            return {
                "ok": True,
                "created": False,
                "already_exists": True,
                "shortcut_name": shortcut_name,
            }
        ps_exe = _find_windows_powershell()
        if not ps_exe:
            return {
                "ok": False,
                "created": False,
                "already_exists": False,
                "shortcut_name": shortcut_name,
                "error": "未找到 PowerShell 执行环境",
            }
        ps_script = (
            "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:DATAOG_LNK_PATH); "
            "$s.TargetPath = $env:DATAOG_LNK_TARGET; "
            "if ($env:DATAOG_LNK_ARGS) { $s.Arguments = $env:DATAOG_LNK_ARGS }; "
            "$s.WorkingDirectory = $env:DATAOG_LNK_WORKDIR; "
            "if ($env:DATAOG_LNK_ICON) { $s.IconLocation = $env:DATAOG_LNK_ICON }; "
            "$s.Description = $env:DATAOG_LNK_DESC; "
            "$s.Save()"
        )
        env = os.environ.copy()
        env["DATAOG_LNK_PATH"] = lnk_path
        env["DATAOG_LNK_TARGET"] = launch["target"]
        env["DATAOG_LNK_ARGS"] = launch["args"]
        env["DATAOG_LNK_WORKDIR"] = launch["workdir"]
        env["DATAOG_LNK_ICON"] = launch["icon"]
        env["DATAOG_LNK_DESC"] = "Data.O.G 数据工程与治理一体化工作台"

        kwargs: Dict[str, Any] = {
            "env": env,
            "capture_output": True,
            "timeout": 10,
            "check": False,
        }
        if os.name == "nt":
            kwargs["creationflags"] = _CREATE_NO_WINDOW
        proc = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-Command", ps_script],
            **kwargs,
        )
        created = proc.returncode == 0 and os.path.isfile(lnk_path)
        return {
            "ok": created,
            "created": created,
            "already_exists": False,
            "shortcut_name": shortcut_name,
            "error": "" if created else f"PowerShell 退出码 {proc.returncode}",
        }

    if eff_plat == "darwin":
        shortcut_name = "Data.O.G.command"
        cmd_path = os.path.join(eff_desktop, shortcut_name)
        if os.path.exists(cmd_path):
            return {
                "ok": True,
                "created": False,
                "already_exists": True,
                "shortcut_name": shortcut_name,
            }
        exec_parts = [shlex.quote(launch["target"])]
        if launch["app_script"]:
            exec_parts.append(shlex.quote(launch["app_script"]))
        script_body = (
            "#!/usr/bin/env bash\n"
            f"cd {shlex.quote(launch['workdir'])} || exit 1\n"
            f"exec {' '.join(exec_parts)} \"$@\"\n"
        )
        with open(cmd_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(script_body)
        os.chmod(cmd_path, 0o755)
        return {
            "ok": True,
            "created": True,
            "already_exists": False,
            "shortcut_name": shortcut_name,
        }

    # Linux / 其他 POSIX 桌面 (.desktop)
    shortcut_name = "Data.O.G.desktop"
    desktop_file = os.path.join(eff_desktop, shortcut_name)
    if os.path.exists(desktop_file):
        return {
            "ok": True,
            "created": False,
            "already_exists": True,
            "shortcut_name": shortcut_name,
        }
    exec_cmd = (
        f'{shlex.quote(launch["target"])} {shlex.quote(launch["app_script"])}'
        if launch["app_script"]
        else shlex.quote(launch["target"])
    )
    entry_text = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Data.O.G\n"
        "Comment=Data.O.G 数据工程与治理一体化工作台\n"
        f"Exec={exec_cmd}\n"
        f"Path={launch['workdir']}\n"
        "Terminal=true\n"
    )
    with open(desktop_file, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(entry_text)
    os.chmod(desktop_file, 0o755)
    return {
        "ok": True,
        "created": True,
        "already_exists": False,
        "shortcut_name": shortcut_name,
    }


def ensure_first_launch_desktop_shortcut(
    store: Any,
    *,
    app_version: str = "",
    desktop_dir: Optional[str] = None,
    force: bool = False,
    os_name: Optional[str] = None,
    platform_name: Optional[str] = None,
    project_root: Optional[str] = None,
    frozen: Optional[bool] = None,
    executable: Optional[str] = None,
) -> Dict[str, Any]:
    """首次打开 Data.O.G 时幂等创建桌面快捷方式，并通过私有 app_meta 确保只尝试一次."""
    if should_skip_auto_shortcut(force=force):
        return {"skipped": True, "reason": "runtime_guarded", "created": False}

    try:
        existing = store.get_meta(DESKTOP_SHORTCUT_META_KEY)
        if isinstance(existing, dict) and existing.get("attempted"):
            return {"skipped": True, "reason": "already_initialized", "created": False}
    except Exception:
        pass

    eff_plat = sys.platform if platform_name is None else platform_name
    try:
        res = create_desktop_shortcut(
            desktop_dir=desktop_dir,
            project_root=project_root,
            os_name=os_name,
            platform_name=platform_name,
            frozen=frozen,
            executable=executable,
        )
    except Exception as exc:
        res = {
            "ok": False,
            "created": False,
            "already_exists": False,
            "shortcut_name": "",
            "error": type(exc).__name__,
        }

    meta_record = {
        "attempted": True,
        "created": bool(res.get("created")),
        "already_exists": bool(res.get("already_exists")),
        "shortcut_name": str(res.get("shortcut_name") or ""),
        "platform": str(eff_plat),
        "version": str(app_version or ""),
        "at": _utc_now_iso(),
    }
    try:
        store.save_meta(DESKTOP_SHORTCUT_META_KEY, meta_record)
    except Exception:
        pass

    return {**res, "skipped": False}


# =========================================================================
# 2. 工作区全屏应用窗口启动器（保留底部 Windows 任务栏或 macOS Dock 栏）
# =========================================================================


class _WinRect(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


def get_screen_work_area(
    *,
    os_name: Optional[str] = None,
    platform_name: Optional[str] = None,
) -> Optional[Tuple[int, int, int, int]]:
    """获取主显示器可用工作区 (x, y, width, height)，自动排除 Windows 任务栏或 macOS 菜单栏与 Dock 栏."""
    eff_os = os.name if os_name is None else os_name
    eff_plat = sys.platform if platform_name is None else platform_name

    if eff_os == "nt":
        try:
            rect = _WinRect()
            ok = ctypes.windll.user32.SystemParametersInfoW(  # type: ignore[attr-defined]
                _SPI_GETWORKAREA, 0, ctypes.byref(rect), 0
            )
            if ok:
                w = int(rect.right - rect.left)
                h = int(rect.bottom - rect.top)
                if w > 0 and h > 0:
                    return (int(rect.left), int(rect.top), w, h)
        except Exception:
            return None
        return None

    if eff_plat == "darwin":
        try:
            jxa = (
                'ObjC.import("AppKit"); '
                "var s = $.NSScreen.mainScreen; "
                "var f = s.visibleFrame; "
                "var full = s.frame; "
                "[Math.round(f.origin.x), "
                "Math.round(full.size.height - f.origin.y - f.size.height), "
                "Math.round(f.size.width), "
                "Math.round(f.size.height)].join(',')"
            )
            proc = subprocess.run(
                ["osascript", "-l", "JavaScript", "-e", jxa],
                capture_output=True,
                text=True,
                timeout=2.5,
                check=False,
            )
            if proc.returncode == 0:
                parts = [p.strip() for p in (proc.stdout or "").strip().split(",")]
                if len(parts) == 4:
                    x, y, w, h = (int(p) for p in parts)
                    if w > 0 and h > 0:
                        return (x, y, w, h)
        except Exception:
            return None
        return None

    return None


def _windows_default_browser_progid() -> str:
    if os.name != "nt":
        return ""
    try:
        import winreg  # type: ignore[import-not-found]

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\http\UserChoice",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "ProgId")
            return str(val or "")
    except Exception:
        return ""


def find_chromium_app_browser(
    *,
    os_name: Optional[str] = None,
    platform_name: Optional[str] = None,
) -> Optional[str]:
    """按优先级查找支持 `--app=` 独立窗口模式的 Chromium 系浏览器 (Edge / Chrome / Chromium / Brave)."""
    eff_os = os.name if os_name is None else os_name
    eff_plat = sys.platform if platform_name is None else platform_name

    if eff_os == "nt":
        pf = os.environ.get("ProgramFiles") or r"C:\Program Files"
        pf86 = os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"
        local_app = os.environ.get("LOCALAPPDATA") or ""

        chrome_cands = [
            os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(local_app, "Google", "Chrome", "Application", "chrome.exe") if local_app else "",
            shutil.which("chrome") or "",
        ]
        edge_cands = [
            os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(local_app, "Microsoft", "Edge", "Application", "msedge.exe") if local_app else "",
            shutil.which("msedge") or "",
        ]
        other_cands = [
            os.path.join(pf, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
            os.path.join(local_app, "BraveSoftware", "Brave-Browser", "Application", "brave.exe") if local_app else "",
            shutil.which("brave") or "",
            shutil.which("chromium") or "",
        ]

        prog_id = _windows_default_browser_progid().lower()
        ordered = (
            chrome_cands + edge_cands + other_cands
            if prog_id.startswith("chrome")
            else edge_cands + chrome_cands + other_cands
        )
        for cand in ordered:
            if cand and os.path.isfile(cand):
                return cand
        return None

    if eff_plat == "darwin":
        home_apps = os.path.join(os.path.expanduser("~"), "Applications")
        app_rel_paths = (
            os.path.join("Google Chrome.app", "Contents", "MacOS", "Google Chrome"),
            os.path.join("Microsoft Edge.app", "Contents", "MacOS", "Microsoft Edge"),
            os.path.join("Chromium.app", "Contents", "MacOS", "Chromium"),
            os.path.join("Brave Browser.app", "Contents", "MacOS", "Brave Browser"),
        )
        for base in ("/Applications", home_apps):
            for rel in app_rel_paths:
                cand = os.path.join(base, rel)
                if os.path.isfile(cand) and os.access(cand, os.X_OK):
                    return cand
        return None

    for bin_name in (
        "google-chrome",
        "google-chrome-stable",
        "microsoft-edge",
        "chromium",
        "chromium-browser",
        "brave-browser",
    ):
        found = shutil.which(bin_name)
        if found:
            return found
    return None


def _prepare_chromium_profile_placement(
    profile_dir: str,
    work_area: Optional[Tuple[int, int, int, int]],
) -> None:
    """在独立应用浏览器 Profile 未被锁定时，将窗口尺寸预置为工作区全屏，确保二次启动也始终铺满工作区."""
    if not profile_dir or not work_area:
        return
    x, y, w, h = work_area
    if w <= 0 or h <= 0:
        return
    # 若该 profile 正由运行中的浏览器持有锁，避免并发改写 Preferences
    for lock_name in ("SingletonLock", "lockfile"):
        if os.path.lexists(os.path.join(profile_dir, lock_name)):
            return
    prefs_path = os.path.join(profile_dir, "Default", "Preferences")
    if not os.path.isfile(prefs_path):
        return
    try:
        with open(prefs_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return
        browser_obj = data.setdefault("browser", {})
        if isinstance(browser_obj, dict):
            browser_obj["window_placement"] = {
                "bottom": y + h,
                "left": x,
                "maximized": True,
                "right": x + w,
                "top": y,
                "work_area_bottom": y + h,
                "work_area_left": x,
                "work_area_right": x + w,
                "work_area_top": y,
            }
        prof_obj = data.setdefault("profile", {})
        if isinstance(prof_obj, dict):
            prof_obj["exit_type"] = "Normal"
            prof_obj["exited_cleanly"] = True
        tmp_path = f"{prefs_path}.tmp_{os.getpid()}"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp_path, prefs_path)
    except Exception:
        pass


def build_browser_launch_command(
    url: str,
    *,
    browser_exe: str,
    profile_dir: str,
    work_area: Optional[Tuple[int, int, int, int]] = None,
    os_name: Optional[str] = None,
    platform_name: Optional[str] = None,
) -> List[str]:
    """构造 Chromium 独立工作区全屏应用窗口启动命令."""
    eff_os = os.name if os_name is None else os_name
    eff_plat = sys.platform if platform_name is None else platform_name

    cmd: List[str] = [
        browser_exe,
        f"--app={url}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-session-crashed-bubble",
    ]
    if eff_os == "nt" or eff_plat.startswith("linux"):
        cmd.append("--start-maximized")
    if work_area:
        x, y, w, h = work_area
        if w > 0 and h > 0:
            cmd.append(f"--window-position={x},{y}")
            cmd.append(f"--window-size={w},{h}")
    return cmd


def open_workbench_maximized(
    url: str,
    *,
    profile_dir: str = "",
) -> Dict[str, Any]:
    """以工作区全屏独立窗口打开工作台（仅保留底部 Windows 任务栏或 macOS Dock 栏），失败则平稳回退 webbrowser."""
    browser_exe = find_chromium_app_browser()
    if browser_exe and profile_dir:
        try:
            os.makedirs(profile_dir, exist_ok=True)
            _apply_hidden_dir_attrs(profile_dir)
            work_area = get_screen_work_area()
            _prepare_chromium_profile_placement(profile_dir, work_area)
            cmd = build_browser_launch_command(
                url,
                browser_exe=browser_exe,
                profile_dir=profile_dir,
                work_area=work_area,
            )
            popen_kwargs: Dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "close_fds": True,
            }
            if os.name == "nt":
                si = subprocess.STARTUPINFO()  # type: ignore[attr-defined]
                si.dwFlags |= _STARTF_USESHOWWINDOW
                si.wShowWindow = _SW_MAXIMIZE
                popen_kwargs["startupinfo"] = si
            subprocess.Popen(cmd, **popen_kwargs)
            return {"mode": "chromium_app", "launched": True}
        except Exception:
            pass

    try:
        webbrowser.open(url)
        return {"mode": "webbrowser_fallback", "launched": True}
    except Exception:
        return {"mode": "webbrowser_fallback", "launched": False}


def wait_port_ready_and_open_browser(
    host: str,
    port: int,
    url: str,
    *,
    profile_dir: str = "",
    timeout_sec: float = 12.0,
) -> None:
    """等待本地 HTTP 监听端口就绪后立即打开工作区全屏应用窗口."""
    deadline = time.monotonic() + max(1.0, float(timeout_sec))
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, int(port)), timeout=0.2):
                break
        except OSError:
            time.sleep(0.12)
    open_workbench_maximized(url, profile_dir=profile_dir)


# =========================================================================
# 3. 后台安全重启控制器与原端口接管
# =========================================================================


def build_restart_command(
    *,
    port: int,
    dev_plugins: Sequence[str] = (),
    app_entry_script: str = "",
    frozen: Optional[bool] = None,
    executable: Optional[str] = None,
) -> List[str]:
    """构造后台自重启命令（保留原端口与 --dev-plugin，附加 --no-browser 与 --restart-wait-port）."""
    eff_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
    eff_exe = os.path.abspath(executable or sys.executable)

    if eff_frozen:
        return [
            eff_exe,
            "--port",
            str(int(port)),
            "--no-browser",
            "--restart-wait-port",
        ]

    entry = os.path.abspath(
        app_entry_script or os.path.join(_default_project_root(), "app.py")
    )
    cmd = [
        eff_exe,
        entry,
        "--port",
        str(int(port)),
        "--no-browser",
        "--restart-wait-port",
    ]
    for plugin_dir in dev_plugins or ():
        p = str(plugin_dir or "").strip()
        if p:
            cmd.extend(["--dev-plugin", p])
    return cmd


def wait_for_port_available(
    host: str,
    port: int,
    *,
    timeout_sec: float = 10.0,
    poll_interval: float = 0.15,
) -> bool:
    """重启后短暂等待原端口释放，确保新进程尽可能绑定回原端口以供前端无缝重连."""
    deadline = time.monotonic() + max(0.2, float(timeout_sec))
    while True:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, int(port)))
                return True
            except OSError:
                pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(max(0.02, float(poll_interval)))


class ServerRuntimeController:
    """管理本地 Uvicorn 服务的优雅退出与自重启状态."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 18080,
        dev_plugins: Sequence[str] = (),
        app_entry_script: str = "",
        server: Any = None,
        on_restart_callback: Optional[Callable[[], None]] = None,
    ) -> None:
        self.host = str(host or "127.0.0.1")
        self.port = int(port)
        self.dev_plugins = [str(p) for p in (dev_plugins or ()) if str(p or "").strip()]
        self.app_entry_script = str(app_entry_script or "")
        self.server = server
        self.on_restart_callback = on_restart_callback
        self._lock = threading.Lock()
        self.restart_requested: bool = False
        self.restart_reason: str = ""

    def request_restart(
        self,
        *,
        reason: str = "",
        delay_sec: float = 0.25,
    ) -> Dict[str, Any]:
        """线程安全、幂等地触发后台优雅退出并标记需要重新拉起进程."""
        with self._lock:
            if self.restart_requested:
                return {"accepted": True, "already_restarting": True}
            self.restart_requested = True
            self.restart_reason = str(reason or "").strip()[:120]

        timer = threading.Timer(max(0.0, float(delay_sec)), self._trigger_shutdown)
        timer.daemon = True
        timer.start()
        return {"accepted": True, "already_restarting": False}

    def _trigger_shutdown(self) -> None:
        if self.on_restart_callback is not None:
            try:
                self.on_restart_callback()
            except Exception:
                pass
            return
        if self.server is not None:
            try:
                self.server.should_exit = True
            except Exception:
                pass

            def _force_exit_fallback() -> None:
                try:
                    if self.server is not None and not getattr(self.server, "force_exit", False):
                        self.server.force_exit = True
                except Exception:
                    pass

            guard = threading.Timer(6.0, _force_exit_fallback)
            guard.daemon = True
            guard.start()


def execute_process_restart(cmd: Sequence[str]) -> None:
    """在旧服务完全释放端口与数据库句柄后重新拉起 Data.O.G 进程."""
    argv = [str(c) for c in cmd]
    if not argv:
        raise ValueError("重启命令不能为空")

    child_env = os.environ.copy()
    child_env["DATAOG_RESTARTED"] = "1"
    child_env.pop("_MEIPASS2", None)

    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None:
                stream.flush()
        except Exception:
            pass

    if os.name == "nt":
        subprocess.Popen(argv, env=child_env, close_fds=True)
        return

    os.execve(argv[0], argv, child_env)
