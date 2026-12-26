"""Git 与 SVN 跨平台命令行后端驱动、严格参数防注入校验与安全脱敏原语."""

from __future__ import annotations

from dataclasses import dataclass, field
import datetime
import io
import json
import locale
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote, unquote, urlsplit
import xml.etree.ElementTree as ET

from core.platform.storage_paths import (
    _apply_hidden_dir_attrs,
    get_app_install_dir,
    redact_private_storage_paths,
)
from core.platform.vcs_sync.sharded_bundle import (
    SHARDED_MANIFEST_EXT,
    derive_svn_branch_name,
    load_sharded_bundle_from_directory,
)

DEFAULT_AUTO_COMMIT_INTERVAL_MINUTES = 15
MIN_AUTO_COMMIT_INTERVAL_MINUTES = 1
MAX_AUTO_COMMIT_INTERVAL_MINUTES = 1440

VALID_PROVIDERS = frozenset({"git", "svn"})
VALID_AUTH_MODES = frozenset({"none", "password", "ssh"})
VALID_CONFLICT_STRATEGIES = frozenset({"merge_newer", "remote_wins", "local_wins"})

SQLITE_MAGIC_HEADER = b"SQLite format 3\x00"
MANIFEST_SUFFIX = ".manifest.json"

_GIT_REV_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")
_SVN_REV_RE = re.compile(r"^[rR]?([0-9]{1,12})$")
_GIT_SCP_URL_RE = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+:[^\s\x00-\x1f]+$")
_SAFE_URL_SCHEME_RE = re.compile(r"^(https?|ssh|git|svn|svn\+ssh|file)://", re.IGNORECASE)
_BAD_BRANCH_CHARS_RE = re.compile(r"[\s\x00-\x1f~^:?*\[\\]")
_WIN_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_URL_EMBEDDED_CRED_RE = re.compile(r"(?i)((?:https?|ssh|git|svn|svn\+ssh)://[^/\s:@]+:)([^/\s@]+)(@)")

# 严格纯本地 SVN 子命令：真实 Subversion CLI 拒绝在此类子命令上传递 --non-interactive / --username / --password* / --trust-server-cert*
_SVN_LOCAL_ONLY_SUBCOMMANDS = frozenset({"add", "delete", "revert", "cleanup", "resolve", "resolved", "upgrade"})
_SVN_TRUST_ALL_FAILURES = "unknown-ca,cn-mismatch,expired,not-yet-valid,other"

BUNDLED_SVN_REL_DIR = os.path.join("vcs_bin", "svn")
BUNDLED_SVN_ENV_OVERRIDE = "DATAOG_BUNDLED_SVN_DIR"

_TOOLS_CACHE_TTL_SEC = 60.0
_TOOLS_CACHE_LOCK = threading.Lock()
_TOOLS_CACHE: Dict[Tuple[str, str, str], Tuple[float, Dict[str, Dict[str, Any]]]] = {}


class VcsBackendError(RuntimeError):
    """Git / SVN 底层命令执行失败（错误信息已完成凭据与私有路径脱敏）."""


class VcsPushConflictError(VcsBackendError):
    """远端存在更新提交导致推送/提交被拒绝（可触发拉取合并后自动重试）."""


@dataclass
class VcsFileCandidate:
    """在 Git / SVN 仓库中发现的合法 Data.O.G 工作区候选文件."""

    rel_path: str
    file_name: str
    size_bytes: int = 0
    commit_revision: str = ""
    commit_short_revision: str = ""
    commit_timestamp: float = 0.0
    commit_order: int = 0
    committed_at: str = ""
    author: str = ""
    commit_message: str = ""
    workspace_name: str = ""
    workspace_description: str = ""
    stats: Dict[str, Any] = field(default_factory=dict)
    content_digest: str = ""
    bundle_format: str = "legacy_db"
    bundle_dir: str = ""
    bundle_name: str = ""
    total_shards: int = 0

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "rel_path": self.rel_path,
            "file_name": self.file_name,
            "size_bytes": self.size_bytes,
            "commit_revision": self.commit_revision,
            "commit_short_revision": self.commit_short_revision,
            "committed_at": self.committed_at,
            "author": self.author,
            "commit_message": self.commit_message,
            "workspace_name": self.workspace_name,
            "workspace_description": self.workspace_description,
            "stats": dict(self.stats or {}),
            "bundle_format": self.bundle_format,
            "bundle_dir": self.bundle_dir,
            "bundle_name": self.bundle_name,
            "total_shards": self.total_shards,
        }


@dataclass
class VcsRevision:
    """Git / SVN 单条历史版本记录."""

    revision: str
    short_revision: str
    author: str
    committed_at: str
    message: str
    is_current: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "revision": self.revision,
            "short_revision": self.short_revision,
            "author": self.author,
            "committed_at": self.committed_at,
            "message": self.message,
            "is_current": self.is_current,
        }


def _subprocess_creationflags() -> int:
    if os.name == "nt":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return 0


def _rmtree_force(path: str) -> None:
    """跨平台安全删除工作副本目录（自动清除 Windows/Git/SVN 只读对象文件属性并退避重试瞬时锁）."""
    if not path or not os.path.exists(path):
        return

    def _on_rm_error(func: Any, fpath: str, _exc_info: Any) -> None:
        for attempt in range(4):
            try:
                os.chmod(fpath, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
            except OSError:
                pass
            try:
                func(fpath)
                return
            except OSError:
                if attempt < 3:
                    time.sleep(0.05 * (attempt + 1))

    for outer in range(4):
        if not os.path.exists(path):
            return
        try:
            shutil.rmtree(path, onerror=_on_rm_error)
            if not os.path.exists(path):
                return
        except OSError:
            if outer >= 3:
                raise
        time.sleep(0.08 * (outer + 1))


def normalize_provider(provider: str) -> str:
    p = str(provider or "git").strip().lower()
    if p not in VALID_PROVIDERS:
        raise ValueError(f"不支持的版本控制类型: {provider!r}（仅支持 git 或 svn）")
    return p


def normalize_auth_mode(auth_mode: str, provider: str) -> str:
    m = str(auth_mode or "none").strip().lower()
    if m not in VALID_AUTH_MODES:
        raise ValueError(f"不支持的认证方式: {auth_mode!r}")
    if provider == "svn" and m == "ssh":
        raise ValueError("SVN 仅支持「系统默认」或「账号密码」认证方式")
    return m


def normalize_conflict_strategy(strategy: str) -> str:
    s = str(strategy or "merge_newer").strip().lower()
    if s not in VALID_CONFLICT_STRATEGIES:
        raise ValueError(f"不支持的冲突策略: {strategy!r}")
    return s


def _decode_process_output(raw: Any) -> str:
    """跨平台安全解码子进程输出：优先 UTF-8，Windows 下自动回退本地 ANSI/GBK 避免中文报错乱码."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    data = bytes(raw)
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    for enc in (locale.getpreferredencoding(False) or "", "gbk", "cp936", "mbcs"):
        if not enc or enc.lower().replace("-", "") == "utf8":
            continue
        try:
            return data.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", errors="replace")


def _validate_single_line_text(value: str, field_label: str) -> str:
    raw = str(value or "")
    if any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise ValueError(f"{field_label}不能包含换行或空字符")
    return raw


def _escape_svn_peg_path(path: str) -> str:
    """SVN CLI 会将本地路径中的 '@' 解析为 peg revision，含 '@' 时必须附加尾随 '@' 转义."""
    s = str(path or "")
    if "@" in s and not s.endswith("@"):
        return s + "@"
    return s


def _normalize_svn_url_for_compare(url: str) -> str:
    raw = str(url or "").strip().rstrip("/")
    if not raw:
        return ""
    try:
        sp = urlsplit(raw)
        if sp.scheme and sp.netloc:
            scheme = sp.scheme.lower()
            host = (sp.hostname or "").lower()
            port_s = f":{sp.port}" if sp.port else ""
            user_s = f"{sp.username}@" if sp.username else ""
            path_s = unquote(sp.path or "").rstrip("/")
            return f"{scheme}://{user_s}{host}{port_s}{path_s}"
    except Exception:
        pass
    return unquote(raw).rstrip("/")


def repo_credential_origin(provider: str, repo_url: str) -> Tuple[str, ...]:
    """提取仓库的凭据作用域指纹 (provider, scheme, host, port / local_path)，严防跨主机或跨协议误发已保存密码."""
    prov = str(provider or "").strip().lower()
    raw = str(repo_url or "").strip()
    if not prov or not raw:
        return ()
    if _SAFE_URL_SCHEME_RE.match(raw):
        try:
            sp = urlsplit(raw)
            scheme = (sp.scheme or "").lower()
            if scheme == "file":
                return (prov, "file", (sp.netloc or "").lower(), unquote(sp.path or "").rstrip("/"))
            default_ports = {
                "http": 80,
                "https": 443,
                "ssh": 22,
                "svn+ssh": 22,
                "svn": 3690,
                "git": 9418,
            }
            host = (sp.hostname or "").lower()
            port = sp.port if sp.port is not None else default_ports.get(scheme, 0)
            return (prov, scheme, host, str(port))
        except Exception:
            pass
    if prov == "git" and _GIT_SCP_URL_RE.match(raw):
        host_part = raw.split("@", 1)[1].split(":", 1)[0].strip().lower()
        return (prov, "ssh", host_part, "22")
    expanded = os.path.expanduser(raw) if raw.startswith("~") else raw
    return (prov, "local", os.path.normpath(expanded))


def validate_repo_url(repo_url: str, provider: str) -> str:
    """严格校验 Git / SVN 仓库地址，防止命令行选项注入、控制字符与内嵌明文密码泄露."""
    raw = str(repo_url or "").strip()
    if not raw:
        raise ValueError("仓库地址不能为空")
    if len(raw) > 1024:
        raise ValueError("仓库地址长度超过 1024 字符限制")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError("仓库地址包含非法控制字符")
    if raw.startswith("-"):
        raise ValueError("仓库地址不能以连字符 '-' 开头")

    if _SAFE_URL_SCHEME_RE.match(raw):
        low = raw.lower()
        if provider == "svn" and low.startswith(("git://", "ssh://")):
            raise ValueError("SVN 仓库地址请使用 http(s)://、svn://、svn+ssh:// 或 file:// 协议")
        if provider == "git" and low.startswith(("svn://", "svn+ssh://")):
            raise ValueError("Git 仓库地址请使用 http(s)://、ssh://、git@host:repo 或本地路径")
        try:
            sp = urlsplit(raw)
            if sp.password is not None:
                raise ValueError("请勿在仓库地址中直接嵌入密码或 Token，请在「认证方式 → 账号密码」中安全填写")
        except ValueError:
            raise
        except Exception:
            pass
        return raw

    if provider == "git" and _GIT_SCP_URL_RE.match(raw):
        return raw

    # 允许合法的本地目录/UNC/网络共享路径（便于局域网共享仓与自动化端到端测试）
    if raw.startswith(("/", "\\\\", "./", "../", "~")) or _WIN_DRIVE_PATH_RE.match(raw):
        return raw

    raise ValueError(
        "仓库地址格式无效，请填写有效的 http(s)://、ssh://、svn://、git@host:path 或本地仓库路径"
    )


def validate_branch(branch: str) -> str:
    """校验 Git 分支名（允许留空，由系统自动探测远端默认分支）."""
    clean = str(branch or "").strip()
    if not clean:
        return ""
    if len(clean) > 128:
        raise ValueError("分支名称过长")
    if clean.startswith("-") or clean.startswith("/") or clean.endswith("/") or clean.endswith("."):
        raise ValueError("分支名称格式无效")
    if ".." in clean or "@{" in clean or _BAD_BRANCH_CHARS_RE.search(clean):
        raise ValueError("分支名称包含非法字符")
    return clean


def validate_remote_path(remote_path: str) -> str:
    """校验仓库内相对路径（支持留空、子目录或直接指定 .dataog.db 文件，严禁目录穿越）."""
    raw = str(remote_path or "").strip().replace("\\", "/")
    if not raw or raw in (".", "/"):
        return ""
    if len(raw) > 512:
        raise ValueError("工作区仓库路径过长")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError("工作区仓库路径包含非法控制字符")
    clean = raw.strip("/")
    if not clean:
        return ""
    if clean.startswith("-"):
        raise ValueError("工作区仓库路径不能以 '-' 开头")
    parts = [p for p in clean.split("/") if p]
    for seg in parts:
        if seg in (".", "..", ".git", ".svn"):
            raise ValueError("工作区仓库路径不允许包含 '..'、'.git' 或 '.svn'")
    return "/".join(parts)


def validate_revision(revision: str, provider: str) -> str:
    """校验 Git SHA 或 SVN 版本号，彻底杜绝选项注入."""
    raw = str(revision or "").strip()
    if not raw or raw.startswith("-"):
        raise ValueError("无效的目标版本号")
    if provider == "git":
        if not _GIT_REV_RE.match(raw):
            raise ValueError(f"无效的 Git 提交哈希: {raw}")
        return raw.lower()
    m = _SVN_REV_RE.match(raw)
    if not m:
        raise ValueError(f"无效的 SVN 版本号: {raw}")
    return m.group(1)


def format_short_revision(revision: str, provider: str) -> str:
    rev = str(revision or "").strip()
    if not rev:
        return ""
    if provider == "git":
        return rev[:7]
    num = rev[1:] if rev.lower().startswith("r") else rev
    return f"r{num}" if num.isdigit() else rev


def manifest_rel_path_for(workspace_rel_path: str) -> str:
    """为 .dataog.db 文件推导同目录只读元信息侧车文件名（便于在 Git/SVN 界面直读统计并支持强制提交）."""
    posix = str(workspace_rel_path or "").replace("\\", "/").strip("/")
    low = posix.lower()
    if low.endswith(".dataog.db"):
        return posix[: -len(".dataog.db")] + MANIFEST_SUFFIX
    if low.endswith(".db"):
        return posix[: -len(".db")] + MANIFEST_SUFFIX
    return posix + MANIFEST_SUFFIX


def safe_workspace_filename(workspace_name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", (workspace_name or "").strip())
    cleaned = cleaned.strip(". ")
    base = (cleaned or "workspace")[:60]
    if base.lower().endswith(".dataog.db"):
        return base
    return f"{base}.dataog.db"


def _parse_iso_to_ts(iso_text: str) -> Tuple[float, str]:
    raw = str(iso_text or "").strip()
    if not raw:
        return 0.0, ""
    try:
        norm = raw.replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(norm)
        if dt.tzinfo is not None:
            local_dt = dt.astimezone()
        else:
            local_dt = dt
        return dt.timestamp(), local_dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return 0.0, raw[:19].replace("T", " ")


def _redact_secrets_and_paths(
    text: str,
    *,
    secrets: Sequence[str] = (),
    extra_paths: Sequence[str] = (),
) -> str:
    out = str(text or "")
    out = _URL_EMBEDDED_CRED_RE.sub(r"\1******\3", out)
    for sec in secrets:
        s = str(sec or "")
        if s and len(s) >= 2:
            out = out.replace(s, "******")
            enc = quote(s, safe="")
            if enc and enc != s:
                out = out.replace(enc, "******")
    out = redact_private_storage_paths(out, extra_paths=extra_paths)
    return out.strip()


def _normalize_cli_path_input(custom_path: str) -> str:
    """清洗用户输入的 CLI 路径：去除首尾空白与 Windows「复制文件地址」自带引号，并展开 ~ 与环境变量."""
    raw = str(custom_path or "").strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ('"', "'"):
        raw = raw[1:-1].strip()
    if not raw:
        return ""
    return os.path.expandvars(os.path.expanduser(raw))


def _dir_has_file_ci(dir_path: str, filename_lower: str) -> bool:
    try:
        for entry in os.listdir(dir_path):
            if entry.lower() == filename_lower and os.path.isfile(os.path.join(dir_path, entry)):
                return True
    except OSError:
        return False
    return False


def _probe_cli_in_directory(kind: str, dir_path: str) -> Optional[str]:
    """在指定目录（bin 目录或安装根目录）中查找 git / svn 可执行文件."""
    if os.name == "nt":
        rel_candidates = (
            (
                "git.exe",
                "git.cmd",
                "git.bat",
                os.path.join("cmd", "git.exe"),
                os.path.join("bin", "git.exe"),
                os.path.join("mingw64", "bin", "git.exe"),
                "git",
                os.path.join("bin", "git"),
            )
            if kind == "git"
            else (
                "svn.exe",
                "svn.cmd",
                "svn.bat",
                os.path.join("bin", "svn.exe"),
                "svn",
                os.path.join("bin", "svn"),
            )
        )
    else:
        rel_candidates = (
            (
                "git",
                os.path.join("bin", "git"),
                "git.exe",
                os.path.join("cmd", "git.exe"),
                os.path.join("bin", "git.exe"),
            )
            if kind == "git"
            else (
                "svn",
                os.path.join("bin", "svn"),
                "svn.exe",
                os.path.join("bin", "svn.exe"),
            )
        )
    for rel in rel_candidates:
        cand = os.path.join(dir_path, rel)
        if os.path.isfile(cand):
            return os.path.abspath(cand)
    return None


def find_bundled_cli_executable(kind: str) -> Optional[str]:
    """定位程序内置的精简 SVN 命令行工具（_internal/vcs_bin/svn/svn.exe），支持 DATAOG_BUNDLED_SVN_DIR 覆写."""
    if str(kind or "").strip().lower() != "svn":
        return None

    candidates: List[str] = []
    env_override = _normalize_cli_path_input(os.environ.get(BUNDLED_SVN_ENV_OVERRIDE, ""))
    if env_override:
        if os.path.isfile(env_override):
            return os.path.abspath(env_override)
        if os.path.isdir(env_override):
            candidates.append(env_override)

    if getattr(sys, "frozen", False):
        meipass = str(getattr(sys, "_MEIPASS", "") or "").strip()
        if meipass:
            candidates.append(os.path.join(meipass, BUNDLED_SVN_REL_DIR))
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        candidates.append(os.path.join(exe_dir, "_internal", BUNDLED_SVN_REL_DIR))
        candidates.append(os.path.join(exe_dir, BUNDLED_SVN_REL_DIR))
    else:
        candidates.append(os.path.join(get_app_install_dir(), BUNDLED_SVN_REL_DIR))

    seen: set[str] = set()
    for cand_dir in candidates:
        if not cand_dir:
            continue
        norm = os.path.normcase(os.path.abspath(cand_dir))
        if norm in seen:
            continue
        seen.add(norm)
        if not os.path.isdir(cand_dir):
            continue
        found = _probe_cli_in_directory("svn", cand_dir)
        if found:
            return os.path.abspath(found)
    return None


def _append_bundled_svn_hint(kind: str, diag_msg: str) -> str:
    if kind == "svn" and find_bundled_cli_executable("svn"):
        return f"{diag_msg}（也可清空路径留空以自动使用程序内置 SVN）"
    return diag_msg


def _resolve_cli_executable_with_source(kind: str, custom_path: str = "") -> Tuple[Optional[str], str, str]:
    """解析本机或程序内置 git / svn 可执行文件路径，返回 (exe_path, source, diag_msg).

    优先级：用户自定义路径 (custom) -> 系统已安装 (system) -> 程序内置兜底 (bundled)。
    """
    custom = _normalize_cli_path_input(custom_path)
    if custom:
        if os.path.isfile(custom):
            base_low = os.path.basename(custom).lower()
            parent_dir = os.path.dirname(os.path.abspath(custom))
            if kind == "svn" and base_low in ("tortoiseproc.exe", "tortoisemerge.exe", "subwcrev.exe", "tsvncache.exe"):
                sibling = _probe_cli_in_directory("svn", parent_dir)
                if sibling:
                    return sibling, "custom", ""
                return (
                    None,
                    "",
                    _append_bundled_svn_hint(
                        kind,
                        "所选文件是 TortoiseSVN 图形程序，且同目录中未找到 svn.exe："
                        "请重新运行 TortoiseSVN 安装包 → Modify → 勾选「command line client tools」，"
                        "或安装 SlikSvn / Subversion 命令行工具",
                    ),
                )
            if kind == "git" and base_low in ("git-bash.exe", "git-gui.exe", "gitk.exe"):
                sibling = _probe_cli_in_directory("git", parent_dir) or _probe_cli_in_directory(
                    "git", os.path.dirname(parent_dir)
                )
                if sibling:
                    return sibling, "custom", ""
            return os.path.abspath(custom), "custom", ""

        if os.path.isdir(custom):
            found_in_dir = _probe_cli_in_directory(kind, custom)
            if found_in_dir:
                return found_in_dir, "custom", ""
            if kind == "svn" and (
                _dir_has_file_ci(custom, "tortoiseproc.exe")
                or _dir_has_file_ci(os.path.join(custom, "bin"), "tortoiseproc.exe")
                or "tortoise" in custom.lower()
            ):
                return (
                    None,
                    "",
                    _append_bundled_svn_hint(
                        kind,
                        "该目录中未找到 svn.exe（TortoiseSVN 默认安装不含命令行组件："
                        "请重新运行 TortoiseSVN 安装包 → Modify → 勾选「command line client tools」，"
                        "或安装 SlikSvn / VisualSVN 等含 svn.exe 的客户端）",
                    ),
                )
            return (
                None,
                "",
                _append_bundled_svn_hint(
                    kind,
                    f"指定目录中未找到 {kind} 命令行程序（需要 {kind}.exe 或 {kind}），"
                    f"请确认该目录是否包含可执行文件或直接填写 {kind}.exe 完整路径",
                ),
            )

        if os.path.isfile(custom + ".exe"):
            return os.path.abspath(custom + ".exe"), "custom", ""

        found_custom = shutil.which(custom)
        if found_custom:
            return found_custom, "custom", ""
        return (
            None,
            "",
            _append_bundled_svn_hint(
                kind,
                f"指定的 {kind.upper()} 路径不存在，请检查路径是否正确（支持填写 {kind}.exe 完整路径或所在 bin 目录）",
            ),
        )

    found = shutil.which(kind)
    if found:
        return found, "system", ""

    if os.name == "nt":
        program_files = [
            p
            for p in (
                os.environ.get("ProgramFiles", r"C:\Program Files"),
                os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs")
                if os.environ.get("LOCALAPPDATA")
                else "",
            )
            if p
        ]
        user_profile = os.environ.get("USERPROFILE", "")
        prog_data = os.environ.get("ProgramData", r"C:\ProgramData")
        if kind == "git":
            candidates = (
                [os.path.join(pf, "Git", "cmd", "git.exe") for pf in program_files]
                + [os.path.join(pf, "Git", "bin", "git.exe") for pf in program_files]
                + ([os.path.join(user_profile, "scoop", "shims", "git.exe")] if user_profile else [])
                + [os.path.join(prog_data, "chocolatey", "bin", "git.exe")]
            )
        else:
            candidates = (
                [os.path.join(pf, "TortoiseSVN", "bin", "svn.exe") for pf in program_files]
                + [os.path.join(pf, "Subversion", "bin", "svn.exe") for pf in program_files]
                + [os.path.join(pf, "SlikSvn", "bin", "svn.exe") for pf in program_files]
                + [os.path.join(pf, "VisualSVN", "bin", "svn.exe") for pf in program_files]
                + [os.path.join(pf, "VisualSVN Server", "bin", "svn.exe") for pf in program_files]
                + [os.path.join(pf, "CollabNet", "Subversion Client", "svn.exe") for pf in program_files]
                + [os.path.join(pf, "WANdisco", "Subversion", "svn.exe") for pf in program_files]
                + ([os.path.join(user_profile, "scoop", "shims", "svn.exe")] if user_profile else [])
                + [os.path.join(prog_data, "chocolatey", "bin", "svn.exe")]
            )
        for cand in candidates:
            if cand and os.path.isfile(cand):
                return cand, "system", ""
        if kind == "svn":
            bundled = find_bundled_cli_executable("svn")
            if bundled:
                return bundled, "bundled", ""
            for pf in program_files:
                if os.path.isfile(os.path.join(pf, "TortoiseSVN", "bin", "TortoiseProc.exe")):
                    return (
                        None,
                        "",
                        "检测到本机已安装 TortoiseSVN，但缺少命令行工具 svn.exe："
                        "请重新运行 TortoiseSVN 安装包 → Modify → 勾选「command line client tools」，"
                        "或安装 SlikSvn",
                    )
    else:
        for cand in (
            f"/opt/homebrew/bin/{kind}",
            f"/usr/local/bin/{kind}",
            f"/usr/bin/{kind}",
            f"/opt/local/bin/{kind}",
        ):
            if os.path.isfile(cand):
                return cand, "system", ""
        if kind == "svn":
            bundled = find_bundled_cli_executable("svn")
            if bundled:
                return bundled, "bundled", ""

    return (
        None,
        "",
        f"未检测到本机 {kind.upper()} 命令行工具，请先安装或在高级选项中填写 {kind}.exe 完整路径或所在 bin 目录",
    )


def _resolve_cli_executable_detailed(kind: str, custom_path: str = "") -> Tuple[Optional[str], str]:
    """解析本机 git / svn 可执行文件路径，兼容完整文件路径、bin 目录、安装根目录及带引号路径，并返回精准诊断信息."""
    exe, _source, diag_msg = _resolve_cli_executable_with_source(kind, custom_path)
    return exe, diag_msg


def _resolve_cli_executable(kind: str, custom_path: str = "") -> Optional[str]:
    exe, _ = _resolve_cli_executable_detailed(kind, custom_path)
    return exe


def detect_vcs_tools(
    custom_git: str = "",
    custom_svn: str = "",
    *,
    force_refresh: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """探测本机或程序内置 Git / SVN 命令行工具可用性与版本（带 60s 缓存避免轮询高频拉起子进程，绝不暴露内部私有路径）."""
    cache_key = (
        str(custom_git or "").strip(),
        str(custom_svn or "").strip(),
        (os.environ.get(BUNDLED_SVN_ENV_OVERRIDE) or "").strip(),
    )
    now_mono = time.monotonic()
    if not force_refresh:
        with _TOOLS_CACHE_LOCK:
            cached = _TOOLS_CACHE.get(cache_key)
            if cached and (now_mono - cached[0]) < _TOOLS_CACHE_TTL_SEC:
                return {k: dict(v) for k, v in cached[1].items()}

    result: Dict[str, Dict[str, Any]] = {}
    for kind, custom in (("git", cache_key[0]), ("svn", cache_key[1])):
        exe, source, diag_msg = _resolve_cli_executable_with_source(kind, custom)
        if not exe:
            result[kind] = {
                "available": False,
                "version": "",
                "source": "",
                "bundled": False,
                "message": diag_msg or f"未检测到本机 {kind.upper()} 命令行工具",
            }
            continue
        try:
            args = [exe, "--version"] if kind == "git" else [exe, "--version", "--quiet"]
            proc = subprocess.run(
                args,
                capture_output=True,
                timeout=8,
                creationflags=_subprocess_creationflags(),
            )
            if proc.returncode == 0:
                out_txt = _decode_process_output(proc.stdout) or _decode_process_output(proc.stderr)
                first_line = out_txt.strip().splitlines()
                ver = first_line[0].strip() if first_line else ""
                is_bundled = source == "bundled"
                if is_bundled:
                    msg = (
                        f"程序内置 SVN {ver}（免额外安装命令行工具）"
                        if ver
                        else "程序内置 SVN 已就绪（免额外安装命令行工具）"
                    )
                else:
                    msg = ver or "已就绪"
                result[kind] = {
                    "available": True,
                    "version": ver,
                    "source": source,
                    "bundled": is_bundled,
                    "message": msg,
                }
            else:
                result[kind] = {
                    "available": False,
                    "version": "",
                    "source": "",
                    "bundled": False,
                    "message": f"指定的 {kind.upper()} 文件无法作为命令行工具运行（请确认指向 {kind}.exe 或所在 bin 目录）",
                }
        except Exception:
            result[kind] = {
                "available": False,
                "version": "",
                "source": "",
                "bundled": False,
                "message": f"指定的 {kind.upper()} 文件无法执行（请确认指向 {kind}.exe 或所在 bin 目录）",
            }

    with _TOOLS_CACHE_LOCK:
        if len(_TOOLS_CACHE) > 32:
            _TOOLS_CACHE.clear()
        _TOOLS_CACHE[cache_key] = (now_mono, {k: dict(v) for k, v in result.items()})
    return result


def _is_valid_sqlite_file(file_path: str) -> bool:
    try:
        if not os.path.isfile(file_path):
            return False
        if os.path.getsize(file_path) < 100:
            return False
        with open(file_path, "rb") as fh:
            return fh.read(16) == SQLITE_MAGIC_HEADER
    except OSError:
        return False


def _read_manifest_sidecar(worktree_dir: str, workspace_rel_path: str) -> Dict[str, Any]:
    mrel = manifest_rel_path_for(workspace_rel_path)
    mpath = os.path.join(worktree_dir, *mrel.split("/"))
    if not os.path.isfile(mpath):
        return {}
    try:
        with open(mpath, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _is_explicit_workspace_file(remote_path: str) -> bool:
    low = str(remote_path or "").strip().lower()
    return low.endswith(".dataog.db") or low.endswith(".db")


def _read_sharded_manifest_file(file_path: str) -> Dict[str, Any]:
    try:
        with open(file_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and str(data.get("schema") or "").startswith("dataog-vcs-sharded/"):
            return data
    except Exception:
        pass
    return {}


def _scan_local_sharded_manifests(worktree_dir: str, remote_path: str) -> List[str]:
    """扫描本地工作副本中的分支命名分片清单 (*.dataog.json)."""
    norm_remote = validate_remote_path(remote_path)
    real_root = os.path.realpath(worktree_dir)

    if _is_explicit_workspace_file(norm_remote):
        return []

    if norm_remote.lower().endswith(SHARDED_MANIFEST_EXT):
        target = os.path.realpath(os.path.join(real_root, *norm_remote.split("/")))
        if target.startswith(real_root + os.sep) and _read_sharded_manifest_file(target):
            return [norm_remote]
        return []

    search_root = (
        os.path.realpath(os.path.join(real_root, *norm_remote.split("/")))
        if norm_remote
        else real_root
    )
    if search_root != real_root and not search_root.startswith(real_root + os.sep):
        return []
    if not os.path.isdir(search_root):
        return []

    found: List[str] = []
    for dirpath, dirnames, filenames in os.walk(search_root):
        dirnames[:] = sorted(d for d in dirnames if d not in (".git", ".svn", "_dataog_dist"))
        for fname in sorted(filenames):
            if not fname.lower().endswith(SHARDED_MANIFEST_EXT):
                continue
            full = os.path.join(dirpath, fname)
            if _read_sharded_manifest_file(full):
                rel = os.path.relpath(full, real_root).replace("\\", "/")
                found.append(rel)
    return found


def _scan_local_workspace_files(worktree_dir: str, remote_path: str) -> List[str]:
    """在本地工作副本中安全扫描目标范围内的所有合法 .dataog.db 文件（返回 POSIX 相对路径）."""
    norm_remote = validate_remote_path(remote_path)
    real_root = os.path.realpath(worktree_dir)

    if _is_explicit_workspace_file(norm_remote):
        target = os.path.realpath(os.path.join(real_root, *norm_remote.split("/")))
        if target.startswith(real_root + os.sep) and _is_valid_sqlite_file(target):
            return [norm_remote]
        return []

    search_root = (
        os.path.realpath(os.path.join(real_root, *norm_remote.split("/")))
        if norm_remote
        else real_root
    )
    if search_root != real_root and not search_root.startswith(real_root + os.sep):
        return []
    if not os.path.isdir(search_root):
        return []

    found: List[str] = []
    for dirpath, dirnames, filenames in os.walk(search_root):
        dirnames[:] = sorted(d for d in dirnames if d not in (".git", ".svn", "_dataog_dist"))
        for fname in sorted(filenames):
            if not fname.lower().endswith(".dataog.db"):
                continue
            full = os.path.join(dirpath, fname)
            if _is_valid_sqlite_file(full):
                rel = os.path.relpath(full, real_root).replace("\\", "/")
                found.append(rel)
    return found


class VcsBackendBase:
    """Git / SVN 抽象驱动接口."""

    provider: str = ""

    def __init__(
        self,
        *,
        repo_url: str,
        worktree_dir: str,
        branch: str = "",
        remote_path: str = "",
        auth_mode: str = "none",
        username: str = "",
        password: str = "",
        ssh_key_path: str = "",
        ssl_verify: bool = True,
        cli_path: str = "",
        extra_redact_paths: Sequence[str] = (),
        pid_hooks: Optional[
            Tuple[Optional[Callable[[int], None]], Optional[Callable[[int], None]]]
        ] = None,
    ) -> None:
        self.repo_url = validate_repo_url(repo_url, self.provider)
        self.worktree_dir = os.path.abspath(worktree_dir)
        self.branch = validate_branch(branch)
        self.remote_path = validate_remote_path(remote_path)
        self.auth_mode = normalize_auth_mode(auth_mode, self.provider)
        self.username = _validate_single_line_text(str(username or "").strip(), "用户名")
        self.password = _validate_single_line_text(str(password or ""), "密码")
        self.ssh_key_path = _validate_single_line_text(str(ssh_key_path or "").strip(), "SSH 私钥路径")
        self.ssl_verify = bool(ssl_verify)
        self.cli_path = _validate_single_line_text(str(cli_path or "").strip(), "命令行工具路径")
        self.extra_redact_paths = tuple(extra_redact_paths or ()) + (self.worktree_dir,)
        self._pid_hooks = pid_hooks

    def set_pid_hooks(
        self,
        on_start: Optional[Callable[[int], None]],
        on_end: Optional[Callable[[int], None]],
    ) -> None:
        """注册/更新 VCS 子进程 PID 生命周期回调（用于 ActivityHub 排除自身 git/svn 进程）."""
        if on_start is None and on_end is None:
            self._pid_hooks = None
        else:
            self._pid_hooks = (on_start, on_end)

    def _run_subprocess(
        self,
        cmd: Sequence[str],
        *,
        cwd: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        input_bytes: Optional[bytes] = None,
        timeout: int = 120,
    ) -> subprocess.CompletedProcess:
        """执行受管 Git / SVN 子进程：启动即登记 PID，退出或超时后严格清理并反注册."""
        cmd_list = list(cmd)
        proc = subprocess.Popen(
            cmd_list,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_subprocess_creationflags(),
        )
        pid = int(getattr(proc, "pid", 0) or 0)
        on_start, on_end = self._pid_hooks if self._pid_hooks else (None, None)
        if pid > 0 and callable(on_start):
            try:
                on_start(pid)
            except Exception:
                pass
        try:
            stdout_b, stderr_b = proc.communicate(input=input_bytes, timeout=timeout)
            return subprocess.CompletedProcess(
                args=cmd_list,
                returncode=int(proc.returncode or 0),
                stdout=stdout_b,
                stderr=stderr_b,
            )
        except subprocess.TimeoutExpired as exc:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                stdout_b, stderr_b = proc.communicate(timeout=5)
            except Exception:
                stdout_b, stderr_b = b"", b""
            raise subprocess.TimeoutExpired(
                cmd=cmd_list,
                timeout=timeout,
                output=stdout_b,
                stderr=stderr_b,
            ) from exc
        except BaseException:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:
                pass
            raise
        finally:
            if pid > 0 and callable(on_end):
                try:
                    on_end(pid)
                except Exception:
                    pass

    def _effective_repo_url(self) -> str:
        if self.repo_url.startswith("~") and not _SAFE_URL_SCHEME_RE.match(self.repo_url):
            return os.path.expanduser(self.repo_url)
        return self.repo_url

    def _expanded_ssh_key_path(self) -> str:
        if not self.ssh_key_path:
            return ""
        return os.path.expanduser(self.ssh_key_path)

    def _secrets(self) -> Tuple[str, ...]:
        out: List[str] = []
        if self.password:
            out.append(self.password)
        return tuple(out)

    def _redact(self, text: str) -> str:
        return _redact_secrets_and_paths(
            text,
            secrets=self._secrets(),
            extra_paths=self.extra_redact_paths,
        )

    def _require_exe(self) -> str:
        exe, diag_msg = _resolve_cli_executable_detailed(self.provider, self.cli_path)
        if not exe:
            raise VcsBackendError(
                diag_msg
                or f"未检测到本机 {self.provider.upper()} 命令行工具，请先安装或在高级选项中填写可执行文件或 bin 目录路径"
            )
        return exe

    def test_connection(self) -> Dict[str, Any]:
        raise NotImplementedError

    def ensure_synced_worktree(self) -> Dict[str, Any]:
        raise NotImplementedError

    def discover_workspaces(self) -> List[VcsFileCandidate]:
        raise NotImplementedError

    def read_file_at_revision(self, rel_path: str, revision: str) -> bytes:
        raise NotImplementedError

    def read_sharded_bundle_at_revision(self, manifest_rel_path: str, revision: str) -> Tuple[Dict[str, bytes], Dict[str, Any]]:
        raise NotImplementedError

    def list_history(self, rel_path: str, limit: int = 30) -> List[VcsRevision]:
        raise NotImplementedError

    def commit_and_push(
        self,
        rel_paths: Sequence[str],
        message: str,
        *,
        deleted_paths: Sequence[str] = (),
        author_name: str = "Data.O.G",
        author_email: str = "dataog@local",
    ) -> Dict[str, Any]:
        raise NotImplementedError

    def get_head_revision(self) -> str:
        raise NotImplementedError

    def list_untracked_rel_paths(self, rel_dir: str = "") -> set[str]:
        """返回工作副本指定目录内尚未纳入版本控制（untracked / unversioned / ignored）的文件相对路径集合."""
        _ = rel_dir
        return set()


class GitBackend(VcsBackendBase):
    """基于原生 git CLI 的零依赖 Git 同步驱动（支持空仓初始化、自动默认分支与免落盘凭据注入）."""

    provider = "git"

    def _build_env_and_prefix(self) -> Tuple[List[str], Dict[str, str]]:
        exe = self._require_exe()
        cmd = [exe, "-c", "core.quotepath=false", "-c", "core.autocrlf=false"]
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GCM_INTERACTIVE"] = "never"
        env["LC_ALL"] = "C"
        # 阻断宿主 IDE/桌面环境注入的交互式弹窗 Askpass 劫持非交互同步
        env.pop("GIT_ASKPASS", None)
        env.pop("SSH_ASKPASS", None)

        if not self.ssl_verify:
            cmd.extend(["-c", "http.sslVerify=false"])

        if self.auth_mode == "password" and (self.username or self.password):
            # 若用户仅填写 Personal Access Token 而留空用户名，自动补充通用非空用户名 "oauth2"（兼容 GitHub/GitLab/Gitea/Gitee）
            eff_user = self.username or ("oauth2" if self.password else "")
            env["DATAOG_VCS_USER"] = eff_user
            env["DATAOG_VCS_PASS"] = self.password
            helper = (
                '!f() { test "$1" = get && '
                'printf "username=%s\\npassword=%s\\n" "$DATAOG_VCS_USER" "$DATAOG_VCS_PASS"; }; f'
            )
            cmd.extend(["-c", "credential.helper=", "-c", f"credential.helper={helper}"])
        elif self.auth_mode == "ssh":
            ssh_parts = ["ssh", "-o", "BatchMode=yes"]
            expanded_key = self._expanded_ssh_key_path()
            if expanded_key:
                if not os.path.isfile(expanded_key):
                    raise VcsBackendError("指定的 SSH 私钥文件不存在")
                # Windows 下 Git 通过 POSIX sh 解析 GIT_SSH_COMMAND，转为正斜杠可兼容带空格或盘符路径
                ssh_key_arg = expanded_key.replace("\\", "/") if os.name == "nt" else expanded_key
                ssh_parts.extend(["-i", ssh_key_arg, "-o", "IdentitiesOnly=yes"])
            if not self.ssl_verify:
                ssh_parts.extend(["-o", "StrictHostKeyChecking=no"])
            else:
                ssh_parts.extend(["-o", "StrictHostKeyChecking=accept-new"])
            env["GIT_SSH_COMMAND"] = " ".join(shlex.quote(p) for p in ssh_parts)

        return cmd, env

    def _run_git(
        self,
        args: Sequence[str],
        *,
        cwd: Optional[str] = None,
        timeout: int = 120,
        binary: bool = False,
        check: bool = True,
    ) -> subprocess.CompletedProcess:
        prefix, env = self._build_env_and_prefix()
        full_cmd = prefix + list(args)
        try:
            proc = self._run_subprocess(
                full_cmd,
                cwd=cwd,
                env=env,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise VcsBackendError(f"Git 命令执行超时（>{timeout}s），请检查网络连接或仓库权限") from exc
        except OSError as exc:
            raise VcsBackendError(f"无法启动 Git 命令: {self._redact(str(exc))}") from exc

        if not binary:
            proc = subprocess.CompletedProcess(
                args=proc.args,
                returncode=proc.returncode,
                stdout=_decode_process_output(proc.stdout),
                stderr=_decode_process_output(proc.stderr),
            )

        if check and proc.returncode != 0:
            raw_err = (
                _decode_process_output(proc.stderr)
                if binary
                else (proc.stderr or proc.stdout or "")
            )
            cleaned = self._redact(raw_err) or f"Git 命令执行失败 (退出码 {proc.returncode})"
            raise VcsBackendError(cleaned)
        return proc

    def _inspect_remote_refs(self) -> Dict[str, Any]:
        eff_url = self._effective_repo_url()
        proc = self._run_git(
            ["ls-remote", "--symref", "--", eff_url],
            timeout=30,
            check=True,
        )
        default_branch = ""
        branches: Dict[str, str] = {}
        for line in (proc.stdout or "").splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("ref: refs/heads/") and "\tHEAD" in line:
                default_branch = line.split("ref: refs/heads/", 1)[1].split("\t", 1)[0].strip()
                continue
            parts = line.split("\t", 1)
            if len(parts) == 2 and parts[1].startswith("refs/heads/"):
                bname = parts[1][len("refs/heads/") :].strip()
                branches[bname] = parts[0].strip()
        # 若远端非空但 HEAD symref 指向未提交的空分支（unborn HEAD），安全回退至实际存在的分支
        if branches and default_branch not in branches:
            default_branch = ""
        if not default_branch:
            if "main" in branches:
                default_branch = "main"
            elif "master" in branches:
                default_branch = "master"
            elif branches:
                default_branch = sorted(branches.keys())[0]
            else:
                default_branch = "main"
        return {
            "empty": len(branches) == 0,
            "default_branch": default_branch,
            "branches": branches,
        }

    def _resolve_target_branch(self, refs_info: Optional[Dict[str, Any]] = None) -> Tuple[str, Dict[str, Any]]:
        info = refs_info if refs_info is not None else self._inspect_remote_refs()
        if self.branch:
            return self.branch, info
        return str(info.get("default_branch") or "main"), info

    def test_connection(self) -> Dict[str, Any]:
        refs_info = self._inspect_remote_refs()
        target_branch, _ = self._resolve_target_branch(refs_info)
        branches_list = sorted(refs_info["branches"].keys())
        head_rev = refs_info["branches"].get(target_branch, "")
        return {
            "ok": True,
            "provider": "git",
            "reachable": True,
            "empty_repo": bool(refs_info["empty"]),
            "default_branch": refs_info["default_branch"],
            "effective_branch": target_branch,
            "branch_exists_on_remote": target_branch in refs_info["branches"],
            "branches": branches_list[:30],
            "remote_revision": head_rev,
            "remote_short_revision": format_short_revision(head_rev, "git"),
            "message": (
                f"Git 仓库连通正常（空仓库，首次提交将自动创建 {target_branch} 分支）"
                if refs_info["empty"]
                else f"Git 仓库连通正常（分支 {target_branch} · 最新 {format_short_revision(head_rev, 'git') or '新分支'}）"
            ),
        }

    def _is_valid_git_worktree(self) -> bool:
        if not os.path.isdir(os.path.join(self.worktree_dir, ".git")):
            return False
        proc = self._run_git(
            ["remote", "get-url", "origin"],
            cwd=self.worktree_dir,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            return False
        cur_url = (proc.stdout or "").strip()
        return cur_url == self._effective_repo_url()

    @staticmethod
    def _unlink_lock_file(lock_path: str) -> None:
        if not os.path.isfile(lock_path):
            return
        try:
            os.unlink(lock_path)
        except PermissionError:
            try:
                os.chmod(lock_path, stat.S_IWRITE | stat.S_IREAD)
                os.unlink(lock_path)
            except OSError:
                pass
        except OSError:
            pass

    def _cleanup_stale_locks(self) -> None:
        """清理异常中断遗留在私有工作副本内的 Git 锁文件（与 SVN cleanup 保持一致）."""
        git_dir = os.path.join(self.worktree_dir, ".git")
        if not os.path.isdir(git_dir):
            return
        for lock_name in ("index.lock", "HEAD.lock", "packed-refs.lock", "shallow.lock", "config.lock"):
            self._unlink_lock_file(os.path.join(git_dir, lock_name))
        refs_dir = os.path.join(git_dir, "refs")
        if os.path.isdir(refs_dir):
            for dirpath, _dirnames, filenames in os.walk(refs_dir):
                for fname in filenames:
                    if fname.endswith(".lock"):
                        self._unlink_lock_file(os.path.join(dirpath, fname))

    def ensure_synced_worktree(self) -> Dict[str, Any]:
        refs_info = self._inspect_remote_refs()
        target_branch, _ = self._resolve_target_branch(refs_info)
        branch_exists = target_branch in refs_info["branches"]
        eff_url = self._effective_repo_url()

        vcs_parent = os.path.dirname(self.worktree_dir)
        os.makedirs(vcs_parent, exist_ok=True)
        _apply_hidden_dir_attrs(vcs_parent)
        if not self._is_valid_git_worktree():
            _rmtree_force(self.worktree_dir)
            self._run_git(
                ["clone", "--no-checkout", "--", eff_url, self.worktree_dir],
                timeout=180,
                check=True,
            )
        else:
            self._cleanup_stale_locks()

        self._run_git(
            ["fetch", "--prune", "origin"],
            cwd=self.worktree_dir,
            timeout=120,
            check=True,
        )

        # 重新核对远端分支（防止 clone/fetch 间刚产生提交）
        if branch_exists:
            self._run_git(
                ["checkout", "-B", target_branch, f"origin/{target_branch}"],
                cwd=self.worktree_dir,
                timeout=60,
                check=True,
            )
            self._run_git(
                ["reset", "--hard", f"origin/{target_branch}"],
                cwd=self.worktree_dir,
                timeout=60,
                check=True,
            )
            self._run_git(
                ["clean", "-fd"],
                cwd=self.worktree_dir,
                timeout=30,
                check=False,
            )
            head_rev = self.get_head_revision()
            return {
                "branch": target_branch,
                "empty_repo": False,
                "branch_exists_on_remote": True,
                "remote_revision": head_rev,
            }

        # 远端为空仓，或目标分支尚未在远端创建
        if refs_info["empty"]:
            eff_branch = target_branch
            if not self.branch:
                sym_proc = self._run_git(
                    ["symbolic-ref", "--short", "HEAD"],
                    cwd=self.worktree_dir,
                    timeout=15,
                    check=False,
                )
                detected = (sym_proc.stdout or "").strip()
                if detected:
                    eff_branch = detected
            self._run_git(
                ["checkout", "-B", eff_branch],
                cwd=self.worktree_dir,
                timeout=30,
                check=True,
            )
            return {
                "branch": eff_branch,
                "empty_repo": True,
                "branch_exists_on_remote": False,
                "remote_revision": "",
            }

        # 非空仓但用户指定了一个尚未存在的新分支：从默认分支切出
        base_branch = refs_info["default_branch"]
        self._run_git(
            ["checkout", "-B", target_branch, f"origin/{base_branch}"],
            cwd=self.worktree_dir,
            timeout=60,
            check=True,
        )
        self._run_git(
            ["reset", "--hard", f"origin/{base_branch}"],
            cwd=self.worktree_dir,
            timeout=60,
            check=True,
        )
        self._run_git(["clean", "-fd"], cwd=self.worktree_dir, timeout=30, check=False)
        return {
            "branch": target_branch,
            "empty_repo": False,
            "branch_exists_on_remote": False,
            "remote_revision": self.get_head_revision(),
        }

    def get_head_revision(self) -> str:
        if not os.path.isdir(os.path.join(self.worktree_dir, ".git")):
            return ""
        proc = self._run_git(
            ["rev-parse", "HEAD"],
            cwd=self.worktree_dir,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            return ""
        return (proc.stdout or "").strip()

    def list_untracked_rel_paths(self, rel_dir: str = "") -> set[str]:
        if not os.path.isdir(os.path.join(self.worktree_dir, ".git")):
            return set()
        clean_dir = validate_remote_path(rel_dir) if rel_dir else ""
        args = ["status", "--porcelain", "--untracked-files=all"]
        if clean_dir:
            args.extend(["--", clean_dir])
        proc = self._run_git(args, cwd=self.worktree_dir, timeout=20, check=False)
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            return set()
        out: set[str] = set()
        for line in (proc.stdout or "").splitlines():
            if len(line) < 4 or not line.startswith("?? "):
                continue
            rel = line[3:].strip().strip('"').replace("\\", "/").strip("/")
            if rel:
                out.add(rel)
        return out

    def discover_workspaces(self) -> List[VcsFileCandidate]:
        candidates: List[VcsFileCandidate] = []

        # 1. 优先扫描分支命名分片工作区 (*.dataog.json)
        sharded_manifests = _scan_local_sharded_manifests(self.worktree_dir, self.remote_path)
        for mrel in sharded_manifests:
            mfull = os.path.join(self.worktree_dir, *mrel.split("/"))
            manifest = _read_sharded_manifest_file(mfull)
            if not manifest:
                continue
            bundle_dir = posix_parent = "/".join(mrel.split("/")[:-1])
            log_target = posix_parent or mrel

            commit_rev = ""
            commit_ts = 0.0
            commit_order = 0
            committed_at = ""
            author = ""
            commit_msg = ""

            proc = self._run_git(
                ["log", "-1", "--format=%H\x1f%ct\x1f%aI\x1f%an\x1f%s", "--", log_target],
                cwd=self.worktree_dir,
                timeout=20,
                check=False,
            )
            if proc.returncode == 0 and (proc.stdout or "").strip():
                parts = proc.stdout.strip().split("\x1f")
                if len(parts) >= 5:
                    commit_rev = parts[0].strip()
                    try:
                        commit_ts = float(parts[1].strip())
                    except ValueError:
                        commit_ts = 0.0
                    _, committed_at = _parse_iso_to_ts(parts[2].strip())
                    author = parts[3].strip()
                    commit_msg = parts[4].strip()
                    if commit_rev:
                        ord_proc = self._run_git(
                            ["rev-list", "--count", commit_rev],
                            cwd=self.worktree_dir,
                            timeout=10,
                            check=False,
                        )
                        if ord_proc.returncode == 0 and (ord_proc.stdout or "").strip().isdigit():
                            commit_order = int(ord_proc.stdout.strip())

            if not commit_ts and manifest.get("committed_at"):
                commit_ts, committed_at = _parse_iso_to_ts(str(manifest.get("committed_at") or ""))
            if not commit_ts and os.path.isfile(mfull):
                commit_ts = os.path.getmtime(mfull)
                committed_at = datetime.datetime.fromtimestamp(commit_ts).strftime("%Y-%m-%d %H:%M:%S")

            candidates.append(
                VcsFileCandidate(
                    rel_path=mrel,
                    file_name=os.path.basename(mrel),
                    size_bytes=int(manifest.get("total_size_bytes") or 0),
                    commit_revision=commit_rev,
                    commit_short_revision=format_short_revision(commit_rev, "git"),
                    commit_timestamp=commit_ts,
                    commit_order=commit_order,
                    committed_at=committed_at,
                    author=author,
                    commit_message=commit_msg,
                    workspace_name=str(manifest.get("workspace_name") or manifest.get("branch_name") or "").strip(),
                    workspace_description=str(manifest.get("workspace_description") or "").strip(),
                    stats=manifest.get("stats") if isinstance(manifest.get("stats"), dict) else {},
                    content_digest=str(manifest.get("content_digest") or "").strip(),
                    bundle_format="sharded",
                    bundle_dir=bundle_dir,
                    bundle_name=str(manifest.get("bundle_name") or "").strip(),
                    total_shards=int(manifest.get("total_shards") or 0),
                )
            )

        # 2. 兼容扫描遗留单体 .dataog.db 文件
        rel_files = _scan_local_workspace_files(self.worktree_dir, self.remote_path)
        for rel in rel_files:
            full = os.path.join(self.worktree_dir, *rel.split("/"))
            size_bytes = os.path.getsize(full) if os.path.isfile(full) else 0
            commit_rev = ""
            commit_ts = 0.0
            commit_order = 0
            committed_at = ""
            author = ""
            commit_msg = ""

            log_paths = [rel]
            mrel = manifest_rel_path_for(rel)
            if os.path.isfile(os.path.join(self.worktree_dir, *mrel.split("/"))):
                log_paths.append(mrel)

            proc = self._run_git(
                ["log", "-1", "--format=%H\x1f%ct\x1f%aI\x1f%an\x1f%s", "--", *log_paths],
                cwd=self.worktree_dir,
                timeout=20,
                check=False,
            )
            if proc.returncode == 0 and (proc.stdout or "").strip():
                parts = proc.stdout.strip().split("\x1f")
                if len(parts) >= 5:
                    commit_rev = parts[0].strip()
                    try:
                        commit_ts = float(parts[1].strip())
                    except ValueError:
                        commit_ts = 0.0
                    _, committed_at = _parse_iso_to_ts(parts[2].strip())
                    author = parts[3].strip()
                    commit_msg = parts[4].strip()
                    if commit_rev:
                        ord_proc = self._run_git(
                            ["rev-list", "--count", commit_rev],
                            cwd=self.worktree_dir,
                            timeout=10,
                            check=False,
                        )
                        if ord_proc.returncode == 0 and (ord_proc.stdout or "").strip().isdigit():
                            commit_order = int(ord_proc.stdout.strip())

            manifest = _read_manifest_sidecar(self.worktree_dir, rel)
            if not commit_ts and manifest.get("committed_at"):
                commit_ts, committed_at = _parse_iso_to_ts(str(manifest.get("committed_at") or ""))
            if not commit_ts and os.path.isfile(full):
                commit_ts = os.path.getmtime(full)
                committed_at = datetime.datetime.fromtimestamp(commit_ts).strftime("%Y-%m-%d %H:%M:%S")

            candidates.append(
                VcsFileCandidate(
                    rel_path=rel,
                    file_name=os.path.basename(rel),
                    size_bytes=size_bytes,
                    commit_revision=commit_rev,
                    commit_short_revision=format_short_revision(commit_rev, "git"),
                    commit_timestamp=commit_ts,
                    commit_order=commit_order,
                    committed_at=committed_at,
                    author=author,
                    commit_message=commit_msg,
                    workspace_name=str(manifest.get("workspace_name") or "").strip(),
                    workspace_description=str(manifest.get("workspace_description") or "").strip(),
                    stats=manifest.get("stats") if isinstance(manifest.get("stats"), dict) else {},
                    content_digest=str(manifest.get("content_digest") or "").strip(),
                    bundle_format="legacy_db",
                )
            )

        candidates.sort(
            key=lambda c: (
                c.commit_order,
                c.commit_timestamp,
                c.committed_at,
                1 if c.bundle_format == "sharded" else 0,
                c.rel_path,
            ),
            reverse=True,
        )
        return candidates

    def read_file_at_revision(self, rel_path: str, revision: str) -> bytes:
        clean_rev = validate_revision(revision, "git")
        clean_rel = validate_remote_path(rel_path)
        if not clean_rel:
            raise ValueError("工作区文件路径不能为空")
        proc = self._run_git(
            ["show", f"{clean_rev}:{clean_rel}"],
            cwd=self.worktree_dir,
            timeout=60,
            binary=True,
            check=True,
        )
        return bytes(proc.stdout or b"")

    def read_sharded_bundle_at_revision(
        self,
        manifest_rel_path: str,
        revision: str,
    ) -> Tuple[Dict[str, bytes], Dict[str, Any]]:
        clean_rev = validate_revision(revision, "git")
        clean_manifest = validate_remote_path(manifest_rel_path)
        if not clean_manifest:
            raise ValueError("分片清单路径不能为空")
        bundle_dir = "/".join(clean_manifest.split("/")[:-1])
        manifest_name = os.path.basename(clean_manifest)
        archive_targets = [bundle_dir] if bundle_dir else [clean_manifest]
        proc = self._run_git(
            ["archive", "--format=tar", clean_rev, "--", *archive_targets],
            cwd=self.worktree_dir,
            timeout=120,
            binary=True,
            check=True,
        )
        files_map: Dict[str, bytes] = {}
        prefix = f"{bundle_dir}/" if bundle_dir else ""
        with tarfile.open(fileobj=io.BytesIO(bytes(proc.stdout or b"")), mode="r:*") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                mname = member.name.replace("\\", "/").lstrip("./")
                if prefix and mname.startswith(prefix):
                    inner = mname[len(prefix) :]
                else:
                    inner = mname
                fobj = tf.extractfile(member)
                if fobj is not None:
                    files_map[inner] = fobj.read()
        if manifest_name not in files_map:
            raise ValueError(f"历史版本 {format_short_revision(clean_rev, 'git')} 中未找到分片清单 {manifest_name}")
        manifest = json.loads(files_map[manifest_name].decode("utf-8"))
        return files_map, manifest

    def list_history(self, rel_path: str, limit: int = 30) -> List[VcsRevision]:
        clean_rel = validate_remote_path(rel_path)
        eff_limit = max(1, min(int(limit or 30), 200))
        args = ["log", f"-n{eff_limit}", "--format=%H\x1f%an\x1f%aI\x1f%s"]
        if clean_rel:
            if clean_rel.lower().endswith(SHARDED_MANIFEST_EXT):
                bundle_dir = "/".join(clean_rel.split("/")[:-1])
                args.extend(["--", bundle_dir or clean_rel])
            else:
                args.extend(["--", clean_rel, manifest_rel_path_for(clean_rel)])
        proc = self._run_git(
            args,
            cwd=self.worktree_dir,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0:
            return []
        revs: List[VcsRevision] = []
        for line in (proc.stdout or "").splitlines():
            if not line.strip():
                continue
            parts = line.split("\x1f")
            if len(parts) < 4:
                continue
            sha = parts[0].strip()
            _, ts_str = _parse_iso_to_ts(parts[2].strip())
            revs.append(
                VcsRevision(
                    revision=sha,
                    short_revision=format_short_revision(sha, "git"),
                    author=parts[1].strip(),
                    committed_at=ts_str,
                    message=parts[3].strip(),
                )
            )
        return revs

    def commit_and_push(
        self,
        rel_paths: Sequence[str],
        message: str,
        *,
        deleted_paths: Sequence[str] = (),
        author_name: str = "Data.O.G",
        author_email: str = "dataog@local",
    ) -> Dict[str, Any]:
        clean_paths = [validate_remote_path(p) for p in rel_paths if str(p or "").strip()]
        clean_deleted = [validate_remote_path(p) for p in deleted_paths if str(p or "").strip()]
        all_paths = [*clean_paths, *clean_deleted]
        if not all_paths:
            raise ValueError("缺少要提交的工作区文件")

        eff_author = _validate_single_line_text((author_name or "").strip() or self.username or "Data.O.G", "提交署名")
        eff_email = _validate_single_line_text((author_email or "").strip() or "dataog@local", "提交邮箱")
        eff_msg = ((message or "").replace("\x00", "").strip()) or "[Data.O.G] 自动保存工作区"

        # 分批暂存新增/修改与删除路径，避免 Windows 命令行长度上限
        for idx in range(0, len(clean_paths), 60):
            batch = clean_paths[idx : idx + 60]
            self._run_git(["add", "--", *batch], cwd=self.worktree_dir, timeout=60, check=True)
        for idx in range(0, len(clean_deleted), 60):
            batch = clean_deleted[idx : idx + 60]
            self._run_git(
                ["rm", "-f", "--ignore-unmatch", "--", *batch],
                cwd=self.worktree_dir,
                timeout=60,
                check=False,
            )

        st_out_lines: List[str] = []
        for idx in range(0, len(all_paths), 60):
            batch = all_paths[idx : idx + 60]
            st = self._run_git(
                ["status", "--porcelain", "--", *batch],
                cwd=self.worktree_dir,
                timeout=20,
                check=True,
            )
            if (st.stdout or "").strip():
                st_out_lines.append((st.stdout or "").strip())

        if not st_out_lines:
            cur_rev = self.get_head_revision()
            return {
                "committed": False,
                "revision": cur_rev,
                "short_revision": format_short_revision(cur_rev, "git"),
                "author": eff_author,
                "committed_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "message": eff_msg,
            }

        commit_cmd = [
            "-c",
            f"user.name={eff_author}",
            "-c",
            f"user.email={eff_email}",
            "commit",
            "-m",
            eff_msg,
        ]
        if len(all_paths) <= 40:
            commit_cmd.extend(["--", *all_paths])
        self._run_git(commit_cmd, cwd=self.worktree_dir, timeout=90, check=True)

        # 获取当前分支名并推送至远端
        br_proc = self._run_git(
            ["symbolic-ref", "--short", "HEAD"],
            cwd=self.worktree_dir,
            timeout=15,
            check=False,
        )
        cur_branch = (br_proc.stdout or "").strip() or self.branch or "main"

        push_proc = self._run_git(
            ["push", "-u", "origin", f"HEAD:refs/heads/{cur_branch}"],
            cwd=self.worktree_dir,
            timeout=180,
            check=False,
        )
        if push_proc.returncode != 0:
            raw_err = push_proc.stderr or push_proc.stdout or ""
            cleaned = self._redact(raw_err)
            low = raw_err.lower()
            if any(
                tok in low
                for tok in (
                    "non-fast-forward",
                    "fetch first",
                    "rejected",
                    "tip of your current branch is behind",
                    "failed to push some refs",
                )
            ):
                raise VcsPushConflictError(cleaned or "远端仓库存在更新提交，正在尝试合并后重试")
            raise VcsBackendError(cleaned or "Git 推送失败")

        new_rev = self.get_head_revision()
        return {
            "committed": True,
            "revision": new_rev,
            "short_revision": format_short_revision(new_rev, "git"),
            "author": eff_author,
            "committed_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "message": eff_msg,
        }


class SvnBackend(VcsBackendBase):
    """基于原生 svn CLI (--xml 结构化解析) 的零依赖 SVN 同步驱动."""

    provider = "svn"

    @staticmethod
    def _build_svn_env() -> Dict[str, str]:
        """构造 SVN 子进程环境：使用 LC_MESSAGES=C/LANGUAGE=C 统一英文诊断，同时保留 UTF-8 LC_CTYPE 避免中文路径或消息 E000022."""
        env = dict(os.environ)
        orig_lc_all = env.pop("LC_ALL", "").strip()
        cur_ctype = (env.get("LC_CTYPE") or "").strip()
        if "utf" not in cur_ctype.lower():
            utf8_cand = ""
            for cand in (orig_lc_all, (env.get("LANG") or "").strip()):
                if cand and "utf" in cand.lower():
                    utf8_cand = cand
                    break
            if utf8_cand:
                env["LC_CTYPE"] = utf8_cand
            elif os.name != "nt":
                if sys.platform == "darwin":
                    env["LC_CTYPE"] = "UTF-8"
                else:
                    chosen = ""
                    for loc_name, marker_paths in (
                        ("C.UTF-8", ("/usr/lib/locale/C.utf8", "/usr/lib/locale/C.UTF-8")),
                        ("en_US.UTF-8", ("/usr/lib/locale/en_US.utf8", "/usr/lib/locale/en_US.UTF-8")),
                    ):
                        if any(os.path.exists(p) for p in marker_paths):
                            chosen = loc_name
                            break
                    if chosen:
                        env["LC_CTYPE"] = chosen
                    elif cur_ctype.upper() in ("C", "POSIX"):
                        env.pop("LC_CTYPE", None)
            elif cur_ctype.upper() in ("C", "POSIX"):
                env.pop("LC_CTYPE", None)
        env["LC_MESSAGES"] = "C"
        env["LANGUAGE"] = "C"
        return env

    def _build_auth_args(
        self,
        *,
        include_auth: bool = True,
        use_stdin_password: bool = True,
        use_modern_trust_flag: bool = True,
    ) -> Tuple[List[str], Optional[bytes]]:
        if not include_auth:
            return [], None
        args = ["--non-interactive", "--no-auth-cache"]
        if not self.ssl_verify:
            if use_modern_trust_flag:
                args.append(f"--trust-server-cert-failures={_SVN_TRUST_ALL_FAILURES}")
            else:
                args.append("--trust-server-cert")
        stdin_bytes: Optional[bytes] = None
        if self.auth_mode == "password" and (self.username or self.password):
            if self.username:
                args.extend(["--username", self.username])
            if self.password:
                if use_stdin_password:
                    args.append("--password-from-stdin")
                    stdin_bytes = self.password.encode("utf-8")
                else:
                    args.extend(["--password", self.password])
        return args, stdin_bytes

    def _run_svn(
        self,
        sub_args: Sequence[str],
        *,
        cwd: Optional[str] = None,
        timeout: int = 120,
        binary: bool = False,
        check: bool = True,
        network: bool = True,
    ) -> subprocess.CompletedProcess:
        exe = self._require_exe()
        env = self._build_svn_env()

        sub_list = list(sub_args)
        subcmd = str(sub_list[0] or "").strip().lower() if sub_list else ""
        # 严格本地子命令（add / revert / cleanup 等）在真实 SVN CLI 中严禁附带认证或 --non-interactive 选项
        include_auth = bool(network) and (subcmd not in _SVN_LOCAL_ONLY_SUBCOMMANDS)

        def _invoke(use_stdin_pwd: bool, use_modern_trust: bool) -> subprocess.CompletedProcess:
            auth_args, stdin_bytes = self._build_auth_args(
                include_auth=include_auth,
                use_stdin_password=use_stdin_pwd,
                use_modern_trust_flag=use_modern_trust,
            )
            # 严格遵循标准 svn <subcommand> [options] [args] 顺序
            if sub_list:
                cmd = [exe, sub_list[0], *auth_args, *sub_list[1:]]
            else:
                cmd = [exe, *auth_args]
            try:
                proc = self._run_subprocess(
                    cmd,
                    cwd=cwd,
                    env=env,
                    input_bytes=stdin_bytes,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired as exc:
                raise VcsBackendError(f"SVN 命令执行超时（>{timeout}s），请检查网络连接或仓库权限") from exc
            except OSError as exc:
                raise VcsBackendError(f"无法启动 SVN 命令: {self._redact(str(exc))}") from exc

            if not binary:
                proc = subprocess.CompletedProcess(
                    args=proc.args,
                    returncode=proc.returncode,
                    stdout=_decode_process_output(proc.stdout),
                    stderr=_decode_process_output(proc.stderr),
                )
            return proc

        use_stdin = True
        use_modern_trust = True
        proc = _invoke(use_stdin, use_modern_trust)

        # 兼容旧版企业 SVN 客户端（SVN < 1.10 不支持 --password-from-stdin；SVN < 1.9 不支持 --trust-server-cert-failures）
        for _ in range(2):
            if proc.returncode == 0 or not include_auth:
                break
            err_txt = (
                _decode_process_output(proc.stderr)
                if binary
                else (proc.stderr or "")
            ).lower()
            is_opt_err = ("invalid option" in err_txt) or ("unknown option" in err_txt)
            if not is_opt_err:
                break
            changed_flag = False
            if use_stdin and self.auth_mode == "password" and self.password and "password-from-stdin" in err_txt:
                use_stdin = False
                changed_flag = True
            if use_modern_trust and (not self.ssl_verify) and "trust-server-cert-failures" in err_txt:
                use_modern_trust = False
                changed_flag = True
            if not changed_flag:
                break
            proc = _invoke(use_stdin, use_modern_trust)

        if check and proc.returncode != 0:
            raw_err = (
                _decode_process_output(proc.stderr)
                if binary
                else (proc.stderr or proc.stdout or "")
            )
            cleaned = self._redact(raw_err) or f"SVN 命令执行失败 (退出码 {proc.returncode})"
            raise VcsBackendError(cleaned)
        return proc

    @staticmethod
    def _parse_svn_info_xml(xml_text: str) -> Dict[str, Any]:
        if not (xml_text or "").strip():
            return {}
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return {}
        entry = root.find("entry")
        if entry is None:
            return {}
        url_el = entry.find("url")
        repo_root_el = entry.find("repository/root")
        commit_el = entry.find("commit")
        commit_rev = commit_el.attrib.get("revision", "") if commit_el is not None else ""
        author_el = commit_el.find("author") if commit_el is not None else None
        date_el = commit_el.find("date") if commit_el is not None else None
        ts, fmt = _parse_iso_to_ts(date_el.text if date_el is not None and date_el.text else "")
        return {
            "revision": str(entry.attrib.get("revision") or commit_rev or ""),
            "url": (url_el.text or "").strip() if url_el is not None else "",
            "repo_root": (repo_root_el.text or "").strip() if repo_root_el is not None else "",
            "commit_revision": str(commit_rev or ""),
            "author": (author_el.text or "").strip() if author_el is not None else "",
            "commit_timestamp": ts,
            "committed_at": fmt,
        }

    def _remote_sub_url(self, rel_path: str = "") -> str:
        base = self._effective_repo_url().rstrip("/")
        clean = validate_remote_path(rel_path)
        if not clean:
            return base
        encoded = "/".join(quote(seg, safe="-._~") for seg in clean.split("/"))
        return f"{base}/{encoded}"

    def test_connection(self) -> Dict[str, Any]:
        eff_url = self._effective_repo_url()
        proc = self._run_svn(["info", "--xml", eff_url], timeout=30, check=True, network=True)
        info = self._parse_svn_info_xml(proc.stdout or "")
        rev = info.get("revision") or info.get("commit_revision") or ""
        default_br = derive_svn_branch_name(eff_url)
        eff_br = self.branch or default_br

        # 尽量只读预览远端已存在的工作区文件（同时兼容分支分片 .dataog.json 与遗留 .dataog.db）
        preview_files: List[Dict[str, Any]] = []
        list_target = self._remote_sub_url(
            "" if _is_explicit_workspace_file(self.remote_path) else self.remote_path
        )
        list_proc = self._run_svn(["list", "--xml", "-R", list_target], timeout=30, check=False, network=True)
        if list_proc.returncode == 0 and (list_proc.stdout or "").strip():
            try:
                root = ET.fromstring(list_proc.stdout)
                for entry in root.findall(".//entry"):
                    if entry.attrib.get("kind") != "file":
                        continue
                    name_el = entry.find("name")
                    rel_name = (name_el.text or "").strip() if name_el is not None else ""
                    low_name = rel_name.lower()
                    if not (low_name.endswith(".dataog.db") or low_name.endswith(SHARDED_MANIFEST_EXT)):
                        continue
                    commit_el = entry.find("commit")
                    crev = commit_el.attrib.get("revision", "") if commit_el is not None else ""
                    date_el = commit_el.find("date") if commit_el is not None else None
                    ts, fmt = _parse_iso_to_ts(date_el.text if date_el is not None and date_el.text else "")
                    full_rel = (
                        f"{self.remote_path}/{rel_name}".strip("/")
                        if self.remote_path and not _is_explicit_workspace_file(self.remote_path)
                        else rel_name
                    )
                    preview_files.append(
                        {
                            "rel_path": full_rel,
                            "file_name": os.path.basename(rel_name),
                            "bundle_format": "sharded" if low_name.endswith(SHARDED_MANIFEST_EXT) else "legacy_db",
                            "commit_revision": crev,
                            "commit_short_revision": format_short_revision(crev, "svn"),
                            "committed_at": fmt,
                            "_ord": int(crev) if crev.isdigit() else 0,
                            "_ts": ts,
                        }
                    )
                preview_files.sort(key=lambda x: (x["_ord"], x["_ts"], x["rel_path"]), reverse=True)
                for item in preview_files:
                    item.pop("_ord", None)
                    item.pop("_ts", None)
            except ET.ParseError:
                pass

        return {
            "ok": True,
            "provider": "svn",
            "reachable": True,
            "empty_repo": rev in ("", "0"),
            "default_branch": default_br,
            "effective_branch": eff_br,
            "remote_revision": rev,
            "remote_short_revision": format_short_revision(rev, "svn"),
            "discovered_workspaces": preview_files[:20],
            "message": (
                f"SVN 仓库连通正常（分支 {eff_br} · 最新版本 {format_short_revision(rev, 'svn') or 'r0'}"
                + (f"，发现 {len(preview_files)} 个工作区" if preview_files else "）")
                + ("）" if preview_files else "")
            ),
        }

    def _is_valid_svn_worktree(self) -> bool:
        if not os.path.isdir(os.path.join(self.worktree_dir, ".svn")):
            return False
        proc = self._run_svn(
            ["info", "--xml", _escape_svn_peg_path(self.worktree_dir)],
            timeout=20,
            check=False,
            network=False,
        )
        if proc.returncode != 0:
            return False
        info = self._parse_svn_info_xml(proc.stdout or "")
        cur_url = _normalize_svn_url_for_compare(info.get("url") or "")
        exp_url = _normalize_svn_url_for_compare(self._effective_repo_url())
        return bool(cur_url) and cur_url == exp_url

    def _remove_unversioned_entries(self) -> None:
        """安全清理 SVN 工作副本内所有未纳管 (unversioned / ignored) 残留文件与目录（对齐 git clean -fd，绝不触碰 .svn）."""
        if not os.path.isdir(os.path.join(self.worktree_dir, ".svn")):
            return
        st_proc = self._run_svn(
            ["status", "--xml", "--no-ignore", _escape_svn_peg_path(self.worktree_dir)],
            cwd=self.worktree_dir,
            timeout=30,
            check=False,
            network=False,
        )
        if st_proc.returncode != 0 or not (st_proc.stdout or "").strip():
            return
        try:
            root = ET.fromstring(st_proc.stdout)
        except ET.ParseError:
            return

        real_wt = os.path.realpath(self.worktree_dir)
        norm_wt = os.path.normcase(real_wt)
        norm_sep = os.path.normcase(os.sep)
        for entry in root.findall(".//entry"):
            ep = entry.attrib.get("path", "")
            wc = entry.find("wc-status")
            item = wc.attrib.get("item", "") if wc is not None else ""
            if not ep or item not in ("unversioned", "ignored"):
                continue
            cand_abs = ep if os.path.isabs(ep) else os.path.join(self.worktree_dir, ep)
            real_ep = os.path.realpath(cand_abs)
            norm_ep = os.path.normcase(real_ep)
            if not norm_ep.startswith(norm_wt + norm_sep):
                continue
            rel_parts = os.path.relpath(real_ep, real_wt).replace("\\", "/").split("/")
            if ".svn" in rel_parts or ".." in rel_parts:
                continue
            if not os.path.lexists(real_ep):
                continue
            try:
                if os.path.isdir(real_ep) and not os.path.islink(real_ep):
                    _rmtree_force(real_ep)
                else:
                    try:
                        os.chmod(real_ep, stat.S_IWRITE | stat.S_IREAD)
                    except OSError:
                        pass
                    os.unlink(real_ep)
            except OSError:
                pass

    def list_untracked_rel_paths(self, rel_dir: str = "") -> set[str]:
        if not os.path.isdir(os.path.join(self.worktree_dir, ".svn")):
            return set()
        clean_dir = validate_remote_path(rel_dir) if rel_dir else ""
        target_abs = (
            os.path.join(self.worktree_dir, *clean_dir.split("/"))
            if clean_dir
            else self.worktree_dir
        )
        if not os.path.exists(target_abs):
            target_abs = self.worktree_dir
        st_proc = self._run_svn(
            ["status", "--xml", "--no-ignore", _escape_svn_peg_path(target_abs)],
            cwd=self.worktree_dir,
            timeout=30,
            check=False,
            network=False,
        )
        if st_proc.returncode != 0 or not (st_proc.stdout or "").strip():
            return set()
        try:
            root = ET.fromstring(st_proc.stdout)
        except ET.ParseError:
            return set()

        real_wt = os.path.realpath(self.worktree_dir)
        norm_wt = os.path.normcase(real_wt)
        norm_sep = os.path.normcase(os.sep)
        prefix = f"{clean_dir}/" if clean_dir else ""
        untracked: set[str] = set()
        for entry in root.findall(".//entry"):
            ep = entry.attrib.get("path", "")
            wc = entry.find("wc-status")
            item = wc.attrib.get("item", "") if wc is not None else ""
            if not ep or item not in ("unversioned", "ignored"):
                continue
            cand_abs = ep if os.path.isabs(ep) else os.path.join(self.worktree_dir, ep)
            real_ep = os.path.realpath(cand_abs)
            if not os.path.normcase(real_ep).startswith(norm_wt + norm_sep):
                continue
            if os.path.isdir(real_ep) and not os.path.islink(real_ep):
                for cur_root, dirnames, filenames in os.walk(real_ep):
                    dirnames[:] = sorted(d for d in dirnames if d not in (".git", ".svn"))
                    for fn in filenames:
                        full = os.path.join(cur_root, fn)
                        rel_p = os.path.relpath(full, real_wt).replace("\\", "/")
                        if not prefix or rel_p == clean_dir or rel_p.startswith(prefix):
                            untracked.add(rel_p)
            elif os.path.isfile(real_ep):
                rel_p = os.path.relpath(real_ep, real_wt).replace("\\", "/")
                if not prefix or rel_p == clean_dir or rel_p.startswith(prefix):
                    untracked.add(rel_p)
        return untracked

    def ensure_synced_worktree(self) -> Dict[str, Any]:
        vcs_parent = os.path.dirname(self.worktree_dir)
        os.makedirs(vcs_parent, exist_ok=True)
        _apply_hidden_dir_attrs(vcs_parent)
        eff_url = self._effective_repo_url()
        wc_arg = _escape_svn_peg_path(self.worktree_dir)
        if not self._is_valid_svn_worktree():
            _rmtree_force(self.worktree_dir)
            self._run_svn(["checkout", eff_url, self.worktree_dir], timeout=180, check=True, network=True)
        else:
            # 清理异常中断可能遗留的工作副本锁，还原并彻底清理未纳管残留后再更新至最新；
            # Windows 下如遇杀毒/EDR 瞬时占用 (.svn/tmp E720005 / E155004) 自动 cleanup + 短退避重试
            self._run_svn(["cleanup", wc_arg], timeout=60, check=False, network=False)
            self._run_svn(["revert", "-R", wc_arg], timeout=60, check=False, network=False)
            self._remove_unversioned_entries()
            for upd_attempt in range(3):
                try:
                    self._run_svn(
                        ["update", "--accept", "theirs-full", wc_arg],
                        timeout=180,
                        check=True,
                        network=True,
                    )
                    break
                except VcsBackendError as exc:
                    low_err = str(exc or "").lower()
                    is_transient_lock = any(
                        tok in low_err
                        for tok in (
                            "e720005",
                            "e155004",
                            "e155037",
                            "access is denied",
                            "拒绝访问",
                            "working copy",
                            "locked",
                        )
                    )
                    if not is_transient_lock or upd_attempt >= 2:
                        raise
                    time.sleep(0.25 * (upd_attempt + 1))
                    self._run_svn(["cleanup", wc_arg], timeout=60, check=False, network=False)
            self._remove_unversioned_entries()

        head_rev = self.get_head_revision()
        eff_branch = self.branch or derive_svn_branch_name(eff_url)
        return {
            "branch": eff_branch,
            "empty_repo": head_rev in ("", "0"),
            "remote_revision": head_rev,
        }

    def get_head_revision(self) -> str:
        if not os.path.isdir(os.path.join(self.worktree_dir, ".svn")):
            return ""
        proc = self._run_svn(
            ["info", "--xml", _escape_svn_peg_path(self.worktree_dir)],
            timeout=20,
            check=False,
            network=False,
        )
        if proc.returncode != 0:
            return ""
        info = self._parse_svn_info_xml(proc.stdout or "")
        return str(info.get("revision") or info.get("commit_revision") or "")

    def discover_workspaces(self) -> List[VcsFileCandidate]:
        candidates: List[VcsFileCandidate] = []

        # 1. 优先扫描分支命名分片清单 (*.dataog.json)
        sharded_manifests = _scan_local_sharded_manifests(self.worktree_dir, self.remote_path)
        for mrel in sharded_manifests:
            mfull = os.path.join(self.worktree_dir, *mrel.split("/"))
            manifest = _read_sharded_manifest_file(mfull)
            if not manifest:
                continue
            bundle_dir = "/".join(mrel.split("/")[:-1])
            bundle_abs = os.path.join(self.worktree_dir, *bundle_dir.split("/")) if bundle_dir else mfull
            mproc = self._run_svn(
                ["info", "--xml", _escape_svn_peg_path(mfull)],
                timeout=20,
                check=False,
                network=False,
            )
            info = self._parse_svn_info_xml(mproc.stdout or "") if mproc.returncode == 0 else {}
            if bundle_dir and os.path.isdir(bundle_abs):
                dproc = self._run_svn(
                    ["info", "--xml", _escape_svn_peg_path(bundle_abs)],
                    timeout=20,
                    check=False,
                    network=False,
                )
                dinfo = self._parse_svn_info_xml(dproc.stdout or "") if dproc.returncode == 0 else {}
                d_rev = str(dinfo.get("commit_revision") or dinfo.get("revision") or "")
                m_rev = str(info.get("commit_revision") or info.get("revision") or "")
                if (d_rev.isdigit() and (not m_rev.isdigit() or int(d_rev) > int(m_rev))) or (
                    float(dinfo.get("commit_timestamp") or 0.0) > float(info.get("commit_timestamp") or 0.0)
                ):
                    info = dinfo

            commit_rev = str(info.get("commit_revision") or info.get("revision") or "")
            commit_ts = float(info.get("commit_timestamp") or 0.0)
            committed_at = str(info.get("committed_at") or "")
            author = str(info.get("author") or "")
            if not commit_ts and manifest.get("committed_at"):
                commit_ts, committed_at = _parse_iso_to_ts(str(manifest.get("committed_at") or ""))
            if not commit_ts and os.path.isfile(mfull):
                commit_ts = os.path.getmtime(mfull)
                committed_at = datetime.datetime.fromtimestamp(commit_ts).strftime("%Y-%m-%d %H:%M:%S")

            candidates.append(
                VcsFileCandidate(
                    rel_path=mrel,
                    file_name=os.path.basename(mrel),
                    size_bytes=int(manifest.get("total_size_bytes") or 0),
                    commit_revision=commit_rev,
                    commit_short_revision=format_short_revision(commit_rev, "svn"),
                    commit_timestamp=commit_ts,
                    commit_order=int(commit_rev) if commit_rev.isdigit() else 0,
                    committed_at=committed_at,
                    author=author,
                    commit_message="",
                    workspace_name=str(manifest.get("workspace_name") or manifest.get("branch_name") or "").strip(),
                    workspace_description=str(manifest.get("workspace_description") or "").strip(),
                    stats=manifest.get("stats") if isinstance(manifest.get("stats"), dict) else {},
                    content_digest=str(manifest.get("content_digest") or "").strip(),
                    bundle_format="sharded",
                    bundle_dir=bundle_dir,
                    bundle_name=str(manifest.get("bundle_name") or "").strip(),
                    total_shards=int(manifest.get("total_shards") or 0),
                )
            )

        # 2. 兼容扫描遗留单体 .dataog.db 文件
        rel_files = _scan_local_workspace_files(self.worktree_dir, self.remote_path)
        for rel in rel_files:
            full = os.path.join(self.worktree_dir, *rel.split("/"))
            size_bytes = os.path.getsize(full) if os.path.isfile(full) else 0
            proc = self._run_svn(
                ["info", "--xml", _escape_svn_peg_path(full)],
                timeout=20,
                check=False,
                network=False,
            )
            info = self._parse_svn_info_xml(proc.stdout or "") if proc.returncode == 0 else {}
            mrel = manifest_rel_path_for(rel)
            mfull = os.path.join(self.worktree_dir, *mrel.split("/"))
            if os.path.isfile(mfull):
                mproc = self._run_svn(
                    ["info", "--xml", _escape_svn_peg_path(mfull)],
                    timeout=20,
                    check=False,
                    network=False,
                )
                minfo = self._parse_svn_info_xml(mproc.stdout or "") if mproc.returncode == 0 else {}
                m_rev = str(minfo.get("commit_revision") or minfo.get("revision") or "")
                db_rev = str(info.get("commit_revision") or info.get("revision") or "")
                if (m_rev.isdigit() and (not db_rev.isdigit() or int(m_rev) > int(db_rev))) or (
                    float(minfo.get("commit_timestamp") or 0.0) > float(info.get("commit_timestamp") or 0.0)
                ):
                    info = minfo
            commit_rev = str(info.get("commit_revision") or info.get("revision") or "")
            commit_ts = float(info.get("commit_timestamp") or 0.0)
            committed_at = str(info.get("committed_at") or "")
            author = str(info.get("author") or "")

            manifest = _read_manifest_sidecar(self.worktree_dir, rel)
            if not commit_ts and manifest.get("committed_at"):
                commit_ts, committed_at = _parse_iso_to_ts(str(manifest.get("committed_at") or ""))
            if not commit_ts and os.path.isfile(full):
                commit_ts = os.path.getmtime(full)
                committed_at = datetime.datetime.fromtimestamp(commit_ts).strftime("%Y-%m-%d %H:%M:%S")

            candidates.append(
                VcsFileCandidate(
                    rel_path=rel,
                    file_name=os.path.basename(rel),
                    size_bytes=size_bytes,
                    commit_revision=commit_rev,
                    commit_short_revision=format_short_revision(commit_rev, "svn"),
                    commit_timestamp=commit_ts,
                    commit_order=int(commit_rev) if commit_rev.isdigit() else 0,
                    committed_at=committed_at,
                    author=author,
                    commit_message="",
                    workspace_name=str(manifest.get("workspace_name") or "").strip(),
                    workspace_description=str(manifest.get("workspace_description") or "").strip(),
                    stats=manifest.get("stats") if isinstance(manifest.get("stats"), dict) else {},
                    content_digest=str(manifest.get("content_digest") or "").strip(),
                    bundle_format="legacy_db",
                )
            )

        candidates.sort(
            key=lambda c: (
                c.commit_order,
                c.commit_timestamp,
                1 if c.bundle_format == "sharded" else 0,
                c.rel_path,
            ),
            reverse=True,
        )
        return candidates

    def read_file_at_revision(self, rel_path: str, revision: str) -> bytes:
        clean_rev = validate_revision(revision, "svn")
        clean_rel = validate_remote_path(rel_path)
        if not clean_rel:
            raise ValueError("工作区文件路径不能为空")
        full = os.path.join(self.worktree_dir, *clean_rel.split("/"))
        remote_target = f"{self._remote_sub_url(clean_rel)}@{clean_rev}"
        if os.path.exists(full):
            local_proc = self._run_svn(
                ["cat", "-r", clean_rev, _escape_svn_peg_path(full)],
                cwd=self.worktree_dir if os.path.isdir(self.worktree_dir) else None,
                timeout=60,
                binary=True,
                check=False,
                network=True,
            )
            if local_proc.returncode == 0 and local_proc.stdout:
                return bytes(local_proc.stdout)
        proc = self._run_svn(
            ["cat", "-r", clean_rev, remote_target],
            cwd=self.worktree_dir if os.path.isdir(self.worktree_dir) else None,
            timeout=60,
            binary=True,
            check=True,
            network=True,
        )
        return bytes(proc.stdout or b"")

    def read_sharded_bundle_at_revision(
        self,
        manifest_rel_path: str,
        revision: str,
    ) -> Tuple[Dict[str, bytes], Dict[str, Any]]:
        clean_rev = validate_revision(revision, "svn")
        clean_manifest = validate_remote_path(manifest_rel_path)
        if not clean_manifest:
            raise ValueError("分片清单路径不能为空")
        bundle_dir = "/".join(clean_manifest.split("/")[:-1])
        manifest_name = os.path.basename(clean_manifest)

        # 优先使用 svn export --force -r <rev> 一次性导出整套历史分片目录
        if bundle_dir:
            tmp_export = tempfile.mkdtemp(prefix="dataog_svn_exp_")
            try:
                target_dir = os.path.join(tmp_export, "bundle")
                remote_dir_url = f"{self._remote_sub_url(bundle_dir)}@{clean_rev}"
                exp_proc = self._run_svn(
                    ["export", "--force", "-r", clean_rev, remote_dir_url, target_dir],
                    timeout=180,
                    check=False,
                    network=True,
                )
                if exp_proc.returncode == 0 and os.path.isfile(os.path.join(target_dir, manifest_name)):
                    return load_sharded_bundle_from_directory(target_dir, manifest_name)
            finally:
                _rmtree_force(tmp_export)

        # 回退逐分片 svn cat -r <rev> 读取
        m_bytes = self.read_file_at_revision(clean_manifest, clean_rev)
        manifest = json.loads(m_bytes.decode("utf-8"))
        files_map: Dict[str, bytes] = {manifest_name: m_bytes}
        shards_meta = manifest.get("shards") if isinstance(manifest, dict) else {}
        if isinstance(shards_meta, dict):
            for rel_shard in shards_meta.keys():
                full_rel = f"{bundle_dir}/{rel_shard}" if bundle_dir else rel_shard
                files_map[rel_shard] = self.read_file_at_revision(full_rel, clean_rev)
        return files_map, manifest

    def list_history(self, rel_path: str, limit: int = 30) -> List[VcsRevision]:
        clean_rel = validate_remote_path(rel_path)
        eff_limit = max(1, min(int(limit or 30), 200))
        if clean_rel and clean_rel.lower().endswith(SHARDED_MANIFEST_EXT):
            bundle_dir = "/".join(clean_rel.split("/")[:-1])
            query_rels = [bundle_dir] if bundle_dir else [clean_rel]
        else:
            query_rels = [clean_rel] if clean_rel else [""]
            if clean_rel:
                mrel = manifest_rel_path_for(clean_rel)
                if os.path.isfile(os.path.join(self.worktree_dir, *mrel.split("/"))):
                    query_rels.append(mrel)

        by_rev: Dict[str, VcsRevision] = {}
        for qrel in query_rels:
            local_target = (
                os.path.join(self.worktree_dir, *qrel.split("/"))
                if qrel
                else self.worktree_dir
            )
            target = _escape_svn_peg_path(local_target) if os.path.exists(local_target) else self._remote_sub_url(qrel)
            proc = self._run_svn(
                ["log", "--xml", "-l", str(eff_limit), target],
                cwd=self.worktree_dir if os.path.isdir(self.worktree_dir) else None,
                timeout=30,
                check=False,
                network=True,
            )
            if proc.returncode != 0 or not (proc.stdout or "").strip():
                continue
            try:
                root = ET.fromstring(proc.stdout)
            except ET.ParseError:
                continue
            for entry in root.findall("logentry"):
                rev = str(entry.attrib.get("revision") or "").strip()
                if not rev or rev in by_rev:
                    continue
                author_el = entry.find("author")
                date_el = entry.find("date")
                msg_el = entry.find("msg")
                _, ts_str = _parse_iso_to_ts(date_el.text if date_el is not None and date_el.text else "")
                by_rev[rev] = VcsRevision(
                    revision=rev,
                    short_revision=format_short_revision(rev, "svn"),
                    author=(author_el.text or "").strip() if author_el is not None else "",
                    committed_at=ts_str,
                    message=(msg_el.text or "").strip() if msg_el is not None else "",
                )
        revs = sorted(
            by_rev.values(),
            key=lambda r: (int(r.revision) if r.revision.isdigit() else 0, r.committed_at),
            reverse=True,
        )
        return revs[:eff_limit]

    def _ensure_svn_added(self, abs_paths: Sequence[str]) -> None:
        for p in abs_paths:
            peg_p = _escape_svn_peg_path(p)
            # 先用 svn info 检查是否已纳管（真实 SVN 下对新建未纳管子目录内文件运行 svn status 可能返回 0 + W155007 空结果）
            info_proc = self._run_svn(
                ["info", "--xml", peg_p],
                cwd=self.worktree_dir,
                timeout=20,
                check=False,
                network=False,
            )
            need_add = (info_proc.returncode != 0) or (not self._parse_svn_info_xml(info_proc.stdout or ""))
            if not need_add:
                st = self._run_svn(
                    ["status", "--xml", peg_p],
                    cwd=self.worktree_dir,
                    timeout=20,
                    check=False,
                    network=False,
                )
                if st.returncode != 0 or "w155007" in (st.stderr or "").lower():
                    need_add = True
                elif (st.stdout or "").strip():
                    try:
                        root = ET.fromstring(st.stdout)
                        for entry in root.findall(".//entry"):
                            wc = entry.find("wc-status")
                            if wc is not None and wc.attrib.get("item") == "unversioned":
                                need_add = True
                    except ET.ParseError:
                        need_add = True
            if need_add:
                self._run_svn(
                    ["add", "--parents", "--force", peg_p],
                    cwd=self.worktree_dir,
                    timeout=30,
                    check=True,
                    network=False,
                )

    def commit_and_push(
        self,
        rel_paths: Sequence[str],
        message: str,
        *,
        deleted_paths: Sequence[str] = (),
        author_name: str = "Data.O.G",
        author_email: str = "dataog@local",
    ) -> Dict[str, Any]:
        _ = author_email
        clean_paths = [validate_remote_path(p) for p in rel_paths if str(p or "").strip()]
        clean_deleted = [validate_remote_path(p) for p in deleted_paths if str(p or "").strip()]
        if not clean_paths and not clean_deleted:
            raise ValueError("缺少要提交的工作区文件")

        abs_targets = [os.path.join(self.worktree_dir, *p.split("/")) for p in clean_paths]
        abs_deleted = [os.path.join(self.worktree_dir, *p.split("/")) for p in clean_deleted]
        if abs_targets:
            self._ensure_svn_added(abs_targets)
        for del_p in abs_deleted:
            self._run_svn(
                ["delete", "--force", _escape_svn_peg_path(del_p)],
                cwd=self.worktree_dir,
                timeout=30,
                check=False,
                network=False,
            )

        # 如果新增了子目录，仅把目标文件（含已删除路径）及其新增父目录加入提交列表，严禁误提交仓库中其他无关文件或因无关文件误判变更
        allowed_commit_norm: set[str] = set()
        real_wt = os.path.realpath(self.worktree_dir)
        norm_wt = os.path.normcase(real_wt)
        norm_sep = os.path.normcase(os.sep)
        target_norm_to_abs: Dict[str, str] = {}
        for abs_p in abs_targets:
            real_p = os.path.realpath(abs_p)
            target_norm_to_abs[os.path.normcase(real_p)] = abs_p
        for abs_p in [*abs_targets, *abs_deleted]:
            cur = os.path.realpath(abs_p)
            allowed_commit_norm.add(os.path.normcase(cur))
            parent = os.path.dirname(cur)
            while (
                parent
                and os.path.normcase(parent) != norm_wt
                and os.path.normcase(parent).startswith(norm_wt + norm_sep)
            ):
                allowed_commit_norm.add(os.path.normcase(parent))
                parent = os.path.dirname(parent)

        def _query_status_entries() -> Tuple[List[str], List[str]]:
            st_all = self._run_svn(
                ["status", "--xml", "--no-ignore", _escape_svn_peg_path(self.worktree_dir)],
                cwd=self.worktree_dir,
                timeout=30,
                check=True,
                network=False,
            )
            c_targets: List[str] = []
            c_seen_norm: set[str] = set()
            unver_targets: List[str] = []
            if (st_all.stdout or "").strip():
                try:
                    root = ET.fromstring(st_all.stdout)
                    for entry in root.findall(".//entry"):
                        ep = entry.attrib.get("path", "")
                        wc = entry.find("wc-status")
                        item = wc.attrib.get("item", "") if wc is not None else ""
                        if not ep:
                            continue
                        real_ep = os.path.realpath(
                            ep if os.path.isabs(ep) else os.path.join(self.worktree_dir, ep)
                        )
                        norm_ep = os.path.normcase(real_ep)
                        if item in ("unversioned", "ignored") and norm_ep in allowed_commit_norm:
                            for t_norm, t_abs in target_norm_to_abs.items():
                                if t_norm == norm_ep or t_norm.startswith(norm_ep + norm_sep):
                                    if t_abs not in unver_targets:
                                        unver_targets.append(t_abs)
                        elif item in ("added", "modified", "deleted", "replaced"):
                            if norm_ep in allowed_commit_norm and norm_ep not in c_seen_norm:
                                c_seen_norm.add(norm_ep)
                                c_targets.append(real_ep)
                except ET.ParseError:
                    c_targets = [*abs_targets, *abs_deleted]
            return c_targets, unver_targets

        # 检查目标工作区文件及其新增父目录是否存在待提交变更，同时守卫绝不允许目标分片仍处于 unversioned 状态
        commit_targets, unversioned_targets = _query_status_entries()
        if unversioned_targets:
            for retry_p in unversioned_targets:
                self._run_svn(
                    ["add", "--parents", "--force", _escape_svn_peg_path(retry_p)],
                    cwd=self.worktree_dir,
                    timeout=30,
                    check=True,
                    network=False,
                )
            commit_targets, unversioned_targets = _query_status_entries()
            if unversioned_targets:
                raise VcsBackendError("部分工作区分片未能加入 SVN 版本控制，已中止不完整提交")

        eff_msg = ((message or "").replace("\x00", "").strip()) or "[Data.O.G] 自动保存工作区"
        if not commit_targets:
            cur_rev = self.get_head_revision()
            return {
                "committed": False,
                "revision": cur_rev,
                "short_revision": format_short_revision(cur_rev, "svn"),
                "author": self.username or author_name or "Data.O.G",
                "committed_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "message": eff_msg,
            }

        rel_commit_targets: List[str] = []
        for t in commit_targets:
            try:
                rel_t = os.path.relpath(t, real_wt)
            except ValueError:
                rel_t = t
            rel_commit_targets.append(_escape_svn_peg_path(rel_t))

        # 使用 UTF-8 临时文件 (-F <file> --encoding UTF-8) 传递提交说明，并在目标较多时使用相对路径 --targets 防止命令行长度与中文用户目录编码问题
        msg_file_path = ""
        targets_file_path = ""
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                prefix="dataog_svn_msg_",
                suffix=".txt",
                delete=False,
            ) as msg_fh:
                msg_fh.write(eff_msg.encode("utf-8"))
                msg_file_path = msg_fh.name
            commit_cmd = ["commit", "-F", msg_file_path, "--encoding", "UTF-8"]
            if len(rel_commit_targets) > 20:
                targets_text = "\n".join(rel_commit_targets)
                if os.name == "nt":
                    native_enc = locale.getpreferredencoding(False) or "utf-8"
                    try:
                        targets_bytes = targets_text.encode(native_enc)
                    except (LookupError, UnicodeEncodeError):
                        targets_bytes = targets_text.encode("utf-8")
                else:
                    targets_bytes = targets_text.encode("utf-8")
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    prefix="dataog_svn_targets_",
                    suffix=".txt",
                    delete=False,
                ) as tfh:
                    tfh.write(targets_bytes)
                    targets_file_path = tfh.name
                commit_cmd.extend(["--targets", targets_file_path])
            else:
                commit_cmd.extend(rel_commit_targets)

            proc = self._run_svn(
                commit_cmd,
                cwd=self.worktree_dir,
                timeout=180,
                check=False,
                network=True,
            )
        finally:
            for tmp_p in (msg_file_path, targets_file_path):
                if tmp_p:
                    try:
                        os.unlink(tmp_p)
                    except OSError:
                        pass
        if proc.returncode != 0:
            raw_err = proc.stderr or proc.stdout or ""
            cleaned = self._redact(raw_err)
            low = raw_err.lower()
            if any(
                tok in low
                for tok in ("out of date", "e155011", "e160028", "conflict", "transaction is out of date")
            ):
                raise VcsPushConflictError(cleaned or "SVN 远端存在更新版本，正在尝试合并后重试")
            raise VcsBackendError(cleaned or "SVN 提交失败")

        # 提交后优先通过本次提交文件的 svn info --xml 读取精确版本号（不依赖中英文控制台输出，也避免 svn update 竞态）
        new_rev = ""
        m_rev = re.search(r"revision\s+([0-9]+)", proc.stdout or "", re.IGNORECASE)
        if m_rev:
            new_rev = m_rev.group(1)
        if not new_rev:
            best_rev_int = 0
            for abs_p in abs_targets:
                ip = self._run_svn(
                    ["info", "--xml", _escape_svn_peg_path(abs_p)],
                    cwd=self.worktree_dir,
                    timeout=20,
                    check=False,
                    network=False,
                )
                if ip.returncode == 0:
                    finfo = self._parse_svn_info_xml(ip.stdout or "")
                    cand_r = str(finfo.get("commit_revision") or finfo.get("revision") or "")
                    if cand_r.isdigit() and int(cand_r) > best_rev_int:
                        best_rev_int = int(cand_r)
            if best_rev_int > 0:
                new_rev = str(best_rev_int)
        if not new_rev:
            self._run_svn(["update", _escape_svn_peg_path(self.worktree_dir)], timeout=60, check=False, network=True)
            new_rev = self.get_head_revision()

        return {
            "committed": True,
            "revision": new_rev,
            "short_revision": format_short_revision(new_rev, "svn"),
            "author": self.username or author_name or "Data.O.G",
            "committed_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "message": eff_msg,
        }
