"""Data.O.G Git / SVN 团队软件与插件分发扫描、验签与兼容性引擎 (vcs_sync/distribution.py).

设计原则：
1. 双轨兼容：既支持在 Data.O.G 内上传签名包并一键提交至 `_dataog_dist/`（同步维护 `catalog.json`），
   也完全兼容管理员使用 TortoiseSVN / Git 直接向 `_dataog_dist/` 手工提交包文件；
2. 零信任验签：永不盲信 `catalog.json` 元信息，每个候选包均经 Ed25519 + SHA-256 真实字节流验签
   （增量更新包走 `update_bootstrap`，应用插件走 `core.platform.plugin_package`），并按 `(rel_path, size, mtime_ns, pubkey_fp)` 缓存加速；
3. 精准同版本兼容筛选：
   - 增量更新包严格要求与当前客户端底座处于同一大版本系列 (`X.x`，默认自 `X.0.0` 起累计兼容且底座不低于 `min_base_version`) 且高于当前生效版本；
   - 外置应用插件严格校验 ABI 版本与 `[min_platform_version, max_platform_version]` 兼容范围，识别「新插件」与「插件升级」；
4. 本地个人静默偏好（Layer 2 私有库）：支持「不再提示此版本」与「不再提示此插件」及随时恢复，绝不污染团队共享工作区。
"""

from __future__ import annotations

import datetime
import hashlib
import io
import json
import os
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple
import zipfile

from core.platform.plugin_package import (
    DGP_PLUGIN_MAGIC,
    MAX_PLUGIN_PACKAGE_BYTES,
    PLATFORM_ABI_VERSION,
    PluginVerificationError,
    verify_plugin_package_bytes,
)
from core.platform.storage_paths import clear_readonly_attr
from core.platform.vcs_sync.backends import (
    _is_explicit_workspace_file,
    validate_remote_path,
)
import update_bootstrap

DIST_DIR_NAME = "_dataog_dist"
DIST_UPDATES_SUBDIR = "updates"
DIST_PLUGINS_SUBDIR = "plugins"
DIST_CATALOG_FILENAME = "catalog.json"
DIST_CATALOG_SCHEMA = "dataog-vcs-dist/v1"

ALLOWED_DIST_EXTS: Tuple[str, ...] = (".zip", ".dgp", ".dogapp", ".dat")
MAX_DIST_PACKAGE_BYTES = max(int(update_bootstrap.MAX_PACKAGE_BYTES), int(MAX_PLUGIN_PACKAGE_BYTES))

_SAFE_DIST_FILE_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")
_IGNORED_FILENAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini", DIST_CATALOG_FILENAME})


def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def default_dist_preferences() -> Dict[str, Any]:
    return {
        "dismissed_versions": {},
        "muted_plugins": {},
    }


def normalize_dist_preferences(raw: Any) -> Dict[str, Any]:
    out = default_dist_preferences()
    if not isinstance(raw, dict):
        return out
    dv = raw.get("dismissed_versions")
    if isinstance(dv, dict):
        out["dismissed_versions"] = {
            str(k): dict(v)
            for k, v in dv.items()
            if str(k).strip() and isinstance(v, dict)
        }
    mp = raw.get("muted_plugins")
    if isinstance(mp, dict):
        out["muted_plugins"] = {
            str(k): dict(v)
            for k, v in mp.items()
            if str(k).strip() and isinstance(v, dict)
        }
    return out


def make_version_dismiss_key(kind: str, target_id: str, version: str) -> str:
    k = str(kind or "").strip().lower()
    ver = update_bootstrap.normalize_semver(version)
    if k == "update":
        return f"update:{ver}"
    tid = str(target_id or "").strip().lower()
    if not tid:
        raise ValueError("缺少插件标识")
    return f"plugin:{tid}:{ver}"


def _pubkey_fingerprint(verifier_pubkey: Optional[bytes]) -> str:
    try:
        pk = update_bootstrap.resolve_verifier_pubkey(verifier_pubkey)
        return hashlib.sha256(pk).hexdigest()[:12]
    except Exception:
        return "default"


def _peek_package_kind_hint(raw_bytes: bytes, filename: str) -> str:
    """基于魔数头、扩展名与外层 ZIP 条目快速推测包类型 ('update' | 'plugin' | '')."""
    low_name = str(filename or "").strip().lower()
    if raw_bytes.startswith(DGP_PLUGIN_MAGIC) or low_name.endswith(".dogapp"):
        return "plugin"
    if raw_bytes.startswith(update_bootstrap.DGP2_MAGIC) or low_name.endswith(".dgp"):
        return "update"
    if raw_bytes.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
                names = [n.replace("\\", "/").strip("/").lower() for n in zf.namelist()]
                if any(n.endswith(".dogapp") for n in names):
                    return "plugin"
                if any(n.endswith(".dgp") for n in names) or (
                    "manifest.json" in names and "code.zip" in names
                ):
                    return "update"
                if any(n.endswith("plugin.json") for n in names):
                    return "plugin"
        except Exception:
            pass
    return ""


def _recommended_dist_filename(kind: str, target_id: str, version: str, original_filename: str = "") -> str:
    orig_ext = os.path.splitext(str(original_filename or "").strip())[1].lower()
    if kind == "update":
        ext = orig_ext if orig_ext in (".zip", ".dgp", ".dat") else ".zip"
        return f"DataOG-Update-v{version}{ext}"
    ext = orig_ext if orig_ext in (".dogapp", ".zip", ".dat") else ".dogapp"
    safe_id = _SAFE_DIST_FILE_CHARS_RE.sub("_", str(target_id or "plugin")).strip("._-") or "plugin"
    return f"{safe_id}-v{version}{ext}"


def canonical_dist_rel_path(kind: str, target_id: str, version: str, original_filename: str = "") -> str:
    subdir = DIST_UPDATES_SUBDIR if kind == "update" else DIST_PLUGINS_SUBDIR
    fname = _recommended_dist_filename(kind, target_id, version, original_filename)
    return f"{DIST_DIR_NAME}/{subdir}/{fname}"


def is_valid_dist_rel_path(rel_path: str, *, allow_catalog: bool = False) -> Tuple[bool, str]:
    """校验路径是否严格位于 `_dataog_dist/`（或 `<subdir>/_dataog_dist/`）内，严防越界读写或删除工作区."""
    try:
        clean = validate_remote_path(rel_path)
    except ValueError:
        return False, ""
    if not clean:
        return False, ""
    parts = clean.split("/")
    if DIST_DIR_NAME not in parts:
        return False, ""
    dist_idx = parts.index(DIST_DIR_NAME)
    inner_parts = parts[dist_idx + 1 :]
    if not inner_parts:
        return False, ""
    if any(p.startswith(".") for p in inner_parts):
        return False, ""
    fname = inner_parts[-1].lower()
    if fname == DIST_CATALOG_FILENAME:
        return bool(allow_catalog and len(inner_parts) == 1), clean
    if not fname.endswith(ALLOWED_DIST_EXTS):
        return False, ""
    return True, clean


def _check_plugin_platform_compat(
    *,
    api_version: str,
    min_platform_version: str,
    max_platform_version: str,
    current_platform_version: str,
) -> Tuple[bool, str]:
    if str(api_version or "").strip() != PLATFORM_ABI_VERSION:
        return (
            False,
            f"插件契约版本 (ABI {api_version}) 与当前平台 (ABI {PLATFORM_ABI_VERSION}) 不兼容",
        )
    try:
        cur_t = update_bootstrap.parse_semver(current_platform_version)
        min_t = update_bootstrap.parse_semver(min_platform_version)
    except ValueError as exc:
        return False, str(exc)
    if cur_t < min_t:
        return (
            False,
            f"该插件需要 Data.O.G v{min_platform_version} 及以上版本（当前为 v{current_platform_version}）",
        )
    if max_platform_version:
        try:
            max_t = update_bootstrap.parse_semver(max_platform_version)
            if cur_t > max_t:
                return (
                    False,
                    f"该插件仅支持至 Data.O.G v{max_platform_version}（当前为 v{current_platform_version}）",
                )
        except ValueError:
            pass
    return True, f"兼容当前平台 v{current_platform_version}"


def inspect_distribution_package_bytes(
    raw_bytes: bytes,
    filename: str = "",
    *,
    base_version: str,
    running_version: str,
    verifier_pubkey: Optional[bytes] = None,
) -> Dict[str, Any]:
    """自动识别并执行 Ed25519 + SHA-256 验签，返回规范化的增量更新包或应用插件元数据."""
    if not raw_bytes:
        raise ValueError("分发包文件为空")
    if len(raw_bytes) > MAX_DIST_PACKAGE_BYTES:
        raise ValueError(f"分发包体积超过 {MAX_DIST_PACKAGE_BYTES // (1024 * 1024)} MB 安全上限")

    hint = _peek_package_kind_hint(raw_bytes, filename)
    order = ("plugin", "update") if hint == "plugin" else ("update", "plugin")
    file_sha = hashlib.sha256(raw_bytes).hexdigest()

    errors: Dict[str, Tuple[str, str]] = {}
    for candidate_kind in order:
        if candidate_kind == "update":
            try:
                verified = update_bootstrap.verify_update_package_bytes(
                    raw_bytes,
                    base_version=None,
                    verifier_pubkey=verifier_pubkey,
                )
                manifest = verified["manifest"]
                ver = manifest["version"]
                min_base = manifest["min_base_version"]
                compat_ok, compat_msg = update_bootstrap.check_version_compatibility(
                    ver, base_version, min_base
                )
                return {
                    "kind": "update",
                    "target_id": "dataog",
                    "plugin_id": "",
                    "name": f"Data.O.G v{ver}",
                    "version": ver,
                    "series": update_bootstrap.format_series(ver),
                    "min_base_version": min_base,
                    "min_platform_version": min_base,
                    "max_platform_version": "",
                    "api_version": "",
                    "summary": str(manifest.get("summary") or "").strip(),
                    "notes": str(manifest.get("notes") or "").strip(),
                    "author": "Data.O.G",
                    "built_at": str(manifest.get("built_at") or "").strip(),
                    "desktop_app": {},
                    "sha256": str(verified["dgp_sha256"]),
                    "file_sha256": file_sha,
                    "size_bytes": len(raw_bytes),
                    "file_count": int(verified.get("code_file_count") or 0) + int(verified.get("static_file_count") or 0),
                    "encrypted": bool(verified.get("encrypted", True)),
                    "cipher": str(verified.get("cipher") or ""),
                    "recommended_filename": _recommended_dist_filename("update", "dataog", ver, filename),
                    "recommended_rel_path": canonical_dist_rel_path("update", "dataog", ver, filename),
                    "compatible_with_self": bool(compat_ok),
                    "compatibility_message": str(compat_msg or ""),
                }
            except update_bootstrap.UpdateVerificationError as exc:
                errors["update"] = (exc.code, exc.message)
            except Exception as exc:
                errors["update"] = ("INVALID", str(exc))
        else:
            try:
                verified = verify_plugin_package_bytes(
                    raw_bytes,
                    platform_version=None,
                    verifier_pubkey=verifier_pubkey,
                )
                manifest = verified["manifest"]
                pid = str(manifest["plugin_id"])
                ver = str(manifest["version"])
                min_pv = str(manifest["min_platform_version"])
                max_pv = str(manifest.get("max_platform_version") or "")
                api_ver = str(manifest.get("api_version") or PLATFORM_ABI_VERSION)
                compat_ok, compat_msg = _check_plugin_platform_compat(
                    api_version=api_ver,
                    min_platform_version=min_pv,
                    max_platform_version=max_pv,
                    current_platform_version=running_version,
                )
                return {
                    "kind": "plugin",
                    "target_id": pid,
                    "plugin_id": pid,
                    "name": str(manifest["name"]),
                    "version": ver,
                    "series": "",
                    "min_base_version": "",
                    "min_platform_version": min_pv,
                    "max_platform_version": max_pv,
                    "api_version": api_ver,
                    "summary": str(manifest.get("summary") or "").strip(),
                    "notes": "",
                    "author": str(manifest.get("author") or "").strip(),
                    "built_at": str(manifest.get("built_at") or "").strip(),
                    "desktop_app": dict(manifest.get("desktop_app") or {}),
                    "sha256": str(verified["dogapp_sha256"]),
                    "file_sha256": file_sha,
                    "size_bytes": len(raw_bytes),
                    "file_count": int(verified.get("file_count") or 0),
                    "encrypted": bool(verified.get("encrypted", True)),
                    "cipher": str(verified.get("cipher") or ""),
                    "recommended_filename": _recommended_dist_filename("plugin", pid, ver, filename),
                    "recommended_rel_path": canonical_dist_rel_path("plugin", pid, ver, filename),
                    "compatible_with_self": bool(compat_ok),
                    "compatibility_message": str(compat_msg or ""),
                }
            except PluginVerificationError as exc:
                errors["plugin"] = (exc.code, exc.message)
            except Exception as exc:
                errors["plugin"] = ("INVALID", str(exc))

    # 优先返回与魔数/扩展名匹配且更具指向性的签名/格式错误
    sig_codes = {"SIGNATURE_INVALID", "MAC_INVALID", "HASH_MISMATCH", "TAMPERED", "FORBIDDEN_CONTENT"}
    if hint and hint in errors:
        raise ValueError(errors[hint][1])
    for k in ("update", "plugin"):
        if k in errors and errors[k][0] in sig_codes:
            raise ValueError(errors[k][1])
    if "update" in errors and "plugin" in errors:
        raise ValueError(
            "该文件不是已签名的 Data.O.G 增量更新包或 4.0 应用插件包"
            f"（更新包校验：{errors['update'][1]}）"
        )
    first_err = next(iter(errors.values()), ("INVALID", "分发包校验失败"))
    raise ValueError(first_err[1])


def _read_catalog_json(dist_root_abs: str) -> Dict[str, Any]:
    cat_path = os.path.join(dist_root_abs, DIST_CATALOG_FILENAME)
    if not os.path.isfile(cat_path):
        return {"schema": DIST_CATALOG_SCHEMA, "updated_at": "", "items": {}}
    try:
        with open(cat_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("items"), dict):
            return {
                "schema": str(data.get("schema") or DIST_CATALOG_SCHEMA),
                "updated_at": str(data.get("updated_at") or ""),
                "items": {
                    str(k): dict(v)
                    for k, v in data["items"].items()
                    if isinstance(k, str) and isinstance(v, dict)
                },
            }
    except Exception:
        pass
    return {"schema": DIST_CATALOG_SCHEMA, "updated_at": "", "items": {}}


def write_catalog_json(
    worktree_dir: str,
    *,
    upsert_entries: Optional[Dict[str, Dict[str, Any]]] = None,
    remove_rel_paths: Sequence[str] = (),
    dist_rel_root: str = DIST_DIR_NAME,
) -> str:
    """维护 `_dataog_dist/catalog.json` 可读元信息索引（仅存发布署名/备注，验签仍以包文件为准）."""
    clean_root = validate_remote_path(dist_rel_root) or DIST_DIR_NAME
    dist_abs = os.path.join(worktree_dir, *clean_root.split("/"))
    os.makedirs(dist_abs, exist_ok=True)
    catalog = _read_catalog_json(dist_abs)
    items: Dict[str, Dict[str, Any]] = dict(catalog.get("items") or {})

    for rm_rel in remove_rel_paths:
        items.pop(str(rm_rel).replace("\\", "/").strip("/"), None)

    for rel_key, entry in (upsert_entries or {}).items():
        norm_key = str(rel_key).replace("\\", "/").strip("/")
        if norm_key and isinstance(entry, dict):
            items[norm_key] = dict(entry)

    # 自动剔除磁盘上已不存在的陈旧索引项
    for existing_rel in list(items.keys()):
        full = os.path.join(worktree_dir, *existing_rel.split("/"))
        if not os.path.isfile(full):
            items.pop(existing_rel, None)

    out_obj = {
        "schema": DIST_CATALOG_SCHEMA,
        "updated_at": _now_iso(),
        "items": {k: items[k] for k in sorted(items.keys())},
    }
    cat_abs = os.path.join(dist_abs, DIST_CATALOG_FILENAME)
    clear_readonly_attr(cat_abs)
    with open(cat_abs, "wb") as fh:
        fh.write((json.dumps(out_obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return f"{clean_root}/{DIST_CATALOG_FILENAME}"


def _list_dist_roots(worktree_dir: str, remote_path: str = "") -> List[Tuple[str, str]]:
    """列出工作副本中存在的分发目录（默认根目录 `_dataog_dist`，兼顾 `remote_path/_dataog_dist`）."""
    if not worktree_dir or not os.path.isdir(worktree_dir):
        return []
    real_wt = os.path.realpath(worktree_dir)
    norm_wt = os.path.normcase(real_wt)
    norm_sep = os.path.normcase(os.sep)

    rel_candidates = [DIST_DIR_NAME]
    clean_remote = validate_remote_path(remote_path) if remote_path else ""
    if clean_remote and not _is_explicit_workspace_file(clean_remote) and not clean_remote.lower().endswith(".dataog.json"):
        sub_dist = f"{clean_remote}/{DIST_DIR_NAME}"
        if sub_dist not in rel_candidates:
            rel_candidates.append(sub_dist)

    roots: List[Tuple[str, str]] = []
    seen_real: set[str] = set()
    for rel_root in rel_candidates:
        cand_abs = os.path.realpath(os.path.join(real_wt, *rel_root.split("/")))
        norm_cand = os.path.normcase(cand_abs)
        if not norm_cand.startswith(norm_wt + norm_sep):
            continue
        if norm_cand in seen_real or not os.path.isdir(cand_abs):
            continue
        seen_real.add(norm_cand)
        roots.append((rel_root, cand_abs))
    return roots


def compact_pending_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """生成用于 bootstrap / status 推送的精简待安装项摘要（零路径泄露）."""
    return {
        "item_key": item["item_key"],
        "kind": item["kind"],
        "action_kind": item["action_kind"],
        "target_id": item["target_id"],
        "plugin_id": item.get("plugin_id") or "",
        "name": item["name"],
        "version": item["version"],
        "current_version": item.get("current_version") or "",
        "series": item.get("series") or "",
        "summary": item.get("summary") or "",
        "release_note": item.get("release_note") or "",
        "published_by": item.get("published_by") or "",
        "published_at": item.get("published_at") or "",
        "rel_path": item["rel_path"],
        "sha256": item["sha256"],
        "size_bytes": int(item.get("size_bytes") or 0),
        "desktop_app": item.get("desktop_app") or {},
    }


def scan_worktree_distribution(
    *,
    worktree_dir: str,
    remote_path: str = "",
    update_hub: Any = None,
    plugin_hub: Any = None,
    scan_cache: Optional[Dict[str, Any]] = None,
    preferences: Optional[Dict[str, Any]] = None,
    repo_enabled: bool = False,
    provider: str = "git",
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """扫描工作副本 `_dataog_dist/` 中的全部更新包与插件包，执行验签缓存与同版本兼容性匹配.

    返回 `(result_payload, updated_scan_cache)`。
    """
    prefs = normalize_dist_preferences(preferences)
    dismissed_versions: Dict[str, Dict[str, Any]] = prefs["dismissed_versions"]
    muted_plugins: Dict[str, Dict[str, Any]] = prefs["muted_plugins"]

    base_ver = str(getattr(update_hub, "base_version", "") or "5.3.6")
    running_ver = str(
        getattr(update_hub, "running_version", "")
        or getattr(plugin_hub, "platform_version", "")
        or base_ver
    )
    verifier_pubkey = (
        getattr(update_hub, "verifier_pubkey", None)
        if update_hub is not None
        else getattr(plugin_hub, "verifier_pubkey", None)
    )
    pk_fp = _pubkey_fingerprint(verifier_pubkey)

    update_status = update_hub.get_status() if update_hub is not None else {}
    plugin_status = plugin_hub.get_status() if plugin_hub is not None else {}

    running_patch_ver = str(update_status.get("running_patch_version") or "")
    active_patch_ver = str(update_status.get("active_patch_version") or "")
    update_restart_req = bool(update_status.get("restart_required"))
    effective_app_ver = running_ver
    if active_patch_ver:
        try:
            if update_bootstrap.parse_semver(active_patch_ver) > update_bootstrap.parse_semver(effective_app_ver):
                effective_app_ver = active_patch_ver
        except ValueError:
            pass

    installed_plugins_by_id: Dict[str, Dict[str, Any]] = {}
    for p in (plugin_status.get("plugins") or []):
        if isinstance(p, dict) and p.get("plugin_id"):
            installed_plugins_by_id[str(p["plugin_id"])] = p

    old_cache = scan_cache if isinstance(scan_cache, dict) else {}
    new_cache: Dict[str, Any] = {}

    dist_roots = _list_dist_roots(worktree_dir, remote_path)
    real_wt = os.path.realpath(worktree_dir) if worktree_dir and os.path.isdir(worktree_dir) else ""
    norm_wt = os.path.normcase(real_wt) if real_wt else ""
    norm_sep = os.path.normcase(os.sep)

    valid_items: List[Dict[str, Any]] = []
    invalid_items: List[Dict[str, Any]] = []

    for _rel_root, dist_abs in dist_roots:
        catalog_meta = _read_catalog_json(dist_abs).get("items") or {}
        for cur_root, dirnames, filenames in os.walk(dist_abs):
            dirnames[:] = sorted(d for d in dirnames if d not in (".git", ".svn") and not d.startswith("."))
            for fname in sorted(filenames):
                low = fname.lower()
                if fname.startswith(".") or low in _IGNORED_FILENAMES or not low.endswith(ALLOWED_DIST_EXTS):
                    continue
                full_abs = os.path.join(cur_root, fname)
                if os.path.islink(full_abs) or not os.path.isfile(full_abs):
                    continue
                real_file = os.path.realpath(full_abs)
                if norm_wt and not os.path.normcase(real_file).startswith(norm_wt + norm_sep):
                    continue
                rel_path = os.path.relpath(real_file, real_wt).replace("\\", "/")
                try:
                    st_stat = os.stat(real_file)
                    fsize = int(st_stat.st_size)
                    mtime_ns = int(getattr(st_stat, "st_mtime_ns", int(st_stat.st_mtime * 1e9)))
                except OSError:
                    continue

                cache_sig = f"v2:{fsize}:{mtime_ns}:{pk_fp}"
                cached_entry = old_cache.get(rel_path)
                inspected: Optional[Dict[str, Any]] = None
                err_reason = ""

                if isinstance(cached_entry, dict) and cached_entry.get("sig") == cache_sig:
                    if cached_entry.get("ok") and isinstance(cached_entry.get("meta"), dict):
                        inspected = dict(cached_entry["meta"])
                    else:
                        err_reason = str(cached_entry.get("error") or "签名或格式校验失败")
                    new_cache[rel_path] = cached_entry
                else:
                    if fsize > MAX_DIST_PACKAGE_BYTES:
                        err_reason = f"文件体积超过 {MAX_DIST_PACKAGE_BYTES // (1024 * 1024)} MB 安全上限"
                    elif fsize <= 0:
                        err_reason = "文件为空"
                    else:
                        try:
                            with open(real_file, "rb") as fh:
                                raw = fh.read(MAX_DIST_PACKAGE_BYTES + 1)
                            inspected = inspect_distribution_package_bytes(
                                raw,
                                fname,
                                base_version=base_ver,
                                running_version=running_ver,
                                verifier_pubkey=verifier_pubkey,
                            )
                        except Exception as exc:
                            err_reason = str(exc or "签名或格式校验失败")
                    if inspected is not None:
                        new_cache[rel_path] = {"sig": cache_sig, "ok": True, "meta": dict(inspected)}
                    else:
                        new_cache[rel_path] = {"sig": cache_sig, "ok": False, "error": err_reason}

                if inspected is None:
                    invalid_items.append(
                        {
                            "rel_path": rel_path,
                            "file_name": fname,
                            "size_bytes": fsize,
                            "reason": err_reason,
                        }
                    )
                    continue

                cat_info = catalog_meta.get(rel_path) if isinstance(catalog_meta.get(rel_path), dict) else {}
                kind = str(inspected["kind"])
                ver = str(inspected["version"])
                target_id = str(inspected["target_id"])
                item_key = make_version_dismiss_key(kind, target_id, ver)

                # 实时判定与本机版本的兼容状态与安装状态（绝不使用过期缓存状态）
                compatible = False
                compat_msg = ""
                install_state = "incompatible"
                action_kind = ""
                current_version = ""
                ignored = False
                ignore_scope = ""

                if kind == "update":
                    min_base = str(inspected.get("min_base_version") or update_bootstrap.compute_min_base_version(ver))
                    compatible, compat_msg = update_bootstrap.check_version_compatibility(ver, base_ver, min_base)
                    current_version = effective_app_ver
                    if not compatible:
                        install_state = "incompatible"
                    elif active_patch_ver == ver and update_restart_req:
                        install_state = "pending_restart"
                    else:
                        try:
                            if update_bootstrap.parse_semver(ver) <= update_bootstrap.parse_semver(effective_app_ver):
                                install_state = "up_to_date"
                            else:
                                install_state = "available"
                                action_kind = "update"
                        except ValueError:
                            install_state = "incompatible"
                    if item_key in dismissed_versions:
                        ignored = True
                        ignore_scope = "version"
                else:
                    pid = str(inspected.get("plugin_id") or target_id)
                    compatible, compat_msg = _check_plugin_platform_compat(
                        api_version=str(inspected.get("api_version") or PLATFORM_ABI_VERSION),
                        min_platform_version=str(inspected.get("min_platform_version") or "4.0.0"),
                        max_platform_version=str(inspected.get("max_platform_version") or ""),
                        current_platform_version=running_ver,
                    )
                    inst = installed_plugins_by_id.get(pid)
                    if inst:
                        cur_active = str(inst.get("active_version") or inst.get("running_version") or "")
                        current_version = cur_active
                        if not compatible:
                            install_state = "incompatible"
                        elif inst.get("pending_action") == "uninstall":
                            install_state = "pending_uninstall"
                        elif cur_active == ver and inst.get("restart_required"):
                            install_state = "pending_restart"
                        else:
                            try:
                                if cur_active and update_bootstrap.parse_semver(ver) <= update_bootstrap.parse_semver(cur_active):
                                    install_state = "up_to_date"
                                else:
                                    install_state = "available"
                                    action_kind = "upgrade"
                            except ValueError:
                                install_state = "incompatible"
                    else:
                        if not compatible:
                            install_state = "incompatible"
                        else:
                            install_state = "available"
                            action_kind = "install"
                    if pid in muted_plugins:
                        ignored = True
                        ignore_scope = "plugin"
                    elif item_key in dismissed_versions:
                        ignored = True
                        ignore_scope = "version"

                pub_at = str(cat_info.get("published_at") or "").strip()
                if not pub_at:
                    try:
                        pub_at = datetime.datetime.fromtimestamp(st_stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                    except Exception:
                        pub_at = ""

                valid_items.append(
                    {
                        "item_key": item_key,
                        "kind": kind,
                        "action_kind": action_kind,
                        "target_id": target_id,
                        "plugin_id": str(inspected.get("plugin_id") or ""),
                        "name": str(inspected["name"]),
                        "version": ver,
                        "current_version": current_version,
                        "series": str(inspected.get("series") or ""),
                        "min_base_version": str(inspected.get("min_base_version") or ""),
                        "min_platform_version": str(inspected.get("min_platform_version") or ""),
                        "max_platform_version": str(inspected.get("max_platform_version") or ""),
                        "api_version": str(inspected.get("api_version") or ""),
                        "summary": str(inspected.get("summary") or ""),
                        "notes": str(inspected.get("notes") or ""),
                        "release_note": str(cat_info.get("release_note") or inspected.get("notes") or inspected.get("summary") or "").strip(),
                        "author": str(inspected.get("author") or ""),
                        "published_by": str(cat_info.get("published_by") or ""),
                        "published_at": pub_at,
                        "source_channel": "catalog" if cat_info else "manual_repo",
                        "desktop_app": dict(inspected.get("desktop_app") or {}),
                        "rel_path": rel_path,
                        "file_name": fname,
                        "sha256": str(inspected["sha256"]),
                        "file_sha256": str(inspected.get("file_sha256") or ""),
                        "size_bytes": fsize,
                        "encrypted": bool(inspected.get("encrypted", True)),
                        "compatible": bool(compatible),
                        "compatibility_message": str(compat_msg or ""),
                        "install_state": install_state,
                        "ignored": bool(ignored),
                        "ignore_scope": ignore_scope,
                        "is_latest_candidate": False,
                        "superseded": False,
                    }
                )

    # 同类可安装候选包自动去重：仅对每个大版本系列更新 / 每个插件的最高兼容版本触发提醒
    best_by_group: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for item in valid_items:
        if item["install_state"] != "available":
            continue
        if item["kind"] == "update":
            try:
                upd_group = update_bootstrap.format_series(item["version"])
            except ValueError:
                upd_group = str(item.get("series") or "")
            grp_key = ("update", upd_group)
        else:
            grp_key = (item["kind"], item["target_id"])
        cur_best = best_by_group.get(grp_key)
        try:
            ver_t = update_bootstrap.parse_semver(item["version"])
        except ValueError:
            ver_t = (0, 0, 0)
        if cur_best is None:
            best_by_group[grp_key] = item
        else:
            try:
                best_t = update_bootstrap.parse_semver(cur_best["version"])
            except ValueError:
                best_t = (0, 0, 0)
            if ver_t > best_t or (ver_t == best_t and item["rel_path"] > cur_best["rel_path"]):
                best_by_group[grp_key] = item

    best_paths = {it["rel_path"] for it in best_by_group.values()}
    for item in valid_items:
        if item["install_state"] == "available":
            if item["rel_path"] in best_paths:
                item["is_latest_candidate"] = True
            else:
                item["superseded"] = True

    def _sort_key(it: Dict[str, Any]) -> Tuple[int, int, Tuple[int, int, int], str]:
        kind_ord = 0 if it["kind"] == "update" else 1
        act_ord = 0 if it["action_kind"] == "update" else (1 if it["action_kind"] == "upgrade" else 2)
        try:
            vt = update_bootstrap.parse_semver(it["version"])
        except ValueError:
            vt = (0, 0, 0)
        return (kind_ord, act_ord, (-vt[0], -vt[1], -vt[2]), it["name"].lower())

    valid_items.sort(key=_sort_key)

    pending_items = [
        it for it in valid_items if it["install_state"] == "available" and it["is_latest_candidate"] and not it["ignored"]
    ]
    ignored_items = [
        it for it in valid_items if it["install_state"] == "available" and it["is_latest_candidate"] and it["ignored"]
    ]
    installed_items = [
        it for it in valid_items if it["install_state"] in ("up_to_date", "pending_restart")
    ]
    incompatible_items = [it for it in valid_items if it["install_state"] == "incompatible"]

    now_s = _now_str()
    summary = {
        "pending_count": len(pending_items),
        "pending_updates": sum(1 for x in pending_items if x["kind"] == "update"),
        "pending_plugins": sum(1 for x in pending_items if x["kind"] == "plugin"),
        "ignored_count": len(ignored_items),
        "installed_count": len(installed_items),
        "incompatible_count": len(incompatible_items),
        "total_count": len(valid_items),
        "invalid_count": len(invalid_items),
        "last_checked_at": now_s,
        "pending_items": [compact_pending_item(x) for x in pending_items[:20]],
    }

    pref_entries: List[Dict[str, Any]] = []
    for k, v in sorted(dismissed_versions.items()):
        pref_entries.append(
            {
                "scope": "version",
                "key": k,
                "kind": str(v.get("kind") or ("update" if k.startswith("update:") else "plugin")),
                "target_id": str(v.get("target_id") or ("dataog" if k.startswith("update:") else "")),
                "version": str(v.get("version") or ""),
                "title": str(v.get("title") or k),
                "dismissed_at": str(v.get("dismissed_at") or ""),
            }
        )
    for pid, v in sorted(muted_plugins.items()):
        pref_entries.append(
            {
                "scope": "plugin",
                "key": f"plugin:{pid}",
                "kind": "plugin",
                "target_id": pid,
                "version": "",
                "title": str(v.get("name") or pid),
                "dismissed_at": str(v.get("muted_at") or ""),
            }
        )

    payload = {
        "repo_enabled": bool(repo_enabled),
        "provider": str(provider or "git"),
        "dist_dir": DIST_DIR_NAME,
        "current_running_version": running_ver,
        "current_base_version": base_ver,
        "current_series": update_bootstrap.format_series(base_ver),
        "running_patch_version": running_patch_ver,
        "active_patch_version": active_patch_ver,
        "update_restart_required": update_restart_req,
        "plugin_restart_required": bool(plugin_status.get("restart_required")),
        "summary": summary,
        "pending_items": pending_items,
        "ignored_items": ignored_items,
        "installed_items": installed_items,
        "incompatible_items": incompatible_items,
        "invalid_items": invalid_items,
        "all_items": valid_items,
        "ignored_rules": pref_entries,
    }
    return payload, new_cache
