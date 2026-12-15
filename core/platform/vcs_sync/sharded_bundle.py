"""Data.O.G Git / SVN 分支命名分片工作区序列化、增量差异比对与无损重建引擎.

设计目标：
1. 在线文件名强制与 Git / SVN 分支名一致（`<branch>/<branch>.dataog.json` + 分片小文件），彻底消除多客户端本机工作区命名冲突；
2. 将原本 40+ MB 的单体 SQLite 二进制拆分为按业务域与「连接 × Schema」精细分片的确定性纯文本 JSON / JSONL 小文件；
3. 每次同步先按分片内容与本地工作副本逐一比对，仅写入并提交真正发生新增、修改或删除的小文件，未改动分片零写入、零上传；
4. 严格维持 Layer 3 零密钥安全白名单，兼容 3.0 / 4.0 插件 `scope="workspace"` 共享表与遗留 `.dataog.db` 平滑迁移。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import unquote, urlsplit

from core.platform.storage.schema import (
    PRIVATE_ONLY_TABLES,
    WORKSPACE_META_KEYS,
    ensure_columns_for_table,
    init_workspace_schema_on_conn,
)
from core.platform.workspace_hub import (
    WORKSPACE_FORMAT_VERSION,
    _TOPOLOGY_SAFE_COLS,
    _get_table_columns,
    _get_table_names,
    _read_safe_topology_rows,
    _read_whitelisted_meta,
    _sanitize_extra_props_json,
    sanitize_jdbc_url,
)

SHARDED_BUNDLE_SCHEMA = "dataog-vcs-sharded/v2"
SHARDED_MANIFEST_EXT = ".dataog.json"

_SAFE_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")
_BRANCH_BAD_CHARS_RE = re.compile(r'[\\/:*?"<>|\s\x00-\x1f]+')


@dataclass
class BundleDiffResult:
    """工作副本分片增量比对结果."""

    added: List[str] = field(default_factory=list)
    modified: List[str] = field(default_factory=list)
    deleted: List[str] = field(default_factory=list)
    unchanged: List[str] = field(default_factory=list)
    transfer_bytes: int = 0
    total_bytes: int = 0
    total_files: int = 0

    @property
    def changed_files(self) -> List[str]:
        return [*self.added, *self.modified]

    @property
    def has_changes(self) -> bool:
        return bool(self.added or self.modified or self.deleted)

    def to_summary_dict(self) -> Dict[str, Any]:
        return {
            "added_count": len(self.added),
            "modified_count": len(self.modified),
            "deleted_count": len(self.deleted),
            "unchanged_count": len(self.unchanged),
            "changed_count": len(self.added) + len(self.modified) + len(self.deleted),
            "total_files": self.total_files,
            "transfer_bytes": self.transfer_bytes,
            "total_bytes": self.total_bytes,
        }


def sanitize_branch_bundle_name(branch_name: str, *, fallback: str = "main") -> str:
    """将 Git / SVN 分支名规范化为跨平台安全目录与清单文件名（强制与分支名一致）."""
    raw = str(branch_name or "").strip()
    cleaned = _BRANCH_BAD_CHARS_RE.sub("_", raw)
    cleaned = re.sub(r"_+", "_", cleaned).strip("._-")
    if not cleaned or cleaned in (".", "..", ".git", ".svn"):
        return fallback
    return cleaned[:64]


def derive_svn_branch_name(repo_url: str) -> str:
    """从 SVN 仓库 URL 自动推导规范分支名（识别 branches/<name> / tags/<name>，其余普通同步路径统一回退 trunk，避免同名目录套娃）."""
    raw = str(repo_url or "").strip()
    if not raw:
        return "trunk"
    path_part = raw
    try:
        sp = urlsplit(raw)
        if sp.scheme and sp.path:
            path_part = sp.path
    except Exception:
        pass

    segs = [unquote(s).strip() for s in path_part.replace("\\", "/").split("/") if s.strip()]
    if not segs:
        return "trunk"

    low_segs = [s.lower() for s in segs]
    for marker in ("branches", "tags"):
        if marker in low_segs:
            idx = low_segs.index(marker)
            if idx + 1 < len(segs):
                return sanitize_branch_bundle_name(segs[idx + 1], fallback="trunk")

    return "trunk"


def resolve_branch_bundle_layout(
    *,
    provider: str,
    repo_url: str,
    effective_branch: str,
    remote_path: str = "",
) -> Tuple[str, str, str]:
    """根据分支名与可选基础目录，返回 `(bundle_name, bundle_dir_rel, manifest_rel)`."""
    fallback = "trunk" if provider == "svn" else "main"
    raw_branch = (effective_branch or "").strip()
    if not raw_branch:
        raw_branch = derive_svn_branch_name(repo_url) if provider == "svn" else "main"
    bundle_name = sanitize_branch_bundle_name(raw_branch, fallback=fallback)

    clean_remote = str(remote_path or "").strip().replace("\\", "/").strip("/")
    low = clean_remote.lower()
    if low.endswith(".dataog.db") or low.endswith(".db") or low.endswith(SHARDED_MANIFEST_EXT):
        clean_remote = "/".join(clean_remote.split("/")[:-1])

    if not clean_remote:
        bundle_dir = bundle_name
    else:
        parts = [p for p in clean_remote.split("/") if p]
        if parts and parts[-1].lower() == bundle_name.lower():
            bundle_dir = "/".join(parts)
        else:
            bundle_dir = "/".join([*parts, bundle_name])

    manifest_rel = f"{bundle_dir}/{bundle_name}{SHARDED_MANIFEST_EXT}"
    return bundle_name, bundle_dir, manifest_rel


def _safe_shard_slug(raw: str, *, fallback: str = "default") -> str:
    """生成跨平台 ASCII 安全且零冲突（区分大小写与中文）的分片文件短标识."""
    txt = str(raw or "").strip()
    ascii_part = re.sub(r"[^A-Za-z0-9._-]+", "_", txt).strip("._-")[:28]
    digest = hashlib.sha1(txt.encode("utf-8")).hexdigest()[:8]
    base = ascii_part or fallback
    return f"{base}_{digest}"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _win_long_path(path: str) -> str:
    """在 Windows 下对超长路径 (>=240 字符) 自动附加扩展前缀，避免 MAX_PATH 触发假缺失."""
    if os.name != "nt" or not path:
        return path
    abs_p = os.path.abspath(path)
    if len(abs_p) < 240 or abs_p.startswith("\\\\?\\"):
        return path
    if abs_p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + abs_p[2:]
    return "\\\\?\\" + abs_p


def _normalize_text_shard_bytes(data: bytes) -> bytes:
    """将 Windows CRLF / 旧 Mac CR 行尾归一化为 LF（JSON/JSONL 字符串值内换行已转义，零语义损失）."""
    if b"\r" not in data:
        return data
    return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _verify_and_normalize_shard_bytes(data: bytes, expected_sha: str) -> Tuple[bool, bytes]:
    """校验分片 SHA-256，同时兼容 SVN svn:eol-style=native 或 Git core.autocrlf=true 引起的 CRLF 行尾转换."""
    exp = str(expected_sha or "").strip().lower()
    if not exp:
        return True, data
    if _sha256_bytes(data) == exp:
        return True, data
    if b"\r" in data:
        norm = _normalize_text_shard_bytes(data)
        if _sha256_bytes(norm) == exp:
            return True, norm
    return False, data


def _encode_json_pretty(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _encode_jsonl_rows(rows: Sequence[Dict[str, Any]]) -> bytes:
    lines = [
        json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        for row in rows
    ]
    return ("\n".join(lines) + "\n").encode("utf-8") if lines else b""


def _validate_safe_rel_shard_path(rel_path: str) -> str:
    clean = str(rel_path or "").replace("\\", "/").strip("/")
    if not clean:
        raise ValueError("分片路径不能为空")
    parts = [p for p in clean.split("/") if p]
    for seg in parts:
        if seg in (".", "..", ".git", ".svn"):
            raise ValueError(f"非法分片路径: {rel_path}")
    return "/".join(parts)


def export_sqlite_conn_to_shards(
    src_conn: sqlite3.Connection,
    *,
    bundle_name: str,
    branch_name: str,
    include_metadata_cache: bool = True,
    workspace_name: str = "默认工作区",
    workspace_description: str = "",
    content_digest: str = "",
    stats: Optional[Dict[str, Any]] = None,
    committed_at: str = "",
    force_seq: int = 0,
    commit_note: str = "",
    rolled_back_to: str = "",
    extra_workspace_tables: Optional[Sequence[Tuple[str, str, List[Tuple[str, str]]]]] = None,
    extra_meta_keys: Optional[Sequence[str]] = None,
    extra_private_tables: Optional[Sequence[str]] = None,
    progress_cb: Optional[Callable[[str, int], None]] = None,
) -> Tuple[Dict[str, bytes], Dict[str, Any]]:
    """将工作区只读 SQLite 连接拆分为确定性、零密钥的多小文件分片字典 `{rel_inside_bundle: bytes}` 与清单对象."""
    src_tables = _get_table_names(src_conn)
    private_forbidden = set(PRIVATE_ONLY_TABLES)
    if extra_private_tables:
        private_forbidden.update(str(t).strip() for t in extra_private_tables if str(t).strip())

    safe_plugin_specs: List[Tuple[str, str, List[Tuple[str, str]]]] = []
    for tbl, ddl, exp_cols in (extra_workspace_tables or ()):
        clean_tbl = str(tbl or "").strip()
        if clean_tbl and clean_tbl not in private_forbidden and _SAFE_IDENT_RE.match(clean_tbl):
            safe_plugin_specs.append((clean_tbl, str(ddl or ""), list(exp_cols or [])))

    allowed_meta_keys = set(WORKSPACE_META_KEYS)
    if extra_meta_keys:
        allowed_meta_keys.update(str(k) for k in extra_meta_keys if str(k))

    data_files: Dict[str, bytes] = {}
    shard_rows: Dict[str, int] = {}

    def _put_shard(rel: str, payload: bytes, rows_count: int) -> None:
        if payload:
            data_files[rel] = payload
            shard_rows[rel] = rows_count

    # 1. workspace_meta.json（严格白名单）
    meta_map = _read_whitelisted_meta(src_conn, src_tables, extra_meta_keys=list(allowed_meta_keys))
    meta_map["workspace_format_version"] = WORKSPACE_FORMAT_VERSION
    meta_map["workspace_name"] = workspace_name
    meta_map["workspace_description"] = workspace_description
    clean_meta = {k: v for k, v in meta_map.items() if k in allowed_meta_keys}
    _put_shard("workspace_meta.json", _encode_json_pretty(clean_meta), len(clean_meta))

    # 2. connection_topology.json（严格无密码）
    topo_rows = _read_safe_topology_rows(src_conn, src_tables)
    topo_rows.sort(key=lambda r: str(r.get("connection_id") or ""))
    _put_shard("connection_topology.json", _encode_json_pretty(topo_rows), len(topo_rows))

    if progress_cb:
        progress_cb("已导出元信息与数据源拓扑", 22)

    def _query_table_dicts(
        tbl: str,
        *,
        skip_auto_id: bool,
        order_cols: Sequence[str] = (),
    ) -> List[Dict[str, Any]]:
        if tbl not in src_tables:
            return []
        avail = sorted(
            c
            for c in _get_table_columns(src_conn, tbl)
            if _SAFE_IDENT_RE.match(c) and (not skip_auto_id or c != "id")
        )
        if not avail:
            return []
        col_sql = ", ".join(f'"{c}"' for c in avail)
        eff_order = [c for c in order_cols if c in avail] or avail
        ord_sql = ", ".join(f'"{c}"' for c in eff_order)
        rows = src_conn.execute(f'SELECT {col_sql} FROM "{tbl}" ORDER BY {ord_sql}').fetchall()
        return [{c: r[c] for c in avail} for r in rows]

    # 3. standard_dictionary：按 std_code 哈希首字符拆分为最多 16 个确定性小分片，改 1 条标准只动 1 个小文件
    std_rows = _query_table_dicts("standard_dictionary", skip_auto_id=True, order_cols=("std_code",))
    std_buckets: Dict[str, List[Dict[str, Any]]] = {}
    for row in std_rows:
        code = str(row.get("std_code") or "")
        b = hashlib.sha1(code.encode("utf-8")).hexdigest()[0]
        std_buckets.setdefault(b, []).append(row)
    for b in sorted(std_buckets.keys()):
        b_rows = std_buckets[b]
        _put_shard(f"standards/std_{b}.jsonl", _encode_jsonl_rows(b_rows), len(b_rows))

    # 3b. standard_adaptation_policies：团队共享自定义动态落标适配策略模板
    adapt_rows = _query_table_dicts(
        "standard_adaptation_policies",
        skip_auto_id=True,
        order_cols=("policy_id",),
    )
    if adapt_rows:
        _put_shard(
            "standards/adaptation_policies.jsonl",
            _encode_jsonl_rows(adapt_rows),
            len(adapt_rows),
        )

    # 4. field_standard_bindings：按 (connection_id, schema_name) 拆分小文件
    fsb_rows = _query_table_dicts(
        "field_standard_bindings",
        skip_auto_id=True,
        order_cols=("connection_id", "schema_name", "table_name", "column_name", "col_key"),
    )
    fsb_groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for row in fsb_rows:
        key = (str(row.get("connection_id") or ""), str(row.get("schema_name") or "public"))
        fsb_groups.setdefault(key, []).append(row)
    for (cid, sname) in sorted(fsb_groups.keys()):
        grp = fsb_groups[(cid, sname)]
        rel = f"bindings/{_safe_shard_slug(cid, fallback='conn')}__{_safe_shard_slug(sname, fallback='schema')}.jsonl"
        _put_shard(rel, _encode_jsonl_rows(grp), len(grp))

    # 5. 跨环境映射与贯标队列/变更台账/Checkpoint
    ctb_rows = _query_table_dicts("cross_table_bindings", skip_auto_id=True, order_cols=("std_table_key",))
    if ctb_rows:
        _put_shard("cross_env/cross_table_bindings.jsonl", _encode_jsonl_rows(ctb_rows), len(ctb_rows))

    ccb_rows = _query_table_dicts(
        "cross_column_bindings",
        skip_auto_id=True,
        order_cols=("std_table_key", "row_index", "std_col_name"),
    )
    if ccb_rows:
        _put_shard("cross_env/cross_column_bindings.jsonl", _encode_jsonl_rows(ccb_rows), len(ccb_rows))

    cl_rows = _query_table_dicts("cmp_links", skip_auto_id=False, order_cols=("sort_order", "link_id"))
    if cl_rows:
        _put_shard("cross_env/cmp_links.jsonl", _encode_jsonl_rows(cl_rows), len(cl_rows))

    mig_rows = _query_table_dicts(
        "migration_items",
        skip_auto_id=True,
        order_cols=("connection_id", "schema_name", "table_name", "old_col_name", "row_index"),
    )
    if mig_rows:
        _put_shard("migrations/migration_items.jsonl", _encode_jsonl_rows(mig_rows), len(mig_rows))

    clog_rows = _query_table_dicts(
        "migration_change_logs",
        skip_auto_id=False,
        order_cols=("change_uid", "id"),
    )
    if clog_rows:
        _put_shard("migrations/migration_change_logs.jsonl", _encode_jsonl_rows(clog_rows), len(clog_rows))

    cp_rows = _query_table_dicts(
        "migration_checkpoints",
        skip_auto_id=False,
        order_cols=("id",),
    )
    if cp_rows:
        _put_shard("migrations/migration_checkpoints.jsonl", _encode_jsonl_rows(cp_rows), len(cp_rows))

    if progress_cb:
        progress_cb("已拆分标准字典、绑标与贯标分片", 32)

    # 6. 库表元数据缓存（仅在启用时按 连接 × Schema 精细分片，避免改动单表重写 40 MB）
    if include_metadata_cache:
        ms_rows = _query_table_dicts("meta_schemas", skip_auto_id=True, order_cols=("connection_id", "schema_name"))
        if ms_rows:
            _put_shard("metadata/schemas.jsonl", _encode_jsonl_rows(ms_rows), len(ms_rows))

        mt_rows = _query_table_dicts(
            "meta_tables",
            skip_auto_id=True,
            order_cols=("connection_id", "schema_name", "table_name"),
        )
        mt_groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for row in mt_rows:
            key = (str(row.get("connection_id") or ""), str(row.get("schema_name") or ""))
            mt_groups.setdefault(key, []).append(row)
        for (cid, sname) in sorted(mt_groups.keys()):
            grp = mt_groups[(cid, sname)]
            rel = (
                f"metadata/tables/{_safe_shard_slug(cid, fallback='conn')}"
                f"__{_safe_shard_slug(sname, fallback='schema')}.jsonl"
            )
            _put_shard(rel, _encode_jsonl_rows(grp), len(grp))

        if "meta_columns" in src_tables:
            mc_avail = sorted(
                c
                for c in _get_table_columns(src_conn, "meta_columns")
                if _SAFE_IDENT_RE.match(c) and c != "id"
            )
            if mc_avail and "connection_id" in mc_avail and "schema_name" in mc_avail:
                col_sql = ", ".join(f'"{c}"' for c in mc_avail)
                ord_cols = [
                    c for c in ("connection_id", "schema_name", "table_name", "ordinal_position", "column_name") if c in mc_avail
                ]
                ord_sql = ", ".join(f'"{c}"' for c in (ord_cols or mc_avail))
                cur = src_conn.execute(f'SELECT {col_sql} FROM "meta_columns" ORDER BY {ord_sql}')
                cur_key: Optional[Tuple[str, str]] = None
                cur_buf: List[Dict[str, Any]] = []

                def _flush_mc(k: Optional[Tuple[str, str]], buf: List[Dict[str, Any]]) -> None:
                    if k is None or not buf:
                        return
                    cid_v, sname_v = k
                    rel_mc = (
                        f"metadata/columns/{_safe_shard_slug(cid_v, fallback='conn')}"
                        f"__{_safe_shard_slug(sname_v, fallback='schema')}.jsonl"
                    )
                    _put_shard(rel_mc, _encode_jsonl_rows(buf), len(buf))

                while True:
                    batch = cur.fetchmany(2000)
                    if not batch:
                        break
                    for r in batch:
                        row_d = {c: r[c] for c in mc_avail}
                        rk = (str(row_d.get("connection_id") or ""), str(row_d.get("schema_name") or ""))
                        if cur_key is not None and rk != cur_key:
                            _flush_mc(cur_key, cur_buf)
                            cur_buf = []
                        cur_key = rk
                        cur_buf.append(row_d)
                _flush_mc(cur_key, cur_buf)

        if progress_cb:
            progress_cb("已按 Schema 拆分元数据缓存分片", 42)

    # 7. 3.0 / 4.0 插件工作区共享表
    for tbl, _ddl, _exp_cols in safe_plugin_specs:
        prows = _query_table_dicts(tbl, skip_auto_id=False)
        if prows:
            _put_shard(f"plugins/{tbl}.jsonl", _encode_jsonl_rows(prows), len(prows))

    # 8. 构建与分支同名的根清单 <bundle_name>.dataog.json
    shards_meta: Dict[str, Dict[str, Any]] = {}
    total_data_bytes = 0
    for rel in sorted(data_files.keys()):
        raw_b = data_files[rel]
        total_data_bytes += len(raw_b)
        shards_meta[rel] = {
            "sha256": _sha256_bytes(raw_b),
            "size_bytes": len(raw_b),
            "rows": int(shard_rows.get(rel, 0)),
        }

    manifest_file = f"{bundle_name}{SHARDED_MANIFEST_EXT}"
    manifest_obj: Dict[str, Any] = {
        "schema": SHARDED_BUNDLE_SCHEMA,
        "branch_name": branch_name,
        "bundle_name": bundle_name,
        "workspace_format_version": WORKSPACE_FORMAT_VERSION,
        "workspace_name": workspace_name,
        "workspace_description": workspace_description,
        "include_metadata_cache": bool(include_metadata_cache),
        "content_digest": content_digest,
        "total_shards": len(shards_meta),
        "total_size_bytes": total_data_bytes,
        "stats": dict(stats or {}),
        "committed_at": committed_at,
        "force_commit_seq": int(force_seq),
        "shards": shards_meta,
    }
    clean_note = (commit_note or "").replace("\x00", "").strip()
    if clean_note:
        manifest_obj["note"] = clean_note[:240]
    if rolled_back_to:
        manifest_obj["rolled_back_to"] = rolled_back_to

    all_files = dict(data_files)
    all_files[manifest_file] = _encode_json_pretty(manifest_obj)
    return all_files, manifest_obj


def diff_and_apply_bundle_to_worktree(
    worktree_dir: str,
    bundle_dir_rel: str,
    desired_files_inside_bundle: Dict[str, bytes],
    *,
    write_changes: bool = True,
) -> BundleDiffResult:
    """将期望分片与工作副本中既有分片逐一比对；仅写入/删除有变动的小文件，未改动文件零触碰."""
    real_wt = os.path.realpath(worktree_dir)
    norm_wt = os.path.normcase(real_wt)
    norm_sep = os.path.normcase(os.sep)
    clean_dir = _validate_safe_rel_shard_path(bundle_dir_rel)
    bundle_abs = os.path.realpath(os.path.join(real_wt, *clean_dir.split("/")))
    norm_bundle = os.path.normcase(bundle_abs)
    if norm_bundle != norm_wt and not norm_bundle.startswith(norm_wt + norm_sep):
        raise ValueError("分片目录越界")

    existing: Dict[str, str] = {}
    if os.path.isdir(_win_long_path(bundle_abs)):
        for cur_root, dirnames, filenames in os.walk(bundle_abs):
            dirnames[:] = sorted(d for d in dirnames if d not in (".git", ".svn"))
            for fn in sorted(filenames):
                full = os.path.join(cur_root, fn)
                rel_in_bundle = os.path.relpath(full, bundle_abs).replace("\\", "/")
                existing[rel_in_bundle] = full

    diff = BundleDiffResult(total_files=len(desired_files_inside_bundle))
    to_write: List[Tuple[str, str, bytes]] = []

    for rel_in_bundle in sorted(desired_files_inside_bundle.keys()):
        safe_inner = _validate_safe_rel_shard_path(rel_in_bundle)
        raw_bytes = desired_files_inside_bundle[rel_in_bundle]
        diff.total_bytes += len(raw_bytes)
        repo_rel = f"{clean_dir}/{safe_inner}"
        target_abs = os.path.join(bundle_abs, *safe_inner.split("/"))

        if safe_inner not in existing:
            diff.added.append(repo_rel)
            diff.transfer_bytes += len(raw_bytes)
            to_write.append((safe_inner, target_abs, raw_bytes))
        else:
            try:
                with open(_win_long_path(existing[safe_inner]), "rb") as fh:
                    old_bytes = fh.read()
                if old_bytes == raw_bytes or (
                    b"\r" in old_bytes and _normalize_text_shard_bytes(old_bytes) == raw_bytes
                ):
                    diff.unchanged.append(repo_rel)
                    continue
            except OSError:
                pass
            diff.modified.append(repo_rel)
            diff.transfer_bytes += len(raw_bytes)
            to_write.append((safe_inner, target_abs, raw_bytes))

    desired_keys = {_validate_safe_rel_shard_path(k) for k in desired_files_inside_bundle.keys()}
    to_delete_abs: List[str] = []
    for old_inner in sorted(existing.keys()):
        if old_inner not in desired_keys:
            diff.deleted.append(f"{clean_dir}/{old_inner}")
            to_delete_abs.append(existing[old_inner])

    if write_changes:
        for _inner, target_abs, raw_bytes in to_write:
            target_lp = _win_long_path(target_abs)
            os.makedirs(_win_long_path(os.path.dirname(target_abs)), exist_ok=True)
            last_write_err: Optional[OSError] = None
            for attempt in range(5):
                try:
                    if os.path.exists(target_lp):
                        try:
                            os.chmod(target_lp, stat.S_IWRITE | stat.S_IREAD)
                        except OSError:
                            pass
                    with open(target_lp, "wb") as fh:
                        fh.write(raw_bytes)
                    last_write_err = None
                    break
                except PermissionError as exc:
                    last_write_err = exc
                    time.sleep(0.06 * (attempt + 1))
                except OSError as exc:
                    if getattr(exc, "winerror", None) in (5, 32, 33):
                        last_write_err = exc
                        time.sleep(0.06 * (attempt + 1))
                    else:
                        raise
            if last_write_err is not None:
                raise last_write_err
        for del_abs in to_delete_abs:
            del_lp = _win_long_path(del_abs)
            if os.path.isfile(del_lp):
                for attempt in range(3):
                    try:
                        os.chmod(del_lp, stat.S_IWRITE | stat.S_IREAD)
                    except OSError:
                        pass
                    try:
                        os.remove(del_lp)
                        break
                    except OSError:
                        if attempt < 2:
                            time.sleep(0.05 * (attempt + 1))

    return diff


def load_sharded_bundle_from_directory(
    bundle_dir_abs: str,
    manifest_filename: str,
) -> Tuple[Dict[str, bytes], Dict[str, Any]]:
    """从磁盘分片目录安全加载清单与全部分片字节流（执行路径越界防护与 SHA-256 核验）."""
    real_dir = os.path.realpath(bundle_dir_abs)
    norm_dir = os.path.normcase(real_dir)
    norm_sep = os.path.normcase(os.sep)
    m_name = _validate_safe_rel_shard_path(manifest_filename)
    m_path = os.path.realpath(os.path.join(real_dir, *m_name.split("/")))
    if not os.path.normcase(m_path).startswith(norm_dir + norm_sep) or not os.path.isfile(_win_long_path(m_path)):
        raise ValueError("未找到分支分片清单文件")

    with open(_win_long_path(m_path), "rb") as fh:
        m_raw = fh.read()
    manifest = json.loads(m_raw.decode("utf-8"))
    if not isinstance(manifest, dict) or not str(manifest.get("schema") or "").startswith("dataog-vcs-sharded/"):
        raise ValueError("分支分片清单格式无效")

    files_map: Dict[str, bytes] = {m_name: m_raw}
    shards_meta = manifest.get("shards")
    if isinstance(shards_meta, dict):
        for rel_shard, meta in shards_meta.items():
            safe_rel = _validate_safe_rel_shard_path(rel_shard)
            full = os.path.realpath(os.path.join(real_dir, *safe_rel.split("/")))
            if not os.path.normcase(full).startswith(norm_dir + norm_sep):
                raise ValueError(f"检测到越界分片路径: {rel_shard}")
            full_lp = _win_long_path(full)
            if not os.path.isfile(full_lp):
                raise ValueError(f"分片文件缺失: {safe_rel}")
            with open(full_lp, "rb") as fh:
                data = fh.read()
            exp_sha = str(meta.get("sha256") or "").strip().lower() if isinstance(meta, dict) else ""
            ok_sha, norm_data = _verify_and_normalize_shard_bytes(data, exp_sha)
            if not ok_sha:
                raise ValueError(f"分片完整性校验失败: {safe_rel}")
            files_map[safe_rel] = norm_data
    return files_map, manifest


def reconstruct_workspace_bytes_from_shards(
    files_map: Dict[str, bytes],
    manifest: Dict[str, Any],
    *,
    tmp_dir: str,
    extra_workspace_tables: Optional[Sequence[Tuple[str, str, List[Tuple[str, str]]]]] = None,
    extra_meta_keys: Optional[Sequence[str]] = None,
    extra_private_tables: Optional[Sequence[str]] = None,
) -> bytes:
    """将多小文件分片无损净化重建为标准自包含 `.dataog.db` 二进制流（严格零密钥与白名单表校验）."""
    if not isinstance(manifest, dict) or not str(manifest.get("schema") or "").startswith("dataog-vcs-sharded/"):
        raise ValueError("无效的 Data.O.G 分片清单")

    private_forbidden = set(PRIVATE_ONLY_TABLES)
    if extra_private_tables:
        private_forbidden.update(str(t).strip() for t in extra_private_tables if str(t).strip())

    safe_plugin_specs: Dict[str, Tuple[str, List[Tuple[str, str]]]] = {}
    for tbl, ddl, exp_cols in (extra_workspace_tables or ()):
        clean_tbl = str(tbl or "").strip()
        if clean_tbl and clean_tbl not in private_forbidden and _SAFE_IDENT_RE.match(clean_tbl):
            safe_plugin_specs[clean_tbl] = (str(ddl or ""), list(exp_cols or []))

    allowed_meta_keys = set(WORKSPACE_META_KEYS)
    if extra_meta_keys:
        allowed_meta_keys.update(str(k) for k in extra_meta_keys if str(k))

    shards_meta = manifest.get("shards")
    if isinstance(shards_meta, dict):
        for rel_shard, meta in shards_meta.items():
            safe_rel = _validate_safe_rel_shard_path(rel_shard)
            if safe_rel not in files_map:
                raise ValueError(f"历史快照缺失分片文件: {safe_rel}")
            exp_sha = str(meta.get("sha256") or "").strip().lower() if isinstance(meta, dict) else ""
            ok_sha, norm_data = _verify_and_normalize_shard_bytes(files_map[safe_rel], exp_sha)
            if not ok_sha:
                raise ValueError(f"分片完整性校验失败: {safe_rel}")
            files_map[safe_rel] = norm_data

    os.makedirs(tmp_dir, exist_ok=True)
    fd, tmp_db_path = tempfile.mkstemp(prefix="vcs_rebuilt_", suffix=".dataog.db", dir=tmp_dir)
    os.close(fd)
    try:
        conn = sqlite3.connect(tmp_db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode = DELETE;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            init_workspace_schema_on_conn(conn)
            for tbl, (ddl, exp_cols) in safe_plugin_specs.items():
                if ddl.strip():
                    conn.executescript(ddl)
                if exp_cols:
                    ensure_columns_for_table(conn, tbl, exp_cols)

            # 1. workspace_meta
            meta_bytes = files_map.get("workspace_meta.json")
            meta_obj: Dict[str, Any] = {}
            if meta_bytes:
                parsed = json.loads(meta_bytes.decode("utf-8"))
                if isinstance(parsed, dict):
                    meta_obj = parsed
            meta_obj["workspace_format_version"] = WORKSPACE_FORMAT_VERSION
            if not meta_obj.get("workspace_name"):
                meta_obj["workspace_name"] = str(
                    manifest.get("workspace_name") or manifest.get("branch_name") or "默认工作区"
                )
            for k, v in meta_obj.items():
                if k in allowed_meta_keys:
                    conn.execute(
                        "INSERT OR REPLACE INTO workspace_meta (key, value) VALUES (?, ?)",
                        (k, json.dumps(v, ensure_ascii=False)),
                    )

            # 2. connection_topology（二次净化防凭据注入）
            topo_bytes = files_map.get("connection_topology.json")
            if topo_bytes:
                raw_topo = json.loads(topo_bytes.decode("utf-8"))
                if isinstance(raw_topo, list):
                    safe_rows = []
                    for r in raw_topo:
                        if not isinstance(r, dict) or not str(r.get("connection_id") or "").strip():
                            continue
                        safe_item = {
                            "connection_id": str(r.get("connection_id") or "").strip(),
                            "name": str(r.get("name") or "").strip(),
                            "driver_track": str(r.get("driver_track") or "NATIVE"),
                            "db_type": str(r.get("db_type") or "DWS"),
                            "host": str(r.get("host") or ""),
                            "port": int(r.get("port") or 0),
                            "dbname": str(r.get("dbname") or ""),
                            "default_schema": str(r.get("default_schema") or "public"),
                            "sslmode": str(r.get("sslmode") or "prefer"),
                            "auth_mode": str(r.get("auth_mode") or "LDAP"),
                            "sqlite_path": str(r.get("sqlite_path") or ""),
                            "jdbc_driver_id": str(r.get("jdbc_driver_id") or ""),
                            "jdbc_url": sanitize_jdbc_url(str(r.get("jdbc_url") or ""))[0],
                            "jdbc_driver_class": str(r.get("jdbc_driver_class") or ""),
                            "extra_props_json": _sanitize_extra_props_json(r.get("extra_props_json") or "{}"),
                            "standard_format": str(r.get("standard_format") or "AUTO"),
                            "ignored_schemas_json": str(r.get("ignored_schemas_json") or "[]"),
                            "adaptation_policy_json": str(r.get("adaptation_policy_json") or "{}"),
                            "created_at": str(r.get("created_at") or ""),
                            "updated_at": str(r.get("updated_at") or ""),
                        }
                        safe_rows.append(tuple(safe_item[c] for c in _TOPOLOGY_SAFE_COLS))
                    if safe_rows:
                        conn.executemany(
                            """
                            INSERT OR REPLACE INTO connection_topology (
                                connection_id, name, driver_track, db_type,
                                host, port, dbname, default_schema,
                                sslmode, auth_mode, sqlite_path,
                                jdbc_driver_id, jdbc_url, jdbc_driver_class,
                                extra_props_json, standard_format, ignored_schemas_json, adaptation_policy_json, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            safe_rows,
                        )

            def _insert_jsonl(tbl: str, raw_b: bytes, *, skip_auto_id: bool) -> None:
                if tbl in private_forbidden:
                    return
                dst_cols = _get_table_columns(conn, tbl)
                if not dst_cols:
                    return
                rows_to_insert: List[Dict[str, Any]] = []
                for line in raw_b.decode("utf-8").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        rows_to_insert.append(obj)
                if not rows_to_insert:
                    return
                cols_set: Set[str] = set()
                for obj in rows_to_insert:
                    for k in obj.keys():
                        if k in dst_cols and _SAFE_IDENT_RE.match(k) and (not skip_auto_id or k != "id"):
                            cols_set.add(k)
                common = sorted(cols_set)
                if not common:
                    return
                ph = ", ".join("?" for _ in common)
                col_sql = ", ".join(f'"{c}"' for c in common)
                conn.executemany(
                    f'INSERT OR REPLACE INTO "{tbl}" ({col_sql}) VALUES ({ph})',
                    [[row.get(c) for c in common] for row in rows_to_insert],
                )

            # 3. 回填所有分片 JSONL
            for rel_path in sorted(files_map.keys()):
                norm_rel = _validate_safe_rel_shard_path(rel_path)
                if not norm_rel.endswith(".jsonl"):
                    continue
                raw_b = files_map[rel_path]
                if not raw_b:
                    continue
                if norm_rel == "standards/adaptation_policies.jsonl":
                    _insert_jsonl("standard_adaptation_policies", raw_b, skip_auto_id=True)
                elif norm_rel.startswith("standards/"):
                    _insert_jsonl("standard_dictionary", raw_b, skip_auto_id=True)
                elif norm_rel.startswith("bindings/"):
                    _insert_jsonl("field_standard_bindings", raw_b, skip_auto_id=True)
                elif norm_rel == "cross_env/cross_table_bindings.jsonl":
                    _insert_jsonl("cross_table_bindings", raw_b, skip_auto_id=True)
                elif norm_rel == "cross_env/cross_column_bindings.jsonl":
                    _insert_jsonl("cross_column_bindings", raw_b, skip_auto_id=True)
                elif norm_rel == "cross_env/cmp_links.jsonl":
                    _insert_jsonl("cmp_links", raw_b, skip_auto_id=False)
                elif norm_rel == "migrations/migration_items.jsonl":
                    _insert_jsonl("migration_items", raw_b, skip_auto_id=True)
                elif norm_rel == "migrations/migration_change_logs.jsonl":
                    _insert_jsonl("migration_change_logs", raw_b, skip_auto_id=False)
                elif norm_rel == "migrations/migration_checkpoints.jsonl":
                    _insert_jsonl("migration_checkpoints", raw_b, skip_auto_id=False)
                elif norm_rel == "metadata/schemas.jsonl":
                    _insert_jsonl("meta_schemas", raw_b, skip_auto_id=True)
                elif norm_rel.startswith("metadata/tables/"):
                    _insert_jsonl("meta_tables", raw_b, skip_auto_id=True)
                elif norm_rel.startswith("metadata/columns/"):
                    _insert_jsonl("meta_columns", raw_b, skip_auto_id=True)
                elif norm_rel.startswith("plugins/"):
                    tbl_name = norm_rel[len("plugins/") : -len(".jsonl")]
                    if tbl_name in safe_plugin_specs:
                        _insert_jsonl(tbl_name, raw_b, skip_auto_id=False)

            conn.commit()
            conn.execute("VACUUM;")
        finally:
            conn.close()

        with open(tmp_db_path, "rb") as fh:
            return fh.read()
    finally:
        for p in (tmp_db_path, tmp_db_path + "-wal", tmp_db_path + "-shm"):
            if os.path.isfile(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
