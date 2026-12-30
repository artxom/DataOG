"""Rust Sidecar 自动发现、内置托管安装、SHA-256 校验、JSONL IPC 桥接与无密码 CLI 导出 (sidecar_bridge.py).

安全铁律：
1. 数据库密码仅在运行期通过 OS 私有 stdin 管道一次性内存投递，严禁经由命令行参数、环境变量或临时文件泄露；
2. Data.O.G Layer 2 私有保险箱物理路径严禁出现在任何 API 响应、前端文案或日志中（统一脱敏展示为「内置托管引擎」）。
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from .compare_bridge import try_get_table_metadata
from .db_session import get_profile_summary
from .type_mapper import build_create_table_ddl, normalize_dialect

SETTING_SIDECAR_PATH = "rust_sidecar_path"
SETTING_SIDECAR_ENABLED = "rust_sidecar_enabled"
SETTING_MASK_SALT = "masking_global_salt"
SETTING_DEFAULT_ARCHIVE_DIR = "default_archive_dir"

MANAGED_TOKEN = "@managed"
AUTO_TOKEN = "@auto"
MAX_SIDECAR_UPLOAD_BYTES = 64 * 1024 * 1024  # 64 MB

_EXECUTABLE_MAGICS = (
    b"\x7fELF",         # Linux ELF
    b"MZ",              # Windows PE/EXE
    b"\xcf\xfa\xed\xfe",  # macOS Mach-O 64-bit LE
    b"\xfe\xed\xfa\xcf",  # macOS Mach-O 64-bit BE
    b"\xca\xfe\xba\xbe",  # macOS Universal Mach-O
    b"\xbe\xba\xfe\xca",  # macOS Universal Mach-O LE
)

_PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PROBE_CACHE_LOCK = threading.Lock()
_PROBE_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}

_BUILD_LOCK = threading.Lock()
_BUILD_STATE: Dict[str, Any] = {
    "status": "idle",  # idle | building | done | failed
    "message": "",
    "output_tail": "",
    "started_at": "",
    "finished_at": "",
}


def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _bin_name() -> str:
    return "data-migrator-worker.exe" if os.name == "nt" else "data-migrator-worker"


def _platform_bin_name() -> str:
    os_name = "windows" if os.name == "nt" else ("macos" if sys.platform == "darwin" else "linux")
    mach = platform.machine().lower()
    arch = "arm64" if mach in ("arm64", "aarch64") else ("x64" if mach in ("x86_64", "amd64") else mach)
    ext = ".exe" if os.name == "nt" else ""
    return f"data-migrator-worker-{os_name}-{arch}{ext}"


def _subprocess_creationflags() -> int:
    if os.name == "nt":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0


def _resolve_managed_dir(store: Any) -> Optional[str]:
    """基于 Data.O.G Layer 2 私有库同级目录解析托管 Sidecar 存放目录（内部使用，严禁暴露给 UI）."""
    priv_db = str(getattr(store, "private_db_path", "") or "").strip()
    if priv_db:
        return os.path.join(os.path.dirname(os.path.abspath(priv_db)), "data_migrator_sidecar")
    data_dir = str(getattr(store, "data_dir", "") or "").strip()
    if data_dir:
        return os.path.join(os.path.abspath(data_dir), "data_migrator_sidecar")
    return None


def _managed_binary_path(store: Any) -> Optional[str]:
    mdir = _resolve_managed_dir(store)
    if not mdir:
        return None
    return os.path.join(mdir, _bin_name())


def _is_under_private_dir(store: Any, path: str) -> bool:
    if not path:
        return False
    abs_p = os.path.realpath(path)
    for attr in ("private_db_path", "data_dir"):
        raw = str(getattr(store, attr, "") or "").strip()
        if not raw:
            continue
        base = os.path.dirname(os.path.abspath(raw)) if attr == "private_db_path" else os.path.abspath(raw)
        real_base = os.path.realpath(base)
        if abs_p == real_base or abs_p.startswith(real_base + os.sep):
            return True
    return False


def _cache_key(store: Any) -> str:
    return str(getattr(store, "private_db_path", "") or id(store))


def invalidate_probe_cache(store: Any = None) -> None:
    with _PROBE_CACHE_LOCK:
        if store is None:
            _PROBE_CACHE.clear()
        else:
            _PROBE_CACHE.pop(_cache_key(store), None)


def get_setting(store: Any, key: str, default: str = "") -> str:
    with store.module_db(scope="private") as conn:
        row = conn.execute(
            "SELECT setting_val FROM plg_data_migrator_settings WHERE setting_key = ?",
            (key,),
        ).fetchone()
    return str(row["setting_val"]) if row else default


def save_setting(store: Any, key: str, val: str) -> None:
    now = _now_str()
    with store.module_db(scope="private") as conn:
        conn.execute(
            """
            INSERT INTO plg_data_migrator_settings (setting_key, setting_val, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(setting_key) DO UPDATE SET
                setting_val = excluded.setting_val,
                updated_at = excluded.updated_at
            """,
            (key, str(val or ""), now),
        )
    invalidate_probe_cache(store)


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _discover_sidecar_candidates(store: Any) -> List[Tuple[str, str, str]]:
    """按优先级返回候选 [(source, abs_path, safe_display_label)]."""
    configured = get_setting(store, SETTING_SIDECAR_PATH, "").strip()
    candidates: List[Tuple[str, str, str]] = []
    seen: set[str] = set()

    def _add(source: str, path: Optional[str], display: str) -> None:
        if not path:
            return
        abs_p = os.path.abspath(path)
        if abs_p in seen:
            return
        seen.add(abs_p)
        candidates.append((source, abs_p, display))

    # 1. 手动指定的自定义路径（若不是 @auto / @managed 逻辑令牌）
    if configured and configured not in (AUTO_TOKEN, MANAGED_TOKEN):
        disp = "内置托管引擎" if _is_under_private_dir(store, configured) else configured
        _add("configured", configured, disp)

    # 2. 插件内上传托管的二进制（Layer 2 私有托管目录）
    managed_p = _managed_binary_path(store)
    if managed_p:
        _add("managed", managed_p, f"内置托管引擎 ({_bin_name()})")

    # 3. 环境变量覆盖
    env_p = (os.environ.get("DATAOG_MIGRATOR_SIDECAR") or "").strip()
    if env_p:
        _add("env", env_p, "环境变量 DATAOG_MIGRATOR_SIDECAR")

    # 4. 插件工作区自动发现（sidecar/bin/ 与 sidecar/target/release/）
    bname = _bin_name()
    p_bname = _platform_bin_name()
    for rel in (
        os.path.join("sidecar", "bin", p_bname),
        os.path.join("sidecar", "bin", bname),
        os.path.join("sidecar", "target", "release", bname),
        os.path.join("sidecar", "target", "debug", bname),
    ):
        full = os.path.join(_PLUGIN_ROOT, rel)
        _add("workspace_auto", full, f"插件集成引擎 ({rel.replace(os.sep, '/')})")

    # 5. 主程序安装目录旁路 plugins/ 或 bin/（兼容仓库内安装的 .dogapp 自动发现 sidecar/bin/）
    exe_dir = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else sys.argv[0]))
    search_roots = [exe_dir]
    if not getattr(sys, "frozen", False):
        cwd = os.path.abspath(os.getcwd())
        if cwd not in search_roots:
            search_roots.append(cwd)
    for root_dir in search_roots:
        for rel in (
            os.path.join("plugins", "data_migrator", "sidecar", "bin", p_bname),
            os.path.join("plugins", "data_migrator", "sidecar", "bin", bname),
            os.path.join("plugins", p_bname),
            os.path.join("plugins", bname),
            os.path.join("plugins", "bin", p_bname),
            os.path.join("plugins", "bin", bname),
            os.path.join("bin", p_bname),
            os.path.join("bin", bname),
            p_bname,
            bname,
        ):
            full = os.path.join(root_dir, rel)
            _add("install_dir", full, f"安装目录引擎 ({rel.replace(os.sep, '/')})")

    # 6. 系统 PATH
    which_p = shutil.which(bname) or shutil.which("data-migrator-worker")
    if which_p:
        _add("path", which_p, f"系统 PATH ({os.path.basename(which_p)})")

    return candidates


def _probe_binary_executable(abs_path: str) -> Tuple[bool, str, Dict[str, Any], str]:
    """验证二进制可执行并返回 (ok, version_line, capabilities_dict, err_msg)."""
    if not os.path.isfile(abs_path):
        return False, "", {}, "文件不存在"
    if os.name != "nt" and not os.access(abs_path, os.X_OK):
        try:
            st = os.stat(abs_path)
            os.chmod(abs_path, st.st_mode | stat.S_IXUSR | stat.S_IXGRP)
        except Exception:
            return False, "", {}, "缺少可执行权限"
    try:
        proc = subprocess.run(
            [abs_path, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            creationflags=_subprocess_creationflags(),
        )
        ver_text = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode != 0 or not ver_text:
            return False, "", {}, f"版本探测失败 (code={proc.returncode})"
        version_line = ver_text.splitlines()[0][:100]
    except Exception as exc:
        return False, "", {}, f"版本探测异常 ({exc})"

    caps: Dict[str, Any] = {}
    try:
        cproc = subprocess.run(
            [abs_path, "--capabilities"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            creationflags=_subprocess_creationflags(),
        )
        if cproc.returncode == 0 and (cproc.stdout or "").strip():
            caps = json.loads(cproc.stdout.strip())
    except Exception:
        caps = {}
    return True, version_line, caps, ""


_SEMVER_RE = re.compile(r"\b(\d+)\.(\d+)\.(\d+)\b")


def _parse_sidecar_semver(ver_line: str) -> Tuple[int, int, int]:
    m = _SEMVER_RE.search(str(ver_line or ""))
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _select_best_sidecar_candidate(
    store: Any,
) -> Tuple[Optional[Tuple[str, str, str, str, Dict[str, Any]]], str]:
    """探测并返回最优可用 Sidecar 候选；显式指定路径或 @managed 优先，自动模式下优先选取最高 SemVer 版本（防止旧托管缓存遮蔽新版编译产物）."""
    configured_raw = get_setting(store, SETTING_SIDECAR_PATH, "").strip()
    explicit_lock = bool(configured_raw and configured_raw != AUTO_TOKEN)
    last_err = ""
    valid_hits: List[Tuple[Tuple[int, int, int], int, str, str, str, str, Dict[str, Any]]] = []

    for idx, (source, abs_path, disp_label) in enumerate(_discover_sidecar_candidates(store)):
        if not os.path.isfile(abs_path):
            if source == "configured":
                last_err = f"指定的 Rust Sidecar 文件不存在: {disp_label}"
            continue
        ok, ver, caps, err_msg = _probe_binary_executable(abs_path)
        if ok:
            if explicit_lock or source in ("configured", "env"):
                return (source, abs_path, disp_label, ver, caps), last_err
            valid_hits.append((_parse_sidecar_semver(ver), -idx, source, abs_path, disp_label, ver, caps))
        else:
            last_err = f"探测 {disp_label} 失败: {err_msg}"

    if valid_hits:
        valid_hits.sort(key=lambda item: (item[0], item[1]), reverse=True)
        _, _, src, ap, dl, ver, caps = valid_hits[0]
        return (src, ap, dl, ver, caps), last_err
    return None, last_err


def resolve_active_sidecar_binary(store: Any) -> Optional[str]:
    """仅供后端执行器内部调用：返回当前可用且已启用的 Rust Sidecar 真实可执行路径（严禁透传给前端）."""
    enabled_raw = get_setting(store, SETTING_SIDECAR_ENABLED, "1").strip().lower()
    if enabled_raw in ("0", "false", "no", "off"):
        return None
    best, _ = _select_best_sidecar_candidate(store)
    return best[1] if best is not None else None


def _can_local_cargo_build() -> bool:
    cargo_toml = os.path.join(_PLUGIN_ROOT, "sidecar", "Cargo.toml")
    return os.path.isfile(cargo_toml) and bool(shutil.which("cargo"))


def get_local_build_status() -> Dict[str, Any]:
    with _BUILD_LOCK:
        return dict(_BUILD_STATE)


def probe_sidecar_status(store: Any, *, force_refresh: bool = False) -> Dict[str, Any]:
    """自动探测 Rust Sidecar 可用性（带 5s 热缓存，严禁暴露 Layer 2 私有路径）."""
    ck = _cache_key(store)
    now_t = time.monotonic()
    if not force_refresh:
        with _PROBE_CACHE_LOCK:
            cached = _PROBE_CACHE.get(ck)
            if cached and (now_t - cached[0]) < 5.0:
                out = dict(cached[1])
                out["build_state"] = get_local_build_status()
                return out

    configured_raw = get_setting(store, SETTING_SIDECAR_PATH, "").strip()
    display_configured = "" if configured_raw in ("", AUTO_TOKEN, MANAGED_TOKEN) else (
        "" if _is_under_private_dir(store, configured_raw) else configured_raw
    )
    enabled_raw = get_setting(store, SETTING_SIDECAR_ENABLED, "1").strip().lower()
    enabled = enabled_raw not in ("0", "false", "no", "off")
    mask_salt = get_setting(store, SETTING_MASK_SALT, "dataog-migrator")
    archive_dir = get_setting(store, SETTING_DEFAULT_ARCHIVE_DIR, "")

    status: Dict[str, Any] = {
        "configured_path": display_configured,
        "display_path": "",
        "source": "none",
        "enabled": enabled,
        "available": False,
        "binary_found": False,
        "version": "",
        "sha256": "",
        "protocol_version": "1.0",
        "supported_dialects": ["DWS", "PGSQL", "KINGBASE", "INCEPTOR", "MYSQL", "OCEANBASE", "TIDB", "GBASE", "DORIS", "STARROCKS", "SQLITE"],
        "builtin_dialects": ["DWS", "PGSQL", "MYSQL", "DORIS", "DM8", "ORACLE", "DB2", "INCEPTOR", "SQLITE", "CUSTOM_JDBC"],
        "capabilities": {},
        "can_local_build": _can_local_cargo_build(),
        "local_cpu_count": max(2, os.cpu_count() or 4),
        "build_state": get_local_build_status(),
        "note": "未检测到 Rust Sidecar 可执行文件；当前由内置协议引擎执行（可在此上传或一键本地编译启用 Rust 极速引擎）。",
        "mask_salt_configured": bool(mask_salt),
        "default_archive_dir": archive_dir,
    }

    best, last_err = _select_best_sidecar_candidate(store)
    if best is not None:
        source, abs_path, disp_label, ver, caps = best
        status["binary_found"] = True
        status["source"] = source
        status["display_path"] = disp_label
        status["version"] = ver
        status["sha256"] = _sha256_file(abs_path)
        status["capabilities"] = caps
        if isinstance(caps.get("supported_dialects"), list) and caps["supported_dialects"]:
            status["supported_dialects"] = [str(x) for x in caps["supported_dialects"]]
        status["available"] = bool(enabled)
        status["note"] = (
            f"Rust 极速引擎已就绪 ({ver}) · {disp_label} · DWS/PG 双栈 TLS 与 COPY 直通、Inceptor 超向量稀疏并发引擎、自适应大内存+硬盘中转与 Zstd 归档已启用。"
            if enabled
            else f"已检测到 Rust 极速引擎 ({ver})，当前已手动切换为内置通道。"
        )

    if not status["binary_found"] and last_err:
        status["note"] = f"{last_err}（已自动回退至内置高速通道）"

    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE[ck] = (now_t, dict(status))
    return status


def update_sidecar_settings(
    store: Any,
    *,
    sidecar_path: Optional[str] = None,
    enabled: Optional[bool] = None,
    mask_salt: Optional[str] = None,
    default_archive_dir: Optional[str] = None,
) -> Dict[str, Any]:
    if sidecar_path is not None:
        clean = str(sidecar_path).strip()
        save_setting(store, SETTING_SIDECAR_PATH, clean)
    if enabled is not None:
        save_setting(store, SETTING_SIDECAR_ENABLED, "1" if enabled else "0")
    if mask_salt is not None and str(mask_salt).strip():
        save_setting(store, SETTING_MASK_SALT, str(mask_salt).strip())
    if default_archive_dir is not None:
        save_setting(store, SETTING_DEFAULT_ARCHIVE_DIR, str(default_archive_dir).strip())
    return probe_sidecar_status(store, force_refresh=True)


def install_sidecar_binary(store: Any, filename: str, raw_bytes: bytes) -> Dict[str, Any]:
    """校验并将用户上传的 Rust Sidecar 二进制原子安装至 Data.O.G Layer 2 私有托管目录."""
    if not raw_bytes:
        raise ValueError("上传的 Rust Sidecar 文件为空")
    if len(raw_bytes) > MAX_SIDECAR_UPLOAD_BYTES:
        raise ValueError("Rust Sidecar 文件超过 64 MB 安全上限")
    if not any(raw_bytes.startswith(m) for m in _EXECUTABLE_MAGICS):
        raise ValueError(
            f"文件 {os.path.basename(filename or '')} 不是有效的原生可执行二进制（需为 Windows .exe / macOS Mach-O / Linux ELF）"
        )
    mdir = _resolve_managed_dir(store)
    if not mdir:
        raise RuntimeError("当前运行宿主不支持托管目录写入")
    os.makedirs(mdir, exist_ok=True)
    target_path = os.path.join(mdir, _bin_name())
    tmp_path = f"{target_path}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(raw_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        if os.name != "nt":
            os.chmod(tmp_path, 0o755)
        ok, ver, _, err = _probe_binary_executable(tmp_path)
        if not ok or "data-migrator-worker" not in ver.lower():
            raise ValueError(f"上传的二进制校验失败（非有效 data-migrator-worker 引擎）: {err or ver}")
        os.replace(tmp_path, target_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass

    save_setting(store, SETTING_SIDECAR_PATH, MANAGED_TOKEN)
    save_setting(store, SETTING_SIDECAR_ENABLED, "1")
    return probe_sidecar_status(store, force_refresh=True)


def start_local_sidecar_build(store: Any) -> Dict[str, Any]:
    """在源码开发态非阻塞后台触发 cargo build --release 并自动部署至 sidecar/bin/."""
    if not _can_local_cargo_build():
        raise ValueError("当前运行环境未检测到 sidecar/Cargo.toml 或 Rust cargo 工具链，请直接上传预编译 Sidecar 二进制")
    with _BUILD_LOCK:
        if _BUILD_STATE.get("status") == "building":
            return dict(_BUILD_STATE)
        _BUILD_STATE.update(
            {
                "status": "building",
                "message": "正在后台执行 cargo build --release 编译 Rust Sidecar...",
                "output_tail": "",
                "started_at": _now_str(),
                "finished_at": "",
            }
        )

    def _worker() -> None:
        sidecar_dir = os.path.join(_PLUGIN_ROOT, "sidecar")
        try:
            proc = subprocess.run(
                ["cargo", "build", "--release"],
                cwd=sidecar_dir,
                capture_output=True,
                text=True,
                timeout=600,
                check=False,
                creationflags=_subprocess_creationflags(),
            )
            tail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()[-1200:]
            if proc.returncode != 0:
                with _BUILD_LOCK:
                    _BUILD_STATE.update(
                        {
                            "status": "failed",
                            "message": f"Rust Sidecar 编译失败 (code={proc.returncode})",
                            "output_tail": tail,
                            "finished_at": _now_str(),
                        }
                    )
                return

            built_bin = os.path.join(sidecar_dir, "target", "release", _bin_name())
            if not os.path.isfile(built_bin):
                raise FileNotFoundError("未找到编译产物 data-migrator-worker")
            bin_dir = os.path.join(sidecar_dir, "bin")
            os.makedirs(bin_dir, exist_ok=True)
            dst_bin = os.path.join(bin_dir, _bin_name())
            tmp_dst = f"{dst_bin}.tmp.{os.getpid()}"
            shutil.copy2(built_bin, tmp_dst)
            if os.name != "nt":
                os.chmod(tmp_dst, 0o755)
            os.replace(tmp_dst, dst_bin)
            invalidate_probe_cache(store)
            st = probe_sidecar_status(store, force_refresh=True)
            with _BUILD_LOCK:
                _BUILD_STATE.update(
                    {
                        "status": "done",
                        "message": f"Rust Sidecar 编译部署成功 ({st.get('version') or 'ready'})",
                        "output_tail": tail,
                        "finished_at": _now_str(),
                    }
                )
        except Exception as exc:
            with _BUILD_LOCK:
                _BUILD_STATE.update(
                    {
                        "status": "failed",
                        "message": f"Rust Sidecar 编译异常: {exc}",
                        "finished_at": _now_str(),
                    }
                )

    th = threading.Thread(target=_worker, daemon=True)
    th.start()
    return get_local_build_status()


def run_sidecar_selftest(store: Any) -> Dict[str, Any]:
    """运行 Rust Sidecar 自检压测，验证 CSV 零解析扫描速率、Zstd 压缩与进程内存占用."""
    binary = resolve_active_sidecar_binary(store)
    if not binary:
        raise ValueError("当前未检测到可用的 Rust Sidecar 可执行引擎")
    proc = subprocess.run(
        [binary, "selftest"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
        creationflags=_subprocess_creationflags(),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Rust Sidecar 自检失败 (code={proc.returncode}): {(proc.stderr or proc.stdout)[:300]}")
    data = json.loads((proc.stdout or "{}").strip())
    return data


def probe_sidecar_connection(ctx: Any, connection_id: str) -> Dict[str, Any]:
    """使用 Rust Sidecar 对指定数据源执行真实连接与认证握手诊断（密码经 stdin 内存一次性投递，绝不落盘或入参）."""
    binary = resolve_active_sidecar_binary(ctx.store)
    if not binary:
        raise ValueError("当前未检测到可用的 Rust Sidecar 可执行引擎")
    profile = ctx.connection_hub.require_profile(connection_id)
    track = str(getattr(profile, "driver_track", "NATIVE") or "NATIVE").strip().upper()
    if track == "JDBC":
        return {
            "ok": False,
            "connection_id": connection_id,
            "connection_name": str(getattr(profile, "name", "") or connection_id),
            "dialect": normalize_dialect(getattr(profile, "db_type", "")),
            "error": "该连接为自定义 JDBC 驱动轨道，迁移时自动走内置 JDBC Batch 通道（不经由 Rust 原生线协议）",
            "elapsed_ms": 0,
        }
    ep = build_endpoint_credentials(profile)
    proc = subprocess.run(
        [binary, "probe-conn"],
        input=json.dumps(ep, ensure_ascii=False) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
        creationflags=_subprocess_creationflags(),
    )
    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        err_tail = (proc.stderr or "").strip()[:300]
        return {
            "ok": False,
            "connection_id": connection_id,
            "connection_name": str(getattr(profile, "name", "") or connection_id),
            "dialect": ep.get("db_type", ""),
            "error": f"Rust Sidecar 握手探测无输出 (code={proc.returncode}): {err_tail}",
            "elapsed_ms": 0,
        }
    try:
        res = json.loads(raw_out.splitlines()[-1])
    except Exception:
        res = {"ok": False, "error": raw_out[:300], "elapsed_ms": 0}
    res["connection_id"] = connection_id
    res["connection_name"] = str(getattr(profile, "name", "") or connection_id)
    res.setdefault("dialect", ep.get("db_type", ""))
    return res


def build_endpoint_credentials(profile: Any) -> Dict[str, Any]:
    """为 Rust Sidecar 构造仅存在于内存 IPC 中的连接配置（严禁落盘或记入日志）."""
    if profile is None:
        return {}
    dt = normalize_dialect(getattr(profile, "db_type", ""))
    return {
        "db_type": dt,
        "host": str(getattr(profile, "host", "") or "").strip(),
        "port": int(getattr(profile, "port", 0) or 0),
        "dbname": str(getattr(profile, "dbname", "") or "").strip(),
        "default_schema": str(getattr(profile, "default_schema", "") or "").strip(),
        "user": str(getattr(profile, "user", "") or "").strip(),
        "password": str(getattr(profile, "password", "") or ""),
        "sslmode": str(getattr(profile, "sslmode", "prefer") or "prefer").strip(),
        "auth_mode": str(getattr(profile, "auth_mode", "LDAP") or "LDAP").strip().upper(),
        "sqlite_path": str(getattr(profile, "sqlite_path", "") or "").strip(),
        "extra_props": dict(getattr(profile, "extra_props", None) or {}),
    }


def run_sidecar_ipc_job(
    binary_path: str,
    envelope: Dict[str, Any],
    *,
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    cancel_check: Optional[Callable[[], str]] = None,
) -> Dict[str, Any]:
    """通过 stdin 一次性内存投递 JobEnvelope 并消费 stdout JSONL 遥测流；
    独立取消监听线程在 80ms 内向 stdin 投递 pause/abort，绝不阻塞等待 stdout 行到达。
    """
    proc = subprocess.Popen(
        [binary_path, "serve-ipc"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
        creationflags=_subprocess_creationflags(),
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    stdin_lock = threading.Lock()
    done_evt = threading.Event()
    stderr_chunks: List[str] = []

    def _stderr_drainer() -> None:
        try:
            for chunk in proc.stderr:
                if len(stderr_chunks) < 128:
                    stderr_chunks.append(chunk)
        except Exception:
            pass

    def _cancel_watcher() -> None:
        sent_mode = ""
        abort_sent_at: Optional[float] = None
        while not done_evt.is_set() and proc.poll() is None:
            if cancel_check is not None:
                mode = str(cancel_check() or "").strip().lower()
                if mode and mode != sent_mode:
                    sent_mode = mode
                    if mode in ("abort", "force_abort"):
                        abort_sent_at = time.monotonic()
                    with stdin_lock:
                        try:
                            if proc.stdin and not proc.stdin.closed:
                                proc.stdin.write(json.dumps({"cmd": mode}) + "\n")
                                proc.stdin.flush()
                        except Exception:
                            pass
                if abort_sent_at is not None and (time.monotonic() - abort_sent_at) > 5.0 and proc.poll() is None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    break
            done_evt.wait(0.08)

    err_th = threading.Thread(target=_stderr_drainer, daemon=True)
    err_th.start()
    cancel_th: Optional[threading.Thread] = None

    final_result: Dict[str, Any] = {}
    active_exc: Optional[BaseException] = None
    try:
        # 严格先投递第一行 JobEnvelope 并 flush，再启动取消监听线程，杜绝 {"cmd":"abort"} 抢跑覆盖首行！
        with stdin_lock:
            proc.stdin.write(json.dumps(envelope, ensure_ascii=False) + "\n")
            proc.stdin.flush()

        cancel_th = threading.Thread(target=_cancel_watcher, daemon=True)
        cancel_th.start()

        for line in proc.stdout:
            txt = line.strip()
            if not txt:
                continue
            try:
                evt = json.loads(txt)
            except Exception:
                continue
            if on_event is not None:
                on_event(evt)
            if evt.get("event") == "done":
                final_result = evt
                done_evt.set()
                with stdin_lock:
                    try:
                        if proc.stdin and not proc.stdin.closed:
                            proc.stdin.close()
                    except Exception:
                        pass
                break
    except BaseException as exc:
        active_exc = exc
        raise
    finally:
        done_evt.set()
        with stdin_lock:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
            except Exception:
                pass
        if active_exc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            rc = proc.wait(timeout=3 if active_exc is not None else 10)
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = proc.wait(timeout=5)
        err_th.join(timeout=2.0)
        if cancel_th is not None:
            cancel_th.join(timeout=1.0)
        for pipe in (proc.stdout, proc.stderr):
            try:
                if pipe and not pipe.closed:
                    pipe.close()
            except Exception:
                pass
        err_txt = "".join(stderr_chunks).strip()
        if active_exc is None and rc != 0 and not final_result:
            raise RuntimeError(f"Rust Sidecar 异常退出 (code={rc}): {err_txt[:1200]}")
        if isinstance(final_result, dict) and err_txt:
            final_result["stderr_tail"] = err_txt[-4000:]
    return final_result


def export_plan_cli_bundle(ctx: Any, plan: Dict[str, Any]) -> Dict[str, Any]:
    """将迁移方案导出为「零明文密码」的 Rust Sidecar 无界面 CLI 清单与跨平台调度命令."""
    src_prof = ctx.connection_hub.get_profile(plan.get("src_conn_id", "")) if plan.get("src_conn_id") else None
    tgt_prof = ctx.connection_hub.get_profile(plan.get("tgt_conn_id", "")) if plan.get("tgt_conn_id") else None

    def _safe_endpoint(prof: Any, role: str) -> Dict[str, Any]:
        if prof is None:
            return {}
        sm = get_profile_summary(prof)
        dt = normalize_dialect(sm["db_type"])
        return {
            "connection_name": sm["name"],
            "db_type": dt,
            "host": getattr(prof, "host", ""),
            "port": int(getattr(prof, "port", 0) or 0),
            "dbname": getattr(prof, "dbname", ""),
            "default_schema": sm["default_schema"],
            "sslmode": getattr(prof, "sslmode", "prefer"),
            "auth_mode": getattr(prof, "auth_mode", "LDAP"),
            "sqlite_path": getattr(prof, "sqlite_path", "") if dt == "SQLITE" else "",
            "user_env": f"DATAOG_{role}_USER",
            "password_env": f"DATAOG_{role}_PASSWORD",
        }

    plan_id = str(plan.get("plan_id") or "plan")
    plan_mode = str(plan.get("job_mode") or "db2db").strip().lower()
    tgt_dt = normalize_dialect(getattr(tgt_prof, "db_type", "PGSQL")) if tgt_prof else ""
    tgt_conn_id = str(plan.get("tgt_conn_id") or "").strip()
    plan_write_mode = str(plan.get("write_mode") or "append").strip().lower()
    plan_adv = dict(plan.get("advanced") or {})
    plan_csv_exp_opts = dict(plan.get("csv_export_options") or plan_adv.get("csv_export_options") or {})
    cli_tables: List[Dict[str, Any]] = []
    for raw_t in (plan.get("tables") or []):
        t = dict(raw_t)
        eff_t_mode = str(t.get("write_mode") or plan_write_mode or "append").strip().lower()
        t_schema = str(t.get("tgt_schema") or t.get("src_schema") or "")
        t_table = str(t.get("tgt_table") or t.get("src_table") or "")
        if plan_mode == "csv_export":
            t_exp_opts = {**plan_csv_exp_opts, **dict(t.get("csv_export_options") or {})}
            kept_cols = [c for c in (t.get("column_mappings") or []) if c.get("keep", True)]
            headers = [
                str(c.get("target_column") or c.get("source_column") or "").strip()
                for c in kept_cols
                if str(c.get("target_column") or c.get("source_column") or "").strip()
            ]
            out_dir = str(t_exp_opts.get("output_path") or "").strip()
            if out_dir and _is_under_private_dir(ctx.store, out_dir):
                out_dir = ""
            fname = str(t.get("output_filename") or f"{t.get('src_table') or 'export'}.csv").strip()
            if str(t_exp_opts.get("compression") or "none").lower() == "gzip" and not fname.lower().endswith(".gz"):
                fname = fname + ".gz"
            out_path = os.path.join(out_dir, fname) if (out_dir and not out_dir.lower().endswith((".csv", ".gz"))) else (out_dir or f"./{fname}")
            t["csv_export"] = {
                "output_path": out_path,
                "source_sql": str(t.get("source_sql") or "").strip(),
                "encoding": str(t_exp_opts.get("encoding") or "utf-8-bom"),
                "delimiter": str(t_exp_opts.get("delimiter") or ","),
                "quote_char": str(t_exp_opts.get("quote_char") if t_exp_opts.get("quote_char") is not None else '"'),
                "escape_char": str(t_exp_opts.get("escape_char") or ""),
                "include_header": bool(t_exp_opts.get("include_header", True)),
                "headers": headers,
                "null_token": str(t_exp_opts.get("null_token") if t_exp_opts.get("null_token") is not None else ""),
                "line_ending": str(t_exp_opts.get("line_ending") or "lf"),
                "compression": str(t_exp_opts.get("compression") or "none"),
                "split_rows": int(t_exp_opts.get("split_rows") or 0),
                "overwrite_policy": str(t_exp_opts.get("overwrite_policy") or "rename"),
                "row_limit": int(t.get("row_limit") or 0),
                "allow_zero_parse": bool(t_exp_opts.get("allow_zero_parse", True)),
            }
            cli_tables.append(t)
            continue
        # 星环 Inceptor 已存在分区表导出无界面 CLI 清单时自动补齐分区键与目标列序，避免离线 worker 触发 10965/10044
        if (
            tgt_dt == "INCEPTOR"
            and tgt_conn_id
            and t_table
            and eff_t_mode != "recreate"
            and (not t.get("target_partition_keys") or not t.get("target_table_columns"))
        ):
            try:
                tmeta = try_get_table_metadata(ctx, tgt_conn_id, t_schema, t_table)
                if tmeta.get("exists"):
                    if not t.get("target_partition_keys") and str(tmeta.get("partition_mode") or "").lower() == "single_value":
                        t["target_partition_keys"] = [
                            str(k).strip() for k in (tmeta.get("partition_keys") or []) if str(k).strip()
                        ]
                    if not t.get("target_table_columns"):
                        t["target_table_columns"] = [
                            {
                                "column_name": str(c.get("column_name") or "").strip(),
                                "data_type": str(c.get("data_type") or "").strip(),
                            }
                            for c in (tmeta.get("columns") or [])
                            if str(c.get("column_name") or "").strip()
                        ]
            except Exception:
                pass
        raw_conflict = str(
            t.get("upsert_conflict_mode") or plan_adv.get("upsert_conflict_mode") or "update"
        ).strip().lower()
        t["upsert_conflict_mode"] = "skip" if raw_conflict == "skip" else "update"
        if not t.get("create_ddl") and tgt_dt and (t.get("column_mappings") or []):
            try:
                ddl_cols = list(t.get("column_mappings") or []) + [
                    {
                        "target_column": d.get("target_column"),
                        "target_type": d.get("target_type") or "VARCHAR(64)",
                        "keep": bool(d.get("keep", True)),
                    }
                    for d in (t.get("derived_columns") or [])
                ]
                recreate_inherit = bool(plan_adv.get("recreate_inherit_keys", True))
                ddl_pks = [] if (eff_t_mode == "recreate" and not recreate_inherit) else (t.get("key_columns") or [])
                t["create_ddl"] = build_create_table_ddl(
                    t_schema,
                    t_table,
                    ddl_cols,
                    tgt_dt,
                    primary_keys=ddl_pks,
                    distribute_keys=[] if (eff_t_mode == "recreate" and not recreate_inherit) else None,
                    enforce_financial_guard=bool(t.get("auto_create_target", True)),
                )
            except Exception:
                pass
        cli_tables.append(t)

    cli_manifest = {
        "schema_version": 1,
        "plan_id": plan_id,
        "name": plan.get("name", ""),
        "job_mode": plan.get("job_mode", "db2db"),
        "write_mode": plan.get("write_mode", "append"),
        "perf_preset": plan.get("perf_preset", "balanced"),
        "archive_path": plan.get("archive_path", ""),
        "archive_compression": plan.get("archive_compression", "zstd"),
        "variables": plan.get("variables") or {},
        "advanced": plan_adv,
        "source": _safe_endpoint(src_prof, "SRC"),
        "target": _safe_endpoint(tgt_prof, "TGT"),
        "tables": cli_tables,
        "security_note": "本清单物理剔除了全部数据库密码，运行时通过环境变量注入凭据。",
    }

    var_flags = " ".join(f"--var {k}={v}" for k, v in (plan.get("variables") or {}).items())
    var_part = f" {var_flags}" if var_flags else ""
    if plan_mode in ("restore", "csv_import"):
        unix_cmd = (
            f"export DATAOG_TGT_USER='...' DATAOG_TGT_PASSWORD='...'\n"
            f"data-migrator-worker run --plan ./{plan_id}.plan.json{var_part}"
        )
        win_cmd = (
            f"$env:DATAOG_TGT_USER='...'; $env:DATAOG_TGT_PASSWORD='...'\n"
            f".\\data-migrator-worker.exe run --plan .\\{plan_id}.plan.json{var_part}"
        )
    elif plan_mode in ("export", "csv_export"):
        unix_cmd = (
            f"export DATAOG_SRC_USER='...' DATAOG_SRC_PASSWORD='...'\n"
            f"data-migrator-worker run --plan ./{plan_id}.plan.json{var_part}"
        )
        win_cmd = (
            f"$env:DATAOG_SRC_USER='...'; $env:DATAOG_SRC_PASSWORD='...'\n"
            f".\\data-migrator-worker.exe run --plan .\\{plan_id}.plan.json{var_part}"
        )
    else:
        unix_cmd = (
            f"export DATAOG_SRC_USER='...' DATAOG_SRC_PASSWORD='...'\n"
            f"export DATAOG_TGT_USER='...' DATAOG_TGT_PASSWORD='...'\n"
            f"data-migrator-worker run --plan ./{plan_id}.plan.json{var_part}"
        )
        win_cmd = (
            f"$env:DATAOG_SRC_USER='...'; $env:DATAOG_SRC_PASSWORD='...'\n"
            f"$env:DATAOG_TGT_USER='...'; $env:DATAOG_TGT_PASSWORD='...'\n"
            f".\\data-migrator-worker.exe run --plan .\\{plan_id}.plan.json{var_part}"
        )
    return {
        "plan_id": plan_id,
        "filename": f"{plan_id}.plan.json",
        "manifest": cli_manifest,
        "unix_command": unix_cmd,
        "windows_command": win_cmd,
    }
