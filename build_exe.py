"""DataOG Windows 独立可执行程序 (DataOG.exe) 自动化打包脚本.

通过 Python 直接调用 PyInstaller API，避免 Windows .bat 批处理文件因换行符 (CRLF/LF)、
多行转义符 (^) 或 GBK/UTF-8 编码差异导致打包参数丢失或构建出闪退程序。
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple
import unittest
import urllib.request
import zipfile


def _ensure_utf8_stdio() -> None:
    """确保在 Windows GitHub Actions (cp1252) 或 GBK 控制台中输出中文提示与测试日志不触发 UnicodeEncodeError."""
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


_ensure_utf8_stdio()
_ORIG_RMTREE = shutil.rmtree

BUNDLED_SVN_VERSION = "1.15.0"
BUNDLED_SVN_ARCHIVE_NAME = "Apache-Subversion-1.15.0-x64.zip"
BUNDLED_SVN_DOWNLOAD_URL = "https://www.visualsvn.com/files/Apache-Subversion-1.15.0-x64.zip"
BUNDLED_SVN_ZIP_SHA256 = "98bb798dd6c70cc875b9bdacd600594351cf88f0a39a831a5055df061c871bb5"
BUNDLED_SVN_REQUIRED_BINARIES = frozenset(
    {
        "svn.exe",
        "libapr-1.dll",
        "libaprutil-1.dll",
        "libsvn_client-1.dll",
        "libsvn_delta-1.dll",
        "libsvn_diff-1.dll",
        "libsvn_fs-1.dll",
        "libsvn_fs_fs-1.dll",
        "libsvn_fs_util-1.dll",
        "libsvn_fs_x-1.dll",
        "libsvn_ra-1.dll",
        "libsvn_ra_local-1.dll",
        "libsvn_ra_serf-1.dll",
        "libsvn_ra_svn-1.dll",
        "libsvn_repos-1.dll",
        "libsvn_subr-1.dll",
        "libsvn_wc-1.dll",
        "vcruntime140.dll",
    }
)


def extract_minimal_svn_from_zip_bytes(
    raw_zip: bytes,
    dest_dir: str,
    *,
    expected_sha256: Optional[str] = BUNDLED_SVN_ZIP_SHA256,
) -> Dict[str, Any]:
    """校验 SHA-256 后从官方 Apache-Subversion x64 ZIP 中白名单裁剪提取 svn.exe 必需 18 个二进制与 Licenses/ 声明."""
    if expected_sha256:
        actual_sha = hashlib.sha256(raw_zip).hexdigest().lower()
        if actual_sha != str(expected_sha256).strip().lower():
            raise ValueError(
                f"内置 SVN 归档 SHA-256 校验失败: 期望 {expected_sha256}，实际 {actual_sha}"
            )

    abs_dest = os.path.abspath(dest_dir)
    os.makedirs(abs_dest, exist_ok=True)
    lic_dest = os.path.join(abs_dest, "Licenses")

    extracted_bins: set[str] = set()
    extracted_licenses: List[str] = []
    total_bytes = 0

    with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            raw_name = info.filename.replace("\\", "/").lstrip("/")
            if not raw_name or ":" in raw_name:
                continue
            parts = [p for p in raw_name.split("/") if p]
            if not parts or any(p in (".", "..") for p in parts):
                continue

            if len(parts) == 2 and parts[0].lower() == "bin":
                fname = parts[1]
                low_fname = fname.lower()
                if low_fname not in BUNDLED_SVN_REQUIRED_BINARIES:
                    continue
                target_path = os.path.abspath(os.path.join(abs_dest, fname))
                if os.path.dirname(target_path) != abs_dest:
                    continue
                data = zf.read(info)
                with open(target_path, "wb") as fh:
                    fh.write(data)
                extracted_bins.add(low_fname)
                total_bytes += len(data)
            elif len(parts) == 2 and parts[0].lower() == "licenses":
                fname = parts[1]
                if not fname.lower().endswith(".txt"):
                    continue
                os.makedirs(lic_dest, exist_ok=True)
                target_path = os.path.abspath(os.path.join(lic_dest, fname))
                if os.path.dirname(target_path) != os.path.abspath(lic_dest):
                    continue
                data = zf.read(info)
                with open(target_path, "wb") as fh:
                    fh.write(data)
                extracted_licenses.append(fname)
                total_bytes += len(data)

    missing_bins = sorted(BUNDLED_SVN_REQUIRED_BINARIES - extracted_bins)
    if missing_bins:
        raise RuntimeError(f"内置 SVN 归档缺失必需二进制文件: {missing_bins}")
    if not extracted_licenses:
        raise RuntimeError("内置 SVN 归档缺失 Licenses/ 开源许可声明文件")

    return {
        "binary_count": len(extracted_bins),
        "license_count": len(extracted_licenses),
        "total_bytes": total_bytes,
        "svn_exe_path": os.path.join(abs_dest, "svn.exe"),
    }


def verify_bundled_svn_dir(
    svn_dir: str,
    *,
    run_exe_probe: Optional[bool] = None,
) -> Dict[str, Any]:
    """校验已落盘的精简内置 SVN 目录完整性，并在 Windows 上实测执行 svn.exe --version 核验 DLL 与协议模块."""
    abs_dir = os.path.abspath(svn_dir)
    if not os.path.isdir(abs_dir):
        raise RuntimeError(f"内置 SVN 目录不存在: {abs_dir}")

    existing_ci = {
        entry.lower(): os.path.join(abs_dir, entry)
        for entry in os.listdir(abs_dir)
        if os.path.isfile(os.path.join(abs_dir, entry))
    }
    missing: List[str] = []
    empty_files: List[str] = []
    total_bytes = 0
    for req in sorted(BUNDLED_SVN_REQUIRED_BINARIES):
        fpath = existing_ci.get(req)
        if not fpath:
            missing.append(req)
            continue
        sz = os.path.getsize(fpath)
        if sz <= 0:
            empty_files.append(req)
            continue
        total_bytes += sz
    if missing:
        raise RuntimeError(f"内置 SVN 目录缺失必需文件: {missing}")
    if empty_files:
        raise RuntimeError(f"内置 SVN 目录存在空文件: {empty_files}")

    lic_dir = os.path.join(abs_dir, "Licenses")
    if not os.path.isdir(lic_dir):
        raise RuntimeError("内置 SVN 目录缺失 Licenses/ 开源许可目录")
    lic_files = [
        f
        for f in os.listdir(lic_dir)
        if f.lower().endswith(".txt") and os.path.isfile(os.path.join(lic_dir, f))
    ]
    if not lic_files:
        raise RuntimeError("内置 SVN Licenses/ 目录中未找到开源许可声明文件")
    for lf in lic_files:
        total_bytes += os.path.getsize(os.path.join(lic_dir, lf))
    if not any(f.lower() == "apache subversion license.txt" for f in lic_files):
        raise RuntimeError("内置 SVN Licenses/ 目录缺失 Apache Subversion License.txt")

    ver_text = ""
    eff_probe = (os.name == "nt") if run_exe_probe is None else bool(run_exe_probe)
    if eff_probe:
        svn_exe = existing_ci["svn.exe"]
        proc_q = subprocess.run(
            [svn_exe, "--version", "--quiet"],
            cwd=abs_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if proc_q.returncode != 0 or not (proc_q.stdout or "").strip():
            raise RuntimeError(
                f"内置 svn.exe --version --quiet 探活失败 (exit={proc_q.returncode}): {proc_q.stderr or proc_q.stdout}"
            )
        ver_text = (proc_q.stdout or "").strip().splitlines()[0].strip()

        proc_full = subprocess.run(
            [svn_exe, "--version"],
            cwd=abs_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if proc_full.returncode != 0:
            raise RuntimeError(
                f"内置 svn.exe --version 探活失败 (exit={proc_full.returncode}): {proc_full.stderr or proc_full.stdout}"
            )
        full_out = (proc_full.stdout or "").lower()
        for mod_token in ("ra_serf", "ra_svn", "ra_local"):
            if mod_token not in full_out:
                raise RuntimeError(f"内置 svn.exe 缺少必需协议模块 {mod_token}")

    return {
        "ok": True,
        "version": ver_text,
        "binary_count": len(BUNDLED_SVN_REQUIRED_BINARIES),
        "license_count": len(lic_files),
        "total_bytes": total_bytes,
    }


def stage_bundled_wiki(project_dir: str, dist_bundle_dir: str) -> Optional[Dict[str, Any]]:
    """将离线功能演示手册 (wiki/) 独立落盘至发行包根目录 dist/DataOG/wiki/，同时支持软件内菜单打开与离线直开."""
    wiki_src = os.path.join(project_dir, "wiki")
    if not (os.path.isdir(wiki_src) and os.path.isfile(os.path.join(wiki_src, "index.html"))):
        return None
    wiki_dst = os.path.join(dist_bundle_dir, "wiki")
    if os.path.exists(wiki_dst):
        _safe_rmtree(wiki_dst)

    skip_names = {".DS_Store", "Thumbs.db", "Desktop.ini"}

    def _ignore(_cur: str, names: List[str]) -> List[str]:
        return [n for n in names if n in skip_names or n.startswith(".")]

    shutil.copytree(wiki_src, wiki_dst, ignore=_ignore)
    file_count = 0
    total_bytes = 0
    for r, _, fs in os.walk(wiki_dst):
        for f in fs:
            file_count += 1
            total_bytes += os.path.getsize(os.path.join(r, f))
    print(
        f"[打包] 已内置离线功能演示手册 (wiki/): {file_count} 个文件 ({total_bytes / (1024 * 1024):.2f} MB)"
    )
    return {"file_count": file_count, "total_bytes": total_bytes, "wiki_dir": wiki_dst}


_ALREADY_COMPRESSED_EXTS = frozenset({".mp4", ".webp", ".jpg", ".jpeg", ".png", ".gif", ".gz", ".zip"})


def build_wiki_offline_zip(
    project_dir: str,
    output_zip_path: str,
    *,
    version: str = "",
) -> Dict[str, Any]:
    """将 wiki/ 打包为独立离线 + 按需融合压缩包 (DataOG-Wiki-Offline-vX.Y.Z.zip).

    设计：
    - 压缩包内包含 `wiki/` 完整目录与根目录《如何打开与融合至DataOG.txt》；
    - 对已压缩的 `.mp4`/`.webp` 媒体文件采用 `ZIP_STORED` 零重压秒级打包，文本与脚本采用 `ZIP_DEFLATED`；
    - 用户既可解压后直接双击 `wiki/index.html` 纯离线浏览，也可将 `wiki/` 解压至 DataOG 安装目录零重启激活左上角「功能演示手册」菜单。
    """
    wiki_src = os.path.join(project_dir, "wiki")
    if not (os.path.isdir(wiki_src) and os.path.isfile(os.path.join(wiki_src, "index.html"))):
        raise FileNotFoundError(f"找不到离线功能演示手册目录: {wiki_src}")

    abs_out = os.path.abspath(output_zip_path)
    out_parent = os.path.dirname(abs_out)
    if out_parent:
        os.makedirs(out_parent, exist_ok=True)

    ver_label = f" v{version.strip().lstrip('v')}" if str(version or "").strip() else ""
    readme_text = (
        f"Data.O.G{ver_label} 离线功能演示手册 (Wiki) 使用与融合说明\n"
        + "=" * 60
        + "\n\n"
        "【方式一：纯离线直接观看（无需启动 Data.O.G）】\n"
        "  1. 解压本压缩包至任意文件夹；\n"
        "  2. 直接双击打开 wiki\\index.html，即可在浏览器中观看全部 14 支高清中文配音演示视频与 50 张实景截图。\n\n"
        "【方式二：融合进 Data.O.G 左上角菜单（免重启即刻生效）】\n"
        "  1. 将本压缩包中的 wiki 文件夹复制到 DataOG.exe 所在同级目录：\n"
        "     - 若使用 Windows 免权限安装包安装，默认目录为：%LOCALAPPDATA%\\Programs\\DataOG\\\n"
        "     - 若使用绿色便携 ZIP 版，则为解压后的 DataOG\\ 文件夹\n"
        "  2. 确认目录结构为 DataOG\\DataOG.exe 与 DataOG\\wiki\\index.html 同级；\n"
        "  3. 点击 Data.O.G 左上角「Data.O.G ▾ → 功能演示手册 (Wiki)」即刻打开平行演示窗口（无需重启软件）。\n"
        "  4. 后续通过安装包或增量升级包升级 Data.O.G 时，已放入的 wiki 文件夹会自动保留。\n"
    )

    skip_names = {".DS_Store", "Thumbs.db", "Desktop.ini"}
    file_count = 0
    raw_bytes = 0
    tmp_zip = f"{abs_out}.tmp_{os.getpid()}"
    try:
        with zipfile.ZipFile(tmp_zip, "w", allowZip64=True) as zf:
            zf.writestr(
                "如何打开与融合至DataOG.txt",
                readme_text.encode("utf-8"),
                compress_type=zipfile.ZIP_DEFLATED,
                compresslevel=6,
            )
            for root, dirs, files in os.walk(wiki_src):
                dirs[:] = sorted(d for d in dirs if not d.startswith("."))
                for fname in sorted(files):
                    if fname in skip_names or fname.startswith("."):
                        continue
                    full_path = os.path.join(root, fname)
                    rel_path = os.path.relpath(full_path, wiki_src).replace("\\", "/")
                    arcname = f"wiki/{rel_path}"
                    ext = os.path.splitext(fname)[1].lower()
                    ctype = zipfile.ZIP_STORED if ext in _ALREADY_COMPRESSED_EXTS else zipfile.ZIP_DEFLATED
                    zf.write(
                        full_path,
                        arcname=arcname,
                        compress_type=ctype,
                        compresslevel=None if ctype == zipfile.ZIP_STORED else 6,
                    )
                    file_count += 1
                    raw_bytes += os.path.getsize(full_path)
        os.replace(tmp_zip, abs_out)
    finally:
        if os.path.exists(tmp_zip):
            try:
                os.remove(tmp_zip)
            except OSError:
                pass

    zip_bytes = os.path.getsize(abs_out)
    print(
        f"[Wiki] 已生成独立离线融合包: {abs_out} "
        f"({file_count} 个文件, {zip_bytes / (1024 * 1024):.2f} MB)"
    )
    return {
        "zip_path": abs_out,
        "file_count": file_count,
        "raw_bytes": raw_bytes,
        "zip_bytes": zip_bytes,
    }


def find_inno_setup_compiler() -> Optional[str]:
    """查找本机 Inno Setup 6 编译器 (ISCC.exe)."""
    env_iscc = (os.environ.get("INNO_SETUP_ISCC") or "").strip()
    if env_iscc and os.path.isfile(env_iscc):
        return env_iscc
    for name in ("ISCC.exe", "iscc.exe", "iscc"):
        found = shutil.which(name)
        if found:
            return found
    for cand in (
        r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        r"C:\Program Files\Inno Setup 6\ISCC.exe",
    ):
        if os.path.isfile(cand):
            return cand
    return None


def resolve_installer_bgm_path(project_dir: str) -> str:
    """按优先级解析 Windows 安装包背景音乐路径：环境变量 > 本地自定义覆盖 > 内置公版 CC0《晨景》MP3."""
    env_bgm = (os.environ.get("DATAOG_INSTALLER_BGM") or "").strip()
    if env_bgm and os.path.isfile(env_bgm):
        return os.path.abspath(env_bgm)
    assets_dir = os.path.join(project_dir, "installer", "assets")
    for fname in ("setup_bgm_custom.mp3", "morning_mood_cc0.mp3"):
        cand = os.path.join(assets_dir, fname)
        if os.path.isfile(cand):
            return os.path.abspath(cand)
    return ""


def convert_image_to_bmp(
    src_path: str,
    dst_bmp_path: str,
    *,
    max_width: int = 0,
    target_size: Optional[Tuple[int, int]] = None,
    crop_cover: bool = False,
) -> bool:
    """将 JPEG/PNG 转换为 Inno Setup 6 原生 24-bit BMP（支持等比缩放与居中裁剪铺满，零强依赖）."""
    if not src_path or not os.path.isfile(src_path):
        return False
    abs_src = os.path.abspath(src_path)
    abs_dst = os.path.abspath(dst_bmp_path)
    dst_parent = os.path.dirname(abs_dst)
    if dst_parent:
        os.makedirs(dst_parent, exist_ok=True)

    # 1. 优先尝试 Pillow（若当前环境已安装）
    try:
        from PIL import Image  # type: ignore[import-not-found]

        with Image.open(abs_src) as img:
            rgb = img.convert("RGB")
            src_w, src_h = rgb.size
            resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
            if target_size:
                tw, th = int(target_size[0]), int(target_size[1])
                if crop_cover and src_w > 0 and src_h > 0:
                    scale = max(tw / src_w, th / src_h)
                    nw = max(tw, int(round(src_w * scale)))
                    nh = max(th, int(round(src_h * scale)))
                    resized = rgb.resize((nw, nh), resample)
                    left = max(0, (nw - tw) // 2)
                    top = max(0, (nh - th) // 2)
                    rgb = resized.crop((left, top, left + tw, top + th))
                else:
                    rgb = rgb.resize((tw, th), resample)
            elif max_width > 0 and src_w > max_width:
                nh = max(1, int(round(src_h * (max_width / src_w))))
                rgb = rgb.resize((int(max_width), nh), resample)
            rgb.save(abs_dst, format="BMP")
        return os.path.isfile(abs_dst) and os.path.getsize(abs_dst) > 54
    except Exception:
        pass

    # 2. Windows 零依赖原生通道：PowerShell + .NET System.Drawing (HighQualityBicubic 24-bit BMP)
    if os.name == "nt":
        ps_exe = shutil.which("powershell") or shutil.which("powershell.exe") or r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
        if ps_exe and os.path.isfile(ps_exe):
            ps_script = (
                "Add-Type -AssemblyName System.Drawing; "
                "$src = [System.Drawing.Image]::FromFile($env:DATAOG_IMG_SRC); "
                "try { "
                "  $sw = [double]$src.Width; $sh = [double]$src.Height; "
                "  $tw = [int]$env:DATAOG_IMG_TW; $th = [int]$env:DATAOG_IMG_TH; "
                "  $mw = [int]$env:DATAOG_IMG_MW; $crop = ($env:DATAOG_IMG_CROP -eq '1'); "
                "  $sx = 0.0; $sy = 0.0; $cw = $sw; $ch = $sh; "
                "  if ($tw -gt 0 -and $th -gt 0) { "
                "    $dw = $tw; $dh = $th; "
                "    if ($crop) { "
                "      $srcRatio = $sw / $sh; $dstRatio = [double]$tw / [double]$th; "
                "      if ($srcRatio -gt $dstRatio) { $cw = $sh * $dstRatio; $sx = ($sw - $cw) / 2.0 } "
                "      else { $ch = $sw / $dstRatio; $sy = ($sh - $ch) / 2.0 } "
                "    } "
                "  } elseif ($mw -gt 0 -and $sw -gt $mw) { "
                "    $dw = $mw; $dh = [Math]::Max(1, [int][Math]::Round($sh * ($mw / $sw))) "
                "  } else { "
                "    $dw = [int]$sw; $dh = [int]$sh "
                "  } "
                "  $bmp = New-Object System.Drawing.Bitmap($dw, $dh, [System.Drawing.Imaging.PixelFormat]::Format24bppRgb); "
                "  try { "
                "    $g = [System.Drawing.Graphics]::FromImage($bmp); "
                "    try { "
                "      $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic; "
                "      $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::HighQuality; "
                "      $g.PixelOffsetMode = [System.Drawing.Drawing2D.PixelOffsetMode]::HighQuality; "
                "      $dstRect = New-Object System.Drawing.RectangleF(0.0, 0.0, [float]$dw, [float]$dh); "
                "      $srcRect = New-Object System.Drawing.RectangleF([float]$sx, [float]$sy, [float]$cw, [float]$ch); "
                "      $g.DrawImage($src, $dstRect, $srcRect, [System.Drawing.GraphicsUnit]::Pixel); "
                "    } finally { $g.Dispose() } "
                "    $bmp.Save($env:DATAOG_IMG_DST, [System.Drawing.Imaging.ImageFormat]::Bmp); "
                "  } finally { $bmp.Dispose() } "
                "} finally { $src.Dispose() }"
            )
            env = os.environ.copy()
            env["DATAOG_IMG_SRC"] = abs_src
            env["DATAOG_IMG_DST"] = abs_dst
            env["DATAOG_IMG_TW"] = str(int(target_size[0])) if target_size else "0"
            env["DATAOG_IMG_TH"] = str(int(target_size[1])) if target_size else "0"
            env["DATAOG_IMG_MW"] = str(int(max_width))
            env["DATAOG_IMG_CROP"] = "1" if crop_cover else "0"
            proc = subprocess.run(
                [ps_exe, "-NoProfile", "-NonInteractive", "-Command", ps_script],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
            if proc.returncode == 0 and os.path.isfile(abs_dst) and os.path.getsize(abs_dst) > 54:
                return True
            err_msg = (proc.stderr or proc.stdout or "").strip()
            if err_msg:
                print(f"[安装包][警告] PowerShell 转换 BMP 失败 ({os.path.basename(abs_src)}): {err_msg}")

    # 3. macOS 零依赖原生通道：sips
    if sys.platform == "darwin" and shutil.which("sips"):
        sips_cmd = ["sips", "-s", "format", "bmp"]
        if target_size:
            sips_cmd.extend(["-z", str(int(target_size[1])), str(int(target_size[0]))])
        elif max_width > 0:
            sips_cmd.extend(["-Z", str(int(max_width))])
        sips_cmd.extend([abs_src, "--out", abs_dst])
        proc = subprocess.run(sips_cmd, capture_output=True, check=False, timeout=20)
        if proc.returncode == 0 and os.path.isfile(abs_dst) and os.path.getsize(abs_dst) > 54:
            return True

    return False


def prepare_installer_media_assets(project_dir: str, staging_dir: str) -> Dict[str, str]:
    """为 Inno Setup 6 安装包生成高保真全屏壁纸/品牌侧图/Logo BMP 并解析背景音乐路径."""
    os.makedirs(staging_dir, exist_ok=True)
    wp_src = os.path.join(project_dir, "static", "assets", "default_wallpaper.jpg")
    logo_src = os.path.join(project_dir, "static", "assets", "default_logo.jpg")

    wp_bmp = os.path.join(staging_dir, "setup_wallpaper.bmp")
    side_bmp = os.path.join(staging_dir, "setup_side_banner.bmp")
    logo_bmp = os.path.join(staging_dir, "setup_small_logo.bmp")

    out: Dict[str, str] = {
        "wallpaper_bmp": "",
        "side_banner_bmp": "",
        "small_logo_bmp": "",
        "bgm_file": resolve_installer_bgm_path(project_dir),
    }
    if convert_image_to_bmp(wp_src, wp_bmp, max_width=1920):
        out["wallpaper_bmp"] = wp_bmp
    if convert_image_to_bmp(wp_src, side_bmp, target_size=(328, 628), crop_cover=True):
        out["side_banner_bmp"] = side_bmp
    if convert_image_to_bmp(logo_src, logo_bmp, target_size=(110, 110), crop_cover=True):
        out["small_logo_bmp"] = logo_bmp
    return out


def prepare_installer_language_file(
    iscc_path: str,
    project_dir: str,
    staging_dir: str,
) -> str:
    """准备与当前 Inno Setup 6 编译器版本 100% 兼容的 UTF-8 BOM 简体中文语言文件 (.isl).

    自动比对本机 ISCC.exe 同级 `Default.isl` 中的 `[Messages]` 键集合，剔除高版本新增而旧版编译器不识别的键，
    确保 GitHub Actions 任意 Inno Setup 6.x 版本均零告警编译为纯简体中文安装包。
    """
    src_isl = os.path.join(project_dir, "installer", "ChineseSimplified.isl")
    if not os.path.isfile(src_isl):
        raise FileNotFoundError(f"找不到内置简体中文语言文件: {src_isl}")

    os.makedirs(staging_dir, exist_ok=True)
    dst_isl = os.path.join(staging_dir, "ChineseSimplified.isl")

    valid_msg_keys: Optional[set[str]] = None
    default_isl = os.path.join(os.path.dirname(os.path.abspath(iscc_path)), "Default.isl")
    if os.path.isfile(default_isl):
        try:
            keys: set[str] = set()
            in_messages = False
            with open(default_isl, "r", encoding="utf-8-sig", errors="replace") as fh:
                for raw_line in fh:
                    stripped = raw_line.strip()
                    if not stripped or stripped.startswith(";"):
                        continue
                    if stripped.startswith("[") and stripped.endswith("]"):
                        in_messages = stripped.lower() == "[messages]"
                        continue
                    if in_messages and "=" in stripped:
                        keys.add(stripped.split("=", 1)[0].strip().lower())
            if keys:
                valid_msg_keys = keys
        except OSError:
            valid_msg_keys = None

    with open(src_isl, "r", encoding="utf-8-sig") as fh:
        src_lines = fh.read().splitlines()

    filtered: List[str] = []
    in_messages = False
    skipped = 0
    for line in src_lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_messages = stripped.lower() == "[messages]"
            filtered.append(line)
            continue
        if in_messages and valid_msg_keys is not None and stripped and not stripped.startswith(";") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip().lower()
            if key not in valid_msg_keys:
                skipped += 1
                continue
        filtered.append(line)

    with open(dst_isl, "w", encoding="utf-8-sig", newline="\r\n") as fh:
        fh.write("\n".join(filtered) + "\n")
    if skipped:
        print(f"[安装包] 已按当前 Inno Setup 版本自动适配简体中文语言表（过滤 {skipped} 条高版本扩展键）")
    return os.path.abspath(dst_isl)


def build_windows_setup_installer(
    project_dir: str,
    dist_bundle_dir: str,
    output_dir: str,
    *,
    version: str,
    base_filename: str = "",
) -> Dict[str, Any]:
    """调用 Inno Setup 6 编译 Windows x64 纯中文无管理员权限安装包 (PrivilegesRequired=lowest，含欢迎页、全屏默认壁纸与低音量背景音乐)."""
    iss_path = os.path.join(project_dir, "installer", "DataOG.iss")
    icon_path = os.path.join(project_dir, "static", "dataog.ico")
    if not os.path.isfile(iss_path):
        raise FileNotFoundError(f"找不到 Inno Setup 脚本: {iss_path}")
    if not os.path.isdir(dist_bundle_dir):
        raise FileNotFoundError(f"找不到已编译程序目录: {dist_bundle_dir}")

    iscc = find_inno_setup_compiler()
    if not iscc:
        raise RuntimeError(
            "未检测到 Inno Setup 6 编译器 (ISCC.exe)。请安装 Inno Setup 6 或设置环境变量 INNO_SETUP_ISCC。"
        )

    clean_ver = str(version or "").strip().lstrip("v") or "5.0.2"
    abs_out_dir = os.path.abspath(output_dir)
    os.makedirs(abs_out_dir, exist_ok=True)
    out_base = (base_filename or f"DataOG-Setup-Windows-x64-v{clean_ver}").strip()
    if out_base.lower().endswith(".exe"):
        out_base = out_base[:-4]

    media_tmp = tempfile.mkdtemp(prefix="dataog_setup_media_")
    try:
        media = prepare_installer_media_assets(project_dir, media_tmp)
        if not media.get("wallpaper_bmp") or not os.path.isfile(media["wallpaper_bmp"]):
            raise RuntimeError("安装包全屏壁纸 BMP 转换失败，已中止打包以防产出缺失壁纸的简陋安装包。")
        zh_isl_file = prepare_installer_language_file(iscc, project_dir, media_tmp)

        wp_mb = os.path.getsize(media["wallpaper_bmp"]) / (1024 * 1024)
        print(f"[安装包] 已生成全屏壁纸 BMP: {os.path.basename(media['wallpaper_bmp'])} ({wp_mb:.2f} MB)")
        cmd = [
            iscc,
            f"/DAppVersion={clean_ver}",
            f"/DSourceDir={os.path.abspath(dist_bundle_dir)}",
            f"/DOutputDir={abs_out_dir}",
            f"/DOutputBaseFilename={out_base}",
            f"/DIconFile={os.path.abspath(icon_path)}",
            f"/DZhCnIslFile={zh_isl_file}",
            f"/DWallpaperBmpFile={media['wallpaper_bmp']}",
        ]
        if media.get("side_banner_bmp"):
            cmd.append(f"/DWizardSideBmpFile={media['side_banner_bmp']}")
        if media.get("small_logo_bmp"):
            cmd.append(f"/DSmallLogoBmpFile={media['small_logo_bmp']}")
        if media.get("bgm_file"):
            cmd.append(f"/DBgmFile={media['bgm_file']}")
            print(f"[安装包] 已挂载背景音乐: {os.path.basename(media['bgm_file'])}")
        cmd.append(os.path.abspath(iss_path))

        print(f"[安装包] 正在调用 Inno Setup 生成纯中文免权限安装包: {out_base}.exe ...")
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode != 0:
            raise RuntimeError(
                f"Inno Setup 编译失败 (exit={proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
            )
    finally:
        _safe_rmtree(media_tmp)

    exe_path = os.path.join(abs_out_dir, f"{out_base}.exe")
    if not os.path.isfile(exe_path):
        raise FileNotFoundError(f"Inno Setup 已退出但未产出安装包: {exe_path}")
    size_bytes = os.path.getsize(exe_path)
    print(f"[安装包] 免权限安装包已就绪: {exe_path} ({size_bytes / (1024 * 1024):.2f} MB)")
    return {"exe_path": exe_path, "size_bytes": size_bytes, "iscc": iscc}


def _acquire_bundled_svn_zip_bytes(
    *,
    svn_zip_path: str = "",
    cache_dir: str = "",
) -> bytes:
    """获取并校验官方 Apache-Subversion-1.15.0-x64.zip（支持本地离线包、缓存复用与带重试下载）."""
    eff_zip = (svn_zip_path or os.environ.get("DATAOG_SVN_ZIP_PATH") or "").strip()
    if eff_zip:
        if not os.path.isfile(eff_zip):
            raise FileNotFoundError(f"指定的内置 SVN 归档文件不存在: {eff_zip}")
        with open(eff_zip, "rb") as fh:
            raw = fh.read()
        actual = hashlib.sha256(raw).hexdigest().lower()
        if actual != BUNDLED_SVN_ZIP_SHA256.lower():
            raise ValueError(
                f"本地 SVN 归档 SHA-256 校验失败: 期望 {BUNDLED_SVN_ZIP_SHA256}，实际 {actual}"
            )
        print(f"[SVN] 已加载并校验本地离线归档: {eff_zip} ({len(raw) / (1024 * 1024):.2f} MB)")
        return raw

    eff_cache_dir = (
        cache_dir
        or os.environ.get("DATAOG_SVN_CACHE_DIR")
        or os.path.join(tempfile.gettempdir(), "dataog_build_cache")
    ).strip()
    os.makedirs(eff_cache_dir, exist_ok=True)
    cached_zip = os.path.join(eff_cache_dir, BUNDLED_SVN_ARCHIVE_NAME)
    if os.path.isfile(cached_zip):
        try:
            with open(cached_zip, "rb") as fh:
                raw = fh.read()
            if hashlib.sha256(raw).hexdigest().lower() == BUNDLED_SVN_ZIP_SHA256.lower():
                print(
                    f"[SVN] 命中本地校验缓存: {cached_zip} ({len(raw) / (1024 * 1024):.2f} MB, SHA-256 OK)"
                )
                return raw
        except OSError:
            pass

    last_err: Optional[Exception] = None
    for attempt in range(1, 4):
        try:
            print(
                f"[SVN] 正在下载官方 Apache Subversion {BUNDLED_SVN_VERSION} x64 ({attempt}/3): {BUNDLED_SVN_DOWNLOAD_URL}"
            )
            req = urllib.request.Request(
                BUNDLED_SVN_DOWNLOAD_URL,
                headers={"User-Agent": "DataOG-Builder/4.8.1"},
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
            actual = hashlib.sha256(raw).hexdigest().lower()
            if actual != BUNDLED_SVN_ZIP_SHA256.lower():
                raise ValueError(
                    f"下载的 SVN 归档 SHA-256 校验失败: 期望 {BUNDLED_SVN_ZIP_SHA256}，实际 {actual}"
                )
            tmp_path = f"{cached_zip}.tmp_{os.getpid()}"
            try:
                with open(tmp_path, "wb") as fh:
                    fh.write(raw)
                os.replace(tmp_path, cached_zip)
            except OSError:
                try:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                except OSError:
                    pass
            print(
                f"[SVN] 下载并校验通过: {len(raw) / (1024 * 1024):.2f} MB (SHA-256={actual[:16]}...)"
            )
            return raw
        except Exception as exc:
            last_err = exc
            if attempt < 3:
                time.sleep(2.0 * attempt)
    raise RuntimeError(f"下载内置 Apache Subversion 归档失败: {last_err}") from last_err


def stage_bundled_svn_runtime(
    dist_bundle_dir: str,
    *,
    svn_zip_path: str = "",
    cache_dir: str = "",
) -> Dict[str, Any]:
    """在 PyInstaller 完成后将精简版内置 SVN 落盘至 dist/DataOG/_internal/vcs_bin/svn/ 并完成核验."""
    target_dir = os.path.join(dist_bundle_dir, "_internal", "vcs_bin", "svn")
    _safe_rmtree(target_dir)
    raw_zip = _acquire_bundled_svn_zip_bytes(svn_zip_path=svn_zip_path, cache_dir=cache_dir)
    extract_minimal_svn_from_zip_bytes(raw_zip, target_dir, expected_sha256=BUNDLED_SVN_ZIP_SHA256)
    summary = verify_bundled_svn_dir(target_dir)
    print(
        f"[SVN] 精简内置 SVN {summary.get('version') or BUNDLED_SVN_VERSION} 已就绪: "
        f"{summary['binary_count']} 个二进制 + {summary['license_count']} 个许可文件 "
        f"({summary['total_bytes'] / (1024 * 1024):.2f} MB)"
    )
    return summary

def check_no_tests_bundled(dist_bundle_dir: str, project_tests_dir: str = "") -> List[str]:
    """校验客户发行包中严禁包含 tests/ 目录或开发期测试文件."""
    leaks: List[str] = []
    if not dist_bundle_dir or not os.path.isdir(dist_bundle_dir):
        return leaks

    for rel_dir in ("tests", os.path.join("_internal", "tests")):
        if os.path.exists(os.path.join(dist_bundle_dir, rel_dir)):
            leaks.append(rel_dir.replace("\\", "/"))

    known_test_files = set()
    if project_tests_dir and os.path.isdir(project_tests_dir):
        for fname in os.listdir(project_tests_dir):
            if fname.startswith("test_") and fname.endswith(".py"):
                known_test_files.add(fname)

    if known_test_files:
        for root, _, files in os.walk(dist_bundle_dir):
            for fname in files:
                if fname in known_test_files:
                    rel_path = os.path.relpath(
                        os.path.join(root, fname), dist_bundle_dir
                    ).replace("\\", "/")
                    leaks.append(rel_path)

    return sorted(set(leaks))


def _clear_readonly_tree(root_path: str) -> None:
    """递归解除目录与文件的只读限制."""
    try:
        os.chmod(root_path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
    except OSError:
        pass
    for dirpath, dirnames, filenames in os.walk(root_path):
        for d in dirnames:
            try:
                os.chmod(os.path.join(dirpath, d), stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
            except OSError:
                pass
        for f in filenames:
            try:
                os.chmod(os.path.join(dirpath, f), stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass


def _safe_rmtree(target_path: str, retries: int = 5, delay: float = 0.25) -> None:
    """Windows 兼容的强韧目录清理函数，解决只读属性、杀毒软件短暂句柄锁或 OneDrive 权限导致 [WinError 5] 拒绝访问."""
    if not os.path.exists(target_path):
        return

    for attempt in range(retries):
        _ORIG_RMTREE(target_path, ignore_errors=True)
        if not os.path.exists(target_path):
            return
        _clear_readonly_tree(target_path)
        time.sleep(delay * (attempt + 1))
        _ORIG_RMTREE(target_path, ignore_errors=True)
        if not os.path.exists(target_path):
            return

    if os.path.exists(target_path):
        try:
            trash_path = f"{target_path}.old_{os.getpid()}_{int(time.time() * 1000)}"
            os.rename(target_path, trash_path)
            _ORIG_RMTREE(trash_path, ignore_errors=True)
        except OSError:
            pass


def _install_resilient_rmtree() -> None:
    """拦截 PyInstaller 内部的裸 shutil.rmtree 调用，防止 Windows 下清理 localpycs 等目录时抛出 PermissionError."""

    def _patched_rmtree(path, ignore_errors=False, onerror=None, **kwargs):
        _safe_rmtree(os.fsdecode(path))

    shutil.rmtree = _patched_rmtree


def run_pre_build_tests(project_dir: str) -> None:
    print("[1/3] 正在运行打包前 DataOG 全量自动化单元测试校验 ...")
    suite = unittest.defaultTestLoader.discover(
        start_dir=os.path.join(project_dir, "tests"),
        pattern="test_*.py",
    )
    runner = unittest.TextTestRunner(verbosity=1)
    result = runner.run(suite)
    if not result.wasSuccessful():
        print("[错误] 单元测试未通过，已中止打包。")
        sys.exit(1)
    print("[OK] 单元测试全部通过！\n")


def build_executable(
    skip_tests: Optional[bool] = None,
    *,
    bundle_svn: Optional[bool] = None,
    bundle_wiki: Optional[bool] = None,
    svn_zip_path: str = "",
    svn_cache_dir: str = "",
) -> None:
    project_dir = os.path.dirname(os.path.abspath(__file__))
    os.chdir(project_dir)

    if skip_tests is None:
        env_skip = os.environ.get("DATAOG_SKIP_BUILD_TESTS", "").strip().lower()
        skip_tests = env_skip in ("1", "true", "yes", "on")

    if bundle_svn is None:
        env_skip_svn = os.environ.get("DATAOG_SKIP_BUNDLE_SVN", "").strip().lower()
        eff_bundle_svn = (os.name == "nt") and env_skip_svn not in ("1", "true", "yes", "on")
    else:
        eff_bundle_svn = bool(bundle_svn)

    if bundle_wiki is None:
        env_bundle_wiki = os.environ.get("DATAOG_BUNDLE_WIKI", "").strip().lower()
        eff_bundle_wiki = env_bundle_wiki in ("1", "true", "yes", "on")
    else:
        eff_bundle_wiki = bool(bundle_wiki)

    # 先于单元测试编译 C 原生激活校验防反编译护盾（避免 Windows 下 unittest 预先通过 ctypes 映射旧 DLL 造成文件锁）
    shield_bin_path = None
    has_c_compiler = any(shutil.which(c) for c in ("gcc", "clang", "cl", "cc"))
    try:
        import core.platform.license_hub as _lh

        shield_bin_path = _lh.compile_native_license_shield(force=True)
        if shield_bin_path and os.path.isfile(shield_bin_path):
            print(f"[预检] C 原生防反编译护盾已编译就绪: {shield_bin_path}")
        elif has_c_compiler:
            print("[错误] 检测到 C 编译器但编译 _license_shield 原生护盾失败：")
            if getattr(_lh, "LAST_SHIELD_COMPILE_ERROR", ""):
                print(_lh.LAST_SHIELD_COMPILE_ERROR)
            sys.exit(1)
    except SystemExit:
        raise
    except Exception as exc:
        if has_c_compiler:
            print(f"[错误] 编译原生防反编译护盾发生未预期异常: {exc}")
            sys.exit(1)
        print(f"[警告] 编译原生护盾出现异常: {exc}")
        shield_bin_path = None

    if skip_tests:
        print("[1/3] 已跳过打包前单元测试 (--skip-tests)，直接进入 PyInstaller 编译打包 ...\n")
    else:
        run_pre_build_tests(project_dir)
    _install_resilient_rmtree()

    try:
        import PyInstaller.__main__
    except ImportError:
        print(
            "[错误] 当前 Python 环境未安装 pyinstaller，请先执行: python -m pip install -r requirements.txt pyinstaller"
        )
        sys.exit(1)

    static_src = os.path.join(project_dir, "static")
    tests_src = os.path.join(project_dir, "tests")
    icon_src = os.path.join(static_src, "dataog.ico")
    if not os.path.isdir(static_src):
        print(f"[错误] 找不到前端静态资源目录: {static_src}")
        sys.exit(1)
    if not os.path.isfile(icon_src):
        print(f"[错误] 找不到可执行程序图标文件: {icon_src}")
        sys.exit(1)

    add_static_arg = f"{static_src}{os.pathsep}static"
    exe_name = "DataOG"

    # 若 Windows 下有正在运行的同名进程，先尝试关闭以释放 dist 目录文件锁
    if os.name == "nt":
        for proc_name in (f"{exe_name}.exe", "DWS字段贯标工具.exe"):
            subprocess.run(
                ["taskkill", "/F", "/IM", proc_name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )

    _safe_rmtree(os.path.join(project_dir, "build"))
    _safe_rmtree(os.path.join(project_dir, "dist", exe_name))

    temp_build_root = tempfile.mkdtemp(prefix="dataog_pyi_build_")
    work_path = os.path.join(temp_build_root, "work")
    spec_path = os.path.join(temp_build_root, "spec")
    cache_path = os.path.join(temp_build_root, "cache")
    os.makedirs(work_path, exist_ok=True)
    os.makedirs(spec_path, exist_ok=True)
    os.makedirs(cache_path, exist_ok=True)
    os.environ["PYINSTALLER_CONFIG_DIR"] = cache_path

    excluded_modules = [
        # 大体积科学计算与 GUI 库
        "tkinter",
        "turtle",
        "turtledemo",
        "idlelib",
        "matplotlib",
        "numpy",
        "pandas",
        "scipy",
        "IPython",
        "jedi",
        "PIL",
        "pywebview",
        "streamlit",
        "altair",
        "pyarrow",
        "lxml",
        "cryptography",
        "objc",
        "AppKit",
        "Foundation",
        "Cocoa",
        "uvloop",
        "watchfiles",
        "websockets",
        "wsproto",
        "gunicorn",
        # 已由标准库替代的重型 SDK 与开发期工具包
        "openai",
        "jiter",
        "httpx",
        "httpcore",
        "certifi",
        "tqdm",
        "distro",
        "pytest",
        "pip",
        "setuptools",
        "wheel",
        "venv",
        "ensurepip",
        "lib2to3",
        "pydoc",
        "doctest",
        "curses",
        # 运行时零引用的框架子包
        "psycopg2.tests",
        "pydantic.mypy",
        "fastapi.cli",
        "uvicorn.workers",
        "uvicorn.protocols.websockets",
        "anyio._backends._trio",
        "anyio.pytest_plugin",
        # 严禁将单元测试、激活码生成器构建工具、本地演示沙箱与增量包构建脚本打入客户版安装包
        "tests",
        "tools",
        "demo_sandbox",
        "build_update_pack",
    ]

    pyinstaller_args = [
        "app.py",
        "--noconfirm",
        "--noconsole",
        "--onedir",
        f"--name={exe_name}",
        f"--workpath={work_path}",
        f"--specpath={spec_path}",
        f"--add-data={add_static_arg}",
        "--collect-submodules=fastapi",
        "--collect-submodules=pydantic",
        "--collect-binaries=pydantic_core",
        "--hidden-import=pydantic_core",
        "--collect-submodules=starlette",
        "--collect-submodules=uvicorn",
        "--collect-submodules=anyio",
        "--collect-submodules=openpyxl",
        "--collect-submodules=multipart",
        "--collect-submodules=pymysql",
        "--collect-binaries=psycopg2",
        "--collect-submodules=psycopg2",
        "--collect-submodules=core",
        "--collect-submodules=modules",
        "--hidden-import=update_bootstrap",
        "--hidden-import=core.app_kernel",
        "--hidden-import=h11",
        "--hidden-import=et_xmlfile",
    ]
    if shield_bin_path and os.path.isfile(shield_bin_path):
        pyinstaller_args.append(
            f"--add-binary={shield_bin_path}{os.pathsep}core/platform"
        )
    if importlib.util.find_spec("jpype") is not None:
        pyinstaller_args.append("--collect-all=jpype")

    if os.name == "nt" or importlib.util.find_spec("PIL") is not None:
        pyinstaller_args.append(f"--icon={icon_src}")

    for mod in excluded_modules:
        pyinstaller_args.append(f"--exclude-module={mod}")

    print(
        "[2/3] 正在调用 PyInstaller 轻量化打包 Data.O.G 独立可执行程序 ..."
    )
    try:
        PyInstaller.__main__.run(pyinstaller_args)
    finally:
        _safe_rmtree(temp_build_root)

    dist_bundle_dir = os.path.join(project_dir, "dist", exe_name)
    bundle_size_mb = 0.0
    if os.path.isdir(dist_bundle_dir):
        internal_dir = os.path.join(dist_bundle_dir, "_internal")
        if os.path.isdir(internal_dir):
            for root, dirs, files in os.walk(internal_dir, topdown=False):
                for fname in files:
                    if fname.endswith((".pyi", ".pxd", ".c", ".h")):
                        try:
                            os.remove(os.path.join(root, fname))
                        except OSError:
                            pass
                for dname in dirs:
                    if dname == "__pycache__":
                        _safe_rmtree(os.path.join(root, dname))

        # 在 PyInstaller 完成后独立落位精简版内置 SVN（避免 PyInstaller 修改 Authenticode 签名或污染 _internal 根目录 DLL）
        if eff_bundle_svn:
            stage_bundled_svn_runtime(
                dist_bundle_dir,
                svn_zip_path=svn_zip_path,
                cache_dir=svn_cache_dir,
            )

        # 精简仅程序版默认不混入大体积 wiki/ 媒体资产（通过独立 DataOG-Wiki-Offline-*.zip 按需融合），
        # 如需打入带 Wiki 的合体包可传 --bundle-wiki 或设置 DATAOG_BUNDLE_WIKI=1
        dist_wiki_dir = os.path.join(dist_bundle_dir, "wiki")
        if eff_bundle_wiki:
            stage_bundled_wiki(project_dir, dist_bundle_dir)
        elif os.path.exists(dist_wiki_dir):
            _safe_rmtree(dist_wiki_dir)

        # Layer 1 无状态程序包铁律：绝不在打包产物目录中创建或携带 data/ 目录，确保全量覆盖升级绝不丢失用户数据
        legacy_dist_data = os.path.join(dist_bundle_dir, "data")
        if os.path.exists(legacy_dist_data):
            _safe_rmtree(legacy_dist_data)
        if shield_bin_path and os.path.isfile(shield_bin_path):
            shield_fname = os.path.basename(shield_bin_path)
            bundled_shield = any(
                shield_fname in fs for _, _, fs in os.walk(dist_bundle_dir)
            )
            if not bundled_shield:
                print(f"[错误] 打包产物中缺失原生防反编译护盾文件: {shield_fname}")
                sys.exit(1)
        # 校验未将任何 tests/ 目录或测试文件打入客户发行包
        leaked_tests = check_no_tests_bundled(dist_bundle_dir, tests_src)
        if leaked_tests:
            print(f"[错误] 客户发行包中泄露了测试目录或测试文件: {leaked_tests}")
            sys.exit(1)
        total_bytes = sum(
            os.path.getsize(os.path.join(r, f))
            for r, _, fs in os.walk(dist_bundle_dir)
            for f in fs
        )
        bundle_size_mb = total_bytes / (1024 * 1024)

    exe_ext = ".exe" if os.name == "nt" else ""
    output_exe = os.path.join(dist_bundle_dir, f"{exe_name}{exe_ext}")

    print("\n" + "=" * 74)
    print(f"[3/3] Data.O.G 轻量化打包完成！（解压态总体积: {bundle_size_mb:.2f} MB）")
    print(f"  [*] 独立运行包目录 : {dist_bundle_dir}")
    print(f"  [*] 可执行程序路径 : {output_exe}")
    print(
        "  [*] 使用说明       : 直接双击 DataOG.exe 即可展开控制台窗口并自动打开 http://127.0.0.1:18080"
    )
    print(
        f"                       迁移到无 Python 环境的电脑时，请将整个 [{exe_name}] 文件夹一起复制。"
    )
    print("=" * 74)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="DataOG Windows 独立可执行程序自动化打包脚本"
    )
    parser.add_argument(
        "--skip-tests",
        action="store_true",
        help="跳过打包前全量单元测试（适用于发布前已在本地通过全量单测的 CI 打包阶段）",
    )
    parser.add_argument(
        "--skip-bundle-svn",
        action="store_true",
        help="跳过在 Windows 发行包中内置精简版 Apache Subversion CLI",
    )
    parser.add_argument(
        "--svn-zip",
        default="",
        help="指定本地预下载的 Apache-Subversion-1.15.0-x64.zip 路径（离线打包用，仍强制校验 SHA-256）",
    )
    parser.add_argument(
        "--svn-cache-dir",
        default="",
        help="指定官方 Apache-Subversion 归档的本地缓存目录",
    )
    parser.add_argument(
        "--bundle-wiki",
        action="store_true",
        help="将大体积离线功能演示手册 (wiki/) 直接打入程序目录（默认仅打精简程序包，Wiki 另出独立离线包）",
    )
    parser.add_argument(
        "--build-wiki-zip",
        default="",
        help="同时将 wiki/ 打包为独立离线可融合压缩包到指定路径（例如 DataOG-Wiki-Offline-v5.0.2.zip）",
    )
    parser.add_argument(
        "--wiki-zip-only",
        action="store_true",
        help="仅打包独立离线 Wiki 压缩包后立即退出（不运行 PyInstaller）",
    )
    parser.add_argument(
        "--build-setup-exe",
        default="",
        help="在编译完成后调用 Inno Setup 6 生成 Windows 免权限安装包并输出至指定目录",
    )
    parser.add_argument(
        "--setup-version",
        default="",
        help="指定安装包与离线 Wiki 说明中的版本号（默认自动检测）",
    )
    parser.add_argument(
        "--setup-base-name",
        default="",
        help="自定义 Windows 免权限安装包文件名（不含 .exe 后缀）",
    )
    return parser.parse_args(argv)


def _detect_app_version(project_dir: str) -> str:
    kernel_path = os.path.join(project_dir, "core", "app_kernel.py")
    if os.path.isfile(kernel_path):
        import re

        with open(kernel_path, "r", encoding="utf-8") as fh:
            m = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', fh.read(), re.M)
        if m:
            return m.group(1).strip()
    return "5.0.2"


if __name__ == "__main__":
    cli_args = parse_args()
    proj_root = os.path.dirname(os.path.abspath(__file__))
    eff_ver = (cli_args.setup_version or _detect_app_version(proj_root)).strip().lstrip("v")

    if cli_args.wiki_zip_only:
        out_zip = cli_args.build_wiki_zip or os.path.join(
            proj_root, "dist", f"DataOG-Wiki-Offline-v{eff_ver}.zip"
        )
        build_wiki_offline_zip(proj_root, out_zip, version=eff_ver)
        sys.exit(0)

    build_executable(
        skip_tests=True if cli_args.skip_tests else None,
        bundle_svn=False if cli_args.skip_bundle_svn else None,
        bundle_wiki=True if cli_args.bundle_wiki else None,
        svn_zip_path=cli_args.svn_zip,
        svn_cache_dir=cli_args.svn_cache_dir,
    )
    if cli_args.build_wiki_zip:
        build_wiki_offline_zip(proj_root, cli_args.build_wiki_zip, version=eff_ver)
    if cli_args.build_setup_exe:
        build_windows_setup_installer(
            proj_root,
            os.path.join(proj_root, "dist", "DataOG"),
            cli_args.build_setup_exe,
            version=eff_ver,
            base_filename=cli_args.setup_base_name,
        )
