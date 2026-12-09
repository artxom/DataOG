"""Wiki 录制工作台跨平台路径与浏览器定位器（零个人路径硬编码）."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Optional

STUDIO_DIR = Path(__file__).resolve().parent
REPO_ROOT = STUDIO_DIR.parent.parent
WIKI_DIR = REPO_ROOT / "wiki"
WIKI_MEDIA = WIKI_DIR / "media"
DEMO_FILES_DIR = STUDIO_DIR / "demo_files"
MANIFESTS_DIR = STUDIO_DIR / "manifests"
CHAPTER_MAP_PATH = STUDIO_DIR / "chapter_map.json"
STUDIO_STATE_PATH = STUDIO_DIR / "studio_state.json"

BASE_URL = os.environ.get("DATAOG_WIKI_BASE_URL", "http://127.0.0.1:18088").rstrip("/")
MOCK_LLM_PORT = int(os.environ.get("DATAOG_WIKI_MOCK_LLM_PORT", "18099"))


def get_work_root(subdir: str = "") -> Path:
    """返回隔离在仓库外部的临时渲染目录（默认系统临时目录，可用 DATAOG_WIKI_WORK_DIR 覆盖）."""
    env_dir = (os.environ.get("DATAOG_WIKI_WORK_DIR") or "").strip()
    base = Path(env_dir) if env_dir else (Path(tempfile.gettempdir()) / "dataog_wiki_studio_work")
    target = base / subdir if subdir else base
    target.mkdir(parents=True, exist_ok=True)
    return target


def find_chromium_executable() -> Optional[str]:
    """自动探测本机 Edge / Chrome 可执行文件（可用 DATAOG_WIKI_BROWSER 覆盖；返回 None 时回退 Playwright 内置 Chromium）."""
    env_bin = (os.environ.get("DATAOG_WIKI_BROWSER") or "").strip()
    if env_bin and os.path.isfile(env_bin):
        return env_bin

    candidates = [
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    ]
    for cand in candidates:
        if os.path.isfile(cand):
            return cand

    for cmd in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(cmd)
        if found:
            return found
    return None
