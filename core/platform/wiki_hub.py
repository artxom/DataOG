"""Data.O.G 离线功能演示手册 (Wiki) 探测与压缩包原子解压融合中枢 (WikiHub).

职责：
1. 统一探测当前生效的离线手册目录 (`<install_dir>/wiki/` 或 `DATAOG_WIKI_DIR`) 与元信息（版本、文件数、视频数、体积）；
2. 支持从本地 `.zip` 文件路径或浏览器上传流智能识别包内 `wiki/` 根目录（兼容 `wiki/index.html`、双层外包目录与扁平根目录，自动跳过 `__MACOSX`/`.DS_Store`）；
3. 强制执行 Zip-Slip 目录穿越拦截、符号链接拦截、加密条目拒绝、总文件数/解压总体积防炸弹守卫与纯静态文件扩展名白名单；
4. 采用同目录临时暂存 + 原子替换回滚策略安全写入程序目录 `<install_dir>/wiki/`，零重启即刻融合生效，严禁在返回值或日志中泄露 Layer 2 私有路径。
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import sys
import threading
import zipfile
from typing import Any, Dict, List, Optional, Tuple

from core.platform.storage_paths import redact_private_storage_paths
import update_bootstrap

MAX_WIKI_ZIP_BYTES = 512 * 1024 * 1024  # 512 MB 压缩包体积上限
MAX_WIKI_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024  # 1 GB 解压总大小上限
MAX_WIKI_FILE_COUNT = 2500
_STREAM_CHUNK_BYTES = 1024 * 1024  # 1 MB 流式拷贝分块

ALLOWED_WIKI_EXTS = frozenset(
    {
        ".html",
        ".htm",
        ".css",
        ".js",
        ".mjs",
        ".json",
        ".mp4",
        ".webm",
        ".webp",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".svg",
        ".ico",
        ".woff",
        ".woff2",
        ".txt",
        ".md",
        ".map",
    }
)

_WIKI_VERSION_META_RE = re.compile(
    r'<meta\s+[^>]*name=["\']dataog-wiki-version["\'][^>]*content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_WIKI_VERSION_META_ALT_RE = re.compile(
    r'<meta\s+[^>]*content=["\']([^"\']+)["\'][^>]*name=["\']dataog-wiki-version["\']',
    re.IGNORECASE,
)
_WIN_DRIVE_RE = re.compile(r"^[a-zA-Z]:")
_INSTALL_LOCK = threading.Lock()


class WikiInstallError(ValueError):
    """离线 Wiki 压缩包校验或解压失败异常."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _project_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _strip_wrapping_quotes(raw_path: str) -> str:
    text = str(raw_path or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        text = text[1:-1].strip()
    return text


def _is_ignored_zip_member(norm_name: str) -> bool:
    if not norm_name or norm_name.endswith("/"):
        return True
    parts = norm_name.split("/")
    if parts[0] == "__MACOSX":
        return True
    base = parts[-1]
    if base in (".DS_Store", "Thumbs.db", "desktop.ini") or base.startswith("._"):
        return True
    return False


def _validate_zip_member_path(raw_name: str) -> str:
    if "\x00" in raw_name:
        raise WikiInstallError("INVALID_PATH", "压缩包包含非法空字符路径，已拒绝解压")
    norm = raw_name.replace("\\", "/")
    if norm.startswith("/") or _WIN_DRIVE_RE.match(norm):
        raise WikiInstallError("PATH_TRAVERSAL", f"压缩包包含绝对路径条目，已拒绝解压: {raw_name}")
    parts = [p for p in norm.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise WikiInstallError("PATH_TRAVERSAL", f"压缩包包含目录穿越路径，已拒绝解压: {raw_name}")
    return "/".join(parts)


def _extract_version_from_html(html_text: str) -> str:
    for rx in (_WIKI_VERSION_META_RE, _WIKI_VERSION_META_ALT_RE):
        m = rx.search(html_text)
        if m:
            return m.group(1).strip().lstrip("v")
    return ""


def _read_wiki_dir_stats(wiki_dir: str) -> Dict[str, Any]:
    index_path = os.path.join(wiki_dir, "index.html")
    version = ""
    try:
        with open(index_path, "r", encoding="utf-8", errors="ignore") as fh:
            version = _extract_version_from_html(fh.read(8192))
    except OSError:
        pass

    file_count = 0
    video_count = 0
    clip_count = 0
    total_bytes = 0
    for root, _, files in os.walk(wiki_dir):
        rel_root = os.path.relpath(root, wiki_dir).replace("\\", "/")
        for fname in files:
            if fname.startswith("."):
                continue
            fpath = os.path.join(root, fname)
            try:
                sz = os.path.getsize(fpath)
            except OSError:
                continue
            file_count += 1
            total_bytes += sz
            if fname.lower().endswith(".mp4"):
                if rel_root.endswith("media/videos"):
                    video_count += 1
                elif rel_root.endswith("media/clips"):
                    clip_count += 1

    return {
        "version": version,
        "file_count": file_count,
        "video_count": video_count,
        "clip_count": clip_count,
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / (1024 * 1024), 2),
    }


class WikiHub:
    """离线功能演示手册状态探测与 .zip 安全原子解压融合中枢."""

    def __init__(
        self,
        *,
        install_dir: Optional[str] = None,
        tmp_dir: Optional[str] = None,
        app_version: str = "5.3.1",
        store: Any = None,
    ) -> None:
        self._custom_install_dir = bool(install_dir)
        self.install_dir = update_bootstrap.resolve_install_dir(install_dir)
        self.tmp_dir = os.path.abspath(tmp_dir) if tmp_dir else os.path.join(self.install_dir, ".tmp_wiki")
        self.app_version = str(app_version or "5.3.1").strip()
        self.store = store

    def _redact(self, text: str) -> str:
        return redact_private_storage_paths(
            str(text or ""),
            extra_paths=(self.tmp_dir,),
        )

    def resolve_active_wiki_dir(self) -> Optional[str]:
        """按优先级动态探测当前生效的 wiki/ 目录（与 core.app_kernel.resolve_wiki_dir 完全对齐）."""
        env_override = os.environ.get("DATAOG_WIKI_DIR")
        if env_override is not None:
            cleaned = env_override.strip()
            if not cleaned or cleaned == "__DISABLED__":
                return None
            if os.path.isdir(cleaned) and os.path.isfile(os.path.join(cleaned, "index.html")):
                return cleaned
            return None

        if self._custom_install_dir:
            cand = os.path.join(self.install_dir, "wiki")
            if os.path.isdir(cand) and os.path.isfile(os.path.join(cand, "index.html")):
                return cand
            return None

        candidates: List[str] = []
        if getattr(sys, "frozen", False):
            exe_dir = os.path.dirname(os.path.abspath(sys.executable))
            candidates.append(os.path.join(exe_dir, "wiki"))
            if hasattr(sys, "_MEIPASS"):
                candidates.append(os.path.join(getattr(sys, "_MEIPASS"), "wiki"))
            candidates.append(os.path.join(exe_dir, "_internal", "wiki"))
        candidates.append(os.path.join(self.install_dir, "wiki"))
        candidates.append(os.path.join(_project_root(), "wiki"))
        candidates.append(os.path.join(os.getcwd(), "wiki"))

        seen: set[str] = set()
        for cand in candidates:
            norm = os.path.abspath(cand)
            if norm in seen:
                continue
            seen.add(norm)
            if os.path.isdir(norm) and os.path.isfile(os.path.join(norm, "index.html")):
                return norm
        return None

    def resolve_target_wiki_dir(self) -> str:
        """解析解压写入的目标 wiki/ 目录（默认程序目录 `<install_dir>/wiki`）."""
        env_override = os.environ.get("DATAOG_WIKI_DIR")
        if env_override is not None:
            cleaned = env_override.strip()
            if cleaned and cleaned != "__DISABLED__":
                return os.path.abspath(cleaned)
        return os.path.join(self.install_dir, "wiki")

    def get_status(self) -> Dict[str, Any]:
        active_dir = self.resolve_active_wiki_dir()
        base: Dict[str, Any] = {
            "installed": False,
            "version": "",
            "file_count": 0,
            "video_count": 0,
            "clip_count": 0,
            "total_bytes": 0,
            "total_mb": 0.0,
            "target_label": "程序目录/wiki",
            "expected_package_name": f"DataOG-Wiki-Offline-v{self.app_version}.zip",
            "url": "/wiki/index.html",
        }
        if active_dir:
            stats = _read_wiki_dir_stats(active_dir)
            base.update(stats)
            base["installed"] = True
        return base

    def get_bootstrap_summary(self) -> Dict[str, Any]:
        st = self.get_status()
        return {
            "installed": st["installed"],
            "version": st["version"],
            "file_count": st["file_count"],
            "video_count": st["video_count"],
            "clip_count": st["clip_count"],
            "total_mb": st["total_mb"],
            "expected_package_name": st["expected_package_name"],
            "url": st["url"],
        }

    def _inspect_and_plan_zip(
        self,
        zf: zipfile.ZipFile,
    ) -> Tuple[List[Tuple[zipfile.ZipInfo, str]], str, int]:
        """校验 zip 安全性、自动定位包内 wiki/ 根前缀并输出待解压文件清单."""
        entries: List[Tuple[zipfile.ZipInfo, str]] = []
        total_uncompressed = 0

        for info in zf.infolist():
            if info.flag_bits & 0x1:
                raise WikiInstallError("ENCRYPTED_ZIP", "不支持加密的压缩包，请提供标准离线手册 .zip 文件")
            mode_bits = (info.external_attr >> 16) & 0o170000
            if mode_bits == 0o120000:
                raise WikiInstallError("SYMLINK_FORBIDDEN", f"压缩包包含符号链接条目，已拒绝解压: {info.filename}")
            if info.is_dir() or info.filename.endswith("/"):
                continue
            norm = _validate_zip_member_path(info.filename)
            if _is_ignored_zip_member(norm):
                continue
            entries.append((info, norm))
            if len(entries) > MAX_WIKI_FILE_COUNT:
                raise WikiInstallError(
                    "TOO_MANY_FILES",
                    f"压缩包内文件数超过 {MAX_WIKI_FILE_COUNT} 上限，请确认是否选择了正确的离线手册包",
                )
            total_uncompressed += max(0, int(info.file_size))
            if total_uncompressed > MAX_WIKI_UNCOMPRESSED_BYTES:
                raise WikiInstallError(
                    "SIZE_LIMIT",
                    f"压缩包解压后总体积超过 {MAX_WIKI_UNCOMPRESSED_BYTES // (1024 * 1024)} MB 安全上限",
                )

        if not entries:
            raise WikiInstallError("EMPTY_ZIP", "压缩包为空，未包含任何可解压文件")

        path_set = {norm for _, norm in entries}
        entry_by_path = {norm: info for info, norm in entries}

        # 探测包内合理的 wiki 根前缀（支持 wiki/index.html、外包一层文件夹/wiki/index.html 及扁平 index.html）
        candidates: List[Tuple[int, int, str, str]] = []
        for norm in path_set:
            if norm == "index.html" or norm.endswith("/index.html"):
                prefix = norm[: -len("index.html")]  # "" 或 "wiki/" 或 "DataOG-Wiki-Offline-v5.1.2/wiki/"
                depth = len([p for p in prefix.split("/") if p])
                has_data_js = f"{prefix}assets/js/wiki_data.js" in path_set
                has_app_js = f"{prefix}assets/js/wiki_app.js" in path_set
                html_snippet = ""
                try:
                    html_snippet = zf.read(entry_by_path[norm])[:8192].decode("utf-8", errors="ignore")
                except Exception:
                    html_snippet = ""
                ver = _extract_version_from_html(html_snippet)
                has_marker = bool(ver) or ("wiki_app.js" in html_snippet) or ("DATAOG_WIKI" in html_snippet) or ("Data.O.G" in html_snippet)
                if has_data_js and has_app_js:
                    candidates.append((3, -depth, prefix, ver))
                elif (has_data_js or has_app_js) and has_marker:
                    candidates.append((2, -depth, prefix, ver))
                elif has_marker and (prefix == "" or prefix.rstrip("/").endswith("wiki")):
                    candidates.append((1, -depth, prefix, ver))

        if not candidates:
            raise WikiInstallError(
                "NOT_WIKI_PACKAGE",
                "该压缩包不是有效的 Data.O.G 离线功能演示手册包（未找到 wiki/index.html 与手册资源目录）",
            )

        candidates.sort(reverse=True)
        _, _, root_prefix, detected_version = candidates[0]

        planned: List[Tuple[zipfile.ZipInfo, str]] = []
        planned_bytes = 0
        for info, norm in entries:
            if root_prefix:
                if not norm.startswith(root_prefix):
                    continue
                rel = norm[len(root_prefix) :]
            else:
                rel = norm
            if not rel:
                continue
            # 扁平包跳过根目录说明文本（如《如何打开与融合至DataOG.txt》），只保留手册文件
            if not root_prefix and "/" not in rel and rel.lower().endswith(".txt"):
                continue
            rel_parts = rel.split("/")
            if any(not p or p in (".", "..") or p.startswith(".") for p in rel_parts):
                raise WikiInstallError("INVALID_PATH", f"手册包内存在非法子路径: {rel}")
            ext = os.path.splitext(rel_parts[-1])[1].lower()
            if ext not in ALLOWED_WIKI_EXTS:
                raise WikiInstallError(
                    "FORBIDDEN_FILE_TYPE",
                    f"手册包包含不允许解压的文件类型 ({ext or '无扩展名'}): {rel}",
                )
            planned.append((info, rel))
            planned_bytes += max(0, int(info.file_size))

        if not any(rel == "index.html" for _, rel in planned):
            raise WikiInstallError("MISSING_INDEX", "手册包缺少入口文件 index.html")

        return planned, detected_version, planned_bytes

    def _extract_zip_atomically(
        self,
        zip_file_path: str,
        *,
        source_mode: str,
        display_name: str,
    ) -> Dict[str, Any]:
        if not os.path.isfile(zip_file_path):
            raise WikiInstallError("FILE_NOT_FOUND", "指定的压缩包文件不存在，请检查路径是否正确")

        zip_size = os.path.getsize(zip_file_path)
        if zip_size <= 0:
            raise WikiInstallError("EMPTY_ZIP", "指定的压缩包文件为空")
        if zip_size > MAX_WIKI_ZIP_BYTES:
            raise WikiInstallError(
                "SIZE_LIMIT",
                f"压缩包体积超过 {MAX_WIKI_ZIP_BYTES // (1024 * 1024)} MB 安全上限",
            )
        if not zipfile.is_zipfile(zip_file_path):
            raise WikiInstallError("INVALID_ZIP", "指定的文件不是有效的 .zip 压缩包")

        with _INSTALL_LOCK:
            target_dir = self.resolve_target_wiki_dir()
            parent_dir = os.path.dirname(target_dir)
            try:
                os.makedirs(parent_dir, exist_ok=True)
            except PermissionError as exc:
                raise WikiInstallError(
                    "PERMISSION_DENIED",
                    "程序目录缺少写入权限，无法自动解压离线手册；请改用可写安装目录或手动解压至程序目录",
                ) from exc

            token = secrets.token_hex(6)
            staging_dir = os.path.join(parent_dir, f".wiki_staging_{token}")
            backup_dir = os.path.join(parent_dir, f".wiki_backup_{token}")

            try:
                with zipfile.ZipFile(zip_file_path, "r") as zf:
                    planned, detected_ver, planned_bytes = self._inspect_and_plan_zip(zf)

                    try:
                        os.makedirs(staging_dir, exist_ok=True)
                    except PermissionError as exc:
                        raise WikiInstallError(
                            "PERMISSION_DENIED",
                            "程序目录缺少写入权限，无法自动解压离线手册",
                        ) from exc

                    real_staging = os.path.realpath(staging_dir)
                    for info, rel in planned:
                        dest_path = os.path.join(staging_dir, *rel.split("/"))
                        dest_parent = os.path.dirname(dest_path)
                        os.makedirs(dest_parent, exist_ok=True)
                        real_dest = os.path.realpath(dest_path)
                        if not real_dest.startswith(real_staging + os.sep):
                            raise WikiInstallError("PATH_TRAVERSAL", f"检测到越界解压路径，已中止: {rel}")
                        with zf.open(info, "r") as src_fh, open(dest_path, "wb") as dst_fh:
                            while True:
                                chunk = src_fh.read(_STREAM_CHUNK_BYTES)
                                if not chunk:
                                    break
                                dst_fh.write(chunk)

                if not os.path.isfile(os.path.join(staging_dir, "index.html")):
                    raise WikiInstallError("MISSING_INDEX", "解压校验失败：缺少入口文件 index.html")

                had_existing = os.path.exists(target_dir)
                moved_old = False
                try:
                    if had_existing:
                        os.replace(target_dir, backup_dir)
                        moved_old = True
                    os.replace(staging_dir, target_dir)
                except OSError as exc:
                    if moved_old and os.path.exists(backup_dir) and not os.path.exists(target_dir):
                        try:
                            os.replace(backup_dir, target_dir)
                        except OSError:
                            pass
                    raise WikiInstallError(
                        "TARGET_BUSY",
                        "无法替换程序目录下的 wiki 目录，可能正被浏览器播放视频占用；请关闭已打开的手册页面后重试",
                    ) from exc
                finally:
                    if os.path.exists(backup_dir):
                        shutil.rmtree(backup_dir, ignore_errors=True)
            except WikiInstallError:
                if os.path.exists(staging_dir):
                    shutil.rmtree(staging_dir, ignore_errors=True)
                raise
            except zipfile.BadZipFile as exc:
                if os.path.exists(staging_dir):
                    shutil.rmtree(staging_dir, ignore_errors=True)
                raise WikiInstallError("INVALID_ZIP", "压缩包已损坏或格式异常，无法读取") from exc
            except Exception as exc:
                if os.path.exists(staging_dir):
                    shutil.rmtree(staging_dir, ignore_errors=True)
                raise WikiInstallError("EXTRACT_FAILED", self._redact(f"解压离线手册失败: {exc}")) from exc

            status = self.get_status()
            eff_ver = status.get("version") or detected_ver or self.app_version
            msg = (
                f"离线功能演示手册已解压至程序目录/wiki"
                f"（v{eff_ver} · {status['file_count']} 个文件 · {status['total_mb']} MB），零重启即刻生效"
            )
            if self.store is not None:
                try:
                    self.store.add_log(
                        "INFO",
                        "wiki",
                        self._redact(
                            f"已从{'本地路径' if source_mode == 'local_path' else '文件上传'}安装离线手册 "
                            f"{display_name} -> 程序目录/wiki（v{eff_ver}，{status['file_count']} 文件）"
                        ),
                    )
                except Exception:
                    pass

            return {
                "ok": True,
                "message": msg,
                "wiki": status,
                "extracted_files": len(planned),
                "extracted_mb": round(planned_bytes / (1024 * 1024), 2),
                "source_mode": source_mode,
            }

    def install_from_local_path(
        self,
        zip_path: str,
        *,
        source_mode: str = "local_path",
        display_name: str = "",
    ) -> Dict[str, Any]:
        cleaned = _strip_wrapping_quotes(zip_path)
        if not cleaned:
            raise WikiInstallError("EMPTY_PATH", "请输入离线手册 .zip 压缩包的本地路径")
        if "\x00" in cleaned:
            raise WikiInstallError("INVALID_PATH", "文件路径包含非法字符")
        expanded = os.path.abspath(os.path.expanduser(cleaned))
        if os.path.isdir(expanded):
            raise WikiInstallError("IS_DIRECTORY", "指定路径是一个文件夹，请选择具体的 .zip 压缩包文件")
        if not os.path.isfile(expanded):
            raise WikiInstallError("FILE_NOT_FOUND", "找不到指定的 .zip 文件，请核对路径是否正确")
        eff_name = display_name or os.path.basename(expanded)
        return self._extract_zip_atomically(
            expanded,
            source_mode=source_mode,
            display_name=eff_name,
        )

    def create_temp_upload_path(self) -> str:
        os.makedirs(self.tmp_dir, exist_ok=True)
        return os.path.join(self.tmp_dir, f"wiki_upload_{secrets.token_hex(8)}.zip")
